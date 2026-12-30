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


if __name__ == "__main__":
    unittest.main()
