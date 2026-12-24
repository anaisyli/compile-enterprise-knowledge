#!/usr/bin/env python3
"""每个知识库自己的《客户词典》：决定每个标题属于哪个小板块，供索引、缺口页、取料、调研和核对共用。

模型不读全文，只看去重后的标题清单（每个标题带出现次数、所在模块、示例文档和开头一句）。

draft   列出标题清单，分批写进 05_数据与审核/70_构建状态/dictionary/（README.md、batch-*.md、
        headings.json，以及要模型填写的 draft.json）。已有词典时只列新标题（--all 全部重列）。
apply   读模型写的 answer-*.jsonl 和 draft.json，逐条检查后写出 客户词典.json
        （程序读）和 05_数据与审核/20_知识库覆盖与缺口/02_客户词典.md（人看），再重建索引。
status  词典是否存在、覆盖多少标题、还有多少新标题没判。

词典只改标签、别名和判断规则，不改任何原文或正式页。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import kb_index
from kb_common import load_jsonl, write_json, write_text
from sections import (DICTIONARY_REL, NOISE_TAGS, classify_evidence, heading_key, load_dictionary,
                      load_sections, normalize_heading, parse_tags)


WORK_REL = Path("05_数据与审核/70_构建状态/dictionary")
READABLE_REL = Path("05_数据与审核/20_知识库覆盖与缺口/02_客户词典.md")
CONFIG_REL = kb_index.CONFIG_REL
BATCH_SIZE = 400
DRAFT_TEMPLATE: dict[str, Any] = {
    "industry": "",
    "sections": {},
    "not_applicable": {},
    "aliases": [],
    "client_terms": [],
    "check": {"patterns": [], "units": [], "standards": []},
}


def read_config(vault: Path) -> dict[str, Any]:
    path = vault / CONFIG_REL
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def ensure_index(vault: Path) -> None:
    info = kb_index.index_info(vault, verify_sources=True)
    if not info.get("exists") or info.get("needs_rebuild"):
        kb_index.build(vault)


def _snippet(text: str, heading: str, limit: int = 70) -> str:
    body = re.sub(r"\s+", " ", str(text or "")).strip()
    if heading and body.casefold().startswith(heading.casefold()):
        body = body[len(heading):].strip(" ：:-–—")
    return body[:limit]


def collect_headings(vault: Path) -> list[dict[str, Any]]:
    """Every distinct heading key of the source layer, with what a person needs to judge it."""
    ensure_index(vault)
    rules = load_sections(read_config(vault))
    conn = sqlite3.connect(kb_index.local_copy(vault))
    try:
        rows = conn.execute(
            "select module, title, parent_section, section, kind, exact_text from evidence "
            "where layer = '原文' and status not in ('已失效', '待重整')"
        ).fetchall()
    finally:
        conn.close()
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for module, title, parent, section, kind, text in rows:
        where, key = heading_key(title or "", parent or "", section or "")
        if not key:
            continue
        item = found.get((where, key))
        if item is None:
            if where == "titles":
                raw = title or ""
            else:
                raw = section if normalize_heading(section or "") == key else (parent or section or "")
            item = found[(where, key)] = {
                "where": where, "key": key, "raw": raw.strip(), "count": 0, "modules": set(),
                "titles": [], "snippet": _snippet(text, raw.strip()),
                "guess": [f"{mk}/{name}" for mk, name in classify_evidence(
                    module=module or "", title=title or "", parent=parent or "", section=section or "",
                    kind="", rules=rules, dictionary={})],
            }
        item["count"] += 1
        item["modules"].add(str(module or "").split("/")[0] or "未分模块")
        if title and title not in item["titles"] and len(item["titles"]) < 2:
            item["titles"].append(title)
    items = sorted(found.values(), key=lambda x: (-x["count"], x["where"], x["key"]))
    for item in items:
        item["modules"] = sorted(item["modules"])
    return items


def allowed_tags(vault: Path, draft: dict[str, Any]) -> dict[str, list[str]]:
    table = load_sections(read_config(vault), draft)
    return {mk: [s["name"] for s in secs] for mk, secs in table.items()}


def _cell(text: Any) -> str:
    return str(text).replace("|", "／").replace("\n", " ").strip()


def draft(vault: Path, *, everything: bool = False, batch_size: int = BATCH_SIZE) -> dict[str, Any]:
    work = vault / WORK_REL
    work.mkdir(parents=True, exist_ok=True)
    current = load_dictionary(vault)
    items = collect_headings(vault)
    if current and not everything:
        items = [i for i in items if i["key"] not in (current.get(i["where"]) or {})]
    for old in [*work.glob("batch-*.md")]:
        old.unlink()
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    for old in work.glob("answer-*.jsonl"):
        archive = work / "旧答案"
        archive.mkdir(exist_ok=True)
        old.rename(archive / f"{stamp}-{old.name}")
    for n, item in enumerate(items, 1):
        item["id"] = f"H{n:04d}"
    write_json(work / "headings.json", items)
    draft_path = work / "draft.json"
    if not draft_path.is_file():
        seed = {k: (current.get(k) if current.get(k) is not None else v) for k, v in DRAFT_TEMPLATE.items()}
        if not seed.get("industry"):
            cfg = read_config(vault)
            wp_ind = ((cfg.get("website_profile") or {}).get("fields") or {}).get("行业或业务类别") or {}
            seed["industry"] = str(cfg.get("industry") or (wp_ind.get("value") if wp_ind.get("judgment") != "官网不足" else "") or "").strip()
        write_json(draft_path, seed)
    tags = allowed_tags(vault, json.loads(draft_path.read_text(encoding="utf-8")))
    batches = [items[i:i + batch_size] for i in range(0, len(items), batch_size)] or [[]]
    for b, chunk in enumerate(batches, 1):
        lines = [
            f"# 标题清单 第 {b}/{len(batches)} 批",
            "",
            "按 README.md 判断每个标题属于哪个小板块，答案写进同目录 "
            f"`answer-{b:03d}.jsonl`，每行一个：`{{\"id\": \"H0001\", \"tags\": [\"company/公司介绍\"]}}`。",
            "",
            "| 编号 | 标题 | 次数 | 模块 | 示例文档 | 开头一句 | 关键词初判 |",
            "| --- | --- | ---: | --- | --- | --- | --- |",
        ]
        for i in chunk:
            label = i["raw"] if i["where"] == "headings" else f"（文档标题）{i['raw']}"
            lines.append(f"| {i['id']} | {_cell(label)} | {i['count']} | {_cell('、'.join(i['modules']))} | "
                         f"{_cell(i['titles'][0] if i['titles'] else '')} | {_cell(i['snippet'])} | {_cell('、'.join(i['guess']))} |")
        write_text(work / f"batch-{b:03d}.md", "\n".join(lines) + "\n")
    tag_lines = [f"- `{mk}`：" + "、".join(f"`{mk}/{n}`" for n in names) for mk, names in tags.items()]
    readme = f"""# 客户词典：给标题归小板块

知识库：{vault.name}
本次要判断的标题：{len(items)} 个，分 {len(batches)} 批（`batch-001.md` …）。{'已有词典，只列了新标题。' if current and not everything else ''}

## 你要做的两件事

### 1. 逐批给标题归小板块
- 每个标题写一行到 `answer-<批号>.jsonl`：`{{"id": "H0001", "tags": ["company/公司介绍"]}}`。
- 一个标题可以属于几个小板块；不属于任何小板块的（导航、页脚、“Leave a Message”“Skip to content”、目录、联系方式、纯标题党）写 `"tags": ["noise"]`。
- 按标题本身讲的是什么判断，不按它出现在哪个模块判断：画册里的公司简介页照样归 `company/公司介绍`。
- “关键词初判”只是通用词的猜测，常常不对，不要照抄。
- 严禁偷懒把整批标题统一标成 `noise`：`apply` 会拦截异常高比例 `noise` 或大面积把初判业务标题标成噪音的答案。
- 每个编号都要有答案，`apply` 会逐条检查。

可用的小板块（`模块/小板块`）：
{chr(10).join(tag_lines)}

要加本客户专有的小板块，先在 `draft.json` 的 `sections` 里加（见下），再在答案里用。

### 2. 填 `draft.json`（整库一份）
- `industry`：一句话行业，如“PCB 水平湿制程设备配件”。
- `sections`：本客户自己的词，按模块写：`{{"product": [{{"name": "参数", "keywords": ["CAS", "molecular weight"]}}]}}`。用于以后新标题的自动归类和写作检索；只写本行业、本客户真会出现的词。英文按整词比对，词尾 `*` 表示前缀。
- `not_applicable`：对这个客户不适用的小板块和理由，如 `{{"company/生产设备与工艺": "贸易商，无自有工厂"}}`。缺口页不再把它算缺口。只在资料或客户明确说明时才写。
- `aliases`：产品和术语的中英别名，`[{{"zh": ["铜三肽-1"], "en": ["Copper Tripeptide-1", "GHK-Cu"]}}]`。
- `client_terms`：只属于这个客户的说法（品牌、站点名、自有系列名），命中就算客户专属、不外部调研。
- `check`：本行业硬事实的写法，`patterns`（正则，如 CAS 号 `\\\\b\\\\d{{2,7}}-\\\\d{{2}}-\\\\d\\\\b`）、`units`、`standards`。

都写完后运行：`python kb_dictionary.py apply --vault "<知识库>"`。
"""
    write_text(work / "README.md", readme)
    return {"vault": str(vault), "headings": len(items), "batches": len(batches), "work": str(work)}


def _load_answers(work: Path) -> dict[str, list[str]]:
    answers: dict[str, list[str]] = {}
    for path in sorted(work.glob("answer-*.jsonl")):
        for row in load_jsonl(path):
            hid = str(row.get("id") or "").strip()
            tags = row.get("tags")
            if not hid:
                continue
            answers[hid] = [str(t) for t in (tags if isinstance(tags, list) else [tags]) if str(t).strip()]
    return answers


def _is_noise_tags(values: list[str] | None) -> bool:
    return bool(values) and all(str(v).strip().casefold() in NOISE_TAGS for v in values)


def validate(vault: Path, items: list[dict[str, Any]], answers: dict[str, list[str]],
             draft_data: dict[str, Any], *, allow_high_noise: bool = False) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    tags = allowed_tags(vault, draft_data)
    valid = {f"{mk}/{n}" for mk, names in tags.items() for n in names}
    missing = [i["id"] for i in items if i["id"] not in answers]
    if missing:
        errors.append(f"{len(missing)} 个标题没有答案：{'、'.join(missing[:20])}{' …' if len(missing) > 20 else ''}")
    for hid, values in answers.items():
        if not values:
            errors.append(f"{hid} 的 tags 是空的；不属于任何小板块写 noise")
        for value in values:
            if value.strip().casefold() in NOISE_TAGS:
                continue
            if value.strip() not in valid:
                errors.append(f"{hid} 用了不存在的小板块：{value}")
    if not allow_high_noise and items and not missing:
        noise_items = [i for i in items if _is_noise_tags(answers.get(i["id"]))]
        if len(items) >= 20 and len(noise_items) / len(items) >= 0.85:
            pct = round(len(noise_items) * 100 / len(items))
            errors.append(
                f"本批 {len(noise_items)}/{len(items)}（{pct}%）个标题被标为 noise，疑似批量敷衍标注；"
                "请逐条对照 batch-*.md 的标题与开头一句重新归类（如经人工核实确为导航/页脚噪音，可加 --allow-high-noise 重跑）"
            )
        guessed = [i for i in items if i.get("guess")]
        guessed_noise = [i for i in guessed if _is_noise_tags(answers.get(i["id"]))]
        if len(guessed) >= 5 and len(guessed_noise) / len(guessed) >= 0.80:
            samples = "；".join(str(i.get("raw") or i["id"])[:40] for i in guessed_noise[:5])
            errors.append(
                f"脚本初判命中业务小板块的 {len(guessed)} 个标题中有 {len(guessed_noise)} 个被标为 noise"
                f"（示例：{samples}），疑似误把业务标题批量标为噪音；请复核后重跑（确认无误可加 --allow-high-noise）"
            )
    for tag in (draft_data.get("not_applicable") or {}):
        if tag not in valid:
            errors.append(f"not_applicable 里的小板块不存在：{tag}")
    for kind in ("patterns",):
        for pattern in (draft_data.get("check") or {}).get(kind) or []:
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"check.patterns 正则写错：{pattern}（{exc}）")
    for group in draft_data.get("aliases") or []:
        if not isinstance(group, dict) or not (group.get("zh") or group.get("en")):
            errors.append(f"aliases 格式不对：{group}")
    if not str(draft_data.get("industry") or "").strip():
        warnings.append("draft.json 没写 industry（一句话行业）")
    raw_titles = " ".join(i["raw"] for i in items).casefold()
    for mk, entries in (draft_data.get("sections") or {}).items():
        for entry in entries if isinstance(entries, list) else []:
            unused = [w for w in entry.get("keywords") or [] if str(w).rstrip("*").casefold() not in raw_titles]
            if items and unused and len(unused) == len(entry.get("keywords") or []):
                warnings.append(f"sections.{mk}.{entry.get('name')} 的词在本库标题里一个都没出现，只会对以后的新标题生效，确认是本客户会用的词：{'、'.join(map(str, unused[:6]))}")
    return errors, warnings


def readable(vault: Path, dictionary: dict[str, Any]) -> str:
    by_tag: dict[str, list[str]] = defaultdict(list)
    noise = 0
    for where in ("headings", "titles"):
        for key, values in (dictionary.get(where) or {}).items():
            parsed = parse_tags(values) or []
            if not parsed:
                noise += 1
            for mk, name in parsed:
                by_tag[f"{mk}/{name}"].append(key)
    total = len(dictionary.get("headings") or {}) + len(dictionary.get("titles") or {})
    lines = [
        "# 客户词典",
        "",
        "<!-- compile-enterprise-knowledge -->",
        f"更新于 {dictionary.get('updated', '')}。行业：{dictionary.get('industry') or '未写'}。",
        "",
        f"共判断 {total} 个标题，其中 {noise} 个是导航或噪音。程序按这张词典给原文贴小板块标签，"
        "缺口页、写作取料、外部调研和引用核对都用它。要改就改 `05_数据与审核/70_构建状态/dictionary/` 里的答案后重跑 "
        "`kb_dictionary.py apply`，不要手改 JSON。",
        "",
    ]
    na = dictionary.get("not_applicable") or {}
    if na:
        lines += ["## 不适用的小板块", "", *[f"- {tag}：{reason}" for tag, reason in na.items()], ""]
    lines += ["## 各小板块对应的标题", "", "| 小板块 | 标题数 | 示例 |", "| --- | ---: | --- |"]
    for tag in sorted(by_tag):
        keys = by_tag[tag]
        lines.append(f"| {tag} | {len(keys)} | {_cell('；'.join(keys[:6]))} |")
    lines.append("")
    if dictionary.get("aliases"):
        lines += ["## 中英别名", ""]
        for group in dictionary["aliases"]:
            lines.append(f"- {' / '.join(group.get('zh') or [])} = {' / '.join(group.get('en') or [])}")
        lines.append("")
    if dictionary.get("client_terms"):
        lines += ["## 客户专属说法（缺口问客户，不外部调研）", "", "、".join(dictionary["client_terms"]), ""]
    check = dictionary.get("check") or {}
    if any(check.get(k) for k in ("patterns", "units", "standards")):
        lines += ["## 硬事实写法（写完核对用）", ""]
        for k, label in (("patterns", "格式"), ("units", "单位"), ("standards", "标准")):
            if check.get(k):
                lines.append(f"- {label}：" + "、".join(f"`{v}`" for v in check[k]))
        lines.append("")
    project_sections = dictionary.get("sections") or {}
    if project_sections:
        lines += ["## 本客户自己的归类词", ""]
        for mk, entries in project_sections.items():
            for entry in entries:
                lines.append(f"- {mk}/{entry.get('name')}：" + "、".join(entry.get("keywords") or []))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def apply(vault: Path, *, rebuild: bool = True, allow_high_noise: bool = False) -> dict[str, Any]:
    work = vault / WORK_REL
    heads_path = work / "headings.json"
    draft_path = work / "draft.json"
    if not heads_path.is_file() or not draft_path.is_file():
        raise SystemExit(f"先运行 kb_dictionary.py draft --vault \"{vault}\"")
    items = json.loads(heads_path.read_text(encoding="utf-8"))
    draft_data = {**DRAFT_TEMPLATE, **json.loads(draft_path.read_text(encoding="utf-8"))}
    answers = _load_answers(work)
    errors, warnings = validate(vault, items, answers, draft_data, allow_high_noise=allow_high_noise)
    if errors:
        return {"ok": False, "errors": errors, "warnings": warnings}
    dictionary = load_dictionary(vault)
    dictionary.setdefault("headings", {})
    dictionary.setdefault("titles", {})
    for item in items:
        values = answers[item["id"]]
        dictionary[item["where"]][item["key"]] = ["noise"] if all(v.strip().casefold() in NOISE_TAGS for v in values) else \
            [v.strip() for v in values if v.strip().casefold() not in NOISE_TAGS]
    for key in ("industry", "sections", "not_applicable", "aliases", "client_terms", "check"):
        dictionary[key] = draft_data.get(key, DRAFT_TEMPLATE[key])
    dictionary["schema"] = 1
    dictionary["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    dictionary["headings"] = dict(sorted(dictionary["headings"].items()))
    dictionary["titles"] = dict(sorted(dictionary["titles"].items()))
    write_json(vault / DICTIONARY_REL, dictionary)
    write_text(vault / READABLE_REL, readable(vault, dictionary))
    result: dict[str, Any] = {"ok": True, "applied": len(items), "warnings": warnings,
                              "dictionary": str(vault / DICTIONARY_REL), "readable": str(vault / READABLE_REL)}
    if rebuild:
        result["index"] = kb_index.build(vault)
    return result


def status(vault: Path) -> dict[str, Any]:
    dictionary = load_dictionary(vault)
    if not dictionary:
        return {"exists": False, "next": f"python kb_dictionary.py draft --vault \"{vault}\""}
    items = collect_headings(vault)
    new = [i for i in items if i["key"] not in (dictionary.get(i["where"]) or {})]
    return {
        "exists": True,
        "updated": dictionary.get("updated", ""),
        "industry": dictionary.get("industry", ""),
        "headings_judged": len(dictionary.get("headings") or {}) + len(dictionary.get("titles") or {}),
        "new_headings": len(new),
        "new_passages": sum(i["count"] for i in new),
        "next": f"python kb_dictionary.py draft --vault \"{vault}\"" if new else "",
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("draft")
    d.add_argument("--vault", required=True)
    d.add_argument("--all", action="store_true", help="已有词典时也全部重列")
    d.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    a = sub.add_parser("apply")
    a.add_argument("--vault", required=True)
    a.add_argument("--no-index", action="store_true", help="只写词典，不重建索引")
    a.add_argument("--allow-high-noise", action="store_true", help="人工核实确属高比例噪音时放行高 noise 占比拦截")
    s = sub.add_parser("status")
    s.add_argument("--vault", required=True)
    args = parser.parse_args()
    vault = Path(args.vault)
    if args.command == "draft":
        result = draft(vault, everything=args.all, batch_size=args.batch_size)
    elif args.command == "apply":
        result = apply(vault, rebuild=not args.no_index, allow_high_noise=args.allow_high_noise)
    else:
        result = status(vault)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
