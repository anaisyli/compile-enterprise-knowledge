import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import extend_client  # noqa: E402
import reducto_ocr  # noqa: E402


class FakeExtendApi:
    def __init__(self, chunks: list[dict], *, fail_check: bool = False) -> None:
        self.chunks = chunks
        self.fail_check = fail_check
        self.deleted: list[str] = []

    def check_key(self) -> None:
        if self.fail_check:
            raise extend_client.ExtendError("HTTP 401：invalid api key", "key-online", status=401)

    def upload(self, path: Path) -> str:
        return "file_test_123"

    def submit(self, file_id: str, pages: list[int] | None) -> tuple[str, dict | None]:
        return "pr_test_456", {"id": "pr_test_456", "status": "PROCESSED", "output": {"chunks": self.chunks}, "usage": {"credits": 2}}

    def wait(self, run_id: str, timeout: int) -> dict:
        raise AssertionError("immediate result should skip wait")

    def delete_upload(self, file_id: str) -> str:
        self.deleted.append(file_id)
        return "deleted"


class ExtendTests(unittest.TestCase):
    def test_by_page_splits_text_and_figures_and_skips_page_numbers(self) -> None:
        chunks = [
            {
                "object": "chunk",
                "type": "page",
                "metadata": {"pageRange": {"start": 2, "end": 2}},
                "blocks": [
                    {"type": "text", "content": "Model X200", "page": 2},
                    {"type": "table", "content": "| Size | 20mm |", "page": 2},
                    {"type": "figure", "content": "Photo of X200 valve", "page": 2},
                    {"type": "page_number", "content": "2", "page": 2},
                ],
            },
            {
                "object": "chunk",
                "type": "page",
                "content": "Fallback markdown content",
                "metadata": {"pageRange": {"start": 3, "end": 3}},
                "blocks": [],
            },
        ]
        pages = extend_client.by_page(chunks)
        self.assertEqual(pages[2]["text"], ["Model X200", "| Size | 20mm |"])
        self.assertEqual(pages[2]["figures"], ["Photo of X200 valve"])
        self.assertEqual(pages[3]["text"], ["Fallback markdown content"])

    def test_parse_pages_and_health_check_end_to_end(self) -> None:
        chunks = [{"metadata": {"pageRange": {"start": 2, "end": 2}}, "blocks": [{"type": "text", "content": "SPEC 900", "page": 2}]}]
        api = FakeExtendApi(chunks)
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "sample.pdf"
            extend_client.make_test_pdf(pdf, ["P1", "SPEC 900"])
            result = extend_client.parse_pages(api, pdf, [2])
        self.assertEqual(result["job_id"], "pr_test_456")
        self.assertEqual(result["pages"][2]["text"], ["SPEC 900"])
        self.assertEqual(api.deleted, ["file_test_123"])
        self.assertTrue(extend_client.health_check(parse=False, api=api)["ok"])
        bad = extend_client.health_check(parse=False, api=FakeExtendApi([], fail_check=True))
        self.assertEqual((bad["ok"], bad["failure_type"]), (False, "credential-invalid"))

    def test_resolve_engine_respects_explicit_choice_and_defaults_reducto_then_extend(self) -> None:
        with mock.patch.dict(os.environ, {"REDUCTO_API_KEY": "r-key", "EXTEND_API_KEY": "e-key"}, clear=False):
            self.assertEqual(reducto_ocr.resolve_engine({}), "reducto")
            self.assertEqual(reducto_ocr.resolve_engine({"reducto": {"engine": "extend"}}), "extend")
            self.assertEqual(reducto_ocr.resolve_engine({}, cli_engine="extend"), "extend")
        with mock.patch.dict(os.environ, {"REDUCTO_API_KEY": "", "EXTEND_API_KEY": "e-key"}, clear=False):
            self.assertEqual(reducto_ocr.resolve_engine({}), "extend")
            self.assertEqual(reducto_ocr.resolve_engine({}, cli_engine="reducto"), "reducto")


if __name__ == "__main__":
    unittest.main()
