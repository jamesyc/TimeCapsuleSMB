"""The Apple build search: each build's outcome, the verdict, and when the cache is refreshed."""
from __future__ import annotations

import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from timecapsulesmb import apple_firmware
from timecapsulesmb.apple_firmware import (
    APPLE_FIRMWARE_CATALOG_URL,
    CatalogEntryError,
    FirmwareTemplateCandidate,
    TemplateDownloadError,
)
from timecapsulesmb.flash import FlashAnalysisError, inspect_flash_banks
from timecapsulesmb.flash_catalog import (
    BuildCheck,
    BuildOutcome,
    TemplateBuildError,
    TemplateKeyMissingError,
    TemplateMismatchError,
    VerdictKind,
    catalog_verdict,
    check_builds,
)
from timecapsulesmb.flash_payloads import (
    build_download_payload_for_syap,
    build_patch_payload_for_bank,
    find_apple_firmware_match,
)
from tests.flash_fixtures import bank_checksum, firmware_template, make_bank, zopfli_available


def candidate(
    version: str = "7.8.1", *, data: bytes = b"build", from_cache: bool = False, error: FlashAnalysisError | None = None,
) -> FirmwareTemplateCandidate:
    return FirmwareTemplateCandidate(
        data=data,
        source=f"http://example.invalid/{version}.basebinary",
        path=None,
        product_id="113",
        version=version,
        from_cache=from_cache,
        error=error,
    )


def check(outcome: BuildOutcome, version: str = "7.8.1") -> BuildCheck[str]:
    return BuildCheck(source=f"src-{version}", version=version, outcome=outcome, detail=outcome.value)


class CatalogVerdictTests(unittest.TestCase):
    def test_verdict_for_every_mix_of_outcomes(self) -> None:
        match, length, content = BuildOutcome.MATCHED, BuildOutcome.LENGTH_MISMATCH, BuildOutcome.CONTENT_MISMATCH
        key, gone, bad = BuildOutcome.KEY_MISSING, BuildOutcome.DOWNLOAD_FAILED, BuildOutcome.UNUSABLE
        cases = [
            ([match], VerdictKind.MATCHED),
            ([gone, key, length, match], VerdictKind.MATCHED),
            ([BuildOutcome.MATCHED_WITH_HOOK], VerdictKind.MATCHED),
            ([length, content], VerdictKind.NO_MATCH),
            ([length, gone], VerdictKind.INCOMPLETE),
            ([content, key], VerdictKind.INCOMPLETE),
            ([length, bad], VerdictKind.INCOMPLETE),
            ([bad], VerdictKind.INCOMPLETE),
            ([gone], VerdictKind.INCOMPLETE),
            ([key, gone], VerdictKind.INCOMPLETE),
            ([key], VerdictKind.KEY_UNSUPPORTED),
            ([key, key], VerdictKind.KEY_UNSUPPORTED),
            ([], VerdictKind.INCOMPLETE),
        ]
        for outcomes, expected in cases:
            with self.subTest(outcomes=[outcome.value for outcome in outcomes]):
                checks = [check(outcome, f"7.{index}") for index, outcome in enumerate(outcomes)]
                self.assertIs(catalog_verdict(checks, scope="catalog").kind, expected)

    def test_verdict_lists_compared_and_unchecked_builds(self) -> None:
        verdict = catalog_verdict(
            [check(BuildOutcome.DOWNLOAD_FAILED, "7.8.1"), check(BuildOutcome.LENGTH_MISMATCH, "7.6.9"),
             check(BuildOutcome.KEY_MISSING, "7.6.8"), check(BuildOutcome.CONTENT_MISMATCH, "7.6.7"),
             check(BuildOutcome.UNUSABLE, "7.6.4")],
            scope="version",
        )

        self.assertEqual(verdict.compared_versions, ("7.6.9", "7.6.7"))
        self.assertEqual([item.version for item in verdict.unchecked], ["7.8.1", "7.6.8", "7.6.4"])
        # Nothing matched. Of the three reasons, the advice follows the download
        # that failed, the one reason a retry may fix (UNCHECKED_CAUSE_ORDER).
        self.assertIsNone(verdict.match)
        payload = verdict.to_jsonable()
        self.assertEqual(payload["kind"], "incomplete")
        self.assertEqual(payload["scope"], "version")
        self.assertEqual([item["outcome"] for item in payload["unchecked"]], ["download_failed", "key_missing", "unusable"])
        self.assertEqual(payload["unchecked_cause"], "download_failed")

    def test_the_cause_that_decides_the_advice_is_the_cheapest_step(self) -> None:
        # A retry may get a failed download; a missing key or an unusable file stays.
        gone, key, bad = BuildOutcome.DOWNLOAD_FAILED, BuildOutcome.KEY_MISSING, BuildOutcome.UNUSABLE
        cases = [
            ([BuildOutcome.LENGTH_MISMATCH], None),
            ([BuildOutcome.MATCHED, gone], gone),
            ([bad, key, gone], gone),
            ([bad, key], key),
            ([BuildOutcome.CONTENT_MISMATCH, bad], bad),
        ]
        for outcomes, cause in cases:
            with self.subTest(outcomes=[outcome.value for outcome in outcomes]):
                checks = [check(outcome, f"7.{index}") for index, outcome in enumerate(outcomes)]
                verdict = catalog_verdict(checks, scope="catalog")
                self.assertIs(verdict.unchecked_cause, cause)
                self.assertEqual(verdict.to_jsonable()["unchecked_cause"], None if cause is None else cause.value)

    def test_failure_detail_keeps_three_builds_and_counts_the_rest(self) -> None:
        verdict = catalog_verdict([check(BuildOutcome.LENGTH_MISMATCH, f"7.{n}") for n in range(5)], scope="catalog")

        detail = verdict.failure_detail()

        self.assertIn("src-7.0: length_mismatch", detail)
        self.assertNotIn("src-7.3", detail)
        self.assertTrue(detail.endswith("; ... 2 more template errors"))


class CheckBuildsTests(unittest.TestCase):
    def test_search_stops_at_the_first_match(self) -> None:
        def candidates():
            yield candidate("7.8.1")
            yield candidate("7.6.9")
            raise AssertionError("searched past the match")

        def compare(item: FirmwareTemplateCandidate) -> str:
            if item.version == "7.8.1":
                raise TemplateMismatchError("no", outcome=BuildOutcome.LENGTH_MISMATCH)
            return f"payload {item.version}"

        verdict = check_builds(candidates(), compare, scope="catalog")

        self.assertIs(verdict.kind, VerdictKind.MATCHED)
        self.assertEqual(verdict.match.result, "payload 7.6.9")
        self.assertEqual([item.outcome for item in verdict.checks], [BuildOutcome.LENGTH_MISMATCH, BuildOutcome.MATCHED])

    def test_a_mismatch_never_refreshes_the_cache(self) -> None:
        mismatch = TemplateMismatchError("no", outcome=BuildOutcome.CONTENT_MISMATCH, result="what was compared")
        with mock.patch("timecapsulesmb.flash_catalog.refresh_cached_firmware_template_candidate") as refresh:
            verdict = check_builds([candidate(from_cache=True)], mock.Mock(side_effect=mismatch), scope="catalog")

        refresh.assert_not_called()
        self.assertIs(verdict.kind, VerdictKind.NO_MATCH)
        self.assertEqual(verdict.checks[0].result, "what was compared")

    def test_a_cached_build_that_fails_to_parse_is_downloaded_once_more(self) -> None:
        fresh = candidate(data=b"fresh")
        compare = mock.Mock(side_effect=[FlashAnalysisError("bad basebinary header magic"), "payload"])
        with mock.patch("timecapsulesmb.flash_catalog.refresh_cached_firmware_template_candidate", return_value=fresh) as refresh:
            verdict = check_builds([candidate(from_cache=True)], compare, scope="catalog")

        refresh.assert_called_once()
        self.assertEqual(compare.call_args_list[1].args[0], fresh)
        self.assertIs(verdict.kind, VerdictKind.MATCHED)

    def test_file_problems_after_a_refresh(self) -> None:
        cases = [
            # (what the refreshed build does, outcome, text in the detail)
            (TemplateMismatchError("no", outcome=BuildOutcome.LENGTH_MISMATCH), BuildOutcome.LENGTH_MISMATCH, "no"),
            (FlashAnalysisError("still bad"), BuildOutcome.UNUSABLE, "bad magic; after cache refresh: still bad"),
            (TemplateKeyMissingError("no key"), BuildOutcome.KEY_MISSING, "after cache refresh: no key"),
        ]
        for second, outcome, detail in cases:
            with self.subTest(outcome=outcome.value):
                compare = mock.Mock(side_effect=[FlashAnalysisError("bad magic"), second])
                with mock.patch("timecapsulesmb.flash_catalog.refresh_cached_firmware_template_candidate", return_value=candidate()):
                    verdict = check_builds([candidate(from_cache=True)], compare, scope="catalog")
                self.assertIs(verdict.checks[0].outcome, outcome)
                self.assertIn(detail, verdict.checks[0].detail)

    def test_file_problems_without_a_refresh(self) -> None:
        cases = [
            # (refresh result or error, first error, outcome, text in the detail)
            (None, FlashAnalysisError("bad magic"), BuildOutcome.UNUSABLE, "bad magic"),
            (None, TemplateKeyMissingError("no key"), BuildOutcome.KEY_MISSING, "no key"),
            # Only a fresh copy could tell a damaged download from a bad build,
            # so a refresh that fails to download leaves a download problem.
            (TemplateDownloadError("offline"), FlashAnalysisError("bad magic"), BuildOutcome.DOWNLOAD_FAILED,
             "bad magic; cache refresh failed: offline"),
            (TemplateDownloadError("offline"), TemplateKeyMissingError("no key"), BuildOutcome.DOWNLOAD_FAILED,
             "no key; cache refresh failed: offline"),
        ]
        for refresh_result, first, outcome, detail in cases:
            with self.subTest(detail=detail):
                kwargs = {"side_effect": refresh_result} if isinstance(refresh_result, Exception) else {"return_value": refresh_result}
                with mock.patch("timecapsulesmb.flash_catalog.refresh_cached_firmware_template_candidate", **kwargs):
                    verdict = check_builds([candidate()], mock.Mock(side_effect=first), scope="catalog")
                self.assertIs(verdict.checks[0].outcome, outcome)
                self.assertEqual(verdict.checks[0].detail, detail)

    def test_a_failure_after_the_bank_matched_stops_the_search(self) -> None:
        # Building the write from the matching build failed: a fault here, so
        # no other build is tried and the file is not downloaded again.
        def candidates():
            yield candidate(from_cache=True)
            raise AssertionError("searched past a build failure")

        with mock.patch("timecapsulesmb.flash_catalog.refresh_cached_firmware_template_candidate") as refresh:
            with self.assertRaises(TemplateBuildError):
                check_builds(candidates(), mock.Mock(side_effect=TemplateBuildError("did not reparse")), scope="catalog")

        refresh.assert_not_called()

    def test_a_build_that_could_not_be_had_is_not_compared(self) -> None:
        cases = [
            (TemplateDownloadError("failed to download"), BuildOutcome.DOWNLOAD_FAILED),
            # An entry that names no file stays that way however often it is retried.
            (CatalogEntryError("no location"), BuildOutcome.UNUSABLE),
        ]
        for error, outcome in cases:
            with self.subTest(outcome=outcome.value):
                compare = mock.Mock()

                verdict = check_builds([candidate(error=error)], compare, scope="catalog")

                compare.assert_not_called()
                self.assertIs(verdict.checks[0].outcome, outcome)
                self.assertEqual(verdict.checks[0].detail, str(error))
                self.assertIs(verdict.kind, VerdictKind.INCOMPLETE)


def catalog_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    return plistlib.dumps({
        "firmwareUpdates": [
            {
                "productID": "113",
                "version": version,
                "location": f"http://example.invalid/113/{version}.basebinary",
                "sizeInBytes": len(template),
                "newest": index == 0,
            }
            for index, (version, template) in enumerate(entries)
        ]
    })


class CatalogSearchTests(unittest.TestCase):
    """The search over a real catalog and real basebinaries, with downloads faked."""

    def setUp(self) -> None:
        self.primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        self.secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        self.other = make_bank(release=b"NetBSD 4.0_STABLE #0: other build")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache_dir = Path(tmp.name) / "cache"
        self.downloads: list[str] = []

    def primary_analysis(self):
        with zopfli_available():
            inspection = inspect_flash_banks(
                primary_data=self.primary,
                secondary_data=self.secondary,
                cks1=bank_checksum(self.primary),
                cks2=bank_checksum(self.secondary),
                os_release="4.0_STABLE",
                build_primary_patch_candidate=True,
            )
        return inspection.primary.analysis

    def cache(self, version: str, template: bytes) -> None:
        path = apple_firmware.firmware_template_cache_path(
            cache_dir=self.cache_dir,
            product_id="113",
            version=version,
            url=f"http://example.invalid/113/{version}.basebinary",
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(template)

    def http(self, catalog: bytes, served: dict[str, bytes]):
        def fake_get(url: str, **_kwargs: object) -> bytes:
            self.downloads.append(url)
            if url == APPLE_FIRMWARE_CATALOG_URL:
                return catalog
            if url in served:
                return served[url]
            raise OSError("connection refused")

        return mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=fake_get)

    def test_patch_skips_a_cached_mismatch_without_downloading_it_again(self) -> None:
        newer = firmware_template(self.other, product_id=113)
        matching = firmware_template(self.primary, product_id=113)
        self.cache("7.8.1", newer)
        self.cache("7.6.9", matching)

        with zopfli_available(), self.http(catalog_bytes([("7.8.1", newer), ("7.6.9", matching)]), {}):
            payload = build_patch_payload_for_bank(
                self.primary_analysis(), syap="113", firmware_template=None, cache_dir=self.cache_dir,
            )

        self.assertEqual(self.downloads, [APPLE_FIRMWARE_CATALOG_URL])
        self.assertEqual(payload.template_version, "7.6.9")

    def test_patch_goes_past_a_build_that_fails_to_download(self) -> None:
        matching = firmware_template(self.primary, product_id=113)
        catalog = catalog_bytes([("7.8.1", b"x" * 64), ("7.6.9", matching)])
        served = {"http://example.invalid/113/7.6.9.basebinary": matching}

        with zopfli_available(), self.http(catalog, served):
            payload = build_patch_payload_for_bank(
                self.primary_analysis(), syap="113", firmware_template=None, cache_dir=self.cache_dir,
            )

        self.assertEqual(payload.template_version, "7.6.9")

    def test_patch_refuses_when_no_build_matches(self) -> None:
        newer = firmware_template(self.other, product_id=113)
        self.cache("7.8.1", newer)

        with zopfli_available(), self.http(catalog_bytes([("7.8.1", newer)]), {}):
            with self.assertRaises(FlashAnalysisError) as raised:
                build_patch_payload_for_bank(self.primary_analysis(), syap="113", firmware_template=None, cache_dir=self.cache_dir)

        self.assertEqual(raised.exception.message, "No firmware template matched the target bank")
        self.assertIn("7.8.1.basebinary: firmware template", raised.exception.detail)
        self.assertEqual(self.downloads, [APPLE_FIRMWARE_CATALOG_URL])

    def test_a_download_search_takes_only_the_newest_build_or_the_one_named(self) -> None:
        older = firmware_template(self.secondary, product_id=113)
        newest = firmware_template(self.primary, product_id=113)
        served = {"http://example.invalid/113/7.6.9.basebinary": older,
                  "http://example.invalid/113/7.8.1.basebinary": newest}
        cases = [
            # (what the newest serves, version named, version written or error)
            (newest, None, "7.8.1"),
            (older, "7.6.9", "7.6.9"),
            # Never an older build in its place.
            (None, None, "Apple firmware 7.8.1 for syAP 113 could not be downloaded"),
            (b"\x00" * 64, None, "Apple firmware 7.8.1 for syAP 113 could not be used"),
        ]
        for newest_bytes, version, expected in cases:
            with self.subTest(expected=expected):
                self.downloads.clear()
                catalog = catalog_bytes([("7.8.1", newest_bytes or b"x" * 64), ("7.6.9", older)])
                serving = dict(served)
                if newest_bytes is None:
                    del serving["http://example.invalid/113/7.8.1.basebinary"]
                else:
                    serving["http://example.invalid/113/7.8.1.basebinary"] = newest_bytes
                with tempfile.TemporaryDirectory() as cache, self.http(catalog, serving):
                    try:
                        payload = build_download_payload_for_syap(
                            syap="113", firmware_template=None, firmware_version=version, cache_dir=Path(cache),
                        )
                        result = payload.template_version
                    except FlashAnalysisError as exc:
                        result = exc.message
                self.assertEqual(result, expected)
                self.assertNotIn("http://example.invalid/113/7.6.9.basebinary" if version is None else
                                 "http://example.invalid/113/7.8.1.basebinary", self.downloads)

    def test_check_apple_reports_every_build_compared(self) -> None:
        newer = firmware_template(self.other, product_id=113)
        older = firmware_template(self.secondary, product_id=113)
        self.cache("7.8.1", newer)
        self.cache("7.6.9", older)

        with self.http(catalog_bytes([("7.8.1", newer), ("7.6.9", older)]), {}):
            match = find_apple_firmware_match(self.primary_analysis(), syap="113", firmware_template=None, cache_dir=self.cache_dir)

        self.assertFalse(match.matched)
        # The first build compared, as before; the verdict says the rest.
        self.assertEqual(match.template_version, "7.8.1")
        self.assertIs(match.verdict.kind, VerdictKind.NO_MATCH)
        self.assertEqual(match.verdict.compared_versions, ("7.8.1", "7.6.9"))
        self.assertEqual(match.to_jsonable()["verdict"]["scope"], "catalog")

    def test_check_apple_is_incomplete_when_a_build_could_not_be_downloaded(self) -> None:
        older = firmware_template(self.secondary, product_id=113)
        self.cache("7.6.9", older)

        with self.http(catalog_bytes([("7.8.1", b"x" * 64), ("7.6.9", older)]), {}):
            match = find_apple_firmware_match(self.primary_analysis(), syap="113", firmware_template=None, cache_dir=self.cache_dir)

        self.assertFalse(match.matched)
        self.assertIs(match.verdict.kind, VerdictKind.INCOMPLETE)
        self.assertEqual([item.version for item in match.verdict.unchecked], ["7.8.1"])

    def test_check_apple_names_the_scope_of_a_named_version(self) -> None:
        older = firmware_template(self.secondary, product_id=113)
        self.cache("7.6.9", older)

        with self.http(catalog_bytes([("7.8.1", b"x" * 64), ("7.6.9", older)]), {}):
            match = find_apple_firmware_match(
                self.primary_analysis(), syap="113", firmware_template=None, firmware_version="7.6.9", cache_dir=self.cache_dir,
            )

        self.assertIs(match.verdict.kind, VerdictKind.NO_MATCH)
        self.assertEqual(match.verdict.scope, "version")
        self.assertNotIn("http://example.invalid/113/7.8.1.basebinary", self.downloads)

    def test_check_apple_with_nothing_compared_raises(self) -> None:
        with self.http(catalog_bytes([("7.8.1", b"x" * 64)]), {}):
            with self.assertRaises(FlashAnalysisError) as raised:
                find_apple_firmware_match(self.primary_analysis(), syap="113", firmware_template=None, cache_dir=self.cache_dir)

        self.assertEqual(raised.exception.message, "No Apple firmware template could be checked")
        self.assertIn("failed to download Apple firmware template", raised.exception.detail)


if __name__ == "__main__":
    unittest.main()
