from __future__ import annotations

import sys
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from source_fidelity import collect_reviews, literal_dimensions, merged_sheet_table, reviewed_units  # noqa: E402
from kb_common import BUILD_DIRECTORY, sha256_file, write_json  # noqa: E402
from verify_kb import squeeze  # noqa: E402
from extract_blocks import configured_route  # noqa: E402


class SourceFidelityTests(unittest.TestCase):
    def test_markdown_short_labels_do_not_become_garbled(self):
        from guard_blocks import garbled
        for text in ('TIP:', '### TIP:', '（图一） （图二）', '- （图一） （图二）',
                     '| A | B |\n| --- | --- |\n| 1 | 2 |'):
            with self.subTest(text=text):
                self.assertFalse(garbled(text))
        for text in ('### @@@�@@', '- @@�@@', '### ', '| --- | --- |'):
            with self.subTest(text=text):
                self.assertTrue(garbled(text))

    def test_read_only_aliases_use_only_hash_matched_sanitized_copies(self):
        from render_kb import ALIAS_FOLDER, alias_link
        from kb_common import path_uri
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package, old = root / 'package', root / 'old-aliases'
            package.mkdir()
            old.mkdir()
            for suffix in ('.pdf', '.docx', '.xls'):
                source = package / ('sensitive-original' + suffix)
                source.write_bytes(b'approved original bytes')
                alias = old / ('clean' + suffix)
                alias.write_bytes(source.read_bytes())
                route = {'package': str(package), 'path': source.name, 'source_hash': sha256_file(source)}
                self.assertEqual(alias_link(route, 'clean', True, [str(old)]), path_uri(alias))
                alias.write_bytes(b'changed old copy')
                self.assertEqual(alias_link(route, 'clean', True, [str(old)]), '')
                self.assertEqual(alias.read_bytes(), b'changed old copy')
                self.assertEqual(source.read_bytes(), b'approved original bytes')
            self.assertFalse((package / ALIAS_FOLDER).exists())

    def test_read_only_package_never_creates_or_replaces_original_aliases(self):
        from render_kb import ALIAS_FOLDER, alias_link
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp)
            (package / 'original.docx').write_bytes(b'original')
            route = {'package': str(package), 'path': 'original.docx'}
            self.assertEqual(alias_link(route, 'clean', read_only=True), '')
            self.assertFalse((package / ALIAS_FOLDER).exists())
            alias = package / ALIAS_FOLDER / 'clean.docx'
            alias.parent.mkdir(parents=True)
            alias.write_bytes(b'unrelated existing file')
            self.assertEqual(alias_link(route, 'clean', read_only=True), '')
            self.assertEqual(alias.read_bytes(), b'unrelated existing file')

    def make_review_fixture(self, root):
        out = root / 'run'
        build = out / BUILD_DIRECTORY
        build.mkdir(parents=True)
        package = root / 'package'
        package.mkdir()
        source = package / 'original.docx'
        source.write_bytes(b'original source')
        image = build / 'raw-image.png'
        image.write_bytes(b'original page image')
        record = {'locator': 'image 2', 'text': '123.4mm', 'reviewed_by': 'independent Agent',
                  'source_sha256': sha256_file(source), 'image_sha256': sha256_file(image),
                  'image_file': str(image)}
        write_json(build / 'routes.json', {'sample': {'package': str(package), 'path': source.name,
                   'source_hash': sha256_file(source)}})
        patch_file = out / 'patch.json'
        write_json(patch_file, {'sample': [record]})
        return out, build, source, record, patch_file

    def test_collect_checks_evidence_and_makes_portable_backed_up_reviews(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, build, source, record, patch_file = self.make_review_fixture(Path(tmp))
            self.assertEqual(collect_reviews(out, [patch_file])['added'], 1)
            self.assertFalse((build / 'reviewed-pages.json').exists())
            collect_reviews(out, [patch_file], apply=True)
            saved = json.loads((build / 'reviewed-pages.json').read_text(encoding='utf-8'))['sample'][0]
            self.assertFalse(Path(saved['image_file']).is_absolute())
            self.assertEqual(sha256_file(build / saved['image_file']), record['image_sha256'])
            record['text'] = '123.5mm'
            write_json(patch_file, {'sample': [record]})
            with self.assertRaisesRegex(ValueError, 'Already reviewed'):
                collect_reviews(out, [patch_file], apply=True)
            self.assertEqual(collect_reviews(out, [patch_file], apply=True, replace_reviewed=True)['replaced'], 1)
            self.assertEqual(len(list(build.glob('reviewed-pages.before-collect-*.bak'))), 1)
            self.assertEqual(source.read_bytes(), b'original source')

    def test_collect_fails_without_mutation_on_stale_source_or_conflicting_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, build, source, record, patch_file = self.make_review_fixture(Path(tmp))
            conflicting = out / 'conflicting.json'
            write_json(conflicting, {'sample': [{**record, 'text': '999mm'}]})
            with self.assertRaisesRegex(ValueError, 'Conflicting review patches'):
                collect_reviews(out, [patch_file, conflicting], apply=True)
            source.write_bytes(b'changed source')
            with self.assertRaisesRegex(ValueError, 'Changed reviewed source'):
                collect_reviews(out, [patch_file], apply=True)
            self.assertFalse((build / 'reviewed-pages.json').exists())

    def test_explicit_photo_exclusion_retracts_wrong_text_but_keeps_review_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, build, source, record, patch_file = self.make_review_fixture(Path(tmp))
            record.update(text='', exclude_kind='no_source_text', excluded_reason='Photo has no dimension labels')
            write_json(patch_file, {'sample': [record]})
            self.assertEqual(collect_reviews(out, [patch_file], apply=True)['excluded'], 1)
            result = reviewed_units(build, 'sample', sha256_file(source), [
                {'locator': 'image 1', 'text': 'keep'}, {'locator': 'image 2 check', 'text': 'wrong dimensions'}])
            self.assertEqual([u['text'] for u in result], ['keep', ''])
            self.assertEqual(result[1]['review_exclusion'], 'no_source_text')
            self.assertTrue((build / json.loads((build / 'reviewed-pages.json').read_text(encoding='utf-8'))['sample'][0]['image_file']).exists())
            record['text'] = 'not empty'
            write_json(patch_file, {'sample': [record]})
            with self.assertRaisesRegex(ValueError, 'Invalid reviewed exclusion'):
                collect_reviews(out, [patch_file], apply=True, replace_reviewed=True)

    def test_existing_page_review_stays_separate_from_platform_body(self):
        from extract_blocks import document_blocks
        with tempfile.TemporaryDirectory() as tmp:
            out, build, source, record, patch_file = self.make_review_fixture(Path(tmp))
            record.update(locator='page 2', text='Human reviewed transcript')
            write_json(patch_file, {'sample': [record]})
            collect_reviews(out, [patch_file], apply=True)
            platform = {'locator': 'page 2 ocr', 'engine': None, 'text': 'Platform full-page body'}
            units = reviewed_units(build, 'sample', sha256_file(source), [
                {'locator': 'page 2 col 1', 'text': 'Native text must not be mixed'}, platform])
            blocks = document_blocks('doc', 'sample', units)
            self.assertEqual([b['locator'] for b in blocks], ['page 2 ocr', 'page 2 review'])
            self.assertEqual([b['text'] for b in blocks], [platform['text'], record['text']])
            self.assertTrue(blocks[1]['reviewed_supplement'])
            self.assertEqual([b['group'] for b in blocks], ['第 2 页', '第 2 页'])

    def test_complete_adoption_does_not_reappend_generated_figure_descriptions(self):
        from extract_blocks import reviewed_source_units
        with tempfile.TemporaryDirectory() as tmp:
            out, build, source, record, patch_file = self.make_review_fixture(Path(tmp))
            record.update(locator='page 2', text='Words visible on the original page', adopted=True,
                          note='Compared every source word and rejected generated image captions')
            write_json(patch_file, {'sample': [record]})
            write_json(build / 'reducto-units' / 'sample.json', {'figures': {'2': ['Invented YFAY model'],
                                                                          '3': ['Unreviewed page caption']}})
            collect_reviews(out, [patch_file], apply=True)
            with patch('extract_blocks.load_units', return_value=[
                    {'locator': 'page 2 ocr', 'engine': 'reducto', 'text': 'Machine draft'}]):
                units = reviewed_source_units(build, 'sample', sha256_file(source), 'catalog.pdf', [])
            self.assertEqual([u['text'] for u in units], [record['text'], 'Unreviewed page caption'])
            self.assertTrue(units[1]['figure_description'])

    def test_platform_draft_keeps_literal_text_and_rejects_stale_results(self) -> None:
        from render_kb import write_platform_comparison
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            build = run / "build"
            folder = build / "mineru-units"
            folder.mkdir(parents=True)
            path = folder / "a1.json"
            record = {"source": "mineru", "source_hash": "h1", "units": [
                {"locator": "page 1 ocr", "text": "1.76 MPa"},
                {"locator": "page 2 check", "text": "AI addition", "engine": "ai"}]}
            path.write_text(json.dumps(record), encoding="utf-8")
            docs = {"d1": {"doc_id": "d1", "item_id": "a1", "title": "sample", "source_sha256": "h1", "pages": 2}}
            config = {"pdf_comparison": {"mineru_product_ids": ["a1"]}}
            write_platform_comparison(run, build, docs, config, {})
            output = run / "平台提取对比/MinerU/sample.md"
            text = output.read_text(encoding="utf-8")
            self.assertIn("1.76 MPa", text)
            self.assertNotIn("AI addition", text)
            self.assertIn("平台未返回本页正文", text)
            record["source_hash"] = "stale"
            path.write_text(json.dumps(record), encoding="utf-8")
            write_platform_comparison(run, build, docs, config, {})
            self.assertNotIn("1.76 MPa", output.read_text(encoding="utf-8"))

    def test_explicitly_adopted_review_replaces_body_but_preserves_drawing_and_cache(self):
        from extract_blocks import document_blocks
        with tempfile.TemporaryDirectory() as tmp:
            out, build, source, record, patch_file = self.make_review_fixture(Path(tmp))
            record.update(locator='page 2', text='<table><tr><td rowspan="2">B</td><td>0.01</td></tr>'
                          '<tr><td>0.03</td></tr></table>', adopted=True, part='non_drawing',
                          note='Compared the merged cells with the source image; ambiguity retained.')
            write_json(patch_file, {'sample': [record]})
            collect_reviews(out, [patch_file], apply=True)
            cache = build / 'reducto-units' / 'sample.json'
            write_json(cache, {'units': [{'locator': 'page 2 ocr', 'text': 'wrong cells'}]})
            original_cache = cache.read_bytes()
            drawing = {'locator': 'page 2 drawing', 'text': 'Drawing', 'dimension_drawing': True}
            units = reviewed_units(build, 'sample', sha256_file(source), [
                {'locator': 'page 1 ocr', 'text': 'other page'}, drawing,
                {'locator': 'page 2 ocr', 'engine': 'reducto', 'text': 'wrong cells'},
                {'locator': 'page 2 check', 'text': 'old incorrect supplement'},
                {'locator': 'page 2 figure 1', 'text': 'inferred description', 'figure_description': True}])
            self.assertEqual({u['locator'] for u in units}, {'page 1 ocr', 'page 2', 'page 2 drawing'})
            self.assertEqual(next(u['text'] for u in units if u['locator'] == 'page 2'), record['text'])
            self.assertEqual(cache.read_bytes(), original_cache)
            blocks = document_blocks('doc', 'sample', units)
            corrected = next(b for b in blocks if b['locator'] == 'page 2')
            self.assertFalse(corrected['ai_read'])
            self.assertNotIn('reviewed_supplement', corrected)

    def test_adopted_review_hides_stale_ocr_error_but_keeps_unresolved_cus_note(self):
        from render_kb import render_doc
        doc = {"doc_id": "d1", "title": "YFD343H", "tier": "T2", "module": "20_产品介绍",
               "item_id": "sample", "source_sha256": "source-hash"}
        block = {"kind": "text", "group": "第 14 页", "locator": "page 14", "status": "valid",
                 "flags": [], "text": "Corrected transcript", "transcription_review": True}
        notes = {"第 14 页": [
            "⚠ 看图核对：旧OCR错字，以原图为准（P-002-ANM-004）",
            "⚠ 看图核对：等级含义尚待客户确认（P-002-CUS-006）",
        ]}

        rendered = render_doc(doc, [block], "有效", [], {}, {}, page_notes=notes)

        self.assertIn("Corrected transcript", rendered)
        self.assertNotIn("旧OCR错字", rendered)
        self.assertIn("P-002-CUS-006", rendered)

    def test_adoption_requires_evidence_and_is_a_review_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, build, source, record, patch_file = self.make_review_fixture(Path(tmp))
            collect_reviews(out, [patch_file], apply=True)
            record['adopted'] = True
            write_json(patch_file, {'sample': [record]})
            with self.assertRaisesRegex(ValueError, 'Missing reviewed adoption evidence'):
                collect_reviews(out, [patch_file], apply=True, replace_reviewed=True)
            record['note'] = 'Rechecked source image.'
            write_json(patch_file, {'sample': [record]})
            with self.assertRaisesRegex(ValueError, 'Already reviewed'):
                collect_reviews(out, [patch_file], apply=True)
            self.assertEqual(collect_reviews(out, [patch_file], apply=True, replace_reviewed=True)['replaced'], 1)
            self.assertTrue(json.loads((build / 'reviewed-pages.json').read_text(encoding='utf-8'))['sample'][0]['adopted'])

    def test_section_title_prints_once_but_a_later_equal_paragraph_is_kept(self) -> None:
        from render_kb import render_doc
        doc = {"doc_id": "d1", "title": "Word sample", "tier": "T2", "module": "20_产品介绍",
               "item_id": "a1", "source_sha256": "h1"}
        title = "11. OEM / Private Label & Customization"
        base = {"kind": "text", "group": title, "status": "kept", "flags": []}
        blocks = [{**base, "locator": "para 1", "text": title},
                  {**base, "locator": "para 2", "text": "OEM available."}]
        result = render_doc(doc, blocks, "有效", [], {}, {})
        self.assertEqual(result.count(title), 1)
        result = render_doc(doc, blocks + [{**base, "locator": "para 3", "text": title}], "有效", [], {}, {})
        self.assertEqual(result.count(title), 2)

    def test_literal_star_is_equal_to_markdown_escaped_star_during_source_check(self) -> None:
        self.assertEqual(squeeze(r'590*550*1750MM'), squeeze('590*550*1750MM'))
        self.assertNotEqual(squeeze('590*550*1750MM'), squeeze('5905501750MM'))

    def test_reviewed_transcript_requires_matching_source_and_image(self) -> None:
        record = {'source_sha256': 'source-hash', 'image_sha256': 'image-hash',
                  'reviewed_by': 'Agent', 'image_file': 'page.png',
                  'locator': 'page 2', 'text': '1.8GHz'}
        native = [{'locator': 'page 1', 'text': 'cover'}, {'locator': 'page 2 col 1', 'text': '18GHz .'}]
        with patch('source_fidelity.load_json', return_value={'sample': [record]}), \
             patch.object(Path, 'is_file', return_value=True), \
             patch('source_fidelity.sha256_file', return_value='image-hash'):
            result = reviewed_units(Path('build'), 'sample', 'source-hash', native)
            self.assertEqual([u['text'] for u in result], ['cover', '1.8GHz'])
            with self.assertRaisesRegex(ValueError, 'Stale reviewed transcript'):
                reviewed_units(Path('build'), 'sample', 'changed-source', native)
        with patch('source_fidelity.load_json', return_value={'sample': [record]}), \
             patch.object(Path, 'is_file', return_value=True), \
             patch('source_fidelity.sha256_file', return_value='changed-image'):
            with self.assertRaisesRegex(ValueError, 'Missing or changed reviewed image'):
                reviewed_units(Path('build'), 'sample', 'source-hash', native)

    def test_reviewed_image_transcript_replaces_only_its_image_unit(self) -> None:
        record = {'source_sha256': 'source-hash', 'image_sha256': 'image-hash',
                  'reviewed_by': 'Agent', 'image_file': 'image.png',
                  'locator': 'image 2', 'text': '图上实际标注'}
        native = [{'locator': 'image 1', 'text': 'keep'},
                  {'locator': 'image 2', 'text': 'wrong transcription'},
                  {'locator': 'image 2 caption', 'text': 'wrong caption'}]
        with patch('source_fidelity.load_json', return_value={'sample': [record]}), \
             patch.object(Path, 'is_file', return_value=True), \
             patch('source_fidelity.sha256_file', return_value='image-hash'):
            result = reviewed_units(Path('build'), 'sample', 'source-hash', native)
        self.assertEqual([(u['locator'], u['text']) for u in result],
                         [('image 1', 'keep'), ('image 2', '图上实际标注')])

    def test_explicit_no_ocr_keeps_image_as_material_and_exclusions_win(self) -> None:
        asset = {"item_id": "image1", "decision": "A", "asset_kind": "image",
                 "display_name": "screen.png", "usable_as_fact": True}
        config = {"no_ocr_items": {"image1": "user says keep as material"}}
        self.assertEqual(configured_route(asset, config), {"route": "media", "reason": "media_kept"})
        config["excluded_items"] = {"image1": "do not process"}
        self.assertEqual(configured_route(asset, config), {"route": "skip", "reason": "user_excluded"})

    def test_dimension_asterisks_are_preserved_and_escaped_once(self) -> None:
        source = "590*550*1750MM and 1706.2 * 986.6 * 97.5"
        escaped = r"590\*550\*1750MM and 1706.2 \* 986.6 \* 97.5"
        self.assertEqual(literal_dimensions(source), escaped)
        self.assertEqual(literal_dimensions(escaped), escaped)

    def test_merged_sheet_headers_keep_the_original_geometry(self) -> None:
        source = "| 产品款式 |  |  | 尺寸 |  | 型号 |\n| --- | --- | --- | --- | --- | --- |\n|  |  |  | 屏幕 | 立柱 | RR-21.5XPZ01 |\n|  |  |  | 590*550*1750MM | / | RR-27XPZ01 |\n|  |  |  | 670*550*1850MM | / | RR-32XPZ01 |"
        layout = {
            "rows": [1, 2, 3, 4],
            "columns": [1, 2, 3, 4, 5, 6],
            "merges": ["A1:C1", "D1:E1", "A2:A4"],
            "header_rows": 3,
        }

        result = merged_sheet_table(source, layout)

        self.assertIn('<th colspan="3">产品款式</th>', result)
        self.assertIn('<th colspan="2">尺寸</th>', result)
        self.assertIn('<th rowspan="3">', result)
        self.assertIn("590*550*1750MM", result)
        self.assertNotIn(r"590\*550\*1750MM", result)

    def test_merged_sheet_keeps_html_spans_when_empty_continuation_rows_are_skipped(self) -> None:
        source = "\n".join([
            "| 一级分类 | 产品名称 |",
            "| --- | --- |",
            "| 两相卧螺离心机 LW系列 | LW150 |",
            "|  | LW250 |",
            "|  | LW300 |",
            "| 三相卧螺离心机 LWS系列 |  |",
            "| 油田专用离心机 | / |",
        ])
        layout = {
            "rows": [1, 2, 3, 4, 5, 7],  # row 6 (A5:A6) and row 8 (A7:A8) were blank and skipped
            "columns": [1, 2],
            "merges": ["A2:A4", "A5:A6", "A7:A8", "B7:B8"],
            "header_rows": 1,
        }

        result = merged_sheet_table(source, layout)

        self.assertTrue(result.startswith("<table>"))
        self.assertIn('<td rowspan="3">两相卧螺离心机 LW系列</td>', result)
        self.assertIn("<td>LW250</td>", result)
        self.assertIn("<td>三相卧螺离心机 LWS系列</td>", result)
        self.assertIn("<td>油田专用离心机</td>", result)


if __name__ == "__main__":
    unittest.main()
