"""Normalized data models, conservative entity normalization, and strict sanitization."""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

# Exact official government / filing hosts allowed for source_url & notice_url.
ALLOWED_OFFICIAL_HOSTS = frozenset(
    {
        "oag.ca.gov",
        "oag.my.site.com",
        "data.wa.gov",
        "www.atg.wa.gov",
        "atg.wa.gov",
        "justice.oregon.gov",
        "data.delaware.gov",
        "attorneygeneral.delaware.gov",
        "www.sec.gov",
        "sec.gov",
        "ocrportal.hhs.gov",
    }
)

LEGAL_SUFFIX_RE = re.compile(
    r"(?:,?\s+(?:inc\.?|incorporated|llc|l\.l\.c\.?|ltd\.?|limited|corp\.?|corporation|"
    r"co\.?|company|llp|l\.l\.p\.?|lp|l\.p\.?|p\.c\.?|pc|p\.a\.?|pa|pllc|na|n\.a\.?))+\s*$",
    re.IGNORECASE,
)

CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
PURE_INT_RE = re.compile(r"^\d{1,3}(?:,\d{3})*$|^\d+$")


def clean_text(val: object, max_len: int = 300) -> str:
    """Decode HTML entities, strip control chars and excessive whitespace."""
    if val is None:
        return ""
    s = html.unescape(str(val))
    s = CTRL_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def sanitize_url(url: Optional[str]) -> str:
    """Allow only https URLs on exact official hosts; reject userinfo, backslashes, javascript:."""
    if not url:
        return ""
    u = clean_text(url, max_len=500)
    if "\\" in u or "@" in u:
        return ""
    try:
        parsed = urlparse(u)
    except Exception:
        return ""
    if parsed.scheme != "https":
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_OFFICIAL_HOSTS:
        return ""
    return u


def parse_iso_date(val: object) -> str:
    """Normalize common US/ISO/epoch-ms dates into YYYY-MM-DD, or '' if invalid/unknown."""
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        try:
            ts = val / 1000.0 if val > 1e11 else float(val)
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            if 1995 <= dt.year <= 2035:
                return dt.strftime("%Y-%m-%d")
        except Exception:
            return ""
        return ""
    s = clean_text(val, max_len=80)
    if not s or s.lower() in ("n/a", "na", "unknown", "none", "null", "tbd", "pending"):
        return ""
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1995 <= y <= 2035 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", s)
    if m:
        mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1995 <= y <= 2035 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            dt = datetime.strptime(s[:24], fmt)
            if 1995 <= dt.year <= 2035:
                return dt.strftime("%Y-%m-%d")
        except Exception:
            pass
    return ""


def parse_int(val: object) -> Optional[int]:
    """Parse exact non-negative integer counts; reject ranges like '500-999'."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if 0 <= val <= 1_000_000_000 else None
    if isinstance(val, float):
        if val.is_integer() and 0 <= val <= 1_000_000_000:
            return int(val)
        return None
    s = clean_text(val, max_len=40)
    if not s:
        return None
    # Strip trailing ".0" from numeric strings, but reject ranges/prose like "500-999"
    if s.endswith(".0") and s[:-2].replace(",", "").isdigit():
        s = s[:-2]
    if not PURE_INT_RE.match(s):
        return None
    n = int(s.replace(",", ""))
    return n if 0 <= n <= 1_000_000_000 else None


def compute_day_delta(start_iso: str, end_iso: str) -> Optional[int]:
    """Return non-negative calendar days between two YYYY-MM-DD dates (0..3650), else None."""
    if not start_iso or not end_iso or len(start_iso) < 10 or len(end_iso) < 10:
        return None
    try:
        d1 = datetime.strptime(start_iso[:10], "%Y-%m-%d")
        d2 = datetime.strptime(end_iso[:10], "%Y-%m-%d")
    except Exception:
        return None
    delta = (d2 - d1).days
    return delta if 0 <= delta <= 3650 else None


def stable_record_hash(*parts: object) -> str:
    """Deterministic content hash for portals that lack a native primary key."""
    joined = "|".join(clean_text(p, max_len=200).lower() for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def conservative_entity_key(org_name: str) -> str:
    """Strict, deterministic normalized name key — strips legal suffixes & SEC metadata only.

    Never performs fuzzy matching so unrelated companies are not conflated.
    """
    raw = clean_text(org_name, max_len=240)
    # Strip SEC CIK parentheticals and state-of-incorporation markers like /DE/, /MD/, \DE\
    s = re.sub(r"\(\s*CIK\s+\d+\s*\)", "", raw, flags=re.IGNORECASE)
    s = re.sub(r"[/\\][A-Z]{2}[/\\]", " ", s)
    # Strip trailing uppercase SEC ticker parentheticals like "(GOOG, GOOGL)" or "(RILY, RILYG, RILYK)"
    s = re.sub(r"\s*\(\s*[A-Z0-9\-\.]{1,8}(?:\s*,\s*[A-Z0-9\-\.]{1,8})*\s*\)\s*$", "", s)
    # Strip trailing filing-status notes like "(revised submission)" or "(update)"
    s = re.sub(r"\s*\(\s*(?:revised|updated?|amended|supplemental)(?:\s+\w+){0,3}\s*\)\s*$", "", s, flags=re.IGNORECASE)
    s = s.lower()
    # Strip dba/aka suffix ONLY if exact parent name remains >= 4 chars
    base = re.split(r"\bd/?b/?a\b|\ba/?k/?a\b", s, maxsplit=1)[0].strip(" ,.-;:")
    if len(base) >= 4:
        s = base
    # Repeatedly strip trailing legal suffixes
    prev = None
    while prev != s:
        prev = s
        s = LEGAL_SUFFIX_RE.sub("", s).strip(" ,.-;:")
    key = re.sub(r"[^a-z0-9]+", "", s)
    return key[:64] if key else "unknown"


ALIAS_SPLIT_RE = re.compile(
    r"(?:[\(\[\-–—]\s*)?(?:"
    r"\bd\s*[/\.]\s*b\s*[/\.]\s*a\.?|\bdba\b|\bdoing\s+business\s+as\b|"
    r"\ba\s*[/\.]\s*k\s*[/\.]\s*a\.?|\baka\b|\balso\s+known\s+as\b|"
    r"\bf\s*[/\.]\s*k\s*[/\.]\s*a\.?|\bfka\b|\bformerly\s+known\s+as\b"
    r")(?:\s*:)?(?=\s|$|[\)\],;])",
    re.IGNORECASE,
)
QUOTED_PAREN_RE = re.compile(r'\s*\(\s*["\']([^"\']{1,60})["\']\s*\)\s*$')
SHORT_PAREN_RE = re.compile(r"\s*\(\s*([A-Za-z0-9&\-]{3,16})\s*\)\s*$")
ENTITY_TYPE_BOILERPLATE_RE = re.compile(
    r",?\s+a\s+[a-z\s]{2,25}(?:corporation|limited\s+liability\s+company|llc|company|partnership)\s*$",
    re.IGNORECASE,
)
GENERIC_ALIAS_STOPWORDS = frozenset(
    {
        "unknown",
        "the",
        "and",
        "inc",
        "llc",
        "ltd",
        "corp",
        "dba",
        "aka",
        "fka",
        "usa",
        "group",
        "services",
        "holdings",
        "partners",
        "management",
        "company",
        "corporation",
        "healthcare",
        "medical",
        "health",
        "financial",
        "solutions",
        "systems",
        "technologies",
        "international",
        "american",
        "national",
        "united",
        "north",
        "south",
        "east",
        "west",
        "central",
        "first",
        "state",
        "city",
        "county",
        "revised",
        "update",
        "updated",
        "amended",
        "supplemental",
        "submission",
    }
)


def _normalize_alias_clause(text: str) -> str:
    s = (
        text.replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
    )
    s = re.sub(r"\(\s*CIK\s+\d+\s*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[/\\][A-Z]{2}[/\\]", " ", s)
    s = re.sub(
        r"\s*\(\s*(?:revised|updated?|amended|supplemental)(?:\s+\w+){0,3}\s*\)\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = s.strip(" ,.-;:()[]\"'\t\n\r\u2013\u2014")
    s = ENTITY_TYPE_BOILERPLATE_RE.sub("", s)
    s = s.lower().strip(" ,.-;:()[]\"'\t\n\r\u2013\u2014")
    prev = None
    while prev != s:
        prev = s
        s = LEGAL_SUFFIX_RE.sub("", s).strip(" ,.-;:()[]\"'\t\n\r\u2013\u2014")
    key = re.sub(r"[^a-z0-9]+", "", s)[:64]
    if len(key) < 3 or key in GENERIC_ALIAS_STOPWORDS:
        return ""
    return key


def extract_alias_keys(org_name: str, primary_key: str = "") -> list[str]:
    """Extract conservative DBA/AKA/FKA and quoted-nickname alias keys without altering entity_key."""
    s = (
        clean_text(org_name, max_len=240)
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
    )
    candidates: list[str] = []
    mq = QUOTED_PAREN_RE.search(s)
    if mq:
        candidates.append(mq.group(1))
        s_noq = s[: mq.start()].strip()
        if not ALIAS_SPLIT_RE.search(s_noq):
            candidates.append(s_noq)

    parts = ALIAS_SPLIT_RE.split(s)
    if len(parts) >= 2:
        for idx, part in enumerate(parts):
            p = part.strip(" ,.-;:\t\n\r\u2013\u2014")
            if not p:
                continue
            while p.endswith(")") and p.count(")") > p.count("("):
                p = p[:-1].rstrip(" ,.-;:\t\n\r\u2013\u2014")
            mq2 = QUOTED_PAREN_RE.search(p)
            if mq2:
                candidates.append(mq2.group(1))
                p = p[: mq2.start()].strip(" ,.-;:()[]\"'\t\n\r\u2013\u2014")
            elif idx >= 1:
                ms = SHORT_PAREN_RE.search(p)
                if ms and not re.match(
                    r"^(?:revised|updated?|amended|supplemental|cik\d*)$",
                    ms.group(1),
                    re.IGNORECASE,
                ):
                    candidates.append(ms.group(1))
                    p = p[: ms.start()].strip(" ,.-;:()[]\"'\t\n\r\u2013\u2014")
            candidates.append(p)

    out: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        k = _normalize_alias_clause(c)
        if k and k != primary_key and k not in seen:
            seen.add(k)
            out.append(k)
    return out


_WORD_RE = re.compile(r"[a-z0-9]+")


def name_contains_key(org_name: str, key: str) -> bool:
    """True if key covers one or more whole words of org_name, ignoring spaces and punctuation.

    "PayPal" matches "Pay Pal Inc"; "Cisco" does not match "San Francisco" and
    "Dell" does not match "Kirkland & Ellis". Mirrored by nameContainsKey in app.js.
    """
    words = _WORD_RE.findall(org_name.lower())
    compact = "".join(words)
    if not key or key not in compact:
        return False
    starts, ends, pos = set(), set(), 0
    for w in words:
        starts.add(pos)
        pos += len(w)
        ends.add(pos)
    at = compact.find(key)
    while at >= 0:
        if at in starts and at + len(key) in ends:
            return True
        at = compact.find(key, at + 1)
    return False


@dataclass
class BreachFiling:
    """Single verbatim statutory data breach filing from an official government source."""

    source: str                 # CA_AG, TX_AG, WA_AG, OR_AG, DE_AG, SEC_8K_105
    source_label: str           # Human-readable jurisdiction label
    source_record_id: str       # Native ID/case/adsh or stable content hash (NEVER row index)
    org_name: str               # Verbatim organization name from official filing
    entity_key: str             # Conservative normalized grouping key
    reported_date: str          # YYYY-MM-DD (date reported/published by regulator)
    breach_start_date: str = "" # YYYY-MM-DD (if disclosed)
    breach_end_date: str = ""   # YYYY-MM-DD (if disclosed)
    discovered_date: str = ""   # YYYY-MM-DD (if disclosed)
    affected_jurisdiction: Optional[int] = None  # Affected residents in filing state
    affected_total: Optional[int] = None         # Total affected ONLY when explicitly disclosed
    breach_cause: str = ""      # Disclosed cause / SEC form item
    pii_types: str = ""         # Disclosed personal information categories
    industry: str = ""          # Disclosed industry/sector
    city: str = ""
    state: str = ""
    source_url: str = ""        # Official regulator portal or filing URL (strictly host-validated)
    notice_url: str = ""        # Official sample notice URL (strictly host-validated)
    raw_breach_dates: str = ""  # Verbatim date text when multi-date

    @property
    def filing_id(self) -> str:
        raw = f"{self.source}|{self.source_record_id}|{self.org_name.lower()}|{self.reported_date}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["filing_id"] = self.filing_id
        return d
