import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mineru_ocr  # noqa: E402
import kb_next  # noqa: E402
from samples import FILE_PREFIX  # noqa: E402


class MinerUFirstPictures(unittest.TestCase):
    """Single pictures chosen for MinerU: MinerU reads them first, the model checks them afterwards."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.build = self.root / "build"
        self.build.mkdir()
        self.cert = self.root / "微信图片_1.webp"
        from PIL import Image
        Image.new("RGB", (40, 30), "white").save(self.cert, "WEBP")
        self.photo = self.root / "photo.jpg"
        Image.new("RGB", (40, 30), "white").save(self.photo, "JPEG")
        routes = {
            "img-cert": {"route": "hold", "reason": "image_needs_review", "fact_image": True,
                         "source_hash": "h1", "display_name": "微信图片_1.webp"},
            "img-ai": {"route": "hold", "reason": "image_needs_review", "source_hash": "h2",
                       "display_name": "photo.jpg"},
        }
        (self.build / "routes.json").write_text(json.dumps(routes, ensure_ascii=False), encoding="utf-8")
        decisions = {f"{FILE_PREFIX}img-cert": {"method": "mineru"}, f"{FILE_PREFIX}img-ai": {"method": "ai"}}
        (self.build / "sample-decisions.json").write_text(json.dumps(decisions, ensure_ascii=False), encoding="utf-8")
        self.routes, self.decisions = routes, decisions

    def test_only_pictures_chosen_for_mineru_are_sent(self):
        chosen = mineru_ocr.candidates(self.build, {"img-cert": self.cert, "img-ai": self.photo})
        self.assertEqual([c["item_id"] for c in chosen], ["img-cert"])
        self.assertTrue(chosen[0]["picture"])

    def test_formats_mineru_does_not_take_are_sent_as_png_copy(self):
        out = mineru_ocr.picture_upload(self.cert, self.root)
        self.assertEqual(out.suffix, ".png")
        self.assertTrue(self.cert.is_file())  # the original stays as it is
        self.assertEqual(mineru_ocr.picture_upload(self.photo, self.root), self.photo)

    def test_approved_picture_waits_for_mineru_not_for_ai_read(self):
        mineru = self.build / "mineru-units"
        mineru.mkdir()
        config = {"mineru": {"approved": True, "batch_scoped": True, "approved_item_ids": ["img-cert"],
                             "approved_source_hashes": {"img-cert": "h1"}}}
        self.assertEqual(kb_next.missing_ai_read(self.build, config, self.decisions, self.routes, mineru), [])
        pending, _ = kb_next.missing_ocr(self.build, config, self.decisions, self.routes, {}, mineru)
        self.assertEqual(pending, ["img-cert"])
        # Not approved for MinerU: the model has to read it, as before.
        self.assertEqual(kb_next.missing_ai_read(self.build, {}, self.decisions, self.routes, mineru), ["img-cert"])
        (mineru / "img-cert.json").write_text(json.dumps(
            {"source": "mineru", "source_hash": "h1", "units": [{"locator": "page 1 ocr", "text": "注册号 123"}]},
            ensure_ascii=False), encoding="utf-8")
        self.assertEqual(kb_next.missing_ocr(self.build, config, self.decisions, self.routes, {}, mineru)[0], [])


class ModelChecksWhatMinerURead(unittest.TestCase):
    def test_every_mineru_picture_goes_to_the_page_check(self):
        import importlib.util
        if not importlib.util.find_spec("pymupdf"):
            self.skipTest("PyMuPDF is not installed")
        from unittest import mock
        from PIL import Image
        import page_check
        from kb_common import sha256_file
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / "build"
            (build / "mineru-units").mkdir(parents=True)
            cert, photo = root / "微信图片_1.png", root / "logo.png"
            Image.new("RGB", (60, 40), "white").save(cert)
            Image.new("RGB", (60, 40), "gray").save(photo)
            ch, ph = sha256_file(cert), sha256_file(photo)
            routes = {"cert": {"route": "kb", "reason": "image_read", "tier": "T2", "fact_image": True,
                               "source_hash": ch, "display_name": cert.name},
                      "photo": {"route": "kb", "reason": "image_read", "tier": "T2", "source_hash": ph,
                                "display_name": photo.name}}
            (build / "routes.json").write_text(json.dumps(routes, ensure_ascii=False), encoding="utf-8")
            (build / "docs.jsonl").write_text("", encoding="utf-8")
            (build / "mineru-units" / "cert.json").write_text(json.dumps(
                {"source": "mineru", "source_hash": ch,
                 "units": [{"locator": "page 1 ocr", "text": "注册号：56023En00044R0S", "single_picture": True}]},
                ensure_ascii=False), encoding="utf-8")
            # The photo was read by the model, not MinerU: it is not re-checked here.
            (build / "mineru-units" / "photo.json").write_text(json.dumps(
                {"source": "ai", "source_hash": ph, "units": [{"locator": "page 1 ocr", "text": "LOGO", "engine": "ai"}]},
                ensure_ascii=False), encoding="utf-8")
            files = {"cert": {"file": cert, "source_hash": ch}, "photo": {"file": photo, "source_hash": ph}}
            with mock.patch.object(page_check, "package_files", return_value=files):
                page_check.plan(build, [], {}, [])
            todo = [json.loads(line) for line in (build / "page-check" / "todo.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()]
            self.assertEqual([t["key"] for t in todo], ["cert|page 1"])
            self.assertIn("56023En00044R0S", todo[0]["text"])
            self.assertTrue(any("证号" in r for r in todo[0]["reasons"]))

    def test_transparent_picture_is_sent_on_white(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "cert.webp"
            Image.new("RGBA", (20, 20), (0, 0, 0, 0)).save(source, "WEBP", lossless=True)
            out = mineru_ocr.picture_upload(source, Path(tmp))
            with Image.open(out) as image:
                self.assertEqual(image.convert("RGB").getpixel((5, 5)), (255, 255, 255))


if __name__ == "__main__":
    unittest.main()
