from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import build_progress  # noqa: E402


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class InputDigestCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.package = root / "package"
        self.package.mkdir()
        self.original = self.package / "a.pdf"
        self.original.write_bytes(b"first")
        self.cache = root / "build" / build_progress.INPUT_DIGEST_CACHE
        self.cache.parent.mkdir()
        assets = [{"item_id": "a", "path": "a.pdf", "display_name": "a.pdf", "copy_status": "copied"}]
        self.loader = mock.patch.object(build_progress, "load_package", return_value={"assets": assets})
        self.loader.start()

    def tearDown(self) -> None:
        self.loader.stop()
        self.tmp.cleanup()

    def digest(self, **kwargs) -> str | None:
        result = build_progress.package_input_digests([self.package], **kwargs)
        return next(value for key, value in result.items() if key.endswith("::asset:a"))

    def test_without_cache_matches_cached_result(self) -> None:
        plain = self.digest()
        cached = self.digest(cache_path=self.cache, update_cache=True)
        self.assertEqual(plain, sha(b"first"))
        self.assertEqual(cached, plain)
        self.assertTrue(self.cache.is_file())

    def test_unchanged_file_is_not_read_again(self) -> None:
        self.digest(cache_path=self.cache, update_cache=True)
        with mock.patch.object(build_progress, "sha256_file", side_effect=AssertionError("re-read")):
            self.assertEqual(self.digest(cache_path=self.cache), sha(b"first"))

    def test_changed_file_is_read_again(self) -> None:
        self.digest(cache_path=self.cache, update_cache=True)
        self.original.write_bytes(b"second!")
        stat = self.original.stat()
        os.utime(self.original, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        self.assertEqual(self.digest(cache_path=self.cache, update_cache=True), sha(b"second!"))
        files = json.loads(self.cache.read_text(encoding="utf-8"))["files"]
        self.assertEqual(next(iter(files.values()))[2], sha(b"second!"))

    def test_read_only_caller_does_not_write_cache(self) -> None:
        self.digest(cache_path=self.cache)
        self.assertFalse(self.cache.exists())

    def test_broken_cache_is_ignored(self) -> None:
        self.cache.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.digest(cache_path=self.cache), sha(b"first"))


if __name__ == "__main__":
    unittest.main()
