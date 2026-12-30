#!/usr/bin/env python3
"""Light screening of a client's source folders, where they are: nothing is copied.

scan     list every file into 初筛清单.csv, sort out what rules can tell (system, temp,
         program, empty files, orders and quotes by name, archives) and mark the rest A.
brief    a short view of the list for the agent: folders, documents, what rules excluded.
sniff    the first page or first lines of the files the agent names, nothing else.
apply    write the agent's decisions back into the CSV, keeping a record of each line.
check    whether the record still matches the files: {"verified": bool, "problems": [...]}.
summary  rewrite 初筛说明.md from the CSV.

The source folders are only read. Archives that hold documents are unpacked into the
record folder (解压\\<item_id>\\), never next to the archive.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from collections import Counter
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from kb_common import (RESOURCE_LABELS, SCREEN_COLUMNS, SCREEN_CSV, SCREEN_SETTINGS, SCREEN_UNPACKED, MANIFEST_NAME,
                       TRIAGE_NAME, canonical_path, load_config, load_json, long_path, path_uri, read_screen_rows, run_lock)
from routing import AUDIO_FILES, DESIGN_FILES, PICTURE_FILES, VIDEO_FILES


RULES_FILE = Path(__file__).resolve().parents[1] / "assets" / "screen-rules.json"
AUDIT = "审计记录"
SUMMARY = "初筛说明.md"
ARCHIVES_FILE = f"{AUDIT}/archives.json"
HASH_CACHE = f"{AUDIT}/.hash-cache.json"
DECISIONS_LOG = f"{AUDIT}/初筛判断.jsonl"
ASK_CLIENT = f"{AUDIT}/ask_client.json"
LEGACY_FILE = f"{AUDIT}/legacy.json"
EMBEDDED_AUDIT = f"{AUDIT}/embedded_audit.json"
EMBEDDED_OVERRIDES = f"{AUDIT}/embedded_overrides.json"
SCHEMA = "screen-record.v1"
ARCHIVE_FILES = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz"}
DOCUMENT_FILES = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".markdown", ".csv", ".tsv",
                  ".json", ".jsonl", ".yaml", ".yml", ".xml", ".rtf", ".wps", ".et", ".dps", ".odt", ".ods", ".odp"}
DECISIONS = {"A", "D", "E"}
KINDS = {"document", "image", "video", "audio", "archive", "other"}
DECIDERS = {"rule", "agent", "human"}
JUDGMENT = ("decision", "resource_type", "needs_ocr", "reason_code", "reason_note", "decided_by")
UTF8_FLAG = 0x800
MAX_MEMBERS = 20000
MAX_RATIO = 200
RATIO_MIN_BYTES = 1024 * 1024
UNC = re.compile(r"^\\\\[^\\?.][^\\]*\\[^\\]+")
DRIVE = re.compile(r"^[A-Za-z]:")
KIND_LABELS = {"document": "文档", "image": "图片", "video": "视频", "audio": "音频", "archive": "压缩包", "other": "其他"}
REASON_LABELS = {
    "default": "默认纳入", "media_archive": "纯素材压缩包（不解压）", "archive_member": "压缩包里的文件",
    "system_file": "系统文件", "temp_file": "临时文件", "empty_file": "空文件", "program_file": "程序文件",
    "program_archive": "程序/开发包压缩包", "empty_archive": "空压缩包", "archive_already_extracted": "压缩包已有解压版本",
    "duplicate_archive": "重复的压缩包", "duplicate_in_source": "与原始资料里的文件相同", "unpacked_archive": "已解压的压缩包本体",
    "source_missing": "原文件已不在", "competitor": "竞品资料", "seo_ops": "SEO 运营资料", "internal_ops": "内部运营资料",
    "order_finance": "订单/发票/合同/付款", "quotation": "报价单/价格表", "encrypted_archive": "加密压缩包",
    "shipping_logistics": "物流/订舱/报关/装箱单据", "rfq_quote": "询价/核价/费用单据",
    "batch_qc_or_ops": "单批次质检/MTC/供应商问卷", "packaging_supplier_report": "包材/环保化学检测报告或包材TDS",
    "order_finance_strict": "订单/发票/付款/财务单据",
    "duplicate_variant": "同名重复副本",
    "drawing": "工程图纸/尺寸图", "spec_catalog_guide": "规格书/样册/手册/指南", "standard_cert": "行业标准/明确资质证书",
    "unclear_filename": "文件名看不出用途（待读首页分流）",
    "corrupt_archive": "压缩包损坏或超过解压上限", "nested_archive": "压缩包里的压缩包", "unsupported_archive": "本机解不开的压缩包",
    "embedded_package_archive": "打包的旧初筛包（已自动识别并入）",
    "email_file": "邮件文件（改用 prepare 处理）", "unreadable": "读不了", "ambiguous": "拿不准", "quotation_spec_only": "规格只在报价单里",
    "suspect_quotation": "待复核（文件名含报价词）", "suspect_order_finance": "待复核（文件名含订单/财务词）",
    "suspect_competitor": "待复核（文件名含竞品词）", "suspect_seo_ops": "待复核（文件名含 SEO/运营词）",
    "suspect_internal_ops": "待复核（文件名含内部运营词）", "suspect_source_origin": "待复核（疑似网页转载或系统下载）",
    "suspect_empty_content": "待复核（疑似空壳或占位文档）",
    "external_article": "疑似竞对文章或行业科普", "unsigned_draft": "未署名宣传草稿", "unverified_source": "来源或归属不确定",
    "placeholder": "空壳/占位文档", "reviewed": "已复核确认",
    "shared_industry_kb": "我方内部共用行业知识库（背景参考，免问客户）",
}
SUSPECT_PATTERN_LABELS = {
    "url_plus_title": "网页转存式+号标题",
    "system_download_domain": "外部系统/域名下载命名",
    "english_article_title": "英文长标题文章",
}
AUTO_CUS_REASON_CODES = {
    "external_article", "unsigned_draft", "unverified_source", "ambiguous",
    "suspect_source_origin", "competitor_or_industry",
}


# ---------------------------------------------------------------- files and paths

def write_atomic(path: Path, data: str | bytes, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    with open(long_path(partial), "wb") as handle:
        handle.write(data if isinstance(data, bytes) else data.encode(encoding))
    os.replace(long_path(partial), long_path(path))


def write_json_atomic(path: Path, value: Any) -> None:
    write_atomic(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path, default: Any) -> Any:
    return load_json(path) if path.is_file() else default


def write_rows(record: Path, rows: list[dict[str, str]]) -> None:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow([header for header, _ in SCREEN_COLUMNS])
    writer.writerows([[str(row.get(key, "") or "") for _, key in SCREEN_COLUMNS] for row in rows])
    write_atomic(record / SCREEN_CSV, buffer.getvalue(), "utf-8-sig")


def load_rules() -> dict[str, Any]:
    rules = load_json(RULES_FILE)
    rules["_keywords"] = {code: re.compile(pattern, re.I) for code, pattern in rules["keywords"].items() if pattern}
    rules["_deterministic_exclude"] = {
        code: re.compile(pattern, re.I)
        for code, pattern in (rules.get("deterministic_exclude") or {}).items()
        if pattern
    }
    rules["_deterministic_keep"] = {
        code: re.compile(pattern, re.I)
        for code, pattern in (rules.get("deterministic_keep") or {}).items()
        if pattern
    }
    unclear_pat = rules.get("unclear_filename_pattern") or ""
    rules["_unclear_filename"] = re.compile(unclear_pat, re.I) if unclear_pat else None
    rules["_suspect_patterns"] = {
        code: re.compile(pattern, re.I)
        for code, pattern in (rules.get("suspect_filename_patterns") or {}).items()
        if pattern
    }
    auto_ocr_pat = rules.get("auto_ocr_image_hints") or ""
    rules["_auto_ocr_image_hints"] = re.compile(auto_ocr_pat, re.I) if auto_ocr_pat else None
    ocr_pat = rules.get("ocr_image_hints") or ""
    rules["_ocr_image_hints"] = re.compile(ocr_pat, re.I) if ocr_pat else None
    ind_pat = rules.get("shared_industry_kb") or ""
    rules["_shared_industry_kb"] = re.compile(ind_pat, re.I) if ind_pat else None
    rules["_resource"] = {code: re.compile(pattern, re.I) for code, pattern in rules["resource"].items()}
    rules["_program_archive"] = re.compile(rules["program_archive"], re.I)
    return rules


def is_unc(text: str) -> bool:
    return bool(UNC.match(str(text)))


def drive_type(path: str) -> int:
    """GetDriveTypeW: 1 no such drive, 2 removable, 3 fixed, 4 network, 5 CD, 6 RAM disk."""
    if os.name != "nt":
        return 3
    import ctypes
    return int(ctypes.windll.kernel32.GetDriveTypeW(path[:2] + "\\"))


class PathProblem(Exception):
    pass


def shared_path(raw: str, mappings: dict[str, str] | None, warnings: list[str], what: str) -> Path:
    """The path every computer writes: UNC for a share, whatever letter this computer maps it to."""
    path = canonical_path(raw, mappings)
    text = str(path)
    if is_unc(text):
        return path
    if DRIVE.match(text):
        kind = drive_type(text)
        if kind == 4:
            raise PathProblem(f"{what} {raw} 在映射盘上，但换不出共享盘原路径（UNC）。"
                              f"请在 kb-config.json 的 drive_mappings 里登记对照，比如 {{\"{text[:2]}\": \"\\\\\\\\服务器\\\\共享名\"}}，"
                              "或者直接用 \\\\服务器\\共享名\\... 的路径。")
        if kind == 1:
            raise PathProblem(f"{what} {raw} 的盘符不存在。")
    warnings.append(f"{what} {text} 是本机路径，别的电脑打不开；放到共享盘上更好。")
    return path


def inside(child: Path, parent: Path) -> bool:
    a = os.path.normcase(os.path.normpath(str(child))).rstrip("\\/")
    b = os.path.normcase(os.path.normpath(str(parent))).rstrip("\\/")
    return a == b or a.startswith(b + os.sep)


def hash_file(path: Path) -> tuple[str, int]:
    digest, crc = hashlib.sha256(), 0
    with open(long_path(path), "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
            crc = zlib.crc32(block, crc)
    return digest.hexdigest(), crc & 0xFFFFFFFF


class HashCache:
    """(folder, relative path, size, mtime_ns) -> sha256 and CRC32, so a rescan reads only changed files."""

    def __init__(self, record: Path) -> None:
        self.path = record / HASH_CACHE
        self.entries: dict[str, list[Any]] = read_json(self.path, {})
        self.used: set[str] = set()

    def get(self, root: Path, relpath: str, size: int, mtime_ns: int) -> tuple[str, int]:
        key = f"{root}|{relpath}"
        self.used.add(key)
        entry = self.entries.get(key)
        if entry and entry[0] == size and entry[1] == mtime_ns:
            return entry[2], entry[3]
        sha, crc = hash_file(root / relpath)
        self.entries[key] = [size, mtime_ns, sha, crc]
        return sha, crc

    def save(self) -> None:
        write_json_atomic(self.path, {k: v for k, v in sorted(self.entries.items()) if k in self.used})


def skipped_link(path: str) -> bool:
    try:
        return os.path.islink(path) or (hasattr(os.path, "isjunction") and os.path.isjunction(path))
    except OSError:
        return True


def _is_legacy_package_dir(path: str) -> bool:
    return os.path.isfile(os.path.join(path, *MANIFEST_NAME.split("/")))


def _is_screen_record_dir(path: str) -> bool:
    return os.path.isfile(os.path.join(path, SCREEN_CSV)) and os.path.isfile(os.path.join(path, SCREEN_SETTINGS))


def _is_vault_dir(path: str, name: str) -> bool:
    if name == ".obsidian":
        return True
    return os.path.isfile(os.path.join(path, "05_数据与审核", "70_构建状态", "kb-config.json"))


def _walk_root(root: Path) -> str:
    """Always use Windows extended-length prefix for os.walk so deep nested children (>260 chars) never fail."""
    text = os.path.abspath(str(root))
    if os.name == "nt" and not text.startswith("\\\\?\\"):
        if text.startswith("\\\\"):
            return "\\\\?\\UNC\\" + text[2:]
        return "\\\\?\\" + text
    return text


def scan_tree(root: Path) -> tuple[list[tuple[str, int, int]], list[Path], list[tuple[str, str]]]:
    """Walk root without descending into embedded legacy packages, screen records, or Obsidian vaults.

    Returns (files, embedded_packages, skipped_special_dirs).
    """
    base = _walk_root(root)
    if not os.path.isdir(base):
        raise PathProblem(f"根目录不存在或打不开：{root}")
    found: list[tuple[str, int, int]] = []
    embedded: list[Path] = []
    skipped_dirs: list[tuple[str, str]] = []
    for current, dirs, files in os.walk(base):
        keep_dirs = []
        for d in sorted(dirs):
            full = os.path.join(current, d)
            if skipped_link(full):
                continue
            rel_dir = Path(os.path.relpath(full, base)).as_posix()
            if _is_legacy_package_dir(full):
                embedded.append(root / rel_dir)
                continue
            if _is_screen_record_dir(full):
                skipped_dirs.append((rel_dir, "已有初筛记录目录"))
                continue
            if _is_vault_dir(full, d):
                skipped_dirs.append((rel_dir, "已有知识库目录"))
                continue
            keep_dirs.append(d)
        dirs[:] = keep_dirs
        for name in sorted(files):
            full = os.path.join(current, name)
            if skipped_link(full):
                continue
            stat = os.stat(full)
            found.append((Path(os.path.relpath(full, base)).as_posix(), stat.st_size, stat.st_mtime_ns))
    return found, embedded, skipped_dirs


def walk(root: Path) -> list[tuple[str, int, int]]:
    """(relative path with /, size, mtime_ns) of every file, not following links or junctions."""
    return scan_tree(root)[0]


def extension(name: str) -> str:
    return Path(name).suffix.casefold()


def asset_kind(name: str) -> str:
    ext = extension(name)
    if ext in PICTURE_FILES | DESIGN_FILES:
        return "image"
    if ext in VIDEO_FILES:
        return "video"
    if ext in AUDIO_FILES:
        return "audio"
    if ext in ARCHIVE_FILES:
        return "archive"
    if ext in DOCUMENT_FILES:
        return "document"
    return "other"


def new_id(prefix: str, text: str) -> str:
    return f"{prefix}-{hashlib.sha256(text.casefold().encode('utf-8')).hexdigest()[:16]}"


# ---------------------------------------------------------------- rules

def rule_decision(relpath: str, size: int, rules: dict[str, Any]) -> tuple[str, str, str]:
    """(decision, reason_code, note) by name, folder and size; archives are decided apart.

    Only deterministic junk (system/temp/empty/program) is auto-excluded (E) with a non-empty note.
    Business keywords and suspicious web/system download filenames are flagged as D / suspect_* for
    mandatory content review by the Agent instead of direct E exclusion.
    """
    parts = relpath.split("/")
    name = parts[-1]
    lowered, ext = name.casefold(), extension(name)
    if any(part.casefold() in rules["program_dirs"] for part in parts[:-1]):
        return "E", "program_file", "位于程序目录内"
    if lowered in rules["system_files"] or lowered.startswith(tuple(rules["system_prefixes"])):
        return "E", "system_file", "系统隐藏或缩略图文件"
    if ext in rules["temp_extensions"]:
        return "E", "temp_file", f"临时/备份文件（{ext}）"
    if size == 0:
        return "E", "empty_file", "空文件（0 字节）"
    if ext in rules["program_extensions"]:
        return "E", "program_file", f"程序/脚本或二进制文件（{ext}）"
    if ext in rules["email_extensions"]:
        return "D", "email_file", "邮件资料请用 prepare-seo-knowledge-materials 处理"
    kind = asset_kind(name)
    if kind == "document" and rules.get("_shared_industry_kb") and rules["_shared_industry_kb"].search(name):
        return "A", "shared_industry_kb", "我方内部整理的共用行业知识库：仅作行业背景与术语参考，不代表客户自身能力，严禁转 CUS 问客户"
    for code, pattern in (rules.get("_deterministic_exclude") or {}).items():
        hit = pattern.search(name)
        if hit:
            return "E", code, f"文件名命中排除规则（{REASON_LABELS.get(code, code)}：{hit.group(0)}）"
    for code, pattern in rules["_keywords"].items():
        hit = pattern.search(name)
        if hit:
            return "D", f"suspect_{code}", f"文件名含“{hit.group(0)}”，需读内容复核"
    if kind == "document":
        stem = Path(name).stem
        for code, pattern in (rules.get("_suspect_patterns") or {}).items():
            if pattern.search(stem) or pattern.search(name):
                label = SUSPECT_PATTERN_LABELS.get(code, code)
                return "D", "suspect_source_origin", f"文件名命中{label}特征，需读内容核实来源归属"
        for code, pattern in (rules.get("_deterministic_keep") or {}).items():
            hit = pattern.search(name)
            if hit:
                return "A", code, f"文件名命中保留规则（{REASON_LABELS.get(code, code)}：{hit.group(0)}）"
        return "A", "default", "客户授权常规文档"
    if kind in {"image", "video", "audio"}:
        return "A", "default", "客户授权常规素材"
    return "A", "default", "客户授权常规文件"


def resource_type(relpath: str, kind: str, rules: dict[str, Any]) -> str:
    folder, name = relpath.rpartition("/")[0], relpath.rpartition("/")[2]
    if "company" in rules["_resource"] and (
        rules["_resource"]["company"].search(name) or rules["_resource"]["company"].search(folder)
    ):
        return "company"
    if rules["_resource"]["marketing"].search(name) or rules["_resource"]["marketing"].search(folder) \
            or extension(name) in {".ppt", ".pptx"}:
        return "marketing"
    if rules["_resource"]["business_scenario"].search(folder):
        return "business_scenario"
    return "product" if kind in {"document", "image", "video", "audio"} else "unknown"


# ---------------------------------------------------------------- archives

def member_name(info: zipfile.ZipInfo) -> str:
    """ZIPs made on Chinese Windows store names in GBK without saying so."""
    name = info.filename
    if not info.flag_bits & UTF8_FLAG:
        try:
            name = name.encode("cp437").decode("gbk")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name.replace("\\", "/")


def safe_parts(name: str) -> list[str] | None:
    """The member's path as folder names, or None when it would leave the folder."""
    path = PurePosixPath(name)
    parts = [part for part in path.parts if part not in {"", "."}]
    if path.is_absolute() or not parts or ".." in parts or ":" in parts[0]:
        return None
    return parts


def seven_zip() -> str | None:
    found = shutil.which("7z") or shutil.which("7z.exe")
    for candidate in (found, r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe"):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


class Listing:
    def __init__(self) -> None:
        self.members: list[dict[str, Any]] = []   # relpath, size, crc, compressed
        self.unsafe: list[str] = []
        self.links: list[str] = []
        self.encrypted = False


def valid_member(relpath: str, rules: dict[str, Any]) -> bool:
    parts = relpath.split("/")
    if parts[0] == "__MACOSX":
        return False
    name = parts[-1].casefold()
    return not (name in rules["system_files"] or name.startswith(tuple(rules["system_prefixes"])))


def list_zip(path: Path, rules: dict[str, Any]) -> Listing:
    listing = Listing()
    with zipfile.ZipFile(long_path(path)) as handle:
        for info in handle.infolist():
            if info.is_dir():
                continue
            name = member_name(info)
            parts = safe_parts(name)
            if parts is None:
                listing.unsafe.append(name)
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                listing.links.append(name)
                continue
            relpath = "/".join(parts)
            if not valid_member(relpath, rules):
                continue
            listing.encrypted |= bool(info.flag_bits & 0x1)
            listing.members.append({"relpath": relpath, "size": info.file_size, "crc": info.CRC,
                                    "compressed": info.compress_size, "name": info.filename})
    return listing


def list_with_tool(path: Path, tool: str, rules: dict[str, Any]) -> Listing:
    result = subprocess.run([tool, "l", "-slt", str(path)], capture_output=True, stdin=subprocess.DEVNULL, timeout=600)
    if result.returncode != 0:
        raise zipfile.BadZipFile(f"7z 读不了：{result.returncode}")
    listing = Listing()
    text = result.stdout.decode("utf-8", "replace")
    body = text.split("----------", 1)[1] if "----------" in text else ""
    for block in re.split(r"\r?\n\r?\n", body):
        fields = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
        if "Path" not in fields or fields.get("Folder") == "+" or "D" in fields.get("Attributes", "")[:1]:
            continue
        name = fields["Path"].replace("\\", "/")
        parts = safe_parts(name)
        if parts is None:
            listing.unsafe.append(name)
            continue
        if fields.get("Symbolic Link") or fields.get("Link"):
            listing.links.append(name)
            continue
        relpath = "/".join(parts)
        if not valid_member(relpath, rules):
            continue
        listing.encrypted |= fields.get("Encrypted") == "+"
        crc = fields.get("CRC") or ""
        listing.members.append({"relpath": relpath, "size": int(fields.get("Size") or 0),
                                "crc": int(crc, 16) if crc else None, "compressed": int(fields.get("Packed Size") or 0),
                                "name": fields["Path"]})
    return listing


class TooBig(Exception):
    pass


def place(stream: Any, destination: Path, budget: dict[str, int]) -> tuple[str, int]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.makedirs(long_path(destination.parent), exist_ok=True)
    partial = destination.with_name(destination.name + ".partial")
    digest, size = hashlib.sha256(), 0
    with open(long_path(partial), "wb") as handle:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(block)
            budget["left"] -= len(block)
            if budget["left"] < 0:
                raise TooBig("解压内容超过上限")
            digest.update(block)
            handle.write(block)
    os.replace(long_path(partial), long_path(destination))
    return digest.hexdigest(), size


def unpack(path: Path, listing: Listing, target: Path, limit: int, tool: str | None) -> list[dict[str, Any]]:
    """Every valid member written under target; raises TooBig or zipfile.BadZipFile and leaves nothing."""
    budget = {"left": limit}
    written = []
    try:
        if extension(path.name) == ".zip":
            with zipfile.ZipFile(long_path(path)) as handle:
                for member in listing.members:
                    with handle.open(member["name"]) as stream:
                        sha, size = place(stream, target.joinpath(*member["relpath"].split("/")), budget)
                    written.append({"relpath": member["relpath"], "size": size, "crc": member["crc"], "sha256": sha})
        else:
            scratch = Path(tempfile.mkdtemp(prefix=".unpack-", dir=long_path(target.parent)))
            try:
                result = subprocess.run([tool, "x", "-y", f"-o{scratch}", str(path)], capture_output=True,
                                        stdin=subprocess.DEVNULL, timeout=3600)
                if result.returncode != 0:
                    raise zipfile.BadZipFile(f"解压失败（退出码 {result.returncode}）")
                for member in listing.members:
                    source = scratch.joinpath(*member["relpath"].split("/"))
                    if not Path(long_path(source)).is_file():
                        continue
                    with open(long_path(source), "rb") as stream:
                        sha, size = place(stream, target.joinpath(*member["relpath"].split("/")), budget)
                    written.append({"relpath": member["relpath"], "size": size, "crc": member["crc"], "sha256": sha})
            finally:
                shutil.rmtree(long_path(scratch), ignore_errors=True)
    except BaseException:
        shutil.rmtree(long_path(target), ignore_errors=True)
        raise
    return written


def kind_counts(members: list[dict[str, Any]]) -> str:
    counts = Counter(KIND_LABELS[asset_kind(m["relpath"])] for m in members)
    return "、".join(f"{label} {n}" for label, n in counts.most_common())


class Archives:
    """Decides each archive from its member list; unpacks only those holding documents."""

    def __init__(self, record: Path, rules: dict[str, Any], limit: int, sizes: dict[int, list[tuple[Path, str, str]]],
                 cache: HashCache, shas: dict[str, str]) -> None:
        self.record, self.rules, self.limit, self.sizes, self.cache, self.shas = record, rules, limit, sizes, cache, shas
        self.registry: dict[str, Any] = read_json(record / ARCHIVES_FILE, {})
        self.seen_sets: dict[frozenset, str] = {}
        self.tool = seven_zip()
        self.crcs: dict[tuple[str, str], int] = {}
        self.embedded_packages: list[Path] = []

    def crc_of(self, root: Path, relpath: str) -> int:
        stat = os.stat(long_path(root / relpath))
        return self.cache.get(root, relpath, stat.st_size, stat.st_mtime_ns)[1]

    def extracted_in(self, members: list[dict[str, Any]], archive_key: str) -> str | None:
        """The folder holding every member already (same size and CRC32), or None."""
        folders: Counter = Counter()
        for member in members:
            if member["crc"] is None:
                return None
            match = next((parent for root, relpath, parent in self.sizes.get(member["size"], [])
                          if f"{root}|{relpath}" != archive_key and self.crc_of(root, relpath) == member["crc"]), None)
            if match is None:
                return None
            folders[match] += 1
        return folders.most_common(1)[0][0] if folders else None

    def decide(self, item_id: str, root: Path, relpath: str, sha: str, size: int, mtime_ns: int) -> tuple[dict[str, str], list[dict[str, Any]]]:
        """(the archive's row judgment, its members to list) for one archive."""
        path, name = root / relpath, relpath.rsplit("/", 1)[-1]
        previous = self.registry.get(item_id) or {}
        entry: dict[str, Any] = {"sha256": sha, "size": size, "mtime_ns": mtime_ns, "unpacked_to": None, "members": [],
                                 "old_unpacked": list(previous.get("old_unpacked", []))}
        if previous.get("unpacked_to") and previous.get("sha256") != sha:
            entry["old_unpacked"].append(previous["unpacked_to"])

        def done(decision: str, code: str, note: str, members: list[dict[str, Any]] | None = None) -> tuple[dict[str, str], list]:
            entry["outcome"] = {"decision": decision, "reason_code": code, "reason_note": note}
            self.registry[item_id] = entry
            return {"decision": decision, "reason_code": code, "reason_note": note}, members or []

        ext = extension(name)
        if ext != ".zip" and not self.tool:
            return done("D", "unsupported_archive", "本机没有 7-Zip，解不开 RAR/7z；需要时装 7-Zip 后重跑 scan")
        try:
            listing = list_zip(path, self.rules) if ext == ".zip" else list_with_tool(path, self.tool, self.rules)
        except (zipfile.BadZipFile, OSError, subprocess.SubprocessError, ValueError, NotImplementedError) as exc:
            return done("D", "corrupt_archive", f"读不开：{type(exc).__name__}")
        entry["members"] = [{k: m[k] for k in ("relpath", "size", "crc")} for m in listing.members]
        skipped = []
        if listing.unsafe:
            skipped.append(f"跳过 {len(listing.unsafe)} 个越界路径")
        if listing.links:
            skipped.append(f"跳过 {len(listing.links)} 个链接")
        note_tail = ("；" + "，".join(skipped)) if skipped else ""
        members = listing.members
        if not members:
            return done("E", "empty_archive", "没有有效文件" + note_tail)
        program = self.rules["_program_archive"].search(relpath)
        if program or all(rule_decision(m["relpath"], 1, self.rules)[1] == "program_file" for m in members):
            return done("E", "program_archive", (f"名字含“{program.group(0)}”" if program else "里面全是程序文件") + note_tail)
        folder = self.extracted_in(members, f"{root}|{relpath}")
        if folder is not None:
            return done("E", "archive_already_extracted", f"已解压在：{folder or '根目录'}" + note_tail)
        member_set = frozenset((m["relpath"].casefold(), m["size"], m["crc"]) for m in members)
        if member_set in self.seen_sets:
            return done("E", "duplicate_archive", f"和 {self.seen_sets[member_set]} 内容相同" + note_tail)
        self.seen_sets[member_set] = item_id
        if listing.encrypted:
            return done("D", "encrypted_archive", "有密码，需要客户提供" + note_tail)
        if len(members) > MAX_MEMBERS:
            return done("D", "corrupt_archive", f"文件数 {len(members)} 超过上限 {MAX_MEMBERS}" + note_tail)
        if any(m["size"] >= RATIO_MIN_BYTES and m["size"] > MAX_RATIO * max(m["compressed"], 1) for m in members):
            return done("D", "corrupt_archive", f"压缩比超过 {MAX_RATIO}，疑似压缩炸弹，没有解压" + note_tail)
        # Detect a zipped legacy prepare package (contains 审计记录/package-manifest.json) and keep it isolated.
        manifest_member = next(
            (m["relpath"] for m in members
             if m["relpath"].casefold() == MANIFEST_NAME.casefold()
             or m["relpath"].casefold().endswith("/" + MANIFEST_NAME.casefold())),
            None,
        )
        if manifest_member:
            folder_name = item_id if not entry["old_unpacked"] else f"{item_id}-{sha[:8]}"
            target = self.record / SCREEN_UNPACKED / folder_name
            if previous.get("sha256") == sha and previous.get("unpacked_to") and (self.record / SCREEN_UNPACKED / previous["unpacked_to"]).is_dir():
                folder_name = previous["unpacked_to"]
                target = self.record / SCREEN_UNPACKED / folder_name
                entry["unpacked_to"], entry["members"] = folder_name, previous["members"]
            else:
                try:
                    written = unpack(path, listing, target, self.limit, self.tool)
                except TooBig:
                    return done("D", "corrupt_archive", f"初筛包压缩包超过上限 {self.limit / 1024 ** 3:g} GB，已停止并清掉" + note_tail)
                except (zipfile.BadZipFile, OSError, subprocess.SubprocessError, RuntimeError, NotImplementedError) as exc:
                    return done("D", "corrupt_archive", f"初筛包压缩包解压失败：{type(exc).__name__}" + note_tail)
                entry["unpacked_to"], entry["members"] = folder_name, written
            prefix = manifest_member[:-len(MANIFEST_NAME)].rstrip("/")
            pkg_root = target.joinpath(*prefix.split("/")) if prefix else target
            self.embedded_packages.append(pkg_root)
            return done("E", "embedded_package_archive", f"已自动识别为旧初筛包并解压到 {SCREEN_UNPACKED}\\{folder_name}，建库时自动并入" + note_tail)
        if not any(extension(m["relpath"]) in self.rules["document_extensions"] for m in members):
            return done("A", "media_archive", f"{len(members)} 个文件：{kind_counts(members)}；不解压" + note_tail)
        folder_name = item_id if not entry["old_unpacked"] else f"{item_id}-{sha[:8]}"
        target = self.record / SCREEN_UNPACKED / folder_name
        if previous.get("sha256") == sha and previous.get("unpacked_to") and (self.record / SCREEN_UNPACKED / previous["unpacked_to"]).is_dir():
            entry["unpacked_to"], entry["members"] = previous["unpacked_to"], previous["members"]
            return done("E", "unpacked_archive", f"已解压 {len(previous['members'])} 个文件到 {SCREEN_UNPACKED}\\{previous['unpacked_to']}" + note_tail,
                        previous["members"])
        try:
            written = unpack(path, listing, target, self.limit, self.tool)
        except TooBig:
            return done("D", "corrupt_archive", f"解压内容超过上限 {self.limit / 1024 ** 3:g} GB，已停止并清掉" + note_tail)
        except (zipfile.BadZipFile, OSError, subprocess.SubprocessError, RuntimeError, NotImplementedError) as exc:
            return done("D", "corrupt_archive", f"解压失败：{type(exc).__name__}" + note_tail)
        entry["unpacked_to"], entry["members"] = folder_name, written
        return done("E", "unpacked_archive", f"已解压 {len(written)} 个文件到 {SCREEN_UNPACKED}\\{folder_name}" + note_tail, written)

    def save(self) -> None:
        write_json_atomic(self.record / ARCHIVES_FILE, self.registry)


# ---------------------------------------------------------------- legacy ids

def legacy_assets(packages: list[Path]) -> list[dict[str, Any]]:
    found = []
    for package in packages:
        manifest = package / MANIFEST_NAME
        if not manifest.is_file():
            raise PathProblem(f"{package} 不是旧初筛包（没有 {MANIFEST_NAME}）")
        triage_path = package / TRIAGE_NAME
        triage = {i["item_id"]: i for i in read_json(triage_path, {}).get("items", [])}
        for asset in load_json(manifest).get("assets", []):
            if not asset.get("source_hash"):
                continue
            relpath = (asset.get("source_relpath") or asset.get("path") or "").replace("\\", "/")
            summary = (triage.get(asset["item_id"]) or {}).get("summary") or ""
            found.append({"item_id": asset["item_id"], "relpath": relpath.casefold(), "hash": asset["source_hash"],
                          "name": (asset.get("display_name") or Path(relpath).name).casefold(),
                          "decision": asset.get("decision") or "", "summary": summary, "package": str(package)})
    return found


class LegacyIds:
    def __init__(self, assets: list[dict[str, Any]], taken: set[str]) -> None:
        self.by_path = {}
        self.by_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for asset in assets:
            self.by_path.setdefault((asset["relpath"], asset["hash"]), asset)
            self.by_name.setdefault((asset["hash"], asset["name"]), []).append(asset)
        self.used = set(taken)
        self.conflicts: list[str] = []
        self.matched = 0

    def match(self, relpath: str, sha: str) -> dict[str, Any] | None:
        name = relpath.rsplit("/", 1)[-1].casefold()
        candidates = [self.by_path.get((relpath.casefold(), sha))] + self.by_name.get((sha, name), [])
        candidates = [c for c in candidates if c]
        if not candidates:
            return None
        free = next((c for c in candidates if c["item_id"] not in self.used), None)
        if free is None:
            self.conflicts.append(f"{relpath}：旧编号 {candidates[0]['item_id']} 已被别的文件用了，改用新编号")
            return None
        self.used.add(free["item_id"])
        self.matched += 1
        return free


# ---------------------------------------------------------------- scan

OPS_FOLDER = "03_运营策划"
OPS_NOTE = """# 运营策划资料

优化师给的运营资料放这里（话题库、关键词表、规划、GEO 问句、竞品网站等），格式和文件名都不限。

- 按收到的日期建文件夹，原样放进去：`原件\\2026-05-13\\话题库.xlsx`。不改名、不改格式，新版本放新的日期文件夹。
- 微信里的文字、截图也存成文件放进来。
- 这里不是客户资料：初筛不扫描这个文件夹，建库也不读它。
- 放好后用 `enrich-external-knowledge` 识别和出题；`识别\\`、`运营输入.jsonl`、`识别结果.md` 由它生成。
"""


def ensure_ops_folder(record: Path) -> None:
    """Next to 02_初筛记录, an empty 03_运营策划/原件 for the optimiser's files; never touches one that exists."""
    if not record.name.startswith("02_初筛记录"):
        return
    ops = record.parent / OPS_FOLDER
    try:
        (ops / "原件").mkdir(parents=True, exist_ok=True)
        note = ops / "说明.md"
        if not note.exists():
            note.write_text(OPS_NOTE, encoding="utf-8")
    except OSError:
        pass  # a read-only share must not stop screening


def scan(args: argparse.Namespace) -> int:
    warnings: list[str] = []
    config = load_config(Path(args.config)) if args.config else {}
    mappings = config.get("drive_mappings")
    try:
        record = shared_path(args.record, mappings, warnings, "记录目录")
        settings = read_json(record / SCREEN_SETTINGS, {})
        roots: dict[str, str] = dict(settings.get("roots", {}))
        for raw in args.source:
            root = str(shared_path(raw, mappings, warnings, "原始资料目录"))
            if not any(os.path.normcase(root) == os.path.normcase(v) for v in roots.values()):
                number = 1 + max([int(k[1:]) for k in roots if k[1:].isdigit()] or [0])
                roots[f"R{number}"] = root
        if not roots:
            raise PathProblem("要用 --source 指定原始资料目录。只有官网、没有本地资料时，"
                              "先在共享盘建一个空文件夹（如 <共享盘>\\原始资料\\<公司名>），再用 --source 指它；"
                              "客户以后补资料，直接放进去重跑 scan。")
        for alias, root in roots.items():
            if inside(record, Path(root)) or inside(Path(root), record):
                raise PathProblem(f"记录目录 {record} 和原始资料目录 {root} 不能互相包含：原始资料只读，记录要放在别处。")
        project_id = args.project_id or settings.get("project_id")
        company = args.company or settings.get("company")
        # ADR-0004: the number on 项目卡.json wins (numbers never change); --project-id auto claims one.
        from claim_id import ClaimError, claim_for_project, find_card, validate_card
        try:
            found = find_card(record, strict=True)
            if found:
                validate_card(*found, company, list(roots.values()))
        except ClaimError as exc:
            raise PathProblem(str(exc)) from exc
        card = found[0] if found else None
        if card:
            if args.project_id and args.project_id not in ("auto", card["project_id"]):
                raise PathProblem(f"{record} 的项目卡上是 {card['project_id']}，和 --project-id {args.project_id} 不一致；项目号给了就不改。")
            project_id = card["project_id"]
        if project_id == "auto" or (card and args.claim_root):
            if not args.claim_root or not company:
                raise PathProblem("--project-id auto 要同时给 --claim-root <发号机目录> 和 --company。")
            try:
                project_id = claim_for_project(
                    shared_path(args.claim_root, mappings, warnings, "发号机目录"), record, company=company,
                    group=args.group, owner=args.owner, raw_dirs=list(roots.values()), progress_root=args.progress_root,
                    required_id=card["project_id"] if card else "",
                    vault_root=shared_path(args.vault_root, mappings, warnings, "知识库分组目录") if args.vault_root else None,
                )["project_id"]
            except ClaimError as exc:
                raise PathProblem(f"{exc}。领不到号就不开工：请确认已连上共享盘后重跑。") from exc
        if not project_id or not company:
            raise PathProblem("第一次 scan 要给 --project-id 和 --company。")
        legacy_paths = list(dict.fromkeys(settings.get("legacy_packages", [])
                                          + [str(shared_path(p, mappings, warnings, "旧初筛包")) for p in args.legacy_package]))
        legacy = legacy_assets([Path(p) for p in legacy_paths]) if args.legacy_package else []
        listed: dict[str, list[tuple[str, int, int]]] = {}
        embedded_packages: list[str] = []
        skipped_special: list[str] = []
        for alias, root in roots.items():
            tree_files, emb_dirs, skip_dirs = scan_tree(Path(root))
            listed[alias] = tree_files
            for emb in emb_dirs:
                emb_str = str(canonical_path(emb, mappings))
                if not any(os.path.normcase(emb_str) == os.path.normcase(x) for x in embedded_packages):
                    embedded_packages.append(emb_str)
            for rel_dir, why in skip_dirs:
                skipped_special.append(f"已自动跳过 {alias}/{rel_dir}（{why}）")
    except PathProblem as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    if not run_lock(record, "screen_sources.py scan"):
        return 3
    (record / AUDIT).mkdir(parents=True, exist_ok=True)
    ensure_ops_folder(record)
    rules = load_rules()
    cache = HashCache(record)
    old_rows = read_screen_rows(record) if (record / SCREEN_CSV).is_file() else []
    by_place = {(r["root"], r["relpath"].casefold()): r for r in old_rows}
    rows: dict[str, dict[str, str]] = {r["item_id"]: dict(r) for r in old_rows}
    order = [r["item_id"] for r in old_rows]
    multi = len(roots) > 1

    facts = []   # (alias, root, relpath, size, mtime, sha, crc)
    for alias, root in roots.items():
        for relpath, size, mtime in listed[alias]:
            sha, crc = cache.get(Path(root), relpath, size, mtime)
            facts.append((alias, Path(root), relpath, size, mtime, sha, crc))
    sizes: dict[int, list[tuple[Path, str, str]]] = {}
    shas: dict[str, str] = {}
    for alias, root, relpath, size, mtime, sha, crc in facts:
        sizes.setdefault(size, []).append((root, relpath, relpath.rpartition("/")[0]))

    legacy_ids = LegacyIds(legacy, {r["item_id"] for r in old_rows if r.get("id_origin") == "legacy"})
    seen: set[str] = set()
    used_ids = set(rows)
    fresh = []
    for alias, root, relpath, size, mtime, sha, crc in facts:
        row = by_place.get((alias, relpath.casefold()))
        if row is None:
            fresh.append((alias, root, relpath, size, mtime, sha, crc))
            continue
        item = rows[row["item_id"]]
        changed = item.get("source_hash") != sha
        item.update(byte_size=str(size), mtime_ns=str(mtime), source_hash=sha, relpath=relpath)
        if item.get("reason_code") == "source_missing" or (changed and item.get("decided_by") == "rule"):
            item.update(judge(relpath, size, rules, path=root / relpath))
        seen.add(item["item_id"])
    for alias, root, relpath, size, mtime, sha, crc in sorted(fresh, key=lambda f: (f[0], f[2].casefold())):
        source_relpath = f"{root.name}/{relpath}" if multi else relpath
        old = legacy_ids.match(source_relpath, sha) if legacy else None
        if old:
            item_id, origin = old["item_id"], "legacy"
        else:
            item_id, origin = new_id("src", source_relpath), "new"
            if item_id in used_ids:
                item_id = new_id("src", f"{alias}|{source_relpath}")
        used_ids.add(item_id)
        item = {"item_id": item_id, "root": alias, "relpath": relpath, "display_name": relpath.rsplit("/", 1)[-1],
                "extension": extension(relpath), "asset_kind": asset_kind(relpath), "byte_size": str(size),
                "mtime_ns": str(mtime), "source_hash": sha, "archive_item_id": "", "id_origin": origin,
                **judge(relpath, size, rules, path=root / relpath)}
        if old and old["decision"] in {"D", "E"}:
            item["reason_note"] = "；".join(t for t in (item["reason_note"], f"旧初筛包判 {old['decision']}"
                                                        + (f"：{old['summary'][:80]}" if old["summary"] else "")) if t)
        rows[item_id] = item
        order.append(item_id)
        seen.add(item_id)
    for alias, root, relpath, size, mtime, sha, crc in facts:
        shas.setdefault(sha, next(i for i in seen if rows[i]["root"] == alias and rows[i]["relpath"] == relpath))

    archives = Archives(record, rules, int(args.max_zip_gb * 1024 ** 3), sizes, cache, shas)
    unpacked = 0
    for alias, root, relpath, size, mtime, sha, crc in sorted(facts, key=lambda f: (f[0], f[2].casefold())):
        item_id = next(i for i in seen if rows[i]["root"] == alias and rows[i]["relpath"] == relpath)
        item = rows[item_id]
        if item["asset_kind"] != "archive" or (item.get("decided_by") in {"agent", "human"} and item_id in archives.registry
                                               and archives.registry[item_id].get("sha256") == sha):
            if item["asset_kind"] == "archive" and archives.registry.get(item_id, {}).get("unpacked_to"):
                entry = archives.registry[item_id]
                if entry.get("outcome", {}).get("reason_code") == "embedded_package_archive":
                    for member in entry["members"]:
                        name = member["relpath"]
                        if name.casefold() == MANIFEST_NAME.casefold() or name.casefold().endswith("/" + MANIFEST_NAME.casefold()):
                            prefix = name[:-len(MANIFEST_NAME)].rstrip("/")
                            archives.embedded_packages.append(record / SCREEN_UNPACKED / entry["unpacked_to"] / prefix)
                else:
                    members = archives.registry[item_id]["members"]
                    unpacked += 1
                    add_members(rows, order, seen, item_id, archives.registry[item_id]["unpacked_to"], members, record, rules, shas, cache)
            continue
        if item.get("decided_by", "rule") == "rule" and rule_decision(relpath, size, rules)[0] == "E":
            continue  # A program, system or temp archive is not opened.
        outcome, members = archives.decide(item_id, root, relpath, sha, size, mtime)
        if item.get("decided_by", "rule") == "rule":
            item.update(outcome, decided_by="rule")
        if members:
            unpacked += 1
            add_members(rows, order, seen, item_id, archives.registry[item_id]["unpacked_to"], members, record, rules, shas, cache)
    for emb_zip_pkg in archives.embedded_packages:
        emb_str = str(canonical_path(emb_zip_pkg, mappings))
        if not any(os.path.normcase(emb_str) == os.path.normcase(x) for x in embedded_packages):
            embedded_packages.append(emb_str)
    archives.save()

    for item_id in order:
        if item_id not in seen and rows[item_id].get("reason_code") != "source_missing":
            rows[item_id].update(decision="E", reason_code="source_missing", reason_note="原文件已不在", decided_by="rule")
    final = [rows[i] for i in order]
    write_rows(record, final)
    write_json_atomic(record / SCREEN_SETTINGS, {
        "schema": SCHEMA, "project_id": project_id, "company": company, "roots": roots,
        "legacy_packages": legacy_paths, "embedded_packages": embedded_packages,
        "scanned_at": datetime.now().isoformat(timespec="seconds"),
    })
    legacy_state = read_json(record / LEGACY_FILE, {})
    if legacy:
        legacy_state = {"matched": sum(1 for r in final if r.get("id_origin") == "legacy"), "conflicts": legacy_ids.conflicts,
                        "legacy_assets": len(legacy)}
        write_json_atomic(record / LEGACY_FILE, legacy_state)
    write_json_atomic(record / f"{AUDIT}/warnings.json", warnings + skipped_special)
    cache.save()
    audit_embedded_packages(record, embedded_packages, rules, known_shas=shas)
    write_summary(record)
    counts = Counter(r["decision"] for r in final if r.get("reason_code") != "source_missing")
    if not sum(counts.values()):
        if config.get("websites"):
            warnings.append("资料文件夹是空的：这次只用官网建库。客户以后补资料，放进原始资料文件夹重跑 scan。")
        else:
            warnings.append("资料文件夹是空的：只用官网建库的话，要在 kb-config.json 的 websites 里写官网地址。")
    print(json.dumps({"files": sum(counts.values()), "A": counts["A"], "D": counts["D"], "E": counts["E"],
                      "archives": sum(1 for r in final if r["asset_kind"] == "archive" and r["root"] != SCREEN_UNPACKED
                                      and r.get("reason_code") != "source_missing"),
                      "unpacked": unpacked, "embedded_packages": len(embedded_packages),
                      "legacy_matched": legacy_state.get("matched", 0), "warnings": warnings + skipped_special},
                     ensure_ascii=False))
    return 0


XML_TAG = re.compile(r"<[^>]+>")


def _strip_xml_text(raw_bytes: bytes) -> str:
    text = XML_TAG.sub(" ", raw_bytes.decode("utf-8", "ignore"))
    return re.sub(r"\s+", " ", text).strip()


def _office_zip_preview(path: Path, ext: str, max_chars: int = 300) -> tuple[str, bool] | None:
    """Fast zip-level text & media check for .docx/.pptx/.xlsx without heavy extraction.

    Returns (text_snippet, has_embedded_media) or None if not a readable Office zip.
    """
    try:
        with zipfile.ZipFile(long_path(path)) as zf:
            names = zf.namelist()
            if ext == ".docx":
                has_media = any(n.startswith("word/media/") and not n.endswith("/") for n in names)
                targets = [n for n in ("word/document.xml",) if n in names]
                if not targets:
                    return None
                text = _strip_xml_text(zf.read(targets[0]))
                return text[:max_chars], has_media
            if ext == ".pptx":
                has_media = any(n.startswith("ppt/media/") and not n.endswith("/") for n in names)
                slides = sorted(n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n))
                if not slides:
                    return None
                parts = [_strip_xml_text(zf.read(s)) for s in slides[:3]]
                return " ".join(p for p in parts if p)[:max_chars], has_media
            if ext == ".xlsx":
                has_media = any(n.startswith("xl/media/") and not n.endswith("/") for n in names)
                targets = [n for n in ("xl/sharedStrings.xml",) if n in names]
                targets += sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))[:2]
                if not targets:
                    return None
                parts = [_strip_xml_text(zf.read(t)) for t in targets]
                return " ".join(p for p in parts if p)[:max_chars], has_media
    except (zipfile.BadZipFile, OSError, KeyError):
        return None
    return None


def detect_empty_shell(path: Path) -> str | None:
    """Detect non-zero-byte Office/text placeholder files whose actual body text is empty or tiny."""
    ext = extension(path.name)
    if ext in {".docx", ".pptx", ".xlsx"}:
        info = _office_zip_preview(path, ext, max_chars=400)
        if info is None:
            return None
        text, has_media = info
        effective = re.sub(r"[\s\W_]+", "", text)
        if not has_media and len(effective) < 15:
            return f"文档正文极短（仅 {len(effective)} 字且无图片），疑似空壳或占位文档，需复核"
    elif ext in {".txt", ".md", ".markdown"}:
        try:
            with open(long_path(path), "rb") as handle:
                raw = handle.read(512).decode("utf-8", "ignore")
            if not raw.strip():
                return "文本文件仅含空白字符，疑似占位文件，需复核"
        except OSError:
            return None
    return None


def quick_preview(path: Path, max_chars: int = 180) -> str:
    """Fast, lightweight 1-line opening preview for every document in `brief` (never invokes LibreOffice)."""
    ext = extension(path.name)
    try:
        if ext in {".docx", ".pptx", ".xlsx"}:
            info = _office_zip_preview(path, ext, max_chars=max_chars * 2)
            if info is not None:
                text, has_media = info
                cleaned = re.sub(r"\s+", " ", text).strip()
                if not cleaned:
                    return "（无正文文字，含图片）" if has_media else "（正文为空）"
                return cleaned[:max_chars] + ("…" if len(cleaned) > max_chars else "")
        if ext in {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".xml", ".rtf"}:
            with open(long_path(path), "rb") as handle:
                raw = handle.read(max_chars * 4).decode("utf-8", "replace")
            cleaned = re.sub(r"\s+", " ", raw).strip()
            return (cleaned[:max_chars] + ("…" if len(cleaned) > max_chars else "")) if cleaned else "（正文为空）"
        if ext == ".doc":
            snippet = re.sub(r"\s+", " ", _fallback_legacy_doc_text(path, max_chars * 2)).strip()
            return (snippet[:max_chars] + ("…" if len(snippet) > max_chars else "")) if snippet else "（旧版 .doc 需用 sniff 转换预览）"
        if ext == ".pdf":
            try:
                import pymupdf
                with pymupdf.open(long_path(path)) as document:
                    pages = document.page_count
                    parts = [document[i].get_text() for i in range(min(pages, 2))]
                    cleaned = re.sub(r"\s+", " ", " ".join(parts)).strip()
                    if not cleaned:
                        return f"（纯图/扫描 PDF，共 {pages} 页，无文字层）"
                    return cleaned[:max_chars] + ("…" if len(cleaned) > max_chars else "")
            except ImportError:
                from pypdf import PdfReader
                reader_pdf = PdfReader(long_path(path))
                pages = len(reader_pdf.pages)
                parts = [(reader_pdf.pages[i].extract_text() or "") for i in range(min(pages, 2))]
                cleaned = re.sub(r"\s+", " ", " ".join(parts)).strip()
                if not cleaned:
                    return f"（纯图/扫描 PDF，共 {pages} 页，无文字层）"
                return cleaned[:max_chars] + ("…" if len(cleaned) > max_chars else "")
    except Exception:  # noqa: BLE001 - preview failure is non-fatal
        return "（无法快读预览）"
    return ""


def judge(relpath: str, size: int, rules: dict[str, Any], member: bool = False, path: Path | None = None) -> dict[str, str]:
    decision, code, note = rule_decision(relpath, size, rules)
    kind = asset_kind(relpath)
    if decision == "A" and kind == "document" and path is not None and Path(long_path(path)).is_file():
        empty_note = detect_empty_shell(path)
        if empty_note:
            decision, code, note = "D", "suspect_empty_content", empty_note
    if decision == "A" and member:
        code = "archive_member"
    auto_ocr_re = rules.get("_auto_ocr_image_hints")
    needs_ocr = ""
    if kind == "image":
        needs_ocr = "是" if (decision == "A" and auto_ocr_re and auto_ocr_re.search(relpath)) else "否"
    return {"decision": decision, "reason_code": code, "reason_note": note, "decided_by": "rule",
            "resource_type": resource_type(relpath, kind, rules), "needs_ocr": needs_ocr}


def add_members(rows: dict[str, dict[str, str]], order: list[str], seen: set[str], archive_id: str, folder: str,
                members: list[dict[str, Any]], record: Path, rules: dict[str, Any], shas: dict[str, str], cache: HashCache) -> None:
    base = record / SCREEN_UNPACKED / folder
    for member in members:
        relpath = member["relpath"]
        item_id = new_id("zip", f"{archive_id}|{relpath}")
        path = base / relpath
        stat = os.stat(long_path(path)) if Path(long_path(path)).is_file() else None
        sha = cache.get(base, relpath, stat.st_size, stat.st_mtime_ns)[0] if stat else member.get("sha256", "")
        facts = {"byte_size": str(member["size"]), "mtime_ns": str(stat.st_mtime_ns if stat else 0), "source_hash": sha}
        if item_id in rows:
            item = rows[item_id]
            changed = item.get("source_hash") != sha
            item.update(facts)
            if item.get("reason_code") == "source_missing" or (changed and item.get("decided_by") == "rule"):
                item.update(member_judgment(relpath, member["size"], sha, rules, shas, path=path))
        else:
            item = {"item_id": item_id, "root": SCREEN_UNPACKED, "relpath": relpath, "display_name": relpath.rsplit("/", 1)[-1],
                    "extension": extension(relpath), "asset_kind": asset_kind(relpath), **facts,
                    "archive_item_id": archive_id, "id_origin": "new",
                    **member_judgment(relpath, member["size"], sha, rules, shas, path=path)}
            rows[item_id] = item
            order.append(item_id)
        seen.add(item_id)


def member_judgment(relpath: str, size: int, sha: str, rules: dict[str, Any], shas: dict[str, str],
                    path: Path | None = None) -> dict[str, str]:
    result = judge(relpath, size, rules, member=True, path=path)
    if sha in shas:
        result.update(decision="E", reason_code="duplicate_in_source", reason_note=f"与 {shas[sha]} 相同")
    elif extension(relpath) in ARCHIVE_FILES and result["decision"] == "A":
        result.update(decision="D", reason_code="nested_archive", reason_note="压缩包里的压缩包，没有再解")
    return result


# ---------------------------------------------------------------- brief, sniff, apply

def size_text(size: int) -> str:
    return f"{size / 1024 ** 2:.1f}MB" if size >= 1024 ** 2 else f"{max(size, 1) // 1024 or 1}KB"


def record_rows(record: Path) -> tuple[list[dict[str, str]], dict[str, Any]]:
    if not (record / SCREEN_CSV).is_file():
        raise SystemExit(f"{record} 里没有 {SCREEN_CSV}，先运行 scan。")
    return read_screen_rows(record), read_json(record / SCREEN_SETTINGS, {})


def place_of(row: dict[str, str], rows_by_id: dict[str, dict[str, str]], roots: dict[str, str]) -> str:
    if row["root"] == SCREEN_UNPACKED:
        archive = rows_by_id.get(row.get("archive_item_id") or "")
        return f"{place_of(archive, rows_by_id, roots) if archive else row.get('archive_item_id')}/{row['relpath']}"
    return f"{Path(roots[row['root']]).name}/{row['relpath']}" if len(roots) > 1 and row["root"] in roots else row["relpath"]


def is_unreviewed_suspect(row: dict[str, str]) -> bool:
    return (row.get("reason_code") or "").startswith("suspect_") and row.get("decided_by") == "rule"


EMBEDDED_MAIL_PATH = re.compile(r"(?:^|[/\\])(?:邮箱|邮件|附件|mail|mails|email|emails|attachment|attachments)(?:[/\\]|$)", re.I)


def _normalize_dup_name(title: str) -> str:
    p = Path(title)
    stem, ext = p.stem, p.suffix.casefold()
    s = stem.replace("\xa0", " ").replace("&nbsp;", " ")
    s = re.sub(r"^copy\s+of\s+", "", s, flags=re.I)
    s = re.sub(r"(?:\s*\(\d{1,2}\)|_[1-9]|\s*-\s*copy(?:\s*\d+)?|\s*副本\d*)$", "", s.strip(), flags=re.I)
    s = re.sub(r"\s+", " ", s).strip().casefold()
    return f"{s}{ext}"


def _is_dup_variant_name(title: str) -> bool:
    stem = Path(title).stem.strip()
    return bool(
        "\xa0" in title
        or "&nbsp;" in title.casefold()
        or re.match(r"^copy\s+of\s+", stem, re.I)
        or re.search(r"(?:\(\d{1,2}\)|_[1-9]|-\s*copy(?:\s*\d+)?|副本\d*)$", stem, re.I)
    )


def _append_legacy_note(note: str, orig_dec: str) -> str:
    tag = f"旧初筛包判 {orig_dec}"
    if tag in (note or ""):
        return note or ""
    return "；".join(t for t in (note or "", tag) if t)


def audit_embedded_packages(
    record: Path,
    embedded_pkgs: list[str],
    rules: dict[str, Any],
    known_shas: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Rescreen embedded legacy packages with current rules (keeping C-class untouched)."""
    overrides = read_json(record / EMBEDDED_OVERRIDES, {})
    if not isinstance(overrides, dict):
        overrides = {}
    old_by_pkg = overrides.get("__by_package__") if isinstance(overrides.get("__by_package__"), dict) else {}
    new_by_pkg: dict[str, dict[str, dict[str, Any]]] = {k: dict(v) for k, v in old_by_pkg.items() if isinstance(v, dict)}
    new_overrides: dict[str, Any] = {k: v for k, v in overrides.items() if k != "__by_package__" and isinstance(v, dict)}
    seen_shas: dict[str, str] = dict(known_shas or {})
    packages_out: list[dict[str, Any]] = []
    total_orig = Counter()
    total_eff = Counter()
    total_buckets = Counter()
    all_suspects: list[dict[str, Any]] = []
    all_pending_d: list[dict[str, Any]] = []
    all_cleanup_b: list[dict[str, Any]] = []
    known_ids: dict[str, str] = {}
    known_paths: dict[str, str] = {}

    for emb_str in embedded_pkgs:
        emb = Path(emb_str)
        manifest_path = emb / MANIFEST_NAME
        if not manifest_path.is_file():
            continue
        assets = load_json(manifest_path).get("assets", [])
        orig_counts = Counter()
        eff_counts = Counter()
        pkg_buckets = Counter()
        pkg_suspects: list[dict[str, Any]] = []
        pkg_pending_d: list[dict[str, Any]] = []
        pkg_cleanup_b: list[dict[str, Any]] = []

        # Pre-compute normalized filename duplicate map among non-C assets within this package.
        norm_groups: dict[str, list[int]] = {}
        for idx, asset in enumerate(assets):
            if (asset.get("decision") or "D") == "C":
                continue
            relpath = asset.get("path") or ""
            disp = asset.get("display_name") or Path(relpath).name
            norm_groups.setdefault(_normalize_dup_name(disp), []).append(idx)
        dup_name_map: dict[int, str] = {}
        for idxs in norm_groups.values():
            if len(idxs) > 1:
                ordered_idxs = sorted(
                    idxs,
                    key=lambda i: (
                        _is_dup_variant_name(assets[i].get("display_name") or Path(assets[i].get("path") or "").name),
                        len(assets[i].get("display_name") or Path(assets[i].get("path") or "").name),
                        assets[i].get("item_id") or "",
                    ),
                )
                keeper = assets[ordered_idxs[0]].get("display_name") or Path(assets[ordered_idxs[0]].get("path") or "").name
                for dup_i in ordered_idxs[1:]:
                    dup_name_map[dup_i] = keeper

        for idx, asset in enumerate(assets):
            item_id = asset.get("item_id", "")
            relpath = asset.get("path") or ""
            disp = asset.get("display_name") or Path(relpath).name
            fpath = emb / relpath if relpath else None
            if item_id:
                known_ids[item_id] = emb_str
                if fpath:
                    known_paths[item_id] = str(fpath)

            orig_dec = asset.get("decision") or "D"
            orig_counts[orig_dec] += 1
            total_orig[orig_dec] += 1

            # C-class (email knowledge points / T4) is strictly kept untouched.
            if orig_dec == "C":
                eff_counts["C"] += 1
                total_eff["C"] += 1
                continue

            # Legacy records whose file was never copied into the package (e.g. old E with path=None) cannot be promoted.
            if not relpath:
                eff_counts["E"] += 1
                total_eff["E"] += 1
                pkg_buckets["B1"] += 1
                total_buckets["B1"] += 1
                continue

            pkg_key = os.path.normcase(os.path.normpath(emb_str)).rstrip("\\/")
            pkg_ov_map = new_by_pkg.setdefault(pkg_key, {})
            existing_ov = pkg_ov_map.get(item_id) or (overrides.get(item_id) if isinstance(overrides.get(item_id), dict) else None)
            if isinstance(existing_ov, dict) and existing_ov.get("decided_by") in {"agent", "human"}:
                eff_dec = existing_ov.get("decision") or orig_dec
                eff_code = existing_ov.get("reason_code") or "reviewed"
                eff_note = existing_ov.get("reason_note") or ""
                eff_bucket = existing_ov.get("bucket") or ("B1" if eff_dec == "E" else "B2" if eff_dec == "A" else "B4")
                decided_by = existing_ov["decided_by"]
                if item_id:
                    pkg_ov_map[item_id] = existing_ov
            else:
                # Unified rescreening with current rules; old A/B/D/E only recorded in reason_note.
                sha = str(asset.get("source_hash") or "").strip()
                byte_size = int(asset.get("byte_size") or 0)
                if sha and sha in seen_shas:
                    eff_dec, eff_code = "E", "duplicate_in_source"
                    eff_note = _append_legacy_note(f"与 {seen_shas[sha]} 内容相同（SHA256 重复）", orig_dec)
                    eff_bucket = "B1"
                    res_type = asset.get("resource_type") or ""
                elif idx in dup_name_map:
                    eff_dec, eff_code = "E", "duplicate_variant"
                    eff_note = _append_legacy_note(f"与《{dup_name_map[idx]}》规范化同名重复", orig_dec)
                    eff_bucket = "B1"
                    res_type = asset.get("resource_type") or ""
                else:
                    if sha:
                        seen_shas[sha] = item_id
                    # Avoid 2000+ SMB stat/open round-trips on embedded packages: only pass path when empty-shell check applies.
                    check_path = fpath if (fpath is not None and extension(disp) in {".docx", ".pptx", ".xlsx", ".txt", ".md", ".markdown"}) else None
                    judged = judge(disp, byte_size, rules, path=check_path)
                    j_dec, j_code, j_note = judged["decision"], judged["reason_code"], judged["reason_note"]
                    res_type = judged.get("resource_type") or asset.get("resource_type") or ""
                    norm_rel = relpath.replace("\\", "/")
                    is_legacy_e_mailbox = (
                        orig_dec == "E"
                        and (
                            norm_rel.startswith("E-排除/无知识价值/")
                            or norm_rel.startswith("E-排除/交易往来/")
                            or norm_rel.startswith("正文/")
                            or "/正文/" in norm_rel
                        )
                    )
                    if is_legacy_e_mailbox:
                        eff_dec, eff_code, eff_bucket = "E", "legacy_excluded", "B1"
                        eff_note = "旧邮箱/初筛包已排除（无知识价值或交易往来），保持 E 不自动翻盘"
                    elif j_dec == "E":
                        eff_dec, eff_code, eff_bucket = "E", j_code, "B1"
                        eff_note = _append_legacy_note(j_note, orig_dec)
                    elif j_dec == "D":
                        if orig_dec == "E":
                            eff_dec, eff_code, eff_bucket = "E", "legacy_excluded", "B1"
                            eff_note = _append_legacy_note("旧初筛包已排除，保持 E", orig_dec)
                        elif orig_dec != "A" and j_code in {"suspect_quotation", "suspect_order_finance"}:
                            eff_dec = "E"
                            eff_code = j_code.removeprefix("suspect_")
                            eff_bucket = "B1"
                            eff_note = _append_legacy_note(j_note.replace("，需读内容复核", "（旧包重筛排除）"), orig_dec)
                        else:
                            eff_dec, eff_code, eff_bucket = "D", j_code, "B4"
                            eff_note = _append_legacy_note(j_note, orig_dec)
                    else:
                        # j_dec == "A": never promote a legacy E item to A via the fallback default rule.
                        is_det_keep = j_code in set((rules.get("deterministic_keep") or {}).keys()) | {"shared_industry_kb"}
                        if orig_dec == "E":
                            if is_det_keep:
                                eff_dec, eff_code, eff_bucket = "D", "legacy_e_keep_review", "B3"
                                eff_note = _append_legacy_note(f"命中保留词（{j_note}），但旧包判 E，交人工复核不自动翻盘", orig_dec)
                            else:
                                eff_dec, eff_code, eff_bucket = "E", "legacy_excluded", "B1"
                                eff_note = "旧初筛包已排除，不以兜底默认规则翻盘为 A"
                        elif is_det_keep:
                            eff_dec, eff_code, eff_bucket = "A", j_code, "B2"
                            eff_note = _append_legacy_note(j_note, orig_dec)
                        else:
                            stem = Path(disp).stem.strip()
                            unclear_re = rules.get("_unclear_filename")
                            is_mail_dir = bool(EMBEDDED_MAIL_PATH.search(relpath))
                            is_unclear_name = bool(unclear_re and len(stem) >= 4 and unclear_re.match(stem))
                            if (is_mail_dir or is_unclear_name) and asset_kind(disp) == "document":
                                eff_dec, eff_code, eff_bucket = "D", "unclear_filename", "B3"
                                eff_note = _append_legacy_note("文件名无法明确判断用途，待读首页分流", orig_dec)
                            else:
                                eff_dec, eff_code, eff_bucket = "A", j_code, "B2"
                                eff_note = _append_legacy_note(j_note, orig_dec)
                decided_by = "rule"
                if item_id:
                    ov_entry: dict[str, Any] = {
                        "decision": eff_dec,
                        "reason_code": eff_code,
                        "reason_note": eff_note,
                        "bucket": eff_bucket,
                        "decided_by": "rule",
                    }
                    if res_type:
                        ov_entry["resource_type"] = res_type
                    pkg_ov_map[item_id] = ov_entry
                    new_overrides[item_id] = ov_entry

            eff_counts[eff_dec] += 1
            total_eff[eff_dec] += 1
            pkg_buckets[eff_bucket] += 1
            total_buckets[eff_bucket] += 1

            if orig_dec == "A" and decided_by == "rule" and eff_dec in {"D", "E"}:
                entry = {
                    "item_id": item_id,
                    "package": emb_str,
                    "relpath": relpath,
                    "display_name": disp,
                    "byte_size": int(asset.get("byte_size") or 0),
                    "old_decision": orig_dec,
                    "suggested_decision": eff_dec,
                    "reason_code": eff_code,
                    "reason_note": eff_note,
                    "bucket": eff_bucket,
                    "path": str(fpath) if fpath else "",
                }
                pkg_suspects.append(entry)
                all_suspects.append(entry)

            if eff_dec == "D":
                d_entry = {
                    "item_id": item_id, "package": emb_str, "relpath": relpath, "display_name": disp,
                    "path": str(fpath) if fpath else "", "reason_code": eff_code, "reason_note": eff_note,
                    "bucket": eff_bucket, "decided_by": decided_by,
                }
                pkg_pending_d.append(d_entry)
                all_pending_d.append(d_entry)
            elif eff_dec == "B":
                b_entry = {"item_id": item_id, "package": emb_str, "relpath": relpath, "display_name": disp,
                           "path": str(fpath) if fpath else ""}
                pkg_cleanup_b.append(b_entry)
                all_cleanup_b.append(b_entry)

        packages_out.append({
            "path": emb_str,
            "total": len(assets),
            "counts": dict(orig_counts),
            "effective_counts": dict(eff_counts),
            "bucket_counts": dict(pkg_buckets),
            "suspect_count": len(pkg_suspects),
            "pending_d_count": len(pkg_pending_d),
            "cleanup_b_count": len(pkg_cleanup_b),
        })

    if new_by_pkg:
        new_overrides["__by_package__"] = new_by_pkg
    if new_overrides != overrides:
        write_json_atomic(record / EMBEDDED_OVERRIDES, new_overrides)

    audit = {
        "packages": packages_out,
        "total_counts": dict(total_orig),
        "total_effective_counts": dict(total_eff),
        "bucket_counts": dict(total_buckets),
        "all_suspects": all_suspects,
        "all_pending_d": all_pending_d,
        "all_cleanup_b": all_cleanup_b,
        "known_ids": known_ids,
        "known_paths": known_paths,
    }
    write_json_atomic(record / EMBEDDED_AUDIT, audit)
    return audit


THUMB_DIR = "初筛缩略图"
THUMB_PROBE_MAX = 600    # pictures looked at per library, taken in turn from every folder
THUMB_MAX_BYTES = 30 * 1024 * 1024
THUMB_CELLS = 16         # 4 x 4 per sheet
THUMB_SHEETS = 5         # at most 80 pictures per library
THUMB_CELL_PX = 320
THUMB_PER_FOLDER = 4     # pictures per folder before any folder gets more


def _round_robin(groups: dict[str, list[dict[str, str]]], limit: int) -> list[dict[str, str]]:
    picked: list[dict[str, str]] = []
    queues = [list(v) for _, v in sorted(groups.items())]
    while queues and len(picked) < limit:
        for queue in list(queues):
            if queue:
                picked.append(queue.pop(0))
            if not queue:
                queues.remove(queue)
            if len(picked) >= limit:
                break
    return picked


def paper_like_images(record: Path, rows: list[dict[str, str]], by_id: dict[str, dict[str, str]],
                      roots: dict[str, str], archives: dict[str, Any], skip: set[str]) -> list[tuple[dict[str, str], Path]]:
    """A-class pictures nobody flagged that look like a printed or scanned page (see text_page_score).

    Certificates and reports are often saved as `微信图片_…` or a hash, so names cannot find them. This looks at
    the picture itself and only picks candidates for a person or agent to look at; it decides nothing.
    """
    try:
        from PIL import Image
    except ImportError:
        return []
    groups: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        if (row["asset_kind"] == "image" and row["decision"] == "A" and row["item_id"] not in skip
                and row.get("needs_ocr") != "是"):
            groups.setdefault(place_of(row, by_id, roots).rpartition("/")[0], []).append(row)
    found: list[tuple[float, dict[str, str], Path]] = []
    for row in _round_robin(groups, THUMB_PROBE_MAX):
        try:
            if int(row.get("byte_size") or 0) > THUMB_MAX_BYTES:  # huge scans/posters: too slow to decode on a share
                continue
            path = file_of(record, row, roots, archives)
            with Image.open(long_path(path)) as image:
                if min(image.size) < 300:
                    continue
                image.draft("L", (512, 512))
                score = text_page_score(image.convert("L"))
        except Exception:  # noqa: BLE001 - unreadable pictures are simply not candidates
            continue
        if score >= TEXT_PAGE_MIN:
            found.append((score, row, path))
    # A folder of drawings or detail pages can be all text-like; keep a few per folder first so the
    # sheets show every place a certificate might hide, then fill up.
    per_folder: dict[str, int] = {}
    first, rest = [], []
    for _, row, path in found:
        folder = place_of(row, by_id, roots).rpartition("/")[0]
        per_folder[folder] = per_folder.get(folder, 0) + 1
        (first if per_folder[folder] <= THUMB_PER_FOLDER else rest).append((row, path))
    return (first + rest)[:THUMB_CELLS * THUMB_SHEETS]


TEXT_PAGE_MIN = 1.0
PAGE_LIGHT = 0.75      # share of light (paper) pixels
PAGE_DARK_MAX = 0.10   # share of dark pixels: print, not a dark object
PAGE_SHORT = 0.93      # share of dark runs (along a row) that are at most 6 px: letters, not object outlines
PAGE_RUNS = 150        # enough letters to be a page of text


def text_page_score(gray: Any) -> float:
    """1.0 when a picture reads like a printed page: light paper with many tiny dark strokes; else 0.0.

    Measured on certificates vs product pictures of P-021, P-014, P-009 and P-003: product shots and detail
    pages have long dark runs (outlines, solid parts) or few strokes; certificates and reports do not.
    """
    width, height = gray.size
    scale = 512 / max(width, height)
    small = gray.resize((max(1, int(width * scale)), max(1, int(height * scale))))
    w, h = small.size
    pixels = small.tobytes()
    total = len(pixels)
    if not total:
        return 0.0
    light = sum(1 for p in pixels if p >= 190) / total
    dark = sum(1 for p in pixels if p < 110) / total
    if light < PAGE_LIGHT or dark > PAGE_DARK_MAX:
        return 0.0
    runs = short = 0
    for y in range(0, h, 2):
        run = 0
        for p in pixels[y * w:(y + 1) * w]:
            if p < 110:
                run += 1
            elif run:
                runs += 1
                short += run <= 6
                run = 0
    if runs < PAGE_RUNS or short / runs < PAGE_SHORT:
        return 0.0
    return 1.0


def write_contact_sheets(record: Path, picks: list[tuple[dict[str, str], Path]]) -> list[tuple[Path, list[dict[str, str]]]]:
    from PIL import Image, ImageDraw
    target = record / THUMB_DIR
    if target.is_dir():
        for old in target.glob("sheet-*.jpg"):
            old.unlink()
    if not picks:
        return []
    target.mkdir(parents=True, exist_ok=True)
    sheets = []
    for start in range(0, len(picks), THUMB_CELLS):
        chunk = picks[start:start + THUMB_CELLS]
        sheet = Image.new("RGB", (THUMB_CELL_PX * 4, THUMB_CELL_PX * 4), "white")
        draw = ImageDraw.Draw(sheet)
        for i, (row, path) in enumerate(chunk):
            x, y = (i % 4) * THUMB_CELL_PX, (i // 4) * THUMB_CELL_PX
            try:
                with Image.open(long_path(path)) as image:
                    image.draft("RGB", (THUMB_CELL_PX * 2, THUMB_CELL_PX * 2))
                    thumb = image.convert("RGB")
                    thumb.thumbnail((THUMB_CELL_PX - 8, THUMB_CELL_PX - 28))
                    sheet.paste(thumb, (x + 4, y + 24))
            except Exception:  # noqa: BLE001
                pass
            draw.rectangle([x, y, x + THUMB_CELL_PX - 1, y + THUMB_CELL_PX - 1], outline="gray")
            draw.text((x + 6, y + 4), f"{start + i + 1:02d}", fill="red")
        out = target / f"sheet-{start // THUMB_CELLS + 1:02d}.jpg"
        sheet.save(out, "JPEG", quality=80)
        sheets.append((out, [row for row, _ in chunk]))
    return sheets


def brief(args: argparse.Namespace) -> int:
    record = canonical_path(args.record)
    rows, settings = record_rows(record)
    rules = load_rules()
    roots = settings.get("roots", {})
    by_id = {r["item_id"]: r for r in rows}
    archives = read_json(record / ARCHIVES_FILE, {})
    live = [r for r in rows if r.get("reason_code") != "source_missing"]
    folders: dict[str, list[dict[str, str]]] = {}
    for row in live:
        folders.setdefault(place_of(row, by_id, roots).rpartition("/")[0] or "（根目录）", []).append(row)
    counts = Counter(r["decision"] for r in live)
    non_e_docs = [r for r in live if r["asset_kind"] == "document" and not (r["decision"] == "E" and r.get("decided_by") == "rule")]
    preview_chars = 100 if len(non_e_docs) > 80 else 180
    previews: dict[str, str] = {}
    for row in non_e_docs:
        previews[row["item_id"]] = quick_preview(file_of(record, row, roots, archives), max_chars=preview_chars)
    must_read = [
        r for r in live
        if is_unreviewed_suspect(r)
        or (r["decision"] == "D" and r["asset_kind"] == "document" and r.get("decided_by") == "rule"
            and r.get("reason_code") not in {"email_file"})
    ]
    ocr_hint_re = rules.get("_ocr_image_hints")
    ocr_candidates: dict[str, list[dict[str, str]]] = {}
    if ocr_hint_re:
        for row in live:
            if row["asset_kind"] == "image" and row["decision"] == "A":
                loc = place_of(row, by_id, roots)
                if ocr_hint_re.search(loc):
                    folder_key = loc.rpartition("/")[0] or "（根目录）"
                    ocr_candidates.setdefault(folder_key, []).append(row)
    lines = [f"# 初筛简表：{settings.get('project_id', '')} {settings.get('company', '')}", "",
             f"共 {len(live)} 个文件：A {counts['A']} / D {counts['D']} / E {counts['E']}。"
             "所有非 E 文档均附开头正文快照，请统一按内容语义复核（不局限于文件名关键词）；图片/视频默认按文件夹汇总为纯配图素材，疑似含文字的图片在下方单独列出。编号 | 文件名 | 大小 | 当前类别/原因。", ""]
    if must_read:
        lines.append(f"## 必须读内容逐一复核（{len(must_read)} 个，禁止跳过）")
        lines.append("以下文件命中了关键词、来源可疑或空壳占位检测，必须逐个读内容（用 `sniff` 或本地预览文件）后明确改判为 A / D / E 并写明依据（判 D 且需客户确认来源时写 `ask_client`）：")
        for row in must_read:
            prev = previews.get(row["item_id"], "")
            lines.append(f"- {row['item_id']} | {place_of(row, by_id, roots)} | {size_text(int(row['byte_size'] or 0))} | "
                         f"{row['decision']}/{row['reason_code']} {row.get('reason_note', '')}".rstrip())
            if prev:
                lines.append(f"  开头预览：{prev}")
        lines.append("")
    if ocr_candidates:
        total_ocr_imgs = sum(len(v) for v in ocr_candidates.values())
        lines.append(f"## 可能含文字的图片（{total_ocr_imgs} 张，建议检查是否标 needs_ocr: true）")
        lines.append("普通产品图/厂房图默认 `needs_ocr=否`（留在原位当建站配图）；以下图片目录或文件名像证书/资质/报告/参数/详情图，如确需把图中文字收进知识库，请在 decisions 中写 `\"needs_ocr\": true`：")
        for folder_key in sorted(ocr_candidates):
            imgs = ocr_candidates[folder_key]
            shown = imgs[:8]
            sample = "；".join(f"{r['item_id']} {r['display_name']}（当前识字:{r.get('needs_ocr') or '否'}）" for r in shown)
            more = f" …共 {len(imgs)} 张" if len(imgs) > 8 else ""
            lines.append(f"- {folder_key}（{len(imgs)} 张）：{sample}{more}")
        lines.append("")
    sheets: list[tuple[Path, list[dict[str, str]]]] = []
    if not getattr(args, "no_thumbs", False):
        flagged = {r["item_id"] for v in ocr_candidates.values() for r in v}
        sheets = write_contact_sheets(record, paper_like_images(record, live, by_id, roots, archives, flagged))
    if sheets:
        total = sum(len(members) for _, members in sheets)
        lines.append(f"## 名字看不出、但样子像扫描页的图片（{total} 张，必须用看图工具逐张打开拼图看）")
        lines.append("这些图片的名字和目录都不像证书，但底色偏浅、满是细小的字迹，像印刷或扫描的一页，可能是证书、检测报告或参数表。"
                     "逐张打开下面的拼图（格子左上角是序号）：是证书/报告/参数表的，在 decisions 写 `\"needs_ocr\": true`；"
                     "是产品图、实景图的不用处理。")
        number = 0
        for path, members in sheets:
            lines.append(f"- 拼图：`{path}`")
            for row in members:
                number += 1
                lines.append(f"  - {number:02d} {row['item_id']} | {place_of(row, by_id, roots)}")
        lines.append("")
    for folder in sorted(folders):
        items = folders[folder]
        kept = [r for r in items if not (r["decision"] == "E" and r.get("decided_by") == "rule")]
        if not kept:
            continue
        media = Counter(KIND_LABELS.get(r["asset_kind"], r["asset_kind"]) for r in kept
                        if r["asset_kind"] in {"image", "video", "audio"} and r["decision"] == "A")
        lines.append(f"## {folder}" + (f"（素材：{'、'.join(f'{k} {v}' for k, v in media.most_common())}）" if media else ""))
        for row in kept:
            if row["asset_kind"] in {"image", "video", "audio"} and row["decision"] == "A":
                continue
            mark = row["decision"] + ("" if row.get("reason_code") in {"default", "archive_member"} else f"/{row['reason_code']}")
            lines.append(f"- {row['item_id']} | {row['display_name']} | {size_text(int(row['byte_size'] or 0))} | {mark}")
            prev = previews.get(row["item_id"], "")
            if prev:
                lines.append(f"  开头预览：{prev}")
        lines.append("")
    excluded = [r for r in live if r["decision"] == "E" and r.get("decided_by") == "rule"]
    by_reason = Counter(r["reason_code"] for r in excluded)
    lines.append(f"## 规则判 E（{len(excluded)} 个）：" + "、".join(f"{REASON_LABELS.get(k, k)} {v}" for k, v in by_reason.most_common()))
    det_exclude_codes = set((rules.get("deterministic_exclude") or {}).keys())
    det_by_reason: dict[str, list[dict[str, str]]] = {}
    for row in excluded:
        if row["reason_code"] in {"order_finance", "quotation", "competitor", "seo_ops", "internal_ops"} or row["asset_kind"] == "archive":
            lines.append(f"- {row['item_id']} | {place_of(row, by_id, roots)} | {row['reason_code']} {row.get('reason_note', '')}".rstrip())
        elif row["reason_code"] in det_exclude_codes:
            det_by_reason.setdefault(row["reason_code"], []).append(row)
    for code, items in sorted(det_by_reason.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        label = REASON_LABELS.get(code, code)
        if len(items) >= 10:
            lines.append(f"- ⚠️ 批量排除抽查提醒：{label}（{code}）一次性排除了 {len(items)} 份文件，请务必抽查下列样例确认无型号前缀或关键词误杀：")
        else:
            lines.append(f"- 确定性排除样例：{label}（{code}，共 {len(items)} 份）：")
        for row in items[:5]:
            lines.append(f"  - {row['item_id']} | {place_of(row, by_id, roots)} | {row.get('reason_note', '')}".rstrip())
        if len(items) > 5:
            lines.append(f"  - …其余 {len(items) - 5} 份见 初筛说明.md / 初筛清单.csv")
    emb_audit = read_json(record / EMBEDDED_AUDIT, {})
    emb_suspects = emb_audit.get("all_suspects") or []
    emb_pending_d = emb_audit.get("all_pending_d") or []
    emb_cleanup_b = emb_audit.get("all_cleanup_b") or []
    if emb_audit.get("packages"):
        tc = emb_audit.get("total_effective_counts") or emb_audit.get("total_counts") or {}
        lines += ["", f"## 已有初筛包（embedded_packages）A/B/C/D/E 复核（{len(emb_audit['packages'])} 个包）",
                  f"旧包现行统计：A {tc.get('A', 0)} / B {tc.get('B', 0)} / C {tc.get('C', 0)} / D {tc.get('D', 0)} / E {tc.get('E', 0)}；"
                  f"新规则标疑旧 A 类 {len(emb_suspects)} 份、旧 D 类 {len(emb_pending_d)} 份、旧 B 类 {len(emb_cleanup_b)} 份。"]
        if emb_suspects:
            lines.append("### 已有初筛包中需复核的旧 A 类文件（禁止跳过，可用 apply 改判）")
            for s in emb_suspects:
                lines.append(f"- {s['item_id']} | {s['relpath']} | {size_text(int(s.get('byte_size') or 0))} | "
                             f"旧A→建议{s['suggested_decision']}/{s['reason_code']} {s.get('reason_note', '')}".rstrip())
                if s.get("path"):
                    prev = quick_preview(Path(s["path"]), max_chars=preview_chars)
                    if prev:
                        lines.append(f"  开头预览：{prev}")
    text = "\n".join(lines) + "\n"
    snippets_written = 0
    if getattr(args, "snippets", None):
        snip_lines = [f"# 待复核文件内容预览（共 {len(must_read) + len(emb_suspects)} 个）", ""]
        for row in must_read:
            try:
                content = first_text(file_of(record, row, roots, archives))
            except Exception as exc:  # noqa: BLE001
                content = f"（读不了：{type(exc).__name__}）"
            snip_lines.append(f"## {row['item_id']} | {place_of(row, by_id, roots)} ({row['reason_code']})")
            snip_lines.append(content.strip() or "（未提取到可读文字）")
            snip_lines.append("")
            snippets_written += 1
        for s in emb_suspects:
            try:
                content = first_text(Path(s["path"])) if s.get("path") else "（无文件路径）"
            except Exception as exc:  # noqa: BLE001
                content = f"（读不了：{type(exc).__name__}）"
            snip_lines.append(f"## {s['item_id']} | {s['relpath']} (旧包A→{s['reason_code']})")
            snip_lines.append(content.strip() or "（未提取到可读文字）")
            snip_lines.append("")
            snippets_written += 1
        write_atomic(Path(args.snippets), "\n".join(snip_lines) + "\n")
    if args.out:
        write_atomic(Path(args.out), text)
        payload: dict[str, Any] = {
            "brief": str(Path(args.out)), "characters": len(text), "must_read": len(must_read),
            "embedded_suspects": len(emb_suspects),
            "previewed_docs": len(previews), "ocr_image_candidates": sum(len(v) for v in ocr_candidates.values()),
            "paper_like_images": sum(len(m) for _, m in sheets), "contact_sheets": [str(p) for p, _ in sheets],
        }
        if getattr(args, "snippets", None):
            payload["snippets"] = str(Path(args.snippets))
            payload["snippets_count"] = snippets_written
        print(json.dumps(payload, ensure_ascii=False))
    else:
        sys.stdout.write(text)
    return 0


def file_of(record: Path, row: dict[str, str], roots: dict[str, str], archives: dict[str, Any]) -> Path:
    if row["root"] == SCREEN_UNPACKED:
        folder = (archives.get(row.get("archive_item_id") or "") or {}).get("unpacked_to") or row.get("archive_item_id")
        return record / SCREEN_UNPACKED / folder / row["relpath"]
    return Path(roots[row["root"]]) / row["relpath"]


def _fallback_legacy_doc_text(path: Path, max_chars: int) -> str:
    """Best-effort readable text snippet from a binary .doc when LibreOffice is unavailable."""
    with open(long_path(path), "rb") as handle:
        raw = handle.read(256 * 1024)
    chunks: list[str] = []
    # Extract UTF-16LE runs (Word 97-2003 stores Unicode text in UTF-16LE) and ASCII runs.
    utf16_text = raw.decode("utf-16le", errors="ignore")
    for seg in re.findall(r"[\u4e00-\u9fffA-Za-z0-9][^\x00-\x08\x0b\x0c\x0e-\x1f]{18,}", utf16_text):
        cleaned = re.sub(r"\s+", " ", seg).strip()
        if sum(1 for ch in cleaned if ch.isalnum() or "\u4e00" <= ch <= "\u9fff") >= 12:
            chunks.append(cleaned)
        if sum(len(c) for c in chunks) >= max_chars:
            break
    if not chunks:
        ascii_text = raw.decode("latin-1", errors="ignore")
        for seg in re.findall(r"[A-Za-z0-9][A-Za-z0-9 ,.;:()/'\"%+\-_?!]{24,}", ascii_text):
            cleaned = re.sub(r"\s+", " ", seg).strip()
            if not any(noise in cleaned for noise in ("Root Entry", "WordDocument", "Microsoft Word", "Normal.dot")):
                chunks.append(cleaned)
            if sum(len(c) for c in chunks) >= max_chars:
                break
    return "\n".join(chunks)[:max_chars]


def first_text(path: Path, max_chars: int = 3000, max_pages: int = 3) -> str:
    """Read enough of a file (first few pages or up to ~3000 chars) to verify origin and usability."""
    import extract_package_text as reader
    ext = extension(path.name)
    if ext in {".doc", ".xls", ".ppt"}:
        target = {".doc": "docx", ".xls": "xlsx", ".ppt": "pptx"}[ext]
        try:
            with tempfile.TemporaryDirectory(prefix="kb-sniff-") as tmp:
                converted = reader.convert_office(path, target, Path(tmp), "sniff", 45)
                return first_text(converted, max_chars=max_chars, max_pages=max_pages)
        except Exception:  # noqa: BLE001 - fall back to binary snippet for .doc when LibreOffice is unavailable
            if ext == ".doc":
                fallback = _fallback_legacy_doc_text(path, max_chars)
                if fallback:
                    return fallback
            return f"（{ext} 无法转换预览，需安装 LibreOffice 或另存为新格式）"
    if ext in reader.TEXT_EXTENSIONS:
        with open(long_path(path), "rb") as handle:
            return handle.read(max_chars * 2).decode("utf-8", "replace")[:max_chars]
    if ext == ".xlsx":
        units, _ = reader.xlsx_units(path)
        return "\n".join(f"[{u['locator']}]\n" + "\n".join(u["text"].splitlines()[:10]) for u in units)[:max_chars]
    if ext == ".docx":
        units, _ = reader.docx_units(path)
        return "\n".join(u["text"] for u in units)[:max_chars]
    if ext == ".pptx":
        units, _ = reader.pptx_units(path)
        return "\n\n".join(u["text"] for u in units[:max_pages])[:max_chars]
    if ext == ".pdf":
        try:
            import pymupdf
            with pymupdf.open(long_path(path)) as document:
                pages = [document[i].get_text() for i in range(min(document.page_count, max_pages))]
                return "\n\n".join(p for p in pages if p.strip())[:max_chars]
        except ImportError:
            from pypdf import PdfReader
            reader_pdf = PdfReader(long_path(path))
            pages = [(reader_pdf.pages[i].extract_text() or "") for i in range(min(len(reader_pdf.pages), max_pages))]
            return "\n\n".join(p for p in pages if p.strip())[:max_chars]
    return f"（{ext} 不在这里读，按文件名判断）"


def _render_pdf_first_page(path: Path, thumb_dir: Path, item_id: str, dpi: int = 100) -> Path | None:
    if extension(path.name) != ".pdf":
        return None
    try:
        import pymupdf
        thumb_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", item_id)
        out = thumb_dir / f"{safe_id}.png"
        with pymupdf.open(long_path(path)) as document:
            if document.page_count < 1:
                return None
            pix = document[0].get_pixmap(dpi=dpi)
            pix.save(str(out))
        return out
    except Exception:  # noqa: BLE001 - thumbnail fallback is best-effort
        return None


def sniff(args: argparse.Namespace) -> int:
    record = canonical_path(args.record)
    rows, settings = record_rows(record)
    by_id = {r["item_id"]: r for r in rows}
    archives = read_json(record / ARCHIVES_FILE, {})
    emb_audit = read_json(record / EMBEDDED_AUDIT, {})
    emb_paths = emb_audit.get("known_paths") or {}
    render_thumb = bool(getattr(args, "render_first_page", False))
    thumb_dir = Path(args.thumb_dir) if getattr(args, "thumb_dir", None) else (record / AUDIT / "sniff-thumbs")
    for item_id in args.id:
        row = by_id.get(item_id)
        if row is not None:
            target = file_of(record, row, settings.get("roots", {}), archives)
            label = place_of(row, by_id, settings.get("roots", {}))
        elif item_id in emb_paths:
            target = Path(emb_paths[item_id])
            label = str(target)
        else:
            print(f"## {item_id}\n（清单里没有这个编号）\n")
            continue
        try:
            text = first_text(target)
        except Exception as exc:  # noqa: BLE001 - a file that cannot be read is told, not fatal.
            text = f"（读不了：{type(exc).__name__}）"
        extra = ""
        if render_thumb and extension(target.name) == ".pdf" and len(text.strip()) < 30:
            thumb = _render_pdf_first_page(target, thumb_dir, item_id)
            if thumb is not None:
                extra = f"\n首页缩略图：{thumb}"
        print(f"## {item_id} | {label}\n{text.strip()}{extra}\n")
    return 0


def apply(args: argparse.Namespace) -> int:
    record = canonical_path(args.record)
    rows, settings = record_rows(record)
    by_id = {r["item_id"]: r for r in rows}
    emb_audit = read_json(record / EMBEDDED_AUDIT, {})
    emb_known = emb_audit.get("known_ids") or {}
    raw_lines = [line for line in Path(args.decisions).read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    problems, updates, emb_updates, asks = [], [], [], {}
    for number, line in enumerate(raw_lines, start=1):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"第 {number} 行不是 JSON")
            continue
        item_id, decision = entry.get("item_id"), entry.get("decision")
        if item_id not in by_id and item_id not in emb_known:
            problems.append(f"第 {number} 行：清单里没有 {item_id}")
        elif decision not in DECISIONS:
            problems.append(f"第 {number} 行：类别只能是 A/D/E")
        elif not entry.get("reason_code"):
            problems.append(f"第 {number} 行：缺 reason_code")
        elif decision == "E" and not str(entry.get("reason_note") or "").strip():
            problems.append(f"第 {number} 行：判 E 必须填写 reason_note 依据")
        elif entry.get("resource_type") and entry["resource_type"] not in RESOURCE_LABELS:
            problems.append(f"第 {number} 行：业务标签 {entry['resource_type']} 不认识")
        else:
            if item_id in by_id:
                updates.append(entry)
            else:
                emb_updates.append(entry)
            cus_val = entry.get("ask_client") or entry.get("cus_note")
            if entry.get("reason_code") == "shared_industry_kb":
                pass  # internal shared industry KB: never ask the client about provenance/authorization
            elif cus_val:
                asks[item_id] = cus_val if isinstance(cus_val, str) else (entry.get("reason_note") or "")
            elif decision == "D" and entry.get("reason_code") in AUTO_CUS_REASON_CODES:
                note = str(entry.get("reason_note") or "").strip()
                prefix = f"{note}。" if note else ""
                asks[item_id] = f"{prefix}请确认这是不是贵司自己的内容？是不是竞对或行业文章？要不要放进知识库？"
    if problems:
        print(json.dumps({"applied": 0, "problems": problems}, ensure_ascii=False))
        return 1
    if not run_lock(record, "screen_sources.py apply"):
        return 3
    for entry in updates:
        row = by_id[entry["item_id"]]
        row.update(decision=entry["decision"], reason_code=entry["reason_code"], reason_note=entry.get("reason_note", ""),
                   decided_by="agent")
        if entry.get("resource_type"):
            row["resource_type"] = entry["resource_type"]
        if "needs_ocr" in entry:
            row["needs_ocr"] = "是" if entry["needs_ocr"] in {True, "是", "yes", "true"} else "否"
    if updates:
        write_rows(record, rows)
    if emb_updates:
        overrides = read_json(record / EMBEDDED_OVERRIDES, {})
        if not isinstance(overrides, dict):
            overrides = {}
        by_pkg = overrides.get("__by_package__") if isinstance(overrides.get("__by_package__"), dict) else {}
        for entry in emb_updates:
            ov = {
                "decision": entry["decision"],
                "reason_code": entry["reason_code"],
                "reason_note": entry.get("reason_note", ""),
                "decided_by": "agent",
            }
            if entry.get("resource_type"):
                ov["resource_type"] = entry["resource_type"]
            overrides[entry["item_id"]] = ov
            pkg_owner = emb_known.get(entry["item_id"])
            if pkg_owner:
                pk = os.path.normcase(os.path.normpath(pkg_owner)).rstrip("\\/")
                by_pkg.setdefault(pk, {})[entry["item_id"]] = ov
        if by_pkg:
            overrides["__by_package__"] = by_pkg
        write_json_atomic(record / EMBEDDED_OVERRIDES, overrides)
        row_shas = {r["source_hash"]: r["item_id"] for r in rows if r.get("source_hash") and r.get("reason_code") != "source_missing"}
        audit_embedded_packages(record, settings.get("embedded_packages") or [], load_rules(), known_shas=row_shas)
    log = record / DECISIONS_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(long_path(log), "a", encoding="utf-8", newline="\n") as handle:
        for line in raw_lines:
            handle.write(line.strip() + "\n")
    if asks:
        write_json_atomic(record / ASK_CLIENT, {**read_json(record / ASK_CLIENT, {}), **asks})
    write_summary(record)
    print(json.dumps({"applied": len(updates) + len(emb_updates), "embedded_applied": len(emb_updates),
                      "ask_client": len(asks), "problems": []}, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- check and summary

def check(args: argparse.Namespace) -> int:
    record = canonical_path(args.record)
    rows, settings = record_rows(record)
    roots: dict[str, str] = settings.get("roots", {})
    archives = read_json(record / ARCHIVES_FILE, {})
    cache = read_json(record / HASH_CACHE, {})
    problems, warnings = [], []
    ids = Counter(r["item_id"] for r in rows)
    problems += [f"编号重复：{i}" for i, n in ids.items() if n > 1]
    for alias, root in roots.items():
        if not is_unc(root):
            (problems if DRIVE.match(root) and drive_type(root) == 4 else warnings).append(f"根目录 {alias} 不是共享盘原路径：{root}")
        if inside(record, Path(root)) or inside(Path(root), record):
            problems.append(f"记录目录和根目录 {alias} 互相包含")
    for row in rows:
        where = f"{row['item_id']}（{row.get('relpath')}）"
        if row.get("decision") not in DECISIONS:
            problems.append(f"{where} 类别不对：{row.get('decision')}")
        if row.get("asset_kind") not in KINDS:
            problems.append(f"{where} 类型不对：{row.get('asset_kind')}")
        if row.get("resource_type") and row["resource_type"] not in RESOURCE_LABELS:
            problems.append(f"{where} 业务标签不对：{row['resource_type']}")
        if row.get("needs_ocr") not in {"", "是", "否"}:
            problems.append(f"{where} 识别文字只能是 是/否")
        if row.get("decided_by") not in DECIDERS:
            problems.append(f"{where} 判断方不对：{row.get('decided_by')}")
        if row.get("root") not in roots and row.get("root") != SCREEN_UNPACKED:
            problems.append(f"{where} 根目录 {row.get('root')} 没登记")
            continue
        if row.get("decision") == "E" and not row.get("reason_code"):
            problems.append(f"{where} 判 E 但没写原因代码")
        if row.get("decision") == "E" and not str(row.get("reason_note") or "").strip():
            problems.append(f"{where} 判 E 但说明为空")
        if is_unreviewed_suspect(row):
            msg = f"{where} 尚未完成内容复核（{row.get('reason_code')}），请读内容后改判 A/D/E"
            (problems if getattr(args, "require_reviewed", False) else warnings).append(msg)
        if row.get("decision") in {"A", "D"}:
            path = file_of(record, row, roots, archives)
            try:
                stat = os.stat(long_path(path))
            except OSError:
                problems.append(f"{where} 文件不在：{path}")
                continue
            entry = None
            for root_text in ([roots[row["root"]]] if row["root"] in roots
                              else [str(record / SCREEN_UNPACKED / ((archives.get(row.get("archive_item_id")) or {}).get("unpacked_to") or ""))]):
                entry = cache.get(f"{Path(root_text)}|{row['relpath']}")
            if entry and entry[0] == stat.st_size and entry[1] == stat.st_mtime_ns:
                sha = entry[2]
            else:
                sha = hash_file(path)[0]
            if sha != row.get("source_hash"):
                problems.append(f"{where} 内容变了，重新运行 scan")
    listed = {(r["root"], r["relpath"].casefold()) for r in rows if r.get("reason_code") != "source_missing"}
    for alias, root in roots.items():
        try:
            files = walk(Path(root))
        except PathProblem as exc:
            problems.append(str(exc))
            continue
        problems += [f"没登记的文件：{alias}/{relpath}" for relpath, _, _ in files if (alias, relpath.casefold()) not in listed]
    unreviewed = sum(1 for r in rows if r.get("reason_code") != "source_missing" and is_unreviewed_suspect(r))
    emb_audit = read_json(record / EMBEDDED_AUDIT, {})
    emb_suspects = emb_audit.get("all_suspects") or []
    for s in emb_suspects:
        msg = f"旧初筛包 {s['item_id']}（{s['relpath']}）原判 A 但命中规则 {s['reason_code']}，请读内容后用 apply 确认 A/D/E"
        (problems if getattr(args, "require_reviewed", False) else warnings).append(msg)
    print(json.dumps({"verified": not problems, "problems": problems[:200], "warnings": warnings,
                      "unreviewed_suspects": unreviewed, "unreviewed_embedded_suspects": len(emb_suspects)}, ensure_ascii=False))
    return 0 if not problems else 1


def write_summary(record: Path) -> None:
    rows, settings = read_screen_rows(record), read_json(record / SCREEN_SETTINGS, {})
    roots = settings.get("roots", {})
    by_id = {r["item_id"]: r for r in rows}
    live = [r for r in rows if r.get("reason_code") != "source_missing"]
    counts = Counter(r["decision"] for r in live)
    kinds = Counter((r["decision"], r["asset_kind"]) for r in live)
    archives = [r for r in live if r["asset_kind"] == "archive" and r["root"] != SCREEN_UNPACKED]
    legacy = read_json(record / LEGACY_FILE, {})
    warnings = read_json(record / f"{AUDIT}/warnings.json", [])
    missing = [r for r in rows if r.get("reason_code") == "source_missing"]
    lines = [
        f"# 初筛说明：{settings.get('project_id', '')} {settings.get('company', '')}", "",
        "> 由 screen_sources.py 根据 初筛清单.csv 自动生成，不要手改；要改判断，改 CSV 的“类别 / 业务标签 / 识别文字 / 原因代码 / 说明”五列，"
        "并在“判断方”写 human，然后运行 `screen_sources.py summary`。", "",
        f"- 扫描时间：{settings.get('scanned_at', '')}",
        *[f"- 原始资料 {alias}：{root}" for alias, root in roots.items()], "",
        "## 总览", "",
        "| 类别 | 文件数 | 其中文档 | 图片 | 视频/音频 | 压缩包 | 其他 |", "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for decision, label in (("A", "A 纳入"), ("D", "D 待定"), ("E", "E 排除")):
        lines.append(f"| {label} | {counts[decision]} | {kinds[(decision, 'document')]} | {kinds[(decision, 'image')]} | "
                     f"{kinds[(decision, 'video')] + kinds[(decision, 'audio')]} | {kinds[(decision, 'archive')]} | {kinds[(decision, 'other')]} |")
    emb_audit = read_json(record / EMBEDDED_AUDIT, {})
    if emb_audit.get("packages"):
        ec = emb_audit.get("total_effective_counts") or emb_audit.get("total_counts") or {}
        lines += [
            "", "### 合并总览（原位扫描 + 已有初筛包，整体汇报口径）", "",
            "| 类别 | 原位扫描 | 已有初筛包（现行） | 整体合计 |",
            "| --- | --- | --- | --- |",
            f"| A 纳入 | {counts['A']} | {ec.get('A', 0)} | {counts['A'] + ec.get('A', 0)} |",
            f"| B 待清理（旧包） | 0 | {ec.get('B', 0)} | {ec.get('B', 0)} |",
            f"| C 知识点（旧包） | 0 | {ec.get('C', 0)} | {ec.get('C', 0)} |",
            f"| D 待定 | {counts['D']} | {ec.get('D', 0)} | {counts['D'] + ec.get('D', 0)} |",
            f"| E 排除 | {counts['E']} | {ec.get('E', 0)} | {counts['E'] + ec.get('E', 0)} |",
        ]
    excluded_rows = [r for r in live if r["decision"] == "E"]
    excluded = Counter(r["reason_code"] for r in excluded_rows)
    ask_map = read_json(record / ASK_CLIENT, {})
    archives_map = read_json(record / ARCHIVES_FILE, {})
    lines += ["", "## E 类排除原因", "", "| 原因 | 代码 | 文件数 |", "| --- | --- | --- |"]
    lines += [f"| {REASON_LABELS.get(code, code)} | {code} | {n} |" for code, n in excluded.most_common()]
    if excluded_rows:
        noise_codes = {
            "system_file", "temp_file", "empty_file", "program_file", "program_archive",
            "empty_archive", "archive_already_extracted", "duplicate_archive",
            "duplicate_in_source", "unpacked_archive", "embedded_package_archive",
        }
        biz_e = [r for r in excluded_rows if r["reason_code"] not in noise_codes]
        noise_e = [r for r in excluded_rows if r["reason_code"] in noise_codes]
        lines += ["", f"### E 类排除文件明细（共 {len(excluded_rows)} 份，完整清单见 [初筛清单.csv]({path_uri(record / SCREEN_CSV)})）", ""]
        if biz_e:
            lines.append(f"- **业务/内容排除（{len(biz_e)} 份，建议扫一眼确认无误杀）**：")
            for r in biz_e[:50]:
                fpath = file_of(record, r, roots, archives_map)
                note = f" {r['reason_note']}" if r.get("reason_note") else ""
                lines.append(
                    f"  - {r['item_id']} | {place_of(r, by_id, roots)} | {REASON_LABELS.get(r['reason_code'], r['reason_code'])}{note}"
                    f" | [打开原件]({path_uri(fpath)})（`{fpath}`）"
                )
            if len(biz_e) > 50:
                lines.append(f"  - …其余 {len(biz_e) - 50} 份见 初筛清单.csv")
        if noise_e:
            lines.append(f"- **系统/临时/重复/空文件等技术排除（{len(noise_e)} 份）**：")
            for r in noise_e[:15]:
                note = f" {r['reason_note']}" if r.get("reason_note") else ""
                lines.append(
                    f"  - {r['item_id']} | {place_of(r, by_id, roots)} | {REASON_LABELS.get(r['reason_code'], r['reason_code'])}{note}"
                )
            if len(noise_e) > 15:
                lines.append(f"  - …其余 {len(noise_e) - 15} 份见 初筛清单.csv")
    pending = [r for r in live if r["decision"] == "D"]
    lines += ["", f"## D 类待定（{len(pending)} 个）", ""]
    pending_lines = []
    for r in pending:
        cus_q = ask_map.get(r["item_id"])
        cus_suffix = f" | 转CUS：{cus_q}" if cus_q else ""
        fpath = file_of(record, r, roots, archives_map)
        open_link = f" | [打开原件]({path_uri(fpath)})（`{fpath}`）"
        pending_lines.append(
            f"- {r['item_id']} | {place_of(r, by_id, roots)} | {REASON_LABELS.get(r['reason_code'], r['reason_code'])} "
            f"{r.get('reason_note', '')}{cus_suffix}{open_link}".rstrip()
        )
    lines += pending_lines or ["无"]
    media_plain = [r for r in live if r["decision"] == "A" and r["asset_kind"] in {"image", "video", "audio"} and r.get("needs_ocr") != "是"]
    media_ocr = [r for r in live if r["decision"] == "A" and r["asset_kind"] == "image" and r.get("needs_ocr") == "是"]
    if media_plain or media_ocr:
        plain_imgs = sum(1 for r in media_plain if r["asset_kind"] == "image")
        plain_av = len(media_plain) - plain_imgs
        top_folders = Counter((place_of(r, by_id, roots).split("/", 1)[0] if "/" in place_of(r, by_id, roots) else "根目录")
                              for r in media_plain)
        folder_hint = "、".join(f"{k}({v})" for k, v in top_folders.most_common(6))
        lines += ["", "## 图片与音视频素材分工", ""]
        lines.append(f"- **纯配图/音视频素材（不识别文字）**：图片 {plain_imgs} 张、音视频 {plain_av} 个"
                     + (f"（主要分布：{folder_hint}）" if folder_hint else "")
                     + "。默认留在原始资料原位，建库时只登记进 `90_素材` 供建站/配图使用。")
        if media_ocr:
            lines.append(f"- **需识别文字的图片（{len(media_ocr)} 张，`needs_ocr=是`）**：阶段 2 将由 AI 识字提取正文入库（原图同步登记进 `90_素材`）：")
            for r in media_ocr[:30]:
                fpath = file_of(record, r, roots, archives_map)
                lines.append(f"  - {r['item_id']} | {place_of(r, by_id, roots)}"
                             + (f" | {r['reason_note']}" if r.get("reason_note") else "")
                             + f" | [打开原件]({path_uri(fpath)})（`{fpath}`）")
            if len(media_ocr) > 30:
                lines.append(f"  - …其余 {len(media_ocr) - 30} 张见 初筛清单.csv")
        else:
            lines.append("- **需识别文字的图片**：0 张。如有证书、参数表截图、带字详情图需要把文字收进知识库，请在阶段 1 确认时直接说明对应文件夹或文件名。")
    lines += ["", f"## 压缩包（{len(archives)} 个）", "", "| 编号 | 位置 | 处理 | 说明 |", "| --- | --- | --- | --- |"]
    lines += [f"| {r['item_id']} | {place_of(r, by_id, roots)} | {r['decision']} {REASON_LABELS.get(r['reason_code'], r['reason_code'])} | {r.get('reason_note', '')} |"
              for r in archives]
    old_dirs = [d for entry in read_json(record / ARCHIVES_FILE, {}).values() for d in entry.get("old_unpacked", [])]
    if old_dirs:
        lines += ["", "压缩包内容变过，旧的解压结果保留在：" + "、".join(f"{SCREEN_UNPACKED}\\{d}" for d in old_dirs)]
    embedded_pkgs = settings.get("embedded_packages") or []
    if embedded_pkgs:
        lines += ["", f"## 自动发现的已有初筛包（{len(embedded_pkgs)} 个）", "",
                  "以下初筛包混放在原始资料目录中（含压缩包形态），建库时会自动作为叠加初筛包并入；阶段 0 已按当前规则对其 A/B/C/D/E 进行复核：", ""]
        pkg_stats = {p["path"]: p for p in (emb_audit.get("packages") or [])}
        for p in embedded_pkgs:
            st = pkg_stats.get(p)
            if st:
                oc = st.get("counts", {})
                ec = st.get("effective_counts", oc)
                lines.append(
                    f"- {p}（原判：A {oc.get('A', 0)} / B {oc.get('B', 0)} / C {oc.get('C', 0)} / D {oc.get('D', 0)} / E {oc.get('E', 0)}；"
                    f"复核后现行：A {ec.get('A', 0)} / B {ec.get('B', 0)} / C {ec.get('C', 0)} / D {ec.get('D', 0)} / E {ec.get('E', 0)}；"
                    f"新规则标疑旧 A 类 {st.get('suspect_count', 0)} 份）"
                )
            else:
                lines.append(f"- {p}")
        emb_suspects = emb_audit.get("all_suspects") or []
        if emb_suspects:
            lines += ["", f"### 已有初筛包中被新规则标疑的旧 A 类文件（{len(emb_suspects)} 份，需复核确认）", ""]
            for s in emb_suspects[:30]:
                fpath = Path(s["path"]) if s.get("path") else Path(s["package"]) / s["relpath"]
                lines.append(
                    f"- {s['item_id']} | {s['relpath']} | 建议 {s['suggested_decision']}/{s['reason_code']} {s.get('reason_note', '')}"
                    f" | [打开原件]({path_uri(fpath)})（`{fpath}`）"
                )
            if len(emb_suspects) > 30:
                lines.append(f"- …其余 {len(emb_suspects) - 30} 份见 {EMBEDDED_AUDIT}")
    if legacy:
        lines += ["", "## 编号沿用", "", f"- 旧初筛包：{'；'.join(settings.get('legacy_packages', []))}",
                  f"- 沿用旧编号 {legacy.get('matched', 0)} 个（旧包共 {legacy.get('legacy_assets', 0)} 项）"]
        lines += [f"- {c}" for c in legacy.get("conflicts", [])]
    if missing:
        lines += ["", f"## 原文件已不在（{len(missing)} 个）", ""] + [f"- {r['item_id']} | {place_of(r, by_id, roots)}" for r in missing]
    if warnings:
        lines += ["", "## 提醒", ""] + [f"- {w}" for w in warnings]
    write_atomic(record / SUMMARY, "\n".join(lines) + "\n")


def summary(args: argparse.Namespace) -> int:
    record = canonical_path(args.record)
    record_rows(record)
    write_summary(record)
    print(json.dumps({"summary": str(record / SUMMARY)}, ensure_ascii=False))
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("scan", help="登记原始资料、按规则初筛、处理压缩包")
    one.add_argument("--source", action="append", default=[], help="原始资料目录；可重复")
    one.add_argument("--record", required=True, help="初筛记录目录，如 \\\\服务器\\共享\\SEO-Runs\\<项目>\\02_初筛记录")
    one.add_argument("--project-id", default="", help="P-xxx；共享盘有发号机时写 auto 自动领全公司唯一号（ADR-0004）")
    one.add_argument("--company", default="")
    one.add_argument("--claim-root", default="", help="发号机目录，如 \\\\服务器\\共享\\_发号机")
    one.add_argument("--progress-root", default="", help="本组进度卡目录 <组>\\_进度，记进项目卡，单库建库也写进度卡")
    one.add_argument("--group", default="", help="组名，记进项目卡")
    one.add_argument("--owner", default="", help="负责优化师，记进项目卡")
    one.add_argument("--vault-root", default="", help="知识库分组目录：同客户已有老库时沿用老号")
    one.add_argument("--legacy-package", action="append", default=[], help="旧初筛包，沿用它的编号；可重复")
    one.add_argument("--max-zip-gb", type=float, default=5.0, help="单个压缩包最多解出多少 GB")
    one.add_argument("--config", help="kb-config.json，读 drive_mappings")
    one = commands.add_parser("brief", help="给 Agent 的精简视图")
    one.add_argument("--record", required=True)
    one.add_argument("--out")
    one.add_argument("--snippets", help="可选：把必须读内容复核的文件前几页/前几千字导出到该本地文件")
    one.add_argument("--no-thumbs", action="store_true", help="不生成“像扫描页的图片”拼图（默认生成，最多 5 张）")
    one = commands.add_parser("sniff", help="看几份文件的开头（前几页或前几千字）")
    one.add_argument("--record", required=True)
    one.add_argument("--id", action="append", required=True)
    one.add_argument("--render-first-page", action="store_true", help="无文字层扫描 PDF 时额外输出第 1 页低清 PNG 缩略图供轻量视觉 AI 分流")
    one.add_argument("--thumb-dir", help="可选：首页缩略图输出目录（默认写入 审计记录/sniff-thumbs）")
    one = commands.add_parser("apply", help="写回 Agent 的判断")
    one.add_argument("--record", required=True)
    one.add_argument("--decisions", required=True, help="每行一个 JSON 的判断文件")
    one = commands.add_parser("check", help="核对记录和文件")
    one.add_argument("--record", required=True)
    one.add_argument("--require-reviewed", action="store_true", help="存在未复核的 suspect_* 项时返回校验不通过")
    one = commands.add_parser("summary", help="重新生成 初筛说明.md")
    one.add_argument("--record", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return {"scan": scan, "brief": brief, "sniff": sniff, "apply": apply, "check": check, "summary": summary}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
