#!/usr/bin/env python3
"""Tests for safe project ID renaming (P-010 -> P-001)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from kb_rename_project import rename_project  # noqa: E402
from publish_vault import RECEIPT, normalized_hash  # noqa: E402


class RenameProjectTests(unittest.TestCase):
    def _build_fixture_vault(self, root: Path) -> Path:
        vault = root / "P-010_示例公司知识库"
        state = vault / "05_数据与审核/70_构建状态"
        archive = vault / "05_数据与审核/60_版本归档/10_正式知识历史"
        ledger = vault / "05_数据与审核/30_异常与待决定/10_待客户补充"
        source = vault / "02_源资料/10_净化原文/公司资料"
        curation = state / "curation/company"
        tasks = vault / "04_文章任务/10_写作记录/2026-article"
        for d in (vault / "01_工作台", state, archive, ledger, source, curation, tasks, vault / "03_正式知识/10_客户知识/10_公司概述"):
            d.mkdir(parents=True, exist_ok=True)

        (vault / "01_工作台/10_项目基础信息.md").write_text(
            f"# 项目基础信息\n\n- 项目ID：P-010\n- Obsidian项目路径：{vault}\n",
            encoding="utf-8",
        )
        (source / "说明书.md").write_text("# 说明书\n\n## 第 1 页\n\n> 🕒 待客户确认（P-010-CUS-001.1）\n", encoding="utf-8")
        (source / "其他-P-010-CUS-002-客户答复.md").write_text("# 客户答复\n\n确认口径。\n", encoding="utf-8")
        (ledger / "01_待客户补充事项.md").write_text(
            "# 待客户补充事项\n\n- 项目ID：P-010\n\n### P-010-CUS-001｜参数核实\n",
            encoding="utf-8",
        )
        (vault / "03_正式知识/10_客户知识/10_公司概述/公司-概况.md").write_text(
            "# 公司概况\n\n"
            "- 口径 [[P-010_示例公司知识库/05_数据与审核/30_异常与待决定/10_待客户补充/01_待客户补充事项#P-010-CUS-001｜参数核实|客户确认 P-010-CUS-001.1]]\n"
            "- 原件 [[P-010_示例公司知识库/02_源资料/10_净化原文/公司资料/其他-P-010-CUS-002-客户答复|答复原件]]\n",
            encoding="utf-8",
        )
        (archive / "old.md").write_text("归档快照：P-010-CUS-001 保留原编号 [[P-010_示例公司知识库/02_源资料/10_净化原文/公司资料/说明书]]\n", encoding="utf-8")
        (curation / "page.md").write_text("- 现行口径 {{cus:P-010-CUS-001.1}}\n", encoding="utf-8")
        (tasks / "引用追溯.md").write_text("- 引用 [[P-010_示例公司知识库/02_源资料/10_净化原文/公司资料/说明书|说明书]]\n", encoding="utf-8")
        (vault / "04_文章任务/00_文章台账.md").write_text("| [[P-010_示例公司知识库/04_文章任务/10_写作记录/2026-article/引用追溯|追溯]] |\n", encoding="utf-8")

        (state / "kb-config.json").write_text(json.dumps({
            "project_id": "P-010",
            "company": "示例公司",
            "client_confirmation": {
                "writing_guards": [{"id": "P-010-CUS-001", "answerId": "P-010-CUS-001.1", "value": "100"}],
                "source_review": {"b1": {"doc_id": "D1", "answer_ids": ["P-010-CUS-001.1"]}},
                "curation_notes": {"company": [{"id": "P-010-CUS-001", "text": "待确认"}]},
            },
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        (state / "governance-state.json").write_text(json.dumps({
            "schema": "governance-state.v2",
            "items": {
                "P-010-CUS-001": {
                    "id": "P-010-CUS-001", "ledger": "CUS", "status": "sent",
                    "members": {"P-010-CUS-001.1": {"status": "sent"}},
                },
            },
        }, ensure_ascii=False), encoding="utf-8")
        (state / "governance.json").write_text(json.dumps({
            "CUS": [{"id": "P-010-CUS-001", "items": [{"sub_id": "P-010-CUS-001.1"}]}],
            "MAT": [], "ANM": [],
        }, ensure_ascii=False), encoding="utf-8")
        (state / "writing-guards.json").write_text(json.dumps({"guards": [{"id": "P-010-CUS-001"}]}, ensure_ascii=False), encoding="utf-8")
        (state / "client-notes.jsonl").write_text(json.dumps({"id": "P-010-CUS-001.1", "answer": "已确认"}) + "\n", encoding="utf-8")

        tracked = [
            "01_工作台/10_项目基础信息.md",
            "02_源资料/10_净化原文/公司资料/说明书.md",
            "03_正式知识/10_客户知识/10_公司概述/公司-概况.md",
            "05_数据与审核/30_异常与待决定/10_待客户补充/01_待客户补充事项.md",
        ]
        receipt = vault / RECEIPT
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps({"files": {k: normalized_hash(vault / k) for k in tracked}}, ensure_ascii=False, indent=2), encoding="utf-8")
        return vault

    def test_dry_run_and_rename_preserve_state_and_verify_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = self._build_fixture_vault(root)

            dry = rename_project(vault, "P-001", dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["old_id"], "P-010")
            self.assertEqual(dry["new_id"], "P-001")
            self.assertEqual(dry["sent_cus_warning"], ["P-010-CUS-001"])
            self.assertTrue(vault.is_dir())
            self.assertFalse((root / "P-001_示例公司知识库").exists())

            real = rename_project(vault, "P-001", dry_run=False)
            new_vault = root / "P-001_示例公司知识库"
            self.assertFalse(vault.exists())
            self.assertTrue(new_vault.is_dir())
            self.assertEqual(real["check"]["broken"], 0)
            self.assertEqual(real["check"]["wiki_broken"], 0)

            cfg = json.loads((new_vault / "05_数据与审核/70_构建状态/kb-config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["project_id"], "P-001")
            self.assertEqual(cfg["client_confirmation"]["writing_guards"][0]["id"], "P-001-CUS-001")
            self.assertEqual(cfg["client_confirmation"]["source_review"]["b1"]["answer_ids"], ["P-001-CUS-001.1"])
            self.assertEqual(cfg["client_confirmation"]["curation_notes"]["company"][0]["id"], "P-001-CUS-001")

            st = json.loads((new_vault / "05_数据与审核/70_构建状态/governance-state.json").read_text(encoding="utf-8"))
            self.assertIn("P-001-CUS-001", st["items"])
            self.assertIn("P-001-CUS-001.1", st["items"]["P-001-CUS-001"]["members"])

            cur_page = (new_vault / "05_数据与审核/70_构建状态/curation/company/page.md").read_text(encoding="utf-8")
            self.assertIn("{{cus:P-001-CUS-001.1}}", cur_page)

            overview_page = (new_vault / "03_正式知识/10_客户知识/10_公司概述/公司-概况.md").read_text(encoding="utf-8")
            self.assertIn("[[P-001_示例公司知识库/05_数据与审核/30_异常与待决定/10_待客户补充/01_待客户补充事项#P-001-CUS-001｜参数核实|客户确认 P-001-CUS-001.1]]", overview_page)
            self.assertIn("[[P-001_示例公司知识库/02_源资料/10_净化原文/公司资料/其他-P-010-CUS-002-客户答复|答复原件]]", overview_page)

            info = (new_vault / "01_工作台/10_项目基础信息.md").read_text(encoding="utf-8")
            self.assertIn("- 项目ID：P-001", info)
            self.assertIn("P-001_示例公司知识库", info)

            trace = (new_vault / "04_文章任务/10_写作记录/2026-article/引用追溯.md").read_text(encoding="utf-8")
            self.assertIn("[[P-001_示例公司知识库/", trace)

            # Archive snapshot stays untouched.
            arch = (new_vault / "05_数据与审核/60_版本归档/10_正式知识历史/old.md").read_text(encoding="utf-8")
            self.assertIn("P-010-CUS-001", arch)

            # Receipt hashes match the updated markdown files so future publish does not complain.
            receipt = json.loads((new_vault / RECEIPT).read_text(encoding="utf-8"))
            self.assertEqual(
                receipt["files"]["03_正式知识/10_客户知识/10_公司概述/公司-概况.md"],
                normalized_hash(new_vault / "03_正式知识/10_客户知识/10_公司概述/公司-概况.md"),
            )

    def test_rejects_bad_id_or_existing_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = self._build_fixture_vault(root)
            (root / "P-001_示例公司知识库").mkdir()

            bad = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "kb_rename_project.py"), "--vault", str(vault), "--new-id", "BAD"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(bad.returncode, 0)

            dup = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "kb_rename_project.py"), "--vault", str(vault), "--new-id", "P-001"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(dup.returncode, 0)


if __name__ == "__main__":
    unittest.main()
