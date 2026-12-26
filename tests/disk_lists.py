"""MaSt lists as Apple's acp prints them, read the way the product reads them,
and a payload-home choice that says which volumes work."""
from __future__ import annotations

import uuid as uuids
from collections.abc import Collection

from tests.acp_replies import plist
from timecapsulesmb.device.acp import AcpReply, acp_reply
from timecapsulesmb.device.command import ProgramEnd
from timecapsulesmb.device.processes import PS_LISTING_END
from timecapsulesmb.device.storage import (
    MaStDiscoveryResult,
    MaStDiskSnapshot,
    MaStPartitionSnapshot,
    MaStReadResult,
    MaStVolume,
    PayloadCandidateCheck,
    PayloadHome,
    PayloadHomeSelection,
    VolumeMountResult,
    disks_from_mast,
    ordered_payload_candidate_volumes,
)

UUIDS = {
    "dk2": "f42bdb83-c265-5522-a087-25606a4d0abf",
    "dk5": "105b5aa0-ebe6-5928-84d0-9b3f959fe903",
    "dk6": "8f3e2f2a-94ad-5b56-9f4b-0d2f4b6e9a11",
}


def listed_disk(device: str, builtin: bool, part: str | None, name: str, *, fmt: str = "hfs", uuid: str | None = None,
                size: int = 1907729, **extra: object) -> dict[str, object]:
    """`part` None: the disk lists no partitions."""
    partitions = [] if part is None else [
        {"deviceName": part, "name": name, "format": fmt, "uuid": uuids.UUID(uuid or UUIDS[part]).bytes}]
    return {"deviceName": device, "name": "HDD", "size": size, "builtin": builtin, "partitions": partitions, **extra}


INTERNAL = listed_disk("wd0", True, "dk2", "Data")
INTERNAL_BLANK = listed_disk("wd0", True, None, "")
INTERNAL_FAILED = listed_disk("wd0", True, None, "", size=3950)
INTERNAL_WRONG_SIZE = listed_disk("wd0", True, None, "", size=1000)
INTERNAL_LOST = listed_disk("wd0", True, None, "", softDisconnected=True)
INTERNAL_SMART = listed_disk("wd0", True, "dk2", "Data", smartStatus="failing")
USB = listed_disk("sd1", False, "dk5", "Backups")
USB2 = listed_disk("sd2", False, "dk6", "Media")
USB_BLANK = listed_disk("sd1", False, None, "")


def netbsd6_internal_and_usb(smart_status: str = "verified") -> tuple[dict[str, object], ...]:
    """MaSt on the LAN NetBSD 6 unit, serials and UUIDs replaced. Its USB
    disk has neither `builtin` nor a SMART verdict."""
    return (
        {
            "blockSize": 512, "builtin": True, "deviceName": "wd0", "info": "Disk 1",
            "partitions": [{
                "deviceName": "dk2", "format": "hfs", "name": "AirPort Disk", "size": 1905681,
                "sizeFree": 513501, "sizeUsed": 1392180, "users": 1, "uuid": bytes([10] + [0] * 14 + [2]),
            }],
            "product": "SERIAL6", "revision": "PA45", "size": 1907729, "smartStatus": smart_status,
            "softDisconnected": False, "uuid": bytes([10] + [0] * 14 + [1]), "vendor": "PALP EDH DTS0200MD00 1",
        },
        {
            "blockSize": 512, "deviceName": "sd0", "info": "Disk 2",
            "partitions": [{
                "deviceName": "dk4", "format": "hfs", "name": "4TB", "size": 3815086,
                "sizeFree": 3741102, "sizeUsed": 73984, "users": 1, "uuid": bytes([11] + [0] * 14 + [2]),
            }],
            "product": "Elements 25A1", "revision": "1014", "size": 3815415,
            "softDisconnected": False, "uuid": bytes([11] + [0] * 14 + [1]), "vendor": "WD",
        },
    )


def mast_text(*disks: dict[str, object]) -> str:
    """What `acp -q MaSt` prints for these disks."""
    return plist(list(disks))


def read_text(text: str) -> MaStReadResult:
    """The read of an acp that printed `text`."""
    reply = acp_reply(ProgramEnd(text, 0))
    return MaStReadResult(disks_from_mast(reply.value), reply)


def read_of(*disks: dict[str, object]) -> MaStReadResult:
    return read_text(mast_text(*disks))


def found_text(text: str, *, attempts: int = 1) -> MaStDiscoveryResult:
    """The wait for the disks that ended with that read."""
    read = read_text(text)
    return MaStDiscoveryResult(read.disks, read.reply, attempts=attempts, unread=attempts if read.disks is None else 0)


def list_of(*disks: dict[str, object], attempts: int = 1) -> MaStDiscoveryResult:
    return found_text(mast_text(*disks), attempts=attempts)


def list_with(*volumes: MaStVolume) -> MaStDiscoveryResult:
    """A wait that found these volumes, each disk with only them on it."""
    by_disk: dict[str, list[MaStVolume]] = {}
    for volume in volumes:
        by_disk.setdefault(volume.disk_device, []).append(volume)
    disks = tuple(MaStDiskSnapshot(device, "HDD", 1907729, on_disk[0].builtin, tuple(
        MaStPartitionSnapshot(volume.partition_device, volume.name, volume.format, uuid=volume.adisk_uuid)
        for volume in on_disk)) for device, on_disk in by_disk.items())
    return MaStDiscoveryResult(disks, AcpReply(None, "no output", "", 0), attempts=1)


READ_ONLY = "mkdir: /Volumes/dk2/.x: Read-only file system"
NO_SPACE = "mkdir: /Volumes/dk2/.x: No space left on device"
OTHER_REFUSAL = "mkdir: /Volumes/dk2/.x: Input/output error"


def first_that_works(broken: Collection[str] = (), touched: list[str] | None = None):
    """select_payload_home_with_diagnostics_conn, for a device where the
    volumes in `broken` do not mount, or with a dict, refuse the test write
    with the error it names. `touched` gets those it tried."""
    errors = broken if isinstance(broken, dict) else {}

    def select(_connection, volumes, payload_dir_name, **_kwargs):
        checks = []
        for volume in ordered_payload_candidate_volumes(volumes):
            if touched is not None:
                touched.append(volume.partition_device)
            error = errors.get(volume.partition_device)
            works = volume.partition_device not in broken
            mounted = works or error is not None
            checks.append(PayloadCandidateCheck(
                volume, VolumeMountResult(mounted), works if mounted else None, error or ""))
            if works:
                return PayloadHomeSelection(
                    PayloadHome(volume.volume_root, volume.device_path, payload_dir_name), tuple(checks))
        return PayloadHomeSelection(None, tuple(checks))
    return select


def copies_output(named: str = "", *, mounted: Collection[str] = (), copies: Collection[str] = ()) -> str:
    """What the device answers read_payload_copies_conn: its Flash config names
    the volume with the UUID `named` ("" for an install that names none), and
    `copies` are the mounted volumes with a copy, looked for only then and when
    that volume is not listed."""
    lines = [f"named {named}", "mount /dev/md0a on / type ffs (local)"]
    lines += [f"mount /dev/{part} on /Volumes/{part} type hfs (local)" for part in mounted]
    lines += [f"copy /Volumes/{part}" for part in copies]
    return "\n".join(lines) + "\n"


def ps_listing(*rows: str) -> str:
    """PROCESS_SNAPSHOT_COMMAND's answer with ACPd, diskd and `rows`."""
    return "\n".join(["  PID PPID PGID STAT SL WCHAN TIME UCOMM", "  100 1 100 S 0 - 0:01.00 ACPd",
                      "  379 1 379 S 0 - 0:01.00 diskd", *rows, PS_LISTING_END]) + "\n"


IDLE_PS = ps_listing()
FORMATTING_PS = ps_listing("  501 379 379 D 2 biowait 0:03.00 newfs_hfs")
