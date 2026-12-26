"""A command the device did not answer. Its kernel refused it a new process
("Cannot fork": its process table is full, or memory is short), or the SSH
session was lost. Every command names the first, from its process list
(device.held_up.HeldUp) or from the command that failed
(transport.errors.SshCannotForkError), and nothing blames the disk: such a
device answers no question about it, so it looks missing. Neither one is ever
read as an answer."""
from __future__ import annotations

import importlib
import inspect
import os
import pkgutil
import re
import resource
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests import test_wipe_disk
from tests.device_ps import FakePs, process
from tests.test_diskd_handoff import listener_result, state
from tests.reboot_support import acp_reading
from tests.test_transport_ssh import SSHTransportTests
from timecapsulesmb import device
from timecapsulesmb.app import recovery
from timecapsulesmb.checks import connection as check_connection
from timecapsulesmb.checks.doctor_steps import (
    TRANSIENT_MDNS_READINESS_FAILURES,
    TRANSIENT_RSYNC_READINESS_FAILURES,
    TRANSIENT_SMBD_READINESS_FAILURES,
    _readiness_probe_retryable,
)
from timecapsulesmb.cli.context import cli_error_code
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device import acpd, command, disk_errors, probe, storage, wipe
from timecapsulesmb.device.processes import PS_LISTING_END
from timecapsulesmb.device.storage import StorageDeviceError, raise_if_acpd_silent
from timecapsulesmb.services import runtime, wipe_disk
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.runtime import DeviceAccessError
from timecapsulesmb.transport import ssh as ssh_transport
from timecapsulesmb.transport.errors import (
    CANNOT_START_PROGRAMS_MESSAGE,
    SshCannotForkError,
    SshCommandTimeout,
    SshConnectionLostError,
    SshError,
)

CONNECTION = ssh_transport.SshConnection("root@10.0.0.2", "pw", "")
REFUSED = "sh: Cannot fork\n"
IDLE = f"  107 1 15 S 0 select 0:00.32 sshd\n{PS_LISTING_END}\n"
CODE = ErrorCode.DEVICE_CANNOT_START_PROGRAMS
# The tests' conftest stands in for these, so they are kept from the import.
REAL_READ_PROCESSES = acpd.read_processes
REAL_READ_REMOTE_COMMAND = probe.read_remote_command_conn


def refuse(*_args: object, merge_stderr: bool = False, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
    """transport.ssh._run_ssh on a device that starts nothing."""
    said = REFUSED.encode()
    return subprocess.CompletedProcess(["ssh"], 2, said if merge_stderr else b"", None if merge_stderr else said)


# What had been printed when the session dropped, and what the error says.
LOST = "Connection to 10.0.0.2 closed by remote host."
SESSION_ENDED = str(SshConnectionLostError())


def lose(*_args: object, merge_stderr: bool = False, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
    """transport.ssh._run_ssh when the session drops while the command runs."""
    said = f"{LOST}\n".encode()
    return subprocess.CompletedProcess(["ssh"], 255, said if merge_stderr else b"", None if merge_stderr else said)


def readers() -> dict[str, tuple[object, dict[str, object]]]:
    """Every function of device/ that takes a connection and arguments known
    here, as its module defines it."""
    known = {
        "key": "syUT", "timeout": 5, "path": "/x", "paths": ["/x"], "command": "x", "log": "/x", "patterns": ["x"],
        "disk": "wd0", "disks": (), "name": "diskd.x", "volume_root": "/Volumes/dk2", "volume_roots": ["/Volumes/dk2"],
    }
    found = {}
    for info in pkgutil.iter_modules(device.__path__):
        module = importlib.import_module(f"{device.__name__}.{info.name}")
        for name, function in inspect.getmembers(module, inspect.isfunction):
            parameters = list(inspect.signature(function).parameters.values())
            needed = [p.name for p in parameters if p.default is p.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
            if function.__module__ == module.__name__ and needed[:1] == ["connection"] and set(needed[1:]) <= set(known):
                found[f"{info.name}.{name}"] = (function, {key: known[key] for key in needed[1:]})
    return found


READERS = readers()


def ended(returncode: int, stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["ssh"], returncode, stdout, None)


class FailedCommandTests(unittest.TestCase):
    """The typed error of a command that failed on the device, however its
    output came back."""

    def run_all(self, returncode: int, stdout: str, stderr: str):
        """The error of each way to run a command that ends so."""
        merged = SSHTransportTests.ssh_runs((returncode, stdout + stderr, "Authenticated to device\n"))
        apart = subprocess.CompletedProcess(["ssh"], returncode, stdout.encode(), stderr.encode())
        with tempfile.NamedTemporaryFile() as source:
            source.write(b"payload")
            source.flush()
            for name, run, call in (
                ("run_ssh", merged, lambda: ssh_transport.run_ssh(CONNECTION, "x")),
                ("run_ssh_input", SSHTransportTests.completed_run(apart),
                 lambda: ssh_transport.run_ssh_input(CONNECTION, "x")),
                ("run_ssh_capture_bytes", SSHTransportTests.completed_run(apart),
                 lambda: ssh_transport.run_ssh_capture_bytes(CONNECTION, "x")),
                ("upload_file", SSHTransportTests.completed_run(apart),
                 lambda: ssh_transport.upload_file(CONNECTION, Path(source.name), "/tmp/x")),
            ):
                with self.subTest(name), mock.patch.object(ssh_transport, "run_process", side_effect=run), \
                        self.assertRaises(SshError) as raised:
                    call()
                yield name, raised.exception

    def test_a_command_the_device_could_not_start_says_so_in_every_command_s_code(self) -> None:
        for _name, error in self.run_all(2, "", REFUSED):
            self.assertIsInstance(error, SshCannotForkError)
            self.assertTrue(str(error).startswith(CANNOT_START_PROGRAMS_MESSAGE))
            # The device's own words stay, for the details and telemetry.
            self.assertTrue(str(error).endswith("sh: Cannot fork"))
            self.assertEqual(cli_error_code(error), CODE)

    def test_only_the_reason_the_command_ended_counts(self) -> None:
        # A log the command printed before it failed for another reason.
        for name, error in self.run_all(1, "", "smbd: Cannot fork\nsh: Cannot fork\ncat: /x: Input/output error\n"):
            self.assertNotIsInstance(error, SshCannotForkError, name)
            self.assertIn("Input/output error", str(error))

    def test_what_the_command_printed_before_is_not_mistaken_for_its_error(self) -> None:
        # Kept apart, stdout is data: a log whose last line is one.
        for name, error in self.run_all(1, "sh: Cannot fork\n", "cat: /y: No such file or directory\n"):
            self.assertNotIsInstance(error, SshCannotForkError, name)

    def test_a_caller_that_reads_the_status_itself_is_told_the_same(self) -> None:
        # check=False is for a command whose failure is an answer; one that
        # never ran gave none.
        runs = {
            "run_ssh": lambda **kwargs: ssh_transport.run_ssh(CONNECTION, "x", check=False, **kwargs),
            "run_ssh_input": lambda **kwargs: ssh_transport.run_ssh_input(CONNECTION, "x", raw_remote_status=True, **kwargs),
        }
        with mock.patch.object(ssh_transport, "_run_ssh", side_effect=refuse):
            for name, run in runs.items():
                with self.subTest(name), self.assertRaises(SshCannotForkError) as raised:
                    run()
                self.assertEqual(raised.exception.output, REFUSED.strip())
            # A caller that judges the output (a process list) asks for it.
            self.assertEqual(runs["run_ssh"](raise_no_answer=False).stdout, REFUSED)
        with mock.patch.object(ssh_transport, "_run_ssh", side_effect=lose):
            with self.assertRaises(SshConnectionLostError):
                runs["run_ssh"]()
            self.assertEqual(runs["run_ssh"](raise_no_answer=False).returncode, 255)
            # The migrator and the wipe go on from what they printed so far.
            self.assertEqual(runs["run_ssh_input"]().returncode, 255)

    def test_a_command_that_worked_is_never_searched(self) -> None:
        run = SSHTransportTests.authenticated(output="log line\nsh: Cannot fork\n")
        with mock.patch.object(ssh_transport, "run_process", side_effect=run):
            self.assertIn("Cannot fork", ssh_transport.run_ssh(CONNECTION, "cat log").stdout)

    def test_a_lost_connection_stays_one(self) -> None:
        run = SSHTransportTests.authenticated(255, REFUSED)
        with mock.patch.object(ssh_transport, "run_process", side_effect=run), \
                self.assertRaises(SshConnectionLostError):
            ssh_transport.run_ssh(CONNECTION, "x")


class SecondLookTests(unittest.TestCase):
    """acpd.read_processes asks again before it says the device cannot start
    a process."""

    def read(self, *answers):
        with mock.patch.object(probe, "run_ssh", side_effect=answers) as run, \
                mock.patch.object(acpd, "pause") as pause:
            return REAL_READ_PROCESSES(CONNECTION), run.call_count, pause.call_args_list

    def test_a_burst_that_ends_costs_one_short_wait(self) -> None:
        self.assertEqual(self.read(ended(2, REFUSED), ended(0, IDLE)),
                         (IDLE, 2, [mock.call(acpd.CANNOT_FORK_RECHECK_SECONDS)]))

    def test_two_refusals_are_the_device_s_state(self) -> None:
        listing, reads, _pauses = self.read(ended(2, REFUSED), ended(2, REFUSED))
        self.assertEqual((listing, reads), (REFUSED, 2))

    def test_any_other_answer_is_taken_as_it_is(self) -> None:
        for answer, listing in ((ended(0, IDLE), IDLE), (ended(1, ""), ""), (SshCommandTimeout("ps"), "")):
            with self.subTest(answer=answer):
                self.assertEqual(self.read(answer), (listing, 1, []))


class AskTwiceTests(unittest.TestCase):
    """acpd.ask_twice, for the reads whose caller cannot go on without them."""

    def ask(self, *answers):
        read = mock.Mock(side_effect=answers)
        with mock.patch.object(acpd, "pause") as pause:
            try:
                answer = acpd.ask_twice(read)
            except Exception as error:
                answer = error
        return answer, read.call_count, [call.args[0] for call in pause.call_args_list]

    def test_what_is_asked_again(self) -> None:
        refused, lost, slow = SshCannotForkError(REFUSED), SshConnectionLostError(LOST), SshCommandTimeout("slow")
        wait = [acpd.CANNOT_FORK_RECHECK_SECONDS]
        for name, answers, answer, reads, pauses in (
            ("an answer", ("ok",), "ok", 1, []),
            ("a burst of processes ends", (refused, "ok"), "ok", 2, wait),
            # The next command opens a new session: nothing to wait for.
            ("the session was lost", (lost, "ok"), "ok", 2, []),
            ("refused twice", (refused, refused), refused, 2, wait),
            ("lost twice", (lost, lost), lost, 2, []),
            ("lost, then refused", (lost, refused), refused, 2, []),
            # It has cost its whole timeout already.
            ("no answer in time", (slow,), slow, 1, []),
        ):
            with self.subTest(name):
                self.assertEqual(self.ask(*answers), (answer, reads, pauses))


class DeviceReadTests(unittest.TestCase):
    """No read the device did not answer may pass for an answer: "no marker",
    "no errors", "not mounted", "no database"."""

    # Those that hold the refusal in their own answer, for a caller that goes
    # on without it. Everything else raises it.
    UNREAD = {
        "acpd.read_processes": REFUSED,
        "disk_errors.read_disk_errors_conn": None,
        "disk_errors.read_disk_failing_evidence_conn": None,
        "disk_errors.read_disk_inventory_conn": None,
        "disk_errors.read_install_disk_errors_conn": None,
        "disk_state.read_internal_disk_model_conn": None,
        "probe.manager_payload_problems": None,
        "probe.read_manager_state": None,
        "probe.read_process_snapshot_conn": REFUSED,
        "probe.read_uninterruptible_processes_conn": ("", ""),
        "storage.read_volume_space_conn": "ssh:SshCannotForkError",
    }
    # The same for a session that was lost. Without the log, only the manager's
    # own lines about an erase are missing, and an unread table is a kind of its own.
    LOST_UNREAD = {
        **UNREAD,
        "acpd.read_processes": f"{LOST}\n",
        "probe.read_process_snapshot_conn": f"{LOST}\n",
        "storage.read_volume_space_conn": "ssh:SshConnectionLostError",
        "wipe.read_erase_log_conn": wipe.EraseLog(error=SESSION_ENDED),
        "wipe.read_gpt_verdict_conn": wipe.GptVerdict("unreadable"),
        "wipe.read_in_memory_volumes_conn": wipe.InMemoryCheck(wipe.EraseLog(error=SESSION_ENDED)),
    }
    # Those whose answer has the words in it.
    QUOTES = {
        "probe.probe_ssh_command_conn", "probe.probe_usb_printer_conn", "probe.read_disk_evidence_conn",
        "probe.read_flash_evidence_conn", "probe.read_runtime_log_tails_conn",
    }
    # Not one read: these start, stop or judge something, or wait.
    OTHER = {
        "acpd.acpd_answers_network", "acpd.acpd_problems", "acpd.mark_restart", "acpd.network_silent_details",
        "dhcp6_release._restart_pending", "dhcp6_release.stop_stuck_release", "probe.probe_connection_state",
        "probe.probe_device_conn", "probe.probe_managed_runtime_conn", "probe.read_admin_password",
        "storage.raise_if_acpd_silent",
    }

    def test_every_read_says_that_it_got_no_answer(self) -> None:
        for name, answer, unread, words, error in (
            ("refused", refuse, self.UNREAD, CANNOT_START_PROGRAMS_MESSAGE, SshCannotForkError),
            ("lost", lose, self.LOST_UNREAD, SESSION_ENDED, SshConnectionLostError),
        ):
            with self.subTest(name):
                self.assertLessEqual({*unread, *self.QUOTES, *self.OTHER}, set(READERS))
                self.check_reads(answer, unread, words, error)

    def check_reads(self, answer, unread, words, error) -> None:
        with mock.patch.object(ssh_transport, "_run_ssh", side_effect=answer), mock.patch("time.sleep"), \
                mock.patch.object(acpd, "read_processes", REAL_READ_PROCESSES), \
                mock.patch.object(disk_errors, "read_remote_command_conn", REAL_READ_REMOTE_COMMAND):
            for name, (read, arguments) in READERS.items():
                if name in self.OTHER:
                    continue
                with self.subTest(name):
                    if name in unread:
                        self.assertEqual(read(CONNECTION, **arguments), unread[name])
                    elif name in self.QUOTES:
                        self.assertIn(words, repr(read(CONNECTION, **arguments)).replace("\\n", "\n"))
                    else:
                        with self.assertRaises(error):
                            read(CONNECTION, **arguments)


@unittest.skipIf(os.geteuid() == 0, "root ignores RLIMIT_NPROC")
@unittest.skipUnless(Path("/bin/dash").exists(), "needs a shell that words a refused fork as the device's does")
class ShortDeviceTests(unittest.TestCase):
    """The real commands on a healthy device whose kernel has only a few
    processes left for them."""

    PROCESSES = (
        "10 S mDNSResponder", "11 S service service: role=manager started=5", "12 S diskd /usr/libexec/diskd -i lo0",
        "13 S smbd", "14 S sshd", "15 S rsync /mnt/Memory/rsync --daemon",
    )

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.hosts = self.root / "hosts"
        self.hosts.write_text("127.0.0.1 localhost\n10.0.0.1 tc tc.local\n")
        self.client = "10.0.0.9 50065 22"
        self.limit: int | None = None
        # The device's programs by path, and what the scripts take from the environment.
        self.paths = {"/etc/hosts": str(self.hosts), "/bin/sh -c": "/bin/dash -c"}
        self.env = {"PATH": "/usr/bin:/bin"}

    def program(self, path: str, script: str) -> str:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"#!/bin/sh\n{script}\n")
        target.chmod(0o755)
        return str(target)

    def run_ssh(self, _connection, command: str, *, merge_stderr: bool = False, **_kwargs):
        """transport.ssh._run_ssh, with the command run here under self.limit."""
        command = ssh_transport._with_client_hosts_line(command)
        for path, replacement in self.paths.items():
            command = command.replace(path, replacement)
        if self.limit is not None:
            # NetBSD's sh starts a program and redirects in its process. dash
            # redirects first, so its own "Cannot fork" would go to /dev/null.
            # A block's redirection silences either shell, so it stays.
            command = re.sub(r"(?<![})])(?<!done)(?<!fi) 2>/dev/null", "", command)
        return subprocess.run(
            ["/bin/dash", "-c", command if self.limit is None else f"ulimit -p {self.limit}; {command}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
            env={**self.env, "SSH_CLIENT": self.client}, cwd=self.root,
        )

    def patched(self):
        return mock.patch.object(ssh_transport, "_run_ssh", side_effect=self.run_ssh)

    def test_a_command_refused_to_any_client_says_so(self) -> None:
        # Every command starts with a prefix that writes the client's address
        # into the hosts file and stays silent, whatever fails in it.
        self.limit = 0
        for client in ("10.0.0.9 50065 22", "2600:1700::5 50065 22", "fe80::1%bridge0 50065 22", ""):
            self.client = client
            for command in ("echo here", "/bin/cat hosts"):
                with self.subTest(client=client, command=command), self.patched(), \
                        self.assertRaises(SshCannotForkError) as raised:
                    ssh_transport.run_ssh(CONNECTION, command, check=False)
                self.assertRegex(raised.exception.output, r"Cannot fork\Z")
        self.assertNotIn("tcsmb-", self.hosts.read_text())

    def healthy(self) -> None:
        """Everything the check scripts read on a device in good order."""
        ram, volumes = self.root / "ram", self.root / "Volumes"
        payload = volumes / "dk2/.samba4"
        for directory in (ram / "private", ram / "etc", payload / "private", volumes / "dk2/ShareRoot"):
            directory.mkdir(parents=True)
        self.program("ram/sbin/smbd", "echo Version 4.25.4")
        for path in ("ram/sbin/rsync", "Volumes/dk2/.samba4/rsync"):
            self.program(path, ":")
        for path in (ram / "etc/rsyncd.conf", payload / "rsyncd.conf", ram / "private/smbpasswd", ram / "private/username.map"):
            path.write_text("x\n")
        (ram / "etc/smb.conf").write_text(
            f"[global]\n    log file = {payload}/logs/log.smbd\n    passdb backend = smbpasswd:{ram}/private/smbpasswd\n"
            f"    username map = {ram}/private/username.map\n    xattr_tdb:file = {payload}/private/xattr.tdb\n"
            f"[Data]\n    path = {volumes}/dk2/ShareRoot\n")
        (self.root / "flash.conf").write_text("RSYNC_ENABLED=1\n")
        listener = 'echo "root $n 13 5* internet stream tcp *:$p"; echo "root $n 13 6* internet6 stream tcp *:$p"'
        self.paths |= {
            "/usr/bin/fstat": self.program("fstat", f'case "$*" in *15*) n=rsync p=873 ;; *) n=smbd p=445 ;; esac; {listener}'),
            "/bin/df": self.program("df", 'echo Filesystem; echo "/dev/dk2 100 50 50 50% $2"'),
            "/bin/hostname": self.program("hostname", "echo tc"),
            probe.RUNTIME_SMB_CONF: str(ram / "etc/smb.conf"),
        }
        self.env |= {
            "RUNTIME_RAM_ROOT": str(ram), "RUNTIME_SMB_CONF_PATH": str(ram / "etc/smb.conf"),
            "RUNTIME_PERSISTENT_ROOT_PREFIX": f"{volumes}/", "RUNTIME_CONFIG_FILE": str(self.root / "flash.conf"),
            "RUNTIME_RSYNC_BIN": str(ram / "sbin/rsync"), "RUNTIME_RSYNC_CONF": str(ram / "etc/rsyncd.conf"),
            "RUNTIME_SERVICE_BIN": self.program("service", "echo 9000"),
        }
        self.listing()

    def listing(self, **how) -> None:
        fake = FakePs(self.root, [process(row) for row in self.PROCESSES], **how)
        self.paths |= {"/bin/ps": fake.command("ps"), "/bin/kill": fake.command("kill")}

    def checks(self):
        """Each script's check, and whether its answer is the healthy device's."""
        mounted = storage._remote_mounted_test(f"{self.root}/Volumes/dk2")
        yield "Samba", lambda: probe.probe_managed_smbd_conn(CONNECTION).ready
        yield "rsync", lambda: probe.probe_managed_rsync_conn(CONNECTION).ready
        yield "hostname", lambda: probe.probe_device_hostname_conn(CONNECTION).mapped
        yield "manager's age", lambda: probe.probe_manager_startup_age_conn(CONNECTION).manager_started_seconds_ago == 4.0
        yield "mounted", lambda: ssh_transport.run_ssh(CONNECTION, mounted, check=False).returncode == 0

    def fewest_processes(self) -> int:
        """The limit under which a shell can still start nothing. Other
        programs of this user move it at any moment."""
        low, high = 0, min(limit for limit in (*resource.getrlimit(resource.RLIMIT_NPROC), 100_000)
                           if limit != resource.RLIM_INFINITY)
        while high - low > 1:
            middle = (low + high) // 2
            ran = subprocess.run(["/bin/dash", "-c", f"ulimit -p {middle}; (:); :"], capture_output=True).returncode == 0
            low, high = (low, middle) if ran else (middle, high)
        return low

    def test_a_check_script_is_right_or_says_the_device_is_short(self) -> None:
        # sh goes on after some refused steps, and the script then said that
        # the manager, Samba or the hostname was missing. How many processes
        # each script needs is not pinned: this user's other programs take and
        # free some meanwhile.
        self.healthy()
        for name, healthy in self.checks():
            for spare in (None, *range(7)):
                with self.subTest(name, spare=spare), self.patched():
                    self.limit = None if spare is None else self.fewest_processes() + spare
                    try:
                        self.assertTrue(healthy())
                    except SshCannotForkError:
                        self.assertIsNotNone(spare)
            with self.subTest(name, spare="none"), self.patched(), self.assertRaises(SshCannotForkError):
                self.limit = 0
                healthy()

    def test_a_process_list_that_failed_names_nothing_as_missing(self) -> None:
        self.healthy()
        self.listing(list_fails=True)
        for check, transient in (
            (probe.probe_managed_smbd_conn, TRANSIENT_SMBD_READINESS_FAILURES),
            (probe.probe_managed_rsync_conn, TRANSIENT_RSYNC_READINESS_FAILURES),
            (probe.probe_managed_mdns_conn, TRANSIENT_MDNS_READINESS_FAILURES),
        ):
            with self.subTest(check.__name__), self.patched():
                result = check(CONNECTION)
                self.assertFalse(result.ready)
                self.assertEqual(result.lines[-1], f"FAIL:{probe.PROCESS_LIST_FAILED}")
                # One failed listing does not end Checkup's wait for a device
                # that is starting. (The earlier steps read a device's own files.)
                self.assertTrue(_readiness_probe_retryable(replace(result, steps=result.steps[-1:]), transient))
                self.assertNotIn("not running", " ".join(result.lines))


class StartupWaitTests(unittest.TestCase):
    """probe_managed_runtime_conn while the device, still starting, has no
    process to spare for some of the checks."""

    READY, NOT_READY = listener_result(True), listener_result(False)
    NO_ROOM = SshCannotForkError("sh: Cannot fork")

    def wait(self, *passes, timeout_seconds: int = 200, final_attempts: int = 2):
        """The result of a wait whose passes end so (the last one again after
        them), how many ran, and the pauses between them."""
        left = iter(passes)
        ran = []
        now = [0.0]

        def one_pass(*_args, **_kwargs):
            ran.append(next(left, passes[-1]))
            if isinstance(ran[-1], Exception):
                raise ran[-1]
            return ran[-1]

        def sleep(seconds: float) -> None:
            pauses.append(seconds)
            now[0] += seconds

        pauses: list[float] = []
        clock = mock.Mock(monotonic=lambda: now[0], sleep=sleep)
        with mock.patch.object(probe, "probe_managed_runtime_once_conn", side_effect=one_pass), \
                mock.patch.object(probe, "read_manager_state", return_value=state(True)), mock.patch.object(probe, "time", clock):
            result = probe.probe_managed_runtime_conn(
                CONNECTION, timeout_seconds=timeout_seconds, final_attempts=final_attempts)
        return result, len(ran), pauses

    def test_a_refused_pass_is_followed_by_the_next(self) -> None:
        result, passes, pauses = self.wait(self.NO_ROOM, self.NO_ROOM, self.READY)
        self.assertTrue(result.ready)
        self.assertEqual((passes, pauses), (3, [5.0, 5.0]))
        # Only the passes that read the services count.
        self.assertEqual(len(result.attempts), 1)

    def test_the_last_passes_wait_a_moment_after_a_refusal(self) -> None:
        # They run back to back otherwise, inside one burst of processes.
        result, passes, pauses = self.wait(self.NO_ROOM, self.READY, timeout_seconds=0)
        self.assertTrue(result.ready)
        self.assertEqual((passes, pauses), (2, [5.0]))
        _result, _passes, pauses = self.wait(self.NOT_READY, timeout_seconds=0)
        self.assertEqual(pauses, [])

    def test_what_an_earlier_pass_found_outlasts_a_refusal(self) -> None:
        result, passes, _pauses = self.wait(self.NOT_READY, self.NO_ROOM, timeout_seconds=0)
        self.assertFalse(result.ready)
        self.assertEqual(passes, 2)
        self.assertNotIn(CANNOT_START_PROGRAMS_MESSAGE, result.detail)
        self.assertIn("runtime verification timed out", result.detail)

    def test_a_wait_without_one_whole_pass_names_the_refusals(self) -> None:
        # Not "Samba is not running", which nothing looked at.
        result, passes, _pauses = self.wait(self.NO_ROOM, timeout_seconds=10)
        self.assertFalse(result.ready)
        self.assertEqual(passes, 4)
        self.assertIn(CANNOT_START_PROGRAMS_MESSAGE, result.detail)
        self.assertNotIn("smbd not ready", " ".join(result.lines))


class LoginProbeTests(unittest.TestCase):
    """The probe every command starts with: a login that worked on a device
    that starts nothing more."""

    OS = ended(0, "NetBSD\n4.0_STABLE\nevbarm\nno-rc.local-autostart\n")
    LITTLE = ended(0, "little\n")

    def probe(self, *answers):
        with mock.patch.object(probe, "tcp_connect_error", return_value=None), \
                mock.patch.object(probe, "run_ssh", side_effect=answers), \
                mock.patch.object(command, "run_ssh", side_effect=SshCannotForkError("sh: Cannot fork")):
            return probe.probe_connection_state(CONNECTION)

    def test_a_refusal_at_any_step_is_no_verdict_on_the_model(self) -> None:
        # Read as an unknown CPU, it said this device is not supported.
        for name, answers in {
            "the first command": (SshCannotForkError("sh: Cannot fork"),),
            "the CPU's byte order": (self.OS, SshCannotForkError("sh: Cannot fork")),
            "its second reading": (self.OS, ended(0, "sed_b5=\nunknown\n"), SshCannotForkError("sh: Cannot fork")),
            "the model": (self.OS, self.LITTLE),
        }.items():
            with self.subTest(name):
                state = self.probe(*answers)
                self.assertEqual(state.probe_result.ssh_status, probe.SshAccessStatus.CANNOT_START_PROGRAMS)
                self.assertIsNone(state.compatibility)
                error = runtime.probe_failure_error(state.probe_result, CONNECTION)
                self.assertEqual(error.code, CODE)
                self.assertIn(CANNOT_START_PROGRAMS_MESSAGE, str(error))

    def test_checkup_s_login_asks_twice(self) -> None:
        refused, ok = refuse(merge_stderr=True), subprocess.CompletedProcess(["ssh"], 0, b"ok\n", None)
        for answers, status, code in (((refused, ok), "PASS", None), ((refused, refused), "FAIL", CODE)):
            with self.subTest(status=status), mock.patch.object(ssh_transport, "_run_ssh", side_effect=answers), \
                    mock.patch.object(acpd, "pause") as pause, \
                    mock.patch.object(check_connection, "diagnose") as diagnosed:
                result = check_connection.check_ssh_login(CONNECTION)
                self.assertEqual((result.status, result.details.get("code")), (status, code))
                pause.assert_called_once_with(acpd.CANNOT_FORK_RECHECK_SECONDS)
                # SSH logged in: nothing about the connection to look into.
                diagnosed.assert_not_called()
        self.assertIn(CANNOT_START_PROGRAMS_MESSAGE, result.message)
        self.assertEqual(result.details["cannot_start_programs"], "sh: Cannot fork")

    def test_a_command_that_failed_otherwise_names_no_cause(self) -> None:
        with mock.patch.object(probe, "run_ssh", return_value=ended(1, "")), mock.patch.object(acpd, "pause") as pause:
            result = check_connection.check_ssh_login(CONNECTION)
        self.assertEqual(result.details["code"], "ssh_command_failed")
        pause.assert_not_called()


class RefusedWorkTests(unittest.TestCase):
    """Work refused, or cut short, by what the process list says."""

    def test_work_without_a_restart_is_refused(self) -> None:
        for disk_check in (True, False):
            with self.subTest(disk_check=disk_check), mock.patch.object(acpd, "read_processes", return_value=REFUSED), \
                    mock.patch.object(runtime, "ssh_port_error", return_value=None), \
                    self.assertRaises(DeviceAccessError) as raised:
                runtime.require_ready_without_restart(CONNECTION, OperationCallbacks(), disk_check=disk_check)
            self.assertEqual(raised.exception.code, CODE)

    def test_a_disk_read_that_failed_is_not_blamed_on_acpd(self) -> None:
        # acp could not be started either, so its silence says nothing.
        with mock.patch.object(acpd, "acpd_answers", return_value=False), \
                mock.patch.object(acpd, "read_processes", return_value=REFUSED), \
                self.assertRaises(StorageDeviceError) as raised:
            raise_if_acpd_silent(CONNECTION)
        self.assertEqual(raised.exception.code, CODE)

    def test_a_wipe_is_refused_before_anything_is_written(self) -> None:
        # Not "a disk job is running", which an unreadable list is called.
        device = test_wipe_disk.FakeDevice()
        device.processes = lambda _connection: REFUSED
        with self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        self.assertEqual((raised.exception.code, raised.exception.reason), (CODE, "cannot_start_programs"))
        self.assertIn("Nothing was changed.", raised.exception.message)
        self.assertNotIn("wipe", device.calls)

    def test_a_restart_marker_that_could_not_be_read_is_not_an_absent_one(self) -> None:
        # Read as absent, a restart under way passed for one that is over. The
        # check before every restart and every write to flash stops at it.
        restart_verdict = READERS["acpd.restart_verdict"][0]
        for answer, error in ((refuse, SshCannotForkError), (lose, SshConnectionLostError)):
            for restarts in (True, False):
                with self.subTest(error=error.__name__, restarts=restarts), \
                        mock.patch.object(ssh_transport, "_run_ssh", side_effect=answer), \
                        mock.patch.object(acpd, "restart_verdict", restart_verdict), self.assertRaises(error):
                    runtime.require_acpd_ready(
                        CONNECTION, OperationCallbacks(), reading=acp_reading(True), restarts=restarts)

    def test_another_disk_s_table_that_could_not_be_read_is_not_called_unreadable(self) -> None:
        # "Unplug the other disk" is the advice for one the wipe cannot judge.
        listed, refused = ended(0, "md0 sd0 sd1\n"), SshCannotForkError("sh: Cannot fork")
        size = ended(0, test_wipe_disk.drvctl_output("0x200", "0x1d1bfb800"))
        for read, answers in (("its size", (listed, refused)), ("its table", (listed, size))):
            with self.subTest(read=read), \
                    mock.patch.object(wipe_disk, "run_ssh", side_effect=answers), \
                    mock.patch.object(wipe_disk, "run_ssh_capture_bytes", side_effect=refused), \
                    self.assertRaises(SshCannotForkError):
                wipe_disk.disks_with_apple_labels(CONNECTION, (), test_wipe_disk.disk(), 2)

    def test_an_erase_without_an_answer_keeps_the_steps_for_a_cleared_disk(self) -> None:
        # The table is gone and sharing is off: "try again in a minute" would
        # be wrong. ACPd is not what stopped: nothing says it needs an unplug.
        device = test_wipe_disk.FakeDevice()
        device.erase = SshCommandTimeout("acp rpc")
        silent = StorageDeviceError(CANNOT_START_PROGRAMS_MESSAGE, code=CODE, detail="sh: Cannot fork")
        with mock.patch.object(wipe_disk, "raise_if_acpd_silent", side_effect=silent), \
                self.assertRaises(wipe_disk.WipeDiskError) as raised:
            device.run()
        error = raised.exception
        self.assertEqual((error.code, error.reason, error.detail), (CODE, "cannot_start_programs", "sh: Cannot fork"))
        self.assertEqual(error.message, f"{CANNOT_START_PROGRAMS_MESSAGE} {wipe_disk.ERASE_TABLE_CLEARED}")
        card = recovery.recovery_for("wipe-disk", error.code, stage="erase_disk")
        self.assertEqual(card["title"], "The device cannot start programs")
        self.assertIn("partition table may already be cleared", card["message"])
        self.assertEqual(card["actions"], [
            "If the device is still formatting the disk, wait until it finishes.",
            "Restart the device.", "Then run “Wipe Internal Disk” again."])

    def test_no_operation_s_card_offers_anything_about_the_disk(self) -> None:
        for operation in ("deploy", "wipe-disk", "fsck", "uninstall", "activate", "doctor", "configure", "flash"):
            for stage in (None, "read_mast", "select_payload_home", "read_disks"):
                with self.subTest(operation=operation, stage=stage):
                    card = recovery.recovery_for(operation, CODE, stage=stage)
                    self.assertEqual(card["title"], "The device cannot start programs")
                    self.assertEqual(card["actions"][0], "Wait a minute, then try again.")
                    text = " ".join(card["actions"])
                    self.assertNotIn("Wipe", text)
                    self.assertNotIn("Repair", text)


if __name__ == "__main__":
    unittest.main()
