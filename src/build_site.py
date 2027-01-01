"""Build the static BreachLedger web app, per-entity SEO pages, JSON API snapshots, and RSS 2.0 feed."""
from __future__ import annotations

import html
import json
import os
import re
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import format_datetime
from xml.sax.saxutils import escape

from models import compute_day_delta
from store import compute_stats, connect_db, query_active_filings

SITE_BASE_URL = "https://harbour-tools.github.io/breach-ledger"
PUBLIC_INDEX_LIMIT = 1000
ENTITY_PAGE_LIMIT = 600


def _rfc822(iso_date: str) -> str:
    try:
        dt = datetime.strptime(iso_date[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except Exception:
        dt = datetime.now(timezone.utc)
    return format_datetime(dt)


def build_rss_xml(filings: list[dict], base_url: str = SITE_BASE_URL, limit: int = 50) -> str:
    now_rfc = format_datetime(datetime.now(timezone.utc))
    items_xml = []
    for f in filings[:limit]:
        title = f"[{f['source_label']}] {f['org_name']}"
        parts = [f"Reported: {f['reported_date']}", f"Jurisdiction: {f['source_label']}"]
        if f.get("affected_total") is not None:
            parts.append(f"Disclosed total affected: {f['affected_total']:,}")
        elif f.get("affected_jurisdiction") is not None:
            parts.append(f"Jurisdiction affected: {f['affected_jurisdiction']:,}")
        if f.get("breach_cause"):
            parts.append(f"Filing detail: {f['breach_cause']}")
        if f.get("pii_types"):
            if f["source"] == "HHS_OCR":
                parts.append(f["pii_types"])
            else:
                parts.append(f"Disclosed data types: {f['pii_types']}")
        parts.append("Verbatim official public filing metadata.")
        desc = " | ".join(parts)
        link = f.get("source_url") or base_url
        guid = f"{base_url}/#filing-{f['filing_id']}"
        items_xml.append(
            "    <item>\n"
            f"      <title>{escape(title)}</title>\n"
            f"      <link>{escape(link)}</link>\n"
            f"      <guid isPermaLink=\"false\">{escape(guid)}</guid>\n"
            f"      <pubDate>{_rfc822(f['reported_date'])}</pubDate>\n"
            f"      <description>{escape(desc)}</description>\n"
            "    </item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        "    <title>BreachLedger — US Statutory Data Breach Filings</title>\n"
        f"    <link>{escape(base_url)}/</link>\n"
        f"    <atom:link href=\"{escape(base_url)}/feed.xml\" rel=\"self\" type=\"application/rss+xml\" />\n"
        "    <description>Daily normalized index of public US State Attorney General, SEC Form 8-K Item 1.05, and HHS OCR HIPAA breach filings.</description>\n"
        "    <language>en-us</language>\n"
        f"    <lastBuildDate>{now_rfc}</lastBuildDate>\n"
        + "\n".join(items_xml)
        + "\n  </channel>\n"
        "</rss>\n"
    )


def _portal_lag_days(f: dict) -> int | None:
    # TX_AG reported_date is the AG website publication date, not company notice date; omit lag to avoid misattribution.
    if f.get("source") == "TX_AG":
        return None
    return compute_day_delta(f.get("discovered_date", ""), f.get("reported_date", ""))


def compact_record(f: dict) -> dict:
    lag = _portal_lag_days(f)
    dwell = compute_day_delta(f["breach_start_date"], f["discovered_date"])
    return {
        "id": f["filing_id"],
        "s": f["source"],
        "sl": f["source_label"],
        "rid": f["source_record_id"],
        "org": f["org_name"],
        "ek": f["entity_key"],
        "rd": f["reported_date"],
        "bs": f["breach_start_date"],
        "be": f["breach_end_date"],
        "dd": f["discovered_date"],
        "lag": lag,
        "dw": dwell,
        "aj": f["affected_jurisdiction"],
        "at": f["affected_total"],
        "cause": f["breach_cause"],
        "pii": f["pii_types"],
        "ind": f["industry"],
        "city": f["city"],
        "st": f["state"],
        "url": f["source_url"],
        "nurl": f["notice_url"],
        "rbd": f["raw_breach_dates"],
    }


def _safe_slug(entity_key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", entity_key.lower())[:64]


def render_entity_page(entity_key: str, rows: list[dict], base_url: str) -> str:
    primary_name = rows[0]["org_name"]
    esc_name = html.escape(primary_name)
    sources = sorted({r["source_label"] for r in rows})
    esc_sources = html.escape(", ".join(sources))
    latest_date = max(r["reported_date"] for r in rows)
    rows_html = []
    for r in rows:
        aff = "—"
        if r["affected_total"] is not None and r["affected_total"] > 0:
            aff = f"{r['affected_total']:,} (total)"
        elif r["affected_jurisdiction"] is not None and r["affected_jurisdiction"] > 0:
            aff = f"{r['affected_jurisdiction']:,} (jurisdiction)"
        lag = _portal_lag_days(r)
        lag_note = f"Calculated: {lag}d (discovery → portal reported date)" if lag is not None else ""
        details = " · ".join(x for x in (r["breach_cause"], r["industry"], lag_note, r["pii_types"][:140]) if x) or (
            f"Breach date(s): {r['raw_breach_dates']}" if r["raw_breach_dates"] else "See official portal"
        )
        src_link = (
            f'<a href="{html.escape(r["source_url"])}" target="_blank" rel="noopener noreferrer">Official portal / filing ↗</a>'
            if r["source_url"].startswith("https://")
            else "—"
        )
        rows_html.append(
            "<tr>"
            f"<td class=\"mono\">{html.escape(r['reported_date'])}</td>"
            f"<td><span class=\"pill\">{html.escape(r['source_label'])}</span></td>"
            f"<td>{html.escape(r['org_name'])}</td>"
            f"<td class=\"num\">{html.escape(aff)}</td>"
            f"<td class=\"detail-sub\">{html.escape(details)}</td>"
            f"<td>{src_link}</td>"
            "</tr>"
        )
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        "  <meta charset=\"utf-8\" />\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        f"  <title>{esc_name} — Public US Data Breach Filings | BreachLedger</title>\n"
        f"  <meta name=\"description\" content=\"Verbatim public US statutory data breach filings mentioning {esc_name} across {esc_sources}. Latest reported date: {html.escape(latest_date)}.\" />\n"
        f"  <link rel=\"canonical\" href=\"{html.escape(base_url)}/entity/{_safe_slug(entity_key)}.html\" />\n"
        "  <link rel=\"stylesheet\" href=\"../styles.css\" />\n"
        "</head>\n<body>\n"
        "  <header class=\"site-header\"><div class=\"wrap header-inner\">\n"
        "    <div>\n"
        "      <div class=\"brand-row\"><span class=\"brand-mark\">BL</span><h1><a href=\"../index.html\">BreachLedger</a></h1></div>\n"
        f"      <p class=\"subtitle\">Verbatim public US statutory filings grouped by normalized name: <strong>{esc_name}</strong></p>\n"
        "    </div>\n"
        "    <nav class=\"header-links\"><a href=\"../index.html\" class=\"btn btn-ghost\">← Back to Search</a><a href=\"../feed.xml\" class=\"btn btn-ghost\">RSS Feed</a></nav>\n"
        "  </div></header>\n"
        "  <main class=\"wrap\" style=\"padding-top:20px;padding-bottom:32px;\">\n"
        f"    <p class=\"muted\" style=\"margin-bottom:12px;\">{len(rows)} public filing(s) across {len(sources)} jurisdiction(s): {esc_sources}. Latest reported date: {html.escape(latest_date)}.</p>\n"
        "    <section class=\"table-wrap\"><table><thead><tr>"
        "<th>Reported</th><th>Jurisdiction</th><th>Organization (Verbatim)</th><th class=\"num\">Affected</th><th>Disclosed Details</th><th>Source</th>"
        "</tr></thead><tbody>\n"
        + "\n".join(rows_html)
        + "\n</tbody></table></section>\n"
        "    <section class=\"methodology\" style=\"margin-top:20px;\">\n"
        "      <h3>Attribution &amp; Corrections</h3>\n"
        "      <p>Records on this page are reproduced verbatim from official public government portals and grouped only by strict legal-suffix normalization. If an official agency filing has been amended or withdrawn, open a <a href=\"https://github.com/harbour-tools/breach-ledger/issues/new?title=Correction+Request\" target=\"_blank\" rel=\"noopener noreferrer\">correction request</a> with the official agency URL.</p>\n"
        "    </section>\n"
        "  </main>\n</body>\n</html>\n"
    )


def build_site(
    db_path: str,
    templates_dir: str,
    out_dir: str,
    base_url: str = SITE_BASE_URL,
    checkout_pro_url: str = "",
) -> dict:
    conn = connect_db(db_path)
    try:
        filings = query_active_filings(conn)
        stats = compute_stats(conn)
    finally:
        conn.close()

    api_dir = os.path.join(out_dir, "api", "v1")
    entity_dir = os.path.join(out_dir, "entity")
    os.makedirs(api_dir, exist_ok=True)
    if os.path.exists(entity_dir):
        shutil.rmtree(entity_dir)
    os.makedirs(entity_dir, exist_ok=True)

    for fname in ("index.html", "styles.css", "app.js"):
        shutil.copyfile(os.path.join(templates_dir, fname), os.path.join(out_dir, fname))

    config = {
        "base_url": base_url,
        "checkout_pro_url": checkout_pro_url,
        "public_index_limit": PUBLIC_INDEX_LIMIT,
        "correction_url": "https://github.com/harbour-tools/breach-ledger/issues/new?title=Correction+Request",
    }
    with open(os.path.join(api_dir, "config.json"), "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)

    with open(os.path.join(api_dir, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=2)

    latest_payload = {
        "generated_utc": stats["generated_utc"],
        "count": min(len(filings), 100),
        "attribution": "Official US State Attorney General and SEC EDGAR public filings. Verbatim organization names.",
        "filings": [
            {k: v for k, v in row.items() if k not in ("first_seen_utc", "last_seen_utc", "active", "withdrawn_utc")}
            for row in filings[:100]
        ],
    }
    with open(os.path.join(api_dir, "latest.json"), "w", encoding="utf-8") as f:
        json.dump(latest_payload, f, separators=(",", ":"))

    # Generate static per-entity HTML pages (multi-source entities first, then newest)
    by_entity: dict[str, list[dict]] = defaultdict(list)
    for row in filings:
        ek = _safe_slug(row["entity_key"])
        if ek and ek != "unknown":
            by_entity[ek].append(row)
    ranked_entities = sorted(
        by_entity.items(),
        key=lambda kv: (len({r["source"] for r in kv[1]}), max(r["reported_date"] for r in kv[1]), len(kv[1])),
        reverse=True,
    )[:ENTITY_PAGE_LIMIT]

    entity_urls: list[tuple[str, str]] = []
    entity_slugs: list[str] = []
    dir_items: list[str] = []
    for ek, rows in ranked_entities:
        page_html = render_entity_page(ek, rows, base_url)
        with open(os.path.join(entity_dir, f"{ek}.html"), "w", encoding="utf-8") as f:
            f.write(page_html)
        lastmod = max(r["reported_date"] for r in rows)
        entity_urls.append((f"{base_url}/entity/{ek}.html", lastmod))
        entity_slugs.append(ek)
        src_list = ", ".join(sorted({r["source_label"] for r in rows}))
        dir_items.append(
            "<tr>"
            f"<td><a href=\"./entity/{ek}.html\">{html.escape(rows[0]['org_name'])}</a></td>"
            f"<td class=\"num\">{len(rows)}</td>"
            f"<td>{html.escape(src_list)}</td>"
            f"<td class=\"mono\">{html.escape(lastmod)}</td>"
            "</tr>"
        )

    # Generate crawlable entity directory page (entities.html)
    entities_html = (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        "  <meta charset=\"utf-8\" />\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        "  <title>Organization Directory — BreachLedger</title>\n"
        f"  <meta name=\"description\" content=\"Directory of {len(entity_slugs)} organizations with multi-jurisdiction or recent US statutory data breach filings.\" />\n"
        f"  <link rel=\"canonical\" href=\"{html.escape(base_url)}/entities.html\" />\n"
        "  <link rel=\"stylesheet\" href=\"./styles.css\" />\n"
        "</head>\n<body>\n"
        "  <header class=\"site-header\"><div class=\"wrap header-inner\">\n"
        "    <div>\n"
        "      <div class=\"brand-row\"><span class=\"brand-mark\">BL</span><h1><a href=\"./index.html\">BreachLedger</a></h1></div>\n"
        f"      <p class=\"subtitle\">Crawlable directory of {len(entity_slugs)} organizations grouped by strict legal-suffix normalization.</p>\n"
        "    </div>\n"
        "    <nav class=\"header-links\"><a href=\"./index.html\" class=\"btn btn-ghost\">← Search Index</a><a href=\"./feed.xml\" class=\"btn btn-ghost\">RSS Feed</a></nav>\n"
        "  </div></header>\n"
        "  <main class=\"wrap\" style=\"padding-top:20px;padding-bottom:32px;\">\n"
        "    <section class=\"table-wrap\"><table><thead><tr>"
        "<th>Organization (Verbatim Primary)</th><th class=\"num\">Filings</th><th>Jurisdictions</th><th>Latest</th>"
        "</tr></thead><tbody>\n"
        + "\n".join(dir_items)
        + "\n</tbody></table></section>\n"
        "  </main>\n</body>\n</html>\n"
    )
    with open(os.path.join(out_dir, "entities.html"), "w", encoding="utf-8") as f:
        f.write(entities_html)

    # Build compact full-database entity screening index (covers 100% of active entities across all 7 sources)
    entity_page_set = set(entity_slugs)
    screener_rows = []
    for ek, rows in sorted(
        by_entity.items(),
        key=lambda kv: (max(r["reported_date"] for r in kv[1]), len(kv[1])),
        reverse=True,
    ):
        srcs = sorted({r["source"] for r in rows})
        aff_vals = [
            (r["affected_total"] if (r["affected_total"] is not None and r["affected_total"] > 0) else r["affected_jurisdiction"])
            for r in rows
        ]
        aff_clean = [v for v in aff_vals if v is not None and v > 0]
        max_aff = max(aff_clean) if aff_clean else None
        screener_rows.append(
            [
                ek,
                rows[0]["org_name"],
                len(rows),
                ",".join(srcs),
                max(r["reported_date"] for r in rows),
                max_aff,
                1 if ek in entity_page_set else 0,
            ]
        )
    entity_index_payload = {
        "generated_utc": stats["generated_utc"],
        "total_entities": len(screener_rows),
        "total_filings": len(filings),
        "fields": ["ek", "org", "count", "sources", "latest", "max_affected", "has_page"],
        "entities": screener_rows,
    }
    with open(os.path.join(api_dir, "entity_index.json"), "w", encoding="utf-8") as f:
        json.dump(entity_index_payload, f, separators=(",", ":"))

    # Public browser index capped to recent PUBLIC_INDEX_LIMIT filings (fast + leaves full historical archive for Pro)
    public_slice = filings[:PUBLIC_INDEX_LIMIT]
    index_payload = {
        "generated_utc": stats["generated_utc"],
        "total_active_db": len(filings),
        "count": len(public_slice),
        "entity_pages": entity_slugs,
        "records": [compact_record(row) for row in public_slice],
    }
    with open(os.path.join(api_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index_payload, f, separators=(",", ":"))

    rss_xml = build_rss_xml(filings, base_url=base_url, limit=50)
    with open(os.path.join(out_dir, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(rss_xml)

    with open(os.path.join(out_dir, ".nojekyll"), "w", encoding="utf-8") as f:
        f.write("")
    with open(os.path.join(out_dir, "robots.txt"), "w", encoding="utf-8") as f:
        f.write(f"User-agent: *\nAllow: /\nSitemap: {base_url}/sitemap.xml\n")

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    url_nodes = [
        f"  <url><loc>{escape(base_url)}/</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq></url>",
        f"  <url><loc>{escape(base_url)}/entities.html</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq></url>",
        f"  <url><loc>{escape(base_url)}/feed.xml</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq></url>",
    ]
    for loc, lastmod in entity_urls:
        url_nodes.append(
            f"  <url><loc>{escape(loc)}</loc><lastmod>{escape(lastmod)}</lastmod><changefreq>weekly</changefreq></url>"
        )
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(url_nodes)
        + "\n</urlset>\n"
    )
    with open(os.path.join(out_dir, "sitemap.xml"), "w", encoding="utf-8") as f:
        f.write(sitemap)

    return {
        "out_dir": out_dir,
        "total_filings": len(filings),
        "public_index_count": len(public_slice),
        "entity_pages": len(entity_urls),
        "screener_entities": len(screener_rows),
        "index_bytes": os.path.getsize(os.path.join(api_dir, "index.json")),
        "entity_index_bytes": os.path.getsize(os.path.join(api_dir, "entity_index.json")),
        "rss_bytes": os.path.getsize(os.path.join(out_dir, "feed.xml")),
    }
