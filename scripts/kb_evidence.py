#!/usr/bin/env python3
"""Question-driven evidence retrieval, client-correction enforcement, and model-selection verification.

Reads only authoritative vault sources (knowledge-index.sqlite v2, client-notes.jsonl,
writing-guards.json) without creating a second conflicting ledger.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from kb_index import (CLIENT_NOTES, _load_vault_section_rules, classify_query_subsections, extract_models,
                      get_evidence, index_info, is_unresolved_client_note, local_copy, norm_model, search_evidence)
from kb_vectors import VECTOR_INDEX, search_vectors
from sections import heading_key, load_dictionary, parse_tags


GUARDS_PATH = Path("05_数据与审核/70_构建状态/writing-guards.json")
CONFIG_PATH = Path("05_数据与审核/70_构建状态/kb-config.json")
BILINGUAL_TERMS_PATH = Path(__file__).resolve().parents[1] / "assets" / "bilingual-query-terms.json"
_BILINGUAL_CACHE: list[dict[str, list[str]]] | None = None
RRF_K = 60
MEASURE_RE = re.compile(r"(?<![a-zA-Z0-9.])\d+(?:\.\d+)?\s*(?:㎡|m²|m2|sqm|mm|cm|m|T|齿|kg|g|bar|MPa|kPa|℃|°C|%|V|W|Hz|GHz|MHz|dB)(?![A-Za-z])", re.I)
THICKNESS_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*mm(?![A-Za-z])", re.I)
VALID_SOURCE_STATUSES = {"有效", "已核实", "已确认"}
BLOCKED_STATUSES = {"已失效", "待重整", "待客户确认", "待审", "作废", "已替代"}


def norm_val(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold().replace("齿", "t")


def parse_questions(section_lines: list[str]) -> list[dict[str, Any]]:
    """Parse optional `## 知识检索问题` section from 大纲.md."""
    questions: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    field_map = {
        "问题": "question",
        "对象": "subject",
        "型号": "subject",
        "产品": "subject",
        "需要": "needs",
        "必须区分": "must_distinguish",
        "条件": "conditions",
        "限定范围": "scope",
        "章节": "outline",
        "关键词": "keywords",
        "英文词": "keywords",
        "keywords": "keywords",
    }
    for raw in section_lines:
        line = raw.strip()
        if not line or line.startswith("<!--"):
            continue
        if line.startswith("### "):
            if current and (current.get("question") or current.get("subject")):
                questions.append(current)
            header = line[4:].strip()
            m = re.match(r"^(Q\d+)(?:[\s:：\-—]+(.*))?$", header, re.I)
            qid = m.group(1).upper() if m else f"Q{len(questions) + 1}"
            rest = (m.group(2) or "").strip() if m else header
            current = {
                "question_id": qid,
                "outline": rest,
                "question": "",
                "subject": "",
                "needs": "",
                "must_distinguish": "",
                "conditions": "",
                "scope": "",
                "keywords": "",
            }
            continue
        if current is None:
            current = {
                "question_id": f"Q{len(questions) + 1}",
                "outline": "",
                "question": "",
                "subject": "",
                "needs": "",
                "must_distinguish": "",
                "conditions": "",
                "scope": "",
                "keywords": "",
            }
        m = re.match(r"^(?:[-*+]\s+)?([^:：]{1,12})[:：]\s*(.+)$", line)
        if m:
            label, val = m.group(1).strip(), m.group(2).strip()
            key = field_map.get(label)
            if key:
                current[key] = (current[key] + "；" + val).strip("；") if current[key] else val
                continue
        if not current["question"]:
            current["question"] = re.sub(r"^[-*+]\s+", "", line)
    if current and (current.get("question") or current.get("subject")):
        questions.append(current)
    return questions


def _extract_condition_rules(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract authoritative confirmation/supersession rules from one client-notes.jsonl record.

    Supports both explicit structured fields and the existing free-text `question`/`answer`/`note`
    format written by apply_answers.py.
    """
    cid = str(entry.get("id") or "").strip()
    if re.search(r"-(?:MAT|ANM)-", cid, re.I):
        return []

    # Explicit structured format (forward-compatible).
    if entry.get("current_value") and entry.get("object"):
        return [{
            "id": cid,
            "object": str(entry["object"]),
            "qualifier": str(entry.get("qualifier") or "").strip(),
            "scope_note": str(entry.get("scope_note") or "").strip(),
            "models": extract_models(str(entry["object"])),
            "condition": str(entry.get("condition") or ""),
            "current_value": str(entry["current_value"]),
            "superseded_values": [str(v) for v in (entry.get("superseded_values") or []) if str(v).strip()],
            "status": str(entry.get("status") or "有效"),
            "at": str(entry.get("at") or ""),
            "source": str(entry.get("from") or "客户确认"),
            "raw_answer": str(entry.get("answer") or ""),
        }]

    question = str(entry.get("question") or "").strip()
    answer = str(entry.get("answer") or "").strip()
    note = str(entry.get("note") or "").strip()
    if not (answer or note) or is_unresolved_client_note(answer, note):
        return []

    combined_answer = "\n".join(x for x in (answer, note) if x)
    full_text = f"{question}\n{combined_answer}"
    models = extract_models(full_text)
    rules: list[dict[str, Any]] = []

    # Case 1: Thickness-conditioned effective width (e.g. P-004 10mm -> 450mm; 16mm/30mm -> 383mm).
    if "有效" in full_text and "宽" in full_text and THICKNESS_RE.search(full_text):
        # Parse conditional pairs like "10 mm 板...450 mm" and "16mm，30mm...383mm"
        q_measures = [m.group(0) for m in MEASURE_RE.finditer(question)]
        width_candidates_q = [v for v in q_measures if not re.fullmatch(r"(?:10|16|20|25|30|40|50)\s*mm", v, re.I)]
        # Primary condition: 10mm
        m_10 = re.search(r"10\s*mm[^\n。；;]*?(?:是|为|按|采用)\s*(\d+(?:\.\d+)?\s*(?:mm|cm))", combined_answer, re.I)
        if m_10:
            cur = m_10.group(1)
            superseded = [v for v in width_candidates_q if norm_val(v) != norm_val(cur)]
            rules.append({
                "id": cid,
                "object": "金属雕花板",
                "models": models,
                "condition": "10mm",
                "current_value": cur,
                "superseded_values": superseded,
                "status": "有效",
                "at": str(entry.get("at") or ""),
                "source": str(entry.get("from") or "客户确认"),
                "raw_answer": answer,
            })
        # Secondary conditions: e.g. 16mm / 30mm
        m_other = re.search(r"((?:16|30)\s*mm(?:[、,，和及/\s]+(?:16|30)\s*mm)*)[^\n。；;]*?(?:是|为|按|采用)\s*(\d+(?:\.\d+)?\s*(?:mm|cm))", combined_answer, re.I)
        if m_other:
            cur_other = m_other.group(2)
            for th in re.findall(r"(?:16|30)\s*mm", m_other.group(1), re.I):
                rules.append({
                    "id": cid,
                    "object": "金属雕花板",
                    "models": models,
                    "condition": norm_val(th),
                    "current_value": cur_other,
                    "superseded_values": [],
                    "status": "有效",
                    "at": str(entry.get("at") or ""),
                    "source": str(entry.get("from") or "客户确认"),
                    "raw_answer": answer,
                })
        if rules:
            return rules

    # Case 2: Model-scoped tooth/spec override (e.g. P-006 C203: 16T vs 18T -> adopt 18T).
    if models:
        cur_m = re.search(r"(?:采用|为准|改按|确认(?:为|是)|处理意见[：:])\s*[^\n。；;]{0,20}?(\d+(?:\.\d+)?\s*(?:T|齿|mm|cm|MPa|bar|V|W|Hz))", combined_answer, re.I)
        if cur_m:
            cur = cur_m.group(1).strip()
            q_vals = [m.group(0).strip() for m in MEASURE_RE.finditer(question)]
            superseded = [v for v in q_vals if norm_val(v) != norm_val(cur)]
            rules.append({
                "id": cid,
                "object": models[0],
                "models": models,
                "condition": "",
                "current_value": cur,
                "superseded_values": superseded,
                "status": "有效",
                "at": str(entry.get("at") or ""),
                "source": str(entry.get("from") or "客户确认"),
                "raw_answer": answer,
            })
            return rules

    return rules


def load_client_corrections(vault: Path) -> list[dict[str, Any]]:
    """Load structured client confirmation & supersession rules from client-notes.jsonl."""
    path = vault / CLIENT_NOTES
    if not path.is_file():
        return []
    rules: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            rules.extend(_extract_condition_rules(entry))
    return rules


def expand_guards(guards):
    for guard in guards:
        values = guard.get("values") or [guard.get("value")]
        for value in dict.fromkeys(values):
            if value is not None and str(value).strip():
                yield {**guard, "value": str(value).strip(),
                       **({"values": [value]} if guard.get("values") else {})}


def row_matches(row: str, text: str) -> bool:
    return not row or bool(re.search(r"(?<![a-zA-Z0-9])" + re.escape(row) + r"(?![a-zA-Z0-9])", text, re.I))


_ISO_DATE_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_ZH_DATE_RE = re.compile(r"^(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?$")


def guard_token(value: str):
    m = _ISO_DATE_RE.match(value.strip()) or _ZH_DATE_RE.match(value.strip())
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        mo_pat = f"0?{mo}" if mo < 10 else str(mo)
        d_pat = f"0?{d}" if d < 10 else str(d)
        return re.compile(
            rf"(?<![\d.]){y}(?:[-/.]{mo_pat}[-/.]{d_pat}|\s*年\s*{mo_pat}\s*月\s*{d_pat}\s*日?)(?!\d|\.\d)"
        )
    return re.compile(r"(?<![\d.])" + re.escape(value) + r"(?!\d|\.\d)")


def qualifiers(rules, text, title=""):
    for rule in rules:
        if rule.get("status") in BLOCKED_STATUSES or not (rule.get("qualifier") or rule.get("scope_note")):
            continue
        if not row_matches(rule["object"], title + " " + text):
            continue
        def area(s):
            return re.sub(r"㎡|m²|m2(?!\d)|sqm", "㎡", re.sub(r"\s+", "", s), flags=re.I)
        if guard_token(area(rule["current_value"])).search(area(text)):
            yield rule


def condition_text(rule):
    return "，".join(filter(None, [("须注明" + rule["qualifier"]) if rule.get("qualifier") else "", rule.get("scope_note")]))


def load_writing_guards(vault: Path) -> list[dict[str, Any]]:
    path = vault / GUARDS_PATH
    if not path.is_file():
        return []
    try:
        return list(json.loads(path.read_text(encoding="utf-8")).get("guards") or [])
    except (OSError, json.JSONDecodeError):
        return []


def load_confirmed_model_aliases(vault: Path) -> list[set[str]]:
    """Load explicitly confirmed model alias groups from kb-config.json.

    Only models explicitly paired in `confirmed_model_aliases` (or a product's
    explicit `model_aliases`) may cross-match across spelling differences such as
    `AB123` vs `AB-123`.
    """
    path = vault / CONFIG_PATH
    if not path.is_file():
        return []
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    groups: list[set[str]] = []
    raw_aliases = cfg.get("confirmed_model_aliases")
    if isinstance(raw_aliases, dict):
        for canonical, alts in raw_aliases.items():
            members = {str(canonical).casefold()}
            if isinstance(alts, list):
                members.update(str(a).casefold() for a in alts if str(a).strip())
            elif isinstance(alts, str) and alts.strip():
                members.add(alts.casefold())
            if len(members) >= 2:
                groups.append(members)
    elif isinstance(raw_aliases, list):
        for group in raw_aliases:
            if isinstance(group, list):
                members = {str(x).casefold() for x in group if str(x).strip()}
                if len(members) >= 2:
                    groups.append(members)
    for prod in cfg.get("products") or []:
        if not isinstance(prod, dict):
            continue
        for entry in prod.get("confirmed_model_aliases") or []:
            if isinstance(entry, list):
                members = {str(x).casefold() for x in entry if str(x).strip()}
                if len(members) >= 2:
                    groups.append(members)
    return groups


def _is_confirmed_alias_pair(query_code: str, ev_models: list[str], alias_groups: list[set[str]]) -> bool:
    q_low = query_code.casefold()
    ev_lows = {m.casefold() for m in ev_models}
    if q_low in ev_lows:
        return True
    for group in alias_groups:
        if q_low in group and (ev_lows & group):
            return True
    return False


def _extract_query_conditions(q: dict[str, Any]) -> list[str]:
    text = f"{q.get('question', '')} {q.get('subject', '')} {q.get('conditions', '')} {q.get('must_distinguish', '')}"
    conds = [norm_val(m.group(0)) for m in THICKNESS_RE.finditer(text)]
    return list(dict.fromkeys(conds))


def _value_in_text(val: str, text: str) -> bool:
    """Check whether a measurement value like '383 mm' or '16 T' appears in text."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(.+)", val.strip())
    if not m:
        return norm_val(val) in norm_val(text)
    num, unit = m.group(1), m.group(2).strip()
    unit_variants = [re.escape(unit)]
    if unit.casefold() in {"t", "齿"}:
        unit_variants = [r"T", r"t", r"齿"]
    pat = re.compile(rf"(?<![\d.]){re.escape(num)}\s*(?:{'|'.join(unit_variants)})(?![A-Za-z])")
    return bool(pat.search(text))


def evaluate_evidence(
    ev: dict[str, Any],
    question: dict[str, Any],
    corrections: list[dict[str, Any]],
    guards: list[dict[str, Any]],
    confirmed_aliases: list[set[str]] | None = None,
) -> tuple[bool, str, list[str]]:
    """Determine whether an evidence unit may receive a citable K-ID for public articles.

    Returns (allowed, status_label, superseded_ids_or_reasons).
    """
    status = str(ev.get("status") or "").strip()
    layer = str(ev.get("layer") or "").strip()
    allowed_statuses = VALID_SOURCE_STATUSES | ({"待抽检"} if layer in {"外部公共知识", "外部证据"} else set())
    if status not in allowed_statuses or status in BLOCKED_STATUSES:
        return False, f"不可引用（状态：{status or '未知'}）", [f"status:{status}"]

    exact = str(ev.get("exact_text") or "")
    if ev.get("kind") == "client_confirmation" and is_unresolved_client_note(exact):
        return False, "待客户确认（答复为稍后确认/待核对，未解决）", ["unresolved_client_note"]

    visibility = str(ev.get("visibility") or "").strip().casefold()
    if visibility not in {"public", "internal"}:
        return False, f"不可引用（可见范围未授权：{visibility or '未设置'}）", ["visibility:not_authorized"]

    uses = {str(use).casefold() for use in (ev.get("uses") or [])}
    if "article" not in uses:
        return False, "不可引用（用途不含 article）", ["uses:no_article"]

    # Unconfirmed normalized model alias (e.g. AB123 matching only AB-123) must NOT receive a K-ID.
    if ev.get("match_mode") == "alias_model":
        alias_for = str(ev.get("alias_candidate_for") or "").strip()
        if alias_for and not _is_confirmed_alias_pair(alias_for, ev.get("models") or [], confirmed_aliases or []):
            found_codes = "、".join((ev.get("models") or [])[:3]) or ev.get("subject", "")
            return (
                False,
                f"待核实：疑似型号别名（查询 {alias_for}，资料写为 {found_codes}，未经确认不可直接引用）",
                [f"unconfirmed_model_alias:{alias_for}->{found_codes}"],
            )

    q_text = f"{question.get('question', '')} {question.get('subject', '')} {question.get('conditions', '')}"
    q_conds = _extract_query_conditions(question)
    q_models = extract_models(f"{question.get('subject', '')} {question.get('question', '')}")

    # 1. Check writing-guards.json (pending client confirmation values).
    for g in expand_guards(guards):
        val = str(g.get("value") or "").strip()
        if not val:
            continue
        row_hint = str(g.get("row") or "").strip()
        if guard_token(val).search(exact):
            if row_matches(row_hint, exact + " " + str(ev.get("title", ""))):
                return False, f"待客户确认（{g.get('id', 'guard')}）", [f"guard:{g.get('id', '')}:{val}"]

    # 2. Check authoritative client corrections (do not block client_confirmation itself!).
    if ev.get("kind") != "client_confirmation":
        for rule in corrections:
            obj = rule.get("object", "")
            rule_models = rule.get("models") or []
            obj_match = (
                (obj and (obj.casefold() in q_text.casefold() or obj.casefold() in exact.casefold() or obj.casefold() in str(ev.get("title", "")).casefold()))
                or any(norm_model(m) in {norm_model(qm) for qm in q_models} for m in rule_models)
            )
            if not obj_match:
                continue
            rule_cond = norm_val(rule.get("condition", ""))
            # If the correction is conditioned (e.g. 10mm), only apply when the question or evidence matches that condition.
            if rule_cond:
                cond_in_q = rule_cond in q_conds
                cond_in_ev = rule_cond in norm_val(exact)
                if not (cond_in_q or (not q_conds and cond_in_ev)):
                    continue
                # If the question explicitly asks for another condition (e.g. 16mm), do not block 16mm!
                if q_conds and rule_cond not in q_conds:
                    continue
            for old_val in rule.get("superseded_values") or []:
                if _value_in_text(old_val, exact) and not _value_in_text(rule.get("current_value", ""), exact):
                    return (
                        False,
                        f"已替代旧值（{rule['id']}：现行值为 {rule['current_value']}，旧值 {old_val} 不可引用）",
                        [f"superseded_by:{rule['id']}:{old_val}->{rule['current_value']}"],
                    )

    risk_flags = ev.get("risk_flags") or []
    if "pending_client" in risk_flags:
        return False, "待客户确认", ["risk:pending_client"]
    if "ocr_unverified" in risk_flags or "complex_table_merged_cells" in risk_flags:
        return True, "来源提取需人工核对", []
    return True, "可引用", []


def _strict_model_filter(items: list[dict[str, Any]], explicit_models: list[str]) -> list[dict[str, Any]]:
    """When the question names an explicit model/SKU, keep only exact or normalized-alias matches."""
    if not explicit_models:
        return items
    exact_set = {m.casefold() for m in explicit_models}
    norm_set = {norm_model(m) for m in explicit_models}
    kept: list[dict[str, Any]] = []
    for ev in items:
        ev_models = ev.get("models") or []
        ev_exact = {m.casefold() for m in ev_models}
        ev_norm = {norm_model(m) for m in ev_models}
        if (ev_exact & exact_set) or (ev_norm & norm_set):
            kept.append(ev)
        elif ev.get("kind") == "client_confirmation" and any(m.casefold() in str(ev.get("exact_text", "")).casefold() for m in explicit_models):
            kept.append(ev)
    return kept


def _load_vault_bilingual_groups(vault: Path) -> list[dict[str, list[str]]]:
    """Build vault-specific ZH <-> EN term groups from kb-config.json and curated overview tables."""
    groups: list[dict[str, list[str]]] = []
    cfg_path = vault / CONFIG_PATH
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            for entry in cfg.get("bilingual_terms") or []:
                if isinstance(entry, dict) and entry.get("zh") and entry.get("en"):
                    zh = entry["zh"] if isinstance(entry["zh"], list) else [str(entry["zh"])]
                    en = entry["en"] if isinstance(entry["en"], list) else [str(entry["en"])]
                    groups.append({"zh": [str(x).strip() for x in zh if str(x).strip()],
                                   "en": [str(x).strip() for x in en if str(x).strip()]})
            for prod in cfg.get("products") or []:
                if not isinstance(prod, dict):
                    continue
                terms = [str(x).strip() for x in [prod.get("name"), *(prod.get("aliases") or [])] if isinstance(x, str) and x.strip()]
                zh = [t for t in terms if re.search(r"[\u4e00-\u9fff]", t)]
                en = [t for t in terms if re.search(r"[A-Za-z]", t) and not re.search(r"[\u4e00-\u9fff]", t)]
                if zh and en:
                    groups.append({"zh": zh, "en": en})
        except (OSError, json.JSONDecodeError):
            pass

    # Auto-harvest bilingual pairs across both 10_客户知识 and 20_外部公共知识.
    paren_re = re.compile(r"([\u4e00-\u9fff]{2,14})\s*[（(]\s*([A-Za-z][A-Za-z0-9\s\-&/]{2,42})\s*[）)]")
    for root_rel in ("03_正式知识/10_客户知识", "03_正式知识/20_外部公共知识"):
        root_dir = vault / root_rel
        if not root_dir.is_dir():
            continue
        md_files = sorted(
            root_dir.rglob("*.md"),
            key=lambda p: (0 if ("总览" in p.stem or "速查卡" in p.stem or "导航" in p.stem) else 1, p.stem),
        )
        for md in md_files[:20]:
            try:
                text = md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                if line.lstrip().startswith("|"):
                    cells = [re.sub(r"\[\[([^\]]+?)\]\]", lambda m: m.group(1).split("|")[-1], c).strip(" *`")
                             for c in line.strip().strip("|").split("|")]
                    zh_cells = [c for c in cells if re.search(r"[\u4e00-\u9fff]", c) and 2 <= len(c) <= 24]
                    en_cells = [c for c in cells if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\s\-&/()+.,]{2,48}", c)]
                    if zh_cells and en_cells:
                        groups.append({"zh": zh_cells[:2], "en": en_cells[:2]})
                elif line.lstrip().startswith("- **"):
                    m = re.match(r"^\s*-\s+\*\*([^*]+)\*\*[：:]\s*(.+)$", line)
                    if m:
                        left, right = m.group(1).strip(), m.group(2)
                        en_links = re.findall(r"\[\[[^|\]]*?-([A-Za-z][A-Za-z0-9\s&/\-]{2,40})(?:\s*[–—-]|\||\])", right)
                        if re.search(r"[\u4e00-\u9fff]", left) and en_links:
                            groups.append({"zh": [left], "en": [e.strip() for e in en_links if e.strip()]})
                for pm in paren_re.finditer(line):
                    zh_t, en_t = pm.group(1).strip(), pm.group(2).strip()
                    if en_t.casefold() not in {"rc", "b2b", "ok", "vs"}:
                        groups.append({"zh": [zh_t], "en": [en_t]})
    return groups


def _load_dictionary_alias_groups(vault: Path) -> list[dict[str, list[str]]]:
    """客户词典 aliases: every name of one product or term, in either language."""
    groups: list[dict[str, list[str]]] = []
    for entry in load_dictionary(vault).get("aliases") or []:
        if isinstance(entry, dict):
            zh = [str(x).strip() for x in (entry.get("zh") or []) if str(x).strip()]
            en = [str(x).strip() for x in (entry.get("en") or []) if str(x).strip()]
            if len(zh) + len(en) >= 2:
                groups.append({"zh": zh, "en": en})
    return groups


def _load_global_bilingual_groups() -> list[dict[str, list[str]]]:
    global _BILINGUAL_CACHE
    if _BILINGUAL_CACHE is None:
        if BILINGUAL_TERMS_PATH.is_file():
            try:
                raw = json.loads(BILINGUAL_TERMS_PATH.read_text(encoding="utf-8"))
                _BILINGUAL_CACHE = [g for g in (raw.get("groups") or []) if isinstance(g, dict)]
            except (OSError, json.JSONDecodeError):
                _BILINGUAL_CACHE = []
        else:
            _BILINGUAL_CACHE = []
    return list(_BILINGUAL_CACHE)


def translate_bilingual_query(
    vault: Path,
    query_text: str,
    *,
    cached_groups: tuple[list[dict[str, list[str]]], list[dict[str, list[str]]], list[dict[str, list[str]]]] | None = None,
) -> str:
    """Produce a focused cross-lingual query (separate from raw query, never one giant OR blob).

    Prioritizes vault-specific dictionary entries first; falls back to compact B2B terms (capped).
    """
    if not query_text.strip():
        return ""
    low = query_text.casefold()
    extras: list[str] = []
    seen: set[str] = set()

    def collect(groups: list[dict[str, list[str]]], max_per_group: int, same_language: bool = False) -> None:
        for group in groups:
            zh_terms = [str(t) for t in (group.get("zh") or []) if str(t).strip()]
            en_terms = [str(t) for t in (group.get("en") or []) if str(t).strip()]
            zh_hit = any(t.casefold() in low for t in zh_terms)
            en_hit = any(re.search(rf"(?<![a-z0-9]){re.escape(t.casefold())}(?![a-z0-9])", low) for t in en_terms)
            if same_language and (zh_hit or en_hit):
                added = 0
                for t in [*en_terms, *zh_terms]:
                    if t.casefold() not in low and t.casefold() not in seen:
                        seen.add(t.casefold())
                        extras.append(t)
                        added += 1
                        if added >= max_per_group:
                            break
                continue
            if zh_hit:
                added = 0
                for t in en_terms:
                    if t.casefold() not in low and t.casefold() not in seen:
                        seen.add(t.casefold())
                        extras.append(t)
                        added += 1
                        if added >= max_per_group:
                            break
            if en_hit:
                added = 0
                for t in zh_terms:
                    if t.casefold() not in low and t.casefold() not in seen:
                        seen.add(t.casefold())
                        extras.append(t)
                        added += 1
                        if added >= max_per_group:
                            break

    # Vault-specific dictionary takes priority, then concise B2B terms (cap at 3 per matched group).
    if cached_groups is not None:
        dict_groups, vault_groups, global_groups = cached_groups
    else:
        dict_groups = _load_dictionary_alias_groups(vault)
        vault_groups = _load_vault_bilingual_groups(vault)
        global_groups = _load_global_bilingual_groups()
    collect(dict_groups, max_per_group=4, same_language=True)
    collect(vault_groups, max_per_group=4)
    collect(global_groups, max_per_group=3)
    return " ".join(extras[:10]).strip()


def expand_bilingual_query(vault: Path, query_text: str) -> str:
    """Backward-compatible helper returning raw query plus focused cross-lingual terms."""
    extra = translate_bilingual_query(vault, query_text)
    return f"{query_text} {extra}".strip() if extra else query_text


def _merge_candidate_lists(*lists: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge ranked candidate lists preserving highest score per evidence_id."""
    merged: dict[str, dict[str, Any]] = {}
    for items in lists:
        for ev in items:
            eid = ev["evidence_id"]
            if eid not in merged or float(ev.get("score") or 0.0) > float(merged[eid].get("score") or 0.0):
                merged[eid] = dict(ev)
    return list(merged.values())


GENERIC_QUERY_TERMS = {
    "多肽", "产品", "系列", "有哪些", "是什么", "怎么", "如何", "提供", "需要", "信息", "说明", "介绍",
    "官网", "目录", "客户", "资料", "参数", "规格", "要求", "包括", "包含", "代表", "常见", "问题",
    "peptide", "peptides", "product", "products", "series", "catalog", "catalogue", "information",
    "specification", "specifications", "specs", "details", "overview", "related", "compounds",
}


def _extract_focus_terms(query_text: str, translated_query: str = "") -> tuple[list[str], list[str]]:
    """Return (distinctive_terms, ascii_series_terms) after stripping generic domain stopwords."""
    combined = f"{query_text} {translated_query}"
    ascii_raw = re.findall(r"[A-Za-z][A-Za-z0-9\-]{1,24}", query_text)
    ascii_series = [w for w in dict.fromkeys(ascii_raw) if w.casefold() not in GENERIC_QUERY_TERMS and len(w) >= 2]

    terms: list[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{1,24}", combined):
        low = w.casefold()
        if low not in GENERIC_QUERY_TERMS and len(low) >= 2 and low not in terms:
            terms.append(low)
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", query_text):
        cleaned = run
        for stop in ("有哪些", "是什么", "需要提供", "提供哪些", "包含哪些", "怎么", "如何", "什么", "哪些", "信息", "产品", "多肽", "系列", "官网", "目录", "资料", "客户", "代表"):
            cleaned = cleaned.replace(stop, " ")
        for part in cleaned.split():
            part = part.strip()
            if len(part) >= 2 and part not in GENERIC_QUERY_TERMS and part not in terms:
                terms.append(part)
    return terms, ascii_series


def _ev_matches_term(ev: dict[str, Any], term: str) -> bool:
    hay = f"{ev.get('title', '')} {ev.get('section', '')} {ev.get('path', '')} {ev.get('exact_text', '')}".casefold()
    if term.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(term.casefold())}(?![a-z0-9])", hay))
    return term.casefold() in hay


def _filter_by_relevance(
    candidates: list[dict[str, Any]],
    focus_terms: list[str],
    ascii_series: list[str],
    explicit_models: list[str],
) -> list[dict[str, Any]]:
    """Drop irrelevant candidates pulled in only via generic terms like '多肽' or 'peptide'."""
    if not candidates or explicit_models:
        return candidates
    kept: list[dict[str, Any]] = []
    for ev in candidates:
        if ev.get("match_mode") in {"exact_model", "alias_model", "vector", "fts5+vector"}:
            kept.append(ev)
            continue
        # Client confirmations keep highest sort priority, but must still be relevant to this question.
        # If the query names a specific Latin series/brand token (e.g. GLP, CJC, BPC, Semax), require it.
        if ascii_series and not any(_ev_matches_term(ev, s) for s in ascii_series):
            continue
        # Otherwise require at least one distinctive focus term when any exist.
        if focus_terms and not any(_ev_matches_term(ev, t) for t in focus_terms):
            continue
        kept.append(ev)
    return kept


def _select_with_source_quota(
    citable: list[dict[str, Any]],
    limit: int,
    focus_terms: list[str] | None = None,
    min_source_slots: int = 3,
    max_per_table: int = 2,
) -> list[dict[str, Any]]:
    """Prefer keeping relevant source evidence alongside curated pages, NEVER padding with irrelevant items.

    Also caps non-exact table_row results from the same (doc_id, page/section, table_id) so a single
    multi-row table (e.g., company timeline) cannot crowd out product or application pages.
    """
    if len(citable) <= limit:
        return citable

    # First pass: cap repeated non-exact rows from the same table; overflow rows stay as fallback.
    primary: list[dict[str, Any]] = []
    overflow: list[dict[str, Any]] = []
    table_counts: dict[tuple[str, str, str], int] = {}
    for ev in citable:
        if ev.get("kind") == "table_row" and ev.get("match_mode") != "exact_model":
            tkey = (
                str(ev.get("doc_id") or ev.get("path") or ""),
                str(ev.get("page") or ev.get("section") or ""),
                str(ev.get("table_id") or ""),
            )
            if table_counts.get(tkey, 0) >= max_per_table:
                overflow.append(ev)
                continue
            table_counts[tkey] = table_counts.get(tkey, 0) + 1
        primary.append(ev)
    ordered = primary + overflow

    top = list(ordered[:limit])
    source_in_top = sum(1 for ev in top if ev.get("layer") == "原文")
    if source_in_top >= min_source_slots:
        return top
    top_score = max((float(ev.get("score") or 0.0) for ev in top), default=0.0)
    min_rel_score = top_score * 0.55 if top_score > 0 else 0.0

    def is_strong_source(ev: dict[str, Any]) -> bool:
        if ev.get("layer") != "原文":
            return False
        if ev.get("match_mode") in {"exact_model", "fts5+vector"}:
            return True
        if float(ev.get("score") or 0.0) < min_rel_score:
            return False
        if focus_terms and not any(_ev_matches_term(ev, t) for t in focus_terms):
            return False
        return True

    extra_sources = [ev for ev in ordered[limit:] if is_strong_source(ev)][: max(0, min_source_slots - source_in_top)]
    if not extra_sources:
        return top
    kept = list(top)
    for src_ev in extra_sources:
        replace_idx = next((i for i in range(len(kept) - 1, -1, -1) if kept[i].get("layer") == "客户知识"), None)
        if replace_idx is not None:
            kept[replace_idx] = src_ev
        else:
            break
    return kept


def _rrf_fuse(lexical: list[dict[str, Any]], semantic: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reciprocal Rank Fusion over lexical and semantic candidate lists."""
    if not semantic:
        return lexical
    fused: dict[str, dict[str, Any]] = {}
    scores: dict[str, float] = {}
    for rank, ev in enumerate(lexical, start=1):
        eid = ev["evidence_id"]
        fused[eid] = dict(ev)
        scores[eid] = scores.get(eid, 0.0) + 1.0 / (RRF_K + rank)
    for rank, ev in enumerate(semantic, start=1):
        eid = ev["evidence_id"]
        if eid not in fused:
            fused[eid] = dict(ev)
        else:
            fused[eid]["match_mode"] = f"{fused[eid].get('match_mode', 'fts5')}+vector"
        scores[eid] = scores.get(eid, 0.0) + 1.0 / (RRF_K + rank)
    out = []
    for eid, ev in fused.items():
        ev["score"] = round(scores[eid] * 100.0, 4)
        out.append(ev)
    out.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    return out


def retrieve_for_questions(
    vault: Path,
    questions: list[dict[str, Any]],
    *,
    limit_per_question: int = 8,
    selections: dict[str, dict[str, Any]] | None = None,
    embed_fn: Any | None = None,
) -> dict[str, Any]:
    """Retrieve and filter evidence for each structured question in 大纲.md."""
    info = index_info(vault, verify_sources=True)
    if not info.get("exists") or info.get("needs_rebuild"):
        return {
            "status": "needs_rebuild" if info.get("exists") else "missing_index",
            "reason": info.get("reason", "索引不可用"),
            "questions": [],
            "audit_rejected": [],
            "rejected_selections": [],
        }

    corrections = load_client_corrections(vault)
    guards = load_writing_guards(vault)
    dictionary = load_dictionary(vault)
    noise_keys = {(where, key) for where in ("headings", "titles")
                  for key, tags in (dictionary.get(where) or {}).items() if parse_tags(tags) == []}
    confirmed_aliases = load_confirmed_model_aliases(vault)
    # Pre-load vault-wide lookup tables and one local SQLite connection once per batch so large
    # batches (e.g. source_ledger self-check over SMB) do not repeat thousands of file reads.
    bilingual_cache = (
        _load_dictionary_alias_groups(vault),
        _load_vault_bilingual_groups(vault),
        _load_global_bilingual_groups(),
    )
    section_rules = _load_vault_section_rules(vault)
    has_vectors = (vault / VECTOR_INDEX).is_file()
    schema_ver = info["schema_version"]
    q_results: list[dict[str, Any]] = []
    audit_rejected: list[dict[str, Any]] = []
    rejected_selections: list[dict[str, Any]] = []

    conn = sqlite3.connect(local_copy(vault))
    try:
      for q in questions:
        qid = q["question_id"]
        query_text = " ".join(x for x in (q.get("subject"), q.get("question"), q.get("needs"), q.get("conditions"), q.get("keywords")) if x)
        # Extract explicit models BEFORE bilingual expansion so synonyms never become strict model filters.
        explicit_models = extract_models(f"{q.get('subject', '')} {q.get('question', '')}")
        translated_query = translate_bilingual_query(vault, query_text, cached_groups=bilingual_cache)
        scope_hint = (q.get("scope") or "").strip().casefold()

        # Run original query and focused cross-lingual query separately, then merge (avoid noisy giant OR queries).
        raw_res = search_evidence(
            vault,
            query_text,
            models=explicit_models,
            layers=["客户确认", "客户知识", "原文", "外部公共知识", "外部证据"],
            limit=limit_per_question * 3,
            connection=conn,
            schema_version=schema_ver,
        )
        raw_items = raw_res.get("items") or []
        trans_items: list[dict[str, Any]] = []
        if translated_query and not explicit_models:
            trans_res = search_evidence(
                vault,
                translated_query,
                models=[],
                layers=["客户确认", "客户知识", "原文", "外部公共知识", "外部证据"],
                limit=limit_per_question * 2,
                connection=conn,
                schema_version=schema_ver,
            )
            trans_items = trans_res.get("items") or []
        candidates = _merge_candidate_lists(raw_items, trans_items)

        # Layer 3 (optional): multilingual prose vector recall + RRF fusion when no strict model filter applies.
        if not explicit_models and has_vectors:
            vec_hits = search_vectors(vault, query_text, limit=limit_per_question * 2, embed_fn=embed_fn)
            if vec_hits:
                candidates = _rrf_fuse(candidates, vec_hits)

        # Scope filter if user/writer restricted by page/section.
        if scope_hint:
            scoped = [ev for ev in candidates if scope_hint in str(ev.get("title", "")).casefold()
                      or scope_hint in str(ev.get("path", "")).casefold()
                      or scope_hint in str(ev.get("section", "")).casefold()]
            if scoped:
                candidates = scoped

        # Navigation the 客户词典 marks as noise (页脚、"Skip to content"…) is never material.
        if noise_keys:
            candidates = [ev for ev in candidates if ev.get("layer") != "原文" or heading_key(
                str(ev.get("title") or ""), str(ev.get("parent_section") or ""), str(ev.get("section") or "")) not in noise_keys]

        # Strict model discipline: when explicit model/SKU is requested, never borrow a different model.
        if explicit_models:
            candidates = _strict_model_filter(candidates, explicit_models)

        focus_terms, ascii_series = _extract_focus_terms(query_text, translated_query)
        candidates = _filter_by_relevance(candidates, focus_terms, ascii_series, explicit_models)
        query_subsections = set(classify_query_subsections(vault, f"{query_text} {translated_query}", rules=section_rules))

        # Priority sort: 客户确认 always first; exact/alias model match next; then BM25 relevance + soft subsection boost.
        def sort_key(ev: dict[str, Any]) -> tuple[int, int, float]:
            is_confirm = 0 if ev.get("layer") == "客户确认" else 1
            m_pri = {"exact_model": 0, "alias_model": 1, "fts5": 2}.get(ev.get("match_mode", "fts5"), 2)
            # Slight boost for table_row, customer layers, and matching canonical subsection (soft boost, never hard-drop).
            boost = 0.0
            if ev.get("kind") == "table_row":
                boost += 0.3
            if ev.get("layer") in {"客户知识", "原文"}:
                boost += 0.2
            if query_subsections and (set(ev.get("subsections") or []) & query_subsections):
                boost += 0.8
            return (is_confirm, m_pri, -(float(ev.get("score") or 0.0) + boost))

        candidates.sort(key=sort_key)

        citable: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        for ev in candidates:
            allowed, label, reasons = evaluate_evidence(ev, q, corrections, guards, confirmed_aliases)
            enriched = {
                **ev,
                "citable": allowed,
                "status_label": label,
                "supersedes": reasons,
                "question_id": qid,
                "_focus_terms": focus_terms,
            }
            if allowed:
                enriched["required_conditions"] = [condition_text(r) for r in qualifiers(
                    corrections, ev.get("exact_text", ""), ev.get("title", ""))]
                citable.append(enriched)
            else:
                blocked.append(enriched)
                audit_rejected.append({
                    "question_id": qid,
                    "evidence_id": ev["evidence_id"],
                    "doc_id": ev["doc_id"],
                    "source_path": ev["path"],
                    "exact_text": ev["exact_text"][:300],
                    "reason": label,
                    "codes": reasons,
                })

        # Optional model selection verification: model may only choose from this question's valid citable candidates.
        valid_ids = {ev["evidence_id"]: ev for ev in citable}
        selected_citable = _select_with_source_quota(citable, limit_per_question, focus_terms=focus_terms, min_source_slots=3)
        selection_status = ""
        if selections and qid in selections:
            sel = selections[qid]
            selection_status = str(sel.get("status") or "")
            chosen_ids = [str(x) for x in (sel.get("evidence_ids") or [])]
            verified_chosen: list[dict[str, Any]] = []
            for eid in chosen_ids:
                if eid in valid_ids:
                    verified_chosen.append(valid_ids[eid])
                else:
                    rejected_selections.append({
                        "question_id": qid,
                        "evidence_id": eid,
                        "reason": "候选集外、已失效或无权引用的 evidence_id，已拒绝",
                    })
            selected_citable = verified_chosen

        # Determine overall question status.
        if selected_citable:
            has_customer = any(ev["layer"] in {"客户确认", "客户知识", "原文"} for ev in selected_citable)
            has_ocr = any(ev["status_label"] == "来源提取需人工核对" for ev in selected_citable)
            if selection_status == "partial":
                q_status = "部分支持"
            elif has_customer and has_ocr:
                q_status = "来源提取需人工核对"
            elif has_customer:
                q_status = "可引用"
            else:
                q_status = "行业知识缺口"
        elif blocked:
            q_status = "待客户确认"
        else:
            q_status = "未找到"

        q_results.append({
            "question": q,
            "status": q_status,
            "citable": selected_citable,
            "all_citable_candidates": citable[:limit_per_question * 2],
            "blocked": blocked[:limit_per_question],
            "explicit_models": explicit_models,
        })
    finally:
        conn.close()

    return {
        "status": "ok",
        "schema_version": info["schema_version"],
        "questions": q_results,
        "audit_rejected": audit_rejected,
        "rejected_selections": rejected_selections,
    }


def evidence_to_fact_record(ev: dict[str, Any], citation_id: str, outline: str = "") -> dict[str, Any]:
    """Convert a verified evidence unit into a backward-compatible Schema v2 fact record."""
    layer = ev.get("layer") or "原文"
    ev_type = {
        "客户确认": "client_confirmation",
        "客户知识": "curated_card",
        "原文": "customer_source",
        "外部公共知识": "external_knowledge",
        "外部证据": "external_evidence",
    }.get(layer, "customer_source")
    loc = {
        "page": ev.get("page_label") or "",
        "section": ev.get("section") or "",
        "table_id": ev.get("table_id") or "",
        "row_id": ev.get("row_id") or "",
    }
    src_label = Path(ev.get("path", "")).name
    if loc["page"]:
        src_label += f"#{loc['page']}"
    elif loc["section"]:
        src_label += f"#{loc['section']}"
    if loc["table_id"] and loc["row_id"]:
        src_label += f" ({loc['table_id']}/{loc['row_id']})"

    conditions: list[str] = list(ev.get("required_conditions") or [])
    if ev.get("footnotes"):
        conditions.append(str(ev["footnotes"]))
    if ev.get("alias_candidate_for"):
        conditions.append(f"通过规范化别名匹配 {ev['alias_candidate_for']}，请核实是否为同一型号")

    risk_flags = list(ev.get("risk_flags") or [])
    is_risky = bool(set(risk_flags) & {"ocr_unverified", "complex_table_merged_cells", "needs_verify"})
    display_text = str(ev.get("exact_text", ""))
    # Strip image embeds and inline HTML formatting tags for clean writer packs.
    display_text = re.sub(r"!\[\[[^\]]+\]\]", "", display_text)
    display_text = re.sub(r"</?(?:b|i|strong|em|span|br)\b[^>]*>", "", display_text, flags=re.I)
    display_text = re.sub(r"\n{3,}", "\n\n", display_text).strip()
    if ev.get("kind") == "table_row" and ev.get("footnotes"):
        display_text = f"{display_text}（{ev['footnotes']}）"
    elif ev.get("kind") == "section" and len(display_text) > 2800:
        # Focus around the matched subject/model or query focus terms so key sections (e.g. application scope) aren't cut off.
        max_len = 2800
        subj = str(ev.get("subject") or "").strip()
        lines_all = [ln.strip() for ln in display_text.splitlines() if ln.strip()]
        if subj and any(subj.casefold() in ln.casefold() for ln in lines_all):
            idxs = [i for i, ln in enumerate(lines_all) if subj.casefold() in ln.casefold()]
            lo, hi = max(0, idxs[0] - 2), min(len(lines_all), idxs[-1] + 8)
            focused = "\n".join(lines_all[lo:hi])
            if len(focused) <= max_len:
                display_text = focused
        if len(display_text) > max_len:
            focus_terms = [str(t).strip().casefold() for t in (ev.get("_focus_terms") or []) if len(str(t).strip()) >= 2]
            if focus_terms and lines_all:
                hit_idxs = [
                    i for i, ln in enumerate(lines_all)
                    if any(t in ln.casefold() for t in focus_terms)
                ]
                if hit_idxs:
                    head_lines = lines_all[:3]
                    selected_idxs: list[int] = list(range(min(3, len(lines_all))))
                    for idx in hit_idxs:
                        for j in range(max(0, idx - 1), min(len(lines_all), idx + 4)):
                            if j not in selected_idxs:
                                selected_idxs.append(j)
                    selected_idxs.sort()
                    pieces: list[str] = []
                    total_len = 0
                    prev_idx = -1
                    for idx in selected_idxs:
                        ln = lines_all[idx]
                        sep = "\n…\n" if prev_idx >= 0 and idx > prev_idx + 1 else ("\n" if pieces else "")
                        if total_len + len(sep) + len(ln) > max_len - 40:
                            break
                        pieces.append(sep + ln)
                        total_len += len(sep) + len(ln)
                        prev_idx = idx
                    if pieces:
                        display_text = "".join(pieces).rstrip() + "\n…（长段落已按问题相关片段节选，完整内容见出处原件）"
            if len(display_text) > max_len:
                display_text = display_text[:max_len].rstrip() + "…（长段落已节选，完整内容见出处原件）"

    return {
        # Backward-compatible v1 keys:
        "id": citation_id,
        "text": display_text,
        "layer": "外部公共知识" if layer in {"外部公共知识", "外部证据"} else layer,
        "page": Path(ev.get("path", "")).stem,
        "section": ev.get("section") or ev.get("parent_section") or "",
        "sources": [src_label],
        "source_links": [f"{ev.get('path', '').removesuffix('.md')}#{loc['page'] or loc['section']}"],
        "risky": is_risky,
        "outline": outline,
        # Schema v2 incremental keys:
        "schema_version": 2,
        "citation_id": citation_id,
        "evidence_id": ev["evidence_id"],
        "question_id": ev.get("question_id", ""),
        "evidence_type": ev_type,
        "doc_id": ev.get("doc_id", ""),
        "source_version": (ev.get("content_sha256") or ev.get("source_sha256") or "")[:16],
        "source_sha256": ev.get("source_sha256", ""),
        "content_sha256": ev.get("content_sha256", ""),
        "source_path": ev.get("path", ""),
        "location": loc,
        "subject": ev.get("subject", ""),
        "exact_text": ev.get("exact_text", ""),
        "table_headers": ev.get("table_headers") or [],
        "footnotes": ev.get("footnotes", ""),
        "conditions": conditions,
        "status": ev.get("status", "有效"),
        "status_label": ev.get("status_label", "可引用"),
        "visibility": ev.get("visibility", ""),
        "allowed_use": ev.get("uses") or [],
        "subsections": ev.get("subsections") or [],
        "risk_flags": risk_flags,
        "supersedes": ev.get("supersedes") or [],
    }
