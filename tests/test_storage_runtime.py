from __future__ import annotations

import itertools
import shlex
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.core.release import CLI_VERSION_CODE, RELEASE_TAG
from timecapsulesmb.services.deploy import payload_record, render_flash_runtime_config, render_rsync_daemon_config
from timecapsulesmb.services.deploy import render_flash_runtime_config as render_gui_flash_runtime_config
from timecapsulesmb.deploy.planner import (
    GENERATED_FLASH_CONFIG_SOURCE,
    build_deployment_plan,
)
from timecapsulesmb.device.acp import AcpNoAnswer
from timecapsulesmb.device.storage import (
    VolumeClaims,
    MaStDiskSnapshot,
    MaStPartitionSnapshot,
    MAST_PARTITIONLESS_ATTEMPTS,
    PayloadVerificationResult,
    StorageDeviceError,
    MaStVolume,
    PayloadHome,
    diskd_rpc_status_conn,
    disks_from_mast,
    ensure_volume_root_mounted_conn,
    ordered_payload_candidate_volumes,
    payload_candidate_checks_debug_summary,
    render_ensure_volume_root_mounted_script,
    select_payload_home_with_diagnostics_conn,
    verify_payload_home_conn,
    VolumeMountResult,
    volume_write_error_conn,
    wait_for_mast_volumes_conn,
    read_mast_volumes_conn,
    read_mounted_hfs_volumes_conn,
    read_mast_volumes_with_output_conn,
)
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection
from tests.acp_replies import acp_key, acp_ran, ended_at_deadline, failed_get
from tests.disk_lists import (
    INTERNAL, INTERNAL_BLANK, NO_SPACE, USB, USB2, USB_BLANK, listed_disk, mast_text, netbsd6_internal_and_usb,
    read_of, read_text,
)
from tests.storage_fixtures import MAST_FIXTURES, FakeDiskd


PAYLOAD = {"TC_PAYLOAD_VOLUME": "f42bdb83-c265-5522-a087-25606a4d0abf", "TC_PAYLOAD_DISK": "internal",
           "TC_SMBD_CRC32": "84d769f0", "TC_RSYNC_CRC32": "00e7f91d"}


FAILED = failed_get("MaSt")
CONNECTION = SshConnection("root@10.0.0.2", "pw", "")


class StorageRuntimeTests(unittest.TestCase):
    def test_the_volumes_of_a_list_are_the_ones_samba_can_use(self) -> None:
        for fixture in MAST_FIXTURES:
            with self.subTest(fixture=fixture.name):
                self.assertEqual(read_text(fixture.raw).volumes, fixture.expected)

    def test_an_unnamed_hfs_partition_is_named_after_its_device(self) -> None:
        read = read_of(listed_disk("sd1", False, "dk5", ""))
        self.assertEqual([volume.name for volume in read.volumes], ["dk5"])

    def test_every_disk_and_partition_is_kept_whatever_it_lacks(self) -> None:
        # Diagnostics report what MaSt lists, usable or not: an empty disk, a
        # partition without a device or a uuid and a non-HFS one all stay.
        read = read_of({}, {
            "deviceName": "sd0", "name": "USB Disk", "size": 2000, "builtin": False, "partitions": [
                {"name": "Free"}, {"deviceName": "dk1", "name": "APconfig", "format": "MSDOS"},
                {"deviceName": "dk2", "format": "hfs"}],
        })
        self.assertEqual(read.disks, (
            MaStDiskSnapshot("", "", None, False, ()),
            MaStDiskSnapshot("sd0", "USB Disk", 2000, False, (
                MaStPartitionSnapshot("", "Free", ""),
                MaStPartitionSnapshot("dk1", "APconfig", "msdos"),
                MaStPartitionSnapshot("dk2", "", "hfs"),
            )),
        ))
        self.assertEqual(read.volumes, ())

    def test_a_disk_is_read_with_its_health_sizes_and_identity(self) -> None:
        # Wipe Internal Disk addresses the disk by its uuid and reports its
        # serial; the uuid survives a wipe because it hashes only the drive's
        # identity.
        self.assertEqual(read_of(*netbsd6_internal_and_usb()).disks, (
            MaStDiskSnapshot(
                "wd0", "", 1907729, True,
                (MaStPartitionSnapshot(
                    "dk2", "AirPort Disk", "hfs", 1905681, 1392180, 513501, users=1,
                    uuid="0a000000-0000-0000-0000-000000000002",
                ),),
                label="Disk 1", smart_status="verified",
                # wd0's model as Apple's NetBSD 6 kernel reports it: byte-swapped.
                model="PALP EDH DTS0200MD00 1", revision="PA45", soft_disconnected=False,
                product="SERIAL6", uuid="0a000000-0000-0000-0000-000000000001",
            ),
            MaStDiskSnapshot(
                "sd0", "", 3815415, False,
                (MaStPartitionSnapshot(
                    "dk4", "4TB", "hfs", 3815086, 73984, 3741102, users=1, uuid="0b000000-0000-0000-0000-000000000002",
                ),),
                label="Disk 2", smart_status=None, model="WD", revision="1014", soft_disconnected=False,
                product="Elements 25A1", uuid="0b000000-0000-0000-0000-000000000001",
            ),
        ))

    def test_diskd_s_hang_signature_is_read(self) -> None:
        # The disk soft-disconnected, its volume held by no one.
        hung, odd = read_of(
            {"softDisconnected": True, "partitions": [{"users": 0}]}, {"softDisconnected": "maybe"}).disks
        self.assertEqual((hung.soft_disconnected, hung.partitions[0].users), (True, 0))
        self.assertIsNone(odd.soft_disconnected)

    def test_only_whole_non_negative_numbers_are_sizes(self) -> None:
        sizes = {15000: 15000, 0: 0, 2.5: None, -1: None, True: None, "12": None}
        for size, expected in sizes.items():
            with self.subTest(size=size):
                [disk] = read_of({"partitions": [{"size": size}]}).disks
                self.assertEqual(disk.partitions[0].size_mib, expected)

    def test_only_an_array_of_disks_is_a_list(self) -> None:
        cases = (
            ("no disks", [], []),
            ("a disk without partitions", [{"deviceName": "wd0"}], ["wd0"]),
            ("a dictionary", {"MaSt": []}, None),
            ("a disk that is not a dictionary", [{"deviceName": "wd0"}, "sd0"], None),
            ("partitions that are not an array", [{"deviceName": "wd0", "partitions": "dk2"}], None),
            ("a partition that is not a dictionary", [{"partitions": [{"deviceName": "dk2"}, 3]}], None),
            ("one line of text", "wd0", None),
            ("no value", None, None),
        )
        for name, value, devices in cases:
            with self.subTest(name):
                disks = disks_from_mast(value)
                self.assertEqual(None if disks is None else [disk.device for disk in disks], devices)

    def test_a_read_says_which_disks_there_are_or_that_it_does_not_know(self) -> None:
        one = mast_text(INTERNAL)
        cases = (
            ("no disks", mast_text(), []), ("a disk", one, ["wd0"]), ("a failed get", FAILED, None),
            ("cut-off XML", one[:-30], None), ("an empty line", "\n", None),
        )
        for name, text, devices in cases:
            with self.subTest(name), mock.patch(
                    "timecapsulesmb.device.command.run_ssh", return_value=acp_ran(text)) as run_ssh:
                read = read_mast_volumes_with_output_conn(CONNECTION)
                self.assertEqual(None if read.disks is None else [disk.device for disk in read.disks], devices)
                self.assertEqual(read.volumes, read_text(text).volumes)
                self.assertEqual(read.reply.text, text)
                self.assertEqual(acp_key(run_ssh.call_args.args[1]), "MaSt")

    def test_volumes_are_asked_for_again_before_an_unread_list_is_an_error(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        volume = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        unread = read_text(FAILED)
        listed = read_of(INTERNAL)
        for reads, volumes in (([listed], (volume,)), ([unread, unread, listed], (volume,)),
                               # A list with no disks is an answer: no second read.
                               ([read_of()], ())):
            with self.subTest(reads=len(reads)), \
                    mock.patch("timecapsulesmb.device.storage.read_mast_volumes_with_output_conn", side_effect=reads), \
                    mock.patch("timecapsulesmb.device.storage.time.sleep") as sleep:
                self.assertEqual(read_mast_volumes_conn(connection), volumes)
                self.assertEqual(sleep.call_count, len(reads) - 1)
        with mock.patch("timecapsulesmb.device.storage.read_mast_volumes_with_output_conn", return_value=unread) as read, \
                mock.patch("timecapsulesmb.device.storage.time.sleep"), \
                self.assertRaises(StorageDeviceError) as raised:
            read_mast_volumes_conn(connection)
        self.assertEqual(read.call_count, 3)
        self.assertEqual(raised.exception.code, "disks_unreadable")
        self.assertEqual(raised.exception.detail, f"acp: {FAILED.strip()}")

    def test_wait_for_mast_volumes_retries_until_available(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        volume = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")

        with mock.patch(
            "timecapsulesmb.device.storage.read_mast_volumes_with_output_conn",
            side_effect=[
                read_of(),
                read_of(),
                read_of(INTERNAL),
            ],
        ) as read_mock:
            with mock.patch("timecapsulesmb.device.storage.time.sleep") as sleep_mock:
                result = wait_for_mast_volumes_conn(connection, attempts=10, delay_seconds=3)

        self.assertEqual(result.volumes, (volume,))
        self.assertEqual(result.attempts, 3)
        self.assertEqual(read_mock.call_count, 3)
        self.assertEqual(sleep_mock.call_args_list, [mock.call(3), mock.call(3)])

    def test_wait_for_mast_volumes_returns_empty_after_exhaustion(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")

        with mock.patch(
            "timecapsulesmb.device.storage.read_mast_volumes_with_output_conn",
            return_value=read_of(),
        ) as read_mock:
            with mock.patch("timecapsulesmb.device.storage.time.sleep") as sleep_mock:
                result = wait_for_mast_volumes_conn(connection, attempts=3, delay_seconds=3)

        self.assertEqual(result.volumes, ())
        self.assertEqual(result.attempts, 3)
        self.assertEqual(result.disks, ())
        self.assertEqual(read_mock.call_count, 3)
        self.assertEqual(sleep_mock.call_args_list, [mock.call(3), mock.call(3)])

    def test_wait_for_mast_volumes_stops_when_disk_has_no_hfs_partitions(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        listed = read_of(listed_disk("wd0", True, "dk2", "PS3FAT", fmt="msdos"))

        with mock.patch(
            "timecapsulesmb.device.storage.read_mast_volumes_with_output_conn",
            return_value=listed,
        ) as read_mock:
            with mock.patch("timecapsulesmb.device.storage.time.sleep") as sleep_mock:
                result = wait_for_mast_volumes_conn(connection, attempts=10, delay_seconds=3)

        self.assertEqual(result.volumes, ())
        self.assertEqual(result.attempts, 1)
        self.assertEqual(result.disks, listed.disks)
        # The first read still checks a failed get against ACPd.
        read_mock.assert_called_once_with(connection, check_acpd=True)
        sleep_mock.assert_not_called()

    def test_wait_for_mast_volumes_keeps_reading_while_every_disk_shows_no_partitions(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        listed = read_of(INTERNAL_BLANK)

        with mock.patch(
            "timecapsulesmb.device.storage.read_mast_volumes_with_output_conn",
            return_value=listed,
        ) as read_mock:
            with mock.patch("timecapsulesmb.device.storage.time.sleep") as sleep_mock:
                result = wait_for_mast_volumes_conn(connection, attempts=10, delay_seconds=3)

        # Healthy disks list no partitions for a while after they appear, so
        # the wait reads for 60 s (20 reads 3 s apart), then returns the last
        # read for the caller to explain.
        self.assertEqual(result.volumes, ())
        self.assertEqual(result.attempts, MAST_PARTITIONLESS_ATTEMPTS)
        self.assertEqual(MAST_PARTITIONLESS_ATTEMPTS * 3, 60)
        self.assertEqual(result.disks, listed.disks)
        self.assertEqual(read_mock.call_count, MAST_PARTITIONLESS_ATTEMPTS)
        # Only the first read checks a failed get against ACPd.
        self.assertEqual(read_mock.call_args_list[0], mock.call(connection, check_acpd=True))
        self.assertEqual(sleep_mock.call_args_list, [mock.call(3)] * (MAST_PARTITIONLESS_ATTEMPTS - 1))

    def test_the_wait_for_an_internal_disk_ends_only_on_the_internal_disk(self) -> None:
        # Apple's disk service lists a USB disk before the internal one after
        # a start. `then`: what every later read lists.
        msdos = listed_disk("wd0", True, "dk2", "PS3FAT", fmt="msdos")
        no_list = read_text(FAILED)
        nothing = read_of()
        cases = (
            # name, reads, then, on a Time Capsule, on an Extreme
            ("the USB disk first", [read_of(USB), read_of(USB)], read_of(INTERNAL, USB), 3, 1),
            ("the internal disk first shows no partitions", [read_of(INTERNAL_BLANK, USB)] * 14, read_of(INTERNAL, USB),
             15, 1),
            ("the internal disk never shows partitions", [], read_of(INTERNAL_BLANK, USB), 20, 1),
            ("no internal disk", [], read_of(USB), 10, 1),
            ("a USB disk without partitions alone", [], read_of(USB_BLANK), 20, 20),
            ("another format on the internal disk", [], read_of(msdos, USB), 1, 1),
            ("a working internal disk beside a blank USB disk", [], read_of(INTERNAL, USB_BLANK), 1, 1),
            ("a read without a list in between", [read_of(USB), no_list], read_of(INTERNAL, USB), 3, 1),
            ("the USB disk is unplugged during the wait", [read_of(USB)], nothing, 10, 1),
        )
        for name, first, then, capsule, extreme in cases:
            for expect_internal, reads in ((True, capsule), (False, extreme)):
                with self.subTest(name, expect_internal=expect_internal), \
                        mock.patch("timecapsulesmb.device.storage.read_mast_volumes_with_output_conn",
                                   side_effect=itertools.chain(first, itertools.repeat(then))), \
                        mock.patch("timecapsulesmb.device.storage.time.sleep") as sleep:
                    result = wait_for_mast_volumes_conn(SshConnection("root@10.0.0.2", "pw", ""), attempts=10,
                                                        delay_seconds=3, expect_internal=expect_internal)
                    self.assertEqual(result.attempts, reads)
                    self.assertEqual(sleep.call_count, reads - 1)
                    last = [*first, then][min(reads, len(first) + 1) - 1]
                    self.assertEqual(result.volumes, last.volumes)

    def test_the_wait_for_an_internal_disk_ends_once_the_usb_disk_the_user_agreed_to_is_listed(self) -> None:
        agreed = read_of(USB).volumes[0].adisk_uuid
        cases = (
            # name, reads, then, reads made
            ("listed at once", [], read_of(USB), 1),
            ("beside an internal disk without partitions", [], read_of(INTERNAL_BLANK, USB), 1),
            ("listed later", [read_of()] * 2, read_of(USB), 3),
            ("without partitions yet", [read_of(USB_BLANK)] * 4, read_of(USB), 5),
            ("another USB disk", [], read_of(USB2), 10),
        )
        for name, first, then, reads in cases:
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.device.storage.read_mast_volumes_with_output_conn",
                               side_effect=itertools.chain(first, itertools.repeat(then))), \
                    mock.patch("timecapsulesmb.device.storage.time.sleep"):
                result = wait_for_mast_volumes_conn(
                    SshConnection("root@10.0.0.2", "pw", ""), attempts=10, delay_seconds=3, expect_internal=True,
                    usb_agreed=lambda volume_uuid: volume_uuid == agreed)
                self.assertEqual(result.attempts, reads)

    def test_a_wait_that_ends_without_a_list_keeps_the_last_disks_it_saw(self) -> None:
        reads = itertools.chain([read_of(USB)], itertools.repeat(read_text(FAILED)))
        with mock.patch("timecapsulesmb.device.storage.read_mast_volumes_with_output_conn", side_effect=reads), \
                mock.patch("timecapsulesmb.device.storage.time.sleep"):
            result = wait_for_mast_volumes_conn(SshConnection("root@10.0.0.2", "pw", ""), attempts=10,
                                                delay_seconds=3, expect_internal=True)
        self.assertEqual((result.attempts, result.unread), (10, 9))
        self.assertEqual([volume.partition_device for volume in result.volumes], ["dk5"])

    def test_wait_for_mast_volumes_stops_once_partitions_fill_in(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        filled = read_of(listed_disk("wd0", True, "dk2", "PS3FAT", fmt="msdos"))
        reads = [read_of(INTERNAL_BLANK), read_of(INTERNAL_BLANK), filled]
        with mock.patch("timecapsulesmb.device.storage.read_mast_volumes_with_output_conn", side_effect=reads):
            with mock.patch("timecapsulesmb.device.storage.time.sleep"):
                result = wait_for_mast_volumes_conn(connection, attempts=10, delay_seconds=3)
        # A disk with any partition, even one deploy cannot use, ends the wait.
        self.assertEqual((result.attempts, result.volumes, result.disks), (3, (), filled.disks))

    def test_a_read_without_a_list_neither_ends_the_wait_nor_replaces_the_last_list(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        disk, empty, failed = read_of(INTERNAL_BLANK), read_of(), read_text(FAILED)
        longer = MAST_PARTITIONLESS_ATTEMPTS
        cases = (
            # name, the reads in order, what the caller gets, reads made, unread
            ("a disk, then nothing", [disk] * 12 + [failed] * (longer - 12), disk, longer, longer - 12),
            ("an empty list, then nothing", [empty] * 9 + [failed], empty, 10, 1),
            ("never a list", [failed] * 10, failed, 10, 10),
            ("a disk only after failures", [failed] * 9 + [disk] * (longer - 9), disk, longer, 9),
        )
        for name, reads, kept, attempts, unread in cases:
            with self.subTest(name), mock.patch(
                    "timecapsulesmb.device.storage.read_mast_volumes_with_output_conn",
                    side_effect=reads) as read_mock, \
                    mock.patch("timecapsulesmb.device.storage.time.sleep"):
                result = wait_for_mast_volumes_conn(connection, attempts=10, delay_seconds=3)
                self.assertEqual((result.disks, result.reply, result.attempts, result.unread),
                                 (kept.disks, kept.reply, attempts, unread))
                self.assertEqual(read_mock.call_count, attempts)

    def test_mounted_volumes_are_read_from_the_kernel_when_mast_gives_no_list(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        table = (
            "/dev/md0a on / type ffs (local)\n"
            "/dev/flash2a on /mnt/Flash type ffs (synchronous, local)\n"
            "/dev/dk2 on /Volumes/dk2 type hfs (local)\n"
            "/dev/dk5 on /Volumes/dk5 type hfs (asynchronous, local, journaled)\n"
            # Not where Apple mounts it, not HFS, and not the same device.
            "/dev/dk6 on /mnt/other type hfs (local)\n"
            "/dev/dk7 on /Volumes/dk7 type msdos (local)\n"
            "/dev/dk8 on /Volumes/dk80 type hfs (local)\n"
        )
        for output, roots in ((table, ["/Volumes/dk2", "/Volumes/dk5"]), ("", []), (None, [])):
            with self.subTest(output=output), mock.patch(
                    "timecapsulesmb.device.storage.run_ssh",
                    return_value=subprocess.CompletedProcess(["ssh"], 0, output, "")):
                volumes = read_mounted_hfs_volumes_conn(connection)
                self.assertEqual([volume.volume_root for volume in volumes], roots)
                self.assertEqual([volume.device_path for volume in volumes], [f"/dev/{root[9:]}" for root in roots])

    def test_wait_for_mast_volumes_waits_attempts_only_when_no_disk_appears(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        with mock.patch(
            "timecapsulesmb.device.storage.read_mast_volumes_with_output_conn",
            return_value=read_of(),
        ) as read_mock:
            with mock.patch("timecapsulesmb.device.storage.time.sleep"):
                result = wait_for_mast_volumes_conn(connection, attempts=10, delay_seconds=3)
        self.assertEqual((result.attempts, read_mock.call_count), (10, 10))

    def test_payload_candidate_order_is_internal_first_then_external_mast_order_in_python(self) -> None:
        external_a = MaStVolume("sd0", "dk3", "/Volumes/dk3", "USB A", "51f93e6f-dc69-524d-986d-cee4d7cb3573", False, "hfs")
        internal = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        external_b = MaStVolume("sd1", "dk4", "/Volumes/dk4", "USB B", "7d40eaac-182b-562b-a7b8-49bb5ed69c0f", False, "hfs")

        self.assertEqual(
            ordered_payload_candidate_volumes((external_a, internal, external_b)),
            (internal, external_a, external_b),
        )

    def test_select_payload_home_prefers_writable_internal_volume(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        internal = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        external = MaStVolume("sd0", "dk3", "/Volumes/dk3", "USB", "51f93e6f-dc69-524d-986d-cee4d7cb3573", False, "hfs")

        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(True)) as mount_mock:
            with mock.patch("timecapsulesmb.device.storage.volume_write_error_conn", side_effect=[None]) as writable_mock:
                selection = select_payload_home_with_diagnostics_conn(connection, (external, internal), ".samba4", wait_seconds=30, claims=VolumeClaims())

        self.assertEqual(selection.payload_home, PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"))
        mount_mock.assert_called_once_with(connection, "/Volumes/dk2", wait_seconds=30, claims=mock.ANY)
        writable_mock.assert_called_once_with(connection, "/Volumes/dk2")

    def test_ensure_volume_root_mounted_conn_claims_diskd_without_mount_hfs_fallback(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        with mock.patch(
            "timecapsulesmb.device.storage.run_ssh",
            return_value=mock.Mock(returncode=0, stdout="use_volume_rcs=0 mounted=yes\n"),
        ) as run_ssh_mock:
            self.assertTrue(ensure_volume_root_mounted_conn(connection, "/Volumes/dk2", wait_seconds=12, claims=VolumeClaims()))

        run_ssh_mock.assert_called_once()
        remote_command = run_ssh_mock.call_args.args[1]
        self.assertIn("/bin/df -k /Volumes/dk2", remote_command)
        self.assertIn("/usr/bin/tail -n +2", remote_command)
        self.assertIn("/usr/bin/acp rpc diskd.useVolume", remote_command)
        self.assertLess(remote_command.index("/usr/bin/acp rpc diskd.useVolume"), remote_command.index("/bin/df -k /Volumes/dk2"))
        self.assertIn('while [ "$diskd_attempt" -le 2 ]', remote_command)
        self.assertNotIn("mount_hfs", remote_command)
        self.assertNotIn("grep", remote_command)
        self.assertNotIn("awk", remote_command)
        self.assertNotIn("cut", remote_command)
        self.assertEqual(run_ssh_mock.call_args.kwargs["timeout"], 69)

    def test_ensure_volume_root_mounted_conn_reports_failure(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        with mock.patch(
            "timecapsulesmb.device.storage.run_ssh",
            return_value=mock.Mock(returncode=1, stdout="use_volume_rcs=1,1 mounted=no\n"),
        ):
            result = ensure_volume_root_mounted_conn(connection, "/Volumes/dk2", wait_seconds=0, claims=VolumeClaims())
        self.assertFalse(result)
        self.assertEqual(result.detail, "use_volume_rcs=1,1 mounted=no")

    def test_ensure_volume_root_mounted_conn_tolerates_missing_status_line(self) -> None:
        # An SSH failure produces no script output; the result is still usable.
        connection = SshConnection("root@10.0.0.2", "pw", "")
        with mock.patch("timecapsulesmb.device.storage.run_ssh", return_value=mock.Mock(returncode=255, stdout="")):
            result = ensure_volume_root_mounted_conn(connection, "/Volumes/dk2", wait_seconds=0, claims=VolumeClaims())
        self.assertFalse(result)
        self.assertEqual(result.detail, "")

    def _run_mount_script(
        self, tmp: Path, *, use_volume_rcs: list[int], mounted_after_claim: bool, mounted_at_start: bool = False,
        errors: list[int | None] | None = None, held: bool = False,
    ):
        """Run the real mount script on a FakeDiskd.

        The fake acp answers with the given exit codes in order and, for a
        failure with an error code, prints acp's `### RPC function ... failed:
        CODE` line. The volume appears in df once a claim succeeds (if
        mounted_after_claim) or is mounted from the start (mounted_at_start)."""
        errors = errors or [None] * len(use_volume_rcs)
        diskd = FakeDiskd(
            tmp, mounted=mounted_at_start, answers=zip(use_volume_rcs, errors), default=None,
            mounts=mounted_after_claim,
        )
        script = render_ensure_volume_root_mounted_script("/Volumes/dk2", 1, held=held)
        result = diskd.run_ssh(None, f"/bin/sh -c {shlex.quote(script)}")
        return result, {"calls": diskd.calls}

    def test_mount_script_reports_a_successful_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(Path(tmp), use_volume_rcs=[0], mounted_after_claim=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "use_volume_rcs=0 mounted=yes use_volume_errors=0")
        self.assertEqual(state["calls"], 1)

    def test_mount_script_reports_each_refused_claim_and_an_unmounted_volume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(Path(tmp), use_volume_rcs=[1, 3], mounted_after_claim=True)
        self.assertEqual(result.returncode, 1)
        # acp printed no error code: "?".
        self.assertEqual(result.stdout.strip(), "use_volume_rcs=1,3 mounted=no use_volume_errors=?,?")
        self.assertEqual(state["calls"], 2)

    def test_mount_script_reports_a_mounted_volume_diskd_would_not_claim(self) -> None:
        # Mounted but unclaimed still fails: diskd may unmount it mid-deploy.
        with tempfile.TemporaryDirectory() as tmp:
            result, _ = self._run_mount_script(
                Path(tmp), use_volume_rcs=[1, 1], mounted_after_claim=False, mounted_at_start=True,
            )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.strip(), "use_volume_rcs=1,1 mounted=yes use_volume_errors=?,?")

    def test_mount_result_tells_a_mounted_but_unconfirmed_volume_from_a_missing_one(self) -> None:
        cases = [
            (VolumeMountResult(True, "use_volume_rcs=0 mounted=yes"), True, True),
            # diskd refused, or mounted it only after the wait: not usable, but there.
            (VolumeMountResult(False, "use_volume_rcs=1,1 mounted=yes"), False, True),
            (VolumeMountResult(False, "use_volume_rcs=0,0 mounted=yes"), False, True),
            (VolumeMountResult(False, "use_volume_rcs=1,1 mounted=no"), False, False),
            # No script output (the SSH command failed): nothing is known.
            (VolumeMountResult(False, ""), False, False),
        ]
        for result, usable, present in cases:
            with self.subTest(detail=result.detail, mounted=result.mounted):
                self.assertIs(bool(result), usable)
                self.assertIs(result.present, present)

    def test_mount_script_reports_an_accepted_claim_whose_volume_never_appears(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(Path(tmp), use_volume_rcs=[0, 0], mounted_after_claim=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.strip(), "use_volume_rcs=0,0 mounted=no use_volume_errors=0,0")
        self.assertEqual(state["calls"], 2)

    def test_mount_script_keeps_a_mounted_volume_when_acpd_lost_diskd_rpc_names(self) -> None:
        # -6727: a second diskd deleted diskd.useVolume, or diskd does not know
        # the volume. diskd cannot unmount it either way: use it, no retry.
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(
                Path(tmp), use_volume_rcs=[22, 22], errors=[-6727, -6727],
                mounted_after_claim=False, mounted_at_start=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "use_volume_rcs=22 mounted=yes use_volume_errors=-6727")
        self.assertEqual(state["calls"], 1)

    def test_mount_script_reports_lost_diskd_rpc_names_on_an_unmounted_volume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(
                Path(tmp), use_volume_rcs=[22, 22], errors=[-6727, -6727], mounted_after_claim=False,
            )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.strip(), "use_volume_rcs=22,22 mounted=no use_volume_errors=-6727,-6727")
        self.assertEqual(state["calls"], 2)

    def test_mount_script_refuses_a_mounted_volume_for_any_other_diskd_error(self) -> None:
        # -6723: diskd is disconnecting every user (archive or erase): it will unmount.
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(
                Path(tmp), use_volume_rcs=[22, 22], errors=[-6723, -6723],
                mounted_after_claim=False, mounted_at_start=True,
            )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.strip(), "use_volume_rcs=22,22 mounted=yes use_volume_errors=-6723,-6723")
        self.assertEqual(state["calls"], 2)
        self.assertTrue(VolumeMountResult(False, result.stdout.strip()).present)

    def test_mount_script_skips_the_claim_for_a_held_volume_that_is_still_mounted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(
                Path(tmp), use_volume_rcs=[], mounted_after_claim=True, mounted_at_start=True, held=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "use_volume_rcs= mounted=yes use_volume_errors= claim=held")
        self.assertEqual(state["calls"], 0)

    def test_mount_script_claims_a_held_volume_again_once_it_is_unmounted(self) -> None:
        # diskd unmounts only when the count reaches 0, so the claim is gone.
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(
                Path(tmp), use_volume_rcs=[0], mounted_after_claim=True, mounted_at_start=False, held=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "use_volume_rcs=0 mounted=yes use_volume_errors=0")
        self.assertEqual(state["calls"], 1)

    def test_mount_script_claims_a_mounted_volume_it_does_not_hold(self) -> None:
        # Mounted without our claim, another client's release could unmount it.
        with tempfile.TemporaryDirectory() as tmp:
            result, state = self._run_mount_script(
                Path(tmp), use_volume_rcs=[0], mounted_after_claim=True, mounted_at_start=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state["calls"], 1)

    def _guard(self, diskd: FakeDiskd, claims: VolumeClaims) -> VolumeMountResult:
        with mock.patch("timecapsulesmb.device.storage.run_ssh", side_effect=diskd.run_ssh), \
                mock.patch("timecapsulesmb.device.storage.raise_if_acpd_silent"):
            return ensure_volume_root_mounted_conn(
                SshConnection("root@10.0.0.2", "pw", ""), "/Volumes/dk2", wait_seconds=1, claims=claims,
            )

    def test_fake_diskd_fails_a_call_it_has_no_answer_for(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            diskd = FakeDiskd(Path(tmp), answers=[(0, None)], default=None)
            self.assertTrue(self._guard(diskd, VolumeClaims()))
            with self.assertRaisesRegex(AssertionError, "more often than answered"):
                self._guard(diskd, VolumeClaims())

    def test_an_operation_claims_a_volume_once_however_often_it_checks_it(self) -> None:
        claims = VolumeClaims()
        with tempfile.TemporaryDirectory() as tmp:
            diskd = FakeDiskd(Path(tmp))
            results = [self._guard(diskd, claims) for _ in range(5)]
            self.assertEqual(diskd.calls, 1)
        self.assertTrue(all(results))
        self.assertEqual(claims.roots, {"/Volumes/dk2"})

    def test_a_held_volume_that_diskd_unmounted_is_claimed_again(self) -> None:
        claims = VolumeClaims()
        with tempfile.TemporaryDirectory() as tmp:
            diskd = FakeDiskd(Path(tmp))
            self.assertTrue(self._guard(diskd, claims))
            diskd.unmount()
            self.assertTrue(self._guard(diskd, claims))
            self.assertEqual(diskd.calls, 2)

    def test_each_operation_makes_its_own_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            diskd = FakeDiskd(Path(tmp), mounted=True)
            self.assertTrue(self._guard(diskd, VolumeClaims()))
            self.assertTrue(self._guard(diskd, VolumeClaims()))
            self.assertEqual(diskd.calls, 2)

    def test_a_refused_claim_is_not_remembered(self) -> None:
        claims = VolumeClaims()
        with tempfile.TemporaryDirectory() as tmp:
            diskd = FakeDiskd(Path(tmp), answers=[(22, -6723), (22, -6723)])
            self.assertFalse(self._guard(diskd, claims))
            self.assertEqual(claims.roots, set())
            self.assertTrue(self._guard(diskd, claims))
            self.assertEqual(diskd.calls, 3)
        self.assertEqual(claims.roots, {"/Volumes/dk2"})

    def test_a_mounted_volume_kept_after_lost_rpc_names_is_not_remembered(self) -> None:
        # -6727 on a mounted volume succeeds without a claim: the next check asks again.
        claims = VolumeClaims()
        with tempfile.TemporaryDirectory() as tmp:
            diskd = FakeDiskd(Path(tmp), mounted=True, default=(22, -6727))
            self.assertTrue(self._guard(diskd, claims))
            self.assertTrue(self._guard(diskd, claims))
            self.assertEqual(diskd.calls, 2)
        self.assertEqual(claims.roots, set())

    def test_an_accepted_claim_is_remembered_even_when_the_volume_never_appears(self) -> None:
        claims = VolumeClaims()
        with tempfile.TemporaryDirectory() as tmp:
            diskd = FakeDiskd(Path(tmp), mounts=False)
            result = self._guard(diskd, claims)
            self.assertEqual(diskd.calls, 2)
        self.assertFalse(result)
        self.assertEqual(claims.roots, {"/Volumes/dk2"})

    def test_diskd_rpc_status_reports_acpd_answer_or_error_code(self) -> None:
        cases = [
            ("echo '<plist/>'", "answered"),
            ("echo '### RPC function \"diskd.getVolumeCounts\" failed: -6727' >&2; exit 22", "-6727"),
            ("echo '### invalid function parameters' >&2; exit 22", "?"),
        ]
        for fake_acp, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                acp = Path(tmp) / "acp"
                acp.write_text(f"#!/bin/sh\n{fake_acp}\n")
                acp.chmod(0o755)

                def run(connection, command, **kwargs):
                    script = shlex.split(command)[2].replace("/usr/bin/acp", str(acp))
                    return subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)

                with mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=run):
                    self.assertEqual(diskd_rpc_status_conn(SshConnection("root@10.0.0.2", "pw", "")), expected)

    def test_a_diskd_rpc_that_acpd_leaves_waiting_ends_on_the_device(self) -> None:
        with mock.patch("timecapsulesmb.device.command.run_ssh", return_value=ended_at_deadline("")), \
                self.assertRaisesRegex(AcpNoAnswer, "acp rpc diskd.getVolumeCounts got no answer"):
            diskd_rpc_status_conn(CONNECTION)

    def test_render_ensure_volume_root_mounted_script_quotes_paths(self) -> None:
        script = render_ensure_volume_root_mounted_script("/Volumes/dk 2", 1)
        self.assertIn("mkdir -p '/Volumes/dk 2'", script)
        self.assertIn("diskd.useVolume path:s:'/Volumes/dk 2'", script)

    def test_verify_payload_home_conn_passes_for_boot_compatible_payload(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        payload_home = PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4")
        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(True)) as mount_mock:
            with mock.patch("timecapsulesmb.device.storage.run_ssh", return_value=mock.Mock(returncode=0, stdout="ok\n")) as run_ssh_mock:
                result = verify_payload_home_conn(connection, payload_home, wait_seconds=5, claims=VolumeClaims())

        self.assertEqual(result, PayloadVerificationResult(True, "ok"))
        mount_mock.assert_called_once_with(connection, "/Volumes/dk2", wait_seconds=5, claims=mock.ANY)
        remote_command = run_ssh_mock.call_args.args[1]
        self.assertIn("[ -d /Volumes/dk2/.samba4 ]", remote_command)
        self.assertIn("[ -x /Volumes/dk2/.samba4/smbd ]", remote_command)
        self.assertIn("[ -d /Volumes/dk2/.samba4/private ]", remote_command)

    def test_verify_payload_home_conn_reports_mount_and_payload_failures(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        payload_home = PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4")
        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(False)):
            result = verify_payload_home_conn(connection, payload_home, wait_seconds=5, claims=VolumeClaims())
        self.assertEqual(result, PayloadVerificationResult(False, "volume /Volumes/dk2 is not mounted"))

        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(True)):
            with mock.patch(
                "timecapsulesmb.device.storage.run_ssh",
                return_value=mock.Mock(returncode=1, stdout="missing smbd; missing private directory\n"),
            ):
                result = verify_payload_home_conn(connection, payload_home, wait_seconds=5, claims=VolumeClaims())
        self.assertEqual(result, PayloadVerificationResult(False, "missing smbd; missing private directory"))

    def test_select_payload_home_skips_unmountable_internal_before_external(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        internal = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        external = MaStVolume("sd0", "dk3", "/Volumes/dk3", "USB", "51f93e6f-dc69-524d-986d-cee4d7cb3573", False, "hfs")

        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", side_effect=[VolumeMountResult(False), VolumeMountResult(True)]) as mount_mock:
            with mock.patch("timecapsulesmb.device.storage.volume_write_error_conn", return_value=None) as writable_mock:
                selection = select_payload_home_with_diagnostics_conn(connection, (external, internal), ".samba4", wait_seconds=9, claims=VolumeClaims())

        self.assertEqual(selection.payload_home, PayloadHome("/Volumes/dk3", "/dev/dk3", ".samba4"))
        self.assertEqual(
            mount_mock.call_args_list,
            [
                mock.call(connection, "/Volumes/dk2", wait_seconds=9, claims=mock.ANY),
                mock.call(connection, "/Volumes/dk3", wait_seconds=9, claims=mock.ANY),
            ],
        )
        writable_mock.assert_called_once_with(connection, "/Volumes/dk3")

    def test_select_payload_home_with_diagnostics_records_mount_and_write_results(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        internal = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        external = MaStVolume("sd0", "dk3", "/Volumes/dk3", "USB", "51f93e6f-dc69-524d-986d-cee4d7cb3573", False, "hfs")

        with mock.patch(
            "timecapsulesmb.device.storage.ensure_volume_root_mounted_conn",
            side_effect=[
                VolumeMountResult(False, "use_volume_rcs=1,1 mounted=no"),
                VolumeMountResult(True, "use_volume_rcs=0 mounted=yes"),
            ],
        ):
            with mock.patch("timecapsulesmb.device.storage.volume_write_error_conn", return_value=None):
                selection = select_payload_home_with_diagnostics_conn(
                    connection,
                    (external, internal),
                    ".samba4",
                    wait_seconds=9,
                    claims=VolumeClaims(),
                )

        self.assertEqual(selection.payload_home, PayloadHome("/Volumes/dk3", "/dev/dk3", ".samba4"))
        self.assertEqual(selection.checks[0].volume, internal)
        self.assertFalse(selection.checks[0].mounted)
        self.assertIsNone(selection.checks[0].writable)
        self.assertEqual(selection.checks[1].volume, external)
        self.assertTrue(selection.checks[1].mounted)
        self.assertTrue(selection.checks[1].writable)
        self.assertEqual(
            payload_candidate_checks_debug_summary(selection.checks),
            [
                {
                    "disk": "wd0",
                    "part": "dk2",
                    "root": "/Volumes/dk2",
                    "name": "Data",
                    "format": "hfs",
                    "builtin": True,
                    "uuid": "f42bdb83-c265-5522-a087-25606a4d0abf",
                    "mounted": False,
                    "writable": None,
                    "mount": "use_volume_rcs=1,1 mounted=no",
                },
                {
                    "disk": "sd0",
                    "part": "dk3",
                    "root": "/Volumes/dk3",
                    "name": "USB",
                    "format": "hfs",
                    "builtin": False,
                    "uuid": "51f93e6f-dc69-524d-986d-cee4d7cb3573",
                    "mounted": True,
                    "writable": True,
                    "mount": "use_volume_rcs=0 mounted=yes",
                },
            ],
        )

    def test_select_payload_home_with_diagnostics_returns_no_home_when_all_unwritable(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        internal = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        external = MaStVolume("sd0", "dk3", "/Volumes/dk3", "USB", "51f93e6f-dc69-524d-986d-cee4d7cb3573", False, "hfs")

        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(True)):
            with mock.patch("timecapsulesmb.device.storage.volume_write_error_conn", return_value=NO_SPACE):
                selection = select_payload_home_with_diagnostics_conn(
                    connection,
                    (internal, external),
                    ".samba4",
                    wait_seconds=30,
                    claims=VolumeClaims(),
                )

        self.assertIsNone(selection.payload_home)
        self.assertEqual([check.mounted for check in selection.checks], [True, True])
        self.assertEqual([check.writable for check in selection.checks], [False, False])

    def test_the_test_write_leaves_nothing_behind_or_says_why_it_failed(self) -> None:
        # The real script, run by this computer's shell on a folder it can
        # write to, one it cannot, and one that is not there.
        connection = SshConnection("root@10.0.0.2", "pw", "")

        def on_this_computer(_connection, command, **_kwargs):
            return subprocess.run(command, shell=True, capture_output=True, text=True)

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.device.storage.run_ssh", side_effect=on_this_computer):
            root = Path(tmp) / "a volume"
            root.mkdir()
            self.assertIsNone(volume_write_error_conn(connection, str(root)))
            self.assertEqual(list(root.iterdir()), [])
            self.assertIn("No such file or directory", volume_write_error_conn(connection, f"{tmp}/none") or "")

    def test_a_failed_test_write_is_recorded_in_the_devices_words(self) -> None:
        volume = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        refused = mock.Mock(returncode=1, stdout=f"{NO_SPACE}\n")
        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(True)), \
                mock.patch("timecapsulesmb.device.storage.run_ssh", return_value=refused):
            selection = select_payload_home_with_diagnostics_conn(
                SshConnection("root@10.0.0.2", "pw", ""), (volume,), ".samba4", wait_seconds=30, claims=VolumeClaims())
        self.assertIsNone(selection.payload_home)
        self.assertEqual((selection.checks[0].writable, selection.checks[0].write_error), (False, NO_SPACE))
        self.assertEqual(payload_candidate_checks_debug_summary(selection.checks)[0]["write_error"], NO_SPACE)

    def test_volume_root_writable_timeout_raises_coded_disk_write_error(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        with mock.patch(
            "timecapsulesmb.device.storage.run_ssh",
            side_effect=SshCommandTimeout("Timed out waiting for ssh command to finish: mkdir write test"),
        ):
            with self.assertRaises(StorageDeviceError) as raised:
                volume_write_error_conn(connection, "/Volumes/dk2")

        self.assertEqual(raised.exception.code, "disk_write_test_unresponsive")
        # An SSH deadline: the message names the connection as well as the disk.
        self.assertIn("did not finish a test write to the disk in time", str(raised.exception))
        self.assertIn("A slow connection to the device can cause this", str(raised.exception))
        self.assertIsInstance(raised.exception.__cause__, SshCommandTimeout)

    def test_select_payload_home_records_unmountable_candidates(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        internal = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        external = MaStVolume("sd0", "dk3", "/Volumes/dk3", "USB", "51f93e6f-dc69-524d-986d-cee4d7cb3573", False, "hfs")

        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(False)):
            with mock.patch("timecapsulesmb.device.storage.volume_write_error_conn") as writable_mock:
                selection = select_payload_home_with_diagnostics_conn(connection, (internal, external), ".samba4", wait_seconds=30, claims=VolumeClaims())

        self.assertIsNone(selection.payload_home)
        self.assertEqual([check.mounted for check in selection.checks], [False, False])
        writable_mock.assert_not_called()

    def test_select_payload_home_falls_back_to_external_and_records_none_writable(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        internal = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        external = MaStVolume("sd0", "dk3", "/Volumes/dk3", "USB", "51f93e6f-dc69-524d-986d-cee4d7cb3573", False, "hfs")

        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(True)):
            with mock.patch("timecapsulesmb.device.storage.volume_write_error_conn", side_effect=[NO_SPACE, None]):
                selection = select_payload_home_with_diagnostics_conn(connection, (internal, external), ".samba4", wait_seconds=30, claims=VolumeClaims())
        self.assertEqual(selection.payload_home, PayloadHome("/Volumes/dk3", "/dev/dk3", ".samba4"))

        with mock.patch("timecapsulesmb.device.storage.ensure_volume_root_mounted_conn", return_value=VolumeMountResult(True)):
            with mock.patch("timecapsulesmb.device.storage.volume_write_error_conn", return_value=NO_SPACE):
                selection = select_payload_home_with_diagnostics_conn(connection, (internal, external), ".samba4", wait_seconds=30, claims=VolumeClaims())
        self.assertIsNone(selection.payload_home)
        self.assertEqual([check.writable for check in selection.checks], [False, False])

    def test_flash_runtime_config_contains_runtime_settings_and_no_share_name(self) -> None:
        config = AppConfig.from_values(
            {
                "TC_SAMBA_USER": "admin",
                "TC_MDNS_DEVICE_MODEL": "TimeCapsule6,106",
                "TC_AIRPORT_SYAP": "106",
                "TC_INTERNAL_SHARE_USE_DISK_ROOT": "true",
                "TC_SMB_BROWSE_COMPATIBILITY": "true",
                "TC_ANY_PROTOCOL": "true",
                "TC_FRUIT_METADATA_NETATALK": "true",
                "TC_VFS_AIO_FORK_DISABLED": "false",
            }
        )

        rendered = render_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            debug_logging=True,
        )

        self.assertNotIn("PAYLOAD_DIR_NAME", rendered)
        self.assertNotIn("SMB_SAMBA_USER", rendered)
        self.assertNotIn("MDNS_DEVICE_MODEL", rendered)
        self.assertNotIn("AIRPORT_SYAP", rendered)
        self.assertNotIn("NET_IFACE", rendered)
        self.assertNotIn("NET_IPV4_HINT", rendered)
        self.assertNotIn("PAYLOAD_VOLUME_HINT", rendered)
        self.assertNotIn("PAYLOAD_DEVICE_HINT", rendered)
        self.assertIn(f"TC_DEPLOY_RELEASE_TAG={RELEASE_TAG}\n", rendered)
        self.assertIn(f"TC_DEPLOY_CLI_VERSION_CODE={CLI_VERSION_CODE}\n", rendered)
        self.assertIn("TELEMETRY=true\n", rendered)
        self.assertIn("INTERNAL_SHARE_USE_DISK_ROOT=1\n", rendered)
        self.assertNotIn("SMB_BIND_LAN_ONLY", rendered)
        self.assertIn("SMB_BROWSE_COMPATIBILITY=1\n", rendered)
        self.assertIn("MDNS_ADVERTISE_AFP=0\n", rendered)
        self.assertIn("ANY_PROTOCOL=1\n", rendered)
        self.assertIn("REQUIRE_SMB_SIGNING=0\n", rendered)
        self.assertIn("REQUIRE_SMB_ENCRYPTION=0\n", rendered)
        self.assertIn("DISABLE_SMB_ENCRYPTION=0\n", rendered)
        self.assertIn("FRUIT_METADATA_NETATALK=1\n", rendered)
        self.assertIn("VFS_AIO_FORK_ENABLED=1\n", rendered)
        self.assertIn("DISKD_USE_VOLUME_ATTEMPTS=2\n", rendered)
        self.assertIn("ATA_IDLE_SECONDS=300\n", rendered)
        self.assertNotIn("ATA_STANDBY", rendered)
        self.assertNotIn("NBNS_ENABLED=", rendered)
        self.assertIn("RSYNC_ENABLED=0\n", rendered)
        self.assertIn("SMBD_DEBUG_LOGGING=1\n", rendered)
        self.assertNotIn("SMB_NETBIOS_NAME", rendered)
        self.assertNotIn("TC_CONFIG_VERSION", rendered)
        # Name overrides travel only when the user set them (v3.1.0: the native
        # helpers read them from this file).
        self.assertNotIn("TC_MDNS_INSTANCE_NAME", rendered)
        self.assertNotIn("TC_NETBIOS_NAME", rendered)
        self.assertNotIn("MDNS_HOST_LABEL", rendered)

    def test_flash_runtime_config_ignores_deprecated_name_overrides(self) -> None:
        config = AppConfig.from_values(
            {
                "TC_MDNS_INSTANCE_NAME": "James's Capsule",
                "TC_NETBIOS_NAME": "JAMESCAP",
                "TC_MDNS_DEVICE_MODEL": "TimeCapsule6,106",
            }
        )
        rendered = render_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            debug_logging=False,
        )
        # Old configs remain loadable, but neither shell nor native runtime
        # receives an override. Exercise the rendered shell environment too.
        proc = subprocess.run(["/bin/sh", "-c", rendered + "printf '%s|%s\\n' \"${TC_MDNS_INSTANCE_NAME-unset}\" \"${TC_NETBIOS_NAME-unset}\""],
                              capture_output=True, text=True, check=True)
        self.assertEqual(proc.stdout, "unset|unset\n")
        self.assertNotIn("TC_SHARE_NAME", rendered)

    def test_flash_runtime_config_can_disable_telemetry(self) -> None:
        rendered = render_flash_runtime_config(
            AppConfig.from_values({}),
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            telemetry_enabled=False,
        )

        self.assertIn("TELEMETRY=false\n", rendered)

    def test_the_payload_record_names_the_volume_its_disk_and_the_crc32_of_each_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            smbd, rsync = Path(tmp) / "smbd", Path(tmp) / "rsync"
            smbd.write_bytes(b"payload data")
            rsync.write_bytes(b"rsync 316")
            # zlib's CRC-32, eight lowercase hex digits with leading zeros kept.
            for builtin, disk in ((True, "internal"), (False, "usb")):
                self.assertEqual(
                    payload_record(volume_uuid=PAYLOAD["TC_PAYLOAD_VOLUME"], builtin=builtin, smbd_path=smbd, rsync_path=rsync),
                    {**PAYLOAD, "TC_PAYLOAD_DISK": disk})

    def test_flash_runtime_config_holds_the_payload_record(self) -> None:
        rendered = render_flash_runtime_config(
            AppConfig.from_values({}), PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"), payload=PAYLOAD)
        for name, value in PAYLOAD.items():
            self.assertEqual([line for line in rendered.splitlines() if line.startswith(f"{name}=")], [f"{name}={value}"])

    def test_flash_runtime_config_can_enable_rsync(self) -> None:
        rendered = render_flash_runtime_config(
            AppConfig.from_values({}),
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            rsync_enabled=True,
        )

        self.assertIn("RSYNC_ENABLED=1\n", rendered)

    def test_rsync_daemon_config_holds_only_the_global_settings(self) -> None:
        # The manager writes a module for each share (tests/native/test_staging.py),
        # so deploy's file names no folder, and no module could be served from it.
        rendered = render_rsync_daemon_config()

        self.assertEqual(
            rendered,
            textwrap.dedent(
                """\
                port = 873
                log file = /mnt/Memory/samba4/var/rsync.log
                uid = root
                gid = wheel
                read only = false
                list = true
                timeout = 600
                reverse lookup = no
                refuse options = suffix
                """
            ),
        )
        self.assertNotIn("[", rendered)
        self.assertNotIn("path", rendered)
        self.assertNotIn("pid file", rendered.lower())

    def test_flash_runtime_config_uses_saved_debug_logging(self) -> None:
        config = AppConfig.from_values({"TC_DEBUG_LOGGING": "true"})

        rendered = render_gui_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            debug_logging=None,
        )

        self.assertIn("SMBD_DEBUG_LOGGING=1\n", rendered)
        self.assertIn("MDNS_DEBUG_LOGGING=1\n", rendered)

    def test_flash_runtime_config_deploy_time_debug_override_can_disable_saved_value(self) -> None:
        config = AppConfig.from_values({"TC_DEBUG_LOGGING": "true"})

        rendered = render_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            debug_logging=False,
        )

        self.assertIn("SMBD_DEBUG_LOGGING=0\n", rendered)
        self.assertIn("MDNS_DEBUG_LOGGING=0\n", rendered)

    def test_flash_runtime_config_accepts_deploy_time_advanced_overrides(self) -> None:
        config = AppConfig.from_values(
            {
                "TC_INTERNAL_SHARE_USE_DISK_ROOT": "false",
                "TC_SMB_BROWSE_COMPATIBILITY": "false",
                "TC_ANY_PROTOCOL": "false",
                "TC_FRUIT_METADATA_NETATALK": "false",
                "TC_VFS_AIO_FORK_DISABLED": "true",
            }
        )

        rendered = render_gui_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            debug_logging=False,
            internal_share_use_disk_root=True,
            smb_browse_compatibility=True,
            mdns_advertise_afp=True,
            any_protocol=True,
            fruit_metadata_netatalk=True,
            vfs_aio_fork_enabled=True,
        )

        self.assertIn("INTERNAL_SHARE_USE_DISK_ROOT=1\n", rendered)
        self.assertNotIn("SMB_BIND_LAN_ONLY", rendered)
        self.assertIn("SMB_BROWSE_COMPATIBILITY=1\n", rendered)
        self.assertIn("MDNS_ADVERTISE_AFP=1\n", rendered)
        self.assertIn("ANY_PROTOCOL=1\n", rendered)
        self.assertIn("REQUIRE_SMB_ENCRYPTION=0\n", rendered)
        self.assertIn("FRUIT_METADATA_NETATALK=1\n", rendered)
        self.assertIn("VFS_AIO_FORK_ENABLED=1\n", rendered)

    def test_flash_runtime_config_requires_smb_encryption(self) -> None:
        config = AppConfig.from_values(
            {
                "TC_ANY_PROTOCOL": "false",
                "TC_REQUIRE_SMB_ENCRYPTION": "true",
            }
        )

        rendered = render_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
        )

        self.assertIn("ANY_PROTOCOL=0\n", rendered)
        self.assertIn("REQUIRE_SMB_ENCRYPTION=1\n", rendered)

    def test_flash_runtime_config_smb_signing_override_beats_saved_value(self) -> None:
        for saved, override, expected in (("true", False, "0"), ("false", True, "1"), ("true", None, "1")):
            with self.subTest(saved=saved, override=override):
                rendered = render_flash_runtime_config(
                    AppConfig.from_values({"TC_REQUIRE_SMB_SIGNING": saved}),
                    PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
                    payload=PAYLOAD,
                    require_smb_signing=override,
                )
                self.assertIn(f"REQUIRE_SMB_SIGNING={expected}\n", rendered)

    def test_flash_runtime_config_combines_required_signing_with_any_encryption_setting(self) -> None:
        # Signing conflicts with nothing: signed with encryption off, required
        # or left to the client, and with SMB1 allowed.
        for extra in (
            {"TC_DISABLE_SMB_ENCRYPTION": "true"},
            {"TC_REQUIRE_SMB_ENCRYPTION": "true"},
            {"TC_ANY_PROTOCOL": "true"},
        ):
            with self.subTest(extra=extra):
                rendered = render_flash_runtime_config(
                    AppConfig.from_values({"TC_REQUIRE_SMB_SIGNING": "true", **extra}),
                    PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
                    payload=PAYLOAD,
                )
                self.assertIn("REQUIRE_SMB_SIGNING=1\n", rendered)

    def test_flash_runtime_config_turns_smb_encryption_off(self) -> None:
        config = AppConfig.from_values(
            {"TC_DISABLE_SMB_ENCRYPTION": "true"}
        )

        rendered = render_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
        )

        self.assertIn("REQUIRE_SMB_ENCRYPTION=0\n", rendered)
        self.assertIn("DISABLE_SMB_ENCRYPTION=1\n", rendered)

    def test_flash_runtime_config_rejects_required_and_disabled_smb_encryption(self) -> None:
        config = AppConfig.from_values(
            {
                "TC_REQUIRE_SMB_ENCRYPTION": "true",
                "TC_DISABLE_SMB_ENCRYPTION": "true",
            }
        )

        with self.assertRaisesRegex(ValueError, "cannot be used with Turn Off SMB Encryption"):
            render_flash_runtime_config(
                config,
                PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
                payload=PAYLOAD,
            )

    def test_flash_runtime_config_rejects_any_protocol_with_smb_encryption(self) -> None:
        config = AppConfig.from_values(
            {
                "TC_ANY_PROTOCOL": "true",
                "TC_REQUIRE_SMB_ENCRYPTION": "true",
            }
        )

        with self.assertRaisesRegex(ValueError, "SMB encryption requires SMB3-only"):
            render_flash_runtime_config(
                config,
                PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
                payload=PAYLOAD,
            )

    def test_flash_runtime_config_deploy_time_overrides_can_disable_saved_values(self) -> None:
        config = AppConfig.from_values(
            {
                "TC_INTERNAL_SHARE_USE_DISK_ROOT": "true",
                "TC_SMB_BROWSE_COMPATIBILITY": "true",
                "TC_MDNS_ADVERTISE_AFP": "true",
                "TC_ANY_PROTOCOL": "true",
                "TC_FRUIT_METADATA_NETATALK": "true",
                "TC_VFS_AIO_FORK_DISABLED": "false",
            }
        )

        rendered = render_gui_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            debug_logging=False,
            internal_share_use_disk_root=False,
            smb_browse_compatibility=False,
            mdns_advertise_afp=False,
            any_protocol=False,
            fruit_metadata_netatalk=False,
            vfs_aio_fork_enabled=False,
        )

        self.assertIn("INTERNAL_SHARE_USE_DISK_ROOT=0\n", rendered)
        self.assertNotIn("SMB_BIND_LAN_ONLY", rendered)
        self.assertIn("SMB_BROWSE_COMPATIBILITY=0\n", rendered)
        self.assertIn("MDNS_ADVERTISE_AFP=0\n", rendered)
        self.assertIn("ANY_PROTOCOL=0\n", rendered)
        self.assertIn("FRUIT_METADATA_NETATALK=0\n", rendered)
        self.assertIn("VFS_AIO_FORK_ENABLED=0\n", rendered)


    def test_flash_runtime_config_turns_vfs_aio_fork_on_unless_disabled(self) -> None:
        home = PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4")
        cases = (
            ("no key", {}, None, "1"),
            # The old opt-in key, saved as "false" by default, decides nothing.
            ("old key false", {"TC_VFS_AIO_FORK_ENABLED": "false"}, None, "1"),
            ("disabled", {"TC_VFS_AIO_FORK_DISABLED": "true"}, None, "0"),
            ("not disabled", {"TC_VFS_AIO_FORK_DISABLED": "false"}, None, "1"),
            ("override off", {"TC_VFS_AIO_FORK_DISABLED": "false"}, False, "0"),
            ("override on", {"TC_VFS_AIO_FORK_DISABLED": "true"}, True, "1"),
        )
        for name, values, override, expected in cases:
            with self.subTest(name):
                rendered = render_flash_runtime_config(AppConfig.from_values(values), home, payload=PAYLOAD,
                                                       vfs_aio_fork_enabled=override)
                self.assertIn(f"\nVFS_AIO_FORK_ENABLED={expected}\n", rendered)

    def test_flash_runtime_config_uses_drive_settings_from_config(self) -> None:
        config = AppConfig.from_values({"TC_ATA_IDLE_SECONDS": "0"})

        rendered = render_flash_runtime_config(
            config,
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            payload=PAYLOAD,
            debug_logging=False,
        )

        self.assertIn("ATA_IDLE_SECONDS=0\n", rendered)


    def test_deployment_plan_uses_flash_pointer_and_single_private_payload(self) -> None:
        plan = build_deployment_plan(
            "root@10.0.0.2",
            PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"),
            Path("/tmp/smbd"),

            xattr_migrator_path=Path("/tmp/xattr-hfs-migrate"),
            rsync_path=Path("/tmp/rsync"),
         service_path=Path("bin/service"))
        source_ids = {upload.source_id for upload in plan.uploads}

        self.assertNotIn(GENERATED_FLASH_CONFIG_SOURCE, source_ids)
        self.assertEqual(plan.config_upload.source_id, GENERATED_FLASH_CONFIG_SOURCE)
        self.assertNotIn("rendered:smb.conf.template", source_ids)
        self.assertNotIn("generated:adisk.uuid", source_ids)
        self.assertNotIn("generated:nbns.enabled", source_ids)
        self.assertNotIn("generated:install.id", source_ids)
        self.assertEqual(plan.private_dir, "/Volumes/dk2/.samba4/private")
        self.assertEqual(plan.flash_targets["tcapsulesmb.conf"], "/mnt/Flash/tcapsulesmb.conf")
        self.assertIn("/Volumes/dk2/.samba4/smb.conf.template", {path for action in plan.replace_software_actions for path in getattr(action, "paths", ())})
        self.assertIn("/Volumes/dk2/.samba4/private/adisk.uuid", {path for action in plan.replace_software_actions for path in getattr(action, "paths", ())})
        self.assertIn("/Volumes/dk2/.samba4/private/nbns.enabled", {path for action in plan.replace_software_actions for path in getattr(action, "paths", ())})
        # The installer applies config permissions after verified migration.
        self.assertNotIn(
            ("/mnt/Flash/tcapsulesmb.conf", "600"),
            {(permission.path, permission.mode) for permission in plan.permissions},
        )


    # ---- v3.1.0 boot: Apple mDNSResponder stays, diskd moves to loopback ----


    # ---- v3.1.0 discovery policy and registrant restarts ----


if __name__ == "__main__":
    unittest.main()


class AcpdDiskReadTests(unittest.TestCase):
    """A failed or hung MaSt or diskd.useVolume blames Apple's ACPd only when
    the device's own acp cannot read syUT either; acp prints the same failed-get
    text for any property and exits 0."""

    CONNECTION = SshConnection("root@10.0.0.2", "pw", "")

    def read(self, outcome, *, answers: bool | Exception):
        """`outcome` of the MaSt read: what acp printed, how it ended or an error."""
        from timecapsulesmb.device import storage

        ended = acp_ran(outcome) if isinstance(outcome, str) else outcome
        with mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=[ended]), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", side_effect=[answers]) as answer:
            try:
                return storage.read_mast_volumes_with_output_conn(self.CONNECTION), answer
            except Exception as exc:  # noqa: BLE001 - the test inspects what was raised
                return exc, answer

    def test_a_failed_mast_get_with_a_silent_acpd_is_broken_acpd(self) -> None:
        from timecapsulesmb.device.storage import StorageDeviceError

        error, answer = self.read(FAILED, answers=False)
        self.assertIsInstance(error, StorageDeviceError)
        self.assertEqual(error.code, "acpd_broken")
        self.assertIn("Apple ACPd is broken", str(error))
        answer.assert_called_once_with(self.CONNECTION)

    QUIT_LISTING = "  107 1 15 S 0 select 0:00.32 sshd\ntcapsule-ps: end\n"
    RUNNING_LISTING = "  107 1 15 S 0 select 0:00.32 sshd\n  190 1 15 Sa 8 kqread 0:00.00 ACPd\ntcapsule-ps: end\n"

    def test_a_failed_mast_get_on_a_device_whose_acpd_quit_says_so(self) -> None:
        # syUT fails at once when ACPd is gone; two listings without it name
        # the cause, with its own code and next steps.
        from timecapsulesmb.device.storage import StorageDeviceError

        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.QUIT_LISTING) as listing:
            error, answer = self.read(FAILED, answers=False)
        self.assertIsInstance(error, StorageDeviceError)
        self.assertEqual(error.code, "acpd_quit")
        self.assertEqual(
            str(error),
            "Apple ACPd is broken: the AirPort service on this device has quit, a bug in Apple's firmware. "
            "File sharing stays off until the device restarts. Its disks cannot be read.",
        )
        self.assertEqual(listing.call_count, 2)
        answer.assert_called_once_with(self.CONNECTION)

    def test_a_failed_mast_get_on_a_device_whose_acpd_quit_after_samba_started_says_sharing_may_work(self) -> None:
        from timecapsulesmb.device.storage import StorageDeviceError

        serving = self.QUIT_LISTING.replace("tcapsule-ps: end", "  320 300 320 Ss 1 select 0:01.20 smbd\ntcapsule-ps: end")
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=serving):
            error, _answer = self.read(FAILED, answers=False)
        self.assertIsInstance(error, StorageDeviceError)
        self.assertEqual(error.code, "acpd_quit")
        self.assertEqual(
            str(error),
            "Apple ACPd is broken: the AirPort service on this device has quit, a bug in Apple's firmware. "
            "Sharing may work now, but until the device is unplugged it cannot be updated or restarted over the "
            "network, and AirPort Utility cannot reach it. Its disks cannot be read.",
        )

    def test_a_failed_mast_get_with_acpd_still_running_stays_broken_acpd(self) -> None:
        for name, listing in (("running", self.RUNNING_LISTING), ("unread", "")):
            with self.subTest(listing=name):
                with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing):
                    error, _answer = self.read(FAILED, answers=False)
                self.assertEqual(error.code, "acpd_broken")
                self.assertIn("is not answering", str(error))

    def test_an_acpd_that_answers_is_listed_once_for_a_stuck_disk_and_never_for_a_quit(self) -> None:
        # ACPd can still answer syUT while it waits behind a stuck disk, so the
        # listing is read for disk stalls; with none, the read is empty.
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.RUNNING_LISTING) as listing, \
                mock.patch("timecapsulesmb.device.acpd.acpd_quit") as quit_check:
            result, _answer = self.read(FAILED, answers=True)
        self.assertEqual(result.volumes, ())
        listing.assert_called_once_with(self.CONNECTION)
        quit_check.assert_not_called()

    # Apple's mount_hfs asleep on a disk buffer, as on a disk that stopped
    # answering at boot.
    STALLED_LISTING = RUNNING_LISTING.replace(
        "tcapsule-ps: end", "  421 379 39 D 127 biolock 0:00.00 mount_hfs\ntcapsule-ps: end")

    def test_a_failed_or_hung_mast_read_behind_a_stuck_disk_blames_the_disk(self) -> None:
        # Whether or not ACPd still answers syUT, a process stuck on the disk
        # is why MaSt does not come back: that is what is reported, not ACPd.
        from timecapsulesmb.device.storage import StorageDeviceError

        timeout = SshCommandTimeout("Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt")
        for outcome in (FAILED, timeout):
            for answers in (True, False):
                with self.subTest(outcome=type(outcome).__name__, answers=answers):
                    with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.STALLED_LISTING):
                        error, _answer = self.read(outcome, answers=answers)
                    self.assertIsInstance(error, StorageDeviceError)
                    self.assertEqual(error.code, "disk_not_responding")
                    self.assertTrue(str(error).startswith("A disk on the device has stopped responding"))
                    self.assertNotIn("Apple ACPd is broken", str(error))
                    self.assertEqual(
                        error.detail, "Waiting for the disk: mount_hfs (pid 421) waiting on biolock for 127+ s.")

    def test_a_failed_mast_read_behind_diskd_waiting_for_kernel_memory_names_memory(self) -> None:
        # diskd serves MaSt, so the read fails as on a disk stall; a fsck_hfs
        # waiting on the disk keeps no checker's code here, since nothing
        # waits for a repair at this point.
        memory = self.RUNNING_LISTING.replace(
            "tcapsule-ps: end", "  377 1 39 D 127 vmmapva 0:00.40 diskd\ntcapsule-ps: end")
        for answers in (True, False):
            with self.subTest(answers=answers):
                with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=memory):
                    error, _answer = self.read(FAILED, answers=answers)
                self.assertEqual(error.code, "kernel_memory_low")
                self.assertTrue(str(error).startswith("The device has run short of memory"))
                self.assertEqual(error.detail, "Waiting for kernel memory: diskd (pid 377) waiting on vmmapva for 127+ s.")
        checker = self.RUNNING_LISTING.replace(
            "tcapsule-ps: end", "  4211 4200 4200 D 127 biowait 1:12.04 fsck_hfs\ntcapsule-ps: end")
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=checker):
            error, _answer = self.read(FAILED, answers=True)
        self.assertEqual(error.code, "disk_not_responding")

    def test_a_short_disk_wait_still_leaves_the_verdict_to_acpd(self) -> None:
        # A disk read takes a moment; only one asleep for minutes is a stall.
        short = self.STALLED_LISTING.replace(" D 127 biolock", " D 3 biolock")
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=short):
            error, _answer = self.read(FAILED, answers=False)
        self.assertEqual(error.code, "acpd_broken")

    def test_a_failed_mast_get_with_a_working_acpd_is_an_empty_read(self) -> None:
        result, _answer = self.read(FAILED, answers=True)
        self.assertEqual(result.volumes, ())

    def test_a_valid_empty_mast_never_asks_acpd(self) -> None:
        result, answer = self.read(mast_text(), answers=False)
        self.assertEqual(result.volumes, ())
        answer.assert_not_called()

    def test_a_hung_mast_read_blames_acpd_only_when_syut_fails(self) -> None:
        timeout = SshCommandTimeout("Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt")
        # The session that hung, and the acp that the device ended.
        for hang in (timeout, ended_at_deadline()):
            with self.subTest(hang=hang):
                error, _answer = self.read(hang, answers=False)
                self.assertEqual(getattr(error, "code", None), "acpd_broken")
                error, _answer = self.read(hang, answers=True)
                self.assertIsInstance(error, SshCommandTimeout)

    def test_broken_acpd_stops_the_mast_retries(self) -> None:
        with mock.patch("timecapsulesmb.device.command.run_ssh", return_value=acp_ran(FAILED)) as run, \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.storage.time.sleep") as sleep:
            with self.assertRaises(Exception) as raised:
                wait_for_mast_volumes_conn(self.CONNECTION, attempts=10, delay_seconds=3)
        self.assertEqual(getattr(raised.exception, "code", None), "acpd_broken")
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()

    def mount(self, outcome, *, answers: bool):
        from timecapsulesmb.device.storage import ensure_volume_root_mounted_conn

        run = mock.Mock(side_effect=outcome) if isinstance(outcome, Exception) else mock.Mock(return_value=outcome)
        with mock.patch("timecapsulesmb.device.storage.run_ssh", run), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=answers) as answer:
            try:
                return ensure_volume_root_mounted_conn(self.CONNECTION, "/Volumes/dk2", wait_seconds=1, claims=VolumeClaims()), answer
            except Exception as exc:  # noqa: BLE001 - the test inspects what was raised
                return exc, answer

    def test_a_refused_use_volume_is_diskd_s_answer_while_acpd_works(self) -> None:
        refused = subprocess.CompletedProcess(
            ["ssh"], 1, stdout="use_volume_rcs=22,22 mounted=no use_volume_errors=-6727,-6727\n", stderr="")
        result, answer = self.mount(refused, answers=True)
        self.assertFalse(result)
        self.assertEqual(result.detail, "use_volume_rcs=22,22 mounted=no use_volume_errors=-6727,-6727")
        answer.assert_called_once_with(self.CONNECTION)
        error, _answer = self.mount(refused, answers=False)
        self.assertEqual(error.code, "acpd_broken")

    def test_a_hung_use_volume_with_a_silent_acpd_is_broken_acpd(self) -> None:
        error, _answer = self.mount(SshCommandTimeout("Timed out waiting for ssh command to finish"), answers=False)
        self.assertEqual(error.code, "acpd_broken")

    def test_a_claimed_volume_never_asks_acpd(self) -> None:
        claimed = subprocess.CompletedProcess(["ssh"], 0, stdout="use_volume_rcs=0 mounted=yes use_volume_errors=0\n", stderr="")
        result, answer = self.mount(claimed, answers=False)
        self.assertTrue(result)
        answer.assert_not_called()

    def test_a_hang_whose_syut_check_cannot_run_raises_the_hang(self) -> None:
        from timecapsulesmb.device import storage
        from timecapsulesmb.transport.errors import SshError

        timeout = SshCommandTimeout("Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt")
        lost = SshError("Connection reset by peer")
        with mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=timeout), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", side_effect=lost):
            with self.assertRaises(SshCommandTimeout) as raised:
                storage.read_mast_volumes_with_output_conn(self.CONNECTION)
        self.assertIs(raised.exception, timeout)
        self.assertIs(raised.exception.__cause__, lost)

    def test_a_syut_read_the_device_could_not_start_does_not_blame_acpd_or_the_hang(self) -> None:
        # The process list may name the cause; the refusal itself does otherwise.
        from timecapsulesmb.device.command import ProgramNotStarted
        from timecapsulesmb.transport.errors import SshCannotForkError, bare_timeout
        hang = SshCommandTimeout("Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt")
        for never_ran in (SshCannotForkError("sh: Cannot fork"), ProgramNotStarted("sh: /usr/bin/acp: permission denied")):
            for outcome in (hang, FAILED):
                for listing, code in ((self.RUNNING_LISTING, None), (self.STALLED_LISTING, "disk_not_responding"),
                                      ("sh: Cannot fork\n", "device_cannot_start_programs")):
                    with self.subTest(never_ran=type(never_ran).__name__, outcome=str(outcome)[:12], code=code), \
                            mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing):
                        error, _answer = self.read(outcome, answers=never_ran)
                        if code is None:
                            self.assertIs(error, never_ran)
                        else:
                            self.assertEqual(error.code, code)
                        # Its own guidance, not a slow connection's.
                        self.assertFalse(bare_timeout(error))

    def test_an_acp_that_fails_at_once_is_asked_again_and_is_no_timeout(self) -> None:
        from timecapsulesmb.device.storage import MAST_LIST_READS, read_mast_volumes_conn
        crash = "[1]   Segmentation fault      /bin/sh -c\n"
        for printed, status, reason in (("", 1, "acp exited with status 1: no output"), ("", 0, "no output"),
                                        (crash, 139, "acp was ended by signal 11")):
            with self.subTest(status=status), \
                    mock.patch("timecapsulesmb.device.command.run_ssh", return_value=acp_ran(printed, status)) as run, \
                    mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=True), \
                    mock.patch("timecapsulesmb.device.storage.time.sleep"):
                with self.assertRaises(Exception) as raised:
                    read_mast_volumes_conn(self.CONNECTION)
                self.assertEqual((raised.exception.code, raised.exception.detail), ("disks_unreadable", f"acp: {reason}"))
                self.assertEqual(run.call_count, MAST_LIST_READS)

    def test_one_mast_wait_asks_acpd_once(self) -> None:
        with mock.patch("timecapsulesmb.device.command.run_ssh", return_value=acp_ran(FAILED)) as run, \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=True) as answer, \
                mock.patch("timecapsulesmb.device.storage.time.sleep"):
            result = wait_for_mast_volumes_conn(self.CONNECTION, attempts=10, delay_seconds=3)
        self.assertEqual(result.volumes, ())
        self.assertEqual(run.call_count, 10)
        answer.assert_called_once_with(self.CONNECTION)

    def test_a_single_failed_mast_read_asks_acpd_at_once(self) -> None:
        # Any output without a list, not only acp's own failed-get text.
        for raw in (FAILED, "\n", mast_text(INTERNAL)[:-30]):
            with self.subTest(raw=raw):
                result, answer = self.read(raw, answers=True)
                self.assertIsNone(result.disks)
                answer.assert_called_once_with(self.CONNECTION)
                error, _answer = self.read(raw, answers=False)
                self.assertEqual(error.code, "acpd_broken")
