"""Real multi-session PostgreSQL tests. Test-only dependencies: pgserver and psycopg[binary].

The fixture creates a fresh local cluster. It never accepts an external DSN.
Only the PostgREST transport and the model provider are simulated.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx
import pytest

from hybrid_research.service import ResearchService, Settings
from hybrid_research.storage import BudgetUnavailable, SupabaseResearchStore
from tests.test_hybrid_service import NOW, OUTPUT, ROW

psycopg = pytest.importorskip("psycopg")
pgserver = pytest.importorskip("pgserver")
from psycopg import sql
from psycopg.types.json import Jsonb

MIGRATION = Path(__file__).resolve().parents[1] / "supabase/migrations/20261201130000_hybrid_research_spend.sql"
CFG = Settings(True, daily=2, monthly=25, rpm=4)


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    with pgserver.get_server(tmp_path_factory.mktemp("research-postgres")) as server:
        with psycopg.connect(server.get_uri(), autocommit=True) as db:
            db.execute("create role anon; create role authenticated; create role service_role bypassrls")
            db.execute(MIGRATION.read_text(encoding="utf-8"))
        yield server


@pytest.fixture
def stores(cluster, monkeypatch):
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://disposable.invalid")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_SECRET_KEY", "sb_secret_test")
    with psycopg.connect(cluster.get_uri(), autocommit=True) as db:
        db.execute("truncate private.hybrid_research_attempts")

    def handle(req):
        assert req.method == "POST" and req.url.host == "disposable.invalid"
        assert req.headers["apikey"] == "sb_secret_test" and "authorization" not in req.headers
        name = req.url.path.removeprefix("/rest/v1/rpc/")
        assert name in {"hybrid_research_reserve", "hybrid_research_settle", "hybrid_research_usage"}
        payload = json.loads(req.content)
        params = [sql.SQL("{} => %s").format(sql.Identifier(k)) for k in payload]
        query = sql.SQL("select public.{}({})").format(sql.Identifier(name), sql.SQL(",").join(params))
        values = [Jsonb(v) if isinstance(v, dict) else v for v in payload.values()]
        with psycopg.connect(cluster.get_uri()) as con:
            con.execute("set local role service_role")
            result = con.execute(query, values).fetchone()[0]
        return httpx.Response(200, json=result)

    def make(after_commit=None):
        def transport(request):
            result = handle(request)
            if after_commit:
                after_commit(request)
            return result
        return SupabaseResearchStore(transport=httpx.MockTransport(transport))
    return make


def key(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


@pytest.mark.parametrize(("cfg", "same_key", "allowed", "reason"), [
    (replace(CFG, daily=.015), False, 1, "daily_budget_exhausted"),
    (replace(CFG, monthly=.03), False, 2, "monthly_budget_exhausted"),
    (CFG, False, 4, "rate_limit_exhausted"),
    (CFG, True, 1, "request_in_flight"),
])
def test_concurrent_independent_workers(stores, cfg, same_key, allowed, reason):
    gate = Barrier(8)
    def run(index):
        store = stores()
        gate.wait(timeout=15)
        try:
            # 30,000 * 400 + 1,800 * 1,600 = 14,880,000 nanodollars.
            return store.begin_attempt(key(0 if same_key else index), cfg, 30_000, 1800)
        except BudgetUnavailable as error:
            return str(error)
    with ThreadPoolExecutor(max_workers=8) as pool:
        result = list(pool.map(run, range(8)))
    assert result.count(reason) == 8 - allowed
    usage = stores().usage_summary()
    assert usage["daily_usd"] == pytest.approx(allowed * .01488)
    assert usage["in_flight"] == usage["requests_last_minute"] == allowed


def test_rpc_reply_loss_retries_same_attempt_and_settlement(stores):
    attempts = {}
    def lose_first(request):
        body = json.loads(request.content)
        if body:
            seen = attempts.setdefault(request.url.path, [])
            seen.append(body)
            if len(seen) == 1:
                raise httpx.ReadTimeout("simulated lost reply")
    first = stores(lose_first)
    ident = first.begin_attempt(key(1), CFG, 2048, 1800)
    first.settle_attempt(ident, key(1), CFG, 123, 45, False, {"raw":"ok", "generated_at":"test"})
    assert all(len(seen) == 2 and seen[0] == seen[1] for seen in attempts.values())
    fresh = stores()
    assert fresh.begin_attempt(key(1), CFG, 2048, 1800)["raw"] == "ok"
    assert fresh.usage_summary() == {
        "daily_usd": .0001212, "monthly_usd": .0001212, "in_flight": 0,
        "requests_last_minute": 1, "input_tokens": 123, "output_tokens": 45,
    }
    with pytest.raises(psycopg.Error, match="Conflicting research settlement"):
        fresh.settle_attempt(ident, key(1), CFG, None, None, True, None)


def test_orphan_after_worker_restart_stays_charged(stores, cluster):
    old = stores()
    ident = old.begin_attempt(key(1), CFG, 30_000, 1800)
    fresh = stores()
    with pytest.raises(BudgetUnavailable, match="request_in_flight"):
        fresh.begin_attempt(key(1), CFG, 30_000, 1800)
    with psycopg.connect(cluster.get_uri(), autocommit=True) as con:
        # Assert the recorded charge directly, independent of UTC date rollover.
        con.execute("update private.hybrid_research_attempts set started_at=clock_timestamp()-interval '6 minutes'")
    next_id = fresh.begin_attempt(key(1), CFG, 30_000, 1800)
    assert next_id != ident
    with psycopg.connect(cluster.get_uri()) as con:
        rows = con.execute("select state,charged_nanos from private.hybrid_research_attempts order by started_at").fetchall()
    assert rows == [("ambiguous", 14_880_000), ("reserved", 14_880_000)]
    fresh.settle_attempt(next_id, key(1), CFG, None, None, True, None)
    assert fresh.usage_summary()["requests_last_minute"] == 1


def test_full_postgres_restart_retains_hold_and_original_settlement_price(tmp_path):
    directory = tmp_path / "restart-cluster"
    reservation = uuid4()
    reserve = "select public.hybrid_research_reserve(%s,%s,'gpt-4.1-mini',30000,1800,400,1600,2000000000,25000000000,4)"
    with pgserver.get_server(directory) as server:
        with psycopg.connect(server.get_uri(), autocommit=True) as db:
            db.execute("create role anon; create role authenticated; create role service_role bypassrls")
            db.execute(MIGRATION.read_text(encoding="utf-8"))
            db.execute("set role service_role")
            assert db.execute(reserve, (reservation, key(1))).fetchone()[0] == {"reservation": str(reservation)}
    with pgserver.get_server(directory) as restarted:
        with psycopg.connect(restarted.get_uri(), autocommit=True) as db:
            db.execute("set role service_role")
            assert db.execute("select public.hybrid_research_usage()").fetchone()[0]["in_flight"] == 1
            assert db.execute(reserve, (uuid4(), key(1))).fetchone()[0] == {"blocked":"request_in_flight"}
            db.execute("reset role")
            db.execute("update private.hybrid_research_tariffs set input_nanos=800")
            db.execute("set role service_role")
            assert db.execute(reserve, (uuid4(), key(2))).fetchone()[0] == {"blocked":"unapproved_model_price"}
            assert db.execute("select public.hybrid_research_settle(%s,'metered',100,200,null)", (reservation,)).fetchone()[0]
            assert db.execute("select public.hybrid_research_usage()").fetchone()[0]["monthly_usd"] == .00036


def test_authorized_dollar_caps_and_utc_windows_survive_instance_change(cluster, stores):
    first = stores()
    ident = first.begin_attempt(key(0), CFG, 30_000, 1800)
    # Seed a nearly exhausted day and month without making external calls.
    with psycopg.connect(cluster.get_uri()) as db:
        db.execute("update private.hybrid_research_attempts set charged_nanos=1999000000 where id=%s", (ident,))
    with pytest.raises(BudgetUnavailable, match="daily_budget_exhausted"):
        stores().begin_attempt(key(1), replace(CFG, daily=200), 30_000, 1800)
    with psycopg.connect(cluster.get_uri()) as db:
        db.execute("update private.hybrid_research_attempts set daily_limit=30000000000,charged_nanos=24999000000")
    with pytest.raises(BudgetUnavailable, match="monthly_budget_exhausted"):
        stores().begin_attempt(key(2), replace(CFG, daily=30, monthly=250), 30_000, 1800)
    with psycopg.connect(cluster.get_uri()) as db:
        db.execute("update private.hybrid_research_attempts set started_at=(date_trunc('month',now() at time zone 'UTC0') "
                   "at time zone 'UTC0') - interval '1 second'")
    assert stores().begin_attempt(key(3), CFG, 30_000, 1800)


def test_private_tables_and_rpc_roles(cluster, stores):
    with psycopg.connect(cluster.get_uri()) as db:
        for role in ("anon", "authenticated", "service_role"):
            privileges = db.execute(
                "select has_function_privilege(%s,oid,'EXECUTE') from pg_proc "
                "where pronamespace='public'::regnamespace and proname like 'hybrid_research_%%'", (role,)
            ).fetchall()
            assert privileges == [(role == "service_role",)] * 3
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert not db.execute("select has_table_privilege(%s,'private.hybrid_research_attempts',%s)",
                                      (role,privilege)).fetchone()[0]


def test_blocked_price_budget_and_ambiguous_retry_make_no_unreserved_provider_call(stores):
    from openai import AsyncOpenAI
    calls = []
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("provider may have accepted")
    async def run():
        async with AsyncOpenAI(api_key="mock", max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))) as client:
            async def no_sleep(_): pass
            for cfg, reason in [
                (replace(CFG, input_rate=.01), "unapproved_model_price"),
                (replace(CFG, model="unpriced-model"), "unapproved_model_price"),
                (replace(CFG, daily=.000001), "daily_budget_exhausted"),
            ]:
                service = ResearchService(cfg, stores(), client, lambda: NOW, no_sleep)
                assert (await service.analyze("ABC", [ROW], as_of=NOW))["reason"] == reason
                assert calls == []
            service = ResearchService(replace(CFG, rpm=1), stores(), client, lambda: NOW, no_sleep)
            assert (await service.analyze("ABC", [ROW], as_of=NOW))["reason"] == "provider_outcome_unknown"
            assert (await service.analyze("ABC", [ROW], as_of=NOW))["reason"] == "rate_limit_exhausted"
            assert len(calls) == 1
            body = json.loads(calls[0].content)
            assert body["model"] == "gpt-4.1-mini" and body["max_output_tokens"] == 1800
            encoded_schema = json.dumps(body["text"]["format"], sort_keys=True, separators=(",",":"), ensure_ascii=False)
            bound = 2048 + sum(len(text.encode()) for text in (body["instructions"], body["input"], encoded_schema))
            # $0.40 and $1.60 per million tokens; ambiguous dispatch retains both full bounds.
            expected = (bound * 400 + 1800 * 1600) / 1_000_000_000
            usage = stores().usage_summary()
            assert usage["daily_usd"] == usage["monthly_usd"] == expected
            assert usage["in_flight"] == 0
    asyncio.run(run())


def test_ambiguous_then_explicit_second_click_metered_once_each_and_cached_across_services(stores):
    from openai import AsyncOpenAI
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(500, json={"error":{"message":"unknown outcome"}})
        return httpx.Response(200, json={
            "id":"resp_test", "object":"response", "created_at":NOW.timestamp(), "status":"completed",
            "model":"gpt-4.1-mini", "output":[{"type":"message","id":"m","role":"assistant","status":"completed",
            "content":[{"type":"output_text","text":json.dumps(OUTPUT),"annotations":[]}]}],
            "usage":{"input_tokens":300,"output_tokens":120,"total_tokens":420},
        })
    async def run():
        async def no_sleep(_): pass
        async with AsyncOpenAI(api_key="mock", max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))) as client:
            first = ResearchService(CFG, stores(), client, lambda: NOW, no_sleep)
            assert (await first.analyze("ABC", [ROW], as_of=NOW))["reason"] == "provider_outcome_unknown"
            assert len(calls) == 1
            for cached in (False, True):
                service = ResearchService(CFG, stores(), client, lambda: NOW, no_sleep)
                result = await service.analyze("ABC", [ROW], as_of=NOW)
                assert result["status"] == "ok" and result["cached"] is cached
            assert len(calls) == 2
            usage = stores().usage_summary()
            assert usage["in_flight"] == 0 and usage["requests_last_minute"] == 2
            assert usage["input_tokens"] == 300 and usage["output_tokens"] == 120
            assert usage["daily_usd"] > .003 + (300 * 400 + 120 * 1600)/1e9
    asyncio.run(run())
