"""Offline hosted route tests with a real ledger export, scorer, JWT, and mocked account storage."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
import httpx
import jwt
import pandas as pd
import pytest

from api import auth, shadow_research as report
from api.public_app import create_app
from monitoring import shadow_comparison as scoring, shadow_ledger as ledger

HTTP_CLIENT = httpx.AsyncClient

OWNER, ACCOUNT, OTHER = (str(UUID(int=n)) for n in (1, 2, 3))
ROUTE = "/v1/research/shadow"
SEEN = "2026-06-02T15:00:00Z"
GENERATED = "2026-06-02T13:00:00Z"
END = "2026-10-01T15:00:00Z"


def filing(**changes):
    return dict(dict(family="warranty", ticker="AMAT", issuer="CIK1", accession="0001-001",
                     classification="risk", tier="exact", published_at="2026-06-02T14:00:00Z",
                     reason="Filed warranty accrual increased", evidence={"accrual": 12}, peer="KLAC",
                     source="https://www.sec.gov/Archives/edgar/data/1/example.htm"), **changes)


def plan(plan_id=10, generated=GENERATED):
    key = str(UUID(int=plan_id))
    return dict(user_id=OWNER, account_id=ACCOUNT, id=key, created_at=generated, generated_at=generated,
                market_as_of="2026-06-01", status="CURRENT", strategy_name="Saved strategy", warnings=[],
                portfolio_snapshot={"cash": 10000, "positions": [], "starting_capital": 10000},
                rec_count=[{"count": 1}], recommendations=[dict(plan_id=key, status="OPEN", ticker="AMAT",
                created_at=generated, recommended_action="BUY", last_price=50, price_as_of="2026-06-01",
                factor_details={"Proposed Quantity": 2, "Proposed Allocation": 100})])


@pytest.fixture
def public_file(tmp_path, monkeypatch):
    seen, end = map(report.instant, (SEEN, END))
    with ledger.open_ledger(tmp_path, seen - timedelta(days=1)) as db:
        for family in ("customer_spending", "warranty"):
            rows = [filing()] if family == "warranty" else []
            ledger.capture(db, family, seen, lambda *_: rows, lambda *_: {"private": "LOCAL_ONLY"}, lambda: seen)
        key, event, *_ = next(iter(ledger.observations(db)))
        entry, exit_day = scoring.outcome_window(event["first_seen_at"])
        # Extra weekday labels include holidays. The actual scorer selects XNYS sessions.
        index = pd.bdate_range(entry, exit_day)
        frames = {symbol: pd.DataFrame({"Open": [50.] * (len(index) - 1) + [final]}, index=index)
                  for symbol, final in (("AMAT", 45.), ("SPY", 51.), ("KLAC", 48.))}
        market = scoring.comparison_outcome(event, None, frames, end)
        assert market["status"] == "scored"
        ledger.save_outcome(db, key, end, {"secret": "LOCAL_ONLY"}, market, True)
        ledger.export_feed(db, tmp_path, end)
    path = tmp_path / "public-feed.json"
    assert "LOCAL_ONLY" not in path.read_text()
    monkeypatch.setenv("STOCK_COMP_SHADOW_FEED_FILE", str(path))
    return path


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.delenv("STOCK_COMP_SHADOW_HOSTED_FEED", raising=False)
    monkeypatch.delenv("STOCK_COMP_API_DEMO_MODE", raising=False)
    monkeypatch.setenv("STOCK_COMP_SUPABASE_URL", "https://auth.invalid")
    monkeypatch.setenv("STOCK_COMP_SUPABASE_PUBLISHABLE_KEY", "public-fixture")
    monkeypatch.setenv("STOCK_COMP_ACTIVITY_HISTORY_ENABLED", "true")
    monkeypatch.delenv("STOCK_COMP_SHADOW_FEED_FILE", raising=False)
    key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(auth, "_jwk_client", lambda _: SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())))
    now = datetime.now(timezone.utc)
    token = jwt.encode(dict(sub=OWNER, iat=now, exp=now + timedelta(minutes=5), aud="authenticated",
                            iss="https://auth.invalid/auth/v1"), key, algorithm="ES256")
    headers = {"Authorization": "Bearer " + token, "X-Portfolio-Id": ACCOUNT}
    rows, calls = [plan()], []

    def service(request):
        calls.append(request)
        assert request.headers["Authorization"] == headers["Authorization"]
        assert request.headers["apikey"] == "public-fixture"
        assert request.url.host == "auth.invalid"
        if request.url.path == "/rest/v1/rpc/selected_portfolio_id":
            assert request.method == "POST" and json.loads(request.content) == {}
            return httpx.Response(200, json=ACCOUNT)
        assert request.headers["X-Portfolio-Id"] == ACCOUNT
        assert request.method == "GET" and request.url.path == "/rest/v1/plans"
        q = request.url.params
        assert q["account_id"] == "eq." + ACCOUNT and q["user_id"] == "eq." + OWNER
        assert q["order"] == "generated_at.desc,id.desc" and "rec_count:recommendations(count)" in q["select"]
        offset = next((i + 1 for i, row in enumerate(rows) if row["id"] in q.get("or", "")), 0)
        return httpx.Response(200, json=rows[offset:offset + 1])  # Even short pages can have a successor.

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(service), **kw))
    return TestClient(create_app()), headers, rows, calls


def test_trusted_hosted_reader_keeps_web_feed_public_and_plan_join_scoped(hosted, public_file, monkeypatch):
    client, auth_headers, _, storage_calls = hosted
    data = public_file.read_bytes()
    public_requests = []
    storage_client = httpx.AsyncClient

    def feed(request):
        public_requests.append(request)
        assert str(request.url) == report.PUBLIC_FEED_URL and request.method == "GET"
        assert not {"authorization", "cookie", "x-portfolio-id", "apikey"} & set(request.headers)
        return httpx.Response(200, headers={"content-type": "application/json; charset=utf-8"},
                              stream=httpx.ByteStream(data))

    def transport(**kw):
        if kw.get("trust_env") is False:
            assert kw["follow_redirects"] is False and kw["timeout"] == 5
            return HTTP_CLIENT(transport=httpx.MockTransport(feed), **kw)
        return storage_client(**kw)

    monkeypatch.setattr(httpx, "AsyncClient", transport)
    monkeypatch.setenv("STOCK_COMP_SHADOW_HOSTED_FEED", "true")
    assert client.get(ROUTE, headers=auth_headers).json()["origin"] == "hosted"
    monkeypatch.setenv("STOCK_COMP_SHADOW_FEED_FILE", str(public_file) + ".missing")
    assert client.get(ROUTE, headers=auth_headers).json()["status"] == "not_configured"
    monkeypatch.delenv("STOCK_COMP_SHADOW_FEED_FILE")
    assert client.get(ROUTE).status_code == 401
    assert client.get(ROUTE, headers={"Authorization": auth_headers["Authorization"]}).status_code == 422
    assert not public_requests
    storage_calls.clear()
    result = client.get(ROUTE, headers=auth_headers).json()
    assert result["status"] == "ok" and result["origin"] == "hosted" and result["account_id"] == ACCOUNT
    assert result["events"][0]["plan"]["plan_id"] == plan()["id"]
    assert result["primary_statistics"] and storage_calls
    assert client.post(ROUTE + "/compare", headers=auth_headers, json=json.loads(data)).json()["origin"] == "local_unverified"
    assert len(public_requests) == 1


@pytest.mark.parametrize("status,headers,body", [
    (302, {"location": "https://elsewhere.invalid/export"}, b""),
    (503, {}, b""), (200, {"content-type": "text/html"}, b"<html>"),
    (200, {"content-type": "application/json", "content-length": "9999999"}, b"{}"),
    (200, {"content-type": "application/json"}, b"x" * (report.IMPORT_BYTES + 1)),
    (200, {"content-type": "application/json"}, b'{"schema_version": 2}'),
    (200, {"content-type": "application/json"}, json.dumps({"schema_version": 1, "events": [{}] * 251}).encode()),
    (200, {"content-type": "application/json", "content-encoding": "gzip"}, b"unexpected encoding"),
    (0, {}, b""),
], ids=["redirect", "unpopulated", "html", "declared-limit", "stream-limit", "schema", "event-limit", "encoding", "timeout"])
def test_trusted_reader_fails_closed_without_followup(monkeypatch, status, headers, body):
    requests = []
    def service(request):
        requests.append(str(request.url))
        if status == 0:
            raise httpx.ReadTimeout("testing upstream timeout")
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))
    monkeypatch.delenv("STOCK_COMP_SHADOW_FEED_FILE", raising=False)
    monkeypatch.setenv("STOCK_COMP_SHADOW_HOSTED_FEED", "true")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: HTTP_CLIENT(transport=httpx.MockTransport(service), **kw))
    result = asyncio.run(report.hosted_feed())
    assert result["status"] == "incomplete" and result["events"] == []
    assert requests == [report.PUBLIC_FEED_URL]


def test_authentication_selection_and_missing_export(hosted, monkeypatch, tmp_path):
    client, headers, _, calls = hosted
    assert client.get(ROUTE).status_code == 401
    assert client.get(ROUTE, headers={"Authorization": headers["Authorization"]}).status_code == 422
    assert client.post(ROUTE, headers=headers).status_code == 405
    response = client.get(ROUTE, headers=headers)
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["status"] == "not_configured"
    monkeypatch.setenv("STOCK_COMP_SHADOW_FEED_FILE", str(tmp_path / "absent.json"))
    assert client.get(ROUTE, headers=headers).json()["event_count"] is None
    monkeypatch.setenv("STOCK_COMP_API_DEMO_MODE", "true")
    assert client.get(ROUTE).status_code == 403
    assert calls == []


def test_ledger_to_scoped_hosted_comparison(hosted, public_file):
    client, headers, rows, calls = hosted
    rows[0].update(status="ARCHIVED", stale_at=END, invalidated_at=END, stale_reason="Superseded")
    rows.append(plan(9, "2026-06-01T13:00:00Z"))
    response = client.get(ROUTE, headers=headers)
    assert response.status_code == 200
    result = response.json()
    event, = result["events"]
    assert result["status"] == "ok" and result["account_id"] == ACCOUNT
    assert result["history_status"] == "available" and "or" in calls[-1].url.params
    assert event["plan"]["plan_id"] == rows[0]["id"] and event["plan"]["action"] == "BUY"
    assert event["plan"]["quantity"] == 2 and event["plan"]["saved_at"] == GENERATED
    assert "portfolio_snapshot" not in response.text and "factor_details" not in response.text
    market = json.loads(public_file.read_text())["events"][0]["market_outcome"]
    assert event["market_outcome"]["stock_return_pct"] == market["stock_return_pct"]
    assert "advisory_minus_plan_pp" not in event["market_outcome"]
    assert event["outcome"]["advisory_minus_plan_pp"] == pytest.approx(-market["stock_return_pct"])
    assert event["research_phase"] == "run_in" and event["outcome"]["comparison_status"] == "scored"
    assert result["primary_statistics"]["warranty"] == {"observed": 0, "paired": 0, "mean_difference_pp": None}
    assert "LOCAL_ONLY" not in response.text


def test_wrong_account_or_unexpected_foreign_row_fails_closed(hosted, public_file):
    client, headers, rows, calls = hosted
    assert client.get(ROUTE, headers={**headers, "X-Portfolio-Id": OTHER}).status_code == 403
    assert len(calls) == 1
    rows[0]["user_id"] = OTHER
    response = client.get(ROUTE, headers=headers)
    assert response.status_code == 403 and "Saved strategy" not in response.text


def test_missing_size_history_and_incomplete_recommendations(hosted, public_file, monkeypatch):
    client, headers, rows, _ = hosted
    rows[0]["recommendations"][0]["factor_details"].pop("Proposed Quantity")
    result = client.get(ROUTE, headers=headers).json()["events"][0]
    assert result["outcome"]["status"] == "scored" and result["outcome"]["advisory_minus_plan_pp"] is None
    rows[0]["rec_count"] = [{"count": 2}]
    result = client.get(ROUTE, headers=headers).json()["events"][0]
    assert result["plan"]["status"] == "snapshot_incomplete" and "action" not in result["plan"]
    rows.clear()
    assert client.get(ROUTE, headers=headers).json()["events"][0]["plan"]["status"] == "no_saved_plan"
    rows.append(plan())
    monkeypatch.setattr(report, "MAX_PAGES", 1)
    result = client.get(ROUTE, headers=headers).json()
    assert result["history_status"] == "incomplete" and result["events"][0]["outcome"]["advisory_minus_plan_pp"] is None


def test_match_checks_saved_time_and_tied_generations():
    row = plan()
    gen, seen = map(report.instant, (GENERATED, SEEN))
    event = filing(first_seen_at=SEEN)
    assert report.match_plan([(gen, seen + timedelta(seconds=1), row)], event)[0]["status"] == "no_saved_plan"
    assert report.match_plan([(gen, gen, row), (gen, gen, plan(11))], event)[0]["status"] == "ambiguous_generation"


def test_corrupt_partial_and_unstarted_exports(hosted, public_file):
    client, headers, _, _ = hosted
    raw = json.loads(public_file.read_text())
    raw["coverage"]["warranty"].update(state="error", error="TimeoutError")
    raw["events"].append({"invalid": True})
    raw.update(events_truncated=True, event_count=300)
    public_file.write_text(json.dumps(raw))
    report_data = client.get(ROUTE, headers=headers).json()
    assert report_data["status"] == "incomplete" and report_data["omitted_invalid"] == 1
    assert report_data["event_count"] == 300 and report_data["coverage"]["warranty"]["error"] == "TimeoutError"
    raw.update(events=[], last_scan_at=None, event_count=0, events_truncated=False,
               coverage={family: {"state": "not_started"} for family in report.FAMILIES})
    public_file.write_text(json.dumps(raw))
    assert client.get(ROUTE, headers=headers).json()["status"] == "pending"
    public_file.write_text("{")
    assert client.get(ROUTE, headers=headers).json()["status"] == "incomplete"


def test_primary_cutoff_and_denominator():
    before, cutoff = "2027-04-01T03:59:59Z", "2027-04-01T04:00:00Z"
    fields = dict(first_seen_at=cutoff, published_at=before)
    start, end = map(report.instant, (SEEN, cutoff))
    run_in = report.public_event(filing(**fields), start, end)
    assert run_in["research_phase"] == "run_in"
    with pytest.raises(ValueError, match="Phase"):
        report.public_event(filing(research_phase="prospective", **fields), start, end)
    primary = report.public_event(filing(first_seen_at=cutoff, published_at=cutoff), start, end)
    assert primary["research_phase"] == "prospective"
    primary["outcome"] = dict(comparison_status="scored", advisory_minus_plan_pp=-4)
    skipped = [dict(primary, tier="proxy"), dict(primary, classification="control"), run_in]
    unknown = dict(primary, outcome=dict(comparison_status="unavailable", advisory_minus_plan_pp=None))
    stats = report.primary_statistics([primary, unknown, *skipped])
    assert stats["warranty"] == dict(observed=2, paired=1, mean_difference_pp=-4)


def test_route_reads_ledger_phases_and_pending_outcomes_at_boundary(hosted, tmp_path, monkeypatch):
    cutoff = report.PRIMARY_START
    before = cutoff - timedelta(microseconds=1)
    with ledger.open_ledger(tmp_path, before) as db:
        rows = [filing(published_at=ledger.stamp(before)), filing(published_at=ledger.stamp(cutoff), accession="0001-002")]
        ledger.capture(db, "warranty", cutoff, lambda *_: rows, lambda *_: None, lambda: cutoff)
        raw = ledger.export_feed(db, tmp_path, cutoff)
    monkeypatch.setenv("STOCK_COMP_SHADOW_FEED_FILE", str(tmp_path / "public-feed.json"))

    class ExportClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cutoff.astimezone(tz)

    monkeypatch.setattr(report, "datetime", ExportClock)
    client, headers, history, _ = hosted
    history.clear()
    result = client.get(ROUTE, headers=headers).json()
    assert result["status"] == "incomplete"  # Customer-spending coverage has not started.
    assert {e["accession"]: e["research_phase"] for e in result["events"]} == {
        e["accession"]: e["research_phase"] for e in raw["events"]} == {"0001-001": "run_in", "0001-002": "prospective"}
    assert all(e["outcome"]["status"] == "pending" and e["outcome"]["exit_session"] for e in result["events"])
    assert result["primary_statistics"]["warranty"] == dict(observed=1, paired=0, mean_difference_pp=None)
    imported = client.post(ROUTE + "/compare", headers=headers, json=raw).json()
    assert imported["origin"] == "local_unverified" and imported["primary_statistics"] == {}
    assert [e["research_phase"] for e in imported["events"]] == [e["research_phase"] for e in result["events"]]


def test_bounded_import_compares_the_real_public_export_without_host_feed(hosted, public_file, monkeypatch):
    client, headers, _, calls = hosted
    raw = json.loads(public_file.read_text())
    raw["events"][0]["market_outcome"]["advisory_minus_plan_pp"] = 12345
    raw["events"][0]["market_outcome"]["decision"] = {"reason": "PRIVATE_OVERRIDE"}
    monkeypatch.delenv("STOCK_COMP_SHADOW_FEED_FILE")
    url = ROUTE + "/compare"
    assert client.post(url, json=raw).status_code == 401
    assert client.post(url, headers={"Authorization": headers["Authorization"]}, json=raw).status_code == 422
    assert client.post(url, headers={**headers, "X-Portfolio-Id": OTHER}, json=raw).status_code == 403
    response = client.post(url, headers=headers, json=raw)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["origin"] == "local_unverified" and result["account_id"] == ACCOUNT
    assert result["primary_statistics"] == {} and "PRIVATE_OVERRIDE" not in response.text
    event, = result["events"]
    assert event["plan"]["plan_id"] == plan()["id"] and event["research_phase"] == "run_in"
    assert event["outcome"]["advisory_minus_plan_pp"] == pytest.approx(-event["market_outcome"]["stock_return_pct"])
    assert event["evidence"] == {} and "LOCAL_ONLY" not in response.text
    hosted_result = client.get(ROUTE, headers=headers).json()
    assert hosted_result["origin"] == "hosted" and hosted_result["status"] == "not_configured"
    assert all(req.method == "GET" or req.url.path.endswith("/rpc/selected_portfolio_id") for req in calls)


def test_import_rejects_limits_non_export_and_private_fields_before_history(hosted, public_file):
    client, headers, _, calls = hosted
    raw = json.loads(public_file.read_text())
    url = ROUTE + "/compare"
    assert client.post(url, headers=headers, content=b"SQLite format 3\0").status_code == 415
    json_headers = {**headers, "Content-Type": "application/json"}
    assert client.post(url, headers=json_headers, content=b"SQLite format 3\0").status_code == 422
    assert client.post(url, headers=json_headers, content=iter([b" " * (1024 * 1024), b" " * (1024 * 1024 + 1)])).status_code == 413
    assert client.post(url, headers=headers, json={**raw, "events": raw["events"] * 251}).status_code == 413
    for extra in ({"account_id": OTHER}, {"primary_statistics": {"trusted": True}},
                  {"events": [{**raw["events"][0], "portfolio_snapshot": {}}]}):
        assert client.post(url, headers=headers, json={**raw, **extra}).status_code == 422
    assert calls == []


def test_fresh_export_with_stalled_family_and_exact_staleness_boundary(public_file, monkeypatch):
    raw = json.loads(public_file.read_text())
    cutoff = report.instant(END)

    class ExportClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cutoff.astimezone(tz)

    monkeypatch.setattr(report, "datetime", ExportClock)
    boundary = ledger.stamp(cutoff - timedelta(hours=4))
    raw.update(exported_at=boundary, last_scan_at=boundary)
    for family in raw["coverage"].values():
        family.update(last_attempt_at=boundary, last_success_at=boundary, scanned_through=boundary)
    def read():
        return report.parse_feed(json.dumps(raw), local=True)
    assert read()["stale"] is False
    cutoff += timedelta(microseconds=1)
    assert read()["export_stale"] is True
    raw["exported_at"] = ledger.stamp(cutoff)
    raw["coverage"]["customer_spending"]["last_success_at"] = ledger.stamp(cutoff)
    raw["coverage"]["warranty"].update(last_success_at=ledger.stamp(cutoff), scanned_through=ledger.stamp(cutoff))
    result = read()
    assert not result["export_stale"] and result["stale"]
    assert result["coverage"]["customer_spending"]["stale"] and not result["coverage"]["warranty"]["stale"]
