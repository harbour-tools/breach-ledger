#!/usr/bin/env python3
"""BreachLedger CLI: ingest official US breach portals, validate schema, test alerts, build static site."""
from __future__ import annotations

import argparse
import json
import os
import sys

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SRC_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from alerts import deliver_watchlist_alerts
from build_site import SITE_BASE_URL, build_site
from sources import CONNECTORS
from store import compute_stats, connect_db, log_ingest_run, upsert_filings, validate_schema

DEFAULT_DB = os.path.join(PROJECT_DIR, "data", "breach_ledger.sqlite")
DEFAULT_TEMPLATES = os.path.join(PROJECT_DIR, "templates")
DEFAULT_SITE = os.path.join(PROJECT_DIR, "site")


# HHS OCR default export covers active under-investigation cases only; resolved cases move to HHS Archive,
# so they must not be falsely marked "withdrawn" during reconciliation.
NON_RECONCILED_SOURCES = frozenset({"HHS_OCR"})


def cmd_ingest(args: argparse.Namespace) -> int:
    conn = connect_db(args.db)
    selected = set(args.sources.split(",")) if args.sources else None
    ok_sources = 0
    err_sources = 0
    total_fetched = 0
    total_inserted = 0
    total_withdrawn = 0
    for name, fn in CONNECTORS:
        if selected and name not in selected:
            continue
        try:
            filings = fn(args.min_year)
            reconcile = "" if name in NON_RECONCILED_SOURCES else name
            fetched, inserted, withdrawn = upsert_filings(conn, filings, reconcile_source=reconcile)
            log_ingest_run(conn, name, "ok", fetched, inserted, withdrawn)
            ok_sources += 1
            total_fetched += fetched
            total_inserted += inserted
            total_withdrawn += withdrawn
            print(f"[OK]   {name:11s} fetched={fetched:5d} new={inserted:5d} withdrawn={withdrawn:4d}")
        except Exception as exc:
            err_sources += 1
            log_ingest_run(conn, name, "error", 0, 0, 0, str(exc))
            print(f"[ERR]  {name:11s} {exc}", file=sys.stderr)
    stats = compute_stats(conn)
    conn.close()
    print(
        f"\nIngest complete: ok_sources={ok_sources} err_sources={err_sources} fetched={total_fetched} "
        f"new={total_inserted} withdrawn={total_withdrawn} total_active={stats['total_filings']} "
        f"unique_entities={stats['unique_entities']} multi_source={stats['multi_source_entities']}"
    )
    if args.strict and err_sources > 0:
        return 2
    return 0 if ok_sources >= 1 else 1


def cmd_audit(args: argparse.Namespace) -> int:
    conn = connect_db(args.db)
    report = validate_schema(conn, sample_size=args.sample)
    stats = compute_stats(conn)
    conn.close()
    out = {"stats": stats, "schema_validation": report}
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
    print(
        f"Schema validation: sampled={report['sampled']} valid={report['valid_schema']} "
        f"pass_rate={report['schema_pass_pct']}% gate_98pct={'PASS' if report['passed_98pct_gate'] else 'FAIL'}"
    )
    if report["issues"]:
        print(f"Issues ({len(report['issues'])}):", json.dumps(report["issues"][:5], indent=2))
    print(f"Multi-source entity examples ({len(report['sample_multi_source_groups'])}):")
    for g in report["sample_multi_source_groups"][:10]:
        print(f"  - {g['entity_key']:28s} [{g['sources']}] -> {g['org_names'][:90]}")
    return 0 if report["passed_98pct_gate"] else 2


def cmd_build(args: argparse.Namespace) -> int:
    res = build_site(
        db_path=args.db,
        templates_dir=DEFAULT_TEMPLATES,
        out_dir=args.out_dir,
        base_url=args.base_url,
        checkout_pro_url=args.checkout_pro_url,
    )
    print(
        f"Built site -> {res['out_dir']} | active_db={res['total_filings']} "
        f"public_index={res['public_index_count']} entity_pages={res['entity_pages']} "
        f"index={res['index_bytes']/1024:.1f}KB rss={res['rss_bytes']/1024:.1f}KB"
    )
    return 0


def cmd_alert(args: argparse.Namespace) -> int:
    watchlist_id = args.watchlist_id
    watchlist_name = args.watchlist_name
    channel = args.channel
    webhook_url = args.webhook_url
    vendors: list[str] = []
    if args.watchlist_file:
        with open(args.watchlist_file, encoding="utf-8") as fp:
            cfg = json.load(fp)
        watchlist_id = watchlist_id or str(cfg.get("watchlist_id") or "watchlist")
        watchlist_name = str(cfg.get("watchlist_name") or watchlist_name)
        channel = str(cfg.get("channel") or channel)
        webhook_url = webhook_url or str(cfg.get("webhook_url") or "")
        raw_vendors = cfg.get("vendors") or []
        vendors = [str(v).strip() for v in raw_vendors if str(v).strip()]
    if args.vendors:
        vendors.extend([v.strip() for v in args.vendors.split(",") if v.strip()])
    if not watchlist_id or not vendors:
        print("Error: provide --watchlist-file or both --watchlist-id and --vendors", file=sys.stderr)
        return 2
    conn = connect_db(args.db)
    try:
        res = deliver_watchlist_alerts(
            conn=conn,
            watchlist_id=watchlist_id,
            watchlist_name=watchlist_name,
            vendors=vendors,
            channel=channel,
            webhook_url=webhook_url,
            signing_secret=args.signing_secret,
            since_first_seen_utc=args.since_first_seen,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2))
        return 0
    finally:
        conn.close()


def main() -> int:
    p = argparse.ArgumentParser(description="BreachLedger statutory breach tracker CLI")
    p.add_argument("--db", default=DEFAULT_DB, help="Path to SQLite database")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ing = sub.add_parser("ingest", help="Fetch and upsert filings from official portals")
    p_ing.add_argument("--min-year", type=int, default=2024)
    p_ing.add_argument("--sources", default="", help="Comma-separated subset of sources")
    p_ing.add_argument("--strict", action="store_true", help="Exit non-zero if any source fails")

    p_aud = sub.add_parser("audit", help="Run schema & entity-grouping validation")
    p_aud.add_argument("--sample", type=int, default=200)
    p_aud.add_argument("--out", default="")

    p_bld = sub.add_parser("build", help="Generate static site, entity pages, JSON API, and RSS feed")
    p_bld.add_argument("--out-dir", default=DEFAULT_SITE)
    p_bld.add_argument("--base-url", default=SITE_BASE_URL)
    p_bld.add_argument("--checkout-pro-url", default="")

    p_alr = sub.add_parser("alert", help="Run vendor watchlist alert matcher / delivery")
    p_alr.add_argument("--watchlist-file", default="", help="Path to breachledger_watchlist.json file")
    p_alr.add_argument("--watchlist-id", default="")
    p_alr.add_argument("--watchlist-name", default="Vendor Watchlist")
    p_alr.add_argument("--vendors", default="", help="Comma-separated vendor names")
    p_alr.add_argument("--channel", choices=["slack", "discord", "webhook"], default="webhook")
    p_alr.add_argument("--webhook-url", default="")
    p_alr.add_argument("--signing-secret", default="")
    p_alr.add_argument("--since-first-seen", default="")
    p_alr.add_argument("--dry-run", action="store_true")

    p_all = sub.add_parser("run-all", help="Run ingest, audit, and build in sequence")
    p_all.add_argument("--min-year", type=int, default=2024)
    p_all.add_argument("--sources", default="")
    p_all.add_argument("--strict", action="store_true")
    p_all.add_argument("--sample", type=int, default=200)
    p_all.add_argument("--out", default=os.path.join(PROJECT_DIR, "data", "audit_report.json"))
    p_all.add_argument("--out-dir", default=DEFAULT_SITE)
    p_all.add_argument("--base-url", default=SITE_BASE_URL)
    p_all.add_argument("--checkout-pro-url", default="")

    args = p.parse_args()
    if args.cmd == "ingest":
        return cmd_ingest(args)
    if args.cmd == "audit":
        return cmd_audit(args)
    if args.cmd == "build":
        return cmd_build(args)
    if args.cmd == "alert":
        return cmd_alert(args)
    if args.cmd == "run-all":
        rc = cmd_ingest(args)
        if rc != 0:
            return rc
        rc = cmd_audit(args)
        if rc != 0:
            return rc
        return cmd_build(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
