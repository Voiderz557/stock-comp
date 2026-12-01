"""Bounded, read-only evidence for a ticker at a timezone-aware cutoff.

SEC submissions/companyconcept and the Federal Register are recent windows, not a
historical archive. Report dates, period ends and regulatory effective dates are
never publication times. No linked document, article or pagination URL is fetched.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import date, datetime, time as day_time, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
import math
import os
import re
import threading
import time
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx

from api import external_research as sec, research_news
from hybrid_research.assessment import bounded_evidence, instant
from hybrid_research.sectors import sector_for

UTC = timezone.utc
EASTERN = ZoneInfo("America/New_York")
FED = "https://www.federalreserve.gov/feeds/press_monetary.xml"
REGISTER = "https://www.federalregister.gov/api/v1/documents.json"
# Public issuer feeds. Azure supplies product releases when corporate newsroom
# syndication is unavailable. These sources report the issuer's own announcements.
ISSUERS = {
    "NVDA": ("NVIDIA Newsroom", "https://nvidianews.nvidia.com/cats/press_release.xml",
             r"https://nvidianews\.nvidia\.com/news/[\w-]+/?"),
    "AAPL": ("Apple Newsroom", "https://www.apple.com/newsroom/rss-feed.rss",
             r"https://www\.apple\.com/newsroom/\d{4}/\d{2}/[\w-]+/?"),
    "MSFT": ("Microsoft Azure Updates", "https://www.microsoft.com/releasecommunications/api/v2/azure/rss",
             r"https://azure\.microsoft\.com/updates/?\?id=\d+"),
}
ATOM = "{http://www.w3.org/2005/Atom}"
COVERAGE_NOTE = (
    "Coverage is partial. SEC and licensed Massive news depend on server configuration and availability. "
    "Public issuer feeds cover NVIDIA, Apple and Microsoft Azure product updates. Policy evidence is sector-filtered. "
    "An empty list means no eligible evidence was retrieved."
)
AGENCIES = ("industry-and-security-bureau", "foreign-assets-control-office",
            "trade-representative-office-of-united-states")
CONCEPTS = {"NetIncomeLoss": "Net income (loss)",
            "RevenueFromContractWithCustomerExcludingAssessedTax": "Revenue from customer contracts"}
FORMS = {"10-Q", "10-K", "20-F", "40-F", "8-K", "6-K"}
ITEMS = {"2.02": "Results of operations and financial condition",
         "1.01": "Entry into a material definitive agreement",
         "2.01": "Completion of an acquisition or disposition of assets",
         "5.02": "Director or officer changes or compensation arrangements",
         "7.01": "Regulation FD disclosure", "8.01": "Other events"}
RATE_SECTORS = {"financials", "real estate", "utilities", "consumer discretionary"}
SECTOR_ALIASES = {"financial services": "financials", "information technology": "technology",
                  "basic materials": "materials", "consumer cyclical": "consumer discretionary"}
TRADE_TOPICS = {
    "technology": r"semiconductors?|advanced computing|integrated circuits?|microelectronics",
    "energy": r"petroleum|crude oil|natural gas|oilfield|oil tankers?",
    "materials": r"alumin(?:um|ium)|steel|critical minerals?|rare earths?|copper",
    "industrials": r"aircraft|aerospace|shipbuilding|maritime|machine tools?",
    "financials": r"banks?|banking|financial institutions?|payment systems?",
    "consumer discretionary": r"automobiles?|passenger vehicles?|automotive",
}
POLICY_TOPIC = r"\b(export controls?|exports?|trade restrictions?|tariffs?|duties|sanctions?|embargo(?:es)?|licenses?|importation|imports?)\b"
_PUBLIC_BYTES = 384_000
_TIMEOUT = 4.0
_caches = {name: OrderedDict() for name in ("sec", "fed", "register", *ISSUERS)}
_locks = {name: threading.Lock() for name in _caches}
_locks["sec"] = sec._gate
_next = dict.fromkeys(_caches, 0.0)


def _day(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _after_day(value):
    return datetime.combine(value + timedelta(days=1), day_time.min, EASTERN).astimezone(UTC)


async def _cached(provider, key, load, ttl=300):
    """Serialize cache misses across threads/event loops; bound lock and I/O waits."""
    lock, cache = _locks[provider], _caches[provider]
    deadline = time.monotonic() + _TIMEOUT
    while not lock.acquire(False):
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.025)
    try:
        now = time.monotonic()
        if key in cache and now < cache[key][0]:
            cache.move_to_end(key)
            return cache[key][1]
        # SEC's shared _json spaces all requests under its process-wide gate.
        if now < _next[provider]:
            return None
        if provider != "sec":
            _next[provider] = now + 1.0
        try:
            data = await asyncio.wait_for(load(), _TIMEOUT)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                retry = exc.response.headers.get("retry-after", "")
                seconds = int(retry) if re.fullmatch(r"\d{1,7}", retry) else 60
                _next[provider] = time.monotonic() + max(60, seconds)
            data = None
        except sec._Unavailable as exc:
            if str(exc) == "rate_limited":
                _next[provider] = time.monotonic() + 60
            data = None
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, OverflowError,
                ElementTree.ParseError, RecursionError):
            data = None
        cache[key] = (time.monotonic() + (ttl if data is not None else 60), data)
        cache.move_to_end(key)
        while len(cache) > 64:
            cache.popitem(last=False)
        return data
    finally:
        lock.release()


def _filings(data, cik):
    if str(data.get("cik", "")).lstrip("0") != str(cik):
        return []
    recent = data["filings"]["recent"]
    keys = ("accessionNumber", "form", "filingDate")
    size = len(recent["form"])
    if size > 20_000 or any(not isinstance(recent[k], list) or len(recent[k]) != size for k in keys):
        return []
    def column(key, index):
        values = recent.get(key)
        return values[index] if isinstance(values, list) and index < len(values) else None

    observed = datetime.now(UTC)
    rows = []
    for i, form in enumerate(recent["form"]):
        if not isinstance(form, str) or form.removesuffix("/A") not in FORMS:
            continue
        acc = recent["accessionNumber"][i]
        filed = _day(recent["filingDate"][i])
        if not filed or not isinstance(acc, str) or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", acc):
            continue
        # EDGAR acceptance can precede dissemination, including overnight.
        # Earlier same-day use requires actually having observed the filing.
        available = _after_day(filed)
        if filed <= observed.astimezone(EASTERN).date():
            available = min(available, observed)
        accepted = column("acceptanceDateTime", i)
        if accepted:
            try:
                available = max(instant(accepted), available)
            except (ValueError, TypeError, OverflowError):
                continue
        codes = str(column("items", i) or "").split(",")
        events = [ITEMS[c.strip()] for c in codes if c.strip() in ITEMS] if form.startswith("8-K") else []
        kind = "earnings" if ITEMS["2.02"] in events else "announcement" if events else "filing"
        summary = ", ".join(events) if events else f"The issuer filed Form {form} on {filed}."
        rows.append({"id": f"sec:{acc}", "title": f"Form {form}" + (f" · {events[0]}" if events else ""),
                     "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{acc}-index.html",
                     "source": "SEC EDGAR", "published_at": available.isoformat(), "kind": kind,
                     "summary": summary, "acc": acc, "form": form, "end": column("reportDate", i), "filed": filed})
    return sorted(rows, key=lambda r: r["published_at"], reverse=True)[:200]


def _concept(data, cik, tag):
    if (str(data.get("cik", "")).lstrip("0") != str(cik) or data.get("tag") != tag
            or data.get("taxonomy") != "us-gaap"):
        return []
    rows = data.get("units", {}).get("USD", [])
    if not isinstance(rows, list):
        return []
    newest = sorted((r for r in rows if isinstance(r, dict) and _day(r.get("filed"))),
                    key=lambda r: r["filed"], reverse=True)[:512]
    return [{k: r.get(k) for k in ("accn", "filed", "form", "start", "end", "val")} for r in newest]


def _reported_amount(rows, filing):
    # Join to the exact accession and reported period. A later restatement of
    # the same period belongs only to the later filing. Prefer a standalone
    # quarter for a quarterly filing and the fiscal year for an annual filing.
    candidates = {}
    end = _day(filing["end"])
    if not end or end > filing["filed"]:
        return None
    for row in rows:
        start = _day(row.get("start"))
        value = row.get("val")
        if (row.get("accn") != filing["acc"] or row.get("form") != filing["form"] or
                _day(row["filed"]) != filing["filed"] or row.get("end") != filing["end"] or
                not start or not 60 <= (end - start).days <= 380 or type(value) not in (int, float)
                or not -1e18 <= value <= 1e18 or not math.isfinite(value)):
            continue
        candidates.setdefault(start, set()).add(value)
    if candidates:
        start = min(candidates) if filing["form"].startswith("10-K") else max(candidates)
        values = candidates[start]
        if len(values) == 1:
            return f"USD {next(iter(values)):,} ({start} to {end})"
    return None


async def _company(symbol, cutoff):
    agent = os.getenv("STOCK_COMP_SEC_USER_AGENT", "").strip()
    if not (0 < len(agent) <= 256 and agent.isascii() and agent.isprintable()
            and re.search(r"[^\s@]+@[^\s@]+\.[^\s@]+", agent)):
        return []
    identity = hashlib.sha256(agent.encode()).digest()
    deadline = time.monotonic() + 10
    async def read(key, url, parse, ttl=300):
        async def load():
            async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False,
                    headers={"User-Agent": agent, "Accept-Encoding": "identity"}) as client:
                return parse(await sec._json(client, url))
        try:
            return await asyncio.wait_for(_cached("sec", (identity, key), load, ttl), deadline - time.monotonic())
        except TimeoutError:
            return None

    mapping = await read("tickers", sec._TICKERS_URL, sec._mapping, 86400)
    try:
        cik = sec._resolve(mapping or {}, symbol)
    except sec._Unavailable:
        return []
    filings = await read(cik, f"https://data.sec.gov/submissions/CIK{cik:010d}.json", lambda d: _filings(d, cik))
    eligible = [dict(r) for r in filings or [] if cutoff - timedelta(days=400) <= instant(r["published_at"]) <= cutoff]
    reports = [r for r in eligible if r["form"].removesuffix("/A") in {"10-Q", "10-K"}][:2]
    if reports:
        for tag, label in CONCEPTS.items():
            url = f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{tag}.json"
            facts = await read((cik, tag), url, lambda d: _concept(d, cik, tag))
            for filing in reports:
                amount = _reported_amount(facts or [], filing)
                if amount:
                    filing.update(kind="financial_fact", summary=f"{filing['summary']} {label}: {amount}.")
    # Keep the latest financial results and earnings disclosure in a busy filing window.
    earnings = next((r for r in eligible if r["kind"] == "earnings"), None)
    priority = reports[:1] + ([earnings] if earnings else [])
    by_accession = {r["acc"]: r for r in priority + eligible}
    return list(by_accession.values())[:5]


async def _news(symbol, cutoff):
    items, _ = await research_news.load_news(symbol, cutoff)
    result = []
    for item in items:
        at = instant(item["published_at"])
        # The existing adapter normalizes date-only published_utc to 00:00Z.
        if at.time() == day_time.min:
            at += timedelta(days=1)
        if at <= cutoff:
            result.append({**item, "id": "news:" + hashlib.sha256(item["url"].encode()).hexdigest()[:32],
                           "published_at": at.isoformat(), "kind": "news",
                           "summary": f"Licensed publisher headline for {symbol}. {item['basis']}."})
    return bounded_evidence(result, cutoff)[:2]


async def _public_body(url, params=None, limit=None):
    if url not in (FED, REGISTER) and not any(url == feed for _, feed, _ in ISSUERS.values()):
        raise ValueError("Unknown public evidence endpoint")
    limit = _PUBLIC_BYTES if limit is None else limit
    async with httpx.AsyncClient(timeout=3, follow_redirects=False, trust_env=False) as client:
        async with client.stream("GET", url, params=params, headers={"Accept-Encoding": "identity"}) as response:
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("Unsupported encoding")
            if int(response.headers.get("content-length", 0)) > limit:
                raise ValueError("Oversized feed")
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=32768):
                if len(body) + len(chunk) > limit:
                    raise ValueError("Oversized feed")
                body.extend(chunk)
            return bytes(body)


def _xml(body):
    body = body.decode("utf-8-sig")
    if "<!DOCTYPE" in body or "<!ENTITY" in body:
        raise ValueError("Unsupported feed")
    return ElementTree.fromstring(body)


def _rss_time(value):
    return instant(parsedate_to_datetime(value or ""))


async def _issuer(symbol, cutoff):
    if symbol not in ISSUERS:
        return []
    source, url, article_pattern = ISSUERS[symbol]
    async def load():
        root = _xml(await _public_body(url, limit=1_000_000))
        releases = []
        entries = root.findall(ATOM + "entry") if symbol == "AAPL" else root.findall("./channel/item")
        for entry in entries[:50]:
            try:
                if symbol == "AAPL":
                    at = instant(entry.findtext(ATOM + "updated"))
                    link = next((n.get("href") for n in entry.findall(ATOM + "link")
                                 if n.get("rel", "alternate") == "alternate"), None)
                    title, excerpt = (entry.findtext(ATOM + key) for key in ("title", "content"))
                else:
                    at = _rss_time(entry.findtext("pubDate"))
                    if entry.findtext("modDate"):
                        at = max(at, _rss_time(entry.findtext("modDate")))
                    if entry.findtext(ATOM + "updated"):
                        at = max(at, instant(entry.findtext(ATOM + "updated")))
                    title, link = entry.findtext("title"), entry.findtext("link")
                    excerpt = entry.findtext("subtitle") or entry.findtext("description")
            except (TypeError, ValueError, OverflowError):
                continue
            if not title or not link or not re.fullmatch(article_pattern, link, re.ASCII):
                continue
            excerpt = " ".join(re.sub(r"<[^>]*>", " ", html.unescape((excerpt or "")[:1600])).split())
            reports_results = re.match(r"^(?:apple|nvidia|microsoft) (?:reports\b.*\b(?:results|earnings|revenue)\b|announces financial results for\b)", title, re.I)
            kind = "earnings" if reports_results else "announcement"
            releases.append({"id": f"issuer:{symbol}:" + hashlib.sha256(link.encode()).hexdigest()[:24],
                             "title": title[:240], "url": link, "source": source, "published_at": at.isoformat(),
                             "kind": kind, "summary": f"Issuer-reported announcement. {excerpt[:300]}"})
        return releases
    rows = await _cached(symbol, "releases", load, 900)
    eligible = (r for r in rows or [] if cutoff - timedelta(days=90) <= instant(r["published_at"]) <= cutoff)
    return bounded_evidence(eligible, cutoff)[:3]


async def _fed():
    root = _xml(await _public_body(FED))
    releases = []
    for item in root.findall("./channel/item")[:50]:
        title = item.findtext("title") or ""
        url = item.findtext("link") or ""
        if (not re.fullmatch(r"https://www\.federalreserve\.gov/newsevents/pressreleases/monetary\d{8}[a-z]\.htm", url)
                or not re.search(r"FOMC statement|minutes of the Federal Open Market Committee|discount rate meetings", title, re.I)):
            continue
        try:
            at = _rss_time(item.findtext("pubDate"))
        except (TypeError, ValueError, OverflowError):
            continue
        releases.append({"id": "fed:" + url.rsplit("/", 1)[1][:-4], "source": "Federal Reserve Board",
                         "title": title, "url": url, "published_at": at.isoformat(), "kind": "macro",
                         "summary": "US monetary policy release relevant to interest rates and financing costs."})
    return releases


async def _register(day):
    params = {"conditions[agencies][]": AGENCIES, "conditions[publication_date][gte]": str(day - timedelta(days=45)),
              "conditions[publication_date][lte]": str(day), "per_page": 60, "order": "newest"}
    data = json.loads(await _public_body(REGISTER, params))
    releases = []
    for row in data["results"][:60]:
        if not isinstance(row, dict):
            continue
        published, number = _day(row.get("publication_date")), row.get("document_number")
        if not published or not isinstance(number, str) or not re.fullmatch(r"\d{4}-\d{4,6}", number):
            continue
        agency = next((a.get("name") for a in row.get("agencies") or [] if isinstance(a, dict)
                       and a.get("slug") in AGENCIES and isinstance(a.get("name"), str)), None)
        title, abstract = row.get("title"), row.get("abstract") or ""
        if not agency or not isinstance(title, str) or not isinstance(abstract, str):
            continue
        if (re.search(r"\b(?:meeting notice|notice of (?:a |open |closed )?meeting|information collection|paperwork reduction)\b", title, re.I)
                or not re.search(POLICY_TOPIC, title + " " + abstract[:800], re.I)):
            continue
        releases.append({"id": f"fr:{number}", "source": f"{agency} · Federal Register", "title": title,
                         "url": f"https://www.govinfo.gov/content/pkg/FR-{published}/pdf/{number}.pdf",
                         "published_at": _after_day(published).isoformat(), "kind": "geopolitical",
                         "summary": f"{row.get('type') or 'Document'}. {abstract[:400] or title}"})
    return releases


async def _policy(sector, cutoff):
    sector = sector.strip().lower() if isinstance(sector, str) else ""
    sector = SECTOR_ALIASES.get(sector, sector)
    reads = []
    if sector in RATE_SECTORS:
        reads.append(_cached("fed", "monetary", _fed, 900))
    if sector in TRADE_TOPICS:
        day = cutoff.astimezone(EASTERN).date()
        reads.append(_cached("register", day, lambda: _register(day), 900))
    rows = []
    for records in await asyncio.gather(*reads, return_exceptions=True):
        if isinstance(records, list):
            for r in records:
                if r["kind"] == "macro" or re.search(rf"\b(?:{TRADE_TOPICS[sector]})\b", r["title"] + " " + r["summary"], re.I):
                    rows.append(r)
    eligible = (r for r in rows if cutoff - timedelta(days=45) <= instant(r["published_at"]) <= cutoff)
    return bounded_evidence(eligible, cutoff)[:2]


async def fetch_evidence(ticker, *, as_of, sector=None) -> list[dict]:
    """Return up to 12 deduplicated evidence dictionaries newest first (UTC).

    as_of accepts an aware datetime or offset-bearing ISO timestamp. Each source
    can fail independently. SEC needs STOCK_COMP_SEC_USER_AGENT; licensed news
    uses the existing Massive authorization switches and key. NVDA, AAPL and
    MSFT have public issuer feeds. MSFT's scope is Azure product announcements.
    Missing feeds contribute no rows. An empty result does not establish that
    the issuer had no events. COVERAGE_NOTE is available for display alongside
    partial or empty results. Unknown sectors receive issuer-specific evidence only.
    """
    symbol = sec._symbol(ticker)
    cutoff = min(instant(as_of), datetime.now(UTC))
    if not symbol:
        return []
    if sector is None:
        sector = sector_for(symbol)
    results = await asyncio.gather(_company(symbol, cutoff), _news(symbol, cutoff),
                                   _issuer(symbol, cutoff), _policy(sector, cutoff), return_exceptions=True)
    return bounded_evidence([row for result in results if isinstance(result, list) for row in result], cutoff)
