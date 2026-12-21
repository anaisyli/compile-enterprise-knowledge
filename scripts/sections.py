#!/usr/bin/env python3
"""The sub-sections of each module, and which of them a passage belongs to.

Classification is done by the script and costs no tokens. It looks at headings only (the
document title, the parent heading and the passage's own heading), never at body text.

Each knowledge base has its own 《客户词典》 (`05_数据与审核/70_构建状态/客户词典.json`,
written by `kb_dictionary.py`): an exact heading -> sub-section map that the model drafts
once from the heading list, plus project keywords, sub-sections that do not apply, aliases
and client-only terms. `assets/sections-default.json` only keeps a small set of
cross-industry fallback words for headings the dictionary has not seen yet.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from kb_common import load_json


DEFAULTS = Path(__file__).resolve().parents[1] / "assets" / "sections-default.json"
DICTIONARY_REL = Path("05_数据与审核/70_构建状态/客户词典.json")
UNSORTED = "未分类"
NOISE_TAGS = {"noise", "噪音", "other", "其他", "none", "无"}
MODULE_TO_SECTION_KEY = {
    "10_公司概述": "company",
    "20_产品介绍": "product",
    "30_解决方案": "solution",
    "40_合作案例": "case",
    "50_行业知识与洞察": "industry",
    "60_FAQ": "faq",
    "70_其他": "other",
}
GENERIC_HEADING_RE = re.compile(
    r"^(?:第\s*\d+\s*(?:页|张|节)|正文|全文|page\s*\d+|p\.?\s*\d+|slide\s*\d+|幻灯片\s*\d+|sheet\s*\d*|"
    r"表\s*\d+.*|图片\s*\d+.*|图\s*\d+|table\s*\d+.*|image\s*\d+.*|overview|intro)$",
    re.I,
)


def load_dictionary(vault: Path | None) -> dict[str, Any]:
    """The knowledge base's own 客户词典, or {} when it has none yet (or it is unreadable)."""
    if not vault:
        return {}
    path = Path(vault) / DICTIONARY_REL
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def dictionary_sha(vault: Path | None) -> str:
    path = Path(vault) / DICTIONARY_REL if vault else None
    return hashlib.sha256(path.read_bytes()).hexdigest() if path and path.is_file() else ""


def load_sections(config: dict[str, Any], dictionary: dict[str, Any] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Module key -> sections.

    Order: the fallback defaults, then kb-config.json `sections` (a named section replaces the
    default one; `remove` drops it), then the 客户词典 `sections` (keywords are added to a
    section of that name, a new name becomes a new section of the module).
    """
    table = {key: [dict(s) for s in value] for key, value in load_json(DEFAULTS).items() if not key.startswith("_")}
    for module, overrides in (config.get("sections") or {}).items():
        current = table.setdefault(module, [])
        for override in overrides:
            names = [s["name"] for s in current]
            if override.get("remove"):
                table[module] = current = [s for s in current if s["name"] != override["name"]]
            elif override["name"] in names:
                current[names.index(override["name"])] = dict(override)
            else:
                current.append(dict(override))
    for module, extra in ((dictionary or {}).get("sections") or {}).items():
        current = table.setdefault(module, [])
        if isinstance(extra, dict):
            extra = [{"name": k, **(v if isinstance(v, dict) else {"keywords": v})} for k, v in extra.items()]
        for entry in extra or []:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            names = [s["name"] for s in current]
            words = [str(w) for w in entry.get("keywords") or [] if str(w).strip()]
            if entry["name"] in names:
                section = current[names.index(entry["name"])]
                section["keywords"] = list(dict.fromkeys([*section.get("keywords", []), *words]))
                if entry.get("how"):
                    section["how"] = entry["how"]
            else:
                current.append({"name": entry["name"], "keywords": words, "how": entry.get("how", "")})
    for sections in table.values():
        for section in sections:
            section["pattern"] = keyword_pattern(section.get("keywords", []))
    return table


def _keyword_part(keyword: str) -> str:
    raw = keyword.casefold()
    prefix = raw.rstrip().endswith("*") or raw.endswith(" ")
    word = raw.strip().rstrip("*")
    if not word:
        return ""
    body = re.escape(word)
    if not re.match(r"[a-z0-9]", word):
        return body  # Chinese and symbols: plain substring.
    start = r"(?<![a-z0-9])"
    if prefix or not re.search(r"[a-z]$", word):
        return start + body  # Prefix: "certif*", "since 19", "our ".
    return start + body + r"(?:s|es)?(?![a-z0-9])"


def keyword_pattern(keywords: list[str]) -> re.Pattern[str] | None:
    # Latin keywords match whole words (plural s/es allowed), so "ce" does not hit "CEO" or
    # "ceramic" and "test" does not hit "latest"; end a keyword with * for a prefix match.
    parts = [part for part in (_keyword_part(k) for k in keywords if k) if part]
    return re.compile("|".join(parts)) if parts else None


def classify(text: str, sections: list[dict[str, Any]]) -> list[str]:
    folded = text.casefold()
    return [s["name"] for s in sections if s["pattern"] and s["pattern"].search(folded)]


def normalize_heading(text: str) -> str:
    """The key a heading is looked up by in the 客户词典: no markup, numbering or case."""
    value = re.sub(r"\[\[([^\]|]*\|)?([^\]]*)\]\]", r"\2", str(text or ""))
    value = re.sub(r"[*_`#>]+", " ", value)
    value = re.sub(r"^\s*(?:\(?\d+(?:\.\d+)*\s*[.、)）]|[一二三四五六七八九十]+[、.．])\s*", "", value)
    value = re.sub(r"\s+", " ", value).strip(" ：:;；,，.。-–—|/").casefold()
    return value


def is_generic_heading(text: str) -> bool:
    value = normalize_heading(text)
    return not value or bool(GENERIC_HEADING_RE.match(value))


def parse_tags(value: Any) -> list[tuple[str, str]] | None:
    """Dictionary tags -> [(module_key, sub-section)]; [] for noise; None when absent."""
    if value is None:
        return None
    items = value if isinstance(value, list) else [value]
    found: list[tuple[str, str]] = []
    for item in items:
        text = str(item).strip()
        if text.casefold() in NOISE_TAGS:
            continue
        if "/" in text:
            mk, name = text.split("/", 1)
            found.append((mk.strip(), name.strip()))
    return found


def heading_key(title: str, parent: str, section: str) -> tuple[str, str]:
    """Where a passage is looked up: its own heading, its parent heading, or the document title."""
    if not is_generic_heading(section):
        return "headings", normalize_heading(section)
    if parent and not is_generic_heading(parent):
        return "headings", normalize_heading(parent)
    return "titles", normalize_heading(title)


def classify_evidence(
    *,
    module: str,
    title: str,
    parent: str,
    section: str,
    kind: str,
    rules: dict[str, list[dict[str, Any]]],
    dictionary: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """(module_key, sub-section) tags for one passage. Headings only; the dictionary wins."""
    dictionary = dictionary or {}
    mod_key = MODULE_TO_SECTION_KEY.get(str(module or "").split("/")[0], "")
    found: list[tuple[str, str]] = []
    where, key = heading_key(title, parent, section)
    mapped = parse_tags((dictionary.get(where) or {}).get(key)) if key else None
    if mapped is None and where == "headings":
        mapped = parse_tags((dictionary.get("titles") or {}).get(normalize_heading(title)))
    if mapped is not None:
        found.extend(mapped)
    else:
        blobs = [f"{parent} {section}", title] if where == "headings" else [title]
        for blob in blobs:  # The document title only when the headings say nothing.
            if mod_key and mod_key in rules:
                found.extend((mod_key, name) for name in classify(blob, rules[mod_key]))
            else:
                for mk, sec_list in rules.items():
                    found.extend((mk, name) for name in classify(blob, sec_list))
            if found:
                break
    if mod_key == "product" and kind in {"table_row", "table_full"} and any(s["name"] == "参数" for s in rules.get("product", [])):
        found.append(("product", "参数"))
    return list(dict.fromkeys(found))


def not_applicable(dictionary: dict[str, Any] | None) -> dict[tuple[str, str], str]:
    """{(module_key, sub-section): reason} the 客户词典 marks as not applying to this client."""
    result: dict[tuple[str, str], str] = {}
    for tag, reason in ((dictionary or {}).get("not_applicable") or {}).items():
        if "/" in str(tag):
            mk, name = str(tag).split("/", 1)
            result[(mk.strip(), name.strip())] = str(reason or "").strip()
    return result
