#!/usr/bin/env python3
"""Write the source layer, the ledgers, the source register, and the exports.

The source layer is the cleaned original: text is only deleted, never rewritten. Each
document opens with a card saying where it came from. Risky passages stay in, marked,
and point to the ledger entry that explains them.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable

from governance import build as build_governance, cleanup_record
from pictures import (build_pictures, ensure_dimension_previews, load_media, page_group,
                      write_index as write_picture_index)
from products import Matcher, catalog as product_catalog, place_media
from site_view import write_site
from guard_blocks import HARD_PATTERNS, ROW_PATTERNS, compile_terms
from kb_common import (
    SCREEN_SETTINGS,
    is_screen_record,
    route_file,
    unapproved_d,
    site_view_enabled,
    BUILD_DIRECTORY,
    CLEAN_DIRECTORY,
    ROLE_LABELS,
    ROLE_ORDER,
    SKILL_VERSION,
    TIERS,
    frontmatter,
    infer_model_from_title,
    is_shared_industry_kb,
    load_config,
    load_json,
    load_jsonl,
    normalize_space,
    path_uri,
    remaining_ocr_pages,
    run_lock,
    safe_name,
    sha256_file,
    write_json,
    write_jsonl,
    write_text,
)
from review_cells import progress_of, t3_gate
from plan_page import check_group, sample_findings, write_plan_page as render_plan_page, write_platform_comparison
from source_fidelity import literal_dimensions, merged_sheet_table
from samples import (FILE_METHODS_HEADING, GRADES, METHOD_HELP, METHODS, PAGED_KINDS, PLAN_PAGE, STRUCTURE_PREFIX, TYPES,
                     HELD_KINDS, IMAGE_KIND, UNREADABLE_DEFAULT, UNREADABLE_KIND, choose_samples,
                     doc_type, is_confirmed, load_decisions, load_gate, load_triage, method_of, status_of)


SOURCE_ROOT = "02_源资料/10_净化原文"
REGISTER = "02_源资料/源资料与可检索性台账.md"
MAX_STYLE_IMAGES = 2
PAGE_PICTURE_WIDTH = 360
TABLE_SUMMARY = "产品表/00_产品表汇总.md"
DECISION_LABELS = {"A": "A 原文保留", "B": "B 待清理", "C": "C 提取知识点", "D": "D 待定", "E": "E 排除", "web": "官网页面"}
REASON_LABELS = {
    "user_excluded": "用户指定不处理",
    "excluded": "初筛排除", "duplicate": "重复", "website_duplicate": "网页重复", "website_listing": "分类列表页",
    "third_party_material": "竞品或第三方资料", "writing_operations_material": "写作运营资料", "not_copied_restricted": "受限未复制",
    "no_extractable_content": "读不出可用内容", "unresolved_item": "D 类待决定（客户和内部都还没定）", "image_needs_review": "图片待识别",
    "unreadable_removal_location": "清理位置看不懂", "client_said_no": "客户说不用", "unknown_decision": "初筛分类不明",
    "website_needs_browser": "要用浏览器读取", "awaiting_sample": "等样例确认后提取",
    "media_kept": "按文件夹保留的图片和视频", "dropped_internally": "D 类，内部判断不用", "other_format": "同一份资料的另一种格式", "media_awaiting_client": "整个文件夹待客户确认",
}
VISIBLE = {"kept", "flagged", "pending_client"}
# Inside each package: the knowledge base's name for every file beside its original name.
NAME_MAP_PAGE = "审计记录/知识库文件对照.md"
NAME_MAP_CSV = "审计记录/知识库文件对照.csv"
ALIAS_FOLDER = "审计记录/按知识库名字"
MARKER_PLAN = "<!-- compile-enterprise-knowledge plan -->"
TABLE_LOCATOR = re.compile(r"^table at \d+$| table \d+$|^sheet .+ \(visible\)$")
INLINE_EMPHASIS = re.compile(r"<(/?)(b|i|em|strong)(?:\s+[^<>]*?)?>", re.IGNORECASE)
SEARCH_STATE = {"read_ok": "全文文字可搜索", "partial": "部分内容可搜索", "needs_ocr": "未建立正文索引"}


# Picture id (img-<hash>) -> its file name in 90_素材, set once per build before pages are written.
PICTURE_FILES: dict[str, str] = {}


def shown(name: str) -> str:
    return PICTURE_FILES.get(name, name)


def escape_cell(text: str) -> str:
    return literal_dimensions(str(text).replace("|", "\\|").replace("\n", " "))


def remove_unpaired_emphasis(text: str) -> str:
    """A cleaned fragment may contain only one half of an inline formatting pair."""
    openings: list[re.Match[str]] = []
    unpaired: list[re.Match[str]] = []
    for tag in INLINE_EMPHASIS.finditer(text):
        if not tag[1]:
            openings.append(tag)
        elif openings and openings[-1][2].casefold() == tag[2].casefold():
            openings.pop()
        else:
            unpaired.append(tag)
    for tag in sorted(openings + unpaired, key=lambda item: item.start(), reverse=True):
        text = text[:tag.start()] + text[tag.end():]
    return text


def doc_path(doc: dict[str, Any]) -> str:
    return f"{doc['folder']}/{doc['file_name']}"


def doc_status(doc: dict[str, Any], blocks: list[dict[str, Any]], effective: set[str]) -> str:
    if doc.get("role") == "reference":
        return "参考稿"
    if doc["tier"] not in effective or doc.get("d_unapproved"):
        return "待审"  # Unlisted tiers (e.g. T3 before cell review) or D docs with scan hits stay 待审.
    pending = sum(1 for b in blocks if b["status"] == "pending_client")
    if pending and pending == len(blocks):
        return "待客户确认"
    return "部分待客户确认" if pending else "有效"


def source_card(doc: dict[str, Any], status: str, issue_links: list[str], layout: str = "", original: str = "",
                twin: str | None = None) -> list[str]:
    """Where a document came from. Original file names are not printed: they often name the
    customer a quote went to. The package's name map pairs each name here with the original."""
    tier_label = "第三方行业背景资料" if doc.get("role") == "industry_background" else TIERS[doc["tier"]]["label"]
    origin = doc.get("package_path") or ""
    rows = [f"> **来源**：{doc.get('source_label', '')}"]
    if origin.startswith("http"):
        rows += [f"> - 原标题：{doc.get('original_name') or ''}", f"> - 原始位置：[{origin}]({origin})"]
    elif doc.get("origin") == "points":
        rows.append(f"> - 原始位置：初筛包 `{doc.get('package_name') or '初筛包'}` → `{origin}`")
    else:
        opener = f"[打开原件]({original})；" if original else ""
        rows.append(f"> - 原文件：{opener}在初筛包 `{doc.get('package_name') or '初筛包'}` 里，原名和位置见初筛包的 `{NAME_MAP_PAGE}`，"
                    f"按本页名字“{doc['title']}”查")
        if twin is not None:
            # The same document saved as PDF too; it is not read twice, but stays one click away.
            rows.append("> - 同一份资料还有 PDF 版" + (f"：[打开原件]({twin})" if twin else "，在初筛包同一个文件夹或旁边的 PDF 文件夹里")
                        + "；内容相同，没有另做一页")
    rows.append(f"> - 资料编号：`{doc['item_id']}`")
    if doc.get("pages"):
        rows.append(f"> - 页数：{doc['pages']}")
    if doc.get("fetched_at"):
        rows.append(f"> - 抓取时间：{doc['fetched_at']}")
    if doc.get("source_sha256"):
        rows.append(f"> - SHA-256：`{doc['source_sha256'][:16]}`")
    rows.append(f"> - 来源级别：{doc['tier']} {tier_label}（只说明来源，不等于每句都已核实）")
    rows.append(f"> - 状态：{status}" + (f"；相关事项：{'、'.join(issue_links)}" if issue_links else ""))
    rows.append("> - 本文件只删除不改写；删除了什么见《内容清理记录》。")
    if doc.get("decision") == "D" and doc.get("d_by") == "pending_client":
        review = "内部复核已通过。" if not doc.get("d_unapproved") else ""
        rows.append(f"> - 初筛 D 类。{review}资料的可用范围仍待客户确认。")
    elif doc.get("decision") == "D":
        who = "内部判断保留" if doc.get("d_by") == "internal" else "客户同意保留"
        rows.append(f"> - 初筛 D 类，{who}。" + ("⚠ 内容自动扫描命中可疑词（别家品牌、促销、内部备注或客户名单等），"
                                                "待处理或批准写入 review-decisions.json 的 approve_docs 后生效。"
                                                if doc.get("d_unapproved") else "已通过内容自动扫描或人工批准，直接有效。"))
    if doc.get("role") == "industry_background":
        rows.append("> - ⚠ 用途限定（第三方整理资料）：仅作内部行业背景和术语参考。产品规格、资质与服务口径须核对客户自有资料。")
    elif doc.get("shared_industry_kb") or is_shared_industry_kb(doc.get("original_name") or doc.get("title") or "", doc.get("screen_reason") or ""):
        rows.append("> - ⚠ 用途限定（内部共用行业知识库）：仅作行业背景与术语参考，不代表客户自身能力、资质或承诺，写作时不得将其中内容写成客户能力。")
    if doc.get("role") == "reference":
        rows.append("> - ⚠ 参考整理稿：这份标有参考或草稿属性，事实归属待公司确认。"
                    "里面的参数、款式不能直接当公司事实用；整理页引用时带 ⚠，并找公司自己的资料印证。")
    if layout == "columns":
        rows.append("> - 版面：同一页的文字按栏分段，款号和它下面的特点在同一段；原件没写款号的栏，就没有款号，不要套用别栏的。"
                    "没删过内容的页附了原页图，可以直接对照。")
    elif layout == "stored_order" and doc.get("catalog", doc.get("folder") == "产品画册"):
        rows.append("> - ⚠ 版面：这份按文件里的存储顺序读取（本机没装 PyMuPDF），一页多款时款号和特点可能错位，用前对照原件。")
    return rows


def flag_note(block: dict[str, Any], anm_ids: dict[str, str]) -> str:
    notes = []
    for flag in block.get("flags", []):
        anm = anm_ids.get(flag["type"], "")
        if flag["type"] == "unverified_name":
            if not anm and anm_ids.get("unverified_name_retained"):
                anm = anm_ids["unverified_name_retained"]
                notes.append(f"⚠ 以下品牌、认证或 IP 词保留使用风险 {'、'.join(flag['terms'][:6])}（{anm}）")
            else:
                notes.append(f"⚠ 含没核实的词：{'、'.join(flag['terms'][:6])}（{anm}）")
        elif flag["type"] == "report_page":
            notes.append(f"⚠ 验货或检测报告模板，只作流程参考，不作为实际检测或认证证明（{anm}）" if flag.get("template")
                         else f"⚠ 检测或审核报告页，引用前核对日期、主体和适用范围（{anm}）")
        elif flag["type"] == "screening_hint":
            notes.append(f"⚠ 初筛建议删除（{'、'.join(flag['terms'])}），整理时看是产品内容、规则也没发现价格或客户信息，保留；用前核对")
        elif flag["type"] == "brand_hidden":
            # The word itself may be the customer's name, so it is not repeated here.
            notes.append("⚠ 隐去了含品牌词的格（可能是客户品牌，词在待判断清单里）")
        elif flag["type"] == "reference_draft":
            continue  # Said once on the card; repeating it on every paragraph buries the text.
        elif flag["type"] == "ai_added":
            notes.append(f"⚠ AI 看图补充：提取的文字里没有、图上有的内容，待对照原图核对（{anm_ids.get('ai_read', '')}）")
        elif flag["type"] == "ai_read" and flag.get("reader") == "reducto":
            label = "Reducto 图表描述" if block.get("figure_description") else "Reducto 识别"
            notes.append(f"⚠ {label}，待对照原图核对（{anm}）")
        elif flag["type"] == "ai_read":
            notes.append(f"⚠ AI 读图转写，待对照原图核对（{anm}）")
    return "；".join(notes)


def as_table(text: str, header: bool = True) -> str:
    """Rows written as "a | b | c" become a Markdown table; the words stay as they are."""
    rows = [[cell.strip() for cell in line.split(" | ")] for line in text.splitlines() if line.strip()]
    width = max((len(row) for row in rows), default=1)
    lines = ["| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in rows]
    if header and lines:
        lines.insert(1, "|" + " --- |" * width)
    return "\n".join(lines)


def render_doc(doc: dict[str, Any], blocks: list[dict[str, Any]], status: str, card: list[str],
               anm_ids: dict[str, str], cus_ids: dict[str, str], pictures: dict[str, str] | None = None,
               page_notes: dict[str, list[str]] | None = None,
               removed_groups: set[str] | None = None) -> str:
    """pictures: page heading -> picture of that page, for pages nothing was removed from.
    page_notes: page heading -> what the page check found there."""
    pictures, page_notes, removed_groups = pictures or {}, page_notes or {}, removed_groups or set()
    tier = TIERS[doc["tier"]]
    fields = {
        "doc_id": doc["doc_id"], "title": doc["title"], "layer": "来源层", "tier": doc["tier"], "tier_label": tier["label"],
        "visibility": tier["visibility"] if status == "有效" else "internal", "uses": tier["uses"] if status == "有效" else [],
        "status": status, "module": doc["module"], "source_item_id": doc["item_id"], "source_sha256": doc["source_sha256"],
        "flags": sum(1 for b in blocks if b.get("flags")), "generated_by": f"compile-enterprise-knowledge {SKILL_VERSION}",
    }
    if (doc.get("role") == "industry_background" or doc.get("shared_industry_kb")
            or is_shared_industry_kb(doc.get("original_name") or doc.get("title") or "", doc.get("screen_reason") or "")):
        fields["usage_scope"] = "industry_background_only"
        fields["visibility"] = "internal"
        fields["uses"] = ["agent"] if status == "有效" else []
    if doc.get("role") == "industry_background":
        fields["tier_label"] = "第三方行业背景资料"
    parts = [frontmatter(fields), "", f"# {doc['title']}", "", *card]
    current, table_columns, show_images, pending_marked, previous = None, [], False, set(), ""
    row_notes: dict[str, list[str]] = {}
    deferred_table_notes: list[str] = []
    emitted_platform_notes: set[str] = set()
    figure_groups: set[str] = set()
    rendered_picture_groups: set[str] = set()
    table_sep_re = re.compile(r"^\s*\|(?:\s*:?-{3,}:?\s*\|)+\s*$")
    page_group_re = re.compile(r"^第 (\d+) (页|张幻灯片)$")

    def emit_missing_picture_groups(limit_unit: str | None = None, limit_num: int | None = None) -> None:
        candidates: list[tuple[int, str]] = []
        for group_name in pictures:
            if group_name in rendered_picture_groups:
                continue
            m = page_group_re.match(group_name)
            if not m:
                continue
            num, unit_name = int(m.group(1)), m.group(2)
            if limit_unit is not None and (unit_name != limit_unit or (limit_num is not None and num >= limit_num)):
                continue
            candidates.append((num, group_name))
        for _, group_name in sorted(candidates):
            rendered_picture_groups.add(group_name)
            parts.extend(["", f"## {group_name}", "", f"![[{shown(pictures[group_name])}|{PAGE_PICTURE_WIDTH}]]", ""])

    def tab_lines_to_markdown(text: str) -> str:
        lines = text.splitlines()
        tab_counts = [line.count("\t") for line in lines if "\t" in line]
        if len(tab_counts) < 3:
            return text
        width = max(tab_counts) + 1
        out: list[str] = []
        table_rows: list[list[str]] = []

        def flush_tab_table() -> None:
            if not table_rows:
                return
            if out and out[-1].strip():
                out.append("")
            header = table_rows[0]
            out.append("| " + " | ".join(header) + " |")
            out.append("|" + " --- |" * width)
            for row in table_rows[1:]:
                out.append("| " + " | ".join(row) + " |")
            table_rows.clear()

        for idx, line in enumerate(lines):
            stripped = line.strip()
            if "\t" in line:
                cells = [escape_cell(c.strip()) for c in line.split("\t")]
                cells += [""] * (width - len(cells))
                table_rows.append(cells[:width])
            elif table_rows and stripped and any("\t" in rest for rest in lines[idx + 1:]):
                # Subheading row inside a tab-separated table: repeat across columns.
                cell = escape_cell(stripped)
                table_rows.append([cell] * width)
            else:
                flush_tab_table()
                out.append(line)
        flush_tab_table()
        return "\n".join(out)

    def split_fused_table_block(table_lines: list[str]) -> list[str]:
        parsed: list[list[str]] = []
        for raw in table_lines:
            if table_sep_re.match(raw):
                continue
            cells = [c.strip() for c in re.split(r"(?<!\\)\|", raw.strip())[1:-1]]
            if cells:
                parsed.append(cells)
        if len(parsed) < 3:
            return table_lines
        sub_tables: list[list[list[str]]] = []
        current_sub: list[list[str]] = []
        current_width = 0
        new_header_re = re.compile(r"^(?:NO\.?|Item\s*no\.?|Part|DN|Size|Model|PN|Specification|Technical)\b", re.I)

        def active_width(row: list[str]) -> int:
            w = len(row)
            while w > 0 and not row[w - 1]:
                w -= 1
            return max(w, 1)

        for row in parsed:
            w = active_width(row)
            if current_sub and len(current_sub) >= 2 and w != current_width and new_header_re.match(row[0]):
                sub_tables.append(current_sub)
                current_sub = [row]
                current_width = w
            else:
                current_sub.append(row)
                current_width = max(current_width, w) if len(current_sub) == 1 else current_width
        if current_sub:
            sub_tables.append(current_sub)
        if len(sub_tables) <= 1:
            return table_lines
        out_lines: list[str] = []
        for idx_s, sub in enumerate(sub_tables):
            if idx_s > 0:
                out_lines.append("")
            width = max(active_width(r) for r in sub)
            trimmed = [(r[:width] + [""] * max(0, width - len(r))) for r in sub]
            out_lines.append("| " + " | ".join(trimmed[0]) + " |")
            out_lines.append("|" + " --- |" * width)
            for r in trimmed[1:]:
                out_lines.append("| " + " | ".join(r) + " |")
        return out_lines

    def ensure_table_spacing(text: str) -> str:
        text = tab_lines_to_markdown(text)
        lines = text.splitlines()
        out: list[str] = []
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            stripped = line.lstrip()
            is_row = stripped.startswith("|") and "|" in stripped[1:]
            if is_row and idx + 1 < len(lines) and table_sep_re.match(lines[idx + 1]):
                if out and out[-1].strip() and not table_sep_re.match(out[-1]):
                    out.append("")
                tbl: list[str] = []
                while idx < len(lines):
                    s = lines[idx].lstrip()
                    if not (s.startswith("|") and "|" in s[1:]):
                        break
                    if tbl and idx + 1 < len(lines) and table_sep_re.match(lines[idx + 1]):
                        break
                    tbl.append(lines[idx])
                    idx += 1
                out.extend(split_fused_table_block(tbl))
                continue
            out.append(line)
            idx += 1
        return "\n".join(out)

    def ends_with_table() -> bool:
        for item in reversed(parts):
            if item.strip():
                last_line = item.splitlines()[-1].lstrip()
                return last_line.startswith("|") and "|" in last_line[1:]
        return False

    def is_headless_table(text: str) -> bool:
        nonempty = [line for line in text.splitlines() if line.strip()]
        if not nonempty:
            return False
        first = nonempty[0].lstrip()
        if not (first.startswith("|") and "|" in first[1:]):
            return False
        return len(nonempty) < 2 or not table_sep_re.match(nonempty[1])

    def flush_row_notes() -> None:
        # A table cell has no room for a sentence: what the ⚠ in a row means is said under the table.
        if row_notes:
            parts.append("")
            parts.extend(f"> 第 {'、'.join(numbers)} 行：{text}" for text, numbers in row_notes.items())
            row_notes.clear()

    def flush_table_notes() -> None:
        if deferred_table_notes:
            if parts and parts[-1] != "":
                parts.append("")
            for item in deferred_table_notes:
                parts.extend([item, ""])
            deferred_table_notes.clear()

    for block in blocks:
        new_group = block["group"] != current
        if new_group:
            flush_row_notes()
            flush_table_notes()
            emitted_platform_notes.clear()
            next_match = page_group_re.match(block["group"])
            if next_match:
                emit_missing_picture_groups(next_match.group(2), int(next_match.group(1)))
            current = block["group"]
            parts.extend(["", f"## {current}", ""])
            if current in pictures:
                rendered_picture_groups.add(current)
                parts.extend([f"![[{shown(pictures[current])}|{PAGE_PICTURE_WIDTH}]]", ""])
                if current in removed_groups:
                    parts.extend(["> （本页部分文字已按规则清理，上方缩略图仅供内部辨认版面，不可对外使用；清理详情见《内容清理记录》。）", ""])
            elif current in removed_groups:
                parts.extend(["> （本页有按规则清理的内容；清理详情见《内容清理记录》。）", ""])
            has_transcript = any(b.get('transcription_review') for b in blocks if b['group'] == current)
            for note in page_notes.get(current, []):
                # A checked transcript supersedes old OCR-error notes; product/series
                # attribution remains useful and must not disappear with those notes.
                unresolved_client_question = any(marker in note for marker in
                                                 ("CUS-", "待客户确认", "不作分配", "尚待客户确认"))
                if has_transcript and not unresolved_client_question:
                    continue
                if re.match(r"^(?:⚠\s*)?(?:看图整理|同页表格的旧人工整理稿)[（：]", note) and "\n" in note:
                    header, body = note.split("\n", 1)
                    parts.extend([f"> {header.strip()}", "", *ensure_table_spacing(body.lstrip("\n")).splitlines(), ""])
                else:
                    parts.extend([f"> {line}" if line.strip() else ">" for line in ensure_table_spacing(note).splitlines()] + [""])
            if any(b.get('transcription_review') for b in blocks if b['group'] == current):
                review_message = ('> 本页平台识别正文保持原样，另附已有人工校对记录供对照；两者未合并。'
                                  if any(b.get('reviewed_supplement') for b in blocks if b['group'] == current)
                                  else '> 已由 Agent 对照本页原图核对提取稿；原始提取及校正依据保留在构建审计记录。')
                parts.extend([review_message, ''])
                for note in dict.fromkeys(b.get('transcription_review_note') for b in blocks
                                         if b['group'] == current and b.get('transcription_review_note')):
                    if any(b.get('reviewed_supplement') for b in blocks if b['group'] == current):
                        note = note.replace('校正版替换本页错误提取正文', '另附人工校对稿；平台原稿保持原样')
                    parts.extend([f'> {literal_dimensions(line)}' if line.strip() else '>' for line in ensure_table_spacing(note).splitlines()] + [''])
            table_columns = []
        if block["status"] == "pending_client" and (block["group"], block["client_hold"]) not in pending_marked:
            pending_marked.add((block["group"], block["client_hold"]))
            hold = block["client_hold"]
            whole = hold.startswith("整份文件") or hold == "官网客户案例页"
            cus = (
                "、".join(block.get("client_hold_ids") or [])
                or cus_ids.get(f"{doc['item_id']}:{'' if whole else hold}", "")
                or cus_ids.get(f"{doc['item_id']}:", "")
                or "待关联编号"
            )
            parts.extend([f"> 🕒 待客户确认（{cus}）：{block['client_hold']}，回复前不要对外使用。", ""])
        if block.get("internal_only"):
            reason = block["internal_only"].rstrip().rstrip("。")
            parts.extend([f"> ⚠ 内部参考：{reason}。对外不引用。", ""])
        if block.get("source_review_note"):
            parts.extend([f"> 原图核对：{block['source_review_note']}", ""])
        note = flag_note(block, anm_ids)
        platform_note = ""
        if block.get("ocr"):
            platform = {"reducto": "Reducto", "ai": "AI 看图"}.get(block.get("reader"), "MinerU")
            if platform in {"MinerU", "Reducto"}:
                detail = ("本页采用平台识别结果；尺寸图标注及图纸模型描述按规则排除，同页正文和表格保留"
                          if any(b.get("dimension_drawing") for b in blocks if b["group"] == current)
                          else "本页正文整页使用平台识别结果，不并入同页 PDF 原生文字层")
                platform_note = f"> 提取平台：{platform}（{detail}）"
            else:
                platform_note = f"> 提取平台：{platform}（与文件文字层分开保留）"
        defer_for_table = (
            block["kind"] != "row"
            and not block.get("reviewed_supplement")
            and not block.get("dimension_drawing")
            and not block.get("figure_description")
            and is_headless_table(block["text"])
            and ends_with_table()
        )
        if not defer_for_table:
            flush_table_notes()
            if platform_note:
                parts.extend([platform_note, ""])
                emitted_platform_notes.add(platform_note)
        else:
            if platform_note and platform_note not in emitted_platform_notes and platform_note not in deferred_table_notes:
                deferred_table_notes.append(platform_note)
        if block["kind"] == "row":
            if not table_columns:
                group_rows = [b for b in blocks if b["group"] == current]
                used = {role for b in group_rows for role in b["cells"]}
                table_columns = [role for role in ROLE_ORDER if role in used]
                show_images = any(b.get("images") for b in group_rows)
                header = ["行"] + [ROLE_LABELS[role] for role in table_columns] + (["图片"] if show_images else [])
                parts.append("| " + " | ".join(header) + " |")
                parts.append("|" + " --- |" * len(header))
            row = [block["locator"].rsplit(" ", 2)[-2] + (" ⚠" if note else "")]
            if note:
                row_notes.setdefault(note, []).append(block["locator"].rsplit(" ", 2)[-2])
            row += [escape_cell(block["cells"].get(role, "")) for role in table_columns]
            if show_images:
                row.append(" ".join(f"![[{shown(name)}|80]]" for name in block.get("images", [])[:MAX_STYLE_IMAGES] if name in PICTURE_FILES))
            parts.append("| " + " | ".join(row) + " |")
        elif block["kind"] == "point":
            parts.append(f"- [{block.get('scope', 'single_communication')}] {block['text']}" + (f" {note}" if note else ""))
        elif block.get("reviewed_supplement"):
            parts.extend(["### 人工校对记录（与平台正文分开）", "",
                          "> 以下为旧库保留的逐页人工校对稿，供核对平台误读、遗漏和分页；未替换或混入上方平台正文。", ""])
            if note:
                parts.extend([f"> {note}", ""])
            parts.extend([literal_dimensions(block["text"]), ""])
        elif block.get("dimension_drawing"):
            marker = "⚠ " if not block.get("drawing_model_confirmed") else ""
            drawing_text = block["text"]
            if not block.get("drawing_model_confirmed") and drawing_text.startswith("型号待确认"):
                inferred = infer_model_from_title(doc.get("title", ""))
                if inferred:
                    drawing_text = f"{inferred}（型号来自文件名，待核对）" + drawing_text.removeprefix("型号待确认")
            parts.append(f"{marker}{drawing_text}，尺寸见原图")
        elif block.get("figure_description"):
            if current not in figure_groups:
                figure_groups.add(current)
                parts.extend(["### ⚠ Reducto 图表描述（待核对）", "",
                              "> 以下为模型生成的图表描述，不是已核实原文，也不是 OCR 转写。", ""])
            parts.extend([f"> 来源：`reducto-units/{doc['item_id']}.json`，`{block['figure_source_locator']}`",
                          ">"])
            if note:
                parts.extend([f"> {note}", ">"])
            parts.extend([f"> {literal_dimensions(line)}" for line in block["text"].splitlines()] + [""])
        else:
            text = block["text"]
            # A Word section title is already printed as the heading above. Keep its
            # flags, but print its words once. Later equal paragraphs remain intact.
            if new_group and normalize_space(text) == normalize_space(current):
                if note:
                    parts.extend([f"> {note}", ""])
                previous = block["locator"]
                continue
            table = bool(TABLE_LOCATOR.search(block["locator"]))
            # The rest of a table a removed row split off joins the rows above it, so it stays one table.
            continued = table and block["locator"] == previous
            if table and not text.lstrip().startswith("|"):
                text = as_table(text, header=not continued)  # Read before tables were kept as tables.
            if note:
                if defer_for_table:
                    deferred_table_notes.append(f"> {note}")
                else:
                    parts.append(f"> {note}")
                    parts.append("")
            elif continued and parts and parts[-1] == "":
                parts.pop()
            if defer_for_table and parts and parts[-1] == "":
                parts.pop()
            rendered_body = merged_sheet_table(text, block.get('table_layout', {}))
            if block.get("ocr") or block.get("part_of"):
                rendered_body = remove_unpaired_emphasis(rendered_body).strip("\n")
            if rendered_body.strip():
                parts.extend([ensure_table_spacing(rendered_body), ""])
            for img_name in block.get("images", []):
                if img_name in PICTURE_FILES and img_name != pictures.get(current):
                    parts.extend([f"![[{shown(img_name)}|{PAGE_PICTURE_WIDTH}]]", ""])
        previous = block["locator"]
    flush_row_notes()
    flush_table_notes()
    emit_missing_picture_groups()
    return "\n".join(parts).rstrip() + "\n"


def style_key(text: str) -> str:
    return re.sub(r"[\s\-_/]+", "", text).upper()


def product_master(kept: list[dict[str, Any]], docs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge rows by style. Differing values stay side by side: picking one is a guess."""
    styles: dict[str, dict[str, Any]] = {}
    for block in kept:
        if block["kind"] != "row" or not block["cells"].get("style"):
            continue
        entry = styles.setdefault(style_key(block["cells"]["style"]),
                                  {"style": block["cells"]["style"], "values": defaultdict(list), "sources": [], "images": []})
        for role in ("name", "description", "fabric", "size"):
            value = block["cells"].get(role)
            if value and value not in entry["values"][role]:
                entry["values"][role].append(value)
        title = docs[block["doc_id"]]["title"]
        if title not in entry["sources"]:
            entry["sources"].append(title)
        entry["images"].extend(i for i in block.get("images", []) if i not in entry["images"])
    for entry in styles.values():
        entry["conflict"] = len(entry["values"]["fabric"]) > 1
    return sorted(styles.values(), key=lambda entry: entry["style"])


def neutral_title(doc: dict[str, Any], forbidden: re.Pattern[str] | None = None) -> None:
    """A title becomes a file name and a link, so it must pass the same rules as text: a price, or a
    customer's name taken from the original file name (报价单 sent to Acme), gives way to a number."""
    if any(pattern.search(doc["title"]) for pattern in HARD_PATTERNS.values()) or (forbidden and forbidden.search(doc["title"])):
        prefix = doc["title"].split("-", 1)[0] if "-" in doc["title"] else "资料"
        doc["title"] = f"{prefix}-{doc['doc_id'][-6:]}"
        doc["file_name"] = safe_name(doc["title"]) + ".md"


def write_table_summary(clean: Path, visible: list[dict[str, Any]], docs: dict[str, dict[str, Any]],
                        statuses: dict[str, str]) -> int:
    """Every product row kept from every product table and quotation, once, with where it came from.

    A quotation keeps one or two lines once prices and the customer are gone; read together
    they are the company's product range."""
    entries: dict[str, dict[str, Any]] = {}
    for block in visible:
        doc = docs[block["doc_id"]]
        if block["kind"] != "row" or block["status"] == "pending_client" or block["doc_id"] not in statuses:
            continue
        cells = block["cells"]
        key = style_key(cells["style"]) if cells.get("style") else squeeze_key(cells.get("description", "") + cells.get("fabric", "") + cells.get("name", ""))
        entry = entries.setdefault(key, {"values": defaultdict(list), "sources": [], "images": [], "flagged": False})
        for role in ("style", "name", "description", "fabric", "size"):
            if cells.get(role) and cells[role] not in entry["values"][role]:
                entry["values"][role].append(cells[role])
        # Omit a sheet/group anchor when its name itself carries a quote or guard term.
        group = block['group'] if not any(p.search(block['group'] or "") for p in (*HARD_PATTERNS.values(), *ROW_PATTERNS.values())) else ""
        link = f"[[{Path(doc['file_name']).stem}{'#' + group if group else ''}|{doc['title']}]]"
        if link not in entry["sources"]:
            entry["sources"].append(link)
        entry["images"].extend(name for name in block.get("images", []) if name not in entry["images"])
        entry["flagged"] = entry["flagged"] or bool(block.get("flags"))
    if not entries:
        return 0
    tables = [d for d in statuses if docs[d]["tier"] == "T3"]
    status = "有效" if tables and all(statuses[d] == "有效" for d in tables) else "待审"
    fields = {"doc_id": "SUM-product-tables", "title": "产品表汇总", "layer": "来源层汇总", "tier": "T3", "tier_label": TIERS["T3"]["label"],
              "visibility": "internal", "uses": TIERS["T3"]["uses"] if status == "有效" else [], "status": status,
              "module": "20_产品介绍", "source_item_id": "product-tables", "generated_by": f"compile-enterprise-knowledge {SKILL_VERSION}"}
    lines = [frontmatter(fields), "", "# 产品表汇总", "",
             f"> 所有产品表和报价单里保留下来的产品行，同一款号（没有款号的按描述和面料）只列一次，共 {len(entries)} 条。",
             "> 价格、数量、客户信息已按规则删除；每行链接到原表，原表的状态就是这一行的状态。"
             + ("" if status == "有效" else "产品表还没过逐格判断，现在是“待审”，不能当已确认的产品事实用。"), "",
             "| 款号 | 品名 | 描述 | 面料 | 尺码 | 图片 | 出现在 |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for key, entry in sorted(entries.items(), key=lambda kv: (not kv[1]["values"]["style"], kv[0])):
        values = entry["values"]
        cell = lambda role: escape_cell(" / ".join(values[role][:3]) + (" 等" if len(values[role]) > 3 else ""))
        sources = "、".join(entry["sources"][:3]) + (f" 等 {len(entry['sources'])} 份" if len(entry["sources"]) > 3 else "")
        named = [name for name in entry["images"] if name in PICTURE_FILES]
        picture = f"![[{shown(named[0])}|80]]" if named else ""
        lines.append(f"| {cell('style')}{' ⚠' if entry['flagged'] else ''} | {cell('name')} | {cell('description')} | {cell('fabric')} "
                     f"| {cell('size')} | {picture} | {sources} |")
    write_text(clean / TABLE_SUMMARY, "\n".join(lines) + "\n")
    return len(entries)


def squeeze_key(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text).casefold()


def reason_label(reason: str) -> str:
    return REASON_LABELS.get(reason, reason)


def package_reconciliation(build: Path, routes: dict[str, Any], docs: dict[str, dict[str, Any]], published: dict[str, str],
                           statuses: dict[str, str], status_info: dict[str, Any]) -> list[str]:
    """Each screening category A–E: how many files, how many entered, and how far each got."""
    by_item = {d["item_id"]: d for d in docs.values() if d["doc_id"] in published}
    in_place_only = bool(routes) and all(r.get("copy_status") == "in_place" for r in routes.values())
    if in_place_only:
        labels = {"A": "A 纳入", "D": "D 待定", "E": "E 排除"}
        lines = ["## 初筛分类对照", "",
                 "按初筛分类逐类对照：原始资料里有多少、进了知识库多少、进来以后到了哪一步、没进的原因。每次构建自动更新。", "",
                 "| 初筛类别 | 原始资料 | 入库 | 入库后状态 | 图片页待识别 | 暂缓 | 不入库 |", "| --- | ---: | ---: | --- | --- | --- | --- |"]
    else:
        labels = DECISION_LABELS
        lines = ["## 初筛包处理对照", "",
                 "按初筛分类逐类对照：包里有多少、进了知识库多少、进来以后到了哪一步、没进的原因。每次构建自动更新。", "",
                 "| 初筛类别 | 包内 | 入库 | 入库后状态 | 图片页待识别 | 暂缓 | 不入库 |", "| --- | ---: | ---: | --- | --- | --- | --- |"]
    for code, label in labels.items():
        members = {item: r for item, r in routes.items() if (r.get("decision") or "") == code}
        if not members:
            continue
        entered = [by_item[item] for item in members if item in by_item]
        if code == "C":
            points = [d for d in docs.values() if d.get("origin") == "points" and d["doc_id"] in published]
            entered_count = f"{sum(1 for r in members.values() if r['route'] == 'points')} 份→汇总成 {len(points)} 份《业务要点》"
            state = "、".join(f"{s} {n}" for s, n in Counter(statuses[d["doc_id"]] for d in points).most_common())
        else:
            entered_count = str(len(entered))
            state = "、".join(f"{s} {n}" for s, n in Counter(statuses[d["doc_id"]] for d in entered).most_common())
            media = Counter(r["reason"] for r in members.values() if r["route"] == "media")
            if media.get("media_kept"):
                entered_count += f"，另有素材 {media['media_kept']} 个"
            if media.get("media_awaiting_client"):
                state = "、".join(p for p in (state, f"素材待客户确认 {media['media_awaiting_client']}") if p)
        waiting = [(d, remaining_ocr_pages(build, d["item_id"], status_info.get(d["item_id"], {}).get("ocr_pages") or [])) for d in entered]
        waiting = [(d, pages) for d, pages in waiting if pages]
        ocr = f"{len(waiting)} 份共 {sum(len(p) for _, p in waiting)} 页" if waiting else ""
        held = Counter(reason_label(r["reason"]) for r in members.values() if r["route"] == "hold")
        skipped = Counter(reason_label(r["reason"]) for r in members.values() if r["route"] == "skip")
        summary = lambda counts: (f"{sum(counts.values())}（" + "、".join(f"{k} {v}" for k, v in counts.most_common()) + "）") if counts else ""
        lines.append(f"| {label} | {len(members)} | {entered_count} | {state} | {ocr} | {summary(held)} | {summary(skipped)} |")
    if in_place_only:
        e_reasons = Counter(r.get("screen_reason") or "excluded" for r in routes.values() if (r.get("decision") or "") == "E")
        if e_reasons:
            lines.extend(["", "### E 类排除原因汇总", "", "| 原因代码 | 份数 |", "| --- | ---: |"])
            lines.extend(f"| `{code}` | {n} |" for code, n in e_reasons.most_common())
        archive_reasons = Counter(r.get("screen_reason") or "archive" for r in routes.values()
                                  if r.get("asset_kind") == "archive")
        if archive_reasons:
            lines.extend(["", "### 压缩包处理汇总", "", "| 处理结果 | 份数 |", "| --- | ---: |"])
            lines.extend(f"| `{code}` | {n} |" for code, n in archive_reasons.most_common())
    lines.extend(["", "“待审”是产品表和邮件要点，过了逐格判断或人工核对才算有效；“待客户确认”要等客户回复；"
                  "图片页待识别要走 MinerU，用不了时用 AI 读图。", ""])
    return lines


def write_register(build: Path, routes: dict[str, Any], docs: dict[str, dict[str, Any]], published: dict[str, str],
                   statuses: dict[str, str], status_info: dict[str, Any], issues: dict[str, list[str]],
                   counts: dict[str, Counter] | None = None, originals: dict[str, str] | None = None) -> None:
    """One row per document that entered; excluded material is only counted, never listed by name."""
    counts = counts or {"kept": Counter(), "removed": Counter()}
    columns = ["资料ID", "知识库名字", "来源类型", "原始位置", "格式", "SHA-256", "可检索状态", "页数", "待识别页",
               "规则删掉", "处理去向", "来源级别", "关联事项"]
    lines = ["# 源资料与可检索性台账", "", f"- 净化原文目录：`{SOURCE_ROOT}`", "- 机器索引：`02_源资料/knowledge-index.sqlite`",
             "- 说明：原文件留在初筛包或客户官网；这里登记每份资料的身份、能否检索、提取到什么程度和去向。",
             f"- 原文件名：知识库里只用改过的名字。原名和在初筛包里的位置见初筛包的 `{NAME_MAP_PAGE}`，按“知识库名字”一列查。", "",
             *package_reconciliation(build, routes, docs, published, statuses, status_info),
             "## 已入库资料", "",
             "“待识别页”是没有文字层、MinerU 和 AI 读图都还没读过的页；“规则删掉”是按价格、客户信息等规则删掉的段落数和占比。", "",
             "| " + " | ".join(columns) + " |", "|" + " --- |" * len(columns)]
    for doc_id, path in sorted(published.items(), key=lambda kv: kv[1]):
        doc = docs[doc_id]
        info = status_info.get(doc["item_id"], {})
        origin = doc.get("package_path") or ""
        waiting = remaining_ocr_pages(build, doc["item_id"], info.get("ocr_pages") or [])
        state = "全文文字可搜索" if doc.get("origin") == "website" else SEARCH_STATE.get(info.get("status"), "全文文字可搜索")
        if waiting and state == "全文文字可搜索":
            state = "部分内容可搜索"
        kept, removed = counts["kept"].get(doc_id, 0), counts["removed"].get(doc_id, 0)
        share = f"{removed} 段（{removed * 100 // (kept + removed)}%）" if removed else "0"
        pages = f"第 {'、'.join(map(str, waiting[:8]))}{' 等' if len(waiting) > 8 else ''} 页（共 {len(waiting)} 页）" if waiting else ""
        place = origin if origin.startswith("http") else (f"[打开原件]({(originals or {})[doc_id]})" if doc_id in (originals or {})
                                                          else f"初筛包 `{origin}`" if doc.get("origin") == "points" and origin
                                                          else f"初筛包 `{doc.get('package_name') or ''}`（见对照表）")
        file_format = "jsonl" if doc.get("origin") == "points" else Path(doc.get("original_name") or "").suffix.lstrip(".")
        if not file_format and origin.startswith("http"):
            file_format = "网页"
        row = [doc["doc_id"], f"[[{Path(doc['file_name']).stem}]]", doc.get("source_label", ""), place,
               file_format, doc["source_sha256"][:12], state, str(info.get("pages") or ""), pages, share,
               statuses.get(doc_id, ""), doc["tier"], "、".join(issues.get(doc["item_id"], []))]
        lines.append("| " + " | ".join(escape_cell(c) for c in row) + " |")
    held = [(item, r) for item, r in routes.items() if r["route"] == "hold"]
    lines.extend(["", "## 暂缓的资料", "", "原名见初筛包的对照表，按资料编号查。", "", "| 资料编号 | 类别 | 原因 |", "| --- | --- | --- |"])
    lines.extend(f"| `{item}` | {r.get('decision') or ''} | {reason_label(r['reason'])} |" for item, r in held)
    skipped = Counter(reason_label(r["reason"]) for r in routes.values() if r["route"] == "skip")
    lines.extend(["", "## 不入库的资料（只计数）", "", "| 原因 | 数量 |", "| --- | ---: |"])
    lines.extend(f"| {reason} | {count} |" for reason, count in skipped.most_common())
    write_text(build / "vault" / REGISTER, "\n".join(lines) + "\n")


def page_check_notes(build: Path, gov: dict[str, Any],
                     excluded_locations: set[str] | None = None) -> dict[str, dict[str, list[str]]]:
    """item -> page heading -> notes from looking at the page next to its extracted text."""
    path = build / "page-check" / "results.json"
    notes: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for key, result in (load_json(path).items() if path.is_file() else []):
        if key in (excluded_locations or ()):
            continue
        page = notes[result["item_id"]][check_group(result)]
        if result.get("dimension_drawing") and result.get("non_drawing_review"):
            supplemental = result["non_drawing_review"]
            if supplemental.get("text_errors"):
                page.append("⚠ 同页参数表的旧人工核对记录（与尺寸图分开，尚待核对）：" + supplemental["text_errors"])
            if supplemental.get("structured"):
                page.append("⚠ 同页表格的旧人工整理稿（与平台正文分开，待核对）：\n\n" + supplemental["structured"])
        if result.get("text_errors"):
            page.append(f"⚠ 看图核对：提取的文字和原图不一致，以原图为准（{result['text_errors']}）{gov['anm_ids'].get('text_errors', '')}")
            if any(platform in result.get("draft", []) for platform in ("MinerU 识别", "Reducto 识别")):
                page.append("以上为保留的人工核对记录；未据此改写平台正文。记录中的“已恢复”“现按原图”等表述指人工整理稿，不能理解为平台正文已校正。")
        if result.get("unclear"):
            detail = f"{result['pairing']}。" if result.get("pairing") else ""
            key = f"{result['item_id']}|{result['unit']} {result['page']}"
            reference = gov.get("pairing_refs", {}).get(key)
            note = f"待客户确认（{reference}）" if reference else "仅供内部核对"
            page.append(f"⚠ 看图核对：{detail}原件上看不出款号和产品的对应或特征归属不清，不自行配对。{note}")
        elif result.get("pairing"):
            page.append(f"看图核对：{result['pairing']}")
        if result.get("structured"):
            order = {"流程图": "按图上箭头的顺序", "时间轴": "按时间先后"}.get(result["structure"], "按图上的排法")
            page.append(f"⚠ 看图整理（{result['structure']}，{order}；AI 整理，只用了图上的字，待核对；与平台正文分开，未替换平台结果）：\n\n{result['structured']}")
    return notes


def write_plan_page(build: Path, routes: dict[str, Any], docs: dict[str, dict[str, Any]], published: dict[str, str],
                    statuses: dict[str, str], originals: dict[str, str], config: dict[str, Any], status_info: dict[str, Any]) -> list[str]:
    return render_plan_page(build, routes, docs, published, statuses, originals, config, status_info, reason_label)


def _record_owner_map(routes: dict[str, Any]) -> dict[str, Path]:
    """Redirect alias/name-map writes for any embedded package inside a screen record's read-only roots."""
    owners: dict[str, Path] = {}
    pkgs = {Path(r["package"]) for r in routes.values() if r.get("package")}
    for pkg in pkgs:
        if not is_screen_record(pkg):
            continue
        roots = [os.path.normcase(os.path.normpath(r)).rstrip("\\/") for r in (load_json(pkg / SCREEN_SETTINGS).get("roots") or {}).values()]
        for other in pkgs:
            if other == pkg:
                continue
            norm = os.path.normcase(os.path.normpath(str(other))).rstrip("\\/")
            if any(norm == rt or norm.startswith(rt + os.sep) for rt in roots):
                owners[norm] = pkg
    return owners


def _audit_target(package: str, owners: dict[str, Path]) -> Path:
    norm = os.path.normcase(os.path.normpath(package)).rstrip("\\/")
    return owners.get(norm, Path(package))


def make_aliases(routes: dict[str, Any], docs: dict[str, dict[str, Any]], order: list[str], read_only: bool = False,
                 alias_roots: list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """doc_id -> link that opens the original file, under a name without the customer in it.

    Each original gets a second name in the package, 审计记录/按知识库名字/<knowledge-base name>,
    as a hard link: the same file, no copy, no extra space. A link in the vault can then open
    the original with one click while the vault never prints the original name. Where a hard
    link cannot be made (another drive, a network share), the document has no link and the
    name map is the way."""
    owners = _record_owner_map(routes)
    links: dict[str, str] = {}
    for doc_id in order:
        doc = docs[doc_id]
        link = alias_link(routes.get(doc["item_id"], {}), Path(doc["file_name"]).stem, read_only, alias_roots, owners)
        if link:
            links[doc_id] = link
    return links


def alias_link(route: dict[str, Any], stem: str, read_only: bool = False,
               alias_roots: list[str] | tuple[str, ...] = (), owners: dict[str, Path] | None = None) -> str:
    """The original's second name, <stem><its suffix>, in the package's alias folder; "" when none can be made."""
    source = route_file(route)
    if not route.get("package") or source is None:
        return ""
    alias_pkg = _audit_target(route["package"], owners or {})
    alias = alias_pkg / ALIAS_FOLDER / f"{stem}{source.suffix}"
    is_legacy = source.suffix.casefold() in {".xls", ".doc", ".ppt"}
    try:
        if read_only:
            # A copied read-only package may have no aliases of its own. Explicit
            # old alias folders can supply the same sanitized name, but only when
            # its bytes match this route's source hash, including legacy formats.
            expected = route.get("source_hash") or sha256_file(source)
            for candidate in [alias, *(Path(root) / alias.name for root in alias_roots)]:
                if candidate.is_file() and sha256_file(candidate) == expected:
                    return path_uri(candidate)
            return ""
        if alias.exists() and not is_legacy and not alias.samefile(source):
            if alias.stat().st_size != source.stat().st_size or sha256_file(alias) != sha256_file(source):
                alias.unlink()  # The name now belongs to another file, or the original was replaced.
        if not alias.exists():
            alias.parent.mkdir(parents=True, exist_ok=True)
            if is_legacy:
                # Excel/Word mutates legacy .xls/.doc headers on open; copy so viewing never alters source_hash.
                shutil.copy2(source, alias)
            else:
                try:
                    os.link(source, alias)
                except OSError:
                    # SMB shares or restricted mounts may reject hard links; fall back to a copy so 打开原件 still works.
                    shutil.copy2(source, alias)
        return path_uri(alias)
    except OSError:
        return ""


def twin_links(routes: dict[str, Any], docs: dict[str, dict[str, Any]], order: list[str], read_only: bool = False,
               alias_roots: list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """doc_id -> link to the PDF of the same document ("" when the PDF has no alias), for pages kept from Word or PowerPoint."""
    page_of = {docs[d]["item_id"]: d for d in order}
    twins: dict[str, str] = {}
    for route in routes.values():
        doc_id = page_of.get(route.get("same_as") or "")
        if route.get("reason") == "other_format" and doc_id:
            # The PDF's alias takes the page's name, so the two originals sort side by side.
            twins[doc_id] = alias_link(route, Path(docs[doc_id]["file_name"]).stem, read_only, alias_roots)
    return twins


def write_name_maps(routes: dict[str, Any], docs: dict[str, dict[str, Any]], published: dict[str, str],
                    statuses: dict[str, str], same_content: dict[str, str]) -> None:
    """Write, into each package's audit folder, which knowledge-base name each file got.

    The vault only uses the new names, because original names often name a customer.
    This map is the one place that pairs them, kept with the originals it points to."""
    by_item = {d["item_id"]: d for d in docs.values() if d["doc_id"] in published}
    points = next((d for d in docs.values() if d.get("origin") == "points" and d["doc_id"] in published), None)
    owners = _record_owner_map(routes)
    per_package: dict[str, list[list[str]]] = defaultdict(list)
    excluded: Counter = Counter()
    for item_id, route in sorted(routes.items(), key=lambda kv: (kv[1].get("decision") or "", kv[1].get("path") or "")):
        package = route.get("package")
        if not package:
            continue  # Website pages have no file in a package.
        target_pkg = str(_audit_target(package, owners))
        if route.get("decision") == "E":
            excluded[target_pkg] += 1
            continue
        doc = by_item.get(item_id) or (by_item.get(same_content[item_id]) if item_id in same_content else None)
        if route["route"] == "points" and points:
            doc, fate = points, "汇总进业务要点"
        elif route.get("fate"):
            fate = route["fate"]
        elif item_id in same_content and doc:
            fate = "内容和另一份相同，只发布了一份"
        elif route.get("reason") == "other_format" and by_item.get(route.get("same_as") or ""):
            doc = by_item[route["same_as"]]
            fate = f"同一份资料的另一种格式，已用 {Path(routes[route['same_as']].get('path') or '').suffix or '原格式'} 版入库"
        elif doc:
            fate = f"已入库，{statuses[doc['doc_id']]}"
        else:
            fate = f"{'暂缓' if route['route'] == 'hold' else '不入库'}：{reason_label(route['reason'])}"
        per_package[target_pkg].append([
            Path(doc["file_name"]).stem if doc else "", f"{SOURCE_ROOT}/{published[doc['doc_id']]}" if doc else "",
            (route.get("source_relpath") if route.get("file_root") else route.get("path")) or "",
            route.get("decision") or "", fate, item_id])
    columns = ["知识库名字", "知识库位置", "初筛包里的位置（原名）", "初筛类别", "去向", "资料编号"]
    for package, rows in per_package.items():
        root = Path(package)
        if not (root / "审计记录").is_dir():
            continue
        lines = ["# 知识库文件对照", "",
                 "知识库（Obsidian）里只用改过的名字，比如“产品画册-2027TAPESTRY产品系列”“报价单-0a663a2b”，因为原文件名里常有客户的买家名。"
                 "这张表把两边对上：按“知识库名字”找到初筛包里的原文件，或者按原文件名找到它在知识库里叫什么。", "",
                 "- 由 compile-enterprise-knowledge 每次建库时自动更新，不要手改；改了下次会被覆盖。",
                 "- 重建、更新知识库，或者给客户看原文件时，先读这张表。名字两边不一样是正常的，不算错误。",
                 "- 这张表只放在初筛包里，不放进知识库。",
                 f"- E 类（排除）的 {excluded[package]} 份不进知识库，没有列出。" if excluded[package] else "", "",
                 "| " + " | ".join(columns) + " |", "|" + " --- |" * len(columns)]
        lines.extend("| " + " | ".join(escape_cell(cell) for cell in row) + " |" for row in rows)
        write_text(root / NAME_MAP_PAGE, "\n".join(line for line in lines) + "\n")
        with (root / NAME_MAP_CSV).open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(columns)
            writer.writerows(rows)


def write_exports(build: Path, visible: list[dict[str, Any]], docs: dict[str, dict[str, Any]], styles: list[dict[str, Any]],
                  statuses: dict[str, str]) -> None:
    exports = build / "exports"
    records = []
    for block in visible:
        doc = docs[block["doc_id"]]
        status = "待客户确认" if block["status"] == "pending_client" else statuses[doc["doc_id"]]
        public = TIERS[doc["tier"]]["visibility"] == "public" and status == "有效" and not block.get("flags")
        records.append({"block_id": block["block_id"], "doc_id": doc["doc_id"], "title": doc["title"], "module": doc["module"],
                        "tier": doc["tier"], "status": status, "visibility": "public" if public else "internal",
                        "flags": [f["type"] for f in block.get("flags", [])], "section": block["group"],
                        "locator": "" if doc["tier"] == "T3" else block["locator"], "text": block["text"]})
    write_jsonl(exports / "blocks-all.jsonl", records)
    write_jsonl(exports / "blocks-public.jsonl", [r for r in records if r["visibility"] == "public"])
    with (exports / "product-master.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["款号", "品名", "描述", "面料", "尺码", "面料说法不一致", "来源数", "图片"])
        for entry in styles:
            writer.writerow([entry["style"]] + [" / ".join(entry["values"][r]) for r in ("name", "description", "fabric", "size")]
                            + ["是" if entry["conflict"] else "", len(entry["sources"]), " ".join(PICTURE_FILES[i] for i in entry["images"] if i in PICTURE_FILES)])


def is_sensitive_removal(block: dict[str, Any]) -> bool:
    """Whether a removed block hides sensitive page content (and thus must withhold the page picture)."""
    if block.get("status") != "removed":
        return False
    # Discarding AI-generated Reducto figure descriptions via drop_blocks does not remove sensitive page content.
    if block.get("figure_description") and block.get("hold_reasons") == ["reviewer_dropped"] and not block.get("reviewed_removal"):
        return False
    return True


def attach_customer_review_ids(blocks: list[dict[str, Any]], docs: dict[str, dict[str, Any]],
                              cus_ids: dict[str, str]) -> int:
    """Persist the CUS ID used by source rendering on pending blocks with a document-level hold."""
    attached = 0
    for block in blocks:
        if block.get("status") != "pending_client" or block.get("client_hold_ids"):
            continue
        doc = docs.get(block.get("doc_id", ""))
        hold = block.get("client_hold", "")
        if not doc or not hold:
            continue
        whole_file = hold.startswith("整份文件") or hold == "官网客户案例页"
        location = "" if whole_file else hold
        answer_id = cus_ids.get(f"{doc['item_id']}:{location}")
        if answer_id:
            block["client_hold_ids"] = [answer_id]
            attached += 1
    return attached


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Render the source layer, ledgers, register, and exports.")
    parser.add_argument("--out", required=True, help="Run directory")
    parser.add_argument("--config", help="kb-config.json")
    parser.add_argument("--tiers", default="T1,T2,T4", help="Tiers that count as valid; the others are published as 待审")
    parser.add_argument("--skip-t3-gate", action="store_true", help="Tests only: treat T3 as reviewed")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not run_lock(Path(args.out).resolve(), "render_kb.py"):
        return 3
    run = Path(args.out).resolve()
    build, clean = run / BUILD_DIRECTORY, run / CLEAN_DIRECTORY
    config = load_config(Path(args.config) if args.config else None)
    passed, reason = t3_gate(run)
    effective = set(args.tiers.split(","))
    if "T3" in effective and not (passed or args.skip_t3_gate):
        effective.discard("T3")  # Still published, as 待审, until the review gate passes.
    for directory in (clean, build / "vault"):
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)

    routes = load_json(build / "routes.json")
    docs = {doc["doc_id"]: doc for doc in load_jsonl(build / "docs.jsonl")}
    decisions_path = build / "review-decisions.json"
    decisions = load_json(decisions_path) if decisions_path.is_file() else {}
    waiting_d = set(unapproved_d(routes, decisions, build=build))
    for doc in docs.values():
        doc["d_unapproved"] = doc["item_id"] in waiting_d
        route = routes.get(doc["item_id"], {})
        doc["d_by"] = {"kept_internally": "internal", "awaiting_client": "pending_client"}.get(route.get("reason"), "client")
        doc["shared_industry_kb"] = is_shared_industry_kb(
            doc.get("original_name") or route.get("display_name") or doc.get("title") or "",
            str(route.get("screen_reason") or ""),
        )
    drop_blocks = set(decisions.get("drop_blocks", []))
    blocks = load_jsonl(build / "blocks.jsonl")
    blocks_changed = False
    for block in blocks:
        if (block["block_id"] in drop_blocks or block.get("part_of") in drop_blocks) and not block.get("reviewed_removal"):
            if block["status"] in VISIBLE:
                block["status"], block["hold_reasons"] = "removed", ["reviewer_dropped"]
                blocks_changed = True
        elif block["status"] == "removed" and block.get("hold_reasons") == ["reviewer_dropped"] and not block.get("reviewed_removal"):
            block["status"] = "pending_client" if block.get("client_hold") else ("flagged" if block.get("flags") else "kept")
            block["hold_reasons"] = []
            blocks_changed = True
    if blocks_changed:
        write_jsonl(build / "blocks.jsonl", blocks)
    by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for block in blocks:
        if block["status"] in VISIBLE:
            by_doc[block["doc_id"]].append(block)

    # The names the guard learned (customers, denied words): no title, so no file name, may carry one.
    guard_terms = load_json(build / "guard-terms.json") if (build / "guard-terms.json").is_file() else {}
    title_terms = compile_terms(guard_terms.get("hard", []) + guard_terms.get("soft", []))
    # Saved-again copies differ in bytes but say the same thing; publish one.
    same_content, fingerprints, names_seen = {}, {}, Counter()
    order = []
    for doc_id, doc in docs.items():
        members = by_doc.get(doc_id, [])
        if not members:
            continue
        neutral_title(doc, title_terms)
        fingerprint = hash(tuple(sorted(b["text"] for b in members)))
        if fingerprint in fingerprints:
            same_content[doc["item_id"]] = docs[fingerprints[fingerprint]]["item_id"]
            continue
        fingerprints[fingerprint] = doc_id
        name_key = (doc["folder"].casefold(), doc["file_name"].casefold())
        names_seen[name_key] += 1
        if names_seen[name_key] > 1:
            doc["file_name"] = f"{Path(doc['file_name']).stem}_{doc_id[-6:]}.md"
        order.append(doc_id)

    visible = [b for doc_id in order for b in by_doc[doc_id]]
    published_ids = set(order)
    for doc_id, doc in docs.items():
        # Ledgers then name it instead of linking a page that is not there.
        doc["unpublished"] = "" if doc_id in published_ids else (
            "和另一份内容相同，只发布了一份" if doc["item_id"] in same_content else "全部内容按规则删除，没有入库")
    styles = product_master([b for b in visible if b["status"] != "pending_client"], docs)
    # The record extract_blocks merged from every --extract-status, whichever folder the text came from.
    status_path = build / "extract-status.json"
    status_info = load_json(status_path)["items"] if status_path.is_file() else {}
    # Ledgers name a file by its knowledge-base name, or by its number when it has none;
    # the original name, often a customer's, stays in the package's name map.
    by_name = {}
    for item_id, route in routes.items():
        doc = next((docs[d] for d in order if docs[d]["item_id"] == item_id), None)
        by_name.setdefault(route.get("display_name") or "", doc["title"] if doc else f"资料编号 {item_id}")
    gov = build_governance(config.get("project_id", "P-000"), build, routes, docs, blocks, styles,
                           load_json(build / "sheet-report.json"), load_jsonl(build / "review-queue.jsonl"),
                           status_info, (passed or args.skip_t3_gate, reason), progress_of(run), effective,
                           show=lambda name: by_name.get(name, "（原名见初筛包对照表）"),
                           own_domains={d.casefold() for d in config.get("own_domains", [])},
                           own_contacts=config.get("own_contacts", []),
                           client_confirmation=config.get("client_confirmation"),
                           media_groups=config.get("media_groups"),
                           similar_reviewed=config.get("similar_docs_reviewed"))
    if attach_customer_review_ids(blocks, docs, gov["cus_ids"]):
        write_jsonl(build / "blocks.jsonl", blocks)
    cleanup_record(build, blocks, docs)
    issues: dict[str, list[str]] = defaultdict(list)
    for item_key, record_id in gov["cus_items"].items():
        if record_id not in issues[item_key.split(":")[0]]:
            issues[item_key.split(":")[0]].append(record_id)
    ensure_dimension_previews(build, routes, status_info)
    checks = page_check_notes(build, gov, set((config.get("client_confirmation") or {}).get("excluded_locations", [])))
    published, statuses = {}, {}
    # A page picture shows the whole page, so pages where sensitive content was removed do not get one.
    unsafe = {(b["doc_id"], b["group"]) for b in blocks if is_sensitive_removal(b) or b.get("internal_only")}
    package_read_only = bool(config.get("package_read_only"))
    if package_read_only:
        print("⚠ 当前配置开启了 package_read_only: true，本地文档不会新建“打开原件”链接；如非刻意要求初筛包只读，请删掉该项。", file=sys.stderr)
    alias_roots = config.get("original_alias_roots", [])
    originals = make_aliases(routes, docs, order, package_read_only, alias_roots)
    twins = twin_links(routes, docs, order, package_read_only, alias_roots)
    # Pictures are named before pages are written, so every page links the same name.
    terms = load_json(build / "guard-terms.json") if (build / "guard-terms.json").is_file() else {}
    forbidden = compile_terms(terms.get("hard", []) + terms.get("soft", []))
    picture_status = {doc_id: doc_status(docs[doc_id], by_doc[doc_id], effective) for doc_id in order}
    held = {(b["doc_id"], b["locator"]) for b in blocks
            if b["status"] in {"removed", "pending_client"} or b.get("internal_only")}
    # Which product or solution each picture and video belongs to, by its folder names.
    media = load_media(build)
    products = product_catalog(config, media, {d: docs[d] for d in order}, forbidden)
    match_product = Matcher(products)
    places = place_media(media, match_product)
    pictures_named = build_pictures(build, config, docs, by_doc, order, picture_status, unsafe, status_info, forbidden,
                                    MAX_STYLE_IMAGES, held, places, match=match_product, products=products)
    PICTURE_FILES.clear()
    PICTURE_FILES.update({picture_id: Path(entry["file"]).name for picture_id, entry in pictures_named.items()})
    for entry in load_media(build):
        # Material kept by folder has no page; the name map says where it went instead.
        route = routes.get(entry["item_id"])
        if not route:
            continue
        if entry.get("drawing") and entry.get("id") in pictures_named:
            route["fate"] = f"图纸，按素材处理，每页一张图：90_素材/{pictures_named[entry['id']]['file']} 等"
        elif entry.get("id") in pictures_named:
            route["fate"] = f"进素材库：90_素材/{pictures_named[entry['id']]['file']}"
        elif entry["status"] == "media_awaiting_client":
            route["fate"] = "整个文件夹待客户确认，回复前不进素材库"
        elif entry["status"] == "drawing_unrendered":
            route["fate"] = "图纸，按素材处理；没能转成图片，原件留在初筛包"
        elif entry["kind"] == "image" and Path(entry.get("relpath") or "").name.casefold() in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            route["fate"] = "图片素材已收录，原件见原位置，建站页及素材索引有链接"
        elif entry["kind"] == "image" and Path(entry.get("relpath") or "").suffix.casefold() not in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
            suffix = Path(entry.get("relpath") or "").suffix or "这种格式"
            route["fate"] = f"{suffix} 设计稿或特殊格式图片，已确认可用，知识库里显示不了，原件留在初筛包，素材索引里逐个列出"
        elif entry["kind"] == "image":
            route["fate"] = "大文件，见原位置，已确认可用，素材索引里逐个列出"
        else:
            route["fate"] = "视频或音频，已确认可用，原件留在初筛包，内容待转写"
    for doc_id in order:
        doc, members = docs[doc_id], by_doc[doc_id]
        status = doc_status(doc, members, effective)
        active = {answer_id for block in members for answer_id in block.get("client_hold_ids", [])}
        links = sorted(set(issues.get(doc["item_id"], [])) | active | {gov["anm_ids"][f["type"]] for b in members for f in b.get("flags", []) if f["type"] in gov["anm_ids"]})
        method = method_of(doc_type(doc), load_decisions(build), doc["item_id"])
        done = False
        if method in {"mineru", "reducto"}:
            platform = "MinerU" if method == "mineru" else "Reducto"
            record_path = build / f"{method}-units" / f"{doc['item_id']}.json"
            record = load_json(record_path) if record_path.is_file() else {}
            done = record.get("source") == method and record.get("source_hash") == doc.get("source_sha256")
        # Column layout describes the native PDF layer, not a platform's page reading.
        layout = "" if done else status_info.get(doc["item_id"], {}).get("layout", "")
        card = source_card(doc, status, links, layout, originals.get(doc_id, ""), twins.get(doc_id))
        if method in {"mineru", "reducto"}:
            card.append(f"> - 指定解析平台：{platform}；" + ("已取得平台提取稿；有非空整页结果的页，正文整页使用平台识别结果，不并入同页 PDF 原生文字层。" if done else "尚未取得匹配本版原件的平台提取稿。"))
        info = status_info.get(doc["item_id"], {})
        pictures = {page_group(info, page): name for page, name in info.get("page_images", {}).items()
                    if name in PICTURE_FILES}
        doc_removed_groups = {group for d_id, group in unsafe if d_id == doc_id and group in {page_group(info, p) for p in info.get("page_images", {})}}
        write_text(clean / doc_path(doc), render_doc(doc, members, status, card, gov["anm_ids"], gov["cus_items"], pictures,
                                                     checks.get(doc["item_id"], {}), doc_removed_groups))
        published[doc_id], statuses[doc_id] = doc_path(doc), status

    write_table_summary(clean, visible, docs, statuses)
    write_platform_comparison(run, build, docs, config, originals)
    # Only when asked for ("site_view": {"enabled": true}). It also helps while only part is
    # extracted: it shows what is there and what still waits.
    if site_view_enabled(config):
        write_site(build, config, routes, docs, order, statuses, originals, media, pictures_named, forbidden, escape_cell)
    else:
        (build / "site-view.json").unlink(missing_ok=True)
    counts = {"kept": Counter(b["doc_id"] for b in visible), "removed": Counter(b["doc_id"] for b in blocks if b["status"] == "removed")}
    write_register(build, routes, docs, published, statuses, status_info, issues, counts, originals)
    if not package_read_only:
        write_name_maps(routes, docs, published, statuses, same_content)
    write_json(build / "samples-waiting.json", write_plan_page(build, routes, docs, published, statuses, originals, config, status_info))
    write_picture_index(build, pictures_named, docs, escape_cell, forbidden, places)
    write_exports(build, visible, docs, styles, statuses)
    write_jsonl(build / "docs.jsonl", docs.values())
    write_json(build / "published.json", published)
    write_json(build / "statuses.json", statuses)
    from refresh_navigation import normalize_build
    normalize_build(run)
    write_json(build / "governance-summary.json", gov["counts"])
    kept_counts = Counter(b["doc_id"] for b in visible)
    removed = Counter(b["doc_id"] for b in blocks if b["status"] == "removed")
    with (build / "coverage.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["item_id", "文件", "去向", "原因", "入库段数", "删除段数", "入库文件"])
        by_item = {d["item_id"]: d for d in docs.values()}
        for item_id, route in routes.items():
            doc = by_item.get(item_id)
            writer.writerow([item_id, route["display_name"], route["route"],
                             f"same_content_as:{same_content[item_id]}" if item_id in same_content else route["reason"],
                             kept_counts.get(doc["doc_id"], 0) if doc else 0, removed.get(doc["doc_id"], 0) if doc else 0,
                             published.get(doc["doc_id"], "") if doc else ""])
    print(json.dumps({"documents": len(published), "status": dict(Counter(statuses.values())), "blocks": len(visible),
                      "flagged": sum(1 for b in visible if b.get("flags")), "styles": len(styles), "ledgers": gov["counts"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
