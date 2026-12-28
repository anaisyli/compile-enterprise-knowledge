import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_article  # noqa: E402
import kb_index  # noqa: E402
import kb_lookup  # noqa: E402
import kb_status  # noqa: E402


def _write_md(vault: Path, rel: str, fm: dict[str, str], body: str) -> Path:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "\n".join(["---", *(f"{k}: {v}" for k, v in fm.items()), "---", ""])
    path.write_text(header + body, encoding="utf-8")
    return path


class TestAdr0005Acceptance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_and_02_p004_conditional_width_override(self) -> None:
        vault = self.root / "P-004_mock"
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/金属雕花板规格.md",
            {
                "doc_id": '"DOC-P004-SPEC"',
                "title": '"金属雕花板规格"',
                "visibility": '"public"',
                "uses": '["article", "website"]',
                "status": '"有效"',
                "module": '"20_产品介绍"',
                "source_sha256": '"hash-p004-1"',
            },
            """# 金属雕花板规格

## 第 1 页

| 产品 | 厚度 | 有效覆盖宽度 |
| --- | --- | --- |
| 金属雕花板 | 10 mm | 383 mm |
| 金属雕花板 | 16 mm | 383 mm |
| 金属雕花板 | 30 mm | 383 mm |
""",
        )
        notes = vault / kb_index.CLIENT_NOTES
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(
            json.dumps({
                "id": "P-004-CUS-038.1",
                "question": "英文画册把 10 mm 板的截面宽标成 45 cm，规格页又写有效宽 383 mm。10 mm 板的有效覆盖宽度是多少？",
                "answer": "处理意见：有效覆盖宽度是 450 mm\n10 mm 板请按 450 mm 有效覆盖宽度表述。\n补充说明：10mm厚度的金属雕花板的有效宽度是450mm，其他的厚度，比如16mm，30mm 对外宣传统一是383mm",
                "from": "客户确认网页 JSON",
                "at": "2026-12-07T10:17:11",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        kb_index.build(vault)

        questions = [
            {"question_id": "Q1", "question": "10 mm 金属雕花板的有效覆盖宽度是多少？", "subject": "金属雕花板", "conditions": "10 mm"},
            {"question_id": "Q2", "question": "16 mm 金属雕花板的有效覆盖宽度是多少？", "subject": "金属雕花板", "conditions": "16 mm"},
        ]
        res = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=questions, source_evidence=True)

        q1_facts = [f for f in res["facts"] if f.get("question_id") == "Q1"]
        q2_facts = [f for f in res["facts"] if f.get("question_id") == "Q2"]

        # Q1 (10mm): 450 mm is citable; old 383 mm row is blocked and gets NO K-ID.
        self.assertTrue(any("450" in f["text"] and f["evidence_type"] == "client_confirmation" for f in q1_facts))
        self.assertFalse(any(f["evidence_type"] == "customer_source" and "383" in f["text"] for f in q1_facts))
        self.assertTrue(any(r["question_id"] == "Q1" and "383" in r["exact_text"] for r in res["audit_rejected"]))

        # Q2 (16mm): 383 mm MUST remain citable.
        self.assertTrue(any("16 mm" in f["text"] and "383 mm" in f["text"] for f in q2_facts))

    def test_03_and_04_p006_c203_and_external_boundary(self) -> None:
        vault = self.root / "P-006_mock"
        _write_md(
            vault,
            "02_源资料/10_净化原文/产品画册/齿轮画册.md",
            {
                "doc_id": '"DOC-P006-GEAR"',
                "title": '"齿轮画册"',
                "visibility": '"public"',
                "uses": '["article"]',
                "status": '"有效"',
                "module": '"20_产品介绍"',
            },
            """# 齿轮画册

## 第 2 页

| Model | Teeth | Material |
| --- | --- | --- |
| C203 | 16T | Steel |
| C204 | 20T | Brass |
""",
        )
        _write_md(
            vault,
            "03_正式知识/20_外部公共知识/外部-ISO齿轮精度标准.md",
            {
                "doc_id": '"DOC-EXT-ISO"',
                "title": '"外部-ISO齿轮精度标准"',
                "visibility": '"public"',
                "uses": '["article"]',
                "status": '"有效"',
                "module": '"50_行业知识与洞察"',
            },
            "# 外部-ISO齿轮精度标准\n\n## 标准说明\n\nISO 1328 定义了圆柱齿轮的精度等级。\n",
        )
        notes = vault / kb_index.CLIENT_NOTES
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(
            json.dumps({
                "id": "P-006-CUS-006.1",
                "question": "C203 产品名称标 16 T，Size 栏标 18T。请确认实际齿数。",
                "answer": "处理意见：采用 18 齿\n以 Size 栏的 18T 为准",
                "from": "客户确认网页 JSON",
                "at": "2026-12-02T10:14:28",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        kb_index.build(vault)

        questions = [
            {"question_id": "Q1", "question": "C203 齿轮的实际齿数是多少？", "subject": "C203"},
            {"question_id": "Q2", "question": "ISO 1328 齿轮精度标准是什么？", "subject": "齿轮精度"},
        ]
        res = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=questions, source_evidence=True)
        q1_facts = [f for f in res["facts"] if f.get("question_id") == "Q1"]
        self.assertTrue(any("18T" in f["text"] and "P-006-CUS-006.1" in f["text"] for f in q1_facts))
        # C203 old 16T blocked; C204 never mixed in.
        self.assertFalse(any("16T" in f["text"] and f["evidence_type"] == "customer_source" for f in q1_facts))
        self.assertFalse(any("C204" in f["text"] for f in q1_facts))

        # External standard cannot support a client certification claim without warning.
        q2_facts = [f for f in res["facts"] if f.get("question_id") == "Q2"]
        self.assertTrue(q2_facts)
        fact_index = {f["id"]: f for f in res["facts"]}
        article = "Our gears are certified to ISO 1328."
        cit = check_article.check_citations(article, [(article, [q2_facts[0]["id"]])], fact_index, [], ["Qixingyuan"])
        self.assertTrue(cit["rows"][0]["warnings"])

    def test_05_06_07_08_models_missing_and_ocr_warning(self) -> None:
        vault = self.root / "P-002_mock"
        _write_md(
            vault,
            "02_源资料/10_净化原文/产品画册/阀门样册.md",
            {
                "doc_id": '"DOC-VALVE"',
                "title": '"阀门样册"',
                "visibility": '"public"',
                "uses": '["article"]',
                "status": '"有效"',
                "module": '"20_产品介绍"',
            },
            """# 阀门样册

## 第 5 页

### 安装与参数

| Model | Size | Pressure |
| --- | --- | --- |
| YFD71F | DN50-DN300 | PN16 |
| YFD72F | DN50-DN200 | PN10 |

注：安装前需保持阀板处于微开状态。

## 第 6 页

### ⚠ Reducto 图表描述（待核对）

YFD71F 扭矩曲线最高值 420 Nm ⚠。
""",
        )
        kb_index.build(vault)
        questions = [
            {"question_id": "Q1", "question": "YFD71F 的尺寸、压力与安装要求", "subject": "YFD71F"},
            {"question_id": "Q2", "question": "NO-SUCH-999 的参数", "subject": "NO-SUCH-999"},
        ]
        res = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=questions, source_evidence=True)
        q1_facts = [f for f in res["facts"] if f.get("question_id") == "Q1"]
        q2_facts = [f for f in res["facts"] if f.get("question_id") == "Q2"]

        # Exact YFD71F returned with table headers, footnote, page; YFD72F excluded.
        self.assertTrue(any("YFD71F" in f["text"] and f["location"]["page"] == "第 5 页" for f in q1_facts))
        self.assertFalse(any("YFD72F" in f["text"] for f in q1_facts))
        # Non-existent model strictly returns empty (not borrowed from YFD71F).
        self.assertEqual(q2_facts, [])
        self.assertIn("未找到", res["text"])

        # OCR warning preserved and triggers manual review checklist in check_article.
        ocr_fact = next(f for f in q1_facts if f["risky"])
        fact_index = {f["id"]: f for f in res["facts"]}
        cit = check_article.check_citations("YFD71F max torque is 420 Nm.", [("YFD71F max torque is 420 Nm.", [ocr_fact["id"]])], fact_index, ["YFD"], [])
        self.assertTrue(cit["rows"][0]["has_risky_citation"])
        trace = check_article.trace_report(cit, "Test", vault=vault)
        self.assertIn("发版前需人工对照原件确认", trace)
        self.assertIn(ocr_fact["evidence_id"], trace)

    def test_09_10_11_cross_vault_isolation_model_selection_and_versioning(self) -> None:
        va = self.root / "vault_A"
        vb = self.root / "vault_B"
        doc_a = _write_md(va, "02_源资料/10_净化原文/样本A.md",
                          {"doc_id": '"DOC-A"', "title": '"样本A"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
                          "# 样本A\n\n## 第 1 页\n\nSKU-888 功率 100W。\n")
        _write_md(vb, "02_源资料/10_净化原文/样本B.md",
                  {"doc_id": '"DOC-B"', "title": '"样本B"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
                  "# 样本B\n\n## 第 1 页\n\nSKU-888 功率 999W。\n")
        kb_index.build(va)
        kb_index.build(vb)

        q = [{"question_id": "Q1", "question": "SKU-888 功率", "subject": "SKU-888"}]
        res_a = kb_lookup.pack(va, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        self.assertTrue(any("100W" in f["text"] for f in res_a["facts"]))
        self.assertFalse(any("999W" in f["text"] for f in res_a["facts"]))

        # Model selection verification: forged evidence_id MUST be rejected.
        valid_id = res_a["facts"][0]["evidence_id"]
        sel_res = kb_lookup.pack(
            va, [], [], None, False, True, brief=False, questions=q, source_evidence=True,
            selections={"Q1": {"question_id": "Q1", "evidence_ids": [valid_id, "EVR-FORGED-999"], "status": "supported"}},
        )
        self.assertEqual(len(sel_res["facts"]), 1)
        self.assertEqual(sel_res["facts"][0]["evidence_id"], valid_id)
        self.assertEqual(len(sel_res["rejected_selections"]), 1)
        self.assertEqual(sel_res["rejected_selections"][0]["evidence_id"], "EVR-FORGED-999")

        # Source update produces new version hash; old pack JSON still traces old version.
        old_ver = res_a["facts"][0]["source_version"]
        doc_a.write_text(doc_a.read_text(encoding="utf-8").replace("100W", "120W"), encoding="utf-8")
        kb_index.build(va)
        res_a2 = kb_lookup.pack(va, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        self.assertNotEqual(old_ver, res_a2["facts"][0]["source_version"])
        self.assertTrue(any("120W" in f["text"] for f in res_a2["facts"]))

    def test_12_and_13_legacy_fallback_invalid_status_and_zero_facts_rate(self) -> None:
        vault = self.root / "legacy_vault"
        _write_md(
            vault,
            "03_正式知识/10_客户知识/10_公司概述/公司-速查卡.md",
            {"doc_id": '"DOC-BRIEF"', "title": '"公司-速查卡"', "status": '"有效"'},
            "# 公司-速查卡\n\n## 简介\n\n我们专注工业制造。\n",
        )
        # Missing index when source_evidence=True reports clear problem and falls back safely.
        q = [{"question_id": "Q1", "question": "公司简介", "subject": "公司"}]
        res = kb_lookup.pack(vault, [], [], None, False, True, brief=True, questions=q, source_evidence=True)
        self.assertTrue(any("源资料索引不可用" in p for p in res["problems"]))
        self.assertTrue(any("专注工业制造" in f["text"] for f in res["facts"]))

        # Invalid status cited -> check_citations marks as FAILED (ok=False).
        bad_index = {"K1": {"id": "K1", "text": "旧参数 383 mm", "layer": "原文", "page": "规格", "section": "第 1 页", "status": "已替代"}}
        cit_bad = check_article.check_citations("宽度为 383 mm。", [("宽度为 383 mm。", ["K1"])], bad_index, [], [])
        self.assertFalse(cit_bad["rows"][0]["ok"])
        self.assertEqual(cit_bad["failed_rows"], 1)

        # 0/0 hard facts -> never shows "100%", and kb_status skips it in avg_fact_rate.
        cit_zero = check_article.check_citations("This guide introduces general concepts.", [], {}, [], [])
        self.assertEqual(cit_zero["total_facts"], 0)
        self.assertEqual(cit_zero["coverage_rate"], "未识别到可统计硬事实")

        ledger = vault / "04_文章任务/00_文章台账.md"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(
            "\n".join([
                "# 文章写作台账",
                "",
                "| 任务编号 | 日期 | 标题 | 写作 Skill | 状态 | 引用覆盖率 | 记录目录 |",
                "| --- | --- | --- | --- | --- | --- | --- |",
                "| 2026-12-18-A | 2026-12-18 | 无硬事实稿 | skill | 已核对 | 硬事实 0/0（未识别到可统计硬事实）；正文 50/100词（50%） | - |",
                "| 2026-12-18-B | 2026-12-18 | 旧0/0稿 | skill | 已核对 | 硬事实 0/0（100%）；正文 40/100词（40%） | - |",
                "| 2026-12-18-C | 2026-12-18 | 正常稿 | skill | 已核对 | 硬事实 8/10（80%）；正文 60/100词（60%） | - |",
            ]),
            encoding="utf-8",
        )
        stats = kb_status.gather_articles(vault, "2026-12")
        self.assertEqual(stats["avg_fact_rate"], 80.0)

    def test_14_unresolved_client_note_blocked_from_k_id(self) -> None:
        vault = self.root / "P-006_unresolved"
        notes = vault / kb_index.CLIENT_NOTES
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(
            json.dumps({
                "id": "P-006-CUS-015.1",
                "question": "请确认该配件材质名称是 PEEK 还是 PVDF？",
                "answer": "稍后确认，待核对原图、图纸或产品主档",
                "from": "客户确认网页 JSON",
                "at": "2026-12-02T10:14:28",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        kb_index.build(vault)
        q = [{"question_id": "Q1", "question": "该配件材质名称是 PEEK 还是 PVDF？", "subject": "材质"}]
        res = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        # Must NOT receive any K-ID; must be recorded in audit_rejected.
        self.assertEqual(res["facts"], [])
        self.assertTrue(any("P-006-CUS-015.1" in r["exact_text"] for r in res["audit_rejected"]))

    def test_15_unconfirmed_hyphen_model_alias_blocked_until_confirmed(self) -> None:
        vault = self.root / "alias_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/产品画册/规格书.md",
            {"doc_id": '"DOC-AB"', "title": '"规格书"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
            "# 规格书\n\n## 第 1 页\n\n| Model | Power |\n| --- | --- |\n| AB-123 | 50W |\n",
        )
        kb_index.build(vault)
        q = [{"question_id": "Q1", "question": "AB123 功率是多少？", "subject": "AB123"}]

        # Without explicit confirmed_model_aliases: AB-123 must NOT receive a K-ID for query AB123.
        res_unconfirmed = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        self.assertEqual(res_unconfirmed["facts"], [])
        self.assertTrue(any("unconfirmed_model_alias" in ",".join(r.get("codes") or []) for r in res_unconfirmed["audit_rejected"]))

        # Once explicitly confirmed in kb-config.json: AB123 -> AB-123 becomes citable.
        cfg_path = vault / "05_数据与审核/70_构建状态/kb-config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps({"confirmed_model_aliases": {"AB123": ["AB-123"]}}, ensure_ascii=False), encoding="utf-8")
        res_confirmed = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        self.assertTrue(any("AB-123" in f["text"] and "50W" in f["text"] for f in res_confirmed["facts"]))

    def test_16_stale_pack_version_detected_against_updated_index(self) -> None:
        vault = self.root / "ver_vault"
        doc = _write_md(
            vault,
            "02_源资料/10_净化原文/规格.md",
            {"doc_id": '"DOC-V1"', "title": '"规格"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
            "# 规格\n\n## 第 1 页\n\nSKU-777 额定压力 10 bar。\n",
        )
        kb_index.build(vault)
        q = [{"question_id": "Q1", "question": "SKU-777 额定压力", "subject": "SKU-777"}]
        pack_old = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        fact_index = {f["id"]: f for f in pack_old["facts"]}

        # Before update: current version still valid.
        cit_fresh = check_article.check_citations("SKU-777 rated at 10 bar.", [("SKU-777 rated at 10 bar.", ["K1"])], fact_index, ["SKU"], [], vault=vault)
        self.assertEqual(cit_fresh["rows"][0]["version_status"], "当前版本仍有效")

        # An edited source invalidates the old pack even before the index is rebuilt.
        doc.write_text(doc.read_text(encoding="utf-8").replace("10 bar", "16 bar"), encoding="utf-8")
        cit_unindexed = check_article.check_citations(
            "SKU-777 rated at 10 bar.", [("SKU-777 rated at 10 bar.", ["K1"])],
            fact_index, ["SKU"], [], vault=vault,
        )
        self.assertFalse(cit_unindexed["rows"][0]["ok"])
        self.assertEqual(cit_unindexed["failed_rows"], 1)

        # Re-indexing also detects that the old evidence ID no longer exists.
        kb_index.build(vault)
        cit_stale = check_article.check_citations("SKU-777 rated at 10 bar.", [("SKU-777 rated at 10 bar.", ["K1"])], fact_index, ["SKU"], [], vault=vault)
        self.assertIn("旧版本追溯成功", cit_stale["rows"][0]["version_status"])
        self.assertTrue(any("已更新" in w for w in cit_stale["rows"][0]["warnings"]))
        self.assertFalse(cit_stale["rows"][0]["ok"])
        self.assertEqual(cit_stale["failed_rows"], 1)
        self.assertEqual(cit_stale["verified_facts"], 0)

    def test_18_internal_product_table_is_not_citable_for_articles(self) -> None:
        vault = self.root / "internal_t3_vault"
        _write_md(
            vault,
            "03_正式知识/10_客户知识/20_产品介绍/产品表汇总.md",
            {
                "doc_id": '"DOC-T3"',
                "title": '"内部产品表"',
                "tier": '"T3"',
                "visibility": '"internal"',
                "uses": '["crm", "agent"]',
                "status": '"有效"',
                "module": '"20_产品介绍"',
            },
            "# 内部产品表\n\n## SKU 明细\n\n| 型号 | 客户内部成本 |\n| --- | --- |\n| SKU-777 | 99 元 |\n",
        )
        kb_index.build(vault)
        question = [{"question_id": "Q1", "question": "SKU-777 客户内部成本是多少？", "subject": "SKU-777"}]

        result = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=question, source_evidence=True)

        self.assertFalse(any("99 元" in fact["text"] for fact in result["facts"]))
        self.assertTrue(any("uses:no_article" in ",".join(item["codes"]) for item in result["audit_rejected"]))

    def test_19_missing_usage_or_visibility_metadata_is_not_citable(self) -> None:
        for metadata in (
            {"visibility": '"public"', "status": '"有效"'},
            {"uses": '["article"]', "status": '"有效"'},
        ):
            with self.subTest(metadata=metadata):
                vault = self.root / f"missing_meta_{len(list(self.root.iterdir()))}"
                fields = {"doc_id": '"DOC-META"', "title": '"资料"', "module": '"20_产品介绍"', **metadata}
                _write_md(
                    vault,
                    "02_源资料/10_净化原文/资料.md",
                    fields,
                    "# 资料\n\n## 第 1 页\n\nSKU-999 额定压力 10 bar。\n",
                )
                kb_index.build(vault)
                question = [{"question_id": "Q1", "question": "SKU-999 额定压力", "subject": "SKU-999"}]
                result = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=question, source_evidence=True)
                self.assertEqual(result["facts"], [])

    def test_20_live_status_change_invalidates_old_citation(self) -> None:
        vault = self.root / "status_vault"
        doc = _write_md(
            vault,
            "02_源资料/10_净化原文/规格.md",
            {"doc_id": '"DOC-STATUS"', "title": '"规格"', "visibility": '"public"',
             "uses": '["article"]', "status": '"有效"'},
            "# 规格\n\n## 第 1 页\n\nSKU-777 额定压力 10 bar。\n",
        )
        kb_index.build(vault)
        question = [{"question_id": "Q1", "question": "SKU-777 额定压力", "subject": "SKU-777"}]
        old_pack = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=question, source_evidence=True)
        fact_index = {fact["id"]: fact for fact in old_pack["facts"]}

        doc.write_text(doc.read_text(encoding="utf-8").replace('status: "有效"', 'status: "待审"'), encoding="utf-8")
        kb_index.build(vault)
        result = check_article.check_citations(
            "SKU-777 rated at 10 bar.", [("SKU-777 rated at 10 bar.", ["K1"])],
            fact_index, ["SKU"], [], vault=vault,
        )

        self.assertFalse(result["rows"][0]["ok"])
        self.assertEqual(result["failed_rows"], 1)

    def test_17_standards_and_ratings_not_misclassified_as_models(self) -> None:
        extracted = kb_index.extract_models("本产品符合 ISO 1328、API 609、GB/T 12238，口径 DN50，压力 PN16，材质 SUS316，防护 IP65，型号 YFD71F。")
        self.assertEqual(extracted, ["YFD71F"])

    def test_18_bilingual_query_expansion_hits_english_source_from_chinese(self) -> None:
        vault = self.root / "bilingual_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/Custom-Peptide-Synthesis.md",
            {"doc_id": '"DOC-EN-CUSTOM"', "title": '"Custom Peptide Synthesis"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
            "# Custom Peptide Synthesis\n\n## Inquiry & Quote\n\nWe provide custom peptide synthesis and OEM service. Submit an inquiry or RFQ to receive a quote and lead time.\n",
        )
        kb_index.build(vault)
        q = [{"question_id": "Q1", "question": "定制询价流程是什么？", "subject": "定制服务"}]
        res = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        self.assertTrue(any(f["doc_id"] == "DOC-EN-CUSTOM" and "custom peptide synthesis" in f["text"].lower() for f in res["facts"]))

    def test_19_optional_vector_recall_rrf_and_hard_filtering(self) -> None:
        import kb_evidence
        import kb_vectors

        vault = self.root / "vec_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/Cold-Chain.md",
            {"doc_id": '"DOC-VEC-OK"', "title": '"Cold Chain Logistics"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
            "# Cold Chain Logistics\n\n## Handling\n\nLyophilized vials are dispatched in insulated dry-ice cartons to maintain stability.\n\n| Temp | Days |\n| --- | --- |\n| -20C | 30 |\n",
        )
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/Pending-Note.md",
            {"doc_id": '"DOC-VEC-PENDING"', "title": '"Draft Handling"', "visibility": '"public"', "uses": '["article"]', "status": '"待客户确认"'},
            "# Draft Handling\n\n## Handling\n\nUnconfirmed cold chain promise with dry-ice cartons.\n",
        )
        kb_index.build(vault)

        # Deterministic mock multilingual embedder: maps both Chinese "低温冷链运输" and English "dry-ice cartons" to same direction.
        def fake_embed(texts: list[str]) -> list[list[float]]:
            vecs = []
            for t in texts:
                low = t.casefold()
                if "低温冷链" in t or "dry-ice" in low or "cold chain" in low:
                    vecs.append([1.0, 0.0, 0.0])
                else:
                    vecs.append([0.0, 1.0, 0.0])
            return vecs

        b1 = kb_vectors.build_vectors(vault, embed_fn=fake_embed, model_name="mock-multi-v1")
        # Only prose (`section`) is embedded, not table_row.
        self.assertEqual(b1["total_vectors"], 2)
        self.assertEqual(b1["embedded"], 2)

        # Second build reuses unchanged vectors without re-embedding.
        b2 = kb_vectors.build_vectors(vault, embed_fn=fake_embed, model_name="mock-multi-v1")
        self.assertEqual(b2["reused"], 2)
        self.assertEqual(b2["embedded"], 0)

        # Query has zero lexical overlap with English "dry-ice cartons", yet vector recall finds DOC-VEC-OK
        # while hard-filtering DOC-VEC-PENDING out of citable results.
        q = [{"question_id": "Q1", "question": "低温冷链如何保障稳定性？", "subject": ""}]
        res = kb_evidence.retrieve_for_questions(vault, q, embed_fn=fake_embed)
        citable_docs = [ev["doc_id"] for ev in res["questions"][0]["citable"]]
        self.assertIn("DOC-VEC-OK", citable_docs)
        self.assertNotIn("DOC-VEC-PENDING", citable_docs)

    def test_20_vault_bilingual_dictionary_and_source_quota(self) -> None:
        vault = self.root / "vault_dict"
        # Curated overview table supplies vault-specific bilingual pair: "超低温系列" <-> "CryoUltra Series"
        _write_md(
            vault,
            "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md",
            {"doc_id": '"KNOW-OV"', "title": '"产品总览"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
            "# 产品总览\n\n## 分类\n\n| 中文类别 | 官网分类 |\n| --- | --- |\n| 超低温系列 | CryoUltra Series |\n",
        )
        # Several curated pages that might otherwise crowd out source evidence
        for i in range(6):
            _write_md(
                vault,
                f"03_正式知识/10_客户知识/20_产品介绍/专题-{i}.md",
                {"doc_id": f'"KNOW-T{i}"', "title": f'"超低温系列说明{i}"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
                f"# 超低温系列说明{i}\n\n## 概述\n\n超低温系列应用说明 {i}。\n",
            )
        # Pure English source page using "CryoUltra Series" (not in global B2B dictionary!)
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/CryoUltra.md",
            {"doc_id": '"DOC-CRYO-EN"', "title": '"CryoUltra Series"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
            "# CryoUltra Series\n\n## Overview\n\nCryoUltra Series supports -196C cryogenic operation.\n",
        )
        kb_index.build(vault)
        q = [{"question_id": "Q1", "question": "超低温系列支持什么工况？", "subject": "超低温系列"}]
        res = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        self.assertTrue(any(f["doc_id"] == "DOC-CRYO-EN" and f["evidence_type"] == "customer_source" for f in res["facts"]))

    def test_21_build_source_map_and_light_coverage_report(self) -> None:
        import build_source_map

        vault = self.root / "map_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/产品分类/产品分类-GLP series – Research Catalog.md",
            {"doc_id": '"WEB-CAT-1"', "title": '"GLP series"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# GLP series\n\n## Semaglutide\n\nSemaglutide overview.\n",
        )
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/单品目录/单品目录-Semaglutide – Research Catalog.md",
            {"doc_id": '"WEB-P-1"', "title": '"Semaglutide"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# Semaglutide\n\n## Specifications\n\nGLP series peptide.\n",
        )
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/单品目录/单品目录-Semaglutide – b2bpeptides_ab12cd.md",
            {"doc_id": '"WEB-P-2"', "title": '"Semaglutide"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# Semaglutide\n\n## Documentation\n\nGLP series peptide.\n",
        )
        data = build_source_map.scan_product_sources(vault)
        self.assertEqual(len(data["products"]), 1)
        self.assertEqual(data["products"][0]["name"], "Semaglutide")
        self.assertEqual(data["products"][0]["category"], "GLP series")
        md = build_source_map.render_markdown(data)
        self.assertIn("Semaglutide", md)
        self.assertIn("RC 详情页", md)

    def test_22_category_not_guessed_from_nav_footer_and_no_irrelevant_source_padding(self) -> None:
        import build_source_map

        vault = self.root / "strict_cat_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/产品分类/产品分类-Cosmetic peptides – Research Catalog.md",
            {"doc_id": '"WEB-CAT-COS"', "title": '"Cosmetic peptides"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# Cosmetic peptides\n\n## SNAP-8\n\nCosmetic peptide.\n",
        )
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/产品分类/产品分类-GLP peptide series – Research Catalog.md",
            {"doc_id": '"WEB-CAT-GLP"', "title": '"GLP peptide series"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# GLP peptide series\n\n## Tirzepatide\n\nGLP peptide.\n",
        )
        # Tirzepatide mentions Cosmetic peptides in nav/footer BEFORE its real `Category: GLP peptide series`
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/单品目录/单品目录-Tirzepatide – Research Catalog.md",
            {"doc_id": '"WEB-TIR"', "title": '"Tirzepatide"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# Tirzepatide\n\n## Nav\n\nCosmetic peptides | BPC & TB series\n\n## Tirzepatide\n\nTirzepatide · GLP peptide series\nSKU: RCAT-004 Category: GLP peptide series\n",
        )
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/单品目录/单品目录-SNAP-8 – Research Catalog.md",
            {"doc_id": '"WEB-SNAP"', "title": '"SNAP-8"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# SNAP-8\n\n## SNAP-8\n\nSNAP-8 · Cosmetic peptides\nCategory: Cosmetic peptides\nPeptides catalog item.\n",
        )
        data = build_source_map.scan_product_sources(vault)
        by_name = {p["name"]: p["category"] for p in data["products"]}
        self.assertEqual(by_name["Tirzepatide"], "GLP peptide series")
        self.assertEqual(by_name["SNAP-8"], "Cosmetic peptides")

        # Querying GLP series must NOT pad with SNAP-8 even though fewer than 3 GLP sources exist.
        kb_index.build(vault)
        q = [{"question_id": "Q1", "question": "GLP 多肽系列有哪些产品？", "subject": "GLP 多肽系列"}]
        res = kb_lookup.pack(vault, [], [], None, False, True, brief=False, questions=q, source_evidence=True)
        self.assertTrue(any("Tirzepatide" in f["text"] or "GLP" in f["text"] for f in res["facts"]))
        self.assertFalse(any("SNAP-8" in f["text"] for f in res["facts"]))

    def test_23_unrelated_client_confirmation_filtered_while_relevant_stays_top(self) -> None:
        vault = self.root / "confirm_rel_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/Custom-Enquiry.md",
            {"doc_id": '"DOC-CUSTOM"', "title": '"Custom Enquiries"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
            "# Custom Enquiries\n\n## Process\n\nSubmit custom product enquiries with compound name and quantity.\n",
        )
        notes = vault / kb_index.CLIENT_NOTES
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(
            json.dumps({
                "id": "P-019-CUS-001.1",
                "question": "常规产品的样品政策与运费怎么说明？",
                "answer": "常规产品可提供付费样品，高价值产品与VIP客户按单议价。",
                "from": "客户确认表",
                "at": "2026-12-17T10:00:00",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        kb_index.build(vault)

        # Asking about custom enquiry must NOT pull in unrelated sample-policy client confirmation.
        res_inquiry = kb_lookup.pack(
            vault, [], [], None, False, True, brief=False, source_evidence=True,
            questions=[{"question_id": "Q1", "question": "定制询价流程是什么？", "subject": "定制询价"}],
        )
        self.assertTrue(any(f["doc_id"] == "DOC-CUSTOM" for f in res_inquiry["facts"]))
        self.assertFalse(any("样品" in f["text"] for f in res_inquiry["facts"]))

        # Asking about sample policy MUST still prioritize the relevant client confirmation at the top.
        res_sample = kb_lookup.pack(
            vault, [], [], None, False, True, brief=False, source_evidence=True,
            questions=[{"question_id": "Q1", "question": "样品政策和运费怎么收费？", "subject": "样品政策"}],
        )
        self.assertTrue(res_sample["facts"])
        self.assertEqual(res_sample["facts"][0]["evidence_type"], "client_confirmation")
        self.assertIn("付费样品", res_sample["facts"][0]["text"])

    def test_24_light_mode_finalize_enables_config_checks_meta_and_rebuilds(self) -> None:
        import light_mode

        vault = self.root / "finalize_vault"
        _write_md(
            vault,
            "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md",
            {"doc_id": '"KNOW-OV"', "title": '"产品-总览"', "status": '"有效"'},
            "# 产品-总览\n\n## 产品大类\n\n| 中文类别 | 官网分类 | 出处 |\n| --- | --- | --- |\n| 齿轮 | Transmission Gears | [[02_源资料/10_净化原文/官网页面/Gears#Overview\\|官网]] |\n\n写文章时用 kb_lookup.py。\n",
        )
        _write_md(
            vault,
            "02_源资料/10_净化原文/官网页面/Gears.md",
            {"doc_id": '"DOC-GEAR"', "title": '"Transmission Gears"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"'},
            "# Transmission Gears\n\n## Overview\n\nPrecision gears.\n",
        )
        # Strict mode catches BOTH meta-instruction warning (`kb_lookup.py`) AND non-standard H2 (`产品大类`)
        r1 = light_mode.finalize(vault, strict=True)
        self.assertFalse(r1["ok"])
        self.assertTrue(any("kb_lookup.py" in w for w in r1["warnings"]))
        self.assertTrue(any("非标准二级标题" in w and "产品大类" in w for w in r1["warnings"]))

        # After removing meta-instruction and aligning H2 to canonical `产品介绍`, strict finalize passes.
        ov = vault / "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md"
        cleaned = ov.read_text(encoding="utf-8").replace("写文章时用 kb_lookup.py。", "").replace("## 产品大类", "## 产品介绍")
        ov.write_text(cleaned, encoding="utf-8")
        r2 = light_mode.finalize(vault, strict=True)
        self.assertTrue(r2["ok"], r2)
        self.assertTrue(r2["default_source_evidence_enabled"])
        self.assertFalse(r2["index"]["needs_rebuild"])

    def test_25_cross_format_section_outline_and_map_section_skip(self) -> None:
        import build_source_map

        vault = self.root / "outline_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/其他/综合手册-Word.md",
            {"doc_id": '"DOC-WORD"', "title": '"综合手册-Word"', "status": '"有效"', "module": '"70_其他"'},
            "# 综合手册-Word\n\n## 公司简介\n\n成立于 2015 年，专注精密传动配件。\n\n## 耐酸碱解决方案\n\n采用 PVDF 与钛合金组件。\n",
        )
        _write_md(
            vault,
            "02_源资料/10_净化原文/产品画册/画册-2025.md",
            {"doc_id": '"DOC-PDF"', "title": '"画册-2025"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 画册-2025\n\n## 第 8 页\n\nPin Gear C104 C203 PVDF.\n",
        )
        _write_md(
            vault,
            "03_正式知识/10_客户知识/30_解决方案/方案-耐酸碱传动.md",
            {"doc_id": '"KNOW-SOL"', "title": '"方案-耐酸碱传动"', "status": '"有效"', "module": '"30_解决方案"'},
            "# 方案-耐酸碱传动\n\n## 方案要点\n\n适用于湿制程电镀线。\n\n## 本方案原件地图\n\n- UNIQUE_NAV_TOKEN_XYZ [[综合手册-Word#耐酸碱解决方案]]\n",
        )

        outline = build_source_map.scan_section_outline(vault)
        self.assertEqual(len(outline), 2)
        md_out = build_source_map.render_section_outline(outline)
        self.assertIn("综合手册-Word · 公司简介", md_out)
        self.assertIn("综合手册-Word · 耐酸碱解决方案", md_out)
        self.assertIn("画册-2025 · 第 8 页", md_out)
        self.assertIn("C203", md_out)

        # Pure navigation `## 本方案原件地图` must NOT be indexed or leaked into search results.
        kb_index.build(vault)
        res = kb_index.search_evidence(vault, "UNIQUE_NAV_TOKEN_XYZ")
        self.assertEqual(res["items"], [])

    def test_26_standard_subsection_tagging_and_soft_boost(self) -> None:
        vault = self.root / "subsection_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/公司资料/公司认证与历程.md",
            {"doc_id": '"DOC-CERT"', "title": '"公司认证与历程"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"10_公司概述"'},
            "# 公司认证与历程\n\n## 发展历程\n\n公司成立于 2011 年。\n\n## 资质认证\n\n已通过 ISO 9001 质量管理体系认证并持有实用新型专利证书。\n",
        )
        _write_md(
            vault,
            "02_源资料/10_净化原文/其他/包装物流说明.md",
            {"doc_id": '"DOC-PACK"', "title": '"包装物流说明"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"70_其他"'},
            "# 包装物流说明\n\n## 发货\n\n常规采用出口木箱包装与海运/空运物流。\n",
        )
        kb_index.build(vault)

        # Verify evidence automatically carries canonical subsection tags from sections-default.json.
        cert_hits = kb_index.search_evidence(vault, "ISO 9001 认证")["items"]
        self.assertTrue(any("资质认证" in (ev.get("subsections") or []) for ev in cert_hits))

        pack_hits = kb_index.search_evidence(vault, "木箱包装 海运")["items"]
        self.assertTrue(any("包装运输" in (ev.get("subsections") or []) for ev in pack_hits))

        # Pack facts expose `subsections` metadata.
        res = kb_lookup.pack(
            vault, [], [], None, False, True, brief=False, source_evidence=True,
            questions=[{"question_id": "Q1", "question": "公司有哪些资质认证和专利？", "subject": "资质认证"}],
        )
        self.assertTrue(any("资质认证" in (f.get("subsections") or []) for f in res["facts"]))

    def test_27_light_coverage_report_cross_module_and_per_category_table(self) -> None:
        import light_mode

        vault = self.root / "cov_vault"
        _write_md(
            vault,
            "02_源资料/10_净化原文/产品画册/画册.md",
            {"doc_id": '"DOC-CAT"', "title": '"产品画册"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 产品画册\n\n## 公司简介\n\n启星源专注于湿制程设备配件。\n\n## 齿轮规格\n\nPin Gear PVDF。\n",
        )
        dict_path = vault / "05_数据与审核/70_构建状态/客户词典.json"
        dict_path.parent.mkdir(parents=True, exist_ok=True)
        dict_path.write_text(
            json.dumps({"headings": {"公司简介": "company/公司介绍"}, "documents": {}}, ensure_ascii=False),
            encoding="utf-8",
        )
        _write_md(
            vault,
            "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md",
            {"doc_id": '"KNOW-OV"', "title": '"产品-总览"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 产品-总览\n\n## 产品介绍\n\n| 中文 | 英文 | 出处 |\n| --- | --- | --- |\n| 传动齿轮 | Transmission Gears | [[02_源资料/10_净化原文/产品画册/画册#齿轮规格\\|画册]] |\n",
        )
        _write_md(
            vault,
            "03_正式知识/10_客户知识/20_产品介绍/传动齿轮.md",
            {"doc_id": '"KNOW-GEAR"', "title": '"传动齿轮"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 传动齿轮\n\n## 产品介绍\n\nPVDF 齿轮（[[02_源资料/10_净化原文/产品画册/画册#齿轮规格|画册]]）。\n\n## 参数\n\nPin Gear 采用 PVDF 材质（[[02_源资料/10_净化原文/产品画册/画册#齿轮规格|画册]]）。\n\n## 本类原件地图\n\n- [[02_源资料/10_净化原文/产品画册/画册#齿轮规格|画册]]\n",
        )
        _write_md(
            vault,
            "03_正式知识/10_客户知识/60_FAQ/FAQ-常见问题.md",
            {"doc_id": '"KNOW-FAQ"', "title": '"FAQ-常见问题"', "status": '"有效"', "module": '"60_FAQ"'},
            "# FAQ-常见问题\n\n## 产品问题\n\nPin Gear 常见材质为 PVDF（[[02_源资料/10_净化原文/产品画册/画册#齿轮规格|画册]]）。\n",
        )
        r = light_mode.finalize(vault, strict=True)
        self.assertTrue(r["ok"], r)
        cov = (vault / "05_数据与审核/20_知识库覆盖与缺口/01_知识库覆盖与缺口.md").read_text(encoding="utf-8")
        # No textile-specific boilerplate.
        self.assertNotIn("从纱线到成衣", cov)
        self.assertNotIn("从面料、工艺", cov)
        # Cross-module `## 公司简介` inside a `20_产品介绍` file is counted under `公司介绍`.
        self.assertRegex(cov, r"\| 公司介绍 \| 未写 \| [1-9]\d* 段（1 份） \| 薄弱 \|")
        # FAQ curated page with cited positive content shows `已整理（FAQ-常见问题）` and status `有`.
        self.assertIn("| 产品问题 | 已整理（FAQ-常见问题） | 0 段 | 有 |", cov)
        # Per-category product breakdown table exists.
        self.assertIn("### 分产品大类覆盖情况", cov)
        self.assertIn("| [[03_正式知识/10_客户知识/20_产品介绍/传动齿轮\\|传动齿轮]] | 有 | — | 有 | — | 有 |", cov)


if __name__ == "__main__":
    unittest.main()
