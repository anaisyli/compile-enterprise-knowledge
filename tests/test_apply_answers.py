from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from apply_answers import ANSWER_COLUMN, read_feedback_json  # noqa: E402


class FeedbackJsonTests(unittest.TestCase):
    def test_whole_file_deny_is_a_binary_permission_answer(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "feedback.json"
            path.write_text(json.dumps({
                "schema": "customer-feedback.v1",
                "answers": [{
                    "answerId": "question-1",
                    "decision": "deny",
                    "answerText": "这份资料不纳入知识库。",
                    "values": {},
                    "applicability": "",
                    "sourceLocation": "整份文件",
            }, {
                "answerId": "legacy-question-7",
                "decision": "omit",
                "answerText": "此处暂不采用",
                "values": {},
                "applicability": "",
                "sourceLocation": "第 10 页",
            }],
            }, ensure_ascii=False), encoding="utf-8")

            rows = read_feedback_json(path)

        row = rows[0]
        self.assertEqual(row[ANSWER_COLUMN], "不用")
        self.assertTrue(row["_binary_permission"])
        self.assertFalse(row["_force_note"])
        self.assertEqual(rows[1]["编号"], "legacy-question-7")
        self.assertTrue(rows[1]["_from_json"])

    def test_main_applies_deny_and_reports_unmatched_legacy_answers(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp) / "run"
            build = run / "04_知识库构建"
            build.mkdir(parents=True)
            config = Path(temp) / "kb-config.json"
            config.write_text(json.dumps({
                "project_id": "P-999",
                "client_answers": {"doc2": "keep"},
                "client_answer_confirmations": {
                    "doc2": {"decision": "keep", "cus_id": "P-999-CUS-003.1"},
                },
            }), encoding="utf-8")
            (build / "governance.json").write_text(json.dumps({"CUS": [{
                "id": "P-999-CUS-001",
                "items": [{
                    "sub_id": "P-999-CUS-001.1",
                    "client_id": "question-1",
                    "item_id": "doc1",
                    "answer_type": "text",
                    "question": "May this complete file be included?",
                }],
            }]}), encoding="utf-8")
            feedback = Path(temp) / "feedback.json"
            feedback.write_text(json.dumps({
                "schema": "customer-feedback.v1",
                "answers": [{
                    "answerId": "question-1",
                    "decision": "deny",
                    "values": {},
                    "applicability": "",
                    "sourceLocation": "整份文件",
                }, {
                    "cusId": "P-999-CUS-006",
                    "answerId": "legacy-question-7",
                    "decision": "omit",
                    "answerText": "此处暂不采用",
                    "question": "A legacy page question",
                    "sourceName": "catalog.pdf",
                    "sourceLocation": "第 10 页",
                }, {
                    "cusId": "P-999-CUS-003",
                    "answerId": "old-approved-question",
                    "decision": "allow",
                    "answerText": "可以公开使用",
                    "values": {},
                    "applicability": "",
                    "sourceLocation": "整份文件",
                }],
            }, ensure_ascii=False), encoding="utf-8")

            result = subprocess.run([
                sys.executable, str(ROOT / "scripts" / "apply_answers.py"),
                "--out", str(run), "--config", str(config), "--answers", str(feedback),
            ], capture_output=True, text=True, encoding="utf-8", check=False)

            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            updated_config = json.loads(config.read_text(encoding="utf-8"))
            notes = [json.loads(line) for line in (build / "client-notes.jsonl").read_text(encoding="utf-8").splitlines()]
            applied = [json.loads(line) for line in (build / "applied-feedback.jsonl").read_text(encoding="utf-8").splitlines()]
            subprocess.run([
                sys.executable, str(ROOT / "scripts" / "apply_answers.py"),
                "--out", str(run), "--config", str(config), "--answers", str(feedback),
            ], capture_output=True, text=True, encoding="utf-8", check=False)
            applied_again = (build / "applied-feedback.jsonl").read_text(encoding="utf-8").splitlines()

        self.assertEqual((applied[0]["file"], len(applied[0]["sha256"])), ("feedback.json", 64))
        self.assertEqual(len(applied_again), 1)  # the same reply applied twice is listed once
        self.assertEqual(output["applied"], 1)
        self.assertEqual(updated_config["client_answers"]["doc1"], "drop")
        self.assertEqual(output["unclear"][0]["id"], "legacy-question-7")
        self.assertIn("未应用", output["unclear"][0]["problem"])
        self.assertEqual(notes[0]["id"], "P-999-CUS-006-legacy-question-7")
        self.assertIn("catalog.pdf", notes[0]["note"])

    def test_auto_resolves_source_review_whole_file_auto_close_and_affected_pages(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp) / "run"
            build = run / "04_知识库构建"
            (build / "curation" / "products").mkdir(parents=True)
            (build / "curation" / "brief").mkdir(parents=True)
            (build / "package-text").mkdir(parents=True)
            (build / "package-text" / "doc_whole.json").write_text("{}", encoding="utf-8")

            (build / "docs.jsonl").write_text(
                "\n".join([
                    json.dumps({"doc_id": "D_SR", "item_id": "doc_sr", "module": "20_产品介绍", "title": "产品手册"}),
                    json.dumps({"doc_id": "D_WF", "item_id": "doc_whole", "module": "20_产品介绍", "title": "培训课件"}),
                ]) + "\n",
                encoding="utf-8",
            )
            (build / "blocks.jsonl").write_text(
                "\n".join([
                    json.dumps({"block_id": "b_keep", "doc_id": "D_SR"}),
                    json.dumps({"block_id": "b_drop", "doc_id": "D_SR"}),
                    json.dumps({"block_id": "b_part", "doc_id": "D_SR"}),
                ]) + "\n",
                encoding="utf-8",
            )
            (build / "curation" / "products" / "topic.json").write_text(json.dumps({
                "slug": "products", "title": "产品介绍", "module": "20_产品介绍", "blocks": ["b_keep"],
            }, ensure_ascii=False), encoding="utf-8")
            (build / "curation" / "brief" / "topic.json").write_text(json.dumps({
                "slug": "brief", "title": "公司速查卡", "module": "00_总览", "blocks": [],
            }, ensure_ascii=False), encoding="utf-8")

            config = Path(temp) / "kb-config.json"
            config.write_text(json.dumps({
                "project_id": "P-999",
                "client_answers": {},
                "client_answers_units": {},
                "client_confirmation": {
                    "source_review": {
                        "b_keep": {"doc_id": "D_SR", "answer_ids": ["P-999-CUS-001.1"], "note": "案例页待确认"},
                        "b_drop": {"doc_id": "D_SR", "answer_ids": ["P-999-CUS-001.2"], "note": "旧照片待确认"},
                        "b_part": {"doc_id": "D_SR", "answer_ids": ["P-999-CUS-001.3"], "note": "部分授权待确认"},
                    },
                    "curation_notes": {
                        "brief": [{"id": "P-999-CUS-001", "text": "速查卡待核实"}],
                    },
                },
            }, ensure_ascii=False), encoding="utf-8")

            (build / "governance.json").write_text(json.dumps({
                "CUS": [
                    {
                        "id": "P-999-CUS-001", "key": "review-permission:sr",
                        "row": ["分段授权", "3 项", "等待客户回复", "内容运营 → 客户"],
                        "updated": "2026-12-01",
                        "details": [],
                        "items": [
                            {"sub_id": "P-999-CUS-001.1", "item_id": "", "location": "第 1 页",
                             "answer_type": "text", "related_item_ids": ["doc_sr"], "question": "第 1 页可以公开使用吗？"},
                            {"sub_id": "P-999-CUS-001.2", "item_id": "", "location": "第 2 页",
                             "answer_type": "text", "related_item_ids": ["doc_sr"], "question": "第 2 页可以公开使用吗？"},
                            {"sub_id": "P-999-CUS-001.3", "item_id": "", "location": "第 3 页",
                             "answer_type": "text", "related_item_ids": ["doc_sr"], "question": "第 3 页可以公开使用吗？"},
                        ],
                    },
                    {
                        "id": "P-999-CUS-002", "key": "review-permission:wf",
                        "row": ["整份资料授权", "1 项", "等待客户回复", "内容运营 → 客户"],
                        "updated": "2026-12-01",
                        "details": [],
                        "items": [{
                            "sub_id": "P-999-CUS-002.1", "item_id": "", "location": "整份文件",
                            "permission_scope": "whole_file", "answer_type": "text",
                            "related_item_ids": ["doc_whole"], "question": "整份可以公开使用吗？",
                        }],
                    },
                ],
                "MAT": [],
                "ANM": [],
            }, ensure_ascii=False), encoding="utf-8")
            (build / "governance-state.json").write_text(json.dumps({
                "schema": "governance-state.v2",
                "items": {
                    "P-999-CUS-001": {
                        "id": "P-999-CUS-001", "ledger": "CUS", "status": "sent", "notes": [],
                        "members": {
                            "P-999-CUS-001.1": {"status": "sent"},
                            "P-999-CUS-001.2": {"status": "sent"},
                            "P-999-CUS-001.3": {"status": "sent"},
                        },
                    },
                    "P-999-CUS-002": {
                        "id": "P-999-CUS-002", "ledger": "CUS", "status": "sent", "notes": [],
                        "members": {"P-999-CUS-002.1": {"status": "sent"}},
                    },
                },
                "cus_batches": {}, "disputed_values": [],
            }, ensure_ascii=False), encoding="utf-8")

            feedback = Path(temp) / "feedback.json"
            feedback.write_text(json.dumps({
                "schema": "customer-feedback.v1",
                "answers": [
                    {"cusId": "P-999-CUS-001", "answerId": "P-999-CUS-001.1", "decision": "whole",
                     "values": {}, "applicability": "", "note": "", "sourceLocation": "第 1 页"},
                    {"cusId": "P-999-CUS-001", "answerId": "P-999-CUS-001.2", "decision": "exclude",
                     "values": {}, "applicability": "", "note": "", "sourceLocation": "第 2 页"},
                    {"cusId": "P-999-CUS-001", "answerId": "P-999-CUS-001.3", "decision": "partial",
                     "decisionLabel": "仅部分可用", "answerText": "仅部分可用",
                     "values": {"scope": "仅保留上半段"}, "applicability": "", "note": "", "sourceLocation": "第 3 页"},
                    {"cusId": "P-999-CUS-002", "answerId": "P-999-CUS-002.1", "decision": "exclude",
                     "values": {}, "applicability": "", "note": "", "sourceLocation": "整份文件"},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            result = subprocess.run([
                sys.executable, str(ROOT / "scripts" / "apply_answers.py"),
                "--out", str(run), "--config", str(config), "--answers", str(feedback),
                "--auto-close-resolved",
            ], capture_output=True, text=True, encoding="utf-8", check=False)

            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            updated_config = json.loads(config.read_text(encoding="utf-8"))
            updated_state = json.loads((build / "governance-state.json").read_text(encoding="utf-8"))

            # 1) source_review: keep removes block lock, exclude converts to internal_only, partial keeps lock untouched.
            sr = updated_config["client_confirmation"]["source_review"]
            self.assertNotIn("b_keep", sr)
            self.assertNotIn("answer_ids", sr["b_drop"])
            self.assertIn("P-999-CUS-001.2", sr["b_drop"]["internal_only"])
            self.assertEqual(sr["b_part"]["answer_ids"], ["P-999-CUS-001.3"])

            # 2) whole_file review-permission writes client_answers and removes denied package-text cache.
            self.assertEqual(updated_config["client_answers"]["doc_whole"], "drop")
            self.assertFalse((build / "package-text" / "doc_whole.json").exists())

            # 3) --auto-close-resolved closes clean binary CUS items/members and marks partial answered.
            self.assertEqual(
                output["auto_closed"]["closed_members"],
                ["P-999-CUS-001.1", "P-999-CUS-001.2", "P-999-CUS-002.1"],
            )
            self.assertEqual(output["auto_closed"]["closed_groups"], ["P-999-CUS-002"])
            self.assertEqual(updated_state["items"]["P-999-CUS-002"]["status"], "closed")
            self.assertEqual(updated_state["items"]["P-999-CUS-001"]["status"], "answered")
            self.assertEqual(updated_state["items"]["P-999-CUS-001"]["members"]["P-999-CUS-001.3"]["status"], "answered")

            # 4) affected_curation_pages identifies both products (via blocks/module) and brief (via curation_notes).
            slugs = {entry["slug"]: entry["reasons"] for entry in output["resolution_summary"]["affected_curation_pages"]}
            self.assertIn("关联原文块变更", slugs["products"])
            self.assertIn("需核实条目关联", slugs["brief"])

            # 5) Raw client feedback JSON is staged in feedback-archive/ with matching SHA-256.
            self.assertEqual(output["archived_feedback"]["staged"]["status"], "archived")
            staged_path = Path(output["archived_feedback"]["staged"]["path"])
            self.assertTrue(staged_path.is_file())
            self.assertEqual(staged_path.read_bytes(), feedback.read_bytes())

            # 6) Passing --vault archives directly into 05_数据与审核/10_确认网页与反馈/交付客户/ and is idempotent.
            vault = run.parent / "vault"
            vault.mkdir()
            res2 = subprocess.run([
                sys.executable, str(ROOT / "scripts" / "apply_answers.py"),
                "--out", str(run), "--config", str(config), "--answers", str(feedback),
                "--vault", str(vault),
            ], capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            out2 = json.loads(res2.stdout)
            self.assertEqual(out2["archived_feedback"]["vault"]["status"], "archived")
            vault_copy = vault / "05_数据与审核/10_确认网页与反馈/交付客户" / feedback.name
            self.assertTrue(vault_copy.is_file())
            self.assertEqual(vault_copy.read_bytes(), feedback.read_bytes())

    def test_csv_feedback_archives_and_reports_unmatched_and_facts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp) / "run"
            build = run / "04_知识库构建"
            build.mkdir(parents=True)
            config = build / "kb-config.json"
            config.write_text(json.dumps({"project_id": "P-999"}, ensure_ascii=False), encoding="utf-8")
            (build / "governance.json").write_text(json.dumps({
                "CUS": [
                    {
                        "id": "P-999-CUS-001",
                        "items": [
                            {
                                "sub_id": "P-999-CUS-001.1",
                                "question": "M2 面积以 36.8㎡ 还是 37.95㎡ 为准？",
                                "answer_type": "text",
                            },
                        ],
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")

            csv_path = Path(temp) / "客户确认表.csv"
            csv_path.write_text(
                "类别,编号,要确认的问题,原文件名,在文件里的位置,回答（保留 / 不用 / 文字）,备注\n"
                "事实,P-999-CUS-001.1,M2 面积以 36.8㎡ 还是 37.95㎡ 为准？,2026画册.pdf,第24页,以 36.8㎡ 为准（不含露台）,已核对研发\n"
                "事实,P-999-CUS-999.1,旧批次问题,旧画册.pdf,第5页,以新版为准,\n",
                encoding="utf-8-sig",
            )
            vault = Path(temp) / "vault"
            vault.mkdir()

            result = subprocess.run([
                sys.executable, str(ROOT / "scripts" / "apply_answers.py"),
                "--out", str(run), "--config", str(config), "--answers", str(csv_path),
                "--vault", str(vault),
            ], capture_output=True, text=True, encoding="utf-8", check=False)

            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            # 1) CSV is archived to both staged feedback-archive/ and vault 交付客户/
            self.assertEqual(output["archived_feedback"]["staged"]["status"], "archived")
            self.assertEqual(output["archived_feedback"]["vault"]["status"], "archived")
            vault_copy = vault / "05_数据与审核/10_确认网页与反馈/交付客户" / csv_path.name
            self.assertTrue(vault_copy.is_file())
            self.assertEqual(vault_copy.read_bytes(), csv_path.read_bytes())

            # 2) Fact answer carries source & remark into resolution_summary and client-notes.jsonl
            facts = output["resolution_summary"]["facts_for_curation"]
            self.assertEqual(len(facts), 1)
            self.assertEqual(facts[0]["id"], "P-999-CUS-001.1")
            self.assertEqual(facts[0]["source"], "2026画册.pdf")
            self.assertEqual(facts[0]["note"], "已核对研发")

            # 3) Unmatched CSV ID is reported instead of silently ignored
            self.assertEqual([u["id"] for u in output["unmatched_ids"]], ["P-999-CUS-999.1"])
            notes = [json.loads(line) for line in (build / "client-notes.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(notes), 2)
            self.assertEqual(notes[0]["from"], "客户确认表 CSV")
            self.assertEqual(notes[1]["from"], "客户确认表 CSV（旧编号待映射）")

            # 4) Re-running with the already-archived vault CSV path does not fail or overwrite itself
            res2 = subprocess.run([
                sys.executable, str(ROOT / "scripts" / "apply_answers.py"),
                "--out", str(run), "--config", str(config), "--answers", str(vault_copy),
                "--vault", str(vault),
            ], capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            out2 = json.loads(res2.stdout)
            self.assertEqual(out2["archived_feedback"]["vault"]["status"], "already_archived")


if __name__ == "__main__":
    unittest.main()
