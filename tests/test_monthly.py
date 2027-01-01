from __future__ import annotations

import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from build_site import _safe_slug
from monthly import ALERT_REQUEST_URL, display_name, eligible_months, largest_reported, render_month_page, render_months_index


def filing(n, org="Acme", key="acme", date="2026-12-01", source="TX_AG", total=None, juris=None, notice=""):
    return {
        "filing_id": f"f{n}", "org_name": org, "entity_key": key, "reported_date": date, "source": source,
        "source_label": source.replace("_", " "), "affected_total": total, "affected_jurisdiction": juris,
        "source_url": "https://oag.ca.gov/x", "notice_url": notice,
    }


class MonthlyTests(unittest.TestCase):
    def test_display_name_trims_only_filing_noise(self):
        cases = {
            "8X8 INC /DE/  (EGHT)  (CIK 0001023731)": "8X8 INC",
            "AGCO CORP /DE (AGCO) (CIK 0000880266)": "AGCO CORP",
            "Conduent Business Services, LLC (revised submission)": "Conduent Business Services, LLC",
            "Sharp Community Medical Group (SCMG)": "Sharp Community Medical Group (SCMG)",
            "Flight Centre Travel Group (USA), Inc.": "Flight Centre Travel Group (USA), Inc.",
            "(revised)": "(revised)",
        }
        for raw, want in cases.items():
            self.assertEqual(display_name(raw), want)

    def test_largest_reported_dedupes_and_ignores_jurisdiction_counts(self):
        rows = [
            filing(1, total=100, source="OR_AG"), filing(2, total=150, source="DE_AG"),
            filing(3, org="StateOnly", key="stateonly", juris=9_000_000),
            filing(4, org="Zero", key="zero", total=0), filing(5, org="Big", key="big", total=900),
        ]
        self.assertEqual([(r["org_name"], r["affected_total"]) for r in largest_reported(rows, _safe_slug)], [("Big", 900), ("Acme", 150)])

    def test_month_page_is_complete_escaped_and_flags_missing_portals(self):
        rows = [filing(i, org=f"Org {i}", key=f"org{i}") for i in range(20)]
        rows.append(filing(99, org="<script>x</script>", key="evil", total=5))
        rows += [filing(200 + i, date="2025-08-01") for i in range(30)]  # before full coverage
        rows += [filing(300 + i, date="2026-11-01") for i in range(5)]  # too few
        months = eligible_months(rows)
        self.assertEqual(list(months), ["2026-12"])
        labels = {"TX_AG": "Texas AG", "HHS_OCR": "HHS OCR HIPAA"}
        args = ("2026-12", months["2026-12"], labels, {"org1"}, _safe_slug, "https://example.test")
        page = render_month_page(*args, "2027-01-01T00:00:00Z", (None, None))
        self.assertNotIn("<script>", page)
        self.assertIn("No filings dated December 2026 from: HHS OCR HIPAA", page)
        self.assertNotIn("so far", page)
        self.assertEqual(len(re.findall(r'<td><span class="pill">', page)), 21)
        self.assertEqual(re.findall(r'\.\./entity/(\w+)\.html', page), ["org1"])
        self.assertIn("so far", render_month_page(*args, "2026-12-20T00:00:00Z", (None, None)))
        self.assertIn("./2026-12.html", render_months_index(months, _safe_slug, "https://example.test"))

    def test_large_single_agency_filing_gets_a_page(self):
        import tempfile
        from build_site import GOOGLE_VERIFICATION_FILE, build_site
        from sources import parse_or_html
        from store import connect_db, upsert_filings

        head = "<table><tr><th>O</th><th>R</th><th>B</th><th>D</th><th>N</th><th>A</th></tr>"
        row = "<tr><td>{}</td><td>12/29/2026</td><td>11/16/2026</td><td>12/15/2026</td><td>12/29/2026</td><td>{}</td></tr>"
        rows = parse_or_html(head + row.format("Large Hospital", "50,000") + row.format("Small Shop", "49,999") + "</table>")
        with tempfile.TemporaryDirectory() as td:
            conn = connect_db(os.path.join(td, "t.sqlite"))
            upsert_filings(conn, rows)
            conn.close()
            res = build_site(os.path.join(td, "t.sqlite"), os.path.join(ROOT, "templates"), os.path.join(td, "site"))
            self.assertEqual(os.listdir(os.path.join(td, "site", "entity")), ["largehospital.html"])
            self.assertEqual(res["screener_entities"], 2)
            # Search Console re-checks this file; losing it on a rebuild would drop site verification
            with open(os.path.join(td, "site", GOOGLE_VERIFICATION_FILE), encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), f"google-site-verification: {GOOGLE_VERIFICATION_FILE}")
            for page, origin in (("index.html", "home"), ("entity/largehospital.html", "entity"), ("months/index.html", None)):
                with open(os.path.join(td, "site", page), encoding="utf-8") as f:
                    content = f.read()
                self.assertNotIn("hosted-alerts.yml", content)
                if origin:
                    self.assertIn(f"{ALERT_REQUEST_URL}?from={origin}", content)


if __name__ == "__main__":
    unittest.main()
