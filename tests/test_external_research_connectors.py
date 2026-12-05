"""Isolated connector checks with synthetic calendars, publisher records and account data."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os

import httpx
import pytest

from api import external_research as research, research_news
from hybrid_research import sources


NOW = datetime(2026, 10, 23, 16, tzinfo=timezone.utc)
CALENDAR = "STOCK_COMP_EARNINGS_CALENDAR_CSV"
CALENDAR_PERMISSION = "STOCK_COMP_EARNINGS_CALENDAR_DISPLAY_AUTHORIZED"
HTTP_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for variable in (CALENDAR, CALENDAR_PERMISSION, "STOCK_COMP_SEC_USER_AGENT",
                     "STOCK_COMP_MASSIVE_NEWS_ENABLED", "STOCK_COMP_MASSIVE_NEWS_DISPLAY_AUTHORIZED",
                     "STOCK_COMP_MASSIVE_API_KEY", "STOCK_COMP_HOUSE_INDEX_METADATA_ENABLED"):
        monkeypatch.delenv(variable, raising=False)
    research_news._cache.clear()
    research._house_cache.clear()
    monkeypatch.setattr(research_news, "_next_request", 0.0)
    monkeypatch.setattr(research.httpx, "AsyncClient", lambda **kw: pytest.fail("Unexpected HTTP call"))


def check(ticker="XYZ"):
    return asyncio.run(research.get_external_research(ticker, NOW))


def reasons(report):
    return {p["name"]: p["reason"] for p in report["providers"]}


def test_no_credentials_no_requests_and_directory_only():
    report = check()
    assert not report["items"] and not report["supplemental_items"]
    assert reasons(report) == {
        "sec": "missing_contact_user_agent", "massive": "news_disabled",
        "Earnings calendar CSV": "calendar_not_configured", "Issuer earnings calls": "issuer_calendar_not_covered",
        "House annual index": "house_index_disabled", "Congressional disclosures": "official_directory_only"}
    assert reasons(check("../secret"))["massive"] == "invalid_ticker"


def test_display_permission_precedes_opening_a_calendar_or_requesting_news(monkeypatch):
    monkeypatch.setenv(CALENDAR, "missing-private.csv")
    monkeypatch.setenv("STOCK_COMP_MASSIVE_NEWS_ENABLED", "true")
    monkeypatch.setenv("STOCK_COMP_MASSIVE_API_KEY", "test-only-placeholder")
    report = check()
    assert reasons(report)["massive"] == "display_permission_missing"
    assert reasons(report)["Earnings calendar CSV"] == "calendar_not_configured"
    assert "private" not in json.dumps(report) and "placeholder" not in json.dumps(report)


def install_csv(monkeypatch, tmp_path, csv, age=1):
    path = tmp_path / "private-calendar.csv"
    path.write_text(csv, encoding="utf-8-sig")
    stamp = (NOW - timedelta(days=age)).timestamp()
    os.utime(path, (stamp, stamp))
    monkeypatch.setenv(CALENDAR, str(path))
    monkeypatch.setenv(CALENDAR_PERMISSION, "true")


def test_calendar_filters_ticker_and_dates_preserving_missing_publication_time(monkeypatch, tmp_path):
    install_csv(monkeypatch, tmp_path, "symbol,name,reportDate\nXYZ,Private,2026-11-02\nABC,Other,2026-11-01\n"
                "XYZ,Duplicate,2026-11-02\nXYZ,Expired,2026-10-21\n")
    report = check()
    event, = report["supplemental_items"]
    assert event["event_date"] == "2026-11-02" and event["published_at"] is None
    assert event["file_modified_at"] == "2026-10-22T16:00:00+00:00"
    assert "Private" not in json.dumps(report)
    assert not report["items"]  # Existing strategy consumers see SEC filings only.
    assert reasons(check("OTHER"))["Earnings calendar CSV"] == "no_upcoming_date"


@pytest.mark.parametrize("csv,age,reason", [
    ("bad header", 0, "calendar_file_unusable"),
    ("symbol,reportDate\nXYZ,2026-02-30", 0, "calendar_file_unusable"),
    ("symbol,reportDate\nXYZ,2026-11-02", 8, "calendar_snapshot_outdated"),
    ("symbol,reportDate\nXYZ,2026-11-02", -1, "calendar_snapshot_outdated"),
])
def test_calendar_errors_are_local_and_redacted(monkeypatch, tmp_path, csv, age, reason):
    install_csv(monkeypatch, tmp_path, csv, age)
    report = check()
    assert reasons(report)["Earnings calendar CSV"] == reason
    assert "private-calendar" not in json.dumps(report)
    assert reasons(report)["Congressional disclosures"] == "official_directory_only"


def test_licensed_massive_uses_existing_adapter_and_never_exports_provider_reasoning(monkeypatch):
    for name in ("STOCK_COMP_MASSIVE_NEWS_ENABLED", "STOCK_COMP_MASSIVE_NEWS_DISPLAY_AUTHORIZED"):
        monkeypatch.setenv(name, "true")
    assert reasons(check())["massive"] == "missing_news_configuration"
    monkeypatch.setenv("STOCK_COMP_MASSIVE_API_KEY", "synthetic-key")
    async def fetch(ticker, key, cutoff):
        assert (ticker, cutoff) == ("XYZ", NOW)
        article = {"id": "1", "article_url": "https://example.org/one", "title": "Orders",
                   "published_utc": "2026-10-22T09:30:00-04:00", "publisher": {"name": "Desk"}, "tickers": ["XYZ"]}
        return {"results": [article, dict(article, id="2", article_url="https://example.org/two", published_utc="2026-10-22"),
                            dict(article, id="3", article_url="https://example.org/other", tickers=["XYZ", "OTHER"])]}
    monkeypatch.setattr(research_news, "_fetch", fetch)
    report = check()
    first, second = report["supplemental_items"]
    assert first["published_at"] == "2026-10-22T13:30:00+00:00"
    assert second["published_at"] == "2026-10-22"
    assert reasons(report)["massive"] == "ticker_articles"
    assert not {"insights", "direction", "reason"} & first.keys()
    assert "synthetic-key" not in json.dumps(report)


def notice(clock=", at 2 p.m. PT", modified="Thu, 22 Oct 2026 16:00:00 GMT"):
    return f"""<rss><channel><item>
      <title>NVIDIA Sets Conference Call for Third-Quarter Financial Results</title>
      <link>https://nvidianews.nvidia.com/news/quarterly-notice</link>
      <pubDate>Wed, 21 Oct 2026 12:00:00 GMT</pubDate><modDate>{modified}</modDate>
      <description>NVIDIA will host a conference call on Tuesday, November 17{clock} to discuss its results.</description>
      </item></channel></rss>""".encode()


@pytest.mark.parametrize("clock,expected", [(", at 2 p.m. PT", "2026-11-17T22:00:00+00:00"), ("", "2026-11-17")])
def test_no_key_issuer_event_is_distinct_from_publication_and_updated_date(monkeypatch, clock, expected):
    async def read(url, **kw):
        assert url == sources.ISSUERS["NVDA"][1]
        return notice(clock)
    async def uncached(provider, key, load, ttl):
        return await load()
    monkeypatch.setattr(sources, "_cached", uncached)
    monkeypatch.setattr(sources, "_public_body", read)
    report = check("NVDA")
    row, = report["supplemental_items"]
    assert row["event_date"] == expected and row["published_at"] == "2026-10-21T12:00:00+00:00"
    assert reasons(report)["Issuer earnings calls"] == "issuer_announced"
    prior = asyncio.run(research.get_external_research("NVDA", datetime(2026, 10, 22, tzinfo=timezone.utc)))
    assert not prior["supplemental_items"]
    assert not research._call_notices(notice().replace(b"Sets Conference Call for", b"Announces Results for"))
    assert not research._call_notices(notice().replace(b"nvidianews.nvidia.com", b"example.org"))


def test_provider_failure_preserves_an_independent_calendar(monkeypatch, tmp_path):
    install_csv(monkeypatch, tmp_path, "symbol,reportDate\nNVDA,2026-11-17")
    async def unavailable(*args):
        return None
    monkeypatch.setattr(sources, "_cached", unavailable)
    report = check("NVDA")
    assert reasons(report)["Issuer earnings calls"] == "upstream_error"
    assert report["supplemental_items"][0]["kind"] == "earnings_estimate"


@pytest.mark.parametrize("code,modified,reason", [
    (200, "Mon, 01 Jan 2024 09:15:00 GMT", "index_headers_only"),
    (200, "", "index_headers_only"), (302, "", "index_headers_unavailable"), (405, "", "index_headers_unavailable"),
])
def test_house_connector_checks_only_archive_headers_once(monkeypatch, code, modified, reason):
    monkeypatch.setenv("STOCK_COMP_HOUSE_INDEX_METADATA_ENABLED", "true")
    requests = []
    def respond(request):
        requests.append(request)
        assert request.method == "HEAD" and request.url.host == "disclosures-clerk.house.gov"
        return httpx.Response(code, headers={"Content-Type": "application/zip", "Last-Modified": modified,
                                             "Location": "https://example.org/restricted"})
    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        return HTTP_CLIENT(transport=httpx.MockTransport(respond), **kwargs)
    monkeypatch.setattr(research.httpx, "AsyncClient", client)
    for ticker in ("XYZ", "ABC"):
        result = asyncio.run(research.get_external_research(ticker))
        index = next(p for p in result["providers"] if p["name"] == "House annual index")
        assert index["reason"] == reason and not result["supplemental_items"]
        if code == 200:
            assert requests[0].url.path.endswith(f"/{index['index_year']}FD.zip")
            assert index["index_updated_at"] == ("2024-01-01T09:15:00+00:00" if modified else None)
    assert len(requests) == 1
    assert asyncio.run(research._house_index("XYZ", datetime(2020, 1, 1, tzinfo=timezone.utc)))[0]["reason"] == "current_index_only"
