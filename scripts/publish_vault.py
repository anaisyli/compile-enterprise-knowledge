#!/usr/bin/env python3
"""Publish a verified build into a project vault made by kb_project.py.

Files written here are listed in a receipt, so a rerun replaces only its own output. A
file that changes is archived first. A content change a person made stops the publish, but
the spacing Obsidian's table formatter adds does not. Ledgers are merged, keeping what
people wrote in them. Pictures and 已失效 records stay for good. The state a rebuild needs
is saved into the vault, so the run folder can be deleted afterwards.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from build_progress import (INPUT_DIGEST_CACHE, PIPELINE_CHECKPOINT, RECEIPT_PATH, VERIFY_REPORT, batch_id, curation_inputs,
                            extracted_inputs, file_digest, output_digests, package_digests,
                            package_input_digests, routing_inputs)
from governance import merge_ledger
from kb_common import (BUILD_DIRECTORY, CLEAN_DIRECTORY, LOCK_HOLDER, SITE_VIEW_ROOT, SKILL_VERSION, canonical_path,
                       frontmatter, is_light_mode, load_json, load_config, long_path, parse_frontmatter, run_lock,
                       site_view_enabled, site_view_unset, vault_lock, write_json, write_text)
from kb_index import build as build_index
from kb_state import STATE, save as save_state
from pictures import LAYOUT as PICTURE_LAYOUT, STATE as PICTURE_NAMES, UNSEEN_FOLDER
from samples import FILE_METHODS_HEADING, FILE_PREFIX, PENDING, PLAN_PAGE, STRUCTURE_PREFIX, TYPES, load_decisions, parse_method, save_decisions


SOURCE = Path("02_源资料/10_净化原文")
ASSETS = Path("03_正式知识/90_素材")
ARCHIVE = Path("05_数据与审核/60_版本归档/10_正式知识历史")
RECEIPT = Path(RECEIPT_PATH)
RUN_LOG = Path("05_数据与审核/50_运行记录/知识库构建记录.jsonl")
PROJECT_INFO = Path("01_工作台/10_项目基础信息.md")
OLD_TODO = Path("01_工作台/20_当前待办.md")
OLD_REGISTER = Path("02_源资料/知识库资料台账.md")
MARKER = "<!-- compile-enterprise-knowledge -->"
LEDGER_ROOT = "05_数据与审核/30_异常与待决定/"
TABLE_RULE = re.compile(r"^:?-{2,}:?$")
HASH_MODE = "normalized-v1"
# More 已失效 records than this in one publish usually means missing input, not retired documents.
WITHDRAW_LIMIT = 5
WITHDRAW_SHARE = 0.2


def normalized_hash(path: Path) -> str:
    """Hash of the content, ignoring spacing, blank lines, and table alignment."""
    data = Path(long_path(path)).read_bytes()
    if path.suffix not in {".md", ".json", ".jsonl", ".csv"}:
        return hashlib.sha256(data).hexdigest()
    lines = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            stripped = "|" + "|".join("---" if TABLE_RULE.match(cell) else cell for cell in cells) + "|"
        else:
            stripped = re.sub(r"\s+", " ", stripped)
        if stripped:
            lines.append(stripped)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def planned_files(run: Path) -> dict[str, Path]:
    build, clean = run / BUILD_DIRECTORY, run / CLEAN_DIRECTORY
    files: dict[str, Path] = {}
    for path in sorted(p for p in clean.rglob("*") if p.is_file()):
        files[(SOURCE / path.relative_to(clean)).as_posix()] = path
    vault = build / "vault"
    for path in sorted(p for p in vault.rglob("*") if p.is_file()):
        files[path.relative_to(vault).as_posix()] = path
    # Images of removed rows were extracted too; only the pictures the build named may leave.
    for picture_id, entry in sorted(pictures_of(build).items()):
        if (build / "assets" / picture_id).is_file():
            files[(ASSETS / entry["file"]).as_posix()] = build / "assets" / picture_id
    return files


def pictures_of(build: Path) -> dict[str, dict[str, str]]:
    return load_json(build / "pictures.json") if (build / "pictures.json").is_file() else {}


def picture_moves(vault: Path, build: Path, previous: dict[str, str]) -> list[tuple[str, str]]:
    """(old key, new key) for every published picture whose name or folder changed this build."""
    pictures = pictures_of(build)
    saved_path = vault / STATE / "picture-names.json"
    saved = load_json(saved_path) if saved_path.is_file() else {}
    old_ids = {entry["file"]: picture_id for picture_id, entry in saved.items() if entry.get("file")}
    moves = []
    for key in sorted(previous):
        path = Path(key)
        if not key.startswith(ASSETS.as_posix() + "/"):
            continue
        picture_id = path.name if path.name in pictures else old_ids.get(path.relative_to(ASSETS).as_posix())
        if picture_id not in pictures:
            continue
        new_key = (ASSETS / pictures[picture_id]["file"]).as_posix()
        if new_key != key and (vault / key).is_file() and not (vault / new_key).exists():
            moves.append((key, new_key))
    return moves


def move_pictures(vault: Path, build: Path, previous: dict[str, str], renamed: list[str],
                  done: list[tuple[str, str]] | None = None) -> dict[str, str]:
    """Pictures published under their old names move to their new names; links in the pages people
    wrote follow. Returns old file name -> new file name; done collects (old key, new key)."""
    moved: dict[str, str] = {}
    for key, new_key in picture_moves(vault, build, previous):
        (vault / new_key).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(vault / key), vault / new_key)
        previous[new_key] = previous.pop(key)
        if Path(key).name != Path(new_key).name:
            moved[Path(key).name] = Path(new_key).name
        renamed.append(f"{key} → {new_key}")
        if done is not None:
            done.append((key, new_key))
    return moved


def layout_pending(build: Path) -> dict[str, Any] | None:
    """The picture layout record when its one-time move has not been published yet."""
    path = build / PICTURE_LAYOUT
    layout = load_json(path) if path.is_file() else {}
    return layout if layout.get("layout", 1) >= 2 and not layout.get("applied") else None


def unseen_pictures(vault: Path, previous: dict[str, str], planned: dict[str, Path]) -> list[tuple[str, str]]:
    """(old key, key under 旧版未归类) for published pictures this build did not produce at all."""
    moves, taken = [], set()
    for key in sorted(previous):
        path = Path(key)
        if (not key.startswith(ASSETS.as_posix() + "/") or key in planned or path.suffix.casefold() in {".md", ".csv"}
                or key.startswith((ASSETS / UNSEEN_FOLDER).as_posix() + "/") or not (vault / key).is_file()):
            continue
        new_key = (ASSETS / UNSEEN_FOLDER / path.name).as_posix()
        if new_key in taken or (vault / new_key).exists():
            new_key = (ASSETS / UNSEEN_FOLDER / f"{path.stem}-{len(taken) + 1}{path.suffix}").as_posix()
        taken.add(new_key)
        moves.append((key, new_key))
    return moves


def write_rename_list(vault: Path, rows: list[tuple[str, str, str]]) -> str:
    """90_素材/00_旧名新名对照.csv: every picture published before, where it is now and why."""
    key = (ASSETS / "00_旧名新名对照.csv").as_posix()
    target = vault / key
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["旧路径", "新路径", "状态"])
        writer.writerows(sorted(rows))
    return key


def follow_picture_links(vault: Path, moved: dict[str, str], ours_now: set[str]) -> int:
    """Obsidian finds a picture by its file name, so a renamed one is relinked by name."""
    if not moved:
        return 0
    pattern = re.compile(r"(?<![\w.-])(" + "|".join(map(re.escape, sorted(moved, key=len, reverse=True))) + r")(?![\w.-])")
    changed = 0
    for page in vault.rglob("*.md"):
        key = page.relative_to(vault).as_posix()
        if key in ours_now or key.startswith(ARCHIVE.as_posix()):
            continue  # Pages this publish writes already carry the new names.
        text = page.read_text(encoding="utf-8")
        new = pattern.sub(lambda m: moved[m.group(1)], text)
        if new != text:
            page.write_text(new, encoding="utf-8", newline="\n")
            changed += 1
    return changed


def ours(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    return "本 Skill 自动登记" in text or "compile-enterprise-knowledge 自动登记" in text


def empty_ledger(path: Path) -> bool:
    """Another tool's ledger template with no entries in it yet."""
    return not re.search(r"(?m)^\|\s*(?:P-\d+-)?[A-Z]{2,5}-\d+", path.read_text(encoding="utf-8"))


def side_by_side(key: str) -> str:
    path = Path(key)
    return (path.parent / f"02_知识库构建_{path.name.split('_', 1)[-1]}").as_posix()


def tombstone(old_text: str, stamp: str) -> str:
    fields = parse_frontmatter(old_text)
    keep = {key: fields.get(key, "") for key in ("doc_id", "title", "tier", "module", "source_item_id")}
    keep.update(layer="来源层", visibility="withdrawn", uses=[], status="已失效", withdrawn_at=stamp,
                generated_by=f"compile-enterprise-knowledge {SKILL_VERSION}")
    return "\n".join([frontmatter(keep), "", f"# {keep['title']}", "",
                      "> 本资料在最近一次构建中不再出现（来源被移除、合并为同一份，或没有可入库的内容）。",
                      "> 内容不再使用，旧版本见 05_数据与审核/60_版本归档。", ""])


def mark_source_refresh_required(path: Path) -> bool:
    """Keep old curated prose available while removing it from active retrieval."""
    text = path.read_text(encoding="utf-8")
    match = re.match(r"(?s)^(---\n.*?\n---\n)(.*)$", text)
    if not match:
        return False
    metadata, body = match.groups()
    if re.search(r"(?m)^source_refresh_required:\s*true\s*$", metadata):
        return False
    metadata = metadata[:-4] + "source_refresh_required: true\n---\n"
    write_text(path, metadata + body)
    return True


def archive(vault: Path, key: str, stamp: str, archived: list[str], move: bool = False) -> None:
    target, backup = Path(long_path(vault / key)), Path(long_path(vault / ARCHIVE / stamp / key))
    backup.parent.mkdir(parents=True, exist_ok=True)
    (shutil.move if move else shutil.copy2)(str(target), str(backup))
    archived.append(key)


def _card_meta(packages: list[str]) -> dict[str, str]:
    try:
        from claim_id import find_card
    except Exception:
        return {}
    for raw in packages:
        try:
            found = find_card(Path(raw), strict=False)
            if found and isinstance(found[0], dict):
                return {k: str(v).strip() for k, v in found[0].items() if isinstance(v, str)}
        except Exception:
            continue
    return {}


def update_project_info(vault: Path, packages: list[str], config: dict | None = None) -> None:
    """Point at what is kept long term: the package, and the cleaned text inside the vault.
    Creates 10_项目基础信息.md if missing and ensures 所属小组 / 内容运营负责人 from 项目卡.json or kb-config.json."""
    path = vault / PROJECT_INFO
    source = "；".join(packages) if packages else "（未记录）"
    card = _card_meta(packages)
    cfg = config or {}
    group = (card.get("group") or str(cfg.get("group") or "")).strip()
    owner = (card.get("owner") or str(cfg.get("owner") or cfg.get("content_owner") or "")).strip()
    if not path.is_file():
        pid = (card.get("project_id") or str(cfg.get("project_id") or "")).strip() or "（未填）"
        company = (card.get("company") or str(cfg.get("company") or "")).strip() or vault.name
        websites = cfg.get("websites") or []
        website = (card.get("website") or (websites[0] if isinstance(websites, list) and websites else "")).strip() or "无"
        rows = [
            ("项目ID", pid), ("项目名称", company), ("官网", website),
            ("客户原始资料路径", source), ("净化原文", "库内 `02_源资料/10_净化原文`"),
            ("原名对照", "初筛包里的 `审计记录/知识库文件对照.md`，知识库名字和原文件名一一对应"),
            ("Obsidian项目路径", str(vault)),
        ]
        if group:
            rows.append(("所属小组", group))
        if owner:
            rows.append(("内容运营负责人", owner))
        rows.extend([
            ("知识库构建", f"compile-enterprise-knowledge {SKILL_VERSION}"),
            ("建库日期", datetime.now().date().isoformat()),
        ])
        lines = ["# 项目基础信息", ""] + [f"- {k}：{v}" for k, v in rows] + [
            "", "## 说明", "",
            "- 客户原始资料路径指向初筛包，它和知识库一起长期保存；净化后的原文在库内 `02_源资料/10_净化原文`。",
            "- 运行目录可以删掉；需要时用初筛包和知识库重建。",
            "- `03_正式知识/10_客户知识` 里由脚本生成的文件不要手改；补充内容另建文件，脚本不会碰。",
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        return
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^- 客户原始资料路径：.*$", lambda _: f"- 客户原始资料路径：{source}", text)
    if "- 净化原文：" not in text:
        text = re.sub(r"(?m)^(- 客户原始资料路径：.*)$", lambda m: m.group(1) + "\n- 净化原文：库内 `02_源资料/10_净化原文`", text, count=1)
    if "- 原名对照：" not in text:
        # The vault uses new names only; the package keeps which original each one is.
        text = re.sub(r"(?m)^(- 净化原文：.*)$", lambda m: m.group(1) + "\n- 原名对照：初筛包里的 `审计记录/知识库文件对照.md`，"
                      "知识库名字和原文件名一一对应", text, count=1)
    if group and "- 所属小组：" not in text:
        if "- 内容运营负责人：" in text:
            text = re.sub(r"(?m)^(- 内容运营负责人：.*)$", lambda m: f"- 所属小组：{group}\n" + m.group(1), text, count=1)
        elif "- Obsidian项目路径：" in text:
            text = re.sub(r"(?m)^(- Obsidian项目路径：.*)$", lambda m: m.group(1) + f"\n- 所属小组：{group}", text, count=1)
    if owner and "- 内容运营负责人：" not in text:
        if "- 所属小组：" in text:
            text = re.sub(r"(?m)^(- 所属小组：.*)$", lambda m: m.group(1) + f"\n- 内容运营负责人：{owner}", text, count=1)
        elif "- Obsidian项目路径：" in text:
            text = re.sub(r"(?m)^(- Obsidian项目路径：.*)$", lambda m: m.group(1) + f"\n- 内容运营负责人：{owner}", text, count=1)
    path.write_text(text, encoding="utf-8", newline="\n")


def merge_plan(current: str, new: str) -> tuple[str, dict[str, dict[str, str]]]:
    """Keep the 确认状态 and 处理方式 a person wrote in the plan page; return
    (page, {kind, structure or 文件:<item_id> key: {"status": …, "method": …}}), with only what the person set.
    In 按文件指定处理方式, “（随类型）” means the file follows its kind; writing 随类型 clears a file's own choice."""
    labels = {label: key for key, (label, _) in TYPES.items()}

    def sections(text: str):
        """(in the per-file section, line, cells) for each line."""
        in_files = False
        for line in text.splitlines():
            if line.startswith("## "):
                in_files = line.strip() == FILE_METHODS_HEADING
            yield in_files, line, [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]

    def is_row(line: str, cells: list[str]) -> bool:
        return line.startswith("|") and len(cells) >= 5 and not set(cells[0]) <= set("-: ") and cells[0] not in {"类型", "结构", "初筛类别", "文件"}

    written = {cells[0]: cells for in_files, line, cells in sections(current) if not in_files and is_row(line, cells)}
    people = {label: cells[-1] for label, cells in written.items() if cells[-1] and cells[-1] != PENDING}
    # The 处理方式 column sits before 确认状态 in rows of nine cells; “（默认）” means nobody chose yet.
    methods = {label: cells[-2] for label, cells in written.items()
               if label in labels and len(cells) >= 9 and "默认" not in cells[-2] and parse_method(cells[-2])}
    # Per file rows: 文件 | 编号 | … | 处理方式; keyed by 编号 (item_id), the name can change.
    file_rows = {cells[1]: cells[-1] for in_files, line, cells in sections(current) if in_files and is_row(line, cells) and len(cells) >= 8}
    file_methods = {item: text for item, text in file_rows.items()
                    if "随类型" not in text and "默认" not in text and parse_method(text)}
    answers: dict[str, dict[str, str]] = {}
    for label, status in people.items():
        answers.setdefault(labels.get(label, f"{STRUCTURE_PREFIX}{label}"), {})["status"] = status
    for label, text in methods.items():
        answers.setdefault(labels[label], {})["method"] = parse_method(text)
    for item, text in file_rows.items():
        if item in file_methods:
            answers[f"{FILE_PREFIX}{item}"] = {"method": parse_method(text)}
        elif ("随类型" in text or "默认" in text) and not parse_method(text):
            answers[f"{FILE_PREFIX}{item}"] = {"method": ""}  # Back to the kind's way.
    lines = []
    for in_files, line, cells in sections(new):
        if in_files and is_row(line, cells) and len(cells) >= 8 and cells[1] in file_methods:
            cells[-1] = file_methods[cells[1]]
            line = "| " + " | ".join(cells) + " |"
        elif not in_files and is_row(line, cells) and (cells[0] in people or cells[0] in methods):
            if cells[0] in people:
                cells[-1] = people[cells[0]]
            if cells[0] in methods and len(cells) >= 9:
                cells[-2] = methods[cells[0]]
            line = "| " + " | ".join(cells) + " |"
        lines.append(line)
    return "\n".join(lines) + "\n", answers


def run_manage(scripts: Path, project: Path) -> dict[str, int]:
    results = {}
    for name, extra in (("build_source_index.py", ["--allow-removed"]), ("validate_v06_project.py", ["--all"])):
        result = subprocess.run([sys.executable, str(scripts / name), "--project", str(project), *extra],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        results[name] = result.returncode
        if result.returncode:
            print((result.stdout + result.stderr)[-1200:])
    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publish a verified build into a project vault.")
    parser.add_argument("--out", required=True, help="Run directory")
    parser.add_argument("--vault", required=True, help="Project folder made by kb_project.py")
    parser.add_argument("--manage-skill", help="Optional manage-article-knowledge directory")
    parser.add_argument("--allow-withdraw", action="store_true", help="Publish even when many documents would become 已失效")
    parser.add_argument("--sources-only", action="store_true", help="Explicitly publish a source-layer build and preserve existing curated pages")
    parser.add_argument("--dry-run", action="store_true",
                        help="Write nothing: list what would become 已失效, be archived, renamed, added or changed")
    return parser.parse_args()


def kept_warnings(kept: list[str], limit: int = 5) -> list[str]:
    """Settings merged entry by entry say which entries differed; plain files, by folder, counted."""
    # Config and decisions first: thirty MinerU files must not push kb-config.json out of sight.
    settings = sorted((p for p in kept if "两边不一样" in p), key=lambda p: ("70_构建状态" not in p, p))
    files = [p for p in kept if "两边不一样" not in p]
    lines = [f"两份都有、内容不同，已逐项合并（不同的项用较新的那份）：{p}" for p in settings[:limit]]
    if len(settings) > limit:
        lines.append(f"…另有 {len(settings) - limit} 个设置文件同样逐项合并")
    folders = Counter(str(Path(p.split("（", 1)[0]).parent) for p in files)
    lines += [f"知识库里的版本比运行目录新，保留知识库的：{folder} 下 {n} 个文件" for folder, n in folders.most_common()]
    return lines


def dry_run_report(vault: Path, planned: dict[str, Path], previous: dict[str, str], new_paths: dict[str, str],
                   material: set[str], leaving: list[str], live: int, allowed: bool) -> dict[str, Any]:
    """What a publish would do, from the same lists the publish itself uses; nothing is written."""
    added = sorted(k for k in planned if k not in previous and not (vault / k).exists())
    changed = sorted(k for k, source in planned.items() if (vault / k).is_file() and k in previous
                     and normalized_hash(vault / k) != normalized_hash(source))
    renamed, drawings = [], []
    for key in sorted(set(previous) - set(planned)):
        target = vault / key
        if not (key.startswith(SOURCE.as_posix()) and target.suffix == ".md" and target.is_file()):
            continue
        doc_id = parse_frontmatter(target.read_text(encoding="utf-8")).get("doc_id")
        if doc_id in new_paths:
            renamed.append(f"{key} → {new_paths[doc_id]}")
        elif doc_id in material:
            drawings.append(key)
    folders = Counter(Path(key).relative_to(SOURCE).parts[0] for key in leaving)
    stops = len(leaving) > max(WITHDRAW_LIMIT, live * WITHDRAW_SHARE) and not allowed
    return {
        "dry_run": True,
        "would_stop": stops,
        "withdrawn": len(leaving), "withdrawn_by_folder": dict(folders.most_common()), "withdrawn_files": leaving,
        "renamed": len(renamed), "renamed_files": renamed,
        "drawings_to_material": len(drawings), "drawing_files": drawings,
        "added": len(added), "changed": len(changed),
        **({"withdrawn_note": "被撤下的来源页将在 02_源资料/10_净化原文 原位置保留为 status=已失效 占位页，原正文移入 05_数据与审核/60_版本归档。"}
           if leaving else {}),
        "next": ("会因为撤下太多而停下：先看 withdrawn_files，确认确实要撤下再加 --allow-withdraw" if stops
                 else "去掉 --dry-run 正式发布"),
    }


def main() -> int:
    args = parse_args()
    if not run_lock(Path(args.out).resolve(), "publish_vault.py"):
        return 3
    run = Path(args.out).resolve()
    build = run / BUILD_DIRECTORY
    config_path = build / "kb-config.json"
    config = load_config(config_path) if config_path.is_file() else {}
    vault = canonical_path(args.vault, config.get("drive_mappings"))
    # External research writes into the same vault from other computers; one writer at a time.
    if not args.dry_run and (vault / "01_工作台").is_dir() and not vault_lock(vault, "publish_vault.py"):
        return 3
    report = load_json(build / VERIFY_REPORT)
    if report.get("verified") is not True:
        raise SystemExit("这次构建没有通过校验。先运行 verify_kb.py 并修好报告的问题。")
    if not (vault / "01_工作台").is_dir():
        raise SystemExit("知识库项目还不存在。先运行 kb_project.py，用户确认建库后再发布。")
    checkpoint_path = build / PIPELINE_CHECKPOINT
    checkpoint = load_json(checkpoint_path) if checkpoint_path.is_file() else {}
    vault_cfg_path = vault / STATE / "kb-config.json"
    vault_cfg = load_json(vault_cfg_path) if vault_cfg_path.is_file() else {}
    light_mode_vault = is_light_mode(vault_cfg) or is_light_mode(config)
    build_stage = report.get("build_stage", config.get("build_stage", "full"))
    if (build_stage == "sources_only" and not args.sources_only) or (
        build_stage != "sources_only" and args.sources_only and not light_mode_vault
    ):
        raise SystemExit("来源层构建须显式加 --sources-only 发布。正式发布请先设为 full 并完成整理和校验。")
    # Stage gates first: they fail fast, before the input checks below re-read every original.
    if (not args.sources_only or light_mode_vault) and (config.get("stage_authorization") or {}).get("batch_id"):
        from kb_next import detect_status
        status = detect_status(run, [], None, None)
        stage = status.get("stage") or "unknown"
        stage_name = status.get("stage_name") or stage
        stage_hint = f"当前阶段：{stage}（{stage_name}）"
        if stage == "stage4_governance":
            stage_hint += "，缺少本批 stage4-done.json，请完成阶段 4 后运行 kb_next.py mark-stage4"
        if light_mode_vault:
            if stage != "stage5_curate_publish" and not (status.get("curation") or {}).get("verified"):
                raise SystemExit(
                    f"本批尚未到达可发布阶段或未通过校验（{stage_hint}），请先按 kb_next.py status 提示补齐。"
                )
        elif stage != "stage5_curate_publish" or not status["curation"]["verified"] or status["curation"]["topics_remaining"]:
            extra = stage_hint
            if stage == "stage5_curate_publish":
                curation = status.get("curation") or {}
                if curation.get("topics_remaining"):
                    extra += f"，尚有 {len(curation['topics_remaining'])} 个主题未整理"
                elif not curation.get("verified"):
                    extra += "，尚未通过 full 校验"
            raise SystemExit(
                f"本批尚未完成建库或校验（{extra}），请先按 kb_next.py status 提示补齐。"
            )
    mineru_dir = Path(checkpoint["mineru_dir"]) if checkpoint.get("mineru_dir") else build / "mineru-units"
    package_paths = [Path(path) for path in checkpoint.get("packages", {})]
    checkpoint_config_path = Path(checkpoint["config_path"]) if checkpoint.get("config_path") else config_path
    input_checks = {
        "授权批次": checkpoint.get("batch_id") == batch_id(config),
        "初筛包": checkpoint.get("packages") == package_digests(package_paths),
        "初筛包输入": checkpoint.get("package_inputs") == package_input_digests(package_paths, build / INPUT_DIGEST_CACHE),
        "资料分流": checkpoint.get("routing") == routing_inputs(build, config),
        "OCR/看图核对": checkpoint.get("source_inputs") == extracted_inputs(build, mineru_dir),
        "整理页原稿": checkpoint.get("curation") == curation_inputs(build),
        "校验报告": checkpoint.get("report") == file_digest(build / VERIFY_REPORT),
        "配置": checkpoint.get("config") == file_digest(checkpoint_config_path),
        "运行配置": checkpoint.get("effective_config") == file_digest(config_path),
    }
    if not all(input_checks.values()):
        changed_inputs = "、".join(key for key, current in input_checks.items() if not current)
        if not input_checks["资料分流"]:
            current = routing_inputs(build, config)
            previous = checkpoint.get("routing", {})
            changed_parts = [key for key in set(current) | set(previous) if current.get(key) != previous.get(key)]
            if "settings" in changed_parts:
                old_settings, new_settings = previous.get("settings", {}), current.get("settings", {})
                changed_parts.extend(f"settings.{key}" for key in set(old_settings) | set(new_settings)
                                     if old_settings.get(key) != new_settings.get(key))
            changed_inputs += "（分流项：" + "、".join(changed_parts) + "）"
        raise SystemExit(f"校验后初筛包、配置、OCR 或看图核对结果发生变化（{changed_inputs}）。请重跑 run_pipeline.py 再发布。")

    receipt_path = vault / RECEIPT
    receipt = load_json(receipt_path) if receipt_path.is_file() else {}
    previous: dict[str, str] = receipt.get("files", {})
    legacy = receipt.get("hash_mode") != HASH_MODE
    formal = "03_正式知识/10_客户知识/"
    cov_root = "05_数据与审核/20_知识库覆盖与缺口/"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archived: list[str] = []
    warnings: list[str] = []
    unsure = 0
    from refresh_navigation import archived_status_timestamp_drift
    for key, digest in previous.items():
        target = vault / key
        if not target.is_file() or key.startswith(LEDGER_ROOT) or key == PLAN_PAGE or normalized_hash(target) == digest:
            continue
        if light_mode_vault and (key.startswith(formal) or key.startswith(cov_root)):
            continue
        if not legacy and archived_status_timestamp_drift(vault, key, digest):
            warnings.append(f"旧收据仅遗漏自动更新时间，已用匹配收据的归档逐字核实：{key}")
            continue
        if legacy:
            # Old receipts hashed raw bytes, so any spacing looks like an edit. Whatever is replaced
            # below is archived first anyway, so only count it.
            unsure += 1
        else:
            raise SystemExit(f"这个已发布文件的内容被人改过，先把改动移到单独的补充文件再发布：{key}")
    if unsure:
        warnings.append(f"旧版发布记录无法分辨格式调整和人工修改：{unsure} 个文件按新内容发布，被替换的旧版都在本次归档里")

    from refresh_navigation import STATUS_PAGES, obsidian_prefix
    if obsidian_prefix(vault) and checkpoint.get("normalization_vault") != str(vault):
        raise SystemExit("知识库位于 Obsidian 库的子目录，校验时需用 --vault 指定该知识库，以核对完整路径的链接。")
    planned = planned_files(run)
    if args.sources_only or light_mode_vault:
        planned = {key: path for key, path in planned.items() if not key.startswith(formal)}
    if light_mode_vault:
        if (vault / "03_正式知识" / "10_客户知识").is_dir():
            import light_mode as _light_mode
            guard_errors, _ = _light_mode._audit_light_guardrails(vault)
            if guard_errors:
                raise SystemExit(
                    "轻量正式页命中敏感词硬门槛，拒绝发布（请先清理后再发）：\n- "
                    + "\n- ".join(guard_errors[:20])
                )
        planned = {key: path for key, path in planned.items() if not key.startswith(cov_root)}
        warnings.append("检测到目标库为轻量模式：已自动保留既有 03_正式知识/10_客户知识 与轻量缺口/词典报告不被旧整理产物覆盖；发布后请运行 light_mode.py finalize --vault <库> --strict 刷新程序表、客户确认口径与索引。")
    validated_files = checkpoint.get("validated_files")
    if not isinstance(validated_files, dict):
        raise SystemExit("本次构建没有校验后的发布文件清单。请重跑 run_pipeline.py 再发布。")
    current_files = output_digests(run, build_stage)
    if current_files != validated_files:
        changed = sorted(set(current_files) | set(validated_files))
        changed = [key for key in changed if current_files.get(key) != validated_files.get(key)]
        raise SystemExit("校验通过后，发布文件发生变化或构建与知识库不匹配。请重跑 run_pipeline.py；变化文件："
                         + "、".join(changed[:8]))
    source_keys = {key for key in previous if key.startswith(SOURCE.as_posix() + "/")}
    planned_source_keys = {key for key in planned if key.startswith(SOURCE.as_posix() + "/")}
    source_layer_changed = source_keys != planned_source_keys or any(
        normalized_hash(planned[key]) != previous.get(key) for key in planned_source_keys & source_keys
    )
    # The site view is made only when switched on. Pages published before and not made now leave
    # for the archive, said out loud; with no setting at all, nothing is decided for the person.
    build_config = load_json(build / "kb-config.json") if (build / "kb-config.json").is_file() else {}
    known_pictures = load_json(build / PICTURE_NAMES) if (build / PICTURE_NAMES).is_file() else {}
    excluded_pictures = {
        (ASSETS / known_pictures[image_id]["file"]).as_posix()
        for image_id in build_config.get("excluded_image_ids", []) if image_id in known_pictures
    }
    site_leaving = sorted(k for k in previous if k.startswith(SITE_VIEW_ROOT + "/") and k not in planned)
    if site_leaving and site_view_unset(build_config):
        raise SystemExit(f"知识库里有 {SITE_VIEW_ROOT}（{len(site_leaving)} 个页面），这次构建的配置没写 site_view，所以没生成它。"
                         "带 --vault 重跑一次 run_pipeline.py 会自动保持打开；确定不要了，在 kb-config.json 写 "
                         '"site_view": {"enabled": false} 再发布，旧页面会移进归档。')
    site_closing = site_leaving if not site_view_enabled(build_config) else []
    # A document whose path changed is the same document, not a withdrawn one.
    new_paths = {parse_frontmatter(path.read_text(encoding="utf-8")).get("doc_id"): key
                 for key, path in planned.items() if key.startswith(SOURCE.as_posix()) and path.suffix == ".md"}
    # A PDF now read through its Word or PowerPoint original: its old page is that page, not withdrawn.
    routes = load_json(build / "routes.json") if (build / "routes.json").is_file() else {}
    for route in routes.values():
        kept = routes.get(route.get("same_as") or "")
        if route.get("reason") == "other_format" and kept and route.get("source_hash"):
            page = new_paths.get(f"DOC-{kept.get('source_hash', '')[:10]}")
            if page:
                new_paths.setdefault(f"DOC-{route['source_hash'][:10]}", page)
    # A drawing now filed as pictures in 90_素材: its old text page goes to the archive, no 已失效 stub.
    material = {f"DOC-{r['source_hash'][:10]}" for r in routes.values() if r.get("reason") == "drawing" and r.get("source_hash")}
    # A file temporarily held (e.g. LibreOffice blocked in sandbox or hash_mismatch) keeps its published page intact.
    held_docs = {f"DOC-{r['source_hash'][:10]}" for r in routes.values()
                 if r.get("source_hash") and (r.get("route") == "hold" or r.get("status") in {"needs_libreoffice", "failed", "hash_mismatch"})}
    if held_docs:
        held_docs.add("DOC-TABLES")
    leaving = []
    for key in sorted(set(previous) - set(planned)):
        target = vault / key
        if key.startswith(SOURCE.as_posix()) and target.suffix == ".md" and target.is_file():
            fields = parse_frontmatter(target.read_text(encoding="utf-8"))
            if (fields.get("doc_id") and fields.get("status") != "已失效"
                    and fields["doc_id"] not in new_paths and fields["doc_id"] not in material
                    and fields["doc_id"] not in held_docs):
                leaving.append(key)
    live = sum(1 for key in previous if key.startswith(SOURCE.as_posix()) and key.endswith(".md"))
    if len(leaving) > max(WITHDRAW_LIMIT, live * WITHDRAW_SHARE) and not args.allow_withdraw:
        folders = Counter(Path(key).relative_to(SOURCE).parts[0] for key in leaving)
        raise SystemExit(f"这次发布会让 {len(leaving)} / {live} 份资料变成已失效（{'、'.join(f'{f} {n}' for f, n in folders.most_common())}）。"
                         "通常是官网没读到或少给了初筛包。查清后重跑；确实要撤下，加 --allow-withdraw")
    if args.dry_run:
        pending = layout_pending(build)
        moves = picture_moves(vault, build, previous)
        # Pictures that will be renamed are not "unseen", though their old keys are not planned yet.
        staying = {k: v for k, v in previous.items() if k not in {old for old, _ in moves}}
        print(json.dumps({**dry_run_report(vault, planned, previous, new_paths, material, leaving, live, args.allow_withdraw),
                          "site_view_archived": len(site_closing), "site_view_files": site_closing,
                          "pictures_moved": len(moves),
                          "excluded_pictures_to_archive": sorted(excluded_pictures & (previous.keys() - planned.keys())),
                          "pictures_to_old_folder": len(unseen_pictures(vault, staying, planned)) if pending else 0,
                          "picture_layout_migration": bool(pending)},
                         ensure_ascii=False, indent=2))
        return 0
    written: dict[str, str] = {}
    renamed: list[str] = []
    pictures_before = sorted(k for k in previous if k.startswith(ASSETS.as_posix() + "/") and Path(k).suffix.casefold() not in {".md", ".csv"})
    moved_pairs: list[tuple[str, str]] = []
    moved = move_pictures(vault, build, previous, renamed, moved_pairs)
    # The one-time move to the current picture layout: pictures this build no longer makes go to
    # 旧版未归类 instead of staying among the new folders, and the old-to-new list is written.
    migration = layout_pending(build)
    unseen = unseen_pictures(vault, previous, planned) if migration else []
    for key, new_key in unseen:
        (vault / new_key).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(vault / key), vault / new_key)
        previous[new_key] = previous.pop(key)
        if Path(key).name != Path(new_key).name:
            moved[Path(key).name] = Path(new_key).name
        renamed.append(f"{key} → {new_key}（本次未出现）")
    relinked = follow_picture_links(vault, moved, set(planned))
    for key, source in list(planned.items()):
        target = vault / key
        if key.startswith(LEDGER_ROOT):
            side = vault / side_by_side(key)
            if target.exists() and not ours(target) and empty_ledger(target):
                # This skill keeps the ledgers; another tool's empty template would only be a second copy.
                archive(vault, key, stamp, archived, move=True)
            if side.exists() and not target.exists():
                # Written beside a template that is gone now: back to the plain name, people's notes kept.
                shutil.move(str(side), target)
                renamed.append(f"{side_by_side(key)} → {key}")
        if key.startswith(LEDGER_ROOT) and (vault / side_by_side(key)).exists() or (
                key.startswith(LEDGER_ROOT) and target.exists() and not ours(target)):
            # Another tool keeps a ledger with real entries here; ours goes beside it, nothing is lost.
            del planned[key]
            key = side_by_side(key)
            planned[key] = source
            target = vault / key
        if key == PLAN_PAGE and target.is_file():
            # People confirm samples in this page; their answers stay and steer the next build.
            current = target.read_text(encoding="utf-8")
            merged, answers = merge_plan(current, source.read_text(encoding="utf-8"))
            if answers:
                decisions = load_decisions(build)
                for answer_key, answer in answers.items():
                    entry = dict(decisions.get(answer_key) or {})
                    if any(entry.get(field) != value for field, value in answer.items()):
                        entry.update(answer, at=stamp[:8])
                        decisions[answer_key] = entry
                save_decisions(build, decisions)
            if merged.rstrip() != current.rstrip():
                archive(vault, key, stamp, archived)
                write_text(target, merged)
            written[key] = normalized_hash(target)
            continue
        if key.startswith(LEDGER_ROOT) and target.is_file():
            # People fill in stages, owners, and notes; merge instead of overwriting.
            current = target.read_text(encoding="utf-8")
            merged = merge_ledger(current, source.read_text(encoding="utf-8"))
            if merged.rstrip() != current.rstrip():
                archive(vault, key, stamp, archived)
                write_text(target, merged)
            written[key] = normalized_hash(target)
            continue
        target_lp = Path(long_path(target))
        if target_lp.exists() and key not in previous and normalized_hash(target) != normalized_hash(source):
            raise SystemExit(f"目标位置已有不是本 Skill 写的文件，不覆盖：{key}")
        if target_lp.exists() and normalized_hash(target) != normalized_hash(source):
            same_without_csv_link = False
            if key in {"03_正式知识/90_素材/00_素材索引.md", "01_工作台/00_知识库总览.md"}:
                from kb_relink import CSV_WIKI_RE
                strip_csv = lambda p: CSV_WIKI_RE.sub(r"\1", Path(long_path(p)).read_text(encoding="utf-8-sig").replace("\r\n", "\n"))
                same_without_csv_link = strip_csv(target) == strip_csv(source)
            if not same_without_csv_link:
                archive(vault, key, stamp, archived)
        target_lp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(long_path(source), str(target_lp))
        written[key] = normalized_hash(target)

    withdrawn = 0
    for key in sorted(set(previous) - set(planned)):
        target = vault / key
        if not target.is_file():
            continue
        if key in excluded_pictures and key.startswith(ASSETS.as_posix() + "/") and target.resolve().is_relative_to((vault / ASSETS).resolve()):
            archive(vault, key, stamp, archived, move=True)
            continue
        if (key.startswith(ASSETS.as_posix()) or key.startswith(LEDGER_ROOT) or key in STATUS_PAGES
                or ((args.sources_only or light_mode_vault) and key.startswith(formal))
                or (light_mode_vault and key.startswith(cov_root))):
            # Pictures and ledgers are never removed; kb_status rewrites the overview pages right after.
            written[key] = normalized_hash(target)
            continue
        old = target.read_text(encoding="utf-8") if target.suffix == ".md" else ""
        if parse_frontmatter(old).get("doc_id") in new_paths and key.startswith(SOURCE.as_posix()):
            archive(vault, key, stamp, archived, move=True)
            renamed.append(f"{key} → {new_paths[parse_frontmatter(old)['doc_id']]}")
        elif key.startswith(SOURCE.as_posix()) and parse_frontmatter(old).get("doc_id") in material:
            archive(vault, key, stamp, archived, move=True)
            renamed.append(f"{key} → 90_素材（图纸，改按素材处理，每页一张图）")
        elif key.startswith(SOURCE.as_posix()) and parse_frontmatter(old).get("doc_id") in held_docs:
            written[key] = normalized_hash(target)
        elif key.startswith(SOURCE.as_posix()) and parse_frontmatter(old).get("doc_id"):
            # Only documents this vault really published leave a 已失效 record.
            if parse_frontmatter(old).get("status") != "已失效":
                archive(vault, key, stamp, archived)
                write_text(target, tombstone(old, stamp))
                withdrawn += 1
            written[key] = normalized_hash(target)
        else:
            archive(vault, key, stamp, archived, move=True)
    if args.sources_only and source_layer_changed and not light_mode_vault:
        formal = "03_正式知识/10_客户知识/"
        for key in sorted(previous):
            if not key.startswith(formal) or not key.endswith(".md"):
                continue
            target = vault / key
            if not target.is_file():
                continue
            if re.search(r"(?m)^source_refresh_required:\s*true\s*$", target.read_text(encoding="utf-8")):
                continue
            archive(vault, key, stamp, archived)
            mark_source_refresh_required(target)
            written[key] = normalized_hash(target)
        warnings.append("来源层已变化，既有整理页已标记为待重新整理并从写作取料中排除；完整构建后可恢复有效状态。")
    for old_page in (OLD_TODO, OLD_REGISTER):
        path = vault / old_page
        # Pages earlier versions of this skill wrote, now replaced by the overview and the register.
        if path.is_file() and (MARKER in path.read_text(encoding="utf-8") or path.read_text(encoding="utf-8").startswith("# 知识库资料台账")):
            archive(vault, old_page.as_posix(), stamp, archived, move=True)
    if migration:
        moved_from = {k for k, _ in moved_pairs} | {k for k, _ in unseen}
        rows = ([(k, n, "按新规则改名") for k, n in moved_pairs] + [(k, n, "本次未出现，移到旧版未归类") for k, n in unseen]
                + [(k, k, "没变") for k in pictures_before if k not in moved_from])
        rename_key = write_rename_list(vault, rows)
        written[rename_key] = normalized_hash(vault / rename_key)
        migration.update(applied=stamp, moved=len(moved_pairs), unseen=len(unseen), unchanged=len(rows) - len(moved_from))
        write_json(build / PICTURE_LAYOUT, migration)
        warnings.append(f"素材按新规则整理：{len(moved_pairs)} 张改名或换了文件夹，{len(unseen)} 张本次没出现、移到 "
                        f"{UNSEEN_FOLDER}/，其他笔记里的链接已跟着改；对照表 {rename_key}")
    if site_closing:
        warnings.append(f"建站资料视图已关闭（kb-config.json 的 site_view.enabled 不是 true）：{SITE_VIEW_ROOT} 的 "
                        f"{len(site_closing)} 个页面移进了归档 {ARCHIVE.as_posix()}/{stamp}；要恢复就运行 site_view.py update")
    if archived:
        lines = [f"# 版本说明 {stamp}", "", f"由 compile-enterprise-knowledge {SKILL_VERSION} 发布时归档，共 {len(set(archived))} 个文件。", ""]
        if site_closing:
            lines.extend(["## 建站资料视图已关闭", "", f"配置里 site_view.enabled 不是 true，{SITE_VIEW_ROOT} 的 {len(site_closing)} 个页面"
                          "随本次发布移进归档。要恢复，运行 site_view.py update。", ""])
        if renamed:
            lines.extend(["## 改名（同一份资料或图片换了名字或目录）", "", *(f"- {entry}" for entry in renamed), "", "## 归档的旧版", ""])
        lines.extend(f"- {key}" for key in sorted(set(archived)))
        write_text(vault / ARCHIVE / stamp / "00_版本说明.md", "\n".join(lines) + "\n")

    run_info = load_json(build / "run-info.json") if (build / "run-info.json").is_file() else {}
    update_project_info(vault, run_info.get("packages", []), config=config)
    state = save_state(run, vault)
    from apply_answers import VAULT_FEEDBACK_DIR, archive_feedback_file
    for stage_subdir, vault_subdir, label in (
        ("feedback-archive", VAULT_FEEDBACK_DIR, "客户反馈 JSON"),
        ("internal-decisions-archive", Path("05_数据与审核/10_确认网页与反馈/内部决策"), "内部决策 JSON"),
    ):
        stage_dir = build / stage_subdir
        if stage_dir.is_dir():
            for staged_json in sorted(stage_dir.glob("*.json")):
                try:
                    archive_feedback_file(staged_json, vault / vault_subdir)
                except OSError as exc:
                    warnings.append(f"{label}自动归档失败（{staged_json.name}）：{exc}")
    if checkpoint.get("build_id"):
        write_json(vault / STATE / PIPELINE_CHECKPOINT, {
            key: checkpoint[key] for key in ("build_id", "packages", "routing", "source_inputs",
                                             "package_inputs", "validated_files", "normalization_vault") if key in checkpoint
        })
    warnings += kept_warnings(state["kept_newer_in_vault"])
    warnings += state["removed"]
    index = build_index(vault)
    if light_mode_vault:
        try:
            import kb_dictionary
            d_st = kb_dictionary.status(vault)
            if d_st.get("exists") and int(d_st.get("new_headings") or 0) > 0:
                warnings.append(
                    f"发现 {d_st['new_headings']} 个词典未判过的新标题（{d_st.get('new_passages', 0)} 段），"
                    f"请运行：python scripts/kb_dictionary.py draft --vault \"{vault}\" 补判并执行 "
                    f"python scripts/light_mode.py finalize --vault \"{vault}\" --strict"
                )
        except Exception:
            pass
    # The writing skills' entry page: every knowledge page, customer and external, with its sections.
    from kb_lookup import write_catalog
    write_catalog(vault)
    if build_stage == "sources_only" and not light_mode_vault:
        warnings.append("本次发布仅为来源层（build_stage: sources_only），尚未生成整理页；正式上线前需设为 full 并补写整理页。")
    entry = {"published_at": stamp, "version": SKILL_VERSION, "build_stage": build_stage, "documents": report.get("documents"),
             "blocks": report.get("blocks_kept"), "withdrawn": withdrawn,
             **({"withdrawn_note": "被撤下的来源页在 02_源资料/10_净化原文 原位置保留为 status=已失效 占位页，原正文已移入 05_数据与审核/60_版本归档。"}
                if withdrawn else {}),
             "renamed": len(renamed), "files": len(written),
             "archived": len(set(archived)), "state_saved": state["saved"], "pictures_renamed": len(moved),
             "pages_relinked": relinked, "run": str(run)}
    with (vault / RUN_LOG).open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    write_json(receipt_path, {"generated_by": f"compile-enterprise-knowledge {SKILL_VERSION}", "published_at": stamp,
                              "build_stage": build_stage, "build_id": checkpoint.get("build_id"),
                              "hash_mode": HASH_MODE, "files": written})
    status_run = subprocess.run([sys.executable, str(Path(__file__).with_name("kb_status.py")), "--out", str(run), "--vault", str(vault)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                env={**os.environ, LOCK_HOLDER: str(os.getpid())})
    # The overview, kb-summary.json and the progress card come from this step; never fail the publish, but say so.
    status_notes = [line.strip() for line in (status_run.stderr or "").splitlines() if line.strip().startswith("提示：")]
    if status_run.returncode:
        tail = (status_run.stderr or status_run.stdout or "").strip().splitlines()[-1:] or [f"退出码 {status_run.returncode}"]
        status_notes.append(f"提示：发布后刷新总览/摘要/进度卡失败（{tail[0]}），知识库已发布，治理看板可能看不到这次发布。")
    for note in status_notes:
        print(note, file=sys.stderr)
    warnings += status_notes
    from kb_relink import attach_csv_open_links, keep_receipt
    csv_changed = attach_csv_open_links(vault, False)
    if csv_changed:
        keep_receipt(vault, csv_changed, False)
    internal_dir = vault / "05_数据与审核/10_确认网页与反馈/内部决策"
    staged_decisions_dir = build / "internal-decisions-archive"
    if staged_decisions_dir.is_dir():
        try:
            from apply_answers import archive_feedback_file
            for staged_json in sorted(staged_decisions_dir.glob("*.json")):
                archive_feedback_file(staged_json, internal_dir)
        except Exception as exc:
            warnings.append(f"提示：发布后同步内部决策 JSON 归档失败（{exc}），不影响知识库发布。")
    internal_page_out = internal_dir / "待审决策页.html"
    webpage_builder = Path(__file__).resolve().parents[2] / "customer-confirmation-webpage" / "scripts" / "build_review_page.py"
    if (build / "governance.json").is_file() and webpage_builder.is_file():
        try:
            import governance_state as _gs
            _gs_state = _gs.load_state(build)
            _gs_records = _gs.records_of(build)
            has_internal_todo = any(
                _gs_state.get("items", {}).get(rec["id"], {}).get("status", "action_needed") in {"action_needed", "risk_retained"}
                for _ledger in ("ANM", "MAT") for rec in _gs_records.get(_ledger, [])
            )
            if has_internal_todo or internal_page_out.is_file():
                json_path = _gs.export_internal_webpage_json(build, vault=vault)
                _wp_data = load_json(json_path) or {}
                if _wp_data.get("issues") or _wp_data.get("autoResolved") or _wp_data.get("riskRetained"):
                    internal_page_out.parent.mkdir(parents=True, exist_ok=True)
                    wp_run = subprocess.run(
                        [sys.executable, str(webpage_builder), "--mode", "internal",
                         "--data", str(json_path), "--output", str(internal_page_out)],
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                    )
                    if wp_run.returncode:
                        tail = (wp_run.stderr or wp_run.stdout or "").strip().splitlines()[-1:] or [f"退出码 {wp_run.returncode}"]
                        warnings.append(f"提示：发布后自动刷新内部待审决策页失败（{tail[0]}），不影响知识库发布。")
                    else:
                        entry["internal_decision_page"] = str(internal_page_out)
        except Exception as exc:
            warnings.append(f"提示：发布后自动刷新内部待审决策页跳过（{exc}），不影响知识库发布。")
    manage = run_manage(Path(args.manage_skill).resolve() / "scripts", vault) if args.manage_skill else {}
    print(json.dumps({**entry, "index_chunks": index["chunks"], "manage": manage, "warnings": warnings}, ensure_ascii=False))
    return 1 if any(manage.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
