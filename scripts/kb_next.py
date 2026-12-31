#!/usr/bin/env python3
"""Stage-by-stage build navigator: fast Stage-1 auto-routing + D-class pre-triage + 5-stage disk checkpoints.

Designed so a newcomer never has to remember CLI flags or manually inspect every sample/D-class file,
and an AI agent never runs a multi-hour single conversation that loses context:

  Stage 1 (plan / apply-plan): Inspect manifest + quick PDF/PPT layout scan (no extraction/curation).
      Auto-routes regular Word-like PDFs -> MinerU (free) and PPT/catalog/design-heavy PDFs -> Reducto.
      Surfaces all undecided D-class files and unhandled/special files (archives, drawings, media) upfront.
      One confirmation writes sample-decisions.json + d_keep/d_drop/ask_client + MinerU/Reducto approval.
  Stage 2 (extract):  Batch MinerU/Reducto OCR + pipeline through source layer & page-check todo.
  Stage 3 (page_check): Complete all page-check items in one stage, flushing collect every 20-30 pages
      so an interrupted run resumes from the exact remaining pages with zero repeated work.
  Stage 4 (governance): Agent auto-digests all decidable CUS/MAT/ANM and generates BOTH internal-decision HTML
      and customer-confirmation HTML together.
  Stage 5 (curate_publish): Write curation pages & brief card (flushing per topic), independent readthrough,
      publish to vault, and report final unhandled-files inventory.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from collections import Counter
from contextlib import redirect_stdout
from datetime import date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from build_progress import (INPUT_DIGEST_CACHE, PIPELINE_CHECKPOINT, RECEIPT_PATH, VERIFY_REPORT, batch_id, curation_inputs,
                            extracted_inputs, file_digest, output_digests, package_digests,
                            package_input_digests, routing_inputs)
from extract_blocks import (AUDIO_FILES, DESIGN_FILES, DRAWING_MAX_PAGES, DRAWING_NAME, NOT_DRAWING,
                            PICTURE_FILES, VIDEO_FILES, configured_route, format_pairs, is_catalog)
from kb_common import (BUILD_DIRECTORY, MANIFEST_NAME, TRIAGE_NAME, asset_file, canonical_path, expand_packages,
                       file_extension, is_light_mode, is_screen_record, load_config, load_json, load_jsonl, load_package,
                       long_path, path_uri, remaining_ocr_pages, run_lock, shared_unc, unapproved_d, write_json, write_text)
from mineru_client import probe as probe_mineru
from extend_client import KEY_PAGE as EXTEND_KEY_PAGE, PRICING_PAGE as EXTEND_PRICING_PAGE, probe as probe_extend
from reducto_client import KEY_PAGE as REDUCTO_KEY_PAGE, PRICING_PAGE as REDUCTO_PRICING_PAGE, probe as probe_reducto
from samples import (CONFIRMED, DECISIONS, FILE_PREFIX, METHODS, PAGED_KINDS,
                     STRUCTURE_PREFIX, TYPES, held_image, image_method, IMAGE_KIND, kind_of, load_decisions,
                     sync_reducto_primary, unreadable)


ARCHIVES = {".zip", ".rar", ".7z", ".tar", ".gz"}
PROCESSED_ARCHIVE_REASONS = {
    "archive_already_extracted", "duplicate_archive", "program_archive",
    "empty_archive", "unpacked_archive", "media_archive", "embedded_package_archive",
}
PLAN_JSON = "stage1-plan.json"
PLAN_MD = "stage1-plan.md"
STAGE4_MARKER = "stage4-done.json"
# Layout thresholds for quick PyMuPDF inspection (no full text extraction).
LANDSCAPE_RATIO = 1.12
LARGE_IMAGE_SHARE = 0.04
DENSE_DRAWINGS = 80
SHORT_TEXT_CHARS = 250
# A short datasheet (<= 3 pages) whose every page carries a real text layer goes to MinerU's free quota,
# even when a cover photo or a curve page makes it look visual. Scans and brochures stay with Reducto.
SHORT_DATASHEET_PAGES = 3
TEXT_PAGE_MIN_CHARS = 20


def count_pptx_slides(path: Path) -> int | None:
    try:
        with zipfile.ZipFile(long_path(path)) as zf:
            slides = [n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
            return len(slides) if slides else None
    except (OSError, zipfile.BadZipFile):
        return None


def inspect_pdf_layout(path: Path) -> dict[str, Any]:
    """Quickly inspect PDF page count and visual/design complexity on up to 6 sampled pages."""
    try:
        import pymupdf as fitz  # PyMuPDF
    except ImportError:
        try:
            import fitz
        except ImportError:
            try:
                from pypdf import PdfReader
                reader = PdfReader(str(long_path(path)))
                return {"pages": len(reader.pages), "landscape_ratio": 0.0, "visual_ratio": 0.0, "inspected": False}
            except Exception:
                return {"pages": None, "landscape_ratio": 0.0, "visual_ratio": 0.0, "inspected": False}

    try:
        doc = fitz.open(str(long_path(path)))
    except Exception as exc:
        return {"pages": None, "landscape_ratio": 0.0, "visual_ratio": 0.0, "inspected": False, "error": str(exc)}

    try:
        total = len(doc)
        if total == 0:
            return {"pages": 0, "landscape_ratio": 0.0, "visual_ratio": 0.0, "inspected": True}
        sample_count = min(total, 6)
        indices = sorted({round(i * (total - 1) / max(sample_count - 1, 1)) for i in range(sample_count)})
        landscape = 0
        visual = 0
        text_chars = 0
        text_pages = 0
        for idx in indices:
            page = doc[idx]
            rect = page.rect
            area = (rect.width * rect.height) or 1.0
            if rect.width > rect.height * LANDSCAPE_RATIO:
                landscape += 1
            text_len = len((page.get_text("text") or "").strip())
            text_chars += text_len
            text_pages += text_len >= TEXT_PAGE_MIN_CHARS
            large_imgs = sum(
                1 for img in page.get_image_info()
                if (img["bbox"][2] - img["bbox"][0]) * (img["bbox"][3] - img["bbox"][1]) > area * LARGE_IMAGE_SHARE
            )
            drawings = len(page.get_drawings())
            # Design-heavy page: multiple large images, dense vector design elements, or mixed image + short caption.
            # A portrait full-page scan (1 image, <20 chars) or plain sparse text page stays with MinerU.
            if large_imgs >= 2 or drawings >= DENSE_DRAWINGS or (large_imgs >= 1 and 20 <= text_len < SHORT_TEXT_CHARS):
                visual += 1
        return {
            "pages": total,
            "landscape_ratio": round(landscape / len(indices), 2),
            "visual_ratio": round(visual / len(indices), 2),
            "text_chars": text_chars,
            # Every sampled page has text and there is a real amount of it: a native text layer, not a scan.
            "native_text": text_pages == len(indices) and text_chars / len(indices) >= SHORT_TEXT_CHARS,
            "inspected": True,
        }
    finally:
        doc.close()


def is_drawing_pdf(relpath: str, item_id: str, pages: int | None, config: dict[str, Any]) -> bool:
    """Whole drawing/CAD/dimension PDFs go straight to 90_素材 as images, never to Reducto/MinerU."""
    if item_id in set(config.get("not_drawing_items") or []):
        return False
    if item_id in set(config.get("drawing_items") or []):
        return True
    named = " ".join(Path(relpath).parts[-3:])
    if NOT_DRAWING.search(named):
        return False
    if pages is not None and pages > DRAWING_MAX_PAGES:
        return False
    return bool(DRAWING_NAME.search(named))


def recommend_method(path: Path | None, suffix: str, catalog: bool, relpath: str = "",
                     item_id: str = "", config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Recommend mineru vs reducto vs asset vs local based on file type and quick layout features."""
    if suffix in {".pptx", ".ppt"}:
        pages = count_pptx_slides(path) if (path and path.is_file() and suffix == ".pptx") else None
        return {"method": "reducto", "pages": pages, "reason": "PPT 排版与图文自由度高，适合 Reducto"}
    if suffix == ".pdf":
        layout = inspect_pdf_layout(path) if (path and path.is_file()) else {"pages": None, "landscape_ratio": 0.0, "visual_ratio": 0.0, "inspected": False}
        if is_drawing_pdf(relpath, item_id, layout.get("pages"), config or {}):
            return {"method": "asset", "pages": 0, "reason": "尺寸图/CAD 图纸类 PDF，直接转图存入 90_素材，不上传 Reducto/MinerU", "layout": layout}
        if layout.get("error"):
            return {"method": "mineru", "pages": None, "reason": f"PDF 预检异常（{layout['error']}），默认先列 MinerU", "error": layout["error"]}
        if catalog:
            return {"method": "reducto", "pages": layout["pages"], "reason": "产品画册/宣传册 PDF，图文排版复杂，适合 Reducto", "layout": layout}
        if (layout.get("native_text") and layout["pages"] and layout["pages"] <= SHORT_DATASHEET_PAGES
                and layout["landscape_ratio"] < 0.4):
            return {"method": "mineru", "pages": layout["pages"],
                    "reason": "短页规格书且有原生文字层，优先走 MinerU 免费额度",
                    "layout": layout}
        if layout["landscape_ratio"] >= 0.4 or layout["visual_ratio"] >= 0.45:
            return {"method": "reducto", "pages": layout["pages"],
                    "reason": f"设计/图文页占比高（横版 {int(layout['landscape_ratio']*100)}%、图文/低字 {int(layout['visual_ratio']*100)}%），适合 Reducto",
                    "layout": layout}
        return {"method": "mineru", "pages": layout["pages"],
                "reason": "版式较规整（类 Word 转 PDF / 规格书），适合 MinerU 免费额度",
                "layout": layout}
    if suffix in PICTURE_FILES:
        return {"method": "ai", "pages": 1, "reason": "单张图片默认 AI 看图读取（不调用 MinerU/Reducto；图片会发给当前 AI 服务）"}
    return {"method": "local", "pages": 0, "reason": "本地直接读取（不调用 MinerU/Reducto）"}


def load_triage_map(packages: list[Path]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for pkg in packages:
        path = pkg / TRIAGE_NAME
        if path.is_file():
            for item in load_json(path).get("items", []):
                found[item["item_id"]] = item
    return found


def _existing_cached_method(build: Path, item_id: str, source_hash: str) -> tuple[str, str] | None:
    """Reuse an existing unchanged extraction/OCR cache so incremental merges do not re-route old files."""
    if not source_hash:
        return None
    for engine, folder, label in (
        ("reducto", build / "reducto-units", "复用已有 Reducto 缓存（原文件未变，不重复计费）"),
        ("mineru", build / "mineru-units", "复用已有 MinerU 缓存（原文件未变）"),
    ):
        cache = folder / f"{item_id}.json"
        if not cache.is_file():
            continue
        try:
            rec = load_json(cache)
        except Exception:
            continue
        if rec.get("source_hash") == source_hash and rec.get("units"):
            src = str(rec.get("source") or engine).strip()
            if src == "ai":
                return "ai", "复用已有 AI 看图缓存（原文件未变）"
            if src == engine:
                return engine, label
    pkg_cache = build / "package-text" / f"{item_id}.json"
    if pkg_cache.is_file():
        try:
            rec = load_json(pkg_cache)
        except Exception:
            rec = {}
        if rec.get("source_hash") == source_hash and rec.get("status") == "read_ok" and rec.get("units"):
            return "local", "复用已有本地文字层提取缓存（原文件未变）"
    return None


def build_stage1_plan(packages: list[Path], out: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Scan manifests + quick PDF/PPT layout to produce Stage 1 routing, D-class list, and unhandled inventory."""
    packages = expand_packages(packages, config.get("drive_mappings"))
    all_assets: dict[str, tuple[Path, dict[str, Any]]] = {}
    raw_assets: dict[str, dict[str, Any]] = {}
    for pkg in packages:
        for asset in load_package(pkg)["assets"]:
            all_assets[asset["item_id"]] = (pkg, asset)
            raw_assets[asset["item_id"]] = asset

    twins = format_pairs(raw_assets)
    triage_map = load_triage_map(packages)
    screen_asks: dict[str, str] = {}
    for pkg in packages:
        ask_file = pkg / "审计记录" / "ask_client.json"
        if ask_file.is_file():
            try:
                data = load_json(ask_file)
                if isinstance(data, dict):
                    for k, v in data.items():
                        if k and str(v or "").strip() and k not in screen_asks:
                            screen_asks[k] = str(v).strip()
            except Exception:
                pass
    mineru_state = probe_mineru()
    reducto_state = probe_reducto()
    extend_state = probe_extend()
    reducto_ok = bool(reducto_state.get("ok"))
    extend_ok = bool(extend_state.get("ok"))
    layout_ok = reducto_ok or extend_ok
    default_layout_engine = "reducto" if reducto_ok else ("extend" if extend_ok else "ai")

    routed_files: list[dict[str, Any]] = []
    d_undecided: list[dict[str, Any]] = []
    unhandled: dict[str, list[dict[str, Any]]] = {
        "errors": [],
        "archives": [],
        "processed_archives": [],
        "d_undecided": [],
        "images_to_read": [],
        "twins_skipped": [],
        "media_kept": [],
        "dropped": [],
    }

    for item_id, (pkg, asset) in sorted(all_assets.items(), key=lambda kv: (kv[1][1].get("path") or kv[0]).casefold()):
        rel = asset.get("path") or asset.get("source_relpath") or asset.get("display_name") or ""
        name = Path(rel).name or asset.get("display_name") or item_id
        suffix = file_extension(name)
        file_path = asset_file(pkg, {**asset, "path": rel}) if rel else None
        route = configured_route(asset, config)
        triage = triage_map.get(item_id, {})
        screening_reason = "；".join(t for t in (triage.get("summary"), triage.get("required_follow_up")) if t)

        decision = asset.get("decision") or route.get("decision") or ""
        screen_reason = asset.get("screen_reason") or ""
        if suffix in ARCHIVES:
            if asset.get("copy_status") == "in_place" and screen_reason in PROCESSED_ARCHIVE_REASONS:
                unhandled["processed_archives"].append({
                    "item_id": item_id, "name": name, "folder": Path(rel).parent.as_posix(),
                    "decision": decision, "reason": screen_reason, "note": asset.get("screen_note") or "",
                })
                continue
            entry = {"item_id": item_id, "name": name, "folder": Path(rel).parent.as_posix(),
                     "decision": decision, "reason": asset.get("screen_note") or screening_reason or "压缩包未自动展开",
                     "file_path": str(file_path) if file_path else "",
                     "file_uri": path_uri(file_path) if file_path else ""}
            unhandled["archives"].append(entry)
            if decision == "D" and route.get("reason") == "unresolved_item":
                d_undecided.append({**entry, "kind": "archive", "pages": 0, "recommended_method": "drop",
                                    "ask_client_hint": screen_asks.get(item_id, ""),
                                    "hint": "压缩包：建议先确认是否需要解压补筛，否则丢弃 (drop)"})
            continue

        if item_id in twins:
            unhandled["twins_skipped"].append({"item_id": item_id, "name": name, "reason": "已有同名 Word/PPT 原稿，自动跳过 PDF 副本"})
            continue

        if decision == "D" and route.get("reason") == "unresolved_item":
            catalog = is_catalog(asset, route.get("tier", "T2"), config.get("doc_titles", {}))
            rec = (recommend_method(file_path, suffix, catalog, relpath=rel, item_id=item_id, config=config)
                   if suffix in {".pdf", ".pptx", ".ppt"} else {"method": "local", "pages": 0, "reason": ""})
            ask_hint = screen_asks.get(item_id, "")
            if ask_hint:
                hint = f"初筛已标需客户确认 (ask_client)：{ask_hint}"
            elif name.startswith("~$") or name == ".DS_Store":
                hint = "系统/Office 临时文件：建议丢弃 (drop)"
            elif rec["method"] == "asset":
                hint = "尺寸图/CAD 图纸 PDF：捞回后直接转图存入 90_素材，不上传 Reducto/MinerU（需确认展示边界时选 ask_client）"
            elif suffix in PICTURE_FILES | DESIGN_FILES | VIDEO_FILES | AUDIO_FILES:
                hint = "图片/设计稿/音视频：如属公司资料建议捞回进素材库 (keep)"
            else:
                hint = "文档：AI 需快速初判是否捞回入库 (keep)、丢弃 (drop) 或问客户 (ask_client)"
            rec_method = rec["method"]
            rec_reason = rec.get("reason", "")
            orig_method = ""
            if rec_method == "reducto" and not layout_ok:
                orig_method = "reducto"
                rec_method = "ai"
                rec_reason = f"{rec_reason}（本机未配 Extend/Reducto API，默认改由 AI 自己处理）"
            item = {
                "item_id": item_id, "name": name, "folder": Path(rel).parent.as_posix(),
                "suffix": suffix or "无扩展名", "pages": rec.get("pages"),
                "recommended_method": rec_method, "method_reason": rec_reason,
                "screening": screening_reason, "hint": hint,
                "ask_client_hint": ask_hint,
                "file_path": str(file_path) if file_path else "",
                "file_uri": path_uri(file_path) if file_path else "",
            }
            if orig_method:
                item["original_method"] = orig_method
            d_undecided.append(item)
            unhandled["d_undecided"].append(item)
            continue

        if route["route"] == "kb":
            if file_path and not file_path.is_file():
                unhandled["errors"].append({"item_id": item_id, "name": name, "reason": f"初筛包中找不到文件：{rel}"})
                continue
            catalog = is_catalog(asset, route.get("tier", "T2"), config.get("doc_titles", {}))
            kind = kind_of(name, "产品画册" if catalog else "", route.get("tier", ""))
            rec = recommend_method(file_path, suffix, catalog, relpath=rel, item_id=item_id, config=config)
            if rec["method"] == "asset":
                unhandled["media_kept"].append({"item_id": item_id, "name": name, "folder": Path(rel).parent.as_posix(),
                                                "reason": rec["reason"]})
                continue
            if rec.get("error"):
                unhandled["errors"].append({"item_id": item_id, "name": name, "reason": rec["error"]})
            method = rec["method"]
            reason = rec["reason"]
            orig_method = ""
            cached = _existing_cached_method(out / BUILD_DIRECTORY, item_id, str(asset.get("source_hash") or ""))
            if cached and method in {"mineru", "reducto", "ai"}:
                method, reason = cached
            elif method == "reducto" and not layout_ok:
                orig_method = "reducto"
                method = "ai"
                reason = f"{reason}（本机未配 Extend/Reducto API，默认改由 AI 自己处理）"
            entry_rec: dict[str, Any] = {
                "item_id": item_id, "name": name, "folder": Path(rel).parent.as_posix(),
                "kind": kind, "suffix": suffix, "method": method,
                "pages": rec.get("pages"), "reason": reason,
            }
            if orig_method:
                entry_rec["original_method"] = orig_method
            routed_files.append(entry_rec)
        elif route.get("reason") == "image_needs_review":
            unhandled["images_to_read"].append({"item_id": item_id, "name": name, "folder": Path(rel).parent.as_posix(),
                                                "reason": ("单张图片待识别：MinerU 先读（上传 MinerU），再由 AI 对照原图复核"
                                                           if mineru_state.get("ok") else
                                                           "单张图片待识别：MinerU 不可用，由 AI 看图读取（不上传 MinerU）")})
        elif route["route"] in {"media", "asset"} or suffix in DESIGN_FILES | VIDEO_FILES | AUDIO_FILES | PICTURE_FILES:
            unhandled["media_kept"].append({"item_id": item_id, "name": name, "folder": Path(rel).parent.as_posix(),
                                            "reason": route.get("reason") or "素材/音视频/设计稿按原件保留"})
        else:
            unhandled["dropped"].append({"item_id": item_id, "name": name, "decision": route.get("decision", ""),
                                         "reason": route.get("reason") or screening_reason or "初筛未入库"})

    mineru_files = [f for f in routed_files if f["method"] == "mineru"]
    reducto_files = [f for f in routed_files if f["method"] == "reducto"]
    ai_files = [f for f in routed_files if f["method"] == "ai"]
    local_files = [f for f in routed_files if f["method"] in {"local", "text"}]

    screen_records = [p for p in packages if is_screen_record(p)]
    screening_info: dict[str, Any] | None = None
    if screen_records:
        live_in_place = [a for a in raw_assets.values()
                         if a.get("copy_status") == "in_place" and a.get("screen_reason") != "source_missing"]
        dec_counts = Counter(a.get("decision") or "" for a in live_in_place)
        e_reasons = Counter(a.get("screen_reason") or "excluded" for a in live_in_place if a.get("decision") == "E")
        quotations_orders = [
            {"item_id": a["item_id"], "name": a.get("display_name") or a.get("path", ""),
             "relpath": a.get("source_relpath") or a.get("path", ""),
             "reason_code": a.get("screen_reason") or "", "note": a.get("screen_note") or ""}
            for a in sorted(live_in_place, key=lambda x: (x.get("source_relpath") or x["item_id"]).casefold())
            if a.get("decision") == "E" and a.get("screen_reason") in {"quotation", "order_finance"}
        ]
        screening_info = {
            "counts": {"A": dec_counts["A"], "D": dec_counts["D"], "E": dec_counts["E"]},
            "e_reasons": dict(e_reasons.most_common()),
            "quotations_orders": quotations_orders,
            "summary_paths": [shared_unc(p / "初筛说明.md") for p in screen_records if (p / "初筛说明.md").is_file()],
        }

    plan_data = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "packages": [shared_unc(p) for p in packages],
        "package_digests": package_digests(packages),
        "source_hashes": {iid: asset.get("source_hash") or "" for iid, asset in raw_assets.items()},
        **({"screening": screening_info} if screening_info else {}),
        "project_basics": {
            "project_id": config.get("project_id", ""),
            "company": config.get("company", ""),
            "websites": config.get("websites", []),
            "owner": config.get("owner", ""),
        },
        "credentials": {
            "mineru_ok": bool(mineru_state.get("ok")),
            "mineru_message": mineru_state.get("expiry", {}).get("message") if mineru_state.get("ok") else mineru_state.get("message", ""),
            "reducto_ok": reducto_ok,
            "reducto_message": reducto_state.get("message", ""),
            "extend_ok": extend_ok,
            "extend_message": extend_state.get("message", ""),
            "default_layout_engine": default_layout_engine,
        },
        "summary": {
            "routed_total": len(routed_files),
            "mineru_files": len(mineru_files),
            "mineru_pages": sum(f["pages"] or 0 for f in mineru_files),
            "mineru_unknown_pages": sum(1 for f in mineru_files if f["pages"] is None),
            "reducto_files": len(reducto_files),
            "reducto_pages": sum(f["pages"] or 0 for f in reducto_files),
            "reducto_unknown_pages": sum(1 for f in reducto_files if f["pages"] is None),
            "ai_files": len(ai_files),
            "ai_pages": sum(f["pages"] or 0 for f in ai_files),
            "ai_unknown_pages": sum(1 for f in ai_files if f["pages"] is None),
            "local_files": len(local_files),
            "d_undecided": len(d_undecided),
            "archives": len(unhandled["archives"]),
            "errors": len(unhandled["errors"]),
        },
        "routed_files": routed_files,
        "d_undecided": d_undecided,
        "unhandled": unhandled,
    }

    build = out / BUILD_DIRECTORY
    build.mkdir(parents=True, exist_ok=True)
    write_json(build / PLAN_JSON, plan_data)
    write_text(build / PLAN_MD, render_stage1_plan_md(plan_data))
    return plan_data


def render_stage1_plan_md(plan: dict[str, Any]) -> str:
    s = plan["summary"]
    cred = plan["credentials"]
    lines = [
        "# 阶段 1：建库预检、智能分流与未处理文件清点",
        "",
        f"生成时间：{plan['generated_at']}（仅预检与算页数，尚未提取正文和整理）。",
        "",
        "## 一、云端引擎分流汇总",
        "",
        f"- **MinerU（免费额度，规整 PDF）**：{s['mineru_files']} 份，共 **{s['mineru_pages']}** 页"
        + (f"（另有 {s['mineru_unknown_pages']} 份页数待定）" if s["mineru_unknown_pages"] else "")
        + f"；本机 Token：{cred['mineru_message']}",
        f"- **Reducto（按页计费，PPT / 画册 / 复杂设计排版）**：{s['reducto_files']} 份，共 **{s['reducto_pages']}** 页"
        + (f"（另有 {s['reducto_unknown_pages']} 份页数待定）" if s["reducto_unknown_pages"] else "")
        + f"；本机 Key：{cred['reducto_message']}（套餐/计费见 {REDUCTO_PRICING_PAGE} ，余额见 {REDUCTO_KEY_PAGE} ）",
        f"- **本地直读（Word / Excel / TXT / 单图）**：{s['local_files']} 份（不调用 MinerU/Reducto）",
        "- 注：若下方 D 类文件有捞回（`keep`）的 PDF/PPT，其页数需一并计入上述总页数再给用户确认。",
    ]
    if s.get("ai_files"):
        ai_line = (
            f"- **AI 自己处理（本地文字层 + 无字页 AI 看图，不调用 MinerU/Reducto；看图页会发给当前 AI 服务）**：{s['ai_files']} 份，共 **{s.get('ai_pages', 0)}** 页"
            + (f"（另有 {s['ai_unknown_pages']} 份页数待定）" if s.get("ai_unknown_pages") else "")
        )
        lines.insert(-1, ai_line)
    has_reducto_fallback = any(
        f.get("original_method") == "reducto"
        for f in (*plan.get("routed_files", []), *plan.get("d_undecided", []))
    )
    if (s["reducto_files"] or has_reducto_fallback) and not cred["reducto_ok"]:
        lines.append("- ℹ **提示**：本机未配置 Reducto Key，原本建议使用 Reducto 的画册/PPT 已默认改为 **AI 自己处理**（不调用 MinerU/Reducto、0 付费页；看图页仍会发给当前使用的 AI 服务，只有配置本地模型时才完全不出本机）；若想改用免费 MinerU 可在确认时加 `--fallback-mineru`，或配置 Key 后重跑预检。")
    if plan["routed_files"]:
        lines.extend(["", "| 文件 | 推荐方式 | 页数 | 分流依据 |", "| --- | --- | ---: | --- |"])
        for f in plan["routed_files"]:
            if f["method"] == "local":
                continue
            pg = str(f["pages"]) if f["pages"] is not None else "待定"
            lines.append(f"| {f['name']} | {METHODS.get(f['method'], f['method'])} | {pg} | {f['reason']} |")

    lines.extend(["", "## 二、D 类待初判文件（建议在阶段 1 顺手捞回可用资料）", ""])
    if plan["d_undecided"]:
        lines.append(f"共 **{len(plan['d_undecided'])}** 份未决定的 D 类文件。AI 应先快速初判（`keep` 捞回并计入本轮提取 / `drop` 丢弃 / `ask_client` 进第 4 阶段客户网页），再随分流表一起给用户确认：")
        lines.extend(["", "| item_id | 目录 | 文件名（点击打开原件） | 页数 | 若捞回推荐引擎 | 初筛说明 / 提示 |",
                      "| --- | --- | --- | ---: | --- | --- |"])
        for d in plan["d_undecided"]:
            pg = str(d["pages"]) if d.get("pages") is not None else "-"
            name_cell = f"[{d['name']}]({d['file_uri']})" if d.get("file_uri") else d["name"]
            note = d.get("ask_client_hint") or d.get("screening") or d.get("reason") or d.get("hint", "")
            lines.append(f"| `{d['item_id']}` | {d['folder']} | {name_cell} | {pg} | {d['recommended_method']} | {note} |")
    else:
        lines.append("- 无未决定的 D 类文件。")

    u = plan["unhandled"]
    lines.extend(["", "## 三、未处理 / 特殊文件清点", ""])
    if u["errors"]:
        lines.append(f"- 🔴 **异常/缺失（{len(u['errors'])} 份）**：" + "、".join(f"{e['name']}（{e['reason']}）" for e in u["errors"][:10]))
    if u.get("processed_archives"):
        lines.append(f"- ⚪ **已处理压缩包（{len(u['processed_archives'])} 个）**：已由初筛自动判定或解压，无需再手动解压")
    if u["archives"]:
        lines.append(f"- 🟡 **压缩包（{len(u['archives'])} 个，未自动展开）**：" + "、".join(a["name"] for a in u["archives"][:10]) + " — 请确认是否需要先解压补筛")
    if u["images_to_read"]:
        how = ("MinerU 先读（会上传 MinerU，免费），AI 再对照原图复核；确认本计划即同意上传这些图片"
               if plan.get("credentials", {}).get("mineru_ok") else "MinerU 不可用，由 AI 看图读取")
        lines.append(f"- 🟡 **待识别单张图片（{len(u['images_to_read'])} 张）**：{how}")
    if u["media_kept"]:
        lines.append(f"- ⚪ **音视频/设计稿/素材（{len(u['media_kept'])} 份）**：按规则保留原件，不入正文")
    if u["twins_skipped"]:
        lines.append(f"- ⚪ **同名 PDF 副本（{len(u['twins_skipped'])} 份）**：已有 Word/PPT 原稿，自动跳过")
    if u["dropped"]:
        lines.append(f"- ⚪ **初筛已排除（{len(u['dropped'])} 份）**：按初筛决定不入库")
    if not any(u.values()):
        lines.append("- 无未处理或特殊文件。")
    screening = plan.get("screening")
    if screening:
        sc = screening.get("counts", {})
        lines.extend(["", "## 四、初筛结果（原位记录）", "",
                      f"- **分类汇总**：A 纳入 **{sc.get('A', 0)}** / D 待定 **{sc.get('D', 0)}** / E 排除 **{sc.get('E', 0)}**"])
        if screening.get("e_reasons"):
            lines.append("- **E 类排除原因**：" + "、".join(f"`{k}` {v}" for k, v in screening["e_reasons"].items()))
        for sp in screening.get("summary_paths", []):
            lines.append(f"- **完整初筛说明**：[{sp}]({path_uri(Path(sp))})")
        qo = screening.get("quotations_orders") or []
        if qo:
            lines.extend(["", f"### 规则判 E 的订单/报价清单（共 {len(qo)} 份，如需纳入可在初筛清单 CSV 改回 A/D）", "",
                          "| item_id | 位置 | 原因 | 说明 |", "| --- | --- | --- | --- |"])
            for item in qo[:50]:
                lines.append(f"| `{item['item_id']}` | {item['relpath']} | `{item['reason_code']}` | {item.get('note', '')} |")
            if len(qo) > 50:
                lines.append(f"\n（其余 {len(qo) - 50} 份见初筛说明.md）")
    lines.append("")
    return "\n".join(lines)


def apply_stage1_plan(out: Path, config_path: Path, approved_by: str,
                      overrides: dict[str, str], d_decisions_path: Path | None,
                      fallback_mineru: bool, evidence: str = "", dry_run: bool = False,
                      express_mode: bool = False, layout_engine: str = "auto") -> dict[str, Any]:
    """One-shot apply: D-class decisions + sample-decisions.json + MinerU/Reducto approvals.

    With express_mode=True (极速版), ALL usable materials including heavy Reducto catalogs/PPTs and
    rescued D-class files are extracted and curated; Stage 3 (page-check) is temporarily skipped and
    Stage 4 still digests the ledgers but skips the internal/customer confirmation webpages.
    Run `kb_next.py resume-full` later to bring back the skipped review steps.
    """
    build = out / BUILD_DIRECTORY
    plan_path = build / PLAN_JSON
    if not plan_path.is_file():
        raise SystemExit(f"找不到 {plan_path}，请先运行 kb_next.py plan")
    plan = load_json(plan_path)
    config = load_config(config_path) if config_path.is_file() else {}
    packages = package_digests([Path(path) for path in plan.get("packages", [])])
    if plan.get("package_digests") != packages:
        raise SystemExit("初筛包与预检计划不一致，请重新运行 kb_next.py plan 并确认本批范围。")

    if not dry_run and not approved_by.strip():
        raise SystemExit("正式执行 apply-plan 必须提供 --approved-by \"<确认人>\"。")
    if not dry_run and not evidence.strip():
        raise SystemExit("正式执行 apply-plan 必须提供 --evidence \"<用户确认原话>\"，不能省略或由脚本代写原话。")

    # 1. Apply D-class decisions if provided
    d_applied = {"keep": [], "drop": [], "ask_client": []}
    d_by_id = {d["item_id"]: d for d in plan.get("d_undecided", [])}
    if d_decisions_path and d_decisions_path.is_file():
        raw_text = d_decisions_path.read_text(encoding="utf-8").strip()
        records = json.loads(raw_text) if raw_text.startswith("[") else [json.loads(ln) for ln in raw_text.splitlines() if ln.strip()]
        seen_decisions: dict[str, str] = {}
        for rec in records:
            iid = rec.get("item_id")
            dec = rec.get("decision")
            if not iid or dec not in {"keep", "drop", "ask_client"}:
                continue
            if iid in seen_decisions and seen_decisions[iid] != dec:
                raise SystemExit(f"D 类决定冲突：{iid} 同时指定了 {seen_decisions[iid]} 和 {dec}，请保留唯一决定。")
            seen_decisions[iid] = dec
        d_keep = list(config.get("d_keep") or [])
        d_drop = list(config.get("d_drop") or [])
        ask_client = dict(config.get("ask_client") or {})
        for rec in records:
            iid = rec.get("item_id")
            dec = rec.get("decision")
            if not iid or dec not in {"keep", "drop", "ask_client"}:
                continue
            # Ensure mutual exclusion across d_keep / d_drop / ask_client.
            if dec == "keep":
                if iid in d_drop:
                    d_drop.remove(iid)
                ask_client.pop(iid, None)
                if iid not in d_keep:
                    d_keep.append(iid)
                if iid not in d_applied["keep"]:
                    d_applied["keep"].append(iid)
            elif dec == "drop":
                if iid in d_keep:
                    d_keep.remove(iid)
                ask_client.pop(iid, None)
                if iid not in d_drop:
                    d_drop.append(iid)
                if iid not in d_applied["drop"]:
                    d_applied["drop"].append(iid)
            elif dec == "ask_client":
                if iid in d_keep:
                    d_keep.remove(iid)
                if iid in d_drop:
                    d_drop.remove(iid)
                ask_client[iid] = rec.get("reason") or "阶段 1 初判需客户确认归属或使用范围"
                if iid not in d_applied["ask_client"]:
                    d_applied["ask_client"].append(iid)
        config["d_keep"] = d_keep
        config["d_drop"] = d_drop
        config["ask_client"] = ask_client

    # Merge ask_client.json produced by screen_sources.py apply, never overriding explicit d_drop/d_keep decisions.
    merged_ask = dict(config.get("ask_client") or {})
    already_decided = set(config.get("d_drop") or []) | set(config.get("d_keep") or [])
    ask_added = False
    for raw_pkg in packages:
        ask_file = Path(raw_pkg) / "审计记录" / "ask_client.json"
        if is_screen_record(Path(raw_pkg)) and ask_file.is_file():
            for iid, why in load_json(ask_file).items():
                if iid not in merged_ask and iid not in already_decided:
                    merged_ask[iid] = why
                    ask_added = True
    if ask_added:
        config["ask_client"] = merged_ask

    # 2. Build sample-decisions.json (all kinds confirmed + per-file method)
    decisions = load_decisions(build)
    kinds_present: set[str] = set()
    cloud_files: dict[str, list[dict]] = {"mineru": [], "reducto": []}
    item_kinds: dict[str, str] = {}

    effective_files = list(plan.get("routed_files", []))
    drawing_items = list(config.get("drawing_items") or [])
    for iid in d_applied["keep"]:
        d_item = d_by_id.get(iid)
        if d_item and d_item.get("recommended_method") == "asset":
            if iid not in drawing_items:
                drawing_items.append(iid)
            continue
        if d_item and d_item.get("recommended_method") in {"mineru", "reducto", "ai", "local"}:
            suffix = d_item.get("suffix", "")
            kind = kind_of(d_item["name"], "", "")
            rec_d: dict[str, Any] = {
                "item_id": iid, "name": d_item["name"], "kind": kind,
                "suffix": suffix, "method": d_item["recommended_method"],
                "pages": d_item.get("pages"),
            }
            if d_item.get("original_method"):
                rec_d["original_method"] = d_item["original_method"]
            effective_files.append(rec_d)

    reducto_ok = bool(probe_reducto().get("ok"))
    extend_ok = bool(probe_extend().get("ok"))
    layout_ok = reducto_ok or extend_ok
    chosen_layout_engine = (
        layout_engine if layout_engine in {"reducto", "extend"}
        else ("reducto" if reducto_ok else ("extend" if extend_ok else "ai"))
    )
    ai_files_applied: list[dict[str, Any]] = []
    for entry in effective_files:
        iid = entry["item_id"]
        kind = entry["kind"]
        raw_method = overrides.get(iid, entry["method"])
        is_heavy_design = (raw_method == "reducto") or (entry.get("original_method") == "reducto")
        if fallback_mineru and is_heavy_design:
            method = "mineru"
        elif raw_method == "reducto" and not layout_ok:
            method = "ai"
        else:
            method = raw_method
        kinds_present.add(kind)
        item_kinds[iid] = kind
        if kind in PAGED_KINDS and method in METHODS:
            decisions[f"{FILE_PREFIX}{iid}"] = {"method": method}
            if method in cloud_files:
                cloud_files[method].append(entry)
            elif method == "ai":
                ai_files_applied.append(entry)

    # Stage 1 one-shot approval supersedes manual per-kind and per-structure sample confirmation.
    for kind in sorted(set(TYPES) | kinds_present):
        existing = dict(decisions.get(kind) or {})
        existing["status"] = CONFIRMED
        if kind in PAGED_KINDS and kind in kinds_present and "method" not in existing:
            if kind in {"catalog_pdf", "ppt"}:
                existing["method"] = "mineru" if fallback_mineru else ("reducto" if layout_ok else "ai")
            else:
                existing["method"] = "mineru"
        decisions[kind] = existing

    for name in ("表格", "流程图", "时间轴", "地图", "图表", "尺寸图"):
        key = f"{STRUCTURE_PREFIX}{name}"
        existing = dict(decisions.get(key) or {})
        existing["status"] = CONFIRMED
        decisions[key] = existing

    # 3. Record cloud OCR approvals (with strict approved_item_ids whitelists), stage_authorization, and build_stage
    decided_d = set(config.get("d_keep") or []) | set(config.get("d_drop") or []) | set(config.get("ask_client") or {})
    d_still_undecided = [d["item_id"] for d in plan.get("d_undecided", []) if d["item_id"] not in decided_d]
    # Single pictures waiting to be read (certificates, reports, spec shots): MinerU reads them first when its
    # token worked at plan time, then page_check.py has the model check the reading against the picture.
    # The express build skips the page check, so nobody would check MinerU's reading: the model keeps them there.
    if ((plan.get("credentials") or {}).get("mineru_ok") and not express_mode
            and not (config.get("page_check") or {}).get("skip")):
        for image in (plan.get("unhandled") or {}).get("images_to_read", []):
            iid = image["item_id"]
            if overrides.get(iid) in {"ai", "reducto"}:
                decisions[f"{FILE_PREFIX}{iid}"] = {"method": overrides[iid]}
                continue
            decisions[f"{FILE_PREFIX}{iid}"] = {"method": "mineru"}
            cloud_files["mineru"].append({"item_id": iid, "name": image.get("name", ""), "kind": IMAGE_KIND,
                                          "method": "mineru", "pages": 1})
    eff_mineru, eff_reducto = cloud_files["mineru"], cloud_files["reducto"]

    today = date.today().isoformat()
    source_hashes = plan.get("source_hashes", {})
    for engine, entries in (("mineru", eff_mineru), ("reducto", eff_reducto)):
        scope = dict(config.get(engine) or {})
        scope.update({
            "approved": bool(entries), "approved_by": approved_by, "approved_at": today,
            "scope": "阶段1分流计划确认", "batch_scoped": True,
            "approved_item_ids": sorted(entry["item_id"] for entry in entries),
            "approved_source_hashes": {entry["item_id"]: source_hashes.get(entry["item_id"], "") for entry in entries},
        })
        if engine == "reducto":
            scope["approved_page_counts"] = {entry["item_id"]: entry.get("pages") for entry in entries}
            if chosen_layout_engine in {"reducto", "extend"}:
                scope["engine"] = chosen_layout_engine
        config[engine] = scope

    config["stage_authorization"] = {
        "batch_id": uuid4().hex,
        "plan_digest": file_digest(plan_path),
        "packages": packages,
        "approved_by": approved_by,
        "approved_at": today,
        "evidence": evidence.strip(),
        "scope": "阶段1一次确认：建库5项基础信息与写入目标目录、本批云端分流页数、D类去向、整理层生成与首次发布",
    }

    if express_mode:
        config["express_mode"] = True
        config["page_check"] = {"skip": "极速版暂跳过看图核对，二期可补全"}
        config["build_stage"] = "sources_only"
    else:
        # Clear any stale express_mode left over from a previous express run reusing the same config.
        config.pop("express_mode", None)
        # Standard path runs Stage 2-4 in sources_only so run_pipeline.py does not curate prematurely.
        config["build_stage"] = "sources_only"
    if not isinstance(config.get("curation"), dict) or not config["curation"].get("mode"):
        config.setdefault("curation", {})["mode"] = "light"
    if d_still_undecided and not dry_run:
        raise SystemExit(
            f"尚有 {len(d_still_undecided)} 份 D 类文件未初判：{', '.join(d_still_undecided[:10])}。"
            "请先补齐 --d-decisions 再执行 apply-plan。"
        )

    if not dry_run:
        write_json(build / DECISIONS, decisions)
        sync_reducto_primary(build, item_kinds, decisions)
        (build / STAGE4_MARKER).unlink(missing_ok=True)
        if drawing_items:
            config["drawing_items"] = drawing_items
        write_json(config_path, config)

    return {
        "applied": not dry_run,
        "dry_run": dry_run,
        "express_mode": express_mode,
        "approved_by": approved_by,
        "build_stage": config["build_stage"],
        "confirmed_kinds": sorted(kinds_present),
        "cloud_approvals": sorted(engine for engine, entries in cloud_files.items() if entries),
        "effective_pages": {
            "mineru_files": len(eff_mineru),
            "mineru_pages": sum(e.get("pages") or 0 for e in eff_mineru),
            "mineru_unknown_pages": sum(1 for e in eff_mineru if e.get("pages") is None),
            "reducto_files": len(eff_reducto),
            "reducto_pages": sum(e.get("pages") or 0 for e in eff_reducto),
            "reducto_unknown_pages": sum(1 for e in eff_reducto if e.get("pages") is None),
            "ai_files": len(ai_files_applied),
            "ai_pages": sum(e.get("pages") or 0 for e in ai_files_applied),
            "ai_unknown_pages": sum(1 for e in ai_files_applied if e.get("pages") is None),
        },
        "d_applied": d_applied,
        "d_still_undecided": d_still_undecided,
        "next_stage": "stage2_extract",
    }


def resume_full(out: Path, config_path: Path, approved_by: str, vault: Path | None = None) -> dict[str, Any]:
    """Upgrade an express (极速版) build to full: re-enable page-check and the Stage 4 dual webpages."""
    build = out / BUILD_DIRECTORY
    if vault and vault.is_dir():
        from run_pipeline import sync_config
        with redirect_stdout(sys.stderr):
            sync_config(out, vault, config_path)
        restored_config = build / "kb-config.json"
        if not config_path.is_file() and restored_config.is_file():
            write_json(config_path, load_json(restored_config))
    config = load_config(config_path) if config_path.is_file() else {}
    marker = build / STAGE4_MARKER
    marker_data = load_json(marker) if marker.is_file() else {}
    is_express_marker = bool(marker_data.get("express_mode") or config.get("express_mode"))
    skip = (config.get("page_check") or {}).get("skip") or ""
    if not (config.get("express_mode") or is_express_marker or skip.startswith("极速版")):
        raise SystemExit("当前项目不是极速版（没有 express_mode 标记），不能运行 resume-full。")
    authorization = dict(config.get("stage_authorization") or {})

    config.pop("express_mode", None)
    if skip.startswith("极速版"):
        config.pop("page_check", None)
    config["build_stage"] = "sources_only"
    if not isinstance(config.get("curation"), dict) or not config["curation"].get("mode"):
        config.setdefault("curation", {})["mode"] = "light"
    config["stage_authorization"] = {**authorization, "batch_id": uuid4().hex,
                                     "resumed_full_by": approved_by, "resumed_full_at": date.today().isoformat()}

    write_json(config_path, config)
    if is_express_marker and marker.is_file():
        marker.unlink()

    return {"resumed_full": True, "next_stage": "stage3_page_check"}


def missing_ocr(build: Path, config: dict, decisions: dict, routes: dict,
                triage: dict, mineru_dir: Path) -> tuple[list[str], list[str]]:
    def read_pages(folder: Path, item_id: str, source_hash: str) -> set[int]:
        path = folder / f"{item_id}.json"
        record = load_json(path) if path.is_file() else {}
        if record.get("source_hash") != source_hash:
            return set()
        pages = set()
        for unit in record.get("units", []):
            match = re.fullmatch(r"(?:page|slide) ([1-9]\d*) ocr", unit.get("locator", ""))
            if match and ((unit.get("text") or "").strip() or unit.get("empty")):
                pages.add(int(match.group(1)))
        return pages

    pending = {"mineru": [], "reducto": []}
    for engine, missing in pending.items():
        scope = config.get(engine) or {}
        expected = scope.get("approved_item_ids") if scope.get("batch_scoped") else None
        if expected is None:
            expected = [key.removeprefix(FILE_PREFIX) for key, value in decisions.items()
                        if key.startswith(FILE_PREFIX) and value.get("method") == engine]
        for iid in expected:
            if iid in (config.get("excluded_items") or {}):
                continue
            route = routes.get(iid)
            if routes and (not route or (route.get("route") != "kb" and not unreadable(route) and not held_image(route))):
                continue
            folder = mineru_dir if engine == "mineru" else build / "reducto-units"
            path = folder / f"{iid}.json"
            record = load_json(path) if path.is_file() else {}
            if not route or not route.get("source_hash"):
                missing.append(iid)
                continue
            if engine == "mineru" and route.get("ocr_pages"):
                pages = set(route["ocr_pages"])
                covered = (read_pages(mineru_dir, iid, route["source_hash"])
                           | read_pages(build / "reducto-units", iid, route["source_hash"]))
                if pages.difference(covered):
                    missing.append(iid)
                continue
            if record.get("source") != engine or record.get("source_hash") != route.get("source_hash"):
                missing.append(iid)
                continue
            if engine == "reducto":
                pages = {int(number) for number in triage.get(iid, {}).get("pages", {})}
                pages_read = {int(number) for number in record.get("pages_read", [])}
                if pages:
                    if pages.difference(pages_read):
                        missing.append(iid)
                else:
                    # PPTX on a host without LibreOffice is omitted from page-triage.json even
                    # when a complete cached Reducto record (matching source_hash) is present.
                    approved_count = (scope.get("approved_page_counts") or {}).get(iid)
                    if not pages_read or not record.get("units"):
                        missing.append(iid)
                    elif isinstance(approved_count, int) and approved_count > 0 and len(pages_read) < approved_count:
                        missing.append(iid)
            elif not record.get("units"):
                missing.append(iid)
    return pending["mineru"], pending["reducto"]


def missing_ai_read(build: Path, config: dict, decisions: dict, routes: dict, mineru_dir: Path) -> list[str]:
    """Return ai-routed files and unread fact_images that still need AI reading."""
    missing: set[str] = set()
    excluded = (
        set(config.get("excluded_items") or {})
        | set(config.get("drawing_items") or [])
        | set(config.get("no_ocr_items") or {})
    )
    for key, val in sorted(decisions.items()):
        if not key.startswith(FILE_PREFIX) or val.get("method") != "ai":
            continue
        iid = key.removeprefix(FILE_PREFIX)
        if iid in excluded:
            continue
        docs_path = build / "docs.jsonl"
        ledger_path = build / "curation-ledger.json"
        if docs_path.is_file() and ledger_path.is_file():
            doc_ids = {doc.get("doc_id") for doc in load_jsonl(docs_path) if doc.get("item_id") == iid}
            settled_docs = set(load_json(ledger_path).get("settled_docs", []))
            if doc_ids and doc_ids <= settled_docs:
                continue
        route = routes.get(iid)
        if not route:
            continue
        if route.get("route") == "kb" and route.get("ocr_pages"):
            if remaining_ocr_pages(build, iid, route["ocr_pages"]):
                missing.add(iid)
        elif unreadable(route):
            record = load_json(mineru_dir / f"{iid}.json") if (mineru_dir / f"{iid}.json").is_file() else {}
            if record.get("source_hash") != route.get("source_hash") or not any(
                (u.get("text") or "").strip() or u.get("empty") for u in record.get("units", [])
            ):
                missing.add(iid)
    from routing import unread_fact_images
    # Pictures approved for MinerU wait for mineru_ocr.py run (counted by missing_ocr), not for ai_read.py.
    mineru_scope = config.get("mineru") or {}
    for_mineru = set(mineru_scope.get("approved_item_ids") or []) if mineru_scope.get("approved") else set()
    missing.update(i for i in unread_fact_images(routes, config, mineru_dir)
                   if not (i in for_mineru and image_method(decisions, i)[0] == "mineru"))
    return sorted(missing)


def detect_status(out: Path, packages: list[Path], config_path: Path | None, vault: Path | None) -> dict[str, Any]:
    """Inspect disk state only and report exact stage, progress counters, and next-chat prompt."""
    build = out / BUILD_DIRECTORY
    checkpoint_path = build / PIPELINE_CHECKPOINT
    checkpoint = load_json(checkpoint_path) if checkpoint_path.is_file() else {}
    if config_path is None:
        candidates = [out / "kb-config.json", build / "kb-config.json"]
        if checkpoint.get("config_path"):
            candidates.insert(0, Path(checkpoint["config_path"]))
        config_path = next((path for path in candidates if path.is_file()), candidates[-1])
    config = load_config(config_path) if config_path.is_file() else {}
    decisions = load_decisions(build)
    plan_path = build / PLAN_JSON
    plan_digest = file_digest(plan_path)
    authorization = config.get("stage_authorization") or {}
    current_batch = batch_id(config)
    if not packages:
        known_packages = authorization.get("packages") or checkpoint.get("packages")
        if not known_packages and plan_digest:
            known_packages = load_json(plan_path).get("packages")
        packages = [Path(path) for path in (known_packages or [])]
    packages = expand_packages(packages, config.get("drive_mappings"))
    manifests = package_digests(packages)
    package_inputs = package_input_digests(packages, build / INPUT_DIGEST_CACHE)
    confirmed_any = any(isinstance(v, dict) and v.get("status") == CONFIRMED for k, v in decisions.items() if not k.startswith(FILE_PREFIX))

    def next_prompt(stage_label: str) -> str:
        parts = [f"用 compile-enterprise-knowledge 继续推进这个项目（{stage_label}）："]
        for p in packages:
            parts.append(f"- 初筛包：{p}")
        parts.append(f"- 运行目录：{out}")
        if config_path:
            parts.append(f"- 配置文件：{config_path}")
        if vault:
            parts.append(f"- 知识库：{vault}")
        return "\n".join(parts)

    approved_packages = authorization.get("packages") or checkpoint.get("packages")
    new_batch = approved_packages is not None and manifests != approved_packages
    unconfirmed_plan = bool(plan_digest and plan_digest != authorization.get("plan_digest"))
    if new_batch or unconfirmed_plan or (not current_batch and not confirmed_any and config.get("sample_review", True)):
        return {
            "schema_version": "1.1",
            "stage": "stage1_plan",
            "stage_name": "阶段 1：预检分流与一次确认",
            "gate": "human_approval",
            "plan_generated": bool(plan_digest and load_json(plan_path).get("package_digests") == manifests),
            "instruction": (
                "先运行 kb_next.py plan（只算页数和自动分流，不提取）；如有未决定的 D 类文件，AI 快速初判建议捞回/丢弃/问客户；"
                "必须附上 04_知识库构建/stage1-plan.md 完整路径，并在回复里直接列出逐文件分流明细表（含文件名、页数、推荐引擎、改判理由）、"
                "D 类初判明细表、未处理/特殊文件清点与执行节奏建议给用户确认（禁止只给几句话摘要），用户同意后运行 kb_next.py apply-plan。"
            ),
            "next_chat_prompt": next_prompt("阶段 2：批量提取"),
        }

    # Stage 2: Need extraction / OCR / pipeline merge
    docs_path = build / "docs.jsonl"
    routes_path = build / "routes.json"
    triage_path = build / "page-triage.json"
    routes = load_json(routes_path) if routes_path.is_file() else {}
    triage = (load_json(triage_path) if triage_path.is_file() else {}).get("files", {})
    mineru_dir = Path(checkpoint["mineru_dir"]) if checkpoint.get("mineru_dir") else build / "mineru-units"
    source_inputs = extracted_inputs(build, mineru_dir)
    checkpoint_current = (checkpoint.get("batch_id") == current_batch and checkpoint.get("packages") == manifests
                          and checkpoint.get("package_inputs") == package_inputs
                          and checkpoint.get("routing") == routing_inputs(build, config))
    has_routes = routes_path.is_file() and triage_path.is_file() and checkpoint_current
    mineru_missing, reducto_missing = missing_ocr(build, config, decisions, routes, triage, mineru_dir)
    ai_missing = missing_ai_read(build, config, decisions, routes, mineru_dir)
    previous_inputs = checkpoint.get("source_inputs", {})
    pc_skip = bool((config.get("page_check") or {}).get("skip"))
    needs_pc_refresh = not pc_skip and previous_inputs.get("page_check") != source_inputs["page_check"]
    ocr_changed = previous_inputs.get("ocr") != source_inputs["ocr"]
    needs_ocr_merge = bool(has_routes and ocr_changed and not needs_pc_refresh)
    if not docs_path.is_file() or not has_routes or mineru_missing or reducto_missing or ai_missing or needs_ocr_merge or not checkpoint.get("build_id"):
        if not has_routes:
            if routes_path.is_file() and triage_path.is_file():
                step_hint = (
                    "配置或路由输入已变更（routes.json 需刷新，并非缺少 OCR 缓存）；"
                    "请运行 run_pipeline.py --prepare-ocr --images all 刷新分流后再跑 OCR；OCR 都已就绪时，去掉 --from guard 完整重跑一次 run_pipeline.py（已有 Reducto/MinerU 缓存会自动复用，不重复计费）。"
                )
            else:
                step_hint = (
                    "先运行 run_pipeline.py --prepare-ocr --images all（只刷新 routes.json 与 page-triage.json，不筛查、不校验，比完整跑快），"
                    "再按已批准的分流方案运行 mineru_ocr.py run / reducto_ocr.py run（若为 AI 自己处理则在无字页时运行 ai_read.py export -> 看图转写 -> ai_read.py collect），"
                    "最后重跑一次 run_pipeline.py --images all 合入结果并生成 page-check 待办。"
                )
        elif mineru_missing or reducto_missing or ai_missing:
            parts = []
            if mineru_missing or reducto_missing:
                parts.append("运行 mineru_ocr.py run / reducto_ocr.py run 补齐云端 OCR")
            if ai_missing:
                has_fact_imgs = any(
                    isinstance(routes.get(i), dict) and routes[i].get("fact_image") for i in ai_missing
                )
                extra = "（非文字展示图/实景图可写进 kb-config.json 的 no_ocr_items 豁免）" if has_fact_imgs else ""
                parts.append(f"运行 ai_read.py export 导出图片，AI 看图转写后运行 ai_read.py collect{extra}")
            step_hint = f"routes.json 与 page-triage.json 已就绪；请{'，并'.join(parts)}，然后重跑 run_pipeline.py --images all 合入结果并生成 page-check 待办。"
        elif needs_ocr_merge:
            step_hint = "OCR 结果已落盘但尚未合入来源层；请重跑 run_pipeline.py --images all 合入 OCR 并刷新 page-check 待办。"
        else:
            step_hint = "来源层流水线尚未完成；先查看校验报告或上次错误，解决后重跑 run_pipeline.py。"
        return {
            "schema_version": "1.1",
            "stage": "stage2_extract",
            "stage_name": "阶段 2：批量云端提取与抽块",
            "gate": "none",
            "routes_ready": has_routes,
            "needs_ocr_merge": needs_ocr_merge,
            "ocr_pending": {"mineru_missing": mineru_missing, "reducto_missing": reducto_missing, "ai_missing": ai_missing},
            "instruction": step_hint,
            "next_chat_prompt": next_prompt("阶段 3：看图核对"),
        }

    # Stage 3: Page-check progress (resumable + verifies source-layer refresh!)
    todo_path = build / "page-check/todo.jsonl"
    results_path = build / "page-check/results.json"
    if not pc_skip:
        todo_entries = load_jsonl(todo_path) if todo_path.is_file() else []
        todo_digests = {e["key"]: e.get("review_digest") for e in todo_entries if e.get("key")}
        todo_keys = set(todo_digests)
        results = load_json(results_path) if results_path.is_file() else {}
        completed = {key for key, digest in todo_digests.items()
                     if digest and results.get(key, {}).get("review_digest") == digest}
        completed.update(key for key, result in results.items()
                         if result.get("review_digest") and key not in todo_keys)
        done_count = len(completed)
        left_count = len(todo_keys - completed)
        if left_count > 0 or needs_pc_refresh:
            inst = (
                f"当前看图核对进度：{done_count}/{done_count + left_count} 页已完成，剩余 {left_count} 页。"
                "请一口气核对完剩余页面（页多时分给子 Agent 并行），但每核对完 20-30 页必须立刻写 answer-*.jsonl 并运行 "
                "page_check.py collect 落盘，防止中途中断重来！全部完成后重跑 run_pipeline.py，再按阶段 1 商定节奏继续或停下换新对话。"
                if left_count > 0 else
                "全部看图核对已 collect 落盘，但来源层尚未刷新；请重跑 run_pipeline.py 刷新来源层，再进入阶段 4。"
            )
            return {
                "schema_version": "1.1",
                "stage": "stage3_page_check",
                "stage_name": "阶段 3：看图核对（增量落盘，断点续跑）",
                "gate": "none",
                "page_check": {"total": done_count + left_count, "done": done_count, "remaining": left_count, "needs_refresh": needs_pc_refresh},
                "instruction": inst,
                "next_chat_prompt": next_prompt("阶段 3/4：续跑看图核对或进入待办消化"),
            }

    # Stage 4: Governance auto-digestion + generate BOTH internal & customer HTML webpages
    marker_path = build / STAGE4_MARKER
    marker = load_json(marker_path) if marker_path.is_file() else {}
    stage4_done = bool(marker and marker.get("batch_id") == current_batch)
    express = bool(config.get("express_mode"))
    gov_summary = load_json(build / "governance-decisions-summary.json") if (build / "governance-decisions-summary.json").is_file() else {}
    rev_dec = load_json(build / "review-decisions.json") if (build / "review-decisions.json").is_file() else {}
    unapproved_d_count = len(unapproved_d(routes, rev_dec, build=build))
    if not stage4_done:
        return {
            "schema_version": "1.1",
            "stage": "stage4_governance",
            "stage_name": "阶段 4：自动消化待办" + ("（极速版：有剩余内部待办时生成内部决策页，不生成客户确认页）" if express else "并生成内部/客户双网页"),
            "gate": "none",
            "express_mode": express,
            "governance": {
                "internal_open_evidence": gov_summary.get("internal_open_evidence", 0),
                "cus_draft": gov_summary.get("cus_draft", 0),
                "unapproved_d_docs": unapproved_d_count,
            },
            "instruction": (
                "按 SKILL.md 消化待办。资料去向或抽块结构变化时完整重跑，只改筛查或审核状态时用 --from guard。"
                + ("极速版不生成客户确认网页，但照常把已发现、能处理的 MAT/ANM 全部自动消化掉"
                   "（①–⑨ 都要做，包括 ⑥ 规则删得多的资料）；消化完后如果还有剩余内部待办（含待审资料 MAT），"
                   "运行 governance_state.py review --webpage-json 并生成内部决策页 HTML 存入知识库 `内部决策/`（一条都不剩则不生成）；"
                   "然后运行 kb_next.py mark-stage4 --out <运行目录>，按阶段 1 商定节奏继续阶段 5。"
                   if express else
                   "然后同时导出并生成两份离线 HTML 网页（有对应事项才生成，知识库 `<知识库>/05_数据与审核/10_确认网页与反馈/` 里只存两份网页和回传反馈；输入 JSON、验收截图、构建报告、旧版本都放本机运行目录的 `webpage-work/`）："
                   "1) 内部待办决策网页（governance_state.py review --webpage-json → customer-confirmation-webpage --mode internal → 输出到 `内部决策/`）；"
                   "2) 客户确认网页（governance_state.py cus-export --webpage-json → customer-confirmation-webpage --mode customer → 输出到 `交付客户/`；构建报告放 `<运行目录>/webpage-work/reports/`）。"
                   "完成后运行 kb_next.py mark-stage4 --out <运行目录>，把两份网页路径交给用户；按阶段 1 商定节奏继续阶段 5，或在此停下提示开新对话。")
            ),
            "next_chat_prompt": next_prompt("阶段 5：整理正式知识与发布"),
        }

    # Stage 5: Curation + verify + publish
    topics_path = build / "curation/topics.json"
    topics = load_json(topics_path) if topics_path.is_file() else []
    needed_topics = [t for t in topics if t.get("blocks") and not t.get("skipped")]
    written_slugs = {p.parent.name for p in (build / "curation").glob("*/page.md")} if (build / "curation").is_dir() else set()
    missing_topics = [t["slug"] for t in needed_topics if t["slug"] not in written_slugs]
    build_full = config.get("build_stage", "full") == "full"
    report_path = build / VERIFY_REPORT
    verify_ok = bool(report_path.is_file() and load_json(report_path).get("verified")
                     and checkpoint.get("report") == file_digest(report_path)
                     and checkpoint.get("config") == file_digest(config_path)
                     and checkpoint.get("curation") == curation_inputs(build)
                     and checkpoint.get("build_stage") == "full"
                     and checkpoint.get("validated_files") == output_digests(out, "full"))
    receipt_path = vault / RECEIPT_PATH if vault else None
    receipt = load_json(receipt_path) if receipt_path and receipt_path.is_file() else {}
    receipt_ok = bool(verify_ok and checkpoint.get("build_id") and receipt.get("build_id") == checkpoint["build_id"]
                      and receipt.get("build_stage") == "full")
    vault_cfg = load_json(vault / "05_数据与审核/70_构建状态/kb-config.json") if vault and (vault / "05_数据与审核/70_构建状态/kb-config.json").is_file() else {}
    light_fin = load_json(vault / "05_数据与审核/70_构建状态/light-finalize.json") if vault and (vault / "05_数据与审核/70_构建状态/light-finalize.json").is_file() else {}
    light_done = bool(
        verify_ok
        and vault
        and checkpoint.get("build_id")
        and receipt.get("build_id") == checkpoint["build_id"]
        and is_light_mode(vault_cfg)
        and light_fin.get("ok") is True
        and light_fin.get("strict") is True
        and (vault / "05_数据与审核/70_构建状态/客户词典.json").is_file()
        and (vault / "05_数据与审核/70_构建状态/source-ledger.json").is_file()
    )

    # No topic at all means nothing was read worth organising (often a script-built website):
    # 03_正式知识 would ship as empty folders, which is never a finished knowledge base.
    # Topics skipped on purpose (skip_topics, with a reason) are a decision, not missing input.
    nothing_to_write = topics_path.is_file() and not any(t.get("blocks") for t in topics)
    if nothing_to_write and not light_done:
        fetch_path = build / "website" / "fetch-report.json"
        return {
            "schema_version": "1.1",
            "stage": "stage5_curate_publish",
            "stage_name": "阶段 5：整理正式知识、独立通读与发布",
            "gate": "human_approval",
            "blocking_reason": "no_curation_topics",
            "curation": {"build_stage": config.get("build_stage", "full"), "topics_total": 0, "topics_written": 0,
                         "topics_remaining": [], "verified": verify_ok, "published": receipt_ok},
            "instruction": (
                "03_正式知识没有一个可写的主题，现在交付只会是空目录，不能算完成。先查原因："
                + ("官网多半没读到正文，打开 04_知识库构建/website/官网页面.md 看顶部的 ⚠️ 提醒并照做；"
                   if fetch_path.is_file() else "")
                + "资料读全后重跑 run_pipeline.py。这台电脑处理不了时，用大白话告诉用户问题在哪，"
                "请知识库专员来重跑，不要发布。"
            ),
            "next_chat_prompt": next_prompt("阶段 5：资料没读到，先补读再整理"),
        }

    if not light_done and (not build_full or not topics_path.is_file() or missing_topics or not verify_ok or not receipt_ok):
        return {
            "schema_version": "1.1",
            "stage": "stage5_curate_publish",
            "stage_name": "阶段 5：轻量整理、客户词典与发布",
            "gate": "none",
            "curation": {
                "build_stage": config.get("build_stage", "full"),
                "topics_total": len(needed_topics),
                "topics_written": len(needed_topics) - len(missing_topics),
                "topics_remaining": missing_topics,
                "verified": verify_ok,
                "published": receipt_ok,
            },
            "instruction": (
                "阶段 5 采用轻量整理流程（ADR-0005）：① 先运行 publish_vault.py --sources-only 发布来源层与台账；"
                "② 有官网资料时运行 website_profile.py extract/record 从官网识别项目行业并写入 kb-config.json；"
                "③ 运行 kb_dictionary.py draft/apply 编本库《客户词典》；"
                "④ 按 SKILL.md 第 8 步写精简正式页与逐页原件地图；"
                "⑤ 运行 light_mode.py finalize --vault <知识库> --strict 直到 ok: true，并附上最终未处理/特殊文件清点。"
            ),
            "next_chat_prompt": next_prompt("阶段 5：续跑轻量整理与发布"),
        }

    return {
        "schema_version": "1.1",
        "stage": "done",
        "stage_name": "已完成并发布上线",
        "gate": "none",
        "verified": True,
        "published": True,
        "instruction": "知识库已建好发布，可直接接入写作 Skill 写文章，或使用 kb_status.py --vault-root 做月度只读体检。",
        "next_chat_prompt": "",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="5-stage build navigator: fast Stage-1 routing, D-class rescue, and disk checkpoints.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Stage 1: quick PDF/PPT layout scan, page count, D-class list, unhandled inventory")
    p_plan.add_argument("--package", action="append", required=True, help="Preparation package; repeat for several")
    p_plan.add_argument("--out", required=True, help="Run directory")
    p_plan.add_argument("--config", help="kb-config.json")
    p_plan.add_argument("--json", action="store_true")

    p_apply = sub.add_parser("apply-plan", help="Stage 1 confirm: write D-class decisions, sample-decisions.json, and cloud OCR approvals")
    p_apply.add_argument("--out", required=True, help="Run directory")
    p_apply.add_argument("--config", required=True, help="kb-config.json")
    p_apply.add_argument("--approved-by", default="", help="Person who approved the Stage 1 plan (required unless --dry-run)")
    p_apply.add_argument("--override", action="append", default=[], help="Override one file: <item_id>=<mineru|reducto|text|ai>")
    p_apply.add_argument("--d-decisions", help="Optional JSON/JSONL file with D-class keep/drop/ask_client decisions")
    p_apply.add_argument("--fallback-mineru", action="store_true", help="Downgrade all Reducto/Extend-recommended files to MinerU")
    p_apply.add_argument("--layout-engine", choices=["auto", "reducto", "extend"], default="auto",
                         help="High-layout OCR engine when both Reducto and Extend keys exist (default: auto)")
    p_apply.add_argument("--express", action="store_true", help="Express mode: extract all files including catalogs/PPTs, skip Stage 3 page-check; Stage 4 digests ledgers without the dual webpages")
    p_apply.add_argument("--evidence", default="", help="Verbatim user confirmation message stored in stage_authorization.evidence")
    p_apply.add_argument("--dry-run", action="store_true", help="Preview effective_pages and d_still_undecided without writing any files")

    p_resume = sub.add_parser("resume-full", help="Upgrade an --express build to full: re-enable page-check and the dual webpages")
    p_resume.add_argument("--out", required=True, help="Run directory")
    p_resume.add_argument("--config", required=True, help="kb-config.json")
    p_resume.add_argument("--approved-by", required=True, help="Person approving phase-2 full build")
    p_resume.add_argument("--vault", help="Published vault path to restore config/state when run dir was deleted")

    p_status = sub.add_parser("status", help="Detect exact current stage and remaining progress from disk")
    p_status.add_argument("--out", required=True, help="Run directory")
    p_status.add_argument("--package", action="append", default=[])
    p_status.add_argument("--config")
    p_status.add_argument("--vault")
    p_status.add_argument("--json", action="store_true")

    p_m4 = sub.add_parser("mark-stage4", help="Mark Stage 4 complete (full: governance + dual webpages; --express: governance only, no webpages needed)")
    p_m4.add_argument("--out", required=True, help="Run directory")
    p_m4.add_argument("--internal-html", default="", help="Path to generated internal decision HTML (if any)")
    p_m4.add_argument("--customer-html", default="", help="Path to generated customer confirmation HTML (if any)")

    args = parser.parse_args()
    out = Path(args.out).resolve()
    if not run_lock(out, f"kb_next.py {args.command}"):
        return 3

    if args.command == "plan":
        config = load_config(Path(args.config).resolve()) if args.config else {}
        packages = [canonical_path(p, config.get("drive_mappings")) for p in args.package]
        data = build_stage1_plan(packages, out, config)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(render_stage1_plan_md(data))
        return 0

    if args.command == "apply-plan":
        overrides: dict[str, str] = {}
        for item in args.override:
            if "=" not in item:
                raise SystemExit(f"--override 格式应为 item_id=method，收到：{item}")
            k, v = item.split("=", 1)
            overrides[k.strip()] = v.strip()
        d_path = Path(args.d_decisions).resolve() if args.d_decisions else None
        result = apply_stage1_plan(
            out, Path(args.config).resolve(), args.approved_by, overrides, d_path,
            args.fallback_mineru, evidence=args.evidence,
            dry_run=args.dry_run, express_mode=args.express,
            layout_engine=args.layout_engine,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "resume-full":
        cfg_path = Path(args.config).resolve()
        dm = load_config(cfg_path).get("drive_mappings") if cfg_path.is_file() else None
        vault_path = canonical_path(args.vault, dm) if args.vault else None
        result = resume_full(out, cfg_path, args.approved_by, vault=vault_path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "mark-stage4":
        for label, raw_p in (("internal_html", args.internal_html), ("customer_html", args.customer_html)):
            if raw_p and not Path(raw_p).is_file():
                raise SystemExit(f"找不到 {label} 指向的网页文件：{raw_p}，请先生成后再标记阶段 4 完成。")
        build = out / BUILD_DIRECTORY
        build.mkdir(parents=True, exist_ok=True)
        if args.customer_html:
            with Path(args.customer_html).open("rb") as stream:
                if b'<meta name="customer-review" content="verified">' not in stream.read(2048):
                    raise SystemExit("客户页缺少逐题复核记录，请用 customer-confirmation-webpage --review 生成正式版")
        m4_ckpt = build / PIPELINE_CHECKPOINT
        m4_prev = (load_json(m4_ckpt).get("config_path") or "") if m4_ckpt.is_file() else ""
        m4_cfg_path = next((p for p in (build / "kb-config.json", out / "kb-config.json",
                                        *( [Path(m4_prev)] if m4_prev else [] )) if p.is_file()), None)
        m4_express = bool(m4_cfg_path and load_json(m4_cfg_path).get("express_mode"))
        state_file, review_file = build / "governance-state.json", build / "governance-review.md"
        # Express skips the webpages, not the digestion: prove the ledger was worked before Stage 5.
        if m4_express and state_file.is_file() and (
                not review_file.is_file() or review_file.stat().st_mtime < state_file.stat().st_mtime):
            raise SystemExit("极速版也要先按 SKILL.md「处理这个项目的待办」把能处理的 MAT/ANM 处理掉，"
                             "再运行 governance_state.py review --out <运行目录> 生成极简清单，然后才能标记阶段 4 完成。"
                             "处理不了的留在台账里即可，不挡发布。")
        checkpoint = build / PIPELINE_CHECKPOINT
        payload = {"completed_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                   "batch_id": load_json(checkpoint).get("batch_id") if checkpoint.is_file() else None,
                   "internal_html": args.internal_html, "customer_html": args.customer_html}
        write_json(build / STAGE4_MARKER, payload)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    cfg = Path(args.config).resolve() if args.config else None
    dm = load_config(cfg).get("drive_mappings") if cfg and cfg.is_file() else None
    packages = [canonical_path(p, dm) for p in args.package]
    vault = canonical_path(args.vault, dm) if args.vault else None
    st = detect_status(out, packages, cfg, vault)
    report_progress(out, packages, cfg, st)
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0


def report_progress(out: Path, packages: list[Path], config_path: Path | None, status: dict[str, Any]) -> None:
    """ADR-0004: single-project builds also leave a progress card for the specialist's dashboard.
    Every `status` call refreshes it; a failure only warns and never changes the answer."""
    try:
        from claim_id import read_card
        from progress_card import single_build_card
        build = out / BUILD_DIRECTORY
        if config_path is None or not config_path.is_file():
            config_path = next((p for p in (out / "kb-config.json", build / "kb-config.json") if p.is_file()), None)
        config = load_config(config_path) if config_path else {}
        pkgs = list(packages) or [Path(p) for p in ((config.get("stage_authorization") or {}).get("packages") or {})]
        card = next((c for p in pkgs if (c := read_card(Path(p)))), None)
        stage = status.get("stage", "")
        single_build_card(card, config, {
            "status": "已发布" if stage == "done" else "建库中",
            "stage": status.get("stage_name") or stage,
            "record": str(pkgs[0]) if pkgs else "", "run": str(out),
        })
    except Exception as exc:  # noqa: BLE001 - the dashboard side channel never breaks a build
        print(f"提示：写进度卡失败（{exc}），不影响建库。", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
