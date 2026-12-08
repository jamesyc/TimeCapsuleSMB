from __future__ import annotations

import http.client
import plistlib
import socket
import sys
import tempfile
import unittest
from pathlib import Path
import urllib.error
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.transport.http import HttpError

from timecapsulesmb.apple_firmware import (
    APPLE_FIRMWARE_CATALOG_URL,
    CatalogEntryError,
    FirmwareDownloads,
    FirmwareTemplateCandidate,
    FlashAnalysisError,
    TemplateDownloadError,
    _template_cache_path,
    download_firmware_template_to_cache,
    firmware_template_cache_path,
    firmware_template_scope,
    load_apple_firmware_catalog,
    refresh_cached_firmware_template_candidate,
    resolve_firmware_template_candidates,
    secure_url,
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

    def test_a_catalog_that_cannot_be_saved_is_still_used_and_the_cache_is_kept(self) -> None:
        old_catalog = plistlib.dumps({
            "firmwareUpdates": [
                {
                    "productID": "113",
                    "version": "7.8.1",
                    "location": "https://example.invalid/old.basebinary",
                }
            ]
        })
        new_catalog = plistlib.dumps({
            "firmwareUpdates": [
                {
                    "productID": "113",
                    "version": "7.8.2",
                    "location": "https://example.invalid/new.basebinary",
                }
            ]
        })

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            catalog_path = cache_dir / "version.xml"
            catalog_path.write_bytes(old_catalog)

            with mock.patch("timecapsulesmb.apple_firmware.http_get", return_value=new_catalog):
                with mock.patch("timecapsulesmb.apple_firmware.os.replace", side_effect=OSError("disk full")):
                    entries = load_apple_firmware_catalog(cache_dir=cache_dir)

            leftovers = list(cache_dir.glob(".version.xml.*.tmp"))
            cached_catalog = catalog_path.read_bytes()

        # The download is the newest catalog whether or not it could be saved.
        self.assertEqual(entries[0]["version"], "7.8.2")
        self.assertEqual(cached_catalog, old_catalog)
        self.assertEqual(leftovers, [])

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
                        with self.assertRaises(FlashAnalysisError) as raised:
                            load_apple_firmware_catalog(cache_dir=cache)
                    # Without a usable copy, the card says a retry may work.
                    self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_UNCHECKED)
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

    def test_a_build_that_cannot_be_cached_is_still_used_and_leaves_no_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            path = cache_dir / "113" / "7.8.1.basebinary"

            with mock.patch("timecapsulesmb.apple_firmware.http_get", return_value=b"template"):
                with mock.patch("timecapsulesmb.apple_firmware.os.replace", side_effect=OSError("disk full")):
                    candidate = download_firmware_template_to_cache(
                        url="https://example.invalid/7.8.1.basebinary",
                        path=path,
                        product_id="113",
                        version="7.8.1",
                        expected_size=len(b"template"),
                    )

            leftovers = list(path.parent.glob(f".{path.name}.*.tmp"))
            target_exists = path.exists()

        # The download is whole; only a later run has to download it again.
        self.assertEqual((candidate.data, candidate.path, candidate.from_cache), (b"template", None, False))
        self.assertFalse(target_exists)
        self.assertEqual(leftovers, [])

    def test_builds_download_over_https_and_keep_the_catalogs_url(self) -> None:
        url = "http://apsu.apple.com/data/120/7.9.1.basebinary"
        self.assertEqual(secure_url(url), "https://apsu.apple.com/data/120/7.9.1.basebinary")
        self.assertEqual(secure_url("HTTP://apsu.apple.com/x"), "https://apsu.apple.com/x")
        self.assertEqual(secure_url("https://apsu.apple.com/x"), "https://apsu.apple.com/x")
        entries = [{"productID": "113", "version": "7.9.1", "location": url, "sizeInBytes": 5}]

        def http_get(requested: str, **_: object) -> bytes:
            if requested == APPLE_FIRMWARE_CATALOG_URL:
                return plistlib.dumps({"firmwareUpdates": entries})
            self.assertEqual(requested, "https://apsu.apple.com/data/120/7.9.1.basebinary")
            return b"build"

        with tempfile.TemporaryDirectory() as tmp, mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get):
            cache_dir = Path(tmp).resolve()
            # What an older release cached after downloading over http: never trusted.
            http_era = _template_cache_path(cache_dir=cache_dir, product_id="113", version="7.9.1", url=url, key=url)
            http_era.parent.mkdir(parents=True)
            http_era.write_bytes(b"swapp")
            (candidate,) = resolve_firmware_template_candidates(syap="113", firmware_template=None, cache_dir=cache_dir)
            expected_path = firmware_template_cache_path(cache_dir=cache_dir, product_id="113", version="7.9.1", url=url)
            cached = expected_path.read_bytes()
            http_era_left = http_era.exists()

        # The catalog's URL names the build in errors; the HTTPS URL names its cache.
        self.assertNotEqual(expected_path, http_era)
        self.assertEqual((candidate.source, candidate.path, candidate.data, candidate.from_cache),
                         (url, expected_path, b"build", False))
        self.assertEqual(cached, b"build")
        self.assertFalse(http_era_left)

    def test_a_build_cached_over_https_is_read_from_the_cache(self) -> None:
        url = "http://apsu.apple.com/data/120/7.9.1.basebinary"
        entries = [{"productID": "113", "version": "7.9.1", "location": url, "sizeInBytes": 5}]

        def http_get(requested: str, **_: object) -> bytes:
            if requested == APPLE_FIRMWARE_CATALOG_URL:
                return plistlib.dumps({"firmwareUpdates": entries})
            raise AssertionError(f"downloaded {requested}")

        with tempfile.TemporaryDirectory() as tmp, mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get):
            cache_dir = Path(tmp).resolve()
            path = firmware_template_cache_path(cache_dir=cache_dir, product_id="113", version="7.9.1", url=url)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"build")
            (candidate,) = resolve_firmware_template_candidates(syap="113", firmware_template=None, cache_dir=cache_dir)

        self.assertEqual((candidate.data, candidate.path, candidate.from_cache), (b"build", path, True))

    def test_a_cached_build_this_user_cannot_read_is_downloaded_again(self) -> None:
        url = "https://example.invalid/7.9.1.basebinary"
        entries = [{"productID": "113", "version": "7.9.1", "location": url}]

        def http_get(requested: str, **_: object) -> bytes:
            return plistlib.dumps({"firmwareUpdates": entries}) if requested == APPLE_FIRMWARE_CATALOG_URL else b"fresh"

        real_read_bytes = Path.read_bytes

        def read_bytes(path: Path) -> bytes:
            if path.name.endswith("7.9.1.basebinary"):
                raise PermissionError(13, "Permission denied")
            return real_read_bytes(path)

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get), \
                mock.patch.object(Path, "read_bytes", read_bytes):
            (candidate,) = resolve_firmware_template_candidates(syap="113", firmware_template=None, cache_dir=Path(tmp))

        self.assertEqual((candidate.data, candidate.from_cache, candidate.error), (b"fresh", False, None))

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
                # The server answered with an error status, so the next build is still downloaded.
                raise _answered(url, 503)
            return b"short"

        with tempfile.TemporaryDirectory() as tmp, mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get):
            candidates = list(resolve_firmware_template_candidates(syap="113", firmware_template=None, cache_dir=Path(tmp)))

        self.assertEqual([candidate.version for candidate in candidates], ["7.8.1", "7.7.9", "7.6.9"])
        # A refused or short download may work next time; an entry naming no file will not.
        self.assertIsInstance(candidates[0].error, TemplateDownloadError)
        self.assertIsInstance(candidates[1].error, TemplateDownloadError)
        self.assertIn("size mismatch", str(candidates[1].error))
        self.assertIsInstance(candidates[2].error, CatalogEntryError)
        self.assertTrue(all(candidate.data == b"" for candidate in candidates))

    def _search_with_first_download_failing(self, cause: BaseException | None, *, cached: str | None = None):
        """Resolve 7.8.1, 7.7.9 and 7.6.9 when 7.8.1's download fails with `cause`.

        Returns the candidates and the URLs requested.
        """
        entries = [
            {"productID": "113", "version": version, "location": f"http://example.invalid/{version}.basebinary",
             "sizeInBytes": 5, "newest": version == "7.8.1"}
            for version in ("7.8.1", "7.7.9", "7.6.9")
        ]
        requested: list[str] = []

        def http_get(url: str, **_: object) -> bytes:
            requested.append(url)
            if url == APPLE_FIRMWARE_CATALOG_URL:
                return plistlib.dumps({"firmwareUpdates": entries})
            if url.endswith("7.8.1.basebinary"):
                if cause is None:
                    raise HttpError(f"{url}: the response is larger than 5 bytes")
                raise HttpError(f"{url}: {cause}") from cause
            return b"build"

        with tempfile.TemporaryDirectory() as tmp, mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get):
            cache_dir = Path(tmp).resolve()
            if cached is not None:
                path = firmware_template_cache_path(
                    cache_dir=cache_dir, product_id="113", version=cached,
                    url=f"http://example.invalid/{cached}.basebinary",
                )
                path.parent.mkdir(parents=True)
                path.write_bytes(b"saved")
            candidates = list(resolve_firmware_template_candidates(syap="113", firmware_template=None, cache_dir=cache_dir))
        return candidates, [url for url in requested if url != APPLE_FIRMWARE_CATALOG_URL]

    def test_no_answer_from_apples_server_stops_the_downloads_but_not_the_cache(self) -> None:
        # Every later download would wait out the same timeout; a cached build needs no server.
        causes = {
            "timeout": TimeoutError("timed out"),
            "refused": urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")),
            "no DNS": urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided")),
            "reset": ConnectionResetError(54, "Connection reset by peer"),
        }
        for name, cause in causes.items():
            with self.subTest(cause=name):
                candidates, requested = self._search_with_first_download_failing(cause, cached="7.7.9")

                self.assertEqual(requested, ["https://example.invalid/7.8.1.basebinary"])
                self.assertEqual([candidate.version for candidate in candidates], ["7.8.1", "7.7.9", "7.6.9"])
                self.assertTrue(candidates[0].error.unreachable)
                self.assertIsNone(candidates[1].error)
                self.assertEqual((candidates[1].data, candidates[1].from_cache), (b"saved", True))
                self.assertIsInstance(candidates[2].error, TemplateDownloadError)
                self.assertTrue(candidates[2].error.unreachable)
                self.assertIn("not downloaded: the connection to Apple's server failed for an earlier download", str(candidates[2].error))

    def test_no_answer_for_the_catalog_downloads_no_build_but_uses_the_caches(self) -> None:
        # The catalog's timeout is the only one: no build download waits out another.
        url = "http://example.invalid/{}.basebinary"
        entries = [
            {"productID": "113", "version": version, "location": url.format(version), "sizeInBytes": 5}
            for version in ("7.8.1", "7.7.9")
        ]
        requested: list[str] = []

        def http_get(requested_url: str, **_: object) -> bytes:
            requested.append(requested_url)
            raise _no_answer(requested_url)

        with tempfile.TemporaryDirectory() as tmp, mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get):
            cache_dir = Path(tmp).resolve()
            (cache_dir / "version.xml").write_bytes(plistlib.dumps({"firmwareUpdates": entries}))
            path = firmware_template_cache_path(cache_dir=cache_dir, product_id="113", version="7.7.9", url=url.format("7.7.9"))
            path.parent.mkdir(parents=True)
            path.write_bytes(b"saved")
            candidates = list(resolve_firmware_template_candidates(syap="113", firmware_template=None, cache_dir=cache_dir))

        self.assertEqual(requested, [APPLE_FIRMWARE_CATALOG_URL])
        self.assertTrue(candidates[0].error.unreachable)
        self.assertIn("not downloaded: the connection to Apple's server failed for an earlier download (failed to download Apple "
                      "firmware catalog", str(candidates[0].error))
        self.assertEqual((candidates[1].data, candidates[1].from_cache, candidates[1].error), (b"saved", True, None))

    def test_an_answered_catalog_error_uses_the_cache_and_still_downloads_builds(self) -> None:
        # An error status means the connection works: only a failed connection stops the downloads.
        url = "http://example.invalid/{}.basebinary"
        entries = [{"productID": "113", "version": "7.8.1", "location": url.format("7.8.1"), "sizeInBytes": 5}]
        requested: list[str] = []

        def http_get(requested_url: str, **_: object) -> bytes:
            requested.append(requested_url)
            if requested_url == APPLE_FIRMWARE_CATALOG_URL:
                raise _answered(requested_url, 503)
            return b"build"

        with tempfile.TemporaryDirectory() as tmp, mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get):
            cache_dir = Path(tmp).resolve()
            (cache_dir / "version.xml").write_bytes(plistlib.dumps({"firmwareUpdates": entries}))
            downloads = FirmwareDownloads()
            candidates = list(resolve_firmware_template_candidates(
                syap="113", firmware_template=None, cache_dir=cache_dir, downloads=downloads,
            ))

        self.assertIsNone(downloads.unreachable)
        self.assertEqual(requested, [APPLE_FIRMWARE_CATALOG_URL, "https://example.invalid/7.8.1.basebinary"])
        self.assertEqual((candidates[0].data, candidates[0].error), (b"build", None))

    def test_whether_the_connection_failed_comes_from_http_gets_own_error(self) -> None:
        # Through the real http_get: it keeps the socket's error as its error's
        # cause, which is how a failed connection is told from an error status.
        cases = [
            ("timeout", urllib.error.URLError(socket.timeout("timed out")), True),
            ("refused", urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")), True),
            ("reset", ConnectionResetError(54, "Connection reset by peer"), True),
            ("error status", urllib.error.HTTPError("https://example.invalid/b", 404, "Not Found", None, None), False),
        ]
        for name, error, failed in cases:
            with self.subTest(name), mock.patch("urllib.request.urlopen", side_effect=error):
                downloads = FirmwareDownloads()
                with self.assertRaises(TemplateDownloadError) as raised:
                    downloads.get("http://example.invalid/b")

                self.assertEqual(raised.exception.unreachable, failed)
                self.assertEqual(downloads.unreachable is not None, failed)

    def test_downloading_a_cached_build_again_stops_once_the_server_does_not_answer(self) -> None:
        downloads = FirmwareDownloads()

        def candidate(version: str) -> FirmwareTemplateCandidate:
            return FirmwareTemplateCandidate(
                data=b"damaged", source=f"http://example.invalid/{version}.basebinary", path=Path(tmp) / version,
                product_id="113", version=version, from_cache=True, downloads=downloads,
            )

        def http_get(url: str, **_: object) -> bytes:
            raise _no_answer(url)

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=http_get) as http_get_mock:
            with self.assertRaises(TemplateDownloadError) as first:
                refresh_cached_firmware_template_candidate(candidate("7.8.1"))
            with self.assertRaises(TemplateDownloadError) as second:
                refresh_cached_firmware_template_candidate(candidate("7.7.9"))

        self.assertTrue(first.exception.unreachable)
        self.assertIs(downloads.unreachable, first.exception)
        self.assertIn("not downloaded: the connection to Apple's server failed for an earlier download", str(second.exception))
        self.assertEqual(http_get_mock.call_count, 1)

    def test_an_answer_from_apples_server_keeps_downloading_the_other_builds(self) -> None:
        # The server answered, so the next build may download.
        causes = {
            "error status": urllib.error.HTTPError("http://example.invalid/7.8.1.basebinary", 404, "Not Found", {}, None),
            "cut off": http.client.IncompleteRead(b"bu", 5),
            "too large": None,
        }
        for name, cause in causes.items():
            with self.subTest(cause=name):
                candidates, requested = self._search_with_first_download_failing(cause)

                self.assertEqual(len(requested), 3)
                self.assertIsInstance(candidates[0].error, TemplateDownloadError)
                self.assertFalse(candidates[0].error.unreachable)
                self.assertEqual([candidate.data for candidate in candidates[1:]], [b"build", b"build"])

    def test_a_template_file_cannot_also_be_named_by_a_version(self) -> None:
        # The file is the build it holds; a typed version would name it wrongly.
        self.assertEqual(firmware_template_scope(firmware_template=Path("x.basebinary"), firmware_version=None), "file")
        self.assertEqual(firmware_template_scope(firmware_template=None, firmware_version="7.8.1"), "version")
        self.assertEqual(firmware_template_scope(firmware_template=None, firmware_version=None), "catalog")
        with self.assertRaises(FlashAnalysisError) as raised:
            firmware_template_scope(firmware_template=Path("x.basebinary"), firmware_version="7.8.1")
        self.assertEqual(raised.exception.code, ErrorCode.VALIDATION_FAILED)

    def test_an_unlisted_version_is_refused_with_the_versions_apple_lists(self) -> None:
        entries = [
            {"productID": "113", "version": version, "location": f"http://example.invalid/{version}.basebinary"}
            for version in ("7.6.9", "7.8.1", "7.7.10")
        ] + [{"productID": "116", "version": "7.9.9", "location": "http://example.invalid/116.basebinary"}]
        catalog = plistlib.dumps({"firmwareUpdates": entries})
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.apple_firmware.http_get", return_value=catalog) as http_get:
            with self.assertRaises(FlashAnalysisError) as raised:
                list(resolve_firmware_template_candidates(
                    syap="113", firmware_template=None, firmware_version="7.9.9", cache_dir=Path(tmp),
                ))

        self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_VERSION_UNLISTED)
        self.assertEqual(str(raised.exception).splitlines()[0], "Apple's catalog has no firmware 7.9.9 for syAP 113")
        # Another model's 7.9.9 is not this one's; versions sort as numbers.
        self.assertEqual(raised.exception.detail, "Versions listed for syAP 113: 7.6.9, 7.7.10, 7.8.1")
        http_get.assert_called_once_with(APPLE_FIRMWARE_CATALOG_URL, timeout=60, max_bytes=mock.ANY)

    def test_an_unreadable_template_file_is_named_by_its_name_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.basebinary"
            with self.assertRaises(FlashAnalysisError) as raised:
                list(resolve_firmware_template_candidates(syap="113", firmware_template=path))

        self.assertEqual(str(raised.exception), "failed to read firmware template missing.basebinary: No such file or directory")
        # Its card says to give the file for this model, or no file at all.
        self.assertIs(raised.exception.code, ErrorCode.FLASH_FIRMWARE_UNUSABLE)

    def test_a_template_files_build_has_no_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "TC-7.8.1.basebinary"
            path.write_bytes(b"build")
            (candidate,) = resolve_firmware_template_candidates(syap="113", firmware_template=path)

        self.assertEqual((candidate.data, candidate.version, candidate.path), (b"build", None, path.resolve()))


def _answered(url: str, status: int) -> HttpError:
    """http_get's error when the server answered with an error status."""
    try:
        raise HttpError(f"{url}: HTTP Error {status}") from urllib.error.HTTPError(url, status, "error", None, None)
    except HttpError as exc:
        return exc


def _no_answer(url: str) -> HttpError:
    """http_get's error when the server never answered: the socket's error is its cause."""
    try:
        raise HttpError(f"{url}: timed out") from TimeoutError("timed out")
    except HttpError as exc:
        return exc


if __name__ == "__main__":
    unittest.main()
