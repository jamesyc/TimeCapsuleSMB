"""The host-side parts of tests/samba/durable_device.py: telling the smbd
parent's forked scavenger from its client connections, judging a durable-v2
grant, and the flows of the stopped+previous, killed+previous and late-tree
cases around what a server does with a login, of the timemachine case around the
timeout answers macOS accepts, and of the expiry case around a handle that
outlives its grant or does not."""
from __future__ import annotations

import contextlib
import errno
import io
import logging
import struct
import subprocess
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.device_ps import ps_row
from tests.samba import device_processes, durable_device, stall_clients, tdb_records
from tests.samba.durable_device import (DURABLE_TIMEOUT_SECONDS, OLD_SMBD_EXIT_SECONDS,
                                        REFUSED_RECONNECT_SECONDS, REQUESTED_TIMEOUT_MSEC,
                                        STATUS_OBJECT_NAME_NOT_FOUND, _scavengers, serves_client)
from tests.samba.links_device import Results
from tests.samba.stall_clients import STATUS_PENDING, Reply

HEADER = "USER     CMD          PID   FD MOUNT      INUM MODE         SZ|DV R/W"
# Every child of the smbd parent inherits its listeners.
LISTENERS = ("root     smbd        2871   26* internet6 stream tcp c27f77a8 *:445\n"
             "root     smbd        2871   27* internet stream tcp c27f7620 *:445")
# The scavenger, forked on NetBSD 4: the listeners and its socketpair to the parent.
SCAVENGER = "\n".join((HEADER, "root     smbd        2871   wd /             2 drwxr-xr-x     512 r", LISTENERS,
                       "root     smbd        2871   30* unix stream c285bcc0 <-> c28df100"))
# NetBSD 6 prints no kernel addresses and the IPv6 wildcard in brackets.
NETBSD6_SCAVENGER = "\n".join((HEADER, "root     smbd        3487   26* internet6 stream tcp [*]:445",
                               "root     smbd        3487   27* internet stream tcp *:445",
                               "root     smbd        3487   30* unix stream  <-> 8e58c090"))
# A client's smbd prints the device's end first on NetBSD 4 and the Mac's on NetBSD 6.
NETBSD4_CLIENT = "\n".join((HEADER, LISTENERS, "root     smbd        3994   29* unix stream c28df100 <-> c285bcc0",
                            "root     smbd        3994   30* internet stream tcp c27f7000 "
                            "192.168.1.10:445 <-> 192.168.1.170:54823"))
NETBSD6_CLIENT = "\n".join((HEADER,
                            "root     smbd        4135    5* unix dgram  <-> /mnt/Memory/samba4/private/msg.sock/4135",
                            "root     smbd        4135   30* internet stream tcp 192.168.1.170:54827 <-> "
                            "192.168.1.218:445"))


class ServesClientTest(unittest.TestCase):
    def test_a_connected_tcp_socket_in_either_endpoint_order_serves_a_client(self) -> None:
        self.assertTrue(serves_client(NETBSD4_CLIENT))
        self.assertTrue(serves_client(NETBSD6_CLIENT))

    def test_inherited_listeners_and_unix_sockets_serve_no_client(self) -> None:
        self.assertFalse(serves_client(SCAVENGER))
        self.assertFalse(serves_client(NETBSD6_SCAVENGER))
        self.assertFalse(serves_client("\n".join((HEADER,
            "root     smbd        4135    5* unix dgram  <-> /mnt/Memory/samba4/private/msg.sock/4135"))))

    def test_a_process_that_exited_serves_no_client(self) -> None:
        self.assertFalse(serves_client(""))


class PreviousSessionTest(unittest.TestCase):
    def test_overlapping_threads_each_name_their_own_session(self) -> None:
        # stall_clients.py plays two clients at once, each logged in for minutes.
        import smbprotocol.session as session_module

        def previous() -> int:
            return session_module.SMB2SessionSetupRequest()["previous_session_id"].get_value()

        seen: dict[int, list[int]] = {11: [], 22: []}
        both_inside, first_left = threading.Barrier(2, timeout=60), threading.Event()

        def client(session_id: int) -> None:
            with durable_device._previous_session(session_id):
                both_inside.wait()
                seen[session_id].append(previous())
                if session_id == 22:
                    first_left.wait(60)
                    seen[session_id].append(previous())
            if session_id == 11:
                first_left.set()
            seen[session_id].append(previous())

        threads = [threading.Thread(target=client, args=(session_id,)) for session_id in seen]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        self.assertEqual(seen, {11: [11, 0], 22: [22, 22, 0]})
        self.assertEqual(previous(), 0)


class FakeDevice:
    """The smbd parent's children over time: each ps advances to the next
    entry of `polls` (the last one repeats), mapping each child to its fstat."""

    def __init__(self, polls: list[dict[int, str]]) -> None:
        self.polls = polls
        self.now: dict[int, str] = {}

    def sh(self, command: str, *, check: bool = True) -> str:
        if command == device_processes.COMMAND:
            self.now = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            # Children asleep on the disk among them.
            rows = [ps_row(146, "service", "service: role=manager", pgid=2), ps_row(457, "smbd", ppid=146)]
            return "\n".join(rows + [ps_row(pid, "smbd", ppid=457, pgid=457, stat="D") for pid in self.now]) + "\n"
        pid = int(command.rsplit(None, 1)[1])
        return self.now.get(pid, "")


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class ScavengersTest(unittest.TestCase):
    def find(self, polls: list[dict[int, str]], old: list[int]) -> tuple[list[int], float]:
        clock = Clock()
        return _scavengers(FakeDevice(polls), old, clock=clock, sleep=clock.sleep), clock.now

    def test_waits_for_the_reset_smbd_to_exit_before_counting(self) -> None:
        # The reset connection's smbd serves no client while it closes its
        # files; it is not the scavenger, even before the parent forks one.
        polls = [{3994: SCAVENGER}, {3994: SCAVENGER, 2871: SCAVENGER}, {2871: SCAVENGER, 4135: NETBSD6_CLIENT}]
        self.assertEqual(self.find(polls, [3994]), ([2871], 2))

    def test_waits_until_only_one_child_serves_no_client(self) -> None:
        # Another connection's smbd still closing alongside the scavenger.
        polls = [{2871: SCAVENGER, 5000: SCAVENGER}, {2871: SCAVENGER}]
        self.assertEqual(self.find(polls, [3994]), ([2871], 1))

    def test_finds_a_scavenger_an_earlier_case_started_at_once(self) -> None:
        self.assertEqual(self.find([{2871: SCAVENGER, 3994: NETBSD4_CLIENT}], [4200]), ([2871], 0))

    def test_gives_up_with_what_it_found_when_no_scavenger_appears(self) -> None:
        found, waited = self.find([{3994: NETBSD4_CLIENT}], [4200])
        self.assertEqual(found, [])
        self.assertEqual(waited, OLD_SMBD_EXIT_SECONDS)

    def test_gives_up_while_the_reset_smbd_never_exits(self) -> None:
        found, waited = self.find([{3994: SCAVENGER, 2871: SCAVENGER}], [3994])
        self.assertEqual(found, [])
        self.assertEqual(waited, OLD_SMBD_EXIT_SECONDS)


class StoppedDevice:
    """The smbd parent has one child per connection still up, and records the
    signals sent to them. A stopped one is resumed through sh()."""

    def __init__(self) -> None:
        self.children: list[int] = []
        self.next_pid = 3994
        self.signals: list[str] = []

    def fork(self) -> int:
        self.children.append(self.next_pid)
        self.next_pid += 1
        return self.children[-1]

    def sh(self, command: str, *, check: bool = True) -> str:
        if command.startswith("kill "):
            self.signals.append(command)
            return ""
        assert command == device_processes.COMMAND
        rows = [ps_row(146, "service", "service: role=manager", pgid=2), ps_row(457, "smbd", ppid=146)]
        rows += [ps_row(pid, "smbd", ppid=457, pgid=457) for pid in self.children]
        return "\n".join(rows) + "\n"


MAC, WINDOWS = "stopped-previous-mac.bin", "stopped-previous-windows.bin"


class StoppedClient:
    """DurableClient as the cases of a stopped smbd use it: each connection has
    a session of its own, numbered from 0x51."""

    PAYLOAD = b"durable payload stopped+previous\n"
    # What a reconnect of an open whose smbd is still stopped does first.
    waits = staticmethod(lambda: None)

    def __init__(self, device: StoppedDevice) -> None:
        self.device = device
        self.conns: list[mock.Mock] = []
        self.named: list[int] = []
        self.reconnected: list[str] = []

    def connect(self, previous_session_id: int = 0):
        self.device.fork()
        self.conns.append(mock.Mock())
        self.named.append(previous_session_id)
        return self.conns[-1], mock.Mock(session_id=0x50 + len(self.conns)), mock.Mock()

    def open_durable(self, tree, path):
        return mock.Mock(file_id=b"id"), True

    def reconnect(self, tree, path, file_id):
        name = path.rsplit("\\", 1)[-1]
        self.reconnected.append(name)
        if name == WINDOWS:
            self.waits()
        return mock.Mock(read=mock.Mock(return_value=self.PAYLOAD))


# What a server does with a login that names a session whose smbd is stopped:
# what it sends (seconds, status), and whether the last answer comes before the
# old smbd is resumed, after it, or not at all.
PENDING_EVERY_50 = [Reply(50, STATUS_PENDING, 256), Reply(100, STATUS_PENDING, 0)]
KEEPS_WAITING = ([*PENDING_EVERY_50, Reply(110, 0, 0)], "after")
ANSWERS_AT_50 = ([Reply(50, 0, 256)], "before")
ANSWERS_AT_100 = ([Reply(100, 0, 256)], "before")
SILENT_UNTIL_CLOSED = ([Reply(110, 0, 256)], "after")
NEVER_ANSWERS: tuple[list[Reply], str | None] = ([], None)
# The sessions whose smbds stopped+previous stops.
MAC_SESSION, WINDOWS_SESSION = 0x52, 0x53
AS_BUILT = {(MAC_SESSION, durable_device.SMB_3_1_1): KEEPS_WAITING,
            (MAC_SESSION, durable_device.SMB_3_0_2): ANSWERS_AT_100,
            (WINDOWS_SESSION, durable_device.SMB_3_0_2): ANSWERS_AT_50}


class PlayedLogin(durable_device.WaitingLogin):
    """A WaitingLogin whose relay saw what `server` says for the session it
    names and its dialect."""

    server: dict[tuple[int, int], tuple[list[Reply], str | None]]
    smbd_leaves = True
    made: list[PlayedLogin]

    def __init__(self, client, previous_session_id: int, dialect: int = durable_device.SMB_3_1_1) -> None:
        self.device = client.device
        self.pid = self.device.fork()
        replies, self.when = self.server[previous_session_id, dialect]
        self.tap = types.SimpleNamespace(replies=replies)
        self.conn = self.tree = mock.Mock() if self.when else None
        self.started = time.monotonic()
        self.closed = False
        self.made.append(self)

    def finish(self, seconds: float) -> None:
        self.finished = time.monotonic()

    def answered_at(self) -> float | None:
        return {None: None, "before": self.started - 1, "after": time.monotonic()}[self.when]

    def hang_up(self) -> None:
        if self.smbd_leaves:
            self.device.children.remove(self.pid)

    def close(self) -> None:
        self.closed = True


class ResumeWhenJoined:
    """threading.Timer for a case that waits for its timer: no real time runs."""

    def __init__(self, seconds: float, call) -> None:
        self.call = call
        StoppedClient.waits = staticmethod(self.join)

    def start(self) -> None:
        pass

    def join(self) -> None:
        call, self.call = self.call, lambda: None
        call()

    def cancel(self) -> None:
        pass


class StoppedPreviousTest(unittest.TestCase):
    LEAVES = "stopped+previous: a waiting login's smbd ends once its client hangs up"
    OLD_WINDOWS = "stopped+previous: a Windows 8.1 login is answered while the old smbd is stopped"
    DEFERRED = "stopped+previous: its reconnect waits for the old smbd, then takes the open over"
    OLD_MAC = "stopped+previous: an old Mac's login is answered later, while the old smbd is stopped"
    NEW_MAC = "stopped+previous: a new Mac's login is kept waiting until the old smbd runs again"

    def setUp(self) -> None:
        self.addCleanup(setattr, StoppedClient, "waits", staticmethod(lambda: None))

    def run_case(self, server=None, *, smbd_leaves: bool = True, defers: bool = True) -> tuple[list[str], StoppedClient]:
        device = StoppedDevice()
        client = StoppedClient(device)
        if not defers:
            client.waits = lambda: None
        results = Results()
        logins: list[PlayedLogin] = []
        login = type("Login", (PlayedLogin,), {"server": AS_BUILT | (server or {}), "smbd_leaves": smbd_leaves,
                                               "made": logins})
        said_mac: list[int] = []
        with mock.patch.object(durable_device, "DurableClient", lambda _device: client), \
                mock.patch.object(durable_device, "WaitingLogin", login), \
                mock.patch.object(durable_device, "PREVIOUS_TICK_SECONDS", 0), \
                mock.patch.object(stall_clients, "say_it_is_a_mac", lambda _tree: said_mac.append(len(client.conns))), \
                mock.patch.object(durable_device, "threading", types.SimpleNamespace(Timer=ResumeWhenJoined)):
            durable_device.stopped_previous_case(results, device)
        # Only the first session says so; the one after it names that one.
        self.assertEqual((said_mac, client.named), ([1], [0, 0x51, 0]))
        self.assertEqual(device.signals[0], "kill -STOP 3995 3996")
        self.assertIn("kill -CONT 3995 3996", device.signals[1:])
        for conn in client.conns:
            conn.disconnect.assert_called_once_with(close=False)
        self.assertEqual([login.closed for login in logins], [True] * 4)
        self.assertEqual(results.passed + len(results.failed), 8 - (self.OLD_WINDOWS in results.failed)
                         - (MAC not in client.reconnected))
        return results.failed, client

    def test_each_client_gets_the_wait_it_can_bear(self) -> None:
        failed, client = self.run_case()

        self.assertEqual(failed, [])
        self.assertEqual(client.reconnected, [WINDOWS, MAC])

    def test_an_early_answer_fails_a_new_mac(self) -> None:
        # Its tree connect or first open then waits for the same disk. The login
        # that hangs up is made the same way: one that was never seen to wait
        # proves nothing about the end of its smbd.
        self.assertEqual(self.run_case({(MAC_SESSION, durable_device.SMB_3_1_1): ANSWERS_AT_50})[0],
                         [self.LEAVES, self.NEW_MAC])

    def test_silence_past_windows_limit_fails_a_new_mac(self) -> None:
        self.assertEqual(self.run_case({(MAC_SESSION, durable_device.SMB_3_1_1): SILENT_UNTIL_CLOSED})[0],
                         [self.LEAVES, self.NEW_MAC])

    def test_an_old_mac_must_get_no_pending_and_an_answer_in_time(self) -> None:
        for answer in (KEEPS_WAITING, SILENT_UNTIL_CLOSED):
            self.assertEqual(self.run_case({(MAC_SESSION, durable_device.SMB_3_0_2): answer})[0], [self.OLD_MAC])

    def test_an_old_mac_the_server_took_for_windows_fails(self) -> None:
        # The mark of its first session did not reach the next login.
        self.assertEqual(self.run_case({(MAC_SESSION, durable_device.SMB_3_0_2): ANSWERS_AT_50})[0], [self.OLD_MAC])

    def test_an_old_windows_pc_kept_waiting_like_a_mac_fails(self) -> None:
        failed, client = self.run_case({(WINDOWS_SESSION, durable_device.SMB_3_0_2): ANSWERS_AT_100})

        self.assertEqual(failed, [self.OLD_WINDOWS])
        self.assertEqual(client.reconnected, [MAC])

    def test_a_reconnect_that_did_not_wait_for_the_old_smbd_fails(self) -> None:
        self.assertEqual(self.run_case(defers=False)[0], [self.DEFERRED])

    def test_logins_that_are_never_answered_fail_and_let_the_suite_go_on(self) -> None:
        failed, client = self.run_case(dict.fromkeys(AS_BUILT, NEVER_ANSWERS))

        self.assertEqual(failed, [self.LEAVES, self.OLD_WINDOWS, self.OLD_MAC, self.NEW_MAC])
        self.assertEqual(client.reconnected, [])

    def test_an_smbd_that_outlives_its_client_fails(self) -> None:
        self.assertEqual(self.run_case(smbd_leaves=False)[0], [self.LEAVES])


class KilledPreviousTest(unittest.TestCase):
    def run_case(self, *, waits: bool, goes_on: bool) -> Results:
        device = StoppedDevice()
        client = StoppedClient(device)
        results = Results()

        class Login:
            def __init__(self, _client, previous_session_id: int) -> None:
                assert previous_session_id == 0x51
                self.tree = None

            def finish(self, seconds: float) -> None:
                if not waits or (goes_on and "kill -KILL 3994" in device.signals):
                    self.tree = mock.Mock()

            def answered_at(self) -> float | None:
                return None if self.tree is None else 1.0

            def close(self) -> None:
                pass

        with mock.patch.object(durable_device, "DurableClient", lambda _device: client), \
                mock.patch.object(durable_device, "WaitingLogin", Login):
            durable_device.killed_previous_case(results, device)
        self.assertEqual(device.signals[:2], ["kill -STOP 3994", "kill -KILL 3994"])
        return results

    def test_the_login_goes_on_when_the_smbd_it_waits_for_dies(self) -> None:
        self.assertEqual(self.run_case(waits=True, goes_on=True).failed, [])

    def test_a_login_that_does_not_notice_fails(self) -> None:
        self.assertEqual(self.run_case(waits=True, goes_on=False).failed,
                         ["killed+previous: the login goes on once that smbd is killed"])

    def test_a_login_that_never_waited_proves_nothing(self) -> None:
        self.assertEqual(self.run_case(waits=False, goes_on=True).failed,
                         ["killed+previous: the login waits for the stopped smbd"])


class SimulatedTime:
    """The time module for a case that only waits."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.now += seconds


class IdleCheckedConn:
    """A connection to an smbd that looks for a tree every 60 s and ends the
    connection if there is none, unless `spares` says to leave it this time."""

    def __init__(self, clock: SimulatedTime, spares) -> None:
        self.clock, self.spares, self.made = clock, spares, clock.now
        self.login = self.tree = None
        self._t_worker = types.SimpleNamespace(is_alive=self.up)
        self.disconnect = mock.Mock()

    def up(self) -> bool:
        checks = int((self.clock.now - self.made) // 60)
        for check in (self.made + 60 * n for n in range(1, checks + 1)):
            has_tree = self.tree is not None and self.tree <= check
            if not has_tree and not self.spares(self.login, check):
                return False
        return True


class LateTreeTest(unittest.TestCase):
    SPARED = "late-tree: a check between the login and its first tree connect spares the connection"
    ENDED = "late-tree: the next check ends a connection that still has no tree"

    def run_case(self, spares) -> Results:
        clock = SimulatedTime()
        conns: list[IdleCheckedConn] = []

        class Client:
            def __init__(self, _device) -> None:
                pass

            def negotiate(self):
                conns.append(IdleCheckedConn(clock, spares))
                return conns[-1]

            def login(self, conn):
                assert conn.up()
                conn.login = clock.now
                return conn

            def connect_tree(self, conn):
                if not conn.up():
                    raise ConnectionError("the server closed the connection")
                conn.tree = clock.now
                return mock.Mock()

        results = Results()
        with mock.patch.object(durable_device, "DurableClient", Client), \
                mock.patch.object(durable_device, "time", clock):
            durable_device.late_tree_case(results, mock.Mock())
        self.assertEqual(len(conns), 2)
        for conn in conns:
            conn.disconnect.assert_called_once_with(close=False)
        return results

    def test_one_check_after_a_login_is_skipped(self) -> None:
        results = self.run_case(lambda login, check: login is not None and check - 60 <= login < check)

        self.assertEqual((results.passed, results.failed), (2, []))

    def test_a_server_that_spares_nobody_fails(self) -> None:
        self.assertEqual(self.run_case(lambda login, check: False).failed, [self.SPARED, self.ENDED])

    def test_a_server_that_keeps_idle_connections_for_good_fails(self) -> None:
        self.assertEqual(self.run_case(lambda login, check: True).failed, [self.ENDED])


class SMB2CreateDurableHandleResponseV2(dict):
    """Named like smbprotocol's durable-v2 answer, which open_durable matches by name."""


def durable_answer(timeout_msec: int) -> SMB2CreateDurableHandleResponseV2:
    return SMB2CreateDurableHandleResponseV2(timeout=mock.Mock(get_value=mock.Mock(return_value=timeout_msec)))


class OpenDurableTest(unittest.TestCase):
    def open_answered(self, answer: list, *args) -> tuple[bool, int]:
        """open_durable(tree, path, *args) against a server answering `answer`;
        return whether it counts as granted and the timeout it asked for."""
        sent: dict[str, list] = {}

        class AnsweringOpen:
            def __init__(self, tree, path) -> None:
                pass

            def create(self, *create_args, create_contexts, **kwargs):
                sent["contexts"] = create_contexts
                return answer

        with mock.patch("smbprotocol.open.Open", AnsweringOpen):
            _, granted = durable_device.DurableClient(mock.Mock()).open_durable(mock.Mock(), "f.bin", *args)
        request = next(c["buffer_data"].get_value() for c in sent["contexts"]
                       if c["buffer_name"].get_value() == b"DH2Q")
        return granted, int.from_bytes(request[:4], "little")

    def test_a_default_open_asks_for_time_machines_30_s_and_needs_exactly_that(self) -> None:
        self.assertEqual(self.open_answered([durable_answer(30_000)]), (True, 30_000))
        # 3.4.0 answered 300 s whatever was asked, which macOS refuses.
        self.assertEqual(self.open_answered([durable_answer(300_000)]), (False, 30_000))

    def test_a_request_is_judged_against_the_grant_its_case_expects(self) -> None:
        self.assertEqual(self.open_answered([durable_answer(60_000)], 0, 60_000), (True, 0))
        self.assertEqual(self.open_answered([durable_answer(0)], 0, 60_000), (False, 0))
        self.assertEqual(self.open_answered([durable_answer(300_000)], 600_000, 300_000), (True, 600_000))

    def test_an_open_without_a_durable_answer_is_not_granted(self) -> None:
        self.assertEqual(self.open_answered([]), (False, 30_000))
        self.assertEqual(self.open_answered(None), (False, 30_000))


TIME_MACHINE_FILE = f"{durable_device.TEST_DIR}\\time-machine.bin"
TIME_MACHINE_CHECKS = [f"timemachine: a {seconds} s reconnect timeout is granted as asked"
                       for seconds in (30, 60, 120, 180)]


class TimeMachineCaseTest(unittest.TestCase):
    """time_machine_case through the real open_durable, against a server whose
    durable-v2 answer to a request for N ms is answer(N).

    macOS sets Time Machine's reconnect timeout by asking for it in a
    durable-v2 open and fails the setting with E2BIG unless the answer is
    exactly the value it asked for; after 30, 60, 120 and 180 s all fail, Time
    Machine cannot use the disk. These tests pin that every one of those
    values must come back unchanged, so a server answering anything else,
    longer or shorter, fails the case."""

    def run_case(self, answer) -> tuple[Results, list[tuple[str, int]], list[str]]:
        requests: list[tuple[str, int]] = []
        closes: list[str] = []

        class ServerOpen:
            def __init__(self, tree, path: str) -> None:
                self.path = path

            def create(self, *args, create_contexts, **kwargs):
                data = next(c["buffer_data"].get_value() for c in create_contexts
                            if c["buffer_name"].get_value() == b"DH2Q")
                requested = int.from_bytes(data[:4], "little")
                requests.append((self.path, requested))
                return [durable_answer(answer(requested))]

            def close(self) -> None:
                closes.append(self.path)

        conn = mock.Mock()
        results = Results()
        with mock.patch.object(durable_device.DurableClient, "connect",
                               return_value=(conn, mock.Mock(), mock.Mock())), \
                mock.patch("smbprotocol.open.Open", ServerOpen), \
                contextlib.redirect_stdout(io.StringIO()):
            durable_device.time_machine_case(results, mock.Mock())
        conn.disconnect.assert_called_once()
        return results, requests, closes

    def test_each_timeout_time_machine_tries_is_granted_exactly_as_asked(self) -> None:
        # 0024 answers the request itself (it keeps the handle 300 s anyway).
        results, requests, closes = self.run_case(lambda requested: requested)

        self.assertEqual(results.failed, [])
        self.assertEqual(results.passed, 4)
        self.assertEqual(requests, [(TIME_MACHINE_FILE, 30_000), (TIME_MACHINE_FILE, 60_000),
                                    (TIME_MACHINE_FILE, 120_000), (TIME_MACHINE_FILE, 180_000)])
        # Each attempt closes its handle before the next opens the same file,
        # since one lease key serves one file.
        self.assertEqual(closes, [TIME_MACHINE_FILE] * 4)

    def test_a_fixed_300_s_answer_fails_every_attempt(self) -> None:
        # Longer than asked is no better: macOS compares for equality, so
        # Time Machine runs out of values and gives up on the disk.
        results, requests, closes = self.run_case(lambda requested: 300_000)

        self.assertEqual(results.failed, TIME_MACHINE_CHECKS)
        self.assertEqual(results.passed, 0)
        self.assertEqual(len(requests), 4)
        self.assertEqual(closes, [TIME_MACHINE_FILE] * 4)

    def test_each_attempt_is_judged_on_its_own_answer(self) -> None:
        # A server capping grants at 60 s gets the first two right and still
        # fails Time Machine's 120 and 180 s.
        results, _, _ = self.run_case(lambda requested: min(requested, 60_000))

        self.assertEqual(results.failed, TIME_MACHINE_CHECKS[2:])
        self.assertEqual(results.passed, 2)


EXPIRY_PAYLOAD = b"durable payload expiry\n"
KEPT_CHECK = "expiry: the kept handle reconnects after twice its granted timeout"
REFUSED_CHECK = "expiry: the handle refused until it expired no longer reconnects"


class FakeClock:
    """time as expiry_case uses it: sleeping moves the clock, nothing else does."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class ResponseError(Exception):
    """Stands in for smbprotocol's SMBResponseException, which needs a whole header."""

    def __init__(self, status: int) -> None:
        super().__init__(hex(status))
        self.status = status


class FileOpen:
    """smbprotocol's Open for the probe and the exclusive open, which find the file free."""

    def __init__(self, tree, path) -> None:
        pass

    def create(self, *args, **kwargs) -> None:
        pass

    def read(self, offset: int, length: int) -> bytes:
        return EXPIRY_PAYLOAD

    def close(self) -> None:
        pass


class ExpiryClient:
    """DurableClient as expiry_case uses it. Each reconnect with its own lease
    key is recorded with the clock's time and expires the handle from its server
    disconnect time. One with another key is refused, or taken with `any_key`;
    with `restarts` the refusal restarts the retention, as before bug 16390 was
    fixed."""

    def __init__(self, clock: FakeClock, retention: float = DURABLE_TIMEOUT_SECONDS,
                 restarts: bool = False, any_key: bool = False) -> None:
        self.clock, self.retention = clock, retention
        self.restarts, self.any_key = restarts, any_key
        self.lease_key = self.own_key = b"own lease key"
        self.refusals: list[float] = []
        self.disconnected_at: float | None = None
        self.conns: list[mock.Mock] = []
        self.reconnects: list[float] = []

    def connect(self):
        conn = mock.Mock()
        self.conns.append(conn)
        return conn, mock.Mock(), mock.Mock()

    def open_durable(self, tree, path):
        return mock.Mock(file_id=b"id"), True

    def reconnect(self, tree, path, file_id):
        if self.lease_key != self.own_key and not self.any_key:
            self.refusals.append(self.clock.now)
            if self.restarts:
                self.disconnected_at = self.clock.now
            raise ResponseError(STATUS_OBJECT_NAME_NOT_FOUND)
        self.reconnects.append(self.clock.now)
        if self.disconnected_at is not None and self.clock.now >= self.disconnected_at + self.retention:
            raise ResponseError(STATUS_OBJECT_NAME_NOT_FOUND)
        return mock.Mock(read=mock.Mock(return_value=EXPIRY_PAYLOAD))


class ExpiryDevice:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.commands: list[tuple[float, str]] = []

    def sh(self, command: str, *, check: bool = True) -> str:
        self.commands.append((self.clock.now, command))
        return ""


class ExpiryCaseTest(unittest.TestCase):
    def run_case(self, exit_seconds: float = 0, retention: float = DURABLE_TIMEOUT_SECONDS, **refusing):
        """Run expiry_case; the reset connections' smbds take exit_seconds to
        exit before the scavenger is found. refusing: how the server answers
        another lease key (ExpiryClient)."""
        clock = FakeClock()
        device = ExpiryDevice(clock)
        client = ExpiryClient(clock, retention)
        keeper = ExpiryClient(clock, retention)
        self.refused = ExpiryClient(clock, retention, **refusing)
        clients = iter((client, keeper, self.refused, ExpiryClient(clock), ExpiryClient(clock)))
        resets: list[float] = []

        def scavengers(_device, old):
            self.assertEqual(old, [3994, 3995, 3996])
            clock.now += exit_seconds
            client.disconnected_at = keeper.disconnected_at = self.refused.disconnected_at = clock.now
            return [4100]

        results = Results()
        with mock.patch.object(durable_device, "time", clock), \
                mock.patch.object(durable_device, "DurableClient", lambda _device: next(clients)), \
                mock.patch.object(durable_device, "_smbd_children", side_effect=[[457], [457, 3994, 3995, 3996]]), \
                mock.patch.object(durable_device, "_reset", lambda conn: resets.append(clock.now)), \
                mock.patch.object(durable_device, "_scavengers", scavengers), \
                mock.patch("smbprotocol.open.Open", FileOpen), \
                mock.patch("smbprotocol.exceptions.SMBResponseException", ResponseError), \
                contextlib.redirect_stdout(io.StringIO()):
            durable_device.expiry_case(results, device)
        self.assertEqual(len(resets), 3)
        resumed_at = next(at for at, command in device.commands if command == "kill -CONT 4100")
        return results, client, keeper, resets[-1], resumed_at

    def test_the_kept_handle_reconnects_after_its_grant_and_the_other_expires_at_300_s(self) -> None:
        results, client, keeper, reset_at, _ = self.run_case()

        self.assertEqual(results.failed, [])
        self.assertEqual(results.passed, 10)
        self.assertEqual(keeper.reconnects, [reset_at + 2 * REQUESTED_TIMEOUT_MSEC / 1000])
        self.assertEqual(client.reconnects, [reset_at + DURABLE_TIMEOUT_SECONDS + 20])
        keeper.conns[1].disconnect.assert_called()

    def test_a_scavenger_resumed_late_gets_time_to_catch_up_before_the_kept_reconnect(self) -> None:
        # The old smbds exit 100 s after the reset, past twice the 30 s grant:
        # reconnecting right away would race the resumed scavenger.
        results, client, keeper, reset_at, resumed_at = self.run_case(exit_seconds=100)

        self.assertEqual(results.failed, [])
        self.assertEqual(resumed_at, reset_at + 100)
        self.assertEqual(keeper.reconnects, [resumed_at + 2 * REQUESTED_TIMEOUT_MSEC / 1000])
        self.assertEqual(client.reconnects, [resumed_at + DURABLE_TIMEOUT_SECONDS + 20])

    def test_a_handle_expired_at_its_grant_fails_only_the_kept_check(self) -> None:
        results, client, keeper, _, _ = self.run_case(exit_seconds=100, retention=30)

        self.assertEqual(results.failed, [KEPT_CHECK])
        self.assertEqual(results.passed, 9)
        # The expiry is still checked, and the kept handle's connection closed.
        self.assertEqual(len(client.reconnects), 1)
        keeper.conns[1].disconnect.assert_called()

    def test_fast_teardown_also_detects_retention_of_only_30_seconds(self) -> None:
        results, _, _, _, _ = self.run_case(retention=30)
        self.assertEqual(results.failed, [KEPT_CHECK])

    def test_a_handle_retained_past_the_deadline_fails_expiry(self) -> None:
        results, _, _, _, _ = self.run_case(exit_seconds=100, retention=1000)
        self.assertEqual(results.failed, [REFUSED_CHECK, "expiry: the expired handle no longer reconnects"])

    def test_reconnects_with_another_lease_key_are_sent_until_the_expiry(self) -> None:
        _, _, keeper, reset_at, _ = self.run_case()

        expired_at = reset_at + DURABLE_TIMEOUT_SECONDS + 20
        self.assertEqual(self.refused.refusals[0], keeper.reconnects[0])
        self.assertGreaterEqual(self.refused.refusals[-1], expired_at - REFUSED_RECONNECT_SECONDS)
        self.assertGreater(len(self.refused.refusals), 10)
        # The last one, with the key the open was made with.
        self.assertEqual(self.refused.reconnects, [expired_at])
        self.refused.conns[1].disconnect.assert_called()

    def test_a_refusal_that_restarts_the_timeout_fails(self) -> None:
        results, _, _, _, _ = self.run_case(restarts=True)
        self.assertEqual(results.failed, [REFUSED_CHECK])

    def test_a_reconnect_with_another_lease_key_that_is_taken_fails(self) -> None:
        results, _, _, _, _ = self.run_case(any_key=True)
        self.assertEqual(results.failed, ["expiry: every reconnect with another lease key is refused"])


GUID = b"\x11" * 16
KILLED_CHECKS = ["orphan:killed: one smbd serves the client and holds every open",
                 "orphan:killed: the dead smbd's opens, replay records and leases are released",
                 "orphan:killed: the parent logs the signal and the scavenger the release",
                 "orphan:killed: a reconnect of a released open is refused"]
SUPERSEDED_CHECKS = ["orphan:superseded: the dropped opens are disconnected and keep their leases",
                     "orphan:superseded: the new client's opens release the old leases",
                     "orphan:superseded: the new client keeps its own leases"]
OTHER_GUID = b"\x22" * 16
FAILED_CHECKS = ["orphan:failed-reconnect: the open locks its first byte",
                 "orphan:failed-reconnect: the dropped open is disconnected",
                 "orphan:failed-reconnect: the reconnect is refused",
                 "orphan:failed-reconnect: its lease is gone at once",
                 "orphan:failed-reconnect: its open stays disconnected with its own disconnect time",
                 "orphan:failed-reconnect: another client locks the same byte at once",
                 "orphan:failed-reconnect: the open and its replay record expire"]
STATUS_LOCK_NOT_GRANTED = 0xC0000055  # what a fail-at-once lock gets on the device


class OrphanLocks:
    """What /mnt/Locks holds of the client, as the device would answer
    _orphans(): the opens, their replay records and leases. Each case's
    device behaviour is a set of times on the fake clock."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.opens: list[tdb_records.Open] = []
        self.replays = self.leases = 0
        # Leases of other client GUIDs.
        self.other_leases: dict[bytes, int] = {}
        self.release_at: float | None = None
        self.commands: list[str] = []
        # The smbd each new open of the client is stored under, in turn.
        self.owner_pids = [3994]
        # A copy of /mnt/Locks that does not parse, as a failed cat gives.
        self.invalid = self.invalid_after_kill = False
        # The failed reconnect kept the open's byte-range lock.
        self.lock_conflict = False

    def sh(self, command: str, *, check: bool = True) -> str:
        self.commands.append(command)
        return ""

    def orphans(self, _device, guid, owner=None):
        if self.invalid:
            raise tdb_records.InvalidTdb("no tdb header in 0 bytes")
        if self.release_at is not None and self.clock.now >= self.release_at:
            self.opens, self.replays, self.leases = [], 0, 0
        if guid != GUID:
            return [], 0, self.other_leases.get(guid, 0)
        return ([o for o in self.opens if owner is None or o.pid == owner], self.replays, self.leases)


class OrphanClient:
    """DurableClient as orphan_case uses it; reconnects are refused."""

    def __init__(self, locks: OrphanLocks, on_reconnect=None, guid: bytes = GUID, on_open=None) -> None:
        self.client_guid = mock.Mock(bytes=guid)
        self.lease_key = self.create_guid = None
        self.locks, self.on_reconnect, self.on_open = locks, on_reconnect, on_open
        self.conns: list[mock.Mock] = []

    def connect(self, previous_session_id: int = 0):
        conn = mock.Mock()
        self.conns.append(conn)
        return conn, mock.Mock(), mock.Mock()

    def open_durable(self, tree, path):
        guid = self.client_guid.bytes
        if guid != GUID:
            # Another client: its open may drop the first client's entries.
            self.locks.other_leases[guid] = self.locks.other_leases.get(guid, 0) + 1
            if self.on_open:
                self.on_open(self.locks)
            handle = mock.Mock(file_id=b"other")
            if self.locks.lock_conflict:
                handle.lock.side_effect = ResponseError(STATUS_LOCK_NOT_GRANTED)
            return handle, True
        n = len(self.locks.opens)
        pid = self.locks.owner_pids[n % len(self.locks.owner_pids)]
        self.locks.opens.append(tdb_records.Open(n + 1, pid, 0, GUID))
        self.locks.replays += 1
        self.locks.leases += 1
        return mock.Mock(file_id=b"id%d" % n), True

    def reconnect(self, tree, path, file_id):
        if self.on_reconnect:
            self.on_reconnect()
        raise ResponseError(STATUS_OBJECT_NAME_NOT_FOUND)


class OrphanCaseTest(unittest.TestCase):
    def run_case(self, mode, *, release_after=None, logged=None, on_reset=None, on_reconnect=None, on_other_open=None,
                 setup=None, children=None):
        clock = FakeClock()
        locks = OrphanLocks(clock)
        if setup:
            setup(locks)
        client = OrphanClient(locks, on_reconnect and (lambda: on_reconnect(locks)))
        clients = iter([client, OrphanClient(locks, guid=OTHER_GUID, on_open=on_other_open)])

        def kill_or_sh(command, *, check=True):
            locks.sh(command)
            if command == "kill -9 3994" and release_after is not None:
                locks.release_at = clock.now + release_after
            if command.startswith("kill -9 ") and locks.invalid_after_kill:
                locks.invalid = True
            # fstat's output names the process; serves_client is faked on it.
            return command if command.startswith("/usr/bin/fstat -p ") else ""

        locks_device = mock.Mock(root="/Volumes/dk2/Share", sh=kill_or_sh)
        # 3994 serves this client; a scavenger forked meanwhile (4100) does not.
        children = children or [[457], [457, 3994, 4100]]
        results = Results()
        with mock.patch.object(durable_device, "time", clock), \
                mock.patch.object(durable_device, "DurableClient", lambda _device: next(clients)), \
                mock.patch.object(durable_device, "_smbd_children", side_effect=children), \
                mock.patch.object(durable_device, "serves_client", lambda fstat: "3994" in fstat), \
                mock.patch.object(durable_device, "_orphans", locks.orphans), \
                mock.patch.object(durable_device, "_smbd_log", return_value=("log.smbd", 100)), \
                mock.patch.object(durable_device, "_smbd_log_since", return_value=logged or ""), \
                mock.patch.object(durable_device, "_reset", lambda conn: on_reset(locks, clock)), \
                mock.patch("smbprotocol.exceptions.SMBResponseException", ResponseError), \
                contextlib.redirect_stdout(io.StringIO()):
            durable_device.orphan_case(results, locks_device, mode)
        return results, locks, client, clock

    LOGGED = "child 3994 ended by signal 9\n... removed 20 opens left by exited smbds\n"

    def test_killed_smbd_released_at_once_passes(self) -> None:
        results, locks, client, _ = self.run_case("killed", release_after=5, logged=self.LOGGED)
        self.assertEqual(results.failed, [])
        self.assertEqual(results.passed, len(KILLED_CHECKS))
        self.assertIn("kill -9 3994", locks.commands)
        for conn in client.conns:
            conn.disconnect.assert_called()

    def test_killed_smbd_records_that_stay_fail_the_release(self) -> None:
        # Before 0077 nothing releases them: the 60 s wait runs out.
        results, _, _, clock = self.run_case("killed", logged=self.LOGGED)
        self.assertEqual(results.failed, [KILLED_CHECKS[1]])
        self.assertGreaterEqual(clock.now - 1000, durable_device.ORPHAN_RELEASE_SECONDS)

    def assert_no_kill(self, locks) -> None:
        self.assertFalse([c for c in locks.commands if c.startswith("kill")])

    def test_killed_opens_stored_under_two_smbds_send_no_kill(self) -> None:
        results, locks, _, _ = self.run_case("killed", release_after=5, logged=self.LOGGED,
                                             setup=lambda locks: setattr(locks, "owner_pids", [3994, 4001]))
        self.assertEqual(results.failed, [KILLED_CHECKS[0]])
        self.assert_no_kill(locks)

    def test_killed_owner_that_started_no_client_connection_is_not_killed(self) -> None:
        # Another client's smbd (100) appeared between the snapshots; the
        # client's own records name 3994, which is not among them.
        results, locks, _, _ = self.run_case("killed", release_after=5, logged=self.LOGGED,
                                             children=[[457], [457, 100, 4100]])
        self.assertEqual(results.failed, [KILLED_CHECKS[0]])
        self.assert_no_kill(locks)
        self.assertNotIn("kill -9 100", locks.commands)

    def test_killed_unreadable_open_records_send_no_kill(self) -> None:
        results, locks, _, _ = self.run_case("killed", release_after=5, logged=self.LOGGED,
                                             setup=lambda locks: setattr(locks, "invalid", True))
        self.assertEqual(results.failed, [KILLED_CHECKS[0]])
        self.assert_no_kill(locks)

    def test_killed_copies_that_stop_parsing_never_count_as_released(self) -> None:
        # An empty or cut-short cat would otherwise read as "no records".
        results, locks, _, clock = self.run_case("killed", logged=self.LOGGED,
                                                 setup=lambda locks: setattr(locks, "invalid_after_kill", True))
        self.assertIn("kill -9 3994", locks.commands)
        self.assertIn(KILLED_CHECKS[1], results.failed)
        self.assertGreaterEqual(clock.now - 1000, durable_device.ORPHAN_RELEASE_SECONDS)

    def test_killed_smbd_released_without_its_log_lines_fails_the_log_check(self) -> None:
        results, _, _, _ = self.run_case("killed", release_after=5, logged="removed 20 opens left by exited smbds\n")
        self.assertEqual(results.failed, [KILLED_CHECKS[2]])

    def superseded(self, *, released=True, own_kept=True, leases_at_reset=None):
        """The reset leaves the 5 opens disconnected with their leases (or
        leases_at_reset of them); each of the new client's opens releases
        the old leases or not, and keeps its own or not."""
        n = durable_device.ORPHAN_SUPERSEDED_OPENS

        def reset(locks, clock):
            locks.opens = [tdb_records.Open(i + 1, tdb_records.DISCONNECTED_PID, 2000, GUID) for i in range(n)]
            if leases_at_reset is not None:
                locks.leases = leases_at_reset

        def other_open(locks):
            if released:
                locks.leases = 0
            if not own_kept:
                locks.other_leases[OTHER_GUID] = 0

        return self.run_case("superseded", on_reset=reset, on_other_open=other_open)

    def test_superseded_leases_released_with_the_dropped_entries_pass(self) -> None:
        results, locks, client, _ = self.superseded()
        self.assertEqual(results.failed, [])
        self.assertEqual(results.passed, len(SUPERSEDED_CHECKS))
        self.assertEqual(locks.other_leases[OTHER_GUID], durable_device.ORPHAN_SUPERSEDED_OPENS)
        client.conns[0].disconnect.assert_called()

    def test_superseded_leases_that_stay_fail_after_the_release_wait(self) -> None:
        # Before 0081 the dropped entries' leases stayed in leases.tdb for good.
        results, _, _, clock = self.superseded(released=False)
        self.assertEqual(results.failed, [SUPERSEDED_CHECKS[1]])
        self.assertGreaterEqual(clock.now - 1000, durable_device.ORPHAN_RELEASE_SECONDS)

    def test_superseded_release_that_takes_the_new_clients_leases_fails(self) -> None:
        results, _, _, _ = self.superseded(own_kept=False)
        self.assertEqual(results.failed, [SUPERSEDED_CHECKS[2]])

    def test_superseded_leases_gone_before_the_new_client_fail_the_setup_check(self) -> None:
        # Nothing would show a lease kept by the dropped entries.
        results, _, _, _ = self.superseded(leases_at_reset=0)
        self.assertEqual(results.failed, [SUPERSEDED_CHECKS[0]])

    def failed_reconnect(self, *, lease_kept=False, time_after=None, expires=True, lock_kept=False):
        """The dropped open is disconnected at 2000 (NTTIME units are
        irrelevant here); the failed reconnect then leaves its lease or not
        and stores time_after; the open expires 300 s after the reset."""
        def reset(locks, clock):
            locks.opens = [tdb_records.Open(1, tdb_records.DISCONNECTED_PID, 2000, GUID)]
            if expires:
                locks.release_at = clock.now + DURABLE_TIMEOUT_SECONDS

        def reconnect(locks):
            if not lease_kept:
                locks.leases = 0
            if time_after is not None:
                locks.opens = [tdb_records.Open(1, tdb_records.DISCONNECTED_PID, time_after, GUID)]

        def setup(locks):
            locks.lock_conflict = lock_kept

        return self.run_case("failed-reconnect", on_reset=reset, on_reconnect=reconnect, setup=setup)

    def test_failed_reconnect_that_keeps_its_time_and_drops_its_lease_passes(self) -> None:
        results, locks, _, _ = self.failed_reconnect()
        self.assertEqual(results.failed, [])
        self.assertEqual(results.passed, len(FAILED_CHECKS))
        self.assertIn("echo grown >> /Volumes/dk2/Share/__tc_durable_test__/orphan-failed.bin", locks.commands)

    def test_a_lease_kept_after_the_failed_reconnect_fails_its_check(self) -> None:
        results, _, _, _ = self.failed_reconnect(lease_kept=True)
        self.assertEqual(results.failed, [FAILED_CHECKS[3]])

    def test_an_open_stored_with_disconnect_time_0_fails_its_check(self) -> None:
        # Before 0082 the failed reconnect's TALLOC_FREE stored it with 0.
        results, _, _, _ = self.failed_reconnect(time_after=0)
        self.assertEqual(results.failed, [FAILED_CHECKS[4]])

    def test_a_lock_kept_by_the_failed_reconnect_fails_the_other_clients_check(self) -> None:
        # Before 0082 the reconnecting smbd kept the lock it took over.
        results, _, _, _ = self.failed_reconnect(lock_kept=True)
        self.assertEqual(results.failed, [FAILED_CHECKS[5]])

    def test_an_open_that_never_expires_fails_after_the_durable_timeout(self) -> None:
        results, _, _, clock = self.failed_reconnect(expires=False)
        self.assertEqual(results.failed, [FAILED_CHECKS[6]])
        self.assertGreaterEqual(clock.now - 1000, DURABLE_TIMEOUT_SECONDS)



class ShortWriteHelpersTest(unittest.TestCase):
    """The pieces the short-WRITE cases build their streams and checks from."""

    @staticmethod
    def frame(payload: bytes) -> bytes:
        return len(payload).to_bytes(4, "big") + payload

    def test_a_server_reading_the_writes_length_takes_the_cut_bytes_from_what_follows(self) -> None:
        write = self.frame(b"W" * 64 + b"B" * 48 + b"D" * 1000)
        following = self.frame(b"E" * 70) + self.frame(b"C" * 200)
        for cut in (1, 74, 75, len(following)):
            stream = durable_device._short_stream(write, following, cut)
            length = int.from_bytes(stream[:4], "big")
            self.assertEqual(stream[4:4 + length], write[4:-cut] + following[:cut])
            self.assertEqual(stream[4 + length:], following[cut:])

    def test_a_cut_beyond_what_follows_or_into_the_writes_fixed_part_is_refused(self) -> None:
        write = self.frame(b"W" * 64 + b"B" * 48 + b"D" * 100)
        following = self.frame(b"E" * 70)
        for cut in (0, len(following) + 1):
            with self.assertRaises(ValueError):
                durable_device._short_stream(write, following, cut)
        with self.assertRaises(ValueError):
            durable_device._short_stream(write, b"X" * 500, 101)
        durable_device._short_stream(write, b"X" * 500, 100)

    def test_capture_keeps_the_frames_and_restores_the_transport(self) -> None:
        sent = []
        conn = mock.Mock()
        conn.transport.send = sent.append
        real = conn.transport.send

        def send():
            conn.transport.send(b"abc")
            conn.transport.send(b"de")
            return "request"

        self.assertEqual(durable_device._capture(conn, send), ("request", b"\0\0\0\x03abc\0\0\0\x02de"))
        self.assertEqual(sent, [])
        self.assertIs(conn.transport.send, real)

        def fails():
            raise RuntimeError("no")

        with self.assertRaises(RuntimeError):
            durable_device._capture(conn, fails)
        self.assertIs(conn.transport.send, real)

    def test_the_end_is_timed_from_start_and_missing_after_the_limit(self) -> None:
        clock = [100.0]

        def sleep(seconds):
            clock[0] += seconds

        conn = mock.Mock()
        conn._t_worker.is_alive.side_effect = [True, True, True, False]
        with mock.patch.object(durable_device.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(durable_device.time, "sleep", sleep):
            self.assertAlmostEqual(durable_device._ended_within(conn, 99.5, 2.0), 0.8)
            conn._t_worker.is_alive.side_effect = None
            conn._t_worker.is_alive.return_value = True
            self.assertIsNone(durable_device._ended_within(conn, clock[0], 2.0))


STALE_BREAK_CHECKS = ["lease:stale-break: the holder gets a durable open",
                      "lease:stale-break: the conflicting open breaks the holder's lease",
                      "lease:stale-break: the conflicting open is granted at once"]


class SecondOpen:
    """smbprotocol's Open for the second client's CREATE, built and not sent;
    records the arguments it is created with."""

    creates: list[tuple] = []

    def __init__(self, tree, path) -> None:
        pass

    def create(self, *args, send=True):
        SecondOpen.creates.append(args)
        return ("create request",)


def answer(command: int) -> dict:
    """The part of an SMB2HeaderResponse that _is_break reads."""
    return {"command": mock.Mock(get_value=lambda: command)}


class StaleBreakCaseTest(unittest.TestCase):
    def run_case(self, *, durable: bool = True, breaks: bool = True,
                 response: dict | None = answer(durable_device.SMB2_OPLOCK_BREAK),
                 grant: Exception | None = None, holder_open=None):
        """Run stale_break_case. The holder's open is durable if durable. Once
        the second client sends its CREATE, the awaited request's event is set
        with response if breaks; that CREATE's answer raises grant, if given."""
        from smbprotocol.open import CreateDisposition, FilePipePrinterAccessMask

        clock = FakeClock()
        holder_conn, other_conn = mock.Mock(), mock.Mock()
        holder, other = mock.Mock(), mock.Mock()
        holder.connect.return_value = (holder_conn, mock.Mock(session_id=5), mock.Mock())
        holder.open_durable.side_effect = holder_open
        holder.open_durable.return_value = (mock.Mock(), durable)
        other.connect.return_value = (other_conn, mock.Mock(session_id=7), mock.Mock(tree_connect_id=3))
        sent: list[bool] = []
        events: list[str] = []
        lease_break = mock.Mock(response=None)

        def wait(seconds):
            # Set as soon as the CREATE is sent; otherwise the wait runs out.
            if not sent:
                clock.now += seconds
                return False
            lease_break.response = response
            return True

        lease_break.response_event.wait.side_effect = wait

        def awaited_break(conn, session_id):
            self.assertEqual((conn, session_id), (holder_conn, 5))
            # The break is awaited before the second client's CREATE can cause it.
            self.assertEqual(other_conn.send.call_count, 0)
            return lease_break

        def send(create, session_id, tree_id):
            self.assertEqual((create, session_id, tree_id), ("create request", 7, 3))
            if breaks:
                sent.append(True)
            return "request"

        def receive(request, timeout):
            self.assertEqual((request, timeout), ("request", durable_device.FREE_OPEN_SECONDS))
            events.append("receive")
            if grant is not None:
                raise grant

        other_conn.send.side_effect = send
        other_conn.receive.side_effect = receive
        clients = iter((holder, other))
        SecondOpen.creates = []
        results = Results()
        with mock.patch.object(durable_device, "time", clock), \
                mock.patch.object(durable_device, "DurableClient", lambda _device: next(clients)), \
                mock.patch.object(durable_device, "_awaited_break", awaited_break), \
                mock.patch.object(durable_device, "_reset", lambda conn: events.append(
                    "reset" if conn is holder_conn else "reset other")), \
                mock.patch("smbprotocol.open.Open", SecondOpen), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                durable_device.stale_break_case(results, mock.Mock())
            finally:
                holder_conn.disconnect.assert_called()
        self.assertEqual(holder.lease_state, durable_device.LEASE_RH)
        if SecondOpen.creates:
            args = SecondOpen.creates[0]
            # The second client asks to write, which the holder's read-only
            # sharing refuses, and opens without overwriting.
            self.assertTrue(args[1] & FilePipePrinterAccessMask.GENERIC_WRITE)
            self.assertEqual(args[4], CreateDisposition.FILE_OPEN_IF)
            other_conn.disconnect.assert_called()
        return results, clock, events

    def test_an_open_granted_once_the_holder_vanishes_passes(self) -> None:
        results, clock, events = self.run_case()

        self.assertEqual(results.failed, [])
        self.assertEqual(results.passed, 3)
        # The holder vanishes only after its break, before the open is answered.
        self.assertEqual(events, ["reset", "receive"])
        self.assertEqual(clock.now, 1000.0)

    def test_an_open_that_is_not_durable_stops_the_case_before_the_second_client(self) -> None:
        # The reset would close it, and the open would be granted with or
        # without 0078: a pass would prove nothing.
        results, _, events = self.run_case(durable=False)

        self.assertEqual(results.failed, STALE_BREAK_CHECKS[:1])
        self.assertEqual(results.passed, 0)
        self.assertEqual((events, SecondOpen.creates), ([], []))

    def test_an_open_still_waiting_or_refused_fails_the_grant(self) -> None:
        from smbprotocol.exceptions import SMBException

        # Before 0078 the open waits out its 70 s timeout; the answer's wait
        # gives up first.
        for grant in (SMBException("Connection timeout of 15 seconds exceeded"),
                      SMBException("STATUS_SHARING_VIOLATION")):
            with self.subTest(grant=str(grant)):
                results, _, _ = self.run_case(grant=grant)
                self.assertEqual(results.failed, STALE_BREAK_CHECKS[2:])

    def test_no_break_stops_the_case_without_dropping_the_holder(self) -> None:
        cases = {"none within the bound": dict(breaks=False),
                 "the connection closed, no answer": dict(response=None),
                 "another message": dict(response=answer(0x0D))}  # SMB2 ECHO
        for name, kwargs in cases.items():
            with self.subTest(name):
                results, _, events = self.run_case(**kwargs)
                self.assertEqual(results.failed, STALE_BREAK_CHECKS[1:2])
                self.assertEqual(results.passed, 1)
                self.assertEqual(events, [])
        # With none, it waited the whole bound.
        _, clock, _ = self.run_case(breaks=False)
        self.assertEqual(clock.now, 1000.0 + durable_device.FREE_OPEN_SECONDS)

    def test_a_failed_holder_open_closes_the_connection(self) -> None:
        with self.assertRaises(RuntimeError):
            self.run_case(holder_open=RuntimeError("refused"))


def lease_break_notification(key: bytes, current: int, new: int) -> bytes:
    """A lease break notification's body (MS-SMB2 2.2.23.2)."""
    return struct.pack("<HHI16sII12x", 44, 0, 1, key, current, new)


class LeaseBreakAcknowledgmentTest(unittest.TestCase):
    def test_it_names_the_lease_and_accepts_the_new_state(self) -> None:
        key = bytes(range(16))
        accepted = durable_device.LeaseBreakAcknowledgment(lease_break_notification(key, 0x7, 0x5))

        self.assertEqual(accepted.lease_state, 0x5)
        body = accepted.pack()
        # MS-SMB2 2.2.24.2: structure size, reserved, flags, lease key, lease
        # state, lease duration.
        self.assertEqual(len(body), 36)
        self.assertEqual(struct.unpack("<HHI16sIQ", body), (36, 0, 0, key, 0x5, 0))


class LeaseServer:
    """One file on a server, with the lease rules refused_case checks: another
    client's refused open breaks handle caching; a reset closes the holder's
    open unless its lease still has something of kept_with; an open the server
    kept yields to the next one."""

    HANDLE, WRITE = 0x2, 0x4

    def __init__(self, kept_with: int = HANDLE | WRITE, *, durable: bool = True, breaks_to_none: bool = False,
                 frees_file: bool = True, forgets_holder: bool = True) -> None:
        self.kept_with, self.durable, self.breaks_to_none = kept_with, durable, breaks_to_none
        self.frees_file, self.forgets_holder = frees_file, forgets_holder
        self.lease = self.file_id = self.resets = 0
        self.held = self.connected = False
        self.data = b""
        self.acknowledged: list[int] = []
        self.accesses: list[int] = []

    def connect(self, conn):
        conn.server = self
        return conn, mock.Mock(session_id=5), mock.Mock(tree_connect_id=3)

    def handle(self):
        handle = mock.Mock(file_id=self.file_id)
        handle.write.side_effect = lambda data, _offset: setattr(self, "data", data)
        handle.read.side_effect = lambda _offset, _length: self.data
        return handle

    def open_durable(self, client):
        self.accesses.append(client.share_access)
        self.lease, self.held, self.connected, self.file_id = client.lease_state, True, True, 1
        return self.handle(), self.durable

    def refuse(self) -> bytes:
        """The break that a refused open of the held file sends its holder."""
        self.new_lease = 0 if self.breaks_to_none else self.lease & ~self.HANDLE
        return lease_break_notification(b"k" * 16, self.lease, self.new_lease)

    def reset(self) -> None:
        self.resets += 1
        self.connected = False
        self.held = self.durable and bool(self.lease & self.kept_with)

    def reconnect(self):
        if not self.held or self.connected:
            raise ResponseError(durable_device.STATUS_OBJECT_NAME_NOT_FOUND)
        self.connected = True
        self.file_id += 1
        return self.handle()

    def plain_open(self):
        if self.held and (self.connected or not self.frees_file):
            raise ResponseError(durable_device.STATUS_SHARING_VIOLATION)
        self.held = self.held and not self.forgets_holder


class RefusedCaseTest(unittest.TestCase):
    def run_case(self, mode: str, server: LeaseServer) -> Results:
        sent: dict[str, object] = {}
        lease_break = mock.Mock(response=None)
        lease_break.response_event.wait.side_effect = lambda _seconds: lease_break.response is not None
        holder_conn, other_conn = mock.Mock(), mock.Mock()

        def client(_device):
            made = mock.Mock(lease_state=durable_device.LEASE_RWH, share_access=durable_device.SHARE_READ)
            conn = holder_conn if not sent else other_conn
            sent.setdefault("holder", made)
            made.connect.side_effect = lambda _previous=0: server.connect(conn)
            made.open_durable.side_effect = lambda _tree, _path: server.open_durable(made)
            made.reconnect.side_effect = lambda _tree, _path, file_id: (
                self.assertEqual(file_id, server.file_id), server.reconnect())[1]
            return made

        def holder_send(message, _session, _tree):
            self.assertEqual(message.COMMAND, durable_device.SMB2_OPLOCK_BREAK)
            server.lease = message.lease_state
            server.acknowledged.append(message.lease_state)
            return "acknowledgment"

        def other_send(create, _session, _tree):
            self.assertEqual(create, "create")
            lease_break.response = {**answer(durable_device.SMB2_OPLOCK_BREAK),
                                    "data": mock.Mock(get_value=lambda body=server.refuse(): body)}
            return "create sent"

        def other_receive(request, timeout):
            # The server answers a refused open only once the holder accepted.
            self.assertEqual((request, len(server.acknowledged)), ("create sent", 1))
            server.plain_open()

        def plain_open(_tree, _path, send=True, overwrite=True):
            self.assertFalse(overwrite)
            return server.plain_open() if send else ("handle", "create")

        holder_conn.send.side_effect = holder_send
        other_conn.send.side_effect = other_send
        other_conn.receive.side_effect = other_receive
        results = Results()
        with mock.patch.object(durable_device, "time", FakeClock()), \
                mock.patch.object(durable_device, "DurableClient", client), \
                mock.patch.object(durable_device, "_awaited_break", lambda conn, _session: lease_break), \
                mock.patch.object(durable_device, "_reset", lambda conn: server.reset()), \
                mock.patch.object(durable_device, "_plain_open", plain_open), \
                mock.patch("smbprotocol.exceptions.SMBException", ResponseError), \
                mock.patch("smbprotocol.exceptions.SMBResponseException", ResponseError), \
                contextlib.redirect_stdout(io.StringIO()):
            durable_device.refused_case(results, mock.Mock(), mode)
        holder_conn.disconnect.assert_called()
        return results

    def failed(self, mode: str, server: LeaseServer) -> list[str]:
        """What failed, by the words after the mode."""
        return [name.split(": ", 1)[1] for name in self.run_case(mode, server).failed]

    def test_a_server_that_keeps_opens_with_write_caching_passes(self) -> None:
        for mode, access, left, passed, resets in (
                ("exclusive", durable_device.SHARE_NONE, durable_device.LEASE_RW, 6, 3),
                ("shared", durable_device.SHARE_READ, durable_device.LEASE_RW, 6, 3),
                ("read-caching", durable_device.SHARE_READ, durable_device.LEASE_R, 3, 1)):
            with self.subTest(mode):
                server = LeaseServer()
                results = self.run_case(mode, server)
                self.assertEqual((results.failed, results.passed), ([], passed))
                self.assertEqual((server.accesses, server.acknowledged, server.resets), ([access], [left], resets))

    def test_a_server_that_asks_for_handle_caching_loses_the_open(self) -> None:
        # Upstream's rule: the two modes 0090 is for fail, the third does not.
        for mode in ("exclusive", "shared"):
            with self.subTest(mode):
                self.assertEqual(self.failed(mode, LeaseServer(LeaseServer.HANDLE)),
                                 ["the holder gets its open back after a reset"])
        self.assertEqual(self.failed("read-caching", LeaseServer(LeaseServer.HANDLE)), [])

    def test_a_server_that_keeps_every_open_fails_read_caching(self) -> None:
        self.assertEqual(self.failed("read-caching", LeaseServer(0x7)), ["the open is gone after a reset"])

    def test_the_file_must_go_to_the_next_client_and_not_come_back(self) -> None:
        self.assertEqual(self.failed("exclusive", LeaseServer(frees_file=False)),
                         ["another client gets the file while the holder is away",
                          "and the holder then cannot reconnect"])
        self.assertEqual(self.failed("exclusive", LeaseServer(forgets_holder=False)),
                         ["and the holder then cannot reconnect"])

    def test_a_break_that_costs_more_than_handle_caching_stops_the_case(self) -> None:
        server = LeaseServer(breaks_to_none=True)
        self.assertEqual(self.failed("exclusive", server),
                         ["another client's open is refused, and costs the holder its handle caching"])
        self.assertEqual(server.resets, 0)

    def test_an_open_that_is_not_durable_stops_the_case(self) -> None:
        server = LeaseServer(durable=False)
        self.assertEqual(self.failed("exclusive", server), ["the holder gets a durable open"])
        self.assertEqual((server.resets, server.acknowledged), (0, []))


class AwaitedBreakTest(unittest.TestCase):
    """_awaited_break and _is_break against smbprotocol's own receive loop,
    fed a lease break notification as the server sends it."""

    def lease_break(self) -> bytes:
        from smbprotocol.header import SMB2HeaderResponse

        header = SMB2HeaderResponse()
        header["command"] = durable_device.SMB2_OPLOCK_BREAK
        header["message_id"] = durable_device.UNSOLICITED_MESSAGE_ID
        header["data"] = b"\x2c\x00" + bytes(42)  # a lease break notification's body
        return header.pack()

    def receive(self, messages: list[bytes], awaited: bool = True):
        import uuid

        from smbprotocol.connection import Connection

        conn = Connection(uuid.uuid4(), "device")
        conn.transport = mock.Mock()
        conn.transport.recv.side_effect = messages + [b""]  # then the server closes
        request = durable_device._awaited_break(conn, 5) if awaited else None
        conn._process_message_thread()
        return conn, request

    def test_smbprotocols_receive_loop_hands_the_break_to_the_request(self) -> None:
        conn, request = self.receive([self.lease_break()])

        self.assertTrue(request.response_event.is_set())
        self.assertTrue(durable_device._is_break(request))
        self.assertEqual(request.session_id, 5)
        # The loop ended at the close, not on the break.
        self.assertIsNone(conn._t_exc)

    def test_a_close_sets_the_event_with_no_answer(self) -> None:
        _, request = self.receive([])
        self.assertTrue(request.response_event.is_set())
        self.assertIsNone(request.response)
        self.assertFalse(durable_device._is_break(request))

    def test_without_it_a_lease_break_ends_the_receive_loop(self) -> None:
        # Why _awaited_break exists: smbprotocol has no request for the
        # unsolicited message ID, and its receive loop dies on the lookup.
        conn, _ = self.receive([self.lease_break()], awaited=False)
        self.assertIsInstance(conn._t_exc, KeyError)


class LeaseStateTest(unittest.TestCase):
    def lease_state(self, client) -> int:
        from smbprotocol.create_contexts import CreateContextName, SMB2CreateDurableHandleRequestV2

        contexts = client._contexts((CreateContextName.SMB2_CREATE_DURABLE_HANDLE_REQUEST_V2,
                                     SMB2CreateDurableHandleRequestV2()))
        # SMB2_CREATE_REQUEST_LEASE_V2: the lease key, then the lease state.
        return int.from_bytes(contexts[0]["buffer_data"].get_value()[16:20], "little")

    def test_a_client_asks_for_read_handle_and_write_caching_unless_told_otherwise(self) -> None:
        # stale-break needs RH on the wire: with write caching the retry has
        # something to break, and the case passes with or without 0078.
        client = durable_device.DurableClient(mock.Mock())
        self.assertEqual(self.lease_state(client), 0x7)
        client.lease_state = durable_device.LEASE_RH
        self.assertEqual(self.lease_state(client), 0x3)


class QuietDroppedSocketTest(unittest.TestCase):
    """What smbprotocol's receive thread does once _reset closes its socket,
    and what main() keeps quiet of it."""

    def reset_connection(self):
        import uuid

        from smbprotocol.connection import Connection

        conn = Connection(uuid.uuid4(), "device")
        conn.transport = mock.Mock()
        conn.transport.recv.side_effect = OSError(errno.EBADF, "Bad file descriptor")
        conn.transport.close.side_effect = OSError(errno.EBADF, "Bad file descriptor")
        return conn

    def hook_args(self, error: BaseException, thread_name: str = "msg_worker-device:445"):
        """What threading.excepthook is given for an exception that ends a thread."""
        return types.SimpleNamespace(exc_value=error, thread=types.SimpleNamespace(name=thread_name))

    def test_the_cleanup_of_a_reset_socket_raises_out_of_the_receive_thread(self) -> None:
        # The loop's own handler closes the closed socket again: that EBADF
        # escapes the thread, so threading.excepthook sees it.
        with self.assertRaises(OSError) as raised:
            self.reset_connection()._process_message_thread()
        self.assertEqual(raised.exception.errno, errno.EBADF)

    def test_the_hook_drops_only_a_receive_threads_oserror(self) -> None:
        with mock.patch.object(durable_device, "_default_excepthook") as default:
            durable_device._quiet_dropped_socket(self.hook_args(OSError(errno.EBADF, "Bad file descriptor")))
            default.assert_not_called()
            for args in (self.hook_args(KeyError(1)), self.hook_args(OSError(errno.EBADF, "x"), "Thread-1")):
                durable_device._quiet_dropped_socket(args)
                default.assert_called_with(args)


class QuietDroppedSocketLogTest(unittest.TestCase):
    def record(self, error: BaseException | None) -> logging.LogRecord:
        exc_info = (type(error), error, None) if error is not None else None
        return logging.LogRecord("smbprotocol.connection", logging.ERROR, __file__, 1,
                                 "SMB receive worker died", None, exc_info)

    def test_only_the_ebadf_of_a_socket_closed_on_purpose_is_dropped(self) -> None:
        quiet = durable_device._QuietDroppedSocketLog()
        self.assertFalse(quiet.filter(self.record(OSError(errno.EBADF, "Bad file descriptor"))))
        self.assertTrue(quiet.filter(self.record(OSError(errno.ECONNRESET, "Connection reset"))))
        self.assertTrue(quiet.filter(self.record(KeyError(1))))
        self.assertTrue(quiet.filter(self.record(None)))


class SmbdLogSinceTests(unittest.TestCase):
    """The device's shell commands, run here on real files."""

    class Local:
        def sh(self, command: str, *, check: bool = True) -> str:
            return subprocess.run(command, shell=True, check=check, capture_output=True, text=True).stdout

    def logs(self, directory: str, *, old: bytes | None, new: bytes) -> str:
        log = Path(directory) / "log.smbd"
        log.write_bytes(new)
        if old is not None:
            log.with_name("log.smbd.old").write_bytes(old)
        return str(log)

    def test_reads_past_the_offset_of_a_log_that_did_not_rotate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = self.logs(directory, old=None, new=b"x\n" * 2048 + b"tc_desync after\n")
            logged = durable_device._smbd_log_since(self.Local(), log, 4096)
        self.assertEqual(logged, "tc_desync after\n")

    def test_reads_both_files_after_a_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = self.logs(directory, old=b"x\n" * 2048 + b"tc_desync before\n", new=b"tc_desync after\n")
            logged = durable_device._smbd_log_since(self.Local(), log, 4096)
        self.assertEqual(logged, "tc_desync before\ntc_desync after\n")

    def test_keep_filters_both_files_on_the_device(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = self.logs(directory, old=b"x\n" * 2048 + b"noise\ntc_desync before\n",
                            new=b"tc_desync after\nnoise\n")
            logged = durable_device._smbd_log_since(self.Local(), log, 4096, keep="sed -n -e '/tc_desync/p'")
        self.assertEqual(logged, "tc_desync before\ntc_desync after\n")


class MainCleanupTests(unittest.TestCase):
    def test_a_mount_left_behind_does_not_hide_the_result(self) -> None:
        # The stall case's mount stayed, so its folder cannot be removed: every
        # check still counts and the result line still prints.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            (work / "smb").mkdir(parents=True)
            (work / "smb" / "file on the mount").write_text("")
            device = mock.Mock(root="/Volumes/dk2/ShareRoot")
            out = io.StringIO()
            logger = logging.getLogger("smbprotocol.connection")
            filters = list(logger.filters)
            with mock.patch.object(durable_device, "Device", return_value=device), \
                    mock.patch.object(durable_device, "parse_env_file", return_value={}), \
                    mock.patch.object(durable_device.tempfile, "mkdtemp", return_value=str(work)), \
                    mock.patch.object(durable_device.threading, "excepthook"), \
                    mock.patch("sys.argv", ["durable_device", "--stall", "0", "--case", "mac"]), \
                    contextlib.redirect_stdout(out):
                status = durable_device.main()
            logger.filters[:] = filters
            self.assertEqual(status, 0)
            self.assertIn("RESULT pass=0 fail=0", out.getvalue())
            self.assertTrue((work / "smb").exists())


if __name__ == "__main__":
    unittest.main()
