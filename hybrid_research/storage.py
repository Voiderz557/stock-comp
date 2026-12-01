"""Local SQLite and hosted Supabase research accounting. All periods use UTC."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
import os
from pathlib import Path
import sqlite3
from time import monotonic, sleep, time
from uuid import uuid4

import httpx


class BudgetUnavailable(RuntimeError):
    """The store could not grant a reservation for this request."""


class LedgerUnavailable(OSError):
    """The hosted ledger did not confirm the operation."""


_NANOS_PER_USD = 1_000_000_000
_MAX_INTEGER = 2**63 - 1
_TIMEOUT_SECONDS = 30.0


def _nanodollars(usd: float, *, limit: bool = False) -> int:
    """Round charges up and limits down to the nearest billionth of a dollar."""
    if isinstance(usd, bool) or not isinstance(usd, (int, float, Decimal)):
        raise ValueError("USD amounts must be finite nonnegative numbers")
    value = Decimal(str(usd))
    if not value.is_finite() or value < 0 or value > _MAX_INTEGER:
        raise ValueError("USD amount is out of range")
    rounding = ROUND_FLOOR if limit else ROUND_CEILING
    units = (value * _NANOS_PER_USD).to_integral_value(rounding=rounding)
    if units > _MAX_INTEGER:
        raise ValueError("USD amount is out of range")
    return int(units)


def _check_count(value: int, name: str) -> None:
    if type(value) is not int or not 0 <= value <= _MAX_INTEGER:
        raise ValueError(f"{name} must be a nonnegative integer")


def _check_key(key: str) -> None:
    if not isinstance(key, str) or not key:
        raise ValueError("A nonempty research key is required")


def _enable_wal(db: sqlite3.Connection) -> None:
    # Simultaneous first opens can return SQLITE_BUSY on the journal mode
    # lock upgrade without invoking SQLite's configured busy handler.
    deadline = monotonic() + _TIMEOUT_SECONDS
    while True:
        try:
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            break
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            sleep(0.025)
    if mode != "wal":
        raise sqlite3.OperationalError("Research database requires WAL mode")


def _usage(db: sqlite3.Connection, now: float) -> sqlite3.Row:
    day = datetime.fromtimestamp(now, timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    # The minute can straddle either calendar boundary. Released attempts still
    # count toward RPM. A finished request with unknown cost keeps its projection.
    return db.execute(
        """SELECT
               COALESCE(SUM(CASE WHEN started_at >= ? THEN
                   COALESCE(cost_nanos, reserved_nanos) END), 0) AS daily_nanos,
               COALESCE(SUM(COALESCE(cost_nanos, reserved_nanos)), 0) AS monthly_nanos,
               COALESCE(SUM(input_tokens), 0) AS input_tokens,
               COALESCE(SUM(output_tokens), 0) AS output_tokens,
               (SELECT COUNT(*) FROM hybrid_research_requests WHERE started_at > ?)
                   AS requests_last_minute
           FROM hybrid_research_requests WHERE started_at >= ? AND state != 'released'""",
        (day.timestamp(), now - 60, day.replace(day=1).timestamp()),
    ).fetchone()


class ResearchStore:
    """Open a file-backed research store, optionally alongside other SQLite tables."""

    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            _enable_wal(db)
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """CREATE TABLE IF NOT EXISTS hybrid_research_cache (
                       key TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL
                   )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS hybrid_research_requests (
                       id TEXT PRIMARY KEY NOT NULL,
                       key TEXT NOT NULL,
                       started_at REAL NOT NULL,
                       state TEXT NOT NULL CHECK (state IN ('reserved', 'finished', 'released')),
                       reserved_nanos INTEGER NOT NULL,
                       cost_nanos INTEGER,
                       input_tokens INTEGER,
                       output_tokens INTEGER
                   )"""
            )
            db.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS hybrid_research_in_flight
                   ON hybrid_research_requests(key) WHERE state = 'reserved'"""
            )
            db.execute(
                """CREATE INDEX IF NOT EXISTS hybrid_research_started_at
                   ON hybrid_research_requests(started_at)"""
            )

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.path, timeout=_TIMEOUT_SECONDS)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def get(self, key: str) -> dict | None:
        _check_key(key)
        with self._connection() as db:
            row = db.execute(
                "SELECT payload FROM hybrid_research_cache WHERE key = ?", (key,)
            ).fetchone()
        return json.loads(row["payload"]) if row is not None else None

    def put(self, key: str, value: dict) -> None:
        """Cache a JSON research result under its request key."""
        _check_key(key)
        if not isinstance(value, dict):
            raise ValueError("The research cache accepts JSON objects")
        payload = json.dumps(value, allow_nan=False)
        with self._connection() as db:
            db.execute(
                """INSERT INTO hybrid_research_cache (key, payload) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET payload = excluded.payload""",
                (key, payload),
            )

    def reserve(
        self, key: str, usd: float, daily_limit: float, monthly_limit: float, rpm: int
    ) -> str:
        """Hold projected USD and one request slot before dispatch."""
        _check_key(key)
        projected = _nanodollars(usd)
        daily = _nanodollars(daily_limit, limit=True)
        monthly = _nanodollars(monthly_limit, limit=True)
        _check_count(rpm, "rpm")
        with self._connection() as db:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY:
                    raise BudgetUnavailable("Research budget database is busy") from error
                raise
            now = time()
            if db.execute(
                "SELECT 1 FROM hybrid_research_requests WHERE key = ? AND state = 'reserved'",
                (key,),
            ).fetchone():
                raise BudgetUnavailable("Research key already in flight")
            usage = _usage(db, now)
            if usage["daily_nanos"] + projected > daily:
                raise BudgetUnavailable("Daily research budget exhausted")
            if usage["monthly_nanos"] + projected > monthly:
                raise BudgetUnavailable("Monthly research budget exhausted")
            if usage["requests_last_minute"] >= rpm:
                raise BudgetUnavailable("Research requests per minute exhausted")
            reservation = uuid4().hex
            db.execute(
                """INSERT INTO hybrid_research_requests (id, key, started_at, state, reserved_nanos)
                   VALUES (?, ?, ?, 'reserved', ?)""",
                (reservation, key, now, projected),
            )
        return reservation

    def finish(
        self, reservation: str, cost: float | None,
        input_tokens: int | None, output_tokens: int | None,
    ) -> None:
        """Settle once. A missing cost charges the projection. Identical retries are safe."""
        actual = None if cost is None else _nanodollars(cost)
        if input_tokens is not None:
            _check_count(input_tokens, "input_tokens")
        if output_tokens is not None:
            _check_count(output_tokens, "output_tokens")
        with self._connection() as db:
            updated = db.execute(
                """UPDATE hybrid_research_requests SET
                       state = 'finished', cost_nanos = :cost,
                       input_tokens = :inputs, output_tokens = :outputs
                   WHERE id = :id AND (state = 'reserved' OR
                       (state = 'finished' AND cost_nanos IS :cost AND
                        input_tokens IS :inputs AND output_tokens IS :outputs))""",
                {"id": reservation, "cost": actual, "inputs": input_tokens, "outputs": output_tokens},
            )
            if not updated.rowcount:
                raise ValueError("Unknown reservation or conflicting settlement")

    def release(self, reservation: str) -> None:
        """Call only to confirm the provider did not accept the request."""
        with self._connection() as db:
            updated = db.execute(
                """UPDATE hybrid_research_requests SET state = 'released'
                   WHERE id = ? AND state IN ('reserved', 'released')""",
                (reservation,),
            )
            if not updated.rowcount:
                raise ValueError("Unknown or already finished reservation")

    def usage_summary(self) -> dict:
        """USD used or held by start date, monthly known tokens, rolling RPM and all open holds."""
        with self._connection() as db:
            db.execute("BEGIN")
            row = _usage(db, time())
            in_flight = db.execute(
                "SELECT COUNT(*) FROM hybrid_research_requests WHERE state = 'reserved'"
            ).fetchone()[0]
        return {
            "daily_usd": row["daily_nanos"] / _NANOS_PER_USD,
            "monthly_usd": row["monthly_nanos"] / _NANOS_PER_USD,
            "requests_last_minute": row["requests_last_minute"],
            "in_flight": in_flight,
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
        }

    def begin_attempt(self, key, cfg, input_bound, output_bound):
        cached = self.get(key)
        if cached is not None:
            return cached
        projection = (input_bound * cfg.input_rate + output_bound * cfg.output_rate) / 1e6
        return self.reserve(key, projection, cfg.daily, cfg.monthly, cfg.rpm)

    def settle_attempt(self, reservation, key, cfg, inputs, outputs, rejected, cached):
        if rejected:
            self.release(reservation)
            return
        cost = None if inputs is None else (inputs * cfg.input_rate + outputs * cfg.output_rate) / 1e6
        try:
            if cached is not None:
                self.put(key, cached)
        finally:
            self.finish(reservation, cost, inputs, outputs)


class SupabaseResearchStore:
    """Service-only PostgREST client. Each retry of an RPC uses the identical body."""

    def __init__(self, *, transport=None):
        url = httpx.URL(os.getenv("STOCK_COMP_SUPABASE_URL", "").strip())
        secret = os.getenv("STOCK_COMP_SUPABASE_SECRET_KEY", "").strip()
        legacy = os.getenv("STOCK_COMP_SUPABASE_SERVICE_ROLE_KEY", "").strip()
        if (url.scheme != "https" or not url.host or url.path != "/" or url.userinfo or url.query or url.fragment
                or not (secret or legacy) or (secret and not secret.startswith("sb_secret_"))
                or any(c.isspace() for c in secret or legacy)):
            raise LedgerUnavailable("persistent_spend_ledger_required")
        self._base = str(url).rstrip("/") + "/rest/v1/rpc/hybrid_research_"
        self._headers = {"apikey": secret or legacy}
        if not secret:
            self._headers["Authorization"] = f"Bearer {legacy}"
        self._transport = transport

    def _rpc(self, name, body):
        with httpx.Client(timeout=4, follow_redirects=False, trust_env=False, transport=self._transport) as client:
            for _ in range(2):
                try:
                    response = client.post(self._base + name, headers=self._headers, json=body)
                    if response.status_code == 200:
                        return response.json()
                    if response.status_code not in (408, 429, 500, 502, 503, 504):
                        break
                except (httpx.HTTPError, ValueError):
                    pass
        raise LedgerUnavailable("spend_ledger_unavailable")

    def begin_attempt(self, key, cfg, input_bound, output_bound):
        reservation = str(uuid4())
        rates = [Decimal(str(rate)) * 1000 for rate in (cfg.input_rate, cfg.output_rate)]
        if any(rate != rate.to_integral_value() or rate <= 0 for rate in rates):
            raise BudgetUnavailable("unapproved_model_price")
        result = self._rpc("reserve", {
            "p_id": reservation, "p_key": key, "p_model": cfg.model,
            "p_input_bound": input_bound, "p_output_bound": output_bound,
            "p_input_nanos": int(rates[0]), "p_output_nanos": int(rates[1]),
            "p_daily_nanos": _nanodollars(cfg.daily, limit=True),
            "p_monthly_nanos": _nanodollars(cfg.monthly, limit=True), "p_rpm": cfg.rpm,
        })
        if isinstance(result, dict):
            if result == {"reservation": reservation}:
                return reservation
            if set(result) == {"cached"} and isinstance(result["cached"], dict):
                return result["cached"]
            if result.get("blocked") in ("daily_budget_exhausted", "monthly_budget_exhausted", "rate_limit_exhausted",
                                          "request_in_flight", "unapproved_model_price"):
                raise BudgetUnavailable(result["blocked"])
        raise LedgerUnavailable("spend_ledger_unavailable")

    def settle_attempt(self, reservation, key, cfg, inputs, outputs, rejected, cached):
        state = "rejected" if rejected else "ambiguous" if inputs is None else "metered"
        confirmed = self._rpc("settle", {
            "p_id": reservation, "p_state": state, "p_input_tokens": inputs,
            "p_output_tokens": outputs, "p_cached": cached,
        })
        if confirmed is not True:
            raise LedgerUnavailable("spend_ledger_unavailable")

    def usage_summary(self) -> dict:
        result = self._rpc("usage", {})
        if not isinstance(result, dict) or not {"daily_usd", "monthly_usd", "requests_last_minute",
                                               "in_flight", "input_tokens", "output_tokens"} <= result.keys():
            raise LedgerUnavailable("spend_ledger_unavailable")
        return result
