"""Comprehensive unit & integration tests covering all 6 parsers, security, stability, alerts, and site build."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import unittest.mock
import xml.etree.ElementTree as ET

SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")
sys.path.insert(0, SRC_DIR)

from alerts import (
    deliver_watchlist_alerts,
    format_discord_payload,
    format_slack_payload,
    match_watchlist,
    sign_payload,
)
from build_site import build_site
from models import clean_text, compute_day_delta, conservative_entity_key, parse_int, parse_iso_date, sanitize_url
from sources import (
    parse_ca_csv,
    parse_ca_html,
    parse_de_rows,
    parse_hhs_ocr_csv,
    parse_or_html,
    parse_sec_hits,
    parse_tx_rows,
    parse_wa_rows,
)
from store import compute_stats, connect_db, query_active_filings, upsert_filings, validate_schema


class TestSecurityAndNormalization(unittest.TestCase):
    def test_conservative_entity_key_handles_sec_tickers_and_states(self):
        self.assertEqual(conservative_entity_key("Vagaro"), conservative_entity_key("Vagaro, Inc."))
        self.assertEqual(conservative_entity_key("Acme Corp."), conservative_entity_key("Acme, LLC"))
        self.assertNotEqual(conservative_entity_key("Acme Corp"), conservative_entity_key("Acme Health Systems"))
        self.assertEqual(conservative_entity_key("AMGEN INC  (AMGN)  (CIK 0000318154)"), "amgen")
        self.assertEqual(
            conservative_entity_key("Alphabet Inc.  (GOOG, GOOGL, GOOGM, GOOGN)  (CIK 0001652044)"),
            "alphabet",
        )
        self.assertEqual(
            conservative_entity_key("AGCO CORP /DE/  (AGCO)  (CIK 0000880266)"),
            "agco",
        )
        self.assertEqual(
            conservative_entity_key("B. Riley Financial, Inc. /DE/  (RILY, RILYG, RILYK)  (CIK 0001464790)"),
            "brileyfinancial",
        )
        self.assertEqual(
            conservative_entity_key("Conduent Business Services, LLC (revised submission)"),
            "conduentbusinessservices",
        )

    def test_sanitize_url_blocks_userinfo_backslashes_and_broad_hosts(self):
        self.assertEqual(sanitize_url("javascript:alert(1)"), "")
        self.assertEqual(sanitize_url("https://x.gov:a@evil.com/path"), "")
        self.assertEqual(sanitize_url("https://oag.ca.gov\\@evil.com/path"), "")
        self.assertEqual(sanitize_url("https://evil.my.site.com/phish"), "")
        self.assertEqual(sanitize_url("https://evil.us/phish"), "")
        self.assertEqual(sanitize_url("http://oag.ca.gov/privacy/databreach/list"), "")
        self.assertEqual(
            sanitize_url("https://oag.ca.gov/privacy/databreach/list"),
            "https://oag.ca.gov/privacy/databreach/list",
        )
        self.assertEqual(
            sanitize_url("https://oag.my.site.com/datasecuritybreachreport/s/"),
            "https://oag.my.site.com/datasecuritybreachreport/s/",
        )

    def test_parse_int_rejects_ranges_and_prose(self):
        self.assertEqual(parse_int("71,910"), 71910)
        self.assertEqual(parse_int(4120), 4120)
        self.assertIsNone(parse_int("500-999"))
        self.assertIsNone(parse_int("1,000 - 2,000"))
        self.assertIsNone(parse_int("approximately 500"))
        self.assertIsNone(parse_int("unknown"))

    def test_parse_dates_and_clean_text(self):
        self.assertEqual(parse_iso_date("12/29/2026"), "2026-12-29")
        self.assertEqual(parse_iso_date("2026-12-21T00:00:00.000"), "2026-12-21")
        self.assertEqual(parse_iso_date(1798588800000), "2026-12-30")
        self.assertEqual(parse_iso_date("n/a"), "")
        self.assertEqual(clean_text("Ernst &amp; Young\x00 LLP"), "Ernst & Young LLP")
        self.assertEqual(compute_day_delta("2026-11-01", "2026-12-01"), 30)
        self.assertIsNone(compute_day_delta("2026-12-01", "2026-11-01"))
        self.assertIsNone(compute_day_delta("", "2026-12-01"))

    def test_hhs_ocr_positional_csv_parser_and_stable_ids(self):
        hhs_csv = (
            "javax.faces.component.UIPanel@584012e7,State,Covered Entity Type,Individuals Affected,"
            "Breach Submission Date,Type of Breach,Location of Breached Information,javax.faces.component.UIPanel@3bd38191,Web Description\n"
            '"Accura FMS",CA,Business Associate,850,11/18/2026,Improper Disposal,Email,Yes,\n'
            '"Valley Family Health Care, Inc.",ID,Healthcare Provider,117810,11/18/2026,Hacking/IT Incident,Network Server,No,\n'
        )
        rows = parse_hhs_ocr_csv(hhs_csv, min_year=2024)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].source, "HHS_OCR")
        self.assertEqual(rows[0].affected_total, 850)
        self.assertIn("Business Associate involved", rows[0].breach_cause)
        self.assertEqual(rows[0].source_url, "https://ocrportal.hhs.gov/ocr/breach/breach_report.jsf")
        self.assertEqual(rows[1].affected_total, 117810)
        self.assertNotIn("Business Associate involved", rows[1].breach_cause)

        # Ensure prepending a new row AND amending affected count causes zero ID churn
        hhs_amended = hhs_csv.replace(
            '"Accura FMS",CA,Business Associate,850,',
            '"Brand New Clinic",TX,Healthcare Provider,999,11/25/2026,Hacking/IT Incident,Email,No,\n"Accura FMS",CA,Business Associate,1250,',
        )
        rows2 = parse_hhs_ocr_csv(hhs_amended, min_year=2024)
        self.assertEqual(rows[0].filing_id, [r for r in rows2 if r.org_name == "Accura FMS"][0].filing_id)

        # Ensure out-of-order CSV columns or unexpected col-7 values raise cleanly
        bad_header = hhs_csv.replace("State,Covered Entity Type", "Covered Entity Type,State")
        with self.assertRaises(RuntimeError):
            parse_hhs_ocr_csv(bad_header, min_year=2024)
        bad_ba = hhs_csv.replace(",Yes,", ",Maybe,")
        with self.assertRaises(RuntimeError):
            parse_hhs_ocr_csv(bad_ba, min_year=2024)


class TestStableIdsAndParsers(unittest.TestCase):
    def test_prepending_top_row_causes_zero_id_churn(self):
        # CA CSV
        ca_base = (
            'Organization Name,"Date(s) of Breach  (if known)",Reported Date\n'
            '"Org A",01/05/2026,02/01/2026\n'
            '"Org B",01/02/2026,01/20/2026\n'
        )
        ca_prepended = (
            'Organization Name,"Date(s) of Breach  (if known)",Reported Date\n'
            '"Brand New Org",02/02/2026,02/10/2026\n'
            '"Org A",01/05/2026,02/01/2026\n'
            '"Org B",01/02/2026,01/20/2026\n'
        )
        ids_before = {f.org_name: f.filing_id for f in parse_ca_csv(ca_base)}
        ids_after = {f.org_name: f.filing_id for f in parse_ca_csv(ca_prepended)}
        self.assertEqual(ids_before["Org A"], ids_after["Org A"])
        self.assertEqual(ids_before["Org B"], ids_after["Org B"])

        # OR HTML
        or_row_a = "<tr><td>Org A</td><td>02/01/2026</td><td>01/05/2026</td><td>01/10/2026</td><td>02/01/2026</td><td>500</td></tr>"
        or_row_new = "<tr><td>New Org</td><td>02/05/2026</td><td>01/20/2026</td><td>01/25/2026</td><td>02/05/2026</td><td>900</td></tr>"
        or_before = parse_or_html(f"<table><tr><th>H</th></tr>{or_row_a}</table>")
        or_after = parse_or_html(f"<table><tr><th>H</th></tr>{or_row_new}{or_row_a}</table>")
        self.assertEqual(or_before[0].filing_id, [x for x in or_after if x.org_name == "Org A"][0].filing_id)

        # DE Socrata rows
        de_a = {"company_name": "Org A", "date_of_notice": "2026-02-01T00:00:00.000", "de_residents_affected": "500"}
        de_new = {"company_name": "New Org", "date_of_notice": "2026-02-05T00:00:00.000", "de_residents_affected": "900"}
        de_before = parse_de_rows([de_a])
        de_after = parse_de_rows([de_new, de_a])
        self.assertEqual(de_before[0].filing_id, [x for x in de_after if x.org_name == "Org A"][0].filing_id)

    def test_tx_missing_or_zero_total_stays_none(self):
        tx = parse_tx_rows(
            [
                {
                    "Name": "BR-0005692",
                    "Business_Name__c": "Vagaro LLC",
                    "Published_at_AG_website_Date__c": 1798588800000,
                    "Number_of_Texans_affected_by_the_breach__c": 4120,
                    "Total_Number_of_Individuals_Affected__c": None,
                },
                {
                    "Name": "BR-0005693",
                    "Business_Name__c": "TrueBlue, Inc.",
                    "Published_at_AG_website_Date__c": 1798588800000,
                    "Number_of_Texans_affected_by_the_breach__c": 6108,
                    "Total_Number_of_Individuals_Affected__c": 0,
                },
            ]
        )
        self.assertEqual(tx[0].affected_jurisdiction, 4120)
        self.assertIsNone(tx[0].affected_total)
        self.assertEqual(tx[1].affected_jurisdiction, 6108)
        self.assertIsNone(tx[1].affected_total)

    def test_oregon_maps_to_total_and_drops_placeholders(self):
        or_rows = parse_or_html(
            "<table><tr><th>O</th><th>R</th><th>B</th><th>D</th><th>N</th><th>A</th></tr>"
            "<tr><td>Vagaro, Inc.</td><td>12/29/2026</td><td>11/16/2026</td><td>12/01/2026</td><td>12/29/2026</td><td>16,880,667</td></tr>"
            "<tr><td>Ernst &amp; Young LLP</td><td>12/29/2026</td><td>1/1/2001</td><td>1/1/2001</td><td>12/29/2026</td><td>1</td></tr>"
            "</table>"
        )
        self.assertEqual(len(or_rows), 2)
        self.assertIsNone(or_rows[0].affected_jurisdiction)
        self.assertEqual(or_rows[0].affected_total, 16880667)
        self.assertIsNone(or_rows[1].affected_total)
        self.assertEqual(or_rows[1].breach_start_date, "")
        self.assertEqual(or_rows[1].discovered_date, "")
        self.assertEqual(or_rows[1].raw_breach_dates, "")

    def test_upsert_overwrites_stale_bad_total_with_none(self):
        with tempfile.TemporaryDirectory() as td:
            conn = connect_db(os.path.join(td, "reg.sqlite"))
            bad = parse_tx_rows(
                [
                    {
                        "Name": "BR-1",
                        "Business_Name__c": "TrueBlue, Inc.",
                        "Published_at_AG_website_Date__c": 1798588800000,
                        "Number_of_Texans_affected_by_the_breach__c": 6108,
                        "Total_Number_of_Individuals_Affected__c": 6108,
                    }
                ]
            )
            upsert_filings(conn, bad)
            fixed = parse_tx_rows(
                [
                    {
                        "Name": "BR-1",
                        "Business_Name__c": "TrueBlue, Inc.",
                        "Published_at_AG_website_Date__c": 1798588800000,
                        "Number_of_Texans_affected_by_the_breach__c": 6108,
                        "Total_Number_of_Individuals_Affected__c": 0,
                    }
                ]
            )
            upsert_filings(conn, fixed)
            row = query_active_filings(conn)[0]
            self.assertEqual(row["affected_jurisdiction"], 6108)
            self.assertIsNone(row["affected_total"])
            conn.close()

    def test_full_pipeline_reconciliation_alerts_and_entity_pages(self):
        ca = parse_ca_csv(
            'Organization Name,"Date(s) of Breach  (if known)",Reported Date\n'
            '"Vagaro, Inc.",11/01/2026,12/21/2026\n'
            '"Withdrawn Org",11/01/2026,12/20/2026\n',
            min_year=2024,
        )
        ca_h = parse_ca_html(
            '<table><tr><th>Org</th><th>Date</th><th>Rep</th></tr>'
            '<tr><td><a href="/ecrime/databreach/reports/sb24-123">City of Madera</a></td><td>02/25/2026</td><td>12/21/2026</td></tr></table>',
            min_year=2024,
        )
        self.assertEqual(len(ca_h), 1)

        tx = parse_tx_rows(
            [
                {
                    "Name": "BR-0005692",
                    "Business_Name__c": "Vagaro LLC",
                    "Published_at_AG_website_Date__c": 1798588800000,
                    "Number_of_Texans_affected_by_the_breach__c": 4120,
                    "Types_of_Personal_Information_Involved__c": "Name;SSN;DOB",
                }
            ]
        )
        wa = parse_wa_rows(
            [
                {
                    "id": "wa-1",
                    "name": "Vagaro",
                    "datesubmitted": "2026-12-21T00:00:00.000",
                    "washingtoniansaffected": "71910",
                    "databreachcause": "Cyberattack",
                    "cyberattacktype": "Ransomware",
                }
            ]
        )
        or_f = parse_or_html(
            '<table><tr><th>O</th><th>R</th><th>B</th><th>D</th><th>N</th><th>A</th></tr>'
            '<tr><td>Banker&#39;s Toolbox, Inc.</td><td>12/29/2026</td><td>11/16/2026 - 11/23/2026</td><td>12/15/2026</td><td>12/29/2026</td><td>2,634</td></tr></table>'
        )
        de = parse_de_rows(
            [
                {
                    "company_name": "OnceHub, Inc.",
                    "date_of_notice": "2026-12-18T00:00:00.000",
                    "de_residents_affected": "812",
                    "sample_of_notice": {"url": "https://attorneygeneral.delaware.gov/wp-content/uploads/sample.pdf"},
                }
            ]
        )
        sec = parse_sec_hits(
            [
                {
                    "_source": {
                        "adsh": "0001023731-26-000084",
                        "file_date": "2026-06-23",
                        "form": "8-K",
                        "items": ["1.05"],
                        "ciks": ["0001023731"],
                        "display_names": ["8X8 INC /DE/  (EGHT)  (CIK 0001023731)"],
                    }
                }
            ]
        )
        self.assertEqual(sec[0].breach_cause, "SEC Form 8-K — Item 1.05 filing")

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "test.sqlite")
            conn = connect_db(db_path)

            upsert_filings(conn, ca, reconcile_source="CA_AG")
            upsert_filings(conn, tx + wa + or_f + de + sec)
            self.assertEqual(len(query_active_filings(conn)), 7)

            # Reconcile CA_AG after "Withdrawn Org" disappears from official CSV
            ca_updated = [x for x in ca if x.org_name != "Withdrawn Org"]
            _, ins, withdrawn = upsert_filings(conn, ca_updated, reconcile_source="CA_AG")
            self.assertEqual(ins, 0)
            self.assertEqual(withdrawn, 1)
            active_orgs = [r["org_name"] for r in query_active_filings(conn)]
            self.assertNotIn("Withdrawn Org", active_orgs)

            # Alert engine keyed on first_seen_utc (catches older reported_date filings ingested now!)
            matches = match_watchlist(conn, ["Vagaro", "8X8"], since_first_seen_utc="2020-01-01T00:00:00Z")
            self.assertEqual(len(matches), 4)
            slack = format_slack_payload(matches, "Test <!channel>")
            self.assertNotIn("<!channel>", slack["text"])
            discord = format_discord_payload(matches, "Test @everyone")
            self.assertEqual(discord["allowed_mentions"], {"parse": []})

            # Dry-run signed webhook payload check
            dry = deliver_watchlist_alerts(
                conn=conn,
                watchlist_id="wl-1",
                watchlist_name="Core Vendors",
                vendors=["Vagaro"],
                channel="webhook",
                webhook_url="https://example.com/hook",
                signing_secret="test-secret-123",
                since_first_seen_utc="2020-01-01T00:00:00Z",
                dry_run=True,
            )
            self.assertEqual(dry["matched"], 3)
            expected_sig = sign_payload(
                json.dumps(dry["payload"], separators=(",", ":")).encode("utf-8"),
                "test-secret-123",
            )
            self.assertEqual(dry["signature"], expected_sig)

            stats = compute_stats(conn)
            self.assertEqual(stats["total_filings"], 6)
            val = validate_schema(conn, sample_size=20)
            self.assertTrue(val["passed_98pct_gate"])
            conn.close()

            site_dir = os.path.join(td, "site")
            res = build_site(db_path, TEMPLATES_DIR, site_dir)
            self.assertEqual(res["total_filings"], 6)
            # Only Vagaro filed with 2+ agencies and no fixture reports 50,000+ total affected
            self.assertEqual(res["entity_pages"], 1)
            self.assertFalse(os.path.exists(os.path.join(site_dir, "entity", "oncehub.html")))
            self.assertTrue(os.path.isfile(os.path.join(site_dir, "entity", "vagaro.html")))
            # Validate RSS & Sitemap XML
            rss_tree = ET.parse(os.path.join(site_dir, "feed.xml"))
            self.assertEqual(len(rss_tree.findall(".//item")), 6)
            sm_tree = ET.parse(os.path.join(site_dir, "sitemap.xml"))
            self.assertGreaterEqual(len(sm_tree.findall(".//{http://www.sitemaps.org/schemas/sitemap/0.9}url")), 6)
            with open(os.path.join(site_dir, "api", "v1", "index.json"), encoding="utf-8") as fp:
                idx_data = json.load(fp)
            self.assertEqual(idx_data["count"], 6)
            # Newest + older browser indexes must together cover every active filing exactly once
            with unittest.mock.patch("build_site.PUBLIC_INDEX_LIMIT", 2):
                split_dir = os.path.join(td, "site_split")
                build_site(db_path, TEMPLATES_DIR, split_dir)
            parts = []
            for name in ("index.json", "index_older.json"):
                with open(os.path.join(split_dir, "api", "v1", name), encoding="utf-8") as fp:
                    parts.append(json.load(fp))
            self.assertEqual([p["count"] for p in parts], [2, 4])
            self.assertEqual(parts[0]["generated_utc"], parts[1]["generated_utc"])
            self.assertEqual(
                sorted(r["id"] for p in parts for r in p["records"]), sorted(r["id"] for r in idx_data["records"])
            )
            # TX_AG lag must be omitted (website publish date != notice date)
            tx_recs = [r for r in idx_data["records"] if r["s"] == "TX_AG"]
            self.assertEqual(len(tx_recs), 1)
            self.assertIsNone(tx_recs[0]["lag"])
            # OR_AG lag must be calculated (12/15 -> 12/29 = 14 days)
            or_recs = [r for r in idx_data["records"] if r["s"] == "OR_AG"]
            self.assertEqual(or_recs[0]["lag"], 14)
            with open(os.path.join(site_dir, "api", "v1", "entity_index.json"), encoding="utf-8") as fp:
                ent_idx = json.load(fp)
            self.assertEqual(ent_idx["total_filings"], 6)
            self.assertGreaterEqual(ent_idx["total_entities"], 4)
            # Validate benchmarks.json and insights.html
            self.assertTrue(os.path.isfile(os.path.join(site_dir, "insights.html")))
            with open(os.path.join(site_dir, "api", "v1", "benchmarks.json"), encoding="utf-8") as fp:
                bm = json.load(fp)
            self.assertEqual(bm["total_active_filings"], 6)
            # TX_AG excluded from lag; OR_AG has 14d lag and 29d dwell (11/16 -> 12/15)
            self.assertEqual(bm["disclosure_lag"]["n"], 1)
            self.assertEqual(bm["disclosure_lag"]["median_days"], 14)
            self.assertEqual(bm["paired_dwell_vs_lag"]["n"], 1)
            self.assertEqual(bm["paired_dwell_vs_lag"]["median_dwell_days"], 29)
            self.assertEqual(bm["paired_dwell_vs_lag"]["median_lag_days"], 14)

    def test_cli_screen_local_csv_json_fail_on_match_and_remote_url_guard(self):
        import subprocess
        from cli import _validate_remote_index_url

        # SSRF / scheme / numeric literal / trailing dot guard on remote index URL
        with self.assertRaises(ValueError):
            _validate_remote_index_url("http://harbour-tools.github.io/breach-ledger/api/v1/entity_index.json", resolve_dns=False)
        with self.assertRaises(ValueError):
            _validate_remote_index_url("https://127.0.0.1/entity_index.json", resolve_dns=False)
        with self.assertRaises(ValueError):
            _validate_remote_index_url("https://127.1/entity_index.json", resolve_dns=False)
        with self.assertRaises(ValueError):
            _validate_remote_index_url("https://localhost./entity_index.json", resolve_dns=False)
        with self.assertRaises(ValueError):
            _validate_remote_index_url("https://169.254.169.254/latest/meta-data", resolve_dns=False)
        self.assertTrue(_validate_remote_index_url("https://harbour-tools.github.io/breach-ledger/api/v1/entity_index.json", resolve_dns=False))

        with tempfile.TemporaryDirectory() as td:
            cli_py = os.path.join(SRC_DIR, "cli.py")
            # Missing local DB must fail closed (exit 2), NOT give a false NO_MATCHES exit 0
            proc_missing = subprocess.run(
                [sys.executable, cli_py, "--db", os.path.join(td, "missing.sqlite"), "screen", "--vendors", "Vagaro"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_missing.returncode, 2)

            db_path = os.path.join(td, "scr.sqlite")
            conn = connect_db(db_path)
            ca = parse_ca_csv(
                'Organization Name,"Date(s) of Breach  (if known)",Reported Date\n'
                '"Vagaro, Inc.",11/01/2026,12/21/2026\n'
                '"Conduent Business Services, LLC",10/01/2026,12/15/2026\n',
                min_year=2024,
            )
            upsert_filings(conn, ca)
            conn.close()

            # Unrecognized multi-column CSV without --column must fail closed (exit 2)
            ambig_csv = os.path.join(td, "ambig.csv")
            with open(ambig_csv, "w", encoding="utf-8") as fp:
                fp.write("ID,Third Party\n1,Vagaro\n")
            proc_ambig = subprocess.run(
                [sys.executable, cli_py, "--db", db_path, "screen", "--csv", ambig_csv],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_ambig.returncode, 2)
            # Passing explicit --column "Third Party" succeeds
            proc_explicit = subprocess.run(
                [sys.executable, cli_py, "--db", db_path, "screen", "--csv", ambig_csv, "--column", "Third Party", "--format", "json"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_explicit.returncode, 0)
            self.assertEqual(json.loads(proc_explicit.stdout)["vendors_matched"], 1)

            csv_path = os.path.join(td, "vendors.csv")
            with open(csv_path, "w", encoding="utf-8") as fp:
                fp.write("ID,Vendor Name,Tier\n1,Vagaro,Critical\n2,Conduent,High\n3,NotBreachedCo,Low\n")

            proc = subprocess.run(
                [sys.executable, cli_py, "--db", db_path, "screen", "--csv", csv_path, "--format", "json", "--fail-on-match"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "REVIEW_REQUIRED")
            self.assertEqual(payload["vendors_screened"], 3)
            self.assertEqual(payload["vendors_matched"], 2)
            self.assertEqual(payload["matches_count"], 2)
            types = {m["vendor_input"]: m["match_type"] for m in payload["matches"]}
            self.assertEqual(types["Vagaro"], "Exact")
            self.assertEqual(types["Conduent"], "Contains")

            # --since filters out older matches (Conduent 2026-12-15 excluded, Vagaro 2026-12-21 included)
            proc_since = subprocess.run(
                [sys.executable, cli_py, "--db", db_path, "screen", "--csv", csv_path, "--since", "2026-12-20", "--format", "json", "--fail-on-match"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_since.returncode, 1)
            self.assertEqual(json.loads(proc_since.stdout)["matches_count"], 1)

            # Clean vendor exits 0 even with --fail-on-match
            proc_clean = subprocess.run(
                [sys.executable, cli_py, "--db", db_path, "screen", "--vendors", "CleanVendorXYZ", "--format", "json", "--fail-on-match"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_clean.returncode, 0)
            self.assertEqual(json.loads(proc_clean.stdout)["status"], "NO_MATCHES")

    def test_cli_alert_watchlist_file_handles_commas_in_names(self):
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "wl.sqlite")
            conn = connect_db(db_path)
            ca = parse_ca_csv(
                'Organization Name,"Date(s) of Breach  (if known)",Reported Date\n'
                '"Vagaro, Inc.",11/01/2026,12/21/2026\n'
                '"Unrelated Co, Inc.",11/01/2026,12/21/2026\n',
                min_year=2024,
            )
            upsert_filings(conn, ca)
            conn.close()
            wl_path = os.path.join(td, "watchlist.json")
            with open(wl_path, "w", encoding="utf-8") as fp:
                json.dump({"watchlist_id": "wl-test", "vendors": ["Vagaro, Inc."], "channel": "webhook"}, fp)
            cli_py = os.path.join(SRC_DIR, "cli.py")
            out = subprocess.check_output(
                [sys.executable, cli_py, "--db", db_path, "alert", "--watchlist-file", wl_path, "--since-first-seen", "2020-01-01T00:00:00Z", "--dry-run"],
                text=True,
            )
            res = json.loads(out)
            # Must match ONLY Vagaro, Inc., NOT "Unrelated Co, Inc."
            self.assertEqual(res["matched"], 1)

    def test_filings_csv_export_formula_safety_and_dataset_jsonld(self):
        import csv
        import re

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "csv.sqlite")
            out_dir = os.path.join(td, "site")
            conn = connect_db(db_path)
            or_rows = parse_or_html(
                "<table><tr><th>Organization</th><th>Reported Date</th><th>Date(s) of Breach</th><th>Date of Discovery</th><th>Notice Date</th><th>Total Affected</th></tr>"
                '<tr><td>=HYPERLINK("http://evil.example","Click")</td><td>11/20/2026</td><td>10/01/2026</td><td>10/10/2026</td><td>11/20/2026</td><td>60000</td></tr>'
                "<tr><td>  +Formula Corp, Inc.</td><td>11/25/2026</td><td>10/01/2026</td><td>10/15/2026</td><td>11/25/2026</td><td>500</td></tr></table>",
                min_year=2024,
            )
            tx_rows = parse_tx_rows(
                [
                    {
                        "Name": "BR-9999991",
                        "Business_Name__c": "@AtRisk Vendor LLC",
                        "Published_at_AG_website_Date__c": 1798588800000,
                        "Number_of_Texans_affected_by_the_breach__c": 1200,
                        "Types_of_Personal_Information_Involved__c": "-SSN",
                    }
                ],
                min_year=2024,
            )
            upsert_filings(conn, or_rows + tx_rows)
            conn.close()

            res = build_site(db_path, TEMPLATES_DIR, out_dir, base_url="https://harbour-tools.github.io/breach-ledger")
            self.assertGreater(res["filings_csv_bytes"], 0)

            from build_site import _csv_safe

            self.assertEqual(_csv_safe("  +Formula"), "'  +Formula")
            self.assertEqual(_csv_safe("\t=cmd"), "'\t=cmd")
            self.assertEqual(_csv_safe("Normal Corp"), "Normal Corp")

            csv_path = os.path.join(out_dir, "api", "v1", "filings.csv")
            self.assertTrue(os.path.isfile(csv_path))
            with open(csv_path, encoding="utf-8", newline="") as fp:
                rows = list(csv.DictReader(fp))
            self.assertEqual(len(rows), 3)

            org_names = [r["org_name"] for r in rows]
            self.assertTrue(any(n.startswith("'=HYPERLINK") for n in org_names))
            self.assertTrue(any(n.startswith("'+Formula") for n in org_names))
            self.assertTrue(any(n.startswith("'@AtRisk") for n in org_names))

            tx_row = [r for r in rows if r["source"] == "TX_AG"][0]
            self.assertEqual(tx_row["discovery_to_report_days"], "")
            self.assertEqual(tx_row["pii_types"], "'-SSN")
            self.assertTrue(tx_row["source_url"].startswith("https://"))

            or_row = [r for r in rows if r["source"] == "OR_AG" and "HYPERLINK" in r["org_name"]][0]
            self.assertEqual(or_row["dwell_days"], "9")
            self.assertEqual(or_row["discovery_to_report_days"], "41")

            with open(os.path.join(out_dir, "index.html"), encoding="utf-8") as fp:
                idx_html = fp.read()
            self.assertIn('<link rel="canonical" href="https://harbour-tools.github.io/breach-ledger/" />', idx_html)
            self.assertIn("./api/v1/filings.csv", idx_html)
            m = re.search(r'<script type="application/ld\+json">\s*(\{.*?\})\s*</script>', idx_html, re.S)
            self.assertIsNotNone(m)
            ld = json.loads(m.group(1))
            self.assertEqual(ld["@type"], "Dataset")
            self.assertEqual(ld["license"], "https://opensource.org/licenses/MIT")
            dist_urls = [d["contentUrl"] for d in ld["distribution"]]
            self.assertIn("https://harbour-tools.github.io/breach-ledger/api/v1/filings.csv", dist_urls)

    def test_alias_extraction_collisions_alerts_cli_and_js_parity(self):
        import shutil
        import subprocess
        from models import extract_alias_keys

        # 1) Core alias extraction cases & edge cases (keep entity_key unchanged!)
        samples = [
            ("2428392, Inc. dba FYE", "2428392", ["fye"]),
            ("Deposition Solutions, LLC (d/b/a Lexitas)", "depositionsolutionsllc", ["lexitas"]),
            ("Lasership Inc. dba OnTrac Final Mile (“OnTrac”)", "lasership", ["ontrac", "ontracfinalmile"]),
            ("Sarasota US Topco, Inc. d/b/a Sarku Japan (“Sarku”)", "sarasotaustopco", ["sarku", "sarkujapan"]),
            ("SPay Inc dba Stack Sports", "spay", ["stacksports"]),
            ("FGS, Inc. d.b.a. Good Shepherd Communities", "fgsincdbagoodshepherdcommunities", ["fgs", "goodshepherdcommunities"]),
            ("Self Insured Services Company, LLC doing business as Benefit Coordinators Corporation", "selfinsuredservicescompanyllcdoingbusinessasbenefitcoordinators", ["selfinsuredservices", "benefitcoordinators"]),
            ("Sage Home Loans Corporation f/k/a Lenox Financial Mortgage Corporation d/b/a Weslend Financial (“Lenox”)", "sagehomeloanscorporationfkalenoxfinancialmortgage", ["sagehomeloans", "lenoxfinancialmortgage", "lenox", "weslendfinancial"]),
            ("Congregate Care Outreach Management LLC DBA", "congregatecareoutreachmanagement", []),
            ("Classic Residence Management Limited Partnership d/b/a Vi Senior Living (“Vi”)", "classicresidencemanagementlimitedpartnership", ["viseniorliving"]),
        ]
        for org_name, expected_ek, expected_aliases in samples:
            ek = conservative_entity_key(org_name)
            self.assertEqual(ek, expected_ek, f"entity_key must remain unchanged for {org_name}")
            got = extract_alias_keys(org_name, ek)
            for want in expected_aliases:
                self.assertIn(want, got, f"missing alias {want} in {got} for {org_name}")
            self.assertNotIn("unknown", got)
            if not expected_aliases:
                self.assertEqual(got, [], f"expected no aliases for {org_name}, got {got}")

        # 2) CLI screen & alerts.py matching on DBA names + key collision (National Public Data / Gain Servicing)
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "alias.sqlite")
            conn = connect_db(db_path)
            csv_body = (
                'Organization Name,"Date(s) of Breach  (if known)",Reported Date\n'
                '"2428392, Inc. dba FYE",11/01/2026,12/21/2026\n'
                '"Deposition Solutions, LLC (d/b/a Lexitas)",11/01/2026,12/21/2026\n'
                '"LaserShip, Inc. dba OnTrac Final Mile",11/01/2026,12/21/2026\n'
                '"Sarasota US Topco, Inc. d/b/a Sarku Japan (“Sarku”)",11/01/2026,12/21/2026\n'
                '"SPay Inc dba Stack Sports",11/01/2026,12/21/2026\n'
                '"National Public Data",11/01/2026,12/21/2026\n'
                '"Jerico Pictures, Inc. dba National Public Data",11/01/2026,12/21/2026\n'
                '"Congregate Care Outreach Management LLC DBA",11/01/2026,12/21/2026\n'
            )
            upsert_filings(conn, parse_ca_csv(csv_body, min_year=2024))

            # Alerts must match Lexitas LLC, FYE, OnTrac Final Mile LLC, Sarku Japan Inc., Stack Sports LLC, and BOTH National Public Data entities
            wl_hits = match_watchlist(
                conn,
                vendors=["FYE", "Lexitas LLC", "OnTrac Final Mile LLC", "Sarku Japan, Inc.", "Stack Sports LLC", "National Public Data"],
                since_first_seen_utc="2020-01-01T00:00:00Z",
            )
            hit_eks = {h["entity_key"] for h in wl_hits}
            for ek in ("2428392", "depositionsolutionsllc", "lasership", "sarasotaustopco", "spay", "nationalpublicdata", "jericopictures"):
                self.assertIn(ek, hit_eks, f"alerts.py missed {ek}")
            self.assertNotIn("congregatecareoutreachmanagement", hit_eks)
            conn.close()

            # CLI screen must match all 5 + return BOTH Exact and Alias – review on collision without overwriting
            cli_py = os.path.join(SRC_DIR, "cli.py")
            out = subprocess.check_output(
                [
                    sys.executable, cli_py, "--db", db_path, "screen",
                    "--vendors", "FYE,Lexitas LLC,OnTrac Final Mile LLC,Sarku Japan Inc.,Stack Sports LLC,National Public Data",
                    "--format", "json",
                ],
                text=True,
            )
            payload = json.loads(out)
            self.assertEqual(payload["vendors_matched"], 6)
            by_vendor: dict[str, list[dict]] = {}
            for m in payload["matches"]:
                by_vendor.setdefault(m["vendor_input"], []).append(m)
            for v in ("FYE", "Lexitas LLC", "OnTrac Final Mile LLC", "Sarku Japan Inc.", "Stack Sports LLC"):
                self.assertTrue(
                    any(m["match_type"] == "Alias – review" for m in by_vendor.get(v, [])),
                    f"CLI missed Alias – review for {v}: {by_vendor.get(v)}",
                )
            npd = by_vendor.get("National Public Data", [])
            self.assertIn(("Exact", "nationalpublicdata"), [(m["match_type"], m["entity_key"]) for m in npd])
            self.assertIn(("Alias – review", "jericopictures"), [(m["match_type"], m["entity_key"]) for m in npd])

        # 3) Python / JS extractAliasKeys parity test via node (if available)
        if shutil.which("node"):
            app_js_path = os.path.join(TEMPLATES_DIR, "app.js")
            with open(app_js_path, encoding="utf-8") as fp:
                js_src = fp.read()
            start = js_src.index("const ALIAS_SPLIT_RE =")
            end = js_src.index("function normalizeEntityKey(raw)")
            snippet = js_src[start:end]
            cases = [[name, ek] for name, ek, _ in samples]
            harness = (
                snippet
                + "\nconst cases = "
                + json.dumps(cases)
                + ";\nconsole.log(JSON.stringify(cases.map(([n, ek]) => extractAliasKeys(n, ek))));\n"
            )
            js_out = subprocess.check_output(["node", "-e", harness], text=True)
            js_results = json.loads(js_out)
            py_results = [extract_alias_keys(name, ek) for name, ek, _ in samples]
            self.assertEqual(js_results, py_results, "JS and Python extractAliasKeys diverged")


    def test_contains_match_respects_word_edges_with_js_parity(self):
        import shutil
        import subprocess
        from models import name_contains_key

        cases = [
            ("San Francisco-Marin Food Bank", "cisco", False),
            ("Kirkland & Ellis LLP", "dell", False),
            ("Zoomcar Holdings, Inc. (ZCAR, ZCARW)", "zoom", False),
            ("Cisco Systems, Inc.", "cisco", True),
            ("Conduent Business Services, LLC", "conduent", True),
            ("GEICO (Delta Dental of California)", "deltadental", True),
            ("Pay Pal Inc", "paypal", True),
            ("Kohl\u2019s Department Stores", "kohls", True),
            ("Francisco Cisco Partners", "cisco", True),
            ("Anything", "", False),
        ]
        py = [name_contains_key(n, k) for n, k, _ in cases]
        self.assertEqual(py, [want for _, _, want in cases])
        if shutil.which("node"):
            with open(os.path.join(TEMPLATES_DIR, "app.js"), encoding="utf-8") as fp:
                src = fp.read()
            snippet = src[src.index("const nameWordsCache"):src.index("function normalizeEntityKey(raw)")]
            js = subprocess.check_output(
                ["node", "-e", snippet + "\nconsole.log(JSON.stringify(" + json.dumps(cases) + ".map(([n, k]) => nameContainsKey(n, k))));"],
                text=True,
            )
            self.assertEqual(json.loads(js), py, "JS and Python contains matching diverged")


if __name__ == "__main__":
    unittest.main()
