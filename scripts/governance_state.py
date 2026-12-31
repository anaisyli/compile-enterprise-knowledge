#!/usr/bin/env python3
"""Decisions about the CUS / MAT / ANM ledgers, kept apart from the findings.

governance.py finds the problems again on every build. This module keeps what people and
agents decided about them, in governance-state.json, and lays it over the findings: the
evidence still there keeps its decision, evidence that disappeared closes, new evidence or a
changed source reopens. Run twice on the same input and nothing grows.

Every finding group has one status:
  internal  待内部处理 · 风险保留 · 已转 CUS · 已关闭
  customer  待汇总 · 已导出待发 · 已发待答 · 已答待核验 · 已关闭
"风险保留" means the material is used with its ⚠ and nothing is left to do: it is not a to-do.

Commands (python governance_state.py <command> --out <run folder> …, or governance.py <command>):
  sync        read the stages and notes people wrote in the published ledgers (run first)
  auto        settle what rules can settle: plain vocabulary words are allowed
  review      write governance-review.md: list A (internal decisions) and list B (questions for the client)
  collect     apply a decisions JSON, rewrite the ledgers, the client sheet and the writing guards
  flag-value  register one value the client must confirm (one CUS question + one writing guard)
  cus-export  export this batch of 待汇总 questions for the client; cus-sent marks it sent
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import re
import shutil
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from kb_common import BUILD_DIRECTORY, TRIAGE_NAME, load_json, load_jsonl, route_file, run_lock, write_json, write_text

STATE = "governance-state.json"
STATE_SCHEMA = "governance-state.v2"
GUARDS = "writing-guards.json"
REVIEW = "governance-review.md"
SUMMARY = "governance-decisions-summary.json"
INTERNAL_WEBPAGE_JSON = "internal-review-input.json"
VOCABULARY = Path(__file__).resolve().parents[1] / "assets" / "vocabulary-common.txt"
VOCABULARY_VERSION = "vocab-common-1"
INTERNAL = {"action_needed": "待内部处理", "risk_retained": "风险保留", "escalated_cus": "已转 CUS", "closed": "已关闭"}
CUSTOMER = {"draft": "待汇总", "exported": "已导出待发", "sent": "已发待答", "answered": "已答待核验", "closed": "已关闭"}
LABELS = set(INTERNAL.values()) | set(CUSTOMER.values())
DONE_MEMBER = {"closed", "risk_retained", "answered", "escalated_cus"}
# Findings whose content stays in use with its ⚠: a mark, not a task.
RETAINED_BY_DEFAULT = {"ai_read", "report_page", "reference_draft", "unverified_name_retained"}
# Questions about whether material may be used at all, asked apart from questions about facts.
PERMISSION = ("pending:", "website_cases", "media:", "images", "review-permission:")
PERMISSION_CATEGORY = "一、资料公开与授权（能不能用）"
FACT_CATEGORY = "二、事实与参数（以哪个为准）"
# What list A recommends for each kind of finding, and the action "按建议" takes.
RECOMMEND = {
    "ai_read": ("保留来源标记（风险保留）：内容照用并带 ⚠，引用前对照原图", "risk_retained"),
    "report_page": ("风险保留：只当提及，不作为已通过检测或认证的证据", "risk_retained"),
    "reference_draft": ("风险保留：只能写成“参考资料显示……（待公司确认）”；确认是公司原稿的在 doc_roles 写 original", "risk_retained"),
    "unverified_name": ("普通词已按词典放行；剩下的品牌、认证、组织、IP 词保留 ⚠（风险保留）", "risk_retained"),
    "text_errors": ("对照原图精校（被整理页引用的页先做），修完的页逐页关闭；原件本身看不清或疑似印错的转客户", None),
    "dimension_drawing_model": ("能从页标题或同页款号确认的改名；其余整组保留为“型号待确认”，不问客户", "closed"),
    "dimension_drawing_model:neighbor_title": ("相邻规格页或标题已有明确型号，核对后整组确认归属（可取消个别例外）", "closed"),
    "dimension_drawing_model:weak_hint": ("目录或文件名有系列线索但页内未写明，抽看原图后决定归属或保留待确认", None),
    "dimension_drawing_model:unknown": ("原图和周边均无线索，整组关闭为“保留为型号待确认”，不问客户", "closed"),
    "removal": ("复查这些文件里已没有价格和联系方式后关闭", "closed"),
    "pending_review": ("复核可疑段落原文后决定：通过批准、删掉可疑段、转客户确认或不用", None),
    "heavy_removal": ("看《内容清理记录》，确认没删错后关闭；删错的改 deny_terms 或在 review-decisions 放行", "closed"),
    "screening_overruled": ("确认保留的内容是产品信息后关闭；确实该删的写 drop_blocks", "closed"),
    "website": ("沿用旧快照，写明快照日期和下次重试条件（风险保留）", "risk_retained"),
    "browser": ("用浏览器读取后 --browser-capture 导入；暂时做不了就沿用快照（风险保留）", "risk_retained"),
}
DETAIL_NOT_MEMBER = re.compile(r"^- (?:为什么|现在怎么|怎么关闭|下一步|重开条件|回复前|具体要确认|原件位置|处理记录)")


def today() -> str:
    return date.today().isoformat()


def load_state(build: Path) -> dict[str, Any]:
    state = load_json(build / STATE) if (build / STATE).is_file() else {}
    state.setdefault("schema", STATE_SCHEMA)
    for key, empty in (("items", {}), ("cus_batches", {}), ("disputed_values", []), ("extra_cus", []),
                       ("history", []), ("question_overrides", {})):
        state.setdefault(key, empty)
    return state


def _apply_question_overrides(record: dict[str, Any], overrides: dict[str, Any]) -> None:
    """Overlay customer-page wording revisions onto a CUS record before rendering ledgers/CSV/JSON."""
    if not overrides or record.get("kind") != "CUS":
        return
    items = record.get("items") or []
    matched_ov: dict[str, Any] | None = None
    for sub in items:
        ov = overrides.get(sub.get("sub_id", "")) or overrides.get(sub.get("client_id", ""))
        if not isinstance(ov, dict):
            continue
        matched_ov = ov
        if ov.get("question"):
            sub["question"] = ov["question"]
    if len(items) == 1 and matched_ov:
        if matched_ov.get("title") and record.get("row"):
            record["row"][0] = matched_ov["title"]
        if matched_ov.get("question") and isinstance(record.get("details_raw"), list):
            new_q = matched_ov["question"]
            record["details_raw"] = [
                f"- 具体要确认：{new_q}" if isinstance(line, str) and line.lstrip().startswith("- 具体要确认：") else line
                for line in record["details_raw"]
            ]


def save_state(build: Path, state: dict[str, Any]) -> None:
    write_json(build / STATE, state)


def member_key(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", "", text).encode("utf-8")).hexdigest()[:16]


def members_of(record: dict[str, Any]) -> list[tuple[str, str]]:
    """(key, text) per piece of evidence: a CUS sub-question, or a listed page, term or file."""
    if record.get("items"):
        return [(item["sub_id"], item.get("question") or item["sub_id"]) for item in record["items"]]
    found = []
    for line in record.get("details_raw") or record.get("details") or []:
        text = line.strip()
        if text.startswith("- ") and not DETAIL_NOT_MEMBER.match(text):
            found.append(text[2:])
        elif text.startswith("|") and not re.fullmatch(r"\|[\s:|-]+\|?", text) and not re.match(r"^\|\s*(?:词|写法|款号|位置|页面)\s*\|", text):
            found.append(text)
    return [(member_key(t), t) for t in found] or [("all", record["row"][0])]


def kind_of(record: dict[str, Any]) -> str:
    return record["key"].split(":", 1)[0]


def is_permission_record(record: dict[str, Any]) -> bool:
    category = record.get("csv_category")
    return category == PERMISSION_CATEGORY if category else record["key"].startswith(PERMISSION)


def default_status(ledger: str, record: dict[str, Any]) -> str:
    if ledger == "CUS":
        return "draft"
    return "risk_retained" if kind_of(record) in RETAINED_BY_DEFAULT else "action_needed"


def note(item: dict[str, Any], text: str, by: str = "agent") -> None:
    line = f"{today()} {'Agent' if by == 'agent' else '人工' if by == 'human' else by}：{text}"
    if line not in item.setdefault("records", []):
        item["records"].append(line)  # The same decision twice is one record.


def value_records(state: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """CUS questions the state itself owns: flagged values and escalated findings."""
    found = []
    for value in state["disputed_values"]:
        where = f"{value['page']} · {value.get('section', '')}"
        cell = "、".join(x for x in (value.get("row"), value.get("column")) if x)
        details = [f"- 具体要确认：{value['question']}", f"- 原件位置：{where}{'（' + cell + '）' if cell else ''}",
                   f"- 原印数值：{value['value']}", "- 回复前：正式知识保留原文值并标待核实；取资料时这一格不可引用，文章写到这个数会被核对报警。"]
        found.append((value["id"], {"id": value["id"], "key": f"value:{value['id']}", "kind": "CUS",
                                    "row": [value["question"], "1 项", "", "内容运营 → 客户"], "details_raw": details,
                                    "items": [{"key": value["id"], "item_id": "", "location": where, "question": value["question"],
                                               "sub_id": f"{value['id']}.1", "answer_type": "text"}],
                                    "updated": value.get("at", today())}))
    for extra in state["extra_cus"]:
        found.append((extra["id"], {"id": extra["id"], "key": f"escalated:{extra['from']}", "kind": "CUS",
                                    "row": [extra["question"], "1 项", "", "内容运营 → 客户"],
                                    "details_raw": [f"- 具体要确认：{extra['question']}", f"- 来自：{extra['from']}（内部核对后转客户）"],
                                    "items": [{"key": extra["id"], "item_id": "", "location": "", "question": extra["question"],
                                               "sub_id": f"{extra['id']}.1", "answer_type": "text"}],
                                    "updated": extra.get("at", today())}))
    return found


def overlay(build: Path, records: dict[str, list[dict[str, Any]]], state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Lay the decisions over this build's findings; returns the summary. Records are changed in place:
    their stage shows the status, their details carry the decision history."""
    state = state or load_state(build)
    seen: set[str] = set()
    for record_id, record in value_records(state):
        if not any(r["id"] == record_id for r in records["CUS"]):
            records["CUS"].append(record)
    summary = {"internal_groups": 0, "internal_open_evidence": 0, "cus_draft": 0, "cus_exported": 0, "cus_waiting": 0,
               "cus_answered": 0, "risk_retained": 0, "closed": 0, "evidence": 0}
    for ledger, ledger_records in records.items():
        labels = CUSTOMER if ledger == "CUS" else INTERNAL
        for record in ledger_records:
            record.setdefault("details_raw", list(record.get("details") or []))
            record["kind"] = ledger
            if ledger == "CUS":
                _apply_question_overrides(record, state.get("question_overrides") or {})
            seen.add(record["id"])
            item = state["items"].setdefault(record["id"], {"ledger": ledger, "status": default_status(ledger, record),
                                                            "members": {}, "records": []})
            item["ledger"], item["key"], item["title"] = ledger, record["key"], record["row"][0]
            if "vanished_from" in item:
                # Closed only because a build did not see it: back to where it was.
                item["status"] = item.pop("vanished_from")
                note(item, "重新检测到，恢复原来的状态", "系统")
            current = members_of(record)
            known = item["members"]
            fresh = [k for k, _ in current if k not in known]
            for key, text in current:
                entry = known.setdefault(key, {"status": "open", "text": text})
                if entry.get("text") != text:
                    entry["text"] = text  # Keep full text and heal older truncated state entries.
            # Evidence that is gone is no longer counted; a decision on what remains stands.
            for key in [k for k in known if k not in {k for k, _ in current}]:
                del known[key]
            if fresh and item["status"] in {"closed", "risk_retained", "answered"} and item.get("decided_members"):
                trigger_sample = _plain_snippet(known[fresh[0]]["text"] if fresh[0] in known else fresh[0], 60)
                # Rule-aware reopen: a project-wide risk-retained rule absorbs same-class additions without reopening.
                if item["status"] == "risk_retained" and (item.get("rule_scope") == "project" or kind_of(record) in RETAINED_BY_DEFAULT):
                    for key in fresh:
                        known[key]["status"] = "risk_retained"
                    note(item, f"新增 {len(fresh)} 条同范围证据，沿用风险保留（触发：{trigger_sample}）", "系统")
                else:
                    item["status"] = "draft" if ledger == "CUS" else "action_needed"
                    note(item, f"新增 {len(fresh)} 条证据，重新打开（触发：{trigger_sample}）", "系统")
            item["decided_members"] = len(known)
            open_members = [k for k, m in known.items() if m["status"] not in DONE_MEMBER]
            if ledger == "CUS" and item["status"] in {"exported", "sent"} and not open_members:
                item["status"] = "answered"
            if item["status"] in {"closed", "risk_retained", "escalated_cus"}:
                open_members = []
            label = labels.get(item["status"], item["status"])
            if item.get("batch"):
                label += f"（批次 {item['batch']}）"
            if open_members and len(open_members) < len(known):
                label += f"（剩 {len(open_members)} / {len(known)}）"
            if item["status"] == "escalated_cus" and item.get("cus"):
                label += f" → {item['cus']}"
            record["row"][2] = label
            item["rendered"] = label
            history = [f"- {line}" for line in item.get("records", [])]
            record["details"] = [*record["details_raw"], *(["", "处理经过（系统记录）：", *history] if history else [])]
            record["status"], record["open"], record["total"] = item["status"], len(open_members), len(known)
            record["members"] = [{"key": k, "text": known[k]["text"], "status": known[k]["status"]} for k, _ in current]
            summary["evidence"] += len(known)
            if ledger == "CUS":
                summary[{"draft": "cus_draft", "exported": "cus_exported", "sent": "cus_waiting", "answered": "cus_answered"}
                        .get(item["status"], "closed")] += 1
            elif item["status"] == "action_needed":
                summary["internal_groups"] += 1
                summary["internal_open_evidence"] += len(open_members)
            elif item["status"] == "risk_retained":
                summary["risk_retained"] += 1
            else:
                summary["closed"] += 1
    for record_id, item in state["items"].items():
        if record_id not in seen and item["status"] != "closed":
            item["vanished_from"] = item["status"]
            item["status"] = "closed"
            note(item, "这轮检测不到了，自动关闭", "系统")
    write_guards(build, state)
    save_state(build, state)
    write_json(build / SUMMARY, summary)
    return summary


def write_guards(build: Path, state: dict[str, Any]) -> None:
    """Values the client has not confirmed: kb_lookup keeps them out of citable facts, check_article flags them."""
    guards = [{k: v for k, v in value.items() if k in {"id", "page", "section", "row", "column", "value", "values", "question"}}
              for value in state["disputed_values"]
              if state["items"].get(value["id"], {}).get("status", "draft") != "closed"]
    config_path = build / "kb-config.json"
    if config_path.is_file():
        config = load_json(config_path)
        guards.extend(g for g in (config.get("client_confirmation") or {}).get("writing_guards", [])
                      if state["items"].get(g["id"], {}).get("status") in {"draft", "exported", "sent", "answered"})
    write_json(build / GUARDS, {"guards": guards})


# ---------- commands ----------

def build_of(out: str) -> Path:
    return Path(out).resolve() / BUILD_DIRECTORY


def records_of(build: Path) -> dict[str, list[dict[str, Any]]]:
    return load_json(build / "governance.json")


def rewrite(build: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Ledgers, client sheet and guards again from governance.json and the state, without a whole build."""
    from governance import LEDGERS, render_ledger
    records = records_of(build)
    for ledger_records in records.values():
        for record in ledger_records:
            record["details"] = record.get("details_raw") or record.get("details") or []
    summary = overlay(build, records, state)
    config = load_json(build / "kb-config.json") if (build / "kb-config.json").is_file() else {}
    for kind, (relative, title, purpose) in LEDGERS.items():
        write_text(build / "vault" / relative, render_ledger(kind, title, purpose, config.get("project_id", "P-000"), today(), records[kind]))
    write_json(build / "governance.json", records)
    write_client_sheet(build, records, state)
    return summary


def write_client_sheet(build: Path, records: dict[str, list[dict[str, Any]]], state: dict[str, Any],
                       target: Path | None = None, only: set[str] | None = None,
                       routes: dict[str, Any] | None = None, friendly: bool | None = None) -> int:
    """客户确认表.csv holds only questions not yet exported; a batch file holds one batch. 授权 first, then 事实."""
    rows = []
    if routes is None:
        routes = load_json(build / "routes.json") if (build / "routes.json").is_file() else {}
    if friendly is None:
        config = load_json(build / "kb-config.json") if (build / "kb-config.json").is_file() else {}
        friendly = bool((config.get("client_confirmation") or {}).get("friendly"))
    for record in sorted(records["CUS"], key=lambda r: r["id"]):
        item_state = state["items"].get(record["id"], {})
        status = item_state.get("status", "draft")
        if (only is None and status != "draft") or (only is not None and record["id"] not in only):
            continue
        group = PERMISSION_CATEGORY if is_permission_record(record) else FACT_CATEGORY
        for item in record.get("items", []):
            if item_state.get("members", {}).get(item["sub_id"], {}).get("status") in DONE_MEMBER:
                continue
            if _internal_source(item, routes):
                continue
            route = routes.get(item.get("item_id", ""), {})
            place = (item.get("location") or "整份文件") if friendly else (item.get("place") or route.get("path") or item.get("location") or "")
            name = item.get("name") or route.get("display_name") or ""
            if item.get("fact_sources"):
                refs = [r for candidates in item["fact_sources"].values() for r in candidates[:3]]
                name = "；".join(dict.fromkeys(routes.get(r["item_id"], {}).get("display_name") or r["name"] for r in refs))
                place = "；".join(dict.fromkeys(r["location"] for r in refs))
            rows.append([group, item.get("client_id", item["sub_id"]), item["question"], name, place, ""])
    rows.sort(key=lambda r: r[0])
    place_header = "在文件里的位置" if friendly else "在初筛包里的位置"
    with (target or build / "客户确认表.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["类别", "编号", "要确认的问题", "原文件名", place_header, "回答（保留 / 不用 / 文字）"])
        writer.writerows(rows)
    return len(rows)


def cited_places(build: Path) -> set[str]:
    """"文档名#位置" of every source passage an integrated page cites: those pages are refined first."""
    blocks = {b["block_id"]: b for b in load_jsonl(build / "blocks.jsonl")}
    docs = {d["doc_id"]: d for d in load_jsonl(build / "docs.jsonl")}
    found = set()
    for page in (build / "curation").glob("*/page.md"):
        for block_id in re.findall(r"\{\{(?:src|表|见原文):([0-9a-f]{12})\}\}", page.read_text(encoding="utf-8")):
            block = blocks.get(block_id)
            if block and block["doc_id"] in docs:
                found.add(f"{Path(docs[block['doc_id']]['file_name']).stem}#{block['group']}")
    return found


def review(build: Path) -> Path:
    state = load_state(build)
    records = records_of(build)
    cited = cited_places(build)
    summary = load_json(build / SUMMARY) if (build / SUMMARY).is_file() else {}
    lines = ["# 待办处理单", "", f"生成于 {datetime.now():%Y-%m-%d %H:%M}。",
             f"需要做决定 {summary.get('internal_groups', 0) + summary.get('cus_draft', 0)} 组："
             f"内部 {summary.get('internal_groups', 0)} 组，待发客户 {summary.get('cus_draft', 0)} 组。"
             f"另有风险保留 {summary.get('risk_retained', 0)} 组（照用、带 ⚠，不算待办），已发待答 {summary.get('cus_waiting', 0)} 组，"
             f"涉及证据共 {summary.get('evidence', 0)} 条（审计用）。", "",
             "回复方式：在对话里说“A1–A3 按建议，A4 转客户：……，B 全部导出，B5 先不问”，Agent 会写成决定 JSON 再运行 collect。", "",
             "## 清单 A：需要内部决定", ""]
    template = []
    number = 0
    for ledger in ("ANM", "MAT"):
        for record in sorted(records[ledger], key=lambda r: r["id"]):
            item = state["items"].get(record["id"], {})
            if item.get("status") != "action_needed":
                continue
            number += 1
            advice, action = RECOMMEND.get(record["key"]) or RECOMMEND.get(kind_of(record), ("看详情后决定：关闭、风险保留或转客户", None))
            members = [m for m in record.get("members", []) if m["status"] not in DONE_MEMBER]
            members.sort(key=lambda m: not any(place in m["text"] for place in cited))
            lines.extend([f"### A{number}　{record['id']}｜{record['row'][0]}",
                          f"- 还剩 {len(members)} / {record.get('total', len(members))} 条证据；建议：{advice}"])
            hot = [m for m in members if any(place in m["text"] for place in cited)]
            if hot:
                lines.append(f"- 其中 {len(hot)} 条在整理页里被引用，先处理这些")
            lines.extend(f"  - {'★ ' if m in hot else ''}{m['text'][:120]}" for m in members[:8])
            if len(members) > 8:
                lines.append(f"  - ……另有 {len(members) - 8} 条，见台账详情")
            lines.append("")
            template.append({"ref": f"A{number}", "id": record["id"], "action": action or "keep",
                             "note": advice})
    if not number:
        lines.extend(["没有需要内部决定的事项。", ""])
    routes = load_json(build / "routes.json") if (build / "routes.json").is_file() else {}
    lines.extend(["## 清单 B：可以攒进下一批问客户的", ""])
    letter = 0
    for group, test in (("一、资料公开与授权（能不能用）", True), ("二、事实与参数（以哪个为准）", False)):
        rows = [r for r in sorted(records["CUS"], key=lambda r: r["id"])
                if state["items"].get(r["id"], {}).get("status") == "draft" and is_permission_record(r) == test]
        if not rows:
            continue
        lines.extend([f"### {group}", ""])
        for record in rows:
            letter += 1
            email_flag = "　⚠️ 邮箱抓取附件（建议内部排除，勿直接问客户）" if _is_email_attachment_cus(record, routes) else ""
            lines.append(f"- B{letter}　{record['id']}｜{record['row'][0]}（{len(record.get('items', []))} 问）{email_flag}")
            template.append({"ref": f"B{letter}", "id": record["id"], "action": "export"})
        lines.append("")
    if not letter:
        lines.extend(["没有待汇总的客户问题。", ""])
    waiting = [r for r in records["CUS"] if state["items"].get(r["id"], {}).get("status") in {"exported", "sent", "answered"}]
    if waiting:
        lines.extend(["## 已在客户那里的（不会再导出）", ""])
        lines.extend(f"- {r['id']}｜{r['row'][0]}：{r['row'][2]}" for r in sorted(waiting, key=lambda r: r["id"]))
    write_text(build / REVIEW, "\n".join(lines).rstrip() + "\n")
    write_json(build / "governance-decisions-template.json", {"decisions": template})
    return build / REVIEW


WEBPAGE_ACTION_MAP = {
    "closed": "close", "close": "close", "auto_resolved": "close",
    "confirm_model": "close", "allow_common": "close", "apply_fix": "close",
    "risk_retained": "risk_retained", "retain_risk": "risk_retained", "keep_unconfirmed": "risk_retained",
    "escalated_cus": "to_cus", "escalate_cus": "to_cus", "to_cus": "to_cus",
    "action_needed": "reopen", "reopen": "reopen",
    "keep": "keep", "hold": "keep", "defer": "keep", "export": "export",
    "approve_doc": "approve_doc", "drop_blocks": "drop_blocks", "drop_doc": "drop_doc",
}


def normalize_decisions(raw: Any) -> list[dict[str, Any]]:
    """Accept both native collect JSON and governance-decisions.v1 exported by customer-confirmation-webpage --mode internal."""
    entries = raw.get("decisions", raw) if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return []
    normalized: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if "action" in entry:
            normalized.append(entry)
            continue
        decision = (entry.get("decision") or "").strip()
        if not decision:
            # Undecided group in a partially completed internal review HTML export: leave untouched.
            continue
        target_status = (entry.get("targetStatus") or "").strip()
        if decision in {"approve_doc", "drop_blocks", "drop_doc"}:
            action = decision
        else:
            action = WEBPAGE_ACTION_MAP.get(target_status) or WEBPAGE_ACTION_MAP.get(decision) or decision
        selected = entry.get("selectedMembers")
        excluded = entry.get("excludedMembers") or []
        if isinstance(selected, list) and not selected and excluded:
            # Every member was unchecked: do not apply the group action.
            continue
        values = entry.get("values") if isinstance(entry.get("values"), dict) else {}
        question = (entry.get("question") or values.get("cus_question") or values.get("question")
                    or next((v.strip() for k, v in values.items() if k != "drop_blocks" and isinstance(v, str) and v.strip()), ""))
        note_parts = [p.strip() for p in (entry.get("decisionLabel"), entry.get("applicability"), entry.get("note"))
                      if isinstance(p, str) and p.strip()]
        raw_id = str(entry.get("id") or "").strip()
        explicit_member = ""
        if "__" in raw_id:
            raw_id, explicit_member = raw_id.split("__", 1)
        item: dict[str, Any] = {"id": raw_id, "action": action, "note": "；".join(note_parts)}
        if explicit_member:
            item["members"] = [explicit_member]
        elif isinstance(selected, list) and selected and excluded:
            item["members"] = selected
        if question:
            item["question"] = question
        raw_drop = entry.get("drop_blocks") or values.get("drop_blocks")
        if raw_drop:
            item["drop_blocks"] = raw_drop
        normalized.append(item)
    return normalized


def next_history_batch(state: dict[str, Any]) -> str:
    return f"D-{date.today():%Y%m%d}-{len(state.get('history', [])) + 1}"


def collect(build: Path, decisions: Any, dry_run: bool = False) -> dict[str, Any]:
    """Apply decisions: {"id", "action", "members"?: [key or text…], "note"?, "question"?, "scope"?}, or governance-decisions.v1.
    action: risk_retained · close · keep · reopen · to_cus (question needed) · export (CUS, marks nothing; use cus-export).
    When dry_run=True, simulates on a copy and returns a change preview without writing any files."""
    decisions = normalize_decisions(decisions)
    state = load_state(build)
    original_state = copy.deepcopy(state)
    work_state = copy.deepcopy(state) if dry_run else state
    all_records = records_of(build)
    records = {r["id"]: r for rs in all_records.values() for r in rs}
    applied, problems, preview_items = [], [], []
    from governance import Registry
    config = load_json(build / "kb-config.json") if (build / "kb-config.json").is_file() else {}
    registry = Registry(build / "governance-ids.json", config.get("project_id", "P-000"))
    before_guards = {v["id"] for v in original_state["disputed_values"]
                     if original_state["items"].get(v["id"], {}).get("status", "draft") != "closed"}
    for decision in decisions:
        record_id, action = decision.get("id"), decision.get("action")
        item = work_state["items"].get(record_id)
        if not item or record_id not in records:
            problems.append(f"{record_id}：这一轮没有这个事项")
            continue
        before_status = item.get("status")
        text = decision.get("note") or ""
        scope = (decision.get("scope") or "").strip()
        targets = decision.get("members")
        changed_members = 0
        new_cus_id = ""
        if targets and action in {"close", "risk_retained"}:
            # Evidence-level: "58 of 60 pages are fixed" closes those 58 only.
            chosen = [k for k, m in item["members"].items() if k in targets or any(t and t in m["text"] for t in targets)]
            if not chosen:
                problems.append(f"{record_id}：members 一条也没对上")
                continue
            for key in chosen:
                item["members"][key]["status"] = "closed" if action == "close" else "risk_retained"
            changed_members = len(chosen)
            note(item, f"{len(chosen)} 条证据{'关闭' if action == 'close' else '风险保留'}{'：' + text if text else ''}")
            if all(m["status"] in DONE_MEMBER for m in item["members"].values()):
                item["status"] = "closed" if action == "close" else "risk_retained"
        elif action in {"close", "risk_retained", "reopen"}:
            item["status"] = {"close": "closed", "risk_retained": "risk_retained"}.get(action, "draft" if item["ledger"] == "CUS" else "action_needed")
            if scope:
                item["rule_scope"] = scope
            note(item, f"{INTERNAL.get(item['status'], CUSTOMER.get(item['status']))}{'：' + text if text else ''}")
        elif action in {"approve_doc", "drop_blocks", "drop_doc"}:
            # Apply pending_review MAT decisions directly to review-decisions.json / kb-config.json (reusing d_review semantics)
            chosen_keys = (
                [k for k, m in item["members"].items() if k in targets or any(t and t in m["text"] for t in targets)]
                if targets else [k for k, m in item["members"].items() if m["status"] not in DONE_MEMBER]
            )
            if not chosen_keys:
                problems.append(f"{record_id}：没有可处理的成员")
                continue
            member_texts = [item["members"][k]["text"] for k in chosen_keys]
            doc_ids = [m.group(1) for t in member_texts for m in [re.search(r"`(DOC-[A-Za-z0-9_-]+)`", t)] if m]
            item_ids = [m.group(1) for t in member_texts for m in [re.search(r"资料编号\s*`([^`]+)`", t)] if m]
            raw_drop = decision.get("drop_blocks") or ""
            drop_ids = (
                [x.strip() for x in raw_drop if str(x).strip()]
                if isinstance(raw_drop, list)
                else [x.strip() for x in re.split(r"[\s,，;；、]+", str(raw_drop)) if x.strip()]
            )
            if action in {"approve_doc", "drop_blocks"} and (build / "routes.json").is_file():
                route_map = load_json(build / "routes.json")
                waiting = [i for i in item_ids if (route_map.get(i) or {}).get("reason") == "awaiting_client"]
                if waiting:
                    problems.append(f"{record_id}：{'、'.join(waiting)} 正在等客户确认（ask_client），不能内部批准；等客户答复后再处理")
                    continue
            if action == "drop_blocks" and not drop_ids:
                # Fall back to flagged block_ids embedded in member text (e.g. `a1b2c3d4e5f6`:词)
                for t in member_texts:
                    drop_ids.extend(re.findall(r"`([0-9a-f]{8,16})`:", t))
            if not dry_run:
                rev_path = build / "review-decisions.json"
                rev_doc = load_json(rev_path) if rev_path.is_file() else {}
                rev_doc.setdefault("approve_docs", [])
                rev_doc.setdefault("drop_blocks", [])
                if action in {"approve_doc", "drop_blocks"}:
                    for did in doc_ids or item_ids:
                        if did not in rev_doc["approve_docs"]:
                            rev_doc["approve_docs"].append(did)
                    if action == "drop_blocks":
                        # Why each block was dropped, for the cleanup record (ADR-0010).
                        why = (decision.get("note") or "").strip() or f"内部决策页 {record_id} 删段"
                        reasons = rev_doc.setdefault("drop_reasons", {})
                        for bid in drop_ids:
                            if bid not in rev_doc["drop_blocks"]:
                                rev_doc["drop_blocks"].append(bid)
                            reasons.setdefault(bid, why)
                    write_json(rev_path, rev_doc)
                elif action == "drop_doc" and item_ids:
                    for cfg_p in (build / "kb-config.json", build.parent / "kb-config.json"):
                        if not cfg_p.is_file():
                            continue
                        cfg_obj = load_json(cfg_p)
                        d_keep = [x for x in (cfg_obj.get("d_keep") or []) if x not in item_ids]
                        d_drop = list(cfg_obj.get("d_drop") or [])
                        for iid in item_ids:
                            if iid not in d_drop:
                                d_drop.append(iid)
                        cfg_obj["d_keep"] = d_keep
                        cfg_obj["d_drop"] = d_drop
                        write_json(cfg_p, cfg_obj)
            for key in chosen_keys:
                item["members"][key]["status"] = "closed"
            changed_members = len(chosen_keys)
            act_cn = {"approve_doc": "通过批准", "drop_blocks": f"删段({len(drop_ids)}块)并批准", "drop_doc": "移出不用"}[action]
            note(item, f"{len(chosen_keys)} 份资料{act_cn}{'：' + text if text else ''}")
            if all(m["status"] in DONE_MEMBER for m in item["members"].values()):
                item["status"] = "closed"
        elif action == "to_cus":
            question = decision.get("question")
            if not question and records[record_id].get("key") == "pending_review":
                target_keys_q = (
                    [k for k, m in item["members"].items() if k in targets or any(t and t in m["text"] for t in targets)]
                    if targets else [k for k, m in item["members"].items() if m["status"] not in DONE_MEMBER]
                )
                first_txt = item["members"][target_keys_q[0]]["text"] if target_keys_q else ""
                doc_title = first_txt.split("（", 1)[0].lstrip("★ ").strip() or "该资料"
                question = f"《{doc_title}》是否为贵司自有或已获授权的产品资料？是否可以公开使用？"
            if not question:
                problems.append(f"{record_id}：转客户要写 question（客户能回答的问题）")
                continue
            cus_id = registry.id_for("CUS", f"escalated:{record_id}:{member_key(question)}")
            if not any(e["id"] == cus_id for e in work_state["extra_cus"]):
                work_state["extra_cus"].append({"id": cus_id, "from": record_id, "question": question, "at": today()})
            if records[record_id].get("key") == "pending_review":
                target_keys = (
                    [k for k, m in item["members"].items() if k in targets or any(t and t in m["text"] for t in targets)]
                    if targets else [k for k, m in item["members"].items() if m["status"] not in DONE_MEMBER]
                )
                if not dry_run:
                    iids = [m.group(1) for k in target_keys for m in [re.search(r"资料编号\s*`([^`]+)`", item["members"][k]["text"])] if m]
                    if iids:
                        for cfg_p in (build / "kb-config.json", build.parent / "kb-config.json"):
                            if not cfg_p.is_file():
                                continue
                            cfg_obj = load_json(cfg_p)
                            ask_map = dict(cfg_obj.get("ask_client") or {})
                            for iid in iids:
                                ask_map[iid] = question
                            cfg_obj["ask_client"] = ask_map
                            write_json(cfg_p, cfg_obj)
                for key in target_keys:
                    item["members"][key]["status"] = "closed"
            if records[record_id].get("key") != "pending_review" or all(m["status"] in DONE_MEMBER for m in item["members"].values()):
                item["status"], item["cus"] = "escalated_cus", cus_id
            new_cus_id = cus_id
            note(item, f"转客户 {cus_id}：{question}")
        elif action in {"keep", "export"}:
            continue
        else:
            problems.append(f"{record_id}：不认识的 action {action}")
            continue
        applied.append(record_id)
        preview_items.append({"id": record_id, "from": before_status, "to": item.get("status"),
                              "members_changed": changed_members, **({"new_cus": new_cus_id} if new_cus_id else {})})
    after_guards = {v["id"] for v in work_state["disputed_values"]
                    if work_state["items"].get(v["id"], {}).get("status", "draft") != "closed"}
    released_guards = sorted(before_guards - after_guards)
    if dry_run:
        return {
            "dry_run": True,
            "would_apply": applied,
            "problems": problems,
            "preview": {
                "groups_changed": len(preview_items),
                "members_changed": sum(p["members_changed"] for p in preview_items),
                "new_cus": [p["new_cus"] for p in preview_items if p.get("new_cus")],
                "guards_released": released_guards,
                "changes": preview_items,
            },
            "next": "去掉 --dry-run 执行正式落盘" if applied and not problems else "先修复 problems 或无变更",
        }
    batch_id = ""
    if applied:
        batch_id = next_history_batch(work_state)
        work_state["history"].append({
            "batch_id": batch_id,
            "kind": "collect",
            "at": datetime.now().isoformat(timespec="seconds"),
            "applied": applied,
            "before_items": {k: original_state["items"][k] for k in applied if k in original_state["items"]},
            "before_extra_cus": original_state["extra_cus"],
        })
    registry.save()
    save_state(build, work_state)
    summary = rewrite(build, work_state)
    return {"batch_id": batch_id, "applied": applied, "problems": problems, "guards_released": released_guards, "summary": summary,
            "next": "重跑 run_pipeline.py（或只发布）让台账进知识库" if applied else "没有可应用的决定"}


def undo(build: Path, batch_id: str | None = None) -> dict[str, Any]:
    """Revert a previous collect / auto / allow-term batch cleanly."""
    state = load_state(build)
    history = state.get("history") or []
    if not history:
        return {"undone": None, "problems": ["没有可撤销的决策批次"]}
    idx = len(history) - 1 if not batch_id else next((i for i, h in enumerate(history) if h.get("batch_id") == batch_id), -1)
    if idx < 0:
        return {"undone": None, "problems": [f"找不到批次 {batch_id}"]}
    entry = history.pop(idx)
    if entry.get("kind") == "collect":
        for rec_id in entry.get("applied", []):
            if rec_id in entry.get("before_items", {}):
                state["items"][rec_id] = entry["before_items"][rec_id]
        if "before_extra_cus" in entry:
            state["extra_cus"] = entry["before_extra_cus"]
    elif entry.get("kind") == "sync_review":
        touched_batches: set[str] = set()
        for rec_id, prev in (entry.get("before_items") or {}).items():
            state["items"][rec_id] = prev
            if isinstance(prev, dict) and prev.get("batch"):
                touched_batches.add(prev["batch"])
        if "before_question_overrides" in entry:
            state["question_overrides"] = entry["before_question_overrides"]
    elif entry.get("kind") in {"auto", "allow_term", "apply_terms"}:
        path = build / "review-decisions.json"
        decisions = load_json(path) if path.is_file() else {}
        if "before_allow_terms" in entry:
            decisions["allow_terms"] = entry["before_allow_terms"]
        if "before_allow_rules" in entry:
            decisions["allow_rules"] = entry["before_allow_rules"]
        if "before_scoped_allow_terms" in entry:
            decisions["scoped_allow_terms"] = entry["before_scoped_allow_terms"]
        if "before_deny_terms" in entry:
            decisions["deny_terms"] = entry["before_deny_terms"]
        if "before_risk_retained_terms" in entry:
            decisions["risk_retained_terms"] = entry["before_risk_retained_terms"]
        write_json(path, decisions)
        if "before_items" in entry:
            for rec_id, prev in entry["before_items"].items():
                state["items"][rec_id] = prev
    save_state(build, state)
    summary = rewrite(build, state) if (build / "governance.json").is_file() else {}
    if entry.get("kind") == "sync_review" and (build / "governance.json").is_file():
        _refresh_batch_csvs(build, records_of(build), state, touched_batches)
    return {"undone": entry["batch_id"], "kind": entry.get("kind"), "summary": summary,
            "next": "若撤销了词项放行，请重跑 run_pipeline.py --from guard"}


def flag_value(build: Path, page: str, section: str, value: str, question: str, row: str = "", column: str = "",
               vault: Path | None = None, *, multiple: bool = False) -> dict[str, Any]:
    from governance import Registry
    config = load_json(build / "kb-config.json") if (build / "kb-config.json").is_file() else {}
    registry = Registry(build / "governance-ids.json", config.get("project_id", "P-000"))
    values = sorted({v.strip() for v in value.split(",") if v.strip()}) if multiple else [value]
    if not values:
        raise ValueError("请至少指定一个待确认值")
    value = ",".join(values)
    cus_id = registry.id_for("CUS", f"value:{page}|{section}|{row}|{column}|{value}")
    registry.save()
    state = load_state(build)
    if not any(v["id"] == cus_id for v in state["disputed_values"]):
        state["disputed_values"].append({"id": cus_id, "page": page, "section": section, "row": row, "column": column,
                                         "value": value, **({"values": values} if multiple else {}), "question": question, "at": today()})
    save_state(build, state)
    summary = rewrite(build, state)
    if vault:  # Writers read the vault: the guard works before the next publish.
        target = vault / "05_数据与审核/70_构建状态"
        write_json(target / GUARDS, load_json(build / GUARDS))
    return {"cus": cus_id, "guards": len(load_json(build / GUARDS)["guards"]), "summary": summary}


def _unsent_batches(state):
    """Only wholly unsent batches may be replaced, even when only one member replied."""
    result = {}
    for key, meta in state["cus_batches"].items():
        if not isinstance(meta, dict) or meta.get("status") != "exported" or meta.get("sent_at"):
            continue
        items = [state["items"].get(cid, {}) for cid in meta["items"]]
        if any(it.get("status") in {"sent", "answered"} or
               any(m.get("status") == "answered" for m in it.get("members", {}).values())
               for it in items):
            continue
        open_ids = [cid for cid, it in zip(meta["items"], items)
                    if it.get("status") == "exported" and it.get("batch") == key]
        if open_ids:
            result[key] = open_ids
    return result


def _internal_source(sub, routes):
    from governance import internal_reference
    keys = (sub.get("item_id") or "").split(",") + (sub.get("related_item_ids") or [])
    return internal_reference({"title": sub.get("name", "")}) or any(
        internal_reference(routes.get(k, {})) for k in keys)


def cus_export(build: Path, ids: list[str] | None) -> dict[str, Any]:
    state = load_state(build)
    records = records_of(build)
    index = {r["id"]: r for r in records["CUS"]}
    drafts = [cid for cid in index if state["items"].get(cid, {}).get("status") == "draft"]
    fresh = [cid for cid in (ids if ids is not None else drafts) if cid in drafts]
    pending = _unsent_batches(state)
    # A guard rebuild may withdraw whole CUS groups without adding new drafts.
    # Reissue the remaining questions so a stale, unsent HTML can be retired.
    reduced = any(set(open_ids) != set(state["cus_batches"][key]["items"])
                  for key, open_ids in pending.items())
    if not fresh and (ids is not None or (len(pending) < 2 and not reduced)):
        return {"batch": None, "exported": 0, "next": "没有新增待汇总或需要合并的未发送批次"}
    routes = load_json(build / "routes.json") if (build / "routes.json").is_file() else {}
    candidates = list(dict.fromkeys([cid for group in pending.values() for cid in group] + fresh))
    chosen, held, answers = [], [], []
    for cid in candidates:
        if cid not in index:
            raise ValueError(f"{cid} 缺少台账记录，请先核对旧批次")
        item = state["items"][cid]
        for sub in index[cid].get("items", []):
            member = item["members"][sub["sub_id"]]
            if member["status"] in DONE_MEMBER:
                continue
            if _internal_source(sub, routes):
                held.append(sub["sub_id"])
                member.update(status="risk_retained", reason="内部行业资料，不对客提问")
                note(item, f"{sub['sub_id']} 内部参考，撤出客户问题，不代表客户授权", "系统")
                continue
            answers.append(sub.get("client_id") or sub["sub_id"])
            if cid not in chosen:
                chosen.append(cid)
        if cid not in chosen and any(k in held for k in item["members"]):
            item.update(status="closed")
            item.pop("batch", None)
    if len(set(answers)) != len(answers):
        raise ValueError("回答编号重复，请核对台账，原批次未修改")
    if not chosen:
        return {"batch": None, "exported": 0, "internalOnly": held, "next": "没有可导出的客户题，请内部复核"}
    number = len(state["cus_batches"]) + 1
    while True:
        batch = f"B-{date.today():%Y%m%d}-{number}"
        if batch not in state["cus_batches"] and not (build / f"客户确认表-{batch}.csv").exists():
            break
        number += 1
    replaced = []
    for old in pending:
        meta = state["cus_batches"][old]
        replaced.extend([*meta.get("replaces", []), old])
        meta.update(status="superseded", superseded_by=batch)
    replaced = list(dict.fromkeys(replaced))
    target = build / f"客户确认表-{batch}.csv"
    count = write_client_sheet(build, records, state, target, set(chosen))
    if count != len(answers):
        raise ValueError("待发回答与 CSV 数量不符，请核对台账")
    state["cus_batches"][batch] = {"status": "exported", "items": chosen, "exported_at": today(), "file": target.name}
    state["cus_batches"][batch].update(replaces=replaced, answer_ids=answers, internal_only=held,
                                         answer_map={sub.get("client_id") or sub["sub_id"]: [cid, sub["sub_id"]]
                                                     for cid in chosen for sub in index[cid]["items"]
                                                     if (sub.get("client_id") or sub["sub_id"]) in answers})
    for record_id in chosen:
        state["items"][record_id].update(status="exported", batch=batch)
        note(state["items"][record_id], f"导出到批次 {batch}，等待发送")
    save_state(build, state)
    rewrite(build, state)
    email_warnings = [
        f"{cid}（{index[cid]['row'][0]}）"
        for cid in chosen
        if _is_email_attachment_cus(index[cid], routes)
    ]
    result: dict[str, Any] = {
        "batch": batch, "replaces": replaced, "internalOnly": held, "exported": len(chosen),
        "questions": count, "file": str(target),
        "next": f"发给客户后运行 cus-sent --batch {batch}；客户回复后用 apply_answers.py --answers <回复的表> 读回",
    }
    if email_warnings:
        result["email_attachment_warnings"] = email_warnings
        result["email_attachment_note"] = "以上条目来自邮箱往来附件，通常建议内部排除，确认确需向客户询问后再发出。"
    return result


def cus_sent(build: Path, batch: str) -> dict[str, Any]:
    state = load_state(build)
    if batch not in state["cus_batches"]:
        raise SystemExit(f"没有批次 {batch}")
    if state["cus_batches"][batch].get("status") == "superseded":
        raise SystemExit(f"该批次已合并，请使用 {state['cus_batches'][batch]['superseded_by']}")
    state["cus_batches"][batch].update(status="sent", sent_at=today())
    for record_id in state["cus_batches"][batch]["items"]:
        item = state["items"].get(record_id)
        if item and item["status"] == "exported" and item.get("batch") == batch:
            item["status"] = "sent"
            note(item, f"批次 {batch} 已发给客户")
    save_state(build, state)
    rewrite(build, state)
    return {"batch": batch, "items": len(state["cus_batches"][batch]["items"])}


def _refresh_batch_csvs(
    build: Path,
    records: dict[str, list[dict[str, Any]]],
    state: dict[str, Any],
    batches: set[str],
) -> list[str]:
    """Re-render active batch CSV files so reworded/closed CUS items stay synchronized."""
    refreshed: list[str] = []
    for batch in sorted(batches):
        meta = (state.get("cus_batches") or {}).get(batch)
        if not meta or not meta.get("file") or meta.get("status") == "superseded":
            continue
        target_csv = build / meta["file"]
        if target_csv.is_file():
            write_client_sheet(build, records, state, target_csv, set(meta.get("items") or []))
            refreshed.append(str(target_csv))
    return refreshed


def sync_review(
    build: Path,
    questions_path: Path | None = None,
    withdrawals_path: Path | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Sync wording revisions and withdrawals from a customer-review JSON back into governance state, ledgers, and CSVs."""
    if questions_path is None and withdrawals_path is None:
        raise SystemExit("至少需要提供 --questions 或 --withdrawals 之一。")
    state = load_state(build)
    records = records_of(build)
    original_overrides = copy.deepcopy(state.get("question_overrides") or {})
    overrides = state.setdefault("question_overrides", {})

    # Apply existing overrides to an in-memory view so repeated runs are idempotent.
    cus_records = [copy.deepcopy(r) for r in records.get("CUS", [])]
    for r in cus_records:
        r.setdefault("kind", "CUS")
        _apply_question_overrides(r, overrides)

    cus_by_id = {r["id"]: r for r in cus_records}
    sub_to_cus: dict[str, tuple[str, dict[str, Any]]] = {}
    single_by_cus: dict[str, tuple[str, dict[str, Any]]] = {}
    for rec in cus_records:
        items = rec.get("items") or []
        if len(items) == 1:
            single_by_cus[rec["id"]] = (rec["id"], items[0])
        for sub in items:
            sub_to_cus[sub["sub_id"]] = (rec["id"], sub)
            if sub.get("client_id"):
                sub_to_cus[sub["client_id"]] = (rec["id"], sub)

    before_items: dict[str, Any] = {}
    withdrawn: list[dict[str, str]] = []
    reworded: list[dict[str, str]] = []
    unmatched: list[str] = []
    affected_batches: set[str] = set()
    closed_ids: set[str] = set()
    revision = ""

    def _snapshot(cid: str) -> dict[str, Any] | None:
        item_state = state["items"].get(cid)
        if item_state is not None and cid not in before_items:
            before_items[cid] = copy.deepcopy(item_state)
        return item_state

    if withdrawals_path is not None:
        wdata = load_json(withdrawals_path)
        for dec in wdata.get("decisions", []) if isinstance(wdata, dict) else []:
            cid = (dec.get("id") or "").strip()
            action = (dec.get("action") or "close").strip()
            target_status = "risk_retained" if action == "risk_retained" else "closed"
            reason = (dec.get("note") or "").strip() or "随客户确认页修订撤下并关闭"
            item_state = _snapshot(cid)
            if item_state is None:
                if cid:
                    unmatched.append(cid)
                continue
            closed_ids.add(cid)
            if item_state.get("batch"):
                affected_batches.add(item_state["batch"])
            if item_state.get("status") != target_status:
                item_state["status"] = target_status
                for mv in (item_state.get("members") or {}).values():
                    if mv.get("status") not in DONE_MEMBER:
                        mv["status"] = target_status
                note(item_state, reason, "human")
                withdrawn.append({"id": cid, "status": target_status, "note": reason})

    if questions_path is not None:
        qdata = load_json(questions_path)
        revision = str((qdata.get("revision") if isinstance(qdata, dict) else "") or "").strip()
        for issue in qdata.get("issues", []) if isinstance(qdata, dict) else []:
            aid = (issue.get("answerId") or "").strip()
            match = (
                sub_to_cus.get(aid)
                or sub_to_cus.get((issue.get("id") or "").strip())
                or single_by_cus.get((issue.get("cusId") or "").strip())
            )
            if not match:
                if aid or issue.get("id"):
                    unmatched.append(aid or str(issue.get("id")))
                continue
            cid, sub = match
            if cid in closed_ids:
                continue
            sub_id = sub["sub_id"]
            cur_q = (sub.get("question") or "").strip()
            new_q = (issue.get("question") or "").strip()
            new_title = (issue.get("title") or "").strip()
            rec = cus_by_id.get(cid, {})
            cur_title = ((rec.get("row") or [""])[0] or "").strip()
            q_changed = bool(new_q and new_q != cur_q)
            t_changed = bool(new_title and len(rec.get("items") or []) == 1 and new_title != cur_title)
            if not (q_changed or t_changed):
                continue
            item_state = _snapshot(cid)
            entry = dict(overrides.get(sub_id) or {})
            if new_q:
                entry["question"] = new_q
            if t_changed:
                entry["title"] = new_title
            entry["revision"] = revision or today()
            entry["at"] = today()
            overrides[sub_id] = entry
            if item_state is not None:
                if item_state.get("batch"):
                    affected_batches.add(item_state["batch"])
                note(item_state, f"同步客户页修订版 {revision or today()} 问法", "human")
            reworded.append({"cus_id": cid, "answer_id": aid or sub_id, "old": cur_q, "new": new_q})

    if withdrawn:
        recommended_action = "rerun_guard_and_curate"
        next_msg = "已撤下/关闭 CUS 项；请重跑 run_pipeline.py --from guard（或 --from curate）刷新整理页与来源标记后再发布"
    elif reworded:
        recommended_action = "publish_ledgers_only"
        next_msg = "仅同步了客户确认页问法；运行 publish_vault.py 刷新知识库台账与状态即可（无需重跑来源/整理层）"
    else:
        recommended_action = "none"
        next_msg = "没有检测到需要同步的问法修改或撤题"

    if dry_run:
        return {
            "dry_run": True,
            "revision": revision,
            "reworded": reworded,
            "withdrawn": withdrawn,
            "unmatched": unmatched,
            "recommended_action": recommended_action,
            "next": next_msg,
        }

    batch_id = ""
    summary: dict[str, Any] = {}
    refreshed_csvs: list[str] = []
    if reworded or withdrawn:
        batch_id = next_history_batch(state)
        state["history"].append({
            "batch_id": batch_id,
            "kind": "sync_review",
            "at": datetime.now().isoformat(timespec="seconds"),
            "revision": revision,
            "before_items": before_items,
            "before_question_overrides": original_overrides,
        })
        save_state(build, state)
        summary = rewrite(build, state)
        refreshed_csvs = _refresh_batch_csvs(build, records_of(build), state, affected_batches)
    return {
        "dry_run": False,
        "batch_id": batch_id,
        "revision": revision,
        "reworded": reworded,
        "withdrawn": withdrawn,
        "unmatched": unmatched,
        "refreshed_csvs": refreshed_csvs,
        "summary": summary,
        "recommended_action": recommended_action,
        "next": next_msg,
    }


def mark_answered(build: Path, sub_ids: list[str]) -> int:
    """apply_answers.py calls this: an answered sub-question waits for a person to verify, then closes."""
    state = load_state(build)
    marked = 0
    for item in state["items"].values():
        for key, member in item.get("members", {}).items():
            if key in sub_ids and member["status"] != "answered":
                member["status"] = "answered"
                marked += 1
        if item["ledger"] == "CUS" and item.get("members") and all(m["status"] in DONE_MEMBER for m in item["members"].values()) \
                and item["status"] in {"draft", "exported", "sent"}:
            item["status"] = "answered"
            note(item, "客户已回复，待核验")
    save_state(build, state)
    return marked


def close_resolved_members(
    build: Path,
    sub_ids: list[str],
    reason: str = "客户明确授权/拒绝，已由脚本自动落盘并关闭",
) -> dict[str, list[str]]:
    """Close CUS sub-items (and parent groups when every member is closed) after binary resolution."""
    state = load_state(build)
    wanted = {str(s) for s in sub_ids if s}
    closed_members: list[str] = []
    closed_groups: list[str] = []
    if not wanted:
        return {"closed_members": closed_members, "closed_groups": closed_groups}
    for item in state["items"].values():
        if item.get("ledger") != "CUS":
            continue
        for key, member in item.get("members", {}).items():
            if key in wanted and member.get("status") != "closed":
                member["status"] = "closed"
                closed_members.append(key)
        if (
            item.get("members")
            and all(m.get("status") in {"closed", "risk_retained"} for m in item["members"].values())
            and item.get("status") != "closed"
        ):
            item["status"] = "closed"
            note(item, reason)
            closed_groups.append(item["id"])
    if closed_members or closed_groups:
        save_state(build, state)
        if (build / "governance.json").is_file():
            rewrite(build, state)
    return {"closed_members": closed_members, "closed_groups": closed_groups}


def _plain_snippet(text: str, limit: int = 60) -> str:
    """Strip Obsidian wikilink brackets before truncating so audit notes never leave unclosed [[...]."""
    def _unwrap(match: re.Match[str]) -> str:
        inner = match.group(1)
        parts = re.split(r"\\?\|", inner, maxsplit=1)
        if len(parts) == 2 and parts[1].strip():
            return parts[1].strip()
        return parts[0].split("#", 1)[0].split("/")[-1].strip()

    cleaned = re.sub(r"!?\[\[([^\]]+)\]\]", _unwrap, text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


def _require_not_express(build: Path, action: str) -> None:
    """Block customer/internal webpage export commands while express_mode is active."""
    for cfg_path in (build / "kb-config.json", build.parent / "kb-config.json"):
        if not cfg_path.is_file():
            continue
        try:
            cfg = load_json(cfg_path)
        except Exception:
            continue
        if isinstance(cfg, dict) and cfg.get("express_mode"):
            raise SystemExit(
                f"当前项目为极速版（express_mode: true），禁止执行 {action}；"
                "极速版一律不生成确认网页、不将 CUS 标为已导出。如需生成确认页，请先运行 kb_next.py resume-full 切回完整版。"
            )
        break


def sync(build: Path, vault: Path) -> dict[str, Any]:
    """Read what people wrote in the published ledgers: a stage that differs from what we rendered is theirs."""
    from governance import LEDGERS, parse_ledger
    state = load_state(build)
    taken = 0
    for kind, (relative, _, _) in LEDGERS.items():
        candidates = [vault / relative, *(vault / Path(relative).parent).glob("02_知识库构建_*.md")]
        path = next((p for p in candidates if p.is_file()), None)
        if not path:
            continue
        header, rows, notes = parse_ledger(path.read_text(encoding="utf-8"))
        stage_at = header.index("当前阶段") if "当前阶段" in header else None
        for record_id, cells in rows.items():
            stage = cells[stage_at] if stage_at is not None and stage_at < len(cells) else ""
            item = state["items"].get(record_id)
            if item and (not stage or stage == item.get("rendered")):
                continue
            status = mapped(kind, stage)
            if not status:
                continue
            item = state["items"].setdefault(record_id, {"ledger": kind, "members": {}, "records": []})
            if item.get("status") != status:
                item["status"] = status
                if status == "sent":
                    item.setdefault("batch", "以前已发")
                note(item, f"台账里写的阶段“{stage}”", "human")
                taken += 1
            for line in notes.get(record_id, [])[1:]:
                if line.strip():
                    note(item, line.strip().lstrip("- "), "human")
    save_state(build, state)
    return {"taken": taken}


def mapped(kind: str, stage: str) -> str | None:
    if re.search(r"已关闭|已完成|结案|已解决|无需|可结案", stage):
        return "closed"
    if kind != "CUS" and "保留" in stage:
        return "risk_retained"
    if kind == "CUS" and re.search(r"等待客户|已发|待客户回复", stage):
        return "sent"
    if kind == "CUS" and re.search(r"已答|已回复|待核验", stage):
        return "answered"
    return None


def vocabulary() -> set[str]:
    if not VOCABULARY.is_file():
        return set()
    return {line.strip().casefold() for line in VOCABULARY.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")}


# Certification, standard and testing bodies are compliance facts, never plain words.
CERT_LIKE = re.compile(
    r"^(?:"
    r"CE|CB|UL|cUL|cULus|CSA|ETL|cETL|FCC|ICASA|KC|PSE|RCM|TELEC|NCC|BSMI|SRRC|CCC|CQC|BIS|WPC|UKCA|EAC|NOM|ANATEL|INMETRO|"
    r"T[ÜU]V|Tüv|VDE|GS|SGS|BV|ITS|Intertek|DEKRA|DNV|ABS|CCS|LR|GL|RINA|NFPA|FM|"
    r"RoHS|ROHS|REACH|WEEE|ErP|ERP|ATEX|IECEx|PED|LVD|EMC|FDA|NSF|WRAS|ACS|KTW|DVGW|MSDS|UN\s?38\.?3|"
    r"BSCI|SEDEX|SMETA|WRAP|SA\s?8000|OEKO(?:-?TEX)?|Oeko-?Tex|GRS|RCS|GOTS|FSC|BCI|ZDHC|HIGG|"
    r"(?:ISO|IEC|EN|DIN|ANSI|ASME|ASTM|API|AWWA|MSS|JIS|BS|GB|GB/T|JB|JB/T|HG|SH|NACE|SIL|NFPA)(?:[-/\s]?[A-Z0-9.]{1,10})?"
    r")$"
)
RESOLVED_TEXT_ERROR = re.compile(r"已修正|已逐图恢复|已按原图恢复|已恢复完整|与原图一致|无实质差异|纯排版差异|空白页")
STILL_OPEN_TEXT_ERROR = re.compile(r"仍待|未解决|疑似印错|看不清|待确认|无法确认|尚需|需客户")
TERM_BATCH_SIZE = 200


PROTECTED_BRAND_OR_PLATFORM = {
    "windows", "apple", "android", "linux", "google", "chrome", "microsoft", "intel",
    "bluetooth", "wifi", "amazon", "oracle", "adobe", "samsung", "sony", "disney", "marvel",
}


def _matches_plain_vocab(term: str, words: set[str]) -> bool:
    """Exact match or simple English inflection of a plain vocabulary word (never certs/standards/codes/platforms)."""
    if CERT_LIKE.match(term) or any(ch.isdigit() for ch in term):
        return False
    low = term.casefold()
    if low in PROTECTED_BRAND_OR_PLATFORM:
        return False
    if low in words:
        return True
    if not low.isalpha() or len(low) < 4:
        return False
    candidates = []
    if low.endswith("ies") and len(low) > 4:
        candidates.append(low[:-3] + "y")
    for suffix in ("es", "s", "ed", "d", "ing", "er", "est", "ly"):
        if low.endswith(suffix) and len(low) - len(suffix) >= 3:
            stem = low[:-len(suffix)]
            candidates.append(stem)
            candidates.append(stem + "e")
            if len(stem) >= 2 and stem[-1] == stem[-2]:
                candidates.append(stem[:-1])
    return any(c in words for c in candidates)


def auto(build: Path) -> dict[str, Any]:
    """Auto-settle plain vocabulary words (with inflections) and already-resolved text_errors, then export remaining terms in batches for Agent triage."""
    queue = load_jsonl(build / "review-queue.jsonl")
    words = vocabulary()
    path = build / "review-decisions.json"
    decisions = load_json(path) if path.is_file() else {}
    before_terms = list(decisions.get("allow_terms", []))
    before_rules = copy.deepcopy(decisions.get("allow_rules", {}))
    current = decisions.setdefault("allow_terms", [])
    current_cf = {t.casefold() for t in current}
    denied_cf = {t.casefold() for t in decisions.get("deny_terms", [])}
    retained_cf = {t.casefold() for t in decisions.get("risk_retained_terms", [])}
    allowed = [e["term"] for e in queue if e.get("kind") == "unverified_name"
               and _matches_plain_vocab(e["term"], words)
               and e["term"].casefold() not in denied_cf]
    added = [t for t in allowed if t.casefold() not in current_cf]
    if added:
        current.extend(added)
        current_cf.update(t.casefold() for t in added)
        decisions.setdefault("allow_rules", {})[VOCABULARY_VERSION] = sorted(set(decisions.get("allow_rules", {}).get(VOCABULARY_VERSION, []) + added))
        write_json(path, decisions)

    # Auto-close text_errors members that already record a completed fix or cosmetic-only match.
    state = load_state(build)
    before_items: dict[str, Any] = {}
    closed_text_errors = 0
    for rec_id, item in state["items"].items():
        if item.get("key") != "text_errors" or item.get("status") != "action_needed":
            continue
        newly_closed = []
        for mkey, member in item.get("members", {}).items():
            if member.get("status") in DONE_MEMBER:
                continue
            txt = member.get("text") or ""
            if RESOLVED_TEXT_ERROR.search(txt) and not STILL_OPEN_TEXT_ERROR.search(txt):
                newly_closed.append(mkey)
        if newly_closed:
            before_items[rec_id] = copy.deepcopy(item)
            for mkey in newly_closed:
                item["members"][mkey]["status"] = "closed"
            closed_text_errors += len(newly_closed)
            note(item, f"自动关闭 {len(newly_closed)} 条已核对/已恢复/无实质差异记录", "系统")
            if all(m["status"] in DONE_MEMBER for m in item["members"].values()):
                item["status"] = "closed"

    batch_id = ""
    if added or closed_text_errors:
        batch_id = next_history_batch(state)
        state["history"].append({
            "batch_id": batch_id,
            "kind": "auto",
            "rule": VOCABULARY_VERSION,
            "at": datetime.now().isoformat(timespec="seconds"),
            "added": added,
            "closed_text_errors": closed_text_errors,
            "before_allow_terms": before_terms,
            "before_allow_rules": before_rules,
            "before_items": before_items,
        })
        save_state(build, state)
        if closed_text_errors and (build / "governance.json").is_file():
            rewrite(build, state)

    # Export remaining unjudged terms in batches so the Agent (or parallel subagents) triages them BEFORE asking the user.
    remaining = [
        {"term": e["term"], "blocks": e.get("blocks", 0), "documents": e.get("documents", 0), "examples": e.get("examples", [])}
        for e in queue
        if e.get("kind") == "unverified_name"
        and e["term"].casefold() not in current_cf
        and e["term"].casefold() not in denied_cf
        and e["term"].casefold() not in retained_cf
    ]
    triage_dir = build / "triage-terms"
    if triage_dir.is_dir():
        for old in triage_dir.glob("batch-*.jsonl"):
            old.unlink()
    batch_files = []
    if remaining:
        triage_dir.mkdir(parents=True, exist_ok=True)
        for i in range(0, len(remaining), TERM_BATCH_SIZE):
            bf = triage_dir / f"batch-{i // TERM_BATCH_SIZE + 1:03d}.jsonl"
            bf.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in remaining[i:i + TERM_BATCH_SIZE]), encoding="utf-8")
            batch_files.append(str(bf))
    return {
        "batch_id": batch_id,
        "allowed": added,
        "closed_text_errors": closed_text_errors,
        "remaining_terms": len(remaining),
        "term_batches": batch_files,
        "rule": VOCABULARY_VERSION,
        "next": (
            f"还有 {len(remaining)} 个剩余词条已分 {len(batch_files)} 批写入 {triage_dir}：由 Agent（可并行分给子 Agent）批量判定后运行 apply-terms，再 --from guard 重跑；不要直接把几百/几千个词抛给用户"
            if remaining else "重跑 run_pipeline.py --from guard（或整条流水线）让放行生效" if added else "没有可按词典放行的词"
        ),
    }


def apply_terms(build: Path, decisions_input: dict[str, Any]) -> dict[str, Any]:
    """Apply Agent batch term-triage decisions: {"allow": [...], "deny": [...], "risk_retained": [...], "human": [...]}."""
    path = build / "review-decisions.json"
    decisions = load_json(path) if path.is_file() else {}
    before_allow = list(decisions.get("allow_terms", []))
    before_rules = copy.deepcopy(decisions.get("allow_rules", {}))
    before_deny = list(decisions.get("deny_terms", []))
    before_retained = list(decisions.get("risk_retained_terms", []))

    allow_in = [str(t).strip() for t in decisions_input.get("allow", []) if str(t).strip()]
    deny_in = [str(t).strip() for t in decisions_input.get("deny", []) if str(t).strip()]
    retained_in = [str(t).strip() for t in decisions_input.get("risk_retained", []) if str(t).strip()]
    human_in = [str(t).strip() for t in decisions_input.get("human", []) if str(t).strip()]

    cur_allow = decisions.setdefault("allow_terms", [])
    allow_cf = {t.casefold() for t in cur_allow}
    added_allow = [t for t in allow_in if t.casefold() not in allow_cf and not CERT_LIKE.match(t)]
    cur_allow.extend(added_allow)
    if added_allow:
        decisions.setdefault("allow_rules", {})["ai-triage"] = sorted(set(decisions.get("allow_rules", {}).get("ai-triage", []) + added_allow))

    cur_deny = decisions.setdefault("deny_terms", [])
    deny_cf = {t.casefold() for t in cur_deny}
    added_deny = [t for t in deny_in if t.casefold() not in deny_cf]
    cur_deny.extend(added_deny)

    # Any CERT_LIKE term mistakenly put in allow is safely diverted to risk_retained instead of silently allowed.
    cert_diverted = [t for t in allow_in if CERT_LIKE.match(t)]
    cur_retained = decisions.setdefault("risk_retained_terms", [])
    retained_cf = {t.casefold() for t in cur_retained}
    added_retained = [t for t in [*retained_in, *cert_diverted] if t.casefold() not in retained_cf]
    cur_retained.extend(added_retained)

    batch_id = ""
    if added_allow or added_deny or added_retained:
        write_json(path, decisions)
        state = load_state(build)
        batch_id = next_history_batch(state)
        state["history"].append({
            "batch_id": batch_id,
            "kind": "apply_terms",
            "at": datetime.now().isoformat(timespec="seconds"),
            "added_allow": len(added_allow),
            "added_deny": len(added_deny),
            "added_retained": len(added_retained),
            "before_allow_terms": before_allow,
            "before_allow_rules": before_rules,
            "before_deny_terms": before_deny,
            "before_risk_retained_terms": before_retained,
        })
        save_state(build, state)
    return {
        "batch_id": batch_id,
        "added_allow": len(added_allow),
        "added_deny": len(added_deny),
        "added_retained": len(added_retained),
        "cert_diverted_to_retained": cert_diverted,
        "remaining_for_human": human_in,
        "next": "重跑 run_pipeline.py --from guard 刷新台账（风险保留词保留 ⚠ 但退出待办）",
    }


VALID_SCOPE = re.compile(r"^(?:project|industry:[A-Za-z0-9_-]+|doc:[A-Za-z0-9_-]+)$")


def allow_term(build: Path, term: str, scope: str = "project", rule_version: str = "manual") -> dict[str, Any]:
    """Record a scoped allow rule (project, industry:<name>, or doc:<doc_id>) with undo history."""
    term = term.strip()
    scope = scope.strip() or "project"
    if not term:
        return {"problems": ["term 不能为空"]}
    if not VALID_SCOPE.match(scope):
        return {"problems": [f"scope 只能是 project、industry:<行业> 或 doc:<DOC编号>：{scope}"]}
    path = build / "review-decisions.json"
    decisions = load_json(path) if path.is_file() else {}
    before_terms = list(decisions.get("allow_terms", []))
    before_scoped = copy.deepcopy(decisions.get("scoped_allow_terms", []))
    scoped = decisions.setdefault("scoped_allow_terms", [])
    key = (term.casefold(), scope)
    if not any((e.get("term", "").casefold(), e.get("scope")) == key for e in scoped):
        scoped.append({"term": term, "scope": scope, "rule_version": rule_version, "at": today()})
    if scope == "project" and term not in decisions.setdefault("allow_terms", []):
        decisions["allow_terms"].append(term)
    write_json(path, decisions)
    state = load_state(build)
    batch_id = next_history_batch(state)
    state["history"].append({
        "batch_id": batch_id,
        "kind": "allow_term",
        "at": datetime.now().isoformat(timespec="seconds"),
        "term": term,
        "scope": scope,
        "before_allow_terms": before_terms,
        "before_scoped_allow_terms": before_scoped,
    })
    save_state(build, state)
    return {"batch_id": batch_id, "term": term, "scope": scope, "rule_version": rule_version,
            "next": "重跑 run_pipeline.py --from guard 使作用域放行生效"}


def format_webpage_member(text: str, hot: bool = False) -> dict[str, str]:
    readable = re.sub(r"\[\[[^|\]]+\|([^\]]+)\]\]", r"\1", text)
    readable = re.sub(r"\[\[([^\]]+)\]\]", r"\1", readable).strip()
    head, sep, body = readable.partition("：")
    if sep and head.count("（") > head.count("）"):
        # The first colon sits inside the trailing note (e.g. "…，[D类待审]；命中：…）"): keep the line whole.
        head, body = readable, ""
    return {"label": ("★ " if hot else "") + head.strip(), "detail": body.strip()}


def _load_blocks_and_docs(build: Path) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    docs_list = load_jsonl(build / "docs.jsonl") if (build / "docs.jsonl").is_file() else []
    docs_by_id = {d["doc_id"]: d for d in docs_list if d.get("doc_id")}
    docs_by_item = {d["item_id"]: d for d in docs_list if d.get("item_id")}
    docs_by_title = {d["title"]: d for d in docs_list if d.get("title")}
    blocks_by_doc: dict[str, list[dict[str, Any]]] = {}
    if (build / "blocks.jsonl").is_file():
        for b in load_jsonl(build / "blocks.jsonl"):
            if b.get("doc_id"):
                blocks_by_doc.setdefault(b["doc_id"], []).append(b)
    pages_by_item: dict[str, dict[str, Any]] = {}
    pages_path = build / "website" / "pages.json"
    if pages_path.is_file():
        for p in load_json(pages_path):
            if isinstance(p, dict) and p.get("page_id"):
                pages_by_item[p["page_id"]] = p
    return docs_by_item, docs_by_title, blocks_by_doc, pages_by_item


def _removal_evidence_for_member(label: str, docs_by_title: dict[str, dict[str, Any]],
                                 blocks_by_doc: dict[str, list[dict[str, Any]]]) -> dict[str, str]:
    """Attach representative removed sentence, location, restore benefit, and suggestion for heavy_removal members."""
    clean_title = label.lstrip("★ ").strip()
    doc = docs_by_title.get(clean_title)
    if not doc:
        return {}
    removed = [b for b in blocks_by_doc.get(doc["doc_id"], [])
               if b.get("status") == "removed" and (b.get("text") or "").strip()]
    if not removed:
        return {}
    first = removed[0]
    snippet = re.sub(r"\s+", " ", (first.get("text") or "").strip())[:160]
    if len(removed) > 1:
        second = re.sub(r"\s+", " ", (removed[1].get("text") or "").strip())[:80]
        if second and second != snippet:
            snippet = f"{snippet}；另见：{second}"
    return {
        "removedText": snippet,
        "sourceName": doc["title"],
        "location": first.get("locator") or first.get("group") or "",
        "restoreBenefit": "若属产品能力或技术参数而非敏感/装饰内容，补回后可补充对应产品或公司事实",
        "suggestion": "核对原句：属电话/邮箱/价格/装饰图标则保持删除并关闭；属误删产品信息则放行重跑",
    }


PAGE_RANGE_RE = re.compile(r"第?\s*(\d+)\s*(?:[–—~－\-至到]\s*(\d+)\s*)?(?:页|张幻灯片)")
UNMATCHED_HOLD_RE = re.compile(r"^整份文件（待确认位置没找到：(.+)）$")
GENERIC_PERM_QUESTION_RE = re.compile(r"^(?:《.+》(?:整份文件|第.+?)?)?能否(?:公开使用|进知识库)？$")
PURE_PUBLIC_AUTH_RE = re.compile(
    r"(?:(?:可以|能否|是否可以|是否允许|可否|能|哪些可|哪些可以)(?:直接)?(?:公开使用|公开展示|对外使用|对外展示|进知识库)|(?:公开使用|公开展示|对外使用|对外展示)吗)"
)
NON_PURE_AUTH_RE = re.compile(
    r"以哪个为准|哪个为准|正确|应为|是否应为|笔误|印成|不一致|矛盾|冲突|差异|参数|数值|单位|规格|型号|尺寸|允差|误差|重量|密度|寿命|依据|数据来源|检测报告|测试报告|证明|核实|补充|标出|排名|领先|第一|销量|专利号|证书编号"
)
PAGE_AUTH_LISTGROUP_MIN = 3
WHOLE_DOC_LOCS = {"", "整份文件", "整个文件", "全文"}


def _is_pure_public_auth_question(question: str, original_values: list[Any] | None = None) -> bool:
    """Return True only for pure public-use authorization prompts without fact/conflict checks."""
    if original_values:
        return False
    text = (question or "").strip()
    if not text or NON_PURE_AUTH_RE.search(text):
        return False
    return bool(PURE_PUBLIC_AUTH_RE.search(text))


def _norm_loc(text: str) -> str:
    cleaned = re.sub(r"\s+", "", re.sub(r"[–—~－至到]+", "-", text or "")).casefold()
    if cleaned in {"", "整份文件", "整个文件", "全文"}:
        return "__whole__"
    return cleaned


PUBLIC_USE_REWRITES = (
    (re.compile(r"可以用在官网(?:和宣传上)?"), "可以公开使用"),
    (re.compile(r"能用在官网(?:和宣传上)?"), "能公开使用"),
    (re.compile(r"可用于官网(?:和宣传上)?"), "可以公开使用"),
    (re.compile(r"能用于官网(?:和宣传上)?"), "能公开使用"),
    (re.compile(r"可以上官网"), "可以公开使用"),
    (re.compile(r"能上官网"), "能公开使用"),
    (re.compile(r"可以写进官网"), "可以公开使用"),
    (re.compile(r"能写进官网"), "能公开使用"),
    (re.compile(r"用在官网(?:和宣传上)?"), "公开使用"),
    (re.compile(r"用于官网(?:和宣传上)?"), "公开使用"),
    (re.compile(r"上官网"), "公开使用"),
    (re.compile(r"写进官网"), "公开使用"),
)


_INTERNAL_TITLE_PREFIX_RE = re.compile(
    r"《(?:其他|规格书|产品画册|公司介绍|官网页面|官网|报价单|产品表|内部资料|说明书|解决方案|应用案例|图片资料|Blog|Category|Download|Service|Tags)-"
)
_ANON_HASH_BOOK_RE = re.compile(
    r"《(?:(?:其他|规格书|产品画册|公司介绍|官网页面|官网|报价单|产品表|内部资料|说明书|解决方案|应用案例|图片资料)-)?[0-9a-f]{6,10}》",
    re.IGNORECASE,
)
_INTERNAL_AUDIT_NOTE_RE = re.compile(r"禁止直接当成|自有规格|仅作内部|待内部|内部审核|不入库|进知识库|初筛|台账|来源层|整理页")
_GENERIC_ASK_REASONS = {"", "初筛时标记为待客户确认。", "初筛时标记为待客户确认"}


def _is_email_attachment_cus(record: dict[str, Any], routes: dict[str, Any]) -> bool:
    """Detect CUS items originating from email-scraped attachments (附件/...), which usually should be closed internally."""
    for sub in record.get("items", []):
        paths = [str(sub.get("place") or "")]
        item_ids = list(sub.get("related_item_ids") or [])
        if sub.get("item_id"):
            item_ids.append(sub["item_id"])
        for iid in item_ids:
            route = routes.get(iid) or {}
            paths.extend([str(route.get("source_relpath") or ""), str(route.get("path") or "")])
        for raw in paths:
            norm = raw.replace("\\", "/").strip()
            if norm.startswith("附件/") or "/附件/" in norm:
                return True
    return False


def _clean_customer_facing_text(text: str, source_stem: str = "") -> str:
    """Strip internal vault folder prefixes, anonymous hash titles, and jargon from customer-facing text."""
    out = text or ""
    if source_stem:
        out = _ANON_HASH_BOOK_RE.sub(f"《{source_stem}》", out)
    out = _INTERNAL_TITLE_PREFIX_RE.sub("《", out)
    out = out.replace("能否进知识库", "能否对外公开使用").replace("纳入知识库", "对外公开使用")
    return out


def _normalize_public_use_wording(text: str, source_stem: str = "") -> str:
    """Replace channel-specific '上官网/用于官网' wording in customer questions with '公开使用'."""
    out = _clean_customer_facing_text(text or "", source_stem=source_stem)
    for pattern, repl in PUBLIC_USE_REWRITES:
        out = pattern.sub(repl, out)
    return out


def _load_triage_review_items(build: Path, routes: dict[str, Any], config: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Load client_review_items per item_id from each screening package's triage-results.json."""
    pkg_dirs: list[Path] = []
    seen: set[str] = set()

    def add_pkg(raw: Any) -> None:
        if not raw:
            return
        key = str(raw)
        if key not in seen:
            seen.add(key)
            pkg_dirs.append(Path(key))

    for route in routes.values():
        if isinstance(route, dict):
            add_pkg(route.get("package"))
    cp_path = build / "pipeline-checkpoint.json"
    if cp_path.is_file():
        try:
            for pkg in (load_json(cp_path).get("packages") or {}):
                add_pkg(pkg)
        except (OSError, ValueError):
            pass
    for pkg in ((config.get("stage_authorization") or {}).get("packages") or {}):
        add_pkg(pkg)

    by_item: dict[str, list[dict[str, Any]]] = {}
    for pkg in pkg_dirs:
        triage_path = pkg / TRIAGE_NAME
        try:
            if not triage_path.is_file():
                continue
            data = load_json(triage_path)
        except (OSError, ValueError):
            continue
        items = data.get("items", []) if isinstance(data, dict) else data
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not item.get("item_id"):
                continue
            cri = [entry for entry in (item.get("client_review_items") or []) if isinstance(entry, dict)]
            if cri:
                by_item[item["item_id"]] = cri
    return by_item


def _match_triage_review(review_items: list[dict[str, Any]], sub: dict[str, Any]) -> dict[str, Any] | None:
    """Match a CUS sub-item to its screening client_review_items entry (including unmatched fallback keys)."""
    sub_key = (sub.get("key") or "").strip()
    unmatched_m = UNMATCHED_HOLD_RE.match(sub_key)
    if unmatched_m:
        candidates = [part.strip() for part in unmatched_m.group(1).split("；") if part.strip()]
    else:
        candidates = [(sub.get("location") or "整份文件").strip()]
    if not review_items:
        if unmatched_m and candidates:
            return {"summary": "", "question": "", "location": "；".join(candidates), "from_unmatched": True}
        return None
    by_loc = {_norm_loc(c.get("location") or ""): c for c in review_items if c.get("location")}
    matched: list[dict[str, Any]] = []
    for cand in candidates:
        hit = by_loc.get(_norm_loc(cand))
        if hit and hit not in matched:
            matched.append(hit)
    if len(matched) == 1:
        hit = matched[0]
        return {
            "summary": (hit.get("summary") or "").strip(),
            "question": (hit.get("question") or "").strip(),
            "location": (hit.get("location") or "").strip(),
            "from_unmatched": bool(unmatched_m),
        }
    if len(matched) > 1:
        return {
            "summary": "；".join((h.get("summary") or "").strip() for h in matched if (h.get("summary") or "").strip()),
            "question": "\n".join(
                f"- {h.get('location', '')}（{h.get('summary', '')}）：{h.get('question', '')}"
                for h in matched if h.get("question")
            ),
            "location": "；".join((h.get("location") or "").strip() for h in matched if (h.get("location") or "").strip()),
            "from_unmatched": bool(unmatched_m),
        }
    if unmatched_m and candidates:
        return {"summary": "", "question": "", "location": "；".join(candidates), "from_unmatched": True}
    return None


def _clean_excerpt_text(text: str) -> str:
    """Strip raw HTML/table-separator noise and internal placeholder prefixes from customer-facing excerpts."""
    cleaned = re.sub(r"</?(?:u|b|strong|em|i|span|p|sup|sub|br\s*/?)\b[^>]*>", " ", text or "", flags=re.IGNORECASE)
    cleaned = re.sub(r"\|\s*:?-{3,}\s*(?=\|)", "| ", cleaned)
    cleaned = re.sub(r"(?:\|\s*){2,}", "| ", cleaned)
    cleaned = re.sub(r"型号待确认\s*的?", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" |")
    if cleaned in {"图标", "图片", "配图"}:
        return ""
    return cleaned


def _real_evidence_for_cus(item_id: str, location: str, docs_by_item: dict[str, dict[str, Any]],
                           blocks_by_doc: dict[str, list[dict[str, Any]]],
                           pages_by_item: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Pull genuine verbatim excerpt (and website URL/capture date) from blocks.jsonl / website snapshot."""
    result: dict[str, Any] = {}
    page = pages_by_item.get(item_id)
    if page and page.get("url"):
        result["sourceUrl"] = page["url"]
        if page.get("fetched_at"):
            result["capturedAt"] = str(page["fetched_at"])[:10]
    doc = docs_by_item.get(item_id)
    if not doc:
        return result
    doc_blocks = [b for b in blocks_by_doc.get(doc["doc_id"], [])
                  if b.get("status") != "removed" and (b.get("text") or "").strip()]
    if not doc_blocks:
        return result
    loc = (location or "").strip()
    if loc not in WHOLE_DOC_LOCS:
        wanted_groups: set[str] = set()
        for match in PAGE_RANGE_RE.finditer(loc):
            first, last = int(match.group(1)), int(match.group(2) or match.group(1))
            if first <= last and last - first <= 200:
                for pno in range(first, last + 1):
                    wanted_groups.update({f"第 {pno} 页", f"第 {pno} 张幻灯片", f"page {pno}", f"slide {pno}"})
        matched = [
            b for b in doc_blocks
            if b.get("client_hold") == loc
            or (b.get("group") or "") in wanted_groups
            or (b.get("group") or "").casefold() in wanted_groups
            or b.get("group") == loc
            or b.get("locator") == loc
            or loc in (b.get("group") or "")
            or loc in (b.get("locator") or "")
        ]
        non_fig = [b for b in matched if not b.get("figure_description")]
        chosen = (non_fig or matched)[:3]
        if not chosen:
            return result
    else:
        non_fig = [b for b in doc_blocks if not b.get("figure_description")]
        chosen = (non_fig or doc_blocks)[:2]
    multi_groups = len({(b.get("group") or "").strip() for b in chosen if (b.get("group") or "").strip()}) > 1
    parts = []
    for b in chosen:
        txt = _clean_excerpt_text(b.get("text") or "")
        if not txt:
            continue
        grp = (b.get("group") or "").strip()
        parts.append(f"[{grp}] {txt}" if multi_groups and grp else txt)
    excerpt = "\n".join(parts)[:360].strip()
    if excerpt:
        result["excerpt"] = excerpt
    return result


def _extract_page_numbers(location: str) -> tuple[list[int], str]:
    """Parse ordered unique page/slide numbers (up to 20) from a location string."""
    pages: list[int] = []
    seen: set[int] = set()
    for match in PAGE_RANGE_RE.finditer(location or ""):
        first, last = int(match.group(1)), int(match.group(2) or match.group(1))
        if first <= 0 or first > last or last - first > 200:
            continue
        for pno in range(first, last + 1):
            if pno not in seen:
                seen.add(pno)
                pages.append(pno)
                if len(pages) >= 20:
                    break
        if len(pages) >= 20:
            break
    unit = "张幻灯片" if ("幻灯片" in (location or "") or "slide" in (location or "").casefold()) else "页"
    return pages, unit


def _select_image_pages(pages: list[int], max_images: int = 6) -> set[int]:
    """Pick up to max_images evenly spaced pages, always keeping the first and last."""
    if len(pages) <= max_images:
        return set(pages)
    if max_images <= 1:
        return {pages[0]}
    chosen = {pages[round(i * (len(pages) - 1) / (max_images - 1))] for i in range(max_images)}
    chosen.add(pages[0])
    chosen.add(pages[-1])
    return chosen


def _find_existing_page_image(build: Path, vault_dir: Path | None, item_id: str, doc_stem: str, pno: int,
                            extract_status_items: dict[str, Any]) -> Path | None:
    """Locate an already-rendered page image in build caches or vault 页面图."""
    st_info = extract_status_items.get(item_id) if isinstance(extract_status_items, dict) else None
    if isinstance(st_info, dict):
        page_images = st_info.get("page_images") or {}
        if isinstance(page_images, dict):
            for key in (str(pno), f"page {pno}", f"slide {pno}"):
                fname = page_images.get(key)
                if not fname:
                    continue
                for base in [build / "assets", *( [vault_dir / "05_数据与审核/70_构建状态/extracted-assets"] if vault_dir else [] )]:
                    cand = base / fname
                    if cand.is_file():
                        return cand

    if item_id:
        for pc_dir in [build / "page-check/pages", *( [vault_dir / "05_数据与审核/70_构建状态/page-check/pages"] if vault_dir else [] )]:
            if not pc_dir.is_dir():
                continue
            for pat in (f"{item_id}-*-p{pno}.png", f"{item_id}-p{pno}.png"):
                hits = sorted(pc_dir.glob(pat))
                if hits and hits[0].is_file():
                    return hits[0]

    if doc_stem:
        for root_dir in [
            build / "vault/03_正式知识/90_素材/页面图" / doc_stem,
            *( [vault_dir / "03_正式知识/90_素材/页面图" / doc_stem] if vault_dir else [] ),
        ]:
            if not root_dir.is_dir():
                continue
            for prefix in (f"第{pno}页-", f"第{pno}张幻灯片-"):
                hits = [
                    p for p in sorted(root_dir.glob(f"{prefix}*"))
                    if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
                ]
                if hits:
                    return hits[0]
    return None


def _write_compressed_preview(src_image: Path | None, pdf_source: Path | None, pno: int, dest_jpg: Path,
                              max_width: int = 1040, quality: int = 76) -> Path | None:
    """Create a compact JPEG preview from an existing page image or PDF page."""
    try:
        if dest_jpg.is_file() and dest_jpg.stat().st_size > 0:
            return dest_jpg
        if src_image and src_image.is_file():
            dest_jpg.parent.mkdir(parents=True, exist_ok=True)
            try:
                from PIL import Image
                with Image.open(src_image) as im:
                    if im.mode in ("RGBA", "LA", "P"):
                        rgba = im.convert("RGBA")
                        bg = Image.new("RGB", rgba.size, (255, 255, 255))
                        bg.paste(rgba, mask=rgba.split()[-1])
                        rgb = bg
                    elif im.mode != "RGB":
                        rgb = im.convert("RGB")
                    else:
                        rgb = im.copy()
                    if rgb.width > max_width:
                        new_h = max(1, round(rgb.height * (max_width / rgb.width)))
                        rgb = rgb.resize((max_width, new_h), Image.Resampling.LANCZOS)
                    rgb.save(dest_jpg, format="JPEG", quality=quality, optimize=True)
                return dest_jpg
            except ImportError:
                fallback = dest_jpg.with_suffix(src_image.suffix)
                shutil.copy2(src_image, fallback)
                return fallback
        if pdf_source and pdf_source.is_file() and pdf_source.suffix.casefold() == ".pdf":
            import pymupdf
            doc = pymupdf.open(str(pdf_source))
            try:
                if 1 <= pno <= len(doc):
                    page = doc[pno - 1]
                    scale = min(1.8, max_width / max(page.rect.width, 1.0))
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                    dest_jpg.parent.mkdir(parents=True, exist_ok=True)
                    dest_jpg.write_bytes(pix.tobytes("jpeg", jpg_quality=quality))
                    return dest_jpg
            finally:
                doc.close()
    except (OSError, ValueError, RuntimeError, ImportError):
        return None
    return None


def _word_checks(roots, item_id, digest):
    """Prefer completed reviews over pending entries. Never trust paths stored in old JSON."""
    records = {}
    for relative in ("page-check/results.json", "page-check/todo.jsonl"):
        for root in roots:
            path = root / relative
            if not path.is_file():
                continue
            if path.suffix == ".json":
                pairs = load_json(path).items()
            else:
                pairs = ((row.get("key", ""), row) for row in load_jsonl(path))
            for key, row in pairs:
                n = row.get("page")
                if (row.get("source_hash") == digest and row.get("unit") == "image"
                        and key == f"{item_id}|image {n}" and row.get("review_digest")):
                    records.setdefault(n, {**row, "key": key})
    return records


def _verified_doc_picture(images, record, digest):
    """Check the old index first, then find the same bytes if the converter reordered media."""
    from page_check import review_digest_for_image
    n = record["page"]
    for offset in [n-1, *(i for i in range(len(images)) if i != n-1)]:
        if 0 <= offset < len(images):
            member, raw = images[offset]
            actual = review_digest_for_image(record, digest, hashlib.sha256(raw).hexdigest())
            if actual == record["review_digest"]:
                return member, raw
    return None


def _word_evidence(build, vault, target, previews, item_id, route, name, location, attach):
    """Use page-check identifiers, never a DOCX filename suffix or page 1."""
    from kb_common import sha256_file
    numbers = []
    for a, b in re.findall(r"(\d+)(?:\s*[-–—至]\s*(\d+))?", location):
        if int(a) < 1 or not int(a) <= int(b or a) <= int(a)+20:
            return []
        numbers.extend(range(int(a), int(b or a)+1))
    roots = [build] + ([vault / "05_数据与审核/70_构建状态"] if vault else [])
    digest = route.get("source_hash", "")
    rows = []
    images = checks = None
    for n in dict.fromkeys(numbers):
        label = f"图片 {n}"
        row = {"caption": f"{name} · {label}", "location": label, "sourceName": name}
        rows.append(row)
        if not attach or not re.fullmatch(r"[0-9a-fA-F]{16,64}", digest or "") or not re.fullmatch(r"[\w.-]+", item_id):
            continue
        stem = f"{item_id}-{digest[:16]}-i{n}"
        matches = [p for root in roots for p in (root / "page-check/pages").glob(stem+".*")
                   if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".bmp"}]
        if not matches:
            from office import ConversionError, convert_office
            from page_check import word_pictures
            source = route_file(route)
            legacy = Path(name).suffix.lower() == ".doc"
            try:
                if legacy:
                    if checks is None:
                        checks = _word_checks(roots, item_id, digest)
                    if n not in checks:
                        raise ValueError("缺少对应的看图记录，需重新看图")
                if images is None:
                    if not source or not source.is_file() or sha256_file(source) != digest:
                        raise ValueError("原件缺失或版本不符")
                    if source.suffix.lower() != Path(name).suffix.lower():
                        raise ValueError("原件格式与记录不符")
                    if legacy:
                        source = convert_office(source, "docx", build / "converted", digest[:16], 600)
                    images = word_pictures(source)
                if legacy:
                    match = _verified_doc_picture(images, checks[n], digest)
                else:
                    match = images[n-1] if n <= len(images) else None
                if not match:
                    raise ValueError("无法核对原图，需重新看图")
                member, raw = match
                previews.mkdir(parents=True, exist_ok=True)
                path = previews / (stem + Path(member).suffix)
                path.write_bytes(raw)
                matches = [path]
            except (LookupError, ConversionError, OSError, ValueError) as exc:
                print(f"{item_id} {label} 待内部补证：{exc}", file=sys.stderr)
                continue
        if matches:
            # A new verified image must not reuse a stale JPEG from a previous export.
            fingerprint = sha256_file(matches[0])[:16]
            out = _write_compressed_preview(matches[0], None, n, previews / f"{stem}-{fingerprint}-preview.jpg")
            if out:
                row["imagePath"] = out.relative_to(target).as_posix()
    return rows


def _company_card(entry, sources, routes, pages):
    if len(sources) < 2:
        entry["needsEvidence"] = "请从原始证据块重建公司事实，核对同一主体和统计口径"
        return
    shots, paths, options = [], [], []
    for value, refs in sorted(sources.items()):
        options.append({"value": f"fact-{value}", "label": value, "detail": f"采用 {value}"})
        for ref in refs[:3]:
            key = ref["item_id"]
            route = routes.get(key, {})
            name = route.get("display_name") or ref["name"]
            loc = ref["location"]
            cleaned_excerpt = _clean_excerpt_text(ref["excerpt"]) or ref["excerpt"]
            shot = {"caption": f"{value} · {name} · {loc}", "sourceName": name, "location": loc,
                    "excerpt": cleaned_excerpt, "highlights": [value] if value in cleaned_excerpt else []}
            if key in pages and pages[key].get("url"):
                shot["sourceUrl"] = pages[key]["url"]
                if pages[key].get("fetched_at"):
                    shot["capturedAt"] = pages[key]["fetched_at"]
            else:
                path = (route.get("source_relpath") or route.get("path") or "").replace("\\", "/")
                if path and not path.startswith("/") and ":" not in path and ".." not in path.split("/"):
                    paths.append(path)
            shots.append(shot)
    entry.update(sourceName="；".join(dict.fromkeys(x["sourceName"] for x in shots)),
                 sourceLocation="；".join(dict.fromkeys(x["location"] for x in shots)),
                 originalValues=[[sources[v][0]["name"] + " · " + sources[v][0]["location"], v] for v in sorted(sources)], evidence=shots,
                 choices=options+[o for o in entry["choices"] if o["value"] != "confirm"])
    if paths:
        entry["sourcePath"] = "；".join(dict.fromkeys(paths))


def _build_evidence_for_cus(
    build: Path,
    vault_dir: Path | None,
    target_dir: Path,
    preview_dir: Path,
    item_id: str,
    src_name: str,
    src_loc: str,
    route: dict[str, Any],
    docs_by_item: dict[str, dict[str, Any]],
    blocks_by_doc: dict[str, list[dict[str, Any]]],
    pages_by_item: dict[str, dict[str, Any]],
    extract_status_items: dict[str, Any],
    *,
    attach_images: bool,
    render_whole_doc_pdf: bool = False,
    max_images: int = 6,
) -> list[dict[str, Any]]:
    """Build per-page evidence entries with short text excerpts and compressed page previews."""
    if item_id in pages_by_item:
        real_ev = _real_evidence_for_cus(item_id, src_loc, docs_by_item, blocks_by_doc, pages_by_item)
        ev: dict[str, Any] = {"caption": f"{src_name} · {src_loc}", "sourceName": src_name, "location": src_loc}
        if real_ev.get("sourceUrl"):
            ev["sourceUrl"] = real_ev["sourceUrl"]
            if real_ev.get("capturedAt"):
                ev["capturedAt"] = real_ev["capturedAt"]
        if real_ev.get("excerpt"):
            ev["excerpt"] = real_ev["excerpt"]
        return [ev]

    if Path(src_name).suffix.lower() in {".doc", ".docx"} and re.match(r"^(?:图片|内嵌图)\s*\d", src_loc):
        return _word_evidence(build, vault_dir, target_dir, preview_dir, item_id, route, src_name, src_loc, attach_images)
    pages, unit_label = _extract_page_numbers(src_loc)
    doc = docs_by_item.get(item_id)
    doc_blocks = [
        b for b in blocks_by_doc.get(doc["doc_id"], [])
        if b.get("status") != "removed" and (b.get("text") or "").strip()
    ] if doc else []
    doc_stem = Path(src_name).stem or src_name
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", item_id or doc_stem)[:40] or "doc"
    pdf_source: Path | None = None
    cand_pdf = route_file(route)
    if cand_pdf is not None:
        if cand_pdf.is_file() and cand_pdf.suffix.casefold() == ".pdf":
            pdf_source = cand_pdf

    if pages:
        img_pages = _select_image_pages(pages, max_images=max_images) if attach_images else set()
        entries: list[dict[str, Any]] = []
        for pno in pages[:12]:
            labels = {f"第 {pno} 页", f"第 {pno} 张幻灯片", f"page {pno}", f"slide {pno}"}
            p_blocks = [
                b for b in doc_blocks
                if (b.get("group") or "").strip() in labels
                or (b.get("group") or "").strip().casefold() in labels
                or (b.get("locator") or "").strip().casefold() in labels
                or (b.get("locator") or "").strip().casefold().startswith((f"page {pno} ", f"slide {pno} "))
            ]
            non_fig = [b for b in p_blocks if not b.get("figure_description")]
            rel_img: str | None = None
            if pno in img_pages:
                existing = _find_existing_page_image(build, vault_dir, item_id, doc_stem, pno, extract_status_items)
                written = _write_compressed_preview(existing, pdf_source, pno, preview_dir / f"{safe_id}-p{pno}.jpg")
                if written:
                    rel_img = written.relative_to(target_dir).as_posix()
            chosen_blocks = [] if rel_img else (non_fig[:3] if non_fig else p_blocks[:2])
            page_excerpt = "\n".join(
                t for t in (_clean_excerpt_text(b.get("text") or "") for b in chosen_blocks) if t
            )[:220].strip()
            if not page_excerpt and not rel_img:
                continue
            loc_label = f"第 {pno} {unit_label}"
            entry: dict[str, Any] = {
                "caption": f"{src_name} · {loc_label}",
                "sourceName": src_name,
                "location": loc_label,
            }
            if page_excerpt and not rel_img:
                entry["excerpt"] = page_excerpt
            if rel_img:
                entry["imagePath"] = rel_img
                entry["highlighted"] = False
            entries.append(entry)
        if entries:
            return entries
        return [{"caption": f"{src_name} · {src_loc}", "sourceName": src_name, "location": src_loc}]

    real_ev = _real_evidence_for_cus(item_id, src_loc, docs_by_item, blocks_by_doc, pages_by_item)
    ev = {"caption": f"{src_name} · {src_loc}", "sourceName": src_name, "location": src_loc}
    written_img: Path | None = None
    if attach_images:
        existing = _find_existing_page_image(build, vault_dir, item_id, doc_stem, 1, extract_status_items)
        written_img = _write_compressed_preview(
            existing,
            pdf_source if render_whole_doc_pdf else None,
            1,
            preview_dir / f"{safe_id}-p1.jpg",
        )
    if written_img:
        ev["imagePath"] = written_img.relative_to(target_dir).as_posix()
        ev["highlighted"] = False
    elif real_ev.get("excerpt"):
        ev["excerpt"] = real_ev["excerpt"]
    return [ev]


def export_internal_webpage_json(build: Path, output: Path | None = None, vault: Path | None = None) -> Path:
    """Export an internal-review-input.v1 JSON directly consumable by customer-confirmation-webpage --mode internal."""
    state = load_state(build)
    records = records_of(build)
    config = load_json(build / "kb-config.json") if (build / "kb-config.json").is_file() else {}
    decisions_doc = load_json(build / "review-decisions.json") if (build / "review-decisions.json").is_file() else {}
    cited = cited_places(build)
    project_id = config.get("project_id", "P-000")
    docs_by_item, docs_by_title, blocks_by_doc, _ = _load_blocks_and_docs(build)
    docs_by_id = {d["doc_id"]: d for d in (*docs_by_item.values(), *docs_by_title.values()) if d.get("doc_id")}
    routes_map = load_json(build / "routes.json") if (build / "routes.json").is_file() else {}
    published_map = load_json(build / "published.json") if (build / "published.json").is_file() else {}
    clean_root = build.parent / "02_净化原文"

    issues: list[dict[str, Any]] = []
    risk_retained: list[dict[str, Any]] = []
    auto_resolved: list[dict[str, Any]] = []

    for rule_ver, words in sorted((decisions_doc.get("allow_rules") or {}).items()):
        if words:
            auto_resolved.append({
                "id": f"AUTO-{rule_ver}",
                "ledger": "TERM",
                "title": f"{len(words)} 个普通词按版本化词典自动放行",
                "ruleVersion": rule_ver,
                "evidenceCount": len(words),
                "reason": "精确命中纯普通词典，排除品牌、平台、认证、标准、检测机构和 IP 名。",
                "members": list(words[:100]),
            })

    for ledger in ("ANM", "MAT"):
        for record in sorted(records.get(ledger, []), key=lambda r: r["id"]):
            item = state["items"].get(record["id"], {})
            status = item.get("status", "action_needed")
            if status not in {"risk_retained", "action_needed"}:
                continue
            # Older builds cached truncated member text, but kept the full evidence in the ledger details.
            full_pairs = members_of(record)
            full_text = dict(full_pairs)
            raw_members = record.get("members") or [{"key": k, "text": t, "status": "open"} for k, t in full_pairs]
            members = [
                {**member, "text": full_text.get(member["key"], member["text"])}
                for member in raw_members
            ]
            if status == "risk_retained":
                risk_retained.append({
                    "id": record["id"],
                    "ledger": ledger,
                    "title": record["row"][0],
                    "evidenceCount": record.get("total", len(members) or 1),
                    "reason": "已归入风险保留（不计入待办），内容仍带 ⚠ 提示。",
                    "members": [format_webpage_member(m["text"]) for m in members],
                })
                continue
            advice, rec_action = RECOMMEND.get(record["key"]) or RECOMMEND.get(kind_of(record), ("看详情后决定：关闭、风险保留或转客户", None))
            open_members = [m for m in members if m["status"] not in DONE_MEMBER]
            open_members.sort(key=lambda m: not any(place in m["text"] for place in cited))
            rec_choice = {"closed": "close", "risk_retained": "risk_retained"}.get(rec_action or "", "")
            if record["key"] == "pending_review":
                choices = [
                    {"value": "approve_doc", "label": "完全能用（通过批准，直接生效）", "detail": "确认原文无竞品/促销/内部备注，写入 approve_docs 直接生效", "targetStatus": "closed"},
                    {"value": "drop_blocks", "label": "删掉可疑段后能用", "detail": "删除可疑段落（不填则自动删命中块）后批准其余正文", "targetStatus": "closed", "correctionField": "drop_blocks"},
                    {"value": "to_cus", "label": "问客户（转客户确认 / CUS）", "detail": "拿不准归属或授权时转给客户确认", "targetStatus": "escalated_cus", "correctionField": "cus_question"},
                    {"value": "drop_doc", "label": "完全不用（移出知识库）", "detail": "整份资料不纳入知识库，写入 d_drop", "targetStatus": "closed"},
                ]
                extra_fields = [
                    {"key": "drop_blocks", "label": "要删除的块编号（选“删掉可疑段后能用”时可选填，留空则删命中块）", "placeholder": "多个块编号用逗号分隔"},
                    {"key": "cus_question", "label": "想问客户的要点（写大意即可，留空用默认问法；出客户确认页前会由 AI 润色成正式话术）", "placeholder": "例如：问一下是不是自有/授权资料、能否公开使用（留空自动生成）"},
                ]
            else:
                choices = [
                    {"value": "close", "label": "确认已处理并关闭", "detail": "完成核对或整组保留结论后关闭待办", "targetStatus": "closed"},
                    {"value": "risk_retained", "label": "归入风险保留（带 ⚠ 退出待办）", "detail": "内容继续使用并保留 ⚠，不再计入待办", "targetStatus": "risk_retained"},
                    {"value": "to_cus", "label": "转客户确认（进待汇总 CUS）", "detail": "原件存疑或需客户授权时填写客户问法", "targetStatus": "escalated_cus", "correctionField": "cus_question"},
                    {"value": "keep", "label": "暂留待内部处理", "detail": "本轮暂不结案，保留在待办列表", "targetStatus": "action_needed"},
                ]
                extra_fields = [{"key": "cus_question", "label": "想问客户的要点（写大意即可；出客户确认页前会由 AI 润色成正式话术）", "placeholder": "写一句想核实的要点即可，Agent 导出客户确认页前会润色成客户版话术"}]
            is_removal_check = record["key"] == "heavy_removal" or kind_of(record) in {"heavy_removal", "removal"}
            formatted_members = []
            from kb_common import d_content_hits
            guard_terms = load_json(build / "guard-terms.json") if (build / "guard-terms.json").is_file() else {}
            for m in open_members:
                entry_m: dict[str, Any] = {
                    "memberId": m["key"],
                    **format_webpage_member(m["text"], any(p in m["text"] for p in cited)),
                    "selected": True,
                }
                if is_removal_check:
                    entry_m.update(_removal_evidence_for_member(entry_m["label"], docs_by_title, blocks_by_doc))
                elif record["key"] == "pending_review":
                    dm = re.search(r"`(DOC-[A-Za-z0-9_-]+)`", m["text"])
                    if dm and dm.group(1) in blocks_by_doc:
                        excerpts = []
                        for blk in blocks_by_doc[dm.group(1)]:
                            blk_hits = d_content_hits([blk], guard_terms)
                            if blk_hits:
                                btxt = str(blk.get("text") or "")
                                excerpts.append(f"[{blk.get('block_id', '')}｜{blk_hits[0]}] {btxt[:160]}")
                            if len(excerpts) >= 3:
                                break
                        if excerpts:
                            entry_m["detail"] = (entry_m.get("detail") + " ｜ " if entry_m.get("detail") else "") + "可疑段原文：" + " / ".join(excerpts)
                # Attach direct original-file and cleaned-md paths/URIs so reviewers can inspect the file in one click.
                doc_match = re.search(r"`(DOC-[A-Za-z0-9_-]+)`", m["text"])
                doc_obj = docs_by_id.get(doc_match.group(1)) if doc_match else docs_by_title.get(entry_m["label"].lstrip("★ ").strip())
                item_match = re.search(r"资料编号\s*`([^`]+)`", m["text"])
                item_id = (doc_obj or {}).get("item_id") or (item_match.group(1) if item_match else "")
                if item_id and isinstance(routes_map.get(item_id), dict):
                    src_file = route_file(routes_map[item_id])
                    if src_file is not None:
                        entry_m["sourcePath"] = str(src_file)
                        try:
                            entry_m["sourceUrl"] = src_file.as_uri()
                        except ValueError:
                            pass
                doc_id_for_clean = (doc_obj or {}).get("doc_id") or (doc_match.group(1) if doc_match else "")
                if doc_id_for_clean and isinstance(published_map.get(doc_id_for_clean), str):
                    rel_clean = published_map[doc_id_for_clean]
                    clean_candidates = [*( [vault / "02_源资料/10_净化原文" / rel_clean] if vault else [] ), clean_root / rel_clean]
                    clean_file = next((c for c in clean_candidates if c.is_file()), None)
                    if clean_file is not None:
                        entry_m["cleanPath"] = str(clean_file)
                        try:
                            entry_m["cleanUrl"] = clean_file.as_uri()
                        except ValueError:
                            pass
                formatted_members.append(entry_m)
            if record["key"] == "pending_review" and len(formatted_members) > 1:
                # Multiple pending_review documents often need different decisions (e.g., approve one, drop another):
                # emit one independent decision card per document so each gets its own 4-way choice.
                for idx_m, entry_m in enumerate(formatted_members, 1):
                    short_title = entry_m["label"].split("（", 1)[0].lstrip("★ ").strip() or record["row"][0]
                    sub_issue: dict[str, Any] = {
                        "id": f"{record['id']}__{entry_m['memberId']}",
                        "rootKey": record["key"],
                        "ledger": ledger,
                        "category": kind_of(record),
                        "product": f"{ledger} · 第 {idx_m}/{len(formatted_members)} 份",
                        "title": f"待审资料：{short_title}",
                        "question": advice,
                        "evidenceCount": 1,
                        "owner": record["row"][3] if len(record["row"]) > 3 else "知识库专员",
                        "originalValues": [["来源台账", record["id"]], ["根因键", record["key"]]],
                        "members": [entry_m],
                        "fields": extra_fields,
                        "choices": choices,
                    }
                    if rec_choice:
                        sub_issue["recommendedAction"] = rec_choice
                        sub_issue["recommendedReason"] = advice
                    issues.append(sub_issue)
            else:
                issue_entry: dict[str, Any] = {
                    "id": record["id"],
                    "rootKey": record["key"],
                    "ledger": ledger,
                    "category": kind_of(record),
                    "product": ledger,
                    "title": record["row"][0],
                    "question": advice,
                    "evidenceCount": len(open_members) or 1,
                    "owner": record["row"][3] if len(record["row"]) > 3 else "知识库专员",
                    "originalValues": [["剩余证据", f"{len(open_members)} / {record.get('total', len(open_members))}"], ["根因键", record["key"]]],
                    "members": formatted_members,
                    "fields": extra_fields,
                    "choices": choices,
                }
                if rec_choice:
                    issue_entry["recommendedAction"] = rec_choice
                    issue_entry["recommendedReason"] = advice
                issues.append(issue_entry)

    cus_items = []
    draft_groups = exported_groups = sent_groups = 0
    for record in sorted(records.get("CUS", []), key=lambda r: r["id"]):
        st = state["items"].get(record["id"], {}).get("status", "draft")
        if st == "closed":
            continue
        if st == "draft":
            draft_groups += 1
        elif st == "exported":
            exported_groups += 1
        elif st == "sent":
            sent_groups += 1
        cus_items.append({
            "id": record["id"],
            "title": record["row"][0],
            "status": CUSTOMER.get(st, st),
            "batchId": state["items"].get(record["id"], {}).get("batch", ""),
            "kind": "授权许可" if is_permission_record(record) else "事实参数",
            "evidenceCount": len(record.get("items", [])) or 1,
        })

    ckpt = load_json(build / "verify-checkpoint.json") if (build / "verify-checkpoint.json").is_file() else {}
    build_id = str(ckpt.get("build_id") or "")
    published_at = str(ckpt.get("verified_at") or "")
    payload = {
        "schema": "internal-review-input.v1",
        "mode": "internal",
        "projectId": project_id,
        "revision": f"{date.today():%Y%m%d}-{len(state.get('history', [])) + 1}",
        "company": config.get("company", ""),
        "createdAt": today(),
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "buildId": build_id,
        "publishedAt": published_at,
        "title": f"{project_id} 内部待办决策页",
        "autoResolved": auto_resolved,
        "riskRetained": risk_retained,
        "cusSummary": {
            "draftGroups": draft_groups,
            "exportedGroups": exported_groups,
            "sentGroups": sent_groups,
            "totalGroups": len(cus_items),
            "items": cus_items,
        },
        "issues": issues,
    }
    target = output or (build / INTERNAL_WEBPAGE_JSON)
    write_json(target, payload)
    return target


def _permission_list_group(record_key: str, permission_scope: str = "") -> dict[str, str] | None:
    if record_key == "website_cases":
        return {"id": "perm-website-cases", "title": "官网案例页授权清单",
                "description": "请确认以下官网案例页的文字和配图能否公开使用"}
    if record_key.startswith("media:"):
        return {"id": "perm-media", "title": "图片与视频素材授权清单",
                "description": "请确认以下图片/视频素材能否公开使用"}
    if record_key.startswith("pending:") or permission_scope == "whole_file":
        return {"id": "perm-docs", "title": "资料文件授权清单",
                "description": "请确认以下文档资料能否公开使用"}
    return None


def export_customer_webpage_json(build: Path, batch: str, chosen_ids: list[str], output: Path | None = None) -> Path:
    """Export a customer-review-input.v1 draft JSON for customer-confirmation-webpage --mode customer."""
    state = load_state(build)
    records = records_of(build)
    routes = load_json(build / "routes.json") if (build / "routes.json").is_file() else {}
    config = load_json(build / "kb-config.json") if (build / "kb-config.json").is_file() else {}
    docs_by_item, _, blocks_by_doc, pages_by_item = _load_blocks_and_docs(build)
    triage_items = _load_triage_review_items(build, routes, config)
    extract_status = load_json(build / "package-text/extract-status.json") if (build / "package-text/extract-status.json").is_file() else {}
    extract_status_items = extract_status.get("items", {}) if isinstance(extract_status, dict) else {}
    run_info = load_json(build / "run-info.json") if (build / "run-info.json").is_file() else {}
    raw_vault = run_info.get("vault") if isinstance(run_info, dict) else None
    vault_dir = Path(raw_vault) if raw_vault and Path(raw_vault).is_dir() else None
    target = output or (build / f"customer-review-input-{batch}.json")
    preview_dir = target.parent / f"{target.stem}-evidence"
    project_id = config.get("project_id", "P-000")
    friendly = bool((config.get("client_confirmation") or {}).get("friendly"))
    issues: list[dict[str, Any]] = []
    page_auth_buckets: dict[str, list[tuple[dict[str, Any], str, bool]]] = {}
    chosen_set = set(chosen_ids)
    for record in sorted(records.get("CUS", []), key=lambda r: r["id"]):
        if record["id"] not in chosen_set:
            continue
        # An older batch must not pick up a group that has since moved to a different batch.
        item_state = state["items"].get(record["id"], {})
        if item_state.get("status") in {"closed", "risk_retained", "answered"}:
            continue
        if item_state.get("batch") and item_state["batch"] != batch:
            continue
        record.setdefault("kind", "CUS")
        _apply_question_overrides(record, state.get("question_overrides") or {})
        is_perm = is_permission_record(record)
        is_pending_doc = record["key"].startswith("pending:")
        is_cert = (not is_perm) and bool(re.search(r"证书|认证|资质|检测报告|测试型号", f"{record['row'][0]} {record['key']}"))
        for idx, sub in enumerate(record.get("items", []), start=1):
            if item_state.get("members", {}).get(sub["sub_id"], {}).get("status") in DONE_MEMBER:
                continue
            if _internal_source(sub, routes):
                continue
            item_id = (sub.get("item_id") or "").split(",")[0]
            if not item_id and len(sub.get("related_item_ids") or []) == 1:
                item_id = sub["related_item_ids"][0]
            route = routes.get(item_id, {})
            src_name = sub.get("name") or route.get("display_name") or docs_by_item.get(item_id, {}).get("original_name") or ""
            triage_match = _match_triage_review(triage_items.get(item_id, []), sub) if is_pending_doc else None
            raw_loc = (sub.get("location") or "").strip()
            if not raw_loc and triage_match and triage_match.get("location") and triage_match["location"] not in WHOLE_DOC_LOCS:
                src_loc = triage_match["location"]
            else:
                src_loc = raw_loc or "整份文件"
            sub_question = (sub.get("question") or "").strip()
            ask_reason = str(route.get("ask_reason") or "").strip()
            has_route_ask_reason = is_pending_doc and ask_reason not in _GENERIC_ASK_REASONS
            has_custom_question = bool(sub_question) and not GENERIC_PERM_QUESTION_RE.match(sub_question)
            has_triage_question = bool(triage_match and triage_match.get("question"))
            is_specific_pending = is_pending_doc and (
                has_triage_question or has_custom_question or src_loc not in WHOLE_DOC_LOCS
            )
            permission_scope = sub.get("permission_scope", "")
            entry_list_group = _permission_list_group(record["key"], permission_scope) if is_perm and not is_specific_pending else None
            raw_rel = ((sub.get("place") if permission_scope == "whole_file" else "")
                       or route.get("source_relpath") or route.get("path") or "")
            raw_rel = (raw_rel or "").replace("\\", "/")
            if raw_rel.startswith("/"):
                raw_rel = ""
            source_path = raw_rel if raw_rel and not re.match(r"^[A-Za-z]:", raw_rel) and ".." not in raw_rel.split("/") else None
            answer_id = sub.get("client_id", sub["sub_id"])
            card_id = record["id"] if len(record.get("items", [])) == 1 else f"{record['id']}-{idx}"
            evidence = _build_evidence_for_cus(
                build,
                vault_dir,
                target.parent,
                preview_dir,
                item_id,
                src_name,
                src_loc,
                route,
                docs_by_item,
                blocks_by_doc,
                pages_by_item,
                extract_status_items,
                attach_images=(entry_list_group is None or bool(re.search("照片|图片|配图", sub_question))),
                render_whole_doc_pdf=bool(is_specific_pending or is_cert),
            )
            doc_stem = Path(src_name).stem or src_name
            card_title = _clean_customer_facing_text(
                sub_question if record["key"] == "pairing" else record["row"][0],
                source_stem=doc_stem,
            )
            if has_route_ask_reason and not has_custom_question and not has_triage_question:
                card_question = _normalize_public_use_wording(ask_reason, source_stem=doc_stem)
            else:
                card_question = _normalize_public_use_wording(sub["question"], source_stem=doc_stem)
            if is_perm and not is_specific_pending and _INTERNAL_AUDIT_NOTE_RE.search(card_question):
                label = f"《{doc_stem}》" if doc_stem else "该份资料"
                card_question = f"请确认{label}是否属于贵司可对外公开引用的资料；如仅部分可用，请说明可用范围或脱敏要求。"
            card_kind = "usage" if is_perm else "fact"
            card_product = "资料授权" if is_perm else "参数与事实核对"
            if is_specific_pending:
                card_title = (
                    triage_match["summary"]
                    if triage_match and triage_match.get("summary")
                    else f"{doc_stem}（{src_loc}）"
                )
                if not has_custom_question and has_triage_question and triage_match:
                    card_question = _normalize_public_use_wording(triage_match["question"])
                card_kind = "fact"
                card_product = doc_stem
                choices = [
                    {"value": "whole", "label": "按原件口径可以直接使用", "detail": "该处内容与数据准确，可用于知识库与对外展示", "csvAnswer": "保留"},
                    {"value": "revise", "label": "需要限定范围或补充正确口径", "detail": "请在下方写明正确数值、依据来源或允许公开的范围", "requiresCorrection": True, "csvAnswer": ""},
                    {"value": "exclude", "label": "这部分暂不使用", "detail": "对外内容与知识库暂不引用这部分", "csvAnswer": "不用"},
                    {"value": "pending", "label": "还需内部核实", "detail": "暂不确定，稍后答复", "csvAnswer": ""},
                ]
                fields = [{"key": "correct_value", "label": "正确口径 / 允许使用的范围或限制", "placeholder": "请写明正确数值、依据来源、适用型号或限制条件"}]
                purpose = f"确认《{doc_stem}》{src_loc}中对外可引用的口径与使用范围"
                expected_answer = "请确认按原件口径可用、填写补充说明/限定范围，或选择暂不使用"
            elif is_perm:
                scoped = sub.get("answer_type") == "text"
                choices = [
                    {"value": "whole", "label": "可以公开使用", "detail": "可以公开使用题目列明的内容" if scoped else "整份资料可以公开使用"},
                    {"value": "partial", "label": "仅部分可用", "detail": "请填写允许使用的范围或限制", "requiresCorrection": True},
                    {"value": "exclude", "label": "不使用", "detail": "本次不对外使用题目列明的内容" if scoped else "整份排除，不对外引用"},
                    {"value": "pending", "label": "稍后确认", "detail": "暂不确定，稍后答复"},
                ]
                if not scoped:
                    choices[0]["csvAnswer"] = "保留"
                    choices[1]["csvAnswer"] = ""
                    choices[2]["csvAnswer"] = "不用"
                    choices[3]["csvAnswer"] = ""
                fields = [{"key": "scope", "label": "允许使用的范围或限制", "placeholder": "请注明可用页码、章节或限制条件"}]
                purpose = "确认该资料/素材是否可以公开使用"
                expected_answer = "请选择“可以公开使用”“仅部分可用（注明范围）”或“不使用”"
            elif is_cert:
                choices = [
                    {"value": "confirm", "label": "可以用这句话", "detail": "按拟用对外表述发布"},
                    {"value": "revise", "label": "请按我提供的说法写", "detail": "请填写您希望对外展示的说法或适用型号", "requiresCorrection": True},
                    {"value": "exclude", "label": "这次先不提", "detail": "暂不公开引用该项"},
                    {"value": "pending", "label": "稍后回复", "detail": "还需内部核实，稍后答复"},
                ]
                fields = [{"key": "correct_value", "label": "您希望对外展示的说法", "placeholder": "请写明准确的对外表述或适用型号"}]
                purpose = "确认资质/检测信息的对外表述与适用范围"
                expected_answer = "请确认拟用说法是否合适，或直接给出您希望对外展示的表述"
            else:
                choices = [
                    {"value": "confirm", "label": "确认以原件为准", "detail": "原件数值或说法正确，可对外引用"},
                    {"value": "revise", "label": "按我填写的内容修改", "detail": "请填写正确数值、单位或说法", "requiresCorrection": True},
                    {"value": "exclude", "label": "暂不使用此内容", "detail": "对外资料暂不采用"},
                    {"value": "pending", "label": "还需内部确认", "detail": "暂不确定，稍后答复"},
                ]
                fields = [{"key": "correct_value", "label": "正确数值 / 说明", "placeholder": "请写明正确数值、单位或适用型号"}]
                purpose = "确认产品/公司参数与事实的对外口径"
                expected_answer = "请确认以原件为准、填写正确数值/单位，或选择暂不使用"
            entry: dict[str, Any] = {
                "id": card_id,
                "cusId": record["id"],
                "answerId": answer_id,
                "kind": card_kind,
                "product": card_product,
                "title": card_title,
                "question": card_question,
                "ledgerQuestion": sub["question"],
                "purpose": purpose,
                "expectedAnswer": expected_answer,
                "originalValues": sub.get("original_values", []),
                "csvCategory": PERMISSION_CATEGORY if is_perm else FACT_CATEGORY,
                "sourceName": src_name,
                "sourceLocation": src_loc,
                "fields": fields,
                "choices": choices,
                "evidence": evidence,
            }
            if len(sub.get("related_item_ids") or []) > 1:
                combined = []
                paths = []
                for key in sub["related_item_ids"]:
                    other = routes.get(key, {})
                    other_name = other.get("display_name") or docs_by_item.get(key, {}).get("original_name") or ""
                    location = (sub.get("source_locations") or {}).get(key) or src_loc
                    combined.extend(_build_evidence_for_cus(
                        build, vault_dir, target.parent, preview_dir, key, other_name, location, other,
                        docs_by_item, blocks_by_doc, pages_by_item, extract_status_items,
                        attach_images=True, render_whole_doc_pdf=False))
                    path = (other.get("source_relpath") or other.get("path") or "").replace("\\", "/")
                    if path and not path.startswith("/") and ":" not in path and ".." not in path.split("/"):
                        paths.append(path)
                entry["evidence"] = combined
                source_path = "；".join(dict.fromkeys(paths))
            if record["key"].startswith("company:"):
                sources = sub.get("fact_sources")
                if not sources:
                    from governance import company_facts
                    recovered = {}
                    company_facts([x for rows in blocks_by_doc.values() for x in rows],
                                  {d["doc_id"]: d for d in docs_by_item.values()}, recovered)
                    sources = recovered.get(record["key"].split(":", 1)[1], {})
                    if any(v not in card_question for v in sources) or set(re.findall(r"\d+\+?", card_question)) != set(sources):
                        sources = {}
                _company_card(entry, sources, routes, pages_by_item)
            if entry_list_group:
                entry["listGroup"] = entry_list_group
            if source_path and not any(ev.get("sourceUrl") for ev in evidence):
                entry["sourcePath"] = source_path
            if (
                entry_list_group is None
                and not is_cert
                and src_loc not in WHOLE_DOC_LOCS
                and _is_pure_public_auth_question(card_question, sub.get("original_values"))
            ):
                doc_key = item_id or src_name
                page_auth_buckets.setdefault(doc_key, []).append((entry, doc_stem, sub.get("answer_type") == "text"))
            issues.append(entry)
    for doc_key, bucket in page_auth_buckets.items():
        if len(bucket) < PAGE_AUTH_LISTGROUP_MIN:
            continue
        doc_stem = bucket[0][1]
        digest = hashlib.sha1(doc_key.encode("utf-8")).hexdigest()[:8]
        safe_ascii = re.sub(r"[^A-Za-z0-9._-]+", "-", doc_key).strip("-")[:24]
        group_id = f"perm-pages-{safe_ascii}-{digest}" if safe_ascii else f"perm-pages-{digest}"
        group_obj = {
            "id": group_id,
            "title": f"《{doc_stem}》分项公开授权清单",
            "description": f"以下为《{doc_stem}》中同类分项公开使用授权，可先统一填写空白项，再逐条展开「查看原件」核对并修改例外；每条均保留独立编号。",
        }
        for entry, _, scoped in bucket:
            entry["listGroup"] = group_obj
            entry["kind"] = "usage"
            entry["csvCategory"] = PERMISSION_CATEGORY
            choices = [
                {"value": "whole", "label": "可以公开使用", "detail": "可以公开使用该页/该项内容"},
                {"value": "partial", "label": "仅部分可用", "detail": "请填写允许使用的范围或限制", "requiresCorrection": True},
                {"value": "exclude", "label": "不使用", "detail": "暂不对外使用该页/该项内容"},
                {"value": "pending", "label": "稍后确认", "detail": "暂不确定，稍后答复"},
            ]
            if not scoped:
                choices[0]["csvAnswer"] = "保留"
                choices[1]["csvAnswer"] = ""
                choices[2]["csvAnswer"] = "不用"
                choices[3]["csvAnswer"] = ""
            entry["choices"] = choices
            entry["fields"] = [{"key": "scope", "label": "允许使用的范围或限制", "placeholder": "请注明可用页码、章节或限制条件"}]
            entry["purpose"] = "确认该资料/素材是否可以公开使用"
            entry["expectedAnswer"] = "请选择“可以公开使用”“仅部分可用（注明范围）”或“不使用”"
    # Only explicit renewal requests with evidence qualify. Keep independent answers.
    for q in issues:
        if (q["kind"] == "fact" and re.search("证书|认证", q["question"])
                and re.search("续证|续期|换证|新版证书", q["question"])
                and not re.search("主体|不一致|适用型号|冲突", q["question"])
                and re.search(r"20\d\d", str(q["originalValues"]))):
            q.update(certificateRenewal=True, choices=[
                {"value": "renewed", "label": "已换证", "detail": "请随回复附上新版证书"},
                {"value": "hold", "label": "尚未换证，暂不引用", "detail": "不再引用旧证书"},
                {"value": "pending", "label": "稍后确认", "detail": "待核实后补充"}],
                fields=[], purpose="更新证书状态", expectedAnswer="选择续证状态，已换证请附新版")
    batch_meta = state["cus_batches"].get(batch)
    payload = {
        "schema": "customer-review-input.v1",
        "projectId": project_id,
        "revision": batch,
        "reviewStage": "draft",
        "replaces": batch_meta.get("replaces", []) if isinstance(batch_meta, dict) else [],
        "company": config.get("company") or project_id,
        "createdAt": today(),
        "title": f"{config.get('company') or project_id} 资料确认（{batch}）",
        "exportPrefix": f"{project_id}-{batch}",
        "csv": {
            "headers": ["类别", "编号", "要确认的问题", "原文件名", "在文件里的位置" if friendly else "在初筛包里的位置", "回答（保留 / 不用 / 文字）"],
            "columns": ["csvCategory", "answerId", "question", "sourceName", "sourceLocation", "answerText"],
        },
        "issues": issues,
    }
    write_json(target, payload)
    return target


def migrate(build: Path, vault: Path) -> dict[str, Any]:
    """Migrate an existing vault's ledgers and review-decisions into governance-state.v2 idempotently."""
    synced = sync(build, vault)
    state = load_state(build)
    state["schema"] = STATE_SCHEMA
    decisions_path = build / "review-decisions.json"
    migrated_rules = 0
    if decisions_path.is_file():
        decisions = load_json(decisions_path)
        scoped = decisions.setdefault("scoped_allow_terms", [])
        existing = {(e.get("term", "").casefold(), e.get("scope")) for e in scoped}
        for term in decisions.get("allow_terms", []):
            if (term.casefold(), "project") not in existing:
                scoped.append({"term": term, "scope": "project", "rule_version": "migrated", "at": today()})
                existing.add((term.casefold(), "project"))
                migrated_rules += 1
        if migrated_rules:
            write_json(decisions_path, decisions)
    save_state(build, state)
    return {"schema": STATE_SCHEMA, "synced_from_ledgers": synced["taken"], "migrated_allow_rules": migrated_rules}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Decisions over the CUS / MAT / ANM ledgers.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("sync", "auto", "apply-terms", "review", "collect", "undo", "allow-term", "flag-value",
                 "cus-export", "cus-sent", "sync-review", "migrate"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True, help="Run folder")
        if name in {"sync", "flag-value", "migrate"}:
            p.add_argument("--vault", required=name in {"sync", "migrate"})
        if name == "apply-terms":
            p.add_argument("--decisions", required=True, help="JSON: {\"allow\": [...], \"deny\": [...], \"risk_retained\": [...], \"human\": [...]}")
        if name == "review":
            p.add_argument("--webpage-json", nargs="?", const="__DEFAULT__", default=None,
                           help="Also export internal-review-input.v1 JSON for customer-confirmation-webpage --mode internal")
            p.add_argument("--vault", help="Optional vault path so clean-text links point to the shared vault copy")
        if name == "collect":
            p.add_argument("--decisions", required=True, help="JSON: {\"decisions\": [{\"id\", \"action\", …}]} or governance-decisions.v1")
            p.add_argument("--dry-run", action="store_true", help="Preview changes without modifying state or ledgers")
            p.add_argument("--vault", help="Optional vault path to also archive the decisions JSON into 10_确认网页与反馈/内部决策")
        if name == "undo":
            p.add_argument("--batch", default="", help="Batch ID to revert; defaults to latest batch")
        if name == "allow-term":
            p.add_argument("--term", required=True, help="Term to allow")
            p.add_argument("--scope", default="project", help="project | industry:<name> | doc:<doc_id>")
            p.add_argument("--rule-version", default="manual")
        if name == "flag-value":
            group = p.add_mutually_exclusive_group(required=True)
            group.add_argument("--value")
            group.add_argument("--values", help="同一问题的多个待核值，逗号分隔")
            for field in ("page", "section", "question"):
                p.add_argument(f"--{field}", required=True)
            p.add_argument("--row", default="")
            p.add_argument("--column", default="")
        if name == "cus-export":
            p.add_argument("--items", default="", help="Comma separated new CUS IDs to append to unsent batches; default all drafts")
            p.add_argument("--batch", default="", help="Re-export webpage JSON for an existing exported batch without creating a new batch")
            p.add_argument("--webpage-json", action="store_true",
                           help="Also export customer-review-input.v1 draft JSON for customer-confirmation-webpage --mode customer")
        if name == "cus-sent":
            p.add_argument("--batch", required=True)
        if name == "sync-review":
            p.add_argument("--questions", default="", help="Revised customer-review-input.v1 JSON path")
            p.add_argument("--withdrawals", default="", help="Optional withdrawals JSON: {\"decisions\": [{\"id\", \"action\", \"note\"}]}")
            p.add_argument("--dry-run", action="store_true", help="Preview changes without modifying state, ledgers, or CSVs")
    args = parser.parse_args(argv)
    if not run_lock(Path(args.out).resolve(), f"governance {args.command}"):
        return 3
    build = build_of(args.out)
    if args.command == "sync":
        result: Any = sync(build, Path(args.vault).resolve())
    elif args.command == "auto":
        result = auto(build)
    elif args.command == "apply-terms":
        result = apply_terms(build, load_json(Path(args.decisions)))
    elif args.command == "review":
        result = {"review": str(review(build)), "template": str(build / "governance-decisions-template.json")}
        if args.webpage_json:
            target = None if args.webpage_json == "__DEFAULT__" else Path(args.webpage_json).resolve()
            vault_arg = Path(args.vault).resolve() if getattr(args, "vault", None) else None
            result["webpage_json"] = str(export_internal_webpage_json(build, target, vault=vault_arg))
    elif args.command == "collect":
        decisions_path = Path(args.decisions).resolve()
        data = load_json(decisions_path)
        result = collect(build, data, dry_run=args.dry_run)
        if not args.dry_run and decisions_path.suffix.casefold() == ".json":
            from apply_answers import archive_feedback_file
            archived_decisions: dict[str, Any] = {}
            archive_warnings: list[str] = []
            try:
                staged = archive_feedback_file(decisions_path, build / "internal-decisions-archive")
                if staged:
                    archived_decisions["staged"] = staged
            except Exception as exc:  # noqa: BLE001 - archive failure must not abort after collect
                archive_warnings.append(f"本地归档决策文件失败（已忽略）：{exc}")
            if args.vault:
                try:
                    vault_archived = archive_feedback_file(
                        decisions_path, Path(args.vault).resolve() / "05_数据与审核/10_确认网页与反馈/内部决策"
                    )
                    if vault_archived:
                        archived_decisions["vault"] = vault_archived
                except Exception as exc:  # noqa: BLE001 - archive failure must not abort after collect
                    archive_warnings.append(f"共享库归档决策文件失败（已忽略）：{exc}")
            if archived_decisions:
                result["archived_decisions"] = archived_decisions
            if archive_warnings:
                result["archive_warnings"] = archive_warnings
    elif args.command == "undo":
        result = undo(build, args.batch or None)
    elif args.command == "allow-term":
        result = allow_term(build, args.term, args.scope, args.rule_version)
    elif args.command == "flag-value":
        result = flag_value(build, args.page, args.section, args.values if args.values is not None else args.value, args.question, args.row, args.column,
                            Path(args.vault).resolve() if args.vault else None, multiple=args.values is not None)
    elif args.command == "cus-export":
        _require_not_express(build, "cus-export")
        if args.batch:
            state = load_state(build)
            if args.batch not in state["cus_batches"]:
                raise SystemExit(f"没有批次 {args.batch}")
            if state["cus_batches"][args.batch].get("status") == "superseded":
                raise SystemExit("旧批次已合并，请使用最新批次")
            chosen = state["cus_batches"][args.batch]["items"]
            result = {"batch": args.batch, "reexported": len(chosen),
                      "file": str(build / state["cus_batches"][args.batch].get("file", ""))}
            if args.webpage_json:
                result["webpage_json"] = str(export_customer_webpage_json(build, args.batch, chosen))
        else:
            result = cus_export(build, [i.strip() for i in args.items.split(",") if i.strip()] or None)
            if args.webpage_json and not args.items and not result.get("batch") and not result.get("internalOnly"):
                # A retry after a successful merge must not mint another batch.
                pending = _unsent_batches(load_state(build))
                if len(pending) == 1:
                    result.update(batch=next(iter(pending)), reexported=len(next(iter(pending.values()))),
                                  next="沿用现有未发送批次，请逐题复核后再交付")
            if args.webpage_json and result.get("batch"):
                chosen = load_state(build)["cus_batches"][result["batch"]]["items"]
                result["webpage_json"] = str(export_customer_webpage_json(build, result["batch"], chosen))
    elif args.command == "migrate":
        result = migrate(build, Path(args.vault).resolve())
    elif args.command == "sync-review":
        q_path = Path(args.questions).resolve() if args.questions else None
        w_path = Path(args.withdrawals).resolve() if args.withdrawals else None
        result = sync_review(build, q_path, w_path, dry_run=args.dry_run)
    else:
        _require_not_express(build, "cus-sent")
        result = cus_sent(build, args.batch)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if isinstance(result, dict) and result.get("problems") else 0


if __name__ == "__main__":
    sys.exit(main())
