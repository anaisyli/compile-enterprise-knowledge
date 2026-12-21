#!/usr/bin/env python3
"""原文去向账与可找回自测：证明全库每段原文都有着落、写作时都找得到。

Every source passage (02_源资料 净化原文, status 有效) gets exactly one destination:

  正式页    a formal page cites its section in a written line
  程序表格  kb_tables.py copied it into a parameter table / 型号总表
  可检索    it carries a sub-section tag (客户词典 or fallback words) and stays in the index
  重复      the same text as an earlier passage
  噪音      its heading is marked noise in the 客户词典
  已替代    its document is replaced by a newer version (kb-config `superseded_docs`)
  未归类    none of the above: usually a heading the 客户词典 has not judged yet

Self-test: every distinct source section that is not noise or a duplicate is asked for once
through the same retrieval the writing pack uses (its heading, or document title + page for
generic headings, plus its model codes). A section counts as found when a passage of the same
document and section comes back among the candidates.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import kb_index
import kb_tables
import page_audit
from kb_common import write_json, write_text
from sections import heading_key, is_generic_heading, load_dictionary, normalize_heading, parse_tags


LEDGER_REL = Path("05_数据与审核/70_构建状态/source-ledger.json")
REPORT_REL = Path("05_数据与审核/20_知识库覆盖与缺口/03_原文去向与自测.md")
DESTINATIONS = ["正式页", "程序表格", "可检索", "重复", "噪音", "已替代", "未归类"]


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text or "")).strip().casefold()


def superseded_docs(vault: Path, config: dict[str, Any] | None = None) -> set[str]:
    """doc_ids of documents replaced by a newer version (kb-config.json `superseded_docs`)."""
    import json
    cfg = config
    if cfg is None:
        path = vault / kb_index.CONFIG_REL
        cfg = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    mapping = cfg.get("superseded_docs") or {}
    if not mapping:
        return set()
    src = page_audit.SourceIndex(vault)
    found = set()
    for old in mapping:
        doc = src.resolve(str(old)) or next((d for d, info in src.docs.items() if info["title"] == old or d == old), None)
        if doc:
            found.add(doc)
    return found


def build(vault: Path, *, self_test: bool = True, audits: list[page_audit.PageAudit] | None = None) -> dict[str, Any]:
    dictionary = load_dictionary(vault)
    replaced = superseded_docs(vault)
    audits = audits if audits is not None else page_audit.audit_vault(vault, replaced)
    cited = {e for a in audits for s in a.sections for f in s.facts if f.cited for e in f.evidence_ids}
    tabled = kb_tables.used_evidence(vault)
    conn = sqlite3.connect(kb_index.local_copy(vault))
    try:
        rows = conn.execute(
            "select e.evidence_id, e.doc_id, e.title, e.section, e.parent_section, e.exact_text, e.models, d.path "
            "from evidence e join docs d on d.doc_id = e.doc_id "
            "where e.layer = '原文' and e.status in ('有效', '已替代') order by d.path, e.rowid"
        ).fetchall()
        tagged = {r[0] for r in conn.execute("select distinct evidence_id from evidence_subsections")}
    finally:
        conn.close()
    seen_text: dict[str, str] = {}
    per_doc: dict[str, Counter[str]] = defaultdict(Counter)
    titles: dict[str, str] = {}
    unsorted: Counter[str] = Counter()
    destination: dict[str, str] = {}
    sections: dict[tuple[str, str], dict[str, Any]] = {}
    for eid, doc_id, title, section, parent, text, models, path in rows:
        titles[doc_id] = title or path
        where, key = heading_key(title or "", parent or "", section or "")
        mapped = parse_tags((dictionary.get(where) or {}).get(key)) if key else None
        norm = _norm_text(text)
        if doc_id in replaced:
            dest = "已替代"
        elif eid in cited:
            dest = "正式页"
        elif eid in tabled:
            dest = "程序表格"
        elif mapped == []:
            dest = "噪音"
        elif norm and norm in seen_text and seen_text[norm] != eid:
            dest = "重复"
        elif eid in tagged:
            dest = "可检索"
        else:
            dest = "未归类"
            unsorted[section or title or ""] += 1
        if norm and norm not in seen_text:
            seen_text[norm] = eid
        destination[eid] = dest
        per_doc[doc_id][dest] += 1
        if dest in {"正式页", "程序表格", "可检索", "未归类"}:
            info = sections.setdefault((doc_id, section or ""), {
                "doc_id": doc_id, "title": title or "", "section": section or "", "path": path,
                "models": [], "evidence_ids": [], "texts": set(),
            })
            info["evidence_ids"].append(eid)
            info["texts"].add(norm)
            try:
                import json
                info["models"] = list(dict.fromkeys([*info["models"], *json.loads(models or "[]")]))[:4]
            except ValueError:
                pass
    totals = Counter(destination.values())
    test = self_check(vault, list(sections.values()), dictionary) if self_test else {"ran": False}
    for info in sections.values():
        info.pop("texts", None)
    result = {
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "passages": len(destination),
        "totals": {d: totals.get(d, 0) for d in DESTINATIONS},
        "unsorted_headings": unsorted.most_common(30),
        "documents": [
            {"doc_id": d, "title": titles.get(d, d), **{k: c.get(k, 0) for k in DESTINATIONS}}
            for d, c in sorted(per_doc.items(), key=lambda x: titles.get(x[0], x[0]))
        ],
        "self_test": test,
    }
    write_json(vault / LEDGER_REL, result)
    write_text(vault / REPORT_REL, render(result))
    return result


def _question(item: dict[str, Any], client_terms: set[str]) -> str:
    parts = item["section"].split(" > ")
    section = parts[-1]
    title = re.split(r"\s+[–—|]\s+", item["title"])[0]
    if is_generic_heading(section) or re.search(r"⚠|图表描述|看图|图片\s*\d", section):
        section = parts[0]
    base = f"{title} {section}" if is_generic_heading(section) else section
    codes = [m for m in item["models"] if m.casefold() not in client_terms and not m.lower().endswith((".png", ".jpg"))]
    return " ".join([base, *codes[:3]]).strip()


def self_check(vault: Path, items: list[dict[str, Any]], dictionary: dict[str, Any]) -> dict[str, Any]:
    from kb_evidence import retrieve_for_questions

    client_terms = {str(t).casefold() for t in dictionary.get("client_terms") or []}
    questions = [{"question_id": f"S{i:05d}", "question": _question(item, client_terms)} for i, item in enumerate(items)]
    if not questions:
        return {"ran": True, "sections": 0, "found": 0, "missed": []}
    result = retrieve_for_questions(vault, questions, limit_per_question=8)
    if result.get("status") != "ok":
        return {"ran": False, "reason": result.get("reason", result.get("status"))}
    missed = []
    found = 0
    for item, q in zip(items, result["questions"]):
        pool = [*q.get("all_citable_candidates", []), *q.get("citable", []), *q.get("blocked", [])]
        key = normalize_heading(item["section"])
        # Found: the same section, or a passage with exactly the same text (a duplicate card elsewhere).
        short = sum(len(t) for t in item["texts"]) < 200  # A listing card: the same heading elsewhere is enough.
        if any((ev.get("doc_id") == item["doc_id"] or short) and normalize_heading(ev.get("section", "")) == key
               or _norm_text(ev.get("exact_text", "")) in item["texts"] for ev in pool):
            found += 1
        else:
            missed.append({"title": item["title"], "section": item["section"], "path": item["path"],
                           "passages": len(item["evidence_ids"]),
                           "question": q["question"]["question"]})
    return {"ran": True, "sections": len(items), "found": found, "missed": missed}


def _cell(text: Any) -> str:
    return str(text or "").replace("|", "／").replace("\n", " ").strip()


def render(result: dict[str, Any]) -> str:
    t = result["totals"]
    test = result["self_test"]
    lines = [
        "# 原文去向与自测",
        "",
        "<!-- compile-enterprise-knowledge -->",
        f"更新于 {result['updated']}。",
        "",
        f"全库共 {result['passages']} 段原文：" + "，".join(f"{d} {t[d]}" for d in DESTINATIONS) + "。",
        "",
        "- 正式页：正式知识页的正文行引用了这一段；程序表格：程序原样抄进了参数表或型号总表；"
        "可检索：已归到小板块、留在原文里，写作时按问题直取；重复：和前面某段文字相同；噪音：客户词典判为导航或页脚；"
        "已替代：所在文档已被新版本替代；未归类：哪儿都没去，通常是客户词典还没判过的新标题（运行 `kb_dictionary.py draft`）。",
        "",
    ]
    if test.get("ran"):
        pct = f"{test['found'] * 100 // test['sections']}%" if test["sections"] else "—"
        lines += [f"**可找回自测**：共 {test['sections']} 节，用标题和型号去试搜，找回 {test['found']} 节（{pct}），"
                  f"找不回 {len(test['missed'])} 节。", ""]
        if test["missed"]:
            lines += ["找不回的节（多半是标题太笼统或只有一种语言；补客户词典的别名，或把内容写进正式页）：", "",
                      "| 文档 | 节 | 试搜用的问题 |", "| --- | --- | --- |"]
            for m in test["missed"][:200]:
                sec_anchor = m["section"].split(" > ")[0].replace("|", " ").strip()
                lines.append(f"| {_cell(m['title'])} | [[{str(m['path'])[:-3]}#{sec_anchor}\\|{_cell(m['section'])}]] | {_cell(m['question'])} |")
            if len(test["missed"]) > 200:
                lines.append(f"| …… | 另有 {len(test['missed']) - 200} 节 | 见 source-ledger.json |")
            lines.append("")
    elif test.get("reason"):
        lines += [f"**可找回自测**没有运行：{test['reason']}", ""]
    if result["unsorted_headings"]:
        lines += ["## 未归类的标题", "", *[f"- {h or '（无标题）'}：{n} 段" for h, n in result["unsorted_headings"]], ""]
    lines += ["## 按文档", "", "| 文档 | " + " | ".join(DESTINATIONS) + " |", "| --- | " + " | ".join("---:" for _ in DESTINATIONS) + " |"]
    for doc in result["documents"]:
        lines.append(f"| {_cell(doc['title'])} | " + " | ".join(str(doc[d]) for d in DESTINATIONS) + " |")
    return "\n".join(lines).rstrip() + "\n"
