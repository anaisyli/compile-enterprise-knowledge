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

    def test_fact_image_ignores_hex_hash_ce(self):
        # Random MD5/UUID filenames containing digit+ce+digit must not trigger CE certificate detection
        self.assertFalse(routing.fact_image("i1", "产品图/f5b402e9c6d58ee1ce72c1f1c3615070.jpg", {}))
        self.assertFalse(routing.fact_image("i2", "精修/87c8ce04f86df430.png", {}))
        self.assertFalse(routing.fact_image("i3", "精修/ce3b419320e9375e420a.jpg", {}))
        # Real certificate / standard tokens must still match
        self.assertTrue(routing.fact_image("c1", "docs/CE.png", {}))
        self.assertTrue(routing.fact_image("c2", "docs/ce-cert.jpg", {}))
        self.assertTrue(routing.fact_image("c3", "docs/ISO_9001.png", {}))
        self.assertTrue(routing.fact_image("c4", "专利认证图片版/2500_01.png", {}))

    def test_kb_next_blocks_unread_fact_images_in_stage2(self):
        import kb_next
        build = self.root / "build"
        mineru = build / "mineru-units"
        mineru.mkdir(parents=True)
        routes = {
            "img-cert": {
                "route": "hold",
                "reason": "image_needs_review",
                "fact_image": True,
                "source_hash": "abc123",
                "display_name": "2500_01.png",
            },
            "img-plain": {
                "route": "hold",
                "reason": "image_needs_review",
                "source_hash": "def456",
                "display_name": "photo.png",
            },
        }
        # Unread fact_image must be reported by missing_ai_read; non-fact_image is not forced
        self.assertEqual(kb_next.missing_ai_read(build, {}, {}, routes, mineru), ["img-cert"])
        # Exempting via no_ocr_items clears it
        self.assertEqual(kb_next.missing_ai_read(build, {"no_ocr_items": {"img-cert": "实景图"}}, {}, routes, mineru), [])
        # Transcribing via ai_read (matching source_hash + non-empty text) clears it
        (mineru / "img-cert.json").write_text(
            json.dumps({"source_hash": "abc123", "units": [{"text": "专利证书 CN123456"}]}),
            encoding="utf-8",
        )
        self.assertEqual(kb_next.missing_ai_read(build, {}, {}, routes, mineru), [])

    def test_verify_kb_uses_the_same_fact_image_gate(self):
        # Libraries published before the stage-2 gate (P-021, P-014) slipped through; verify_kb must
        # refuse them too, because publish_vault always requires a verified report.
        import verify_kb
        self.assertIs(verify_kb.unread_fact_images, routing.unread_fact_images)
        mineru = self.root / "mineru-units"
        mineru.mkdir()
        routes = {
            "cert": {"route": "hold", "reason": "image_needs_review", "fact_image": True, "source_hash": "h1"},
            "plain": {"route": "media", "reason": "media_kept", "source_hash": "h2"},
            "stale": {"route": "hold", "reason": "image_needs_review", "fact_image": True, "source_hash": "new"},
        }
        (mineru / "stale.json").write_text(json.dumps({"source_hash": "old", "units": [{"text": "x"}]}), encoding="utf-8")
        (mineru / "broken.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(routing.unread_fact_images(routes, {}, mineru), ["cert", "stale"])
        self.assertEqual(routing.unread_fact_images(routes, {"no_ocr_items": {"cert": "实景"}, "excluded_items": {"stale": "x"}}, mineru), [])
        routes["broken"] = dict(routes["cert"])
        self.assertIn("broken", routing.unread_fact_images(routes, {}, mineru))

    def test_website_health_counts_pages_still_thin_after_browser(self):
        import kb_status
        vault = self.root / "vault"
        report = vault / "02_源资料/30_官网快照/fetch-report.json"
        report.parent.mkdir(parents=True)
        report.write_text(json.dumps({"needs_browser": [], "thin_after_browser": ["a", "b", "c"]}), encoding="utf-8")
        health = kb_status.gather_website_fetch_health(vault)
        self.assertEqual(health["thin_after_browser"], 3)
        self.assertIn("浏览器补读后仍很薄 3 页", kb_status.format_website_health_issue(health))

    def test_health_shows_flagged_values_still_on_formal_pages(self):
        import kb_status
        vault = self.root / "vault"
        page = vault / "03_正式知识/10_客户知识/20_产品介绍/蝶阀.md"
        page.parent.mkdir(parents=True)
        page.write_text("## 参数\n| DN65 | 扭矩 292 Nm |\n", encoding="utf-8")
        guards = vault / "05_数据与审核/70_构建状态/writing-guards.json"
        guards.parent.mkdir(parents=True)
        guards.write_text(json.dumps({"guards": [
            {"id": "CUS-1", "page": "蝶阀", "row": "DN65", "value": "292"},
            {"id": "CUS-2", "page": "蝶阀", "value": "2920"},
            {"id": "CUS-3", "page": "不存在的页", "value": "292"},
        ]}, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(kb_status.gather_guarded_values_on_pages(vault), 1)
        self.assertEqual(kb_status.gather_guarded_values_on_pages(self.root / "empty"), 0)

    def test_hand_made_source_notes_without_doc_id_are_reported(self):
        import kb_status
        root = self.root / "vault/02_源资料/10_净化原文/其他"
        root.mkdir(parents=True)
        (root / "正式.md").write_text("---\ndoc_id: DOC-1\ntier: T2\n---\n正文", encoding="utf-8")
        (root / "手写摘录.md").write_text("# 证书摘录\n证号 123", encoding="utf-8")
        (root / "空编号.md").write_text("---\ntitle: x\ndoc_id:\n---\n", encoding="utf-8")
        self.assertEqual(kb_status.sources_without_doc_id(self.root / "vault"), ["其他/手写摘录.md", "其他/空编号.md"])
        self.assertEqual(kb_status.sources_without_doc_id(self.root / "none"), [])
        (root / "带BOM.md").write_bytes("\ufeff---\r\ndoc_id: DOC-2\r\n---\r\n正文".encode("utf-8"))
        self.assertNotIn("其他/带BOM.md", kb_status.sources_without_doc_id(self.root / "vault"))

    def test_guarded_value_found_on_either_same_named_page(self):
        import kb_status
        vault = self.root / "vault2"
        for module, body in (("20_产品介绍", "无此值"), ("30_解决方案", "扭矩 292 Nm")):
            page = vault / f"03_正式知识/10_客户知识/{module}/蝶阀.md"
            page.parent.mkdir(parents=True)
            page.write_text(body, encoding="utf-8")
        guards = vault / "05_数据与审核/70_构建状态/writing-guards.json"
        guards.parent.mkdir(parents=True)
        guards.write_text(json.dumps({"guards": [{"id": "CUS-1", "page": "蝶阀", "value": "292"}]}), encoding="utf-8")
        self.assertEqual(kb_status.gather_guarded_values_on_pages(vault), 1)

    def test_governance_mat_shows_readable_fact_image_names(self):
        import governance
        routes = {
            "src-cert1": {
                "route": "hold",
                "reason": "image_needs_review",
                "fact_image": True,
                "display_name": "2500_01.png",
                "source_relpath": "专利认证图片版/2500_01.png",
            }
        }
        governance.build(
            "P-TEST", self.root, routes, {}, [], [], {}, [], {}, (False, ""), {},
            show=lambda name: "资料编号 src-cert1",
        )
        gov = json.loads((self.root / "governance.json").read_text(encoding="utf-8"))
        mat = [r for r in gov["MAT"] if r["key"] == "image_needs_review"]
        self.assertEqual(len(mat), 1)
        self.assertIn("证书/专利/检测报告图", mat[0]["row"][0])
        joined = "\n".join(mat[0]["details_raw"])
        self.assertIn("[证据图]", joined)
        self.assertIn("专利认证图片版/2500 01.png", joined)
        self.assertNotIn("资料编号 src-cert1", joined)
