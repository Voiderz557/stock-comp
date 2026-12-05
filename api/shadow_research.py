"""Read a prospective public export and join saved plans only within this request."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
import httpx

from api.auth import Principal, require_principal
from api.cloud_repository import _call_rpc, activity_history_enabled, cloud_repository_configured, selected_portfolio
from monitoring import shadow_comparison, storage

router = APIRouter()
FAMILIES = ("customer_spending", "warranty")
PRIMARY_START = datetime(2027, 4, 1, 4, tzinfo=timezone.utc)
EVENT_FIELDS = ("family", "issuer", "ticker", "accession", "peer", "published_at", "first_seen_at",
                "source", "tier", "classification", "reason", "evidence")
PAGE_SIZE = 40
MAX_PAGES = 32
IMPORT_BYTES = 2 * 1024 * 1024
IMPORT_EVENTS = 250
PUBLIC_FEED_URL = "https://stock-comp-private-preview.voider123.chatgpt.site/api/v1/research/shadow/feed"
STALE_AFTER = timedelta(hours=4)
PUBLIC_RETURNS = ("stock_return_pct", "spy_return_pct", "peer_return_pct")


def instant(value):
    if not isinstance(value, str):
        raise ValueError("Missing timestamp")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Missing timestamp offset")
    return stamp.astimezone(timezone.utc)


def empty_report(state):
    return dict(status=state, started_at=None, exported_at=None, last_scan_at=None, coverage={},
                events=[], event_count=None, omitted_invalid=0, events_truncated=False,
                history_status="not_requested", primary_statistics={})


def finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite export data")
    return number


def public_event(row, started, exported):
    event = {key: row[key] for key in EVENT_FIELDS}
    if not all(isinstance(event[key], str) and event[key].strip() for key in
               ("ticker", "issuer", "accession", "source", "reason")):
        raise ValueError("Incomplete event")
    if event["peer"] is not None and not isinstance(event["peer"], str):
        raise ValueError("Invalid peer")
    allowed = ("watch", "control", "unavailable", "positive" if event["family"] == "customer_spending" else "risk")
    if (event["family"] not in FAMILIES or event["classification"] not in allowed or
            event["tier"] not in ("exact", "proxy") or not isinstance(event["evidence"], dict)):
        raise ValueError("Invalid signal")
    seen = instant(event["first_seen_at"])
    source = urlsplit(event["source"])
    published = instant(event["published_at"])
    if (not started <= seen <= exported or published > seen or
            source.scheme != "https" or source.netloc != "www.sec.gov" or not source.path.startswith("/Archives/edgar/")):
        raise ValueError("Invalid filing clock or source")
    phase = "run_in" if min(published, seen) < PRIMARY_START else "prospective"
    if row.get("research_phase", phase) != phase:
        raise ValueError("Phase conflicts with the frozen cutoff")
    event["research_phase"] = phase
    event["market_outcome"] = row.get("market_outcome")
    return event


def load_feed():
    filename = os.environ.get("STOCK_COMP_SHADOW_FEED_FILE", "").strip()
    if not filename:
        return empty_report("not_configured")
    try:
        return parse_feed(Path(filename).read_bytes())
    except FileNotFoundError:
        return empty_report("not_configured")
    except OSError:
        return empty_report("incomplete")


async def fetch_public_feed():
    """Fetch only the vetted Sites export. This client carries no request identity."""
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
    async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as client:
        async with client.stream("GET", PUBLIC_FEED_URL, headers=headers) as response:
            if response.status_code == 404:
                return empty_report("not_configured")
            if (response.status_code != 200 or
                    response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json" or
                    response.headers.get("content-encoding", "identity").lower() != "identity"):
                return empty_report("incomplete")
            size = response.headers.get("content-length")
            if size is not None and not 0 < int(size) <= IMPORT_BYTES:
                return empty_report("incomplete")
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(chunk) + len(body) > IMPORT_BYTES:
                    return empty_report("incomplete")
                body.extend(chunk)
            if size is not None and len(body) != int(size):
                return empty_report("incomplete")
            return parse_feed(body, max_events=IMPORT_EVENTS)


async def hosted_feed():
    if (os.environ.get("STOCK_COMP_SHADOW_FEED_FILE", "").strip() or
            os.environ.get("STOCK_COMP_SHADOW_HOSTED_FEED", "").lower() != "true"):
        return await asyncio.to_thread(load_feed)
    try:
        return await asyncio.wait_for(fetch_public_feed(), timeout=8)
    except (TimeoutError, httpx.HTTPError, ValueError):
        return empty_report("incomplete")


def imported_event(row, started, exported):
    event = public_event(row, started, exported)
    if row.keys() - {*EVENT_FIELDS, "research_phase", "market_outcome"}:
        raise ValueError("Unexpected event fields")
    # The browser keeps the filing narrative and evidence for display.
    event.update(evidence={}, reason="Imported public filing")
    market = event["market_outcome"]
    if market is not None:
        if not isinstance(market, dict):
            raise ValueError("Invalid public outcome")
        for name in PUBLIC_RETURNS:
            value = market.get(name)
            if value is not None and (type(value) not in (float, int) or not math.isfinite(value)):
                raise ValueError("Invalid public return")
        fields = ("status", "ticker", "peer", "entry_session", "exit_session", "sessions", "bps_per_side", *PUBLIC_RETURNS)
        event["market_outcome"] = {key: market.get(key) for key in fields}
    return event


def parse_feed(data, *, local=False, max_events=None):
    try:
        raw = json.loads(data, parse_constant=finite_float, parse_float=finite_float)
        if type(raw["schema_version"]) is not int or raw["schema_version"] != 1 or not isinstance(raw["events"], list):
            raise ValueError("Invalid export")
        if max_events is not None and len(raw["events"]) > max_events:
            raise ValueError("Public feed exceeds the observation limit")
        if local:
            if len(raw["events"]) > IMPORT_EVENTS:
                raise HTTPException(413, "A public export can contain at most 250 observations.")
            if raw.keys() - {"schema_version", "exported_at", "started_at", "last_scan_at", "coverage",
                             "events", "event_count", "events_truncated"}:
                raise ValueError("Unexpected export fields")
        started, exported = instant(raw["started_at"]), instant(raw["exported_at"])
        now = datetime.now(timezone.utc)
        if not started <= exported <= now or (
                raw["last_scan_at"] is not None and not started <= instant(raw["last_scan_at"]) <= exported):
            raise ValueError("Invalid export clocks")
        report = empty_report("ok")
        report["export_stale"] = now - exported > STALE_AFTER
        report.update({key: raw[key] for key in ("started_at", "exported_at", "last_scan_at")})
        for family in FAMILIES:
            status = (raw.get("coverage") or {}).get(family) or {}
            coverage = {key: status.get(key) for key in ("last_success_at", "last_attempt_at", "scanned_through", "state", "error")}
            if not all(value is None or isinstance(value, str) for value in coverage.values()):
                raise ValueError("Invalid coverage")
            for key in ("last_success_at", "last_attempt_at", "scanned_through"):
                if coverage[key] is not None and not started <= instant(coverage[key]) <= exported:
                    raise ValueError("Invalid scan clock")
            if not coverage["state"] or (coverage["state"] == "ok" and not coverage["last_success_at"]):
                coverage["state"] = "incomplete"
            success = instant(coverage["last_success_at"]) if coverage["last_success_at"] else started
            through = instant(coverage["scanned_through"]) if coverage["scanned_through"] else success
            coverage["stale"] = now - min(success, through) > STALE_AFTER
            report["coverage"][family] = coverage
        report["stale"] = report["export_stale"] or any(c["stale"] for c in report["coverage"].values())
        for row in raw["events"]:
            try:
                event = imported_event(row, started, exported) if local else public_event(row, started, exported)
                report["events"].append(event)
            except (ValueError, KeyError, TypeError, AttributeError):
                if local:
                    raise
                report["omitted_invalid"] += 1
        report["events"].sort(key=lambda event: instant(event["first_seen_at"]), reverse=True)
        count = raw.get("event_count", len(raw["events"]))
        if type(count) is not int or count < len(raw["events"]):
            raise ValueError("Invalid event count")
        report.update(event_count=count, events_truncated=bool(raw.get("events_truncated") or count > len(raw["events"])))
        states = [row["state"] for row in report["coverage"].values()]
        if states == ["not_started", "not_started"] and not report["events"]:
            report["status"] = "pending"
        elif any(state != "ok" for state in states) or not report["last_scan_at"]:
            report["status"] = "incomplete"
        if report["omitted_invalid"] or report["events_truncated"]:
            report["status"] = "incomplete"
        return report
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        if local:
            raise HTTPException(422, "Choose a valid schema version 1 public-feed.json export.") from None
        return empty_report("incomplete")


async def saved_history(principal, account, latest, earliest):
    """Keyset pages pinned to the latest observation. Validate scope and nested row counts."""
    if not cloud_repository_configured():
        return None
    if await _call_rpc(principal.access_token, "selected_portfolio_id", {}) != account:
        raise HTTPException(403, "Portfolio access denied.")
    fields = "id,user_id,account_id,generated_at,created_at,market_as_of,status,stale_at,stale_reason,strategy_name,portfolio_snapshot,warnings"
    if activity_history_enabled():
        fields += ",invalidated_at"
    recs = "id,plan_id,ticker,recommended_action,status,factor_details,price_as_of,last_price,created_at"
    params = dict(select=f"{fields},recommendations({recs}),rec_count:recommendations(count)",
                  order="generated_at.desc,id.desc", limit=str(PAGE_SIZE),
                  account_id=f"eq.{account}", user_id=f"eq.{principal.user_id}",
                  generated_at=f"lte.{latest.isoformat()}", created_at=f"lte.{latest.isoformat()}")
    history = []
    previous = None
    for _ in range(MAX_PAGES):
        rows = await storage.request("GET", "plans", token=principal.access_token, params=params)
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
            return None
        if not rows:
            return history
        for row in rows:
            if row["account_id"] != account or row["user_id"] != principal.user_id:
                raise HTTPException(403, "Portfolio access denied.")
            generated, saved = instant(row["generated_at"]), instant(row["created_at"])
            key = (generated, str(UUID(row["id"])))
            if (previous is not None and key >= previous) or max(generated, saved) > latest:
                return None
            previous = key
            history.append((generated, saved, row))
        # Include any tied generation before stopping.
        if any(gen > previous[0] and max(gen, saved) <= earliest for gen, saved, _ in history):
            return history
        stamp, plan_id = previous[0].isoformat(), previous[1]
        params["or"] = f"(generated_at.lt.{stamp},and(generated_at.eq.{stamp},id.lt.{plan_id}))"
    return None


def match_plan(history, event):
    if history is None:
        return {"status": "history_incomplete"}, None
    seen = instant(event["first_seen_at"])
    matches = [item for item in history if max(item[0], item[1]) <= seen]
    if not matches:
        return {"status": "no_saved_plan"}, None
    generated, _, row = matches[0]
    if len(matches) > 1 and matches[1][0] == generated:
        return {"status": "ambiguous_generation"}, None
    reference = dict(status="snapshot_incomplete", saved_at=row["created_at"], generated_at=row["generated_at"],
                     strategy=row.get("strategy_name"), plan_id=row["id"])
    recs = row.get("recommendations")
    if (not isinstance(recs, list) or row.get("rec_count") != [{"count": len(recs)}] or
            any(not isinstance(rec, dict) or rec.get("plan_id") != row["id"] or not rec.get("created_at")
                or instant(rec["created_at"]) > seen for rec in recs)):
        return reference, None
    original = [r.get("recommended_action") for r in recs if r.get("ticker") == event["ticker"]]
    if not original:
        reference["saved_action"] = "NOT_LISTED"
    elif len(original) == 1 and original[0] in {"BUY", "SELL", "WAIT", "AVOID"}:
        reference["saved_action"] = original[0]
    # The migrated trigger timestamps the first departure from CURRENT. Legacy
    # stale_at alone cannot establish when a plan first became invalid.
    if row["status"] in ("STALE", "ARCHIVED") and row.get("invalidated_at") and instant(row["invalidated_at"]) > seen:
        row = {**row, "status": "CURRENT", "invalidated_at": None, "stale_at": None, "stale_reason": None}
    plan = shadow_comparison.normalize_cloud_plan(row, event["ticker"], seen)
    if plan is not None:
        reference.update(status="matched", action=plan["action"], quantity=plan["quantity"], allocation=plan["allocation"])
    return reference, plan


def primary_statistics(events):
    stats = {}
    for family, trigger in (("customer_spending", "positive"), ("warranty", "risk")):
        eligible = [e for e in events if (e["family"], e["classification"], e["tier"], e["research_phase"])
                    == (family, trigger, "exact", "prospective")]
        paired = [e["outcome"]["advisory_minus_plan_pp"] for e in eligible
                  if e["outcome"]["comparison_status"] == "scored" and e["outcome"]["advisory_minus_plan_pp"] is not None]
        stats[family] = dict(observed=len(eligible), paired=len(paired),
                             mean_difference_pp=sum(paired) / len(paired) if paired else None)
    return stats


def scoped_account(principal):
    if principal.is_demo or principal.is_anonymous or not principal.access_token:
        raise HTTPException(403, "Sign in to read shadow research.")
    account = selected_portfolio.get()
    if not account:
        raise HTTPException(422, "Select a portfolio to read shadow research.")
    return account


async def compare_report(report, principal, account, *, origin):
    report["origin"] = origin
    report["account_id"] = account
    events = report["events"]
    if not events:
        if origin == "hosted" and report["exported_at"]:
            report["primary_statistics"] = primary_statistics([])
        return report
    try:
        history = await asyncio.wait_for(saved_history(
            principal, account, instant(events[0]["first_seen_at"]), instant(events[-1]["first_seen_at"])
        ), timeout=20)
    except HTTPException as exc:
        if exc.status_code in (401, 403, 409):
            raise
        history = None
    except (TimeoutError, httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        history = None
    report["history_status"] = "available" if history is not None else "incomplete"
    asof = min(instant(report["exported_at"]), datetime.now(timezone.utc))
    for event in events:
        try:
            event["plan"], plan = match_plan(history, event)
        except (ValueError, KeyError, TypeError, OverflowError):
            event["plan"], plan = {"status": "snapshot_incomplete"}, None
        market = event.pop("market_outcome")
        outcome = shadow_comparison.comparison_from_market(event, plan, market or {}, asof)
        event["outcome"] = outcome
        # Expose only validated public fields, even if the input contains private-looking extras.
        event["market_outcome"] = {key: outcome[key] for key in (
            "status", "ticker", "peer", "entry_session", "exit_session", "sessions", "bps_per_side",
            "stock_return_pct", "spy_return_pct", "peer_return_pct", "stock_minus_spy_pp", "stock_minus_peer_pp")}
    if origin == "hosted":
        report["primary_statistics"] = primary_statistics(events)
    return report


@router.get("/v1/research/shadow")
async def shadow_report(principal: Principal = Depends(require_principal)):
    account = scoped_account(principal)
    return await compare_report(await hosted_feed(), principal, account, origin="hosted")


@router.post("/v1/research/shadow/compare")
async def compare_local_feed(request: Request, principal: Principal = Depends(require_principal)):
    """Compare an unverified public export in memory. No file or account writes."""
    account = scoped_account(principal)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send a JSON public filing export.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > IMPORT_BYTES:
            raise HTTPException(413, "The public export exceeds 2 MiB.")
        data.extend(chunk)
    report = await asyncio.to_thread(parse_feed, data, local=True)
    return await compare_report(report, principal, account, origin="local_unverified")
