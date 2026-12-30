"""Inputs consumed by a completed build and its publishing receipt."""

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from kb_common import (MANIFEST_NAME, SCREEN_CSV, SCREEN_SETTINGS, asset_file, canonical_path, file_extension, has_file,
                       is_screen_record, load_json, load_jsonl, load_package, long_path, sha256_file)
from routing import media_kind

PIPELINE_CHECKPOINT = "pipeline-checkpoint.json"
VERIFY_REPORT = "校验结果.json"
RECEIPT_PATH = "05_数据与审核/50_运行记录/compile-enterprise-knowledge-receipt.json"
ROUTING_KEYS = (
    "ask_client", "categories", "client_answer_confirmations", "client_answers", "client_answers_units",
    "d_drop", "d_keep", "doc_roles", "doc_titles", "drawing_items", "excluded_items", "header_map",
    "fact_images", "media_holds", "no_ocr_items", "not_drawing_items", "own_terms", "route_overrides", "sample_review",
    "separate_format_items", "sheet_columns", "websites",
)


def file_digest(path: Path) -> str | None:
    return sha256_file(path) if path.is_file() else None


def stable_json_digest(path: Path, *, jsonl: bool = False) -> str | None:
    if not path.is_file():
        return None
    value = load_jsonl(path) if jsonl else load_json(path)

    def normalize(item):
        if isinstance(item, list):
            return [normalize(child) for child in item]
        if isinstance(item, dict):
            return {key: (Path(child).name if key == "image" and isinstance(child, str) else normalize(child))
                    for key, child in item.items()}
        return item

    payload = json.dumps(normalize(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def package_digests(packages: list[Path]) -> dict[str, str | None]:
    def digest(path: Path) -> str | None:
        if is_screen_record(path):
            return hashlib.sha256(f"{file_digest(path / SCREEN_CSV)}|{file_digest(path / SCREEN_SETTINGS)}".encode()).hexdigest()
        return file_digest(path / MANIFEST_NAME)

    return {str(canonical_path(path)): digest(Path(path)) for path in packages}


STAT_ONLY_EXTENSIONS = {".dwg", ".dxf", ".step", ".stp", ".igs", ".iges", ".zip", ".rar", ".7z"}


def _use_stat_digest(asset: dict) -> bool:
    """Media, design, CAD, and archive binaries use fast stat metadata instead of full SMB SHA-256."""
    if media_kind(asset) is not None:
        return True
    return file_extension(asset.get("display_name") or asset.get("path") or "") in STAT_ONLY_EXTENSIONS


def stat_digest(path: Path) -> str | None:
    target = Path(long_path(path))
    try:
        if not target.is_file():
            return None
        st = target.stat()
        return f"stat:{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return None


def asset_input_digest(package: Path, asset: dict) -> tuple[str, str | None]:
    key, digest, _ = _asset_input_digest(package, asset, None)
    return key, digest


# Full SHA-256 of every copied original is re-read over SMB by run_pipeline, verify_kb,
# publish_vault and kb_next. The cache keeps the hash of a file whose size and mtime are
# unchanged, so only changed files are read again. It lives in the local build directory.
INPUT_DIGEST_CACHE = "input-digest-cache.json"
_CACHE_VERSION = 1


def _asset_input_digest(package: Path, asset: dict, cache: dict[str, list] | None
                        ) -> tuple[str, str | None, tuple[str, list] | None]:
    source = asset_file(package, asset)
    key = f"{package}::asset:{asset['item_id']}"
    try:
        if _use_stat_digest(asset):
            return key, stat_digest(source), None
        target = Path(long_path(source))
        if not target.is_file():
            return key, None, None
        if cache is None:
            return key, sha256_file(source), None
        st = target.stat()
        name = str(source)
        known = cache.get(name)
        if isinstance(known, list) and len(known) == 3 and known[0] == st.st_size and known[1] == st.st_mtime_ns:
            return key, known[2], (name, known)
        digest = sha256_file(source)
        return key, digest, (name, [st.st_size, st.st_mtime_ns, digest])
    except OSError:
        return key, None, None


def _load_digest_cache(path: Path) -> dict[str, list]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != _CACHE_VERSION or not isinstance(data.get("files"), dict):
        return {}
    return data["files"]


def _write_digest_cache(path: Path, files: dict[str, list]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(json.dumps({"version": _CACHE_VERSION, "files": files}, ensure_ascii=False),
                             encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)  # A cache that cannot be written only costs speed.


def package_input_digests(packages: list[Path], cache_path: Path | None = None,
                          update_cache: bool = False) -> dict[str, str | None]:
    """Hash copied source files and package sidecars consumed outside the manifest.

    With ``cache_path`` a file whose size and mtime match the cache reuses its recorded hash.
    Only a caller holding the run lock that may write (run_pipeline, verify_kb) passes
    ``update_cache=True``; read-only callers such as a publish dry-run leave the cache untouched."""
    digests: dict[str, str | None] = {}
    cache = _load_digest_cache(cache_path) if cache_path is not None else None
    seen: dict[str, list] = {}
    for raw in packages:
        package = canonical_path(raw)
        assets = [asset for asset in load_package(package)["assets"] if has_file(asset) and asset.get("item_id")]
        if str(package).startswith("\\\\") and len(assets) > 1:
            with ThreadPoolExecutor(max_workers=8) as workers:
                results = list(workers.map(lambda asset: _asset_input_digest(package, asset, cache), assets))
        else:
            results = [_asset_input_digest(package, asset, cache) for asset in assets]
        for key, digest, entry in results:
            digests[key] = digest
            if entry is not None:
                seen[entry[0]] = entry[1]
        if is_screen_record(package):
            continue  # A screening record has no triage, points or client workbook beside it.
        for relative in ("审计记录/triage-results.json", "C-知识点/knowledge-points.jsonl", "客户确认表.xlsx"):
            sidecar = package / relative
            try:
                digest = sha256_file(sidecar) if Path(long_path(sidecar)).is_file() else None
            except OSError:
                digest = None
            digests[f"{package}::file:{relative}"] = digest
    if cache_path is not None and update_cache and seen != cache:
        _write_digest_cache(cache_path, seen)
    return digests


def extracted_inputs(build: Path, mineru_dir: Path | None = None) -> dict:
    directories = {
        "mineru": mineru_dir or build / "mineru-units",
        "reducto": build / "reducto-units",
    }
    return {
        "ocr": {engine: {p.stem: sha256_file(p) for p in folder.glob("*.json")}
                for engine, folder in directories.items()},
        "page_check": {
            "todo": stable_json_digest(build / "page-check/todo.jsonl", jsonl=True),
            "plan": stable_json_digest(build / "page-check/plan.json"),
            "results": stable_json_digest(build / "page-check/results.json"),
        },
    }


def routing_inputs(build: Path, config: dict) -> dict:
    return {
        "settings": {key: config[key] for key in ROUTING_KEYS if key in config},
        "samples": file_digest(build / "sample-decisions.json"),
        "sheet_columns": file_digest(build / "cell-review/sheet-columns.json"),
        "website_pages": file_digest(build / "website/pages.json"),
    }


def curation_inputs(build: Path) -> dict[str, str]:
    return {p.relative_to(build).as_posix(): sha256_file(p)
            for name in ("page.md", "ledger.jsonl") for p in (build / "curation").glob(f"*/{name}")}


def planned_outputs(run: Path, build_stage: str) -> dict[str, Path]:
    """Files a publish would write, excluding preserved curated pages in a source-only build."""
    from publish_vault import planned_files

    files = planned_files(run)
    if build_stage in {"sources_only", "light"}:
        formal = "03_正式知识/10_客户知识/"
        files = {key: path for key, path in files.items() if not key.startswith(formal)}
    return files


def output_digests(run: Path, build_stage: str) -> dict[str, str]:
    return {key: sha256_file(path) for key, path in planned_outputs(run, build_stage).items()}


def batch_id(config: dict) -> str | None:
    return (config.get("stage_authorization") or {}).get("batch_id")


def _package_key(path: str | Path, drive_mappings: dict[str, str] | None) -> str:
    return str(canonical_path(path, drive_mappings)).rstrip("\\/").casefold()


def unapproved_packages(config: dict, packages: dict[str, str | None]) -> bool:
    """True when stage 1 approved other screening packages or records than the ones about to be built.

    Paths are compared after drive mapping (K:\\ and \\\\server\\share name the same folder), so only a
    real content change counts. No authorization at all (older runs, tests, manual use) never blocks."""
    approved = (config.get("stage_authorization") or {}).get("packages")
    if not approved:
        return False
    mappings = config.get("drive_mappings")
    approved_norm = {_package_key(key, mappings): value for key, value in approved.items()}
    current_norm = {_package_key(key, mappings): value for key, value in packages.items()}
    return approved_norm != current_norm


def stale_routes(build: Path, scope: dict, config: dict) -> list[str]:
    """Files approved for this OCR batch that the current routes.json does not describe.

    Empty when routes.json is fresh. ``["routes.json"]`` when it does not exist at all."""
    path = build / "routes.json"
    if not path.is_file():
        return ["routes.json"]
    if not scope.get("batch_scoped"):
        return []
    routes = load_json(path)
    excluded = set(config.get("excluded_items") or [])
    hashes = scope.get("approved_source_hashes") or {}
    stale = []
    for item_id in scope.get("approved_item_ids") or []:
        if item_id in excluded:
            continue
        route = routes.get(item_id)
        expected = hashes.get(item_id)
        if route is None or (expected and route.get("source_hash") and route["source_hash"] != expected):
            stale.append(item_id)
    return stale


STALE_ROUTES_HINT = ("routes.json 不是最新的（缺少或对不上本批已批准的文件）。先运行 "
                     "run_pipeline.py --prepare-ocr（或完整 run_pipeline.py）刷新资料分流，再跑 OCR。")


def select_batch_ocr(entries: list[dict], scope: dict) -> tuple[list[dict], list[str]]:
    if not scope.get("batch_scoped"):
        return entries, []
    approved = set(scope.get("approved_item_ids") or [])
    return ([entry for entry in entries if entry["item_id"] in approved],
            sorted(entry["item_id"] for entry in entries if entry["item_id"] not in approved))
