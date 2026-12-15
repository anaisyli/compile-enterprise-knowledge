#!/usr/bin/env python3
"""Extend API client: key checks, a free key check, and parsing chosen pages of one PDF/image.

Standard library only, matching reducto_client.py. The key is read from EXTEND_API_KEY and is never
written to a project, a log, or a status file.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from reducto_client import make_test_pdf, page_ranges


KEY_ENV = "EXTEND_API_KEY"
DEFAULT_API_BASE = "https://api.extend.ai"
API_VERSION = "2026-02-09"
KEY_PAGE = "https://www.extend.ai/"
PRICING_PAGE = "https://www.extend.ai/pricing"
RETRY_DELAYS = (2.0, 5.0)
MODEL = "extend-parse"

FIGURE_BLOCKS = {"figure", "image", "picture", "diagram"}
SKIP_BLOCKS = {"page_number", "page-number"}

FAILURE_LABELS = {
    "credential-missing": "没有读取到 Extend API Key",
    "credential-invalid": "API Key 无效或已撤销",
    "quota-or-rate-limit": "额度不足或频率限制",
    "sandbox-network-permission": "当前 AI 工具没有联网权限",
    "temporary-network-or-service": "临时网络或服务故障",
    "api-or-file-processing": "Extend 处理这个文件失败",
    "local-workflow": "本地输入或路径问题",
}
FAILURE_ACTIONS = {
    "credential-missing": f"双击 Skill 根目录的「安装向导」点「绑定 Key」（或运行 scripts/setup_extend.cmd）配置 API Key（在 {KEY_PAGE} 用公司域名/学校域名邮箱注册并创建），然后完全重启 AI 工具。",
    "credential-invalid": "Key 可能被撤销或复制不完整。在 Extend 后台（Home 右上角或左侧 Developers → + Create new key）重新创建后在安装向导里点「更新 Key」，再完全重启 AI 工具。",
    "quota-or-rate-limit": f"到 {KEY_PAGE} 查看剩余额度（新号送 10,000 credits，价格见 {PRICING_PAGE}）；这不是 Key 坏了，不要重新配置。",
    "sandbox-network-permission": "在 AI 工具弹出的权限窗口里允许这条命令联网后重试；不要更换 Key。",
    "temporary-network-or-service": "稍后重试，最多 2 次；仍失败可切换 Reducto 或免费 MinerU。",
    "api-or-file-processing": "核对文件是否损坏、加密或过大；连续失败就改用 Reducto、MinerU 或 AI 看图。",
    "local-workflow": "修正输入路径或参数后重试。",
}


class ExtendError(RuntimeError):
    def __init__(self, message: str, stage: str, *, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.stage = stage
        self.status = status
        self.retryable = retryable


def resolve_key() -> str | None:
    return os.environ.get(KEY_ENV, "").strip() or None


def classify_failure(exc: ExtendError) -> str:
    text = str(exc).casefold()
    if exc.stage == "key-check":
        return "credential-missing"
    if "winerror 10013" in text or "访问套接字" in text:
        return "sandbox-network-permission"
    if exc.status in {401, 403} or "invalid api key" in text or "unauthorized" in text:
        return "credential-invalid"
    if exc.status in {402, 429} or any(word in text for word in ("credit", "quota", "insufficient", "rate limit")):
        return "quota-or-rate-limit"
    if exc.retryable:
        return "temporary-network-or-service"
    if exc.stage in {"upload", "parse", "poll", "result"}:
        return "api-or-file-processing"
    return "local-workflow"


def failure_report(exc: ExtendError) -> dict:
    kind = classify_failure(exc)
    return {
        "ok": False,
        "failure_type": kind,
        "failure_label": FAILURE_LABELS[kind],
        "failure_stage": exc.stage,
        "error": str(exc),
        "next_action": FAILURE_ACTIONS[kind],
    }


def _multipart_file(field: str, filename: str, data: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = f"----ExtendBoundary{uuid.uuid4().hex}"
    safe_name = filename.replace('"', "_")
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head + data + tail, f"multipart/form-data; boundary={boundary}"


class ExtendApi:
    def __init__(self, key: str, base_url: str = DEFAULT_API_BASE, api_version: str = API_VERSION,
                 request_timeout: int = 120):
        self.key = key
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self.request_timeout = request_timeout

    def _headers(self, content_type: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Accept": "application/json",
            "x-extend-api-version": self.api_version,
        }
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _call(self, method: str, path: str, payload: dict | bytes | None = None, *,
              content_type: str | None = None, stage: str = "api", retry: bool | None = None,
              timeout: int | None = None) -> dict:
        if isinstance(payload, dict):
            data: bytes | None = json.dumps(payload).encode("utf-8")
            ctype = content_type or "application/json"
        else:
            data = payload
            ctype = content_type
        headers = self._headers(ctype)
        delays = RETRY_DELAYS if (method in {"GET", "DELETE"} if retry is None else retry) else ()
        last: ExtendError | None = None
        for attempt in range(len(delays) + 1):
            try:
                req = Request(self.base_url + path, data=data, headers=headers, method=method)
                with urlopen(req, timeout=timeout or self.request_timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw.strip() else {}
            except HTTPError as exc:
                detail = exc.read(4096).decode("utf-8", "replace")
                try:
                    body = json.loads(detail)
                    err = body.get("error") if isinstance(body.get("error"), dict) else {}
                    detail = err.get("message") or body.get("message") or body.get("detail") or detail
                except (json.JSONDecodeError, AttributeError):
                    pass
                last = ExtendError(
                    f"HTTP {exc.code}：{str(detail)[:300]}",
                    stage,
                    status=exc.code,
                    retryable=exc.code in {408, 409, 429} or exc.code >= 502,
                )
                if not last.retryable:
                    raise last from exc
            except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                last = ExtendError(f"Extend API 连接失败：{exc}", stage, retryable=True)
            if attempt < len(delays):
                time.sleep(delays[attempt])
        raise last  # type: ignore[misc]

    def check_key(self) -> None:
        """Free check: lists at most one file. 200 means reachable and the key is valid."""
        self._call("GET", "/files?maxPageSize=1", stage="key-online")

    def upload(self, path: Path) -> str:
        """Upload one local file via multipart /files/upload and return its file ID."""
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body, header_ctype = _multipart_file("file", path.name, path.read_bytes(), ctype)
        resp = self._call("POST", "/files/upload", body, content_type=header_ctype, stage="upload", retry=True, timeout=600)
        file_obj = resp.get("file") if isinstance(resp.get("file"), dict) else resp
        file_id = file_obj.get("id") or resp.get("fileId") or resp.get("id")
        if not file_id:
            raise ExtendError("Extend 没有返回文件 ID", "upload")
        return str(file_id)

    def submit(self, file_id: str, pages: list[int] | None) -> tuple[str, dict | None]:
        """Submit an async parse run. Returns (run_id, immediate_result_or_None)."""
        config: dict = {"chunkingOptions": {"chunkingStrategy": {"type": "page"}}}
        if pages:
            config["advancedOptions"] = {"pageRanges": page_ranges(pages)}
        payload = {"file": {"id": file_id}, "config": config}
        resp = self._call("POST", "/parse_runs", payload, stage="parse", retry=False)
        run_obj = resp.get("parseRun") if isinstance(resp.get("parseRun"), dict) else resp
        run_id = run_obj.get("id")
        if not run_id:
            raise ExtendError("Extend 没有返回解析任务编号", "parse")
        status = str(run_obj.get("status") or "").upper()
        if status == "PROCESSED" and isinstance(run_obj.get("output"), dict):
            return str(run_id), run_obj
        return str(run_id), None

    def wait(self, run_id: str, timeout: int) -> dict:
        deadline, interval = time.monotonic() + timeout, 2.0
        while True:
            resp = self._call("GET", f"/parse_runs/{quote(run_id, safe='')}", stage="poll")
            run_obj = resp.get("parseRun") if isinstance(resp.get("parseRun"), dict) else resp
            status = str(run_obj.get("status") or "").upper()
            if status in {"PROCESSED", "COMPLETED", "SUCCEEDED"}:
                return run_obj
            if status in {"FAILED", "ERROR", "CANCELLED"}:
                reason = run_obj.get("failureReason") or run_obj.get("failureMessage") or run_obj.get("error") or run_obj
                raise ExtendError(f"Extend 解析失败：{reason}", "poll")
            if time.monotonic() >= deadline:
                raise ExtendError(f"等待 Extend 超过 {timeout} 秒", "poll", retryable=True)
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            interval = min(interval * 1.5, 15.0)

    def delete_upload(self, file_id: str) -> str:
        try:
            self._call("DELETE", f"/files/{quote(file_id, safe='')}", stage="cleanup")
            return "deleted"
        except ExtendError:
            return "failed"


def by_page(chunks: list[dict]) -> dict[int, dict]:
    """Group Extend chunks/blocks per 1-based source page, keeping figure descriptions apart from text."""
    pages: dict[int, dict] = {}
    for idx, chunk in enumerate(chunks, start=1):
        meta = chunk.get("metadata") or {}
        pr = meta.get("pageRange") or {}
        default_page = pr.get("start") if isinstance(pr.get("start"), int) else idx
        blocks = chunk.get("blocks") or []
        if blocks:
            for block in blocks:
                content = (block.get("content") or "").strip()
                if not content:
                    continue
                btype = str(block.get("type") or "text").strip().casefold()
                if btype in SKIP_BLOCKS:
                    continue
                page = block.get("page")
                if not isinstance(page, int):
                    bmeta = block.get("metadata") or {}
                    bpr = bmeta.get("pageRange") or {}
                    page = bpr.get("start") if isinstance(bpr.get("start"), int) else default_page
                entry = pages.setdefault(page, {"text": [], "figures": [], "low_confidence": 0})
                if btype in FIGURE_BLOCKS:
                    entry["figures"].append(content)
                else:
                    entry["text"].append(content)
        else:
            content = (chunk.get("content") or "").strip()
            if content:
                entry = pages.setdefault(default_page, {"text": [], "figures": [], "low_confidence": 0})
                entry["text"].append(content)
    return pages


def client_from_env(api_base: str | None = None) -> ExtendApi:
    key = resolve_key()
    if not key:
        raise ExtendError(f"没有读取到 {KEY_ENV}", "key-check")
    return ExtendApi(
        key,
        api_base or os.environ.get("EXTEND_API_BASE", DEFAULT_API_BASE),
        os.environ.get("EXTEND_API_VERSION", API_VERSION),
    )


def parse_pages(api: ExtendApi, source: Path, pages: list[int] | None, timeout: int = 1800) -> dict:
    """Upload one PDF/image, parse chosen 1-based pages, and delete the uploaded file."""
    if not source.is_file():
        raise ExtendError(f"输入文件不存在：{source}", "input-check")
    file_id = api.upload(source)
    try:
        run_id, immediate = api.submit(file_id, pages)
        run_obj = immediate if immediate is not None else api.wait(run_id, timeout)
        output = run_obj.get("output") or {}
        chunks = output.get("chunks") or []
    finally:
        cleaned = api.delete_upload(file_id)
    usage = run_obj.get("usage") or {}
    parsed = by_page(chunks)
    return {
        "job_id": run_id,
        "pages": parsed,
        "num_pages": usage.get("credits") or len(parsed),
        "credits": usage.get("credits"),
        "upload_cleanup": cleaned,
    }


def probe() -> dict:
    key = resolve_key()
    return {
        "ok": bool(key),
        "message": "已读取 Extend API Key" if key else f"没有读取到 {KEY_ENV}，请先双击 Skill 根目录的「安装向导」配置（或运行 scripts/setup_extend.cmd）",
    }


def health_check(parse: bool = False, api: ExtendApi | None = None) -> dict:
    """Without --parse: free key check. With it: parse page 2 of a harmless 3-page PDF end to end."""
    try:
        api = api or client_from_env()
        api.check_key()
        if not parse:
            return {"ok": True, "message": "Key 有效，Extend API 可以连上（未消耗额度）"}
        marker = f"EXTEND CHECK {uuid.uuid4().hex[:6].upper()}"
        with tempfile.TemporaryDirectory(prefix="extend-health-") as temp:
            pdf = Path(temp) / "extend_health_check.pdf"
            make_test_pdf(pdf, ["Page one, no customer data.", marker, "Page three, no customer data."])
            result = parse_pages(api, pdf, [2], timeout=600)
        text = "\n".join(result["pages"].get(2, {}).get("text", []))
        if marker not in text.upper():
            raise ExtendError(f"在线测试返回的内容和测试文件对不上（拿到的页：{sorted(result['pages'])}）", "result")
        cleanup = {"deleted": "测试文件已从 Extend 删除", "failed": "测试文件删除失败，请在 Extend 后台按需清理"}[result["upload_cleanup"]]
        return {"ok": True, "message": f"Key、上传、解析、按页取结果均正常；{cleanup}", "pages_billed": result["num_pages"]}
    except ExtendError as exc:
        return failure_report(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Extend API：检查 Key、在线自检、解析一个 PDF 的指定页")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe", help="只在本机检查 Key，不联网")
    health = sub.add_parser("health-check", help="联网检查 Key（免费）；加 --parse 再解析一页测试 PDF")
    health.add_argument("--parse", action="store_true")
    one = sub.add_parser("parse", help="解析一个 PDF，把按页结果写成 JSON")
    one.add_argument("--input", type=Path, required=True)
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--pages", help="页码，例如 1,3-5；不写就是整份")
    args = parser.parse_args()
    if args.command == "probe":
        report = probe()
    elif args.command == "health-check":
        report = health_check(args.parse)
    else:
        pages = None
        if args.pages:
            pages = []
            for part in args.pages.split(","):
                first, _, last = part.strip().partition("-")
                pages.extend(range(int(first), int(last or first) + 1))
        try:
            result = parse_pages(client_from_env(), args.input.resolve(), pages)
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            report = {"ok": True, "out": str(args.out.resolve()), "pages": sorted(result["pages"]), "credits": result["credits"]}
        except ExtendError as exc:
            report = failure_report(exc)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else (3 if report.get("failure_type") in {"temporary-network-or-service", "sandbox-network-permission"} else 2)


if __name__ == "__main__":
    sys.exit(main())
