"""One program run on the device over SSH, and how it ended.

    on the device                             what the caller gets
    the program ended by itself               ProgramEnd: what it printed, and its exit status
    it was still running at its deadline      ProgramEnd, timed_out
    sh could not start it                     ProgramNotStarted, or SshCannotForkError when the
                                              device had no process or memory for it (NEVER_RAN)
    the session failed or was cut off         run_ssh's own error

The program runs in the foreground: NetBSD 6's sh gives 0 for every background
job it waits for, also for one that failed, was killed or was never found.

For one program whose end matters. A script of several commands goes through
run_ssh.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import shlex

from timecapsulesmb.transport.errors import SshCannotForkError, SshError, ends_cannot_fork
from timecapsulesmb.transport.ssh import SshConnection, failed_run_error, run_ssh

# What SSH gets beyond a deadline the device itself keeps: only a session that
# hangs, or a program that cannot be ended, reaches it.
SSH_MARGIN_SECONDS = 15
# ssh's own messages can come before the program's output.
_START = "tcapsule-program-start"
_END = "tcapsule-program-end"
_FRAMED = re.compile(rf"^{_START}\n(.*)\n{_END} (\d+)$", re.DOTALL | re.MULTILINE)
# sh's statuses for a program it may not run and for one that is not there. A
# program without memory gets 2, and sh's words for it (ends_cannot_fork).
_NOT_STARTED = (126, 127)
# sh's status for a program ended by a signal is this plus the signal.
SIGNAL_STATUS = 128
_TERMINATED = SIGNAL_STATUS + 15


class ProgramNotStarted(SshError):
    """sh on the device could not start the program."""


# A program that failed with one of these did nothing on the device.
NEVER_RAN = (ProgramNotStarted, SshCannotForkError)


@dataclass(frozen=True)
class ProgramEnd:
    # What the program printed, its errors included; then sh's notice, for one
    # that a signal ended.
    text: str
    status: int
    timed_out: bool = False


def run_program_conn(
    connection: SshConnection, *words: str, timeout: int, end_on_device: bool = True,
) -> ProgramEnd:
    """Run the program `words` and wait at most `timeout` seconds for it. The
    device ends it then, so that it does not pile up there. A program that
    changes something is left alone (`end_on_device=False`): ending it would
    lose its reply and stop nothing."""
    program = shlex.join(words)
    command = _with_watchdog(program, timeout) if end_on_device else program
    script = f"exec 2>&1; echo {_START}; {command}; status=$?; echo; echo {_END} $status"
    # What was printed before the refusal is told apart below.
    proc = run_ssh(
        connection, f"/bin/sh -c {shlex.quote(script)}", check=False, raise_no_answer=False, name=program,
        timeout=timeout + SSH_MARGIN_SECONDS if end_on_device else timeout,
    )
    output = proc.stdout or ""
    framed = _FRAMED.search(output)
    if framed is None:
        output = output.rpartition(f"{_START}\n")[2].strip()
        if proc.returncode:
            raise failed_run_error(proc.returncode, output)
        raise SshError(f"The device's reply to {program} was cut off: {output[-200:] or 'no output'}")
    text, status = framed.group(1), int(framed.group(2))
    if status and ends_cannot_fork(text):
        raise SshCannotForkError(text.strip())
    if status in _NOT_STARTED:
        raise ProgramNotStarted(text.strip() or f"{words[0]} could not be started")
    return ProgramEnd(text, status, timed_out=end_on_device and status == _TERMINATED)


def _with_watchdog(program: str, seconds: int) -> str:
    """`program`, ended after that long. The watchdog starts first, so a device
    without a process to spare never starts the program, and it ends the pid of
    the shell that the program replaces. It gets /dev/null, or it would hold the
    session open. When its sleep cannot run, it ends itself, not the program."""
    waits = " ".join(map(str, _waits(seconds)))
    watchdog = f"{{ for s in {waits}; do sleep $s && kill -0 $$ || exit; done; kill $$; }} </dev/null >/dev/null 2>&1 &"
    return f"/bin/sh -c {shlex.quote(f'{watchdog} exec {program}')}"


def _waits(seconds: int) -> list[int]:
    """The watchdog's sleeps: `seconds` in all, each twice the last. It looks
    after each whether the program is gone, so it stays about as long again as
    the program ran. One look a second would take a slow device a new process
    each time, and end the program late by all of them."""
    waits: list[int] = []
    while seconds > 0:
        waits.append(min(2 ** len(waits), seconds))
        seconds -= waits[-1]
    return waits
