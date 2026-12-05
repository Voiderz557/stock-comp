"""HTTP and worker boundaries. SQL concurrency invariants are exercised against disposable PostgreSQL in web/tests."""
import asyncio
from copy import deepcopy
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api import plan_jobs
from api.auth import Principal, require_principal


def test_explicit_backend_selection(monkeypatch):
    monkeypatch.delenv("STOCK_COMP_PLAN_JOB_BACKEND", raising=False)
    assert type(plan_jobs.configured_plan_jobs()) is plan_jobs.PlanJobs
    monkeypatch.setenv("STOCK_COMP_PLAN_JOB_BACKEND", "Supabase")
    assert isinstance(plan_jobs.configured_plan_jobs(), plan_jobs.DurablePlanJobs)
    monkeypatch.setenv("STOCK_COMP_PLAN_JOB_BACKEND", "typo")
    with pytest.raises(ValueError, match="BACKEND"):
        plan_jobs.configured_plan_jobs()


def test_shared_transport_uses_server_key_and_fails_closed(monkeypatch):
    monkeypatch.setenv("STOCK_COMP_SUPABASE_SECRET_KEY", "sb_secret_fixture")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://example.invalid")
    sent = []

    def unavailable(request):
        sent.append(request)
        return httpx.Response(404, json={"message": "private-provider-diagnostic"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(unavailable), **kw))
    jobs = plan_jobs.DurablePlanJobs()
    owner, request, account = (str(uuid4()) for _ in range(3))
    with pytest.raises(HTTPException) as error:
        asyncio.run(jobs.admit(owner, request, (account, 1, "Baseline", 100, 5, "BROAD"), None,
                               lambda *_: pytest.fail("Unexpected local execution")))
    assert error.value.status_code == 503 and "private-provider" not in error.value.detail
    assert jobs.active is None and len(sent) == 1
    assert sent[0].url.path == "/rest/v1/rpc/plan_scan_claim"
    assert sent[0].headers["apikey"] == "sb_secret_fixture"
    assert "authorization" not in sent[0].headers
    assert b"sb_secret" not in sent[0].content


def test_two_api_instances_share_status_and_only_return_the_committed_snapshot(monkeypatch):
    from api import public_app

    monkeypatch.setenv("STOCK_COMP_PLAN_JOB_BACKEND", "supabase")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_SECRET_KEY", "sb_secret_fixture")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", "sb_publishable_fixture")
    owner, account, job_id, plan_id, request = (str(uuid4()) for _ in range(5))
    token = "user-session-fixture"
    entered, release = Event(), Event()
    current = {"account": {"id": account, "portfolio_version": 1}, "portfolio": {"cash": 100},
               "positions": [], "recommendations": [], "plan": {"status": "NONE"}}
    status = dict(id=job_id, status="RUNNING", stage="Starting market scan", detail="", elapsed_seconds=1, error=None)
    calls = []

    async def rpc(name, **params):
        assert token not in repr(params)
        calls.append((name, params))
        if name == "claim":
            assert params["account"] == account and params["request"] == request
            assert params["version"] == 1 and params["base_plan"] == current["plan"].get("id")
            return {"claimed": sum(n == "claim" for n, _ in calls) == 1, "remaining_seconds": 580, "progress": status.copy()}
        if name == "lookup":
            if params["owner"] != owner:
                return None
            return {"progress": status.copy(), "account_id": account, "version": 1, "plan_id": plan_id}
        assert name == "update" and params["op"] == "commit" and params["token"] == calls[0][1]["token"]
        assert params["payload"]["expected_portfolio_version"] == 1
        assert params["payload"]["portfolio_snapshot"]["account_id"] == account
        current["plan"] = {"status": "CURRENT", "id": plan_id}
        status.update(status="SUCCEEDED", stage="Plan saved")
        return "ok"

    async def load(session):
        assert session == token
        return deepcopy(current)

    def build(*args, **kwargs):
        entered.set()
        assert release.wait(4)
        return {"strategy_name": "Momentum V2", "market_data_as_of": "2024-01-01T00:00:00Z",
                "holdings": [], "buys": [], "no_purchase_explanation": "No candidates."}

    monkeypatch.setattr(public_app, "load_account_snapshot", load)
    monkeypatch.setattr(public_app, "build_cloud_plan", build)
    monkeypatch.setattr(public_app, "save_current_trading_plan", lambda *_a, **_kw: pytest.fail("Unfenced save"))
    apps = [public_app.create_app() for _ in range(2)]
    for app in apps:
        app.state.plan_jobs.rpc = rpc
        app.dependency_overrides[require_principal] = lambda: Principal(owner, access_token=token)
    body = {"request_id": request, "strategy": "Momentum V2"}
    path = f"/v1/plan-jobs/{job_id}"
    with TestClient(apps[0]) as writer, TestClient(apps[1]) as reader:
        try:
            assert writer.post("/v1/plan-jobs", json=body).status_code == 202
            assert entered.wait(1)
            assert reader.post("/v1/plan-jobs", json=body).json()["id"] == job_id
            assert reader.get(path).json()["status"] == "RUNNING"
            apps[1].dependency_overrides[require_principal] = lambda: Principal(str(uuid4()), access_token="other")
            assert reader.get(path).status_code == 404
            apps[1].dependency_overrides[require_principal] = lambda: Principal(owner, access_token=token)
        finally:
            release.set()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            done = reader.get(path).json()
            if done["status"] == "SUCCEEDED":
                break
            sleep(.01)
        assert done["snapshot"]["plan"]["id"] == plan_id
        assert reader.post("/v1/plan-jobs", json=body).json()["status"] == "SUCCEEDED"
        assert sum(name == "update" for name, _ in calls) == 1
        current["plan"]["id"] = str(uuid4())
        assert reader.get(path).status_code == 409
        current["plan"]["id"] = plan_id
        current["account"]["portfolio_version"] = 2
        assert reader.get(path).status_code == 409
        current["account"]["id"] = str(uuid4())
        assert reader.get(path).status_code == 404


def test_interruption_leaves_recovery_to_the_database_and_uses_remaining_budget():
    async def run():
        received = []
        entered = asyncio.Event()

        async def execute(progress, timeout, job):
            assert timeout == 7
            entered.set()
            await asyncio.Future()

        async def rpc(name, **params):
            received.append(name)
            return {"claimed": True, "remaining_seconds": 7, "progress": {"id": str(uuid4())}}

        jobs = plan_jobs.DurablePlanJobs(rpc)
        await jobs.admit(str(uuid4()), str(uuid4()), (str(uuid4()), 1, "Baseline", 100, 5, "BROAD"), None, execute)
        await asyncio.wait_for(entered.wait(), 1)
        task = jobs.active.task
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert jobs.active is None and received == ["claim"]
    asyncio.run(run())
