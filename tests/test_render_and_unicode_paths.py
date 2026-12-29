from __future__ import annotations

import hashlib
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import kb_common  # noqa: E402
import render_kb  # noqa: E402


class TableSummaryAndUnicodePathTests(unittest.TestCase):
    def test_write_table_summary_omits_guard_term_group_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp)
            docs = {
                "DOC-1": {"doc_id": "DOC-1", "title": "产品报价参考", "file_name": "产品报价参考.md", "tier": "T3"},
            }
            statuses = {"DOC-1": "有效"}
            visible = [
                {
                    "doc_id": "DOC-1",
                    "kind": "row",
                    "status": "kept",
                    "group": "价格依据",
                    "cells": {"style": "S100", "name": "衰减器"},
                    "images": [],
                    "flags": [],
                },
                {
                    "doc_id": "DOC-1",
                    "kind": "row",
                    "status": "kept",
                    "group": "衰减器系列",
                    "cells": {"style": "S200", "name": "转接器"},
                    "images": [],
                    "flags": [],
                },
            ]
            count = render_kb.write_table_summary(clean, visible, docs, statuses)
            self.assertEqual(count, 2)
            text = (clean / "产品表/00_产品表汇总.md").read_text(encoding="utf-8")
            self.assertIn("[[产品报价参考|产品报价参考]]", text)
            self.assertNotIn("价格依据", text)
            self.assertIn("[[产品报价参考#衰减器系列|产品报价参考]]", text)

    def test_asset_and_route_file_resolve_nfc_nfd_variant_with_hash_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp)
            content = b"unicode-normalization-test"
            digest = hashlib.sha256(content).hexdigest()
            nfc_name = unicodedata.normalize("NFC", "António_Geschäftsführer.md")
            nfd_name = unicodedata.normalize("NFD", "António_Geschäftsführer.md")
            self.assertNotEqual(nfc_name, nfd_name)

            # Disk has NFD, manifest records NFC.
            disk_nfd = pkg / nfd_name
            disk_nfd.write_bytes(content)

            found = kb_common.asset_file(pkg, {"path": nfc_name, "source_hash": digest})
            self.assertEqual(found, disk_nfd)
            found_route = kb_common.route_file({"package": str(pkg), "path": nfc_name, "source_hash": digest})
            self.assertEqual(found_route, disk_nfd)

            # Wrong hash must not accept the fallback file.
            mismatch = kb_common.asset_file(pkg, {"path": nfc_name, "source_hash": "0" * 64})
            self.assertEqual(mismatch, pkg / nfc_name)

    def test_asset_file_resolves_nfd_query_to_nfc_disk_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp)
            content = b"nfc-on-disk"
            digest = hashlib.sha256(content).hexdigest()
            nfc_name = unicodedata.normalize("NFC", "İbrahim.md")
            nfd_name = unicodedata.normalize("NFD", "İbrahim.md")
            self.assertNotEqual(nfc_name, nfd_name)

            disk_nfc = pkg / nfc_name
            disk_nfc.write_bytes(content)

            found = kb_common.asset_file(pkg, {"path": nfd_name, "source_hash": digest})
            self.assertEqual(found, disk_nfc)

    def test_load_jsonl_preserves_unicode_line_separators_inside_strings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "records.jsonl"
            raw = '{"id": 1, "text": "a\u0085b\u2028c\u2029d"}\n{"id": 2, "text": "ok"}\n'
            path.write_text(raw, encoding="utf-8")
            rows = kb_common.load_jsonl(path)
            self.assertEqual(rows, [{"id": 1, "text": "a\u0085b\u2028c\u2029d"}, {"id": 2, "text": "ok"}])

    def test_flag_note_renders_anm_id_for_retained_brand_terms(self) -> None:
        block = {"flags": [{"type": "unverified_name", "terms": ["GOGO", "WOGAN"]}]}
        note = render_kb.flag_note(block, {"unverified_name_retained": "P-014-ANM-003"})
        self.assertIn("GOGO、WOGAN", note)
        self.assertIn("（P-014-ANM-003）", note)
        self.assertNotIn("（）", note)

    def test_section_heading_keeps_full_english_title_and_clips_at_word_boundary(self) -> None:
        import extract_blocks

        title = "A direct, documentation-led approach to research peptide enquiries."
        self.assertEqual(
            extract_blocks.group_for({"locator": "section 3", "text": f"{title}\nBody line."}, "正文"),
            title,
        )
        long_line = " ".join(["peptide"] * 25)  # 199 chars
        clipped = extract_blocks.group_for({"locator": "section 4", "text": long_line}, "正文")
        self.assertLessEqual(len(clipped), 120)
        self.assertTrue(clipped.endswith("peptide"), clipped)


if __name__ == "__main__":
    unittest.main()
