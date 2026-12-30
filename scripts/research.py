#!/usr/bin/env python3
"""External research: public industry knowledge for gaps the client's own material cannot fill.

Works on the published vault alone (--vault), so a writer on another computer can use it in
the middle of an article; no run folder and no package are needed.

plan --from-gaps     reads 05_数据与审核/20_知识库覆盖与缺口, keeps the 缺 / 薄弱 sub-sections that
                     are public knowledge, and writes research/plan.md for a person to tick.
plan --from-outline  takes the outline sections a writer could not find; client-only ones are
                     reported (ask the client, never research), public ones already in
                     20_外部公共知识 are reused, the rest go straight to the to-do list, up to the
                     per-article budget.
import-plan          takes candidate questions from enrich-external-knowledge (TOP- by topic library, PL- by
                     product line), checks them (client-only, already researched, reusable) and merges them into
                     the same plan.md; competitor sites go to research-exclusions.json, never to kb-config.json.
                     Everything under 70_构建状态/research is written by this script only.
approve              moves ticked plan items (or --gaps / --all) to the to-do list.
collect              reads the model's answer-*.jsonl, checks every source and every line, and
                     writes evidence into 02_源资料/50_外部调研证据 and pages into
                     03_正式知识/20_外部公共知识; then refreshes the index and the writing catalog.
status / mark        what has been researched, what waits for a spot check, what is overdue.

Research never touches the client's own facts (capacity, certificates, cases, lead time, price):
those are client-only and go to CUS. Publishing never removes these two folders: they are
research's own, recorded in their own receipt.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from curate import CHECKED_TOKEN, squeezed
from kb_common import MODULES, frontmatter, load_json, parse_frontmatter, safe_name, vault_lock, write_json, write_text
from kb_index import build as build_index, tokens
from kb_lookup import classify, load_pages, load_rules, score, write_catalog
from refresh_navigation import obsidian_prefix


STATE = Path("05_数据与审核/70_构建状态/research")
COVERAGE = Path("05_数据与审核/20_知识库覆盖与缺口/01_知识库覆盖与缺口.md")
EVIDENCE = Path("02_源资料/50_外部调研证据")
PAGES = Path("03_正式知识/20_外部公共知识")
ARCHIVE = Path("05_数据与审核/60_版本归档/10_正式知识历史")
RECEIPT = Path("05_数据与审核/50_运行记录/research-receipt.json")
LOG = Path("05_数据与审核/50_运行记录/外部调研记录.jsonl")
EXT = re.compile(r"\{\{ext:(S\d+)-(\d+)\}\}")
REUSE_SCORE = 0.35
CLIENT_TEXT_SCORE = 0.6  # a plan item this close to a client page is flagged "原文可能已有"; a person decides
# Competitor names and sites from the ops materials: they only refuse research sources. They never reach kb-config.json's
# deny_terms, which the build's guard uses to delete words from the client's own text.
EXCLUSIONS = STATE / "research-exclusions.json"
ORIGINS = {"gaps": ("GAP-", "缺口"), "topics": ("TOP-", "话题库"), "product_lines": ("PL-", "产品线")}
PLAN_KEY = re.compile(r"^(GAP|TOP|PL)-")
TICKS = {"是", "要", "yes", "y", "Y", "✓", "√"}
EXCERPT_MAX = 1500
# Where an external page goes, by module key; industry knowledge is the usual one.
FOLDERS = {key: value.split("/")[0] for key, value in MODULES.items()}
README = """# 外部调研：怎么做

`todo.jsonl` 里一行一个缺口；客户的产品和已有外部页在 `context.json`（只读一次）。逐个调研，结果写进本目录的 `answer-<任意名字>.jsonl`（一行一个缺口），再运行
`research.py collect --vault <知识库>`。脚本会逐条核对，过不了的写清原因，改完再 collect。

## 只查公共知识
- 只查行业公共知识：标准含义、材料特性、工作原理、选型原则、行业工况、术语、认证和法规本身的含义。
- **不查客户自己的事**：产能、厂房、员工、证书、案例、交期、MOQ、价格、保修。这些只能问客户。
- 页面里不写客户名字，不写“我们”“本公司”，不把行业做法写成客户的能力。

## 来源
- 每个缺口最多搜 {searches} 次、用 {pages} 个网页（todo 里的 budget）。
- 优先：标准组织、行业协会、政府机构、学术资料，其次非竞品权威工程手册（`handbook`，仅限摘录通用公式、标准定义与工程机理，严禁品牌型号或推销文案）与专业技术媒体；百科只作辅助。
- **不用**：同行业其他制造商、品牌商、经销商的营销/产品页（竞品宣传）、电商平台、论坛、AI 生成内容，以及 kb-config.json 里 deny_terms 的名称。
- 摘录要逐字抄网页原文（可以是英文），不要改写。**每段抄完整的一段话**（约 {suggest} 个字符），能看出上下文；不要只抄半句或一个短语。每段不超过 1500 字，也不要整页照搬。
- **页面每条要点的意思都要能在它引用的摘录里找到。** 摘录里没有的推论、经验做法，要么不写，要么放进“## 需核实”。宁可页面短一点，也不要写摘录撑不住的话。
- 每页至少 {min_sources} 个非百科来源；只找到 1 个时，把要点都放进“## 需核实”，或写 not_found。
- 写进页面的数字至少要有 {numbers} 个不同来源（百科不算）对得上；对不上就并列写出来，标“需核实”。

## answer 的格式（一行一个 JSON）
```json
{{"gap_key": "GAP-industry-技术知识", "status": "done",
  "searches": ["butterfly valve seat material chemical resistance", "..."],
  "sources": [{{"id": "S1", "url": "https://...", "title": "网页标题", "publisher": "发布方",
               "publisher_type": "standard", "fetched_at": "{today}", "excerpts": ["原文摘录 1", "原文摘录 2"]}}],
  "page": {{"title": "阀座材料的耐化学性", "module": "industry", "aliases": ["阀座材料耐化学性", "seat material chemical resistance"],
           "markdown": "## 一句话说明\\n\\n- …… {{{{ext:S1-1}}}}\\n\\n## 技术知识\\n\\n- …… {{{{ext:S1-2}}}}{{{{ext:S2-1}}}}\\n\\n## 需核实\\n\\n- ……"}}}}
```
- `publisher_type`：{types}。
- `module`：industry（行业知识，最常用）、product、solution、faq、other。
- `aliases`：**中文和英文叫法都要有**（写作大纲多是英文、页面是中文，靠别名互相找到）；可以再加缩写和常见别称。
- 页面每条要点、每个表格行结尾都标 `{{{{ext:来源编号-摘录序号}}}}`；数字、标准号必须原样出现在引用的摘录里。
- 实在查不到可靠来源：写 `{{"gap_key": "…", "status": "not_found", "note": "查了什么、为什么不能用"}}`。
"""


def read(path: Path, default: Any) -> Any:
    return load_json(path) if path.is_file() else default


def state_of(vault: Path) -> dict[str, Any]:
    return read(vault / STATE / "state.json", {"gaps": {}})


def save_state(vault: Path, state: dict[str, Any]) -> None:
    write_json(vault / STATE / "state.json", state)


def todo_of(vault: Path) -> list[dict[str, Any]]:
    path = vault / STATE / "todo.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.is_file() else []


def save_todo(vault: Path, items: list[dict[str, Any]], rules: dict[str, Any]) -> None:
    folder = vault / STATE
    write_text(folder / "todo.jsonl", "".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items))
    # The client's field, once for the whole list (it used to ride on every to-do line: 24 lines = 18 KB to re-read).
    write_json(folder / "context.json", context(vault))
    budget = rules["budget"]
    write_text(folder / "README.md", README.format(searches=budget["searches_per_gap"], pages=budget["pages_per_gap"],
                                                   numbers=rules.get("number_sources", 2), today=date.today().isoformat(),
                                                   suggest=(rules.get("excerpt") or {}).get("suggest_chars", "150–800"),
                                                   min_sources=rules.get("sources_per_page", 2),
                                                   types="、".join(f"{k}（{v}）" for k, v in rules["source_types"].items())))


def context(vault: Path) -> dict[str, Any]:
    """What the researcher needs to know about the client's field, from the knowledge layer's page names."""
    pages = load_pages(vault)
    products = [p.title for p in pages if p.layer == "客户知识" and p.stem.startswith(("产品系列-", "产品大类-"))][:12]
    return {"products": products, "existing_external": [p.title for p in pages if p.layer == "外部公共知识"][:30]}


def todo_item(gap_key: str, question: str, origin: str, rules: dict[str, Any], **extra: Any) -> dict[str, Any]:
    budget = rules["budget"]
    return {"gap_key": gap_key, "question": question, "origin": origin,
            "budget": {"searches": budget["searches_per_gap"], "pages": budget["pages_per_gap"]}, **extra}


def coverage_gaps(vault: Path) -> list[dict[str, Any]]:
    """缺 / 薄弱 rows of the coverage page: (module, topic, sub-section, status, hint)."""
    path = vault / COVERAGE
    if not path.is_file():
        return []
    names = {value.split("/")[0]: key for key, value in MODULES.items()}
    module, topic, header, rows = None, "", None, []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            module, topic, header = names.get(line[3:].strip()), "", None
        elif line.startswith("### "):
            topic = line[4:].strip()
        elif line.startswith("|") and module:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cells[0] == "小板块":
                header = cells
            elif header and len(cells) == len(header) and not set(cells[0]) <= set("-: "):
                row = dict(zip(header, cells))
                if row.get("状态") in {"缺", "薄弱"}:
                    rows.append({"module": module, "topic": topic, "section": row["小板块"], "status": row["状态"],
                                 "hint": row.get("怎么补") or row.get("说明 / 怎么补", "")})
        elif not line.strip():
            continue
        else:
            header = None if not line.startswith("|") else header
    return rows


def asks_client(hint: str, rules: dict[str, Any]) -> bool:
    """The coverage page's hint says only the client can fill this sub-section."""
    hint = hint or ""
    if any(term in hint for term in rules.get("public_hint_terms", [])):
        return False
    return any(term in hint for term in rules.get("client_hint_terms", []))


def plan_from_gaps(vault: Path, rules: dict[str, Any]) -> dict[str, Any]:
    state = state_of(vault)
    public = set(rules.get("public_sections", []))
    client_modules = set(rules.get("client_modules", []))
    industry = str(rules.get("industry") or "").strip()
    items, client_only = [], []
    for row in coverage_gaps(vault):
        key = "-".join(["GAP", row["module"], *([safe_name(row["topic"])] if row["topic"] else []), safe_name(row["section"])])
        if state["gaps"].get(key, {}).get("status") in {"done", "todo"}:
            continue
        # A product's own parameters or a company's own capacity are the client's facts, whatever the section is called.
        # A hint that says to ask the client (e.g. 产业链: which links they make in-house) also makes it the client's,
        # unless the hint also offers research as a way to fill it.
        if row["module"] not in client_modules and row["section"] in public and classify(row["section"], rules) == "公共知识" \
                and not asks_client(row["hint"], rules):
            question = f"{industry}{row['section']}" if industry else f"{row['section']}（{row['topic'] or FOLDERS[row['module']]}）"
            items.append({**row, "gap_key": key, "question": question, "approve": "", "origin": "gaps"})
        else:
            client_only.append({**row, "gap_key": key})
    plan = read(vault / STATE / "plan.json", {})
    keep_ticks(plan.get("items", []), items)
    others = [i for i in plan.get("items", []) if i.get("origin", "gaps") != "gaps"]  # items imported by import-plan stay
    plan = {**plan, "items": others + items, "client_only": client_only, "at": datetime.now().isoformat(timespec="seconds")}
    write_json(vault / STATE / "plan.json", plan)
    render_plan(vault, plan)
    return {"plan": str(vault / STATE / "plan.md"), "public": len(items), "client_only": len(client_only),
            "next": "在 plan.md 的“要调研”列写“是”（或运行 approve --gaps 编号 / --all），再运行 research.py approve"}


def keep_ticks(old_items: list[dict[str, Any]], items: list[dict[str, Any]]) -> None:
    """A tick or a rewritten question survives a re-plan."""
    old = {i["gap_key"]: i for i in old_items}
    for item in items:
        if item["gap_key"] in old:
            item["approve"] = old[item["gap_key"]].get("approve", "")
            item["question"] = old[item["gap_key"]].get("question") or item["question"]


def cell(text: Any) -> str:
    return str(text or "").replace("|", "/").replace("\n", " ").strip()


def render_plan(vault: Path, plan: dict[str, Any]) -> None:
    """plan.md: one table for every origin (缺口 / 话题库 / 产品线), written only here."""
    imports = plan.get("imports") or {}
    lines = ["# 建议外部调研清单", "", "<!-- compile-enterprise-knowledge research -->",
             "只列网上能查到的公共知识；客户自己的事在后面，要问客户。",
             "要调研的在“要调研”列写“是”，“调研问题”可以改得更具体，然后运行 `research.py approve --vault <知识库>`。", ""]
    for origin, info in imports.items():
        label = ORIGINS[origin][1]
        lines.extend([f"## {label}识别摘要", "", *[f"- {s}" for s in info.get("summary") or []], ""])
    lines.extend(["| 编号 | 来源 | 模块 | 小板块 | 状态 | 调研问题 | 要调研 |", "| --- | --- | --- | --- | --- | --- | --- |"])
    lines.extend(f"| {i['gap_key']} | {ORIGINS[i.get('origin', 'gaps')][1]} | {MODULES[i['module']].split('/')[0]} | {cell(i['section'])} | "
                 f"{cell(i['status'])} | {cell(i['question'])} | {i.get('approve', '')} |" for i in plan.get("items", []))
    if plan.get("client_only"):
        lines.extend(["", "## 客户自己的事（不外部调研，要问客户）", "", "| 模块 | 页面 | 小板块 | 状态 | 怎么补 |", "| --- | --- | --- | --- | --- |"])
        lines.extend(f"| {MODULES[c['module']].split('/')[0]} | {c['topic']} | {c['section']} | {c['status']} | {c['hint']} |"
                     for c in plan["client_only"])
    for origin, info in imports.items():
        label = ORIGINS[origin][1]
        for key, title in (("client_only", "客户自己的事（不外部调研，要问客户）"), ("out_of_scope", "和客户业务无关（要做就改成要调研的题再导入）"),
                           ("pending", "待定（颜色或标注没说明，先不出题）"), ("already", "已经调研过或在待办里")):
            rows = info.get(key) or []
            if rows:
                lines.extend(["", f"## {label}：{title}", "", "| 内容 | 出处 |", "| --- | --- |"])
                lines.extend(f"| {cell(r.get('text'))} | {cell(r.get('source'))} |" for r in rows)
        if info.get("later"):
            lines.extend(["", f"{label}还有 {info['later']} 个题排在后几轮（本轮第 {info.get('round', 1)} 轮，共 {info.get('rounds', 1)} 轮）。"])
    write_text(vault / STATE / "plan.md", "\n".join(lines) + "\n")


def import_plan(vault: Path, rules: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Candidate questions from enrich-external-knowledge (by topic library or by product line) into plan.md / plan.json.

    The other skill never writes this folder; it hands its candidates here, and this is where they are checked."""
    origin = data.get("origin")
    if origin not in {"topics", "product_lines"}:
        raise SystemExit("origin 只能是 topics 或 product_lines")
    prefix = ORIGINS[origin][0]
    state, waiting = state_of(vault), {t["gap_key"] for t in todo_of(vault)}
    pages = load_pages(vault)
    external = [s for p in pages if p.layer == "外部公共知识" for s in p.sections if s.text]
    client = [s for p in pages if p.layer == "客户知识" for s in p.sections if s.text]
    items, client_only, already, errors = [], list(data.get("client_only") or []), list(data.get("already") or []), []
    seen: set[str] = set()
    for raw in data.get("items") or []:
        key, question = str(raw.get("key") or ""), str(raw.get("question") or "").strip()
        if not key.startswith(prefix) or not question:
            errors.append(f"{key or '?'}：编号要以 {prefix} 开头，调研问题不能空")
            continue
        if raw.get("module", "industry") not in MODULES:
            errors.append(f"{key}：module 只能是 {'、'.join(MODULES)}")
            continue
        if key in seen:
            continue
        seen.add(key)
        source = raw.get("source") or ORIGINS[origin][1]
        if classify(question, rules) == "客户专属":
            client_only.append({"text": question, "source": source})
            continue
        known = state["gaps"].get(key, {}).get("status")
        if key in waiting or known in {"todo", "done"}:
            already.append({"text": question, "source": f"{key}（{known or 'todo'}）"})
            continue
        wanted = set(tokens(question).split())
        status_text = "新题"
        best = max(((score(s, wanted), s) for s in external), key=lambda x: x[0], default=(0, None))
        if best[1] is not None and best[0] >= REUSE_SCORE:
            status_text = f"可复用：{best[1].page.stem}"
        else:
            near = max(((score(s, wanted), s) for s in client), key=lambda x: x[0], default=(0, None))
            if near[1] is not None and near[0] >= CLIENT_TEXT_SCORE:
                status_text = f"原文可能已有：{near[1].page.stem}"
        items.append({"gap_key": key, "origin": origin, "module": raw.get("module", "industry"),
                      "section": raw.get("section") or raw.get("product_line") or "", "status": status_text,
                      "question": question, "approve": "", "aliases": [str(a) for a in raw.get("aliases") or []],
                      "covered_topics": [str(t) for t in raw.get("covered_topics") or []], "product_line": raw.get("product_line", ""),
                      "priority": raw.get("priority", ""), "batch": data.get("batch", ""), "round": data.get("round", 1)})
    if errors:
        return {"failed": {"import": errors[:20]}}
    plan = read(vault / STATE / "plan.json", {"items": []})
    keep_ticks(plan.get("items", []), items)
    # Re-importing a round replaces that round; earlier rounds of the same origin stay listed (with their ticks).
    this_round = data.get("round", 1)
    others = [i for i in plan.get("items", []) if i.get("origin", "gaps") != origin or i.get("round", 1) != this_round]
    imports = {**(plan.get("imports") or {}), origin: {
        "batch": data.get("batch", ""), "summary": [str(s) for s in data.get("summary") or []], "client_only": client_only,
        "out_of_scope": data.get("out_of_scope") or [], "pending": data.get("pending") or [], "already": already,
        "round": data.get("round", 1), "rounds": data.get("rounds", 1), "later": data.get("later", 0),
        "at": datetime.now().isoformat(timespec="seconds")}}
    plan = {**plan, "items": others + items, "imports": imports}
    write_json(vault / STATE / "plan.json", plan)
    excluded = merge_exclusions(vault, data.get("exclusions") or {}, data.get("batch", ""))
    render_plan(vault, plan)
    return {"plan": str(vault / STATE / "plan.md"), "imported": len(items), "client_only": len(client_only), "already": len(already),
            "reusable": sum(1 for i in items if i["status"].startswith("可复用")), "excluded_sources": excluded,
            "next": "在 plan.md 的“要调研”列写“是”（或运行 approve --gaps 编号 / --all），再运行 research.py approve"}


def merge_exclusions(vault: Path, new: dict[str, Any], batch: str) -> dict[str, int]:
    path = vault / EXCLUSIONS
    current = read(path, {"domains": [], "names": []})
    own = {d.casefold().removeprefix("www.") for d in load_rules(vault).get("_own_domains", [])}
    domains = sorted({*current.get("domains", []), *(str(d).casefold().removeprefix("www.") for d in new.get("domains") or [] if str(d).strip())} - own)
    names = sorted({*current.get("names", []), *(str(n).strip() for n in new.get("names") or [] if len(str(n).strip()) >= 2)})
    if domains != current.get("domains") or names != current.get("names"):
        write_json(path, {"note": "只用于外部调研拒收来源；不是 kb-config.json 的 deny_terms，建库不读它", "domains": domains, "names": names,
                          "batches": sorted({*current.get("batches", []), *([batch] if batch else [])})})
    return {"domains": len(domains), "names": len(names)}


def with_exclusions(vault: Path, rules: dict[str, Any]) -> dict[str, Any]:
    """Research checks refuse kb-config's deny_terms and the ops materials' competitors together."""
    extra = read(vault / EXCLUSIONS, {})
    rules["_deny"] = list(dict.fromkeys([*rules.get("_deny", []), *extra.get("names", [])]))
    rules["_deny_domains"] = list(extra.get("domains", []))
    return rules


def approve(vault: Path, rules: dict[str, Any], keys: list[str], everything: bool) -> dict[str, Any]:
    plan = read(vault / STATE / "plan.json", {"items": []})
    ticked: dict[str, str] = {}
    page = vault / STATE / "plan.md"
    if page.is_file():
        for line in page.read_text(encoding="utf-8").splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            # 7 columns now (with 来源); 6 in plans written before it. The question and the tick are always the last two.
            if len(cells) in {6, 7} and PLAN_KEY.match(cells[0]):
                ticked[cells[0]] = cells[-2] if cells[-1] in TICKS else ""
    chosen = [i for i in plan["items"] if everything or i["gap_key"] in keys or ticked.get(i["gap_key"])]
    state, todo = state_of(vault), todo_of(vault)
    waiting = {t["gap_key"] for t in todo}
    for item in chosen:
        question = ticked.get(item["gap_key"]) or item["question"]
        origin = item.get("origin", "gaps")
        extra = {k: item[k] for k in ("aliases", "covered_topics", "product_line", "batch") if item.get(k)}
        if item["gap_key"] not in waiting:
            todo.append(todo_item(item["gap_key"], question, origin, rules, module=item["module"], section=item["section"],
                                  **extra))
        state["gaps"][item["gap_key"]] = {**state["gaps"].get(item["gap_key"], {}), "status": "todo", "question": question,
                                          "origin": origin, "planned_at": date.today().isoformat(), **extra}
    save_todo(vault, todo, rules)
    save_state(vault, state)
    return {"approved": [i["gap_key"] for i in chosen], "todo": len(todo), "next": f"按 {vault / STATE / 'README.md'} 调研，写 answer-*.jsonl，再运行 research.py collect"}


def plan_from_outline(vault: Path, rules: dict[str, Any], sections: list[str], article: str | None) -> dict[str, Any]:
    pages = [p for p in load_pages(vault) if p.layer == "外部公共知识"]
    state, todo = state_of(vault), todo_of(vault)
    waiting = {t["gap_key"] for t in todo}
    limit = rules["budget"]["gaps_per_article"]
    result: dict[str, list[Any]] = {"client_only": [], "reused": [], "todo": [], "over_budget": [], "already": []}
    for text in sections:
        key = "OL-" + hashlib.sha256(re.sub(r"[\W_]+", "", text.casefold()).encode("utf-8")).hexdigest()[:10]
        if classify(text, rules) == "客户专属":
            result["client_only"].append(text)
            continue
        wanted = set(tokens(text).split())
        best = max(((score(s, wanted), s) for p in pages for s in p.sections if s.text), key=lambda x: x[0], default=(0, None))
        if best[1] is not None and best[0] >= REUSE_SCORE:
            result["reused"].append({"section": text, "page": f"{best[1].page.stem}#{best[1].name}"})
            continue
        known = state["gaps"].get(key, {})
        if key in waiting or known.get("status") in {"todo", "done"}:
            result["already"].append({"section": text, "gap_key": key, "status": known.get("status", "todo")})
            continue
        if len(result["todo"]) >= limit:
            result["over_budget"].append(text)
            continue
        todo.append(todo_item(key, text, "outline", rules, article=article or "", module="industry"))
        state["gaps"][key] = {"status": "todo", "question": text, "origin": "outline", "article": article or "",
                              "planned_at": date.today().isoformat()}
        result["todo"].append({"section": text, "gap_key": key})
    save_todo(vault, todo, rules)
    save_state(vault, state)
    return {**result, "next": (f"按 {vault / STATE / 'README.md'} 调研 todo 里的缺口，写 answer-*.jsonl，再运行 research.py collect"
                               if result["todo"] else "没有要调研的缺口")}


def domain(url: str) -> str:
    return urlsplit(url).netloc.casefold().removeprefix("www.")


def check_answer(answer: dict[str, Any], item: dict[str, Any], rules: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    budget = item.get("budget", {})
    sources = answer.get("sources") or []
    if len(answer.get("searches") or []) > budget.get("searches", 99):
        errors.append(f"搜了 {len(answer['searches'])} 次，超过上限 {budget['searches']} 次")
    if not sources:
        errors.append("没有来源")
    if len(sources) > budget.get("pages", 99):
        errors.append(f"用了 {len(sources)} 个网页，超过上限 {budget['pages']} 个")
    deny = [t.casefold() for t in rules.get("_deny", []) if t]
    own_domains = [d.casefold().removeprefix("www.") for d in rules.get("_own_domains", []) if d]
    ids = set()
    for source in sources:
        name = source.get("id") or "?"
        ids.add(name)
        url = str(source.get("url") or "")
        if not re.match(r"https?://", url):
            errors.append(f"{name}：网址要以 http(s):// 开头")
        if source.get("publisher_type") not in rules["source_types"]:
            errors.append(f"{name}：publisher_type 只能是 {'、'.join(rules['source_types'])}")
        if source.get("publisher_type") in rules.get("excluded_publishers", []):
            errors.append(f"{name}：{source.get('publisher_type')} 类来源不能用")
        if any(domain(url) == d or domain(url).endswith("." + d) for d in own_domains):
            errors.append(f"{name}：客户自己的网站已经在知识库里，不算外部资料")
        if any(domain(url) == d or domain(url).endswith("." + d) for d in rules.get("_deny_domains", [])):
            errors.append(f"{name}：{domain(url)} 是运营资料里的竞品或参考网站（research-exclusions.json），不能当来源")
        blob = " ".join([url, str(source.get("title", "")), str(source.get("publisher", "")), *map(str, source.get("excerpts") or [])]).casefold()
        hit = [t for t in deny if t in blob]
        if hit:
            errors.append(f"{name}：出现了竞品或第三方名称 {'、'.join(hit[:3])}，不能用")
        if not source.get("excerpts"):
            errors.append(f"{name}：没有原文摘录")
        if any(len(str(e)) > EXCERPT_MAX for e in source.get("excerpts") or []):
            errors.append(f"{name}：摘录每段不超过 {EXCERPT_MAX} 字")
        try:
            date.fromisoformat(str(source.get("fetched_at", "")))
        except ValueError:
            errors.append(f"{name}：fetched_at 写成 YYYY-MM-DD")
    if len(ids) != len(sources):
        errors.append("来源编号（id）不能重复")
    page = answer.get("page") or {}
    markdown = str(page.get("markdown") or "")
    if not page.get("title"):
        errors.append("页面没有 title")
    if page.get("module", "industry") not in MODULES:
        errors.append(f"module 只能是 {'、'.join(MODULES)}")
    if "## 一句话说明" not in markdown:
        errors.append("页面要有 ## 一句话说明")
    # Writers search in English and the pages are written in Chinese; the aliases bridge the two.
    aliases = [str(a) for a in page.get("aliases") or []]
    if not any(re.search(r"[一-鿿]", a) for a in aliases) or not any(re.search(r"[A-Za-z]", a) for a in aliases):
        errors.append("aliases 要同时有中文和英文叫法（比如 “阀座材料耐化学性”“seat material chemical resistance”），写作时才能用两种语言找到这一页")
    excerpts = {(s.get("id"), str(i)): str(e) for s in sources for i, e in enumerate(s.get("excerpts") or [], start=1)}
    kinds = {s.get("id"): s.get("publisher_type") for s in sources}
    own = [t.casefold() for t in rules.get("_own", []) if len(t) >= 2]
    for number, line in enumerate(markdown.splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#") or re.fullmatch(r"\|?\s*:?-{3,}.*", text):
            continue
        cited = EXT.findall(text)
        if not cited:
            errors.append(f"第 {number} 行没有标出处 {{{{ext:来源-摘录}}}}")
            continue
        missing = [f"{s}-{i}" for s, i in cited if (s, i) not in excerpts]
        if missing:
            errors.append(f"第 {number} 行引用的摘录不存在：{'、'.join(missing)}")
            continue
        bare = EXT.sub("", text)
        if any(t in bare.casefold() for t in own) or re.search(r"(?i)我们|本公司|我司|\bour company\b", bare):
            errors.append(f"第 {number} 行写到了客户自己；外部公共知识页不写客户")
        numbers = CHECKED_TOKEN.findall(bare)
        source_text = squeezed(" ".join(excerpts[c] for c in cited))
        absent = [t for t in numbers if squeezed(t) not in source_text]
        if absent:
            errors.append(f"第 {number} 行的 {'、'.join(absent[:5])} 在引用的摘录里找不到")
        elif numbers and "需核实" not in bare:
            needed = rules.get("number_sources", 2)
            by_source: dict[str, str] = {}
            for s, i in cited:
                if kinds.get(s) != "reference":
                    by_source[s] = by_source.get(s, "") + " " + excerpts[(s, i)]
            squeezed_by_source = {s: squeezed(blob) for s, blob in by_source.items()}
            counts = {t: sum(1 for blob in squeezed_by_source.values() if squeezed(t) in blob) for t in dict.fromkeys(numbers)}
            weak = [t for t, c in counts.items() if c < needed]
            if weak:
                fewest = min(counts[t] for t in weak)
                errors.append(f"第 {number} 行的数字只有 {fewest} 个来源支撑（{'、'.join(weak[:5])}），至少要 {needed} 个；"
                              "对不上就并列写并标“需核实”")
    return errors


def soft_warnings(answer: dict[str, Any], rules: dict[str, Any]) -> list[str]:
    """Not refusals: an answer with one-line excerpts or a single source still goes in, flagged for the spot check.

    Short excerpts are how a page ends up saying more than its evidence does (P-006: 23-124 characters per excerpt)."""
    notes = []
    least = int((rules.get("excerpt") or {}).get("min_chars", 80))
    short = [f"{s.get('id')}-{i}" for s in answer.get("sources") or [] for i, e in enumerate(s.get("excerpts") or [], start=1)
             if len(str(e).strip()) < least]
    if short:
        notes.append(f"摘录太短（少于 {least} 个字符）：{'、'.join(short[:8])}{' 等' if len(short) > 8 else ''}。抽检时看要点是不是超出了摘录的意思")
    solid = {s.get("id") for s in answer.get("sources") or [] if s.get("publisher_type") != "reference"}
    if len(solid) < rules.get("sources_per_page", 2):
        notes.append(f"只有 {len(solid)} 个非百科来源，少于 {rules.get('sources_per_page', 2)} 个")
    return notes


def evidence_path(gap_key: str, source: dict[str, Any]) -> Path:
    digest = hashlib.sha256(str(source["url"]).encode("utf-8")).hexdigest()[:8]
    return EVIDENCE / safe_name(gap_key) / f"证据-{safe_name(str(source.get('publisher') or domain(source['url'])))[:40]}-{digest}.md"


def evidence_text(gap_key: str, source: dict[str, Any], question: str) -> str:
    digest = hashlib.sha256(str(source["url"]).encode("utf-8")).hexdigest()[:10]
    title = f"外部证据-{source.get('publisher') or domain(source['url'])}-{source.get('title', '')}".strip("-")
    fields = {"doc_id": f"EXT-EV-{digest}", "title": title[:120], "layer": "外部证据", "tier": "外部", "visibility": "internal",
              "uses": ["agent"], "status": "有效", "url": source["url"], "publisher": source.get("publisher", ""),
              "publisher_type": source.get("publisher_type", ""), "fetched_at": source.get("fetched_at", ""), "gap_key": gap_key}
    lines = [frontmatter(fields), "", f"# {fields['title']}", "",
             f"> **来源**：[{source.get('title') or source['url']}]({source['url']})",
             f"> - 发布方：{source.get('publisher', '')}（{source.get('publisher_type', '')}）",
             f"> - 抓取日期：{source.get('fetched_at', '')}",
             f"> - 调研问题：{question}",
             "> - 摘录逐字来自网页原文，只作行业公共知识的证据，不代表客户。", ""]
    for index, excerpt in enumerate(source.get("excerpts") or [], start=1):
        lines.extend([f"## 摘录 {index}", "", str(excerpt).strip(), ""])
    return "\n".join(lines).rstrip() + "\n"


def page_text(vault: Path, gap_key: str, answer: dict[str, Any], files: dict[str, str], rules: dict[str, Any],
              item: dict[str, Any] | None = None, warnings: list[str] | None = None) -> tuple[str, dict[str, Any]]:
    page = answer["page"]
    item = item or {}
    prefix = obsidian_prefix(vault)
    numbers: dict[tuple[str, str], int] = {}

    def cite(match: re.Match[str]) -> str:
        key = (match.group(1), match.group(2))
        number = numbers.setdefault(key, len(numbers) + 1)
        target = files[match.group(1)].removesuffix(".md")
        return f"[[{prefix}{target}#摘录 {match.group(2)}|〔{number}〕]]"

    today = date.today()
    due = today + timedelta(days=rules["budget"].get("review_days", 180))
    fields = {"doc_id": f"EXT-{safe_name(gap_key)}", "title": f"外部-{page['title']}", "layer": "外部公共知识", "tier": "外部",
              "origin": "external", "visibility": "internal", "uses": ["article", "agent"], "status": "待抽检",
              "module": f"{PAGES.name}/{FOLDERS[page.get('module', 'industry')]}", "gap_key": gap_key,
              "researched_at": today.isoformat(), "review_due": due.isoformat(), "sources": len(answer["sources"]),
              "generated_by": "compile-enterprise-knowledge research"}
    # The topic library's keywords come along as aliases, so a writer searching by keyword lands on this page.
    aliases = list(dict.fromkeys([str(a) for a in [*(page.get("aliases") or []), *(item.get("aliases") or [])] if str(a).strip()]))
    if aliases:
        fields["aliases"] = aliases
    if item.get("batch"):
        fields["ops_batch"] = item["batch"]
    if warnings:
        fields["check_notes"] = warnings  # what the spot check should look at first
    body = EXT.sub(cite, str(page["markdown"]).strip())
    notice = (f"> 外部公共知识：由 AI 按外部资料整理，每条〔n〕链接到证据摘录；只作行业背景和论据，不代表客户的能力、承诺或认证。"
              f"状态：待抽检；复查日期 {due.isoformat()}。")
    sources = ["", "## 来源", ""] + [f"- [{s.get('title') or s['url']}]({s['url']})（{s.get('publisher', '')}，{s.get('publisher_type', '')}，"
                                     f"抓取 {s.get('fetched_at', '')}）" for s in answer["sources"]]
    text = "\n".join([frontmatter(fields), "", f"# {page['title']}", "", notice, "", body, *sources]) + "\n"
    return text, fields


def archive(vault: Path, key: str, stamp: str) -> None:
    target = vault / key
    if target.is_file():
        backup = vault / ARCHIVE / stamp / key
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, backup)


def collect(vault: Path, rules: dict[str, Any]) -> dict[str, Any]:
    folder = vault / STATE
    todo = {t["gap_key"]: t for t in todo_of(vault)}
    state = state_of(vault)
    receipt = read(vault / RECEIPT, {"files": {}})
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    done, failed, not_found = [], {}, []
    warned: dict[str, list[str]] = {}
    answers = sorted(folder.glob("answer-*.jsonl"))
    for answer_file in answers:
        keep_lines = []
        for line in answer_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                answer = json.loads(line)
            except ValueError:
                failed[f"{answer_file.name}"] = ["有一行不是 JSON"]
                keep_lines.append(line)
                continue
            key = answer.get("gap_key")
            item = todo.get(key)
            if not item:
                failed[str(key)] = ["不在 todo.jsonl 里（已经收过，或编号写错）"]
                continue
            if answer.get("status") == "not_found":
                state["gaps"][key] = {**state["gaps"].get(key, {}), "status": "not_found", "note": answer.get("note", ""),
                                      "at": date.today().isoformat()}
                not_found.append(key)
                todo.pop(key)
                continue
            errors = check_answer(answer, item, rules)
            if errors:
                failed[key] = errors[:12]
                keep_lines.append(line)
                continue
            files: dict[str, str] = {}
            for source in answer["sources"]:
                relative = evidence_path(key, source)
                text = evidence_text(key, source, item["question"])
                archive(vault, relative.as_posix(), stamp)
                write_text(vault / relative, text)
                files[source["id"]] = relative.as_posix()
                receipt["files"][relative.as_posix()] = hashlib.sha256(text.encode("utf-8")).hexdigest()
            notes = soft_warnings(answer, rules)
            if notes:
                warned[key] = notes
            text, fields = page_text(vault, key, answer, files, rules, item, notes)
            previous = state["gaps"].get(key, {}).get("page")
            relative = (PAGES / FOLDERS[answer["page"].get("module", "industry")] / f"{safe_name(fields['title'])}.md").as_posix()
            for old in {previous, relative} - {None}:
                archive(vault, old, stamp)
            if previous and previous != relative and (vault / previous).is_file():
                (vault / previous).unlink()
            write_text(vault / relative, text)
            receipt["files"][relative] = hashlib.sha256(text.encode("utf-8")).hexdigest()
            state["gaps"][key] = {**state["gaps"].get(key, {}), "status": "done", "page": relative, "evidence": list(files.values()),
                                  "researched_at": fields["researched_at"], "review_due": fields["review_due"], "question": item["question"],
                                  **{k: item[k] for k in ("covered_topics", "batch") if item.get(k)},
                                  **({"check_notes": notes} if notes else {})}
            done.append({"gap_key": key, "page": relative})
            todo.pop(key)
            (vault / LOG).parent.mkdir(parents=True, exist_ok=True)
            with (vault / LOG).open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps({"at": stamp, "gap_key": key, "origin": item.get("origin"), "article": item.get("article", ""),
                                         "batch": item.get("batch", ""), "covered_topics": item.get("covered_topics", []),
                                         "page": relative, "sources": [s["url"] for s in answer["sources"]]}, ensure_ascii=False) + "\n")
        collected = folder / "collected"
        collected.mkdir(exist_ok=True)
        shutil.move(str(answer_file), collected / f"{stamp}-{answer_file.name}")
        if keep_lines:  # What did not pass stays where the model can fix it.
            write_text(answer_file, "\n".join(keep_lines) + "\n")
    save_todo(vault, list(todo.values()), rules)
    save_state(vault, state)
    write_json(vault / RECEIPT, receipt)
    index = None
    if done:
        index = build_index(vault)["chunks"]
        write_catalog(vault)
    pages_refreshed = safe_refresh(vault) if done or not_found else {}
    return {"done": done, "not_found": not_found, "failed": failed, "warnings": warned, "todo_left": len(todo), "index_chunks": index,
            "status_pages": pages_refreshed,
            "next": "改好 failed 里列出的问题再运行 collect" if failed else "完成；写作时用 kb_lookup.py pack 取用"}


def safe_refresh(vault: Path) -> dict[str, str]:
    """The overview and coverage refresh is a courtesy: research itself never fails because of it."""
    try:
        return refresh_status_pages(vault)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"总览 / 缺口页没刷新：{exc}"}


def external_pages(vault: Path) -> list[dict[str, Any]]:
    found = []
    for path in sorted((vault / PAGES).rglob("*.md")) if (vault / PAGES).is_dir() else []:
        fields = parse_frontmatter(path.read_text(encoding="utf-8"))
        if fields.get("origin") == "external":
            notes = fields.get("check_notes") or []
            if isinstance(notes, str):
                try:
                    notes = json.loads(notes)
                except ValueError:
                    notes = [notes]
            found.append({"page": path.relative_to(vault).as_posix(), "title": fields.get("title", path.stem),
                          "status": fields.get("status", ""), "review_due": fields.get("review_due", ""),
                          "gap_key": fields.get("gap_key", ""), "check_notes": list(notes)})
    return found


ORIGIN_OF = {"OL": "outline", "GAP": "gaps", "TOP": "topics", "PL": "product_lines"}
ORIGIN_LABEL = {"outline": "按文章", "gaps": "按缺口", "topics": "按话题库", "product_lines": "按产品线"}
CONCENTRATED = {"topics", "product_lines"}  # a whole round on purpose, as opposed to a section here and there for an article
PAGE_OWN_HEADINGS = {"一句话说明", "需核实", "来源"}
BLOCK_START, BLOCK_END = "<!-- external-research:start -->", "<!-- external-research:end -->"
DATE_FOLDER = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def origin_of(gap_key: str) -> str:
    return ORIGIN_OF.get(str(gap_key).split("-", 1)[0], "outline")


def evidence_warnings(vault: Path, gap_key: str, rules: dict[str, Any]) -> list[str]:
    """The new excerpt rules applied to a page already in the vault, from its evidence files (read only)."""
    folder = vault / EVIDENCE / safe_name(gap_key)
    sources = []
    for path in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        text = path.read_text(encoding="utf-8", errors="replace")
        fields = parse_frontmatter(text)
        excerpts = [part.strip() for part in re.split(r"(?m)^## 摘录 \d+\s*$", text)[1:]]
        sources.append({"id": path.stem[-8:], "publisher_type": fields.get("publisher_type", ""), "excerpts": excerpts})
    return soft_warnings({"sources": sources}, rules) if sources else ["找不到证据文件"]


def page_sections(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    return [h.strip() for h in re.findall(r"(?m)^## (.+)$", text) if h.strip() not in PAGE_OWN_HEADINGS]


def status(vault: Path, rules: dict[str, Any] | None = None) -> dict[str, Any]:
    state = state_of(vault)
    pages = external_pages(vault)
    rules = rules or load_rules(vault)
    today = date.today().isoformat()
    counts: dict[str, int] = {}
    for gap in state["gaps"].values():
        counts[gap.get("status", "")] = counts.get(gap.get("status", ""), 0) + 1
    by_origin: dict[str, int] = {}
    recheck = []
    for page in pages:
        if page["status"] == "已失效":
            continue
        origin = origin_of(page["gap_key"])
        by_origin[origin] = by_origin.get(origin, 0) + 1
        notes = page["check_notes"] or evidence_warnings(vault, page["gap_key"], rules)
        if notes:
            recheck.append({"page": page["page"], "title": page["title"], "notes": notes})
    plan = read(vault / STATE / "plan.json", {})
    waiting = {t["gap_key"] for t in todo_of(vault)}
    done = {k for k, g in state["gaps"].items() if g.get("status") in {"done", "todo", "not_found"}}
    untick = [i for i in plan.get("items", []) if not i.get("approve") and i["gap_key"] not in waiting and i["gap_key"] not in done]
    imports = {o: {k: v for k, v in info.items() if k in {"batch", "round", "rounds", "later", "at"}}
               for o, info in (plan.get("imports") or {}).items()}
    return {"gaps": counts, "todo": len(waiting), "pages": len(pages), "by_origin": by_origin,
            "concentrated": sum(by_origin.get(o, 0) for o in CONCENTRATED),
            "batches": sorted({g["batch"] for g in state["gaps"].values() if g.get("batch")}),
            "plan_waiting": len(untick), "imports": imports, "recheck": recheck,
            "to_spot_check": [p for p in pages if p["status"] == "待抽检"],
            "overdue": [p for p in pages if p["review_due"] and p["review_due"] < today and p["status"] != "已失效"]}


def overview_line(ext: dict[str, Any] | None) -> str:
    """The one line about external research in 00_知识库总览, shared by kb_status and collect."""
    ext = ext or {}
    origins = "、".join(f"{ORIGIN_LABEL[o]} {n}" for o, n in (ext.get("by_origin") or {}).items() if n)
    return (f"- 外部公共知识：{ext.get('pages', 0)} 页{'（' + origins + '）' if origins else ''}，"
            f"待抽检 {len(ext.get('to_spot_check') or [])} 页，过了复查日期 {len(ext.get('overdue') or [])} 页，"
            f"建议按新摘录规则重查 {len(ext.get('recheck') or [])} 页；待勾选 {ext.get('plan_waiting', 0)} 题，"
            f"待调研 {ext.get('todo', 0)} 题（`research.py status`）。")


def coverage_block(vault: Path) -> list[str]:
    """What 20_外部公共知识 adds to each coverage sub-section. Shown next to the client's own state, never changing it:
    a sub-section the client gave nothing for stays 缺 even when public knowledge is there."""
    rows = []
    for path in sorted((vault / PAGES).rglob("*.md")) if (vault / PAGES).is_dir() else []:
        fields = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
        if fields.get("origin") != "external" or fields.get("status") == "已失效":
            continue
        module = str(fields.get("module", "")).split("/")[-1] or path.parent.name
        for section in page_sections(path) or ["（未分小板块）"]:
            rows.append((module, section, path.stem, ORIGIN_LABEL[origin_of(fields.get("gap_key", ""))], fields.get("status", "")))
    if not rows:
        return []
    grouped: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for module, section, stem, origin, page_status in rows:
        grouped.setdefault((module, section), []).append((stem, origin, page_status))
    lines = [BLOCK_START, "## 外部公共知识已补", "",
             "外部调研补进来的行业公共知识，按页面里的小板块列出。只作补充：上面各小板块的状态只看客户自己的资料，"
             "“缺”“待整理”不会因为这里有外部页而改变；写作时先用客户原文，外部页作背景和论据。", "",
             "| 模块 | 小板块 | 外部页 | 来源 | 状态 |", "| --- | --- | --- | --- | --- |"]
    for (module, section), pages in sorted(grouped.items()):
        lines.append(f"| {module} | {section} | {'、'.join(f'[[{s}]]' for s, _, _ in pages)} | "
                     f"{'、'.join(sorted({o for _, o, _ in pages}))} | {'、'.join(sorted({st for _, _, st in pages}))} |")
    return [*lines, BLOCK_END]


def refresh_status_pages(vault: Path) -> dict[str, str]:
    """After collect / mark: the overview's external line and the coverage page's external block, nothing else.
    A page someone edited by hand (hash differs from the publish receipt) is left alone."""
    from kb_status import COVERAGE as COVERAGE_PAGE, OVERVIEW
    from publish_vault import normalized_hash
    from refresh_navigation import RECEIPT as PUBLISH_RECEIPT
    receipt = read(vault / PUBLISH_RECEIPT, {})
    result = {}
    line = overview_line(status(vault))
    block = coverage_block(vault)
    for key in (OVERVIEW, COVERAGE_PAGE):
        path = vault / key
        if not path.is_file():
            continue
        # Only our own line / marked block changes, the rest stays byte for byte, so a hand edit elsewhere survives.
        # The receipt hash moves along only when it matched before: a page that already differs (light_mode rewrites
        # the coverage page after publishing; or a person edited it) keeps its old hash and is reported as such.
        digest = (receipt.get("files") or {}).get(key.as_posix())
        tracked = bool(digest) and normalized_hash(path) == digest
        text = path.read_text(encoding="utf-8")
        if key == OVERVIEW:
            if re.search(r"(?m)^- 外部公共知识：.*$", text):
                new = re.sub(r"(?m)^- 外部公共知识：.*$", lambda _: line, text, count=1)
            else:
                new = re.sub(r"(?m)^(- 写作目录.*)$", lambda m: m.group(1) + "\n" + line, text, count=1)
        else:
            body = re.sub(re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END) + r"\n?", "", text, flags=re.S).rstrip()
            new = body + ("\n\n" + "\n".join(block) if block else "") + "\n"
        if new != text:
            write_text(path, new)
            if tracked:
                receipt["files"][key.as_posix()] = normalized_hash(path)
            result[key.as_posix()] = "已更新" if tracked or not digest else "已更新（页面和发布收据本来就不一致，收据没改）"
    if receipt and any(v == "已更新" for v in result.values()):
        write_json(vault / PUBLISH_RECEIPT, receipt)
    return result


def ops_dirs_of(vault: Path) -> list[Path]:
    """SEO-Runs/<项目>/03_运营策划 next to every 02_初筛记录 this vault was built from (read only)."""
    config = read(vault / STATE.parent / "kb-config.json", {}) or {}
    found = []
    for key in ((config.get("stage_authorization") or {}).get("packages") or {}):
        path = Path(key)
        if path.name.startswith("02_初筛记录"):
            found.append(path.parent / "03_运营策划")
    return found


def board(vault: Path, ops_dirs: list[Path] | None = None, rules: dict[str, Any] | None = None) -> dict[str, Any]:
    """One compact record for the governance dashboard: where this vault stands on external research, and what next."""
    rules = rules or load_rules(vault)
    ext = status(vault, rules)
    batches: list[str] = []
    files = 0
    for ops in ops_dirs if ops_dirs is not None else ops_dirs_of(vault):
        originals = ops / "原件"
        if originals.is_dir():
            for child in originals.iterdir():
                if child.is_dir() and DATE_FOLDER.match(child.name):
                    count = sum(1 for p in child.rglob("*") if p.is_file())
                    if count:
                        batches.append(child.name)
                        files += count
    client_modules, public = set(rules.get("client_modules", [])), set(rules.get("public_sections", []))
    public_gaps = sum(1 for row in coverage_gaps(vault) if row["module"] not in client_modules and row["section"] in public
                      and not asks_client(row["hint"], rules))
    latest = max(batches) if batches else ""
    used = ext["batches"] + [b for info in ext["imports"].values() for b in str(info.get("batch", "")).split("、") if b]
    if ext["overdue"]:
        stage = "要复查"
    elif ext["plan_waiting"]:
        stage = "待勾选"
    elif ext["todo"]:
        stage = "调研中"
    elif ext["to_spot_check"]:
        stage = "待抽检"
    elif latest and ext["concentrated"] and latest > max(used, default=""):
        stage = "有新资料"
    elif not ext["concentrated"] and latest:
        stage = "可以做·话题库"
    elif not ext["concentrated"] and public_gaps:
        stage = "可以做·产品线"
    else:
        stage = "已做" if ext["concentrated"] else "—"
    rounds = next((f"第 {i.get('round', 1)}/{i.get('rounds', 1)} 轮" for o, i in ext["imports"].items() if o in CONCENTRATED), "")
    return {"stage": stage, "pages": ext["pages"], "by_origin": ext["by_origin"], "concentrated": ext["concentrated"],
            "to_spot_check": len(ext["to_spot_check"]), "overdue": len(ext["overdue"]), "recheck": len(ext["recheck"]),
            "plan_waiting": ext["plan_waiting"], "todo": ext["todo"], "rounds": rounds, "public_gaps": public_gaps,
            "ops_latest": latest, "ops_files": files,
            # No concentrated round yet but something to do it from: ops materials, or public gaps for product lines.
            "eligible": "" if ext["concentrated"] or ext["todo"] or ext["plan_waiting"] else
                        ("话题库" if latest else "产品线" if public_gaps else "")}


def mark(vault: Path, page: str, new_status: str) -> dict[str, Any]:
    """A spot check's result: 有效 (checked), 待抽检, or 已失效 (writers stop seeing it)."""
    matches = [p for p in external_pages(vault) if Path(p["page"]).stem == page or p["page"] == page or p["title"] == page]
    if len(matches) != 1:
        raise SystemExit(f"找不到唯一的外部公共知识页：{page}")
    target = vault / matches[0]["page"]
    text = target.read_text(encoding="utf-8")
    archive(vault, matches[0]["page"], datetime.now().strftime("%Y%m%d-%H%M%S"))
    text = re.sub(r'(?m)^status: ".*"$', f'status: "{new_status}"', text, count=1)
    text = re.sub(r"状态：[^；]*；", f"状态：{new_status}；", text, count=1)
    if new_status == "有效":
        if re.search(r'(?m)^checked_at:', text):
            text = re.sub(r'(?m)^checked_at: ".*"$', f'checked_at: "{date.today().isoformat()}"', text, count=1)
        else:
            text = re.sub(r'(?m)^researched_at: ', f'checked_at: "{date.today().isoformat()}"\nresearched_at: ', text, count=1)
    write_text(target, text)
    fields = parse_frontmatter(text)
    state = state_of(vault)
    gap_key = fields.get("gap_key") or next((k for k, v in state["gaps"].items() if v.get("page") == matches[0]["page"]), None)
    if gap_key and gap_key in state["gaps"]:
        if new_status == "已失效":
            state["gaps"][gap_key]["status"] = "invalidated"
            state["gaps"][gap_key]["invalidated_at"] = date.today().isoformat()
            save_state(vault, state)
        elif state["gaps"][gap_key].get("status") == "invalidated":
            state["gaps"][gap_key]["status"] = "done"
            save_state(vault, state)
    build_index(vault)
    write_catalog(vault)
    return {"page": matches[0]["page"], "status": new_status, "status_pages": safe_refresh(vault)}


def main() -> int:
    parser = argparse.ArgumentParser(description="External research into 20_外部公共知识, on the vault alone.")
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("--vault", required=True)
    source = plan.add_mutually_exclusive_group(required=True)
    source.add_argument("--from-gaps", action="store_true", help="From the coverage page's 缺 / 薄弱 sub-sections")
    source.add_argument("--from-outline", action="append", help="Outline sections the knowledge base has nothing for; ; separated")
    plan.add_argument("--article", help="Article title, for the record")
    imp = sub.add_parser("import-plan", help="Candidates from enrich-external-knowledge (topic library / product lines)")
    imp.add_argument("--vault", required=True)
    imp.add_argument("--input", required=True, help="候选 JSON (schema research-import.v1)")
    ok = sub.add_parser("approve")
    ok.add_argument("--vault", required=True)
    ok.add_argument("--gaps", default="", help="Comma separated gap keys; without it, the ticks in plan.md")
    ok.add_argument("--all", action="store_true")
    for name in ("collect", "status"):
        sub.add_parser(name).add_argument("--vault", required=True)
    flag = sub.add_parser("mark")
    flag.add_argument("--vault", required=True)
    flag.add_argument("--page", required=True)
    flag.add_argument("--status", required=True, choices=["有效", "待抽检", "已失效"])
    args = parser.parse_args()
    vault = Path(args.vault).resolve()
    if not (vault / "01_工作台").is_dir():
        print(f"{vault} 不是知识库项目（没有 01_工作台）。")
        return 2
    rules = with_exclusions(vault, load_rules(vault))
    if args.command == "status":
        print(json.dumps(status(vault), ensure_ascii=False, indent=2))
        return 0
    if not vault_lock(vault, f"research.py {args.command}"):
        return 3
    if args.command == "plan" and args.from_gaps:
        result = plan_from_gaps(vault, rules)
    elif args.command == "plan":
        parts = [p.strip() for value in args.from_outline for p in re.split(r"[;；\n]", value) if p.strip()]
        result = plan_from_outline(vault, rules, parts, args.article)
    elif args.command == "import-plan":
        data = read(Path(args.input), None)
        if not isinstance(data, dict) or data.get("schema") != "research-import.v1":
            print(f"{args.input} 不是 research-import.v1 的候选 JSON。")
            return 2
        result = import_plan(vault, rules, data)
    elif args.command == "approve":
        result = approve(vault, rules, [k.strip() for k in args.gaps.split(",") if k.strip()], args.all)
    elif args.command == "collect":
        result = collect(vault, rules)
    else:
        result = mark(vault, args.page, args.status)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
