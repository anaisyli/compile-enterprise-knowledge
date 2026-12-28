#!/usr/bin/env python3
"""Read the formal knowledge pages the way a checker would: what each ## section really says.

Shared by light_mode.py finalize (page checks), the coverage page (what counts as “有”) and the
source ledger (which source passages the pages cite).

- A *program block* (`<!-- 程序生成:<kind> 开始 -->` … `结束 -->`) is written by kb_tables.py from
  the source text; it is trusted as is and never counted as model writing.
- A `## …原件地图` section is navigation only.
- Every other non-empty line of a canonical section is a *fact line* the model wrote. It needs a
  citation (a link to a source page, a client confirmation or an external page), and every number
  and model code in it must appear in the cited text.
- A fact line that only says something is missing or must not be claimed is *negative*: a section
  with nothing but negative lines does not cover its sub-section.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import kb_index
from sections import load_dictionary, normalize_heading


CUSTOMER_DIR = Path("03_正式知识/10_客户知识")
PROGRAM_BLOCK_RE = re.compile(r"<!-- 程序生成:(\S+) 开始 -->.*?<!-- 程序生成:\1 结束 -->", re.S)
LINK_RE = re.compile(r"!?\[\[([^\]|#]*?)(?:#([^\]|]*?))?(?:\\?\|([^\]]*))?\]\]")
NEGATIVE_RE = re.compile(
    r"未找到|找不到|没有(?:找到|证明|提供|资料|可核实|证据|统一|承诺)?|未提供|未证明|未见|未核实|尚未|暂无|无法|缺少|"
    r"不得|不能|不可|不要|不应|不代表|不构成|不等于|不提供|不承诺|不宣称|不据此|不推断|"
    r"\bnot (?:provide|available|confirmed|verified)\b|\bno (?:evidence|record)\b", re.I)
UNCHECKED_H2 = {"来源", "主要来源", "另见", "需核实", "公开表达限制", "使用限制", "通用口径与边界"}
ID_RE = re.compile(r"\b(?:P-\d{3}-)?(?:CUS|MAT|ANM)-\d+(?:\.\d+)?\b|\bP-\d{3}\b", re.I)
NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")


def strip_links(text: str) -> str:
    return LINK_RE.sub(lambda m: "" if m.group(0).startswith("!") or "〔" in (m.group(3) or "") else (m.group(3) or m.group(2) or m.group(1)), text)


def _norm(text: str) -> str:
    # Spacing, hyphens and thousands separators vary between OCR text and a written line.
    return re.sub(r"[\s\\*,，\-‐–—_/]+", "", str(text or "")).casefold()


def is_negative(text: str) -> bool:
    """A line that mostly says something is missing or must not be claimed."""
    clauses = [c for c in re.split(r"[；;，,。!?！？]", text) if c.strip()]
    hits = sum(1 for c in clauses if NEGATIVE_RE.search(c))
    return bool(clauses) and hits * 2 >= len(clauses)


class SourceIndex:
    """Source passages of a vault, looked up by an Obsidian link target and anchor."""

    def __init__(self, vault: Path) -> None:
        self.vault = vault
        self.docs: dict[str, dict[str, Any]] = {}
        self.by_path: dict[str, str] = {}
        self.by_stem: dict[str, list[str]] = {}
        self.evidence: dict[str, list[dict[str, Any]]] = {}
        self.client_terms = {str(t).casefold() for t in load_dictionary(vault).get("client_terms") or []}
        index = vault / kb_index.INDEX
        if not index.is_file():
            return
        conn = sqlite3.connect(kb_index.local_copy(vault))
        try:
            for doc_id, title, path, status, layer in conn.execute("select doc_id, title, path, status, layer from docs"):
                rel = str(path or "")[:-3] if str(path or "").endswith(".md") else str(path or "")
                self.docs[doc_id] = {"doc_id": doc_id, "title": title, "path": rel, "status": status, "layer": layer}
                self.by_path[rel.casefold()] = doc_id
                self.by_stem.setdefault(Path(rel).name.casefold(), []).append(doc_id)
            for row in conn.execute(
                "select evidence_id, doc_id, section, parent_section, kind, exact_text, table_id, table_headers, models, status "
                "from evidence where layer = '原文'"
            ):
                eid, doc_id, section, parent, kind, text, table_id, headers, models, status = row
                self.evidence.setdefault(doc_id, []).append({
                    "evidence_id": eid, "doc_id": doc_id, "section": section or "", "parent": parent or "",
                    "kind": kind or "", "text": text or "", "table_id": table_id or "",
                    "headers": json.loads(headers or "[]"), "models": json.loads(models or "[]"), "status": status or "",
                })
        finally:
            conn.close()

    def resolve(self, target: str) -> str | None:
        value = target.strip().rstrip("\\").strip().replace("\\", "/")
        if value.endswith(".md"):
            value = value[:-3]
        prefix = self.vault.name + "/"
        if value.startswith(prefix):
            value = value[len(prefix):]
        hit = self.by_path.get(value.casefold())
        if hit:
            return hit
        if "/" in value:
            ends = [d for p, d in self.by_path.items() if p.endswith("/" + value.casefold())]
            return ends[0] if len(ends) == 1 else None
        stems = self.by_stem.get(value.casefold()) or []
        return stems[0] if len(stems) == 1 else None

    def passages(self, doc_id: str, anchor: str | None) -> list[dict[str, Any]]:
        items = self.evidence.get(doc_id, [])
        if not anchor:
            return items
        key = normalize_heading(anchor)
        picked = [e for e in items if normalize_heading(e["section"]) == key
                  or normalize_heading(e["parent"]) == key
                  or normalize_heading(e["section"].split(" > ")[0]) == key]
        return picked

    def cited_text(self, target: str, anchor: str | None) -> tuple[str | None, list[str]]:
        """(text the link points at, evidence ids); text None when the link resolves to nothing."""
        value = target.strip().rstrip("\\").strip().replace("\\", "/")
        if "05_数据与审核" in value or "03_正式知识/20_外部公共知识" in value or value.startswith("外部-"):
            path = self.vault / (value[len(self.vault.name) + 1:] if value.startswith(self.vault.name + "/") else value)
            path = path if path.suffix == ".md" else path.with_suffix(".md")
            if not path.is_file() and value.startswith("外部-"):
                found = list((self.vault / "03_正式知识/20_外部公共知识").rglob(value + ".md"))
                path = found[0] if found else path
            text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
            notes = self.vault / kb_index.CLIENT_NOTES
            if "05_数据与审核" in value and notes.is_file():
                text += "\n" + notes.read_text(encoding="utf-8", errors="replace")
            return (text or None), []
        doc_id = self.resolve(value)
        if not doc_id:
            return None, []
        items = self.passages(doc_id, anchor)
        if anchor and items:
            return "\n".join(e["text"] for e in items), [e["evidence_id"] for e in items]
        # A link to a whole document (or a heading it no longer has) still backs the numbers,
        # but does not mark every passage of the document as written into the page.
        return "\n".join(e["text"] for e in self.passages(doc_id, None)), []


@dataclass
class FactLine:
    text: str
    cited: bool
    negative: bool
    mismatches: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)


@dataclass
class PageSection:
    h2: str
    program: bool = False
    program_chars: int = 0
    navigation: bool = False
    facts: list[FactLine] = field(default_factory=list)

    @property
    def positive_cited(self) -> int:
        return sum(1 for f in self.facts if f.cited and not f.negative and not f.mismatches)

    @property
    def covers(self) -> bool:
        return (self.program and self.program_chars > 0) or self.positive_cited > 0


@dataclass
class PageAudit:
    path: Path
    empty: bool
    model_chars: int
    sections: list[PageSection]
    links_to_superseded: list[str] = field(default_factory=list)


def _is_table_rule(line: str) -> bool:
    return bool(re.fullmatch(r"\|?[\s:\-|]+\|?", line.strip())) and "-" in line


def audit_page(path: Path, src: SourceIndex, superseded: set[str] | None = None) -> PageAudit:
    raw = path.read_text(encoding="utf-8", errors="replace")
    body = raw.split("\n---\n", 1)[-1] if raw.startswith("---") else raw
    if not body.strip():
        return PageAudit(path, True, 0, [])
    blocks: list[tuple[str, int]] = []

    def keep_block(match: re.Match[str]) -> str:
        inner = match.group(0)
        heading = next((l[3:].strip() for l in inner.splitlines() if l.startswith("## ")), "")
        content = "\n".join(l for l in inner.splitlines() if l.strip() and not l.startswith(("<!--", "## ")))
        blocks.append((heading, len(content)))
        return f"\n## {heading}\n\x00PROGRAM{len(blocks) - 1}\x00\n" if heading else "\n"

    body = PROGRAM_BLOCK_RE.sub(keep_block, body)
    sections: list[PageSection] = []
    current: PageSection | None = None
    model_chars = 0
    lines = body.splitlines()
    superseded = superseded or set()
    bad_links: list[str] = []
    for idx, line in enumerate(lines):
        if line.startswith("## "):
            current = PageSection(line[3:].strip())
            current.navigation = "原件地图" in current.h2
            sections.append(current)
            continue
        marker = re.fullmatch(r"\x00PROGRAM(\d+)\x00", line.strip())
        if marker and current is not None:
            current.program = True
            current.program_chars += blocks[int(marker.group(1))][1]
            continue
        for m in LINK_RE.finditer(line):
            doc = src.resolve(m.group(1)) if m.group(1) else None
            if doc and doc in superseded:
                bad_links.append(m.group(1))
        stripped = line.strip()
        if (current is None or current.navigation or current.h2 in UNCHECKED_H2 or not stripped
                or stripped.startswith(("#", ">", "![[", "<!--")) or _is_table_rule(stripped)):
            continue
        if stripped.startswith("|") and idx + 1 < len(lines) and _is_table_rule(lines[idx + 1]):
            continue  # Table header row.
        plain = strip_links(stripped)
        visible = re.sub(r"[\s|*_`\-：:。.，,（）()]+", "", plain)
        if len(visible) < 6:
            continue
        model_chars += len(visible)
        # A bare "见原文" pointer is navigation, not a written fact.
        links = [(m.group(1), m.group(2)) for m in LINK_RE.finditer(stripped)
                 if not m.group(0).startswith("!") and m.group(1) and "见原文" not in (m.group(3) or "")]
        texts: list[str] = []
        eids: list[str] = []
        for target, anchor in links:
            text, ids = src.cited_text(target, anchor)
            if text is not None:
                texts.append(text)
                eids.extend(ids)
        cited = bool(texts)
        mismatches: list[str] = []
        if cited:
            haystack = _norm("\n".join(texts))
            check = ID_RE.sub(" ", plain)
            tokens = {t for t in kb_index.extract_models(check) if t.casefold() not in src.client_terms}
            tokens |= {n for n in NUMBER_RE.findall(check) if len(re.sub(r"\D", "", n)) >= 2}
            for token in sorted(tokens):
                if _norm(token) not in haystack:
                    mismatches.append(token)
        current.facts.append(FactLine(plain, cited, is_negative(plain), mismatches, eids))
    return PageAudit(path, False, model_chars, sections, sorted(set(bad_links)))


def audit_vault(vault: Path, superseded: set[str] | None = None) -> list[PageAudit]:
    src = SourceIndex(vault)
    root = vault / CUSTOMER_DIR
    return [audit_page(p, src, superseded) for p in sorted(root.rglob("*.md"))] if root.is_dir() else []
