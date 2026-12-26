"""Apple's own acp (/usr/bin/acp) on the device, run over SSH: the one place
that builds an acp command and reads what it printed.

    what happens on the device                    what the caller gets
    acp prints a value                            AcpReply.value: its first line, or its plist decoded
    acp prints an empty line or a "### " error    value None: ACPd answered, without a value
    acp prints a plist that does not parse        value None
    acp fails, crashes or prints nothing          value None
    acp is still waiting at the deadline          AcpNoAnswer
    acp never ran, or the connection failed       device.command's errors

AcpReply.failure says why there is no value. acp exits 0 for a failed get, so
its text tells one from a value. An unset property is a failed get on NetBSD 6
and an empty line on NetBSD 4. `acp -q` prints a property that holds a structure
(MaSt, prni) as an XML plist, and any other as one line. acp's text form of a
structure (-A) is not read: it prints names unescaped, so a volume name can pass
for another key.

Not here: the network protocol (integrations/acp.py), and the script that
claims a volume and waits for its mount in one session (device/storage.py).
"""
from __future__ import annotations

from dataclasses import dataclass
import plistlib
import re

from timecapsulesmb.device.command import SIGNAL_STATUS, ProgramEnd, run_program_conn
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection

# Apple's on-device ACP client: a hard link to /sbin/ACPd in every NetBSD 4 and
# NetBSD 6 firmware. No firmware ships /usr/sbin/acp.
DEVICE_ACP_PATH = "/usr/bin/acp"
ACP_TIMEOUT_SECONDS = 30


class AcpNoAnswer(SshCommandTimeout):
    """acp was still waiting for ACPd at the read's deadline."""


@dataclass(frozen=True)
class AcpReply:
    value: object | None
    # Why there is no value, as one short line; "" beside one.
    failure: str
    # What acp printed, its errors included.
    text: str
    # acp's exit status. A failed rpc or remove exits 22; a failed get 0.
    status: int


def ask_acp_conn(connection: SshConnection, *words: str, timeout: int = ACP_TIMEOUT_SECONDS) -> AcpReply:
    """`acp WORDS`, for a question that changes nothing, ended on the device
    after `timeout` seconds: an acp that ACPd leaves waiting does not pile up
    there, and is no sign of a slow connection."""
    end = run_program_conn(connection, DEVICE_ACP_PATH, *words, timeout=timeout)
    if end.timed_out:
        raise AcpNoAnswer(
            f"acp {' '.join(words)} got no answer from the device's AirPort service within {timeout} seconds")
    return acp_reply(end)


def read_acp_conn(connection: SshConnection, key: str, *, timeout: int = ACP_TIMEOUT_SECONDS) -> AcpReply:
    """`acp -q KEY`."""
    return ask_acp_conn(connection, "-q", key, timeout=timeout)


def run_acp_conn(connection: SshConnection, *words: str, timeout: int = ACP_TIMEOUT_SECONDS) -> AcpReply:
    """`acp WORDS`, for a request that changes something."""
    return acp_reply(run_program_conn(connection, DEVICE_ACP_PATH, *words, timeout=timeout, end_on_device=False))


def acp_reply(end: ProgramEnd) -> AcpReply:
    value, failure = _value(end)
    return AcpReply(value, failure, end.text, end.status)


def _value(end: ProgramEnd) -> tuple[object | None, str]:
    if end.status > SIGNAL_STATUS:
        return None, f"acp was ended by signal {end.status - SIGNAL_STATUS}"
    lines = [line.strip() for line in end.text.splitlines() if line.strip()]
    printed = lines[-1][:200] if lines else "no output"
    if end.status:
        return None, f"acp exited with status {end.status}: {printed}"
    # Its libraries can warn on stderr before it prints the plist.
    plist = re.search(r"^<\?xml.*", end.text, re.DOTALL | re.MULTILINE)
    if plist:
        try:
            return plistlib.loads(plist.group().strip().encode("utf-8")), ""
        except Exception as exc:  # plistlib raises whatever its converters do.
            return None, f"acp's plist cannot be read: {exc or type(exc).__name__}"[:200]
    # The line as it is: a device's name can end in spaces, or be only spaces.
    line = end.text.split("\n", 1)[0]
    return (None, printed) if not line or line.startswith("### ") else (line, "")
