"""Dated, deterministic observations for the scheduled paper holding review."""
from datetime import timedelta

import pandas as pd

from paper_trading.market_watcher import PRICE_MOVE_THRESHOLD, VOLUME_RATIO_THRESHOLD, _latest_market_row
from paper_trading.portfolio import compute_exposure_summary


def advisory_events(snapshot, reviews, data, reference_day, now):
    events = []
    today = now.date().isoformat()
    previous = {(r["ticker"], r["side"]): r for r in snapshot.get("previous_reviews") or []}
    prices = {}

    def add(kind, ticker, source, key, reason):
        events.append({"event_class": kind, "ticker": ticker, "source_as_of": source, "key": key, "reason": reason})

    for review in reviews:
        ticker, side, session = review["ticker"], review["side"], review["market_date"]
        source = review["price_as_of"]
        if review["status"] == "UNAVAILABLE":
            add("data_gap", ticker, source, today + ":" + side, review["reason"])
        old = previous.get((ticker, side))
        if (old and old.get("status") in {"HOLD", "REVIEW_SELL"} and review["status"] in {"HOLD", "REVIEW_SELL"}
                and old["status"] != review["status"] and old.get("market_date") and old["market_date"] <= session):
            add("signal_change", ticker, source, session + ":" + side,
                f"{ticker}'s daily review changed from {old['status']} on {old['market_date']} to {review['status']} on {session}. {review['reason']}")
        if session != reference_day or not session or (now.date() - pd.Timestamp(session).date()).days > 4:
            continue
        prices[ticker] = review["price"]
        frame = data[ticker]
        # A missing session could turn a multi-day change into an apparent daily move.
        sessions = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
        benchmark = pd.DatetimeIndex(data["SPY"].index).tz_localize(None).normalize()
        if sessions[-1].date().isoformat() != session or benchmark[-1] != sessions[-1]:
            continue
        row = _latest_market_row(frame)
        if row and len(sessions) >= 2 and sessions[-2:].is_unique and sessions[-2:].equals(benchmark[-2:]) and row["daily_change"] is not None:
            if frame["Close"].iloc[-2:].notna().all() and abs(row["daily_change"]) >= PRICE_MOVE_THRESHOLD:
                add("price_move", ticker, source, session,
                    f"{ticker} closed at {review['price']:.2f}, {row['daily_change']:+.1%} from its preceding close. "
                    "This changes the marked value of the holding. The closes alone do not identify a cause.")
        if (row and row["volume_ratio"] is not None and row["volume_ratio"] >= VOLUME_RATIO_THRESHOLD
                and len(sessions) >= 20 and sessions[-20:].is_unique and sessions[-20:].equals(benchmark[-20:])
                and pd.to_numeric(frame["Volume"].iloc[-20:], errors="coerce").ge(0).all()):
            add("volume_surge", ticker, source, session,
                f"{ticker}'s five-session average volume was {row['volume_ratio']:.1f} times its 20-session average. "
                "More shares changed hands. Volume alone does not establish the direction of demand.")

    account = snapshot["account"]
    positions = snapshot.get("positions", [])
    plan = snapshot.get("plan")
    if plan:
        date = pd.Timestamp(plan["market_as_of"])
        if (plan["status"] != "CURRENT" or plan["portfolio_version"] != account["portfolio_version"]
                or date.date() < now.date() - timedelta(days=4) or date > now):
            add("stale_plan", None, plan["market_as_of"], plan["id"],
                "The saved plan no longer matches this portfolio or a recent price session. Review a fresh plan before using its quantities.")
    if account.get("cash") is not None and account["cash"] <= 0:
        add("capacity", None, account.get("snapshot_as_of"), "cash:" + today,
            "The saved portfolio has no paper cash available for additional purchases.")
    if (positions and account.get("starting_capital", 0) > 0 and
            all(p["ticker"] in prices and "quantity" in p for p in positions)):
        exposure = compute_exposure_summary([dict(p, direction=p["side"]) for p in positions], prices, account["starting_capital"])
        if exposure["Remaining Capacity"] <= 0:
            add("capacity", None, reviews[0]["price_as_of"], "gross:" + reference_day,
                "At the completed closes, gross long and short exposure used the portfolio's starting capital. No shared exposure capacity remains.")
    return events
