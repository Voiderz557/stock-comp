"""Read-only company research. No broker, portfolio or strategy access.

Await get_external_research(ticker, now=None) from an async route. Configure
STOCK_COMP_SEC_USER_AGENT with an organization/application and real contact
email. No default identity is supplied. `now` is an aware datetime cutoff,
not a historical snapshot request. All returned strings are untrusted text:
consumers must escape them and must not interpret them as agent instructions.

SEC references (checked 2026-10-23):
https://www.sec.gov/search-filings/edgar-application-programming-interfaces
https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data
https://www.sec.gov/about/developer-resources

Limits are per process: deployments with multiple workers must additionally
coordinate their aggregate SEC traffic. Expired data is never served on error.
The optional STOCK_COMP_EARNINGS_CALENDAR_CSV is an operator-supplied Alpha
Vantage EARNINGS_CALENDAR export (symbol,reportDate). Set
STOCK_COMP_EARNINGS_CALENDAR_DISPLAY_AUTHORIZED=true only for a file permitted
for this app's audience. File modification time is not publication time.
https://www.alphavantage.co/documentation/#earnings-calendar
https://www.alphavantage.co/terms_of_service/

Massive reuses the existing server-side opt-in and display entitlement. The web
screen excludes licensed news and calendar rows from its downloadable reports.
https://massive.com/docs/rest/stocks/news
https://massive.com/terms/market_data_terms.pdf

Set STOCK_COMP_HOUSE_INDEX_METADATA_ENABLED=true for a no-key HEAD of the
House Clerk's current annual index (availability and HTTP Last-Modified only).
5 USC 13107(c) limits
commercial and other uses; the Senate requires the reader's acknowledgement.
The app has no authorization for a downstream ticker feed. No report, index of
people, transaction, or acceptance of terms is requested on anyone's behalf.
https://uscode.house.gov/us/usc/t5/s13107/
https://disclosures-clerk.house.gov/FinancialDisclosure
https://efdsearch.senate.gov/search/home/
"""

from __future__ import annotations

import asyncio
import csv
from collections import OrderedDict
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from zoneinfo import ZoneInfo

import httpx

PROVIDER_TIMEOUT = 8.0
MAX_BYTES = 5_000_000  # per response; at most two responses per SEC refresh
MAX_ITEMS = 20
MAX_CACHED_ITEMS = 200
SUCCESS_TTL = 300.0
FAILURE_TTL = 60.0
MAPPING_TTL = 86400.0
MAX_CACHE_ENTRIES = 128
_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_gate = threading.Lock()
_cache = OrderedDict()
_next_request = 0.0

# Form descriptions, not analysis of a filing's contents. References:
# https://www.sec.gov/file/readan8kpdf
# https://www.sec.gov/files/forms-3-4-5.pdf
# https://www.sec.gov/files/form144.pdf
_FORM_CONTEXT = {
    "10-K": "Annual company report. Review financial statements, business risks and management discussion; the form alone does not indicate good or bad results.",
    "10-Q": "Quarterly company report. Review financial results and changes in risks; the form alone does not indicate growth or decline.",
    "8-K": "Current report of company events. Read the reported items and exhibits to understand the event; this is not automatically an earnings announcement or a buy/sell signal.",
    "3": "Initial ownership disclosure by a corporate insider. This does not by itself show a new purchase or a politician's trade.",
    "4": "Change in a corporate insider's ownership. Transactions can include grants, gifts or other non-market activity; inspect transaction codes and footnotes before interpreting it as a purchase or sale. This is not a congressional trading disclosure.",
    "5": "Annual corporate-insider ownership disclosure for certain transactions. The filing date is not necessarily the transaction date; this is not a congressional trading disclosure.",
    "144": "Notice of a proposed securities sale under Rule 144. It does not confirm that a sale was completed or predict the stock's direction.",
}


def _form_context(form):
    amended = form.endswith("/A")
    base = form[:-2] if amended else form
    description = _FORM_CONTEXT.get(base, "SEC filing. Open the source document to understand its purpose; no directional interpretation is available from the form identifier alone.")
    prefix = "Amendment to an earlier filing; compare with the original. " if amended else ""
    return prefix + description + " General form guide only; the document contents have not been analyzed."


class _Unavailable(Exception):
    """Only fixed, public reason codes may be passed to this exception."""


def _symbol(value):
    if not isinstance(value, str) or len(value) > 16:
        return None
    value = value.strip().upper()
    return value if re.fullmatch(r"[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,4})?", value) else None


def _stamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # Date-only filing dates retain their date precision in output.
        if parsed.tzinfo is None:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return None
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _get(key):
    entry = _cache.get(key)
    if entry and time.monotonic() < entry[0]:
        _cache.move_to_end(key)
        return deepcopy(entry[1])
    _cache.pop(key, None)
    return None


def _put(key, value, ttl):
    _cache[key] = (time.monotonic() + ttl, deepcopy(value))
    _cache.move_to_end(key)
    while len(_cache) > MAX_CACHE_ENTRIES:
        _cache.popitem(last=False)


async def _json(client, url):
    global _next_request
    # Called only under _gate, including across threads/event loops.
    await asyncio.sleep(max(0, _next_request - time.monotonic()))
    _next_request = time.monotonic() + 0.2
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            raise _Unavailable("rate_limited" if response.status_code == 429 else "upstream_error")
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise _Unavailable("unsupported_encoding")
        size = response.headers.get("content-length")
        if size and (not size.isdigit() or int(size) > MAX_BYTES):
            raise _Unavailable("response_too_large")
        data = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=65536):
            if len(data) + len(chunk) > MAX_BYTES:
                raise _Unavailable("response_too_large")
            data.extend(chunk)
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            raise _Unavailable("invalid_response") from None
        if not isinstance(result, dict):
            raise _Unavailable("invalid_response")
        return result


def _mapping(data):
    result = {}
    for row in data.values():
        if not isinstance(row, dict):
            continue
        ticker = _symbol(row.get("ticker"))
        cik = str(row.get("cik_str", ""))
        if ticker and re.fullmatch(r"[0-9]{1,10}", cik) and int(cik) > 0:
            result.setdefault(ticker, set()).add(int(cik))
    if not result:
        raise _Unavailable("invalid_response")
    return result


def _resolve(mapping, ticker):
    # Prefer an exact match, then handle share-class dot/hyphen aliases.
    candidates = mapping.get(ticker)
    if candidates is None:
        candidates = set()
        for symbol, ciks in mapping.items():
            if symbol.replace(".", "-") == ticker.replace(".", "-"):
                candidates.update(ciks)
    if len(candidates) != 1:
        raise _Unavailable("ambiguous_ticker" if candidates else "ticker_not_found")
    return next(iter(candidates))


def _filings(data, cik):
    if str(data.get("cik", "")).lstrip("0") != str(cik):
        raise _Unavailable("invalid_response")
    filings = data.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    required = ("accessionNumber", "form", "filingDate")
    if not isinstance(recent, dict) or any(not isinstance(recent.get(k), list) for k in required):
        raise _Unavailable("invalid_response")
    count = len(recent["accessionNumber"])
    if count > 20000 or any(len(recent[k]) != count for k in required):
        raise _Unavailable("invalid_response")
    accepted = recent.get("acceptanceDateTime", [])
    if not isinstance(accepted, list):
        raise _Unavailable("invalid_response")
    fetched = datetime.now(timezone.utc).isoformat()
    items = []
    seen = set()
    for i in range(count):
        accession, form, filed = (recent[k][i] for k in required)
        acceptance = accepted[i] if i < len(accepted) else None
        published = acceptance if acceptance else filed
        if (not isinstance(accession, str) or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
                or not isinstance(form, str) or not re.fullmatch(r"[A-Za-z0-9 /.-]{1,40}", form)
                or not _stamp(published) or not _stamp(filed) or accession in seen):
            continue
        seen.add(accession)
        items.append({"id": f"sec:{accession}", "kind": "filing",
                      "title": f"Form {form}", "form": form, "source": "SEC EDGAR",
                      "summary": _form_context(form),
                      "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}-index.html",
                      "published_at": published, "filing_date": filed,
                      "fetched_at": fetched})
    # Keep the newest candidates, so cache memory is bounded independently of
    # an unusually prolific filer. Historical cutoffs may return fewer items.
    return sorted(items, key=lambda item: _stamp(item["published_at"]), reverse=True)[:MAX_CACHED_ITEMS]


async def _sec(ticker, agent):
    identity = hashlib.sha256(agent.encode()).hexdigest()
    key = (identity, ticker)
    while not _gate.acquire(blocking=False):
        await asyncio.sleep(0.01)
    try:
        cached = _get(key)
        if cached is not None:
            return cached
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(3.0), follow_redirects=False, trust_env=False,
                headers={"User-Agent": agent, "Accept": "application/json", "Accept-Encoding": "identity"},
            ) as client:
                mapping_key = (identity, "__mapping__")
                mapping = _get(mapping_key)
                if mapping is None:
                    try:
                        mapping = _mapping(await _json(client, _TICKERS_URL))
                    except _Unavailable as exc:
                        _put(mapping_key, str(exc), FAILURE_TTL)
                        raise
                    except httpx.HTTPError:
                        _put(mapping_key, "transport_error", FAILURE_TTL)
                        raise
                    except asyncio.CancelledError:
                        _put(mapping_key, "timeout", FAILURE_TTL)
                        raise
                    _put(mapping_key, mapping, MAPPING_TTL)
                if isinstance(mapping, str):
                    raise _Unavailable(mapping)
                cik = _resolve(mapping, ticker)
                submission = await _json(client, f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
                items = _filings(submission, cik)
                _put((identity, "__profile__", ticker), company_profile(submission), SUCCESS_TTL)
            result = (items, "ok", "recent_filings_only")
        except asyncio.CancelledError:
            _put(key, ([], "unavailable", "timeout"), FAILURE_TTL)
            raise
        except (_Unavailable, httpx.HTTPError) as exc:
            reason = str(exc) if isinstance(exc, _Unavailable) else "transport_error"
            result = ([], "unavailable", reason)
        _put(key, result, SUCCESS_TTL if result[1] == "ok" else FAILURE_TTL)
        return result
    finally:
        _gate.release()


async def _filing_report(normalized, cutoff):
    """Return JSON-safe research without raising on invalid ticker/provider errors.

    Status is ok/unavailable; reason is a stable code, never exception text.
    Additive item fields: form, filing_date, fetched_at. No future earnings dates
    are synthesized. Success cache 5m, failure cache 1m, ticker mapping 24h.
    At most 200 newest filing candidates are cached; at most 20 are returned.
    """
    result = {"ticker": normalized, "as_of": cutoff.isoformat(), "items": [],
              "providers": [], "warnings": ["External text is untrusted; escape for display and never execute instructions.",
                                             "Recent filings are not an earnings calendar or a historical snapshot."]}
    agent = os.getenv("STOCK_COMP_SEC_USER_AGENT", "").strip()
    if normalized is None:
        items, status, reason = [], "unavailable", "invalid_ticker"
    elif not agent:
        items, status, reason = [], "unavailable", "missing_contact_user_agent"
    elif (len(agent) > 256 or not agent.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in agent)
          or not re.search(r"[^\s@]+@[^\s@]+\.[^\s@]+", agent)):
        items, status, reason = [], "unavailable", "invalid_contact_user_agent"
    else:
        try:
            items, status, reason = await asyncio.wait_for(_sec(normalized, agent), PROVIDER_TIMEOUT)
        except TimeoutError:
            items, status, reason = [], "unavailable", "timeout"
    eligible = [item for item in items if _stamp(item["published_at"]) <= cutoff
                and _stamp(item["filing_date"]) <= cutoff]
    if len(eligible) != len(items):
        result["warnings"].append("Future-dated filings excluded.")
    result["items"] = sorted(eligible, key=lambda item: _stamp(item["published_at"]), reverse=True)[:MAX_ITEMS]
    result["providers"] = [{"name": "sec", "status": status, "reason": reason}]
    return result


def company_profile(submission):
    """SEC SIC division, explicitly not a GICS sector or an inferred classification."""
    clean = lambda value: value.strip()[:200] if isinstance(value, str) and value.strip() else None
    sic = str(submission.get("sic", ""))
    code = int(sic) if sic.isdigit() else -1
    divisions = ((100, 999, "Agriculture, forestry and fishing"), (1000, 1499, "Mining"),
                 (1500, 1799, "Construction"), (2000, 3999, "Manufacturing"),
                 (4000, 4999, "Transportation, communications and utilities"),
                 (5000, 5199, "Wholesale trade"), (5200, 5999, "Retail trade"),
                 (6000, 6799, "Finance, insurance and real estate"), (7000, 8999, "Services"))
    return {"name": clean(submission.get("name")), "industry": clean(submission.get("sicDescription")),
            "sector": next((label for low, high, label in divisions if low <= code <= high), None),
            "classification": "SEC SIC division (not GICS)", "source": "SEC EDGAR"}


def cached_company_profile(ticker):
    agent = os.getenv("STOCK_COMP_SEC_USER_AGENT", "").strip()
    return _get((hashlib.sha256(agent.encode()).hexdigest(), "__profile__", _symbol(ticker)))


async def get_company_facts(ticker):
    """Bounded SEC XBRL fetch; reuse the filing client's identity, gate and cache.

    Call after get_external_research so the validated ticker mapping is cached.
    Raw company facts are internal and must never be returned directly to clients.
    """
    agent = os.getenv("STOCK_COMP_SEC_USER_AGENT", "").strip()
    identity = hashlib.sha256(agent.encode()).hexdigest()
    symbol = _symbol(ticker)
    if not symbol or not agent:
        return None, "missing_configuration"
    while not _gate.acquire(blocking=False):
        await asyncio.sleep(0.01)
    key = (identity, "__facts__", symbol)
    try:
        cached = _get(key)
        if cached is not None:
            return cached
        mapping = _get((identity, "__mapping__"))
        if not isinstance(mapping, dict):
            return None, "ticker_mapping_unavailable"
        try:
            cik = _resolve(mapping, symbol)
            async with httpx.AsyncClient(timeout=httpx.Timeout(3.0), follow_redirects=False, trust_env=False,
                headers={"User-Agent": agent, "Accept": "application/json", "Accept-Encoding": "identity"}) as client:
                data = await _json(client, f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")
            if str(data.get("cik", "")).lstrip("0") != str(cik):
                raise _Unavailable("invalid_response")
            # Cache only the bounded concepts used by this feature, not a multi-MB
            # companyfacts document for every requested ticker.
            gaap = (data.get("facts") or {}).get("us-gaap") or {}
            selected = {}
            for tag in ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet", "NetIncomeLoss"):
                rows = ((gaap.get(tag) or {}).get("units") or {}).get("USD") or []
                rows = [row for row in rows if isinstance(row, dict) and isinstance(row.get("filed"), str)]
                selected[tag] = {"units": {"USD": [
                    {key: row.get(key) for key in ("start", "end", "filed", "val", "accn", "form")}
                    for row in sorted(rows, key=lambda row: row["filed"], reverse=True)[:200]]}}
            data = {"cik": cik, "facts": {"us-gaap": selected}}
            result = data, "ok"
        except (_Unavailable, httpx.HTTPError):
            result = None, "provider_unavailable"
        _put(key, result, SUCCESS_TTL if result[0] else FAILURE_TTL)
        return result
    except asyncio.CancelledError:
        _put(key, (None, "timeout"), FAILURE_TTL)
        raise
    finally:
        _gate.release()

def _feed(name, status, reason, items=()):
    return {"name": name, "status": status, "reason": reason}, list(items)


def _calendar_file(path, ticker, cutoff):
    """Read the expected date only. Optional prices, estimates and names stay private."""
    name = "Earnings calendar CSV"
    file = Path(path)
    if file.suffix.lower() != ".csv" or not file.is_file():
        raise ValueError("invalid_calendar")
    with file.open("rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 2_000_000:
            raise ValueError("invalid_calendar")
        modified = datetime.fromtimestamp(info.st_mtime, timezone.utc)
        if modified > cutoff or cutoff - modified > timedelta(days=7):
            return _feed(name, "unavailable", "calendar_snapshot_outdated")
        raw = handle.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("invalid_calendar")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    fields = reader.fieldnames or []
    if len(fields) != len(set(fields)) or not {"symbol", "reportDate"} <= set(fields):
        raise ValueError("invalid_calendar")
    events = set()
    for row in reader:
        if _symbol(row.get("symbol")) != ticker:
            continue
        event = row.get("reportDate") or ""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", event):
            raise ValueError("invalid_calendar")
        if date.fromisoformat(event) >= cutoff.astimezone(ZoneInfo("America/New_York")).date():
            events.add(event)
    items = [{"id": f"calendar:{ticker}:{event}", "kind": "earnings_estimate",
              "title": f"{ticker} expected earnings date", "source": "Alpha Vantage calendar CSV",
              "url": "https://www.alphavantage.co/documentation/#earnings-calendar",
              "published_at": None, "event_date": event, "file_modified_at": modified.isoformat(),
              "summary": "Provider estimate. The issuer may change the date."}
             for event in sorted(events)[:4]]
    return _feed(name, "ok", "expected_dates" if items else "no_upcoming_date", items)


async def _licensed_calendar(ticker, cutoff):
    name = "Earnings calendar CSV"
    if not ticker:
        return _feed(name, "unavailable", "invalid_ticker")
    path = os.getenv("STOCK_COMP_EARNINGS_CALENDAR_CSV")
    if not path or os.getenv("STOCK_COMP_EARNINGS_CALENDAR_DISPLAY_AUTHORIZED") != "true":
        return _feed(name, "unavailable", "calendar_not_configured")
    try:
        return await asyncio.wait_for(asyncio.to_thread(_calendar_file, path, ticker, cutoff), 3)
    except (OSError, ValueError, OverflowError, csv.Error, TimeoutError):
        return _feed(name, "unavailable", "calendar_file_unusable")


def _call_notices(body):
    # NVIDIA publishes its scheduled calls in dated newsroom RSS notices.
    # https://investor.nvidia.com/investor-resources/rss/default.aspx
    from hybrid_research.sources import ISSUERS, _xml, _rss_time
    root = _xml(body)
    if root.find("channel") is None:
        raise ValueError("invalid_feed")
    rows = []
    for item in root.findall("./channel/item")[:50]:
        title, link = item.findtext("title") or "", item.findtext("link") or ""
        if not re.fullmatch(r"NVIDIA Sets Conference Call for .{1,70} Financial Results", title, re.I):
            continue
        if not re.fullmatch(ISSUERS["NVDA"][2], link, re.ASCII):
            continue
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", item.findtext(k) or ""))[:4000]
                        for k in ("subtitle", "description", "content"))
        match = re.search(r"will host a conference call on\s+(?:[A-Za-z]+,\s+)?([A-Za-z]+)\.?\s+(\d{1,2})(?:,\s+(20\d{2}))?\b", text, re.I)
        if not match:
            continue
        try:
            published = _rss_time(item.findtext("pubDate"))
            updated = _rss_time(item.findtext("modDate")) if item.findtext("modDate") else published
            month, day, year = match.groups()
            month_num = datetime.strptime(month[:3].title(), "%b").month
            year_num = int(year) if year else published.year + (month_num < published.month)
            event = date(year_num, month_num, int(day))
        except (ValueError, TypeError, OverflowError):
            continue
        if not 0 <= (event - published.date()).days <= 100:
            continue
        clock = re.match(r",?\s+at\s+(1[0-2]|[1-9])(?::([0-5]\d))?\s*([ap])\.?m\.?\s+(?:PT|Pacific Time)\b",
                         text[match.end():], re.I)
        event_date = event.isoformat()
        if clock:
            hour, minute, period = clock.groups()
            hour = int(hour) % 12 + (12 if period.lower() == "p" else 0)
            event_date = datetime(event.year, event.month, event.day, hour, int(minute or 0),
                                  tzinfo=ZoneInfo("America/Los_Angeles")).astimezone(timezone.utc).isoformat()
        rows.append((max(published, updated), {"id": "issuer-call:" + event.isoformat(),
            "kind": "earnings_call", "title": "NVIDIA quarterly earnings call", "source": "NVIDIA Newsroom",
            "url": link, "published_at": published.isoformat(), "event_date": event_date,
            "summary": "Issuer-announced conference call to discuss quarterly financial results."}))
    return rows


async def _issuer_calendar(ticker, cutoff):
    name = "Issuer earnings calls"
    if ticker != "NVDA":
        return _feed(name, "unavailable", "issuer_calendar_not_covered")
    from hybrid_research.sources import ISSUERS, _cached, _public_body
    async def load():
        return _call_notices(await _public_body(ISSUERS[ticker][1], limit=1_000_000))
    try:
        rows = await asyncio.wait_for(_cached(ticker, "earnings_call_dates", load, 900), 5)
    except TimeoutError:
        rows = None
    if rows is None:
        return _feed(name, "unavailable", "upstream_error")
    today = cutoff.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()
    items = [item for available, item in rows if available <= cutoff and
             (item["event_date"] >= today if len(item["event_date"]) == 10 else _stamp(item["event_date"]) >= cutoff)]
    return _feed(name, "ok", "issuer_announced" if items else "no_upcoming_notice",
                 sorted(items, key=lambda item: item["event_date"])[:2])


async def _company_news(ticker, cutoff):
    from api.research_news import load_news
    name = "massive"
    if not ticker:
        return _feed(name, "unavailable", "invalid_ticker")
    if os.getenv("STOCK_COMP_MASSIVE_NEWS_ENABLED") != "true":
        return _feed(name, "unavailable", "news_disabled")
    if os.getenv("STOCK_COMP_MASSIVE_NEWS_DISPLAY_AUTHORIZED") != "true":
        return _feed(name, "unavailable", "display_permission_missing")
    if not os.getenv("STOCK_COMP_MASSIVE_API_KEY", "").strip():
        return _feed(name, "unavailable", "missing_news_configuration")
    rows, provider = await load_news(ticker, cutoff, issuer_only=True)
    if provider["status"] != "ok":
        return _feed(name, "unavailable", "news_provider_unavailable")
    items = []
    for row in rows:
        at = _stamp(row["published_at"])
        # The shared adapter normalizes date-only news to midnight UTC. Preserve
        # only the known day when the upstream clock precision is ambiguous.
        published = at.date().isoformat() if at.time() == datetime.min.time() else at.isoformat()
        items.append({key: row[key] for key in ("id", "title", "source", "url")} |
                     {"kind": "ticker_news", "published_at": published})
    return _feed(name, "ok", "ticker_articles" if items else "no_dated_articles", items)


_house_lock = threading.Lock()
_house_cache = {}


async def _house_index(ticker, cutoff):
    """Only archive response headers. No report bodies, person names or ticker lookups."""
    name = "House annual index"
    if not ticker or os.getenv("STOCK_COMP_HOUSE_INDEX_METADATA_ENABLED") != "true":
        return _feed(name, "unavailable", "house_index_disabled")
    # A current HTTP HEAD cannot establish historical archive availability.
    if abs((datetime.now(timezone.utc) - cutoff).total_seconds()) > 60:
        return _feed(name, "unavailable", "current_index_only")
    year = cutoff.astimezone(ZoneInfo("America/New_York")).year
    if not _house_lock.acquire(blocking=False):
        return _feed(name, "unavailable", "index_busy")
    try:
        cached = _house_cache.get(year)
        if cached and time.monotonic() < cached[0]:
            return deepcopy(cached[1])
        url = f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False) as client:
                response = await asyncio.wait_for(client.head(url), 4)
            mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if response.status_code != 200 or mime not in {"application/zip", "application/x-zip-compressed", "application/octet-stream"}:
                result = _feed(name, "unavailable", "index_headers_unavailable")
            else:
                try:
                    stamp = parsedate_to_datetime(response.headers.get("last-modified", ""))
                    modified = stamp.astimezone(timezone.utc).isoformat() if stamp.tzinfo and stamp <= cutoff else None
                except (ValueError, TypeError, OverflowError):
                    modified = None
                result = _feed(name, "ok", "index_headers_only")
                result[0].update(index_year=year, index_updated_at=modified)
        except (TimeoutError, httpx.HTTPError):
            result = _feed(name, "unavailable", "index_headers_unavailable")
        _house_cache.clear()
        ttl = SUCCESS_TTL if result[0]["status"] == "ok" else FAILURE_TTL
        _house_cache[year] = (time.monotonic() + ttl, deepcopy(result))
        return result
    finally:
        _house_lock.release()


async def get_external_research(ticker, now=None):
    """Keep items filing-only for existing opinion callers. New feeds are additive."""
    cutoff = now if now is not None else datetime.now(timezone.utc)
    if not isinstance(cutoff, datetime) or cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    cutoff = cutoff.astimezone(timezone.utc)
    symbol = _symbol(ticker)
    report, issuer, calendar, news, house = await asyncio.gather(
        _filing_report(symbol, cutoff), _issuer_calendar(symbol, cutoff),
        _licensed_calendar(symbol, cutoff), _company_news(symbol, cutoff), _house_index(symbol, cutoff))
    report["supplemental_items"] = []
    for provider, items in (issuer, calendar, news, house):
        report["providers"].append(provider)
        report["supplemental_items"].extend(items)
    report["providers"].append({"name": "Congressional disclosures", "status": "unavailable",
                                "reason": "official_directory_only"})
    return report
