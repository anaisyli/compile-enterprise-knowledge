#!/usr/bin/env python3
"""Shared rules and file helpers for the knowledge-base pipeline."""

from __future__ import annotations

import atexit
import ctypes
import hashlib
import json
import ntpath
import os
import re
import sys
import unicodedata
import urllib.parse
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable


def _utf8_when_captured() -> None:
    """Chinese output read through a pipe (an agent, a log file) is UTF-8, not the Windows code page.

    A real console window is left alone: Python writes to it in Unicode already."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty() and (stream.encoding or "").replace("-", "").lower() != "utf8":
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


_utf8_when_captured()
# Child processes (run_pipeline's steps, LibreOffice helpers) inherit the same choice.
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

SKILL_VERSION = "0.1.0"


def is_light_mode(config: dict[str, Any] | None) -> bool:
    """True when the vault uses ADR-0005 light-mode formal pages instead of legacy curate.py topics."""
    if not isinstance(config, dict):
        return False
    curation = config.get("curation")
    if isinstance(curation, dict) and str(curation.get("mode") or "").casefold() == "light":
        return True
    if str(config.get("build_stage") or "").casefold() == "light":
        return True
    return bool(config.get("pilot_source_evidence"))

MODULES = {
    "company": "10_公司概述",
    "product": "20_产品介绍",
    "solution": "30_解决方案",
    "case": "40_合作案例",
    "industry": "50_行业知识与洞察/10_企业提供",
    "faq": "60_FAQ",
    "other": "70_其他",
}

# Tier replaces per-claim evidence: it says how far a source can be trusted, and
# so which downstream use may read it without another check.
TIERS = {
    "T1": {"label": "官方发布物", "visibility": "public", "uses": ["article", "website", "crm", "agent"]},
    "T2": {"label": "公司自建文档", "visibility": "internal", "uses": ["article", "crm", "agent"]},
    "T3": {"label": "产品表字段", "visibility": "internal", "uses": ["crm", "agent"]},
    "T4": {"label": "单次沟通要点", "visibility": "internal", "uses": ["agent"]},
}

# Same labels as prepare-seo-knowledge-materials uses for resource_type.
RESOURCE_LABELS = {
    "company": "公司与资质资料",
    "marketing": "营销宣传",
    "business_scenario": "业务场景",
    "product": "产品资料",
    "competitor": "竞对资料",
    "seo_ops": "SEO运营资料",
    "transaction": "交易往来",
    "pricing": "价格",
    "finance": "财务",
    "noise": "无知识价值",
    "website": "客户官网",
    "unknown": "未归类",
}

ROLE_LABELS = {
    "style": "款号",
    "name": "品名",
    "description": "描述",
    "fabric": "面料",
    "size": "尺码",
}
ROLE_ORDER = ["style", "name", "description", "fabric", "size"]

WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}
MAX_NAME_LENGTH = 90
PACKAGE_PREFIXES = re.compile(r"^(?:E-排除__05-其他__|发送优化师__A类-官方宣传材料__|A-原文保留__)+")

MANIFEST_NAME = "审计记录/package-manifest.json"
TRIAGE_NAME = "审计记录/triage-results.json"
POINTS_NAME = "C-知识点/knowledge-points.jsonl"

# A screening record (02_初筛记录) lists the client's files where they are; nothing is copied.
SCREEN_CSV = "初筛清单.csv"
SCREEN_SETTINGS = "初筛设置.json"
SCREEN_UNPACKED = "解压"
SCREEN_COLUMNS = [
    ("编号", "item_id"), ("根目录", "root"), ("相对位置", "relpath"), ("文件名", "display_name"),
    ("扩展名", "extension"), ("类型", "asset_kind"), ("字节数", "byte_size"), ("修改时间", "mtime_ns"),
    ("SHA256", "source_hash"), ("类别", "decision"), ("业务标签", "resource_type"), ("识别文字", "needs_ocr"),
    ("原因代码", "reason_code"), ("说明", "reason_note"), ("判断方", "decided_by"),
    ("所属压缩包", "archive_item_id"), ("编号来源", "id_origin"),
]

CLEAN_DIRECTORY = "03_净化md"
BUILD_DIRECTORY = "04_知识库构建"


_DRIVE_PREFIX_RE = re.compile(r"^([A-Za-z]:)([\\/].*)?$")


def _strip_extended_prefix(text: str) -> str:
    if text.startswith("\\\\?\\UNC\\") or text.startswith("\\\\?\\unc\\"):
        return "\\\\" + text[8:]
    if text.startswith("\\\\?\\") and len(text) >= 6 and text[5] == ":":
        return text[4:]
    return text


def _normalize_unc(text: str) -> str:
    cleaned = _strip_extended_prefix(text).lstrip("\\/").replace("/", "\\")
    normalized = ntpath.normpath("\\\\" + cleaned)
    # Collapse trailing slash on a bare \\server\share share root so K: and K:\ match.
    parts = [part for part in normalized.lstrip("\\").split("\\") if part]
    if len(parts) == 2:
        return f"\\\\{parts[0]}\\{parts[1]}"
    return normalized


def _parse_drive_mappings(drive_mappings: dict[str, str] | None = None) -> dict[str, str]:
    raw: dict[str, Any] = {}
    env_json = os.environ.get("EKB_DRIVE_MAPPINGS", "").strip()
    if env_json:
        try:
            loaded = json.loads(env_json)
            if isinstance(loaded, dict):
                raw.update(loaded)
        except json.JSONDecodeError:
            pass
    if isinstance(drive_mappings, dict):
        raw.update(drive_mappings)
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        drive = str(key).strip().rstrip("\\/")
        if len(drive) == 1 and drive.isalpha():
            drive += ":"
        drive = drive.upper()
        if not re.match(r"^[A-Z]:$", drive):
            continue
        target = _strip_extended_prefix(str(value).strip())
        if not target:
            continue
        if target.startswith("//") or target.startswith("\\\\"):
            target = _normalize_unc(target)
        else:
            target = target.rstrip("\\/")
        cleaned[drive] = target
    return cleaned


def _wnet_unc_for_drive(drive: str) -> str:
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return ""
    try:
        wnet_get = ctypes.windll.mpr.WNetGetConnectionW
        size = ctypes.c_uint32(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        rc = wnet_get(drive.upper(), buf, ctypes.byref(size))
        if rc == 234 and size.value > 0:  # ERROR_MORE_DATA
            buf = ctypes.create_unicode_buffer(size.value)
            rc = wnet_get(drive.upper(), buf, ctypes.byref(size))
        if rc == 0 and buf.value:
            return _normalize_unc(buf.value)
    except OSError:
        return ""
    return ""


def _registry_unc_for_drive(drive: str) -> str:
    if os.name != "nt" or not drive or not drive[0].isalpha():
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"Network\\{drive[0].upper()}") as key:
            remote, _ = winreg.QueryValueEx(key, "RemotePath")
        if isinstance(remote, str) and remote.strip():
            return _normalize_unc(remote.strip())
    except OSError:
        return ""
    return ""


def _rewrite_mapped_drive(target: str, rest: str) -> Path:
    suffix = rest.lstrip("\\/")
    combined = target.rstrip("\\/") + ("\\" + suffix if suffix else "")
    if combined.startswith("//") or combined.startswith("\\\\"):
        return Path(_normalize_unc(combined))
    return Path(ntpath.normpath(combined))


def canonical_path(path: Path | str, drive_mappings: dict[str, str] | None = None) -> Path:
    """Resolve mapped Windows drive paths to canonical UNC paths when possible."""
    text = _strip_extended_prefix(str(path).strip())
    if not text:
        return Path(path)
    if text.startswith("//") or text.startswith("\\\\"):
        return Path(_normalize_unc(text))
    mappings = _parse_drive_mappings(drive_mappings)
    match = _DRIVE_PREFIX_RE.match(text)
    if match:
        drive = match.group(1).upper()
        rest = (match.group(2) or "").replace("/", "\\")
        target = mappings.get(drive) or _wnet_unc_for_drive(drive)
        if target:
            return _rewrite_mapped_drive(target, rest)
    if os.name == "nt" or not match:
        try:
            resolved = str(Path(text).resolve())
        except OSError:
            resolved = text
    else:
        resolved = ntpath.normpath(text.replace("/", "\\"))
    resolved = _strip_extended_prefix(resolved)
    if resolved.startswith("//") or resolved.startswith("\\\\"):
        return Path(_normalize_unc(resolved))
    resolved_match = _DRIVE_PREFIX_RE.match(resolved)
    if resolved_match:
        drive = resolved_match.group(1).upper()
        rest = (resolved_match.group(2) or "").replace("/", "\\")
        target = mappings.get(drive) or _registry_unc_for_drive(drive)
        if target:
            return _rewrite_mapped_drive(target, rest)
    return Path(resolved)


def shared_unc(value: Any) -> str:
    """Text of a path to record on the share: a mapped drive (K:\\...) becomes its UNC path.

    Drive letters differ per computer, so records, cards and settings keep \\\\server\\share paths.
    Local disks, junctions and UNC paths are kept as given; a drive that maps to nothing stays as it is.
    Several paths joined with "；" are converted one by one."""
    text = str(value or "")
    if "；" in text:
        return "；".join(shared_unc(part) for part in text.split("；"))
    if not _DRIVE_PREFIX_RE.match(text.strip()):
        return text
    try:
        real = str(canonical_path(text))
    except (OSError, ValueError):
        return text
    return real if real.startswith("\\\\") else text


def long_path(path: Path | str) -> str:
    """Return a path that survives the Windows 260-character limit."""
    text = os.path.abspath(str(path))
    if os.name == "nt" and len(text) >= 240 and not text.startswith("\\\\?\\"):
        if text.startswith("\\\\"):
            return "\\\\?\\UNC\\" + text[2:]
        return "\\\\?\\" + text
    return text


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(long_path(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def short_hash(text: str, length: int = 12) -> str:
    return sha256_text(text)[:length]


def safe_name(name: str, fallback: str = "file") -> str:
    """Turn an untrusted name into one safe path component."""
    leaf = re.split(r"[\\/]", name)[-1]
    leaf = re.sub(r'[<>:"|?*#^\[\]\x00-\x1f]', "_", leaf).strip(" .")
    leaf = re.sub(r"\s+", " ", leaf) or fallback
    if leaf.split(".")[0].upper() in WINDOWS_RESERVED:
        leaf = f"_{leaf}"
    return leaf[:MAX_NAME_LENGTH].rstrip(" .")


def source_stem(display_name: str) -> str:
    """Drop the packaging prefixes earlier runs left on file names."""
    return Path(PACKAGE_PREFIXES.sub("", display_name)).stem


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace(" ", " ")).strip()


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def remaining_ocr_pages(build: Path, item_id: str, pages: list[int],
                        folders: tuple[str, ...] = ("mineru-units", "reducto-units")) -> list[int]:
    units = []
    # Reducto's reading counts too: a page it read is not sent to MinerU's or the model's queue again.
    for folder in folders:
        path = build / folder / f"{item_id}.json"
        units += load_json(path).get("units", []) if path.is_file() else []
    covered = set()
    for unit in units:
        match = re.search(r"\b(?:page|slide)\s+(\d+)\b", unit.get("locator", ""), re.IGNORECASE)
        # A page someone looked at and found no words on is done too.
        if match and (unit.get("text", "").strip() or unit.get("empty")):
            covered.add(int(match.group(1)))
    return [page for page in pages if page not in covered]


PAGED_FILES = {".pdf", ".pptx", ".ppt"}


def read_by(build: Path) -> dict[str, set[str]]:
    """What read each file beyond its text layer: "mineru", "reducto", "ai" (AI 读图), "check" (pages looked at against the picture)."""
    found: dict[str, set[str]] = {}
    folder = build / "mineru-units"
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        record = load_json(path)
        item_id = record.get("item_id") or path.stem
        if record.get("source") == "mineru":
            found.setdefault(item_id, set()).add("mineru")
        if any(unit.get("engine") == "ai" and not unit.get("checked") for unit in record.get("units", [])):
            found.setdefault(item_id, set()).add("ai")
    folder = build / "reducto-units"
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        found.setdefault(load_json(path).get("item_id") or path.stem, set()).add("reducto")
    results = build / "page-check" / "results.json"
    for entry in (load_json(results) if results.is_file() else {}).values():
        found.setdefault(entry["item_id"], set()).add("check")
    return found


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        # JSONL records end at LF. Unicode NEL/line/paragraph separators may occur inside JSON strings.
        for line in path.read_text(encoding="utf-8").split("\n")
        if line.strip()
    ]


def write_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(long_path(path), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def is_screen_record(package: Path) -> bool:
    return (Path(package) / SCREEN_CSV).is_file() and (Path(package) / SCREEN_SETTINGS).is_file()


def read_screen_rows(record: Path) -> list[dict[str, str]]:
    import csv

    names = dict(SCREEN_COLUMNS)
    with open(long_path(Path(record) / SCREEN_CSV), encoding="utf-8-sig", newline="") as handle:
        return [{names.get(k, k): (v or "").strip() for k, v in row.items() if k} for row in csv.DictReader(handle)]


def screen_assets(record: Path) -> list[dict[str, Any]]:
    """The CSV read as manifest assets: same keys, plus file_root where the file really sits."""
    record = Path(record)
    roots = load_json(record / SCREEN_SETTINGS).get("roots", {})
    rows = read_screen_rows(record)

    def source_relpath(row: dict[str, str]) -> str:
        if len(roots) > 1:
            return f"{Path(roots.get(row['root'], row['root'])).name}/{row['relpath']}"
        return row["relpath"]

    relpaths = {row["item_id"]: source_relpath(row) for row in rows if row.get("root") in roots}
    archives_path = record / "审计记录" / "archives.json"
    archives = load_json(archives_path) if archives_path.is_file() else {}
    assets = []
    for row in rows:
        member = row.get("root") == SCREEN_UNPACKED
        archive = row.get("archive_item_id") or ""
        if member:
            file_root = record / SCREEN_UNPACKED / ((archives.get(archive) or {}).get("unpacked_to") or archive)
            relpath = f"{relpaths.get(archive, archive)}/{row['relpath']}"
        else:
            file_root = Path(roots.get(row.get("root"), ""))
            relpath = source_relpath(row)
        decision = row.get("decision") or "D"
        asset = {
            "item_id": row["item_id"],
            "display_name": row.get("display_name") or Path(row["relpath"]).name,
            "asset_kind": row.get("asset_kind") or "other",
            "decision": decision,
            "resource_type": row.get("resource_type") or "unknown",
            "source_hash": row.get("source_hash", ""),
            "byte_size": int(row.get("byte_size") or 0),
            "source_relpath": relpath,
            "path": row["relpath"],
            "file_root": str(file_root),
            "copy_status": "in_place",
            "importable": decision == "A",
            "usable_as_fact": decision == "A",
            "pending_client_review": False,
            "pending_units": [],
            "review_group": None,
            "screen_reason": row.get("reason_code", ""),
            "screen_note": row.get("reason_note", ""),
            "archive_item_id": archive,
        }
        # A picture nobody asked to read is material to look at, kept as it is.
        if asset["asset_kind"] == "image" and row.get("needs_ocr") != "是":
            asset["folder_rule"] = "screen:media"
        assets.append(asset)
    return assets


EMBEDDED_OVERRIDES_NAME = "审计记录/embedded_overrides.json"
_EMBEDDED_OVERRIDES: dict[str, dict[str, dict[str, Any]]] = {}


def _norm_pkg_key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path))).rstrip("\\/")


def _register_embedded_overrides(record: Path, settings: dict[str, Any], drive_mappings: dict[str, str] | None = None) -> None:
    overrides_path = record / EMBEDDED_OVERRIDES_NAME
    if not overrides_path.is_file():
        return
    overrides = load_json(overrides_path)
    if not isinstance(overrides, dict) or not overrides:
        return
    by_pkg = overrides.get("__by_package__")
    has_scoped = isinstance(by_pkg, dict)
    scoped_norm = {_norm_pkg_key(k): v for k, v in by_pkg.items() if isinstance(v, dict)} if has_scoped else {}
    flat_fallback = {k: v for k, v in overrides.items() if k != "__by_package__" and isinstance(v, dict)}
    for emb in settings.get("embedded_packages") or []:
        emb_path = canonical_path(emb, drive_mappings)
        ek = _norm_pkg_key(emb_path)
        if has_scoped and ek in scoped_norm:
            _EMBEDDED_OVERRIDES[ek] = scoped_norm[ek]
        elif flat_fallback:
            _EMBEDDED_OVERRIDES[ek] = flat_fallback


def _discover_embedded_overrides(package: Path) -> dict[str, dict[str, Any]] | None:
    """Fallback when an embedded package is loaded directly before its parent screen record."""
    pkg_key = _norm_pkg_key(package)
    cur = package.parent
    for _ in range(4):
        if not cur or cur == cur.parent:
            break
        if (cur / SCREEN_SETTINGS).is_file() and (cur / EMBEDDED_OVERRIDES_NAME).is_file():
            settings = load_json(cur / SCREEN_SETTINGS)
            if isinstance(settings, dict):
                _register_embedded_overrides(cur, settings)
                if pkg_key in _EMBEDDED_OVERRIDES:
                    return _EMBEDDED_OVERRIDES[pkg_key]
        cur = cur.parent
    return None


def _apply_embedded_overrides(package: Path, assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pkg_key = _norm_pkg_key(package)
    overrides = _EMBEDDED_OVERRIDES.get(pkg_key)
    if overrides is None:
        overrides = _discover_embedded_overrides(package)
    if not overrides:
        return assets
    updated: list[dict[str, Any]] = []
    for asset in assets:
        ov = overrides.get(asset.get("item_id", ""))
        if not ov:
            updated.append(asset)
            continue
        item = dict(asset)
        decision = ov.get("decision") or item.get("decision") or "D"
        item["decision"] = decision
        item["importable"] = decision == "A"
        item["usable_as_fact"] = decision == "A"
        if ov.get("reason_code"):
            item["screen_reason"] = ov["reason_code"]
        if "reason_note" in ov:
            item["screen_note"] = ov["reason_note"]
        if ov.get("bucket"):
            item["screen_bucket"] = ov["bucket"]
        if ov.get("resource_type"):
            item["resource_type"] = ov["resource_type"]
        updated.append(item)
    return updated


def load_package(package: Path) -> dict[str, Any]:
    """{"assets", "triage", "points"} of an old preparation package or of a screening record."""
    package = Path(package)
    if is_screen_record(package):
        settings = load_json(package / SCREEN_SETTINGS)
        _register_embedded_overrides(package, settings)
        return {"assets": screen_assets(package), "triage": {}, "points": None}
    triage_path = package / TRIAGE_NAME
    assets = _apply_embedded_overrides(package, load_json(package / MANIFEST_NAME)["assets"])
    return {
        "assets": assets,
        "triage": {item["item_id"]: item for item in load_json(triage_path)["items"]} if triage_path.is_file() else {},
        "points": package / POINTS_NAME,
    }


def is_package(package: Path) -> bool:
    return is_screen_record(package) or (Path(package) / MANIFEST_NAME).is_file()


def expand_packages(raw_packages: list[str | Path], drive_mappings: dict[str, str] | None = None) -> list[Path]:
    """Normalize package paths and auto-include any embedded legacy packages discovered in a screening record."""
    result: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            result.append(path)

    for raw in raw_packages:
        pkg = canonical_path(raw, drive_mappings)
        add(pkg)
        if is_screen_record(pkg):
            settings = load_json(pkg / SCREEN_SETTINGS)
            _register_embedded_overrides(pkg, settings, drive_mappings)
            for emb in settings.get("embedded_packages") or []:
                emb_path = canonical_path(emb, drive_mappings)
                if (emb_path / MANIFEST_NAME).is_file():
                    add(emb_path)
    return result


def _resolve_unicode_variant(root: Path, relative: str, expected_sha256: str = "") -> Path:
    """Fall back between NFC and NFD paths when a file with accented characters is missing.

    Pure ASCII and standard CJK paths have identical NFC/NFD forms and return immediately
    with zero extra filesystem calls. When an alternative normalization exists and a
    source_hash is known, accept it only if the file's SHA-256 matches."""
    path = root / relative
    nfc = unicodedata.normalize("NFC", relative)
    nfd = unicodedata.normalize("NFD", relative)
    if nfc == relative == nfd:
        return path
    try:
        if Path(long_path(path)).is_file():
            return path
        for alt in (nfd, nfc):
            if alt == relative:
                continue
            candidate = root / alt
            if Path(long_path(candidate)).is_file():
                if not expected_sha256 or sha256_file(candidate) == expected_sha256:
                    return candidate
    except OSError:
        return path
    return path


def asset_file(package: Path, asset: dict[str, Any]) -> Path:
    root = Path(asset.get("file_root") or package)
    return _resolve_unicode_variant(root, asset["path"], str(asset.get("source_hash") or ""))


def route_file(route: dict[str, Any]) -> Path | None:
    root = route.get("file_root") or route.get("package")
    if not (root and route.get("path")):
        return None
    return _resolve_unicode_variant(Path(root), route["path"], str(route.get("source_hash") or ""))


def media_file(entry: dict[str, Any]) -> Path | None:
    """A media.json entry names its file by package_path, not path."""
    root = entry.get("file_root") or entry.get("package")
    return Path(root) / (entry.get("package_path") or "") if root else None


def has_file(asset: dict[str, Any]) -> bool:
    return asset.get("copy_status") in {"copied", "in_place"} and bool(asset.get("path"))


RUN_LOCK = ".run_pipeline.lock"   # Same file name as the pipeline's old lock; tests rely on it.
LOCK_HOLDER = "CEK_RUN_LOCK"      # Env var naming the pid of the process holding the lock.


def alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def run_lock(run: Path, what: str) -> bool:
    """One script at a time per run folder: two would overwrite each other's files halfway.

    The lock file holds "<pid> <time> <what>". A step spawned by the holder inherits
    LOCK_HOLDER and passes without touching the file; the holder's atexit removes it, and
    only while it still holds our pid. Returns False when a live foreign process holds it."""
    run.mkdir(parents=True, exist_ok=True)
    lock = run / RUN_LOCK
    if lock.is_file():
        try:
            parts = lock.read_text(encoding="utf-8").split()
            pid = int(parts[0])
        except (ValueError, IndexError, OSError):
            parts, pid = [], 0
        if pid and pid != os.getpid() and os.environ.get(LOCK_HOLDER) != str(pid) and alive(pid):
            holder = " ".join(parts[2:]) if len(parts) > 2 else "建库"
            print(f"这个运行目录正在运行 {holder}（进程 {pid}）。等它跑完再来；确定它已经停了，删掉 {lock} 再重跑。")
            return False
        if pid and os.environ.get(LOCK_HOLDER) == str(pid):
            return True  # Inherited from the parent that holds the lock; the parent removes it.
    lock.write_text(f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')} {what}\n", encoding="utf-8")
    mine = str(os.getpid())

    def release() -> None:
        try:
            if lock.is_file() and lock.read_text(encoding="utf-8").split()[:1] == [mine]:
                lock.unlink()
        except OSError:
            pass

    atexit.register(release)
    return True


VAULT_LOCK = "05_数据与审核/70_构建状态/.vault.lock"
# A lock older than this is a crashed run: a publish or a research collect takes minutes, not hours.
VAULT_LOCK_HOURS = 2


def vault_lock(vault: Path, what: str) -> bool:
    """One writer at a time per vault, across computers: the vault often sits on a shared drive.

    The lock file holds "<pid>\\t<host>\\t<time>\\t<what>". A process id means nothing on another
    computer, so a lock from another host is honoured until it is VAULT_LOCK_HOURS old; one from
    this host is honoured while its process lives. Released at exit, only while still ours."""
    import socket
    from datetime import timedelta
    lock = vault / VAULT_LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    host, mine = socket.gethostname(), str(os.getpid())
    for _ in range(2):
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                pid, other, when, holder = (lock.read_text(encoding="utf-8").split("\t") + ["", "", "", ""])[:4]
                started = datetime.fromisoformat(when)
            except (OSError, ValueError):
                pid, other, started, holder = "", "", datetime.min, ""
            fresh = datetime.now() - started < timedelta(hours=VAULT_LOCK_HOURS)
            if pid == mine and other == host:
                return True
            held = fresh and (other != host or (pid.isdigit() and alive(int(pid))))
            if held:
                print(f"知识库正在被 {other or '另一台电脑'} 上的 {holder.strip() or '另一个任务'} 使用（{started:%Y-%m-%d %H:%M} 开始）。"
                      f"等它结束再来；确定它已经停了，删掉 {lock} 再重跑。")
                return False
            try:
                lock.unlink()  # Left by a run that crashed or by a process that is gone.
            except OSError:
                return False
            continue
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(f"{mine}\t{host}\t{datetime.now().isoformat(timespec='seconds')}\t{what}\n")

        def release() -> None:
            try:
                if lock.is_file() and lock.read_text(encoding="utf-8").split("\t")[:2] == [mine, host]:
                    lock.unlink()
            except OSError:
                pass

        atexit.register(release)
        return True
    return False


SITE_VIEW_ROOT = "03_正式知识/80_建站资料"


def site_view_enabled(config: dict[str, Any]) -> bool:
    """The 80_建站资料 view is made only when asked for: "site_view": {"enabled": true}."""
    setting = config.get("site_view")
    return isinstance(setting, dict) and setting.get("enabled") is True


def site_view_unset(config: dict[str, Any]) -> bool:
    return not isinstance(config.get("site_view"), dict) or "enabled" not in config["site_view"]


def file_extension(name: str) -> str:
    """Lower-case extension. A file called just ".jpg" is a picture with no stem: Path gives it no
    suffix, so the name itself is the extension. ".DS_Store" comes out as ".ds_store"."""
    path = Path(name or "")
    if not path.suffix and path.name.startswith(".") and path.name.count(".") == 1:
        return path.name.casefold()
    return path.suffix.casefold()


def normalize_file_decisions(config: dict[str, Any]) -> dict[str, Any]:
    """Fold unified `file_decisions` entries into the per-purpose config fields.

    Supports writing file-level decisions in one place (`file_decisions: {item_id: ...}`) while
    keeping existing fields (`d_keep`, `d_drop`, `excluded_items`, `ask_client`, `drawing_items`,
    `not_drawing_items`) working for active projects like P-010.
    """
    unified = config.get("file_decisions")
    if not isinstance(unified, dict) or not unified:
        return config
    d_keep = list(config.get("d_keep") or [])
    d_drop = list(config.get("d_drop") or [])
    excluded = dict(config.get("excluded_items") or {}) if isinstance(config.get("excluded_items"), dict) else {
        i: "excluded" for i in (config.get("excluded_items") or [])}
    ask_client = dict(config.get("ask_client") or {})
    drawing = list(config.get("drawing_items") or [])
    not_drawing = list(config.get("not_drawing_items") or [])
    for item_id, spec in unified.items():
        decision = spec.get("decision", "") if isinstance(spec, dict) else str(spec).strip()
        reason = spec.get("reason", "file_decisions") if isinstance(spec, dict) else "file_decisions"
        if decision.startswith("ask_client:"):
            reason = decision.split(":", 1)[1].strip() or reason
            decision = "ask_client"
        if decision == "keep":
            if item_id not in d_keep:
                d_keep.append(item_id)
        elif decision == "drop":
            if item_id not in d_drop:
                d_drop.append(item_id)
        elif decision == "exclude":
            excluded[item_id] = reason
        elif decision == "ask_client":
            ask_client[item_id] = reason
        elif decision == "drawing":
            if item_id not in drawing:
                drawing.append(item_id)
        elif decision == "not_drawing":
            if item_id not in not_drawing:
                not_drawing.append(item_id)
    if d_keep:
        config["d_keep"] = d_keep
    if d_drop:
        config["d_drop"] = d_drop
    if excluded:
        config["excluded_items"] = excluded
    if ask_client:
        config["ask_client"] = ask_client
    if drawing:
        config["drawing_items"] = drawing
    if not_drawing:
        config["not_drawing_items"] = not_drawing
    return config


def _extract_root_domain(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").strip().lower().removeprefix("www.")
    return host if "." in host else ""


def _derive_own_identity(config: dict[str, Any]) -> None:
    """Ensure company name and configured website domains are always present in own_terms/own_domains."""
    company = (config.get("company") or "").strip()
    if company:
        existing_terms = {str(t).strip().casefold() for t in config["own_terms"] if str(t).strip()}
        if company.casefold() not in existing_terms:
            config["own_terms"].append(company)
    urls: list[str] = []
    if isinstance(config.get("website"), str) and config["website"].strip():
        urls.append(config["website"])
    for entry in config.get("websites") or []:
        if isinstance(entry, dict) and isinstance(entry.get("url"), str) and entry["url"].strip():
            urls.append(entry["url"])
        elif isinstance(entry, str) and entry.strip():
            urls.append(entry)
    existing_domains = {str(d).strip().casefold().removeprefix("www.") for d in config["own_domains"] if str(d).strip()}
    for url in urls:
        host = _extract_root_domain(url)
        if host and host not in existing_domains:
            config["own_domains"].append(host)
            existing_domains.add(host)


def load_config(path: Path | None) -> dict[str, Any]:
    config = load_json(path) if path else {}
    if not isinstance(config, dict):
        raise ValueError("kb-config.json must contain a JSON object")
    for key in ("own_terms", "own_domains", "own_contacts", "deny_terms"):
        config.setdefault(key, [])
    config.setdefault("header_map", {})
    config.setdefault("vocabularies", [])
    config.setdefault("client_answers", {})
    config.setdefault("company", "")
    config.setdefault("drive_mappings", {})
    _derive_own_identity(config)
    return normalize_file_decisions(config)


D_WATCH_PATTERN = re.compile(
    r"(?i)buy one|free gift|discount|(?<![上下极])限时|特价|促销|买一送一|优惠|"
    r"price is valid|valid for \d+ days|有效期|warranty for free|免费保修|"
    r"内部|备注|仅供参考|参考款|参考供应商|草稿|draft|待确认|"
    r"客户名单|合作客户|our (?:clients|customers|partners)|cooperat\w+ with|such as:"
)
SHARED_INDUSTRY_KB_RE = re.compile(r"行业知识库|行业通用知识库")


def is_shared_industry_kb(name: str = "", screen_reason: str = "") -> bool:
    return screen_reason == "shared_industry_kb" or bool(SHARED_INDUSTRY_KB_RE.search(name or ""))


def _compile_guard_terms_regex(terms: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in terms:
        term = str(raw or "").strip()
        if len(term) < 2:
            continue
        esc = re.escape(term)
        if term[0].isascii() and term[0].isalnum():
            esc = rf"(?<![A-Za-z0-9]){esc}"
        if term[-1].isascii() and term[-1].isalnum():
            esc = rf"{esc}(?![A-Za-z0-9])"
        compiled.append((term, re.compile(esc, re.I)))
    return compiled


def d_content_hits(blocks: list[dict[str, Any]], guard_terms: dict[str, Any] | None = None) -> list[str]:
    """Scan visible blocks of an internally kept D-class doc for risky passages (brands, promos, notes)."""
    hits: list[str] = []
    term_patterns: list[tuple[str, re.Pattern[str]]] = []
    if isinstance(guard_terms, dict):
        raw_terms = list(guard_terms.get("hard") or []) + list(guard_terms.get("soft") or []) + list(guard_terms.get("brands") or [])
        term_patterns = _compile_guard_terms_regex(raw_terms)
    for block in blocks:
        if block.get("status") not in {"kept", "flagged", "pending_client"}:
            continue
        text = str(block.get("text") or "")
        for m in D_WATCH_PATTERN.finditer(text):
            hits.append(f"可疑词：{m.group(0)}")
            if len(hits) >= 12:
                return hits
        for flag in block.get("flags") or []:
            ftype = flag.get("type")
            if ftype in {"unverified_name", "brand_hidden", "reference_draft"}:
                hits.append(f"标记：{ftype}")
                if len(hits) >= 12:
                    return hits
        for term, pat in term_patterns:
            if pat.search(text):
                hits.append(f"品牌/词表：{term}")
                if len(hits) >= 12:
                    return hits
    return hits


def unapproved_d(
    routes: dict[str, Any],
    decisions: dict[str, Any],
    *,
    blocks_by_item: dict[str, list[dict[str, Any]]] | None = None,
    guard_terms: dict[str, Any] | None = None,
    build: Path | None = None,
) -> list[str]:
    """D files routed into the KB that still require review before becoming 有效.

    - resolved_by_answer (client explicitly approved) -> directly 有效
    - shared industry KB (行业知识库) -> directly 有效 (with industry-background usage scope)
    - kept_internally -> scan content with WATCH + guard brand terms; zero hits -> 有效, hits -> 待审
    """
    approved = set(decisions.get("approve_docs", []))
    loaded_blocks = blocks_by_item
    loaded_terms = guard_terms
    if loaded_blocks is None and build is not None:
        docs_path = build / "docs.jsonl"
        blocks_path = build / "blocks.jsonl"
        if docs_path.is_file() and blocks_path.is_file():
            doc_to_item = {d["doc_id"]: d["item_id"] for d in load_jsonl(docs_path) if d.get("doc_id") and d.get("item_id")}
            by_item: dict[str, list[dict[str, Any]]] = {}
            for blk in load_jsonl(blocks_path):
                iid = doc_to_item.get(blk.get("doc_id", ""))
                if iid:
                    by_item.setdefault(iid, []).append(blk)
            loaded_blocks = by_item
        if loaded_terms is None and (build / "guard-terms.json").is_file():
            loaded_terms = load_json(build / "guard-terms.json")

    pending: list[str] = []
    for item_id, r in routes.items():
        if r.get("decision") != "D" or r.get("route") != "kb":
            continue
        if item_id in approved or f"DOC-{(r.get('source_hash') or '')[:10]}" in approved:
            continue
        reason = r.get("reason") or ""
        if reason == "resolved_by_answer":
            continue
        disp = str(r.get("display_name") or r.get("path") or "")
        if is_shared_industry_kb(disp, str(r.get("screen_reason") or "")):
            continue
        if reason == "kept_internally":
            if loaded_blocks is not None:
                doc_blocks = loaded_blocks.get(item_id)
                if doc_blocks is not None and not d_content_hits(doc_blocks, loaded_terms):
                    continue  # Clean scan: zero hits -> directly 有效
        pending.append(item_id)
    return sorted(pending)


EXCEL_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean_text(text: str) -> str:
    """Decode Office's _xHHHH_ escapes and drop control characters."""
    return CONTROL.sub("", EXCEL_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text))


def load_units(text_dirs: list[Path], item_id: str) -> list[dict[str, str]]:
    """Read extracted text, later directories replacing earlier ones per locator.

    OCR output uses the same file format, so it fills pages the text layer missed. A Reducto record
    marked "primary" (Reducto was chosen for this file) goes on top of everything else: its nonempty
    pages replace MinerU's, which otherwise come later and win.
    """
    merged: dict[str, dict[str, str]] = {}
    on_top: list[dict[str, Any]] = []
    for directory in text_dirs:
        path = directory / f"{item_id}.json"
        if path.is_file():
            record = load_json(path)
            if directory.name == "reducto-units" and record.get("primary"):
                on_top = [u for u in record.get("units", []) if (u.get("text") or "").strip()]
            for unit in record.get("units", []):
                merged[unit["locator"]] = {**unit, "text": clean_text(unit["text"])}
    for unit in on_top:
        merged[unit["locator"]] = {**unit, "text": clean_text(unit["text"])}
    return list(merged.values())


def unit_dirs(build: Path, text_dirs: Iterable[Path] = (), ocr_dir: Path | None = None) -> list[Path]:
    """Canonical directory order for loading page/document units across all pipeline scripts."""
    dirs = [Path(d) for d in text_dirs]
    reducto = build / "reducto-units"
    mineru = Path(ocr_dir) if ocr_dir else (build / "mineru-units")
    for folder in (reducto, mineru):
        if folder not in dirs:
            dirs.append(folder)
    return dirs


def is_platform_page_unit(unit: dict[str, Any]) -> bool:
    """True when a unit is a non-empty full-page OCR reading from MinerU or Reducto (not AI)."""
    return (
        bool(re.fullmatch(r"(?:page|slide) \d+ ocr", unit.get("locator", "")))
        and unit.get("engine") in {None, "", "mineru", "reducto"}
        and bool((unit.get("text") or "").strip())
    )


def mineru_page_units(build: Path, item_id: str) -> dict[int, str]:
    """Page number -> MinerU's own full-page OCR text for an item (excluding AI-read or check units)."""
    path = build / "mineru-units" / f"{item_id}.json"
    units = load_json(path).get("units", []) if path.is_file() else []
    result: dict[int, str] = {}
    for unit in units:
        match = re.fullmatch(r"(?:page|slide) (\d+) ocr", unit.get("locator", ""))
        if match and unit.get("engine") not in {"ai"} and not unit.get("checked") and (unit.get("text") or "").strip():
            result[int(match.group(1))] = unit["text"]
    return result


def preferred_page_units(units: list[dict[str, str]]) -> list[dict[str, str]]:
    """Use nonempty platform page readings instead of the same page's native text."""
    pages = {
        unit["locator"].removesuffix(" ocr")
        for unit in units
        if is_platform_page_unit(unit)
    }
    return [unit for unit in units
            if re.sub(r" (?:col|table) \d+$", "", unit["locator"]) not in pages]


def is_drawing_dimension_line(text: str) -> bool:
    """Recognize standalone engineering callouts without suppressing prose or table rows."""
    line = normalize_space(text)
    # A parameter table stays a table, even when printed beside a drawing.
    if not line or line.startswith("|") or re.search(r"<\s*(?:table|tr|td|th)\b", line, re.I):
        return False
    line = re.sub(r"</?(?:b|strong|span)(?:\s[^>]*)?>", "", line, flags=re.I).strip()
    if re.fullmatch(r"(?i)[-*•]?\s*(?:D[12]?|N-Th|d)(?:\s*[-–:]\s*|\s+)(?:Flange outer diameter|Bolt circle diameter|"
                    r"Diameter of sealing surface|Bolt size|Bolt hole diameter)", line):
        return True
    line = re.sub(r"^#{1,6}\s+", "", line)
    if re.fullmatch(r"(?i)(?:[ΦφØ⌀]?[ABCDHLMNRSTWXZ]\d?|n\s*[-−]\s*[ΦφØ⌀]?[A-Z]?|"
                    r"[□ΦφØ⌀]?b\s*[×x*]\s*b|[ΦφØ⌀][A-Z]?|N-Th|BXB|n-b|n-d)", line):
        return True
    if re.fullmatch(r"(?i)[●○⚫⚪+]?\s*(?:Blind hole thread|Through hole|Drilling through)", line):
        return True
    if not re.search(r"\d", line):
        return False
    labels = re.compile(r"(?i)\b(?:DN|PN|VESA|PCD|BCD|OD|ID)(?=\s*[\d≤≥<>=:(（])|"
                        r"\b(?:DN|VESA|PCD|BCD|OD|ID|mm|cm|inch|in|deg|kg|lb)\b|"
                        r"[ΦØ⌀]\s*(?:D|L|W|H|R|M)(?=\s*[=<>≤≥±]?\s*\d)|"
                        r"(?<!\w)(?:L|W|H|R|M|D)(?=\s*[=<>≤≥±]?\s*\d)|[ΦØ⌀]")
    remainder = labels.sub("", line)
    if re.fullmatch(r"[\d\s.,+\-–−±~≤≥<>=:：/×xX*()'\"′″°%寸米厘纳]+", remainder):
        return True
    return False


def suppress_drawing_dimensions(units: list[dict[str, str]]) -> list[dict[str, str]]:
    """Exclude dimension callouts only on pages explicitly reviewed as dimension drawings."""
    pages = {unit["locator"].removesuffix(" drawing"): unit
             for unit in units if unit.get("dimension_drawing")}
    if not pages:
        return units
    result = []
    for unit in units:
        locator = unit["locator"]
        # Word documents carry their pictures as "image N"; a drawing there is filtered the same way.
        page = re.match(r"^((?:page|slide|image) \d+)(?: |$)", locator)
        if unit.get("dimension_drawing") or page is None or page.group(1) not in pages:
            result.append(unit)
            continue
        # The drawing is an image asset; its model-generated description must not
        # reintroduce hole counts, dimensions or inferred geometry into prose.
        if unit.get("figure_description"):
            drawing = pages[page.group(1)]
            index = int(locator.rsplit(" ", 1)[-1])
            selected = drawing.get("drawing_figure_indexes")
            if selected is None or index in selected:
                continue
            result.append(unit)
            continue
        # Human full-page supplements are independent evidence, not OCR drafts.
        if unit.get("reviewed_supplement") or unit.get("engine") == "reviewed":
            result.append(unit)
            continue
        original_lines = unit["text"].splitlines()
        page_number = page.group(1).rsplit(" ", 1)[-1]
        lines = [line for index, line in enumerate(original_lines)
                 if (index >= len(original_lines) - 3 and line.strip() == page_number)
                 or not is_drawing_dimension_line(line)]
        if lines:
            result.append({**unit, "text": "\n".join(lines), "drawing_filtered": True})
    return result


def reducto_figure_units(build: Path, item_id: str, source_name: str) -> list[dict[str, Any]]:
    """Keep page-linked model descriptions separate from transcribed source words."""
    path = build / "reducto-units" / f"{item_id}.json"
    if not path.is_file():
        return []
    unit = "slide" if file_extension(source_name) in {".ppt", ".pptx"} else "page"
    result = []
    for page, figures in load_json(path).get("figures", {}).items():
        seen: set[str] = set()
        for index, text in enumerate(figures):
            text = clean_text(text).strip()
            if not text or text in seen:
                continue
            seen.add(text)
            result.append({"locator": f"{unit} {page} figure {index + 1}", "text": text,
                           "engine": "reducto", "figure_description": True,
                           "figure_source_locator": f'figures["{page}"][{index}]'})
    return result


def yaml_scalar(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(yaml_scalar(entry) for entry in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def frontmatter(fields: dict[str, Any]) -> str:
    lines = ["---"]
    lines.extend(f"{key}: {yaml_scalar(value)}" for key, value in fields.items())
    lines.append("---")
    return "\n".join(lines)


def parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 4)
    if end < 0:
        return {}
    fields = {}
    for line in text[4:end].splitlines():
        if ": " in line:
            key, value = line.split(": ", 1)
            fields[key] = value.strip().strip('"')
    return fields


TITLE_CATEGORY_PREFIX = re.compile(r"^(?:产品资料|产品画册|规格书|说明书|参数表|图纸|产品|报价单)-")
GENERIC_MODEL_STEMS = {"目录", "画册", "产品资料", "说明书", "规格书", "参数表", "图纸", "产品"}


def infer_model_from_title(title: str) -> str:
    """Fallback product/model label from a single-product document title when a drawing lacks one."""
    stem = TITLE_CATEGORY_PREFIX.sub("", (title or "").strip()).strip()
    if not stem or stem in GENERIC_MODEL_STEMS:
        return ""
    if re.search(r"[A-Za-z0-9]{2,}|\d+\s*寸", stem):
        return stem
    return ""


def path_uri(path: Path | str, drive_mappings: dict[str, str] | None = None) -> str:
    """Build a file URI that Windows Obsidian can open for both local drives and UNC shares."""
    resolved = canonical_path(path, drive_mappings=drive_mappings)
    text = str(resolved)
    if text.startswith("\\\\") or text.startswith("//") or _DRIVE_PREFIX_RE.match(text):
        uri = PureWindowsPath(text).as_uri()
    else:
        uri = resolved.resolve().as_uri()
    # Python turns \\server\share into file://server/share; Windows Obsidian strips file:///
    # and collapses extra forward slashes, so UNC shares need file:///%5C%5Cserver/share.
    if uri.startswith("file://") and not uri.startswith("file:///"):
        return "file:///%5C%5C" + uri[len("file://"):]
    return uri
