"""Run the scheduler, scoped API and actual SQL with synthetic bars and in-memory Postgres."""
import asyncio
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import numpy as np
import httpx
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from api.auth import Principal, require_principal
from api.cloud_repository import selected_portfolio
from api.holding_watch import check_health
from api.public_app import create_app
from monitoring import storage
from monitoring.run import run_once
from paper_trading.prices import latest_completed_close_date


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def database():
    if not shutil.which("node") or not (ROOT / "web/node_modules/@electric-sql/pglite").exists():
        pytest.skip("The in-memory SQL simulation requires Node and the web test dependencies")
    with subprocess.Popen(["node", "web/tests/fixtures/watch-database.mjs"], cwd=ROOT, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as pg:
        def sql(query, *params):
            pg.stdin.write(json.dumps({"sql": query, "params": params}) + "\n")
            pg.stdin.flush()
            result = json.loads(pg.stdout.readline())
            assert "error" not in result, result
            return result["rows"]
        try:
            yield sql
        finally:
            pg.stdin.close()
            pg.wait(timeout=15)


def test_background_workflow_with_simulated_prices_and_two_portfolios(database, monkeypatch):
    sql = database
    owner, first, second, outsider = (str(uuid4()) for _ in range(4))
    sql("insert into auth.users(id) values ($1),($2)", owner, outsider)
    for account, name in [(first, "Held position"), (second, "Empty portfolio")]:
        sql("insert into public.competition_accounts(id,user_id,name,starting_capital,cash,snapshot_as_of) "
            "values($1,$2,$3,1000,0,now())", account, owner, name)
    sql("insert into public.positions(account_id,user_id,ticker,direction,quantity,average_price,opened_at,source) "
        "values($1,$2,'AAPL','LONG',20,50,now(),'ACCOUNT_SNAPSHOT')", first, owner)
    sql("insert into public.plans(account_id,user_id,market_as_of,portfolio_version,strategy_name,status) "
        "values($1,$2,now()-interval '10 days',1,'Test plan','CURRENT')", first, owner)

    async def transport(method, path, *, payload=None, token=None, params=None):
        sql("reset role")
        if token:
            sql("set role authenticated")
            sql("select set_config('request.jwt.claim.sub',$1,false)", owner if token == "sim-owner" else outsider)
            sql("select set_config('request.headers',$1,false)", json.dumps({"x-portfolio-id": selected_portfolio.get()}))
        else:
            sql("set role service_role")
        if path.startswith("rpc/"):
            name = path.split("/")[1]
            assert name in {"selected_portfolio_id", "configure_portfolio_watch", "holding_watch_accounts", "save_holding_watch_review"}
            args = ",".join(f"{key} => ${i}" for i, key in enumerate(payload, 1))
            values = [json.dumps(v) if isinstance(v, dict) else v for v in payload.values()]
            return sql(f"select public.{name}({args}) as result", *values)[0]["result"]
        assert method == "GET" and path in {"holding_watch_settings", "holding_watch_checks", "holding_watch_alerts"}
        where = " where account_id=$1" if "account_id" in params else ""
        order = " order by created_at desc,id desc" if "order" in params else ""
        args = [params["account_id"].removeprefix("eq.")] if where else []
        return sql(f"select {params['select']} from public.{path}{where}{order} limit {int(params['limit'])}", *args)

    monkeypatch.setattr(storage, "request", transport)
    monkeypatch.setattr("monitoring.run.configured", lambda: False)
    monkeypatch.setattr("monitoring.run.send_email", lambda *_: pytest.fail("Unexpected email"))
    monkeypatch.setattr("hybrid_research.service.ResearchService.analyze", lambda *_: pytest.fail("Unexpected paid research"))
    monkeypatch.setenv("STOCK_COMP_HOLDING_WATCH_SCHEDULED", "true")
    monkeypatch.setenv("STOCK_COMP_AI_ALLOWED_USERS", "")
    end = latest_completed_close_date(datetime.now(timezone.utc))
    sessions = pd.bdate_range(end=end, periods=300)
    mode = "baseline"
    def market_data(symbols, *args, **kwargs):
        if mode == "failed":
            raise TimeoutError("simulated provider outage")
        frames = {}
        for symbol in symbols:
            if mode == "missing" and symbol == "AAPL":
                continue
            growth = -.002 if mode == "move" and symbol == "AAPL" else .002
            close = 100 * np.exp(np.arange(300) * growth)
            volume = np.full(300, 1000)
            if mode == "move" and symbol == "AAPL":
                close[-1] *= .90
                volume[-5:] *= 10
            frames[symbol] = pd.DataFrame({"Close": close, "Open": close, "Low": close * .99, "High": close * 1.01,
                                           "Volume": volume}, index=sessions)
        return frames, []
    monkeypatch.setattr("monitoring.holding_review.load_market_data", market_data)
    app = create_app()
    app.dependency_overrides[require_principal] = lambda: Principal(owner, access_token="sim-owner")
    client = TestClient(app)
    route = "/v1/holding-watch/scoped"
    def api(account=first, prefs=None):
        args = {"headers": {"X-Portfolio-Id": account}}
        response = (client.get(route, **args) if prefs is None else client.put(route, json=prefs, **args))
        assert response.status_code == 200, response.text
        assert response.json()["account_id"] == account
        return response.json()
    def ledger():
        sql("reset role")
        return [sql(f"select * from public.{table} order by id") for table in
                ("competition_accounts", "positions", "plans", "recommendations", "paper_actions")]

    original = ledger()
    monkeypatch.delenv("STOCK_COMP_HOLDING_WATCH_UI_ENABLED", raising=False)
    assert client.get("/v1/config").json()["holding_watch_available"] is False
    assert client.put(route, headers={"X-Portfolio-Id": first}, json={"enabled": True}).status_code == 503
    monkeypatch.setenv("STOCK_COMP_HOLDING_WATCH_UI_ENABLED", "true")
    assert client.get("/v1/config").json()["holding_watch_available"] is True
    assert client.get(route).status_code == 422
    assert client.put("/v1/holding-watch", json={"enabled": True}).status_code == 404
    assert api()["health"] == "disabled"
    prefs = {"enabled": True, "email_enabled": False, "muted_classes": ["volume_surge"]}
    assert api(prefs=prefs)["health"] == "awaiting_check"
    assert api(second)["health"] == "disabled"
    assert asyncio.run(run_once(check_setup=True))["eligible_in_batch"] == 1
    assert api(second, {**prefs, "muted_classes": []})["settings"]["muted_classes"] == []
    assert asyncio.run(run_once(check_setup=True)) == {"storage_available": True, "eligible_in_batch": 2, "email_configured": False}
    assert api()["settings"]["last_checked_at"] is None
    monkeypatch.delenv("STOCK_COMP_HOLDING_WATCH_TRIGGER", raising=False)
    assert asyncio.run(run_once())["checked"] == 2
    assert api()["health"] == "awaiting_check"
    monkeypatch.setenv("STOCK_COMP_HOLDING_WATCH_TRIGGER", "schedule")
    mode = "move"
    assert asyncio.run(run_once())["checked"] == 2
    report = api()
    assert report["health"] == "checked" and report["research_enabled"] is False
    assert {a["event_class"] for a in report["alerts"]} >= {"price_move", "sell_review", "capacity", "signal_change", "stale_plan"}
    assert "volume_surge" not in {a["event_class"] for a in report["alerts"]}
    movement, = (a for a in report["alerts"] if a["event_class"] == "price_move")
    assert movement["source_as_of"][:10] == sessions[-1].date().isoformat()
    assert movement["checked_at"] and movement["created_at"] and "preceding close" in movement["review"]["reason"]
    assert asyncio.run(run_once())["checked"] == 2
    assert [a["id"] for a in api()["alerts"]] == [a["id"] for a in report["alerts"]]
    assert all(a["ticker"] is None for a in api(second)["alerts"])
    assert api(second)["settings"]["last_report"]["reviews"] == []
    assert api(prefs={**prefs, "muted_classes": []})["settings"]["muted_classes"] == []
    assert asyncio.run(run_once())["checked"] == 2
    assert sum(a["event_class"] == "volume_surge" for a in api()["alerts"]) == 1
    mode = "missing"
    assert asyncio.run(run_once())["checked"] == 2
    gap = api()
    assert gap["health"] == "partial"
    assert any(a["event_class"] == "data_gap" and a["source_as_of"] is None for a in gap["alerts"])
    mode = "failed"
    assert asyncio.run(run_once())["failed"] == 1
    assert api()["health"] == "failed" and api(second)["health"] == "checked"
    assert api(prefs={**prefs, "enabled": False})["health"] == "disabled"
    assert asyncio.run(run_once())["checked"] == 1
    assert api(prefs=prefs)["health"] == "awaiting_check"
    app.dependency_overrides[require_principal] = lambda: Principal(outsider, access_token="sim-other")
    assert client.get(route, headers={"X-Portfolio-Id": first}).status_code == 503
    assert client.put(route, headers={"X-Portfolio-Id": first}, json=prefs).status_code == 503
    assert original == ledger()
    app.dependency_overrides[require_principal] = lambda: Principal(owner, access_token="sim-owner")
    sql("update public.competition_accounts set portfolio_version=2 where id=$1", first)
    mode = "move"
    assert asyncio.run(run_once())["checked"] == 2
    retained = api()["alerts"]
    for kind in ("price_move", "sell_review"):
        original_ids = [a["id"] for a in report["alerts"] if a["event_class"] == kind]
        assert [a["id"] for a in retained if a["event_class"] == kind] == original_ids
    # A mute between recording and claim cancels the pending send atomically.
    sql("reset role")
    alert_id = next(a["id"] for a in retained if a["event_class"] == "sell_review")
    sql("update auth.users set email='sim@example.invalid',email_confirmed_at=now() where id=$1", owner)
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://auth.example.invalid")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", "fixture")
    original_client = httpx.AsyncClient
    def identity(request):
        assert str(request.url) == "https://auth.example.invalid/auth/v1/user"
        assert request.headers["Authorization"] == "Bearer sim-owner"
        return httpx.Response(200, json={"id": owner, "email": "sim@example.invalid", "email_confirmed_at": "2026-01-01T00:00:00Z"})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(identity), **kwargs))
    email = {**prefs, "email_enabled": True, "muted_classes": []}
    assert api(first, email)["settings"]["email_enabled"]
    assert not api(second)["settings"]["email_enabled"]
    sql("reset role")
    sql("update public.holding_watch_alerts set email_status='pending' where id=$1", alert_id)
    api(second, {**prefs, "enabled": False})
    sql("reset role")
    assert sql("select email_status from public.holding_watch_alerts where id=$1", alert_id)[0]["email_status"] == "pending"
    api(first, {**email, "muted_classes": ["sell_review"]})
    assert api()["settings"]["muted_classes"] == ["sell_review"]
    sql("reset role")
    assert sql("select email_status from public.holding_watch_alerts where id=$1", alert_id)[0]["email_status"] == "cancelled"
    assert sql("select public.claim_holding_watch_email($1) as claim", alert_id)[0]["claim"] is None
    # Make the pending alert otherwise claimable. Consent in portfolio B cannot authorize mail for A.
    api(second, email)
    api(first, prefs)
    sql("reset role")
    sql("update public.holding_watch_alerts set email_status='pending',created_at=now(),portfolio_version=2 where id=$1", alert_id)
    assert sql("select public.claim_holding_watch_email($1) as claim", alert_id)[0]["claim"] is None
    api(first, email)
    sql("reset role")
    sql("update public.holding_watch_alerts set email_status='pending' where id=$1", alert_id)
    claim = sql("select public.claim_holding_watch_email($1) as claim", alert_id)[0]["claim"]
    assert claim["id"] == alert_id and claim["email"] == "sim@example.invalid"
    assert sql("select public.claim_holding_watch_email($1) as claim", alert_id)[0]["claim"] is None


def test_weekday_schedule_grace_and_activation_health():
    enabled = {"enabled": True, "enabled_since": "2026-11-01T00:00:00+00:00"}
    check = {"checked_at": "2026-11-27T22:20:00+00:00", "last_scheduled_at": "2026-11-27T22:20:00+00:00",
             "last_report": {"reviews": []}}
    monday = datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)
    assert check_health(enabled, check, False, monday) == "scheduler_unconfirmed"
    assert check_health(enabled, check, True, monday) == "checked"
    assert check_health(enabled, check, True, monday + timedelta(hours=2)) == "overdue"
    assert check_health(enabled, {}, True, monday) == "overdue"
