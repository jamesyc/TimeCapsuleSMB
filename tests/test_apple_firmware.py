from __future__ import annotations

import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.transport.http import HttpError

from timecapsulesmb.apple_firmware import (
    APPLE_FIRMWARE_CATALOG_URL,
    CatalogEntryError,
    FlashAnalysisError,
    TemplateDownloadError,
    download_firmware_template_to_cache,
    firmware_template_cache_path,
    load_apple_firmware_catalog,
    resolve_firmware_template_candidates,
)


class AppleFirmwareTests(unittest.TestCase):
    def test_cache_path_sanitizes_dot_dot_components(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)

            path = firmware_template_cache_path(
                cache_dir=cache_dir,
                product_id="..",
                version="..",
                url="https://example.invalid/../firmware.basebinary",
            )

        self.assertNotIn("..", path.relative_to(cache_dir).parts)
        self.assertEqual(path.parent.name, "device")
        self.assertTrue(path.name.startswith("device-"))

    def test_bad_download_preserves_and_uses_a_good_catalog(self) -> None:
        valid = plistlib.dumps({"firmwareUpdates": [{"version": "old"}]})
        for download in (b"<partial", plistlib.dumps({}), plistlib.dumps({"firmwareUpdates": {}}), HttpError("short body")):
            with self.subTest(download=download), tempfile.TemporaryDirectory() as tmp:
                cache = Path(tmp)
                path = cache / "version.xml"
                path.write_bytes(valid)
                kwargs = {"side_effect": download} if isinstance(download, Exception) else {"return_value": download}
                with mock.patch("timecapsulesmb.apple_firmware.http_get", **kwargs):
                    self.assertEqual(load_apple_firmware_catalog(cache_dir=cache), [{"version": "old"}])
                self.assertEqual(path.read_bytes(), valid)
                self.assertEqual(list(cache.iterdir()), [path])

    def test_bad_download_without_a_good_cache_fails(self) -> None:
        for cached in (None, b"<broken", plistlib.dumps({})):
            for downloaded in (b"<partial", plistlib.dumps({}), HttpError("short body")):
                with self.subTest(cached=cached, downloaded=downloaded), tempfile.TemporaryDirectory() as tmp:
                    cache = Path(tmp)
                    path = cache / "version.xml"
                    if cached is not None:
                        path.write_bytes(cached)
                    kwargs = {"side_effect": downloaded} if isinstance(downloaded, Exception) else {"return_value": downloaded}
                    with mock.patch("timecapsulesmb.apple_firmware.http_get", **kwargs):
                        with self.assertRaises(FlashAnalysisError):
                            load_apple_firmware_catalog(cache_dir=cache)
                    self.assertEqual(path.read_bytes() if path.exists() else None, cached)

    def test_valid_catalog_replaces_an_absent_or_bad_or_old_cache(self) -> None:
        valid = plistlib.dumps({"firmwareUpdates": [{"version": "new"}]})
        for cached in (None, b"<broken", plistlib.dumps({"firmwareUpdates": [{"version": "old"}]})):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as tmp:
                cache = Path(tmp)
                path = cache / "version.xml"
                if cached is not None:
                    path.write_bytes(cached)
                with mock.patch("timecapsulesmb.apple_firmware.http_get", return_value=valid):
                    self.assertEqual(load_apple_firmware_catalog(cache_dir=cache), [{"version": "new"}])
                self.assertEqual(path.read_bytes(), valid)

    def test_template_download_error_includes_its_url_once(self) -> None:
        url = "https://example.invalid/firmware"
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=HttpError(f"{url}: short body")):
            with self.assertRaises(FlashAnalysisError) as raised:
                download_firmware_template_to_cache(
                    url=url, path=Path(tmp) / "firmware", product_id="113", version="7.8.1", expected_size=10,
                )
        self.assertEqual(str(raised.exception).count(url), 1)

    def test_each_build_that_cannot_be_had_says_whether_a_retry_may_help(self) -> None:
        entries = [
            {"productID": "113", "version": "7.8.1", "location": "http://example.invalid/7.8.1.basebinary", "newest": True},
            {"productID": "113", "version": "7.7.9", "location": "http://example.invalid/7.7.9.basebinary", "sizeInBytes": 99},
            {"productID": "113", "version": "7.6.9"},
        ]

        def http_get(url: str, **_: object) -> bytes:
            if url == APPLE_FIRMWARE_CATALOG_URL:
                return plistlib.dumps({"firmwareUpdates": entries})
            if url.endswith("7.8.1.basebinary"):
                raise HttpError("connection reset")
            return b"short"

        with tempfile.TemporaryDirectory() as tmp, mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get):
            candidates = list(resolve_firmware_template_candidates(syap="113", firmware_template=None, cache_dir=Path(tmp)))

        self.assertEqual([candidate.version for candidate in candidates], ["7.8.1", "7.7.9", "7.6.9"])
        # A failed or cut-off download may work next time; an entry naming no file will not.
        self.assertIsInstance(candidates[0].error, TemplateDownloadError)
        self.assertIsInstance(candidates[1].error, TemplateDownloadError)
        self.assertIn("size mismatch", str(candidates[1].error))
        self.assertIsInstance(candidates[2].error, CatalogEntryError)
        self.assertTrue(all(candidate.data == b"" for candidate in candidates))


if __name__ == "__main__":
    unittest.main()
