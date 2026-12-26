from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
import re
import shlex
import time
import uuid
from typing import Literal

from timecapsulesmb.core.config import MANAGED_PAYLOAD_DIR_NAME
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device import acpd
from timecapsulesmb.device.acp import (
    ACP_TIMEOUT_SECONDS, DEVICE_ACP_PATH, AcpReply, ask_acp_conn, read_acp_conn, run_acp_conn,
)
from timecapsulesmb.device.command import NEVER_RAN
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.held_up import held_up
from timecapsulesmb.device.migration_jobs import FLASH_CONFIG_PATH
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection, run_ssh


MAST_DISCOVERY_ATTEMPTS = 10
MAST_DISCOVERY_DELAY_SECONDS = 3
# 60 s of reads while every disk shows no partitions (wait_for_mast_volumes_conn).
MAST_PARTITIONLESS_ATTEMPTS = 20
DISKD_USE_VOLUME_GUARD_ATTEMPTS = 2
DRY_RUN_VOLUME_ROOT_PLACEHOLDER = "resolved from MaSt at deploy time"
DRY_RUN_DEVICE_PATH_PLACEHOLDER = "resolved from MaSt at deploy time"
UNINSTALL_DRY_RUN_VOLUME_ROOT_PLACEHOLDER = "resolved from MaSt at uninstall time"
ACPD_DISKS_UNREADABLE_MESSAGE = acpd.acpd_broken_message(
    "the AirPort service on this device is not answering", note="Its disks cannot be read. ",
)
# The test is an SSH command: a slow link times it out as surely as a slow disk.
DISK_WRITE_TEST_UNRESPONSIVE_MESSAGE = (
    "The device did not finish a test write to the disk in time. A slow connection to the device can cause this, "
    "and so can a disk that is slow to respond."
)


class StorageDeviceError(DeviceError):
    code: ErrorCode


@dataclass(frozen=True)
class MaStVolume:
    disk_device: str
    partition_device: str
    volume_root: str
    name: str
    adisk_uuid: str
    builtin: bool
    format: str

    @property
    def device_path(self) -> str:
        return f"/dev/{self.partition_device}"


@dataclass(frozen=True)
class MaStPartitionSnapshot:
    device: str
    name: str
    format: str
    # diskd's sizes, in MiB.
    size_mib: int | None = None
    used_mib: int | None = None
    free_mib: int | None = None
    # How many diskd.useVolume holds the volume has; 0 on a mounted volume
    # is part of diskd's hang signature (with the disk's soft_disconnected).
    users: int | None = None
    # The volume's uuid; an erase gives the new volume a new one.
    uuid: str = ""


@dataclass(frozen=True)
class MaStDiskSnapshot:
    device: str
    name: str
    size: object | None
    builtin: bool
    partitions: tuple[MaStPartitionSnapshot, ...]
    # Apple's own name for the disk ("Disk 1"), and diskd's SMART verdict
    # ("verified" or "failing"), which it reports for the built-in disk only.
    label: str | None = None
    smart_status: str | None = None
    # The drive's model (MaSt's `vendor`; byte-swapped on NetBSD 6's wd0),
    # firmware (`revision`) and serial (`product`).
    model: str | None = None
    revision: str | None = None
    soft_disconnected: bool | None = None
    product: str | None = None
    # The disk's uuid: a name-based uuid over the drive's identity and size,
    # so a wipe or an erase keeps it.
    uuid: str = ""

    @property
    def size_mib(self) -> int | None:
        """diskd's size, in MiB, rounded down: the kernel's (drvctl's) size."""
        return _whole_number(self.size)


# Internal disks under this many MiB (15 GB) with no partitions: the drive
# misreports its size, as a failed Seagate does (seagate_disk_failed, checked
# first); diskd takes the size from the kernel, so nothing else tells it from a
# real small disk. No Time Capsule shipped with an internal disk under 16 GB.
# Apple's erase would format the disk at the size it reports, so Wipe Internal
# Disk refuses it, and Install and Checkup say so instead of offering the wipe.
MISREPORTED_DISK_SIZE_LIMIT_MIB = 14305


def disk_size_misreported(disk: MaStDiskSnapshot) -> bool:
    """Whether the internal disk reports a size far below its real one. Only
    the internal disk: a blank USB stick under 15 GB is a real small disk."""
    size = disk.size_mib
    return disk.builtin and not disk.partitions and size is not None and size < MISREPORTED_DISK_SIZE_LIMIT_MIB


# A Seagate drive that cannot load its firmware from its own platters (failed
# heads or a damaged firmware area) runs from the code in its ROM, which
# reports 8,089,950 sectors (3950 MiB, Windows' "3.86 GB") whatever the
# drive's real size, its generic model name (ST3000DM001, without the "APPLE
# HDD" Apple's firmware area adds) and an unreadable sector 0. The 2 TB and 3 TB
# Seagates of TC8,119s report exactly this size when they fail.
SEAGATE_ROM_DISK_SIZE_MIB = 3950


def seagate_disk_failed(disk: MaStDiskSnapshot) -> bool:
    """Whether the internal disk is a Seagate running from its ROM: a
    misreported size (disk_size_misreported) of exactly its ROM's. It can
    list no partitions, since the kernel finds its wedges in sector 0, so
    every reader of the disk's partitions agrees with this rule."""
    return disk_size_misreported(disk) and disk.size_mib == SEAGATE_ROM_DISK_SIZE_MIB


WipeRefusal = Literal["seagate_failed", "size_misreported", "soft_disconnected"]


def wipe_refusal(disk: MaStDiskSnapshot) -> WipeRefusal | None:
    """Why Wipe Internal Disk refuses this internal disk from MaSt alone, or
    None: a failed Seagate (seagate_disk_failed), a size far below its real
    one (Apple's erase would format it at that size), or a disk diskd has
    lost (its RPCs about it can hang). The wipe raises its error from this
    (services.wipe_disk.require_wipeable); the failing-disk warning leaves out
    its wipe sentence for it. Checks that need more than MaSt (other disks'
    labels, running disk jobs) are the wipe's own."""
    if seagate_disk_failed(disk):
        return "seagate_failed"
    if disk_size_misreported(disk):
        return "size_misreported"
    if disk.soft_disconnected:
        return "soft_disconnected"
    return None


def usable_partitions(disk: MaStDiskSnapshot) -> tuple[MaStPartitionSnapshot, ...]:
    """The disk's HFS volumes that Samba and Install can use (MaStReadResult.volumes)."""
    return tuple(partition for partition in disk.partitions
                 if partition.device.startswith("dk") and partition.format == "hfs" and partition.uuid)


@dataclass(frozen=True)
class PayloadHome:
    volume_root: str
    device_path: str
    payload_dir_name: str

    @property
    def payload_dir(self) -> str:
        return f"{self.volume_root}/{self.payload_dir_name}"

    @property
    def private_dir(self) -> str:
        return f"{self.payload_dir}/private"

    @property
    def disk_key(self) -> str:
        return PurePosixPath(self.volume_root).name


# What one MaSt read says about the disks, and what a caller may conclude:
#
#   disks                      means                      a caller may say
#   None                       acp gave no list           disks_unreadable, nothing about any disk
#   ()                         the device lists none      no disk detected
#   disks, none `builtin`      only USB disks             no internal disk detected (none exists on an Extreme)
#   disks, one `builtin`       the internal disk's state  its volumes, size and so on
#
# Callers read `disks`, or read_mast_volumes_conn, which raises for the first
# row: `volumes` is () for it too.
@dataclass(frozen=True)
class MaStReadResult:
    disks: tuple[MaStDiskSnapshot, ...] | None
    reply: AcpReply

    @property
    def failure(self) -> str:
        """Why `disks` is None, as one short line."""
        if self.reply.failure:
            return self.reply.failure
        printed = f": {self.reply.value}" if isinstance(self.reply.value, str) else ""
        return f"MaSt is not a list of disks{printed}"[:200]

    @property
    def volumes(self) -> tuple[MaStVolume, ...]:
        return mast_volumes(self.disks or ())


@dataclass(frozen=True)
class MaStDiscoveryResult(MaStReadResult):
    """What wait_for_mast_volumes_conn ended with: the last read that gave a
    list, or the last read when none did. `attempts` counts every read, and
    `unread` those without a list."""
    attempts: int
    unread: int = 0


@dataclass(frozen=True)
class PayloadCandidateCheck:
    volume: MaStVolume
    mount: VolumeMountResult
    writable: bool | None
    # The device's own words when the test write failed.
    write_error: str = ""

    @property
    def mounted(self) -> bool:
        return bool(self.mount)


@dataclass(frozen=True)
class PayloadHomeSelection:
    payload_home: PayloadHome | None
    checks: tuple[PayloadCandidateCheck, ...]


@dataclass(frozen=True)
class PayloadVerificationResult:
    ok: bool
    detail: str


def build_dry_run_payload_home(payload_dir_name: str) -> PayloadHome:
    return PayloadHome(
        volume_root=DRY_RUN_VOLUME_ROOT_PLACEHOLDER,
        device_path=DRY_RUN_DEVICE_PATH_PLACEHOLDER,
        payload_dir_name=payload_dir_name,
    )


def mast_volumes(disks: Iterable[MaStDiskSnapshot]) -> tuple[MaStVolume, ...]:
    """The volumes Samba and Install can use, in Apple's order."""
    return tuple(
        MaStVolume(
            disk_device=disk.device,
            partition_device=partition.device,
            volume_root=f"/Volumes/{partition.device}",
            name=partition.name or partition.device,
            adisk_uuid=partition.uuid,
            builtin=disk.builtin,
            format=partition.format,
        )
        for disk in disks for partition in usable_partitions(disk)
    )


def _uuid_from_value(value: object) -> str:
    """All zeros is none, as for the service (mast.c, uuid_value)."""
    return str(uuid.UUID(bytes=value)) if isinstance(value, bytes) and len(value) == 16 and any(value) else ""


def _whole_number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _partition_snapshot_from_mapping(partition: dict[str, object]) -> MaStPartitionSnapshot:
    return MaStPartitionSnapshot(
        device=str(partition.get("deviceName") or ""),
        name=str(partition.get("name") or ""),
        format=str(partition.get("format") or "").lower(),
        size_mib=_whole_number(partition.get("size")),
        used_mib=_whole_number(partition.get("sizeUsed")),
        free_mib=_whole_number(partition.get("sizeFree")),
        users=_whole_number(partition.get("users")),
        uuid=_uuid_from_value(partition.get("uuid")),
    )


def _disk_snapshot_from_mapping(disk: dict[str, object]) -> MaStDiskSnapshot:
    lost = disk.get("softDisconnected")
    return MaStDiskSnapshot(
        device=str(disk.get("deviceName") or ""),
        name=str(disk.get("name") or ""),
        size=disk.get("size"),
        builtin=bool(disk.get("builtin")),
        partitions=tuple(map(_partition_snapshot_from_mapping, disk.get("partitions", ()))),
        label=_optional_text(disk.get("info")),
        smart_status=_optional_text(disk.get("smartStatus")),
        model=_optional_text(disk.get("vendor")),
        revision=_optional_text(disk.get("revision")),
        soft_disconnected=lost if isinstance(lost, bool) else None,
        product=_optional_text(disk.get("product")),
        uuid=_uuid_from_value(disk.get("uuid")),
    )


def disks_from_mast(mast: object) -> tuple[MaStDiskSnapshot, ...] | None:
    """The disks MaSt lists, () for an empty list, and None for anything but
    an array of disks, each one's partitions (when listed) an array too: a
    malformed read is never taken for a device without disks."""
    if not isinstance(mast, list) or not all(isinstance(disk, dict) for disk in mast):
        return None
    for disk in mast:
        partitions = disk.get("partitions", [])
        if not isinstance(partitions, list) or not all(isinstance(partition, dict) for partition in partitions):
            return None
    return tuple(map(_disk_snapshot_from_mapping, mast))


DISKS_UNREADABLE_MESSAGE = "The AirPort service on the device did not return its list of disks."


def disks_unreadable_error(read: MaStReadResult, error: Callable[..., DeviceError] = StorageDeviceError) -> DeviceError:
    """The error for a MaSt read whose `disks` is None. An ACPd that does not
    answer syUT, and a process stuck on the disk, have errors of their own
    (raise_if_acpd_silent), so nothing here blames either."""
    return error(DISKS_UNREADABLE_MESSAGE, code=ErrorCode.DISKS_UNREADABLE, detail=f"acp: {read.failure}")


def mast_disk_inventory_debug_summary(disks: tuple[MaStDiskSnapshot, ...]) -> list[dict[str, object]]:
    return [
        {
            "disk": disk.device,
            "name": disk.name,
            "size": disk.size,
            "builtin": disk.builtin,
            "partitions": [
                {"part": partition.device, "format": partition.format, "name": partition.name}
                for partition in disk.partitions
            ],
        }
        for disk in disks
    ]


def raise_if_held_up(listing: str) -> None:
    """Raise what this process listing (acpd.read_processes) says holds the
    device up (device.held_up). An Apple diskd stuck on the disk lists no
    disk, or one without partitions, and a device that cannot start a process
    cannot list any, so a missing disk is looked for here before it is called
    missing."""
    held = held_up(listing)
    if held is not None:
        raise StorageDeviceError(held.message, code=held.code, detail=held.facts)


def raise_if_acpd_silent(connection: SshConnection, *, after: SshCommandTimeout | None = None) -> None:
    """After an acp call failed or hung: raise raise_if_held_up's error, such
    as for a process stuck on the disk, which ACPd waits behind, whether or not
    it still answers syUT; else acpd_broken when ACPd itself does not answer syUT,
    or acpd_quit when it is not running at all (acpd.acpd_quit). A syUT read the
    device could not start says nothing of ACPd, and is raised when the process
    list does not name the cause either. `after` is the hang being explained:
    when SSH cannot run the syUT read, that hang is re-raised, with the SSH
    error as its cause, and nothing more is read."""
    answers: bool | TransportError
    try:
        answers = acpd.acpd_answers(connection)
    except NEVER_RAN as exc:
        answers = exc
    except TransportError as exc:
        if after is None:
            raise
        raise after from exc
    listing = acpd.read_processes(connection)
    raise_if_held_up(listing)
    if isinstance(answers, TransportError):
        # Not `after`'s doing, so not read as that timeout (errors.bare_timeout).
        raise answers from None
    if answers:
        return
    gone = acpd.acpd_quit(connection, listing)
    if gone is not None:
        raise StorageDeviceError(
            f"{acpd.acpd_broken_message(gone.what, note=gone.note)} Its disks cannot be read.", code=ErrorCode.ACPD_QUIT,
        )
    raise StorageDeviceError(ACPD_DISKS_UNREADABLE_MESSAGE, code=ErrorCode.ACPD_BROKEN)


def read_mast_conn(connection: SshConnection, *, timeout: int = ACP_TIMEOUT_SECONDS) -> MaStReadResult:
    """One MaSt read, for a caller that only wants the answer if there is one:
    a failure is raised as it is, with no ACPd or process reads after it."""
    reply = read_acp_conn(connection, "MaSt", timeout=timeout)
    return MaStReadResult(disks_from_mast(reply.value), reply)


def read_mast_volumes_with_output_conn(connection: SshConnection, *, check_acpd: bool = True) -> MaStReadResult:
    """One MaSt read, with ACPd checked after one that hangs, and after one
    without a list unless the caller already checked it (`check_acpd`)."""
    try:
        read = read_mast_conn(connection, timeout=60)
    except SshCommandTimeout as exc:
        raise_if_acpd_silent(connection, after=exc)
        raise
    if read.disks is None and check_acpd:
        raise_if_acpd_silent(connection)
    return read


MAST_LIST_READS = 3


def read_mast_list_conn(connection: SshConnection) -> MaStReadResult:
    """MaSt, asked again when it gave no list (the result's disks are None):
    a read can fail once."""
    read = read_mast_volumes_with_output_conn(connection)
    for _attempt in range(MAST_LIST_READS - 1):
        if read.disks is not None:
            break
        time.sleep(MAST_DISCOVERY_DELAY_SECONDS)
        read = read_mast_volumes_with_output_conn(connection)
    return read


def read_mast_volumes_conn(connection: SshConnection) -> tuple[MaStVolume, ...]:
    """The HFS volumes MaSt lists. Raises disks_unreadable when it gave no
    list, which the callers would otherwise take for a device with no volumes;
    the metadata migration reads it with Samba already stopped."""
    read = read_mast_list_conn(connection)
    if read.disks is None:
        raise disks_unreadable_error(read)
    return read.volumes


_MOUNTED_HFS_VOLUME = re.compile(r"^/dev/(dk\d+) on (/Volumes/\1) type hfs\b", re.MULTILINE)


def read_mounted_hfs_volumes_conn(connection: SshConnection) -> tuple[MaStVolume, ...]:
    """The data volumes the kernel has mounted now, for a caller whose MaSt
    read gave no list. The mount table does not say which disk a volume is on,
    nor its name, so those stay empty; a volume diskd has not mounted, or
    unmounted to let its disk sleep, is not in it."""
    proc = run_ssh(connection, "/sbin/mount", check=False, timeout=30)
    return tuple(
        MaStVolume(disk_device="", partition_device=device, volume_root=root, name="", adisk_uuid="", builtin=False, format="hfs")
        for device, root in _MOUNTED_HFS_VOLUME.findall(proc.stdout or "")
    )


def wait_for_mast_volumes_conn(
    connection: SshConnection,
    *,
    attempts: int = MAST_DISCOVERY_ATTEMPTS,
    delay_seconds: int = MAST_DISCOVERY_DELAY_SECONDS,
    partitionless_attempts: int = MAST_PARTITIONLESS_ATTEMPTS,
    expect_internal: bool = False,
    usb_agreed: Callable[[str], bool] | None = None,
) -> MaStDiscoveryResult:
    """Read MaSt until it lists an HFS volume, or a disk with partitions.

    With `expect_internal` (every device not known to be an AirPort Extreme)
    only the internal disk's count: a USB disk can be listed first, and
    ending there would install on it while the internal disk is starting.
    `usb_agreed` says whether the user agreed to use a USB volume, by its
    UUID, after the internal disk was waited for: its being listed ends the
    wait too.

    No disk at all, or only usable USB disks where an internal one is
    expected, is waited out for `attempts` reads. A disk that shows no
    partitions is waited out for `partitionless_attempts`: healthy disks show
    `partitions: []` for a while after they appear, and the internal disk that
    reports the wrong size sometimes recovers. A read without a list counts as
    a read, and says nothing of the disks: the last list, if there was one,
    still sets the wait and is what the caller gets to explain."""
    attempts = max(attempts, 1)
    listed: MaStReadResult | None = None
    unread = 0
    attempt = 0
    while True:
        attempt += 1
        # One syUT check per wait: ACPd that answered it once is not asked again.
        read = read_mast_volumes_with_output_conn(connection, check_acpd=not unread)
        if read.disks is None:
            unread += 1
        else:
            listed = read
        last = listed or read
        disks = last.disks or ()
        internal = tuple(disk for disk in disks if disk.builtin)
        awaited = internal if expect_internal else disks
        settled = (any(disk.partitions for disk in awaited)
                   or usb_agreed is not None and any(usb_agreed(volume.adisk_uuid) for volume in last.volumes))
        # The disks that may still show partitions: the internal one, else any
        # while nothing is usable yet.
        starting = internal or (() if last.volumes else disks)
        limit = max(partitionless_attempts, attempts) if any(not disk.partitions for disk in starting) else attempts
        if settled or attempt >= limit:
            return MaStDiscoveryResult(last.disks, last.reply, attempts=attempt, unread=unread)
        time.sleep(delay_seconds)


def _remote_mounted_test(volume_root: str) -> str:
    quoted_root = shlex.quote(volume_root)
    return (
        f"df_line=$(/bin/df -k {quoted_root} 2>/dev/null | /usr/bin/tail -n +2 || true); "
        f'case "$df_line" in *" {volume_root}") exit 0 ;; esac; exit 1'
    )


# acp prints `### RPC function "NAME" failed: CODE` on stderr; keep CODE.
ACP_RPC_ERROR_CODE_SED = r"""sed -n 's/.*failed: \(-*[0-9][0-9]*\).*/\1/p' | sed -n '$p'"""


_RPC_STATUS = re.compile(r"<key>status</key>\s*<integer>\s*(-?\d+)\s*</integer>")
_RPC_FAILED = re.compile(r"### RPC function .* failed: (-?\d+)")


@dataclass(frozen=True)
class DiskdRpcReply:
    """One `acp rpc diskd.*` call. Two channels report failure: diskd's own
    handler answers in the reply plist's `status` (acp exits 0), while a call
    ACPd could not route (an RPC name that is not registered) makes acp print
    `### RPC function "NAME" failed: CODE` on stderr and exit 22."""

    exit_status: int
    status: int | None
    error_code: str | None

    @property
    def answered(self) -> bool:
        return self.exit_status == 0


def diskd_rpc_conn(connection: SshConnection, name: str, *arguments: str, timeout: int = 30) -> DiskdRpcReply:
    """Call a diskd RPC that changes something, through ACPd. `arguments` are
    acp's `name:type:value` words."""
    return _diskd_rpc_reply(run_acp_conn(connection, "rpc", f"diskd.{name}", *arguments, timeout=timeout))


def _diskd_rpc_reply(reply: AcpReply) -> DiskdRpcReply:
    status = _RPC_STATUS.search(reply.text)
    failed = _RPC_FAILED.findall(reply.text)
    return DiskdRpcReply(
        exit_status=reply.status,
        status=int(status.group(1)) if status else None,
        error_code=failed[-1] if failed else None,
    )


def diskd_rpc_status_conn(connection: SshConnection) -> str:
    """"answered" when ACPd routes diskd.getVolumeCounts, else acp's error code.

    getVolumeCounts is the second diskd RPC name a colliding diskd deletes, so
    it is gone before diskd.useVolume (see boot.sh's diskd guard)."""
    reply = _diskd_rpc_reply(ask_acp_conn(connection, "rpc", "diskd.getVolumeCounts"))
    if reply.answered:
        return "answered"
    return reply.error_code or "?"


@dataclass
class VolumeClaims:
    """The volume roots one operation holds a diskd.useVolume claim on.

    diskd counts the claims on each volume without recording who made them,
    unmounts the volume when diskd.unuseVolume takes the count to 0 (and on
    erase, archive or unplug), and forgets every count at a reboot. One claim
    pins the volume against another client's release (afpserver claims and
    releases around each AFP session), so an operation claims a volume once
    and then only checks that it is still mounted: still mounted means the
    count has not reached 0 since our claim. One found unmounted lost its
    claim and is claimed again.

    Known gap: diskd also mounts a disk by itself, with no claim, when it is
    attached. A USB disk unplugged and plugged back in during an operation can
    return at the same root (NetBSD reuses the lowest free dkN), and the
    operation then skips the claim on a volume nothing pins, so an AFP session
    ending before the operation stops afpserver can unmount it.

    Valid for one boot: a flow that reboots and then mounts volumes again needs
    a new one."""

    roots: set[str] = field(default_factory=set)

    def holds(self, volume_root: str) -> bool:
        return volume_root in self.roots

    def record(self, volume_root: str) -> None:
        self.roots.add(volume_root)


def render_ensure_volume_root_mounted_script(
    volume_root: str, wait_seconds: int, *, held: bool = False,
) -> str:
    root = shlex.quote(volume_root)
    mounted_test = shlex.quote(_remote_mounted_test(volume_root))
    attempts = DISKD_USE_VOLUME_GUARD_ATTEMPTS
    # A volume this operation already claimed needs no second claim while it
    # stays mounted (VolumeClaims); the report then lists no calls.
    held_check = (
        f'if /bin/sh -c {mounted_test}; then '
        'echo "use_volume_rcs= mounted=yes use_volume_errors= claim=held"; exit 0; fi; '
        if held else ""
    )
    # The last line reports each diskd.useVolume exit status, whether the
    # volume was mounted in the end, and the error acp printed for each call
    # (0 on success, ? when it printed no code; see VolumeMountResult).
    # acp exits 22 for every failed RPC, so only stderr carries the cause.
    # -6727 means ACPd lost diskd's RPC names (a second diskd deleted them) or
    # diskd does not know the volume. Either way diskd will not unmount it, so
    # a volume that is mounted is kept; the next reboot restores the names.
    report = '"use_volume_rcs=$use_volume_rcs mounted=%s use_volume_errors=$use_volume_errors"'
    return (
        f"mkdir -p {root}; "
        f"{held_check}"
        "use_volume_rcs=; use_volume_errors=; "
        "diskd_attempt=1; "
        f"while [ \"$diskd_attempt\" -le {attempts} ]; do "
        f"use_volume_err=$({DEVICE_ACP_PATH} rpc diskd.useVolume path:s:{root} 2>&1 >/dev/null); use_volume_rc=$?; "
        f"""use_volume_code=$(printf '%s\\n' "$use_volume_err" | {ACP_RPC_ERROR_CODE_SED}); """
        'if [ "$use_volume_rc" -eq 0 ]; then use_volume_code=0; elif [ -z "$use_volume_code" ]; then use_volume_code="?"; fi; '
        'use_volume_rcs="$use_volume_rcs${use_volume_rcs:+,}$use_volume_rc"; '
        'use_volume_errors="$use_volume_errors${use_volume_errors:+,}$use_volume_code"; '
        'if [ "$use_volume_rc" -eq 0 ]; then '
        "wait_attempt=0; "
        f'while [ "$wait_attempt" -le {wait_seconds} ]; do '
        f'if /bin/sh -c {mounted_test}; then echo {report % "yes"}; exit 0; fi; '
        f'if [ "$wait_attempt" -eq {wait_seconds} ]; then break; fi; '
        'wait_attempt=$((wait_attempt + 1)); sleep 1; '
        "done; "
        f'elif [ "$use_volume_code" = -6727 ] && /bin/sh -c {mounted_test}; then echo {report % "yes"}; exit 0; '
        "fi; "
        f'if [ "$diskd_attempt" -lt {attempts} ]; then sleep 1; fi; '
        'diskd_attempt=$((diskd_attempt + 1)); '
        "done; "
        f"if /bin/sh -c {mounted_test}; then mounted=yes; else mounted=no; fi; "
        f"echo {report % '$mounted'}; "
        "exit 1"
    )


@dataclass(frozen=True)
class VolumeMountResult:
    """Whether the volume is mounted and diskd will keep it; truthy on success.

    `detail` is the script's last line: each diskd.useVolume exit status,
    whether the volume was mounted in the end, and acp's error per call, e.g.
    "use_volume_rcs=22,22 mounted=no use_volume_errors=-6727,-6727", with no
    calls and `claim=held` for a mounted volume already claimed. Success
    is a claimed volume, or a mounted one whose claim failed with -6727 (diskd
    cannot unmount it). Any other failed request can still end with the volume
    mounted (`present`): diskd refused it, or mounted it after the wait.
    Deploy does not use such a volume, since diskd may unmount it under us."""

    mounted: bool
    detail: str = ""

    def __bool__(self) -> bool:
        return self.mounted

    @property
    def present(self) -> bool:
        return self.mounted or "mounted=yes" in self.detail.split()


def ensure_volume_root_mounted_conn(
    connection: SshConnection,
    volume_root: str,
    *,
    wait_seconds: int,
    claims: VolumeClaims,
) -> VolumeMountResult:
    script = render_ensure_volume_root_mounted_script(
        volume_root, wait_seconds, held=claims.holds(volume_root),
    )
    timeout = max(30, wait_seconds * DISKD_USE_VOLUME_GUARD_ATTEMPTS + 45)
    try:
        proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(script)}", check=False, timeout=timeout)
    except SshCommandTimeout as exc:
        raise_if_acpd_silent(connection, after=exc)
        raise
    if proc.returncode != 0:
        # diskd.useVolume goes through ACPd; diskd's own refusals leave syUT answering.
        raise_if_acpd_silent(connection)
    lines = (proc.stdout or "").strip().splitlines()
    result = VolumeMountResult(proc.returncode == 0, lines[-1].strip() if lines else "")
    # Any call diskd accepted added a claim, even if the volume never appeared.
    fields = dict(token.split("=", 1) for token in result.detail.split() if "=" in token)
    if "0" in fields.get("use_volume_rcs", "").split(","):
        claims.record(volume_root)
    return result


def verify_payload_home_conn(
    connection: SshConnection,
    payload_home: PayloadHome,
    *,
    wait_seconds: int,
    claims: VolumeClaims,
) -> PayloadVerificationResult:
    if not ensure_volume_root_mounted_conn(
        connection,
        payload_home.volume_root,
        wait_seconds=wait_seconds,
        claims=claims,
    ):
        return PayloadVerificationResult(False, f"volume {payload_home.volume_root} is not mounted")

    payload_dir = shlex.quote(payload_home.payload_dir)
    script = (
        "missing=; "
        "add_missing() { if [ -z \"$missing\" ]; then missing=\"$1\"; else missing=\"$missing; $1\"; fi; }; "
        f"[ -d {payload_dir} ] || add_missing 'missing payload directory'; "
        f"[ -x {payload_dir}/smbd ] || add_missing 'missing smbd'; "
        f"[ -x {payload_dir}/rsync ] || add_missing 'missing rsync'; "
        f"[ -r {payload_dir}/rsyncd.conf ] || add_missing 'missing rsyncd.conf'; "
        f"[ -d {payload_dir}/private ] || add_missing 'missing private directory'; "
        "if [ -z \"$missing\" ]; then echo ok; exit 0; fi; "
        "echo \"$missing\"; exit 1"
    )
    proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(script)}", check=False, timeout=30)
    detail = proc.stdout.strip() or "payload verification command failed"
    return PayloadVerificationResult(proc.returncode == 0, "ok" if proc.returncode == 0 else detail)


def mounted_mast_volumes_conn(
    connection: SshConnection,
    volumes: tuple[MaStVolume, ...],
    *,
    wait_seconds: int,
    claims: VolumeClaims,
) -> tuple[MaStVolume, ...]:
    """Those that are mounted, one diskd refused to hold included: only an
    install needs a volume that stays (VolumeMountResult)."""
    mounted: list[MaStVolume] = []
    for volume in volumes:
        if ensure_volume_root_mounted_conn(
            connection,
            volume.volume_root,
            wait_seconds=wait_seconds,
            claims=claims,
        ).present:
            mounted.append(volume)
    return tuple(mounted)


def volume_write_error_conn(connection: SshConnection, volume_root: str) -> str | None:
    """None when a folder can be made on the volume. Otherwise mkdir's error, which
    tells a read-only volume (Disk Repair's case) from a full one."""
    quoted_root = shlex.quote(volume_root)
    script = (
        f"test_dir={quoted_root}/.tcapsulesmb-write-test.$$; "
        'if error=$(mkdir "$test_dir" 2>&1); then '
        'rmdir "$test_dir" >/dev/null 2>&1 || true; '
        "exit 0; "
        'fi; echo "$error"; '
        "exit 1"
    )
    try:
        proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(script)}", check=False, timeout=30)
    except SshCommandTimeout as exc:
        raise StorageDeviceError(
            DISK_WRITE_TEST_UNRESPONSIVE_MESSAGE,
            code=ErrorCode.DISK_WRITE_TEST_UNRESPONSIVE,
        ) from exc
    return None if proc.returncode == 0 else (proc.stdout or "").strip()


@dataclass(frozen=True)
class VolumeSpace:
    """A mounted HFS volume's free space, and the space deleting the given
    files would free there."""

    available_bytes: int
    freed_bytes: int


VOLUME_SPACE_TIMEOUT_SECONDS = 30
_VOLUME_SPACE_DF = "df="
_VOLUME_SPACE_FILE = "file="


def read_volume_space_conn(
    connection: SshConnection, volume_root: str, paths: Sequence[str],
) -> VolumeSpace | str:
    """df's free space on `volume_root` and what deleting `paths` there would
    free, in one SSH call; a string naming why it could not be read otherwise.

    df is read only from the volume's own line: an unmounted root reads the
    RAM disk under it. MaSt's sizeFree is no substitute, since it reads a far
    smaller size while a volume is not mounted. df's data line has six fields
    on both kernels, free space fourth.

    Each regular file the paths name counts its size (`ls -ln`'s fifth
    field); a symlink adds nothing.

    Only a transport failure is a reading it cannot take; anything else is a
    bug, and propagates."""
    quoted = " ".join(shlex.quote(path) for path in paths)
    script = (
        f"echo {_VOLUME_SPACE_DF}\"$(/bin/df -k {shlex.quote(volume_root)} 2>/dev/null | /usr/bin/tail -n +2)\"; "
        f"for p in {quoted}; do "
        f"[ -f \"$p\" ] && [ ! -h \"$p\" ] && echo {_VOLUME_SPACE_FILE}\"$(/bin/ls -ln \"$p\")\"; "
        "done; true"
    )
    try:
        output = run_ssh(
            connection, f"/bin/sh -c {shlex.quote(script)}", check=False, timeout=VOLUME_SPACE_TIMEOUT_SECONDS,
        ).stdout or ""
    except TransportError as exc:
        return f"ssh:{type(exc).__name__}"
    lines = output.splitlines()
    df_fields = next((line[len(_VOLUME_SPACE_DF):].split() for line in lines if line.startswith(_VOLUME_SPACE_DF)), [])
    if len(df_fields) < 6 or df_fields[-1] != volume_root:
        return "not_mounted" if df_fields else "no_df"
    try:
        available = int(df_fields[3]) * 1024
        freed = sum(
            int(line[len(_VOLUME_SPACE_FILE):].split()[4]) for line in lines if line.startswith(_VOLUME_SPACE_FILE)
        )
    except (ValueError, IndexError):
        return "unparsed"
    return VolumeSpace(available_bytes=available, freed_bytes=freed)


PAYLOAD_COPIES_TIMEOUT_SECONDS = 60
# The Flash config's line for the volume Samba runs from (services.deploy,
# payload_record).
PAYLOAD_VOLUME_KEY = "TC_PAYLOAD_VOLUME"
# "usb" or "internal": the kind of disk that volume is on.
PAYLOAD_DISK_KEY = "TC_PAYLOAD_DISK"


@dataclass(frozen=True)
class PayloadCopies:
    """Which volume Samba runs from. Install names it in the Flash config. Its
    UUID can change without an erase (build/native/README.md, "Disks and HFS"),
    so while no listed volume has it the manager uses the files it finds on that
    kind of disk, if they are the ones Install wrote. An install from before
    that line names none, and its manager looks for a copy on every disk."""

    # The named volume's UUID; "" for none.
    volume_uuid: str = ""
    # The roots of the mounted volumes with a copy, of any release: looked for
    # only when no volume is named, or no listed one has the UUID; None when
    # nobody looked.
    copies: frozenset[str] | None = None
    # Whether each mounted volume can be written, by its root. None when the
    # device did not answer.
    writable: dict[str, bool] | None = None
    # Whether Install put the named volume's files on a USB disk; None when no
    # volume is named.
    on_usb: bool | None = None

    def holds(self, volume: MaStVolume) -> bool | None:
        """Whether Samba runs from this volume, mounted or not. Without a named
        one, whether it could: None when that was not looked at."""
        if self.volume_uuid:
            return volume.adisk_uuid == self.volume_uuid or volume.volume_root in (self.copies or ())
        if self.copies is None or volume.volume_root not in (self.writable or {}):
            return None
        return volume.volume_root in self.copies


_VOLUME_MOUNT = re.compile(r"^/dev/dk\d+ on (/Volumes/dk\d+) type \w+(?: \((.*)\))?$")


def read_payload_copies_conn(
    connection: SshConnection, listed: Sequence[MaStVolume], *, look: bool = True,
) -> PayloadCopies:
    """The volume the Flash config names, and the mount table. When none of the
    `listed` volumes has its UUID, also the copies on those of them that are
    mounted and on the kind of disk it names; when it names none, unless `look`
    is False, on every mounted one. Nothing else here reads a disk, and nothing
    mounts or claims one."""
    lines = [
        f"named=$(/usr/bin/sed -n 's/^{PAYLOAD_VOLUME_KEY}=//p' {FLASH_CONFIG_PATH} 2>/dev/null)",
        f"disk=$(/usr/bin/sed -n 's/^{PAYLOAD_DISK_KEY}=//p' {FLASH_CONFIG_PATH} 2>/dev/null)",
        'echo "named $named"',
        'echo "disk $disk"',
        "mounts=$(/sbin/mount) || exit 1",
        """echo "$mounts" | /usr/bin/sed 's/^/mount /'""",
        f'case "$named" in {"|".join(volume.adisk_uuid for volume in listed) or "-"}) exit 0 ;; esac',
        f'[ -n "$named" ] || disk={"any" if look else "none"}',
    ]
    for volume in listed:
        smbd = shlex.quote(f"{volume.volume_root}/{MANAGED_PAYLOAD_DIR_NAME}/smbd")
        kind = "internal" if volume.builtin else "usb"
        lines.append(f'case "$disk" in any|{kind}) case "$mounts" in *" on {volume.volume_root} type "*) '
                     f"[ ! -f {smbd} ] || echo {shlex.quote(f'copy {volume.volume_root}')} ;; esac ;; esac")
    proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(chr(10).join(lines))}", check=False,
                   timeout=PAYLOAD_COPIES_TIMEOUT_SECONDS)
    named = kind = ""
    copies: set[str] = set()
    writable: dict[str, bool] | None = None
    for line in (proc.stdout or "").splitlines():
        word, _, value = line.partition(" ")
        if word == "named":
            named = value.strip().strip("'\"")
        elif word == "disk":
            kind = value.strip().strip("'\"")
        elif word == "mount":
            writable = writable or {}
            if mount := _VOLUME_MOUNT.match(value):
                writable[mount[1]] = "read-only" not in (mount[2] or "").split(", ")
        elif word == "copy":
            copies.add(value)
    on_usb = {"usb": True, "internal": False}.get(kind) if named else None
    return PayloadCopies(named, frozenset(copies) if listed and (named or look) else None, writable, on_usb)


def payload_on_disk(connection: SshConnection, disks: tuple[MaStDiskSnapshot, ...], disk_device: str) -> bool:
    """Whether the disk `disk_device` holds, or may hold, the install the
    device runs: a volume of it does, or could not be looked at, or no other
    disk's volume does. Mounts and claims nothing. Wipe Internal Disk offers
    Install afterwards when this is so, and the failing-disk warning applies
    the manager's verdict, which is about the disk holding the files, only to
    such a disk."""
    volumes = mast_volumes(disks)
    if not volumes:
        return True
    try:
        copies = read_payload_copies_conn(connection, volumes)
    except TransportError:
        copies = PayloadCopies()
    here = [copies.holds(volume) for volume in volumes if volume.disk_device == disk_device]
    return any(state is not False for state in here) or not any(copies.holds(volume) for volume in volumes)


def ordered_payload_candidate_volumes(
    volumes: tuple[MaStVolume, ...],
) -> tuple[MaStVolume, ...]:
    return tuple(volume for volume in volumes if volume.builtin) + tuple(volume for volume in volumes if not volume.builtin)


def mast_volume_debug_summary(volume: MaStVolume) -> dict[str, object]:
    return {
        "disk": volume.disk_device,
        "part": volume.partition_device,
        "root": volume.volume_root,
        "name": volume.name,
        "format": volume.format,
        "builtin": volume.builtin,
        "uuid": volume.adisk_uuid,
    }


def mast_volumes_debug_summary(volumes: Sequence[MaStVolume]) -> list[dict[str, object]]:
    return [mast_volume_debug_summary(volume) for volume in volumes]


def payload_candidate_checks_debug_summary(checks: Sequence[PayloadCandidateCheck]) -> list[dict[str, object]]:
    summaries: list[dict[str, object]] = []
    for check in checks:
        summary = mast_volume_debug_summary(check.volume)
        summary["mounted"] = check.mounted
        summary["writable"] = check.writable
        if check.write_error:
            summary["write_error"] = check.write_error
        if check.mount.detail:
            summary["mount"] = check.mount.detail
        summaries.append(summary)
    return summaries


def select_payload_home_with_diagnostics_conn(
    connection: SshConnection,
    volumes: tuple[MaStVolume, ...],
    payload_dir_name: str,
    *,
    wait_seconds: int,
    claims: VolumeClaims,
) -> PayloadHomeSelection:
    checks: list[PayloadCandidateCheck] = []
    for volume in ordered_payload_candidate_volumes(volumes):
        mount = ensure_volume_root_mounted_conn(
            connection,
            volume.volume_root,
            wait_seconds=wait_seconds,
            claims=claims,
        )
        mounted = bool(mount)
        error = volume_write_error_conn(connection, volume.volume_root) if mounted else None
        writable = error is None if mounted else None
        checks.append(PayloadCandidateCheck(volume, mount, writable, error or ""))
        if mounted and writable:
            return PayloadHomeSelection(
                PayloadHome(
                    volume_root=volume.volume_root,
                    device_path=volume.device_path,
                    payload_dir_name=payload_dir_name,
                ),
                tuple(checks),
            )
    return PayloadHomeSelection(None, tuple(checks))
