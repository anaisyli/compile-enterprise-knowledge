from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import build_progress  # noqa: E402
import kb_common  # noqa: E402


class LightModeStageGuardTests(unittest.TestCase):
    def test_is_light_mode_accepts_build_stage_light(self) -> None:
        self.assertTrue(kb_common.is_light_mode({"build_stage": "light"}))
        self.assertTrue(kb_common.is_light_mode({"curation": {"mode": "light"}, "build_stage": "full"}))
        self.assertFalse(kb_common.is_light_mode({"build_stage": "full"}))

    def test_planned_outputs_excludes_legacy_formal_for_light_and_sources_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            formal_file = run / kb_common.BUILD_DIRECTORY / "vault" / "03_正式知识" / "10_客户知识" / "old.md"
            formal_file.parent.mkdir(parents=True, exist_ok=True)
            formal_file.write_text("# old", encoding="utf-8")
            source_file = run / kb_common.CLEAN_DIRECTORY / "其他" / "doc.md"
            source_file.parent.mkdir(parents=True, exist_ok=True)
            source_file.write_text("# doc", encoding="utf-8")

            for stage in ("sources_only", "light"):
                out = build_progress.planned_outputs(run, stage)
                self.assertIn("02_源资料/10_净化原文/其他/doc.md", out)
                self.assertNotIn("03_正式知识/10_客户知识/old.md", out)

            full_out = build_progress.planned_outputs(run, "full")
            self.assertIn("03_正式知识/10_客户知识/old.md", full_out)

    def test_email_regex_ignores_rf_frequency_specs(self) -> None:
        import guard_blocks
        self.assertIsNone(guard_blocks.EMAIL.search(">40@2G-2.2GHz, >=50@DC-2.6GHz, >=55@690.5-715.5MHz"))
        self.assertIsNotNone(guard_blocks.EMAIL.search("Contact sales@salukitec.com for details"))


if __name__ == "__main__":
    unittest.main()
