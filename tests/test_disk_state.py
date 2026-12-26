"""The internal disk's state machine (device.disk_state): every state it can
end in, and the one read it may ask for on the way."""
from __future__ import annotations

import itertools
import typing
import unittest
from unittest import mock

from tests import disk_lists
from timecapsulesmb.device.disk_state import (
    DISK_OUTCOMES,
    DiskEvidence,
    DiskFailing,
    DiskHold,
    DiskReason,
    DiskState,
    VolumeState,
    best_volume,
    internal_disk_step,
    settle_internal_disk_conn,
    volume_after_test,
)
from timecapsulesmb.device.storage import MaStDiskSnapshot, MaStVolume, PayloadCandidateCheck, VolumeMountResult
from timecapsulesmb.device.wipe import GptVerdict
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.ssh import SshConnection

CONNECTION = SshConnection("root@10.0.0.2", "pw", "")
DK2, DK5 = "/Volumes/dk2", "/Volumes/dk5"
INTERNALS = {
    "none": None,
    "volume": disk_lists.INTERNAL,
    "no volume": disk_lists.INTERNAL_BLANK,
    "failed": disk_lists.INTERNAL_FAILED,
    "wrong size": disk_lists.INTERNAL_WRONG_SIZE,
    "lost": disk_lists.INTERNAL_LOST,
    "lost, its volume listed": dict(disk_lists.INTERNAL, softDisconnected=True),
}


def disks(*listed) -> tuple[MaStDiskSnapshot, ...]:
    found = disk_lists.read_of(*listed).disks
    assert found is not None
    return found


def reason(evidence: DiskEvidence) -> str | None:
    """The state's reason, or the read still open."""
    step = internal_disk_step(evidence)
    return step.reason if isinstance(step, DiskState) else step


class DiskStateTests(unittest.TestCase):
    def test_each_state_and_what_it_calls_for(self) -> None:
        listed = {name: disks(*((entry,) if entry else ())) for name, entry in INTERNALS.items()}
        cases: tuple[tuple[str, str, DiskEvidence], ...] = (
            ("usable", "use", DiskEvidence(listed["volume"], volumes={DK2: "usable"})),
            ("not_listed", "restart", DiskEvidence(listed["none"], model="has_one")),
            ("not_mounted", "restart", DiskEvidence(listed["volume"], volumes={DK2: "not_mounted"})),
            ("not_held", "restart", DiskEvidence(listed["volume"], volumes={DK2: "not_held"})),
            ("not_writable", "restart", DiskEvidence(listed["volume"], volumes={DK2: "not_writable"})),
            ("full", "full", DiskEvidence(listed["volume"], volumes={DK2: "full"})),
            ("read_only", "repair", DiskEvidence(listed["volume"], volumes={DK2: "read_only"})),
            ("volume_not_listed", "restart", DiskEvidence(listed["no volume"], table=GptVerdict("apple_hfs"))),
            ("table_unreadable", "restart", DiskEvidence(listed["no volume"], table=GptVerdict("unreadable"))),
            ("size_misreported", "restart", DiskEvidence(listed["wrong size"])),
            ("soft_disconnected", "restart", DiskEvidence(listed["lost"])),
            ("soft_disconnected", "restart",
             DiskEvidence(listed["lost, its volume listed"], volumes={DK2: "not_mounted"})),
            ("blank", "format", DiskEvidence(listed["no volume"], table=GptVerdict("blank"))),
            ("foreign", "format", DiskEvidence(listed["no volume"], table=GptVerdict("foreign", ("apfs",)))),
            ("bogus_map", "format", DiskEvidence(listed["no volume"], table=GptVerdict("bogus_map"))),
            ("seagate_failed", "replace", DiskEvidence(listed["failed"])),
        )
        for expected, outcome, evidence in cases:
            with self.subTest(expected):
                state = internal_disk_step(evidence)
                assert isinstance(state, DiskState)
                self.assertEqual((state.reason, state.outcome, state.usable), (expected, outcome, outcome == "use"))
                self.assertEqual(state.disk, evidence.disks[0] if evidence.disks else None)
                self.assertEqual(state.verdict, evidence.table)
        self.assertEqual({expected for expected, *_ in cases}, set(typing.get_args(DiskReason)))
        self.assertEqual(set(DISK_OUTCOMES), set(typing.get_args(DiskReason)))

    def test_a_hold_and_a_failing_disk_change_what_helps(self) -> None:
        holds, causes = (None, *typing.get_args(DiskHold)), (None, *typing.get_args(DiskFailing))
        for reason_, hold, failing in itertools.product(DISK_OUTCOMES, holds, causes):
            state = DiskState(reason_, hold=hold, failing=failing)
            with self.subTest(reason_, hold=hold, failing=failing):
                self.assertEqual(state.usable, reason_ == "usable")
                # Nothing takes Samba off a disk that works, but a new install
                # goes on it, or moves back to it, only without either.
                self.assertEqual(state.trusted, (reason_, hold, failing) == ("usable", None, None))
                if reason_ == "usable":
                    self.assertEqual(state.outcome, "use")
                elif reason_ == "seagate_failed":
                    # It gives no files back to copy off, and MaSt's list
                    # alone shows it, whatever the device is doing.
                    self.assertEqual(state.outcome, "replace")
                elif hold:
                    self.assertEqual(state.outcome, "wait")
                elif failing:
                    self.assertEqual(state.outcome, "failing")
                else:
                    self.assertIn(state.outcome, ("restart", "full", "repair", "format"))

    def test_what_says_that_the_internal_disk_is_failing(self) -> None:
        smart_usb = dict(disk_lists.USB, smartStatus="failing")
        for name, listed, errors, expected in (
            ("nothing", (disk_lists.INTERNAL,), False, None),
            ("its SMART check", (disk_lists.INTERNAL_SMART,), False, "smart"),
            ("the kernel's errors", (disk_lists.INTERNAL,), True, "errors"),
            # The drive's own word outranks the kernel's.
            ("both", (disk_lists.INTERNAL_SMART,), True, "smart"),
            ("a USB disk's SMART check", (disk_lists.INTERNAL, smart_usb), False, None),
        ):
            for volume in ("usable", "read_only"):
                with self.subTest(name, volume=volume):
                    state = internal_disk_step(DiskEvidence(disks(*listed), volumes={DK2: volume}, errors=errors))
                    assert isinstance(state, DiskState)
                    self.assertEqual((state.reason, state.failing), (volume, expected))

    def test_every_open_read_ends_in_a_state(self) -> None:
        reads = {
            "model": [{"model": model} for model in ("has_one", "has_none", "unsaid")],
            "volumes": [{"volumes": {DK2: volume}} for volume in typing.get_args(VolumeState)],
            "table": [{"table": GptVerdict(kind)} for kind in ("apple_hfs", "blank", "foreign", "bogus_map", "unreadable")],
        }
        usbs = ((), (disk_lists.USB,), (disk_lists.USB_BLANK,), (disk_lists.USB, disk_lists.USB2))
        opened = set()
        for (name, internal), usb, first in itertools.product(INTERNALS.items(), usbs, (True, False)):
            own = (internal,) if internal else ()
            listed = disks(*((*own, *usb) if first else (*usb, *own)))
            step = internal_disk_step(DiskEvidence(listed))
            with self.subTest(internal=name, usb=len(usb), internal_first=first):
                if isinstance(step, DiskState):
                    continue
                assert step is not None
                opened.add(step)
                for answer in reads[step]:
                    after = internal_disk_step(DiskEvidence(listed, **answer))
                    if answer in ({"model": "has_none"}, {"model": "unsaid"}):
                        self.assertIsNone(after)
                    else:
                        self.assertIsInstance(after, DiskState)
        self.assertEqual(opened, set(reads))

    def test_a_usb_disk_never_changes_the_internal_disks_state(self) -> None:
        # Not its volumes, and not its table, model or size.
        for name, internal in INTERNALS.items():
            own = (internal,) if internal else ()
            for evidence in ({"model": "has_one"}, {"model": "has_one", "volumes": {DK2: "not_mounted"}},
                             {"model": "has_one", "table": GptVerdict("blank")}):
                alone = reason(DiskEvidence(disks(*own), **evidence))
                beside = {**evidence, "volumes": {**evidence.get("volumes", {}), DK5: "usable"}}
                with self.subTest(internal=name, evidence=sorted(evidence)):
                    self.assertEqual(reason(DiskEvidence(disks(disk_lists.USB, *own), **beside)), alone)

    def test_a_volume_that_works_outranks_what_the_list_says(self) -> None:
        # diskd can call a disk lost that still serves: the volume is the proof.
        lost = disks(INTERNALS["lost, its volume listed"])
        self.assertEqual(reason(DiskEvidence(lost, volumes={DK2: "usable"})), "usable")
        self.assertEqual(reason(DiskEvidence(lost, volumes={DK2: "not_writable"})), "soft_disconnected")

    def test_volumes_nobody_looked_at_leave_the_read_open(self) -> None:
        for volumes in (None, {}, {DK5: "usable"}):
            with self.subTest(volumes=volumes):
                self.assertEqual(reason(DiskEvidence(disks(disk_lists.INTERNAL), volumes=volumes)), "volumes")

    def test_no_list_says_nothing_about_any_disk(self) -> None:
        self.assertIsNone(internal_disk_step(DiskEvidence(None, model="has_one", table=GptVerdict("blank"))))

    def test_an_hfs_partition_without_a_uuid_is_no_volume(self) -> None:
        # Nothing can claim or share it: MaSt's reader makes no volume of it.
        unnamed = dict(disk_lists.INTERNAL, partitions=[{"deviceName": "dk2", "name": "Data", "format": "hfs"}])
        self.assertEqual(reason(DiskEvidence(disks(unnamed))), "table")

    def test_a_usb_disk_is_never_a_failed_seagate_or_the_wrong_size(self) -> None:
        for size in (1000, 3950):
            usb = disk_lists.listed_disk("sd1", False, None, "", size=size)
            with self.subTest(size=size):
                self.assertEqual(reason(DiskEvidence(disks(usb), model="has_one")), "not_listed")

    def test_several_volumes_are_judged_by_the_one_that_got_furthest(self) -> None:
        for states, best in (
            (("not_mounted", "not_held"), "not_held"),
            (("not_held", "read_only", "not_writable", "not_mounted"), "not_writable"),
            (("not_mounted", "not_held", "read_only"), "read_only"),
            (("not_mounted", "usable"), "usable"),
            ((), "not_mounted"),
        ):
            with self.subTest(best=best):
                self.assertEqual(best_volume(states), best)

    def test_what_installs_claim_and_write_test_found(self) -> None:
        volume = MaStVolume("wd0", "dk2", DK2, "Data", disk_lists.UUIDS["dk2"], True, "hfs")
        for mount, error, state in (
            (VolumeMountResult(True), None, "usable"),
            (VolumeMountResult(True), "mkdir: /Volumes/dk2/.x: Read-only file system", "read_only"),
            (VolumeMountResult(True), "mkdir: /Volumes/dk2/.x: No space left on device", "full"),
            (VolumeMountResult(True), "", "not_writable"),
            (VolumeMountResult(False, "use_volume_rcs=22 mounted=yes use_volume_errors=-6728"), None, "not_held"),
            (VolumeMountResult(False, "use_volume_rcs=22 mounted=no use_volume_errors=-6727"), None, "not_mounted"),
        ):
            with self.subTest(state, error=error):
                check = PayloadCandidateCheck(volume, mount, error is None if mount else None, error or "")
                self.assertEqual(volume_after_test(check), state)


class SettleTests(unittest.TestCase):
    """The driver: it does the read the evidence leaves open, and only that."""

    def settle(self, evidence: DiskEvidence, *, model="AirPortTimeCapsule8,119", syap=None, gpt="blank"):
        with mock.patch("timecapsulesmb.device.disk_state.probe_remote_airport_identity_conn",
                        side_effect=model if isinstance(model, Exception) else None,
                        return_value=mock.Mock(model=model, syap=syap)) as self.model, \
                mock.patch("timecapsulesmb.device.disk_state.read_gpt_verdict_conn",
                           return_value=GptVerdict(gpt)) as self.table:
            state = settle_internal_disk_conn(CONNECTION, evidence)
        return state and state.reason

    def test_it_reads_the_model_only_when_no_internal_disk_is_listed(self) -> None:
        usb = DiskEvidence(disks(disk_lists.USB))
        for model, syap, expected in (
            ("AirPortTimeCapsule8,119", None, "not_listed"),
            (None, "119", "not_listed"),
            ("AirPort7,120", None, None),
            # No answer to go on, or none at all: no fault is named.
            (None, None, None),
            (TransportError("closed"), None, None),
        ):
            with self.subTest(model=model, syap=syap):
                self.assertEqual(self.settle(usb, model=model, syap=syap), expected)
                self.model.assert_called_once()
                self.table.assert_not_called()
        self.assertEqual(self.settle(DiskEvidence(disks(disk_lists.USB), model="has_one")), "not_listed")
        self.model.assert_not_called()

    def test_it_reads_the_table_only_of_an_internal_disk_without_a_volume(self) -> None:
        listed = disks(disk_lists.USB, disk_lists.INTERNAL_BLANK)
        for gpt, expected in (("blank", "blank"), ("apple_hfs", "volume_not_listed"), ("unreadable", "table_unreadable")):
            with self.subTest(gpt):
                self.assertEqual(self.settle(DiskEvidence(listed), gpt=gpt), expected)
                self.table.assert_called_once_with(CONNECTION, "wd0")
                self.model.assert_not_called()

    def test_it_reads_nothing_where_the_answer_is_there_or_is_the_callers(self) -> None:
        for name, evidence, expected in (
            ("failed", DiskEvidence(disks(disk_lists.INTERNAL_FAILED)), "seagate_failed"),
            ("a volume looked at", DiskEvidence(disks(disk_lists.INTERNAL), volumes={DK2: "not_mounted"}), "not_mounted"),
            ("volumes not looked at", DiskEvidence(disks(disk_lists.INTERNAL)), None),
            ("no list", DiskEvidence(None), None),
        ):
            with self.subTest(name):
                self.assertEqual(self.settle(evidence), expected)
                self.model.assert_not_called()
                self.table.assert_not_called()


if __name__ == "__main__":
    unittest.main()
