"""Disk errors the kernel logged in this boot that the disk did not recover from.

NetBSD's `wd`/`sd` drivers print `wd0c: error reading fsbn ...` once per
attempt at a transfer, with `, retrying` on all but the last, so only a line
without it is a transfer that failed for good. NetBSD 4's Marvell SATA driver
(the internal disk) prints `NetBSD IAL (ERROR) [0 0] device error occured` for
a command the drive failed. Recovered errors (`soft error (corrected)`, a
retried timeout) and the rest of the disk lines do not count.

NetBSD 6 keeps the message buffer across a soft restart, so only lines after
the last kernel banner (`NetBSD 6.0 (...)`) count. A buffer without a banner
has wrapped since this boot's, so every line in it is this boot's; NetBSD 4's
4 KB buffer wraps during every boot.

The lines come from doctor's kernel disk evidence
(probe.DISK_EVIDENCE_COMMANDS), which never reads a data disk.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.errors import DeviceError, DiskPayloadMissingError
from timecapsulesmb.device.processes import Process, is_disk_format
from timecapsulesmb.device.probe import (
    DISK_EVIDENCE_COMMANDS,
    DISK_REPLACE,
    DISK_UNREADABLE_PROBLEMS,
    SAMBA_USB_DISK,
    USB_DISK_REPLACE,
    DiskPayloadProblem,
    manager_payload_problems,
    read_remote_command_conn,
)
from timecapsulesmb.device.storage import (
    MaStDiskSnapshot,
    PayloadCopies,
    mast_volumes,
    payload_on_disk,
    read_mast_conn,
    read_payload_copies_conn,
    usable_partitions,
    wipe_refusal,
)
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.ssh import SshConnection


KERNEL_DISK_MESSAGES_COMMAND = DISK_EVIDENCE_COMMANDS["remote_kernel_disk_messages"]

_KERNEL_BANNER = re.compile(r"^NetBSD \d")
_DISK_TRANSFER_ERROR = re.compile(r"^(?:wd|sd)\d+[a-p]?: (?:error|device timeout) (?:reading|writing) fsbn ")
_MARVELL_DEVICE_ERROR = re.compile(r"^NetBSD IAL \(ERROR\).* device error")
# Lines only an internal disk prints: NetBSD 6's internal SATA disk attaches
# as wd (USB disks attach as sd), and the Marvell controller is NetBSD 4's
# internal disk's.
_INTERNAL_ONLY_LINE = re.compile(rf"^wd\d+[a-p]?: |{_MARVELL_DEVICE_ERROR.pattern}")


def disk_errors_in(kernel_messages: str) -> tuple[str, ...]:
    """This boot's lines for transfers a disk did not recover from."""
    lines = [line.strip() for line in kernel_messages.splitlines()]
    banners = [i for i, line in enumerate(lines) if _KERNEL_BANNER.match(line)]
    if banners:
        lines = lines[banners[-1] + 1:]
    return tuple(
        line for line in lines
        if (_DISK_TRANSFER_ERROR.match(line) and not line.endswith(", retrying")) or _MARVELL_DEVICE_ERROR.match(line)
    )


def read_disk_errors_conn(connection: SshConnection) -> tuple[str, ...] | None:
    """This boot's disk errors; None when the device could not be asked (it
    may have just dropped off the network), which says nothing either way."""
    try:
        return disk_errors_in(read_remote_command_conn(connection, KERNEL_DISK_MESSAGES_COMMAND))
    except TransportError:
        return None


def disk_errors_explain(
    errors: tuple[str, ...] | None, problems: Iterable[DiskPayloadProblem] = (), *, samba_ready: bool = False,
) -> bool:
    """Whether this boot's disk errors are why Samba is off. `errors` are
    those of the disk Samba runs from (install_disk_errors), or every disk's
    when it is unknown. They outrank the manager's verdicts, except missing
    files (an Erase, which errors from before it do not explain, or another
    disk), and say nothing while Samba serves."""
    if not errors or samba_ready:
        return False
    return not any(problem.error_type is DiskPayloadMissingError for problem in problems)


# Checkup's result says the way out; an error's next steps come from its code.
DISK_FAILING_WAY_OUT = f"{DISK_REPLACE[:1].upper()}{DISK_REPLACE[1:]}."
USB_DISK_FAILING_WAY_OUT = f"{USB_DISK_REPLACE[:1].upper()}{USB_DISK_REPLACE[1:]}."


DISK_FAILING_MESSAGE = (
    "The device's disk reported errors it could not recover from, so it is probably failing. "
    "File sharing and Time Machine will not work reliably on it, and reinstalling will not fix the disk. "
    "AirPort Utility may still show the disk as OK: its own check does not catch these errors."
)


def disk_failing_message(errors: tuple[str, ...], *, usb: bool = False) -> str:
    """Checkup's line for why Samba is off, naming the kernel's last disk
    error, and the disk when it is the USB one Samba runs from."""
    message = DISK_FAILING_MESSAGE.replace("from,", f"from ({errors[-1]}),", 1)
    return message.replace("The device's disk", f"{SAMBA_USB_DISK[:1].upper()}{SAMBA_USB_DISK[1:]}", 1) if usb else message


# A strict check (services.runtime.require_no_disk_check) refuses a process
# list that did not finish: nothing in it shows a disk job, nor rules one out.
PROCESS_LIST_UNREADABLE_MESSAGE = (
    "The device did not list its processes, so TimeCapsuleSMB cannot tell whether a disk job is running."
)


def disk_check_running_message(
    checks: Iterable[Process], *, unanswered: bool = False, interrupted_by: str = "Restarting or unplugging the device",
) -> str:
    """The error for a disk checker or formatter still running
    (processes.disk_jobs_running); a format is named first, as a disk cut off
    in one is left unusable. A Disk Repair's fsck_hfs goes on after the
    connection that started it ends, and its volume stays unmounted until it
    finishes. `unanswered`: the device stopped answering after the checker was
    seen, so it was running then and may be still. `interrupted_by`: what the
    refused work would do to it."""
    checks = tuple(checks)
    if any(is_disk_format(check.ucomm) for check in checks):
        if unanswered:
            return (
                "The device was formatting a disk, and it stopped answering while TimeCapsuleSMB waited for that. "
                f"{interrupted_by} now could interrupt it."
            )
        return f"The device is formatting a disk. {interrupted_by} now would interrupt it."
    programs = ", ".join(sorted({check.ucomm for check in checks}))
    if unanswered:
        return (
            f"A disk check ({programs}) was running on the device, and the device stopped answering while "
            f"TimeCapsuleSMB waited for it. {interrupted_by} now could interrupt it."
        )
    return f"A disk check ({programs}) is still running on the device. {interrupted_by} now would interrupt it."


def disk_check_facts(checks: Iterable[Process]) -> str:
    """The running disk checkers and formatters, as an error's detail."""
    return f"Running: {'; '.join(check.describe() for check in checks)}."


# The failing-disk preflight's last sentence, for each operation that cannot
# fix the disk. A wipe may get a disk with a bad sector working again, so it
# has none: its bad-sector sentence (_WIPE_BAD_SECTOR) ends its warning.
_PREFLIGHT_EFFECTS = {
    "install": "Installing will not fix this.",
    "uninstall": "Uninstalling will not fix this.",
    "repair": "A disk repair may not fix this, and works the disk hard.",
}
# The wipe zeroes only the disk's ends, then Apple's quick erase writes the new
# volume's metadata, so it does not rewrite a bad sector in the middle. What can
# help: the new volume no longer needs the data that cannot be read, and the
# drive swaps in a spare sector the next time one is written there. Hence only
# "sometimes".
_WIPE_BAD_SECTOR = "If a bad sector is the cause, wiping sometimes gets the disk working again, but the new volume may fail too."
_OTHER_BAD_SECTOR = "If a bad sector is the cause, {wipe} sometimes gets the disk working again, but it deletes everything on it."
# The app's names for the steps the warning gives, and the CLI's.
PREFLIGHT_WORDS = {
    "app": {"wipe": "“Wipe Internal Disk”", "checkup": "“Checkup”", "repair": "“Disk Repair”",
            "install": "“Install / Update Samba”"},
    "cli": {"wipe": "`tcapsule wipe-internal-disk`", "checkup": "`tcapsule doctor`", "repair": "`tcapsule fsck`",
            "install": "`tcapsule deploy`"},
}


DiskFailingDisk = Literal["internal", "usb", "unknown"]
DiskFailingCause = Literal["disk_failing", "disk_unreadable", "disk_failing_smart"]


@dataclass(frozen=True)
class DiskFailingEvidence:
    """What says the disk may be failing, for a preflight's warning.
    cause names its confirmation (confirm.<operation>.<cause> in the app),
    one for each cause: this boot's kernel disk errors (disk_failing, as
    their error code), the manager's title saying the disk could not read
    its files (disk_unreadable), or the internal disk's own SMART verdict
    (disk_failing_smart, Install only). text is how the warning words it, and
    line the kernel's line it quotes.

    disk: whose kernel lines they are, from MaSt's built-in disk: the
    internal disk's (any line of it counts), only other disks' ("usb": a USB
    disk, or an AirPort Extreme's only disk), or "unknown" (MaSt unread, an
    internal disk's lines where MaSt lists no built-in disk, or the
    manager's verdict, which names no disk). wipeable: the internal disk
    is one Wipe Internal Disk accepts (storage.wipe_refusal), so the warning
    may suggest it."""

    cause: DiskFailingCause
    text: str
    disk: DiskFailingDisk = "unknown"
    wipeable: bool = False
    line: str = ""

    @property
    def internal_disk_errors(self) -> bool:
        """The kernel logged errors on the internal disk, which MaSt may not
        list any more."""
        return self.cause == "disk_failing" and (
            self.disk == "internal" or _INTERNAL_ONLY_LINE.match(self.line) is not None)


def _kernel_line_evidence(line: str, *, disk: DiskFailingDisk = "unknown", wipeable: bool = False) -> DiskFailingEvidence:
    return DiskFailingEvidence(
        "disk_failing", f"reported errors it could not recover from ({line})", disk=disk, wipeable=wipeable, line=line,
    )


def kernel_evidence(errors: tuple[str, ...], *, disks: tuple[MaStDiskSnapshot, ...] | None = None) -> DiskFailingEvidence:
    """This boot's disk errors as evidence. `disks`: MaSt's inventory, None
    when it was not read. The internal disk's last line is the one quoted
    when there is one, as the warning's wipe sentence is about it; else the
    last line."""
    if disks is None:
        return _kernel_line_evidence(errors[-1])
    builtin = next((disk for disk in disks if disk.builtin), None)
    if own := internal_disk_logged_errors(errors, disks):
        # Also of a device that lists no internal disk: it has lost it.
        return _kernel_line_evidence(own[-1], disk="internal",
                                     wipeable=builtin is not None and wipe_refusal(builtin) is None)
    if builtin is not None:
        return _kernel_line_evidence(errors[-1], disk="usb")
    # An sd line is a USB disk's, such as an AirPort Extreme's only disk, when
    # MaSt lists that disk. One it does not list may be the lost internal disk
    # of a NetBSD 4 model whose Marvell driver attaches it as sd, so it names
    # no disk either.
    usb = tuple(line for line in errors if any(disk_errors_for((line,), disk.device, builtin=False) for disk in disks))
    return _kernel_line_evidence(usb[-1], disk="usb") if usb else _kernel_line_evidence(errors[-1])


def kernel_evidence_by_disk(
    errors: tuple[str, ...], *, disks: tuple[MaStDiskSnapshot, ...] | None,
) -> list[DiskFailingEvidence]:
    """kernel_evidence of the internal disk's lines and of the rest: one each
    for those that have any, and one in all when `disks` was not read."""
    if disks is None:
        return [kernel_evidence(errors)]
    own = internal_disk_logged_errors(errors, disks)
    others = tuple(line for line in errors if line not in own)
    return [kernel_evidence(lines, disks=disks) for lines in (own, others) if lines]


# The manager's title saying it could not read its files from the disk
# (probe.DISK_UNREADABLE_PROBLEMS), where the kernel kept no line.
UNREADABLE_EVIDENCE = DiskFailingEvidence(
    "disk_unreadable", "could not read the TimeCapsuleSMB files, or only too slowly",
)


def internal_disk_logged_errors(
    errors: tuple[str, ...] | None, disks: tuple[MaStDiskSnapshot, ...] | None,
) -> tuple[str, ...]:
    """This boot's lines about the internal disk, listed or lost: a wd or
    Marvell line is its own (_INTERNAL_ONLY_LINE) even when MaSt lists none."""
    builtin = next((disk for disk in disks or () if disk.builtin), None)
    if builtin is not None:
        return disk_errors_for(errors or (), builtin.device, builtin=True)
    return tuple(line for line in errors or () if _INTERNAL_ONLY_LINE.match(line))


# diskd's SMART verdict on the internal disk (MaSt's smartStatus). The drive's
# own answer, so the warning needs no restart to see whether it comes back.
SMART_EVIDENCE = DiskFailingEvidence("disk_failing_smart", "says it is failing", disk="internal")


def disk_errors_for(errors: tuple[str, ...], device: str, *, builtin: bool) -> tuple[str, ...]:
    """The lines about the disk `device`: its own `wd`/`sd` lines, and for the
    internal disk (`builtin`) the Marvell driver's, which only it prints."""
    own = re.compile(rf"^{re.escape(device)}[a-p]?: ")
    return tuple(line for line in errors if own.match(line) or (builtin and _MARVELL_DEVICE_ERROR.match(line)))


def disk_of_volume(disks: tuple[MaStDiskSnapshot, ...], volume: str) -> MaStDiskSnapshot | None:
    """The disk holding the partition `volume` (`dk2` or `/dev/dk2`), or None."""
    partition = volume.strip().removeprefix("/dev/")
    return next((disk for disk in disks if any(part.device == partition for part in disk.partitions)), None)


def disk_errors_of_volume(
    errors: tuple[str, ...], disks: tuple[MaStDiskSnapshot, ...] | None, volume: str | None,
) -> tuple[str, ...]:
    """The lines of the disk holding the partition `volume` (disk_errors_for).
    Every line when that disk is unknown: no volume, MaSt unread (`disks`
    None), or a volume MaSt does not list."""
    target = disk_of_volume(disks, volume) if volume and disks is not None else None
    if target is None:
        return errors
    return disk_errors_for(errors, target.device, builtin=target.builtin)


def install_disk_errors(
    errors: tuple[str, ...], disks: tuple[MaStDiskSnapshot, ...] | None, copies: PayloadCopies,
) -> tuple[str, ...]:
    """The lines of the disk Samba runs from (`copies`): a failing disk it
    does not run from is not why it is off. Every line when the install names
    no volume, or the disks did not list. When its volume is not listed, the
    lines its disk may have left: not those of a listed disk that holds other
    volumes or is of the other kind."""
    if disks is None or not copies.volume_uuid:
        return errors
    volume = next((volume.partition_device for volume in mast_volumes(disks) if copies.holds(volume)), None)
    if volume is not None:
        return disk_errors_of_volume(errors, disks, volume)
    others = {line for disk in disks if usable_partitions(disk) or disk.builtin is copies.on_usb
              for line in disk_errors_for(errors, disk.device, builtin=disk.builtin)}
    return tuple(line for line in errors
                 if line not in others and not (copies.on_usb and _INTERNAL_ONLY_LINE.match(line)))


def read_install_disk_errors_conn(connection: SshConnection) -> tuple[str, ...] | None:
    """This boot's errors of the disk Samba runs from (install_disk_errors);
    the disks and the installed volume are read only when there are errors.
    None when the kernel log could not be read."""
    errors = read_disk_errors_conn(connection)
    if not errors:
        return errors
    disks = read_disk_inventory_conn(connection)
    if disks is None:
        return errors
    try:
        return install_disk_errors(errors, disks, read_payload_copies_conn(connection, mast_volumes(disks), look=False))
    except TransportError:
        return errors


# MaSt for the warning's disk wording only: a read takes well under a second,
# but kernel disk errors are when MaSt is likeliest to hang, and the warning
# should not wait as long for it as a read that matters does.
DISK_INVENTORY_TIMEOUT_SECONDS = 15


def read_disk_inventory_conn(connection: SshConnection) -> tuple[MaStDiskSnapshot, ...] | None:
    """MaSt's disks, for which disk the warning names; None when MaSt did not
    answer (timed out, a failed get, the connection), which leaves the disk
    unnamed. Nothing after a failure is read: no ACPd or process checks, as
    the warning only words what was seen and the operation reads MaSt again."""
    try:
        return read_mast_conn(connection, timeout=DISK_INVENTORY_TIMEOUT_SECONDS).disks
    except TransportError:
        return None


def read_disk_failing_evidence_conn(
    connection: SshConnection,
    *,
    internal_device: str | None = None,
    holds_payload: bool = True,
    volume: str | None = None,
    update_fields: Callable[..., None] | None = None,
) -> DiskFailingEvidence | None:
    """Why the disk may be failing: this boot's kernel disk errors, else
    the manager's title saying the disk could not read its files (NetBSD 4's
    kernel log keeps too little to rely on); None for neither, or when the
    device could not be asked.

    With `internal_device`, only about the internal disk (Wipe Internal
    Disk's, which it has already checked it accepts): its own kernel lines
    (disk_errors_for), and the manager's title only when the disk
    holds, or may hold, the files (`holds_payload`). Without it, any disk's
    lines count, and MaSt says whose they are (read only when there are
    lines). With `volume` (Disk Repair's), only the lines of the disk that
    holds it: another disk's errors are no reason to warn about repairing
    this one. A volume MaSt does not list, or a MaSt that did not answer,
    leaves every line in, as before the volume was known. The manager's
    verdict is about the disk holding the TimeCapsuleSMB files, so with
    `volume` it counts only when that disk holds, or may hold, them
    (storage.payload_on_disk); a MaSt that did not answer, or does not list
    the volume, keeps it.

    `update_fields` records `disk_failing_kernel_log="unread"` for telemetry
    when the kernel log could not be read: the warning then rests on the
    manager's verdict alone, or is not shown, and how often that happens
    before an operation is not known yet. Likewise
    `disk_failing_manager_title="unread"` when the manager's title, which
    the verdict comes from, could not be read."""
    errors = read_disk_errors_conn(connection)
    if errors is None and update_fields is not None:
        update_fields(disk_failing_kernel_log="unread")
    if errors and internal_device is not None:
        errors = disk_errors_for(errors, internal_device, builtin=True)
        if errors:
            return _kernel_line_evidence(errors[-1], disk="internal", wipeable=True)
    disks: tuple[MaStDiskSnapshot, ...] | None = None
    mast_read = False
    if errors:
        disks, mast_read = read_disk_inventory_conn(connection), True
        errors = disk_errors_of_volume(errors, disks, volume)
        if errors:
            return kernel_evidence(errors, disks=disks)
    if not holds_payload:
        return None
    try:
        problems = manager_payload_problems(connection)
    except TransportError:
        if update_fields is not None:
            update_fields(disk_failing_manager_title="unread")
        return None
    if not any(problem in DISK_UNREADABLE_PROBLEMS for problem in problems or ()):
        return None
    if volume:
        if not mast_read:
            disks = read_disk_inventory_conn(connection)
        if not _payload_may_be_on_volume_disk(connection, disks, volume):
            return None
    return UNREADABLE_EVIDENCE


def _payload_may_be_on_volume_disk(
    connection: SshConnection, disks: tuple[MaStDiskSnapshot, ...] | None, volume: str,
) -> bool:
    """Whether the disk holding `volume` holds, or may hold, the
    TimeCapsuleSMB files (storage.payload_on_disk). Yes when that disk is
    unknown: MaSt unread (`disks` None), or a volume it does not list."""
    target = disk_of_volume(disks, volume) if disks is not None else None
    return target is None or payload_on_disk(connection, disks, target.device)


DiskFailingVariant = Literal["wipe", "usb", "plain"]


def disk_failing_variant(evidence: DiskFailingEvidence, operation: str) -> DiskFailingVariant:
    """Which wording the warning before `operation` takes, one app
    confirmation each (`<operation>.<cause>` plus `_wipe` or `_usb`):
    "wipe" names the internal disk and suggests Wipe Internal Disk (kernel
    errors on an internal disk it accepts); "usb" names a USB disk; "plain"
    says "the device's disk": the disk is unknown, an internal one Wipe
    refuses, or the manager's verdict. A wipe's own warning is always plain
    ("This disk") and has its bad-sector sentence anyway. Unreadable files
    (slow reads included) say too little about a bad sector to suggest
    deleting everything."""
    if operation == "wipe" or evidence.cause != "disk_failing":
        return "plain"
    if evidence.disk == "internal" and evidence.wipeable:
        return "wipe"
    if evidence.disk == "usb":
        return "usb"
    return "plain"


_SUBJECTS = {"wipe": "The internal disk", "usb": "A USB disk on the device", "plain": "The device's disk"}


def disk_failing_warning(evidence: DiskFailingEvidence, operation: str, *, client: Literal["app", "cli"] = "app") -> str:
    """A preflight's warning before an operation that may not fix the disk
    ("install", "uninstall", "repair" or "wipe"), from read_disk_failing_evidence_conn.
    A wipe's evidence is about the disk it wipes, so it says "This disk".

    In this order: which disk and what was seen, and that it may be failing;
    save the files first, while they can still be read; a restart, then a
    Checkup to see whether the errors come back (a restart clears this boot's
    kernel lines, and only a read of the bad sector brings them back, so a
    quiet Checkup after one proves little); AirPort Utility's own check
    missing these errors; the wipe that sometimes gets past a bad sector;
    and what the operation will not do. A SMART verdict stays until the disk
    is replaced, so its warning says that instead. `client` names the steps the app's
    way or the CLI's (`tcapsule ...`). The app shows its own translation of
    each confirmation, not this text."""
    if evidence.cause == "disk_failing_smart":
        return (f"The internal disk's own health check (SMART) {evidence.text}. Copy off the files you need first, then "
                f"replace the disk. {_PREFLIGHT_EFFECTS[operation]}")
    words = PREFLIGHT_WORDS[client]
    variant = disk_failing_variant(evidence, operation)
    subject = "This disk" if operation == "wipe" else _SUBJECTS[variant]
    sentences = [
        f"{subject} {evidence.text}, so it may be failing.",
        "Copy off the files you need first.",
        "Then try restarting the device in AirPort Utility, or unplug it for 10 seconds and plug it back in.",
        f"Run {words['checkup']} afterwards to see whether the errors come back.",
        "AirPort Utility may still show the disk as OK.",
    ]
    if operation == "wipe":
        sentences.append(_WIPE_BAD_SECTOR)
    else:
        if variant == "wipe":
            sentences.append(_OTHER_BAD_SECTOR.format(wipe=words["wipe"]))
        sentences.append(_PREFLIGHT_EFFECTS[operation])
    return " ".join(sentences)


def disk_failing_fields(evidence: DiskFailingEvidence, operation: str) -> dict[str, object]:
    """Telemetry for an operation the failing-disk warning applied to: what it
    was based on and whether it suggested a wipe. The confirmation's request
    and the confirmed one both record it; the confirmed one's outcome says
    whether the user went on."""
    return {
        "disk_failing_warned": True,
        "disk_failing_cause": evidence.cause,
        "disk_failing_disk": evidence.disk,
        "disk_failing_wipe_suggested": disk_failing_variant(evidence, operation) == "wipe",
    }


class DiskFailingError(DeviceError):
    """Samba is off, and this boot's disk errors say why."""

    code = ErrorCode.DISK_FAILING
    samba_off = True

    def __init__(self, errors: tuple[str, ...]) -> None:
        super().__init__(DISK_FAILING_MESSAGE, detail=errors[-1])
        self.errors = errors
