#!/usr/bin/env python3
"""Full-text and structured-evidence index of a published vault.

Schema v3 keeps the original `docs` and `chunks` (FTS5) tables untouched while adding:
  - `meta`            schema_version, built_at, doc_count, evidence_count, checksum, source freshness
  - `doc_meta`        source_sha256, content_sha256, uses, flags, source_item_id
  - `evidence`        stable evidence_id per section/table row, with evidence-level version hashes,
                      table_full (complex/merged tables), and client_confirmation
  - `model_aliases`   raw model/SKU codes preserved alongside normalized lookup keys
  - `evidence_fts`    FTS5 index with Chinese bigram + ASCII word tokenization

The index lives in the vault, often on a network share. It is written to a temporary file,
validated, and swapped in atomically; searches read a versioned local copy so readers never
hold the shared file open.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

from kb_common import parse_frontmatter
from sections import classify as classify_subsections, classify_evidence, dictionary_sha, load_dictionary, load_sections


LAYERS = [Path("03_正式知识/10_客户知识"), Path("03_正式知识/20_外部公共知识"), Path("02_源资料/10_净化原文"),
          Path("02_源资料/50_外部调研证据")]
INDEX = Path("02_源资料/knowledge-index.sqlite")
CLIENT_NOTES = Path("05_数据与审核/70_构建状态/client-notes.jsonl")
CONFIG_REL = Path("05_数据与审核/70_构建状态/kb-config.json")
MODULE_TO_SECTION_KEY = {
    "10_公司概述": "company",
    "20_产品介绍": "product",
    "30_解决方案": "solution",
    "40_合作案例": "case",
    "50_行业知识与洞察": "industry",
    "60_FAQ": "faq",
    "70_其他": "other",
}
SCHEMA_VERSION = 3
CJK = re.compile(r"[一-鿿]+")
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-._/]*")
MODEL_RE = re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9\-_/.]*[A-Za-z])(?=[A-Za-z0-9\-_/.]*\d)[A-Za-z0-9][A-Za-z0-9\-_/.]{1,28}(?<![._/\-])(?![A-Za-z0-9])")
MODEL_STOP = {
    "H1", "H2", "H3", "H4", "V0", "V1", "V2", "V3", "T1", "T2", "T3", "T4",
    "B2B", "B2C", "3D", "2D", "4K", "2K", "8K", "5G", "4G", "3G",
    "MP4", "MP3", "UTF8", "UTF-8", "ISO9001", "ISO14001", "ISO45001", "IATF16949",
}
NON_MODEL_CODE_RE = re.compile(
    r"^(?:"
    r"(?:ISO|IEC|ASTM|ASME|ANSI|API|DIN|EN|JIS|GB|GB/T|HG|JB|SH|UL|CSA|NFPA|AWS|BS|MIL|SAE|NACE|CE|ROHS|REACH|FDA|NSF|WRAS)[-/.]?\d[\w.-]*"
    r"|(?:DN|PN|IP|IK|SCH|CL|CLASS)\d+[A-Z]?"
    r"|(?:SUS|SS|AISI)\d{3}[A-Z]?"
    r"|Q(?:235|345|355)[A-Z]?"
    r"|UL94(?:V[0-2]|HB)?"
    r"|\d{2,7}-\d{2}-\d"
    r")$",
    re.I,
)
UNRESOLVED_NOTE_RE = re.compile(
    r"稍后确认|待核对|待确认|暂不确定|暂不确认|待查|待核实|需要修改|有待确认|再确认|后续确认|\b(?:defer|pending|tbd|hold|later)\b",
    re.I,
)
PAGE_LABEL_RE = re.compile(r"(?:第\s*\d+\s*(?:页|张幻灯片|张|节)|Page\s*\d+|Slide\s*\d+|Sheet\s*\S+)", re.I)
FOOTNOTE_RE = re.compile(r"^(?:\*+|注[：:]|备注[：:]|说明[：:]|Note[s]?[：:]|表格出处[：:]|\(\d+\))", re.I)
SKIP_SECTIONS = {
    "来源", "另见",
    "各大类具体单品原件地图（点击直达具体产品页）",
    "二、各大类具体单品原件地图（点击直达具体产品页）",
    "各大类具体单品原件地图",
    "二、各大类具体单品原件地图",
    "其他模块原件地图（按模块列出文件与主要小节）",
    "其他模块原件地图",
}
REPLACE_TRIES = 5


def tokens(text: str) -> str:
    pieces = [word.casefold() for word in WORD.findall(text)]
    for run in CJK.findall(text):
        pieces.extend(run[i:i + 2] for i in range(max(1, len(run) - 1)))
    return " ".join(pieces)


def norm_model(code: str) -> str:
    """Normalized key for candidate lookup only; never used to merge distinct raw models."""
    return re.sub(r"[\s\-_/.]+", "", code).casefold()


def extract_models(text: str) -> list[str]:
    """Extract raw model/SKU-like codes preserving original spelling."""
    found: list[str] = []
    seen: set[str] = set()
    for match in MODEL_RE.finditer(text):
        raw = match.group(0).strip(".-_/")
        if len(raw) < 3 or raw.upper() in MODEL_STOP:
            continue
        # Skip plain measurement values like 10mm, 450mm, 180C, 2026-12-18, 24h
        if re.fullmatch(r"\d+(?:\.\d+)?(?:mm|cm|m|km|kg|g|mg|ml|l|hz|khz|mhz|ghz|v|kv|a|ma|w|kw|mw|bar|mpa|kpa|pa|psi|rpm|h|hr|hrs|s|ms|min|pcs|pc|c|f|k|db|ohm)", raw, re.I):
            continue
        if re.fullmatch(r"\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?", raw):
            continue
        if re.fullmatch(r"P-\d{3}(?:-(?:CUS|MAT|ANM)-\d+(?:\.\d+)?)?", raw, re.I):
            continue
        if NON_MODEL_CODE_RE.fullmatch(raw):
            continue
        if raw not in seen:
            seen.add(raw)
            found.append(raw)
    return found


def aliases_of(fields: dict[str, str]) -> list[str]:
    raw = fields.get("aliases", "")
    try:
        value = json.loads(raw) if raw.startswith("[") else [raw] if raw else []
    except ValueError:
        value = [raw]
    return [str(a) for a in value if str(a).strip()]


def uses_of(fields: dict[str, str]) -> list[str]:
    if fields.get("usage_scope") == "industry_background_only":
        return ["agent"]
    raw = fields.get("uses", "")
    if not raw:
        return []
    try:
        value = json.loads(raw) if raw.startswith("[") else [raw]
    except ValueError:
        value = [p.strip().strip("\"'") for p in raw.strip("[]").split(",") if p.strip()]
    return [str(u).strip() for u in value if str(u).strip()]


def _is_skipped_section(heading: str) -> bool:
    return heading in SKIP_SECTIONS or "原件地图" in heading


def sections(body: str) -> list[tuple[str, str]]:
    """(heading, text) per ## section and per ### inside it; a ### chunk is named "parent > child"."""
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    found, parent, title, lines = [], "正文", "正文", []

    def flush() -> None:
        if lines and not _is_skipped_section(parent):
            found.append((title, "\n".join(lines).strip()))

    for line in body.splitlines():
        if line.startswith("## "):
            flush()
            parent = title = line[3:].strip()
            lines = []
        elif line.startswith("### "):
            flush()
            title, lines = f"{parent} > {line[4:].strip()}", []
        elif not line.startswith(("# ", "> ")):
            lines.append(line)
    flush()
    return [(title, text) for title, text in found if text]


def layer_of(relative: str) -> str:
    return {"10_客户知识": "客户知识", "20_外部公共知识": "外部公共知识", "10_净化原文": "原文", "50_外部调研证据": "外部证据"}.get(
        Path(relative).parts[1], "")


def replace_with_retry(source: Path, target: Path) -> None:
    """os.replace fails on Windows while another process has the target open; try a few times."""
    for attempt in range(REPLACE_TRIES):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == REPLACE_TRIES - 1:
                raise
            time.sleep(0.3)


def _detect_page_label(heading: str, parent: str, chunk: str) -> str:
    for candidate in (heading, parent):
        m = PAGE_LABEL_RE.search(candidate)
        if m:
            return m.group(0).strip()
    m = re.search(r"<!--\s*page[:\s]+([^>]+?)\s*-->", chunk, re.I)
    if m:
        return f"第 {m.group(1).strip()} 页" if m.group(1).strip().isdigit() else m.group(1).strip()
    return ""


def _risk_flags_of(text: str, heading: str, status: str, doc_flags: int) -> list[str]:
    flags: list[str] = []
    combined = f"{heading}\n{text}"
    if "⚠" in combined or "待核对" in heading or "Reducto 图表描述" in heading or "ai_read" in combined:
        flags.append("ocr_unverified")
    if "🕒" in combined or "待客户确认" in combined or status == "待客户确认":
        flags.append("pending_client")
    if "需核实" in combined or "待核实" in combined:
        flags.append("needs_verify")
    if doc_flags > 0 and not flags:
        flags.append("doc_has_flags")
    return flags


def _stable_evidence_id(doc_id: str, kind: str, section: str, locator: str, exact_text: str) -> str:
    payload = f"{doc_id}|{kind}|{section}|{locator}|{re.sub(r'\s+', ' ', exact_text).strip()}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    prefix = {"section": "EVS", "table_row": "EVR", "table_full": "EVT", "client_confirmation": "EVC"}.get(kind, "EV")
    return f"{prefix}-{doc_id}-{digest}"


def _md_cells(line: str) -> list[str]:
    return [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _parse_html_table(html: str) -> tuple[list[str], list[list[str]], bool]:
    """Parse an HTML table into (headers, rows, has_complex_spans)."""
    has_spans = bool(re.search(r"(?i)\b(?:colspan|rowspan)\s*=\s*[\"']?(?:[2-9]|\d{2,})", html))
    tr_blocks = re.findall(r"(?is)<tr\b[^>]*>(.*?)</tr>", html)
    parsed_rows: list[list[str]] = []
    for tr in tr_blocks:
        cells = [
            re.sub(r"\s+", " ", unescape(re.sub(r"(?s)<[^>]+>", " ", cell))).strip()
            for cell in re.findall(r"(?is)<t[hd]\b[^>]*>(.*?)</t[hd]>", tr)
        ]
        if any(cells):
            parsed_rows.append(cells)
    if len(parsed_rows) < 2:
        return (parsed_rows[0] if parsed_rows else []), [], has_spans
    return parsed_rows[0], parsed_rows[1:], has_spans


def extract_section_evidences(
    *,
    doc_id: str,
    layer: str,
    module: str,
    relative: str,
    doc_title: str,
    aliases: list[str],
    source_sha256: str,
    content_sha256: str,
    status: str,
    visibility: str,
    uses: list[str],
    doc_flags: int,
    section_title: str,
    chunk: str,
) -> list[dict[str, Any]]:
    """Split a section into structured evidence units: section text + table rows (or full complex tables)."""
    parent_section = section_title.split(" > ", 1)[0].strip()
    page_label = _detect_page_label(section_title, parent_section, chunk)
    evidences: list[dict[str, Any]] = []
    lines = chunk.splitlines()
    non_table_lines: list[str] = []
    table_idx = 0
    i = 0

    def collect_footnotes(start_idx: int) -> tuple[str, int]:
        notes: list[str] = []
        j = start_idx
        while j < len(lines):
            s = lines[j].strip()
            if not s:
                if notes:
                    break
                j += 1
                continue
            if FOOTNOTE_RE.match(s):
                notes.append(s)
                j += 1
            else:
                break
        return "\n".join(notes), j

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Markdown table block
        if line.lstrip().startswith("|"):
            run: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                run.append(lines[i])
                i += 1
            footnotes, i = collect_footnotes(i)
            table_idx += 1
            table_id = f"T{table_idx}"
            if len(run) >= 3 and re.match(r"^\s*\|?\s*:?-{2,}", run[1]):
                headers = _md_cells(run[0])
                clean_headers = [h for h in headers if h]
                if not clean_headers:
                    full_text = "\n".join(run)
                    evidences.append(_make_evidence(
                        doc_id=doc_id, layer=layer, module=module, relative=relative, doc_title=doc_title,
                        aliases=aliases, source_sha256=source_sha256, content_sha256=content_sha256,
                        status=status, visibility=visibility, uses=uses, doc_flags=doc_flags,
                        kind="table_full", section=section_title, parent_section=parent_section,
                        page_label=page_label, table_id=table_id, row_id="",
                        exact_text=full_text, context_text=chunk[:800], table_headers=[],
                        footnotes=footnotes,
                    ))
                    continue
                for r_idx, row_line in enumerate(run[2:], start=1):
                    if row_line.strip().startswith("（表格共"):
                        continue
                    cells = _md_cells(row_line)
                    if not any(cells):
                        continue
                    pairs = []
                    for col_i, h in enumerate(headers):
                        val = cells[col_i] if col_i < len(cells) else ""
                        if h or val:
                            pairs.append(f"{h or f'列{col_i + 1}'}: {val}")
                    row_exact = " | ".join(pairs)
                    row_context = f"{doc_title} · {section_title}" + (f"（{page_label}）" if page_label and page_label not in section_title else "")
                    if footnotes:
                        row_context += f"\n附注：{footnotes}"
                    evidences.append(_make_evidence(
                        doc_id=doc_id, layer=layer, module=module, relative=relative, doc_title=doc_title,
                        aliases=aliases, source_sha256=source_sha256, content_sha256=content_sha256,
                        status=status, visibility=visibility, uses=uses, doc_flags=doc_flags,
                        kind="table_row", section=section_title, parent_section=parent_section,
                        page_label=page_label, table_id=table_id, row_id=f"R{r_idx}",
                        exact_text=row_exact, context_text=row_context, table_headers=headers,
                        footnotes=footnotes,
                    ))
            else:
                non_table_lines.extend(run)
                if footnotes:
                    non_table_lines.append(footnotes)
            continue

        # HTML table block
        if stripped.lower().startswith("<table"):
            html_lines = [line]
            i += 1
            while i < len(lines) and "</table>" not in html_lines[-1].lower():
                html_lines.append(lines[i])
                i += 1
            footnotes, i = collect_footnotes(i)
            table_idx += 1
            table_id = f"T{table_idx}"
            html_block = "\n".join(html_lines)
            headers, data_rows, has_spans = _parse_html_table(html_block)
            if has_spans or not headers or not data_rows:
                plain = re.sub(r"\s+", " ", unescape(re.sub(r"(?s)<[^>]+>", " ", html_block))).strip()
                evidences.append(_make_evidence(
                    doc_id=doc_id, layer=layer, module=module, relative=relative, doc_title=doc_title,
                    aliases=aliases, source_sha256=source_sha256, content_sha256=content_sha256,
                    status=status, visibility=visibility, uses=uses, doc_flags=doc_flags,
                    kind="table_full", section=section_title, parent_section=parent_section,
                    page_label=page_label, table_id=table_id, row_id="",
                    exact_text=plain, context_text=f"{doc_title} · {section_title}" + (f"\n附注：{footnotes}" if footnotes else ""),
                    table_headers=headers, footnotes=footnotes,
                    extra_flags=["complex_table_merged_cells"] if has_spans else [],
                ))
            else:
                for r_idx, cells in enumerate(data_rows, start=1):
                    pairs = []
                    for col_i, h in enumerate(headers):
                        val = cells[col_i] if col_i < len(cells) else ""
                        if h or val:
                            pairs.append(f"{h or f'列{col_i + 1}'}: {val}")
                    row_exact = " | ".join(pairs)
                    row_context = f"{doc_title} · {section_title}" + (f"\n附注：{footnotes}" if footnotes else "")
                    evidences.append(_make_evidence(
                        doc_id=doc_id, layer=layer, module=module, relative=relative, doc_title=doc_title,
                        aliases=aliases, source_sha256=source_sha256, content_sha256=content_sha256,
                        status=status, visibility=visibility, uses=uses, doc_flags=doc_flags,
                        kind="table_row", section=section_title, parent_section=parent_section,
                        page_label=page_label, table_id=table_id, row_id=f"R{r_idx}",
                        exact_text=row_exact, context_text=row_context, table_headers=headers,
                        footnotes=footnotes,
                    ))
            continue

        non_table_lines.append(line)
        i += 1

    prose = "\n".join(non_table_lines).strip()
    if prose:
        evidences.insert(0, _make_evidence(
            doc_id=doc_id, layer=layer, module=module, relative=relative, doc_title=doc_title,
            aliases=aliases, source_sha256=source_sha256, content_sha256=content_sha256,
            status=status, visibility=visibility, uses=uses, doc_flags=doc_flags,
            kind="section", section=section_title, parent_section=parent_section,
            page_label=page_label, table_id="", row_id="",
            exact_text=prose, context_text=chunk[:1200], table_headers=[], footnotes="",
        ))
    return evidences


def _make_evidence(
    *,
    doc_id: str,
    layer: str,
    module: str,
    relative: str,
    doc_title: str,
    aliases: list[str],
    source_sha256: str,
    content_sha256: str,
    status: str,
    visibility: str,
    uses: list[str],
    doc_flags: int,
    kind: str,
    section: str,
    parent_section: str,
    page_label: str,
    table_id: str,
    row_id: str,
    exact_text: str,
    context_text: str,
    table_headers: list[str],
    footnotes: str,
    extra_flags: list[str] | None = None,
) -> dict[str, Any]:
    locator = f"{page_label}:{table_id}:{row_id}"
    ev_id = _stable_evidence_id(doc_id, kind, section, locator, exact_text)
    models = extract_models(f"{doc_title} {' '.join(aliases)} {section} {exact_text}")
    subject = models[0] if models else doc_title
    risk_flags = _risk_flags_of(exact_text, section, status, doc_flags)
    for f in extra_flags or []:
        if f not in risk_flags:
            risk_flags.append(f)
    token_source = " ".join([
        doc_title, *aliases, section, parent_section, page_label,
        " ".join(table_headers), exact_text, footnotes, " ".join(models),
    ])
    evidence_content = json.dumps(
        {
            "exact_text": exact_text,
            "table_headers": table_headers,
            "footnotes": footnotes,
            "page_label": page_label,
            "table_id": table_id,
            "row_id": row_id,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return {
        "evidence_id": ev_id,
        "doc_id": doc_id,
        "layer": layer,
        "module": module,
        "path": relative,
        "title": doc_title,
        "source_sha256": source_sha256,
        "content_sha256": hashlib.sha256(evidence_content.encode("utf-8")).hexdigest(),
        "status": status,
        "visibility": visibility,
        "uses": uses,
        "kind": kind,
        "section": section,
        "parent_section": parent_section,
        "page_label": page_label,
        "table_id": table_id,
        "row_id": row_id,
        "subject": subject,
        "exact_text": exact_text,
        "context_text": context_text,
        "table_headers": table_headers,
        "footnotes": footnotes,
        "risk_flags": risk_flags,
        "models": models,
        "_tokens": tokens(token_source),
    }


def is_unresolved_client_note(answer: str, note: str = "") -> bool:
    """Return True when a client-notes.jsonl reply explicitly defers or leaves confirmation unresolved."""
    text = f"{answer}\n{note}".strip()
    if not text:
        return True
    return bool(UNRESOLVED_NOTE_RE.search(text))


def _client_note_evidences(project: Path) -> list[dict[str, Any]]:
    """Index authoritative client confirmation notes from client-notes.jsonl (CUS only, never MAT/ANM)."""
    notes_path = project / CLIENT_NOTES
    if not notes_path.is_file():
        return []
    raw_bytes = notes_path.read_bytes()
    source_hash = hashlib.sha256(raw_bytes).hexdigest()
    found: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(raw_bytes.decode("utf-8", errors="replace").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or f"NOTE-{idx}").strip()
        # Exclude MAT / ANM / internal-only records from customer confirmation evidence.
        if re.search(r"-(?:MAT|ANM)-", cid, re.I):
            continue
        answer = str(entry.get("answer") or "").strip()
        note = str(entry.get("note") or "").strip()
        question = str(entry.get("question") or "").strip()
        if not (answer or note):
            continue
        unresolved = is_unresolved_client_note(answer, note)
        parts = [f"客户确认 {cid}"]
        if question:
            parts.append(f"问题：{question}")
        if answer:
            parts.append(f"客户答复：{answer}")
        if note and note not in answer:
            parts.append(f"备注：{note}")
        exact_text = "\n".join(parts)
        record_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()
        ev_id = _stable_evidence_id("CLIENT-NOTES", "client_confirmation", cid, f"L{idx}", exact_text)
        models = extract_models(exact_text)
        found.append({
            "evidence_id": ev_id,
            "doc_id": f"CUS-{cid}",
            "layer": "客户确认",
            "module": "客户确认",
            "path": CLIENT_NOTES.as_posix(),
            "title": f"客户确认 {cid}",
            "source_sha256": source_hash,
            "content_sha256": record_hash,
            "status": "待客户确认" if unresolved else "有效",
            "visibility": "internal" if unresolved else "public",
            "uses": ["agent"] if unresolved else ["article", "website", "crm", "agent"],
            "kind": "client_confirmation",
            "section": cid,
            "parent_section": "客户确认",
            "page_label": f"L{idx}",
            "table_id": "",
            "row_id": f"L{idx}",
            "subject": models[0] if models else cid,
            "exact_text": exact_text,
            "context_text": exact_text,
            "table_headers": [],
            "footnotes": f"来源：{entry.get('from', '客户确认')}（{entry.get('at', '')}）",
            "risk_flags": ["pending_client"] if unresolved else [],
            "models": models,
            "_tokens": tokens(exact_text),
        })
    return found


def _load_vault_section_rules(project: Path) -> dict[str, list[dict[str, Any]]]:
    cfg_path = project / CONFIG_REL
    cfg: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cfg = {}
    return load_sections(cfg, load_dictionary(project))


def _superseded_names(project: Path) -> set[str]:
    """Titles / doc_ids / file names of documents kb-config.json `superseded_docs` replaces with newer ones."""
    cfg_path = project / CONFIG_REL
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        cfg = {}
    return {str(k).strip().casefold() for k in (cfg.get("superseded_docs") or {}) if str(k).strip()}


def classify_query_subsections(
    project: Path,
    query: str,
    *,
    rules: dict[str, list[dict[str, Any]]] | None = None,
) -> list[str]:
    """Identify standard subsections (from sections-default.json + kb-config) matching a query."""
    rules = rules if rules is not None else _load_vault_section_rules(project)
    hits: list[str] = []
    for sec_list in rules.values():
        for name in classify_subsections(query, sec_list):
            if name not in hits:
                hits.append(name)
    return hits


def _classify_evidence_subsections(ev: dict[str, Any], rules: dict[str, list[dict[str, Any]]],
                                   dictionary: dict[str, Any] | None = None) -> list[tuple[str, str]]:
    """Assign (module_key, subsection_name) tags to one evidence record from its headings and the 客户词典."""
    return classify_evidence(
        module=str(ev.get("module") or ""), title=str(ev.get("title") or ""),
        parent=str(ev.get("parent_section") or ""), section=str(ev.get("section") or ""),
        kind=str(ev.get("kind") or ""), rules=rules, dictionary=dictionary,
    )


def build(project: Path) -> dict[str, Any]:
    path = project / INDEX
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(suffix=".sqlite", dir=path.parent)
    os.close(handle)
    temp = Path(temp_name)
    temp.unlink()
    connection = sqlite3.connect(temp)
    try:
        connection.execute("create table meta (key text primary key, value text)")
        connection.execute("create table docs (doc_id text, title text, tier text, visibility text, module text, path text, status text, layer text, aliases text)")
        connection.execute("create table doc_meta (doc_id text primary key, source_sha256 text, content_sha256 text, uses text, flags integer, source_item_id text)")
        connection.execute("create virtual table chunks using fts5(doc_id unindexed, section unindexed, text unindexed, tokens)")
        connection.execute(
            "create table evidence ("
            "evidence_id text primary key, doc_id text, layer text, module text, path text, title text, "
            "source_sha256 text, content_sha256 text, status text, visibility text, uses text, kind text, "
            "section text, parent_section text, page_label text, table_id text, row_id text, subject text, "
            "exact_text text, context_text text, table_headers text, footnotes text, risk_flags text, models text)"
        )
        connection.execute("create table model_aliases (norm_code text, raw_code text, evidence_id text, doc_id text)")
        connection.execute("create table evidence_subsections (evidence_id text, module_key text, subsection text)")
        connection.execute("create index idx_model_aliases_norm on model_aliases(norm_code)")
        connection.execute("create index idx_model_aliases_raw on model_aliases(raw_code)")
        connection.execute("create index idx_evidence_doc on evidence(doc_id)")
        connection.execute("create index idx_evidence_layer_status on evidence(layer, status)")
        connection.execute("create index idx_ev_sub_eid on evidence_subsections(evidence_id)")
        connection.execute("create index idx_ev_sub_name on evidence_subsections(subsection)")
        connection.execute("create virtual table evidence_fts using fts5(evidence_id unindexed, tokens)")

        section_rules = _load_vault_section_rules(project)
        dictionary = load_dictionary(project)
        superseded = _superseded_names(project)
        count = 0
        doc_count = 0
        evidence_count = 0
        checksum_hasher = hashlib.sha256()
        file_hashes: dict[str, str] = {}

        def insert_evidence(ev: dict[str, Any]) -> None:
            nonlocal evidence_count
            connection.execute(
                "insert or replace into evidence values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ev["evidence_id"], ev["doc_id"], ev["layer"], ev["module"], ev["path"], ev["title"],
                    ev["source_sha256"], ev["content_sha256"], ev["status"], ev["visibility"],
                    json.dumps(ev["uses"], ensure_ascii=False), ev["kind"], ev["section"], ev["parent_section"],
                    ev["page_label"], ev["table_id"], ev["row_id"], ev["subject"], ev["exact_text"],
                    ev["context_text"], json.dumps(ev["table_headers"], ensure_ascii=False), ev["footnotes"],
                    json.dumps(ev["risk_flags"], ensure_ascii=False), json.dumps(ev["models"], ensure_ascii=False),
                ),
            )
            connection.execute("insert into evidence_fts values (?,?)", (ev["evidence_id"], ev["_tokens"]))
            for raw_code in ev["models"]:
                connection.execute(
                    "insert into model_aliases values (?,?,?,?)",
                    (norm_model(raw_code), raw_code, ev["evidence_id"], ev["doc_id"]),
                )
            for mk, sub_name in _classify_evidence_subsections(ev, section_rules, dictionary):
                connection.execute(
                    "insert into evidence_subsections values (?,?,?)",
                    (ev["evidence_id"], mk, sub_name),
                )
            checksum_hasher.update(ev["evidence_id"].encode("utf-8"))
            evidence_count += 1

        for page in sorted(p for layer in LAYERS for p in (project / layer).rglob("*.md")):
            raw_bytes = page.read_bytes()
            text = raw_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            fields = parse_frontmatter(text)
            if not fields.get("doc_id"):
                continue  # Hand-written notes are the reader's own; they are not indexed.
            status = "待重整" if fields.get("source_refresh_required", "").casefold() == "true" else fields.get("status", "有效")
            relative = page.relative_to(project).as_posix()
            if superseded and status == "有效" and {fields["doc_id"].casefold(), page.stem.casefold(),
                                                    fields.get("title", "").casefold()} & superseded:
                status = "已替代"
            aliases = aliases_of(fields)
            uses = uses_of(fields)
            layer = layer_of(relative)
            content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            source_sha256 = fields.get("source_sha256", "") or content_sha256
            try:
                doc_flags = int(fields.get("flags", "0") or 0)
            except ValueError:
                doc_flags = 0
            doc_title = fields.get("title", page.stem)
            module = fields.get("module", "") or ""
            visibility = fields.get("visibility", "") or ""
            connection.execute("insert into docs values (?,?,?,?,?,?,?,?,?)",
                               (fields["doc_id"], doc_title, fields.get("tier"), visibility,
                                module, relative, status, layer, "、".join(aliases)))
            connection.execute("insert or replace into doc_meta values (?,?,?,?,?,?)",
                               (fields["doc_id"], source_sha256, content_sha256,
                                json.dumps(uses, ensure_ascii=False), doc_flags, fields.get("source_item_id", "")))
            file_hashes[relative] = content_sha256
            doc_count += 1
            if status in {"已失效", "待重整"}:
                continue
            body = text.split("\n---\n", 1)[-1]
            names = " ".join([doc_title, *aliases])
            for title, chunk in sections(body):
                connection.execute("insert into chunks values (?,?,?,?)", (fields["doc_id"], title, chunk, tokens(f"{names} {title} {chunk}")))
                count += 1
                for ev in extract_section_evidences(
                    doc_id=fields["doc_id"], layer=layer, module=module, relative=relative,
                    doc_title=doc_title, aliases=aliases, source_sha256=source_sha256,
                    content_sha256=content_sha256, status=status, visibility=visibility,
                    uses=uses, doc_flags=doc_flags, section_title=title, chunk=chunk,
                ):
                    insert_evidence(ev)

        for ev in _client_note_evidences(project):
            insert_evidence(ev)

        notes_path = project / CLIENT_NOTES
        notes_hash = hashlib.sha256(notes_path.read_bytes()).hexdigest() if notes_path.is_file() else ""

        checksum = checksum_hasher.hexdigest()[:16]
        meta_rows = {
            "schema_version": str(SCHEMA_VERSION),
            "built_at": datetime.now().isoformat(timespec="seconds"),
            "doc_count": str(doc_count),
            "chunk_count": str(count),
            "evidence_count": str(evidence_count),
            "checksum": checksum,
            "client_notes_sha256": notes_hash,
            "dictionary_sha256": dictionary_sha(project),
            "file_hashes": json.dumps(file_hashes, ensure_ascii=False, sort_keys=True),
        }
        connection.executemany("insert or replace into meta values (?,?)", list(meta_rows.items()))
        connection.commit()

        # Verify integrity before atomic swap.
        check_version = connection.execute("select value from meta where key = 'schema_version'").fetchone()
        if not check_version or int(check_version[0]) != SCHEMA_VERSION:
            raise RuntimeError("索引 Schema 校验失败，已保留旧索引")
        connection.close()
        replace_with_retry(temp, path)
        return {
            "index": str(path),
            "schema_version": SCHEMA_VERSION,
            "docs": doc_count,
            "chunks": count,
            "evidence": evidence_count,
            "checksum": checksum,
        }
    except Exception:
        try:
            connection.close()
        except Exception:
            pass
        temp.unlink(missing_ok=True)
        raise


def local_copy(project: Path) -> Path:
    """A versioned copy of the vault's index on this computer, so concurrent readers never collide."""
    source = project / INDEX
    stat = source.stat()
    key = hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest()[:16]
    folder = Path(tempfile.gettempdir()) / "cek-index"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{key}.{stat.st_size}.{stat.st_mtime_ns}.sqlite"
    if not target.is_file():
        partial = folder / f"{key}.{os.getpid()}.part"
        shutil.copyfile(source, partial)
        try:
            os.replace(partial, target)
        except OSError:
            partial.unlink(missing_ok=True)
            if not target.is_file():
                raise
        for old in folder.glob(f"{key}.*.sqlite"):
            if old != target:
                try:
                    old.unlink()
                except OSError:
                    pass
    return target


def index_info(project: Path, *, verify_sources: bool = False) -> dict[str, Any]:
    """Inspect index presence and schema version; never silently treat an older index as empty."""
    source = project / INDEX
    if not source.is_file():
        return {"exists": False, "schema_version": 0, "needs_rebuild": True, "reason": "索引文件不存在"}
    connection = sqlite3.connect(local_copy(project))
    try:
        tables = {row[0] for row in connection.execute("select name from sqlite_master where type in ('table', 'view')").fetchall()}
        if "meta" not in tables or "evidence" not in tables:
            return {"exists": True, "schema_version": 1, "needs_rebuild": True, "reason": "旧版索引，需运行 kb_index.py build 升级"}
        meta = dict(connection.execute("select key, value from meta").fetchall())
        ver = int(meta.get("schema_version") or 1)
        result = {
            "exists": True,
            "schema_version": ver,
            "needs_rebuild": ver != SCHEMA_VERSION,
            "built_at": meta.get("built_at", ""),
            "doc_count": int(meta.get("doc_count") or 0),
            "evidence_count": int(meta.get("evidence_count") or 0),
            "checksum": meta.get("checksum", ""),
        }
        if verify_sources and not result["needs_rebuild"]:
            if meta.get("file_hashes"):
                indexed_docs = json.loads(meta["file_hashes"])
            else:
                indexed_docs = {
                    row[0]: row[1]
                    for row in connection.execute(
                        "select d.path, m.content_sha256 from docs d "
                        "join doc_meta m on m.doc_id = d.doc_id"
                    ).fetchall()
                }
            current_docs: dict[str, str] = {}
            for layer in LAYERS:
                for page in (project / layer).rglob("*.md"):
                    raw_bytes = page.read_bytes()
                    text = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                    fields = parse_frontmatter(text)
                    if fields.get("doc_id"):
                        current_docs[page.relative_to(project).as_posix()] = hashlib.sha256(raw_bytes).hexdigest()
            notes_path = project / CLIENT_NOTES
            current_notes_hash = hashlib.sha256(notes_path.read_bytes()).hexdigest() if notes_path.is_file() else ""
            if current_docs != indexed_docs or current_notes_hash != meta.get("client_notes_sha256", ""):
                result["needs_rebuild"] = True
                result["reason"] = "来源文件或客户确认记录已变化，需运行 kb_index.py build 重建索引"
            elif dictionary_sha(project) != meta.get("dictionary_sha256", ""):
                result["needs_rebuild"] = True
                result["reason"] = "客户词典已变化，需运行 kb_index.py build 重建索引"
        return result
    except sqlite3.DatabaseError as exc:
        return {"exists": True, "schema_version": 0, "needs_rebuild": True, "reason": f"索引损坏或不可读：{exc}"}
    finally:
        connection.close()


def _hydrate_evidence(row: tuple[Any, ...]) -> dict[str, Any]:
    keys = (
        "evidence_id", "doc_id", "layer", "module", "path", "title",
        "source_sha256", "content_sha256", "status", "visibility", "uses", "kind",
        "section", "parent_section", "page_label", "table_id", "row_id", "subject",
        "exact_text", "context_text", "table_headers", "footnotes", "risk_flags", "models",
    )
    item = dict(zip(keys, row))
    for field in ("uses", "table_headers", "risk_flags", "models"):
        raw = item.get(field) or "[]"
        try:
            item[field] = json.loads(raw)
        except (TypeError, ValueError):
            item[field] = []
    return item


def _attach_subsections(connection: sqlite3.Connection, items: list[dict[str, Any]]) -> None:
    if not items:
        return
    try:
        eids = [it["evidence_id"] for it in items]
        placeholders = ",".join("?" * len(eids))
        rows = connection.execute(
            f"select evidence_id, subsection from evidence_subsections where evidence_id in ({placeholders})",
            eids,
        ).fetchall()
    except sqlite3.OperationalError:
        for it in items:
            it.setdefault("subsections", [])
        return
    by_eid: dict[str, list[str]] = {}
    for eid, sub in rows:
        lst = by_eid.setdefault(eid, [])
        if sub not in lst:
            lst.append(sub)
    for it in items:
        it["subsections"] = by_eid.get(it["evidence_id"], [])


def get_evidence(project: Path, evidence_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch evidence records by stable evidence_id."""
    if not evidence_ids:
        return {}
    info = index_info(project)
    if not info.get("exists") or info.get("needs_rebuild"):
        return {}
    connection = sqlite3.connect(local_copy(project))
    try:
        placeholders = ",".join("?" * len(evidence_ids))
        rows = connection.execute(f"select * from evidence where evidence_id in ({placeholders})", evidence_ids).fetchall()
        items = [_hydrate_evidence(r) for r in rows]
        _attach_subsections(connection, items)
        return {ev["evidence_id"]: ev for ev in items}
    finally:
        connection.close()


def search_evidence(
    project: Path,
    query: str,
    *,
    models: list[str] | None = None,
    layers: list[str] | None = None,
    modules: list[str] | None = None,
    allowed_use: str | None = None,
    exclude_statuses: set[str] | None = None,
    limit: int = 20,
    connection: sqlite3.Connection | None = None,
    schema_version: int | None = None,
) -> dict[str, Any]:
    """Structured search: exact raw model -> normalized alias candidates -> FTS5/BM25.

    Returns {"status": "ok"|"needs_rebuild"|"missing_index", "items": [...], "match_modes": {...}}.
    """
    owns_conn = connection is None
    if owns_conn:
        info = index_info(project)
        if not info.get("exists"):
            return {"status": "missing_index", "reason": info.get("reason", ""), "items": []}
        if info.get("needs_rebuild"):
            return {"status": "needs_rebuild", "reason": info.get("reason", ""), "items": []}
        ver = info["schema_version"]
        connection = sqlite3.connect(local_copy(project))
    else:
        ver = schema_version or SCHEMA_VERSION

    blocked_statuses = exclude_statuses if exclude_statuses is not None else {"已失效", "待重整", "已替代"}
    try:
        results: dict[str, dict[str, Any]] = {}
        order: list[str] = []

        def acceptable(ev: dict[str, Any]) -> bool:
            if ev["status"] in blocked_statuses:
                return False
            if layers and ev["layer"] not in layers:
                return False
            if modules and ev["module"] not in modules:
                return False
            if allowed_use and ev["uses"] and allowed_use not in ev["uses"]:
                return False
            return True

        def add_hit(ev: dict[str, Any], match_mode: str, rank_score: float) -> None:
            if not acceptable(ev):
                return
            eid = ev["evidence_id"]
            if eid not in results:
                ev["match_mode"] = match_mode
                ev["score"] = rank_score
                results[eid] = ev
                order.append(eid)

        # 1. Exact raw model lookup, then normalized alias lookup (never merging distinct raw models).
        explicit_models = list(dict.fromkeys([*(models or []), *extract_models(query)]))
        for code in explicit_models:
            rows = connection.execute(
                "select e.* from model_aliases m join evidence e on e.evidence_id = m.evidence_id "
                "where lower(m.raw_code) = lower(?) limit ?",
                (code, limit * 2),
            ).fetchall()
            for r in rows:
                add_hit(_hydrate_evidence(r), "exact_model", 100.0)
            norm_key = norm_model(code)
            alias_rows = connection.execute(
                "select e.* from model_aliases m join evidence e on e.evidence_id = m.evidence_id "
                "where m.norm_code = ? and lower(m.raw_code) != lower(?) limit ?",
                (norm_key, code, limit * 2),
            ).fetchall()
            for r in alias_rows:
                ev = _hydrate_evidence(r)
                ev["alias_candidate_for"] = code
                add_hit(ev, "alias_model", 80.0)

        # 2. FTS5/BM25 lexical search over structured evidence units.
        terms = sorted({f'"{piece}"' for piece in tokens(query).split()})
        if terms:
            fts_rows = connection.execute(
                "select e.*, bm25(evidence_fts) as rnk from evidence_fts f "
                "join evidence e on e.evidence_id = f.evidence_id "
                "where evidence_fts match ? order by rnk limit ?",
                (" OR ".join(terms), limit * 4),
            ).fetchall()
            for r in fts_rows:
                ev = _hydrate_evidence(r[:-1])
                bm25_val = float(r[-1]) if r[-1] is not None else 0.0
                add_hit(ev, "fts5", -bm25_val)

        items = [results[eid] for eid in order[:limit]]
        _attach_subsections(connection, items)
        return {"status": "ok", "schema_version": ver, "items": items}
    finally:
        if owns_conn:
            connection.close()


def search(project: Path, query: str, limit: int, visibility: str | None, tier: str | None,
           layers: list[str] | None = None) -> list[dict[str, Any]]:
    terms = sorted({f'"{piece}"' for piece in tokens(query).split()})
    if not terms or not (project / INDEX).is_file():
        return []
    connection = sqlite3.connect(local_copy(project))
    has_meta = connection.execute("select 1 from sqlite_master where name = 'doc_meta'").fetchone()
    sql = f"select d.title, d.layer, d.tier, d.visibility, d.status, d.path, c.section, c.text, {'m.uses' if has_meta else 'null'} "
    sql += "from chunks c join docs d on d.doc_id = c.doc_id "
    if has_meta:
        sql += "left join doc_meta m on m.doc_id = d.doc_id "
    sql += "where chunks match ? and d.status not in ('待重整','已替代')"
    parameters: list[Any] = [" OR ".join(terms)]
    if visibility:
        sql += " and d.visibility = ?"
        parameters.append(visibility)
    if tier:
        sql += " and d.tier = ?"
        parameters.append(tier)
    if layers:
        sql += " and d.layer in (" + ",".join("?" * len(layers)) + ")"
        parameters.extend(layers)
    sql += " order by rank limit ?"
    parameters.append(limit)
    try:
        rows = connection.execute(sql, parameters).fetchall()
    except sqlite3.OperationalError:
        rows = []  # An index from an older version has no layer names to filter on.
    connection.close()
    keys = ("title", "layer", "tier", "visibility", "status", "path", "section", "text")
    return [{**dict(zip(keys, row[:-1])), "uses": uses_of({"uses": row[-1] or ""})} for row in rows]


def main() -> int:
    parser = argparse.ArgumentParser(description="Index a published vault, or search it.")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("build")
    one.add_argument("--project", required=True)
    info_cmd = sub.add_parser("info")
    info_cmd.add_argument("--project", required=True)
    find = sub.add_parser("search")
    find.add_argument("--project", required=True)
    find.add_argument("--query", required=True)
    find.add_argument("--limit", type=int, default=10)
    find.add_argument("--visibility", choices=["public", "internal"])
    find.add_argument("--tier", choices=["T1", "T2", "T3", "T4"])
    find.add_argument("--layer", action="append", choices=["客户知识", "外部公共知识", "原文", "外部证据"],
                      help="Only these layers; repeat")
    ev_cmd = sub.add_parser("search-evidence")
    ev_cmd.add_argument("--project", required=True)
    ev_cmd.add_argument("--query", required=True)
    ev_cmd.add_argument("--model", action="append", default=[])
    ev_cmd.add_argument("--limit", type=int, default=15)
    ev_cmd.add_argument("--layer", action="append", choices=["客户知识", "外部公共知识", "原文", "外部证据", "客户确认"])
    ev_cmd.add_argument("--allowed-use", default=None)
    args = parser.parse_args()
    project = Path(args.project).resolve()
    if args.command == "build":
        result: Any = build(project)
    elif args.command == "info":
        result = index_info(project)
    elif args.command == "search-evidence":
        result = search_evidence(project, args.query, models=args.model, layers=args.layer, allowed_use=args.allowed_use, limit=args.limit)
    else:
        result = search(project, args.query, args.limit, args.visibility, args.tier, args.layer)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
