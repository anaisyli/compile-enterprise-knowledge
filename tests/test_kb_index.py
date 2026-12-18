import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import kb_index  # noqa: E402


def _write_doc(vault: Path, rel: str, frontmatter: dict[str, str], body: str) -> Path:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    fm_lines = ["---"] + [f"{k}: {v}" for k, v in frontmatter.items()] + ["---", ""]
    path.write_text("\n".join(fm_lines) + body, encoding="utf-8")
    return path


class TestKbIndexV3(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "vault_a"
        self.vault.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_build_v3_tables_footnotes_and_models(self) -> None:
        _write_doc(
            self.vault,
            "02_源资料/10_净化原文/产品画册/阀门样册.md",
            {
                "doc_id": '"DOC-VALVE-1"',
                "title": '"阀门样册"',
                "tier": '"T1"',
                "visibility": '"public"',
                "uses": '["article", "website"]',
                "status": '"有效"',
                "module": '"20_产品介绍"',
                "source_sha256": '"abc123raw"',
                "flags": "0",
            },
            """# 阀门样册

## 第 3 页

### Technical Data

| Model | Size (mm) | Pressure |
| --- | --- | --- |
| YFD71F | DN50-DN300 | PN16 |
| YFD72F | DN50-DN200 | PN10 |

注：PTFE 阀座适用温度 -10℃ 至 180℃。

## 第 4 页

### 复杂合并表

<table>
<tr><th colspan="2">Series</th><th>Rating</th></tr>
<tr><td>A</td><td>B</td><td>PN25</td></tr>
</table>
""",
        )
        info = kb_index.build(self.vault)
        self.assertEqual(info["schema_version"], 3)
        self.assertGreaterEqual(info["evidence"], 3)

        # Backward-compatible legacy search still works.
        legacy = kb_index.search(self.vault, "YFD71F", 5, None, None, ["原文"])
        self.assertTrue(any("YFD71F" in r["text"] for r in legacy))

        # Exact model search hits table_row with headers, page, and footnotes.
        res = kb_index.search_evidence(self.vault, "YFD71F 参数", models=["YFD71F"], allowed_use="article")
        self.assertEqual(res["status"], "ok")
        rows = [ev for ev in res["items"] if ev["kind"] == "table_row" and "YFD71F" in ev["exact_text"]]
        self.assertTrue(rows)
        row = rows[0]
        self.assertEqual(row["page_label"], "第 3 页")
        self.assertEqual(row["table_headers"], ["Model", "Size (mm)", "Pressure"])
        self.assertIn("PTFE 阀座", row["footnotes"])
        self.assertEqual(row["match_mode"], "exact_model")

        # Alias search (hyphenated) finds YFD71F as alias_model candidate without merging raw codes.
        alias_res = kb_index.search_evidence(self.vault, "YFD-71F", models=["YFD-71F"])
        self.assertTrue(any(ev.get("match_mode") == "alias_model" and "YFD71F" in ev["models"] for ev in alias_res["items"]))

        # Complex HTML table with colspan stays table_full with flag.
        full_res = kb_index.search_evidence(self.vault, "PN25")
        full_tables = [ev for ev in full_res["items"] if ev["kind"] == "table_full"]
        self.assertTrue(full_tables)
        self.assertIn("complex_table_merged_cells", full_tables[0]["risk_flags"])

    def test_v1_index_reports_needs_rebuild(self) -> None:
        idx_path = self.vault / kb_index.INDEX
        idx_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(idx_path)
        conn.execute("create table docs (doc_id text, title text, tier text, visibility text, module text, path text, status text, layer text, aliases text)")
        conn.execute("create virtual table chunks using fts5(doc_id unindexed, section unindexed, text unindexed, tokens)")
        conn.commit()
        conn.close()

        meta = kb_index.index_info(self.vault)
        self.assertTrue(meta["exists"])
        self.assertEqual(meta["schema_version"], 1)
        self.assertTrue(meta["needs_rebuild"])

        res = kb_index.search_evidence(self.vault, "YFD71F")
        self.assertEqual(res["status"], "needs_rebuild")

    def test_content_hash_changes_when_cleaned_markdown_edited(self) -> None:
        doc = _write_doc(
            self.vault,
            "02_源资料/10_净化原文/产品画册/样本.md",
            {
                "doc_id": '"DOC-1"',
                "title": '"样本"',
                "visibility": '"public"',
                "uses": '["article"]',
                "status": '"有效"',
                "source_sha256": '"same-raw-file-hash"',
            },
            "# 样本\n\n## 第 1 页\n\n型号 C203 齿数 16T。\n",
        )
        kb_index.build(self.vault)
        ev1 = kb_index.search_evidence(self.vault, "C203")["items"][0]

        doc.write_text(doc.read_text(encoding="utf-8").replace("16T", "18T"), encoding="utf-8")
        kb_index.build(self.vault)
        ev2 = kb_index.search_evidence(self.vault, "C203")["items"][0]

        self.assertEqual(ev1["source_sha256"], ev2["source_sha256"])
        self.assertNotEqual(ev1["content_sha256"], ev2["content_sha256"])
        self.assertNotEqual(ev1["evidence_id"], ev2["evidence_id"])

    def test_client_notes_indexed_and_mat_excluded(self) -> None:
        notes = self.vault / kb_index.CLIENT_NOTES
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(
            "\n".join([
                json.dumps({"id": "P-006-CUS-006.1", "question": "C203 齿数", "answer": "采用 18T", "from": "客户确认网页 JSON", "at": "2026-12-02"}, ensure_ascii=False),
                json.dumps({"id": "P-006-MAT-001.1", "question": "内部待核", "answer": "暂不公开", "from": "内部", "at": "2026-12-02"}, ensure_ascii=False),
            ]) + "\n",
            encoding="utf-8",
        )
        kb_index.build(self.vault)
        res = kb_index.search_evidence(self.vault, "C203 18T", layers=["客户确认"])
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["section"], "P-006-CUS-006.1")

    def test_unrelated_section_edit_does_not_change_evidence_version(self) -> None:
        doc = _write_doc(
            self.vault,
            "02_源资料/10_净化原文/catalog.md",
            {"doc_id": '"DOC-LOCAL"', "title": '"Catalog"', "visibility": '"public"',
             "uses": '["article"]', "status": '"有效"'},
            "# Catalog\n\n## Product\n\nSKU-123 power 10W.\n\n## Notes\n\nOld note.\n",
        )
        kb_index.build(self.vault)
        before = kb_index.search_evidence(self.vault, "SKU-123")["items"][0]

        doc.write_text(doc.read_text(encoding="utf-8").replace("Old note.", "Unrelated updated note."), encoding="utf-8")
        kb_index.build(self.vault)
        after = kb_index.search_evidence(self.vault, "SKU-123")["items"][0]

        self.assertEqual(before["evidence_id"], after["evidence_id"])
        self.assertEqual(before["content_sha256"], after["content_sha256"])

    def test_index_info_detects_source_changes_without_rebuild(self) -> None:
        doc = _write_doc(
            self.vault,
            "02_源资料/10_净化原文/catalog.md",
            {"doc_id": '"DOC-STALE"', "title": '"Catalog"', "visibility": '"public"',
             "uses": '["article"]', "status": '"有效"'},
            "# Catalog\n\n## Product\n\nSKU-123 power 10W.\n",
        )
        kb_index.build(self.vault)
        doc.write_text(doc.read_text(encoding="utf-8").replace("10W", "12W"), encoding="utf-8")

        info = kb_index.index_info(self.vault, verify_sources=True)

        self.assertTrue(info["needs_rebuild"])
        self.assertIn("来源文件", info["reason"])

    def test_appending_client_note_does_not_change_existing_evidence_hash(self) -> None:
        notes = self.vault / kb_index.CLIENT_NOTES
        notes.parent.mkdir(parents=True, exist_ok=True)
        first = json.dumps({"id": "P-001-CUS-001", "question": "SKU-123 power", "answer": "10W"}, ensure_ascii=False)
        second = json.dumps({"id": "P-001-CUS-002", "question": "SKU-456 power", "answer": "20W"}, ensure_ascii=False)
        notes.write_text(first + "\n", encoding="utf-8")
        kb_index.build(self.vault)
        before = kb_index.search_evidence(self.vault, "SKU-123", layers=["客户确认"])["items"][0]

        notes.write_text(first + "\n" + second + "\n", encoding="utf-8")
        kb_index.build(self.vault)
        after = kb_index.get_evidence(self.vault, [before["evidence_id"]])[before["evidence_id"]]

        self.assertEqual(before["content_sha256"], after["content_sha256"])


if __name__ == "__main__":
    unittest.main()
