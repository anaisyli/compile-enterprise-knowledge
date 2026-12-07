#!/usr/bin/env python3
"""Tests for express-mode non-defensive writing guidance and direct extracted-draft location links."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


class ExpressWritingTests(unittest.TestCase):
    def run_script(self, script: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / script), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONUTF8": "1"},
            check=False,
        )

    def test_express_pack_and_check_article_links_directly_to_extracted_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "P-010_测试公司知识库"
            (vault / "01_工作台").mkdir(parents=True)
            (vault / "05_数据与审核/70_构建状态").mkdir(parents=True)
            (vault / "05_数据与审核/70_构建状态/kb-config.json").write_text(
                json.dumps(
                    {
                        "company": "测试公司",
                        "express_mode": True,
                        "page_check": {"skip": "极速版暂跳过看图核对，二期可补全"},
                        "style_prefixes": ["X100"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            draft = vault / "02_源资料/10_净化原文/产品画册/产品画册-X100画册.md"
            draft.parent.mkdir(parents=True, exist_ok=True)
            draft.write_text(
                "---\ndoc_id: DOC-X100\n---\n\n# 产品画册-X100画册\n\n## 第 5 页\n\n工作压力 1.6 MPa，材质 316L。\n",
                encoding="utf-8",
            )

            curated = vault / "03_正式知识/10_客户知识/20_产品介绍/产品系列-X100.md"
            curated.parent.mkdir(parents=True, exist_ok=True)
            curated.write_text(
                "---\ndoc_id: KNOW-X100\ntitle: 产品系列-X100\nlayer: 整理层\nstatus: 有效\n---\n\n"
                "# 产品系列-X100\n\n"
                "## 参数\n\n"
                "- X100 支持 1.6 MPa，阀体材质 316L。[[产品画册-X100画册#第 5 页|〔1〕]]\n",
                encoding="utf-8",
            )

            task_dir = vault / "04_文章任务/10_写作记录/2026-12-07-x100"
            task_dir.mkdir(parents=True, exist_ok=True)
            outline = task_dir / "大纲.md"
            outline.write_text(
                "---\n"
                "task_key: 2026-12-07-x100\n"
                f"vault: {vault}\n"
                "writing_skill: test-writer\n"
                "outline_status: 已确认\n"
                "status: 进行中\n"
                "title_or_topic: X100 Valve Specs\n"
                "---\n\n"
                "## 大纲\n- X100 Specs\n\n"
                "## 资料对应\n- X100 Specs -> 产品系列-X100#参数\n",
                encoding="utf-8",
            )

            pack_res = self.run_script("kb_lookup.py", "pack", "--task", str(outline))
            self.assertEqual(pack_res.returncode, 0, pack_res.stdout + pack_res.stderr)
            pack_md = (task_dir / "资料包.md").read_text(encoding="utf-8")
            pack_json = json.loads((task_dir / "资料包.json").read_text(encoding="utf-8"))
            self.assertIn("本知识库为极速版", pack_md)
            self.assertIn("写具体，但交付前核对", pack_md)
            self.assertTrue(pack_json["vault_express_mode"])
            self.assertTrue(pack_json["page_check_skipped"])
            self.assertEqual(pack_json["facts"][0]["source_links"], ["产品画册-X100画册#第 5 页"])

            article = task_dir / "终稿.md"
            article.write_text(
                "# X100 Valve Specs\n\nThe X100 model operates at 1.6 MPa with a 316L body.\n"
                "Our valves suit water treatment plants.\nWe operate 4 factories.\n",
                encoding="utf-8",
            )
            citations = task_dir / "引用表.md"
            citations.write_text(
                "| 文章原文 | 引用 |\n| --- | --- |\n| The X100 model operates at 1.6 MPa with a 316L body. | K1 |\n"
                "| Our valves suit water treatment plants. | K1 |\n| We operate 4 factories. | K1 |\n",
                encoding="utf-8",
            )
            output_md = task_dir / "核对提示.md"
            chk = self.run_script(
                "check_article.py",
                "--article", str(article),
                "--pack", str(task_dir / "资料包.md"),
                "--citations", str(citations),
                "--vault", str(vault),
                "--output", str(output_md),
                "--strict",
            )
            # Non-blocking even under --strict!
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)

            trace_md = (task_dir / "引用追溯.md").read_text(encoding="utf-8")
            check_md = output_md.read_text(encoding="utf-8")
            expected_link = "[[02_源资料/10_净化原文/产品画册/产品画册-X100画册#第 5 页|产品画册-X100画册 · 第 5 页]]"
            for doc in (trace_md, check_md):
                self.assertIn("极速版交付前核对清单", doc)
                section = doc.split("## 极速版交付前核对清单", 1)[1].split("\n## ", 1)[0]
                self.assertIn("提取稿直达：", section)
                self.assertIn(expected_link, section)
                self.assertIn("1.6 MPa", section)
                # A plain count is not a hard fact, but still needs a look in an express vault.
                self.assertIn("4 factories", section)
                # A sentence without models or numbers needs no look at the original.
                self.assertNotIn("water treatment", section)


if __name__ == "__main__":
    unittest.main()
