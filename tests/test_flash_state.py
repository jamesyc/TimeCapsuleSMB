"""What a bank holds: the boot-hook comparison, the bank content, and how Check Apple Firmware reports it."""
from __future__ import annotations

import struct
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from timecapsulesmb.basebinary import parse_nested_basebinary
from timecapsulesmb.flash import analyze_bank, bank_is_build_with_boot_hook
from timecapsulesmb.flash_catalog import BuildCheck, BuildOutcome, catalog_verdict
from timecapsulesmb.flash_payloads import AppleFirmwareMatch, compare_bank_with_build, find_apple_firmware_match
from timecapsulesmb.flash_state import BankContent, CheckOutcome, apple_check_bank_line, apple_check_result, bank_content
from timecapsulesmb.flash_workflow import PatchChange, _patch_change
from tests.flash_fixtures import (
    acpd_checksum,
    bank_checksum,
    firmware_template,
    make_bank,
    patched_bank,
    serve_apple_catalog,
    with_flipped_byte,
)


STOCK = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
OLD = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")


def analysis(data: bytes, name: str = "primary"):
    return analyze_bank(name=name, device=f"/dev/{name}", data=data, acp_checksum=bank_checksum(data),
                        os_release="4.0_STABLE")


def build_of(bank: bytes) -> bytes:
    """The decrypted payload of the Apple build this bank was flashed from."""
    return parse_nested_basebinary(firmware_template(bank, product_id=113)).inner.payload


def apple_match(*, matched: bool = False, hook: bool = False, kind: BuildOutcome = BuildOutcome.CONTENT_MISMATCH,
                scope: str = "catalog", compared: bool = False) -> AppleFirmwareMatch:
    """A match whose search tried one build ending in `kind`, and when `compared` also one
    older build that was compared and did not match."""
    checks = [BuildCheck(source="catalog", version="7.8.1", outcome=kind, detail=kind.value)]
    if compared:
        checks.append(BuildCheck(source="catalog", version="7.6.9", outcome=BuildOutcome.CONTENT_MISMATCH,
                                 detail="content_mismatch"))
    return AppleFirmwareMatch(
        matched=matched, template_source="catalog", template_path=None, template_product_id="113",
        template_version="7.8.1", template_sha256="t", inner_sha256="i", inner_size=1, key_id=None,
        inner_model=113, inner_version=0, matched_with_boot_hook=hook, verdict=catalog_verdict(checks, scope=scope),
    )


class BootHookComparisonTests(unittest.TestCase):
    def test_a_bank_patched_from_the_build_is_that_build_with_the_boot_hook(self) -> None:
        self.assertTrue(bank_is_build_with_boot_hook(analysis(patched_bank(STOCK)), build_of(STOCK)))

    def test_a_patched_bank_is_not_another_build_with_the_boot_hook(self) -> None:
        self.assertFalse(bank_is_build_with_boot_hook(analysis(patched_bank(STOCK)), build_of(OLD)))

    def test_a_stock_bank_is_never_a_build_with_the_boot_hook(self) -> None:
        self.assertFalse(bank_is_build_with_boot_hook(analysis(STOCK), build_of(STOCK)))

    def test_a_change_outside_the_boot_script_is_not_the_build(self) -> None:
        # One byte changed, with the footer recomputed so the bank still passes
        # its own checksum: patch then writes the build instead of calling it done.
        build = build_of(STOCK)
        patched = patched_bank(STOCK)
        member = analysis(patched).gzip_member
        cases = {
            "loader stub before the member": 1,
            "zero padding after the shorter hooked member": (member.end_offset + len(build) - 2) // 2,
            "bytes after the build's member": len(build) - 1,
        }
        self.assertLess(member.end_offset, cases["zero padding after the shorter hooked member"])
        for name, index in cases.items():
            with self.subTest(name):
                changed = with_flipped_byte(patched, index)
                changed = changed[:-32] + struct.pack(">I", acpd_checksum(changed)) + changed[-28:]
                bank = analysis(changed)

                self.assertEqual(bank.login.classification, "already_patched")
                self.assertFalse(bank_is_build_with_boot_hook(bank, build))
                self.assertIs(_patch_change(bank, build), PatchChange.REPLACES_FIRMWARE)

    def test_a_bank_is_the_build_the_build_with_the_hook_or_another_build(self) -> None:
        build = build_of(STOCK)
        cases = [
            (STOCK, build, BuildOutcome.MATCHED),
            (patched_bank(STOCK), build, BuildOutcome.MATCHED_WITH_HOOK),
            (STOCK, bytes([build[0] ^ 1]) + build[1:], BuildOutcome.CONTENT_MISMATCH),
            (patched_bank(STOCK), build + b"\x00", BuildOutcome.LENGTH_MISMATCH),
            (STOCK, build[:-1], BuildOutcome.LENGTH_MISMATCH),
        ]
        for bank, image, outcome in cases:
            with self.subTest(outcome=outcome.value, length=len(image)):
                self.assertIs(compare_bank_with_build(analysis(bank), image), outcome)

    def test_a_build_of_another_length_is_not_compared(self) -> None:
        self.assertFalse(bank_is_build_with_boot_hook(analysis(patched_bank(STOCK)), build_of(STOCK) + b"\x00"))


class BankContentTests(unittest.TestCase):
    def test_content_for_each_login_and_verdict(self) -> None:
        cases = [
            ("stock", apple_match(matched=True, kind=BuildOutcome.MATCHED), BankContent.APPLE),
            # A match wins over any boot script.
            ("unknown", apple_match(matched=True, kind=BuildOutcome.MATCHED), BankContent.APPLE),
            ("already_patched", apple_match(hook=True, kind=BuildOutcome.MATCHED_WITH_HOOK), BankContent.APPLE_WITH_BOOT_HOOK),
            ("stock", apple_match(), BankContent.NO_MATCH),
            # Patched from a file outside the catalog: no catalog build is it with the hook removed.
            ("already_patched", apple_match(), BankContent.BOOT_HOOK_NOT_IN_CATALOG),
            # Against a version the user named, it only does not match that one.
            ("already_patched", apple_match(scope="version"), BankContent.NO_MATCH),
            ("stock", apple_match(kind=BuildOutcome.DOWNLOAD_FAILED), BankContent.UNCHECKED),
            ("unknown", apple_match(), BankContent.UNRECOGNIZED),
            (None, apple_match(), BankContent.UNRECOGNIZED),
            # "Matches no Apple firmware" needs the whole catalog compared: a
            # build that went uncompared might be the one, and one named build
            # says nothing about the rest.
            ("unknown", apple_match(kind=BuildOutcome.DOWNLOAD_FAILED), BankContent.UNCHECKED),
            # A search that compared no build at all raises before any content is
            # named (find_apple_firmware_match), so the build no key decrypts sits
            # beside one that was compared.
            ("already_patched", apple_match(kind=BuildOutcome.KEY_MISSING, compared=True), BankContent.UNCHECKED),
            ("unknown", apple_match(scope="version"), BankContent.NO_MATCH),
            ("unknown", apple_match(scope="file"), BankContent.NO_MATCH),
        ]
        for login, match, expected in cases:
            with self.subTest(login=login, expected=expected.value):
                self.assertIs(bank_content(login, match), expected)


def result(bank: str, content: BankContent, match: AppleFirmwareMatch) -> dict[str, object]:
    return {"bank": bank, "content": content.value, "match": match.to_jsonable()}


class CheckResultTests(unittest.TestCase):
    """The sentence a Check Apple Firmware result leads with, and the outcome that picks the app's title."""

    def check(self, *results: dict[str, object]):
        return apple_check_result({"apple_matches": list(results)})

    def test_each_outcome(self) -> None:
        apple = apple_match(matched=True, kind=BuildOutcome.MATCHED)
        hooked = apple_match(hook=True, kind=BuildOutcome.MATCHED_WITH_HOOK)
        cases = [
            ([result("primary", BankContent.APPLE, apple), result("secondary", BankContent.APPLE, apple)],
             "flash.apple_all_match_version", CheckOutcome.COMPLETE),
            ([result("primary", BankContent.APPLE, apple)], "flash.apple_stock_match_version", CheckOutcome.COMPLETE),
            ([result("primary", BankContent.APPLE_WITH_BOOT_HOOK, hooked), result("secondary", BankContent.APPLE, apple)],
             "flash.apple_check_boot_hook", CheckOutcome.COMPLETE),
            # Firmware Apple's catalog no longer lists passes its checksum: nothing is wrong with it.
            ([result("primary", BankContent.APPLE, apple), result("secondary", BankContent.NO_MATCH, apple_match())],
             "flash.apple_check_secondary_unpublished", CheckOutcome.COMPLETE),
            ([result("primary", BankContent.NO_MATCH, apple_match()),
              result("secondary", BankContent.NO_MATCH, apple_match())],
             "flash.apple_check_primary_unpublished", CheckOutcome.COMPLETE),
            ([result("primary", BankContent.BOOT_HOOK_NOT_IN_CATALOG, apple_match())],
             "flash.apple_check_boot_hook_unpublished", CheckOutcome.COMPLETE),
            # The boot hook's missing build leads over a bank Apple no longer lists.
            ([result("primary", BankContent.BOOT_HOOK_NOT_IN_CATALOG, apple_match()),
              result("secondary", BankContent.NO_MATCH, apple_match())],
             "flash.apple_check_boot_hook_unpublished", CheckOutcome.COMPLETE),
            # Not the build or file the user named: whatever the version, that is a mismatch.
            ([result("primary", BankContent.NO_MATCH, apple_match(scope="version"))],
             "flash.apple_check_no_match_selected", CheckOutcome.MISMATCH),
            ([result("primary", BankContent.NO_MATCH, apple_match(scope="file"))],
             "flash.apple_check_no_match_selected", CheckOutcome.MISMATCH),
            ([result("primary", BankContent.UNRECOGNIZED, apple_match())],
             "flash.apple_check_unrecognized", CheckOutcome.MISMATCH),
            # An unrecognized boot script needs attention even when a build was not checked.
            ([result("primary", BankContent.UNCHECKED, apple_match(kind=BuildOutcome.DOWNLOAD_FAILED)),
              result("secondary", BankContent.UNRECOGNIZED, apple_match())],
             "flash.apple_check_unrecognized", CheckOutcome.MISMATCH),
            ([result("primary", BankContent.NO_MATCH, apple_match()),
              result("secondary", BankContent.UNRECOGNIZED, apple_match())],
             "flash.apple_check_unrecognized", CheckOutcome.MISMATCH),
            # What needs attention leads: a mismatch before a bank left unchecked.
            ([result("primary", BankContent.NO_MATCH, apple_match(scope="version")),
              result("secondary", BankContent.UNCHECKED, apple_match(kind=BuildOutcome.DOWNLOAD_FAILED, scope="version"))],
             "flash.apple_check_no_match_selected", CheckOutcome.MISMATCH),
            ([result("primary", BankContent.APPLE, apple),
              result("secondary", BankContent.UNCHECKED, apple_match(kind=BuildOutcome.DOWNLOAD_FAILED))],
             "flash.apple_check_incomplete", CheckOutcome.INCOMPLETE),
            # "Not in Apple's catalog" needs every build compared.
            ([result("primary", BankContent.UNCHECKED, apple_match(kind=BuildOutcome.DOWNLOAD_FAILED)),
              result("secondary", BankContent.BOOT_HOOK_NOT_IN_CATALOG, apple_match())],
             "flash.apple_check_incomplete", CheckOutcome.INCOMPLETE),
            ([], "flash.apple_check_incomplete", CheckOutcome.INCOMPLETE),
        ]
        for results, key, outcome in cases:
            with self.subTest(key=key, banks=[item["content"] for item in results]):
                checked = self.check(*results)
                self.assertEqual(checked.summary.key, key)
                self.assertIs(checked.outcome, outcome)

    def test_an_incomplete_check_says_why_cheapest_step_first(self) -> None:
        gone = result("primary", BankContent.UNCHECKED, apple_match(kind=BuildOutcome.DOWNLOAD_FAILED))
        key = result("secondary", BankContent.UNCHECKED, apple_match(kind=BuildOutcome.KEY_MISSING))
        bad = result("secondary", BankContent.UNCHECKED, apple_match(kind=BuildOutcome.UNUSABLE))
        cases = [
            ((gone,), "flash.apple_check_incomplete", "could not be downloaded"),
            ((key,), "flash.apple_check_incomplete_key", "could not be decrypted with any known key"),
            ((bad,), "flash.apple_check_incomplete_unusable", "could not be used"),
            # A retry may fix the download, so it leads over a key or a file that stay.
            ((key, gone), "flash.apple_check_incomplete", "could not be downloaded"),
            ((bad, key), "flash.apple_check_incomplete_key", "known key"),
        ]
        for results, summary_key, text in cases:
            with self.subTest(key=summary_key, banks=len(results)):
                checked = self.check(*results)
                self.assertEqual(checked.summary.key, summary_key)
                self.assertIn(text, checked.summary.text)
                self.assertIs(checked.outcome, CheckOutcome.INCOMPLETE)


class BankLineTests(unittest.TestCase):
    def line(self, content: BankContent, match: AppleFirmwareMatch, **verdict: object) -> str:
        payload = match.to_jsonable()
        payload["verdict"].update(verdict)
        return apple_check_bank_line({"bank": "secondary", "content": content.value, "match": payload}, syap="116")

    def test_each_content_in_the_clis_words(self) -> None:
        nine = [f"7.{n}" for n in range(9, 0, -1)]
        cases = [
            (BankContent.APPLE, apple_match(matched=True, kind=BuildOutcome.MATCHED), {}, "secondary: Apple firmware 7.8.1"),
            (BankContent.APPLE_WITH_BOOT_HOOK, apple_match(hook=True), {},
             "secondary: Apple firmware 7.8.1, with the boot hook"),
            (BankContent.NO_MATCH, apple_match(), {"compared_versions": nine},
             "secondary: matches none of the 9 firmware versions Apple publishes for syAP 116 (7.1 to 7.9)"),
            (BankContent.NO_MATCH, apple_match(), {"compared_versions": ["7.8.1"]},
             "secondary: does not match the firmware Apple publishes for syAP 116 (7.8.1)"),
            (BankContent.NO_MATCH, apple_match(scope="version"), {}, "secondary: does not match Apple firmware 7.8.1"),
            (BankContent.NO_MATCH, apple_match(scope="file"), {}, "secondary: does not match the Apple firmware in catalog"),
            (BankContent.UNCHECKED, apple_match(kind=BuildOutcome.DOWNLOAD_FAILED), {},
             "secondary: not checked; 7.8.1 could not be downloaded"),
            (BankContent.UNCHECKED, apple_match(kind=BuildOutcome.UNUSABLE), {},
             "secondary: not checked; 7.8.1 could not be used"),
            (BankContent.UNCHECKED, apple_match(kind=BuildOutcome.KEY_MISSING), {},
             "secondary: not checked; 7.8.1 could not be decrypted"),
            (BankContent.BOOT_HOOK_NOT_IN_CATALOG, apple_match(), {},
             "secondary: has the boot hook, but the firmware it was patched from is not in Apple's catalog"),
            (BankContent.UNRECOGNIZED, apple_match(), {},
             "secondary: matches no Apple firmware, and its boot script is not recognized"),
        ]
        for content, match, verdict, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(self.line(content, match, **verdict), expected)

    def test_a_match_without_a_version_names_its_file(self) -> None:
        match = replace(apple_match(matched=True, kind=BuildOutcome.MATCHED), template_version=None,
                        template_source="/tmp/7.8.1.basebinary")
        self.assertEqual(self.line(BankContent.APPLE, match), "secondary: the Apple firmware in /tmp/7.8.1.basebinary")


class CatalogBootHookTests(unittest.TestCase):
    def test_a_patched_bank_matches_its_build_with_the_boot_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, serve_apple_catalog(("7.8.1", firmware_template(STOCK, product_id=113))):
            match = find_apple_firmware_match(analysis(patched_bank(STOCK)), syap="113", firmware_template=None,
                                              cache_dir=Path(tmp))

        self.assertFalse(match.matched)
        self.assertTrue(match.matched_with_boot_hook)
        self.assertEqual(match.template_version, "7.8.1")
        self.assertEqual([check.outcome for check in match.verdict.checks], [BuildOutcome.MATCHED_WITH_HOOK])
        self.assertIs(bank_content("already_patched", match), BankContent.APPLE_WITH_BOOT_HOOK)


if __name__ == "__main__":
    unittest.main()
