from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
import plistlib
import re
import shlex
import time
import uuid
from typing import Literal

from timecapsulesmb.core.config import MANAGED_PAYLOAD_DIR_NAME
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device import acpd
from timecapsulesmb.device.disk_errors import disk_stall_code, disk_stall_facts, disk_stall_message
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.processes import disk_io_stalls
from timecapsulesmb.device.wipe import parse_payload_home_probe, payload_home_probe_command
from timecapsulesmb.integrations.acp import DEVICE_ACP_PATH
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection, run_ssh


MAST_DISCOVERY_ATTEMPTS = 10
MAST_DISCOVERY_DELAY_SECONDS = 3
# 60 s of reads while every disk shows no partitions (wait_for_mast_volumes_conn).
MAST_PARTITIONLESS_ATTEMPTS = 20
MAST_ACP_COMMAND = f"{DEVICE_ACP_PATH} MaSt"
MAST_PROBE_COMMAND = f"{DEVICE_ACP_PATH} -A MaSt"
MAST_PROBE_TIMEOUT_SECONDS = 30
MAST_PROBE_OUTPUT_DEBUG_LIMIT = 8192
DISKD_USE_VOLUME_GUARD_ATTEMPTS = 2
DRY_RUN_VOLUME_ROOT_PLACEHOLDER = "resolved from MaSt at deploy time"
DRY_RUN_DEVICE_PATH_PLACEHOLDER = "resolved from MaSt at deploy time"
UNINSTALL_DRY_RUN_VOLUME_ROOT_PLACEHOLDER = "resolved from MaSt at uninstall time"
# acp's text for any failed get; it blames ACPd only when syUT fails too.
MAST_GET_FAILED_TEXT = "### get 'MaSt' failed"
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


PAYLOAD_HOME_PROBE_TIMEOUT_SECONDS = 60


def payload_on_disk(connection: SshConnection, disks: tuple[MaStDiskSnapshot, ...], disk_device: str) -> bool:
    """Whether the disk `disk_device` holds, or may hold, the TimeCapsuleSMB
    files: a volume of it has them, is not mounted, or was not read, or no
    mounted volume elsewhere has them. `disks`: MaSt's, whose HFS volumes
    (those parse_mast_plist lists) are looked at. Reads only the volumes
    already mounted; nothing is mounted or claimed. Wipe Internal Disk
    offers Install afterwards when this is so, and the failing-disk warning
    applies the manager's verdict, which is about the disk holding the
    files, only to such a disk."""
    roots = {
        f"/Volumes/{partition.device}": disk.device
        for disk in disks for partition in disk.partitions
        if partition.device.startswith("dk") and partition.format == "hfs" and partition.uuid
    }
    if not roots:
        return True
    command = payload_home_probe_command(tuple(roots), MANAGED_PAYLOAD_DIR_NAME)
    try:
        proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(command)}", check=False,
                       timeout=PAYLOAD_HOME_PROBE_TIMEOUT_SECONDS)
        output = proc.stdout or ""
    except TransportError:
        output = ""
    states = parse_payload_home_probe(output)
    here = [states.get(root) for root, device in roots.items() if device == disk_device]
    elsewhere = [states.get(root) for root, device in roots.items() if device != disk_device]
    if any(state != "no" for state in here):
        return True
    return "yes" not in elsewhere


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


@dataclass(frozen=True)
class MaStDiscoveryResult:
    volumes: tuple[MaStVolume, ...]
    attempts: int
    raw_output: str = ""


@dataclass(frozen=True)
class MaStReadResult:
    volumes: tuple[MaStVolume, ...]
    raw_output: str
    # acp printed its failed-get text: ACPd, or MaSt itself, did not answer.
    get_failed: bool = False


@dataclass(frozen=True)
class MaStProbeDiagnostics:
    command: str
    returncode: int | None
    volumes: tuple[MaStVolume, ...]
    stdout: str
    stderr: str
    error: str | None = None


@dataclass(frozen=True)
class PayloadCandidateCheck:
    volume: MaStVolume
    mount: VolumeMountResult
    writable: bool | None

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


def _uuid_from_value(value: object) -> str:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, bytes):
        if len(value) == 16:
            return str(uuid.UUID(bytes=value))
        text = value.hex()
    else:
        text = str(value or "").strip()
    text = text.split("|", 1)[0].strip()
    leading_hex = re.match(r"^<?\s*([0-9A-Fa-f][0-9A-Fa-f\s-]*)", text)
    if leading_hex:
        text = leading_hex.group(1)
    text = text.replace("<", "").replace(">", "").replace(" ", "").replace("-", "")
    if len(text) != 32:
        return ""
    try:
        return str(uuid.UUID(hex=text))
    except ValueError:
        return ""


def _plist_root_items(root: object) -> list[dict[str, object]]:
    if isinstance(root, list):
        return [item for item in root if isinstance(item, dict)]
    if isinstance(root, dict):
        if isinstance(root.get("MaSt"), list):
            return [item for item in root["MaSt"] if isinstance(item, dict)]
        if isinstance(root.get("disks"), list):
            return [item for item in root["disks"] if isinstance(item, dict)]
        return [root]
    return []


def _strip_mast_assignment_prefix(text: str) -> str:
    return re.sub(r"^\s*MaSt\s*=\s*", "", text.strip(), count=1)


def _openstep_assignment_value(line: str, key: str) -> str | None:
    match = re.match(rf"^{re.escape(key)}\s*=\s*(.+?)\s*;?\s*,?$", line)
    if not match:
        return None
    value = match.group(1).strip()
    value = value.rstrip(",").rstrip(";").strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1].replace(r"\"", '"').replace(r"\\", "\\")
    return value


def _openstep_bool_assignment(line: str, key: str) -> bool | None:
    value = _openstep_assignment_value(line, key)
    if value is None:
        return None
    lowered = value.lower()
    if lowered in {"true", "yes", "1"}:
        return True
    if lowered in {"false", "no", "0"}:
        return False
    return None


def _openstep_object_open(line: str) -> bool:
    return line == "{"


def _openstep_object_close(line: str) -> bool:
    return re.fullmatch(r"\}\s*[;,]?", line) is not None


def _openstep_collection_close(line: str) -> bool:
    return re.fullmatch(r"[\)\]]\s*[;,]?", line) is not None


def _volumes_from_plist_root(root: object) -> tuple[MaStVolume, ...]:
    volumes: list[MaStVolume] = []
    for disk in _plist_root_items(root):
        disk_device = str(disk.get("deviceName") or "")
        builtin = bool(disk.get("builtin"))
        partitions = disk.get("partitions")
        if not isinstance(partitions, list):
            continue
        for partition in partitions:
            if not isinstance(partition, dict):
                continue
            partition_device = str(partition.get("deviceName") or "")
            fmt = str(partition.get("format") or "")
            name = str(partition.get("name") or partition_device or "")
            adisk_uuid = _uuid_from_value(partition.get("uuid"))
            if not partition_device.startswith("dk"):
                continue
            if fmt.lower() != "hfs":
                continue
            if not name or not adisk_uuid:
                continue
            volumes.append(
                MaStVolume(
                    disk_device=disk_device,
                    partition_device=partition_device,
                    volume_root=f"/Volumes/{partition_device}",
                    name=name,
                    adisk_uuid=adisk_uuid,
                    builtin=builtin,
                    format=fmt.lower(),
                )
            )
    return tuple(volumes)


def _whole_number(value: object) -> int | None:
    """A count or size MaSt gave as an integer (XML) or its digits (acp's text form)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    # isdigit() alone takes "²", which int() refuses.
    return int(value) if isinstance(value, str) and value.isascii() and value.isdigit() else None


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_bool(value: object) -> bool | None:
    """A boolean MaSt gave as itself (XML) or as `true`/`false` (acp's text form)."""
    if isinstance(value, bool):
        return value
    return {"true": True, "false": False}.get(value) if isinstance(value, str) else None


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
    partitions = disk.get("partitions")
    return MaStDiskSnapshot(
        device=str(disk.get("deviceName") or ""),
        name=str(disk.get("name") or disk.get("model") or ""),
        size=disk.get("size") or disk.get("capacity") or disk.get("totalSize"),
        builtin=bool(disk.get("builtin")),
        partitions=tuple(
            _partition_snapshot_from_mapping(partition)
            for partition in partitions
            if isinstance(partition, dict)
        )
        if isinstance(partitions, list)
        else (),
        label=_optional_text(disk.get("info")),
        smart_status=_optional_text(disk.get("smartStatus")),
        model=_optional_text(disk.get("vendor")),
        revision=_optional_text(disk.get("revision")),
        soft_disconnected=_optional_bool(disk.get("softDisconnected")),
        product=_optional_text(disk.get("product")),
        uuid=_uuid_from_value(disk.get("uuid")),
    )


def _disk_snapshots_from_plist_root(root: object) -> tuple[MaStDiskSnapshot, ...]:
    return tuple(_disk_snapshot_from_mapping(disk) for disk in _plist_root_items(root))


def _openstep_disks(content: str) -> list[dict[str, object]]:
    """Decode acp's text MaSt, one key per line, into the disk dictionaries
    the XML plist gives, so both forms go through the same converters.
    Objects are tracked by their braces: a disk or partition is whatever its
    braces enclose, whichever keys it has.

    Plain `acp MaSt` prints XML. `acp -A MaSt` prints Apple's own text form
    (PrintFUtils), an array opened with "[": every "{", "}", "[" and "]"
    alone on a line, entries as `key=value`, a data value as its hex, " |",
    the bytes as text (0x20-0x7e as themselves, anything else as "^") and
    "| (N bytes)", and a string value as its raw UTF-8 between quotes with
    nothing escaped, so a name may hold quotes, backslashes or line breaks.
    The OpenStep form (`key = "value";`, opened with "(") escapes quotes and
    backslashes."""
    text = _strip_mast_assignment_prefix(content)
    native = text.lstrip().startswith("[")
    lines = text.split("\n")
    disks: list[dict[str, object]] = []
    disk: dict[str, object] | None = None
    partitions: list[dict[str, object]] = []
    partition: dict[str, object] | None = None
    in_partitions = False
    index = 0
    while index < len(lines):
        raw_line = lines[index]
        index += 1
        line = raw_line.strip()
        if _openstep_object_open(line):
            if not in_partitions:
                disk = {}
                disks.append(disk)
            else:
                partition = {}
                partitions.append(partition)
            continue
        if re.match(r"^partitions\s*=", line):
            # The list opens on this line or the next; "( )" closes it here.
            in_partitions = not re.search(r"[\)\]]\s*[;,]?$", line)
            partitions = []
            if disk is not None:
                disk["partitions"] = partitions
            continue
        if _openstep_collection_close(line):
            in_partitions = False
            partition = None
            continue
        if _openstep_object_close(line):
            if in_partitions:
                partition = None
            else:
                disk = None
            continue
        key = re.match(r"^\s*([A-Za-z_]\w*)\s*=(.*)$", raw_line.removesuffix("\r"))
        target = partition if in_partitions else disk
        if key is None or target is None:
            continue
        name, rest = key.group(1), key.group(2)
        if native and rest.startswith('"'):
            # The value ends at the first line that ends with a quote, this
            # one or a later one when the name holds a line break.
            value = rest[1:]
            while not value.rstrip(" \t").endswith('"') and index < len(lines):
                value += "\n" + lines[index].removesuffix("\r")
                index += 1
            if value.rstrip(" \t").endswith('"'):
                target[name] = value.rstrip(" \t")[:-1]
            continue
        if name == "builtin":
            builtin = _openstep_bool_assignment(line, "builtin")
            if builtin is not None:
                target["builtin"] = builtin
            continue
        value = _openstep_assignment_value(line, name)
        if value is not None:
            target[name] = value
    return disks


def _mast_root(content: str | bytes) -> object:
    """MaSt as its XML plist root, or acp's text form decoded to the same
    list of disk dictionaries."""
    text: str | None = None
    if isinstance(content, bytes):
        data = content
    else:
        text = content.strip()
        xml_start = text.find("<?xml")
        if xml_start >= 0:
            text = text[xml_start:]
        else:
            text = _strip_mast_assignment_prefix(text)
        data = text.encode("utf-8", errors="replace")
    try:
        return plistlib.loads(data)
    except plistlib.InvalidFileException:
        if text is None:
            text = content.decode("utf-8", errors="replace")
        return _openstep_disks(text)


def parse_mast_plist(content: str | bytes) -> tuple[MaStVolume, ...]:
    return _volumes_from_plist_root(_mast_root(content))


def parse_mast_inventory(content: str | bytes) -> tuple[MaStDiskSnapshot, ...]:
    return _disk_snapshots_from_plist_root(_mast_root(content))


def parse_mast_xml_inventory(output: str) -> tuple[MaStDiskSnapshot, ...]:
    """`acp MaSt`'s XML output, strictly: a plist whose root is an array of
    disk dictionaries, each one's partitions (when listed) an array of
    dictionaries. Anything else raises ValueError (ExpatError for XML that
    does not parse), so a malformed read is never taken for a device without
    disks; an empty array is one."""
    start = output.find("<?xml")
    if start < 0:
        raise ValueError("acp printed no MaSt plist")
    root = plistlib.loads(output[start:].encode("utf-8"))
    if not isinstance(root, list) or not all(isinstance(disk, dict) for disk in root):
        raise ValueError("MaSt is not an array of disks")
    for disk in root:
        partitions = disk.get("partitions", [])
        if not isinstance(partitions, list) or not all(isinstance(partition, dict) for partition in partitions):
            raise ValueError(f"MaSt lists {disk.get('deviceName') or 'a disk'}'s partitions as something else")
    return tuple(_disk_snapshot_from_mapping(disk) for disk in root)


def raise_if_acpd_silent(connection: SshConnection, *, after: SshCommandTimeout | None = None) -> None:
    """After an acp call failed or hung: raise disk_not_responding when a
    process has waited minutes for the disk (processes.disk_io_stalls), which
    ACPd waits behind, whether or not it still answers syUT, or
    kernel_memory_low when every such process waits for kernel memory; else acpd_broken
    when ACPd itself does not answer syUT, or acpd_quit when it is not running
    at all (acpd.acpd_quit). `after` is the hang being explained: when SSH
    cannot run the syUT read either, that hang is re-raised, with the SSH
    error as its cause, and nothing more is read."""
    try:
        answers = acpd.acpd_answers(connection)
    except TransportError as exc:
        if after is None:
            raise
        raise after from exc
    listing = acpd.read_processes(connection)
    stalls = disk_io_stalls(listing)
    if stalls:
        raise StorageDeviceError(
            disk_stall_message(stalls), code=disk_stall_code(stalls, disk_check=False),
            detail=disk_stall_facts(stalls),
        )
    if answers:
        return
    gone = acpd.acpd_quit(connection, listing)
    if gone is not None:
        raise StorageDeviceError(
            f"{acpd.acpd_broken_message(gone.what, note=gone.note)} Its disks cannot be read.", code=ErrorCode.ACPD_QUIT,
        )
    raise StorageDeviceError(ACPD_DISKS_UNREADABLE_MESSAGE, code=ErrorCode.ACPD_BROKEN)


def read_mast_volumes_with_output_conn(
    connection: SshConnection, *, check_acpd: bool = True, timeout: int = 60, explain_failure: bool = True,
) -> MaStReadResult:
    """One MaSt read. A failed get is checked against ACPd unless the caller
    already checked it (`check_acpd`); a read that hangs is too, unless the
    caller only wants the answer if there is one (`explain_failure=False`):
    then the hang itself is raised, with no ACPd or process reads after it."""
    try:
        proc = run_ssh(connection, MAST_ACP_COMMAND, timeout=timeout)
    except SshCommandTimeout as exc:
        if explain_failure:
            raise_if_acpd_silent(connection, after=exc)
        raise
    get_failed = MAST_GET_FAILED_TEXT in proc.stdout
    if get_failed and check_acpd:
        raise_if_acpd_silent(connection)
    return MaStReadResult(parse_mast_plist(proc.stdout), proc.stdout, get_failed)


def read_mast_volumes_conn(connection: SshConnection) -> tuple[MaStVolume, ...]:
    return read_mast_volumes_with_output_conn(connection).volumes


def _mast_probe_output_debug_text(raw_output: str) -> str:
    if not raw_output:
        return "<empty>"
    if len(raw_output) <= MAST_PROBE_OUTPUT_DEBUG_LIMIT:
        return raw_output
    omitted = len(raw_output) - MAST_PROBE_OUTPUT_DEBUG_LIMIT
    return f"{raw_output[:MAST_PROBE_OUTPUT_DEBUG_LIMIT]}...<truncated {omitted} chars>"


def probe_mast_diagnostics_conn(connection: SshConnection) -> MaStProbeDiagnostics:
    proc = run_ssh(
        connection,
        MAST_PROBE_COMMAND,
        check=False,
        timeout=MAST_PROBE_TIMEOUT_SECONDS,
    )
    stdout = proc.stdout or ""
    stderr = getattr(proc, "stderr", "") or ""
    volumes: tuple[MaStVolume, ...] = ()
    error = None
    try:
        volumes = parse_mast_plist(stdout)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
    return MaStProbeDiagnostics(
        command=MAST_PROBE_COMMAND,
        returncode=getattr(proc, "returncode", None),
        volumes=volumes,
        stdout=stdout,
        stderr=stderr,
        error=error,
    )


def mast_probe_debug_summary(diagnostics: MaStProbeDiagnostics) -> dict[str, object]:
    summary: dict[str, object] = {
        "mast_probe_command": diagnostics.command,
        "mast_probe_returncode": diagnostics.returncode,
        "mast_probe_volume_count": len(diagnostics.volumes),
        "mast_probe_candidates": mast_volumes_debug_summary(diagnostics.volumes),
        "mast_probe_stdout_chars": len(diagnostics.stdout),
        "mast_probe_stdout": _mast_probe_output_debug_text(diagnostics.stdout),
        "mast_probe_stderr_chars": len(diagnostics.stderr),
        "mast_probe_stderr": _mast_probe_output_debug_text(diagnostics.stderr),
    }
    if diagnostics.error:
        summary["mast_probe_error"] = diagnostics.error
    return summary


def wait_for_mast_volumes_conn(
    connection: SshConnection,
    *,
    attempts: int = MAST_DISCOVERY_ATTEMPTS,
    delay_seconds: int = MAST_DISCOVERY_DELAY_SECONDS,
    partitionless_attempts: int = MAST_PARTITIONLESS_ATTEMPTS,
) -> MaStDiscoveryResult:
    """Read MaSt until it lists an HFS volume, or a disk with partitions.

    No disk at all is waited out for `attempts` reads. Disks that all show no
    partitions are waited out for `partitionless_attempts`: healthy disks show
    `partitions: []` for a while after they appear, and the internal disk that
    reports the wrong size sometimes recovers. Either way the last read is
    returned for the caller to explain."""
    attempts = max(attempts, 1)
    volumes: tuple[MaStVolume, ...] = ()
    raw_output = ""
    # One syUT check per wait: ACPd that answered it once is not asked again.
    acpd_checked = False
    attempt = 0
    while True:
        attempt += 1
        read_result = read_mast_volumes_with_output_conn(connection, check_acpd=not acpd_checked)
        acpd_checked = acpd_checked or read_result.get_failed
        volumes = read_result.volumes
        raw_output = read_result.raw_output
        if volumes:
            return MaStDiscoveryResult(volumes, attempt, raw_output)
        try:
            disks = parse_mast_inventory(raw_output)
        except Exception:
            disks = ()
        if any(disk.partitions for disk in disks):
            return MaStDiscoveryResult(volumes, attempt, raw_output)
        if attempt >= (max(partitionless_attempts, attempts) if disks else attempts):
            return MaStDiscoveryResult(volumes, attempt, raw_output)
        time.sleep(delay_seconds)


def _remote_mounted_test(volume_root: str) -> str:
    quoted_root = shlex.quote(volume_root)
    return (
        f"df_line=$(/bin/df -k {quoted_root} 2>/dev/null | /usr/bin/tail -n +2 || true); "
        f'case "$df_line" in *" {volume_root}") exit 0 ;; esac; exit 1'
    )


# acp prints `### RPC function "NAME" failed: CODE` on stderr; keep CODE.
ACP_RPC_ERROR_CODE_SED = r"""sed -n 's/.*failed: \(-*[0-9][0-9]*\).*/\1/p' | sed -n '$p'"""


DISKD_RPC_EXIT_PREFIX = "tcapsule-rpc-exit "
_RPC_STATUS = re.compile(r"<key>status</key>\s*<integer>\s*(-?\d+)\s*</integer>")
_RPC_FAILED = re.compile(r"### RPC function .* failed: (-?\d+)")


@dataclass(frozen=True)
class DiskdRpcReply:
    """One `acp rpc diskd.*` call. Two channels report failure: diskd's own
    handler answers in the reply plist's `status` (acp exits 0), while a call
    ACPd could not route (an RPC name that is not registered) makes acp print
    `### RPC function "NAME" failed: CODE` on stderr and exit 22."""

    exit_status: int | None
    status: int | None
    error_code: str | None

    @property
    def answered(self) -> bool:
        return self.exit_status == 0


def diskd_rpc_conn(connection: SshConnection, name: str, *arguments: str, timeout: int = 30) -> DiskdRpcReply:
    """Call a diskd RPC through ACPd. `arguments` are acp's `name:type:value`
    words, each passed as one shell word."""
    words = " ".join(shlex.quote(argument) for argument in (f"diskd.{name}", *arguments))
    script = (
        f"rpc_out=$({DEVICE_ACP_PATH} rpc {words} 2>&1); rpc_rc=$?; "
        f"""printf '%s\\n' "$rpc_out"; echo "{DISKD_RPC_EXIT_PREFIX}$rpc_rc\""""
    )
    proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(script)}", check=False, timeout=timeout)
    output = proc.stdout or ""
    exit_status = None
    for line in output.splitlines():
        if line.startswith(DISKD_RPC_EXIT_PREFIX):
            exit_status = _whole_number(line.removeprefix(DISKD_RPC_EXIT_PREFIX).strip())
    status = _RPC_STATUS.search(output)
    failed = _RPC_FAILED.findall(output)
    return DiskdRpcReply(
        exit_status=exit_status,
        status=int(status.group(1)) if status else None,
        error_code=failed[-1] if failed else None,
    )


def diskd_rpc_status_conn(connection: SshConnection) -> str:
    """"answered" when ACPd routes diskd.getVolumeCounts, else acp's error code.

    getVolumeCounts is the second diskd RPC name a colliding diskd deletes, so
    it is gone before diskd.useVolume (see boot.sh's diskd guard)."""
    reply = diskd_rpc_conn(connection, "getVolumeCounts")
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
    volume_root: str, _device_path: str, wait_seconds: int, *, held: bool = False,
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
    device_path: str,
    *,
    wait_seconds: int,
    claims: VolumeClaims,
) -> VolumeMountResult:
    script = render_ensure_volume_root_mounted_script(
        volume_root, device_path, wait_seconds, held=claims.holds(volume_root),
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
        payload_home.device_path,
        wait_seconds=wait_seconds,
        claims=claims,
    ):
        return PayloadVerificationResult(False, f"volume {payload_home.volume_root} is not mounted")

    payload_dir = shlex.quote(payload_home.payload_dir)
    script = (
        "missing=; "
        "add_missing() { if [ -z \"$missing\" ]; then missing=\"$1\"; else missing=\"$missing; $1\"; fi; }; "
        f"[ -d {payload_dir} ] || add_missing 'missing payload directory'; "
        f"[ -x {payload_dir}/smbd ] || [ -x {payload_dir}/sbin/smbd ] || add_missing 'missing smbd'; "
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
    mounted: list[MaStVolume] = []
    for volume in volumes:
        if ensure_volume_root_mounted_conn(
            connection,
            volume.volume_root,
            volume.device_path,
            wait_seconds=wait_seconds,
            claims=claims,
        ):
            mounted.append(volume)
    return tuple(mounted)


def volume_root_is_writable_conn(connection: SshConnection, volume_root: str) -> bool:
    quoted_root = shlex.quote(volume_root)
    script = (
        f"test_dir={quoted_root}/.tcapsulesmb-write-test.$$; "
        'if mkdir "$test_dir" >/dev/null 2>&1; then '
        'rmdir "$test_dir" >/dev/null 2>&1 || true; '
        "exit 0; "
        "fi; "
        "exit 1"
    )
    try:
        proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(script)}", check=False, timeout=30)
    except SshCommandTimeout as exc:
        raise StorageDeviceError(
            DISK_WRITE_TEST_UNRESPONSIVE_MESSAGE,
            code=ErrorCode.DISK_WRITE_TEST_UNRESPONSIVE,
        ) from exc
    return proc.returncode == 0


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
            volume.device_path,
            wait_seconds=wait_seconds,
            claims=claims,
        )
        mounted = bool(mount)
        writable = volume_root_is_writable_conn(connection, volume.volume_root) if mounted else None
        checks.append(PayloadCandidateCheck(volume, mount, writable))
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
