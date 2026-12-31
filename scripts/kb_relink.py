#!/usr/bin/env python3
"""Point a vault at the package's new place, after both were copied to another computer.

The vault's 打开原件 / 打开文件夹 / 对照表 links open files in the package, so they carry the
package's full path. Copied elsewhere, the vault reads fine but those links open nothing.
This rewrites them to where the package is now, makes the one-click originals again (hard
links in the package's 审计记录/按知识库名字, which a zip does not carry), and records the new
place in the project page and the build state, so a later rebuild finds the package too.

Run once after unpacking:
    python kb_relink.py --vault <知识库项目目录> --package <初筛包新位置>
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from kb_common import (MANIFEST_NAME, SCREEN_CSV, SCREEN_SETTINGS, asset_file, canonical_path, expand_packages,
                       has_file, is_package, is_screen_record, load_json, load_package, path_uri, sha256_file,
                       shared_unc, write_json)
from publish_vault import ARCHIVE, PROJECT_INFO, RECEIPT, normalized_hash
from render_kb import ALIAS_FOLDER, NAME_MAP_CSV

STATE_RUN_INFO = "05_数据与审核/70_构建状态/run-info.json"
FILE_LINK = re.compile(r"file://[^)\s\]>|]+")
# Keep code examples out of the audit and require a complete WikiLink pair. Some chemical
# names contain nested square brackets that resemble an opening WikiLink but have no `]]`.
WIKI_LINK = re.compile(r"`[^`\n]*`|!?\[\[([^\]\n|#]+?)(?=\\?\||#|\]\])[^\]\n]*\]\]")


def plain(path: str) -> str:
    """A path for comparing: forward slashes, no trailing slash, case folded (Windows ignores case)."""
    return path.replace("\\", "/").rstrip("/").casefold()


def pair_packages(old: list[str], new: list[Path]) -> dict[str, Path]:
    """Old package path -> new one: by folder name when the names match, else in the order given."""
    pairs: dict[str, Path] = {}
    left = list(new)
    for path in old:
        same = next((p for p in left if p.name.casefold() == Path(path).name.casefold()), None)
        if same:
            pairs[path] = same
            left.remove(same)
    for path in old:
        if path not in pairs and left:
            pairs[path] = left.pop(0)
    return pairs


def link_path(link: str) -> str:
    """The local or UNC path a file: link points at."""
    parsed = urlparse(link)
    path = unquote(parsed.path)
    if parsed.netloc:
        return f"//{parsed.netloc}{path}"
    if path.startswith("/\\\\"):
        return "//" + path[3:].replace("\\", "/")
    return path[1:] if re.match(r"^/[A-Za-z]:", path) else path


def moved_link(link: str, pairs: dict[str, Path]) -> str | None:
    """The same file under the package's new place, or None for a link into somewhere else."""
    local = link_path(link)
    for old, new in pairs.items():
        root = plain(old)
        if plain(local) == root or plain(local).startswith(root + "/"):
            rest = local.replace("\\", "/")[len(root):].lstrip("/")
            return path_uri(new / rest) if rest else path_uri(new)
    return None


def _walk_vault(vault: Path) -> tuple[set[str], set[str], list[tuple[str, Path]]]:
    """Single-pass walk over active vault files, pruning 60_版本归档, 70_构建状态, and .obsidian."""
    names: set[str] = set()
    stems: set[str] = set()
    md_pages: list[tuple[str, Path]] = []
    archive_prefix = ARCHIVE.as_posix()
    state_prefix = "05_数据与审核/70_构建状态"
    for dirpath, dirnames, filenames in os.walk(vault):
        rel_dir = Path(dirpath).relative_to(vault).as_posix()
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d != ".obsidian"]
        else:
            dirnames[:] = [
                d for d in dirnames
                if f"{rel_dir}/{d}" not in {archive_prefix, state_prefix} and d != ".obsidian"
            ]
        for fname in filenames:
            names.add(fname)
            if fname.casefold().endswith(".md"):
                path = Path(dirpath) / fname
                rel = path.relative_to(vault).as_posix()
                stems.add(path.stem)
                md_pages.append((rel, path))
    md_pages.sort(key=lambda pair: pair[0])
    return names, stems, md_pages


def relink_pages(vault: Path, pairs: dict[str, Path], dry_run: bool) -> list[str]:
    changed = []
    _, _, md_pages = _walk_vault(vault)
    for key, page in md_pages:
        text = page.read_text(encoding="utf-8")
        new = FILE_LINK.sub(lambda m: moved_link(m.group(0), pairs) or m.group(0), text)
        if new != text:
            changed.append(key)
            if not dry_run:
                page.write_text(new, encoding="utf-8", newline="\n")
    return changed


def remake_aliases(package: Path, dry_run: bool) -> tuple[int, list[str]]:
    """The package's name map says which knowledge-base name each original has."""
    table = package / NAME_MAP_CSV
    if not table.is_file():
        return 0, [f"{package.name}：没有 {NAME_MAP_CSV}，打开原件的链接没法重建"]
    alias_dir = package / ALIAS_FOLDER
    package_files: dict[str, Path] = {}
    alias_files: set[str] = set()
    record = is_screen_record(package)
    if record:
        # A screening record names originals where they are, by their place among the source folders.
        package_files = {a["source_relpath"].casefold(): asset_file(package, a)
                         for a in load_package(package)["assets"] if has_file(a)}
        alias_files = set(os.listdir(alias_dir)) if alias_dir.is_dir() else set()
    for dirpath, dirnames, filenames in ([] if record else os.walk(package)):
        rel_dir = Path(dirpath).relative_to(package).as_posix()
        if rel_dir == ALIAS_FOLDER:
            alias_files.update(filenames)
            dirnames[:] = []
            continue
        for fname in filenames:
            rel = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            package_files[rel.replace("\\", "/").casefold()] = package / rel
    made, problems = 0, []
    with table.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            name, location = row.get("知识库名字", ""), row.get("初筛包里的位置（原名）", "")
            if not name or not location:
                continue
            norm_loc = location.replace("\\", "/").lstrip("/").casefold()
            if norm_loc not in package_files:
                problems.append(f"原文件不在：{location}")
                continue
            source = package_files[norm_loc]
            alias_name = f"{name}{Path(location).suffix}"
            alias = alias_dir / alias_name
            if dry_run:
                made += 1
                continue
            try:
                is_legacy = source.suffix.casefold() in {".xls", ".doc", ".ppt"}
                exists = alias_name in alias_files
                if exists and not is_legacy and not alias.samefile(source):
                    if alias.stat().st_size != source.stat().st_size or sha256_file(alias) != sha256_file(source):
                        alias.unlink()
                        alias_files.discard(alias_name)
                        exists = False
                if not exists:
                    alias.parent.mkdir(parents=True, exist_ok=True)
                    if is_legacy:
                        shutil.copy2(source, alias)
                    else:
                        try:
                            os.link(source, alias)
                        except OSError:
                            # SMB shares may disallow remote hard links; copy so 打开原件 still works.
                            shutil.copy2(source, alias)
                    alias_files.add(alias_name)
                made += 1
            except OSError as exc:
                problems.append(f"建不了 {alias.name}（{exc.strerror or type(exc).__name__}）")
    return made, problems


def record_place(vault: Path, pairs: dict[str, Path], dry_run: bool) -> None:
    state = vault / STATE_RUN_INFO
    if state.is_file():
        info = load_json(state)
        info["packages"] = [shared_unc(pairs.get(p, Path(p))) for p in info.get("packages", [])]
        if not dry_run:
            write_json(state, info)
    project = vault / PROJECT_INFO
    if project.is_file() and not dry_run:
        text = project.read_text(encoding="utf-8")
        places = "；".join(shared_unc(p) for p in pairs.values())
        text = re.sub(r"(?m)^- 客户原始资料路径：.*$", lambda _: f"- 客户原始资料路径：{places}", text)
        project.write_text(text, encoding="utf-8", newline="\n")


CSV_REL = "03_正式知识/90_素材/00_素材清单.csv"
CSV_LINK_PAGES = ("03_正式知识/90_素材/00_素材索引.md", "01_工作台/00_知识库总览.md")
CSV_WIKI_RE = re.compile(r"(\[\[[^\]\n]*00_素材清单\.csv[^\]\n]*\]\])(?:\s*（\[用表格软件打开\]\([^)]+\)）)?")


def attach_csv_open_links(vault: Path, dry_run: bool = False) -> list[str]:
    """Attach an idempotent file:// open link next to [[...00_素材清单.csv]] so Excel/WPS opens it with one click."""
    csv_path = canonical_path(vault / CSV_REL)
    if not csv_path.is_file():
        return []
    csv_uri = path_uri(csv_path)
    changed: list[str] = []
    for rel in CSV_LINK_PAGES:
        page = vault / rel
        if not page.is_file():
            continue
        text = page.read_text(encoding="utf-8")
        new_text = CSV_WIKI_RE.sub(lambda m: f"{m.group(1)}（[用表格软件打开]({csv_uri})）", text)
        if new_text != text:
            changed.append(rel)
            if not dry_run:
                page.write_text(new_text, encoding="utf-8", newline="\n")
    return changed


def keep_receipt(vault: Path, changed: list[str], dry_run: bool) -> None:
    """Relinked pages are still this skill's own; the receipt follows so the next publish goes ahead."""
    path = vault / RECEIPT
    if dry_run or not path.is_file():
        return
    receipt = load_json(path)
    for key in [*changed, PROJECT_INFO.as_posix()]:
        if key in receipt.get("files", {}) and (vault / key).is_file():
            receipt["files"][key] = normalized_hash(vault / key)
    write_json(path, receipt)


def replace_record_prefixes(package: Path, rules: list[tuple[str, str]], dry_run: bool) -> dict[str, str]:
    """Update roots in 初筛设置.json when the shared folder or server moved."""
    if not rules or not is_screen_record(package):
        return {}
    settings_path = package / SCREEN_SETTINGS
    settings = load_json(settings_path)
    roots = dict(settings.get("roots") or {})
    updated: dict[str, str] = {}
    for alias, raw_root in roots.items():
        norm_root = raw_root.rstrip("\\/")
        for old_pre, new_pre in rules:
            old_clean = old_pre.rstrip("\\/")
            new_clean = new_pre.rstrip("\\/")
            if norm_root.casefold() == old_clean.casefold():
                new_val = new_clean
            elif norm_root.casefold().startswith((old_clean + "\\").casefold()) or norm_root.casefold().startswith((old_clean + "/").casefold()):
                new_val = new_clean + norm_root[len(old_clean):]
            else:
                continue
            new_val = str(canonical_path(new_val))
            if new_val != raw_root:
                roots[alias] = new_val
                updated[alias] = f"{raw_root} -> {new_val}"
            break
    if updated and not dry_run:
        settings["roots"] = roots
    emb_list = list(settings.get("embedded_packages") or [])
    emb_changed = False
    for idx, raw_emb in enumerate(emb_list):
        norm_emb = raw_emb.rstrip("\\/")
        for old_pre, new_pre in rules:
            old_clean, new_clean = old_pre.rstrip("\\/"), new_pre.rstrip("\\/")
            if norm_emb.casefold() == old_clean.casefold():
                new_val = str(canonical_path(new_clean))
            elif norm_emb.casefold().startswith((old_clean + "\\").casefold()) or norm_emb.casefold().startswith((old_clean + "/").casefold()):
                new_val = str(canonical_path(new_clean + norm_emb[len(old_clean):]))
            else:
                continue
            if new_val != raw_emb:
                emb_list[idx] = new_val
                updated[f"embedded[{idx}]"] = f"{raw_emb} -> {new_val}"
                emb_changed = True
            break
    if (updated or emb_changed) and not dry_run:
        settings["roots"] = roots
        if emb_changed:
            settings["embedded_packages"] = emb_list
        write_json(settings_path, settings)
    return updated


def main() -> int:
    parser = argparse.ArgumentParser(description="Point a copied vault at the package's new place.")
    parser.add_argument("--vault", required=True, help="Knowledge-base project folder")
    parser.add_argument("--package", action="append", default=[], help="Where the package is now; repeat for several")
    parser.add_argument("--replace-prefix", action="append", default=[],
                        help="Move 初筛设置.json source roots when the share moved: OLD_PREFIX=NEW_PREFIX (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="Only say what would change")
    parser.add_argument("--check", action="store_true", help="Only check that every link opens here; change nothing")
    args = parser.parse_args()
    prefix_rules: list[tuple[str, str]] = []
    for item in args.replace_prefix:
        if "=" not in item:
            parser.error("--replace-prefix 格式应为 旧前缀=新前缀")
        old_pre, new_pre = item.split("=", 1)
        if old_pre.strip() and new_pre.strip():
            prefix_rules.append((old_pre.strip(), new_pre.strip()))
    vault = canonical_path(args.vault)
    if args.check:
        report = check_links(vault)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if report["broken"] or report["wiki_broken"] or report.get("missing_originals") else 0
    if not args.package:
        parser.error("要指定 --package（初筛包现在的位置），只检查链接时用 --check")
    packages = expand_packages(args.package)
    for package in packages:
        if not is_package(package):
            raise SystemExit(f"{package} 不是初筛包或初筛记录目录（没有 {MANIFEST_NAME}，也没有 {SCREEN_CSV}）")
    roots_updated: dict[str, dict[str, str]] = {}
    for package in packages:
        changes = replace_record_prefixes(package, prefix_rules, args.dry_run)
        if changes:
            roots_updated[str(package)] = changes
    packages = expand_packages(packages)
    state = vault / STATE_RUN_INFO
    old = load_json(state).get("packages", []) if state.is_file() else []
    if not old:
        raise SystemExit(f"知识库里没有记录上次用的初筛包（{STATE_RUN_INFO}），不知道旧路径。")
    pairs = pair_packages(old, packages)
    changed = relink_pages(vault, pairs, args.dry_run)
    changed.extend(k for k in attach_csv_open_links(vault, args.dry_run) if k not in changed)
    aliases, problems = 0, []
    for package in packages:
        made, issues = remake_aliases(package, args.dry_run)
        aliases += made
        problems += issues
    record_place(vault, pairs, args.dry_run)
    keep_receipt(vault, changed, args.dry_run)
    report = {"packages": {old_path: str(new) for old_path, new in pairs.items()}, "pages_relinked": len(changed),
              "originals_linked": aliases, "problems": problems[:10], "dry_run": args.dry_run,
              **({"roots_updated": roots_updated} if roots_updated else {})}
    if not args.dry_run:
        report["check"] = check_links(vault)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if problems:
        print("打开原件的链接有建不了的：初筛包要和原文件在同一个磁盘上，不能是网盘或只读位置。")
    if report.get("check", {}).get("broken"):
        print("还有打不开的链接，见 check.examples。")
        return 1
    return 0


def check_links(vault: Path) -> dict[str, Any]:
    """Every file: link and every [[link]] in the vault: does it open on this computer?"""
    names, stems, md_pages = _walk_vault(vault)
    exists_cache: dict[str, bool] = {}
    wiki_path_cache: dict[str, bool] = {}
    vault_prefix = f"{vault.name}/"
    files = broken = wiki = wiki_broken = missing_originals = 0
    examples: list[str] = []
    for key, page in md_pages:
        text = page.read_text(encoding="utf-8", errors="replace")
        if key.startswith("02_源资料/10_净化原文/") and "/官网页面/" not in key:
            orig_match = re.search(r"(?m)^> - 原文件：(.+)$", text)
            if orig_match and "[打开原件](file://" not in orig_match.group(1):
                missing_originals += 1
                if len(examples) < 10:
                    examples.append(f"{key} → 缺少[打开原件]链接")
        for match in FILE_LINK.finditer(text):
            files += 1
            target_path = link_path(match.group(0))
            if target_path not in exists_cache:
                exists_cache[target_path] = Path(target_path).exists()
            if not exists_cache[target_path]:
                broken += 1
                if len(examples) < 10:
                    examples.append(f"{key} → {target_path}")
        for match in WIKI_LINK.finditer(text):
            link_target = match.group(1)
            if link_target is None:
                continue
            wiki += 1
            raw_target = link_target.strip().replace("\\", "/")
            target = raw_target.split("/")[-1]
            if target not in names and target not in stems:
                rel = raw_target[len(vault_prefix):] if raw_target.startswith(vault_prefix) else raw_target
                found = False
                if "/" in rel:
                    if rel not in wiki_path_cache:
                        wiki_path_cache[rel] = (vault / rel).is_file() or (vault / f"{rel}.md").is_file()
                    found = wiki_path_cache[rel]
                if not found:
                    wiki_broken += 1
                    if len(examples) < 10:
                        examples.append(f"{key} → [[{target}]]")
    return {"file_links": files, "broken": broken, "missing_originals": missing_originals,
            "wiki_links": wiki, "wiki_broken": wiki_broken, "examples": examples}


if __name__ == "__main__":
    sys.exit(main())
