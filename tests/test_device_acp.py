"""The device's own acp (timecapsulesmb.device.acp): what each thing it can
print, and each way it can end, says of the property. How the program itself
is run and ended is tests/test_device_command.py's."""
from __future__ import annotations

from unittest import mock

import pytest

from tests.acp_replies import acp_ran, ended_at_deadline, failed_get, plist
from timecapsulesmb.device import acp
from timecapsulesmb.device.acp import AcpNoAnswer, read_acp_conn, run_acp_conn
from timecapsulesmb.device.command import SSH_MARGIN_SECONDS, ProgramNotStarted
from timecapsulesmb.transport.errors import SshCannotForkError, SshCommandTimeout
from timecapsulesmb.transport.ssh import SshConnection

CONNECTION = SshConnection("root@10.0.0.2", "pw", "")
DISKS = [{"deviceName": "wd0", "builtin": True}]
CRASHED = "[1]   Segmentation fault      /bin/sh -c \"{ fo...\n"


def read(*outputs, key="syXX"):
    with mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=outputs) as run_ssh:
        reply = read_acp_conn(CONNECTION, key)
    run_ssh.assert_called_once_with(
        CONNECTION, mock.ANY, check=False, raise_no_answer=False, name=f"/usr/bin/acp -q {key}",
        timeout=acp.ACP_TIMEOUT_SECONDS + SSH_MARGIN_SECONDS)
    return reply


@pytest.mark.parametrize("printed,value", [
    ("0x00015A4B\n", "0x00015A4B"),
    # The spaces are part of a device's name.
    (" James’s Time Capsule \n", " James’s Time Capsule "),
    ("   \n", "   "),
    ("Capsule\u2028Office\n", "Capsule\u2028Office"),
    ("no line break", "no line break"),
    ("first\nsecond\n", "first"),
    (plist(DISKS), DISKS),
    (plist({"printers": []}), {"printers": []}),
    (plist([]), []),
    # A library's warning on stderr, in front of a good list.
    (f"acp: warning\n{plist(DISKS)}", DISKS),
])
def test_what_acp_printed_is_the_value(printed, value):
    reply = read(acp_ran(printed))
    assert (reply.value, reply.failure, reply.text, reply.status) == (value, "", printed, 0)


@pytest.mark.parametrize("printed,status,failure", [
    # An unset property: NetBSD 4's, then NetBSD 6's.
    ("\n", 0, "no output"),
    (failed_get("syDN"), 0, failed_get("syDN").strip()),
    ("### ERROR: -6727\n", 0, "### ERROR: -6727"),
    ("### " + "x" * 300, 0, "### " + "x" * 196),
    ("", 0, "no output"),
    # What it printed before it failed is no answer.
    ("0x1\n", 1, "acp exited with status 1: 0x1"),
    (plist(DISKS), 1, "acp exited with status 1: </plist>"),
    ("", 2, "acp exited with status 2: no output"),
    (CRASHED, 139, "acp was ended by signal 11"),
    (f"0x1\n{CRASHED}", 139, "acp was ended by signal 11"),
    # Cut off, and with a value plistlib's converters refuse.
    ("<?xml version=\"1.0\"?>\n<plist>\n  <array>\n", 0, "acp's plist cannot be read: no element found: line 3, column 9"),
    ("<?xml version=\"1.0\"?>\n<plist><integer>x</integer></plist>\n", 0,
     "acp's plist cannot be read: invalid literal for int() with base 10: 'x'"),
])
def test_the_failure_says_why_there_is_no_value(printed, status, failure):
    reply = read(acp_ran(printed, status))
    assert (reply.value, reply.failure, reply.status) == (None, failure, status)


@pytest.mark.parametrize("partly", ["", "0x1\n", plist(DISKS)[:80]])
def test_an_acp_still_waiting_at_the_deadline_is_no_answer(partly):
    with pytest.raises(AcpNoAnswer, match="acp -q MaSt got no answer .* within 30 seconds"):
        read(ended_at_deadline(partly), key="MaSt")
    # Every handler of a command that timed out covers a hung acp.
    assert issubclass(AcpNoAnswer, SshCommandTimeout)


@pytest.mark.parametrize("printed,status,error", [
    ("exec: /usr/bin/acp: not found\n", 127, ProgramNotStarted),
    ("exec: /usr/bin/acp: permission denied\n", 126, ProgramNotStarted),
    ("sh: /bin/sh: not enough memory\n", 2, SshCannotForkError),
])
def test_sh_s_words_for_an_acp_it_could_not_start_are_never_a_value(printed, status, error):
    with pytest.raises(error):
        read(acp_ran(printed, status), key="syNm")


@pytest.mark.parametrize("printed,status", [("", 0), ("### remove property error: -10\n", 22), ("", 143)])
def test_a_request_gives_its_exit_status_with_or_without_output(printed, status):
    # Nothing on the device ends one, so none of them is a deadline.
    with mock.patch("timecapsulesmb.device.command.run_ssh", return_value=acp_ran(printed, status)) as run_ssh:
        reply = run_acp_conn(CONNECTION, "remove", "dbug", timeout=50)
    assert (reply.text, reply.status) == (printed, status)
    run_ssh.assert_called_once_with(CONNECTION, mock.ANY, check=False, raise_no_answer=False, name="/usr/bin/acp remove dbug", timeout=50)
