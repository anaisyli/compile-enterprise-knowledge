import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doc_similarity as ds


SPEC = ("{model} 水银开关 产品规格书\n额定电压 {volt} V，额定电流 {amp} mA，接触电阻 {ohm} mΩ，工作温度 -{low} ~ {high} ℃。"
        "外壳采用玻璃封装，内部充填惰性气体，触点寿命长，动作角度 {angle} 度，适用于倾斜检测、防倒报警和安防设备。"
        "引脚间距 {pitch} mm，引线长度 {lead} mm，包装方式为编带或散装，每盒 {box} 只，执行标准 企业标准。")


def spec(model, volt="12", amp="50", ohm="200", low="40", high="85", angle="15", pitch="25", lead="300", box="500"):
    return SPEC.format(model=model, volt=volt, amp=amp, ohm=ohm, low=low, high=high, angle=angle,
                       pitch=pitch, lead=lead, box=box)


def make(entries):
    docs, blocks = {}, []
    for doc_id, (name, text, extra) in entries.items():
        docs[doc_id] = {"doc_id": doc_id, "item_id": f"src-{doc_id}", "title": name, "original_name": name,
                        "tier": "T2", "origin": "package", "module": "20_产品介绍", "pages": "1", **extra}
        blocks.append({"doc_id": doc_id, "status": "kept", "text": text})
    return docs, blocks


class DocSimilarity(unittest.TestCase):
    def kinds(self, entries):
        docs, blocks = make(entries)
        return {(g["kind"], tuple(g["docs"])) for g in ds.version_groups(docs, blocks)}

    def test_copy_with_unrelated_name_is_found(self):
        # Names say nothing; only the content matches.
        found = self.kinds({"a": ("SW-2012.pdf", spec("SW-2012"), {}), "b": ("扫描件0031.pdf", spec("SW-2012"), {})})
        self.assertIn(("same", ("a", "b")), found)

    def test_same_name_different_content_is_not_grouped(self):
        other = "公司简介 本公司成立于二〇〇八年，专注传感器研发与制造，拥有多条自动化生产线和检测实验室，产品远销欧美。" * 3
        self.assertEqual(self.kinds({"a": ("SW-1002.pdf", spec("SW-1002"), {}), "b": ("SW-1002 (2).pdf", other, {})}), set())

    def test_sibling_products_on_one_template_are_not_grouped(self):
        found = self.kinds({"a": ("x.pdf", spec("SW-1001"), {}), "b": ("y.pdf", spec("SW-2001", volt="24", lead="150"), {})})
        self.assertEqual(found, set())

    def test_same_figures_new_wording_is_an_edition(self):
        new = spec("SW-2012") + " 新增说明：本版更新了包装图示与订货须知，旧版停止使用。请以本版为准订货。"
        found = self.kinds({"a": ("old.pdf", spec("SW-2012"), {}), "b": ("new.pdf", new, {})})
        self.assertEqual({k for k, _ in found}, {"version"})

    def test_other_language_matches_by_models_figures_and_pages(self):
        cn = spec("BL-QT-Z16") + " 型号 BL-QT-Z16A、BL-QT-Z16B"
        en = ("BL-QT-Z16 infrared carbon dioxide sensor. Rated 12 V, 50 mA, 200 mΩ, -40 ~ 85 ℃, angle 15, pitch 25 mm, lead 300 mm, "
              "500 pcs per box. Models BL-QT-Z16A, BL-QT-Z16B. ") * 2
        found = self.kinds({"a": ("cn.pdf", cn, {"pages": "6"}), "b": ("en.pdf", en, {"pages": "6"})})
        self.assertEqual(found, {("models", ("a", "b"))})

    def test_website_pages_and_unpublished_docs_are_skipped(self):
        found = self.kinds({"a": ("x", spec("SW-2012"), {"origin": "website"}), "b": ("y", spec("SW-2012"), {}),
                            "c": ("z", spec("SW-2012"), {"unpublished": "dedup"})})
        self.assertEqual(found, set())

    def test_certificate_found_by_content_outside_company_module(self):
        cert = "质量管理体系认证证书 证书编号：12345Q6789 有效期至 2028-12-15 符合 ISO 9001:2015 发证机构 CQC"
        sheet = "产品说明书 本产品通过 SGS 检测，符合 ISO 9001 体系，issued by our factory，详见第 3 页。"
        docs, blocks = make({"c": ("微信图片_20251105.jpg", cert, {}), "s": ("BL-LD-A6325.pdf", sheet, {}),
                             "k": ("ISO.pdf", cert, {"module": "10_公司概述"}),
                             "m": ("画册.pdf", cert, {"pages": "40"}),
                             "f": ("05_FAQ常见问题.docx", cert, {"pages": ""}),
                             "h": ("知识手册.pdf", cert * 300, {"pages": ""})})
        self.assertEqual([c["doc_id"] for c in ds.certificate_docs(docs, blocks)], ["c"])

    def test_certificates_of_one_company_are_not_versions(self):
        qms = "质量管理体系认证证书 证书编号 Q123 有效期至 2028-12-15 ISO 9001 发证 CNAS 黄山坤谷空间智能科技有限公司 管理体系覆盖设计生产销售"
        ems = qms.replace("质量", "环境").replace("Q123", "E456").replace("9001", "14001")
        self.assertEqual(self.kinds({"q": ("q.pdf", qms * 2, {}), "e": ("e.pdf", ems * 2, {})}), set())


class PicturesThatReadLikeAPage(unittest.TestCase):
    def test_printed_page_vs_product_shot_vs_photo(self):
        from PIL import Image, ImageDraw
        import screen_sources as ss

        page = Image.new("L", (800, 1100), 255)
        draw = ImageDraw.Draw(page)
        for y in range(80, 1000, 30):  # lines of small letters
            for x in range(60, 740, 14):
                draw.rectangle([x, y, x + 3, y + 8], fill=0)
        product = Image.new("L", (800, 800), 255)
        ImageDraw.Draw(product).rectangle([200, 150, 600, 650], fill=30)  # one solid object on white
        photo = Image.new("L", (800, 600), 90)  # a dim factory photo
        self.assertEqual(ss.text_page_score(page), 1.0)
        self.assertEqual(ss.text_page_score(product), 0.0)
        self.assertEqual(ss.text_page_score(photo), 0.0)


if __name__ == "__main__":
    unittest.main()
