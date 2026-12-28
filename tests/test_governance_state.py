#!/usr/bin/env python3
"""Decisions laid over the ledgers: few things to decide, nothing asked twice, nothing growing on reruns."""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
# Child scripts print UTF-8; read them the same way on Chinese Windows, whose default is GBK.
UTF8_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

import governance  # noqa: E402
import governance_state as gs  # noqa: E402
from kb_common import write_json  # noqa: E402


def record(rid: str, key: str, title: str, details: list[str], items: list | None = None) -> dict:
    return {"id": rid, "key": key, "row": [title, f"{len(details)} 页", "待核对", "知识库专员"], "details": details,
            "items": items or [], "updated": "2026-11-24"}


def findings() -> dict:
    pages = [f"- [[画册#第 {i} 页|画册 · 第 {i} 页]]：表头错位" for i in range(1, 61)]
    return {
        "ANM": [record("P-999-ANM-002", "ai_read", "22 页有 AI 识别的文字", [f"- [[画册#第 {i} 页|第 {i} 页]]" for i in range(22)]),
                record("P-999-ANM-004", "text_errors", "60 页提取的文字和原图不一致", ["- 为什么有风险：……", "", *pages])],
        "MAT": [record("P-999-MAT-007", "dimension_drawing_model", "尺寸图型号待确认", [f"- 图 {i}：型号待确认" for i in range(55)])],
        "CUS": [record("P-999-CUS-006", "pairing", "逐项确认型号", ["- 说明"],
                       [{"key": f"k{i}", "item_id": "", "location": f"第 {i} 页", "question": f"第 {i} 页款号？", "sub_id": f"P-999-CUS-006.{i}"}
                        for i in range(1, 4)]),
                record("P-999-CUS-007", "pending:doc1", "《画册》能否进知识库", ["- 为什么问：……"],
                       [{"key": "doc1", "item_id": "doc1", "location": "", "question": "能否公开使用？", "sub_id": "P-999-CUS-007.1"}])],
    }


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.build = Path(self.temp.name)
        write_json(self.build / "kb-config.json", {"project_id": "P-999"})

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_additional_questions_can_rebuild_existing_parent_and_answer_ids(self) -> None:
        write_json(self.build / "governance-ids.json", {
            "CUS": {"pending:source-doc": 10},
            "sub:pending:source-doc": {"authorization_a": 1, "authorization_b": 2},
            "client_question": {
                "P-999-CUS-010.1": 10,
                "P-999-CUS-010.2": 15,
            },
        })
        confirmation = {
            "friendly": True,
            "additional": [{
                "key": "authorization_review",
                "registry_key": "pending:source-doc",
                "csv_category": gs.FACT_CATEGORY,
                "title": "两项授权期限",
                "items": [
                    {"key": "authorization_a", "question": "第一项授权是否续期？", "item_ids": []},
                    {"key": "authorization_b", "question": "第二项授权是否续期？", "item_ids": []},
                ],
            }],
        }

        governance.build(
            "P-999", self.build, {}, {}, [], [], {}, [], {}, (True, ""), {},
            client_confirmation=confirmation,
        )

        records = json.loads((self.build / "governance.json").read_text(encoding="utf-8"))
        record = next(item for item in records["CUS"] if item["key"] == "pending:source-doc")
        self.assertEqual(record["id"], "P-999-CUS-010")
        self.assertEqual([item["sub_id"] for item in record["items"]], ["P-999-CUS-010.1", "P-999-CUS-010.2"])
        self.assertEqual([item["client_id"] for item in record["items"]], ["问题010", "问题015"])
        self.assertEqual(record["row"][1], "2 项")
        self.assertEqual(record["csv_category"], gs.FACT_CATEGORY)

    def run_overlay(self) -> tuple[dict, dict]:
        records = findings()
        summary = gs.overlay(self.build, records)
        write_json(self.build / "governance.json", {k: [{x: y for x, y in r.items() if x != "details"} for r in v]
                                                     for k, v in records.items()})
        return records, summary

    def test_marks_are_not_tasks_and_evidence_is_counted_apart(self) -> None:
        records, summary = self.run_overlay()
        self.assertEqual(records["ANM"][0]["row"][2], "风险保留")  # AI-read pages: a mark, not a to-do.
        self.assertEqual(summary["internal_groups"], 2)            # 60 pages and 55 drawings: two decisions.
        self.assertEqual(summary["risk_retained"], 1)
        self.assertEqual(summary["evidence"], 22 + 60 + 55 + 3 + 1)

    def test_evidence_closes_one_by_one_and_reruns_do_not_grow(self) -> None:
        self.run_overlay()
        result = gs.collect(self.build, [{"id": "P-999-ANM-004", "action": "close", "members": [f"第 {i} 页|" for i in range(1, 59)],
                                          "note": "已对照原图修正"}])
        self.assertEqual(result["problems"], [])
        records, summary = self.run_overlay()
        anm = next(r for r in records["ANM"] if r["id"] == "P-999-ANM-004")
        self.assertIn("剩 2 / 60", anm["row"][2])
        state = gs.load_state(self.build)
        before = copy.deepcopy(state["items"])
        self.run_overlay()
        self.assertEqual(gs.load_state(self.build)["items"], before)  # Same input twice: nothing grows.

    def test_drawings_are_one_decision_and_new_evidence_reopens(self) -> None:
        self.run_overlay()
        gs.collect(self.build, [{"id": "P-999-MAT-007", "action": "close", "note": "整组保留为型号待确认"}])
        records, summary = self.run_overlay()
        self.assertEqual(summary["internal_groups"], 1)
        more = findings()
        more["MAT"][0]["details"].append("- 图 99：型号待确认")
        gs.overlay(self.build, more)
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-MAT-007"]["status"], "action_needed")

    def test_unsent_consolidation_preserves_ids_and_blocks_retired_batch(self):
        self.run_overlay()
        first = gs.cus_export(self.build, ["P-999-CUS-006"])
        original = Path(first["file"]).read_bytes()
        result = gs.cus_export(self.build, None)
        self.assertEqual(result["replaces"], [first["batch"]])
        self.assertEqual(result["questions"], 4)
        self.assertEqual(Path(first["file"]).read_bytes(), original)
        with self.assertRaises(SystemExit):
            gs.cus_sent(self.build, first["batch"])
        self.assertIsNone(gs.cus_export(self.build, None)["batch"])
        gs.cus_sent(self.build, result["batch"])
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-CUS-006"]["status"], "sent")

    def test_reissue_single_unsent_batch_after_guard_withdraws_group(self):
        self.run_overlay()
        first = gs.cus_export(self.build, None)
        state = gs.load_state(self.build)
        state["items"]["P-999-CUS-006"].update(status="closed", vanished_from="exported")
        gs.save_state(self.build, state)
        records = gs.records_of(self.build)
        records["CUS"] = [r for r in records["CUS"] if r["id"] != "P-999-CUS-006"]
        write_json(self.build / "governance.json", records)
        new = gs.cus_export(self.build, None)
        self.assertEqual(new["replaces"], [first["batch"]])
        self.assertEqual(new["questions"], 1)
        self.assertIsNone(gs.cus_export(self.build, None)["batch"])

    def test_sent_and_partial_replies_are_never_merged(self):
        self.run_overlay()
        first = gs.cus_export(self.build, ["P-999-CUS-006"])
        gs.mark_answered(self.build, ["P-999-CUS-006.1"])
        result = gs.cus_export(self.build, None)
        self.assertEqual(result["replaces"], [])
        self.assertEqual(result["questions"], 1)
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-CUS-006"]["batch"], first["batch"])
        gs.cus_sent(self.build, result["batch"])
        self.assertEqual(gs._unsent_batches(gs.load_state(self.build)), {})

    def test_a_batch_is_exported_once_then_sent_then_answered_field_by_field(self) -> None:
        self.run_overlay()
        exported = gs.cus_export(self.build, None)
        self.assertEqual(exported["exported"], 2)
        sheet = (self.build / f"客户确认表-{exported['batch']}.csv").read_text(encoding="utf-8-sig")
        self.assertLess(sheet.index("一、资料公开与授权"), sheet.index("二、事实与参数"))
        self.assertEqual(gs.cus_export(self.build, None)["exported"], 0)  # Not asked twice.
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-CUS-006"]["status"], "exported")
        gs.cus_sent(self.build, exported["batch"])
        gs.mark_answered(self.build, ["P-999-CUS-006.1", "P-999-CUS-006.2"])
        records, _ = self.run_overlay()
        cus = next(r for r in records["CUS"] if r["id"] == "P-999-CUS-006")
        self.assertIn("已发待答", cus["row"][2])
        self.assertIn("剩 1 / 3", cus["row"][2])
        gs.mark_answered(self.build, ["P-999-CUS-006.3"])
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-CUS-006"]["status"], "answered")

    def test_a_flagged_value_becomes_one_question_and_one_guard(self) -> None:
        self.run_overlay()
        result = gs.flag_value(self.build, "产品系列-YFD71F", "参数", "292", "292 是否应为 29.2？", row="DN65", column="PN10")
        self.assertEqual(result["guards"], 1)
        again = gs.flag_value(self.build, "产品系列-YFD71F", "参数", "292", "292 是否应为 29.2？", row="DN65", column="PN10")
        self.assertEqual(again["cus"], result["cus"])
        records = json.loads((self.build / "governance.json").read_text(encoding="utf-8"))
        self.assertEqual(sum(r["id"] == result["cus"] for r in records["CUS"]), 1)
        gs.collect(self.build, [{"id": result["cus"], "action": "close", "note": "客户确认为 29.2，已更新"}])
        self.assertEqual(json.loads((self.build / gs.GUARDS).read_text(encoding="utf-8"))["guards"], [])

    def test_escalating_to_the_client_needs_a_question(self) -> None:
        self.run_overlay()
        bad = gs.collect(self.build, [{"id": "P-999-ANM-004", "action": "to_cus"}])
        self.assertTrue(bad["problems"])
        good = gs.collect(self.build, [{"id": "P-999-ANM-004", "action": "to_cus", "question": "第 3 页原图看不清，能否给清晰原稿？"}])
        self.assertEqual(good["problems"], [])
        records = json.loads((self.build / "governance.json").read_text(encoding="utf-8"))
        self.assertTrue(any(r["key"].startswith("escalated:") for r in records["CUS"]))
        anm = next(r for r in records["ANM"] if r["id"] == "P-999-ANM-004")
        self.assertIn("已转 CUS", anm["row"][2])

    def test_review_lists_only_decisions_and_cited_pages_first(self) -> None:
        self.run_overlay()
        text = gs.review(self.build).read_text(encoding="utf-8")
        self.assertIn("需要做决定 4 组", text)  # 2 internal + 2 questions not yet sent.
        self.assertIn("A1", text)
        self.assertNotIn("P-999-ANM-002｜", text)  # Risk kept, not listed as a decision.
        template = json.loads((self.build / "governance-decisions-template.json").read_text(encoding="utf-8"))
        self.assertEqual({d["ref"][0] for d in template["decisions"]}, {"A", "B"})

    def test_stages_people_wrote_are_read_and_win(self) -> None:
        self.run_overlay()
        vault = self.build / "vault"
        ledger = (vault / governance.LEDGERS["ANM"][0])
        ledger.parent.mkdir(parents=True)
        ledger.write_text("| ANM ID | 发生了什么 | 涉及 | 当前阶段 | 下一责任人 | 最近更新 |\n| --- | --- | --- | --- | --- | --- |\n"
                          "| P-999-ANM-004 | x | 60 页 | 已核实，可结案 | — | 2026-11-23 |\n", encoding="utf-8")
        self.assertEqual(gs.sync(self.build, vault)["taken"], 1)
        records, _ = self.run_overlay()
        self.assertEqual(next(r for r in records["ANM"] if r["id"] == "P-999-ANM-004")["row"][2], "已关闭")
        # What a person typed keeps showing at publish; a stage the state wrote is replaced by the new one.
        typed = ledger.read_text(encoding="utf-8")
        self.assertIn("已核实，可结案", governance.merge_ledger(typed, typed.replace("已核实，可结案", "已关闭")))
        rendered = typed.replace("已核实，可结案", "待内部处理")
        self.assertIn("| 已关闭 |", governance.merge_ledger(rendered, typed.replace("已核实，可结案", "已关闭")))

    def test_a_guarded_value_is_masked_in_full_tables_and_flagged_in_the_article(self) -> None:
        import check_article
        import kb_lookup
        vault = self.build / "vault-root"
        page = vault / "03_正式知识/10_客户知识/20_产品介绍/产品系列-YFD71F.md"
        page.parent.mkdir(parents=True)
        page.write_text("---\ntitle: \"产品系列-YFD71F\"\n---\n\n# 产品系列-YFD71F\n\n## 参数\n\n### 扭矩\n\n"
                        "| DN | PN10 DRY |\n| --- | --- |\n| DN65 | 292 |\n| DN80 | 35 |\n", encoding="utf-8")
        write_json(vault / kb_lookup.GUARDS, {"guards": [{"id": "P-999-CUS-024", "page": "产品系列-YFD71F", "section": "参数",
                                                          "row": "DN65", "column": "PN10 DRY", "value": "292", "question": "292？"}]})
        result = kb_lookup.pack(vault, ["产品系列-YFD71F#参数"], [], None, False, True, brief=False)
        self.assertNotIn("| DN65 | 292 |", result["text"])
        self.assertIn("[待客户核实，不可引用：P-999-CUS-024]", result["text"])
        self.assertIn("原印 292，待客户核实", result["text"])  # Listed in 口径避坑 too.
        self.assertTrue(result["disputed_values"][0]["located"])
        checked = check_article.check("The PN10 dry torque at DN65 is 292 Nm; at DN80 it is 35 Nm.", result["text"], [], [], None,
                                      None, result["disputed_values"])
        self.assertTrue(any("P-999-CUS-024" in r["text"] for r in checked["risky"]))
        self.assertFalse(any("292" in m["text"] for m in checked["missing"]))

    def test_literal_newlines_in_details_become_lines(self) -> None:
        text = governance.render_ledger("CUS", "t", "p", "P-999", "2026-11-24",
                                        [record("P-999-CUS-024", "review:x", "292？", ["- a\\n\\n### P-999-CUS-025｜假标题"])])
        self.assertNotIn("\\n", text)

    def test_plain_words_are_allowed_but_certificates_and_brands_stay(self) -> None:
        (self.build / "review-queue.jsonl").write_text("".join(json.dumps({"term": t, "kind": "unverified_name"}) + "\n"
                                                               for t in ["Products", "Pixel", "Adjustable", "Stainless", "TUV", "IEC", "Google", "Windows"]), encoding="utf-8")
        result = gs.auto(self.build)
        self.assertEqual(sorted(result["allowed"]), ["Adjustable", "Pixel", "Products", "Stainless"])
        decisions = json.loads((self.build / "review-decisions.json").read_text(encoding="utf-8"))
        self.assertIn(gs.VOCABULARY_VERSION, decisions["allow_rules"])

    def test_sync_picks_up_manual_edit_to_standard_label(self) -> None:
        self.run_overlay()
        vault = self.build / "vault"
        ledger = vault / governance.LEDGERS["ANM"][0]
        ledger.parent.mkdir(parents=True)
        # Item already exists in state as 待内部处理; human changes it directly to standard label 已关闭.
        ledger.write_text("| ANM ID | 发生了什么 | 涉及 | 当前阶段 | 下一责任人 | 最近更新 |\n| --- | --- | --- | --- | --- | --- |\n"
                          "| P-999-ANM-004 | x | 60 页 | 已关闭 | — | 2026-11-24 |\n", encoding="utf-8")
        self.assertEqual(gs.sync(self.build, vault)["taken"], 1)
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-ANM-004"]["status"], "closed")

    def test_collect_accepts_webpage_internal_governance_decisions_v1(self) -> None:
        self.run_overlay()
        webpage_export = {
            "schema": "governance-decisions.v1",
            "mode": "internal",
            "projectId": "P-999",
            "reviewRevision": "20261124-1",
            "decisions": [
                {
                    "id": "P-999-ANM-004",
                    "decision": "apply_fix",
                    "decisionLabel": "已按原图精校",
                    "targetStatus": "closed",
                    "selectedMembers": ["第 1 页|", "第 2 页|"],
                    "excludedMembers": ["第 3 页|"],
                    "values": {},
                    "note": "前两页已修",
                },
                {
                    "id": "P-999-MAT-007",
                    "decision": "escalate_cus",
                    "decisionLabel": "转客户确认",
                    "targetStatus": "escalated_cus",
                    "values": {"cus_question": "请确认尺寸图型号归属"},
                    "note": "",
                },
                {
                    "id": "P-999-ANM-002",
                    "decision": "",
                },
            ],
        }
        result = gs.collect(self.build, webpage_export)
        self.assertEqual(result["problems"], [])
        records, _ = self.run_overlay()
        anm4 = next(r for r in records["ANM"] if r["id"] == "P-999-ANM-004")
        self.assertIn("剩 58 / 60", anm4["row"][2])
        mat7 = next(r for r in records["MAT"] if r["id"] == "P-999-MAT-007")
        self.assertIn("已转 CUS", mat7["row"][2])

    def test_html_table_guard_masks_multiline_tr_and_skips_unrelated_articles(self) -> None:
        import check_article
        import kb_lookup
        vault = self.build / "vault-root"
        yfd = vault / "03_正式知识/10_客户知识/20_产品介绍/产品系列-YFD71F.md"
        other = vault / "03_正式知识/10_客户知识/20_产品介绍/产品系列-BV100.md"
        yfd.parent.mkdir(parents=True)
        yfd.write_text("---\ntitle: \"产品系列-YFD71F\"\n---\n\n# 产品系列-YFD71F\n\n## 参数\n\n"
                       "<table>\n<tr>\n  <td rowspan=\"2\">DN65</td>\n  <td>292</td>\n</tr>\n"
                       "<tr>\n  <td>35</td>\n</tr>\n</table>\n", encoding="utf-8")
        other.write_text("---\ntitle: \"产品系列-BV100\"\n---\n\n# 产品系列-BV100\n\n## 参数\n\n- 长度：292 mm\n", encoding="utf-8")
        write_json(vault / kb_lookup.GUARDS, {"guards": [{"id": "P-999-CUS-024", "page": "产品系列-YFD71F", "section": "参数",
                                                          "row": "DN65", "column": "PN10", "value": "292", "question": "292？"}]})
        # Multi-line HTML table row is masked cleanly without breaking rowspan="2".
        res_yfd = kb_lookup.pack(vault, ["产品系列-YFD71F#参数"], [], None, False, True, brief=False)
        self.assertIn("rowspan=\"2\"", res_yfd["text"])
        self.assertIn("<td>[待客户核实，不可引用：P-999-CUS-024]</td>", res_yfd["text"])
        self.assertTrue(res_yfd["disputed_values"][0]["located"])

        # Unrelated product pack does NOT carry YFD71F's disputed value and check_article does not falsely flag BV100.
        res_other = kb_lookup.pack(vault, ["产品系列-BV100#参数"], [], None, False, True, brief=False)
        self.assertEqual(res_other["disputed_values"], [])
        pack_md = self.build / "bv100-pack.md"
        pack_md.write_text(res_other["text"], encoding="utf-8")
        write_json(pack_md.with_suffix(".json"), {"disputed_values": res_other["disputed_values"]})
        guards = check_article.disputed_values([pack_md], vault)
        checked_other = check_article.check("BV100 overall length is 292 mm.", res_other["text"], [], [], vault, None, guards)
        self.assertFalse(any("P-999-CUS-024" in r["text"] for r in checked_other["risky"]))
        # But if the article mentions YFD71F and 292 without packing YFD71F, vault-wide guard still catches it!
        checked_leak = check_article.check("YFD71F torque is 292 Nm.", res_other["text"], [], [], vault, None, guards)
        self.assertTrue(any("P-999-CUS-024" in r["text"] for r in checked_leak["risky"]))

    def test_dry_run_preview_and_undo_for_collect_and_auto(self) -> None:
        self.run_overlay()
        # dry-run must not mutate state on disk.
        preview = gs.collect(self.build, [{"id": "P-999-MAT-007", "action": "close", "note": "整组保留"}], dry_run=True)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["preview"]["groups_changed"], 1)
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-MAT-007"]["status"], "action_needed")

        # Real collect records batch_id, and undo reverts it cleanly.
        applied = gs.collect(self.build, [{"id": "P-999-MAT-007", "action": "close", "note": "整组保留"}])
        self.assertTrue(applied["batch_id"])
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-MAT-007"]["status"], "closed")
        reverted = gs.undo(self.build, applied["batch_id"])
        self.assertEqual(reverted["undone"], applied["batch_id"])
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-MAT-007"]["status"], "action_needed")

        # auto + undo restores review-decisions.json cleanly.
        (self.build / "review-queue.jsonl").write_text(json.dumps({"term": "Adjustable", "kind": "unverified_name"}) + "\n", encoding="utf-8")
        auto_res = gs.auto(self.build)
        self.assertEqual(auto_res["allowed"], ["Adjustable"])
        gs.undo(self.build, auto_res["batch_id"])
        self.assertEqual(json.loads((self.build / "review-decisions.json").read_text(encoding="utf-8")).get("allow_terms", []), [])

    def test_scoped_allow_term_and_rule_aware_reopen(self) -> None:
        import guard_blocks
        res = gs.allow_term(self.build, "AcmeSpec", scope="doc:DOC-1")
        self.assertNotIn("problems", res)
        decisions = json.loads((self.build / "review-decisions.json").read_text(encoding="utf-8"))
        vocab = guard_blocks.load_vocabulary({"own_terms": [], "vocabularies": []}, decisions)
        doc_vocabs = guard_blocks.load_doc_scoped_vocabulary(decisions)
        blk1 = {"doc_id": "DOC-1", "kind": "text", "group": "s1", "text": "AcmeSpec supported", "ocr": True}
        blk2 = {"doc_id": "DOC-2", "kind": "text", "group": "s1", "text": "AcmeSpec supported", "ocr": True}
        _, _, u1 = guard_blocks.scan_block(blk1, None, None, set(), [], vocab, doc_vocabs.get("DOC-1"))
        _, _, u2 = guard_blocks.scan_block(blk2, None, None, set(), [], vocab, doc_vocabs.get("DOC-2"))
        self.assertNotIn("AcmeSpec", u1)
        self.assertIn("AcmeSpec", u2)

        # Rule-aware reopen: project-scoped risk_retained absorbs same-class additions without reopening.
        self.run_overlay()
        gs.collect(self.build, [{"id": "P-999-ANM-002", "action": "risk_retained", "scope": "project", "note": "AI识别页均保留⚠"}])
        more = findings()
        more["ANM"][0]["details"].append("- [[画册#第 99 页|第 99 页]]")
        gs.overlay(self.build, more)
        self.assertEqual(gs.load_state(self.build)["items"]["P-999-ANM-002"]["status"], "risk_retained")

    def test_risk_drawer_exports_full_legacy_evidence(self) -> None:
        records = findings()
        detail = "按原图核对表头、孔型及公差列。" * 14 + "已恢复完整尺寸表。"
        text = f"[[画册#第 15 页|画册 · 第 15 页]]：{detail}"
        risk = records["ANM"][1]
        risk["details"][16] = "- " + text
        gs.overlay(self.build, records)
        state = gs.load_state(self.build)
        item = state["items"][risk["id"]]
        item["status"] = "risk_retained"
        key = gs.member_key(text)
        item["members"][key]["text"] = text[:160]
        gs.save_state(self.build, state)
        next(member for member in risk["members"] if member["key"] == key)["text"] = text[:160]
        write_json(self.build / "governance.json", records)

        exported = json.loads(gs.export_internal_webpage_json(self.build).read_text(encoding="utf-8"))
        drawer = next(record for record in exported["riskRetained"] if record["id"] == risk["id"])
        self.assertEqual(len(drawer["members"]), 60)
        self.assertIn({"label": "画册 · 第 15 页", "detail": detail}, drawer["members"])
        self.assertEqual(gs.load_state(self.build), state)

    def test_webpage_json_exports_and_feedback_json_import(self) -> None:
        import subprocess
        self.run_overlay()
        write_json(self.build / "routes.json", {
            "doc1": {"display_name": "画册.pdf", "source_relpath": "01_画册/画册.pdf"},
        })
        internal_json = gs.export_internal_webpage_json(self.build)
        internal_data = json.loads(internal_json.read_text(encoding="utf-8"))
        self.assertEqual(internal_data["schema"], "internal-review-input.v1")
        self.assertEqual(len(internal_data["issues"]), 2)
        self.assertEqual(len(internal_data["riskRetained"]), 1)

        # Long member text (>200 chars) must not be truncated and splits wiki-link title from full detail.
        long_tail = "此前仅提取到残缺表头，现已对照原图逐格恢复并复核完毕，完整保留全部孔型与公差列。"
        long_line = f"- [[产品画册-YFZ41T#第 15 页|产品画册-YFZ41T · 第 15 页]]：已逐图恢复两张完整尺寸表及各组三行示意图。孔型图标按原页图例改用原文Blind hole thread、Through hole、Drilling through作列头；T后两图标共用一格，2--0等与末列-2/-4均保留原字。{long_tail}"
        long_records = findings()
        long_records["ANM"][1]["details"] = [long_line]
        gs.overlay(self.build, long_records)
        write_json(self.build / "governance.json", {k: [{x: y for x, y in r.items() if x != "details"} for r in v]
                                                    for k, v in long_records.items()})
        long_json = json.loads(gs.export_internal_webpage_json(self.build).read_text(encoding="utf-8"))
        anm4 = next(i for i in long_json["issues"] if i["id"] == "P-999-ANM-004")
        self.assertEqual(anm4["members"][0]["label"], "产品画册-YFZ41T · 第 15 页")
        self.assertTrue(anm4["members"][0]["detail"].endswith(long_tail))

        exported = gs.cus_export(self.build, None)
        chosen = gs.load_state(self.build)["cus_batches"][exported["batch"]]["items"]
        customer_json = gs.export_customer_webpage_json(self.build, exported["batch"], chosen)
        customer_data = json.loads(customer_json.read_text(encoding="utf-8"))
        self.assertEqual(customer_data["schema"], "customer-review-input.v1")
        self.assertTrue(any(i["kind"] == "usage" for i in customer_data["issues"]))
        self.assertTrue(any(i["kind"] == "fact" for i in customer_data["issues"]))

        # If sibling customer-confirmation-webpage skill is present, validate end-to-end HTML build!
        webpage_builder = ROOT.parent / "customer-confirmation-webpage" / "scripts" / "build_review_page.py"
        if webpage_builder.is_file():
            r_int = subprocess.run([sys.executable, str(webpage_builder), "--mode", "internal",
                                    "--data", str(internal_json), "--output", str(self.build / "内部决策" / "int.html")],
                                   capture_output=True, text=True, encoding="utf-8", env=UTF8_ENV, check=False)
            self.assertEqual(r_int.returncode, 0, r_int.stderr)
            r_cus = subprocess.run([sys.executable, str(webpage_builder), "--mode", "customer",
                                    "--data", str(customer_json), "--output", str(self.build / "交付客户" / "cus.html")],
                                   capture_output=True, text=True, encoding="utf-8", env=UTF8_ENV, check=False)
            self.assertEqual(customer_data["reviewStage"], "draft")
            self.assertNotEqual(r_cus.returncode, 0, "Incomplete drafts must never ship")
            self.assertFalse((self.build / "交付客户" / "cus.html").exists())

        # apply_answers.py reads customer-feedback.v1 JSON natively.
        run_root = Path(self.temp.name) / "run-apply"
        build_dir = run_root / "04_知识库构建"
        build_dir.mkdir(parents=True)
        cfg = run_root / "kb-config.json"
        write_json(cfg, {"project_id": "P-999"})
        write_json(build_dir / "governance.json", json.loads((self.build / "governance.json").read_text(encoding="utf-8")))
        write_json(build_dir / gs.STATE, gs.load_state(self.build))
        feedback = run_root / "feedback.json"
        write_json(feedback, {
            "schema": "customer-feedback.v1",
            "projectId": "P-999",
            "reviewRevision": exported["batch"],
            "reviewer": {"name": "王工", "team": "研发部"},
            "answers": [
                {"id": "P-999-CUS-007", "answerId": "P-999-CUS-007.1", "decision": "whole", "answerText": "可以公开使用"},
                {"id": "P-999-CUS-006", "answerId": "P-999-CUS-006.1", "decision": "revise", "values": {"correct_value": "Model-A"},
                 "answerText": "按我填写的内容修改：Model-A"},
            ],
        })
        res = subprocess.run([sys.executable, str(ROOT / "scripts" / "apply_answers.py"),
                              "--out", str(run_root), "--config", str(cfg), "--answers", str(feedback)],
                             capture_output=True, text=True, encoding="utf-8", env=UTF8_ENV, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        out_json = json.loads(res.stdout)
        self.assertEqual(out_json["applied"], 1)
        self.assertEqual(out_json["notes_for_people"], 2)  # 1 revise answer + 1 reviewer audit note on whole approval.
        self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["client_answers"]["doc1"], "keep")
        self.assertEqual(gs.load_state(build_dir)["items"]["P-999-CUS-007"]["status"], "answered")

    def test_dimension_drawing_grouping_and_migrate(self) -> None:
        # Three drawings with different model evidence levels split into 3 MAT groups.
        write_json(self.build / "page-check" / "results.json", {
            "i1|page 1": {"item_id": "i1", "unit": "page", "page": 1, "dimension_drawing": True, "drawing_model_confirmed": False},
            "i2|page 1": {"item_id": "i2", "unit": "page", "page": 1, "dimension_drawing": True, "drawing_model_confirmed": False},
            "i3|page 1": {"item_id": "i3", "unit": "page", "page": 1, "dimension_drawing": True, "drawing_model_confirmed": False},
        })
        docs = {
            "DOC-1": {"doc_id": "DOC-1", "item_id": "i1", "title": "规格书-DS50", "file_name": "规格书-DS50.md", "tier": "T1"},
            "DOC-2": {"doc_id": "DOC-2", "item_id": "i2", "title": "其他-尺寸图集", "file_name": "其他-尺寸图集.md", "tier": "T1"},
            "DOC-3": {"doc_id": "DOC-3", "item_id": "i3", "title": "其他-未命名", "file_name": "其他-未命名.md", "tier": "T1"},
        }
        routes = {
            "i1": {"route": "kb", "display_name": "spec.pdf", "source_relpath": "spec.pdf"},
            "i2": {"route": "kb", "display_name": "X200-drawing.pdf", "source_relpath": "X200/drawing.pdf"},
            "i3": {"route": "kb", "display_name": "misc.pdf", "source_relpath": "misc.pdf"},
        }
        governance.build("P-999", self.build, routes, docs, [], [], {}, [], {}, (True, ""), {})
        gov = json.loads((self.build / "governance.json").read_text(encoding="utf-8"))
        mat_keys = {r["key"] for r in gov["MAT"]}
        self.assertIn("dimension_drawing_model:neighbor_title", mat_keys)
        self.assertIn("dimension_drawing_model:weak_hint", mat_keys)
        self.assertIn("dimension_drawing_model:unknown", mat_keys)

        # migrate upgrades state to v2 and migrates allow_terms into scoped_allow_terms idempotently.
        write_json(self.build / "review-decisions.json", {"allow_terms": ["Pixel"]})
        mig = gs.migrate(self.build, self.build / "vault")
        self.assertEqual(mig["schema"], gs.STATE_SCHEMA)
        self.assertEqual(mig["migrated_allow_rules"], 1)
        self.assertEqual(gs.migrate(self.build, self.build / "vault")["migrated_allow_rules"], 0)

    def test_auto_inflections_resolved_text_errors_and_apply_terms_risk_retained(self) -> None:
        # 1) auto() matches inflections, auto-closes already-fixed text_errors, and exports remaining terms in batches.
        records = findings()
        records["ANM"][1]["details"] = [
            "- [[画册#第 1 页|画册 · 第 1 页]]：已逐图恢复完整尺寸表",
            "- [[画册#第 2 页|画册 · 第 2 页]]：与原图一致，仅纯排版差异",
            "- [[画册#第 3 页|画册 · 第 3 页]]：原印 292 疑似印错，仍待确认",
        ]
        gs.overlay(self.build, records)
        write_json(self.build / "governance.json", {k: [{x: y for x, y in r.items() if x != "details"} for r in v]
                                                    for k, v in records.items()})
        (self.build / "review-queue.jsonl").write_text("".join(
            json.dumps({"term": t, "kind": "unverified_name", "blocks": 3, "documents": 2, "examples": [f"ctx {t}"]}) + "\n"
            for t in ["Adjusted", "Connecting", "Policies", "TUV", "Google", "MysteryBrand"]
        ), encoding="utf-8")
        auto_res = gs.auto(self.build)
        self.assertEqual(sorted(auto_res["allowed"]), ["Adjusted", "Connecting", "Policies"])
        self.assertEqual(auto_res["closed_text_errors"], 2)
        self.assertEqual(auto_res["remaining_terms"], 3)
        self.assertEqual(len(auto_res["term_batches"]), 1)
        anm4_state = gs.load_state(self.build)["items"]["P-999-ANM-004"]
        open_left = [m for m in anm4_state["members"].values() if m["status"] not in gs.DONE_MEMBER]
        self.assertEqual(len(open_left), 1)
        self.assertIn("292", open_left[0]["text"])

        # 2) apply_terms routes brands/certs into risk_retained_terms (even if CERT_LIKE was passed in allow)
        #    while allowing ordinary ALL-CAPS words/headings like HOME, FAQ, HDMI, OEM.
        applied = gs.apply_terms(self.build, {
            "allow": ["TUV", "ISO9001", "HOME", "FAQ", "HDMI", "OEM"],
            "risk_retained": ["Google"],
            "deny": [],
            "human": ["MysteryBrand"],
        })
        self.assertEqual(applied["added_allow"], 4)
        self.assertEqual(applied["cert_diverted_to_retained"], ["TUV", "ISO9001"])
        self.assertEqual(applied["added_retained"], 3)
        self.assertEqual(applied["remaining_for_human"], ["MysteryBrand"])

        # 3) governance.build splits unverified_name into pending (MysteryBrand only) and risk_retained (TUV, Google).
        docs = {"DOC-1": {"doc_id": "DOC-1", "item_id": "i1", "title": "画册", "file_name": "画册.md", "tier": "T1"}}
        blocks = [{"doc_id": "DOC-1", "status": "flagged", "kind": "text", "group": "第 1 页", "locator": "page 1",
                   "text": "TUV Google MysteryBrand", "flags": [{"type": "unverified_name", "terms": ["TUV", "Google", "MysteryBrand"]}]}]
        governance.build("P-999", self.build, {}, docs, blocks, [], {}, [], {}, (True, ""), {})
        gov = json.loads((self.build / "governance.json").read_text(encoding="utf-8"))
        pending = next(r for r in gov["ANM"] if r["key"] == "unverified_name")
        retained = next(r for r in gov["ANM"] if r["key"] == "unverified_name_retained")
        self.assertIn("1 个没核实过的词", pending["row"][0])
        self.assertEqual(retained["row"][2], "风险保留")

        # 4) undo reverts apply_terms cleanly.
        gs.undo(self.build, applied["batch_id"])
        self.assertEqual(json.loads((self.build / "review-decisions.json").read_text(encoding="utf-8")).get("risk_retained_terms", []), [])

    def test_confirmed_media_image_needs_review_and_real_webpage_evidence(self) -> None:
        from routing import configured_route
        asset = {"item_id": "img1", "decision": "A", "asset_kind": "image", "display_name": "hero.jpg",
                 "path": "A/hero.jpg", "usable_as_fact": True}
        self.assertEqual(configured_route(asset, {})["reason"], "image_needs_review")
        routed = configured_route(asset, {"confirmed_media": {"img1": {"purpose": "官网产品图", "basis": "经办人确认"}}})
        self.assertEqual((routed["route"], routed["reason"]), ("media", "media_kept"))

        # image_needs_review must go to internal MAT, never fake customer CUS "images".
        routes = {"img1": {"route": "hold", "reason": "image_needs_review", "display_name": "hero.jpg"}}
        governance.build("P-999", self.build, routes, {}, [], [], {}, [], {}, (True, ""), {})
        gov = json.loads((self.build / "governance.json").read_text(encoding="utf-8"))
        self.assertTrue(any(r["key"] == "image_needs_review" for r in gov["MAT"]))
        self.assertFalse(any(r["key"] == "images" for r in gov["CUS"]))

        # Customer webpage export pulls real verbatim excerpt from blocks.jsonl, adds listGroup/purpose, and excludes closed CUS.
        write_json(self.build / "governance.json", findings())
        (self.build / "docs.jsonl").write_text(
            json.dumps({"doc_id": "D1", "item_id": "doc1", "title": "客户案例"}, ensure_ascii=False) + "\n"
            + json.dumps({"doc_id": "D2", "item_id": "doc2", "title": "画册"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (self.build / "blocks.jsonl").write_text(
            json.dumps({"block_id": "b1", "doc_id": "D1", "group": "第 1 页", "locator": "page 1", "status": "kept", "text": "意大利市政输水项目真实原文摘录。"}, ensure_ascii=False) + "\n"
            + json.dumps({"block_id": "b2", "doc_id": "D2", "group": "第 2 页", "locator": "page 2", "status": "kept", "text": "画册真实参数原文：DN1400 PN16。"}, ensure_ascii=False) + "\n"
            + json.dumps({"block_id": "b3", "doc_id": "D2", "group": "第 56 页", "locator": "page 56", "status": "removed", "text": "AGV 搬运和举升说明被误删原句"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        write_json(self.build / "routes.json", {"doc1": {"display_name": "case.docx", "source_relpath": "A/case.docx"},
                                                "doc2": {"display_name": "brochure.pdf", "source_relpath": "A/brochure.pdf"}})
        # Close P-999-CUS-006; export must exclude it even if passed in chosen_ids.
        st = gs.load_state(self.build)
        st["items"]["P-999-CUS-006"] = {"status": "closed"}
        gs.save_state(self.build, st)
        cus_path = gs.export_customer_webpage_json(self.build, "B1", ["P-999-CUS-006", "P-999-CUS-007"])
        cus_data = json.loads(cus_path.read_text(encoding="utf-8"))
        self.assertEqual([i["cusId"] for i in cus_data["issues"]], ["P-999-CUS-007"])
        self.assertEqual(cus_data["issues"][0]["listGroup"]["id"], "perm-docs")
        self.assertIn("意大利市政输水项目真实原文摘录", cus_data["issues"][0]["evidence"][0]["excerpt"])

        # Internal webpage export enriches heavy_removal with removedText and separates exportedGroups from sentGroups.
        gov_hr = findings()
        gov_hr["MAT"].append(record("P-999-MAT-099", "heavy_removal", "规则删得多的资料", ["- [[画册]]：删掉 10 / 20 段（50%）"]))
        write_json(self.build / "governance.json", gov_hr)
        st["items"]["P-999-CUS-007"] = {"status": "exported", "batch": "B1"}
        gs.save_state(self.build, st)
        int_data = json.loads(gs.export_internal_webpage_json(self.build).read_text(encoding="utf-8"))
        hr = next(i for i in int_data["issues"] if i["id"] == "P-999-MAT-099")
        self.assertIn("AGV 搬运和举升说明被误删原句", hr["members"][0]["removedText"])
        self.assertEqual(int_data["cusSummary"]["exportedGroups"], 1)
        self.assertEqual(int_data["cusSummary"]["sentGroups"], 0)

    def test_merge_ledger_lets_closed_state_overwrite_legacy_machine_default_stage(self) -> None:
        old_md = (
            "# 客户确认台账\n\n"
            "| CUS ID | 事项 | 涉及 | 当前阶段 | 负责人 |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| P-001-CUS-001 | 案例能否公开 | 1 份 | 等待客户回复 | 内容运营 |\n"
            "| P-001-CUS-002 | 型号确认 | 1 项 | 等待客户回复（有新增） | 内容运营 |\n"
            "| P-001-CUS-003 | 特殊事项 | 1 项 | 等王总下周确认 | 内容运营 |\n"
        )
        new_md = (
            "# 客户确认台账\n\n"
            "| CUS ID | 事项 | 涉及 | 当前阶段 | 负责人 |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| P-001-CUS-001 | 案例能否公开 | 1 份 | 已关闭 | 内容运营 |\n"
            "| P-001-CUS-002 | 型号确认 | 1 项 | 已发待答（批次 B1） | 内容运营 |\n"
            "| P-001-CUS-003 | 特殊事项 | 1 项 | 待汇总 | 内容运营 |\n"
        )
        merged = governance.merge_ledger(old_md, new_md)
        self.assertIn("| P-001-CUS-001 | 案例能否公开 | 1 份 | 已关闭 |", merged)
        self.assertIn("| P-001-CUS-002 | 型号确认 | 1 项 | 已发待答（批次 B1） |", merged)
        # Custom human-typed stage is still preserved.
        self.assertIn("| P-001-CUS-003 | 特殊事项 | 1 项 | 等王总下周确认 |", merged)

    def test_export_customer_webpage_inherits_triage_questions_splits_specific_pending_and_matches_page_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "pkg"
            (pkg / "审计记录").mkdir(parents=True, exist_ok=True)
            write_json(pkg / "审计记录/triage-results.json", {
                "items": [
                    {
                        "item_id": "doc_range",
                        "client_review_items": [
                            {"location": "第 12–15 页", "summary": "复涂和加厚系列", "question": "请提供各系列现行规格和寿命依据。"},
                        ],
                    },
                    {
                        "item_id": "doc_unmatched",
                        "client_review_items": [
                            {"location": "第 25–28 张幻灯片", "summary": "检测演示视频", "question": "这几段检测演示可以用在官网吗？"},
                        ],
                    },
                    {
                        "item_id": "doc_whole_q",
                        "client_review_items": [
                            {"location": "全文", "summary": "销量与性能表述", "question": "请标出可发布表述并补充数据来源。"},
                        ],
                    },
                ]
            })

            write_json(self.build / "routes.json", {
                "doc_range": {"display_name": "产品手册.pdf", "source_relpath": "A/产品手册.pdf", "package": str(pkg)},
                "doc_unmatched": {"display_name": "培训课件.pptx", "source_relpath": "B/培训课件.pptx", "package": str(pkg)},
                "doc_whole_q": {"display_name": "宣传稿.docx", "source_relpath": "A/宣传稿.docx", "package": str(pkg)},
                "doc_plain": {"display_name": "整份案例.pdf", "source_relpath": "A/整份案例.pdf", "package": str(pkg)},
            })
            (self.build / "docs.jsonl").write_text(
                "\n".join([
                    json.dumps({"doc_id": "D_R", "item_id": "doc_range", "title": "产品手册"}, ensure_ascii=False),
                    json.dumps({"doc_id": "D_U", "item_id": "doc_unmatched", "title": "培训课件"}, ensure_ascii=False),
                    json.dumps({"doc_id": "D_W", "item_id": "doc_whole_q", "title": "宣传稿"}, ensure_ascii=False),
                    json.dumps({"doc_id": "D_P", "item_id": "doc_plain", "title": "整份案例"}, ensure_ascii=False),
                ]) + "\n",
                encoding="utf-8",
            )
            (self.build / "blocks.jsonl").write_text(
                "\n".join([
                    json.dumps({"block_id": "r1", "doc_id": "D_R", "group": "第 1 页", "locator": "page 1", "status": "kept", "text": "封面标题：甲公司 2026"}, ensure_ascii=False),
                    json.dumps({"block_id": "r12", "doc_id": "D_R", "group": "第 12 页", "locator": "page 12", "status": "pending_client", "text": "复涂系列常规厚度 16mm，寿命说明原文。"}, ensure_ascii=False),
                    json.dumps({"block_id": "r13f", "doc_id": "D_R", "group": "第 13 页", "locator": "page 13 figure 0", "figure_description": True, "status": "pending_client", "text": "红色圆形装饰图标，内有硬币。"}, ensure_ascii=False),
                    json.dumps({"block_id": "u1", "doc_id": "D_U", "group": "第 1 张幻灯片", "locator": "slide 1", "status": "pending_client", "text": "甲公司培训封面"}, ensure_ascii=False),
                    json.dumps({"block_id": "w1", "doc_id": "D_W", "group": "第 1 段", "locator": "para 1", "status": "pending_client", "text": "甲公司宣传稿正文第一段。"}, ensure_ascii=False),
                    json.dumps({"block_id": "p1", "doc_id": "D_P", "group": "第 1 页", "locator": "page 1", "status": "pending_client", "text": "整份案例真实原文摘录。"}, ensure_ascii=False),
                ]) + "\n",
                encoding="utf-8",
            )
            write_json(self.build / "governance.json", {
                "project_id": "P-001",
                "CUS": [
                    {
                        "id": "P-001-CUS-001", "key": "pending:doc_range", "row": ["《产品手册》1 处内容能否公开"],
                        "items": [{"sub_id": "1", "client_id": "P-001-CUS-001.1", "key": "第 12–15 页", "item_id": "doc_range",
                                   "name": "产品手册.pdf", "location": "第 12–15 页", "question": "《产品手册》第 12–15 页能否公开使用？"}],
                    },
                    {
                        "id": "P-001-CUS-002", "key": "pending:doc_unmatched", "row": ["《培训课件》能否进知识库"],
                        "items": [{"sub_id": "1", "client_id": "P-001-CUS-002.1", "key": "整份文件（待确认位置没找到：第 25–28 张幻灯片）",
                                   "item_id": "doc_unmatched", "name": "培训课件.pptx", "location": "",
                                   "question": "《培训课件》整份文件能否公开使用？"}],
                    },
                    {
                        "id": "P-001-CUS-003", "key": "pending:doc_whole_q", "row": ["《宣传稿》能否进知识库"],
                        "items": [{"sub_id": "1", "client_id": "P-001-CUS-003.1", "key": "整份文件", "item_id": "doc_whole_q",
                                   "name": "宣传稿.docx", "location": "", "question": "《宣传稿》整份文件能否公开使用？"}],
                    },
                    {
                        "id": "P-001-CUS-004", "key": "pending:doc_plain", "row": ["《整份案例》能否进知识库"],
                        "items": [{"sub_id": "1", "client_id": "P-001-CUS-004.1", "key": "整份文件", "item_id": "doc_plain",
                                   "name": "整份案例.pdf", "location": "", "question": "《整份案例》整份文件能否公开使用？"}],
                    },
                ],
                "MAT": [], "ANM": [], "conflicts": [], "guards": [],
            })

            cus_path = gs.export_customer_webpage_json(
                self.build, "B1", ["P-001-CUS-001", "P-001-CUS-002", "P-001-CUS-003", "P-001-CUS-004"]
            )
            issues = {i["cusId"]: i for i in json.loads(cus_path.read_text(encoding="utf-8"))["issues"]}

            # 1) Page-range item: inherits triage question/title, leaves perm-docs, matches real page 12 text (no cover/figure).
            c1 = issues["P-001-CUS-001"]
            self.assertNotIn("listGroup", c1)
            self.assertEqual(c1["kind"], "fact")
            self.assertEqual(c1["title"], "复涂和加厚系列")
            self.assertEqual(c1["question"], "请提供各系列现行规格和寿命依据。")
            self.assertEqual(c1["ledgerQuestion"], "《产品手册》第 12–15 页能否公开使用？")
            ex1 = c1["evidence"][0]["excerpt"]
            self.assertIn("复涂系列常规厚度 16mm", ex1)
            self.assertNotIn("封面标题", ex1)
            self.assertNotIn("红色圆形装饰图标", ex1)

            # 2) Unmatched slide range: rescued location, inherits triage summary/question, no slide-1 cover fallback.
            c2 = issues["P-001-CUS-002"]
            self.assertNotIn("listGroup", c2)
            self.assertEqual(c2["sourceLocation"], "第 25–28 张幻灯片")
            self.assertEqual(c2["title"], "检测演示视频")
            self.assertEqual(c2["question"], "这几段检测演示可以公开使用吗？")
            self.assertNotIn("官网", c2["question"])
            self.assertNotIn("excerpt", c2["evidence"][0])
            self.assertIn("第 25–28 张幻灯片", c2["evidence"][0]["location"])

            # 3) Whole-doc triage question: leaves perm-docs and inherits triage question.
            c3 = issues["P-001-CUS-003"]
            self.assertNotIn("listGroup", c3)
            self.assertEqual(c3["title"], "销量与性能表述")
            self.assertEqual(c3["question"], "请标出可发布表述并补充数据来源。")

            # 4) Plain whole-file permission without specific triage question: stays in perm-docs checklist.
            c4 = issues["P-001-CUS-004"]
            self.assertEqual(c4["kind"], "usage")
            self.assertEqual(c4["listGroup"]["id"], "perm-docs")

    def test_export_customer_webpage_splits_multipage_evidence_and_attaches_compressed_previews(self) -> None:
        from PIL import Image

        (self.build / "assets").mkdir(parents=True, exist_ok=True)
        (self.build / "page-check/pages").mkdir(parents=True, exist_ok=True)
        (self.build / "package-text").mkdir(parents=True, exist_ok=True)
        page_images = {}
        for pno in range(50, 53):
            fname = f"img-p{pno}.png"
            Image.new("RGBA", (1400, 900), (240, 245, 250, 255)).save(self.build / "assets" / fname)
            page_images[str(pno)] = fname
        for pno in range(53, 55):
            Image.new("RGB", (1200, 800), (250, 248, 240)).save(self.build / f"page-check/pages/doc5-hash-p{pno}.png")
        for pno in range(1, 9):
            Image.new("RGB", (800, 600), (245, 245, 245)).save(self.build / f"page-check/pages/doc8-hash-p{pno}.png")
        write_json(self.build / "package-text/extract-status.json", {"items": {"doc5": {"page_images": page_images}}})
        write_json(self.build / "routes.json", {
            "doc5": {"display_name": "方案手册.pdf", "source_relpath": "A/方案手册.pdf"},
            "doc8": {"display_name": "长手册.pdf", "source_relpath": "A/长手册.pdf"},
            "doc_bulk": {"display_name": "附件清单.pdf", "source_relpath": "A/附件清单.pdf"},
        })
        (self.build / "docs.jsonl").write_text(
            "\n".join([
                json.dumps({"doc_id": "D5", "item_id": "doc5", "title": "方案手册"}, ensure_ascii=False),
                json.dumps({"doc_id": "D8", "item_id": "doc8", "title": "长手册"}, ensure_ascii=False),
                json.dumps({"doc_id": "DB", "item_id": "doc_bulk", "title": "附件清单"}, ensure_ascii=False),
            ]) + "\n",
            encoding="utf-8",
        )
        blocks_lines = [
            json.dumps({"block_id": f"b{pno}", "doc_id": "D5", "group": f"第 {pno} 页", "locator": f"page {pno}",
                        "status": "pending_client", "text": f"方案第 {pno} 页真实内容"}, ensure_ascii=False)
            for pno in range(50, 55)
        ] + [
            json.dumps({"block_id": f"e{pno}", "doc_id": "D8", "group": f"第 {pno} 页", "locator": f"page {pno}",
                        "status": "pending_client", "text": f"长手册第 {pno} 页要点"}, ensure_ascii=False)
            for pno in range(1, 9)
        ] + [
            json.dumps({"block_id": "db1", "doc_id": "DB", "group": "第 1 页", "locator": "page 1",
                        "status": "pending_client", "text": "附件清单整份原文"}, ensure_ascii=False)
        ]
        (self.build / "blocks.jsonl").write_text("\n".join(blocks_lines) + "\n", encoding="utf-8")
        write_json(self.build / "governance.json", {
            "project_id": "P-001",
            "CUS": [
                {"id": "P-001-CUS-001", "key": "pending:doc5", "row": ["《方案手册》1 处待确认"],
                 "items": [{"sub_id": "1", "client_id": "P-001-CUS-001.1", "key": "第 50–54 页", "item_id": "doc5",
                            "name": "方案手册.pdf", "location": "第 50–54 页", "question": "第 50–54 页哪些可公开使用？"}]},
                {"id": "P-001-CUS-002", "key": "pending:doc8", "row": ["《长手册》1 处待确认"],
                 "items": [{"sub_id": "1", "client_id": "P-001-CUS-002.1", "key": "第 1–8 页", "item_id": "doc8",
                            "name": "长手册.pdf", "location": "第 1–8 页", "question": "第 1–8 页哪些可公开使用？"}]},
                {"id": "P-001-CUS-003", "key": "pending:doc_bulk", "row": ["《附件清单》能否进知识库"],
                 "items": [{"sub_id": "1", "client_id": "P-001-CUS-003.1", "key": "整份文件", "item_id": "doc_bulk",
                            "name": "附件清单.pdf", "location": "", "question": "能否公开使用？"}]},
            ],
            "MAT": [], "ANM": [], "conflicts": [], "guards": [],
        })

        cus_path = gs.export_customer_webpage_json(
            self.build, "B1", ["P-001-CUS-001", "P-001-CUS-002", "P-001-CUS-003"]
        )
        issues = {i["cusId"]: i for i in json.loads(cus_path.read_text(encoding="utf-8"))["issues"]}

        # 5-page range -> 5 separate per-page entries with compressed JPEGs (<= 1040px wide) and NO raw OCR excerpt dumps.
        ev5 = issues["P-001-CUS-001"]["evidence"]
        self.assertEqual([e["location"] for e in ev5], [f"第 {p} 页" for p in range(50, 55)])
        for pno, e in zip(range(50, 55), ev5):
            self.assertNotIn("excerpt", e)
            self.assertFalse(e["highlighted"])
            img_file = cus_path.parent / e["imagePath"]
            self.assertTrue(img_file.is_file())
            self.assertEqual(img_file.suffix, ".jpg")
            with Image.open(img_file) as im:
                self.assertLessEqual(im.width, 1040)

        # 8-page range -> 6 capped preview images (including 1 and 8) without raw OCR text; 2 non-imaged pages keep text excerpts.
        ev8 = issues["P-001-CUS-002"]["evidence"]
        self.assertEqual(len(ev8), 8)
        with_imgs = [e for e in ev8 if e.get("imagePath")]
        without_imgs = [e for e in ev8 if not e.get("imagePath")]
        self.assertEqual(len(with_imgs), 6)
        self.assertIn("第 1 页", [e["location"] for e in with_imgs])
        self.assertIn("第 8 页", [e["location"] for e in with_imgs])
        for e in with_imgs:
            self.assertNotIn("excerpt", e)
        self.assertEqual(len(without_imgs), 2)
        for e in without_imgs:
            self.assertIn("长手册第", e["excerpt"])

        # Bulk perm-docs item stays lightweight without imagePath.
        ev_bulk = issues["P-001-CUS-003"]["evidence"]
        self.assertEqual(len(ev_bulk), 1)
        self.assertNotIn("imagePath", ev_bulk[0])

    def test_export_customer_webpage_groups_homogeneous_page_auth_above_threshold(self) -> None:
        from PIL import Image

        (self.build / "assets").mkdir(parents=True, exist_ok=True)
        (self.build / "package-text").mkdir(parents=True, exist_ok=True)
        page_images = {}
        for pno in range(21, 25):
            fname = f"brochure-p{pno}.png"
            Image.new("RGB", (1200, 800), (242, 246, 250)).save(self.build / "assets" / fname)
            page_images[str(pno)] = fname
        write_json(self.build / "package-text/extract-status.json", {"items": {"doc_brochure": {"page_images": page_images}}})
        write_json(self.build / "routes.json", {
            "doc_brochure": {"display_name": "产品画册.pdf", "source_relpath": "A/产品画册.pdf"},
            "doc_deck": {"display_name": "培训课件.pptx", "source_relpath": "A/培训课件.pptx"},
            "doc_spec": {"display_name": "技术规格书.pdf", "source_relpath": "A/技术规格书.pdf"},
        })
        (self.build / "docs.jsonl").write_text(
            "\n".join([
                json.dumps({"doc_id": "DBR", "item_id": "doc_brochure", "title": "产品画册"}, ensure_ascii=False),
                json.dumps({"doc_id": "DDK", "item_id": "doc_deck", "title": "培训课件"}, ensure_ascii=False),
                json.dumps({"doc_id": "DSP", "item_id": "doc_spec", "title": "技术规格书"}, ensure_ascii=False),
            ]) + "\n",
            encoding="utf-8",
        )
        blocks = [
            json.dumps({"block_id": f"br{pno}", "doc_id": "DBR", "group": f"第 {pno} 页", "locator": f"page {pno}",
                        "status": "pending_client", "text": f"甲公司案例第 {pno} 页"}, ensure_ascii=False)
            for pno in range(21, 25)
        ] + [
            json.dumps({"block_id": f"dk{pno}", "doc_id": "DDK", "group": f"第 {pno} 张幻灯片", "locator": f"slide {pno}",
                        "status": "pending_client", "text": f"演示视频第 {pno} 页"}, ensure_ascii=False)
            for pno in (10, 12)
        ] + [
            json.dumps({"block_id": f"sp{pno}", "doc_id": "DSP", "group": f"第 {pno} 页", "locator": f"page {pno}",
                        "status": "pending_client", "text": f"规格书第 {pno} 页参数"}, ensure_ascii=False)
            for pno in range(1, 5)
        ]
        (self.build / "blocks.jsonl").write_text("\n".join(blocks) + "\n", encoding="utf-8")
        cus_records = [
            {
                "id": f"P-001-CUS-0{pno}", "key": "pending:doc_brochure", "row": [f"《产品画册》第 {pno} 页案例授权"],
                "items": [{"sub_id": "1", "client_id": f"P-001-CUS-0{pno}.1", "key": f"第 {pno} 页", "item_id": "doc_brochure",
                           "name": "产品画册.pdf", "location": f"第 {pno} 页",
                           "question": f"《产品画册》第 {pno} 页客户案例照片和文字可以公开使用吗？"}],
            }
            for pno in range(21, 25)
        ] + [
            {
                "id": f"P-001-CUS-1{idx}", "key": "pending:doc_deck", "row": [f"《培训课件》第 {pno} 张幻灯片视频授权"],
                "items": [{"sub_id": "1", "client_id": f"P-001-CUS-1{idx}.1", "key": f"第 {pno} 张幻灯片", "item_id": "doc_deck",
                           "name": "培训课件.pptx", "location": f"第 {pno} 张幻灯片",
                           "question": f"《培训课件》第 {pno} 张幻灯片演示视频可以公开使用吗？"}],
            }
            for idx, pno in enumerate((10, 12), start=1)
        ] + [
            {
                "id": "P-001-CUS-201", "key": "pending:doc_spec", "row": ["尺寸参数不一致"],
                "items": [{"sub_id": "1", "client_id": "P-001-CUS-201.1", "key": "第 1 页", "item_id": "doc_spec",
                           "name": "技术规格书.pdf", "location": "第 1 页",
                           "original_values": [["中文版", "120 mm"], ["英文版", "125 mm"]],
                           "question": "《技术规格书》第 1 页尺寸以哪个为准？"}],
            },
            {
                "id": "P-001-CUS-202", "key": "pending:doc_spec", "row": ["允差单位疑为笔误"],
                "items": [{"sub_id": "1", "client_id": "P-001-CUS-202.1", "key": "第 2 页", "item_id": "doc_spec",
                           "name": "技术规格书.pdf", "location": "第 2 页",
                           "question": "《技术规格书》第 2 页重量单位印成 kg/m³，是否为笔误？"}],
            },
            {
                "id": "P-001-CUS-203", "key": "pending:doc_spec", "row": ["销量表述需提供依据"],
                "items": [{"sub_id": "1", "client_id": "P-001-CUS-203.1", "key": "第 3 页", "item_id": "doc_spec",
                           "name": "技术规格书.pdf", "location": "第 3 页",
                           "question": "《技术规格书》第 3 页“行业第一”能否公开使用？如使用请补充数据来源。"}],
            },
            {
                "id": "P-001-CUS-204", "key": "pending:doc_spec", "row": ["承重参数待核实"],
                "items": [{"sub_id": "1", "client_id": "P-001-CUS-204.1", "key": "第 4 页", "item_id": "doc_spec",
                           "name": "技术规格书.pdf", "location": "第 4 页",
                           "question": "《技术规格书》第 4 页静载参数数值是否正确？"}],
            },
        ]
        write_json(self.build / "governance.json", {
            "project_id": "P-001", "CUS": cus_records, "MAT": [], "ANM": [], "conflicts": [], "guards": [],
        })

        chosen = [r["id"] for r in cus_records]
        cus_path = gs.export_customer_webpage_json(self.build, "B1", chosen)
        issues = {i["cusId"]: i for i in json.loads(cus_path.read_text(encoding="utf-8"))["issues"]}

        # 1) 4 homogeneous brochure page-auth items -> grouped into 1 listGroup checklist, keeping compressed .jpg imagePath.
        brochure_items = [issues[f"P-001-CUS-0{pno}"] for pno in range(21, 25)]
        group_ids = {item["listGroup"]["id"] for item in brochure_items}
        self.assertEqual(len(group_ids), 1)
        gid = next(iter(group_ids))
        self.assertTrue(gid.startswith("perm-pages-"))
        for idx, item in enumerate(brochure_items, start=21):
            self.assertEqual(item["kind"], "usage")
            self.assertEqual(item["csvCategory"], gs.PERMISSION_CATEGORY)
            self.assertEqual(item["answerId"], f"P-001-CUS-0{idx}.1")
            self.assertEqual([c["label"] for c in item["choices"]], ["可以公开使用", "仅部分可用", "不使用", "稍后确认"])
            self.assertTrue(item["evidence"][0]["imagePath"].endswith(".jpg"))
            self.assertTrue((cus_path.parent / item["evidence"][0]["imagePath"]).is_file())

        # 2) 2 homogeneous video-auth items (< 3 threshold) -> stay as individual cards without listGroup.
        for cid in ("P-001-CUS-11", "P-001-CUS-12"):
            self.assertNotIn("listGroup", issues[cid])

        # 3) 4 fact/parameter/conflict/claim items on same document -> always individual fact cards without listGroup.
        for cid in ("P-001-CUS-201", "P-001-CUS-202", "P-001-CUS-203", "P-001-CUS-204"):
            self.assertEqual(issues[cid]["kind"], "fact")
            self.assertNotIn("listGroup", issues[cid])

    def test_split_media_item_stays_separate_and_uses_display_name(self) -> None:
        write_json(self.build / "governance-ids.json", {
            "CUS": {
                "media:企业素材": 1,
                "media:企业素材/local-m1": 2,
            },
        })
        write_json(self.build / gs.STATE, {
            "schema": gs.STATE_SCHEMA,
            "items": {
                "P-999-CUS-001": {"ledger": "CUS", "status": "closed", "key": "media:企业素材", "members": {}, "records": []},
                "P-999-CUS-002": {
                    "ledger": "CUS", "status": "closed", "vanished_from": "exported",
                    "key": "media:企业素材/local-m1", "batch": "B1",
                    "members": {"P-999-CUS-002.1": {"status": "open", "text": "旧问法"}}, "records": [],
                },
            },
            "cus_batches": {"B1": ["P-999-CUS-002"]},
            "disputed_values": [], "extra_cus": [], "history": [], "question_overrides": {},
        })
        routes = {
            "local-m1": {
                "route": "media", "reason": "media_awaiting_client",
                "review_group": "企业素材", "display_name": "产品展示视频.mp4",
                "path": "A-原文保留/企业素材/产品展示视频.mp4",
            }
        }
        governance.build("P-999", self.build, routes, {}, [], [], {}, [], {}, (True, ""), {})
        state = json.loads((self.build / gs.STATE).read_text(encoding="utf-8"))
        cus2 = state["items"]["P-999-CUS-002"]
        self.assertEqual(cus2["key"], "media:企业素材/local-m1")
        self.assertEqual(cus2["status"], "exported")
        self.assertNotIn("vanished_from", cus2)
        self.assertEqual(cus2["title"], "素材《产品展示视频.mp4》能否公开使用")

    def test_media_groups_in_config_groups_specified_media_items(self) -> None:
        write_json(self.build / "kb-config.json", {
            "project_id": "P-999",
            "media_groups": {
                "local-cert-1": "企业素材/品牌证书",
                "local-cert-2": "企业素材/品牌证书",
            },
        })
        routes = {
            "local-cert-1": {"route": "media", "reason": "media_awaiting_client", "review_group": "企业素材",
                             "display_name": "证书1.jpg", "path": "A-原文保留/企业素材/证书1.jpg"},
            "local-cert-2": {"route": "media", "reason": "media_awaiting_client", "review_group": "企业素材",
                             "display_name": "证书2.jpg", "path": "A-原文保留/企业素材/证书2.jpg"},
            "local-video-1": {"route": "media", "reason": "media_awaiting_client", "review_group": "企业素材",
                              "display_name": "视频.mp4", "path": "A-原文保留/企业素材/视频.mp4"},
        }
        governance.build("P-999", self.build, routes, {}, [], [], {}, [], {}, (True, ""), {})
        gov = json.loads((self.build / "governance.json").read_text(encoding="utf-8"))
        keys = {r["key"]: r for r in gov["CUS"]}
        self.assertIn("media:企业素材/品牌证书", keys)
        self.assertEqual(keys["media:企业素材/品牌证书"]["row"][1], "2 个")
        self.assertIn("media:企业素材", keys)
        self.assertEqual(keys["media:企业素材"]["row"][1], "1 个")

    def test_express_mode_blocks_webpage_and_cus_export(self) -> None:
        run_dir = self.build / "express_run"
        bdir = run_dir / "04_知识库构建"
        bdir.mkdir(parents=True)
        write_json(bdir / "kb-config.json", {"project_id": "P-999", "express_mode": True})
        write_json(bdir / "governance.json", {"CUS": [], "MAT": [], "ANM": []})
        with self.assertRaisesRegex(SystemExit, "极速版"):
            gs.main(["cus-export", "--out", str(run_dir)])
        with self.assertRaisesRegex(SystemExit, "极速版"):
            gs.main(["cus-sent", "--out", str(run_dir), "--batch", "B-1"])
        # Express mode allows internal decision webpage (MAT/ANM) and plain review.
        self.assertEqual(gs.main(["review", "--out", str(run_dir), "--webpage-json"]), 0)
        self.assertEqual(gs.main(["review", "--out", str(run_dir)]), 0)

    def test_plain_snippet_strips_wikilinks_before_truncation(self) -> None:
        raw = "[[02_源资料/10_净化原文/官网页面/新闻/新闻-How Can African Cities Reduce Water Loss Caused by Aging Pipeline Networks|新闻-How Can African Cities Reduce Water Loss Caused by Aging Pipeline Networks]]"
        out = gs._plain_snippet(raw, 60)
        self.assertNotIn("[[", out)
        self.assertNotIn("]]", out)
        self.assertTrue(out.endswith("…"))

    def test_company_facts_ignores_third_party_company_and_cleans_customer_facing_text(self) -> None:
        import governance as gov

        docs = {
            "DOC-1": {"doc_id": "DOC-1", "item_id": "i1", "title": "Tube钢管样册", "original_name": "Tube钢管样册.pdf", "tier": "T2", "folder": "其他", "file_name": "a.md"},
            "DOC-2": {"doc_id": "DOC-2", "item_id": "i2", "title": "紧固件样册", "original_name": "紧固件样册.pdf", "tier": "T2", "folder": "其他", "file_name": "b.md"},
        }
        blocks = [
            {"doc_id": "DOC-1", "block_id": "B1", "group": "第 2 页", "status": "kept",
             "text": "上海金保莱新材料科技有限公司成立于1989年，致力于不锈钢精密钢管生产。"},
            {"doc_id": "DOC-1", "block_id": "B2", "group": "第 2 页", "status": "kept",
             "text": "Shanghai Baoluo Stainless Steel Tube Co. Ltd was founded in 1989."},
            {"doc_id": "DOC-2", "block_id": "B3", "group": "第 2 页", "status": "kept",
             "text": "Established in 2004, Qewitco has been producing fasteners."},
        ]
        found = gov.company_facts(blocks, docs, own_terms=["威斯特", "Qewitco", "青岛威斯特国际贸易有限公司"])
        self.assertEqual(set(found["成立年份"].keys()), {"2004"})
        self.assertEqual(gs._clean_customer_facing_text("《其他-Basket Mesh产品样册》能否进知识库"),
                         "《Basket Mesh产品样册》能否对外公开使用")
        self.assertEqual(gs._clean_customer_facing_text("《报价单-9f25d8fe》能否进知识库", source_stem="Optical Tester"),
                         "《Optical Tester》能否对外公开使用")
        self.assertEqual(gs._clean_customer_facing_text("《规格书-b25832》能否对外公开使用", source_stem="OSA Spec"),
                         "《OSA Spec》能否对外公开使用")
        self.assertTrue(bool(gs._INTERNAL_AUDIT_NOTE_RE.search("确认是否为客户项目需求书，禁止直接当成自有规格。")))
        self.assertTrue(gs._is_email_attachment_cus({"items": [{"place": "附件/Test Report.pdf"}]}, {}))
        self.assertTrue(gs._is_email_attachment_cus({"items": [{"item_id": "x"}]}, {"x": {"path": "E-排除/交易往来/附件/a.pdf"}}))
        self.assertFalse(gs._is_email_attachment_cus({"items": [{"place": "02_产品资料库/NS1102X Brochure.pdf"}]}, {}))
        self.assertEqual(gs._clean_excerpt_text("<b>BRIEF INTRODUCTION</b>\n企业简介"), "BRIEF INTRODUCTION 企业简介")
        self.assertEqual(gs._clean_excerpt_text("| 表头 | | | | | 内容 |"), "表头 | 内容")
        self.assertEqual(gs._clean_excerpt_text("图标"), "")


if __name__ == "__main__":
    unittest.main()
