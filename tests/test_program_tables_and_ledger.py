#!/usr/bin/env python3
"""Unit tests for ADR-0005 Section 10 modules: kb_tables, page_audit, source_ledger, 5-state coverage, and superseded_docs."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import kb_index
import kb_lookup
import kb_tables
import light_mode
import page_audit
import source_ledger


def _write_md(vault: Path, rel: str, frontmatter: dict[str, str], body: str) -> Path:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---", *(f"{k}: {v}" for k, v in frontmatter.items()), "---", "", body.strip(), ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _write_json(vault: Path, rel: str, data: object) -> Path:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


class TestSection10ProgramTablesAuditLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_parse_cards_accepts_short_repeated_cards_and_rejects_prose(self) -> None:
        cards_text = "\n".join([
            "SN: C101", "Name: Pin Gear", "Size: 12mm", "Material: PVDF", "",
            "SN: C102", "Name: Drive Gear", "Size: 16mm", "Material: PP", "",
            "SN: C103", "Name: Idler Gear", "Size: 20mm", "Material: PEEK",
        ])
        cols, rows = kb_tables.parse_cards(cards_text)
        self.assertEqual(cols, ["SN", "Name", "Size", "Material"])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["SN"], "C102")

        # Inline multi-key OCR lines (e.g. `SN: D001 Size: 20W*49L` on one line) split into separate columns.
        inline_text = "\n".join([
            "SN: D001 Size: 20W*49L", "Name: 25Bracket Material: PP/PVDF", "",
            "SN: D002 Size: 15W*49L", "Name: 22Bracket Material: PP", "",
            "SN: D003 Size: 20W*55L", "Name: 30Bracket Material: PEEK",
        ])
        icols, irows = kb_tables.parse_cards(inline_text)
        self.assertEqual(icols, ["SN", "Size", "Name", "Material"])
        self.assertEqual(irows[0]["SN"], "D001")
        self.assertEqual(irows[0]["Size"], "20W*49L")
        self.assertEqual(irows[0]["Material"], "PP/PVDF")

        # Prose paragraphs with long values must not be turned into a card table.
        prose_text = "\n".join([
            "优势: 这是一段非常长的营销描述文本，用来说明产品在高温强酸强碱环境下具有极佳的稳定性与使用寿命。",
            "说明: 这也是很长的普通段落文字，超过三十个字符，不应被误判为规格卡片。",
            "优势: 第二段非常长的营销描述文本，继续介绍售后服务与定制加工周期，远超三十个字符。",
            "说明: 另一段很长的普通段落文字，超过三十个字符，确保不会触发参数卡片提取。",
            "优势: 第三段非常长的营销描述文本，超过三十个字符，用于测试中位数长度拦截逻辑。",
            "说明: 第三段说明文字，超过三十个字符。",
        ])
        self.assertEqual(kb_tables.parse_cards(prose_text), ([], []))

    def test_02_title_name_splits_only_last_site_suffix(self) -> None:
        self.assertEqual(kb_tables._title_name("BPC-157 – 5mg – Research Catalog"), "BPC-157 – 5mg")
        self.assertEqual(kb_tables._title_name("官网页面-GHK-Cu | B2B Peptides"), "GHK-Cu")
        self.assertEqual(kb_tables._title_name("Semaglutide — Official Site"), "Semaglutide")

    def test_03_tables_real_table_cards_summary_client_notes_and_idempotency(self) -> None:
        vault = self.root / "tables_vault"
        _write_json(vault, "05_数据与审核/70_构建状态/客户词典.json", {
            "headings": {"规格表": "product/参数", "画册第1页": "product/参数", "单品介绍": "product/产品介绍"},
            "documents": {},
            "check": {"patterns": [r"\b\d{2,7}-\d{2}-\d\b"]},
        })
        # Source 1: real table with 4 rows (>= MIN_TABLE_ROWS)
        _write_md(
            vault, "02_源资料/10_净化原文/规格表.md",
            {"doc_id": '"DOC-TBL"', "title": '"规格表"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 规格表\n\n## 规格表\n\n| Model | Teeth | Material |\n| --- | --- | --- |\n"
            "| G101 | 12 | PVDF |\n| G102 | 14 | PVDF |\n| G103 | 16 | PP |\n| G104 | 18 | PEEK |\n",
        )
        # Source 2: repeated cards (3 cards)
        _write_md(
            vault, "02_源资料/10_净化原文/画册.md",
            {"doc_id": '"DOC-CARD"', "title": '"画册"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 画册\n\n## 画册第1页\n\nSN: C201\nName: Roller A\nMaterial: PP\n\n"
            "SN: C202\nName: Roller B\nMaterial: PVDF\n\nSN: C203\nName: Roller C\nMaterial: Ti\n",
        )
        # Source 3 & 4: same product name across two sites -> merged into 1 row in 型号总表 with CAS hard fact
        _write_md(
            vault, "02_源资料/10_净化原文/Pep-SiteA.md",
            {"doc_id": '"DOC-PA"', "title": '"GHK-Cu – SiteA"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# GHK-Cu – SiteA\n\n## 单品介绍\n\nProduct code PEP-881, CAS 49557-75-7.\n",
        )
        _write_md(
            vault, "02_源资料/10_净化原文/Pep-SiteB.md",
            {"doc_id": '"DOC-PB"', "title": '"GHK-Cu – SiteB"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# GHK-Cu – SiteB\n\n## 单品介绍\n\nProduct code PEP-882, CAS 49557-75-7.\n",
        )
        # Formal pages
        _write_md(
            vault, "03_正式知识/10_客户知识/10_公司概述/公司-速查卡.md",
            {"doc_id": '"KNOW-CO"', "title": '"公司-速查卡"', "status": '"有效"', "module": '"10_公司概述"'},
            "# 公司-速查卡\n\n## 主要业务\n\n主营精密配件（[[02_源资料/10_净化原文/规格表#规格表|规格表]]）。\n",
        )
        _write_md(
            vault, "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md",
            {"doc_id": '"KNOW-OV"', "title": '"产品-总览"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 产品-总览\n\n## 产品介绍\n\n| 中文 | 英文 | 出处 |\n| --- | --- | --- |\n"
            "| 多肽 | Peptides | [[02_源资料/10_净化原文/Pep-SiteA#单品介绍|官网]] |\n\n"
            "## 原件地图\n\n- [[02_源资料/10_净化原文/Pep-SiteA#单品介绍|SiteA]]\n- [[02_源资料/10_净化原文/Pep-SiteB#单品介绍|SiteB]]\n",
        )
        _write_md(
            vault, "03_正式知识/10_客户知识/20_产品介绍/大类-齿轮滚轮.md",
            {"doc_id": '"KNOW-CAT"', "title": '"大类-齿轮滚轮"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 大类-齿轮滚轮\n\n## 产品介绍\n\n覆盖齿轮与滚轮（[[02_源资料/10_净化原文/画册#画册第1页|画册]]）。\n\n"
            "## 本类原件地图\n\n- [[02_源资料/10_净化原文/规格表#规格表|规格表]]\n- [[02_源资料/10_净化原文/画册#画册第1页|画册]]\n",
        )
        # Client confirmations: 1 mapped to C203 (大类-齿轮滚轮), 1 unmapped model Z999 (产品-总览),
        # 1 no model (公司-速查卡), 1 unresolved (skipped)
        notes_path = vault / kb_index.CLIENT_NOTES
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        notes = [
            {"id": "P-006-CUS-001", "question": "C203 的齿数？", "answer": "C203 为 18T 齿。", "at": "2026-12-20"},
            {"id": "P-006-CUS-002", "question": "Z999 是否停产？", "answer": "Z999 仍可定制。", "at": "2026-12-20"},
            {"id": "P-006-CUS-003", "question": "常规交期？", "answer": "常规交期 7-10 个工作日。", "at": "2026-12-20"},
            {"id": "P-006-CUS-004", "question": "C201 材质？", "answer": "稍后确认，待核对图纸。", "at": "2026-12-20"},
        ]
        notes_path.write_text("\n".join(json.dumps(n, ensure_ascii=False) for n in notes) + "\n", encoding="utf-8")

        kb_index.build(vault)
        res1 = kb_tables.generate(vault)
        self.assertEqual(res1["client_confirmations"], 3)  # unresolved CUS-004 excluded

        cat_text = (vault / "03_正式知识/10_客户知识/20_产品介绍/大类-齿轮滚轮.md").read_text(encoding="utf-8")
        ov_text = (vault / "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md").read_text(encoding="utf-8")
        co_text = (vault / "03_正式知识/10_客户知识/10_公司概述/公司-速查卡.md").read_text(encoding="utf-8")

        # Real table + card table + C203 client confirmation all landed on 大类-齿轮滚轮.md
        self.assertIn("| G101 | 12 | PVDF |", cat_text)
        self.assertIn("| C203 | Roller C | Ti |", cat_text)
        self.assertIn("P-006-CUS-001", cat_text)
        self.assertNotIn("P-006-CUS-004", cat_text)

        # Merged 型号总表 (1 row for GHK-Cu with both PEP-881 & PEP-882 and CAS 49557-75-7) + escaped \| wikilinks
        self.assertIn("**型号总表**", ov_text)
        self.assertIn("PEP-881、PEP-882", ov_text)
        self.assertIn("49557-75-7", ov_text)
        self.assertIn("\\|GHK-Cu – SiteA]]", ov_text)
        self.assertIn("P-006-CUS-002", ov_text)

        # General confirmation without model landed on 公司-速查卡
        self.assertIn("P-006-CUS-003", co_text)

        # Idempotency: second run does not duplicate program blocks or change content
        kb_tables.generate(vault)
        self.assertEqual((vault / "03_正式知识/10_客户知识/20_产品介绍/大类-齿轮滚轮.md").read_text(encoding="utf-8"), cat_text)
        self.assertEqual(cat_text.count("<!-- 程序生成:参数 开始 -->"), 1)

        # Backslash escapes like \P or \1 inside program block content must NOT crash re.sub on second replace.
        tricky = r"| Code | Path |" + "\n| --- | --- |\n" + r"| M1 | C:\Parts\100 |"
        once = kb_tables.replace_block("# Page\n\n## 原件地图\n", "参数", tricky)
        twice = kb_tables.replace_block(once, "参数", tricky)
        self.assertEqual(once, twice)
        self.assertIn(r"C:\Parts\100", twice)

        # HTML program-block comments must be stripped during indexing so they never leak into pack text.
        secs = kb_index.sections(once)
        self.assertTrue(secs)
        self.assertFalse(any("程序生成" in text for _, text in secs))

    def test_04_page_audit_numbers_citations_negatives_and_client_terms(self) -> None:
        vault = self.root / "audit_vault"
        _write_json(vault, "05_数据与审核/70_构建状态/客户词典.json", {
            "headings": {"参数页": "product/参数"},
            "documents": {},
            "client_terms": ["QXY-PRO"],
        })
        _write_md(
            vault, "02_源资料/10_净化原文/参数页.md",
            {"doc_id": '"DOC-SPEC"', "title": '"参数页"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 参数页\n\n## 参数页\n\nModel AB-123 rated 1,200 rpm at 25 bar.\n",
        )
        page = _write_md(
            vault, "03_正式知识/10_客户知识/20_产品介绍/测试页.md",
            {"doc_id": '"KNOW-T"', "title": '"测试页"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 测试页\n\n## 产品介绍\n\n"
            "- QXY-PRO 系列型号 AB123 额定转速 1200 rpm、压力 25 bar（[[02_源资料/10_净化原文/参数页#参数页|参数页]]）。\n"
            "- 型号 AB-999 压力 88 bar（[[02_源资料/10_净化原文/参数页#参数页|参数页]]）。\n"
            "- 更多详细参数说明请直接查看 [[02_源资料/10_净化原文/参数页#参数页|见原文〔1〕]]。\n\n"
            "## 特性和优势\n\n"
            "- 目前没有提供相关优势资料，也未证明耐腐蚀等级（[[02_源资料/10_净化原文/参数页#参数页|参数页]]）。\n",
        )
        kb_index.build(vault)
        src = page_audit.SourceIndex(vault)
        audit = page_audit.audit_page(page, src)

        sec_intro = next(s for s in audit.sections if s.h2 == "产品介绍")
        # Line 1: client_term QXY-PRO ignored, AB123 matches AB-123, 1200 matches 1,200, 25 matches 25 -> 0 mismatches
        self.assertTrue(sec_intro.facts[0].cited)
        self.assertEqual(sec_intro.facts[0].mismatches, [])
        # Line 2: fabricated AB-999 and 88 caught as mismatches
        self.assertIn("AB-999", sec_intro.facts[1].mismatches)
        self.assertIn("88", sec_intro.facts[1].mismatches)
        # Line 3: "见原文" link does NOT count as a citation
        self.assertFalse(sec_intro.facts[2].cited)

        # Negative-only section does NOT cover the subsection
        sec_feat = next(s for s in audit.sections if s.h2 == "特性和优势")
        self.assertTrue(sec_feat.facts[0].negative)
        self.assertFalse(sec_feat.covers)
        # Mixed sentence with mostly positive clauses is NOT negative
        self.assertFalse(page_audit.is_negative("支持 PVDF 材质；支持耐酸碱工况；交期暂未提供统一标准。"))

    def test_05_source_ledger_all_destinations_superseded_and_five_state_coverage(self) -> None:
        vault = self.root / "ledger_vault"
        _write_json(vault, "05_数据与审核/70_构建状态/kb-config.json", {
            "superseded_docs": {"旧版说明书": "新版说明书"},
        })
        _write_json(vault, "05_数据与审核/70_构建状态/客户词典.json", {
            "headings": {
                "公司简介": "company/公司介绍",
                "核心优势": "company/公司优势",
                "页脚导航": "noise",
                "客户案例": "case/客户案例",
                "新版参数": "product/参数",
            },
            "documents": {},
            "not_applicable": {"company/发展历程": "客户无公开发展历程"},
        })
        # Cited in formal page -> 正式页
        _write_md(
            vault, "02_源资料/10_净化原文/公司资料.md",
            {"doc_id": '"DOC-CO"', "title": '"公司资料"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"10_公司概述"'},
            "# 公司资料\n\n## 公司简介\n\n专注精密工业配件研发制造。\n\n## 页脚导航\n\nSkip to content | Leave a Message\n\n## 未知新标题\n\n一段尚未在词典判过的正文。\n",
        )
        # 3 distinct passages across 2 docs for 公司优势 -> 待整理; plus 1 duplicate passage -> 重复
        _write_md(
            vault, "02_源资料/10_净化原文/优势A.md",
            {"doc_id": '"DOC-ADV-A"', "title": '"优势A"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"10_公司概述"'},
            "# 优势A\n\n## 核心优势\n\n拥有独立 CNC 精密加工车间。\n\n## 核心优势\n\n支持小批量快速打样。\n",
        )
        _write_md(
            vault, "02_源资料/10_净化原文/优势B.md",
            {"doc_id": '"DOC-ADV-B"', "title": '"优势B"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"10_公司概述"'},
            "# 优势B\n\n## 核心优势\n\n拥有独立 CNC 精密加工车间。\n\n## 核心优势\n\n关键部件出厂全检。\n",
        )
        # Repeated identical text across 4 docs for 客户案例 -> P1.6 must count as `1 段（1 份）`, status 薄弱 (not 待整理!)
        for idx in range(1, 5):
            _write_md(
                vault, f"02_源资料/10_净化原文/案例模板{idx}.md",
                {"doc_id": f'"DOC-CASE-{idx}"', "title": f'"案例模板{idx}"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"40_合作案例"'},
                "# 案例模板\n\n## 客户案例\n\nSame repeated website template card across all pages.\n",
            )
        # Old superseded doc -> 已替代
        _write_md(
            vault, "02_源资料/10_净化原文/旧版说明书.md",
            {"doc_id": '"DOC-OLD"', "title": '"旧版说明书"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 旧版说明书\n\n## 新版参数\n\nOLD-900 额定电压 110V。\n",
        )
        # New doc used by program table -> 程序表格
        _write_md(
            vault, "02_源资料/10_净化原文/新版说明书.md",
            {"doc_id": '"DOC-NEW"', "title": '"新版说明书"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 新版说明书\n\n## 新版参数\n\n| Model | Voltage |\n| --- | --- |\n| N101 | 220V |\n| N102 | 220V |\n| N103 | 380V |\n| N104 | 380V |\n",
        )
        # Formal pages (including one linking to superseded doc to test warning, and one empty file)
        _write_md(
            vault, "03_正式知识/10_客户知识/10_公司概述/公司-速查卡.md",
            {"doc_id": '"KNOW-CO"', "title": '"公司-速查卡"', "status": '"有效"', "module": '"10_公司概述"'},
            "# 公司-速查卡\n\n## 公司介绍\n\n专注精密工业配件研发制造（[[02_源资料/10_净化原文/公司资料#公司简介|公司资料]]）。\n\n"
            "## 资质认证\n\n目前没有提供任何认证证书（[[02_源资料/10_净化原文/公司资料#公司简介|公司资料]]）。\n",
        )
        _write_md(
            vault, "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md",
            {"doc_id": '"KNOW-OV"', "title": '"产品-总览"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 产品-总览\n\n## 产品介绍\n\n| 中文 | 英文 | 出处 |\n| --- | --- | --- |\n"
            "| 配件 | Parts | [[02_源资料/10_净化原文/公司资料#公司简介|公司资料]] |\n\n"
            "## 原件地图\n\n- [[02_源资料/10_净化原文/新版说明书#新版参数|新版]]\n- [[02_源资料/10_净化原文/旧版说明书#新版参数|旧版]]\n",
        )
        empty_page = vault / "03_正式知识/10_客户知识/40_合作案例/空文件.md"
        empty_page.parent.mkdir(parents=True, exist_ok=True)
        empty_page.write_text("", encoding="utf-8")

        res = light_mode.finalize(vault, strict=False)
        totals = res["ledger"]["totals"]
        self.assertGreaterEqual(totals["正式页"], 1)
        self.assertGreaterEqual(totals["程序表格"], 4)
        self.assertGreaterEqual(totals["可检索"], 3)
        self.assertGreaterEqual(totals["重复"], 4)
        self.assertGreaterEqual(totals["噪音"], 1)
        self.assertGreaterEqual(totals["已替代"], 1)
        self.assertGreaterEqual(totals["未归类"], 1)
        self.assertTrue(res["ledger"]["self_test"]["sections"] >= 1)

        # Empty file triggers error; superseded link + unsorted heading + negative-only section trigger warnings
        self.assertTrue(any("空文件" in e for e in res["errors"]))
        self.assertTrue(any("已被替代的文档" in w for w in res["warnings"]))
        self.assertTrue(any("没有去处" in w for w in res["warnings"]))
        self.assertTrue(any("只写了“没有/不得”" in w for w in res["warnings"]))

        # Superseded doc is blocked in kb_lookup.pack (never gets K-ID)
        pack = kb_lookup.pack(
            vault, [], [], None, False, True, brief=False, source_evidence=True,
            questions=[{"question_id": "Q1", "question": "OLD-900 额定电压是多少？", "subject": "OLD-900"}],
        )
        self.assertFalse(any("OLD-900" in f["text"] for f in pack["facts"]))

        # Verify 5-state coverage report + P1.6 doc-count deduplication + empty file excluded
        cov = (vault / "05_数据与审核/20_知识库覆盖与缺口/01_知识库覆盖与缺口.md").read_text(encoding="utf-8")
        self.assertIn("| 公司介绍 | 已整理（公司-速查卡） |", cov)
        self.assertIn("| 发展历程 | — | 0 段 | 不适用 | 客户无公开发展历程 |", cov)
        self.assertIn("| 公司优势 | 未写 | 3 段（2 份） | 待整理 |", cov)
        self.assertIn("| 资质认证 | 写了但无实际内容（公司-速查卡：只有否定句或没有出处） | 0 段 | 缺 |", cov)
        # P1.6: 4 identical template cards across 4 docs count as `1 段（1 份）`, status 薄弱
        self.assertIn("| 客户案例 | 未写 | 1 段（1 份） | 薄弱 |", cov)
        self.assertNotIn("空文件", cov)

    def test_06_external_pending_spotcheck_reusable_and_ledger_escapes_title_pipe(self) -> None:
        vault = self.root / "ext_pipe_vault"
        _write_md(
            vault, "02_源资料/10_净化原文/伞齿轮.md",
            {"doc_id": '"DOC-PIPE"', "title": '"伞齿轮-18T | Angle-Drive Bevel Gear"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 伞齿轮-18T | Angle-Drive Bevel Gear\n\n## 产品介绍\n\nSUS316 伞齿轮。\n",
        )
        _write_md(
            vault, "03_正式知识/20_外部公共知识/50_行业知识与洞察/外部-浮球开关触点与液位动作逻辑.md",
            {"doc_id": '"EXT-FLOAT"', "title": '"外部-浮球开关触点与液位动作逻辑"', "visibility": '"public"', "uses": '["article"]', "status": '"待抽检"', "module": '"50_行业知识与洞察"'},
            "# 外部-浮球开关触点与液位动作逻辑\n\n## 触点动作逻辑\n\n干簧管常开与常闭触点随浮球液位升降切换状态。\n",
        )
        kb_index.build(vault)
        pack = kb_lookup.pack(
            vault, [], [], None, False, True, brief=False, source_evidence=True,
            questions=[{"question_id": "Q1", "question": "浮球开关常开常闭触点液位动作逻辑是什么？", "subject": "浮球开关"}],
        )
        self.assertTrue(any(f.get("doc_id") == "EXT-FLOAT" and f.get("layer") == "外部公共知识" for f in pack["facts"]))

        ledger = source_ledger.build(vault, self_test=False)
        report = source_ledger.render(ledger)
        self.assertIn("| 伞齿轮-18T ／ Angle-Drive Bevel Gear |", report)

    def test_07_website_profile_extract_record_and_dictionary_summary_linkage(self) -> None:
        import kb_dictionary
        import kb_summary
        import website_profile

        vault = self.root / "profile_vault"
        _write_md(
            vault, "02_源资料/10_净化原文/官网页面/官网-About Us.md",
            {
                "doc_id": '"WEB-ABOUT"',
                "title": '"About Us"',
                "source_url": '"https://example.com/about"',
                "visibility": '"public"',
                "uses": '["article"]',
                "status": '"有效"',
                "module": '"10_公司概述"',
            },
            "# About Us\n\n## Company Profile\n\nWe manufacture precision PCB wet-process machinery spare parts.\n",
        )
        extracted = website_profile.extract_website_snippets(vault)
        self.assertEqual(extracted["pages_found"], 1)
        self.assertEqual(extracted["pages"][0]["url"], "https://example.com/about")

        profile = {
            "profiled_at": "2026-12-21",
            "website_status": "可访问",
            "fields": {
                "项目英文名称": {"value": "Example Parts Co.", "source": "About；https://example.com/about", "evidence": "About Us header", "judgment": "官网明确", "boundary": "不证明法定注册名"},
                "行业或业务类别": {"value": "PCB 湿制程设备配件制造", "source": "About；https://example.com/about", "evidence": "precision PCB wet-process machinery spare parts", "judgment": "官网明确", "boundary": "仅反映官网定位"},
                "主要业务与产品": {"value": "PCB 湿制程精密配件", "source": "About；https://example.com/about", "evidence": "machinery spare parts", "judgment": "官网明确", "boundary": "仅保留官网展示范围"},
                "市场、服务区域与网站语言": {"value": "英语网站；未明确具体区域", "source": "About；https://example.com/about", "evidence": "英文正文", "judgment": "官网明确", "boundary": "不推定出口国家"},
            },
        }
        cfg_path = vault / website_profile.CONFIG_REL
        rec = website_profile.record_profile(cfg_path, profile_data=profile)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["industry"], "PCB 湿制程设备配件制造")

        # kb_dictionary.draft auto-prefills draft.json["industry"] from website_profile.
        kb_index.build(vault)
        kb_dictionary.draft(vault)
        draft_json = json.loads((vault / kb_dictionary.WORK_REL / "draft.json").read_text(encoding="utf-8"))
        self.assertEqual(draft_json["industry"], "PCB 湿制程设备配件制造")

        # kb_summary.gather exposes industry & industry_judgment for dashboards.
        summary = kb_summary.gather(vault, {"info": {}, "links": {}, "articles": {}, "coverage": {}}, "🟢", [])
        self.assertEqual(summary["industry"], "PCB 湿制程设备配件制造")
        self.assertEqual(summary["industry_judgment"], "官网明确")

    def test_08_light_finalize_receipt_status_health_and_summary(self) -> None:
        import kb_status
        import kb_summary

        vault = self.root / "health_vault"
        _write_json(vault, "05_数据与审核/70_构建状态/客户词典.json", {
            "headings": {"公司简介": "company/公司介绍", "核心优势": "company/公司优势"},
            "documents": {},
            "industry": "精密制造",
        })
        _write_md(
            vault, "02_源资料/10_净化原文/公司资料.md",
            {"doc_id": '"DOC-H1"', "title": '"公司资料"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"10_公司概述"'},
            "# 公司资料\n\n## 公司简介\n\n精密制造企业。\n",
        )
        # 3 distinct passages across 2 docs for 公司优势 -> 待整理 1
        _write_md(
            vault, "02_源资料/10_净化原文/优势1.md",
            {"doc_id": '"DOC-A1"', "title": '"优势1"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"10_公司概述"'},
            "# 优势1\n\n## 核心优势\n\n优势一。\n\n## 核心优势\n\n优势二。\n",
        )
        _write_md(
            vault, "02_源资料/10_净化原文/优势2.md",
            {"doc_id": '"DOC-A2"', "title": '"优势2"', "visibility": '"public"', "uses": '["article"]', "status": '"有效"', "module": '"10_公司概述"'},
            "# 优势2\n\n## 核心优势\n\n优势三。\n",
        )
        _write_md(
            vault, "03_正式知识/10_客户知识/10_公司概述/公司-速查卡.md",
            {"doc_id": '"KNOW-CO"', "title": '"公司-速查卡"', "status": '"有效"', "module": '"10_公司概述"'},
            "# 公司-速查卡\n\n## 公司介绍\n\n精密制造企业（[[02_源资料/10_净化原文/公司资料#公司简介|公司资料]]）。\n",
        )
        _write_md(
            vault, "03_正式知识/10_客户知识/20_产品介绍/产品-总览.md",
            {"doc_id": '"KNOW-OV"', "title": '"产品-总览"', "status": '"有效"', "module": '"20_产品介绍"'},
            "# 产品-总览\n\n## 产品介绍\n\n| 中文 | 英文 | 出处 |\n| --- | --- | --- |\n| 配件 | Parts | [[02_源资料/10_净化原文/公司资料#公司简介\\|公司资料]] |\n",
        )

        fin = light_mode.finalize(vault, strict=True)
        self.assertTrue(fin["ok"], fin)
        lf_path = vault / light_mode.FINALIZE_REL
        self.assertTrue(lf_path.is_file())
        lf = json.loads(lf_path.read_text(encoding="utf-8"))
        self.assertTrue(lf["ok"])
        self.assertEqual(lf["section_counts"].get("待整理"), 1)
        self.assertEqual(lf["dictionary_pending"], 0)

        # kb_status reads light-finalize.json -> yellow because 待整理 > 0
        cov = kb_status.gather_coverage_vault(vault)
        self.assertTrue(cov["light_version"])
        self.assertTrue(cov["finalize_ok"])
        self.assertEqual(cov["section_counts"].get("待整理"), 1)
        vstate = {
            "coverage": cov,
            "links": {"broken": 0, "wiki_broken": 0},
            "index_exists": True,
            "token_days": None,
            "ledger_counts": {},
            "website_stale": False,
            "external": {},
            "articles": {"missing_trace": 0},
        }
        level, reasons = kb_status.classify_health(vstate)
        self.assertTrue(level.startswith("🟡"), (level, reasons))
        self.assertTrue(any("待整理小项 1" in r for r in reasons))

        # kb_summary exposes new fields
        summary = kb_summary.gather(vault, {**vstate, "info": {}}, level, reasons)
        self.assertTrue(summary["light_version"])
        self.assertTrue(summary["finalize_ok"])
        self.assertEqual(summary["section_counts"].get("待整理"), 1)
        self.assertEqual(summary["industry"], "精密制造")

        # When finalize_ok is False -> red
        vstate["coverage"]["finalize_ok"] = False
        level_red, reasons_red = kb_status.classify_health(vstate)
        self.assertTrue(level_red.startswith("🔴"), (level_red, reasons_red))


if __name__ == "__main__":
    unittest.main()
