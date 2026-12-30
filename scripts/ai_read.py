#!/usr/bin/env python3
"""When MinerU cannot be used, let the model read page pictures, and mark what it read.

export  renders every page that has no text yet (PDF pages, image-only slides) and every
        picture file held for review, and writes the reading rules.
collect checks the answers and stores them beside MinerU's results, one unit per page,
        marked engine "ai". The pipeline publishes them with ⚠, like any unchecked reading.

Nothing leaves the machine here: the pictures are read by the model already doing the work.
MinerU's reading wins wherever both exist.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import date
from pathlib import Path
from typing import Any

from kb_common import (BUILD_DIRECTORY, MANIFEST_NAME, asset_file, expand_packages, load_json, load_jsonl, load_package,
                       long_path, remaining_ocr_pages, run_lock, sha256_file, write_json, write_text)
from samples import image_method, load_decisions, unreadable_method


FOLDER = "ai-read"
OCR_DIRECTORY = "mineru-units"
PICTURES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
DPI = 110
MAX_PREVIEW_EDGE = 3000
RULES = """# AI 读图规则

这些页面或图片没有可提取的文字，MinerU 也没识别。hold/no_extractable_content 的 PDF 只在原件哈希一致且样例 gate 放行时导出。请你逐张看图，把图里看得到的文字转写下来。

1. 只抄图里的字，逐字照抄，保留原来的大小写、拼写错误和换行；不翻译、不概括、不补充。
   - **证书、资质、检测报告、参数截图**必须完整逐字转写：证书名称、证书编号、获证主体全称、认证标准号、覆盖产品/范围、发证机构、初次获证/签发日期及有效期全部照抄，**严禁用一行摘要代替全文**。
2. 一页有好几款产品时，按款分段：款号和它旁边的特点放在同一段，段与段之间空一行。原图没写款号的，不要套用别款的。
3. 看不清的字写 [看不清]，不要猜。
4. 如果图片本身是尺寸图、工程图、安装图或三视图，不要转写尺寸、规格、孔位、角度等标注；
   只写 drawing_model（图上清楚可辨的型号；不能确认写“型号待确认”）和 drawing_name（如“外形及安装尺寸图”），
   kind 写“尺寸图”，text 留空，note 也不要记录图纸标注。尺寸以原图为准。
5. 普通图片里的正文、产品名称和说明照常逐字转写；若同图另有尺寸图，正文照常写入 text，图纸本身不转写。
6. 价格、客户名也照抄，后面的规则会删掉；不要自己判断删哪些。
7. 产品图里屏幕上显示的示例画面（航班信息屏、示例菜单、促销语、示例广告、桌面截图）和零部件铭牌、
   机身标签上的小字不转写：那是展示用的画面或别家零件的标识，不是这份资料的内容。

每张图写一行 JSON，存成本目录下的 answer-001.jsonl（可以分几个文件）：

    {"key": "<todo.jsonl 里的 key>", "text": "转写的文字", "note": "",
     "kind": "", "drawing_model": "", "drawing_name": ""}

写完运行 `ai_read.py collect --out <运行目录>`，再重跑流水线。转写的内容会标 ⚠“AI 读图，待核对”。
"""


def package_files(packages: list[str]) -> dict[str, dict[str, Any]]:
    found = {}
    for root in expand_packages(packages):
        for asset in load_package(root)["assets"]:
            if asset.get("path"):
                found[asset["item_id"]] = {**asset, "file": asset_file(root, asset)}
    return found


def pdf_of(path: Path, build: Path, key: str) -> Path | None:
    """PDFs are read as they are; slides are converted once with LibreOffice."""
    if path.suffix.casefold() == ".pdf":
        return path
    from extract_package_text import convert
    try:
        return convert(path, "pdf", build / "converted", key, 600)
    except Exception:  # No LibreOffice: the slide cannot be pictured here.
        return None


def export(build: Path, packages: list[str]) -> dict[str, Any]:
    try:
        import pymupdf  # type: ignore[import-not-found]
    except ImportError:
        return {"ok": False, "reason": "要先安装 PyMuPDF：python -m pip install pymupdf"}
    routes = load_json(build / "routes.json")
    # A drawing PDF is intentionally an image asset, not a missing-text document.  Read the
    # current run config (the build copy may belong to an earlier run) so export cannot turn it
    # into an AI transcript before extract_blocks has routed it to media.
    config_path = build.parent / "kb-config.json"
    config = load_json(config_path) if config_path.is_file() else {}
    drawing_items = set(config.get("drawing_items", []))
    files = package_files(packages)
    folder = build / FOLDER
    pictures = folder / "pages"
    pictures.mkdir(parents=True, exist_ok=True)
    todo, skipped = [], []
    decisions = load_decisions(build)
    gate_path = build / "sample-gate.json"
    # Pictures of a kind nobody has confirmed yet: only the sample is read now.
    allowed = set(load_json(gate_path)["allowed"]) if gate_path.is_file() else None
    for item_id, route in sorted(routes.items()):
        asset = files.get(item_id)
        if not asset or not Path(long_path(asset["file"])).is_file():
            continue
        if allowed is not None and item_id not in allowed:
            continue
        name = route.get("display_name") or asset["file"].name
        if item_id in drawing_items:
            continue
        if route.get("route") == "hold" and route.get("reason") == "image_needs_review" and asset["file"].suffix.casefold() in PICTURES:
            if image_method(decisions, item_id)[0] == "reducto":
                continue  # Chosen to be read by Reducto (reducto_ocr.py run).
            if image_method(decisions, item_id)[0] == "mineru":
                # MinerU reads it first (mineru_ocr.py run); page_check.py then has the model check it.
                # When MinerU cannot be used, set the picture back to the model in the plan page.
                skipped.append(f"{name}：按 MinerU 先读，运行 mineru_ocr.py run 后在看图核对里复核")
                continue
            target = pictures / f"{item_id}-p1{asset['file'].suffix.casefold()}"
            expected = route.get("source_hash")
            if expected and sha256_file(asset["file"]) != expected:
                skipped.append(f"{name}：图片已变更，请重新初筛")
                continue
            shutil.copyfile(long_path(asset["file"]), target)
            image_key = f"{item_id}|1"
            if route.get("fact_image") and expected:
                image_key = f"{item_id}@{expected}|1"
            todo.append({"key": image_key, "source_hash": expected, "item_id": item_id, "page": 1, "name": name, "image": str(target)})
            continue
        held_pdf = (route.get("route") == "hold" and route.get("reason") == "no_extractable_content"
                    and asset["file"].suffix.casefold() == ".pdf")
        if route.get("route") == "hold" and route.get("reason") == "no_extractable_content" and not held_pdf:
            skipped.append(f"{name}：当前只支持无文字层 PDF 的 AI 读图")
            continue
        if held_pdf and unreadable_method(decisions, item_id)[0] == "reducto":
            skipped.append(f"{name}：这份文件指定 Reducto，等 Reducto 读完再抽查")
            continue
        pages = remaining_ocr_pages(build, item_id, route.get("ocr_pages") or []) if route.get("route") == "kb" else []
        if not held_pdf and not pages:
            continue
        if held_pdf:
            expected_hash = route.get("source_hash")
            if not expected_hash or asset.get("source_hash") != expected_hash or sha256_file(asset["file"]) != expected_hash:
                skipped.append(f"{name}：原件哈希不匹配，未导出")
                continue
        source = pdf_of(asset["file"], build, asset["source_hash"][:16])
        if source is None:
            skipped.append(f"{name}：没装 LibreOffice，幻灯片没法画成图")
            continue
        # Slides keep their own locator, so what was read lands under the right slide.
        unit = "slide" if asset["file"].suffix.casefold() in {".pptx", ".ppt"} else "page"
        with pymupdf.open(long_path(source)) as document:
            if held_pdf:
                pages = list(range(1, document.page_count + 1))
            for page in pages:
                if page > document.page_count:
                    continue
                target = pictures / f"{item_id}-p{page}.png"
                page_rect = document[page - 1].rect
                scale = min(DPI / 72, MAX_PREVIEW_EDGE / max(page_rect.width, page_rect.height))
                document[page - 1].get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).save(str(target))
                todo.append({"key": f"{item_id}|{page}", "item_id": item_id, "page": page, "unit": unit, "name": name, "image": str(target)})
    with (folder / "todo.jsonl").open("w", encoding="utf-8", newline="\n") as handle:
        for entry in todo:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    write_text(folder / "README.md", RULES)
    return {"ok": True, "pictures": len(todo), "files": len({t["item_id"] for t in todo}), "folder": str(folder), "skipped": skipped}


def collect(build: Path) -> dict[str, Any]:
    folder = build / FOLDER
    todo = {entry["key"]: entry for entry in load_jsonl(folder / "todo.jsonl")}
    routes = load_json(build / "routes.json")
    already_collected: set[str] = set()
    for item_id, route in routes.items():
        path = build / OCR_DIRECTORY / f"{item_id}.json"
        if not path.is_file():
            continue
        record = load_json(path)
        if record.get("source_hash") != route.get("source_hash"):
            continue
        for unit in record.get("units", []):
            match = re.fullmatch(r"(?:page|slide) ([1-9]\d*) ocr", unit.get("locator", ""))
            if unit.get("engine") == "ai" and match:
                already_collected.add(f"{item_id}|{match.group(1)}")
                already_collected.add(f"{item_id}@{record.get('source_hash')}|{match.group(1)}")
    answers, rejected = {}, []
    for path in sorted(folder.glob("answer-*.jsonl")):
        for record in load_jsonl(path):
            if record.get("key") not in todo and record.get("key") in already_collected:
                continue
            if record.get("key") not in todo or not isinstance(record.get("text"), str):
                rejected.append(record.get("key") or "（没有 key）")
                continue
            answers[record["key"]] = record
    by_item: dict[str, list[dict[str, Any]]] = {}
    for key, record in answers.items():
        entry = todo[key]
        if entry.get("source_hash") and entry["source_hash"] != routes.get(entry["item_id"], {}).get("source_hash"):
            rejected.append(f"{key}：原图已更换，须重新导出")
            continue
        dimension_drawing = record.get("kind") == "尺寸图"
        model = (record.get("drawing_model") or "").strip() or "型号待确认"
        name = (record.get("drawing_name") or "").strip() or "尺寸图"
        caption = f"{model} 的{name}" if dimension_drawing else ""
        unit = {"locator": f"{entry.get('unit', 'page')} {entry['page']} {'drawing' if dimension_drawing else 'ocr'}",
                "text": caption or record["text"].strip(), "engine": "ai"}
        if dimension_drawing:
            unit.update(dimension_drawing=True, drawing_model_confirmed=model != "型号待确认")
        if not unit["text"]:
            unit["empty"] = True  # Looked at and found no words: no longer waiting.
        by_item.setdefault(entry["item_id"], []).append(unit)
    store_ai_units(build, by_item)
    return {"collected": len(answers), "files": len(by_item), "rejected": rejected, "left": len(set(todo) - set(answers))}


def store_ai_units(build: Path, by_item: dict[str, list[dict[str, Any]]]) -> None:
    """Put what the model read beside MinerU's results; MinerU's reading of a page wins."""
    routes = load_json(build / "routes.json")
    for item_id, units in by_item.items():
        path = build / OCR_DIRECTORY / f"{item_id}.json"
        record = load_json(path) if path.is_file() else {"item_id": item_id, "source": "ai",
                                                         "source_hash": routes.get(item_id, {}).get("source_hash", "")}
        current = routes.get(item_id, {}).get("source_hash")
        if routes.get(item_id, {}).get("fact_image") and current and record.get("source_hash") != current:
            record = {"item_id": item_id, "source": "ai", "source_hash": current}
        taken = {u["locator"] for u in record.get("units", []) if u.get("engine") != "ai"}
        kept = [u for u in record.get("units", []) if u.get("engine") != "ai" or u["locator"] not in {n["locator"] for n in units}]
        record["units"] = sorted(kept + [u for u in units if u["locator"] not in taken
                                         and (u.get("text", "").strip() or u.get("empty"))],
                                 key=lambda u: int(u["locator"].split()[1]) if u["locator"].split()[1].isdigit() else 0)
        record["ai_read_at"] = date.today().isoformat()
        write_json(path, record)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read page pictures with the model when MinerU is not available.")
    parser.add_argument("command", choices=["export", "collect"])
    parser.add_argument("--out", required=True, help="Run directory")
    parser.add_argument("--package", action="append", default=[], help="Preparation package; repeat (export)")
    args = parser.parse_args()
    if not run_lock(Path(args.out).resolve(), f"ai_read.py {args.command}"):
        return 3
    build = Path(args.out).resolve() / BUILD_DIRECTORY
    if args.command == "export":
        if not args.package:
            parser.error("export 要指定 --package")
        report = export(build, args.package)
    else:
        report = collect(build)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok", True) and not report.get("rejected") else 1


if __name__ == "__main__":
    sys.exit(main())
