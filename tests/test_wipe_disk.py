"""Wipe Internal Disk: the device helpers (geometry, offsets, the wipe script,
the read-back, diskd's jobs, `gpt show`, volume names) and the flow, against
a fake device whose MaSt, process list and diskd answers each step changes."""
from __future__ import annotations

from dataclasses import replace
import functools
import itertools
import re
import shlex
import subprocess
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from tests.acp_replies import acp_key, acp_ran, ended_at_deadline, failed_get, plist, program_ran
from tests.disk_lists import (
    IDLE_PS, USB_BLANK, copies_output, found_text, list_of, listed_disk, mast_text, read_of, read_text,
)
from tests.device_ps import ps_row, stuck_stop_output
from timecapsulesmb.app.confirmations import build_confirmation
from timecapsulesmb.app.ops import OPERATION_PARAMS
from timecapsulesmb.app.recovery import recovery_for
from timecapsulesmb.app.stage_policy import stage_policy
from timecapsulesmb.checks.doctor_state import ProcessSnapshotState
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device import wipe
from timecapsulesmb.device.command import SSH_MARGIN_SECONDS, ProgramNotStarted
from timecapsulesmb.device.storage import (
    DiskdRpcReply,
    MaStDiskSnapshot,
    MaStPartitionSnapshot,
    MaStVolume,
    PayloadCopies,
    PayloadHome,
    PayloadHomeSelection,
    VolumeClaims,
    disk_size_misreported,
    seagate_disk_failed,
)
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.probe import AirportIdentityProbeResult
from timecapsulesmb.device.processes import PS_LISTING_END
from timecapsulesmb.services import storage as storage_service
from timecapsulesmb.services import wipe_disk
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.deploy import DeployDeviceError, mast_no_volume_error, select_deploy_payload_home
from timecapsulesmb.services.maintenance import SharingRestart, reboot_and_restart_sharing
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.transport import ssh as ssh_transport
from timecapsulesmb.transport.errors import (
    CANNOT_START_PROGRAMS_MESSAGE,
    SshCannotForkError,
    SshConnectionLostError,
    SshConnectTimeout,
    SshNetworkError,
)
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection


CONNECTION = SshConnection("root@10.0.0.2", "pw", "")
DISK_UUID = "8320bedd-bee1-56fc-92fb-cc47aa532c1f"
OLD_VOLUME_UUID = "105b5aa0-ebe6-5928-84d0-9b3f959fe903"
NEW_VOLUME_UUID = "31a84d4e-6e16-5f54-9692-5a6afb4ea3d9"
USB_UUID = "5c418e94-6028-5b5b-92be-ec4e27902b91"
TWO_TB = wipe.DiskGeometry(512, 3907029168, "0x200", "0xe8e088b0")


def drvctl_output(sector_size: str, sectors: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0">\n<dict>\n\t<key>disk-info</key>\n\t<dict>\n'
        "\t\t<key>geometry</key>\n\t\t<dict>\n"
        f"\t\t\t<key>sector-size</key>\n\t\t\t<integer>{sector_size}</integer>\n"
        f"\t\t\t<key>sectors-per-unit</key>\n\t\t\t<integer>{sectors}</integer>\n"
        "\t\t</dict>\n\t</dict>\n</dict>\n</plist>\n"
    )


def disk(**changes: object) -> MaStDiskSnapshot:
    base = MaStDiskSnapshot(
        "sd0", "", 1907729, True,
        (MaStPartitionSnapshot("dk2", "Data", "hfs", 1905681, 8977, 1896704, users=1, uuid=OLD_VOLUME_UUID),),
        label="Disk 1", model="WDC WD20EARS-42S0XB0", product="WD-WCC1H1064561", uuid=DISK_UUID,
    )
    return replace(base, **changes)


class SeagateRuleTests(unittest.TestCase):
    def test_an_internal_disk_at_exactly_3950_mib_is_a_failed_seagate(self) -> None:
        # The 3 TB and the 2 TB Seagate of a TC8,119 running from their ROM
        # (8,089,950 sectors), their "APPLE HDD" prefix gone.
        cases = {
            "3 TB drive": disk(size=3950, partitions=(), model="TS0300MD00 1"),
            "2 TB drive": disk(size=3950, partitions=(), model="TS0200MD00 1"),
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertTrue(seagate_disk_failed(case))

    def test_any_other_size_or_a_usb_disk_is_not(self) -> None:
        cases = {
            "one MiB under": disk(size=3949, partitions=()),
            "one MiB over": disk(size=3951, partitions=()),
            "another small size": disk(size=1000, partitions=()),
            "a real disk": disk(),
            "a USB stick sold as 4 GB": disk(builtin=False, size=3950, partitions=()),
            # The kernel finds partitions in sector 0, which the ROM cannot
            # read: a disk that lists one is readable, whatever its size, and
            # every reader of its partitions treats them as real.
            "listed with a partition": disk(size=3950),
            "unknown size": disk(size=None, partitions=()),
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertFalse(seagate_disk_failed(case))


class SeagateGuideLinkTests(unittest.TestCase):
    def test_the_guide_url_names_a_faq_heading(self) -> None:
        # GitHub's anchor for a heading: lower case, punctuation dropped,
        # spaces to hyphens. A renamed or moved heading would leave every
        # card's link landing at the top of the page.
        faq = (Path(__file__).resolve().parents[1] / "FAQ.md").read_text()
        anchors = {re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
                   for heading in re.findall(r"^#+ (.+)$", faq, re.M)}
        base, fragment = wipe.SEAGATE_FAILED_GUIDE_URL.split("#")
        self.assertEqual(base, "https://github.com/jamesyc/TimeCapsuleSMB/blob/main/FAQ.md")
        self.assertIn(fragment, anchors)
        self.assertIn(wipe.SEAGATE_FAILED_REPORTS_URL, faq)


class DiskSizeRuleTests(unittest.TestCase):
    def test_an_internal_disk_under_15_gb_with_no_partitions_is_misreported(self) -> None:
        # A drive that reports some other wrong size; a failed Seagate, which
        # also matches, is checked before it everywhere.
        self.assertTrue(disk_size_misreported(disk(size=1000, partitions=())))
        self.assertTrue(disk_size_misreported(disk(size=3950, partitions=(), model="TS0300MD00 1")))

    def test_real_disks_are_not(self) -> None:
        cases = {
            "blank USB stick under 15 GB": disk(builtin=False, size=7600, partitions=()),
            "blank full-size retail drive": disk(size=1907729, partitions=(), model="TS0200MD00-8U21B20"),
            "small internal disk with a partition": disk(size=3950),
            "internal disk at the limit": disk(size=wipe_disk_limit(), partitions=()),
            "unknown size": disk(size=None, partitions=()),
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertFalse(disk_size_misreported(case))


def wipe_disk_limit() -> int:
    from timecapsulesmb.device.storage import MISREPORTED_DISK_SIZE_LIMIT_MIB
    return MISREPORTED_DISK_SIZE_LIMIT_MIB


class DataVolumeTests(unittest.TestCase):
    def test_only_the_data_volume_marks_the_erase_done(self) -> None:
        # Apple's erase makes APconfig and APswap HFS partitions too.
        apconfig = MaStPartitionSnapshot("dk0", "APconfig", "hfs", 1024, uuid="11111111-1111-1111-1111-111111111111")
        data = MaStPartitionSnapshot("dk2", "Data", "hfs", 1903000, uuid=NEW_VOLUME_UUID)
        self.assertEqual(wipe_disk.data_volume(disk(partitions=(apconfig, data))), data)
        self.assertIsNone(wipe_disk.data_volume(disk(partitions=())))

    def test_the_dry_run_names_the_table_in_words(self) -> None:
        self.assertEqual(wipe_disk.partition_table_text(wipe.GptVerdict("apple_hfs", ("apple_hfs",))), "Apple HFS partitions.")
        self.assertEqual(wipe_disk.partition_table_text(wipe.GptVerdict("bogus_map")),
                         "AirPort Utility cannot replace this disk's partition table.")
        self.assertEqual(wipe_disk.partition_table_text(wipe.GptVerdict("unreadable")), "could not be read.")

    def test_the_disk_is_described_without_its_volumes(self) -> None:
        described = wipe_disk.describe_disk(disk(label="Disk: one"))
        self.assertEqual(described, "Disk: one (sd0, internal, 2.0 TB, WDC WD20EARS-42S0XB0)")


class DecimalSizeTests(unittest.TestCase):
    def test_sizes_read_the_way_disks_are_sold(self) -> None:
        self.assertEqual([wipe.decimal_size(mib) for mib in (3950, 1907729, 2861588, 8, 0)],
                         ["4 GB", "2.0 TB", "3.0 TB", "8 MB", "0 MB"])


class GeometryAndOffsetTests(unittest.TestCase):
    def test_drvctl_geometry_is_read_with_its_exact_text(self) -> None:
        geometry = wipe.parse_drvctl_geometry(drvctl_output("0x200", "0x1d1bfb800"))
        self.assertEqual(geometry, wipe.DiskGeometry(512, 7813969920, "0x200", "0x1d1bfb800"))

    def test_drvctl_without_a_geometry_is_none(self) -> None:
        for text in ("", "drvctl: DRVGETEVENT: Device not configured", drvctl_output("0x0", "0x10")):
            with self.subTest(text=text[:20]):
                self.assertIsNone(wipe.parse_drvctl_geometry(text))

    def test_offsets_cover_10_mib_at_each_end_in_blocks_that_divide_the_disk(self) -> None:
        cases = {
            # 2 TB WD20EARS: 3907029168 = 2^4 x odd sectors, so 8 KiB blocks.
            "2 TB": (wipe.DiskGeometry(512, 3907029168, "", ""), 8192),
            # The stock 3 TB Seagate: past 2^32 sectors.
            "3 TB": (wipe.DiskGeometry(512, 5860533168, "", ""), 8192),
            # The 4 TB USB disk on the LAN NetBSD 6 unit: a whole number of MiB.
            "4 TB": (wipe.DiskGeometry(512, 7813969920, "", ""), 1024 * 1024),
            "4096-byte sectors": (wipe.DiskGeometry(4096, 976754646, "", ""), 4096 * 2),
        }
        for name, (geometry, block) in cases.items():
            with self.subTest(name):
                offsets = wipe.wipe_offsets(geometry)
                self.assertEqual(offsets.block_size, block)
                self.assertEqual(offsets.head_count * block, wipe.WIPE_BYTES_PER_END)
                self.assertEqual(offsets.tail_count * block, wipe.WIPE_BYTES_PER_END)
                self.assertEqual((offsets.tail_seek + offsets.tail_count) * block, geometry.size_bytes)
                self.assertEqual(block % geometry.sector_size, 0)

    def test_other_sector_sizes_and_tiny_disks_are_refused(self) -> None:
        for geometry in (wipe.DiskGeometry(520, 1 << 30, "", ""), wipe.DiskGeometry(512, 1000, "", "")):
            with self.subTest(geometry=geometry):
                with self.assertRaises(ValueError):
                    wipe.wipe_offsets(geometry)


class WipeScriptTests(unittest.TestCase):
    """The script runs in sh with fakes for drvctl and dd, so the target
    check, the record counts and the report are the real ones."""

    def run_script(self, *, drvctl: str, dd_records: str | None = None, dd: str = "exit 0", drvctl_end: str = "") -> str:
        """`dd` ends each fake dd, and `drvctl_end` the fake drvctl."""
        offsets = wipe.wipe_offsets(TWO_TB)
        script = wipe.render_wipe_script("sd0", 2, TWO_TB, offsets)
        with tempfile.TemporaryDirectory() as tmp:
            fake_drvctl = Path(tmp) / "drvctl"
            fake_drvctl.write_text(f"#!/bin/sh\ncat <<'EOF'\n{drvctl}EOF\n{drvctl_end}\n")
            fake_dd = Path(tmp) / "dd"
            log = Path(tmp) / "dd.log"
            records = dd_records or '"$count"'
            fake_dd.write_text(
                "#!/bin/sh\n"
                f'echo "$*" >> {log}\n'
                'for arg; do case "$arg" in count=*) count=${arg#count=} ;; esac; done\n'
                f'echo "{records}+0 records in" >&2; echo "{records}+0 records out" >&2\n'
                f"{dd}\n"
            )
            for fake in (fake_drvctl, fake_dd):
                fake.chmod(0o755)
            script = script.replace("/sbin/drvctl", str(fake_drvctl)).replace("/bin/dd", str(fake_dd))
            proc = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)
            self.dd_calls = log.read_text().splitlines() if log.exists() else []
            return proc.stdout

    def test_both_ends_are_zeroed_on_the_raw_whole_disk_device(self) -> None:
        output = self.run_script(drvctl=drvctl_output("0x200", "0xe8e088b0"))
        offsets = wipe.wipe_offsets(TWO_TB)
        self.assertTrue(wipe.check_wipe_output(output, offsets).complete)
        self.assertEqual(self.dd_calls, [
            f"if=/dev/zero of=/dev/rsd0c bs=8192 count={offsets.head_count}",
            f"if=/dev/zero of=/dev/rsd0c bs=8192 seek={offsets.tail_seek} count={offsets.tail_count}",
        ])

    def test_a_different_disk_under_the_name_stops_before_any_write(self) -> None:
        output = self.run_script(drvctl=drvctl_output("0x200", "0x1d1bfb800"))
        self.assertEqual(wipe.check_wipe_output(output, wipe.wipe_offsets(TWO_TB)).reason, "disk_changed")
        self.assertEqual(self.dd_calls, [])

    def test_an_unreadable_geometry_counts_as_a_changed_disk(self) -> None:
        output = self.run_script(drvctl="")
        self.assertEqual(wipe.check_wipe_output(output, wipe.wipe_offsets(TWO_TB)).reason, "disk_changed")
        self.assertEqual(self.dd_calls, [])

    def test_dd_that_writes_fewer_records_with_exit_0_is_a_short_write(self) -> None:
        # NetBSD 6's dd writes nothing past the end and still exits 0.
        output = self.run_script(drvctl=drvctl_output("0x200", "0xe8e088b0"), dd_records="0")
        self.assertEqual(wipe.check_wipe_output(output, wipe.wipe_offsets(TWO_TB)).reason, "short_write")

    def test_a_failing_dd_stops_after_the_first_end(self) -> None:
        output = self.run_script(drvctl=drvctl_output("0x200", "0xe8e088b0"), dd="exit 1")
        self.assertEqual(wipe.check_wipe_output(output, wipe.wipe_offsets(TWO_TB)).reason, "write_failed")
        self.assertEqual(len(self.dd_calls), 1)

    def test_only_dd_s_own_failure_is_about_the_disk(self) -> None:
        # At either end. sh's words for a program without memory come with
        # status 2; the kernel kills a dd that it can give no more.
        for dd, reason in (("echo 'sh: /bin/dd: not enough memory' >&2; exit 2", "cannot_start"),
                           ("kill -KILL $$", "no_response"),
                           ("echo 'dd: /dev/rsd0c: Input/output error' >&2; exit 1", "write_failed")):
            for end, calls in (("head", 1), ("tail", 2)):
                with self.subTest(dd=dd, end=end):
                    output = self.run_script(drvctl=drvctl_output("0x200", "0xe8e088b0"),
                                             dd=dd if end == "head" else f'case "$*" in *seek=*) {dd} ;; esac')
                    self.assertEqual(wipe.check_wipe_output(output, wipe.wipe_offsets(TWO_TB)).reason, reason)
                    self.assertEqual(len(self.dd_calls), calls)

    def test_a_size_the_device_could_not_read_for_want_of_memory_is_no_changed_disk(self) -> None:
        output = self.run_script(drvctl="", drvctl_end="echo 'sh: /sbin/drvctl: not enough memory' >&2; exit 2")
        self.assertEqual(wipe.check_wipe_output(output, wipe.wipe_offsets(TWO_TB)).reason, "cannot_start")
        self.assertEqual(self.dd_calls, [])

    def test_sh_stops_the_script_where_it_cannot_fork(self) -> None:
        # It says so in its last line, whatever the script was at.
        offsets = wipe.wipe_offsets(TWO_TB)
        whole = self.run_script(drvctl=drvctl_output("0x200", "0xe8e088b0"))
        for at in ("tcapsule-wipe: head\n", "tcapsule-wipe: tail\n", "tcapsule-wipe: tail exit 0\n"):
            stopped = whole[:whole.index(at) + len(at)]
            with self.subTest(at=at):
                self.assertEqual(wipe.check_wipe_output(f"{stopped}sh: Cannot fork\n", offsets).reason, "cannot_start")
                self.assertEqual(wipe.check_wipe_output(stopped, offsets).reason, "no_response")
        # One before the wipe, which the stop got past, explains nothing after it.
        failed = self.run_script(drvctl=drvctl_output("0x200", "0xe8e088b0"), dd="exit 1")
        self.assertEqual(wipe.check_wipe_output(f"sh: Cannot fork\n{failed}", offsets).reason, "write_failed")

    def test_no_report_at_all_is_no_response(self) -> None:
        self.assertEqual(wipe.check_wipe_output("", wipe.wipe_offsets(TWO_TB)).reason, "no_response")


class ReadbackTests(unittest.TestCase):
    def test_only_three_full_sectors_of_zeros_pass(self) -> None:
        sector = TWO_TB.sector_size
        cases = {
            "zeros": (bytes(3 * sector), True),
            "nothing (dd past the end)": (b"", False),
            "two sectors": (bytes(2 * sector), False),
            "GPT signature left": (bytes(sector) + b"EFI PART" + bytes(2 * sector - 8), False),
            "MBR signature left": (bytes(510) + b"\x55\xaa" + bytes(2 * sector), False),
        }
        for name, (data, blank) in cases.items():
            with self.subTest(name):
                self.assertEqual(wipe.readback_is_blank(data, TWO_TB), blank)

    def test_the_read_back_reads_sectors_0_1_and_the_last(self) -> None:
        # Run against a fake dd that logs its arguments and answers with a
        # marker per read: the Mac gets both reads, in order, as one stream.
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log"
            fake_dd = Path(tmp) / "dd"
            fake_dd.write_text(
                f'#!/bin/sh\necho "$*" >> {shlex.quote(str(log))}\n'
                'case "$*" in *skip=*) printf L ;; *) printf HH ;; esac\n'
            )
            fake_dd.chmod(0o755)
            command = wipe.readback_command("sd0", 2, TWO_TB).replace("/bin/dd", str(fake_dd))
            proc = subprocess.run(["/bin/sh", "-c", command], capture_output=True)
            calls = log.read_text().splitlines()
        self.assertEqual(proc.stdout, b"HHL")
        self.assertEqual(calls, ["if=/dev/rsd0c bs=512 count=2", "if=/dev/rsd0c bs=512 skip=3907029167 count=1"])

    def test_the_read_back_says_why_either_read_failed(self) -> None:
        for dd, why in (("echo 'sh: /bin/dd: not enough memory' >&2; exit 2", "cannot_start"),
                        ("kill -KILL $$", "unfinished"),
                        ("echo 'dd: /dev/rsd0c: Input/output error' >&2; exit 1", "failed")):
            for read in ("count=2", "skip=*"):
                with self.subTest(dd=dd, read=read), tempfile.TemporaryDirectory() as tmp:
                    fake_dd = Path(tmp) / "dd"
                    fake_dd.write_text(f'#!/bin/sh\necho "2+0 records in" >&2\ncase "$*" in *{read}*) {dd} ;; esac\nprintf 00\n')
                    fake_dd.chmod(0o755)
                    command = wipe.readback_command("sd0", 2, TWO_TB).replace("/bin/dd", str(fake_dd))
                    # In a shell of its own, as over SSH: it reports the signal as a status.
                    proc = subprocess.run(["/bin/sh", "-c", f"/bin/sh -c {shlex.quote(command)}; exit $?"], capture_output=True)
                    self.assertEqual(wipe.dd_failure(proc.returncode, proc.stderr.decode()), why)
                    self.assertEqual(proc.stdout, b"" if read == "count=2" else b"00")


class DiskJobTests(unittest.TestCase):
    PS = """\
    1     0 Is   init
  339     1 Ss   diskd
  400   339 S    sh
  401   400 D    newfs_hfs
  402   339 S    umount
  500   777 S    sh
  501   500 D    gpt
  600   339 Z    fsck_hfs
  777     1 Ss   sshd
"""

    def test_only_diskds_children_and_grandchildren_count(self) -> None:
        # Our own `gpt show` (child of our sh) never looks like an erase, and a
        # zombie is not running.
        self.assertEqual(wipe.disk_jobs_in(self.PS), ("newfs_hfs", "umount"))

    def test_an_idle_device_has_no_jobs(self) -> None:
        self.assertEqual(wipe.disk_jobs_in("  339     1 Ss   diskd\n  777     1 Ss   sshd\n"), ())


class GptShowTests(unittest.TestCase):
    NOISE = "unable to open device 'rsd0c': Undefined error: 0\n"

    def test_tables_are_named_by_what_they_hold(self) -> None:
        cases = {
            "Apple layout": (
                "   start    size  index  contents\n       0       1         PMBR\n"
                "      40 2097152      1  GPT part - Apple HFS\n" + self.NOISE, "apple_hfs", ("apple_hfs",)),
            "bogus map": ("gpt: error: bogus map\n" + self.NOISE, "bogus_map", ()),
            "MBR beside a GPT": ("gpt: sd0: error: no room for the backup header\n", "bogus_map", ()),
            "APFS": ("   40  409600      1  GPT part - c12a7328-f81f-11d2-ba4b-00a0c93ec93b\n"
                     "  409640 9000000  2  GPT part - 7c3457ef-0000-11aa-aa11-00306543ecac\n", "foreign", ("efi", "apfs")),
            "Linux": ("    2048  126976      1  GPT part - 0fc63daf-8483-4772-8e79-3d69d8477de4\n", "foreign", ("linux",)),
            "Windows basic data": ("      34  262144      1  GPT part - Linux/Windows\n", "foreign", ("basic_data",)),
            "MBR only, FAT32": ("       0       1         MBR\n      63  999999      1  MBR part 12\n", "foreign", ("fat32",)),
            "blank": ("   start    size  index  contents\n       0  131072         \ngpt: : error: device doesn't contain a GPT\n",
                      "blank", ()),
            "nothing": ("", "unreadable", ()),
        }
        for name, (output, kind, formats) in cases.items():
            with self.subTest(name):
                self.assertEqual(wipe.classify_gpt_show(output), wipe.GptVerdict(kind, formats))

    def test_the_description_names_formats_users_know(self) -> None:
        self.assertEqual(wipe.gpt_verdict_description(wipe.GptVerdict("foreign", ("efi", "apfs"))),
                         "This disk is formatted as APFS.")
        self.assertEqual(wipe.gpt_verdict_description(wipe.GptVerdict("bogus_map")),
                         "AirPort Utility cannot replace this disk's partition table.")
        self.assertIsNone(wipe.gpt_verdict_description(wipe.GptVerdict("unreadable")))

    def verdict(self, answer) -> wipe.GptVerdict:
        with mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=[answer]) as run:
            verdict = wipe.read_gpt_verdict_conn(CONNECTION, "wd0")
        # The device ends one that hangs on a failing disk.
        run.assert_called_once_with(CONNECTION, mock.ANY, check=False, raise_no_answer=False, name="/sbin/gpt show wd0",
                                    timeout=wipe.GPT_SHOW_TIMEOUT_SECONDS + SSH_MARGIN_SECONDS)
        return verdict

    def test_a_listing_is_judged_whatever_gpt_s_status(self) -> None:
        for status in (0, 1):
            with self.subTest(status=status):
                self.assertEqual(self.verdict(program_ran(APPLE_SHOW, status)).kind, "apple_hfs")

    def test_a_listing_that_was_cut_short_is_not_judged(self) -> None:
        # The rows that came would say the disk is another system's, or blank.
        for part in (FOREIGN_SHOW, PMBR_SHOW):
            crashed = f"{part}[1]   Segmentation fault      /bin/sh -c\n"
            for name, answer in (("deadline", ended_at_deadline(part)), ("crash", program_ran(crashed, 139))):
                with self.subTest(name, part=part[-30:]):
                    self.assertEqual(self.verdict(answer), wipe.GptVerdict("unreadable"))

    def test_a_gpt_that_never_ran_or_answered_says_nothing_of_the_disk(self) -> None:
        for answer in (program_ran("", 127), SshCommandTimeout("gpt"), SshConnectionLostError("closed")):
            with self.subTest(answer=answer):
                self.assertEqual(self.verdict(answer), wipe.GptVerdict("unreadable"))
        # Nor does a device without memory for it, which names itself instead.
        with self.assertRaises(SshCannotForkError):
            self.verdict(program_ran("exec: /sbin/gpt: not enough memory\n", 2))


class VolumeNameTests(unittest.TestCase):
    def test_names_newfs_hfs_can_take(self) -> None:
        for name in ("Data", "AirMacディスク", "Time Machine SV", "x" * 255):
            with self.subTest(name=name):
                self.assertTrue(wipe.volume_name_allowed(name))
        for name in ('Say "hi"', "a`b", "$HOME", "back\\slash", "a:b", "line\nbreak", "", " lead", "trail ", "x" * 256):
            with self.subTest(name=name):
                self.assertFalse(wipe.volume_name_allowed(name))

    def test_the_old_name_is_kept_composed_else_data(self) -> None:
        decomposed = unicodedata.normalize("NFD", "AirMacディスク")
        self.assertEqual(wipe.erase_volume_name((decomposed,)), "AirMacディスク")
        self.assertEqual(wipe.erase_volume_name(('Say "hi"', "Backups")), "Backups")
        self.assertEqual(wipe.erase_volume_name(("a:b",)), "Data")
        self.assertEqual(wipe.erase_volume_name(()), "Data")


# a2397abe's log (TC8,119): AirPort Utility's erase of a disk whose table
# Apple's gpt rejects. gpt runs before each newfs_hfs, fails, and exits 0.
REJECTED = "gpt: error: bogus map\ngpt: unable to open device 'rwd0c': Undefined error: 0\n"
REJECTED_ERASE = (
    "2026-10-24 21:40:02 manager: diskd started\n"
    + REJECTED * 4
    + "Initialized /dev/rdk0 as a 1024 MB HFS Plus volume with a 8192k journal\n"
    + REJECTED * 2
    + "Initialized /dev/rdk1 as a 1024 MB HFS Plus volume with a 8192k journal\n"
    + REJECTED * 2
    + "Initialized /dev/rdk2 as a 464 GB HFS Plus volume with a 40960k journal\n"
    "** /dev/rdk2\n"
    "storage: claim /Volumes/dk2 attempt=1/2\n"
)
# The LAN NetBSD 4 device erased with a legacy MBR whose one partition runs to
# the last sector: `gpt create` finds no room for the backup header, so every
# add finds no GPT, and nothing is written.
NO_GPT = "gpt: rsd0c: error: no primary GPT header; run create or recover\n"
MBR_TO_END_ERASE = (
    "gpt: rsd0c: error: device doesn't contain a GPT\n"
    "gpt: rsd0c: error: no room for the backup header\n"
    + NO_GPT * 2
    + "Initialized /dev/rdk0 as a 1024 MB HFS Plus volume with a 8192k journal\n"
    + NO_GPT * 2
    + "Initialized /dev/rdk1 as a 1024 MB HFS Plus volume with a 8192k journal\n"
    + NO_GPT * 2
    + "Initialized /dev/rdk2 as a 1861 GB HFS Plus volume with a 155648k journal\n"
)
# 7d09cf7f's log: an erase that worked prints no gpt line once the old table is gone.
CLEAN_ERASE = (
    "gpt: rsd0c: error: device doesn't contain a GPT\n"
    "Initialized /dev/rdk0 as a 1024 MB HFS Plus volume with a 8192k journal\n"
    "Initialized /dev/rdk1 as a 1024 MB HFS Plus volume with a 8192k journal\n"
    "Initialized /dev/rdk2 as a 1861 GB HFS Plus volume with a 155648k journal\n"
)


def rejected_wedges(log: str) -> list[tuple[str, str | None]]:
    return [(fmt.wedge, fmt.rejected_disk) for fmt in wipe.wedge_formats(log)]


class EraseLogTests(unittest.TestCase):
    def test_every_wedge_of_a_rejected_erase_is_tied_to_its_disk(self) -> None:
        self.assertEqual(rejected_wedges(REJECTED_ERASE), [("dk0", "wd0"), ("dk1", "wd0"), ("dk2", "wd0")])

    def test_an_erase_that_worked_rejects_nothing(self) -> None:
        self.assertEqual(rejected_wedges(CLEAN_ERASE), [("dk0", None), ("dk1", None), ("dk2", None)])

    def test_an_mbr_partition_to_the_last_sector_leaves_every_wedge_in_memory(self) -> None:
        self.assertEqual(rejected_wedges(MBR_TO_END_ERASE), [("dk0", "sd0"), ("dk1", "sd0"), ("dk2", "sd0")])

    def test_a_blank_disk_erase_that_worked_is_not_rejected(self) -> None:
        # destroy finds no table; create writes one, so add and label print nothing.
        log = ("gpt: rsd0c: error: device doesn't contain a GPT\n"
               "Initialized /dev/rdk0 as a 1024 MB HFS Plus volume with a 8192k journal\n")
        self.assertEqual(rejected_wedges(log), [("dk0", None)])

    def test_another_disks_rejection_does_not_carry_into_this_erase(self) -> None:
        # sd1's table was rejected outside an erase; wd0's erase then worked.
        log = (REJECTED.replace("rwd0c", "rsd1c")
               + "gpt: rwd0c: error: device doesn't contain a GPT\n"
               + "Initialized /dev/rdk0 as a 1024 MB HFS Plus volume with a 8192k journal\n")
        self.assertEqual(rejected_wedges(log), [("dk0", None)])

    def test_another_disks_line_before_an_unnamed_rejection_does_not_hide_this_erase(self) -> None:
        # A line about sd1 from before, then wd0's erase: its first gpt run's
        # unnamed "bogus map" counts for sd1 and its "unable to open" line
        # starts over, but every later run prints the pair again.
        log = ("gpt: rsd1c: error: device doesn't contain a GPT\n" + REJECTED * 2
               + "Initialized /dev/rdk2 as a 464 GB HFS Plus volume with a 40960k journal\n")
        self.assertEqual(rejected_wedges(log), [("dk2", "wd0")])

    def test_a_rejection_without_its_disk_line_gives_no_verdict(self) -> None:
        log = "gpt: error: bogus map\nInitialized /dev/rdk2 as a 464 GB HFS Plus volume\n"
        self.assertEqual(rejected_wedges(log), [("dk2", None)])

    def test_a_failure_that_is_not_a_rejected_table_gives_no_verdict(self) -> None:
        log = "gpt: unable to open device 'rwd0c': Input/output error\nInitialized /dev/rdk2 as a 464 GB HFS Plus volume\n"
        self.assertEqual(rejected_wedges(log), [("dk2", None)])

    def test_lines_that_only_quote_gpt_do_not_count(self) -> None:
        log = ("manager: diskd said gpt: error: bogus map\n"
               "manager: gpt: unable to open device 'rwd0c'\n"
               "Initialized /dev/rdk2 as a 464 GB HFS Plus volume\n")
        self.assertEqual(rejected_wedges(log), [("dk2", None)])

    def test_a_later_erase_that_worked_clears_the_wedges(self) -> None:
        formats = wipe.wedge_formats(REJECTED_ERASE + CLEAN_ERASE.replace("rsd0c", "rwd0c"))
        self.assertEqual(wipe.in_memory_volumes((self.wd0(),), formats), ())

    def test_a_log_trimmed_after_the_first_format_still_finds_the_rest(self) -> None:
        trimmed = REJECTED_ERASE[REJECTED_ERASE.index("Initialized /dev/rdk0") + 10:]
        self.assertEqual(rejected_wedges(trimmed), [("dk1", "wd0"), ("dk2", "wd0")])

    def test_two_disks_erased_one_after_the_other_keep_their_own_verdicts(self) -> None:
        usb = CLEAN_ERASE.replace("rdk0", "rdk3").replace("rdk1", "rdk4").replace("rdk2", "rdk5")
        self.assertEqual(rejected_wedges(REJECTED_ERASE + usb)[2:],
                         [("dk2", "wd0"), ("dk3", None), ("dk4", None), ("dk5", None)])

    @staticmethod
    def wd0(*partitions: MaStPartitionSnapshot) -> MaStDiskSnapshot:
        return disk(device="wd0", partitions=partitions or (MaStPartitionSnapshot("dk2", "Data", "hfs"),))

    def test_the_volume_on_a_rejected_wedge_of_its_own_disk_is_in_memory(self) -> None:
        wd0 = self.wd0()
        self.assertEqual(wipe.in_memory_volumes((wd0,), wipe.wedge_formats(REJECTED_ERASE)),
                         ((wd0, wd0.partitions[0]),))

    def test_the_same_wedge_name_on_another_disk_is_not(self) -> None:
        # A USB disk that later took dk2 after a replug.
        usb = disk(device="sd1", builtin=False, partitions=(MaStPartitionSnapshot("dk2", "USB", "hfs"),))
        self.assertEqual(wipe.in_memory_volumes((usb,), wipe.wedge_formats(REJECTED_ERASE)), ())

    def test_a_volume_the_log_does_not_show_is_not_flagged(self) -> None:
        self.assertEqual(wipe.in_memory_volumes((self.wd0(MaStPartitionSnapshot("dk7", "Data", "hfs")),),
                                                wipe.wedge_formats(REJECTED_ERASE)), ())
        self.assertEqual(wipe.in_memory_volumes((self.wd0(),), ()), ())

    def run_reader(self, **outcome: object) -> wipe.EraseLog:
        with mock.patch.object(wipe, "run_ssh", **outcome) as run_ssh:
            log = wipe.read_erase_log_conn(CONNECTION)
        self.assertEqual(run_ssh.call_args.args[1], "/bin/cat /mnt/Memory/samba4/var/runtime.log 2>/dev/null; true")
        return log

    def test_the_reader_reads_only_the_ram_log(self) -> None:
        log = self.run_reader(return_value=subprocess.CompletedProcess([], 0, REJECTED_ERASE, ""))
        self.assertEqual(log.debug(), {"error": None, "log_bytes": len(REJECTED_ERASE),
                                       "formats": [["dk0", "wd0"], ["dk1", "wd0"], ["dk2", "wd0"]]})

    def test_no_log_reads_as_no_erases_and_an_ssh_failure_as_unknown(self) -> None:
        self.assertEqual(self.run_reader(return_value=subprocess.CompletedProcess([], 0, "", "")), wipe.EraseLog())
        log = self.run_reader(side_effect=SshCommandTimeout("timed out"))
        self.assertEqual((log.formats, log.error), ((), "timed out"))

    def test_a_dropped_session_is_unknown_not_a_log_without_erases(self) -> None:
        # The half of the log that arrived is neither parsed nor quoted.
        ended = subprocess.CompletedProcess(["ssh"], 255, REJECTED_ERASE.encode(), None)
        with mock.patch("timecapsulesmb.transport.ssh._run_ssh", return_value=ended):
            log = wipe.read_erase_log_conn(CONNECTION)
        self.assertEqual(log, wipe.EraseLog(error="The SSH connection to the device ended before the command finished."))


# The internal disk wd0 (its data volume dk2) and a USB disk sd1 (dk5).
MAST_DISKS = [
    listed_disk("wd0", True, "dk2", "AirPort Disk", info="Disk 1"),
    listed_disk("sd1", False, "dk5", "Backups", info="Disk 2"),
]
# sd1's erase, rejected the same way, formatted dk3..dk5.
REJECTED_USB_ERASE = (REJECTED_ERASE.replace("rwd0c", "rsd1c").replace("rdk2", "rdk5")
                      .replace("rdk1", "rdk4").replace("rdk0", "rdk3"))


# What `gpt show` prints on each kind of disk.
APPLE_SHOW = (  # the NetBSD 6 device's USB disk, its volumes mounted
    "       start        size  index  contents\n"
    "           0           1         PMBR\n"
    "           1           1         Pri GPT header\n"
    "           2          32         Pri GPT table\n"
    "          40      409600      1  GPT part - EFI System\n"
    "      409640  7813298096      2  GPT part - Apple HFS\n"
    "  7813969887          32         Sec GPT table\n"
    "  7813969919           1         Sec GPT header\n"
)
FOREIGN_SHOW = APPLE_SHOW.replace("Apple HFS", "Linux/Windows")
# Only the protective MBR `gpt create` writes before it finds no room for the
# backup header.
PMBR_SHOW = (
    "       start        size  index  contents\n"
    "           0           1         PMBR\n"
    "           1  3907029167         \n"
)


class InMemoryVolumeTests(unittest.TestCase):
    """Doctor and the commands that restart the device flag the volumes the
    manager's log shows were formatted on a rejected table, each confirmed by
    its disk's own table; a disk is read only when the log flags it."""

    def setUp(self) -> None:
        self.log = ""
        # What `gpt show` finds per disk: output, or an error to raise.
        self.tables: dict[str, object] = {"wd0": REJECTED, "sd1": REJECTED}
        self.mast = plist(MAST_DISKS)
        self.device_commands: list[str] = []
        for module in ("wipe", "command"):
            patcher = mock.patch(f"timecapsulesmb.device.{module}.run_ssh", side_effect=self.device)
            patcher.start()
            self.addCleanup(patcher.stop)

    def device(self, connection, command, **kwargs):
        self.device_commands.append(command)
        if command.startswith("/bin/cat "):
            if isinstance(self.log, BaseException):
                raise self.log
            return subprocess.CompletedProcess([], 0, self.log, "")
        if acp_key(command) == "MaSt":
            return acp_ran(self.mast)
        table = self.tables[re.search(r"/sbin/gpt show (\w+)", command).group(1)]
        if isinstance(table, BaseException):
            raise table
        return program_ran(table)

    def disks_read(self) -> list[str]:
        return [re.search(r"/sbin/gpt show (\w+)", command).group(1)
                for command in self.device_commands if "/sbin/gpt show" in command]

    def doctor(self, log: str, mast=MAST_DISKS):
        from types import SimpleNamespace
        from timecapsulesmb.checks import doctor_steps
        from timecapsulesmb.checks.doctor_state import DoctorSink
        self.log, self.mast = log, plist(mast)
        sink = DoctorSink(on_result=None, debug_fields={})
        doctor_steps._doctor_check_disk_health(SimpleNamespace(connection=CONNECTION),
                                               SimpleNamespace(remote_checks_enabled=True),
                                               ProcessSnapshotState(snapshot=IDLE_PS), sink)
        return [result for result in sink.results if result.status == "FAIL"], sink.debug_fields

    def test_doctor_fails_each_in_memory_volume_and_offers_the_wipe_only_for_the_internal_disk(self) -> None:
        fails, debug = self.doctor(REJECTED_ERASE + REJECTED_USB_ERASE)
        self.assertEqual([(r.details["code"], r.details["disk"], r.details["volume"]) for r in fails],
                         [("disk_volumes_in_memory", "wd0", "dk2"), ("disk_volumes_in_memory", "sd1", "dk5")])
        internal, usb = (result.message for result in fails)
        self.assertTrue(internal.startswith(
            "The volume “AirPort Disk” on the internal disk exists only until the next restart: "), internal)
        self.assertTrue(usb.startswith("The volume “Backups” on the USB disk exists only until the next restart: "), usb)
        self.assertIn("Time Machine backups included", internal)
        for message in (internal, usb):
            self.assertIn("Copy off anything you need before the device restarts.", message)
        self.assertIn("Wipe Internal Disk", internal)
        self.assertNotIn("Wipe Internal Disk", usb)
        self.assertIn("Then disconnect the disk from the device.", usb)
        self.assertIn("Disk Utility", usb)
        self.assertEqual([r.details["volume_name"] for r in fails], ["AirPort Disk", "Backups"])
        self.assertEqual((debug["erase_log"]["in_memory"], debug["erase_log"]["tables"]),
                         (["dk2", "dk5"], {"wd0": "bogus_map", "sd1": "bogus_map"}))
        # MaSt and the manager's log, then only the two flagged disks' tables.
        self.assertEqual(acp_key(self.device_commands[0]), "MaSt")
        self.assertEqual(self.device_commands[1], "/bin/cat /mnt/Memory/samba4/var/runtime.log 2>/dev/null; true")
        self.assertEqual(self.disks_read(), ["wd0", "sd1"])

    def test_doctor_passes_a_clean_erase_and_a_log_without_erases_without_reading_a_disk(self) -> None:
        for log in (CLEAN_ERASE.replace("rsd0c", "rwd0c"), "2026-10-24 21:40:02 manager: started\n", ""):
            with self.subTest(log=log[:20]):
                self.device_commands.clear()
                fails, debug = self.doctor(log)
                self.assertEqual(fails, [])
                self.assertEqual((debug["erase_log"]["in_memory"], debug["erase_log"]["tables"]), ([], {}))
                self.assertEqual(self.disks_read(), [])

    def test_doctor_reads_no_log_when_no_disk_has_an_hfs_volume(self) -> None:
        from types import SimpleNamespace
        from timecapsulesmb.checks import doctor_steps
        from timecapsulesmb.checks.doctor_state import DoctorSink
        self.mast = mast_text(USB_BLANK)
        with mock.patch.object(doctor_steps, "read_gpt_verdict_conn", return_value=wipe.GptVerdict("blank")) as table:
            doctor_steps._doctor_check_disk_health(SimpleNamespace(connection=CONNECTION),
                                                   SimpleNamespace(remote_checks_enabled=True),
                                                   ProcessSnapshotState(snapshot=IDLE_PS),
                                                   DoctorSink(on_result=None, debug_fields={}))
        table.assert_called_once()
        self.assertEqual([acp_key(command) for command in self.device_commands], ["MaSt"])

    def test_a_disk_that_now_holds_a_table_gpt_reads_is_not_in_memory(self) -> None:
        # The log is this boot's history: sd1 was erased and rejected, then
        # plugged back in after a Mac erase, or another disk took its names.
        # A rejected erase never leaves a readable table, so the log is stale.
        for table, kind in ((APPLE_SHOW, "apple_hfs"), (FOREIGN_SHOW, "foreign")):
            with self.subTest(kind=kind):
                self.tables["sd1"] = table
                fails, debug = self.doctor(REJECTED_USB_ERASE)
                self.assertEqual(fails, [])
                self.assertEqual((debug["erase_log"]["tables"], debug["erase_log"]["in_memory"]), ({"sd1": kind}, []))
                self.assertEqual(self.deploy(REJECTED_USB_ERASE, "sd1", "dk5").volume_root, "/Volumes/dk5")

    def test_a_rejected_table_left_on_the_disk_keeps_the_volume_in_memory(self) -> None:
        disks = read_of(*MAST_DISKS).disks
        cases = (
            (REJECTED, "bogus_map"),
            # The MBR-to-end case: only the protective MBR is on the disk.
            (PMBR_SHOW, "blank"),
            # The log's evidence stands.
            (SshNetworkError("ssh: connect to host 10.0.0.2 port 22: Operation timed out"), "unreadable"),
        )
        for table, kind in cases:
            with self.subTest(kind=kind):
                self.tables["sd1"] = table
                self.log = REJECTED_USB_ERASE
                check = wipe.read_in_memory_volumes_conn(CONNECTION, disks)
                self.assertEqual([(d.device, p.device) for d, p in check.flagged], [("sd1", "dk5")])
                self.assertEqual(check.tables, {"sd1": kind})

    def test_rejection_lines_left_by_an_unfinished_erase_do_not_flag_a_later_clean_one(self) -> None:
        # An erase that never reached newfs (the disk pulled, diskd killed),
        # then one that worked: a clean gpt prints nothing to start over at,
        # so the log alone ties the old rejection to the new format.
        log = REJECTED + "Initialized /dev/rdk2 as a 464 GB HFS Plus volume with a 40960k journal\n"
        disks = read_of(*MAST_DISKS).disks
        self.assertEqual([(d.device, p.device) for d, p in wipe.in_memory_volumes(disks, wipe.wedge_formats(log))],
                         [("wd0", "dk2")])
        self.tables["wd0"] = APPLE_SHOW.replace("EFI System", "Apple HFS")
        self.log = log
        self.assertEqual(wipe.read_in_memory_volumes_conn(CONNECTION, disks).flagged, ())

    def test_each_flagged_disk_is_read_once(self) -> None:
        two = [dict(MAST_DISKS[0], partitions=[{"deviceName": "dk1", "name": "Spare", "format": "hfs", "uuid": bytes(range(16))},
                                               {"deviceName": "dk2", "name": "AirPort Disk", "format": "hfs"}])]
        fails, _debug = self.doctor(REJECTED_ERASE, mast=two)
        self.assertEqual([r.details["volume"] for r in fails], ["dk1", "dk2"])
        self.assertEqual(self.disks_read(), ["wd0"])

    def deploy(self, log: str, payload_disk: str = "wd0", payload_wedge: str = "dk2", *, mounted: bool = True):
        self.log = log
        volume = MaStVolume(payload_disk, payload_wedge, f"/Volumes/{payload_wedge}", "Data", "", payload_disk == "wd0",
                            "hfs")
        home = PayloadHome(volume.volume_root, volume.device_path, ".samba4")
        fields: dict[str, object] = {}
        self.fields = fields
        self.select = mock.Mock(return_value=PayloadHomeSelection(home, ()))
        for no_install in (
            mock.patch("timecapsulesmb.services.deploy.read_payload_copies_conn", return_value=PayloadCopies()),
            mock.patch("timecapsulesmb.device.probe.read_active_smb_conf_conn", return_value=""),
        ):
            no_install.start()
            self.addCleanup(no_install.stop)
        disks = MAST_DISKS if mounted else [
            {**item, "partitions": [{**part, "uuid": b""} for part in item["partitions"]]} for item in MAST_DISKS]
        with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=list_of(*disks)), \
                mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", self.select):
            return select_deploy_payload_home(
                CONNECTION,
                dry_run=False,
                payload_dir_name=".samba4",
                mount_wait_seconds=1,
                callbacks=OperationCallbacks(update_fields=fields.update),
                claims=VolumeClaims(),
            ).payload_home

    def test_deploy_stops_before_choosing_a_volume_while_any_volume_is_in_memory(self) -> None:
        # Deploy ends with a restart, which would take the volume and what is
        # on it even when the install goes to another disk.
        cases = (
            (REJECTED_ERASE, "wd0", "dk2", ErrorCode.DISK_VOLUMES_IN_MEMORY, "“AirPort Disk” on the internal",
             "dk2 on wd0"),
            (REJECTED_USB_ERASE, "sd1", "dk5", ErrorCode.USB_DISK_VOLUMES_IN_MEMORY, "“Backups” on the USB",
             "dk5 on sd1"),
            (REJECTED_USB_ERASE, "wd0", "dk2", ErrorCode.USB_DISK_VOLUMES_IN_MEMORY, "“Backups” on the USB",
             "dk5 on sd1"),
            # Both: the internal disk's, whose recovery is the Wipe button.
            (REJECTED_USB_ERASE + REJECTED_ERASE, "sd1", "dk5", ErrorCode.DISK_VOLUMES_IN_MEMORY,
             "“AirPort Disk” on the internal", "dk2 on wd0"),
        )
        for log, disk_name, wedge, code, volume, where in cases:
            with self.subTest(code=code, payload=wedge), self.assertRaises(DeployDeviceError) as raised:
                self.deploy(log, disk_name, wedge)
            self.assertEqual((raised.exception.code, raised.exception.detail), (code, where))
            self.assertTrue(raised.exception.message.startswith(f"The volume {volume} disk exists only until the "
                                                                "next restart"), raised.exception.message)
            self.assertTrue(raised.exception.message.endswith(
                "This restarts the device, so it stopped before changing anything."))
            # Nothing claimed from diskd, waited for or written.
            self.select.assert_not_called()

    def test_a_volume_without_a_name_is_named_by_its_wedge(self) -> None:
        # diskd may list a volume it has not mounted yet without its name.
        unnamed = [dict(MAST_DISKS[0], partitions=[{"deviceName": "dk2", "name": "", "format": "hfs"}])]
        fails, _debug = self.doctor(REJECTED_ERASE, mast=unnamed)
        self.assertTrue(fails[0].message.startswith("The volume “dk2” on the internal disk "), fails[0].message)

    def test_deploy_stops_on_an_in_memory_volume_that_is_not_mounted_yet(self) -> None:
        with self.assertRaises(DeployDeviceError) as raised:
            self.deploy(REJECTED_ERASE, mounted=False)
        self.assertEqual(raised.exception.code, ErrorCode.DISK_VOLUMES_IN_MEMORY)

    def test_deploy_goes_on_after_a_clean_erase_or_none_and_reports_what_it_read(self) -> None:
        for log, formats in ((CLEAN_ERASE.replace("rsd0c", "rwd0c"), 3), ("", 0)):
            with self.subTest(log=log[:20]):
                home = self.deploy(log)
                self.assertEqual(home.volume_root, "/Volumes/dk2")
                self.select.assert_called_once()
                # On the finished event, which a deploy that goes on also sends.
                erase_log = self.fields["erase_log"]
                self.assertEqual((len(erase_log["formats"]), erase_log["in_memory"], erase_log["error"],
                                  erase_log["tables"]), (formats, [], None, {}))

    def guard(self, **kwargs):
        fields: dict[str, object] = {}
        self.fields = fields
        return storage_service.require_no_in_memory_volumes(
            CONNECTION, OperationCallbacks(update_fields=fields.update), **kwargs)

    def list_answers(self, *answers):
        """What MaSt answers each time it is asked."""
        return mock.patch("timecapsulesmb.device.storage.read_mast_volumes_with_output_conn", side_effect=[
            answer if isinstance(answer, BaseException) else read_text(answer) for answer in answers])

    def test_the_restart_guard_reads_the_disk_list_itself_and_asks_again(self) -> None:
        raw = mast_text(*MAST_DISKS)
        self.log = REJECTED_ERASE
        for answers in ((raw,), ("", raw), ("", "", raw)):
            with self.subTest(answers=len(answers)), self.list_answers(*answers), \
                    mock.patch("timecapsulesmb.device.storage.time.sleep"), self.assertRaises(DeviceError) as raised:
                self.guard()
            self.assertEqual(raised.exception.code, ErrorCode.DISK_VOLUMES_IN_MEMORY)
            self.assertEqual(self.fields["erase_log"]["in_memory"], ["dk2"])
            self.assertNotIn("disk_list_error", self.fields["erase_log"])

    def test_without_a_disk_list_the_log_in_ram_still_stops_a_restart(self) -> None:
        no_list = failed_get("MaSt")
        silent = SshNetworkError("ssh: connect to host 10.0.0.2: No route to host")
        lost = SshNetworkError("ssh: connect to host 10.0.0.2 port 22: Operation timed out")
        internal, usb = ErrorCode.DISK_VOLUMES_IN_MEMORY, ErrorCode.USB_DISK_VOLUMES_IN_MEMORY
        cases = (
            # name, the log, the disks' tables, the refusal
            ("no erase", "2026-10-24 21:40:02 manager: started\n", {}, None),
            ("a clean erase", CLEAN_ERASE, {}, None),
            ("a log that cannot be read", lost, {}, None),
            ("the internal disk's erase", REJECTED_ERASE, {"wd0": REJECTED}, internal),
            ("a USB disk's erase", REJECTED_USB_ERASE, {"sd1": PMBR_SHOW}, usb),
            ("both", REJECTED_USB_ERASE + REJECTED_ERASE, {"wd0": REJECTED, "sd1": REJECTED}, internal),
            ("the disk was erased on a Mac since", REJECTED_USB_ERASE, {"sd1": APPLE_SHOW}, None),
            # A disk that is gone has nothing left to lose, and would keep
            # every command from restarting the device.
            ("the disk is unplugged", REJECTED_USB_ERASE, {"sd1": lost}, None),
        )
        for (name, log, tables, code), answers in itertools.product(cases, ((no_list,) * 3, (silent,))):
            with self.subTest(name, listing=answers[0]), self.list_answers(*answers), \
                    mock.patch("timecapsulesmb.device.storage.time.sleep"):
                self.log, self.tables = log, tables
                try:
                    self.guard()
                    error = None
                except DeviceError as refused:
                    error = refused
                self.assertEqual(error and error.code, code)
                self.assertTrue(str(self.fields["erase_log"]["disk_list_error"]).startswith("MaSt: "))
                if error is not None:
                    self.assertIn("exists only until the next restart", str(error))

    def test_the_restart_guard_reads_nothing_when_no_disk_has_a_volume(self) -> None:
        self.log = REJECTED_ERASE
        bare = read_of(dict(MAST_DISKS[0], partitions=[])).disks
        self.guard(disks=bare)
        self.assertEqual(self.device_commands, [])

    def test_the_wipe_refuses_only_usb_volumes_in_memory(self) -> None:
        disks = read_of(*MAST_DISKS).disks
        error = functools.partial(wipe_disk.WipeDiskError, reason="volumes_in_memory")
        self.log = REJECTED_ERASE
        self.guard(disks=disks, usb_only=True, error=error)
        self.log = REJECTED_ERASE + REJECTED_USB_ERASE
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.guard(disks=disks, usb_only=True, error=error)
        self.assertEqual((raised.exception.code, raised.exception.reason, raised.exception.detail),
                         (ErrorCode.USB_DISK_VOLUMES_IN_MEMORY, "volumes_in_memory", "dk5 on sd1"))

    def test_doctor_leaves_out_the_install_advice_beside_an_in_memory_volume(self) -> None:
        from types import SimpleNamespace
        from timecapsulesmb.checks import doctor_steps
        from timecapsulesmb.checks.doctor_state import DoctorSink
        from timecapsulesmb.checks.internal_disk import InternalDiskCheck
        from timecapsulesmb.device.probe import DISK_PAYLOAD_PROBLEMS
        from timecapsulesmb.checks.doctor import CheckResult
        missing = next(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.token == "payload=missing")
        damaged = next(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.token == "payload=damaged")
        in_memory = CheckResult("FAIL", "in memory", {"code": "disk_volumes_in_memory"})
        for problem, others, shown in ((missing, [in_memory], False), (missing, [], True), (damaged, [in_memory], True)):
            with self.subTest(problem=problem.code, in_memory=bool(others)):
                sink = DoctorSink(on_result=None, debug_fields={})
                for result in others:
                    sink.add(result)
                manager = SimpleNamespace(payload_problems=(problem,))
                internal = InternalDiskCheck(mock.Mock(), sink)
                self.assertTrue(doctor_steps._doctor_check_disk_payload(manager, internal, sink).stop)
                self.assertEqual(any(r.details.get("code") == problem.code for r in sink.results), shown)

    def test_every_restarting_command_gets_the_same_recovery_with_the_wipe_only_for_the_internal_disk(self) -> None:
        from timecapsulesmb.app.recovery import cli_steps, recovery_for
        for operation in ("deploy", "fsck", "uninstall", "wipe_disk"):
            with self.subTest(operation=operation):
                internal = recovery_for(operation, ErrorCode.DISK_VOLUMES_IN_MEMORY)
                usb = recovery_for(operation, ErrorCode.USB_DISK_VOLUMES_IN_MEMORY)
                self.assertEqual((internal["action_ids"], usb["action_ids"]), (["wipe_disk"], []))
                self.assertIn("This restarts the device", internal["message"])
                self.assertIn("disconnect the disk from the device", " ".join(usb["actions"]))
                self.assertIn("Disk Utility", " ".join(usb["actions"]))
                self.assertIn("`tcapsule wipe-internal-disk`",
                              " ".join(cli_steps(operation, ErrorCode.DISK_VOLUMES_IN_MEMORY)))


def ps_listing(jobs: tuple[str, ...] | None, *, under: str = "diskd", first_pid: int = 400, stuck: bool = False) -> str:
    """A process listing (acpd.read_processes) with `jobs` running under
    `under`, or asleep on the disk for minutes with `stuck`; empty, as when ps
    does not answer, for None."""
    if jobs is None:
        return ""
    rows = [
        ps_row(1, "init", ppid=0, stat="Is"),
        ps_row(339, "diskd", stat="Ss"),
        ps_row(777, "sshd", stat="Ss"),
        ps_row(780, "sh", ppid=777, stat="Ss"),
    ]
    parent = 339 if under == "diskd" else 780
    state = {"stat": "D", "sl": 127, "wchan": stuck if isinstance(stuck, str) else "biowait"} if stuck else {}
    rows += [ps_row(first_pid + index, job, ppid=parent, **state) for index, job in enumerate(jobs)]
    return "\n".join((*rows, PS_LISTING_END))


class FakeDevice:
    """MaSt, diskd's jobs and RPC answers, the wipe script and the read-back,
    as one device the flow talks to. Each list is consumed in order; the last
    entry repeats."""

    def __init__(self) -> None:
        self.before = (disk(),)
        self.after = (disk(partitions=(MaStPartitionSnapshot("dk2", "Data", "hfs", uuid=NEW_VOLUME_UUID),)),)
        self.disks_reads: list[tuple[MaStDiskSnapshot, ...]] = []
        self.jobs: list[tuple[str, ...] | None] = [()]
        # Whether those jobs are asleep on the disk for minutes.
        self.jobs_stuck = False
        self.wait_jobs: list[tuple[str, ...] | None] = [()]
        self.probe = DiskdRpcReply(0, -6705, None)
        self.erase = DiskdRpcReply(0, 0, None)
        self.wipe_output: str | None = None
        self.wipe_returncode = 0
        self.readback = bytes(3 * TWO_TB.sector_size)
        # The readback's exit status: dd's, or ssh's 255 for a dropped session.
        self.readback_returncode = 0
        self.readback_stderr = b""
        self.mast_after_erase: list[object] = []
        self.calls: list[str] = []
        self.erased = False
        self.now = 0.0
        # disks_with_apple_labels' answer per check (the last repeats), and
        # what it was asked.
        self.labelled: list[dict[str, str]] = [{}]
        self.label_checks: list[tuple[tuple[str, ...], str, int]] = []

    def plan(self, **changes: object) -> wipe_disk.WipePlan:
        offsets = wipe.wipe_offsets(TWO_TB)
        base = wipe_disk.WipePlan(disk(), TWO_TB, offsets, 2, "Data", wipe.GptVerdict("apple_hfs", ("apple_hfs",)), False)
        return replace(base, **changes)

    def _next(self, values: list):
        return values.pop(0) if len(values) > 1 else values[0]

    def apple_labels(self, _connection, disks, target, raw_partition):
        self.calls.append("labels")
        self.label_checks.append((tuple(item.device for item in disks), target.device, raw_partition))
        others = tuple(item.device for item in disks if item.device != target.device)
        return wipe_disk.OtherDisks(others, self._next(self.labelled))

    def read_disks(self, _connection):
        self.calls.append("read_disks")
        return self.after if self.erased else (self._next(self.disks_reads) if self.disks_reads else self.before)

    def disk_jobs(self, _connection):
        self.calls.append("jobs")
        return self._next(self.wait_jobs if self.erased else self.jobs)

    def processes(self, _connection):
        """The process listing the disk-job check reads before the wipe."""
        self.calls.append("jobs")
        return ps_listing(self._next(self.jobs), stuck=self.jobs_stuck)

    def rpc(self, _connection, name, *arguments, timeout=30):
        method = arguments[-1]
        self.calls.append(f"rpc {name} {method}")
        if method == "method:i:9":
            return self.probe
        reply = self.erase
        if isinstance(reply, BaseException):
            self.erased = getattr(self, "erased_on_timeout", False)
            raise reply
        self.erased = reply.status == 0
        return reply

    def run_ssh(self, _connection, command, **_kwargs):
        script = shlex.split(command)[2] if command.startswith("/bin/sh -c ") else command
        if "if=/dev/zero" in script:
            self.calls.append("wipe")
            if self.wipe_output is None:
                offsets = wipe.wipe_offsets(TWO_TB)
                self.wipe_output = "".join(
                    f"{wipe.WIPE_LINE_PREFIX}{end}\n{count}+0 records out\n{wipe.WIPE_LINE_PREFIX}{end} exit 0\n"
                    for end, count in (("head", offsets.head_count), ("tail", offsets.tail_count))
                ) + wipe.WIPE_DONE_LINE + "\n"
            if isinstance(self.wipe_output, BaseException):
                raise self.wipe_output
            return subprocess.CompletedProcess(command, self.wipe_returncode, self.wipe_output, "")
        if acp_key(script) == "MaSt":
            self.calls.append("mast")
            answer = self._next(self.mast_after_erase) if self.mast_after_erase else mast_xml(self.after)
            if isinstance(answer, BaseException):
                raise answer
            return acp_ran(answer) if isinstance(answer, str) else answer
        raise AssertionError(f"unexpected command {command}")

    def capture(self, _connection, command, **_kwargs):
        self.calls.append("readback")
        if isinstance(self.readback, BaseException):
            raise self.readback
        ran = subprocess.CompletedProcess(command, self.readback_returncode, self.readback, self.readback_stderr)
        with mock.patch.object(ssh_transport, "_run_ssh", return_value=ran):
            return ssh_transport.run_ssh_input(_connection, command, **_kwargs)

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def reboot(self, connection, *, wait, netbsd4_autostart, callbacks, after_reboot=None):
        self.calls.append(f"reboot autostart={netbsd4_autostart}")
        if after_reboot is not None:
            after_reboot(connection)
        return SharingRestart(connection)

    def patches(self):
        return (
            mock.patch.object(wipe_disk, "read_disks_conn", side_effect=self.read_disks),
            mock.patch.object(wipe_disk, "disk_jobs_conn", side_effect=self.disk_jobs),
            mock.patch("timecapsulesmb.device.acpd.read_processes", side_effect=self.processes),
            mock.patch("timecapsulesmb.device.acpd.pause"),
            mock.patch.object(wipe_disk, "diskd_rpc_conn", side_effect=self.rpc),
            mock.patch.object(wipe_disk, "run_ssh", side_effect=self.run_ssh),
            mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=self.run_ssh),
            mock.patch.object(wipe_disk, "run_ssh_input", side_effect=self.capture),
            mock.patch.object(wipe_disk, "reboot_and_restart_sharing", side_effect=self.reboot),
            mock.patch.object(wipe_disk, "disks_with_apple_labels", side_effect=self.apple_labels),
        )

    def run(self, plan: wipe_disk.WipePlan | None = None, *, autostart: bool | None = False,
            callbacks: OperationCallbacks | None = None) -> wipe_disk.WipeOutcome:
        patches = self.patches()
        for patch in patches:
            patch.start()
        try:
            return wipe_disk.run_wipe(
                CONNECTION, plan or self.plan(), netbsd4_autostart=autostart, callbacks=callbacks or OperationCallbacks(),
                clock=self.clock, sleep=self.sleep,
            )
        finally:
            for patch in patches:
                patch.stop()


def mast_xml(disks: tuple[MaStDiskSnapshot, ...]) -> str:
    import plistlib
    import uuid as uuidlib
    return plistlib.dumps([{
        "deviceName": item.device, "builtin": item.builtin, "size": item.size_mib or 0, "blockSize": 512,
        "uuid": uuidlib.UUID(item.uuid).bytes,
        "partitions": [{"deviceName": p.device, "name": p.name, "format": p.format, "uuid": uuidlib.UUID(p.uuid).bytes}
                       for p in item.partitions],
        **({"softDisconnected": item.soft_disconnected} if item.soft_disconnected is not None else {}),
    } for item in disks]).decode()


class RunWipeTests(unittest.TestCase):
    def test_a_wipe_probes_after_the_identity_check_then_wipes_reads_back_erases_and_reboots(self) -> None:
        device = FakeDevice()
        outcome = device.run()
        self.assertEqual(outcome.new_volume_uuid, NEW_VOLUME_UUID)
        order = [call for call in device.calls if call in (
            "read_disks", "rpc eraseDisk method:i:9", "wipe", "readback", "rpc eraseDisk method:i:0")
            or call.startswith("reboot")]
        self.assertEqual(order[:5], ["read_disks", "rpc eraseDisk method:i:9", "wipe", "readback", "rpc eraseDisk method:i:0"])
        # The other disks are checked once after the confirmation, before
        # anything is written, and not again (a later refusal would leave the
        # internal disk cleared).
        self.assertEqual(len(device.label_checks), 1)
        self.assertLess(device.calls.index("labels"), device.calls.index("wipe"))
        # The disk held no Samba files and another one does: sharing restarts
        # as fsck restarts it, and the new volume is checked after the reboot.
        self.assertIn("reboot autostart=False", device.calls)
        self.assertEqual(device.calls[-1], "read_disks")

    def test_after_wiping_the_samba_disk_nothing_is_started_and_install_comes_next(self) -> None:
        device = FakeDevice()
        outcome = device.run(device.plan(offer_install=True), autostart=False)
        self.assertTrue(outcome.offer_install)
        self.assertIn("reboot autostart=None", device.calls)

    def test_a_disk_with_apple_labels_plugged_in_since_the_confirmation_refuses_the_wipe(self) -> None:
        device = FakeDevice()
        device.before = (disk(), disk(device="sd1", builtin=False, uuid=USB_UUID))
        device.labelled = [{"sd1": "apple_labels"}]
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.WIPE_DISK_OTHER_DISK, "other_disk"))
        self.assertEqual(raised.exception.detail, "sd1: apple_labels")
        self.assertEqual(device.label_checks, [(("sd0", "sd1"), "sd0", 2)])
        self.assertNotIn("rpc eraseDisk method:i:9", device.calls)
        self.assertNotIn("wipe", device.calls)

    def test_a_usb_disk_without_apple_labels_does_not_stop_the_wipe(self) -> None:
        # Its wedges carry other names, so the erase's own wedges are created
        # under Apple's names and the kernel returns the internal disk's.
        device = FakeDevice()
        device.before = (disk(), disk(device="sd1", builtin=False, uuid=USB_UUID))
        outcome = device.run()
        self.assertEqual(outcome.new_volume_uuid, NEW_VOLUME_UUID)
        # Checked after the confirmation, before anything is asked of diskd.
        self.assertLess(device.calls.index("labels"), device.calls.index("rpc eraseDisk method:i:9"))

    def test_a_disk_that_changed_since_the_confirmation_is_left_alone(self) -> None:
        device = FakeDevice()
        device.before = (disk(uuid="00000000-0000-0000-0000-000000000009"),)
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.WIPE_DISK_CHANGED, "identity_changed"))
        self.assertNotIn("rpc eraseDisk method:i:9", device.calls)

    def test_a_running_erase_stops_before_anything_is_stopped(self) -> None:
        # diskd's own jobs (on any disk: they name none), or diskd saying it
        # is busy (a secure erase from AirPort Utility, which can take hours,
        # has its own code).
        cases = (
            (("newfs_hfs",), DiskdRpcReply(0, -6705, None), ErrorCode.WIPE_DISK_JOB_RUNNING),
            ((), DiskdRpcReply(0, -6721, None), ErrorCode.WIPE_DISK_BUSY),
        )
        for jobs, probe, code in cases:
            with self.subTest(jobs=jobs, status=probe.status):
                device = FakeDevice()
                device.jobs, device.probe = [jobs], probe
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run()
                self.assertEqual(raised.exception.code, code)
                self.assertNotIn("wipe", device.calls)
                # Nothing was written, so nothing claims the table is gone.
                self.assertNotIn(wipe_disk.ERASE_TABLE_CLEARED, str(raised.exception))

    def test_a_format_stuck_on_the_disk_after_the_prompts_stops_the_wipe(self) -> None:
        # The CLI's prompts can take minutes, and no preflight runs after
        # them: the disk is reported here, not left out as the preflight's
        # caller would report it.
        from timecapsulesmb.device.held_up import DISK_NOT_RESPONDING_MESSAGE
        for job, code in (("newfs_hfs", ErrorCode.DISK_NOT_RESPONDING), ("fsck_hfs", ErrorCode.DISK_CHECK_NOT_RESPONDING)):
            with self.subTest(job=job):
                device = FakeDevice()
                device.jobs, device.jobs_stuck = [(job,)], True
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run()
                error = raised.exception
                self.assertEqual((error.code, error.reason), (code, "disk_stalled"))
                self.assertTrue(error.message.startswith(DISK_NOT_RESPONDING_MESSAGE))
                self.assertEqual(error.detail, f"Waiting for the disk: {job} (pid 400) waiting on biowait for 127+ s.")
                self.assertNotIn("wipe", device.calls)
                self.assertNotIn("rpc eraseDisk method:i:9", device.calls)

    def test_a_process_waiting_for_kernel_memory_after_the_prompts_stops_the_wipe_in_its_own_words(self) -> None:
        # A format holds up the disk; an smbd holds up the stop of Samba,
        # which no signal ends while it waits. Either stops the wipe before
        # anything is written.
        from timecapsulesmb.device.held_up import KERNEL_MEMORY_LOW_MESSAGE
        for job in ("newfs_hfs", "smbd"):
            with self.subTest(job=job):
                device = FakeDevice()
                device.jobs, device.jobs_stuck = [(job,)], "vmmapva"
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run()
                error = raised.exception
                self.assertEqual((error.code, error.reason), (ErrorCode.KERNEL_MEMORY_LOW, "disk_stalled"))
                self.assertEqual(error.message, f"{KERNEL_MEMORY_LOW_MESSAGE} Nothing was changed.")
                self.assertEqual(error.detail, f"Waiting for kernel memory: {job} (pid 400) waiting on vmmapva for 127+ s.")
                self.assertNotIn("wipe", device.calls)
                self.assertNotIn("rpc eraseDisk method:i:9", device.calls)

    def test_a_probe_that_started_an_erase_is_reported_as_not_accepted(self) -> None:
        # A diskd that skipped the method check would answer 0; nothing of
        # ours has been stopped or written, and the guidance offers AirPort
        # Utility's own erase as the way out.
        from timecapsulesmb.app.recovery import recovery_for
        device = FakeDevice()
        device.probe = DiskdRpcReply(0, 0, None)
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        self.assertEqual((raised.exception.code, raised.exception.reason),
                         (ErrorCode.WIPE_DISK_RESTART_NEEDED, "probe_unexpected"))
        self.assertNotIn("wipe", device.calls)
        steps = recovery_for("wipe-disk", ErrorCode.WIPE_DISK_RESTART_NEEDED)["actions"]
        self.assertEqual(steps[-1], "If it still does not start, try “Erase Disk” in AirPort Utility instead.")

    def test_an_unanswered_erase_with_acpd_silent_asks_for_an_unplug_and_requests_no_reboot(self) -> None:
        from timecapsulesmb.app.recovery import recovery_for
        from timecapsulesmb.device.storage import StorageDeviceError
        for jobs, still in (((), False), (("newfs_hfs",), True)):
            with self.subTest(jobs=jobs):
                device = FakeDevice()
                device.erase = SshCommandTimeout("acp rpc")
                device.wait_jobs = [jobs]
                silent = StorageDeviceError("Apple ACPd is broken. Its disks cannot be read.", code=ErrorCode.ACPD_BROKEN)
                with mock.patch.object(wipe_disk, "raise_if_acpd_silent", side_effect=silent):
                    device.erased_on_timeout = bool(jobs)
                    with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                        device.run()
                self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.ACPD_BROKEN, "acpd_silent"))
                self.assertIn("partition table was already cleared", str(raised.exception))
                self.assertEqual("still formatting" in str(raised.exception), still)
                self.assertFalse(any(call.startswith("reboot") for call in device.calls))
        recovery = recovery_for("wipe-disk", ErrorCode.ACPD_BROKEN, stage="erase_disk")
        self.assertEqual(recovery["actions"][0], "If the device is still formatting the disk, wait until it finishes.")

    def test_an_unanswered_erase_behind_a_stuck_disk_blames_the_disk_and_requests_no_reboot(self) -> None:
        # ACPd waits behind a process stuck on the disk: the disk's verdict and
        # its stuck processes reach the user, not "Apple ACPd is broken".
        from timecapsulesmb.app.recovery import recovery_for
        from timecapsulesmb.device.held_up import DISK_NOT_RESPONDING_MESSAGE
        from timecapsulesmb.device.storage import StorageDeviceError
        facts = "Waiting for the disk: newfs_hfs (pid 612) waiting on biowait for 127+ s."
        for jobs, still in (((), False), (("newfs_hfs",), True)):
            with self.subTest(jobs=jobs):
                device = FakeDevice()
                device.erase = SshCommandTimeout("acp rpc")
                device.wait_jobs = [jobs]
                stalled = StorageDeviceError(DISK_NOT_RESPONDING_MESSAGE, code=ErrorCode.DISK_NOT_RESPONDING, detail=facts)
                with mock.patch.object(wipe_disk, "raise_if_acpd_silent", side_effect=stalled):
                    device.erased_on_timeout = bool(jobs)
                    with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                        device.run()
                error = raised.exception
                self.assertEqual((error.code, error.reason), (ErrorCode.DISK_NOT_RESPONDING, "disk_stalled"))
                self.assertTrue(error.message.startswith(DISK_NOT_RESPONDING_MESSAGE))
                self.assertIn("partition table was already cleared", error.message)
                self.assertEqual("still formatting" in error.message, still)
                self.assertNotIn("Apple ACPd is broken", str(error))
                self.assertEqual(error.detail, facts)
                self.assertFalse(any(call.startswith("reboot") for call in device.calls))
        recovery = recovery_for("wipe-disk", ErrorCode.DISK_NOT_RESPONDING, stage="erase_disk")
        self.assertEqual(recovery["title"], "The disk stopped responding during the wipe")
        self.assertEqual(recovery["actions"][0], "If the device is still formatting the disk, wait until it finishes.")
        # A disk wait is not proof of a failing disk: only "may".
        self.assertEqual(recovery["actions"][-1], "If the disk stops responding again, it may be failing: replace the disk.")

    def test_an_unanswered_erase_behind_a_process_waiting_for_kernel_memory_keeps_that_code(self) -> None:
        # Not "Apple ACPd is broken", and not the disk's card either, which
        # would say the disk may be failing. Its card is the stage's: the
        # table is cleared and ACPd did not answer, so the unplug, with no
        # AirPort Utility restart, then the wipe again.
        from timecapsulesmb.app.recovery import recovery_for
        from timecapsulesmb.device.held_up import KERNEL_MEMORY_LOW_MESSAGE
        from timecapsulesmb.device.storage import StorageDeviceError
        facts = "Waiting for kernel memory: diskd (pid 339) waiting on vmmapva for 127+ s."
        device = FakeDevice()
        device.erase = SshCommandTimeout("acp rpc")
        device.wait_jobs = [()]
        stalled = StorageDeviceError(KERNEL_MEMORY_LOW_MESSAGE, code=ErrorCode.KERNEL_MEMORY_LOW, detail=facts)
        with mock.patch.object(wipe_disk, "raise_if_acpd_silent", side_effect=stalled):
            with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                device.run()
        error = raised.exception
        self.assertEqual((error.code, error.reason), (ErrorCode.KERNEL_MEMORY_LOW, "disk_stalled"))
        self.assertTrue(error.message.startswith(KERNEL_MEMORY_LOW_MESSAGE))
        self.assertIn("partition table was already cleared", error.message)
        self.assertEqual(error.detail, facts)
        self.assertFalse(any(call.startswith("reboot") for call in device.calls))
        recovery = recovery_for("wipe-disk", ErrorCode.KERNEL_MEMORY_LOW, stage="erase_disk")
        self.assertEqual(recovery["title"], "The device ran short of memory during the wipe")
        self.assertIn("partition table was cleared", recovery["message"])
        self.assertEqual(recovery["actions"], [
            "If the device is still formatting the disk, wait until it finishes.",
            "Unplug the device, wait 10 seconds and plug it back in.",
            "Wait 2 minutes for the device to start up, then run “Wipe Internal Disk” again.",
        ])
        # The same code before the erase keeps the general card: ACPd was not
        # read there, so AirPort Utility's restart may still work.
        self.assertEqual(recovery_for("wipe-disk", ErrorCode.KERNEL_MEMORY_LOW)["title"],
                         "The device has run short of memory")

    def test_an_unanswered_erase_with_acpd_answering_waits_for_diskd(self) -> None:
        device = FakeDevice()
        device.erase = SshCommandTimeout("acp rpc")
        device.erased_on_timeout = True
        with mock.patch.object(wipe_disk, "raise_if_acpd_silent", return_value=None):
            outcome = device.run()
        self.assertEqual(outcome.new_volume_uuid, NEW_VOLUME_UUID)

    def test_an_erase_that_never_started_says_so_and_restarts_the_device_at_once(self) -> None:
        # diskd was asked nothing: there is no erase to wait for, and none that
        # a restart could cut short.
        for never_ran in (SshCannotForkError("sh: Cannot fork"), ProgramNotStarted("sh: /usr/bin/acp: permission denied")):
            with self.subTest(type(never_ran).__name__):
                device = FakeDevice()
                device.erase = never_ran
                fields: dict[str, object] = {}
                with mock.patch.object(wipe_disk, "raise_if_acpd_silent") as asked, \
                        self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run(callbacks=OperationCallbacks(update_fields=fields.update))
                error = raised.exception
                self.assertEqual((error.code, error.reason), (ErrorCode.WIPE_DISK_ERASE_FAILED, "erase_not_started"))
                self.assertEqual(error.message, f"{wipe_disk.ERASE_NOT_STARTED_MESSAGE} {wipe_disk.ERASE_TABLE_CLEARED}")
                self.assertEqual(error.detail, str(never_ran))
                self.assertEqual((fields["wipe_erase_error"], fields["wipe_reason"]), ("not_started", "erase_not_started"))
                self.assertEqual((device.calls[-1], device.now), ("reboot autostart=None", 0.0))
                asked.assert_not_called()

    def unanswered(self, error: Exception, *, silent_for: float, then_back: bool = True) -> FakeDevice:
        """A device that gave the erase request this error and nothing after it
        for that long; diskd formats the disk meanwhile, unless it stays away."""
        device = FakeDevice()
        device.erase, device.erased_on_timeout = error, True
        reads = int(silent_for / wipe_disk.ERASE_POLL_SECONDS)
        device.wait_jobs = [None] * reads + [()]
        device.mast_after_erase = [error] * reads + [mast_xml(device.after)] if then_back else [error]
        if not then_back:
            device.wait_jobs = [None]
        return device

    def test_a_connection_lost_at_the_erase_is_waited_for_like_the_erase(self) -> None:
        # diskd may be formatting the disk, whatever became of the connection
        # and of the reads that ask why.
        for error in (SshConnectionLostError("closed by remote host"), SshCommandTimeout("acp rpc")):
            with self.subTest(type(error).__name__):
                device = self.unanswered(error, silent_for=wipe_disk.ERASE_UNREACHED_SECONDS - 60)
                with mock.patch("timecapsulesmb.device.acpd.acpd_answers", side_effect=error):
                    self.assertEqual(device.run().new_volume_uuid, NEW_VOLUME_UUID)

    def test_a_device_that_stays_out_of_reach_ends_the_wait_and_says_the_table_is_cleared(self) -> None:
        for error, message, code in (
            (SshConnectionLostError("closed by remote host"), wipe_disk.CONNECTION_LOST_MESSAGE,
             ErrorCode.WIPE_DISK_CONNECTION_LOST),
            (SshCannotForkError("sh: Cannot fork"), CANNOT_START_PROGRAMS_MESSAGE,
             ErrorCode.DEVICE_CANNOT_START_PROGRAMS),
        ):
            with self.subTest(type(error).__name__):
                device = self.unanswered(error, silent_for=0, then_back=False)
                # The request itself was sent.
                device.erase = SshConnectionLostError("closed by remote host")
                with mock.patch("timecapsulesmb.device.acpd.acpd_answers", side_effect=device.erase), \
                        self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run()
                lost = raised.exception
                self.assertEqual((lost.code, lost.reason), (code, "erase_unreached"))
                card = recovery_for("wipe-disk", code, stage="wait_for_erase")
                self.assertIn("partition table may already be cleared", card["message"])
                # A restart meanwhile would cut the erase off.
                self.assertEqual(card["actions"][:2], [
                    "If the device is still formatting the disk, wait until it finishes.", "Restart the device."])
                self.assertEqual(lost.message, f"{message} {wipe_disk.ERASE_TABLE_CLEARED} {wipe_disk.ERASE_SHARING_OFF}")
                self.assertEqual(lost.detail, str(error))
                self.assertGreaterEqual(device.now, wipe_disk.ERASE_UNREACHED_SECONDS)
                self.assertLess(device.now, wipe_disk.ERASE_UNREACHED_SECONDS + 2 * wipe_disk.ERASE_POLL_SECONDS)
                # The erase may still be running, and nothing can ask for a restart.
                self.assertFalse(any(call.startswith("reboot") for call in device.calls))

    def test_any_answer_starts_the_time_out_of_reach_again(self) -> None:
        # Two gaps, together longer than the limit, with one read between them.
        lost = SshConnectionLostError("closed by remote host")
        gap = int(0.7 * wipe_disk.ERASE_UNREACHED_SECONDS / wipe_disk.ERASE_POLL_SECONDS)
        for jobs, mast in ((("newfs_hfs",), lost), (None, mast_xml(FakeDevice().before)), (None, ended_at_deadline())):
            with self.subTest(jobs=jobs, mast=str(mast)[:20]):
                device = self.unanswered(lost, silent_for=0)
                device.wait_jobs = [None] * gap + [jobs] + [None] * gap + [()]
                device.mast_after_erase = [lost] * gap + [mast] + [lost] * gap + [mast_xml(device.after)]
                with mock.patch("timecapsulesmb.device.acpd.acpd_answers", side_effect=lost):
                    self.assertEqual(device.run().new_volume_uuid, NEW_VOLUME_UUID)

    def test_an_unregistered_erase_rpc_needs_a_restart_and_changes_nothing(self) -> None:
        device = FakeDevice()
        device.probe = DiskdRpcReply(22, None, "-6727")
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.WIPE_DISK_RESTART_NEEDED, "rpc_missing"))
        self.assertNotIn("wipe", device.calls)

    def test_the_same_failure_restarts_the_device_only_once_the_erase_was_asked_for(self) -> None:
        # An unregistered erase RPC: at the probe nothing was stopped, so
        # nothing restarts; at the erase, sharing and AFP are stopped and the
        # table cleared, so the run restarts the device (WipePhase).
        probe = FakeDevice()
        probe.probe = DiskdRpcReply(22, None, "-6727")
        erase = FakeDevice()
        erase.erase = DiskdRpcReply(22, None, "-6727")
        for device, code, restarted in ((probe, ErrorCode.WIPE_DISK_RESTART_NEEDED, False),
                                        (erase, ErrorCode.WIPE_DISK_ERASE_FAILED, True)):
            with self.subTest(code=code):
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run()
                self.assertEqual((raised.exception.code, raised.exception.reason), (code, "rpc_missing"))
                self.assertEqual(any(call.startswith("reboot") for call in device.calls), restarted)

    def test_a_disk_that_does_not_take_the_zeros_is_failing_and_is_not_erased(self) -> None:
        # A write the device saw fail, or zeros the disk did not keep, is
        # evidence: the disk is probably failing.
        from timecapsulesmb.app.recovery import recovery_for
        cases = {
            "short write": ("tcapsule-wipe: head\n0+0 records out\ntcapsule-wipe: head exit 0\n", None, 0, "short_write"),
            "read-back": (None, bytes(512) + b"EFI PART" + bytes(1016), 0, "readback"),
            # dd failed a read of the disk it just wrote.
            "read error": (None, bytes(512), 1, "readback_read_failed"),
        }
        for name, (output, readback, returncode, reason) in cases.items():
            with self.subTest(name):
                device = FakeDevice()
                device.wipe_output = output
                device.readback_returncode = returncode
                if readback is not None:
                    device.readback = readback
                stages: list[str] = []
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run(callbacks=OperationCallbacks(set_stage=stages.append))
                self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.DISK_FAILING, reason))
                self.assertNotIn("rpc eraseDisk method:i:0", device.calls)
                # Nothing restarts the device here: the error's guidance does.
                # The guidance for the stage it failed in says the partition
                # table may be gone and file sharing is off until a restart,
                # not the general failing-disk card's "copy off your files".
                self.assertFalse(any(call.startswith("reboot") for call in device.calls))
                card = recovery_for("wipe-disk", raised.exception.code, stage=stages[-1])
                self.assertEqual(card["localization_key"], "wipe-disk.disk_failing.during_wipe")
                self.assertEqual(card["actions"][0], "Restart the device.")
                self.assertFalse(card["retryable"])

    def test_a_wipe_the_device_could_not_run_for_want_of_memory_never_blames_the_disk(self) -> None:
        # The zeroing and the read-back alike: the device could not start dd.
        no_memory = "sh: /bin/dd: not enough memory\n"
        zeroing, readback = FakeDevice(), FakeDevice()
        zeroing.wipe_output = f"tcapsule-wipe: head\n{no_memory}tcapsule-wipe: head exit 2\n"
        readback.readback, readback.readback_returncode, readback.readback_stderr = b"", 2, no_memory.encode()
        for device, reason, stage in ((zeroing, "cannot_start", "wipe_disk"), (readback, "readback_cannot_start", "check_wipe")):
            with self.subTest(reason):
                stages: list[str] = []
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run(callbacks=OperationCallbacks(set_stage=stages.append))
                error = raised.exception
                self.assertEqual((error.code, error.reason, stages[-1]),
                                 (ErrorCode.DEVICE_CANNOT_START_PROGRAMS, reason, stage))
                self.assertTrue(error.message.startswith(CANNOT_START_PROGRAMS_MESSAGE))
                self.assertIn(wipe_disk.ERASE_SHARING_OFF, error.message)
                self.assertIn(no_memory.strip(), error.detail)
                self.assertNotIn("rpc eraseDisk method:i:0", device.calls)
                self.assertFalse(any(call.startswith("reboot") for call in device.calls))
                card = recovery_for("wipe-disk", error.code, stage=stage)
                self.assertEqual(card["localization_key"], "wipe-disk.device_cannot_start_programs.during_wipe")
                self.assertEqual(card["actions"], ["Restart the device.", "Then run “Wipe Internal Disk” again."])
                self.assertIn("partition table may already be cleared", card["message"])
                self.assertNotIn("failing", card["message"])
        # Before the wipe touches anything, waiting is enough.
        self.assertEqual(recovery_for("wipe-disk", ErrorCode.DEVICE_CANNOT_START_PROGRAMS, stage="check_disk_identity")
                         ["localization_key"], "device_cannot_start_programs")

    def test_a_dd_the_kernel_killed_only_did_not_finish(self) -> None:
        zeroing, readback = FakeDevice(), FakeDevice()
        zeroing.wipe_output = "tcapsule-wipe: head\n[1]   Killed\ntcapsule-wipe: head exit 137\n"
        readback.readback, readback.readback_returncode, readback.readback_stderr = b"", 137, b"[1]   Killed\n"
        for device, reason in ((zeroing, "no_response"), (readback, "readback_unfinished")):
            with self.subTest(reason):
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run()
                self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.WIPE_DISK_NO_RESPONSE, reason))
                self.assertIn("137", raised.exception.detail)
                self.assertNotIn("rpc eraseDisk method:i:0", device.calls)

    def test_a_readback_that_gets_no_answer_proves_nothing_about_the_disk(self) -> None:
        # Nothing was read back: a timeout says the disk or the link did not
        # answer, a dropped session says the connection went. Neither card
        # says "probably failing", and nothing is erased or restarted.
        from timecapsulesmb.app.recovery import recovery_for
        from timecapsulesmb.transport.ssh import SshError
        cases = (
            ("timeout", SshCommandTimeout("Timed out waiting for ssh command to finish: dd"), 0,
             ErrorCode.WIPE_DISK_NO_RESPONSE, "readback_no_response"),
            ("dropped session", bytes(512), 255, ErrorCode.WIPE_DISK_CONNECTION_LOST, "readback_connection_lost"),
            ("refused login", SshError("Connection closed by remote host"), 0,
             ErrorCode.WIPE_DISK_CONNECTION_LOST, "readback_connection_lost"),
        )
        for name, readback, returncode, code, reason in cases:
            with self.subTest(name):
                device = FakeDevice()
                device.readback = readback
                device.readback_returncode = returncode
                stages: list[str] = []
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run(callbacks=OperationCallbacks(set_stage=stages.append))
                self.assertEqual((raised.exception.code, raised.exception.reason), (code, reason))
                self.assertNotIn("rpc eraseDisk method:i:0", device.calls)
                self.assertFalse(any(call.startswith("reboot") for call in device.calls))
                card = recovery_for("wipe-disk", code, stage=stages[-1])
                self.assertNotIn("probably", card["message"])
        card = recovery_for("wipe-disk", ErrorCode.WIPE_DISK_NO_RESPONSE, stage="check_wipe")
        self.assertEqual(card["localization_key"], "wipe-disk.wipe_disk_no_response.check_wipe")
        self.assertIn("reading it back did not finish in time", card["message"])
        self.assertIn("connection to the device may have stalled", card["message"])
        self.assertTrue(card["actions"][0].startswith("Try restarting the device"))

    def test_a_wipe_that_never_finishes_says_the_disk_may_be_failing(self) -> None:
        # A timeout, or a report that stops short, proves nothing about the
        # disk: the card says "may", has the wipe run again before a new disk,
        # and still warns that the partition table may be gone.
        from timecapsulesmb.app.recovery import recovery_for
        for name, output in (("timeout", SshCommandTimeout("dd")), ("cut short", "tcapsule-wipe: head\n1+0 records out\n")):
            with self.subTest(name):
                device = FakeDevice()
                device.wipe_output = output
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run()
                self.assertEqual((raised.exception.code, raised.exception.reason),
                                 (ErrorCode.WIPE_DISK_NO_RESPONSE, "no_response"))
                self.assertEqual(raised.exception.message, wipe_disk.NO_RESPONSE_MESSAGE)
                self.assertNotIn("rpc eraseDisk method:i:0", device.calls)
                self.assertFalse(any(call.startswith("reboot") for call in device.calls))
        card = recovery_for("wipe-disk", ErrorCode.WIPE_DISK_NO_RESPONSE, stage="wipe_disk")
        self.assertEqual(card["localization_key"], "wipe_disk_no_response")
        self.assertIn("so it may be failing", card["message"])
        self.assertNotIn("probably", card["message"])
        self.assertIn("partition table may already be cleared", card["message"])
        self.assertEqual(card["actions"], [
            "Restart the device.",
            "Then run “Wipe Internal Disk” again.",
            "If the wipe stops again, the disk may be failing: replace it.",
        ])
        self.assertTrue(card["retryable"])

    def test_a_connection_that_drops_mid_wipe_says_so(self) -> None:
        # ssh exits 255: the output so far (none, or one end) says nothing of
        # the disk, and the stop may already have run.
        from timecapsulesmb.app.recovery import recovery_for
        for name, output in (("before any output", ""), ("after one end", "tcapsule-wipe: head\n1+0 records out\n")):
            with self.subTest(name):
                device = FakeDevice()
                device.wipe_output = output
                device.wipe_returncode = 255
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run()
                self.assertEqual((raised.exception.code, raised.exception.reason),
                                 (ErrorCode.WIPE_DISK_CONNECTION_LOST, "connection_lost"))
                self.assertEqual(raised.exception.message, wipe_disk.CONNECTION_LOST_MESSAGE)
                self.assertNotIn("rpc eraseDisk method:i:0", device.calls)
        card = recovery_for("wipe-disk", ErrorCode.WIPE_DISK_CONNECTION_LOST, stage="wipe_disk")
        self.assertEqual(card["actions"], ["Restart the device.", "Then run “Wipe Internal Disk” again."])
        self.assertNotIn("failing", card["message"])

    def test_a_wipe_that_finished_before_the_connection_dropped_goes_on(self) -> None:
        # The done line arrived: the readback decides, as after any wipe.
        device = FakeDevice()
        device.wipe_returncode = 255
        device.run()
        self.assertIn("rpc eraseDisk method:i:0", device.calls)

    def test_a_connect_timeout_on_the_wipe_is_the_connections_error_not_the_disks(self) -> None:
        # The wipe never started: the error stays the connection's timeout,
        # whose card puts the reboot first, and says nothing of the disk.
        device = FakeDevice()
        device.wipe_output = SshConnectTimeout("Timed out connecting to the device over SSH")
        with self.assertRaises(SshConnectTimeout):
            device.run()
        self.assertNotIn("rpc eraseDisk method:i:0", device.calls)

    def test_a_process_that_would_not_stop_wrote_nothing_and_needs_an_unplug(self) -> None:
        # The stop left smbd asleep on the disk for minutes.
        device = FakeDevice()
        device.wipe_output = stuck_stop_output()
        debug: dict[str, object] = {}
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run(callbacks=OperationCallbacks(add_debug_fields=debug.update))
        self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.MANAGER_STOP_TIMEOUT, "stop_failed"))
        self.assertEqual(debug, {"stop_stuck": [{"comm": "smbd", "stat": "D", "sl": 127, "wchan": "biowait"}]})
        self.assertNotIn("rpc eraseDisk method:i:0", device.calls)
        card = recovery_for("wipe-disk", ErrorCode.MANAGER_STOP_TIMEOUT)
        self.assertIn("Unplug", card["actions"][0])
        self.assertIn("Nothing on the disk was changed", card["message"])

    def test_any_other_failed_stop_wrote_nothing_and_needs_a_restart(self) -> None:
        # A stop that failed without saying what it left, or left a service
        # still exiting after SIGTERM, or one that names a process with no row.
        for output, debug_keys in (
            ("managed stop failed\n", []),
            (stuck_stop_output("service", 33, stat="S", sl=4, wchan="wait"), ["stop_busy"]),
            ("process smbd did not stop\n", []),
        ):
            with self.subTest(output=output):
                device = FakeDevice()
                device.wipe_output = output
                debug: dict[str, object] = {}
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    device.run(callbacks=OperationCallbacks(add_debug_fields=debug.update))
                self.assertEqual((raised.exception.code, raised.exception.reason),
                                 (ErrorCode.WIPE_DISK_RESTART_NEEDED, "stop_failed"))
                self.assertEqual(list(debug), debug_keys)

    def test_an_erase_of_a_disk_diskd_lost_reboots_then_reports_it(self) -> None:
        device = FakeDevice()
        device.erase = DiskdRpcReply(0, -6727, None)
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.WIPE_DISK_ERASE_FAILED, "unknown_disk"))
        # afpserver is stopped, which only a reboot may follow; nothing starts.
        self.assertEqual(device.calls[-1], "reboot autostart=None")

    def test_the_app_has_a_policy_for_every_stage_of_a_wipe(self) -> None:
        stages: list[str] = []
        FakeDevice().run(callbacks=OperationCallbacks(set_stage=stages.append))
        self.assertIn("erase_disk", stages)
        self.assertEqual([stage for stage in stages if stage_policy("wipe-disk", stage) is None], [])

    def test_an_erase_diskd_is_already_doing_after_the_zeroing_requests_no_reboot_and_says_sharing_is_off(self) -> None:
        # The zeroing has cleared the table, but a restart could cut the other
        # erase short: unlike the same answer to the probe, the card says what
        # the zeroing left and when to restart.
        from timecapsulesmb.app.recovery import recovery_for
        device = FakeDevice()
        device.erase = DiskdRpcReply(0, -6721, None)
        stages: list[str] = []
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run(callbacks=OperationCallbacks(set_stage=stages.append))
        self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.WIPE_DISK_BUSY, "erase_busy"))
        self.assertIn("wipe", device.calls)
        self.assertFalse(any(call.startswith("reboot") for call in device.calls))
        # The message the CLI prints and telemetry records says it too.
        self.assertEqual(str(raised.exception),
                         f"{wipe_disk.BUSY_MESSAGE} {wipe_disk.ERASE_TABLE_CLEARED} {wipe_disk.ERASE_SHARING_OFF}")
        recovery = recovery_for("wipe-disk", ErrorCode.WIPE_DISK_BUSY, stage=stages[-1])
        self.assertEqual(recovery["localization_key"], "wipe-disk.wipe_disk_busy.erase_disk")
        self.assertIn("file sharing stays off until the device restarts", recovery["message"])
        self.assertEqual(recovery["actions"][:2], ["Wait until that erase finishes.", "Restart the device."])
        # Before anything is written the same answer keeps the plain card.
        self.assertEqual(recovery_for("wipe-disk", ErrorCode.WIPE_DISK_BUSY, stage="probe_erase")["localization_key"],
                         "wipe_disk_busy")

    def test_the_wait_keeps_going_while_diskd_works_even_when_mast_does_not_answer(self) -> None:
        device = FakeDevice()
        # A slow teardown unmount, then the format, for well over the idle
        # minute, while MaSt reads time out or come back failed, empty or cut
        # off; then the new volume appears.
        device.wait_jobs = [("umount",)] * 30 + [("newfs_hfs",)] * 30 + [()]
        device.mast_after_erase = [
            *[SshCommandTimeout("acp -q MaSt")] * 30,
            *["### get 'MaSt' failed: x\n", "", mast_xml(device.after)[:-30]] * 10, mast_xml(device.after),
        ]
        outcome = device.run()
        self.assertEqual(outcome.new_volume_uuid, NEW_VOLUME_UUID)
        self.assertGreater(device.now, wipe_disk.ERASE_IDLE_SECONDS)

    def test_an_old_volume_uuid_under_a_reused_name_does_not_end_the_wait(self) -> None:
        device = FakeDevice()
        device.mast_after_erase = [mast_xml(device.before)] * 5 + [mast_xml(device.after)]
        device.wait_jobs = [("gpt",)] * 5 + [()]
        self.assertEqual(device.run().new_volume_uuid, NEW_VOLUME_UUID)

    def test_an_erase_that_stops_working_without_a_volume_fails_after_a_minute_and_reboots(self) -> None:
        device = FakeDevice()
        device.mast_after_erase = [mast_xml(device.before)]
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.WIPE_DISK_ERASE_FAILED, "erase_idle"))
        self.assertGreaterEqual(device.now, wipe_disk.ERASE_IDLE_SECONDS)
        self.assertLess(device.now, wipe_disk.ERASE_IDLE_SECONDS + 2 * wipe_disk.ERASE_POLL_SECONDS)
        self.assertEqual(device.calls[-1], "reboot autostart=None")

    def test_a_format_still_running_at_the_cap_is_never_rebooted(self) -> None:
        device = FakeDevice()
        device.mast_after_erase = [mast_xml(device.before)]
        device.wait_jobs = [("newfs_hfs",)]
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        self.assertEqual((raised.exception.code, raised.exception.reason), (ErrorCode.WIPE_DISK_ERASE_RUNNING, "still_formatting"))
        self.assertGreaterEqual(device.now, wipe_disk.ERASE_CAP_SECONDS)
        self.assertFalse(any(call.startswith("reboot") for call in device.calls))

    def test_a_reboot_that_fails_after_a_failed_erase_keeps_why_the_erase_failed(self) -> None:
        device = FakeDevice()
        device.mast_after_erase = [mast_xml(device.before)]

        def reboot(connection, **kwargs):
            device.calls.append("reboot")
            raise RebootFlowError("ACP reboot request failed: timed out", code=ErrorCode.REBOOT_NOT_STARTED)

        device.reboot = reboot
        fields: dict[str, object] = {}
        with self.assertRaises(RebootFlowError) as raised:
            device.run(callbacks=OperationCallbacks(update_fields=fields.update))
        self.assertEqual(device.calls[-1], "reboot")
        # The reboot's error is what is raised; telemetry still says why the
        # wipe needed it, and the text keeps the wipe's own message.
        self.assertEqual(raised.exception.code, ErrorCode.REBOOT_NOT_STARTED)
        self.assertEqual(fields["wipe_reason"], "erase_idle")
        self.assertIn(wipe_disk.ERASE_FAILED_MESSAGE, str(raised.exception))

    def test_a_volume_gone_after_the_reboot_did_not_persist(self) -> None:
        device = FakeDevice()

        error = self.fail_after_the_reboot(device, (disk(partitions=()),))
        self.assertEqual((error.code, error.reason), (ErrorCode.WIPE_DISK_ERASE_FAILED, "not_persisted"))

    def fail_after_the_reboot(self, device, disks) -> wipe_disk.WipeDiskError:
        """run_wipe's error when the restarted device lists `disks`."""
        self.fields: dict[str, object] = {}
        self.debug: dict[str, object] = {}

        def reboot(connection, **kwargs):
            device.after = disks
            return FakeDevice.reboot(device, connection, **kwargs)

        patches = device.patches()
        for patch in patches:
            patch.start()
        try:
            with mock.patch.object(wipe_disk, "reboot_and_restart_sharing", side_effect=reboot), \
                    mock.patch.object(wipe_disk, "read_disk_evidence_conn",
                                      return_value={"remote_kernel_disknames": "md0"}) as self.evidence, \
                    self.assertRaises(wipe_disk.WipeDiskError) as raised:
                wipe_disk.run_wipe(CONNECTION, device.plan(), netbsd4_autostart=None,
                                   callbacks=OperationCallbacks(update_fields=lambda **f: self.fields.update(f),
                                                                add_debug_fields=lambda **f: self.debug.update(f)),
                                   clock=device.clock, sleep=device.sleep)
        finally:
            for patch in patches:
                patch.stop()
        return raised.exception

    def test_a_disk_the_restarted_device_does_not_list_was_still_wiped(self) -> None:
        # The kernel missed the disk while starting: nothing says the volume
        # is gone, so no second wipe is offered, and nothing restarts again.
        usb = disk(device="sd1", builtin=False, uuid=USB_UUID)
        for name, disks in (("no disk", ()), ("only a USB disk", (usb,))):
            with self.subTest(name):
                device = FakeDevice()
                error = self.fail_after_the_reboot(device, disks)
                self.assertEqual((error.code, error.reason),
                                 (ErrorCode.WIPE_DISK_MISSING_AFTER_RESTART, "missing_after_restart"))
                self.assertEqual(sum(call.startswith("reboot") for call in device.calls), 1)
                self.assertNotIn("wipe_persisted", self.fields)
                self.assertEqual(len(self.debug["mast_disk_inventory"]), len(disks))
                self.assertEqual(self.debug["remote_kernel_disknames"], "md0")
                self.evidence.assert_called_once()
                card = recovery_for("wipe-disk", error.code, stage="verify_new_volume")
                self.assertFalse(card["retryable"])
                self.assertEqual((card["suggested_operation"], card["action_ids"]), ("deploy", []))
                self.assertNotIn("Wipe Internal Disk", " ".join(card["actions"]))


class PrepareWipeTests(unittest.TestCase):
    def prepare(self, target: MaStDiskSnapshot, *, drvctl: str | None = None, payload: str = "", jobs=(), others=(),
                labelled=None, in_memory: BaseException | None = None):
        commands: list[str] = []
        # Kept even when prepare_wipe raises, to show what it ran first.
        self.commands = commands
        raw = mast_xml((target, *others))

        def run_ssh(_connection, command, **_kwargs):
            commands.append(command)
            if "drvctl" in command:
                return subprocess.CompletedProcess(command, 0, drvctl if drvctl is not None else drvctl_output("0x200", "0xe8e088b0"), "")
            if "kern.rawpartition" in command:
                return subprocess.CompletedProcess(command, 0, "2\n", "")
            if "mounts=$(/sbin/mount)" in command:
                return subprocess.CompletedProcess(command, 0, payload, "")
            raise AssertionError(command)

        with (
            mock.patch.object(wipe_disk, "read_mast_list_conn", return_value=read_text(raw)),
            mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=ps_listing(jobs)),
            mock.patch("timecapsulesmb.device.acpd.pause"),
            mock.patch.object(wipe_disk, "run_ssh", side_effect=run_ssh),
            # Where the Samba files are (storage.payload_on_disk).
            mock.patch("timecapsulesmb.device.storage.run_ssh", side_effect=run_ssh),
            mock.patch.object(wipe_disk, "read_gpt_verdict_conn", return_value=wipe.GptVerdict("apple_hfs", ("apple_hfs",))),
            mock.patch.object(wipe_disk, "disks_with_apple_labels",
                              return_value=wipe_disk.OtherDisks(tuple(item.device for item in others), labelled or {}))
            as label_check,
            # Its own tests are InMemoryVolumeTests'.
            mock.patch.object(storage_service, "require_no_in_memory_volumes", side_effect=in_memory) as guard,
        ):
            self.label_check = label_check
            self.guard = guard
            self.callbacks = mock.MagicMock(wraps=OperationCallbacks())
            plan = wipe_disk.prepare_wipe(CONNECTION, callbacks=self.callbacks)
        self.commands = commands
        return plan

    def test_a_disk_list_that_failed_once_is_asked_for_again(self) -> None:
        reads = [read_text(""), read_text(mast_xml((disk(),)))]
        with mock.patch("timecapsulesmb.device.storage.read_mast_volumes_with_output_conn", side_effect=reads), \
                mock.patch("timecapsulesmb.device.storage.time.sleep"):
            self.assertEqual([found.device for found in wipe_disk.read_disks_conn(CONNECTION)], [disk().device])

    def test_the_preflight_reads_only_and_claims_nothing(self) -> None:
        plan = self.prepare(disk(), payload=copies_output(mounted=("dk2",)))
        self.assertEqual((plan.geometry, plan.raw_partition, plan.volume_name), (TWO_TB, 2, "Data"))
        for command in self.commands:
            with self.subTest(command=command[:40]):
                self.assertNotIn("useVolume", command)
                self.assertNotIn("eraseDisk", command)
                self.assertNotIn("/bin/dd", command)

    def test_the_app_has_a_policy_for_every_stage_of_the_preflight(self) -> None:
        self.prepare(disk(), payload=copies_output(mounted=("dk2",)))
        stages = [call.args[0] for call in self.callbacks.stage.call_args_list]
        self.assertIn("check_in_memory_volumes", stages)
        self.assertEqual([stage for stage in stages if stage_policy("wipe-disk", stage) is None], [])

    def test_a_usb_volume_in_memory_stops_the_wipe_before_it_reads_the_disk(self) -> None:
        usb = disk(device="sd1", builtin=False, uuid=USB_UUID)
        self.prepare(disk(), payload=copies_output(mounted=("dk2",)), others=(usb,))
        # The wipe's restart would take a USB volume; the internal disk's is
        # what it fixes.
        self.assertEqual(self.guard.call_args.kwargs["usb_only"], True)
        self.assertEqual([item.device for item in self.guard.call_args.kwargs["disks"]], ["sd0", "sd1"])
        refused = wipe_disk.WipeDiskError("in memory", code=ErrorCode.USB_DISK_VOLUMES_IN_MEMORY,
                                          reason="volumes_in_memory")
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.prepare(disk(), payload=copies_output(mounted=("dk2",)), others=(usb,), in_memory=refused)
        self.assertIs(raised.exception, refused)
        self.assertFalse(any("drvctl" in command for command in self.commands), self.commands)

    def test_install_comes_next_unless_samba_lives_on_another_disk(self) -> None:
        usb = disk(device="sd1", builtin=False, uuid=USB_UUID,
                   partitions=(MaStPartitionSnapshot("dk5", "USB", "hfs", uuid=NEW_VOLUME_UUID),))
        gone = "0e6a7b2d-6a46-5e3f-9f8e-1c2d3b4a5f60"
        both = {"mounted": ("dk2", "dk5")}
        for name, others, device, offered in (
            ("Samba runs from this disk", (), copies_output(OLD_VOLUME_UUID, mounted=("dk2",)), True),
            ("from this disk, not mounted", (usb,), copies_output(OLD_VOLUME_UUID, mounted=("dk5",)), True),
            ("from the USB disk", (usb,), copies_output(NEW_VOLUME_UUID, **both), False),
            ("from the USB disk, not mounted", (usb,), copies_output(NEW_VOLUME_UUID, mounted=("dk2",)), False),
            ("from a disk that is not connected", (usb,), copies_output(gone, **both), True),
            # An install that names no volume: any copy counts, and so does a
            # disk that was not looked at.
            ("a copy on this disk", (), copies_output(**both, copies=("dk2",)), True),
            ("no copy", (usb,), copies_output(**both), True),
            ("a copy on the USB disk alone", (usb,), copies_output(**both, copies=("dk5",)), False),
            ("a copy on both", (usb,), copies_output(**both, copies=("dk2", "dk5")), True),
            ("a copy on the USB disk, this one not mounted", (usb,), copies_output(mounted=("dk5",), copies=("dk5",)), True),
            ("no answer", (usb,), "", True),
        ):
            with self.subTest(name):
                self.assertEqual(self.prepare(disk(), payload=device, others=others).offer_install, offered)

    def test_refused_disks(self) -> None:
        cases = {
            "failed Seagate": (disk(size=3950, partitions=()), ErrorCode.DISK_SEAGATE_FAILED, "seagate_failed"),
            "wrong size": (disk(size=1000, partitions=()), ErrorCode.DISK_SIZE_MISREPORTED, "size_misreported"),
            "soft-disconnected": (disk(soft_disconnected=True), ErrorCode.DISK_FAILING, "soft_disconnected"),
        }
        from timecapsulesmb.app.recovery import recovery_for
        for name, (target, code, reason) in cases.items():
            with self.subTest(name):
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    self.prepare(target)
                self.assertEqual((raised.exception.code, raised.exception.reason), (code, reason))
                # Refused before anything was written: the general card.
                stage = self.callbacks.stage.call_args.args[0]
                self.assertEqual(recovery_for("wipe-disk", code, stage=stage)["localization_key"], code.value)

    def test_only_the_internal_disk_is_wiped(self) -> None:
        # Listed after a USB disk, it is still the one chosen.
        usb = disk(device="sd1", builtin=False, label="Disk 2", uuid=USB_UUID)
        plan = self.prepare(usb, others=(disk(),))
        self.assertEqual(plan.disk.device, "sd0")
        # An AirPort Extreme has no internal disk to wipe, so there is nothing
        # to look for in the kernel.
        error = self.refuse_without_internal_disk((usb,), AirportIdentityProbeResult("AirPort7,120", "120", ""))
        self.assertEqual((error.code, error.reason), (ErrorCode.WIPE_DISK_NO_INTERNAL_DISK, "no_internal_disk"))
        self.evidence.assert_not_called()
        self.assertEqual((self.fields["device_model"], self.fields["device_syap"]), ("AirPort7,120", "120"))
        # Its own card, whatever the stage: no retry, no wipe, and a USB disk
        # is erased on a Mac.
        from timecapsulesmb.app.recovery import recovery_for

        card = recovery_for("wipe-disk", error.code)
        self.assertEqual(card["localization_key"], "wipe_disk_no_internal_disk")
        self.assertFalse(card["retryable"])
        self.assertEqual(card["action_ids"], [])
        self.assertIn("erase it on a Mac in Disk Utility", card["actions"][0])

    def refuse_without_internal_disk(self, disks, identity) -> DeviceError:
        """prepare_wipe's error for a disk list; `identity` is the model
        read's result, or the error it raises."""
        self.fields: dict[str, object] = {}
        self.debug: dict[str, object] = {}
        raw = disks if isinstance(disks, str) else mast_xml(disks)
        with mock.patch.object(wipe_disk, "read_mast_list_conn", return_value=read_text(raw)), \
                mock.patch.object(wipe_disk, "probe_remote_airport_identity_conn", side_effect=[identity]) as self.model, \
                mock.patch.object(wipe_disk, "read_disk_evidence_conn",
                                  return_value={"remote_kernel_disknames": "md0"}) as self.evidence, \
                self.assertRaises(DeviceError) as raised:
            wipe_disk.prepare_wipe(CONNECTION, callbacks=OperationCallbacks(
                update_fields=lambda **f: self.fields.update(f), add_debug_fields=lambda **f: self.debug.update(f)))
        return raised.exception

    def test_a_time_capsule_that_lists_no_internal_disk_is_not_told_it_has_none(self) -> None:
        usb = disk(device="sd1", builtin=False, uuid=USB_UUID)
        capsule = AirportIdentityProbeResult("TimeCapsule8,119", "119", "")
        unread = AirportIdentityProbeResult(None, None, "no model")
        for name, disks, identity in (("no disk", (), capsule), ("only a USB disk", (usb,), capsule),
                                      ("unknown model", (), unread)):
            with self.subTest(name):
                error = self.refuse_without_internal_disk(disks, identity)
                self.assertEqual((error.code, error.reason, error.message),
                                 (ErrorCode.WIPE_DISK_NOT_DETECTED, "not_detected", "No internal disk was detected."))
                self.assertEqual([item["disk"] for item in self.debug["mast_disk_inventory"]],
                                 [item.device for item in disks])
                self.assertEqual(self.debug["remote_kernel_disknames"], "md0")
                self.evidence.assert_called_once_with(CONNECTION, stop_at_failure=True)
        card = recovery_for("wipe-disk", ErrorCode.WIPE_DISK_NOT_DETECTED)
        self.assertTrue(card["retryable"])
        # The kernel looks for the disk only while it starts: the power cycle
        # comes before anyone opens the device.
        self.assertTrue(card["actions"][0].startswith("Unplug the device"))
        self.assertIn("connected and seated", card["actions"][2])

    def test_a_model_read_that_does_not_answer_ends_the_reads(self) -> None:
        # The refusal is still the disk's, and no more timeouts are added.
        error = self.refuse_without_internal_disk((), SshCommandTimeout("Timed out"))
        self.assertEqual(error.code, ErrorCode.WIPE_DISK_NOT_DETECTED)
        self.evidence.assert_not_called()

    def test_a_disk_list_that_cannot_be_read_says_nothing_about_the_internal_disk(self) -> None:
        for raw in ("", failed_get("MaSt"), '<?xml version="1.0"?>\n<plist><array>'):
            with self.subTest(raw=raw):
                error = self.refuse_without_internal_disk(raw, AssertionError("not asked"))
                self.assertEqual((error.code, error.reason), (ErrorCode.DISKS_UNREADABLE, "disks_unreadable"))
                self.model.assert_not_called()
                self.evidence.assert_not_called()

    def test_another_disk_with_apple_labels_refuses_the_wipe(self) -> None:
        # A USB disk with APconfig/APswap/APdata labels can hold those wedge
        # names and dk0 to dk2; the erase would then format it.
        usb = disk(device="sd1", builtin=False, label="Disk 2", uuid=USB_UUID)
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.prepare(disk(), others=(usb,), labelled={"sd1": "apple_labels"})
        error = raised.exception
        self.assertEqual((error.code, error.reason, error.detail),
                         (ErrorCode.WIPE_DISK_OTHER_DISK, "other_disk", "sd1: apple_labels"))
        disks, target, raw_partition = self.label_check.call_args.args[1:]
        self.assertEqual(([item.device for item in disks], target.device, raw_partition), (["sd0", "sd1"], "sd0", 2))
        # Telemetry keeps the verdicts and how many other disks were read.
        self.callbacks.update.assert_any_call(wipe_other_disks={"sd1": "apple_labels"}, wipe_other_disks_checked=1)
        # The internal disk's own problem says more than the other disk does,
        # and nothing else is read for it.
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.prepare(disk(size=3950, partitions=()), others=(usb,), labelled={"sd1": "apple_labels"})
        self.assertEqual(raised.exception.code, ErrorCode.DISK_SEAGATE_FAILED)
        self.label_check.assert_not_called()

    def test_an_unreadable_geometry_needs_a_restart(self) -> None:
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.prepare(disk(), drvctl="")
        self.assertEqual((raised.exception.code, raised.exception.reason),
                         (ErrorCode.WIPE_DISK_RESTART_NEEDED, "geometry_unreadable"))

    def test_a_running_disk_job_refuses_the_wipe(self) -> None:
        # diskd's jobs name no disk, so the message claims none: a format of
        # another disk refuses too. diskd's own fsck_hfs is a disk check.
        from timecapsulesmb.app.recovery import recovery_for
        from timecapsulesmb.device.disk_errors import PROCESS_LIST_UNREADABLE_MESSAGE
        cases = (
            (("newfs_hfs",), ErrorCode.WIPE_DISK_JOB_RUNNING, "disk_job_running",
             "The device is formatting a disk, or checking or mounting a volume.", "Running: newfs_hfs (pid 400)."),
            (("fsck_hfs",), ErrorCode.FSCK_ALREADY_RUNNING, "disk_check_running",
             "A disk check (fsck_hfs) is still running on the device.", "Running: fsck_hfs (pid 400)."),
            # A list that never finished could hide either: refused, and said so.
            (None, ErrorCode.WIPE_DISK_JOB_RUNNING, "process_list_unreadable", PROCESS_LIST_UNREADABLE_MESSAGE, None),
        )
        for jobs, code, reason, message, detail in cases:
            with self.subTest(jobs=jobs):
                with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                    self.prepare(disk(), jobs=jobs)
                error = raised.exception
                self.assertEqual((error.code, error.reason), (code, reason))
                self.assertTrue(str(error).startswith(message), str(error))
                self.assertEqual(error.detail, detail)
                if code == ErrorCode.FSCK_ALREADY_RUNNING:
                    # What the wipe would do to it, not a restart.
                    self.assertIn("Wiping the disk now would interrupt it.", str(error))
                # Nothing past the check ran.
                self.label_check.assert_not_called()
        recovery = recovery_for("wipe-disk", ErrorCode.WIPE_DISK_JOB_RUNNING)
        self.assertNotIn("this disk", recovery["message"])
        self.assertEqual(recovery["actions"], ["Wait until it finishes.", "Then run “Wipe Internal Disk” again."])

    def test_diskds_short_checks_are_waited_out(self) -> None:
        # diskd checks one volume after another before it mounts it: another
        # PID at each look is not a lasting job, and the wipe goes on once
        # they end.
        listings = [ps_listing(("fsck_hfs",), first_pid=400), ps_listing(("fsck_hfs",), first_pid=410), ps_listing(())]
        with mock.patch("timecapsulesmb.device.acpd.read_processes", side_effect=listings) as processes, \
                mock.patch("timecapsulesmb.device.acpd.pause") as pause:
            wipe_disk.require_no_disk_jobs(CONNECTION, OperationCallbacks())
        self.assertEqual(processes.call_count, 3)
        self.assertEqual(pause.call_count, 2)

    def test_an_earlier_disk_repair_refuses_the_wipe_and_our_own_gpt_does_not(self) -> None:
        # A Disk Repair's fsck_hfs runs under sh, not diskd, and goes on after
        # its session ended; a gpt of our own (under sh) is no erase.
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=ps_listing(("fsck_hfs",), under="sh")), \
                mock.patch("timecapsulesmb.device.acpd.pause"):
            with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                wipe_disk.require_no_disk_jobs(CONNECTION, OperationCallbacks())
        self.assertEqual(raised.exception.code, ErrorCode.FSCK_ALREADY_RUNNING)
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=ps_listing(("gpt",), under="sh")):
            wipe_disk.require_no_disk_jobs(CONNECTION, OperationCallbacks())



class ConfirmationTests(unittest.TestCase):
    def test_the_confirmation_id_ignores_what_changes_between_the_two_calls(self) -> None:
        device = FakeDevice()
        first = device.plan()
        # A backup wrote meanwhile, and gpt show printed something else.
        used = (MaStPartitionSnapshot("dk2", "Data", "hfs", 1905681, 9999, 1895682, users=3, uuid=OLD_VOLUME_UUID),)
        second = replace(first, disk=disk(partitions=used), gpt_verdict=wipe.GptVerdict("unreadable"))
        third = replace(first, disk=disk(uuid="00000000-0000-0000-0000-000000000009"))

        def confirmation_id(plan):
            return build_confirmation(
                operation="wipe-disk", params={}, title="", message="", action_title="", risk="destructive",
                summary="", context=plan.confirmation_context(), presentation_id="wipe-disk.confirm",
            ).confirmation_id

        self.assertEqual(confirmation_id(first), confirmation_id(second))
        # Another disk under the same name needs its own confirmation.
        self.assertNotEqual(confirmation_id(first), confirmation_id(third))

    def test_the_app_operation_takes_only_its_own_params(self) -> None:
        params = OPERATION_PARAMS["wipe-disk"]
        # Nothing to choose (the internal disk is the only target) and no
        # Plan step (the CLI's --dry-run prints one).
        self.assertFalse({"disk", "list_disks", "dry_run", "no_reboot", "no_wait", "mount_wait"} & params)


class DeployVerdictTests(unittest.TestCase):
    def error(self, disks: tuple[MaStDiskSnapshot, ...], verdict: wipe.GptVerdict) -> DeployDeviceError:
        with mock.patch("timecapsulesmb.services.deploy.read_gpt_verdict_conn", return_value=verdict), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=ps_listing(())), \
                mock.patch("timecapsulesmb.services.deploy.read_disk_evidence_conn", return_value={}):
            return mast_no_volume_error(
                found_text(mast_xml(disks), attempts=20), connection=CONNECTION, callbacks=OperationCallbacks())

    def test_the_verdict_picks_the_code_whose_guidance_fits(self) -> None:
        blank = disk(partitions=())
        seagate = self.error((disk(size=3950, partitions=(), model="TS0300MD00 1"),), wipe.GptVerdict("blank"))
        self.assertEqual(seagate.code, ErrorCode.DISK_SEAGATE_FAILED)
        self.assertIn("Seagate disk that has failed: it reports itself as 3.86 GB", str(seagate))
        # The fixture's MaSt XML carries no model.
        self.assertEqual(seagate.detail, "sd0: unknown model, 3950 MiB")
        # Any other small size is no failed Seagate, but not "no HFS volume"
        # either: that card offers Wipe Internal Disk, which refuses the disk.
        small = self.error((disk(size=1000, partitions=()),), wipe.GptVerdict("blank"))
        self.assertEqual(small.code, ErrorCode.DISK_SIZE_MISREPORTED)
        self.assertIn("reports the internal disk as only 1 GB", str(small))
        self.assertEqual(small.detail, "sd0: unknown model, 1000 MiB")
        # Beside a small USB disk, which is nothing unusual, it is still named.
        both = (disk(size=1000, builtin=False, partitions=()), disk(device="wd1", size=3950, partitions=()))
        self.assertEqual(self.error(both, wipe.GptVerdict("blank")).code, ErrorCode.DISK_SEAGATE_FAILED)
        # An Apple HFS partition MaSt does not list: not mounted, whose read_mast
        # card offers the wipe only after a wait and a restart (test_app_recovery).
        self.assertEqual(self.error((blank,), wipe.GptVerdict("apple_hfs", ("apple_hfs",))).code, ErrorCode.DEPLOY_DISK_NOT_MOUNTED)
        foreign = self.error((blank,), wipe.GptVerdict("foreign", ("apfs",)))
        self.assertEqual(foreign.code, ErrorCode.DEPLOY_NO_HFS_PARTITION)
        self.assertIn("This disk is formatted as APFS.", str(foreign))
        self.assertEqual(self.error((blank,), wipe.GptVerdict("bogus_map")).code, ErrorCode.DEPLOY_NO_HFS_PARTITION)


class SharedMaintenanceTests(unittest.TestCase):
    def test_the_reboot_tail_checks_after_the_wait_and_before_the_start(self) -> None:
        events: list[str] = []
        with (
            mock.patch("timecapsulesmb.services.maintenance.reboot_device", side_effect=lambda *a, **k: events.append("reboot")),
            mock.patch("timecapsulesmb.services.maintenance.start_netbsd4_runtime_after_reboot",
                       side_effect=lambda *a, **k: events.append("start")),
        ):
            restart = reboot_and_restart_sharing(
                CONNECTION, wait=True, netbsd4_autostart=False, callbacks=OperationCallbacks(),
                after_reboot=lambda _connection: events.append("check"),
            )
        self.assertEqual(events, ["reboot", "check", "start"])
        self.assertIsNone(restart.error)

    def test_nothing_is_started_where_nothing_needs_starting(self) -> None:
        events: list[str] = []
        with (
            mock.patch("timecapsulesmb.services.maintenance.reboot_device", side_effect=lambda *a, **k: events.append("reboot")),
            mock.patch("timecapsulesmb.services.maintenance.start_netbsd4_runtime_after_reboot",
                       side_effect=lambda *a, **k: events.append("start")),
        ):
            reboot_and_restart_sharing(CONNECTION, wait=True, netbsd4_autostart=None, callbacks=OperationCallbacks())
            reboot_and_restart_sharing(CONNECTION, wait=False, netbsd4_autostart=False, callbacks=OperationCallbacks(),
                                       after_reboot=lambda _connection: events.append("check"))
        self.assertEqual(events, ["reboot", "reboot"])


class NoClaimTests(unittest.TestCase):
    def test_a_whole_wipe_never_claims_a_volume(self) -> None:
        commands: list[str] = []
        device = FakeDevice()
        real = device.run_ssh

        def recording(connection, command, **kwargs):
            commands.append(command)
            return real(connection, command, **kwargs)

        device.run_ssh = recording
        device.run()
        self.assertTrue(commands)
        self.assertFalse(any("useVolume" in command for command in commands))



class KernelDiskLineTests(unittest.TestCase):
    def test_the_kernel_filter_keeps_the_wedge_lines(self) -> None:
        from timecapsulesmb.device.probe import DISK_EVIDENCE_COMMANDS
        dmesg = (
            "NetBSD 6.0 (TC8)\n"
            "wd0: <APPLE HDD ST3000DM001, AQ52>\n"
            "dk2 at wd0: APdata\n"
            "dk0 at sd0 (primary) deleted\n"
            "ath0: beacon miss\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "dmesg"
            fake.write_text(f"#!/bin/sh\ncat <<'EOF'\n{dmesg}EOF\n")
            fake.chmod(0o755)
            command = DISK_EVIDENCE_COMMANDS["remote_kernel_disk_messages"].replace("/sbin/dmesg", str(fake))
            proc = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True)
        self.assertEqual(proc.stdout.splitlines(), [
            "NetBSD 6.0 (TC8)", "wd0: <APPLE HDD ST3000DM001, AQ52>", "dk2 at wd0: APdata", "dk0 at sd0 (primary) deleted",
        ])


class DoctorDiskVerdictTests(unittest.TestCase):
    def results(self, disks, verdict=wipe.GptVerdict("blank")):
        """Checkup's disk lines past the SMART ones, from a MaSt listing
        `disks`, all mounted, with `gpt show` finding `verdict` on each disk."""
        from types import SimpleNamespace
        from timecapsulesmb.checks import doctor_steps, internal_disk
        from timecapsulesmb.device import disk_state
        from timecapsulesmb.device.probe import ManagerStartupAgeProbeResult
        from timecapsulesmb.device.storage import PayloadCopies
        from timecapsulesmb.checks.doctor_state import DoctorSink
        sink = DoctorSink(on_result=None, debug_fields={})
        with (
            mock.patch("timecapsulesmb.device.command.run_ssh", return_value=acp_ran(mast_xml(disks))),
            mock.patch.object(doctor_steps, "read_gpt_verdict_conn", return_value=verdict) as gpt,
            mock.patch.object(disk_state, "read_gpt_verdict_conn", gpt),
            mock.patch.object(disk_state, "probe_remote_airport_identity_conn",
                              return_value=AirportIdentityProbeResult("AirPort7,120", "120", "")),
            mock.patch.object(internal_disk, "read_payload_copies_conn", return_value=PayloadCopies(writable={
                f"/Volumes/{partition.device}": True for item in disks for partition in item.partitions})),
            mock.patch.object(doctor_steps, "read_in_memory_volumes_conn",
                              return_value=wipe.InMemoryCheck(wipe.EraseLog())) as in_memory,
        ):
            target = SimpleNamespace(connection=CONNECTION)
            listed = doctor_steps._doctor_check_disk_health(
                target, SimpleNamespace(remote_checks_enabled=True), ProcessSnapshotState(snapshot=IDLE_PS), sink)
            check = internal_disk.InternalDiskCheck(target, sink)
            check.look(listed, ManagerStartupAgeProbeResult(600.0, ""))
            check.report()
        self.gpt_disks = [call.args[1] for call in gpt.call_args_list]
        self.in_memory_read = in_memory.called
        return [(result.status, result.details["code"], result.message) for result in sink.results
                if result.details.get("code") not in ("disk_info", "disk_smart_failing")]

    def test_a_failed_seagate_alone_fails_and_no_table_is_read(self) -> None:
        [(status, code, message)] = self.results((disk(size=3950, partitions=()),))
        self.assertEqual((status, code), ("FAIL", ErrorCode.DISK_SEAGATE_FAILED))
        self.assertTrue(message.startswith(wipe.SEAGATE_FAILED_MESSAGE + " Restarting or reinstalling"), message)
        self.assertIn("do not erase the disk", message)
        # The URL stands apart from the sentence's punctuation.
        self.assertTrue(message.endswith(f"(replacement guide: {wipe.SEAGATE_FAILED_GUIDE_URL})"))
        # Its ROM cannot read sector 0: asking gpt about it would only wait.
        self.assertEqual(self.gpt_disks, [])

    def test_a_failed_seagate_beside_a_serving_usb_disk_still_warns(self) -> None:
        # File sharing works from the USB disk: a WARN.
        usb = disk(device="sd1", builtin=False, label="Disk 2", uuid=USB_UUID)
        [(status, code, message)] = self.results((disk(size=3950, partitions=()), usb))
        self.assertEqual((status, code), ("WARN", ErrorCode.DISK_SEAGATE_FAILED))
        self.assertIn("is a Seagate disk that has failed", message)
        self.assertTrue(self.in_memory_read)
        self.assertEqual(self.gpt_disks, [])

    def test_a_healthy_device_has_no_seagate_line(self) -> None:
        self.assertEqual(self.results((disk(),)), [])
        self.assertTrue(self.in_memory_read)

    def test_a_3950_mib_disk_listing_a_volume_is_an_ordinary_disk_that_serves(self) -> None:
        # Its volume is real to every other check, so it is no failed
        # Seagate and the volume checks run on it.
        self.assertEqual(self.results((disk(size=3950),)), [])
        self.assertTrue(self.in_memory_read)
        self.assertEqual(self.gpt_disks, [])

    def test_another_wrong_size_fails_without_offering_the_wipe_that_refuses_it(self) -> None:
        [(status, code, message)] = self.results((disk(size=1000, partitions=()),))
        self.assertEqual((status, code), ("FAIL", ErrorCode.DISK_SIZE_MISREPORTED))
        self.assertIn("reports only 1 GB, much smaller than it is; restart the device", message)
        self.assertNotIn("Wipe Internal Disk", message)
        self.assertEqual(self.gpt_disks, [])

    def test_a_foreign_disk_fails_with_what_gpt_found(self) -> None:
        from timecapsulesmb.checks.internal_disk import DOCTOR_CODE_DISK_NO_HFS_PARTITION
        [(status, code, message)] = self.results((disk(partitions=()),))
        self.assertEqual((status, code), ("FAIL", DOCTOR_CODE_DISK_NO_HFS_PARTITION))
        self.assertIn("This disk has no partitions.", message)
        [(status, code, message)] = self.results((disk(partitions=()),), wipe.GptVerdict("foreign", ("apfs",)))
        self.assertEqual((status, code), ("FAIL", DOCTOR_CODE_DISK_NO_HFS_PARTITION))
        self.assertIn("This disk is formatted as APFS.", message)
        self.assertIn("Wipe Internal Disk (`tcapsule wipe-internal-disk`) formats it", message)
        # A USB disk fails the same way, but the wipe never takes it.
        usb = disk(device="sd1", builtin=False, label="Disk 2", uuid=USB_UUID, partitions=())
        [(status, code, message)] = self.results((usb,), wipe.GptVerdict("foreign", ("apfs",)))
        self.assertEqual((status, code), ("FAIL", DOCTOR_CODE_DISK_NO_HFS_PARTITION))
        self.assertNotIn("Wipe Internal Disk", message)

    def test_a_failed_seagate_and_a_blank_usb_disk_each_get_their_line(self) -> None:
        from timecapsulesmb.checks.internal_disk import DOCTOR_CODE_DISK_NO_HFS_PARTITION
        usb = disk(device="sd1", builtin=False, label="Disk 2", uuid=USB_UUID, partitions=())
        found = self.results((disk(size=3950, partitions=()), usb))
        self.assertCountEqual([(status, code) for status, code, _ in found],
                              [("FAIL", ErrorCode.DISK_SEAGATE_FAILED), ("FAIL", DOCTOR_CODE_DISK_NO_HFS_PARTITION)])
        self.assertEqual(self.gpt_disks, ["sd1"])

    def test_an_apple_hfs_partition_that_has_not_mounted_is_not_offered_a_wipe(self) -> None:
        [(status, code, message)] = self.results((disk(partitions=()),), wipe.GptVerdict("apple_hfs", ("apple_hfs",)))
        self.assertEqual((status, code), ("FAIL", "internal_disk_not_in_use"))
        self.assertIn("unplug the device", message)
        self.assertNotIn("Wipe Internal Disk", message)


class WipeDiskOperationTests(unittest.TestCase):
    """The app's wipe-disk operation: Find Disks reads MaSt only, the first
    call stops at the confirmation, and the confirmed call wipes."""

    def call(self, params, *, evidence=None, error=None, plan_obj=None):
        from timecapsulesmb.app.ops import maintenance
        from timecapsulesmb.services.app import AppOperationError
        from timecapsulesmb.app.confirmations import AppConfirmationRequired
        context = mock.MagicMock()
        context.to_operation_callbacks.return_value = OperationCallbacks()
        target_plan = plan_obj or FakeDevice().plan(offer_install=True)
        with (
            mock.patch.object(maintenance, "open_request_device", return_value=CONNECTION) as opened,
            mock.patch.object(maintenance, "prepare_wipe", return_value=target_plan) as prepare,
            mock.patch.object(maintenance, "wipe_failing_evidence", return_value=evidence) as failing_evidence,
            mock.patch.object(maintenance, "run_wipe", side_effect=error,
                              return_value=wipe_disk.WipeOutcome(NEW_VOLUME_UUID, "Data", True)) as run_wipe,
        ):
            try:
                outcome = maintenance.wipe_disk_operation(params, context)
            except (AppConfirmationRequired, AppOperationError) as exc:
                outcome = exc
        self.mocks = {"opened": opened, "prepare": prepare, "run_wipe": run_wipe, "context": context,
                      "failing_evidence": failing_evidence}
        return outcome

    def test_the_first_call_stops_at_a_destructive_confirmation_then_the_confirmed_call_wipes(self) -> None:
        from timecapsulesmb.app.confirmations import AppConfirmationRequired
        first = self.call({})
        self.assertIsInstance(first, AppConfirmationRequired)
        request = first.confirmation
        self.assertEqual((request.presentation_id, request.risk), ("wipe-disk.confirm", "destructive"))
        self.assertEqual(set(request.context), {"disk", "disk_uuid", "volume_name"})
        # Data for the app to word and format itself, never English text or
        # raw format codes in a sentence.
        values = request.presentation_values
        self.assertEqual(set(values), {"disk", "size_mib", "volumes", "gpt_verdict", "formats"})
        self.assertEqual((values["disk"], values["size_mib"]), ("Disk 1", 1907729))
        self.assertEqual(values["volumes"], [{"name": "Data", "used_mib": 8977}])
        self.assertEqual((values["gpt_verdict"], values["formats"]), ("apple_hfs", ["apple_hfs"]))
        self.mocks["run_wipe"].assert_not_called()
        second = self.call({"confirmation_id": request.confirmation_id})
        self.assertTrue(second.ok)
        self.assertEqual((second.payload["offer_install"], second.payload["summary_key"]), (True, "wipe_disk_completed"))
        self.assertEqual((second.payload["disk"], second.payload["disk_label"]), ("sd0", "Disk 1"))
        self.mocks["run_wipe"].assert_called_once()

    def test_a_probe_that_meets_an_unexplained_error_wipes_nothing_and_suggests_no_unplug(self) -> None:
        from timecapsulesmb.app.ops import maintenance
        from timecapsulesmb.core.error_codes import unplug_may_help
        from timecapsulesmb.device.probe import ProbedDeviceState, ProbeResult, SshAccessStatus
        plan = FakeDevice().plan(offer_install=False)
        confirmed = {"confirmation_id": self.call({}, plan_obj=plan).confirmation.confirmation_id}
        for port_error, unplug in (("[Errno 65] No route to host, for an unknown reason", False), ("timed out", True)):
            closed = ProbeResult(SshAccessStatus.CLOSED, "SSH is not reachable yet.", "", "", "", "unknown", ssh_port_error=port_error)
            with self.subTest(port_error=port_error), \
                    mock.patch.object(maintenance, "probe_managed_connection_state", return_value=ProbedDeviceState(closed, compatibility=None)), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=port_error):
                error = self.call(confirmed, plan_obj=plan)
                self.assertEqual(error.code, "device_unreachable")
                self.assertIs(unplug_may_help(error), unplug)
                self.mocks["run_wipe"].assert_not_called()

    def test_a_failing_disk_asks_with_its_own_warning(self) -> None:
        from timecapsulesmb.device.disk_errors import kernel_evidence
        evidence = kernel_evidence(("sd0c: error reading fsbn 64",), disks=(disk(),))
        request = self.call({}, evidence=evidence).confirmation
        # One id whether or not the errors name the internal disk: a wipe's
        # warning always has its bad-sector sentence.
        self.assertEqual((request.presentation_id, request.action_title), ("wipe-disk.disk_failing", "Wipe Anyway"))
        self.assertEqual(request.title, "The Disk May Be Failing")
        # The warning follows what the wipe deletes, and is about this disk.
        self.assertTrue(request.message.startswith("Wipe Internal Disk deletes everything on this disk"))
        self.assertIn("This disk reported errors it could not recover from (sd0c: error reading fsbn 64), so it may be failing.",
                      request.message)
        self.assertTrue(request.message.endswith(
            "If a bad sector is the cause, wiping sometimes gets the disk working again, but the new volume may fail too. "
            "Wipe anyway?"))
        self.assertNotIn("will not fix", request.message)
        # Telemetry says what the warning was based on.
        self.mocks["context"].update_fields.assert_any_call(
            disk_failing_warned=True, disk_failing_cause="disk_failing", disk_failing_disk="internal",
            disk_failing_wipe_suggested=False,
        )
        self.mocks["failing_evidence"].assert_called_with(
            CONNECTION, self.mocks["prepare"].return_value, update_fields=self.mocks["context"].update_fields,
        )

    def test_a_wipe_error_keeps_its_code_and_reason(self) -> None:
        error = wipe_disk.WipeDiskError("x", code=ErrorCode.WIPE_DISK_CHANGED, reason="target_changed")
        first = self.call({})
        raised = self.call({"confirmation_id": first.confirmation.confirmation_id}, error=error)
        self.assertEqual(raised.code, ErrorCode.WIPE_DISK_CHANGED)
        self.mocks["context"].update_fields.assert_any_call(wipe_reason="target_changed")


class FailingEvidenceTests(unittest.TestCase):
    """Wipe Internal Disk's failing-disk warning is about the disk it wipes."""

    def evidence(self, plan, *, errors=(), problems=()):
        from timecapsulesmb.device import disk_errors
        with (
            mock.patch.object(disk_errors, "read_disk_errors_conn", return_value=errors),
            mock.patch.object(disk_errors, "manager_payload_problems", return_value=problems) as payload_problems,
        ):
            evidence = wipe_disk.wipe_failing_evidence(CONNECTION, plan)
        self.payload_problems = payload_problems
        return evidence

    def test_only_the_internal_disks_kernel_lines_count(self) -> None:
        internal4 = FakeDevice().plan(disk=disk(device="sd0"))
        internal6 = FakeDevice().plan(disk=disk(device="wd0"))
        wd0 = "wd0c: error reading fsbn 64 of 64-71 (wd0 bn 64; cn 0 tn 1 sn 1)"
        sd0 = "sd0a: error writing fsbn 128 of 128-135 (sd0 bn 128; cn 0 tn 2 sn 2)"
        sd1 = "sd1a: error writing fsbn 8 of 8-15 (sd1 bn 8; cn 0 tn 0 sn 8)"
        marvell = "NetBSD IAL (ERROR) [0 0] device error occured"
        # A USB disk's errors are no reason to warn about the internal disk.
        self.assertIsNone(self.evidence(internal4, errors=(sd1,)))
        self.assertIsNone(self.evidence(internal6, errors=(sd0,)))
        # Its own, named in the warning; the Marvell driver's are always the
        # internal disk's.
        self.assertIn(sd0, self.evidence(internal4, errors=(sd1, sd0)).text)
        self.assertIn(wd0, self.evidence(internal6, errors=(wd0,)).text)
        self.assertIn(marvell, self.evidence(internal4, errors=(marvell,)).text)
        # A name that only starts the same is another disk.
        self.assertIsNone(self.evidence(FakeDevice().plan(disk=disk(device="wd1")), errors=("wd10a: error reading fsbn 8",)))

    def test_unreadable_samba_files_count_only_when_they_may_be_on_this_disk(self) -> None:
        from timecapsulesmb.device.disk_errors import UNREADABLE_EVIDENCE
        from timecapsulesmb.device.probe import DISK_UNREADABLE_PROBLEMS
        problem = next(iter(DISK_UNREADABLE_PROBLEMS))
        self.assertEqual(self.evidence(FakeDevice().plan(offer_install=True), problems=(problem,)), UNREADABLE_EVIDENCE)
        self.assertIsNone(self.evidence(FakeDevice().plan(offer_install=False), problems=(problem,)))
        self.payload_problems.assert_not_called()

    def test_the_warning_names_this_disk(self) -> None:
        from timecapsulesmb.device.disk_errors import disk_failing_warning, kernel_evidence
        evidence = kernel_evidence(("sd0a: error writing fsbn 128",))
        self.assertTrue(disk_failing_warning(evidence, "wipe").startswith("This disk reported errors"))
        # The other operations keep their wording.
        self.assertTrue(disk_failing_warning(evidence, "repair").startswith("The device's disk reported errors"))


class WipeRecoveryTests(unittest.TestCase):
    def test_every_failure_left_for_the_user_after_the_zeroing_starts_says_to_restart_the_device(self) -> None:
        # File sharing is off from the zeroing on, and only a restart brings it
        # back: a card for a failure the run does not restart from says so.
        from timecapsulesmb.app.recovery import recovery_for
        left_to_restart = (
            (ErrorCode.WIPE_DISK_CONNECTION_LOST, "wipe_disk"), (ErrorCode.WIPE_DISK_NO_RESPONSE, "wipe_disk"),
            (ErrorCode.MANAGER_STOP_TIMEOUT, "wipe_disk"), (ErrorCode.WIPE_DISK_RESTART_NEEDED, "wipe_disk"),
            (ErrorCode.WIPE_DISK_CHANGED, "wipe_disk"), (ErrorCode.DISK_FAILING, "wipe_disk"),
            (ErrorCode.WIPE_DISK_NO_RESPONSE, "check_wipe"), (ErrorCode.WIPE_DISK_CONNECTION_LOST, "check_wipe"),
            (ErrorCode.DISK_FAILING, "check_wipe"), (ErrorCode.WIPE_DISK_BUSY, "erase_disk"),
            (ErrorCode.ACPD_BROKEN, "erase_disk"), (ErrorCode.DISK_NOT_RESPONDING, "erase_disk"),
            (ErrorCode.WIPE_DISK_ERASE_RUNNING, "wait_for_erase"),
        )
        def restart_step(code: ErrorCode, stage: str) -> bool:
            # A step to take, not the message: "Restarting the device now
            # could leave the disk unusable" is a warning against one.
            actions = recovery_for("wipe-disk", code, stage=stage)["actions"]
            return any("restart" in step.lower() or "unplug" in step.lower() for step in actions)

        for code, stage in left_to_restart:
            with self.subTest(code=code.value, stage=stage):
                self.assertTrue(restart_step(code, stage))
        # Before anything is written sharing is still on: diskd's own erase
        # gets no restart step.
        self.assertFalse(restart_step(ErrorCode.WIPE_DISK_BUSY, "probe_erase"))

    def test_the_outcome_names_the_code_for_sharing_that_did_not_start_again(self) -> None:
        # The CLI prints that code's next steps and the app shows its card.
        cases = (
            (wipe_disk.WipeOutcome("uuid", "Data", True), None),
            (wipe_disk.WipeOutcome("uuid", "Data", True, "no sharing"), ErrorCode.RUNTIME_NOT_RESTARTED),
            (wipe_disk.WipeOutcome("uuid", "Data", True, "stuck", ErrorCode.MANAGER_STOP_TIMEOUT),
             ErrorCode.MANAGER_STOP_TIMEOUT),
        )
        for outcome, code in cases:
            with self.subTest(outcome=outcome):
                self.assertEqual(outcome.error_code, code)

    def test_wipe_disks_own_errors_offer_no_wipe_disk_button_but_deploys_does(self) -> None:
        # Wipe Internal Disk's screen is the one showing its own errors.
        from timecapsulesmb.app.recovery import recovery_for
        own = [
            recovery_for("wipe-disk", code)
            for code in (ErrorCode.WIPE_DISK_RESTART_NEEDED, ErrorCode.WIPE_DISK_ERASE_RUNNING,
                         ErrorCode.WIPE_DISK_JOB_RUNNING, ErrorCode.WIPE_DISK_BUSY, ErrorCode.WIPE_DISK_CHANGED,
                         ErrorCode.WIPE_DISK_ERASE_FAILED)
        ] + [
            recovery_for("wipe-disk", ErrorCode.ACPD_BROKEN, stage="erase_disk"),
            recovery_for("wipe-disk", ErrorCode.DISK_FAILING, stage="check_wipe"),
        ]
        for recovery in own:
            with self.subTest(recovery["title"]):
                self.assertEqual(recovery["action_ids"], [])
        self.assertEqual(recovery_for("deploy", ErrorCode.DEPLOY_NO_HFS_PARTITION)["action_ids"], ["wipe_disk"])



def gpt_tables(geometry: wipe.DiskGeometry, names: tuple[str, ...], *, primary: bool = True, backup: bool = True,
               primary_entries_lba: int = 2) -> bytes:
    """What gpt_tables_command reads from a disk whose GPT has these
    partition names (both copies, or only one)."""
    import uuid as uuidlib
    size = geometry.sector_size
    table_sectors = wipe.GPT_TABLE_BYTES // size
    table = bytearray(table_sectors * size)
    for index, name in enumerate(names):
        entry = bytearray(128)
        entry[0:16] = uuidlib.UUID("48465300-0000-11aa-aa11-00306543ecac").bytes_le
        entry[16:32] = uuidlib.uuid4().bytes_le
        encoded = name.encode("utf-16-le")[:72]
        entry[56:56 + len(encoded)] = encoded
        table[index * 128:(index + 1) * 128] = entry

    def header(entries_lba: int) -> bytes:
        block = bytearray(size)
        block[:8] = b"EFI PART"
        block[72:80] = entries_lba.to_bytes(8, "little")
        block[80:84] = (128).to_bytes(4, "little")
        block[84:88] = (128).to_bytes(4, "little")
        return bytes(block)

    empty_table = bytes(len(table))
    head = (header(primary_entries_lba) + bytes(table)) if primary else bytes(size) + empty_table
    tail = (bytes(table) + header(geometry.sectors - 1 - table_sectors)) if backup else empty_table + bytes(size)
    return head + tail


FOUR_K = wipe.DiskGeometry(4096, 976754646, "0x1000", "0x3a3812d6")
APPLE = ("APconfig", "APswap", "APdata")


class GptLabelTests(unittest.TestCase):
    def test_names_from_either_table(self) -> None:
        for geometry in (TWO_TB, FOUR_K):
            with self.subTest(sector_size=geometry.sector_size):
                self.assertEqual(wipe.gpt_partition_names(gpt_tables(geometry, APPLE), geometry), APPLE + APPLE)
                # Only the backup copy left (its head was zeroed): still read.
                self.assertEqual(wipe.gpt_partition_names(gpt_tables(geometry, APPLE, primary=False), geometry), APPLE)
                self.assertEqual(
                    wipe.gpt_partition_names(gpt_tables(geometry, ("EFI System Partition", "Backup"), backup=False), geometry),
                    ("EFI System Partition", "Backup"),
                )

    def test_no_gpt_has_no_names_and_an_unreadable_one_is_none(self) -> None:
        self.assertEqual(wipe.gpt_partition_names(gpt_tables(TWO_TB, (), primary=False, backup=False), TWO_TB), ())
        full = gpt_tables(TWO_TB, APPLE)
        self.assertIsNone(wipe.gpt_partition_names(full[:-1], TWO_TB))
        self.assertIsNone(wipe.gpt_partition_names(b"", TWO_TB))
        # A valid header whose table lies outside what was read.
        self.assertIsNone(wipe.gpt_partition_names(gpt_tables(TWO_TB, APPLE, primary_entries_lba=4096), TWO_TB))

    def test_the_command_reads_both_ends_and_writes_nothing(self) -> None:
        for geometry, primary, backup in ((TWO_TB, "skip=1 count=33", "skip=3907029135 count=33"),
                                          (FOUR_K, "skip=1 count=5", "skip=976754641 count=5")):
            with self.subTest(sector_size=geometry.sector_size), tempfile.TemporaryDirectory() as tmp:
                log = Path(tmp) / "log"
                fake_dd = Path(tmp) / "dd"
                fake_dd.write_text(f'#!/bin/sh\necho "$*" >> {shlex.quote(str(log))}\n')
                fake_dd.chmod(0o755)
                command = wipe.gpt_tables_command("sd1", 2, geometry).replace("/bin/dd", str(fake_dd))
                subprocess.run(["/bin/sh", "-c", command], check=True)
                size = geometry.sector_size
                self.assertEqual(log.read_text().splitlines(), [
                    f"if=/dev/rsd1c bs={size} {primary}", f"if=/dev/rsd1c bs={size} {backup}",
                ])


class AppleLabelsElsewhereTests(unittest.TestCase):
    def check(self, others: dict[str, object], *, kernel: str | None = None, mast: tuple[str, ...] | None = None):
        """others: device -> GPT bytes, b"" for an unreadable geometry, or an
        exception the read raises. `mast` (default: all of them) are the disks
        MaSt lists; `kernel` is hw.disknames (default: the internal disk
        only)."""
        internal = disk()
        names = others if mast is None else mast
        disks = (internal, *(disk(device=name, builtin=False, uuid=USB_UUID) for name in names))
        commands: list[str] = []

        def read_text(_connection, command, *, timeout):
            commands.append(command)
            if command == wipe_disk.KERNEL_DISKS_COMMAND:
                return "md0 sd0 dk0 dk1 dk2\n" if kernel is None else kernel
            device = command.split()[-1]
            return "" if others.get(device) == b"" else drvctl_output("0x200", "0xe8e088b0")

        def capture(_connection, command, *, timeout):
            commands.append(command)
            answer = next(value for name, value in others.items() if f"/dev/r{name}c" in command)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with (
            mock.patch.object(wipe_disk, "_read_text", side_effect=read_text),
            mock.patch.object(wipe_disk, "run_ssh_capture_bytes", side_effect=capture),
        ):
            found = wipe_disk.disks_with_apple_labels(CONNECTION, disks, internal, 2)
        self.checked = found.checked
        return found.verdicts, commands

    def test_each_other_disk_gets_a_verdict(self) -> None:
        from timecapsulesmb.transport.errors import TransportError
        found, commands = self.check({
            "sd1": gpt_tables(TWO_TB, APPLE),
            "sd2": gpt_tables(TWO_TB, ("EFI System Partition", "Untitled")),
            "sd3": gpt_tables(TWO_TB, ()),
            "sd4": b"",
            "sd5": TransportError("timed out"),
            "sd6": gpt_tables(TWO_TB, ("Data", "APdata"), primary=False),
        })
        self.assertEqual(found, {"sd1": "apple_labels", "sd4": "unreadable", "sd5": "unreadable", "sd6": "apple_labels"})
        # Only the other disks are read, and only read.
        self.assertFalse(any("sd0" in command for command in commands if command != wipe_disk.KERNEL_DISKS_COMMAND))
        self.assertFalse(any("of=" in command for command in commands))

    def test_a_disk_only_the_kernel_lists_is_checked_too(self) -> None:
        # Just plugged in, or diskd slow: its wedges exist all the same.
        # Flash, the RAM disk and wedges are not disks with tables; a disk in
        # both lists is read once.
        found, commands = self.check(
            {"sd1": gpt_tables(TWO_TB, APPLE), "wd1": gpt_tables(TWO_TB, ("Backup",))},
            kernel="flash0 md0 sd0 dk0 dk1 dk2 sd1 dk3 wd1\n", mast=("wd1",),
        )
        self.assertEqual(found, {"sd1": "apple_labels"})
        self.assertEqual(self.checked, ("wd1", "sd1"))
        self.assertEqual(sum("/dev/rwd1c" in command for command in commands), 1)
        self.assertFalse(any(name in command for command in commands for name in ("flash0", "md0", "rdk")))

    def test_no_other_disk_reads_nothing_but_the_lists(self) -> None:
        found, commands = self.check({}, kernel="md0 sd0 dk0\n")
        self.assertEqual((found, commands, self.checked), ({}, [wipe_disk.KERNEL_DISKS_COMMAND], ()))

    def test_a_kernel_list_without_the_internal_disk_was_not_read_and_refuses(self) -> None:
        # An unreadable list (timeout, nothing printed) or one missing the
        # target would otherwise pass with no disk checked; MaSt's disks are
        # still read.
        for kernel in ("", "md0 flash0\n"):
            with self.subTest(kernel=kernel):
                found, _commands = self.check({"sd1": gpt_tables(TWO_TB, ("Backup",))}, kernel=kernel)
                self.assertEqual(found, {wipe_disk.KERNEL_DISKS_KEY: "unreadable"})
                self.assertEqual(self.checked, ("sd1",))
        # Both lists empty: still a refusal, not a pass.
        found, _commands = self.check({}, kernel="")
        self.assertEqual(found, {wipe_disk.KERNEL_DISKS_KEY: "unreadable"})

    def test_each_check_keeps_its_own_telemetry(self) -> None:
        callbacks = mock.MagicMock()
        answer = wipe_disk.OtherDisks(("sd1", "sd2"), {"sd2": "unreadable"})
        with mock.patch.object(wipe_disk, "disks_with_apple_labels", return_value=answer):
            with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                wipe_disk.require_no_apple_labels_elsewhere(CONNECTION, (disk(),), disk(), 2, callbacks=callbacks,
                                                            field="wipe_other_disks_confirmed")
        callbacks.update.assert_called_once_with(wipe_other_disks_confirmed={"sd2": "unreadable"},
                                                 wipe_other_disks_confirmed_checked=2)
        self.assertEqual(raised.exception.detail, "sd2: unreadable")

if __name__ == "__main__":
    unittest.main()


# Apple's diskd, asleep on the disk for minutes.
STUCK_DISKD = f"  204 1 204 D 572 tstile 0:03.00 diskd\n{PS_LISTING_END}"


class PersistenceAfterRestartTests(unittest.TestCase):
    """After the restart, only MaSt reads that answered can show the new
    volume gone; a run of reads that did not answer ends the wait unconfirmed,
    or with the verdict the read's fallback found."""

    def check(self, reads: list[object], listing: str = "") -> list[object]:
        answers = list(reads)
        asked: list[object] = []

        def read(_connection):
            answer = answers.pop(0)
            asked.append(answer)
            if isinstance(answer, BaseException):
                raise answer
            return read_text(answer if isinstance(answer, str) else mast_xml(answer))

        check = wipe_disk._check_persisted(
            FakeDevice().plan(), NEW_VOLUME_UUID, OperationCallbacks(), lambda _seconds: None)
        with mock.patch.object(wipe_disk, "read_mast_list_conn", side_effect=read), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing), \
                mock.patch.object(wipe_disk, "read_disk_evidence_conn", return_value={}) as self.evidence:
            check(CONNECTION)
        return asked

    def test_a_process_stuck_on_the_disk_is_named_before_the_disk_is_called_missing(self) -> None:
        # diskd stuck on the disk lists nothing.
        missing = [()] * wipe_disk.PERSIST_READS
        with self.assertRaises(DeviceError) as raised:
            self.check(missing, STUCK_DISKD)
        self.assertEqual(raised.exception.code, ErrorCode.DISK_NOT_RESPONDING)
        self.evidence.assert_not_called()
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.check(missing)
        self.assertEqual(raised.exception.code, ErrorCode.WIPE_DISK_MISSING_AFTER_RESTART)
        self.evidence.assert_called_once_with(CONNECTION, stop_at_failure=True)

    TIMEOUT = SshCommandTimeout("Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt")
    WITH_VOLUME = (disk(partitions=(MaStPartitionSnapshot("dk2", "Data", "hfs", uuid=NEW_VOLUME_UUID),)),)
    WITHOUT_VOLUME = (disk(partitions=()),)
    NO_LIST = failed_get("MaSt")
    CUT_OFF = '<?xml version="1.0"?>\n<plist><array>'

    def test_the_last_list_decides_between_a_lost_volume_and_a_missed_disk(self) -> None:
        # diskd lists the disk late, or without the volume first: only what it
        # still says at the end counts.
        cases = (
            ([()] * (wipe_disk.PERSIST_READS - 1) + [self.WITHOUT_VOLUME], ErrorCode.WIPE_DISK_ERASE_FAILED),
            ([self.WITHOUT_VOLUME] + [()] * (wipe_disk.PERSIST_READS - 1), ErrorCode.WIPE_DISK_MISSING_AFTER_RESTART),
            # An unread list at the very end is not an empty one.
            ([self.WITHOUT_VOLUME] * (wipe_disk.PERSIST_READS - 1) + [self.NO_LIST], ErrorCode.WIPE_DISK_ERASE_FAILED),
        )
        for reads, code in cases:
            with self.subTest(code=code, last=reads[-1]), self.assertRaises(wipe_disk.WipeDiskError) as raised:
                self.check(reads)
            self.assertEqual(raised.exception.code, code)
        self.assertEqual(len(self.check([()] * 5 + [self.WITH_VOLUME])), 6)

    def test_reads_that_never_answer_leave_the_volume_unconfirmed_after_three(self) -> None:
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.check([self.TIMEOUT] * wipe_disk.PERSIST_READS)
        self.assertEqual((raised.exception.code, raised.exception.reason),
                         (ErrorCode.WIPE_DISK_UNCONFIRMED, "unconfirmed"))
        self.assertEqual(raised.exception.message, wipe_disk.UNCONFIRMED_MESSAGE)

    def test_a_verdict_the_fallback_found_is_raised_instead(self) -> None:
        from timecapsulesmb.device.storage import StorageDeviceError
        stuck = StorageDeviceError("disk stopped responding", code=ErrorCode.DISK_NOT_RESPONDING)
        with self.assertRaises(StorageDeviceError) as raised:
            self.check([self.TIMEOUT, stuck, self.TIMEOUT, self.TIMEOUT])
        self.assertIs(raised.exception, stuck)

    def test_a_verdict_from_before_a_usable_answer_is_dropped(self) -> None:
        # ACPd answered after the read that found it silent: the run that
        # follows says nothing about ACPd, so the volume is only unconfirmed.
        from timecapsulesmb.device.storage import StorageDeviceError
        silent = StorageDeviceError("ACPd silent", code=ErrorCode.ACPD_BROKEN)
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.check([self.TIMEOUT, silent, self.WITHOUT_VOLUME, self.TIMEOUT, self.TIMEOUT, self.TIMEOUT])
        self.assertEqual((raised.exception.code, raised.exception.reason),
                         (ErrorCode.WIPE_DISK_UNCONFIRMED, "unconfirmed"))

    def test_a_remote_error_is_no_verdict(self) -> None:
        # remote_error names no cause, so the run ends unconfirmed.
        from timecapsulesmb.device.storage import StorageDeviceError
        unnamed = StorageDeviceError("acp failed", code=ErrorCode.REMOTE_ERROR)
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.check([unnamed, self.TIMEOUT, unnamed])
        self.assertEqual((raised.exception.code, raised.exception.reason),
                         (ErrorCode.WIPE_DISK_UNCONFIRMED, "unconfirmed"))
        self.assertIsInstance(raised.exception.__cause__, StorageDeviceError)

    def test_an_uncoded_device_error_is_no_verdict(self) -> None:
        from timecapsulesmb.device.storage import StorageDeviceError
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.check([StorageDeviceError("no code")] * 3)
        self.assertEqual(raised.exception.code, ErrorCode.WIPE_DISK_UNCONFIRMED)

    def test_output_that_cannot_be_parsed_counts_as_no_usable_answer(self) -> None:
        for output in (self.NO_LIST, self.CUT_OFF, ""):
            with self.subTest(output=output), self.assertRaises(wipe_disk.WipeDiskError) as raised:
                self.check([output] * wipe_disk.PERSIST_READS)
            self.assertEqual(raised.exception.code, ErrorCode.WIPE_DISK_UNCONFIRMED)
            self.assertEqual(raised.exception.message, wipe_disk.UNCONFIRMED_MESSAGE)

    def test_a_dropped_connection_counts_as_no_usable_answer(self) -> None:
        dropped = SshNetworkError("Connection closed by remote host")
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.check([dropped] * wipe_disk.PERSIST_READS)
        self.assertEqual(raised.exception.code, ErrorCode.WIPE_DISK_UNCONFIRMED)
        self.assertIs(raised.exception.__cause__, dropped)

    def test_two_reads_without_an_answer_do_not_end_the_wait(self) -> None:
        asked = self.check([self.CUT_OFF, self.TIMEOUT, self.WITHOUT_VOLUME,
                            self.NO_LIST, self.TIMEOUT, self.WITH_VOLUME])
        self.assertEqual(len(asked), 6)

    def test_a_late_answer_with_the_volume_confirms_it(self) -> None:
        asked = self.check([self.TIMEOUT, self.TIMEOUT, self.WITH_VOLUME])
        self.assertEqual(len(asked), 3)

    def test_answered_reads_without_the_volume_show_it_gone(self) -> None:
        # Reads that answer reset the run, so a few unanswered ones between
        # them do not end the wait early.
        reads = [self.WITHOUT_VOLUME, self.TIMEOUT, self.TIMEOUT] * 7
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            self.check(reads[:wipe_disk.PERSIST_READS])
        self.assertEqual((raised.exception.code, raised.exception.reason),
                         (ErrorCode.WIPE_DISK_ERASE_FAILED, "not_persisted"))


class UnlistedDisksTests(unittest.TestCase):
    def test_a_disk_list_that_does_not_come_back_refuses_without_blaming_another_disk(self) -> None:
        # Nothing says another disk is there, but nothing rules one out: the
        # wipe stops with nothing changed and its own code.
        internal = disk()
        with mock.patch.object(wipe_disk, "_read_text", return_value=None) as read, \
                mock.patch.object(wipe_disk, "run_ssh_capture_bytes") as capture:
            with self.assertRaises(wipe_disk.WipeDiskError) as raised:
                wipe_disk.disks_with_apple_labels(CONNECTION, (internal,), internal, 2)
        self.assertEqual((raised.exception.code, raised.exception.reason),
                         (ErrorCode.WIPE_DISK_CHECK_UNANSWERED, "disks_unlisted"))
        read.assert_called_once()
        capture.assert_not_called()
        from timecapsulesmb.app.recovery import recovery_for
        card = recovery_for("wipe-disk", ErrorCode.WIPE_DISK_CHECK_UNANSWERED)
        self.assertIn("Nothing on the disk was changed", card["message"])
        self.assertNotIn("USB", " ".join(card["actions"]))
