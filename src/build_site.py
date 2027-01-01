"""Build the static BreachLedger web app, per-entity SEO pages, JSON API snapshots, and RSS 2.0 feed."""
from __future__ import annotations

import csv
import html
import json
import os
import re
import shutil
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from email.utils import format_datetime
from xml.sax.saxutils import escape

from models import compute_day_delta, extract_alias_keys
from monthly import ALERT_REQUEST_URL, display_name, eligible_months, render_month_page, render_months_index
from sec_lead_time import compute_sec_lead_time, render_sec_lead_time
from store import compute_stats, connect_db, query_active_filings

SITE_BASE_URL = "https://harbour-tools.github.io/breach-ledger"
PUBLIC_INDEX_LIMIT = 1000
GOOGLE_VERIFICATION_FILE = "google0e5a623b731886b6.html"
# An organization gets its own page if it filed with 2+ agencies or reported at least this many people affected.
ENTITY_PAGE_MIN_TOTAL = 50_000
ENTITY_PAGE_LIMIT = 2000

FILINGS_CSV_COLUMNS = [
    "filing_id",
    "source",
    "source_label",
    "source_record_id",
    "org_name",
    "entity_key",
    "reported_date",
    "breach_start_date",
    "breach_end_date",
    "discovered_date",
    "dwell_days",
    "discovery_to_report_days",
    "affected_total",
    "affected_jurisdiction",
    "breach_cause",
    "pii_types",
    "source_url",
    "notice_url",
    "entity_page_url",
]


def _csv_safe(val: object) -> str:
    """Guard spreadsheet formulas by prefixing cells starting with =, +, -, @, tab, or CR."""
    s = "" if val is None else str(val)
    if s and (s[0] in ("=", "+", "-", "@", "\t", "\r") or s.lstrip()[:1] in ("=", "+", "-", "@")):
        return "'" + s
    return s


def build_dataset_jsonld(filings: list[dict], stats: dict, base_url: str = SITE_BASE_URL) -> dict:
    dates = [r["reported_date"][:10] for r in filings if r.get("reported_date") and len(r["reported_date"]) >= 10]
    temporal = f"{min(dates)}/{max(dates)}" if dates else "2024-01-01/.."
    base = base_url.rstrip("/")
    return {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": "BreachLedger — US Statutory Data Breach Filings Index",
        "description": (
            f"Daily normalized index of {len(filings):,} active public US statutory data breach filings "
            "from 7 official federal and state portals: California, Texas, Washington, Oregon, and Delaware "
            "Attorneys General, SEC EDGAR Form 8-K Item 1.05, and HHS OCR HIPAA active-cases (500+ individuals). "
            "Organization names, dates, affected counts, and official source URLs are preserved verbatim. "
            "Known coverage limits: TX AG reflects the portal's active window starting Sep 2025 and publishes "
            "website publication dates rather than company notice dates (omitted from lag calculations); "
            "HHS OCR includes active-export cases only (archived resolved cases are excluded); "
            "CA, WA, OR, DE, and SEC cover filings from 2024 onward."
        ),
        "url": f"{base}/",
        "sameAs": "https://github.com/harbour-tools/breach-ledger",
        "license": "https://opensource.org/licenses/MIT",
        "isAccessibleForFree": True,
        "creator": {
            "@type": "Organization",
            "name": "Harbour Tools",
            "url": "https://github.com/harbour-tools",
        },
        "keywords": [
            "data breach",
            "US state attorney general",
            "SEC Form 8-K Item 1.05",
            "HHS OCR HIPAA",
            "statutory breach filings",
            "third-party risk management",
            "cybersecurity",
        ],
        "spatialCoverage": "United States",
        "temporalCoverage": temporal,
        "dateModified": stats.get("generated_utc") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "variableMeasured": [
            "organization_name",
            "jurisdiction",
            "reported_date",
            "breach_start_date",
            "discovered_date",
            "affected_individuals",
            "breach_cause",
            "pii_types",
            "official_source_url",
        ],
        "distribution": [
            {
                "@type": "DataDownload",
                "encodingFormat": "text/csv",
                "contentUrl": f"{base}/api/v1/filings.csv",
            },
            {
                "@type": "DataDownload",
                "encodingFormat": "application/json",
                "contentUrl": f"{base}/api/v1/entity_index.json",
            },
            {
                "@type": "DataDownload",
                "encodingFormat": "application/json",
                "contentUrl": f"{base}/api/v1/latest.json",
            },
            {
                "@type": "DataDownload",
                "encodingFormat": "application/json",
                "contentUrl": f"{base}/api/v1/benchmarks.json",
            },
            {
                "@type": "DataDownload",
                "encodingFormat": "application/rss+xml",
                "contentUrl": f"{base}/feed.xml",
            },
        ],
    }


def write_filings_csv(
    filings: list[dict],
    entity_page_set: set[str],
    out_path: str,
    base_url: str = SITE_BASE_URL,
) -> int:
    base = base_url.rstrip("/")
    with open(out_path, "w", encoding="utf-8", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow(FILINGS_CSV_COLUMNS)
        for row in filings:
            ek = _safe_slug(row.get("entity_key", ""))
            entity_url = f"{base}/entity/{ek}.html" if ek in entity_page_set else ""
            dwell = compute_day_delta(row.get("breach_start_date", ""), row.get("discovered_date", ""))
            lag = _portal_lag_days(row)
            values = [
                row.get("filing_id", ""),
                row.get("source", ""),
                row.get("source_label", ""),
                row.get("source_record_id", ""),
                row.get("org_name", ""),
                row.get("entity_key", ""),
                row.get("reported_date", ""),
                row.get("breach_start_date", ""),
                row.get("breach_end_date", ""),
                row.get("discovered_date", ""),
                "" if dwell is None else dwell,
                "" if lag is None else lag,
                "" if row.get("affected_total") is None else row.get("affected_total"),
                "" if row.get("affected_jurisdiction") is None else row.get("affected_jurisdiction"),
                row.get("breach_cause", ""),
                row.get("pii_types", ""),
                row.get("source_url", ""),
                row.get("notice_url", ""),
                entity_url,
            ]
            writer.writerow([_csv_safe(v) for v in values])
    return len(filings)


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


def _percentile(sorted_vals: list[int], q: float) -> int | None:
    if not sorted_vals:
        return None
    idx = int(q * (len(sorted_vals) - 1))
    return sorted_vals[idx]


def compute_benchmarks(filings: list[dict], stats: dict, entity_page_set: set[str]) -> dict:
    """Compute transparent empirical disclosure benchmarks from active filings."""
    lag_sources = ("WA_AG", "OR_AG", "DE_AG")
    lag_by_source: dict[str, dict] = {}
    all_lags: list[int] = []
    total_lag_excluded = 0
    total_dwell_excluded = 0
    paired_dwell: list[int] = []
    paired_lag: list[int] = []

    for src in lag_sources:
        lags: list[int] = []
        dwells: list[int] = []
        excluded = 0
        dwell_excluded = 0
        for f in filings:
            if f["source"] != src:
                continue
            lag_val: int | None = None
            dwell_val: int | None = None
            if f.get("discovered_date") and f.get("reported_date"):
                d = compute_day_delta(f["discovered_date"], f["reported_date"])
                if d is not None and 0 <= d <= 1500:
                    lag_val = d
                    lags.append(d)
                    all_lags.append(d)
                else:
                    excluded += 1
                    total_lag_excluded += 1
            if f.get("breach_start_date") and f.get("discovered_date"):
                dw = compute_day_delta(f["breach_start_date"], f["discovered_date"])
                if dw is not None and 0 <= dw <= 2000:
                    dwell_val = dw
                    dwells.append(dw)
                else:
                    dwell_excluded += 1
                    total_dwell_excluded += 1
            if lag_val is not None and dwell_val is not None:
                paired_dwell.append(dwell_val)
                paired_lag.append(lag_val)
        lags_s = sorted(lags)
        lag_by_source[src] = {
            "n": len(lags),
            "excluded": excluded,
            "median_days": round(statistics.median(lags), 1) if lags else None,
            "p75_days": _percentile(lags_s, 0.75),
            "p90_days": _percentile(lags_s, 0.90),
            "over_90d": sum(1 for x in lags if x > 90),
            "over_180d": sum(1 for x in lags if x > 180),
            "dwell_n": len(dwells),
            "dwell_excluded": dwell_excluded,
            "dwell_median_days": round(statistics.median(dwells), 1) if dwells else None,
        }

    all_lags_s = sorted(all_lags)
    over_90d = sum(1 for x in all_lags if x > 90)
    over_180d = sum(1 for x in all_lags if x > 180)
    disclosure_lag = {
        "unit": "statutory_filings",
        "unit_note": "Filing-level counts (not deduplicated incidents): a multi-state breach filed in WA, OR, and DE is counted once per portal filing.",
        "sources_included": list(lag_sources),
        "excluded_portals_note": "TX_AG is excluded because its portal date reflects AG website publication date rather than company notice date. CA_AG, SEC_8K_105, and HHS_OCR do not expose structured discovery dates in their bulk feeds.",
        "n": len(all_lags),
        "excluded_outliers_or_invalid": total_lag_excluded,
        "dwell_excluded_outliers_or_invalid": total_dwell_excluded,
        "median_days": round(statistics.median(all_lags), 1) if all_lags else None,
        "p75_days": _percentile(all_lags_s, 0.75),
        "p90_days": _percentile(all_lags_s, 0.90),
        "over_90d": over_90d,
        "over_90d_pct": round(100.0 * over_90d / len(all_lags), 1) if all_lags else None,
        "over_180d": over_180d,
        "over_180d_pct": round(100.0 * over_180d / len(all_lags), 1) if all_lags else None,
        "by_source": lag_by_source,
    }

    lag_gt_dwell = sum(1 for l_val, d_val in zip(paired_lag, paired_dwell) if l_val > d_val)
    paired_dwell_vs_lag = {
        "scope_note": "Strict paired filing-level sample across WA_AG, OR_AG, and DE_AG containing only filings with valid breach start (0–2,000d dwell), discovery, and portal reported dates (0–1,500d lag) on the exact same record.",
        "n": len(paired_lag),
        "dwell_excluded_outliers_or_invalid": total_dwell_excluded,
        "median_dwell_days": round(statistics.median(paired_dwell), 1) if paired_dwell else None,
        "median_lag_days": round(statistics.median(paired_lag), 1) if paired_lag else None,
        "lag_exceeds_dwell_count": lag_gt_dwell,
        "lag_exceeds_dwell_pct": round(100.0 * lag_gt_dwell / len(paired_lag), 1) if paired_lag else None,
    }

    # HHS OCR HIPAA Business Associate breakdown scoped to the latest HHS export snapshot (avoids stale archived statuses)
    hhs_all = [f for f in filings if f["source"] == "HHS_OCR" and f.get("affected_total") is not None]
    latest_hhs_seen = max((f.get("last_seen_utc") or "" for f in hhs_all), default="")
    # Keep rows seen in the latest HHS ingest window (same ISO date/hour prefix, or exact timestamp)
    hhs_current = [f for f in hhs_all if (not latest_hhs_seen or (f.get("last_seen_utc") or "")[:16] == latest_hhs_seen[:16])]
    hhs_ba_rows = [f for f in hhs_current if "Business Associate" in (f.get("breach_cause") or "")]
    hhs_no_ba_rows = [f for f in hhs_current if "Business Associate" not in (f.get("breach_cause") or "")]
    ba_vals = [int(f["affected_total"]) for f in hhs_ba_rows]
    no_ba_vals = [int(f["affected_total"]) for f in hhs_no_ba_rows]
    ba_sum = sum(ba_vals)
    no_ba_sum = sum(no_ba_vals)
    hhs_tot_cases = len(ba_vals) + len(no_ba_vals)
    hhs_tot_aff = ba_sum + no_ba_sum
    top_ba = max(hhs_ba_rows, key=lambda r: int(r["affected_total"])) if hhs_ba_rows else None
    top_ba_aff = int(top_ba["affected_total"]) if top_ba else 0
    ba_sum_excl_top = ba_sum - top_ba_aff
    hhs_tot_excl_top = hhs_tot_aff - top_ba_aff
    hhs_ba = {
        "scope_note": "Scoped strictly to filings present in the latest HHS OCR HIPAA active-cases export (500+ individuals, 2024+); excludes resolved HHS archive cases. Affected totals are filing-level headcounts, not deduplicated unique individuals.",
        "snapshot_utc": latest_hhs_seen,
        "total_cases": hhs_tot_cases,
        "ba_cases": len(ba_vals),
        "no_ba_cases": len(no_ba_vals),
        "ba_case_pct": round(100.0 * len(ba_vals) / hhs_tot_cases, 1) if hhs_tot_cases else None,
        "ba_median_affected": round(statistics.median(ba_vals), 1) if ba_vals else None,
        "no_ba_median_affected": round(statistics.median(no_ba_vals), 1) if no_ba_vals else None,
        "ba_total_affected": ba_sum,
        "no_ba_total_affected": no_ba_sum,
        "ba_affected_share_pct": round(100.0 * ba_sum / hhs_tot_aff, 1) if hhs_tot_aff else None,
        "top_ba_org": top_ba["org_name"] if top_ba else "",
        "top_ba_affected": top_ba_aff if top_ba else None,
        "ba_affected_share_excl_top_pct": (
            round(100.0 * ba_sum_excl_top / hhs_tot_excl_top, 1) if hhs_tot_excl_top > 0 else None
        ),
    }

    # Date span derived strictly from indexed filings
    all_dates = [f["reported_date"] for f in filings if f.get("reported_date")]
    min_year = min(all_dates)[:4] if all_dates else "2024"
    max_year = max(all_dates)[:4] if all_dates else min_year

    # Portal coverage & SEC overlap
    sec_keys = {f["entity_key"] for f in filings if f["source"] == "SEC_8K_105" and f.get("entity_key")}
    non_sec_keys = {f["entity_key"] for f in filings if f["source"] != "SEC_8K_105" and f.get("entity_key")}
    monthly_counter: Counter[str] = Counter()
    by_entity: dict[str, list[dict]] = defaultdict(list)
    for f in filings:
        rd = (f.get("reported_date") or "")[:7]
        if len(rd) == 7 and rd[4] == "-":
            monthly_counter[rd] += 1
        ek = _safe_slug(f["entity_key"])
        if ek and ek != "unknown":
            by_entity[ek].append(f)

    monthly_filings = [
        {"month": m, "count": monthly_counter[m]}
        for m in sorted(monthly_counter.keys(), reverse=True)[:18]
    ]

    top_multi = []
    for ek, rows in sorted(
        by_entity.items(),
        key=lambda kv: (len({r["source"] for r in kv[1]}), len(kv[1]), max(r["reported_date"] for r in kv[1])),
        reverse=True,
    )[:15]:
        srcs = sorted({r["source"] for r in rows})
        aff_clean = [
            int(v)
            for v in (
                (r["affected_total"] if (r["affected_total"] is not None and r["affected_total"] > 0) else r["affected_jurisdiction"])
                for r in rows
            )
            if v is not None and v > 0
        ]
        top_multi.append(
            {
                "entity_key": ek,
                "org_name": rows[0]["org_name"],
                "source_count": len(srcs),
                "sources": srcs,
                "filings_count": len(rows),
                "latest_date": max(r["reported_date"] for r in rows),
                "max_affected": max(aff_clean) if aff_clean else None,
                "has_page": ek in entity_page_set,
            }
        )

    return {
        "generated_utc": stats["generated_utc"],
        "date_span": f"{min_year}–{max_year}" if min_year != max_year else min_year,
        "total_active_filings": stats["total_filings"],
        "unique_normalized_keys": stats["unique_entities"],
        "multi_source_keys": stats["multi_source_entities"],
        "normalization_caveat": "Entity counts use strict legal-suffix normalization only (no probabilistic fuzzy merging), so DBA names and subsidiaries are counted separately.",
        "disclosure_lag": disclosure_lag,
        "paired_dwell_vs_lag": paired_dwell_vs_lag,
        "hhs_business_associate": hhs_ba,
        "sec_overlap": {
            "sec_unique_keys": len(sec_keys),
            "non_sec_unique_keys": len(non_sec_keys),
            "overlap_keys": len(sec_keys & non_sec_keys),
        },
        "sec_lead_time": compute_sec_lead_time(filings),
        "sources": stats.get("sources", []),
        "monthly_filings": monthly_filings,
        "top_multi_jurisdiction": top_multi,
    }


def render_insights_page(bm: dict, base_url: str) -> str:
    lag = bm["disclosure_lag"]
    paired = bm["paired_dwell_vs_lag"]
    hhs = bm["hhs_business_associate"]
    sec = bm["sec_overlap"]

    def _fnum(v: int | float | None, suffix: str = "") -> str:
        if v is None:
            return "—"
        if isinstance(v, float) and v.is_integer():
            return f"{int(v):,}{suffix}"
        if isinstance(v, float):
            return f"{v:,.1f}{suffix}"
        return f"{v:,}{suffix}"

    src_labels = {"WA_AG": "Washington AG", "OR_AG": "Oregon AG", "DE_AG": "Delaware AG"}
    lag_rows = []
    for code in ("WA_AG", "OR_AG", "DE_AG"):
        d = lag["by_source"].get(code) or {}
        lag_rows.append(
            "<tr>"
            f"<td><span class=\"pill\">{html.escape(src_labels[code])}</span></td>"
            f"<td class=\"num\">{_fnum(d.get('n'))}</td>"
            f"<td class=\"num\">{_fnum(d.get('median_days'), 'd')}</td>"
            f"<td class=\"num\">{_fnum(d.get('p75_days'), 'd')}</td>"
            f"<td class=\"num\">{_fnum(d.get('p90_days'), 'd')}</td>"
            f"<td class=\"num\">{_fnum(d.get('over_90d'))}</td>"
            f"<td class=\"num\">{_fnum(d.get('over_180d'))}</td>"
            f"<td class=\"num\">{_fnum(d.get('dwell_median_days'), 'd')}</td>"
            "</tr>"
        )

    max_mo = max((m["count"] for m in bm["monthly_filings"]), default=1) or 1
    month_bars = []
    for m in bm["monthly_filings"]:
        pct = max(2, int(round(100.0 * m["count"] / max_mo)))
        month_bars.append(
            "<div class=\"bar-row\">"
            f"<span class=\"mono\">{html.escape(m['month'])}</span>"
            f"<div class=\"bar-track\"><div class=\"bar-fill\" style=\"width:{pct}%\"></div></div>"
            f"<span class=\"num\">{m['count']:,}</span>"
            "</div>"
        )

    multi_rows = []
    for row in bm["top_multi_jurisdiction"]:
        org_cell = (
            f"<a href=\"./entity/{html.escape(row['entity_key'])}.html\">{html.escape(row['org_name'])}</a>"
            if row["has_page"]
            else html.escape(row["org_name"])
        )
        multi_rows.append(
            "<tr>"
            f"<td class=\"org-name\">{org_cell}</td>"
            f"<td class=\"num\">{row['source_count']}</td>"
            f"<td>{html.escape(', '.join(row['sources']))}</td>"
            f"<td class=\"num\">{row['filings_count']}</td>"
            f"<td class=\"mono\">{html.escape(row['latest_date'])}</td>"
            f"<td class=\"num\">{_fnum(row['max_affected'])}</td>"
            "</tr>"
        )

    top_ba_note = ""
    if hhs.get("top_ba_org") and hhs.get("top_ba_affected"):
        top_ba_note = (
            f" Note: one large vendor filing ({html.escape(hhs['top_ba_org'])}, "
            f"{hhs['top_ba_affected']:,} individuals) heavily skews total headcount. "
            f"Excluding that single filing, Business Associates still account for "
            f"<strong>{_fnum(hhs.get('ba_affected_share_excl_top_pct'), '%')}</strong> of affected individuals "
            f"(vs <strong>{_fnum(hhs.get('ba_affected_share_pct'), '%')}</strong> overall) across "
            f"<strong>{_fnum(hhs.get('ba_case_pct'), '%')}</strong> of active HHS cases."
        )

    date_span = bm.get("date_span") or "2024–2026"
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        "  <meta charset=\"utf-8\" />\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        f"  <title>US Statutory Data Breach Benchmarks ({html.escape(date_span)}) | BreachLedger</title>\n"
        "  <meta name=\"description\" content=\"Filing-level benchmarks on US statutory data breach disclosure lag, breach dwell time, HHS HIPAA Business Associate flags, and multi-portal filing coverage.\" />\n"
        f"  <link rel=\"canonical\" href=\"{html.escape(base_url)}/insights.html\" />\n"
        "  <link rel=\"stylesheet\" href=\"./styles.css\" />\n"
        "</head>\n<body>\n"
        "  <header class=\"site-header\"><div class=\"wrap header-inner\">\n"
        "    <div>\n"
        "      <div class=\"brand-row\"><span class=\"brand-mark\">BL</span><h1><a href=\"./index.html\">BreachLedger</a></h1><span class=\"badge\">Disclosure Benchmarks</span></div>\n"
        f"      <p class=\"subtitle\">Auto-computed filing-level metrics across {bm['total_active_filings']:,} indexed US statutory filings ({html.escape(date_span)}) from 7 official federal &amp; state portals. Machine-readable JSON: <a href=\"./api/v1/benchmarks.json\">benchmarks.json</a>.</p>\n"
        "    </div>\n"
        "    <nav class=\"header-links\">\n"
        "      <a href=\"./index.html\" class=\"btn btn-primary\">Vendor Screener &amp; Search</a>\n"
        "      <a href=\"./entities.html\" class=\"btn btn-ghost\">Organization Directory</a>\n"
        "      <a href=\"./api/v1/benchmarks.json\" class=\"btn btn-ghost\">Benchmarks JSON</a>\n"
        "      <a href=\"./feed.xml\" class=\"btn btn-ghost\">RSS Feed</a>\n"
        "    </nav>\n"
        "  </div></header>\n"
        "  <main class=\"wrap\" style=\"padding-top:16px;padding-bottom:32px;\">\n"
        "    <section class=\"stats-grid\" aria-label=\"Headline benchmark metrics\">\n"
        f"      <div class=\"stat-card\"><div class=\"stat-label\">Median Discovery → AG Filing Lag</div><div class=\"stat-value\">{_fnum(lag.get('median_days'), ' days')}</div><div class=\"muted\">n={lag['n']:,} filings (WA, OR, DE AGs)</div></div>\n"
        f"      <div class=\"stat-card\"><div class=\"stat-label\">Filings Over 90 Days Post-Discovery</div><div class=\"stat-value\">{_fnum(lag.get('over_90d_pct'), '%')}</div><div class=\"muted\">{lag['over_90d']:,} filings (&gt;180d: {_fnum(lag.get('over_180d_pct'), '%')})</div></div>\n"
        f"      <div class=\"stat-card\"><div class=\"stat-label\">Lag Exceeded Dwell Time (Paired)</div><div class=\"stat-value\">{_fnum(paired.get('lag_exceeds_dwell_pct'), '%')}</div><div class=\"muted\">n={paired['n']:,} same-filing pairs</div></div>\n"
        f"      <div class=\"stat-card\"><div class=\"stat-label\">HHS BA Share (Excl. Top Outlier)</div><div class=\"stat-value\">{_fnum(hhs.get('ba_affected_share_excl_top_pct'), '%')}</div><div class=\"muted\">From {_fnum(hhs.get('ba_case_pct'), '%')} of current HHS snapshot</div></div>\n"
        "    </section>\n"
        "    <section class=\"insights-section\">\n"
        "      <h2>1. Discovery-to-Filing Disclosure Lag &amp; Paired Dwell Time (Filing-Level)</h2>\n"
        f"      <p>Across <strong>{lag['n']:,}</strong> statutory filings with valid official discovery and portal-reported dates (Washington, Oregon, and Delaware AGs; {lag['excluded_outliers_or_invalid']} invalid or &gt;1,500-day lag records and {lag['dwell_excluded_outliers_or_invalid']} invalid or &gt;2,000-day dwell records excluded), the median interval from discovery to state AG filing is <strong>{_fnum(lag.get('median_days'), ' days')}</strong> and the 90th percentile is <strong>{_fnum(lag.get('p90_days'), ' days')}</strong>.</p>\n"
        f"      <p>Restricting strictly to the <strong>{paired['n']:,}</strong> filings that disclose all three dates (breach start, discovery, and portal reported) on the exact same record, median dwell time (start → discovery) is <strong>{_fnum(paired.get('median_dwell_days'), ' days')}</strong> vs a median reporting interval (discovery → AG filing) of <strong>{_fnum(paired.get('median_lag_days'), ' days')}</strong>. In <strong>{_fnum(paired.get('lag_exceeds_dwell_pct'), '%')}</strong> ({paired['lag_exceeds_dwell_count']:,}/{paired['n']:,}) of paired filings, the post-discovery filing interval exceeded dwell time.</p>\n"
        f"      <div class=\"callout-note\">{html.escape(lag['unit_note'])} {html.escape(lag['excluded_portals_note'])}</div>\n"
        "      <div class=\"table-wrap\"><table><thead><tr>"
        "<th>Portal</th><th class=\"num\">Filings (n)</th><th class=\"num\">Median Lag</th><th class=\"num\">75th Pct</th><th class=\"num\">90th Pct</th><th class=\"num\">&gt;90 Days</th><th class=\"num\">&gt;180 Days</th><th class=\"num\">Median Dwell</th>"
        "</tr></thead><tbody>\n"
        + "\n".join(lag_rows)
        + "\n      </tbody></table></div>\n"
        "    </section>\n"
        "    <section class=\"insights-section\">\n"
        "      <h2>2. Business Associate Flag Breakdown (HHS OCR HIPAA Reports)</h2>\n"
        f"      <p>In the latest HHS OCR HIPAA active-cases snapshot (<strong>{hhs['total_cases']:,}</strong> reports affecting 500+ individuals), <strong>{hhs['ba_cases']:,} ({_fnum(hhs.get('ba_case_pct'), '%')})</strong> carry a Business Associate flag, compared with <strong>{hhs['no_ba_cases']:,}</strong> filings without a Business Associate flag. Reports with a Business Associate flag show a higher median reported count (<strong>{_fnum(hhs.get('ba_median_affected'))}</strong> vs <strong>{_fnum(hhs.get('no_ba_median_affected'))}</strong>) and represent <strong>{hhs['ba_total_affected']:,}</strong> of <strong>{hhs['ba_total_affected'] + hhs['no_ba_total_affected']:,}</strong> filing-level affected headcounts ({_fnum(hhs.get('ba_affected_share_pct'), '%')}).{top_ba_note}</p>\n"
        f"      <div class=\"callout-note\">{html.escape(hhs['scope_note'])}</div>\n"
        "    </section>\n"
        "    <section class=\"insights-section\">\n"
        "      <h2>3. Multi-Portal Coverage &amp; SEC Form 8-K Blind Spot</h2>\n"
        f"      <p>Monitoring SEC Form 8-K Item 1.05 alone covers <strong>{sec['sec_unique_keys']:,}</strong> strictly normalized public-company keys (only <strong>{sec['overlap_keys']:,}</strong> of which also appear under the same normalized key in the 6 State AG &amp; HHS portals), compared with <strong>{sec['non_sec_unique_keys']:,}</strong> normalized keys across State AGs and HHS OCR. Private SaaS vendors, healthcare business associates, law firms, and regional suppliers rarely file Form 8-K.</p>\n"
        f"      <div class=\"callout-note\">{html.escape(bm['normalization_caveat'])}</div>\n"
        "      <h3>Top Multi-Jurisdiction Organizations (Strictly Normalized)</h3>\n"
        "      <div class=\"table-wrap\"><table><thead><tr>"
        "<th>Organization (Verbatim Primary)</th><th class=\"num\">Portals</th><th>Jurisdictions</th><th class=\"num\">Filings</th><th>Latest</th><th class=\"num\">Max Disclosed Affected</th>"
        "</tr></thead><tbody>\n"
        + "\n".join(multi_rows)
        + "\n      </tbody></table></div>\n"
        "    </section>\n"
        + render_sec_lead_time(bm["sec_lead_time"], display_name)
        + "    <section class=\"insights-section\">\n"
        "      <h2>5. Monthly Filing Volume (Latest 18 Months Across 7 Portals)</h2>\n"
        "      <p>Note: Texas AG's active published portal window begins September 2025, which increases monthly totals from 2025-09 onward.</p>\n"
        "      <div class=\"bar-list\">\n"
        + "\n".join(month_bars)
        + "\n      </div>\n"
        "    </section>\n"
        "  </main>\n"
        "  <footer class=\"site-footer\"><div class=\"wrap footer-inner\">\n"
        "    <span>Built by <a href=\"https://github.com/harbour-tools\" target=\"_blank\" rel=\"noopener noreferrer\">Harbour Tools</a> · <a href=\"./index.html\">Search &amp; Vendor Screener</a> · <a href=\"https://github.com/harbour-tools/breach-ledger\" target=\"_blank\" rel=\"noopener noreferrer\">GitHub (MIT)</a></span>\n"
        f"    <span class=\"muted\">Generated {html.escape(bm['generated_utc'])}</span>\n"
        "  </div></footer>\n"
        "</body>\n</html>\n"
    )


def render_entity_page(entity_key: str, rows: list[dict], base_url: str) -> str:
    primary_name = rows[0]["org_name"]
    esc_name = html.escape(display_name(primary_name))
    sources = sorted({r["source_label"] for r in rows})
    esc_sources = html.escape(", ".join(sources))
    title_sources = esc_sources if len(sources) <= 3 else f"{len(sources)} US agencies"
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
        f"  <title>{esc_name} Data Breach Filings ({title_sources}) | BreachLedger</title>\n"
        f"  <meta name=\"description\" content=\"{len(rows)} official US data breach filing(s) naming {esc_name}: {esc_sources}. Reported dates, affected counts and links to the agency records. Latest: {html.escape(latest_date)}.\" />\n"
        f"  <link rel=\"canonical\" href=\"{html.escape(base_url)}/entity/{_safe_slug(entity_key)}.html\" />\n"
        "  <link rel=\"stylesheet\" href=\"../styles.css\" />\n"
        "</head>\n<body>\n"
        "  <header class=\"site-header\"><div class=\"wrap header-inner\">\n"
        "    <div>\n"
        "      <div class=\"brand-row\"><span class=\"brand-mark\">BL</span><h1><a href=\"../index.html\">BreachLedger</a></h1></div>\n"
        f"      <p class=\"subtitle\">Verbatim public US statutory filings grouped by normalized name: <strong>{esc_name}</strong></p>\n"
        "    </div>\n"
        "    <nav class=\"header-links\"><a href=\"../index.html\" class=\"btn btn-ghost\">← Back to Search</a><a href=\"../insights.html\" class=\"btn btn-ghost\">Benchmarks</a><a href=\"../feed.xml\" class=\"btn btn-ghost\">RSS Feed</a></nav>\n"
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
        f"      <p>Need to know when a vendor appears in a new filing? <a href=\"{ALERT_REQUEST_URL}?from=entity\" target=\"_blank\" rel=\"noopener noreferrer\">Ask for hosted alerts</a> or browse <a href=\"../months/index.html\">filings by month</a>.</p>\n"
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

    # google*.html proves site ownership to Search Console; Google re-checks it, so it must stay published
    for fname in ("styles.css", "app.js", GOOGLE_VERIFICATION_FILE):
        shutil.copyfile(os.path.join(templates_dir, fname), os.path.join(out_dir, fname))

    dataset_ld = build_dataset_jsonld(filings, stats, base_url=base_url)
    dataset_ld_str = json.dumps(dataset_ld, ensure_ascii=False, indent=2).replace("</", "<\\/")
    index_tpl_path = os.path.join(templates_dir, "index.html")
    with open(index_tpl_path, encoding="utf-8") as f:
        index_html = f.read()
    canonical_tag = f'<link rel="canonical" href="{html.escape(base_url.rstrip("/"))}/" />'
    ld_tag = f'<script type="application/ld+json">\n{dataset_ld_str}\n  </script>'
    if "<!-- DATASET_METADATA -->" in index_html:
        index_html = index_html.replace("<!-- DATASET_METADATA -->", f"{canonical_tag}\n  {ld_tag}", 1)
    else:
        index_html = index_html.replace("</head>", f"  {canonical_tag}\n  {ld_tag}\n</head>", 1)
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(index_html)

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
    page_worthy = {
        ek: rows
        for ek, rows in by_entity.items()
        if len({r["source"] for r in rows}) > 1
        or max((r["affected_total"] or 0) for r in rows) >= ENTITY_PAGE_MIN_TOTAL
    }
    ranked_entities = sorted(
        page_worthy.items(),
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
        f"  <meta name=\"description\" content=\"Directory of {len(entity_slugs)} organizations with multi-jurisdiction or large US statutory data breach filings.\" />\n"
        f"  <link rel=\"canonical\" href=\"{html.escape(base_url)}/entities.html\" />\n"
        "  <link rel=\"stylesheet\" href=\"./styles.css\" />\n"
        "</head>\n<body>\n"
        "  <header class=\"site-header\"><div class=\"wrap header-inner\">\n"
        "    <div>\n"
        "      <div class=\"brand-row\"><span class=\"brand-mark\">BL</span><h1><a href=\"./index.html\">BreachLedger</a></h1></div>\n"
        f"      <p class=\"subtitle\">Crawlable directory of {len(entity_slugs)} organizations grouped by strict legal-suffix normalization.</p>\n"
        "    </div>\n"
        "    <nav class=\"header-links\"><a href=\"./index.html\" class=\"btn btn-ghost\">← Search Index</a><a href=\"./insights.html\" class=\"btn btn-ghost\">Benchmarks</a><a href=\"./feed.xml\" class=\"btn btn-ghost\">RSS Feed</a></nav>\n"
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
    benchmarks = compute_benchmarks(filings, stats, entity_page_set)
    dropped = benchmarks["sec_lead_time"]["dropped_needs_review"]
    if dropped:
        print(f"WARNING: {len(dropped)} SEC lead-time pair(s) dropped; run src/sec_lead_time.py to review")
    with open(os.path.join(api_dir, "benchmarks.json"), "w", encoding="utf-8") as f:
        json.dump(benchmarks, f, indent=2)
    with open(os.path.join(out_dir, "insights.html"), "w", encoding="utf-8") as f:
        f.write(render_insights_page(benchmarks, base_url))

    # Monthly roundup pages
    months_dir = os.path.join(out_dir, "months")
    if os.path.exists(months_dir):
        shutil.rmtree(months_dir)
    os.makedirs(months_dir)
    months = eligible_months(filings)
    source_labels = {r["source"]: r["source_label"] for r in filings}
    ordered = list(months)  # newest first
    for i, month in enumerate(ordered):
        prev_next = (ordered[i + 1] if i + 1 < len(ordered) else None, ordered[i - 1] if i else None)
        with open(os.path.join(months_dir, f"{month}.html"), "w", encoding="utf-8") as f:
            f.write(
                render_month_page(
                    month, months[month], source_labels, entity_page_set, _safe_slug, base_url, stats["generated_utc"], prev_next
                )
            )
    with open(os.path.join(months_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(render_months_index(months, _safe_slug, base_url))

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
        alias_set: set[str] = set()
        for r in rows:
            alias_set.update(extract_alias_keys(r["org_name"], ek))
        screener_rows.append(
            [
                ek,
                rows[0]["org_name"],
                len(rows),
                ",".join(srcs),
                max(r["reported_date"] for r in rows),
                max_aff,
                1 if ek in entity_page_set else 0,
                sorted(alias_set),
            ]
        )
    entity_index_payload = {
        "generated_utc": stats["generated_utc"],
        "total_entities": len(screener_rows),
        "total_filings": len(filings),
        "fields": ["ek", "org", "count", "sources", "latest", "max_affected", "has_page", "aliases"],
        "entities": screener_rows,
    }
    with open(os.path.join(api_dir, "entity_index.json"), "w", encoding="utf-8") as f:
        json.dump(entity_index_payload, f, separators=(",", ":"))

    # Export full active database as a stable formula-safe CSV snapshot
    filings_csv_path = os.path.join(api_dir, "filings.csv")
    write_filings_csv(filings, entity_page_set, filings_csv_path, base_url=base_url)

    # Browser index: the newest filings load first, index_older.json follows in the background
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
    older_slice = filings[PUBLIC_INDEX_LIMIT:]
    with open(os.path.join(api_dir, "index_older.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_utc": stats["generated_utc"],
                "count": len(older_slice),
                "records": [compact_record(row) for row in older_slice],
            },
            f,
            separators=(",", ":"),
        )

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
        f"  <url><loc>{escape(base_url)}/insights.html</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq></url>",
        f"  <url><loc>{escape(base_url)}/entities.html</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq></url>",
        f"  <url><loc>{escape(base_url)}/feed.xml</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq></url>",
    ]
    url_nodes.append(f"  <url><loc>{escape(base_url)}/months/index.html</loc><lastmod>{today}</lastmod><changefreq>daily</changefreq></url>")
    for month, rows in months.items():
        url_nodes.append(
            f"  <url><loc>{escape(base_url)}/months/{month}.html</loc><lastmod>{escape(max(r['reported_date'] for r in rows))}</lastmod><changefreq>weekly</changefreq></url>"
        )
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
        "older_index_count": len(older_slice),
        "entity_pages": len(entity_urls),
        "month_pages": len(months),
        "screener_entities": len(screener_rows),
        "index_bytes": os.path.getsize(os.path.join(api_dir, "index.json")),
        "entity_index_bytes": os.path.getsize(os.path.join(api_dir, "entity_index.json")),
        "filings_csv_bytes": os.path.getsize(filings_csv_path),
        "rss_bytes": os.path.getsize(os.path.join(out_dir, "feed.xml")),
    }
