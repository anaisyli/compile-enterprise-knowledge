#!/usr/bin/env python3
"""Website industry & business profiling from already-fetched website snapshots.

Adapted from manage-article-knowledge's website-profile contract:
  - `extract`: reads already-fetched `02_源资料/10_净化原文/官网页面/` (no extra network fetch)
    and outputs compact excerpts (Home, About, Products, Contact) with source URLs.
  - `record`: validates a 4-field profile JSON (`项目英文名称`, `行业或业务类别`, `主要业务与产品`,
    `市场、服务区域与网站语言`), each with `value`, `source`, `evidence`, `judgment`
    (`官网明确` | `根据官网推定` | `官网不足`), and `boundary`, then writes `website_profile`
    and top-level `industry` into `05_数据与审核/70_构建状态/kb-config.json`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from kb_common import write_json
from kb_index import parse_frontmatter


CONFIG_REL = Path("05_数据与审核/70_构建状态/kb-config.json")
WEB_DIR_REL = Path("02_源资料/10_净化原文/官网页面")
PROFILE_FIELDS = (
    "项目英文名称",
    "行业或业务类别",
    "主要业务与产品",
    "市场、服务区域与网站语言",
)
JUDGMENTS = {"官网明确", "根据官网推定", "官网不足"}
PRIORITY_RE = re.compile(
    r"about|company|home|index|product|catalog|categor|service|solution|contact|首页|关于|公司|产品|分类|联系",
    re.I,
)


def _priority_rank(path: Path) -> tuple[int, int, str]:
    name = path.stem.casefold()
    if re.search(r"about|company|关于|公司简介", name):
        return (0, len(name), name)
    if re.search(r"home|index|首页", name):
        return (1, len(name), name)
    if re.search(r"product|catalog|categor|产品|分类", name):
        return (2, len(name), name)
    if re.search(r"contact|联系", name):
        return (3, len(name), name)
    if PRIORITY_RE.search(name):
        return (4, len(name), name)
    return (5, len(name), name)


def extract_website_snippets(vault: Path, *, max_pages: int = 8, max_chars: int = 900) -> dict[str, Any]:
    """Read already-fetched website markdown snapshots for model industry profiling."""
    web_dir = vault / WEB_DIR_REL
    if not web_dir.is_dir():
        return {"vault": str(vault), "pages_found": 0, "pages": []}
    candidates = sorted(web_dir.rglob("*.md"), key=_priority_rank)
    picked: list[dict[str, Any]] = []
    for md in candidates[:max_pages]:
        raw = md.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        fields = parse_frontmatter(raw)
        if fields.get("status") in {"已失效", "待重整", "已替代"}:
            continue
        body = raw.split("\n---\n", 1)[-1].strip()
        # Strip image embeds and collapse whitespace for a compact prompt excerpt.
        clean = re.sub(r"!\[\[[^\]]+\]\]", "", body)
        clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
        picked.append({
            "title": fields.get("title") or md.stem,
            "path": md.relative_to(vault).as_posix(),
            "url": fields.get("source_url") or fields.get("url") or "",
            "excerpt": clean[:max_chars],
        })
    return {
        "vault": str(vault),
        "pages_found": len(candidates),
        "pages": picked,
        "required_fields": list(PROFILE_FIELDS),
        "allowed_judgments": sorted(JUDGMENTS),
    }


def validate_profile(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("fields"), dict):
        raise ValueError("画像 JSON 必须包含 fields 对象")
    fields = data["fields"]
    cleaned: dict[str, dict[str, str]] = {}
    for label in PROFILE_FIELDS:
        item = fields.get(label)
        if not isinstance(item, dict):
            raise ValueError(f"画像 JSON 缺少字段：{label}")
        row: dict[str, str] = {}
        for key in ("value", "source", "evidence", "judgment", "boundary"):
            val = str(item.get(key) or "").strip()
            if not val:
                raise ValueError(f"画像字段「{label}」缺少 {key}")
            row[key] = val
        if row["judgment"] not in JUDGMENTS:
            raise ValueError(f"画像字段「{label}」的 judgment 无效：{row['judgment']}（仅允许：{'、'.join(sorted(JUDGMENTS))}）")
        cleaned[label] = row
    return {
        "status": "completed",
        "profiled_at": str(data.get("profiled_at") or datetime.now().strftime("%Y-%m-%d"))[:10],
        "website_status": str(data.get("website_status") or "可访问").strip(),
        "fields": cleaned,
    }


def record_profile(
    config_path: Path,
    *,
    profile_data: dict[str, Any] | None = None,
    status: str = "success",
    failure_stage: str = "",
    error: str = "",
    retry_when: str = "",
) -> dict[str, Any]:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    if status == "failed":
        existing = cfg.get("website_profile") if isinstance(cfg.get("website_profile"), dict) else {}
        existing.update({
            "status": "failed",
            "failed_at": datetime.now().isoformat(timespec="seconds"),
            "failure_stage": failure_stage or "未知",
            "error": error or "官网暂时无法访问或内容不足",
            "retry_when": retry_when or "官网恢复可访问后重试",
        })
        cfg["website_profile"] = existing
        write_json(config_path, cfg)
        return {"ok": True, "status": "failed", "config": str(config_path)}

    validated = validate_profile(profile_data or {})
    cfg["website_profile"] = validated
    ind = validated["fields"]["行业或业务类别"]
    if ind["judgment"] != "官网不足":
        cfg["industry"] = ind["value"]
        cfg["industry_judgment"] = ind["judgment"]
        cfg["industry_evidence"] = ind["evidence"]
    else:
        cfg["industry_judgment"] = "官网不足"
    write_json(config_path, cfg)
    return {
        "ok": True,
        "status": "completed",
        "config": str(config_path),
        "industry": cfg.get("industry", ""),
        "industry_judgment": cfg.get("industry_judgment", ""),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract website snippets and record verified industry profile.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ext = sub.add_parser("extract", help="Extract compact homepage/About/Products snippets from fetched website pages")
    p_ext.add_argument("--vault", required=True, help="Knowledge base vault folder")
    p_ext.add_argument("--max-pages", type=int, default=8)
    p_ext.add_argument("--output", help="Optional output JSON path")

    p_rec = sub.add_parser("record", help="Validate and record website profile JSON into kb-config.json")
    p_rec.add_argument("--vault", help="Knowledge base vault folder (writes to 05_数据与审核/70_构建状态/kb-config.json)")
    p_rec.add_argument("--config", help="Direct path to kb-config.json")
    p_rec.add_argument("--status", choices=("success", "failed"), default="success")
    p_rec.add_argument("--profile", help="Path to verified profile JSON (required for --status success)")
    p_rec.add_argument("--failure-stage", default="")
    p_rec.add_argument("--error", default="")
    p_rec.add_argument("--retry-when", default="")

    args = parser.parse_args()
    if args.command == "extract":
        result = extract_website_snippets(Path(args.vault).resolve(), max_pages=args.max_pages)
        if args.output:
            write_json(Path(args.output), result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    cfg_path = Path(args.config).resolve() if args.config else (Path(args.vault).resolve() / CONFIG_REL if args.vault else None)
    if cfg_path is None:
        raise SystemExit("请提供 --vault 或 --config")
    profile_data = json.loads(Path(args.profile).read_text(encoding="utf-8-sig")) if args.profile else None
    result = record_profile(
        cfg_path,
        profile_data=profile_data,
        status=args.status,
        failure_stage=args.failure_stage,
        error=args.error,
        retry_when=args.retry_when,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
