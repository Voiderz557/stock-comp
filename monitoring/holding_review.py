"""Evaluate only held stocks using the existing daily consensus exit rule."""
from datetime import datetime, timedelta, timezone
from time import monotonic

import pandas as pd

from data.market_data import load_market_data
from paper_trading.prices import completed_daily_close_frame, latest_daily_close_quote, latest_completed_close_date
from paper_trading.trading_plan import analyze_ticker, _review_consensus_holdings
from strategies.registry import get_strategy, live_strategy_names
from monitoring.advisories import advisory_events

MAX_HOLDINGS = 50
MAX_AGE_DAYS = 4
LOAD_BUDGET_SECONDS = 90


def review_holdings(snapshot, frames, *, now=None):
    """Pure review; missing data is UNAVAILABLE, never a guessed sell signal."""
    now = now or datetime.now(timezone.utc)
    data = {ticker: completed_daily_close_frame(frame.sort_index(), now)
            for ticker, frame in frames.items() if frame is not None}
    names = live_strategy_names()
    references = [latest_daily_close_quote(data.get(ticker), now=now) for ticker in ("SPY", "QQQ")]
    reference_days = {q["as_of"][:10] for q in references if q}
    reference_day = next(iter(reference_days)) if all(references) and len(reference_days) == 1 else None
    reviews = []
    for position in snapshot.get("positions", []):
        ticker = position["ticker"]
        quote = latest_daily_close_quote(data.get(ticker), now=now)
        valid_date = (reference_day is not None and quote is not None and quote["as_of"][:10] == reference_day
                      and (pd.Timestamp(now).date() - pd.Timestamp(reference_day).date()).days <= MAX_AGE_DAYS)
        outputs = {ticker: {name: analyze_ticker(get_strategy(name), ticker, data) if valid_date else None for name in names}}
        row = _review_consensus_holdings([{"ticker": ticker}], outputs, data)[0]
        status = "REVIEW_SELL" if row["Action"] == "REVIEW EXIT" else "HOLD" if row["Action"] == "KEEP" else "UNAVAILABLE"
        reason = row["Reason"]
        if position["side"] != "LONG":
            status, reason = "UNAVAILABLE", "Short holdings need a separate manual review; long exit rules do not apply."
        if not valid_date:
            status, reason = "UNAVAILABLE", "Holding and benchmark prices are missing, stale or from different sessions; no sell decision is inferred."
        evidence = [{"strategy": name, "signal": result.get("Signal"), "reason": str(result.get("Reason", ""))[:1200]}
                    for name, result in outputs[ticker].items() if isinstance(result, dict)]
        reviews.append({"ticker": ticker, "side": position["side"], "status": status,
                        "reason": reason, "strategies": evidence,
                        "price": quote["price"] if quote else None,
                        "price_as_of": quote["as_of"] if quote else None,
                        "market_date": quote["as_of"][:10] if quote else None})
    return {"checked_at": pd.Timestamp(now).isoformat(),
            "plan_id": (snapshot.get("plan") or {}).get("id"),
            "events": advisory_events(snapshot, reviews, data, reference_day, now),
            "portfolio_version": snapshot["account"]["portfolio_version"], "reviews": reviews,
            "method": "Existing consensus: at least two live strategies flag AVOID. Daily-close review only; no orders or automatic sales."}


def load_holding_review(snapshot, *, now=None):
    now = now or datetime.now(timezone.utc)
    positions = snapshot.get("positions", [])
    if len(positions) > MAX_HOLDINGS:
        raise ValueError("Holding review exceeds the 50-position safety limit")
    if not positions:
        return review_holdings(snapshot, {}, now=now)
    definitions = [get_strategy(name) for name in live_strategy_names()]
    symbols = sorted({p["ticker"] for p in positions} | {"SPY", "QQQ"} |
                     {d.benchmark_ticker for d in definitions if d.benchmark_ticker})
    end = latest_completed_close_date(now)
    start = end - timedelta(days=max(d.required_history_days for d in definitions) * 2 + 30)
    deadline = monotonic() + LOAD_BUDGET_SECONDS
    def progress(*_):
        if monotonic() > deadline:
            raise TimeoutError("Holding review price budget exceeded")
    frames, _ = load_market_data(symbols, start, end, max_workers=1, status_callback=progress)
    progress()
    return review_holdings(snapshot, frames, now=now)
