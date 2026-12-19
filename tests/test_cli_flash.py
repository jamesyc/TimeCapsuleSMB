"""The flash command and its firmware payload checks."""
from __future__ import annotations

import argparse
from collections.abc import Iterator
import io
import json
import signal
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import timecapsulesmb.cli.main as cli_main_module
from timecapsulesmb.apple_firmware import FirmwareTemplateCandidate
from timecapsulesmb.basebinary import (
    BasebinaryKey,
    parse_nested_basebinary,
)
from timecapsulesmb.cli import flash as cli_flash
from timecapsulesmb.cli.runtime import NonInteractivePromptError
from timecapsulesmb.services import flash as flash_service
from timecapsulesmb.device.compat import DeviceCompatibility
from timecapsulesmb.flash_boot import BOOT_STATE_NOTES, BootInfo, BootState, FollowUp
from timecapsulesmb import flash_workflow
from timecapsulesmb.flash_workflow import FlashPlan, PatchChange
from timecapsulesmb.flash import (
    FlashAnalysisError,
    PATCHED_LOGIN_SCRIPT,
    STOCK_LOGIN_NETBSD4_DUMMY,
    sha256_hex,
)
from timecapsulesmb.services.runtime import DeviceAccessError
from timecapsulesmb.transport.ssh import SshConnection, SshError
from timecapsulesmb.integrations.acp import ACPAuthError, ACPConnectionError
from timecapsulesmb.core.config import AppConfig

from tests.cli_support import CliTestCase, FakeCommandContext
from timecapsulesmb.core.error_codes import ErrorCode
from tests.reboot_support import FakeAcpDevice
from timecapsulesmb.services.reboot import reboot_device
from timecapsulesmb.device.acpd import RestartVerdict
from tests.release_world import Release, ReleaseWorld
from tests.flash_fixtures import (
    FakeAcpdWriter,
    acp_flash_write,
    bank_checksum,
    bank_end_offset,
    firmware_template,
    flash_inputs,
    make_bank,
    make_payload,
    acpd_checksum,
    patched_bank,
    serve_apple_catalog,
    with_flipped_byte,
    without_footer,
    zopfli_available,
)


class CliFlashTests(CliTestCase):
    @contextmanager
    def flash_cli(self, command_context: FakeCommandContext, config: AppConfig | None = None) -> Iterator[None]:
        """Run cli_flash.main with this command context and config (default: a valid .env)."""
        if config is None:
            config = self.make_app_config(self.make_valid_env())
        with mock.patch("timecapsulesmb.cli.flash.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.cli.flash.CommandContext", side_effect=command_context.opened_as):
                yield

    def make_supported_netbsd4_stable_compatibility(self) -> DeviceCompatibility:
        return DeviceCompatibility(
            os_name="NetBSD",
            os_release="4.0_STABLE",
            arch="earmv4",
            elf_endianness="big",
            payload_family="netbsd4be_samba4",
            device_generation="gen1-4",
            supported=True,
            reason_code="supported_netbsd4",
        )

    def test_main_registers_flash_command(self) -> None:
        self.assertIs(cli_main_module.COMMANDS["flash"], cli_flash.main)

    def test_flash_read_only_saves_banks_and_manifest(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            config = self.make_app_config(self.make_valid_env(
                TC_NET_IFACE="bad iface from config",
                TC_AIRPORT_SYAP="999",
                TC_MDNS_DEVICE_MODEL="NotADevice",
            ))
            with self.flash_cli(command_context, config):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary),
                ):
                    with redirect_stdout(output):
                        rc = cli_flash.main(["--read-only", "--backup-dir", str(backup_dir)])

            self.assertEqual(rc, 0)
            self.assertEqual((backup_dir / "primary.raw").read_bytes(), primary)
            self.assertEqual((backup_dir / "secondary.raw").read_bytes(), secondary)
            # A backup saves the banks and its manifest, nothing else.
            self.assertEqual(sorted(path.name for path in backup_dir.iterdir()),
                             ["manifest.json", "primary.raw", "secondary.raw"])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(manifest["active_bank"], "primary")
        self.assertEqual(manifest["write_policy"], "read_only")
        self.assertEqual(manifest["syap"], "113")
        self.assertEqual(sorted(manifest["files"]), ["manifest", "primary", "secondary"])
        self.assertFalse(manifest["banks"][0]["would_write"])
        self.assertFalse(manifest["banks"][1]["would_write"])
        self.assertEqual(manifest["banks"][0]["write_decision"], "backup only; no firmware write planned")
        self.assertEqual(manifest["banks"][1]["write_decision"], "backup only; no firmware write planned")
        self.assertNotIn("patch", manifest["banks"][1])
        self.assertEqual(manifest["live_login"]["sha256"], sha256_hex(STOCK_LOGIN_NETBSD4_DUMMY))
        self.assertIn("Backed up firmware banks to:", output.getvalue())
        self.assertNotIn("patch file=", output.getvalue())
        command_context.finish.assert_called_once()
        self.assertEqual(command_context.finish.call_args.kwargs["result"], "success")
        self.assertEqual(command_context.finish.call_args.kwargs["device_syap"], "113")
        self.assertEqual(command_context.finish.call_args.kwargs["device_model"], "TimeCapsule6,113")

    def test_flash_read_acp_error_is_reported_without_traceback(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            with self.flash_cli(command_context):
                with mock.patch("timecapsulesmb.services.flash.dump_remote_bank", side_effect=[primary, secondary]) as dump_mock:
                    with mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=ACPAuthError("ACP command failed with error_code -0x10")):
                        with mock.patch("timecapsulesmb.services.flash.read_live_login", side_effect=AssertionError("LOGIN should not be read after ACP failure")) as login_mock:
                            with redirect_stdout(output):
                                rc = cli_flash.main([
                                    "--read-only",
                                    "--backup-dir",
                                    str(Path(tmp) / "backup"),
                                ])

        self.assertEqual(rc, 1)
        self.assertEqual(dump_mock.call_count, 2)
        login_mock.assert_not_called()
        self.assertIn("ACP property cks1 read failed", output.getvalue())
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertIn("flash_error_stage=read_flash", finished["error"])
        self.assertIn("ACP command failed with error_code -0x10", finished["error"])
        self.assertNotIn("flash_error_stage", finished)
        self.assertNotIn("flash_error", finished)

    def test_flash_read_ssh_error_is_reported_without_traceback(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.dump_remote_bank",
                    side_effect=[primary, SshError("ssh command failed with rc=255")],
                ) as dump_mock:
                    with mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=AssertionError("ACP should not be read after SSH failure")) as acp_mock:
                        with mock.patch("timecapsulesmb.services.flash.read_live_login", side_effect=AssertionError("LOGIN should not be read after SSH failure")) as login_mock:
                            with redirect_stdout(output):
                                rc = cli_flash.main([
                                    "--read-only",
                                    "--backup-dir",
                                    str(Path(tmp) / "backup"),
                                ])

        self.assertEqual(rc, 1)
        self.assertEqual(dump_mock.call_count, 2)
        acp_mock.assert_not_called()
        login_mock.assert_not_called()
        self.assertIn("SSH flash read failed", output.getvalue())
        self.assertIn("ssh command failed with rc=255", output.getvalue())
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertIn("flash_error_stage=read_flash", finished["error"])
        self.assertIn("SSH flash read failed", finished["error"])
        self.assertNotIn("flash_error_stage", finished)
        self.assertNotIn("flash_error", finished)

    def test_flash_restore_inspection_error_is_reported_without_system_exit(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        corrupt_secondary = b"not a valid firmware bank"
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(
                        primary,
                        corrupt_secondary,
                        cks2=bank_checksum(secondary),
                    ),
                ):
                    with redirect_stdout(output):
                        rc = cli_flash.main([
                            "--restore",
                            "--yes",
                            "--backup-dir",
                            str(backup_dir),
                        ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 1)
        self.assertEqual(manifest["banks"][1]["backup_valid"], False)
        self.assertIn("expected exactly one valid footer, found 0", output.getvalue())
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertIn("flash_error_stage=plan_flash", finished["error"])
        self.assertIn("expected exactly one valid footer, found 0", finished["error"])
        self.assertNotIn("flash_error_stage", finished)
        self.assertNotIn("flash_error", finished)

    def test_flash_refuses_when_probed_syap_is_missing(self) -> None:
        output = io.StringIO()
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            with self.flash_cli(command_context, self.make_app_config(self.make_valid_env(TC_AIRPORT_SYAP="113"))):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    side_effect=FlashAnalysisError("syAP is missing"),
                ):
                    with redirect_stdout(output):
                        rc = cli_flash.main(["--read-only", "--backup-dir", str(Path(tmp) / "backup")])

        self.assertEqual(rc, 1)
        self.assertIn("syAP is missing", output.getvalue())
        self.assertEqual(command_context.finish.call_args.kwargs["result"], "failure")
        self.assertIn("flash_error_stage=read_flash", command_context.finish.call_args.kwargs["error"])
        self.assertNotIn("flash_error_stage", command_context.finish.call_args.kwargs)

    def test_flash_uses_probed_zero_syap_without_falling_back_to_config(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            with self.flash_cli(command_context, self.make_app_config(self.make_valid_env(TC_AIRPORT_SYAP="113"))):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary, syap="0"),
                ):
                    with redirect_stdout(output):
                        rc = cli_flash.main(["--read-only", "--backup-dir", str(backup_dir)])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        self.assertEqual(manifest["syap"], "0")
        self.assertEqual(command_context.finish.call_args.kwargs["device_syap"], "0")
        self.assertNotIn("device_model", command_context.finish.call_args.kwargs)
        self.assertIn("Backed up firmware banks to:", output.getvalue())

    def test_flash_refuses_a_broken_apple_acpd_before_reading_the_banks(self) -> None:
        from timecapsulesmb.services.runtime import DeviceAccessError

        for mode in (["--read-only"], ["--check-apple"], ["--patch", "--yes"], ["--restore", "--yes"]):
            with self.subTest(mode=mode[0]):
                command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
                with tempfile.TemporaryDirectory() as tmp, zopfli_available(), self.flash_cli(command_context), \
                        mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung")), \
                        mock.patch("timecapsulesmb.services.flash.read_flash_inputs") as read_inputs, \
                        redirect_stdout(io.StringIO()):
                    with self.assertRaises(DeviceAccessError) as raised:
                        cli_flash.main([*mode, "--backup-dir", str(Path(tmp) / "backup")])

                self.assertEqual(raised.exception.code, "acpd_broken")
                read_inputs.assert_not_called()

    def test_flash_waits_for_a_running_disk_check_only_before_a_restart(self) -> None:
        # Only a restore's reboot could interrupt a repair: the other modes
        # read or write flash, not the disk, and restart nothing.
        from timecapsulesmb.services.runtime import DiskCheckRunningError

        repair = "  4211 4200 4200 R 0 - 1:12.04 fsck_hfs\ntcapsule-ps: end\n"
        for mode, refused in (
            (["--read-only"], False),
            (["--check-apple"], False),
            (["--patch", "--yes"], False),
            (["--restore", "--yes"], False),
            (["--restore", "--yes", "--reboot"], True),
        ):
            with self.subTest(mode=mode):
                command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
                with tempfile.TemporaryDirectory() as tmp, zopfli_available(), self.flash_cli(command_context), \
                        mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=repair), \
                        mock.patch("timecapsulesmb.device.acpd.pause") as pause, \
                        mock.patch("timecapsulesmb.services.flash.read_flash_inputs",
                                   side_effect=RuntimeError("banks read")) as read_inputs, \
                        redirect_stdout(io.StringIO()):
                    expected = DiskCheckRunningError if refused else RuntimeError
                    with self.assertRaises(expected):
                        cli_flash.main([*mode, "--backup-dir", str(Path(tmp) / "backup")])

                self.assertEqual(read_inputs.called, not refused)
                self.assertEqual(pause.called, refused)

    def test_flash_read_only_starts_the_primary_whichever_bank_runs_the_kernel(self) -> None:
        # The bootloader starts the primary whenever its footer passes, whatever
        # kernel the device runs, and read-only saves the banks with no patch.
        current = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        old = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        cases = [
            # (primary, secondary, which banks hold the running kernel)
            (old, current, [False, True]),
            (current, current, [True, True]),
            # Neither kernel is the running one, but the primary's footer passes.
            (old, old, [False, False]),
        ]
        for primary, secondary, candidates in cases:
            with self.subTest(running_kernel=candidates), tempfile.TemporaryDirectory() as tmp:
                output = io.StringIO()
                backup_dir = Path(tmp) / "backup"
                command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
                with self.flash_cli(command_context), mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs", return_value=flash_inputs(primary, secondary),
                ), redirect_stdout(output):
                    rc = cli_flash.main(["--read-only", "--backup-dir", str(backup_dir)])
                manifest = json.loads((backup_dir / "manifest.json").read_text())

                self.assertEqual(rc, 0)
                self.assertEqual([bank["passes_bank_checks"] for bank in manifest["banks"]], candidates)
                self.assertEqual(manifest["active_bank"], "primary")
                self.assertEqual(sorted(manifest["files"]), ["manifest", "primary", "secondary"])
                for bank in manifest["banks"]:
                    self.assertFalse(bank["would_write"])
                    self.assertEqual(bank["write_decision"], "backup only; no firmware write planned")
                    self.assertNotIn("patch", bank)
                self.assertIn("secondary: size=", output.getvalue())
                self.assertNotIn("patch file=", output.getvalue())
                self.assertIn("Starts from: primary\n", output.getvalue())

    def test_flash_read_only_records_the_running_login_and_boot_state(self) -> None:
        output = io.StringIO()
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            patched_primary = patched_bank(stock_primary)
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(
                        patched_primary,
                        secondary,
                        live_login=PATCHED_LOGIN_SCRIPT,
                    ),
                ):
                    with redirect_stdout(output):
                        rc = cli_flash.main(["--read-only", "--backup-dir", str(backup_dir)])

            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        self.assertEqual(manifest["active_bank"], "primary")
        self.assertEqual(manifest["live_login"]["classification"], "already_patched")
        self.assertEqual(manifest["boot"], {"state": "in_sync", "needs_attention": False, "refusal_code": None})
        self.assertIn("Starts from: primary\n", output.getvalue())
        self.assertNotIn("Unplug the device", output.getvalue())

    def test_flash_read_only_says_what_a_waiting_or_unbootable_device_needs(self) -> None:
        stock = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        cases = [
            # Patched, not yet power-cycled.
            (patched_bank(stock), stock, STOCK_LOGIN_NETBSD4_DUMMY, "Starts from: primary\n",
             "The primary bank has the boot hook, but the device still runs the firmware it started with."),
            (stock, stock, PATCHED_LOGIN_SCRIPT, "Starts from: primary\n",
             "The primary bank holds Apple's firmware again, but the device still runs the boot hook."),
            (without_footer(stock), stock, STOCK_LOGIN_NETBSD4_DUMMY, "Starts from: secondary\n",
             "Restart the device in AirPort Utility, or unplug it for 10 seconds and plug it back in: Apple's firmware "
             "then copies the backup bank over the primary. If the primary bank "
             "still fails its checksum after the restart, install the firmware again with AirPort Utility: select the "
             "device, hold Option and click its version number, then choose the newest version."),
            (without_footer(stock), b"\xff" * len(stock), STOCK_LOGIN_NETBSD4_DUMMY,
             "Starts from: no bank passes its checksum\n", "Do not restart or unplug the device."),
            # One flipped bit in this read while ACPd's read passes: no alarm.
            (with_flipped_byte(stock), b"\xff" * len(stock), STOCK_LOGIN_NETBSD4_DUMMY, "Starts from: unknown\n",
             "Two reads of a firmware bank disagree"),
        ]
        for primary, secondary, live_login, starts, note in cases:
            # ACPd reads the unflipped bank.
            cks1 = acpd_checksum(stock if primary == with_flipped_byte(stock) else primary)
            with self.subTest(note=note), tempfile.TemporaryDirectory() as tmp:
                output = io.StringIO()
                command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
                with self.flash_cli(command_context), mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary, cks1=cks1,
                                              cks2=acpd_checksum(secondary), live_login=live_login),
                ), redirect_stdout(output):
                    rc = cli_flash.main(["--read-only", "--backup-dir", str(Path(tmp) / "backup")])

                self.assertEqual(rc, 0)
                self.assertIn(starts, output.getvalue())
                self.assertIn(note, output.getvalue())
                if "disagree" in note:
                    # Reads that disagree claim nothing about starting, so they raise no alarm.
                    self.assertNotIn("Do not restart", output.getvalue())

    def test_flash_patch_targets_primary_when_both_banks_pass_their_checks(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                            with mock.patch("builtins.input", return_value="n"):
                                with redirect_stdout(output):
                                    rc = cli_flash.main([
                                        "--patch",
                                        "--firmware-template",
                                        str(template_path),
                                        "--backup-dir",
                                        str(backup_dir),
                                    ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertEqual(manifest["active_bank"], "primary")
        self.assertTrue(all(bank["passes_bank_checks"] for bank in manifest["banks"]))
        self.assertEqual(manifest["write_policy"], "primary_bank_patch")
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        self.assertEqual(manifest["flash_plan"]["warnings"], [])
        self.assertTrue(manifest["banks"][0]["would_write"])
        self.assertFalse(manifest["banks"][1]["would_write"])
        self.assertEqual(manifest["banks"][0]["write_decision"], "primary bank patch planned")
        self.assertEqual(manifest["banks"][1]["write_decision"], "secondary backup left unmodified")
        self.assertEqual(manifest["write_outcome"]["status"], "cancelled")
        self.assertEqual(command_context.finish.call_args.kwargs["result"], "cancelled")

    def run_patch_with_template(self, primary: bytes, secondary: bytes, template_bank: bytes, *,
                                live_login: bytes = STOCK_LOGIN_NETBSD4_DUMMY):
        """`flash --patch` with a template holding `template_bank`'s build, answering no at the prompt."""
        output = io.StringIO()
        prompts: list[str] = []
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(template_bank, product_id=113))
            with zopfli_available(), self.flash_cli(command_context), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs",
                               return_value=flash_inputs(primary, secondary, live_login=live_login)), \
                    mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock, \
                    mock.patch("builtins.input", side_effect=lambda prompt="": prompts.append(prompt) or "n"), \
                    redirect_stdout(output):
                rc = cli_flash.main(["--patch", "--firmware-template", str(template_path),
                                     "--backup-dir", str(backup_dir)])
            manifest = json.loads((backup_dir / "manifest.json").read_text())
        flash_mock.assert_not_called()
        return rc, output.getvalue(), prompts, manifest, command_context

    def test_flash_patch_replaces_a_primary_that_does_not_run_the_devices_kernel(self) -> None:
        # Neither bank holds the running kernel; the build patch writes does.
        old = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        current = make_bank(release=b"NetBSD 4.0_STABLE #0: current")

        rc, text, prompts, manifest, _context = self.run_patch_with_template(old, old, current)

        self.assertEqual(rc, 0)
        self.assertFalse(any(bank["passes_bank_checks"] for bank in manifest["banks"]))
        self.assertEqual(manifest["flash_plan"]["patch_change"], "replaces_firmware")
        self.assertEqual(manifest["flash_plan"]["follow_up"], "power_cycle")
        self.assertEqual(manifest["flash_plan"]["warnings"], [])
        self.assertTrue(manifest["banks"][0]["would_write"])
        self.assertEqual(manifest["banks"][0]["write_decision"],
                         "primary bank update to Apple firmware 7.8.1.basebinary with the boot hook planned")
        summary = flash_workflow.write_plan_summary(manifest["flash_plan"])
        self.assertEqual((summary.key, summary.args), ("flash.patch_update_plan", ("7.8.1.basebinary",)))
        self.assertIn(summary.text, text)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(manifest["write_outcome"]["status"], "cancelled")

    def test_flash_patch_refuses_firmware_that_does_not_run_the_devices_kernel(self) -> None:
        current = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        other = make_bank(release=b"NetBSD 6.0 #0: other")

        rc, text, prompts, manifest, context = self.run_patch_with_template(current, current, other)

        self.assertEqual(rc, 1)
        self.assertEqual(prompts, [])
        self.assertIn("The firmware file given does not run this device's kernel, so the boot hook is not installed "
                      "on it", text)
        # The CLI's own words for the retry, before the report.
        self.assertIn(
            "  1. Run the command again without `--firmware-version` and `--firmware-template` to use Apple's newest "
            "firmware for this model.\n  2. If that also fails, report it",
            text,
        )
        self.assertEqual(manifest["flash_plan_error"]["stage"], "plan_flash")
        self.assertNotIn("flash_plan", manifest)
        self.assertIn("plan_flash", context.stages)
        self.assertNotIn("confirm_write", context.stages)
        self.assertEqual(context.finish.call_args.kwargs["result"], "failure")
        self.assertIn("flash_error_stage=plan_flash", context.finish.call_args.kwargs["error"])

    def test_flash_patch_force_bypasses_invalid_secondary_backup_and_targets_primary(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        corrupt_secondary = b"not a valid firmware bank"
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(
                            primary,
                            corrupt_secondary,
                            cks2=bank_checksum(secondary),
                        ),
                    ):
                        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                            with mock.patch("builtins.input", return_value="n"):
                                with redirect_stdout(output):
                                    rc = cli_flash.main([
                                        "--patch",
                                        "--force",
                                        "--firmware-template",
                                        str(template_path),
                                        "--backup-dir",
                                        str(backup_dir),
                                    ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertFalse(manifest["banks"][1]["backup_valid"])
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        # ACPd's read of the secondary finds a footer this read does not: force skips both refusals.
        self.assertEqual([warning["summary_key"] for warning in manifest["flash_plan"]["warnings"]],
                         ["flash.plan_warning.forced_past_read_mismatch", "flash.plan_warning.forced_without_backups"])
        self.assertIn("Warning: Patching is forced even though reads of the secondary (backup) firmware bank disagree", output.getvalue())
        self.assertIn("Warning: Patching is forced even though a firmware bank is not a valid copy.\n", output.getvalue())
        self.assertTrue(manifest["banks"][0]["would_write"])
        self.assertEqual(manifest["write_outcome"]["status"], "cancelled")

    def test_flash_read_only_json_outputs_manifest(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary),
                ):
                    with redirect_stdout(output):
                        rc = cli_flash.main(["--read-only", "--json", "--backup-dir", str(Path(tmp) / "backup")])

        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["active_bank"], "primary")
        self.assertEqual(payload["write_policy"], "read_only")
        self.assertEqual(payload["banks"][0]["login"]["classification"], "stock")
        self.assertFalse(payload["banks"][0]["would_write"])
        self.assertFalse(payload["banks"][1]["would_write"])
        self.assertEqual(payload["banks"][0]["write_decision"], "backup only; no firmware write planned")
        self.assertEqual(payload["banks"][1]["write_decision"], "backup only; no firmware write planned")
        self.assertEqual(sorted(payload["files"]), ["manifest", "primary", "secondary"])

    def test_flash_read_only_rejects_yes(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                cli_flash.main(["--yes"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--yes is only valid with --patch or --restore", stderr.getvalue())

    def test_flash_force_requires_patch_mode(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                cli_flash.main(["--read-only", "--force"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--force is only valid with --patch", stderr.getvalue())

    def test_a_failed_plan_still_says_what_the_boot_state_means_for_a_restart(self) -> None:
        # No summary follows a failed plan, so the boot note comes with the
        # error, unless the refusal is that boot state's own and its next steps say it.
        refused = FlashAnalysisError("Refusing to check the firmware banks", code=ErrorCode.FLASH_NO_BOOTABLE_BANK)
        cases = [
            (BootState.HOOK_WAITS_FOR_POWER_CYCLE, FlashAnalysisError("Failed to download Apple firmware catalog"), False, True),
            (BootState.NOTHING_BOOTABLE, FlashAnalysisError("syAP is missing"), False, True),
            (BootState.NOTHING_BOOTABLE, refused, False, False),
            (BootState.HOOK_WAITS_FOR_POWER_CYCLE, FlashAnalysisError("syAP is missing"), True, False),
        ]
        for state, error, json_output, noted in cases:
            with self.subTest(state=state.value, error=str(error), json=json_output):
                command_context = FakeCommandContext()
                args = argparse.Namespace(json=json_output, force=False, firmware_template=None, firmware_version=None)
                backup = SimpleNamespace(backup_dir=Path("backup"), inspection=SimpleNamespace(boot=BootInfo(state, None)))
                output = io.StringIO()
                with mock.patch.object(cli_flash, "plan_flash_from_backup", side_effect=error), redirect_stdout(output):
                    planned = cli_flash._plan_flash(
                        command_context, args=args, operation="check_apple", backup=backup,
                        inputs=SimpleNamespace(live_login=b""), log=lambda _message: None,
                    )

                self.assertIsNone(planned)
                self.assertEqual(command_context.result, "failure")
                self.assertEqual(BOOT_STATE_NOTES[state] in output.getvalue(), noted)
                self.assertIn(str(error), output.getvalue())

    def test_flash_refuses_a_version_beside_a_template_file(self) -> None:
        # The file is the build, so a typed version could only name it wrongly.
        for mode in ("--patch", "--restore", "--check-apple", "--download-only"):
            with self.subTest(mode=mode):
                stderr = io.StringIO()
                with redirect_stderr(stderr), mock.patch.object(cli_flash, "load_env_config") as load_config:
                    with self.assertRaises(SystemExit) as raised:
                        cli_flash.main([mode, "--firmware-template", "TC.basebinary", "--firmware-version", "7.8.1"])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("--firmware-version cannot be used with --firmware-template", stderr.getvalue())
                load_config.assert_not_called()

    def test_flash_patch_missing_zopfli_fails_before_config_or_device_reads(self) -> None:
        output = io.StringIO()
        missing_zopfli = RuntimeError(
            "Failed to load zopfli. Install the Python package zopfli. "
            "Run `./tcapsule bootstrap` first to set up the required dependencies. "
            "Then rerun `.venv/bin/tcapsule flash`."
        )
        with mock.patch("timecapsulesmb.flash.require_python_module", side_effect=missing_zopfli):
            with mock.patch("timecapsulesmb.cli.flash.ensure_install_id") as ensure_mock:
                with mock.patch("timecapsulesmb.cli.flash.load_env_config") as load_mock:
                    with mock.patch("timecapsulesmb.cli.flash.CommandContext") as context_mock:
                        with mock.patch("timecapsulesmb.services.flash.read_flash_inputs") as read_mock:
                            with redirect_stdout(output):
                                with self.assertRaises(SystemExit) as raised:
                                    cli_flash.main(["--patch"])

        self.assertIn("Failed to load zopfli", str(raised.exception))
        self.assertIn("./tcapsule bootstrap", str(raised.exception))
        self.assertIn(".venv/bin/tcapsule flash", str(raised.exception))
        self.assertEqual(output.getvalue(), "")
        ensure_mock.assert_not_called()
        load_mock.assert_not_called()
        context_mock.assert_not_called()
        read_mock.assert_not_called()

    def test_flash_read_only_does_not_require_zopfli(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("timecapsulesmb.flash.require_python_module", side_effect=AssertionError("zopfli not needed")):
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with redirect_stdout(output):
                            rc = cli_flash.main(["--read-only", "--backup-dir", str(Path(tmp) / "backup")])

        self.assertEqual(rc, 0)
        self.assertIn("Backed up firmware banks to:", output.getvalue())

    def test_flash_write_prompt_decline_cancels_without_write(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with mock.patch("builtins.input", return_value="n"):
                            with redirect_stdout(output):
                                    rc = cli_flash.main([
                                        "--patch",
                                        "--firmware-template",
                                        str(template_path),
                                        "--backup-dir",
                                        str(backup_dir),
                                    ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        self.assertIn("Flash write cancelled.", output.getvalue())
        self.assertNotIn("secondary: patch", output.getvalue())
        self.assertEqual(manifest["write_outcome"]["status"], "cancelled")
        self.assertFalse(manifest["write_outcome"]["write_may_have_modified_device"])
        self.assertEqual(command_context.finish.call_args.kwargs["result"], "cancelled")

    def run_patch_until_prompt(self, *, answer):
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with ExitStack() as stack:
                stack.enter_context(zopfli_available())
                stack.enter_context(self.flash_cli(command_context))
                stack.enter_context(mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary),
                ))
                inspect = stack.enter_context(mock.patch(
                    "timecapsulesmb.services.flash.inspect_flash_banks", wraps=flash_service.inspect_flash_banks,
                ))
                flash_mock = stack.enter_context(mock.patch("timecapsulesmb.services.flash.flash_firmware_bank"))
                stack.enter_context(mock.patch("builtins.input", side_effect=answer))
                stack.enter_context(redirect_stdout(output))
                try:
                    rc = cli_flash.main([
                        "--patch",
                        "--firmware-template",
                        str(template_path),
                        "--backup-dir",
                        str(backup_dir),
                    ])
                except NonInteractivePromptError as exc:
                    # The fake context lets it escape; the real one exits with its message.
                    rc = exc
            manifest = json.loads((backup_dir / "manifest.json").read_text())
        return rc, output.getvalue(), manifest, command_context, inspect, flash_mock

    def test_flash_patch_plans_from_the_saved_backup_and_builds_the_firmware_once(self) -> None:
        with mock.patch("timecapsulesmb.flash_workflow.choose_patch_build",
                        wraps=flash_workflow.choose_patch_build) as choose, \
                mock.patch("timecapsulesmb.flash_workflow.hooked_payload", wraps=flash_workflow.hooked_payload) as hook:
            rc, text, manifest, command_context, inspect, flash_mock = self.run_patch_until_prompt(answer=["n"])

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertEqual(inspect.call_count, 2)
        choose.assert_called_once()
        hook.assert_called_once()
        # The first pass reads the live LOGIN; planning reads its saved classification back.
        self.assertIn("live_login", inspect.call_args_list[0].kwargs)
        self.assertIn("running_login", inspect.call_args_list[1].kwargs)
        self.assertIn("[flash] Planning the patch; adding the boot hook to Apple's firmware can take a minute...", text)
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        self.assertEqual(manifest["flash_plan"]["patch_change"], "adds_hook")
        self.assertEqual(manifest["flash_plan_params"]["operation"], "patch")
        self.assertEqual(sorted(manifest["files"]), ["manifest", "primary", "primary_patch_basebinary_payload", "secondary"])
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["flash_plan_mode"], "patch")
        self.assertEqual([key for key in finished if key.endswith("_path")], [])
        # What the plan changes and what follows it, as the app records them too.
        self.assertEqual(finished["flash_plan_follow_up"], "power_cycle")
        self.assertEqual(finished["flash_patch_change"], "adds_hook")
        self.assertIsNone(finished.get("firmware_template_version"))
        # The file's name, not where it sits on this Mac.
        self.assertEqual(finished["firmware_template_source"], "7.8.1.basebinary")

    def test_flash_patch_without_interactive_input_refuses_before_writing(self) -> None:
        rc, _text, manifest, command_context, _inspect, flash_mock = self.run_patch_until_prompt(answer=EOFError)

        self.assertIsInstance(rc, NonInteractivePromptError)
        self.assertEqual(
            str(rc),
            "No answer was read for the flash write confirmation. Use `flash --patch --yes` to skip the prompt.",
        )
        flash_mock.assert_not_called()
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        self.assertNotIn("write_outcome", manifest)
        self.assertEqual(command_context.finish.call_args.kwargs["result"], "failure")

    def test_flash_check_apple_records_the_boot_state_from_the_saved_backup(self) -> None:
        output = io.StringIO()
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            patched_primary = patched_bank(stock_primary)
            template_path.write_bytes(firmware_template(stock_primary, product_id=113))
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(patched_primary, secondary, live_login=PATCHED_LOGIN_SCRIPT),
                ):
                    with redirect_stdout(output):
                        rc = cli_flash.main([
                            "--check-apple",
                            "--firmware-template",
                            str(template_path),
                            "--backup-dir",
                            str(backup_dir),
                        ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        self.assertEqual(manifest["active_bank"], "primary")
        self.assertEqual(manifest["flash_plan"]["mode"], "check_apple")
        # Every candidate is compared; the bootloader's bank is the target.
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        self.assertEqual([result["bank"] for result in manifest["flash_plan"]["apple_matches"]], ["primary", "secondary"])
        self.assertEqual(manifest["flash_plan"]["boot"], {"state": "in_sync", "needs_attention": False, "refusal_code": None})
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["boot_state"], "in_sync")

    def test_flash_write_refuses_unsupported_firmware_key_before_acp(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        unknown_key = BasebinaryKey.from_hex("unknown-test", "00112233445566778899aabbccddeeff")
        unsupported_template = FirmwareTemplateCandidate(
            data=firmware_template(primary, product_id=113, key=unknown_key),
            source="test-unsupported.basebinary",
            path=None,
            product_id="113",
            version="7.8.1",
        )

        with tempfile.TemporaryDirectory() as tmp:
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with mock.patch("timecapsulesmb.flash_payloads.resolve_firmware_template_candidates", return_value=[unsupported_template]):
                            with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                                with redirect_stdout(output):
                                    rc = cli_flash.main([
                                        "--patch",
                                        "--yes",
                                        "--backup-dir",
                                        str(Path(tmp) / "backup"),
                                    ])

        self.assertEqual(rc, 1)
        flash_mock.assert_not_called()
        self.assertIn("do not have firmware encryption keys", output.getvalue())
        self.assertIn("https://github.com/jamesyc/TimeCapsuleSMB/issues", output.getvalue())
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertIn("flash_error_stage=plan_flash", finished["error"])
        self.assertIn("do not have firmware encryption keys", finished["error"])
        self.assertNotIn("flash_error_stage", finished)
        self.assertNotIn("flash_error", finished)

    def test_flash_write_validates_active_bank_readback_and_stops_before_reboot(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        writer = FakeAcpdWriter(primary)
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with writer.patched():
                            with FakeAcpDevice().patched() as reboot_mock:
                                with redirect_stdout(output):
                                    rc = cli_flash.main([
                                        "--patch",
                                        "--yes",
                                        "--firmware-template",
                                        str(template_path),
                                        "--backup-dir",
                                        str(backup_dir),
                                    ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())
            payload_file_exists = (backup_dir / "primary.patched.basebinary").is_file()

        self.assertEqual(rc, 0)
        self.assertEqual(writer.writes, 1)
        reparsed_payload = parse_nested_basebinary(writer.payload)
        self.assertEqual(reparsed_payload.inner.payload, writer.readback(None, "")[: bank_end_offset(primary)])
        self.assertTrue(payload_file_exists)
        self.assertEqual(reboot_mock.calls, [])
        self.assertEqual(manifest["write_outcome"]["status"], "validated")
        self.assertTrue(manifest["write_outcome"]["write_may_have_modified_device"])
        self.assertEqual(manifest["write_result"]["bank"], "primary")
        self.assertEqual(manifest["write_result"]["login_classification"], "already_patched")
        self.assertEqual(manifest["write_result"]["readback_prefix_sha256"], manifest["write_result"]["expected_prefix_sha256"])
        self.assertEqual(manifest["flash_plan"]["payload"]["key_id"], "observed-k30a-78100")
        self.assertIn("POWER-CYCLE REQUIRED", output.getvalue())
        self.assertIn("Patch write successful.\x1b[0m Unplug the device to start the boot hook.", output.getvalue())
        self.assertEqual(command_context.finish.call_args.kwargs["result"], "success")

    def run_prompted_patch(
        self, *, live_login_now: bytes, answer: bool = True, acpd_ready: object = None, live_error: Exception | None = None,
    ) -> tuple[int, str, FakeAcpdWriter, dict]:
        """A patch answered at its prompt, after which the device's boot script reads `live_login_now`
        (or the read fails with `live_error`). `acpd_ready` is the ACPd check's side effect."""
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        writer = FakeAcpdWriter(primary)
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available(), self.flash_cli(command_context), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs", return_value=flash_inputs(primary, secondary)), \
                    mock.patch("timecapsulesmb.cli.flash.confirm", return_value=answer), \
                    mock.patch("timecapsulesmb.cli.flash.require_acpd_ready", side_effect=acpd_ready) as acpd, \
                    mock.patch("timecapsulesmb.services.flash.read_live_login", return_value=live_login_now,
                               side_effect=live_error) as live, \
                    writer.patched(), FakeAcpDevice().patched(), redirect_stdout(output):
                # A refusal from the ACPd check raises, for CommandContext to report.
                self.raised: Exception | None = None
                try:
                    rc = cli_flash.main(["--patch", "--firmware-template", str(template_path), "--backup-dir", str(backup_dir)])
                except DeviceAccessError as exc:
                    rc, self.raised = 1, exc
            manifest = json.loads((backup_dir / "manifest.json").read_text())
        self.live_login_reads = live.call_count
        self.acpd_checks = acpd.call_count
        return rc, output.getvalue(), writer, {"manifest": manifest, "finish": command_context.finish.call_args.kwargs}

    def test_a_write_answered_at_the_prompt_checks_the_device_again_first(self) -> None:
        # A prompt can wait for hours: the device must still be as the banks were read.
        rc, _text, writer, _ = self.run_prompted_patch(live_login_now=STOCK_LOGIN_NETBSD4_DUMMY)
        self.assertEqual((rc, writer.writes), (0, 1))
        self.assertEqual(self.live_login_reads, 1)

        # It restarted meanwhile, into another boot script: the plan's follow-up no longer holds.
        rc, text, writer, run = self.run_prompted_patch(live_login_now=PATCHED_LOGIN_SCRIPT)
        self.assertEqual((rc, writer.writes), (1, 0))
        self.assertIn("running boot script changed since the saved backup", text)
        self.assertIn("flash_error_stage=pre_write_validation", run["finish"]["error"])
        self.assertNotIn("write_outcome", run["manifest"])

        # No answer to act on, no second read.
        rc, _text, writer, _ = self.run_prompted_patch(live_login_now=STOCK_LOGIN_NETBSD4_DUMMY, answer=False)
        self.assertEqual((rc, writer.writes, self.live_login_reads), (0, 0, 0))

    def test_a_write_answered_at_the_prompt_checks_acpd_again_first(self) -> None:
        # Before the banks are read, and again after the prompt: ACPd may have wedged meanwhile.
        rc, _text, writer, _ = self.run_prompted_patch(live_login_now=STOCK_LOGIN_NETBSD4_DUMMY)
        self.assertEqual((rc, writer.writes, self.acpd_checks), (0, 1, 2))

        stuck = DeviceAccessError("Apple ACPd is broken: a restart would hang. Nothing was changed.",
                                  code=ErrorCode.ACPD_BROKEN)
        rc, _text, writer, run = self.run_prompted_patch(live_login_now=STOCK_LOGIN_NETBSD4_DUMMY, acpd_ready=[None, stuck])
        self.assertEqual((writer.writes, self.acpd_checks), (0, 2))
        self.assertIs(self.raised, stuck)
        self.assertNotIn("write_outcome", run["manifest"])

        # No answer, no second check.
        self.run_prompted_patch(live_login_now=STOCK_LOGIN_NETBSD4_DUMMY, answer=False)
        self.assertEqual(self.acpd_checks, 1)

    def test_the_check_after_the_prompt_waits_for_a_disk_check_only_before_a_restart_it_asks_for(self) -> None:
        # --reboot restarts only when the restore leaves a restart to finish. A
        # device running the boot hook needs one; a device still running Apple's
        # boot script (a patch not power-cycled yet) needs none, so the check
        # after the prompt does not wait for a disk check either.
        stock = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        patched = patched_bank(stock)
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        for live_login, restarts in ((PATCHED_LOGIN_SCRIPT, True), (STOCK_LOGIN_NETBSD4_DUMMY, False)):
            with self.subTest(restarts=restarts):
                command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
                with tempfile.TemporaryDirectory() as tmp:
                    template_path = Path(tmp) / "7.8.1.basebinary"
                    template_path.write_bytes(firmware_template(stock, product_id=113))
                    with self.flash_cli(command_context), \
                            mock.patch("timecapsulesmb.services.flash.read_flash_inputs",
                                       return_value=flash_inputs(patched, secondary, live_login=live_login)), \
                            mock.patch("timecapsulesmb.services.flash.read_live_login", return_value=live_login), \
                            mock.patch("timecapsulesmb.cli.flash.confirm", return_value=True), \
                            mock.patch("timecapsulesmb.cli.flash.require_acpd_ready") as acpd, \
                            FakeAcpdWriter(patched).patched() as writer, FakeAcpDevice().patched() as device, \
                            redirect_stdout(io.StringIO()):
                        rc = cli_flash.main(["--restore", "--reboot", "--firmware-template", str(template_path),
                                             "--backup-dir", str(Path(tmp) / "backup")])

                self.assertEqual((rc, writer.writes), (0, 1))
                # The first check comes before the banks are read; the second, after the prompt.
                self.assertEqual(acpd.call_count, 2)
                self.assertIs(acpd.call_args_list[1].kwargs["restarts"], restarts)
                self.assertEqual(device.calls.count("request"), 1 if restarts else 0)

    def test_a_read_after_the_prompt_that_fails_over_ssh_writes_nothing(self) -> None:
        rc, text, writer, run = self.run_prompted_patch(
            live_login_now=STOCK_LOGIN_NETBSD4_DUMMY, live_error=SshError("ssh command failed with rc=255"),
        )

        self.assertEqual((rc, writer.writes), (1, 0))
        self.assertIn("The device could not be read again before the write, so nothing was written", text)
        self.assertIn("flash_error_stage=pre_write_validation", run["finish"]["error"])
        self.assertNotIn("write_outcome", run["manifest"])

    def test_a_write_approved_with_yes_reads_the_device_only_once(self) -> None:
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        writer = FakeAcpdWriter(primary)
        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available(), self.flash_cli(command_context), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs", return_value=flash_inputs(primary, secondary)), \
                    mock.patch("timecapsulesmb.services.flash.read_live_login") as live, \
                    mock.patch("timecapsulesmb.cli.flash.require_acpd_ready") as acpd, \
                    writer.patched(), FakeAcpDevice().patched(), redirect_stdout(io.StringIO()):
                rc = cli_flash.main(["--patch", "--yes", "--firmware-template", str(template_path),
                                     "--backup-dir", str(Path(tmp) / "backup")])

        self.assertEqual((rc, writer.writes), (0, 1))
        live.assert_not_called()
        self.assertEqual(acpd.call_count, 1)

    def test_a_patch_that_writes_a_build_of_another_length_validates_as_acpd_leaves_the_bank(self) -> None:
        # ACPd writes the image, then the footer at bank end - 32; how far it
        # erases past a shorter image is not known, so both are accepted. Here a
        # shorter image leaves the old bytes after it; WrittenBankTests in
        # tests/test_flash_workflow.py covers every length and tail.
        newest = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: a factory build with a much longer version string")
        self.assertLess(bank_end_offset(newest), bank_end_offset(primary))
        writer = FakeAcpdWriter(primary, erase_tail=False)
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(newest, product_id=113))
            with zopfli_available(), self.flash_cli(command_context), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs",
                               return_value=flash_inputs(primary, make_bank(release=b"NetBSD 4.0_BETA2 #0: old"))), \
                    writer.patched(), FakeAcpDevice().patched() as device, redirect_stdout(output):
                rc = cli_flash.main(["--patch", "--yes", "--firmware-template", str(template_path),
                                     "--backup-dir", str(backup_dir)])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0, output.getvalue())
        self.assertEqual(len(writer.image), bank_end_offset(newest))
        self.assertEqual(device.calls, [])
        self.assertEqual(manifest["flash_plan"]["patch_change"], "replaces_firmware")
        outcome = manifest["write_outcome"]
        self.assertEqual((outcome["status"], outcome["patch_change"], outcome["firmware"]),
                         ("validated", "replaces_firmware", "7.8.1.basebinary"))
        self.assertEqual(manifest["write_result"]["login_classification"], "already_patched")
        self.assertIn(" The primary bank now holds Apple firmware 7.8.1.basebinary with the boot hook.",
                      output.getvalue())

    def test_ctrl_c_is_ignored_while_the_firmware_is_written(self) -> None:
        # An interrupt mid-write would end the run without saying the primary may have changed.
        newest = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: older")
        writer = FakeAcpdWriter(primary)
        during_write: list[object] = []

        def flash(*args: object, **kwargs: object) -> SimpleNamespace:
            during_write.append(signal.getsignal(signal.SIGINT))
            return writer.flash(*args, **kwargs)

        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        output = io.StringIO()
        before = signal.getsignal(signal.SIGINT)
        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(newest, product_id=113))
            with zopfli_available(), self.flash_cli(command_context), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs",
                               return_value=flash_inputs(primary, make_bank(release=b"NetBSD 4.0_BETA2 #0: old"))), \
                    writer.patched(), mock.patch("timecapsulesmb.services.flash.flash_firmware_bank", side_effect=flash), \
                    FakeAcpDevice().patched(), redirect_stdout(output):
                rc = cli_flash.main(["--patch", "--yes", "--firmware-template", str(template_path),
                                     "--backup-dir", str(Path(tmp) / "backup")])

        self.assertEqual(rc, 0, output.getvalue())
        self.assertEqual(during_write, [signal.SIG_IGN])
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        self.assertIn("Do not interrupt the write or unplug the device; it takes a few minutes.\n", output.getvalue())

    def test_flash_patch_noops_when_active_bank_is_already_patched(self) -> None:
        output = io.StringIO()
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            # The newest build is the one the primary holds.
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(stock_primary, product_id=113))
            with zopfli_available():
                patched_primary = patched_bank(stock_primary)
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(patched_primary, secondary, live_login=PATCHED_LOGIN_SCRIPT),
                    ):
                        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                            with redirect_stdout(output):
                                rc = cli_flash.main([
                                    "--patch",
                                    "--yes",
                                    "--firmware-template",
                                    str(template_path),
                                    "--backup-dir",
                                    str(backup_dir),
                                ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertTrue(manifest["flash_plan"]["already_satisfied"])
        self.assertFalse(manifest["flash_plan"]["write_requested"])
        self.assertIsNone(manifest["flash_plan"]["payload"])
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        self.assertEqual(manifest["write_outcome"]["status"], "not_needed")
        self.assertFalse(manifest["write_outcome"]["write_may_have_modified_device"])
        # The bank's write decision says why; the plan's sentence says nothing follows.
        self.assertIn("write decision=primary bank already patched; no write needed", output.getvalue())
        self.assertIn("Flash plan is already satisfied; no write is needed.", output.getvalue())
        self.assertEqual(command_context.finish.call_args.kwargs["result"], "success")

    def test_a_patch_plan_says_what_the_boot_state_means_for_it_instead_of_the_note(self) -> None:
        # Patched, never unplugged: the patch is already done and waits for the power cycle.
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, zopfli_available():
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(stock_primary, product_id=113))
            patched_primary = patched_bank(stock_primary)
            with self.flash_cli(command_context), mock.patch(
                "timecapsulesmb.services.flash.read_flash_inputs",
                return_value=flash_inputs(patched_primary, secondary, live_login=STOCK_LOGIN_NETBSD4_DUMMY),
            ), mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock, redirect_stdout(output):
                rc = cli_flash.main(["--patch", "--yes", "--firmware-template", str(template_path),
                                     "--backup-dir", str(Path(tmp) / "backup")])

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        text = output.getvalue()
        self.assertIn("The primary bank already has the boot hook. Unplug the device, wait 10 seconds and plug it back "
                      "in to start the boot hook.", text)
        self.assertNotIn(BOOT_STATE_NOTES[BootState.HOOK_WAITS_FOR_POWER_CYCLE], text)
        self.assertEqual(text.count("Unplug the device"), 1)

    def test_flash_restore_targets_primary_when_both_banks_pass(self) -> None:
        output = io.StringIO()
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        stock_secondary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            patched_primary = patched_bank(stock_primary)
            patched_secondary = patched_bank(stock_secondary)
            template_path.write_bytes(firmware_template(stock_primary, product_id=113))
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(
                        patched_primary,
                        patched_secondary,
                        live_login=PATCHED_LOGIN_SCRIPT,
                    ),
                ):
                    with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                        with mock.patch("builtins.input", return_value="n"):
                            with redirect_stdout(output):
                                rc = cli_flash.main([
                                    "--restore",
                                    "--firmware-template",
                                    str(template_path),
                                    "--backup-dir",
                                    str(backup_dir),
                                ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertEqual(manifest["active_bank"], "primary")
        self.assertEqual(manifest["write_policy"], "target_bank_restore")
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        # Restore always writes the primary, so there is nothing to warn about.
        self.assertEqual(manifest["flash_plan"]["warnings"], [])
        self.assertTrue(manifest["banks"][0]["would_write"])
        self.assertEqual(manifest["banks"][0]["write_decision"], "primary bank restore from Apple firmware planned")
        self.assertFalse(manifest["banks"][1]["would_write"])
        self.assertEqual(manifest["banks"][1]["write_decision"], "secondary bank left unmodified")
        self.assertEqual(manifest["write_outcome"]["status"], "cancelled")
        self.assertNotIn("Warning:", output.getvalue())

    def test_flash_patch_rejects_poweroff(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                cli_flash.main(["--patch", "--poweroff"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--poweroff is not supported", stderr.getvalue())

    def test_flash_patch_rejects_reboot(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                cli_flash.main(["--patch", "--reboot"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("flash --patch cannot use --reboot", stderr.getvalue())

    def test_flash_restore_writes_apple_basebinary_and_validates_readback(self) -> None:
        output = io.StringIO()
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        patched_primary = patched_bank(stock_primary)
        template = firmware_template(stock_primary, product_id=113)
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        writer = FakeAcpdWriter(patched_primary)
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(template)
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(patched_primary, secondary, live_login=PATCHED_LOGIN_SCRIPT),
                ):
                    with writer.patched():
                        with FakeAcpDevice().patched() as reboot_mock:
                            with redirect_stdout(output):
                                rc = cli_flash.main([
                                    "--restore",
                                    "--yes",
                                    "--firmware-template",
                                    str(template_path),
                                    "--backup-dir",
                                    str(backup_dir),
                                ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())
            payload_file_exists = (backup_dir / "primary.restore.basebinary").is_file()

        self.assertEqual(rc, 0)
        self.assertEqual(writer.writes, 1)
        self.assertEqual(writer.payload, template)
        self.assertTrue(payload_file_exists)
        self.assertEqual(reboot_mock.calls, [])
        self.assertEqual(manifest["operation"], "restore")
        self.assertEqual(manifest["flash_plan"]["mode"], "restore")
        self.assertFalse(manifest["flash_plan"]["already_satisfied"])
        self.assertEqual(manifest["write_policy"], "target_bank_restore")
        self.assertTrue(manifest["banks"][0]["would_write"])
        self.assertEqual(manifest["banks"][0]["write_decision"], "primary bank restore from Apple firmware planned")
        self.assertFalse(manifest["banks"][1]["would_write"])
        self.assertEqual(manifest["banks"][1]["write_decision"], "secondary bank left unmodified")
        self.assertEqual(manifest["write_outcome"]["status"], "validated")
        self.assertTrue(manifest["write_outcome"]["write_validated"])
        self.assertEqual(manifest["write_result"]["login_classification"], "stock")
        self.assertEqual(manifest["write_result"]["readback_prefix_sha256"], manifest["write_result"]["expected_prefix_sha256"])
        self.assertIn("Restore write successful.\x1b[0m Restart the device to finish removing the boot hook.", output.getvalue())
        self.assertNotIn("Reboot not requested", output.getvalue())

    def test_flash_restore_reboot_asks_acpd_over_ssh_not_network_acp(self) -> None:
        output = io.StringIO()
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        patched_primary = patched_bank(stock_primary)
        template = firmware_template(stock_primary, product_id=113)
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        writer = FakeAcpdWriter(patched_primary)
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(template)
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(patched_primary, secondary, live_login=PATCHED_LOGIN_SCRIPT),
                ):
                    with writer.patched():
                        with FakeAcpDevice().patched() as device:
                            with mock.patch("timecapsulesmb.integrations.acp.set_property_int", side_effect=AssertionError("flash should not set other ACP properties")) as network_acp_set_mock:
                                with mock.patch("timecapsulesmb.services.flash.reboot_device", wraps=reboot_device) as reboot_spy:
                                    with redirect_stdout(output):
                                        rc = cli_flash.main([
                                            "--restore",
                                            "--yes",
                                            "--reboot",
                                            "--firmware-template",
                                            str(template_path),
                                            "--backup-dir",
                                            str(backup_dir),
                                        ])
            write_outcome = json.loads((backup_dir / "manifest.json").read_text())["write_outcome"]

        self.assertEqual(rc, 0)
        self.assertEqual(write_outcome["status"], "validated")
        self.assertEqual(write_outcome["post_write_action"], "ssh_reboot")
        self.assertTrue(write_outcome["rebooted"])
        self.assertTrue(write_outcome["waited_after_reboot"])
        self.assertEqual(device.calls[:3], ["read", "sleep 1", "request"])
        self.assertTrue(device.served_new_boot)
        network_acp_set_mock.assert_not_called()
        self.assertTrue(reboot_spy.call_args.kwargs["wait"])
        # The default limits: 90 s to start the reboot, 600 s to come back.
        self.assertNotIn("start_timeout_seconds", reboot_spy.call_args.kwargs)
        self.assertNotIn("up_timeout_seconds", reboot_spy.call_args.kwargs)
        text = output.getvalue()
        self.assertIn("ACP reboot requested.", text)
        self.assertIn("Device is back online.", text)
        self.assertIn("Run `tcapsule flash --check-apple` to verify Apple stock firmware.", text)
        self.assertNotIn("verify Samba startup", text)
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "success")

    def run_finish_write(
        self,
        *,
        operation: str,
        reboot: bool,
        no_wait: bool,
        device: FakeAcpDevice | None = None,
        secondary_refresh: bool = False,
        primary_login: str = "stock",
        follow_up: FollowUp | None = None,
        boot: BootState | None = None,
        wrote: bool = True,
        patch_change: PatchChange | None = None,
        running_login: str | None = "stock",
    ) -> tuple[int, str, dict[str, object], FakeCommandContext, FakeAcpDevice]:
        """_finish_write after a validated write, or after a plan with nothing to
        write (`wrote` False). The follow-up defaults to what the operation needs
        from a device in sync: a patch a power cycle, a restore a restart, a
        secondary rewrite nothing. A patch that replaces the firmware writes 7.8.1."""
        if follow_up is None:
            follow_up = FollowUp.NONE if secondary_refresh else (
                FollowUp.POWER_CYCLE if operation == "patch" else FollowUp.RESTART)
        output = io.StringIO()
        command_context = FakeCommandContext()
        debug_fields: dict[str, object] = {}
        command_context.add_debug_fields = debug_fields.update  # type: ignore[method-assign]
        command_context.debug_fields = debug_fields  # type: ignore[attr-defined]
        target = SimpleNamespace(router_mac=None, connection=SshConnection("root@10.0.0.2", "pw", "-o foo"))
        args = argparse.Namespace(reboot=reboot, no_wait=no_wait)
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp)
            bundle = SimpleNamespace(
                manifest={"write_outcome": {"status": "validated", "mode": operation}},
                backup_dir=backup_dir,
                inspection=SimpleNamespace(running_login=running_login),
            )
            with (device or FakeAcpDevice()).patched() as device:
                with mock.patch("timecapsulesmb.integrations.acp.set_property_int", side_effect=AssertionError("flash must not set other ACP properties")):
                    with redirect_stdout(output):
                        rc = cli_flash._finish_write(
                            command_context,
                            args=args,
                            operation=operation,
                            target=target,
                            bundle=bundle,
                            plan=FlashPlan(
                                mode=operation,
                                target_bank=None,
                                payload=make_payload(),
                                apple_match=None,
                                already_satisfied=not wrote,
                                secondary_refresh=SimpleNamespace(primary_login=primary_login) if secondary_refresh else None,
                                follow_up=follow_up,
                                boot=None if boot is None else BootInfo(boot, "primary"),
                                patch_change=patch_change,
                            ),
                            wrote=wrote,
                        )
            saved = json.loads((backup_dir / "manifest.json").read_text())
        return rc, output.getvalue(), saved["write_outcome"], command_context, device

    def test_a_patch_over_an_unrestarted_restore_needs_no_power_cycle(self) -> None:
        # The device still runs the boot hook the restore took off the flash.
        rc, text, outcome, _context, device = self.run_finish_write(
            operation="patch", reboot=False, no_wait=False, follow_up=FollowUp.NONE,
        )

        self.assertEqual(rc, 0)
        self.assertIn("The device already runs the boot hook, so it needs no restart.", text)
        self.assertNotIn("POWER-CYCLE REQUIRED", text)
        self.assertEqual(outcome["post_write_action"], "none")
        self.assertEqual(device.calls, [])

    def test_a_restore_before_the_patch_power_cycle_needs_no_restart_even_when_asked(self) -> None:
        # The device never started the boot hook: the restore puts back what it runs.
        rc, text, outcome, _context, device = self.run_finish_write(
            operation="restore", reboot=True, no_wait=False, follow_up=FollowUp.NONE,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(device.calls, [])
        self.assertIn("Restore write successful.", text)
        self.assertIn(" The device already runs Apple's boot script, so it needs no restart.", text)
        self.assertNotIn("Device returned after reboot", text)
        self.assertEqual(outcome["post_write_action"], "none")
        self.assertFalse(outcome["reboot_requested"])

    def test_reboot_finishes_a_restart_a_restore_with_nothing_to_write_waits_for(self) -> None:
        cases = [
            # (--reboot, rebooted, post-write action)
            (True, True, "ssh_reboot"),
            (False, False, "manual_reboot"),
        ]
        for reboot, rebooted, action in cases:
            with self.subTest(reboot=reboot):
                rc, text, outcome, _context, device = self.run_finish_write(
                    operation="restore", reboot=reboot, no_wait=False, follow_up=FollowUp.RESTART, wrote=False,
                )

                self.assertEqual(rc, 0)
                self.assertNotIn("write successful", text)
                self.assertEqual(outcome["post_write_action"], action)
                self.assertEqual(outcome.get("rebooted", False), rebooted)
                self.assertEqual("Device returned after reboot" in text, rebooted)
                self.assertEqual(bool(device.calls), rebooted)

    def test_reboot_says_why_it_is_skipped_when_the_device_needs_no_restart(self) -> None:
        runs_apple = "--reboot skipped: the device already runs Apple's boot script"
        not_known = "--reboot skipped: nothing was written, and the boot script the device runs is not known"
        cases = [
            # (follow-up, running boot script, wrote, the line printed, or None for a reboot)
            (FollowUp.NONE, "stock", True, runs_apple),
            (FollowUp.NONE, "stock", False, runs_apple),
            # A restore with nothing to write beside a script neither Apple's nor
            # the hook: nothing says the device runs Apple's.
            (FollowUp.NONE, "unknown", False, not_known),
            (FollowUp.RESTART, "stock", True, None),
        ]
        for follow_up, running_login, wrote, line in cases:
            with self.subTest(follow_up=follow_up.value, running_login=running_login, wrote=wrote):
                rc, text, outcome, _context, device = self.run_finish_write(
                    operation="restore", reboot=True, no_wait=True, follow_up=follow_up, wrote=wrote,
                    running_login=running_login,
                )

                self.assertEqual(rc, 0)
                self.assertEqual(runs_apple in text, line == runs_apple)
                self.assertEqual(not_known in text, line == not_known)
                self.assertEqual(bool(device.calls), line is None)
                self.assertEqual(outcome["post_write_action"], "none" if line else "ssh_reboot")

    def test_a_secondary_rewrite_leaves_a_pending_restart_pending(self) -> None:
        # Only the secondary was written: what the primary waited for, it still waits for.
        rc, text, outcome, _context, device = self.run_finish_write(
            operation="restore", reboot=True, no_wait=False, secondary_refresh=True,
            follow_up=FollowUp.RESTART, boot=BootState.UNHOOK_WAITS_FOR_RESTART,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(device.calls, [])
        self.assertIn(" The primary firmware was not changed.\n", text)
        self.assertIn(BOOT_STATE_NOTES[BootState.UNHOOK_WAITS_FOR_RESTART], text)
        self.assertEqual(outcome["post_write_action"], "manual_reboot")
        # The restart takes the boot hook out; patching before it would undo that.
        self.assertNotIn("tcapsule flash --patch", text)

    def test_a_secondary_rewrite_plan_keeps_the_boot_note(self) -> None:
        # Its summary says nothing about the primary, which still waits for its power cycle.
        boot = BootInfo(BootState.HOOK_WAITS_FOR_POWER_CYCLE, "primary")
        note = BOOT_STATE_NOTES[BootState.HOOK_WAITS_FOR_POWER_CYCLE]
        plans = [
            ({"mode": "restore", "write_requested": True, "secondary_refresh": {"end_offset": 4},
              "speaks_for_boot_state": False}, True),
            # A primary write's summary says what the write leaves the device needing.
            ({"mode": "restore", "write_requested": True, "secondary_refresh": None, "follow_up": "restart",
              "speaks_for_boot_state": True}, False),
            ({"mode": "patch", "write_requested": True, "follow_up": "power_cycle", "speaks_for_boot_state": True}, False),
        ]
        for plan, noted in plans:
            with self.subTest(plan=plan):
                output = io.StringIO()
                manifest = {"backup_dir": "backup", "operation": plan["mode"], "banks": [], "flash_plan": plan}
                with redirect_stdout(output):
                    cli_flash.print_flash_summary(manifest, boot)
                self.assertEqual(note in output.getvalue(), noted, output.getvalue())

    def test_flash_patch_write_records_manual_power_cycle_without_rebooting(self) -> None:
        rc, text, outcome, command_context, device = self.run_finish_write(
            operation="patch", reboot=False, no_wait=False,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(device.calls, [])
        self.assertEqual(outcome["post_write_action"], "manual_power_cycle")
        self.assertFalse(outcome["reboot_requested"])
        self.assertEqual(outcome["status"], "validated")
        self.assertIn("POWER-CYCLE REQUIRED", text)
        self.assertIn("Patch write successful.", text)
        self.assertEqual(command_context.result, "success")

    def test_a_patch_that_replaces_the_firmware_names_the_build_it_wrote(self) -> None:
        rc, text, outcome, _context, device = self.run_finish_write(
            operation="patch", reboot=False, no_wait=False, patch_change=PatchChange.REPLACES_FIRMWARE,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(device.calls, [])
        self.assertIn("POWER-CYCLE REQUIRED", text)
        self.assertIn("Patch write successful.", text)
        self.assertIn(
            " The primary bank now holds Apple firmware 7.8.1 with the boot hook. Unplug the device to start the "
            "boot hook.\n", text,
        )
        self.assertEqual(outcome["post_write_action"], "manual_power_cycle")

    def test_a_patch_that_only_adds_the_hook_names_no_build(self) -> None:
        _rc, text, _outcome, _context, _device = self.run_finish_write(
            operation="patch", reboot=False, no_wait=False, patch_change=PatchChange.ADDS_HOOK,
        )

        self.assertIn("Patch write successful.\x1b[0m Unplug the device to start the boot hook.\n", text)
        self.assertNotIn("now holds", text)

    def test_after_a_backup_rewrite_the_next_step_depends_on_the_primarys_login(self) -> None:
        cases = [
            ("stock", "Run `tcapsule flash --patch` to install the boot hook.\n"),
            ("already_patched", "The primary bank keeps the boot hook. To put Apple stock firmware back on it, run "
                                "`tcapsule flash --restore` again.\n"),
            # Patch and restore would both replace a boot script we do not know.
            ("unknown", ""),
        ]
        for login, next_step in cases:
            with self.subTest(primary_login=login):
                rc, text, _outcome, _context, _device = self.run_finish_write(
                    operation="restore", reboot=False, no_wait=False, secondary_refresh=True, primary_login=login,
                )

                self.assertEqual(rc, 0)
                self.assertTrue(text.endswith("no reboot is needed.\n" + next_step), text)

    def test_the_patch_prompt_says_what_the_write_changes(self) -> None:
        cases = [
            (PatchChange.REPLACES_FIRMWARE, FollowUp.POWER_CYCLE,
             "This will replace the firmware in the primary bank with Apple firmware 7.8.1 and add the boot hook. After "
             "the write, unplug the device, wait 10 seconds and plug it back in to start the new firmware. Continue?"),
            (PatchChange.ADDS_HOOK, FollowUp.POWER_CYCLE,
             "This will patch the primary firmware bank. After the write, unplug the device, wait 10 seconds and plug "
             "it back in to start the boot hook. Continue?"),
            (PatchChange.ADDS_HOOK, FollowUp.NONE,
             "This will patch the primary firmware bank. The device still runs the boot hook, so no power cycle is "
             "needed after the write. Continue?"),
        ]
        for change, follow, prompt in cases:
            with self.subTest(change=change.value, follow_up=follow.value):
                plan = FlashPlan(mode="patch", target_bank=SimpleNamespace(name="primary"), payload=make_payload(),
                                 apple_match=None, already_satisfied=False, patch_change=change, follow_up=follow)
                self.assertEqual(cli_flash._confirmation_prompt(plan), prompt)

    def test_the_restore_prompt_says_what_follows_the_write(self) -> None:
        cases = [
            (FollowUp.RESTART, True, "The device restarts once the write is verified. Continue?"),
            (FollowUp.RESTART, False, "Restart the device afterwards to finish removing the boot hook. Continue?"),
            (FollowUp.NONE, False, "The device still runs Apple's boot script, so no restart is needed after the write. "
                                   "Continue?"),
        ]
        for follow, reboot, ending in cases:
            with self.subTest(follow_up=follow.value, reboot=reboot):
                plan = FlashPlan(mode="restore", target_bank=SimpleNamespace(name="primary"), payload=make_payload(),
                                 apple_match=None, already_satisfied=False, follow_up=follow)
                prompt = cli_flash._confirmation_prompt(plan, reboot=reboot)
                self.assertTrue(prompt.startswith("This will flash Apple stock firmware "), prompt)
                self.assertTrue(prompt.endswith(ending), prompt)

    def test_the_firmware_choice_needs_a_mode_that_uses_it(self) -> None:
        for argv in (["--firmware-version", "7.8.1"], ["--read-only", "--firmware-template", "file.basebinary"]):
            stderr = io.StringIO()
            with self.subTest(argv=argv), redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                cli_flash.main(argv)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("--firmware-version and --firmware-template are not used with --read-only", stderr.getvalue())

    def test_flash_secondary_restore_needs_no_reboot_even_when_asked(self) -> None:
        # The device keeps running the primary it booted; restarting adds nothing.
        rc, text, outcome, command_context, device = self.run_finish_write(
            operation="restore", reboot=True, no_wait=False, secondary_refresh=True,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(device.calls, [])
        self.assertEqual(outcome["post_write_action"], "none")
        self.assertFalse(outcome["reboot_requested"])
        self.assertIn("Backup firmware bank restored and verified.", text)
        self.assertIn("Run `tcapsule flash --patch` to install the boot hook.", text)
        self.assertNotIn("POWER-CYCLE REQUIRED", text)
        self.assertNotIn("Unplug the device", text)
        self.assertNotIn("Restart the device", text)
        self.assertIn("--reboot skipped: restore rewrote only the secondary (backup) bank, so no restart is asked for.",
                      text)
        self.assertEqual(command_context.result, "success")

    def test_flash_restore_write_without_reboot_records_manual_reboot(self) -> None:
        rc, text, outcome, _context, device = self.run_finish_write(
            operation="restore", reboot=False, no_wait=False,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(device.calls, [])
        self.assertEqual(outcome["post_write_action"], "manual_reboot")
        self.assertFalse(outcome["reboot_requested"])
        self.assertIn("Restore write successful.", text)
        self.assertNotIn("POWER-CYCLE REQUIRED", text)

    def test_flash_restore_reboot_and_wait_records_reboot(self) -> None:
        rc, text, outcome, command_context, device = self.run_finish_write(
            operation="restore", reboot=True, no_wait=False,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(device.calls.count("request"), 1)
        self.assertTrue(device.served_new_boot)
        self.assertEqual(outcome["post_write_action"], "ssh_reboot")
        self.assertTrue(outcome["reboot_requested"])
        self.assertTrue(outcome["rebooted"])
        self.assertTrue(outcome["waited_after_reboot"])
        # The write's result comes first, then how the reboot went.
        self.assertLess(text.index("Restore write successful."), text.index("Device returned after reboot."))
        self.assertNotIn("Restart the device", text)
        self.assertEqual(command_context.debug_fields["reboot_request_strategy"], "network_acp")

    def test_flash_restore_reboot_that_never_goes_down_asks_for_power_cycle(self) -> None:
        rc, text, outcome, command_context, device = self.run_finish_write(
            operation="restore", reboot=True, no_wait=False, device=FakeAcpDevice(reboots=False),
        )

        self.assertEqual(rc, 1)
        self.assertEqual(device.calls.count("request"), 1)
        self.assertEqual(outcome["post_write_action"], "ssh_reboot")
        self.assertTrue(outcome["reboot_requested"])
        self.assertFalse(outcome["rebooted"])
        self.assertIn("Firmware restore write validated, but the device did not restart after the reboot request.", text)
        self.assertIn("POWER-CYCLE REQUIRED", text)
        self.assertNotIn("Device returned after reboot.", text)
        self.assertEqual(command_context.result, "failure")

    def test_flash_restore_reboot_that_never_comes_back_asks_for_power_cycle(self) -> None:
        rc, text, outcome, _context, _device = self.run_finish_write(
            operation="restore", reboot=True, no_wait=False, device=FakeAcpDevice(kernel_after=10_000),
        )

        self.assertEqual(rc, 1)
        self.assertFalse(outcome["rebooted"])
        self.assertIn("Timed out waiting for SSH after reboot.", text)
        self.assertIn("POWER-CYCLE REQUIRED", text)

    def test_flash_restore_reboot_no_wait_skips_reboot_observation(self) -> None:
        rc, text, outcome, _context, device = self.run_finish_write(
            operation="restore", reboot=True, no_wait=True,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(device.calls, ["request"])
        self.assertEqual(outcome["post_write_action"], "ssh_reboot")
        self.assertTrue(outcome["reboot_requested"])
        self.assertFalse(outcome["rebooted"])
        self.assertFalse(outcome["waited_after_reboot"])
        self.assertIn("not waiting for the device", text)

    def test_flash_restore_reboot_no_wait_fails_when_reboot_request_fails(self) -> None:
        rc, text, outcome, command_context, device = self.run_finish_write(
            operation="restore",
            reboot=True,
            no_wait=True,
            device=FakeAcpDevice(request_error=ACPConnectionError("Could not connect to ACP on 10.0.0.2:5009: refused")),
        )

        self.assertEqual(rc, 1)
        self.assertEqual(device.calls, ["request"])
        self.assertTrue(outcome["reboot_requested"])
        self.assertFalse(outcome["rebooted"])
        self.assertIn("ACP reboot request failed: Could not connect to ACP on 10.0.0.2:5009: refused", text)
        self.assertNotIn("not waiting for the device", text)
        self.assertNotIn("POWER-CYCLE REQUIRED", text)
        self.assertEqual(command_context.result, "failure")

    def test_flash_restore_noops_when_active_bank_already_matches_apple(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary),
                ):
                    with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                        with redirect_stdout(output):
                            rc = cli_flash.main([
                                "--restore",
                                "--yes",
                                "--firmware-template",
                                str(template_path),
                                "--backup-dir",
                                str(backup_dir),
                            ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertTrue(manifest["flash_plan"]["already_satisfied"])
        self.assertTrue(manifest["flash_plan"]["apple_match"]["matched"])
        self.assertFalse(manifest["banks"][0]["would_write"])
        self.assertEqual(manifest["banks"][0]["write_decision"], "primary bank already matches requested Apple stock firmware; no write needed")
        self.assertEqual(manifest["write_outcome"]["status"], "not_needed")
        self.assertFalse(manifest["write_outcome"]["write_may_have_modified_device"])
        self.assertIn("write decision=primary bank already matches requested Apple stock firmware", output.getvalue())
        self.assertIn("Flash plan is already satisfied; no write is needed.", output.getvalue())

    def test_restore_reboot_finishes_a_restore_the_device_has_not_restarted_from(self) -> None:
        # The primary already holds Apple's build, but the device still runs
        # the boot hook: nothing is written, and --reboot sends the one restart.
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with self.flash_cli(command_context), mock.patch(
                "timecapsulesmb.services.flash.read_flash_inputs",
                return_value=flash_inputs(primary, secondary, live_login=PATCHED_LOGIN_SCRIPT),
            ), mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock, \
                    FakeAcpDevice().patched() as device, redirect_stdout(output):
                rc = cli_flash.main([
                    "--restore", "--yes", "--reboot", "--firmware-template", str(template_path),
                    "--backup-dir", str(backup_dir),
                ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertEqual(manifest["flash_plan"]["follow_up"], "restart")
        outcome = manifest["write_outcome"]
        self.assertEqual((outcome["status"], outcome["post_write_action"]), ("not_needed", "ssh_reboot"))
        self.assertTrue(outcome["rebooted"])
        self.assertEqual(device.calls.count("request"), 1)
        text = output.getvalue()
        self.assertIn("Restart the device to finish removing the boot hook.", text)
        self.assertNotIn("write successful", text)
        self.assertIn("Device returned after reboot.", text)

    def test_flash_check_apple_reports_match_without_zopfli_or_write(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        # A secondary whose footer fails: its firmware is not read, so only the primary is compared.
        secondary = bytearray(make_bank(release=b"NetBSD 4.0_BETA2 #0: old"))
        secondary[-32] ^= 0x01
        secondary = bytes(secondary)
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with mock.patch("timecapsulesmb.flash.require_python_module", side_effect=AssertionError("zopfli not needed")):
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                            with redirect_stdout(output):
                                rc = cli_flash.main([
                                    "--check-apple",
                                    "--firmware-template",
                                    str(template_path),
                                    "--backup-dir",
                                    str(backup_dir),
                                ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertEqual(manifest["operation"], "check_apple")
        self.assertEqual([result["content"] for result in manifest["flash_plan"]["apple_matches"]], ["apple"])
        self.assertIn(
            f"Apple firmware check:\n  primary: the Apple firmware in {template_path.resolve()}\n"
            "  secondary: not compared; its firmware could not be read\n",
            output.getvalue(),
        )
        self.assertIn("The firmware bank checked matches Apple stock firmware.", output.getvalue())

    def test_check_apple_names_the_boot_hook_and_the_unlisted_backup(self) -> None:
        # A patched primary, and a secondary that is
        # Apple firmware Apple's catalog does not list.
        stock = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        # Another build of the running release, so both banks are checked.
        secondary = make_bank(release=b"NetBSD 4.0_STABLE #0: factory")
        primary = patched_bank(stock)
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            with self.flash_cli(command_context), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs",
                               return_value=flash_inputs(primary, secondary, live_login=PATCHED_LOGIN_SCRIPT)), \
                    serve_apple_catalog(("7.8.1", firmware_template(stock, product_id=113)),
                                        cache_root=Path(tmp) / "cache"), \
                    redirect_stdout(output):
                rc = cli_flash.main(["--check-apple", "--backup-dir", str(backup_dir)])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        text = output.getvalue()
        self.assertIn("Apple firmware check:\n  primary: Apple firmware 7.8.1, with the boot hook\n", text)
        self.assertIn("  secondary: does not match the firmware Apple publishes for syAP 113 (7.8.1)\n", text)
        self.assertIn("The secondary (backup) bank matches none of the firmware Apple publishes for this model.", text)
        self.assertEqual([result["content"] for result in manifest["flash_plan"]["apple_matches"]],
                         ["apple_with_boot_hook", "no_match"])

    def test_flash_patch_writes_the_newest_build_over_a_primary_apple_does_not_list(self) -> None:
        # A stock primary of a build Apple's catalog does not list: patch
        # writes the catalog's newest build with the boot hook instead.
        listed = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        unlisted = make_bank(release=b"NetBSD 4.0_STABLE #0: factory")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        output = io.StringIO()
        prompts: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            with zopfli_available(), self.flash_cli(command_context), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs",
                               return_value=flash_inputs(unlisted, listed)), \
                    serve_apple_catalog(("7.8.1", firmware_template(listed, product_id=113)),
                                        cache_root=Path(tmp) / "cache"), \
                    mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock, \
                    mock.patch("builtins.input", side_effect=lambda prompt="": prompts.append(prompt) or "n"), \
                    redirect_stdout(output):
                rc = cli_flash.main(["--patch", "--backup-dir", str(backup_dir)])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertEqual(manifest["flash_plan"]["patch_change"], "replaces_firmware")
        self.assertEqual(manifest["flash_plan"]["payload"]["template_version"], "7.8.1")
        summary = flash_workflow.write_plan_summary(manifest["flash_plan"])
        self.assertEqual((summary.key, summary.args), ("flash.patch_update_plan", ("7.8.1",)))
        self.assertIn(summary.text, output.getvalue())
        self.assertEqual(len(prompts), 1)

    def test_flash_check_apple_checks_both_banks_that_pass_their_checks(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with mock.patch("timecapsulesmb.flash.require_python_module", side_effect=AssertionError("zopfli not needed")):
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                            with redirect_stdout(output):
                                rc = cli_flash.main([
                                    "--check-apple",
                                    "--firmware-template",
                                    str(template_path),
                                    "--backup-dir",
                                    str(backup_dir),
                                ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        # Both banks pass, and both are checked; the bootloader starts the primary.
        self.assertEqual(manifest["active_bank"], "primary")
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        self.assertEqual(
            [(result["bank"], result["match"]["matched"]) for result in manifest["flash_plan"]["apple_matches"]],
            [("primary", True), ("secondary", True)],
        )
        self.assertIn(f"  primary: the Apple firmware in {template_path.resolve()}\n", output.getvalue())
        self.assertIn(f"  secondary: the Apple firmware in {template_path.resolve()}\n", output.getvalue())
        self.assertIn("Both firmware banks match Apple stock firmware.", output.getvalue())

    def test_flash_download_only_validates_firmware_without_write(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary),
                ):
                    with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                        with redirect_stdout(output):
                            rc = cli_flash.main([
                                "--download-only",
                                "--firmware-template",
                                str(template_path),
                                "--backup-dir",
                                str(backup_dir),
                            ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertEqual(manifest["operation"], "download_only")
        self.assertEqual(manifest["flash_plan"]["payload"]["key_id"], "observed-k30a-78100")
        # The older secondary is compared too, and is another build.
        self.assertFalse(manifest["flash_plan"]["already_satisfied"])
        self.assertTrue(manifest["flash_plan"]["apple_match"]["matched"])

    def test_flash_download_only_validates_template_for_the_bank_the_device_starts(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary),
                ):
                    with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                        with redirect_stdout(output):
                            rc = cli_flash.main([
                                "--download-only",
                                "--firmware-template",
                                str(template_path),
                                "--backup-dir",
                                str(backup_dir),
                            ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())
            payload_exists = Path(manifest["files"]["primary_download_only_basebinary_payload"]).exists()

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertEqual(manifest["active_bank"], "primary")
        self.assertEqual(manifest["flash_plan"]["target_bank"], "primary")
        self.assertEqual(manifest["files"]["primary_download_only_basebinary_payload"],
                         str((backup_dir / "primary.download_only.basebinary").resolve()))
        self.assertEqual(manifest["flash_plan"]["payload"]["key_id"], "observed-k30a-78100")
        self.assertTrue(payload_exists)
        self.assertIn("Firmware payload: source=", output.getvalue())

    def test_flash_download_only_reports_mismatch_without_write(self) -> None:
        output = io.StringIO()
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        patched_primary = patched_bank(stock_primary)
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(stock_primary, product_id=113))
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(patched_primary, secondary, live_login=PATCHED_LOGIN_SCRIPT),
                ):
                    with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                        with redirect_stdout(output):
                            rc = cli_flash.main([
                                "--download-only",
                                "--firmware-template",
                                str(template_path),
                                "--backup-dir",
                                str(backup_dir),
                            ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 0)
        flash_mock.assert_not_called()
        self.assertFalse(manifest["flash_plan"]["already_satisfied"])
        self.assertFalse(manifest["flash_plan"]["apple_match"]["matched"])
        self.assertFalse(manifest["flash_plan"]["write_requested"])
        self.assertFalse(manifest["banks"][0]["would_write"])
        self.assertEqual(manifest["banks"][0]["write_decision"], "download only; no firmware write planned")

    def test_flash_restore_refuses_wrong_product_template_before_acp(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "wrong-product.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=106))
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    return_value=flash_inputs(primary, secondary),
                ):
                    with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                        with redirect_stdout(output):
                            rc = cli_flash.main([
                                "--restore",
                                "--yes",
                                "--firmware-template",
                                str(template_path),
                                "--backup-dir",
                                str(Path(tmp) / "backup"),
                            ])

        self.assertEqual(rc, 1)
        flash_mock.assert_not_called()
        self.assertIn("does not match device syAP", output.getvalue())
        self.assertIn("flash_error_stage=plan_flash", command_context.finish.call_args.kwargs["error"])
        self.assertNotIn("flash_error_stage", command_context.finish.call_args.kwargs)

    def test_flash_restore_refuses_non_stock_template_before_acp(self) -> None:
        output = io.StringIO()
        stock_primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        patched_primary = patched_bank(stock_primary)
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "patched-template.basebinary"
            template_path.write_bytes(firmware_template(patched_primary, product_id=113))
            with self.flash_cli(command_context):
                with mock.patch(
                    "timecapsulesmb.services.flash.read_flash_inputs",
                    # The bank is the template, so only the template's LOGIN check refuses it.
                    return_value=flash_inputs(patched_primary, secondary, live_login=PATCHED_LOGIN_SCRIPT),
                ):
                    with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank") as flash_mock:
                        with redirect_stdout(output):
                            rc = cli_flash.main([
                                "--restore",
                                "--yes",
                                "--firmware-template",
                                str(template_path),
                                "--backup-dir",
                                str(Path(tmp) / "backup"),
                            ])

        self.assertEqual(rc, 1)
        flash_mock.assert_not_called()
        self.assertIn("Apple firmware template LOGIN classification is already_patched", output.getvalue())
        self.assertIn("flash_error_stage=plan_flash", command_context.finish.call_args.kwargs["error"])

    def test_flash_patch_and_restore_are_mutually_exclusive(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                cli_flash.main(["--patch", "--restore"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("not allowed with argument", stderr.getvalue())

    def test_flash_write_readback_sha_mismatch_fails_before_reboot(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank", return_value=SimpleNamespace(command=0x03, reply_body=b"")):
                            with mock.patch("timecapsulesmb.services.flash.dump_remote_bank", return_value=primary):
                                with FakeAcpDevice().patched() as reboot_mock:
                                    with redirect_stdout(output):
                                        rc = cli_flash.main([
                                            "--patch",
                                            "--yes",
                                            "--firmware-template",
                                            str(template_path),
                                            "--backup-dir",
                                            str(Path(tmp) / "backup"),
                                        ])

        self.assertEqual(rc, 1)
        self.assertEqual(reboot_mock.calls, [])
        self.assertIn("the firmware image does not match: read back ", output.getvalue())
        self.assertEqual(command_context.finish.call_args.kwargs["result"], "failure")
        self.assertIn("flash_error_stage=post_write_validation", command_context.finish.call_args.kwargs["error"])
        self.assertIn("the firmware image does not match", command_context.finish.call_args.kwargs["error"])
        self.assertNotIn("flash_error_stage", command_context.finish.call_args.kwargs)
        self.assertNotIn("flash_error", command_context.finish.call_args.kwargs)

    def test_flash_write_full_bank_mismatch_fails_even_when_prefix_matches(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        # The write catches only ACPError from cks1, so reading it would raise this out of the CLI.
        writer = FakeAcpdWriter(primary, damage=lambda bank: bank[:-1] + bytes([bank[-1] ^ 0x01]),
                                cks1_error=AssertionError("ACP checksum should not be read after full-bank mismatch"))
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with writer.patched():
                            with FakeAcpDevice().patched() as reboot_mock:
                                with redirect_stdout(output):
                                    rc = cli_flash.main([
                                        "--patch",
                                        "--yes",
                                        "--firmware-template",
                                        str(template_path),
                                        "--backup-dir",
                                        str(backup_dir),
                                    ])
            manifest = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 1)
        self.assertEqual(writer.writes, 1)
        self.assertEqual(reboot_mock.calls, [])
        self.assertIn(f"byte {len(primary) - 1} outside the image is neither erased nor what it was", output.getvalue())
        self.assertEqual(manifest["write_outcome"]["status"], "failed")
        self.assertEqual(manifest["write_outcome"]["stage"], "post_write_validation")
        self.assertTrue(manifest["write_outcome"]["write_may_have_modified_device"])
        self.assertIn(f"byte {len(primary) - 1} outside the image", manifest["write_outcome"]["message"])

    def test_flash_write_readback_ssh_error_is_reported_without_traceback(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank", return_value=SimpleNamespace(command=0x03, reply_body=b"")) as flash_mock:
                            with mock.patch("timecapsulesmb.services.flash.dump_remote_bank", side_effect=SshError("ssh command failed with rc=255")):
                                with mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=AssertionError("ACP checksum should not be read after read-back failure")) as acp_mock:
                                    with FakeAcpDevice().patched() as reboot_mock:
                                        with redirect_stdout(output):
                                            rc = cli_flash.main([
                                                "--patch",
                                                "--yes",
                                                "--firmware-template",
                                                str(template_path),
                                                "--backup-dir",
                                                str(Path(tmp) / "backup"),
                                            ])

        self.assertEqual(rc, 1)
        flash_mock.assert_called_once()
        acp_mock.assert_not_called()
        self.assertEqual(reboot_mock.calls, [])
        # The write was sent, so the bank may have changed: inspect before any restart.
        self.assertIn("The primary firmware bank could not be read back after the ACP write: ssh command failed",
                      output.getvalue())
        self.assertIn("Before you restart or unplug the device, run `tcapsule flash --read-only`: it shows",
                      output.getvalue())
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertIn("flash_error_stage=post_write_validation", finished["error"])
        self.assertIn("could not be read back after the ACP write: ssh command failed", finished["error"])
        self.assertNotIn("flash_error_stage", finished)
        self.assertNotIn("flash_error", finished)

    def test_flash_write_acp_error_is_reported_to_telemetry_without_traceback(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())

        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with mock.patch("timecapsulesmb.services.flash.flash_firmware_bank",
                                        acp_flash_write(fails=ACPAuthError("ACP command failed with error_code -0x14"))):
                            with redirect_stdout(output):
                                rc = cli_flash.main([
                                    "--patch",
                                    "--yes",
                                    "--firmware-template",
                                    str(template_path),
                                    "--backup-dir",
                                    str(Path(tmp) / "backup"),
                                ])

        self.assertEqual(rc, 1)
        self.assertIn("ACP flash command failed", output.getvalue())
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertIn("flash_error_stage=write_primary_bank", finished["error"])
        self.assertIn("ACP flash command failed", finished["error"])
        self.assertNotIn("flash_error_stage", finished)
        self.assertNotIn("flash_error", finished)

    def test_a_write_acpd_refuses_the_connection_for_leaves_the_backup_usable(self) -> None:
        # Nothing reached ACPd, so the run says nothing was written and the
        # backup still describes the banks.
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        writer = FakeAcpdWriter(primary, connect_error=ACPConnectionError(
            "Could not connect to ACP on 10.0.0.2:5009: [Errno 61] Connection refused"))
        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available(), self.flash_cli(command_context), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs", return_value=flash_inputs(primary, secondary)), \
                    writer.patched(), redirect_stdout(output):
                rc = cli_flash.main(["--patch", "--yes", "--firmware-template", str(template_path),
                                     "--backup-dir", str(Path(tmp) / "backup")])
            manifest = json.loads((Path(tmp) / "backup" / "manifest.json").read_text())

        self.assertEqual(rc, 1)
        self.assertEqual(writer.writes, 0)
        self.assertIn("so nothing was written: Could not connect to ACP", output.getvalue())
        outcome = manifest["write_outcome"]
        self.assertEqual((outcome["status"], outcome["stage"], outcome["write_may_have_modified_device"]),
                         ("failed", "pre_write_validation", False))
        flash_service.require_backup_fresh_for_plan(manifest)
        self.assertIn("flash_error_stage=pre_write_validation", command_context.finish.call_args.kwargs["error"])

    def test_a_patch_is_verified_after_a_release_that_began_during_the_write(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        world, writer = ReleaseWorld(Release(-100)), FakeAcpdWriter(primary)
        writer.cks1 = world.acp_read(writer.cks1)
        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available(), self.flash_cli(command_context), world.patched(), \
                    mock.patch("timecapsulesmb.services.flash.read_flash_inputs", return_value=flash_inputs(primary, secondary)), \
                    writer.patched(), redirect_stdout(output):
                rc = cli_flash.main(["--patch", "--yes", "--firmware-template", str(template_path),
                                     "--backup-dir", str(Path(tmp) / "backup")])
            manifest = json.loads((Path(tmp) / "backup" / "manifest.json").read_text())

        self.assertEqual((rc, writer.writes, world.stops), (0, 1, [277]))
        self.assertEqual(manifest["write_outcome"]["status"], "validated")
        self.assertIn("Stopped a stuck program of Apple's AirPort service.", output.getvalue())

    def test_flash_write_postwrite_acp_checksum_error_is_reported_without_traceback(self) -> None:
        output = io.StringIO()
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        secondary = make_bank(release=b"NetBSD 4.0_BETA2 #0: old")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        writer = FakeAcpdWriter(primary, cks1_error=ACPConnectionError("ACP service unavailable"))
        with tempfile.TemporaryDirectory() as tmp:
            template_path = Path(tmp) / "7.8.1.basebinary"
            template_path.write_bytes(firmware_template(primary, product_id=113))
            with zopfli_available():
                with self.flash_cli(command_context):
                    with mock.patch(
                        "timecapsulesmb.services.flash.read_flash_inputs",
                        return_value=flash_inputs(primary, secondary),
                    ):
                        with writer.patched():
                            with FakeAcpDevice().patched() as reboot_mock:
                                with redirect_stdout(output):
                                    rc = cli_flash.main([
                                        "--patch",
                                        "--yes",
                                        "--firmware-template",
                                        str(template_path),
                                        "--backup-dir",
                                        str(Path(tmp) / "backup"),
                                    ])

        self.assertEqual(rc, 1)
        self.assertEqual(writer.writes, 1)
        self.assertEqual(reboot_mock.calls, [])
        self.assertIn("ACP checksum property cks1 read failed after write", output.getvalue())
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertIn("flash_error_stage=post_write_validation", finished["error"])
        self.assertIn("ACP service unavailable", finished["error"])
        self.assertNotIn("flash_error_stage", finished)
        self.assertNotIn("flash_error", finished)

    def test_a_restore_refused_over_an_unknown_boot_script_sends_the_live_login_with_its_error(self) -> None:
        # The refusal is about that script, so the error carries it for the bug report.
        unknown_login = b"#!/bin/sh\n# PROVIDE: LOGIN\nexit 0\n"
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: factory", login=unknown_login)
        listed = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        command_context = FakeCommandContext(compatibility=self.make_supported_netbsd4_stable_compatibility())
        with tempfile.TemporaryDirectory() as tmp, self.flash_cli(command_context), \
                mock.patch("timecapsulesmb.services.flash.read_flash_inputs",
                           return_value=flash_inputs(primary, listed, live_login=unknown_login)), \
                serve_apple_catalog(("7.8.1", firmware_template(listed, product_id=113)),
                                    cache_root=Path(tmp) / "cache"), \
                redirect_stdout(io.StringIO()):
            rc = cli_flash.main(["--restore", "--yes", "--backup-dir", str(Path(tmp) / "backup")])

        self.assertEqual(rc, 1)
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["result"], "failure")
        error = finished["error"]
        self.assertIn("flash_error_stage=plan_flash", error)
        self.assertIn("boot script is neither Apple's nor the boot hook", error)
        self.assertIn("flash_login_mismatch_file=/etc/rc.d/LOGIN", error)
        self.assertIn(f"flash_login_mismatch_size={len(unknown_login)}", error)
        self.assertIn(f"flash_login_mismatch_sha256={sha256_hex(unknown_login)}", error)
        self.assertIn("flash_login_mismatch_truncated=False", error)
        self.assertIn("flash_login_mismatch_base64=IyEvYmluL3NoCiMgUFJPVklERTogTE9HSU4KZXhpdCAwCg==", error)
        self.assertNotIn("flash_error_stage", finished)
        self.assertNotIn("flash_error", finished)
        self.assertNotIn("flash_login_mismatch_file", finished)

    def test_a_patch_that_replaces_an_unknown_boot_script_reports_the_running_one(self) -> None:
        # The plan warns that patching replaces the script; telemetry keeps the
        # running script even though the prompt is answered no.
        unknown_login = b"#!/bin/sh\n# PROVIDE: LOGIN\nexit 0\n"
        current = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        # Room for the build with the boot hook.
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current", login=unknown_login, room=512)

        rc, text, prompts, manifest, command_context = self.run_patch_with_template(
            primary, current, current, live_login=unknown_login,
        )

        self.assertEqual(rc, 0, text)
        self.assertEqual(len(prompts), 1)
        self.assertEqual([warning["summary_key"] for warning in manifest["flash_plan"]["warnings"]],
                         ["flash.plan_warning.replaces_unrecognized_script"])
        finished = command_context.finish.call_args.kwargs
        self.assertEqual(finished["flash_replaced_login_size"], len(unknown_login))
        self.assertEqual(finished["flash_replaced_login_sha256"], sha256_hex(unknown_login))
        self.assertIs(finished["flash_replaced_login_truncated"], False)
        self.assertEqual(finished["flash_replaced_login_base64"], "IyEvYmluL3NoCiMgUFJPVklERTogTE9HSU4KZXhpdCAwCg==")

    def test_a_patch_over_apples_boot_script_reports_no_script(self) -> None:
        current = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        # The bank's script is not one this program knows, but the device runs Apple's.
        primary = make_bank(release=b"NetBSD 4.0_STABLE #0: current", login=b"#!/bin/sh\n# PROVIDE: LOGIN\nexit 0\n",
                            room=512)
        for bank, live_login in ((make_bank(release=b"NetBSD 4.0_STABLE #0: current", room=512), STOCK_LOGIN_NETBSD4_DUMMY),
                                 (primary, STOCK_LOGIN_NETBSD4_DUMMY)):
            with self.subTest(bank_login_known=bank is not primary):
                rc, text, _prompts, _manifest, command_context = self.run_patch_with_template(
                    bank, current, current, live_login=live_login,
                )

                self.assertEqual(rc, 0, text)
                self.assertFalse([key for key in command_context.finish.call_args.kwargs
                                  if key.startswith("flash_replaced_login")])

    def test_a_plan_that_fails_for_another_reason_leaves_the_live_login_out(self) -> None:
        # Patch replaces an unknown boot script instead of refusing it, so this failure is about the build it
        # would write.
        unknown_login = b"#!/bin/sh\n# PROVIDE: LOGIN\nexit 0\n"
        for primary, live_login in (
            (make_bank(release=b"NetBSD 4.0_STABLE #0: current", login=unknown_login), unknown_login),
            (make_bank(release=b"NetBSD 4.0_STABLE #0: current"), STOCK_LOGIN_NETBSD4_DUMMY),
        ):
            with self.subTest(live_login=live_login):
                rc, _text, _prompts, _manifest, command_context = self.run_patch_with_template(
                    primary, make_bank(release=b"NetBSD 4.0_BETA2 #0: old"), make_bank(release=b"NetBSD 6.0 #0: other"),
                    live_login=live_login,
                )

                self.assertEqual(rc, 1)
                error = command_context.finish.call_args.kwargs["error"]
                self.assertIn("does not run this device's kernel", error)
                self.assertNotIn("flash_login_mismatch_file", error)

    def test_flash_rejects_non_netbsd4_before_dumping_banks(self) -> None:
        command_context = FakeCommandContext(compatibility=self.make_supported_compatibility())
        with self.flash_cli(command_context):
            with mock.patch("timecapsulesmb.services.flash.read_flash_inputs") as read_mock:
                with self.assertRaises(SystemExit) as raised:
                    cli_flash.main(["--read-only"])

        message = str(raised.exception)
        self.assertIn("flash is only supported for NetBSD 4", message)
        self.assertIn("https://github.com/jamesyc/TimeCapsuleSMB/issues/160", message)
        read_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
