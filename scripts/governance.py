#!/usr/bin/env python3
"""Turn everything that needs a decision into manage-article-knowledge style ledgers.

Risky content is published with a mark rather than held back, so these ledgers are where
a person sees it. Each problem lives in one place: CUS holds every question for the client,
MAT holds material that needs processing, ANM holds risks the team judges itself. Items
with the same cause, owner, and closing condition are one entry. IDs are stable across
reruns, and what a person writes into a ledger survives the next build.
"""

from __future__ import annotations

import csv
import hashlib
import re
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Callable

from guard_blocks import contact_hits
from kb_common import load_json, normalize_space, remaining_ocr_pages, write_json, write_text
from routing import clean_name


LEDGERS = {
    "CUS": ("05_数据与审核/30_异常与待决定/10_待客户补充/01_待客户补充事项.md", "待客户补充事项",
            "所有要客户回答的问题；客户回复核验前不得写成已确认。"),
    "MAT": ("05_数据与审核/30_异常与待决定/20_源资料处理/01_源资料处理台账.md", "源资料处理台账",
            "资料要处理的事项：要识别的图片、读不出的文件、表格问题、待判断的产品表。"),
    "ANM": ("05_数据与审核/30_异常与待决定/30_源文与事实异常/01_源文与事实异常台账.md", "源文与事实异常台账",
            "内部要判断的风险：内容已入库并标 ⚠，不静默改成正式事实。"),
}
COLUMNS = {
    "CUS": ["CUS ID", "要问客户什么", "涉及", "当前阶段", "下一责任人", "最近更新"],
    "MAT": ["MAT ID", "事项", "涉及", "当前阶段", "下一责任人", "最近更新"],
    "ANM": ["ANM ID", "发生了什么", "涉及", "当前阶段", "下一责任人", "最近更新"],
}
# A person may change these; the next build keeps what they wrote.
HUMAN_COLUMNS = ("当前阶段", "下一责任人")
RECORD_HEADING = "#### 处理记录"
SOLVED_STAGE = "系统已解决，待确认"
CLOSED_STAGES = {"已完成", "已关闭", "已解决", "无需询问", "已核实，可结案", SOLVED_STAGE}
FOUNDED = re.compile(r"(?i)(?:成立于|始建于|创立于|创建于|建厂于|established(?:\s+in)?|founded(?:\s+in)?)\s*[:：]?\s*((?:19|20)\d{2})"
                     r"|((?:19|20)\d{2})\s*年\s*(?:成立|创立|创建|建厂)"
                     r"|((?:19|20)\d{2})\s+(?:[A-Z][A-Za-z]+\s+)?estab[-\s]?lished\b")
STAFF = re.compile(r"(?i)(?:员工|工人|employees|workers)\s*[:：]?\s*(?:约|超过|逾|over|about|more than)?\s*(\d{2,5})"
                   r"|(\d{2,5})\s*(?:\+\s*)?(?:名员工|名工人|余名员工|多名员工|employees|workers)")
MAX_CELL = 80
MAX_SNIPPET = 40
HEAVY_SHARE = 0.2
HEAVY_MIN = 3
STYLE_LIKE = re.compile(r"^[\w#./-]+(?:\s[\w#./-]+){0,2}$")


def screening_location_resolved(location: str, blocks: list[dict[str, Any]]) -> bool:
    """Close a screening locator only when its reviewed content was actually removed."""
    if any(b.get("status") == "removed" and
           b.get("reviewed_removal", {}).get("screening_locator") == location for b in blocks):
        return True
    match = re.match(r"(?i)^page (\d+)\s+整页删除", location)
    if match:
        page_blocks = [b for b in blocks if re.match(rf"^page {match[1]}(?: |$)", b.get("locator", ""))]
        return bool(page_blocks) and all(b.get("status") == "removed" for b in page_blocks)
    return False


def screening_contacts_resolved(doc: dict[str, Any], locations: list[str],
                                blocks: list[dict[str, Any]], own_domains: set[str],
                                own_contacts: list[str]) -> bool:
    """Own website contacts follow the same policy as company marketing pages."""
    if not locations or not all(re.search(r"(?i)联系|电话|邮箱|email|phone", loc) for loc in locations):
        return False
    folder = doc.get("folder", "")
    if doc.get("resource_type") != "marketing" and not (folder == "官网页面" or folder.startswith("官网页面/")):
        return False
    remaining = [b for b in blocks if b.get("status") not in {"removed", "dropped"}
                 and b.get("kind") == "text"]
    return bool(remaining) and not any(contact_hits(b["text"], own_domains, own_contacts) for b in remaining)


class Registry:
    """Stable numbering: the same problem keeps its ID from run to run."""

    def __init__(self, path: Path, project_id: str) -> None:
        self.path = path
        self.project = project_id
        self.ids: dict[str, dict[str, int]] = load_json(path) if path.is_file() else {}

    def number(self, table: str, key: str) -> int:
        entries = self.ids.setdefault(table, {})
        if key not in entries:
            entries[key] = max(entries.values(), default=0) + 1
        return entries[key]

    def id_for(self, kind: str, key: str) -> str:
        return f"{self.project}-{kind}-{self.number(kind, key):03d}"

    def save(self) -> None:
        write_json(self.path, self.ids)


def link(doc: dict[str, Any], group: str | None = None) -> str:
    if doc.get("unpublished"):
        # There is no page to link to; a link would be dead.
        return f"《{doc['title']}》（{doc['unpublished']}）"
    stem = Path(doc["file_name"]).stem
    return f"[[{stem}#{group}|{doc['title']} · {group}]]" if group else f"[[{stem}]]"


def short(text: str, limit: int = MAX_CELL) -> str:
    text = normalize_space(text).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def internal_reference(doc):
    return doc.get("role") == "industry_background" or any("行业知识库" in str(doc.get(k) or "") for k in
               ("original_name", "title", "display_name", "source_relpath", "package_path")) or doc.get("screen_reason") == "shared_industry_kb"


def fact_candidate(label, match, text):
    """Reject other events and column spillover before comparing company claims."""
    left = re.split(r"[。；;!?，,\n]", text[max(0, match.start()-100):match.start()])[-1]
    right = text[match.end():match.end()+50]
    if label == "成立年份":
        if re.search(r"工厂|建厂|车间|部门|事业部|分公司|子公司|品牌|生产线|办事处|\b(factory|plant|division|department|subsidiary|branch|brand|workshop|production line)\b", left + match.group(), re.I):
            return False
        return not re.match(r"\s*(?:了)?(?:首家|第一家|自有)?(?:工厂|分公司|事业部|国际业务部|子公司|品牌)", right)
    if match.group(1) and (re.search(r"\d\s*\+?\s*(?:excellent\s+)?$", left, re.I)
                           or re.match(r"\s*\+?\s*(?:export|countries|markets|出口|国家|市场|条产线|㎡|%|年)", right, re.I)):
        return False
    return not re.search(r"截至\s*\d{4}|\d{4}\s*年|as of\s+\d{4}|研发|技术部|车间|department|subsidiary", left, re.I)


_CN_COMPANY_RE = re.compile(r"[\u4e00-\u9fff（）()]{2,24}(?:有限责任公司|股份有限公司|科技有限公司|有限公司|集团公司)")
_EN_COMPANY_RE = re.compile(
    r"\b[A-Z][A-Za-z0-9&.,\-]+(?:\s+[A-Za-z0-9&.,\-]+){1,7}\s+(?:Co\.?,?\s*Ltd\.?|Ltd\.?|Inc\.?|Corp\.?|GmbH|LLC)\b"
)


def _norm_company(text: str) -> str:
    return re.sub(r"[\s.,()（）\-_]+", "", str(text or "")).casefold()


def _has_third_party_company(clause: str, own_terms: list[str] | set[str] | None) -> bool:
    """Return True when the clause names a specific company outside own_terms."""
    if not own_terms:
        return False
    own_norm = [_norm_company(t) for t in own_terms if _norm_company(t) and len(_norm_company(t)) >= 2]
    if not own_norm:
        return False
    candidates = [m.group(0) for m in _CN_COMPANY_RE.finditer(clause)] + [
        m.group(0) for m in _EN_COMPANY_RE.finditer(clause)
    ]
    if not candidates:
        return False
    for name in candidates:
        nc = _norm_company(name)
        if any(o in nc or nc in o for o in own_norm):
            return False
    return True


def company_facts(
    blocks: list[dict[str, Any]],
    docs: dict[str, dict[str, Any]],
    sources=None,
    own_terms: list[str] | set[str] | None = None,
    routes: dict[str, Any] | None = None,
) -> dict[str, dict[str, list[str]]]:
    """Each value with a short quote and its place, so the client sees why we ask."""
    this_year = date.today().year
    found: dict[str, dict[str, list[str]]] = {"成立年份": defaultdict(list), "员工人数": defaultdict(list)}
    for block in blocks:
        doc = docs.get(block["doc_id"])
        if not doc or internal_reference(doc) or doc["tier"] not in {"T1", "T2"} or block["status"] not in {"kept", "flagged", "pending_client"}:
            continue
        if doc.get("pending_review") or ((routes or {}).get(doc.get("item_id")) or {}).get("pending_review"):
            continue
        for label, pattern in (("成立年份", FOUNDED), ("员工人数", STAFF)):
            for match in pattern.finditer(block["text"]):
                value = next(group for group in match.groups() if group)
                if label == "成立年份" and int(value) >= this_year:
                    continue  # "SINCE 2026 NEW ARRIVALS" is a collection, not a founding year.
                if not fact_candidate(label, match, block["text"]):
                    continue
                left_seg = re.split(r"[。；;!?\n]", block["text"][max(0, match.start() - 120):match.start()])[-1]
                right_seg = re.split(r"[。；;!?\n]", block["text"][match.end():match.end() + 60])[0]
                clause = left_seg + match.group() + right_seg
                if _has_third_party_company(clause, own_terms):
                    continue
                if label == "员工人数" and ("+" in match.group() or re.search(r"超过|逾|余名|多名|over|more than", match.group(), re.I)
                                      or block["text"][match.end():].lstrip().startswith("+")):
                    value += "+"
                if sources is not None:
                    excerpt = block["text"][max(0, match.start()-65):match.end()+65].strip()
                    sources.setdefault(label, {}).setdefault(value, []).append({
                        "item_id": doc["item_id"], "location": block["group"], "excerpt": excerpt,
                        "name": doc.get("original_name") or doc["title"], "block_id": block.get("block_id", "")})
                start = max(0, match.start() - 12)
                quote = short(block["text"][start: match.end() + 12], MAX_SNIPPET)
                found[label][value].append(f"“{quote}”（{link(doc, block['group'])}）")
    return found


def build(
    project_id: str,
    build_dir: Path,
    routes: dict[str, Any],
    docs: dict[str, dict[str, Any]],
    blocks: list[dict[str, Any]],
    styles: list[dict[str, Any]],
    sheet_report: dict[str, Any],
    queue: list[dict[str, Any]],
    extract_status: dict[str, Any],
    t3_state: tuple[bool, str],
    cell_progress: dict[str, int],
    effective_tiers: set[str] | None = None,
    show: Callable[[str], str] = lambda name: name,
    own_domains: set[str] | None = None,
    own_contacts: list[str] | None = None,
    client_confirmation: dict[str, Any] | None = None,
    media_groups: dict[str, str] | None = None,
    similar_reviewed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """show turns an original file name into what the vault may print: customer names hidden."""
    effective_tiers = effective_tiers or {"T1", "T2"}
    registry = Registry(build_dir / "governance-ids.json", project_id)
    client_confirmation = client_confirmation or {}
    today = date.today().isoformat()
    records: dict[str, list[dict[str, Any]]] = {"CUS": [], "MAT": [], "ANM": []}

    def add(kind: str, key: str, title: str, count: str, stage: str, owner: str, details: list[str],
            items: list[dict[str, str]] | None = None) -> str:
        if kind == "CUS":
            title = client_confirmation.get("titles", {}).get(key, title)
        record_id = registry.id_for(kind, key)
        for item in items or []:
            item["sub_id"] = f"{record_id}.{registry.number(f'sub:{key}', item['key'])}"
            if client_confirmation.get("friendly"):
                item["client_id"] = f"问题{registry.number('client_question', item['sub_id']):03d}"
            questions = client_confirmation.get("questions", {})
            page_question = questions.get(item.get("key")) if item.get("location") else None
            question = page_question or questions.get(item.get("item_id"))
            if question and (page_question or not item.get("location")):
                item["question"] = question
                item["answer_type"] = "text"
        records[kind].append({"id": record_id, "key": key, "row": [title, count, stage, owner], "details": details,
                              "items": items or [], "updated": today})
        return record_id

    by_item = {doc["item_id"]: doc for doc in docs.values()}

    # ---- CUS: everything the client has to answer, grouped by cause
    pending: dict[tuple[str, str], int] = defaultdict(int)
    for block in blocks:
        if block["status"] == "pending_client" and not block.get("client_hold_ids") and not internal_reference(docs.get(block["doc_id"], {})) and not internal_reference(
                routes.get(docs.get(block["doc_id"], {}).get("item_id"), {})):
            pending[(block["doc_id"], block["client_hold"])] += 1
    cases = sorted({doc_id for (doc_id, hold) in pending if hold == "官网客户案例页"})
    if cases:
        items = [{"key": docs[d]["item_id"], "item_id": docs[d]["item_id"], "location": "",
                  "name": docs[d].get("original_name") or docs[d]["title"],
                  "place": docs[d].get("package_path", ""),
                  "question": f"《{docs[d]['title']}》中的案例文字和配图可以再次公开使用吗？"} for d in cases]
        add("CUS", "website_cases", f"{len(cases)} 个官网案例页面的公开使用授权", f"{len(cases)} 页", "等待客户回复",
            "内容运营 → 客户",
            ["- 为什么问：页面讲的是具体客户的合作，公开使用要客户同意。",
             "- 回复前：页面已入来源层并标 🕒，整理页不引用。", "", "| 页面 |", "| --- |"]
            + [f"| {link(docs[d])} |" for d in cases], items)
    by_doc: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for (doc_id, hold), count in sorted(pending.items()):
        if hold != "官网客户案例页":
            by_doc[doc_id].append((hold, count))
    for doc_id, holds in sorted(by_doc.items()):
        doc = docs[doc_id]
        whole = len(holds) == 1 and holds[0][0].startswith("整份文件")
        items = [{"key": hold, "item_id": doc["item_id"], "location": "" if hold.startswith("整份文件") else hold,
                  "question": f"《{doc['title']}》{'整份文件' if hold.startswith('整份文件') else hold}能否公开使用？"}
                 for hold, _ in holds]
        title = f"《{doc['title']}》能否进知识库" if whole else f"《{doc['title']}》{len(holds)} 处内容能否公开"
        why = (routes.get(doc["item_id"]) or {}).get("ask_reason") or "初筛时标记为待客户确认。"
        add("CUS", f"pending:{doc['item_id']}", short(title, 60), f"{sum(c for _, c in holds)} 段", "等待客户回复",
            "内容运营 → 客户",
            [f"- 为什么问：{why}", f"- 回复前：已入来源层并标 🕒，整理页不引用。来源：{link(doc)}", "",
             "| 位置 | 段数 |", "| --- | ---: |"] + [f"| {short(hold)} | {count} |" for hold, count in holds], items)
    # Pictures and videos screening sent to the client as a whole folder or split item: preserve stable media:<group> keys.
    resolved_media_groups: dict[str, str] = {}
    if isinstance(media_groups, dict):
        resolved_media_groups = {str(k): str(v) for k, v in media_groups.items() if v}
    else:
        for cfg_path in (build_dir.parent / "kb-config.json", build_dir / "kb-config.json"):
            if cfg_path.is_file():
                cfg_data = load_json(cfg_path)
                if isinstance(cfg_data.get("media_groups"), dict):
                    resolved_media_groups = {str(k): str(v) for k, v in cfg_data["media_groups"].items() if v}
                    break
    existing_item_group: dict[str, str] = {}
    state_path = build_dir / "governance-state.json"
    if state_path.is_file():
        saved_state = load_json(state_path)
        for saved in (saved_state.get("items") or {}).values():
            if saved.get("ledger") != "CUS":
                continue
            is_active = saved.get("status") != "closed" or saved.get("vanished_from") in {"draft", "exported", "sent", "answered"}
            s_key = str(saved.get("key") or "")
            if is_active and s_key.startswith("media:"):
                sub_folder = s_key[len("media:"):]
                last_part = sub_folder.rsplit("/", 1)[-1]
                if last_part in routes:
                    existing_item_group[last_part] = sub_folder
    folders: dict[str, list[str]] = defaultdict(list)
    for item_id, route in sorted(routes.items()):
        if route["route"] == "media" and route["reason"] == "media_awaiting_client":
            group_key = (
                resolved_media_groups.get(item_id)
                or existing_item_group.get(item_id)
                or route.get("review_group")
                or (route.get("source_relpath") or "").rsplit("/", 1)[0]
            )
            folders[group_key].append(item_id)
    for folder, ids in sorted(folders.items()):
        name = folder.rsplit("/", 1)[-1] or "根目录"
        single_item_key = len(ids) == 1 and (name == ids[0] or name.startswith("local-"))
        display_name = routes[ids[0]].get("display_name") or name
        question = routes[ids[0]].get("review_question") or (
            f"素材《{display_name}》能否公开使用？"
            if single_item_key
            else f"文件夹《{name}》里的 {len(ids)} 个图片和视频能否公开使用？"
        )
        place = str(Path(routes[ids[0]].get("path") or "").parent.as_posix())
        item_label = display_name if single_item_key else f"{name}（文件夹，{len(ids)} 个文件）"
        items = [{"key": "folder", "item_id": ",".join(ids), "location": "", "question": question,
                  "name": item_label, "place": place}]
        asked = next((routes[i]["ask_reason"] for i in ids if routes[i].get("ask_reason")), "")
        rec_title = (
            short(f"素材《{display_name}》能否公开使用", 60)
            if single_item_key
            else short(f"文件夹《{name}》{len(ids)} 个素材能否公开使用", 60)
        )
        add("CUS", f"media:{folder}", rec_title, f"{len(ids)} 个",
            "等待客户回复", "内容运营 → 客户",
            [f"- 为什么问：{asked}" if asked else
             "- 为什么问：初筛时抽看了样本，整个文件夹标记为待客户确认（常见于客户现场照片，能看到客户的标志）。",
             "- 回复前：这些图片不进 90_素材，视频不列为可用素材。客户回答一次，对整个文件夹生效。"], items)
    images = sorted(i for i, r in routes.items() if r["route"] == "hold" and r["reason"] == "image_needs_review")
    if images:
        # Whether an image needs OCR/AI reading is an internal processing decision, not a customer permission question.
        # Images confirmed usable for the project go into kb-config.json's confirmed_media (or no_ocr_items) as available assets.
        fact_count = sum(1 for i in images if routes[i].get("fact_image"))
        img_title = (
            f"{len(images)} 张单张图片待识别（含 {fact_count} 张证书/专利/检测报告图）"
            if fact_count
            else f"{len(images)} 张单张图片待识别或登记为可用素材"
        )
        img_lines = [
            "- 说明：这些单张图片尚未识别文字，也未登记为免识别可用素材（是否需要识别与是否需要客户授权分开判断）。",
            "- 处理方式：需提取文字/判断尺寸图的走 `ai_read.py` 或 Reducto；"
            + ("其中标有 `[证据图]` 的证书/专利/检测报告图须走 `ai_read.py` 双轨入库，勿直接标为风险保留；" if fact_count else "")
            + "已明确为非文字展示图/配图的写进 `kb-config.json` 的 `no_ocr_items`（或 `confirmed_media`）豁免；仅确有隐私/第三方版权疑虑的才写进 `ask_client` 转客户。",
            "",
        ]
        for i in images:
            r = routes[i]
            raw_name = r.get("display_name") or i
            shown = show(raw_name)
            if shown == f"资料编号 {i}" or not shown:
                rel_p = Path(r.get("source_relpath") or raw_name)
                parent_hint = clean_name(rel_p.parent.name) if rel_p.parent.name not in {"", "."} else ""
                stem_hint = clean_name(rel_p.stem) or "未命名图片"
                shown = f"{parent_hint}/{stem_hint}{rel_p.suffix}" if parent_hint else f"{stem_hint}{rel_p.suffix}"
            tag = "[证据图] " if r.get("fact_image") else ""
            img_lines.append(f"- {tag}{shown}（`{i}`）")
        add("MAT", "image_needs_review", img_title, f"{len(images)} 张",
            "待知识库专员判断", "知识库专员", img_lines)

    good_styles, odd_styles = [], []
    for entry in styles:
        if entry["conflict"]:
            (good_styles if len(entry["style"]) <= 20 and STYLE_LIKE.match(entry["style"]) else odd_styles).append(entry)
    if good_styles:
        detail = ["- 为什么问：同一个款号在不同报价表里面料写法不同，写进文章前要确认以哪个为准。",
                  "- 回复前：产品主档并列保留，不写成唯一规格。", "", "| 款号 | 写法 A | 写法 B | 其他写法 | 出现在 |", "| --- | --- | --- | --- | --- |"]
        for entry in good_styles:
            values = entry["values"]["fabric"]
            others = f"另有 {len(values) - 2} 种" if len(values) > 2 else ""
            detail.append(f"| {short(entry['style'], 20)} | {short(values[0])} | {short(values[1])} | {others} | "
                          f"{'、'.join(entry['sources'][:3])}{' 等' if len(entry['sources']) > 3 else ''} |")
        add("CUS", "style_fabric", f"{len(good_styles)} 个款号的面料写法不一致，以哪个为准", f"{len(good_styles)} 个款号",
            "准备客户话术", "内容运营", detail,
            [{"key": "all", "item_id": "", "location": "", "question": f"{len(good_styles)} 个款号的面料写法不一致，请按详情表确认以哪个为准"}])
    fact_sources = {}
    own_terms_for_facts: list[str] = []
    for cfg_path in (build_dir.parent / "kb-config.json", build_dir / "kb-config.json"):
        if cfg_path.is_file():
            cfg_data = load_json(cfg_path)
            if isinstance(cfg_data, dict):
                own_terms_for_facts.extend(str(t) for t in (cfg_data.get("own_terms") or []) if t)
                if cfg_data.get("company"):
                    own_terms_for_facts.append(str(cfg_data["company"]))
                break
    for label, values in company_facts(blocks, docs, fact_sources, own_terms=own_terms_for_facts or None, routes=routes).items():
        if label == "员工人数" and any(v.endswith("+") for v in values):
            # Overlapping lower bounds do not establish contradictory counts.
            exact = [int(v) for v in values if not v.endswith("+")]
            if not exact or (len(exact) == 1 and exact[0] >= max(int(v[:-1]) for v in values if v.endswith("+"))):
                continue
        if len(values) > 1:
            detail = [f"- 为什么问：不同资料里的{label}写法不同，对外写错会影响可信度。", "- 回复前：整理页写“需核实”，并列出处。", "",
                      "| 写法 | 原文和出处 |", "| --- | --- |"]
            detail += [f"| {value} | {'；'.join(sorted(set(places))[:3])} |" for value, places in sorted(values.items())]
            add("CUS", f"company:{label}", f"公司的{label}以哪个为准：{'、'.join(sorted(values))}", f"{len(values)} 种写法",
                "准备客户话术", "内容运营", detail,
                [{"key": "all", "item_id": "", "location": "", "fact_sources": fact_sources[label], "question": f"公司的{label}以哪个为准（{'、'.join(sorted(values))}）"}])

    for question in client_confirmation.get("additional", []):
        question_items = question.get("items") or [question]
        items = []
        details = []
        related_all: list[str] = []
        for question_item in question_items:
            related = [i for i in question_item.get("item_ids", question.get("item_ids", [])) if i in by_item]
            if any(internal_reference(by_item[i]) or internal_reference(routes.get(i, {})) for i in related):
                continue
            related_all.extend(related)
            usage = question_item.get("kind", question.get("kind")) == "usage"
            location = question_item.get("location", question.get("location", ""))
            original_values = question_item.get("original_values", question.get("original_values", []))
            item = {"key": question_item["key"], "item_id": "", "location": location,
                    "question": question_item["question"],
                    "name": "；".join(by_item[i]["original_name"] for i in related),
                    "answer_type": "text", "related_item_ids": related, "original_values": original_values}
            if question_item.get("source_locations"):
                item["source_locations"] = question_item["source_locations"]
            if usage and question_item.get("permission_scope", question.get("permission_scope")) == "whole_file" and len(related) == 1:
                item.update(permission_scope="whole_file", location="整份文件",
                            place=routes.get(related[0], {}).get("path", ""))
            items.append(item)
            details.append(f"- {question_item['question']}")
            details.extend(f"  - {label}：{value}" for label, value in original_values)
        if not items:
            continue
        key_prefix = "review-permission" if question.get("kind") == "usage" else "review"
        title = question.get("title") or question.get("question") or "待确认事项"
        reason = question.get("reason") or ("确认指定素材的公开使用范围。" if question.get("kind") == "usage" else
            "独立通读发现不同资料的说法需要客户说明；来源层保留各自原文，不替客户选定答案。")
        record_details = [f"- 为什么问：{reason}", *details, ""]
        record_details.extend(f"- {link(by_item[i])}" for i in dict.fromkeys(related_all))
        record_key = question.get("registry_key") or f"{key_prefix}:{question['key']}"
        add("CUS", record_key, title, f"{len(items)} 项", "等待客户回复",
            "内容运营 → 客户", record_details, items)
        if question.get("csv_category"):
            records["CUS"][-1]["csv_category"] = question["csv_category"]

    # ---- ANM: risks inside material that is already in use
    unverified: dict[str, set[str]] = defaultdict(set)
    term_labels: dict[str, str] = {}
    reports: set[str] = set()
    report_templates: set[str] = set()
    ai_pages: set[str] = set()
    references: set[str] = set()
    for block in blocks:
        doc = docs.get(block["doc_id"])
        if not doc or doc["tier"] not in effective_tiers or block["status"] == "pending_client":
            continue  # Pending tables are covered by the cell review; pending text by CUS.
        for flag in block.get("flags", []):
            if flag["type"] == "unverified_name":
                for term in flag["terms"]:
                    key = term.casefold()
                    term_labels.setdefault(key, term)
                    unverified[key].add(link(doc))
            elif flag["type"] == "report_page":
                reports.add(link(doc, block["group"]))
                if flag.get("template"):
                    report_templates.add(link(doc, block["group"]))
            elif flag["type"] in {"ai_read", "ai_added"}:
                ai_pages.add(link(doc, block["group"]))
            elif flag["type"] == "reference_draft":
                references.add(link(doc))
    anm_ids: dict[str, str] = {}
    if references:
        anm_ids["reference_draft"] = add(
            "ANM", "reference_draft", f"{len(references)} 份参考整理稿的事实归属待确认", f"{len(references)} 份", "待判断", "知识库专员",
            ["- 为什么有风险：这些文件标有参考、草稿或内部审核属性，或已明确登记为参考稿；这些标记不能证明资料属于第三方，参数和款式能否作为公司事实仍需确认。",
             "- 现在怎么处理：入库可检索，状态“参考稿”，整理页引用时必须带 ⚠，只能写成“参考资料显示……（待公司确认）”。",
             "- 怎么关闭：请公司确认里面哪些是自己的；确认是公司原始资料的，在 kb-config.json 的 doc_roles 里写 \"original\"。", ""]
            + [f"- {page}" for page in sorted(references)])
    if ai_pages:
        anm_ids["ai_read"] = add("ANM", "ai_read", f"{len(ai_pages)} 页有 AI 看图或 Reducto 识别的文字", f"{len(ai_pages)} 页", "待核对",
                                 "知识库专员",
                                 ["- 为什么有风险：这些页的文字不是从文字层取的，而是 AI 看图转写或 Reducto 识别的，可能看错款号或数字。",
                                  "- 现在怎么处理：已入库并标 ⚠；整理页引用时必须带 ⚠。Reducto 和 MinerU 读出的款号、数字不一致的页，已交给 AI 看图核对（见 reducto-diff.md）。",
                                  "- 怎么关闭：对照原页核对；有 MinerU 时重新识别，MinerU 的结果会替换 AI 转写和 Reducto 识别。", ""]
                                 + [f"- {page}" for page in sorted(ai_pages)])
    if unverified:
        decisions_path = build_dir / "review-decisions.json"
        decisions_doc = load_json(decisions_path) if decisions_path.is_file() else {}
        retained_set = {str(t).casefold() for t in decisions_doc.get("risk_retained_terms", [])}
        pending_terms = {k: v for k, v in unverified.items() if k not in retained_set}
        retained_terms = {k: v for k, v in unverified.items() if k in retained_set}
        if pending_terms:
            detail = ["- 为什么有风险：可能是品牌、明星或 IP 名，对外使用可能涉及授权。",
                      "- 现在怎么处理：内容已入库，原文旁标 ⚠；整理页引用时必须带 ⚠。",
                      "- 怎么关闭：普通词写进行业词表或 allow_terms；确认是品牌、认证或 IP 的写进 risk_retained_terms（保留 ⚠ 并退出待办），确认客户/竞品写 deny_terms。", "",
                      "| 词 | 出现在 |", "| --- | --- |"]
            detail += [f"| {short(term_labels[term], 30)} | {'、'.join(sorted(pages)[:3])}{' 等' if len(pages) > 3 else ''} |"
                       for term, pages in sorted(pending_terms.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
            anm_ids["unverified_name"] = add("ANM", "unverified_name", f"{len(pending_terms)} 个没核实过的词出现在已生效资料里",
                                             f"{len(pending_terms)} 个词", "待判断", "知识库专员", detail)
        if retained_terms:
            r_detail = ["- 为什么有风险：已确认为品牌、认证、标准、平台或 IP 名，对外使用须留意授权或合规边界。",
                        "- 现在怎么处理：内容照常使用并保留原文 ⚠；已退出待办，不计入未完成事项。", "",
                        "| 词 | 出现在 |", "| --- | --- |"]
            r_detail += [f"| {short(term_labels[term], 30)} | {'、'.join(sorted(pages)[:3])}{' 等' if len(pages) > 3 else ''} |"
                         for term, pages in sorted(retained_terms.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
            anm_ids["unverified_name_retained"] = add(
                "ANM", "unverified_name_retained",
                f"{len(retained_terms)} 个已确认的品牌/认证/IP 词（风险保留）",
                f"{len(retained_terms)} 个词", "风险保留", "知识库专员", r_detail,
            )
    if reports:
        report_name = (f"{len(reports)} 处验货或检测报告模板" if reports == report_templates
                       else f"{len(reports)} 处提及检测或审核报告的内容（含 {len(report_templates)} 处模板）")
        anm_ids["report_page"] = add("ANM", "report_page", report_name, f"{len(reports)} 处", "待判断",
                                     "知识库专员",
                                     ["- 为什么有风险：自动命中报告字样不代表资料中已有真实报告，选型建议也可能要求索取报告；模板及示例值不能作为真实检测、认证或验货结果，实际报告还需核对日期、主体和适用范围。",
                                      "- 现在怎么处理：已入库并标 ⚠；模板只作流程参考，不作为已通过检测或认证的证据。", ""]
                                     + [f"- {page}" for page in sorted(reports)])

    # ---- MAT: material that needs processing
    def mat(key: str, name: str, members: list[str], unit: str, stage: str, action: str, reopen: str) -> None:
        if members:
            add("MAT", key, name, f"{len(members)} {unit}", stage, action,
                [f"- 下一步：{action}", f"- 重开条件：{reopen}", ""] + [f"- {m}" for m in members])

    ocr = [f"{doc['title']}（第 {'、'.join(map(str, left))} 页尚无可检索文字）" for i, r in routes.items()
           if r["route"] == "kb" and r.get("ocr_pages") and (doc := by_item.get(i))
           and (left := remaining_ocr_pages(build_dir, i, r["ocr_pages"]))]
    unread = [
        f"{show(r['display_name'])}（整份无可用文字未入库）"
        if show(r["display_name"]) != f"资料编号 {i}"
        else f"{clean_name(Path(r.get('display_name') or i).stem) or '未命名文件'}（整份无可用文字未入库；资料编号 `{i}`）"
        for i, r in sorted(routes.items())
        if r["route"] == "hold" and r["reason"] == "no_extractable_content"
    ]
    mat("ocr", "需要核对或补充文字提取的资料", ocr + unread, "份", "等待材料或工具",
        "核对页面内容；需要补识别时运行 mineru_ocr.py plan，批准后 run", "资料更新或 Token 失效时")
    undecided = [f"{show(r['display_name'])}（资料编号 `{i}`）" for i, r in sorted(routes.items())
                 if r.get("decision") == "D" and r["reason"] == "unresolved_item"]
    mat("d_undecided", "D 类待决定的资料", undecided, "份", "待知识库专员判断",
        "看过原件后写进 kb-config.json 的 d_keep / d_drop；要客户定的写进 ask_client（进 CUS 和客户确认表）；"
        "内部保留的文档经内容自动扫描零命中则直接有效，命中可疑词时进入待审；保留的图片和视频直接进素材",
        "客户回答或资料更新时")
    from kb_common import d_content_hits
    guard_terms = load_json(build_dir / "guard-terms.json") if (build_dir / "guard-terms.json").is_file() else {}
    pending_review_members: list[str] = []
    blocks_by_doc: dict[str, list[dict[str, Any]]] = {}
    for blk in blocks:
        if blk.get("status") in {"kept", "flagged", "pending_client"}:
            blocks_by_doc.setdefault(blk["doc_id"], []).append(blk)
    for doc_id, doc in sorted(docs.items()):
        if doc.get("unpublished"):
            continue
        item_id = doc.get("item_id") or ""
        if doc.get("d_unapproved") and doc.get("d_by") == "pending_client":
            continue  # Waiting on the client (ask_client): the CUS ledger owns it; an internal approval must not bypass it.
        if doc.get("d_unapproved"):
            hits = []
            for blk in blocks_by_doc.get(doc_id, []):
                blk_hits = d_content_hits([blk], guard_terms)
                if blk_hits:
                    hits.append(f"`{blk['block_id']}`:{blk_hits[0]}")
                if len(hits) >= 3:
                    break
            hit_str = f"；命中：{'、'.join(hits)}" if hits else ""
            pending_review_members.append(
                f"{doc['title']}（`{doc_id}`，资料编号 `{item_id}`，[D类待审]{hit_str}）"
            )
        elif doc.get("role") == "reference":
            pending_review_members.append(
                f"{doc['title']}（`{doc_id}`，资料编号 `{item_id}`，[参考稿] 归属待确认）"
            )
        elif doc.get("tier") == "T3" and "T3" not in effective_tiers and not t3_state[0]:
            pending_review_members.append(
                f"{doc['title']}（`{doc_id}`，资料编号 `{item_id}`，[T3产品表] 尚未完成逐格核对）"
            )
    mat("pending_review", "已入库待审的资料", pending_review_members, "份", "待知识库专员判断",
        "在内部决策页复核可疑段落原文：通过（写 approve_docs）、删掉可疑段（写 drop_blocks）、转客户确认（写 ask_client）或不用（写 d_drop）",
        "资料更新或新扫描命中可疑词时")
    failed = [f"{show(s['display_name'])}（{s['status']}，资料编号 `{item}`）" for item, s in extract_status.items()
              if s.get("status") in {"hash_mismatch", "missing_file", "failed", "needs_pdf_reader", "needs_libreoffice"}]
    mat("extract", "提取失败的资料", failed, "份", "待知识库专员判断", "按状态补 pypdf、LibreOffice，或换回原文件", "重新提取后仍失败")
    no_header = [f"{show(routes[i]['display_name'])}（{s}）" for i, r in sheet_report.get("sheets", {}).items() for s in r.get("sheets_without_header", [])]
    mat("no_header", "找不到表头的工作表", no_header, "张", "待知识库专员判断", "在 header_map 或模板判断里补列含义", "表格更新时")
    mat("style_column", "款号列疑似放错的产品表", [f"“{short(e['style'], 40)}”（{'、'.join(e['sources'][:2])}）" for e in odd_styles],
        "处", "待知识库专员判断", "在产品表模板判断里改正款号列", "表格更新时")
    # What looking at the pages found: broken text to re-read, and pairings only the client can settle.
    checks_path = build_dir / "page-check" / "results.json"
    excluded_checks = set(client_confirmation.get("excluded_locations", []))
    checks = [record for key, record in load_json(checks_path).items() if key not in excluded_checks
              ] if checks_path.is_file() else []
    heading = lambda r: {"slide": f"第 {r['page']} 张幻灯片", "image": f"图片 {r['page']}"}.get(r["unit"], f"第 {r['page']} 页")
    from kb_common import infer_model_from_title

    def _model_hint(text: str) -> str:
        candidate = infer_model_from_title(text)
        if not candidate:
            return ""
        # Require a model-like code (letters + digits) or explicit series marker so generic names like "misc.pdf" stay unknown.
        return candidate if re.search(r"(?:[A-Za-z]+\s*[-_]?\s*\d|\d\s*[-_]?\s*[A-Za-z]|系列|\bseries\b)", candidate, re.I) else ""

    drawing_groups: dict[str, list[str]] = {"neighbor_title": [], "weak_hint": [], "unknown": []}
    for r in checks:
        if not (r.get("dimension_drawing") and not r.get("drawing_model_confirmed") and r["item_id"] in by_item):
            continue
        doc = by_item[r["item_id"]]
        route = routes.get(r["item_id"], {})
        title_model = _model_hint(doc.get("title") or "") or (r.get("pairing") or "").strip()
        path_hint = _model_hint(route.get("source_relpath") or route.get("display_name") or "")
        if title_model:
            drawing_groups["neighbor_title"].append(f"{link(doc, heading(r))}：尺寸图型号待确认（标题/同页候选：{short(title_model, 30)}）")
        elif path_hint:
            drawing_groups["weak_hint"].append(f"{link(doc, heading(r))}：尺寸图型号待确认（目录线索：{short(path_hint, 30)}，证据不足）")
        else:
            drawing_groups["unknown"].append(f"{link(doc, heading(r))}：尺寸图型号待确认")
    for item_id, route in routes.items():
        if not (route.get("reason") == "dimension_drawing" and not route.get("drawing_model_confirmed")):
            continue
        path_hint = _model_hint(route.get("source_relpath") or route.get("display_name") or "")
        label = f"{show(route.get('display_name') or item_id)}（资料编号 `{item_id}`）"
        if path_hint:
            drawing_groups["weak_hint"].append(f"{label}：尺寸图型号待确认（目录线索：{short(path_hint, 30)}，证据不足）")
        else:
            drawing_groups["unknown"].append(f"{label}：尺寸图型号待确认")
    mat("dimension_drawing_model:neighbor_title", "尺寸图型号待确认（可按标题或同页确认）",
        drawing_groups["neighbor_title"], "处", "待知识库专员判断",
        "核对标题或同页型号候选后整组确认归属；个别例外可取消勾选", "型号确认后")
    mat("dimension_drawing_model:weak_hint", "尺寸图型号待确认（疑似关联，证据不足）",
        drawing_groups["weak_hint"], "处", "待知识库专员判断",
        "抽看原图核实目录线索是否准确，拿不准的保留为型号待确认（不问客户）", "型号确认后")
    mat("dimension_drawing_model:unknown", "尺寸图型号待确认（无法判断，建议整组保留）",
        drawing_groups["unknown"], "处", "待知识库专员判断",
        "原图和周边均无型号线索，整组关闭为“保留为型号待确认”，不问客户", "新原件补齐型号时")
    from source_fidelity import reviewed_units

    reviewed_locators: set[tuple[str, str]] = set()
    withheld: list[str] = []
    for item_id, doc in by_item.items():
        path = build_dir / "mineru-units" / f"{item_id}.json"
        units = load_json(path).get("units", []) if path.is_file() else []
        if doc.get("source_sha256"):
            units = reviewed_units(build_dir, item_id, doc["source_sha256"], units)
        reviewed_locators.update((item_id, unit["locator"]) for unit in units
                                 if unit.get("engine") == "reviewed" and not unit.get("review_withheld"))
        split_path = build_dir / "page-check" / "split-results.json"
        split_results = load_json(split_path) if split_path.is_file() else {}
        for unit in units:
            if unit.get("review_withheld") and not unit.get("review_resolved"):
                unit_kind, number = unit["locator"].split(" ")[:2]
                result = split_results.get(f"{item_id}|{unit_kind} {number}", {})
                note = (f"（判为无法拆分，需人工处理：{result.get('note') or '一行里尺寸和正文分不开'}）"
                        if result.get("unsplittable") else "")
                withheld.append(link(doc, heading({"unit": unit_kind, "page": number})) + note)
    mat("drawing_review_withheld", "尺寸图页的旧人工整页稿没有进正文", sorted(withheld), "页", "待知识库专员判断",
        "这些页后来确认是尺寸图，正文只显示“型号 的图名，尺寸见原图”和原图；改尺寸图之前做的整页人工稿保留在构建状态"
        "（reviewed-pages.json）供追溯，不进正文、整理页和检索。按 page-check/SPLIT-README.md 对照原页图，"
        "在 split-answer-*.jsonl 里写出旧稿中不属于尺寸图的行号（只有尺寸标注写 []），运行 page_check.py collect 后重跑；"
        "标了“无法拆分”的页由人重新核对，把非图纸部分写成 part 为 non_drawing 的核对稿，用 source_fidelity.py collect --replace-reviewed 收回",
        "拆分或人工核对后")
    checks = checks + [r["non_drawing_review"] for r in checks
                       if r.get("dimension_drawing") and r.get("non_drawing_review")]
    broken = [f"{link(by_item[r['item_id']], heading(r))}：{r['text_errors']}" for r in checks
              if r.get("text_errors") and r["item_id"] in by_item
              and (r["item_id"], f"{r['unit']} {r['page']}") not in reviewed_locators
              and "空白页" not in r["text_errors"]]
    mat_ids: dict[str, str] = {}
    if broken:
        # Same risk as ai_read (the text may be wrong), so the same ledger: one person checks both against the page.
        anm_ids["text_errors"] = add("ANM", "text_errors", f"{len(broken)} 页提取的文字和原图不一致", f"{len(broken)} 页", "待核对",
                                     "知识库专员",
                                     ["- 为什么有风险：看图核对时发现，入库文字和原页图片对不上，款号、数字可能有错。",
                                      "- 现在怎么处理：原文照留，页面上标 ⚠“以原图为准”；整理页引用时必须带 ⚠。",
                                      "- 怎么关闭：对照原页人工确认后，写进 reviewed 转写；或用 MinerU / Reducto 重新识别这些页后重跑，提示会消失。", ""]
                                     + [f"- {b}" for b in sorted(broken)])
    unclear = list({(r["item_id"], r["unit"], r["page"]): r for r in checks
                    if r.get("unclear") and r["item_id"] in by_item}.values())
    cus_ids: dict[str, str] = {}
    # Only an explicit per-page question approved after checking surrounding material can escalate.
    approved = client_confirmation.get("questions", {})
    items = []
    selected = []
    for r in unclear:
        key = f"{r['item_id']}|{r['unit']} {r['page']}"
        question = (approved.get(key) or "").strip()
        if (not question or internal_reference(by_item[r["item_id"]])
                or internal_reference(routes.get(r["item_id"], {})) or "请标出每款的款号" in question):
            continue
        selected.append(r)
        items.append({"key": key, "item_id": r["item_id"], "location": heading(r), "question": question})
    if items:
        unclear = selected
        title = f"{len(items)} 页原件内容的对应关系待确认"
        instruction = "- 已核对相邻页和资料，仍影响具体引用。确认前不自行绑定型号。"
        cus_ids["pairing"] = add("CUS", "pairing", title, f"{len(unclear)} 页", "等待客户回复",
                                 "内容运营 → 客户", [instruction, ""]
                                 + [f"- {link(by_item[r['item_id']], heading(r))}"
                                    + (f"。{question}" if question else "")
                                    for r in unclear
                                    for question in [client_confirmation.get("questions", {}).get(
                                        f"{r['item_id']}|{r['unit']} {r['page']}")]], items)
    # Rules that remove a fifth of a brochure have probably removed something they should not.
    shares: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for block in blocks:
        doc = docs.get(block["doc_id"])
        if doc and doc["tier"] in {"T1", "T2"} and block["kind"] == "text" and block["status"] != "dropped":
            shares[block["doc_id"]][block["status"] == "removed"] += 1
    heavy = [f"{link(docs[d])}：删掉 {gone} / {kept + gone} 段（{gone * 100 // (kept + gone)}%）"
             for d, (kept, gone) in shares.items() if gone >= HEAVY_MIN and gone > (kept + gone) * HEAVY_SHARE]
    # Copies, editions and misplaced certificates, found from extracted content (names are only shown).
    from doc_similarity import KIND_TEXT, certificate_docs, version_groups
    reviewed = {str(k) for k in (similar_reviewed or {})}
    similar = []
    for group in version_groups(docs, blocks):
        key = "|".join(sorted(docs[d]["item_id"] for d in group["docs"]))
        if key in reviewed:
            continue
        if group["kind"] == "contained":
            members = f"{link(docs[group['part']])} 在 " + "、".join(link(docs[d]) for d in group["docs"][1:]) + " 里"
        else:
            members = "、".join(link(docs[d]) for d in group["docs"])
        similar.append(f"{KIND_TEXT[group['kind']]}：{members}（`{key}`）")
    mat("similar_docs", "内容相似、可能是副本或新旧版的资料", similar, "组", "待知识库专员判断",
        "AI 对照原件逐组判断：完全相同的副本把多余那份写进 kb-config.json 的 excluded_items；"
        "新旧版内部能定的写明依据，定不了的用 ask_client 问客户用哪版，客户确认整份停用后才写 superseded_docs；"
        "同系列不同款、另一语言版或总册与分册都保留。看过的组把括号里的编号写进 similar_docs_reviewed（值写结论），不再提醒",
        "资料更新时")
    certs = [f"{link(docs[c['doc_id']])}（现在在 {c['module'] or '未归类'}；证据：{'、'.join(c['signals'])}）"
             for c in certificate_docs(docs, blocks)]
    mat("certificate_module", "读出来像证书、报告或专利，但不在公司概述的资料", certs, "份", "待知识库专员判断",
        "AI 打开原件确认：确是证书/报告/专利的，在初筛 decisions 里把 resource_type 改成 company，"
        "screen_sources.py apply 后重跑，归入 10_公司概述；不是的不用处理", "资料更新时")
    mat("heavy_removal", "规则删得多的资料", heavy, "份", "待知识库专员判断",
        "看《内容清理记录》里删掉的原因；删错的词改配置（deny_terms）或在 review-decisions 里放行", "规则或资料更新时")
    english = sorted({d["folder"].split("/", 1)[1] for d in docs.values() if d.get("folder", "").startswith("官网页面/")
                      and d["folder"] != "官网页面/公司与服务" and d["folder"].split("/", 1)[1].isascii()})
    mat("category_names", "官网大类还没有中文名", english, "个", "待知识库专员判断",
        "在 kb-config.json 的 categories 里按网址第一段写中文名，例如 {\"tapestry-jacket\": \"提花夹克\"}，再重跑", "官网改版时")
    browser = [show(r["display_name"]) for r in routes.values() if r.get("reason") == "website_needs_browser"]
    mat("browser", "需要浏览器读取的官网页面", browser, "页", "等待材料或工具",
        "请知识库专员在装好「网页补读」（安装向导里那一项）的电脑上重跑 fetch_website.py；"
        "还读不到的，用浏览器保存后 --browser-capture 导入", "官网改版时")
    fetch_path = build_dir / "website" / "fetch-report.json"
    fetch = load_json(fetch_path) if fetch_path.is_file() else {}
    crawl = fetch.get("last_crawl", fetch)
    moved = [f"{m['from']} → {m['to']}" for m in crawl.get("redirected_sites", [])]
    mat("website_redirect", "登记的官网跳到了别的网址", moved, "条", "待知识库专员判断",
        "已跟着读新网址下的页面；把 kb-config.json 的官网网址改成跳转后的网址", "官网改版时")
    if crawl.get("script_built_site") and crawl.get("reader") != "browser":
        mat("website_script_built", "官网是浏览器现拼的，没用本机浏览器补读",
            [f"{'、'.join(fetch.get('sites', [])) or '客户官网'}：已去掉 {crawl.get('settings_dropped', 0)} 个页面设置项，"
             f"补读方式：{ {'jina': 'Jina Reader（只补正文太少的页）', 'off': '已关闭'}.get(crawl.get('reader', ''), '无') }"],
            "条", "等待材料或工具",
            "正文能用，参数表和菜单链接可能不全；请知识库专员在装好「网页补读」的电脑上重跑 fetch_website.py", "官网改版时")
    unread_site = [f"{f['url']}：{short(f['error'], 80)}" for f in crawl.get("failed", [])]
    if crawl.get("blocked_by_robots"):
        unread_site.append(f"网站自动抓取规则阻止读取 {crawl['blocked_by_robots']} 个网址；已保存的浏览器页面不代表官网全部页面")
    if fetch and not fetch.get("usable_pages"):
        unread_site.insert(0, f"{'、'.join(fetch.get('sites', []))} 一页可用正文也没读到（{fetch.get('checked_at', '')[:10]}）")
    elif fetch.get("using_snapshot"):
        unread_site.insert(0, f"这次没读到新页面，沿用 {fetch['using_snapshot']} 起保存的官网快照")
    mat("website", "官网没有读到的页面", unread_site, "条", "等待材料或工具",
        "检查网址和网络后重跑 fetch_website.py；网站拦截时用浏览器保存页面，再 --browser-capture 导入", "官网恢复访问或改版时")
    if crawl.get("hit_page_limit"):
        max_p = int(crawl.get("max_pages") or 150)
        rem_u = int(crawl.get("remaining_urls") or 0)
        next_p = 300 if max_p < 300 else (500 if max_p < 500 else max_p + 200)
        site_names = "、".join(fetch.get("sites", [])) or "客户官网"
        mat("website_page_limit", "官网达到抓取页数上限，可能有未抓取页面",
            [f"{site_names} 已抓满 {max_p} 页上限，站内仍有约 {rem_u} 个未抓取链接"], "条", "待知识库专员判断",
            f"核对《官网页面.md》是否已覆盖全部核心产品与栏目；若未抓全，直接告诉 AI「把官网抓取上限调到 {next_p} 页重抓官网并更新知识库」（或在 kb-config.json 设置 website_max_pages）",
            "官网产品页较多或改版时")
    # Screening's cleanup marks are advice: where the build kept something they named, a person looks.
    named = {doc["item_id"]: doc for doc in docs.values()}
    lost = []
    for item_id, report in sheet_report.get("sheets", {}).items():
        doc = named.get(item_id)
        doc_blocks = [b for b in blocks if doc and b["doc_id"] == doc["doc_id"]]
        locations = [location for location in report.get("unreadable_locations", [])
                     if not screening_location_resolved(location, doc_blocks)]
        if not locations:
            continue
        doc = named.get(item_id)
        if doc and screening_contacts_resolved(doc, locations, doc_blocks, own_domains or set(), own_contacts or []):
            continue
        label = link(doc) if doc else show(routes.get(item_id, {}).get("display_name", item_id))
        lost.append(f"{label}：{'；'.join(locations[:3])}")
    mat("removal", "初筛写的清理位置找不到", lost, "份", "待知识库专员判断",
        "这些文件照常清理后入库（价格、客户信息按规则删）；核对一下初筛想删的东西是否已经删掉", "初筛包更新时")
    overruled = [f"{link(named[i]) if i in named else show(routes[i]['display_name'])}：{entry}"
                 for i, r in sheet_report.get("sheets", {}).items() for entry in r.get("screening_overruled", [])]
    hinted_rows = Counter(b["doc_id"] for b in blocks if b.get("screening_hint") and b["status"] != "removed")
    overruled += [f"{link(docs[d])}：{n} 行在初筛标的清理范围里，内容是产品信息，保留" for d, n in hinted_rows.items() if d in docs]
    mat("screening_overruled", "初筛建议删除、整理时判断保留的内容", overruled, "处", "待知识库专员判断",
        "看行旁标 ⚠ 的内容：确实该删的在 review-decisions.json 的 drop_blocks 里写块编号，确认可留的不用管", "初筛包或规则更新时")
    if cell_progress.get("cells_total") and not t3_state[0]:
        mat("t3", "产品表逐格判断", [f"已判断 {cell_progress['cells_decided']} / {cell_progress['cells_total']} 个单元格；{t3_state[1]}"],
            "项", "知识库专员处理中", "review_cells.py 导出、判断、合并，再独立通读", "产品表更新时")

    registry.save()
    # Decisions people and agents made (governance-state.json) are laid over this build's findings:
    # stage = status, settled evidence stays settled, and questions already sent are not asked again.
    from governance_state import load_state, overlay, records_of, write_client_sheet
    state = load_state(build_dir)
    if client_confirmation.get("source_review") and (build_dir / "governance.json").is_file():
        present = {record["id"] for record in records["CUS"]}
        records["CUS"].extend(record for record in records_of(build_dir)["CUS"]
                              if record["id"] not in present
                              and state["items"].get(record["id"], {}).get("status") == "closed")
    # Do not orphan outstanding answers when upgrading the triage policy.
    if (build_dir / "governance.json").is_file():
        previous = {r["id"]: r for r in records_of(build_dir)["CUS"]
                    if state["items"].get(r["id"], {}).get("status") in {"sent", "answered"}}
        records["CUS"] = [previous.pop(r["id"], r) for r in records["CUS"]] + list(previous.values())
    decided = overlay(build_dir, records, state)
    for kind, (relative, title, purpose) in LEDGERS.items():
        write_text(build_dir / "vault" / relative, render_ledger(kind, title, purpose, project_id, today, records[kind]))

    # One row per answerable item, using the same 6-column schema as governance_state.write_client_sheet.
    # Only questions not yet exported: a batch that went to the client is not sent again.
    write_client_sheet(build_dir, records, state, routes=routes, friendly=bool(client_confirmation.get("friendly")))
    write_json(build_dir / "governance.json", {kind: [{k: v for k, v in r.items() if k != "details"} for r in rs] for kind, rs in records.items()})
    active_cus = {"draft", "exported", "sent"}
    cus_items = {f"{i['item_id']}:{i['location']}": r["id"] for r in records["CUS"]
                 if r.get("status") in active_cus for i in r["items"]}
    for record in records["CUS"]:
        if record["key"] == "website_cases":
            cus_items.update({f"{item['item_id']}:": item["sub_id"] for item in record["items"]})
    for record in records["CUS"]:
        if record.get("status") not in active_cus:
            continue
        for item in record["items"]:
            for related in item.get("related_item_ids", []):
                cus_items[f"{related}:review:{item['key']}"] = record["id"]
    return {"anm_ids": anm_ids, "mat_ids": mat_ids, "pairing_refs": {i["key"]: r["id"] for r in records["CUS"] if r["key"] == "pairing" and r.get("status") in active_cus for i in r["items"]}, "cus_ids": cus_ids, "cus_items": cus_items,
            "counts": {kind: len(rs) for kind, rs in records.items()}, "decided": decided}


def strip_fingerprints(lines: list[str]) -> list[str]:
    """Remove embedded fingerprint comments and surrounding blank lines from detail blocks."""
    cleaned = [line for line in lines if not re.fullmatch(r"<!--\s*fingerprint:\s*[a-f0-9]+\s*-->", line.strip())]
    while cleaned and not cleaned[0].strip():
        cleaned.pop(0)
    while cleaned and not cleaned[-1].strip():
        cleaned.pop()
    return cleaned


def render_ledger(kind: str, title: str, purpose: str, project_id: str, today: str, records: list[dict[str, Any]]) -> str:
    lines = [f"# {title}", "", f"- 项目ID：{project_id}", f"- 最近检查日期：{today}", f"- 文件用途：{purpose}",
             "- 总览入口：[[00_知识库总览]]",
             "- 维护：本 Skill 自动登记；“当前阶段”“下一责任人”可以直接改，详情下可以加“#### 处理记录”，重新生成时会保留。",
             "", "## 当前事项", ""]
    columns = COLUMNS[kind]
    lines.append("| " + " | ".join(columns) + " |")
    lines.append("|" + " --- |" * len(columns))
    for record in sorted(records, key=lambda r: r["id"]):
        lines.append("| " + " | ".join([record["id"], *(c.replace("|", "\\|") for c in record["row"]), record["updated"]]) + " |")
    if not records:
        lines.append("| 无 |" + " |" * (len(columns) - 1))
    lines.extend(["", "## 事项详情", ""])
    for record in sorted(records, key=lambda r: r["id"]):
        # One line per list item: a literal "\n" in a detail must not hide the next heading.
        details = strip_fingerprints([part for line in record["details"] for part in str(line).replace("\\n", "\n").split("\n")])
        items = record.get("items", [])
        if kind == "CUS" and record.get("key") == "website_cases":
            details.extend(["", "| 答复编号 | 要确认的问题 | 原网址 |", "| --- | --- | --- |"])
            for item in items:
                question = item["question"].replace("|", "\\|")
                details.append(f"| {item['sub_id']} | {question} | {item.get('place') or ''} |")
        if kind == "CUS" and record.get("key", "").startswith(("review:", "review-permission:", "pending:")) and len(items) == 1:
            item = items[0]
            question = item.get("question")
            if item.get("answer_type") == "text" and question and question != record["row"][0]:
                prompt = [f"- 具体要确认：{question}"]
                if item.get("location"):
                    prompt.append(f"- 原件位置：{item['location']}")
                details = [*prompt, "", *details]
        fp = hashlib.sha256("\n".join(details).encode("utf-8")).hexdigest()[:12]
        lines.extend([f"### {record['id']}｜{record['row'][0]}", f"<!-- fingerprint: {fp} -->", "", *details, ""])
    return "\n".join(lines) + "\n"


def parse_fingerprints(text: str) -> dict[str, str]:
    """Extract per-entry detail fingerprints from <!-- fingerprint: ... --> comments."""
    fingerprints: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        stripped = line.strip()
        match = re.match(r"^###\s+([A-Z]-\d{3}-[A-Z]{3}-\d{3})｜", stripped)
        if match:
            current = match.group(1)
        elif current and (fp_match := re.fullmatch(r"<!--\s*fingerprint:\s*([a-f0-9]+)\s*-->", stripped)):
            fingerprints[current] = fp_match.group(1)
    return fingerprints


def parse_ledger(text: str) -> tuple[list[str], dict[str, list[str]], dict[str, list[str]]]:
    """Return the table header, rows by ID, and each ID's 处理记录 lines."""
    header: list[str] = []
    rows: dict[str, list[str]] = {}
    notes: dict[str, list[str]] = {}
    current, in_notes = None, False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("|") and not re.fullmatch(r"\|[\s:|-]+\|?", stripped):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if not header and cells and cells[0].endswith("ID"):
                header = cells
            elif header and cells and re.match(r"^[A-Z]-\d{3}-[A-Z]{3}-\d{3}$", cells[0]):
                rows[cells[0]] = cells
        match = re.match(r"^###\s+([A-Z]-\d{3}-[A-Z]{3}-\d{3})｜", stripped)
        if match:
            current, in_notes = match.group(1), False
        elif current and stripped == RECORD_HEADING:
            in_notes = True
            notes[current] = [RECORD_HEADING]
        elif current and in_notes:
            if stripped.startswith("### "):
                in_notes = False
            else:
                notes[current].append(line)
    for note in notes.values():
        while note and not note[-1].strip():
            note.pop()
    return header, rows, notes


def finding_count(row: list[str], header: list[str]) -> int | None:
    if "涉及" not in header:
        return None
    idx = header.index("涉及")
    if idx >= len(row):
        return None
    match = re.search(r"(\d+)", row[idx])
    return int(match.group(1)) if match else None


MACHINE_DEFAULT_STAGES = {"等待客户回复", "准备客户话术", "待知识库专员判断", "等待材料或工具", "需核对", "待处理"}


def decided_stage(stage: str) -> bool:
    """A stage the decision state wrote (待内部处理, 风险保留, 已发待答（批次 …）…) wins over the old ledger:
    what people wrote there was read into the state by governance_state.py sync."""
    from governance_state import LABELS
    return stage.split("（")[0].split(" → ")[0] in LABELS


def is_machine_stage(stage: str) -> bool:
    """True for stages written by governance_state.py or legacy machine defaults from governance.py."""
    base = stage.split("（")[0].split(" → ")[0].strip()
    return not base or decided_stage(stage) or stage == SOLVED_STAGE or base in MACHINE_DEFAULT_STAGES


def merge_ledger(old_text: str, new_text: str) -> str:
    """Keep what people wrote: their stage, owner, and notes win over the machine's defaults.

    Entries the machine no longer sees stay listed, marked as solved for a person to confirm.
    If a closed entry's finding count grows (e.g. 4 unverified terms -> 929 terms), reopen it
    automatically so the table does not keep showing 已完成 while new risks are flagged.
    """
    old_header, old_rows, old_notes = parse_ledger(old_text)
    new_header, new_rows, _ = parse_ledger(new_text)
    old_fps, new_fps = parse_fingerprints(old_text), parse_fingerprints(new_text)
    if not new_header or not old_header:
        return new_text

    def row_line(cells: list[str]) -> str:
        return "| " + " | ".join(cells) + " |"

    # 1. The table: human columns come from the old ledger; vanished entries are kept.
    out: list[str] = []
    last_row = max((i for i, line in enumerate(new_text.splitlines())
                    if line.strip().startswith("|") and (line.strip().strip("|").split("|")[0].strip() in new_rows
                                                        or line.strip().startswith("| 无 |"))), default=None)
    for index, line in enumerate(new_text.splitlines()):
        record_id = line.strip().strip("|").split("|")[0].strip() if line.strip().startswith("|") else ""
        if record_id in new_rows and record_id in old_rows:
            cells = list(new_rows[record_id])
            old_stage = old_rows[record_id][old_header.index("当前阶段")] if "当前阶段" in old_header else ""
            old_count = finding_count(old_rows[record_id], old_header)
            new_count = finding_count(new_rows[record_id], new_header)
            old_fp, new_fp = old_fps.get(record_id), new_fps.get(record_id)
            reopened = old_stage in CLOSED_STAGES and (
                (old_fp and new_fp and old_fp != new_fp)
                or (old_count is not None and new_count is not None and new_count > old_count)
                or (not old_fp and bool(new_fp) and "个没核实过的词" in new_rows[record_id][0] and (new_count or 0) > 10)
            )
            old_stage_text = old_rows[record_id][old_header.index("当前阶段")] if "当前阶段" in old_header else ""
            # The state's stage wins over any machine-generated stage (both state labels and legacy defaults);
            # genuinely custom stages typed by a person keep showing.
            stage_decided = ("当前阶段" in new_header and decided_stage(cells[new_header.index("当前阶段")])
                             and is_machine_stage(old_stage_text))
            if reopened and "当前阶段" in new_header and not stage_decided:
                stage_idx = new_header.index("当前阶段")
                cells[stage_idx] = f"{cells[stage_idx]}（有新增）"
            else:
                for column in HUMAN_COLUMNS:
                    if column in new_header and column in old_header:
                        value = old_rows[record_id][old_header.index(column)]
                        # This is an automatic historical state. A fresh machine finding reopens it;
                        # explicit human closed states and all human notes still win.
                        if column == "当前阶段" and stage_decided:
                            continue
                        if column != "当前阶段" or value != SOLVED_STAGE:
                            cells[new_header.index(column)] = value
            line = row_line(cells)
        # An empty machine table still needs an insertion point for resolved history.
        if not (old_rows and not new_rows and line.strip().startswith("| 无 |")):
            out.append(line)
        if index == last_row:
            for gone, old in sorted(old_rows.items()):
                if gone in new_rows:
                    continue
                cells = [old[old_header.index(c)] if c in old_header and old_header.index(c) < len(old) else "" for c in new_header]
                stage = new_header.index("当前阶段") if "当前阶段" in new_header else None
                if stage is not None and cells[stage] not in CLOSED_STAGES:
                    cells[stage] = SOLVED_STAGE
                out.append(row_line(cells))

    # 2. Each entry's 处理记录 goes back at the end of that entry.
    merged: list[str] = []
    current = None
    for line in out + ["### __END__｜"]:
        match = re.match(r"^###\s+(\S+)｜", line.strip())
        if match:
            if current in old_notes:
                while merged and not merged[-1].strip():
                    merged.pop()
                merged.extend(["", *old_notes[current], ""])
            current = match.group(1)
        if line != "### __END__｜":
            merged.append(line)

    # 3. Notes on entries that left the details keep a heading of their own.
    present = {re.match(r"^###\s+(\S+)｜", l.strip()).group(1) for l in merged if re.match(r"^###\s+(\S+)｜", l.strip())}
    for record_id, note in sorted(old_notes.items()):
        if record_id not in present:
            while merged and not merged[-1].strip():
                merged.pop()
            merged.extend(["", f"### {record_id}｜（系统已不再登记，保留人工记录）", "", *note])
    return "\n".join(merged).rstrip() + "\n"


def cleanup_record(build_dir: Path, blocks: list[dict[str, Any]], docs: dict[str, dict[str, Any]]) -> None:
    """What was removed and where, without repeating the removed text."""
    labels = {"price": "报价金额", "bare_cost": "成本", "cost_word": "成本用语", "payment_term": "付款条件",
              "quoted_terms": "给客户的报价条件",
              "order_number": "订单号", "email": "外部邮箱", "phone": "电话", "denied_term": "竞品或禁用词",
              "competitor_reference": "竞品或第三方参考", "detailed_address": "详细地址",
              "customer_reference": "客户或代工信息", "contact_info": "联系方式",
              "quantity": "数量或包装", "material_usage": "单耗或用料", "internal_note": "业务备注",
              "customer_name": "可能的客户名", "paired_answer": "被删问题的答案", "reviewer_dropped": "人工判断删除"}
    totals: dict[str, int] = defaultdict(int)
    by_whom: dict[str, int] = defaultdict(int)
    per_doc: dict[str, list[str]] = defaultdict(list)
    for block in blocks:
        if block["status"] != "removed":
            continue
        raw_reasons = ([r for r in block["hold_reasons"] if r != "reviewer_dropped"]
                       if block.get("reviewed_removal") else block["hold_reasons"]) or block["hold_reasons"]
        reasons = sorted({labels.get(r.split(":")[0], r.split(":")[0]) for r in raw_reasons})
        for reason in reasons:
            totals[reason] += 1
        removal_note = (block.get("reviewed_removal") or {}).get("screening_locator", "").strip()
        locator = f"{block['locator']} · 局部清理：{removal_note}" if removal_note else (
            f"{block['locator']}（局部清理）" if block.get("reviewed_removal") else block["locator"]
        )
        manual = "reviewer_dropped" in block["hold_reasons"]
        by_whom["manual" if manual else "rule"] += 1
        note = "、".join(reasons)
        if manual:
            # A person's or the model's own reason, so the drop can be checked later (ADR-0010).
            why = (block.get("review_reason") or (block.get("reviewed_removal") or {}).get("reason") or "").strip()
            by_whom["manual_with_reason"] += bool(why)
            shown = labels.get(why.split(":")[0], why)
            if why and shown not in reasons:
                # A free-text reason not already shown, translated, in the reasons above.
                note = f"{note}：{shown}"
            elif not why:
                note = f"{note}（没写原因）"
        per_doc[block["doc_id"]].append(f"{locator}（{note}）")
    lines = ["# 内容清理记录", "", "按初筛规则删除的内容只记原因和位置，不重复原文。", "", "## 按谁删", "",
             "| 方式 | 段数 |", "| --- | ---: |",
             f"| 按规则自动删 | {by_whom['rule']} |",
             f"| 人工或模型判断删 | {by_whom['manual']}（写了原因 {by_whom['manual_with_reason']}） |",
             "", "## 按原因", "",
             "| 原因 | 段数 |", "| --- | ---: |"]
    lines.extend(f"| {reason} | {count} |" for reason, count in sorted(totals.items(), key=lambda kv: -kv[1]))
    lines.extend(["", "## 按资料", ""])
    for doc_id, places in sorted(per_doc.items(), key=lambda kv: -len(kv[1])):
        doc = docs[doc_id]
        lines.append(f"- {link(doc)}：{len(places)} 段 — " + "；".join(places[:8]) + (" 等" if len(places) > 8 else ""))
    write_text(build_dir / "vault" / "05_数据与审核/50_运行记录/内容清理记录.md", "\n".join(lines) + "\n")


if __name__ == "__main__":
    import sys
    from governance_state import main
    sys.exit(main())
