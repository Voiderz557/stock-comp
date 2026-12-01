"""Read-only sector research over one caller-scoped saved plan and existing daily bars."""
import asyncio
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
import math

from fastapi import APIRouter, Depends, HTTPException

from api.auth import Principal, require_principal
from api.cloud_repository import load_plan_history
from api.recommendation_journal import _CLOSED
from paper_trading.prices import latest_completed_close_date


router = APIRouter()
MEMBERSHIP_DATE = "2026-11-30"
# Versioned from State Street's holdings-daily-us-en-{fund}.xlsx workbooks.
# First ten equity tickers by fund weight, then remaining holdings in the
# project's broad_current_scanner_universe on the membership date. Share
# classes are distinct tickers. Membership is independent of prices and votes.
FUNDS = {
    "Technology": ("XLK", "AAPL NVDA MSFT AVGO AMD MU PLTR CSCO PANW INTC AMAT TXN LRCX CRWD IBM ORCL KLAC QCOM ADI CRM ACN STX MRVL WDC DELL NOW ADBE FTNT CDNS SNPS INTU NXPI MPWR HPE DDOG ADSK ROP TER WDAY MCHP HPQ"),
    "Communication services": ("XLC", "META GOOGL GOOG APP DIS TTWO CMCSA TMUS VZ T NFLX"),
    "Consumer discretionary": ("XLY", "AMZN TSLA HD MCD TJX LOW SBUX BKNG MAR HLT RCL ORLY ABNB GM ROST DASH F CMG NKE DPZ"),
    "Consumer staples": ("XLP", "WMT COST PG KO PM MO CL TGT MDLZ PEP KMB MNST KDP SYY KR KHC GIS"),
    "Health care": ("XLV", "LLY JNJ ABBV MRK UNH TMO AMGN GILD ABT PFE ISRG DHR VRTX BMY MDT SYK CVS REGN HCA CI BSX IDXX HUM GEHC ZTS DXCM"),
    "Financials": ("XLF", "BRK-B JPM V MA BAC WFC GS MS C BLK AXP SCHW SPGI PGR CB CME MRSH ICE USB BX PNC TRV ALL KKR APO MET PYPL AIG PRU"),
    "Industrials": ("XLI", "GE RTX CAT GEV UNP DE BA UBER ETN ADP LMT PH CSX GD WM EMR UPS CTAS NOC HON FDX FAST PCAR DAL ROK PAYX UAL ODFL AXON CPRT"),
    "Energy": ("XLE", "XOM CVX COP PSX MPC WMB EOG VLO SLB KMI BKR OXY FANG"),
    "Materials": ("XLB", "LIN NEM VMC ECL SHW CRH APD MLM NUE STLD FCX"),
    "Real estate": ("XLRE", "WELL PLD EQIX AMT SPG PSA VMRK O VTR CBRE WY CSGP"),
    "Utilities": ("XLU", "NEE SO DUK CEG AEP D SRE XEL ETR EXC"),
}
SECTORS = {name.lower(): name for name in FUNDS}
SECTORS.update({"healthcare": "Health care", "information technology": "Technology", "tech": "Technology"})
SIGNALS = {"BUY", "WAIT", "AVOID", "SELL"}
STALE_DAYS = 5


def _session_label(value):
    if not isinstance(value, str):
        return None
    try:
        day = datetime.fromisoformat(value).date()
    except ValueError:
        return None
    return day if day.weekday() < 5 and day not in _CLOSED else None


def _plan_session(plan, now):
    day = _session_label(plan.get("market_as_of"))
    try:
        generated = datetime.fromisoformat(plan["generated_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if (day and generated.tzinfo is not None and generated <= now
            and day <= latest_completed_close_date(generated)):
        return day
    return None


@lru_cache(maxsize=128)
def _cached_close(path, modified_ns, size, cutoff):
    # Cache key includes the file version and the last completed session cutoff.
    # The API's own Parquet files store adjusted OHLCV with a DatetimeIndex.
    import pandas as pd
    from pyarrow.parquet import ParquetFile

    with ParquetFile(path) as file:
        if file.metadata.num_rows > 32_000:
            return None
        frame = file.read(columns=["Close"], use_pandas_metadata=True).to_pandas()
    if "Close" not in frame or not isinstance(frame.index, pd.DatetimeIndex):
        return None
    eligible = frame.loc[frame.index.date <= cutoff, "Close"].sort_index()
    if eligible.empty:
        return None
    stamp = eligible.index[-1].date()
    if (stamp.weekday() >= 5 or stamp in _CLOSED or
            (len(eligible) > 1 and eligible.index[-2].date() == stamp)):
        return None
    price = float(eligible.iloc[-1])
    if math.isfinite(price) and price > 0:
        return stamp, price
    return None


def _close_context(symbols, cutoff):
    from data.market_data import _cache_path, _resolve_cache_dir

    directory = _resolve_cache_dir()
    closes = {}
    for symbol in symbols[:10]:
        path = _cache_path(directory, symbol)
        try:
            stat = path.stat()
            if 0 < stat.st_size <= 1_048_576:
                close = _cached_close(path, stat.st_mtime_ns, stat.st_size, cutoff)
                if close:
                    closes[symbol] = close
        except (OSError, ImportError, ValueError, TypeError, OverflowError):
            continue
    return closes


def _observation(diag, rec, session):
    if diag:
        price_day = _session_label(diag.get("price_as_of"))
        if diag.get("price_as_of") is not None and price_day != session:
            return None
        signals = diag.get("strategy_signals")
        if price_day == session and isinstance(signals, dict) and 0 < len(signals) <= 32:
            votes = Counter(v for name, v in signals.items()
                            if isinstance(name, str) and name.strip() and isinstance(v, str) and v in SIGNALS)
            if votes:
                counts = ", ".join(f"{votes[s]} {s}" for s in ("BUY", "WAIT", "AVOID", "SELL") if votes[s])
                missing = len(signals) - sum(votes.values())
                explanation = f"Saved strategies recorded {counts}."
                if missing:
                    explanation += f" {missing} unavailable."
                return votes, explanation
        signal = diag.get("signal")
        if price_day == session and isinstance(signal, str) and signal in SIGNALS:
            return {signal}, f"The saved strategy signal was {signal}."
    if rec:
        action = rec.get("action")
        if isinstance(action, str) and action in SIGNALS:
            reason = rec.get("reason")
            excerpt = " ".join(reason.split())[:240] if isinstance(reason, str) else ""
            return {action}, f"The saved shortlist recorded {action}." + (f" {excerpt}" if excerpt else "")
    return None


def sector_snapshot(sector, history, now):
    fund, roster = FUNDS[sector]
    symbols = roster.split()
    plan = history[0] if history else {}
    session = _plan_session(plan, now)
    cutoff = latest_completed_close_date(now)
    closes = _close_context(symbols, cutoff)
    diagnostics = plan.get("candidate_diagnostics") or {}
    shortlist = {r["ticker"].replace(".", "-"): r for r in plan.get("recommendations", [])
                 if isinstance(r, dict) and isinstance(r.get("ticker"), str)}
    rows = []
    for ticker in symbols:
        row = {"ticker": ticker, "as_of": None, "classification": "unobserved", "strategy_votes": None,
               "explanation": "No dated strategy observation for this symbol."}
        diag = diagnostics.get(ticker) or diagnostics.get(ticker.replace("-", "."))
        evidence = _observation(diag if isinstance(diag, dict) else None, shortlist.get(ticker), session) if session else None
        if evidence:
            votes, explanation = evidence
            positive, contrary = "BUY" in votes, "SELL" in votes or "AVOID" in votes
            classification = ("mixed" if positive and contrary else "positive" if positive else
                              "contrary" if contrary else "neutral")
            row.update(classification=classification, as_of=session.isoformat(), explanation=explanation)
            # Only dated per-strategy observations return a Counter. A legacy
            # signal or shortlist action supports classification alone.
            if isinstance(votes, Counter) and max(votes.values()) <= 20:
                row["strategy_votes"] = {signal: votes[signal] for signal in ("BUY", "WAIT", "AVOID", "SELL")}
                row["strategy_votes"]["as_of"] = row["as_of"]
        if ticker in closes:
            day, price = closes[ticker]
            stale = (now.date() - day).days > STALE_DAYS
            row["close_context"] = {"as_of": day.isoformat(), "close": price, "stale": stale}
            row["explanation"] += f" The cached daily close was ${price:,.2f} on {day}" + (" (stale)." if stale else ".")
        rows.append(row)
    counts = Counter(r["classification"] for r in rows)
    observed = len(rows) - counts["unobserved"]
    notes = [
        f"Coverage uses the ten largest equity holdings in {fund} and other fund holdings on the app’s broad watchlist as of {MEMBERSHIP_DATE}.",
        "Counts describe distinct symbols in the selected portfolio’s latest saved plan. Mixed symbols have both BUY and AVOID or SELL evidence. WAIT is neutral.",
    ]
    if not observed:
        state = "unobserved"
        if not history:
            notes.append("This portfolio has no saved plan.")
        elif not session:
            notes.append("The saved plan lacks a valid completed market session.")
        else:
            notes.append(f"The plan dated {session} has no usable observations for this sample.")
    elif plan.get("status") != "CURRENT" or (now.date() - session).days > STALE_DAYS:
        state = "stale"
        notes.append("These are historical observations. The saved plan is superseded or its market date is over five calendar days old.")
    else:
        state = "partial"
    notes.append(f"{observed} of {len(rows)} covered symbols have dated observations. Coverage is limited to this sample.")
    if closes:
        notes.append("Cached closes for the largest fund holdings provide separate price context.")
    rows.sort(key=lambda r: r["classification"] == "unobserved")
    return {
        "sector": sector, "as_of": session.isoformat() if observed else None, "status": state,
        "covered_count": len(rows), "observed_count": observed, "positive_count": counts["positive"] + counts["mixed"],
        "contrary_count": counts["contrary"] + counts["mixed"], "candidates": rows, "notes": notes,
        "sources": [{"label": f"State Street {fund} holdings (daily workbook)",
                     "url": f"https://www.ssga.com/library-content/products/fund-data/etfs/us/holdings-daily-us-en-{fund.lower()}.xlsx"}],
    }


@router.get("/v1/research/sector/{sector}")
async def sector_research(sector: str, principal: Principal = Depends(require_principal)):
    if principal.is_demo or not principal.access_token:
        raise HTTPException(403, "Sign in to request sector research.")
    canonical = SECTORS.get(" ".join(sector.lower().replace("-", " ").split()))
    if not canonical:
        raise HTTPException(422, "Supported sectors: " + ", ".join(FUNDS))
    history = await load_plan_history(principal.access_token, limit=1)
    return await asyncio.to_thread(sector_snapshot, canonical, history, datetime.now(timezone.utc))
