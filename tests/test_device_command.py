"""One program on the device (timecapsulesmb.device.command): the command runs
in a local sh with a fake program, and how it ends becomes the result."""
from __future__ import annotations

import os
import shlex
import signal
import subprocess
import time
from pathlib import Path
from unittest import mock

import pytest

from tests.acp_replies import ended_at_deadline, program_ran
from tests.executables import write_executable
from tests.test_ps_rows import SHELLS
from timecapsulesmb.device import command
from timecapsulesmb.device.command import NEVER_RAN, ProgramEnd, ProgramNotStarted, run_program_conn
from timecapsulesmb.transport.errors import (
    SshCannotForkError,
    SshCommandTimeout,
    SshConnectionLostError,
    SshError,
    ends_cannot_fork,
)
from timecapsulesmb.transport.ssh import SshConnection

CONNECTION = SshConnection("root@10.0.0.2", "pw", "")


class LocalDevice:
    """Runs each command in `shell`, its /bin/sh too, with NetBSD 6's `wait`:
    0 for every background job, however it ended. `program` is a script at a
    path with a space in it."""

    def __init__(self, tmp_path: Path, shell: str) -> None:
        self.shell, self.program = str(tmp_path / "sh"), str(tmp_path / "the program")
        self.install(f"""exec {shell} -c 'wait() {{ command wait "$@"; return 0; }}\n'"$2\"""", self.shell)
        self.path = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
        self.calls: list[dict] = []
        self.group: int | None = None

    def install(self, fake: str, path: str | None = None) -> None:
        write_executable(Path(path or self.program), f"#!/bin/sh\n{fake}\n")

    def run_ssh(self, _connection, remote, *, check=True, **kwargs):
        assert check is False
        self.calls.append(kwargs)
        proc = subprocess.Popen(
            ["/bin/sh", "-c", remote.replace("/bin/sh -c", f"{self.shell} -c")], start_new_session=True,
            env={**os.environ, "PATH": self.path},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.group = proc.pid
        output, _ = proc.communicate(timeout=60)
        return subprocess.CompletedProcess(["ssh"], proc.returncode, output, "")

    def nothing_left(self, within: float) -> bool:
        """Whether every process of the last command ends within that time."""
        end = time.monotonic() + within
        while time.monotonic() < end:
            try:
                os.killpg(self.group, 0)
            except ProcessLookupError:
                return True
            except PermissionError:  # macOS, for a group with only a zombie left
                pass
            time.sleep(0.05)
        os.killpg(self.group, signal.SIGKILL)
        return False


@pytest.fixture(params=SHELLS)
def device(tmp_path, request):
    local = LocalDevice(tmp_path, request.param)
    with mock.patch.object(command, "run_ssh", local.run_ssh):
        yield local


both_ways = pytest.mark.parametrize("end_on_device", [True, False])


@both_ways
@pytest.mark.parametrize("printed", ["", "\n", "value\n", "no line break", "first\n\nlast\n\n", "James’s “disk”\n"])
@pytest.mark.parametrize("status", [0, 3])
def test_a_program_that_ends_gives_its_output_and_its_own_status(device, end_on_device, printed, status):
    device.install(f"printf %s {shlex.quote(printed)}\nexit {status}")

    end = run_program_conn(CONNECTION, device.program, timeout=30, end_on_device=end_on_device)

    assert end == ProgramEnd(printed, status)


@both_ways
def test_errors_are_kept_in_order_with_the_rest(device, end_on_device):
    device.install("echo one; echo two >&2; echo three")
    assert run_program_conn(CONNECTION, device.program, timeout=30, end_on_device=end_on_device).text == "one\ntwo\nthree\n"


@both_ways
def test_the_words_reach_the_program_unchanged(device, end_on_device):
    words = ("rpc", "name:s:James’s $HOME \"disk\"", "it's", "", "a;b & c")
    device.install("for word; do echo \"[$word]\"; done")

    end = run_program_conn(CONNECTION, device.program, *words, timeout=30, end_on_device=end_on_device)

    assert end.text == "".join(f"[{word}]\n" for word in words)


def test_a_program_still_running_at_its_deadline_is_ended_on_the_device(device):
    device.install("exec sleep 40")
    started = time.monotonic()

    assert run_program_conn(CONNECTION, device.program, timeout=1).timed_out

    assert time.monotonic() - started < 20
    assert device.nothing_left(within=20)


def test_a_program_that_ends_in_time_leaves_no_watchdog(device):
    # One that slept out the deadline would stay for all of it.
    device.install("exit 0")
    run_program_conn(CONNECTION, device.program, timeout=30)
    assert device.nothing_left(within=10)


def test_a_program_that_a_signal_ended_early_did_not_time_out(device):
    device.install("kill -SEGV $$")
    end = run_program_conn(CONNECTION, device.program, timeout=30)
    assert (end.status, end.timed_out) == (command.SIGNAL_STATUS + signal.SIGSEGV, False)


def test_a_program_that_changes_something_is_never_ended(device):
    # SSH's own timeout is all that ends the wait for it.
    device.install("trap 'echo ended' TERM; sleep 2; echo done")
    end = run_program_conn(CONNECTION, device.program, timeout=1, end_on_device=False)
    assert end == ProgramEnd("done\n", 0)
    assert device.calls[0]["timeout"] == 1


@both_ways
def test_ssh_is_told_the_program_s_name_and_waits_longer_than_the_device(device, end_on_device):
    device.install("exit 0")
    run_program_conn(CONNECTION, device.program, "-q", "MaSt", timeout=30, end_on_device=end_on_device)
    assert device.calls == [{
        "raise_no_answer": False,
        "name": f"'{device.program}' -q MaSt",
        "timeout": 30 + (command.SSH_MARGIN_SECONDS if end_on_device else 0),
    }]


@both_ways
def test_a_program_that_is_not_there_or_may_not_run_never_ran(device, end_on_device):
    with pytest.raises(ProgramNotStarted, match="not found|No such file"):
        run_program_conn(CONNECTION, device.program, timeout=30, end_on_device=end_on_device)
    Path(device.program).write_text("#!/bin/sh\nexit 0\n")
    assert not os.access(device.program, os.X_OK)
    with pytest.raises(ProgramNotStarted, match="(?i)permission denied"):
        run_program_conn(CONNECTION, device.program, timeout=30, end_on_device=end_on_device)


def test_a_watchdog_that_cannot_sleep_does_not_end_the_program(device, tmp_path):
    # Its deadline would otherwise pass at once.
    device.install("exit 126", str(tmp_path / "bin" / "sleep"))
    device.install("/bin/sleep 1; echo done")
    assert run_program_conn(CONNECTION, device.program, timeout=30) == ProgramEnd("done\n", 0)


@pytest.mark.parametrize("seconds", [1, 2, 3, 15, 30, 60])
def test_the_watchdog_waits_the_whole_deadline_in_a_few_sleeps(seconds):
    waits = command._waits(seconds)
    assert sum(waits) == seconds and min(waits) > 0
    assert len(waits) <= 6


# What a local sh does not do: NetBSD's words and statuses, as both devices gave them.
def result_of(*outputs, **options):
    with mock.patch.object(command, "run_ssh", side_effect=outputs) as run_ssh:
        return run_program_conn(CONNECTION, "/usr/bin/acp", "-q", "MaSt", timeout=60, **options), run_ssh


def ssh_ended(output: str, returncode: int):
    return subprocess.CompletedProcess(["ssh"], returncode, output, "")


def test_a_deadline_is_told_by_the_watchdog_s_signal():
    end, _run = result_of(ended_at_deadline("part\n"))
    assert end.timed_out and end.text.startswith("part\n")
    end, _run = result_of(ended_at_deadline(), end_on_device=False)
    assert not end.timed_out


@pytest.mark.parametrize("printed,status,error", [
    ("exec: /usr/bin/acp: not found\n", 127, ProgramNotStarted),
    ("sh: /usr/bin/acp: permission denied\n", 126, ProgramNotStarted),
    ("", 127, ProgramNotStarted),
    # The program, then the shell that was to run it with its watchdog.
    ("exec: /usr/bin/acp: not enough memory\n", 2, SshCannotForkError),
    ("sh: /bin/sh: not enough memory\n", 2, SshCannotForkError),
    ("/bin/sh: Cannot fork\n", 2, SshCannotForkError),
])
def test_a_program_the_device_could_not_start_never_ran(printed, status, error):
    with pytest.raises(NEVER_RAN) as caught:
        result_of(program_ran(printed, status))
    assert type(caught.value) is error
    assert printed.strip() in str(caught.value)


@pytest.mark.parametrize("printed,status", [
    # A program's own words are its answer, unless it failed with them last.
    ("sh: Cannot fork\n", 0), ("sh: Cannot fork\nother\n", 1), ("a disk named not enough memory\n", 1),
])
def test_a_program_that_ran_is_not_taken_for_one_that_did_not(printed, status):
    assert result_of(program_ran(printed, status))[0] == ProgramEnd(printed, status)


@pytest.mark.parametrize("output,returncode,error,says", [
    # sh itself could not fork, so its last lines never ran.
    (f"{command._START}\nsh: Cannot fork\n", 2, SshCannotForkError, "sh: Cannot fork"),
    ("sh: Cannot fork\n", 2, SshCannotForkError, "sh: Cannot fork"),
    # What it had printed by then is no reason, and `acp -q syPW` prints a password.
    *((output, 255, SshConnectionLostError, "The SSH connection to the device ended before the command finished.")
      for output in (f"{command._START}\nhalf", "Connection to 10.0.0.2 closed by remote host.\n", "")),
    (f"{command._START}\nhalf", 0, SshError, "/usr/bin/acp -q MaSt was cut off: half"),
    ("", 0, SshError, "cut off: no output"),
])
def test_a_reply_without_its_end_is_an_error_in_its_own_words(output, returncode, error, says):
    with pytest.raises(SshError) as caught:
        result_of(ssh_ended(output, returncode))
    assert type(caught.value) is error
    assert says in str(caught.value)
    # The framing is ours, and says nothing to anyone.
    assert command._START not in str(caught.value)
    if error is SshConnectionLostError:
        assert str(caught.value) == says


def test_a_complete_reply_counts_even_when_ssh_failed_after_it():
    whole = program_ran("value\n")
    whole.returncode = 255
    assert result_of(whole)[0] == ProgramEnd("value\n", 0)


def test_ssh_s_own_messages_are_not_the_program_s():
    noise = "** WARNING: connection is not using a post-quantum key exchange algorithm.\n"
    assert result_of(program_ran("value\n", ssh_noise=noise))[0].text == "value\n"


@pytest.mark.parametrize("error", [
    SshCommandTimeout("timed out"), SshCannotForkError("sh: Cannot fork"), SshError("Connection refused"),
])
def test_an_ssh_failure_is_raised_as_it_is(error):
    with pytest.raises(type(error)) as caught:
        result_of(error)
    assert caught.value is error


@pytest.mark.parametrize("line,refused", [
    ("sh: /usr/bin/acp: not enough memory", True), ("exec: /bin/ls: not enough memory", True),
    ("Cannot vfork", True),
    # A program about itself, such as the metadata migrator.
    ("not enough memory", False), ("migrator: not enough memory", False),
    ("mkdir: /Volumes/dk2/not enough memory: No such file or directory", False),
    ("sh: /usr/bin/acp: not found", False), ("", False),
])
def test_sh_s_words_for_a_refused_process(line, refused):
    assert ends_cannot_fork(f"before\n{line}\n") is refused
