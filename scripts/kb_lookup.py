#!/usr/bin/env python3
"""What a writing skill calls to take material from the knowledge base. Read-only.

catalog  the writing catalog: every knowledge page with its aliases and its ## / ### sections
         and their sizes. The writer reads it once and picks the sections an article needs.
pack     the picked sections as one material pack, slimmed on the way out (links, source lists
         and picture embeds removed, long tables folded), in four zones: the client's own facts,
         public industry knowledge, the "需核实" items of the pages used, and the gaps. Gaps are
         sorted into client-only (ask the client, never research) and public (may be researched),
         and the source layer is searched for them as a last resort.

Pages are read straight from the Markdown in the vault: no index, no lock, many writers at once.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from kb_common import is_light_mode, parse_frontmatter, vault_lock, write_json, write_text
from kb_evidence import (BLOCKED_STATUSES, expand_guards, guard_token, row_matches, qualifiers,
                         condition_text, load_client_corrections, load_writing_guards)
from kb_evidence import evidence_to_fact_record, parse_questions, retrieve_for_questions
from kb_index import aliases_of, search, tokens
from sections import keyword_pattern, load_dictionary


CUSTOMER = Path("03_正式知识/10_客户知识")
EXTERNAL = Path("03_正式知识/20_外部公共知识")
CATALOG = Path("01_工作台/写作目录.md")
STATE = Path("05_数据与审核/70_构建状态")
TASK_LEDGER = Path("04_文章任务/00_文章台账.md")
RULES = Path(__file__).resolve().parents[1] / "assets" / "research-rules.json"
BRIEF_STEM = "公司-速查卡"
CHECK_HEADING = "需核实"
SELF_CENSOR_RE = re.compile(
    r"(?:不推断|避免推断|禁止推断|不假设|不讨论|不展开|保留未知)[^，。；;\n]{0,16}(?:原理|结构|机理|接口|选型|工艺|类型)|"
    r"(?:do not|don't|avoid)\s+(?:infer|assume|discuss)\s+[^.,;\n]{0,30}(?:principle|mechanism|structure|type|interface)",
    re.IGNORECASE,
)
SKIP = {
    "来源", "另见",
    "各大类具体单品原件地图（点击直达具体产品页）",
    "二、各大类具体单品原件地图（点击直达具体产品页）",
    "各大类具体单品原件地图",
    "二、各大类具体单品原件地图",
    "其他模块原件地图（按模块列出文件与主要小节）",
    "其他模块原件地图",
}
TABLE_ROWS = 25
WARN_CHARS = 15000
# With --budget, tables longer than this fold too.
BUDGET_ROWS = 20
FALLBACK_HITS = 3
MARKER = "<!-- compile-enterprise-knowledge -->"
CONFIRMED_OUTLINE = {"已确认", "locked", "confirmed"}
ITEM_CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2,}(?:-[A-Z]{1,4})?-?[0-9][A-Z0-9-]{0,18}(?![A-Za-z0-9])")


def item_codes(text: str) -> set[str]:
    return {m.group(0).upper() for m in ITEM_CODE_RE.finditer(text)}


def filter_page_checks(page: Page, picked_on_page: list[Section], all_picked_codes: set[str], lines: list[str]) -> list[str]:
    """On a multi-section page where only some sections were picked, drop 需核实 lines
    that exclusively name item/model codes belonging to unpicked sections of that page."""
    picked_ids = {id(s) for s in picked_on_page}
    unpicked = [s for s in page.sections if s.h2 != CHECK_HEADING and s.text and id(s) not in picked_ids]
    if not unpicked:
        return lines
    unpicked_codes: set[str] = set()
    for s in unpicked:
        unpicked_codes |= item_codes(f"{s.name}\n{s.text}")
    exclusive_unpicked = unpicked_codes - all_picked_codes
    if not exclusive_unpicked:
        return lines
    exclusive_picked = all_picked_codes - unpicked_codes
    kept = []
    for line in lines:
        codes = item_codes(line)
        if (codes & exclusive_unpicked) and not (codes & exclusive_picked):
            continue
        kept.append(line)
    return kept


@dataclass(eq=False)
class Section:
    page: "Page"
    h2: str
    h3: str | None
    text: str

    @property
    def name(self) -> str:
        return f"{self.h2} > {self.h3}" if self.h3 else self.h2


@dataclass(eq=False)
class Page:
    path: Path
    stem: str
    title: str
    layer: str
    aliases: list[str]
    fields: dict[str, str]
    sections: list[Section] = field(default_factory=list)


def squeeze(text: str) -> str:
    return re.sub(r"[\s_\-·]+", "", text).casefold()


def load_rules(vault: Path | None = None) -> dict[str, Any]:
    rules = json.loads(RULES.read_text(encoding="utf-8"))
    config_path = vault / STATE / "kb-config.json" if vault else None
    if config_path and config_path.is_file():
        config = json.loads(config_path.read_text(encoding="utf-8"))
        rules.update((config.get("research") or {}) if isinstance(config.get("research"), dict) else {})
        rules["_deny"] = list(config.get("deny_terms") or [])
        rules["_own"] = list(config.get("own_terms") or [])
        rules["_own_domains"] = list(config.get("own_domains") or [])
    own_terms = [str(t) for t in (load_dictionary(vault).get("client_terms") or []) if str(t).strip()]
    if own_terms:
        rules["client_terms"] = list(dict.fromkeys([*rules.get("client_terms", []), *own_terms]))
    return rules


def parse_page(path: Path, layer: str) -> Page | None:
    text = path.read_text(encoding="utf-8")
    fields = parse_frontmatter(text)
    if fields.get("status") == "已失效" or fields.get("source_refresh_required", "").casefold() == "true":
        return None
    body = text.split("\n---\n", 1)[-1] if text.startswith("---\n") else text
    title = next((m.group(1).strip() for m in re.finditer(r"(?m)^# (.+)$", body)), fields.get("title") or path.stem)
    page = Page(path, path.stem, title, layer, aliases_of(fields), fields)
    h2, h3, lines = None, None, []

    def flush() -> None:
        if h2 and h2 not in SKIP and "原件地图" not in h2:
            content = "\n".join(lines).strip()
            if content or h3 is None:
                page.sections.append(Section(page, h2, h3, content))

    for line in body.splitlines():
        if line.startswith("## "):
            flush()
            h2, h3, lines = line[3:].strip(), None, []
        elif line.startswith("### ") and h2:
            flush()
            h3, lines = line[4:].strip(), []
        elif not line.startswith("# "):
            lines.append(line)
    flush()
    return page


def load_pages(vault: Path) -> list[Page]:
    pages = []
    for root, layer in ((CUSTOMER, "客户知识"), (EXTERNAL, "外部公共知识")):
        for path in sorted((vault / root).rglob("*.md")) if (vault / root).is_dir() else []:
            page = parse_page(path, layer)
            if page:
                pages.append(page)
    return pages


LINK = re.compile(r"!?\[\[([^\]]+?)\]\]")


def slim(text: str, with_sources: bool, full_tables: bool, where: str, notes: dict[str, str],
         rows: int = TABLE_ROWS, refetch_counter: list[int] | None = None) -> str:
    """The text a writer needs: no picture embeds, no link syntax, the notice line gone, long tables folded."""
    def link(match: re.Match[str]) -> str:
        if match.group(0).startswith("!"):
            return ""
        parts = re.split(r"\\?\|", match.group(1), maxsplit=1)
        target = parts[0].strip()
        label = parts[1].strip() if len(parts) > 1 else Path(target.split("#", 1)[0]).name
        source = Path(target.split("#", 1)[0]).name + ("#" + target.split("#", 1)[1] if "#" in target else "")
        numbered = re.fullmatch(r"(见原文)?〔(\d+)〕", label)
        if numbered:
            if numbered.group(1):
                return f"（见原文：{source}）"
            if with_sources:
                notes[numbered.group(2)] = source
                return f"〔{numbered.group(2)}〕"
            return ""
        if label.startswith("见原文"):
            return f"（见原文：{source}）"
        return label

    lines = []
    for line in text.splitlines():
        if line.startswith("> 整理页：") or line.startswith("> 外部公共知识："):
            continue
        lines.append(LINK.sub(link, line).rstrip())
    out = drop_empty_columns("\n".join(lines))
    if not full_tables:
        out = fold_tables(out, where, rows, refetch_counter)
    out = re.sub(r"表格出处：\s*$", "", out, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def drop_empty_columns(text: str) -> str:
    """A 出处 column is empty once its links are gone; it only costs tokens."""
    def cells(line: str) -> list[str]:
        return [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]

    out, run = [], []
    for line in [*text.splitlines(), ""]:
        if line.lstrip().startswith("|"):
            run.append(line)
            continue
        if len(run) >= 2:
            rows = [cells(r) for r in run]
            width = len(rows[0])
            empty = [i for i in range(width) if rows[0][i] in {"出处", "来源"}
                     and all(i >= len(r) or not r[i] or re.fullmatch(r":?-{3,}:?", r[i]) for r in rows[1:])]
            if empty:
                run = ["| " + " | ".join(c for i, c in enumerate(r) if i not in empty) + " |" for r in rows]
        out.extend(run)
        run = []
        out.append(line)
    return "\n".join(out[:-1])


def refetch_slot(counter: list[int] | None) -> tuple[str, str]:
    """Return a unique letters-only --id-prefix and output filename per folded table in the same pack."""
    if counter is None:
        return "R", "资料包-补读.md"
    counter[0] += 1
    idx = counter[0]
    if idx == 1:
        return "R", "资料包-补读.md"
    # Letters-only prefix so citation regex [A-Za-z]+\d+ matches cleanly: RB, RC, ... RZ, RAA, ...
    n = idx - 1
    letters = []
    while n > 0:
        n, rem = divmod(n, 26)
        letters.append(chr(ord("A") + rem))
    return "R" + "".join(reversed(letters)), f"资料包-补读-{idx}.md"


def refetch(where: str, counter: list[int] | None = None) -> str:
    """The command that brings one folded table back whole, ready to copy."""
    prefix, filename = refetch_slot(counter)
    return (f"要写表里的具体数值时，先补读整张表：`kb_lookup.py pack --vault <知识库> --sections \"{where}\" --full-tables "
            f"--no-brief --id-prefix {prefix} --output <本篇工作目录>/{filename}`，只写表里有的数")


def fold_tables(text: str, where: str, limit: int = TABLE_ROWS, counter: list[int] | None = None) -> str:
    def html(match: re.Match[str]) -> str:
        rows = re.findall(r"(?is)<tr\b.*?</tr>", match.group(0))
        if len(rows) - 1 <= limit:
            return match.group(0)
        head = [re.sub(r"(?s)<[^>]+>", "", c).strip() for c in re.findall(r"(?is)<t[hd]\b[^>]*>(.*?)</t[hd]>", rows[0])]
        return f"（表格共 {len(rows) - 1} 行，已折叠；列：{' / '.join(h for h in head if h)[:200]}。{refetch(where, counter)}）"

    text = re.sub(r"(?is)<table\b.*?</table>", html, text)
    out, run = [], []
    for line in [*text.splitlines(), ""]:
        if line.lstrip().startswith("|"):
            run.append(line)
            continue
        if len(run) - 2 > limit:
            out.extend([run[0], run[1], f"（表格共 {len(run) - 2} 行，已折叠，这里只列表头。{refetch(where, counter)}）"])
        else:
            out.extend(run)
        run = []
        out.append(line)
    return "\n".join(out[:-1])


def catalog(vault: Path) -> str:
    pages = load_pages(vault)
    lines = ["# 写作目录", "", MARKER,
             "> **写作 Agent 先看这里**：完整规则在 compile-enterprise-knowledge 的 `references/writer-guide.md`，写之前读一遍。要点：",
             "> 1. 先按读者需要独立定大纲（不看知识库），落盘到 `04_文章任务/10_写作记录/<task_key>/大纲.md` 并标 `outline_status: 已确认`。",
             "> 2. 再给 `大纲.md` 填取料方式：**正式页仅保留核心骨架与参数表，必须填写 `## 知识检索问题`**（按 `### Q1` + `问题 / 对象 / 需要 / 必须区分` 模板，中英文双语核心词；程序会检索正式页、客户确认和 `02_源资料` 净化原文，写作以这里检出的事实为主）；同时在 `## 资料对应` 写下面目录里的 `页名#小板块`（或 `页名#小板块 > 子节`）挂上参数表或外部公共知识。没有的填 `## 缺口`。**禁止只填 `## 资料对应` 跳过 `## 知识检索问题`**，也不要自己翻 `02_源资料`。",
             "> 3. 运行 `kb_lookup.py pack --task \"<大纲.md 路径>\"` 在同目录生成带 `[K#]` 编号的 `资料包.md` 和 `资料包.json`（也可直传 `--vault` + `--sections`）。",
             "> 4. 客户专属事实可以代表公司写；外部公共知识只作背景和论据；口径避坑里的说法不要写成确定的事实；资料包里没有的公司事实不要编。",
             "> 5. 写完在同目录交极简 `引用表.md`，运行 `check_article.py --article <终稿> --pack <资料包> --citations <引用表> --vault <知识库>` 生成 `引用追溯.md` 并按提示改。",
             "> 除 `04_文章任务/10_写作记录/<task_key>/` 和 `research.py` 外，知识库只读。括号里是大约字数。", ""]
    sizes = {id(s): len(slim(s.text, False, False, "", {})) for p in pages for s in p.sections}
    for layer in ("客户知识", "外部公共知识"):
        mine = [p for p in pages if p.layer == layer]
        lines.extend([f"## {layer}", ""])
        if not mine:
            lines.extend(["- （暂无）", ""])
            continue
        for page in mine:
            size = sum(sizes[id(s)] for s in page.sections)
            extra = []
            if page.aliases:
                extra.append("别名：" + "、".join(page.aliases))
            if page.fields.get("status") and page.fields["status"] != "有效":
                extra.append(f"状态：{page.fields['status']}")
            lines.append(f"### {page.stem}（{page.title}；约 {size} 字{'；' + '；'.join(extra) if extra else ''}）")
            tree: dict[str, list[Section]] = {}
            for section in page.sections:
                tree.setdefault(section.h2, []).append(section)
            for h2, parts in tree.items():
                total = sum(sizes[id(s)] for s in parts)
                children = [f"{s.h3}（{sizes[id(s)]}）" for s in parts if s.h3]
                lines.append(f"- {h2}（{total}）" + (f"：{'、'.join(children)}" if children else ""))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_catalog(vault: Path) -> Path | None:
    """01_工作台/写作目录.md, refreshed by publish and by research; a page a person wrote there is left alone."""
    target = vault / CATALOG
    if target.is_file() and MARKER not in target.read_text(encoding="utf-8"):
        return None
    write_text(target, catalog(vault))
    return target


def find_page(pages: list[Page], name: str) -> Page | None:
    key = squeeze(name)
    for page in pages:
        if key in {squeeze(page.stem), squeeze(page.title), *(squeeze(a) for a in page.aliases)}:
            return page
    matches = [p for p in pages if key and (key in squeeze(p.stem) or key in squeeze(p.title))]
    return matches[0] if len(matches) == 1 else None


def pick(pages: list[Page], spec: str) -> tuple[list[Section], str | None]:
    """"页名", "页名#小板块" or "页名#小板块 > 子节" -> sections, or an error message."""
    name, _, part = spec.partition("#")
    page = find_page(pages, name.strip())
    if not page:
        return [], f"找不到页面：{name.strip()}"
    content = [s for s in page.sections if s.h2 != CHECK_HEADING]
    if not part.strip():
        return content, None
    wanted = [squeeze(p) for p in re.split(r"\s*[>/／]\s*", part.strip()) if p.strip()]
    if len(wanted) == 1:
        found = [s for s in content if squeeze(s.h2) == wanted[0] or (s.h3 and squeeze(s.h3) == wanted[0])]
        # A ## heading brings its ### children along.
        if any(squeeze(s.h2) == wanted[0] for s in found):
            found = [s for s in content if squeeze(s.h2) == wanted[0]]
    else:
        found = [s for s in content if squeeze(s.h2) == wanted[0] and s.h3 and squeeze(s.h3) == wanted[1]]
    return (found, None) if found else ([], f"{page.stem} 里没有小板块：{part.strip()}")


def score(section: Section, query: set[str]) -> float:
    if not query:
        return 0.0
    head = set(tokens(" ".join([section.page.title, *section.page.aliases, section.h2, section.h3 or ""])).split())
    body = set(tokens(section.text).split())
    hits = sum(1.0 if q in head else 0.7 for q in query if q in head or q in body)
    return hits / len(query)


def classify(gap: str, rules: dict[str, Any]) -> str:
    pattern = keyword_pattern(rules.get("client_terms", []))
    padded = f" {gap.casefold()} "
    return "客户专属" if pattern and pattern.search(padded) else "公共知识"


def line_sources(raw: str) -> list[str]:
    """Source file#section references extracted from Obsidian links on one raw line."""
    found = []
    for match in LINK.finditer(raw):
        if match.group(0).startswith("!"):
            continue
        target = re.split(r"\\?\|", match.group(1), maxsplit=1)[0].strip()
        src = Path(target.split("#", 1)[0]).name + ("#" + target.split("#", 1)[1] if "#" in target else "")
        if src and src not in found:
            found.append(src)
    return found


def line_source_targets(raw: str) -> list[str]:
    """Full Obsidian link targets (preserving folder path and #section/^anchor) on one raw line."""
    found = []
    for match in LINK.finditer(raw):
        if match.group(0).startswith("!"):
            continue
        target = re.split(r"\\?\|", match.group(1), maxsplit=1)[0].strip()
        if target and target not in found:
            found.append(target)
    return found


def source_map(raw_text: str) -> tuple[dict[str, list[str]], list[str], dict[str, list[str]], list[str]]:
    """Map stripped line text -> its source refs & full wikilink targets, plus section fallbacks."""
    by_line: dict[str, list[str]] = {}
    targets_by_line: dict[str, list[str]] = {}
    all_sources: list[str] = []
    all_targets: list[str] = []
    pending_table_rows: list[str] = []
    for raw in raw_text.splitlines():
        srcs = line_sources(raw)
        tgts = line_source_targets(raw)
        for s in srcs:
            if s not in all_sources:
                all_sources.append(s)
        for t in tgts:
            if t not in all_targets:
                all_targets.append(t)
        stripped = LINK.sub("", raw).strip()
        if raw.lstrip().startswith("|"):
            key = squeeze(stripped)
            if key:
                by_line[key] = srcs
                targets_by_line[key] = tgts
                if not srcs:
                    pending_table_rows.append(key)
        elif raw.strip().startswith("表格出处：") and srcs and pending_table_rows:
            for key in pending_table_rows:
                by_line[key] = list(srcs)
                targets_by_line[key] = list(tgts)
            pending_table_rows = []
        else:
            pending_table_rows = []
            key = squeeze(stripped)
            if key and srcs:
                by_line[key] = srcs
                targets_by_line[key] = tgts
    return by_line, all_sources, targets_by_line, all_targets


def number_block(raw_text: str, slimmed: str, layer: str, page: str, section: str,
                 counter: list[int], prefix: str, facts: list[dict[str, Any]],
                 outline: str = "") -> str:
    """Prefix each fact bullet, paragraph, or table row with [K1], [K2]… and record it for 资料包.json."""
    by_line, fallback, targets_by_line, target_fallback = source_map(raw_text)

    def next_id() -> str:
        counter[0] += 1
        return f"{prefix}{counter[0]}"

    def lookup_src(line: str) -> list[str]:
        return by_line.get(squeeze(line)) or fallback[:3]

    def lookup_links(line: str) -> list[str]:
        return targets_by_line.get(squeeze(line)) or target_fallback[:3]

    def prev_nonempty(idx: int) -> str:
        j = idx - 1
        while j >= 0 and not lines[j].strip():
            j -= 1
        return lines[j].strip() if j >= 0 else ""

    def next_nonempty(idx: int) -> str:
        j = idx
        while j < len(lines) and not lines[j].strip():
            j += 1
        return lines[j].strip() if j < len(lines) else ""

    out: list[str] = []
    lines = slimmed.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            out.append(line)
            i += 1
            continue
        # Markdown table block
        if line.lstrip().startswith("|"):
            prev_line = prev_nonempty(i)
            run = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                run.append(lines[i])
                i += 1
            next_line = next_nonempty(i)
            table_risky = ("⚠" in prev_line or "需核实" in prev_line or next_line == "⚠")
            if len(run) >= 3 and re.match(r"^\s*\|?\s*:?-{3,}", run[1]):
                out.append("| 编号 " + run[0].lstrip())
                out.append("| --- " + run[1].lstrip())
                for row in run[2:]:
                    if row.strip().startswith("（表格共"):
                        out.append(row)
                        continue
                    fid = next_id()
                    out.append(f"| [{fid}] " + row.lstrip())
                    facts.append({"id": fid, "text": row.strip(), "layer": layer, "page": page, "section": section,
                                  "sources": lookup_src(row), "source_links": lookup_links(row),
                                  "risky": (table_risky or "⚠" in row or "需核实" in row),
                                  "outline": outline})
            else:
                out.extend(run)
            continue
        # HTML table block
        if stripped.lower().startswith("<table"):
            prev_line = prev_nonempty(i)
            html_lines = [line]
            i += 1
            while i < len(lines) and "</table>" not in html_lines[-1].lower():
                html_lines.append(lines[i])
                i += 1
            next_line = next_nonempty(i)
            table_risky = ("⚠" in prev_line or "需核实" in prev_line or next_line == "⚠")
            block = "\n".join(html_lines)
            fid = next_id()
            out.append(f"[{fid}]")
            out.append(block)
            facts.append({"id": fid, "text": re.sub(r"(?s)<[^>]+>", " ", block).strip(), "layer": layer, "page": page,
                          "section": section, "sources": fallback[:3], "source_links": target_fallback[:3],
                          "risky": (table_risky or "⚠" in block or "需核实" in block),
                          "outline": outline})
            continue
        # Notices / headings / quotes are not numbered as facts
        if stripped.startswith(("#", ">", "（表格共", "（为了控制")):
            out.append(line)
            i += 1
            continue
        fid = next_id()
        bullet = re.match(r"^(\s*(?:[-*+]|\d+\.)\s+)(.*)$", line)
        if bullet:
            out.append(f"{bullet.group(1)}[{fid}] {bullet.group(2)}")
            body_text = bullet.group(2).strip()
        else:
            out.append(f"[{fid}] {line}")
            body_text = stripped
        facts.append({"id": fid, "text": body_text, "layer": layer, "page": page, "section": section,
                      "sources": lookup_src(body_text), "source_links": lookup_links(body_text),
                      "risky": ("⚠" in body_text or "需核实" in body_text),
                      "outline": outline})
        i += 1
    return "\n".join(out)


def parse_task(path: Path) -> dict[str, Any]:
    """Read an outline task file (大纲.md): frontmatter, outline headings, 资料对应, and 缺口."""
    text = path.read_text(encoding="utf-8")
    fields = parse_frontmatter(text)
    body = text.split("\n---\n", 1)[-1] if text.startswith("---\n") else text
    buckets: dict[str, list[str]] = {}
    current = ""
    for line in body.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            buckets.setdefault(current, [])
        elif current:
            buckets[current].append(line)
    outline = [re.sub(r"^\s*[-*+]\s+", "", line).strip()
               for line in buckets.get("大纲", []) if re.match(r"^\s*[-*+]\s+", line)]
    mapping: list[tuple[str, list[str]]] = []
    for raw in buckets.get("资料对应", []):
        line = raw.strip()
        if not line or line.startswith("<!--"):
            continue
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) >= 2 and cells[0] not in {"大纲节", "大纲", "章节"} and not set(cells[0]) <= set("-: "):
                specs = split_list([cells[1]])
                if specs:
                    mapping.append((cells[0], specs))
            continue
        item = re.sub(r"^\s*[-*+]\s+", "", line).strip()
        if not item:
            continue
        parts = re.split(r"\s*(?:->|→|=>)\s*", item, maxsplit=1)
        if len(parts) == 2:
            heading, right = parts[0].strip(), parts[1].strip()
        elif "：" in item and "#" in item.split("：", 1)[1]:
            heading, right = (p.strip() for p in item.split("：", 1))
        elif ": " in item and "#" in item.split(": ", 1)[1]:
            heading, right = (p.strip() for p in item.split(": ", 1))
        else:
            heading, right = "", item
        specs = split_list([right])
        if specs:
            mapping.append((heading, specs))
    gaps = [re.sub(r"^\s*[-*+]\s+", "", line).strip()
            for line in buckets.get("缺口", [])
            if line.strip() and not line.strip().startswith(("<!--", "|"))]
    questions = parse_questions(buckets.get("知识检索问题", []))
    return {"fields": fields, "outline": outline, "mapping": mapping, "gaps": [g for g in gaps if g], "questions": questions}


def resolve_vault(vault_arg: str | None, task_path: Path | None, fields: dict[str, str]) -> Path:
    if vault_arg:
        return Path(vault_arg).resolve()
    if fields.get("vault"):
        return Path(fields["vault"]).resolve()
    if task_path:
        for parent in task_path.resolve().parents:
            if (parent / "01_工作台").is_dir():
                return parent
    raise SystemExit("请传 --vault，或在 大纲.md 的 vault 字段里写明知识库路径。")


def update_article_ledger(vault: Path, task_key: str, title: str, writing_skill: str, status: str,
                          coverage: str = "-", task_path: Path | None = None) -> Path | None:
    """Upsert one row in 04_文章任务/00_文章台账.md under the vault lock; never fails a read-only lookup."""
    if not task_key or not (vault / "01_工作台").is_dir():
        return None
    if not vault_lock(vault, "article-ledger"):
        return None
    ledger = vault / TASK_LEDGER
    rows: dict[str, list[str]] = {}
    order: list[str] = []
    if ledger.is_file():
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("|"):
                cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
                if len(cells) >= 7 and cells[0] != "任务编号" and not set(cells[0]) <= set("-: "):
                    rows[cells[0]] = cells[:7]
                    if cells[0] not in order:
                        order.append(cells[0])
    rel = ""
    if task_path:
        try:
            rel = task_path.resolve().relative_to(vault.resolve()).as_posix().removesuffix(".md")
        except ValueError:
            rel = str(task_path)
    link = f"[[{rel}\\|大纲]]" if rel and not Path(rel).is_absolute() else (rel or "-")
    existing = rows.get(task_key)
    when = existing[1] if existing else date.today().isoformat()
    safe = lambda s: str(s or "-").replace("|", "｜").replace("\n", " ").strip() or "-"
    rows[task_key] = [
        safe(task_key), when, safe(title or (existing[2] if existing else "-")),
        safe(writing_skill or (existing[3] if existing else "-")),
        safe(status),
        safe(coverage if coverage != "-" else (existing[5] if existing else "-")),
        link if task_path else (existing[6] if existing else "-"),
    ]
    if task_key not in order:
        order.append(task_key)
    lines = ["# 文章写作台账", "", MARKER, "",
             "| 任务编号 | 日期 | 标题 | 写作 Skill | 状态 | 引用覆盖率 | 记录目录 |",
             "| --- | --- | --- | --- | --- | --- | --- |",
             *("| " + " | ".join(rows[k]) + " |" for k in order), ""]
    write_text(ledger, "\n".join(lines))
    return ledger


ARCHIVE_STATUSES = ("已撤回", "已作废", "已替代", "无效")


def archive_article(vault: Path, task_key: str, status: str = "已撤回", reason: str = "") -> dict[str, Any]:
    """Move a withdrawn/invalid/superseded article task folder into 04_文章任务/90_归档/ and update 00_文章台账.md."""
    vault = vault.resolve()
    task_key = task_key.strip()
    if not task_key:
        raise ValueError("task_key 不能为空")
    norm_status = (status or "已撤回").strip()
    if not any(norm_status.startswith(prefix) for prefix in ARCHIVE_STATUSES):
        norm_status = f"已撤回：{norm_status}"
    if reason and reason.strip():
        r = reason.strip()
        if r not in norm_status:
            norm_status = f"{norm_status}：{r}"
    active_dir = vault / "04_文章任务/10_写作记录" / task_key
    archive_root = vault / "04_文章任务/90_归档"
    archive_dir = archive_root / task_key
    moved = False
    if active_dir.is_dir():
        archive_root.mkdir(parents=True, exist_ok=True)
        if archive_dir.exists():
            raise FileExistsError(f"归档目录已存在，请先人工核对：{archive_dir}")
        shutil.move(str(active_dir), str(archive_dir))
        moved = True
    target_dir = archive_dir if archive_dir.is_dir() else (active_dir if active_dir.is_dir() else archive_dir)
    if reason and reason.strip() and target_dir.is_dir():
        note_path = target_dir / "撤回说明.md"
        if not note_path.is_file():
            write_text(note_path, f"# 归档与状态变更说明\n\n- 任务编号：`{task_key}`\n- 日期：{date.today().isoformat()}\n- 状态：{norm_status}\n")
    outline_path = target_dir / "大纲.md"
    ledger = update_article_ledger(
        vault, task_key, "", "", norm_status,
        task_path=outline_path if outline_path.is_file() else (target_dir if target_dir.is_dir() else None),
    )
    return {
        "task_key": task_key,
        "status": norm_status,
        "moved": moved,
        "archive_dir": str(archive_dir),
        "ledger": str(ledger) if ledger else "",
    }


GUARDS = Path("05_数据与审核/70_构建状态/writing-guards.json")


def apply_guards(vault: Path, pages: list[Page]) -> list[dict[str, Any]]:
    """Values the client has not confirmed come out of the citable text, whole tables included.

    The cell is found by its row key and value; where it cannot be found, the whole section
    gets a warning instead. Each guard also goes into the page's 需核实, so 口径避坑 lists it."""
    path = vault / GUARDS
    guards = json.loads(path.read_text(encoding="utf-8")).get("guards", []) if path.is_file() else []
    applied = []
    for guard in expand_guards(guards):
        page = find_page(pages, guard.get("page", ""))
        if not page:
            continue
        value = str(guard.get("value", ""))
        token = guard_token(value)
        mark = f"[待客户核实，不可引用：{guard['id']}]"
        wanted = squeeze(guard.get("section", ""))
        targets = [s for s in page.sections if s.h2 != CHECK_HEADING
                   and (not wanted or squeeze(s.name).startswith(wanted) or squeeze(s.h2) == wanted)]
        hit = False
        row_key = squeeze(guard.get("row", ""))
        for section in targets:
            if "<tr" in section.text.lower():
                def mask_tr(match: re.Match[str]) -> str:
                    nonlocal hit
                    tr_html = match.group(0)
                    if not token.search(tr_html) or (row_key and not row_matches(guard["row"], tr_html)):
                        return tr_html
                    def mask_cell_text(cell: re.Match[str]) -> str:
                        nonlocal hit
                        inner = cell.group(1)
                        if token.search(inner):
                            hit = True
                            return ">" + token.sub(mark, inner) + "<"
                        return cell.group(0)
                    return re.sub(r">([^<]+)<", mask_cell_text, tr_html)
                section.text = re.sub(r"(?is)<tr\b[^>]*>.*?</tr>", mask_tr, section.text)
            lines = section.text.splitlines()
            for i, line in enumerate(lines):
                if "<" in line and ">" in line:
                    continue
                if token.search(line) and (not row_key or row_matches(guard["row"], line)):
                    lines[i] = token.sub(mark, line)
                    hit = True
            section.text = "\n".join(lines)
        if not hit:
            for section in targets:
                section.text = (f"> ⚠ 本节有待客户核实的数值 {value}（{guard.get('row', '')} {guard.get('column', '')}），"
                                f"不可引用：{guard['id']}\n\n" + section.text)
        cell = " ".join(x for x in (guard.get("row"), guard.get("column")) if x)
        warning = f"- ⚠ {guard.get('section', '')}{(' ' + cell) if cell else ''} 原印 {value}，待客户核实（{guard['id']}）：{guard.get('question', '')}"
        check = next((s for s in page.sections if s.h2 == CHECK_HEADING), None)
        if check:
            check.text = (check.text + "\n" + warning).strip()
        else:
            page.sections.append(Section(page, CHECK_HEADING, None, warning))
        applied.append({**guard, "page": page.stem, "located": hit})
    return applied


def pack(vault: Path, specs: list[str], gaps: list[str], query: str | None, with_sources: bool, full_tables: bool,
         brief: bool = True, budget: int | None = None, task_groups: list[tuple[str, list[str]]] | None = None,
         id_prefix: str = "K", questions: list[dict[str, Any]] | None = None,
         source_evidence: bool | None = None,
         selections: dict[str, dict[str, Any]] | None = None,
         constraints: str = "") -> dict[str, Any]:
    pages = load_pages(vault)
    disputed = apply_guards(vault, pages)
    active_guards = list(expand_guards(load_writing_guards(vault)))
    client_rules = load_client_corrections(vault)
    rules = load_rules(vault)
    config_path = vault / STATE / "kb-config.json"
    vcfg = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    use_source_evidence = True if source_evidence is None else bool(source_evidence)
    chosen: list[Section] = []
    problems: list[str] = []
    grouped: list[tuple[str, list[Section]]] = []
    evidence_bundle: dict[str, Any] | None = None
    if use_source_evidence and questions:
        evidence_bundle = retrieve_for_questions(vault, questions, selections=selections)
        if evidence_bundle.get("status") != "ok":
            problems.append(f"源资料索引不可用（{evidence_bundle.get('reason', '')}），已回退到旧页/小节路径；请先运行 kb_index.py build")
            evidence_bundle = None
    if task_groups:
        for heading, group_specs in task_groups:
            group_sections: list[Section] = []
            for spec in group_specs:
                found, problem = pick(pages, spec)
                if problem:
                    problems.append(problem)
                for s in found:
                    if s not in group_sections:
                        group_sections.append(s)
                    if s not in chosen:
                        chosen.append(s)
            if group_sections:
                grouped.append((heading or "未命名章节", group_sections))
    for spec in specs:
        found, problem = pick(pages, spec)
        if problem:
            problems.append(problem)
        chosen.extend(s for s in found if s not in chosen)
    if query:
        wanted = set(tokens(query).split())
        ranked = sorted((s for p in pages for s in p.sections if s.h2 != CHECK_HEADING and s.text),
                        key=lambda s: score(s, wanted), reverse=True)
        chosen.extend(s for s in ranked[:8] if score(s, wanted) >= 0.2 and s not in chosen)
    gap_rows = []
    reused_sections: list[Section] = []
    for gap in gaps:
        wanted = set(tokens(gap).split())
        external = sorted((s for p in pages if p.layer == "外部公共知识" for s in p.sections if s.h2 != CHECK_HEADING and s.text),
                          key=lambda s: score(s, wanted), reverse=True)
        reuse = [s for s in external[:2] if score(s, wanted) >= 0.35]
        for s in reuse:
            if s not in chosen:
                chosen.append(s)
            if s not in reused_sections:
                reused_sections.append(s)
        kind = classify(gap, rules)
        hits = []
        if not reuse and (vault / "02_源资料/knowledge-index.sqlite").is_file():
            # Material waiting for the client's answer is not used before the answer comes.
            hits = [h for h in search(vault, gap, FALLBACK_HITS * 3, None, None, ["原文"])
                    if h["status"] not in BLOCKED_STATUSES and not any(
                        row_matches(g.get("row", ""), str(h)) and guard_token(g["value"]).search(str(h))
                        for g in active_guards)][:FALLBACK_HITS]
        gap_rows.append({"gap": gap, "kind": kind, "reused": [f"{s.page.stem}#{s.name}" for s in reuse], "source_hits": hits})
    used_pages = list(dict.fromkeys(s.page for s in chosen))
    brief_page = next((p for p in pages if p.stem == BRIEF_STEM), None)

    def render(rows: int, with_hits: bool) -> tuple[str, list[dict[str, Any]]]:
        notes: dict[str, dict[str, str]] = {}
        facts: list[dict[str, Any]] = []
        counter = [0]
        refetch_counter = [0]
        lines = []
        if brief and brief_page:
            page_notes: dict[str, str] = {}
            parts = []
            for s in brief_page.sections:
                if s.h2 == CHECK_HEADING:
                    continue
                slimmed = slim(s.text, with_sources, full_tables, f"{brief_page.stem}#{s.name}", page_notes, rows, refetch_counter)
                numbered = number_block(s.text, slimmed, "速查卡", brief_page.stem, s.name, counter, id_prefix, facts)
                parts.append(f"### {s.name}\n\n{numbered}")
            lines.extend(["## 速查卡", "", "\n\n".join(parts), ""])
            if page_notes:
                notes[brief_page.stem] = page_notes

        def emit_section(section: Section, outline: str = "") -> None:
            page = section.page
            meta = ""
            if page.layer == "外部公共知识":
                meta = f"（{page.fields.get('status', '待抽检')}；复查日期 {page.fields.get('review_due', '未写')}）"
            tag = "【行业公共知识：只作背景和论据，不能写成客户能力】" if page.layer == "外部公共知识" else ""
            page_notes = notes.setdefault(page.stem, {})
            where = f"{page.stem}#{section.name}"
            slimmed = slim(section.text, with_sources, full_tables, where, page_notes, rows, refetch_counter)
            numbered = number_block(section.text, slimmed, page.layer, page.stem, section.name, counter, id_prefix, facts, outline)
            heading_prefix = "####" if outline else "###"
            lines.extend([f"{heading_prefix} {page.stem} · {section.name}{meta}{tag}", "", numbered, ""])
            if not page_notes:
                notes.pop(page.stem, None)

        if grouped:
            lines.extend(["## 一、按大纲组织的资料", ""])
            shown: set[int] = set()
            for heading, group_sections in grouped:
                used_labels = "、".join(f"{s.page.stem}#{s.name}" for s in group_sections)
                lines.extend([f"### 大纲节：{heading}（用了：{used_labels}）", ""])
                for s in group_sections:
                    emit_section(s, outline=heading)
                    shown.add(id(s))
            extra_external = [s for s in reused_sections if id(s) not in shown and s.page is not brief_page]
            if extra_external:
                lines.extend(["## 二、行业公共知识（只作背景和论据，不能写成客户的能力、承诺或认证）", ""])
                for s in extra_external:
                    emit_section(s)
        else:
            def zone(title: str, layer: str) -> None:
                mine = [s for s in chosen if s.page.layer == layer and s.page is not brief_page]
                if not mine:
                    return
                lines.extend([f"## {title}", ""])
                for page in dict.fromkeys(s.page for s in mine):
                    for section in [s for s in mine if s.page is page]:
                        emit_section(section)

            zone("一、客户专属事实（可以代表公司写）", "客户知识")
            zone("二、行业公共知识（只作背景和论据，不能写成客户的能力、承诺或认证）", "外部公共知识")
        if evidence_bundle and evidence_bundle.get("questions"):
            lines.extend(["## 按问题检索的验证证据（含合格原文直取与客户确认）", ""])
            for qr in evidence_bundle["questions"]:
                q = qr["question"]
                q_title = q.get("question") or q.get("subject") or q["question_id"]
                lines.extend([f"### {q['question_id']}：{q_title}（状态：{qr['status']}）", ""])
                if qr["citable"]:
                    for ev in qr["citable"]:
                        counter[0] += 1
                        fid = f"{id_prefix}{counter[0]}"
                        fact_rec = evidence_to_fact_record(ev, fid, outline=q.get("outline") or q_title)
                        facts.append(fact_rec)
                        ext_tag = "【行业公共知识：只作背景和论据，不能写成客户能力】" if fact_rec["layer"] == "外部公共知识" else ""
                        risk_tag = " ⚠（来源提取需人工核对）" if fact_rec["risky"] else ""
                        loc_str = fact_rec["sources"][0] if fact_rec["sources"] else fact_rec["source_path"]
                        cond_str = f"；条件：{'；'.join(fact_rec['conditions'])}" if fact_rec["conditions"] else ""
                        lines.append(f"- [{fid}] {fact_rec['text']}{ext_tag}{risk_tag}（出处：{loc_str}；状态：{fact_rec['status_label']}{cond_str}）")
                    lines.append("")
                else:
                    if qr["explicit_models"]:
                        lines.append(f"- 未找到：当前客户库中未检索到型号 {'、'.join(qr['explicit_models'])} 的有效证据，不得借用相近型号。")
                    else:
                        lines.append("- 未找到有效可引用证据，请按缺口处理或向客户确认。")
                    lines.append("")
                if qr["blocked"]:
                    lines.append("> **核对区（已拦截，不发 K 编号，不可作为公开事实引用）**：")
                    for bev in qr["blocked"]:
                        snippet = re.sub(r"\s+", " ", bev.get("exact_text", "")).strip()[:180]
                        lines.append(f"> - {bev['status_label']}｜{Path(bev['path']).name}：{snippet}")
                    lines.append("")
        all_picked_codes: set[str] = set()
        for s in chosen:
            all_picked_codes |= item_codes(f"{s.page.stem}\n{s.name}\n{s.text}")
        checks = []
        for fact in facts:
            for rule in qualifiers(client_rules, fact.get("text", "")):
                note = condition_text(rule)
                if note not in fact.setdefault("conditions", []):
                    fact["conditions"].append(note)
                checks.append(f"- 已更新 {rule['object']} {rule['current_value']}，{note}")
        for page in [*([brief_page] if brief and brief_page else []), *used_pages]:
            picked_on_page = [s for s in chosen if s.page is page]
            for section in page.sections:
                if section.h2 == CHECK_HEADING and section.text:
                    body = slim(section.text, False, True, page.stem, {})
                    raw_lines = [line.lstrip("- ").strip() for line in body.splitlines() if line.strip()]
                    if page is not brief_page:
                        raw_lines = filter_page_checks(page, picked_on_page, all_picked_codes, raw_lines)
                    checks.extend(f"- 〔{page.stem}〕{line}" for line in raw_lines)
        if checks:
            lines.extend(["## 三、口径避坑（下面的说法有冲突或待核实：不要写成确定的事实，不写具体数字；“已更新”条目的现行值照正文写，旧值不要再写）", "", *dict.fromkeys(checks), ""])
        if gap_rows or problems:
            lines.extend(["## 四、缺口", ""])
            for problem in problems:
                lines.append(f"- {problem}（看写作目录核对页名和小板块名）")
            if gap_rows:
                lines.extend(["| 大纲节 | 判断 | 怎么办 |", "| --- | --- | --- |"])
                for row in gap_rows:
                    if row["reused"]:
                        advice = ("外部公共知识里已有，已放进第二部分：" + "、".join(row["reused"])
                                  + "（请核对是否真正覆盖当前 H2 全部机理/选型子问题；若仅覆盖局部或单来源，仍可按需补充 `research.py` 调研）")
                    elif row["kind"] == "客户专属":
                        advice = "客户专属，不外部调研：文章里中性表述或不写；需要时登记 CUS 问客户"
                    else:
                        advice = f"可以外部调研：`research.py plan --vault <知识库> --from-outline \"{row['gap']}\"`"
                    lines.append(f"| {row['gap']} | {row['kind']} | {advice} |")
                lines.append("")
                hits = [(row["gap"], h) for row in gap_rows for h in row["source_hits"]] if with_hits else []
                if hits:
                    lines.extend(["### 原文里搜到的（还没整理进知识页，用前核对，客户专属内容不要据此写成承诺）", ""])
                    for gap, hit in hits:
                        text = slim(hit["text"], False, False, Path(hit["path"]).stem, {})[:600]
                        tags: list[str] = []
                        if hit.get("tier") == "T4":
                            tags.append("单次沟通要点，不可直接引用")
                        elif hit.get("tier") == "T3":
                            tags.append("产品表字段，不可直接引用")
                        elif hit.get("uses") and "article" not in hit["uses"]:
                            tags.append("仅供内部参考，不可直接引用")
                        if hit["status"] == "待审":
                            tags.append("待审资料，还没人看过")
                        pending = f"（{'；'.join(tags)}）" if tags else ""
                        lines.extend([f"- 〔{gap}〕{Path(hit['path']).stem}{pending} · {hit['section']}：{text}", ""])
                elif not with_hits and any(row["source_hits"] for row in gap_rows):
                    lines.extend(["（为了控制篇幅，原文里搜到的线索没有放进来；需要时去掉 --budget 再取一次。）", ""])
        if with_sources and notes:
            lines.extend(["## 出处", ""])
            for stem, page_notes in notes.items():
                lines.append(f"- {stem}：" + "；".join(f"〔{n}〕{s}" for n, s in sorted(page_notes.items(), key=lambda x: int(x[0]))))
            lines.append("")
        return "\n".join(lines).strip() + "\n", facts

    # A budget only takes away what loses no fact: long tables fold sooner, uncurated leads drop.
    steps = [(TABLE_ROWS, True)] + ([(BUDGET_ROWS, True), (BUDGET_ROWS, False)] if budget else [])
    applied = []
    body, facts = "", []
    for rows, with_hits in steps:
        body, facts = render(rows, with_hits)
        if not budget or len(body) <= budget:
            break
        applied.append(rows)
    express_mode = bool(vcfg.get("express_mode"))
    page_check_skipped = bool((vcfg.get("page_check") or {}).get("skip"))
    limit = budget or WARN_CHARS
    head = ["# 写作资料包", "",
            "> 客户专属事实可以代表公司写，其中明确型号、规格、材质、标准和场景贴合大纲时应优先具体写入正文（若仅因未逐页核对原件而标 ⚠ 且无具体冲突，也可正常引用并标明编号，核对脚本会自动生成发版前人工核对清单）；"
            "行业公共知识只作背景和论据，不能写成客户的能力、承诺或认证；"
            "口径避坑里存在冲突或待客户确认的数值不要写成确定事实，但严禁把“未核对/unverified”等内部状态写进公开正文。资料包里没有的公司事实不要编。",
            f"> 每条事实前带 `[{id_prefix}1]`、`[{id_prefix}2]` 编号；写完后在 `引用表.md` 标明每句引用的编号，由 `check_article.py --citations` 核对并生成 `引用追溯.md`。"]
    if express_mode or page_check_skipped:
        head.append("> 提示：本知识库为极速版（已提取全部可用资料，暂未逐页对照截图核对）。写具体，但交付前核对：照常写明确的型号、规格、材质和标准，不要写成模糊空话；写完运行 `check_article.py --citations`，按《极速版交付前核对清单》逐条点开提取稿位置对照原图确认后再交付。")
    if budget and applied:
        head.append(f"> 为了控制在 {budget} 字以内：超过 {BUDGET_ROWS} 行的表已折叠（附补读命令）"
                    + ("，原文里搜到的线索已去掉" if len(applied) > 1 else "") + "。客户事实、外部知识和口径避坑一条没删。")
    if len(body) > limit:
        sizes = "、".join(f"{p.stem} {sum(len(s.text) for s in chosen if s.page is p)}" for p in used_pages)
        head.append(f"> ⚠ 资料包约 {len(body)} 字，超过 {limit} 字（各页约：{sizes}）。内容照常全给；需要时少挑几个小板块。")
    def _is_table_fact(f: dict[str, Any]) -> bool:
        txt = str(f.get("text", "")).strip()
        if txt.startswith("|") or txt.count(" | ") >= 2:
            return True
        if f.get("section") == "参数" and ("出处：原表" in txt or txt.count("|") >= 2):
            return True
        return False

    non_brief_facts = [
        f for f in facts
        if f.get("layer") != "速查卡" and not str(f.get("text", "")).strip().startswith("<!--")
    ]
    non_brief_prose_facts = [f for f in non_brief_facts if not _is_table_fact(f)]
    non_brief_chosen = [s for s in chosen if s.page is not brief_page]
    only_confirm_sections = bool(non_brief_chosen) and all(
        s.h2 == "客户确认口径" or s.name == "客户确认口径" for s in non_brief_chosen
    )
    has_citable_evidence = bool(
        evidence_bundle and any(qr.get("citable") for qr in evidence_bundle.get("questions", []))
    )
    missing_questions_warning = ""
    if id_prefix == "K" and task_groups is not None and use_source_evidence and not questions:
        missing_questions_warning = (
            "未填写「## 知识检索问题」：正式页仅保留核心骨架与参数表，本次未检索 02_源资料 中的完整净化原文与产品/应用说明。"
            "严禁拿着仅含骨架或参数表的资料包直接开写：请先在 大纲.md 按 ### Q1（问题 / 对象 / 需要 / 必须区分）模板补充中英文双语检索问题，"
            "再重新运行 kb_lookup.py pack。"
        )
        head.append(f"> ⚠ {missing_questions_warning}")
    thin_pack_warning = ""
    if id_prefix == "K" and not gaps and not has_citable_evidence and (
        len(non_brief_prose_facts) <= 3 or only_confirm_sections
    ):
        reason_parts = [f"除速查卡与参数表行外仅有 {len(non_brief_prose_facts)} 条可用正文事实"]
        if only_confirm_sections:
            reason_parts.append("且仅选中了「客户确认口径」小节")
        thin_pack_warning = (
            f"资料密度偏低（{'，'.join(reason_parts)}，且未填写「## 缺口」）。"
            "请先检查大纲是否已按 `### Q1` 格式填写「## 知识检索问题」检索 02_源资料原文、是否漏挂了 `#产品介绍` / `#参数` 等正文小节，"
            "或补充「## 缺口」运行 `research.py` 补齐行业公共知识，避免成稿引用率过低。"
        )
        head.append(f"> ⚠ {thin_pack_warning}")
    constraint_warning = ""
    if id_prefix == "K" and constraints and not gaps:
        m = SELF_CENSOR_RE.search(constraints)
        if m:
            constraint_warning = (
                f"大纲约束提示：检测到 constraints 中限制了原理/结构/接口展开（“{m.group(0)}”）且未填写「## 缺口」。"
                "请区分“不把未公开原理归为本公司型号参数”与“讲解行业通用原理/常见结构分类”——"
                "不要因客户资料未写就自我设限，建议把通用行业选型/原理主题补充进「## 缺口」走 `research.py` 外部调研。"
            )
            head.append(f"> ⚠ {constraint_warning}")
    return {"text": "\n".join(head) + "\n\n" + body, "sections": [f"{s.page.stem}#{s.name}" for s in chosen],
            "gaps": gap_rows, "problems": problems, "characters": len(body), "facts": facts,
            "vault_express_mode": express_mode, "page_check_skipped": page_check_skipped,
            "missing_questions_warning": missing_questions_warning,
            "thin_pack_warning": thin_pack_warning,
            "constraint_warning": constraint_warning,
            "disputed_values": [d for d in disputed if d["page"] in {p.stem for p in used_pages}],
            "schema_version": 2 if evidence_bundle else 1,
            "source_evidence_enabled": use_source_evidence,
            "questions": [
                {
                    "question_id": qr["question"]["question_id"],
                    "question": qr["question"].get("question", ""),
                    "status": qr["status"],
                    "citable_ids": [ev["evidence_id"] for ev in qr["citable"]],
                    "candidates": [
                        {
                            "evidence_id": ev["evidence_id"],
                            "layer": ev["layer"],
                            "source_path": ev["path"],
                            "section": ev["section"],
                            "page": ev["page_label"],
                            "status_label": ev["status_label"],
                            "snippet": ev["exact_text"][:260],
                        }
                        for ev in qr["all_citable_candidates"]
                    ],
                }
                for qr in (evidence_bundle["questions"] if evidence_bundle else [])
            ],
            "audit_rejected": evidence_bundle.get("audit_rejected", []) if evidence_bundle else [],
            "rejected_selections": evidence_bundle.get("rejected_selections", []) if evidence_bundle else []}


def split_list(values: list[str]) -> list[str]:
    return [part.strip() for value in values for part in re.split(r"[;；\n]", value) if part.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Take writing material from a published knowledge base (read-only).")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("catalog", help="Print the writing catalog")
    one.add_argument("--vault", required=True)
    one.add_argument("--write", action="store_true", help="Also refresh 01_工作台/写作目录.md")
    two = sub.add_parser("pack", help="Print the material pack for the picked sections or an outline task file")
    two.add_argument("--vault", help="Knowledge base folder (optional when --task gives vault or lives inside the vault)")
    two.add_argument("--task", help="Outline task file (大纲.md): reads 资料对应 and 缺口, groups by outline, writes 资料包.md + 资料包.json alongside it")
    two.add_argument("--sections", action="append", default=[], help='"页名#小板块;页名#小板块 > 子节"; repeat or separate with ;')
    two.add_argument("--gaps", action="append", default=[], help="Outline sections the catalog has nothing for; ; separated")
    two.add_argument("--query", help="Free keywords, when no section was picked")
    two.add_argument("--with-sources", action="store_true", help="Keep the 〔n〕 marks and list where each came from")
    two.add_argument("--full-tables", action="store_true", help="Do not fold tables longer than 25 rows")
    two.add_argument("--no-brief", action="store_true")
    two.add_argument("--id-prefix", default="K", help="Prefix for fact IDs (default K; use R for 补读 packs)")
    two.add_argument("--budget", type=int, help="Aim for this many characters: fold tables over 10 rows, then drop "
                                                "uncurated source hits; never drop a fact")
    two.add_argument("--source-evidence", action="store_true", default=None,
                     help="Enable pilot question-driven source-evidence retrieval with K-ID qualification")
    two.add_argument("--dump-candidates", help="Write filtered per-question candidate evidence_ids to this JSON file")
    two.add_argument("--select-evidence", help="JSON file of model-selected {question_id, evidence_ids, status} entries")
    two.add_argument("--json", action="store_true")
    two.add_argument("--output", help="Write the pack to this file instead of printing it")
    three = sub.add_parser("archive", help="Archive a withdrawn/invalid/superseded article task into 04_文章任务/90_归档/ and update 00_文章台账.md")
    three.add_argument("--vault", required=True, help="Knowledge base folder")
    three.add_argument("--task-key", required=True, help="Article task_key (folder name in 10_写作记录/ and row key in 00_文章台账.md)")
    three.add_argument("--status", default="已撤回", help="Status label (e.g. 已撤回 / 已作废 / 已替代 / 无效)")
    three.add_argument("--reason", default="", help="Optional reason appended to status and recorded in 撤回说明.md")
    args = parser.parse_args()
    if args.command == "catalog":
        vault = Path(args.vault).resolve()
        text = catalog(vault)
        if args.write:
            write_catalog(vault)
        print(text)
        return 0
    if args.command == "archive":
        result = archive_article(Path(args.vault), args.task_key, status=args.status, reason=args.reason)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    task_path = Path(args.task).resolve() if args.task else None
    task = parse_task(task_path) if task_path else None
    if task:
        status = task["fields"].get("outline_status", "").strip()
        if status and status not in CONFIRMED_OUTLINE:
            raise SystemExit(f"大纲尚未确认（outline_status={status}），请先确认大纲并标为“已确认”再取资料。")
    vault = resolve_vault(args.vault, task_path, task["fields"] if task else {})
    selections_map: dict[str, dict[str, Any]] | None = None
    if args.select_evidence:
        raw_sel = json.loads(Path(args.select_evidence).read_text(encoding="utf-8"))
        entries = raw_sel if isinstance(raw_sel, list) else (raw_sel.get("selections") if isinstance(raw_sel, dict) else [])
        selections_map = {str(item["question_id"]).upper(): item for item in entries if isinstance(item, dict) and item.get("question_id")}
    gaps = [*(task["gaps"] if task else []), *split_list(args.gaps)]
    result = pack(vault, split_list(args.sections), gaps, args.query, args.with_sources, args.full_tables,
                  brief=not args.no_brief, budget=args.budget,
                  task_groups=task["mapping"] if task else None, id_prefix=args.id_prefix,
                  questions=task.get("questions") if task else None,
                  source_evidence=True if args.source_evidence else None,
                  selections=selections_map,
                  constraints=str(task["fields"].get("constraints", "")) if task else "")
    if args.dump_candidates:
        write_json(Path(args.dump_candidates).resolve(), {
            "vault": str(vault),
            "questions": result.get("questions", []),
        })
    output_path = Path(args.output).resolve() if args.output else (task_path.parent / "资料包.md" if task_path else None)
    meta_path = None
    if output_path:
        write_text(output_path, result["text"])
        meta_path = output_path.with_suffix(".json")
        write_json(meta_path, {
            "schema_version": result.get("schema_version", 1),
            "source_evidence_enabled": result.get("source_evidence_enabled", False),
            "vault": str(vault),
            "task": str(task_path) if task_path else "",
            "task_key": task["fields"].get("task_key", "") if task else "",
            "id_prefix": args.id_prefix,
            "vault_express_mode": result.get("vault_express_mode", False),
            "page_check_skipped": result.get("page_check_skipped", False),
            "missing_questions_warning": result.get("missing_questions_warning", ""),
            "thin_pack_warning": result.get("thin_pack_warning", ""),
            "constraint_warning": result.get("constraint_warning", ""),
            "sections": result["sections"],
            "facts": result["facts"],
            # check_article.py reads these first: a value waiting for the client is flagged even if the pack shows it.
            "disputed_values": result.get("disputed_values", []),
            "audit_rejected": result.get("audit_rejected", []),
            "rejected_selections": result.get("rejected_selections", []),
        })
    if task and task_path:
        task_key = task["fields"].get("task_key") or task_path.parent.name
        update_article_ledger(vault, task_key, task["fields"].get("title_or_topic", ""),
                              task["fields"].get("writing_skill", ""), "写作中", task_path=task_path)
    if args.json:
        print(json.dumps({k: v for k, v in result.items() if k not in {"text", "facts"} or not output_path}, ensure_ascii=False, indent=2))
    elif not output_path:
        print(result["text"])
    else:
        print(json.dumps({"output": str(output_path), "facts_json": str(meta_path), "facts": len(result["facts"]),
                          "characters": result["characters"], "problems": result["problems"],
                          "missing_questions_warning": result.get("missing_questions_warning", ""),
                          "thin_pack_warning": result.get("thin_pack_warning", ""),
                          "constraint_warning": result.get("constraint_warning", ""),
                          "gaps": [{k: v for k, v in g.items() if k != "source_hits"} for g in result["gaps"]]},
                         ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
