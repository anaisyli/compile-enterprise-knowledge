#!/usr/bin/env python3
"""Hand product-table cells to a model one batch at a time, and keep every judgment.

Rules cannot clean free text that salespeople typed into product columns, so each distinct
cell is judged once. Judgments are keyed by the cell's text, so they carry over to reruns
and to the next client in the same trade.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from guard_blocks import HARD_PATTERNS, ROW_PATTERNS, load_vocabulary, unknown_words
from kb_common import BUILD_DIRECTORY, load_config, load_json, load_jsonl, normalize_space, run_lock, short_hash, write_json, write_jsonl, write_text


REVIEW_DIRECTORY = "cell-review"
DECISIONS = "decisions.jsonl"
COLUMNS = "sheet-columns.json"
AUDIT = "t3-audit.json"
VALID = {"keep", "drop", "part"}
ROLES = {"style", "name", "description", "fabric", "size", "picture", "drop"}
MIN_AUDITED_FILES = 20

INSTRUCTIONS = """# 产品表单元格判断

每个批次文件一行一个单元格：`cell_key`、`role`（这一格所在的列）、`text`（原文）。
逐行判断，把结果写到同目录、同编号的 `answer-NNN.jsonl`，一行一个：

```json
{"cell_key": "...", "decision": "keep"}
{"cell_key": "...", "decision": "drop"}
{"cell_key": "...", "decision": "part", "keep_text": "原文里逐字存在的一段"}
```

- keep：整格都是产品信息，比如款号、品名、面料成分、克重、工艺、尺码。
- drop：整格不能进库，比如价格或成本（包括 19/m、5元每件这类写法）、数量、装箱、客户名或客户品牌、合作 IP、人名、日期、内部备注、供应商名。
- part：有用和不能用的混在一起。keep_text 只能是原文中连续的一段，不改写、不拼接、不翻译。

拿不准就 drop。少一格信息可以以后补，混进一个客户名就是事故。

`templates.jsonl` 是表格模板，每行给出表头和几行样本。请确认每一列是什么，写到 `template-answers.jsonl`：

```json
{"signature": "...", "roles": {"B": "style", "D": "description", "F": "drop"}}
```

可用的列：style 款号、name 品名、description 描述、fabric 面料、size 尺码、picture 图片、drop 不要。款号列里如果是序号或 Excel 日期数字，标 drop。
"""


def review_dir(out: Path) -> Path:
    return out / BUILD_DIRECTORY / REVIEW_DIRECTORY


def cell_key(text: str) -> str:
    return short_hash(normalize_space(text), 16)


def cell_key_for(role: str, text: str) -> str:
    """Role-scoped cell key so the same text in different columns can be judged independently."""
    return short_hash(f"{role}|{normalize_space(text)}", 16)


def lookup_decision(decisions: dict[str, dict[str, Any]], role: str, text: str) -> dict[str, Any] | None:
    """Check the role-scoped key first; fall back to legacy text-only key for existing vaults."""
    return decisions.get(cell_key_for(role, text)) or decisions.get(cell_key(text))


def row_cell_items(block: dict[str, Any]) -> list[dict[str, str]]:
    """Original spreadsheet cells when recorded; fall back to legacy ' / ' splitting for older builds."""
    raw_items = block.get("cell_items")
    if isinstance(raw_items, list) and raw_items:
        return [
            {"role": str(item.get("role") or ""), "text": normalize_space(str(item.get("text") or ""))}
            for item in raw_items
            if str(item.get("text") or "").strip()
        ]
    items: list[dict[str, str]] = []
    for role, value in (block.get("cells") or {}).items():
        for piece in str(value).split(" / "):
            clean = normalize_space(piece)
            if clean:
                items.append({"role": role, "text": clean})
    return items


def squeezed(text: str) -> str:
    return re.sub(r"\s+", "", text)


def load_decisions(out: Path) -> dict[str, dict[str, Any]]:
    return {record["cell_key"]: record for record in load_jsonl(review_dir(out) / DECISIONS)}


def load_columns(out: Path) -> dict[str, dict[str, str]]:
    path = review_dir(out) / COLUMNS
    return load_json(path) if path.is_file() else {}


def t3_gate(out: Path) -> tuple[bool, str]:
    """T3 opens only when every cell was judged and someone read the result independently."""
    return t3_gate_in(out / BUILD_DIRECTORY)


def t3_gate_in(build: Path) -> tuple[bool, str]:
    """t3_gate on a build-state folder: a run's 04_知识库构建 or a vault's 05_数据与审核/70_构建状态."""
    progress = progress_in(build)
    if progress["cells_total"] == 0:
        return False, "还没有导出产品表单元格"
    if progress["cells_decided"] < progress["cells_total"]:
        return False, f"还有 {progress['cells_total'] - progress['cells_decided']} 个单元格没判断"
    audit_path = build / REVIEW_DIRECTORY / AUDIT
    audit = load_json(audit_path) if audit_path.is_file() else {}
    if audit.get("passed") is not True or int(audit.get("files_read", 0)) < MIN_AUDITED_FILES:
        return False, f"缺少独立通读记录：{AUDIT} 要写明 passed: true、files_read 至少 {MIN_AUDITED_FILES}"
    quality_issues = audit_t3_quality(build)
    if quality_issues:
        return False, "T3 质量兜底未通过：" + "；".join(quality_issues[:3])
    return True, ""


def all_cells(out: Path) -> dict[str, dict[str, str]]:
    return cells_in(out / BUILD_DIRECTORY)


BENCHMARK_DOC_RE = re.compile(r"(?i)价格依据|价格参考|对标|竞品|benchmark|competitor")


def cells_in(build: Path) -> dict[str, dict[str, str]]:
    cells: dict[str, dict[str, str]] = {}
    docs = {doc["doc_id"]: doc for doc in load_jsonl(build / "docs.jsonl")}
    for block in load_jsonl(build / "blocks-raw.jsonl"):
        if block["kind"] != "row" or docs.get(block["doc_id"], {}).get("tier") != "T3":
            continue
        doc_title = str(docs.get(block["doc_id"], {}).get("title") or "")
        is_benchmark = bool(BENCHMARK_DOC_RE.search(doc_title) or BENCHMARK_DOC_RE.search(str(block.get("sheet_name") or "")))
        for item in row_cell_items(block):
            role, text = item["role"], item["text"]
            key = cell_key_for(role, text)
            entry = cells.setdefault(key, {"role": role, "text": text, "legacy_key": cell_key(text)})
            if is_benchmark:
                entry["benchmark"] = True
    return cells


META_SHEET_RE = re.compile(r"(?i)说明|待核|价格依据|价格参考|备注|变更记录|分类汇总|目录|notes?|readme|summary")


def audit_t3_quality(build: Path) -> list[str]:
    """Catch catastrophic T3 regressions (vanished sheets, emptied descriptions, >60% row loss)."""
    raw_path, kept_path, docs_path = build / "blocks-raw.jsonl", build / "blocks.jsonl", build / "docs.jsonl"
    if not (raw_path.is_file() and kept_path.is_file() and docs_path.is_file()):
        return []
    t3_docs = {d["doc_id"]: d.get("title") or d["doc_id"] for d in load_jsonl(docs_path) if d.get("tier") == "T3"}
    if not t3_docs:
        return []
    raw_rows: dict[tuple[str, str], int] = {}
    raw_desc: dict[tuple[str, str], int] = {}
    for b in load_jsonl(raw_path):
        if b.get("kind") == "row" and b.get("doc_id") in t3_docs:
            sheet = str(b.get("sheet_name") or b.get("group") or "")
            if META_SHEET_RE.search(sheet):
                continue
            k = (b["doc_id"], sheet)
            raw_rows[k] = raw_rows.get(k, 0) + 1
            if (b.get("cells") or {}).get("description"):
                raw_desc[k] = raw_desc.get(k, 0) + 1
    kept_rows: dict[tuple[str, str], int] = {}
    kept_desc: dict[tuple[str, str], int] = {}
    for b in load_jsonl(kept_path):
        if b.get("kind") == "row" and b.get("doc_id") in t3_docs and b.get("status") in {"kept", "flagged", "pending_client"}:
            sheet = str(b.get("sheet_name") or b.get("group") or "")
            if META_SHEET_RE.search(sheet):
                continue
            k = (b["doc_id"], sheet)
            kept_rows[k] = kept_rows.get(k, 0) + 1
            if (b.get("cells") or {}).get("description"):
                kept_desc[k] = kept_desc.get(k, 0) + 1
    issues: list[str] = []
    for k, total in sorted(raw_rows.items()):
        did, sheet = k
        label = f"{t3_docs[did]} / {sheet}"
        kept = kept_rows.get(k, 0)
        if total >= 5 and kept == 0:
            issues.append(f"整页消失：{label}（原 {total} 行 → 留 0 行）")
        elif total >= 10 and (total - kept) / total > 0.6:
            issues.append(f"删行比例异常：{label}（原 {total} 行 → 留 {kept} 行）")
        if raw_desc.get(k, 0) >= 5 and kept_desc.get(k, 0) == 0:
            issues.append(f"描述列整列清空：{label}（原 {raw_desc[k]} 条描述 → 留 0 条）")
    return issues


SAFE_STYLE = re.compile(r"^[A-Za-z]{1,6}[-_/\s]?[A-Za-z0-9]{1,10}(?:[-_/\s][A-Za-z0-9]{1,8})?$")
SAFE_SIZE_SPEC = re.compile(
    r"^(?:[X2-6]*[SML]|ONE\s*SIZE|FREE\s*SIZE|\d+(?:\.\d+)?(?:\s*[×xX*±/\-~]\s*\d+(?:\.\d+)?)*"
    r"\s*(?:mm|cm|m|inch|in|g|kg|gsm|oz|ml|l|w|v|hz|nits|%|寸|厘米|毫米|克|公斤)?)+$",
    re.I,
)


def safe_auto_keep(cell: dict[str, str], allowed_words: set[str], forbidden: re.Pattern[str] | None) -> bool:
    """True when a structured cell (style, size, clean fabric/spec) has no risk signals and needs no manual look.

    Free-text description cells and any cell matching a price/quantity/quote/note/customer pattern
    always go to batch-*.jsonl for review.
    """
    role, text = cell.get("role", ""), cell.get("text", "").strip()
    if cell.get("benchmark"):
        return False
    if not text or len(text) > 80 or role not in {"style", "size", "fabric"}:
        return False
    if forbidden and forbidden.search(text):
        return False
    if any(p.search(text) for p in (*HARD_PATTERNS.values(), *ROW_PATTERNS.values())):
        return False
    if role == "style":
        return bool(SAFE_STYLE.fullmatch(text) and any(c.isalpha() for c in text) and any(c.isdigit() for c in text))
    if role == "size" and SAFE_SIZE_SPEC.fullmatch(text):
        return True
    return not unknown_words(text, allowed_words) and not re.search(r"[：:；;，,。！？!?]", text)


def allowed_cell_words(build: Path) -> tuple[set[str], re.Pattern[str] | None]:
    config_path = build / "kb-config.json"
    config = load_config(config_path if config_path.is_file() else None)
    review_path = build / "review-decisions.json"
    review = load_json(review_path) if review_path.is_file() else {}
    words = load_vocabulary(config, review)
    terms_path = build / "guard-terms.json"
    forbidden = None
    if terms_path.is_file():
        terms = load_json(terms_path)
        bad = [re.escape(t) for t in terms.get("hard", []) + terms.get("soft", []) if t]
        if bad:
            forbidden = re.compile("(?i)(?:" + "|".join(bad) + ")")
    return words, forbidden


def progress_of(out: Path) -> dict[str, int]:
    return progress_in(out / BUILD_DIRECTORY)


def progress_in(build: Path) -> dict[str, int]:
    cells = cells_in(build)
    decided = {record["cell_key"] for record in load_jsonl(build / REVIEW_DIRECTORY / DECISIONS)}
    return {
        "cells_total": len(cells),
        "cells_decided": sum(1 for key, cell in cells.items() if key in decided or cell.get("legacy_key") in decided),
    }


def export(out: Path, batch_size: int) -> dict[str, Any]:
    folder = review_dir(out)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("batch-*.jsonl"):
        old.unlink()
    build = out / BUILD_DIRECTORY
    decided = load_decisions(out)
    allowed_words, forbidden = allowed_cell_words(build)
    auto_kept = 0
    cells = all_cells(out)
    for key, cell in cells.items():
        if key not in decided and cell.get("legacy_key") not in decided and safe_auto_keep(cell, allowed_words, forbidden):
            decided[key] = {"cell_key": key, "decision": "keep", "auto": True}
            auto_kept += 1
    if auto_kept:
        write_jsonl(folder / DECISIONS, decided.values())
    pending = [
        {"cell_key": key, "role": cell["role"], "text": cell["text"]}
        for key, cell in cells.items()
        if key not in decided and cell.get("legacy_key") not in decided
    ]
    for index in range(0, len(pending), batch_size):
        write_jsonl(folder / f"batch-{index // batch_size + 1:03d}.jsonl", pending[index:index + batch_size])
    columns = load_columns(out)
    templates = load_json(out / BUILD_DIRECTORY / "sheet-templates.json") if (out / BUILD_DIRECTORY / "sheet-templates.json").is_file() else {}
    todo = []
    for signature, template in templates.items():
        if signature in columns:
            continue
        samples = [{c: v[:80] for c, v in row.items()} for row in template["samples"]]
        todo.append({"signature": signature, "headers": template["headers"], "current_roles": template["roles"],
                     "samples": samples, "files": len(template["files"])})
    write_jsonl(folder / "templates.jsonl", todo)
    write_text(folder / "README.md", INSTRUCTIONS)
    characters = sum(len(cell["text"]) for cell in pending)
    return {"cells_to_judge": len(pending), "auto_kept": auto_kept, "batches": (len(pending) + batch_size - 1) // batch_size,
            "characters": characters, "templates_to_judge": len(todo), "folder": str(folder)}


def collect(out: Path) -> dict[str, Any]:
    """Validate answers and merge them. A part that is not verbatim is rejected, not trusted."""
    folder = review_dir(out)
    cells = all_cells(out)
    legacy_to_new = {cell["legacy_key"]: key for key, cell in cells.items() if cell.get("legacy_key")}
    decided = load_decisions(out)
    rejected = []
    for path in sorted(folder.glob("answer-*.jsonl")):
        for record in load_jsonl(path):
            key, decision = record.get("cell_key"), record.get("decision")
            cell_obj = cells.get(key) or (cells.get(legacy_to_new[key]) if key in legacy_to_new else None)
            if cell_obj is None or decision not in VALID:
                rejected.append({"file": path.name, "cell_key": key, "why": "未知单元格或无效判断"})
                continue
            if decision == "part":
                keep = normalize_space(record.get("keep_text", ""))
                if not keep or squeezed(keep) not in squeezed(cell_obj["text"]):
                    rejected.append({"file": path.name, "cell_key": key, "why": "keep_text 不是原文中的一段"})
                    continue
                record["keep_text"] = keep
            decided[key] = {"cell_key": key, "decision": decision, **({"keep_text": record["keep_text"]} if decision == "part" else {})}
    write_jsonl(folder / DECISIONS, decided.values())

    columns = load_columns(out)
    for record in load_jsonl(folder / "template-answers.jsonl"):
        roles = {column: role for column, role in (record.get("roles") or {}).items() if role in ROLES}
        if record.get("signature") and roles:
            columns[record["signature"]] = roles
    write_json(folder / COLUMNS, columns)
    return {"decided": len(decided), "rejected": len(rejected), "rejections": rejected[:10], "templates": len(columns),
            **progress_of(out)}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Product-table cell review: export batches, collect answers, report progress.")
    parser.add_argument("command", choices=["export", "collect", "status"])
    parser.add_argument("--out", required=True, help="Run directory")
    parser.add_argument("--batch-size", type=int, default=150)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not run_lock(Path(args.out).resolve(), f"review_cells.py {args.command}"):
        return 3
    out = Path(args.out).resolve()
    if args.command == "export":
        report = export(out, args.batch_size)
    elif args.command == "collect":
        report = collect(out)
    else:
        passed, reason = t3_gate(out)
        report = {**progress_of(out), "t3_gate": passed, "t3_gate_reason": reason}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
