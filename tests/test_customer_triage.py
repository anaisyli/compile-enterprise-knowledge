from pathlib import Path
import sys
import unittest
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from governance import company_facts
from governance_state import _company_card, _word_evidence


class TriageTests(unittest.TestCase):
    def test_different_events_and_export_countries(self):
        docs = {"doc": dict(doc_id="doc", item_id="x", title="company", tier="T1", file_name="company.md")}
        texts = ["Company was established in 2005.", "first proprietary factory was established in 2010",
                 "The international business division was officially established in 2022",
                 "200+ Excellent employees 100+ Exporting Countries", "200+ employees", "employees 100+ Exporting"]
        blocks = [dict(doc_id="doc", group=f"Section {n}", status="kept", text=t) for n,t in enumerate(texts)]
        sources = {}
        facts = company_facts(blocks, docs, sources)
        self.assertEqual(set(facts["成立年份"]), {"2005"})
        self.assertEqual(set(facts["员工人数"]), {"200+"})
        blocks.append(dict(doc_id="doc", group="About", status="kept", text="公司成立于2012年"))
        sources = {}
        company_facts(blocks, docs, sources)
        q = {"choices": [{"value": "confirm"}, {"value": "revise"}]}
        _company_card(q, sources["成立年份"], {"x":{"display_name":"profile.docx"}}, {})
        self.assertEqual(len(q["evidence"]), 2)
        self.assertEqual(q["choices"][1]["label"], "2012")
        self.assertEqual(q["evidence"][1]["location"], "About")

    def test_word_images_use_versioned_review_ids(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            folder = p/"page-check/pages"
            folder.mkdir(parents=True)
            for n in (1, 4, 8):
                Image.new("RGB", (100+n, 70), "red").save(folder/f"x-0123456789abcdef-i{n}.png")
            rows = _word_evidence(p, None, p, p/"ev", "x", dict(source_hash="0123456789abcdef"),
                                  "file.docx", "内嵌图 1、4、7–8", True)
            self.assertEqual(len(rows), 4)
            self.assertNotIn("imagePath", rows[2])
            for i,n in ((0,1),(1,4),(3,8)):
                with Image.open(p/rows[i]["imagePath"]) as image:
                    self.assertEqual(image.width, 100+n)

    def test_two_real_sources_survive_export(self):
        import json
        from governance_state import export_customer_webpage_json
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            refs = {year: [{"name": key+".docx", "location": "公司简介", "item_id": key,
                            "excerpt": "公司成立于"+year+"年。"}] for year,key in [("2005","a"),("2011","b")]}
            row = {"id":"P-999-CUS-001", "key":"company:成立年份", "row":["成立年份待核对"],
                   "items":[{"sub_id":"P-999-CUS-001.1", "item_id":"", "key":"all", "location":"",
                             "question":"公司的成立年份以哪个为准（2005、2011）", "fact_sources":refs}]}
            (folder/"governance.json").write_text(json.dumps({"CUS":[row]}),"utf8")
            (folder/"routes.json").write_text(json.dumps({k:{"display_name":k+".docx","path":"资料/"+k+".docx"}
                                                        for k in ("a","b")}),"utf8")
            f = export_customer_webpage_json(folder, "batch", [row["id"]])
            q = json.loads(f.read_text("utf8"))["issues"][0]
            self.assertEqual(q["sourceName"], "a.docx；b.docx")
            self.assertEqual(q["sourcePath"], "资料/a.docx；资料/b.docx")
            self.assertEqual(q["sourceLocation"], "公司简介")
            self.assertEqual([e["excerpt"] for e in q["evidence"]],["公司成立于2005年。","公司成立于2011年。"])
            self.assertEqual([v["label"] for v in q["choices"][:2]], ["2005","2011"])

    def test_doc_recovers_original_review_when_conversion_reorders_images(self):
        import json
        from unittest.mock import patch
        from page_check import review_digest
        from kb_common import sha256_file
        from PIL import Image
        from io import BytesIO
        import zipfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "old.doc"
            doc.write_bytes(b"test-original")
            digest = sha256_file(doc)
            route = dict(source_hash=digest, file_root=tmp, path=doc.name)
            folder = root/"page-check"
            folder.mkdir()
            def png(width):
                data = BytesIO()
                Image.new("RGB", (width,100), "blue").save(data, "PNG", compress_level=0)
                return data.getvalue()
            expected = png(175)
            image = root/"old.png"
            image.write_bytes(expected)
            entry = dict(key="k|image 1", unit="image", page=1, reasons=["Word 里的图片"],
                         source_hash=digest, image=str(image), draft=[], item_id="k")
            entry["review_digest"] = review_digest(entry, digest)
            image.unlink()
            entry.pop("key")
            (folder/"results.json").write_text(json.dumps({"k|image 1":entry}),"utf8")
            converted = root/"out.docx"
            def bundle(second):
                with zipfile.ZipFile(converted,"w") as z:
                    z.writestr("word/media/image1.png",png(105))
                    z.writestr("word/media/image2.png",second)
            def recover():
                return _word_evidence(root,None,root,root/"ev","k",route,doc.name,"内嵌图 1",True)[0]
            with patch("office.convert_office", return_value=converted) as convert:
                bundle(expected)
                row = recover()
                with Image.open(root/row["imagePath"]) as result:
                    self.assertEqual(result.width,175)
                bundle(png(120))
                self.assertNotIn("imagePath",recover())
                convert.side_effect = LookupError("needs_libreoffice")
                self.assertNotIn("imagePath",recover())
                convert.reset_mock()
                doc.write_bytes(b"changed")
                self.assertNotIn("imagePath",recover())
                doc.write_bytes(b"test-original")
                (folder/"results.json").unlink()
                self.assertNotIn("imagePath",recover())
                convert.assert_not_called()
