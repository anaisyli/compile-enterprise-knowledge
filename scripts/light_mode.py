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

import kb_dictionary
import kb_index
import kb_lookup
import kb_tables
import page_audit
import source_ledger
from kb_common import write_json
from sections import classify as classify_subsections, load_dictionary, load_sections, not_applicable


CONFIG_REL = Path("05_数据与审核/70_构建状态/kb-config.json")
FINALIZE_REL = Path("05_数据与审核/70_构建状态/light-finalize.json")
COVERAGE_REL = Path("05_数据与审核/20_知识库覆盖与缺口/01_知识库覆盖与缺口.md")
CUSTOMER_DIR = Path("03_正式知识/10_客户知识")
LIGHT_NOTICE = (
    "当前采用轻量模式（`pilot_source_evidence: true`）：全量原文与单品参数已入检索索引，"
    "写作时按问题直取；正式知识层仅保留高复用纯业务干货页与原件地图，不再要求把全部原文段重抄进整理页。\n\n"
)
META_INSTRUCTION_RE = re.compile(r"kb_lookup\.py|knowledge-index\.sqlite|本页不收录全量\s*SKU", re.I)
ALLOWED_SYSTEM_H2 = {"来源", "主要来源", "另见", "需核实", "公开表达限制", "使用限制", "通用口径与边界", "客户确认口径"}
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


def _refresh_light_coverage_report(vault: Path, audits: list[page_audit.PageAudit] | None = None,
                                   ledger: dict[str, Any] | None = None) -> dict[str, int]:
    """Rebuild 01_知识库覆盖与缺口.md from what the pages really say + v3 index subsection tags."""
    if audits is None:
        audits = page_audit.audit_vault(vault)
    covering: dict[tuple[str, str], list[str]] = {}
    written_only: dict[tuple[str, str], list[str]] = {}
    for audit in audits:
        if audit.empty:
            continue
        rel_parts = audit.path.relative_to(vault / CUSTOMER_DIR).parts
        if len(rel_parts) < 2:
            continue
        for sec in audit.sections:
            target = covering if sec.covers else written_only
            names = target.setdefault((rel_parts[0], sec.h2), [])
            if audit.path.stem not in names:
                names.append(audit.path.stem)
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
            if len(parts) < 2 or not md.stat().st_size:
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
    sub_text_docs: dict[tuple[str, str], dict[str, str]] = {}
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
            for mk, sub, eid, doc_id, text in conn.execute(
                "select s.module_key, s.subsection, e.evidence_id, e.doc_id, e.exact_text from evidence_subsections s "
                "join evidence e on e.evidence_id = s.evidence_id where e.layer = '原文' and e.status = '有效' "
                "order by e.doc_id, e.rowid"
            ).fetchall():
                key = (mk, sub)
                norm_t = re.sub(r"\s+", " ", str(text or "")).strip().casefold() or eid
                sub_text_docs.setdefault(key, {}).setdefault(norm_t, doc_id)
            faq_marker_re = re.compile(r"faq|常见问题|问答|q&a", re.I)
            # With a 客户词典 every heading is already tagged across modules at index time.
            cross_rows = [] if dictionary else conn.execute(
                "select evidence_id, doc_id, module, title, section, exact_text from evidence "
                "where layer = '原文' and status = '有效' order by doc_id, rowid"
            ).fetchall()
            generic_sec_re = re.compile(r"^(?:第\s*\d+\s*页|正文|overview|intro|page\s*\d+)$", re.I)
            for eid, doc_id, mod, title, section, text in cross_rows:
                own_mk = MODULE_TO_SECTION_KEY.get(str(mod or "").split("/")[0], "")
                sec_clean = str(section or "").strip()
                heading_blob = sec_clean if (sec_clean and not generic_sec_re.match(sec_clean)) else f"{title or ''} {sec_clean}".strip()
                if not heading_blob:
                    continue
                norm_t = re.sub(r"\s+", " ", str(text or "")).strip().casefold() or eid
                for mk in ("company", "solution", "case", "industry", "faq"):
                    if mk == own_mk:
                        continue
                    if mk == "faq" and not faq_marker_re.search(f"{title or ''} {sec_clean}"):
                        continue
                    for sub_name in classify_subsections(heading_blob, sec_rules.get(mk, [])):
                        key = (mk, sub_name)
                        sub_text_docs.setdefault(key, {}).setdefault(norm_t, doc_id)
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    status_counts = {"有": 0, "待整理": 0, "薄弱": 0, "缺": 0, "不适用": 0}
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
            dedup_map = sub_text_docs.get((sec_key, name), {})
            ev_n = len(dedup_map)  # Identical passages count once.
            doc_n = len(set(dedup_map.values()))  # Count distinct source docs after text dedup.
            matched_pages = covering.get((mod_folder, name), [])
            hollow = written_only.get((mod_folder, name), [])
            idx_col = f"{ev_n} 段（{doc_n} 份）" if ev_n else "0 段"
            if (sec_key, name) in skipped_subs:
                curated_col = "、".join(matched_pages[:2]) if matched_pages else "—"
                st = "不适用"
                how = skipped_subs[(sec_key, name)] or "客户词典标为不适用"
            elif matched_pages:
                curated_col = "已整理（" + "、".join(matched_pages[:2]) + ("等" if len(matched_pages) > 2 else "") + "）"
                st = "有"
                how = ""
            else:
                curated_col = ("写了但无实际内容（" + "、".join(hollow[:2]) + "：只有否定句或没有出处）") if hollow else "未写"
                if ev_n >= 3 and doc_n >= 2:
                    st = "待整理"
                    how = "原文里已有，下次整理时写进正式页（带出处）；整理前写作时也能按问题从原文直取"
                elif ev_n:
                    st = "薄弱"
                    how = sec.get("how", "")
                else:
                    st = "缺"
                    how = sec.get("how", "")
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
                    stem = Path(rel).name
                    cells = ["有" if stem in covering.get(("20_产品介绍", sub), []) else ("空" if sub in h2s else "—") for sub in prod_subs]
                    has_map = "有" if any("原件地图" in h for h in h2s) else "—"
                    block.append(f"| [[{rel}\\|{stem}]] | " + " | ".join(cells) + f" | {has_map} |")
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
        *([f"原文去向：全库 {ledger['passages']} 段，" + "，".join(f"{k} {v}" for k, v in ledger['totals'].items() if v)
           + (f"；可找回自测 {ledger['self_test']['found']}/{ledger['self_test']['sections']} 节" if ledger.get('self_test', {}).get('ran') else "")
           + "。明细见 [[05_数据与审核/20_知识库覆盖与缺口/03_原文去向与自测|原文去向与自测]]。"] if ledger else []),
        "“有”= 正式页在这个小项下写了带出处的实际内容（只写“没有/不得”、没有出处的不算）；“待整理”= 正式页还没写，但原文里已有 3 段以上、来自 2 份以上资料，下次整理时补进正式页（整理前写作也能按问题直取）；"
        "“薄弱”= 原文里只有零星内容；“缺”= 正式页和原文都没有；“不适用”= 客户词典标明这个客户没有这一项。原文段数相同文字只算一次。小项分类按本库《客户词典》（[[05_数据与审核/20_知识库覆盖与缺口/02_客户词典|客户词典]]）给标题归类，分错了改词典答案后重跑 `kb_dictionary.py apply`；还没有词典时只用通用兜底词，结果仅供参考。",
        "",
        LIGHT_NOTICE.strip(),
        "",
        *module_blocks,
    ]
    try:  # what external research added, next to (never instead of) the client's own state
        from research import coverage_block
        block = coverage_block(vault)
    except Exception:  # noqa: BLE001
        block = []
    if block:
        lines = [*lines, "", *block]
    cov_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return status_counts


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

        bad_table_links = [
            idx + 1
            for idx, line in enumerate(txt.splitlines())
            if line.lstrip().startswith("|") and re.search(r"\[\[[^\]\n]*(?<!\\)\|[^\]\n]*\]\]", line)
        ]
        if bad_table_links:
            lines_str = "、".join(f"L{n}" for n in bad_table_links[:5])
            errors.append(
                f"{rel} 的 Markdown 表格内存在未转义竖线的 Obsidian 链接（{lines_str}），"
                "会被拆成错列，请把表格内的 `[[路径|别名]]` 改为 `[[路径\\|别名]]`"
            )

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


MAX_MODEL_CHARS = 4000


def _audit_page_content(vault: Path, audits: list[page_audit.PageAudit]) -> tuple[list[str], list[str]]:
    """What the model wrote: citations, numbers that match the source, no hollow sections."""
    errors: list[str] = []
    warnings: list[str] = []
    for audit in audits:
        rel = audit.path.relative_to(vault / CUSTOMER_DIR).as_posix()
        if audit.empty:
            errors.append(f"{rel} 是空文件，删掉或写上内容")
            continue
        for sec in audit.sections:
            bad = [(f.text[:40], m) for f in sec.facts for m in f.mismatches]
            for text, token in bad[:5]:
                errors.append(f"{rel}「{sec.h2}」：“{token}”在所引原文里找不到（{text}…），按原文改正或换出处")
            uncited = [f.text for f in sec.facts if not f.cited]
            if uncited:
                warnings.append(f"{rel}「{sec.h2}」有 {len(uncited)} 行没有出处（如：{uncited[0][:40]}…），每条事实要链到原文小节")
            if sec.facts and not sec.program and all(f.negative for f in sec.facts) and sec.h2 not in page_audit.UNCHECKED_H2:
                warnings.append(f"{rel}「{sec.h2}」只写了“没有/不得”，缺口页按没写算；限制写进“需核实”或“公开表达限制”")
        if audit.model_chars > MAX_MODEL_CHARS:
            warnings.append(f"{rel} 模型写的正文约 {audit.model_chars} 字，超过 {MAX_MODEL_CHARS} 字；只留高复用结论，细节留在原文")
        if not any(s.covers for s in audit.sections):
            warnings.append(f"{rel} 没有一节带出处的实际内容，只有导航或空话")
        h2_counts: dict[str, int] = {}
        for sec in audit.sections:
            h2_counts[sec.h2] = h2_counts.get(sec.h2, 0) + 1
        if h2_counts.get("参数", 0) > 1:
            warnings.append(f"{rel} 有两个“参数”节：参数表由程序生成，不要再手写")
        if audit.links_to_superseded:
            warnings.append(f"{rel} 链接了已被替代的文档：{'、'.join(audit.links_to_superseded[:3])}，改链到新版本")
    return errors, warnings


_WIKILINK_RE = re.compile(r"\[\[([^\]]+?)\]\]")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.S)


def _audit_light_guardrails(vault: Path) -> tuple[list[str], list[str]]:
    """5.2 bypass-2 (T3/T4 or non-article source refs) & 5.3 hard-term scan on published light curated pages."""
    import guard_blocks

    errors: list[str] = []
    warnings: list[str] = []
    root = vault / CUSTOMER_DIR
    if not root.is_dir():
        return errors, warnings

    cfg_path = vault / CONFIG_REL
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    own_domains = {str(d).casefold().lstrip("www.") for d in (cfg.get("own_domains") or []) if d}
    own_contacts = {re.sub(r"[\s\-()]+", "", str(c)) for c in (cfg.get("own_contacts") or []) if c}
    hard_terms_list = list(cfg.get("deny_terms") or [])
    guard_terms_path = vault / "05_数据与审核/70_构建状态/guard-terms.json"
    if guard_terms_path.is_file():
        try:
            gt = json.loads(guard_terms_path.read_text(encoding="utf-8"))
            hard_terms_list.extend(gt.get("hard") or [])
        except (OSError, json.JSONDecodeError):
            pass
    compiled_hard = guard_blocks.compile_terms(hard_terms_list)

    # Load source doc tier & uses from index (if available) to catch T3/T4 / non-article citations
    doc_meta: dict[str, tuple[str, list[str]]] = {}
    if (vault / kb_index.INDEX).is_file():
        conn = sqlite3.connect(kb_index.local_copy(vault))
        try:
            if conn.execute("select 1 from sqlite_master where name = 'doc_meta'").fetchone():
                source_rows = conn.execute(
                    "select docs.path, docs.tier, doc_meta.uses from docs "
                    "left join doc_meta using (doc_id) where docs.layer = '原文'"
                )
            else:
                cols = {r[1] for r in conn.execute("pragma table_info(docs)")}
                legacy_uses = "uses" if "uses" in cols else "''"
                source_rows = conn.execute(f"select path, tier, {legacy_uses} from docs where layer = '原文'")
            for dpath, tier, uses_raw in source_rows:
                try:
                    uses = json.loads(uses_raw) if isinstance(uses_raw, str) and uses_raw.startswith("[") else str(uses_raw or "").split(",")
                except json.JSONDecodeError:
                    uses = []
                norm = str(dpath or "").replace("\\", "/").removesuffix(".md")
                doc_meta[norm] = (str(tier or ""), [u.strip() for u in uses if u.strip()])
                doc_meta[Path(norm).name] = (str(tier or ""), [u.strip() for u in uses if u.strip()])
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    for md in sorted(root.rglob("*.md")):
        if not md.stat().st_size:
            continue
        rel = md.relative_to(root).as_posix()
        raw_txt = md.read_text(encoding="utf-8", errors="replace")
        body = _FRONTMATTER_RE.sub("", raw_txt)
        body_no_map = re.split(r"(?m)^## [^\n]*原件地图", body, maxsplit=1)[0]

        # 5.2 bypass-2: warn (error in strict) if formal page cites T3/T4 or non-article source
        if doc_meta:
            bad_refs: list[str] = []
            for m in _WIKILINK_RE.finditer(body_no_map):
                target = m.group(1).split("|", 1)[0].rstrip("\\").split("#", 1)[0].strip().replace("\\", "/").removesuffix(".md")
                meta = doc_meta.get(target) or doc_meta.get(Path(target).name)
                if not meta:
                    continue
                tier, uses = meta
                if tier in {"T3", "T4"} or (uses and "article" not in uses):
                    label = f"{Path(target).name}({tier or '非公开用途'})"
                    if label not in bad_refs:
                        bad_refs.append(label)
            if bad_refs:
                warnings.append(
                    f"{rel} 引用了不可直接用于文章的 T3/T4 或非 article 用途来源：{'、'.join(bad_refs[:5])}（单次沟通要点/产品表字段不可直接升级为客户正式事实）"
                )

        # 5.3 hard-pattern + deny/hard-term scan on published light curated pages
        # Strip wikilink targets so file paths don't false-positive, keep visible text
        scan_text = _WIKILINK_RE.sub(lambda m: m.group(1).split("|", 1)[-1], body_no_map)
        for pname, pat in guard_blocks.HARD_PATTERNS.items():
            hit = pat.search(scan_text)
            if hit:
                errors.append(f"{rel} 命中硬敏感词规则（{pname}：{hit.group(0)[:40]}），请删除后再发布")
        for em in guard_blocks.EMAIL.finditer(scan_text):
            dom = em.group(1).casefold().lstrip("www.")
            if dom not in own_domains:
                errors.append(f"{rel} 命中非自有邮箱（{em.group(0)}），请删除后再发布")
                break
        for ph in guard_blocks.MOBILE_CN.finditer(scan_text):
            if re.sub(r"[\s\-()]+", "", ph.group(0)) not in own_contacts:
                errors.append(f"{rel} 命中非自有手机号（{ph.group(0)}），请删除后再发布")
                break
        for lp in guard_blocks.LABELLED_PHONE.finditer(scan_text):
            digits = re.sub(r"[\s\-()]+", "", lp.group(0))
            if not any(oc and oc in digits for oc in own_contacts):
                errors.append(f"{rel} 命中非自有联系电话（{lp.group(0)[:30]}），请删除后再发布")
                break
        if compiled_hard is not None:
            hit = compiled_hard.search(scan_text)
            if hit:
                errors.append(f"{rel} 命中项目禁用/硬词（{hit.group(0)}），请删除后再发布")
    return errors, warnings


def finalize(vault: Path, *, strict: bool = False) -> dict[str, Any]:
    vault = vault.resolve()
    cfg_path = _enable_light_config(vault)
    kb_index.build(vault)
    tables = kb_tables.generate(vault)  # Program-written 参数 / 客户确认口径 blocks first, from the fresh index.
    errors, warnings = _audit_curated_pages(vault)
    guard_errors, guard_warnings = _audit_light_guardrails(vault)
    errors += guard_errors
    warnings += guard_warnings
    replaced = source_ledger.superseded_docs(vault)
    audits = page_audit.audit_vault(vault, replaced)
    page_errors, page_warnings = _audit_page_content(vault, audits)
    errors += page_errors
    warnings += page_warnings

    # Always rebuild index LAST after config and pages are settled, then refresh ledger and coverage report.
    idx_build = kb_index.build(vault)
    audits = page_audit.audit_vault(vault, replaced)
    ledger = source_ledger.build(vault, audits=audits)
    if ledger["totals"].get("未归类"):
        warnings.append(f"{ledger['totals']['未归类']} 段原文没有去处（多为客户词典没判过的新标题），运行 kb_dictionary.py draft 补判")
    dictionary_data = load_dictionary(vault)
    if dictionary_data:
        judged_vals = [*(dictionary_data.get("headings") or {}).values(), *(dictionary_data.get("titles") or {}).values()]
        total_judged = len(judged_vals)
        noise_judged = sum(1 for vals in judged_vals if kb_dictionary._is_noise_tags(vals if isinstance(vals, list) else [str(vals)]))
        noise_passages = int(ledger["totals"].get("噪音") or 0)
        total_passages = int(ledger.get("passages") or 0)
        if (total_judged >= 50 and noise_judged / total_judged >= 0.75
                and total_passages >= 50 and noise_passages / total_passages >= 0.55):
            warnings.append(
                f"客户词典中 {noise_judged}/{total_judged}（{round(noise_judged * 100 / total_judged)}%）个标题被标为 noise，"
                f"导致 {noise_passages}/{total_passages}（{round(noise_passages * 100 / total_passages)}%）段原文归入噪音，"
                "疑似存在批量误标；请核查 02_客户词典.md 并用 kb_dictionary.py draft --all 重判"
            )
    section_counts = _refresh_light_coverage_report(vault, audits, ledger)
    cov_updated = True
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

    dict_status = kb_dictionary.status(vault)
    dictionary_pending = int(dict_status.get("new_headings") or 0) if dict_status.get("exists") else 0
    finished_at = datetime.now().isoformat(timespec="seconds")
    ok = not errors and (not warnings if strict else True)
    ledger_summary = {
        "passages": ledger["passages"],
        "totals": ledger["totals"],
        "self_test": {k: ledger["self_test"].get(k) for k in ("sections", "found")},
    }
    receipt_payload = {
        "ok": ok,
        "strict": bool(strict),
        "finished_at": finished_at,
        "errors": errors,
        "warnings": warnings,
        "program_tables": tables,
        "ledger": ledger_summary,
        "self_test": ledger_summary["self_test"],
        "section_counts": section_counts,
        "dictionary_exists": bool(dict_status.get("exists")),
        "dictionary_pending": dictionary_pending,
    }
    write_json(vault / FINALIZE_REL, receipt_payload)
    summary_path = vault / "05_数据与审核/70_构建状态/kb-summary.json"
    if summary_path.is_file():
        try:
            summary_data = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(summary_data, dict):
                summary_data.update({
                    "generated_at": finished_at.replace(" ", "T"),
                    "light_version": bool(ok),
                    "finalize_ok": bool(ok),
                    "section_counts": section_counts,
                    "self_test": ledger_summary["self_test"],
                    "dictionary_pending": dictionary_pending,
                    "index_exists": True,
                })
                write_json(summary_path, summary_data)
        except Exception:
            pass
    return {
        "ok": ok,
        "strict": bool(strict),
        "finished_at": finished_at,
        "finalize_receipt": str(vault / FINALIZE_REL),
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
        "program_tables": tables,
        "ledger": ledger_summary,
        "section_counts": section_counts,
        "dictionary_pending": dictionary_pending,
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
