#!/usr/bin/env python3
"""After writing: are the article's hard facts in the material pack? No model, a second or two.

It pulls the facts an article most often gets wrong — model codes, standard numbers,
certifications, sizes and ratings, numbers with units, years, percentages — and looks each one
up in the pack kb_lookup.py made for this article. What counts as such a fact comes from
assets/check-rules.json: a common layer, the project's industries (kb-config.json vocabularies,
all of them when none is named), the project's own "check" entries, and units and standard
prefixes its own knowledge pages use at least three times. What it reports:

  not in the pack          the writer may have invented it, or taken it from memory
  only in 口径避坑          the pack said not to state it as fact
  only in 原文里搜到的       taken from material nobody has curated yet; check it
  competitor names          kb-config.json deny_terms appearing in the article

A fact found elsewhere in the knowledge base (with --vault) is marked so: the pack simply did
not include it. The result is a short list of reminders for the delivery note; it does not
block delivery unless --strict is given.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from html import unescape
from pathlib import Path
from typing import Any

from kb_common import write_text
from sections import load_dictionary


ZONES = (("三、口径避坑", "需核实"), ("原文里搜到的", "未整理"))
RULES = Path(__file__).resolve().parents[1] / "assets" / "check-rules.json"
KINDS = ("units", "standards", "certificates", "ratings", "patterns", "codes")
LEARNED_FILE = Path("05_数据与审核/70_构建状态/check-learned.json")
COMMON_SERIES_STOPWORDS = {
    "LED", "LCD", "OLED", "IPS", "FHD", "UHD", "QHD", "USB", "HDMI", "VGA", "DVI", "WIFI", "LAN", "WAN",
    "CPU", "GPU", "RAM", "ROM", "SSD", "HDD", "DDR", "NFC", "POS", "OEM", "ODM", "NEW", "PRO", "MAX",
    "MIN", "MINI", "STD", "FAQ", "PDF", "PPT", "DOC", "DOCX", "XLS", "XLSX", "URL", "SEO", "B2B", "B2C", "RGB",
    "CMYK", "AND", "FOR", "THE", "WITH", "ALL", "ONE", "TWO", "USE", "OUT", "END", "TOP", "LOW", "HIGH",
    "DIY", "VIP", "APP", "API", "SDK", "IOS", "ETC", "USA", "EUR", "CHN", "RMB", "USD", "MOQ", "FOB",
    "CIF", "EXW", "DDP", "SKU", "ERP", "CRM", "SOP", "KPI", "ROI", "GEO", "CTA", "RFQ", "ADA", "CNC",
    "PCB", "SMT", "PVA", "PVC", "PVDF", "EPDM", "TPV", "POM", "SUS", "PTFE", "FEP", "PFA", "PEEK",
    "NBR", "FKM", "ABS", "PET", "PBT", "GMP", "CIP", "SIP", "FAT", "SAT", "PLC", "HMI", "VFD", "PID",
    "TOC", "TDS", "COD", "BOD", "VOC", "FDA", "ISO", "DIN", "JIS", "ANSI", "ASME", "ASTM",
}
YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
# Words that follow numbers in prose and are not units, when collecting a project's own units.
NOT_UNITS = {"to", "and", "or", "of", "for", "the", "with", "at", "by", "x", "a", "an", "is", "are", "from", "per", "page",
             "pages", "series", "type", "types", "no", "nos", "pc", "th", "st", "nd", "rd", "vs", "times", "models", "items"}
HARVEST_MIN = 3
# Equivalent Chinese / English / plural units after a digit, so Chinese packs match English articles.
UNIT_ALIASES = (
    ("个月", "month"), ("months", "month"),
    ("years", "year"), ("年", "year"),
    ("days", "day"), ("天", "day"),
    ("小时", "hour"), ("hours", "hour"),
    ("分钟", "min"),
    ("毫米", "mm"), ("厘米", "cm"), ("米", "m"),
    ("千克", "kg"), ("公斤", "kg"), ("克", "g"),
    ("tons", "ton"), ("吨", "ton"),
    ("inches", "inch"), ("sets", "set"),
)
IN_PROSE = r"(?!\s+(?:the|a|an|\d+|stock|total|our|this|that|service|use|operation|general|fact|addition|practice)\b)"


def vault_body(vault: Path) -> str:
    text = []
    for root in ("03_正式知识/10_客户知识", "03_正式知识/20_外部公共知识"):
        for page in sorted((vault / root).rglob("*.md")) if (vault / root).is_dir() else []:
            page_text = page.read_text(encoding="utf-8", errors="replace")
            if re.search(r"(?m)^source_refresh_required:\s*true\s*$", page_text.split("\n---\n", 1)[0]):
                continue
            text.append(re.sub(r"!?\[\[[^\]]*\]\]", " ", page_text))
    return "\n".join(text)


def detect_industries(body: str, industries: dict[str, dict[str, Any]], common: dict[str, Any] | None = None) -> list[str]:
    """Pick the industry groups whose own exclusive markers appear in this vault (at least 2)."""
    common = common or {}
    fields = ("ratings", "standards", "certificates", "units")
    shared = {k: {str(x).casefold() for x in common.get(k) or []} for k in fields}
    seen: dict[tuple[str, str], int] = {}
    for group in industries.values():
        for kind in fields:
            for item in {str(x).casefold() for x in group.get(kind) or []}:
                seen[(kind, item)] = seen.get((kind, item), 0) + 1
    exclusive = lambda kind, item: item.casefold() not in shared[kind] and seen.get((kind, item.casefold())) == 1
    matched = []
    for name, group in industries.items():
        hits = 0
        for rating in group.get("ratings") or []:
            if exclusive("ratings", rating) and re.search(rf"(?i)\b{fragment(rating)}\s?\d", body):
                hits += 1
        for std in group.get("standards") or []:
            if exclusive("standards", std) and re.search(rf"\b{fragment(std)}\s?-?\s?[A-Z]{{0,2}}\d", body):
                hits += 1
        for cert in group.get("certificates") or []:
            if exclusive("certificates", cert) and re.search(rf"(?<![A-Za-z])(?:{fragment(cert)})(?![A-Za-z])", body):
                hits += 1
        for unit in group.get("units") or []:
            if len(unit) >= 2 and exclusive("units", unit) and re.search(rf"(?i)(?<![\w.])\d+(?:[.,]\d+)?\s?{fragment(unit)}(?![A-Za-z])", body):
                hits += 1
        if hits >= 2:
            matched.append(name)
    return matched


def load_rules(config: dict[str, Any] | None = None, vault: Path | None = None) -> dict[str, list[str]]:
    """common + the project's industries (auto-detected from the vault when none is named) + own terms."""
    config = config or {}
    table = json.loads(RULES.read_text(encoding="utf-8"))
    own = config.get("check") if isinstance(config.get("check"), dict) else {}
    named = {str(v) for v in [*(config.get("vocabularies") or []), *(own.get("industries") or [])]}
    body = vault_body(vault) if vault else ""
    if not named and body:
        named = set(detect_industries(body, table["industries"], table["common"]))
    industries = [v for k, v in table["industries"].items() if k in named] or list(table["industries"].values())
    rules = {kind: list(dict.fromkeys([*table["common"].get(kind, []), *(i for group in industries for i in group.get(kind, [])),
                                       *own.get(kind, [])])) for kind in KINDS}
    if vault:
        dict_check = load_dictionary(vault).get("check") or {}
        for kind in KINDS:
            rules[kind] = list(dict.fromkeys([*rules[kind], *(str(v) for v in dict_check.get(kind) or [] if str(v).strip())]))
        learned = sync_learned_rules(vault, rules, config, body=body)
        rules["units"] = list(dict.fromkeys([*rules["units"], *learned["units"]]))
        rules["codes"] = list(dict.fromkeys([*rules["codes"], *learned["codes"]]))
        rules["series"] = list(dict.fromkeys(learned["series"]))
    else:
        rules["series"] = []
    return rules


def harvest_series(vault: Path, rules: dict[str, list[str]], config: dict[str, Any], body: str | None = None) -> list[str]:
    """Collect project-specific standalone series/model tokens (e.g. XMY, DS50) from products config and headings."""
    known = {
        str(x).casefold()
        for k in ("standards", "certificates", "ratings", "units", "codes")
        for x in (rules.get(k) or [])
    } | {str(t).casefold() for t in (config.get("own_terms") or [])} | {w.casefold() for w in COMMON_SERIES_STOPWORDS}

    candidates: dict[str, int] = {}
    token_re = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9-]{2,18}(?![A-Za-z0-9])")

    def scan_text(txt: str, weight: int) -> None:
        for m in token_re.finditer(txt):
            tok = m.group(0).strip("-")
            if len(tok) < 3 or tok.casefold() in known or tok.isdigit():
                continue
            candidates[tok] = candidates.get(tok, 0) + weight

    for prod in config.get("products") or []:
        if not isinstance(prod, dict):
            continue
        for field in (prod.get("name"), *(prod.get("aliases") or []), *(prod.get("models") or [])):
            if isinstance(field, str) and field.strip():
                scan_text(field, HARVEST_MIN)

    cust_dir = vault / "03_正式知识/10_客户知识"
    if cust_dir.is_dir():
        for page in sorted(cust_dir.rglob("*.md")):
            scan_text(page.stem, 2)
            for line in page.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lstrip().startswith("#"):
                    scan_text(line, 2)
    elif body:
        for line in body.splitlines():
            if line.lstrip().startswith("#"):
                scan_text(line, 2)

    return [tok for tok, score in candidates.items() if score >= HARVEST_MIN]


def sync_learned_rules(vault: Path, rules: dict[str, list[str]], config: dict[str, Any],
                       body: str | None = None) -> dict[str, list[str]]:
    """Load, incrementally harvest, and persist project-only learned terms in 05_数据与审核/70_构建状态/check-learned.json."""
    learned_path = vault / LEARNED_FILE
    existing: dict[str, list[str]] = {"units": [], "codes": [], "series": []}
    if learned_path.is_file():
        try:
            raw = json.loads(learned_path.read_text(encoding="utf-8"))
            for k in existing:
                if isinstance(raw.get(k), list):
                    existing[k] = [str(x) for x in raw[k] if str(x).strip()]
        except Exception:
            pass
    units, codes = harvest(vault, rules, config, body=body)
    series = harvest_series(vault, rules, config, body=body)
    stop_folded = {w.casefold() for w in COMMON_SERIES_STOPWORDS}
    merged = {
        "units": list(dict.fromkeys([*existing["units"], *units])),
        "codes": list(dict.fromkeys([*existing["codes"], *codes])),
        "series": [s for s in dict.fromkeys([*existing["series"], *series]) if s.casefold() not in stop_folded],
    }
    if learned_path.parent.is_dir() and merged != existing:
        try:
            write_text(learned_path, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
        except OSError:
            pass
    return merged


def harvest(vault: Path, rules: dict[str, list[str]], config: dict[str, Any], body: str | None = None) -> tuple[list[str], list[str]]:
    """Units, and prefixes of numbered codes (model series, material grades such as SS304, local
    standards), that this client's own pages use at least three times."""
    body = vault_body(vault) if body is None else body
    known_units = {u.casefold() for u in rules["units"]}
    own = {t.casefold() for t in [*(config.get("own_terms") or []), *(config.get("style_prefixes") or [])]}
    units: dict[str, int] = {}
    for match in re.finditer(r"(?<![\w.])\d+(?:[.,]\d+)?\s?([A-Za-z][A-Za-z/²³·()]{0,6})(?![A-Za-z])", body):
        unit = match.group(1)
        # An all-capital word after a number is usually a name ("2009 YIFA"), not a unit.
        if unit.casefold() in known_units or unit.casefold() in NOT_UNITS or unit.casefold() in own or (unit.isalpha() and unit.isupper()):
            continue
        units[unit] = units.get(unit, 0) + 1
    known_prefixes = {s.casefold() for s in [*rules["standards"], *rules["ratings"], *rules["codes"]]} | own
    standards: dict[str, int] = {}
    for match in re.finditer(r"\b([A-Z][A-Z/]{1,5})\s?-?\d{2,5}\b", body):
        prefix = match.group(1).rstrip("/")
        if prefix.casefold() not in known_prefixes and not any(prefix.casefold().startswith(p) for p in own if p):
            standards[prefix] = standards.get(prefix, 0) + 1
    return ([u for u, n in units.items() if n >= HARVEST_MIN], [s for s, n in standards.items() if n >= HARVEST_MIN])


def fragment(item: str) -> str:
    """A literal term, with any space optional; an entry carrying a backslash or ? is already a regex."""
    if "\\" in item or "?" in item:
        return item
    return r"\s?".join(re.escape(part) for part in item.split(" "))


def compiled(rules: dict[str, list[str]], prefixes: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    def alternatives(items: list[str]) -> str:
        return "|".join(fragment(i) for i in sorted(items, key=len, reverse=True))

    found: list[tuple[str, re.Pattern[str]]] = []
    all_prefixes = list(dict.fromkeys([*prefixes, *(rules.get("series") or [])]))
    if all_prefixes:
        found.append(("型号", re.compile(r"\b(?:" + "|".join(sorted(map(re.escape, all_prefixes), key=len, reverse=True))
                                        + r")[\s-]?[A-Z]?-?\d{2,4}[A-Z]{0,4}(?:-\d+)?\b")))
        standalone = [p for p in all_prefixes if len(p) >= 3 and re.fullmatch(r"[A-Z0-9-]{3,18}", p)]
        if standalone:
            found.append(("型号", re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(sorted(map(re.escape, standalone), key=len, reverse=True)) + r")(?![A-Za-z0-9])")))
    if rules["standards"]:
        found.append(("标准", re.compile(r"\b(?:" + alternatives(rules["standards"]) + r")\s?-?\s?[A-Z]{0,2}\d[\w.]*(?:[-/]\d[\w.]*)*")))
    if rules["certificates"]:
        found.append(("认证", re.compile(r"(?<![A-Za-z])(?:" + alternatives(rules["certificates"]) + r")(?![A-Za-z])")))
    if rules["ratings"]:
        found.append(("规格", re.compile(r"(?i)\b(?:" + alternatives(rules["ratings"]) + r")\s?\d{1,4}\b")))
    found.extend(("规格", re.compile(p)) for p in rules["patterns"])
    if rules["codes"]:
        found.append(("编号", re.compile(r"\b(?:" + alternatives(rules["codes"]) + r")[\s-]?\d{2,5}[A-Z]{0,3}\b")))
    if rules["units"]:
        single = [u for u in rules["units"] if len(u) == 1 and u.isascii() and u.isalpha()]
        has_quote = '"' in rules["units"]
        has_in = any(u.casefold() == "in" for u in rules["units"])
        regular = [u for u in rules["units"] if u not in single and u != '"' and u.casefold() != "in"]
        if regular:
            found.append(("数字", re.compile(r"(?i)(?<![\w.])[-−+]?\d+(?:[.,]\d+)?[\s-]?(?:" + alternatives(regular) + r")(?![A-Za-z])")))
        if single:
            # Case-sensitive so "3 a day" does not match Amperes, and "2020s" stays a year, not seconds.
            found.append(("数字", re.compile(r"(?<![\w.])(?!(?:19|20)\d{2}s(?![A-Za-z]))[-−+]?\d+(?:[.,]\d+)?[\s-]?(?:"
                                             + alternatives(single) + r")(?![A-Za-z])")))
        if has_in:
            found.append(("数字", re.compile(r"(?<![\w.])[-−+]?\d+(?:[.,]\d+)?[\s-]?in(?![A-Za-z])" + IN_PROSE)))
        if has_quote:
            # Closing quotes around a number ("150") are not inches.
            found.append(("数字", re.compile(r'(?<![\w."])[-−+]?\d+(?:[.,]\d+)?"(?![A-Za-z0-9])')))
    found.append(("年份", YEAR))
    return found


def read_article(path: Path) -> str:
    """Markdown or text as is; a .docx through its document XML, tables included."""
    if path.suffix.casefold() != ".docx":
        return path.read_text(encoding="utf-8", errors="replace")
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml").decode("utf-8", errors="replace")
    paragraphs = re.findall(r"(?s)<w:p[ >].*?</w:p>", xml)
    return "\n".join(unescape("".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", p))) for p in paragraphs)


def norm(text: str) -> str:
    text = (text.replace("℃", "°c").replace("℉", "°f").replace("−", "-").replace("–", "-")
            .replace("—", "-").replace("～", "~").replace("×", "x"))
    text = re.sub(r"(\d)\s*\*\s*(\d)", r"\1x\2", text)
    text = re.sub(r"(\d)-(?=months?|years?|days?|hours?)", r"\1", text, flags=re.I)  # "24-month" is "24 month".
    text = re.sub(r"\s+", "", text).casefold()
    for old, new in UNIT_ALIASES:
        text = re.sub(r"(\d)" + re.escape(old) + (r"(?![a-z])" if old.isascii() else ""), r"\1" + new, text)
    return text


WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’.-][A-Za-z0-9]+)*|[\u4e00-\u9fff]")
_BODY_TRANS = str.maketrans({"℃": "°c", "℉": "°f", "–": "-", "—": "-", "−": "-", "～": "~", "×": "x", "“": '"', "”": '"', "’": "'", "‘": "'"})


def clean_body_text(article: str) -> str:
    """Strip frontmatter, Markdown headings/links/formatting for body word counts."""
    text = re.sub(r"\A---\s*\n.*?\n---\s*(?:\n|$)", "", article, flags=re.S)
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or re.match(r"^#{1,6}\s+", line):
            continue
        if line.startswith("|") and set(line.replace("|", "").strip()) <= set("-: "):
            continue
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"[`*_~]+", "", line)
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|") if c.strip()]
            line = " ".join(cells)
        else:
            line = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", line)
        line = line.strip()
        if line:
            out.append(line)
    return "\n".join(out)


def count_words(text: str) -> int:
    return len(WORD_RE.findall(text))


def body_word_citation_stats(article: str, verified_quotes: list[str]) -> dict[str, Any]:
    """Compute non-overlapping word-level citation ratio against the cleaned article body."""
    cleaned = clean_body_text(article)
    total_words = count_words(cleaned)
    norm_chars: list[str] = []
    pos_map: list[int] = []
    for idx, ch in enumerate(cleaned):
        for mch in ch.translate(_BODY_TRANS).casefold():
            if not mch.isspace():
                norm_chars.append(mch)
                pos_map.append(idx)
    body_compact = "".join(norm_chars)

    spans: list[tuple[int, int]] = []
    for quote in verified_quotes:
        q_compact = re.sub(r"\s+", "", quote.translate(_BODY_TRANS).casefold())
        if not q_compact:
            continue
        pos = body_compact.find(q_compact)
        if pos != -1:
            spans.append((pos_map[pos], pos_map[pos + len(q_compact) - 1] + 1))

    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    cited_words = min(total_words, sum(count_words(cleaned[a:b]) for a, b in merged))
    word_rate = f"{round(cited_words / total_words * 100)}%" if total_words else "0%"
    return {"total_words": total_words, "cited_words": cited_words, "word_rate": word_rate}


_TABLE_UNIT_CELL_RE = re.compile(
    r"^(?:%|℃|℉|°[CF]|mm|cm|m|m²|m2|m³|m3|kg|g|t|ton|L|ml|kw|kW|W|V|Hz|A|Pa|kPa|MPa|bar|psi|rpm|h|hr|min|s|"
    r"kg\s*/\s*h|m³\s*/\s*h|m3\s*/\s*h|L\s*/\s*h|W\s*/\s*m²|g\s*/\s*m²|gsm)$",
    re.I,
)
_HEADER_UNIT_RE = re.compile(
    r"[（(]\s*(%|℃|℉|°[CF]|mm|cm|m|m²|m2|m³|m3|kg|g|t|ton|L|ml|kw|kW|W|V|Hz|A|Pa|kPa|MPa|bar|psi|rpm|h|hr|min|s|"
    r"kg\s*/\s*h|m³\s*/\s*h|m3\s*/\s*h|L\s*/\s*h|W\s*/\s*m²|g\s*/\s*m²|gsm)\s*[）)]",
    re.I,
)
_TABLE_ID_CELL_RE = re.compile(r"^(?:\[[A-Za-z]+\d+\]|[A-Za-z]+\d+|编号)$")
_TABLE_NUM_RANGE_RE = re.compile(r"(?<![A-Za-z0-9.])([-+]?\d+(?:[.,]\d+)?)(?:\s*[-~～–—]\s*([-+]?\d+(?:[.,]\d+)?))?(?![A-Za-z0-9.%])")


def _split_md_row(line: str) -> list[str]:
    cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
    if cells and _TABLE_ID_CELL_RE.fullmatch(cells[0]):
        cells = cells[1:]
    return cells


def _is_md_separator(cells: list[str]) -> bool:
    return bool(cells) and all(set(c) <= set("-: ") for c in cells)


def _is_unit_row(cells: list[str]) -> bool:
    non_empty = [c for c in cells if c]
    if len(non_empty) < 2:
        return False
    hits = sum(1 for c in non_empty if _TABLE_UNIT_CELL_RE.fullmatch(c))
    return hits >= 2 and hits / len(non_empty) >= 0.6


def expand_table_units(text: str) -> str:
    """Attach column units from Markdown table header/unit rows to numeric cells in the same column.

    For example, a unit row `| | mm | % | % |` followed by `| MJY30-4 | 1700 | 20-80 | 0.2-5 |`
    appends `1700mm 20-80% 20% 80% 0.2-5% 0.2% 5%` to that row's searchable text without cross-column leakage.
    """
    out: list[str] = []
    col_units: list[str] = []
    in_table = False
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            in_table = False
            col_units = []
            out.append(line)
            continue
        cells = _split_md_row(line)
        if _is_md_separator(cells):
            out.append(line)
            continue
        if _is_unit_row(cells):
            col_units = [re.sub(r"\s+", "", c) if _TABLE_UNIT_CELL_RE.fullmatch(c) else "" for c in cells]
            in_table = True
            out.append(line)
            continue
        if not in_table:
            in_table = True
            col_units = [
                re.sub(r"\s+", "", m.group(1)) if (m := _HEADER_UNIT_RE.search(c)) else ""
                for c in cells
            ]
            out.append(line)
            continue
        if col_units and len(cells) == len(col_units):
            # A new header row inside the same contiguous block (e.g. concatenated cited items from two tables)
            # may carry bracketed units or reset before a subsequent unit row.
            header_units = [
                re.sub(r"\s+", "", m.group(1)) if (m := _HEADER_UNIT_RE.search(c)) else ""
                for c in cells
            ]
            if any(header_units) and not any(re.search(r"\d", c) for c in cells):
                col_units = header_units
                out.append(line)
                continue
            derived: list[str] = []
            for cell, unit in zip(cells, col_units):
                if not unit or not cell:
                    continue
                for m in _TABLE_NUM_RANGE_RE.finditer(cell):
                    a, b = m.group(1), m.group(2)
                    if b is not None:
                        derived.extend((f"{a}-{b}{unit}", f"{a}{unit}", f"{b}{unit}"))
                    else:
                        derived.append(f"{a}{unit}")
            if derived:
                out.append(f"{line} {' '.join(derived)}")
                continue
        out.append(line)
    return "\n".join(out)


def split_zones(pack: str) -> dict[str, str]:
    """The pack's facts, and the two zones the writer must not lean on."""
    zones = {"资料": [], "需核实": [], "未整理": []}
    current = "资料"
    in_blocked_quote = False
    for line in pack.splitlines():
        if line.startswith("## ") or line.startswith("### "):
            in_blocked_quote = False
            heading = line.lstrip("#").strip()
            hit = next((zone for marker, zone in ZONES if marker in heading), None)
            if hit:
                current = hit
            elif line.startswith("## "):
                current = "资料"
        elif line.startswith("> **核对区（已拦截"):
            in_blocked_quote = True
            zones["需核实"].append(line)
            continue
        elif in_blocked_quote:
            if line.startswith(">"):
                zones["需核实"].append(line)
                continue
            in_blocked_quote = False
        zones[current].append(line)
    return {k: norm(expand_table_units("\n".join(v))) for k, v in zones.items()}


def facts(article: str, prefixes: list[str], rules: dict[str, list[str]] | None = None) -> list[tuple[str, str]]:
    """(kind, text) for every hard fact, once each, in order of appearance."""
    found: list[tuple[int, str, str]] = []
    for kind, pattern in compiled(rules or load_rules(), prefixes):
        found += [(m.start(), kind, m.group(0)) for m in pattern.finditer(article)]
    seen: dict[str, tuple[str, str]] = {}
    covered: list[tuple[int, int]] = []
    for start, kind, text in sorted(found, key=lambda f: (f[0], -len(f[2]))):
        text = text.rstrip(".,;:")  # "API 598." at the end of a sentence is API 598.
        end = start + len(text)
        if any(a <= start and end <= b for a, b in covered):
            continue  # "API 609" already holds the "609"; "DN50" is not also a bare number.
        covered.append((start, end))
        seen.setdefault(norm(text), (kind, text.strip()))
    return list(seen.values())


def present(fact: str, zone: str) -> bool:
    """In the zone as written, or as part of a range: "DN300" in "DN50-300", "180°C" in "-10 to 180°C"."""
    key = norm(fact)
    if key in zone:
        return True
    match = re.fullmatch(r"([a-z]+)(\d+)", key)
    if match:  # A rating: the prefix, then the number within a short list after it, or inside a stated range.
        prefix, number = match.groups()
        if re.search(re.escape(prefix) + r"[\d.,~/-]{0,20}?(?<!\d)" + number + r"(?!\d)", zone):
            return True
        ranges = re.findall(re.escape(prefix) + r"(\d+)(?:[~-]|to|至)(?:" + re.escape(prefix) + r")?(\d+)", zone)
        return any(int(low) <= int(number) <= int(high) for low, high in ranges)
    match = re.fullmatch(r"([-+]?\d+(?:[.,]\d+)?)(.+)", key)
    if match:  # A number and its unit, with a range or "to" between: "-10°cto+180°c".
        number, unit = match.groups()
        return bool(re.search(r"(?<![\d.])" + re.escape(number.lstrip("+")) + r"[^a-z\u4e00-\u9fff]{0,4}(?:to|至|~|-)?[^\n]{0,14}?" + re.escape(unit), zone))
    return False


from kb_evidence import expand_guards, guard_token, row_matches, qualifiers, load_client_corrections


def disputed_values(pack_paths: list[Path], vault: Path | None) -> list[dict[str, Any]]:
    """Values waiting for the client: from each pack's 资料包.json, plus vault guards (scoped by context)."""
    found: dict[str, dict[str, Any]] = {}
    has_pack_json = False
    for path in (p.with_suffix(".json") for p in pack_paths):
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if "disputed_values" in data:
                has_pack_json = True
            for guard in expand_guards(data.get("disputed_values") or []):
                if guard.get("value"):
                    found.setdefault(f"{guard.get('id')}|{guard['value']}", {**guard, "_from_pack": True})
    if vault:
        vault_guards = vault / "05_数据与审核/70_构建状态/writing-guards.json"
        if vault_guards.is_file():
            data = json.loads(vault_guards.read_text(encoding="utf-8"))
            for guard in expand_guards(data.get("guards") or []):
                if guard.get("value"):
                    found.setdefault(f"{guard.get('id')}|{guard['value']}", {**guard, "_from_pack": not has_pack_json})
    return list(found.values())


def _guard_applies_to_article(guard: dict[str, Any], article: str) -> bool:
    """Pack-scoped guards always apply; vault-wide guards only fire if the page/product or row context appears."""
    if guard.get("_from_pack", True):
        return True
    page = str(guard.get("page") or "")
    candidates = [c.strip() for c in (page, page.split("-", 1)[-1] if "-" in page else "", guard.get("row", "")) if c and c.strip()]
    lowered = article.casefold()
    return any(len(c) >= 2 and c.casefold() in lowered for c in candidates)


def check(article: str, pack: str | list[str], prefixes: list[str], deny: list[str], vault: Path | None,
          rules: dict[str, list[str]] | None = None, disputed: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One pack, or the main pack and its 补读 packs: each is split into zones on its own."""
    zones = {"资料": "", "需核实": "", "未整理": ""}
    for one in [pack] if isinstance(pack, str) else pack:
        for name, text in split_zones(one).items():
            zones[name] += "\n" + text
    missing, risky, uncurated, ok = [], [], [], 0
    # A value waiting for the client is checked first: showing up in the pack's text must not pass it,
    # and a bare number with no unit is still caught.
    held = []
    sentences = re.split(r"[\n。！？；]|(?<!\d)\.\s+", article)
    if vault:
        load_rules = load_client_corrections(vault)
        for sentence in sentences:
            for rule in qualifiers(load_rules, sentence):
                if rule.get("qualifier") and rule["qualifier"] not in sentence:
                    risky.append({"kind": "缺少口径限定", "text": f"{rule['object']} {rule['current_value']} 须注明{rule['qualifier']}"})
    for guard in expand_guards(disputed or []):
        if not _guard_applies_to_article(guard, article):
            continue
        token = guard_token(guard["value"])
        if any(token.search(s) and (not guard.get("values") or row_matches(guard.get("row", ""), s)) for s in sentences):
            held.append(token)
            context = " ".join(x for x in (guard.get("row"), guard.get("column")) if x)
            risky.append({"kind": "待客户核实", "text": f"{guard['value']}（{guard.get('page', '')} {context}，{guard.get('id', '')}）"})
    for kind, text in facts(article, prefixes, rules):
        if any(token.search(text) for token in held):
            continue  # Already reported as waiting for the client.
        if present(text, zones["资料"]):
            ok += 1
        elif present(text, zones["需核实"]):
            risky.append({"kind": kind, "text": text})
        elif present(text, zones["未整理"]):
            uncurated.append({"kind": kind, "text": text})
        else:
            missing.append({"kind": kind, "text": text})
    if vault and missing:
        from kb_index import INDEX, search
        if (vault / INDEX).is_file():
            for item in missing:
                hits = [h for h in search(vault, item["text"], 5, None, None) if present(item["text"], norm(h["text"]))]
                if hits:
                    item["elsewhere"] = f"{Path(hits[0]['path']).stem} · {hits[0]['section']}（{hits[0]['layer']}）"
    folded = article.casefold()
    competitors = sorted({t for t in deny if t and len(t) >= 2 and re.search(r"(?<![a-z0-9])" + re.escape(t.casefold()) + r"(?![a-z0-9])", folded)})
    return {"checked": ok + len(missing) + len(risky) + len(uncurated), "in_pack": ok, "missing": missing, "risky": risky,
            "uncurated": uncurated, "competitors": competitors}


def parse_citations(text: str) -> list[tuple[str, list[str]]]:
    """Read 引用表.md: Markdown table rows (文章原文 | 引用) -> [(quote, ['K12', 'K15'])]."""
    rows: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if len(cells) < 2:
            continue
        if cells[0] in {"文章原文", "原文", "文章原话", "句子"} or set(cells[0]) <= set("-: "):
            continue
        quote = cells[0].strip("` ")
        ids = re.findall(r"\b[A-Za-z]+\d+\b", cells[1])
        if quote:
            rows.append((quote, list(dict.fromkeys(ids))))
    return rows


def _cited_zone_text(cited_items: list[dict[str, Any]], fact_index: dict[str, dict[str, Any]]) -> str:
    """Build searchable text for cited K# items, pulling in any preceding unit row from the same table."""
    ordered = list(fact_index.values())
    pos_by_id = {str(it.get("id") or ""): i for i, it in enumerate(ordered)}
    lines: list[str] = []
    for item in cited_items:
        txt = str(item.get("text", ""))
        if txt.lstrip().startswith("|"):
            fid = str(item.get("id") or "")
            idx = pos_by_id.get(fid)
            if idx is not None:
                unit_line = ""
                for j in range(idx - 1, max(-1, idx - 40), -1):
                    prev = ordered[j]
                    if prev.get("page") != item.get("page") or prev.get("section") != item.get("section"):
                        break
                    ptxt = str(prev.get("text", ""))
                    if not ptxt.lstrip().startswith("|"):
                        break
                    pcells = _split_md_row(ptxt)
                    if _is_unit_row(pcells):
                        unit_line = ptxt
                        break
                if unit_line:
                    lines.append("")
                    lines.append(unit_line)
        lines.append(txt)
    return norm(expand_table_units("\n".join(lines)))
def load_pack_facts(pack_paths: list[Path]) -> dict[str, dict[str, Any]]:
    """Load companion 资料包.json files next to each --pack file; refuse duplicate fact IDs across packs."""
    index: dict[str, dict[str, Any]] = {}
    owners: dict[str, Path] = {}
    for path in dict.fromkeys(path.resolve() for path in pack_paths):
        meta = path.with_suffix(".json")
        if meta.is_file():
            data = json.loads(meta.read_text(encoding="utf-8"))
            for item in data.get("facts") or []:
                fid = str(item.get("id") or "")
                if not fid:
                    continue
                if fid in index:
                    raise SystemExit(
                        f"资料包里存在重复的引用编号 {fid}（{owners[fid]} 与 {path}）。"
                        "补读多张表时请使用不同的 --id-prefix（如 R、RB、RC）和不同输出文件名，避免静默覆盖。"
                    )
                index[fid] = item
                owners[fid] = path
    return index


def check_citations(article: str, citation_rows: list[tuple[str, list[str]]], fact_index: dict[str, dict[str, Any]],
                    prefixes: list[str], own_terms: list[str], rules: dict[str, list[str]] | None = None,
                    vault: Path | None = None) -> dict[str, Any]:
    """Verify each row in 引用表.md against the article and its specific cited K# facts."""
    article_norm = norm(article)
    all_facts = facts(article, prefixes, rules)
    own_patterns = [t.casefold() for t in own_terms if len(t) >= 2]
    client_claim = re.compile(r"(?i)\b(?:we|our|us)\b|我们|本公司|我司")
    live_evidence: dict[str, dict[str, Any]] = {}
    live_index_info: dict[str, Any] = {}
    has_current_index = False
    if vault:
        from kb_index import SCHEMA_VERSION, get_evidence, index_info
        live_index_info = index_info(vault, verify_sources=True)
        if live_index_info.get("exists") and live_index_info.get("schema_version") == SCHEMA_VERSION:
            has_current_index = True
            all_eids = [str(it["evidence_id"]) for it in fact_index.values() if it.get("evidence_id")]
            if all_eids and not live_index_info.get("needs_rebuild"):
                live_evidence = get_evidence(vault, list(dict.fromkeys(all_eids)))
    checked_rows: list[dict[str, Any]] = []
    covered_keys: set[str] = set()
    verified_keys: set[str] = set()
    for quote, ids in citation_rows:
        issues: list[str] = []
        warnings: list[str] = []
        in_article = norm(quote) in article_norm
        if not in_article:
            issues.append("文章里找不到这段原话")
        missing_ids = [cid for cid in ids if cid not in fact_index]
        if not ids:
            issues.append("没有填写引用编号")
        elif missing_ids:
            issues.append(f"资料包里没有编号：{'、'.join(missing_ids)}")
        cited_items = [fact_index[cid] for cid in ids if cid in fact_index]
        cited_zone = _cited_zone_text(cited_items, fact_index)
        quote_facts = facts(quote, prefixes, rules)
        unsupported = [text for _, text in quote_facts if cited_items and not present(text, cited_zone)]
        if unsupported:
            issues.append(f"所引编号里找不到：{'、'.join(unsupported[:5])}")
        if cited_items and all(item.get("layer") == "外部公共知识" for item in cited_items):
            folded = quote.casefold()
            if client_claim.search(quote) or any(t in folded for t in own_patterns):
                warnings.append("引用了外部公共知识但句子像在写客户自身能力，请确认")
        has_risky = any(item.get("risky") for item in cited_items)
        invalid_status = [
            f"{item.get('id', '?')}({item.get('status', '')})"
            for item in cited_items
            if str(item.get("status") or "") in {"已失效", "已替代", "待客户确认", "待重整", "作废"}
            or item.get("citable") is False
        ]
        if invalid_status:
            issues.append(f"引用了不可用于公开文章的失效/受限证据：{'、'.join(invalid_status)}")
        version_status = ""
        v2_items = [it for it in cited_items if it.get("evidence_id")]
        if v2_items and vault:
            if not has_current_index or live_index_info.get("needs_rebuild"):
                reason = live_index_info.get("reason") or "当前知识库没有可用于校验的新版索引"
                issues.append(f"无法验证引用证据的当前状态和版本（{reason}）")
                version_status = "当前来源无法验证"
            else:
                stale_ids: list[str] = []
                for it in v2_items:
                    eid = str(it["evidence_id"])
                    live = live_evidence.get(eid)
                    if not live:
                        stale_ids.append(f"{it.get('id', eid)}（源内容已变更或已移出索引）")
                    elif live.get("status") not in {"有效", "已核实", "已确认"}:
                        stale_ids.append(f"{it.get('id', eid)}（当前状态：{live.get('status')}）")
                    elif "article" not in {str(use).casefold() for use in (live.get("uses") or [])}:
                        stale_ids.append(f"{it.get('id', eid)}（当前用途不允许文章引用）")
                    elif str(live.get("visibility") or "").casefold() not in {"public", "internal"}:
                        stale_ids.append(f"{it.get('id', eid)}（当前可见范围未授权）")
                    elif it.get("content_sha256") and live.get("content_sha256") and it["content_sha256"] != live["content_sha256"]:
                        stale_ids.append(f"{it.get('id', eid)}（源文件版本已更新）")
                if stale_ids:
                    version_status = "按旧版本追溯成功，但当前来源已更新或失效"
                    warnings.append(f"按旧版本追溯成功，但当前来源已更新/失效：{'、'.join(stale_ids)}，请重取资料包复核")
                    issues.append(f"引用证据已更新、失效或不再允许使用：{'、'.join(stale_ids)}")
                else:
                    version_status = "当前版本仍有效"
        if has_risky:
            warnings.append("所引条目含 ⚠（未核对原件或待确认），发版前请人工对照原件确认")
        for _, ftext in quote_facts:
            fkey = norm(ftext)
            covered_keys.add(fkey)
            if not issues and not unsupported:
                verified_keys.add(fkey)
        is_customer_layer = any(item.get("layer") != "外部公共知识" for item in cited_items)

        def fmt_source(item: dict[str, Any]) -> list[str]:
            srcs = list(item.get("sources") or [])
            if item.get("evidence_id"):
                ver = item.get("source_version") or ""
                tag = f"[{item['evidence_id']}" + (f"@{ver[:8]}" if ver else "") + "]"
                if srcs:
                    return [f"{srcs[0]} {tag}", *srcs[1:]]
                return [f"{item.get('source_path', '')} {tag}".strip()]
            return srcs

        checked_rows.append({
            "quote": quote,
            "ids": ids,
            "ok": not issues,
            "issues": issues,
            "warnings": warnings,
            "has_risky_citation": has_risky,
            "is_customer_layer": is_customer_layer,
            # Plain counts such as "4 factories" are not hard facts, but the express checklist still lists them.
            "has_hard_facts": bool(quote_facts) or bool(re.search(r"\d", quote)),
            "kb_refs": list(dict.fromkeys(f"{i['page']}#{i['section']}（{i['layer']}）" for i in cited_items)),
            "sources": list(dict.fromkeys(s for i in cited_items for s in fmt_source(i))),
            "source_links": list(dict.fromkeys(t for i in cited_items for t in (i.get("source_links") or []))),
            "evidence_ids": list(dict.fromkeys(str(i["evidence_id"]) for i in cited_items if i.get("evidence_id"))),
            "version_status": version_status,
        })
    uncovered = [{"kind": kind, "text": text} for kind, text in all_facts if norm(text) not in covered_keys]
    total = len(all_facts)
    cited_count = sum(1 for _, text in all_facts if norm(text) in covered_keys)
    verified_count = sum(1 for _, text in all_facts if norm(text) in verified_keys)
    rate = f"{round(verified_count / total * 100)}%" if total else "未识别到可统计硬事实"
    verified_quotes = [r["quote"] for r in checked_rows if r["ok"]]
    body_stats = body_word_citation_stats(article, verified_quotes)
    customer_ok_rows = sum(1 for r in checked_rows if r["ok"] and r.get("is_customer_layer", True))
    external_ok_rows = sum(1 for r in checked_rows if r["ok"] and any("外部公共知识" in ref for ref in r.get("kb_refs") or []))
    return {
        "rows": checked_rows,
        "total_facts": total,
        "cited_facts": cited_count,
        "verified_facts": verified_count,
        "coverage_rate": rate,
        "customer_ok_rows": customer_ok_rows,
        "external_ok_rows": external_ok_rows,
        "total_words": body_stats["total_words"],
        "cited_words": body_stats["cited_words"],
        "word_rate": body_stats["word_rate"],
        "uncovered": uncovered,
        "failed_rows": sum(1 for r in checked_rows if not r["ok"]),
        "warning_rows": sum(1 for r in checked_rows if r["warnings"]),
    }


def build_source_stem_index(vault: Path | None) -> dict[str, str]:
    """Map source markdown file stem -> vault-relative path (without .md) under 02_源资料/10_净化原文."""
    index: dict[str, str] = {}
    if not vault:
        return index
    src_root = vault / "02_源资料/10_净化原文"
    if not src_root.is_dir():
        return index
    for md_file in sorted(src_root.rglob("*.md")):
        index.setdefault(md_file.stem, md_file.relative_to(vault).with_suffix("").as_posix())
    return index


def format_extracted_draft_links(row: dict[str, Any], stem_index: dict[str, str]) -> str:
    """Format clickable Obsidian links jumping straight to the extracted draft location."""
    raw_targets = row.get("source_links") or row.get("sources") or []
    links: list[str] = []
    for raw in raw_targets:
        file_part, anchor = (raw.split("#", 1) + [""])[:2] if "#" in raw else (raw, "")
        file_clean = file_part.removesuffix(".md").strip()
        stem = Path(file_clean).name
        if "/" not in file_clean and stem in stem_index:
            resolved_path = stem_index[stem]
        else:
            resolved_path = file_clean
        target = f"{resolved_path}#{anchor}" if anchor else resolved_path
        label = f"{stem} · {anchor}" if anchor else stem
        wikilink = f"[[{target}|{label}]]"
        if wikilink not in links:
            links.append(wikilink)
    return "；".join(links) if links else ("；".join(row.get("kb_refs") or []) or "见对应知识页")


EXPRESS_HEADING = "极速版交付前核对清单"
EXPRESS_NOTE = ("本知识库是极速版，画册/PPT 的提取稿没有逐页对照原图核对。下面每句都用了型号、规格或数字："
                "交付前逐条点开提取稿位置，对照原件那一页确认一致；不一致的改成原件的写法或删掉。")


def express_unchecked_rows(citations: dict[str, Any] | None, express_unchecked: bool) -> list[dict[str, Any]]:
    if not express_unchecked or not citations:
        return []
    """Customer-fact rows carrying a model, spec, standard or number: only these need a look at the original."""
    return [r for r in citations.get("rows", []) if r.get("is_customer_layer", True) and r.get("has_hard_facts")
            and not r.get("has_risky_citation")]


def trace_report(citations: dict[str, Any], title: str = "",
                 express_unchecked: bool = False, vault: Path | None = None) -> str:
    """Human-readable 引用追溯.md: 文章原话 -> 知识库哪一节 -> 原始资料哪一页."""
    stem_index = build_source_stem_index(vault)
    rate_display = (
        f"样本偏少：{citations['verified_facts']}/{citations['total_facts']}，请以引用条数与原文核对为准"
        if 0 < citations["total_facts"] <= 2
        else citations["coverage_rate"]
    )
    source_split = (
        f"（其中客户事实通过 {citations.get('customer_ok_rows', 0)} 条，外部公共知识通过 {citations.get('external_ok_rows', 0)} 条）"
    )
    lines = ["# 引用追溯" + (f"：{title}" if title else ""), "",
             f"硬事实共 {citations['total_facts']} 处（防编造核对），已标引用 {citations['cited_facts']} 处，"
             f"核对通过 {citations['verified_facts']} 处（{rate_display}）。",
             f"正文引用占比：{citations['cited_words']}/{citations['total_words']} 词（{citations['word_rate']}）{source_split}。", ""]
    if citations["rows"]:
        lines.extend(["| 文章原话 | 引用编号 | 对应知识库 | 原始资料出处 | 核对结果 |",
                      "| --- | --- | --- | --- | --- |"])
        for row in citations["rows"]:
            status = "通过" if row["ok"] else "不通过：" + "；".join(row["issues"])
            if row["warnings"]:
                status += ("；⚠ " if row["ok"] else "；⚠ ") + "；".join(row["warnings"])
            safe = lambda s: s.replace("|", "｜").replace("\n", " ")
            lines.append("| " + " | ".join([
                safe(row["quote"]),
                ", ".join(row["ids"]) or "-",
                "；".join(row["kb_refs"]) or "-",
                "；".join(row["sources"]) or "-",
                safe(status),
            ]) + " |")
        lines.append("")
    risky_rows = [r for r in citations["rows"] if r.get("has_risky_citation")]
    if risky_rows:
        lines.extend(["## 发版前需人工对照原件确认（本篇引用了带 ⚠ 的条目）", ""])
        for row in risky_rows:
            draft_links = format_extracted_draft_links(row, stem_index)
            src = "；".join(row["sources"]) or "；".join(row["kb_refs"]) or "见对应知识页"
            lines.append(f"- `{row['quote']}`（{', '.join(row['ids'])}）→ 提取稿直达：{draft_links}（原件出处：{src}）")
        lines.append("")
    exp_rows = express_unchecked_rows(citations, express_unchecked)
    if exp_rows:
        lines.extend([f"## {EXPRESS_HEADING}", "", EXPRESS_NOTE, ""])
        for row in exp_rows:
            draft_links = format_extracted_draft_links(row, stem_index)
            src = "；".join(row["sources"]) or "；".join(row["kb_refs"]) or "见对应知识页"
            lines.append(f"- `{row['quote']}`（{', '.join(row['ids'])}）→ 提取稿直达：{draft_links}（原件出处：{src}）")
        lines.append("")
    if citations["uncovered"]:
        lines.extend(["## 未标引用的硬事实（请确认是否需要补标或属于通用常识）", ""])
        lines.extend(f"- {item['kind']}：{item['text']}" for item in citations["uncovered"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def report(result: dict[str, Any], express_unchecked: bool = False, vault: Path | None = None) -> str:
    stem_index = build_source_stem_index(vault)
    lines = ["# 文章硬事实核对", "",
             f"核对了 {result['checked']} 处型号、标准、认证、规格和数字：资料包里有 {result['in_pack']} 处。"]
    citations = result.get("citations")
    if citations:
        rate_display = (
            f"样本偏少：{citations['verified_facts']}/{citations['total_facts']}，不单独作充分性判断"
            if 0 < citations["total_facts"] <= 2
            else f"{citations['verified_facts']}/{citations['total_facts']}（{citations['coverage_rate']}）"
        )
        lines.append(
            f"引用表核对：共 {len(citations['rows'])} 条引用，通过 {len(citations['rows']) - citations['failed_rows']} 条"
            f"（客户事实 {citations.get('customer_ok_rows', 0)} 条，外部公共知识 {citations.get('external_ok_rows', 0)} 条）；"
            f"硬事实防编造核对 {rate_display}；"
            f"正文引用占比 {citations['cited_words']}/{citations['total_words']} 词（{citations['word_rate']}）。"
        )
    exp_rows = express_unchecked_rows(citations, express_unchecked)
    has_cit_issue = bool(citations and (citations["failed_rows"] or citations["warning_rows"]))
    if not (result["missing"] or result["risky"] or result["uncurated"] or result["competitors"] or has_cit_issue or exp_rows):
        return "\n".join(lines + ["没有发现问题。"]) + "\n"
    if result["missing"] or result["risky"] or result["uncurated"] or result["competitors"] or has_cit_issue:
        lines.append("下面的请写作方确认：改成资料包里的说法、改写成通用表述，或删掉。这只是提醒，不挡交付。")
    if result["missing"]:
        lines.extend(["", "## 资料包里没有"])
        for item in result["missing"]:
            where = (f"——知识库别处出现过（{item['elsewhere']}），先确认说的是不是同一个产品或同一件事，是的话补取这一节"
                     if item.get("elsewhere") else "——知识库里也没有，可能是编的或凭印象写的")
            lines.append(f"- {item['kind']}：{item['text']}{where}")
    if result["risky"]:
        lines.extend(["", "## 只出现在“口径避坑”或待客户核实（不要写成确定的事实，待核实的数值删掉或改写）"])
        lines.extend(f"- {item['kind']}：{item['text']}" for item in result["risky"])
    if result["uncurated"]:
        lines.extend(["", "## 只出现在“原文里搜到的”（还没整理，用前核对）"])
        lines.extend(f"- {item['kind']}：{item['text']}" for item in result["uncurated"])
    if result["competitors"]:
        lines.extend(["", "## 出现了竞品或第三方名称", f"- {'、'.join(result['competitors'])}"])
    risky_cit_rows = [r for r in citations["rows"] if r.get("has_risky_citation")] if citations else []
    if risky_cit_rows:
        lines.extend(["", "## 发版前需人工对照原件确认（本篇引用了带 ⚠ 的条目）"])
        for row in risky_cit_rows:
            draft_links = format_extracted_draft_links(row, stem_index)
            src = "；".join(row["sources"]) or "；".join(row["kb_refs"]) or "见对应知识页"
            lines.append(f"- `{row['quote']}`（{', '.join(row['ids'])}）→ 提取稿直达：{draft_links}（原件出处：{src}）")
    if exp_rows:
        lines.extend(["", f"## {EXPRESS_HEADING}", "", EXPRESS_NOTE, ""])
        for row in exp_rows:
            draft_links = format_extracted_draft_links(row, stem_index)
            src = "；".join(row["sources"]) or "；".join(row["kb_refs"]) or "见对应知识页"
            lines.append(f"- `{row['quote']}`（{', '.join(row['ids'])}）→ 提取稿直达：{draft_links}（原件出处：{src}）")
    if has_cit_issue and citations:
        other_rows = [r for r in citations["rows"] if not r["ok"] or any(w for w in r["warnings"] if "发版前请人工对照原件确认" not in w)]
        if other_rows:
            lines.extend(["", "## 引用表核对提醒"])
            for row in other_rows:
                detail = "；".join([*row["issues"], *(f"⚠ {w}" for w in row["warnings"] if "发版前请人工对照原件确认" not in w)])
                lines.append(f"- `{row['quote']}`（{', '.join(row['ids']) or '无编号'}）：{detail}")
    return "\n".join(lines) + "\n"


def vault_config(vault: Path | None) -> dict[str, Any]:
    path = vault / "05_数据与审核/70_构建状态/kb-config.json" if vault else None
    return json.loads(path.read_text(encoding="utf-8")) if path and path.is_file() else {}


def pack_express_flag(pack_paths: list[Path], config: dict[str, Any]) -> bool:
    if config.get("express_mode") or (config.get("page_check") or {}).get("skip"):
        return True
    for p in pack_paths:
        meta = p.with_suffix(".json")
        if meta.is_file():
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
                if data.get("vault_express_mode") or data.get("page_check_skipped"):
                    return True
            except (OSError, json.JSONDecodeError):
                pass
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Check an article's hard facts against its kb_lookup material pack.")
    parser.add_argument("--article", required=True, help="The article: .md, .txt or .docx")
    parser.add_argument("--pack", required=True, action="append",
                        help="The material pack kb_lookup.py pack wrote for this article; repeat for its 补读 packs")
    parser.add_argument("--citations", help="引用表.md: check each quote against its cited K# facts and write 引用追溯.md")
    parser.add_argument("--task", help="Optional 大纲.md to update 04_文章任务/00_文章台账.md")
    parser.add_argument("--vault", help="The knowledge base: model prefixes, competitor names, and where a missing fact is")
    parser.add_argument("--output", help="Write the reminders to this file")
    parser.add_argument("--trace-output", help="Where to write 引用追溯.md (defaults to same folder as --citations)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="Exit 1 when something is not in the pack")
    args = parser.parse_args()
    pack_paths = [Path(p).resolve() for p in args.pack]
    task_path = Path(args.task).resolve() if args.task else None
    if not task_path and args.citations:
        sibling = Path(args.citations).resolve().parent / "大纲.md"
        if sibling.is_file():
            task_path = sibling
    vault = Path(args.vault).resolve() if args.vault else None
    if not vault and task_path:
        from kb_lookup import parse_task, resolve_vault
        t = parse_task(task_path)
        if t["fields"].get("vault") or any((p / "01_工作台").is_dir() for p in task_path.parents):
            vault = resolve_vault(None, task_path, t["fields"])
    config = vault_config(vault)
    express_unchecked = pack_express_flag(pack_paths, config)
    article_text = read_article(Path(args.article))
    rules = load_rules(config, vault)
    prefixes = list(config.get("style_prefixes") or [])
    result = check(article_text, [p.read_text(encoding="utf-8") for p in pack_paths],
                   prefixes, list(config.get("deny_terms") or []), vault, rules, disputed_values(pack_paths, vault))
    trace_path = None
    if args.citations:
        cit_path = Path(args.citations).resolve()
        fact_index = load_pack_facts(pack_paths)
        cit_result = check_citations(article_text, parse_citations(cit_path.read_text(encoding="utf-8")),
                                     fact_index, prefixes, list(config.get("own_terms") or []), rules, vault=vault)
        result["citations"] = cit_result
        trace_path = Path(args.trace_output).resolve() if args.trace_output else (cit_path.parent / "引用追溯.md")
        title = ""
        if task_path and task_path.is_file():
            from kb_lookup import parse_task
            title = parse_task(task_path)["fields"].get("title_or_topic", "")
        write_text(trace_path, trace_report(cit_result, title, express_unchecked=express_unchecked, vault=vault))
        if vault and task_path and task_path.is_file():
            from kb_lookup import parse_task, update_article_ledger
            fields = parse_task(task_path)["fields"]
            task_key = fields.get("task_key") or task_path.parent.name
            cov = (f"硬事实 {cit_result['verified_facts']}/{cit_result['total_facts']}（{cit_result['coverage_rate']}）；"
                   f"正文 {cit_result['cited_words']}/{cit_result['total_words']}词（{cit_result['word_rate']}）")
            ledger_status = "已交付" if fields.get("status") == "已交付" else "已核对"
            update_article_ledger(vault, task_key, fields.get("title_or_topic", ""),
                                  fields.get("writing_skill", ""), ledger_status, coverage=cov, task_path=task_path)
    text = report(result, express_unchecked=express_unchecked, vault=vault)
    if args.output:
        write_text(Path(args.output), text)
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else text)
    flagged = result["missing"] or result["risky"] or result["competitors"] or (result.get("citations", {}).get("failed_rows", 0) > 0)
    return 1 if args.strict and flagged else 0


if __name__ == "__main__":
    sys.exit(main())
