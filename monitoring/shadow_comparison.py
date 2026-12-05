"""Prospective paper comparisons using frozen plan evidence and caller-supplied adjusted Open.

The caller selects the account and freezes the normalized row at first observation.
All returns are percentages of one equal-notional marginal slice, with cash at zero
and 5 bp on each side of a long. Alpha and differences are percentage points. These
are advisory comparisons at snapshot constraints, never fills or portfolio P&L.
For an incremental spend the sizing check uses the cost of one share at the saved
quote, after all plan buys and fees. For a veto it uses the existing funded buy.
The subsequent adjusted opens measure returns, not nominal share affordability.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

import pandas as pd

from api.recommendation_journal import _CLOSED, _HOLIDAYS
from config import MAX_POSITION_VALUE, MIN_STOCK_PRICE

ET = ZoneInfo("America/New_York")
FEE = 5 / 10_000
HORIZON = 63
# Published NYSE 13:00 closes within the API journal's bounded calendar.
EARLY_CLOSES = set("2025-07-03 2025-11-28 2025-12-24 2026-11-27 2026-12-24 "
                   "2027-11-26 2028-07-03 2028-11-24".split())


def _instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None or pd.isna(value):
        raise ValueError("An observation requires an offset-aware timestamp")
    return value.astimezone(timezone.utc)


def _symbol(value):
    symbol = value.strip().upper() if isinstance(value, str) else ""
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,15}", symbol):
        raise ValueError("Invalid ticker")
    return symbol


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


def _session(day):
    if day.year not in _HOLIDAYS:
        raise ValueError("Date outside verified XNYS calendar")
    return day.weekday() < 5 and day not in _CLOSED


def _window(seen):
    day = seen.astimezone(ET).date()
    sessions = []
    while len(sessions) < HORIZON + 2:
        if _session(day) and datetime.combine(day, time(9, 30), ET) > seen:
            sessions.append(day)
        day += timedelta(days=1)
    return sessions[1:]  # One full waiting session; 64 opens for 63 holding intervals.


def outcome_window(first_seen_at: str) -> tuple[date, date]:
    """XNYS entry and exit dates. Raise ValueError for naive or out-of-calendar input."""
    days = _window(_instant(first_seen_at))
    return days[0], days[-1]


def _last_close(stamp):
    local = stamp.astimezone(ET)
    day = local.date()
    closing_hour = 13 if day.isoformat() in EARLY_CLOSES else 16
    if local.time() < time(closing_hour):
        day -= timedelta(days=1)
    while not _session(day):
        day -= timedelta(days=1)
    return day


def _bar_day(value):
    # Some serializers emit date labels, others emit the same label with a time.
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        except ValueError:
            pass
    return None


def _plan_base(row, ticker, known_at, session):
    generated, known = _instant(row["generated_at"]), _instant(known_at)
    # Daily market_as_of can be serialized at UTC midnight or end-of-day by
    # the plan builder. Its date is the bar label, not a publication timestamp.
    day = _bar_day(session)
    if (generated > known or day != _last_close(known) or day != _last_close(generated)
            or row.get("id") in (None, "") or row.get("stale_reason")
            or any(row.get(k) for k in ("stale_at", "revised_at", "invalidated_at"))
            or any(_instant(row[k]) > known for k in ("created_at", "updated_at") if row.get(k))
            or (row.get("updated_at") and _instant(row["updated_at"]) > generated)):
        return None
    return dict(plan_id=row["id"], ticker=_symbol(ticker), generated_at=generated.isoformat(),
                market_session=day.isoformat(), action="UNKNOWN", quantity=None, allocation=None,
                price=None, cash=None, cash_after=None, remaining_capacity_after=None,
                eligible=None, held_long_quantity=None, held_short_quantity=None,
                holdings_known=False, minimum_price=MIN_STOCK_PRICE)


def _positions(plan, positions):
    if not isinstance(positions, list):
        return
    long_qty = short_qty = 0.0
    for row in positions:
        side, qty = row.get("side"), _number(row.get("quantity"))
        ticker = _symbol(row["ticker"])
        if side not in {"LONG", "SHORT"} or not qty:
            return
        if ticker == plan["ticker"]:
            if side == "LONG":
                long_qty += qty
            else:
                short_qty += qty
    plan.update(holdings_known=True, held_long_quantity=long_qty, held_short_quantity=short_qty)
    if any(row["side"] == "SHORT" for row in positions):
        plan["eligible"] = False  # No reconciled spare cash/capacity can be inferred.


def _dated_price(row, plan):
    if _bar_day(row.get("price_as_of")) == date.fromisoformat(plan["market_session"]):
        return _number(row.get("price"))
    return None


def _action(raw, plan):
    if raw in {"BUY", "SELL", "SHORT", "AVOID"}:
        return raw
    if raw in {"REVIEW EXIT", "REVIEW_SELL"}:
        return "SELL" if plan["held_long_quantity"] else "UNKNOWN"
    if raw in {"KEEP", "HOLD", "WAIT"}:
        if plan["held_short_quantity"]:
            return "SHORT"
        if plan["held_long_quantity"]:
            return "HOLD"
        return "WAIT" if raw == "WAIT" else "UNKNOWN"
    return "UNKNOWN"


def _recs(plan, recs):
    if not isinstance(recs, list):
        return
    matched = [r for r in recs if _symbol(r["ticker"]) == plan["ticker"]]
    proposed = [r for r in matched if r["action"] == "BUY"]
    if not matched:
        plan["action"] = "NOT_LISTED"
        return
    if len(proposed) > 1 or (plan["held_long_quantity"] and plan["held_short_quantity"]):
        return
    actions = {_action(r["action"], plan) for r in matched}
    if proposed and actions <= {"BUY", "HOLD"}:
        row = proposed[0]
        price = _dated_price(row, plan)
        plan.update(action="BUY", quantity=_number(row.get("quantity")),
                    allocation=_number(row.get("allocation")), price=price)
        if plan["eligible"] is None and price is not None:
            plan["eligible"] = price >= plan["minimum_price"]
    elif len(actions) == 1:
        plan.update(action=actions.pop(), price=_dated_price(matched[0], plan))


def local_plan_at(db_path: Path, known_at: datetime, ticker: str) -> dict | None:
    """Latest saved generation at observation, using a single read-only transaction.

    Missing resources, tied generations and mutable invalidation/dismissal records
    fail closed. Never initialize storage, create directories or query today's ledger.
    """
    try:
        path = Path(db_path)
        if not path.is_file():
            return None
        known = _instant(known_at)
        # Read-only SQLite can create shared-memory sidecars for WAL databases.
        # The desktop store uses rollback journaling. Decline WAL and hot journals.
        with path.open("rb") as f:
            if f.read(20)[18:20] != b"\x01\x01":
                return None
        if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")):
            return None
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            previous = [(_instant(r["generated_at"]), r["id"]) for r in
                        db.execute("SELECT id, generated_at FROM trading_plans")]
            previous = sorted((stamp, key) for stamp, key in previous if stamp <= known)
            if not previous or (len(previous) > 1 and previous[-2][0] == previous[-1][0]):
                return None
            key = previous[-1][1]
            row = dict(db.execute("SELECT * FROM trading_plans WHERE id=?", (key,)).fetchone())
            if row.get("needs_regeneration") != 0:
                return None
            plan = _plan_base(row, ticker, known, row["price_session_end"])
            if plan is None:
                return None
            rows = [dict(r) for r in db.execute(
                "SELECT ticker, section, action, status, position_id, direction, quantity, "
                "allocation, price, price_as_of FROM plan_recommendations WHERE plan_id=?", (key,))]
        if any(r["status"] != "OPEN" or r["section"] not in {"BUY", "HOLDING"} for r in rows):
            return None
        snapshot = json.loads(row["account_snapshot"])
        plan.update(cash=_number(snapshot.get("Cash")), cash_after=_number(row["cash_after"]),
                    remaining_capacity_after=_number(row["remaining_capacity_after"]))
        holdings = [r for r in rows if r["section"] == "HOLDING"]
        ids = snapshot.get("Open Position IDs")
        if isinstance(ids, list) and len(set(ids)) == len(ids) and sorted(ids) == sorted(
                r["position_id"] for r in holdings):
            _positions(plan, [dict(r, side=r["direction"]) for r in holdings])
        allocations = [_number(r["allocation"]) for r in rows if r["section"] == "BUY"]
        cash, capacity = plan["cash"], _number(row["remaining_capacity_before"])
        if (None in allocations or None in (cash, capacity, plan["cash_after"], plan["remaining_capacity_after"])
                or not math.isclose(cash - sum(allocations), plan["cash_after"], abs_tol=.01)
                or not math.isclose(capacity - sum(allocations), plan["remaining_capacity_after"], abs_tol=.01)):
            plan["eligible"] = False
        _recs(plan, rows)
        return plan
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def normalize_cloud_plan(row: dict, ticker: str, known_at: datetime) -> dict | None:
    """Normalize one account-scoped plans row with its full nested recommendations.

    Use the stored generation portfolio_snapshot and recommendation factor_details.
    A history projection omitting quantities/positions leaves those fields unknown.
    Caller must link the latest generation at known_at before invoking this adapter.
    Raw notes, position IDs, account identifiers and factor details never leave here.
    """
    try:
        if row.get("status") != "CURRENT" or row.get("needs_regeneration"):
            return None
        plan = _plan_base(row, ticker, known_at, row["market_as_of"])
        if plan is None:
            return None
        snap = row.get("portfolio_snapshot") or {}
        plan["cash"] = _number(snap.get("cash", row.get("cash_at_generation")))
        minimum = _number(snap.get("minimum_stock_price", MIN_STOCK_PRICE))
        if minimum is None:
            return None
        plan["minimum_price"] = max(MIN_STOCK_PRICE, minimum)
        _positions(plan, snap.get("positions"))
        raw = row.get("recommendations")
        if not isinstance(raw, list):
            return plan
        recs, reserved = [], 0.
        for r in raw:
            if (r.get("status") != "OPEN" or r.get("plan_id", row["id"]) != row["id"]
                    or any(r.get(k) for k in ("revised_at", "invalidated_at"))
                    or any(_instant(r[k]) > _instant(known_at) for k in ("created_at", "updated_at") if r.get(k))
                    or (r.get("updated_at") and _instant(r["updated_at"]) > _instant(r.get("created_at", row["generated_at"])))):
                return None
            factors = r.get("factor_details") or {}
            rec = dict(ticker=_symbol(r["ticker"]), action=r.get("recommended_action", r.get("action")),
                       quantity=_number(factors.get("Proposed Quantity")), allocation=_number(factors.get("Proposed Allocation")),
                       price=r.get("last_price", r.get("price")), price_as_of=r.get("price_as_of"))
            recs.append(rec)
            if rec["action"] == "BUY":
                reserved = None if reserved is None or not rec["allocation"] else reserved + rec["allocation"]
            review = factors.get("Holding Review")
            if review is not None:
                expected = "REVIEW EXIT" if rec["action"] == "SELL" else "KEEP"
                if not isinstance(review, dict) or review.get("Action") != expected:
                    rec["action"] = "UNKNOWN"
            if rec["ticker"] == plan["ticker"] and (
                    factors.get("Blocked Bullish Idea") or factors.get("Research Only — Below $5")):
                plan["eligible"] = False
        if len({r["ticker"] for r in recs}) != len(recs):
            return None
        if any(str(w).startswith("Paper actions unavailable:") for w in row.get("warnings") or []):
            plan["eligible"] = False
        if reserved is not None and plan["cash"] is not None and reserved <= plan["cash"]:
            plan["cash_after"] = plan["cash"] - reserved
        plan["remaining_capacity_after"] = _number(snap.get("remaining_capacity_after"))
        if plan["holdings_known"]:
            quotes = {r["ticker"]: _dated_price(r, plan) for r in recs}
            gross = 0.
            for p in snap["positions"]:
                mark = quotes.get(_symbol(p["ticker"]))
                if not mark:
                    plan["eligible"] = False
                    break
                gross += mark * _number(p["quantity"])
            else:
                capital = _number(snap.get("starting_capital"))
                if capital is not None and reserved is not None:
                    free = max(0., capital - gross - reserved)
                    saved = plan["remaining_capacity_after"]
                    plan["remaining_capacity_after"] = free if saved is None else min(saved, free)
                    if capital < gross + reserved:
                        plan["eligible"] = False
        _recs(plan, recs)
        diag = (snap.get("candidate_diagnostics") or {}).get(plan["ticker"], {})
        if diag.get("status") in {"ALLOCATION_BLOCKED", "UNAVAILABLE"}:
            plan["eligible"] = False
        elif (plan["eligible"] is None and diag.get("status") == "NOT_SELECTED"
              and _number(diag.get("candidate_rank_score")) is not None):
            # Dated, ranked, in-universe; other portfolio constraints are separate.
            plan["price"] = _dated_price(diag, plan)
            if plan["price"] is not None:
                plan["eligible"] = plan["price"] >= plan["minimum_price"]
        return plan
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None


_RETURN_KEYS = ("stock_return_pct", "peer_return_pct", "spy_return_pct", "stock_minus_spy_pp",
                "stock_minus_peer_pp", "plan_return_pct", "advisory_return_pct", "plan_alpha_spy_pp",
                "advisory_alpha_spy_pp", "advisory_minus_plan_pp", "improvement_pp")


def _market_window(event, plan, asof):
    out = dict.fromkeys(_RETURN_KEYS)
    out.update(status="unavailable", comparison_status="unavailable", reason="invalid_observation",
               model="paper_equal_notional_marginal_slice", ticker=None, peer=None,
               entry_session=None, exit_session=None, sessions=HORIZON, bps_per_side=5, decision=None)
    try:
        seen, cutoff = _instant(event["first_seen_at"]), _instant(asof)
        out["ticker"] = _symbol(event["ticker"])
        out["peer"] = _symbol(event["peer"]) if event.get("peer") else None
        if out["ticker"] in {out["peer"], "SPY"} or seen > cutoff:
            return out, []
        out["decision"] = _decision_for_outcome(event, plan)
        days = _window(seen)
        out.update(entry_session=days[0].isoformat(), exit_session=days[-1].isoformat())
        if cutoff < datetime.combine(days[-1], time(9, 30), ET):
            out.update(status="pending", comparison_status="pending", reason="awaiting_exit_open")
            return out, []
        return out, days
    except (KeyError, ValueError, TypeError, OverflowError):
        return out, []


def _net_return(frame, days):
    if (not isinstance(frame, pd.DataFrame) or not isinstance(frame.index, pd.DatetimeIndex)
            or list(frame.columns).count("Open") != 1):
        raise ValueError("missing_adjusted_opens")
    # Loader indexes are exchange session labels (possibly TZ-aware midnight).
    # Subset by label before reading any prices; later bars never validate an earlier gap.
    labels = pd.Index(frame.index.date)
    mask = labels.isin(days)
    selected = frame.index[mask]
    if not selected.equals(selected.normalize()):
        raise ValueError("expected_daily_session_labels")
    opens = frame.loc[mask, "Open"].copy()
    opens.index = labels[mask]
    if opens.index.has_duplicates or len(opens) != len(days):
        raise ValueError("incomplete_common_sessions")
    values = [_number(v) for v in opens.reindex(days)]
    if not all(values):
        raise ValueError("invalid_adjusted_open")
    result = 100 * (values[-1] / values[0] * (1 - FEE) / (1 + FEE) - 1)
    if not math.isfinite(result):
        raise ValueError("invalid_return")
    return result


def _decision_reason(event, plan, observation):
    family = event.get("family")
    if (event.get("tier") not in {"exact", "proxy"} or (family, event.get("classification")) not in
            {("customer_spending", "positive"), ("warranty", "risk")}):
        return "no_eligible_advisory"
    try:
        generated, seen = _instant(plan["generated_at"]), _instant(observation["first_seen_at"])
        if (not plan.get("plan_id") or plan.get("ticker") != observation["ticker"] or generated > seen
                or plan.get("status", "CURRENT") != "CURRENT" or plan.get("needs_regeneration")
                or any(plan.get(k) for k in ("stale_at", "stale_reason", "invalidated_at", "revised_at"))
                or plan.get("market_session") != _last_close(seen).isoformat()
                or plan["market_session"] != _last_close(generated).isoformat()):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return "no_current_plan_at_observation"
    action = plan.get("action")
    held = _number(plan.get("held_long_quantity"))
    short = _number(plan.get("held_short_quantity"))
    if (plan.get("holdings_known") is not True or held is None or short is None
            or action not in {"BUY", "HOLD", "WAIT", "NOT_LISTED", "AVOID", "SELL", "SHORT"}
            or (action in {"SELL", "HOLD"} and not held) or (action == "SHORT" and not short)
            or (action == "NOT_LISTED" and (held or short or plan.get("eligible") is not True))):
        return "unknown_decision_or_holdings"

    # A veto only cancels a proposed new buy. A spending event never unwinds
    # an exit/short or adds a second slice to an already proposed purchase.
    if action in {"SELL", "SHORT", "AVOID"} or (family == "warranty" and action != "BUY"):
        return "no_new_purchase_to_change"

    cash, residual = _number(plan.get("cash")), _number(plan.get("cash_after"))
    price = _number(plan.get("price"))
    floor = _number(plan.get("minimum_price"))
    if (cash is None or residual is None or residual > cash or not price or floor is None
            or price < max(floor, MIN_STOCK_PRICE) or short or plan.get("eligible") is not True):
        return "unverified_cash_or_purchase_eligibility"
    # Leave all other plan purchases funded, including their entry charges.
    spare_cash = residual - (cash - residual) * FEE
    if action == "BUY":
        qty, allocation = _number(plan.get("quantity")), _number(plan.get("allocation"))
        if (not qty or not allocation or not math.isclose(qty * price, allocation, rel_tol=1e-5, abs_tol=.01)
                or residual + allocation > cash + .01
                or (held * price + allocation) > MAX_POSITION_VALUE + .01):
            return "unverified_purchase_size"
        required_spare_cash = 0.  # This slice is already part of a funded proposal.
    else:
        required_spare_cash = price * (1 + FEE)
        capacity = _number(plan.get("remaining_capacity_after"))
        if capacity is None or capacity < price or (held + 1) * price > MAX_POSITION_VALUE:
            return "unverified_spare_capacity"
    if spare_cash + 1e-9 < required_spare_cash:
        return "insufficient_unreserved_cash"
    if family == "customer_spending":
        return "existing_buy_unchanged" if action == "BUY" else "spend_add"
    return "warranty_veto"


# Version 1 settlement terms. New decision semantics require a new version.
_V1_EXPOSURES = {
    "warranty_veto": ("long", "cash"), "spend_add": ("cash", "long"),
    "existing_buy_unchanged": ("long", "long"), "no_new_purchase_to_change": (None, None),
}
_V1_UNAVAILABLE = {
    "no_eligible_advisory", "no_current_plan_at_observation", "unknown_decision_or_holdings",
    "unverified_cash_or_purchase_eligibility", "unverified_purchase_size", "unverified_spare_capacity",
    "insufficient_unreserved_cash", "invalid_observation", "invalid_frozen_decision",
}


def _decision_terms(reason):
    eligible = reason in _V1_EXPOSURES
    baseline, advisory = _V1_EXPOSURES.get(reason, (None, None))
    return dict(version=1, eligible=eligible, reason=reason, changed=(baseline != advisory if eligible else None),
                baseline_exposure=baseline, advisory_exposure=advisory)


def _observation_key(event):
    key = {k: event.get(k) for k in ("issuer", "accession", "family", "classification", "tier")}
    if any(v is not None and not isinstance(v, str) for v in key.values()):
        raise ValueError("Invalid observation identity")
    key.update(ticker=_symbol(event["ticker"]), peer=_symbol(event["peer"]) if event.get("peer") else None,
               first_seen_at=_instant(event["first_seen_at"]).isoformat())
    return key


def decision_at_observation(event: dict, plan: dict | None) -> dict:
    """Build a price-independent JSON record from original event and private plan facts.

    Save the result under plan['_shadow_decision'] in the private ledger at first
    sighting. With no plan, a dict containing only that field preserves the absence.
    An eligible unchanged decision with null exposures identifies a zero marginal
    difference only. Ineligible decisions have changed=null. Existing embedded
    decisions and extra public-feed fields are ignored by this constructor.
    """
    try:
        key = _observation_key(event)
        reason = _decision_reason(event, plan, key)
    except (KeyError, ValueError, TypeError, OverflowError):
        key, reason = None, "invalid_observation"
    return dict(_decision_terms(reason), observation=key, plan_id=(plan or {}).get("plan_id"))


def _decision_for_outcome(event, plan):
    # The only replay source is the caller's private, account-scoped plan.
    # Never copy decisions from event, market_outcome, or a raw cloud row.
    if plan is None or "_shadow_decision" not in plan:
        snapshot = decision_at_observation(event, plan)
    else:
        snapshot = plan["_shadow_decision"]
        if (not isinstance(snapshot, dict) or type(snapshot.get("version")) is not int
                or snapshot["version"] != 1 or snapshot.get("observation") != _observation_key(event)
                or "plan_id" not in snapshot or type(snapshot["plan_id"]) is not type(plan.get("plan_id"))
                or snapshot["plan_id"] != plan.get("plan_id")
                or (snapshot.get("eligible") and not snapshot["plan_id"])):
            return _decision_terms("invalid_frozen_decision")
    reason = snapshot.get("reason")
    if not isinstance(reason, str) or (reason not in _V1_EXPOSURES and reason not in _V1_UNAVAILABLE):
        return _decision_terms("invalid_frozen_decision")
    terms = _decision_terms(reason)
    if any(k not in snapshot or type(snapshot[k]) is not type(v) or snapshot[k] != v for k, v in terms.items()):
        return _decision_terms("invalid_frozen_decision")
    return {k: snapshot[k] for k in terms}


def _apply_plan(out):
    decision = out["decision"]
    out.update(status="scored", reason=decision["reason"])
    if not decision["eligible"]:
        return out
    out.update(comparison_status="scored", advisory_minus_plan_pp=0., improvement_pp=0.)
    if decision["baseline_exposure"] is None:
        return out
    returns = {"long": out["stock_return_pct"], "cash": 0.}
    base = returns[decision["baseline_exposure"]]
    advisory = returns[decision["advisory_exposure"]]
    spy = out["spy_return_pct"]
    out.update(plan_return_pct=base, advisory_return_pct=advisory,
               plan_alpha_spy_pp=base - spy, advisory_alpha_spy_pp=advisory - spy,
               advisory_minus_plan_pp=advisory - base, improvement_pp=advisory - base)
    return out


def comparison_outcome(event: dict, plan: dict | None, prices: dict[str, pd.DataFrame],
                       asof: datetime) -> dict:
    """Score matched adjusted opens at/before asof. No prices are accessed before maturity.

    status describes the public market window; comparison_status describes the plan.
    decision holds the observation-time display fields even before the exit open.
    A trusted private plan with _shadow_decision uses its frozen terms. Legacy
    callers without that field derive the terms from the supplied plan snapshot.
    A completed market-only diagnostic has status=scored and null plan metrics.
    With no applicable new purchase, only the identifiable marginal difference is zero.
    """
    out, days = _market_window(event, plan, asof)
    if not days:
        return out
    try:
        returns = {k: _net_return(prices.get(s), days) for k, s in
                   (("stock_return_pct", out["ticker"]), ("peer_return_pct", out["peer"]), ("spy_return_pct", "SPY")) if s}
    except ValueError as exc:
        out["reason"] = str(exc)
        return out
    out.update(returns, stock_minus_spy_pp=returns["stock_return_pct"] - returns["spy_return_pct"])
    if out["peer"]:
        out["stock_minus_peer_pp"] = out["stock_return_pct"] - out["peer_return_pct"]
    return _apply_plan(out)


def comparison_from_market(event: dict, plan: dict | None, market_outcome: dict, asof: datetime) -> dict:
    """Use private decision terms with public matched returns; ignore public decision fields."""
    out, days = _market_window(event, plan, asof)
    if not days:
        return out
    match = ("ticker", "peer", "entry_session", "exit_session", "sessions", "bps_per_side")
    if (not isinstance(market_outcome, dict) or market_outcome.get("status") != "scored"
            or any(out[k] != market_outcome.get(k) for k in match)):
        out["reason"] = "missing_or_mismatched_market_window"
        return out
    keys = ["stock_return_pct", "spy_return_pct"]
    if out["peer"]:
        keys.append("peer_return_pct")
    for k in keys:
        v = market_outcome.get(k)
        if type(v) not in (float, int) or not math.isfinite(v) or v < -100:
            out["reason"] = "invalid_market_return"
            return out
    out.update({k: market_outcome[k] for k in keys})
    out["stock_minus_spy_pp"] = out["stock_return_pct"] - out["spy_return_pct"]
    if out["peer"]:
        out["stock_minus_peer_pp"] = out["stock_return_pct"] - out["peer_return_pct"]
    return _apply_plan(out)
