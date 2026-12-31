import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import kb_common  # noqa: E402
import kb_index  # noqa: E402
import kb_lookup  # noqa: E402
import light_mode  # noqa: E402
import render_kb  # noqa: E402


class Task5GuardrailsTests(unittest.TestCase):
    def test_kept_internally_clean_is_valid_and_hit_is_pending(self) -> None:
        routes = {
            "d-clean": {"decision": "D", "route": "kb", "reason": "kept_internally", "display_name": "产品规格.pdf", "source_hash": "1111111111"},
            "d-risky": {"decision": "D", "route": "kb", "reason": "kept_internally", "display_name": "宣传册.pdf", "source_hash": "2222222222"},
            "d-brand": {"decision": "D", "route": "kb", "reason": "kept_internally", "display_name": "对比表.pdf", "source_hash": "3333333333"},
            "d-client": {"decision": "D", "route": "kb", "reason": "resolved_by_answer", "display_name": "客户确认稿.pdf", "source_hash": "4444444444"},
            "d-ind": {"decision": "D", "route": "kb", "reason": "kept_internally", "display_name": "紧固件行业知识库.docx", "source_hash": "5555555555"},
        }
        blocks_by_item = {
            "d-clean": [{"status": "kept", "text": "304 不锈钢螺栓抗拉强度 700 MPa。", "flags": []}],
            "d-risky": [{"status": "kept", "text": "限时促销买一送一，内部备注仅供参考。", "flags": []}],
            "d-brand": [{"status": "kept", "text": "本方案参考 AcmeCompetitor 产品参数。", "flags": []}],
            "d-client": [{"status": "kept", "text": "限时优惠活动。", "flags": []}],
            "d-ind": [{"status": "kept", "text": "行业通用术语与背景参考，含内部备注。", "flags": []}],
        }
        guard_terms = {"hard": ["AcmeCompetitor"], "soft": []}
        pending = kb_common.unapproved_d(routes, {}, blocks_by_item=blocks_by_item, guard_terms=guard_terms)
        self.assertEqual(pending, ["d-brand", "d-risky"])
        # Once approved in approve_docs, it leaves pending
        pending2 = kb_common.unapproved_d(routes, {"approve_docs": ["d-risky"]}, blocks_by_item=blocks_by_item, guard_terms=guard_terms)
        self.assertEqual(pending2, ["d-brand"])

    def test_shared_industry_kb_carries_usage_scope_in_card_and_frontmatter(self) -> None:
        doc = {
            "doc_id": "DOC-1234567890", "title": "通用紧固件行业知识库", "original_name": "紧固件行业知识库.docx",
            "tier": "T2", "module": "90_行业知识", "item_id": "src-ind", "source_sha256": "a" * 64,
            "decision": "A", "shared_industry_kb": True, "folder": "行业资料", "file_name": "通用紧固件行业知识库.md",
        }
        card = render_kb.source_card(doc, "有效", [])
        self.assertTrue(any("用途限定" in line and "不代表客户自身能力" in line for line in card))
        rendered = render_kb.render_doc(
            doc, [{"block_id": "b1", "group": "正文", "locator": "第 1 段", "kind": "para", "text": "行业介绍", "status": "kept", "flags": []}],
            "有效", card, {}, {},
        )
        self.assertIn('usage_scope: "industry_background_only"', rendered)
        self.assertIn('uses: ["agent"]', rendered)
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source = vault / "02_源资料/10_净化原文/行业资料/通用紧固件行业知识库.md"
            source.parent.mkdir(parents=True)
            source.write_text(rendered, encoding="utf-8")
            formal = vault / "03_正式知识/10_客户知识/行业-速查.md"
            formal.parent.mkdir(parents=True)
            formal.write_text("# 行业速查\n\n- [[通用紧固件行业知识库|行业来源]]\n", encoding="utf-8")
            kb_index.build(vault)
            with closing(sqlite3.connect(kb_index.local_copy(vault))) as conn:
                uses, = conn.execute("select uses from doc_meta where doc_id = ?", (doc["doc_id"],)).fetchone()
            self.assertEqual(json.loads(uses), ["agent"])
            result = kb_lookup.pack(vault, [], ["行业介绍"], None, False, False, brief=False)
            self.assertIn("仅供内部参考，不可直接引用", result["text"])
            errors, warnings = light_mode._audit_light_guardrails(vault)
            self.assertEqual(errors, [])
            self.assertTrue(any(source.stem in warning for warning in warnings), warnings)

    def test_approved_third_party_background_is_not_a_company_reference_draft(self) -> None:
        doc = {
            "doc_id": "DOC-1234567890", "title": "技术资料", "tier": "T2",
            "module": "50_行业知识与洞察", "item_id": "src-ind", "source_sha256": "a" * 64,
            "role": "industry_background",
        }
        self.assertEqual(render_kb.doc_status(doc, [], {"T1", "T2"}), "有效")
        card = render_kb.source_card(doc, "有效", [])
        self.assertTrue(any("第三方整理资料" in line for line in card))
        self.assertTrue(any("T2 第三方行业背景资料" in line for line in card))
        rendered = render_kb.render_doc(doc, [], "有效", card, {}, {})
        self.assertIn('tier_label: "第三方行业背景资料"', rendered)
        self.assertIn('usage_scope: "industry_background_only"', rendered)
        self.assertIn('uses: ["agent"]', rendered)

    def test_doc_status_respects_tiers_argument(self) -> None:
        doc_t4 = {"tier": "T4", "role": "", "d_unapproved": False}
        self.assertEqual(render_kb.doc_status(doc_t4, [], {"T1", "T2", "T4"}), "有效")
        self.assertEqual(render_kb.doc_status(doc_t4, [], {"T1", "T2"}), "待审")

    def test_internal_d_approval_keeps_customer_review_on_source_card(self) -> None:
        doc = {"title": "送检报告", "tier": "T2", "item_id": "src-report",
               "decision": "D", "d_by": "pending_client", "d_unapproved": False}
        card = "\n".join(render_kb.source_card(doc, "待客户确认", []))
        self.assertIn("内部复核已通过。资料的可用范围仍待客户确认。", card)
        self.assertNotIn("客户同意保留", card)

    def test_t4_fallback_search_tag_and_light_formal_page_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "P-999_测试知识库"
            (vault / "05_数据与审核/70_构建状态").mkdir(parents=True)
            (vault / "05_数据与审核/70_构建状态/kb-config.json").write_text(
                json.dumps({"company": "测试科技", "deny_terms": ["SecretClientCo"], "own_domains": ["mytest.com"], "own_contacts": []}, ensure_ascii=False),
                encoding="utf-8",
            )
            # Create a T4 source doc and a curated formal page citing it + containing a hard price & deny term
            t4_path = vault / "02_源资料/10_净化原文/邮件要点/DOC-POINTS.md"
            t4_path.parent.mkdir(parents=True)
            t4_path.write_text(
                "---\ndoc_id: DOC-POINTS\ntitle: 邮件沟通要点\nlayer: 来源层\ntier: T4\nvisibility: internal\nuses: [agent]\nstatus: 有效\nmodule: 20_产品介绍\n---\n\n# 邮件沟通要点\n\n## 交期\n\n单次沟通提到特殊交期为 7 天。\n",
                encoding="utf-8",
            )
            cur_path = vault / "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md"
            cur_path.parent.mkdir(parents=True)
            cur_path.write_text(
                "---\ntitle: 产品总览\n---\n\n# 产品总览\n\n## 交期与报价\n\n特殊交期为 7 天（见 [[02_源资料/10_净化原文/邮件要点/DOC-POINTS#交期|DOC-POINTS]]），单价 USD 99，曾服务 SecretClientCo，联系 foo@otherclient.com。\n",
                encoding="utf-8",
            )
            kb_index.build(vault)

            # 1) kb_lookup fallback hit on T4 must carry non-citable tag
            res = kb_lookup.pack(vault, [], ["特殊交期"], None, False, False, brief=False)
            self.assertIn("单次沟通要点，不可直接引用", res["text"])

            # 2) light_mode guardrails catch T4 citation (warning) and hard terms/price/email (errors)
            errs, warns = light_mode._audit_light_guardrails(vault)
            self.assertTrue(any("DOC-POINTS(T4)" in w for w in warns), warns)
            self.assertTrue(any("price" in e for e in errs), errs)
            self.assertTrue(any("SecretClientCo" in e for e in errs), errs)
            self.assertTrue(any("foo@otherclient.com" in e for e in errs), errs)

    def test_task6_pending_review_mat_internal_webpage_and_collect(self) -> None:
        import hashlib
        import subprocess
        import governance_state
        from tests.test_review_tools import asset

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "package"
            out = root / "run"
            cfg = root / "kb-config.json"
            (pkg / "审计记录").mkdir(parents=True)
            (pkg / "D/产品").mkdir(parents=True)
            doc_file = pkg / "D/产品/宣传册.md"
            doc_file.write_text("# 产品参数\n\n304 不锈钢螺栓抗拉强度 700 MPa。\n\n# 促销说明\n\n限时促销买一送一，内部备注仅供参考。\n", encoding="utf-8")
            sha = hashlib.sha256(doc_file.read_bytes()).hexdigest()
            a_rec = asset("d1", "宣传册.md", "D", "product", path="D/产品/宣传册.md", source_relpath="产品/宣传册.md")
            a_rec["source_hash"] = sha
            a_rec["byte_size"] = doc_file.stat().st_size
            (pkg / "审计记录/package-manifest.json").write_text(json.dumps({"assets": [a_rec]}, ensure_ascii=False), encoding="utf-8")
            text_dir = root / "pre-text"
            text_dir.mkdir()
            (text_dir / "d1.json").write_text(json.dumps({
                "item_id": "d1", "status": "ok",
                "units": [
                    {"locator": "page 1", "text": "304 不锈钢螺栓抗拉强度 700 MPa。"},
                    {"locator": "page 2", "text": "限时促销买一送一，内部备注仅供参考。"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            cfg.write_text(json.dumps({
                "project_id": "P-960", "company": "测试科技", "own_terms": ["测试科技"],
                "d_keep": ["d1"], "express_mode": True, "sample_review": False, "build_stage": "sources_only",
            }, ensure_ascii=False), encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_pipeline.py"), "--package", str(pkg), "--text-dir", str(text_dir),
                 "--out", str(out), "--config", str(cfg)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
            build = out / "04_知识库构建"

            # 1) Express mode allows review --webpage-json and exports pending_review MAT with excerpts
            web_json = governance_state.export_internal_webpage_json(build)
            data = json.loads(web_json.read_text(encoding="utf-8"))
            self.assertTrue(data.get("generatedAt"))
            pending_issue = next((i for i in data["issues"] if i.get("rootKey") == "pending_review"), None)
            self.assertIsNotNone(pending_issue, [i.get("rootKey") for i in data["issues"]])
            self.assertIn("approve_doc", [c["value"] for c in pending_issue["choices"]])
            self.assertIn("drop_blocks", [c["value"] for c in pending_issue["choices"]])
            self.assertIn("限时促销", pending_issue["members"][0].get("detail", ""))

            # 2) customer-confirmation-webpage --mode internal renders standalone HTML cleanly
            html_out = root / "internal-review.html"
            build_web = Path(r"D:\CodexSkills\customer-confirmation-webpage\scripts\build_review_page.py")
            proc_html = subprocess.run(
                [sys.executable, str(build_web), "--mode", "internal", "--data", str(web_json), "--output", str(html_out)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc_html.returncode, 0, proc_html.stdout + "\n" + proc_html.stderr)
            html_txt = html_out.read_text(encoding="utf-8")
            self.assertIn(data["generatedAt"], html_txt)
            self.assertIn("pending_review", html_txt)

            # 3) collect drop_blocks decision writes drop_blocks + approve_docs -> rerun makes doc 有效 & drops risky block
            dec_payload = {
                "schema": "governance-decisions.v1",
                "projectId": "P-960",
                "decisions": [{
                    "id": pending_issue["id"],
                    "decision": "drop_blocks",
                    "targetStatus": "closed",
                    "decisionLabel": "删掉可疑段后批准",
                }],
            }
            res_col = governance_state.collect(build, dec_payload)
            self.assertIn(pending_issue["id"], res_col["applied"])
            rev_dec = json.loads((build / "review-decisions.json").read_text(encoding="utf-8"))
            self.assertTrue(rev_dec.get("approve_docs"))
            self.assertTrue(rev_dec.get("drop_blocks"))

            proc2 = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_pipeline.py"), "--from", "guard", "--package", str(pkg),
                 "--text-dir", str(text_dir), "--out", str(out), "--config", str(cfg)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc2.returncode, 0, proc2.stdout + "\n" + proc2.stderr)
            statuses = json.loads((build / "statuses.json").read_text(encoding="utf-8"))
            self.assertEqual(list(statuses.values()), ["有效"])
            clean_md = next((out / "03_净化md").rglob("*.md")).read_text(encoding="utf-8")
            self.assertIn("700 MPa", clean_md)
            self.assertNotIn("限时促销", clean_md)

    def test_task2_light_guardrails_block_verify_and_publish(self) -> None:
        import hashlib
        import subprocess
        from tests.test_review_tools import asset

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "package"
            out = root / "run"
            vault = root / "vault"
            cfg = root / "kb-config.json"
            (pkg / "审计记录").mkdir(parents=True)
            (pkg / "A/产品").mkdir(parents=True)
            f = pkg / "A/产品/简介.txt"
            f.write_text("测试科技专注于工业自动化设备制造。", encoding="utf-8")
            a_rec = asset("a1", "简介.txt", "A", "product", path="A/产品/简介.txt", source_relpath="产品/简介.txt")
            a_rec["source_hash"] = hashlib.sha256(f.read_bytes()).hexdigest()
            a_rec["byte_size"] = f.stat().st_size
            (pkg / "审计记录/package-manifest.json").write_text(json.dumps({"assets": [a_rec]}, ensure_ascii=False), encoding="utf-8")
            cfg.write_text(json.dumps({
                "project_id": "P-961", "company": "测试科技", "own_terms": ["测试科技"],
                "curation": {"mode": "light"}, "sample_review": False, "build_stage": "sources_only",
            }, ensure_ascii=False), encoding="utf-8")

            # Prepare a light vault containing a formal page with a non-own mobile phone number
            formal = vault / "03_正式知识/10_客户知识/10_公司概述/公司-速查卡.md"
            formal.parent.mkdir(parents=True)
            (vault / "01_工作台").mkdir(parents=True)
            formal.write_text("---\ntitle: 公司速查卡\n---\n\n# 公司速查卡\n\n## 联系方式\n\n联系人手机：13510114259。\n", encoding="utf-8")
            (vault / "05_数据与审核/70_构建状态").mkdir(parents=True)
            (vault / "05_数据与审核/70_构建状态/kb-config.json").write_text(cfg.read_text(encoding="utf-8"), encoding="utf-8")

            proc_pipe = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_pipeline.py"), "--package", str(pkg), "--out", str(out), "--config", str(cfg)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc_pipe.returncode, 0, proc_pipe.stdout + "\n" + proc_pipe.stderr)

            # 1) Even after run_pipeline passes without --vault, publish_vault.py must independently hard-block 13510114259
            proc_p = subprocess.run(
                [sys.executable, str(SCRIPTS / "publish_vault.py"), "--out", str(out), "--vault", str(vault), "--sources-only"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(proc_p.returncode, 0, proc_p.stdout + "\n" + proc_p.stderr)
            self.assertIn("13510114259", proc_p.stdout + proc_p.stderr)

            # 2) verify_kb.py --vault must also independently fail with hard phone error
            proc_v = subprocess.run(
                [sys.executable, str(SCRIPTS / "verify_kb.py"), "--package", str(pkg),
                 "--text-dir", str(out / "04_知识库构建/package-text"), "--out", str(out),
                 "--config", str(cfg), "--vault", str(vault)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(proc_v.returncode, 0, proc_v.stdout + "\n" + proc_v.stderr)
            self.assertIn("13510114259", proc_v.stdout + proc_v.stderr)

    def test_task3_pending_review_excerpt_includes_guard_brand_terms(self) -> None:
        import governance_state

        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp) / "04_知识库构建"
            build.mkdir(parents=True)
            (build / "kb-config.json").write_text(json.dumps({"project_id": "P-963", "company": "测试科技"}), encoding="utf-8")
            (build / "guard-terms.json").write_text(json.dumps({"hard": [], "soft": ["CompetitorBrandX"]}), encoding="utf-8")
            (build / "docs.jsonl").write_text(
                json.dumps({"doc_id": "DOC-1111111111", "item_id": "d1", "title": "对比页", "d_unapproved": True}) + "\n",
                encoding="utf-8",
            )
            (build / "blocks.jsonl").write_text(
                json.dumps({"doc_id": "DOC-1111111111", "block_id": "abcd1234", "status": "kept",
                            "text": "本机型兼容 CompetitorBrandX 支架结构。", "flags": []}) + "\n",
                encoding="utf-8",
            )
            (build / "governance.json").write_text(json.dumps({
                "ANM": [], "CUS": [],
                "MAT": [{
                    "id": "MAT-001", "key": "pending_review", "row": ["已入库待审的资料", "1 份", "待知识库专员判断", "知识库专员"],
                    "total": 1, "members": [{"key": "m1", "text": "对比页（`DOC-1111111111`，资料编号 `d1`，[D类待审]）", "status": "open"}],
                }],
            }, ensure_ascii=False), encoding="utf-8")
            (build / "governance-state.json").write_text(json.dumps({
                "items": {"MAT-001": {"status": "action_needed", "ledger": "MAT", "members": {"m1": {"text": "对比页（`DOC-1111111111`，资料编号 `d1`，[D类待审]）", "status": "open"}}}},
                "extra_cus": [], "disputed_values": [], "cus_batches": {}, "history": [],
            }, ensure_ascii=False), encoding="utf-8")

            web_json = governance_state.export_internal_webpage_json(build)
            data = json.loads(web_json.read_text(encoding="utf-8"))
            issue = next(i for i in data["issues"] if i["rootKey"] == "pending_review")
            detail = issue["members"][0].get("detail", "")
            self.assertIn("CompetitorBrandX", detail)
            self.assertIn("可疑段原文", detail)


    def test_watch_pattern_skips_lower_upper_limit_wording(self) -> None:
        hits = lambda text: [m.group(0) for m in kb_common.D_WATCH_PATTERN.finditer(text)]
        self.assertEqual(hits("流量值高于上限或者低于下限时，对应的NPN闭合"), [])
        self.assertEqual(hits("超过极限时立即停机"), [])
        self.assertEqual(hits("本周限时特价"), ["限时", "特价"])

    def test_webpage_member_keeps_trailing_hit_note_in_label(self) -> None:
        import governance_state
        member = governance_state.format_webpage_member("宣传册（`DOC-1111111111`，资料编号 `d1`，[D类待审]；命中：`abc`:可疑词：备注）")
        self.assertIn("命中：`abc`:可疑词：备注", member["label"])
        self.assertEqual(member["detail"], "")
        self.assertEqual(governance_state.format_webpage_member("官网页：第 3 页缺图"), {"label": "官网页", "detail": "第 3 页缺图"})

    def test_pending_review_mat_leaves_client_questions_and_passed_t3_out(self) -> None:
        import governance
        docs = {
            "DOC-A": {"doc_id": "DOC-A", "item_id": "a", "title": "等客户", "tier": "T2", "d_unapproved": True,
                      "d_by": "pending_client", "folder": "x", "file_name": "a.md"},
            "DOC-B": {"doc_id": "DOC-B", "item_id": "b", "title": "内部命中", "tier": "T2", "d_unapproved": True,
                      "d_by": "internal", "folder": "x", "file_name": "b.md"},
            "DOC-C": {"doc_id": "DOC-C", "item_id": "c", "title": "产品表", "tier": "T3", "folder": "x", "file_name": "c.md"},
        }
        blocks = [{"doc_id": "DOC-B", "block_id": "b1", "status": "kept", "text": "限时特价", "flags": [],
                   "locator": "p1", "kind": "para", "group": "g"}]

        def mat_ledger(t3_passed: bool) -> str:
            with tempfile.TemporaryDirectory() as tmp:
                governance.build("P-000", Path(tmp), {}, docs, blocks, [], {}, [], {}, (t3_passed, ""),
                                 {"cells_total": 1, "cells_decided": 1}, {"T1", "T2"})
                return next(Path(tmp).rglob("01_源资料处理台账.md")).read_text(encoding="utf-8")

        ledger = mat_ledger(False)
        self.assertNotIn("DOC-A", ledger)
        self.assertIn("内部命中（`DOC-B`", ledger)
        self.assertIn("产品表（`DOC-C`，资料编号 `c`，[T3产品表]", ledger)
        self.assertNotIn("DOC-C", mat_ledger(True))
    def test_collect_refuses_internal_approval_of_client_question(self) -> None:
        import governance_state

        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp) / "04_知识库构建"
            build.mkdir(parents=True)
            text = "样册（`DOC-2222222222`，资料编号 `d2`，[D类待审]；命中：`abcd1234`:可疑词：备注）"
            (build / "kb-config.json").write_text(json.dumps({"project_id": "P-964"}), encoding="utf-8")
            (build / "routes.json").write_text(json.dumps({"d2": {"decision": "D", "route": "kb", "reason": "awaiting_client"}}), encoding="utf-8")
            (build / "governance.json").write_text(json.dumps({"ANM": [], "CUS": [], "MAT": [{
                "id": "MAT-001", "key": "pending_review", "row": ["已入库待审的资料", "1 份", "待知识库专员判断", "知识库专员"],
                "total": 1, "updated": "2026-12-31", "details": [f"- {text}"], "members": [{"key": "m1", "text": text, "status": "open"}]}]}, ensure_ascii=False), encoding="utf-8")
            (build / "governance-state.json").write_text(json.dumps({
                "items": {"MAT-001": {"status": "action_needed", "ledger": "MAT", "members": {"m1": {"text": text, "status": "open"}}}},
                "extra_cus": [], "disputed_values": [], "cus_batches": {}, "history": [],
            }, ensure_ascii=False), encoding="utf-8")
            report = governance_state.collect(build, [{"id": "MAT-001", "action": "approve_doc"}])
            self.assertTrue(any("等客户确认" in p for p in report.get("problems", [])), report)
            self.assertFalse((build / "review-decisions.json").is_file())


    def test_share_paths_are_recorded_as_unc(self) -> None:
        from unittest import mock
        import claim_id
        import progress_card
        with mock.patch.dict(os.environ, {"EKB_DRIVE_MAPPINGS": json.dumps({"Q:": r"\\srv\share"})}), \
                tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(kb_common.shared_unc(r"Q:\原始资料\甲"), r"\\srv\share\原始资料\甲")
            self.assertEqual(kb_common.shared_unc(r"Q:\a；Q:\b"), r"\\srv\share\a；\\srv\share\b")
            self.assertEqual(kb_common.shared_unc(r"\\srv\share\x"), r"\\srv\share\x")
            self.assertEqual(kb_common.shared_unc(""), "")
            local = str(Path(tmp) / "run")
            self.assertEqual(kb_common.shared_unc(local), local)
            card = progress_card.write_card(Path(tmp) / "进度", "P-001", {"raw_dir": r"Q:\原始资料\甲", "run": local})
            data = json.loads(card.read_text(encoding="utf-8"))
            self.assertEqual(data["raw_dir"], r"\\srv\share\原始资料\甲")
            self.assertEqual(data["run"], local)
            path = claim_id.write_card(Path(tmp), "P-001", company="甲", raw_dirs=[r"Q:\原始资料\甲"], progress_root=r"Q:\_进度\一组")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["raw_dirs"], [r"\\srv\share\原始资料\甲"])
            self.assertEqual(data["progress_root"], r"\\srv\share\_进度\一组")

if __name__ == "__main__":
    unittest.main()
