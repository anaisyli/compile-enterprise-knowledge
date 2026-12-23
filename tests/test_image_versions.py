import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import routing
import pictures
import kb_lookup
import kb_evidence
import check_article


class EvidenceRegression(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_image_routes(self):
        asset = dict(item_id="img", decision="A", asset_kind="image", path="证书/one.png",
                     display_name="one.png", folder_rule="keep", usable_as_fact=True)
        cfg = {"media_holds": {"img": {"status": "暂勿使用", "reason": "日期待核实"}}}
        route = routing.configured_route(asset, cfg)
        self.assertEqual(route["reason"], "image_needs_review")
        route.update(asset=asset, route="kb", reason="image_read")
        entry, = routing.collect_media({"img": route}, {"img": self.root}, self.root, 100)
        record = pictures.retained_record(entry)
        self.assertEqual(record["status"], "暂勿使用")
        self.assertEqual(record["note"], "日期待核实")
        for other in [{"no_ocr_items": ["img"]}, {"excluded_items": {"img": "skip"}}]:
            self.assertFalse(routing.configured_route(asset, other).get("fact_image"))
        self.assertFalse(routing.configured_route(dict(asset, usable_as_fact=False), cfg).get("fact_image"))
        self.assertFalse(routing.configured_route(dict(asset, path="office/space.png"), cfg).get("fact_image"))

    def test_conflict_scope(self):
        guard = dict(id="CUS-1", page="产品", row="M2", section="规格", values=["36.8", "37.95"])
        path = self.root / kb_lookup.GUARDS
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"guards": [guard]}), encoding="utf8")
        f = self.root / "产品.md"
        f.write_text("# 产品\n## 规格\nM2 面积36.8㎡或37.95㎡，高3.2m\nM20 面积36.8㎡", encoding="utf8")
        page = kb_lookup.parse_page(f, "客户知识")
        kb_lookup.apply_guards(self.root, [page])
        self.assertIn("M20 面积36.8", page.sections[0].text)
        self.assertEqual(page.sections[0].text.count("不可引用"), 2)
        self.assertIn("3.2m", page.sections[0].text)
        result = check_article.check("M2 面积36.8㎡或37.95㎡。", "", [], [], self.root, disputed=[guard])
        self.assertEqual(len(result["risky"]), 2)

    def test_area(self):
        for unit in ("㎡", "m²", "m2", "sqm"):
            self.assertTrue(kb_evidence.MEASURE_RE.fullmatch("58.4 " + unit))
        note = dict(object="M11", current_value="58.4㎡", qualifier="不含露台")
        path = self.root / kb_evidence.CLIENT_NOTES
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(note), encoding="utf8")
        for suffix, count in [("", 1), ("（不含露台）", 0)]:
            result = check_article.check("M11 面积58.4 m²" + suffix, "", [], [], self.root)
            self.assertEqual(len(result["risky"]), count)

    def test_superseded_source_reversible(self):
        import kb_index
        page = self.root / "02_源资料/10_净化原文/产品画册/旧画册.md"
        page.parent.mkdir(parents=True)
        page.write_text('---\ndoc_id: "old-book"\ntitle: "旧画册"\nstatus: "有效"\ntier: "T1"\n---\n# 旧画册\n\n## 规格\n\nCabin model LegacyExample 57.7㎡\n', encoding="utf8")
        cfg = self.root / "05_数据与审核/70_构建状态/kb-config.json"
        cfg.parent.mkdir(parents=True)
        for mapping in [{}, {"old-book": "new-book"}, {}]:
            cfg.write_text(json.dumps({"superseded_docs": mapping}), encoding="utf8")
            kb_index.build(self.root)
            hits = kb_index.search(self.root, "LegacyExample", 5, None, None)
            self.assertEqual(bool(hits), not mapping)

    def test_screen_cert_defaults_and_module(self):
        import screen_sources
        rules = screen_sources.load_rules()
        cert = screen_sources.judge("1222 补充资料/证书/1-OEKO-TEX STANDARD 100.png", 1024, rules)
        self.assertEqual(cert["decision"], "A")
        self.assertEqual(cert["needs_ocr"], "是")
        self.assertEqual(cert["resource_type"], "company")
        self.assertEqual(routing.module_for(cert, "T2", "图片资料"), "company")

        photo = screen_sources.judge("产品图/factory-front.jpg", 1024, rules)
        self.assertEqual(photo["decision"], "A")
        self.assertEqual(photo["needs_ocr"], "否")
        self.assertEqual(photo["resource_type"], "product")

    def test_date_guard_matches_chinese_and_iso(self):
        pat = kb_evidence.guard_token("2026-12-27")
        for sample in ("2026-12-27", "2026/12/27", "2026.12.27", "2026 年 12 月 27 日", "2026年12月27日"):
            self.assertIsNotNone(pat.search(f"初次获证日期 {sample}"), sample)
        self.assertIsNone(pat.search("初次获证日期 2026 年 12 月 28 日"))

        pat_single = kb_evidence.guard_token("2026-01-05")
        self.assertIsNotNone(pat_single.search("2026年1月5日"))
        self.assertIsNotNone(pat_single.search("2026-01-05"))
