"""Real clients on a server whose disk stops answering for a while.

    .venv/bin/python -m tests.samba.stall_clients [--smbd FILE] [--stall SECONDS ...]
        [--dead] [--client NAME ...]

Needs a Mac with the .venv's smbprotocol and Docker 27 or newer, with IPv6 not
turned off in its settings (each case makes an IPv6 network); no device. Each case runs
the patched smbd (a Linux build of the same series, `tests.samba.run smbd`) in a
container of its own, with a share on a disk that can be frozen: every smbd,
old and new, then waits in its next call on a file there (stall_disk.c lists
which), while sockets, locks and logs keep working. A client opens a file, the
disk freezes for SECONDS, the client notices by its own timers and reconnects,
and once the disk is back its open file must take a write, a folder must list
and a new file must appear. Slow is fine; a lost mount or a failed file is not.

- timemachine, mac: this Mac's SMB client, mounted with and without the
  timemachine option. A Time Machine mount gives up without any reconnect when
  a request it cannot repeat (a lone create, close, lock or set-info) is in
  flight, whatever the server does. Listing a folder can send a lone create too,
  so that mount only writes and looks a file up.
- linux: the Linux kernel's client, in a container.
- windows, windows-old, mac-old, mac-new: no such client here, or none that can
  be made to do this, so a login that names the old session is sent as they send
  it, and what comes back is held against their limits (RULES). windows and
  mac-old reach smbd over IPv6, every other client over IPv4.
- gone: a client that hangs up while its login waits for the old session. Its
  smbd must wait on, then end as soon as the disk is back and that session
  closes. It meets only the disk that stops for good, which thaws for it.

With --dead, or with neither option, the disk also stops for good, for the
played clients only: each must have its login answered when RULES says, and
those that are still there then get to a share on another disk.

Let a run finish: a frozen mount also holds up `mount` and `df` for everyone on
the Mac, and one left behind keeps doing so for ten minutes.

A stall is measured from the freeze. A Mac needs about 48 s of it to notice, so
its login waits SECONDS - 48; the clients played here log in at once.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.samba.links_device import Results

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
USER, SHARE, SPARE_SHARE = "root", "disk", "spare"
# One for every run, for servers that live minutes on 127.0.0.1: the Mac keeps
# one password per user and server name, so mounts with two at a time are
# refused. The hash is its NT hash, as smbpasswd stores it.
PASSWORD, PASSWORD_HASH = "throwaway", "04BC1C2817E9EA63FCF1F17DAACB4329"
SMBPASSWD = f"{USER}:0:{'X' * 32}:{PASSWORD_HASH}:[U          ]:LCT-00000001:\n"
# Every client is back well within this once the disk answers again: Linux
# waits out its retry timers, a Mac reconnects a second time.
RECOVERY_SECONDS = 60
STALLS_SECONDS = (30, 100, 150, 300)
# A login is answered at most this long after the tick that decides it.
ANSWER_SLACK_SECONDS = 10
# The "gone" client's login is waiting this long after it was sent, and an smbd
# that does not wait has ended this long after its client hung up.
GONE_STEP_SECONDS = 5
# With both steps done, the disk back and this over, the login's first tick (50 s)
# is still to come: that would end its smbd as well.
GONE_ENDS_SECONDS = 10
LINUX_DOCKERFILE = ("FROM debian:bookworm-slim\nRUN apt-get update -qq && apt-get install -y -qq "
                    "--no-install-recommends cifs-utils python3-minimal >/dev/null\n")
IPV4, IPV6 = "127.0.0.1", "::1"  # where a server's port is published
STATUS_PENDING = 0x103
SMB2_SESSION_SETUP, SMB2_TREE_CONNECT = 1, 3

# As on the device, apart from paths and its disk helpers. The VFS modules the
# clients meet are the device's; acl_xattr and xattr_tdb only move where
# metadata is stored.
SMB_CONF = f"""[global]
    security = user
    map to guest = Never
    ea support = yes
    passdb backend = smbpasswd:/ram/private/smbpasswd
    min protocol = SMB2
    max protocol = SMB3
    server smb encrypt = off
    server multi channel support = no
    load printers = no
    disable spoolss = yes
    pid directory = /ram/var
    lock directory = /ram/locks
    state directory = /ram/var
    cache directory = /ram/var
    private dir = /ram/private
    ncalrpc dir = /ram/ncalrpc
    log file = /ram/var/log.smbd
    log level = 1
    smb ports = 445
    deadtime = 720
    aio read size = 1
    aio write size = 1
    smb3 directory leases = no
    reset on zero vc = yes
    posix locking = no
    kernel oplocks = no
    kernel share modes = no
    fruit:aapl = yes
    fruit:nfs_aces = no
[{SHARE}]
    path = /srv/disk
    read only = no
    valid users = {USER}
    force user = {USER}
    vfs objects = catia fruit streams_xattr aio_fork
    aio_fork:max_children = 2
    fruit:resource = file
    fruit:metadata = stream
    fruit:time machine = yes
    mangled names = no
[{SPARE_SHARE}]
    path = /ram/spare
    read only = no
    valid users = {USER}
    force user = {USER}
    vfs objects = catia fruit streams_xattr aio_fork
"""
START = """set -e
mkdir -p /ram/var /ram/locks /ram/private /ram/ncalrpc /ram/spare /srv/disk/folder
echo > /srv/disk/folder/entry; chmod -R 777 /srv/disk
(umask 077; cat /in/smbpasswd > /ram/private/smbpasswd)
gcc -O1 -shared -fPIC -o /disk.so /in/stall_disk.c -ldl
exec env LD_PRELOAD=/disk.so /in/smbd -F --no-process-group -s /in/smb.conf
"""

# Runs on the mounted share, on the Mac or in the Linux container: prints a line
# when the open file is ready, waits for one, then works through the stall. An
# error is retried, as a program or a person would; a lost Mac mount never
# recovers, and its empty mount point does not list "entry".
WORKER = """
import json, os, sys, threading, time
root, limit, jobs = sys.argv[1], float(sys.argv[2]), sys.argv[3].split(",")
held = open(root + "/held", "w+b", buffering=0)
held.write(b"A" * 65536); os.fsync(held.fileno())
print("ready", flush=True); sys.stdin.readline()
start, results = time.monotonic(), {}
def write():
    held.seek(0); held.write(b"B" * 65536); os.fsync(held.fileno()); held.seek(0)
    return held.read(65536) == b"B" * 65536
def list_folder():
    return "entry" in os.listdir(root + "/folder")
def stat():
    return os.stat(root + "/folder/entry").st_size == 1
def create():
    with open(root + "/new", "wb") as new:
        return new.write(b"C") == 1
def attempt(name, work):
    errors = []
    while time.monotonic() - start < limit:
        try:
            if work():
                results[name] = {"seconds": time.monotonic() - start, "errors": errors}
                return
            errors.append("wrong answer")
        except OSError as error:
            errors.append(error.strerror)
        time.sleep(2)
work = {"write": write, "stat": stat, "list": list_folder, "create": create}
threads = [threading.Thread(target=attempt, args=(job, work[job]), daemon=True) for job in jobs]
for thread in threads: thread.start()
for thread in threads: thread.join(max(0, start + limit - time.monotonic()))
print(json.dumps(results), flush=True); os._exit(0)
"""


@dataclasses.dataclass(frozen=True)
class Reply:
    """One answer to the login: seconds since it was sent, status, credits."""
    seconds: float
    status: int
    credits: int


@dataclasses.dataclass(frozen=True)
class Rule:
    """A client's newest dialect, how long it waits for a login (its last
    session setup, the one that waits for the old session) and then for the
    share, and when smbd answers a login that would wait on (patch 0074)."""
    dialect: int
    silence: float  # without any reply
    pending: float | None  # in all once STATUS_PENDING came; None: it must not be sent one
    share: float
    answer: float
    host: str = IPV4  # the server's address for it
    apple: bool = False  # it sends the "AAPL" create context
    restarts: bool = False  # each STATUS_PENDING starts silence again


RULES = {
    # SessTimeout and ExtendedSessTimeout's default, "SMB 2.x and SMB 3.0
    # Timeouts in Windows" on Microsoft's openspecification blog. Linux 3.1.1
    # clients look the same to smbd, and wait 180 s whatever they get.
    "windows": Rule(dialect=0x0311, silence=60, pending=240, share=60, answer=150, host=IPV6),
    # Windows 8.1 and older.
    "windows-old": Rule(dialect=0x0302, silence=60, pending=240, share=60, answer=50),
    # Apple's SMBClient sources: macOS 11.1's offers nothing newer than 3.0.2,
    # and has SMB_SEND_WAIT_TIMO and SMB_RESP_WAIT_TIMO, which is what its first
    # read of the share gets; the share step just before it may get more. No
    # older source is published, but Samba stopped sending STATUS_PENDING for
    # logins in 2019 because macOS of the time miscounted its credits.
    "mac-old": Rule(dialect=0x0302, silence=120, pending=None, share=35, answer=100, host=IPV6,
                    apple=True),
    # From macOS 11.3 on; a whole reconnect may take 600 s. What it does with a
    # stall is seen on this Mac ("mac"); it is played for the disk that stops
    # for good, which would leave the Mac with a dead mount.
    "mac-new": Rule(dialect=0x0311, silence=120, pending=600, share=45, answer=600, apple=True, restarts=True),
}


def gives_up(rule: Rule, replies: list[Reply], share: float | None) -> str | None:
    """Why a client with this rule loses the connection, or None if it gets its
    share. share is how long the tree connect took, None if it was never
    answered."""
    deadline = rule.silence
    for reply in replies:
        if reply.seconds > deadline:
            break
        if reply.status == 0:
            if share is None:
                return f"no share within {rule.share:.0f} s of the login"
            return None if share <= rule.share else f"the share took {share:.0f} s, more than {rule.share:.0f}"
        if reply.status != STATUS_PENDING:
            return f"the login failed with {reply.status:#010x}"
        if rule.pending is None:
            return f"sent STATUS_PENDING after {reply.seconds:.0f} s"
        deadline = min(rule.pending, reply.seconds + rule.silence) if rule.restarts else rule.pending
    return f"no login answer by {deadline:.0f} s"


def not_answered_when_due(rule: Rule, replies: list[Reply]) -> str | None:
    """What is wrong with the answer to a login whose old session never
    closes, or None if it came at this client's last tick, which smbd's own
    clock times."""
    from tests.samba.durable_device import DEVICE_CLOCK_SLEW

    if not replies or replies[-1].status == STATUS_PENDING:
        return f"no login answer by {rule.answer + ANSWER_SLACK_SECONDS:.0f} s"
    if not rule.answer * (1 - DEVICE_CLOCK_SLEW) <= replies[-1].seconds < rule.answer + ANSWER_SLACK_SECONDS:
        return f"the login was answered after {round(replies[-1].seconds, 1):g} s, not {rule.answer:.0f}"
    return None


def missing_credits(replies: list[Reply], normal: int) -> int:
    """Credits a login that sent STATUS_PENDING granted short of a login that
    did not. Samba used to grant one with that reply and none with the final
    one; macOS then sent a compound the server had no room for."""
    return max(0, normal - sum(reply.credits for reply in replies))


class DockerError(RuntimeError):
    """A docker command failed; says why, in Docker's words."""


class Server:
    """smbd in a container of its own, on a disk that freeze() stops. Its network
    is its own too: on Docker's default one, a connection to the port published
    on ::1 reaches smbd over IPv4."""

    def __init__(self, smbd: Path, image: str, work: Path) -> None:
        self.name = f"tc-stall-{uuid.uuid4().hex[:12]}"
        inputs = work / self.name
        inputs.mkdir()
        (inputs / "smb.conf").write_text(SMB_CONF)
        (inputs / "smbpasswd").write_text(SMBPASSWD)
        (inputs / "stall_disk.c").write_bytes((HERE / "stall_disk.c").read_bytes())
        os.link(smbd, inputs / "smbd")
        self.inputs, self.image = inputs, image
        self.ports: dict[str, int] = {}

    def start(self) -> None:
        self.sh("network", "create", "--ipv6", self.name)
        self.sh("run", "-d", "--rm", "--name", self.name, "--network", self.name, "-v", f"{self.inputs}:/in:ro",
                "-p", f"{IPV4}::445", "-p", f"[{IPV6}]::445", self.image, "sh", "-c", START)
        for line in self.sh("port", self.name, "445/tcp").split():
            host, port = line.rsplit(":", 1)
            self.ports[host.strip("[]")] = int(port)
        # Docker accepts for a container that does not listen yet; ask inside.
        self.wait_until("smbd listening", " && ".join(
            f"grep -q ':01BD 0*:0000 0A' /proc/net/{table}" for table in ("tcp", "tcp6")))

    @staticmethod
    def sh(*args: str) -> str:
        done = subprocess.run(["docker", *args], capture_output=True, text=True)
        if done.returncode != 0:
            raise DockerError(f"docker {args[0]} failed: {done.stderr.strip()}")
        return done.stdout

    def wait_until(self, what: str, probe: str, seconds: int = 60) -> None:
        loop = f"for i in $(seq {seconds * 5}); do {probe} && exit 0; sleep 0.2; done; exit 1"
        if subprocess.run(["docker", "exec", self.name, "sh", "-c", loop], capture_output=True).returncode != 0:
            raise RuntimeError(f"{what} did not happen within {seconds} s")

    def wait_stuck(self) -> None:
        self.wait_until("an smbd waiting for the disk", "[ -e /run/stuck ]", seconds=20)

    def require_ipv6(self) -> None:
        """That a client is connected to smbd over IPv6. Without IPv6 in the
        container, Docker passes a connection to ::1 on over IPv4."""
        # State 01 is ESTABLISHED; an IPv4 peer of an IPv6 socket is ::ffff:a.b.c.d.
        self.wait_until("a connection to smbd over IPv6",
                        "grep ':01BD [0-9A-F:]* 01 ' /proc/net/tcp6 | grep -qv ' 0000000000000000FFFF0000'", seconds=5)

    def smbds(self) -> set[str]:
        return set(self.sh("exec", self.name, "sh", "-c", "for p in /proc/[0-9]*; do "
                           "case $(readlink $p/exe) in */smbd) echo ${p#/proc/};; esac; done").split())

    def crash(self) -> str:
        """The line smbd logged when it crashed, or none."""
        return self.sh("exec", self.name, "sh", "-c",
                       "grep -m 1 -E 'PANIC|INTERNAL ERROR' /ram/var/log.smbd || true").strip()

    def freeze(self, on: bool) -> None:
        self.sh("exec", self.name, "sh", "-c", "rm -f /run/stuck; echo 1 > /run/frozen" if on else ": > /run/frozen")

    def close(self, log: Path) -> None:
        """Remove the container and keep the end of smbd's log, or why there is none."""
        tail = subprocess.run(["docker", "exec", self.name, "tail", "-n", "30", "/ram/var/log.smbd"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        log.write_bytes(tail.stdout or b"")
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        subprocess.run(["docker", "network", "rm", self.name], capture_output=True)
        shutil.rmtree(self.inputs, ignore_errors=True)


@contextlib.contextmanager
def frozen_for(server: Server, seconds: float):
    """Freeze the disk now and thaw it after seconds, or on the way out."""
    timer = threading.Timer(seconds, server.freeze, (False,))
    server.freeze(True)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        with contextlib.suppress(DockerError):
            server.freeze(False)


def jobs_for(client: str) -> tuple[str, ...]:
    return ("write", "stat") if client == "timemachine" else ("write", "list", "create")


def judge(outcome: dict, stall: float, jobs: tuple[str, ...]) -> str | None:
    """What the worker's results miss, or None: every job done soon after the
    disk came back. Errors on the way are allowed; they are how Linux tells a
    program that the connection was replaced."""
    for job in jobs:
        if job not in outcome:
            return f"{job} never worked again"
        if outcome[job]["seconds"] > stall + RECOVERY_SECONDS:
            return f"{job} took {outcome[job]['seconds']:.0f} s"
    return None


def work_through(command: list[str], server: Server, stall: float) -> dict:
    """Run WORKER through command, freezing the disk once its file is open."""
    worker = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        line = worker.stdout.readline().strip()
        if line != "ready":
            raise RuntimeError(f"the client never opened its file: {line!r}")
        time.sleep(2)  # past the open's own trailing requests
        with frozen_for(server, stall):
            out, _ = worker.communicate("\n", timeout=stall + RECOVERY_SECONDS + 30)
    finally:
        worker.kill()
    return json.loads(out or "{}")


def mac_client(server: Server, stall: float, work: Path, client: str) -> str | None:
    mount_dir = Path(tempfile.mkdtemp(prefix="mount-", dir=work))
    url = f"//{USER}:{PASSWORD}@{IPV4}:{server.ports[IPV4]}/{SHARE}"
    options = "nobrowse,forcenewsession" + (",timemachine" if client == "timemachine" else "")
    jobs = jobs_for(client)
    mounted = subprocess.run(["mount_smbfs", "-N", "-o", options, url, str(mount_dir)], capture_output=True)
    if mounted.returncode != 0:  # its error text carries the password
        return f"mount_smbfs failed with rc={mounted.returncode}"
    try:
        command = [sys.executable, "-c", WORKER, str(mount_dir), str(stall + RECOVERY_SECONDS), ",".join(jobs)]
        return judge(work_through(command, server, stall), stall, jobs)
    finally:
        # By force: a mount whose server is stuck would hold a plain umount.
        subprocess.run(["umount", "-f", str(mount_dir)], capture_output=True, timeout=120)
        with contextlib.suppress(OSError):
            mount_dir.rmdir()


def linux_client(server: Server, stall: float, image: str) -> str | None:
    name, jobs = server.name + "-linux", jobs_for("linux")
    options = f"username={USER},password={PASSWORD},vers=3.1.1,nosharesock"
    script = (f"mkdir /m && mount -t cifs //{IPV4}/{SHARE} /m -o {options} && "
              f"exec python3 -c {shlex.quote(WORKER)} /m {stall + RECOVERY_SECONDS} {','.join(jobs)}")
    try:
        return judge(work_through(["docker", "run", "--rm", "-i", "--privileged", "--name", name, "--network",
                                   f"container:{server.name}", image, "sh", "-c", script], server, stall), stall, jobs)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


class LoginTap:
    """A relay in front of one connection that notes each reply to its last
    session setup and the time its share took."""

    def __init__(self, port: int, host: str = IPV4) -> None:
        self.listener = socket.create_server((IPV4, 0))
        self.port = self.listener.getsockname()[1]
        self.server = socket.create_connection((host, port))
        self.sent: dict[int, float] = {}
        self.replies: list[Reply] = []
        self.share: float | None = None
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            client, _ = self.listener.accept()
        except OSError:
            return  # closed before a client came
        threading.Thread(target=self._pump, args=(client, self.server, self.request), daemon=True).start()
        self._pump(self.server, client, self.reply)

    @staticmethod
    def _pump(source: socket.socket, target: socket.socket, note) -> None:
        with contextlib.suppress(OSError), source.makefile("rb") as stream:
            while len(header := stream.read(4)) == 4:
                packet = stream.read(int.from_bytes(header[1:], "big"))
                note(packet, time.monotonic())
                target.sendall(header + packet)
        with contextlib.suppress(OSError):
            target.shutdown(socket.SHUT_RDWR)

    def request(self, packet: bytes, now: float) -> None:
        if packet[:4] != b"\xfeSMB":
            return
        command = struct.unpack_from("<H", packet, 12)[0]
        self.sent[command] = now
        if command == SMB2_SESSION_SETUP:
            self.replies = []  # an earlier leg's answer is not the login's

    def reply(self, packet: bytes, now: float) -> None:
        if packet[:4] != b"\xfeSMB":
            return
        status, command, credits = struct.unpack_from("<IHH", packet, 8)
        if command == SMB2_SESSION_SETUP:
            self.replies = [*self.replies, Reply(now - self.sent[command], status, credits)]
        elif command == SMB2_TREE_CONNECT and status != STATUS_PENDING:
            self.share = now - self.sent[command]

    def close(self) -> None:
        for sock in (self.listener, self.server):
            with contextlib.suppress(OSError):
                sock.close()


def connect(port: int, guid: uuid.UUID, dialect: int, previous: int = 0, share: str = SHARE):
    from smbprotocol.connection import Connection
    from smbprotocol.session import Session
    from smbprotocol.tree import TreeConnect

    from tests.samba.durable_device import _previous_session

    connection = Connection(guid, IPV4, port)
    connection.connect(dialect=dialect)
    with _previous_session(previous):
        session = Session(connection, USER, PASSWORD, require_encryption=False)
        session.connect()
    tree = TreeConnect(session, rf"\\{IPV4}\{share}")
    tree.connect()
    return connection, session, tree


def open_folder(tree, name: str = "folder", contexts=None):
    from smbprotocol.open import CreateDisposition, CreateOptions, FilePipePrinterAccessMask, ImpersonationLevel
    from smbprotocol.open import Open, ShareAccess

    folder = Open(tree, name)
    folder.create(ImpersonationLevel.Impersonation, FilePipePrinterAccessMask.GENERIC_READ, 0,
                  ShareAccess.FILE_SHARE_READ, CreateDisposition.FILE_OPEN,
                  CreateOptions.FILE_DIRECTORY_FILE, create_contexts=contexts)
    return folder


def say_it_is_a_mac(tree) -> None:
    """A Mac's first open: the share's root, with Apple's create context."""
    from tests.samba.dir_device import aapl_query

    open_folder(tree, "", [aapl_query()]).close()


def in_background(call, *args) -> threading.Thread:
    def run() -> None:
        with contextlib.suppress(Exception):  # judged by what the taps saw
            call(*args)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def played_client(server: Server, stall: float | None, rule: Rule) -> str | None:
    """Log in naming a session whose smbd is stuck on the disk, and hold what
    comes back against rule. With no stall the disk stops for good, and the
    login's share is the one on another disk."""
    guid = uuid.uuid4()
    # The relays listen on IPv4; what smbd sees is their own connection to it.
    first, second = (LoginTap(server.ports[rule.host], rule.host) for _ in range(2))
    # Past the thaw, so that the whole exchange is seen; for good is until then.
    seconds = RECOVERY_SECONDS + (rule.answer if stall is None else stall)
    try:
        _, session, tree = connect(first.port, guid, rule.dialect)
        if rule.host == IPV6:
            server.require_ipv6()
        normal = sum(reply.credits for reply in first.replies)
        if rule.apple:
            say_it_is_a_mac(tree)
        with frozen_for(server, seconds if stall is None else stall):
            in_background(open_folder, tree)
            server.wait_stuck()  # in that open: before it, the old smbd would still answer
            in_background(connect, second.port, guid, rule.dialect, session.session_id,
                          SPARE_SHARE if stall is None else SHARE).join(seconds)
        problem = not_answered_when_due(rule, second.replies) if stall is None else None
        # At the very end of its reconnect a Mac may have gone already.
        if problem is None and (stall is not None or rule.answer < (rule.pending or rule.silence)):
            problem = gives_up(rule, second.replies, second.share)
        if problem is None and (short := missing_credits(second.replies, normal)):
            problem = f"the login granted {short} credits fewer than usual"
        return problem
    finally:
        first.close()
        second.close()


def gone_client(server: Server) -> str | None:
    """Hang up while the login waits for the old session, and let that session
    close before the login's next look at its client."""
    guid, dialect, port = uuid.uuid4(), RULES["windows"].dialect, server.ports[IPV4]
    taps = [LoginTap(port)]
    try:
        _, session, tree = connect(taps[0].port, guid, dialect)
        others = server.smbds()
        with frozen_for(server, RECOVERY_SECONDS):
            in_background(open_folder, tree)
            server.wait_stuck()
            taps.append(LoginTap(port))
            in_background(connect, taps[1].port, guid, dialect, session.session_id)
            time.sleep(GONE_STEP_SECONDS)
            if SMB2_SESSION_SETUP not in taps[1].sent or taps[1].replies:
                return "the login did not wait for the old session"
            taps[1].server.shutdown(socket.SHUT_RDWR)
            time.sleep(GONE_STEP_SECONDS)
            waiting = server.smbds() - others
            if not waiting:
                return "the login's smbd did not wait for the old session"
        thawed = time.monotonic()
        while waiting & server.smbds():
            if time.monotonic() - thawed >= GONE_ENDS_SECONDS:
                return f"the login's smbd was still there {GONE_ENDS_SECONDS} s after the disk was back"
            time.sleep(0.2)
        return server.crash() or None
    finally:
        for tap in taps:
            tap.close()


CLIENTS = ("timemachine", "mac", "linux", *RULES, "gone")


def run_client(client: str, server: Server, stall: float | None, work: Path, linux_image: str) -> str | None:
    if client in RULES:
        return played_client(server, stall, RULES[client])
    if client == "gone":
        return gone_client(server)
    if client == "linux":
        return linux_client(server, stall, linux_image)
    return mac_client(server, stall, work, client)


def cannot_pass(client: str, stall: float | None) -> str | None:
    """Why there is nothing to learn from this case."""
    rule = RULES.get(client)
    if client == "gone":
        return None if stall is None else "it hangs up at once, whatever the stall"
    if stall is None:
        return None if rule else "only played clients can meet a disk that stops for good"
    if client == "mac-new":
        return "this Mac's own client is tried instead"
    if rule and stall >= rule.answer + rule.share:
        return f"its login is answered after {rule.answer:.0f} s, and it waits {rule.share:.0f} more for the share"
    return None


def run_case(results: Results, client: str, stall: float | None, smbd: Path, image: str, linux_image: str,
             work: Path) -> None:
    """One client on a server of its own. Whatever goes wrong, starting the
    server included, is this case's failure."""
    name = f"{client}: " + ("a dead disk" if stall is None else f"{stall:.0f} s")
    reason = cannot_pass(client, stall)
    if reason:
        results.skip(name, reason)
        return

    def recovers() -> bool:
        server = Server(smbd, image, work)
        try:
            server.start()
            problem = run_client(client, server, stall, work, linux_image)
        finally:
            server.close(work / (name.replace(": ", "-").replace(" ", "-") + ".log"))
        if problem:
            raise RuntimeError(problem)
        return True

    results.check(name, recovers)


def build_smbd(work: Path) -> Path:
    """This checkout's smbd, built in the host regression's image."""
    from tests.samba.check import HOST_CCACHE_VOLUME, HOST_IMAGE

    out = work / "build"
    out.mkdir()
    print("Building smbd (about 2 minutes) ...", flush=True)
    with (out / "log").open("wb") as log:
        done = subprocess.run(
            ["docker", "run", "--rm", "-v", f"{ROOT}:/repo:ro", "-v", f"{out}:/out",
             "-v", f"{HOST_CCACHE_VOLUME}:/root/.cache/ccache", "-e", "CCACHE_DIR=/root/.cache/ccache",
             "-e", "PATH=/usr/lib/ccache:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
             "-e", "PYTHONDONTWRITEBYTECODE=1", "-w", "/repo", HOST_IMAGE, "sh", "-c",
             "python3 -m tests.samba.run smbd --work /root/work --jobs 8 && cp /root/work/smbd /out/smbd"],
            stdout=log, stderr=subprocess.STDOUT)
    if done.returncode != 0:
        raise SystemExit(f"the smbd build failed; see {out / 'log'}")
    return out / "smbd"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--smbd", type=Path, help="a Linux smbd from `tests.samba.run smbd` (default: build one)")
    parser.add_argument("--stall", type=int, action="append", help=f"seconds (default: {STALLS_SECONDS} and --dead)")
    parser.add_argument("--dead", action="store_true", help="a disk that stops for good (11 minutes)")
    parser.add_argument("--client", action="append", choices=CLIENTS, help="repeatable; default: all")
    args = parser.parse_args()
    from tests.samba.check import HOST_IMAGE, ensure_host_image

    results = Results()
    work = Path(tempfile.mkdtemp(prefix="tc-stall-"))
    print("Logs in", work, flush=True)
    if not ensure_host_image(sys.stdout):
        raise SystemExit("the build image could not be made")
    linux_image = "tc-stall-linux"
    subprocess.run(["docker", "build", "-q", "-t", linux_image, "-"], input=LINUX_DOCKERFILE.encode(),
                   stdout=subprocess.DEVNULL, check=True)
    # A copy, so that containers link to one file on one filesystem.
    smbd = work / "smbd"
    smbd.write_bytes((args.smbd or build_smbd(work)).read_bytes())
    smbd.chmod(0o755)

    stalls: list[int | None] = list(args.stall or (() if args.dead else STALLS_SECONDS))
    if args.dead or not args.stall:
        stalls.append(None)
    clients = args.client or CLIENTS
    # One stall at a time, its clients together: more dead mounts than that at
    # once block each other in the Mac's SMB client.
    try:
        for stall in stalls:
            with ThreadPoolExecutor(len(clients)) as pool:
                cases = [pool.submit(run_case, results, client, stall, smbd, HOST_IMAGE, linux_image, work)
                         for client in clients]
            for case in cases:
                case.result()  # an error outside a check ends the run
    finally:
        # 32 MB each; only the logs are worth keeping.
        for copy in (smbd, work / "build/smbd"):
            copy.unlink(missing_ok=True)
    print(f"RESULT pass={results.passed} fail={len(results.failed)} skip={len(results.skipped)}")
    return 1 if results.failed else 0


if __name__ == "__main__":
    sys.exit(main())
