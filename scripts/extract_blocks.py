#!/usr/bin/env python3
"""Decide what enters the knowledge base and turn it into source-located blocks.

Nothing here rewrites content. Text is carried over as extracted, and spreadsheets
keep only columns that are recognised as product fields, so a column nobody
recognised is dropped rather than published.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import unicodedata
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from xml.etree import ElementTree as ET

from fetch_website import is_listing_page, module_for as web_module, page_kind as web_kind
from extract_package_text import markdown_table
from routing import (
    AUDIO_FILES,
    COMPANY_DOC,
    COMPANY_NAME,
    DESIGN_FILES,
    DOC_CATEGORIES,
    DRAWING_MAX_PAGES,
    DRAWING_NAME,
    DRAWING_PAGES,
    DRAWING_PREVIEW_EDGE,
    EXCLUDED_COPY_STATUS,
    FOLDERS,
    GENERIC_STEM,
    IMAGE_TYPES,
    NOT_DRAWING,
    OPERATIONS_TYPES,
    PDF_FOLDER,
    PICTURE_FILES,
    PRODUCT_FOLDER,
    SOURCE_FORMATS,
    THIRD_PARTY_TYPES,
    TITLE_NOISE,
    VIDEO_FILES,
    WEBSITE_FOLDER,
    ask_client_route,
    clean_name,
    collect_media,
    configured_route,
    doc_category,
    drawing_kind,
    drawing_pictures,
    extension_of,
    format_pairs,
    is_catalog,
    media_kind,
    module_for,
    other_formats,
    package_title,
    route_asset,
    video_cover,
)
from sheet_layout import CELL_REF, fill_merges, lay_out
from office import convert_office
from collections import Counter, defaultdict
from kb_common import (
    RESOURCE_LABELS,
    BUILD_DIRECTORY,
    MANIFEST_NAME,
    MODULES,
    POINTS_NAME,
    ROLE_ORDER,
    SCREEN_CSV,
    TIERS,
    TRIAGE_NAME,
    asset_file,
    canonical_path,
    file_extension,
    is_package,
    load_config,
    load_json,
    load_jsonl,
    load_package,
    load_units,
    long_path,
    normalize_file_decisions,
    unit_dirs,
    sha256_file,
    normalize_space,
    preferred_page_units,
    reducto_figure_units,
    run_lock,
    suppress_drawing_dimensions,
    safe_name,
    short_hash,
    source_stem,
    write_json,
    write_jsonl,
)


SPREADSHEET = {".xlsx", ".xls", ".csv", ".tsv"}
THIRD_PARTY_TYPES = {"competitor"}
OPERATIONS_TYPES = {"seo_ops"}
EXCLUDED_COPY_STATUS = {"not_copied_restricted", "withheld_by_client", "copy_failed", "missing_decision"}

CELL = re.compile(r"(?:^|(?<=\n)|(?<=; ))([A-Z]{1,3})(\d+)=")
LOCATOR = re.compile(
    r"^(?:(?P<sheet>[^!]+)!)?(?:"
    r"(?P<col1>[A-Z]{1,3}):(?P<col2>[A-Z]{1,3})"
    r"|第\s*(?P<row1>\d+)\s*[–\-~至]\s*(?P<row2>\d+)\s*行"
    r"|(?P<cell1>[A-Z]{1,3})(?P<cellrow1>\d+)(?::(?P<cell2>[A-Z]{1,3})(?P<cellrow2>\d+))?"
    r")"
)
SHEET_UNIT = re.compile(r"^sheet (?P<name>.+) \((?P<state>[^)]+)\)$")
HEADING = re.compile(r"^(?:第[一二三四五六七八九十\d]+[章节部分]|[一二三四五六七八九十]+[、.]|\d+(?:\.\d+)*[、.])")
SENTENCE_PUNCT = re.compile(r"[，。！？；]")


def is_word_heading(line: str) -> bool:
    if len(line) > 40 or SENTENCE_PUNCT.search(line) or not HEADING.match(line):
        return False
    if re.match(r"^\d+(?:\.\d+)+", line) and len(line) > 18:
        return False
    return True
PAGE_RANGE = re.compile(r"第\s*(\d+)(?:\s*[–\-~至]\s*(\d+))?\s*页")

# Order matters: "面料报价" must count as a price before it can count as fabric.
DENY_HEADER = re.compile(
    r"(?i)price|cost|usd|rmb|fob|cif|exw|qty|quantity|moq|amount|total|金额|价|数量|起订|"
    r"备注|remark|note|comment|customer|client|buyer|客户|date|日期|业务|sales|supplier|vendor|"
    r"供应商|factory|工厂|target|payment|delivery|交期|lead\s*time|sample|样品|序号|^no\.?$|^s/?n$|"
    r"公司|company|联系|contact|country|国家|邮箱|e-?mail|背调|人民币|含税|时间|"
    r"包装|packing|外箱|carton|\bctn\b|单位|\bunit\b|"
    r"基准|对标|竞品|竞争对手|competitor|benchmark|reference\s*model|参考型号|替代型号|cross\s*ref|"
    r"厂家型号|原厂型号|manufacturer\s*model|次高型号|规格书|datasheet|page\s*url"
)
CUSTOMER_HEADER = re.compile(r"(?i)customer|client|buyer|客户|supplier|vendor|供应商|factory|工厂|公司|company|联系人|contact")
ROLE_HEADERS = [
    ("picture", re.compile(r"(?i)picture|photo|image|图片|款式图|^图$|^pic")),
    ("fabric", re.compile(r"(?i)fabric|material|composition|面料|面辅料|用料|成分|克重|gsm")),
    ("size", re.compile(r"(?i)size|尺寸|尺码|规格")),
    ("description", re.compile(r"(?i)descri|decri|描述|说明|特点|工艺")),
    ("style", re.compile(r"(?i)item\s*(no|#|code)|style|款号|款式编号|货号|art(icle)?\s*(no|#)|model|型号")),
    ("name", re.compile(r"(?i)product|品名|产品|款式|名称|name|garment|item")),
]
COMPANY_NAME = re.compile(r"(?i)公司|简介|profile|about")
# Kinds of document, first match wins; what matches none is told apart by its folders and tier.
DOC_CATEGORIES = [
    ("内部资料", re.compile(r"(?i)培训|考试|验货|模板|training|\bexam\b|inspection")),
    ("说明书", re.compile(r"(?i)说明书|使用手册|用户手册|安装说明|安装指南|安装手册|manual|user\s*guide|instructions?\b")),
    ("规格书", re.compile(r"(?i)规格|参数|spec|data\s*sheet|(?<![大小])尺寸|重量")),
    ("解决方案", re.compile(r"(?i)solutions?\b|解决方案|\bOEM\b|\bODM\b|定制服务")),
    ("产品画册", re.compile(r"(?i)画册|catalog(?:ue)?\b|brochure|宣传册")),
]
# About the company rather than a product: a brand story, the contact page, news, the home page.
COMPANY_DOC = re.compile(r"(?i)公司|简介|profile|about|关于我们|品牌故事|brand\s*story|contact|联系我们|news|新闻|^首页$|^home$|^why")
WEBSITE_FOLDER = re.compile(r"(?i)网页|官网|website|web\s*page")
PRODUCT_FOLDER = re.compile(r"(?i)^(?:产品|产品资料|products?)$")
MAX_HEADER_SCAN = 80
# Heading cells of a terminology dictionary: “中文术语 / 表达”, “English Term / Expression”, “说明 / Usage”.
GLOSSARY_TERM = re.compile(r"(?i)术语|terminology|(?<!price )(?<!trade )(?<!payment )(?<!delivery )\bterms?\b(?=\s*(?:/|&|and\b|$))")
GLOSSARY_MEANING = re.compile(r"(?i)说明|释义|含义|解释|definitions?|meaning|usage|expression")
# Stricter than these notes already: rows above the header and unrecognised columns never pass.
COVERED_BY_ALLOWLIST = re.compile(r"表头|全部价格|逐表确认")
# File properties (author, template, PDF /Info): the knowledge base never carries them, so there is
# nothing to clean and nothing to report.
METADATA_ONLY = re.compile(r"(?i)docProps/|/Info\b|settings\.xml|_rels/|元数据|文件属性|metadata")
CELL_ERROR = re.compile(r"^(?:#[A-Z/0!?]+!?|=DISPIMG\(.*)$")
SHORT_TITLE = 20
SAMPLE_ROWS = 4
SERIAL = re.compile(r"\d{1,3}")
PICTURE_FILES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
# Pictures nothing here can read or show, and video or sound: material to keep, never text to read.
DESIGN_FILES = {".psd", ".heic", ".heif", ".tif", ".tiff", ".svg", ".eps"}
VIDEO_FILES = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".m4v", ".flv", ".webm"}
AUDIO_FILES = {".mp3", ".wav", ".m4a", ".aac", ".flac"}
SCREENING_REASONS = {"price_columns": "价格列", "quantity_columns": "数量列", "customer_block": "客户和业务员信息",
                     "customer_columns": "客户列", "cost_columns": "成本列", "notes_columns": "备注列"}
# Phrases a compiled reference document uses about itself.
REFERENCE_MARK = re.compile(
    r"(?i)内部审核版|审核稿|草稿|公开参考|参考记录|参考款|参考供应商|参考数据|同类产品参考|"
    r"internal review draft|\bdraft\b|public reference|reference (?:listing|data|record)s?"
)
REFERENCE_MIN = 3
# Columns a price list has and a product list does not.
QUOTE_HEADER = re.compile(r"(?i)price|报价|单价|价格|qty|quantity|数量|amount|金额|total|moq|起订")
OCR_SUFFIX = " ocr"

SPREADSHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RELATION_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
DRAWING_NS = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
BLIP_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
PACKAGE_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def header_role(text: str, header_map: dict[str, str]) -> str:
    """Return a kept role, or `drop`. An unrecognised header is `unknown`, and also dropped."""
    key = normalize_space(text)
    if key in header_map:
        return header_map[key]
    if not key or len(key) > 40:
        return "unknown"
    if DENY_HEADER.search(key):
        return "drop"
    for role, pattern in ROLE_HEADERS:
        if pattern.search(key):
            return role
    return "unknown"


def column_number(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number


def column_letter(number: int) -> str:
    letters = ""
    while number:
        number, digit = divmod(number - 1, 26)
        letters = chr(65 + digit) + letters
    return letters


def parse_sheet_rows(text: str) -> dict[int, dict[str, str]]:
    rows: dict[int, dict[str, str]] = {}
    matches = list(CELL.finditer(text))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        value = text[match.end():end].rstrip().removesuffix(";").strip()
        if value:
            rows.setdefault(int(match.group(2)), {})[match.group(1)] = value
    return rows


def parse_actions(actions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    rules, unreadable = [], []
    for action in actions:
        for locator in action.get("locators", []):
            match = LOCATOR.match(locator.strip())
            if COVERED_BY_ALLOWLIST.search(locator) or METADATA_ONLY.search(locator):
                continue
            if not match:
                unreadable.append(locator)
                continue
            parts = match.groupdict()
            # Why screening wanted it gone, said in words, for when the build decides otherwise.
            reasons = [SCREENING_REASONS.get(code, code) for code in action.get("reason_codes", [])]
            rule: dict[str, Any] = {"sheet": parts["sheet"], "reasons": reasons or ["初筛标了清理"]}
            if parts["col1"]:
                # A column without a sheet was read off one sheet only, and the same
                # letter is a product column elsewhere. Headers already drop price columns.
                if not parts["sheet"]:
                    continue
                rule["columns"] = (column_number(parts["col1"]), column_number(parts["col2"]))
            elif parts["row1"]:
                rule["rows"] = (int(parts["row1"]), int(parts["row2"]))
            else:
                last_column = parts["cell2"] or parts["cell1"]
                rule["columns"] = (column_number(parts["cell1"]), column_number(last_column))
                rule["rows"] = (int(parts["cellrow1"]), int(parts["cellrow2"] or parts["cellrow1"]))
            rules.append(rule)
    return rules, unreadable


def removed(rules: list[dict[str, Any]], sheet: str, column: str | None, row: int | None) -> bool:
    for rule in rules:
        if rule["sheet"] not in (None, sheet):
            continue
        in_columns = "columns" not in rule or (
            column is not None and rule["columns"][0] <= column_number(column) <= rule["columns"][1]
        )
        in_rows = "rows" not in rule or (
            row is not None and rule["rows"][0] <= row <= rule["rows"][1]
        )
        if in_columns and in_rows and (column is not None or "columns" not in rule):
            return True
    return False


def hinted(rules: list[dict[str, Any]], sheet: str, column: str | None, row: int | None) -> list[str]:
    """Why screening marked this place for removal; empty when it did not."""
    return sorted({reason for rule in rules if removed([rule], sheet, column, row) for reason in rule["reasons"]})


def find_header(
    rows: dict[int, dict[str, str]],
    rules: list[dict[str, Any]],
    sheet: str,
    header_map: dict[str, str],
) -> tuple[int, dict[str, str]] | None:
    # A terminology dictionary is ordinary source material. Its data can contain
    # 'Screen Size' and a description, but those cells are not product headers.
    # Recognise the dictionary's own heading before scanning subsequent rows: two term
    # columns (中文术语 / English Term), or one beside a meaning column. “Price Term” or a
    # lone “Definition” column is not enough.
    for number in sorted(rows)[:MAX_HEADER_SCAN]:
        values = [value.strip() for value in rows[number].values() if value.strip()]
        if len(values) >= 2:
            terms = [v for v in values if GLOSSARY_TERM.search(v)]
            meanings = [v for v in values if v not in terms and GLOSSARY_MEANING.search(v)]
            if len(terms) >= 2 or (terms and meanings):
                return None
            break
    # Screening's marks do not decide where the header is: a range drawn a row too far
    # would otherwise hide the header and lose the whole sheet.
    for number in sorted(rows)[:MAX_HEADER_SCAN]:
        roles = {column: header_role(value, header_map) for column, value in rows[number].items()}
        kept = [role for role in roles.values() if role in ROLE_ORDER]
        denied = [role for role in roles.values() if role == "drop"]
        if len(kept) >= 2 or (kept and denied):
            return number, roles
    return None


SITE_COPY = re.compile(r"(?i)(?:-\d+|-?%e5%a4%8d%e5%88%b6|-?复制)$")
HEADING_ONLY = {"products", "product details", "related products", "product description"}


def segments(url: str) -> list[str]:
    from urllib.parse import unquote, urlparse

    return [unquote(part) for part in urlparse(url).path.split("/") if part] or [""]


def heading_only(text: str) -> bool:
    lines = {normalize_space(line) for line in text.splitlines() if line.strip()}
    return len(lines) <= 1 and (not lines or next(iter(lines)).casefold() in HEADING_ONLY or len(text.splitlines()) > 1)


def strip_site_name(title: str, own_terms: list[str]) -> str:
    for term in sorted(own_terms, key=len, reverse=True):
        title = re.sub(rf"\s*[-–|]\s*{re.escape(term)}\s*$", "", title, flags=re.IGNORECASE)
    return normalize_space(title)


def template_signature(headers: dict[str, str]) -> str:
    """Same headers in the same columns is the same template, whatever the file is called."""
    return short_hash("|".join(f"{column}={normalize_space(value)}" for column, value in sorted(headers.items())))


def sheet_blocks(
    doc_id: str,
    item_id: str,
    sheet: str,
    label: str,
    text: str,
    rules: list[dict[str, Any]],
    header_map: dict[str, str],
    images: dict[int, list[str]],
    stats: dict[str, Any],
    terms: list[dict[str, str]],
    column_overrides: dict[str, dict[str, str]],
    merges: list[str] | None = None,
    neutral_label: str | None = None,
) -> list[dict[str, Any]]:
    rows = parse_sheet_rows(text)
    found = find_header(rows, rules, sheet, header_map)
    if not found:
        stats["sheets_without_header"].append(sheet)
        return []
    header_row, roles = found
    row_images = dict(images)
    body_merges: list[str] = []
    for merge in merges or []:
        if ":" not in merge:
            continue
        start, end = merge.split(":", 1)
        first, last = CELL_REF.match(start), CELL_REF.match(end)
        if not first or not last or first.group(1) != last.group(1):
            continue
        top, bottom = int(first.group(2)), int(last.group(2))
        if top > header_row and bottom > top:
            body_merges.append(merge)
    if body_merges:
        fill_merges(rows, body_merges, column_number)
        for merge in body_merges:
            start, end = merge.split(":", 1)
            top, bottom = int(CELL_REF.match(start).group(2)), int(CELL_REF.match(end).group(2))
            sources = [r for r in range(top, bottom + 1) if row_images.get(r)]
            if len(sources) == 1:
                shared_pics = row_images[sources[0]]
                for r in range(top, bottom + 1):
                    if not row_images.get(r):
                        row_images[r] = shared_pics
    headers = rows[header_row]
    signature = template_signature(headers)
    roles.update(column_overrides.get(signature, {}))
    if signature not in stats["templates"]:
        sample_rows = [rows[n] for n in sorted(rows) if n > header_row][:SAMPLE_ROWS]
        stats["templates"][signature] = {"headers": headers, "roles": roles, "samples": sample_rows,
                                         "reviewed": signature in column_overrides}
    for column, role in roles.items():
        if role == "unknown":
            stats["unknown_headers"].append(normalize_space(headers[column]))

    # Whatever sits above the table names the customer and the salesperson.
    for number in sorted(rows):
        if number < header_row:
            for value in rows[number].values():
                terms.append({"term": normalize_space(value), "item_id": item_id, "origin": "above_table"})
    customer_columns = [c for c, value in headers.items() if CUSTOMER_HEADER.search(value)]

    # Screening's marks are advice, not orders. What decides is what is really there: the header
    # says what a column holds, and the row rules after this catch prices and customers in any
    # cell. Where screening wanted a product column or a data row gone, it stays, marked.
    kept_columns = {column: role for column, role in roles.items() if role in ROLE_ORDER}
    for column, role in kept_columns.items():
        reasons = hinted(rules, sheet, column, header_row)
        if reasons:
            stats.setdefault("screening_overruled", []).append(
                f"{label} {column} 列（表头“{normalize_space(headers[column])[:20]}”）：初筛标为{'、'.join(reasons)}，表头是产品字段，保留")
    blocks = []
    for number in sorted(rows):
        if number <= header_row:
            continue
        for column in customer_columns:
            if column in rows[number]:
                terms.append({"term": normalize_space(rows[number][column]), "item_id": item_id, "origin": "customer_column"})
        cells: dict[str, str] = {}
        cell_items: list[dict[str, str]] = []
        advised: set[str] = set()
        for column, role in kept_columns.items():
            value = rows[number].get(column)
            if value and not CELL_ERROR.match(value):
                advised.update(hinted(rules, sheet, column, number))
                value = normalize_space(value)
                cell_items.append({"col": column, "role": role, "text": value})
                cells[role] = f"{cells[role]} / {value}" if role in cells else value
        if not ({"description", "fabric", "style"} & set(cells)):
            continue
        # A sheet name can be a customer name; guard_blocks.py switches to sheet_neutral if needed.
        row_label = neutral_label or label
        blocks.append(
            {
                "block_id": short_hash(f"{item_id}|{sheet}!{number}"),
                "doc_id": doc_id,
                "kind": "row",
                "group": label,
                "sheet_name": sheet,
                "sheet_neutral": row_label,
                "locator": f"{row_label} 第 {number} 行",
                "source_locator": f"{sheet}!{number}",
                "text": " | ".join(cells[role] for role in ROLE_ORDER if role in cells),
                "cells": cells,
                "cell_items": cell_items,
                "images": row_images.get(number, []),
                **({"screening_hint": sorted(advised)} if advised else {}),
            }
        )
    # Quotations number their lines 1, 2, 3 under ITEM NO; that is a line number, not a style.
    styles = [b["cells"].get("style", "") for b in blocks]
    if styles and all(SERIAL.fullmatch(style) for style in styles if style) and any(styles):
        stats["serial_columns"] = stats.get("serial_columns", 0) + 1
        for block in blocks:
            block["cells"].pop("style", None)
            if "cell_items" in block:
                block["cell_items"] = [item for item in block["cell_items"] if item.get("role") != "style"]
            block["text"] = " | ".join(block["cells"][role] for role in ROLE_ORDER if role in block["cells"])
        blocks = [b for b in blocks if {"description", "fabric"} & set(b["cells"])]
    quotation = any(QUOTE_HEADER.search(value) for value in headers.values())
    if quotation:
        stats.setdefault("quotation_sheets", []).append(sheet)
    # guard_blocks.py applies the stricter cell rules only to price lists (ADR-0010).
    for block in blocks:
        block["quote_table"] = quotation
    stats["rows_kept"] += len(blocks)
    return blocks


def _clip_section_heading(line: str, limit: int = 120) -> str:
    text = line.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if text[limit].isalnum() and cut[-1].isalnum():
        space = cut.rfind(" ")
        if space >= limit // 2:
            return cut[:space].rstrip(" ,;:-")
    return cut.rstrip()


def group_for(unit: dict[str, str], heading: str) -> str:
    locator = unit["locator"]
    # Columns of one page ("page 3 col 2") stay under that page's heading.
    match = re.fullmatch(r"page (\d+)(?: col \d+| table \d+| figure \d+)?(?: ocr| check| review)?", locator)
    if match:
        return f"第 {match.group(1)} 页"
    match = re.fullmatch(r"(slide|notes) (\d+)(?: col \d+| figure \d+)?(?: ocr| check| review)?", locator)
    if match:
        return f"第 {match.group(2)} 张幻灯片" + ("备注" if match.group(1) == "notes" else "")
    match = re.fullmatch(r"(page|slide) (\d+) drawing", locator)
    if match:
        return f"第 {match.group(2)} 页" if match.group(1) == "page" else f"第 {match.group(2)} 张幻灯片"
    match = re.fullmatch(r"image (\d+)(?: ocr| check| drawing| review)?", locator)
    if match:
        return f"图片 {match.group(1)}"  # A picture inside a Word document, read by MinerU or the model.
    match = SHEET_UNIT.match(locator)
    if match:
        return f"表 {match.group('name')}"
    if locator.startswith("section "):
        return _clip_section_heading(unit["text"].splitlines()[0])
    return heading


def squeezed(text: str) -> str:
    return re.sub(r"\s+", "", text)


def ocr_additions(units: list[dict[str, str]]) -> list[dict[str, str]]:
    """Prefer full platform pages; otherwise add only what OCR found beyond native text."""
    def comparable(text: str) -> str:
        # OCR Markdown bullets and full-width punctuation are formatting, not new facts.
        text = unicodedata.normalize("NFKC", text)
        text = re.sub(r"(?:^|\s)(?:\\?[-*•·])\s+", " ", text)
        return squeezed(text).casefold()

    units = preferred_page_units(units)
    native: dict[str, str] = defaultdict(str)
    for unit in units:
        if not unit["locator"].endswith(OCR_SUFFIX):
            # Every column of a page counts as what the text layer already has.
            native[re.sub(r" (?:col|table) \d+$", "", unit["locator"])] += comparable(unit["text"])
    result = []
    for unit in units:
        if not unit["locator"].endswith(OCR_SUFFIX):
            result.append(unit)
            continue
        known = native.get(unit["locator"][: -len(OCR_SUFFIX)], "")
        if not known:
            result.append(unit)
            continue
        fresh = [line for line in unit["text"].splitlines() if comparable(line) and comparable(line) not in known]
        if fresh:
            result.append({**unit, "text": "\n".join(fresh)})
    return sorted(result, key=lambda u: (unit_order(u["locator"]), bool(u.get("figure_description")),
                                        bool(u.get("reviewed_supplement")), u["locator"].endswith(OCR_SUFFIX)))


def reference_draft(units: list[dict[str, str]], role: str | None) -> bool:
    """A knowledge list or draft built from public listings says so about itself, again and again."""
    if role in {"reference", "original"}:
        return role == "reference"
    text = "\n".join(unit["text"] for unit in units
                     if not unit.get("figure_description") and not unit.get("dimension_drawing"))
    return len(REFERENCE_MARK.findall(text)) >= REFERENCE_MIN


def unit_order(locator: str) -> int:
    match = re.search(r"\d+", locator)
    return int(match.group(0)) if match else 0


def technical_workbook(name: str, units: list[dict[str, Any]]) -> bool:
    """Technical grids are source documents, not garment/quotation product rows.

    Price/transaction fields keep a mixed workbook on the cell-cleaning path.
    Container capacities, size charts, material specs and component/package weights are technical specifications.
    """
    sheets = [u for u in units if SHEET_UNIT.match(u["locator"])]
    if not sheets:
        return False
    text = "\n".join(u["text"] for u in sheets)
    if re.search(r"(?i)报价|单价|售价|成本|起订|付款|客户|\b(?:price|cost|qty|quantity|moq|payment|buyer|customer)\b", text):
        return False
    named = re.search(r"(?i)规格|参数|尺寸|尺码|重量|性能|技术|\bspec(?:ification)?s?\b|data\s*sheet|size\s*chart|parameter", name)
    fields = re.findall(
        r"(?i)亮度|分辨率|尺寸|重量|电压|电流|功率|频率|温度|湿度|材质|厚度|密度|公差|克重|门幅|尺码|容量|触摸|"
        r"brightness|resolution|dimensions?|weight|voltage|current|power|frequency|temperature|material|thickness|tolerance|capacity|touch",
        text,
    )
    return bool(named or len({f.casefold() for f in fields}) >= 3)


def reviewed_source_units(build: Path, item_id: str, source_hash: str, source_name: str,
                          text_dirs: list[Path]) -> list[dict[str, Any]]:
    """Apply a complete page adoption after assembling all of its machine drafts."""
    from source_fidelity import reviewed_units
    units = load_units(text_dirs, item_id)
    units.extend(reducto_figure_units(build, item_id, source_name))
    return reviewed_units(build, item_id, source_hash, units)


def document_blocks(doc_id: str, item_id: str, units: list[dict[str, str]],
                    preserve_grid: bool = False,
                    sheet_images: dict[str, dict[int, list[str]]] | None = None) -> list[dict[str, Any]]:
    blocks, heading = [], "正文"
    units = suppress_drawing_dimensions(units)
    if any(u["locator"].endswith(OCR_SUFFIX) or u.get("figure_description") for u in units):
        units = ocr_additions(units)
    sheets = 0
    for unit in units:
        text = unit["text"].replace("\r\n", "\n").strip()
        if not text and not unit.get("images"):
            continue
        sheet = SHEET_UNIT.match(unit["locator"])
        if sheet:
            # A workbook outside the product tables, say a list of fabrics: read as the table it is,
            # without cell addresses. Hidden sheets stay out, as they do for product tables.
            if sheet.group("state") != "visible":
                continue
            sheets += 1
            rows = parse_sheet_rows(text)
            # The sheet's own name is its heading (会议一体机, 点餐机); guard_blocks.py puts the neutral
            # 表 n back when the name turns out to be a customer's.
            names = {"sheet_name": sheet.group("name"), "sheet_neutral": f"表 {sheets}"}
            group = f"表 {sheets} · {sheet.group('name')}"
            pics_by_row = (sheet_images or {}).get(sheet.group("name"), {})
            sheet_pics = list(dict.fromkeys(pic for r in sorted(pics_by_row) for pic in pics_by_row[r]))
            laid = None if preserve_grid else lay_out(rows, unit.get("merges", []))
            if laid:
                # Lines above the real header, the table, lines below: every word kept, only arranged.
                below = ([f"（原表还有这些列，下面没有内容：{'、'.join(laid['empty'])}）"] if laid["empty"] else []) + laid["below"]
                parts = [("above", "\n".join(laid["above"])), ("", markdown_table([laid["header"], *laid["body"]])),
                         ("below", "\n".join(below))]
                for part, part_text in parts:
                    if part_text.strip():
                        blocks.append({"block_id": short_hash(f"{item_id}|{unit['locator']}{'|' + part if part else ''}"),
                                       "doc_id": doc_id, "kind": "text", "group": group,
                                       "locator": f"{unit['locator']} {part}".strip(), "text": part_text,
                                       "ocr": False, "ai_read": False, "ai_checked": False, **names,
                                       **({"images": sheet_pics} if not part and sheet_pics else {})})
                continue
            columns = sorted({c for row in rows.values() for c in row}, key=column_number)
            row_numbers = sorted(rows)
            if preserve_grid and rows:
                # Include empty merge continuations and blank separators between sub-tables.
                # Never fill shared values into unrelated model/component cells.
                for merge in unit.get("merges", []):
                    match = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", merge)
                    if match:
                        c1, r1, c2, r2 = match.groups()
                        row_numbers.extend(range(int(r1), int(r2) + 1))
                        columns.extend(column_letter(c) for c in range(column_number(c1), column_number(c2) + 1))
                row_numbers = list(range(min(row_numbers), max(row_numbers) + 1))
                columns = sorted(set(columns), key=column_number)
            table = [[rows.get(n, {}).get(c, "") for c in columns] for n in row_numbers]
            first_row = min(rows) if rows else 1
            header_end = max([first_row] + [int(m.group(2)) for merge in unit.get("merges", [])
                             if (m := re.fullmatch(r"[A-Z]+(\d+):[A-Z]+(\d+)", merge))
                             and int(m.group(1)) == first_row])
            blocks.append({"block_id": short_hash(f"{item_id}|{unit['locator']}"), "doc_id": doc_id, "kind": "text", **names,
                           "group": group, "locator": unit["locator"], "text": markdown_table(table) if table else text,
                           "ocr": False, "ai_read": False, "ai_checked": False,
                           "table_layout": {"rows": row_numbers, "columns": [column_number(c) for c in columns],
                                            "merges": unit.get("merges", []),
                                            "header_rows": 0 if preserve_grid else sum(r <= header_end for r in rows)},
                           **({"images": sheet_pics} if sheet_pics else {})})
            continue
        first_line = text.splitlines()[0].strip() if text.splitlines() else ""
        if unit["locator"].startswith("para ") and not unit.get("subheading") and not unit.get("list_item"):
            if unit.get("heading") or is_word_heading(first_line):
                heading = first_line
        blocks.append(
            {
                "block_id": short_hash(f"{item_id}|{unit['locator']}"),
                "doc_id": doc_id,
                "kind": "text",
                "group": group_for(unit, heading),
                "locator": unit["locator"],
                "text": text,
                "ocr": unit["locator"].endswith(OCR_SUFFIX),
                # Read from a picture by the model, by Reducto, or by MinerU from a single picture (no text layer
                # to compare with): published with a mark.
                "ai_read": ((unit.get("engine") in {"ai", "reducto"} or bool(unit.get("single_picture")))
                            and not unit.get("dimension_drawing")),
                "reader": unit.get("engine", ""),
                "ai_checked": bool(unit.get("checked")),  # Added on a page check, beside a text layer.
                "transcription_review": unit.get("reviewed_by", ""),
                "transcription_review_note": unit.get("review_note", ""),
                **({"reviewed_supplement": True} if unit.get("reviewed_supplement") else {}),
                **({"figure_description": True, "figure_source_locator": unit["figure_source_locator"]}
                   if unit.get("figure_description") else {}),
                **({"dimension_drawing": True, "drawing_model_confirmed": unit.get("drawing_model_confirmed", False)}
                   if unit.get("dimension_drawing") else {}),
                **({"images": unit["images"]} if unit.get("images") else {}),
                **({"table_layout": {"rows": list(range(1, unit["table_rows"] + 1)),
                                     "columns": list(range(1, unit["table_cols"] + 1)),
                                     "merges": unit["merges"],
                                     "header_rows": 0}}
                   if unit.get("merges") and unit.get("table_rows") and unit.get("table_cols") else {}),
            }
        )
    return blocks


def titled_section(blocks: list[dict[str, Any]], title: str) -> list[dict[str, Any]]:
    """Find an unnumbered subheading and the paragraphs up to the next one."""
    start = next((i for i, b in enumerate(blocks) if title and normalize_space(b["text"]).replace(" ", "") == title), None)
    if start is None:
        return []
    section = [blocks[start]]
    for block in blocks[start + 1:]:
        text = normalize_space(block["text"])
        if len(text) <= SHORT_TITLE and "。" not in text:
            break
        section.append(block)
    return section


def hold_pending_units(
    blocks: list[dict[str, Any]], locations: list[str], answers: dict[str, str] | None = None
) -> tuple[int, list[str]]:
    """Hold back what the client has not answered. Returns the count and unmatched places."""
    held, unmatched = 0, []
    answers = answers or {}
    for location in locations:
        if answers.get(location) == "keep":
            continue
        pages = list(PAGE_RANGE.finditer(location))
        wanted: set[str] = set()
        if pages:
            for match in pages:
                first, last = int(match.group(1)), int(match.group(2) or match.group(1))
                wanted.update(f"第 {page} 页" for page in range(first, last + 1))
        else:
            token = re.sub(r"第\s*\S+\s*章|一节|部分|章节|\s", "", location)
            wanted = {b["group"] for b in blocks if token and token in normalize_space(b["group"]).replace(" ", "")}
        matches = [block for block in blocks if block["group"] in wanted]
        if not matches and not pages:
            matches = titled_section(blocks, token)
        if not matches:
            unmatched.append(location)
        for block in matches:
            block["client_hold"] = location
            if answers.get(location) == "drop":
                block["client_answer"] = "drop"
            held += 1
    return held, unmatched


def release_resolved_whole_file(blocks: list[dict[str, Any]], item_id: str,
                                answers: dict[str, str] | None = None) -> None:
    """Do not reapply an old file-wide CUS after its explicit client_answers decision."""
    if (answers or {}).get(item_id) != "keep":
        return
    for block in blocks:
        if block.get("client_hold", "").startswith("整份文件"):
            block.pop("client_hold", None)
            block.pop("client_answer", None)


def drawing_targets(archive: zipfile.ZipFile, source: str, relation_type: str) -> dict[str, str]:
    folder, name = source.rsplit("/", 1)
    rels = f"{folder}/_rels/{name}.rels"
    if rels not in archive.namelist():
        return {}
    targets = {}
    for relation in ET.fromstring(archive.read(rels)).findall(f"{PACKAGE_REL_NS}Relationship"):
        if relation_type not in relation.get("Type", ""):
            continue
        target = relation.get("Target", "")
        if target.startswith("/"):
            targets[relation.get("Id")] = target.lstrip("/")
        else:
            parts = folder.split("/")
            for piece in target.split("/"):
                if piece == "..":
                    parts.pop()
                elif piece != ".":
                    parts.append(piece)
            targets[relation.get("Id")] = "/".join(parts)
    return targets


def workbook_images(path: Path, assets: Path, max_bytes: int) -> dict[str, dict[int, list[str]]]:
    """Map each sheet and row to its embedded images, stored once per image hash."""
    result: dict[str, dict[int, list[str]]] = {}
    with zipfile.ZipFile(long_path(path)) as archive:
        names = set(archive.namelist())
        if "xl/workbook.xml" not in names:
            return result
        sheets = drawing_targets(archive, "xl/workbook.xml", "worksheet")
        for sheet in ET.fromstring(archive.read("xl/workbook.xml")).iter(f"{SPREADSHEET_NS}sheet"):
            target = sheets.get(sheet.get(f"{RELATION_NS}id"))
            if not target:
                continue
            rows: dict[int, list[str]] = {}
            for drawing in drawing_targets(archive, target, "/drawing").values():
                if drawing not in names:
                    continue
                media = drawing_targets(archive, drawing, "/image")
                root = ET.fromstring(archive.read(drawing))
                for tag in ("twoCellAnchor", "oneCellAnchor"):
                    for anchor in root.findall(f"{DRAWING_NS}{tag}"):
                        row = anchor.find(f"{DRAWING_NS}from/{DRAWING_NS}row")
                        blip = next(anchor.iter(f"{BLIP_NS}blip"), None)
                        if row is None or blip is None or row.text is None:
                            continue
                        member = media.get(blip.get(f"{RELATION_NS}embed", ""))
                        if not member or member not in names:
                            continue
                        suffix = Path(member).suffix.casefold()
                        if suffix not in IMAGE_TYPES or archive.getinfo(member).file_size > max_bytes:
                            continue
                        data = archive.read(member)
                        name = f"img-{hashlib.sha256(data).hexdigest()[:16]}{suffix}"
                        if not (assets / name).exists():
                            (assets / name).write_bytes(data)
                        rows.setdefault(int(row.text) + 1, []).append(name)
            if rows:
                result[sheet.get("name")] = rows
    return result


def legacy_images(path: Path, assets: Path, max_bytes: int, converted: Path, timeout: int, key: str) -> dict[str, dict[int, list[str]]]:
    # The same converted copy the text step uses, so each old workbook is converted once.
    return workbook_images(convert_office(path, "xlsx", converted, key, timeout), assets, max_bytes)


def collect_images(
    jobs: list[tuple[str, Path]],
    build: Path,
    max_bytes: int,
    convert_legacy: bool,
    workers: int,
    timeout: int,
    hashes: dict[str, str] | None = None,
) -> tuple[dict[str, dict[str, dict[int, list[str]]]], dict[str, str]]:
    hashes = hashes or {}
    assets = build / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    work = build / "image-work"
    work.mkdir(parents=True, exist_ok=True)
    failures: dict[str, str] = {}
    # Converting old workbooks takes minutes, and a rerun must stay cheap.
    cache_path = build / "image-cache.json"
    cache: dict[str, Any] = load_json(cache_path) if cache_path.is_file() else {}

    def one(job: tuple[str, Path]) -> tuple[str, dict[str, dict[int, list[str]]]]:
        item_id, path = job
        converted = build / "converted" / f"{hashes.get(item_id, '')[:16]}.xlsx"
        if path.suffix.casefold() != ".xlsx" and converted.is_file():
            path = converted  # The text step already converted this old workbook.
        if item_id in cache:
            return item_id, {s: {int(r): v for r, v in rows.items()} for s, rows in cache[item_id].items()}
        try:
            if path.suffix.casefold() == ".xlsx":
                return item_id, workbook_images(path, assets, max_bytes)
            if convert_legacy:
                return item_id, legacy_images(path, assets, max_bytes, build / "converted", timeout,
                                              hashes.get(item_id, "")[:16] or short_hash(str(path), 16))
            failures[item_id] = "legacy_not_converted"
        except Exception as exc:  # A broken workbook loses its pictures, never the run.
            failures[item_id] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return item_id, {}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = dict(pool.map(one, jobs))
    shutil.rmtree(work, ignore_errors=True)
    write_json(cache_path, {i: maps for i, maps in results.items() if i not in failures})
    return results, failures


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Route package items and extract source-located blocks.")
    parser.add_argument("--package", action="append", required=True, help="Preparation package; repeat to merge later packages")
    parser.add_argument("--text-dir", action="append", required=True, help="Extracted text units; repeat")
    parser.add_argument("--extract-status", action="append", default=[], help="extract-status.json; repeat")
    parser.add_argument("--ocr-text-dir", help="OCR units; defaults to 04_知识库构建/mineru-units when present")
    parser.add_argument("--out", required=True, help="Run directory outside the package and the vault")
    parser.add_argument("--config", help="kb-config.json")
    parser.add_argument("--images", choices=["none", "xlsx", "all"], default="xlsx")
    parser.add_argument("--max-image-mb", type=float, default=5.0)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=600, help="Seconds per legacy conversion")
    return parser.parse_args()


EXTRACT_STATUS = "extract-status.json"


def merge_extract_status(build: Path, paths: list[Path]) -> dict[str, Any]:
    """One extraction record for the whole build, whichever text folders the text came from.

    With --text-dir the text was read elsewhere (a screening work folder), so its record and
    its page pictures live beside that folder. Later steps read only 04_知识库构建/extract-status.json,
    and the pictures it names are copied into this build's assets, checked byte for byte."""
    status: dict[str, Any] = {}
    origin: dict[str, Path] = {}
    for path in paths:
        if not path.is_file():
            continue
        for item_id, record in load_json(path).get("items", {}).items():
            status[item_id] = record
            origin[item_id] = path.parent.parent / "assets"
    target = build / "assets"
    missing: list[str] = []
    for item_id, record in status.items():
        names = set(record.get("page_images", {}).values())
        names.update(n for found in record.get("page_pictures", {}).values() for n in found)
        source_dir = origin[item_id]
        for name in sorted(names):
            source, copy = source_dir / name, target / name
            if source.resolve() == copy.resolve() and copy.is_file():
                continue
            if not source.is_file():
                if not copy.is_file():
                    missing.append(name)
                continue
            if not copy.is_file() or sha256_file(copy) != sha256_file(source):
                target.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(long_path(source), long_path(copy))
                if sha256_file(copy) != sha256_file(source):
                    raise SystemExit(f"原页图复制后内容不一致：{source} → {copy}")
    write_json(build / EXTRACT_STATUS, {"items": status, "missing_page_images": sorted(missing)})
    return status


def main() -> int:
    args = parse_args()
    if not run_lock(Path(args.out).resolve(), "extract_blocks.py"):
        return 3
    build = Path(args.out).resolve() / BUILD_DIRECTORY
    build.mkdir(parents=True, exist_ok=True)
    config = load_config(Path(args.config) if args.config else None)
    if args.config and Path(args.config).resolve() != (build / "kb-config.json").resolve():
        shutil.copy2(args.config, build / "kb-config.json")  # Saved into the vault at publish.
    assets, triage, package_of, point_files = [], {}, {}, []
    for raw in args.package:
        package = canonical_path(raw, config.get("drive_mappings"))
        if not is_package(package):
            raise SystemExit(f"不是初筛包或初筛记录目录，缺少 {MANIFEST_NAME} 或 {SCREEN_CSV}：{package}。请先用 screen_sources.py 初筛。")
        loaded = load_package(package)
        for asset in loaded["assets"]:
            if asset["item_id"] in package_of:
                continue  # A later package cannot replace an item already decided.
            assets.append(asset)
            package_of[asset["item_id"]] = package
        triage.update(loaded["triage"])
        if loaded["points"]:
            point_files.append(loaded["points"])
    status = merge_extract_status(build, [Path(raw).resolve() for raw in args.extract_status])
    from reducto_ocr import rerender_all
    rerender_all(build)
    ocr_dir = Path(args.ocr_text_dir).resolve() if args.ocr_text_dir else build / "mineru-units"
    text_dirs = [d for d in unit_dirs(build, [Path(raw).resolve() for raw in args.text_dir], ocr_dir)
                 if d.is_dir() or d in [Path(raw).resolve() for raw in args.text_dir]]

    routes = {
        asset["item_id"]: {**configured_route(asset, config), "asset": asset}
        for asset in assets
    }
    for item_id, route in routes.items():
        if route.get("fact_image"):
            # Never attach an old transcription to new bytes at the same path.
            for folder in (ocr_dir, build / "reducto-units"):
                cache = folder / f"{item_id}.json"
                if cache.is_file() and load_json(cache).get("source_hash") != route["asset"]["source_hash"]:
                    break
            else:
                cache = None
            if cache is not None:
                continue
        ocr_units = load_units([ocr_dir, build / "reducto-units"], item_id)
        drawing = next((unit for unit in ocr_units if unit.get("dimension_drawing")), None)
        if route["reason"] == "image_needs_review" and drawing:
            route.update(route="media", reason="dimension_drawing", picture_kind="尺寸图",
                         drawing_model=drawing.get("text", "").split(" 的", 1)[0] or "型号待确认",
                         drawing_model_confirmed=drawing.get("drawing_model_confirmed", False))
        # A picture someone (MinerU, Reducto or the model) has read enters with what was read in it.
        if route["reason"] == "image_needs_review" and any(u["text"].strip() for u in ocr_units):
            route.update(route="kb", reason="image_read", tier="T2")
    gate_path = build / "sample-gate.json"
    if gate_path.is_file():
        # A kind of file not confirmed yet is read on its sample only; the rest wait, they are not unreadable.
        allowed = set(load_json(gate_path)["allowed"])
        for item_id, route in routes.items():
            if route["route"] == "kb" and item_id not in allowed:
                route.update(route="hold", reason="awaiting_sample")
    # Drawings (dimension sheets, six views, assembly drawings) are material to look at, not text.
    for item_id, route in routes.items():
        if route["route"] == "kb":
            kind = drawing_kind(route["asset"], load_units(text_dirs, item_id), config)
            if kind:
                route.update(route="media", reason="drawing", picture_kind=kind)
    # One document in two formats goes in once; the PDF stays reachable from the kept page.
    readable = lambda i: status.get(i, {}).get("status") in {"read_ok", "partial"} or bool(load_units(text_dirs, i))  # noqa: E731
    for pdf, source in other_formats(routes, readable).items():
        if pdf in config.get("separate_format_items", []):
            continue  # Explicitly checked: these same-named files contain different documents.
        routes[pdf].update(route="skip", reason="other_format", same_as=source)
    reviewed_columns = build / "cell-review" / "sheet-columns.json"
    column_overrides = {**config.get("sheet_columns", {}), **(load_json(reviewed_columns) if reviewed_columns.is_file() else {})}

    jobs = []
    if args.images != "none":
        for item_id, route in routes.items():
            path = route["asset"].get("path")
            extension = extension_of(route["asset"].get("display_name") or "")
            wanted = {".xlsx"} if args.images == "xlsx" else {".xlsx", ".xls"}
            # A workbook LibreOffice already failed on is not sent through it again for its pictures.
            if status.get(item_id, {}).get("status") in {"failed", "needs_libreoffice"}:
                continue
            if route["route"] == "kb" and path and extension in wanted and extension in SPREADSHEET:
                jobs.append((item_id, asset_file(package_of[item_id], route["asset"])))
    image_maps, image_failures = collect_images(
        jobs, build, int(args.max_image_mb * 1024 * 1024), args.images == "all", args.workers, args.timeout,
        {asset["item_id"]: asset["source_hash"] for asset in assets},
    )

    write_json(build / "media.json", collect_media(routes, package_of, build, int(args.max_image_mb * 1024 * 1024)))

    # Generate lightweight compressed preview images for standalone text-bearing images (e.g. certificates/reports)
    # so pictures.py + render_kb.py embed a preview right above the transcribed text, just like PDF/PPT pages.
    preview_status_changed = False
    assets_dir = build / "assets"
    for item_id, route in routes.items():
        if route["route"] != "kb":
            continue
        asset = route["asset"]
        ext = extension_of(asset.get("display_name") or "")
        if not (asset.get("asset_kind") == "image" or ext in IMAGE_TYPES):
            continue
        rec = status.setdefault(item_id, {"status": "read_ok"})
        pimgs = rec.setdefault("page_images", {})
        if pimgs.get("1") and (assets_dir / pimgs["1"]).is_file():
            continue
        src_path = asset_file(package_of[item_id], asset) if asset.get("path") else None
        if src_path is None or not Path(long_path(src_path)).is_file():
            continue
        preview_name = f"img-{asset['source_hash'][:16]}-p1.jpg"
        preview_path = assets_dir / preview_name
        assets_dir.mkdir(parents=True, exist_ok=True)
        try:
            from PIL import Image
            with Image.open(long_path(src_path)) as im:
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    rgba = im.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[3])
                    im = bg
                elif im.mode != "RGB":
                    im = im.convert("RGB")
                im.thumbnail((1600, 1600))
                im.save(preview_path, format="JPEG", quality=82, optimize=True)
            pimgs["1"] = preview_name
            preview_status_changed = True
        except Exception:
            if Path(long_path(src_path)).stat().st_size <= 1_500_000:
                fallback_name = f"img-{asset['source_hash'][:16]}-p1{ext or '.png'}"
                shutil.copyfile(long_path(src_path), assets_dir / fallback_name)
                pimgs["1"] = fallback_name
                preview_status_changed = True
    if preview_status_changed:
        existing_status = load_json(build / EXTRACT_STATUS) if (build / EXTRACT_STATUS).is_file() else {}
        write_json(build / EXTRACT_STATUS, {
            "items": status,
            "missing_page_images": existing_status.get("missing_page_images", []),
        })

    docs, blocks, terms, sheet_reports = [], [], [], {}
    for item_id, route in routes.items():
        asset = route["asset"]
        if route["route"] != "kb":
            continue
        tier = route["tier"]
        extension = extension_of(asset.get("display_name") or "")
        doc_id = f"DOC-{asset['source_hash'][:10]}"
        units = reviewed_source_units(build, item_id, asset['source_hash'], asset.get("display_name") or "", text_dirs)
        technical = technical_workbook(asset.get("display_name", ""), units)
        if technical:
            tier = "T2"
        title, folder = package_title(asset, tier, config.get("doc_titles", {}))
        in_place = asset.get("copy_status") == "in_place"
        decision_label = {"A": "A 纳入", "D": "D 待定"}.get(asset.get("decision"), asset.get("decision") or "")
        resource_label = RESOURCE_LABELS.get(asset.get("resource_type"), "未归类")
        doc = {
            "doc_id": doc_id,
            "item_id": item_id,
            "title": title,
            "folder": folder,
            "catalog": is_catalog(asset, tier, config.get("doc_titles", {})),
            "original_name": asset.get("display_name"),
            "source_label": (f"原始资料（{decision_label} · {resource_label}）" if in_place
                             else f"初筛包 {asset.get('decision')} 类（{resource_label}）"),
            "file_name": safe_name(title) + ".md",
            "tier": tier,
            "module": MODULES[module_for(asset, tier, folder)],
            "resource_type": asset.get("resource_type"),
            "decision": asset.get("decision"),
            "source_sha256": asset["source_hash"],
            "package_path": asset.get("path"),
            "package_name": package_of[item_id].name,
            "origin": "package",
        }
        item_blocks: list[dict[str, Any]] = []
        sheet_units = [u for u in units if SHEET_UNIT.match(u["locator"])]
        if (asset.get("decision") in {"B", "D"} or in_place) and sheet_units and not technical:
            # A workbook screening wants cleaned: a sheet whose header names product columns is read
            # row by row, so prices and customers go cell by cell; any other sheet is the table it is.
            rules, unreadable = parse_actions(triage.get(item_id, {}).get("actions", []))
            stats: dict[str, Any] = {"sheets_without_header": [], "unknown_headers": [], "rows_kept": 0, "templates": {}}
            # A place screening named that cannot be found is told to a person; the file still goes
            # in, because the header and the row rules clean every row whatever screening said.
            stats["unreadable_locations"] = unreadable
            plain: list[dict[str, str]] = []
            for position, unit in enumerate(units, start=1):
                match = SHEET_UNIT.match(unit["locator"])
                if not match:
                    plain.append(unit)
                    continue
                if match.group("state") != "visible":
                    stats.setdefault("hidden_sheets", []).append(match.group("name"))
                    continue
                sheet_name = match.group("name")
                sheet_neutral = f"表 {position}"
                group_label = f"表 {position} · {sheet_name}"
                rows = sheet_blocks(
                    doc_id, item_id, sheet_name, group_label, unit["text"], rules,
                    config["header_map"], image_maps.get(item_id, {}).get(sheet_name, {}),
                    stats, terms, column_overrides,
                    merges=unit.get("merges", []), neutral_label=sheet_neutral,
                )
                if rows:
                    item_blocks.extend(rows)
                    continue
                as_table = document_blocks(doc_id, item_id, [unit])
                if as_table and sheet_name in stats["sheets_without_header"]:
                    # Read as the whole table it is, so nothing is lost and nothing to report.
                    stats["sheets_without_header"].remove(sheet_name)
                for block in as_table:
                    block["group"] = group_label
                    block["sheet_name"] = sheet_name
                    block["sheet_neutral"] = sheet_neutral
                    # Screening named places to clean in this sheet: kept, with its marks shown.
                    if any(r["sheet"] in (None, sheet_name) for r in rules):
                        block["screening_hint"] = ["这张表没有产品表头，整张保留"]
                item_blocks.extend(as_table)
            item_blocks.extend(document_blocks(doc_id, item_id, plain))
            if stats["rows_kept"]:
                # Product rows were found: it is a product table, reviewed cell by cell before it counts.
                tier = "T3"
                if item_id not in config.get("doc_titles", {}):
                    doc.update(title=f"产品表-{asset['source_hash'][:8]}", folder=FOLDERS["T3"],
                               file_name=f"产品表-{asset['source_hash'][:8]}.md")
                doc.update(tier=tier, module=MODULES["product"])
            if stats.get("quotation_sheets") and item_id not in config.get("doc_titles", {}):
                # A quote sent to one customer, filed apart from the product lists.
                doc.update(kind="quotation", title=f"报价单-{asset['source_hash'][:8]}", folder="产品表/报价单",
                           file_name=f"报价单-{asset['source_hash'][:8]}.md")
            sheet_reports[item_id] = stats
        else:
            item_blocks = document_blocks(doc_id, item_id, units, preserve_grid=technical,
                                          sheet_images=image_maps.get(item_id, {}))
            if asset.get("decision") == "B":
                # Places screening wanted cleaned in a document: the guard cleans prices and customers
                # wherever they are; what it cannot place is told to a person.
                unreadable = parse_actions(triage.get(item_id, {}).get("actions", []))[1]
                if unreadable:
                    sheet_reports[item_id] = {"unreadable_locations": unreadable}
            role = config.get("doc_roles", {}).get(item_id)
            if role == "industry_background":
                doc["role"] = role
            elif reference_draft(units, role):
                # A declared reference/draft; ownership cannot be inferred from that label.
                doc["role"] = "reference"
                for block in item_blocks:
                    block["reference"] = True
            locations = list(asset.get("pending_units") or [])
            if asset.get("pending_client_review") and config["client_answers"].get(item_id) != "keep":
                held, unmatched = hold_pending_units(
                    item_blocks, locations, config.get("client_answers_units", {}).get(item_id)
                )
                route["client_held_blocks"] = held
                if unmatched:
                    for block in item_blocks:
                        block.setdefault("client_hold", "整份文件（待确认位置没找到：" + "；".join(unmatched) + "）")
        asked_again = item_id in (config.get("ask_client") or {})
        if doc and route.get("pending_all") and (asked_again or config["client_answers"].get(item_id) != "keep"):
            for block in item_blocks:
                block["client_hold"] = "整份文件"
        if not asked_again:
            release_resolved_whole_file(item_blocks, item_id, config.get("client_answers", {}))
        if doc:
            doc["units"] = len(units)
            doc["pages"] = status.get(item_id, {}).get("pages")
        pages = status.get(item_id, {}).get("ocr_pages") or []
        if doc and not item_blocks:
            route.update(route="hold", reason="no_extractable_content")
            doc = None
        if doc:
            route["ocr_pages"] = pages
            docs.append(doc)
            for block in item_blocks:
                block["tier"] = tier
            blocks.extend(item_blocks)

    website = build / "website"
    site_pages = load_json(website / "pages.json") if (website / "pages.json").is_file() else []
    first_segments = Counter(segments(p["url"])[0] for p in site_pages if len(segments(p["url"])) >= 2)
    site_categories = config.get("categories", {})
    seen_paths: set[str] = set()
    for page in site_pages:
        parts = segments(page["url"])
        category = site_categories.get(parts[0]) if parts else None
        path_key = "/".join(parts).casefold()
        # A configured product path can have a numeric suffix that identifies a different part.
        same = path_key if category else SITE_COPY.sub("", path_key)
        listing = bool(page.get("is_listing")) or is_listing_page(page.get("title", "")) or (len(parts) == 1 and first_segments[parts[0]] >= 2)
        if listing or same in seen_paths:
            # A category listing repeats its products; a saved copy repeats its original.
            reason = "website_listing" if listing else "website_duplicate"
            routes[page["page_id"]] = {"route": "skip", "reason": reason,
                                       "asset": {"display_name": page["url"], "decision": "web", "resource_type": "website",
                                                 "source_hash": page["html_sha256"]}}
            continue
        seen_paths.add(same)
        # Rules can improve after a crawl, so the page is judged again here without refetching.
        page["module"], page["kind"] = web_module(page["url"]), web_kind(page["url"], page.get("characters", 0))
        if category and page["module"] == MODULES["other"]:
            page["module"] = MODULES["product"]
        if page["kind"] == "noise":
            routes[page["page_id"]] = {"route": "skip", "reason": "website_noise",
                                       "asset": {"display_name": page["url"], "decision": "web", "resource_type": "website",
                                                 "source_hash": page["html_sha256"]}}
            continue
        units = [u for u in load_units([website / "units"], page["page_id"]) if not heading_only(u["text"])]
        routes[page["page_id"]] = {"route": "kb" if page["kind"] in {"page", "case"} else "hold",
                                   "reason": {"page": "website", "case": "website_case_page"}.get(page["kind"], "website_needs_browser"),
                                   "tier": "T1", "asset": {"display_name": page["url"], "decision": "web",
                                                           "resource_type": "website", "source_hash": page["html_sha256"]}}
        answer = config["client_answers"].get(page["page_id"])
        if answer == "drop":
            routes[page["page_id"]].update(route="skip", reason="client_said_no")
        if page["kind"] not in {"page", "case"} or not units or answer == "drop":
            continue
        doc_id = f"WEB-{page['page_id'][4:14]}"
        name = strip_site_name(page["title"], config["own_terms"])
        # Product slugs are often single-segment URLs; check configured categories
        # first while keeping automatic two-segment classification as fallback.
        if category or len(parts) >= 2:
            category = category or parts[0].replace("-", " ").title()
            title, folder = f"{category}-{name}", f"官网页面/{safe_name(category)}"
        else:
            title, folder = f"官网-{name}", "官网页面/公司与服务"
        docs.append({"doc_id": doc_id, "item_id": page["page_id"], "title": title, "folder": folder,
                     "original_name": page["title"], "source_label": "客户官网",
                     "file_name": safe_name(re.sub(r"[\\/]", "／", title)) + ".md", "tier": "T1", "module": page["module"],
                     "resource_type": "website", "decision": "web", "source_sha256": page["html_sha256"],
                     "package_path": page["url"], "origin": "website", "fetched_at": page["fetched_at"]})
        page_blocks = document_blocks(doc_id, page["page_id"], units)
        for block in page_blocks:
            block["tier"] = "T1"
            # Public website pages are already published by the client (T1); do not
            # auto-hold URL-matched "case" pages as CUS unless explicitly opted in.
            if page["kind"] == "case" and config.get("hold_website_cases") and answer != "keep":
                block["client_hold"] = "官网客户案例页"
        blocks.extend(page_blocks)

    points = []
    for point in (record for path in point_files for record in load_jsonl(path)):
        route = routes.get(point.get("source_id"))
        if not route or route["route"] != "points":
            continue
        # A point waiting for the client enters once the client said keep (apply_answers.py).
        if not point.get("usable_as_fact") and not (
            point.get("pending_client_review") and config["client_answers"].get(str(point.get("knowledge_id"))) == "keep"
        ):
            continue
        points.append(point)
    if points:
        doc_id = "DOC-POINTS"
        docs.append(
            {
                "doc_id": doc_id,
                "item_id": "knowledge-points",
                "title": "业务要点-邮件摘录",
                "folder": "业务要点",
                "original_name": "初筛知识点（knowledge-points.jsonl）",
                "source_label": "初筛包 C 类知识点（初筛时写的摘要）",
                "file_name": "业务要点-邮件摘录.md",
                "tier": "T4",
                "module": MODULES["solution"],
                "resource_type": "business_scenario",
                "decision": "C",
                "source_sha256": "",
                "package_path": POINTS_NAME,
                "origin": "points",
            }
        )
        for point in points:
            blocks.append(
                {
                    "block_id": short_hash(f"point|{point['knowledge_id']}"),
                    "doc_id": doc_id,
                    "kind": "point",
                    "group": "要点",
                    "locator": f"{point['source_id']} / {point.get('locator', '')}",
                    "text": point["knowledge_point"],
                    "scope": point.get("scope", "single_communication"),
                    "origin_item": point["source_id"],
                }
            )

    write_jsonl(build / "docs.jsonl", docs)
    existing_info = load_json(build / "run-info.json") if (build / "run-info.json").is_file() else {}
    write_json(build / "run-info.json", {
        **existing_info,
        "packages": [str(canonical_path(p, config.get("drive_mappings"))) for p in args.package],
        "images": args.images,
        "max_image_mb": str(args.max_image_mb),
    })
    write_jsonl(build / "blocks-raw.jsonl", blocks)
    write_jsonl(build / "removed-terms.jsonl", terms)
    write_json(
        build / "routes.json",
        {
            item_id: {
                "display_name": route["asset"].get("display_name"),
                # Where the file sits in its package, for the name map and the client's table.
                "path": route["asset"].get("path"),
                "package": str(canonical_path(package_of[item_id], config.get("drive_mappings"))) if item_id in package_of else None,
                "decision": route["asset"].get("decision"),
                "resource_type": route["asset"].get("resource_type"),
                "source_hash": route["asset"].get("source_hash", ""),
                **({"fact_image": True} if route.get("fact_image") else {}),
                "route": route["route"],
                "reason": route["reason"],
                # A PDF beside its Word or PowerPoint original: the item kept in its place.
                "same_as": route.get("same_as"),
                "tier": route.get("tier"),
                "ocr_pages": route.get("ocr_pages", []),
                "client_held_blocks": route.get("client_held_blocks", 0),
                "pending_units": route["asset"].get("pending_units", []),
                "asset_kind": route["asset"].get("asset_kind"),
                "source_relpath": route["asset"].get("source_relpath"),
                # One client question covers a folder screening judged as a group.
                "review_group": route["asset"].get("review_group"),
                **({"copy_status": "in_place", "screen_reason": route["asset"].get("screen_reason", "")}
                   if route["asset"].get("copy_status") == "in_place" else {}),
                "review_question": route["asset"].get("review_question"),
                # Why we put it to the client ourselves (ask_client), and who kept a D file.
                "ask_reason": route.get("ask_reason"),
                "kept_by": route.get("kept_by"),
                "picture_kind": route.get("picture_kind"),
                "drawing_model": route.get("drawing_model"),
                "drawing_model_confirmed": route.get("drawing_model_confirmed"),
                # Where a file listed in place really sits; old packages hold their own copy.
                **({"file_root": str(canonical_path(route["asset"]["file_root"], config.get("drive_mappings")))}
                   if route["asset"].get("file_root") else {}),
            }
            for item_id, route in routes.items()
        },
    )
    templates = {}
    for item_id, report in sheet_reports.items():
        for signature, template in report.pop("templates", {}).items():
            entry = templates.setdefault(signature, {**template, "files": []})
            entry["files"].append(item_id)
    write_json(build / "sheet-templates.json", templates)
    write_json(build / "sheet-report.json", {"sheets": sheet_reports, "image_failures": image_failures})
    summary: dict[str, int] = {}
    for route in routes.values():
        summary[f"{route['route']}:{route['reason']}"] = summary.get(f"{route['route']}:{route['reason']}", 0) + 1
    print(json.dumps({"documents": len(docs), "blocks": len(blocks), "routes": summary}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
