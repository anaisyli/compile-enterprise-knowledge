#!/usr/bin/env python3
"""A vault and its package copied to another computer: the links follow the package."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from publish_vault import normalized_hash  # noqa: E402


class RelinkTests(unittest.TestCase):
    def test_links_aliases_and_records_follow_the_package(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / "电脑A" / "02_初筛包"
            new = root / "电脑B" / "收到的" / "02_初筛包"
            vault = root / "电脑B" / "P-001_测试知识库"
            (new / "审计记录").mkdir(parents=True)
            (new / "审计记录/package-manifest.json").write_text('{"assets": []}', encoding="utf-8")
            (new / "A-原文保留").mkdir()
            (new / "A-原文保留/给某买家的画册.pdf").write_bytes(b"%PDF")
            with (new / "审计记录/知识库文件对照.csv").open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["知识库名字", "知识库位置", "初筛包里的位置（原名）", "初筛类别", "去向", "资料编号"])
                writer.writerow(["产品画册-春季", "02_源资料/10_净化原文/产品画册/产品画册-春季.md", "A-原文保留/给某买家的画册.pdf", "A", "已入库，有效", "a1"])
            page = vault / "02_源资料/10_净化原文/产品画册/产品画册-春季.md"
            page.parent.mkdir(parents=True)
            old_link = (old / "审计记录/按知识库名字/产品画册-春季.pdf").as_uri()
            outside = "file:///C:/Windows/notepad.exe"
            page.write_text(f"> - 原文件：[打开原件]({old_link})；别处的链接 [x]({outside})\n", encoding="utf-8")
            state = vault / "05_数据与审核/70_构建状态/run-info.json"
            state.parent.mkdir(parents=True)
            state.write_text(json.dumps({"packages": [str(old)]}), encoding="utf-8")
            info = vault / "01_工作台/10_项目基础信息.md"
            info.parent.mkdir(parents=True)
            info.write_text(f"- 客户原始资料路径：{old}\n", encoding="utf-8")
            receipt = vault / "05_数据与审核/50_运行记录/compile-enterprise-knowledge-receipt.json"
            receipt.parent.mkdir(parents=True)
            key = page.relative_to(vault).as_posix()
            receipt.write_text(json.dumps({"files": {key: normalized_hash(page)}}), encoding="utf-8")

            result = subprocess.run([sys.executable, str(ROOT / "scripts/kb_relink.py"), "--vault", str(vault), "--package", str(new)],
                                    capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            text = page.read_text(encoding="utf-8")
            self.assertIn((new / "审计记录/按知识库名字/产品画册-春季.pdf").resolve().as_uri(), text)
            self.assertIn(outside, text)  # Links into anywhere else are left alone.
            alias = new / "审计记录/按知识库名字/产品画册-春季.pdf"
            self.assertTrue(alias.is_file())
            self.assertTrue(alias.samefile(new / "A-原文保留/给某买家的画册.pdf"))
            self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["packages"], [str(new.resolve())])
            self.assertIn(str(new.resolve()), info.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["files"][key], normalized_hash(page))

    def test_links_on_mac_and_linux_keep_their_leading_slash(self) -> None:
        from kb_relink import link_path, moved_link
        self.assertEqual(link_path("file:///Users/xx/%E5%8C%85/a.pdf"), "/Users/xx/包/a.pdf")
        self.assertEqual(link_path("file:///C:/old/%E5%8C%85/a.pdf"), "C:/old/包/a.pdf")
        moved = moved_link("file:///Users/xx/02_%E5%88%9D%E7%AD%9B%E5%8C%85/a.pdf", {"/Users/xx/02_初筛包": Path("/Volumes/new/02_初筛包")})
        self.assertIsNotNone(moved)  # Before, a Mac link never matched its package and stayed pointing at the old place.
        self.assertTrue(moved.endswith("/a.pdf"))
        self.assertIsNone(moved_link("file:///Users/xx/elsewhere/a.pdf", {"/Users/xx/02_初筛包": Path("/Volumes/new/02_初筛包")}))

    def test_check_finds_links_that_do_not_open_here(self) -> None:
        from kb_relink import check_links
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder)
            (vault / "a.md").write_text(f"[打开原件]({(vault / 'gone.pdf').as_uri()}) [[b]] [[不存在]] ![[pic.png|80]]\n", encoding="utf-8")
            (vault / "b.md").write_text("x", encoding="utf-8")
            (vault / "pic.png").write_bytes(b"x")
            report = check_links(vault)
        self.assertEqual((report["file_links"], report["broken"]), (1, 1))
        self.assertEqual((report["wiki_links"], report["wiki_broken"]), (3, 1))

    def test_check_resolves_escaped_aliases_and_ignores_code_examples(self) -> None:
        from kb_relink import check_links
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder)
            (vault / "a.md").write_text(
                r"| [[docs/b\|标签]] | [[b#小节\|小节]] | ![[pic.png\|80]] | [[gone\|标签]] |"
                "\n- `a.md → [[example\\]]`\n",
                encoding="utf-8",
            )
            (vault / "b.md").write_text("## 小节\n", encoding="utf-8")
            (vault / "pic.png").write_bytes(b"x")
            report = check_links(vault)
        self.assertEqual((report["wiki_links"], report["wiki_broken"]), (4, 1))
        self.assertEqual(report["examples"], ["a.md → [[gone]]"])

    def test_check_accepts_explicit_archive_paths_and_rejects_missing_ones(self) -> None:
        from kb_relink import check_links
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "P-001_示例公司知识库"
            arch = vault / "05_数据与审核/60_版本归档/10_正式知识历史/20261118-151601"
            arch.mkdir(parents=True)
            (arch / "00_版本说明.md").write_text("# 版本说明\n", encoding="utf-8")
            (vault / "01_工作台").mkdir(parents=True)
            (vault / "01_工作台/30_版本与变更入口.md").write_text(
                "- 归档：[[P-001_示例公司知识库/05_数据与审核/60_版本归档/10_正式知识历史/20261118-151601/00_版本说明|版本说明]]\n"
                "- 缺失：[[P-001_示例公司知识库/05_数据与审核/60_版本归档/10_正式知识历史/20261118-999999/00_版本说明|缺失]]\n",
                encoding="utf-8",
            )
            report = check_links(vault)
        self.assertEqual((report["wiki_links"], report["wiki_broken"]), (2, 1))
        self.assertEqual(report["examples"], ["01_工作台/30_版本与变更入口.md → [[00_版本说明]]"])


class TestCanonicalPath(unittest.TestCase):
    def test_explicit_drive_mappings_and_unc_normalization(self) -> None:
        from kb_common import canonical_path, load_config, long_path

        mappings = {"k": "//fileserver/share/"}
        self.assertEqual(str(canonical_path(r"K:\初筛包\foo\..\a.pdf", mappings)), r"\\fileserver\share\初筛包\a.pdf")
        self.assertEqual(canonical_path("K:", mappings), Path(r"\\fileserver\share"))
        self.assertEqual(canonical_path("K:\\", mappings), Path(r"\\fileserver\share"))
        self.assertEqual(str(canonical_path(r"\\?\UNC\fileserver\share\doc.pdf")), r"\\fileserver\share\doc.pdf")
        self.assertEqual(load_config(None)["drive_mappings"], {})
        if os.name == "nt":
            self.assertEqual(long_path(r"\\fileserver\share" + "\\" + "a" * 240), r"\\?\UNC\fileserver\share" + "\\" + "a" * 240)

    def test_env_var_and_wnet_and_registry_fallbacks(self) -> None:
        from unittest.mock import patch
        import kb_common

        with patch.dict(os.environ, {"EKB_DRIVE_MAPPINGS": json.dumps({"Z:": r"\\nas01\kb-share"})}):
            self.assertEqual(str(kb_common.canonical_path(r"Z:\项目\资料.pdf")), r"\\nas01\kb-share\项目\资料.pdf")

        with patch.object(kb_common, "_wnet_unc_for_drive", return_value=r"\\fileserver\share"):
            self.assertEqual(str(kb_common.canonical_path(r"Q:\包\a.pdf")), r"\\fileserver\share\包\a.pdf")

        # Elevated / disconnected drive fallback: WNet returns "", Path.resolve() keeps Q:\, registry catches it.
        with patch.object(kb_common, "_wnet_unc_for_drive", return_value=""), \
             patch.object(kb_common, "_registry_unc_for_drive", return_value=r"\\fileserver\share"):
            self.assertEqual(str(kb_common.canonical_path(r"Q:\包\b.pdf")), r"\\fileserver\share\包\b.pdf")

    def test_path_uri_turns_mapped_drive_into_obsidian_unc_uri(self) -> None:
        from kb_common import path_uri

        self.assertEqual(
            path_uri(r"K:\中文 资料\a.pdf", {"K:": r"\\fileserver\share"}),
            "file:///%5C%5Cfileserver/share/%E4%B8%AD%E6%96%87%20%E8%B5%84%E6%96%99/a.pdf",
        )

    def test_check_links_flags_missing_original_links(self) -> None:
        from kb_relink import check_links

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "P-001_测试知识库"
            local_ok = vault / "02_源资料" / "10_净化原文" / "公司介绍" / "公司介绍-正常.md"
            local_miss = vault / "02_源资料" / "10_净化原文" / "公司介绍" / "公司介绍-缺链.md"
            web_page = vault / "02_源资料" / "10_净化原文" / "官网页面" / "公司与服务" / "官网-首页.md"
            dummy_orig = Path(tmp) / "orig.docx"
            dummy_orig.write_text("x", encoding="utf-8")
            for p in (local_ok, local_miss, web_page):
                p.parent.mkdir(parents=True, exist_ok=True)
            local_ok.write_text(f"> - 原文件：[打开原件]({dummy_orig.as_uri()})；在初筛包里\n", encoding="utf-8")
            local_miss.write_text("> - 原文件：在初筛包 `02_初筛记录` 里\n", encoding="utf-8")
            web_page.write_text("> **来源**：官网页面\n", encoding="utf-8")

            report = check_links(vault)
            self.assertEqual(report["broken"], 0)
            self.assertEqual(report["missing_originals"], 1)
            self.assertTrue(any("公司介绍-缺链.md" in e for e in report["examples"]))

    def test_check_links_ignores_nested_square_brackets_in_chemical_names(self) -> None:
        from kb_relink import check_links

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "P-001_test-vault"
            page = vault / "02_源资料" / "10_净化原文" / "chemistry.md"
            target = vault / "known-note.md"
            page.parent.mkdir(parents=True)
            target.write_text("# Known note\n", encoding="utf-8")
            page.write_text(
                "Valid [[known-note]] link. Chemical name [4-[[4-anilino-1-naphthyl] "
                "[4-(dimethylamino)phenyl] methylene]. Code `[[example]]`.\n",
                encoding="utf-8",
            )

            report = check_links(vault)

            self.assertEqual(report["wiki_links"], 1)
            self.assertEqual(report["wiki_broken"], 0)

    def test_load_config_derives_own_terms_and_domains(self) -> None:
        from kb_common import load_config

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "kb-config.json"
            cfg_path.write_text(json.dumps({
                "company": "旺实",
                "website": "https://www.wanshistone.net/",
                "websites": [{"url": "https://wanshistone.net/en", "role": "primary"}],
            }, ensure_ascii=False), encoding="utf-8")
            cfg = load_config(cfg_path)
            self.assertIn("旺实", cfg["own_terms"])
            self.assertEqual(cfg["own_domains"], ["wanshistone.net"])

    def test_attach_csv_open_links_is_idempotent(self) -> None:
        from kb_relink import attach_csv_open_links

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "P-001_测试知识库"
            csv_file = vault / "03_正式知识" / "90_素材" / "00_素材清单.csv"
            idx_file = vault / "03_正式知识" / "90_素材" / "00_素材索引.md"
            ov_file = vault / "01_工作台" / "00_知识库总览.md"
            for p in (csv_file, idx_file, ov_file):
                p.parent.mkdir(parents=True, exist_ok=True)
            csv_file.write_text("col\n1\n", encoding="utf-8")
            idx_file.write_text("请打开 [[03_正式知识/90_素材/00_素材清单.csv|00_素材清单.csv]]。\n", encoding="utf-8")
            ov_file.write_text("- 建站用表格：[[03_正式知识/90_素材/00_素材清单.csv|素材清单]]\n", encoding="utf-8")

            changed = attach_csv_open_links(vault, False)
            self.assertEqual(len(changed), 2)
            txt = idx_file.read_text(encoding="utf-8")
            self.assertIn("（[用表格软件打开](file:///", txt)
            self.assertEqual(attach_csv_open_links(vault, False), [])


if __name__ == "__main__":
    unittest.main()
