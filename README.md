# BreachLedger — US Statutory Data Breach Filings Index

Daily normalized index, local bulk vendor screener, and webhook alert engine unifying public US statutory data breach filings across 7 official federal and state portals:

- **California Office of the Attorney General** (`CA_AG`, 2024–present)
- **Texas Office of the Attorney General** (`TX_AG`, active published portal window starting Sep 2025)
- **Washington Office of the Attorney General** (`WA_AG` via `data.wa.gov`, 2024–present)
- **Oregon Department of Justice** (`OR_AG`, 2024–present)
- **Delaware Department of Justice** (`DE_AG` via `data.delaware.gov`, 2024–present)
- **U.S. Securities and Exchange Commission** (`SEC_8K_105` — Form 8-K Item 1.05 filings, 2024–present)
- **U.S. HHS Office for Civil Rights** (`HHS_OCR` — HIPAA Breach Portal filings ingested from the active-cases export affecting 500+ individuals, including Business Associate flags; resolved HHS archive cases are not imported)

- **Search & Local Bulk Vendor Screener:** https://harbour-tools.github.io/breach-ledger/
- **Full Dataset CSV (daily snapshot):** https://harbour-tools.github.io/breach-ledger/api/v1/filings.csv
- **Disclosure Benchmarks:** https://harbour-tools.github.io/breach-ledger/insights.html ([JSON](https://harbour-tools.github.io/breach-ledger/api/v1/benchmarks.json))
- **Filings by Month:** https://harbour-tools.github.io/breach-ledger/months/index.html
- **RSS Feed:** https://harbour-tools.github.io/breach-ledger/feed.xml

## Key Capabilities

- **Local Browser Vendor Screener:** Paste up to 500 vendor names or load a multi-column CSV locally (RFC-4180 parser + column picker). Matching runs strictly in-browser against all active indexed organizations across all 7 portals and exports Audit CSV + `breachledger_watchlist.json`.
- **1-Second CLI Vendor Screening (`cli.py screen`):** Screen a local vendor CSV or `watchlist.json` from the terminal or a private CI workflow against either the live daily `entity_index.json` (`--remote`) or your own SQLite database. Supports `--since YYYY-MM-DD`, `table`/`json`/formula-safe `csv` output, and `--fail-on-match`.
- **Zero-Dependency Ingestion Pipeline:** Pure Python 3 standard library connectors with stable content-hashed record IDs, automatic reconciliation of withdrawn portal filings, and strict legal-suffix entity normalization (no probabilistic merging).
- **Disclosure Lag & Dwell-Time Benchmarks:** Auto-computed discovery-to-portal-reported intervals (excluding portals that expose only website publication dates such as `TX_AG`), paired dwell-vs-lag distributions, and active HHS Business Associate breakdowns.
- **Watchlist Alerts:** Slack, Discord, and HMAC-SHA256 signed JSON webhooks keyed on `first_seen_utc` so late-reported statutory filings are never missed.

## Quick Start

### 1. Screen a vendor list in 1 second (no scraping required)

```bash
# Screen vendor names against the live daily 7-portal entity index
python3 src/cli.py screen --vendors "Vagaro,Conduent,Quest Diagnostics" --remote

# Screen a local CSV export from your vendor inventory (auto-detects vendor column)
python3 src/cli.py screen --csv vendors.csv --remote --format csv > vendor_review.csv

# CI / scheduled review gate (exits 1 when matches require human review)
python3 src/cli.py screen --csv vendors.csv --remote --fail-on-match
```

> **Note:** Matches indicate normalized or substring hits against public US statutory filings and require human review against the linked official government record.

### 2. Full self-hosted ingestion & webhook alerts

```bash
# Run unit & integration tests
python3 -m unittest discover -s tests -v

# Set SEC EDGAR compliant User-Agent (required by sec.gov)
export SEC_USER_AGENT="YourOrg/1.0 (you@example.com)"

# Ingest all 7 live sources, validate schema, and build static site
python3 src/cli.py run-all --min-year 2024 --strict

# Test vendor watchlist alert matcher (dry-run, supports exported watchlist.json files)
python3 src/cli.py alert --watchlist-file breachledger_watchlist.json --dry-run
```

### 3. Scheduled GitHub Actions Watchlist (Private Repos Only)

See [`examples/github-actions-vendor-watch.yml`](examples/github-actions-vendor-watch.yml) for a scheduled workflow template. **Use only in a private repository** so vendor inventories and run logs are never exposed publicly.

### 4. Hosted alerts (not available yet)

We are deciding whether to build a hosted version that checks a vendor list every day. The planned price is $49 a month for up to 100 vendors. If you would use it, [answer four short questions](https://github.com/harbour-tools/breach-ledger/issues/new?template=hosted-alerts.yml). Issues are public, so please leave out vendor names.

## Data Dictionary & Coverage Notes (`api/v1/filings.csv`)

The full active database is published daily at [`api/v1/filings.csv`](https://harbour-tools.github.io/breach-ledger/api/v1/filings.csv) (UTF-8, formula-escaped cells starting with `=`, `+`, `-`, `@`, tab, or CR):

| Column | Description |
| --- | --- |
| `filing_id` | Stable 16-character SHA-256 deterministic record ID. |
| `source`, `source_label` | Portal code (`CA_AG`, `TX_AG`, `WA_AG`, `OR_AG`, `DE_AG`, `SEC_8K_105`, `HHS_OCR`) and human-readable agency name. |
| `source_record_id` | Native agency record ID where published, or stable SHA-256 content hash for portals without native IDs. |
| `org_name` | Verbatim organization name as published by the agency. |
| `entity_key` | Conservative normalized key (strips legal suffixes and SEC tickers/CIK parentheticals only; no fuzzy merging). |
| `reported_date` | ISO `YYYY-MM-DD` filing/publication date from the agency portal. |
| `breach_start_date`, `breach_end_date`, `discovered_date` | ISO `YYYY-MM-DD` dates when disclosed by the portal; blank otherwise. |
| `dwell_days` | Calendar days from `breach_start_date` to `discovered_date` (when both are present and non-negative). |
| `discovery_to_report_days` | Calendar days from `discovered_date` to `reported_date` (blank for `TX_AG`, whose portal exposes website publication date rather than company notice date). |
| `affected_total`, `affected_jurisdiction` | Exact integer headcounts disclosed by the agency. State-only counts are kept in `affected_jurisdiction` rather than inferred as nationwide totals. |
| `breach_cause`, `pii_types` | Verbatim cause / data-type text where disclosed by the agency (HHS OCR includes Covered Entity Type and Business Associate indicator). |
| `source_url`, `notice_url` | Official HTTPS government portal URL and notice/filing link (restricted to official agency hosts). |
| `entity_page_url` | Link to the BreachLedger summary page for organizations with 2+ jurisdictions or >=50,000 reported affected individuals. |

**Known coverage limits:**
- **Filing-level, not incident-deduplicated:** A single multi-state breach filed with CA, TX, WA, and HHS OCR appears as four separate agency rows sharing the same `entity_key` when legal names match conservatively.
- **Texas AG (`TX_AG`):** Covers the portal's active published rolling window (starting Sep 2025); `reported_date` is the AG website publication date, not the company's initial notice date.
- **HHS OCR (`HHS_OCR`):** Ingests the public active-cases export (breaches affecting 500+ individuals under investigation); resolved archive cases are not imported.
- **Other US states:** States whose portals are offline, PDF-only, or block automated access (e.g., ME, MA, MT, NH, VT) are not included.

## Attribution, Corrections & License

All organization names, reported dates, and affected counts are reproduced verbatim from official public government portals. Where an agency discloses only state-resident impact, total affected is left blank rather than inferred.

To request a correction when an official agency record has been amended or withdrawn—or to request an additional state portal or GRC integration—open an issue in this repository with the official agency URL.

Released under the [MIT License](LICENSE).
