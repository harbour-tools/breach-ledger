import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from monthly import display_name
from sec_lead_time import compute_sec_lead_time, render_sec_lead_time


def f(source, org, day):
    return {"source": source, "source_label": source, "org_name": org, "reported_date": day,
            "source_url": "https://example.gov/x"}


PAIRS = [("ACME INC", "2025-03-01", "Acme Services", "2025-05-01", True)]
BASE = [f("SEC_8K_105", "ACME INC (ACME) (CIK 0000000001)", "2025-03-01"),
        f("SEC_8K_105", "ACME INC (ACME) (CIK 0000000001)", "2025-04-01"),
        f("WA_AG", "Acme Services <LLC>", "2025-05-01"),
        f("OR_AG", "Acme Services LLC", "2025-06-01"),
        f("CA_AG", "Acme Services LLC", "2023-01-01")]


class SecLeadTimeTests(unittest.TestCase):
    def test_uses_first_filing_on_each_side_and_ignores_old_incidents(self):
        d = compute_sec_lead_time(BASE, PAIRS)
        self.assertEqual((d["n"], d["sec_first"], d["median_days"], d["different_name"]), (1, 1, 61, 1))
        page = render_sec_lead_time(d, display_name)
        self.assertIn("1 of 1", page)
        self.assertNotIn("<LLC>", page)
        self.assertIn("Boston Scientific", page)

    def test_earlier_notice_or_missing_filing_drops_the_pair(self):
        for filings in (BASE + [f("TX_AG", "Acme Services LLC", "2025-02-01")], BASE[2:], []):
            d = compute_sec_lead_time(filings, PAIRS)
            self.assertEqual((d["n"], len(d["dropped_needs_review"])), (0, 1))
            self.assertEqual(render_sec_lead_time(d, display_name), "")


if __name__ == "__main__":
    unittest.main()
