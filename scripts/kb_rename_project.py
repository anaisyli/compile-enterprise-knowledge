#!/usr/bin/env python3
"""Safely rename a published project vault's project ID (e.g. P-010 -> P-001).

Updates:
- the vault folder name (P-010_<name> -> P-001_<name>),
- kb-config.json project_id and CUS/MAT/ANM IDs across 05_数据与审核/70_构建状态/,
- markdown wikilinks, ledger headers, and 项目ID across the vault (excluding 60_版本归档),
- historical writing records under 04_文章任务/,
- compile-enterprise-knowledge-receipt.json file hashes so future publishes proceed cleanly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

from kb_common import load_json
from kb_project import PROJECT_ID
from kb_relink import check_links
from publish_vault import ARCHIVE, PROJECT_INFO, RECEIPT, normalized_hash

STATE_DIR = "05_数据与审核/70_构建状态"
TASKS_DIR = "04_文章任务"
STATE_FILES = (
    "governance-state.json",
    "governance.json",
    "writing-guards.json",
    "client-notes.jsonl",
    "governance-ids.json",
    "review-queue.jsonl",
    "blocks.jsonl",
    "blocks-raw.jsonl",
    "reviewed-pages.json",
)


def _detect_old_id(vault: Path) -> str:
    cfg_path = vault / STATE_DIR / "kb-config.json"
    if cfg_path.is_file():
        pid = (load_json(cfg_path).get("project_id") or "").strip()
        if PROJECT_ID.match(pid):
            return pid
    match = re.match(r"^([A-Z]-\d{3})_", vault.name)
    if match:
        return match.group(1)
    raise SystemExit(f"识别不到原项目编号（{cfg_path} 无 project_id 且目录名不是 P-XXX_... 格式）：{vault}")


def _new_folder_name(old_name: str, old_id: str, new_id: str) -> str:
    if old_name.startswith(f"{old_id}_"):
        return f"{new_id}_{old_name[len(old_id) + 1:]}"
    if old_name.startswith(old_id):
        return f"{new_id}{old_name[len(old_id):]}"
    return f"{new_id}_{old_name}"


def _write_lf(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def rename_project(vault: Path, new_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    vault = vault.resolve()
    if not vault.is_dir():
        raise SystemExit(f"找不到知识库目录：{vault}")
    if not PROJECT_ID.match(new_id):
        raise SystemExit(f"新项目编号格式应为 P-001 这样：{new_id}")

    old_id = _detect_old_id(vault)
    if old_id == new_id:
        return {
            "changed": False,
            "dry_run": dry_run,
            "old_id": old_id,
            "new_id": new_id,
            "old_vault": str(vault),
            "new_vault": str(vault),
        }

    old_folder = vault.name
    new_folder = _new_folder_name(old_folder, old_id, new_id)
    new_vault = vault.parent / new_folder
    if new_vault != vault and new_vault.exists():
        raise SystemExit(f"目标知识库目录已存在，不覆盖：{new_vault}")

    id_re = re.compile(rf"(?<![A-Za-z0-9]){re.escape(old_id)}(-(?:CUS|MAT|ANM)-\d{{3}}(?:\.\d+)?)(?![A-Za-z0-9])")
    pid_line_re = re.compile(rf"(项目ID[:：]\s*){re.escape(old_id)}(?![A-Za-z0-9])")
    old_quoted = quote(old_folder)
    new_quoted = quote(new_folder)

    project_info_rel = PROJECT_INFO.as_posix()
    skip_dirs = {ARCHIVE.as_posix(), STATE_DIR, TASKS_DIR}
    active_md: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(vault):
        rel_dir = Path(dirpath).relative_to(vault).as_posix()
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d not in {TASKS_DIR, ".obsidian"}]
        else:
            dirnames[:] = [
                d for d in dirnames
                if f"{rel_dir}/{d}" not in skip_dirs and d != ".obsidian"
            ]
        for fname in filenames:
            if fname.casefold().endswith(".md"):
                page = Path(dirpath) / fname
                active_md.append((page.relative_to(vault).as_posix(), page))
    active_md.sort(key=lambda pair: pair[0])

    existing_stems = {page.stem for _, page in active_md}
    protected_stems = [
        (id_re.sub(rf"{new_id}\1", stem), stem)
        for stem in sorted(existing_stems, key=len, reverse=True)
        if id_re.search(stem)
    ]

    def _restore_protected_target(m: re.Match[str]) -> str:
        prefix, target = m.group(1), m.group(2)
        for wrong_stem, real_stem in protected_stems:
            if wrong_stem in target:
                target = target.replace(wrong_stem, real_stem)
        return f"{prefix}{target}"

    def rewrite_ids(text: str) -> str:
        return id_re.sub(rf"{new_id}\1", text)

    def rewrite_markdown(text: str, *, is_project_info: bool = False) -> str:
        updated = rewrite_ids(text)
        updated = pid_line_re.sub(rf"\g<1>{new_id}", updated)
        updated = updated.replace(f"[[{old_folder}/", f"[[{new_folder}/")
        updated = updated.replace(f"![[{old_folder}/", f"![[{new_folder}/")
        if old_quoted != old_folder:
            updated = updated.replace(old_quoted, new_quoted)
        if protected_stems:
            updated = re.sub(r"(!?\[\[)([^\]\n#|]+)", _restore_protected_target, updated)
        if is_project_info:
            updated = re.sub(
                r"(?m)^(- Obsidian项目路径[:：].*)$",
                lambda m: m.group(1).replace(old_folder, new_folder),
                updated,
            )
        return updated

    # Warn if any customer confirmation batch is currently in-flight ('sent').
    sent_cus_warning: list[str] = []
    state_json_path = vault / STATE_DIR / "governance-state.json"
    if state_json_path.is_file():
        try:
            st_data = load_json(state_json_path)
            sent_cus_warning = sorted(
                k for k, item in (st_data.get("items") or {}).items()
                if isinstance(item, dict) and item.get("ledger") == "CUS" and item.get("status") == "sent"
            )
        except (OSError, ValueError):
            pass

    md_updated: list[str] = []
    for rel, page in active_md:
        raw = page.read_text(encoding="utf-8", errors="replace")
        new_text = rewrite_markdown(raw, is_project_info=(rel == project_info_rel))
        if new_text != raw:
            md_updated.append(rel)
            if not dry_run:
                _write_lf(page, new_text)

    state_updated: list[str] = []
    state_dir = vault / STATE_DIR
    cfg_path = state_dir / "kb-config.json"
    if cfg_path.is_file():
        cfg_raw = cfg_path.read_text(encoding="utf-8")
        cfg_obj = json.loads(cfg_raw)
        if cfg_obj.get("project_id") == old_id or id_re.search(cfg_raw):
            cfg_obj["project_id"] = new_id
            cfg_new = rewrite_ids(json.dumps(cfg_obj, ensure_ascii=False, indent=2) + "\n")
            if cfg_new != cfg_raw:
                state_updated.append(f"{STATE_DIR}/kb-config.json")
                if not dry_run:
                    _write_lf(cfg_path, cfg_new)

    for fname in STATE_FILES:
        fpath = state_dir / fname
        if not fpath.is_file():
            continue
        raw = fpath.read_text(encoding="utf-8")
        new_text = rewrite_ids(raw)
        if new_text != raw:
            state_updated.append(f"{STATE_DIR}/{fname}")
            if not dry_run:
                _write_lf(fpath, new_text)

    curation_dir = state_dir / "curation"
    if curation_dir.is_dir():
        for cpage in sorted(curation_dir.rglob("*.md")):
            raw = cpage.read_text(encoding="utf-8")
            new_text = rewrite_ids(raw)
            if new_text != raw:
                state_updated.append(cpage.relative_to(vault).as_posix())
                if not dry_run:
                    _write_lf(cpage, new_text)

    task_files_updated: list[str] = []
    tasks_dir = vault / TASKS_DIR
    if tasks_dir.is_dir():
        for tfile in sorted(tasks_dir.rglob("*")):
            if not tfile.is_file() or tfile.suffix.casefold() not in {".md", ".json", ".jsonl", ".txt", ".csv"}:
                continue
            raw = tfile.read_text(encoding="utf-8", errors="replace")
            new_text = rewrite_markdown(raw).replace(old_folder, new_folder)
            if new_text != raw:
                task_files_updated.append(tfile.relative_to(vault).as_posix())
                if not dry_run:
                    _write_lf(tfile, new_text)

    receipt_updated = 0
    receipt_path = vault / RECEIPT
    if not dry_run and receipt_path.is_file():
        receipt = load_json(receipt_path)
        files_map = receipt.get("files") or {}
        for rel in md_updated:
            if rel in files_map and (vault / rel).is_file():
                files_map[rel] = normalized_hash(vault / rel)
                receipt_updated += 1
        if receipt_updated:
            _write_lf(receipt_path, json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")

    final_vault = vault
    if not dry_run and new_vault != vault:
        vault.rename(new_vault)
        final_vault = new_vault

    report: dict[str, Any] = {
        "changed": True,
        "dry_run": dry_run,
        "old_id": old_id,
        "new_id": new_id,
        "old_vault": str(vault),
        "new_vault": str(final_vault if not dry_run else new_vault),
        "sent_cus_warning": sent_cus_warning,
        "md_updated": len(md_updated),
        "state_updated": state_updated,
        "task_files_updated": len(task_files_updated),
        "receipt_updated": receipt_updated,
    }
    if not dry_run:
        report["check"] = check_links(final_vault)
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Safely rename a published project vault's project ID (e.g. P-010 -> P-001).")
    parser.add_argument("--vault", required=True, help="Existing project vault folder")
    parser.add_argument("--new-id", required=True, help="Target project ID, e.g. P-001")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files or renaming folder")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    report = rename_project(Path(args.vault), args.new_id.strip().upper(), dry_run=args.dry_run)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report.get("check", {}).get("wiki_broken") or report.get("check", {}).get("broken"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
