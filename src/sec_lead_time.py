"""SEC Form 8-K Item 1.05 vs state AG / HHS notice dates, for hand-reviewed incidents.

Name matching alone is not enough: one company can have two unrelated incidents
(Boston Scientific, 2026) or file notices under a subsidiary's name (Conduent). Each pair
here was reviewed by hand. Dates are re-read from the index on every build, and a pair whose
dates no longer agree with the reviewed ones is dropped and reported, never silently changed.

Usage: python3 src/sec_lead_time.py
"""
from __future__ import annotations

import html
import os
import statistics
import sys
from datetime import date, timedelta

# (SEC filer prefix, first 8-K date, notice filer prefix, first notice date, notice filed under another name)
PAIRS = [
    ("Coinbase Global", "2025-05-15", "Coinbase, Inc", "2025-05-20", True),
    ("AMGEN", "2026-07-31", "Amgen Inc", "2026-08-17", False),
    ("AdaptHealth", "2026-07-02", "AdaptHealth, LLC", "2026-08-14", False),
    ("PRUDENTIAL FINANCIAL", "2024-02-13", "Prudential Insurance Company", "2024-03-29", True),
    ("Frontier Communications", "2024-04-18", "Frontier Communications", "2024-06-06", False),
    ("SouthState Corp", "2024-02-09", "SouthState Bank", "2024-03-29", True),
    ("Sensata Technologies Holding", "2025-04-09", "Sensata Technologies, Inc", "2025-06-05", True),
    ("Park Dental Partners", "2026-09-01", "Park Dental Partners", "2026-11-05", False),
    ("Cencora", "2024-02-27", "The Lash Group", "2024-05-17", True),
    ("LEE ENTERPRISES", "2025-02-18", "Lee Enterprises", "2025-06-04", False),
    ("iRhythm Holdings", "2026-06-15", "iRhythm Technologies", "2026-10-03", True),
    ("CareCloud", "2026-03-27", "CareCloud", "2026-07-24", False),
    ("MARINEMAX", "2024-03-12", "MarineMax", "2024-07-16", False),
    ("Crimson Wine Group", "2024-07-25", "Crimson Wine Group", "2024-12-13", False),
    ("First American Financial", "2024-01-12", "First American Financial", "2024-06-10", False),
    ("CONDUENT", "2025-04-14", "Conduent Business Services", "2025-10-08", True),
    ("Krispy Kreme, Inc", "2024-12-11", "Krispy Kreme Doughnut", "2025-06-16", True),
    ("UFP TECHNOLOGIES", "2026-02-24", "UFP Technologies", "2026-11-05", False),
]
EXCLUDED = [
    ("Boston Scientific", "the company describes the May 2026 incident in its state notices as unrelated to the one in its 8-K"),
    ("AT&T", "the April 2024 state notices and July 2024 8-K cover different incidents"),
    ("Bitcoin Depot", "the 2025 state notices cover a 2024 incident; the April 2026 8-K covers a later one"),
    ("UnitedHealth / Change Healthcare", "its original HHS report is not in our snapshot, so the first notice date is unknown"),
]


def compute_sec_lead_time(filings: list[dict], pairs=PAIRS) -> dict:
    rows, dropped = [], []
    for sec_prefix, sec_date, notice_prefix, notice_date, renamed in pairs:
        # An earlier notice within a year of the 8-K must surface here and fail the check.
        floor = (date.fromisoformat(sec_date) - timedelta(days=365)).isoformat()
        sec = [f for f in filings if f["source"] == "SEC_8K_105"
               and f["org_name"].lower().startswith(sec_prefix.lower())]
        notices = [f for f in filings if f["source"] != "SEC_8K_105" and f["reported_date"] >= floor
                   and f["org_name"].lower().startswith(notice_prefix.lower())]
        first_sec = min(sec, key=lambda f: f["reported_date"], default=None)
        first_notice = min(notices, key=lambda f: (f["reported_date"], f["source"]), default=None)
        found = tuple(f["reported_date"] if f else None for f in (first_sec, first_notice))
        if found != (sec_date, notice_date):
            dropped.append({"sec_filer": sec_prefix, "reviewed": [sec_date, notice_date], "found": list(found)})
            continue
        rows.append({
            "sec_filer": first_sec["org_name"],
            "sec_date": sec_date,
            "sec_url": first_sec["source_url"],
            "notice_filer": first_notice["org_name"],
            "notice_date": notice_date,
            "notice_source": first_notice["source_label"],
            "notice_url": first_notice["source_url"],
            "different_name": renamed,
            "lead_days": (date.fromisoformat(notice_date) - date.fromisoformat(sec_date)).days,
        })
    rows.sort(key=lambda r: r["lead_days"])
    leads = [r["lead_days"] for r in rows]
    return {
        "n": len(rows),
        "sec_first": sum(d > 0 for d in leads),
        "different_name": sum(r["different_name"] for r in rows),
        "median_days": statistics.median(leads) if leads else None,
        "min_days": min(leads, default=None),
        "max_days": max(leads, default=None),
        "pairs": rows,
        "excluded": [{"company": c, "reason": why} for c, why in EXCLUDED],
        "dropped_needs_review": dropped,
    }


def render_sec_lead_time(d: dict, display_name) -> str:
    if not d["n"]:
        return ""

    def link(name: str, url: str) -> str:
        text = html.escape(display_name(name))
        if not url.startswith("https://"):
            return text
        return f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer">{text}</a>'

    body = "\n".join(
        f"<tr><td>{link(r['sec_filer'], r['sec_url'])}</td><td>{r['sec_date']}</td>"
        f"<td>{link(r['notice_filer'], r['notice_url'])}</td><td>{html.escape(r['notice_source'])}</td>"
        f"<td>{r['notice_date']}</td><td class=\"num\">{r['lead_days']}</td></tr>"
        for r in d["pairs"]
    )
    excluded = "; ".join(f"{html.escape(e['company'])} ({html.escape(e['reason'])})" for e in d["excluded"])
    return (
        '    <section class="insights-section" id="sec-lead-time">\n'
        "      <h2>4. SEC 8-K Date vs First State or HHS Notice (Hand-Reviewed Incidents)</h2>\n"
        f"      <p>We reviewed incidents that appear both as an SEC Form 8-K Item 1.05 filing and as a notice in the state AG or HHS portals we index. In <strong>{d['sec_first']} of {d['n']}</strong> the 8-K came first, by a median of <strong>{d['median_days']:g} days</strong> (range {d['min_days']}–{d['max_days']}). In <strong>{d['different_name']}</strong> the notice was filed under a different company name from the 8-K, so an exact-name search for the SEC filer misses it.</p>\n"
        '      <div class="callout-note">Limits: Item 1.05 applies to SEC-reporting companies only. &quot;First notice&quot; means the earliest in the CA, TX, WA, OR and DE Attorney General portals and HHS OCR; other states may have been notified sooner. The index starts in January 2024; First American&#x27;s January 2024 filing amends an 8-K from December 2023, so its gap is understated here. The two filings follow different legal triggers, so the gap does not show that any notice was late. This is the set we could match, not a random sample.</div>\n'
        '      <div class="table-wrap"><table><thead><tr><th>SEC Filer</th><th>8-K Filed</th><th>Notice Filed By</th><th>First Portal</th><th>Notice Date</th><th class="num">Days Between</th></tr></thead><tbody>\n'
        f"{body}\n      </tbody></table></div>\n"
        f"      <p class=\"muted\">Not counted: {excluded}.</p>\n"
        "    </section>\n"
    )


def main() -> None:
    from store import connect_db, query_active_filings

    db = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "breach_ledger.sqlite")
    conn = connect_db(db)
    try:
        d = compute_sec_lead_time(query_active_filings(conn))
    finally:
        conn.close()
    for r in d["pairs"]:
        print(f"{r['lead_days']:4d}d  {r['sec_date']} -> {r['notice_date']}  {r['sec_filer']} | {r['notice_filer']}")
    print(f"n={d['n']} 8-K first={d['sec_first']} median={d['median_days']} "
          f"range={d['min_days']}-{d['max_days']} different name={d['different_name']}")
    if d["dropped_needs_review"]:
        sys.exit(f"REVIEW NEEDED: {d['dropped_needs_review']}")


if __name__ == "__main__":
    main()
