#!/usr/bin/env python3
"""Tests for governance_state.py sync-review: dry-run, rewording sync, withdrawal sync, CSV refresh, and undo."""

from __future__ import annotations

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from kb_common import write_json  # noqa: E402


class SyncReviewTests(unittest.TestCase):
    def _build_fixture(self, root: Path) -> Path:
        out = root / "run"
        build = out / "04_知识库构建"
        vault = build / "vault"
        (vault / "05_数据与审核/30_异常与待决定").mkdir(parents=True)
        write_json(build / "kb-config.json", {"project_id": "P-001", "company": "甲公司"})
        write_json(build / "routes.json", {
            "doc-1": {"display_name": "公司简介.docx", "path": "A-原文保留/公司简介.docx"},
            "doc-2": {"display_name": "产品画册.pdf", "path": "A-原文保留/产品画册.pdf"},
        })
        write_json(build / "governance-ids.json", {"CUS": {}, "MAT": {}, "ANM": {}})
        records = {
            "CUS": [
                {
                    "id": "P-001-CUS-001",
                    "key": "fact:P-001-CUS-001",
                    "row": ["年产能统计口径是什么？", "1 项", "待汇总", "内容运营 → 客户"],
                    "updated": "2026-12-04",
                    "details_raw": [
                        "- 具体要确认：年产能统计口径是什么？",
                        "- 原件位置：公司简介.docx",
                    ],
                    "items": [{
                        "sub_id": "P-001-CUS-001.1",
                        "client_id": "P-001-CUS-001.1",
                        "item_id": "doc-1",
                        "location": "第 1 节",
                        "question": "年产能统计口径是什么？",
                        "answer_type": "text",
                    }],
                },
                {
                    "id": "P-001-CUS-002",
                    "key": "pending:doc-2",
                    "row": ["《产品画册》能否公开使用？", "1 项", "待汇总", "内容运营 → 客户"],
                    "updated": "2026-12-04",
                    "details_raw": [
                        "- 具体要确认：《产品画册》能否公开使用？",
                        "- 原件位置：A-原文保留/产品画册.pdf",
                    ],
                    "items": [{
                        "sub_id": "P-001-CUS-002.1",
                        "client_id": "P-001-CUS-002.1",
                        "item_id": "doc-2",
                        "location": "整份文件",
                        "question": "《产品画册》能否公开使用？",
                        "answer_type": "permission",
                    }],
                },
            ],
            "MAT": [],
            "ANM": [],
        }
        write_json(build / "governance.json", records)
        # Overlay governance.json into state & export batch B-YYYYMMDD-1.
        import governance_state
        state = governance_state.load_state(build)
        governance_state.rewrite(build, state)
        self._run("cus-export", "--out", str(out))
        return out

    def _run(self, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "governance_state.py"), *args],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(proc.returncode, 0, f"{args} failed:\n{proc.stderr}\n{proc.stdout}")
        return json.loads(proc.stdout)

    def test_sync_review_dry_run_reword_withdraw_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = self._build_fixture(root)
            build = out / "04_知识库构建"
            batch_csv = next(build.glob("客户确认表-B-*.csv"))
            ledger_md = build / "vault/05_数据与审核/30_异常与待决定/10_待客户补充/01_待客户补充事项.md"

            questions_json = root / "questions.json"
            questions_json.write_text(json.dumps({
                "schema": "customer-review-input.v1",
                "projectId": "P-001",
                "revision": "B-20261204-1",
                "company": "甲公司",
                "issues": [
                    {
                        "id": "P-001-CUS-001",
                        "cusId": "P-001-CUS-001",
                        "answerId": "P-001-CUS-001.1",
                        "title": "公司年产能",
                        "question": "公司简介写着年产能 600–1,000 台，这组数据目前还适合对外使用吗？",
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")

            withdrawals_json = root / "withdrawals.json"
            withdrawals_json.write_text(json.dumps({
                "decisions": [{
                    "id": "P-001-CUS-002",
                    "action": "close",
                    "note": "运营撤下整册授权题，仅保留参数核实。",
                }],
            }, ensure_ascii=False), encoding="utf-8")

            # 1. Dry-run reword only: preview only, no state mutation.
            dry = self._run("sync-review", "--out", str(out), "--questions", str(questions_json), "--dry-run")
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["recommended_action"], "publish_ledgers_only")
            self.assertEqual(len(dry["reworded"]), 1)
            self.assertIn("年产能统计口径是什么？", ledger_md.read_text(encoding="utf-8"))

            # 2. Apply reword only first, verifying ledger, batch CSV, and idempotency.
            res1 = self._run("sync-review", "--out", str(out), "--questions", str(questions_json))
            self.assertEqual(res1["recommended_action"], "publish_ledgers_only")
            self.assertIn("公司年产能", ledger_md.read_text(encoding="utf-8"))
            self.assertIn("600–1,000 台", ledger_md.read_text(encoding="utf-8"))
            with batch_csv.open("r", encoding="utf-8-sig", newline="") as fh:
                csv_rows = list(csv.reader(fh))
            self.assertTrue(any("600–1,000 台" in r[2] for r in csv_rows[1:]))
            self.assertEqual(len(csv_rows), 3)  # header + 2 items

            again = self._run("sync-review", "--out", str(out), "--questions", str(questions_json))
            self.assertEqual(again["recommended_action"], "none")
            self.assertEqual(again["reworded"], [])

            # 3. Apply withdrawal: closes CUS-002, refreshes batch CSV (now 1 open item), recommends rerun.
            res2 = self._run("sync-review", "--out", str(out), "--questions", str(questions_json), "--withdrawals", str(withdrawals_json))
            self.assertEqual(res2["recommended_action"], "rerun_guard_and_curate")
            self.assertEqual(res2["withdrawn"][0]["id"], "P-001-CUS-002")
            state = json.loads((build / "governance-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["items"]["P-001-CUS-002"]["status"], "closed")
            with batch_csv.open("r", encoding="utf-8-sig", newline="") as fh:
                csv_rows_after = list(csv.reader(fh))
            self.assertEqual(len(csv_rows_after), 2)  # header + CUS-001 only

            # 4. Undo reverts withdrawal (back to exported) cleanly.
            self._run("undo", "--out", str(out))
            state_reverted = json.loads((build / "governance-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state_reverted["items"]["P-001-CUS-002"]["status"], "exported")


if __name__ == "__main__":
    unittest.main()
