"""Exercise the public evidence reader with isolated transports and a fixed observation clock."""
import asyncio
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import httpx
import pytest

from hybrid_research import sources as s

NOW = datetime(2026, 11, 20, 18, tzinfo=timezone.utc)
DAY = "2026-11-16"
ACC = "0000000042-26-000001"
SHAPE = {"id", "title", "url", "source", "published_at", "kind", "summary"}
REAL_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)
    monkeypatch.setattr(s, "datetime", Clock)
    for cache in [*s._caches.values(), s.research_news._cache]:
        cache.clear()
    for name in s._next:
        monkeypatch.setitem(s._next, name, 0)
    monkeypatch.setattr(s.sec, "_next_request", 0)
    monkeypatch.setattr(s.research_news, "_next_request", 0)
    for name in ["SEC_USER_AGENT", "MASSIVE_API_KEY", "MASSIVE_NEWS_ENABLED", "MASSIVE_NEWS_DISPLAY_AUTHORIZED"]:
        monkeypatch.delenv("STOCK_COMP_" + name, raising=False)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: pytest.fail("Unexpected network"))


def transport(monkeypatch, handler):
    calls = []
    async def handle(request):
        calls.append(request)
        return handler(request)
    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return REAL_CLIENT(transport=httpx.MockTransport(handle), **kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    return calls


def fetch(ticker="TEST", cutoff=NOW, sector=None):
    rows = asyncio.run(s.fetch_evidence(ticker, as_of=cutoff, sector=sector))
    assert len(rows) <= 12
    assert all(set(r) == SHAPE and all(isinstance(v, str) for v in r.values()) for r in rows)
    stamps = [s.instant(r["published_at"]) for r in rows]
    assert stamps == sorted(stamps, reverse=True) and all(t <= min(NOW, s.instant(cutoff)) for t in stamps)
    assert len({r["id"] for r in rows}) == len({r["url"] for r in rows}) == len(rows)
    return rows


def submission():
    return {"cik": "0000000042", "filings": {"files": [{"name": "https://bad.example/archive"}], "recent": {
        "accessionNumber": [ACC, "0000000042-26-000002", "0000000042-26-000003", "0000000042-26-000004"],
        "form": ["10-Q", "8-K", "8-K", "4"], "filingDate": [DAY] * 4,
        "acceptanceDateTime": [DAY + "T22:12:00Z", "", DAY + "T23:00:00Z", ""],
        "reportDate": ["2026-09-30"] * 4, "items": ["", "2.02,9.01", "1.01", ""]}}}


def fact(**change):
    return {"accn": ACC, "filed": DAY, "form": "10-Q", "val": 250, "start": "2026-07-01", "end": "2026-09-30", **change}


def test_filings_earnings_and_facts_use_the_disclosing_accession_and_new_york_filing_day(monkeypatch):
    monkeypatch.setenv("STOCK_COMP_SEC_USER_AGENT", "Synthetic tests test@example.test")
    def provider(req):
        assert "authorization" not in req.headers
        if req.url.path.endswith("company_tickers.json"):
            return httpx.Response(200, json={"0": {"ticker": "TEST", "cik_str": 42}})
        assert req.url.host == "data.sec.gov"
        if req.url.path == "/submissions/CIK0000000042.json":
            return httpx.Response(200, json=submission())
        tag = req.url.path.split("/")[-1][:-5]
        assert tag in s.CONCEPTS
        return httpx.Response(200, json={"cik": 42, "tag": tag, "taxonomy": "us-gaap", "units": {"USD": [
            fact(val=999, accn="0000000042-26-999999", filed="2026-12-01"),
            fact(val=810, start="2026-01-01"), fact(val=-7 if tag == "NetIncomeLoss" else 250)]}})
    calls = transport(monkeypatch, provider)
    at = datetime(2026, 11, 17, 5, tzinfo=timezone.utc)
    assert fetch(cutoff=at - timedelta(microseconds=1)) == []
    rows = fetch(cutoff=at)
    assert len(calls) == 4
    assert {r["kind"] for r in rows} == {"financial_fact", "earnings", "announcement"}
    assert all(s.instant(r["published_at"]) == at for r in rows)
    results = next(r for r in rows if r["kind"] == "financial_fact")
    assert results["id"] == "sec:" + ACC
    assert all(text in results["summary"] for text in ("Net income (loss): USD -7", "Revenue from customer contracts: USD 250", "2026-07-01 to 2026-09-30"))
    assert "999" not in results["summary"] and "810" not in results["summary"]
    assert "Results of operations" in next(r["summary"] for r in rows if r["kind"] == "earnings")
    assert fetch(cutoff=at) == rows and len(calls) == 4


def test_generic_8k_is_never_promoted_to_earnings_and_ambiguous_facts_are_omitted():
    payload = submission()
    payload["filings"]["recent"]["items"][1] = "9.01"
    rows = s._filings(payload, 42)
    assert {r["kind"] for r in rows} == {"filing", "announcement"}
    filing = next(r for r in rows if r["acc"] == ACC)
    assert s._reported_amount([fact(), fact(val=888)], filing) is None
    assert s._reported_amount([fact(accn="other"), fact(val=float("nan")), fact(filed="2026-11-19")], filing) is None


def rss_item(title, link, *, when="Mon, 16 Nov 2026 18:00:00 GMT", extra=""):
    return f"<item><title>{escape(title)}</title><link>{escape(link)}</link><pubDate>{when}</pubDate>{extra}</item>"


def rss(*items):
    return ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()


def regulation(number, title, agency="industry-and-security-bureau", **changes):
    day = changes.get("publication_date", DAY)
    return {"document_number": number, "title": title, "type": "Rule",
            "agencies": [{"name": agency, "slug": agency}], "publication_date": day,
            "pdf_url": f"https://www.govinfo.gov/content/pkg/FR-{day}/pdf/{number}.pdf", **changes}


@pytest.mark.parametrize("ticker,sector,agency,title", [
    ("NVDA", "Technology", s.BIS, "Export controls on advanced semiconductors"),
    ("META", "Communication services", "federal-communications-commission", "Broadband access standards"),
    ("F", "Consumer discretionary", "national-highway-traffic-safety-administration", "Motor vehicle safety standards"),
    ("COST", "Consumer staples", s.FDA, "Food labeling requirements"),
    ("PFE", "Health care", s.FDA, "Medical device reporting requirements"),
    ("JPM", "Financials", "comptroller-of-the-currency", "Regulatory capital standards for banks"),
    ("BA", "Industrials", "federal-aviation-administration", "Aircraft emissions standards"),
    ("XOM", "Energy", s.FERC, "Natural gas pipeline reporting requirements"),
    ("NUE", "Materials", s.USTR, "Tariffs on steel imports"),
    ("O", "Real estate", "housing-and-urban-development-department", "Multifamily housing standards"),
    ("DUK", "Utilities", s.FERC, "Electric transmission planning requirements"),
])
def test_sector_lookup_selects_verified_regulator_topic_document_and_date(monkeypatch, ticker, sector, agency, title):
    def provider(req):
        if str(req.url) == s.ISSUERS["NVDA"][1]:
            return httpx.Response(503)
        assert str(req.url).split("?")[0] == s.REGISTER and "authorization" not in req.headers
        assert agency in req.url.params.get_list("conditions[agencies][]")
        assert req.url.params.get_list("conditions[type][]") == ["RULE", "PRORULE"]
        rule = regulation("2026-12345", title, agency, type="Proposed Rule")
        return httpx.Response(200, json={"next_page_url": "https://untrusted.example/next", "results": [
            rule, rule, regulation("2026-12354", "FOMC statement", agency, abstract=title),
            regulation("2026-12346", "General meeting", agency),
            regulation("2026-12347", title, agency, type="Notice"),
            regulation("2026-12348", title, "unrelated-agency"),
            regulation("2026-12349", title + " waiver for Example LLC", agency),
            regulation("2026-12350", title, agency, publication_date="2026-12-30"),
            regulation("2026-12351", title, agency, pdf_url="https://untrusted.example/redirect"),
            regulation("2026-12352", title, agency, publication_date="2026-07-30"),
            regulation("2026-12353", title, agency, pdf_url=rule["pdf_url"]),
        ]})
    calls = transport(monkeypatch, provider)
    rows = fetch(ticker)
    assert [r["id"] for r in rows] == ["fr:2026-12345"]
    row = rows[0]
    assert row["published_at"] == "2026-11-17T05:00:00+00:00" and row["source"].startswith(agency)
    assert row["title"] == title and row["url"].endswith("/FR-2026-11-16/pdf/2026-12345.pdf")
    assert f"{sector} sector background." in row["summary"] and "Proposed Rule published 2026-11-16" in row["summary"]
    assert fetch(ticker) == rows and fetch("UNKN") == []
    assert len(calls) == (2 if ticker == "NVDA" else 1)


def test_sector_cache_is_scoped_and_generic_or_other_sector_rules_do_not_fill_gaps(monkeypatch):
    def provider(req):
        return httpx.Response(200, json={"results": [
            regulation("2026-12345", "Export controls on advanced semiconductors"),
            regulation("2026-12346", "Semiconductors in education"),
            regulation("2026-12347", "FOMC statement", "comptroller-of-the-currency")]})
    calls = transport(monkeypatch, provider)
    assert [r["id"] for r in fetch("AMD")] == ["fr:2026-12345"]
    for ticker in ("XOM", "JPM"):
        monkeypatch.setitem(s._next, "register", 0)
        assert fetch(ticker) == []
    assert len(calls) == 3


@pytest.mark.parametrize("ticker", ["NVDA", "AAPL", "MSFT"])
def test_no_key_issuer_feeds_use_item_timestamps_and_only_issuer_links(monkeypatch, ticker):
    name, url, _ = s.ISSUERS[ticker]
    if ticker == "AAPL":
        link = "https://www.apple.com/newsroom/2026/11/apple-reports-fourth-quarter-results/"
        entry = f'<entry><title>Apple reports fourth quarter results</title><link rel="enclosure" href="https://bad.example/img"/><link href="{link}"/><updated>2026-11-16T20:00:00Z</updated><content>Revenue disclosure</content></entry>'
        body = (f'<feed xmlns="{s.ATOM[1:-1]}">' + entry * 2 + entry.replace(link, "https://bad.example/news") + "</feed>").encode()
    else:
        link = "https://nvidianews.nvidia.com/news/results" if ticker == "NVDA" else "https://azure.microsoft.com/updates?id=1234"
        revised = "<modDate>Mon, 16 Nov 2026 20:00:00 GMT</modDate>" if ticker == "NVDA" else f'<updated xmlns="{s.ATOM[1:-1]}">2026-11-16T20:00:00Z</updated>'
        entry = rss_item("Issuer announces a new service", link, extra=revised + "<description>Release details</description>")
        body = rss(entry, entry, entry.replace(link, "https://bad.example/issuer"))
    def provider(req):
        assert str(req.url) == url and "authorization" not in req.headers
        return httpx.Response(200, content=body)
    calls = transport(monkeypatch, provider)
    assert fetch(ticker, DAY + "T19:59:59Z", "Unclassified") == []
    rows = fetch(ticker, DAY + "T20:00:00Z", "Unclassified")
    assert len(calls) == len(rows) == 1
    assert rows[0]["url"] == link and rows[0]["source"] == name
    assert rows[0]["kind"] == ("earnings" if ticker == "AAPL" else "announcement")
    assert "Issuer-reported" in rows[0]["summary"]


def test_licensed_news_requires_all_switches_and_cannot_backdate_date_only_items(monkeypatch):
    def provider(req):
        assert req.url.host == "api.massive.com" and req.headers["authorization"] == "Bearer unit-key"
        article = {"id": "1", "title": "Issuer news", "tickers": ["TEST"],
                   "article_url": "https://publisher.example/news", "published_utc": DAY,
                   "publisher": {"name": "Fixture publisher"}}
        return httpx.Response(200, json={"results": [article,
            dict(article, tickers=["TEST", "PEER"], article_url="https://publisher.example/roundup"),
            dict(article, tickers=["PEER"], article_url="https://publisher.example/peer"),
            dict(article, tickers="TEST2", article_url="https://publisher.example/malformed")],
            "next_url": "https://bad.example/more"})
    calls = transport(monkeypatch, provider)
    for key in ("STOCK_COMP_MASSIVE_API_KEY", "STOCK_COMP_MASSIVE_NEWS_ENABLED"):
        monkeypatch.setenv(key, "unit-key" if key.endswith("KEY") else "true")
    assert fetch() == [] and not calls
    monkeypatch.setenv("STOCK_COMP_MASSIVE_NEWS_DISPLAY_AUTHORIZED", "true")
    assert fetch(cutoff=DAY + "T23:59:59Z") == []
    result = fetch()
    assert len(calls) == len(result) == 1
    assert result[0]["kind"] == "news" and result[0]["published_at"] == "2026-11-17T00:00:00+00:00"
    assert result[0]["url"] == "https://publisher.example/news"
    assert "indexed to TEST" in result[0]["summary"] and DAY in result[0]["summary"]
    assert result[0]["source"] == "Fixture publisher via Massive"
    normal, _ = asyncio.run(s.research_news.load_news("TEST", NOW))
    assert len(normal) == 2 and len(calls) == 1  # Shared raw cache, distinct selection for synthesis.


@pytest.mark.parametrize("ticker", ["", "https://bad.example", "TEST/../../", None])
def test_invalid_ticker_does_no_io(ticker):
    assert fetch(ticker, sector="Energy") == []


@pytest.mark.parametrize("failure", ["timeout", "oversize", "redirect", "xml-entities", "compressed"])
def test_feed_failures_are_bounded_cached_and_isolated(monkeypatch, failure):
    rule = regulation("2026-12345", "Multifamily housing standards", "housing-and-urban-development-department")
    def provider(req):
        if str(req.url).startswith(s.REGISTER):
            return httpx.Response(200, json={"results": [rule]})
        assert str(req.url) == s.ISSUERS["AAPL"][1]
        if failure == "timeout":
            raise httpx.ReadTimeout("private upstream error")
        if failure == "oversize":
            return httpx.Response(200, content=b"x" * 1_000_001)
        if failure == "redirect":
            return httpx.Response(302, headers={"Location": "https://bad.example"})
        if failure == "compressed":
            return httpx.Response(200, headers={"Content-Encoding": "custom"}, content=b"ignored")
        return httpx.Response(200, content=b'<!DOCTYPE feed [<!ENTITY news "text">]><feed/>')
    calls = transport(monkeypatch, provider)
    rows = fetch("AAPL", sector="Real Estate")
    assert [r["url"] for r in rows] == [rule["pdf_url"]]
    assert fetch("AAPL", sector="Real Estate") == rows and len(calls) == 2


def test_aware_cutoff_and_future_publication_never_uses_future_wall_clock(monkeypatch):
    with pytest.raises(ValueError):
        fetch(cutoff=DAY)
    rule = regulation("2026-12345", "Electric transmission planning", s.FERC, publication_date="2026-11-21")
    calls = transport(monkeypatch, lambda req: httpx.Response(200, json={"results": [rule]}))
    assert fetch(cutoff=NOW + timedelta(days=2), sector="Utilities") == []
    assert len(calls) == 1


def test_register_throttles_different_date_windows_after_rate_limit(monkeypatch):
    calls = transport(monkeypatch, lambda req: httpx.Response(429, headers={"Retry-After": "90"}))
    assert fetch("XOM", NOW) == []
    assert fetch("XOM", NOW - timedelta(days=1)) == []
    assert len(calls) == 1


def test_parallel_issuer_readers_share_one_fetch_and_do_not_follow_publisher_urls(monkeypatch):
    calls = []
    async def handle(request):
        calls.append(str(request.url))
        assert str(request.url) == s.ISSUERS["NVDA"][1]
        await asyncio.sleep(0.03)
        link = "https://nvidianews.nvidia.com/news/release-"
        items = [rss_item(f"NVIDIA announces release {n}", link + str(n)) for n in range(25)]
        return httpx.Response(200, content=rss(*items, items[0]))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handle), **kw))
    async def group():
        return await asyncio.gather(*(s.fetch_evidence("NVDA", as_of=NOW, sector="Unclassified") for _ in range(4)))
    results = asyncio.run(group())
    assert len(calls) == 1 and all(rows == results[0] for rows in results)
    assert len(results[0]) == 3 and len({r["id"] for r in results[0]}) == 3


def test_hanging_sec_fetch_times_out_while_public_policy_remains_available(monkeypatch):
    monkeypatch.setenv("STOCK_COMP_SEC_USER_AGENT", "Synthetic tests test@example.test")
    monkeypatch.setattr(s, "_TIMEOUT", 0.15)
    rule = regulation("2026-12345", "Electric transmission planning", s.FERC)
    async def handle(req):
        if req.url.host == "www.sec.gov":
            await asyncio.Future()
        assert str(req.url).startswith(s.REGISTER)
        return httpx.Response(200, json={"results": [rule]})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handle), **kw))
    async def run():
        return await asyncio.wait_for(s.fetch_evidence("TEST", as_of=NOW, sector="Utilities"), 1)
    assert [r["url"] for r in asyncio.run(run())] == [rule["pdf_url"]]
