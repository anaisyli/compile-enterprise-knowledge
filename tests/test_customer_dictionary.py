import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_article  # noqa: E402
import kb_dictionary  # noqa: E402
import kb_evidence  # noqa: E402
import kb_index  # noqa: E402
import kb_lookup  # noqa: E402
import light_mode  # noqa: E402
from sections import DICTIONARY_REL, classify, classify_evidence, load_sections, normalize_heading  # noqa: E402


def _write_md(vault: Path, rel: str, fm: dict[str, str], body: str) -> Path:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "\n".join(["---", *(f"{k}: {v}" for k, v in fm.items()), "---", ""])
    path.write_text(header + body, encoding="utf-8")
    return path


def _source(vault: Path, name: str, module: str, body: str) -> None:
    _write_md(vault, f"02_源资料/10_净化原文/官网页面/{name}.md",
              {"doc_id": f'"DOC-{name}"', "title": f'"{name}"', "visibility": '"public"',
               "uses": '["article"]', "status": '"有效"', "module": f'"{module}"'}, body)


def _tags(vault: Path) -> dict[str, set[str]]:
    conn = sqlite3.connect(kb_index.local_copy(vault))
    try:
        rows = conn.execute("select e.section, s.module_key || '/' || s.subsection from evidence e "
                            "join evidence_subsections s on s.evidence_id = e.evidence_id").fetchall()
    finally:
        conn.close()
    found: dict[str, set[str]] = {}
    for section, tag in rows:
        found.setdefault(section, set()).add(tag)
    return found


class KeywordMatchingTests(unittest.TestCase):
    def test_fallback_words_match_whole_words_only(self) -> None:
        table = load_sections({})
        self.assertEqual(classify("Founder: our CEO", table["company"]), [])
        self.assertEqual(classify("Ceramic Nozzle Cores", table["company"]), [])
        self.assertEqual(classify("Review the Fitting", table["case"]), [])
        self.assertIn("资质认证", classify("Certified Quality", table["company"]))
        self.assertIn("客户案例", classify("Case Studies", table["case"]))

    def test_fallback_table_has_no_textile_words(self) -> None:
        words = {w for secs in load_sections({}).values() for s in secs for w in s["keywords"]}
        for textile in ("gsm", "loom", "sewing", "fleece", "warm", "面料"):
            self.assertNotIn(textile, words)

    def test_body_text_is_never_used(self) -> None:
        tags = classify_evidence(module="70_其他", title="Air knife guide", parent="", section="Installation steps",
                                 kind="section", rules=load_sections({}), dictionary={})
        self.assertEqual(tags, [("other", "安装维护")])
        tags = classify_evidence(module="70_其他", title="Air knife guide", parent="", section="Conclusion",
                                 kind="section", rules=load_sections({}), dictionary={})
        self.assertEqual(tags, [])

    def test_dictionary_heading_map_wins_and_crosses_modules(self) -> None:
        dictionary = {"headings": {"company development history": ["company/发展历程"], "leave a message": ["noise"]}}
        rules = load_sections({}, dictionary)
        self.assertEqual(classify_evidence(module="20_产品介绍", title="catalog", parent="", section="## 3. Company Development History",
                                           kind="section", rules=rules, dictionary=dictionary), [("company", "发展历程")])
        self.assertEqual(classify_evidence(module="70_其他", title="x", parent="", section="Leave a Message",
                                           kind="section", rules=rules, dictionary=dictionary), [])

    def test_generic_page_headings_use_the_document_title(self) -> None:
        dictionary = {"titles": {normalize_heading("产品画册-2024"): ["product/产品介绍"]}}
        tags = classify_evidence(module="20_产品介绍", title="产品画册-2024", parent="", section="第 3 页",
                                 kind="table_row", rules=load_sections({}, dictionary), dictionary=dictionary)
        self.assertEqual(tags, [("product", "产品介绍"), ("product", "参数")])

    def test_project_sections_add_keywords_and_new_sections(self) -> None:
        dictionary = {"sections": {"product": [{"name": "参数", "keywords": ["CAS"]}],
                                   "company": [{"name": "环保", "keywords": ["recycled"], "how": "问客户"}]}}
        table = load_sections({}, dictionary)
        self.assertIn("参数", classify("CAS reference", table["product"]))
        self.assertIn("环保", [s["name"] for s in table["company"]])


class DictionaryWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "P-900_测试"
        _source(self.vault, "About", "10_公司概述",
                "# About\n\n## Founder\n\nOur CEO started in 2011.\n\n## Leave a Message\n\nName Email\n")
        _source(self.vault, "Nozzles", "20_产品介绍",
                "# Nozzles\n\n## Ceramic Nozzle Cores\n\nWear resistant cores.\n\n## Company Development History\n\n2011 founded.\n")
        kb_index.build(self.vault)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _answer(self, mapping: dict[str, list[str]]) -> None:
        work = self.vault / kb_dictionary.WORK_REL
        items = json.loads((work / "headings.json").read_text(encoding="utf-8"))
        lines = [json.dumps({"id": i["id"], "tags": mapping.get(i["raw"], ["noise"])}, ensure_ascii=False)
                 for i in items if i["raw"] in mapping or i["raw"] in {"Leave a Message"}]
        (work / "answer-001.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_draft_apply_and_index_use_the_dictionary(self) -> None:
        result = kb_dictionary.draft(self.vault)
        self.assertEqual(result["headings"], 4)
        work = self.vault / kb_dictionary.WORK_REL
        self.assertTrue((work / "batch-001.md").is_file())
        draft = json.loads((work / "draft.json").read_text(encoding="utf-8"))
        draft.update(industry="PCB 配件", not_applicable={"company/销售市场": "测试"},
                     aliases=[{"zh": ["陶瓷喷嘴芯"], "en": ["Ceramic Nozzle Core", "CNC core"]}],
                     client_terms=["QXY"], check={"patterns": [r"\bQ\d{3}\b"], "units": [], "standards": []})
        (work / "draft.json").write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")

        self._answer({"Founder": ["company/公司介绍"], "Ceramic Nozzle Cores": ["product/产品介绍"]})
        missing = kb_dictionary.apply(self.vault)
        self.assertFalse(missing["ok"])
        self.assertTrue(any("没有答案" in e for e in missing["errors"]))

        self._answer({"Founder": ["company/公司介绍"], "Ceramic Nozzle Cores": ["product/产品介绍"],
                      "Company Development History": ["company/发展历程"], "Leave a Message": ["noise"]})
        bad = json.loads((work / "answer-001.jsonl").read_text(encoding="utf-8").splitlines()[0])
        bad["tags"] = ["company/不存在"]
        lines = (work / "answer-001.jsonl").read_text(encoding="utf-8").splitlines()
        (work / "answer-001.jsonl").write_text("\n".join([json.dumps(bad, ensure_ascii=False), *lines[1:]]) + "\n", encoding="utf-8")
        self.assertFalse(kb_dictionary.apply(self.vault)["ok"])

        self._answer({"Founder": ["company/公司介绍"], "Ceramic Nozzle Cores": ["product/产品介绍"],
                      "Company Development History": ["company/发展历程"], "Leave a Message": ["noise"]})
        ok = kb_dictionary.apply(self.vault)
        self.assertTrue(ok["ok"], ok)
        self.assertTrue((self.vault / DICTIONARY_REL).is_file())
        self.assertTrue((self.vault / kb_dictionary.READABLE_REL).is_file())

        tags = _tags(self.vault)
        self.assertEqual(tags.get("Founder"), {"company/公司介绍"})
        self.assertEqual(tags.get("Company Development History"), {"company/发展历程"})
        self.assertNotIn("Leave a Message", tags)
        self.assertNotIn("company/资质认证", set().union(*tags.values()))
        self.assertFalse(kb_index.index_info(self.vault, verify_sources=True)["needs_rebuild"])

        # Not-applicable sub-sections are not reported as gaps.
        light_mode._refresh_light_coverage_report(self.vault)
        report = (self.vault / light_mode.COVERAGE_REL).read_text(encoding="utf-8")
        self.assertIn("| 销售市场 | — | 0 段 | 不适用 | 测试 |", report)

        # Aliases, client terms and hard-fact formats reach retrieval, research and checking.
        self.assertIn("CNC core", kb_evidence.translate_bilingual_query(self.vault, "Ceramic Nozzle Core wear"))
        self.assertIn("QXY", kb_lookup.load_rules(self.vault)["client_terms"])
        self.assertEqual(kb_lookup.classify("QXY 的交期", kb_lookup.load_rules(self.vault)), "客户专属")
        self.assertIn(r"\bQ\d{3}\b", check_article.load_rules({}, self.vault)["patterns"])

        # A changed dictionary makes the index stale; a re-draft lists only new headings.
        _source(self.vault, "Service", "70_其他", "# Service\n\n## Warranty Policy\n\nOne year.\n")
        kb_index.build(self.vault)
        self.assertEqual(kb_dictionary.status(self.vault)["new_headings"], 1)
        self.assertEqual(kb_dictionary.draft(self.vault)["headings"], 1)
        path = self.vault / DICTIONARY_REL
        data = json.loads(path.read_text(encoding="utf-8"))
        data["headings"]["warranty policy"] = ["other/服务政策"]
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertTrue(kb_index.index_info(self.vault, verify_sources=True)["needs_rebuild"])

    def test_apply_blocks_mass_noise_and_guessed_business_override(self) -> None:
        # 1. Mass-noise batch (>=20 headings with >=85% marked noise) is rejected unless explicitly overridden.
        sections = "\n\n".join(f"## Topic {n}\n\nDetails for topic {n}." for n in range(1, 22))
        _source(self.vault, "BulkWeb", "70_其他", f"# BulkWeb\n\n{sections}\n")
        kb_index.build(self.vault)
        res = kb_dictionary.draft(self.vault)
        self.assertGreaterEqual(res["headings"], 20)
        work = self.vault / kb_dictionary.WORK_REL
        items = json.loads((work / "headings.json").read_text(encoding="utf-8"))
        (work / "answer-001.jsonl").write_text(
            "\n".join(json.dumps({"id": i["id"], "tags": ["noise"]}, ensure_ascii=False) for i in items) + "\n",
            encoding="utf-8",
        )
        blocked = kb_dictionary.apply(self.vault)
        self.assertFalse(blocked["ok"])
        self.assertTrue(any("疑似批量敷衍标注" in e for e in blocked["errors"]), blocked)

        # Explicit --allow-high-noise allows it when a human genuinely confirms.
        allowed = kb_dictionary.apply(self.vault, allow_high_noise=True)
        self.assertTrue(allowed["ok"], allowed)

        # 2. Overriding >=5 keyword-guessed business headings as noise is rejected even on smaller batches.
        _source(self.vault, "BizCompany", "10_公司概述",
                "# BizCompany\n\n## Company Profile\n\nA.\n\n## Development History\n\nB.\n\n## Certified Quality\n\nC.\n")
        _source(self.vault, "BizProduct", "20_产品介绍",
                "# BizProduct\n\n## Product Advantages\n\nD.\n\n## Technical Specifications\n\nE.\n")
        _source(self.vault, "BizOther", "70_其他",
                "# BizOther\n\n## Installation Steps\n\nF.\n")
        kb_index.build(self.vault)
        kb_dictionary.draft(self.vault)
        items2 = json.loads((work / "headings.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(sum(1 for i in items2 if i.get("guess")), 5)
        (work / "answer-001.jsonl").write_text(
            "\n".join(json.dumps({"id": i["id"], "tags": ["noise"]}, ensure_ascii=False) for i in items2) + "\n",
            encoding="utf-8",
        )
        blocked2 = kb_dictionary.apply(self.vault)
        self.assertFalse(blocked2["ok"])
        self.assertTrue(any("初判命中业务小板块" in e for e in blocked2["errors"]), blocked2)

    def test_finalize_strict_warns_on_poisoned_high_noise_dictionary(self) -> None:
        sections = "\n\n".join(f"## Web Section {n}\n\nDetailed website paragraph {n} about equipment." for n in range(1, 56))
        _source(self.vault, "BigSite", "70_其他", f"# BigSite\n\n{sections}\n")
        kb_index.build(self.vault)
        kb_dictionary.draft(self.vault)
        work = self.vault / kb_dictionary.WORK_REL
        items = json.loads((work / "headings.json").read_text(encoding="utf-8"))
        lines = []
        for idx, item in enumerate(items):
            tags = ["company/公司介绍"] if idx < 5 else ["noise"]
            lines.append(json.dumps({"id": item["id"], "tags": tags}, ensure_ascii=False))
        (work / "answer-001.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertTrue(kb_dictionary.apply(self.vault, allow_high_noise=True)["ok"])

        fin = light_mode.finalize(self.vault, strict=True)
        self.assertFalse(fin["ok"])
        self.assertTrue(any("疑似存在批量误标" in w for w in fin["warnings"]), fin["warnings"])


if __name__ == "__main__":
    unittest.main()
