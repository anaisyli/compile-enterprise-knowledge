#!/usr/bin/env python3
"""Program-written parts of the formal pages: parameter tables and client confirmations.

Numbers and model codes in these blocks are copied from the source text by the script, never
retyped by a model, so every run and every model gives the same result.

- `## 参数` on every page with a `## …原件地图`: for each source section the map links to,
  (1) real tables of 4+ rows, (2) repeated “Key: Value” product cards (SN / Name / Size …, 3+
  cards) turned into one table, and (3) for sections with neither, one row in a 型号总表
  (product name, codes, hard facts in the 客户词典 formats). Each table names its source.
- `## 客户确认口径`: resolved client confirmations (client-notes.jsonl) quoted as asked and
  answered, on the page whose tables carry the model, otherwise on 产品-总览 (with a model) or
  公司-速查卡 (without).

Blocks sit between `<!-- 程序生成:<kind> 开始 -->` and `… 结束 -->` and are rewritten on every run;
do not edit inside them. The evidence ids used are recorded for the source ledger.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any

import kb_index
from kb_common import write_json, write_text
from page_audit import CUSTOMER_DIR, LINK_RE, PROGRAM_BLOCK_RE, SourceIndex
from sections import load_dictionary, normalize_heading


USED_REL = Path("05_数据与审核/70_构建状态/program-tables.json")
CUS_PAGE = "05_数据与审核/30_异常与待决定/10_待客户补充/01_待客户补充事项"
MAX_ROWS = 400
MIN_TABLE_ROWS = 4
MIN_CARDS = 3
KEY_LINE_RE = re.compile(r"^([A-Za-z\u4e00-\u9fff][A-Za-z0-9 \u4e00-\u9fff/()（）.#&+-]{0,24}?)\s*[:：]\s*(.*)$")
INLINE_KEY_RE = re.compile(
    r"\s+(?=(?:SN|Name|Size|Material|Specification|Features|Hardness|Color|Surface|Heat\s+resistance|Radial\s+runout)\s*[:：])",
    re.I,
)


def _clean_line(line: str) -> str:
    line = re.sub(r"<[^>]+>", "", line)
    line = line.replace("\\*", "*").replace("\\_", "_")
    return re.sub(r"\s+", " ", line).strip()


def _cell(text: Any) -> str:
    return str(text).replace("|", "／").replace("\n", " ").strip()


def _anchor(text: str) -> str:
    return re.sub(r"[|#\[\]]", " ", text).strip()


def parse_cards(text: str) -> tuple[list[str], list[dict[str, str]]]:
    """Repeated “Key: Value” cards in one passage -> (columns, rows); ([], []) when there are none."""
    pairs: list[tuple[str, str] | None] = []
    for raw in text.splitlines():
        cleaned = _clean_line(raw)
        if not cleaned:
            pairs.append(None)
            continue
        for line in INLINE_KEY_RE.split(cleaned):
            line = line.strip()
            if not line:
                continue
            m = KEY_LINE_RE.match(line)
            if m and not re.match(r"https?$", m.group(1), re.I):
                pairs.append((m.group(1).strip(), m.group(2).strip()))
            else:
                pairs.append(("", line))
    counts: dict[str, int] = {}
    for p in pairs:
        if p and p[0]:
            counts[p[0]] = counts.get(p[0], 0) + 1
    start = next((p[0] for p in pairs if p and p[0] and counts[p[0]] >= MIN_CARDS), None)
    if not start:
        return [], []
    columns = [k for k in OrderedDict.fromkeys(p[0] for p in pairs if p and p[0]) if counts[k] >= 2]
    rows: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    last_key = ""
    previous_blank = True
    for p in pairs:
        if p is None:
            previous_blank = True
            continue
        key, value = p
        if key == start:
            current = {}
            rows.append(current)
        if current is not None and key in columns:
            current[key] = value
            last_key = key
        elif current is not None and not key and last_key:
            if not previous_blank:
                current[last_key] = f"{current[last_key]} {value}".strip()
            elif not current.get(last_key):
                current[last_key] = value
        previous_blank = False
    rows = [r for r in rows if r.get(start)]
    values = sorted(len(v) for r in rows for v in r.values() if v)
    # Parameter cards have a few short fields; prose “核心优势：……” paragraphs are not a table.
    if len(rows) < MIN_CARDS or not 2 <= len(columns) <= 8 or not values or values[len(values) // 2] > 30:
        return [], []
    return columns, rows


def _row_cells(item: dict[str, Any]) -> list[str]:
    headers = item["headers"]
    parts = [p.strip() for p in item["text"].split(" | ")]
    cells = []
    for i, part in enumerate(parts):
        head = headers[i] if i < len(headers) else ""
        cells.append(part[len(head) + 1:].strip() if head and part.startswith(head + ":") else part)
    return cells


def _title_name(title: str) -> str:
    name = re.split(r"\s+[–—|]\s+(?!.*\s[–—|]\s)", title)[0]  # Only the last “ – site name”.
    return name.split("-", 1)[1].strip() if "-" in name and re.match(r"^[\u4e00-\u9fff]+-", name) else name.strip()


def _map_units(text: str, src: SourceIndex) -> list[tuple[str, str | None]]:
    """(doc_id, anchor) of every source link inside the page's 原件地图 sections, in order."""
    units: list[tuple[str, str | None]] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = "原件地图" in line
            continue
        if not inside:
            continue
        for m in LINK_RE.finditer(line):
            doc = src.resolve(m.group(1)) if m.group(1) else None
            if doc and (doc, m.group(2)) not in units:
                units.append((doc, m.group(2)))
    return units


def _patterns(dictionary: dict[str, Any]) -> list[re.Pattern[str]]:
    found = []
    for p in (dictionary.get("check") or {}).get("patterns") or []:
        try:
            found.append(re.compile(p))
        except re.error:
            pass
    return found


def build_parameter_block(page_text: str, src: SourceIndex, dictionary: dict[str, Any]) -> tuple[str, set[str], set[str]]:
    """(markdown, evidence ids used, model codes shown) for one page; markdown '' when nothing to show."""
    client_terms = {str(t).casefold() for t in dictionary.get("client_terms") or []}
    patterns = _patterns(dictionary)
    parts: list[str] = []
    used: set[str] = set()
    models: set[str] = set()
    summary: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    rows_left = MAX_ROWS
    skipped = 0
    for doc_id, anchor in _map_units(page_text, src):
        doc = src.docs.get(doc_id) or {}
        if doc.get("status") in {"已失效", "待重整", "已替代"}:
            continue
        passages = src.passages(doc_id, anchor) or ([] if anchor else src.passages(doc_id, None))
        if not passages:
            continue
        produced = False
        tables: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
        for item in passages:
            if item["kind"] == "table_row" and item["table_id"]:
                tables.setdefault(item["table_id"], []).append(item)
        for table_id, items in tables.items():
            if len(items) < MIN_TABLE_ROWS:
                continue
            headers = items[0]["headers"] or [f"列{i + 1}" for i in range(len(_row_cells(items[0])))]
            if rows_left <= 0:
                skipped += len(items)
                continue
            shown = items[:rows_left]
            rows_left -= len(shown)
            skipped += len(items) - len(shown)
            section = items[0]["section"]
            parts += [f"**{_cell(doc.get('title', ''))} · {_cell(section)}**（出处：[[{doc.get('path')}#{_anchor(section)}|原表]]）", "",
                      "| " + " | ".join(_cell(h) for h in headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
            for item in shown:
                cells = _row_cells(item)
                cells += [""] * (len(headers) - len(cells))
                parts.append("| " + " | ".join(_cell(c) for c in cells[:len(headers)]) + " |")
                used.add(item["evidence_id"])
                models.update(item["models"])
            parts.append("")
            produced = True
        for item in passages:
            if item["kind"] != "section":
                continue
            columns, cards = parse_cards(item["text"])
            if not columns:
                continue
            if rows_left <= 0:
                skipped += len(cards)
                continue
            shown = cards[:rows_left]
            rows_left -= len(shown)
            skipped += len(cards) - len(shown)
            parts += [f"**{_cell(doc.get('title', ''))} · {_cell(item['section'])}**（出处：[[{doc.get('path')}#{_anchor(item['section'])}|原文]]）", "",
                      "| " + " | ".join(_cell(c) for c in columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
            for card in shown:
                parts.append("| " + " | ".join(_cell(card.get(c, "")) for c in columns) + " |")
                models.update(kb_index.extract_models(" ".join(card.values())))
            parts.append("")
            used.add(item["evidence_id"])
            produced = True
        if produced:
            continue
        name = _title_name(doc.get("title", ""))
        key = name.casefold()
        main = [p for p in passages if normalize_heading(p["section"]) == normalize_heading(name)] or passages
        codes = [m for p in main for m in p["models"] if m.casefold() not in client_terms and m.casefold() != key]
        fact_passages = [p for p in passages if any(pat.search(p["text"]) for pat in patterns)]
        facts = [m.group(0) for p in fact_passages for pat in patterns for m in pat.finditer(p["text"])]
        if not codes and not facts:
            continue
        row = summary.setdefault(key, {"name": name, "codes": [], "facts": [], "links": []})
        row["codes"] = list(dict.fromkeys([*row["codes"], *codes]))
        row["facts"] = list(dict.fromkeys([*row["facts"], *facts]))
        link = f"[[{doc.get('path')}{'#' + _anchor(anchor) if anchor else ''}\\|{_cell(doc.get('title', ''))}]]"
        if link not in row["links"]:
            row["links"].append(link)
        used.update(p["evidence_id"] for p in [*(main if main is not passages else []), *fact_passages])
        models.update(codes)
    if summary:
        shown = list(summary.values())[:max(rows_left, 0)]
        skipped += len(summary) - len(shown)
        if shown:
            parts += ["**型号总表**（名称、编码和硬事实由程序从原文摘出）", "",
                      "| 名称 | 编码 | 硬事实 | 出处 |", "| --- | --- | --- | --- |"]
            parts += [f"| {_cell(r['name'])} | {_cell('、'.join(r['codes']))} | {_cell('、'.join(r['facts']))} | {'、'.join(r['links'])} |" for r in shown]
            parts.append("")
    if not parts:
        return "", used, models
    if skipped:
        parts.append(f"另有 {skipped} 行未在本页列出，原文已入检索索引，写作时按型号直取。")
    return "\n".join(parts).rstrip(), used, models


def _notes(vault: Path) -> list[dict[str, Any]]:
    path = vault / kb_index.CLIENT_NOTES
    if not path.is_file():
        return []
    found = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("id") and not kb_index.is_unresolved_client_note(str(entry.get("answer") or ""), str(entry.get("note") or "")):
            found.append(entry)
    return found


def _note_line(entry: dict[str, Any]) -> str:
    answer = re.sub(r"\s*\n\s*", "；", str(entry.get("answer") or "").strip())
    question = re.sub(r"\s+", " ", str(entry.get("question") or "").strip())
    when = str(entry.get("at") or "")[:10]
    return f"- 问：{question} 客户答复：{answer}（[[{CUS_PAGE}|{entry['id']}]]{'，' + when if when else ''}）"


def replace_block(text: str, kind: str, content: str, *, before: str = "原件地图") -> str:
    """Put a program block into a page, replacing an older one; drop it when content is empty."""
    pattern = re.compile(rf"\n*<!-- 程序生成:{re.escape(kind)} 开始 -->.*?<!-- 程序生成:{re.escape(kind)} 结束 -->\n*", re.S)
    block = f"<!-- 程序生成:{kind} 开始 -->\n## {kind}\n\n{content}\n<!-- 程序生成:{kind} 结束 -->" if content else ""
    if pattern.search(text):
        return pattern.sub(lambda _m: (("\n\n" + block + "\n\n") if block else "\n\n"), text, count=1).rstrip() + "\n"
    if not block:
        return text
    lines = text.rstrip().split("\n")
    at = next((i for i, l in enumerate(lines) if l.startswith("## ") and before in l), None)
    if at is None:
        at = next((i for i, l in enumerate(lines) if l.startswith("## ") and l[3:].strip() in {"来源", "主要来源"}), len(lines))
    return re.sub(r"\n{3,}", "\n\n", "\n".join([*lines[:at], "", block, "", *lines[at:]])).rstrip() + "\n"


def generate(vault: Path) -> dict[str, Any]:
    root = vault / CUSTOMER_DIR
    if not root.is_dir():
        return {"pages": 0}
    src = SourceIndex(vault)
    dictionary = load_dictionary(vault)
    pages = sorted(p for p in root.rglob("*.md") if p.stat().st_size)
    record: dict[str, Any] = {"updated": datetime.now().strftime("%Y-%m-%d %H:%M"), "pages": {}}
    page_models: dict[Path, set[str]] = {}
    texts: dict[Path, str] = {}
    for page in pages:
        text = page.read_text(encoding="utf-8")
        in_products = page.relative_to(root).parts[0] == "20_产品介绍"
        content, used, models = build_parameter_block(PROGRAM_BLOCK_RE.sub("", text), src, dictionary) if in_products else ("", set(), set())
        texts[page] = replace_block(text, "参数", content)
        page_models[page] = {m.casefold() for m in models}
        rel = page.relative_to(vault).as_posix()
        record["pages"][rel] = {"evidence_ids": sorted(used), "parameter_rows": content.count("\n| ") if content else 0}
    by_stem = {p.stem: p for p in pages}
    norm_stems = {p: unicodedata.normalize("NFKC", p.stem).casefold() for p in pages}
    norm_models = {p: {unicodedata.normalize("NFKC", m).casefold() for m in ms} for p, ms in page_models.items()}
    placed: dict[Path, list[str]] = {}
    for entry in _notes(vault):
        note_text = unicodedata.normalize("NFKC", f"{entry.get('question', '')} {entry.get('answer', '')}")
        codes = {unicodedata.normalize("NFKC", m).casefold() for m in kb_index.extract_models(note_text)}
        candidates = []
        for p in pages:
            if p.stem == "产品-总览" or not codes:
                continue
            overlap = codes & norm_models.get(p, set())
            stem_hits = sum(1 for c in codes if len(c) >= 2 and c in norm_stems[p])
            if overlap or stem_hits:
                candidates.append((stem_hits, len(overlap), p))
        target = max(candidates, key=lambda item: (item[0], item[1]))[2] if candidates else None
        if target is None:
            target = by_stem.get("产品-总览") if codes else by_stem.get("公司-速查卡")
        if target is None:
            target = by_stem.get("公司-速查卡") or by_stem.get("产品-总览")
        if target is not None:
            placed.setdefault(target, []).append(_note_line(entry))
    for page in pages:
        lines = placed.get(page, [])
        texts[page] = replace_block(texts[page], "客户确认口径", "\n".join(lines))
        record["pages"][page.relative_to(vault).as_posix()]["client_confirmations"] = len(lines)
        if texts[page] != page.read_text(encoding="utf-8"):
            write_text(page, texts[page])
    write_json(vault / USED_REL, record)
    return {"pages": len(pages), "parameter_pages": sum(1 for v in record["pages"].values() if v["parameter_rows"]),
            "parameter_rows": sum(v["parameter_rows"] for v in record["pages"].values()),
            "client_confirmations": sum(v.get("client_confirmations", 0) for v in record["pages"].values())}


def used_evidence(vault: Path) -> set[str]:
    path = vault / USED_REL
    if not path.is_file():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return {e for page in (data.get("pages") or {}).values() for e in page.get("evidence_ids") or []}
