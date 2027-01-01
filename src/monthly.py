"""Monthly roundup pages: one static HTML page per calendar month of reported filings."""
from __future__ import annotations

import html
import re
from collections import Counter, defaultdict

# First month in which every tracked portal's ingest window is open (the TX AG portal window starts Sep 2025).
FIRST_FULL_COVERAGE_MONTH = "2025-09"
MIN_FILINGS_PER_MONTH = 20
TOP_LIMIT = 15
MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
ALERT_REQUEST_URL = "https://github.com/harbour-tools/breach-ledger/issues/new?template=hosted-alerts.yml"


def month_label(month: str) -> str:
    year, mm = month.split("-")
    return f"{MONTH_NAMES[int(mm) - 1]} {year}"


def display_name(org_name: str) -> str:
    """Shorten a verbatim agency name for titles and links only. Table cells keep the verbatim name."""
    name = re.sub(r"\s*\(CIK \d+\)", "", org_name)
    if name != org_name:  # SEC EDGAR style: "8X8 INC /DE/  (EGHT)  (CIK 0001023731)"
        name = re.sub(r"\s*\([A-Z0-9.,\- ]+\)\s*$", "", name)
        name = re.sub(r"\s*/[A-Z]{2,3}/?\s*$", "", name)
    name = re.sub(r"\s*\((?:revised|amended|updated|supplemental)[^)]*\)\s*$", "", name, flags=re.I)
    name = re.sub(r"\s+", " ", name).strip()
    return name or org_name


def eligible_months(filings: list[dict]) -> dict[str, list[dict]]:
    by_month: dict[str, list[dict]] = defaultdict(list)
    for f in filings:
        month = f["reported_date"][:7]
        if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month) and month >= FIRST_FULL_COVERAGE_MONTH:
            by_month[month].append(f)
    return {m: by_month[m] for m in sorted(by_month, reverse=True) if len(by_month[m]) >= MIN_FILINGS_PER_MONTH}


def largest_reported(rows: list[dict], slug_fn) -> list[dict]:
    """Largest agency-published total per normalized name. Jurisdiction-only counts are never used as totals."""
    best: dict[str, dict] = {}
    for r in rows:
        total = r["affected_total"]
        if not total or total <= 0:
            continue
        key = slug_fn(r["entity_key"]) or r["filing_id"]
        if key not in best or total > best[key]["affected_total"]:
            best[key] = r
    return sorted(best.values(), key=lambda r: (-r["affected_total"], r["org_name"]))[:TOP_LIMIT]


def _page(title: str, desc: str, canonical: str, subtitle: str, body: str) -> str:
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        "  <meta charset=\"utf-8\" />\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        f"  <title>{html.escape(title)}</title>\n"
        f"  <meta name=\"description\" content=\"{html.escape(desc)}\" />\n"
        f"  <link rel=\"canonical\" href=\"{html.escape(canonical)}\" />\n"
        "  <link rel=\"stylesheet\" href=\"../styles.css\" />\n"
        "</head>\n<body>\n"
        "  <header class=\"site-header\"><div class=\"wrap header-inner\">\n"
        "    <div>\n"
        "      <div class=\"brand-row\"><span class=\"brand-mark\">BL</span><h1><a href=\"../index.html\">BreachLedger</a></h1></div>\n"
        f"      <p class=\"subtitle\">{html.escape(subtitle)}</p>\n"
        "    </div>\n"
        "    <nav class=\"header-links\"><a href=\"../index.html\" class=\"btn btn-ghost\">Search</a>"
        "<a href=\"./index.html\" class=\"btn btn-ghost\">All months</a>"
        "<a href=\"../insights.html\" class=\"btn btn-ghost\">Benchmarks</a>"
        "<a href=\"../feed.xml\" class=\"btn btn-ghost\">RSS Feed</a></nav>\n"
        "  </div></header>\n"
        "  <main class=\"wrap\" style=\"padding-top:20px;padding-bottom:32px;\">\n"
        + body
        + "  </main>\n</body>\n</html>\n"
    )


def _name_cell(r: dict, page_slugs: set[str], slug_fn) -> str:
    slug = slug_fn(r["entity_key"])
    name = html.escape(r["org_name"])
    return f'<a href="../entity/{slug}.html">{name}</a>' if slug in page_slugs else name


def _source_cell(r: dict) -> str:
    for url, label in ((r["notice_url"], "Notice letter ↗"), (r["source_url"], "Official portal ↗")):
        if url.startswith("https://"):
            return f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer">{label}</a>'
    return "—"


def _counts_cell(r: dict) -> str:
    if r["affected_total"]:
        return f"{r['affected_total']:,} (total)"
    if r["affected_jurisdiction"]:
        return f"{r['affected_jurisdiction']:,} (jurisdiction)"
    return "—"


def render_month_page(
    month: str, rows: list[dict], all_sources: dict[str, str], page_slugs: set[str],
    slug_fn, base_url: str, generated_utc: str, prev_next: tuple[str | None, str | None],
) -> str:
    label = month_label(month)
    in_progress = generated_utc[:7] <= month
    names = len({slug_fn(r["entity_key"]) for r in rows})
    counts = Counter(r["source"] for r in rows)
    top = largest_reported(rows, slug_fn)
    missing = [lbl for src, lbl in sorted(all_sources.items()) if not counts.get(src)]

    parts = [f"    <h2>US data breach filings, {html.escape(label)}</h2>\n"]
    parts.append(
        f"    <p>{len(rows)} filings naming {names} organizations were reported in {html.escape(label)}"
        f"{' so far' if in_progress else ''} across the portals BreachLedger tracks. "
        "One incident is often filed in several states, so filings are not a count of separate breaches.</p>\n"
    )
    if missing:
        parts.append(
            f"    <p class=\"muted\">No filings dated {html.escape(label)} from: {html.escape(', '.join(missing))} "
            f"as of {html.escape(generated_utc[:10])}. Some agencies publish weeks after the report date, so these totals can rise.</p>\n"
        )
    parts.append("    <section class=\"table-wrap\" style=\"margin-bottom:20px;\"><table><thead><tr><th>Portal</th><th class=\"num\">Filings</th></tr></thead><tbody>\n")
    for src, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        parts.append(f"<tr><td>{html.escape(all_sources[src])}</td><td class=\"num\">{n}</td></tr>\n")
    parts.append("</tbody></table></section>\n")

    if top:
        parts.append(
            "    <h3>Largest totals reported</h3>\n"
            "    <p class=\"muted\">People affected, as the organization reported it to the agency. Includes only filings where the agency publishes an overall total. "
            "Organizations often revise these figures in later filings, and the breach itself may have happened months earlier.</p>\n"
            "    <section class=\"table-wrap\" style=\"margin-bottom:20px;\"><table><thead><tr><th>Organization</th><th class=\"num\">Reported total</th><th>Portal</th><th>Reported</th><th>Source</th></tr></thead><tbody>\n"
        )
        for r in top:
            parts.append(
                f"<tr><td>{_name_cell(r, page_slugs, slug_fn)}</td><td class=\"num\">{r['affected_total']:,}</td>"
                f"<td>{html.escape(r['source_label'])}</td><td class=\"mono\">{html.escape(r['reported_date'])}</td><td>{_source_cell(r)}</td></tr>\n"
            )
        parts.append("</tbody></table></section>\n")

    parts.append(
        f"    <h3>All {len(rows)} filings</h3>\n"
        "    <section class=\"table-wrap\"><table><thead><tr><th>Reported</th><th>Portal</th><th>Organization (Verbatim)</th><th class=\"num\">Affected</th><th>Source</th></tr></thead><tbody>\n"
    )
    for r in sorted(rows, key=lambda r: (r["reported_date"], r["org_name"]), reverse=True):
        parts.append(
            f"<tr><td class=\"mono\">{html.escape(r['reported_date'])}</td><td><span class=\"pill\">{html.escape(r['source_label'])}</span></td>"
            f"<td>{_name_cell(r, page_slugs, slug_fn)}</td><td class=\"num\">{_counts_cell(r)}</td><td>{_source_cell(r)}</td></tr>\n"
        )
    parts.append("</tbody></table></section>\n")

    prev_m, next_m = prev_next
    links = []
    if prev_m:
        links.append(f'<a href="./{prev_m}.html">← {month_label(prev_m)}</a>')
    if next_m:
        links.append(f'<a href="./{next_m}.html">{month_label(next_m)} →</a>')
    parts.append(f"    <p style=\"margin-top:20px;\">{' · '.join(links)}</p>\n" if links else "")
    parts.append(
        "    <p class=\"muted\">Names, dates and counts are copied from the official portals. Check the linked record before relying on one. "
        "Texas dates are when the AG published the notice. "
        f"To be told when a vendor you use appears in a new filing, <a href=\"{ALERT_REQUEST_URL}\" target=\"_blank\" rel=\"noopener noreferrer\">ask for hosted alerts</a>.</p>\n"
    )
    desc = f"{len(rows)} data breach filings from {label} on US state attorney general, SEC and HHS portals, with the largest reported totals and links to official records."
    return _page(
        f"Data Breaches Reported in {label}: {len(rows)} US Filings | BreachLedger",
        desc, f"{base_url}/months/{month}.html",
        f"Official US breach filings reported in {label}", "".join(parts),
    )


def render_months_index(months: dict[str, list[dict]], slug_fn, base_url: str) -> str:
    body = [
        "    <h2>US data breach filings by month</h2>\n"
        "    <p>Starts in September 2025, the first month covered by all seven tracked portals. Counts are filings, not separate incidents.</p>\n"
        "    <section class=\"table-wrap\"><table><thead><tr><th>Month</th><th class=\"num\">Filings</th><th class=\"num\">Organizations</th><th>Largest reported total</th></tr></thead><tbody>\n"
    ]
    for m, rows in months.items():
        top = largest_reported(rows, slug_fn)
        big = f"{html.escape(display_name(top[0]['org_name']))} ({top[0]['affected_total']:,})" if top else "—"
        body.append(
            f"<tr><td><a href=\"./{m}.html\">{month_label(m)}</a></td><td class=\"num\">{len(rows)}</td>"
            f"<td class=\"num\">{len({slug_fn(r['entity_key']) for r in rows})}</td><td>{big}</td></tr>\n"
        )
    body.append("</tbody></table></section>\n")
    return _page(
        "US Data Breach Filings by Month | BreachLedger",
        "Monthly lists of US data breach filings from five state attorneys general, the SEC and HHS, with reported totals and official links.",
        f"{base_url}/months/index.html", "Official US breach filings grouped by reported month", "".join(body),
    )
