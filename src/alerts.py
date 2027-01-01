"""End-to-end Pro Vendor Watchlist alert engine (first_seen_utc cursor + signed webhooks + Slack/Discord)."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import urllib.request
from datetime import datetime, timezone
from typing import Iterable, List, Optional

from models import clean_text, conservative_entity_key, extract_alias_keys


def match_watchlist(
    conn: sqlite3.Connection,
    vendors: Iterable[str],
    since_first_seen_utc: str = "",
    watchlist_id: str = "",
) -> List[dict]:
    """Match active filings using first_seen_utc (so late-reported filings are never missed).

    If watchlist_id is provided, excludes filings already recorded in alert_deliveries for that watchlist.
    """
    clean_vendors = [clean_text(v, max_len=120) for v in vendors if clean_text(v)]
    if not clean_vendors:
        return []

    target_keys = {
        conservative_entity_key(v)
        for v in clean_vendors
        if conservative_entity_key(v) != "unknown"
    }
    word_patterns = [
        (v, re.compile(r"(?i)(?<![a-z0-9])" + re.escape(v) + r"(?![a-z0-9])"))
        for v in clean_vendors
        if len(v) >= 4
    ]

    sql = "SELECT * FROM filings WHERE active = 1"
    params: list = []
    if since_first_seen_utc:
        sql += " AND first_seen_utc > ?"
        params.append(since_first_seen_utc)
    if watchlist_id:
        sql += " AND filing_id NOT IN (SELECT filing_id FROM alert_deliveries WHERE watchlist_id = ? AND status = 'sent')"
        params.append(watchlist_id)
    sql += " ORDER BY first_seen_utc DESC, reported_date DESC, filing_id ASC"

    matches: List[dict] = []
    for row in conn.execute(sql, params).fetchall():
        r = dict(row)
        matched_by = []
        if r["entity_key"] in target_keys:
            matched_by.append(f"entity_key:{r['entity_key']}")
        for alias_key in extract_alias_keys(r["org_name"], r["entity_key"]):
            if alias_key in target_keys:
                matched_by.append(f"alias:{alias_key}")
        for label, pat in word_patterns:
            if pat.search(r["org_name"]):
                matched_by.append(f"name:{label}")
        if matched_by:
            r["matched_by"] = sorted(set(matched_by))
            matches.append(r)
    return matches


def escape_slack_mrkdwn(text: str) -> str:
    """Prevent Slack <!channel>/<!here> mention injection & link spoofing."""
    s = clean_text(text, max_len=240)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_slack_payload(matches: List[dict], watchlist_name: str = "Vendor Watchlist") -> dict:
    lines = [f"*BreachLedger Alert — {escape_slack_mrkdwn(watchlist_name)}* ({len(matches)} new filing(s))"]
    for m in matches[:15]:
        aff = m.get("affected_total") or m.get("affected_jurisdiction")
        aff_str = f" | Affected: {aff:,}" if isinstance(aff, int) and aff > 0 else ""
        lines.append(
            f"• `{escape_slack_mrkdwn(m['reported_date'])}` [{escape_slack_mrkdwn(m['source_label'])}] "
            f"*{escape_slack_mrkdwn(m['org_name'])}*{aff_str} — {m.get('source_url', '')}"
        )
    if len(matches) > 15:
        lines.append(f"…and {len(matches) - 15} more filing(s).")
    return {"text": "\n".join(lines), "unfurl_links": False}


def format_discord_payload(matches: List[dict], watchlist_name: str = "Vendor Watchlist") -> dict:
    lines = [f"**BreachLedger Alert — {clean_text(watchlist_name, 80)}** ({len(matches)} new filing(s))"]
    for m in matches[:15]:
        aff = m.get("affected_total") or m.get("affected_jurisdiction")
        aff_str = f" | Affected: {aff:,}" if isinstance(aff, int) and aff > 0 else ""
        lines.append(
            f"- `{m['reported_date']}` [{m['source_label']}] **{clean_text(m['org_name'], 120)}**{aff_str} (<{m.get('source_url', '')}>)"
        )
    return {"content": "\n".join(lines)[:1950], "allowed_mentions": {"parse": []}}


def format_webhook_payload(matches: List[dict], watchlist_id: str, watchlist_name: str) -> dict:
    return {
        "event": "breachledger.watchlist.match",
        "sent_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "watchlist_id": watchlist_id,
        "watchlist_name": clean_text(watchlist_name, 120),
        "count": len(matches),
        "filings": [
            {
                "filing_id": m["filing_id"],
                "source": m["source"],
                "source_label": m["source_label"],
                "org_name": m["org_name"],
                "entity_key": m["entity_key"],
                "reported_date": m["reported_date"],
                "first_seen_utc": m["first_seen_utc"],
                "affected_jurisdiction": m["affected_jurisdiction"],
                "affected_total": m["affected_total"],
                "breach_cause": m["breach_cause"],
                "pii_types": m["pii_types"],
                "source_url": m["source_url"],
                "matched_by": m.get("matched_by", []),
            }
            for m in matches
        ],
    }


def sign_payload(body_bytes: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()


def deliver_watchlist_alerts(
    conn: sqlite3.Connection,
    watchlist_id: str,
    watchlist_name: str,
    vendors: List[str],
    channel: str,
    webhook_url: str,
    signing_secret: str = "",
    since_first_seen_utc: str = "",
    dry_run: bool = False,
) -> dict:
    """Match new filings by first_seen_utc and deliver alert payload (with idempotent delivery log)."""
    matches = match_watchlist(
        conn,
        vendors=vendors,
        since_first_seen_utc=since_first_seen_utc,
        watchlist_id=watchlist_id,
    )
    if not matches:
        return {"watchlist_id": watchlist_id, "matched": 0, "status": "no_new_matches"}

    if channel == "slack":
        delivered_batch = matches[:15]
        payload = format_slack_payload(delivered_batch, watchlist_name)
    elif channel == "discord":
        delivered_batch = matches[:15]
        payload = format_discord_payload(delivered_batch, watchlist_name)
    elif channel == "webhook":
        delivered_batch = matches
        payload = format_webhook_payload(delivered_batch, watchlist_id, watchlist_name)
    else:
        raise ValueError(f"Unsupported alert channel: {channel}")

    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "BreachLedger-Alerts/1.0"}
    if signing_secret:
        headers["X-BreachLedger-Signature"] = sign_payload(body, signing_secret)

    if dry_run:
        return {
            "watchlist_id": watchlist_id,
            "matched": len(matches),
            "batch_size": len(delivered_batch),
            "status": "dry_run",
            "signature": headers.get("X-BreachLedger-Signature", ""),
            "payload": payload,
        }

    if not webhook_url.startswith("https://"):
        raise ValueError("webhook_url must use https://")

    req = urllib.request.Request(webhook_url, data=body, headers=headers, method="POST")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            status_code = resp.status
        with conn:
            for m in delivered_batch:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO alert_deliveries (sent_utc, watchlist_id, filing_id, channel, status, detail)
                    VALUES (?, ?, ?, ?, 'sent', ?)
                    """,
                    (now, watchlist_id, m["filing_id"], channel, f"HTTP {status_code}"),
                )
        return {
            "watchlist_id": watchlist_id,
            "matched": len(matches),
            "delivered": len(delivered_batch),
            "remaining": max(0, len(matches) - len(delivered_batch)),
            "status": "sent",
            "http_status": status_code,
        }
    except Exception as exc:
        with conn:
            for m in delivered_batch:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO alert_deliveries (sent_utc, watchlist_id, filing_id, channel, status, detail)
                    VALUES (?, ?, ?, ?, 'error', ?)
                    """,
                    (now, watchlist_id, m["filing_id"], channel, str(exc)[:240]),
                )
        raise
