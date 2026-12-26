from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import plistlib
import re
import shlex
import subprocess
import sys
from uuid import UUID

from timecapsulesmb.device.acp import DEVICE_ACP_PATH
from timecapsulesmb.device.storage import MaStVolume


class FakeDiskd:
    """A device for the real diskd.useVolume mount guard: patch it in as
    device.storage.run_ssh and it runs each guard script against a fake acp
    and df, counting the diskd.useVolume calls.

    acp answers the calls with `answers` in turn, (exit status, acp's error
    code or None), then with `default`; with no default, a call past the
    answers fails the test. An accepted call mounts every volume when
    `mounts`.

    One device-wide mounted flag stands for every volume: df reports any root
    it is asked about as mounted once one is, so it fits single-volume tests
    only. Commands must be `/bin/sh -c SCRIPT`, as the guard is run."""

    def __init__(self, tmp: Path, *, mounted: bool = False, answers=(), default=(0, None), mounts: bool = True):
        self._state = tmp / "diskd.json"
        self._state.write_text(json.dumps({
            "mounted": mounted, "calls": 0, "answers": [list(answer) for answer in answers],
            "default": None if default is None else list(default), "mounts": mounts, "unexpected": 0,
        }))
        self._tool = tmp / "diskd.py"
        self._tool.write_text(f"""
import json, sys
from pathlib import Path
state = Path({str(self._state)!r})
d = json.loads(state.read_text())
if sys.argv[1] == "acp":
    d["calls"] += 1
    if not d["answers"] and d["default"] is None:
        d["unexpected"] += 1
        state.write_text(json.dumps(d))
        sys.exit(1)
    rc, error = d["answers"].pop(0) if d["answers"] else d["default"]
    print("<plist>status</plist>")
    if error is not None:
        print(f'### RPC function "diskd.useVolume" failed: {{error}}', file=sys.stderr)
    if rc == 0 and d["mounts"]:
        d["mounted"] = True
    state.write_text(json.dumps(d))
    sys.exit(rc)
print("Filesystem 1K-blocks Used Avail Capacity Mounted on")
if d["mounted"]:
    print(f"/dev/dk2 100 1 99 1% {{sys.argv[-1]}}")
""")

    def _read(self) -> dict:
        return json.loads(self._state.read_text())

    @property
    def calls(self) -> int:
        return self._read()["calls"]

    def unmount(self) -> None:
        d = self._read()
        d["mounted"] = False
        self._state.write_text(json.dumps(d))

    def run_ssh(self, _connection, command: str, **_kwargs) -> subprocess.CompletedProcess:
        fake = lambda name: f"{sys.executable} {self._tool} {name}"
        script = shlex.split(command)[2]
        script = re.sub(r"mkdir -p [^;]+;", ":;", script, count=1)
        script = script.replace(f"{DEVICE_ACP_PATH} rpc diskd.useVolume", fake("acp"))
        script = script.replace("/bin/df -k", fake("df"))
        script = script.replace("/usr/bin/tail -n +2", "sed 1d")
        script = script.replace("sleep 1", ":")
        result = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)
        if self._read()["unexpected"]:
            raise AssertionError(f"diskd.useVolume called more often than answered ({self.calls} calls)")
        return result


@dataclass(frozen=True)
class MaStFixture:
    name: str
    raw: str
    expected: tuple[MaStVolume, ...]


INTERNAL_DATA = MaStVolume(
    "wd0",
    "dk2",
    "/Volumes/dk2",
    "Data",
    "f42bdb83-c265-5522-a087-25606a4d0abf",
    True,
    "hfs",
)
EXTERNAL_UNTITLED = MaStVolume(
    "sd0",
    "dk3",
    "/Volumes/dk3",
    "Untitled",
    "51f93e6f-dc69-524d-986d-cee4d7cb3573",
    False,
    "hfs",
)
EXTERNAL_DATA = MaStVolume(
    "sd0",
    "dk3",
    "/Volumes/dk3",
    "Data",
    "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    False,
    "hfs",
)
EXTERNAL_BACKUP = MaStVolume(
    "sd0",
    "dk5",
    "/Volumes/dk5",
    "USB Backup",
    "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    False,
    "hfs",
)
INTERNAL_ARCHIVE = MaStVolume(
    "wd0",
    "dk4",
    "/Volumes/dk4",
    "Archive",
    "11111111-2222-3333-4444-555555555555",
    True,
    "hfs",
)
INTERNAL_ADVERSARIAL = MaStVolume(
    "wd0",
    "dk2",
    "/Volumes/dk2",
    "builtin=true Data=Backup",
    "01234567-89ab-cdef-0123-456789abcdef",
    True,
    "hfs",
)
EXTERNAL_ADVERSARIAL = MaStVolume(
    "sd0",
    "dk3",
    "/Volumes/dk3",
    "uuid = fake",
    "fedcba98-7654-3210-fedc-ba9876543210",
    False,
    "hfs",
)


def mast_xml(*disks: dict[str, object]) -> str:
    """`acp -q MaSt`, with the keys in the order given: Apple's order is a
    CFDictionary's, so a disk's own keys can follow its partitions."""
    return plistlib.dumps(list(disks), sort_keys=False).decode() + "\n"


def partition(device: str, name: str, uuid: str, fmt: str = "hfs", **extra: object) -> dict[str, object]:
    return {"deviceName": device, "name": name, "format": fmt, "uuid": UUID(uuid).bytes, **extra}


NO_UUID = "00000000-0000-0000-0000-000000000000"
DATA = partition("dk2", "Data", INTERNAL_DATA.adisk_uuid)
APCONFIG = partition("dk1", "APconfig", NO_UUID, "msdos")

# Read by the Python and the C reader alike.
MAST_FIXTURES: tuple[MaStFixture, ...] = (
    MaStFixture(
        "internal_and_external",
        mast_xml({"deviceName": "wd0", "builtin": True, "partitions": [DATA, APCONFIG]},
                 {"deviceName": "sd0", "builtin": False, "partitions": [
                     partition("dk3", "Untitled", EXTERNAL_UNTITLED.adisk_uuid, "HFS")]}),
        (INTERNAL_DATA, EXTERNAL_UNTITLED)),
    MaStFixture(
        # A USB disk has no builtin key at all on the devices.
        "disk_keys_after_its_partitions",
        mast_xml({"builtin": True, "partitions": [DATA], "deviceName": "wd0"},
                 {"partitions": [partition("dk3", "Untitled", EXTERNAL_UNTITLED.adisk_uuid)], "deviceName": "sd0"}),
        (INTERNAL_DATA, EXTERNAL_UNTITLED)),
    MaStFixture(
        "the_same_name_on_two_disks",
        mast_xml({"deviceName": "wd0", "builtin": True, "partitions": [DATA]},
                 {"deviceName": "sd0", "builtin": False, "partitions": [
                     partition("dk3", "Data", EXTERNAL_DATA.adisk_uuid)]}),
        (INTERNAL_DATA, EXTERNAL_DATA)),
    MaStFixture(
        "external_only",
        mast_xml({"deviceName": "sd0", "builtin": False, "partitions": [
            partition("dk5", "USB Backup", EXTERNAL_BACKUP.adisk_uuid)]}),
        (EXTERNAL_BACKUP,)),
    MaStFixture(
        "internal_only",
        mast_xml({"deviceName": "wd0", "builtin": True, "partitions": [DATA]}),
        (INTERNAL_DATA,)),
    MaStFixture(
        "names_and_keys_that_look_like_others",
        mast_xml({"deviceName": "wd0", "builtin": True, "notbuiltin": False, "partitions": [
                     partition("dk2", INTERNAL_ADVERSARIAL.name, INTERNAL_ADVERSARIAL.adisk_uuid,
                               some_name="Not the real name", format_hint="msdos", uuid_hint=bytes(16))]},
                 {"deviceName": "sd0", "builtin": False, "some_builtin": True, "partitions": [
                     partition("dk3", EXTERNAL_ADVERSARIAL.name, EXTERNAL_ADVERSARIAL.adisk_uuid)]}),
        (INTERNAL_ADVERSARIAL, EXTERNAL_ADVERSARIAL)),
    MaStFixture(
        "partitions_samba_cannot_use",
        mast_xml({"deviceName": "wd0", "builtin": True, "partitions": [
            {"deviceName": "dk2", "name": "Missing UUID", "format": "hfs"}, APCONFIG,
            partition("rd0", "Not a dk partition", "99999999-9999-9999-9999-999999999999"),
            # Only sixteen bytes of data are a UUID, not the same in text.
            *({"deviceName": f"dk{index}", "name": f"Bad UUID {index}", "format": "hfs", "uuid": uuid}
              for index, uuid in enumerate((b"", bytes(range(15)), bytes(range(17)), INTERNAL_ARCHIVE.adisk_uuid,
                                            "ABEiM0RVZneImaq7zN3u/w=="), start=5)),
            partition("dk4", "Archive", INTERNAL_ARCHIVE.adisk_uuid)]}),
        (INTERNAL_ARCHIVE,)),
    MaStFixture(
        "no_hfs_volume",
        mast_xml({"deviceName": "sd0", "builtin": False, "partitions": [APCONFIG]}),
        ()),
)
