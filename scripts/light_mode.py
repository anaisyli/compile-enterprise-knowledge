#!/usr/bin/env python3
"""One-command finalize & self-check for ADR-0005 light-mode vaults.

Prevents models from forgetting critical finishing steps when creating or refreshing a
light-mode vault:
  1. Enables `pilot_source_evidence: true` and `curation: {"mode": "light", "ledger": "warn"}`
     in `05_数据与审核/70_构建状态/kb-config.json`.
  2. Updates `05_数据与审核/20_知识库覆盖与缺口/01_知识库覆盖与缺口.md` to replace legacy
     full-curation ledger text with the light-mode notice (preserving all subsection tables).
  3. Checks `03_正式知识/10_客户知识/` for forbidden meta-instructions (e.g. `kb_lookup.py`,
     `knowledge-index.sqlite`) and warns if `产品-总览.md` lacks a bilingual category table.
  4. Rebuilds the v3 index (`kb_index.build`) LAST and refreshes `01_工作台/写作目录.md`.
  5. Verifies `index_info(verify_sources=True).needs_rebuild == False` and runs a live
     default `kb_lookup.pack` self-check (without `--source-evidence`) confirming that
     source-evidence mode is active by default and a non-existent model returns 0 facts.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import kb_index
import kb_lookup
from sections import load_sections


CONFIG_REL = Path("05_数据与审核/70_构建状态/kb-config.json")
COVERAGE_REL = Path("05_数据与审核/20_知识库覆盖与缺口/01_知识库覆盖与缺口.md")
CUSTOMER_DIR = Path("03_正式知识/10_客户知识")
LIGHT_NOTICE = (
    "当前采用轻量模式（`pilot_source_evidence: true`）：全量原文与单品参数已入检索索引，"
    "写作时按问题直取；正式知识层仅保留高复用纯业务干货页与原件地图，不再要求把全部原文段重抄进整理页。\n\n"
)
META_INSTRUCTION_RE = re.compile(r"kb_lookup\.py|knowledge-index\.sqlite|本页不收录全量\s*SKU", re.I)
ALLOWED_SYSTEM_H2 = {"来源", "主要来源", "另见", "需核实", "公开表达限制", "使用限制", "通用口径与边界"}
MODULE_TO_SECTION_KEY = {
    "10_公司概述": "company",
    "20_产品介绍": "product",
    "30_解决方案": "solution",
    "40_合作案例": "case",
    "50_行业知识与洞察": "industry",
    "60_FAQ": "faq",
    "70_其他": "other",
}


def _enable_light_config(vault: Path) -> Path:
    cfg_path = vault / CONFIG_REL
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    cfg["pilot_source_evidence"] = True
    cur = cfg.get("curation") if isinstance(cfg.get("curation"), dict) else {}
    cur["mode"] = "light"
    cur["ledger"] = "warn"
    cfg["curation"] = cur
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def _refresh_light_coverage_report(vault: Path) -> bool:
    cov_path = vault / COVERAGE_REL
    if not cov_path.is_file():
        return False
    txt = cov_path.read_text(encoding="utf-8")
    if "## 整理覆盖账本" not in txt:
        return False
    updated = re.sub(r"## 整理覆盖账本.*?(?=## 10_公司概述)", LIGHT_NOTICE, txt, flags=re.S)
    if updated != txt:
        cov_path.write_text(updated, encoding="utf-8")
        return True
    return False


def _audit_curated_pages(vault: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    root = vault / CUSTOMER_DIR
    if not root.is_dir():
        errors.append("缺少 03_正式知识/10_客户知识 目录")
        return errors, warnings

    pages = sorted(root.rglob("*.md"))
    if not pages:
        errors.append("03_正式知识/10_客户知识 下没有任何正式知识页")
        return errors, warnings

    cfg_path = vault / CONFIG_REL
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    sec_rules = load_sections(cfg)

    has_overview = False
    for md in pages:
        rel = md.relative_to(root).as_posix()
        mod_folder = md.relative_to(root).parts[0] if len(md.relative_to(root).parts) > 1 else ""
        sec_key = MODULE_TO_SECTION_KEY.get(mod_folder, "")
        allowed_h2 = {s["name"] for s in sec_rules.get(sec_key, [])} | ALLOWED_SYSTEM_H2 if sec_key else set()

        txt = md.read_text(encoding="utf-8", errors="replace")
        # Strip any pure navigation `原件地图` section before scanning for meta-instructions
        body = re.split(r"(?m)^## [^\n]*原件地图", txt, maxsplit=1)[0]
        hits = sorted({m.group(0) for m in META_INSTRUCTION_RE.finditer(body)})
        if hits:
            warnings.append(f"{rel} 包含给 AI 看的内部操作说明词（{'、'.join(hits)}），建议删去只留业务干货")

        # Validate H2 headings against canonical subsection names for this module.
        if allowed_h2:
            h2s = [line[3:].strip() for line in txt.splitlines() if line.startswith("## ")]
            bad_h2 = [h for h in h2s if h not in allowed_h2 and "原件地图" not in h]
            if bad_h2:
                std_names = "、".join(s["name"] for s in sec_rules.get(sec_key, []))
                warnings.append(
                    f"{rel} 存在非标准二级标题（{'、'.join(bad_h2)}）；"
                    f"该模块标准小项为：{std_names}（另允许含“原件地图”的导航节及通用系统节）"
                )

        if md.stem == "产品-总览":
            has_overview = True
            has_bilingual_table = any(
                line.lstrip().startswith("|")
                and re.search(r"[\u4e00-\u9fff]", line)
                and re.search(r"[A-Za-z]{3,}", line)
                for line in body.splitlines()
            )
            if not has_bilingual_table:
                warnings.append("20_产品介绍/产品-总览.md 缺少中英文分类对照表，可能降低中文搜英文官网的召回率")
    if not has_overview:
        warnings.append("缺少 20_产品介绍/产品-总览.md")
    return errors, warnings


def finalize(vault: Path, *, strict: bool = False) -> dict[str, Any]:
    vault = vault.resolve()
    cfg_path = _enable_light_config(vault)
    cov_updated = _refresh_light_coverage_report(vault)
    errors, warnings = _audit_curated_pages(vault)

    # Always rebuild index LAST after config and pages are settled.
    idx_build = kb_index.build(vault)
    cat_path = kb_lookup.write_catalog(vault)
    idx_check = kb_index.index_info(vault, verify_sources=True)
    if idx_check.get("needs_rebuild"):
        errors.append(f"索引校验仍需重建：{idx_check.get('reason', '')}")

    # Default pack self-check (no explicit --source-evidence flag).
    probe = kb_lookup.pack(
        vault, [], [], None, False, False, brief=False,
        questions=[{"question_id": "Q1", "question": "NON-EXISTENT-MODEL-99999 的参数是什么？", "subject": "NON-EXISTENT-MODEL-99999"}],
    )
    if not probe.get("source_evidence_enabled"):
        errors.append("默认 pack 未启用 source_evidence_enabled（请检查 kb-config.json）")
    if probe.get("facts"):
        errors.append("不存在型号自检未返回空，存在错误召回风险")

    ok = not errors and (not warnings if strict else True)
    return {
        "ok": ok,
        "vault": str(vault),
        "config": str(cfg_path),
        "coverage_report_updated": cov_updated,
        "catalog": str(cat_path) if cat_path else "",
        "index": {
            "schema_version": idx_build.get("schema_version"),
            "docs": idx_build.get("docs"),
            "evidence": idx_build.get("evidence"),
            "needs_rebuild": idx_check.get("needs_rebuild"),
        },
        "default_source_evidence_enabled": bool(probe.get("source_evidence_enabled")),
        "errors": errors,
        "warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Finalize and self-check an ADR-0005 light-mode vault.")
    sub = parser.add_subparsers(dest="command", required=True)
    fin = sub.add_parser("finalize", help="Enable light config, refresh coverage/index/catalog, and run self-checks")
    fin.add_argument("--vault", required=True, help="Knowledge base vault folder")
    fin.add_argument("--strict", action="store_true", help="Treat warnings as failures")
    args = parser.parse_args()
    result = finalize(Path(args.vault), strict=args.strict)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
