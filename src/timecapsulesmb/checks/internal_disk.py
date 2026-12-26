"""Checkup's verdict on a Time Capsule's internal disk, said once.

    unread     look()                    starting or settled
    starting   look(), after the wait    starting or settled
    any        report()                  reported: at most one line

Each look reads the disk's state (device.disk_state) and whether anything else
serves. Starting: the device came up less than DOCTOR_STARTUP_WINDOW_SECONDS
ago, so the disk may still appear or show its volume. doctor.py then looks
again after the startup wait, which settles it once the window is over, or when
nothing serves in spite of the wait. The manager's word that the Samba files
are missing settles it at once: it says so only after two passes 30 s apart.
A Checkup that stops early reports what the last look found, so the line is
never lost. Once reported, a later look or report does nothing.

    the internal disk    starting                 settled
    works, or unknown    - (INFO: the install is on USB, when nothing speaks against the internal disk)
    a failed Seagate     by its reason            by its reason
    under a hold         -                        -
    out and failing      that it is failing       that it is failing
    the wrong size       by its reason            by its reason
    out                  INFO: not in use yet     by its reason

Under a hold (disk_state.DiskHold) no disk is read, and none is judged but by
MaSt's list alone, which is enough for a failed Seagate: the check that found
the hold has said what to do, and any advice about the disk would contradict
it. A handoff from Apple's diskd that is not ready can end within the startup
wait, so it counts as starting too.

A failing disk is only ever told to be failing, whatever else is wrong with it:
copy the files off, then replace it. While something serves, the disk's SMART
line says that already (doctor_steps), so nothing is added for it; the kernel
errors get their warning from doctor_steps too, or from logged_errors_result,
when the Checkup stopped before that step.

How long the device has been up may be unknown, when the manager could not be
asked; it then counts as starting to the end, since "unplug it" must not rest on
a read that failed.

"By its reason" is a warning while something serves. No wait helps a failed
Seagate or a size far too small. One whose volume has kept Samba off for 10
minutes, as the manager says (unmounted_since), is said not to mount.

When nothing serves, samba_off_result() says what is wrong with the disk Samba
runs from, unless that is the internal disk's own line:

    Samba is on      which is                                 the failure
    a USB disk       not listed                               connect it again
    a USB disk       mounted read-only                        run Disk Repair
    a USB disk       listed, and does not mount               it does not mount
    a USB disk       listed without its volume, and no
                     other volume is                          it does not mount
    the internal     out, and a USB disk could take Samba     reinstall on that
    the internal     out, and none could                      - (its own line)
    either           there, and the manager finds no files    reinstall

The internal disk's line is then a warning when Samba is on USB, as that disk is
not why Samba is off, or when the internal one is failing or to be replaced, as
the install is what brings file sharing back. One that may still come back stays
a failure beside it, to be tried first, and with no such line it always is one.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Literal

from timecapsulesmb.checks.doctor_state import (
    DOCTOR_STARTUP_WINDOW_SECONDS,
    DoctorSink,
    DoctorTarget,
)
from timecapsulesmb.checks.models import CheckResult
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device import acpd
from timecapsulesmb.device.disk_errors import (
    DISK_FAILING_WAY_OUT,
    USB_DISK_FAILING_WAY_OUT,
    DiskFailingEvidence,
    disk_failing_message,
    install_disk_errors,
    internal_disk_logged_errors,
    kernel_evidence,
    read_disk_errors_conn,
)
from timecapsulesmb.device.disk_state import (
    DiskEvidence,
    DiskHold,
    DiskReason,
    DiskState,
    InternalDiskModel,
    VolumeState,
    internal_disk_step,
    read_internal_disk_model_conn,
    settle_internal_disk_conn,
)
from timecapsulesmb.device.probe import (
    DISK_PAYLOAD_MISSING,
    DISK_REPLACE,
    DISK_UNREADABLE_PROBLEMS,
    SAMBA_USB_DISK,
    DiskPayloadProblem,
    ManagerStartupAgeProbeResult,
)
from timecapsulesmb.device.storage import (
    MaStDiskSnapshot,
    MaStVolume,
    PayloadCopies,
    mast_volumes,
    read_payload_copies_conn,
    usable_partitions,
)
from timecapsulesmb.device.wipe import (
    SEAGATE_FAILED_GUIDE_URL,
    SEAGATE_FAILED_MESSAGE,
    GptVerdict,
    decimal_size,
    gpt_verdict_description,
)
from timecapsulesmb.transport.errors import TransportError

DOCTOR_CODE_PAYLOAD_MISSING_FROM_DISK = "payload_missing_from_disk"
# A disk holds a table or a format the device cannot use (Wipe Internal Disk
# formats the internal one, `builtin` in the details). A failed Seagate and
# another misreported size use their ErrorCode.
DOCTOR_CODE_DISK_NO_HFS_PARTITION = "disk_no_hfs_partition"
DOCTOR_CODE_INTERNAL_DISK_NOT_DETECTED = "internal_disk_not_detected"
DOCTOR_CODE_INTERNAL_DISK_READ_ONLY = "internal_disk_read_only"
# Listed, but the device does not use it: its volume is not mounted or not
# listed, its table could not be read, or diskd lost it (`reason`).
DOCTOR_CODE_INTERNAL_DISK_NOT_IN_USE = "internal_disk_not_in_use"
DOCTOR_CODE_INTERNAL_DISK_NOT_IN_USE_YET = "internal_disk_not_in_use_yet"
# Out with nothing else serving, and its SMART check says that it is failing.
# With kernel errors instead, the line is ErrorCode.DISK_FAILING's.
DOCTOR_CODE_INTERNAL_DISK_FAILING = ErrorCode.INTERNAL_DISK_FAILING
# The device lists no disk at all, and no internal one is known to be missing.
DOCTOR_CODE_NO_DISK_DETECTED = "no_disk_detected"
DOCTOR_CODE_SAMBA_ON_USB_DISK = "samba_on_usb_disk"
# The USB disk Samba is installed on. The manager's title says nothing of it.
DOCTOR_CODE_USB_DISK_READ_ONLY = "usb_disk_read_only"
# Install puts about 15 MB on its disk (services.deploy._payload_room) and
# passes over a fuller one, so a move there is not promised below this.
INSTALL_ROOM_MIB = 32
# The manager's title says a disk MaSt lists has kept Samba off for 10 minutes
# by not mounting: the one with this install's files, or any when that one is
# not listed and nothing else mounts. Apple's diskd can hang on a disk that
# stopped answering, which a restart clears; a damaged volume diskd will not
# mount needs Disk Repair.
DOCTOR_CODE_DISK_NOT_MOUNTING = "disk_not_mounting"
DISK_NOT_MOUNTING_MESSAGE = (
    "a disk on the device will not mount, so file sharing and Time Machine are off; restart the device, "
    "unplugging it for 10 seconds if it does not come back. If the disk still does not mount, run "
    '"Disk Repair" in the macOS app, or tcapsule fsck from the command line; if this keeps happening, '
    "the disk may need replacing"
)
# A disk checker is running (processes.disk_jobs_running), as a Disk Repair
# that went on after its session ended: the volume it checks stays unmounted
# until it finishes, which explains a missing volume in the same Checkup. A
# running format has ErrorCode.DISK_FORMAT_RUNNING. Beside either, no line says
# to restart or unplug the device before it has finished, except the verdict on
# a process stuck on the disk.
DOCTOR_CODE_DISK_CHECK_RUNNING = "disk_check_running"
# A disk's own SMART check says it is failing. Samba can still serve, so it is a
# warning, as AirPort Utility's amber status is.
DOCTOR_CODE_DISK_SMART_FAILING = "disk_smart_failing"
# Disk errors of this boot that did not make a verdict: the subject and code
# by the disk they are about (disk_errors.DiskFailingEvidence.disk). A warning
# that says to copy the files off. A restart clears the lines, and the
# failing-disk preflight says to run Checkup afterwards to see whether they come
# back. One code per disk, as the app shows a fixed sentence for each.
DISK_ERRORS_LOGGED = {
    "internal": ("disk_errors_logged_internal", "The internal disk"),
    "usb": ("disk_errors_logged_usb", "A USB disk on the device"),
    "unknown": ("disk_errors_logged", "The device's disk"),
}
# Lines that say what to do about a disk that does not answer, or that it is
# busy: a guess from a log that could not be read would contradict them.
DISK_TOLD_CODES = frozenset({
    ErrorCode.DISK_NOT_RESPONDING, ErrorCode.KERNEL_MEMORY_LOW, ErrorCode.DISK_FAILING, ErrorCode.DISK_SEAGATE_FAILED,
    ErrorCode.DISK_VOLUMES_IN_MEMORY, ErrorCode.DISK_FORMAT_RUNNING, DOCTOR_CODE_DISK_CHECK_RUNNING,
    DOCTOR_CODE_DISK_NOT_MOUNTING, DOCTOR_CODE_DISK_SMART_FAILING, DOCTOR_CODE_INTERNAL_DISK_FAILING,
    *(problem.code for problem in DISK_UNREADABLE_PROBLEMS),
    *(code for code, _subject in DISK_ERRORS_LOGGED.values()),
})
INTERNAL_DISK_UNPLUG = (
    "unplug the device, wait 10 seconds and plug it back in, then run Checkup again. If this keeps happening, the "
    "disk may be failing"
)
_MOUNTED_STATE: dict[bool, VolumeState] = {True: "usable", False: "read_only"}


# The device is working on a disk: a restart would cut it off.
DISK_BUSY_CODES = (DOCTOR_CODE_DISK_CHECK_RUNNING, ErrorCode.DISK_FORMAT_RUNNING)


def disk_busy(sink: DoctorSink) -> bool:
    return sink.told(*DISK_BUSY_CODES)


def disk_name(disk: MaStDiskSnapshot) -> str:
    return f"{disk.label or disk.device} ({'internal' if disk.builtin else 'USB'})"


class InternalDiskCheck:
    def __init__(self, target: DoctorTarget, sink: DoctorSink) -> None:
        self._target = target
        self._sink = sink
        self._model: InternalDiskModel | None = None
        self._phase: Literal["unread", "starting", "settled", "reported"] = "unread"
        self._manager: ManagerStartupAgeProbeResult | None = None
        self.disks: tuple[MaStDiskSnapshot, ...] | None = None
        self.state: DiskState | None = None
        self._copies = PayloadCopies()
        self._missing = False
        self.hold: DiskHold | None = None
        # This boot's kernel lines about the internal disk; read only when
        # they decide what is said of it.
        self._errors: tuple[str, ...] = ()
        # An AirPort Extreme that lists no disk: it has none to share.
        self._no_disk = False
        # Every volume Samba can use.
        self._usable: tuple[MaStVolume, ...] = ()

    @property
    def out(self) -> bool:
        return self.state is not None and not self.state.usable

    @property
    def starting(self) -> bool:
        """The disk may still come up."""
        return self._phase == "starting"

    @property
    def samba_on_usb(self) -> bool:
        """Install put Samba on a USB disk: the lines about its disk then name
        it, whether or not the device still lists it. Not one that has since
        been built into the device."""
        return self._copies.on_usb is True and True not in self._holding_kinds()

    def _holding_kinds(self) -> set[bool]:
        """`builtin` of each listed disk that holds this install."""
        return {volume.builtin for volume in self._usable if self._copies.holds(volume)}

    @property
    def usb_unplugged(self) -> bool:
        """Install put Samba on a USB disk, and the device lists its volume no
        more. Not when the only disks are ones without a volume: a USB disk
        among them may be that one, and has its own line
        (doctor_steps._doctor_check_usb_disks)."""
        return (self._copies.on_usb is True and not self._holding_kinds() and self.disks is not None
                and self.hold is None and not self.starting
                and (bool(self._usable) or not self._usb_without_volume))

    @property
    def _usb_unlisted(self) -> bool:
        """Samba is on a USB disk, no volume is listed at all, and a USB disk
        is there whose table has one, or its own line would say what is wrong
        with it (doctor_steps._doctor_check_usb_disks)."""
        told = {result.details.get("disk") for result in self._sink.results
                if result.details.get("code") == DOCTOR_CODE_DISK_NO_HFS_PARTITION}
        return (self._copies.on_usb is True or self._model == "has_none") and not self._usable and any(
            not disk.builtin and disk.device not in told for disk in self.disks or ())

    @property
    def does_not_mount(self) -> bool:
        """The disk that the manager says has kept Samba off by not mounting
        (unmounted_since) is the internal one, so that its own line says it."""
        return (self.state is not None and self.state.reason == "not_mounted" and not self._samba_disk_is_usb
                and self._manager is not None and self._manager.unmounted_since is not None)

    @property
    def _samba_disk_is_usb(self) -> bool:
        return self.usb_unplugged or self._on_usb() or self._usb_unlisted

    @property
    def _usb_without_volume(self) -> bool:
        return any(not disk.builtin and not usable_partitions(disk) for disk in self.disks or ())

    @property
    def look_again(self) -> bool:
        """After the startup wait. Not on a device that answered neither for
        its manager nor with its disks."""
        return self.starting and (self._manager is not None or self.disks is not None)

    def look(
        self, disks: tuple[MaStDiskSnapshot, ...] | None, manager: ManagerStartupAgeProbeResult | None, *,
        hold: DiskHold | None = None, window_over: bool | None = None,
    ) -> None:
        """`window_over`: None before the startup wait; after it, whether it
        lasted to the end of the startup window. A list the device does not
        give then leaves the first one standing, with what held it, and the
        wait has shown nothing. A look that fails leaves the one before it
        standing, for the report as the Checkup ends."""
        if self._phase == "reported":
            return
        if disks is None and self.disks is not None:
            disks, hold, window_over = self.disks, hold or self.hold, None
        before = dict(vars(self))
        self._manager, self.hold = manager, hold
        try:
            self._read(disks)
        except Exception:
            vars(self).update(before)
            raise
        waited = window_over is not None
        self._phase = "starting" if manager is None or (hold == "diskd" and not waited) or (
            self._device_starting() and not self._missing and not window_over and (not waited or self._serving())
        ) else "settled"

    def _device_starting(self) -> bool:
        """Whether the manager started moments ago; where its age is not
        known, as on a NetBSD 4 device not activated yet, the device itself:
        the manager's clock counts from the kernel's start."""
        if self._manager is None:
            return False
        age = self._manager.manager_started_seconds_ago
        if age is None and self._manager.now_monotonic_ms is not None:
            age = self._manager.now_monotonic_ms / 1000
        return age is not None and age < DOCTOR_STARTUP_WINDOW_SECONDS

    @property
    def _manager_runs(self) -> bool:
        return self._manager is not None and self._manager.manager_started_seconds_ago is not None

    def _read(self, disks: tuple[MaStDiskSnapshot, ...] | None) -> None:
        """Reads the mount table, and what decides the internal disk's state.
        The Samba copies too, when no listed volume is the one the install
        names; for an install that names none, only when they decide something:
        the manager found none, or there are an internal and a USB disk to
        choose between. `disks` None: the device gave no
        list, which says nothing about any disk."""
        self.disks, self.state, self._copies = disks, None, PayloadCopies()
        self._errors, self._no_disk = (), False
        self._missing = self._manager is not None and DISK_PAYLOAD_MISSING in self._manager.payload_problems
        self._usable = mast_volumes(disks or ())
        if disks is None:
            return
        look = self.hold is None and (self._missing or len({volume.builtin for volume in self._usable}) == 2)
        connection = self._target.connection
        try:
            self._copies = read_payload_copies_conn(connection, self._usable if self.hold is None else (), look=look)
        except TransportError:
            pass
        if self._missing and self._copies.volume_uuid:
            # The manager compared the bytes: a copy it found is another release's.
            self._copies = replace(self._copies, copies=None)
        if self.hold is not None:
            step = internal_disk_step(DiskEvidence(disks, hold=self.hold))
            self.state = step if isinstance(step, DiskState) else None
        else:
            if self._model is None and not any(disk.builtin for disk in disks):
                self._model = read_internal_disk_model_conn(connection)
            self._no_disk = not disks and self._model == "has_none"
            evidence = DiskEvidence(disks, model=self._model, volumes=self._volumes())
            self.state = acpd.ask_twice(lambda: settle_internal_disk_conn(connection, evidence))
            if self.out or self._on_usb():
                self._errors = internal_disk_logged_errors(read_disk_errors_conn(connection), disks)
                if self.state is not None and self._errors:
                    self.state = replace(self.state, failing=self.state.failing or "errors")
        fields = self._sink.debug_fields
        if fields is not None:
            # Of this look: the one before the startup wait may have differed.
            fields.pop("internal_disk_state", None)
            if self.state is not None:
                fields["internal_disk_state"] = self.state.reason

    def _volumes(self) -> dict[str, VolumeState] | None:
        """What the mount table says of each volume. The manager mounts every
        volume MaSt lists and keeps it mounted, so one that is not is a fault,
        unless no manager runs. Nothing is then said about it."""
        writable = self._copies.writable
        if writable is None:
            return None
        states: dict[str, VolumeState] = {}
        for volume in self._usable:
            if volume.volume_root in writable:
                states[volume.volume_root] = _MOUNTED_STATE[writable[volume.volume_root]]
            elif self._manager_runs:
                states[volume.volume_root] = "not_mounted"
        return states

    def _serving(self) -> bool:
        """Whether Samba serves, or could: from a writable volume that holds
        this install, or may. The manager's title cannot tell alone: while
        that volume is read-only or does not mount, it does not say that the
        files are missing. A mount table the device did not give counts as
        serving."""
        writable = self._copies.writable
        if self._missing or writable is None:
            return not self._missing
        return any(self._could_serve(volume, writable) for volume in self._usable)

    def _could_serve(self, volume: MaStVolume, writable: dict[str, bool]) -> bool:
        if self._copies.holds(volume) is False:
            return False
        if volume.volume_root in writable:
            return writable[volume.volume_root]
        # Without a manager nothing mounts the volumes, so an unmounted one
        # says nothing: Activate may serve from it. Nor does it under a hold,
        # such as a check of that very volume.
        return (self.hold is not None or not self._manager_runs) and not (volume.builtin and self.out)

    def report(self) -> None:
        if self._phase == "reported":
            return
        # What the lines rest on, before the phase moves on.
        starting, serving, samba_off = self.starting, self._serving(), self.samba_off_result()
        on_usb, does_not_mount = self._samba_disk_is_usb, self.does_not_mount
        self._phase = "reported"
        state = self.state
        if state is None:
            if self._no_disk and not starting and samba_off is None:
                self._sink.add(CheckResult(
                    "FAIL", "the device did not detect any disk. An AirPort Extreme needs a USB disk formatted for Mac "
                    "(HFS+); if one is connected, check its power and cable",
                    details={"code": DOCTOR_CODE_NO_DISK_DETECTED},
                ))
            return
        if state.usable:
            if self._on_usb() and state.trusted and _room_for_install(state):
                self._sink.add(CheckResult(
                    "INFO", "Samba is installed on a USB disk; the internal disk works, so the next \"Install / Update "
                    "Samba\" (tcapsule deploy) moves it there", details={"code": DOCTOR_CODE_SAMBA_ON_USB_DISK},
                ))
        elif state.outcome == "wait":
            return
        elif state.outcome == "failing":
            # Its SMART line says so, or the kernel's errors were told.
            if not serving and not self._sink.told(ErrorCode.DISK_FAILING):
                status = "FAIL" if samba_off is None else "WARN"
                self._sink.add(disk_errors_result(self._errors, status) if self._errors
                               else _smart_result(state.reason, status))
        elif starting and not state.wrong_size:
            self._sink.add(CheckResult(
                "INFO", "the device is not using an internal disk yet, and it may still be starting; run Checkup again "
                "in a few minutes", details={"code": DOCTOR_CODE_INTERNAL_DISK_NOT_IN_USE_YET},
            ))
        elif does_not_mount:
            self._sink.add(disk_not_mounting_result())
        else:
            other_first = samba_off is not None and (on_usb or state.outcome == "replace")
            self._sink.add(_out_result(state, "WARN" if serving or other_first else "FAIL"))

    def _on_usb(self) -> bool:
        """This install is on a USB disk the device lists, and is not known to
        be gone from it."""
        return self._holding_kinds() == {False} and not self._missing

    def _usb_for_reinstall(self) -> str | None:
        """The USB volume Install could put Samba on now, by name. Install
        mounts one that is not, and without a manager nothing else would have."""
        writable = self._copies.writable or {}
        return next((volume.name for volume in self._usable
                     if not volume.builtin and writable.get(volume.volume_root, not self._manager_runs)), None)

    def _internal_for_reinstall(self) -> bool:
        """The same for the internal disk."""
        if self.state is not None:
            return self.state.usable
        return not self._manager_runs and any(volume.builtin for volume in self._usable)

    def tell(self, samba_off: CheckResult) -> None:
        """Add the line about the disk Samba runs from, and for telemetry why
        its files are missing."""
        self._sink.add(samba_off)
        if self._sink.debug_fields is not None and samba_off.details["code"] == DOCTOR_CODE_PAYLOAD_MISSING_FROM_DISK:
            self._sink.debug_fields["payload_missing_reason"] = samba_off.details.get("payload_missing", "gone")

    def samba_off_result(self) -> CheckResult | None:
        """What is wrong with the disk Samba runs from, so that it is off and
        a start would not help (the table above). None when nothing is, when
        nobody can tell yet, and when the internal disk's own line says it."""
        if self._missing:
            return self.missing_payload_result(busy=self.work_explains(DISK_PAYLOAD_MISSING))
        if self.usb_unplugged:
            return self.missing_payload_result()
        if self._on_usb() or self._usb_unlisted:
            return self.usb_fault
        if self._out_told and not self.starting and not self._serving() and self._usb_for_reinstall() is not None:
            return self.missing_payload_result()
        return None

    @property
    def usb_fault(self) -> CheckResult | None:
        """The device lists the USB disk Samba is installed on, and cannot
        write to it, or does not list its volume."""
        if not (self._on_usb() or self._usb_unlisted) or self.hold is not None or self.starting or self._serving():
            return None
        # Not serving: the mount table was read, and no copy is on a writable volume.
        mounted = self._copies.writable or {}
        if any(self._copies.holds(volume) and volume.volume_root in mounted for volume in self._usable):
            return CheckResult(
                "FAIL",
                f"the device mounted {SAMBA_USB_DISK} read-only, so file sharing is off; run \"Disk Repair\" in the macOS "
                "app, or tcapsule fsck from the command line",
                details={"code": DOCTOR_CODE_USB_DISK_READ_ONLY},
            )
        return disk_not_mounting_result()

    def install_errors(self, errors: tuple[str, ...] | None) -> tuple[str, ...]:
        """Those of `errors`, this boot's, that are about the disk Samba runs
        from (disk_errors.install_disk_errors)."""
        return install_disk_errors(errors or (), self.disks, self._copies)

    def logged_errors_result(self) -> CheckResult | None:
        """The warning about this boot's errors of the internal disk, when no
        line has said that it is failing (its SMART line does) or has failed."""
        logged_codes = (code for code, _subject in DISK_ERRORS_LOGGED.values())
        if self.state is None or self.state.failing != "errors" or self._sink.told(
                ErrorCode.DISK_FAILING, ErrorCode.DISK_SEAGATE_FAILED, *logged_codes):
            return None
        return disk_errors_logged_result(replace(kernel_evidence(self._errors), disk="internal"))

    def work_explains(self, problem: DiskPayloadProblem) -> bool:
        """Whether the device's work on a disk may be why the manager could not
        use the Samba files. Not when their own disk is mounted for writing, as
        one being checked or formatted is not: the work is then on another disk,
        and explains at most that these could not be read in time."""
        writable = self._copies.writable or {}
        mounted = any(self._copies.holds(volume) and writable.get(volume.volume_root) for volume in self._usable)
        return disk_busy(self._sink) and (problem.replaces_disk or not mounted)

    def missing_payload_result(self, *, busy: bool = False) -> CheckResult | None:
        """The manager found no Samba files to run, or, where the device's work
        on a disk may explain it (`busy`), none it could use. None: the internal
        disk is out and there is nowhere else to install, or no disk is there at
        all, so that line says it all."""
        usb = self._usb_for_reinstall()
        if self._no_disk and not self.usb_unplugged:
            return None
        if busy:
            why, message = "busy", (
                "file sharing is off, which may be because the device is checking or formatting a disk; run Checkup "
                "again once that finishes"
            )
        elif self.usb_unplugged and not self._usb_without_volume and usb is None and not self._internal_for_reinstall():
            # Install would find no disk to use.
            why, message = "usb_not_connected", (
                f"the device does not see {SAMBA_USB_DISK}, so file sharing is off; connect it again, or check its "
                "power and cable, then run Checkup again"
            )
        elif self.usb_unplugged or not self._out_told:
            why, message = self._missing_payload()
        elif usb is not None:
            why, message = "usb_disk", (
                "no disk the device can use holds this install's Samba files. If the internal disk can no longer be "
                f"used, \"Install / Update Samba\" (tcapsule deploy) puts the files on the USB disk “{usb}”"
            )
        else:
            return None
        details: dict[str, object] = {"code": DOCTOR_CODE_PAYLOAD_MISSING_FROM_DISK}
        if why != "gone":
            # The app has a text for each, and one that names no cause.
            details["payload_missing"] = why
        if why == "usb_disk":
            details["disks"] = [usb]
        return CheckResult("FAIL", message, details=details)

    @property
    def _out_told(self) -> bool:
        """The internal disk is out, and its line says so: under a hold there
        is none."""
        return self.state is not None and self.state.outcome not in ("use", "wait")

    def _missing_payload(self) -> tuple[str, str]:
        """Why, and the line that says so."""
        named = self._copies.volume_uuid
        if any(self._copies.holds(volume) is not False for volume in self._usable) or not (named or self._usable):
            return "unknown", DISK_PAYLOAD_MISSING.message
        if named:
            return "not_connected", (
                "the disk Samba was installed on is not connected, or it was erased. If you disconnected it, connect "
                f"it again; otherwise {DISK_PAYLOAD_MISSING.fix}"
            )
        return "gone", (
            f"the Samba files are missing from every disk, as after an Erase in AirPort Utility; {DISK_PAYLOAD_MISSING.fix}"
        )


def disk_not_mounting_result() -> CheckResult:
    return CheckResult("FAIL", DISK_NOT_MOUNTING_MESSAGE, details={"code": DOCTOR_CODE_DISK_NOT_MOUNTING})


def _room_for_install(state: DiskState) -> bool:
    free = [partition.free_mib for partition in usable_partitions(state.disk) if partition.free_mib is not None]
    return not free or max(free) >= INSTALL_ROOM_MIB


def _smart_result(reason: DiskReason, status: str) -> CheckResult:
    return CheckResult(
        status, "the internal disk's own health check (SMART) says it is failing, and the device cannot use it; "
        f"{DISK_REPLACE}", details={"code": DOCTOR_CODE_INTERNAL_DISK_FAILING, "reason": reason},
    )


def _out_result(state: DiskState, status: str) -> CheckResult:
    if state.reason == "not_listed" or state.disk is None:
        return CheckResult(
            status, f"no internal disk was detected; {INTERNAL_DISK_UNPLUG}",
            details={"code": DOCTOR_CODE_INTERNAL_DISK_NOT_DETECTED},
        )
    if state.reason == "read_only":
        return CheckResult(
            status,
            "the device mounted its internal disk read-only, so Samba cannot use it; run \"Disk Repair\" in the macOS "
            "app, or tcapsule fsck from the command line",
            details={"code": DOCTOR_CODE_INTERNAL_DISK_READ_ONLY},
        )
    disk = state.disk
    details: dict[str, object] = {"disk": disk.device, "builtin": True}
    if state.reason == "seagate_failed":
        return CheckResult(
            status,
            f"{SEAGATE_FAILED_MESSAGE} Restarting or reinstalling will not fix it. If you need its files, do not "
            "erase the disk: a data recovery service may be able to get them back. Otherwise replace the disk "
            f"(replacement guide: {SEAGATE_FAILED_GUIDE_URL})",
            details={"code": ErrorCode.DISK_SEAGATE_FAILED, **details, "size_mib": disk.size_mib, "model": disk.model},
        )
    if state.reason == "size_misreported":
        size = decimal_size(disk.size_mib or 0)
        return CheckResult(
            status,
            f"{disk_name(disk)} reports only {size}, much smaller than it is; restart the device, and if it keeps "
            f"reporting {size}, the disk needs replacing",
            details={"code": ErrorCode.DISK_SIZE_MISREPORTED, **details, "size_mib": disk.size_mib},
        )
    if state.outcome == "format":
        return no_volume_result(disk, state.verdict, status)
    # A table that could not be read says nothing about what the disk holds: no
    # wipe is offered for it.
    return CheckResult(
        status, f"the device is not using its internal disk; {INTERNAL_DISK_UNPLUG}",
        details={"code": DOCTOR_CODE_INTERNAL_DISK_NOT_IN_USE, **details, "reason": state.reason},
    )


def disk_errors_result(errors: tuple[str, ...], status: str = "FAIL", *, usb: bool = False) -> CheckResult:
    """This boot's kernel errors as why Samba is off; `usb`: it is installed
    on a USB disk, whose errors they are."""
    return CheckResult(
        status, f"{disk_failing_message(errors, usb=usb)} {USB_DISK_FAILING_WAY_OUT if usb else DISK_FAILING_WAY_OUT}",
        details={"code": ErrorCode.DISK_FAILING, **usb_details(usb)},
    )


def usb_details(usb: bool) -> dict[str, object]:
    """Of a line about the disk Samba runs from; the app then names it."""
    return {"samba_disk": "usb"} if usb else {}


def disk_errors_logged_result(evidence: DiskFailingEvidence) -> CheckResult:
    """This boot's kernel errors that made no verdict."""
    code, subject = DISK_ERRORS_LOGGED[evidence.disk]
    seen = evidence.text.replace("from (", "from this boot (", 1)
    return CheckResult(
        "WARN", f"{subject} {seen}, so it may be failing. Copy off the files you need.", details={"code": code},
    )


def no_volume_result(disk: MaStDiskSnapshot, verdict: GptVerdict | None, status: str) -> CheckResult:
    verdict = verdict or GptVerdict("unreadable")
    found = gpt_verdict_description(verdict)
    # Doctor's text reaches the CLI too: it names the command beside the app's
    # label (the app shows its own catalog line for the code).
    return CheckResult(
        status,
        # Nothing is known of what is on it, so nothing says to erase it.
        f"the device found {disk_name(disk)} but could not read it. Check its power and cable, then run Checkup again. "
        "If this keeps happening, the disk may be failing"
        if verdict.kind == "unreadable" else
        f"{disk_name(disk)} has no HFS volume TimeCapsuleSMB can use." + (f" {found}" if found else "")
        + (" Restart the device and run Checkup again first. If that does not help and the disk holds nothing you "
           "need, Wipe Internal Disk (`tcapsule wipe-internal-disk`) formats it for the device"
           if disk.builtin else
           " If it holds nothing you need, erase it on a Mac in Disk Utility as “Mac OS Extended (Journaled)”, which "
           "deletes everything on it, connect it to the device, then run \"Install / Update Samba\" (tcapsule deploy)"),
        details={"code": DOCTOR_CODE_DISK_NO_HFS_PARTITION, "disk": disk.device, "builtin": disk.builtin,
                 "gpt_verdict": verdict.kind, "gpt_formats": list(verdict.formats)},
    )
