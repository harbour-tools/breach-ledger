"""SQLite storage, deterministic upserts, withdrawn-filing reconciliation, and schema checks."""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Iterable, List, Optional

from models import BreachFiling

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS filings (
    filing_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_label TEXT NOT NULL,
    source_record_id TEXT NOT NULL,
    org_name TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    reported_date TEXT NOT NULL,
    breach_start_date TEXT NOT NULL DEFAULT '',
    breach_end_date TEXT NOT NULL DEFAULT '',
    discovered_date TEXT NOT NULL DEFAULT '',
    affected_jurisdiction INTEGER,
    affected_total INTEGER,
    breach_cause TEXT NOT NULL DEFAULT '',
    pii_types TEXT NOT NULL DEFAULT '',
    industry TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    notice_url TEXT NOT NULL DEFAULT '',
    raw_breach_dates TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    withdrawn_utc TEXT NOT NULL DEFAULT '',
    first_seen_utc TEXT NOT NULL,
    last_seen_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_filings_reported ON filings(active, reported_date DESC);
CREATE INDEX IF NOT EXISTS idx_filings_entity ON filings(active, entity_key);
CREATE INDEX IF NOT EXISTS idx_filings_source ON filings(source, active, reported_date DESC);
CREATE INDEX IF NOT EXISTS idx_filings_first_seen ON filings(active, first_seen_utc DESC);

CREATE TABLE IF NOT EXISTS ingest_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_utc TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    fetched_count INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    withdrawn_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS alert_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sent_utc TEXT NOT NULL,
    watchlist_id TEXT NOT NULL,
    filing_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    UNIQUE(watchlist_id, filing_id, channel)
);
"""


def connect_db(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    # Migrate older DBs safely if columns were missing
    cols = {r[1] for r in conn.execute("PRAGMA table_info(filings)").fetchall()}
    if "active" not in cols:
        conn.execute("ALTER TABLE filings ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
    if "withdrawn_utc" not in cols:
        conn.execute("ALTER TABLE filings ADD COLUMN withdrawn_utc TEXT NOT NULL DEFAULT ''")
    ir_cols = {r[1] for r in conn.execute("PRAGMA table_info(ingest_runs)").fetchall()}
    if "withdrawn_count" not in ir_cols:
        conn.execute("ALTER TABLE ingest_runs ADD COLUMN withdrawn_count INTEGER NOT NULL DEFAULT 0")
    return conn


def upsert_filings(
    conn: sqlite3.Connection,
    filings: Iterable[BreachFiling],
    reconcile_source: str = "",
) -> tuple[int, int, int]:
    """Upsert filings and optionally mark missing rows from reconcile_source as withdrawn.

    Safety guard: reconciliation only marks rows withdrawn if the fresh pull returned
    at least 50% of the previously active count (prevents mass-withdrawal on partial outage).
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = list(filings)
    fetched = len(items)
    inserted = 0
    withdrawn = 0
    seen_ids = set()

    with conn:
        for f in items:
            fid = f.filing_id
            seen_ids.add(fid)
            cur = conn.execute("SELECT 1 FROM filings WHERE filing_id = ?", (fid,))
            if cur.fetchone() is None:
                inserted += 1
            conn.execute(
                """
                INSERT INTO filings (
                    filing_id, source, source_label, source_record_id, org_name, entity_key,
                    reported_date, breach_start_date, breach_end_date, discovered_date,
                    affected_jurisdiction, affected_total, breach_cause, pii_types,
                    industry, city, state, source_url, notice_url, raw_breach_dates,
                    active, withdrawn_utc, first_seen_utc, last_seen_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, '', ?, ?)
                ON CONFLICT(filing_id) DO UPDATE SET
                    org_name = excluded.org_name,
                    entity_key = excluded.entity_key,
                    breach_start_date = excluded.breach_start_date,
                    breach_end_date = excluded.breach_end_date,
                    discovered_date = excluded.discovered_date,
                    affected_jurisdiction = excluded.affected_jurisdiction,
                    affected_total = excluded.affected_total,
                    breach_cause = excluded.breach_cause,
                    pii_types = excluded.pii_types,
                    industry = excluded.industry,
                    city = excluded.city,
                    state = excluded.state,
                    source_url = excluded.source_url,
                    notice_url = excluded.notice_url,
                    raw_breach_dates = excluded.raw_breach_dates,
                    active = 1,
                    withdrawn_utc = '',
                    last_seen_utc = excluded.last_seen_utc
                """,
                (
                    fid,
                    f.source,
                    f.source_label,
                    f.source_record_id,
                    f.org_name,
                    f.entity_key,
                    f.reported_date,
                    f.breach_start_date,
                    f.breach_end_date,
                    f.discovered_date,
                    f.affected_jurisdiction,
                    f.affected_total,
                    f.breach_cause,
                    f.pii_types,
                    f.industry,
                    f.city,
                    f.state,
                    f.source_url,
                    f.notice_url,
                    f.raw_breach_dates,
                    now,
                    now,
                ),
            )

        if reconcile_source and fetched > 0:
            prev_active = conn.execute(
                "SELECT filing_id FROM filings WHERE source = ? AND active = 1",
                (reconcile_source,),
            ).fetchall()
            prev_ids = {r[0] for r in prev_active}
            if prev_ids and fetched >= max(1, int(len(prev_ids) * 0.5)):
                missing = prev_ids - seen_ids
                for mid in missing:
                    conn.execute(
                        "UPDATE filings SET active = 0, withdrawn_utc = ? WHERE filing_id = ?",
                        (now, mid),
                    )
                    withdrawn += 1

    return fetched, inserted, withdrawn


def log_ingest_run(
    conn: sqlite3.Connection,
    source: str,
    status: str,
    fetched_count: int = 0,
    inserted_count: int = 0,
    withdrawn_count: int = 0,
    error_message: str = "",
) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn:
        conn.execute(
            """
            INSERT INTO ingest_runs (run_utc, source, status, fetched_count, inserted_count, withdrawn_count, error_message)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (now, source, status, fetched_count, inserted_count, withdrawn_count, error_message[:500]),
        )


def query_active_filings(conn: sqlite3.Connection, limit: Optional[int] = None) -> List[dict]:
    sql = "SELECT * FROM filings WHERE active = 1 ORDER BY reported_date DESC, filing_id ASC"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return [dict(r) for r in conn.execute(sql).fetchall()]


def compute_stats(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*) FROM filings WHERE active = 1").fetchone()[0]
    entities = conn.execute("SELECT COUNT(DISTINCT entity_key) FROM filings WHERE active = 1").fetchone()[0]
    multi_source = conn.execute(
        "SELECT COUNT(*) FROM (SELECT entity_key FROM filings WHERE active = 1 GROUP BY entity_key HAVING COUNT(DISTINCT source) >= 2)"
    ).fetchone()[0]
    by_source = [
        dict(r)
        for r in conn.execute(
            """
            SELECT source, source_label, COUNT(*) AS count,
                   MIN(reported_date) AS min_date, MAX(reported_date) AS max_date
            FROM filings
            WHERE active = 1
            GROUP BY source, source_label
            ORDER BY count DESC
            """
        ).fetchall()
    ]
    last_runs = [
        dict(r)
        for r in conn.execute(
            """
            SELECT source, status, fetched_count, inserted_count, withdrawn_count, run_utc, error_message
            FROM ingest_runs
            WHERE id IN (SELECT MAX(id) FROM ingest_runs GROUP BY source)
            ORDER BY source
            """
        ).fetchall()
    ]
    return {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_filings": total,
        "unique_entities": entities,
        "multi_source_entities": multi_source,
        "sources": by_source,
        "last_ingest": last_runs,
    }


def validate_schema(conn: sqlite3.Connection, sample_size: int = 200) -> dict:
    """Validate structural format & link safety across the latest active filings."""
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM filings WHERE active = 1 ORDER BY reported_date DESC, filing_id ASC LIMIT ?",
            (sample_size,),
        ).fetchall()
    ]
    iso_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    html_re = re.compile(r"<[a-zA-Z/][^>]*>|&#?\w+;")
    issues = []
    valid = 0
    for r in rows:
        row_errs = []
        if not r["org_name"] or len(r["org_name"]) < 2:
            row_errs.append("empty_org")
        if html_re.search(r["org_name"]):
            row_errs.append("unescaped_html_in_org")
        if not iso_re.match(r["reported_date"]):
            row_errs.append("bad_reported_date")
        if r["breach_start_date"] and not iso_re.match(r["breach_start_date"]):
            row_errs.append("bad_start_date")
        if not r["source_url"].startswith("https://"):
            row_errs.append("missing_https_source_url")
        if r["entity_key"] in ("", "unknown"):
            row_errs.append("bad_entity_key")
        if row_errs:
            issues.append({"filing_id": r["filing_id"], "source": r["source"], "org": r["org_name"], "errors": row_errs})
        else:
            valid += 1
    pct = round((valid / len(rows) * 100.0), 2) if rows else 0.0
    multi_groups = [
        dict(r)
        for r in conn.execute(
            """
            SELECT entity_key, COUNT(DISTINCT source) AS src_cnt,
                   GROUP_CONCAT(DISTINCT org_name) AS org_names,
                   GROUP_CONCAT(DISTINCT source) AS sources
            FROM filings
            WHERE active = 1
            GROUP BY entity_key
            HAVING COUNT(DISTINCT source) >= 2
            ORDER BY src_cnt DESC, entity_key ASC
            LIMIT 25
            """
        ).fetchall()
    ]
    return {
        "sampled": len(rows),
        "valid_schema": valid,
        "schema_pass_pct": pct,
        "passed_98pct_gate": pct >= 98.0 and len(rows) >= min(sample_size, 1),
        "issues": issues[:20],
        "sample_multi_source_groups": multi_groups,
    }
