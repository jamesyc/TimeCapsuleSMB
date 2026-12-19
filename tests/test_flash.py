from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from pathlib import Path
import zlib


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

import timecapsulesmb.flash as flash_module
from timecapsulesmb import apple_firmware
from timecapsulesmb.apple_firmware import APPLE_FIRMWARE_CATALOG_URL
from timecapsulesmb.basebinary import BasebinaryKey, parse_nested_basebinary
from timecapsulesmb.flash_catalog import TemplateBuildError
from timecapsulesmb.flash_payloads import (
    choose_patch_build,
    find_apple_firmware_match,
    hooked_payload,
)
from timecapsulesmb.services import flash as flash_service
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.flash import default_flash_backup_root
from timecapsulesmb.flash import (
    PATCHED_LOGIN_SCRIPT,
    STOCK_LOGIN_NETBSD4_DUMMY,
    FlashAnalysisError,
    analyze_bank,
    bank_is_build_with_boot_hook,
    classify_login,
    find_gzip_member,
    find_footer,
    footer_reads,
    hook_image,
    sha256_hex,
    inspection_to_jsonable,
)
from timecapsulesmb.integrations.acp import ACPAuthError
from timecapsulesmb.flash_payloads import AcpFlashPayload
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.app.contracts import flash_plan_payload
from timecapsulesmb.flash_boot import BootState, FollowUp
from timecapsulesmb.flash_record import WriteRecord
from timecapsulesmb.flash_workflow import FlashPlan, require_primary_patch_ready
from timecapsulesmb.telemetry.operation import telemetry_details_from_payload
from timecapsulesmb.transport.ssh import SshConnection, SshError

from tests.release_world import Release, ReleaseWorld
from tests.flash_fixtures import (
    LIVE_LOGIN_PRIMARY,
    LIVE_LOGIN_SECONDARY,
    acpd_checksum,
    bank_checksum,
    bank_end_offset,
    build_url,
    download_url,
    firmware_template,
    flash_inputs,
    inspect_banks,
    make_bank,
    make_payload,
    patched_bank,
    serve_apple_catalog,
    with_flipped_byte,
    without_footer,
    save_live_login_backup,
    zopfli_available,
)


class FlashAnalysisTests(unittest.TestCase):
    def test_service_read_flash_inputs_normalizes_syap_and_reads_login_last(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        primary = b"primary"
        secondary = b"secondary"
        login = b"login"
        logs: list[str] = []
        with mock.patch("timecapsulesmb.services.flash.run_ssh_capture_bytes", side_effect=[primary, secondary, login]) as capture:
            with mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=[11, 22, 113]) as get_property:
                inputs = flash_service.read_flash_inputs(connection, acp_host="10.0.0.2", password="pw", log=logs.append)

        self.assertEqual(inputs.primary, primary)
        self.assertEqual(inputs.secondary, secondary)
        self.assertEqual(inputs.cks1, 11)
        self.assertEqual(inputs.cks2, 22)
        self.assertEqual(inputs.syap, "113")
        self.assertEqual(inputs.live_login, login)
        self.assertEqual(capture.call_count, 3)
        self.assertEqual([call.args[2] for call in get_property.mock_calls], ["cks1", "cks2", "syAP"])
        self.assertIn("Reading live /etc/rc.d/LOGIN...", logs)

    def test_read_flash_inputs_rereads_each_banks_last_block(self) -> None:
        # The second read is the dump's own last block read again, so a footer
        # word misread once shows as two reads that disagree.
        block = flash_service.FLASH_READ_BLOCK_SIZE
        banks = {
            "/dev/rflash0.raw": bytes(range(256)) * (2 * block // 256),
            "/dev/rflash1.raw": b"\x5a" * (2 * block - 32) + bytes(range(32)),
        }
        commands: list[str] = []

        def capture(_connection, command: str, **_kwargs: object) -> bytes:
            commands.append(command)
            if "LOGIN" in command:
                return b"login"
            device = command.split("if=")[1].split()[0]
            if "skip=" not in command:
                return banks[device]
            # The secondary's read comes back short: whatever came back is kept.
            return banks[device][block:] if device == "/dev/rflash0.raw" else banks[device][block:-40]

        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        with mock.patch("timecapsulesmb.services.flash.run_ssh_capture_bytes", side_effect=capture), \
                mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=[11, 22, 113]):
            inputs = flash_service.read_flash_inputs(connection, acp_host="10.0.0.2", password="pw")

        self.assertEqual(commands[2:4], [
            f"/bin/dd if=/dev/rflash0.raw bs={block} skip=1 count=1 2>/dev/null",
            f"/bin/dd if=/dev/rflash1.raw bs={block} skip=1 count=1 2>/dev/null",
        ])
        self.assertEqual(inputs.primary_footer_reread, banks["/dev/rflash0.raw"][-32:])
        self.assertEqual(inputs.secondary_footer_reread, banks["/dev/rflash1.raw"][block:-40])

    def test_a_bank_that_is_not_whole_blocks_is_not_read_again(self) -> None:
        # No block ends at its footer slot; the dump and ACPd's read decide alone.
        block = flash_service.FLASH_READ_BLOCK_SIZE
        for size in (7, block + block // 2):
            with self.subTest(size=size):
                bank = b"\x00" * size
                with mock.patch("timecapsulesmb.services.flash.run_ssh_capture_bytes", side_effect=[bank, bank, b"login"]) as capture, \
                        mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=[11, 22, 113]):
                    inputs = flash_service.read_flash_inputs(
                        SshConnection("root@10.0.0.2", "pw", "-o foo"), acp_host="10.0.0.2", password="pw",
                    )
                self.assertEqual(capture.call_count, 3)
                self.assertIsNone(inputs.primary_footer_reread)
                self.assertIsNone(inputs.secondary_footer_reread)

    def test_a_backup_goes_on_after_a_release_that_began_while_the_banks_were_read(self) -> None:
        # The preflight found ACPd's port open; reading the banks takes minutes.
        for held in ("cks1", "cks2", "syAP"):
            with self.subTest(held=held):
                world = ReleaseWorld()
                values = {"cks1": 11, "cks2": 22, "syAP": 113}
                read = world.acp_read(lambda _host, _password, name: values[name])

                def get_property(host: str, password: str, name: str) -> object:
                    if name == held and not world.releases:
                        world.releases.append(Release(world.now))
                    return read(host, password, name)

                heard: list[str] = []
                with world.patched(), \
                        mock.patch("timecapsulesmb.services.flash.run_ssh_capture_bytes", return_value=b"bank"), \
                        mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=get_property):
                    inputs = flash_service.read_flash_inputs(
                        SshConnection("root@10.0.0.2", "pw", "-o foo"), acp_host="10.0.0.2", password="pw",
                        callbacks=OperationCallbacks(log_summary=lambda summary: heard.append(summary.key)))
                self.assertEqual((inputs.cks1, inputs.cks2, inputs.syap), (11, 22, "113"))
                self.assertEqual((world.stops, heard), ([277], ["acpd.waiting_for_network", "acpd.stopped_stuck_release"]))

    def test_service_read_flash_inputs_stops_before_login_when_acp_fails(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        with mock.patch("timecapsulesmb.services.flash.run_ssh_capture_bytes", side_effect=[b"primary", b"secondary"]) as capture:
            with mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=ACPAuthError("bad password")):
                with self.assertRaises(FlashAnalysisError) as raised:
                    flash_service.read_flash_inputs(connection, acp_host="10.0.0.2", password="pw")

        self.assertEqual(capture.call_count, 2)
        self.assertIn("ACP property cks1 read failed", str(raised.exception))

    def test_service_read_flash_inputs_stops_before_acp_when_secondary_read_fails(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        with mock.patch("timecapsulesmb.services.flash.run_ssh_capture_bytes", side_effect=[b"primary", SshError("rc=255")]):
            with mock.patch("timecapsulesmb.services.flash.get_property_int") as get_property:
                with self.assertRaises(SshError):
                    flash_service.read_flash_inputs(connection, acp_host="10.0.0.2", password="pw")

        get_property.assert_not_called()

    def test_service_validation_dump_preserves_validation_and_ssh_read_logs(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        logs: list[str] = []
        with mock.patch("timecapsulesmb.services.flash.run_ssh_capture_bytes", return_value=b"bank") as capture:
            payload = flash_service.dump_remote_bank_for_validation(connection, "/dev/rflash0.raw", log=logs.append)

        self.assertEqual(payload, b"bank")
        capture.assert_called_once_with(connection, "/bin/dd if=/dev/rflash0.raw bs=65536 2>/dev/null", timeout=180)
        self.assertEqual(
            logs,
            [
                "Reading back written firmware bank from /dev/rflash0.raw...",
                "SSH: /bin/dd if=/dev/rflash0.raw bs=65536 2>/dev/null",
            ],
        )

    def test_find_footer_and_gzip_member_ignore_false_gzip_signature(self) -> None:
        bank = make_bank(extra_gzip_magic=b"\x1f\x8b\x08bad")
        footer = find_footer(bank)
        member = find_gzip_member(bank, footer)

        self.assertGreater(member.offset, 0)
        self.assertIn(STOCK_LOGIN_NETBSD4_DUMMY, member.decompressed)

    def test_find_footer_rejects_short_buffers(self) -> None:
        with self.assertRaises(FlashAnalysisError) as raised:
            find_footer(b"short")

        self.assertIn("expected exactly one valid footer, found 0", str(raised.exception))

    def test_find_gzip_member_skips_reserved_flag_candidates_before_decompressing(self) -> None:
        bank = make_bank(extra_gzip_magic=b"\x1f\x8b\x08\xe0bad")
        footer = find_footer(bank)

        with mock.patch("timecapsulesmb.flash._decompress_gzip_member", wraps=flash_module._decompress_gzip_member) as decompress_mock:
            member = find_gzip_member(bank, footer)

        self.assertIn(STOCK_LOGIN_NETBSD4_DUMMY, member.decompressed)
        self.assertEqual(decompress_mock.call_count, 1)

    def test_find_footer_ignores_empty_prefix_padding_false_positive(self) -> None:
        bank = bytearray(make_bank())
        expected = find_footer(bytes(bank))
        bank[expected.offset - 12 : expected.offset - 4] = b"\x00\x00\x00\x01\x00\x00\x00\x00"

        footer = find_footer(bytes(bank))

        self.assertEqual(footer, expected)

    def test_find_footer_caches_adler32_by_candidate_end_offset(self) -> None:
        bank = bytearray(make_bank())
        footer = find_footer(bytes(bank))
        false_candidate = struct.pack(">II", 0, footer.end_offset)
        bank[footer.offset - 16 : footer.offset - 8] = false_candidate
        bank[footer.offset - 8 : footer.offset] = false_candidate
        original_adler32 = zlib.adler32
        calls_by_length: dict[int, int] = {}

        def counting_adler32(data: bytes | memoryview) -> int:
            calls_by_length[len(data)] = calls_by_length.get(len(data), 0) + 1
            return original_adler32(data)

        with mock.patch("timecapsulesmb.flash.zlib.adler32", side_effect=counting_adler32):
            found = find_footer(bytes(bank))

        self.assertEqual(found.offset, footer.offset)
        self.assertEqual(calls_by_length[footer.end_offset], 1)

    def test_classify_stock_login_as_patchable(self) -> None:
        login = classify_login(b"prefix" + STOCK_LOGIN_NETBSD4_DUMMY + b"\x00")

        self.assertEqual(login.classification, "stock")
        self.assertTrue(login.patchable)
        self.assertEqual(login.length, len(STOCK_LOGIN_NETBSD4_DUMMY))

    def test_classify_already_patched_login(self) -> None:
        login = classify_login(b"prefix" + PATCHED_LOGIN_SCRIPT + b"\x00")

        self.assertEqual(login.classification, "already_patched")
        self.assertFalse(login.patchable)

    def test_classify_mixed_stock_and_patched_login_as_unknown(self) -> None:
        login = classify_login(STOCK_LOGIN_NETBSD4_DUMMY + b"\x00" + PATCHED_LOGIN_SCRIPT)

        self.assertEqual(login.classification, "unknown")
        self.assertFalse(login.patchable)
        self.assertEqual(login.match_count, 2)

    def test_classify_duplicate_stock_login_as_unknown(self) -> None:
        login = classify_login(STOCK_LOGIN_NETBSD4_DUMMY + b"\x00" + STOCK_LOGIN_NETBSD4_DUMMY)

        self.assertEqual(login.classification, "unknown")
        self.assertFalse(login.patchable)
        self.assertEqual(login.match_count, 2)

    def test_unknown_login_refuses_patch(self) -> None:
        login = classify_login(b"#!/bin/sh\n# PROVIDE: LOGIN\nexit 0\n")

        self.assertEqual(login.classification, "unknown")
        self.assertFalse(login.patchable)

    def test_hook_image_changes_only_the_boot_script(self) -> None:
        bank = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        prefix = bank[: bank_end_offset(bank)]
        with zopfli_available():
            first, second = hook_image(prefix), hook_image(prefix)

        self.assertEqual(first, second)
        self.assertEqual(len(first), len(prefix))
        member = find_gzip_member(first, find_footer(patched_bank(bank)))
        self.assertEqual(classify_login(member.decompressed).classification, "already_patched")
        analysis = analyze_bank(name="primary", device="/dev/rflash0.raw", data=patched_bank(bank),
                                acp_checksum=bank_checksum(patched_bank(bank)), os_release="4.0_STABLE")
        self.assertTrue(bank_is_build_with_boot_hook(analysis, prefix))

    def test_inspection_never_compresses(self) -> None:
        # Patch builds its image from the build it writes, at planning time.
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        with mock.patch("timecapsulesmb.flash._load_zopfli_gzip", side_effect=AssertionError("inspection compressed")):
            inspection = inspect_banks(primary, secondary)

        self.assertEqual(inspection.active_bank, "primary")
        self.assertEqual(inspection.os_release, "4.0_STABLE")

    def test_missing_zopfli_reports_bootstrap_message(self) -> None:
        bank = make_bank()

        with mock.patch("timecapsulesmb.flash._load_zopfli_gzip", side_effect=ModuleNotFoundError("zopfli")):
            with self.assertRaises(FlashAnalysisError) as raised:
                hook_image(bank[: bank_end_offset(bank)])

        self.assertIn("Failed to load zopfli", str(raised.exception))
        self.assertIn("bootstrap", str(raised.exception))

    def test_a_hooked_member_that_no_longer_fits_is_refused(self) -> None:
        bank = make_bank(release=b"NetBSD 4.0_STABLE #0: current")

        class TooLargeZopfliGzip:
            @staticmethod
            def compress(_data: bytes, **_kwargs) -> bytes:
                return b"z" * 100000

        with mock.patch("timecapsulesmb.flash._load_zopfli_gzip", return_value=TooLargeZopfliGzip):
            with self.assertRaisesRegex(FlashAnalysisError, "zopfli-gzip=100000"):
                hook_image(bank[: bank_end_offset(bank)])

    def test_only_apples_boot_script_is_hooked(self) -> None:
        for login, classification in (
            (PATCHED_LOGIN_SCRIPT, "already_patched"),
            (b"#!/bin/sh\n# PROVIDE: LOGIN\nexit 0\n", "unknown"),
        ):
            bank = make_bank(login=login)
            with self.subTest(classification=classification), zopfli_available():
                with self.assertRaisesRegex(FlashAnalysisError, f"LOGIN classification is {classification}; expected stock"):
                    hook_image(bank[: bank_end_offset(bank)])

    def test_write_decisions_before_a_plan(self) -> None:
        # Planning a write replaces these lines (services.flash); a bank that
        # could not be read says why.
        unreadable = bytearray(make_bank(release=b"NetBSD 4.0_BETA2 #0: old"))
        unreadable[-32] ^= 0x01
        for login in (PATCHED_LOGIN_SCRIPT, STOCK_LOGIN_NETBSD4_DUMMY, b"#!/bin/sh\n# PROVIDE: LOGIN\nexit 0\n"):
            primary = make_bank(login=login, release=b"NetBSD 4.0_STABLE #0: current")
            banks = inspection_to_jsonable(inspect_banks(primary, bytes(unreadable)))["banks"]
            with self.subTest(login=login[:20]):
                self.assertEqual(banks[0]["write_decision"], "no firmware write planned")
                self.assertTrue(banks[1]["write_decision"].startswith("bank inspection failed: "), banks[1])

    def test_analyze_bank_marks_acp_checksum_mismatch(self) -> None:
        bank = make_bank()
        analysis = analyze_bank(name="primary", device="/dev/rflash0.raw", data=bank, acp_checksum=0, os_release="4.0")

        self.assertFalse(analysis.acp_checksum_matches)
        self.assertFalse(analysis.passes_bank_checks)

    def test_acp_checksum_mismatch_fails_the_banks_checks(self) -> None:
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")

        inspection = inspect_banks(primary, secondary, cks1=0)
        assert inspection.primary.analysis is not None

        # ACPd's read finds no footer while this read passes: the two reads
        # disagree, so no bank is named, and the bank fails a write's checks.
        self.assertIsNone(inspection.active_bank)
        self.assertIs(inspection.boot.state, BootState.READS_DISAGREE)
        self.assertFalse(inspection.primary.analysis.passes_bank_checks)
        self.assertFalse(inspection.primary.passes_bank_checks)
        self.assertIn("cks1 mismatch", inspection.primary.analysis.bank_check_failures[0])
        # The patch preflight refuses a bank whose ACP checksum does not validate.
        with self.assertRaises(FlashAnalysisError):
            require_primary_patch_ready(inspection)

    def test_bad_footer_raises(self) -> None:
        bank = bytearray(make_bank())
        footer = find_footer(bytes(bank))
        bank[footer.offset] ^= 0x01

        with self.assertRaises(FlashAnalysisError):
            find_footer(bytes(bank))

    def test_boot_state_for_each_pair_of_banks(self) -> None:
        # boot_info's rule for every mix of footer reads and LOGIN scripts is in
        # tests/test_flash_boot.py (BootInfoTests); these rows check what
        # inspection hands it from each bank and the running LOGIN.
        stock = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        hooked = make_bank(login=PATCHED_LOGIN_SCRIPT, release=b"NetBSD 4.0_STABLE #0: current")
        erased = b"\xff" * len(stock)
        flaky = with_flipped_byte(stock)
        cases = [
            # (primary, secondary, ACPd's reads of them, state, starts from); the device runs Apple's LOGIN.
            # The primary's LOGIN, not the secondary's, beside the running one: patched, not yet power-cycled.
            (hooked, stock, None, BootState.HOOK_WAITS_FOR_POWER_CYCLE, "primary"),
            # An erased footer (an interrupted write) skips the primary; both reads agree.
            (without_footer(stock), stock, None, BootState.PRIMARY_DAMAGED, "secondary"),
            (without_footer(stock), erased, None, BootState.NOTHING_BOOTABLE, None),
            # Started unchecked, but ACPd would not copy it and it may not
            # start: no bank is claimed to start.
            (without_footer(stock), without_footer(stock), None, BootState.NOTHING_BOOTABLE, None),
            # Both reads fail a changed byte: damage.
            (flaky, stock, None, BootState.PRIMARY_DAMAGED, "secondary"),
            # This read flips a bit that ACPd's read does not: no damage is claimed.
            (flaky, erased, (acpd_checksum(stock), acpd_checksum(erased)), BootState.READS_DISAGREE, None),
            # A damaged primary beside a secondary whose two reads disagree.
            (without_footer(stock), flaky, (None, acpd_checksum(stock)), BootState.READS_DISAGREE, None),
        ]
        for primary, secondary, acpd, state, starts_from in cases:
            with self.subTest(state=state.value, starts_from=starts_from):
                cks1, cks2 = acpd or (None, None)
                inspection = inspect_banks(primary, secondary, cks1=cks1, cks2=cks2, live_login=STOCK_LOGIN_NETBSD4_DUMMY)
                self.assertEqual(inspection.boot.state, state)
                self.assertEqual(inspection.boot.starts_from, starts_from)
                self.assertEqual(inspection.active_bank, starts_from)
                payload = inspection_to_jsonable(inspection)
                self.assertEqual(payload["boot"]["state"], state.value)
                self.assertEqual(payload["active_bank"], starts_from)
                self.assertEqual(payload["boot"]["needs_attention"],
                                 state not in (BootState.IN_SYNC, BootState.UNKNOWN))

    def test_a_secondary_with_its_first_word_erased_is_no_fallback(self) -> None:
        # Its footer passes, but the bootloader starts a secondary only when its
        # first word is set: with the primary damaged, nothing would start.
        stock = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        damaged = with_flipped_byte(stock, len(stock) - 32)
        erased = b"\xff" * 4 + stock[4:]
        erased = erased[:-32] + struct.pack(">I", acpd_checksum(erased)) + erased[-28:]
        for secondary, state in ((stock, BootState.PRIMARY_DAMAGED), (erased, BootState.NOTHING_BOOTABLE)):
            with self.subTest(state=state.value):
                inspection = inspect_banks(damaged, secondary, live_login=STOCK_LOGIN_NETBSD4_DUMMY,
                                           primary_footer_reread=damaged[-32:], secondary_footer_reread=secondary[-32:])
                self.assertEqual(inspection.secondary.first_word_erased, secondary is erased)
                self.assertEqual(footer_reads(inspection.secondary)[0], "intact")
                self.assertIs(inspection.boot.state, state)

    def test_a_second_read_of_the_footer_slot_decides_whether_the_footer_is_damaged(self) -> None:
        stock = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        # One bit of the footer's checksum word misread by this read only:
        # ACPd's own adler32 of the data is still the stored one.
        misread_footer = with_flipped_byte(stock, len(stock) - 32)
        cases = [
            # (the dump, the second read of its footer slot, footer_reads, state)
            (stock, stock[-32:], "intact", BootState.IN_SYNC),
            (misread_footer, stock[-32:], "mismatch", BootState.READS_DISAGREE),
            # The same word twice: the flash itself holds it, so the bootloader skips the bank.
            (misread_footer, misread_footer[-32:], "damaged", BootState.PRIMARY_DAMAGED),
            # A second read that came back short counts as a disagreeing one.
            (stock, b"", "mismatch", BootState.READS_DISAGREE),
            # Older backups read the slot once: the dump and ACPd's read decide alone.
            (misread_footer, None, "damaged", BootState.PRIMARY_DAMAGED),
        ]
        for primary, reread, reads, state in cases:
            with self.subTest(reads=reads, state=state.value, reread=None if reread is None else len(reread)):
                inspection = inspect_banks(primary, stock, live_login=STOCK_LOGIN_NETBSD4_DUMMY,
                                           primary_footer_reread=reread, secondary_footer_reread=stock[-32:])
                self.assertEqual(footer_reads(inspection.primary)[0], reads)
                self.assertIs(inspection.boot.state, state)
                if reads == "mismatch" and reread is not None and reread != primary[-32:]:
                    self.assertIn("two reads of the primary bank's footer slot", footer_reads(inspection.primary)[1])

    def test_planning_from_a_saved_backup_uses_its_recorded_running_login(self) -> None:
        primary = make_bank(login=PATCHED_LOGIN_SCRIPT, release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        cases = [
            ({"classification": "stock"}, "stock", BootState.HOOK_WAITS_FOR_POWER_CYCLE),
            ({"classification": "already_patched"}, "already_patched", BootState.IN_SYNC),
            # A backup saved before the classification was recorded.
            ({"size": 0}, None, BootState.UNKNOWN),
        ]
        for live_login, running, state in cases:
            with self.subTest(state=state.value), tempfile.TemporaryDirectory() as tmp:
                backup_dir = Path(tmp)
                flash_service.save_flash_banks(backup_dir=backup_dir, primary=primary, secondary=secondary)
                flash_service.save_flash_manifest(backup_dir=backup_dir, manifest={
                    "operation": "read_only",
                    "backup_dir": str(backup_dir),
                    "syap": "116",
                    "os_release": "4.0_STABLE",
                    "files": {
                        "primary": str(backup_dir / "primary.raw"),
                        "secondary": str(backup_dir / "secondary.raw"),
                        "manifest": str(backup_dir / "manifest.json"),
                    },
                    "live_login": live_login,
                    "banks": [
                        {"name": "primary", "acp_checksum": f"0x{acpd_checksum(primary):08x}"},
                        {"name": "secondary", "acp_checksum": f"0x{acpd_checksum(secondary):08x}"},
                    ],
                })

                bundle = flash_service.inspect_backup(backup_dir, operation="check_apple")

                self.assertEqual(bundle.inspection.running_login, running)
                self.assertEqual(bundle.inspection.boot.state, state)
                self.assertEqual(bundle.manifest["boot"]["state"], state.value)
                self.assertEqual(bundle.manifest["active_bank"], "primary")

    def test_inspect_flash_banks_keeps_invalid_secondary_status_without_raising(self) -> None:
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")

        # ACPd still reports the checksum of the bank the read was meant to be.
        inspection = inspect_banks(primary, b"not a valid firmware bank", cks2=acpd_checksum(primary))
        payload = inspection_to_jsonable(inspection)

        self.assertEqual(inspection.active_bank, "primary")
        self.assertTrue(inspection.primary.backup_valid)
        self.assertFalse(inspection.secondary.backup_valid)
        self.assertIn("expected exactly one valid footer", inspection.secondary.error or "")
        self.assertEqual(payload["banks"][1]["footer"], None)
        self.assertIn("expected exactly one valid footer", payload["banks"][1]["analysis_error"])


class FlashBackupServiceTests(unittest.TestCase):
    """The backup a run saves is what planning reads back, for the CLI and the app."""

    def test_a_saved_backup_whose_footer_reads_disagree_refuses_every_write(self) -> None:
        # The second read of the footer slot is saved with the backup, so a
        # plan made from it later still knows which bank starts is not clear.
        misread = bytes([LIVE_LOGIN_PRIMARY[-32] ^ 0x01]) + LIVE_LOGIN_PRIMARY[-31:]
        inputs = flash_inputs(LIVE_LOGIN_PRIMARY, LIVE_LOGIN_SECONDARY, syap="116", live_login=PATCHED_LOGIN_SCRIPT,
                              primary_footer_reread=misread, secondary_footer_reread=LIVE_LOGIN_SECONDARY[-32:])
        target = SimpleNamespace(acp_host="10.0.0.2", compatibility=SimpleNamespace(os_release="4.0_STABLE"))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.apple_firmware.http_get") as http_get:
            backup_dir = Path(tmp)
            flash_service.save_flash_backup(target=target, inputs=inputs, backup_dir=backup_dir)
            for operation, force in (("patch", False), ("patch", True), ("restore", False)):
                seen: list = []
                with self.subTest(operation=operation, force=force), zopfli_available():
                    with self.assertRaises(FlashAnalysisError) as raised:
                        flash_service.plan_flash_from_backup(
                            backup_dir=backup_dir, operation=operation, force=force,
                            firmware_template=None, firmware_version=None, on_inspected=seen.append,
                        )
                    self.assertEqual(raised.exception.code, ErrorCode.FLASH_READS_DISAGREE)
                    # The caller still records the device's state.
                    self.assertEqual([inspection.boot.state for inspection in seen], [BootState.READS_DISAGREE])
        http_get.assert_not_called()

    PRIMARY = LIVE_LOGIN_PRIMARY

    def save_backup(self, backup_dir: Path):
        stages: list[str] = []
        logs: list[str] = []
        bundle = save_live_login_backup(backup_dir, log=logs.append, stage=stages.append)
        return bundle, stages, logs

    def restore_payload(self) -> AcpFlashPayload:
        end = bank_end_offset(self.PRIMARY)
        return AcpFlashPayload(
            data=b"payload",
            expected_prefix=self.PRIMARY[:end],
            expected_login_classification="stock",
            template_source="test",
            template_path=Path("/tmp/template.basebinary"),
            template_product_id="116",
            template_version="7.8.1",
            template_sha256="template-sha",
            payload_sha256="payload-sha",
            key_id="test-key",
            inner_model=116,
            inner_version=0x00070801,
            inner_payload_size=end,
        )

    def plan_restore(self, backup_dir: Path):
        with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank", return_value=self.restore_payload()):
            return flash_service.plan_flash_from_backup(
                backup_dir=backup_dir,
                operation="restore",
                force=False,
                firmware_template=None,
                firmware_version=None,
            )

    def test_save_writes_a_read_only_manifest_with_the_running_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            bundle, stages, logs = self.save_backup(backup_dir)
            saved = flash_service.load_flash_manifest(backup_dir)
            raw_primary = (backup_dir / "primary.raw").read_bytes()

        self.assertEqual(stages, ["save_raw_backup", "analyze_flash", "save_backup"])
        self.assertEqual(logs, [
            f"Saving raw flash backup to {backup_dir.resolve()}...",
            "Analyzing flash banks...",
            "Writing flash manifest...",
        ])
        self.assertEqual(raw_primary, self.PRIMARY)
        self.assertEqual(saved, bundle.manifest)
        self.assertEqual(saved["operation"], "read_only")
        self.assertEqual(saved["syap"], "116")
        self.assertEqual(saved["live_login"]["classification"], "already_patched")
        self.assertEqual(saved["running_login"], "already_patched")
        self.assertEqual(saved["boot"], {"state": "in_sync", "needs_attention": False, "refusal_code": None})
        self.assertNotIn("active_selection", saved)
        # A backup builds no patch: patch builds its image from the build it writes.
        self.assertTrue(all("patch" not in bank for bank in saved["banks"]))
        self.assertEqual({bank["write_decision"] for bank in saved["banks"]}, {"backup only; no firmware write planned"})
        self.assertEqual(sorted(saved["files"]), ["manifest", "primary", "secondary"])

    def test_planning_from_the_saved_backup_keeps_the_running_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            self.save_backup(backup_dir)
            bundle, plan = self.plan_restore(backup_dir)

        assert plan is not None and plan.target_bank is not None
        self.assertEqual(plan.target_bank.name, "primary")
        self.assertEqual(bundle.inspection.running_login, "already_patched")
        self.assertIs(bundle.inspection.boot.state, BootState.IN_SYNC)
        self.assertEqual(bundle.manifest["operation"], "restore")
        self.assertNotIn("flash_plan_error", bundle.manifest)

    def test_plan_failure_is_recorded_and_replaces_an_earlier_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            self.save_backup(backup_dir)
            self.plan_restore(backup_dir)
            self.assertIn("flash_plan", flash_service.load_flash_manifest(backup_dir))
            with mock.patch(
                "timecapsulesmb.services.flash.plan_from_operation",
                side_effect=FlashAnalysisError("Refusing to restore"),
            ):
                with self.assertRaisesRegex(FlashAnalysisError, "Refusing to restore"):
                    flash_service.plan_flash_from_backup(
                        backup_dir=backup_dir,
                        operation="check_apple",
                        force=False,
                        firmware_template=None,
                        firmware_version="7.8.1",
                    )
            saved = flash_service.load_flash_manifest(backup_dir)

        self.assertEqual(saved["flash_plan_error"], {"stage": "plan_flash", "message": "Refusing to restore"})
        self.assertNotIn("flash_plan", saved)
        self.assertEqual(saved["operation"], "check_apple")
        self.assertEqual(saved["flash_plan_params"]["firmware_version"], "7.8.1")

    def test_a_later_successful_plan_clears_the_recorded_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            self.save_backup(backup_dir)
            with mock.patch("timecapsulesmb.services.flash.plan_from_operation", side_effect=FlashAnalysisError("no")):
                with self.assertRaises(FlashAnalysisError):
                    self.plan_restore(backup_dir)
            self.plan_restore(backup_dir)
            saved = flash_service.load_flash_manifest(backup_dir)

        self.assertNotIn("flash_plan_error", saved)
        self.assertEqual(saved["flash_plan"]["mode"], "restore")

    def test_failure_before_planning_leaves_the_manifest_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            self.save_backup(backup_dir)
            (backup_dir / "manifest.json").write_text(
                (backup_dir / "manifest.json").read_text().replace('"syap": "116"', '"syap": ""'),
            )
            with self.assertRaisesRegex(FlashAnalysisError, "missing syAP"):
                self.plan_restore(backup_dir)
            saved = flash_service.load_flash_manifest(backup_dir)

        self.assertNotIn("flash_plan_error", saved)
        self.assertEqual(saved["operation"], "read_only")

    def test_a_new_plan_drops_an_earlier_record_that_left_the_banks_alone(self) -> None:
        earlier_records = [
            WriteRecord().not_needed().without_reboot(FollowUp.RESTART),
            WriteRecord().cancelled(stage="confirm_write", message="no"),
            WriteRecord().failed(stage="pre_write_validation", message="ACPd refused the connection"),
        ]
        for earlier in earlier_records:
            with self.subTest(status=earlier.status.value), tempfile.TemporaryDirectory() as tmp:
                backup_dir = Path(tmp) / "backup"
                self.save_backup(backup_dir)
                bundle, plan = self.plan_restore(backup_dir)
                flash_service.save_write_record(bundle=bundle, plan=plan, record=earlier)

                bundle, plan = self.plan_restore(backup_dir)
                saved = flash_service.load_flash_manifest(backup_dir)

                self.assertNotIn("write_outcome", saved)
                self.assertEqual(saved["flash_plan"]["mode"], "restore")
                # What follows a write cannot attach itself to the earlier run's record.
                with self.assertRaises(ValueError):
                    flash_service.saved_write_record(bundle)
                # The plan's telemetry says nothing about the earlier write.
                details = telemetry_details_from_payload("flash", {"action": "plan"}, flash_plan_payload(saved))
                self.assertNotIn("after_write", details)
                self.assertNotIn("write_may_have_modified_device", details)

    def test_a_record_that_may_have_changed_the_banks_refuses_the_plan_and_stays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            self.save_backup(backup_dir)
            bundle, plan = self.plan_restore(backup_dir)
            flash_service.save_write_record(bundle=bundle, plan=plan,
                                            record=WriteRecord().attempting(stage="write_primary_bank"))

            with self.assertRaises(FlashAnalysisError) as raised:
                self.plan_restore(backup_dir)
            saved = flash_service.load_flash_manifest(backup_dir)

        self.assertIs(raised.exception.code, ErrorCode.FLASH_BACKUP_OUTDATED)
        self.assertEqual(saved["write_outcome"]["status"], "attempting")
        self.assertTrue(saved["write_outcome"]["write_may_have_modified_device"])

    def test_flash_write_waits_600_seconds_for_acpd_to_finish_the_bank(self) -> None:
        # ACPd replies only after it has erased, written and verified the bank;
        # field writes took up to 200 s and a 300 s wait cut some replies off.
        target = SimpleNamespace(
            router_mac=None,
            connection=SshConnection("root@10.0.0.2", "pw", "-o foo"),
            acp_host="10.0.0.2",
            compatibility=SimpleNamespace(os_release="4.0_STABLE"),
        )
        plan = SimpleNamespace(
            target_name="primary", target_bank=SimpleNamespace(name="primary"), payload=object(), secondary_refresh=None,
            write_requested=True,
        )
        with mock.patch("timecapsulesmb.services.flash.save_write_record", side_effect=lambda **kw: kw["record"]) as record:
            # The real write tells write_flash_plan when it starts (on_writing).
            def written(**kwargs: object) -> dict[str, object]:
                kwargs["on_writing"]()  # type: ignore[operator]
                return {"bank": "primary"}

            with mock.patch("timecapsulesmb.services.flash.write_and_validate_plan", side_effect=written) as write:
                result = flash_service.write_flash_plan(target=target, bundle=object(), plan=plan)

        self.assertEqual(result, {"bank": "primary"})
        self.assertEqual(write.call_args.kwargs["timeout"], 600)
        self.assertEqual(
            [call.kwargs["record"].status.value for call in record.call_args_list],
            ["attempting", "validated"],
        )

    def test_a_failed_write_is_recorded_with_the_stage_it_reached(self) -> None:
        # write_flash_plan records the failure for the app and the CLI alike: the
        # stage it reached, and whether the write had started.
        target = SimpleNamespace(
            router_mac=None,
            connection=SshConnection("root@10.0.0.2", "pw", "-o foo"),
            acp_host="10.0.0.2",
            compatibility=SimpleNamespace(os_release="4.0_STABLE"),
        )
        plan = SimpleNamespace(
            target_name="primary", target_bank=SimpleNamespace(name="primary"), payload=object(), secondary_refresh=None,
            write_requested=True,
        )
        failure = FlashAnalysisError("Read-back firmware bank does not hold what was written after ACP write.")

        def refused(**_kwargs: object) -> dict[str, object]:
            raise FlashAnalysisError("Refusing to write the secondary bank through ACP: ACPd writes only the primary")

        def read_back_failed(**kwargs: object) -> dict[str, object]:
            kwargs["on_writing"]()  # type: ignore[operator]
            kwargs["on_written"]()  # type: ignore[operator]
            raise failure

        cases = [
            # (the write, stages heard, the failure's stage, the write had started)
            (refused, [], "pre_write_validation", False),
            (read_back_failed, ["write_primary_bank", "post_write_validation"], "post_write_validation", True),
        ]
        for write, stages, stage, started in cases:
            with self.subTest(stage=stage):
                heard: list[str] = []
                with mock.patch("timecapsulesmb.services.flash.save_write_record",
                                side_effect=lambda **kw: kw["record"]) as record, \
                        mock.patch("timecapsulesmb.services.flash.write_and_validate_plan", side_effect=write):
                    with self.assertRaises(FlashAnalysisError):
                        flash_service.write_flash_plan(target=target, bundle=object(), plan=plan, stage=heard.append)

                self.assertEqual(heard, stages)
                last = record.call_args_list[-1].kwargs["record"]
                self.assertEqual((last.status.value, last.stage, last.may_have_modified), ("failed", stage, started))
                self.assertEqual([call.kwargs["record"].status.value for call in record.call_args_list],
                                 ["attempting", "failed"] if started else ["failed"])

    def _write_with_a_full_disk(self, *, saves_before_full: int, read_back_fails: bool) -> dict[str, object]:
        """Run the primary write against a saved backup whose manifest saves
        during the write fail once `saves_before_full` have succeeded; ACP is
        faked, and only an on_sending that returns lets the write through."""
        target = SimpleNamespace(connection=SshConnection("root@10.0.0.2", "pw", "-o foo"), acp_host="10.0.0.2",
                                 compatibility=SimpleNamespace(os_release="4.0_STABLE"))
        plan = FlashPlan(mode="restore", target_bank=SimpleNamespace(name="primary", device="/dev/rflash0.raw"),
                         payload=make_payload(), apple_match=None, already_satisfied=False, follow_up=FollowUp.RESTART)
        sent: list[bytes] = []

        def flash(_host: str, _password: str, data: bytes, *, timeout: float, on_sending) -> SimpleNamespace:
            on_sending()
            sent.append(data)
            return SimpleNamespace(command=0x03, reply_body=b"")

        real_replace = os.replace
        saves = [0]

        def replace(source: object, destination: object) -> None:
            saves[0] += 1
            if saves[0] > saves_before_full:
                raise OSError(28, "No space left on device")
            real_replace(source, destination)

        heard: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp)
            manifest: dict[str, object] = {"backup_dir": str(backup_dir)}
            flash_service.save_flash_manifest(backup_dir=backup_dir, manifest=manifest)
            bundle = SimpleNamespace(manifest=manifest, backup_dir=backup_dir)
            with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank", side_effect=flash), \
                    mock.patch("timecapsulesmb.services.flash.dump_remote_bank",
                               side_effect=SshError("read-back timed out") if read_back_fails else None), \
                    mock.patch("timecapsulesmb.core.paths.os.replace", side_effect=replace):
                with self.assertRaises(FlashAnalysisError) as raised:
                    flash_service.write_flash_plan(target=target, bundle=bundle, plan=plan, stage=heard.append)
            on_disk = flash_service.load_flash_manifest(backup_dir).get("write_outcome")
            leftovers = [path.name for path in backup_dir.iterdir() if path.name != "manifest.json"]
        return {"error": raised.exception, "sent": sent, "heard": heard, "on_disk": on_disk,
                "in_memory": flash_service.saved_write_record(bundle), "leftovers": leftovers}

    def test_a_write_whose_record_cannot_be_saved_is_never_sent(self) -> None:
        # The full disk refuses the record that the write is about to start.
        run = self._write_with_a_full_disk(saves_before_full=0, read_back_fails=False)

        self.assertIs(run["error"].code, ErrorCode.OPERATION_FAILED)
        self.assertIn("nothing was written", str(run["error"]))
        self.assertIn("No space left on device", str(run["error"]))
        self.assertEqual((run["sent"], run["heard"]), ([], []))
        # The manifest keeps what it held: no record, so the backup still describes the banks.
        self.assertIsNone(run["on_disk"])
        self.assertEqual((run["in_memory"].status.value, run["in_memory"].may_have_modified), ("failed", False))
        self.assertEqual(run["leftovers"], [])

    def test_a_failure_record_that_cannot_be_saved_does_not_hide_the_failure(self) -> None:
        # "attempting" is saved, the write is sent, the read-back fails, and the
        # disk is full by the time the failure is recorded.
        run = self._write_with_a_full_disk(saves_before_full=1, read_back_fails=True)

        self.assertIs(run["error"].code, ErrorCode.FLASH_WRITE_NOT_VERIFIED)
        self.assertEqual(len(run["sent"]), 1)
        self.assertEqual(run["heard"], ["write_primary_bank", "post_write_validation"])
        # The manifest keeps "attempting", which is as cautious as the failure it could not save.
        self.assertEqual((run["on_disk"]["status"], run["on_disk"]["write_may_have_modified_device"]),
                         ("attempting", True))
        self.assertEqual((run["in_memory"].status.value, run["in_memory"].stage, run["in_memory"].may_have_modified),
                         ("failed", "post_write_validation", True))
        self.assertEqual(run["leftovers"], [])

    def test_a_plan_with_nothing_to_write_is_never_sent(self) -> None:
        # A restore with nothing to write still names its bank and build;
        # sending it would rewrite the build the bank already holds.
        target = SimpleNamespace(connection=SshConnection("root@10.0.0.2", "pw", "-o foo"), acp_host="10.0.0.2",
                                 compatibility=SimpleNamespace(os_release="4.0_STABLE"))
        satisfied = FlashPlan(mode="restore", target_bank=SimpleNamespace(name="primary"), payload=make_payload(),
                              apple_match=None, already_satisfied=True)
        with mock.patch("timecapsulesmb.services.flash.save_write_record") as record, \
                mock.patch("timecapsulesmb.services.flash.write_and_validate_plan") as write:
            with self.assertRaisesRegex(FlashAnalysisError, "Flash plan has nothing to write"):
                flash_service.write_flash_plan(target=target, bundle=object(), plan=satisfied)

        write.assert_not_called()
        record.assert_not_called()

    def test_flash_live_login_read_uses_binary_capture(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        payload = b"#!/bin/sh\n\xff"
        with mock.patch("timecapsulesmb.services.flash.run_ssh_capture_bytes", return_value=payload) as capture_mock:
            self.assertEqual(flash_service.read_live_login(connection), payload)
        capture_mock.assert_called_once_with(
            connection,
            "/bin/dd if=/etc/rc.d/LOGIN bs=4096 2>/dev/null",
            timeout=30,
        )

    def test_flash_backup_dir_sanitizes_dot_only_path_parts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup_dir = flash_service.build_flash_backup_dir(base_dir=None, host="..", syap=".")

        self.assertEqual(backup_dir.parent, default_flash_backup_root())
        self.assertIn("-device-syAPdevice", backup_dir.name)
        self.assertNotIn("..", backup_dir.parts)
        self.assertNotIn(".", backup_dir.parts)

        explicit_dir = flash_service.build_flash_backup_dir(base_dir=root / ".." / "chosen", host="..", syap=".")
        self.assertEqual(explicit_dir, (root / ".." / "chosen").resolve())



class FlashPayloadTests(unittest.TestCase):
    """What patch writes: Apple's newest build for the model, or the one named, with the boot hook.

    Choosing the build never compresses: only writing it adds the boot hook.
    """

    NEWEST = make_bank(release=b"NetBSD 4.0_STABLE #0: newest")

    def test_the_payload_is_the_build_with_the_boot_hook_in_its_script(self) -> None:
        template = firmware_template(self.NEWEST, product_id=113)
        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(template)
            build = choose_patch_build(syap="113", os_release="4.0_STABLE", firmware_template=template_path,
                                       cache_dir=Path(tmp) / "cache")
            with zopfli_available():
                payload = hooked_payload(build)

        image = self.NEWEST[: bank_end_offset(self.NEWEST)]
        reparsed = parse_nested_basebinary(payload.data)
        self.assertEqual(build.image, image)
        self.assertEqual(build.name, "The firmware file given")
        with zopfli_available():
            self.assertEqual(payload.expected_prefix, hook_image(image))
        self.assertEqual(reparsed.inner.payload, payload.expected_prefix)
        self.assertEqual(payload.expected_login_classification, "already_patched")
        self.assertEqual(payload.key_id, "observed-k30a-78100")
        self.assertEqual(payload.template_sha256, sha256_hex(template))

    def test_a_damaged_cached_build_is_downloaded_again_once(self) -> None:
        template = firmware_template(self.NEWEST, product_id=113)
        bank = analyze_bank(name="primary", device="/dev/rflash0.raw", data=self.NEWEST,
                            acp_checksum=bank_checksum(self.NEWEST), os_release="4.0_STABLE")

        def patch_build(cache_dir: Path) -> None:
            build = choose_patch_build(syap="113", os_release="4.0_STABLE", firmware_template=None, cache_dir=cache_dir)
            self.assertEqual(build.candidate.data, template)

        def check_apple(cache_dir: Path) -> None:
            match = find_apple_firmware_match(bank, syap="113", firmware_template=None, cache_dir=cache_dir)
            self.assertTrue(match.matched)
            self.assertEqual(match.template_sha256, sha256_hex(template))

        for search in (patch_build, check_apple):
            with self.subTest(search=search.__name__), tempfile.TemporaryDirectory() as tmp:
                cache_dir = Path(tmp) / "cache"
                cached_path = apple_firmware.firmware_template_cache_path(
                    cache_dir=cache_dir, product_id="113", version="7.8.1", url=build_url("7.8.1"),
                )
                cached_path.parent.mkdir(parents=True)
                cached_path.write_bytes(b"\x00" * len(template))
                with serve_apple_catalog(("7.8.1", template)) as fetched:
                    search(cache_dir)

                self.assertEqual(fetched, [APPLE_FIRMWARE_CATALOG_URL, download_url("7.8.1")])
                self.assertEqual(cached_path.read_bytes(), template)

    def test_a_build_that_does_not_run_the_devices_kernel_is_refused_without_downloading_again(self) -> None:
        # The installed TimeCapsuleSMB runs on the running kernel; this build carries another.
        other = make_bank(release=b"NetBSD 6.0 #0: other")
        with tempfile.TemporaryDirectory() as tmp, \
                serve_apple_catalog(("7.8.1", firmware_template(other, product_id=113))) as fetched:
            with self.assertRaises(TemplateBuildError) as raised:
                choose_patch_build(syap="113", os_release="4.0_STABLE", firmware_template=None, cache_dir=Path(tmp))

        self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_INCOMPATIBLE)
        self.assertIn("Apple firmware 7.8.1 does not run this device's kernel", str(raised.exception))
        self.assertIn("'4.0_STABLE' not found", raised.exception.detail)
        self.assertEqual(fetched, [APPLE_FIRMWARE_CATALOG_URL, download_url("7.8.1")])

    def test_a_build_without_apples_boot_script_cannot_be_hooked(self) -> None:
        custom = make_bank(login=b"#!/bin/sh\n# PROVIDE: LOGIN\nexit 0\n", release=b"NetBSD 4.0_STABLE #0: custom")
        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "custom.basebinary"
            template_path.write_bytes(firmware_template(custom, product_id=113))
            build = choose_patch_build(syap="113", os_release="4.0_STABLE", firmware_template=template_path)
            with zopfli_available(), self.assertRaises(FlashAnalysisError) as raised:
                hooked_payload(build)

        self.assertEqual(str(raised.exception).splitlines()[0], "The boot hook could not be added to the firmware file given")
        self.assertIn("LOGIN classification is unknown", raised.exception.detail)
        # The file is this model's firmware; the card points to Apple's newest instead.
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_INCOMPATIBLE)

    def test_a_build_no_known_key_decrypts_names_the_key_issue(self) -> None:
        unknown_key = BasebinaryKey.from_hex("unknown-test", "00112233445566778899aabbccddeeff")
        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(self.NEWEST, product_id=113, key=unknown_key))
            with self.assertRaises(FlashAnalysisError) as raised:
                choose_patch_build(syap="113", os_release="4.0_STABLE", firmware_template=template_path,
                                   cache_dir=Path(tmp) / "cache")

        self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_KEY_MISSING)
        self.assertIn("do not have firmware encryption keys", str(raised.exception))
        self.assertIn("https://github.com/jamesyc/TimeCapsuleSMB/issues", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
