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
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import kb_index
import kb_lookup
from sections import classify as classify_subsections, load_dictionary, load_sections, not_applicable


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
    """Rebuild 01_知识库覆盖与缺口.md from live curated pages + v3 index subsection tags."""
    cov_path = vault / COVERAGE_REL
    cov_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path = vault / CONFIG_REL
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    dictionary = load_dictionary(vault)
    sec_rules = load_sections(cfg, dictionary)
    skipped_subs = not_applicable(dictionary)

    # Scan live curated pages and their H2 headings per module & per page.
    cur_root = vault / CUSTOMER_DIR
    curated_pages: dict[str, list[tuple[str, str]]] = {}
    curated_h2_pages: dict[tuple[str, str], list[str]] = {}
    page_h2_map: dict[str, set[str]] = {}
    if cur_root.is_dir():
        for md in sorted(cur_root.rglob("*.md")):
            parts = md.relative_to(cur_root).parts
            if len(parts) < 2:
                continue
            mod = parts[0]
            rel_no_ext = md.relative_to(vault).with_suffix("").as_posix()
            curated_pages.setdefault(mod, []).append((rel_no_ext, md.stem))
            txt = md.read_text(encoding="utf-8", errors="replace")
            h2s = {line[3:].strip() for line in txt.splitlines() if line.startswith("## ")}
            page_h2_map[rel_no_ext] = h2s
            for h in h2s:
                lst = curated_h2_pages.setdefault((mod, h), [])
                if md.stem not in lst:
                    lst.append(md.stem)

    # Query v3 index for live source doc counts and per-subsection source evidence stats.
    # Also scan cross-module source titles/headings so multi-topic files (e.g. company intro inside a
    # product catalog or FAQ inside a Word doc) are not missed under 10_公司概述 / 60_FAQ.
    mod_docs_total: dict[str, int] = {}
    mod_docs_valid: dict[str, int] = {}
    sub_ev_ids: dict[tuple[str, str], set[str]] = {}
    sub_doc_ids: dict[tuple[str, str], set[str]] = {}
    if (vault / kb_index.INDEX).is_file():
        conn = sqlite3.connect(kb_index.local_copy(vault))
        try:
            for mod, status in conn.execute("select module, status from docs where layer = '原文'").fetchall():
                m_top = str(mod or "").split("/")[0]
                if not m_top:
                    continue
                mod_docs_total[m_top] = mod_docs_total.get(m_top, 0) + 1
                if status == "有效":
                    mod_docs_valid[m_top] = mod_docs_valid.get(m_top, 0) + 1
            for mk, sub, eid, doc_id in conn.execute(
                "select s.module_key, s.subsection, e.evidence_id, e.doc_id from evidence_subsections s "
                "join evidence e on e.evidence_id = s.evidence_id where e.layer = '原文' and e.status = '有效'"
            ).fetchall():
                key = (mk, sub)
                sub_ev_ids.setdefault(key, set()).add(eid)
                sub_doc_ids.setdefault(key, set()).add(doc_id)
            faq_marker_re = re.compile(r"faq|常见问题|问答|q&a", re.I)
            # With a 客户词典 every heading is already tagged across modules at index time.
            cross_rows = [] if dictionary else conn.execute(
                "select evidence_id, doc_id, module, title, section from evidence "
                "where layer = '原文' and status = '有效'"
            ).fetchall()
            generic_sec_re = re.compile(r"^(?:第\s*\d+\s*页|正文|overview|intro|page\s*\d+)$", re.I)
            for eid, doc_id, mod, title, section in cross_rows:
                own_mk = MODULE_TO_SECTION_KEY.get(str(mod or "").split("/")[0], "")
                sec_clean = str(section or "").strip()
                heading_blob = sec_clean if (sec_clean and not generic_sec_re.match(sec_clean)) else f"{title or ''} {sec_clean}".strip()
                if not heading_blob:
                    continue
                for mk in ("company", "solution", "case", "industry", "faq"):
                    if mk == own_mk:
                        continue
                    if mk == "faq" and not faq_marker_re.search(f"{title or ''} {sec_clean}"):
                        continue
                    for sub_name in classify_subsections(heading_blob, sec_rules.get(mk, [])):
                        key = (mk, sub_name)
                        sub_ev_ids.setdefault(key, set()).add(eid)
                        sub_doc_ids.setdefault(key, set()).add(doc_id)
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    status_counts = {"有": 0, "已入索引（可直取）": 0, "薄弱（已入索引）": 0, "缺": 0, "不适用": 0}
    module_blocks: list[str] = []
    for mod_folder, sec_key in MODULE_TO_SECTION_KEY.items():
        pages = curated_pages.get(mod_folder, [])
        page_links = "、".join(f"[[{rel}|{stem}]]" for rel, stem in pages) if pages else "无"
        block = [
            f"## {mod_folder}",
            "",
            f"- 整理页：{page_links}",
            f"- 归入本模块的源文档：{mod_docs_total.get(mod_folder, 0)} 份（有效 {mod_docs_valid.get(mod_folder, 0)} 份；综合文档中的跨模块章节也已计入下表）",
            "",
            "| 小板块 | 正式页 | 原文索引 | 状态 | 说明 / 怎么补 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for sec in sec_rules.get(sec_key, []):
            name = sec["name"]
            ev_n = len(sub_ev_ids.get((sec_key, name), set()))
            doc_n = len(sub_doc_ids.get((sec_key, name), set()))
            matched_pages = curated_h2_pages.get((mod_folder, name), [])
            in_curated = bool(matched_pages)
            if (sec_key, name) in skipped_subs:
                curated_col = "、".join(matched_pages[:2]) if matched_pages else "—"
                idx_col = f"{ev_n} 条（{doc_n} 份）" if ev_n else "0 条"
                st = "不适用"
                how = skipped_subs[(sec_key, name)] or "客户词典标为不适用"
            elif in_curated:
                curated_col = "已整理（" + "、".join(matched_pages[:2]) + ("等" if len(matched_pages) > 2 else "") + "）"
                idx_col = f"{ev_n} 条（{doc_n} 份）" if ev_n else "散见于其他源文档"
                st = "有"
                how = ""
            elif ev_n == 0:
                curated_col = "未单写"
                idx_col = "0 条"
                st = "缺"
                how = sec.get("how", "")
            elif ev_n < 3 or doc_n <= 1:
                curated_col = "未单写"
                idx_col = f"{ev_n} 条（{doc_n} 份）"
                st = "薄弱（已入索引）"
                how = sec.get("how", "")
            else:
                curated_col = "未单写"
                idx_col = f"{ev_n} 条（{doc_n} 份）"
                st = "已入索引（可直取）"
                how = "写作时从索引按问题直取"
            status_counts[st] = status_counts.get(st, 0) + 1
            block.append(f"| {name} | {curated_col} | {idx_col} | {st} | {how} |")
        if mod_folder == "20_产品介绍":
            cat_pages = [(rel, stem) for rel, stem in pages if stem != "产品-总览"]
            if cat_pages:
                prod_subs = [s["name"] for s in sec_rules.get("product", [])]
                block.extend([
                    "",
                    "### 分产品大类覆盖情况",
                    "",
                    "| 产品大类页 | " + " | ".join(prod_subs) + " | 原件地图 |",
                    "| --- | " + " | ".join(":---:" for _ in prod_subs) + " | :---: |",
                ])
                for rel, stem in cat_pages:
                    h2s = page_h2_map.get(rel, set())
                    cells = ["有" if sub in h2s else "—" for sub in prod_subs]
                    has_map = "有" if any("原件地图" in h for h in h2s) else "—"
                    block.append(f"| [[{rel}|{stem}]] | " + " | ".join(cells) + f" | {has_map} |")
        block.append("")
        module_blocks.extend(block)

    summary = "，".join(f"{k} {v}" for k, v in status_counts.items() if v)
    lines = [
        "# 知识库覆盖与缺口",
        "",
        "<!-- compile-enterprise-knowledge -->",
        f"更新于 {datetime.now():%Y-%m-%d %H:%M}。",
        "",
        f"小板块状态：{summary}。",
        "“有”= 正式知识页已写该标准小项；“已入索引（可直取）”= 源资料已有足够内容并已入检索索引，轻量正式页未重复抄写，写作时按问题直取；"
        "“薄弱（已入索引）”= 源资料少于 3 条或仅 1 份来源；“缺”= 正式页与源资料均无该小项。小项分类按本库《客户词典》（[[05_数据与审核/20_知识库覆盖与缺口/02_客户词典|客户词典]]）给标题归类，分错了改词典答案后重跑 `kb_dictionary.py apply`；还没有词典时只用通用兜底词，结果仅供参考。",
        "",
        LIGHT_NOTICE.strip(),
        "",
        *module_blocks,
    ]
    cov_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return True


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
    sec_rules = load_sections(cfg, load_dictionary(vault))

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
    errors, warnings = _audit_curated_pages(vault)

    # Always rebuild index LAST after config and pages are settled, then refresh live coverage report.
    idx_build = kb_index.build(vault)
    cov_updated = _refresh_light_coverage_report(vault)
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
