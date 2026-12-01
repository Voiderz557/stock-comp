"""Sector coverage, dated signal counts, and portfolio-scoped read-only routing."""
from datetime import datetime, timezone
import json

from fastapi.testclient import TestClient
import httpx
import pandas as pd
import pytest

from api import cloud_repository, sector_research as research
from api.auth import Principal, require_principal
from api.public_app import create_app
from api.qualitative_research import Votes


NOW = datetime(2026, 12, 1, 17, tzinfo=timezone.utc)
SESSION = "2026-11-30"
PORTFOLIO = "c191b474-7c76-4023-b955-b642186e994e"
PLAN = "f17d476d-7109-41ae-80f1-01f1395d130b"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("STOCK_COMP_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://test.invalid")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", "test-publishable")
    monkeypatch.delenv("STOCK_COMP_API_DEMO_MODE", raising=False)
    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected network, market scan or model call")
    monkeypatch.setattr("data.market_data.load_market_data", unexpected)
    monkeypatch.setattr("api.ticker_opinion.build_ticker_opinion", unexpected)
    monkeypatch.setattr("api.qualitative_research.ResearchService.from_env", unexpected)
    monkeypatch.setattr(cloud_repository.httpx, "AsyncClient", unexpected)


def diag(*signals, day=SESSION):
    return {"price_as_of": day, "strategy_signals": {f"Strategy {i}": v for i, v in enumerate(signals)}, "price": 120}


def plan(**updates):
    return {"id": PLAN, "status": "CURRENT", "generated_at": SESSION+"T22:10:00Z",
            "market_as_of": SESSION+"T00:00:00+00:00", "candidate_diagnostics": {
                "NVDA": diag("BUY", "AVOID", None), "AAPL": diag("BUY", "WAIT"),
                "MSFT": diag("WAIT"), "INTC": diag("AVOID"), "XOM": diag("BUY"),
                "AMD": diag("BUY", day="2026-11-27"),
            }, "recommendations": [{"ticker":"NVDA", "action":"BUY"},
                                  {"ticker":"AMD","action":"BUY"},
                                  {"ticker":"AVGO","action":"SELL","reason":"Exit review."}], **updates}


def test_coverage_is_versioned_and_available_without_a_plan():
    all_symbols = set()
    assert len(research.FUNDS) == 11
    for sector, (fund, _) in research.FUNDS.items():
        result = research.sector_snapshot(sector, [], NOW)
        symbols = [row["ticker"] for row in result["candidates"]]
        assert 10 <= len(set(symbols)) == result["covered_count"] == len(symbols) <= 41
        assert not set(symbols) & all_symbols
        all_symbols.update(symbols)
        assert result["status"] == "unobserved" and result["as_of"] is None
        assert result["observed_count"] == result["positive_count"] == result["contrary_count"] == 0
        assert all(row["classification"] == "unobserved" and row["as_of"] is None for row in result["candidates"])
        assert all(row["strategy_votes"] is None for row in result["candidates"])
        assert "no saved plan" in " ".join(result["notes"])
        assert research.MEMBERSHIP_DATE in " ".join(result["notes"])
        assert result["sources"][0]["url"].endswith(f"-{fund.lower()}.xlsx")


def test_dated_votes_and_shortlist_count_distinct_symbols_with_mixed_evidence():
    result = research.sector_snapshot("Technology", [plan()], NOW)
    rows = {row["ticker"]:row for row in result["candidates"]}
    assert result["status"] == "partial" and result["as_of"] == SESSION
    assert (result["observed_count"], result["positive_count"], result["contrary_count"]) == (5, 2, 3)
    assert rows["NVDA"]["classification"] == "mixed" and "1 unavailable" in rows["NVDA"]["explanation"]
    assert rows["MSFT"]["classification"] == "neutral"
    assert rows["AVGO"]["classification"] == "contrary" and "Exit review." in rows["AVGO"]["explanation"]
    assert rows["AAPL"]["as_of"] == SESSION and rows["INTC"]["as_of"] == SESSION
    assert rows["AMD"]["classification"] == "unobserved" and "XOM" not in rows
    assert rows["NVDA"]["strategy_votes"] == {"BUY":1, "WAIT":0, "AVOID":1, "SELL":0, "as_of":result["as_of"]}
    assert rows["MSFT"]["strategy_votes"] == {"BUY":0, "WAIT":1, "AVOID":0, "SELL":0, "as_of":SESSION}
    assert rows["AMD"]["strategy_votes"] is None  # Different session.
    assert rows["AVGO"]["strategy_votes"] is None  # Shortlist action only.


def test_share_class_normalization_and_contrary_without_other_votes():
    p = plan(candidate_diagnostics={"BRK.B": {"signal":"AVOID","price_as_of":SESSION}}, recommendations=[])
    result = research.sector_snapshot("Financials", [p], NOW)
    assert (result["observed_count"],result["positive_count"],result["contrary_count"]) == (1,0,1)
    assert result["candidates"][0]["ticker"] == "BRK-B"
    assert result["candidates"][0]["strategy_votes"] is None  # Aggregate signal only.


@pytest.mark.parametrize("signal", ["BUY", "WAIT", "AVOID", "SELL"])
def test_per_signal_limit_preserves_real_counts_or_withholds_the_payload(signal):
    other = "WAIT" if signal != "WAIT" else "BUY"
    twenty = diag(*([signal] * 20 + [other, "UNKNOWN", None]))
    twenty["strategy_signals"]["  "] = signal
    diagnostics = {"AAPL": twenty, "MSFT": diag(*([signal] * 21)),
                   "NVDA": diag("UNKNOWN", None), "AMD": diag("BUY", day=None)}
    result = research.sector_snapshot("Technology", [plan(candidate_diagnostics=diagnostics, recommendations=[])], NOW)
    rows = {r["ticker"]: r for r in result["candidates"]}
    expected = {name: 0 for name in ("BUY", "WAIT", "AVOID", "SELL")}
    expected.update({signal: 20, other: 1, "as_of": SESSION})
    assert rows["AAPL"]["strategy_votes"] == expected
    assert Votes.model_validate(expected).model_dump() == expected
    assert rows["MSFT"]["strategy_votes"] is None
    assert f"21 {signal}" in rows["MSFT"]["explanation"]
    assert rows["NVDA"]["strategy_votes"] is None
    assert rows["AMD"]["strategy_votes"] is None


@pytest.mark.parametrize("changes, state", [
    ({"status":"SUPERSEDED"}, "stale"),
    ({"market_as_of":"2026-11-20","generated_at":"2026-11-23T21:00:00Z"}, "stale"),
    ({"market_as_of":"2026-11-26"}, "unobserved"),  # Thanksgiving
    ({"generated_at":"2026-11-30T18:30:00Z"}, "unobserved"),  # pre-close
    ({"market_as_of":"2026-12-02"}, "unobserved"),
    ({"generated_at":"2026-12-02T22:00:00Z"}, "unobserved"),
    ({"generated_at":"malformed"}, "unobserved"),
])
def test_historical_and_invalid_dates(changes, state):
    result = research.sector_snapshot("Technology", [plan(**changes)], NOW)
    assert result["status"] == state
    if state == "unobserved":
        assert result["observed_count"] == 0 and result["as_of"] is None
        assert all(row["strategy_votes"] is None for row in result["candidates"])


def test_existing_market_cache_adds_context_only_and_never_opens_a_future_close(tmp_path):
    pytest.importorskip("pyarrow")
    # Tuesday's regular session has not closed at NOW.
    frame = pd.DataFrame({"Close":[123.0,134.0,150.0]}, index=pd.to_datetime([SESSION,"2026-12-01","2026-12-02"]))
    frame.to_parquet(tmp_path / "XOM.parquet")
    pd.DataFrame({"Close":[98.0]}, index=pd.to_datetime(["2026-11-20"])).to_parquet(tmp_path / "CVX.parquet")
    (tmp_path / "COP.parquet").write_bytes(b"invalid")
    (tmp_path / "SLB.pkl").write_bytes(b"ignore")
    result = research.sector_snapshot("Energy", [], NOW)
    rows = {row["ticker"]:row for row in result["candidates"]}
    assert rows["XOM"]["close_context"] == {"as_of":SESSION,"close":123.0,"stale":False}
    assert rows["CVX"]["close_context"]["stale"] is True
    assert "close_context" not in rows["COP"] and "close_context" not in rows["SLB"]
    assert result["status"] == "unobserved" and result["observed_count"] == 0


@pytest.mark.parametrize("principal,code", [
    (None, 401), (Principal("demo",is_demo=True), 403), (Principal("missing"), 403),
])
def test_caller_must_be_signed_in_before_loading(principal, code):
    app = create_app()
    if principal:
        app.dependency_overrides[require_principal] = lambda: principal
    with TestClient(app) as client:
        assert client.get("/v1/research/sector/energy").status_code == code


def test_unsupported_sector_is_rejected_before_storage():
    app = create_app()
    app.dependency_overrides[require_principal] = lambda: Principal("owner",access_token="user-token")
    with TestClient(app) as client:
        assert client.get("/v1/research/sector/anything").status_code == 422


def test_tech_alias_returns_the_full_technology_sample(monkeypatch):
    async def no_plan(access_token, limit):
        assert access_token == "user-token" and limit == 1
        return []

    monkeypatch.setattr(research, "load_plan_history", no_plan)
    app = create_app()
    app.dependency_overrides[require_principal] = lambda: Principal("owner", access_token="user-token")
    with TestClient(app) as client:
        alias = client.get("/v1/research/sector/tech")
        assert alias.status_code == 200
        assert alias.json()["sector"] == "Technology"
        assert alias.json() == client.get("/v1/research/sector/technology").json()


@pytest.mark.parametrize("has_plan", [False, True])
def test_route_uses_selected_portfolio_and_reads_only_one_selected_plan(monkeypatch, has_plan):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(research, "datetime", Clock)
    calls = []
    def handler(req):
        calls.append(req.url.path)
        assert req.headers["Authorization"] == "Bearer user-token"
        assert req.headers["apikey"] == "test-publishable"
        if req.url.path == "/rest/v1/rpc/get_account_plan_history":
            assert req.method == "POST" and json.loads(req.content) == {"p_limit":1}
            assert req.headers["X-Portfolio-Id"] == PORTFOLIO
            return httpx.Response(200,json=[plan()] if has_plan else [])
        assert req.url.path == "/rest/v1/plans" and req.method == "GET"
        assert req.url.params["id"] == f"in.({PLAN})"
        return httpx.Response(200,json=[{"id":PLAN,"portfolio_snapshot":{
            "candidate_diagnostics":{"LLY":diag("BUY")}, "cash":9999999}}])

    monkeypatch.setattr(cloud_repository.httpx,"AsyncClient",
                        lambda **kwargs: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler),**kwargs))
    app = create_app()
    app.dependency_overrides[require_principal] = lambda: Principal("owner",access_token="user-token")
    with TestClient(app) as client:
        response = client.get("/v1/research/sector/health-care", headers={"X-Portfolio-Id": PORTFOLIO})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["sector"] == "Health care" and result["covered_count"] > 0
        assert result["positive_count"] == int(has_plan)
        assert len(calls) == (2 if has_plan else 1)
        assert "cash" not in response.text and "user-token" not in response.text
        assert "no-store" in response.headers["cache-control"]


REAL_ASYNC_CLIENT = httpx.AsyncClient
