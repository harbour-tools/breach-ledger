# BreachLedger — US Statutory Data Breach Filings Index

Daily normalized index of public US statutory data breach notifications across 7 official federal and state portals:

- **California Office of the Attorney General** (`CA_AG`, 2024–present)
- **Texas Office of the Attorney General** (`TX_AG`, active published portal window starting Sep 2025)
- **Washington Office of the Attorney General** (`WA_AG` via `data.wa.gov`, 2024–present)
- **Oregon Department of Justice** (`OR_AG`, 2024–present)
- **Delaware Department of Justice** (`DE_AG` via `data.delaware.gov`, 2024–present)
- **U.S. Securities and Exchange Commission** (`SEC_8K_105` — Form 8-K Item 1.05 filings, 2024–present)
- **U.S. HHS Office for Civil Rights** (`HHS_OCR` — HIPAA Breach Portal active under-investigation reports affecting 500+ individuals, including Business Associate flags)

Live index: https://harbour-tools.github.io/breach-ledger/

## Features

- Pure Python 3 standard library ingestion pipeline (zero third-party dependencies)
- Stable content-hashed record IDs (immune to row-order shifts on CSV/HTML portals)
- Automatic reconciliation of filings withdrawn from official portals
- Strict legal-suffix entity normalization (no probabilistic merging)
- Static search web app, 100%-client-side bulk vendor portfolio screener (paste up to 500 vendors or upload CSV locally; exports Audit CSV & `watchlist.json`), 600+ per-entity HTML pages, RSS 2.0 feed, and JSON preview
- Calculated discovery-to-portal-reported intervals (excluding portals that expose only publication dates) and breach dwell times when official dates are disclosed
- Vendor watchlist alert engine keyed on `first_seen_utc` (supports Slack, Discord, and HMAC-SHA256 signed JSON webhooks)

## Quick Start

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

## Attribution & Corrections

All organization names, reported dates, and affected counts are reproduced verbatim from official public government portals. Where an agency discloses only state-resident impact, total affected is left blank rather than inferred.

To request a correction when an official agency record has been amended or withdrawn, open an issue in this repository with the official agency URL.
