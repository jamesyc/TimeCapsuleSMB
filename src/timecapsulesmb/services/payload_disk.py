"""The disk Install picked, and what it must say or ask about it.

The internal disk comes first. Install moves to a USB disk only when the
internal one cannot be used (device.disk_state), and asks first unless this
install already lives on that USB disk. One exception: an internal disk that
works again but is failing (DiskState.trusted) does not take Samba back from
the USB disk it lives on. What was wrong with the internal disk is not
remembered: every run reads it again.

The CLI installs in one run. The app sends Install twice, and the confirmation
id is all the second run knows of the first (app.confirmations):

    run        waits for the internal disk        claims and tests volumes      then
    asking     in full                            only if the question needs    asks
                                                  it (select_deploy_payload_home)
    confirmed  until it or the USB volume that    always                        installs, or asks again
                the yes names is listed                                          when the yes does not cover
                                                                                 the disk it picked

Both runs try the volumes in the same order: the internal disk, the USB volume
the yes names, the one this install lives on, then the others. A failing
internal disk comes after the one this install lives on.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.device.disk_errors import (
    PREFLIGHT_WORDS,
    SMART_EVIDENCE,
    DiskFailingEvidence,
    read_disk_failing_evidence_conn,
)
from timecapsulesmb.device.disk_state import DiskState
from timecapsulesmb.device.storage import MaStVolume, PayloadHome
from timecapsulesmb.transport.ssh import SshConnection


# Why the internal disk is not used, by what may help. Several reasons share
# each text (telemetry has the exact one), so it names what helps and does not
# guess at the cause. "format" says to restart first: a disk listed without
# partitions can come back by itself. On a disk that is failing, Disk Repair, a
# restart, a wipe or deleting files is no first step. Install's question and
# Disk Repair both say it, except "repair": Disk Repair lists a read-only disk
# like any other. The app has its own translations (internal_disk_out.<key>).
INTERNAL_DISK_OUT_TEXTS: dict[str, str] = {
    "restart": (
        "TimeCapsuleSMB cannot use the device's internal disk right now. Unplugging the device for 10 seconds and "
        "plugging it back in may bring the disk back."
    ),
    "full": (
        "The device's internal disk is full. Delete files you no longer need from the disk, or older Time Machine "
        "backups, then run {install} again."
    ),
    "repair": (
        "The device mounted its internal disk read-only, so TimeCapsuleSMB cannot use it. {repair} may make it usable "
        "again."
    ),
    "format": (
        "The device's internal disk has no volume TimeCapsuleSMB can use. Restart the device and try again first. If "
        "that does not help and the disk holds nothing you need, {wipe} formats it."
    ),
    "replace": "The device's internal disk has failed and needs to be replaced.",
    "failing": (
        "The internal disk reported errors it could not recover from, so it may be failing. Copy off the files you "
        "need first."
    ),
    "failing_smart": (
        "The internal disk's own health check (SMART) says it is failing. Copy off the files you need first, then "
        "replace the disk."
    ),
}


def internal_disk_out_key(state: DiskState) -> str:
    """Which of INTERNAL_DISK_OUT_TEXTS fits the state. A failing disk that
    still works has one too: Samba can be kept off it."""
    if state.failing is not None and state.remedy != "replace":
        return "failing_smart" if state.failing == "smart" else "failing"
    return state.outcome


def internal_disk_out_text(state: DiskState, client: Literal["app", "cli"]) -> str:
    """`client` names the operations the app's way or the CLI's."""
    return INTERNAL_DISK_OUT_TEXTS[internal_disk_out_key(state)].format(**PREFLIGHT_WORDS[client])


USB_QUESTION_TITLE = "Install on a USB Disk?"
USB_QUESTION_ACTION = "Install on USB Disk"


def usb_question_text(disk: str) -> str:
    return f"Install on the USB disk “{disk}” instead? File sharing stops when that disk is unplugged."


# The app's one question covers the restart too; the CLI asks about it next.
USB_QUESTION_RESTART = "The device restarts during the install."


USB_QUESTION_DISK_ERRORS = "That USB disk may be failing: the device reported errors on it."


@dataclass(frozen=True)
class PayloadDiskChoice:
    payload_home: PayloadHome
    # None in a dry run, which reads no disk.
    volume: MaStVolume | None = None
    # The internal disk's state; None on an AirPort Extreme, and when the
    # device gave no list of disks.
    internal: DiskState | None = None
    # Every usable volume listed on a USB disk.
    usb_volumes: tuple[MaStVolume, ...] = ()
    # The volume among usb_volumes that Samba runs from now.
    installed_roots: frozenset[str] = frozenset()
    # The Flash config names another volume than this one.
    moves: bool = False
    # The yes this run was sent names one of usb_volumes.
    usb_agreed: bool = False

    @property
    def disk_name(self) -> str:
        return "" if self.volume is None else self.volume.name or self.volume.volume_root

    @property
    def beside_internal(self) -> bool:
        """On USB, on a device where Samba belongs on the internal disk."""
        return self.volume is not None and not self.volume.builtin and self.internal is not None

    @property
    def replaces_internal(self) -> bool:
        """On USB because the internal disk of this device cannot be used."""
        return self.beside_internal and self.internal is not None and not self.internal.usable

    @property
    def leaves_internal_alone(self) -> bool:
        """On USB beside an internal disk that is out or failing: the install
        needs nothing of that disk. What it migrates or deletes there could
        fail or hang, and stop the install."""
        return self.beside_internal and self.internal is not None and not self.internal.trusted

    @property
    def needs_question(self) -> bool:
        return self.replaces_internal and self.payload_home.volume_root not in self.installed_roots

    @property
    def summary(self) -> Summary | None:
        """What the choice changes or what it was made from, when that is not
        plain from the device: a line in the log."""
        if self.volume is None:
            return None
        if self.replaces_internal:
            return Summary(
                "deploy.usb_disk_instead",
                f"The internal disk could not be used, so the install uses the USB disk “{self.disk_name}”.",
                (self.disk_name,),
            )
        if self.volume.builtin and self.usb_agreed:
            return Summary(
                "deploy.internal_disk_back",
                "The internal disk can be used again, so the install uses it instead of the USB disk.",
            )
        if self.volume.builtin and self.installed_roots:
            return Summary(
                "deploy.back_to_internal", "Samba moves from the USB disk back to the internal disk.",
            )
        if self.beside_internal or not self.volume.builtin and (self.moves or len(self.usb_volumes) > 1):
            return Summary(
                "deploy.usb_disk_chosen", f"The install uses the USB disk “{self.disk_name}”.", (self.disk_name,),
            )
        return None

    def question(self, *, usb_errors: bool = False, client: Literal["app", "cli"] = "app") -> str:
        """The question when needs_question: why the internal disk is not
        used, then what is offered, then the USB disk's own errors. The app
        shows its own translation (confirm.deploy.usb_disk)."""
        assert self.internal is not None
        offer = usb_question_text(self.disk_name)
        return "\n\n".join([
            internal_disk_out_text(self.internal, client),
            f"{offer} {USB_QUESTION_RESTART}" if client == "app" else offer,
            *([USB_QUESTION_DISK_ERRORS] if usb_errors else []),
        ])

    @property
    def _warns_of_internal(self) -> bool:
        """Whether a warning about the internal disk is due: Samba goes on it,
        or on a USB disk without the question, which would have said it. A
        disk that needs replacing gives no files back to copy off."""
        return (self.internal is not None and not self.needs_question
                and self.internal.remedy != "replace")

    def smart_evidence(self) -> DiskFailingEvidence | None:
        """The internal disk's own SMART verdict, when it is due. diskd
        reports one for the built-in disk only."""
        if self.internal is None or not self._warns_of_internal:
            return None
        return SMART_EVIDENCE if self.internal.failing == "smart" else None

    def internal_evidence(self, logged: DiskFailingEvidence | None) -> DiskFailingEvidence | None:
        """What says that the internal disk is failing, when it is due."""
        if self._warns_of_internal and logged is not None and logged.internal_disk_errors:
            return logged
        return self.smart_evidence()


def picked_disk_evidence(
    connection: SshConnection, disk: PayloadDiskChoice, logged: DiskFailingEvidence | None, *,
    update_fields: Callable[..., None],
) -> DiskFailingEvidence | None:
    """What to warn about once the disk is picked. `logged` was read before
    the pick, which can fail on the same disk, and may be about another one:
    the disk Samba goes on comes first. Beside the internal disk, the
    USB disk's own errors come first: Samba goes there. The question tells the
    internal one's; without a question they are the warning. It is asked only
    when the USB disk does not hold the running install, so the manager's
    title, which is about the disk that does, is no evidence against it."""
    if not disk.beside_internal:
        return disk.internal_evidence(logged) or logged
    usb = None
    if logged is not None and disk.volume is not None:
        usb = read_disk_failing_evidence_conn(
            connection, volume=disk.volume.partition_device, holds_payload=not disk.needs_question,
            update_fields=update_fields)
    return usb or disk.internal_evidence(logged)
