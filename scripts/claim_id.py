#!/usr/bin/env python3
"""Company-wide project numbers (ADR-0004): one shared 发号机 folder, one empty file per number.

A number is taken by creating `P-xxx.claim` with exclusive create (it fails when the file already
exists), so two computers can never get the same number, even at the same moment. Never "read a
counter and write it back". A network drop can waste a number; gaps are fine.

The number is written once into the project's screening record as 项目卡.json. Later runs read the
card and reuse the number, so a project never gets a second one. Numbers never change: moving a
project to another group or person only moves folders (kb_relink.py), not the number.

The share should let staff create files in the 发号机 folder but not delete or change them.

    python claim_id.py claim --claim-root <发号机> --record <初筛记录> --company 示例科技 [--group 测试组] [--owner 优化师A] [--raw <原始资料>]
    python claim_id.py seed  --claim-root <发号机> --through P-011   # mark numbers already in use before the machine existed
    python claim_id.py adopt --claim-root <发号机> --vault-root <知识库分组目录> [--apply]   # cards for old published vaults

Old projects with a read-only 02_初筛包 get their card one level up, in SEO-Runs\\<项目>\\项目卡.json;
an old vault (P-xxx_<公司>知识库) of the same client keeps its number instead of taking a new one.
    python claim_id.py show  --claim-root <发号机> [--record <初筛记录>]
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import argparse
import json
import os
import re
import socket
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

CARD_NAME = "项目卡.json"
CARD_SCHEMA = "project-card.v1"
CLAIM_FILE = re.compile(r"^P-(\d{3})\.claim$")
PROJECT_ID = re.compile(r"^P-(\d{3})$")
MAX_NUMBER = 999  # compile's ID patterns accept three digits only; widen them all before going past P-999


class ClaimError(RuntimeError):
    pass


def project_id(number: int) -> str:
    return f"P-{number:03d}"


def taken_numbers(claim_root: Path, *, missing_ok: bool = True) -> set[int]:
    try:
        return {int(m.group(1)) for name in os.listdir(claim_root) if (m := CLAIM_FILE.match(name))}
    except FileNotFoundError:
        if not missing_ok:
            raise
        return set()


def _take(claim_root: Path, number: int) -> bool:
    try:
        with open(claim_root / f"{project_id(number)}.claim", "x", encoding="utf-8"):
            pass  # the file's existence is the claim; it holds no client name or group
        return True
    except FileExistsError:
        return False


def claim(claim_root: Path, wanted: str = "") -> tuple[str, str]:
    """Take one number. `wanted` (e.g. a P-xxx the task list already used) is honoured when still free."""
    try:
        claim_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ClaimError(f"连不上发号机 {claim_root}：{exc}") from exc
    if not claim_root.is_dir():
        raise ClaimError(f"发号机 {claim_root} 不是文件夹")
    note = ""
    m = PROJECT_ID.match(wanted or "")
    try:
        if m:
            if _take(claim_root, int(m.group(1))):
                return wanted, ""
            note = f"{wanted} 已经被别的项目用了，改发新号"
        number = max(taken_numbers(claim_root) or {0}) + 1
        while number <= MAX_NUMBER:
            if _take(claim_root, number):
                return project_id(number), note
            number += 1
    except OSError as exc:
        raise ClaimError(f"在发号机 {claim_root} 领号失败：{exc}") from exc
    raise ClaimError(f"发号机 {claim_root} 的号码已经发到 {project_id(MAX_NUMBER)}，要先把项目号放宽到 4 位")


def is_old_package(path: Path) -> bool:
    return (path / "审计记录" / "package-manifest.json").is_file() or path.name.startswith("02_初筛包") \
        or path.name.startswith("02_补充初筛包") or path.name.startswith("02_客户反馈初筛包")


def card_home(source: Path) -> Path:
    """Where a project's 项目卡.json lives.

    New projects: inside the screening record (02_初筛记录; its digest covers only 初筛清单.csv and
    初筛设置.json, so the card never invalidates a plan). Old 初筛包 are read-only and hashed by their
    manifest, so their card goes one level up, in the project folder beside the packages
    (SEO-Runs\\<项目>\\项目卡.json)."""
    return source.parent if is_old_package(source) else source


def find_card(record: Path, *, strict: bool = False) -> tuple[dict[str, Any], Path] | None:
    """The card of a record, an old 初筛包 (card one level up) or a project folder, with where it was found."""
    # A record also sees a card its project folder got earlier from an old 初筛包.
    home = card_home(record)
    places = [record, home, record.parent] if record.name == "02_初筛记录" else [record, home, home / "02_初筛记录"]
    for folder in dict.fromkeys(places):
        try:
            card = json.loads((folder / CARD_NAME).read_text(encoding="utf-8"))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError) as exc:
            if strict:
                raise ClaimError(f"项目卡无法读取 {folder / CARD_NAME}：{exc}") from exc
            continue
        if isinstance(card, dict) and PROJECT_ID.match(str(card.get("project_id") or "")):
            return card, folder / CARD_NAME
        if strict:
            raise ClaimError(f"项目卡没有有效编号：{folder / CARD_NAME}")
    return None


def read_card(record: Path) -> dict[str, Any] | None:
    found = find_card(record)
    return found[0] if found else None


def ensure_taken(claim_root: Path, pid: str) -> bool:
    """Mark a number that a project already uses (e.g. an old vault) as taken. True if it was free."""
    m = PROJECT_ID.match(pid or "")
    if not m:
        raise ClaimError(f"项目号格式不对：{pid}")
    try:
        claim_root.mkdir(parents=True, exist_ok=True)
        return _take(claim_root, int(m.group(1)))
    except OSError as exc:
        raise ClaimError(f"连不上发号机 {claim_root}：{exc}") from exc


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


VAULT_NAME = re.compile(r"^(P-\d{3})_(.+?)知识库$")
NAME_NOISE = re.compile(r"^\s*\d+\s*[.．、_\-]\s*|客户提供知识库资料|客户提供知识库|企业知识库|知识库|资料|\(\d+\)|（\d+）|\s+")


def existing_vault_id(vault_root: Path | None, company: str, required_id: str = "") -> str:
    """An old project already published under vault_root keeps its number (P-xxx_<公司>知识库)."""
    if not vault_root or not company:
        return ""
    key = NAME_NOISE.sub("", company)
    try:
        names = os.listdir(vault_root)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise ClaimError(f"无法核对已发布库 {vault_root}：{exc}") from exc
    hits = set()
    for name in names:
        match = VAULT_NAME.match(name)
        if not match:
            continue
        if key and NAME_NOISE.sub("", match.group(2)) == key:
            hits.add(match.group(1))
        elif required_id == match.group(1):
            raise ClaimError(f"工作区旧号 {required_id} 已用于 {name}，本次为「{company}」，请核对")
    if len(hits) > 1:
        raise ClaimError(f"「{company}」对应多个已发布库编号，请先核对：{sorted(hits)}")
    return next(iter(hits), "")


PROGRESS_DIR = "_进度"


def default_progress_root(claim_root: str | Path | None, group: str = "") -> str:
    """ADR-0004: _发号机 sits in the share root, so progress cards go to <共享盘>\\_进度\\<组> unless a run says
    otherwise. batch-kb, single compile runs and the dashboard all use this one rule, so a new workspace
    needs no extra setting and its cards are never written nowhere."""
    if not claim_root:
        return ""
    return str(Path(claim_root).parent / PROGRESS_DIR / (str(group or "").strip() or "未分组"))


def write_card(home: Path, pid: str, *, company: str, group: str = "", owner: str = "", website: str = "",
               raw_dirs: list[str] | None = None, progress_root: str = "", adopted: bool = False) -> Path:
    from kb_common import shared_unc
    card = {
        "schema": CARD_SCHEMA, "project_id": pid, "company": company, "group": group, "owner": owner,
        "website": website, "raw_dirs": [shared_unc(d) for d in raw_dirs or []], "progress_root": shared_unc(progress_root),
        "claimed_at": datetime.now().isoformat(timespec="seconds"), "claimed_by_host": socket.gethostname(),
        **({"adopted": True} if adopted else {}),
    }
    write_json_atomic(home / CARD_NAME, card)
    return home / CARD_NAME


@contextmanager
def project_lock(record: Path):
    # Use the same permanent lock file for the old package and the new record.
    # Closing the handle releases the OS lock, including after a process crash.
    folder = record.parent if record.name == "02_初筛记录" else card_home(record)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / ".project-card.lock").open("a+b") as handle:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield
    except OSError as exc:
        raise ClaimError(f"无法完成项目卡登记 {folder}：{exc}") from exc


def validate_card(card, path, company, raw_dirs=None, required_id=""):
    if company and str(card.get("company") or "").strip().casefold() != company.strip().casefold():
        raise ClaimError(f"项目卡 {path} 属于「{card.get('company')}」，本次公司为「{company}」，请核对档案目录")
    if required_id and card["project_id"] != required_id:
        raise ClaimError(f"项目卡 {path} 上是 {card['project_id']}，本次项目号是 {required_id}")

    def locations(paths):
        return {os.path.normcase(os.path.realpath(p)) for p in paths if p}

    if raw_dirs and card.get("raw_dirs") and locations(raw_dirs).isdisjoint(locations(card["raw_dirs"])):
        raise ClaimError(f"项目卡 {path} 的原始资料 {card['raw_dirs']} 和本次 {raw_dirs} 不符，请核对目录")


def claim_for_project(claim_root: Path, record: Path, *, company: str, group: str = "", owner: str = "",
                      website: str = "", raw_dirs: list[str] | None = None, wanted: str = "",
                      progress_root: str = "", vault_root: Path | None = None, required_id: str = "") -> dict[str, Any]:
    """Reuse the number on the project's 项目卡.json, else adopt the number of an already published vault
    (old projects), else take a new one. Writes the card in both last cases."""
    with project_lock(record):
        return _claim_locked(claim_root, record, company, group, owner, website, raw_dirs, wanted,
                             progress_root, vault_root, required_id)


def _claim_locked(claim_root, record, company, group, owner, website, raw_dirs, wanted,
                  progress_root, vault_root, required_id):
    home = card_home(record)
    found = find_card(record, strict=True)
    if found:
        validate_card(*found, company, raw_dirs, required_id)
        ensure_taken(claim_root, found[0]["project_id"])
        return {"project_id": found[0]["project_id"], "reused": True, "note": "", "card": str(found[1])}
    adopted = existing_vault_id(vault_root, company, required_id)
    if adopted and required_id and adopted != required_id:
        raise ClaimError(f"{company} 已发布的库是 {adopted}，本地是 {required_id}，请核对")
    if adopted:
        ensure_taken(claim_root, adopted)
        pid, note = adopted, f"{company} 已有知识库 {adopted}，沿用老号"
    elif required_id:
        if not ensure_taken(claim_root, required_id):
            raise ClaimError(f"旧号 {required_id} 已登记，缺少能证明归属「{company}」的项目卡或同名已发布库，请先核对")
        pid, note = required_id, "已登记工作区旧号"
    else:
        pid, note = claim(claim_root, wanted)
    try:
        write_card(home, pid, company=company, group=group, owner=owner, website=website, raw_dirs=raw_dirs,
                   progress_root=progress_root or default_progress_root(claim_root, group), adopted=bool(adopted))
    except OSError as exc:  # the number is spent; say which one so nobody reuses it by hand
        raise ClaimError(f"已领到 {pid}，但写不进项目卡 {home / CARD_NAME}：{exc}") from exc
    return {"project_id": pid, "reused": False, "adopted": bool(adopted), "note": note, "card": str(home / CARD_NAME)}


PLACEHOLDER_OWNERS = {"待指定", "内容运营（待指定）", "内容运营", "Codex", "-", ""}


def vault_info(vault: Path) -> dict[str, str]:
    """Owner and website from the vault's 01_工作台/10_项目基础信息.md (placeholders count as empty)."""
    info: dict[str, str] = {}
    try:
        lines = (vault / "01_工作台" / "10_项目基础信息.md").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for line in lines:
        m = re.match(r"^\s*-\s*([^：:]+)[：:]\s*(.+?)\s*$", line)
        if m:
            info[m.group(1).strip()] = m.group(2).strip()
    owner = info.get("内容运营负责人", "")
    site = re.search(r"https?://[^\s）)]+", info.get("官网", ""))
    return {"owner": "" if owner in PLACEHOLDER_OWNERS else owner, "website": site.group(0) if site else ""}


def record_raw_dirs(packages: list[Path]) -> list[str]:
    """Raw-material folders named by screening records (初筛设置.json roots); old 初筛包 name none."""
    found: list[str] = []
    for pkg in packages:
        try:
            roots = json.loads((pkg / "初筛设置.json").read_text(encoding="utf-8")).get("roots") or {}
        except (OSError, ValueError):
            continue
        for value in (roots.values() if isinstance(roots, dict) else roots):
            if value and str(value) not in found:
                found.append(str(value))
    return found


def adopt_vaults(claim_root: Path, vault_root: Path, *, group: str = "", progress_root: str = "",
                 apply: bool = False) -> list[dict[str, Any]]:
    """Give every already published vault under vault_root a project card with its current number.

    The card goes beside the vault's screening input (run-info.json packages): inside a 02_初筛记录,
    or in the project folder for old 初筛包. Nothing is written without apply=True."""
    progress_root = progress_root or default_progress_root(claim_root, group)
    rows = []
    for name in sorted(os.listdir(vault_root)):
        m = VAULT_NAME.match(name)
        vault = vault_root / name
        if not m or not vault.is_dir():
            continue
        state = vault / "05_数据与审核" / "70_构建状态"
        try:
            cfg = json.loads((state / "kb-config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        pid = str(cfg.get("project_id") or m.group(1))
        try:
            packages = json.loads((state / "run-info.json").read_text(encoding="utf-8")).get("packages") or []
        except (OSError, ValueError):
            packages = []
        row: dict[str, Any] = {"vault": name, "project_id": pid, "card": "", "action": ""}
        if pid != m.group(1):
            row["action"] = f"跳过：文件夹是 {m.group(1)}，kb-config 是 {pid}，先查清楚"
        elif not packages:
            row["action"] = "跳过：run-info.json 里没有初筛包/初筛记录，找不到放项目卡的地方"
        else:
            source = Path(packages[0])
            home = card_home(source)
            row["card"] = str(home / CARD_NAME)
            if not source.is_dir() or not home.is_dir():
                row["action"] = f"跳过：run-info.json 里的 {source} 不存在（可能搬走了），先用 kb_relink.py 修好路径"
                rows.append(row)
                continue
            try:
                with project_lock(source) if apply else nullcontext():
                    found = find_card(source, strict=True)
                    if found and found[0]["project_id"] == pid:
                        row["action"] = "已有项目卡"
                        row["card"] = str(found[1])
                        validate_card(*found, str(cfg.get("company") or m.group(2)))
                        if apply:
                            ensure_taken(claim_root, pid)
                        card = dict(found[0])
                        info = vault_info(vault)
                        fill = {"owner": info.get("owner", ""), "website": info.get("website", ""),
                                "raw_dirs": record_raw_dirs([Path(p) for p in packages]),
                                "group": group, "progress_root": progress_root}
                        missing = {k: v for k, v in fill.items() if v and not card.get(k)}
                        if card.get("adopted") and missing:  # only fill blanks of cards adopt wrote; the number never changes
                            row["action"] = ("补全项目卡：" if apply else "将补全项目卡：") + "、".join(missing)
                            if apply:
                                write_json_atomic(found[1], {**card, **missing})
                    elif found:
                        row["action"] = f"跳过：项目卡上是 {found[0]['project_id']}，库是 {pid}，先查清楚"
                    else:
                        row["action"] = "写项目卡" if apply else "将写项目卡"
                        if apply:
                            info = vault_info(vault)
                            ensure_taken(claim_root, pid)
                            write_card(home, pid, company=str(cfg.get("company") or m.group(2)), group=group,
                                       owner=info.get("owner", ""), website=info.get("website", ""),
                                       raw_dirs=record_raw_dirs([Path(p) for p in packages]),
                                       progress_root=progress_root, adopted=True)
            except ClaimError as exc:
                row["action"] = f"跳过：{exc}"
        rows.append(row)
    return rows


def seed(claim_root: Path, through: str) -> list[str]:
    m = PROJECT_ID.match(through or "")
    if not m:
        raise ClaimError(f"--through 要写成 P-011 这样，收到：{through}")
    claim_root.mkdir(parents=True, exist_ok=True)
    return [project_id(n) for n in range(1, int(m.group(1)) + 1) if _take(claim_root, n)]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("claim", help="Reuse the record's number or take a new one")
    c.add_argument("--claim-root", required=True)
    c.add_argument("--record", required=True, help="The project's 02_初筛记录 folder; 项目卡.json goes here")
    c.add_argument("--company", required=True)
    c.add_argument("--group", default="")
    c.add_argument("--owner", default="")
    c.add_argument("--website", default="")
    c.add_argument("--raw", action="append", default=[], help="Raw-material folder; repeat for several")
    c.add_argument("--wanted", default="", help="Number to keep if it is still free")
    c.add_argument("--progress-root", default="", help="The group's _进度 folder, kept on the card for progress cards")
    c.add_argument("--vault-root", default="", help="Group vault folder: an old vault of the same client keeps its number")
    a = sub.add_parser("adopt", help="Write project cards for already published vaults (old projects keep their number)")
    a.add_argument("--claim-root", required=True)
    a.add_argument("--vault-root", required=True)
    a.add_argument("--group", default="")
    a.add_argument("--progress-root", default="")
    a.add_argument("--apply", action="store_true", help="Without it, only show what would be written")
    s = sub.add_parser("seed", help="Mark P-001..P-xxx as taken (numbers used before the machine existed)")
    s.add_argument("--claim-root", required=True)
    s.add_argument("--through", required=True)
    w = sub.add_parser("show", help="Show the highest number taken and a record's card")
    w.add_argument("--claim-root", required=True)
    w.add_argument("--record", default="")
    args = parser.parse_args()
    try:
        if args.cmd == "claim":
            result = claim_for_project(Path(args.claim_root), Path(args.record), company=args.company, group=args.group,
                                       owner=args.owner, website=args.website, raw_dirs=args.raw, wanted=args.wanted,
                                       progress_root=args.progress_root,
                                       vault_root=Path(args.vault_root) if args.vault_root else None)
        elif args.cmd == "adopt":
            result = {"applied": args.apply, "vaults": adopt_vaults(Path(args.claim_root), Path(args.vault_root),
                                                                    group=args.group, progress_root=args.progress_root,
                                                                    apply=args.apply)}
        elif args.cmd == "seed":
            result = {"created": seed(Path(args.claim_root), args.through)}
        else:
            nums = taken_numbers(Path(args.claim_root))
            result = {"taken": len(nums), "highest": project_id(max(nums)) if nums else "",
                      "gaps": [project_id(n) for n in range(1, max(nums or {0})) if n not in nums]}
            if args.record:
                result["card"] = read_card(Path(args.record))
    except ClaimError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
