"""Append-only first sightings and private plan comparisons in a dedicated research database."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit


FAMILIES = ("customer_spending", "warranty")
IDENTITY = ("family", "issuer", "accession", "ticker")
PUBLIC = (*IDENTITY, "peer", "published_at", "source", "classification", "tier", "reason", "evidence")
PUBLIC_LIMIT = 250
UTC = timezone.utc
CONFIRMATORY_START = datetime(2027, 4, 1, 4, tzinfo=UTC)  # Midnight in New York.


def research_phase(event):
    return "prospective" if min(instant(event[k]) for k in ("published_at", "first_seen_at")) >= CONFIRMATORY_START else "run_in"


def instant(value):
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.utcoffset() is None:
        raise ValueError("A timestamp with an explicit UTC offset is required")
    return dt.astimezone(UTC)


def stamp(value):
    return instant(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def atomic_text(path, data):
    path = Path(path)
    with NamedTemporaryFile("w", encoding="utf-8", newline="\n", prefix=path.name+".", dir=path.parent, delete=False) as f:
        temporary = Path(f.name)
        try:
            f.write(data)
        except BaseException:
            f.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def open_ledger(root, now):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "shadow.sqlite3", timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS scans(
                family TEXT PRIMARY KEY, cursor TEXT NOT NULL, last_attempt TEXT, last_success TEXT, error TEXT);
            CREATE TABLE IF NOT EXISTS source_gaps(
                family TEXT, cik INTEGER, accession TEXT, filing_date TEXT, reason TEXT, first_seen TEXT,
                last_seen TEXT, resolved_at TEXT, PRIMARY KEY(family,cik,accession));
            CREATE TABLE IF NOT EXISTS observations(
                id INTEGER PRIMARY KEY, family TEXT NOT NULL, issuer TEXT NOT NULL, accession TEXT NOT NULL,
                ticker TEXT NOT NULL, first_seen TEXT NOT NULL, original TEXT NOT NULL, plan TEXT,
                UNIQUE(family,issuer,accession,ticker));
            CREATE TABLE IF NOT EXISTS outcomes(
                id INTEGER PRIMARY KEY REFERENCES observations(id), checked_at TEXT NOT NULL,
                comparison TEXT NOT NULL, public_result TEXT NOT NULL, complete INTEGER NOT NULL);
        """)
        with conn:
            conn.execute("INSERT OR IGNORE INTO settings VALUES('started_at',?)", (stamp(now),))
            start = conn.execute("SELECT value FROM settings WHERE key='started_at'").fetchone()[0]
            conn.executemany("INSERT OR IGNORE INTO scans(family,cursor) VALUES(?,?)", [(k,start) for k in FAMILIES])
        yield conn
    finally:
        conn.close()


def public_record(row, family, since, until):
    data = {k: row[k] for k in PUBLIC}
    if data["family"] != family or family not in FAMILIES:
        raise ValueError("Family mismatch")
    allowed = {"control","unavailable","watch", "positive" if family == "customer_spending" else "risk"}
    if data["classification"] not in allowed or data["tier"] not in {"exact", "proxy"}:
        raise ValueError("Unrecognized signal or evidence tier")
    if not all(isinstance(data[k], str) and re.fullmatch(r"[A-Za-z0-9.-]{1,80}", data[k]) for k in ("ticker","issuer","accession")):
        raise ValueError("Missing filing or ticker identity")
    url = urlsplit(data["source"])
    if (url.scheme != "https" or url.netloc != "www.sec.gov" or not url.path.startswith("/Archives/edgar/")):
        raise ValueError("Missing public evidence URL")
    published = instant(data["published_at"])
    if not since <= published <= until:
        raise ValueError("Filing outside the requested window")
    if not isinstance(data["reason"],str) or not data["reason"].strip() or not isinstance(data["evidence"],dict):
        raise ValueError("Missing evidence")
    data["published_at"] = stamp(published)
    return data


def capture(conn, family, until, collector, plan_at, clock):
    """Advance each family's cursor only after its entire interval was examined."""
    started = instant(conn.execute("SELECT value FROM settings WHERE key='started_at'").fetchone()[0])
    cursor = instant(conn.execute("SELECT cursor FROM scans WHERE family=?", (family,)).fetchone()[0])
    since = max(started, cursor-timedelta(days=7))
    through = min(until, cursor+timedelta(days=14))
    if through < since:
        raise ValueError("Clock precedes research activation")
    with conn:
        conn.execute("UPDATE scans SET last_attempt=?,error=? WHERE family=?", (stamp(until),"in_progress",family))
    count = 0
    try:
        for raw in collector(since, through):
            data = public_record(raw, family, since, through)
            key = tuple(data[k] for k in IDENTITY)
            if conn.execute("SELECT 1 FROM observations WHERE family=? AND issuer=? AND accession=? AND ticker=?", key).fetchone():
                continue
            seen = instant(clock())
            if seen < instant(data["published_at"]):
                raise ValueError("Observation precedes publication")
            # The plan is frozen exactly once. It cannot be replaced by a plan generated tomorrow.
            try:
                plan = plan_at(seen, data["ticker"])
            except (OSError, sqlite3.Error, ValueError, KeyError):
                plan = {"action":"UNKNOWN","reason":"Saved plan could not be read at first sighting."}
            if plan is not None:
                from monitoring.shadow_comparison import decision_at_observation
                snapshot = data | {"first_seen_at": stamp(seen)}
                plan = plan | {"_shadow_decision": decision_at_observation(snapshot, plan)}
            with conn:
                inserted = conn.execute("""INSERT OR IGNORE INTO observations(
                    family,issuer,accession,ticker,first_seen,original,plan) VALUES(?,?,?,?,?,?,?)""",
                                        (*key, stamp(seen), encode(data), encode(plan))).rowcount
            count += inserted
        with conn:
            conn.execute("UPDATE scans SET cursor=max(cursor,?),last_success=?,error=NULL WHERE family=?",
                         (stamp(through), stamp(clock()), family))
    except Exception as exc:
        with conn:
            conn.execute("UPDATE scans SET error=? WHERE family=?", (type(exc).__name__, family))
        raise
    return count


def observations(conn, pending_only=False, limit=None):
    sql = """SELECT o.id,o.first_seen,o.original,o.plan,v.comparison,v.public_result,v.complete,v.checked_at
             FROM observations o LEFT JOIN outcomes v ON v.id=o.id"""
    if pending_only:
        sql += " WHERE COALESCE(v.complete,0)=0"
    sql += " ORDER BY o.first_seen DESC,o.id DESC"
    args = ()
    if limit is not None:
        sql += " LIMIT ?"
        args = (limit,)
    for row in conn.execute(sql,args):
        event = json.loads(row["original"]) | {"first_seen_at": row["first_seen"]}
        event["research_phase"] = research_phase(event)
        yield (row["id"], event, json.loads(row["plan"]),
               json.loads(row["comparison"]) if row["comparison"] else None,
               json.loads(row["public_result"]) if row["public_result"] else None)


def save_outcome(conn, key, now, comparison, public, complete):
    with conn:
        conn.execute("""INSERT INTO outcomes(id,checked_at,comparison,public_result,complete) VALUES(?,?,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at,comparison=excluded.comparison,
                        public_result=excluded.public_result,complete=excluded.complete WHERE outcomes.complete=0""",
                     (key,stamp(now),encode(comparison),encode(public),int(complete)))


def record_source_coverage(conn, family, cik, listing, now):
    seen = stamp(now)
    with conn:
        for gap in getattr(listing, "gaps", ()):
            conn.execute("""INSERT INTO source_gaps VALUES(?,?,?,?,?,?,?,NULL)
                            ON CONFLICT(family,cik,accession) DO UPDATE SET reason=excluded.reason,
                            last_seen=excluded.last_seen, resolved_at=NULL""",
                         (family, cik, str(gap["accession"]), gap.get("filing_date"),
                          gap["reason"], seen, seen))
        if conn.execute("SELECT 1 FROM source_gaps WHERE family=? AND cik=? AND resolved_at IS NULL LIMIT 1",
                        (family, cik)).fetchone():
            conn.executemany("""UPDATE source_gaps SET resolved_at=? WHERE family=? AND cik=?
                                AND accession=? AND resolved_at IS NULL""",
                             [(seen, family, cik, row["accession"]) for row in listing])


def export_feed(conn, root, now):
    start = conn.execute("SELECT value FROM settings WHERE key='started_at'").fetchone()[0]
    coverage = {}
    for row in conn.execute("SELECT * FROM scans ORDER BY family"):
        state = "error" if row["error"] else "ok" if row["last_success"] else "not_started"
        n = conn.execute("SELECT count(*) FROM source_gaps WHERE family=? AND resolved_at IS NULL", (row["family"],)).fetchone()[0]
        coverage[row["family"]] = {"last_success_at": row["last_success"], "last_attempt_at":row["last_attempt"],
                                   "scanned_through":row["cursor"], "state":"incomplete" if n and state == "ok" else state,
                                   "error":row["error"] or (f"{n} unresolved SEC filing metadata gaps" if n else None)}
    total = conn.execute("SELECT count(*) FROM observations").fetchone()[0]
    # No access to portfolios or plan snapshots at the export boundary.
    rows = conn.execute("""SELECT o.first_seen,o.original,v.public_result FROM observations o
                           LEFT JOIN outcomes v ON v.id=o.id ORDER BY o.first_seen DESC,o.id DESC LIMIT ?""",(PUBLIC_LIMIT,))
    events = [json.loads(r["original"]) | {"first_seen_at":r["first_seen"],
              "market_outcome":json.loads(r["public_result"]) if r["public_result"] else None} for r in rows]
    for event in events:
        event["research_phase"] = research_phase(event)
    successes = [v["last_success_at"] for v in coverage.values() if v["last_success_at"]]
    result = {"schema_version":1,"started_at":start,"exported_at":stamp(now),"last_scan_at":max(successes,default=None),
              "coverage":coverage, "event_count":total,"events_truncated":total>PUBLIC_LIMIT,"events":events}
    atomic_text(Path(root)/"public-feed.json",encode(result)+"\n")
    return result
