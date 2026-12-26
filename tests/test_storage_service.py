from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from tests.disk_lists import INTERNAL, INTERNAL_BLANK, INTERNAL_SMART, USB, list_of, listed_disk, mast_text, read_of, read_text
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.storage import MaStVolume, VolumeClaims
from timecapsulesmb.device.wipe import GptVerdict
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.payload_disk import internal_disk_out_key
from timecapsulesmb.services.storage import (
    MountedVolumes,
    mount_mast_volumes_with_diagnostics,
    wait_for_mast_volumes_with_diagnostics,
)
from timecapsulesmb.transport.errors import SshCannotForkError
from timecapsulesmb.transport.ssh import SshConnection


class RecordingMaStCallbacks:
    def __init__(self) -> None:
        self.stages: list[str] = []
        self.debug_fields: dict[str, object] = {}

    def set_stage(self, stage: str) -> None:
        self.stages.append(stage)

    def add_debug_fields(self, **fields: object) -> None:
        self.debug_fields.update(fields)

    def callbacks(self) -> OperationCallbacks:
        return OperationCallbacks(
            set_stage=self.set_stage,
            add_debug_fields=self.add_debug_fields,
        )


class MaStStorageServiceTests(unittest.TestCase):
    def make_connection(self) -> SshConnection:
        return SshConnection("root@10.0.0.2", "pw", "-o foo")

    def make_volume(self, partition_device: str = "dk2") -> MaStVolume:
        return MaStVolume(
            "wd0",
            partition_device,
            f"/Volumes/{partition_device}",
            "Data",
            "12345678-1234-1234-1234-123456789012",
            True,
            "hfs",
        )

    def patch_volumes(self, read: object, mounted: object):
        """The device's one MaSt read, and what mounted of it."""
        reads = mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=read)
        mounts = mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn", return_value=mounted)
        return reads, mounts

    def test_mount_mast_volumes_reads_mounts_and_records_mounted_candidates(self) -> None:
        recorder = RecordingMaStCallbacks()
        connection = self.make_connection()
        read = read_of(INTERNAL)
        mounted_volume = self.make_volume("dk3")
        claims = VolumeClaims()
        reads, mounts = self.patch_volumes(read, (mounted_volume,))

        with reads as read_mock, mounts as mount_mock:
            result = mount_mast_volumes_with_diagnostics(
                connection,
                callbacks=recorder.callbacks(),
                wait_seconds=12,
                claims=claims,
                mount_stage="mount_hfs_volumes",
            )

        self.assertEqual(result, MountedVolumes((mounted_volume,), unmounted=read.volumes))
        read_mock.assert_called_once_with(connection)
        mount_mock.assert_called_once_with(connection, read.volumes, wait_seconds=12, claims=claims)
        self.assertEqual(recorder.stages, ["read_mast", "mount_hfs_volumes"])
        self.assertEqual(recorder.debug_fields["mast_volume_count"], 1)
        self.assertEqual(recorder.debug_fields["mast_candidates"][0]["part"], "dk2")
        self.assertEqual(recorder.debug_fields["mast_mounted_volume_count"], 1)
        self.assertEqual(recorder.debug_fields["mast_mounted_candidates"][0]["part"], "dk3")

    def test_a_device_that_gives_no_list_mounts_nothing(self) -> None:
        recorder = RecordingMaStCallbacks()
        reads, mounts = self.patch_volumes(read_text("### get 'MaSt' failed: -6727"), ())
        with reads, mounts as mount_mock, self.assertRaises(DeviceError) as refused:
            mount_mast_volumes_with_diagnostics(
                self.make_connection(), callbacks=recorder.callbacks(), wait_seconds=1, claims=VolumeClaims())
        self.assertEqual(refused.exception.code, ErrorCode.DISKS_UNREADABLE)
        mount_mock.assert_not_called()
        self.assertEqual(recorder.stages, ["read_mast"])

    def mount(self, listed, broken=(), model="AirPortTimeCapsule8,119", table=None):
        """Mounts the volumes of the `listed` disks, except those in `broken`;
        `table` is the answer of the internal disk's partition table."""
        self.fields: dict[str, object] = {}
        read = read_of(*listed)
        reads, mounts = self.patch_volumes(
            read, tuple(volume for volume in read.volumes if volume.partition_device not in broken))
        with reads as self.disks_read, mounts, \
                mock.patch("timecapsulesmb.device.disk_state.probe_remote_airport_identity_conn",
                           return_value=mock.Mock(model=model, syap=None)) as self.identity_read, \
                mock.patch("timecapsulesmb.device.disk_state.read_gpt_verdict_conn",
                           side_effect=[table or GptVerdict("blank")]) as self.table_read:
            return mount_mast_volumes_with_diagnostics(
                self.make_connection(), callbacks=OperationCallbacks(update_fields=self.fields.update),
                wait_seconds=1, claims=VolumeClaims())

    def test_mounting_says_which_volumes_and_whether_the_internal_disk_are_out(self) -> None:
        cases = (
            ("both mount", (INTERNAL, USB), {}, ["dk2", "dk5"], [], None, "usable", None),
            ("the internal one does not", (INTERNAL, USB), {"broken": {"dk2"}}, ["dk5"], ["dk2"], "not_mounted", "not_mounted", None),
            ("the USB one does not", (INTERNAL, USB), {"broken": {"dk5"}}, ["dk2"], ["dk5"], None, "usable", None),
            ("neither does", (INTERNAL, USB), {"broken": {"dk2", "dk5"}}, [], ["dk2", "dk5"], "not_mounted", "not_mounted", None),
            ("no internal disk", (USB,), {}, ["dk5"], [], "not_listed", "not_listed", "identity"),
            ("blank internal disk", (INTERNAL_BLANK, USB), {}, ["dk5"], [], "blank", "blank", "table"),
            ("an Extreme", (USB,), {"model": "AirPort7,120"}, ["dk5"], [], None, None, "identity"),
            ("a model that was not read", (USB,), {"model": None}, ["dk5"], [], None, None, "identity"),
        )
        for name, listed, device, mounted, unmounted, out, field, looked in cases:
            with self.subTest(name):
                result = self.mount(listed, **device)
                self.assertEqual([volume.partition_device for volume in result.volumes], mounted)
                self.assertEqual([volume.partition_device for volume in result.unmounted], unmounted)
                self.assertEqual(result.internal_out and result.internal_out.reason, out)
                self.assertEqual(self.fields.get("internal_disk_state"), field)
                # The disks are read once, and what they already say is not asked for.
                self.disks_read.assert_called_once()
                self.assertEqual((self.identity_read.called, self.table_read.called),
                                 (looked == "identity", looked == "table"))

    def test_an_internal_disk_that_did_not_mount_says_what_its_list_entry_shows(self) -> None:
        cases = (
            ("fails its SMART check", INTERNAL_SMART, "failing_smart"),
            ("disconnected by the firmware", listed_disk("wd0", True, "dk2", "Data", softDisconnected=True), "restart"),
            ("nothing", INTERNAL, "restart"),
        )
        for name, internal, said in cases:
            with self.subTest(name):
                result = self.mount((internal, USB), broken={"dk2"})
                self.assertEqual(internal_disk_out_key(result.internal_out), said)
                # One that mounted is what the command came for.
                self.assertIsNone(self.mount((internal, USB)).internal_out)

    def test_a_device_that_starts_no_program_for_the_note_does_not_stop_the_command(self) -> None:
        result = self.mount((INTERNAL_BLANK, USB), table=SshCannotForkError("sh: Cannot fork"))
        self.assertTrue(self.table_read.called)
        self.assertEqual([volume.partition_device for volume in result.volumes], ["dk5"])
        self.assertIsNone(result.internal_out)
        self.assertNotIn("internal_disk_state", self.fields)

    def test_wait_for_mast_volumes_records_raw_output_only_when_empty(self) -> None:
        recorder = RecordingMaStCallbacks()
        connection = self.make_connection()
        discovery = list_of(attempts=10)
        with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=discovery) as wait_mock:
            result = wait_for_mast_volumes_with_diagnostics(
                connection,
                callbacks=recorder.callbacks(),
                attempts=10,
                delay_seconds=3,
            )

        self.assertEqual(result, discovery)
        wait_mock.assert_called_once_with(connection, attempts=10, delay_seconds=3, expect_internal=False,
                                          usb_agreed=None)
        self.assertEqual(recorder.stages, ["read_mast"])
        self.assertEqual(recorder.debug_fields["mast_volume_count"], 0)
        self.assertEqual(recorder.debug_fields["mast_acp_output_chars"], len(mast_text()))
        self.assertEqual(recorder.debug_fields["mast_acp_output"], mast_text())

    def test_bad_mounted_candidate_shape_does_not_block_operation(self) -> None:
        recorder = RecordingMaStCallbacks()
        mounted = (SimpleNamespace(volume_root="/Volumes/dk2", builtin=True),)
        reads, mounts = self.patch_volumes(read_of(INTERNAL), mounted)

        with reads, mounts:
            result = mount_mast_volumes_with_diagnostics(
                self.make_connection(),
                callbacks=recorder.callbacks(),
                wait_seconds=12,
                claims=VolumeClaims(),
            )

        self.assertEqual(result.volumes, mounted)
        self.assertEqual(recorder.debug_fields["mast_mounted_volume_count"], 1)
        self.assertIsNone(recorder.debug_fields["mast_mounted_candidates"])


if __name__ == "__main__":
    unittest.main()
