from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from timecapsulesmb.app import contracts
from timecapsulesmb.flash_boot import FollowUp
from timecapsulesmb.flash_record import AfterWrite, WriteRecord, WriteStatus
from timecapsulesmb.flash_workflow import FlashPlan
from timecapsulesmb.services import flash as flash_service
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.telemetry.operation import telemetry_details_from_payload
from tests.flash_fixtures import make_payload

ATTEMPTING = WriteRecord().attempting(stage="write_primary_bank")
VALIDATED = ATTEMPTING.validated()
NOT_NEEDED = WriteRecord().not_needed()


class WriteRecordTransitionTests(unittest.TestCase):
    def test_each_status_says_whether_the_backup_still_describes_the_banks(self) -> None:
        cases = [
            (WriteRecord().cancelled(stage="confirm_write", message="no"), False),
            (NOT_NEEDED, False),
            (WriteRecord().failed(stage="pre_write_validation", message="ACPd refused"), False),
            (ATTEMPTING, True),
            (ATTEMPTING.failed(stage="post_write_validation", message="read-back differs"), True),
            (VALIDATED, True),
        ]
        for record, modified in cases:
            with self.subTest(status=record.status.value, started=record.started):
                self.assertIs(record.may_have_modified, modified)
                self.assertIs(record.to_jsonable()["write_may_have_modified_device"], modified)

    def test_a_failure_keeps_the_stage_it_reached_and_a_validated_write_drops_the_last_one(self) -> None:
        failed = ATTEMPTING.failed(stage="post_write_validation", message="read-back differs")
        self.assertEqual((failed.status, failed.started, failed.stage, failed.message),
                         (WriteStatus.FAILED, True, "post_write_validation", "read-back differs"))
        self.assertEqual((VALIDATED.stage, VALIDATED.message), (None, None))

    def test_only_a_listed_step_is_taken(self) -> None:
        cancelled = WriteRecord().cancelled(stage="confirm_write", message="no")
        failed = WriteRecord().failed(stage="pre_write_validation", message="x")
        illegal = [
            ("validated without attempting", lambda: WriteRecord().validated()),
            ("attempting twice", lambda: ATTEMPTING.attempting(stage="write_primary_bank")),
            ("a step after a cancel", lambda: cancelled.attempting(stage="write_primary_bank")),
            ("a step after a failure", lambda: failed.validated()),
            ("validated twice", lambda: VALIDATED.validated()),
            ("a follow-up before the write ends", lambda: ATTEMPTING.without_reboot(FollowUp.NONE)),
            ("a follow-up after a failure", lambda: failed.reboot_requested(wait=True)),
            ("a follow-up after a cancel", lambda: cancelled.without_reboot(FollowUp.RESTART)),
            ("two follow-ups", lambda: VALIDATED.without_reboot(FollowUp.NONE).reboot_requested(wait=True)),
            ("rebooted without a request", lambda: VALIDATED.rebooted()),
            ("rebooted without waiting", lambda: VALIDATED.reboot_requested(wait=False).rebooted()),
            ("a failed reboot without a request", lambda: NOT_NEEDED.without_reboot(FollowUp.RESTART).reboot_failed()),
            ("saving before any step", lambda: WriteRecord().to_jsonable()),
        ]
        for name, step in illegal:
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    step()

    def test_what_follows_without_a_reboot_is_the_plans_follow_up(self) -> None:
        for follow_up, after in (
            (FollowUp.NONE, AfterWrite.NONE),
            (FollowUp.POWER_CYCLE, AfterWrite.MANUAL_POWER_CYCLE),
            (FollowUp.RESTART, AfterWrite.MANUAL_REBOOT),
        ):
            with self.subTest(follow_up=follow_up.value):
                self.assertIs(VALIDATED.without_reboot(follow_up).after, after)
                # A plan with nothing to write still leaves what the device was waiting for.
                self.assertIs(NOT_NEEDED.without_reboot(follow_up).after, after)

    def test_only_a_validated_write_leaves_the_user_a_step(self) -> None:
        cases = [
            (VALIDATED.without_reboot(FollowUp.POWER_CYCLE), True),
            (VALIDATED.without_reboot(FollowUp.RESTART), True),
            (VALIDATED.without_reboot(FollowUp.NONE), False),
            (VALIDATED.reboot_requested(wait=False), False),
            (VALIDATED.reboot_requested(wait=True).rebooted(), False),
            # Nothing was written: the plan's own summary says what is still pending.
            (NOT_NEEDED.without_reboot(FollowUp.RESTART), False),
            (ATTEMPTING, False),
        ]
        for record, step in cases:
            with self.subTest(record=record):
                self.assertIs(record.manual_step, step)

    def test_the_manifest_keeps_the_keys_earlier_versions_wrote(self) -> None:
        cases = [
            # (record, post_write_action, reboot_requested, rebooted, waited_after_reboot)
            (VALIDATED.without_reboot(FollowUp.NONE), "none", False, False, False),
            (VALIDATED.without_reboot(FollowUp.POWER_CYCLE), "manual_power_cycle", False, False, False),
            (VALIDATED.without_reboot(FollowUp.RESTART), "manual_reboot", False, False, False),
            # Waited for only once the device came back: not while it was still asked for.
            (VALIDATED.reboot_requested(wait=True), "ssh_reboot", True, False, False),
            (VALIDATED.reboot_requested(wait=False), "ssh_reboot", True, False, False),
            (VALIDATED.reboot_requested(wait=True).rebooted(), "ssh_reboot", True, True, True),
            (VALIDATED.reboot_requested(wait=True).reboot_failed(), "ssh_reboot", True, False, False),
        ]
        for record, action, requested, rebooted, waited in cases:
            with self.subTest(after=record.after.value, wait=record.wait):
                saved = record.to_jsonable()
                self.assertEqual(
                    (saved["status"], saved["write_validated"], saved["after_write"], saved["post_write_action"],
                     saved["reboot_requested"], saved["rebooted"], saved["waited_after_reboot"]),
                    ("validated", True, record.after.value, action, requested, rebooted, waited),
                )
        self.assertNotIn("post_write_action", ATTEMPTING.to_jsonable())

    def test_a_saved_record_reads_back_as_itself(self) -> None:
        records = [
            WriteRecord().cancelled(stage="confirm_write", message="no"),
            WriteRecord().failed(stage="pre_write_validation", message="x"),
            ATTEMPTING,
            ATTEMPTING.failed(stage="post_write_validation", message="y"),
            NOT_NEEDED.without_reboot(FollowUp.RESTART),
            VALIDATED.reboot_requested(wait=True),
            VALIDATED.reboot_requested(wait=True).rebooted(),
            VALIDATED.reboot_requested(wait=False).reboot_failed(),
        ]
        for record in records:
            with self.subTest(record=record):
                self.assertEqual(WriteRecord.from_manifest(record.to_jsonable()), record)

    def test_a_manifest_without_a_record_this_version_reads_has_none(self) -> None:
        for value in (None, "attempting", {}, {"status": "unknown"}, {"status": "planned"},
                      {"status": "validated", "after_write": "teleported"}):
            with self.subTest(value=value):
                self.assertIsNone(WriteRecord.from_manifest(value))
        # An earlier version's record keeps its status; it says nothing about what followed.
        earlier = WriteRecord.from_manifest({"status": "failed", "write_may_have_modified_device": True,
                                             "post_write_action": "ssh_reboot", "reboot_requested": True})
        self.assertEqual((earlier.status, earlier.started, earlier.after), (WriteStatus.FAILED, True, None))


class WriteRecordFlowTests(unittest.TestCase):
    """The record as the write and its follow-up save it in the manifest."""

    def setUp(self) -> None:
        self.bundle = SimpleNamespace(manifest={"backup_dir": "/tmp/flash"}, backup_dir=Path("/tmp/flash"))
        patcher = mock.patch("timecapsulesmb.services.flash.save_flash_manifest")
        self.saved = patcher.start()
        self.addCleanup(patcher.stop)
        self.target = SimpleNamespace(connection=SimpleNamespace(host="root@10.0.0.2", password="pw"),
                                      acp_host="10.0.0.2")

    def restore_plan(self) -> FlashPlan:
        return FlashPlan(mode="restore", target_bank=SimpleNamespace(name="primary", device="/dev/rflash0"),
                         payload=make_payload(), apple_match=None, already_satisfied=False,
                         follow_up=FollowUp.RESTART)

    def finish(self, plan: FlashPlan, *, reboot: bool, wait: bool, reboot_error: Exception | None = None) -> dict:
        flash_service.save_write_record(bundle=self.bundle, plan=plan, record=VALIDATED)
        with mock.patch("timecapsulesmb.services.flash.reboot_device", side_effect=reboot_error) as reboot_device:
            try:
                flash_service.finish_validated_write(target=self.target, bundle=self.bundle, plan=plan,
                                                     reboot=reboot, wait=wait, callbacks=mock.Mock())
            finally:
                self.reboot_calls = reboot_device.call_count
        return self.bundle.manifest["write_outcome"]

    def test_a_restart_waited_for_is_recorded_before_and_after_it(self) -> None:
        recorded: list[str] = []
        self.saved.side_effect = lambda **kwargs: recorded.append(kwargs["manifest"]["write_outcome"]["after_write"]
                                                                  if "after_write" in kwargs["manifest"]["write_outcome"]
                                                                  else kwargs["manifest"]["write_outcome"]["status"])
        outcome = self.finish(self.restore_plan(), reboot=True, wait=True)

        self.assertEqual(recorded, ["validated", "reboot_requested", "rebooted"])
        self.assertEqual((outcome["rebooted"], outcome["waited_after_reboot"]), (True, True))

    def test_a_restart_not_waited_for_stays_requested(self) -> None:
        outcome = self.finish(self.restore_plan(), reboot=True, wait=False)

        self.assertEqual((outcome["after_write"], outcome["reboot_requested"], outcome["waited_after_reboot"]),
                         ("reboot_requested", True, False))

    def test_a_failed_restart_is_recorded_as_failed_not_waited_for(self) -> None:
        for wait in (True, False):
            with self.subTest(wait=wait):
                self.bundle.manifest = {"backup_dir": "/tmp/flash"}
                failure = RebootFlowError("ACPd did not take the restart request", code="reboot_not_requested")
                with self.assertRaises(RebootFlowError):
                    self.finish(self.restore_plan(), reboot=True, wait=wait, reboot_error=failure)
                outcome = self.bundle.manifest["write_outcome"]

                self.assertEqual((outcome["after_write"], outcome["rebooted"], outcome["waited_after_reboot"]),
                                 ("reboot_failed", False, False))
                # The write itself still stands: the backup no longer describes the bank.
                self.assertTrue(outcome["write_may_have_modified_device"])

    def test_without_reboot_the_record_says_what_the_user_must_do(self) -> None:
        outcome = self.finish(self.restore_plan(), reboot=False, wait=False)

        self.assertEqual(self.reboot_calls, 0)
        self.assertEqual((outcome["after_write"], outcome["post_write_action"]), ("manual_reboot", "manual_reboot"))

    def test_what_follows_needs_a_record_of_the_write_first(self) -> None:
        with self.assertRaises(ValueError):
            flash_service.record_follow_up_without_reboot(bundle=self.bundle, plan=self.restore_plan())

    def test_the_app_is_sent_the_records_decisions(self) -> None:
        plan = self.restore_plan()
        cases = [
            # (record, write_may_have_modified_device, manual_step_required, summary key)
            (VALIDATED.without_reboot(FollowUp.RESTART), True, True, "flash_restore_write_validated_manual_reboot"),
            (VALIDATED.reboot_requested(wait=True).rebooted(), True, False, "flash_restore_write_validated_rebooted"),
            (VALIDATED.reboot_requested(wait=False), True, False, "flash_restore_write_validated_reboot_requested"),
            (NOT_NEEDED.without_reboot(FollowUp.RESTART), False, False, "flash_write_not_needed"),
            (ATTEMPTING, True, False, "flash_write_completed"),
        ]
        for record, stale, step, key in cases:
            with self.subTest(key=key):
                flash_service.save_write_record(bundle=self.bundle, plan=plan, record=record)
                payload = contracts.flash_write_payload(self.bundle.manifest)

                self.assertEqual(
                    (payload["write_may_have_modified_device"], payload["manual_step_required"],
                     payload["summary_key"], payload["write_status"]),
                    (stale, step, key, record.status.value),
                )
                details = telemetry_details_from_payload("flash", {}, payload)
                self.assertEqual(details.get("after_write"), None if record.after is None else record.after.value)
                self.assertEqual(details["target_bank"], "primary")

    def test_telemetry_names_the_bank_each_write_wrote(self) -> None:
        secondary = SimpleNamespace(image_sha256="0" * 64)
        for plan, bank in (
            (self.restore_plan(), "primary"),
            (replace(self.restore_plan(), secondary_refresh=secondary, follow_up=FollowUp.NONE), "secondary"),
        ):
            with self.subTest(bank=bank):
                # A plan payload from another bank must not decide it: only the record does.
                self.bundle.manifest = {"backup_dir": "/tmp/flash", "flash_plan": {"target_bank": "elsewhere"}}
                flash_service.save_write_record(bundle=self.bundle, plan=plan, record=VALIDATED.without_reboot(FollowUp.NONE))
                details = telemetry_details_from_payload("flash", {}, contracts.flash_write_payload(self.bundle.manifest))

                self.assertEqual(details["target_bank"], bank)


if __name__ == "__main__":
    unittest.main()
