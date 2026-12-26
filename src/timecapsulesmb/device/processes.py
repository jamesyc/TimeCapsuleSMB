from __future__ import annotations

import fnmatch
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass

from timecapsulesmb.transport.errors import is_cannot_fork_line


# Reading another process's command line (ps's command column, the kernel's
# KERN_PROC_ARGS) copies it out of that process's memory under its map lock.
# A process asleep in fork() or msync() holds that lock while the disk keeps it
# waiting, and a `ps ax -o command=` listing then waits for it too, however
# many other processes it lists. The process table itself comes from kernel
# structures (KERN_PROC2) and never waits. So, like the manager
# (build/native/service/proctable.h), every listing here reads the table alone
# and reads a command line only for the processes whose role depends on it.
#
# ps_rows prints this in place of a command line it did not read: the process
# was in an uninterruptible sleep (state D) on two looks a second apart, or ps
# could not read it. Callers that would act on the role treat the process as
# possibly theirs and never as absent. The second look and the read are
# separate commands, so this narrows the stall rather than closing it.
UNREADABLE_COMMAND = "(unreadable)"
# Every listing's columns, in this order; ps_rows adds the command line after
# them. ps prints "-" for a process with no wait channel, so every row has all
# eight. A ucomm with a space would spill into the command line, but every
# name a caller selects has none.
PS_COLUMNS = "-o pid= -o ppid= -o pgid= -o stat= -o sl= -o wchan= -o time= -o ucomm="
PS_ROWS_FUNCTION = r'''
ps_rows() (
    # One row per process: pid ppid pgid stat sl wchan time ucomm, then the
    # command line for the processes whose ucomm matches one of the case
    # patterns given as arguments. Split at blanks whatever the caller's IFS,
    # and never expand a command line's glob characters.
    unset IFS
    set -f
    ps_select=$*
    ps_list=$(/bin/ps ax __PS_COLUMNS__ 2>/dev/null) || exit 1
    ps_waited=
    while IFS= read -r ps_line; do
        set -- $ps_line
        if [ "$#" -lt 8 ]; then
            [ -z "$ps_line" ] || printf '%s\n' "$ps_line"
            continue
        fi
        ps_pid=$1
        ps_state=$4
        ps_comm=$8
        ps_selected=
        for ps_pattern in $ps_select; do
            case "$ps_comm" in $ps_pattern) ps_selected=1 ;; esac
        done
        if [ -z "$ps_selected" ]; then
            printf '%s\n' "$ps_line"
            continue
        fi
        case "$ps_state" in
            Z*) printf '%s\n' "$ps_line"; continue ;;
            D*)
                # Most uninterruptible sleeps end within milliseconds; one
                # that lasts may hold the map lock, so look once more later.
                if [ -z "$ps_waited" ]; then
                    sleep 1
                    ps_waited=1
                fi
                ps_state=$(/bin/ps -o stat= -p "$ps_pid" 2>/dev/null)
                case "$ps_state" in
                    "")
                        /bin/kill -0 "$ps_pid" 2>/dev/null || continue
                        printf '%s %s\n' "$ps_line" '__UNREADABLE__'
                        continue ;;
                    *D*)
                        printf '%s %s\n' "$ps_line" '__UNREADABLE__'
                        continue ;;
                esac ;;
        esac
        # NetBSD 4's ps -p takes one PID. A process gone since the listing
        # is left out; one that ran another program since is not this row's.
        ps_read=$(/bin/ps -ww -o ucomm= -o command= -p "$ps_pid" 2>/dev/null)
        ps_read=${ps_read#"${ps_read%%[! ]*}"}
        ps_command='__UNREADABLE__'
        if [ -z "$ps_read" ]; then
            /bin/kill -0 "$ps_pid" 2>/dev/null || continue
        else
            case "$ps_read" in
                "$ps_comm "*)
                    ps_read=${ps_read#"$ps_comm"}
                    ps_read=${ps_read#"${ps_read%%[! ]*}"}
                    # ps shows "(ucomm)" when it cannot read the command line.
                    case "$ps_read" in
                        ""|"($ps_comm)") ;;
                        *) ps_command=$ps_read ;;
                    esac ;;
            esac
        fi
        printf '%s %s\n' "$ps_line" "$ps_command"
    done <<EOF_PS_ROWS
$ps_list
EOF_PS_ROWS
)
'''.replace("__PS_COLUMNS__", PS_COLUMNS).replace("__UNREADABLE__", UNREADABLE_COMMAND).strip() + "\n"


# The line a listing ends with once ps_rows has printed every row. ACPd is
# among the last rows ps prints, so a listing cut short reads as one without
# ACPd: only a listing with this line says a process is gone (listing_complete).
PS_LISTING_END = "tcapsule-ps: end"


def ps_rows_command(*select: str) -> str:
    """An SSH command printing ps_rows' rows, reading the command lines of the
    processes whose ucomm matches a pattern in select; it fails when ps does.
    A listing that finished ends with PS_LISTING_END."""
    call = " ".join(["ps_rows", *(shlex.quote(pattern) for pattern in select)])
    call = f"{call} || exit 1; echo '{PS_LISTING_END}'"
    return f"/bin/sh -c {shlex.quote(PS_ROWS_FUNCTION + call)}"


@dataclass(frozen=True)
class Process:
    """One ps_rows row."""

    pid: int
    ppid: int
    pgid: int
    stat: str
    # Seconds in the current sleep, capped at PS_SLEEP_SECONDS_CAP.
    sl: int
    wchan: str
    time: str
    ucomm: str
    # The command line's words; empty when it was not asked for.
    argv: tuple[str, ...] = ()

    @property
    def zombie(self) -> bool:
        return self.stat.startswith("Z")

    @property
    def unreadable(self) -> bool:
        return self.argv == (UNREADABLE_COMMAND,)

    def describe(self) -> str:
        return f"{self.ucomm} (pid {self.pid})"


def parse_ps_rows(output: str) -> list[Process]:
    """ps_rows' rows (or a listing of PS_COLUMNS alone). A line that is not
    one, such as an error message, is left out."""
    rows = []
    for fields in (line.split() for line in output.splitlines()):
        if len(fields) < 8 or not all(field.isdigit() for field in (*fields[:3], fields[4])):
            continue
        rows.append(Process(int(fields[0]), int(fields[1]), int(fields[2]), fields[3], int(fields[4]),
                            fields[5], fields[6], fields[7], tuple(fields[8:])))
    return rows


def argv_has_pair(argv: tuple[str, ...], flag: str, value: str) -> bool:
    """Whether a command line has `flag value` as two words in a row."""
    return any(argv[i] == flag and argv[i + 1] == value for i in range(len(argv) - 1))


# The listing doctor's Samba, mDNS, startup and hostname checks read: the
# manager's and discovery's titles, and diskd's interface.
PS_CAPTURE_FUNCTION = PS_ROWS_FUNCTION + "capture_ps_out() { ps_rows service diskd; }\n"
PS_CAPTURE_COMMAND = PS_CAPTURE_FUNCTION + "capture_ps_out"


def listing_complete(output: str) -> bool:
    """Whether a listing ends with PS_LISTING_END: every row is in it."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return bool(lines) and lines[-1] == PS_LISTING_END


def cannot_fork_line(output: str) -> str:
    """sh's line in a listing that did not finish because the device could
    not start a process, as when its process table is full; "" for any other
    listing. ps_rows starts ps in a subshell, so such a listing has no row at
    all: read as an ordinary one, it finds nothing wrong, and whatever cannot
    run next, such as the read of the disks, gets the blame."""
    if listing_complete(output):
        return ""
    return next((line.strip() for line in output.splitlines() if is_cannot_fork_line(line)), "")


def _running(output: str, ucomm: str) -> bool | None:
    """Whether a live process named ucomm runs, in a listing that ends with
    PS_LISTING_END; None for any other listing, which cannot say a process is
    gone. The sshd serving this listing is always in it, so a listing without
    it, whose rows did not parse as such (another layout, an error line),
    cannot say a process is gone either."""
    if not listing_complete(output):
        return None
    rows = [p for p in parse_ps_rows(output) if not p.zombie]
    if any(p.ucomm == ucomm for p in rows):
        return True
    return False if any(p.ucomm == "sshd" for p in rows) else None


def acpd_running(output: str) -> bool | None:
    """Whether Apple's ACPd runs (_running). sshd and the other daemons are
    ACPd's children, so a device that answers SSH started ACPd. NetBSD 4
    does not start it again when it exits. A restart keeps ACPd running until
    the kernel stops."""
    return _running(output, "ACPd")


def smbd_running(output: str) -> bool | None:
    """Whether smbd runs (_running). Samba is the manager's child, not
    ACPd's, so an ACPd that quit after Samba started leaves it serving."""
    return _running(output, "smbd")


def wifi_client(output: str) -> bool | None:
    """Whether the AirPort reaches its network over Wi-Fi rather than an
    Ethernet cable: Apple's ACPd runs wpa_supplicant, one of its own
    programs, only while the AirPort joins or extends another Wi-Fi network.
    Such a link can slow to a few KB/s for hours. A live wpa_supplicant row
    says yes in any listing, one cut short included; only a listing that
    finished can say no (_running)."""
    if any(p.ucomm == "wpa_supplicant" and not p.zombie for p in parse_ps_rows(output)):
        return True
    return _running(output, "wpa_supplicant")


def service_role_processes(ps_output: str, role: str) -> list[Process]:
    """The live processes holding role: by the role title, or by argv before
    the native title is installed."""
    rows = []
    for process in parse_ps_rows(ps_output):
        argv = process.argv
        if process.zombie or process.ucomm != "service":
            continue
        if argv[:2] == ("service:", f"role={role}"):
            rows.append(process)
        elif argv[:2] == ("/mnt/Flash/service", role):
            if role == "discovery" and any(word in argv[2:] for word in ("--diskless", "--netbios-name")):
                rows.append(process)
            elif role == "telemetry" and "--daemon" in argv[2:]:
                rows.append(process)
    return rows


def service_unreadable(ps_output: str) -> bool:
    """A live service process whose command line ps_rows did not read: it may
    hold any role."""
    return any(p.ucomm == "service" and p.unreadable and not p.zombie for p in parse_ps_rows(ps_output))


# The manager gives each child TC_CHILD_GRACE_MS (build/native/common/process.h)
# to exit after SIGTERM, then sends SIGKILL, reaps it and only then exits itself.
# Stopping it takes up to that grace plus the kill and reap. v3.1.1 waited about
# 10 s and reported healthy managers as stuck; a rerun minutes later worked.
# Twice the grace also covers a slow NetBSD 4 process scan on each pass. The
# budget counts passes, not seconds: a pass also waits a second whenever a
# shell or service process is asleep in the kernel (ps_rows' second look),
# so a stop can take twice as long, still well inside the deploy action's
# 120 s SSH timeout (REMOTE_ACTION_TIMEOUT_SECONDS).
MANAGER_CHILD_GRACE_SECONDS = 10
SUPERVISOR_STOP_SECONDS = 2 * MANAGER_CHILD_GRACE_SECONDS
# The table alone, which never waits, in ps_rows' layout without command
# lines: what a failed stop and a timed-out listing report. ps_rows' own
# listing is this same command, so a test that fakes one by replacing this
# text replaces both. NetBSD ps reports
# the kernel wait channel: a Samba child blocked on disk I/O is the usual
# reason a manager cannot finish stopping.
STUCK_PROCESS_PS_COMMAND = f"/bin/ps ax {PS_COLUMNS}"


def describe_uninterruptible(stuck_listing: str) -> str:
    """The processes in an uninterruptible sleep (state D, kernel threads
    aside) in STUCK_PROCESS_PS_COMMAND output, for a listing that timed out:
    a ps among them waits for a map lock (see UNREADABLE_COMMAND)."""
    return ", ".join(
        f"{p.ucomm} (pid {p.pid}) on {p.wchan}"
        for p in parse_ps_rows(stuck_listing) if p.stat.startswith("D") and "K" not in p.stat
    )


# The same listing as one SSH command, ending with PS_LISTING_END. Read before
# any check touches the data disk. Only the manager's title and diskd's
# interface come from command lines, so a process held on the disk cannot hold
# up the listing (see UNREADABLE_COMMAND).
PROCESS_SNAPSHOT_COMMAND = ps_rows_command("service", "diskd")
# ps shows D for an uninterruptible sleep. The kernel counts a sleeping
# thread's seconds asleep (l_slptime) and resets the count at every wake-up,
# so a process doing slow disk I/O never reaches this; one that does has
# waited in a single sleep that long. A wait that wakes on a timeout to retry,
# such as NetBSD 6's needbuf, resets the count; the manager follows processes
# across samples and names those in its process title (stuck.c).
STUCK_SLEEP_SECONDS = 120
# ps prints the sleep time capped at 127.
PS_SLEEP_SECONDS_CAP = 127


@dataclass(frozen=True)
class StuckProcess:
    pid: int
    name: str
    wchan: str
    sleep_seconds: int
    # ps's sleep time stops at 127; the manager's count does not.
    capped: bool = False

    def describe(self) -> str:
        seconds = f"{self.sleep_seconds}+" if self.capped else str(self.sleep_seconds)
        return f"{self.name} (pid {self.pid}) waiting on {self.wchan} for {seconds} s"


def _manager_title_stuck(title: tuple[str, ...]) -> tuple[list[StuckProcess], int]:
    """Entries of the manager's "stuck=PID:COMM:WAIT:SECONDS,...[,+N]" title
    word, and N, how many more it counts than it names."""
    stuck = []
    unnamed = 0
    for word in title:
        if not word.startswith("stuck="):
            continue
        for item in word.removeprefix("stuck=").split(","):
            parts = item.split(":")
            try:
                if len(parts) == 1 and item.startswith("+"):
                    unnamed = int(item[1:])
                elif len(parts) == 4:
                    stuck.append(StuckProcess(int(parts[0]), parts[1], parts[2], int(parts[3])))
            except ValueError:
                continue
    return stuck, unnamed


def _is_manager_title(process: Process) -> bool:
    return process.ucomm == "service" and "role=manager" in process.argv


def manager_unnamed_stuck_count(ps_output: str) -> int:
    """How many stuck processes the manager's title counts beyond the ones it names."""
    manager = next((p for p in parse_ps_rows(ps_output) if _is_manager_title(p)), None)
    return _manager_title_stuck(manager.argv)[1] if manager is not None else 0


def stuck_processes(ps_output: str) -> list[StuckProcess]:
    """Stuck processes in PROCESS_SNAPSHOT_COMMAND output.

    A row asleep uninterruptibly for STUCK_SLEEP_SECONDS, other than a kernel
    thread (state K, which always sleeps this way), and whatever the manager's
    title names, which takes precedence for the same PID.
    """
    by_pid: dict[int, StuckProcess] = {}
    for process in parse_ps_rows(ps_output):
        if _is_manager_title(process):
            for stuck in _manager_title_stuck(process.argv)[0]:
                by_pid[stuck.pid] = stuck
            continue
        stuck = _stuck_row(process)
        if stuck is not None and process.pid not in by_pid:
            by_pid[process.pid] = stuck
    return list(by_pid.values())


def _stuck_row(process: Process) -> StuckProcess | None:
    """The row as a stuck process when it has slept uninterruptibly for
    STUCK_SLEEP_SECONDS, and is no kernel thread (state K, which always
    sleeps this way)."""
    if not process.stat.startswith("D") or "K" in process.stat or process.sl < STUCK_SLEEP_SECONDS:
        return None
    return StuckProcess(process.pid, process.ucomm, process.wchan, process.sl, capped=process.sl >= PS_SLEEP_SECONDS_CAP)


# Wait channels of a process waiting for the disk itself: a buffer's I/O to
# finish (biowait), a buffer another process holds while its I/O runs
# (biolock), or the pages genfs is writing out (genput).
DISK_IO_WCHANS = frozenset({"biowait", "biolock", "genput"})
# The programs that only ever work on a disk: Apple's diskd, and the
# mount_hfs, fsck_hfs and newfs_hfs it runs. One stuck in the kernel holds up
# the disk, whatever its wait channel names: diskd answers MaSt and ACPd's
# calls, and cannot while it sleeps there.
DISK_PROGRAMS = frozenset({"diskd", "mount_hfs", "fsck_hfs", "newfs_hfs"})
# The wait channel of a process waiting for kernel memory rather than for a
# disk: free kernel address space for a new mapping (vmmapva). pager_map is
# left out: paging I/O waiting on a slow disk can fill it.
KERNEL_MEMORY_WCHANS = frozenset({"vmmapva"})


def disk_io_stalls(ps_output: str) -> list[StuckProcess]:
    """The stuck processes (stuck_processes) that wait for the disk: on a
    disk I/O wait channel, or one of the programs that work only on a disk.

    Any of them means the disk cannot be used: one that waits on the disk
    means it has stopped answering, and one that waits for kernel memory
    (kernel_memory_waits) holds it up all the same. Apple's ACPd waits on
    diskd, so ACPd then stops answering MaSt and the network too: the stall
    is the cause, not ACPd."""
    return [p for p in stuck_processes(ps_output) if _waits_for_disk(p)]


def _waits_for_disk(stuck: StuckProcess) -> bool:
    return stuck.wchan in DISK_IO_WCHANS or stuck.name in DISK_PROGRAMS


def kernel_memory_waits(stuck: Iterable[StuckProcess]) -> list[StuckProcess]:
    """The stuck processes that wait for kernel memory (KERNEL_MEMORY_WCHANS)."""
    return [p for p in stuck if p.wchan in KERNEL_MEMORY_WCHANS]


def preflight_stalls(ps_output: str) -> list[StuckProcess]:
    """The stuck processes that refuse work before it starts: those of
    disk_io_stalls, and any other that waits for kernel memory. No signal
    stops a process while it waits there: the manager waits to reap an smbd
    that does, so the stop of every command that stops Samba would run out
    its budget after file sharing was already off. And a kernel short of
    memory may hold up the work's own commands the same way."""
    return [p for p in stuck_processes(ps_output) if _waits_for_disk(p) or p.wchan in KERNEL_MEMORY_WCHANS]


# Apple's disk checkers: fsck_hfs, and fsck_msdos or fsck_exfat for a USB disk
# in another format. Disk Repair's fsck_hfs goes on after the SSH session that
# started it ends, and diskd checks a volume before it mounts it; while one
# runs, its volume is unmounted or not mounted yet. Matched by fnmatch here and
# as a sh case pattern in Disk Repair's script, so it uses only what both
# read the same way.
DISK_CHECK_UCOMM = "fsck*"


def is_disk_check(ucomm: str) -> bool:
    """Whether a process name is a disk checker's (DISK_CHECK_UCOMM)."""
    return fnmatch.fnmatchcase(ucomm, DISK_CHECK_UCOMM)


def is_disk_format(ucomm: str) -> bool:
    """Whether a process name is Apple's formatter. diskd runs it for an
    erase; its other steps take a moment, or run at every mount too."""
    return ucomm == "newfs_hfs"


# The processes diskd runs (through sh -c) to erase a disk and mount the new
# volume: the teardown's umount, gpt, newfs_hfs, then fsck_hfs and mount_hfs.
DISK_JOB_COMMANDS = frozenset({"umount", "gpt", "newfs_hfs", "fsck_hfs", "mount_hfs"})


def diskd_job_pids(rows: Iterable[tuple[int, int, str, str]]) -> list[int]:
    """The PIDs of the DISK_JOB_COMMANDS whose parent or grandparent is a
    diskd, from (pid, ppid, stat, ucomm) rows. Only diskd's own count, so our
    `gpt show` never looks like an erase. Zombies do not count."""
    by_pid = {pid: (ppid, stat, ucomm) for pid, ppid, stat, ucomm in rows}
    diskds = {pid for pid, (_ppid, _stat, ucomm) in by_pid.items() if ucomm == "diskd"}
    return [
        pid for pid, (ppid, stat, ucomm) in sorted(by_pid.items())
        if ucomm in DISK_JOB_COMMANDS and not stat.startswith("Z")
        and (ppid in diskds or by_pid.get(ppid, (None,))[0] in diskds)
    ]


def disk_jobs_running(ps_output: str, *, diskd_jobs: bool = False) -> list[Process]:
    """The live disk checkers and formatters in a listing, which a restart
    would cut off, and with `diskd_jobs` diskd's other erase and mount steps
    too (diskd_job_pids)."""
    processes = parse_ps_rows(ps_output)
    diskd = set(diskd_job_pids((p.pid, p.ppid, p.stat, p.ucomm) for p in processes)) if diskd_jobs else set()
    return [p for p in processes
            if not p.zombie and (is_disk_check(p.ucomm) or is_disk_format(p.ucomm) or p.pid in diskd)]


# ps's wait channel for a process waiting for a lock another holds: an
# fcntl() byte-range lock (a TDB's record locks) or a flock() on a whole file
# (smbd's native HFS xattr writes) both sleep here.
LOCKF_WCHAN = "lockf"


def smbd_lock_waits(ps_output: str, min_seconds: int = 0) -> list[int]:
    """PIDs of the smbds asleep waiting for a lock for at least min_seconds,
    in PROCESS_SNAPSHOT_COMMAND output.

    The wait is interruptible (state I), so stuck_processes() never reports it,
    however long it lasts.
    """
    return [p.pid for p in parse_ps_rows(ps_output)
            if p.ucomm == "smbd" and p.wchan == LOCKF_WCHAN and p.sl >= min_seconds]


# Doctor reads a lock waiter's registers only once it has slept this long. A
# TDB record lock is normally held for well under a second, so a longer wait
# is worth a look at kernel memory, and a waiter about to wake is not read.
LOCK_WAIT_READ_SECONDS = 10

# What a process asleep in "lockf" asked for, from `service
# --print-syscall-registers` (r0-r3 are a system call's arguments on ARM).
# Two calls sleep there: flock(fd, how) and fcntl(fd, F_SETLKW, lock). Apple's
# xattr calls have no libc wrapper and go through syscall(2) (libc's
# SYS_syscall stub on both lanes), which takes the call's number in r0 and
# shifts its arguments one register up; one of them here would mean the
# kernel sleeps in "lockf" inside it.
ARM_MODE_MASK = 0x1F
ARM_USER_MODE = 0x10
FCNTL_F_SETLKW = 9
FLOCK_OPERATIONS = {1: "LOCK_SH", 2: "LOCK_EX"}
APPLE_FD_XATTR_SYSCALLS = {377: "fsetxattr", 380: "fgetxattr", 383: "flistxattr", 386: "fremovexattr"}
_REGISTERS_LINE = re.compile(
    r"^(\d+) wchan=(\S+) spsr=([0-9a-f]{8}) r0=([0-9a-f]{8}) r1=([0-9a-f]{8}) r2=([0-9a-f]{8})"
    r" r3=([0-9a-f]{8}) pc=([0-9a-f]{8})$"
)
_FSTAT_HEADER = ["USER", "CMD", "PID", "FD"]


def _names_file(row: str | None) -> bool:
    return row is not None and row.split()[4].startswith("/")


def read_lock_waits(output: str) -> tuple[list[dict[str, object]], str]:
    """Each lock waiter's call and the file its descriptor names, from
    lock_waiters_command output: the service's register lines (and its
    per-process errors), then fstat's rows (USER CMD PID FD MOUNT INUM MODE
    SIZE R/W) for the same processes.

    Returns one reading per register line, and the evidence: the service's
    lines, then fstat's header and only the rows for the descriptors the
    readings name, so a long descriptor table cannot push the registers out
    of a size-limited debug field. A call is read only from a process the
    service saw in "lockf" before and after reading its frame, whose spsr
    says the frame was saved on entry from a program; otherwise the reading
    says which of those failed. When the registers fit both an Apple xattr
    call (number in r0, descriptor in r1) and a lock call (descriptor in r0,
    operation in r1), the one whose descriptor fstat lists as a file wins;
    with both or neither, the reading is "ambiguous" and names both. A file
    is fstat's row past the descriptor: mount point, inode, mode, size, R/W.
    """
    header: str | None = None
    rows: dict[tuple[int, int], str] = {}
    lines: list[str] = []
    registers: list[tuple[int, str, list[int]]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _REGISTERS_LINE.match(line)
        if match:
            registers.append((int(match.group(1)), match.group(2), [int(value, 16) for value in match.groups()[2:]]))
            lines.append(line)
            continue
        fields = line.split()
        if fields[:4] == _FSTAT_HEADER:
            header = header or line
        elif len(fields) >= 5 and fields[2].isdigit():
            # A descriptor row; the cwd and root rows (wd, root) name none.
            if fields[3].rstrip("*").isdigit():
                rows.setdefault((int(fields[2]), int(fields[3].rstrip("*"))), line)
        else:
            lines.append(line)
    calls: list[dict[str, object]] = []
    named: set[tuple[int, int]] = set()
    for pid, wchan, (spsr, r0, r1, r2, _r3, _pc) in registers:
        fd: int | None = None
        if wchan != LOCKF_WCHAN:
            call = f"not waiting in lockf ({wchan})"
        elif spsr & ARM_MODE_MASK != ARM_USER_MODE:
            call = "not a user-mode frame"
        else:
            readings: list[tuple[str, int]] = []
            if r1 == FCNTL_F_SETLKW:
                readings.append(("fcntl F_SETLKW", r0))
            elif r1 in FLOCK_OPERATIONS:
                readings.append((f"flock {FLOCK_OPERATIONS[r1]}", r0))
            if r0 in APPLE_FD_XATTR_SYSCALLS:
                readings.append((APPLE_FD_XATTR_SYSCALLS[r0], r1))
            if len(readings) == 2:
                named.update((pid, descriptor) for _, descriptor in readings)
                files = [reading for reading in readings if _names_file(rows.get((pid, reading[1])))]
                if len(files) == 1:
                    readings = files
            if len(readings) == 1:
                call, fd = readings[0]
            elif readings:
                call = "ambiguous: " + " or ".join(f"{name} on fd {descriptor}" for name, descriptor in readings)
            else:
                call = f"unrecognized (r0={r0:#x} r1={r1:#x} r2={r2:#x})"
        row = rows.get((pid, fd)) if fd is not None else None
        if fd is not None:
            named.add((pid, fd))
        calls.append({"pid": pid, "call": call, "fd": fd, "file": " ".join(row.split()[4:]) if row else None})
    kept = [rows[key] for key in sorted(named) if key in rows]
    if kept:
        lines += [header, *kept] if header else kept
    return calls, "\n".join(lines)


# Each stop script ends a failed stop with one of these lines on stderr for
# every process it left and every child of one (a manager waits for its
# children), with ps's state, seconds asleep and wait channel from the table
# alone, which never waits: stop_failure reads them. Zombies have exited.
# The service stop adds the label it named the process by (STOP_LABEL_*).
# ps failing here only loses the lines; the stop fails either way.
STOP_STUCK_PREFIX = "tc-stop: stuck"
# The service stop's labels for the supervisor and for a process whose
# command line it could not read.
STOP_LABEL_MANAGER = "manager"
STOP_LABEL_UNREADABLE = "unreadable"
STOP_STUCK_FUNCTION = r'''
report_stop_stuck() {
    # $1: the PIDs the stop left, blank-separated; $2: a ucomm whose every
    # process it left; $3: "PID:LABEL" words for the processes it named.
    stop_left=" $1 "
    stop_comm=${2:-}
    stop_labels=${3:-}
    stop_ps=$(__STUCK_PS__ 2>/dev/null) || return 1
    while read -r stop_pid stop_ppid _stop_pgid stop_stat stop_sl stop_wchan _stop_time stop_ucomm _stop_rest; do
        case "$stop_stat" in Z*|"") continue ;; esac
        case "$stop_left" in
            *" $stop_pid "*|*" $stop_ppid "*) ;;
            *) [ -n "$stop_comm" ] && [ "$stop_ucomm" = "$stop_comm" ] || continue ;;
        esac
        stop_label=
        for stop_pair in $stop_labels; do
            case "$stop_pair" in "$stop_pid":*) stop_label=" label=${stop_pair#*:}" ;; esac
        done
        echo "__PREFIX__ pid=$stop_pid comm=$stop_ucomm stat=$stop_stat sl=$stop_sl wchan=$stop_wchan$stop_label" >&2
    done <<EOF_STOP_STUCK
$stop_ps
EOF_STOP_STUCK
    return 0
}
'''.replace("__STUCK_PS__", STUCK_PROCESS_PS_COMMAND).replace("__PREFIX__", STOP_STUCK_PREFIX)


def render_stop_service_runtime(*, attempts: int = 5, supervisor_seconds: int = SUPERVISOR_STOP_SECONDS) -> str:
    # Stop every launcher before its workers, including launchers forked during
    # shutdown. Apple's daemons and unrelated `service` processes are not ours.
    # Supervisors get supervisor_seconds of one-second passes; workers and the
    # SIGKILL escalation of launcher shells keep the shorter attempts budget.
    # The manager only ever gets SIGTERM: it stops its own children, with
    # SIGKILL after their grace. A worker still there on the last pass but
    # one gets SIGKILL, with one more pass to see it go; one left after that
    # may still be exiting. stop_failure tells that from one stuck on the
    # disk, and from the manager left after its budget (StopFailure.stuck).
    return (PS_ROWS_FUNCTION + STOP_STUCK_FUNCTION + r'''
set -f
managed_processes() {
    managed_ps=$(ps_rows sh service) || return 1
    while read -r pid _ppid _pgid state _sl _wchan _time comm command; do
        case "$state" in Z*|"") continue ;; esac
        if [ "$command" = '__UNREADABLE__' ]; then
            # It may be one of ours: wait for it in both scopes, but never
            # signal a process that may be someone else's.
            printf '%s unknown %s\n' "$pid" "$comm"
            continue
        fi
        if [ "$comm" = sh ]; then
            # Match argv, not text embedded in the SSH `sh -c` wrapper.
            set -- $command
            case "${1:-}" in /bin/sh|sh) shift ;; esac
            case "${1:-}" in
                /mnt/Flash/rc.local|/mnt/Flash/boot.sh|/mnt/Flash/start-samba.sh|\
                /mnt/Flash/manager.sh|/mnt/Flash/watchdog.sh)
                    kind=shell
                    label=${1##*/}
                    label=${label%.sh} ;;
                *) continue ;;
            esac
        elif [ "$comm" = service ]; then
            # A failed stop names the supervisor "manager" and a worker
            # "service".
            label=manager
            case "$command" in
                '/mnt/Flash/service run'|'/mnt/Flash/service run '*|\
                '/mnt/Flash/service manager'|'/mnt/Flash/service manager '*|\
                'service: role=manager'|'service: role=manager '*|\
                '/mnt/Memory/samba4/sbin/service run'|'/mnt/Memory/samba4/sbin/service run '*)
                    kind=supervisor ;;
                '/mnt/Flash/service'|'/mnt/Flash/service '*|\
                '/mnt/Memory/samba4/sbin/service'|'/mnt/Memory/samba4/sbin/service '*|\
                'service: role=mdns '*|'service: role=netbios '*|'service: role=telemetry '*|\
                'service: role=discovery '*|'service: role=job '*)
                    kind=worker
                    label=service ;;
                *) continue ;;
            esac
        else
            continue
        fi
        case "$scope:$kind" in
            supervisor:shell|supervisor:supervisor|worker:worker)
                printf '%s %s %s\n' "$pid" "$kind" "$label" ;;
        esac
    done <<EOF_PS
$managed_ps
EOF_PS
    return 0
}
report_stuck() {
    # Show what each process that did not stop, and each of its children, is
    # waiting on, so a failed stop says whether the disk was the cause.
    stuck=" $1 "
    __STUCK_PS__ 2>/dev/null | while read -r pid ppid _pgid state _sl wchan _time comm _rest; do
        case "$stuck" in
            *" $pid "*|*" $ppid "*)
                echo "still running: pid=$pid ppid=$ppid stat=$state wchan=$wchan comm=$comm" >&2 ;;
        esac
    done
}
for scope in supervisor worker; do
    attempt=0
    limit=__ATTEMPTS__
    [ "$scope" != supervisor ] || limit=__SUPERVISOR_SECONDS__
    while :; do
        processes=$(managed_processes) || exit 1
        [ -n "$processes" ] || break
        if [ "$attempt" -gt "$limit" ]; then
            pids=
            labels=
            while read -r pid kind label; do
                if [ "$kind" = unknown ]; then
                    echo "process $label did not show its command line (pid $pid); retry after its active work finishes" >&2
                    labels="$labels $pid:__UNREADABLE_LABEL__"
                else
                    echo "process $label did not stop; retry after its active work finishes" >&2
                    labels="$labels $pid:$label"
                fi
                pids="$pids $pid"
            done <<EOF_BUSY
$processes
EOF_BUSY
            report_stuck "$pids"
            report_stop_stuck "$pids" "" "$labels"
            exit 1
        fi
        # Signal the whole snapshot before waiting. Rescan each pass: a boot
        # script may have forked a manager after the preceding snapshot.
        while read -r pid kind label; do
            if [ "$kind" = unknown ]; then
                :
            elif [ "$kind" = shell ] && [ "$attempt" -gt 0 ] && [ "$attempt" -ge __ATTEMPTS__ ]; then
                /bin/kill -9 "$pid" 2>/dev/null || true
            elif [ "$kind" = worker ] && [ "$attempt" -gt 0 ] && [ "$attempt" -ge $((__ATTEMPTS__ - 1)) ]; then
                /bin/kill -9 "$pid" 2>/dev/null || true
            else
                /bin/kill -TERM "$pid" 2>/dev/null || true
            fi
        done <<EOF_STOP
$processes
EOF_STOP
        [ "$attempt" -ge "$limit" ] || sleep 1
        attempt=$((attempt + 1))
    done
done
''').replace("__ATTEMPTS__", str(attempts)).replace(
        "__SUPERVISOR_SECONDS__", str(supervisor_seconds)
    ).replace("__STUCK_PS__", STUCK_PROCESS_PS_COMMAND).replace("__UNREADABLE__", UNREADABLE_COMMAND).replace(
        "__UNREADABLE_LABEL__", STOP_LABEL_UNREADABLE
    ).strip()


# Metadata and diagnostic jobs that outlive the SSH session that started them:
# the native migrator (ucomm truncated to 15 characters), shell migrations of
# older releases, and the manager's jobs. Prints "pid ucomm" for each, and
# "pid ucomm unreadable" for a shell or service process whose command line was
# not read: it may be one, so it is waited for but never signalled.
# device.migration_jobs matches the same migrators in Python; keep them in step.
IDLE_JOBS_FUNCTION = PS_ROWS_FUNCTION + r'''
idle_jobs() (
    # A shell's arguments may hold glob patterns; never expand them.
    set -f
    jobs_ps=$(ps_rows sh service) || exit 1
    while read -r pid _ppid _pgid state _sl _wchan _time comm rest; do
        case "$state" in Z*|"") continue ;; esac
        case "$comm:$rest" in
            'sh:__UNREADABLE__'|'service:__UNREADABLE__')
                echo "$pid $comm unreadable"
                continue ;;
        esac
        busy=
        case "$comm" in
            tc-xattr-hfs-mi*|xattr-hfs-migra*) busy=1 ;;
        esac
        if [ "$comm" = service ]; then
            case "$rest" in
                'service: role=job '*|'/mnt/Flash/service --once '*) busy=1 ;;
            esac
        fi
        if [ "$comm" = sh ]; then
            set -- $rest
            case "${1:-}" in /bin/sh|sh) shift ;; esac
            case "${1:-}" in
                /mnt/Flash/migrate.sh|/mnt/Flash/xattr-migrate-wrapper.sh) busy=1 ;;
            esac
        fi
        [ -z "$busy" ] || echo "$pid $comm"
    done <<EOF
$jobs_ps
EOF
)
'''.replace("__UNREADABLE__", UNREADABLE_COMMAND)


def render_wait_for_idle_jobs(*, attempts: int = 5) -> str:
    # An interrupted SSH session may leave a migration or diagnostic child.
    # Never unlink its executable or kill it halfway through a metadata write.
    # Deploy waits for a running migration before this (wait_for_previous_migration),
    # so in practice this waits out the manager's short jobs.
    return (IDLE_JOBS_FUNCTION + r'''
attempt=0
while :; do
    busy=$(idle_jobs) || exit 1
    [ -n "$busy" ] || exit 0
    if [ "$attempt" -ge __ATTEMPTS__ ]; then
        echo 'migration or diagnostic work is still active; retry after it finishes' >&2
        exit 1
    fi
    attempt=$((attempt + 1))
    sleep 1
done
''').replace("__ATTEMPTS__", str(attempts)).strip()


def render_stop_idle_jobs(*, attempts: int = 5) -> str:
    # Uninstall removes everything these jobs work on, so it stops them instead
    # of waiting: SIGTERM on each pass, SIGKILL once the attempts are spent.
    return (IDLE_JOBS_FUNCTION + STOP_STUCK_FUNCTION + r'''
attempt=0
while :; do
    busy=$(idle_jobs) || exit 1
    [ -n "$busy" ] || exit 0
    if [ "$attempt" -gt __ATTEMPTS__ ]; then
        pids=
        while read -r pid comm unreadable; do
            if [ -n "$unreadable" ]; then
                echo "process $comm did not show its command line (pid $pid)" >&2
            else
                echo "job $comm (pid $pid) did not stop" >&2
            fi
            pids="$pids $pid"
        done <<EOF_BUSY
$busy
EOF_BUSY
        report_stop_stuck "$pids"
        exit 1
    fi
    signal=TERM
    [ "$attempt" -lt __ATTEMPTS__ ] || signal=KILL
    while read -r pid comm unreadable; do
        [ -n "$unreadable" ] || /bin/kill -$signal "$pid" 2>/dev/null || true
    done <<EOF_STOP
$busy
EOF_STOP
    attempt=$((attempt + 1))
    sleep 1
done
''').replace("__ATTEMPTS__", str(attempts)).strip()


def _ucomm_pkill_pattern(name: str) -> str:
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
    if not name or any(char not in allowed for char in name):
        raise ValueError(f"Unsafe process name: {name!r}")
    return f"^{name}$"


def render_process_present(case_pattern: str, *, when_ps_fails: int = 0) -> str:
    """Exits 0 while a live process's ucomm matches CASE_PATTERN (a sh case
    pattern), 1 when none does, and `when_ps_fails` when ps fails."""
    return (
        f"ps_out=$(/bin/ps ax -o stat= -o ucomm= 2>/dev/null) || exit {when_ps_fails}; "
        "printf '%s\\n' \"$ps_out\" | { "
        "while read -r state comm; do "
        'case "$state" in Z*) continue ;; esac; '
        f'case "$comm" in {case_pattern}) exit 0 ;; esac; '
        "done; exit 1; }"
    )


# A whole line, so that the SSH error of a stop that timed out, which quotes
# the command (this text included) on one line, never reads as one.
_STOP_STUCK_LINE = re.compile(
    re.escape(STOP_STUCK_PREFIX) + r" pid=(\d+) comm=(\S+) stat=(\S+) sl=(\d+) wchan=(\S+)(?: label=(\S+))?"
)


@dataclass(frozen=True)
class LeftProcess(Process):
    """A process a failed stop left, with the label the stop named it by:
    the service stop's STOP_LABEL_MANAGER, "service" for a worker, a boot
    script's name, STOP_LABEL_UNREADABLE; None for a child or another stop's."""

    label: str | None = None


def stop_stuck_processes(output: str) -> list[LeftProcess]:
    """The processes a failed stop left (STOP_STUCK_FUNCTION's lines), from
    its output or the SSH error that carries it. Other text is ignored."""
    rows = []
    for line in output.splitlines():
        match = _STOP_STUCK_LINE.fullmatch(line.rstrip())
        if match is None:
            continue
        pid, comm, stat, sl, wchan, label = match.groups()
        rows.append(LeftProcess(int(pid), 0, 0, stat, int(sl), wchan, "", comm, label=label))
    return rows


@dataclass(frozen=True)
class StopFailure:
    """What a failed stop left running, and which of it waits for the disk."""

    left: tuple[LeftProcess, ...]
    disk_waits: tuple[StuckProcess, ...]

    @property
    def supervisor_left(self) -> bool:
        """The service stop left the manager after its SUPERVISOR_STOP_SECONDS,
        twice its children's grace, or a service process it never read
        (asleep in the kernel on two looks), which may be the manager."""
        return any(
            p.label == STOP_LABEL_MANAGER or (p.label == STOP_LABEL_UNREADABLE and p.ucomm == "service")
            for p in self.left
        )

    @property
    def stuck(self) -> bool:
        """A process waits for the disk as disk_io_stalls counts one, or the
        manager did not stop (supervisor_left): manager_stop_timeout, whose
        card says to unplug. Otherwise what is left was still exiting (the
        service stop sends service processes only SIGTERM) or asleep for
        another reason, and a later try may find it gone."""
        return bool(self.disk_waits) or self.supervisor_left

    def debug_fields(self) -> dict[str, object]:
        """Telemetry: each process left, under stop_stuck or stop_busy."""
        rows = []
        for p in self.left:
            row: dict[str, object] = {"comm": p.ucomm, "stat": p.stat, "sl": p.sl, "wchan": p.wchan}
            if p.label is not None:
                row["label"] = p.label
            rows.append(row)
        return {"stop_stuck" if self.stuck else "stop_busy": rows}


def stop_failure(output: str) -> StopFailure | None:
    """The failure a stop's output reports; None without any
    STOP_STUCK_FUNCTION line, as for a stop that failed another way."""
    left = tuple(stop_stuck_processes(output))
    if not left:
        return None
    stuck = (_stuck_row(process) for process in left)
    return StopFailure(left, tuple(s for s in stuck if s is not None and _waits_for_disk(s)))


def render_stop_processes_by_ucomm(names: tuple[str, ...], *, attempts: int = 5) -> str:
    """One script that stops every process with each kernel name (ucomm),
    in order: TERM, up to `attempts` one-second waits, SIGKILL for one that
    outlived it, the same waits again. The first name a process still holds
    ends the script with status 1, a "process NAME did not stop" line and the
    stuck report (STOP_STUCK_FUNCTION); later names are left alone. The
    helpers are defined once, so the script stays small for any number of
    names, and ps failing reads as a process still there."""
    if not names:
        raise ValueError("No process names to stop")
    # pkill matches ucomm only: with -f it would read every process's
    # command line (see UNREADABLE_COMMAND). The names are checked here, so
    # the shell takes them as plain words.
    words = " ".join(shlex.quote(_ucomm_pkill_pattern(name)[1:-1]) for name in names)
    return (STOP_STUCK_FUNCTION + r'''
stop_present() {
    stop_present_ps=$(/bin/ps ax -o stat= -o ucomm= 2>/dev/null) || return 0
    printf '%s\n' "$stop_present_ps" | {
        while read -r stop_state stop_comm; do
            case "$stop_state" in Z*) continue ;; esac
            [ "$stop_comm" != "$1" ] || exit 0
        done
        exit 1
    }
}
stop_wait() {
    stop_attempt=0
    while stop_present "$1"; do
        [ "$stop_attempt" -lt __ATTEMPTS__ ] || return 0
        stop_attempt=$((stop_attempt + 1))
        sleep 1
    done
}
stop_one() {
    /usr/bin/pkill "^$1\$" >/dev/null 2>&1 || true
    stop_wait "$1"
    if stop_present "$1"; then
        /usr/bin/pkill -9 "^$1\$" >/dev/null 2>&1 || true
        stop_wait "$1"
    fi
    if stop_present "$1"; then
        echo "process $1 did not stop" >&2
        # The exit status is the failure; the report only describes it.
        report_stop_stuck "" "$1"
        return 1
    fi
}
for stop_name in __NAMES__; do
    stop_one "$stop_name" || exit 1
done
''').replace("__ATTEMPTS__", str(attempts)).replace("__NAMES__", words).strip()


# Shell readers of capture_ps_out's rows (ps_rows' layout: pid ppid pgid stat
# sl wchan time ucomm, then the command line).
PROBE_PROCESS_HELPERS = (
    PS_CAPTURE_FUNCTION
    + r'''
smbd_parent_process_present() {
    ps_out=$1
    smbd_pids=""
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        set -- $line
        [ "$#" -ge 8 ] || continue
        case "$4" in
            Z*) continue ;;
        esac
        if [ "$8" = "smbd" ]; then
            smbd_pids="$smbd_pids $1"
        fi
    done <<EOF
$ps_out
EOF

    while IFS= read -r line; do
        [ -n "$line" ] || continue
        set -- $line
        [ "$#" -ge 8 ] || continue
        case "$4" in
            Z*) continue ;;
        esac
        if [ "$8" = "smbd" ]; then
            case " $smbd_pids " in
                *" $2 "*) ;;
                *) return 0 ;;
            esac
        fi
    done <<EOF
$ps_out
EOF
    return 1
}

# Sets role_unreadable to the PIDs of the service processes whose command
# lines capture_ps_out did not read: any of them may hold the role.
native_service_role_present() {
    role_ps=$1
    wanted_role=$2
    role_unreadable=
    while IFS= read -r role_line; do
        set -- $role_line
        [ "$#" -ge 9 ] || continue
        case "$4" in Z*) continue ;; esac
        [ "$8" = service ] || continue
        role_pid=$1
        shift 8
        if [ "$#" -eq 1 ] && [ "$1" = '__UNREADABLE__' ]; then
            role_unreadable="$role_unreadable $role_pid"
            continue
        fi
        [ "$#" -ge 2 ] || continue
        if [ "$1" = 'service:' ] && [ "$2" = "role=$wanted_role" ]; then return 0; fi
        if [ "$1" = /mnt/Flash/service ] && [ "$2" = "$wanted_role" ]; then return 0; fi
    done <<EOF_ROLE
$role_ps
EOF_ROLE
    return 1
}

manager_process_present_for_volume() {
    native_service_role_present "$1" manager
}

capture_fstat_for_ucomm() {
    ps_out=$1
    ucomm=$2
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        set -- $line
        [ "$#" -ge 8 ] || continue
        [ "$8" = "$ucomm" ] || continue
        case "$4" in
            Z*) continue ;;
        esac
        # NetBSD 4 has fstat but not netstat/sockstat/lsof. Scope fstat to
        # candidate PIDs so activation checks do not scan every open file on a
        # busy Time Capsule.
        /usr/bin/fstat -p "$1" 2>/dev/null || true
    done <<EOF
$ps_out
EOF
}
'''.replace("__UNREADABLE__", UNREADABLE_COMMAND)
)
