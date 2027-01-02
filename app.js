/* BreachLedger client UI — strictly uses textContent/DOM APIs (no untrusted innerHTML). */
(function () {
  "use strict";

  const PAGE_SIZE = 50;
  let allRecords = [];
  let totalActiveDb = 0;
  let olderState = "loading"; // loading | ready | failed
  let filtered = [];
  let page = 1;
  let entityIndex = new Map();
  let entityPageSet = new Set();
  let fullEntities = []; // [[ek, org, count, sourcesCsv, latest, maxAff, hasPage, aliases?], ...]
  let fullEntitiesByKey = new Map();
  let fullEntitiesByAlias = new Map();
  let lastScreenMatches = [];
  let lastScreenInputs = [];
  let lastScreenUnmatched = []; // [vendor, "No match" | "Not screened"]
  let uploadedCsvRows = null;
  let uploadedCsvHasHeader = false;

  const SOURCE_LABELS = {
    CA_AG: "CA AG",
    TX_AG: "TX AG",
    WA_AG: "WA AG",
    OR_AG: "OR AG",
    DE_AG: "DE AG",
    SEC_8K_105: "SEC 8-K",
    HHS_OCR: "HHS HIPAA",
  };

  const elQ = document.getElementById("q");
  const elSource = document.getElementById("filter-source");
  const elYear = document.getElementById("filter-year");
  const elMinAff = document.getElementById("filter-min-aff");
  const elBody = document.getElementById("filings-body");
  const elMeta = document.getElementById("result-meta");
  const elPageInfo = document.getElementById("page-info");
  const elPrev = document.getElementById("btn-prev");
  const elNext = document.getElementById("btn-next");

  function fmtInt(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return "—";
    return Number(n).toLocaleString("en-US");
  }

  function bestAffected(r) {
    if (typeof r.at === "number" && r.at > 0) return r.at;
    if (typeof r.aj === "number" && r.aj > 0) return r.aj;
    return null;
  }

  function safeHttps(url) {
    if (!url || typeof url !== "string") return "";
    return url.startsWith("https://") ? url : "";
  }

  function renderStats(stats) {
    document.getElementById("stat-total").textContent = fmtInt(stats.total_filings);
    document.getElementById("stat-entities").textContent = fmtInt(stats.unique_entities);
    document.getElementById("stat-multi").textContent = fmtInt(stats.multi_source_entities);
    const maxDates = (stats.sources || []).map((s) => s.max_date).filter(Boolean).sort();
    document.getElementById("stat-latest").textContent = maxDates.length ? maxDates[maxDates.length - 1] : "—";
    document.getElementById("footer-updated").textContent = "Index generated " + (stats.generated_utc || "");

    const strip = document.getElementById("source-strip");
    strip.textContent = "";
    for (const s of stats.sources || []) {
      const chip = document.createElement("span");
      chip.className = "source-chip";
      const strong = document.createElement("strong");
      strong.textContent = s.source_label;
      chip.appendChild(strong);
      chip.appendChild(
        document.createTextNode(": " + fmtInt(s.count) + " (" + s.min_date + " → " + s.max_date + ")")
      );
      strip.appendChild(chip);
    }
  }

  function applyConfig(cfg) {
    if (!cfg) return;
    const proSection = document.getElementById("watchlist-pro");
    const navPro = document.getElementById("nav-pro-cta");
    const ctaPro = document.getElementById("cta-pro");
    const corr = document.getElementById("correction-link");
    const interest = document.getElementById("alert-interest");

    // Reveal paid Pro checkout ONLY when a verified https MoR checkout URL is configured
    const proHref = safeHttps(cfg.checkout_pro_url);
    if (proHref) {
      ctaPro.href = proHref;
      proSection.hidden = false;
      navPro.hidden = false;
      if (interest) interest.hidden = true;
    } else {
      proSection.hidden = true;
      navPro.hidden = true;
    }
    if (safeHttps(cfg.correction_url)) {
      corr.href = cfg.correction_url;
    }
  }

  function applyFilters() {
    const q = (elQ.value || "").trim().toLowerCase();
    const src = elSource.value;
    const yr = elYear.value;
    const minAff = parseInt(elMinAff.value || "0", 10) || 0;

    filtered = allRecords.filter((r) => {
      if (src && r.s !== src) return false;
      if (yr && (!r.rd || !r.rd.startsWith(yr))) return false;
      if (minAff > 0) {
        const aff = bestAffected(r);
        if (aff === null || aff < minAff) return false;
      }
      if (q) {
        const hay = (
          (r.org || "") + " " +
          (r.cause || "") + " " +
          (r.pii || "") + " " +
          (r.ind || "") + " " +
          (r.rid || "") + " " +
          (r.sl || "")
        ).toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    page = 1;
    renderTable();
  }

  function coverageNote() {
    const loaded = fmtInt(allRecords.length);
    const total = fmtInt(totalActiveDb || allRecords.length);
    if (olderState === "ready") return "all " + loaded + " active filings searched";
    if (olderState === "loading") return "searched latest " + loaded + " of " + total + ", older filings still loading";
    return "searched latest " + loaded + " of " + total + " only, older filings failed to load";
  }

  function indexRecords(records) {
    for (const r of records) {
      allRecords.push(r);
      if (!entityIndex.has(r.ek)) entityIndex.set(r.ek, []);
      entityIndex.get(r.ek).push(r);
    }
  }

  // Older filings arrive after first paint. Keep the reader's page when they do.
  function loadOlder(generatedUtc) {
    fetch("./api/v1/index_older.json?v=" + encodeURIComponent(generatedUtc || ""))
      .then((r) => {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then((older) => {
        // A cached index.json can be one build behind, so drop any filing already loaded
        const have = new Set(allRecords.map((r) => r.id));
        indexRecords((older.records || []).filter((r) => !have.has(r.id)));
        olderState = "ready";
      })
      .catch(() => {
        olderState = "failed";
      })
      .then(() => {
        const keep = page;
        applyFilters();
        page = keep;
        renderTable();
      });
  }

  function renderTable() {
    const total = filtered.length;
    const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    if (page > totalPages) page = totalPages;
    const start = (page - 1) * PAGE_SIZE;
    const slice = filtered.slice(start, start + PAGE_SIZE);

    elMeta.textContent =
      "Showing " + fmtInt(slice.length) + " of " + fmtInt(total) + " matches (" + coverageNote() + ")";
    elPageInfo.textContent = "Page " + page + " of " + totalPages;
    elPrev.disabled = page <= 1;
    elNext.disabled = page >= totalPages;

    elBody.textContent = "";
    if (!slice.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty-cell";
      td.textContent =
        olderState === "ready"
          ? "No official filings match the current filters."
          : "No match so far: " + coverageNote() + ".";
      tr.appendChild(td);
      elBody.appendChild(tr);
      return;
    }

    for (const r of slice) {
      const tr = document.createElement("tr");
      tr.addEventListener("click", (ev) => {
        if (ev.target && ev.target.tagName === "A") return;
        openModal(r);
      });

      const tdDate = document.createElement("td");
      tdDate.className = "mono";
      tdDate.textContent = r.rd || "—";

      const tdSrc = document.createElement("td");
      const pill = document.createElement("span");
      let pillCls = "pill";
      if (r.s === "SEC_8K_105") pillCls += " pill-sec";
      else if (r.s === "HHS_OCR") pillCls += " pill-hhs";
      pill.className = pillCls;
      pill.textContent = r.sl;
      tdSrc.appendChild(pill);

      const tdOrg = document.createElement("td");
      const orgDiv = document.createElement("div");
      orgDiv.className = "org-name";
      orgDiv.textContent = r.org;
      tdOrg.appendChild(orgDiv);
      const related = entityIndex.get(r.ek) || [];
      if (related.length > 1) {
        const sub = document.createElement("div");
        sub.className = "detail-sub";
        const uniqSources = Array.from(new Set(related.map((x) => x.s))).length;
        sub.textContent = related.length + " filings across " + uniqSources + " jurisdiction(s)";
        tdOrg.appendChild(sub);
      }

      const tdAff = document.createElement("td");
      tdAff.className = "num";
      tdAff.textContent = fmtInt(bestAffected(r));

      const tdDet = document.createElement("td");
      const detDiv = document.createElement("div");
      detDiv.className = "detail-sub";
      const bits = [];
      if (r.cause) bits.push(r.cause);
      if (r.ind) bits.push(r.ind);
      if (r.pii) bits.push(r.pii.slice(0, 110) + (r.pii.length > 110 ? "…" : ""));
      detDiv.textContent = bits.length ? bits.join(" · ") : (r.rbd ? "Breach date(s): " + r.rbd : "See official portal");
      tdDet.appendChild(detDiv);

      const tdLink = document.createElement("td");
      const href = safeHttps(r.url);
      if (href) {
        const a = document.createElement("a");
        a.href = href;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.textContent = "Official ↗";
        tdLink.appendChild(a);
      } else {
        tdLink.textContent = "—";
      }

      tr.append(tdDate, tdSrc, tdOrg, tdAff, tdDet, tdLink);
      elBody.appendChild(tr);
    }
  }

  function addField(dl, label, value) {
    if (value === null || value === undefined || value === "") return;
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = String(value);
    dl.append(dt, dd);
  }

  function openModal(r) {
    const modal = document.getElementById("detail-modal");
    document.getElementById("modal-source").textContent = r.sl;
    document.getElementById("modal-title").textContent = r.org;
    const dl = document.getElementById("modal-fields");
    dl.textContent = "";
    addField(dl, "Reported Date", r.rd);
    addField(dl, "Filing / Record ID", r.rid);
    addField(dl, "Breach Start Date", r.bs);
    addField(dl, "Breach End Date", r.be);
    addField(dl, "Date Discovered", r.dd);
    if (typeof r.dw === "number") addField(dl, "Calculated Dwell Time (Start → Discovery)", r.dw + " days");
    if (typeof r.lag === "number") addField(dl, "Calculated Interval (Discovery → Portal Reported)", r.lag + " days");
    addField(dl, "Disclosed Dates (Raw)", r.rbd);
    if (r.aj !== null && r.aj !== undefined) addField(dl, "Jurisdiction Affected", fmtInt(r.aj));
    if (r.at !== null && r.at !== undefined) addField(dl, "Disclosed Total Affected", fmtInt(r.at));
    addField(dl, "Filing Detail / Cause", r.cause);
    addField(dl, "Industry / Sector", r.ind);
    addField(dl, "Disclosed Data Types", r.pii);
    if (r.city || r.st) addField(dl, "Location", [r.city, r.st].filter(Boolean).join(", "));

    const related = (entityIndex.get(r.ek) || []).filter((x) => x.id !== r.id);
    const relWrap = document.getElementById("modal-related-wrap");
    const relList = document.getElementById("modal-related");
    relList.textContent = "";
    if (related.length) {
      relWrap.hidden = false;
      for (const x of related.slice(0, 10)) {
        const li = document.createElement("li");
        li.textContent = x.rd + " — " + x.sl + " (" + x.org + ")";
        relList.appendChild(li);
      }
    } else {
      relWrap.hidden = true;
    }

    const srcLink = document.getElementById("modal-source-link");
    srcLink.href = safeHttps(r.url) || "#";
    const noticeLink = document.getElementById("modal-notice-link");
    const nHref = safeHttps(r.nurl);
    if (nHref) {
      noticeLink.href = nHref;
      noticeLink.hidden = false;
    } else {
      noticeLink.hidden = true;
    }
    const entityLink = document.getElementById("modal-entity-link");
    if (r.ek && entityPageSet.has(r.ek)) {
      entityLink.href = "./entity/" + encodeURIComponent(r.ek) + ".html";
      entityLink.hidden = false;
    } else {
      entityLink.hidden = true;
    }
    modal.hidden = false;
  }

  function closeModal() {
    document.getElementById("detail-modal").hidden = true;
  }

  function csvCell(v) {
    let s = v === null || v === undefined ? "" : String(v);
    if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return '"' + s.replace(/"/g, '""') + '"';
  }

  function exportCsv() {
    const rows = filtered.slice(0, 100);
    const cols = ["reported_date", "source", "org_name", "affected_jurisdiction", "affected_total", "breach_start_date", "breach_cause", "pii_types", "source_url"];
    const lines = [cols.join(",")];
    for (const r of rows) {
      lines.push(
        [r.rd, r.sl, r.org, r.aj ?? "", r.at ?? "", r.bs, r.cause, r.pii, r.url].map(csvCell).join(",")
      );
    }
    const blob = new Blob([lines.join("\n") + "\n"], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "breachledger_preview_" + new Date().toISOString().slice(0, 10) + ".csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  const ALIAS_SPLIT_RE = /(?:[\(\[\-\u2013\u2014]\s*)?(?:\bd\s*[/\.]\s*b\s*[/\.]\s*a\.?|\bdba\b|\bdoing\s+business\s+as\b|\ba\s*[/\.]\s*k\s*[/\.]\s*a\.?|\baka\b|\balso\s+known\s+as\b|\bf\s*[/\.]\s*k\s*[/\.]\s*a\.?|\bfka\b|\bformerly\s+known\s+as\b)(?:\s*:)?(?=\s|$|[\)\],;])/i;
  const QUOTED_PAREN_RE = /\s*\(\s*["']([^"']{1,60})["']\s*\)\s*$/;
  const SHORT_PAREN_RE = /\s*\(\s*([A-Za-z0-9&\-]{3,16})\s*\)\s*$/;
  const ENTITY_TYPE_BOILERPLATE_RE = /,?\s+a\s+[a-z\s]{2,25}(?:corporation|limited\s+liability\s+company|llc|company|partnership)\s*$/i;
  const LEGAL_SUFFIX_RE = /(?:,?\s+(?:inc\.?|incorporated|llc|l\.l\.c\.?|ltd\.?|limited|corp\.?|corporation|co\.?|company|llp|l\.l\.p\.?|lp|l\.p\.?|p\.c\.?|pc|p\.a\.?|pa|pllc|na|n\.a\.?))+\s*$/i;
  const GENERIC_ALIAS_STOPWORDS = new Set([
    "unknown", "the", "and", "inc", "llc", "ltd", "corp", "dba", "aka", "fka",
    "usa", "group", "services", "holdings", "partners", "management", "company",
    "corporation", "healthcare", "medical", "health", "financial", "solutions",
    "systems", "technologies", "international", "american", "national", "united",
    "north", "south", "east", "west", "central", "first", "state", "city", "county",
    "revised", "update", "updated", "amended", "supplemental", "submission",
  ]);

  function trimChars(s, chars) {
    let start = 0;
    let end = s.length;
    while (start < end && chars.includes(s[start])) start += 1;
    while (end > start && chars.includes(s[end - 1])) end -= 1;
    return s.slice(start, end);
  }

  function normalizeAliasClause(text) {
    let s = String(text || "")
      .replace(/\u201c|\u201d/g, '"')
      .replace(/\u2018|\u2019/g, "'")
      .replace(/\(\s*CIK\s+\d+\s*\)/gi, "")
      .replace(/[/\\][A-Z]{2}[/\\]/g, " ")
      .replace(/\s*\(\s*(?:revised|updated?|amended|supplemental)(?:\s+\w+){0,3}\s*\)\s*$/i, "");
    const trimAll = " ,.-;:()[]\"'\t\n\r\u2013\u2014";
    s = trimChars(s, trimAll).replace(ENTITY_TYPE_BOILERPLATE_RE, "");
    s = trimChars(s.toLowerCase(), trimAll);
    let prev = null;
    while (prev !== s) {
      prev = s;
      s = trimChars(s.replace(LEGAL_SUFFIX_RE, ""), trimAll);
    }
    const key = s.replace(/[^a-z0-9]+/g, "").slice(0, 64);
    if (key.length < 3 || GENERIC_ALIAS_STOPWORDS.has(key)) return "";
    return key;
  }

  function extractAliasKeys(orgName, primaryKey) {
    const s = String(orgName || "")
      .replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 240)
      .replace(/\u201c|\u201d/g, '"')
      .replace(/\u2018|\u2019/g, "'");
    const candidates = [];
    const mq = QUOTED_PAREN_RE.exec(s);
    if (mq) {
      candidates.push(mq[1]);
      const sNoq = s.slice(0, mq.index).trim();
      if (!ALIAS_SPLIT_RE.test(sNoq)) candidates.push(sNoq);
    }
    const parts = s.split(ALIAS_SPLIT_RE);
    const trimSoft = " ,.-;:\t\n\r\u2013\u2014";
    const trimAll = " ,.-;:()[]\"'\t\n\r\u2013\u2014";
    if (parts.length >= 2) {
      for (let idx = 0; idx < parts.length; idx += 1) {
        let p = trimChars(parts[idx], trimSoft);
        if (!p) continue;
        while (p.endsWith(")") && (p.split(")").length - 1) > (p.split("(").length - 1)) {
          p = trimChars(p.slice(0, -1), trimSoft);
        }
        const mq2 = QUOTED_PAREN_RE.exec(p);
        if (mq2) {
          candidates.push(mq2[1]);
          p = trimChars(p.slice(0, mq2.index), trimAll);
        } else if (idx >= 1) {
          const ms = SHORT_PAREN_RE.exec(p);
          if (ms && !/^(?:revised|updated?|amended|supplemental|cik\d*)$/i.test(ms[1])) {
            candidates.push(ms[1]);
            p = trimChars(p.slice(0, ms.index), trimAll);
          }
        }
        candidates.push(p);
      }
    }
    const out = [];
    const seen = new Set();
    for (const c of candidates) {
      const k = normalizeAliasClause(c);
      if (k && k !== primaryKey && !seen.has(k)) {
        seen.add(k);
        out.push(k);
      }
    }
    return out;
  }

  // Whole-word match ignoring spaces/punctuation. Mirrors name_contains_key in models.py.
  const nameWordsCache = new Map();
  function nameContainsKey(orgName, key) {
    let words = nameWordsCache.get(orgName);
    if (!words) {
      words = String(orgName || "").toLowerCase().match(/[a-z0-9]+/g) || [];
      words.compact = words.join("");
      nameWordsCache.set(orgName, words);
    }
    const compact = words.compact;
    if (!key || !compact.includes(key)) return false;
    const starts = new Set();
    const ends = new Set();
    let pos = 0;
    for (const w of words) {
      starts.add(pos);
      pos += w.length;
      ends.add(pos);
    }
    for (let at = compact.indexOf(key); at >= 0; at = compact.indexOf(key, at + 1)) {
      if (starts.has(at) && ends.has(at + key.length)) return true;
    }
    return false;
  }

  function normalizeEntityKey(raw) {
    let s = String(raw || "").trim();
    s = s.replace(/\(\s*CIK\s+\d+\s*\)/gi, "");
    s = s.replace(/[/\\][A-Z]{2}[/\\]/g, " ");
    s = s.replace(/\s*\(\s*[A-Z0-9\-\.]{1,8}(?:\s*,\s*[A-Z0-9\-\.]{1,8})*\s*\)\s*$/, "");
    s = s.toLowerCase();
    const dbaParts = s.split(/\bd\/?b\/?a\b|\ba\/?k\/?a\b/);
    if (dbaParts[0] && dbaParts[0].replace(/^[ ,.\-;:]+|[ ,.\-;:]+$/g, "").length >= 4) {
      s = dbaParts[0].replace(/^[ ,.\-;:]+|[ ,.\-;:]+$/g, "");
    }
    const suffixRe = /(?:,?\s+(?:inc\.?|incorporated|llc|l\.l\.c\.?|ltd\.?|limited|corp\.?|corporation|co\.?|company|llp|l\.l\.p\.?|lp|l\.p\.?|p\.c\.?|pc|p\.a\.?|pa|pllc|na|n\.a\.?))+\s*$/i;
    let prev = null;
    while (prev !== s) {
      prev = s;
      s = s.replace(suffixRe, "").replace(/^[ ,.\-;:]+|[ ,.\-;:]+$/g, "");
    }
    return s.replace(/[^a-z0-9]+/g, "").slice(0, 64);
  }

  function parseCsvRows(text) {
    const rows = [];
    let row = [];
    let field = "";
    let inQuotes = false;
    const s = String(text || "").replace(/^\uFEFF/, "");
    for (let i = 0; i < s.length; i++) {
      const ch = s[i];
      if (inQuotes) {
        if (ch === '"') {
          if (s[i + 1] === '"') {
            field += '"';
            i += 1;
          } else {
            inQuotes = false;
          }
        } else {
          field += ch;
        }
      } else if (ch === '"') {
        inQuotes = true;
      } else if (ch === ",") {
        row.push(field.trim());
        field = "";
      } else if (ch === "\n") {
        row.push(field.trim());
        if (row.some((c) => c !== "")) rows.push(row);
        row = [];
        field = "";
      } else if (ch !== "\r") {
        field += ch;
      }
    }
    row.push(field.trim());
    if (row.some((c) => c !== "")) rows.push(row);
    return rows;
  }

  function detectVendorColumn(headers) {
    const preferred = [/vendor.?name/i, /company.?name/i, /org(?:anization)?.?name/i, /^vendor$/i, /^company$/i, /^organization$/i, /^supplier$/i, /^name$/i];
    for (const rx of preferred) {
      const idx = headers.findIndex((h) => rx.test(h.trim()));
      if (idx >= 0) return idx;
    }
    return 0;
  }

  function extractColumnFromCsv(rows, colIdx, hasHeader) {
    const start = hasHeader ? 1 : 0;
    const lines = [];
    for (let i = start; i < rows.length; i++) {
      const val = (rows[i][colIdx] || "").trim();
      if (val) lines.push(val);
    }
    return lines.join("\n");
  }

  function parseVendorInput(rawText) {
    const lines = String(rawText || "").split(/\r?\n/);
    const out = [];
    const seen = new Set();
    let truncatedVendors = 0;
    const headerSkip = new Set(["vendor", "vendor name", "vendor_name", "company", "company name", "organization", "organization name", "name", "supplier"]);
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line) continue;
      if (i === 0 && headerSkip.has(line.toLowerCase())) continue;
      const key = line.toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      if (out.length >= 500) {
        truncatedVendors += 1;
        continue;
      }
      out.push(line);
    }
    return { vendors: out, truncatedVendors };
  }

  function runVendorScreen() {
    const inputEl = document.getElementById("screener-input");
    const metaEl = document.getElementById("screener-meta");
    const wrapEl = document.getElementById("screener-results-wrap");
    const bodyEl = document.getElementById("screener-results-body");
    const btnCsv = document.getElementById("btn-screener-csv");
    const btnWl = document.getElementById("btn-screener-wl");
    const btnClear = document.getElementById("btn-screener-clear");

    const parsed = parseVendorInput(inputEl.value);
    const vendors = parsed.vendors;
    lastScreenInputs = vendors;
    if (!vendors.length) {
      metaEl.textContent = "Enter at least one vendor name (one per line) to screen.";
      wrapEl.hidden = true;
      btnCsv.hidden = true;
      btnWl.hidden = true;
      btnClear.hidden = true;
      return;
    }
    if (!fullEntities.length) {
      metaEl.textContent = "Full entity directory is still loading — please try again in a moment.";
      return;
    }

    const PARTIAL_CAP = 5;
    const matches = [];
    lastScreenUnmatched = [];
    let matchedVendorCount = 0;
    let partialCappedVendors = 0;
    for (const v of vendors) {
      const ek = normalizeEntityKey(v);
      if (!ek) {
        lastScreenUnmatched.push([v, "Not screened"]);
        continue;
      }
      const seenKeysForVendor = new Set();
      let vendorMatched = false;

      const exact = fullEntitiesByKey.get(ek);
      if (exact) {
        vendorMatched = true;
        seenKeysForVendor.add(exact[0]);
        matches.push({ vendor: v, matchType: "Exact", row: exact });
      }
      const aliasHits = fullEntitiesByAlias.get(ek) || [];
      for (const ent of aliasHits) {
        if (seenKeysForVendor.has(ent[0])) continue;
        vendorMatched = true;
        seenKeysForVendor.add(ent[0]);
        matches.push({ vendor: v, matchType: "Alias – review", row: ent });
      }
      // Also run contains search even when an exact match exists (e.g. "Conduent" -> "Conduent Business Services, LLC")
      if (ek.length >= 4) {
        let partialCount = 0;
        let hasMore = false;
        for (const ent of fullEntities) {
          if (seenKeysForVendor.has(ent[0])) continue;
          if (nameContainsKey(ent[1], ek)) {
            if (partialCount < PARTIAL_CAP) {
              vendorMatched = true;
              seenKeysForVendor.add(ent[0]);
              matches.push({ vendor: v, matchType: "Contains", row: ent });
              partialCount += 1;
            } else {
              hasMore = true;
              break;
            }
          }
        }
        if (hasMore) partialCappedVendors += 1;
      }
      if (vendorMatched) matchedVendorCount += 1;
      else lastScreenUnmatched.push([v, "No match"]);
    }

    lastScreenMatches = matches;
    const totalFilingsMatched = matches.reduce((acc, m) => acc + (m.row[2] || 0), 0);
    const notes = [];
    if (parsed.truncatedVendors > 0) {
      notes.push(parsed.truncatedVendors + " additional vendor(s) omitted (500-vendor limit)");
    }
    if (partialCappedVendors > 0) {
      notes.push("contains matches capped at " + PARTIAL_CAP + " per vendor for " + partialCappedVendors + " query(s)");
    }
    metaEl.textContent =
      matchedVendorCount + " of " + vendors.length + " vendor(s) matched (" +
      matches.length + " organization match(es), " + fmtInt(totalFilingsMatched) +
      " official filing(s)) against " + fmtInt(fullEntities.length) + " indexed organizations." +
      (notes.length ? " Note: " + notes.join("; ") + "." : "");

    bodyEl.textContent = "";
    btnClear.hidden = false;
    btnWl.hidden = false;
    btnCsv.hidden = false;
    if (!matches.length) {
      wrapEl.hidden = false;
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "empty-cell";
      td.textContent = "No matching public filings found across the 7 indexed US portals for these vendor names.";
      tr.appendChild(td);
      bodyEl.appendChild(tr);
      return;
    }

    wrapEl.hidden = false;
    for (const m of matches) {
      const [ek, org, cnt, srcsCsv, latest, maxAff, hasPage] = m.row;
      const tr = document.createElement("tr");

      const tdV = document.createElement("td");
      tdV.textContent = m.vendor;

      const tdType = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = "pill" + (m.matchType === "Exact" ? " pill-hhs" : " pill-sec");
      badge.textContent = m.matchType;
      tdType.appendChild(badge);

      const tdOrg = document.createElement("td");
      tdOrg.className = "org-name";
      tdOrg.textContent = org;

      const tdCnt = document.createElement("td");
      tdCnt.className = "num";
      tdCnt.textContent = fmtInt(cnt);

      const tdSrc = document.createElement("td");
      const niceSrcs = String(srcsCsv || "")
        .split(",")
        .filter(Boolean)
        .map((c) => SOURCE_LABELS[c] || c)
        .join(", ");
      tdSrc.textContent = niceSrcs;

      const tdLat = document.createElement("td");
      tdLat.className = "mono";
      tdLat.textContent = latest || "—";

      const tdAff = document.createElement("td");
      tdAff.className = "num";
      tdAff.textContent = fmtInt(maxAff);

      const tdAct = document.createElement("td");
      if (hasPage) {
        const a = document.createElement("a");
        a.href = "./entity/" + encodeURIComponent(ek) + ".html";
        a.textContent = "Entity Page →";
        tdAct.appendChild(a);
      } else if (entityIndex.has(ek)) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm btn-ghost";
        btn.textContent = "Filter";
        btn.addEventListener("click", () => {
          elQ.value = org;
          applyFilters();
          elQ.scrollIntoView({ behavior: "smooth", block: "center" });
        });
        tdAct.appendChild(btn);
      } else {
        const span = document.createElement("span");
        span.className = "muted";
        span.textContent = "Archive (2024+)";
        tdAct.appendChild(span);
      }

      tr.append(tdV, tdType, tdOrg, tdCnt, tdSrc, tdLat, tdAff, tdAct);
      bodyEl.appendChild(tr);
    }
  }

  function exportScreenerCsv() {
    if (!lastScreenInputs.length) return;
    const cols = [
      "vendor_input",
      "match_type",
      "official_org_name",
      "normalized_key",
      "filings_count",
      "jurisdictions",
      "latest_reported_date",
      "max_disclosed_affected",
      "entity_page_url",
    ];
    const lines = [cols.join(",")];
    const base = window.location.origin + window.location.pathname.replace(/\/[^/]*$/, "");
    for (const m of lastScreenMatches) {
      const [ek, org, cnt, srcsCsv, latest, maxAff, hasPage] = m.row;
      const pageUrl = hasPage ? base + "/entity/" + encodeURIComponent(ek) + ".html" : "";
      lines.push([m.vendor, m.matchType, org, ek, cnt, srcsCsv, latest, maxAff ?? "", pageUrl].map(csvCell).join(","));
    }
    for (const [vendor, status] of lastScreenUnmatched) {
      lines.push([vendor, status, "", "", status === "No match" ? 0 : "", "", "", "", ""].map(csvCell).join(","));
    }
    const blob = new Blob([lines.join("\n") + "\n"], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "breachledger_vendor_screen_" + new Date().toISOString().slice(0, 10) + ".csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function exportWatchlistJson() {
    if (!lastScreenInputs.length) return;
    const payload = {
      watchlist_id: "vendor-portfolio-" + new Date().toISOString().slice(0, 10),
      watchlist_name: "Vendor Portfolio Watchlist",
      channel: "webhook",
      webhook_url: "https://YOUR_WEBHOOK_OR_SLACK_URL_HERE",
      vendors: lastScreenInputs,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2) + "\n"], { type: "application/json;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "breachledger_watchlist.json";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  const elScreenerCol = document.getElementById("screener-col");
  elScreenerCol.addEventListener("change", () => {
    if (!uploadedCsvRows) return;
    const colIdx = parseInt(elScreenerCol.value, 10) || 0;
    document.getElementById("screener-input").value = extractColumnFromCsv(uploadedCsvRows, colIdx, uploadedCsvHasHeader);
    runVendorScreen();
  });

  document.getElementById("btn-screener-run").addEventListener("click", runVendorScreen);
  document.getElementById("btn-screener-csv").addEventListener("click", exportScreenerCsv);
  document.getElementById("btn-screener-wl").addEventListener("click", exportWatchlistJson);
  document.getElementById("btn-screener-sample").addEventListener("click", () => {
    uploadedCsvRows = null;
    elScreenerCol.hidden = true;
    document.getElementById("screener-input").value = "Vagaro\nConduent\nQuest Diagnostics\nErnst & Young\nTrueBlue\nDeloitte";
    runVendorScreen();
  });
  document.getElementById("btn-screener-clear").addEventListener("click", () => {
    uploadedCsvRows = null;
    elScreenerCol.hidden = true;
    document.getElementById("screener-input").value = "";
    document.getElementById("screener-results-wrap").hidden = true;
    document.getElementById("btn-screener-csv").hidden = true;
    document.getElementById("btn-screener-wl").hidden = true;
    document.getElementById("btn-screener-clear").hidden = true;
    document.getElementById("screener-meta").textContent = "Screens against the full 2024+ entity directory across all 7 official portals.";
    lastScreenMatches = [];
    lastScreenInputs = [];
    lastScreenUnmatched = [];
  });
  document.getElementById("screener-file").addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const raw = String(reader.result || "");
      const isCsv = file.name.toLowerCase().endsWith(".csv") || raw.includes(",");
      if (isCsv) {
        const rows = parseCsvRows(raw);
        if (rows.length && rows[0].length > 1) {
          uploadedCsvRows = rows;
          const firstRow = rows[0];
          const looksLikeHeader = firstRow.some((h) => /vendor|company|org|name|supplier|id|domain|state|city/i.test(h));
          uploadedCsvHasHeader = looksLikeHeader;
          elScreenerCol.textContent = "";
          for (let c = 0; c < firstRow.length; c++) {
            const opt = document.createElement("option");
            opt.value = String(c);
            opt.textContent = "Col " + (c + 1) + (looksLikeHeader ? ": " + firstRow[c].slice(0, 28) : " (" + firstRow[c].slice(0, 24) + ")");
            elScreenerCol.appendChild(opt);
          }
          const bestCol = looksLikeHeader ? detectVendorColumn(firstRow) : 0;
          elScreenerCol.value = String(bestCol);
          elScreenerCol.hidden = false;
          document.getElementById("screener-input").value = extractColumnFromCsv(rows, bestCol, looksLikeHeader);
          runVendorScreen();
          return;
        }
      }
      uploadedCsvRows = null;
      elScreenerCol.hidden = true;
      document.getElementById("screener-input").value = raw;
      runVendorScreen();
    };
    reader.readAsText(file);
    ev.target.value = "";
  });

  document.getElementById("modal-close").addEventListener("click", closeModal);
  document.getElementById("modal-backdrop").addEventListener("click", closeModal);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeModal();
  });
  elQ.addEventListener("input", applyFilters);
  elSource.addEventListener("change", applyFilters);
  elYear.addEventListener("change", applyFilters);
  elMinAff.addEventListener("change", applyFilters);
  document.getElementById("btn-export-csv").addEventListener("click", exportCsv);
  document.getElementById("btn-reset").addEventListener("click", () => {
    elQ.value = "";
    elSource.value = "";
    elYear.value = "";
    elMinAff.value = "0";
    applyFilters();
  });
  elPrev.addEventListener("click", () => {
    if (page > 1) {
      page -= 1;
      renderTable();
      elQ.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  });
  elNext.addEventListener("click", () => {
    page += 1;
    renderTable();
    elQ.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  Promise.all([
    fetch("./api/v1/stats.json").then((r) => r.json()),
    fetch("./api/v1/index.json").then((r) => r.json()),
    fetch("./api/v1/config.json").then((r) => r.json()).catch(() => null),
    fetch("./api/v1/entity_index.json").then((r) => r.json()).catch(() => null),
  ])
    .then(([stats, idx, cfg, entIdx]) => {
      renderStats(stats);
      applyConfig(cfg);
      indexRecords(idx.records || []);
      totalActiveDb = idx.total_active_db || allRecords.length;
      if (totalActiveDb <= allRecords.length) olderState = "ready";
      entityPageSet = new Set(idx.entity_pages || []);
      if (entIdx && Array.isArray(entIdx.entities)) {
        fullEntities = entIdx.entities;
        fullEntitiesByKey = new Map();
        fullEntitiesByAlias = new Map();
        for (const e of fullEntities) {
          fullEntitiesByKey.set(e[0], e);
          const aliases = Array.isArray(e[7]) ? e[7] : extractAliasKeys(e[1], e[0]);
          for (const a of aliases) {
            if (!fullEntitiesByAlias.has(a)) fullEntitiesByAlias.set(a, []);
            fullEntitiesByAlias.get(a).push(e);
          }
        }
      }
      applyFilters();
      if (olderState === "loading") loadOlder(idx.generated_utc);
    })
    .catch((err) => {
      elMeta.textContent = "Failed to load filings index: " + err;
    });
})();
