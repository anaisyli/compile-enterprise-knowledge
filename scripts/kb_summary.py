#!/usr/bin/env python3
"""One small per-vault summary for the specialist's dashboard (ADR-0004): 70_构建状态/kb-summary.json.

kb_status.py writes it after every publish (publish_vault.py calls kb_status) and every health check
(--vault, --vault-root), for single-project and batch builds alike. The dashboard reads this file
instead of re-reading the whole vault over the share, and re-reads the vault only when its state
files are newer than the summary. Writing it never fails a publish or a check: errors only warn.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

SUMMARY = Path("05_数据与审核/70_构建状态/kb-summary.json")
SCHEMA = "kb-summary.v1"
STATE = Path("05_数据与审核/70_构建状态")
FEEDBACK = Path("05_数据与审核/10_确认网页与反馈/交付客户")
REPLY_SUFFIXES = {".json", ".csv", ".xlsx"}


def _json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def build_mode(config: dict[str, Any], unread: int | None) -> str:
    skip = str((config.get("page_check") or {}).get("skip") or "")
    if config.get("express_mode") or skip.startswith("极速版"):
        return "极速版"
    return "完整版（部分核对）" if skip else "完整版"


def _screen_counts(record: Path) -> dict[str, int]:
    try:
        with (record / "初筛清单.csv").open(encoding="utf-8-sig", newline="") as fh:
            return dict(Counter((row.get("类别") or "?") for row in csv.DictReader(fh)))
    except OSError:
        return {}


def _pending_review_counts(vault: Path) -> dict[str, int]:
    """Count 待审 / 参考稿 source docs by who has to act.

    d: D-class docs whose content scan hit (specialist reviews them); t3: product tables whose cell review or
    independent read-through is unfinished; awaiting_cus: D-class docs waiting on the client (ask_client);
    restricted: tiers this vault deliberately does not publish as 有效 (e.g. T4 email points, or T3 when the
    review gate already passed); reference: 参考稿. total counts only what the specialist still has to review (d + t3).
    """
    state = vault / STATE
    statuses = _json(state / "statuses.json", {}) or {}
    docs_path = state / "docs.jsonl"
    counts = Counter({"d": 0, "t3": 0, "awaiting_cus": 0, "restricted": 0, "reference": 0})
    if isinstance(statuses, dict) and statuses and docs_path.is_file():
        try:
            routes = _json(state / "routes.json", {}) or {}
            t3_open: bool | None = None
            for line in docs_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                doc = json.loads(line)
                st = statuses.get(doc.get("doc_id") or "") or ""
                if st == "参考稿" or doc.get("role") == "reference":
                    counts["reference"] += 1
                elif st != "待审":
                    continue
                elif doc.get("d_unapproved"):
                    waiting = doc.get("d_by") == "pending_client" or \
                        (routes.get(doc.get("item_id") or "") or {}).get("reason") == "awaiting_client"
                    counts["awaiting_cus" if waiting else "d"] += 1
                elif doc.get("tier") == "T3":
                    if t3_open is None:
                        from review_cells import t3_gate_in
                        t3_open = not t3_gate_in(state)[0]
                    counts["t3" if t3_open else "restricted"] += 1
                else:
                    counts["restricted"] += 1
        except (OSError, ValueError):
            pass
    return {**counts, "total": counts["d"] + counts["t3"]}


def gather(vault: Path, vstate: dict[str, Any], level: str = "", reasons: list[str] | None = None) -> dict[str, Any]:
    """vstate is kb_status.gather_vault(); this adds what the dashboard needs on top of it."""
    from claim_id import read_card
    from kb_common import shared_unc
    state = vault / STATE
    config = _json(state / "kb-config.json", {}) or {}
    todo = state / "page-check" / "todo.jsonl"
    unread = None
    if todo.is_file():
        unread = sum(1 for line in todo.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())
    records = list((_json(state / "run-info.json", {}) or {}).get("packages") or [])
    card = next((c for r in records if (c := read_card(Path(r)))), None) or {}
    raw_dirs: list[str] = []
    screen: Counter = Counter()
    for rec in records:
        roots = (_json(Path(rec) / "初筛设置.json", {}) or {}).get("roots") or {}
        raw_dirs += [str(v) for v in (roots.values() if isinstance(roots, dict) else roots) if v]
        screen.update(_screen_counts(Path(rec)))
    folder = vault / FEEDBACK
    pages = sorted(p.name for p in folder.iterdir() if p.suffix.lower() == ".html") if folder.is_dir() else []
    replies = sorted(p.name for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in REPLY_SUFFIXES) \
        if folder.is_dir() else []
    info = vstate.get("info") or {}
    receipt = _json(vault / "05_数据与审核/50_运行记录/compile-enterprise-knowledge-receipt.json", {}) or {}
    links = vstate.get("links") or {}
    dictionary = _json(state / "客户词典.json", {}) or {}
    wp = config.get("website_profile") if isinstance(config.get("website_profile"), dict) else {}
    wp_ind = (wp.get("fields") or {}).get("行业或业务类别") if isinstance(wp.get("fields"), dict) else {}
    industry = str(
        config.get("industry")
        or (wp_ind.get("value") if isinstance(wp_ind, dict) and wp_ind.get("judgment") != "官网不足" else "")
        or dictionary.get("industry")
        or ""
    ).strip()
    industry_judgment = str(
        config.get("industry_judgment")
        or (wp_ind.get("judgment") if isinstance(wp_ind, dict) else "")
        or ("客户词典" if dictionary.get("industry") else "")
    ).strip()
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "project_id": config.get("project_id") or card.get("project_id", ""),
        "company": config.get("company") or info.get("项目名称", ""),
        "industry": industry,
        "industry_judgment": industry_judgment,
        "group": card.get("group", ""),
        "owner": info.get("内容运营负责人") or card.get("owner", ""),
        "website": info.get("官网", ""),
        "mode": build_mode(config, unread),
        "page_check_skip": str((config.get("page_check") or {}).get("skip") or ""),
        "unread_pages": unread,  # None: no page-check todo list in the vault
        "published_at": vstate.get("last_publish") or receipt.get("published_at") or "",
        "build_id": receipt.get("build_id") or "",
        "records": [shared_unc(r) for r in records],
        "raw_dirs": list(dict.fromkeys(shared_unc(d) for d in raw_dirs)),
        "screen_counts": dict(screen),
        "ledgers": {k: (vstate.get("ledger_counts") or {}).get(k, {}) for k in ("CUS", "MAT", "ANM")},
        "pending_review": _pending_review_counts(vault),
        "broken_links": int(links.get("broken") or 0),
        "wiki_broken": int(links.get("wiki_broken") or 0),
        "articles": (vstate.get("articles") or {}).get("total", 0),
        "articles_in_progress": (vstate.get("articles") or {}).get("in_progress", 0),
        "articles_excluded": (vstate.get("articles") or {}).get("excluded", 0),
        "avg_fact_rate": (vstate.get("articles") or {}).get("avg_fact_rate"),
        "website_pages": vstate.get("website_pages", 0),
        "website_oldest": vstate.get("website_oldest") or "",
        "website_stale": bool(vstate.get("website_stale")),
        "website_failed_non404": int((vstate.get("website_health") or {}).get("failed_non404") or 0),
        "website_needs_browser": int((vstate.get("website_health") or {}).get("needs_browser") or 0),
        "guarded_values_on_pages": int(vstate.get("guarded_values_on_pages") or 0),
        "website_thin_after_browser": int((vstate.get("website_health") or {}).get("thin_after_browser") or 0),
        "website_hit_limit": bool((vstate.get("website_health") or {}).get("hit_limit")),
        "unhandled_segments": (vstate.get("coverage") or {}).get("unhandled_segments", 0),
        "uncited_docs": (vstate.get("coverage") or {}).get("uncited_docs", 0),
        "light_version": bool((vstate.get("coverage") or {}).get("light_version")),
        "finalize_ok": (vstate.get("coverage") or {}).get("finalize_ok"),
        "section_counts": (vstate.get("coverage") or {}).get("section_counts") or {},
        "self_test": (vstate.get("coverage") or {}).get("self_test") or {},
        "dictionary_pending": int((vstate.get("coverage") or {}).get("dictionary_pending") or 0),
        "index_exists": bool(vstate.get("index_exists")),
        "confirm_pages": pages,
        "confirm_replies": replies,
        "health": level,
        "reasons": list(reasons or []),
    }


def write_summary(vault: Path, vstate: dict[str, Any], level: str = "", reasons: list[str] | None = None) -> dict[str, Any] | None:
    try:
        data = gather(vault, vstate, level, reasons)
        path = vault / SUMMARY
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return data
    except Exception as exc:  # noqa: BLE001 - a dashboard side channel never fails a publish or check
        print(f"提示：写单库摘要失败（{exc}），不影响发布和体检。", file=sys.stderr)
        return None
