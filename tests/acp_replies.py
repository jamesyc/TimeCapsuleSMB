"""What run_ssh returns for a program (timecapsulesmb.device.command), acp
above all, for tests that stand in for the device: patch
`timecapsulesmb.device.command.run_ssh`."""
from __future__ import annotations

import plistlib
import re
import subprocess

from timecapsulesmb.device import acp, command

UNKNOWN = "<<UNKNOWN FORMAT CONVERSION CODE %m>>"


def failed_get(key: str) -> str:
    return f"### get '{key}' failed: {UNKNOWN}\n"


def plist(value: object) -> str:
    """A structure as `acp -q` prints it."""
    return plistlib.dumps(value).decode() + "\n"


def program_ran(text: str, status: int = 0, *, ssh_noise: str = "") -> subprocess.CompletedProcess[str]:
    """What run_ssh returns for a program that printed `text` and exited with
    `status` (timecapsulesmb.device.command)."""
    return subprocess.CompletedProcess(
        ["ssh"], 0, f"{ssh_noise}{command._START}\n{text}\n{command._END} {status}\n", "")


acp_ran = program_ran


def ended_at_deadline(partly: str = "") -> subprocess.CompletedProcess[str]:
    """A program its watchdog ended, with sh's notice for it."""
    return program_ran(f'{partly}[1]   Terminated              /bin/sh -c "{{ fo...\n', 143)


def acp_key(script: str) -> str | None:
    """The property an acp read asks for, None for any other command."""
    found = re.search(rf"{re.escape(acp.DEVICE_ACP_PATH)} -q (\w+)", script)
    return found.group(1) if found else None


def device_acp(**printed: str):
    """run_ssh for a device whose acp prints this for each property, and a
    failed get for any other."""
    def run_ssh(_connection, command, **_kwargs):
        key = acp_key(command)
        assert key is not None, f"not an acp read: {command}"
        return acp_ran(printed.get(key, failed_get(key)))
    return run_ssh
