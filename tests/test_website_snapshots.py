"""Offline website evidence remains attributable, and importing it never accesses the network."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_website as website
from kb_common import BUILD_DIRECTORY, short_hash
from kb_state import WEBSITE, merge_pages, restore, save


class OfflineSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "source"
        self.store = self.root / "run" / BUILD_DIRECTORY / "website"
        self.config = {"websites": [{"url": "https://www.example.com/"}]}

    def snapshot(self, records: list[tuple[str, str]]) -> list[dict]:
        pages = []
        for url, html in records:
            data = html.encode("utf-8")
            digest = hashlib.sha256(data).hexdigest()
            page_id = f"web-{short_hash(url, 16)}"
            page = {"page_id": page_id, "url": url, "title": "Original title", "html_sha256": digest,
                    "fetched_at": "2026-10-01T15:22:03+08:00", "kind": "page", "characters": 90}
            for relative, content in ((f"raw/{digest[:16]}.html", data),
                                      (f"units/{page_id}.json", json.dumps({"item_id": page_id, "url": url,
                                       "units": [{"locator": "section 1", "text": "Old extracted text."}]}).encode())):
                target = self.source / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            pages.append(page)
        (self.source / "pages.json").write_text(json.dumps(pages), encoding="utf-8")
        (self.source / "fetch-report.json").write_text(json.dumps({"fetched": len(pages), "failed": []}), encoding="utf-8")
        return pages

    def archive(self) -> Path:
        target = self.root / "snapshot.zip"
        with zipfile.ZipFile(target, "w") as archive:
            for path in self.source.rglob("*"):
                if path.is_file():
                    archive.write(path, f"run/{BUILD_DIRECTORY}/website/{path.relative_to(self.source).as_posix()}")
        return target

    def test_number_divs_stay_paired_with_their_labels_and_navigation_is_ignored(self) -> None:
        parser = website.PageParser()
        parser.feed('<h1>Our factory</h1><div class="stat-number"><span>24000</span>+</div><p>㎡ manufacturing area</p>'
                    '<div class="card-tit">12.7</div><p>tons per day</p>'
                    '<div role="navigation"><div><p>MENU</p></div><p>MORE MENU</p></div>'
                    '<p>After navigation.</p><div class="counter"><span>80+</span></div><p>countries</p>')
        parser.flush()
        text = "\n".join(unit["text"] for unit in website.sections(parser.blocks))
        self.assertIn("24000+\n㎡ manufacturing area\n12.7\ntons per day", text)
        self.assertIn("After navigation.\n80+\ncountries", text)
        self.assertNotIn("MENU", text)

    def test_zip_import_preserves_published_identity_hash_and_source_date_without_fetching(self) -> None:
        original = self.snapshot([("https://www.example.com", '<title>Factory</title><h1>Factory</h1>'
                                  '<div class="metric-number">24000+</div><p>square metres of manufacturing area.</p>'
                                  '<p>We manufacture several product families and provide technical documentation.</p>')])[0]
        old_id = f"web-{short_hash('https://www.example.com/', 16)}"
        known = {old_id: {**original, "page_id": old_id, "url": "https://www.example.com/",
                         "fetched_at": "2026-09-01T15:00:00+08:00"}}
        with patch.object(website, "fetch", side_effect=AssertionError("network must not be used")):
            report = website.import_snapshot(self.archive(), self.config, self.store, known, reparse=True)
        self.assertEqual(report["imported"], 1)
        self.assertEqual(set(known), {old_id})
        self.assertEqual(known[old_id]["fetched_at"], original["fetched_at"])
        self.assertEqual(known[old_id]["html_sha256"], original["html_sha256"])
        record = json.loads((self.store / "units" / f"{old_id}.json").read_text())
        self.assertEqual(record["url"], "https://www.example.com/")
        self.assertIn("24000+", record["units"][0]["text"])
        self.assertEqual(hashlib.sha256((self.store / "raw" / f"{original['html_sha256'][:16]}.html").read_bytes()).hexdigest(),
                         original["html_sha256"])

    def test_archive_titles_or_body_classes_mark_nested_listings(self) -> None:
        self.snapshot([("https://www.example.com/news/company-news", '<title>Company News Archives - Example</title>'
                        '<h1>Company News</h1><p>Lists of published stories and links to their articles.</p>'),
                       ("https://www.example.com/product/ball-valves", '<title>Ball Valves</title><body class="archive tax-product">'
                        '<h1>Ball Valves</h1><p>Lists of products and links to each specification.</p></body>')])
        pages = {}
        website.import_snapshot(self.source, self.config, self.store, pages, reparse=True)
        self.assertTrue(all(p["is_listing"] and p["kind"] == "listing" for p in pages.values()))
        self.assertFalse(website.is_listing_page("How to archive inspection records - Example"))

    def test_save_restore_index_does_not_resurrect_stale_slash_alias(self) -> None:
        self.root.mkdir(exist_ok=True)
        source, target = self.root / "source-pages.json", self.root / "vault-pages.json"
        old = {"page_id": "web-old", "url": "https://www.example.com", "fetched_at": "2026-11-13"}
        current = {"page_id": "web-current", "url": "https://www.example.com/", "fetched_at": "2026-11-19"}
        source.write_text(json.dumps([current]), encoding="utf-8")
        target.write_text(json.dumps([old, current]), encoding="utf-8")
        self.assertTrue(merge_pages(source, target))
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), [current])
        self.assertFalse(merge_pages(source, target))

    def test_online_refresh_preserves_published_identity_across_trailing_slash(self) -> None:
        pages = {}
        original = website.record_page(self.store, pages, "https://www.example.com/product/a", "Old",
                                       [{"locator": "section 1", "text": "Old evidence."}], b"old")
        refreshed = website.record_page(self.store, pages, "https://www.example.com/product/a/", "New",
                                        [{"locator": "section 1", "text": "New evidence."}], b"new")
        self.assertEqual(set(pages), {original["page_id"]})
        self.assertEqual(refreshed["url"], original["url"])
        record = json.loads((self.store / "units" / f"{original['page_id']}.json").read_text())
        self.assertEqual(record["units"][0]["text"], "New evidence.")

    def test_old_slash_duplicates_merge_latest_evidence_into_original_identity(self) -> None:
        pages = {}
        first = website.record_page(self.store, pages, "https://www.example.com/product/a", "Old",
                                    [{"locator": "section 1", "text": "Old evidence."}], b"old")
        aliases = {}
        latest = website.record_page(self.store, aliases, "https://www.example.com/product/a/", "New",
                                     [{"locator": "section 1", "text": "New evidence."}], b"new")
        first["fetched_at"], latest["fetched_at"] = "2026-11-13", "2026-11-19"
        pages.update(aliases)
        self.assertEqual(website.merge_duplicate_page_urls(self.store, pages), 1)
        self.assertEqual(set(pages), {first["page_id"]})
        self.assertEqual(pages[first["page_id"]]["html_sha256"], latest["html_sha256"])
        self.assertEqual(pages[first["page_id"]]["url"], first["url"])
        record = json.loads((self.store / "units" / f"{first['page_id']}.json").read_text())
        self.assertEqual(record["item_id"], first["page_id"])
        self.assertEqual(record["units"][0]["text"], "New evidence.")
        self.assertTrue((self.store / "units" / f"{latest['page_id']}.json").is_file())

    def test_invalid_hash_refuses_the_entire_import_before_writing_pages(self) -> None:
        pages = self.snapshot([("https://www.example.com/first", '<h1>First page</h1><p>A useful description.</p>'),
                               ("https://www.example.com/second", '<h1>Second page</h1><p>Another description.</p>')])
        (self.source / "raw" / f"{pages[1]['html_sha256'][:16]}.html").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "哈希不一致"):
            website.import_snapshot(self.source, self.config, self.store, {}, reparse=True)
        self.assertFalse(self.store.exists())

    def test_unregistered_hosts_and_missing_raw_are_not_silently_accepted(self) -> None:
        pages = self.snapshot([("https://other.example.net/", '<p>Not an authorized site.</p>')])
        with self.assertRaisesRegex(ValueError, "域名"):
            website.import_snapshot(self.source, self.config, self.store, {}, reparse=True)
        self.config = {"websites": [{"url": "https://other.example.net/"}]}
        (self.source / "raw" / f"{pages[0]['html_sha256'][:16]}.html").unlink()
        with self.assertRaisesRegex(ValueError, "缺少"):
            website.import_snapshot(self.source, self.config, self.store, {}, reparse=True)

    def test_import_cannot_overwrite_an_existing_different_url_by_reusing_its_id(self) -> None:
        page = self.snapshot([("https://www.example.com/new", '<h1>New</h1><p>New content.</p>')])[0]
        existing = {page["page_id"]: {**page, "url": "https://www.example.com/unrelated"}}
        with self.assertRaisesRegex(ValueError, "编号.*冲突"):
            website.import_snapshot(self.source, self.config, self.store, existing, reparse=True)
        self.assertFalse(self.store.exists())

    def test_exact_repeated_sections_keep_one_attributable_copy_and_unique_prose(self) -> None:
        shared = "We provide documented manufacturing and after-sales support for all product families."
        pages = {}
        for name, url in (("a", "https://www.example.com/product/a"), ("b", "https://www.example.com/product/b"),
                          ("home", "https://www.example.com/")):
            page_id = f"web-{short_hash(url, 16)}"
            pages[page_id] = {"url": url, "module": website.module_for(url)}
            record = {"item_id": page_id, "url": url, "units": [{"locator": "section 1", "text": name},
                      {"locator": "section 2", "text": shared}]}
            target = self.store / "units" / f"{page_id}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(record), encoding="utf-8")
        removed = website.deduplicate_shared_sections(self.store, pages)
        self.assertEqual(len(removed), 2)
        all_units = [json.loads(p.read_text())["units"] for p in (self.store / "units").glob("*.json")]
        self.assertEqual(sum(u["text"] == shared for units in all_units for u in units), 1)
        self.assertEqual({u["text"] for units in all_units for u in units if u["text"] != shared}, {"a", "b", "home"})

    def test_original_html_and_offline_parse_record_survive_save_restore(self) -> None:
        self.snapshot([("https://www.example.com/", '<h1>Factory</h1><p>Manufacturing documentation.</p>')])
        website.import_snapshot(self.source, self.config, self.store, {}, reparse=True)
        vault = self.root / "vault"
        save(self.root / "run", vault)
        raw = next((vault / WEBSITE / "raw").glob("*.html"))
        self.assertIn(b"Manufacturing", raw.read_bytes())
        self.assertTrue((vault / WEBSITE / "parse-report.json").is_file())
        fresh = self.root / "fresh-run"
        restore(fresh, vault)
        self.assertEqual((fresh / BUILD_DIRECTORY / "website" / "raw" / raw.name).read_bytes(), raw.read_bytes())

    def test_animated_counter_placeholders_read_target_attribute(self) -> None:
        html = (
            "<html><body>"
            '<h3><span class="odometer" data-count="18">00</span>+</h3><p>Years</p>'
            '<h3><span class="odometer" data-count="98">00</span>%</h3><p>Retention</p>'
            '<p>Clients: <span class="purecounter" data-purecounter-end="232"></span></p>'
            '<div class="elementor-counter-number" data-to-value="1,200">0</div>'
            '<table><tr><th>Capacity</th><td><span data-count="500">0</span> units</td></tr></table>'
            '<button data-count="3">Comments</button>'
            "</body></html>"
        )
        parser = website.PageParser()
        parser.feed(html)
        parser.flush()
        texts = [t for _, t in parser.blocks]
        self.assertIn("18+", texts)
        self.assertIn("98%", texts)
        self.assertIn("Clients: 232", texts)
        self.assertIn("1,200", texts)
        self.assertTrue(any("<td>500 units</td>" in t for tag, t in parser.blocks if tag == "table"))
        self.assertNotIn("00+", texts)
        self.assertNotIn("00%", texts)

    def test_merge_pages_deduplicates_slash_aliases_and_prefers_source_on_tie(self) -> None:
        from kb_state import merge_pages
        target = self.root / "vault-pages.json"
        source = self.root / "build-pages.json"
        target.write_text(json.dumps([
            {"page_id": "web-2222222222222222", "url": "https://www.example.com/about", "fetched_at": "2026-11-20T10:00:00+08:00"},
            {"page_id": "web-1111111111111111", "url": "https://www.example.com/about/", "fetched_at": "2026-11-19T10:00:00+08:00"},
        ]), encoding="utf-8")
        source.write_text(json.dumps([
            {"page_id": "web-1111111111111111", "url": "https://www.example.com/about/", "fetched_at": "2026-11-20T10:00:00+08:00"},
        ]), encoding="utf-8")
        self.assertTrue(merge_pages(source, target))
        merged = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual([p["page_id"] for p in merged], ["web-1111111111111111"])

    def test_crawl_reports_hit_page_limit_and_config_max_pages(self) -> None:
        from unittest import mock

        site_pages = {
            "https://www.example.com/": b"<html><body><h1>Home</h1><p>Welcome text here.</p>"
            b"<a href='/p1'>P1</a><a href='/p2'>P2</a><a href='/p3'>P3</a>"
            b"<a href='/tag/noise'>Noise</a><a href='https://other.com/x'>Ext</a></body></html>",
            "https://www.example.com/p1": b"<html><body><h1>P1</h1><p>Product 1 details.</p></body></html>",
            "https://www.example.com/p2": b"<html><body><h1>P2</h1><p>Product 2 details.</p></body></html>",
            "https://www.example.com/p3": b"<html><body><h1>P3</h1><p>Product 3 details.</p></body></html>",
        }

        def fake_fetch(url: str):
            if url in site_pages:
                return site_pages[url], "text/html; charset=utf-8"
            raise OSError("404")

        self.assertEqual(website._resolve_max_pages(None, {"website_max_pages": 300}), 300)
        self.assertEqual(website._resolve_max_pages(500, {"website_max_pages": 300}), 500)
        self.assertEqual(website._resolve_max_pages(None, {}), website.DEFAULT_MAX_PAGES)

        with mock.patch.object(website, "read_robots", return_value=None), \
             mock.patch.object(website, "fetch", side_effect=fake_fetch):
            pages: dict = {}
            rep_hit = website.crawl(self.config, self.store, pages, max_pages=2, delay=0)
            self.assertEqual(rep_hit["fetched"], 2)
            self.assertTrue(rep_hit["hit_page_limit"])
            self.assertEqual(rep_hit["remaining_urls"], 2)

            pages_full: dict = {}
            rep_ok = website.crawl(self.config, self.store, pages_full, max_pages=10, delay=0)
            self.assertEqual(rep_ok["fetched"], 4)
            self.assertFalse(rep_ok["hit_page_limit"])
            self.assertEqual(rep_ok["remaining_urls"], 0)


AEM_PAGE = (b"<html><head><script src='/scripts/aem.js'></script></head><body><h1>L9Q Laser TV</h1>"
            b"<div class='hero'><div>false</div><div><p>true</p></div><div>style</div><div>grey</div>"
            b"<div>id test2</div><div>title,series,awards</div><div>/product/us/en/laser.json</div>"
            b"<div>background-dynamicMedia</div><div>image</div>"
            b"<p>With 5,000 lumens of brightness, you get clear, vivid images even in well-lit rooms.</p></div></body></html>")


class ScriptBuiltSiteTests(unittest.TestCase):
    """Block-based sites (Adobe AEM and similar) ship settings cells that people never see."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Path(folder.name) / "run" / BUILD_DIRECTORY / "website"
        self.config = {"websites": [{"url": "https://old.example.com/"}]}

    def test_settings_cells_are_dropped_and_prose_kept(self) -> None:
        parser, script_built, dropped = website.parse_html(AEM_PAGE)
        texts = [text for _, text in parser.blocks]
        self.assertTrue(script_built)
        self.assertEqual(dropped, 9)
        self.assertEqual(texts[0], "L9Q Laser TV")
        self.assertIn("With 5,000 lumens of brightness, you get clear, vivid images even in well-lit rooms.", texts)
        self.assertEqual(len(texts), 2)

    def test_template_site_keeps_its_short_cells(self) -> None:
        page = (b"<html><body><h1>Fleece</h1><div>image</div><div>/catalog/fleece</div><div>red,blue</div>"
                b"<div>false</div><p>Our factory produces fleece jackets.</p></body></html>")
        parser, script_built, dropped = website.parse_html(page)
        self.assertFalse(script_built)
        self.assertEqual(dropped, 1)  # Only the lone "false".
        self.assertEqual([t for _, t in parser.blocks],
                         ["Fleece", "image", "/catalog/fleece", "red,blue", "Our factory produces fleece jackets."])

    def test_home_redirect_widens_scope_to_its_path_only(self) -> None:
        from unittest import mock

        body = b"<html><body><h1>Home</h1><p>" + b"ExampleBrand makes laser TVs for home cinema. " * 3 + b"</p>"
        site = {
            "https://old.example.com/": ("https://new.example.com/us/en", body
                                         + b"<a href='/us/en/tv'>TV</a><a href='/uk/en/tv'>UK</a></body></html>"),
            "https://new.example.com/us/en/tv": (None, body + b"</body></html>"),
        }

        def fake_fetch(url: str):
            if url not in site:
                raise OSError("404")
            final, data = site[url]
            if final:
                website._FINAL_URLS[url] = final
            return data, "text/html"

        with mock.patch.object(website, "read_robots", return_value=None), \
             mock.patch.object(website, "fetch", side_effect=fake_fetch):
            pages: dict = {}
            report = website.crawl(self.config, self.store, pages, max_pages=10, delay=0)
        self.assertEqual(report["redirected_sites"], [{"from": "https://old.example.com/", "to": "https://new.example.com/us/en"}])
        self.assertEqual(sorted(p["url"] for p in pages.values()),
                         ["https://new.example.com/us/en", "https://new.example.com/us/en/tv"])
        self.assertEqual(website.load_aliases(self.store), [{"host": "new.example.com", "prefix": "/us/en"}])
        alerts = website.website_alerts(report, 2, 0)
        self.assertTrue(any("跳到别的网址" in a for a in alerts))

    def test_thin_script_page_is_read_again_and_unread_pages_are_flagged(self) -> None:
        from unittest import mock

        shell = b"<html><head><script src='/scripts/aem.js'></script></head><body><div>false</div><h1>Shell</h1></body></html>"
        rendered = (b"<html><body><h1>L9Q</h1><p>" + b"Laser Engine 2.0 gives a bright, sharp picture. " * 12
                    + b"</p></body></html>")

        class FakeRenderer:
            kind, problem, started = "browser", "", True

            def __init__(self, works: bool) -> None:
                self.works = works

            def start(self):
                return self.kind

            def render(self, url):
                return (rendered, url) if self.works else None

        with mock.patch.object(website, "read_robots", return_value=None), \
             mock.patch.object(website, "fetch", return_value=(shell, "text/html")):
            pages: dict = {}
            report = website.crawl(self.config, self.store, pages, max_pages=1, delay=0, renderer=FakeRenderer(True))
            self.assertEqual(report["rendered"], {"browser": 1})
            self.assertEqual(next(iter(pages.values()))["read_by"], "browser")
            self.assertEqual(report["needs_browser"], [])

            pages = {}
            report = website.crawl(self.config, self.store, pages, max_pages=1, delay=0, renderer=None)
        self.assertEqual(len(report["needs_browser"]), 1)
        alert = " ".join(website.website_alerts(report, 0, 1))
        self.assertIn("浏览器现拼", alert)
        self.assertIn("知识库专员", alert)

    def test_sitemap_raises_the_default_limit(self) -> None:
        from unittest import mock

        listed = [f"https://old.example.com/p{i}" for i in range(200)]
        with mock.patch.object(website, "read_robots", return_value=mock.Mock(can_fetch=lambda *a: True)), \
             mock.patch.object(website, "sitemap_urls", return_value=listed), \
             mock.patch.object(website, "fetch", side_effect=OSError("offline")):
            report = website.crawl(self.config, self.store, {}, max_pages=150, delay=0, auto_limit=True)
        self.assertEqual(report["sitemap_pages"], 200)
        self.assertEqual(report["max_pages"], 230)

    def test_primary_language_only_skips_other_languages_and_sizes_auto_limit(self) -> None:
        from unittest import mock

        home_html = (
            b'<html lang="en-US"><body><h1>Industrial Valves</h1>'
            b'<a href="/products/gate">Gate</a>'
            b'<a href="/fr/products/gate">FR</a>'
            b'<a href="/zh-cn/products/gate">ZH</a>'
            b'<a href="/id/12345">Numeric ID</a>'
            b'<a href="/id/products/gate">Indonesian</a>'
            b'</body></html>'
        )
        page_html = b'<html lang="en-US"><body><p>Valve technical specifications and pressure ratings.</p></body></html>'
        listed = [
            "https://old.example.com/products/gate",
            "https://old.example.com/es/products/gate",
            "https://old.example.com/de/products/gate",
            "https://old.example.com/ru/products/gate",
        ]

        def fake_fetch(url: str) -> tuple[bytes, str]:
            return (home_html if url.rstrip("/") == "https://old.example.com" else page_html), "text/html"

        pages: dict = {}
        with mock.patch.object(website, "read_robots", return_value=mock.Mock(can_fetch=lambda *a: True)), \
             mock.patch.object(website, "sitemap_urls", return_value=listed), \
             mock.patch.object(website, "fetch", side_effect=fake_fetch):
            report = website.crawl(self.config, self.store, pages, max_pages=150, delay=0, auto_limit=True)
        fetched_urls = {p["url"] for p in pages.values()}
        self.assertIn("https://old.example.com/products/gate", fetched_urls)
        self.assertIn("https://old.example.com/id/12345", fetched_urls)
        for bad in ("/fr/", "/zh-cn/", "/es/", "/de/", "/ru/", "/id/products/"):
            self.assertFalse(any(bad in u for u in fetched_urls), f"should skip {bad}: {fetched_urls}")
        self.assertEqual(report["sitemap_pages"], 1)
        self.assertEqual(report["skipped_other_lang"], 6)
        self.assertTrue(website.is_other_language("https://old.example.com/en/about", "zh"))
        self.assertFalse(website.is_other_language("https://old.example.com/zh-cn/about", "zh"))

    def test_outside_reader_never_gets_local_addresses(self) -> None:
        self.assertFalse(website.public_host("127.0.0.1"))
        self.assertFalse(website.public_host("localhost"))
        self.assertFalse(website.public_host("192.168.1.8"))
        self.assertTrue(website.public_host("www.example.com"))

    def test_parse_html_reads_data_original_for_lazy_images(self) -> None:
        html_bytes = (
            b'<html><body><p>Product</p>'
            b'<img src="data:image/svg+xml,%3Csvg%3E%3C/svg%3E" data-original="https://example.com/a.webp" alt="A">'
            b'</body></html>'
        )
        parser, _, _ = website.parse_html(html_bytes)
        self.assertEqual(len(parser.images), 1)
        self.assertEqual(parser.images[0][1], "https://example.com/a.webp")

    def test_kb_state_saves_restores_and_self_heals_website_picture_assets(self) -> None:
        import kb_state

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run1, vault, run2 = root / "run1", root / "vault", root / "run2"
            b1 = run1 / "04_知识库构建"
            (b1 / "website").mkdir(parents=True)
            (b1 / "assets").mkdir(parents=True)
            (b1 / "assets" / "img-web01.webp").write_bytes(b"WEBP1")
            (b1 / "website" / "pictures.json").write_text(
                json.dumps({"web-1": [{"id": "img-web01.webp", "alt": "A", "section": 1}]}),
                encoding="utf-8",
            )
            kb_state.save(run1, vault)
            self.assertTrue((vault / kb_state.STATE / "extracted-assets" / "img-web01.webp").is_file())

            # Normal restore into a fresh run recovers website asset from extracted-assets.
            kb_state.restore(run2, vault)
            self.assertTrue((run2 / "04_知识库构建" / "assets" / "img-web01.webp").is_file())

            # Legacy vault self-heal: extracted-assets lacks the file, but 90_素材 + picture-names.json has it.
            (vault / kb_state.STATE / "extracted-assets" / "img-web01.webp").unlink()
            media_file = vault / "03_正式知识" / "90_素材" / "官网图片" / "首页" / "官网-图1.webp"
            media_file.parent.mkdir(parents=True, exist_ok=True)
            media_file.write_bytes(b"WEBP1")
            (vault / kb_state.STATE / "picture-names.json").write_text(
                json.dumps({"img-web01.webp": {"file": "官网图片/首页/官网-图1.webp", "named_by": "rule"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            run3 = root / "run3"
            kb_state.restore(run3, vault)
            self.assertTrue((run3 / "04_知识库构建" / "assets" / "img-web01.webp").is_file())


if __name__ == "__main__":
    unittest.main()
