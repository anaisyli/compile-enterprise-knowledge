#!/usr/bin/env python3
"""Check, before a long run, that the readers this skill uses work on this machine.

Each tool is tried for real: LibreOffice converts a small workbook it writes itself,
so a sandbox that blocks it shows up here, not halfway through a package.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from office import convert_office, find_converter


WORKBOOK = {
    "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
    "_rels/.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
    "xl/workbook.xml": '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S" sheetId="1" r:id="r1"/></sheets></workbook>',
    "xl/_rels/workbook.xml.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
    "xl/worksheets/sheet1.xml": '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>check</t></is></c></row></sheetData></worksheet>',
}


def libreoffice() -> dict[str, object]:
    path = find_converter()
    if not path:
        return {"ok": False, "found": None, "fix": "装 LibreOffice；装在别处时设置环境变量 LIBREOFFICE_PATH 指向 soffice.exe"}
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "check.xlsx"
        with zipfile.ZipFile(source, "w") as archive:
            for name, text in WORKBOOK.items():
                archive.writestr(name, text)
        start = time.time()
        try:
            convert_office(source, "ods", Path(folder) / "out", "check", 180)
        except Exception as exc:  # Report what went wrong, whatever it was.
            return {"ok": False, "found": path, "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                    "fix": "在沙盒里运行时，让 Codex 用“不受沙盒限制”的方式运行这一条，或者先在本机终端里跑一次提取；"
                           "也可以先把 .xls/.doc/.ppt 另存为 .xlsx/.docx/.pptx 再放进初筛包"}
    return {"ok": True, "found": path, "seconds": round(time.time() - start, 1)}


SMART_APP_CONTROL_FIX = ("Windows 的「智能应用控制」拦截了 PyMuPDF（不是每台电脑都开着）。打开 Windows 安全中心 → "
                         "应用和浏览器控制 → 智能应用控制设置 → 选「关闭」，再重新运行本自检；还不行请先找知识库专员")


def module(name: str, purpose: str) -> dict[str, object]:
    """Import the module for real: an installed module whose DLL is blocked must not pass."""
    if importlib.util.find_spec(name) is None:
        return {"ok": False, "purpose": purpose, "fix": f"python -m pip install {name}"}
    try:
        importlib.import_module(name)
    except (ImportError, OSError) as exc:
        return {"ok": False, "installed": True, "purpose": purpose, "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                "fix": SMART_APP_CONTROL_FIX if sys.platform == "win32" else f"python -m pip install --force-reinstall {name}"}
    return {"ok": True, "purpose": purpose}


def pymupdf() -> dict[str, object]:
    report = module("pymupdf", "画册按版面分栏读、附原页图、AI 读图")
    if not report["ok"]:
        return report
    try:
        import pymupdf as fitz  # type: ignore[import-not-found]
        with fitz.open() as document:
            page = document.new_page()
            page.insert_text((72, 72), "check")
            page.get_pixmap()
    except Exception as exc:  # Report what went wrong, whatever it was.
        return {**report, "ok": False, "installed": True, "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                "fix": "python -m pip install --force-reinstall pymupdf"}
    return report


WEB_READER_FIX = "可选：运行安装向导里的「网页补读」，或 python -m pip install playwright（会用电脑里的 Edge / Chrome）"


def web_reader() -> dict[str, object]:
    """Optional: Playwright re-reads websites a script builds in the browser (Adobe AEM and similar).
    Missing it never blocks a build; such pages are listed for the specialist instead."""
    purpose = "读浏览器现拼的官网（可选，不装也能建库）"
    if importlib.util.find_spec("playwright") is None:
        return {"ok": False, "optional": True, "purpose": purpose, "fix": WEB_READER_FIX}
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        with sync_playwright() as playwright:
            for channel in ("msedge", "chrome", None):
                try:
                    browser = playwright.chromium.launch(headless=True, **({"channel": channel} if channel else {}))
                except Exception:  # Try the next installed browser.
                    continue
                browser.close()
                return {"ok": True, "optional": True, "purpose": purpose, "browser": channel or "chromium"}
    except Exception as exc:  # Report what went wrong, whatever it was.
        return {"ok": False, "optional": True, "installed": True, "purpose": purpose,
                "error": f"{type(exc).__name__}: {str(exc)[:300]}", "fix": WEB_READER_FIX}
    return {"ok": False, "optional": True, "installed": True, "purpose": purpose,
            "fix": "没找到可用的 Edge / Chrome：装一个 Chrome，或运行 python -m playwright install chromium"}


def summary(report: dict[str, Any], passed: bool) -> str:
    """A plain verdict for people: failures first and loud, so nobody skims past them."""
    names = {"libreoffice": "LibreOffice（旧版 Office 文件、PPT 截图）", "pypdf": "pypdf（PDF 文字）",
             "pymupdf": "PyMuPDF（画册分栏、原页截图、AI 看图核对）"}
    items = [(names[key], report[key]) for key in names]
    lines = ["", "===== 环境自检结果 ====="]
    lines += [f"❌ 失败：{name}\n   怎么办：{item.get('fix', '')}" for name, item in items if not item["ok"]]
    lines += [f"✅ 成功：{name}" for name, item in items if item["ok"]]
    reader = report.get("web_reader")
    if reader:
        lines.append("✅ 成功：网页补读（浏览器现拼的官网）" if reader["ok"]
                     else f"⚠️ 可选未就绪：网页补读（浏览器现拼的官网）\n   怎么办：{reader.get('fix', '')}")
    lines.append("👉 全部通过，可以开始建库。" if passed and all(item["ok"] for _, item in items)
                 else "👉 上面有 ❌ 的项目还没好，请按“怎么办”处理后重新自检。")
    return "\n".join(lines)


def main() -> int:
    report = {"python": sys.version.split()[0], "libreoffice": libreoffice(),
              "pypdf": module("pypdf", "读 PDF 文字层"), "pymupdf": pymupdf(), "web_reader": web_reader()}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    # A missing PyMuPDF only costs layout reading; an installed one that cannot load is a machine problem to fix.
    blocked = bool(report["pymupdf"].get("installed")) and not report["pymupdf"]["ok"]
    passed = report["libreoffice"]["ok"] and report["pypdf"]["ok"] and not blocked
    # stdout stays pure JSON for scripts; the human verdict goes to stderr.
    print(summary(report, passed), file=sys.stderr)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
