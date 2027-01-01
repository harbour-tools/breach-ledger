"""Live official US federal & state data breach portal connectors (pure stdlib HTTP)."""
from __future__ import annotations

import csv
import http.cookiejar
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request
from collections import Counter
from typing import Callable, List, Tuple

from models import (
    BreachFiling,
    clean_text,
    conservative_entity_key,
    parse_int,
    parse_iso_date,
    sanitize_url,
    stable_record_hash,
)

WEB_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _load_sec_ua() -> str:
    """Load SEC EDGAR User-Agent from environment or local .env (SEC requires Org + contact email)."""
    ua = os.environ.get("SEC_USER_AGENT", "").strip()
    if ua:
        return ua
    env_email = os.environ.get("AGENT_EMAIL", "").strip()
    if env_email:
        return f"HarbourTools-BreachLedger/1.0 ({env_email})"
    for candidate in (".env", os.path.join(os.path.dirname(__file__), "..", "..", "..", ".env")):
        if os.path.isfile(candidate):
            try:
                with open(candidate, encoding="utf-8") as f:
                    email = ""
                    for line in f:
                        s = line.strip()
                        if s.startswith("SEC_USER_AGENT="):
                            return s.split("=", 1)[1].strip().strip('"').strip("'")
                        if s.startswith("AGENT_EMAIL="):
                            email = s.split("=", 1)[1].strip().strip('"').strip("'")
                    if email:
                        return f"HarbourTools-BreachLedger/1.0 ({email})"
            except OSError:
                pass
    raise RuntimeError("SEC_USER_AGENT (or AGENT_EMAIL) must be set for SEC EDGAR requests")


def http_get(url: str, ua: str = WEB_UA, timeout: int = 35, accept: str = "*/*") -> str:
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


# ---------------------------------------------------------------------------
# 1. California AG (Official CSV export with HTML fallback)
# ---------------------------------------------------------------------------
CA_PORTAL_URL = "https://oag.ca.gov/privacy/databreach/list"
CA_CSV_URL = "https://oag.ca.gov/privacy/databreach/list-export"


def parse_ca_csv(csv_text: str, min_year: int = 2024) -> List[BreachFiling]:
    filings: List[BreachFiling] = []
    seen_counts: Counter[str] = Counter()
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        org = clean_text(row.get("Organization Name"))
        reported = parse_iso_date(row.get("Reported Date"))
        if not org or not reported or int(reported[:4]) < min_year:
            continue
        raw_dates = clean_text(
            row.get("Date(s) of Breach  (if known)")
            or row.get("Date(s) of Breach (if known)")
            or row.get("Date(s) of Breach")
        )
        base_hash = stable_record_hash("CA_AG", org, reported, raw_dates)
        seen_counts[base_hash] += 1
        rec_id = f"ca-{base_hash}" if seen_counts[base_hash] == 1 else f"ca-{base_hash}-{seen_counts[base_hash]}"
        filings.append(
            BreachFiling(
                source="CA_AG",
                source_label="California AG",
                source_record_id=rec_id,
                org_name=org,
                entity_key=conservative_entity_key(org),
                reported_date=reported,
                breach_start_date=parse_iso_date(raw_dates),
                raw_breach_dates=raw_dates,
                source_url=CA_PORTAL_URL,
            )
        )
    return filings


def parse_ca_html(html_text: str, min_year: int = 2024) -> List[BreachFiling]:
    filings: List[BreachFiling] = []
    seen_counts: Counter[str] = Counter()
    trs = re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.S | re.I)
    for tr in trs[1:]:
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
        if len(tds) < 3:
            continue
        href_m = re.search(r'href="([^"]+)"', tds[0])
        detail_url = (
            f"https://oag.ca.gov{href_m.group(1)}"
            if href_m and href_m.group(1).startswith("/")
            else CA_PORTAL_URL
        )
        org = clean_text(re.sub(r"<[^>]+>", " ", tds[0]))
        raw_dates = clean_text(re.sub(r"<[^>]+>", " ", tds[1]))
        reported = parse_iso_date(re.sub(r"<[^>]+>", " ", tds[2]))
        if not org or not reported or int(reported[:4]) < min_year:
            continue
        base_hash = stable_record_hash("CA_AG", org, reported, raw_dates)
        seen_counts[base_hash] += 1
        rec_id = f"ca-{base_hash}" if seen_counts[base_hash] == 1 else f"ca-{base_hash}-{seen_counts[base_hash]}"
        filings.append(
            BreachFiling(
                source="CA_AG",
                source_label="California AG",
                source_record_id=rec_id,
                org_name=org,
                entity_key=conservative_entity_key(org),
                reported_date=reported,
                breach_start_date=parse_iso_date(raw_dates),
                raw_breach_dates=raw_dates,
                source_url=sanitize_url(detail_url) or CA_PORTAL_URL,
            )
        )
    return filings


def fetch_ca_ag(min_year: int = 2024) -> List[BreachFiling]:
    csv_text = http_get(CA_CSV_URL, timeout=50)
    rows = parse_ca_csv(csv_text, min_year=min_year)
    if not rows:
        raise RuntimeError("California AG CSV export returned 0 rows")
    return rows


# ---------------------------------------------------------------------------
# 2. Texas AG (Official Salesforce Visualforce Remoting JSON)
# ---------------------------------------------------------------------------
TX_PORTAL_URL = "https://oag.my.site.com/datasecuritybreachreport/apex/DataSecurityReportsPage"
TX_PUBLIC_URL = "https://oag.my.site.com/datasecuritybreachreport/s/"
TX_REMOTE_URL = "https://oag.my.site.com/datasecuritybreachreport/apexremote"


def parse_tx_rows(rows: List[dict], min_year: int = 2024) -> List[BreachFiling]:
    filings: List[BreachFiling] = []
    for r in rows:
        org = clean_text(r.get("Business_Name__c"))
        reported = parse_iso_date(r.get("Published_at_AG_website_Date__c"))
        if not org or not reported or int(reported[:4]) < min_year:
            continue
        tx_aff = parse_int(r.get("Number_of_Texans_affected_by_the_breach__c"))
        if tx_aff == 0:
            tx_aff = None
        # NEVER copy Texas-resident count into affected_total; treat 0 as undisclosed
        tot_aff = parse_int(r.get("Total_Number_of_Individuals_Affected__c"))
        if tot_aff == 0:
            tot_aff = None
        pii = clean_text(r.get("Types_of_Personal_Information_Involved__c"), max_len=240)
        if pii:
            pii = pii.replace(";", ", ")
        rec_id = clean_text(r.get("Name") or r.get("Id")) or f"tx-{stable_record_hash('TX_AG', org, reported)}"
        filings.append(
            BreachFiling(
                source="TX_AG",
                source_label="Texas AG",
                source_record_id=rec_id,
                org_name=org,
                entity_key=conservative_entity_key(org),
                reported_date=reported,
                breach_start_date=parse_iso_date(r.get("Start_Breach_Date__c")),
                breach_end_date=parse_iso_date(r.get("End_date_of_breach__c")),
                discovered_date=parse_iso_date(r.get("Breach_Discovered_Date__c")),
                affected_jurisdiction=tx_aff,
                affected_total=tot_aff,
                pii_types=pii,
                industry=clean_text(r.get("Type_of_Entity__c"), max_len=100),
                city=clean_text(r.get("Entity_City__c"), max_len=80),
                state=clean_text(r.get("State_withTer__c"), max_len=40),
                source_url=TX_PUBLIC_URL,
            )
        )
    return filings


def fetch_tx_ag(min_year: int = 2024) -> List[BreachFiling]:
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", WEB_UA)]
    tx_html = opener.open(TX_PORTAL_URL, timeout=30).read().decode("utf-8", errors="ignore")
    vid_m = re.search(r'"vid":"([^"]+)"', tx_html)
    cfg_m = re.search(r'"actions":\{"DataSecurityReports":\{"ms":(\[[^\]]+\])', tx_html)
    if not vid_m or not cfg_m:
        raise RuntimeError("Could not extract Texas AG Visualforce remoting tokens")
    ms = json.loads(cfg_m.group(1))
    method = next((x for x in ms if x.get("name") == "getDatareports"), None)
    if not method:
        raise RuntimeError("Texas AG getDatareports action not found")
    payload = {
        "action": "DataSecurityReports",
        "method": "getDatareports",
        "data": ["true"],
        "type": "rpc",
        "tid": 2,
        "ctx": {
            "csrf": method["csrf"],
            "vid": vid_m.group(1),
            "ns": method.get("ns", ""),
            "ver": method.get("ver", 47),
            "authorization": method.get("authorization", ""),
        },
    }
    req = urllib.request.Request(
        TX_REMOTE_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Referer": TX_PORTAL_URL,
            "Origin": "https://oag.my.site.com",
            "X-Requested-With": "XMLHttpRequest",
            "X-User-Agent": "Visualforce-Remoting",
            "User-Agent": WEB_UA,
        },
        method="POST",
    )
    resp = json.loads(opener.open(req, timeout=35).read().decode("utf-8"))
    rows = resp[0].get("result", []) if isinstance(resp, list) and resp else []
    return parse_tx_rows(rows, min_year=min_year)


# ---------------------------------------------------------------------------
# 3. Washington AG (Official Socrata Open Data JSON API)
# ---------------------------------------------------------------------------
WA_SOCRATA_URL = "https://data.wa.gov/resource/sb4j-ca4h.json"
WA_PORTAL_URL = "https://data.wa.gov/d/sb4j-ca4h"


def parse_wa_rows(rows: List[dict], min_year: int = 2024) -> List[BreachFiling]:
    filings: List[BreachFiling] = []
    for r in rows:
        org = clean_text(r.get("name"))
        reported = parse_iso_date(r.get("datesubmitted"))
        if not org or not reported or int(reported[:4]) < min_year:
            continue
        cause = clean_text(r.get("databreachcause"), max_len=80)
        ctype = clean_text(r.get("cyberattacktype"), max_len=80)
        if ctype and ctype.lower() not in ("n/a", "other", cause.lower()):
            cause = f"{cause} ({ctype})" if cause else ctype
        rec_id = clean_text(r.get("id")) or f"wa-{stable_record_hash('WA_AG', org, reported, r.get('datestart'))}"
        filings.append(
            BreachFiling(
                source="WA_AG",
                source_label="Washington AG",
                source_record_id=rec_id,
                org_name=org,
                entity_key=conservative_entity_key(org),
                reported_date=reported,
                breach_start_date=parse_iso_date(r.get("datestart")),
                breach_end_date=parse_iso_date(r.get("dateend")),
                discovered_date=parse_iso_date(r.get("dateaware")),
                affected_jurisdiction=parse_int(r.get("washingtoniansaffected")),
                breach_cause=cause,
                industry=clean_text(r.get("industrytype"), max_len=100),
                source_url=WA_PORTAL_URL,
            )
        )
    return filings


def fetch_wa_ag(min_year: int = 2024) -> List[BreachFiling]:
    params = urllib.parse.urlencode(
        {
            "$where": f"datesubmitted >= '{min_year}-01-01T00:00:00.000'",
            "$order": "datesubmitted DESC",
            "$limit": "5000",
        }
    )
    raw = http_get(f"{WA_SOCRATA_URL}?{params}", timeout=30)
    return parse_wa_rows(json.loads(raw), min_year=min_year)


# ---------------------------------------------------------------------------
# 4. Oregon AG (Official HTML table — stable content hash IDs, never row index)
# ---------------------------------------------------------------------------
OR_PORTAL_URL = "https://justice.oregon.gov/consumer/DataBreach/"


def parse_or_html(html_text: str, min_year: int = 2024) -> List[BreachFiling]:
    filings: List[BreachFiling] = []
    seen_counts: Counter[str] = Counter()
    trs = re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.S | re.I)
    for tr in trs[1:]:
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
        if len(tds) < 3:
            continue
        href_m = re.search(r'href="([^"]+)"', tds[0])
        detail_url = ""
        if href_m:
            h = href_m.group(1)
            detail_url = (
                f"https://justice.oregon.gov{h}"
                if h.startswith("/")
                else (f"{OR_PORTAL_URL}{h}" if not h.startswith("http") else h)
            )
        vals = [clean_text(re.sub(r"<[^>]+>", " ", td)) for td in tds]
        org = vals[0]
        reported = parse_iso_date(vals[1])
        if not org or not reported or int(reported[:4]) < min_year:
            continue
        raw_dates = vals[2] if len(vals) > 2 else ""
        parts = re.split(r"\s*[-–]\s*", raw_dates)
        start = parse_iso_date(parts[0]) if parts else ""
        end = parse_iso_date(parts[1]) if len(parts) > 1 else ""
        discovered = parse_iso_date(vals[3]) if len(vals) > 3 else ""
        # Oregon DOJ uses 1/1/2001 as a placeholder when breach/discovery date is undisclosed
        if start == "2001-01-01":
            start = ""
        if end == "2001-01-01":
            end = ""
        if discovered == "2001-01-01":
            discovered = ""
        if raw_dates.strip() in ("1/1/2001", "01/01/2001", "1/1/2001 - 1/1/2001"):
            raw_dates = ""
        # Oregon column header is "Number Affected" (total affected, not OR residents); 0 or 1 is placeholder
        aff_raw = parse_int(vals[5]) if len(vals) > 5 else None
        aff_total = aff_raw if (aff_raw is not None and aff_raw > 1) else None
        base_hash = stable_record_hash("OR_AG", org, reported, raw_dates, discovered, aff_total)
        seen_counts[base_hash] += 1
        rec_id = f"or-{base_hash}" if seen_counts[base_hash] == 1 else f"or-{base_hash}-{seen_counts[base_hash]}"
        filings.append(
            BreachFiling(
                source="OR_AG",
                source_label="Oregon AG",
                source_record_id=rec_id,
                org_name=org,
                entity_key=conservative_entity_key(org),
                reported_date=reported,
                breach_start_date=start,
                breach_end_date=end,
                discovered_date=discovered,
                affected_jurisdiction=None,
                affected_total=aff_total,
                raw_breach_dates=raw_dates,
                source_url=sanitize_url(detail_url) or OR_PORTAL_URL,
            )
        )
    return filings


def fetch_or_ag(min_year: int = 2024) -> List[BreachFiling]:
    return parse_or_html(http_get(OR_PORTAL_URL, timeout=35), min_year=min_year)


# ---------------------------------------------------------------------------
# 5. Delaware AG (Official Socrata Open Data JSON API — stable content hash IDs)
# ---------------------------------------------------------------------------
DE_SOCRATA_URL = "https://data.delaware.gov/resource/dir6-wx8v.json"
DE_PORTAL_URL = "https://data.delaware.gov/d/dir6-wx8v"


def parse_de_rows(rows: List[dict], min_year: int = 2024) -> List[BreachFiling]:
    filings: List[BreachFiling] = []
    seen_counts: Counter[str] = Counter()
    for r in rows:
        org = clean_text(r.get("company_name"))
        reported = parse_iso_date(r.get("date_of_notice"))
        if not org or not reported or int(reported[:4]) < min_year:
            continue
        notice_obj = r.get("sample_of_notice")
        notice_raw = notice_obj.get("url") if isinstance(notice_obj, dict) else str(notice_obj or "")
        notice_clean = sanitize_url(notice_raw)
        start = parse_iso_date(r.get("date_of_breach"))
        disc = parse_iso_date(r.get("breach_discovered"))
        de_aff = parse_int(r.get("de_residents_affected"))
        if de_aff == 0:
            de_aff = None
        tot_aff = parse_int(r.get("total_affected"))
        if tot_aff == 0:
            tot_aff = None
        base_hash = stable_record_hash("DE_AG", org, reported, start, disc, de_aff, notice_clean)
        seen_counts[base_hash] += 1
        rec_id = f"de-{base_hash}" if seen_counts[base_hash] == 1 else f"de-{base_hash}-{seen_counts[base_hash]}"
        filings.append(
            BreachFiling(
                source="DE_AG",
                source_label="Delaware AG",
                source_record_id=rec_id,
                org_name=org,
                entity_key=conservative_entity_key(org),
                reported_date=reported,
                breach_start_date=start,
                discovered_date=disc,
                affected_jurisdiction=de_aff,
                affected_total=tot_aff,
                pii_types=clean_text(r.get("information_breached"), max_len=240),
                source_url=DE_PORTAL_URL,
                notice_url=notice_clean,
            )
        )
    return filings


def fetch_de_ag(min_year: int = 2024) -> List[BreachFiling]:
    params = urllib.parse.urlencode(
        {
            "$where": f"date_of_notice >= '{min_year}-01-01T00:00:00.000'",
            "$order": "date_of_notice DESC",
            "$limit": "5000",
        }
    )
    raw = http_get(f"{DE_SOCRATA_URL}?{params}", timeout=30)
    return parse_de_rows(json.loads(raw), min_year=min_year)


# ---------------------------------------------------------------------------
# 6. Federal SEC EDGAR Form 8-K Item 1.05 (Paginated, neutral form label)
# ---------------------------------------------------------------------------
SEC_EFTS_URL = "https://efts.sec.gov/LATEST/search-index"


def parse_sec_hits(hits: List[dict], min_year: int = 2024) -> List[BreachFiling]:
    filings: List[BreachFiling] = []
    seen_adsh = set()
    for h in hits:
        src = h.get("_source") or {}
        adsh = clean_text(src.get("adsh"))
        if not adsh or adsh in seen_adsh:
            continue
        seen_adsh.add(adsh)
        items = [str(x).strip() for x in (src.get("items") or [])]
        if items and "1.05" not in items:
            continue
        reported = parse_iso_date(src.get("file_date"))
        names = src.get("display_names") or []
        org = clean_text(names[0] if names else "")
        if not org or not reported or int(reported[:4]) < min_year:
            continue
        ciks = src.get("ciks") or []
        cik_num = str(int(ciks[0])) if ciks and str(ciks[0]).isdigit() else ""
        adsh_nodash = adsh.replace("-", "")
        filing_url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{adsh_nodash}/{adsh}-index.htm"
            if cik_num
            else f"https://www.sec.gov/edgar/search/#/q=%2522{urllib.parse.quote(adsh)}%2522"
        )
        form = clean_text(src.get("form") or "8-K", max_len=20)
        filings.append(
            BreachFiling(
                source="SEC_8K_105",
                source_label="SEC EDGAR 8-K (Item 1.05)",
                source_record_id=adsh,
                org_name=org,
                entity_key=conservative_entity_key(org),
                reported_date=reported,
                breach_cause=f"SEC Form {form} — Item 1.05 filing",
                source_url=sanitize_url(filing_url),
            )
        )
    return filings


def fetch_sec_8k_105(min_year: int = 2024) -> List[BreachFiling]:
    sec_ua = _load_sec_ua()
    all_hits: List[dict] = []
    for yr in range(min_year, 2028):
        offset = 0
        while offset < 1000:
            params = urllib.parse.urlencode(
                {
                    "q": '"Item 1.05"',
                    "forms": "8-K",
                    "dateRange": "custom",
                    "startdt": f"{yr}-01-01",
                    "enddt": f"{yr}-12-31",
                    "from": str(offset),
                    "size": "100",
                }
            )
            data = json.loads(
                http_get(
                    f"{SEC_EFTS_URL}?{params}",
                    ua=sec_ua,
                    timeout=30,
                    accept="application/json",
                )
            )
            page_hits = data.get("hits", {}).get("hits", [])
            all_hits.extend(page_hits)
            total_val = int(data.get("hits", {}).get("total", {}).get("value", 0))
            offset += len(page_hits)
            if not page_hits or offset >= total_val or len(page_hits) < 100:
                break
            time.sleep(0.15)
    return parse_sec_hits(all_hits, min_year=min_year)


# ---------------------------------------------------------------------------
# 7. Federal HHS OCR HIPAA Breach Portal (500+ individuals, official CSV export)
# ---------------------------------------------------------------------------
HHS_PORTAL_URL = "https://ocrportal.hhs.gov/ocr/breach/breach_report.jsf"


def parse_hhs_ocr_csv(csv_text: str, min_year: int = 2024) -> List[BreachFiling]:
    """Parse HHS OCR HIPAA Breach Portal CSV using positional columns.

    HHS's JSF exporter emits dynamic Java UIPanel hash strings for columns 0 and 7
    (e.g. 'javax.faces.component.UIPanel@584012e7'), so positional parsing is required
    for stability across portal restarts.
    """
    filings: List[BreachFiling] = []
    seen_counts: Counter[str] = Counter()
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    header = next(reader, None)
    if not header or len(header) < 8:
        return filings
    expected_pos = [
        (1, "state"),
        (2, "covered entity type"),
        (3, "individuals affected"),
        (4, "breach submission date"),
        (5, "type of breach"),
        (6, "location of breached information"),
    ]
    for idx, expected_label in expected_pos:
        actual = clean_text(header[idx], max_len=80).lower()
        if actual != expected_label:
            raise RuntimeError(f"Unexpected HHS OCR CSV header at col {idx}: got {actual!r}, expected {expected_label!r}")

    for row in reader:
        if len(row) < 8:
            continue
        org = clean_text(row[0])
        state = clean_text(row[1], max_len=16)
        ce_type = clean_text(row[2], max_len=100)
        affected = parse_int(row[3])
        reported = parse_iso_date(row[4])
        breach_type = clean_text(row[5], max_len=160)
        location = clean_text(row[6], max_len=160)
        ba_present = clean_text(row[7], max_len=20).lower()
        if ba_present not in ("", "yes", "no"):
            raise RuntimeError(f"Unexpected HHS OCR Business Associate flag value at col 7: {ba_present!r}")
        if not org or not reported or int(reported[:4]) < min_year:
            continue
        cause = breach_type
        if ba_present == "yes":
            cause = f"{cause} (Business Associate involved)" if cause else "Business Associate involved"
        pii_surface = f"Breached location: {location}" if location else ""
        # Exclude affected count from hash so HHS count amendments update in-place instead of churning IDs
        base_hash = stable_record_hash("HHS_OCR", org, state, reported, breach_type)
        seen_counts[base_hash] += 1
        rec_id = f"hhs-{base_hash}" if seen_counts[base_hash] == 1 else f"hhs-{base_hash}-{seen_counts[base_hash]}"
        filings.append(
            BreachFiling(
                source="HHS_OCR",
                source_label="HHS OCR HIPAA",
                source_record_id=rec_id,
                org_name=org,
                entity_key=conservative_entity_key(org),
                reported_date=reported,
                affected_total=affected if (affected is not None and affected > 0) else None,
                breach_cause=cause,
                pii_types=pii_surface,
                industry=ce_type,
                state=state,
                source_url=HHS_PORTAL_URL,
            )
        )
    return filings


def fetch_hhs_ocr(min_year: int = 2024) -> List[BreachFiling]:
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", WEB_UA)]

    # Step 1: Load portal frontpage and obtain JSF ViewState + HIPAA report trigger
    with opener.open(HHS_PORTAL_URL, timeout=25) as r0:
        url0 = r0.geturl()
        html0 = r0.read().decode("utf-8", errors="ignore")
    vs0_m = re.search(r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"', html0)
    act0_m = re.search(r'<form[^>]*id="ocrForm"[^>]*action="([^"]+)"', html0)
    btn0_m = re.search(
        r"mojarra\.jsfcljs\(document\.getElementById\('ocrForm'\),\{'([^']+)':'[^']+'\}[^)]*\);return false\">View HIPAA Breach Reports",
        html0,
    )
    if not (vs0_m and act0_m and btn0_m):
        raise RuntimeError("HHS OCR portal frontpage structure changed (missing ViewState or HIPAA link)")

    # Step 2: Navigate to active HIPAA breach report table
    post1 = urllib.parse.urlencode(
        {"ocrForm": "ocrForm", btn0_m.group(1): btn0_m.group(1), "javax.faces.ViewState": vs0_m.group(1)}
    ).encode("utf-8")
    req1 = urllib.request.Request(
        urllib.parse.urljoin(url0, act0_m.group(1)),
        data=post1,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with opener.open(req1, timeout=30) as r1:
        url1 = r1.geturl()
        html1 = r1.read().decode("utf-8", errors="ignore")
    vs1_m = re.search(r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"', html1)
    act1_m = re.search(r'<form[^>]*id="ocrForm"[^>]*action="([^"]+)"', html1)
    csv_m = re.search(
        r"mojarra\.jsfcljs\(document\.getElementById\('ocrForm'\),\{'([^']+)':'[^']+'\}[^)]*\);return false\"><img[^>]*title=\"Export as CSV\"",
        html1,
    )
    if not (vs1_m and act1_m and csv_m):
        raise RuntimeError("HHS OCR HIPAA report page missing Export as CSV trigger")

    # Step 3: Download official CSV export
    post2 = urllib.parse.urlencode(
        {"ocrForm": "ocrForm", csv_m.group(1): csv_m.group(1), "javax.faces.ViewState": vs1_m.group(1)}
    ).encode("utf-8")
    req2 = urllib.request.Request(
        urllib.parse.urljoin(url1, act1_m.group(1)),
        data=post2,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with opener.open(req2, timeout=40) as r2:
        csv_text = r2.read().decode("utf-8-sig", errors="ignore")
    return parse_hhs_ocr_csv(csv_text, min_year=min_year)


CONNECTORS: List[Tuple[str, Callable[[int], List[BreachFiling]]]] = [
    ("CA_AG", fetch_ca_ag),
    ("TX_AG", fetch_tx_ag),
    ("WA_AG", fetch_wa_ag),
    ("OR_AG", fetch_or_ag),
    ("DE_AG", fetch_de_ag),
    ("SEC_8K_105", fetch_sec_8k_105),
    ("HHS_OCR", fetch_hhs_ocr),
]
