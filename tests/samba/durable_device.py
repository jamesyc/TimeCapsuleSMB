"""Durable-handle, shutdown-close, short-WRITE and handle-time device suite
(Samba patches 0019, 0024, 0029, 0062, 0072, 0074, 0078, 0089, 0090, NetBSD 4's
futimens in 0002, and the scavenger 0008 still forks), run from a Mac against a
deployed device.

    .venv/bin/python -m tests.samba.durable_device --env .env [--stall SECONDS]
        [--case NAME ...]

A durable handle survives a lost connection while the smbd that owns it is
alive; it does not survive that smbd being killed (as on Windows, that needs a
persistent handle). The SMB2 cases open a file with a lease and a durable v2
request through smbprotocol (a host tool), drop the connection, and reconnect
it from a new connection with the same client GUID:

- fin/rst: the client closes or resets TCP; the old smbd notices and marks the
  open disconnected.
- half-open: the old connection stays up. Without PreviousSessionId the open is
  still live, so 0024 defers the reconnect for 90 s and then answers
  OBJECT_NAME_NOT_FOUND (MS-SMB2 3.3.5.9.12). An immediate refusal has the same
  status, so the case also requires the full 90 s to have passed.
- half-open+reset: as half-open, but the old connection is reset 15 s into the
  wait; the deferred reconnect must then take the open over.
- half-open+previous: naming the old session in the new session setup makes
  the old smbd close it.
- stopped+previous: as half-open+previous, with the old smbd stopped for
  130 s, as one stuck on the disk is, and a second client's with it. The first
  client is a Mac: the session it made before the stopped one sent Apple's
  create context, which smbd must pass on from session to session. 0074 gives
  each kind of login the wait that client bears. A Mac's over SMB 3.1.1 must be
  kept waiting until the old smbd runs again, with STATUS_PENDING often enough
  for Windows too, and its reconnect then takes the open over. An old Mac's over
  SMB 3.0.2 must be answered after 100 s, inside macOS's 120 s and without
  STATUS_PENDING. The second client is no Mac: its login over SMB 3.0.2, as
  Windows 8.1 makes it, must be answered after 50 s, inside Windows' 60, and its
  reconnect must wait for the old smbd (0024) and then take its open over. The
  smbd of a login whose client hangs up while it waits, seen by its first
  STATUS_PENDING, must end while the old ones are still stopped.
- killed+previous: the old smbd is killed while a login waits for it, which
  must then go on at once (0089).
- late-tree: no previous session; a client logs in 45 s after it connected and
  connects its first tree 30 s later. smbd looks for connections without a tree
  every 60 s and must spare it that once (0074), as a login can be answered
  just before such a check. One that never connects a tree must still be ended
  by the second check.
- rst+ipc-tdis: before the reset, IPC$ is connected and disconnected, as a Mac
  listing shares does. That tree disconnect leaves smbd's working directory at
  "/", and the logoff that follows the reset closes the durable open from
  there; 0029 stats the closed file by name, so without 0062 the cookie is
  refused and the reconnect fails.
- rst+second-session: the durable open belongs to a second session on the
  connection. The first session's trees close first only when the session
  table is walked in that order, so this case can pass without 0062; the
  ipc-tdis cases are the deterministic ones.

The delete-on-close cases open a file with FILE_DELETE_ON_CLOSE and end the
session without a CLOSE: by a reset connection (drop) or a bare SMB2 LOGOFF,
which smbd serves without changing into any share. With +ipc-tdis the IPC$
tree disconnect first leaves the working directory at "/", so without 0062
the delete finds no parent directory and the file survives.

The short-write cases send what macOS sends after the server's window has
stayed shut (issue 221): a WRITE whose data is cut short, so the client's next
requests start inside it. 0072 must write nothing and never answer the WRITE,
answer every request sent after it, and end the connection once nothing else
is outstanding (at the latest 60 s after the catch); after that the durable
handle reconnects and a full write lands. The smb-in-data case writes data
holding SMB2 headers that are not the client's next request (a far message ID,
a wrong structure size, a response, another session, an old message ID); it
must be written as sent. short-write+stall sends fewer bytes after the cut than
the WRITE is missing, so its frame never completes: smbd, which checks a WRITE
as it arrives, must answer what follows at once. smb-in-data+pause pauses that
data mid-WRITE for 5 s; it must still be written. smb-in-data+compound chains
a CLOSE after a WRITE whose data ends in what looks like an NBT header; both
must be answered and the data written.

Every durable-v2 grant must carry the timeout the client asked for, up to
300 s (60 s for none): macOS fails Time Machine's reconnect timeout setting
otherwise. 0024 still keeps each handle 300 s. The expiry case resets three
connections, each holding a durable open granted 30 s, and waits out the 300 s.
The smbd parent forks a scavenger for the expiry (0008 runs notifyd and
cleanupd in the parent but not the scavenger): with the scavenger stopped, a
new connection must still be served, since the expiry's lock waits must never
hold up the parent. One open must still reconnect after twice its 30 s. Then
the scavenger must expire the other: the reconnect is refused, and another
client's exclusive open gets the file at once, with no stale share mode or
lease left behind. A third open is reconnected with a wrong lease key, again and
again, until it should have expired. smbd sees the key only after it reopened
the file, and must give the open back with its own disconnect time: a client
that keeps retrying must not keep the handle (bug 16390).

The timemachine case asks for the reconnect timeouts Time Machine has macOS
set (30, 60, 120 and 180 s) the way macOS does, and requires each to be granted
exactly as asked: macOS refuses any other answer, and Time Machine then cannot
use the disk.

The settime cases set a file's last-write time with SET_INFO and read it back
through a new handle. settime:data sets it on a handle opened for reading and
writing, as Windows CopyFile does on the file it writes; smbd then calls
futimens() on that handle's descriptor, which NetBSD 4 libc lacks, and 0002's
replacement once always failed (NOT_SUPPORTED). settime:attributes uses a
handle opened only for attributes, as macOS does, which smbd serves by name.

The orphan cases check what /mnt/Locks keeps once a client's opens lose
their owner (issue 384, patches 0077 and 0081-0083), reading its tdb files
over SSH:
- orphan:killed: 20 durable and leased opens, then the serving smbd is
  killed (SIGKILL). The parent logs the signal, cleanupd asks the scavenger
  to walk the open records, and every open, replay and lease record of the
  dead smbd must be gone within a minute, with no 300 s expiry; the
  reconnect is then refused.
- orphan:superseded: a dropped connection's 5 durable and leased opens,
  then a new client GUID opens the same files, as a Mac that wakes and
  mounts afresh does. Those opens drop the disconnected entries as stale,
  and the old leases must go with them, long before the opens' 300 s
  expiry (before patch 0081 they stayed for good); the new client's own
  leases must stay.
- orphan:failed-reconnect: a dropped connection's durable open, holding a
  byte-range lock, then its file grows over SSH so that the reconnect fails
  after it reattached the share entry and took the lock over. Its lease must
  go at once, another client must get the same lock at once, and its open
  must stay disconnected with its own disconnect time (not 0) until it
  expires.

The lease:stale-break case opens a file with a durable open, a read and
handle lease, and read-only sharing; then a second client opens it for writing
without overwriting it (as smbtorture's smb2.durable-open.open2-lease does).
(The holder must be granted the durable open: otherwise its reset closes the
open, and the file is free with or without 0078.) That open conflicts, so it
asks the holder's smbd to break the lease's handle caching and waits; the holder's smbd marks the lease breaking and sends the
break. Once the break arrives the holder resets its connection, as a client
that vanishes mid-break does; its smbd disconnects the durable open, and the
waiting open retries. That open must be granted at once: before patch 0078 the
retry waited on the break no one would acknowledge, until its 70-second
timeout.

The refused cases hold a durable open while a second client's open of the file
is refused, which costs the holder its lease's handle caching. Then the holder's
connection is reset:
- refused:exclusive shares nothing, as macOS opens a file with O_EXLOCK: Time
  Machine holds a sparsebundle's "lock" file so for a whole backup. The holder
  still has write caching and must get its open back, more than once (0090).
- refused:shared lets others read, as macOS does with O_SHLOCK, and must get its
  open back too.
- refused:read-caching has no write caching to keep, so other clients may have
  the file open; its open must be gone, as MS-SMB2 3.3.7.1 says.
While a holder with write caching is away, the second client must get the file
at once, and the holder's reconnect must then be refused.

The macOS case holds a file open on a mount, stops the smbd serving it long
enough for macOS to open a new session, resumes it, and checks the pending
write and the data. It works inside a `__tc_durable_test__` folder that it
creates over SSH and removes at the end.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import functools
import logging
import os
import shlex
import socket
import struct
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from timecapsulesmb.core.config import parse_env_file
from tests.samba import device_processes, tdb_records
from tests.samba.links_device import Device, Results, mount, unmount

TEST_DIR = "__tc_durable_test__"
STATUS_OBJECT_NAME_NOT_FOUND = 0xC0000034
STATUS_SHARING_VIOLATION = 0xC0000043
# 0024 defers a reconnect to a live durable open until 90 s after it arrived.
LIVE_WAIT_SECONDS = 90.0
# Slack for the device's reply after the deferral: an answer much later than
# the window is not 0024's deferral running out.
LIVE_WAIT_SLACK_SECONDS = 3
# The deferral runs on the device's clock, which adjtime() slews by up to
# 0.5 % (5000 us a second while more than a second remains). sntpd does that
# for a while after every boot, so a 90 s deferral can end 0.45 s early.
DEVICE_CLOCK_SLEW = 0.005
DROP_MODES = ("fin", "rst", "half-open", "half-open+reset", "half-open+previous", "rst+ipc-tdis",
              "rst+second-session")
WRITE_MODES = ("short-write", "short-write+twice", "short-write+lost", "short-write+lock", "short-write+stall",
               "smb-in-data", "smb-in-data+pause", "smb-in-data+compound")
DELETE_ON_CLOSE_MODES = ("drop", "drop+ipc-tdis", "logoff", "logoff+ipc-tdis")
SETTIME_MODES = ("data", "attributes")
RENAME_MODES = ("same", "unicode", "case", "other-client", "other-client-case", "other-client-save")
ORPHAN_MODES = ("killed", "superseded", "failed-reconnect")
REFUSED_MODES = ("exclusive", "shared", "read-caching")
CASES = (DROP_MODES + ("stopped+previous", "killed+previous", "late-tree") + WRITE_MODES + tuple(f"doc:{mode}" for mode in DELETE_ON_CLOSE_MODES)
         + tuple(f"settime:{mode}" for mode in SETTIME_MODES) + ("timemachine", "expiry")
         + tuple(f"rename:{mode}" for mode in RENAME_MODES)
         + tuple(f"orphan:{mode}" for mode in ORPHAN_MODES) + ("lease:stale-break",)
         + tuple(f"refused:{mode}" for mode in REFUSED_MODES))
# A dead smbd's records go as soon as the scavenger walks them; allow for
# the parent forking a scavenger and waiting for its hello (0075's 30 s).
ORPHAN_RELEASE_SECONDS = 60
ORPHAN_OPENS = 20
ORPHAN_SUPERSEDED_OPENS = 5
# 0024 keeps every durable-v2 open 300 s, whatever timeout it granted; the
# scavenger's timer fires then.
DURABLE_TIMEOUT_SECONDS = 300
# Time Machine first asks macOS for a 30 s reconnect timeout.
REQUESTED_TIMEOUT_MSEC = 30_000
# The reconnect timeouts Time Machine asks macOS to set, in the order it tries
# them; after the last one fails it gives up on the destination.
TIME_MACHINE_TIMEOUTS_SECONDS = (30, 60, 120, 180)
# Time a scavenger resumed from SIGSTOP gets to run the expiries it missed
# before expiry checks that a handle is still there.
SCAVENGER_CATCH_UP_SECONDS = 10
# How often expiry sends the reconnect that must be refused. If a refusal
# restarted the 300 s, any of them would keep the handle past its expiry.
REFUSED_RECONNECT_SECONDS = 20
# A reset connection's smbd exits within this, even when closing its files
# waits a minute for a slow disk.
OLD_SMBD_EXIT_SECONDS = 120
# stopped+previous resumes the old smbds after this: well past the 100 s after
# which 0074 answers an old Mac's login, and notices a client that hung up after
# its first STATUS_PENDING. Its Windows reconnect then waits less than 0024's 90 s.
OLD_SMBD_STOP_SECONDS = 130
# 0074 looks every 50 s whether a waiting login's client is still there, and
# tells one that is with STATUS_PENDING.
PREVIOUS_TICK_SECONDS = 50 + 15
# A login waiting for a session goes on this soon once its smbd was killed:
# 0089 looks every half second.
OLD_SMBD_KILLED_SECONDS = 10
# late-tree: smbd looks for a connection without a tree 60 s after it was made
# and every 60 s from then on. The login and the tree connect stay 15 s clear of
# the first look, and a second one that ends the connection has 30 s to do so.
LATE_LOGIN_SECONDS = 45
LATE_TREE_SECONDS = 75
NO_TREE_ENDED_SECONDS = 150
SMB_3_0_2, SMB_3_1_1 = 0x0302, 0x0311
# An open that waits on a break waits out a timeout: an exclusive open
# breaking a stale lease the break timeout (35 s), a deferred open's retry
# OPLOCK_BREAK_TIMEOUT * 2 (70 s). One that finds the file free answers well
# within this, even when the data disk spun down during the wait and has to
# spin up again.
FREE_OPEN_SECONDS = 15
# The message ID of a server's unsolicited message, such as a lease break
# notification (MS-SMB2 3.3.4.7), whose command is OPLOCK_BREAK.
UNSOLICITED_MESSAGE_ID = 0xFFFFFFFFFFFFFFFF
SMB2_OPLOCK_BREAK = 0x12
# Lease states (MS-SMB2 2.2.13.2.8): read, handle and write caching, as macOS
# asks for, and read and handle only, as smbtorture's open2-lease asks for.
LEASE_RWH = 0x7
LEASE_RH = 0x3
# What each is left with once another client's open is refused.
LEASE_RW = 0x5
LEASE_R = 0x1
# Share access (MS-SMB2 2.2.13): what a macOS O_EXLOCK open lets others do, and
# what this suite's opens do.
SHARE_NONE = 0x0
SHARE_READ = 0x1
# 2001-02-03 04:05:06 UTC as an SMB FILETIME (100 ns units since 1601).
SETTIME_FILETIME = (981173106 + 11644473600) * 10_000_000


class DurableClient:
    """One SMB2 client identity (client GUID and lease key) over several connections."""

    def __init__(self, device: Device) -> None:
        self.device = device
        self.client_guid = uuid.uuid4()
        self.lease_key = uuid.uuid4().bytes
        self.create_guid = uuid.uuid4()
        self.lease_state = LEASE_RWH
        self.share_access = SHARE_READ

    def connect(self, previous_session_id: int = 0, encrypt: bool = True, dialect: int | None = None,
                address: tuple[str, int] | None = None):
        """A connection, session and tree."""
        conn = self.negotiate(dialect, address)
        sess = self.login(conn, previous_session_id, encrypt)
        return conn, sess, self.connect_tree(sess)

    def negotiate(self, dialect: int | None = None, address: tuple[str, int] | None = None):
        from smbprotocol.connection import Connection

        conn = Connection(self.client_guid, *(address or (self.device.host, 445)))
        conn.connect(dialect=dialect)
        return conn

    def login(self, conn, previous_session_id: int = 0, encrypt: bool = True):
        """smbprotocol encrypts an SMB3 session unless told not to; macOS does
        not by default."""
        from smbprotocol.session import Session

        with _previous_session(previous_session_id):
            sess = Session(conn, self.device.env.get("TC_SAMBA_USER") or "root",
                           self.device.env["TC_PASSWORD"], require_encryption=encrypt)
            sess.connect()
        return sess

    def connect_tree(self, sess):
        from smbprotocol.tree import TreeConnect

        tree = TreeConnect(sess, rf"\\{self.device.host}\{self.device.share}")
        tree.connect()
        return tree

    def _contexts(self, durable):
        from smbprotocol.create_contexts import (CreateContextName, SMB2CreateContextRequest,
                                                 SMB2CreateRequestLeaseV2)

        lease = SMB2CreateRequestLeaseV2()
        lease["lease_key"] = self.lease_key
        lease["parent_lease_key"] = b"\0" * 16
        lease["epoch"] = 0
        lease["lease_state"] = self.lease_state
        contexts = []
        for name, data in ((CreateContextName.SMB2_CREATE_REQUEST_LEASE_V2, lease), durable):
            context = SMB2CreateContextRequest()
            context["buffer_name"] = name
            context["buffer_data"] = data
            contexts.append(context)
        return contexts

    def open_durable(self, tree, path: str, timeout_msec: int = REQUESTED_TIMEOUT_MSEC,
                     expected_msec: int = REQUESTED_TIMEOUT_MSEC):
        """Create path with a durable v2 request for timeout_msec; return (open,
        granted), where granted means the answer carries expected_msec. macOS
        fails Time Machine's reconnect timeout setting unless the answer is
        exactly what it asked for."""
        from smbprotocol.create_contexts import CreateContextName, SMB2CreateDurableHandleRequestV2
        from smbprotocol.open import (CreateDisposition, CreateOptions, FilePipePrinterAccessMask,
                                      ImpersonationLevel, Open)

        request = SMB2CreateDurableHandleRequestV2()
        request["timeout"] = timeout_msec
        request["create_guid"] = self.create_guid
        handle = Open(tree, path)
        response = handle.create(
            ImpersonationLevel.Impersonation,
            FilePipePrinterAccessMask.GENERIC_READ | FilePipePrinterAccessMask.GENERIC_WRITE,
            0x80, self.share_access, CreateDisposition.FILE_OVERWRITE_IF,
            CreateOptions.FILE_NON_DIRECTORY_FILE,
            create_contexts=self._contexts((CreateContextName.SMB2_CREATE_DURABLE_HANDLE_REQUEST_V2, request)),
            oplock_level=0xFF)
        granted = any(type(c).__name__ == "SMB2CreateDurableHandleResponseV2"
                      and c["timeout"].get_value() == expected_msec for c in response or [])
        return handle, granted

    def reconnect(self, tree, path: str, file_id: bytes):
        from smbprotocol.create_contexts import CreateContextName, SMB2CreateDurableHandleReconnectV2
        from smbprotocol.open import (CreateDisposition, CreateOptions, FilePipePrinterAccessMask,
                                      ImpersonationLevel, Open)

        request = SMB2CreateDurableHandleReconnectV2()
        request["file_id"] = file_id
        request["create_guid"] = self.create_guid
        handle = Open(tree, path)
        handle.create(
            ImpersonationLevel.Impersonation,
            FilePipePrinterAccessMask.GENERIC_READ | FilePipePrinterAccessMask.GENERIC_WRITE,
            0x80, self.share_access, CreateDisposition.FILE_OPEN,
            CreateOptions.FILE_NON_DIRECTORY_FILE,
            create_contexts=self._contexts((CreateContextName.SMB2_CREATE_DURABLE_HANDLE_RECONNECT_V2, request)),
            oplock_level=0xFF)
        return handle


_previous = threading.local()


@contextlib.contextmanager
def _previous_session(session_id: int):
    """Send PreviousSessionId in the session setups this thread makes inside
    this block; smbprotocol always sends 0. The library's class is replaced
    once and for good: put back per block, two threads' blocks undo each other."""
    import smbprotocol.session as session_module

    original = session_module.SMB2SessionSetupRequest
    if not hasattr(original, "tc_previous"):
        class WithPrevious(original):
            tc_previous = True

            def __init__(self):
                super().__init__()
                self["previous_session_id"] = getattr(_previous, "id", 0)

        session_module.SMB2SessionSetupRequest = WithPrevious
    _previous.id = session_id
    try:
        yield
    finally:
        _previous.id = 0


# threading.__excepthook__ arrived only in Python 3.10.
_default_excepthook = threading.excepthook


def _quiet_dropped_socket(args) -> None:
    """smbprotocol's receive thread fails with EBADF once a test closes the
    socket under it on purpose; that is the point of the test, not an error."""
    if isinstance(args.exc_value, OSError) and args.thread is not None and \
            args.thread.name.startswith("msg_worker"):
        return
    _default_excepthook(args)


class _QuietDroppedSocketLog(logging.Filter):
    """smbprotocol's receive thread logs the EBADF it gets once a test closes
    the socket under it on purpose (_reset); that is the point of the test,
    not an error. Anything else it logs still shows. Its cleanup then fails
    with EBADF too, which _quiet_dropped_socket drops."""

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if record.exc_info else None
        return not (isinstance(error, OSError) and error.errno == errno.EBADF)


def _ipc_connect_disconnect(device: Device, session) -> None:
    """Connect and disconnect IPC$, as a Mac listing shares does. smbd's
    close_cnum() for that tree leaves its working directory at "/"."""
    from smbprotocol.tree import TreeConnect

    ipc = TreeConnect(session, rf"\\{device.host}\IPC$")
    ipc.connect()
    ipc.disconnect()


def _reset(conn) -> None:
    """Drop the connection with a TCP reset."""
    sock = conn.transport._sock
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()


def drop_case(r: Results, device: Device, mode: str) -> None:
    from smbprotocol.exceptions import SMBResponseException
    from smbprotocol.session import Session
    from smbprotocol.tree import TreeConnect

    client = DurableClient(device)
    path = f"{TEST_DIR}\\{mode}.bin"
    payload = f"durable payload {mode}\n".encode()
    conn1, sess1, tree1 = client.connect()
    if mode == "rst+second-session":
        # The durable open belongs to a second session on this connection.
        sess1 = Session(conn1, device.env.get("TC_SAMBA_USER") or "root", device.env["TC_PASSWORD"])
        sess1.connect()
        tree1 = TreeConnect(sess1, rf"\\{device.host}\{device.share}")
        tree1.connect()
    # Default, short and over-limit requests and the timeout each is granted,
    # as upstream grants them; every handle lives 300 s whatever it was granted.
    timeout_msec, expected_msec = {"fin": (0, 60_000), "half-open+previous": (600_000, 300_000)}.get(
        mode, (REQUESTED_TIMEOUT_MSEC, REQUESTED_TIMEOUT_MSEC))
    handle, granted = client.open_durable(tree1, path, timeout_msec, expected_msec)
    r.check(f"{mode}: durable handle granted the expected timeout", lambda: granted)
    handle.write(payload, 0)
    if mode == "rst+ipc-tdis":
        _ipc_connect_disconnect(device, sess1)
    sock = conn1.transport._sock
    if mode.startswith("rst"):
        _reset(conn1)
    elif mode == "fin":
        sock.close()
    time.sleep(2)
    previous = sess1.session_id if mode == "half-open+previous" else 0
    conn2, _, tree2 = client.connect(previous)
    started = time.monotonic()
    try:
        if mode == "half-open":
            def refused() -> bool:
                try:
                    client.reconnect(tree2, path, handle.file_id)
                except SMBResponseException as error:
                    waited = time.monotonic() - started
                    # The status alone cannot tell a deferred refusal from an
                    # immediate one, so the wait must cover 0024's full window.
                    return (error.status == STATUS_OBJECT_NAME_NOT_FOUND and
                            LIVE_WAIT_SECONDS * (1 - DEVICE_CLOCK_SLEW) - 0.2 <= waited
                            <= LIVE_WAIT_SECONDS + LIVE_WAIT_SLACK_SECONDS)
                return False

            r.check(f"{mode}: a live open is refused after the full deferral", refused)
        elif mode == "half-open+reset":
            reset = threading.Timer(15, _reset, (conn1,))
            reset.start()

            def taken_over() -> bool:
                again = client.reconnect(tree2, path, handle.file_id)
                waited = time.monotonic() - started
                data = again.read(0, len(payload))
                again.close()
                # Deferred until the reset, and answered before the window ran out.
                return data == payload and 15 <= waited < LIVE_WAIT_SECONDS

            try:
                r.check(f"{mode}: the deferred reconnect takes the open over once it is released", taken_over)
            finally:
                reset.join()
        else:
            def restored() -> bool:
                again = client.reconnect(tree2, path, handle.file_id)
                data = again.read(0, len(payload))
                again.close()
                return data == payload

            r.check(f"{mode}: reconnect restores the open and its data", restored)
    finally:
        with contextlib.suppress(Exception):
            conn2.disconnect()
        if mode in ("half-open", "half-open+previous"):
            with contextlib.suppress(Exception):
                conn1.disconnect()


class WaitingLogin:
    """A login naming a previous session, made in the background through a
    relay that notes every answer to it."""

    def __init__(self, client: DurableClient, previous_session_id: int, dialect: int = SMB_3_1_1) -> None:
        from tests.samba.stall_clients import LoginTap, in_background

        self.conn = self.tree = None
        self.tap = LoginTap(445, client.device.host)
        self._thread = in_background(self._run, client, previous_session_id, dialect)

    def _run(self, client: DurableClient, previous_session_id: int, dialect: int) -> None:
        self.conn, _, self.tree = client.connect(previous_session_id, dialect=dialect,
                                                 address=("127.0.0.1", self.tap.port))

    def finish(self, seconds: float) -> None:
        self._thread.join(seconds)

    def answered_at(self) -> float | None:
        """When the login got its final answer, None if it has none."""
        from tests.samba.stall_clients import SMB2_SESSION_SETUP, STATUS_PENDING

        if not self.tap.replies or self.tap.replies[-1].status == STATUS_PENDING:
            return None
        return self.tap.sent[SMB2_SESSION_SETUP] + self.tap.replies[-1].seconds

    def waits(self, seconds: float) -> bool:
        """Whether smbd says within seconds, with STATUS_PENDING, that this
        login is waiting."""
        from tests.samba.stall_clients import STATUS_PENDING

        return _poll(lambda: any(reply.status == STATUS_PENDING for reply in self.tap.replies), seconds)

    def refused_by(self, client: str) -> str | None:
        """Why this client (RULES) would have given the login up."""
        from tests.samba.stall_clients import RULES, gives_up

        return gives_up(RULES[client], self.tap.replies, 0)

    def not_due_for(self, client: str) -> str | None:
        """As refused_by, for a login that must be answered while the old smbd
        is stopped: when 0074 does so for this client, neither sooner nor later."""
        from tests.samba.stall_clients import RULES, not_answered_when_due

        return self.refused_by(client) or not_answered_when_due(RULES[client], self.tap.replies)

    def hang_up(self) -> None:
        with contextlib.suppress(OSError):
            self.tap.server.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        if self.conn is not None:
            with contextlib.suppress(Exception):
                self.conn.disconnect()
        self.hang_up()
        self.tap.close()


def _new_child(device: Device, before: set[int], seconds: float = 10) -> int | None:
    """The one smbd child that is not in before, once there is one."""
    deadline = time.monotonic() + seconds
    while True:
        new = set(_smbd_children(device)) - before
        if len(new) == 1:
            return new.pop()
        if time.monotonic() >= deadline:
            return None
        time.sleep(1)


def _ends(device: Device, pid: int, deadline: float) -> bool:
    while pid in _smbd_children(device):
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)
    return True


def _require(problem: str | None) -> bool:
    if problem is not None:
        raise RuntimeError(problem)
    return True


def stopped_previous_case(r: Results, device: Device) -> None:
    from tests.samba.stall_clients import say_it_is_a_mac

    mode = "stopped+previous"
    mac, windows = DurableClient(device), DurableClient(device)
    mac_path, windows_path = (f"{TEST_DIR}\\stopped-previous-{name}.bin" for name in ("mac", "windows"))
    payload = b"durable payload stopped+previous\n"
    conns, logins = [], []
    try:
        # Only the Mac's first session says it is a Mac.
        conn, first_sess, tree = mac.connect()
        conns.append(conn)
        say_it_is_a_mac(tree)
        before = set(_smbd_children(device))
        conn, mac_sess, mac_tree = mac.connect(first_sess.session_id)
        conns.append(conn)
        mac_smbd = _new_child(device, before)
        before = set(_smbd_children(device))
        conn, windows_sess, windows_tree = windows.connect()
        conns.append(conn)
        windows_smbd = _new_child(device, before)
        mac_handle, mac_granted = mac.open_durable(mac_tree, mac_path)
        windows_handle, windows_granted = windows.open_durable(windows_tree, windows_path)
        r.check(f"{mode}: durable handles granted the requested timeout", lambda: mac_granted and windows_granted)
        mac_handle.write(payload, 0)
        windows_handle.write(payload, 0)
        r.check(f"{mode}: each connection has its own smbd", lambda: None not in (mac_smbd, windows_smbd))
        if mac_smbd is None or windows_smbd is None or not (mac_granted and windows_granted):
            return
        resumed: list[float] = []

        def resume() -> None:
            resumed.append(time.monotonic())
            device.sh(f"kill -CONT {mac_smbd} {windows_smbd}")

        before = set(_smbd_children(device))
        device.sh(f"kill -STOP {mac_smbd} {windows_smbd}")
        timer = threading.Timer(OLD_SMBD_STOP_SECONDS, resume)
        timer.start()
        try:
            gone = WaitingLogin(DurableClient(device), mac_sess.session_id)
            logins.append(gone)
            gone_smbd = _new_child(device, before)
            new_mac = WaitingLogin(mac, mac_sess.session_id)
            old_mac = WaitingLogin(DurableClient(device), mac_sess.session_id, SMB_3_0_2)
            old_windows = WaitingLogin(windows, windows_sess.session_id, SMB_3_0_2)
            logins += [new_mac, old_mac, old_windows]

            def ends_without_its_client() -> bool:
                # Before the login waits, any smbd ends with its connection.
                if gone_smbd is None or not gone.waits(PREVIOUS_TICK_SECONDS):
                    return False
                gone.hang_up()
                return _ends(device, gone_smbd, time.monotonic() + PREVIOUS_TICK_SECONDS) and not resumed

            r.check(f"{mode}: a waiting login's smbd ends once its client hangs up", ends_without_its_client)
            old_windows.finish(30)

            def taken_over(client: DurableClient, tree, path: str, handle) -> None:
                again = client.reconnect(tree, path, handle.file_id)
                data = again.read(0, len(payload))
                again.close()
                if data != payload:
                    raise RuntimeError(f"the open came back with {data!r}")

            def after_its_smbd() -> bool:
                taken_over(windows, old_windows.tree, windows_path, windows_handle)
                return time.monotonic() >= resumed[0]

            if r.check(f"{mode}: a Windows 8.1 login is answered while the old smbd is stopped",
                       lambda: _require(old_windows.not_due_for("windows-old")) and not resumed):
                r.check(f"{mode}: its reconnect waits for the old smbd, then takes the open over", after_its_smbd)
            timer.join()
            for login in (new_mac, old_mac):
                login.finish(30)
            r.check(f"{mode}: an old Mac's login is answered later, while the old smbd is stopped",
                    lambda: _require(old_mac.not_due_for("mac-old")) and old_mac.answered_at() < resumed[0])
            r.check(f"{mode}: a new Mac's login is kept waiting until the old smbd runs again",
                    lambda: _require(new_mac.refused_by("windows")) and new_mac.answered_at() >= resumed[0])
            if new_mac.tree is None:
                return

            def at_once() -> bool:
                started = time.monotonic()
                taken_over(mac, new_mac.tree, mac_path, mac_handle)
                return time.monotonic() - started < FREE_OPEN_SECONDS

            r.check(f"{mode}: its reconnect then takes the open over at once", at_once)
        finally:
            timer.cancel()
            device.sh(f"kill -CONT {mac_smbd} {windows_smbd}", check=False)
    finally:
        for login in logins:
            login.close()
        for conn in conns:
            with contextlib.suppress(Exception):
                conn.disconnect(close=False)  # its session is gone


def killed_previous_case(r: Results, device: Device) -> None:
    """The smbd a login waits for dies without closing the session, so nothing
    changes the session's record; the login must notice all the same."""
    mode = "killed+previous"
    client = DurableClient(device)
    before = set(_smbd_children(device))
    conn1, sess1, _ = client.connect()
    login = None
    old = _new_child(device, before)
    try:
        r.check(f"{mode}: the connection has its own smbd", lambda: old is not None)
        if old is None:
            return
        device.sh(f"kill -STOP {old}")
        login = WaitingLogin(client, sess1.session_id)
        login.finish(5)
        r.check(f"{mode}: the login waits for the stopped smbd", lambda: login.answered_at() is None)
        device.sh(f"kill -KILL {old}")
        login.finish(OLD_SMBD_KILLED_SECONDS)
        r.check(f"{mode}: the login goes on once that smbd is killed", lambda: login.tree is not None)
    finally:
        if old is not None:
            device.sh(f"kill -CONT {old}", check=False)
        if login is not None:
            login.close()
        with contextlib.suppress(Exception):
            conn1.disconnect(close=False)  # its session is gone


def late_tree_case(r: Results, device: Device) -> None:
    mode = "late-tree"
    started = time.monotonic()
    clients = [DurableClient(device), DurableClient(device)]
    conns = []
    try:
        for client in clients:
            conns.append(client.negotiate())
        time.sleep(started + LATE_LOGIN_SECONDS - time.monotonic())
        sess, _ = [client.login(conn) for client, conn in zip(clients, conns)]
        time.sleep(started + LATE_TREE_SECONDS - time.monotonic())
        r.check(f"{mode}: a check between the login and its first tree connect spares the connection",
                lambda: clients[0].connect_tree(sess) is not None)
        spared = conns[1]._t_worker.is_alive()
        r.check(f"{mode}: the next check ends a connection that still has no tree",
                lambda: spared and _ended_within(conns[1], started, NO_TREE_ENDED_SECONDS) is not None)
    finally:
        for conn in conns:
            with contextlib.suppress(Exception):
                conn.disconnect(close=False)


def time_machine_case(r: Results, device: Device) -> None:
    """Answer Time Machine's reconnect timeout exactly as macOS needs.

    Before Time Machine uses an SMB destination it asks macOS's SMB client to
    set the mount's durable handle timeout (smbfsTimeMachineFSCTL with
    kWriteSettings, in smbfs_vnops.c of Apple's SMBClient). The client opens a
    scratch file with a durable-v2 request for that many seconds and compares
    the timeout in the answer with what it asked for. Any other answer, longer
    ones included, fails the setting with E2BIG, and Time Machine moves on to
    the next value. Once 30, 60, 120 and 180 s have all failed it reports
    "Failed to configure network volume options ... error: 7 Argument list too
    long", and the disk cannot be used for backups at all. SMBClient makes
    this check on Sonoma and on macOS 26 alike.

    The client never decides a reconnect by the answer, so 0024 answers what
    was asked and still keeps every handle 300 s (the expiry case checks
    that). A fixed answer, such as 300 s for every request, fails all four of
    Time Machine's attempts.
    """
    client = DurableClient(device)
    conn, _, tree = client.connect()
    path = f"{TEST_DIR}\\time-machine.bin"

    def granted_as_asked(seconds: int) -> bool:
        # One file for every attempt, closed before the next: a lease key
        # serves one file, and macOS closes its scratch file too.
        handle, granted = client.open_durable(tree, path, seconds * 1000, seconds * 1000)
        handle.close()
        return granted

    try:
        for seconds in TIME_MACHINE_TIMEOUTS_SECONDS:
            r.check(f"timemachine: a {seconds} s reconnect timeout is granted as asked",
                    functools.partial(granted_as_asked, seconds))
    finally:
        with contextlib.suppress(Exception):
            conn.disconnect()


def rename_case(r: Results, device: Device, mode: str = "same") -> None:
    """A Mac renames a folder with a durable band open, then reconnects it. In
    other-client-save the folder is stored with a Mac's code point for its last
    dot, and another client's save inside renames it on disk (patch 0088)."""
    from tests.samba.dir_device import (Client, FILE_DIRECTORY_FILE, FILE_NON_DIRECTORY_FILE, GENERIC_READ,
                                        GENERIC_WRITE, LAST_CHARACTERS, RENAME_ACCESS, on_disk)

    real, code = LAST_CHARACTERS["dot"]
    saves = mode == "other-client-save"
    basename = "café" if mode == "unicode" else f"rename-{mode}" + (code if saves else "")
    src = f"{TEST_DIR}\\{basename}"
    dst = f"{TEST_DIR}\\{basename.upper() if mode in ('case', 'other-client-case') else basename + '-moved'}"
    if saves:
        dst = src  # the client's name for it does not change
    device.sh(f"mkdir {shlex.quote(device.root + '/' + TEST_DIR + '/' + basename)}")
    before = set(_smbd_children(device))
    directory = Client(device, aapl=True)
    old = sorted(set(_smbd_children(device)) - before)
    durable = DurableClient(device)
    # Reconnect with the client identity that obtained the durable handle.
    durable.client_guid = directory.conn.client_guid
    renamer = directory
    dropped = False
    try:
        if mode.startswith("other-client"):
            renamer = Client(device, aapl=True)
        def renamed_and_reconnected() -> bool:
            nonlocal dropped
            band, granted = durable.open_durable(directory.tree, src + "\\band")
            if not granted:
                band.close()
                return False
            file_id = band.file_id
            band.write(b"before", 0)
            if saves:
                saved = renamer.open(src + "\\saved", GENERIC_READ | GENERIC_WRITE, 2, FILE_NON_DIRECTORY_FILE)
                try:
                    saved.write(b"saved", 0)
                finally:
                    saved.close()
                if not on_disk(device, f"{device.root}/{TEST_DIR}/{basename[:-1]}{real}/band"):
                    return False
            else:
                folder = renamer.open(src, RENAME_ACCESS, 1, FILE_DIRECTORY_FILE)
                try:
                    renamer.rename(folder, dst)
                finally:
                    folder.close()
            expected = b"before"
            if renamer is directory:
                band.write(b" after", 6)
                expected += b" after"
            # A foreign rename must work without another round trip on the
            # owner's connection to help it process the rename notification.
            _reset(directory.conn)
            dropped = True
            # Wait for teardown so success cannot use a still-live descriptor.
            _scavengers(device, old)
            conn, _, tree = durable.connect()
            try:
                again = durable.reconnect(tree, dst + "\\band", file_id)
                try:
                    return again.read(0, len(expected)) == expected
                finally:
                    again.close()
            finally:
                conn.disconnect()

        r.check(f"rename:{mode}: a durable band reconnects after its parent directory was renamed",
                renamed_and_reconnected)
    finally:
        if renamer is not directory:
            renamer.close()
        if not dropped:
            directory.close()


def _reconnect_status(client: DurableClient, tree, path: str, file_id: bytes) -> int:
    """Reconnect and close; the status it is refused with, or 0."""
    from smbprotocol.exceptions import SMBResponseException

    try:
        client.reconnect(tree, path, file_id).close()
    except SMBResponseException as error:
        return error.status
    return 0


def expiry_case(r: Results, device: Device) -> None:
    from smbprotocol.open import (CreateDisposition, CreateOptions, FilePipePrinterAccessMask,
                                  ImpersonationLevel, Open)

    # One client for each file, since a lease key serves one file: keeper's
    # handle must outlive the 30 s it was granted, and refused's reconnects are
    # refused until it expires.
    client, keeper, refused = DurableClient(device), DurableClient(device), DurableClient(device)
    path, kept_path = f"{TEST_DIR}\\expiry.bin", f"{TEST_DIR}\\expiry-kept.bin"
    refused_path = f"{TEST_DIR}\\expiry-refused.bin"
    payload = b"durable payload expiry\n"
    before = set(_smbd_children(device))
    conn1, _, tree1 = client.connect()
    kept_conn, _, kept_tree = keeper.connect()
    refused_conn, _, refused_tree = refused.connect()
    old = sorted(set(_smbd_children(device)) - before)
    handle, granted = client.open_durable(tree1, path)
    kept, kept_granted = keeper.open_durable(kept_tree, kept_path)
    refused_handle, refused_granted = refused.open_durable(refused_tree, refused_path)
    r.check("expiry: durable handle granted the requested timeout", lambda: granted)
    r.check("expiry: kept durable handle granted the requested timeout", lambda: kept_granted)
    r.check("expiry: refused durable handle granted the requested timeout", lambda: refused_granted)
    handle.write(payload, 0)
    kept.write(payload, 0)
    _reset(conn1)
    _reset(kept_conn)
    _reset(refused_conn)
    # The old smbd marks the open disconnected, asks the parent to expire it
    # and exits; the parent hands the expiry to its scavenger, a child with no
    # client connection. Stopping the scavenger must not stop new connections.
    scavengers = _scavengers(device, old)
    r.check("expiry: the scavenger runs as its own process", lambda: len(scavengers) == 1)
    disconnected_at = time.monotonic()
    resumed_at = disconnected_at
    if len(scavengers) == 1:
        device.sh(f"kill -STOP {scavengers[0]}")
        try:
            def served() -> bool:
                started = time.monotonic()
                conn, _, tree = DurableClient(device).connect()
                try:
                    probe = Open(tree, f"{TEST_DIR}\\expiry-probe.bin")
                    probe.create(ImpersonationLevel.Impersonation, FilePipePrinterAccessMask.GENERIC_WRITE,
                                 0x80, 0, CreateDisposition.FILE_OVERWRITE_IF, CreateOptions.FILE_NON_DIRECTORY_FILE)
                    probe.close()
                finally:
                    with contextlib.suppress(Exception):
                        conn.disconnect()
                return time.monotonic() - started < FREE_OPEN_SECONDS

            r.check("expiry: a new connection is served while the scavenger is stopped", served)
        finally:
            device.sh(f"kill -CONT {scavengers[0]}")
            resumed_at = time.monotonic()
    # Retention begins when smbd disconnects each open, not at the TCP reset.
    # Once the old processes have exited every handle has disconnected.
    # Reconnect only once the resumed scavenger has had time to run what it
    # missed: a handle wrongly expired at its grant must not reconnect first.
    outlive_at = max(disconnected_at + 2 * REQUESTED_TIMEOUT_MSEC / 1000,
                     resumed_at + SCAVENGER_CATCH_UP_SECONDS)
    time.sleep(max(outlive_at - time.monotonic(), 0))
    kept_conn, _, kept_tree = keeper.connect()
    try:
        def outlived() -> bool:
            again = keeper.reconnect(kept_tree, kept_path, kept.file_id)
            data = again.read(0, len(payload))
            again.close()
            return data == payload

        r.check("expiry: the kept handle reconnects after twice its granted timeout", outlived)
    finally:
        with contextlib.suppress(Exception):
            kept_conn.disconnect()
    expired_at = disconnected_at + DURABLE_TIMEOUT_SECONDS + 20
    print(f"expiry: waiting {expired_at - time.monotonic():.0f} s for the handles to expire", flush=True)
    refused_conn, _, refused_tree = refused.connect()
    try:
        own_key, refusals = refused.lease_key, set()
        while (left := expired_at - time.monotonic()) > 0:
            refused.lease_key = uuid.uuid4().bytes
            refusals.add(_reconnect_status(refused, refused_tree, refused_path, refused_handle.file_id))
            time.sleep(min(left, REFUSED_RECONNECT_SECONDS))
        refused.lease_key = own_key
        r.check("expiry: every reconnect with another lease key is refused",
                lambda: refusals == {STATUS_OBJECT_NAME_NOT_FOUND})
        r.check("expiry: the handle refused until it expired no longer reconnects",
                lambda: _reconnect_status(refused, refused_tree, refused_path, refused_handle.file_id)
                == STATUS_OBJECT_NAME_NOT_FOUND)
    finally:
        with contextlib.suppress(Exception):
            refused_conn.disconnect()
    conn2, _, tree2 = client.connect()
    try:
        r.check("expiry: the expired handle no longer reconnects",
                lambda: _reconnect_status(client, tree2, path, handle.file_id) == STATUS_OBJECT_NAME_NOT_FOUND)
    finally:
        with contextlib.suppress(Exception):
            conn2.disconnect()
    conn3, _, tree3 = DurableClient(device).connect()
    try:
        def exclusive() -> bool:
            started = time.monotonic()
            other = Open(tree3, path)
            other.create(ImpersonationLevel.Impersonation,
                         FilePipePrinterAccessMask.GENERIC_READ | FilePipePrinterAccessMask.GENERIC_WRITE,
                         0x80, 0, CreateDisposition.FILE_OPEN, CreateOptions.FILE_NON_DIRECTORY_FILE)
            opened = time.monotonic() - started
            data = other.read(0, len(payload))
            other.close()
            return data == payload and opened < FREE_OPEN_SECONDS

        r.check("expiry: another client opens the file exclusively at once", exclusive)
    finally:
        with contextlib.suppress(Exception):
            conn3.disconnect()


def _locks_db(device: Device, name: str) -> bytes:
    return device.sh_bytes(f"cat /mnt/Locks/{shlex.quote(name)}")


def _orphans(device: Device, guid: bytes, owner: int | None = None) -> tuple[list, int, int]:
    """This client's opens (owned by owner when given), replay records and
    leases in /mnt/Locks."""
    opens_db = _locks_db(device, "smbXsrv_open_global.tdb")
    opens = [o for o in tdb_records.opens(opens_db)
             if o.client_guid == guid and (owner is None or o.pid == owner)]
    replays = sum(1 for key, _ in tdb_records.records(opens_db) if len(key) == 32 and key[:16] == guid)
    leases = tdb_records.lease_clients(_locks_db(device, "leases.tdb")).count(guid)
    return opens, replays, leases


def _open_leased(client: DurableClient, tree, path: str):
    """A durable open with its own lease key and create GUID, as macOS
    gives each file."""
    client.lease_key = uuid.uuid4().bytes
    client.create_guid = uuid.uuid4()
    handle, _ = client.open_durable(tree, path)
    return handle, client.lease_key, client.create_guid


def _poll(check, seconds: float, step: float = 1) -> bool:
    """Whether check() comes true within seconds. A tdb copy that does not
    parse counts as not yet, never as an empty database."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            ok = check()
        except tdb_records.InvalidTdb:
            ok = False
        if ok:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(step)


def _lock_first_byte(handle) -> None:
    """An exclusive lock on the handle's first byte that fails at once
    instead of waiting for a conflicting one."""
    from smbprotocol.open import LockFlags, SMB2LockElement

    lock = SMB2LockElement()
    lock["offset"] = 0
    lock["length"] = 1
    lock["flags"] = LockFlags.SMB2_LOCKFLAG_EXCLUSIVE_LOCK | LockFlags.SMB2_LOCKFLAG_FAIL_IMMEDIATELY
    handle.lock([lock])


def _owner(device: Device, guid: bytes) -> int | None:
    """The one smbd that this client's open records name, or None when
    they name several, none, or cannot be read."""
    try:
        owners = {o.pid for o in _orphans(device, guid)[0]}
    except tdb_records.InvalidTdb:
        return None
    return next(iter(owners)) if len(owners) == 1 else None


def orphan_case(r: Results, device: Device, mode: str) -> None:
    from smbprotocol.exceptions import SMBResponseException

    client = DurableClient(device)
    # smbprotocol sends the client GUID as uuid.bytes, and Samba stores the
    # NDR it received.
    guid = client.client_guid.bytes
    old = set(_smbd_children(device))
    conn, _, tree = client.connect()
    # A scavenger forked meanwhile is new too; it serves no client.
    serving = [pid for pid in _smbd_children(device) if pid not in old and
               serves_client(device.sh(f"/usr/bin/fstat -p {pid}", check=False))]
    log, start = _smbd_log(device)
    conn2 = conn3 = None
    try:
        if mode == "killed":
            opened = [_open_leased(client, tree, f"{TEST_DIR}\\orphan{i:02d}.bin") for i in range(ORPHAN_OPENS)]
            # Kill only the smbd that this client's own open records name,
            # and only if it is one that started serving a client with this
            # one: on a shared device a guess could be another client's.
            owner = _owner(device, guid)
            owned = owner in serving and len(_orphans(device, guid, owner)[0]) == ORPHAN_OPENS
            r.check("orphan:killed: one smbd serves the client and holds every open", lambda: owned)
            if not owned:
                return
            device.sh(f"kill -9 {owner}")
            r.check("orphan:killed: the dead smbd's opens, replay records and leases are released",
                    lambda: _poll(lambda: _orphans(device, guid) == ([], 0, 0), ORPHAN_RELEASE_SECONDS))
            logged = _smbd_log_since(device, log, start)
            r.check("orphan:killed: the parent logs the signal and the scavenger the release",
                    lambda: f"child {owner} ended by signal 9" in logged and
                    f"removed {ORPHAN_OPENS} opens left by exited smbds" in logged)
            conn2, _, tree2 = client.connect()
            handle, client.lease_key, client.create_guid = opened[0]

            def refused() -> bool:
                try:
                    client.reconnect(tree2, f"{TEST_DIR}\\orphan00.bin", handle.file_id)
                except SMBResponseException as error:
                    return error.status == STATUS_OBJECT_NAME_NOT_FOUND
                return False

            r.check("orphan:killed: a reconnect of a released open is refused", refused)
            return
        if mode == "superseded":
            paths = [f"{TEST_DIR}\\superseded{i}.bin" for i in range(ORPHAN_SUPERSEDED_OPENS)]
            for path in paths:
                _open_leased(client, tree, path)
            _reset(conn)

            def dropped() -> bool:
                opens, _, leases = _orphans(device, guid)
                return (len(opens) == ORPHAN_SUPERSEDED_OPENS and all(o.disconnected for o in opens)
                        and leases == ORPHAN_SUPERSEDED_OPENS)

            r.check("orphan:superseded: the dropped opens are disconnected and keep their leases",
                    lambda: _poll(dropped, OLD_SMBD_EXIT_SECONDS))
            # A Mac that wakes mounts afresh, under a new client GUID.
            other = DurableClient(device)
            conn2, _, tree2 = other.connect()
            for path in paths:
                _open_leased(other, tree2, path)
            r.check("orphan:superseded: the new client's opens release the old leases",
                    lambda: _poll(lambda: _orphans(device, guid)[2] == 0, ORPHAN_RELEASE_SECONDS))
            r.check("orphan:superseded: the new client keeps its own leases",
                    lambda: _orphans(device, other.client_guid.bytes)[2] == ORPHAN_SUPERSEDED_OPENS)
            return
        path = f"{TEST_DIR}\\orphan-failed.bin"
        handle, lease_key, create_guid = _open_leased(client, tree, path)
        handle.write(b"durable payload\n", 0)
        # The reconnect takes this lock over before it checks the file.
        r.check("orphan:failed-reconnect: the open locks its first byte", lambda: _lock_first_byte(handle) or True)
        _reset(conn)
        dropped: list = []

        def disconnected() -> bool:
            dropped[:] = [o for o in _orphans(device, guid)[0] if o.disconnected]
            return len(dropped) == 1

        r.check("orphan:failed-reconnect: the dropped open is disconnected",
                lambda: _poll(disconnected, OLD_SMBD_EXIT_SECONDS))
        # The cookie's size no longer matches: the reconnect fails after it
        # reattached the share entry (vfs_default_durable_reconnect_fn).
        device.sh(f"echo grown >> {shlex.quote(device.root + '/' + TEST_DIR + '/orphan-failed.bin')}")
        conn2, _, tree2 = client.connect()
        client.lease_key, client.create_guid = lease_key, create_guid

        def refused_reconnect() -> bool:
            try:
                client.reconnect(tree2, path, handle.file_id)
            except SMBResponseException as error:
                return error.status == STATUS_OBJECT_NAME_NOT_FOUND
            return False

        r.check("orphan:failed-reconnect: the reconnect is refused", refused_reconnect)
        try:
            opens, _, leases = _orphans(device, guid)
        except tdb_records.InvalidTdb:
            # Both checks fail; neither may take a bad copy for an empty one.
            opens, leases = None, None
        r.check("orphan:failed-reconnect: its lease is gone at once", lambda: leases == 0)
        r.check("orphan:failed-reconnect: its open stays disconnected with its own disconnect time",
                lambda: dropped and opens is not None and
                [(o.open_id, o.disconnected, o.disconnect_time) for o in opens] ==
                [(dropped[0].open_id, True, dropped[0].disconnect_time)] and dropped[0].disconnect_time != 0)
        other = DurableClient(device)
        conn3, _, tree3 = other.connect()
        r.check("orphan:failed-reconnect: another client locks the same byte at once",
                lambda: _lock_first_byte(_open_leased(other, tree3, path)[0]) or True)
        r.check("orphan:failed-reconnect: the open and its replay record expire",
                lambda: _poll(lambda: _orphans(device, guid) == ([], 0, 0),
                              DURABLE_TIMEOUT_SECONDS * (1 + DEVICE_CLOCK_SLEW) + 30, step=10))
    finally:
        for c in (conn3, conn2, conn):
            with contextlib.suppress(Exception):
                c.disconnect()


def _awaited_break(conn, session_id: int):
    """A request that the server's next unsolicited message on conn answers.
    smbprotocol has no handler for one: without it, a lease break ends the
    connection's receive thread, which closes the connection."""
    from smbprotocol.connection import Request
    from smbprotocol.header import SMB2HeaderRequest

    header = SMB2HeaderRequest()
    # smbprotocol 1.18 refuses an answer whose command is not the request's.
    header["command"] = SMB2_OPLOCK_BREAK
    header["message_id"] = UNSOLICITED_MESSAGE_ID
    request = Request(header, None, conn, session_id)
    conn.outstanding_requests[UNSOLICITED_MESSAGE_ID] = request
    return request


def _is_break(request) -> bool:
    """Whether request (from _awaited_break) was answered by a break. Its
    event is also set, with no answer, when the connection closes."""
    return request.response is not None and request.response["command"].get_value() == SMB2_OPLOCK_BREAK


def stale_break_case(r: Results, device: Device) -> None:
    from smbprotocol.exceptions import SMBException

    holder = DurableClient(device)
    # With no write caching in the lease, the retry has nothing to break.
    holder.lease_state = LEASE_RH
    path = f"{TEST_DIR}\\stale-break.bin"
    conn, sess, tree = holder.connect()
    conn2 = None
    try:
        _, durable = holder.open_durable(tree, path)
        # Without it the reset closes the open, and the retry finds the file
        # free with or without 0078.
        r.check("lease:stale-break: the holder gets a durable open", lambda: durable)
        if not durable:
            return
        lease_break = _awaited_break(conn, sess.session_id)
        conn2, sess2, tree2 = DurableClient(device).connect()
        # An overwrite would break the lease to none, which the retry does not
        # wait for.
        _, create = _plain_open(tree2, path, send=False, overwrite=False)
        request = conn2.send(create, sess2.session_id, tree2.tree_connect_id)
        broken = lease_break.response_event.wait(FREE_OPEN_SECONDS) and _is_break(lease_break)
        r.check("lease:stale-break: the conflicting open breaks the holder's lease", lambda: broken)
        if not broken:
            return
        _reset(conn)

        def granted() -> bool:
            try:
                conn2.receive(request, timeout=FREE_OPEN_SECONDS)
            except SMBException:
                return False
            return True

        r.check("lease:stale-break: the conflicting open is granted at once", granted)
    finally:
        for c in (conn2, conn):
            with contextlib.suppress(Exception):
                c.disconnect()


class LeaseBreakAcknowledgment:
    """Accepts the lease state a lease break notification leaves (MS-SMB2
    2.2.23.2 and 2.2.24.2); smbprotocol has neither message."""

    COMMAND = SMB2_OPLOCK_BREAK

    def __init__(self, notification: bytes) -> None:
        self.lease_key, self.lease_state = struct.unpack_from("<8x16s4xI", notification)

    def pack(self) -> bytes:
        return struct.pack("<H6x16sI8x", 36, self.lease_key, self.lease_state)


def refused_case(r: Results, device: Device, mode: str) -> None:
    from smbprotocol.exceptions import SMBException, SMBResponseException

    holder = DurableClient(device)
    holder.share_access = SHARE_NONE if mode == "exclusive" else SHARE_READ
    left = LEASE_RW
    if mode == "read-caching":
        holder.lease_state, left = LEASE_RH, LEASE_R
    path = f"{TEST_DIR}\\refused-{mode}.bin"
    payload = b"held\n"
    conn, sess, tree = holder.connect()
    conn2 = None
    try:
        handle, durable = holder.open_durable(tree, path)
        if not r.check(f"refused:{mode}: the holder gets a durable open", lambda: durable):
            return
        handle.write(payload, 0)
        file_id = handle.file_id
        lease_break = _awaited_break(conn, sess.session_id)
        conn2, sess2, tree2 = DurableClient(device).connect()
        _, create = _plain_open(tree2, path, send=False, overwrite=False)
        request = conn2.send(create, sess2.session_id, tree2.tree_connect_id)

        def refused() -> bool:
            """The holder's lease loses only its handle caching, which it
            accepts, and the second open then gets its answer."""
            if not lease_break.response_event.wait(FREE_OPEN_SECONDS) or not _is_break(lease_break):
                return False
            accepted = LeaseBreakAcknowledgment(lease_break.response["data"].get_value())
            conn.receive(conn.send(accepted, sess.session_id, tree.tree_connect_id), timeout=FREE_OPEN_SECONDS)
            try:
                conn2.receive(request, timeout=FREE_OPEN_SECONDS)
            except SMBResponseException as error:
                return accepted.lease_state == left and error.status == STATUS_SHARING_VIOLATION
            return False

        if not r.check(f"refused:{mode}: another client's open is refused, and costs the holder its handle caching",
                       refused):
            return

        def dropped():
            """The holder's next session, once its smbd let go of the last."""
            _reset(conn)
            return holder.connect(sess.session_id)

        def restored() -> bool:
            nonlocal file_id
            again = holder.reconnect(tree, path, file_id)
            file_id = again.file_id
            return again.read(0, len(payload)) == payload

        conn, sess, tree = dropped()
        if mode == "read-caching":
            r.check(f"refused:{mode}: the open is gone after a reset",
                    lambda: _reconnect_status(holder, tree, path, file_id) == STATUS_OBJECT_NAME_NOT_FOUND)
            return
        if not r.check(f"refused:{mode}: the holder gets its open back after a reset", restored):
            return
        conn, sess, tree = dropped()
        r.check(f"refused:{mode}: and again after another", restored)
        conn, sess, tree = dropped()

        def taken() -> bool:
            started = time.monotonic()
            try:
                _plain_open(tree2, path, overwrite=False)
            except SMBException:
                return False
            return time.monotonic() - started < FREE_OPEN_SECONDS

        r.check(f"refused:{mode}: another client gets the file while the holder is away", taken)
        r.check(f"refused:{mode}: and the holder then cannot reconnect",
                lambda: _reconnect_status(holder, tree, path, file_id) == STATUS_OBJECT_NAME_NOT_FOUND)
    finally:
        for c in (conn2, conn):
            with contextlib.suppress(Exception):
                c.disconnect()


def _smb2_frame(conn, session_id: int, tree_id: int, message, mid: int) -> bytes:
    """One request as it goes on the wire: NBT session header, then the PDU."""
    from smbprotocol.header import SMB2HeaderRequest

    header = SMB2HeaderRequest()
    header["credit_charge"] = conn._calculate_credit_charge(message)
    header["command"] = message.COMMAND
    header["credit_request"] = 1
    header["message_id"] = mid
    header["session_id"] = session_id
    header["tree_id"] = tree_id
    header["data"] = message.pack()
    pdu = header.pack()
    return struct.pack(">I", len(pdu)) + pdu


def _file_size(device: Device, name: str) -> int:
    fields = device.sh(f"ls -l {shlex.quote(device.root + '/' + TEST_DIR + '/' + name)}").split()
    return int(fields[4])


def _smbd_log(device: Device) -> tuple[str, int]:
    """The smbd log file named by the running smb.conf, and its size now."""
    conf = device.sh("cat /mnt/Memory/samba4/etc/smb.conf")
    log = next(line.split("=", 1)[1].strip() for line in conf.splitlines()
               if line.strip().startswith("log file ="))
    return log, int(device.sh(f"ls -l {shlex.quote(log)}").split()[4])


def _smbd_log_since(device: Device, log: str, start: int, *, keep: str = "") -> str:
    """What smbd logged after start; a debug-logging log can be gigabytes, so
    keep, a device command, can filter it there. Past "max log size" smbd
    renames the log to .old and starts a new one."""
    block = 4096
    tail = f"dd if={{}} bs={block} skip={start // block} 2>/dev/null"
    size = int(device.sh(f"ls -l {shlex.quote(log)}").split()[4])
    command = (tail.format(shlex.quote(log)) if size >= start
               else f"{tail.format(shlex.quote(log + '.old'))}; cat {shlex.quote(log)}")
    return device.sh(f"({command}) | {keep}" if keep else command, check=False)


# 0072 checks every 250 ms and ends the connection once nothing has been read
# or written for 500 ms, so the client's answer to its last reply is read
# first: about 0.75 s after that reply. Allow over 5x that.
SHORT_WRITE_END_SECONDS = 4.0
# Before 0072 waited after its last reply it ended at the next check, at most
# about 0.35 s after; waiting until nothing has been read or written for 500 ms
# ends no sooner than 0.5 s, less the time the replies took to reach this
# client.
SHORT_WRITE_REPLY_WAIT_SECONDS = 0.4
# With a request it cannot finish, it ends the connection 60 s after the catch.
SHORT_WRITE_CAP_SECONDS = 60.0
# smbd checks a WRITE on each read while it arrives, so one that never
# completes is refused once a request after the cut has wholly arrived, about
# 0.3 s here; over 5x that, and well before macOS's ECHO after 10 s without a
# reply.
SHORT_WRITE_PROMPT_SECONDS = 2.0
# How long smb-in-data+pause stops mid-WRITE, its headers already sent.
PAUSE_SECONDS = 5.0
# Missing from the WRITE in short-write+stall: more than the client sends after it.
STALL_CUT = 32768


def _capture(conn, send):
    """Run send() through smbprotocol, so that its requests are registered for
    their replies, but keep their bytes instead of sending them."""
    sent: list[bytes] = []
    real = conn.transport.send
    conn.transport.send = lambda data: sent.append(struct.pack(">I", len(data)) + data)
    try:
        result = send()
    finally:
        conn.transport.send = real
    return result, b"".join(sent)


def _short_stream(write_frame: bytes, following: bytes, cut: int) -> bytes:
    """What macOS puts on the wire when a WRITE's send is cut short: the
    WRITE's frame, its NBT length unchanged, missing its last cut bytes, then
    the requests after it. A server reading the WRITE's length takes the first
    cut bytes of those requests as the end of its data."""
    if not 0 < cut <= len(following) or cut > len(write_frame) - 116:
        raise ValueError(f"cut {cut} does not fit")
    return write_frame[:-cut] + following


def _send_raw(conn, data: bytes) -> None:
    with conn.transport._sock_lock:
        conn.transport._sock.sendall(data)


def _ended_within(conn, start: float, seconds: float) -> float | None:
    """Seconds from start until the server ended the connection
    (smbprotocol's reader saw the end of the stream), or None if it had not
    by start + seconds."""
    while time.monotonic() - start < seconds:
        if not conn._t_worker.is_alive():
            return time.monotonic() - start
        time.sleep(0.1)
    return None


def _status(conn, request, timeout: float = 15) -> int:
    return conn.receive(request, timeout=timeout)["status"].get_value()


def _plain_open(tree, path: str, send: bool = True, delete: bool = False, overwrite: bool = True):
    """An Open of path, created now (overwriting it unless told not to); with
    send=False, the Open and its CREATE request, not sent."""
    from smbprotocol.open import (CreateDisposition, CreateOptions, FilePipePrinterAccessMask,
                                  ImpersonationLevel, Open, ShareAccess)

    handle = Open(tree, path)
    access = FilePipePrinterAccessMask.GENERIC_READ | FilePipePrinterAccessMask.GENERIC_WRITE
    if delete:
        access |= FilePipePrinterAccessMask.DELETE
    created = handle.create(ImpersonationLevel.Impersonation, access, 0x80,
                            ShareAccess.FILE_SHARE_READ | ShareAccess.FILE_SHARE_WRITE
                            | ShareAccess.FILE_SHARE_DELETE,
                            CreateDisposition.FILE_OVERWRITE_IF if overwrite else CreateDisposition.FILE_OPEN_IF,
                            CreateOptions.FILE_NON_DIRECTORY_FILE, send=send)
    return handle if send else (handle, created[0])


def _rename_request(handle, new_path: str):
    """A SET_INFO renaming handle's file to new_path, not sent."""
    from smbprotocol.file_info import FileRenameInformation
    from smbprotocol.open import SMB2SetInfoRequest

    info = FileRenameInformation()
    info["replace_if_exists"] = False
    info["file_name"] = new_path
    request = SMB2SetInfoRequest()
    request["info_type"] = info.INFO_TYPE
    request["file_info_class"] = info.INFO_CLASS
    request["file_id"] = handle.file_id
    request["buffer"] = info
    return request


def _directory_notify(conn, sess, tree, path: str):
    """Leave a CHANGE_NOTIFY pending on path, a directory nothing changes in."""
    from smbprotocol.change_notify import CompletionFilter, SMB2ChangeNotifyRequest
    from smbprotocol.open import (CreateDisposition, CreateOptions, DirectoryAccessMask,
                                  ImpersonationLevel, Open, ShareAccess)

    directory = Open(tree, path)
    directory.create(ImpersonationLevel.Impersonation, DirectoryAccessMask.FILE_LIST_DIRECTORY, 0x10,
                     ShareAccess.FILE_SHARE_READ | ShareAccess.FILE_SHARE_WRITE | ShareAccess.FILE_SHARE_DELETE,
                     CreateDisposition.FILE_OPEN_IF, CreateOptions.FILE_DIRECTORY_FILE)
    notify = SMB2ChangeNotifyRequest()
    notify["output_buffer_length"] = 4096
    notify["file_id"] = directory.file_id
    notify["completion_filter"] = CompletionFilter.FILE_NOTIFY_CHANGE_FILE_NAME
    return conn.send(notify, sess.session_id, tree.tree_connect_id)


def _blocked_lock(device: Device, conn, sess, tree, path: str):
    """A blocking LOCK from conn on a range another client holds; returns that
    client's connection, which keeps holding it. The other client has its own
    client GUID: a second connection with the same one would be taken for the
    first one's replacement."""
    from smbprotocol.open import LockFlags, SMB2LockElement

    holder_conn, _, holder_tree = DurableClient(device).connect(encrypt=False)
    element = SMB2LockElement()
    element["offset"] = 0
    element["length"] = 1
    element["flags"] = LockFlags.SMB2_LOCKFLAG_EXCLUSIVE_LOCK | LockFlags.SMB2_LOCKFLAG_FAIL_IMMEDIATELY
    _plain_open(holder_tree, path).lock([element])
    mine = _plain_open(tree, path)
    element["flags"] = LockFlags.SMB2_LOCKFLAG_EXCLUSIVE_LOCK
    lock, _ = mine.lock([element], send=False)
    conn.send(lock, sess.session_id, tree.tree_connect_id)
    return holder_conn


def short_write_case(r: Results, device: Device, mode: str) -> None:
    """A WRITE whose data is cut short, the way macOS sends one, with the
    client's next requests inside the data and after it. 0072 must write
    nothing and never answer the WRITE, answer every request sent after it
    (macOS refuses a Time Machine reconnect while a CREATE, CLOSE or rename
    waits for its reply), then end the connection; the reconnect restores the
    durable open and the WRITE sent again lands in full."""
    from smbprotocol.connection import SMB2Echo

    client = DurableClient(device)
    name = f"{mode}.bin"
    path = f"{TEST_DIR}\\{name}"
    before = set(_smbd_children(device))
    # Unencrypted, as macOS sends by default: 0072 does not check encrypted
    # sessions.
    conn1, sess1, tree1 = client.connect(encrypt=False)
    sid, tid = sess1.session_id, tree1.tree_connect_id
    others = []
    try:
        handle, granted = client.open_durable(tree1, path)
        r.check(f"{mode}: durable handle granted the requested timeout", lambda: granted)
        mine = sorted(set(_smbd_children(device)) - before)
        r.check(f"{mode}: the connection has its own smbd", lambda: len(mine) == 1)
        if len(mine) != 1 or not granted:
            return
        created = (f"{mode}-1.bin", f"{mode}-2.bin")
        closed = renamed = None
        if mode == "short-write":
            device.sh(f"mkdir -p {shlex.quote(device.root + '/' + TEST_DIR + '/watched')}")
            _directory_notify(conn1, sess1, tree1, f"{TEST_DIR}\\watched")
            closed = _plain_open(tree1, f"{TEST_DIR}\\{mode}-closed.bin")
            renamed = _plain_open(tree1, f"{TEST_DIR}\\{mode}-old.bin", delete=True)
        if mode == "short-write+lock":
            others.append(_blocked_lock(device, conn1, sess1, tree1, f"{TEST_DIR}\\locked.bin"))
        log, log_start = _smbd_log(device)
        data = b"A" * 65536

        def capture_write(offset: int, size: int):
            message, _ = handle.write(data[:size], offset, send=False)
            return _capture(conn1, lambda: conn1.send(message, sid, tid))

        write, write_bytes = capture_write(0, len(data))
        writes = [write]
        # What the client writes after the reconnect.
        replayed = data
        answered = []

        def capture(message, tree_id=tid):
            answered.append(_capture(conn1, lambda: conn1.send(message, sid, tree_id)))
            return answered[-1][1]

        if mode == "short-write+lost":
            # The data holds the next request's header, but what follows it
            # is no request: where the client's next request starts is unknown.
            _, echo = _capture(conn1, lambda: conn1.send(SMB2Echo(), sid))
            cuts = [4096]
            # A correct WRITE holding that header is refused the same way,
            # once: sent again on the new session, whose ID the header does
            # not carry, it is written.
            replayed = data[:1024] + echo + data[1024 + len(echo):]
            stream = _short_stream(write_bytes, echo + b"B" * (4096 - len(echo)) + b"C" * 8192, 4096)
        elif mode == "short-write+twice":
            # A second short WRITE straddling the end of the first: smbd reads it
            # partly from the rest of the first and partly from the socket, and
            # finds it short too. (One wholly inside the first's data would end
            # the first's frame walk mid-request, so smbd discards from there.)
            second, second_bytes = capture_write(len(data), 8192)
            writes.append(second)
            echo = capture(SMB2Echo(), 0)
            following = echo + capture(_plain_open(tree1, f"{TEST_DIR}\\{created[0]}", send=False)[1])
            cuts = [2000, len(echo) + 10]
            stream = _short_stream(write_bytes, _short_stream(second_bytes, following, cuts[1]), cuts[0])
            created = created[:1]
        elif mode == "short-write+stall":
            # Fewer bytes follow the cut than the WRITE is missing, and the
            # client then waits: the WRITE's frame never completes.
            following = capture(_plain_open(tree1, f"{TEST_DIR}\\{created[0]}", send=False)[1])
            following += capture(SMB2Echo(), 0)
            cuts = [STALL_CUT]
            stream = write_bytes[:-STALL_CUT] + following
            created = created[:1]
        else:
            first = capture(_plain_open(tree1, f"{TEST_DIR}\\{created[0]}", send=False)[1])
            following = first + capture(SMB2Echo(), 0)
            if closed is not None:
                close, _ = closed.close(send=False)
                following += capture(close)
                following += capture(_rename_request(renamed, f"{TEST_DIR}\\{mode}-new.bin"))
            last = capture(_plain_open(tree1, f"{TEST_DIR}\\{created[1]}", send=False)[1])
            following += last
            # The last CREATE straddles the end of the WRITE's frame: its first
            # 10 bytes are in the WRITE's data, the rest after it.
            cuts = [len(following) - len(last) + 10]
            stream = _short_stream(write_bytes, following, cuts[0])
        sent = time.monotonic()
        _send_raw(conn1, stream)
        for request, _ in answered:
            r.check(f"{mode}: the request after the WRITE, command {request.message['command'].get_value():#x} "
                    f"mid {request.message['message_id'].get_value()}, is answered",
                    lambda request=request: _status(conn1, request) == 0)
        if mode == "short-write+stall":
            waited = time.monotonic() - sent
            r.check(f"{mode}: answered without waiting for the rest of the WRITE ({waited:.1f} s)",
                    lambda: waited < SHORT_WRITE_PROMPT_SECONDS)
        if mode == "short-write+lock":
            ended = _ended_within(conn1, sent, SHORT_WRITE_CAP_SECONDS + 6)
            r.check(f"{mode}: smbd ended the connection only after its 60 s limit ({ended} s)",
                    lambda: ended is not None and ended >= SHORT_WRITE_CAP_SECONDS - 1)
        else:
            ended = _ended_within(conn1, time.monotonic(), SHORT_WRITE_END_SECONDS)
            r.check(f"{mode}: smbd ended the connection after its last reply ({ended} s)",
                    lambda: ended is not None)
            if answered:
                r.check(f"{mode}: smbd waited after its last reply before ending the connection",
                        lambda: ended is None or ended >= SHORT_WRITE_REPLY_WAIT_SECONDS)
        for request in writes:
            r.check(f"{mode}: WRITE mid {request.message['message_id'].get_value()} was never answered",
                    lambda request=request: request.response is None)
        r.check(f"{mode}: nothing was written", lambda: _file_size(device, name) == 0)
        logged = _smbd_log_since(device, log, log_start)
        mids = [request.message["message_id"].get_value() for request in writes]
        if mode == "short-write+lost":
            expected = [f"tc_desync: WRITE mid {mids[0]} holds the header of a later request",
                        "(rest discarded, 1 short WRITEs"]
        else:
            expected = [f"tc_desync: WRITE mid {mid} is {cut} bytes short" for mid, cut in zip(mids, cuts)]
            expected.append(f"(rest answered, {len(writes)} short WRITEs, {len(answered)} requests read")
        if mode == "short-write+lock":
            expected.append("pending: SMB2_OP_LOCK")
        for line in expected:
            r.check(f"{mode}: smbd logged {line!r}", lambda line=line: line in logged)
        for done in (() if mode == "short-write+lost" else created):
            r.check(f"{mode}: {done} was created", lambda done=done: _file_size(device, done) == 0)
        if renamed is not None:
            r.check(f"{mode}: the rename after the WRITE was done",
                    lambda: _file_size(device, f"{mode}-new.bin") == 0
                    and device.sh(f"ls {shlex.quote(device.root + '/' + TEST_DIR + '/' + mode + '-old.bin')} "
                                  "2>/dev/null", check=False).strip() == "")
        # smbprotocol closes its socket when it reads the end of the stream,
        # which ends the connection on the device as the Mac does.
        with contextlib.suppress(OSError):
            _reset(conn1)
        if ended is not None:
            r.check(f"{mode}: smbd logged that the client then ended the connection",
                    lambda: "tc_desync: the client ended the connection" in _smbd_log_since(device, log, log_start))
        conn2, _, tree2 = client.connect(encrypt=False)
        try:
            def full_write() -> bool:
                again = client.reconnect(tree2, path, handle.file_id)
                again.write(replayed, 0)
                back = again.read(0, len(replayed))
                again.close()
                return back == replayed

            what = "the old session's header inside" if replayed != data else "a full write"
            r.check(f"{mode}: the reconnect restores the open and {what} lands", full_write)
        finally:
            with contextlib.suppress(Exception):
                conn2.disconnect()
    finally:
        for other in others:
            with contextlib.suppress(Exception):
                other.disconnect()
        with contextlib.suppress(Exception):
            conn1.disconnect()


def write_case(r: Results, device: Device, mode: str) -> None:
    """Data holding SMB2 headers that are not the client's next request must
    be written as sent: a far message ID, a wrong structure size, a response,
    another session and a message ID the client used long ago. With +pause
    the client stops mid-WRITE with those headers already sent: smbd checks
    each partial read and must not take it for a short WRITE."""
    from smbprotocol.connection import SMB2Echo

    if mode.startswith("short-write"):
        short_write_case(r, device, mode)
        return
    if mode == "smb-in-data+compound":
        compound_write_case(r, device, mode)
        return
    client = DurableClient(device)
    path = f"{TEST_DIR}\\{mode}.bin"
    # Unencrypted: 0072 does not check encrypted PDUs.
    conn1, sess1, tree1 = client.connect(encrypt=False)
    try:
        handle, granted = client.open_durable(tree1, path)
        r.check(f"{mode}: durable handle granted the requested timeout", lambda: granted)
        mid = conn1.sequence_window["low"]
        echo = SMB2Echo()
        far = _smb2_frame(conn1, sess1.session_id, 0, echo, mid + 100000)
        near = bytearray(_smb2_frame(conn1, sess1.session_id, 0, echo, mid + 1))
        size65 = bytes(near[:8]) + struct.pack("<H", 65) + bytes(near[10:])
        as_response = bytes(near[:20]) + bytes([near[20] | 0x01]) + bytes(near[21:])
        other_session = _smb2_frame(conn1, sess1.session_id + 1, 0, echo, mid + 1)
        stale = _smb2_frame(conn1, sess1.session_id, 0, echo, 1)
        data = b"".join(b"A" * 1024 + frame
                        for frame in (far, size65, as_response, other_session, stale)) + b"A" * 1024
        write, _ = handle.write(data, 0, send=False)

        def written() -> bool:
            if mode == "smb-in-data+pause":
                request, frame = _capture(conn1, lambda: conn1.send(write, sess1.session_id,
                                                                    tree1.tree_connect_id))
                # Every header is sent before the pause; the last 512 bytes after it.
                _send_raw(conn1, frame[:-512])
                time.sleep(PAUSE_SECONDS)
                _send_raw(conn1, frame[-512:])
            else:
                request = conn1.send(write, sess1.session_id, tree1.tree_connect_id)
            # A refused WRITE is never answered: time out instead of hanging.
            response = conn1.receive(request, timeout=30)
            return response["status"].get_value() == 0 and handle.read(0, len(data)) == data

        r.check(f"{mode}: the data is written as sent", written)
        handle.close()
    finally:
        with contextlib.suppress(Exception):
            conn1.disconnect()


def compound_write_case(r: Results, device: Device, mode: str) -> None:
    """A WRITE with a CLOSE chained after it in one compound, its data ending
    in what looks like an NBT header (a 0x00 byte, then a length of 128): the
    CLOSE's header, with the session's ID, follows the data in the same PDU.
    0072 must not take the WRITE for a short one; both are answered and the
    data is written."""
    from smbprotocol.open import CreateDisposition

    client = DurableClient(device)
    path = f"{TEST_DIR}\\{mode}.bin"
    # 4096 bytes: the WRITE needs no padding, so those 4 bytes sit right
    # before the CLOSE's header.
    data = b"A" * 4092 + b"\x00\x00\x00\x80"
    # Unencrypted: 0072 does not check encrypted PDUs.
    conn1, sess1, tree1 = client.connect(encrypt=False)
    try:
        handle = _plain_open(tree1, path)
        write, _ = handle.write(data, 0, send=False)
        close, _ = handle.close(send=False)
        requests = conn1.send_compound([write, close], sess1.session_id, tree1.tree_connect_id)
        r.check(f"{mode}: the WRITE and the CLOSE are both answered with success",
                lambda: [_status(conn1, request, timeout=30) for request in requests] == [0, 0])

        def written() -> bool:
            from smbprotocol.open import (CreateOptions, FilePipePrinterAccessMask, ImpersonationLevel,
                                          Open, ShareAccess)

            again = Open(tree1, path)
            again.create(ImpersonationLevel.Impersonation, FilePipePrinterAccessMask.GENERIC_READ, 0x80,
                         ShareAccess.FILE_SHARE_READ, CreateDisposition.FILE_OPEN,
                         CreateOptions.FILE_NON_DIRECTORY_FILE)
            back = again.read(0, len(data))
            again.close()
            return back == data

        r.check(f"{mode}: the data is written as sent", written)
    finally:
        with contextlib.suppress(Exception):
            conn1.disconnect()


def delete_on_close_case(r: Results, device: Device, mode: str) -> None:
    """A FILE_DELETE_ON_CLOSE file closed by smbd at session teardown, not by
    a client CLOSE, must still be deleted."""
    from smbprotocol.open import (CreateDisposition, CreateOptions, FilePipePrinterAccessMask,
                                  ImpersonationLevel, Open, ShareAccess)

    name = f"doc-{mode}.bin"
    on_disk = f"{device.root}/{TEST_DIR}/{name}"
    conn, sess, tree = DurableClient(device).connect()
    try:
        handle = Open(tree, f"{TEST_DIR}\\{name}")
        handle.create(ImpersonationLevel.Impersonation,
                      FilePipePrinterAccessMask.GENERIC_READ | FilePipePrinterAccessMask.GENERIC_WRITE
                      | FilePipePrinterAccessMask.DELETE,
                      0x80, ShareAccess.FILE_SHARE_READ | ShareAccess.FILE_SHARE_DELETE,
                      CreateDisposition.FILE_OVERWRITE_IF,
                      CreateOptions.FILE_NON_DIRECTORY_FILE | CreateOptions.FILE_DELETE_ON_CLOSE)
        handle.write(b"delete me\n", 0)
        r.check(f"doc:{mode}: the file exists while open",
                lambda: device.sh(f"ls {shlex.quote(on_disk)}", check=False).strip() != "")
        if mode.endswith("+ipc-tdis"):
            _ipc_connect_disconnect(device, sess)
        if mode.startswith("logoff"):
            # A bare SMB2 LOGOFF: smbprotocol's default first closes every open
            # and tree, which would delete the file through a normal CLOSE.
            sess.disconnect(close=False)
            time.sleep(2)
        else:
            _reset(conn)
            time.sleep(3)
        r.check(f"doc:{mode}: smbd deleted the file at session teardown",
                lambda: device.sh(f"ls {shlex.quote(on_disk)} 2>/dev/null", check=False).strip() == "")
    finally:
        with contextlib.suppress(Exception):
            conn.disconnect()


def _set_basic_info(handle, info) -> None:
    """SMB2 SET_INFO on an open handle (smbprotocol's Open has no set_info)."""
    from smbprotocol.open import SMB2SetInfoRequest, SMB2SetInfoResponse

    request = SMB2SetInfoRequest()
    request["info_type"] = info.INFO_TYPE
    request["file_info_class"] = info.INFO_CLASS
    request["file_id"] = handle.file_id
    request["buffer"] = info
    sent = handle.connection.send(request, handle.tree_connect.session.session_id,
                                  handle.tree_connect.tree_connect_id)
    SMB2SetInfoResponse().unpack(handle.connection.receive(sent)["data"].get_value())


def _query_basic_info(handle):
    """SMB2 QUERY_INFO FileBasicInformation on an open handle."""
    from smbprotocol.file_info import FileBasicInformation
    from smbprotocol.open import SMB2QueryInfoRequest, SMB2QueryInfoResponse

    info = FileBasicInformation()
    request = SMB2QueryInfoRequest()
    request["info_type"] = info.INFO_TYPE
    request["file_info_class"] = info.INFO_CLASS
    request["file_id"] = handle.file_id
    request["output_buffer_length"] = len(info)
    sent = handle.connection.send(request, handle.tree_connect.session.session_id,
                                  handle.tree_connect.tree_connect_id)
    response = SMB2QueryInfoResponse()
    response.unpack(handle.connection.receive(sent)["data"].get_value())
    return response.parse_buffer(FileBasicInformation)


def settime_case(r: Results, device: Device, mode: str) -> None:
    """Set a file's last-write time on an open handle; a new handle must read it back."""
    from smbprotocol.exceptions import SMBResponseException
    from smbprotocol.file_info import FileBasicInformation
    from smbprotocol.open import (CreateDisposition, CreateOptions, FilePipePrinterAccessMask,
                                  ImpersonationLevel, Open, ShareAccess)

    path = f"{TEST_DIR}\\settime-{mode}.bin"
    share = ShareAccess.FILE_SHARE_READ | ShareAccess.FILE_SHARE_WRITE
    conn, _, tree = DurableClient(device).connect()
    try:
        created = Open(tree, path)
        created.create(ImpersonationLevel.Impersonation,
                       FilePipePrinterAccessMask.GENERIC_READ | FilePipePrinterAccessMask.GENERIC_WRITE,
                       0x80, share, CreateDisposition.FILE_OVERWRITE_IF, CreateOptions.FILE_NON_DIRECTORY_FILE)
        created.write(b"settime\n", 0)
        created.close()
        if mode == "data":
            access = FilePipePrinterAccessMask.GENERIC_READ | FilePipePrinterAccessMask.GENERIC_WRITE
        else:
            access = (FilePipePrinterAccessMask.FILE_READ_ATTRIBUTES
                      | FilePipePrinterAccessMask.FILE_WRITE_ATTRIBUTES)
        handle = Open(tree, path)
        handle.create(ImpersonationLevel.Impersonation, access, 0x80, share,
                      CreateDisposition.FILE_OPEN, CreateOptions.FILE_NON_DIRECTORY_FILE)
        info = FileBasicInformation()
        for field in ("creation_time", "last_access_time", "change_time", "file_attributes"):
            info[field] = 0  # 0 leaves the value unchanged
        info["last_write_time"] = SETTIME_FILETIME

        def accepted() -> bool:
            try:
                _set_basic_info(handle, info)
                return True
            except SMBResponseException as error:
                print(f"    settime:{mode}: SET_INFO failed 0x{error.status:08x}", flush=True)
                return False

        r.check(f"settime:{mode}: SET_INFO accepts the last-write time", accepted)
        handle.close()
        check = Open(tree, path)
        check.create(ImpersonationLevel.Impersonation, FilePipePrinterAccessMask.FILE_READ_ATTRIBUTES,
                     0x80, share, CreateDisposition.FILE_OPEN, CreateOptions.FILE_NON_DIRECTORY_FILE)
        try:
            r.check(f"settime:{mode}: a new handle reads the time back",
                    lambda: _query_basic_info(check)["last_write_time"].get_value() == SETTIME_FILETIME)
        finally:
            check.close()
    finally:
        with contextlib.suppress(Exception):
            conn.disconnect()


def _refused_open(device: Device, path: str) -> bool:
    """Whether another client's open of path is refused for its share mode."""
    from smbprotocol.exceptions import SMBResponseException

    conn, _, tree = DurableClient(device).connect()
    try:
        _plain_open(tree, path, overwrite=False)
    except SMBResponseException as error:
        return error.status == STATUS_SHARING_VIOLATION
    finally:
        with contextlib.suppress(Exception):
            conn.disconnect()
    return False


def mac_stall_case(r: Results, device: Device, mount_dir: Path, stall: int) -> None:
    """Stop the smbd serving the mount while a write is pending; resume it after
    macOS has opened a new session, which must reconnect the held handle, and
    one of a file locked with O_EXLOCK that another client tried to open (0090),
    as Time Machine holds a sparsebundle's "lock" file."""
    before = _smbd_children(device)
    mount("smb", device, mount_dir)
    locked = None
    try:
        path = mount_dir / TEST_DIR / "stall.txt"
        path.write_text("start\n")
        held = open(path, "r+")
        held.read()
        held.write("before\n")
        held.flush()
        os.fsync(held.fileno())
        mine = sorted(set(_smbd_children(device)) - set(before))
        r.check("mac: the mount has its own smbd", lambda: len(mine) == 1)
        if len(mine) != 1:
            held.close()
            return
        locked = os.open(path.with_name("locked.txt"), os.O_RDWR | os.O_CREAT | os.O_EXLOCK, 0o600)
        os.write(locked, b"before\n")
        os.fsync(locked)
        r.check("mac: another client's open of a locked file is refused",
                lambda: _refused_open(device, f"{TEST_DIR}\\locked.txt"))
        device.sh(f"kill -STOP {mine[0]}")
        outcome: dict[str, str] = {}

        def pending_write() -> None:
            try:
                held.write("during\n")
                held.flush()
                os.fsync(held.fileno())
                outcome["write"] = "ok"
            except OSError as error:
                outcome["write"] = str(error)

        writer = threading.Thread(target=pending_write)
        try:
            writer.start()
            time.sleep(stall)
            during = set(_smbd_children(device)) - set(before) - {mine[0]}
            r.check("mac: macOS opened a new session during the stall", lambda: bool(during))
        finally:
            device.sh(f"kill -CONT {mine[0]}")
        writer.join(240)
        r.check("mac: the pending write completed", lambda: outcome.get("write") == "ok")

        def contents() -> bool:
            held.seek(0)
            return held.read() == "start\nbefore\nduring\n"

        r.check("mac: the held handle reads all writes", contents)
        with contextlib.suppress(OSError):
            held.close()
        r.check("mac: a new open reads all writes", lambda: path.read_text() == "start\nbefore\nduring\n")

        def still_locked() -> bool:
            os.write(locked, b"after\n")
            os.fsync(locked)
            return os.pread(locked, 100, 0) == b"before\nafter\n"

        r.check("mac: the locked file is still open", still_locked)
    finally:
        if locked is not None:
            with contextlib.suppress(OSError):
                os.close(locked)
        unmount(mount_dir)


def serves_client(fstat: str) -> bool:
    """Whether fstat output lists a connected TCP socket. A connection prints
    both ends joined by "<->" (or "-->"), the device's first on NetBSD 4 and
    the client's first on NetBSD 6; a listener prints only its own address,
    and every forked child holds the parent's. Unix sockets print "<->" too."""
    return any(" stream tcp " in line and ("<->" in line or "-->" in line) for line in fstat.splitlines())


def _scavengers(device: Device, old: list[int], clock=time.monotonic, sleep=time.sleep) -> list[int]:
    """The smbd parent's children that serve no client, once the old smbds
    have exited (a reset connection's smbd serves none while it closes its
    files) and the parent has forked its scavenger: one, polled for briefly."""
    deadline = clock() + OLD_SMBD_EXIT_SECONDS
    while True:
        children = _smbd_children(device)
        helpers = [] if set(old) & set(children) else [
            pid for pid in children if not serves_client(device.sh(f"/usr/bin/fstat -p {pid}", check=False))]
        if len(helpers) == 1 or clock() >= deadline:
            return helpers
        sleep(1)


def _smbd_children(device: Device) -> list[int]:
    """PIDs of the smbd parent's children, by ps (the devices lack pgrep)."""
    rows = device_processes.parse(device.sh(device_processes.COMMAND))
    managers = {row.pid for row in rows if row.ucomm == "service" and row.argv[:2] == ("service:", "role=manager")}
    parents = {row.pid for row in rows if row.ppid in managers and row.ucomm == "smbd"}
    return [row.pid for row in rows if row.ppid in parents]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default=".env")
    parser.add_argument("--share", help="share name (default: TC_SHARE_NAME, else the only share)")
    parser.add_argument("--stall", type=int, default=60,
                        help="seconds to stop the Mac mount's smbd (0 skips the macOS case)")
    parser.add_argument("--case", action="append", choices=CASES + ("mac",),
                        help="run only these cases (repeatable; default: all)")
    args = parser.parse_args()
    wanted = set(args.case or CASES + ("mac",))
    device = Device(parse_env_file(Path(args.env)), args.share)
    test_dir = f"{device.root}/{TEST_DIR}"
    results = Results()
    threading.excepthook = _quiet_dropped_socket
    logging.getLogger("smbprotocol.connection").addFilter(_QuietDroppedSocketLog())
    work = Path(tempfile.mkdtemp(prefix="tc-durable-"))
    device.sh(f"rm -rf {shlex.quote(test_dir)} && mkdir {shlex.quote(test_dir)} && chmod 777 {shlex.quote(test_dir)}")
    try:
        for mode in DROP_MODES:
            if mode in wanted:
                drop_case(results, device, mode)
        if "stopped+previous" in wanted:
            stopped_previous_case(results, device)
        if "killed+previous" in wanted:
            killed_previous_case(results, device)
        if "late-tree" in wanted:
            late_tree_case(results, device)
        for mode in WRITE_MODES:
            if mode in wanted:
                write_case(results, device, mode)
        for mode in DELETE_ON_CLOSE_MODES:
            if f"doc:{mode}" in wanted:
                delete_on_close_case(results, device, mode)
        for mode in SETTIME_MODES:
            if f"settime:{mode}" in wanted:
                settime_case(results, device, mode)
        if "timemachine" in wanted:
            time_machine_case(results, device)
        for mode in RENAME_MODES:
            if f"rename:{mode}" in wanted:
                rename_case(results, device, mode)
        if "expiry" in wanted:
            expiry_case(results, device)
        for mode in ORPHAN_MODES:
            if f"orphan:{mode}" in wanted:
                orphan_case(results, device, mode)
        if "lease:stale-break" in wanted:
            stale_break_case(results, device)
        for mode in REFUSED_MODES:
            if f"refused:{mode}" in wanted:
                refused_case(results, device, mode)
        if args.stall and "mac" in wanted:
            mac_stall_case(results, device, work / "smb", args.stall)
    finally:
        device.sh(f"rm -rf {shlex.quote(test_dir)}", check=False)
        # A mount that stayed keeps its folder: unmount() said so.
        with contextlib.suppress(OSError):
            (work / "smb").rmdir()
        with contextlib.suppress(OSError):
            work.rmdir()
    print(f"RESULT pass={results.passed} fail={len(results.failed)}")
    return 1 if results.failed else 0


if __name__ == "__main__":
    sys.exit(main())
