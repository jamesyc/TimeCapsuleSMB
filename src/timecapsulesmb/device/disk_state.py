"""What was read about a disk, as one reason and the outcome it calls for.

Install, Checkup, Uninstall and Disk Repair all need the same answer about a
Time Capsule's internal disk: is it usable, and if not, would a restart, a
format or a new disk help? They look at its volumes in different ways (Install
claims and writes to one, Checkup reads the mount table), so each fills in a
DiskEvidence. disk_step turns that into the disk's state, or names the one
read that is still open:

    evidence                          open read   states it can end in
    no list of disks                  -           None
    no internal disk listed           model       not_listed; None on an AirPort Extreme or a model not told
    a volume listed                   volumes     usable, full, not_writable, read_only, not_held, not_mounted,
                                                  soft_disconnected
    none listed, and a failed         -           seagate_failed, size_misreported, soft_disconnected
      Seagate, a size far too small
      or a disk diskd lost
    none listed                       table       blank, foreign, bogus_map, volume_not_listed, table_unreadable

Every open read ends in a state, so there is never a second one. The volumes
are the caller's to look at; settle_internal_disk_conn does the other two.

An ACPd that does not answer and a process stuck on a disk say nothing about a
disk's state, and stop the callers first.

Two more facts change what helps, so the state carries them too: something
that leaves no disk to be judged or worked on yet (`hold`), and that the disk
is failing (`failing`). A disk that works is used whatever they say. For one
that does not, the first row that fits is the outcome, and the only advice a
screen may give:

    outcome   when                                                      advice
    use       usable                                                    -
    replace   seagate_failed: the size in MaSt's list is proof enough   a new disk
    wait      hold (DiskHold)                                           what the hold is; never a restart, an unplug,
                                                                        a wipe or a repair
    failing   failing: its SMART verdict, or errors the kernel          copy the files off first; no Disk Repair,
              logged this boot                                          restart or wipe
    restart   not_listed, volume_not_listed, table_unreadable,          unplug or restart
              size_misreported, soft_disconnected, not_mounted,
              not_held, not_writable
    full      full                                                      make room
    repair    read_only                                                 Disk Repair
    format    blank, foreign, bogus_map                                 restart, then a wipe

Only Checkup sees a hold: the other commands restart the device, so one stops
them before they ask about a disk (runtime.require_no_disk_check,
storage.require_no_in_memory_volumes).

A disk listed without partitions may only be slow to appear, so "format" is an
answer for after storage.wait_for_mast_volumes_conn, and its texts still say to
restart first.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, get_args

from timecapsulesmb.device.compat import airport_has_no_internal_disk
from timecapsulesmb.device.probe import probe_remote_airport_identity_conn
from timecapsulesmb.device.storage import MaStDiskSnapshot, PayloadCandidateCheck, usable_partitions, wipe_refusal
from timecapsulesmb.device.wipe import GptVerdict, read_gpt_verdict_conn
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.ssh import SshConnection

DiskOutcome = Literal["use", "wait", "replace", "failing", "restart", "full", "repair", "format"]
# Why no disk is judged or worked on yet. Each has its own line in Checkup,
# which any advice about a disk would contradict:
#   stuck      a process waits on a disk or for kernel memory, or Apple's diskd
#              waits for ACPd: a read could join it
#   in_memory  a volume exists only until the next restart
#              (wipe.read_in_memory_volumes_conn)
#   busy       a disk is being formatted or checked
#   unseen     the process list is not whole, so any of these may be missing
#   diskd      Apple's diskd has not handed the disks to the manager yet, and
#              MaSt may list none meanwhile (diskd.DiskdHandoff)
DiskHold = Literal["stuck", "in_memory", "busy", "unseen", "diskd"]
# Why the disk counts as failing: diskd's SMART verdict, which is the drive's
# own and outranks the rest, or transfers the kernel gave up on this boot.
DiskFailing = Literal["smart", "errors"]
# What became of a volume, best first: mounted and held but without room for a
# folder, refusing the write for another reason than a read-only mount, mounted
# read-only, mounted but not held (diskd may unmount it under an install), or
# not mounted. Checkup, which writes nothing, never sees full or not_writable.
VolumeState = Literal["usable", "full", "not_writable", "read_only", "not_held", "not_mounted"]
# Whether the device's model has an internal disk; "unsaid" when it did not
# tell its model. An ambiguous model counts as one that has, so callers say
# only what was observed: no internal disk was detected.
InternalDiskModel = Literal["has_one", "has_none", "unsaid"]
DiskRead = Literal["model", "volumes", "table"]
DiskReason = Literal[
    "usable",
    "not_listed", "volume_not_listed", "table_unreadable", "size_misreported", "soft_disconnected",
    "not_mounted", "not_held", "read_only", "not_writable", "full",
    "blank", "foreign", "bogus_map",
    "seagate_failed",
]

DISK_OUTCOMES: dict[DiskReason, DiskOutcome] = {
    "usable": "use",
    "not_listed": "restart",
    "volume_not_listed": "restart",
    "table_unreadable": "restart",
    "size_misreported": "restart",
    "soft_disconnected": "restart",
    "not_mounted": "restart",
    "not_held": "restart",
    "not_writable": "restart",
    "full": "full",
    "read_only": "repair",
    "blank": "format",
    "foreign": "format",
    "bogus_map": "format",
    "seagate_failed": "replace",
}

_GPT_REASONS: dict[str, DiskReason] = {
    "apple_hfs": "volume_not_listed",
    "blank": "blank",
    "foreign": "foreign",
    "bogus_map": "bogus_map",
    "unreadable": "table_unreadable",
}


@dataclass(frozen=True)
class DiskState:
    reason: DiskReason
    # None for not_listed.
    disk: MaStDiskSnapshot | None = None
    # `gpt show`'s, when it was read; its formats word the message.
    verdict: GptVerdict | None = None
    hold: DiskHold | None = None
    failing: DiskFailing | None = None

    @property
    def outcome(self) -> DiskOutcome:
        if self.usable:
            return "use"
        if self.remedy == "replace":
            return "replace"
        if self.hold is not None:
            return "wait"
        return "failing" if self.failing is not None else self.remedy

    @property
    def remedy(self) -> DiskOutcome:
        """What the reason alone calls for, whatever else is wrong."""
        return DISK_OUTCOMES[self.reason]

    @property
    def wrong_size(self) -> bool:
        """The drive reports a size it cannot have: a restart gives it no
        volume, and it is not wiped (storage.wipe_refusal)."""
        return self.reason in ("seagate_failed", "size_misreported")

    @property
    def usable(self) -> bool:
        return self.reason == "usable"

    @property
    def trusted(self) -> bool:
        """It works, and nothing says to keep Samba off it."""
        return self.usable and self.hold is None and self.failing is None


@dataclass(frozen=True)
class DiskEvidence:
    """What a caller has read. None: not read."""

    # MaSt's; None as well when the device gave no list.
    disks: Sequence[MaStDiskSnapshot] | None
    model: InternalDiskModel | None = None
    # By volume root, of any disk's volumes.
    volumes: Mapping[str, VolumeState] | None = None
    # `gpt show`'s, of the internal disk.
    table: GptVerdict | None = None
    # The kernel logged errors on the internal disk this boot.
    errors: bool = False
    hold: DiskHold | None = None


def internal_disk_failing(evidence: DiskEvidence) -> DiskFailing | None:
    """What says that the internal disk is failing; known before its volumes
    are looked at."""
    if any(disk.builtin and disk.smart_status == "failing" for disk in evidence.disks or ()):
        return "smart"
    return "errors" if evidence.errors else None


def volume_after_test(check: PayloadCandidateCheck) -> VolumeState:
    """What Install's claim and write test found."""
    if check.mounted:
        if check.writable:
            return "usable"
        if "No space left on device" in check.write_error:
            return "full"
        return "read_only" if "Read-only file system" in check.write_error else "not_writable"
    return "not_held" if check.mount.present else "not_mounted"


def best_volume(states: Iterable[VolumeState]) -> VolumeState:
    """A disk's volumes, or several disks', by the one that got furthest."""
    return min(states, key=get_args(VolumeState).index, default="not_mounted")


def disk_step(
    disk: MaStDiskSnapshot, *, volumes: Mapping[str, VolumeState] | None = None, table: GptVerdict | None = None,
) -> DiskState | Literal["volumes", "table"]:
    """The state of a disk MaSt lists, or the read it still needs."""
    refusal = wipe_refusal(disk)
    roots = [f"/Volumes/{partition.device}" for partition in usable_partitions(disk)]
    if roots:
        states = [volumes[root] for root in roots if root in volumes] if volumes is not None else []
        if not states:
            return "volumes"
        best = best_volume(states)
        # diskd can call a disk lost that still serves: a volume that works is the proof.
        return DiskState(refusal if refusal is not None and best != "usable" else best, disk)
    if refusal is not None:
        return DiskState(refusal, disk)
    return "table" if table is None else DiskState(_GPT_REASONS[table.kind], disk, table)


def internal_disk_step(evidence: DiskEvidence) -> DiskState | DiskRead | None:
    """The internal disk's state, or the read it still needs; None when there
    is nothing to say about one."""
    if evidence.disks is None:
        return None
    internal = next((disk for disk in evidence.disks if disk.builtin), None)
    if internal is not None:
        step = disk_step(internal, volumes=evidence.volumes, table=evidence.table)
    elif evidence.model is None:
        return "model"
    elif evidence.model == "has_one":
        step = DiskState("not_listed")
    else:
        return None
    if not isinstance(step, DiskState):
        return step
    return replace(step, hold=evidence.hold, failing=internal_disk_failing(evidence))


def settle_internal_disk_conn(connection: SshConnection, evidence: DiskEvidence) -> DiskState | None:
    """The internal disk's state, doing the read `evidence` leaves open. None
    when there is nothing to say: internal_disk_step's None, volumes nobody
    looked at, and a device that did not answer."""
    step = internal_disk_step(evidence)
    if step == "model":
        evidence = replace(evidence, model=read_internal_disk_model_conn(connection))
    elif step == "table":
        internal = next(disk for disk in evidence.disks if disk.builtin)
        evidence = replace(evidence, table=read_gpt_verdict_conn(connection, internal.device))
    step = internal_disk_step(evidence)
    return step if isinstance(step, DiskState) else None


def internal_disk_model(no_internal_disk: bool) -> InternalDiskModel:
    return "has_none" if no_internal_disk else "has_one"


def read_internal_disk_model_conn(connection: SshConnection) -> InternalDiskModel | None:
    """None for a device that did not answer."""
    try:
        identity = probe_remote_airport_identity_conn(connection)
    except TransportError:
        return None
    if identity.model is None and identity.syap is None:
        return "unsaid"
    return internal_disk_model(airport_has_no_internal_disk(model=identity.model, syap=identity.syap))
