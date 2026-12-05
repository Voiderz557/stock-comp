import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import numpy as np
import pandas as pd
import pytest

from api.auth import Principal
from api.holding_watch import configure, read_status
from monitoring.holding_review import review_holdings, load_holding_review
from monitoring.email_delivery import send_email, email_body
from monitoring.run import run_once

NOW = datetime(2026, 10, 30, 22, 17, tzinfo=timezone.utc)


def sample(growth=-0.002):
    dates = pd.bdate_range(end="2026-10-30", periods=300)
    frames = {}
    for ticker in ("AAPL", "SPY", "QQQ"):
        close = 100 * np.exp(np.arange(300) * (growth if ticker == "AAPL" else .001))
        frames[ticker] = pd.DataFrame({"Close": close, "High": close * 1.01, "Low": close * .99,
            "Open": close, "Volume": 1e6}, index=dates)
    snapshot = {"account": {"portfolio_version": 3}, "positions": [{"ticker": "AAPL", "side": "LONG"}]}
    return snapshot, frames


def test_real_strategies_explain_exit_without_mutation():
    snapshot, frames = sample(); before = deepcopy(snapshot)
    result = review_holdings(snapshot, frames, now=NOW)
    row = result["reviews"][0]
    assert row["status"] == "REVIEW_SELL"
    assert len([r for r in row["strategies"] if r["signal"] == "AVOID"]) >= 2
    assert all(r["reason"] for r in row["strategies"])
    assert snapshot == before


def test_healthy_stock_is_not_forced_into_sell():
    snapshot, frames = sample(.002)
    assert review_holdings(snapshot, frames, now=NOW)["reviews"][0]["status"] == "HOLD"


@pytest.mark.parametrize("fault", ["missing", "stale", "benchmark_gap", "short", "history"])
def test_incomplete_information_never_infers_sell(fault):
    snapshot, frames = sample()
    if fault == "missing": del frames["AAPL"]
    if fault == "stale": frames = {k: v.iloc[:-10] for k,v in frames.items()}
    if fault == "benchmark_gap": frames["QQQ"] = frames["QQQ"].iloc[:-1]
    if fault == "short": snapshot["positions"][0]["side"] = "SHORT"
    if fault == "history": frames["AAPL"] = frames["AAPL"].iloc[-20:]
    assert review_holdings(snapshot, frames, now=NOW)["reviews"][0]["status"] == "UNAVAILABLE"


def test_future_bars_cannot_change_holding_review():
    snapshot, frames = sample()
    first = review_holdings(snapshot, frames, now=NOW)
    future = {k: pd.concat([v, pd.DataFrame({col: [999999.] for col in v.columns}, index=pd.to_datetime(["2026-11-02"]))]) for k,v in frames.items()}
    assert review_holdings(snapshot, future, now=NOW) == first


def test_empty_account_does_not_download(monkeypatch):
    monkeypatch.setattr("monitoring.holding_review.load_market_data", lambda *a,**k: pytest.fail("No holdings"))
    assert load_holding_review({"account":{"portfolio_version":1},"positions":[]}, now=NOW)["reviews"] == []


def test_monitor_discards_old_version_and_never_calls_execution(monkeypatch):
    calls = []
    snapshot, _ = sample(); snapshot.update(user_id="u",account_id="a")
    async def rpc(name, payload):
        calls.append(name)
        return [snapshot] if name == "holding_watch_accounts" else False
    monkeypatch.setattr("monitoring.run.storage.rpc", rpc)
    monkeypatch.setattr("monitoring.run.load_holding_review", lambda _: {"reviews":[]})
    monkeypatch.setattr("monitoring.run.configured", lambda:False)
    counts = asyncio.run(run_once())
    assert counts["stale_discarded"] == 1
    assert calls == ["holding_watch_accounts", "save_holding_watch_review"]


def test_email_is_plain_text_advisory_without_account_balances(monkeypatch):
    monkeypatch.setenv("STOCK_COMP_RESEND_API_KEY", "fake-test-key")
    monkeypatch.setenv("STOCK_COMP_ALERT_FROM", "alerts@example.com")
    snapshot, frames = sample(); review = review_holdings(snapshot, frames, now=NOW)["reviews"][0]
    original = httpx.AsyncClient
    captured = []
    def handle(request):
        captured.append(request)
        assert request.headers["Idempotency-Key"].startswith("holding-review/")
        return httpx.Response(200,json={"id":"mock-accepted"})
    monkeypatch.setattr("monitoring.email_delivery.httpx.AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle),**kw))
    assert asyncio.run(send_email({"id":str(uuid4()),"email":"recipient@example.com","review":review})) == "accepted"
    assert "no trade was placed" in email_body(review)
    assert len(captured) == 1


def test_demo_cannot_enable_or_read_watch():
    from fastapi import HTTPException
    principal = Principal("demo",is_demo=True)
    with pytest.raises(HTTPException): asyncio.run(configure(principal,True,True))
    with pytest.raises(HTTPException): asyncio.run(read_status(principal))


def test_unverified_email_cannot_enable_delivery(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL","https://storage.example.com")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY","fake")
    original = httpx.AsyncClient
    monkeypatch.setattr("api.holding_watch.httpx.AsyncClient", lambda **kw: original(
        transport=httpx.MockTransport(lambda _: httpx.Response(200,json={"id":"u","email":"test@example.com"})), **kw))
    with pytest.raises(HTTPException) as error:
        asyncio.run(configure(Principal("u",access_token="test"),True,True))
    assert error.value.status_code == 403


@pytest.mark.parametrize("code,expected", [(401,"failed"), (429,"failed"), (500,"unknown"), (302,"unknown")])
def test_provider_errors_are_not_reported_as_delivery(monkeypatch, code, expected):
    monkeypatch.setenv("STOCK_COMP_RESEND_API_KEY", "fake")
    monkeypatch.setenv("STOCK_COMP_ALERT_FROM", "alerts@example.com")
    original = httpx.AsyncClient
    monkeypatch.setattr("monitoring.email_delivery.httpx.AsyncClient", lambda **kw: original(
        transport=httpx.MockTransport(lambda _: httpx.Response(code, text="PRIVATE_PROVIDER_RESPONSE")), **kw))
    assert asyncio.run(send_email({"id":str(uuid4()), "email":"test@example.com",
        "review":{"ticker":"AAPL", "market_date":"2026-10-30", "reason":"Review"}})) == expected


def test_network_failure_records_uncertainty_once(monkeypatch):
    operations = []
    async def rpc(name, payload):
        return [] if name == "holding_watch_accounts" else {"id":"test-alert"}
    async def request(method, path, **kwargs):
        operations.append((method, path, kwargs))
        return [{"id":"test-alert"}] if method == "GET" else None
    async def fail_send(_):
        raise httpx.ReadTimeout("PRIVATE_NETWORK_DETAILS")
    async def no_sleep(_): pass
    monkeypatch.setattr("monitoring.run.storage.rpc", rpc)
    monkeypatch.setattr("monitoring.run.storage.request", request)
    monkeypatch.setattr("monitoring.run.configured", lambda: True)
    monkeypatch.setattr("monitoring.run.send_email", fail_send)
    monkeypatch.setattr("monitoring.run.asyncio.sleep", no_sleep)
    result = asyncio.run(run_once())
    assert result["email_failed_or_uncertain"] == 1
    assert result["email_accepted"] == 0
    assert operations[-1][2]["payload"] == {"email_status":"unknown"}
    assert len(operations) == 2
