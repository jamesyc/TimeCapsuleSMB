from __future__ import annotations

import json
import plistlib
import re
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from tests.fixtures import summary_payloads
from timecapsulesmb.app.context import AppOperationContext
from timecapsulesmb.app.events import AppEvent, EventSink
from timecapsulesmb.core.messages import NETBSD4_ACTIVATION_COMPLETED
from timecapsulesmb.app.contracts import set_ssh_payload
from timecapsulesmb.core.summaries import SUMMARY_KEYS, Summary
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.set_ssh import SetSshStatusResult, disable_set_ssh
from tests.reboot_support import FakeAcpDevice
from timecapsulesmb.transport.ssh import SshConnection
from timecapsulesmb.services.maintenance import fsck_failure_message


RESOURCES = Path(__file__).resolve().parents[1] / "macos/TimeCapsuleSMB/Sources/TimeCapsuleSMBApp/Resources"
LANGUAGES = ("en", "de", "es", "fr", "it", "lt", "nl", "pt", "ru", "zh-Hans")
STRING_LINE = re.compile(r'^"([^"]+)"\s*=\s*"((?:[^"\\]|\\.)*)";\s*$')
# %d/%ld/%lld/%i/%u are integers and %@ is a string. A plural variable
# (%#@name@) is always an integer: tests/test_localization_plurals.py checks
# that each one is declared with value type lld.
PLACEHOLDER = re.compile(r"%(?:(\d+)\$)?(#@\w+@|l{0,2}[diu]|@)")


@contextmanager
def check_translation(case: unittest.TestCase, **location: object):
    """Report every failing entry with its location. Sending a separate
    success report to pytest-xdist for every string costs more than scanning
    all the catalogs."""
    try:
        yield
    except AssertionError:
        with case.subTest(**location):
            raise


def catalog(language: str) -> dict[str, str]:
    """Every key's format: Localizable.strings plus the format keys of the
    plural entries in Localizable.stringsdict."""
    path = RESOURCES / f"{language}.lproj" / "Localizable.strings"
    strings = {m.group(1): m.group(2) for line in path.read_text().splitlines() if (m := STRING_LINE.match(line))}
    with open(RESOURCES / f"{language}.lproj" / "Localizable.stringsdict", "rb") as handle:
        plurals = plistlib.load(handle)
    return {**strings, **{key: entry["NSStringLocalizedFormatKey"] for key, entry in plurals.items()}}


def placeholder_types(template: str) -> tuple[str, ...]:
    positional: dict[int, str] = {}
    sequential: list[str] = []
    for match in PLACEHOLDER.finditer(template.replace("%%", "")):
        kind = "str" if match.group(2) == "@" else "int"
        if match.group(1):
            position = int(match.group(1))
            if positional.get(position, kind) != kind:
                raise AssertionError(f"position {position} is used as both int and str: {template}")
            positional[position] = kind
        else:
            sequential.append(kind)
    if positional and sequential:
        raise AssertionError(f"mixes positional and sequential placeholders: {template}")
    if positional:
        if sorted(positional) != list(range(1, len(positional) + 1)):
            raise AssertionError(f"positional placeholders skip a position: {template}")
        return tuple(positional[i] for i in sorted(positional))
    return tuple(sequential)


def render_english(key: str, args: list[object]) -> str:
    """Render a catalog key in English the way Foundation would: plural
    variables take "one" for exactly 1 and "other" otherwise."""
    strings = catalog("en")
    with open(RESOURCES / "en.lproj" / "Localizable.stringsdict", "rb") as handle:
        entry = plistlib.load(handle).get(key, {})
    sequential = iter(range(len(args)))

    def substitute(match: re.Match[str]) -> str:
        index = int(match.group(1)) - 1 if match.group(1) else next(sequential)
        value = args[index]
        if match.group(2).startswith("#@"):
            forms = entry[match.group(2)[2:-1]]
            return forms["one" if value == 1 else "other"].replace("%lld", str(value))
        return str(value)

    return PLACEHOLDER.sub(substitute, strings[key])


def fixture_events() -> list[dict[str, object]]:
    return json.loads(summary_payloads.FIXTURE_PATH.read_text())


def event_key(event: dict[str, object]) -> tuple[str | None, list[object]]:
    if event["type"] == "log":
        return event.get("message_key"), event.get("message_args", [])  # type: ignore[return-value]
    payload = event["payload"]
    assert isinstance(payload, dict)
    return payload.get("summary_key"), payload.get("summary_args", [])


def plan_warnings(event: dict[str, object]) -> list[dict[str, object]]:
    """A flash plan's warnings, each a summary the app translates like the result's own."""
    payload = event.get("payload")
    warnings = payload.get("warnings") if isinstance(payload, dict) else None
    return [warning for warning in warnings if isinstance(warning, dict)] if isinstance(warnings, list) else []


class SummaryTests(unittest.TestCase):
    def test_fields_carry_text_key_and_args(self) -> None:
        summary = Summary("hfs_volumes_found", "Found 2 mounted HFS volumes.", (2,))

        self.assertEqual(summary.fields(), {
            "summary": "Found 2 mounted HFS volumes.", "summary_key": "hfs_volumes_found", "summary_args": [2],
        })
        self.assertEqual(summary.message_fields(), {
            "message": "Found 2 mounted HFS volumes.", "message_key": "hfs_volumes_found", "message_args": [2],
        })

    def test_rejects_unregistered_keys_and_mismatched_arguments(self) -> None:
        with self.assertRaisesRegex(ValueError, "unregistered summary key"):
            Summary("not_a_key", "text")
        for args in ((), ("2",), (2, 3), (True,), (2.0,)):
            with self.subTest(args=args):
                with self.assertRaisesRegex(ValueError, "expects"):
                    Summary("hfs_volumes_found", "text", args)

    def test_callbacks_send_keyed_messages_to_the_app_and_text_elsewhere(self) -> None:
        summary = Summary("uninstall_completed", "Uninstall completed.")
        plain: list[str] = []
        keyed: list[Summary] = []

        OperationCallbacks(log=plain.append).message(summary)
        OperationCallbacks(log=plain.append, log_summary=keyed.append).message(summary)
        OperationCallbacks(log=plain.append, log_summary=keyed.append).message("free text")

        self.assertEqual(plain, ["Uninstall completed.", "free text"])
        self.assertEqual(keyed, [summary])

    def test_app_context_emits_keyed_log_events(self) -> None:
        events: list[AppEvent] = []
        context = AppOperationContext("deploy", EventSink(events.append, request_id="r"))

        context.to_operation_callbacks().message(Summary("fsck_plan_generated", "Dry-run plan generated for fsck."))
        context.to_operation_callbacks().message("free text")

        keyed, plain = (event.to_jsonable() for event in events)
        self.assertEqual(keyed["type"], "log")
        self.assertEqual(keyed["message"], "Dry-run plan generated for fsck.")
        self.assertEqual(keyed["message_key"], "fsck_plan_generated")
        self.assertEqual(keyed["message_args"], [])
        self.assertNotIn("message_key", plain)


class SummaryProducerTests(unittest.TestCase):
    """Every branch emits the expected key; the English text is unchanged."""

    EXPECTED = {
        "capabilities": ("helper_capabilities_resolved", [], "Helper capabilities resolved."),
        "discover": ("discovered_devices", [2], "Discovered 2 devices."),
        "validate_install_failed": ("install_validation_failed", [], "Install validation failed."),
        "version_required": ("update_required", [], "Update required."),
        "version_current": ("version_supported", [], "This version of TimeCapsuleSMB is supported."),
        "version_unavailable": ("version_metadata_unavailable", [], "Version metadata is unavailable."),
        "ssh_status_reachable": ("ssh.reachable", [], "SSH is reachable."),
        "ssh_status_acp_only": ("ssh.acp_reachable_ssh_closed", [], "AirPort ACP is reachable, but SSH is closed."),
        "ssh_status_unanswered": ("ssh.acp_reachable_ssh_unanswered", [], "AirPort ACP is reachable, but SSH did not answer."),
        "ssh_status_unreachable": ("ssh.unreachable", [], "AirPort ACP and SSH are not reachable."),
        "reachability_all": ("reachability.all_reachable", [], "SSH reachable; SMB port reachable."),
        "reachability_ssh_only": ("reachability.ssh_only", [], "SSH reachable, SMB port closed."),
        "reachability_smb_only": ("reachability.smb_only", [], "SMB port reachable, SSH closed."),
        "reachability_unreachable": ("reachability.unreachable", [], "Could not reach SSH or SMB."),
        "reachability_auth_failed": ("reachability.auth_failed", [], "SSH authentication failed."),
        "reachability_no_candidates": ("reachability.no_candidates", [], "No saved host candidates were available."),
        "ssh_already_enabled": ("ssh.already_enabled", [], "SSH is already enabled."),
        "ssh_enable_requested": ("ssh.enable_requested", [], "SSH enable requested; not waiting for SSH to open."),
        "ssh_configured": ("ssh.configured", [], "SSH is configured."),
        "ssh_already_disabled": ("ssh.already_disabled", [], "SSH already disabled."),
        "ssh_disable_requested": (
            "ssh.disable_requested", [], "SSH disable requested; not waiting for reboot or verifying SSH stays closed."),
        "ssh_disabled": ("ssh.disabled", [], "SSH disabled (remains closed after reboot)."),
        "deploy_completed": ("deploy_completed", [], "Deployment completed."),
        "deploy_netbsd4_followup": ("activation_completed_followup", [], NETBSD4_ACTIVATION_COMPLETED),
        "activation_already_active": ("activation_already_active", [], "NetBSD 4 payload was already active."),
        "activation_completed": ("activation_completed", [], "NetBSD 4 activation completed."),
        "activation_followup": ("activation_completed_followup", [], NETBSD4_ACTIVATION_COMPLETED),
        "uninstall_unverified": ("uninstall_unverified", [], "Uninstall completed without post-reboot verification."),
        "fsck_volumes": ("hfs_volumes_found", [1], "Found 1 mounted HFS volume."),
        "fsck_plan": ("fsck_plan_generated", [], "Dry-run plan generated for fsck."),
        "fsck_completed": ("fsck_completed", [], "Disk repair completed with fsck."),
        "fsck_failed": ("fsck_failed", [8], "fsck_hfs exited with status 8; the disk may still need repair."),
        "fsck_crashed": ("fsck_crashed", ["SIGBUS", 138], fsck_failure_message(138)),
        "fsck_crashed_usb": ("fsck_crashed_usb", ["SIGBUS", 138], fsck_failure_message(138, builtin=False)),
        "wipe_disk_completed": ("wipe_disk_completed", [], "The disk was wiped and formatted."),
        "doctor_fatal": ("doctor_found_fatal", [], "Doctor found one or more fatal problems."),
        "flash_backup": ("flash_backup_saved", ["/tmp/flash-backup"], "Flash backup saved to /tmp/flash-backup."),
        "flash_apple_stock_match": ("flash.apple_stock_match", [], "The firmware bank checked matches Apple stock firmware."),
        "flash_apple_all_match": ("flash.apple_all_match", [], "Both firmware banks match Apple stock firmware."),
        "flash_apple_check_incomplete": (
            "flash.apple_check_incomplete", [],
            "Some of Apple's firmware for this model could not be downloaded, so this check is incomplete. Try again later."),
        "flash_apple_check_incomplete_key": (
            "flash.apple_check_incomplete_key", [],
            "Some of Apple's firmware for this model could not be decrypted with any known key, so this check is "
            "incomplete. Report it so the key can be added."),
        "flash_apple_check_incomplete_unusable": (
            "flash.apple_check_incomplete_unusable", [],
            "A firmware file to compare with could not be used, so this check is incomplete."),
        "flash_apple_check_secondary_unpublished": (
            "flash.apple_check_secondary_unpublished", [],
            "The secondary (backup) bank matches none of the firmware Apple publishes for this model. It passes its "
            "checksum, so it is not damaged: it may hold firmware Apple no longer lists, such as the firmware the "
            "device shipped with. It can stay as it is."),
        "flash_apple_check_boot_hook": (
            "flash.apple_check_boot_hook", [],
            "Every firmware bank checked is Apple firmware. The one with the boot hook differs from Apple's only in "
            "its boot script."),
        "flash_restore_validated": ("flash.apple_restore_validated", [], "Apple restore firmware validated."),
        "flash_restore_validated_version": (
            "flash.apple_restore_validated_version", ["7.8.1"], "Apple restore firmware validated (version 7.8.1)."),
        "flash_restore_validated_product": (
            "flash.apple_restore_validated_product", ["119"], "Apple restore firmware validated (product 119)."),
        "flash_restore_validated_version_product": (
            "flash.apple_restore_validated_version_product", ["7.8.1", "119"],
            "Apple restore firmware validated (version 7.8.1, product 119)."),
        "flash_plan_satisfied": ("flash_plan_already_satisfied", [], "Flash plan is already satisfied; no write is needed."),
        "flash_patch_update_validated": (
            "flash_patch_update_validated", ["7.8.1"],
            "Flash patch write validated: the primary bank now holds Apple firmware 7.8.1 with the boot hook; manual "
            "power cycle required."),
        "flash_patch_update_plan": (
            "flash.patch_update_plan", ["7.8.1"],
            "Patch will replace the firmware in the primary bank with Apple firmware 7.8.1 and add the boot hook. "
            "After the write, unplug the device, wait 10 seconds and plug it back in to start the new firmware."),
        "flash_restore_write_plan": ("flash.restore_write_plan_generated", [], "Flash restore write plan generated."),
        "flash_write_not_needed": ("flash_write_not_needed", [], "Flash write was not needed."),
        "flash_restore_write_rebooted": (
            "flash_restore_write_validated_rebooted", [], "Flash restore write validated; device rebooted."),
        "flash_restore_write_reboot_requested": (
            "flash_restore_write_validated_reboot_requested", [], "Flash restore write validated; reboot requested."),
        "flash_restore_write_manual_reboot": (
            "flash_restore_write_validated_manual_reboot", [], "Flash restore write validated; manual reboot required."),
        "flash_restore_secondary_write_plan": (
            "flash.restore_secondary_write_plan_generated", [],
            "Restore will rewrite the invalid secondary (backup) firmware bank with Apple firmware; "
            "the primary bank is not changed."),
        "flash_restore_secondary_write_validated": (
            "flash_restore_secondary_write_validated", [],
            "Secondary (backup) firmware bank restored and verified."),
        "flash_write_completed": ("flash_write_completed", [], "Flash write completed."),
        "flash_restore_write_validated_running": (
            "flash_restore_write_validated_running", [],
            "Flash restore write validated; the device already runs Apple's boot script."),
        "flash_patch_write_plan_running": (
            "flash.patch_write_plan_running", [],
            "Patch will put the boot hook back in the primary bank. The device still runs it, so no power cycle is "
            "needed after the write."),
        "flash_restore_write_plan_running": (
            "flash.restore_write_plan_running", [],
            "Restore will put Apple's firmware back in the primary bank. The device still runs Apple's boot script, "
            "so no restart is needed after the write."),
    }

    def test_each_branch_emits_its_key_arguments_and_unchanged_english(self) -> None:
        events = {row["name"]: row["event"] for row in summary_payloads.build()}
        for name, (key, args, text) in self.EXPECTED.items():
            with self.subTest(name=name):
                event = events[name]
                self.assertEqual(event_key(event), (key, args))
                self.assertEqual(event["message"] if event["type"] == "log" else event["payload"]["summary"], text)

    def test_english_count_is_singular_only_for_exactly_one(self) -> None:
        from timecapsulesmb.core.summaries import english_count

        self.assertEqual(english_count(0, "device", "devices"), "0 devices")
        self.assertEqual(english_count(1, "device", "devices"), "1 device")
        self.assertEqual(english_count(2, "device", "devices"), "2 devices")
        self.assertEqual(english_count(11, "device", "devices"), "11 devices")
        self.assertEqual(english_count(21, "device", "devices"), "21 devices")

    def test_count_summaries_use_english_plurals_at_every_count(self) -> None:
        from timecapsulesmb.app import contracts

        def discovered(count: int) -> str:
            return contracts.discover_payload({"devices": [{"name": f"tc{i}"} for i in range(count)]})["summary"]

        def volumes(count: int) -> str:
            return contracts.fsck_volume_list_payload({"targets": [{"device": "/dev/dk2"}] * count})["summary"]

        self.assertEqual(discovered(0), "Discovered 0 devices.")
        self.assertEqual(discovered(1), "Discovered 1 device.")
        self.assertEqual(discovered(2), "Discovered 2 devices.")
        self.assertEqual(volumes(0), "Found 0 mounted HFS volumes.")
        self.assertEqual(volumes(1), "Found 1 mounted HFS volume.")
        self.assertEqual(volumes(2), "Found 2 mounted HFS volumes.")

    def test_discover_summary_counts_what_nearby_devices_shows(self) -> None:
        from timecapsulesmb.app import contracts

        capsule = {"name": "Capsule", "supported_model": True}
        unknown = {"name": "Unknown", "supported_model": None}
        express = {"name": "Express", "supported_model": False}

        mixed = contracts.discover_payload({"devices": [capsule, express, unknown]})
        self.assertEqual(mixed["summary"], "Discovered 2 devices.")
        self.assertEqual(mixed["summary_args"], [2])
        # Add Device and telemetry still get all of them.
        self.assertEqual(mixed["counts"]["devices"], 3)
        self.assertEqual(mixed["devices"], [capsule, express, unknown])

        alone = contracts.discover_payload({"devices": [express]})
        self.assertEqual(alone["summary"], "Discovered 0 devices.")
        self.assertEqual(alone["counts"]["devices"], 1)

    def test_check_apple_names_a_version_only_when_every_bank_holds_it(self) -> None:
        def summary(versions: list[str | None]) -> tuple[str, list[object]]:
            matches = [{"bank": bank, "content": "apple", "match": {"matched": True, "template_version": version}}
                       for bank, version in zip(["primary", "secondary"], versions)]
            plan = summary_payloads._flash_plan("check_apple", apple_match=matches[0]["match"], apple_matches=matches)
            return plan["summary_key"], plan["summary_args"]

        self.assertEqual(summary(["7.8.1", "7.8.1"]), ("flash.apple_all_match_version", ["7.8.1"]))
        self.assertEqual(summary(["7.8.1", "7.6.1"]), ("flash.apple_all_match", []))
        self.assertEqual(summary(["7.8.1", None]), ("flash.apple_all_match", []))

    def test_unknown_flash_modes_keep_english_without_a_key(self) -> None:
        from timecapsulesmb.app import contracts

        plan = contracts.flash_plan_payload({"flash_plan": {"mode": "mystery"}})
        write = contracts.flash_write_payload({"write_outcome": {"status": "validated", "mode": "mystery"}})

        self.assertEqual(plan["summary"], "Flash mystery plan generated.")
        self.assertNotIn("summary_key", plan)
        self.assertEqual(write["summary"], "Flash mystery write validated.")
        self.assertNotIn("summary_key", write)

    def test_failed_fsck_without_an_exit_status_shows_its_error_unkeyed(self) -> None:
        from timecapsulesmb.app import contracts

        for returncode in (None, True, "8"):
            with self.subTest(returncode=returncode):
                payload = contracts.fsck_result_payload(
                    device="/dev/dk2", mountpoint="/Volumes/dk2", returncode=returncode, error="fsck_hfs failed")  # type: ignore[arg-type]
                self.assertEqual(payload["summary"], "fsck_hfs failed")
                self.assertEqual(payload["error"], "fsck_hfs failed")
                self.assertNotIn("summary_key", payload)
        keyed = contracts.fsck_result_payload(device="/dev/dk2", mountpoint="/Volumes/dk2", returncode=0, error="exit 0")
        self.assertEqual((keyed["summary_key"], keyed["summary_args"]), ("fsck_failed", [0]))

    def test_a_fsck_result_names_a_crash_by_the_disk_its_volume_is_on(self) -> None:
        # A crash's way out depends on the disk: an internal one comes out and
        # connects through an adapter, a USB one connects as it is. Any other
        # failure, or none, keeps its own sentence.
        from timecapsulesmb.app import contracts

        def payload(returncode, *, builtin=True):
            return contracts.fsck_result_payload(
                device="/dev/dk2", mountpoint="/Volumes/dk2", returncode=returncode,
                error=fsck_failure_message(returncode, builtin=builtin), builtin=builtin)

        for builtin, key in ((True, "fsck_crashed"), (False, "fsck_crashed_usb")):
            with self.subTest(builtin=builtin):
                crashed = payload(138, builtin=builtin)
                self.assertEqual((crashed["summary_key"], crashed["summary_args"]), (key, ["SIGBUS", 138]))
                self.assertEqual(crashed["summary"], crashed["error"])
                self.assertEqual("SATA-to-USB adapter" in crashed["summary"], builtin)
        failed = payload(8)
        self.assertEqual((failed["summary_key"], failed["summary_args"]), ("fsck_failed", [8]))
        # A signal that ended fsck_hfs without a crash is a plain failure.
        for status in (137, 143):
            ended = payload(status)
            self.assertEqual((ended["summary_key"], ended["summary_args"]), ("fsck_failed", [status]))
        completed = contracts.fsck_result_payload(device="/dev/dk2", mountpoint="/Volumes/dk2", returncode=0)
        self.assertEqual(completed["summary_key"], "fsck_completed")

    def test_flash_backup_requires_its_backup_directory(self) -> None:
        from timecapsulesmb.app import contracts

        for raw in ({}, {"backup_dir": None}, {"backup_dir": ""}, {"backup_dir": 7}):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ValueError, "backup directory"):
                    contracts.flash_backup_payload(raw)

    def test_ssh_status_summary_follows_port_state(self) -> None:
        # Only a refusal says that SSH is off; the dashboard offers to turn it
        # on by that flag.
        for acp, ssh_error, key, likely_off in (
            (True, None, "ssh.reachable", False),
            (False, None, "ssh.reachable", False),
            (True, "[Errno 61] Connection refused", "ssh.acp_reachable_ssh_closed", True),
            (True, "timed out", "ssh.acp_reachable_ssh_unanswered", False),
            (True, "[Errno 1] Operation not permitted", "ssh.acp_reachable_ssh_unanswered", False),
            (False, "[Errno 61] Connection refused", "ssh.unreachable", False),
            (False, "timed out", "ssh.unreachable", False),
        ):
            with self.subTest(acp=acp, ssh_error=ssh_error):
                status = SetSshStatusResult(
                    host="10.0.0.2", acp_port_reachable=acp, ssh_port_reachable=ssh_error is None, ssh_port_error=ssh_error)
                self.assertEqual(status.summary.key, key)
                self.assertIs(status.ssh_disabled_likely, likely_off)
                self.assertIs(set_ssh_payload(status)["ssh_disabled_likely"], likely_off)

    def test_disable_paths_emit_their_keys(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        open_ssh = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=True)
        closed_ssh = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False)
        # The restart guard has its own tests (tests/test_wipe_disk.py).
        with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as disable, \
                mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes"):
            noop = disable_set_ssh(connection, no_wait=False, initial=closed_ssh)
            with FakeAcpDevice().patched():
                requested = disable_set_ssh(connection, no_wait=True, initial=open_ssh)
            with FakeAcpDevice(ssh_up_after_boot=None).patched():
                verified = disable_set_ssh(connection, no_wait=False, initial=open_ssh)

        self.assertEqual(noop.summary, Summary("ssh.already_disabled", "SSH already disabled."))
        self.assertEqual(requested.summary.key, "ssh.disable_requested")
        self.assertEqual(verified.summary, Summary("ssh.disabled", "SSH disabled (remains closed after reboot)."))
        self.assertEqual(disable.call_count, 2)


class SummaryCatalogTests(unittest.TestCase):
    def test_every_key_is_translated_with_matching_placeholders(self) -> None:
        for language in LANGUAGES:
            strings = catalog(language)
            for key, types in SUMMARY_KEYS.items():
                with self.subTest(language=language, key=key):
                    template = strings.get(f"backend.summary.{key}")
                    self.assertIsNotNone(template, "missing translation")
                    self.assertEqual(placeholder_types(template or ""), types, template)

    def test_catalogs_hold_no_summary_keys_the_helper_never_sends(self) -> None:
        # The app resolves backend.summary.* only through keys the helper
        # sends, so any other such entry is dead text left for translators.
        for language in LANGUAGES:
            with self.subTest(language=language):
                keys = {key.removeprefix("backend.summary.") for key in catalog(language) if key.startswith("backend.summary.")}
                self.assertEqual(keys - set(SUMMARY_KEYS), set())

    def test_count_sentences_are_plural_entries(self) -> None:
        # Every integer summary argument is a count, except fsck_hfs's exit status.
        not_counts = {"fsck_failed", "fsck_crashed", "fsck_crashed_usb"}
        with open(RESOURCES / "en.lproj" / "Localizable.stringsdict", "rb") as handle:
            plural_keys = {key.removeprefix("backend.summary.") for key in plistlib.load(handle)}
        counting = {key for key, types in SUMMARY_KEYS.items() if "int" in types} - not_counts
        self.assertEqual(counting - plural_keys, set())
        self.assertEqual(not_counts & plural_keys, set())

    def test_placeholder_parser_accepts_reordered_and_plural_forms(self) -> None:
        self.assertEqual(placeholder_types("%2$@ then %1$lld"), ("int", "str"))
        self.assertEqual(placeholder_types("%1$lld of %2$lld, %1$#@verb@"), ("int", "int"))
        self.assertEqual(placeholder_types("%#@devices@ in %@"), ("int", "str"))
        self.assertEqual(placeholder_types("100%% of %d"), ("int",))
        for template in ("%1$@ and %d", "%2$@ skips a position", "%1$lld then %1$@"):
            with self.subTest(template=template):
                with self.assertRaises(AssertionError):
                    placeholder_types(template)


class SummaryFixtureTests(unittest.TestCase):
    def test_fixture_matches_the_payload_builders(self) -> None:
        self.assertEqual(summary_payloads.FIXTURE_PATH.read_text(), summary_payloads.render())

    def test_fixture_covers_every_registered_key(self) -> None:
        keys = {event_key(row["event"])[0] for row in fixture_events()}
        keys |= {warning["summary_key"] for row in fixture_events() for warning in plan_warnings(row["event"])}
        self.assertEqual(set(SUMMARY_KEYS) - keys, set())

    def test_plan_warnings_carry_their_keys_and_unchanged_english(self) -> None:
        events = {row["name"]: row["event"] for row in summary_payloads.build()}
        self.assertEqual([warning["summary_key"] for warning in plan_warnings(events["flash_patch_plan_read_mismatch_warning"])],
                         ["flash.plan_warning.forced_past_read_mismatch"])
        warnings = plan_warnings(events["flash_patch_plan_warnings"])

        self.assertEqual([(warning["summary_key"], warning["summary_args"]) for warning in warnings], [
            ("flash.plan_warning.forced_without_backups", []),
            ("flash.plan_warning.replaces_unrecognized_script", []),
        ])
        for warning in warnings:
            with self.subTest(key=warning["summary_key"]):
                self.assertEqual(render_english(f"backend.summary.{warning['summary_key']}", []), warning["summary"])

    # Summaries whose English catalog wording deliberately differs from the
    # helper's CLI English: the app says what was installed, and reuses its
    # auth error sentence for the reachability auth failure.
    ENGLISH_REWORDED = {"deploy_completed", "reachability.auth_failed"}

    def test_english_catalog_says_what_the_helper_says(self) -> None:
        for row in fixture_events():
            key, args = event_key(row["event"])
            event = row["event"]
            text = event["message"] if event["type"] == "log" else event["payload"]["summary"]  # type: ignore[index]
            with self.subTest(name=row["name"]):
                rendered = render_english(f"backend.summary.{key}", list(args))
                if key in self.ENGLISH_REWORDED:
                    self.assertNotEqual(rendered, text, "no longer reworded; drop it from ENGLISH_REWORDED")
                else:
                    self.assertEqual(rendered, text)


if __name__ == "__main__":
    unittest.main()
