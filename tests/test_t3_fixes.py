from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import extract_blocks
import extract_package_text
import guard_blocks
import review_cells
from kb_common import write_json, write_jsonl


class T3FixesTests(unittest.TestCase):
    def test_excel_row_limit_raised_and_version_bumped(self) -> None:
        self.assertGreaterEqual(extract_package_text.MAX_ROWS_PER_SHEET, 50000)
        self.assertGreaterEqual(extract_package_text.READER_VERSIONS[".xlsx"], 4)
        self.assertGreaterEqual(extract_package_text.READER_VERSIONS[".xls"], 4)

    def test_slash_in_description_preserved_with_cell_items(self) -> None:
        text = "\n".join([
            "A1=Model; B1=Description",
            "A2=SMXBI0740X; B2=0.7-40 GHz / 15 dB / 150 mA.",
        ])
        stats: dict = {"sheets_without_header": [], "templates": {}, "unknown_headers": [], "rows_kept": 0}
        terms: list = []
        blocks = extract_blocks.sheet_blocks(
            doc_id="DOC-1", item_id="src-1", sheet="Mixers", label="Mixers", text=text,
            rules=[], header_map={}, images={}, stats=stats, terms=terms, column_overrides={},
        )
        self.assertEqual(len(blocks), 1)
        blk = blocks[0]
        self.assertIn("cell_items", blk)
        desc_items = [i for i in blk["cell_items"] if i["role"] == "description"]
        self.assertEqual(len(desc_items), 1)
        self.assertEqual(desc_items[0]["text"], "0.7-40 GHz / 15 dB / 150 mA.")

        # Judging with role-scoped key keeps the entire slash-containing description intact
        key = review_cells.cell_key_for("description", "0.7-40 GHz / 15 dB / 150 mA.")
        style_key = review_cells.cell_key_for("style", "SMXBI0740X")
        decisions = {
            key: {"cell_key": key, "decision": "keep"},
            style_key: {"cell_key": style_key, "decision": "keep"},
        }
        guard_blocks.apply_cell_decisions(blk, decisions)
        self.assertTrue(blk["judged"])
        self.assertEqual(blk["cells"]["description"], "0.7-40 GHz / 15 dB / 150 mA.")

    def test_legacy_text_only_decision_key_remains_valid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            build = Path(td)
            write_jsonl(build / "docs.jsonl", [{"doc_id": "DOC-1", "tier": "T3", "title": "产品表-A"}])
            write_jsonl(build / "blocks-raw.jsonl", [{
                "block_id": "BLK-1", "doc_id": "DOC-1", "kind": "row", "sheet_name": "S1",
                "cells": {"style": "AB-100", "description": "Waterproof housing"},
                "cell_items": [
                    {"col": "A", "role": "style", "text": "AB-100"},
                    {"col": "B", "role": "description", "text": "Waterproof housing"},
                ],
            }])
            cdir = build / "cell-review"
            cdir.mkdir(parents=True)
            # Legacy keys (without role prefix)
            write_jsonl(cdir / "decisions.jsonl", [
                {"cell_key": review_cells.cell_key("AB-100"), "decision": "keep"},
                {"cell_key": review_cells.cell_key("Waterproof housing"), "decision": "keep"},
            ])
            prog = review_cells.progress_in(build)
            self.assertEqual(prog, {"cells_total": 2, "cells_decided": 2})

            blk = {
                "cells": {"style": "AB-100", "description": "Waterproof housing"},
                "cell_items": [
                    {"col": "A", "role": "style", "text": "AB-100"},
                    {"col": "B", "role": "description", "text": "Waterproof housing"},
                ],
            }
            decisions = {
                review_cells.cell_key("AB-100"): {"decision": "keep"},
                review_cells.cell_key("Waterproof housing"): {"decision": "keep"},
            }
            guard_blocks.apply_cell_decisions(blk, decisions)
            self.assertTrue(blk["judged"])
            self.assertEqual(blk["cells"]["description"], "Waterproof housing")

    def test_competitor_benchmark_header_denied_and_never_auto_kept(self) -> None:
        for hdr in ("基准型号", "对标竞品Model", "Competitor Model", "参考型号"):
            self.assertIsNotNone(extract_blocks.DENY_HEADER.search(hdr), f"Expected DENY_HEADER to match {hdr}")
        self.assertFalse(review_cells.safe_auto_keep(
            {"role": "style", "text": "PE2010", "benchmark": True}, set(), None
        ))

    def test_above_table_slash_category_list_not_learned_as_customer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            build = Path(td)
            write_jsonl(build / "removed-terms.jsonl", [
                {"term": "Duplexer / Diplexer / Multiplexer", "item_id": "src-1", "origin": "above_table"},
                {"term": "AcmeCorp", "item_id": "src-1", "origin": "customer_column"},
            ])
            cfg = {"own_terms": [], "own_domains": [], "deny_terms": []}
            terms = guard_blocks.build_terms(build, {}, [], cfg, {}, set())
            self.assertNotIn("Diplexer", terms["soft"])
            self.assertNotIn("Multiplexer", terms["soft"])
            self.assertIn("AcmeCorp", terms["soft"])

    def test_audit_t3_quality_catches_vanished_sheet_and_emptied_desc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            build = Path(td)
            write_jsonl(build / "docs.jsonl", [{"doc_id": "DOC-1", "tier": "T3", "title": "总表"}])
            raw = [
                {"block_id": f"R{i}", "doc_id": "DOC-1", "kind": "row", "sheet_name": "06 Circulators",
                 "cells": {"style": f"C{i}", "description": f"Desc {i}"}}
                for i in range(6)
            ] + [
                {"block_id": f"D{i}", "doc_id": "DOC-1", "kind": "row", "sheet_name": "Limiters",
                 "cells": {"style": f"L{i}", "description": f"Desc {i}"}}
                for i in range(6)
            ]
            kept = [
                {"block_id": f"D{i}", "doc_id": "DOC-1", "kind": "row", "sheet_name": "Limiters",
                 "status": "kept", "cells": {"style": f"L{i}"}}
                for i in range(6)
            ]
            write_jsonl(build / "blocks-raw.jsonl", raw)
            write_jsonl(build / "blocks.jsonl", kept)
            issues = review_cells.audit_t3_quality(build)
            joined = "\n".join(issues)
            self.assertIn("整页消失", joined)
            self.assertIn("描述列整列清空", joined)


if __name__ == "__main__":
    unittest.main()
