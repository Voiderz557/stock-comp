from datetime import date, datetime
import json
import sqlite3

import pandas as pd
import pytest

from monitoring.shadow_comparison import (
    comparison_from_market, comparison_outcome, decision_at_observation, local_plan_at, normalize_cloud_plan, outcome_window,
)
from paper_trading import plan_store


SEEN = datetime.fromisoformat("2026-04-06T09:29:59-04:00")
GENERATED = "2026-04-02T20:05:00+00:00"  # Thursday before Good Friday.
MATURE = datetime.fromisoformat("2026-07-08T09:30:00-04:00")
EVENT = dict(first_seen_at=SEEN.isoformat(), ticker="AMD", peer="INTC", tier="exact",
             family="warranty", classification="risk")
SPEND = dict(EVENT, family="customer_spending", classification="positive")


def store_plan(db, monkeypatch, generated=GENERATED, ticker="AMD"):
    monkeypatch.setattr(plan_store, "_now_iso", lambda: generated)
    return plan_store.save_plan(
        {"buys": [{"Ticker": ticker, "Price": 10, "Price As Of": "2026-04-02", "Quantity": 20,
                   "Allocation": 200, "Reason": "PRIVATE ACCOUNT NOTE"}],
         "mode": "test", "price_session_end": "2026-04-02",
         "cash_after": 800, "remaining_capacity_before": 1000, "remaining_capacity_after": 800},
        {"Cash": 1000, "Realized P&L": 10, "Starting Capital": 1000}, [], db_path=db)


def cloud():
    return dict(id="p1", generated_at=GENERATED, market_as_of="2026-04-02T23:59:59Z",
                status="CURRENT", portfolio_snapshot={"cash": 1000, "positions": [], "starting_capital": 1000,
                                                      "account_id": "PRIVATE ACCOUNT ID"},
                recommendations=[{"ticker": "AMD", "recommended_action": "BUY", "status": "OPEN",
                                  "price_as_of": "2026-04-02", "last_price": 10, "reason": "PRIVATE NOTE",
                                  "factor_details": {"Proposed Quantity": 20, "Proposed Allocation": 200}}])


@pytest.fixture
def prices():
    days = pd.bdate_range("2026-04-07", "2026-07-08", tz="America/New_York")
    days = days[~days.strftime("%m-%d").isin(["05-25", "06-19", "07-03"])]
    assert len(days) == 64
    def frame(end):
        return pd.DataFrame({"Open": [50.] * 63 + [end], "Close": 9999., "NominalOpen": 1.}, index=days)
    return {"AMD": frame(40.), "SPY": frame(55.), "INTC": frame(50.)}


@pytest.mark.parametrize(("seen", "entry", "exit_day"), [
    ("2026-04-06T13:29:59.999999Z", "2026-04-07", "2026-07-08"),
    ("2026-04-06T13:30:00Z", "2026-04-08", "2026-07-09"),
    ("2026-04-07T01:00:00Z", "2026-04-08", "2026-07-09"),  # April 6 after hours, Eastern.
    ("2026-04-03T16:00:00Z", "2026-04-07", "2026-07-08"),
    ("2026-03-08T17:00:00-03:00", "2026-03-10", "2026-06-09"),
    ("2026-11-27T09:29:00-05:00", "2026-11-30", "2027-03-03"),
    ("2026-11-27T13:01:00-05:00", "2026-12-01", "2027-03-04"),
])
def test_window_from_observation_across_holidays_dst_and_early_close(seen, entry, exit_day):
    assert outcome_window(seen) == (date.fromisoformat(entry), date.fromisoformat(exit_day))


def test_calendar_bounds_and_naive_time():
    for bad in ("2026-11-27", "2029-01-01T00:00:00Z"):
        with pytest.raises(ValueError):
            outcome_window(bad)


def test_missing_db_creates_no_directory(tmp_path):
    assert local_plan_at(tmp_path / "missing" / "db", SEEN, "AMD") is None
    assert not list(tmp_path.iterdir())


def test_original_schema_readonly_asof_and_allowlist(tmp_path, monkeypatch):
    db = tmp_path / "example #1.sqlite"
    first = store_plan(db, monkeypatch)
    store_plan(db, monkeypatch, "2026-04-06T13:29:59.000001Z", "INTC")
    before = db.read_bytes(), db.stat().st_mtime_ns, list(tmp_path.iterdir())
    original = sqlite3.connect
    def readonly(database, **kwargs):
        assert "mode=ro" in database and kwargs["uri"]
        return original(database, **kwargs)
    monkeypatch.setattr(sqlite3, "connect", readonly)
    plan = local_plan_at(db, SEEN, "amd")
    assert (plan["plan_id"], plan["generated_at"], plan["action"], plan["price"]) == (first, GENERATED, "BUY", 10)
    assert (plan["quantity"], plan["allocation"], plan["cash"], plan["cash_after"]) == (20, 200, 1000, 800)
    assert plan["eligible"] and plan["holdings_known"] and plan["held_long_quantity"] == 0
    assert "PRIVATE" not in json.dumps(plan)
    absent = local_plan_at(db, SEEN, "XYZ")
    assert absent["action"] == "NOT_LISTED" and absent["eligible"] is None
    assert before == (db.read_bytes(), db.stat().st_mtime_ns, list(tmp_path.iterdir()))


@pytest.mark.parametrize("update", ["UPDATE trading_plans SET needs_regeneration=1",
                                   "UPDATE plan_recommendations SET status='DISMISSED'",
                                   "UPDATE trading_plans SET price_session_end='2026-04-01'"])
def test_invalid_latest_never_falls_back(tmp_path, monkeypatch, update):
    db = tmp_path / "plans"
    store_plan(db, monkeypatch)
    store_plan(db, monkeypatch, "2026-04-02T20:06:00Z")
    with sqlite3.connect(db) as conn:
        column = "plan_id" if "recommendations" in update else "id"
        conn.execute(f"{update} WHERE {column}=2")
    assert local_plan_at(db, SEEN, "AMD") is None


def test_ambiguous_and_incomplete_holdings(tmp_path, monkeypatch):
    db = tmp_path / "plans"
    store_plan(db, monkeypatch)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE trading_plans SET account_snapshot=?", (json.dumps({"Cash": 1000, "Open Position IDs": [7]}),))
    assert not local_plan_at(db, SEEN, "AMD")["holdings_known"]
    store_plan(db, monkeypatch)  # Tied timestamps cannot order plans.
    assert local_plan_at(db, SEEN, "AMD") is None


def test_market_window_does_not_read_prices_until_exit_open(prices):
    class NoReads(dict):
        def get(self, key):
            pytest.fail("Premature price read")
    pending = comparison_outcome(EVENT, None, NoReads(), datetime.fromisoformat("2026-07-08T13:29:59.999999Z"))
    assert pending["status"] == "pending" and pending["exit_session"] == "2026-07-08"
    assert pending["stock_return_pct"] is None
    prices["AMD"].loc[pd.Timestamp("2026-07-09", tz="America/New_York")] = [float("nan")] * 3
    result = comparison_outcome(EVENT, None, prices, MATURE)
    assert set(pending) == set(result)
    assert (result["status"], result["comparison_status"]) == ("scored", "unavailable")
    assert result["advisory_minus_plan_pp"] is None
    fee_ratio = .9995 / 1.0005
    assert result["stock_return_pct"] == pytest.approx(100 * (.8 * fee_ratio - 1))
    assert result["spy_return_pct"] == pytest.approx(100 * (1.1 * fee_ratio - 1))
    assert result["stock_minus_peer_pp"] == pytest.approx(-20 * fee_ratio)


@pytest.mark.parametrize("gap", ["missing", "duplicate", "invalid"])
def test_exact_common_sessions_required(prices, gap):
    peer = prices["INTC"]
    if gap == "missing":
        prices["INTC"] = peer.drop(peer.index[10])
    elif gap == "duplicate":
        prices["INTC"] = pd.concat([peer, peer.iloc[[10]]])
    else:
        peer.iloc[10, 0] = float("inf")
    result = comparison_outcome(EVENT, None, prices, MATURE)
    assert result["status"] == "unavailable" and result["spy_return_pct"] is None


def test_local_and_cloud_score_same_authorized_buy_and_market_replay(tmp_path, monkeypatch, prices):
    db = tmp_path / "plans"
    store_plan(db, monkeypatch)
    plan = normalize_cloud_plan(cloud(), "AMD", SEEN)
    assert "PRIVATE" not in json.dumps(plan)
    a = comparison_outcome(EVENT, local_plan_at(db, SEEN, "AMD"), prices, MATURE)
    b = comparison_outcome(EVENT, plan, prices, MATURE)
    market = comparison_outcome(EVENT, None, prices, MATURE)
    assert a == b == comparison_from_market(EVENT, plan, market, MATURE)
    assert b["comparison_status"] == "scored" and b["reason"] == "warranty_veto"
    assert b["advisory_return_pct"] == 0 and b["plan_return_pct"] == b["stock_return_pct"]
    assert b["improvement_pp"] == b["advisory_minus_plan_pp"] == -b["stock_return_pct"]
    assert b["advisory_alpha_spy_pp"] == -b["spy_return_pct"]
    assert b["plan_alpha_spy_pp"] == b["stock_minus_spy_pp"]
    assert comparison_outcome(SPEND, plan, prices, MATURE)["improvement_pp"] == 0
    assert comparison_from_market(EVENT, plan, dict(market, exit_session="2026-07-09"), MATURE)["status"] == "unavailable"


def test_add_requires_dated_eligibility_spare_cash_and_capacity(prices):
    row = cloud()
    snap = row["portfolio_snapshot"]
    row["recommendations"] = []
    snap["candidate_diagnostics"] = {"AMD": {"status": "NOT_SELECTED", "candidate_rank_score": 0,
                                            "price": 10., "price_as_of": "2026-04-02"}}
    def score():
        return comparison_outcome(SPEND, normalize_cloud_plan(row, "AMD", SEEN), prices, MATURE)
    result = score()
    assert result["reason"] == "spend_add" and result["plan_return_pct"] == 0
    assert (result["decision"]["baseline_exposure"], result["decision"]["advisory_exposure"]) == ("cash", "long")
    assert result["advisory_return_pct"] == result["improvement_pp"] == result["stock_return_pct"]
    snap["cash"] = 10.  # One reference share plus the 5 bp entry fee is required.
    assert score()["reason"] == "insufficient_unreserved_cash"
    snap["cash"] = 1000.
    del snap["starting_capital"]
    assert score()["reason"] == "unverified_spare_capacity"
    del snap["candidate_diagnostics"]
    assert score()["improvement_pp"] is None


@pytest.mark.parametrize(("action", "side", "expected"), [
    ("WAIT", "LONG", "HOLD"), ("SELL", "LONG", "SELL"), ("WAIT", "SHORT", "SHORT")])
def test_veto_leaves_existing_holding_exit_and_short_alone(action, side, expected, prices):
    row = cloud()
    row["recommendations"][0]["recommended_action"] = action
    row["portfolio_snapshot"]["positions"] = [dict(ticker="AMD", side=side, quantity=40)]
    plan = normalize_cloud_plan(row, "AMD", SEEN)
    assert plan["action"] == expected
    assert plan["held_short_quantity" if side == "SHORT" else "held_long_quantity"] == 40
    out = comparison_outcome(EVENT, plan, prices, MATURE)
    assert out["improvement_pp"] == 0 and out["plan_return_pct"] is None
    assert out["decision"]["changed"] is False and out["decision"]["baseline_exposure"] is None


@pytest.mark.parametrize("problem", ["stale", "revised", "future", "old_price", "mutated_rec", "missing_action"])
def test_cloud_fails_closed_on_revisions_and_missing_information(prices, problem):
    row = cloud()
    if problem == "stale":
        row["status"] = "STALE"
    elif problem == "revised":
        row["updated_at"] = "2026-04-03T01:00:00Z"
    elif problem == "future":
        row["generated_at"] = "2026-04-06T13:30:00Z"
    elif problem == "old_price":
        row["recommendations"][0]["price_as_of"] = "2026-04-01"
    elif problem == "mutated_rec":
        row["recommendations"][0]["status"] = "RECORDED"
    else:
        del row["recommendations"]
    out = comparison_outcome(EVENT, normalize_cloud_plan(row, "AMD", SEEN), prices, MATURE)
    assert out["comparison_status"] == "unavailable" and out["stock_return_pct"] < 0


def test_limited_history_controls_and_optional_peer(prices):
    history = dict(id="p1", generated_at=GENERATED, market_as_of="2026-04-02", status="CURRENT",
                   recommendations=[dict(ticker="AMD", status="OPEN", action="BUY")], cash_at_generation=1000)
    plan = normalize_cloud_plan(history, "AMD", SEEN)
    assert plan["cash"] == 1000 and plan["quantity"] is None and not plan["holdings_known"]
    assert comparison_outcome(EVENT, plan, prices, MATURE)["improvement_pp"] is None
    event = dict(EVENT, classification="control", peer=None)
    out = comparison_outcome(event, plan, prices, MATURE)
    assert out["status"] == "scored" and out["reason"] == "no_eligible_advisory"
    assert out["peer_return_pct"] is None and out["advisory_return_pct"] is None
    assert comparison_from_market(event, plan, out, MATURE) == out


def test_plan_freshness_on_early_close_and_after_utc_rollover():
    row = dict(cloud(), market_as_of="2026-11-25", generated_at="2026-11-25T21:10:00Z")
    just_before = datetime.fromisoformat("2026-11-27T17:59:59.999999Z")
    assert normalize_cloud_plan(row, "AMD", just_before)
    assert normalize_cloud_plan(row, "AMD", datetime.fromisoformat("2026-11-27T18:00:00Z")) is None
    fresh = dict(row, market_as_of="2026-11-27", generated_at="2026-11-27T18:02:00Z")
    assert normalize_cloud_plan(fresh, "AMD", datetime.fromisoformat("2026-11-28T03:00:00Z"))


def test_add_preserves_other_funded_buys_and_fees(prices):
    row = cloud()
    row["recommendations"][0]["ticker"] = "OTHER"
    snap = row["portfolio_snapshot"]
    snap["candidate_diagnostics"] = {"AMD": dict(status="NOT_SELECTED", candidate_rank_score=30,
                                                price_as_of="2026-04-02", price=10.)}
    def score():
        return comparison_outcome(SPEND, normalize_cloud_plan(row, "AMD", SEEN), prices, MATURE)
    # Other buy already consumes 200 plus 0.10 in entry costs; AMD needs 10.005.
    snap["cash"] = 210.10
    assert score()["reason"] == "insufficient_unreserved_cash"
    snap["cash"] = 210.11
    assert score()["reason"] == "spend_add"
    snap["starting_capital"] = 209
    assert score()["reason"] == "unverified_spare_capacity"


def test_held_long_marginal_add_at_position_limit(prices):
    row = cloud()
    rec, snap = row["recommendations"][0], row["portfolio_snapshot"]
    rec["recommended_action"] = "WAIT"
    rec["factor_details"] = {}
    snap.update(starting_capital=100_000, positions=[dict(ticker="AMD", side="LONG", quantity=1999)],
                candidate_diagnostics={"AMD": dict(status="NOT_SELECTED", candidate_rank_score=50,
                                                   price_as_of="2026-04-02", price=10.)})
    def score():
        return comparison_outcome(SPEND, normalize_cloud_plan(row, "AMD", SEEN), prices, MATURE)
    assert score()["reason"] == "spend_add"
    snap["positions"][0]["quantity"] = 2000
    assert score()["improvement_pp"] is None
    snap["positions"][0]["quantity"] = 1999
    rec["recommended_action"] = "BUY"
    rec["factor_details"] = {"Proposed Allocation": 200, "Proposed Quantity": 20}
    assert score()["reason"] == "unverified_purchase_size"


def test_dated_local_holding_and_purchase_for_same_ticker(tmp_path, monkeypatch, prices):
    db = tmp_path / "plans"
    store_plan(db, monkeypatch)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE trading_plans SET account_snapshot=?", (json.dumps({"Cash": 1000, "Open Position IDs": [7]}),))
        conn.execute("""INSERT INTO plan_recommendations
            (plan_id, ticker, section, action, position_id, direction, quantity, allocation, price, price_as_of)
            VALUES (1,'AMD','HOLDING','KEEP',7,'LONG',5,45,10,'2026-04-02')""")
    plan = local_plan_at(db, SEEN, "AMD")
    assert (plan["action"], plan["quantity"], plan["held_long_quantity"]) == ("BUY", 20, 5)
    assert comparison_outcome(EVENT, plan, prices, MATURE)["reason"] == "warranty_veto"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE plan_recommendations SET action='REVIEW EXIT' WHERE section='HOLDING'")
    assert local_plan_at(db, SEEN, "AMD")["action"] == "UNKNOWN"


def test_wal_snapshot_causes_no_new_sidecar(tmp_path, monkeypatch):
    db = tmp_path / "plans"
    store_plan(db, monkeypatch)
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    finally:
        conn.close()
    files = list(tmp_path.iterdir())
    assert local_plan_at(db, SEEN, "AMD") is None
    assert list(tmp_path.iterdir()) == files


def test_visible_daily_plan_cannot_authorize_below_floor_or_incomplete_cash(prices):
    row = cloud()
    rec = row["recommendations"][0]
    rec.update(last_price=4., factor_details={"Proposed Allocation": 200, "Proposed Quantity": 50})
    row["portfolio_snapshot"]["minimum_stock_price"] = 0.
    plan = normalize_cloud_plan(row, "AMD", SEEN)
    assert plan["action"] == "BUY" and plan["eligible"] is False
    assert comparison_outcome(EVENT, plan, prices, MATURE)["improvement_pp"] is None
    del row["portfolio_snapshot"]["cash"]
    rec.update(last_price=10., factor_details={"Proposed Allocation": 200, "Proposed Quantity": 20})
    assert comparison_outcome(EVENT, normalize_cloud_plan(row, "AMD", SEEN), prices, MATURE)["improvement_pp"] is None


def test_embedded_cloud_exit_review_makes_conflicting_buy_unknown(prices):
    row = cloud()
    row["portfolio_snapshot"]["positions"] = [dict(ticker="AMD", side="LONG", quantity=3)]
    row["recommendations"][0]["factor_details"]["Holding Review"] = {"Action": "REVIEW EXIT"}
    plan = normalize_cloud_plan(row, "AMD", SEEN)
    assert plan["action"] == "UNKNOWN"
    assert comparison_outcome(EVENT, plan, prices, MATURE)["improvement_pp"] is None


@pytest.mark.parametrize(("funded", "reason", "base", "advisory", "changed"), [
    (True, "warranty_veto", "long", "cash", True),
    (False, "unverified_cash_or_purchase_eligibility", None, None, None),
])
def test_freeze_display_and_settle_without_remodelling(prices, monkeypatch, funded, reason, base, advisory, changed):
    plan = normalize_cloud_plan(cloud(), "AMD", SEEN)
    if not funded:
        plan["cash"] = None
    frozen = json.loads(json.dumps(decision_at_observation(EVENT, plan), allow_nan=False))
    display = dict(version=1, eligible=funded, reason=reason, changed=changed,
                   baseline_exposure=base, advisory_exposure=advisory)
    market = comparison_outcome(EVENT, None, prices, MATURE)
    monkeypatch.setattr("monitoring.shadow_comparison._decision_reason",
                        lambda *args: pytest.fail("Re-evaluated a frozen decision"))
    plan.update(_shadow_decision=frozen, cash=0 if funded else 1000)
    pending = comparison_outcome(EVENT, plan, {}, SEEN)
    mature = comparison_outcome(EVENT, plan, prices, MATURE)
    assert pending["decision"] == mature["decision"] == display
    assert pending["status"] == "pending" and pending["improvement_pp"] is None
    assert comparison_from_market(EVENT, plan, market, MATURE) == mature
    assert mature["improvement_pp"] == (-market["stock_return_pct"] if funded else None)


def test_public_fields_cannot_supply_private_decision(prices):
    plan = normalize_cloud_plan(cloud(), "AMD", SEEN)
    fake = decision_at_observation(EVENT, plan)
    injected = dict(_shadow_decision=fake, decision=fake, plan={"_shadow_decision": fake})
    event = dict(EVENT, **injected)
    market = dict(comparison_outcome(EVENT, plan, prices, MATURE), **injected)
    row = dict(cloud(), **injected)
    assert "_shadow_decision" not in normalize_cloud_plan(row, "AMD", SEEN)
    for outcome in (comparison_from_market(event, None, market, MATURE),
                    comparison_outcome(event, None, prices, MATURE)):
        assert outcome["status"] == "scored" and outcome["comparison_status"] == "unavailable"
        assert outcome["decision"]["eligible"] is False and outcome["improvement_pp"] is None


def test_freeze_absent_plan_and_preserve_utc_identity():
    record = decision_at_observation(EVENT, None)
    event = dict(EVENT, first_seen_at="2026-04-06T13:29:59Z")
    pending = comparison_outcome(event, {"_shadow_decision": record}, {}, SEEN)
    assert record["plan_id"] is None and pending["decision"]["reason"] == "no_current_plan_at_observation"
    assert pending["decision"]["changed"] is None and pending["status"] == "pending"


@pytest.mark.parametrize("damage", ["wrong_event", "wrong_plan", "unknown_version", "bad_exposure", "absent_record"])
def test_invalid_private_decision_fails_closed_without_replacement(damage, prices):
    plan = normalize_cloud_plan(cloud(), "AMD", SEEN)
    frozen = decision_at_observation(dict(EVENT, accession="a") if damage == "wrong_event" else EVENT, plan)
    if damage == "wrong_plan":
        frozen["plan_id"] = "different-plan"
    elif damage == "unknown_version":
        frozen["version"] = 2
    elif damage == "bad_exposure":
        frozen["baseline_exposure"] = "cash"
    plan["_shadow_decision"] = None if damage == "absent_record" else frozen
    out = comparison_outcome(EVENT, plan, prices, MATURE)
    assert out["reason"] == "invalid_frozen_decision" and out["decision"]["changed"] is None
    assert out["stock_return_pct"] is not None and out["advisory_minus_plan_pp"] is None
