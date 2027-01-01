#!/usr/bin/env python3
"""BreachLedger CLI: ingest official US breach portals, validate schema, test alerts, build static site."""
from __future__ import annotations

import argparse
import csv
import io
import ipaddress
import json
import os
import re
import socket
import sys
import urllib.parse
import urllib.request

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SRC_DIR)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from alerts import deliver_watchlist_alerts
from build_site import SITE_BASE_URL, build_site
from models import conservative_entity_key, extract_alias_keys
from sources import CONNECTORS
from store import compute_stats, connect_db, log_ingest_run, query_active_filings, upsert_filings, validate_schema

DEFAULT_REMOTE_INDEX_URL = f"{SITE_BASE_URL}/api/v1/entity_index.json"
MAX_REMOTE_INDEX_BYTES = 10_000_000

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
        f"public_index={res['public_index_count']} entity_pages={res['entity_pages']} month_pages={res['month_pages']} "
        f"index={res['index_bytes']/1024:.1f}KB rss={res['rss_bytes']/1024:.1f}KB"
    )
    return 0


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(f"Redirects are not allowed for --index-url (HTTP {code})")


def _assert_public_ip(ip_str: str) -> None:
    ip = ipaddress.ip_address(ip_str)
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        raise ValueError(f"Remote --index-url resolves to disallowed IP address: {ip_str}")


def _validate_remote_index_url(url: str, resolve_dns: bool = True) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Remote --index-url must be a valid https:// URL")
    if parsed.username or parsed.password or "\\" in url:
        raise ValueError("Remote --index-url cannot contain credentials or backslashes")
    host = parsed.hostname.lower().rstrip(".")
    if not host or host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError("Remote --index-url cannot point to localhost")
    try:
        _assert_public_ip(host)
    except ValueError as exc:
        if "disallowed IP" in str(exc):
            raise
        # Reject shorthand numeric IPv4 literals (e.g. 127.1, 2130706433)
        if re.fullmatch(r"[0-9.xXa-fA-F]+", host):
            raise ValueError(f"Remote --index-url cannot use numeric IP literal: {host}") from exc
        if resolve_dns:
            try:
                infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
            except socket.gaierror as gexc:
                raise ValueError(f"Could not resolve remote --index-url host {host!r}: {gexc}") from gexc
            if not infos:
                raise ValueError(f"No DNS records resolved for remote --index-url host {host!r}")
            for info in infos:
                _assert_public_ip(info[4][0])
    return url.strip()


def _detect_csv_vendor_column(headers: list[str], requested: str = "") -> int:
    if requested:
        if requested.isdigit():
            idx = int(requested)
            if 0 <= idx < len(headers):
                return idx
            raise ValueError(f"--column index {idx} out of range (0..{len(headers)-1})")
        low = requested.strip().lower()
        for idx, h in enumerate(headers):
            if h.strip().lower() == low:
                return idx
        raise ValueError(f"--column {requested!r} not found in CSV headers: {headers}")
    preferred = [
        r"vendor.?name",
        r"company.?name",
        r"org(?:anization)?.?name",
        r"^vendor$",
        r"^company$",
        r"^organization$",
        r"^supplier$",
        r"^name$",
    ]
    for pat in preferred:
        rx = re.compile(pat, re.I)
        for idx, h in enumerate(headers):
            if rx.search(h.strip()):
                return idx
    raise ValueError(
        f"Could not auto-detect vendor column from CSV headers {headers}. Pass --column <name-or-0-based-index>."
    )


def _load_vendors_from_args(args: argparse.Namespace) -> list[str]:
    vendors: list[str] = []
    if args.csv:
        with open(args.csv, encoding="utf-8-sig", newline="") as fp:
            rows = [r for r in csv.reader(fp) if any(cell.strip() for cell in r)]
        if rows:
            if len(rows[0]) > 1:
                first = rows[0]
                if args.column:
                    if args.column.isdigit():
                        col_idx = int(args.column)
                        if col_idx < 0 or col_idx >= len(first):
                            raise ValueError(f"--column index {col_idx} out of range (0..{len(first)-1})")
                        looks_header = any(
                            re.search(r"vendor|company|org|name|supplier|third.?party|id|domain|state|city", h, re.I)
                            for h in first
                        )
                        start = 1 if looks_header else 0
                    else:
                        col_idx = _detect_csv_vendor_column(first, args.column)
                        start = 1
                else:
                    col_idx = _detect_csv_vendor_column(first, "")
                    start = 1
                for row in rows[start:]:
                    if col_idx < len(row) and row[col_idx].strip():
                        vendors.append(row[col_idx].strip())
            else:
                header_skip = {"vendor", "vendor name", "vendor_name", "company", "company name", "organization", "organization name", "name", "supplier"}
                for i, row in enumerate(rows):
                    val = row[0].strip()
                    if not val:
                        continue
                    if i == 0 and val.lower() in header_skip:
                        continue
                    vendors.append(val)
    if args.watchlist_file:
        with open(args.watchlist_file, encoding="utf-8") as fp:
            cfg = json.load(fp)
        vendors.extend(str(v).strip() for v in (cfg.get("vendors") or []) if str(v).strip())
    if args.vendors:
        vendors.extend(v.strip() for v in args.vendors.split(",") if v.strip())
    seen: set[str] = set()
    deduped: list[str] = []
    for v in vendors:
        low = v.lower()
        if low not in seen:
            seen.add(low)
            deduped.append(v)
    return deduped


def _load_entity_rows_for_screen(args: argparse.Namespace) -> tuple[list[list], str]:
    if args.remote:
        url = _validate_remote_index_url(args.index_url, resolve_dns=True)
        opener = urllib.request.build_opener(_NoRedirectHandler())
        req = urllib.request.Request(url, headers={"User-Agent": "HarbourTools-BreachLedger-CLI/2.1"})
        with opener.open(req, timeout=25) as resp:
            raw = resp.read(MAX_REMOTE_INDEX_BYTES + 1)
        if len(raw) > MAX_REMOTE_INDEX_BYTES:
            raise RuntimeError("Remote entity_index.json exceeded maximum size limit (10MB)")
        data = json.loads(raw.decode("utf-8"))
        entities = data.get("entities") or []
        if not entities:
            raise RuntimeError("Remote entity_index.json returned 0 entities")
        return entities, str(data.get("generated_utc") or "")

    if not os.path.isfile(args.db):
        raise RuntimeError(
            f"Local database not found at {args.db}. Run 'cli.py ingest' first or pass --remote."
        )
    conn = connect_db(args.db)
    try:
        filings = query_active_filings(conn)
    finally:
        conn.close()
    if not filings:
        raise RuntimeError(
            f"Local database at {args.db} has 0 active filings. Run 'cli.py ingest' first or pass --remote."
        )
    grouped: dict[str, list[dict]] = {}
    for row in filings:
        ek = re.sub(r"[^a-z0-9]", "", (row["entity_key"] or "").lower())[:64]
        if ek and ek != "unknown":
            grouped.setdefault(ek, []).append(row)
    rows = []
    for ek, grp in sorted(grouped.items(), key=lambda kv: (max(r["reported_date"] for r in kv[1]), len(kv[1])), reverse=True):
        srcs = ",".join(sorted({r["source"] for r in grp}))
        affs = [
            v
            for v in (
                (r["affected_total"] if (r["affected_total"] is not None and r["affected_total"] > 0) else r["affected_jurisdiction"])
                for r in grp
            )
            if v is not None and v > 0
        ]
        alias_set: set[str] = set()
        for r in grp:
            alias_set.update(extract_alias_keys(r["org_name"], ek))
        rows.append([ek, grp[0]["org_name"], len(grp), srcs, max(r["reported_date"] for r in grp), max(affs) if affs else None, 0, sorted(alias_set)])
    if not rows:
        raise RuntimeError("Local database produced 0 normalized entities")
    return rows, "local-sqlite"


def _csv_safe(v: object) -> str:
    s = "" if v is None else str(v)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def cmd_screen(args: argparse.Namespace) -> int:
    if args.since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
        print("Error: --since must be in YYYY-MM-DD format", file=sys.stderr)
        return 2
    try:
        vendors = _load_vendors_from_args(args)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if not vendors:
        print("Error: provide --csv, --watchlist-file, or --vendors", file=sys.stderr)
        return 2
    try:
        entities, generated_utc = _load_entity_rows_for_screen(args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    by_key = {e[0]: e for e in entities}
    by_alias: dict[str, list[list]] = {}
    for e in entities:
        aliases = e[7] if len(e) > 7 and isinstance(e[7], list) else extract_alias_keys(str(e[1]), str(e[0]))
        for a in aliases:
            by_alias.setdefault(a, []).append(e)

    partial_cap = 5
    matches: list[dict] = []
    matched_vendors: set[str] = set()
    for vendor in vendors:
        ek = conservative_entity_key(vendor)
        q_low = vendor.lower()
        if not ek:
            continue
        seen_keys: set[str] = set()
        exact = by_key.get(ek)
        if exact and (not args.since or str(exact[4] or "") >= args.since):
            matched_vendors.add(vendor)
            seen_keys.add(exact[0])
            matches.append(
                {
                    "vendor_input": vendor,
                    "match_type": "Exact",
                    "entity_key": exact[0],
                    "official_org_name": exact[1],
                    "filings_count": exact[2],
                    "jurisdictions": exact[3],
                    "latest_reported_date": exact[4],
                    "max_disclosed_affected": exact[5],
                    "entity_page_url": f"{SITE_BASE_URL}/entity/{exact[0]}.html" if len(exact) > 6 and exact[6] else "",
                }
            )
        for ent in by_alias.get(ek, []):
            if ent[0] in seen_keys:
                continue
            if args.since and str(ent[4] or "") < args.since:
                continue
            matched_vendors.add(vendor)
            seen_keys.add(ent[0])
            matches.append(
                {
                    "vendor_input": vendor,
                    "match_type": "Alias – review",
                    "entity_key": ent[0],
                    "official_org_name": ent[1],
                    "filings_count": ent[2],
                    "jurisdictions": ent[3],
                    "latest_reported_date": ent[4],
                    "max_disclosed_affected": ent[5],
                    "entity_page_url": f"{SITE_BASE_URL}/entity/{ent[0]}.html" if len(ent) > 6 and ent[6] else "",
                }
            )
        if len(ek) >= 4:
            partial_count = 0
            for ent in entities:
                if ent[0] in seen_keys:
                    continue
                if args.since and str(ent[4] or "") < args.since:
                    continue
                if ek in ent[0] or q_low in str(ent[1]).lower():
                    if partial_count < partial_cap:
                        matched_vendors.add(vendor)
                        seen_keys.add(ent[0])
                        matches.append(
                            {
                                "vendor_input": vendor,
                                "match_type": "Contains",
                                "entity_key": ent[0],
                                "official_org_name": ent[1],
                                "filings_count": ent[2],
                                "jurisdictions": ent[3],
                                "latest_reported_date": ent[4],
                                "max_disclosed_affected": ent[5],
                                "entity_page_url": f"{SITE_BASE_URL}/entity/{ent[0]}.html" if len(ent) > 6 and ent[6] else "",
                            }
                        )
                        partial_count += 1
                    else:
                        break

    review_note = (
        "Matches indicate normalized or substring hits against public US statutory filings and "
        "require human review against the official government record (not an automated breach determination)."
    )
    if args.format == "json":
        print(
            json.dumps(
                {
                    "status": "REVIEW_REQUIRED" if matches else "NO_MATCHES",
                    "note": review_note,
                    "index_generated_utc": generated_utc,
                    "since_date": args.since or None,
                    "vendors_screened": len(vendors),
                    "vendors_matched": len(matched_vendors),
                    "matches_count": len(matches),
                    "matches": matches,
                },
                indent=2,
            )
        )
    elif args.format == "csv":
        buf = io.StringIO()
        cols = [
            "vendor_input",
            "match_type",
            "official_org_name",
            "entity_key",
            "filings_count",
            "jurisdictions",
            "latest_reported_date",
            "max_disclosed_affected",
            "entity_page_url",
        ]
        writer = csv.writer(buf)
        writer.writerow(cols)
        for m in matches:
            writer.writerow([_csv_safe(m[c]) for c in cols])
        sys.stdout.write(buf.getvalue())
    else:
        since_label = f" | since>={args.since}" if args.since else ""
        print(
            f"BreachLedger Screen ({'remote' if args.remote else 'local'} | {generated_utc}{since_label}): "
            f"{len(matched_vendors)}/{len(vendors)} vendor(s) matched ({len(matches)} organization hit(s))."
        )
        print(f"Note: {review_note}")
        if matches:
            print("")
            print(f"{'VENDOR':24s} {'TYPE':8s} {'OFFICIAL ORGANIZATION':36s} {'CNT':>4s} {'LATEST':10s} {'PORTALS'}")
            print("-" * 104)
            for m in matches:
                print(
                    f"{m['vendor_input'][:24]:24s} {m['match_type']:8s} {m['official_org_name'][:36]:36s} "
                    f"{int(m['filings_count']):4d} {str(m['latest_reported_date'] or '')[:10]:10s} {m['jurisdictions']}"
                )
    if args.fail_on_match and matches:
        return 1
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

    p_scr = sub.add_parser("screen", help="Screen a vendor CSV, watchlist file, or list against the 7-portal entity index")
    p_scr.add_argument("--csv", default="", help="Path to local CSV or newline-separated vendor file")
    p_scr.add_argument("--column", default="", help="Optional CSV column header name or 0-based index")
    p_scr.add_argument("--watchlist-file", default="", help="Path to breachledger_watchlist.json file")
    p_scr.add_argument("--vendors", default="", help="Comma-separated vendor names")
    p_scr.add_argument("--remote", action="store_true", help="Screen against BreachLedger live entity_index.json over HTTPS")
    p_scr.add_argument("--index-url", default=DEFAULT_REMOTE_INDEX_URL, help="HTTPS URL for remote entity_index.json")
    p_scr.add_argument("--since", default="", help="Only report matched organizations with latest_reported_date >= YYYY-MM-DD")
    p_scr.add_argument("--format", choices=["table", "json", "csv"], default="table")
    p_scr.add_argument("--fail-on-match", action="store_true", help="Exit with code 1 when any vendor matches (for CI/TPRM review gates)")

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
    if args.cmd == "screen":
        return cmd_screen(args)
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
