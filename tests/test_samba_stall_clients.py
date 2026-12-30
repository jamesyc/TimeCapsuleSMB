"""The parts of tests/samba/stall_clients.py that decide a case: a client's
time limits held against what a login got back, the relay that times it, the
worker both real clients run, what a missed or late job means, and that a case
which could not run is a failure."""
from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest

from tests.samba import check, stall_clients
from tests.samba.stall_clients import (IPV4, IPV6, RECOVERY_SECONDS, RULES, STATUS_PENDING, WORKER, LoginTap, Reply,
                                       cannot_pass, gives_up, jobs_for, judge, missing_credits, not_answered_when_due)

WINDOWS, OLD_WINDOWS, OLD_MAC, NEW_MAC = (RULES[name] for name in ("windows", "windows-old", "mac-old", "mac-new"))


def pending(*seconds: float) -> list[Reply]:
    return [Reply(second, STATUS_PENDING, 0) for second in seconds]


@pytest.mark.parametrize("rule, replies, share", [
    (WINDOWS, [Reply(59, 0, 256)], 1),
    # STATUS_PENDING extends Windows' wait to 240 s in all.
    (WINDOWS, [*pending(50, 100, 150, 200), Reply(239, 0, 0)], 1),
    (OLD_MAC, [Reply(119, 0, 256)], 34),
    # Each STATUS_PENDING gives a Mac another 120 s, up to 600.
    (NEW_MAC, [*pending(100, 200, 300, 400, 500), Reply(599, 0, 0)], 1),
])
def test_an_answer_within_the_clients_limits_keeps_the_connection(rule, replies, share):
    assert gives_up(rule, replies, share) is None


@pytest.mark.parametrize("rule, replies, share, why", [
    (WINDOWS, [Reply(61, 0, 256)], 1, "no login answer by 60 s"),
    (WINDOWS, [], None, "no login answer by 60 s"),
    # Too late to extend anything: Windows had already hung up.
    (WINDOWS, [*pending(61), Reply(100, 0, 0)], 1, "no login answer by 60 s"),
    (WINDOWS, [*pending(50), Reply(241, 0, 0)], 1, "no login answer by 240 s"),
    (OLD_MAC, [Reply(121, 0, 256)], 1, "no login answer by 120 s"),
    # Extended to 220 s by the first, and the next came later than that.
    (NEW_MAC, [*pending(100, 221), Reply(230, 0, 0)], 1, "no login answer by 220 s"),
    (NEW_MAC, [*pending(100, 200, 300, 400, 500), Reply(601, 0, 0)], 1, "no login answer by 600 s"),
    # An old Mac may miscount the credits of a login that did this.
    (OLD_MAC, [*pending(50), Reply(60, 0, 256)], 1, "sent STATUS_PENDING after 50 s"),
    # A login answered while the disk is still stuck only moves the wait.
    (OLD_MAC, [Reply(50, 0, 256)], 36, "the share took 36 s, more than 35"),
    (WINDOWS, [Reply(50, 0, 256)], None, "no share within 60 s of the login"),
    (WINDOWS, [Reply(1, 0xC000006D, 1)], None, "the login failed with 0xc000006d"),
])
def test_a_client_gives_up_when_its_limit_passes(rule, replies, share, why):
    assert gives_up(rule, replies, share) == why


def test_a_pending_login_must_grant_what_an_ordinary_one_does():
    assert missing_credits([Reply(1, 0, 256)], 256) == 0
    assert missing_credits([Reply(50, STATUS_PENDING, 256), Reply(60, 0, 0)], 256) == 0
    assert missing_credits([Reply(50, STATUS_PENDING, 1), Reply(60, 0, 0)], 256) == 255


@pytest.mark.parametrize("rule, longest", [(WINDOWS, 210), (OLD_WINDOWS, 110), (OLD_MAC, 135)])
def test_a_stall_no_answer_can_bridge_is_skipped_not_failed(rule, longest):
    [client] = [name for name, known in RULES.items() if known is rule]
    assert cannot_pass(client, longest - 1) is None
    assert cannot_pass(client, longest) == (f"its login is answered after {rule.answer} s, "
                                            f"and it waits {rule.share} more for the share")


def test_this_mac_plays_itself_and_only_played_clients_meet_a_dead_disk():
    for real in ("timemachine", "mac", "linux"):
        assert cannot_pass(real, 10_000) is None
        assert cannot_pass(real, None) == "only played clients can meet a disk that stops for good"
    assert cannot_pass("mac-new", 30) == "this Mac's own client is tried instead"
    assert [cannot_pass(client, None) for client in (*RULES, "gone")] == [None] * (len(RULES) + 1)
    assert cannot_pass("gone", 30) == "it hangs up at once, whatever the stall"


@pytest.mark.parametrize("rule, replies, problem", [
    (WINDOWS, [*pending(50, 100), Reply(150, 0, 0)], None),
    (WINDOWS, [*pending(50, 100), Reply(159, 0, 0)], None),
    # The Mac's wait: Windows and Linux are long gone when the answer comes.
    (WINDOWS, [*pending(*range(50, 600, 50)), Reply(600, 0, 0)], "the login was answered after 600 s, not 150"),
    (OLD_WINDOWS, [Reply(100, 0, 256)], "the login was answered after 100 s, not 50"),
    # A device's clock can run 0.5 % fast.
    (OLD_WINDOWS, [Reply(49.8, 0, 256)], None),
    (OLD_WINDOWS, [Reply(49.7, 0, 256)], "the login was answered after 49.7 s, not 50"),
    (OLD_MAC, [Reply(50, 0, 256)], "the login was answered after 50 s, not 100"),
    (NEW_MAC, [*pending(*range(50, 600, 50)), Reply(600, 0, 0)], None),
    # The last tick must answer, not wait on.
    (NEW_MAC, pending(*range(50, 601, 50)), "no login answer by 610 s"),
    (OLD_MAC, [], "no login answer by 110 s"),
])
def test_a_login_no_old_smbd_ever_frees_is_answered_at_the_clients_last_tick(rule, replies, problem):
    assert not_answered_when_due(rule, replies) == problem


def done(seconds: float, *errors: str) -> dict:
    return {"seconds": seconds, "errors": list(errors)}


def test_errors_on_the_way_are_allowed_but_a_lost_or_late_job_is_not():
    jobs = ("write", "list")
    assert judge({"write": done(151, "Host is down"), "list": done(150)}, 150, jobs) is None
    assert judge({"list": done(150)}, 150, jobs) == "write never worked again"
    assert judge({"write": done(1)}, 150, jobs) == "list never worked again"
    late = 150 + RECOVERY_SECONDS + 1
    assert judge({"write": done(late), "list": done(150)}, 150, jobs) == f"write took {late} s"


def test_only_a_time_machine_mount_is_spared_the_work_it_could_not_repeat():
    outcome = {"write": done(150), "stat": done(150)}
    assert judge(outcome, 150, jobs_for("timemachine")) is None
    assert judge(outcome, 150, jobs_for("mac")) == judge(outcome, 150, jobs_for("linux")) == "list never worked again"


def run_worker(root: Path, limit: float, jobs: str, between=lambda: None) -> dict:
    worker = subprocess.Popen([sys.executable, "-c", WORKER, str(root), str(limit), jobs],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert worker.stdout.readline() == "ready\n"
    between()
    out, _ = worker.communicate("\n", timeout=60)
    return json.loads(out)


def test_the_worker_does_each_job_on_its_share(tmp_path):
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder/entry").write_text("\n")

    outcome = run_worker(tmp_path, 30, "write,stat,list,create")

    assert {job: result["errors"] for job, result in outcome.items()} == dict.fromkeys(("write", "stat", "list", "create"), [])
    assert (tmp_path / "held").read_bytes() == b"B" * 65536
    assert (tmp_path / "new").read_bytes() == b"C"


def test_the_worker_does_not_take_an_empty_mount_point_for_the_share(tmp_path):
    # What is left once macOS has dropped the mount: the local folder it was on.
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder/entry").touch()

    outcome = run_worker(tmp_path, 3, "write,list", between=lambda: os.unlink(tmp_path / "folder/entry"))

    assert set(outcome) == {"write"}


def smb2(command: int, status: int = 0, credits: int = 0) -> bytes:
    packet = b"\xfeSMB" + struct.pack("<HHIHH", 64, 0, status, command, credits) + bytes(48)
    return len(packet).to_bytes(4, "big") + packet


class ScriptedServer:
    """Answers each request with the next list of packets."""

    def __init__(self, answers: list[list[bytes]]) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, args=(answers,), daemon=True).start()

    def _serve(self, answers: list[list[bytes]]) -> None:
        connection, _ = self.listener.accept()
        with connection, connection.makefile("rb") as stream:
            for packets in answers:
                stream.read(int.from_bytes(stream.read(4), "big"))
                connection.sendall(b"".join(packets))


def test_the_tap_times_the_last_login_step_and_the_share_and_passes_every_byte_on():
    login, tree = stall_clients.SMB2_SESSION_SETUP, stall_clients.SMB2_TREE_CONNECT
    answers = [[smb2(login, 0xC0000016, 1)],
               [smb2(login, STATUS_PENDING, 256), smb2(login, 0, 0)],
               [smb2(tree, 0, 64)]]
    server = ScriptedServer(answers)
    tap = LoginTap(server.port)
    try:
        with socket.create_connection(("127.0.0.1", tap.port), timeout=30) as client, client.makefile("rb") as stream:
            for command, packets in zip((login, login, tree), answers):
                client.sendall(smb2(command))
                expected = b"".join(packets)
                assert stream.read(len(expected)) == expected
            assert [(reply.status, reply.credits) for reply in tap.replies] == [(STATUS_PENDING, 256), (0, 0)]
            assert all(0 <= reply.seconds < 30 for reply in tap.replies)
            assert tap.share is not None
    finally:
        tap.close()
        server.listener.close()


class FakeServer:
    def __init__(self) -> None:
        self.frozen: list[bool] = []

    def freeze(self, on: bool) -> None:
        self.frozen.append(on)


def test_the_disk_is_thawed_even_when_the_client_fails():
    server = FakeServer()
    with pytest.raises(RuntimeError), stall_clients.frozen_for(server, 3600):
        raise RuntimeError("the client died")
    assert server.frozen == [True, False]


def test_a_client_that_cannot_open_its_file_is_an_error_and_never_freezes_the_disk():
    server = FakeServer()
    with pytest.raises(RuntimeError, match="never opened its file: 'mount error'"):
        stall_clients.work_through(["sh", "-c", "echo mount error"], server, 5)
    assert server.frozen == []


class FakeDocker:
    """Every program stall_clients starts, by `docker` subcommand; `refuses`
    names the ones that fail."""

    def __init__(self, monkeypatch, *refuses: str) -> None:
        self.refuses, self.commands, self.networks = refuses, [], {}
        self.joined: list[str] = []
        monkeypatch.setattr(stall_clients.subprocess, "run", self)
        monkeypatch.setattr(check, "ensure_host_image", lambda out: True)

    def __call__(self, command, check=False, text=False, **_):
        subcommand = command[1]
        self.commands.append(subcommand)
        failed = subcommand in self.refuses
        if failed and check:
            raise subprocess.CalledProcessError(125, command)
        if failed:
            return subprocess.CompletedProcess(command, 125, "" if text else b"log\n", "no such pool\n")
        if subcommand == "network" and command[2] == "create":
            self.networks[command[-1]] = command[3:-1]
        elif subcommand == "network":
            del self.networks[command[-1]]
        elif subcommand == "run":
            assert self.networks[command[command.index("--network") + 1]] == ["--ipv6"]
            self.joined.append(command[command.index("--name") + 1])
        return subprocess.CompletedProcess(command, 0, "127.0.0.1:50445\n[::1]:50446\n" if text else b"log\n")


def run_main(monkeypatch, tmp_path, *arguments: str) -> int:
    smbd = tmp_path / "smbd"
    smbd.write_bytes(b"smbd")
    monkeypatch.setattr(stall_clients.tempfile, "mkdtemp", lambda prefix: str(tmp_path / "work"))
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(sys, "argv", ["stall_clients", "--smbd", str(smbd), *arguments])
    return stall_clients.main()


@pytest.mark.parametrize("refused, problem", [
    ("network", "docker network failed: no such pool"),
    ("run", "docker run failed: no such pool"),  # no container at all
    ("port", "docker port failed: no such pool"),
    ("exec", "smbd listening did not happen within 60 s"),
])
def test_a_case_whose_server_does_not_start_fails_the_run(monkeypatch, tmp_path, capsys, refused, problem):
    docker = FakeDocker(monkeypatch, refused)
    monkeypatch.setattr(stall_clients, "run_client", lambda *_: pytest.fail("there is no server to meet"))

    assert run_main(monkeypatch, tmp_path, "--stall", "30", "--client", "mac", "--client", "linux") == 1

    printed = capsys.readouterr().out
    assert printed.count("FAIL ") == 2 and problem in printed
    assert "RESULT pass=0 fail=2 skip=0" in printed
    # Whatever did start is not left behind, nor are the copies of smbd.
    assert docker.commands.count("rm") == 2 and not docker.networks
    assert sorted(path.name for path in (tmp_path / "work").rglob("*")) == ["linux-30-s.log", "mac-30-s.log"]


def test_every_chosen_client_meets_every_chosen_stall(monkeypatch, tmp_path, capsys):
    docker = FakeDocker(monkeypatch)
    met = []
    monkeypatch.setattr(stall_clients, "run_client",
                        lambda client, server, stall, work, image: met.append((client, stall, server.ports)))

    assert run_main(monkeypatch, tmp_path, "--stall", "30", "--dead", "--client", "windows", "--client", "linux") == 0

    ports = {IPV4: 50445, IPV6: 50446}
    assert sorted(met, key=str) == [("linux", 30, ports), ("windows", 30, ports), ("windows", None, ports)]
    assert len(set(docker.joined)) == 3 and not docker.networks
    assert "RESULT pass=3 fail=0 skip=1" in capsys.readouterr().out
    assert (tmp_path / "work/windows-a-dead-disk.log").read_bytes() == b"log\n"


def test_a_run_that_builds_smbd_keeps_only_its_logs(monkeypatch, tmp_path):
    FakeDocker(monkeypatch)
    monkeypatch.setattr(stall_clients, "run_client", lambda *_: None)

    def build(work: Path) -> Path:
        (work / "build").mkdir()
        (work / "build/log").write_bytes(b"built")
        (work / "build/smbd").write_bytes(b"smbd")
        return work / "build/smbd"

    monkeypatch.setattr(stall_clients, "build_smbd", build)
    monkeypatch.setattr(stall_clients.tempfile, "mkdtemp", lambda prefix: str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["stall_clients", "--stall", "30", "--client", "linux"])

    assert stall_clients.main() == 0

    assert sorted(path.name for path in tmp_path.rglob("*") if path.is_file()) == ["linux-30-s.log", "log"]


def test_with_no_choice_the_run_ends_with_a_dead_disk(monkeypatch, tmp_path):
    FakeDocker(monkeypatch)
    stalls = []
    monkeypatch.setattr(stall_clients, "run_client", lambda client, server, stall, work, image: stalls.append(stall))

    assert run_main(monkeypatch, tmp_path, "--client", "mac-old") == 0

    assert stalls == [30, 100, None]  # 150 and 300 are more than an old Mac can bear


def test_a_client_that_loses_its_share_fails_the_run(monkeypatch, tmp_path, capsys):
    FakeDocker(monkeypatch)
    monkeypatch.setattr(stall_clients, "run_client", lambda *_: "list never worked again")

    assert run_main(monkeypatch, tmp_path, "--stall", "30", "--client", "mac") == 1

    assert "FAIL mac: 30 s: RuntimeError: list never worked again" in capsys.readouterr().out


class PlayedServer(FakeServer):
    """What played_client() sees of a server: each relay's replies, and the
    share the second login asked for."""

    ports = {IPV4: 445, IPV6: 446}

    def __init__(self) -> None:
        super().__init__()
        self.ipv6_seen = 0

    def wait_stuck(self) -> None:
        assert self.frozen == [True]

    def require_ipv6(self) -> None:
        assert self.frozen == []  # while its first connection is up
        self.ipv6_seen += 1


@pytest.mark.parametrize("client, stall, replies, share, problem", [
    ("windows", 100, [*pending(50), Reply(100, 0, 0)], 1, None),
    ("windows-old", 100, [Reply(100, 0, 0)], 1, "no login answer by 60 s"),
    ("windows", None, [*pending(50, 100), Reply(150, 0, 0)], 1, None),
    # Answered in time, but its share on the other disk never came.
    ("windows", None, [*pending(50, 100), Reply(150, 0, 0)], None, "no share within 60 s of the login"),
    ("windows-old", None, [Reply(100, 0, 0)], 1, "the login was answered after 100 s, not 50"),
    ("mac-old", None, [Reply(100, 0, 0)], 1, None),
    # A Mac's reconnect ends at 600 s too, so only the answer counts.
    ("mac-new", None, [*pending(*range(50, 600, 50)), Reply(601, 0, 0)], None, None),
])
def test_a_played_login_is_held_against_its_clients_limits(monkeypatch, client, stall, replies, share, problem):
    server, rule = PlayedServer(), RULES[client]
    taps = [mock.Mock(port=1, replies=[Reply(0, 0, 0)]), mock.Mock(port=2, replies=replies, share=share)]
    waiting = iter(taps)
    said_mac, asked, reached = [], [], []
    monkeypatch.setattr(stall_clients, "LoginTap", lambda port, host: reached.append((host, port)) or next(waiting))
    monkeypatch.setattr(stall_clients, "connect",
                        lambda port, guid, dialect: (None, mock.Mock(session_id=7), "tree"))
    monkeypatch.setattr(stall_clients, "say_it_is_a_mac", said_mac.append)
    monkeypatch.setattr(stall_clients, "in_background", lambda call, *args: asked.append(args) or mock.Mock())

    assert stall_clients.played_client(server, stall, rule) == problem

    over_ipv6 = client in ("windows", "mac-old")
    assert reached == [(IPV6, 446) if over_ipv6 else (IPV4, 445)] * 2
    assert server.ipv6_seen == over_ipv6
    assert said_mac == (["tree"] if client.startswith("mac") else [])
    assert [login[2:] for login in asked[1:]] == [(rule.dialect, 7, "disk" if stall else "spare")]
    assert server.frozen == [True, False]
    assert all(tap.close.called for tap in taps)


# Lines of /proc/net/tcp6 in a container, addresses as the kernel prints them.
LISTENING = "0: 00000000000000000000000000000000:01BD 00000000000000000000000000000000:0000 0A 0:0"
OVER_IPV6 = "1: 25E6CAFD5A6F0B1C0000000002000000:01BD 25E6CAFD5A6F0B1C0000000001000000:C2F0 01 0:0"
OVER_IPV4 = "1: 0000000000000000FFFF0000020011AC:01BD 0000000000000000FFFF0000010011AC:C2F0 01 0:0"
CLOSED = OVER_IPV6.replace(" 01 ", " 06 ")
ANOTHER_PORT = OVER_IPV6.replace(":01BD", ":0050")


@pytest.mark.parametrize("table, seen", [
    ([LISTENING, OVER_IPV6], True),
    ([LISTENING, OVER_IPV4, OVER_IPV6], True),
    # What Docker does when the container has no IPv6.
    ([LISTENING, OVER_IPV4], False),
    ([LISTENING, CLOSED], False),
    ([LISTENING, ANOTHER_PORT], False),
    ([LISTENING], False),
])
def test_only_a_connection_from_an_ipv6_address_counts_as_ipv6(monkeypatch, tmp_path, table, seen):
    (tmp_path / "tcp6").write_text("\n".join(table) + "\n")
    server = object.__new__(stall_clients.Server)

    def look(what: str, probe: str, seconds: int) -> None:
        probe = probe.replace("/proc/net/tcp6", str(tmp_path / "tcp6"))
        assert (subprocess.run(["sh", "-c", probe]).returncode == 0) == seen

    monkeypatch.setattr(server, "wait_until", look)
    server.require_ipv6()


class GoneServer(PlayedServer):
    """smbd 7 serves the old session and 8 the login that waits for it, which
    ends `ends` seconds after the disk is back, or `early`, with its client."""

    def __init__(self, clock: list[float], ends: float, early: bool, crash: str) -> None:
        super().__init__()
        self.clock, self.ends, self.early, self.crashed = clock, ends, early, crash
        self.hung_up = mock.Mock()
        self.thawed = 0.0

    def freeze(self, on: bool) -> None:
        super().freeze(on)
        self.thawed = self.clock[0]

    def smbds(self) -> set[str]:
        if not self.frozen:
            return {"7"}
        if self.frozen == [True]:
            assert self.hung_up.shutdown.called
            return {"7"} if self.early else {"7", "8"}
        return {"8"} if self.clock[0] < self.thawed + self.ends else set()

    def crash(self) -> str:
        return self.crashed


@pytest.mark.parametrize("ends, early, crash, replies, problem", [
    (0.1, False, "", [], None),
    (9, False, "", [], None),
    # Its next look at the client would end it at 50 s, seen or not.
    (38, False, "", [], "the login's smbd was still there 10 s after the disk was back"),
    (0.1, True, "", [], "the login's smbd did not wait for the old session"),
    (0.1, False, "PANIC (pid 8)", [], "PANIC (pid 8)"),
    # Answered, or refused before its last step: nothing waited.
    (0.1, False, "", [Reply(0, 0, 1)], "the login did not wait for the old session"),
])
def test_a_login_without_a_client_ends_with_the_old_session(monkeypatch, ends, early, crash, replies, problem):
    clock = [0.0]
    server = GoneServer(clock, ends, early, crash)
    monkeypatch.setattr(stall_clients, "time", mock.Mock(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    taps = [mock.Mock(port=1), mock.Mock(port=2, replies=replies, server=server.hung_up,
                                         sent={stall_clients.SMB2_SESSION_SETUP: 0.0})]
    waiting = iter(taps)
    monkeypatch.setattr(stall_clients, "LoginTap", lambda port: next(waiting))
    monkeypatch.setattr(stall_clients, "connect", lambda *_: (None, mock.Mock(session_id=7), "tree"))
    monkeypatch.setattr(stall_clients, "in_background", lambda *_: mock.Mock())

    assert stall_clients.run_client("gone", server, None, Path(), "") == problem

    assert server.frozen == [True, False]
    assert all(tap.close.called for tap in taps)
