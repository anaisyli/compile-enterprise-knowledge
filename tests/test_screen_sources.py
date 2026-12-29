#!/usr/bin/env python3
"""Tests for scripts/screen_sources.py and in-place screening record integration."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import kb_common  # noqa: E402
import render_kb  # noqa: E402
import routing  # noqa: E402
import screen_sources  # noqa: E402


def write_file(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def make_zip(path: Path, entries: list[tuple[str | zipfile.ZipInfo, bytes]], *, compression: int = zipfile.ZIP_DEFLATED) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=compression) as zf:
        for name_or_info, data in entries:
            zf.writestr(name_or_info, data)
    return path


def make_minimal_xlsx(path: Path, rows: list[list[str]]) -> Path:
    """Write a minimal valid .xlsx readable by extract_package_text.xlsx_units."""
    sheet_rows = []
    for r_idx, row in enumerate(rows, start=1):
        cells = []
        for c_idx, val in enumerate(row):
            col = chr(ord("A") + c_idx)
            esc = str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            cells.append(f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{esc}</t></is></c>')
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows)}</sheetData></worksheet>'
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    return make_zip(path, [
        ("xl/workbook.xml", wb_xml.encode("utf-8")),
        ("xl/_rels/workbook.xml.rels", rels_xml.encode("utf-8")),
        ("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8")),
    ])


def snapshot(folder: Path) -> list[tuple[str, int, int, str]]:
    items = []
    for current, dirs, files in os.walk(folder):
        dirs.sort()
        for name in sorted(files):
            full = Path(current) / name
            st = full.stat()
            sha = hashlib.sha256(full.read_bytes()).hexdigest()
            items.append((full.relative_to(folder).as_posix(), st.st_size, st.st_mtime_ns, sha))
    return items


def run_cli(*argv: str) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = screen_sources.main(list(argv))
    return code, buf.getvalue()


class ScreenSourcesTests(unittest.TestCase):
    def test_website_only_project_starts_from_an_empty_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = root / "record"
            code, out = run_cli("scan", "--record", str(rec), "--project-id", "P-902", "--company", "测试公司")
            self.assertEqual(code, 2)
            self.assertIn("原始资料", json.loads(out)["error"])
            self.assertIn("空文件夹", json.loads(out)["error"])

            (root / "raw").mkdir()
            config = root / "kb-config.json"
            config.write_text(json.dumps({"websites": [{"url": "https://www.example.com/", "role": "primary"}]}),
                              encoding="utf-8")
            code, out = run_cli("scan", "--source", str(root / "raw"), "--record", str(rec), "--config", str(config),
                                "--project-id", "P-902", "--company", "测试公司")
            self.assertEqual(code, 0, out)
            result = json.loads(out)
            self.assertEqual(result["files"], 0)
            self.assertTrue(any("只用官网建库" in w for w in result["warnings"]))

    def test_rules_coverage_idempotency_add_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            write_file(src / "画册/2026产品画册.txt", "Model X100 specs: 200W LED display.")
            write_file(src / "Thumbs.db", b"thumb")
            write_file(src / "draft.tmp", b"temp")
            write_file(src / "empty.txt", b"")
            write_file(src / "tool.exe", b"MZ\x00\x01")
            write_file(src / "node_modules/pkg/index.txt", "pkg")
            write_file(src / "2026报价单.txt", "unit price 10 USD")
            write_file(src / "PI-202601.txt", "proforma invoice")
            write_file(src / "竞品对比.txt", "rival specs")
            write_file(src / "外链数据.txt", "backlinks")
            write_file(src / "mail.eml", "From: a@b.com")

            code, out = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-901", "--company", "测试公司")
            self.assertEqual(code, 0, out)
            rows = kb_common.read_screen_rows(rec)
            by_rel = {r["relpath"]: r for r in rows}
            self.assertEqual(len(rows), 11)
            self.assertEqual(by_rel["画册/2026产品画册.txt"]["decision"], "A")
            self.assertEqual(by_rel["画册/2026产品画册.txt"]["resource_type"], "marketing")
            self.assertEqual((by_rel["Thumbs.db"]["decision"], by_rel["Thumbs.db"]["reason_code"]), ("E", "system_file"))
            self.assertEqual((by_rel["draft.tmp"]["decision"], by_rel["draft.tmp"]["reason_code"]), ("E", "temp_file"))
            self.assertEqual((by_rel["empty.txt"]["decision"], by_rel["empty.txt"]["reason_code"]), ("E", "empty_file"))
            self.assertEqual((by_rel["tool.exe"]["decision"], by_rel["tool.exe"]["reason_code"]), ("E", "program_file"))
            self.assertEqual((by_rel["node_modules/pkg/index.txt"]["decision"],
                              by_rel["node_modules/pkg/index.txt"]["reason_code"]), ("E", "program_file"))
            for rel in ("Thumbs.db", "draft.tmp", "empty.txt", "tool.exe", "node_modules/pkg/index.txt"):
                self.assertTrue(by_rel[rel]["reason_note"].strip(), f"{rel} 判 E 必须带说明")
            self.assertEqual((by_rel["2026报价单.txt"]["decision"], by_rel["2026报价单.txt"]["reason_code"]), ("D", "suspect_quotation"))
            self.assertEqual((by_rel["PI-202601.txt"]["decision"], by_rel["PI-202601.txt"]["reason_code"]), ("D", "suspect_order_finance"))
            self.assertEqual((by_rel["竞品对比.txt"]["decision"], by_rel["竞品对比.txt"]["reason_code"]), ("D", "suspect_competitor"))
            self.assertEqual((by_rel["外链数据.txt"]["decision"], by_rel["外链数据.txt"]["reason_code"]), ("D", "suspect_seo_ops"))
            self.assertEqual((by_rel["mail.eml"]["decision"], by_rel["mail.eml"]["reason_code"]), ("D", "email_file"))

            # Apply agent decision and verify second scan preserves judgments & IDs.
            item_id = by_rel["画册/2026产品画册.txt"]["item_id"]
            dec_file = root / "decisions.jsonl"
            dec_file.write_text(json.dumps({
                "item_id": item_id, "decision": "D", "reason_code": "ambiguous",
                "reason_note": "需核对版本", "ask_client": "请确认是否最新版本",
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            code, out = run_cli("apply", "--record", str(rec), "--decisions", str(dec_file))
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads((rec / "审计记录/ask_client.json").read_text(encoding="utf-8"))[item_id],
                             "请确认是否最新版本")

            # Re-scan without changes: same count, IDs, and agent judgment preserved.
            code, _ = run_cli("scan", "--record", str(rec))
            self.assertEqual(code, 0)
            rows2 = kb_common.read_screen_rows(rec)
            self.assertEqual(len(rows2), 11)
            by_rel2 = {r["relpath"]: r for r in rows2}
            self.assertEqual(by_rel2["画册/2026产品画册.txt"]["item_id"], item_id)
            self.assertEqual(by_rel2["画册/2026产品画册.txt"]["decision"], "D")
            self.assertEqual(by_rel2["画册/2026产品画册.txt"]["decided_by"], "agent")

            # Add one file and delete one file.
            write_file(src / "产品/新增说明.txt", "New product manual.")
            (src / "draft.tmp").unlink()
            code, _ = run_cli("scan", "--record", str(rec))
            self.assertEqual(code, 0)
            by_rel3 = {r["relpath"]: r for r in kb_common.read_screen_rows(rec)}
            self.assertEqual(len(by_rel3), 12)
            self.assertEqual(by_rel3["产品/新增说明.txt"]["decision"], "A")
            self.assertEqual((by_rel3["draft.tmp"]["decision"], by_rel3["draft.tmp"]["reason_code"]),
                             ("E", "source_missing"))

            # Check passes & brief/sniff work.
            code, out = run_cli("check", "--record", str(rec))
            self.assertEqual(code, 0, out)
            self.assertTrue(json.loads(out)["verified"])
            code, brief_out = run_cli("brief", "--record", str(rec))
            self.assertEqual(code, 0)
            self.assertIn("新增说明.txt", brief_out)
            code, sniff_out = run_cli("sniff", "--record", str(rec), "--id", by_rel3["产品/新增说明.txt"]["item_id"])
            self.assertEqual(code, 0)
            self.assertIn("New product manual.", sniff_out)

    def test_archives_all_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"

            # Existing unpacked folder for already_extracted & partial_extracted tests.
            write_file(src / "已解压/spec1.txt", "spec one content")
            write_file(src / "已解压/spec2.txt", "spec two content")

            # 1. Empty archive (only system file).
            make_zip(src / "empty.zip", [("__MACOSX/._foo", b"mac"), ("Thumbs.db", b"sys")])
            # 2. Program archive by name and by content.
            make_zip(src / "356x开发包.zip", [("readme.txt", b"sdk docs")])
            make_zip(src / "code_only.zip", [("main.py", b"print(1)"), ("app.js", b"console.log(1)")])
            # 3. Already fully extracted.
            make_zip(src / "already.zip", [("spec1.txt", b"spec one content"), ("spec2.txt", b"spec two content")])
            # 4. Partial extracted (spec1 identical, spec3 missing -> unpacks; spec1 becomes duplicate_in_source).
            make_zip(src / "partial.zip", [("spec1.txt", b"spec one content"), ("spec3.txt", b"brand new spec")])
            # 5. Duplicate archives (two identical non-extracted media archives).
            make_zip(src / "pics_a.zip", [("p1.jpg", b"\xff\xd8\xff\xe0img1"), ("p2.png", b"\x89PNGimg2")])
            make_zip(src / "pics_b.zip", [("p1.jpg", b"\xff\xd8\xff\xe0img1"), ("p2.png", b"\x89PNGimg2")])
            # 6. Nested archive + traversal + GBK filename inside a document archive.
            nested_buf = io.BytesIO()
            with zipfile.ZipFile(nested_buf, "w") as nz:
                nz.writestr("inner.txt", b"inside nested")
            gbk_bytes = "中文规格.txt".encode("gbk")  # 12 bytes
            placeholder = b"A" * (len(gbk_bytes) - 4) + b".txt"
            mix_zip = make_zip(src / "doc_mix.zip", [
                (placeholder.decode("ascii"), "产品尺寸 500mm".encode("utf-8")),
                ("../evil.txt", b"escape attempt"),
                ("sub/nested.zip", nested_buf.getvalue()),
            ])
            # Patch ASCII placeholder bytes with raw GBK bytes (flag_bits has no UTF8 bit).
            mix_zip.write_bytes(mix_zip.read_bytes().replace(placeholder, gbk_bytes))
            # 7. Encrypted archive (set encryption bit 0x1 directly in local & central headers).
            enc_zip = make_zip(src / "encrypted.zip", [("secret.txt", b"not really encrypted bytes")])
            raw_zip = bytearray(enc_zip.read_bytes())
            for sig, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
                pos = raw_zip.find(sig)
                if pos != -1:
                    raw_zip[pos + offset] |= 0x01
            enc_zip.write_bytes(raw_zip)
            # 8. Oversize archive tested with tiny --max-zip-gb.
            make_zip(src / "big_doc.zip", [("big.txt", b"A" * 2048)], compression=zipfile.ZIP_STORED)

            code, out = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-902", "--company", "压缩包测试",
                                "--max-zip-gb", "0.000001")  # ~1073 bytes
            self.assertEqual(code, 0, out)
            rows = kb_common.read_screen_rows(rec)
            by_rel = {r["relpath"]: r for r in rows}

            self.assertEqual((by_rel["empty.zip"]["decision"], by_rel["empty.zip"]["reason_code"]), ("E", "empty_archive"))
            self.assertEqual((by_rel["356x开发包.zip"]["decision"], by_rel["356x开发包.zip"]["reason_code"]), ("E", "program_archive"))
            self.assertEqual((by_rel["code_only.zip"]["decision"], by_rel["code_only.zip"]["reason_code"]), ("E", "program_archive"))
            self.assertEqual((by_rel["already.zip"]["decision"], by_rel["already.zip"]["reason_code"]), ("E", "archive_already_extracted"))
            self.assertEqual((by_rel["pics_a.zip"]["decision"], by_rel["pics_a.zip"]["reason_code"]), ("A", "media_archive"))
            self.assertEqual((by_rel["pics_b.zip"]["decision"], by_rel["pics_b.zip"]["reason_code"]), ("E", "duplicate_archive"))
            self.assertEqual((by_rel["encrypted.zip"]["decision"], by_rel["encrypted.zip"]["reason_code"]), ("D", "encrypted_archive"))
            self.assertEqual((by_rel["big_doc.zip"]["decision"], by_rel["big_doc.zip"]["reason_code"]), ("D", "corrupt_archive"))
            self.assertFalse((rec / "解压" / by_rel["big_doc.zip"]["item_id"]).exists())
            self.assertFalse((rec / "解压" / by_rel["pics_a.zip"]["item_id"]).exists())

            # Partial archive unpacked: spec1 -> duplicate_in_source, spec3 -> A archive_member.
            self.assertEqual((by_rel["partial.zip"]["decision"], by_rel["partial.zip"]["reason_code"]), ("E", "unpacked_archive"))
            partial_id = by_rel["partial.zip"]["item_id"]
            members_p = {r["relpath"]: r for r in rows if r["archive_item_id"] == partial_id}
            self.assertEqual((members_p["spec1.txt"]["decision"], members_p["spec1.txt"]["reason_code"]), ("E", "duplicate_in_source"))
            self.assertEqual((members_p["spec3.txt"]["decision"], members_p["spec3.txt"]["reason_code"]), ("A", "archive_member"))

            # Doc mix unpacked: GBK decoded, ../evil.txt skipped, nested.zip -> D nested_archive.
            mix_id = by_rel["doc_mix.zip"]["item_id"]
            members_m = {r["relpath"]: r for r in rows if r["archive_item_id"] == mix_id}
            self.assertIn("中文规格.txt", members_m)
            self.assertNotIn("../evil.txt", members_m)
            self.assertFalse((rec / "evil.txt").exists())
            self.assertEqual((members_m["sub/nested.zip"]["decision"], members_m["sub/nested.zip"]["reason_code"]),
                             ("D", "nested_archive"))

            # Modify partial.zip -> unpacks to a new <id>-<sha8> folder and marks removed member source_missing.
            make_zip(src / "partial.zip", [("spec4.txt", b"fourth spec")])
            code, out = run_cli("scan", "--record", str(rec), "--max-zip-gb", "1")
            self.assertEqual(code, 0, out)
            archives_reg = kb_common.load_json(rec / "审计记录/archives.json")
            self.assertNotEqual(archives_reg[partial_id]["unpacked_to"], partial_id)
            self.assertIn(partial_id, archives_reg[partial_id]["old_unpacked"])
            rows_after = kb_common.read_screen_rows(rec)
            members_after = {r["relpath"]: r for r in rows_after if r["archive_item_id"] == partial_id}
            self.assertEqual(members_after["spec3.txt"]["reason_code"], "source_missing")
            self.assertEqual(members_after["spec4.txt"]["decision"], "A")

    def test_unc_enforcement_and_local_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            write_file(src / "a.txt", "hello")

            # 1. Local path gives warning and succeeds.
            code, out = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-903", "--company", "本地测试")
            self.assertEqual(code, 0, out)
            payload = json.loads(out)
            self.assertTrue(any("本机路径" in w for w in payload["warnings"]))

            # 2. Mapped network drive that cannot resolve to UNC -> exit code 2.
            with mock.patch.object(screen_sources, "canonical_path", side_effect=lambda p, m=None: Path(p)), \
                 mock.patch.object(screen_sources, "drive_type", return_value=4):
                code, out = run_cli("scan", "--source", r"Z:\raw", "--record", str(rec),
                                    "--project-id", "P-903", "--company", "映射失败")
                self.assertEqual(code, 2, out)
                self.assertIn("UNC", json.loads(out)["error"])

            # 3. Mapped drive with drive_mappings resolves to UNC in settings.
            rec2 = root / "record_unc"
            cfg = root / "kb-config.json"
            cfg.write_text(json.dumps({"drive_mappings": {"Z:": r"\\srv\share"}}), encoding="utf-8")
            with mock.patch.object(screen_sources, "walk", return_value=[]):
                # shared_path resolves Z:\raw -> \\srv\share\raw
                warnings: list[str] = []
                resolved = screen_sources.shared_path(r"Z:\raw", {"Z:": r"\\srv\share"}, warnings, "原始资料目录")
                self.assertEqual(str(resolved), r"\\srv\share\raw")
                self.assertEqual(warnings, [])

    def test_legacy_id_preservation_and_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src1 = root / "主目录"
            src2 = root / "补充目录"
            rec = root / "record"
            legacy_pkg = root / "old_pkg"

            f1 = write_file(src1 / "产品/manual.txt", "manual body v1")
            f2 = write_file(src2 / "extra.txt", "extra body v1")
            f3 = write_file(src1 / "dup/extra.txt", "extra body v1")  # Same hash + name -> conflicts with f2!

            h1 = hashlib.sha256(f1.read_bytes()).hexdigest()
            h2 = hashlib.sha256(f2.read_bytes()).hexdigest()
            (legacy_pkg / "审计记录").mkdir(parents=True)
            (legacy_pkg / "审计记录/package-manifest.json").write_text(json.dumps({
                "assets": [
                    {"item_id": "old-001", "source_relpath": "主目录/产品/manual.txt", "display_name": "manual.txt",
                     "source_hash": h1, "decision": "A"},
                    {"item_id": "old-002", "source_relpath": "other_folder/extra.txt", "display_name": "extra.txt",
                     "source_hash": h2, "decision": "D"},
                ]
            }, ensure_ascii=False), encoding="utf-8")
            (legacy_pkg / "审计记录/triage-results.json").write_text(json.dumps({
                "items": [{"item_id": "old-002", "summary": "旧包待核对"}]
            }, ensure_ascii=False), encoding="utf-8")

            code, out = run_cli("scan", "--source", str(src1), "--source", str(src2),
                                "--record", str(rec), "--project-id", "P-904", "--company", "沿用测试",
                                "--legacy-package", str(legacy_pkg))
            self.assertEqual(code, 0, out)
            rows = kb_common.read_screen_rows(rec)
            by_key = {(r["root"], r["relpath"]): r for r in rows}

            # Exact relpath + hash match.
            self.assertEqual(by_key[("R1", "产品/manual.txt")]["item_id"], "old-001")
            self.assertEqual(by_key[("R1", "产品/manual.txt")]["id_origin"], "legacy")
            # Hash + filename match: first in sorted order gets old-002, second gets a new id and logs conflict.
            self.assertEqual(by_key[("R1", "dup/extra.txt")]["item_id"], "old-002")
            self.assertEqual(by_key[("R1", "dup/extra.txt")]["id_origin"], "legacy")
            self.assertIn("旧初筛包判 D", by_key[("R1", "dup/extra.txt")]["reason_note"])
            self.assertNotEqual(by_key[("R2", "extra.txt")]["item_id"], "old-002")
            self.assertEqual(by_key[("R2", "extra.txt")]["id_origin"], "new")
            summary_md = (rec / "初筛说明.md").read_text(encoding="utf-8")
            self.assertIn("旧编号 old-002 已被别的文件用了", summary_md)

    def test_routing_and_alias_hardlink_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            write_file(src / "产品图/photo1.jpg", b"\xff\xd8\xff\xe0photo1")
            write_file(src / "产品图/photo2.jpg", b"\xff\xd8\xff\xe0photo2")
            write_file(src / "说明.txt", "Product specification: IP65 waterproof enclosure.")
            write_file(src / "2026报价单.txt", "price 99 USD")

            code, _ = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-905", "--company", "路由测试")
            self.assertEqual(code, 0)
            rows = kb_common.read_screen_rows(rec)
            by_rel = {r["relpath"]: r for r in rows}

            # Mark photo2 as needs_ocr=是 and 2026报价单 as D.
            dec = root / "dec.jsonl"
            dec.write_text("\n".join([
                json.dumps({"item_id": by_rel["产品图/photo2.jpg"]["item_id"], "decision": "A",
                            "reason_code": "default", "needs_ocr": True}, ensure_ascii=False),
                json.dumps({"item_id": by_rel["2026报价单.txt"]["item_id"], "decision": "D",
                            "reason_code": "quotation_spec_only"}, ensure_ascii=False),
            ]) + "\n", encoding="utf-8")
            self.assertEqual(run_cli("apply", "--record", str(rec), "--decisions", str(dec))[0], 0)

            assets = {a["item_id"]: a for a in kb_common.load_package(rec)["assets"]}
            r_p1 = routing.route_asset(assets[by_rel["产品图/photo1.jpg"]["item_id"]], {})
            r_p2 = routing.route_asset(assets[by_rel["产品图/photo2.jpg"]["item_id"]], {})
            r_d = routing.route_asset(assets[by_rel["2026报价单.txt"]["item_id"]], {})
            self.assertEqual((r_p1["route"], r_p1["reason"]), ("media", "media_kept"))
            self.assertEqual((r_p2["route"], r_p2["reason"]), ("hold", "image_needs_review"))
            self.assertEqual((r_d["route"], r_d["reason"]), ("hold", "unresolved_item"))

            # Alias link: hardlink on same drive, copy fallback when os.link fails.
            doc_asset = assets[by_rel["说明.txt"]["item_id"]]
            route = {"package": str(rec), "file_root": doc_asset["file_root"],
                     "path": doc_asset["path"], "source_hash": doc_asset["source_hash"]}
            uri = render_kb.alias_link(route, "产品资料-说明")
            alias_path = rec / render_kb.ALIAS_FOLDER / "产品资料-说明.txt"
            self.assertTrue(uri.startswith("file:///"))
            self.assertTrue(alias_path.is_file())
            self.assertTrue(os.path.samefile(src / "说明.txt", alias_path))

            alias_path.unlink()
            with mock.patch("os.link", side_effect=OSError("cross-device")):
                uri2 = render_kb.alias_link(route, "产品资料-说明")
            self.assertTrue(uri2.startswith("file:///"))
            self.assertTrue(alias_path.is_file())
            self.assertFalse(os.path.samefile(src / "说明.txt", alias_path))
            self.assertEqual(alias_path.read_bytes(), (src / "说明.txt").read_bytes())

    def test_readonly_full_pipeline_and_extractor_version_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            out_dir = root / "run"
            write_file(src / "公司介绍/公司简介.txt",
                       "测试科技有限公司专注于工业自动化设备研发制造，支持 OEM 与 ODM 定制服务。")
            make_minimal_xlsx(src / "产品/参数表.xlsx", [
                ["ITEM NO", "DESCRIPTION", "FABRIC", "UNIT PRICE"],
                ["T-100", "Smart Controller", "Aluminum Alloy", "USD 50"],
            ])

            before = snapshot(src)
            self.assertEqual(run_cli("scan", "--source", str(src), "--record", str(rec),
                                     "--project-id", "P-906", "--company", "测试科技有限公司")[0], 0)
            self.assertEqual(run_cli("check", "--record", str(rec))[0], 0)

            cfg = root / "kb-config.json"
            cfg.write_text(json.dumps({
                "project_id": "P-906", "company": "测试科技有限公司",
                "own_terms": ["测试科技有限公司"], "sample_review": False, "build_stage": "sources_only",
            }, ensure_ascii=False), encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_pipeline.py"),
                 "--package", str(rec), "--out", str(out_dir), "--config", str(cfg)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
            # Source directory is strictly untouched.
            self.assertEqual(snapshot(src), before)

            # Extractor version change forces re-extraction on next run.
            status_path = out_dir / kb_common.BUILD_DIRECTORY / "package-text" / "extract-status.json"
            status_doc = json.loads(status_path.read_text(encoding="utf-8"))
            txt_id = next(r["item_id"] for r in kb_common.read_screen_rows(rec) if r["extension"] == ".txt")
            status_doc["items"][txt_id]["extractor"] = "text-0"
            status_path.write_text(json.dumps(status_doc, ensure_ascii=False), encoding="utf-8")

            proc2 = subprocess.run(
                [sys.executable, str(SCRIPTS / "extract_package_text.py"),
                 "--package", str(rec), "--out", str(out_dir)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc2.returncode, 0, proc2.stdout + "\n" + proc2.stderr)
            statuses_after = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertNotEqual(statuses_after["items"][txt_id]["extractor"], "text-0")

    def test_p4_classification_reconciliation_media_archive_stage1_and_kb_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            out_dir = root / "run"
            vault_root = root / "vaults"
            write_file(src / "公司介绍/公司简介.txt", "测试公司提供工业自动化控制方案与定制服务。")
            make_minimal_xlsx(src / "产品/规格清单.xlsx", [
                ["ITEM NO", "DESCRIPTION", "FABRIC", "UNIT PRICE"],
                ["M-200", "Industrial Valve", "316L Stainless Steel", "USD 120"],
            ])
            make_zip(src / "产品图包.zip", [("a.jpg", b"\xff\xd8\xff\xe0imgA"), ("b.png", b"\x89PNGimgB")])
            write_file(src / "2026报价单.txt", "unit price 88 USD")
            write_file(src / "产品图/demo.jpg", b"\xff\xd8\xff\xe0demo")

            self.assertEqual(run_cli("scan", "--source", str(src), "--record", str(rec),
                                     "--project-id", "P-907", "--company", "测试公司")[0], 0)
            rows = kb_common.read_screen_rows(rec)
            txt_id = next(r["item_id"] for r in rows if r["display_name"] == "公司简介.txt")
            quote_id = next(r["item_id"] for r in rows if r["display_name"] == "2026报价单.txt")
            # Write ask_client.json & confirm suspect quotation -> E via apply, then check merge in kb_next apply-plan.
            dec = root / "dec.jsonl"
            dec.write_text("\n".join([
                json.dumps({
                    "item_id": txt_id, "decision": "A", "reason_code": "default",
                    "ask_client": "来自初筛的确认问题",
                }, ensure_ascii=False),
                json.dumps({
                    "item_id": quote_id, "decision": "E", "reason_code": "quotation",
                    "reason_note": "读内容确认为纯报价单，排除",
                }, ensure_ascii=False),
            ]) + "\n", encoding="utf-8")
            self.assertEqual(run_cli("apply", "--record", str(rec), "--decisions", str(dec))[0], 0)

            cfg = root / "kb-config.json"
            cfg.write_text(json.dumps({
                "project_id": "P-907", "company": "测试公司",
                "own_terms": ["测试公司"], "sample_review": False, "build_stage": "sources_only",
            }, ensure_ascii=False), encoding="utf-8")

            # Run pipeline and check P4 outputs.
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_pipeline.py"),
                 "--package", str(rec), "--out", str(out_dir), "--config", str(cfg)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

            build = out_dir / kb_common.BUILD_DIRECTORY
            docs = kb_common.load_jsonl(build / "docs.jsonl")
            xlsx_doc = next(d for d in docs if d["original_name"] == "规格清单.xlsx")
            self.assertEqual(xlsx_doc["tier"], "T3")
            self.assertTrue(xlsx_doc["source_label"].startswith("原始资料（A 纳入"))

            register_md = (build / "vault/02_源资料/源资料与可检索性台账.md").read_text(encoding="utf-8")
            self.assertIn("## 初筛分类对照", register_md)
            self.assertIn("### E 类排除原因汇总", register_md)
            self.assertIn("### 压缩包处理汇总", register_md)
            self.assertNotIn("2026报价单.txt", register_md)

            index_md = (build / "vault/03_正式知识/90_素材/00_素材索引.md").read_text(encoding="utf-8")
            self.assertIn("原始资料原位", index_md)
            self.assertIn("素材压缩包", index_md)
            self.assertIn("[打开压缩包]", index_md)

            # kb_next plan & apply-plan
            proc_plan = subprocess.run(
                [sys.executable, str(SCRIPTS / "kb_next.py"), "plan",
                 "--package", str(rec), "--out", str(out_dir), "--config", str(cfg)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc_plan.returncode, 0, proc_plan.stdout + "\n" + proc_plan.stderr)
            plan_json = json.loads((build / "stage1-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(len(plan_json["unhandled"]["archives"]), 0)
            self.assertEqual(len(plan_json["unhandled"]["processed_archives"]), 1)
            plan_md = (build / "stage1-plan.md").read_text(encoding="utf-8")
            self.assertIn("## 四、初筛结果（原位记录）", plan_md)
            self.assertIn("2026报价单.txt", plan_md)

            proc_apply = subprocess.run(
                [sys.executable, str(SCRIPTS / "kb_next.py"), "apply-plan",
                 "--out", str(out_dir), "--config", str(cfg),
                 "--approved-by", "tester", "--evidence", "同意开跑"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc_apply.returncode, 0, proc_apply.stdout + "\n" + proc_apply.stderr)
            cfg_after = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["ask_client"][txt_id], "来自初筛的确认问题")

            # kb_project without --website succeeds and writes 官网：无.
            proc_proj = subprocess.run(
                [sys.executable, str(SCRIPTS / "kb_project.py"),
                 "--vault-root", str(vault_root), "--project-id", "P-907",
                 "--name", "测试公司", "--owner", "tester", "--source-root", str(rec), "--confirm"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc_proj.returncode, 0, proc_proj.stdout + "\n" + proc_proj.stderr)
            info_md = (vault_root / "P-907_测试公司知识库/01_工作台/10_项目基础信息.md").read_text(encoding="utf-8")
            self.assertIn("- 官网：无", info_md)

    def test_kb_relink_replace_prefix_for_share_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_share = root / "old_share"
            new_share = root / "new_share"
            old_raw = old_share / "原始资料/甲公司"
            new_raw = new_share / "原始资料/甲公司"
            old_rec = old_share / "SEO-Runs/甲公司/02_初筛记录"
            new_rec = new_share / "SEO-Runs/甲公司/02_初筛记录"

            write_file(old_raw / "产品/手册.txt", "Model A100 specs.")
            self.assertEqual(run_cli("scan", "--source", str(old_raw), "--record", str(old_rec),
                                     "--project-id", "P-908", "--company", "甲公司")[0], 0)

            # Simulate moving the entire share folder to new_share.
            import shutil
            shutil.copytree(old_raw, new_raw)
            shutil.copytree(old_rec, new_rec)
            # Create minimal vault & alias reference pointing to old_rec.
            vault = new_share / "知识库/P-908_甲公司知识库"
            (vault / "05_数据与审核/70_构建状态").mkdir(parents=True)
            (vault / "05_数据与审核/70_构建状态/run-info.json").write_text(
                json.dumps({"packages": [str(old_rec)]}, ensure_ascii=False), encoding="utf-8"
            )
            (new_rec / "审计记录/知识库文件对照.csv").write_text(
                "知识库名字,知识库位置,初筛包里的位置（原名）,初筛类别,去向,资料编号\n"
                "产品资料-手册,02_源资料/10_净化原文/产品资料/产品资料-手册.md,产品/手册.txt,A,入库,id1\n",
                encoding="utf-8-sig",
            )
            page = vault / "02_源资料/10_净化原文/产品资料/产品资料-手册.md"
            page.parent.mkdir(parents=True)
            old_uri = kb_common.path_uri(old_rec / "审计记录/按知识库名字/产品资料-手册.txt")
            page.write_text(f"# 产品资料-手册\n\n[打开原件]({old_uri})\n", encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "kb_relink.py"),
                 "--vault", str(vault), "--package", str(new_rec),
                 "--replace-prefix", f"{old_share}={new_share}"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
            settings_after = kb_common.load_json(new_rec / kb_common.SCREEN_SETTINGS)
            self.assertEqual(Path(settings_after["roots"]["R1"]), new_raw)
            self.assertTrue((new_rec / "审计记录/按知识库名字/产品资料-手册.txt").is_file())
            self.assertTrue(os.path.samefile(new_raw / "产品/手册.txt", new_rec / "审计记录/按知识库名字/产品资料-手册.txt"))

    def test_embedded_legacy_package_folder_zip_and_vault_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            out_dir = root / "run"

            # 1. Normal raw file.
            write_file(src / "公司简介.txt", "测试科技主营工业控制器研发与定制生产。")

            # 2. Embedded unpacked legacy package inside raw dir (with A doc, C knowledge point, and E excluded file).
            pkg1 = src / "销售给的邮箱初筛包"
            a1_file = write_file(pkg1 / "A-原文保留/产品资料/邮箱规格.txt", "型号 K-800 支持 IP67 防护等级。")
            e1_file = write_file(pkg1 / "E-排除/敏感报价.txt", "客户机密底价 USD 12.50")
            c1_file = write_file(pkg1 / "C-知识点/来源文件/2026-01-01--mail.md", "常规交期为确认图纸后 15 个工作日。")
            a1_sha = hashlib.sha256(a1_file.read_bytes()).hexdigest()
            e1_sha = hashlib.sha256(e1_file.read_bytes()).hexdigest()
            c1_sha = hashlib.sha256(c1_file.read_bytes()).hexdigest()
            write_file(pkg1 / "审计记录/package-manifest.json", json.dumps({
                "assets": [
                    {"item_id": "mail-a1", "display_name": "邮箱规格.txt", "decision": "A", "resource_type": "product",
                     "asset_kind": "document", "source_hash": a1_sha, "byte_size": a1_file.stat().st_size,
                     "path": "A-原文保留/产品资料/邮箱规格.txt", "copy_status": "copied", "usable_as_fact": True,
                     "pending_client_review": False, "pending_units": []},
                    {"item_id": "mail-e1", "display_name": "敏感报价.txt", "decision": "E", "resource_type": "transaction",
                     "asset_kind": "document", "source_hash": e1_sha, "byte_size": e1_file.stat().st_size,
                     "path": "E-排除/敏感报价.txt", "copy_status": "copied", "usable_as_fact": False,
                     "pending_client_review": False, "pending_units": []},
                    {"item_id": "mail-c1", "display_name": "2026-01-01--mail.md", "decision": "C", "resource_type": "business_scenario",
                     "asset_kind": "document", "source_hash": c1_sha, "byte_size": c1_file.stat().st_size,
                     "path": "C-知识点/来源文件/2026-01-01--mail.md", "copy_status": "copied", "usable_as_fact": False,
                     "pending_client_review": False, "pending_units": []},
                ]
            }, ensure_ascii=False))
            write_file(pkg1 / "C-知识点/knowledge-points.jsonl", json.dumps({
                "source_id": "mail-c1", "knowledge_id": "KP-001", "knowledge_point": "常规交期为确认图纸后 15 个工作日。",
                "locator": "2026-01-01 邮件", "usable_as_fact": True, "pending_client_review": False, "scope": "general",
            }, ensure_ascii=False) + "\n")

            # 3. Embedded zipped legacy package inside raw dir.
            z_a_bytes = "型号 K-900 采用 316L 不锈钢外壳。".encode("utf-8")
            z_e_bytes = "不可入库合同金额 USD 99999".encode("utf-8")
            z_manifest = json.dumps({
                "assets": [
                    {"item_id": "zmail-a1", "display_name": "压缩包内规格.txt", "decision": "A", "resource_type": "product",
                     "asset_kind": "document", "source_hash": hashlib.sha256(z_a_bytes).hexdigest(),
                     "byte_size": len(z_a_bytes), "path": "A-原文保留/产品资料/压缩包内规格.txt",
                     "copy_status": "copied", "usable_as_fact": True, "pending_client_review": False, "pending_units": []},
                    {"item_id": "zmail-e1", "display_name": "敏感合同.txt", "decision": "E", "resource_type": "finance",
                     "asset_kind": "document", "source_hash": hashlib.sha256(z_e_bytes).hexdigest(),
                     "byte_size": len(z_e_bytes), "path": "E-排除/敏感合同.txt",
                     "copy_status": "copied", "usable_as_fact": False, "pending_client_review": False, "pending_units": []},
                ]
            }, ensure_ascii=False).encode("utf-8")
            make_zip(src / "02_邮箱初筛包.zip", [
                ("02_邮箱初筛包/审计记录/package-manifest.json", z_manifest),
                ("02_邮箱初筛包/A-原文保留/产品资料/压缩包内规格.txt", z_a_bytes),
                ("02_邮箱初筛包/E-排除/敏感合同.txt", z_e_bytes),
            ])

            # 4. Existing Obsidian vault accidentally placed inside raw dir -> must be skipped.
            write_file(src / "P-909_旧知识库/05_数据与审核/70_构建状态/kb-config.json", '{"project_id": "P-909"}')
            write_file(src / "P-909_旧知识库/03_正式知识/旧页面.md", "旧知识库正文")

            before = snapshot(src)
            code, out = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-909", "--company", "测试科技")
            self.assertEqual(code, 0, out)
            payload = json.loads(out)
            self.assertEqual(payload["embedded_packages"], 2)
            self.assertEqual(run_cli("check", "--record", str(rec))[0], 0)

            rows = kb_common.read_screen_rows(rec)
            rels = {r["relpath"] for r in rows}
            # Only normal file + zip container row exist in CSV; E-excluded / manifest / vault files never leak into CSV.
            self.assertEqual(rels, {"公司简介.txt", "02_邮箱初筛包.zip"})
            zip_row = next(r for r in rows if r["relpath"] == "02_邮箱初筛包.zip")
            self.assertEqual((zip_row["decision"], zip_row["reason_code"]), ("E", "embedded_package_archive"))
            settings = kb_common.load_json(rec / kb_common.SCREEN_SETTINGS)
            self.assertEqual(len(settings["embedded_packages"]), 2)
            self.assertIn("自动发现的已有初筛包（2 个）", (rec / "初筛说明.md").read_text(encoding="utf-8"))

            decisions = root / "screen-decisions.jsonl"
            decisions.write_text(json.dumps({"item_id": zip_row["item_id"], "decision": "E",
                "reason_code": "reviewed", "reason_note": "保留为独立包"}) + "\n", encoding="utf-8")
            self.assertEqual(run_cli("apply", "--record", str(rec), "--decisions", str(decisions))[0], 0)
            code, output = run_cli("scan", "--source", str(src), "--record", str(rec),
                                   "--project-id", "P-909", "--company", "测试科技")
            self.assertEqual(code, 0, output)
            self.assertEqual(json.loads(output)["embedded_packages"], 2)
            self.assertEqual({r["relpath"] for r in kb_common.read_screen_rows(rec)}, rels)

            # Passing ONLY --package <record> automatically merges raw doc + both embedded packages' A docs & C points.
            cfg = root / "kb-config.json"
            cfg.write_text(json.dumps({
                "project_id": "P-909", "company": "测试科技",
                "own_terms": ["测试科技"], "sample_review": False, "build_stage": "sources_only",
            }, ensure_ascii=False), encoding="utf-8")

            # Verify kb_next resume (detect_status) expands embedded packages consistently with plan & stays past stage1.
            def run_next(*argv: str) -> dict:
                res = subprocess.run(
                    [sys.executable, str(SCRIPTS / "kb_next.py"), *argv],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)
                return json.loads(res.stdout)

            plan_data = run_next("plan", "--package", str(rec), "--out", str(out_dir), "--config", str(cfg), "--json")
            self.assertEqual(len(plan_data["packages"]), 3)
            run_next("apply-plan", "--out", str(out_dir), "--config", str(cfg),
                     "--approved-by", "测试员", "--evidence", "同意，按推荐开跑")
            resumed = run_next("status", "--package", str(rec), "--out", str(out_dir), "--config", str(cfg))
            self.assertEqual(resumed["stage"], "stage2_extract", resumed)

            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_pipeline.py"),
                 "--package", str(rec), "--out", str(out_dir), "--config", str(cfg)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
            self.assertEqual(snapshot(src), before)

            build = out_dir / kb_common.BUILD_DIRECTORY
            docs = kb_common.load_jsonl(build / "docs.jsonl")
            names = {d.get("original_name") or d.get("title") for d in docs}
            self.assertIn("公司简介.txt", names)
            self.assertIn("邮箱规格.txt", names)
            self.assertIn("压缩包内规格.txt", names)
            self.assertNotIn("敏感报价.txt", names)
            self.assertNotIn("敏感合同.txt", names)
            self.assertTrue(any(d.get("origin") == "points" for d in docs))

    def test_suspect_keywords_origin_review_cus_note_and_snippets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, rec = root / "raw", root / "record"
            write_file(src / "Hotelier网站SEO知识库0915.txt", "客户网站知识库正文：公司介绍与核心产品卖点。")
            write_file(src / "行业知识库清单模板(1).txt", "行业知识库清单模板内容。")
            write_file(src / "Ductile+Iron+Pipe+Guide.doc",
                       b"\xd0\xcf\x11\xe0" + "Ductile iron pipe general industry article without company model.".encode("utf-16le"))
            write_file(src / "What+are+the+advantages+of+clamps.doc",
                       b"\xd0\xcf\x11\xe0" + "What are the advantages of pipe repair clamps in water supply.".encode("utf-16le"))
            write_file(src / "xhl-cn-cos01.leadscloud.com_product123.txt", "示例客户公司官方产品规格参数表，型号 ZX-100。")
            write_file(src / "empty.txt", "")

            code, out = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-910", "--company", "示例科技")
            self.assertEqual(code, 0, out)
            by_rel = {r["relpath"]: r for r in kb_common.read_screen_rows(rec)}

            # SEO keyword & suspicious web/system filenames go to D/suspect_* instead of direct E or silent A.
            self.assertEqual((by_rel["Hotelier网站SEO知识库0915.txt"]["decision"],
                              by_rel["Hotelier网站SEO知识库0915.txt"]["reason_code"]), ("D", "suspect_seo_ops"))
            self.assertEqual(by_rel["行业知识库清单模板(1).txt"]["decision"], "A")
            self.assertEqual((by_rel["Ductile+Iron+Pipe+Guide.doc"]["decision"],
                              by_rel["Ductile+Iron+Pipe+Guide.doc"]["reason_code"]), ("D", "suspect_source_origin"))
            self.assertEqual((by_rel["What+are+the+advantages+of+clamps.doc"]["decision"],
                              by_rel["What+are+the+advantages+of+clamps.doc"]["reason_code"]), ("D", "suspect_source_origin"))
            self.assertEqual((by_rel["xhl-cn-cos01.leadscloud.com_product123.txt"]["decision"],
                              by_rel["xhl-cn-cos01.leadscloud.com_product123.txt"]["reason_code"]), ("D", "suspect_source_origin"))
            self.assertEqual(by_rel["empty.txt"]["decision"], "E")
            self.assertTrue(by_rel["empty.txt"]["reason_note"].strip())

            # brief --snippets exports mandatory review list and readable content (including .doc fallback).
            brief_path, snip_path = root / "brief.md", root / "snippets.md"
            code, out = run_cli("brief", "--record", str(rec), "--out", str(brief_path), "--snippets", str(snip_path))
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads(out)["must_read"], 4)
            brief_text = brief_path.read_text(encoding="utf-8")
            snip_text = snip_path.read_text(encoding="utf-8")
            self.assertIn("必须读内容逐一复核（4 个", brief_text)
            self.assertIn("Hotelier网站SEO知识库0915.txt", brief_text)
            self.assertIn("Ductile iron pipe general industry article", snip_text)
            self.assertIn("ZX-100", snip_text)

            # check --require-reviewed blocks before review completes.
            code, out = run_cli("check", "--record", str(rec), "--require-reviewed")
            self.assertEqual(code, 1, out)
            self.assertEqual(json.loads(out)["unreviewed_suspects"], 4)

            # apply rejects E decision with empty reason_note.
            bad_dec = root / "bad.jsonl"
            bad_dec.write_text(json.dumps({
                "item_id": by_rel["Hotelier网站SEO知识库0915.txt"]["item_id"],
                "decision": "E", "reason_code": "seo_ops", "reason_note": "",
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            code, out = run_cli("apply", "--record", str(rec), "--decisions", str(bad_dec))
            self.assertEqual(code, 1, out)

            # apply reviews all 4 suspect files, supporting both explicit cus_note and auto CUS on external_article.
            seo_id = by_rel["Hotelier网站SEO知识库0915.txt"]["item_id"]
            pipe_id = by_rel["Ductile+Iron+Pipe+Guide.doc"]["item_id"]
            clamp_id = by_rel["What+are+the+advantages+of+clamps.doc"]["item_id"]
            cloud_id = by_rel["xhl-cn-cos01.leadscloud.com_product123.txt"]["item_id"]
            dec_file = root / "decisions.jsonl"
            dec_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
                {"item_id": seo_id, "decision": "A", "reason_code": "reviewed", "reason_note": "客户网站知识库正文，纳入"},
                {"item_id": pipe_id, "decision": "D", "reason_code": "external_article",
                 "reason_note": "无公司名与型号，疑似行业科普转载",
                 "cus_note": "请确认这篇球墨铸铁管文章是不是贵司自己的内容？要不要放进知识库？"},
                {"item_id": clamp_id, "decision": "D", "reason_code": "external_article",
                 "reason_note": "疑似外部行业文章"},
                {"item_id": cloud_id, "decision": "A", "reason_code": "reviewed",
                 "reason_note": "含贵司产品型号 ZX-100，纳入"},
            ]) + "\n", encoding="utf-8")
            code, out = run_cli("apply", "--record", str(rec), "--decisions", str(dec_file))
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads(out)["ask_client"], 2)

            # check --require-reviewed now passes and summary renders CUS questions & clickable original links.
            code, out = run_cli("check", "--record", str(rec), "--require-reviewed")
            self.assertEqual(code, 0, out)
            self.assertTrue(json.loads(out)["verified"])
            summary_text = (rec / "初筛说明.md").read_text(encoding="utf-8")
            self.assertIn("转CUS：请确认这篇球墨铸铁管文章是不是贵司自己的内容", summary_text)
            self.assertIn("是不是贵司自己的内容？是不是竞对或行业文章？要不要放进知识库？", summary_text)
            self.assertIn("[打开原件](file://", summary_text)
            self.assertIn("Ductile+Iron+Pipe+Guide.doc", summary_text)

            # kb_next plan carries ask_client_hint + file_path + file_uri; apply-plan merges ask_client.json.
            out_dir, cfg = root / "run", root / "kb-config.json"
            cfg.write_text(json.dumps({"project_id": "P-910", "company": "示例科技"}, ensure_ascii=False), encoding="utf-8")
            proc_plan = subprocess.run(
                [sys.executable, str(SCRIPTS / "kb_next.py"),
                 "plan", "--package", str(rec), "--out", str(out_dir), "--config", str(cfg), "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc_plan.returncode, 0, proc_plan.stdout + "\n" + proc_plan.stderr)
            plan_json = json.loads(proc_plan.stdout)
            d_by_id = {x["item_id"]: x for x in plan_json["d_undecided"]}
            self.assertIn("是不是贵司自己的内容", d_by_id[pipe_id]["ask_client_hint"])
            self.assertTrue(d_by_id[pipe_id]["file_path"].endswith("Ductile+Iron+Pipe+Guide.doc"))
            self.assertTrue(d_by_id[pipe_id]["file_uri"].startswith("file://"))
            plan_md = (out_dir / kb_common.BUILD_DIRECTORY / "stage1-plan.md").read_text(encoding="utf-8")
            self.assertIn(f"[Ductile+Iron+Pipe+Guide.doc]({d_by_id[pipe_id]['file_uri']})", plan_md)
            self.assertIn("请确认这篇球墨铸铁管文章是不是贵司自己的内容", plan_md)

            proc_apply = subprocess.run(
                [sys.executable, str(SCRIPTS / "kb_next.py"),
                 "apply-plan", "--out", str(out_dir), "--config", str(cfg),
                 "--approved-by", "测试员", "--evidence", "同意"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc_apply.returncode, 0, proc_apply.stdout + "\n" + proc_apply.stderr)
            merged_cfg = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertIn(pipe_id, merged_cfg.get("ask_client") or {})
            self.assertIn(clamp_id, merged_cfg.get("ask_client") or {})

    def test_empty_shell_docx_all_doc_previews_and_ocr_image_brief(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, rec = root / "raw", root / "record"
            # 1) Non-zero-byte placeholder .docx with arbitrary name (no keyword in filename) -> auto suspect_empty_content.
            make_zip(src / "资料A.docx", [
                ("word/document.xml", b"<w:document><w:body><w:p><w:r><w:t>\xe6\x9a\x82\xe6\x97\xa0</w:t></w:r></w:p></w:body></w:document>"),
            ])
            # 2) Image-only .docx (no text, has word/media/img1.png) -> must NOT be falsely flagged as empty shell.
            make_zip(src / "产品画册图.docx", [
                ("word/document.xml", b"<w:document><w:body></w:body></w:document>"),
                ("word/media/img1.png", b"\x89PNGfake"),
            ])
            # 3) Chinese science/Q&A article with arbitrary filename (not matching any regex) -> previewed in brief.
            write_file(src / "管件小课堂.doc",
                       b"\xd0\xcf\x11\xe0" + "什么是拆卸接头及其用途？本文介绍管道行业通用安装知识。".encode("utf-16le"))
            # 4) Plain product photo vs certificate photo (hinted for OCR).
            write_file(src / "产品图/IMG_001.jpg", b"\xff\xd8\xff\xe0photo")
            write_file(src / "证书资质/ISO9001证书.jpg", b"\xff\xd8\xff\xe0cert")

            code, out = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-911", "--company", "示例科技")
            self.assertEqual(code, 0, out)
            by_rel = {r["relpath"]: r for r in kb_common.read_screen_rows(rec)}
            self.assertEqual((by_rel["资料A.docx"]["decision"], by_rel["资料A.docx"]["reason_code"]),
                             ("D", "suspect_empty_content"))
            self.assertEqual(by_rel["产品画册图.docx"]["decision"], "A")
            self.assertEqual(by_rel["管件小课堂.doc"]["decision"], "A")
            self.assertEqual(by_rel["产品图/IMG_001.jpg"]["needs_ocr"], "否")
            self.assertEqual(by_rel["证书资质/ISO9001证书.jpg"]["needs_ocr"], "是")

            brief_path = root / "brief.md"
            code, out = run_cli("brief", "--record", str(rec), "--out", str(brief_path))
            self.assertEqual(code, 0, out)
            meta = json.loads(out)
            self.assertEqual(meta["must_read"], 1)
            self.assertEqual(meta["ocr_image_candidates"], 1)
            brief_text = brief_path.read_text(encoding="utf-8")
            self.assertIn("资料A.docx", brief_text)
            self.assertIn("什么是拆卸接头及其用途", brief_text)
            self.assertIn("可能含文字的图片（1 张", brief_text)
            self.assertIn("ISO9001证书.jpg", brief_text)
            self.assertNotIn("IMG_001.jpg", brief_text)

            # Agent excludes empty shell, flags Chinese article D->CUS, and marks cert image needs_ocr=true.
            dec = root / "decisions.jsonl"
            dec.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
                {"item_id": by_rel["资料A.docx"]["item_id"], "decision": "E", "reason_code": "placeholder",
                 "reason_note": "仅含“暂无”二字，空壳占位文档"},
                {"item_id": by_rel["管件小课堂.doc"]["item_id"], "decision": "D", "reason_code": "external_article",
                 "reason_note": "开头为通用行业科普，无公司名与型号"},
                {"item_id": by_rel["证书资质/ISO9001证书.jpg"]["item_id"], "decision": "A", "reason_code": "reviewed",
                 "reason_note": "ISO 资质证书图，需识字入库", "needs_ocr": True},
            ]) + "\n", encoding="utf-8")
            self.assertEqual(run_cli("apply", "--record", str(rec), "--decisions", str(dec))[0], 0)
            self.assertEqual(run_cli("check", "--record", str(rec), "--require-reviewed")[0], 0)
            summary_text = (rec / "初筛说明.md").read_text(encoding="utf-8")
            self.assertIn("## 图片与音视频素材分工", summary_text)
            self.assertIn("纯配图/音视频素材（不识别文字）**：图片 1 张", summary_text)
            self.assertIn("需识别文字的图片（1 张，`needs_ocr=是`）", summary_text)
            self.assertIn("ISO9001证书.jpg", summary_text)
            self.assertGreaterEqual(summary_text.count("[打开原件](file://"), 2)

    def test_embedded_package_audit_override_and_unified_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            write_file(src / "公司简介.txt", "测试科技主营射频微波仪器。")
            pkg = src / "02_初筛包"
            ok_file = write_file(pkg / "A-原文保留/产品资料/手册.txt", "型号 S100 规格参数。")
            pay_file = write_file(pkg / "A-原文保留/产品资料/PAYMENT_RECEIPT_2026.txt", "Payment to company USD 2220 invoice.")
            write_file(pkg / "审计记录/package-manifest.json", json.dumps({
                "assets": [
                    {"item_id": "old-ok", "display_name": "手册.txt", "decision": "A", "resource_type": "product",
                     "asset_kind": "document", "source_hash": hashlib.sha256(ok_file.read_bytes()).hexdigest(),
                     "byte_size": ok_file.stat().st_size, "path": "A-原文保留/产品资料/手册.txt",
                     "copy_status": "copied", "usable_as_fact": True, "pending_client_review": False, "pending_units": []},
                    {"item_id": "old-pay", "display_name": "PAYMENT_RECEIPT_2026.txt", "decision": "A", "resource_type": "product",
                     "asset_kind": "document", "source_hash": hashlib.sha256(pay_file.read_bytes()).hexdigest(),
                     "byte_size": pay_file.stat().st_size, "path": "A-原文保留/产品资料/PAYMENT_RECEIPT_2026.txt",
                     "copy_status": "copied", "usable_as_fact": True, "pending_client_review": False, "pending_units": []},
                ]
            }, ensure_ascii=False))

            code, _ = run_cli("scan", "--source", str(src), "--record", str(rec), "--project-id", "P-910", "--company", "测试科技")
            self.assertEqual(code, 0)
            summary_text = (rec / "初筛说明.md").read_text(encoding="utf-8")
            self.assertIn("合并总览（原位扫描 + 已有初筛包", summary_text)
            self.assertIn("PAYMENT_RECEIPT_2026.txt", summary_text)

            chk_code, chk_out = run_cli("check", "--record", str(rec), "--require-reviewed")
            self.assertEqual(chk_code, 1)
            self.assertEqual(json.loads(chk_out)["unreviewed_embedded_suspects"], 1)

            dec = root / "emb-decisions.jsonl"
            dec.write_text(json.dumps({"item_id": "old-pay", "decision": "E", "reason_code": "order_finance",
                                       "reason_note": "旧初筛包误标 A 的付款水单"}) + "\n", encoding="utf-8")
            app_code, app_out = run_cli("apply", "--record", str(rec), "--decisions", str(dec))
            self.assertEqual(app_code, 0, app_out)
            self.assertEqual(json.loads(app_out)["embedded_applied"], 1)
            chk_code2, chk_out2 = run_cli("check", "--record", str(rec), "--require-reviewed")
            self.assertEqual(chk_code2, 0, chk_out2)
            self.assertEqual(json.loads(chk_out2)["unreviewed_embedded_suspects"], 0)

            pkgs = kb_common.expand_packages([rec])
            emb_loaded = kb_common.load_package(pkgs[1])
            by_id = {a["item_id"]: a for a in emb_loaded["assets"]}
            self.assertEqual(by_id["old-pay"]["decision"], "E")
            self.assertFalse(by_id["old-pay"]["importable"])
            self.assertEqual(by_id["old-ok"]["decision"], "A")

    def test_embedded_package_unified_rescreen_keeps_c_and_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            write_file(src / "公司简介.txt", "测试科技主营紧固件与标准件出口。")
            pkg = src / "02_初筛包"
            f_ship = write_file(pkg / "D-待定/邮箱/附件/Shipping Documents For PO1.txt", "shipping doc")
            f_mtc = write_file(pkg / "D-待定/邮箱/附件/MTC -DIN933 M10.txt", "mtc cert")
            f_drw = write_file(pkg / "D-待定/邮箱/附件/M8 Washer Drawing.txt", "drawing spec")
            f_drw_dup = write_file(pkg / "D-待定/邮箱/附件/M8 Washer Drawing(1).txt", "drawing spec")
            f_unclear = write_file(pkg / "D-待定/邮箱/附件/000037161.txt", "some unclear content")
            f_c = write_file(pkg / "C-知识点/来源文件/2026-01-01--mail.md", "交期 15 天。")
            f_b = write_file(pkg / "B-待清理/DIN934-Standard.txt", "DIN934 standard table")

            def _asset(iid: str, path: Path, rel: str, dec: str) -> dict:
                return {
                    "item_id": iid, "display_name": path.name, "decision": dec,
                    "resource_type": "product", "asset_kind": "document",
                    "source_hash": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "byte_size": path.stat().st_size, "path": rel,
                    "copy_status": "copied", "usable_as_fact": dec == "A",
                    "pending_client_review": False, "pending_units": [],
                }

            write_file(pkg / "审计记录/package-manifest.json", json.dumps({
                "assets": [
                    _asset("emb-ship", f_ship, "D-待定/邮箱/附件/Shipping Documents For PO1.txt", "D"),
                    _asset("emb-mtc", f_mtc, "D-待定/邮箱/附件/MTC -DIN933 M10.txt", "D"),
                    _asset("emb-drw", f_drw, "D-待定/邮箱/附件/M8 Washer Drawing.txt", "D"),
                    _asset("emb-drw-dup", f_drw_dup, "D-待定/邮箱/附件/M8 Washer Drawing(1).txt", "D"),
                    _asset("emb-unclear", f_unclear, "D-待定/邮箱/附件/000037161.txt", "D"),
                    _asset("emb-c1", f_c, "C-知识点/来源文件/2026-01-01--mail.md", "C"),
                    _asset("emb-b1", f_b, "B-待清理/DIN934-Standard.txt", "B"),
                    {"item_id": "emb-e-ghost", "display_name": "未复制的旧排除项.pdf", "decision": "E",
                     "resource_type": "other", "asset_kind": "document", "source_hash": "", "byte_size": 100,
                     "path": None, "copy_status": "skipped", "usable_as_fact": False,
                     "pending_client_review": False, "pending_units": []},
                ]
            }, ensure_ascii=False))

            code, out = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-912", "--company", "测试科技")
            self.assertEqual(code, 0, out)

            pkgs = kb_common.expand_packages([rec])
            loaded = kb_common.load_package(pkgs[1])
            by_id = {a["item_id"]: a for a in loaded["assets"]}
            # IDs preserved, C untouched, D/B rescreened by new rules
            self.assertEqual(set(by_id.keys()), {"emb-ship", "emb-mtc", "emb-drw", "emb-drw-dup", "emb-unclear", "emb-c1", "emb-b1", "emb-e-ghost"})
            self.assertEqual(by_id["emb-c1"]["decision"], "C")
            self.assertEqual(by_id["emb-e-ghost"]["decision"], "E")
            self.assertEqual(by_id["emb-ship"]["decision"], "E")
            self.assertEqual(by_id["emb-mtc"]["decision"], "E")
            self.assertEqual(by_id["emb-drw"]["decision"], "A")
            self.assertEqual(by_id["emb-drw-dup"]["decision"], "E")
            self.assertEqual(by_id["emb-b1"]["decision"], "A")
            self.assertEqual(by_id["emb-unclear"]["decision"], "D")
            self.assertIn("旧初筛包判 D", by_id["emb-drw"]["screen_note"])
            self.assertIn("旧初筛包判 B", by_id["emb-b1"]["screen_note"])

            # Sniff works on embedded item_id
            s_code, s_out = run_cli("sniff", "--record", str(rec), "--id", "emb-unclear")
            self.assertEqual(s_code, 0, s_out)
            self.assertIn("some unclear content", s_out)

            # Agent override survives rescan (breakpoint resume)
            dec = root / "dec.jsonl"
            dec.write_text(json.dumps({"item_id": "emb-unclear", "decision": "A", "reason_code": "reviewed",
                                       "reason_note": "首页确认为产品规格表"}) + "\n", encoding="utf-8")
            self.assertEqual(run_cli("apply", "--record", str(rec), "--decisions", str(dec))[0], 0)
            self.assertEqual(run_cli("scan", "--source", str(src), "--record", str(rec),
                                     "--project-id", "P-912", "--company", "测试科技")[0], 0)
            pkgs2 = kb_common.expand_packages([rec])
            by_id2 = {a["item_id"]: a for a in kb_common.load_package(pkgs2[1])["assets"]}
            self.assertEqual(by_id2["emb-unclear"]["decision"], "A")
            self.assertEqual(by_id2["emb-c1"]["decision"], "C")

    def test_embedded_overrides_isolated_per_package_and_order_independent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "raw"
            rec = root / "record"
            write_file(src / "公司简介.txt", "测试科技主营工业控制器。")

            # Two separate embedded packages that happen to share the exact same item_id "dup-001"
            pkg_a = src / "旧包A"
            fa = write_file(pkg_a / "D-待定/Shipping Documents For PO1.txt", "shipping a")
            write_file(pkg_a / "审计记录/package-manifest.json", json.dumps({
                "assets": [{
                    "item_id": "dup-001", "display_name": "Shipping Documents For PO1.txt", "decision": "D",
                    "resource_type": "product", "asset_kind": "document",
                    "source_hash": hashlib.sha256(fa.read_bytes()).hexdigest(),
                    "byte_size": fa.stat().st_size, "path": "D-待定/Shipping Documents For PO1.txt",
                    "copy_status": "copied", "usable_as_fact": False, "pending_client_review": False, "pending_units": [],
                }]
            }, ensure_ascii=False))

            pkg_b = src / "旧包B"
            fb = write_file(pkg_b / "D-待定/M8 Washer Drawing.txt", "drawing b")
            write_file(pkg_b / "审计记录/package-manifest.json", json.dumps({
                "assets": [{
                    "item_id": "dup-001", "display_name": "M8 Washer Drawing.txt", "decision": "D",
                    "resource_type": "product", "asset_kind": "document",
                    "source_hash": hashlib.sha256(fb.read_bytes()).hexdigest(),
                    "byte_size": fb.stat().st_size, "path": "D-待定/M8 Washer Drawing.txt",
                    "copy_status": "copied", "usable_as_fact": False, "pending_client_review": False, "pending_units": [],
                }]
            }, ensure_ascii=False))

            # Also a zipped embedded package unpacked under rec/解压/... to verify direct load_package discovery
            z_bytes = b"shipping manifest zip"
            z_manifest = json.dumps({
                "assets": [{
                    "item_id": "zip-emb-1", "display_name": "Booking Form.txt", "decision": "D",
                    "resource_type": "product", "asset_kind": "document",
                    "source_hash": hashlib.sha256(z_bytes).hexdigest(),
                    "byte_size": len(z_bytes), "path": "D-待定/Booking Form.txt",
                    "copy_status": "copied", "usable_as_fact": False, "pending_client_review": False, "pending_units": [],
                }]
            }, ensure_ascii=False).encode("utf-8")
            make_zip(src / "旧包C.zip", [
                ("旧包C/审计记录/package-manifest.json", z_manifest),
                ("旧包C/D-待定/Booking Form.txt", z_bytes),
            ])

            code, out = run_cli("scan", "--source", str(src), "--record", str(rec),
                                "--project-id", "P-913", "--company", "测试科技")
            self.assertEqual(code, 0, out)

            pkgs = kb_common.expand_packages([rec])
            by_name = {p.name: kb_common.load_package(p)["assets"][0] for p in pkgs[1:]}
            # Per-package isolation: dup-001 in 旧包A is E, dup-001 in 旧包B is A
            self.assertEqual(by_name["旧包A"]["decision"], "E")
            self.assertEqual(by_name["旧包B"]["decision"], "A")

            # Order-independent fallback: clear global cache and load unpacked embedded package directly
            zip_emb_path = next(p for p in pkgs[1:] if p.name == "旧包C")
            kb_common._EMBEDDED_OVERRIDES.clear()
            direct_loaded = kb_common.load_package(zip_emb_path)["assets"][0]
            self.assertEqual(direct_loaded["decision"], "E")

    def test_packaging_supplier_report_rule_excludes_packaging_reports_but_keeps_catalogs(self) -> None:
        rules = screen_sources.load_rules()
        should_exclude = [
            "Corrugating medium瓦楞纸PVC、PCN等报告(英文).pdf",
            "Liner board 箱纸板卤素Halogen报告（英文）.pdf",
            "PFAS; Cardboard 箱纸板全氟和多氟烷基化合物报告.pdf",
            "Heavy Metal Test Report for Carton.pdf",
            "Stretch film – REACHSVHC documentation.pdf",
            "TDS;PE stretch film.docx",
            "TDS;PET Strapping Band.docx",
            "TDS;plywood.docx",
            "TDS;AL-MH used for labels.pdf",
            "REACH(SVHC); PE winding film (stretch film).pdf",
            "Heavy Metal Test Report for Wooden Pallet(din571&hanger bolts).pdf",
            "RoHS;packing buckle NGBEC26004042210(NBP26-004088)-Final.pdf",
            "REACH(SVHC); self-adhesive tape.pdf",
            "REACH；art paper Used for labels (1).pdf",
            "REACH; plywood.pdf",
            "SGS;OFFSET INK-BLACK.pdf",
            "Heavy Metals;RoHS; WATER BASED INK 水性油墨 重金属.pdf",
        ]
        for name in should_exclude:
            dec, code, _ = screen_sources.rule_decision(name, 1024, rules)
            self.assertEqual((dec, code), ("E", "packaging_supplier_report"), name)

        batch_qc_exclude = [
            "Mill cert for DIN933 M12×35.pdf",
            "PPWR-Technical_Documentation - Supplier Request.xlsx",
            "（25Q4）嘉善三鑫新材料股份有限公司Template\xa0for\xa0suppliers\xa0+\xa0guidance_EFDA(1).xlsx",
        ]
        for name in batch_qc_exclude:
            dec, code, _ = screen_sources.rule_decision(name, 1024, rules)
            self.assertEqual((dec, code), ("E", "batch_qc_or_ops"), name)

        should_keep = [
            "Carton Box Product Catalog.pdf",
            "Concrete Bolt Catalog.pdf",
            "ISO 9001 Certificate.pdf",
            "Qewitco E-Catalogue_2025.pdf",
        ]
        for name in should_keep:
            dec, code, _ = screen_sources.rule_decision(name, 1024, rules)
            self.assertNotEqual(code, "packaging_supplier_report", name)

    def test_shipping_logistics_does_not_exclude_bl_model_prefixes(self) -> None:
        rules = screen_sources.load_rules()
        product_models = [
            "BL-CSFGHG-2.5X11.pdf",
            "BL-YW-IR1902D液位传感器.pdf",
            "产品规格书BL-3548-ELF.pdf",
            "BL_1002_Datasheet.pdf",
        ]
        for name in product_models:
            dec, code, _ = screen_sources.rule_decision(name, 2048, rules)
            self.assertEqual(dec, "A", f"{name} unexpectedly got {dec}/{code}")
            self.assertNotEqual(code, "shipping_logistics", name)

        real_bl_docs = [
            "Sea BL 202601.pdf",
            "Draft BL 8899.pdf",
            "Telex BL.pdf",
            "Original_BL_2026.pdf",
            "BL copy.pdf",
            "BL-No-12345.pdf",
            "Bill of Lading.pdf",
            "海运提单.pdf",
        ]
        for name in real_bl_docs:
            dec, code, _ = screen_sources.rule_decision(name, 2048, rules)
            self.assertEqual((dec, code), ("E", "shipping_logistics"), name)

    def test_brief_shows_deterministic_exclude_samples_and_mass_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw"
            rec = root / "record"
            write_file(raw / "BL-1001.pdf", b"%PDF-1.4\nhello")
            for idx in range(10):
                write_file(raw / f"Draft BL {idx:02d}.pdf", b"%PDF-1.4\nshipping")
            code, out = run_cli("scan", "--source", str(raw), "--record", str(rec), "--project-id", "P-903", "--company", "百灵电子")
            self.assertEqual(code, 0, out)
            code, brief_out = run_cli("brief", "--record", str(rec))
            self.assertEqual(code, 0, brief_out)
            self.assertIn("BL-1001.pdf", brief_out)
            self.assertIn("批量排除抽查提醒", brief_out)
            self.assertIn("Draft BL 00.pdf", brief_out)

    def test_audit_embedded_packages_never_promotes_legacy_e_emails_to_a(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            emb = root / "02_初筛包"
            rec = root / "02_初筛记录"
            rec.mkdir(parents=True)
            f1 = write_file(emb / "E-排除/无知识价值/正文/2026-11-23 安全通知 密码过期提醒.md", "密码提醒")
            f2 = write_file(emb / "E-排除/交易往来/正文/2026-11-19 Re_ price required.md", "询价")
            f3 = write_file(emb / "E-排除/交易往来/附件/MyDHL+ 用户手册.pdf", b"%PDF-1.4\nhello")
            f4 = write_file(emb / "E-排除/其他杂项.txt", "杂项")
            assets = []
            for iid, path, disp in (
                ("e-mail-1", "E-排除/无知识价值/正文/2026-11-23 安全通知 密码过期提醒.md", "2026-11-23 安全通知 密码过期提醒.md"),
                ("e-mail-2", "E-排除/交易往来/正文/2026-11-19 Re_ price required.md", "2026-11-19 Re_ price required.md"),
                ("e-att-1", "E-排除/交易往来/附件/MyDHL+ 用户手册.pdf", "MyDHL+ 用户手册.pdf"),
                ("e-other-1", "E-排除/其他杂项.txt", "其他杂项.txt"),
            ):
                p = emb / path
                assets.append({
                    "item_id": iid, "display_name": disp, "decision": "E",
                    "asset_kind": "document", "source_hash": hashlib.sha256(p.read_bytes()).hexdigest(),
                    "byte_size": p.stat().st_size, "path": path, "copy_status": "copied",
                })
            write_file(emb / "审计记录/package-manifest.json", json.dumps({"assets": assets}, ensure_ascii=False))
            rules = screen_sources.load_rules()
            screen_sources.audit_embedded_packages(rec, [str(emb)], rules, known_shas={})
            ov = json.loads((rec / screen_sources.EMBEDDED_OVERRIDES).read_text(encoding="utf-8"))
            for iid in ("e-mail-1", "e-mail-2", "e-att-1", "e-other-1"):
                self.assertEqual(ov[iid]["decision"], "E", f"{iid} should remain E, got {ov[iid]}")


if __name__ == "__main__":
    unittest.main()
