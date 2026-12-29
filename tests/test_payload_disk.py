"""Install's disk choice (services.payload_disk, select_deploy_payload_home):
which disk, what it asks first, and what it says about it."""
from __future__ import annotations

import itertools
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import get_args
from unittest import mock

from tests import disk_lists
from tests.disk_lists import (
    found_text,
    INTERNAL,
    INTERNAL_BLANK,
    INTERNAL_FAILED,
    INTERNAL_LOST,
    INTERNAL_SMART,
    NO_SPACE,
    OTHER_REFUSAL,
    READ_ONLY,
    USB,
    USB2,
    USB_BLANK,
    first_that_works,
    list_of,
    listed_disk,
)
from timecapsulesmb.core.error_codes import ErrorCode, about_usb_disk
from timecapsulesmb.app.recovery import recovery_for
from timecapsulesmb.device.disk_errors import (
    PREFLIGHT_WORDS,
    SMART_EVIDENCE,
    UNREADABLE_EVIDENCE,
    DiskFailingError,
    kernel_evidence,
)
from timecapsulesmb.device.disk_state import DISK_OUTCOMES, DiskFailing, DiskState
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.storage import (
    MaStDiscoveryResult,
    PayloadCopies,
    VolumeClaims,
    read_payload_copies_conn,
)
from timecapsulesmb.device.wipe import GptVerdict
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.deploy import (
    DeployDeviceError,
    _no_volume_listed_error,
    explained_by_disk_errors,
    select_deploy_payload_home,
)
from timecapsulesmb.services.payload_disk import (
    USB_QUESTION_DISK_ERRORS,
    USB_QUESTION_RESTART,
    INTERNAL_DISK_OUT_TEXTS,
    internal_disk_out_key,
    internal_disk_out_text,
    usb_question_text,
)
from timecapsulesmb.services.runtime import DiskCheckRunningError
from timecapsulesmb.transport.errors import SshCommandTimeout, SshConnectionLostError
from timecapsulesmb.transport.ssh import SshConnection

CONNECTION = SshConnection("root@10.0.0.2", "pw", "")


def runs_from(volume: str) -> str:
    """The smb.conf the manager wrote for the copy on `volume`."""
    return f"[Data]\n    xattr_tdb:file = /Volumes/{volume}/.samba4/private/xattr.tdb\n"


class Choosing(unittest.TestCase):
    def choose(self, disks, *, broken=(), verdict="blank", extreme=False, installed="", found=(), writable=None,
               logged=None, no_room=(), jobs=(), conf="", unread=None, **run):
        """One choice on a device listing `disks` (a discovery, or its disks),
        where the volumes in `broken` do not mount or refuse the test write
        (disk_lists.first_that_works). `installed`: the volume the Flash config
        names ("" for an install that names none); `found`: the volumes with
        its files when that one is not listed; `writable`: the mount table; `no_room`: the volumes the install does not fit on; `jobs`: the
        process listings, in turn, the last one staying; `conf`: the smb.conf
        in RAM; `unread`: the timeout that kept the config from being read."""
        discovery = disks if isinstance(disks, MaStDiscoveryResult) else list_of(*disks)
        self.fields: dict[str, object] = {}
        self.wait = mock.Mock(return_value=discovery)
        self.touched: list[str] = []
        listings = [*jobs] or [disk_lists.IDLE_PS]

        copies = PayloadCopies(disk_lists.UUIDS.get(installed, installed),
                               frozenset(f"/Volumes/{part}" for part in found), writable)

        with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", self.wait), \
                mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn",
                           side_effect=first_that_works(broken, self.touched)), \
                mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes"), \
                mock.patch("timecapsulesmb.device.disk_state.read_gpt_verdict_conn",
                           return_value=GptVerdict(verdict)) as self.gpt, \
                mock.patch("timecapsulesmb.services.deploy.read_gpt_verdict_conn", self.gpt), \
                mock.patch("timecapsulesmb.services.deploy.read_disk_evidence_conn", return_value={}), \
                mock.patch("timecapsulesmb.device.acpd.read_processes",
                           side_effect=lambda _c: listings.pop(0) if len(listings) > 1 else listings[0]) as self.processes, \
                mock.patch("timecapsulesmb.device.acpd.pause"), \
                mock.patch("timecapsulesmb.device.probe.read_active_smb_conf_conn", return_value=conf) as self.conf_read, \
                mock.patch("timecapsulesmb.services.deploy.read_payload_copies_conn", side_effect=unread, return_value=copies) as self.config_read:
            return select_deploy_payload_home(
                CONNECTION, dry_run=False, payload_dir_name=".samba4", mount_wait_seconds=1,
                callbacks=OperationCallbacks(update_fields=self.fields.update),
                claims=VolumeClaims(), no_internal_disk=extreme, logged=logged,
                has_room=lambda volume: volume.partition_device not in no_room, **run,
            )

    HERE = {"installed": "dk5"}


class DiskChoiceTests(Choosing):
    def test_each_state_of_the_internal_disk_beside_a_working_usb_disk(self) -> None:
        cases = (
            ("works", (INTERNAL, USB), {}, "usable", None),
            ("not listed", (USB,), {}, "not_listed", "restart"),
            ("does not mount", (INTERNAL, USB), {"broken": {"dk2"}}, "not_mounted", "restart"),
            ("read-only", (INTERNAL, USB), {"broken": {"dk2": READ_ONLY}}, "read_only", "repair"),
            ("full", (INTERNAL, USB), {"broken": {"dk2": NO_SPACE}}, "full", "full"),
            ("no volume, its table unread", (INTERNAL_BLANK, USB), {"verdict": "unreadable"}, "table_unreadable",
             "restart"),
            ("no volume, Apple's layout", (INTERNAL_BLANK, USB), {"verdict": "apple_hfs"}, "volume_not_listed",
             "restart"),
            ("blank", (INTERNAL_BLANK, USB), {}, "blank", "format"),
            ("another system's", (INTERNAL_BLANK, USB), {"verdict": "foreign"}, "foreign", "format"),
            ("failed", (INTERNAL_FAILED, USB), {}, "seagate_failed", "replace"),
        )
        for name, disks, device, reason, asked in cases:
            with self.subTest(name):
                choice = self.choose(disks, **device)
                self.assertEqual(choice.internal.reason, reason)
                self.assertEqual(choice.payload_home.volume_root, "/Volumes/dk5" if asked else "/Volumes/dk2")
                self.assertEqual((choice.replaces_internal, choice.needs_question), (asked is not None,) * 2)
                self.assertEqual(self.fields["internal_disk_state"], reason)
                self.assertEqual(self.fields["payload_disk"], "usb" if asked else "internal")
                # The caller records what became of a question it asked.
                self.assertEqual(self.fields.get("usb_question"), None if asked else "not_needed")
                if asked:
                    self.assertEqual(internal_disk_out_key(choice.internal), asked)
                    for client, end in (("app", f" {USB_QUESTION_RESTART}"), ("cli", "")):
                        # The CLI asks about the restart in its own prompt.
                        question = choice.question(client=client)
                        self.assertTrue(question.startswith(INTERNAL_DISK_OUT_TEXTS[asked].split("{")[0]))
                        self.assertTrue(question.endswith(usb_question_text("Backups") + end))
                # The partition table is read only when it decides the reason.
                self.assertEqual(self.gpt.called, reason in {"table_unreadable", "volume_not_listed", "blank", "foreign"})

    def test_the_question_names_an_operation_only_where_it_may_help(self) -> None:
        for disks, device, wipe, repair in (((USB,), {}, False, False), ((INTERNAL_BLANK, USB), {}, True, False),
                                            ((INTERNAL_FAILED, USB), {}, False, False),
                                            ((INTERNAL, USB), {"broken": {"dk2"}}, False, False),
                                            ((INTERNAL, USB), {"broken": {"dk2": NO_SPACE}}, False, False),
                                            ((INTERNAL, USB), {"broken": {"dk2": OTHER_REFUSAL}}, False, False),
                                            ((INTERNAL, USB), {"broken": {"dk2": READ_ONLY}}, False, True)):
            choice = self.choose(disks, **device)
            with self.subTest(choice.internal.reason):
                self.assertEqual("“Wipe Internal Disk”" in choice.question(), wipe)
                self.assertEqual("wipe-internal-disk" in choice.question(client="cli"), wipe)
                self.assertEqual("“Disk Repair”" in choice.question(), repair)
                self.assertEqual("`tcapsule fsck`" in choice.question(client="cli"), repair)
                # Only a full disk is one to delete files from, before another install.
                full = choice.internal.reason == "full"
                self.assertEqual("Delete files" in choice.question(), full)
                self.assertEqual("run “Install / Update Samba” again" in choice.question(), full)
                self.assertEqual("run `tcapsule deploy` again" in choice.question(client="cli"), full)
                self.assertNotIn(USB_QUESTION_DISK_ERRORS, choice.question())
                self.assertTrue(choice.question(usb_errors=True).endswith(f"\n\n{USB_QUESTION_DISK_ERRORS}"))

    def test_errors_on_the_internal_disk_come_before_what_else_may_help(self) -> None:
        """Repairing, restarting or wiping a disk that may be failing is no
        first step. A disk known to have failed says that."""
        internal = list_of(INTERNAL, USB).disks
        usb_only = list_of(USB).disks
        logged = (
            (kernel_evidence(("wd0a: error reading fsbn 8",), disks=internal), True),
            # An internal disk's lines, though the device lists none.
            (kernel_evidence(("wd0a: error reading fsbn 8",), disks=usb_only), True),
            (kernel_evidence(("wd0a: error reading fsbn 8",)), True),
            (kernel_evidence(("sd1a: error reading fsbn 8",), disks=internal), False),
            (kernel_evidence(("sd1a: error reading fsbn 8",)), False),
            (UNREADABLE_EVIDENCE, False),
            (SMART_EVIDENCE, False),
            (None, False),
        )
        states = (((USB,), {}, "restart"), ((INTERNAL, USB), {"broken": {"dk2": READ_ONLY}}, "repair"),
                  ((INTERNAL, USB), {"broken": {"dk2": NO_SPACE}}, "full"), ((INTERNAL_BLANK, USB), {}, "format"),
                  ((INTERNAL_FAILED, USB), {}, "replace"))
        self.assertEqual({outcome for *_rest, outcome in states} | {"failing", "failing_smart"}, {*INTERNAL_DISK_OUT_TEXTS})
        for disks, device, outcome in states:
            for evidence, about_internal in logged:
                choice = self.choose(disks, logged=evidence, **device)
                key = "failing" if about_internal and outcome != "replace" else outcome
                with self.subTest(outcome=outcome, disk=evidence and evidence.disk, line=evidence and evidence.line):
                    self.assertEqual(internal_disk_out_key(choice.internal), key)
                    for client in ("app", "cli"):
                        first = choice.question(client=client).split("\n\n")[0]
                        self.assertEqual(first, INTERNAL_DISK_OUT_TEXTS[key].format(**PREFLIGHT_WORDS[client]))
        # The disk's own verdict says more than one boot's errors.
        choice = self.choose((INTERNAL_SMART, USB), broken={"dk2": READ_ONLY}, logged=logged[0][0])
        self.assertTrue(choice.question().startswith(INTERNAL_DISK_OUT_TEXTS["failing_smart"]))

    def test_the_question_never_names_a_step_that_risks_a_failing_disks_files(self) -> None:
        for reason, failing, client in itertools.product(DISK_OUTCOMES, get_args(DiskFailing), ("app", "cli")):
            if reason in ("usable", "seagate_failed"):
                continue
            with self.subTest(reason, failing=failing, client=client):
                text = internal_disk_out_text(DiskState(reason, failing=failing), client)
                self.assertNotRegex(text, r"(?i)restart|plug|wipe|disk repair|fsck|delete")
                self.assertIn("Copy off the files you need first", text)

    def test_only_an_internal_disk_a_wipe_can_help_gets_the_wipe_button(self) -> None:
        # By state: how the device lists the disk, and what Install finds.
        internals = {
            "not_listed": ((), {}), "blank": ((INTERNAL_BLANK,), {}), "foreign": ((INTERNAL_BLANK,), {"verdict": "foreign"}),
            "volume_not_listed": ((INTERNAL_BLANK,), {"verdict": "apple_hfs"}),
            "table_unreadable": ((INTERNAL_BLANK,), {"verdict": "unreadable"}),
            "soft_disconnected": ((INTERNAL_LOST,), {}), "seagate_failed": ((INTERNAL_FAILED,), {}),
            "size_misreported": ((disk_lists.INTERNAL_WRONG_SIZE,), {}),
            "not_mounted": ((INTERNAL,), {"broken": {"dk2": None}}),
            "read_only": ((INTERNAL,), {"broken": {"dk2": READ_ONLY}}),
            "not_writable": ((INTERNAL,), {"broken": {"dk2": OTHER_REFUSAL}}),
            "full": ((INTERNAL,), {"broken": {"dk2": NO_SPACE}}),
        }
        usbs = ((), {}), ((USB_BLANK,), {}), *(((USB,), {"dk5": refusal}) for refusal in (None, READ_ONLY, NO_SPACE, OTHER_REFUSAL))
        for (state, (internal, device)), (usb, broken) in itertools.product(internals.items(), usbs):
            with self.subTest(state, usb=len(usb), usb_problem=broken), self.assertRaises(DeployDeviceError) as raised:
                self.choose((*internal, *usb), **{**device, "broken": {**device.get("broken", {}), **broken}})
            error = raised.exception
            card = recovery_for("deploy", error.code, stage="select_payload_home", no_internal_disk=about_usb_disk(error))
            offered = "wipe_disk" in card["action_ids"] or any("Wipe Internal Disk" in step for step in card["actions"])
            with self.subTest(state, usb=len(usb), usb_problem=broken, code=error.code):
                self.assertEqual(offered, state in ("blank", "foreign", "full"))

    def internal_errors(self):
        return kernel_evidence(("wd0a: error reading fsbn 8",), disks=list_of(INTERNAL, USB).disks)

    def test_samba_is_not_moved_from_its_usb_disk_to_a_failing_internal_one(self) -> None:
        failing = (("errors", INTERNAL, self.internal_errors()), ("smart", INTERNAL_SMART, None))
        for name, internal, logged in failing:
            with self.subTest(name):
                choice = self.choose((internal, USB), logged=logged, **self.HERE)
                self.assertEqual((choice.payload_home.volume_root, self.touched), ("/Volumes/dk5", ["dk5"]))
                self.assertFalse(choice.needs_question or choice.replaces_internal)
                self.assertEqual((choice.internal.failing, choice.summary.key), (name, "deploy.usb_disk_chosen"))
                # Nobody tried the internal disk, so nothing is recorded of it.
                self.assertNotIn("internal_disk_state", self.fields)
                # The user still hears that the disk with their files is failing.
                self.assertEqual(choice.internal_evidence(logged).cause,
                                 "disk_failing" if name == "errors" else "disk_failing_smart")
                # Without this install on a USB disk, it goes where it belongs.
                choice = self.choose((internal, USB), logged=logged)
                self.assertEqual(choice.payload_home.volume_root, "/Volumes/dk2")
                # The USB disk with the install does not work: the internal one is next.
                choice = self.choose((internal, USB, USB2), logged=logged, broken={"dk5"}, **self.HERE)
                self.assertEqual((choice.payload_home.volume_root, self.touched), ("/Volumes/dk2", ["dk5", "dk2"]))
        # The USB disk's own errors keep nobody off the internal one.
        usb = kernel_evidence(("sd1a: error reading fsbn 8",), disks=list_of(INTERNAL, USB).disks)
        self.assertEqual(self.choose((INTERNAL, USB), logged=usb, **self.HERE).payload_home.volume_root, "/Volumes/dk2")

    def test_an_install_that_names_no_volume_stays_where_samba_runs(self) -> None:
        # Only the smb.conf the manager wrote tells which copy runs.
        failing = {"logged": self.internal_errors()}
        for name, disks, device, volume in (
            ("on the USB disk", (INTERNAL, USB), {"conf": runs_from("dk5")}, "dk5"),
            ("on the second USB disk", (INTERNAL, USB, USB2), {"conf": runs_from("dk6")}, "dk6"),
            ("on the internal disk", (INTERNAL, USB), {"conf": runs_from("dk2")}, "dk2"),
            ("on a USB disk that is gone", (INTERNAL, USB), {"conf": runs_from("dk9")}, "dk2"),
            # Samba has not started since the boot: nothing says where it was.
            ("nowhere", (INTERNAL, USB), {}, "dk2"),
            # The config is the better answer, and is not asked about twice.
            ("the config names the USB disk", (INTERNAL, USB), {**self.HERE, "conf": runs_from("dk2")}, "dk5"),
        ):
            for asking in (False, True):
                with self.subTest(name, asking=asking):
                    choice = self.choose(disks, asking=asking, **{**failing, **device})
                    self.assertEqual(choice.payload_home.volume_root, f"/Volumes/{volume}")
                    self.assertFalse(choice.needs_question)
                    self.assertEqual(self.conf_read.called, "installed" not in device)

    def test_an_install_that_names_no_volume_is_not_asked_about_the_usb_disk_it_runs_on(self) -> None:
        for name, disks, device, disk, asked, summary in (
            ("the only disk", (USB,), {"conf": runs_from("dk5")}, "Backups", False, "deploy.usb_disk_instead"),
            ("the second USB disk", (USB, USB2), {"conf": runs_from("dk6")}, "Media", False, "deploy.usb_disk_instead"),
            ("the internal disk works again", (INTERNAL, USB), {"conf": runs_from("dk5")}, "Data", False,
             "deploy.back_to_internal"),
            ("it ran from the internal disk", (USB,), {"conf": runs_from("dk2")}, "Backups", True, "deploy.usb_disk_instead"),
            ("Samba has not started since the boot", (USB,), {}, "Backups", True, "deploy.usb_disk_instead"),
        ):
            with self.subTest(name):
                choice = self.choose(disks, **device)
                self.assertEqual((choice.disk_name, choice.needs_question, choice.summary.key), (disk, asked, summary))

    def test_a_failing_internal_disk_is_not_chosen_while_the_running_copy_is_unknown(self) -> None:
        slow = SshCommandTimeout("slow")
        for asking in (False, True):
            with self.subTest(asking=asking), self.assertRaises(SshCommandTimeout) as raised:
                self.choose((INTERNAL, USB), logged=self.internal_errors(), unread=slow, asking=asking)
            self.assertIs(raised.exception, slow)
            self.assertEqual(self.touched, [])
        # With no USB disk there is nothing to choose, so nothing is read.
        choice = self.choose((INTERNAL,), logged=self.internal_errors(), unread=slow)
        self.assertEqual(choice.payload_home.volume_root, "/Volumes/dk2")
        self.config_read.assert_not_called()
        self.conf_read.assert_not_called()

    def test_an_internal_disk_without_room_is_a_full_one(self) -> None:
        for asking in (False, True):
            with self.subTest(asking=asking):
                choice = self.choose((INTERNAL, USB), no_room={"dk2"}, writable={"/Volumes/dk2": True, "/Volumes/dk5": True},
                                     asking=asking)
                self.assertEqual((choice.payload_home.volume_root, choice.internal.reason), ("/Volumes/dk5", "full"))
                self.assertTrue(choice.needs_question)
        # With nothing to turn to, the check before the first change says it.
        self.assertEqual(self.choose((INTERNAL,), no_room={"dk2"}).payload_home.volume_root, "/Volumes/dk2")
        # The USB disk does not work either: the error is the internal disk's.
        with self.assertRaises(DeployDeviceError) as raised:
            self.choose((INTERNAL, USB), no_room={"dk2"}, broken={"dk5"})
        self.assertEqual((raised.exception.code, raised.exception.disk), (ErrorCode.DEPLOY_DISK_FULL, "internal"))

    def test_a_sleeping_usb_disk_that_holds_the_install_is_the_only_one_mounted(self) -> None:
        asleep = {"installed": "dk6", "writable": {"/Volumes/dk5": True}}
        for asking in (False, True):
            with self.subTest(asking=asking):
                choice = self.choose((USB, USB2), asking=asking, **asleep)
                self.assertEqual((choice.disk_name, self.touched, choice.needs_question), ("Media", ["dk6"], False))
        for asking in (False, True):
            with self.subTest("one USB disk", asking=asking):
                choice = self.choose((USB,), asking=asking, **self.HERE, writable={})
                self.assertEqual((choice.disk_name, self.touched, choice.needs_question), ("Backups", ["dk5"], False))
        # An Extreme asks nothing about its disks, so it wakes none before the yes.
        choice = self.choose((USB, USB2), extreme=True, asking=True, **asleep)
        self.assertEqual((choice.disk_name, self.touched), ("Media", []))
        # The internal disk works, but it is failing: Samba stays where it is.
        choice = self.choose((INTERNAL_SMART, USB, USB2), **asleep)
        self.assertEqual((choice.disk_name, self.touched), ("Media", ["dk6"]))
        # It does not mount: asked of it once, and the other one is used.
        choice = self.choose((INTERNAL_SMART, USB, USB2), broken={"dk2", "dk6"}, **asleep)
        self.assertEqual((choice.disk_name, self.touched), ("Backups", ["dk6", "dk2", "dk5"]))

    def test_a_disk_being_formatted_is_waited_for_before_anything_is_said_of_it(self) -> None:
        formatting, idle = disk_lists.FORMATTING_PS, disk_lists.IDLE_PS
        # It ends while Install waits: the disks are read again.
        for name, disks, broken in (("beside a USB disk", (INTERNAL_BLANK, USB), ()), ("no other disk", (INTERNAL_BLANK,), ()),
                                    ("the USB disk does not mount", (INTERNAL_BLANK, USB), {"dk5"})):
            with self.subTest(name):
                try:
                    self.choose(disks, broken=broken, jobs=(
                        *([idle] if len(disks) == 1 else []), formatting, formatting, idle))
                except DeployDeviceError as error:
                    self.assertEqual(error.code, ErrorCode.DEPLOY_NO_HFS_PARTITION)
                self.assertEqual(self.wait.call_count, 2)
        # It goes on: no question and no advice to wipe a disk being formatted.
        for disks in ((INTERNAL_BLANK, USB), (USB,)):
            with self.subTest(disks=disks), self.assertRaises(DiskCheckRunningError) as raised:
                self.choose(disks, jobs=(formatting,))
            self.assertEqual(raised.exception.code, ErrorCode.DISK_FORMAT_RUNNING)
        # Nothing is asked of a device whose internal disk works.
        self.choose((INTERNAL, USB), jobs=(formatting,))
        self.processes.assert_not_called()

    def test_a_yes_for_the_usb_disk_says_so_when_the_internal_one_is_back(self) -> None:
        uuid = list_of(USB).volumes[0].adisk_uuid
        choice = self.choose((INTERNAL, USB), usb_agreed=lambda volume: volume == uuid)
        self.assertEqual((choice.payload_home.volume_root, choice.summary.key), ("/Volumes/dk2", "deploy.internal_disk_back"))
        # No yes, or a yes for a disk that is gone, changes nothing here.
        self.assertIsNone(self.choose((INTERNAL, USB)).summary)
        self.assertIsNone(self.choose((INTERNAL, USB), usb_agreed=lambda volume: False).summary)

    def test_an_extreme_says_which_disk_it_uses_when_that_is_not_plain(self) -> None:
        for name, disks, installed, said in (
            ("its only disk", (USB,), "dk5", False),
            ("a first install", (USB,), "", False),
            ("one of two disks", (USB, USB2), "dk5", True),
            ("the disk it was on is not connected", (USB,), "dk6", True),
        ):
            with self.subTest(name):
                summary = self.choose(disks, extreme=True, installed=installed).summary
                self.assertEqual(summary and (summary.key, summary.args), ("deploy.usb_disk_chosen", ("Backups",)) if said else None)

    def test_an_install_already_on_the_usb_disk_is_not_asked_about(self) -> None:
        choice = self.choose((USB,), **self.HERE)
        self.assertTrue(choice.replaces_internal)
        self.assertFalse(choice.needs_question)
        self.assertEqual(choice.summary.text, "The internal disk could not be used, so the install uses the USB disk “Backups”.")
        self.assertEqual(self.fields["usb_question"], "not_needed")

    def test_only_the_install_the_device_runs_counts_as_already_there(self) -> None:
        cases = (
            # This one may hold the copy of an install from before that one.
            ("Samba is on the internal disk", "dk2"),
            ("Samba is on a USB disk that is not connected", "dk6"),
            ("the config names no volume", ""),
        )
        for name, installed in cases:
            with self.subTest(name):
                self.assertTrue(self.choose((USB,), installed=installed).needs_question)

    def test_the_usb_disk_that_came_back_under_another_id_is_no_new_place(self) -> None:
        choice = self.choose((USB, USB2), installed="another id", found=("dk6",))
        self.assertEqual((choice.disk_name, choice.needs_question), ("Media", False))
        # Every listed volume, for the read to tell a changed ID by; an install
        # that names none gets no search.
        self.config_read.assert_called_once_with(CONNECTION, list_of(USB, USB2).volumes, look=False)

    def test_the_usb_disk_holding_this_install_comes_before_another(self) -> None:
        choice = self.choose((USB, USB2), installed="dk6")
        self.assertEqual(choice.disk_name, "Media")
        self.assertFalse(choice.needs_question)
        # That disk does not mount: the other one, which is a new place.
        choice = self.choose((USB, USB2), broken={"dk6"}, installed="dk6")
        self.assertEqual(choice.disk_name, "Backups")
        self.assertTrue(choice.needs_question)
        # Nothing installed: Apple's order.
        self.assertEqual(self.choose((USB, USB2)).disk_name, "Backups")

    def test_the_internal_disk_wins_over_the_usb_disk_that_holds_the_install_and_says_so(self) -> None:
        choice = self.choose((INTERNAL, USB), **self.HERE)
        self.assertEqual(choice.payload_home.volume_root, "/Volumes/dk2")
        self.assertFalse(choice.needs_question)
        self.assertEqual(choice.summary.text, "Samba moves from the USB disk back to the internal disk.")

    def test_an_extreme_never_hears_about_an_internal_disk(self) -> None:
        for disks, said in (((USB,), None), ((USB, USB2), "The install uses the USB disk “Backups”.")):
            with self.subTest(disks=len(disks)):
                choice = self.choose(disks, extreme=True)
                self.assertIsNone(choice.internal)
                self.assertFalse(choice.replaces_internal or choice.needs_question)
                self.assertEqual(choice.summary and choice.summary.text, said)
                self.assertNotIn("internal_disk_state", self.fields)
                self.assertEqual(self.wait.call_args.kwargs["expect_internal"], False)
        self.choose((INTERNAL,))
        self.assertEqual(self.wait.call_args.kwargs["expect_internal"], True)
        self.config_read.assert_not_called()

    def test_a_list_that_cannot_be_read_blames_no_disk(self) -> None:
        with self.assertRaises(DeployDeviceError) as raised:
            self.choose(found_text("<?xml version=\"1.0\"?><plist><array>"))
        self.assertEqual(raised.exception.code, ErrorCode.DISKS_UNREADABLE)
        self.assertNotIn("internal_disk_state", self.fields)
        self.assertEqual(self.fields["erase_log"], {"error": "MaSt: acp's plist cannot be read: no element found: line 1, column 35"})

    def test_a_choice_that_fails_still_records_the_internal_disks_state(self) -> None:
        cases = (
            ((INTERNAL_BLANK,), {}, "blank", ErrorCode.DEPLOY_NO_HFS_PARTITION),
            ((USB_BLANK,), {}, "not_listed", ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED),
            ((INTERNAL,), {"broken": {"dk2"}}, "not_mounted", ErrorCode.DEPLOY_DISK_NOT_MOUNTED),
            ((INTERNAL,), {"broken": {"dk2": READ_ONLY}}, "read_only", ErrorCode.DEPLOY_DISK_READ_ONLY),
            ((INTERNAL,), {"broken": {"dk2": NO_SPACE}}, "full", ErrorCode.DEPLOY_DISK_FULL),
            ((INTERNAL,), {"broken": {"dk2": OTHER_REFUSAL}}, "not_writable", ErrorCode.DEPLOY_DISK_NOT_WRITABLE),
            ((INTERNAL_BLANK, USB), {"broken": {"dk5"}}, "blank", ErrorCode.DEPLOY_NO_HFS_PARTITION),
        )
        for disks, device, reason, code in cases:
            with self.subTest(code=code, reason=reason), self.assertRaises(DeployDeviceError) as raised:
                self.choose(disks, **device)
            self.assertEqual(raised.exception.code, code)
            self.assertEqual(self.fields["internal_disk_state"], reason)
            self.assertNotIn("payload_disk", self.fields)

    def test_with_no_disk_to_use_the_error_is_about_the_internal_one(self) -> None:
        """Samba belongs on it, and its fix may keep what is on the USB disk;
        the USB disk's own problem is in the detail."""
        usb_problems = {
            "does not mount": ({"dk5": None}, "was mounted"),
            "read-only": ({"dk5": READ_ONLY}, "read-only"),
            "full": ({"dk5": NO_SPACE}, "enough free space"),
        }
        internal_problems = (
            ((), None, "blank", ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED),
            ((INTERNAL,), None, "blank", ErrorCode.DEPLOY_DISK_NOT_MOUNTED),
            ((INTERNAL,), READ_ONLY, "blank", ErrorCode.DEPLOY_DISK_READ_ONLY),
            ((INTERNAL,), NO_SPACE, "blank", ErrorCode.DEPLOY_DISK_FULL),
            ((INTERNAL,), OTHER_REFUSAL, "blank", ErrorCode.DEPLOY_DISK_NOT_WRITABLE),
            ((INTERNAL_BLANK,), None, "blank", ErrorCode.DEPLOY_NO_HFS_PARTITION),
            ((INTERNAL_BLANK,), None, "foreign", ErrorCode.DEPLOY_NO_HFS_PARTITION),
            ((INTERNAL_BLANK,), None, "apple_hfs", ErrorCode.DEPLOY_DISK_NOT_MOUNTED),
        )
        for (usb_name, (broken_usb, said)), (internal, refusal, verdict, code) in itertools.product(
                usb_problems.items(), internal_problems):
            with self.subTest(code=code, verdict=verdict, usb=usb_name):
                with self.assertRaises(DeployDeviceError) as raised:
                    self.choose((*internal, USB), broken={"dk2": refusal, **broken_usb}, verdict=verdict)
                self.assertEqual((raised.exception.code, raised.exception.disk), (code, "internal"))
                self.assertRegex(raised.exception.detail, rf"about the internal disk\. USB disk: .*{said}")

    def test_the_error_is_about_the_usb_disk_when_only_that_one_can_be_fixed(self) -> None:
        # A failed internal disk needs replacing, and an AirPort Extreme has none.
        for disks, extreme in (((INTERNAL_FAILED, USB), False), ((USB,), True)):
            with self.subTest(extreme=extreme), self.assertRaises(DeployDeviceError) as raised:
                self.choose(disks, broken={"dk5": READ_ONLY}, extreme=extreme)
            self.assertEqual((raised.exception.code, raised.exception.disk), (ErrorCode.DEPLOY_DISK_READ_ONLY, "usb"))
            self.assertNotIn("USB disk:", raised.exception.detail)
            # With two disks, the error says which one it is about.
            self.assertEqual("about the USB disk. Internal disk: The internal disk is a Seagate" in raised.exception.detail,
                             not extreme)

    def test_disks_without_a_volume_are_told_apart_too(self) -> None:
        for disks, extreme, code, disk, usb_in_detail in (
            ((INTERNAL_BLANK, USB_BLANK), False, ErrorCode.DEPLOY_NO_HFS_PARTITION, "internal", True),
            ((INTERNAL_BLANK,), False, ErrorCode.DEPLOY_NO_HFS_PARTITION, "internal", False),
            ((USB_BLANK,), False, ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED, "internal", True),
            ((USB_BLANK,), True, ErrorCode.DEPLOY_NO_HFS_PARTITION, "usb", False),
        ):
            with self.subTest(code=code, extreme=extreme), self.assertRaises(DeployDeviceError) as raised:
                self.choose(disks, extreme=extreme)
            self.assertEqual((raised.exception.code, raised.exception.disk), (code, disk))
            self.assertEqual("USB disk: " in (raised.exception.detail or ""), usb_in_detail)

    def test_a_smart_verdict_warns_unless_the_question_has_said_it(self) -> None:
        cases = (
            ("Samba goes there", (INTERNAL_SMART, USB), {}, True),
            ("the disk is fine", (INTERNAL, USB), {}, False),
            ("the question says it", (INTERNAL_SMART, USB), {"broken": {"dk2"}}, False),
            ("Samba stays on USB, unasked", (INTERNAL_SMART, USB), self.HERE, True),
            ("unasked, and the disk does not mount", (INTERNAL_SMART, USB), {**self.HERE, "broken": {"dk2"}}, True),
            # No files can be copied off a disk that has failed for good.
            ("unasked, and it needs replacing",
             (listed_disk("wd0", True, None, "", size=3950, smartStatus="failing"), USB), self.HERE, False),
        )
        for name, disks, device, warned in cases:
            with self.subTest(name):
                self.assertEqual(self.choose(disks, **device).smart_evidence() is not None, warned)

    def test_a_failing_internal_disk_with_nothing_to_turn_to_says_to_save_the_files(self) -> None:
        """Its reason's own error would offer a restart, Disk Repair, a wipe or
        deleting files, on a disk whose SMART check says it is failing."""
        blank = listed_disk("wd0", True, None, "", smartStatus="failing")
        refusals = (None, READ_ONLY, NO_SPACE, OTHER_REFUSAL)
        cases = [((INTERNAL_SMART,), {"broken": {"dk2": refusal}}) for refusal in refusals]
        cases += [((blank,), {"verdict": verdict}) for verdict in ("blank", "foreign", "apple_hfs", "unreadable")]
        for disks, device in cases:
            for usb in ((), (USB,)):
                with self.subTest(device=device, usb=len(usb)), self.assertRaises(DeployDeviceError) as raised:
                    self.choose((*disks, *usb), **{**device, "broken": {**device.get("broken", {}), "dk5": None}})
                error = raised.exception
                self.assertEqual((error.code, error.disk), (ErrorCode.INTERNAL_DISK_FAILING, "internal"))
                card = recovery_for("deploy", error.code, stage="select_payload_home")
                self.assertEqual(card["message"], error.message)
                self.assertTrue(card["actions"][0].startswith("Copy off the files you need."))
                self.assertEqual((card["action_ids"], card["retryable"]), ([], False))
                # The kernel's errors on the same disk say no more than that.
                logged = kernel_evidence(("wd0a: error reading fsbn 8",), disks=list_of(*disks).disks)
                self.assertIs(explained_by_disk_errors(error, logged), error)
        # A disk known to have failed keeps its own error.
        failed = listed_disk("wd0", True, None, "", size=3950, smartStatus="failing")
        with self.assertRaises(DeployDeviceError) as raised:
            self.choose((failed,))
        self.assertEqual(raised.exception.code, ErrorCode.DISK_SEAGATE_FAILED)

    def test_two_disks_that_could_not_be_read_offer_no_erase(self) -> None:
        """Nothing is known of what is on them."""
        cases = (
            ("the firmware disconnected it", (INTERNAL_LOST,), {}),
            ("its partition table did not read", (INTERNAL_BLANK,), {"verdict": "unreadable"}),
        )
        for name, disks, device in cases:
            for usb in ((), (USB,)):
                with self.subTest(name, usb=len(usb)), self.assertRaises(DeployDeviceError) as raised:
                    self.choose((*disks, *usb), **{**device, "broken": {*device.get("broken", ()), "dk5"}})
                error = raised.exception
                self.assertEqual((error.code, error.disk), (ErrorCode.DEPLOY_DISK_NOT_USABLE, "internal"))
                self.assertEqual(recovery_for("deploy", error.code, stage="select_payload_home")["action_ids"], [])
        # A verdict that did read decides over one that did not.
        self.assertEqual(_no_volume_listed_error([GptVerdict("unreadable"), GptVerdict("blank")])[1],
                         ErrorCode.DEPLOY_NO_HFS_PARTITION)
        self.assertEqual(_no_volume_listed_error([])[1], ErrorCode.DEPLOY_NO_HFS_PARTITION)


class FailedChoiceTests(unittest.TestCase):
    """The app warns about a failing disk only once it has a disk to ask
    about, so a choice that failed must carry what the kernel said."""

    def explained(self, code: ErrorCode, evidence, disk="unknown") -> DeviceError:
        self.error = DeployDeviceError("no disk", code=code, disk=disk)
        return explained_by_disk_errors(self.error, evidence)

    def test_the_disk_errors_replace_only_errors_they_explain(self) -> None:
        both = list_of(INTERNAL, USB).disks
        internal = kernel_evidence(("wd0a: error reading fsbn 8",), disks=both)
        usb = kernel_evidence(("sd1a: error reading fsbn 8",), disks=both)
        # The disk list was not read, so the lines name no disk.
        unknown = kernel_evidence(("sd1a: error reading fsbn 8",))
        cases = (
            (ErrorCode.DEPLOY_DISK_NOT_MOUNTED, internal, True),
            (ErrorCode.DEPLOY_NO_HFS_PARTITION, internal, True),
            (ErrorCode.DEPLOY_DISK_READ_ONLY, internal, True),
            (ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED, internal, True),
            (ErrorCode.DEPLOY_DISK_NOT_MOUNTED, usb, True),
            (ErrorCode.DISK_VOLUMES_IN_MEMORY, internal, False),
            (ErrorCode.DEPLOY_DISK_NOT_MOUNTED, None, False),
            # Slow reads name no kernel error.
            (ErrorCode.DEPLOY_DISK_NOT_MOUNTED, UNREADABLE_EVIDENCE, False),
        )
        for code, evidence, replaced in cases:
            with self.subTest(code=code, disk=evidence and evidence.disk):
                error = self.explained(code, evidence)
                self.assertEqual(isinstance(error, DiskFailingError), replaced)
                if replaced:
                    self.assertIn(evidence.line, str(error))
                    self.assertIs(error.__cause__, self.error)
                else:
                    self.assertIs(error, self.error)
        for about, evidence, replaced in (
            ("internal", internal, True), ("usb", usb, True), ("internal", unknown, True), ("usb", unknown, True),
            # A USB disk's errors do not make the internal one disappear, or
            # its volume read-only, and the other way round.
            ("internal", usb, False), ("usb", internal, False),
        ):
            for code in (ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED, ErrorCode.DEPLOY_DISK_READ_ONLY):
                with self.subTest(code=code, about=about, errors=evidence.disk):
                    self.assertEqual(isinstance(self.explained(code, evidence, about), DiskFailingError), replaced)


VOLUMES = list_of(INTERNAL, USB, USB2).volumes


class PayloadCopiesReadTests(unittest.TestCase):
    """The read of which volume Samba runs from, run in a real shell."""

    def read(self, config: str | None, *, mounted=("dk2", "dk5"), options=None, copies=(), look=True, listed=VOLUMES):
        """`config`: the Flash config; `options`: mount options by volume;
        `copies`: the volumes with Samba files, mounted or not."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flash = root / "tcapsulesmb.conf"
            if config is not None:
                flash.write_text(config)
            table = root / "mounts"
            table.write_text("/dev/md0a on / type ffs (local)\n" + "".join(
                f"/dev/{name} on /Volumes/{name} type hfs ({(options or {}).get(name, 'local')})\n" for name in mounted))
            for name in copies:
                (root / name / ".samba4").mkdir(parents=True)
                (root / name / ".samba4/smbd").write_text("smbd")

            def run(_connection, command, **_kwargs):
                for name in ("dk2", "dk5", "dk6"):
                    command = command.replace(f"/Volumes/{name}/.samba4", f"{root}/{name}/.samba4")
                command = command.replace("/sbin/mount", f"cat {table}")
                proc = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, check=False)
                self.printed = proc.stdout
                return proc

            with mock.patch("timecapsulesmb.device.storage.FLASH_CONFIG_PATH", str(flash)), \
                    mock.patch("timecapsulesmb.device.storage.run_ssh", side_effect=run):
                self.copies = read_payload_copies_conn(CONNECTION, listed, look=look)
        return {volume.partition_device: self.copies.holds(volume) for volume in VOLUMES}

    NAMED = f"TC_X=1\nTC_PAYLOAD_VOLUME={disk_lists.UUIDS['dk5']}\nTC_SMBD_CRC32=00000001\n"

    def test_the_volume_the_config_names_is_the_one(self) -> None:
        # Whatever a disk holds, and mounted or not.
        for case in ({}, {"copies": ("dk2",)}, {"mounted": ()}, {"look": False}):
            with self.subTest(case=case):
                self.assertEqual(self.read(self.NAMED, **case), {"dk2": False, "dk5": True, "dk6": False})
                # No disk was read, which one that hangs would not survive.
                self.assertNotIn("copy", self.printed)

    def test_a_volume_under_another_id_is_found_by_its_files(self) -> None:
        # The kind of disk is all that is left of the name.
        gone = self.NAMED.replace(disk_lists.UUIDS["dk5"], "0e6a7b2d-6a46-5e3f-9f8e-1c2d3b4a5f60")
        everywhere = {"copies": ("dk2", "dk5", "dk6"), "mounted": ("dk2", "dk5")}
        for kind, holding in (("usb", "dk5"), ("internal", "dk2"), ("", None), (None, None)):
            config = gone if kind is None else gone + f"TC_PAYLOAD_DISK={kind}\n"
            for look in (True, False):
                with self.subTest(kind=kind, look=look):
                    # dk6 is not mounted, so it was not looked at.
                    self.assertEqual(self.read(config, look=look, **everywhere),
                                     {name: name == holding for name in ("dk2", "dk5", "dk6")})
        usb = gone + "TC_PAYLOAD_DISK=usb\n"
        self.assertEqual(self.read(usb, copies=("dk2",)), dict.fromkeys(("dk2", "dk5", "dk6"), False))
        # Without a list of the volumes nothing is looked at.
        self.read(usb, listed=(), **everywhere)
        self.assertNotIn("copy", self.printed)
        self.assertIsNone(self.copies.copies)

    def test_the_config_says_what_kind_of_disk_it_named(self) -> None:
        for config, on_usb in (
            (self.NAMED + "TC_PAYLOAD_DISK=usb\n", True), (self.NAMED + "TC_PAYLOAD_DISK=internal\n", False),
            (self.NAMED + "TC_PAYLOAD_DISK='usb'\n", True), (self.NAMED, None), (self.NAMED + "TC_PAYLOAD_DISK=\n", None),
            # Without a volume it is about nothing.
            ("TC_PAYLOAD_DISK=usb\n", None), (None, None),
        ):
            with self.subTest(config=config):
                self.read(config)
                self.assertIs(self.copies.on_usb, on_usb)
                self.assertEqual(self.copies.writable, {"/Volumes/dk2": True, "/Volumes/dk5": True})

    def test_an_install_that_names_no_volume_can_be_any_copy(self) -> None:
        # v3.9.1's manager uses a copy on any disk, the internal one's first.
        for config in (None, "TC_X=1\n", "TC_PAYLOAD_VOLUME=\n"):
            with self.subTest(config=config):
                self.assertEqual(self.read(config, copies=("dk5", "dk6")), {"dk2": False, "dk5": True, "dk6": None})
        # Nobody looked.
        self.assertEqual(self.read(None, copies=("dk5",), look=False), {"dk2": None, "dk5": None, "dk6": None})

    def test_it_reads_which_volumes_can_be_written(self) -> None:
        for config in (None, self.NAMED):
            with self.subTest(config=config):
                self.read(config, mounted=("dk2", "dk5"), options={"dk2": "local, read-only, journaled"})
                self.assertEqual(self.copies.writable, {"/Volumes/dk2": False, "/Volumes/dk5": True})

    def test_a_volume_the_manager_could_not_find_by_name_is_never_offered(self) -> None:
        # The service skips one whose UUID is all zeros (mast.c).
        blank = listed_disk("sd1", False, "dk5", "Backups", uuid=str(uuid.UUID(int=0)))
        self.assertEqual([volume.partition_device for volume in list_of(INTERNAL, blank).volumes], ["dk2"])

    def test_a_device_that_does_not_answer_says_nothing_of_its_volumes(self) -> None:
        def answer(returncode, stdout=b"", stderr=b""):
            return {"return_value": subprocess.CompletedProcess(["ssh"], returncode, stdout, stderr)}

        for name, ran, error in (
            ("the session is lost", answer(255, stderr=b"Connection to 10.0.0.2 closed by remote host.\n"), SshConnectionLostError),
            ("no answer in time", {"side_effect": SshCommandTimeout("slow")}, SshCommandTimeout),
        ):
            with self.subTest(name), mock.patch("timecapsulesmb.transport.ssh._run_ssh", **ran), self.assertRaises(error):
                read_payload_copies_conn(CONNECTION, VOLUMES)
        # mount failed: which volumes can be written is not known.
        named = f"named {disk_lists.UUIDS['dk5']}\n".encode()
        with mock.patch("timecapsulesmb.transport.ssh._run_ssh", **answer(1, named)):
            self.assertIsNone(read_payload_copies_conn(CONNECTION, VOLUMES).writable)


if __name__ == "__main__":
    unittest.main()
