#!/usr/bin/env python3
"""Check extracted text against the page itself, so the cleaned text is right from the start.

A text layer can miss what is printed in pictures (style codes, product names), come out
garbled when a font is broken, or leave a catalog page unclear about which code belongs
to which product. Nothing checks that against the page unless something looks at it.

plan     picks the pages worth looking at, draws them, and writes the extracted text beside each.
         Run by the pipeline. For files read by the text layer: pictures with little text, more
         product photos than codes, odd characters, pictures inside Word files, and a 30% sample of
         the rest. For files read by MinerU or Reducto (their text is used, the text layer only checks
         it): pages where the text layer has a code or number the platform lost (grade D), two or more
         product photos, pictures with little read, line drawings, broken output, and a 30% sample of
         the remaining ordinary pages.
collect  reads the model's answers. Words seen on the page but missing from the text go in
         beside MinerU's results, marked as the model's reading; broken text and unclear
         code pairings are recorded for the page and the ledgers.

MinerU, when it may be used, reads better; this checks and fills gaps, it does not replace it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

import split_reviews
from ai_read import package_files, pdf_of, store_ai_units
from guard_blocks import HARD_PATTERNS
from kb_common import (BUILD_DIRECTORY, load_config, load_json, load_jsonl, load_units, long_path, is_drawing_dimension_line,
                       mineru_page_units, remaining_ocr_pages, route_file, run_lock, sha256_file,
                       unit_dirs, write_json, write_text)
from legacy_migrations import has_legacy_reviewed_pages
from office import convert_office
from reducto_ocr import CHECK_SHARE, DISAGREE, check_reasons, compare, disagrees, record_of, text_layer_missed
from samples import (GRADES, IMAGE_KIND, METHODS, OCR_FIRST, PICTURES, TRIAGE, UNREADABLE_KIND, choose_samples, doc_type, held_image,
                     image_method, is_confirmed, load_decisions,
                     method_and_source, unreadable, unreadable_method)


FOLDER = "page-check"
RESULTS = "page-check/results.json"
DPI = 100
CHECKED_TIERS = {"T1", "T2"}
PAGED = {".pdf", ".pptx", ".ppt"}
WORD = {".docx", ".doc"}
# A picture taking this share of the page is content, not a logo.
PICTURE_SHARE = 0.04
FEW_WORDS = 400
SAMPLE_SHARE = 0.3
MIN_PICTURE_BYTES = 15_000
# Vector paths on a page without photos above which it is likely a technical drawing (dimension sheet).
DRAWING_PATHS = 150
GENERIC_CODE = re.compile(r"\b[A-Z]{2,5}[\s-]?[A-Z]?-?\d{2,5}\b")
NON_MODEL_SPEC_CODE = re.compile(
    r"^(?:IP\d{2,3}|AC\d+|DC\d+|SMD\d+|COB\d+|USB\d+|HDMI\d+|RGB\d*|LED\d*|DDR\d+|RAM\d*|ROM\d*|BT\d+|OS\d*)$",
    re.I,
)
STRUCTURES = {"表格", "流程图", "时间轴", "地图", "图表"}
LIST_MARK = re.compile(r"^\s*(?:\d+[.、)）]|[-*•])\s*")
TABLE_RULE = re.compile(r"\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{0,}:?\s*")
ODD = re.compile(r"[�-]|[À-ÿ]{3,}")
RULES = """# 看图核对规则

这些页面或图片已经提取了文字，但可能漏了图上的字、读错了字，或者看不出款号和产品的对应。请逐张看图，
和同一行 `text` 里提取出来的文字对照，回答下面三件事。只写你在图上看到的，不猜、不补充、不翻译。

1. missing：图上有、提取的文字里没有的内容，逐字照抄（款号、产品名、参数、图上的标语），按款分段。
   没有漏的写空字符串。
2. text_errors：提取的文字和图上不一样的地方（乱码、错字、缺字），简单写哪里不对。没有就写空字符串。
   structure 选了“尺寸图”的页，text_errors 会被忽略，不用填写。
3. pairing：写清楚这一页的表或描述属于哪个型号/产品：
   - 一页有几款产品时，写清楚每个款号对应哪款（比如“左：没写款号；中：没写款号；右：ANS S-002”）。
   - 只有一款产品但提取文字（或参数表）里没写型号时，在图上找型号写进 pairing（如“本页参数表属于：X3-SMD”），
     并在 missing 里补出图上被漏掉的型号/系列标题；原图本身也没标明型号或看不出对应关系的，写“图上未标明型号”并把 unclear 设为 true。
   - 纯目录、企业介绍、资质、物流、评价、场景、普通展示图等无需对应具体型号，pairing 留空，unclear=false。先查文件名、前页和系列标题。仅具体参数或特征仍有归属歧义时标 unclear=true，在 pairing 记录疑点；该标记只供内部核对。
4. structure：这一页（或这张图）主要是什么结构：表格、流程图、时间轴、地图、图表、尺寸图；都不是写空字符串。
5. structured：structure 不为空时，把图上的字按原结构排好：
   - 表格：写成 Markdown 表，第一行是表头，每格照抄图上的字。
   - 流程图：按箭头顺序写成编号列表“1. …”，每步照抄图上的字；有分支的写清楚从哪一步分出去。
   - 时间轴：按时间先后写成编号列表，年份和事件照抄。
   - 地图、图表：列出图上标注的字和它们的关系（比如“柱状图：2023 年 120，2024 年 150”），只写图上有的。
   只能用图上看得到的字，不加说明、不补数字、不翻译；脚本会检查每个词都在这一页的文字里，有不在的就不收。
   - 尺寸图：不要转写任何尺寸、规格、孔位、角度或标注，也不要做款号配对。structured 只写图名，如“外形及安装尺寸图”；
     另填 drawing_model（图上清楚可辨的型号；不能确认就写“型号待确认”）。图名不能确认时写“尺寸图”。
     尺寸以原图为准。若同页还有正文或参数表，只把其中非图纸部分的漏字填入 missing。

价格、客户名也照抄，后面的规则会删掉，不要自己判断删哪些。

不转写的：产品图里屏幕上显示的示例画面（航班信息屏、示例菜单、促销语如“Buy One Get One Free”、
示例广告、桌面截图），以及零部件铭牌、机身标签上的小字。这些是展示用的画面或别家零件的标识，不是这份
资料讲的内容。产品名、型号、参数、卖点和资料自己的标题、说明照常转写。

每张图写一行 JSON，存成本目录下的 answer-001.jsonl（可以分几个文件，可以分给几个子 Agent）：

    {"key": "<todo.jsonl 里的 key>", "review_digest": "<todo.jsonl 里的 review_digest>", "missing": "", "text_errors": "", "pairing": "", "unclear": false,
     "structure": "", "structured": "", "drawing_model": ""}

写完运行 `page_check.py collect --out <运行目录>`，再重跑流水线。补进去的字会标 ⚠“AI 看图补充，待核对”。
"""


def page_text(units: list[dict[str, str]], unit: str, number: int) -> str:
    """The page's draft as the build has it: the text layer, then what MinerU, Reducto or the model read."""
    native = re.compile(rf"^{unit} {number}(?: col \d+| table \d+)?$")
    read = re.compile(rf"^{unit} {number} (?:ocr|check)$")
    parts = [u["text"] for u in units if native.match(u["locator"])]
    for u in units:
        if read.match(u["locator"]) and u.get("text", "").strip():
            label = ("AI 看图补充" if u.get("checked") else "AI 读图" if u.get("engine") == "ai"
                     else "Reducto 识别" if u.get("engine") == "reducto" else "MinerU 识别")
            parts.append(f"【{label}】\n{u['text']}")
    return "\n\n".join(parts)


def draft_sources(text: str) -> list[str]:
    return ["文字层"] + [name for name in ("MinerU 识别", "Reducto 识别", "AI 读图") if f"【{name}" in text]


def review_digest(entry: dict[str, Any], source_hash: str) -> str:
    image = Path(entry.get("image", ""))
    return review_digest_for_image(entry, source_hash, sha256_file(image) if image.is_file() else None)


def review_digest_for_image(entry: dict[str, Any], source_hash: str, image_hash: str | None) -> str:
    """Recompute the original review signature even when only converted image bytes remain."""
    snapshot = {
        "key": entry.get("key"),
        "source_hash": source_hash,
        "unit": entry.get("unit"),
        "page": entry.get("page"),
        "text": entry.get("text", ""),
        "reasons": entry.get("reasons", []),
        "draft": entry.get("draft", []),
        "grade": entry.get("grade"),
        "image_hash": image_hash,
    }
    data = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def preview_path(folder: Path, item_id: str, source_hash: str, unit: str, number: int, extension: str) -> Path:
    kind = "i" if unit == "image" else "p"
    source_key = source_hash[:16] if source_hash else "unversioned"
    return folder / f"{item_id}-{source_key}-{kind}{number}{extension}"


def is_legacy_review(entry: dict[str, Any]) -> bool:
    """An older vault's page-check record created before source_hash / review_digest existed."""
    return not entry.get("source_hash") or not entry.get("review_digest")


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def invalidate_reviews(build: Path, results: dict[str, Any], stale: set[str]) -> None:
    for key in stale:
        entry = results.pop(key, {})
        item_id, unit, page = entry.get("item_id"), entry.get("unit"), entry.get("page")
        if not item_id or unit not in {"page", "slide", "image"} or not isinstance(page, int):
            continue
        path = build / "mineru-units" / f"{item_id}.json"
        if not path.is_file():
            continue
        record = load_json(path)
        removed = {f"{unit} {page} check", f"{unit} {page} drawing"}
        record["units"] = [u for u in record.get("units", [])
                           if not (u.get("engine") == "ai" and u.get("locator") in removed)]
        atomic_write_json(path, record)
    atomic_write_json(build / RESULTS, results)


def code_pattern(prefixes: list[str]) -> re.Pattern[str]:
    if not prefixes:
        return GENERIC_CODE
    return re.compile(r"\b(?:" + "|".join(sorted(map(re.escape, prefixes), key=len, reverse=True)) + r")[\s-]?[A-Z]?-?\d{2,5}\b")


def content_pictures(page: Any) -> list[dict[str, Any]]:
    """Pictures big enough to be content, not a logo."""
    area = page.rect.width * page.rect.height or 1
    return [i for i in page.get_image_info() if (i["bbox"][2] - i["bbox"][0]) * (i["bbox"][3] - i["bbox"][1]) > area * PICTURE_SHARE]


def has_pictures(page: Any) -> bool:
    return bool(content_pictures(page))


def reasons_for(page: Any, text: str, codes: re.Pattern[str]) -> list[str]:
    pictures = content_pictures(page)
    found = len(set(codes.findall(text)))
    reasons = []
    if pictures and len(text) < FEW_WORDS:
        reasons.append("图片多、文字少")
    if len(pictures) >= 2 and found < len(pictures):
        reasons.append(f"{len(pictures)} 张图、只找到 {found} 个款号")
    if ODD.search(text):
        reasons.append("文字里有乱码")
    return reasons


def native_text(units: list[dict[str, str]], unit: str, number: int) -> str:
    """The page's own text layer only, without what any platform or the model read."""
    native = re.compile(rf"^{unit} {number}(?: col \d+| table \d+)?$")
    return "\n".join(u["text"] for u in units if native.match(u["locator"]))


def ocr_first_reasons(page: Any, read: str, codes: re.Pattern[str] | None = None) -> list[str]:
    """Why a page whose text came from MinerU or Reducto must be looked at against its picture.

    Only what a platform's text cannot show: which code goes with which of several products, words
    printed in pictures it left out, a table or description with no recognized model/code, a drawing
    whose callouts must not be copied, broken output. Remaining ordinary pages go to the 30% random sample."""
    pictures = content_pictures(page)
    reasons = []
    if len(pictures) >= 2:
        reasons.append(f"同页 {len(pictures)} 张图，核对款号和产品的对应")
    if pictures and len(read) < FEW_WORDS:
        reasons.append("有图、读出的字少")
    has_table = "| --- |" in read
    has_code = bool(codes and any(
        not NON_MODEL_SPEC_CODE.fullmatch(re.sub(r"[\s-]+", "", match.group(0)))
        for match in codes.finditer(read)
    ))
    if has_table and not has_code:
        reasons.append("有表格但未识别出型号，核对属于哪个型号")
    elif pictures and len(read) >= 40 and not has_code:
        reasons.append("有产品图和文字但未识别出型号，核对属于哪个型号")
    if not pictures and len(read) < FEW_WORDS * 2 and drawing_paths(page) >= DRAWING_PATHS:
        reasons.append("线条图多，可能是尺寸图")
    if ODD.search(read):
        reasons.append("识别结果有乱码")
    return reasons


def drawing_paths(page: Any) -> int:
    try:
        return len(page.get_drawings())
    except Exception:  # A page whose vector content cannot be listed is just not counted as a drawing.
        return 0


def word_pictures(path: Path) -> list[tuple[str, bytes]]:
    try:
        with zipfile.ZipFile(long_path(path)) as archive:
            names = sorted(n for n in archive.namelist() if n.startswith("word/media/") and Path(n).suffix.casefold() in {".png", ".jpg", ".jpeg", ".gif", ".bmp"})
            return [(n, archive.read(n)) for n in names if archive.getinfo(n).file_size >= MIN_PICTURE_BYTES]
    except (zipfile.BadZipFile, OSError):
        return []  # A damaged or mislabelled file has no pictures to check; its text was read or not on its own.


def unreadable_entry(item_id: str, route: dict[str, Any], asset: dict[str, Any], build: Path,
                     decisions: dict[str, dict[str, Any]], pymupdf: Any) -> dict[str, Any] | str:
    """The page-triage entry of a file nothing was read from, or why it could not be counted."""
    name = route.get("display_name") or asset["file"].name
    source = pdf_of(asset["file"], build, asset["source_hash"][:16])
    if source is None:
        return f"{name}：没装 LibreOffice，幻灯片没法画成图"
    try:
        with pymupdf.open(long_path(source)) as document:
            count = document.page_count
    except Exception as exc:  # A damaged file is reported, it does not stop the run.
        return f"{name}：打不开（{type(exc).__name__}）"
    method, method_from = unreadable_method(decisions, item_id)
    grades = {str(n): {"grade": "C", "reasons": ["整份没有文字层，还没人读过"]} for n in range(1, count + 1)}
    return {"name": name, "kind": UNREADABLE_KIND, "method": method, "method_from": method_from,
            "unit": "slide" if asset["file"].suffix.casefold() in {".pptx", ".ppt"} else "page",
            "counts": {g: count if g == "C" else 0 for g in GRADES}, "pages": grades}


def image_entry(item_id: str, route: dict[str, Any], asset: dict[str, Any], decisions: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A single picture nobody has read: one grade C page, read by the model unless Reducto is chosen."""
    method, method_from = image_method(decisions, item_id)
    return {"name": route.get("display_name") or asset["file"].name, "kind": IMAGE_KIND, "method": method,
            "method_from": method_from, "unit": "page", "counts": {g: int(g == "C") for g in GRADES},
            "pages": {"1": {"grade": "C", "reasons": ["单张图片，还没人读过"]}}}


def plan(build: Path, packages: list[str], config: dict[str, Any], text_dirs: list[Path],
         include_pages: list[str] | None = None) -> dict[str, Any]:
    try:
        import pymupdf  # type: ignore[import-not-found]
    except ImportError:
        report = {"ok": False, "reason": "要先安装 PyMuPDF：python -m pip install pymupdf"}
        write_json(build / FOLDER / "plan.json", report)
        return report
    routes = load_json(build / "routes.json")
    requested, included = set(include_pages or []), set()
    if any(not re.fullmatch(r"[^|]+\|(?:page|slide) [1-9]\d*", key) for key in requested):
        raise ValueError("Invalid explicit page-check key")
    files = package_files(packages)
    folder = build / FOLDER
    pictures = folder / "pages"
    pictures.mkdir(parents=True, exist_ok=True)
    done = load_json(build / RESULTS) if (build / RESULTS).is_file() else {}
    # Only invalidate records whose recorded source_hash genuinely differs from the current file
    # (or whose item is no longer in routes). Older vaults without source_hash/review_digest are
    # preserved instead of silently wiping historical visual checks and AI-checked units.
    stale_sources = {
        key for key, result in done.items()
        if result.get("item_id") not in routes
        or (result.get("source_hash")
            and routes[result["item_id"]].get("source_hash")
            and result.get("source_hash") != routes[result["item_id"]].get("source_hash"))
    }
    if stale_sources:
        invalidate_reviews(build, done, stale_sources)
    sampling_path = folder / "sampling.json"
    sampling = load_json(sampling_path) if sampling_path.is_file() else {}
    codes = code_pattern(config.get("style_prefixes", []))
    share = float((config.get("reducto") or {}).get("check_share", CHECK_SHARE))
    rng = random.Random(20261105)
    todo, skipped = [], []
    triage: dict[str, Any] = {}
    # Until a kind of file is confirmed on its example, only the example is looked at page by page.
    docs = load_jsonl(build / "docs.jsonl")
    by_item = {d["item_id"]: d for d in docs}
    samples = set(choose_samples(docs, config, build).values())
    decisions = load_decisions(build)
    deferred: dict[str, int] = {}
    for item_id, route in sorted(routes.items()):
        asset = files.get(item_id)
        if (unreadable(route) and asset and asset["file"].suffix.casefold() in PAGED
                and Path(long_path(asset["file"])).is_file()):
            # Nothing read from it yet: every page is grade C, and its row on the plan page lets a person
            # choose how it is read (MinerU unless chosen). Once read, it is extracted and checked like the rest.
            entry = unreadable_entry(item_id, route, asset, build, decisions, pymupdf)
            if isinstance(entry, str):
                skipped.append(entry)
            else:
                triage[item_id] = entry
            continue
        if held_image(route) and asset and asset["file"].suffix.casefold() in PICTURES and Path(long_path(asset["file"])).is_file():
            triage[item_id] = image_entry(item_id, route, asset, decisions)
            continue
        if route.get("route") != "kb" or route.get("tier") not in CHECKED_TIERS or not asset or not Path(long_path(asset["file"])).is_file():
            continue
        if asset["file"].suffix.casefold() in PICTURES:
            # A single picture MinerU read: the model checks every one against the picture (before the sample
            # gate: a picture is its own sample), because a
            # certificate number or date MinerU misread looks just as right as one it read well.
            read_path = build / "mineru-units" / f"{item_id}.json"
            record = load_json(read_path) if read_path.is_file() else {}
            if record.get("source") != "mineru" or record.get("source_hash") != route.get("source_hash"):
                continue
            name = route.get("display_name") or asset["file"].name
            text = mineru_page_units(build, item_id).get(1, "") or "\n".join(u.get("text", "") for u in record.get("units", [])
                                                         if u.get("engine") != "ai")
            target = preview_path(pictures, item_id, asset.get("source_hash", ""), "page", 1, asset["file"].suffix.casefold())
            if not target.is_file():
                shutil.copyfile(long_path(asset["file"]), target)
            reasons = ["MinerU 读的单张图片，对照原图逐字复核"]
            if route.get("fact_image"):
                reasons.append("证书/报告类：证号、主体、范围、日期、有效期逐字核对，看不清的标 unclear")
            entry = {"key": f"{item_id}|page 1", "item_id": item_id, "unit": "page", "page": 1, "name": name,
                     "image": str(target), "text": text, "reasons": reasons, "draft": draft_sources(text),
                     "grade": "C", "source_hash": route.get("source_hash", "")}
            entry["review_digest"] = review_digest(entry, entry["source_hash"])
            todo.append(entry)
            continue
        doc = by_item.get(item_id)
        if doc and doc["doc_id"] not in samples and not is_confirmed(doc_type(doc), decisions, config):
            deferred[doc_type(doc)] = deferred.get(doc_type(doc), 0) + int(doc.get("pages") or 1)
            continue
        # How a person chose to read this file (or its kind): it decides what each grade of page gets.
        kind = doc_type(doc) if doc else ""
        method, method_from = method_and_source(kind, decisions, item_id) if doc else ("text", "默认")
        suffix = asset["file"].suffix.casefold()
        # The reviewer sees what the build will publish: text layer plus what MinerU or the model read.
        units = load_units(unit_dirs(build, text_dirs), item_id)
        reducto = compare(build, item_id)
        reducto_record = record_of(build, item_id)
        reducto_read = set(reducto_record.get("pages_read", [])) if reducto_record.get("source_hash") == asset.get("source_hash") else set()
        reducto_primary = bool(reducto_record.get("primary"))
        mineru_texts = mineru_page_units(build, item_id)
        read_path = build / "mineru-units" / f"{item_id}.json"
        name = route.get("display_name") or asset["file"].name
        hold = ""
        if method == "mineru" and not (read_path.is_file() and load_json(read_path).get("source") == "mineru"):
            hold = f"{name}：按“{METHODS['mineru']}”处理，等 MinerU 初稿出来再对照"
        if suffix in WORD:
            try:
                source = asset["file"] if suffix == ".docx" else convert_office(asset["file"], "docx", build / "converted", asset["source_hash"][:16], 600)
            except Exception:  # No LibreOffice: an old .doc cannot be opened here.
                skipped.append(f"{name}：没装 LibreOffice，读不了里面的图")
                continue
            for index, (member, data) in enumerate(word_pictures(source), start=1):
                target = preview_path(pictures, item_id, asset.get("source_hash", ""), "image", index,
                                      Path(member).suffix.casefold())
                target.write_bytes(data)
                entry = {"key": f"{item_id}|image {index}", "item_id": item_id, "unit": "image", "page": index,
                         "name": name, "image": str(target), "text": "", "reasons": ["Word 里的图片"],
                         "draft": [], "source_hash": asset.get("source_hash", "")}
                entry["review_digest"] = review_digest(entry, entry["source_hash"])
                todo.append(entry)
            continue
        if suffix not in PAGED:
            continue
        source = pdf_of(asset["file"], build, asset["source_hash"][:16])
        if source is None:
            skipped.append(f"{name}：没装 LibreOffice，幻灯片没法画成图")
            continue
        unit = "slide" if suffix in {".pptx", ".ppt"} else "page"
        # Grade C pages nobody has read yet go to MinerU, Reducto or ai_read.py first. A page OCR read is
        # not skipped: OCR alone is not a visual check, it can miss labels or lose layout.
        no_text = set(route.get("ocr_pages") or [])
        unread = set(remaining_ocr_pages(build, item_id, sorted(no_text)))
        mineru_pages = set(mineru_texts)
        try:
            document = pymupdf.open(long_path(source))
        except Exception as exc:  # A damaged file is reported, it does not stop the run.
            skipped.append(f"{name}：打不开（{type(exc).__name__}）")
            continue
        grades: dict[str, dict[str, Any]] = {}
        waiting_reducto = 0
        with document:
            chosen, pool = [], set()
            for number, page in enumerate(document, start=1):
                if number in unread:
                    grades[str(number)] = {"grade": "C", "reasons": ["没有文字层，还没人读过"]}
                    continue
                text = page_text([u for u in units if not u.get("checked")], unit, number)
                native = native_text(units, unit, number)
                seen = reducto.get(number)
                found = reasons_for(page, text, codes)
                disagree = []
                dimension_drawing = done.get(f"{item_id}|{unit} {number}", {}).get("dimension_drawing", False)
                if seen is not None and not dimension_drawing:
                    disagree = check_reasons(seen, native)
                    if seen.get("only_mineru") or seen.get("only_reducto"):
                        # The reviewer sees both readings: the one not published is added under its own label.
                        other, label = ((mineru_texts.get(number, ""), "MinerU 识别（与 Reducto 不一致，以原图为准）")
                                        if reducto_primary else (seen["text"], "Reducto 识别（与 MinerU 不一致，以原图为准）"))
                        text += f"\n\n【{label}】\n{other}"
                elif number in mineru_pages and not dimension_drawing:
                    # MinerU's text replaces the text layer on this page: a code or number the text layer has
                    # and MinerU lost is a misreading nobody would see in MinerU's text alone.
                    missed = text_layer_missed(native, mineru_texts.get(number, ""))
                    if missed:
                        disagree = [f"文字层有 {'、'.join(missed[:4])}，MinerU 没读出"]
                grade = "D" if disagrees(disagree) else "C" if number in no_text else "B" if found else "A"
                why = [r for r in disagree if r.startswith(DISAGREE)] if grade == "D" else found or (
                    ["没有文字层，已读出"] if grade == "C" else [])
                grades[str(number)] = {"grade": grade, "reasons": why}
                if hold:
                    continue
                # What each grade gets depends on how the file is read.
                if method == "reducto" and seen is None and number not in reducto_read:
                    waiting_reducto += 1  # Reducto reads the whole file first; then its text is checked.
                    continue
                read = ""
                if method in OCR_FIRST:
                    # The platform's text is the page's text; look at the picture only where it cannot be trusted alone.
                    read = (seen["text"] if method == "reducto" and seen is not None
                            else mineru_texts.get(number, "") or (seen or {}).get("text", ""))
                    reasons = disagree + [r for r in ocr_first_reasons(page, read, codes) if r not in disagree]
                else:
                    reasons = disagree + [r for r in found if r not in disagree]
                if f"{item_id}|{unit} {number}" in requested:
                    if sha256_file(asset["file"]) != asset.get("source_hash"):
                        raise ValueError(f"Explicit page source changed: {item_id}")
                    included.add(f"{item_id}|{unit} {number}")
                    reasons = reasons or ["主动补充看图核对"]
                if method == "ai" and not reasons and has_pictures(page):
                    reasons = [f"按“{METHODS[method]}”处理，有图片的页都对照"]
                if method not in OCR_FIRST and seen is not None and not reasons and not seen["mineru"] and seen["terms"]:
                    pool.add(number)
                chosen.append((number, text, reasons))
            rest = [c for c in chosen if not c[2] and c[0] not in pool]
            sample_key = f"{item_id}:{asset.get('source_hash', '')}:{method}:{share}"
            selected = sampling.setdefault(sample_key, {})
            if rest and "ordinary" not in selected:
                selected["ordinary"] = [c[0] for c in rng.sample(rest, max(1, round(len(rest) * SAMPLE_SHARE)))]
            for number, text, _ in rest:
                if number not in selected.get("ordinary", []):
                    continue
                chosen[[c[0] for c in chosen].index(number)] = (number, text, ["抽查"])
            # Codes and numbers only Reducto read are checked more often than the ordinary sample.
            alone = [c for c in chosen if c[0] in pool]
            if alone and "reducto" not in selected:
                selected["reducto"] = [c[0] for c in rng.sample(alone, max(1, round(len(alone) * share)))]
            for number, text, _ in alone:
                if number not in selected.get("reducto", []):
                    continue
                chosen[[c[0] for c in chosen].index(number)] = (number, text, ["只有 Reducto 识别，含款号或数字，抽查"])
            for number, text, reasons in chosen:
                if not reasons:
                    continue
                target = preview_path(pictures, item_id, asset.get("source_hash", ""), unit, number, ".png")
                if not target.is_file():
                    document[number - 1].get_pixmap(dpi=DPI).save(str(target))
                entry = {"key": f"{item_id}|{unit} {number}", "item_id": item_id, "unit": unit, "page": number, "name": name,
                         "image": str(target), "text": text, "reasons": reasons, "draft": draft_sources(text),
                         "grade": grades[str(number)]["grade"], "source_hash": route.get("source_hash", "")}
                entry["review_digest"] = review_digest(entry, entry["source_hash"])
                todo.append(entry)
        if hold:
            skipped.append(hold)
        if waiting_reducto:
            skipped.append(f"{name}：按“{METHODS['reducto']}”处理，{waiting_reducto} 页等 Reducto 结果再对照")
        counts = {g: sum(1 for p in grades.values() if p["grade"] == g) for g in GRADES}
        triage[item_id] = {"name": name, "kind": kind, "method": method, "method_from": method_from, "unit": unit,
                           "counts": counts, "pages": grades}
    if requested - included:
        raise ValueError(f"Explicit pages unavailable: {sorted(requested - included)}")
    # A page looked at before MinerU's draft came is looked at again with it; so is one Reducto now disagrees on.
    # Legacy records without a review_digest are preserved until explicitly migrated via `page_check.py migrate`.
    stale = {
        entry["key"] for entry in todo
        if entry["key"] in done
        and not done[entry["key"]].get("dimension_drawing")
        and done[entry["key"]].get("review_digest")
        and done[entry["key"]].get("review_digest") != entry["review_digest"]
    }
    if stale:
        invalidate_reviews(build, done, stale)
        return plan(build, packages, config, text_dirs, include_pages)
    todo = [entry for entry in todo if entry["key"] not in done]
    atomic_write_text(folder / "todo.jsonl", "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in todo))
    atomic_write_text(folder / "README.md", RULES)
    atomic_write_json(sampling_path, sampling)
    atomic_write_json(build / TRIAGE, {"grades": {g: f"{label}：{rule}" for g, (label, rule) in GRADES.items()}, "files": triage})
    totals = {g: sum(f["counts"][g] for f in triage.values()) for g in GRADES}
    legacy_preserved = sum(is_legacy_review(entry) for entry in done.values())
    report = {"ok": True, "to_check": len(todo),
              "checked": len(done),
              "legacy_preserved": legacy_preserved,
              "files": len({t["item_id"] for t in todo}), "skipped": skipped,
              "deferred": deferred, "grades": totals}
    atomic_write_json(folder / "plan.json", report)
    return report


def migrate(build: Path, packages: list[str], text_dirs: list[Path], *, dry_run: bool = False) -> dict[str, Any]:
    """Explicitly backfill source_hash and review_digest on legacy page-check/results.json records.

    Verifies the original package file hash before binding a legacy record; any record that cannot
    be verified is kept untouched and reported under `unmigrated` (never silently deleted).
    """
    results_path = build / RESULTS
    if not results_path.is_file():
        return {"ok": True, "total": 0, "migrated": 0, "already_current": 0, "unmigrated": [], "dry_run": dry_run}
    routes = load_json(build / "routes.json")
    files = package_files(packages)
    results = load_json(results_path)
    pictures = build / FOLDER / "pages"
    migrated, already_current = 0, 0
    unmigrated: list[dict[str, str]] = []
    verified_hashes: dict[str, bool] = {}
    for key, record in sorted(results.items()):
        if not is_legacy_review(record):
            already_current += 1
            continue
        item_id, unit, number = record.get("item_id"), record.get("unit"), record.get("page")
        route = routes.get(item_id or "")
        asset = files.get(item_id or "")
        if not item_id or not route or not asset:
            unmigrated.append({"key": key, "reason": "当前路由或初筛包中找不到对应原件"})
            continue
        expected = route.get("source_hash") or asset.get("source_hash") or ""
        if not expected:
            unmigrated.append({"key": key, "reason": "缺少原件 source_hash"})
            continue
        if item_id not in verified_hashes:
            source = asset["file"]
            verified_hashes[item_id] = bool(Path(long_path(source)).is_file() and sha256_file(source) == expected)
        if not verified_hashes[item_id]:
            unmigrated.append({"key": key, "reason": "初筛包原件缺失或哈希与当前路由不一致"})
            continue
        if unit not in {"page", "slide", "image"} or not isinstance(number, int) or number < 1:
            unmigrated.append({"key": key, "reason": "记录缺少有效的 unit/page 信息"})
            continue
        units = load_units(unit_dirs(build, text_dirs), item_id)
        text = page_text([u for u in units if not u.get("checked")], unit, number)
        kind = "i" if unit == "image" else "p"
        candidates = sorted(pictures.glob(f"{item_id}-{expected[:16]}-{kind}{number}.*")) if pictures.is_dir() else []
        image_path = str(candidates[0]) if candidates else str(record.get("image") or "")
        snapshot = {
            "key": key, "item_id": item_id, "unit": unit, "page": number,
            "image": image_path, "text": text, "draft": record.get("draft") or draft_sources(text),
            "source_hash": expected,
        }
        record["source_hash"] = expected
        if image_path:
            record["image"] = image_path
        record["review_digest"] = review_digest(snapshot, expected)
        migrated += 1
    if migrated and not dry_run:
        atomic_write_json(results_path, results)
    return {"ok": True, "total": len(results), "migrated": migrated, "already_current": already_current,
            "unmigrated": unmigrated, "dry_run": dry_run}


def clean_note(text: str) -> str:
    """A note the model writes about a page must not carry what the rules remove."""
    text = re.sub(r"\s+", " ", text or "").strip()[:300]
    return "" if any(pattern.search(text) for pattern in HARD_PATTERNS.values()) else text


def laid_out(text: str, source: str) -> tuple[str, list[str]]:
    """Accept a table or ordered list only if every word in it is on the page already.

    Returns the text, or "" with the pieces that were not found: laying words out may not add any."""
    if not text.strip():
        return "", []
    known = re.sub(r"\s+", "", source).casefold()
    refused = []
    for line in text.splitlines():
        body = LIST_MARK.sub("", line)
        if TABLE_RULE.fullmatch(body.strip()):
            continue
        for piece in re.split(r"<br\s*/?>|\||→|->|=>|；|;|：|:", body, flags=re.IGNORECASE):
            word = re.sub(r"\s+", "", piece).casefold()
            if word and word not in known:
                refused.append(piece.strip())
    if refused or any(pattern.search(text) for pattern in HARD_PATTERNS.values()):
        return "", refused[:5]
    return text.strip(), []


def checked_entry(build: Path, key: str, previous: dict[str, Any], text_dirs: list[Path],
                  checked_sources: dict[str, bool]) -> dict[str, Any] | None:
    """Reopen an accepted page against its original source and current extraction caches."""
    item_id, unit, number = previous.get("item_id"), previous.get("unit"), previous.get("page")
    if not item_id or unit not in {"page", "slide", "image"} or not isinstance(number, int) or number < 1:
        return None
    if key != f"{item_id}|{unit} {number}":
        return None
    route = load_json(build / "routes.json").get(item_id, {})
    expected = route.get("source_hash")
    if item_id not in checked_sources:
        source = route_file(route) or Path("")
        checked_sources[item_id] = bool(expected and source.is_file() and sha256_file(source) == expected)
    if not checked_sources[item_id] or previous.get("source_hash") != expected:
        return None
    units = load_units(unit_dirs(build, text_dirs), item_id)
    # A superseded visual addition cannot serve as evidence for its own replacement.
    text = page_text([u for u in units if not u.get("checked")], unit, number)
    entry = {**previous, "key": key, "text": text, "draft": draft_sources(text)}
    image = Path(previous.get("image", ""))
    kind = "i" if unit == "image" else "p"
    candidates = sorted((build / FOLDER / "pages").glob(f"{item_id}-{expected[:16]}-{kind}{number}.*"))
    if candidates:
        image = candidates[0]
        entry["image"] = str(image)
    elif not image.is_file():
        return None
    entry["source_hash"] = expected
    entry["review_digest"] = review_digest(entry, expected)
    return entry


def original_matches(entry: dict[str, Any], routes: dict[str, Any], checked: dict[str, bool]) -> bool:
    item_id = entry.get("item_id")
    if not item_id:
        return False
    if item_id not in checked:
        route = routes.get(item_id, {})
        source = route_file(route) or Path("")
        expected = entry.get("source_hash")
        checked[item_id] = bool(expected and expected == route.get("source_hash")
                                and source.is_file() and sha256_file(source) == expected)
    return checked[item_id]


def collect(build: Path, *, revise_checked: bool = False, answer_files: list[Path] | None = None,
            text_dirs: list[Path] | None = None) -> dict[str, Any]:
    folder = build / FOLDER
    todo = {entry["key"]: entry for entry in load_jsonl(folder / "todo.jsonl")}
    results: dict[str, Any] = load_json(build / RESULTS) if (build / RESULTS).is_file() else {}
    rejected, by_item, answers = [], {}, {}
    reopened, checked_sources = {}, {}
    routes = load_json(build / "routes.json")
    for path in sorted(answer_files if answer_files is not None else folder.glob("answer-*.jsonl")):
        for record in load_jsonl(path):
            key = record.get("key")
            entry = todo.get(key)
            if entry is None and key in results:
                if not revise_checked:
                    continue  # Revisions outside the current plan must be explicitly requested.
                if key not in reopened:
                    reopened[key] = checked_entry(build, key, results[key], text_dirs or [build / "package-text"], checked_sources)
                entry = reopened[key]
            if (not entry or not original_matches(entry, routes, checked_sources)
                    or not record.get("review_digest")
                    or record.get("review_digest") != entry.get("review_digest")
                    or review_digest(entry, entry.get("source_hash", "")) != entry.get("review_digest")
                    or not all(isinstance(record.get(field, ""), str)
                               for field in ("missing", "text_errors", "pairing", "structure", "structured"))):
                rejected.append(record.get("key") or "（没有 key）")
                continue
            answers[entry["key"]] = record
    # A later answer revises the same page; do not append both drafts to its source text.
    for key, record in answers.items():
        entry = todo.get(key) or reopened[key]
        prior = dict(results.get(key) or {})
        missing = (record.get("missing") or "").strip()
        structure = (record.get("structure") or "").strip()
        dimension_drawing = structure == "尺寸图"
        if dimension_drawing:
            missing = "\n".join(line for line in missing.splitlines() if not is_drawing_dimension_line(line)).strip()
        structured, refused = laid_out(record.get("structured") or "", entry.get("text", "") + "\n" + missing)
        drawing_model = clean_note(record.get("drawing_model", "")) or "型号待确认"
        drawing_name = clean_note(record.get("structured", "")) or "尺寸图"
        # A label, not a transcription: no dimension text is copied or validated.
        drawing_caption = f"{drawing_model} 的{drawing_name}" if dimension_drawing else ""
        results[key] = {"item_id": entry["item_id"], "unit": entry["unit"], "page": entry["page"],
                        "reasons": entry["reasons"], "added": bool(missing), "draft": entry.get("draft", ["文字层"]),
                        "source_hash": entry.get("source_hash", ""), "review_digest": entry["review_digest"],
                        "image": entry.get("image", ""),
                        "text_errors": "" if dimension_drawing else clean_note(record.get("text_errors", "")),
                        "pairing": "" if dimension_drawing else clean_note(record.get("pairing", "")),
                        "unclear": False if dimension_drawing else bool(record.get("unclear")),
                        "structure": structure if structure in STRUCTURES | {"尺寸图"} else "",
                        "structured": structured if structure in STRUCTURES else "", "structured_refused": refused,
                        "dimension_drawing": dimension_drawing, "drawing_model": drawing_model if dimension_drawing else "",
                        "drawing_model_confirmed": dimension_drawing and drawing_model != "型号待确认",
                        "drawing_name": drawing_name if dimension_drawing else "",
                        "drawing_caption": drawing_caption}
        if dimension_drawing and isinstance(record.get("drawing_picture_ids"), list):
            # A mixed page may contain photographs too. Only explicitly selected
            # embedded images change kind; its whole-page drawing preview is kept.
            results[key]["drawing_picture_ids"] = [name for name in record["drawing_picture_ids"] if isinstance(name, str)]
        if dimension_drawing and isinstance(record.get("drawing_figure_indexes"), list):
            results[key]["drawing_figure_indexes"] = [n for n in record["drawing_figure_indexes"]
                                                       if isinstance(n, int) and not isinstance(n, bool) and n > 0]
        if dimension_drawing and record.get("preserve_non_drawing_review"):
            # Classifying the illustration must not discard a previously reviewed
            # parameter table or silently resolve its outstanding customer question.
            supplement = prior.get("non_drawing_review") or (prior if prior.get("structure") == "表格" else {})
            if supplement:
                results[key]["non_drawing_review"] = supplement
                results[key]["unclear"] = bool(supplement.get("unclear"))
        if missing or key in reopened:
            # A locator of its own: on a page MinerU read, MinerU's "page N ocr" must not swallow it.
            by_item.setdefault(entry["item_id"], []).append(
                {"locator": f"{entry['unit']} {entry['page']} check", "text": missing, "engine": "ai", "checked": True})
        if dimension_drawing:
            by_item.setdefault(entry["item_id"], []).append(
                {"locator": f"{entry['unit']} {entry['page']} drawing", "text": drawing_caption,
                 "engine": "ai", "checked": True, "dimension_drawing": True,
                 **({"drawing_figure_indexes": results[key]["drawing_figure_indexes"]}
                    if "drawing_figure_indexes" in results[key] else {}),
                 "drawing_model_confirmed": drawing_model != "型号待确认"})
    store_ai_units(build, by_item)
    write_json(build / RESULTS, results)
    left = len(set(todo) - set(results))
    return {"collected": len(results), "revised": sum(key in reopened for key in answers),
            "added_text": sum(bool(u["text"]) for units in by_item.values() for u in units), "rejected": rejected, "left": left}


def main() -> int:
    parser = argparse.ArgumentParser(description="Check extracted text against the pages themselves.")
    parser.add_argument("command", choices=["plan", "collect", "migrate"])
    parser.add_argument("--out", required=True, help="Run directory")
    parser.add_argument("--package", action="append", default=[], help="Preparation package; repeat (plan/migrate)")
    parser.add_argument("--text-dir", action="append", default=[], help="Extracted text units; repeat (plan/migrate)")
    parser.add_argument("--config", help="kb-config.json")
    parser.add_argument("--revise-checked", action="store_true", help="Explicitly recheck answers for already accepted pages (collect)")
    parser.add_argument("--answer-file", action="append", help="Only collect this answer file; repeat for several files")
    parser.add_argument("--include-page", action="append", help="Explicit extra visual-check key item|page N (plan); validates original hash and page bounds")
    parser.add_argument("--dry-run", action="store_true", help="Preview legacy review migration without writing (migrate)")
    args = parser.parse_args()
    if not run_lock(Path(args.out).resolve(), f"page_check.py {args.command}"):
        return 3
    build = Path(args.out).resolve() / BUILD_DIRECTORY
    if args.command == "plan":
        if not args.package:
            parser.error("plan 要指定 --package")
        dirs = [Path(d).resolve() for d in args.text_dir] or [build / "package-text"]
        report = plan(build, args.package, load_config(Path(args.config) if args.config else None), dirs, args.include_page)
        # Old full-page transcripts on drawing pages, to split by choosing lines (split_reviews.py).
        report["to_split"] = split_reviews.plan(build) if has_legacy_reviewed_pages(build) else 0
    elif args.command == "migrate":
        if not args.package:
            parser.error("migrate 要指定 --package")
        dirs = [Path(d).resolve() for d in args.text_dir] or [build / "package-text"]
        report = migrate(build, args.package, dirs, dry_run=args.dry_run)
    else:
        report = collect(build, revise_checked=args.revise_checked,
                         answer_files=[Path(p).resolve() for p in args.answer_file] if args.answer_file else None,
                         text_dirs=[Path(d).resolve() for d in args.text_dir] if args.text_dir else None)
        if has_legacy_reviewed_pages(build):
            try:
                report["split"] = split_reviews.collect(build)
            except ValueError as problem:
                report["split"] = {"rejected": str(problem).splitlines()[1:]}
                report.setdefault("rejected", []).extend(report["split"]["rejected"])
        else:
            report["split"] = {"split": 0, "drawing_only": 0, "unsplittable": 0, "rejected": []}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.command in {"plan", "migrate"}:
        return 0  # Without PyMuPDF the pipeline goes on; verify says the check was not possible.
    return 0 if not report.get("rejected") else 1


if __name__ == "__main__":
    sys.exit(main())
