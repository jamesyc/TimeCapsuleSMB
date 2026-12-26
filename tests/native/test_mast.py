"""Apple MaSt observations drive topology; errors must not mean no disks."""
import plistlib
import re
import subprocess

import pytest

from tests.native.build import ROOT, compile_modules
from tests.storage_fixtures import MAST_FIXTURES
from timecapsulesmb.device.storage import disks_from_mast, mast_volumes


@pytest.fixture(scope="module")
def parser(tmp_path_factory):
    binary = tmp_path_factory.mktemp("mast-native") / "mast"
    compile_modules(binary, ("native/storage/mast.c",),
                    flags=("-I", str(ROOT / "build/native")),
                    extra_sources=(ROOT / "tests/native/unit/test_mast.c",))
    return binary


def run(parser, text, *args):
    return subprocess.run([str(parser), *args], input=text.encode() if isinstance(text, str) else text,
                          capture_output=True, timeout=5)


@pytest.mark.parametrize("fixture", MAST_FIXTURES, ids=lambda f: f.name)
def test_same_inventory_as_recorded_apple_and_legacy_shell_fixtures(parser, fixture):
    result = run(parser, fixture.raw, "topology")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.decode().splitlines()
    assert int(lines[0]) == len(fixture.expected)
    actual = []
    for line in lines[1:]:
        disk, part, uuid, builtin, users, name = line.split()
        actual.append((disk, part, uuid, builtin == "1", bytes.fromhex(name).decode()))
    assert actual == [(v.disk_device, v.partition_device, v.adisk_uuid, v.builtin, v.name)
                      for v in fixture.expected]


@pytest.mark.parametrize("text", ["<plist><array/></plist>", plistlib.dumps([]), b"\n" + plistlib.dumps([]) + b"\n\n"])
def test_authoritative_empty_inventory(parser, text):
    result = run(parser, text)
    assert result.returncode == 0 and result.stdout == b"0\n"


@pytest.mark.parametrize("text", ["", "garbage", "### get 'MaSt' failed: x", "<plist><dict/></plist>",
                                 "<plist><array><dict></array></plist>", "<plist><string>x</string></plist>",
                                 "<plist><array/>", "<plist><array/></plist>garbage", "<plist><array/></plist>\0garbage",
                                 # Only the XML `acp -q` prints is a list.
                                 "[]", "MaSt = ();", b"MaSt=" + plistlib.dumps([])])
def test_failed_or_truncated_observation_is_not_an_empty_inventory(parser, text):
    assert run(parser, text).returncode == 2


def volume(**kwargs):
    return {"deviceName": "dk3", "format": "hfs", "name": "Data", "users": 0,
            "uuid": bytes.fromhex("0123456789abcdef0123456789abcdef"), **kwargs}


def test_binary_uuid_entities_unicode_and_users(parser):
    raw = plistlib.dumps([{"deviceName": "sd1", "builtin": False,
                          "partitions": [volume(name='A&B <"é中">')]}])
    result = run(parser, raw)
    assert result.returncode == 0
    assert result.stdout.splitlines()[1].split()[4] == b"0"
    assert bytes.fromhex(result.stdout.splitlines()[1].split()[5].decode()).decode() == 'A&B <"é中">'


def test_a_volume_without_a_name_counts_as_one(parser):
    # Its share is named after its device (tc_shares_build). Install and
    # Checkup, which read the same list, see it too.
    disks = [{"deviceName": "sd1", "builtin": True, "partitions": [volume(name="")]}]
    result = run(parser, plistlib.dumps(disks))
    assert result.returncode == 0
    assert b" dk3 " in result.stdout.splitlines()[1]
    assert [v.name for v in mast_volumes(disks_from_mast(disks))] == ["dk3"]


def test_overflow_duplicate_devices_and_unsafe_names_reject_whole_observation(parser):
    for parts in [[volume(deviceName=f"dk{i}") for i in range(17)],
                  [volume(), volume()], [volume(name="x" * 600)]]:
        result = run(parser, plistlib.dumps([{"deviceName": "sd1", "partitions": parts}]))
        assert result.returncode == 2


def empty_elements_mast():
    """Every kind of empty element the reader handles, as Apple writes them."""
    text = plistlib.dumps([
        {"deviceName": "sd1", "builtin": True, "info": "", "annotation": b"",
         "partitions": [volume(tags=[], options={})]},
        {"deviceName": "sd2", "builtin": False, "partitions": [volume(deviceName="dk5", name="Other")]},
    ]).decode()
    text = re.sub(r"<data>\s*</data>", "<data/>", text.replace("<string></string>", "<string/>"))
    assert all(f"<{tag}/>" in text for tag in ("string", "data", "array", "dict", "true", "false"))
    return text


def test_empty_elements_are_read(parser):
    result = run(parser, empty_elements_mast())
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == b"2"
    assert [line.split()[3] for line in lines[1:]] == [b"1", b"0"]


@pytest.mark.parametrize("broken", ["<true /", "<true/ >", "<truex/>", "<true >", "<tru/>", "<true / >"])
def test_malformed_empty_elements_reject_whole_observation(parser, broken):
    text = empty_elements_mast().replace("<true/>", broken, 1)
    assert broken in text
    assert run(parser, text).returncode == 2


@pytest.mark.parametrize("cut", ["<true", "<true ", "<true /", "<array ", "<dict \t"])
def test_empty_element_truncated_at_end_of_input_is_rejected(parser, cut):
    compact = empty_elements_mast()
    tag = cut.split()[0].rstrip("/")
    text = compact[:compact.index(tag + "/>")] + cut
    assert run(parser, text).returncode == 2
