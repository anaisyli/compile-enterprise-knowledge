from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_progress  # noqa: E402
import kb_next  # noqa: E402
from test_pipeline import build_package  # noqa: E402


class UnapprovedPackagesTests(unittest.TestCase):
    def test_no_authorization_never_blocks(self) -> None:
        self.assertFalse(build_progress.unapproved_packages({}, {"\\\\h\\s\\p": "a"}))
        self.assertFalse(build_progress.unapproved_packages({"stage_authorization": {"packages": {}}}, {"\\\\h\\s\\p": "a"}))

    def test_changed_digest_blocks(self) -> None:
        config = {"stage_authorization": {"packages": {"\\\\h\\s\\p": "old"}}}
        self.assertTrue(build_progress.unapproved_packages(config, {"\\\\h\\s\\p": "new"}))
        self.assertFalse(build_progress.unapproved_packages(config, {"\\\\h\\s\\p": "old"}))

    def test_mapped_drive_names_the_same_package(self) -> None:
        config = {"drive_mappings": {"K:": "\\\\h\\s"}, "stage_authorization": {"packages": {"\\\\h\\s\\p": "same"}}}
        self.assertFalse(build_progress.unapproved_packages(config, {"K:\\p": "same"}))


class StaleRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.build = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_missing_routes_is_stale(self) -> None:
        self.assertEqual(build_progress.stale_routes(self.build, {}, {}), ["routes.json"])

    def test_missing_or_changed_item_is_stale_unless_excluded(self) -> None:
        (self.build / "routes.json").write_text(json.dumps({"a": {"source_hash": "h1"}, "b": {"source_hash": "old"}}),
                                                encoding="utf-8")
        scope = {"batch_scoped": True, "approved_item_ids": ["a", "b", "c", "d"],
                 "approved_source_hashes": {"a": "h1", "b": "new"}}
        self.assertEqual(build_progress.stale_routes(self.build, scope, {"excluded_items": ["d"]}), ["b", "c"])
        self.assertEqual(build_progress.stale_routes(self.build, {"batch_scoped": False}, {}), [])


class RecommendMethodTests(unittest.TestCase):
    def recommend(self, layout: dict, catalog: bool = False) -> str:
        with mock.patch.object(kb_next, "inspect_pdf_layout", return_value=layout), \
                mock.patch.object(Path, "is_file", return_value=True):
            return kb_next.recommend_method(Path("x.pdf"), ".pdf", catalog)["method"]

    def test_short_datasheet_with_text_layer_uses_mineru(self) -> None:
        layout = {"pages": 2, "landscape_ratio": 0.0, "visual_ratio": 0.5, "native_text": True, "inspected": True}
        self.assertEqual(self.recommend(layout), "mineru")

    def test_brochure_scan_long_or_landscape_stay_with_reducto(self) -> None:
        base = {"pages": 2, "landscape_ratio": 0.0, "visual_ratio": 0.5, "native_text": True, "inspected": True}
        self.assertEqual(self.recommend(base, catalog=True), "reducto")
        self.assertEqual(self.recommend({**base, "native_text": False}), "reducto")
        self.assertEqual(self.recommend({**base, "pages": 8}), "reducto")
        self.assertEqual(self.recommend({**base, "landscape_ratio": 0.5}), "reducto")


class PipelineGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.package, self.text, self.config = build_package(self.root)
        self.out = self.root / "run"
        self.build = self.out / "04_知识库构建"

    def tearDown(self) -> None:
        self.folder.cleanup()

    def run_pipeline(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "run_pipeline.py"), "--package", str(self.package), "--text-dir", str(self.text),
             "--out", str(self.out), "--config", str(self.config), "--images", "none",
             "--tiers", "T1,T2,T3,T4", "--skip-t3-gate", *extra],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_changed_package_after_approval_stops_at_once(self) -> None:
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["stage_authorization"] = {"batch_id": "b1", "packages": {str(self.package): "not-the-current-digest"}}
        self.config.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        result = self.run_pipeline()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("kb_next.py apply-plan", result.stdout)
        self.assertFalse((self.build / "routes.json").exists())

    def test_prepare_ocr_stops_after_triage(self) -> None:
        result = self.run_pipeline("--prepare-ocr")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.build / "routes.json").is_file())
        self.assertNotIn("== guard_blocks.py", result.stdout)
        self.assertNotIn("== verify_kb.py", result.stdout)
        self.assertFalse((self.build / build_progress.VERIFY_REPORT).exists())
        checkpoint = json.loads((self.build / build_progress.PIPELINE_CHECKPOINT).read_text(encoding="utf-8"))
        self.assertNotIn("build_id", checkpoint)
        self.assertNotIn("validated_files", checkpoint)

    def test_publish_stage4_gate_reports_exact_stage_and_mark_stage4_hint(self) -> None:
        import publish_vault  # noqa: E402

        vault = self.root / "vault"
        (vault / "01_工作台").mkdir(parents=True)
        (vault / "05_数据与审核/70_构建状态").mkdir(parents=True)
        (vault / "05_数据与审核/70_构建状态/kb-config.json").write_text(
            json.dumps({"curation": {"mode": "light"}}), encoding="utf-8"
        )
        self.build.mkdir(parents=True, exist_ok=True)
        (self.build / build_progress.VERIFY_REPORT).write_text(
            json.dumps({"verified": True, "build_stage": "sources_only"}), encoding="utf-8"
        )
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg["build_stage"] = "sources_only"
        cfg["curation"] = {"mode": "light"}
        cfg["stage_authorization"] = {"batch_id": "b1", "packages": {str(self.package): "d1"}}
        (self.build / "kb-config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        fake_status = {"stage": "stage4_governance", "stage_name": "阶段 4：自动消化待办并生成内部/客户双网页"}
        with mock.patch.object(kb_next, "detect_status", return_value=fake_status), \
                mock.patch.object(sys, "argv", [
                    "publish_vault.py", "--out", str(self.out), "--vault", str(vault),
                    "--sources-only", "--dry-run",
                ]):
            with self.assertRaises(SystemExit) as ctx:
                publish_vault.main()
        msg = str(ctx.exception)
        self.assertIn("stage4_governance", msg)
        self.assertIn("kb_next.py mark-stage4", msg)


if __name__ == "__main__":
    unittest.main()
