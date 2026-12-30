# Native device helpers

`service.sources` links one fully static device executable, with independent
`manager`, `discovery`, and `telemetry` processes and diagnostic entrypoints.
Common code is linked once. No role uses pthreads, and host regressions compile
the same unified source list.

| Entrypoint | Responsibility |
| --- | --- |
| `service manager` | Event-driven supervision, Apple volume activation, guarded RAM staging, Samba configuration and child lifetimes. |
| `service discovery` | Bonjour registrations through Apple's mDNSResponder and one owned native wcifsnd child. |
| `service telemetry --daemon` | Heartbeat collection, POST and scheduling. |
| `service --print-*` | Existing identity, hashing and network diagnostics. |

Build the device image with `build/service.sh`, `build/serviceoldle.sh`, or
`build/serviceoldbe.sh` using the existing NetBSD SDK lanes. Boot executes the
Flash copy. Samba and optional rsync execute from RAM because Apple may unmount
the HDD. Discovery and telemetry collect their own network plans; the manager
is network-blind and passes successfully applied disk shares to discovery as
argv.

`service/diskd.c` is the disk-owner state machine. It does no I/O: the manager
gives it one observation per pass and carries out the actions it returns. It
hands disks from Apple's stock `diskd` to the manager's loopback `diskd`
without killing either, and holds claims, staging and new service starts until
the loopback owner answers its RPCs. See [Disk owner handoff](#disk-owner-handoff).

Bonjour registrations use `name=NULL` and flags `0`: Apple owns the default
instance name and conflict renaming across SMB/ADisk. This follows the live
stock `diskd` test on 2026-09-19, where an SMB-only collision renamed both
services together without changing `syNm` or the hostname. Successful callback
names are accepted as returned; they are not treated as conflicts against ACP.

`common/` is the shared device-facts collector (v3.1.0): `iflist.c` walks
`sysctl(NET_RT_IFLIST)` itself (Apple's kernel `if_msghdr` differs from the
SDK's, so `getifaddrs()` returns garbage names), `acp.c` runs `acp -q`
children with timeouts and a non-blocking mode, `config.c` decodes the flash
config literally, and `topology.c`/`policy.c`/`identity.c`/`plan.c` turn
those facts into a `struct device_plan` (link roles, service masks and
identity) with the retained-policy rules of the redesign plan.
`loop.c` is the daemons' select loop (PF_ROUTE debounce + 30 s poll).
Host test builds (`TC_NATIVE_TEST`) accept `--facts-file` snapshots. Device
builds omit the fixture parser and accept only live facts; top-level
`service --print-link-plan` remains available for live diagnostics.
There is no shared plan daemon or cache/status file; each process owns its own
last validated plan. Fixtures from both device lanes live under
`tests/native/fixtures/iflist/`.

ACP capture uses one process/timeout engine with independent multiline and
whitespace-trimming options and caller-owned buffers. Scalar facts retain their
256-byte first-line, trimmed behavior; raw password and MaSt reads preserve
whitespace. `service --print-device-nt-hash` reads `syPW` and hashes it without
passing plaintext through the shell or temporary files. Its raw capture is
limited to 8 KiB; the existing hash-input limit remains 4096 bytes.
`service --print-samba-identity` returns a versioned four-line response with
NetBIOS name, server string and observed fruit model. Legacy name/model overrides
are rejected; deploy no longer forwards them. The manager stages Samba, and so
discovery, under the NetBIOS name of the hostname it maps in `/etc/hosts`, not
the one its settings read derived: the first read at boot runs before ACPd sets
the hostname and falls back to `syNm`.

smbd and rsync are separate units (`service/manager.c` `struct unit`), each with
its RAM image, staging job and publish, and both go through one pump
(`pump_unit`) and one launch gate; `struct unit_kind` holds what differs.
Samba's run maps the hostname, writes its three files and copies smbd; rsync's
run writes rsyncd.conf and copies rsync. Neither waits on, stops or copies the
other, and a payload is valid with Samba's files alone. A run that copies a
binary anew and fails stops the program still serving the old copy. Deploy
names the payload in the Flash config (`struct tc_payload_name`):
`TC_PAYLOAD_VOLUME`, the UUID of the volume it is on, `TC_PAYLOAD_DISK` (`usb` or
`internal`), the kind of disk that volume is on, and `TC_SMBD_CRC32` and
`TC_RSYNC_CRC32`, the CRC-32 of each binary there. Samba runs from `.samba4` on
that volume. A volume's UUID can change without an erase (Firmware facts, "Disks
and HFS"), so while no listed volume has it, a volume on the same kind of disk
counts as that one if its smbd has the deployed CRC-32. A copy another release
left on a disk deploy could not clean therefore never runs, not even alone. The
UUID and the two CRC-32s are one record: without all of them no volume is named,
and the title says `payload=missing`. Every deploy
writes them, and removes `rc.local` first and installs it last, so no manager
starts with the config of an earlier install. The CRC-32s are on the Flash and
not beside the binaries, so a disk another device installed to in the meantime
gives `payload=damaged` and does not run that device's Samba. Checkup reads
`TC_PAYLOAD_DISK` too, to name the disk once the device no longer lists it.
Staging checks the bytes it reads against the CRC-32s, and a
read error (EIO) counts as damage too; each launch checks the RAM image, so a
copy damaged in RAM, or gone, is copied afresh instead of crashing at every
relaunch, and each program starts only from a copy its unit verified.
`samba/image.c` holds the rules for each image: after damage, on the disk or in
RAM, the next copy waits 5, 15, then 60 s and copies go on every 60 s until the
program serves from one; a retry first checks the disk copy in place, so damage
that has not changed is neither copied into RAM nor logged again, and each wait
is logged once. Disk damage stays reported until a copy's bytes match. That
wait paces copies only; each unit has its own retry for failed runs: Samba's
after 5 s, rsync's after 5, 15, then 60 s, which a publish, another payload or
rsync turned back on starts over. Both units have the same verdicts, which
waiting does not clear: Samba's in the title as `payload=missing|damaged|unreadable`
(no volume with the files connected, smbd damaged, or a disk that could not read
it),
rsync's as `rsync=missing|damaged|unreadable` (rsync or rsyncd.conf missing
from the payload, rsync damaged, or unreadable). Unreadable is a read that
failed with EIO, or that took longer than `TC_PAYLOAD_READ_BUDGET_MS` (90 s while bytes remain; a healthy disk returns
smbd in seconds; two reads and the run's other steps fit the 240 s staging
deadline, and the verdict lands within Activate's and doctor's startup windows):
the disk is failing, so a new disk fixes it, not a reinstall. The manager keeps
checking the disk copy, after 5 and 15 s, then 60 s doubling each time up to a
day (`TC_UNREADABLE_MAX_MS`), so a failing disk the user is copying files
off is not kept busy, and clears the verdict once the disk returns it whole.
Each copy's time is logged (`stage: copied smbd in N ms`), and a copy that
took 30 s or more (`TC_SLOW_COPY_MS`) goes out once per manager and program as
a `slow_copy:<name>:<seconds>` heartbeat, a once-report like the verdicts', which
shows how close healthy disks come to the budget. Doctor, deploy and Activate report each with its fix
(`DISK_PAYLOAD_PROBLEMS` in `device/probe.py`, which the host manager tests and
the app's contract test hold to the title); rsync's leave Samba serving. They
stop waiting at the other verdicts, but wait out their window through an
unreadable one, which the manager's next checks may clear. Each
verdict also goes out once per manager as a `payload:<verdict>` or
`rsync:<verdict>` heartbeat; a verdict that changes is reported again. They wait for rsync as for Samba:
until it is ready, a verdict says why it is off, or their window ends, which
reports rsync alone (`rsync_not_running`, which sends the user to Checkup) when
Samba serves. A run's findings about the payload count only from a disk that
stayed the payload's until the run ended: a disk going away reads as files
missing or other bytes. smbd missing from a payload is storage's to report
(`payload=missing`), since Samba's files are what makes one. Activate never
restarts a Samba that serves; it waits for rsync instead. A publish while smbd is still starting
reaches it as a SIGHUP once it is ready. rsync's RAM files go once rsync is
disabled or its payload is gone, including files an earlier manager left. A
symlink at the RAM path is a test build linked in by hand: it must be readable
but need not match.

The manager reads `acp -q MaSt` asynchronously, with a native parser,
five-second topology confirmation and ten-second recovery poll. Apple
EVFILT_DEVICE notifications trigger earlier storage observations even if a brief
detach/replug leaves inventory unchanged.

`service --print-file-locks FILE...` prints each `fcntl()` byte-range lock
other processes hold on the files (`F_GETLK` from offset 0, resuming after each
lock it reports), as `FILE pid PID read|write START+LENGTH`. A read lock on byte
4 of a `.tdb` file ends in ` (TDB open marker)`: every process that has the TDB
open holds one, and only one holder is listed. Both kernels report a `flock()`
lock too, as `pid -1 write 0+0`: it belongs to an open file, not a process.
Doctor runs it on Samba's RAM TDBs when an smbd waits in `lockf`, to name the
holder.

`service --print-syscall-registers PID...` prints the user registers each
process entered its current system call with, as `PID wchan=WCHAN spsr=… r0=…
r1=… r2=… r3=… pc=…` in hex. It reads the `struct trapframe` at the top of the
process's 8 KB u-area through `/dev/kmem`, at the address `KERN_PROC2` reports,
so it neither stops the process nor reads its memory. It reads the wait channel
before and after the frame and prints `PID: changed during the read` instead
when the two differ: the frame of a process that woke holds another call's
arguments. The NetBSD 6 lane's frame has a pad word after `spsr`
(`TC_TRAPFRAME_FILL`); NetBSD 4's has none, and since the frame ends at the top
of the u-area either way, only `spsr` depends on it. Doctor runs it for each
smbd that has slept in `lockf` for 10 seconds or more: r0-r3 are the call's
arguments, so `r1` tells `flock()` from `fcntl(F_SETLKW)` and `r0` gives the
descriptor.

Cold start grants no sharing services until critical facts validate. Failed
rereads retain permissions only on unchanged interfaces. Each discovery or
telemetry process owns its history directly in C; no process serializes or
transfers retained policy.

Module headers declare cross-module functions; every other function is
`static`. This matters on NetBSD 4, where the linker deliberately does not use
section garbage collection because it can discard required ELF notes, so an
unused external function would stay in the binary. Do not include
implementation `.c` files.

The manager owns foreground Samba in a separate process group and waits for the
whole group before replacing executables or clearing locks. Anonymous stdin
pipes carry parent lifetime to managed roles; telemetry's is a socketpair that
also carries the manager's reports (see "Telemetry protocol"). Setup work runs in bounded child
jobs so slow disks do not block supervision. Singleton ownership uses a lock on
the existing service executable, without a new PID or status file.

The manager also recovers buffer-cache stalls (NetBSD kern/60584, unfixed in
Apple's NetBSD 4 and 6 kernels; `service/bufstall.c`). `getnewbuf()` can sleep
forever when `buf_lotsfree()` refuses a fresh buffer and every cached one is
busy. The sleepers cannot be killed, and each new connection or job adds one
until `fork()` reaches `kern.maxproc` and the device stops
answering SSH and SMB. Nothing on the recovery path forks or starts a process:
on each loop pass, at most once a second, the manager reads every process's
wait message with `sysctl(KERN_PROC2)` into a static buffer. When a process
has waited in `getnewbu`, `needbuf` or `buf_mall` (8-byte truncated names) for
5 s, the manager sets `vm.bufmem_lowater` to `vm.bufmem_hiwater - 16`, the
highest value the kernel accepts, and reads `/dev` 128 times itself. FFS reads
directories with `bread()`, and each buffer release wakes the sleepers (all of
them on NetBSD 4, one per release on NetBSD 6), which then get fresh buffers.
It repeats the wake every second while a process stays stalled (40 ms on
NetBSD 6, 94 ms on NetBSD 4) and logs only after acting, because NetBSD 4's
`/mnt/Memory` is MFS, whose writes can themselves wait for a buffer. It also
runs while the manager stops, when stuck Samba workers would block the drain.

Apple's value (`hiwater >> 3`, as `buf_setwm()` sets it) comes back 10 s after
the last stalled process, so the raise never keeps the pagedaemon from
draining the cache for long. A process that stays stalled 60 s into a raise
(whenever it started waiting) means the raise is not helping: Apple's value is
restored and the raise is tried again 60 s later. A cache already at its
high-water mark is logged once and rechecked every 60 s. A higher low-water
mark found at start, or a restore the kernel refused, is restored on the next
sample. When an episode ends, one heartbeat (at most one delivered an hour)
reports `bufstall:<outcome>:<longest wait in s>`, with outcome `resolved`,
`stuck`, `capped` or `failed`; episodes that end before the report goes to
telemetry are merged into their worst outcome and longest wait. The manager
hands each report to the telemetry daemon, which sends it and retries it until
it is delivered (see "Telemetry protocol"). Episodes that end while one is
handed make the next report; a daemon that exits with it unanswered hands it
back, merged with them, to the next daemon under the same token. These
snapshots live only in the manager, so a restart loses pending reports. A
permanent raise (PR 353) was
rejected: any low-water mark above `vm.bufmem` stops the pagedaemon from
draining the cache.

Known gaps: a cache at its high-water mark needs a temporary `hiwater` raise,
which is not done; real kernel-memory exhaustion is not fixed (the wake only
lets waiters retry, and the manager's own wake could sleep in `buf_malloc` on
NetBSD 4); on NetBSD 4 the manager's own log writes to MFS could block it;
NetBSD 6 kernel threads (pagedaemon) waiting in `needbuf` belong to process 0
and are not seen; a stall that never clears is never reported, and its stuck
Samba workers still keep the manager from exiting.

The manager also reports two states nothing in user space can clear; it
never restarts the device for them. A process asleep uninterruptibly for 2
minutes without running is named in the title (`stuck=PID:COMM:WAIT:SECONDS`)
and, after 5 minutes, in a `stuck:<comm>:<wait>:<seconds>` heartbeat
(`stuck-cleared:...` when a reported one ends). When the disk with the Samba
files is listed in MaSt but has not mounted for 10 minutes, or none listed is
that disk and none mounts, so Samba is off (diskd can hang on a disk that stopped answering, which a restart
clears), the title carries `unmounted=<start>` on the `started=` clock and one
`unmounted:internal` or `unmounted:usb` heartbeat goes out per manager (the
same once-per-manager reports as the payload verdicts': each reason retried
until delivered, then never sent again; the manager remembers 24 of them
(`ONCE_REPORTS`, counting those still waiting or in flight), and when that
list is full it logs once and sends no new one rather than resending one it
cannot record). Time diskd spends in `fsck_hfs` or `newfs_hfs` does not count
towards the 10 minutes; any other disk that does not mount, or one beside
Samba files that are known to be gone (`payload=missing`), is left to doctor,
which compares MaSt with the mount table and names an internal disk that is
out (`checks/internal_disk.py`). Doctor reads both words from the
title; `unmounted=` is its whole verdict. A restart of smbd with an emptied lock directory
(`/mnt/Locks` past 4 MiB, DETAIL.md) sends a `locks_reset:<KiB>` heartbeat.

Apple's mDNSResponder and afpserver remain alive; the AFP preference controls
advertising only. Loopback diskd retains filesystem ownership. Discovery alone
owns its wcifsnd child, started as `/usr/libexec/wcifsnd` because boot.sh's
`/sbin/wcifsnd` guard ignores ACPd's starts. Apple's child keeps the
addresses it read at startup, and ACPd starts wcifsnd again when the LAN
address changes (F22). So discovery restarts its child itself once a
validated plan's NBNS addresses differ from those the child started with, on
any interface, since the child read the WAN too. It never sends the child
SIGHUP. The manager removes any other
wcifsnd, and ACPd's wcifsfs, by PID within about a second of its per-second
process-table read, without replacing a running discovery generation. See
[runtime tests](../../tests/native/README.md).

Telemetry writes no files. It only reports: nothing a server answers is
read past the response head, so nothing on the device is downloaded or run
because of it.

## Program lifecycle

Every program the manager runs has one lifecycle, `service/lifecycle.c`: an
explicit state machine with no I/O and the time passed in. Its launch gate
says when the program may start; for smbd and rsync, which the audit judges
by the IPv4 and IPv6 wildcard listeners on their kind's `port` (445, 873),
its readiness half says what clients can reach and when a missing listener
restarts it.

| Launch gate event | Next start | Exit count |
|---|---|---|
| launch failed (fork) | after `TC_ROLE_RELAUNCH_MS` (5 s) | unchanged |
| exited after running under a minute | after `TC_ROLE_RETRY_MS` (1 s) doubled per exit | +1, up to 6 |
| exited after a minute or more | after 2 s | 1 |
| refused: its RAM copy is damaged | when the image's wait allows | unchanged |
| stopped as the manager asked | at once | unchanged |
| restarted for its listeners | after 5 s | unchanged |

| State | Meaning | Advertised, reloaded, lock-checked |
|---|---|---|
| SILENT | runs, answers on no listener: just started, or lost them all | no |
| PARTIAL | answers on one family; a deadline runs | yes |
| SERVING | answers on both | yes |
| DEFERRED | partial past its deadline, waiting for its clients | yes |

| From | The audit finds | Next | Then |
|---|---|---|---|
| a start | | SILENT | the start window runs |
| any running state | both families | SERVING | the image's wait starts over on the first answer; 10 minutes of it clears the count |
| SILENT | one family | PARTIAL | the same deadline |
| SERVING | one or none | PARTIAL or SILENT | a 2-minute grace, whatever the count |
| SILENT | none, at the deadline | stopped | restarts; the next start window doubles |
| PARTIAL | one, at the deadline, no clients | stopped | restarts; the next start window doubles |
| PARTIAL | one, at the deadline, clients | DEFERRED | waits for them |
| DEFERRED | no clients left, 24 h of them, or no listener | stopped | restarts; the next start window doubles |
| any | the leader exited, or a stop | stopped | not advertised while its group drains |

The start window is `TC_ROLE_READY_MS` (2 minutes), doubled for each restart
for missing listeners up to `TC_ROLE_READY_MAX_MS` (1 hour): a program that
cannot get one family (another program holds the port, or an rsync built
without IPv6) restarts at 2, 4, 8, 16 and 32 minutes, then hourly, and stays
advertised for the family it answers. A program that had both and loses one
gets 2 minutes, not its escalated window.

A program's clients are its established TCP connections, IPv4 and IPv6, on
its own port, read from the kernel's `net.inet.tcp.pcblist` and
`net.inet6.tcp6.pcblist` with `sysctl(3)` (`tc_tcp_clients`, `inspect.c`).
That read blocks on no process, where reading a process's arguments can wait
on one stuck on the disk, and needs no process title: our smbd sets none, so
its client children and its helpers look alike in `ps`. A restart for a
missing listener waits for the clients, up to `TC_ROLE_DEFER_MAX_MS` (24 h),
since a Mac keeps a mounted share's connection for days. A count that could
not be read counts as clients. The audit counts only for a program that may
meet its deadline or waits for its clients, and reads each table once for
both ports.

An audit that read the listeners judges them, as of when it started, since
the job can take 20 s; one whose `fstat` probe failed acts only at a
deadline or on the wait for clients; one that did not run (fork, process
table, timeout) changes no lifecycle. The log names the
family a restart, a loss or a wait is about, why a restart came (missing,
unread, idle, ceiling, silent), and a program that has both again. The
title's `wait=` word (`smbd:IPv6:clients`) names each partial program, and
doctor adds it to its listener failure. Each program's first restart or wait
for a listener sends one `listener:` report per manager.

## Audit schedule

`service/audit_schedule.c` says when the next audit is due, in place of
writes to one time from everywhere that wanted an audit. The audit is due at
the earliest of 30 s (`AUDIT_MS`) after the last one started, the requests
events made (SIGHUP, an owner change, a foreign NetBIOS daemon, a second
after the stopper signals), and the standing wishes worked out live each
pass (each program's lifecycle poll: a second after the last audit for 2
minutes after a start or a loss, then its deadline or its wait's ceiling;
every 10 s while the disk owner handoff is not ready). An audit serves the
requests due by its start; one for later, or made while it runs, is kept for
the next. One that fails or loses its result is retried 5 s (`JOB_RETRY_MS`)
later, and nothing audits sooner. Nothing overwrites another wish, so no
event pushes a deadline audit later.

## Storage schedule

`service/storage_schedule.c` says when the next storage pass is due and whether
the payload is missing, in place of separate flags and times in the manager. A
full pass is due when the inventory, the settings or a disk changes (at once, or
after the disk settles, 5 s); otherwise the retries the last pass left run at
their retry time (5 s, then 15 s, then 60 s), and SIGHUP brings either forward.
A pass that a newer change overtakes while it runs failed nothing: it takes no
backoff step, and the change already scheduled the next pass. The payload is
missing once two finished passes at least 30 s (`TC_PAYLOAD_RECHECK_MS`) apart
found the files on no volume that can hold them
(`tc_storage_payload_absent`), while another volume was in use: with none in
use, the disks are the news, not the files. The second is a full pass over a
disk list whose MaSt read began after the first pass ended: a pass for the
retries does not look at that volume again, and while diskd scans a disk that
has just arrived MaSt does not answer, so the last list lacks it. Until there is
such a list no recheck is due. A pass less than 30 s after the first, for a
settings change or a disk event, confirms nothing. While such a volume is listed
but not mounted, read-only, or gives an error when the files are looked up, they
may still be on it, so Samba stays off without that verdict, and Checkup says
why. For a volume that does not mount the title does too, after 10 minutes
(`unmounted=`). The pass that rechecks waits for a disk still settling, and a
pass that reaches the verdict by itself (it started before the recheck time and
ended after it) leaves no recheck to run. The start gate and the select deadline
both take the due time from the schedule.

## MaSt schedule

`service/mast_schedule.c` says when the manager next reads MaSt, the disk
table diskd reports through ACPd. While a read runs nothing else is due; its
end decides the next one. A read that worked is followed `INVENTORY_MS`
(10 s) after it started, so a slow read does not push the polls apart; one
that failed is retried 5 s after it ended; one a diskd owner change stopped
is followed as soon as the new owner is ready. A disk event, SIGHUP or a new
owner asks for a read now, and when it arrives during a read, the next one
starts as soon as that read ends, whatever its outcome. A disk change waiting
to be confirmed brings the next read forward to its confirmation time.

## Delivery

`service/delivery.c` says whether the running program has the files its
unit last published: each publish is a version, and a program has the
version it started with or the last one delivered to it. smbd takes new
configuration at a SIGHUP once it answers (one sent while it starts kills
it), several publishes making one reload; rsync rereads its files at each
connection and needs nothing. A new binary restarts either one; a program
that does not run takes every version when it starts. The audit, the title's
verdicts and the start and stop of both programs go through `m->units[]`.

## Stopping processes

The manager stops processes four ways, each for a different kind of process
(the Mac side stops a DHCPv6 release too, by the manager's rule: F25):

| What | Where | How |
| --- | --- | --- |
| Its own children (smbd, rsync, discovery, telemetry, jobs) | `common/process.c` `tc_child_stop` | SIGTERM to the child, then SIGKILL to it and its process group after `TC_CHILD_GRACE_MS` when killing is allowed. A child whose leader exits while its group lives on gets the same: TERM to the group, SIGKILL after the grace. Its loopback diskd is never stopped: stopping the manager leaves diskd and its claims alone. |
| Foreign copies of its roles, Apple's wcifsfs and wcifsnd, and a DHCPv6 release that ACPd waits for and that will never exit (F25) | `service/stopper.c`, from each audit | TERM at every audit, SIGKILL from `TC_STALE_KILL_MS` (10 s) after first seen, logged once. A target is its PID and kernel start time, so a reused PID starts over with TERM. While one runs, its block bit holds back what it would collide with (smbd, rsync, discovery, telemetry). |
| Apple's stock diskd | `service/diskd.c`, the handoff | TERM once, only while it idles in its event loop (F19); never SIGKILL. |
| DHCPv6 clients Apple's rtsol-script left behind (F24) | `service/procfacts.c` `tc_proc_leftover_dhcp6`, from each table read | SIGKILL by PID, each script before its dhclient, unless the manager is stopping. Never to the process group, which is ACPd's. `procfacts.h` says how they are told from the clients in use: by parents and process groups alone, so it takes no command line, no audit and no fork, and works with a full process table. |

What counts as foreign, by the audit's role (`inspect.c`, from the name and
command line):

| Role | Foreign when | SIGKILL | Blocks |
| --- | --- | --- | --- |
| wcifsfs | always (Apple's file server on TCP 445) | yes | smbd, discovery |
| wcifsnd | not our discovery's child | yes | discovery |
| smbd | not in our smbd's process group | yes | smbd |
| rsync daemon | not in our rsync's process group | yes | rsync |
| discovery | not our discovery | yes | discovery |
| telemetry | not our telemetry | yes | telemetry |
| DHCPv6 release (F25) | `/sbin/dhclient -6 -r`, asleep in `select` for `TC_RELEASE_STUCK_SECONDS` (60 s) in one sleep | yes | nothing |

Apple's `mDNSResponder` and `afpserver` are never stopped, and neither are
rsync clients or the `rsync --server` processes sshd starts for a user's
transfer. `tests/native/unit/test_stopper.c` drives the stopper on a
simulated clock; `tests/native/test_manager.py` covers foreign processes
end to end.

## Disk owner handoff

The goal is exactly one `diskd`, started as `/usr/libexec/diskd -i lo0 -d
local.`, that answers `diskd.getVolumeCounts` before the manager claims a
volume. Apple's diskd handles SIGTERM in its event loop: it unregisters its RPC
names, then unmounts its volumes (F17). It defers the signal until a tool it
started through `system()` returns, so a disk check it is running finishes
first. A TERM that arrives before it is back in that loop can leave its
unregisters and an ACPd call waiting on each other for good (F19), so the
manager sends it only once diskd idles there. The manager never sends diskd
SIGKILL and never takes over because a timer expired.

### Observation

Each pass uses the kernel process table the manager already reads; no argv.
`tc_proc_facts` in `service/procfacts.c` is the one pure function that reads
it, for the handoff, the drain's foreign NetBIOS check and the unmounted
clock, with the manager's own state (its discovery, its launch child, the
current owner) as it is when the facts are used; the manager adds the audit's
role, the mounts, its own children and the drain:

- **Owners** are rows named `diskd` whose parent is not a `diskd` row. A child
  diskd forks keeps diskd's name and argv until it execs, so it is a helper,
  never an owner.
- **Disk work** is a row named `fsck*`, `newfs*`, `mount`, `mount_hfs`,
  `umount` or `gpt`, or a `sh` whose parent is a `diskd` row. Because diskd
  defers SIGTERM until `system()` returns, a tool's shell is always the child
  of a live diskd, and an orphaned tool still carries its own name.
- **Disk repair** is narrower: only `fsck_hfs` or `newfs_hfs`. It pauses the
  `unmounted=` clock (a check or a format is no hang; a mount that never
  finishes is), while disk work holds the handoff.
- **Role**: the existing audit classifies each owner from its argv as loopback
  (`-i lo0`) or stock. That is all the handoff takes from the audit, and only
  for a single owner. An owner is identified by PID and kernel start time,
  and an audit row counts only when it has both: that is the same process,
  exec keeps the start time, and diskd never execs again, so a row read
  before its exec never classifies it and a row read after keeps its role for
  life, across later failed audits too. A change of owners starts an audit at
  once; otherwise the audit runs every 10 s outside `ready` and every 30 s in
  it. An owner row with an empty argv fails the audit rather than reading as
  stock.
- **Idle** (a stock owner only): it sleeps in `kevent` (wmesg `kqread` on
  NetBSD 4, `kqueue` on NetBSD 6; diskd has one LWP on both) with `p_slptime`
  of at least 3 (`TC_DISKD_IDLE_SECONDS`), and has no child. The kernel adds
  one each second to every sleeping thread, the first time as soon as the
  next second starts, so 3 means asleep for more than 2 s; any wakeup, a
  rescan or a timer, starts the count again. diskd's disk scans run outside
  that sleep: a tool's shell (wmesg `wait`), the disk, or its own requests
  to ACPd (`netio`). That is its only `kevent` that waits (F19). It counts
  only in a table read this pass: passes come sooner than table reads (a
  child's exit, an audit), so an older table asks the next pass for a fresh
  read, as the audit does, rather than TERM on an idle seen up to a second
  ago.
- **ACPd quiet** (`procfacts.h` `tc_acpd_quiet`): the main ACPd (an ACPd
  whose parent is an ACPd gives that parent) has been quiet for 3 s
  (`TC_ACPD_QUIET_MS`) across the table reads. Each read starts the stretch
  again when ACPd is another process (pid or start time) than the last
  read's, its row is runnable or on the CPU, the read comes more than 3.5 s
  after the last (`TC_ACPD_QUIET_GAP_MS`; reads come 1-2 s apart), its CPU
  time went back, or it grew more than 1 ms per second since the last read
  (`TC_ACPD_QUIET_BUDGET_US`). No ACPd is not quiet. ACPd's main thread
  calls diskd synchronously, and that call and the TERM's unregisters wait
  on each other (F19). Quiet means ACPd is not working on such a call; one it
  waits in without using CPU passes all the same. On a NetBSD 4 LE, an idle ACPd ran in bursts of
  about 10 ms, usually two 6 s apart, every 25-30 s (0.73 ms/s); one local
  `acp -q` cost it 1-1.3 ms and one network syUT read about 2 ms. The
  stretch restarts on every burst and on most ACP reads (a lone local read
  can fit in the allowance of a 2 s gap between reads), and a 3 s window
  still fits between bursts. The manager's own `acp -q` reads count too, so each
  one it makes during `quiesce` puts the TERM 3 s further off. Reads from a
  Mac every second hold it for as long as they last. Right after boot ACPd
  works in bursts every second or two until about uptime 55. A manager
  started at uptime 29 beside a stock diskd held the TERM until ACPd had
  started its wcifsfs, which the drain stops, and sent it at uptime 48
  (`held=16`). NetBSD 6's ACPd was close to idle from uptime 58.
- **acp clients**: processes named `acp`. ACPd forwards a client's MaSt read
  or `diskd.*` call to diskd and holds it in flight until diskd answers, so
  a TERM meanwhile can deadlock the same way (F19). Most are the runtime's
  own `acp -q` reads of ACPd's properties: a pass or two while ACPd answers
  at once, tens of seconds while it is slow (up to 20 s a read).
- **Our launch** is the manager's own child until it execs; the manager
  tracks it, not the audit.
- **Leftover mounts** are HFS volumes mounted from `/dev/dkN` under
  `/Volumes` (`getmntinfo` with `MNT_NOWAIT`, which never touches a sleeping
  disk). They matter only while no diskd runs: a new diskd does not adopt an
  existing mount, and a device whose first mount fails ("Device busy") is not
  retried until the next reboot (F17). That is how a v3.8.3 install lost its
  disk after its stock diskd was killed mid-cleanup.

### Phases and reasons

The manager's title carries `diskd=PHASE:SINCE:REASON`. SINCE is the
monotonic second when the phase or the reason last changed, so a host can tell
how long the current reason has held. Any change restarts it, so reasons that
keep alternating (`busy` and `none` while something else holds the drain)
put off the host's ten-minute verdict; none has been seen to alternate for
long. Each reason claims only this much:

| Reason | Meaning |
| --- | --- |
| `none` | Nothing holds the phase back. |
| `maintenance` | A disk tool, or a shell a diskd started, runs. |
| `residual_mounts` | No diskd runs and an HFS data volume is still mounted. |
| `conflict` | Two or more independent diskd run. |
| `no_answer` | The last two readiness probes in a row got no answer: acp exited with an error (any code, -6727 "not registered" included), ran past its 20 s limit or was killed, or the manager could not start the probe (fork failed, or the previous probe had not exited). The title does not say which; the manager log has a line for each probe. |
| `relaunch_wait` | No diskd runs and the next launch waits out its backoff: the last launch exited before exec, or our diskd exited. |
| `observation` | This pass could not tell: no process table, an unreadable mount list, or one owner whose role no audit has read yet. |
| `busy` | The stock owner is drained and runs no disk tool, but is not idle in its event loop in a table read this pass, an acp client runs, or ACPd has not been quiet long enough, so its TERM waits (F19). One reason for all three: the host's ten-minute verdict is timed from the reason's start, which a switch between two reasons would keep moving. |

Every pass, in this order: without a process table nothing changes (reason
`observation`); a current owner that is gone is retired (below), since an
exit needs no argv; without the owner's role nothing new starts (reason
`observation`); two or more owners are a conflict (below); then:

| Phase | Entered on | What happens, and the next phase |
| --- | --- | --- |
| `inspect` | manager start, owner exit, failed launch | Our launch child not exec'd yet: wait. One loopback owner: `starting`. One stock owner: `quiesce`. No owner: disk work → `maintenance`; a leftover mount → `residual_mounts`; inside the backoff → `relaunch_wait`; else launch, `launching`. |
| `quiesce` | one stock owner | On entry, once (action `ENTER_QUIESCE`, again after a retire brings in a new stock owner): stops the manager's smbd, rsync, staging and storage work, so the stock owner can unmount on TERM; none of them starts again outside `ready`. Discovery, which logs to the payload disk while smbd serves, restarts with its log in RAM, and the old one must have exited. Also waits until the audit no longer finds a foreign smbd, rsync daemon, discovery or `wcifsfs` (or a foreign `wcifsnd`), which it stops on its own (TERM, then KILL after 10 s): a TERM before then would unmount under them, or leave their busy volumes mounted with no diskd. A `wcifsfs` or `wcifsnd` that ACPd starts after the last audit is caught in the pass's own process table, since its audit runs in the background. Once drained with no disk work (reason `maintenance` while it lasts), the owner idle, no acp client running and ACPd quiet (reason `busy` until then, however long, F19): TERM the owner once, then `stopping`. Apple's `afpserver` and an rsync sshd started for a user's transfer are never stopped, so they are not waited for. |
| `stopping` | TERM sent | Owner gone: `inspect`. TERM is never resent or escalated; reason `maintenance` while a disk tool runs, since diskd handles TERM only after it returns. |
| `launching` | fork | The child's PID shows up as `diskd`: `starting`. The child exits before exec: back off (reason `relaunch_wait`), then `inspect`. |
| `starting` | one loopback owner | One `getVolumeCounts` probe at a time, 20 s each. acp exiting 0 is the answer, whatever status the reply carries: diskd dispatches RPCs only after its initial disk scan (F18), so the dispatch is what readiness means. Answer: `ready`. Anything else counts as no answer and the next probe follows 5 s later; two in a row set `no_answer`. A disk tool running sets `maintenance` instead. |
| `ready` | probe answered | Storage passes, claims, staging and service starts are allowed. The owner exits: `inspect`. |

When our loopback diskd exits (in `starting` or `ready`), the next launch
waits 5, 15, then 60 s, as after a launch that never exec'd, so a diskd that
keeps dying is not relaunched every pass. An answer resets the count: one that
answers and then dies waits 5 s each time, even after weeks in `ready`. When
the manager reaps its own exec'd diskd it retires it at once, without waiting
for the next sample. A stock owner exiting after its TERM is the handoff
itself: the launch follows at once.

Two or more owners in any phase set reason `conflict`. Nothing is sent TERM,
launched or probed while it lasts. `ready` goes back to `starting` at once, so
no MaSt read, storage pass, claim, staging or service start happens while two
diskd run; running smbd, rsync and discovery keep running, but one that exits
is not started again until the conflict is over. No probe answer from before
or during it counts. Once one owner is left: if it is the current owner, a
stock owner carries on, and a loopback owner is probed at once and must
answer again, since the other diskd's exit may have deleted its RPC names
(F16). Otherwise the owner-exit rule applies.

Each owner has a generation. Losing the owner retires it: a probe reply from
an older generation is ignored, the storage state is invalidated (which
supersedes a storage or staging run in flight), an inventory read in flight
is stopped, and the next owner's first storage pass starts from no previous
snapshot, so every volume is claimed again, because Apple keeps `useVolume`
counts inside the diskd process. A running smbd and rsync are left alone
outside `quiesce`; that full pass decides whether their configuration
changes. The `unmounted=` episode (a disk diskd accepted but never mounted)
counts only while the handoff is `ready`, the only phase that claims, and
only on the current owner's own storage results: leaving `ready` ends the
episode, so a retired owner's verdict never stands for its replacement, which
starts its own only once its own full storage pass has failed too.

When the loopback owner itself dies, its volumes stay mounted, so `inspect`
waits on `residual_mounts` and launches nothing: a new diskd would not list
those volumes, the next storage pass would find no payload and stop smbd. The
running smbd keeps serving from the existing mounts instead, nothing new is
claimed until a restart, and the host reports `diskd_restart_needed` after ten
minutes. Before v3.8.5 the manager restarted diskd at once.

### Launch and manager restart

The manager launches `/usr/libexec/diskd`, boot.sh's hard link to the
multi-call `/sbin/ACPd`. When boot.sh could not create that link it also left
Apple's `/sbin/diskd` in place (`tc_guard`), so the manager launches that. The
boot guard ignores every start through `/sbin/diskd`.

The launch child closes the manager's singleton lock like every child. A
manager that died between that fork and the exec and was replaced within that
instant would launch a second diskd, which reads as `conflict`. Nothing
restarts the manager that fast: deploy reboots, and rc.local is run by hand.
This is the cheaper option; keeping the lock in the child until its exec
closes the gap if that changes. Until the exec the child carries the
manager's title, so for that instant Checkup's listing shows two managers and
reads it as "cannot tell".

On stop the manager leaves diskd running and its volume claims in place. It
waits only for its own children, as before the handoff. Deploy and uninstall
reboot, which clears Apple's counts.

### Claims

Claims work as they did before the handoff: `diskd.useVolume` on each attempt,
then a poll for the mount. Apple counts claims without recording who made
them, and each manager restart without a reboot adds one more. A surplus claim
only keeps a volume mounted until the next reboot; Disk Repair unmounts with
`umount -f`, not by releasing claims. This is the cheaper option: a ledger of
acknowledged claims with a release on stop would avoid the surplus, but it can
leave a mounted volume unshared after an uncertain reply, and a release
unmounts the disks on every restart without a reboot.

### Host reading

- Deploy and Activate wait for the listeners, as before, and for a manager
  behind them: a finished listing that shows no manager is its own failure
  (the runtime is not running), however Samba's listeners answer, and
  Activate starts the runtime for it. A listing that cannot tell leaves the
  listeners to decide.
- The wait does not read the handoff: Samba and rsync start only once it is
  `ready`, so their listeners already say it was. A wait that fails reads the
  manager's title once more, and a handoff that is not `ready` then is the
  error.
- A title without a readable `diskd=` word (a manager before v3.8.5, or a
  word this release cannot read) says nothing about the handoff.
- A process stuck on disk I/O gets the existing disk-not-responding verdict in
  any phase; disk work only explains a wait while nothing is stalled.
- Otherwise Apple's own diskd (not the `-i lo0` one; one whose argv cannot
  be read counts when ACPd is its parent) asleep on `netio` for 30 s or more
  is `diskd_stuck`: F19's wedge, which only a restart ends. ps's sleep time
  restarts at every wake-up, so the listing alone proves it, with or without
  a manager. A deploy that stops the manager leaves the wedged diskd behind,
  and MaSt then lists no disk. The failed wait and the ACPd checks (every
  command's preflight and Checkup, in place of the `network_silent` it
  causes) read it from their listing, and its fix is to unplug the device,
  then Activate. Deploy, Activate (when it would start the runtime), Wipe
  Disk, the flash writes and enabling SSH refuse on it before they change
  anything, and so do Uninstall and Disk Repair when they restart the
  device. Checkup stops at it while no smbd runs.
  Every wedge on record was on NetBSD 4, with diskd on `netio`; the check
  names only that wait channel.
- Otherwise a phase other than `ready` is `diskd_handoff_pending`, whose
  message names no single cause. `conflict`, `no_answer`,
  `residual_mounts`, `busy` (Apple's diskd never idle, so never asked to
  stop), or `stopping` with reason `none` (Apple's diskd ignoring its TERM
  with no disk tool running), held for ten minutes by SINCE, is
  `diskd_restart_needed`. A phase or reason the host does not know stays
  pending.
- Checkup reports the handoff after its startup wait, unless a disk that
  stopped responding, or a broken ACPd, already explains it. Unplugging, the
  ACPd fix, restarts Apple's diskd too, and a diskd wedged by F19 also
  silences ACPd's network listener.
- The manager's title carries `held=N` after the `diskd=` word once `busy`
  has held a stock owner's TERM back for a second or more: the seconds of
  the spells that ended. Every Deploy and Activate wait, successful or not,
  sends it as `acpd_after_start.diskd_held_sec` (0 without the word, left
  out for a manager without `diskd=`); failures carry the whole log anyway.
  The TERM line says how much of a hold was ACPd's: diskd's row gives how
  long diskd had been asleep in its event loop, and `acpd_quiet=` how long
  ACPd had been quiet.
- The same waits send the running manager's TERM line and acpd reads
  ("Watching the TERM") as `acpd_after_start.diskd_term` and `acpd_reads`.
  `runtime.log` keeps earlier managers' lines until a restart, so a TERM line
  counts only when its `uptime=` is not before the manager's `started=`, and
  reads only after a TERM that counts. Checkup records them too while the
  handoff is not `ready`. A wait that fails with the handoff pending also
  records the rows of diskd, ACPd, its children, wcifsfs, wcifsnd and acp,
  ACPd's problems, and whether ACPd's own TCP listener answers.

### Limits of the idle gate

The gate keeps the manager's TERM out of the windows it can see. Two remain
that only killing diskd could close, and the manager never sends SIGKILL:

- A network ACP client, such as AirPort Utility reading MaSt over TCP 5009,
  has its call forwarded to diskd by ACPd with no process on the device to
  show for it.
- A call forwarded after the TERM, before diskd's cleanup reaches that name
  (about a dozen local round trips), deadlocks the same way.

A stock diskd that never idles holds the handoff in `busy` with Samba already
stopped by `quiesce`, until the host's ten-minute `diskd_restart_needed`
says to restart. On a NetBSD 4 without the boot hook, Activate after that
restart hands over from a fresh stock diskd again. Field process listings
show idle stock diskd asleep in `kevent` for many seconds between wakeups.

### Watching the TERM

The gate cannot see a code 14 already queued for ACPd's main thread while
ACPd uses no CPU on it (F19), so the manager records what it can around the
TERM. None of this
changes when the TERM goes out or holds the handoff.

- **TERM line**, as the TERM is sent: `manager: diskd: TERM diskd=ROW
  acpd=ROW acpd_children=LIST acp=N acpd_quiet=MS disk_work_ago=MS
  netbios_ago=MS uptime=S` (`procfacts.h` `tc_proc_handoff_line`;
  `acpd_quiet` is how long ACPd has been quiet, -1 with no ACPd). A ROW is
  PID:STAT:WMESG:SLEPT:CPU_MS. ACPd's row is one thread under NetBSD 4's
  scheduler activations, and a healthy ACPd shows `netio` and keeps an
  unreaped `wcifsfs` for minutes, so neither is a wedge alone.
  `netbios_ago` is the last sample that showed a foreign wcifsfs or wcifsnd.
- **acpd reads**: a job reads the admin password, then up to eight syUT
  reads of ACPd's 5009, each after the last one answered, on ::1 then
  127.0.0.1 (ACPd's one listener is `*:5009` over IPv6, which serves both).
  `manager: diskd: acpd reads ms=A,B,...` with, at the first unanswered one,
  `timeout=K`, `refused=K`, `reset=K`, `stopped=K` or `error=K:ERRNO`
  (`service/acpd_reads.h`). Each accept follows at most one queued code, so a
  read slower than a lone one waited behind a code, and a code 14 diskd
  never answers leaves the read unanswered. Each read is one more accept
  between ACPd's codes, so the reads touch what they measure, a little.
- **Watch** (`diskd.h` `tc_diskd_watch`): while the stock owner has not
  exited since its TERM (`stopping`), or its TERM waits on it (`quiesce`,
  reason `busy`, which is how a manager started after a deadlock finds it),
  the same rows every 30 s for 5 minutes, then every 10 minutes, as
  `stopping for N s:` or `busy for N s:`. A line is logged only from a table
  read that pass. After a minute, one heartbeat `diskd:PHASE:REASON`, the
  reason as it was then. A reason change inside `stopping`, or one pass that
  could not tell (`observation`), keeps the episode; any other change ends it.

### Tests

`tests/native/unit/test_diskd.c` drives every row of the phase table,
`conflict` in each phase, generation retirement, the launch backoff and the
probe outcomes, the `quiesce` entry action, a table from an earlier pass,
`held` and the title word, and the watch's episodes, cadence and report.
`tests/native/unit/test_procfacts.c` drives `tc_proc_facts`: owners and
their helpers, disk work and repair, acp clients, our launch child before
and after exec, foreign NetBIOS, and the idle rule; the TERM line's rows;
the main-ACPd pick; and every rule of the ACPd quiet tracker.
`test_diskd.c` also holds the TERM for an ACPd that is not quiet.
`tests/native/test_manager.py` covers the boot takeover (stock TERM, wait,
launch), the stock TERM waiting for an idle owner, no acp client and a
quiet ACPd (one runnable, and none at all), adopting a loopback owner, disk work and a
leftover mount holding launch, a foreign smbd, discovery or `wcifsfs`, and
our own disk-logging discovery, holding the stock TERM until it is gone, a
retired owner's `unmounted=` verdict going with it and its claims starting
none for the next, a `wcifsfs` started after the last audit, a forked helper, a crashed launch, a diskd
that keeps dying, a probe that goes unanswered (each way) or answers with a
handler error, a conflict that stops claims and clears, audits that classify
only owners they saw, loopback owner exit while smbd serves, and stop leaving
diskd and its claims alone. `tests/test_diskd_handoff.py` covers title
parsing, the runtime wait with and without a manager, the error after a
failed wait, stall precedence and the reason timer.

## Telemetry protocol

State machines in the telemetry process, each documented beside its code:

- heartbeat planning and which acp facts a heartbeat keeps: the top of `planner.h`
- one attempt, from planned to finished: `heartbeat_finished`, `main.c`
- the report the manager handed over: `struct tc_report_slot`, `main.c`
- the manager's side of the hand-off: `pump_reports`, `service/manager.c`
- the pending heartbeat id: `struct tc_heartbeat_ident`, `telemetry.h`
- health events and peaks: `health.h`
- probe phases: `probe_track`, `health.c`
- nameserver verdicts: `judge()`, `dns.c`
- reading an HTTP answer: the table above `exchange()`, `http.c`

Schema 2 reports `debug_logging` (Samba or mDNS) and `advertise_afp`, using
null for unreadable settings. It omits `nbns_enabled`: native NBNS is always on,
and the server treats that field as optional. `plan_error` contains a
short critical-facts failure reason and is omitted on success.

Agent version 4 and later name the router by its serial (ACP `sySN`) or, when ACP never
gave one, `mac-` and the device's hardware address; every heartbeat also carries
`mac`, which joins the two. There is no hashed ID. The address is ACP's `waMA`,
which every collection reads anyway. Early in boot it holds a placeholder that
every unit of a model shares (`00:01:02:03:04:05` on NetBSD 6, `00:0a:aa:bb:cc:dd`
on NetBSD 4), which counts as no answer. The daemon holds its boot heartbeat a
minute from its start, so the collection that heartbeat makes, its first, usually
finds a usable `waMA` (and its first POST finds the network up). The last usable
answer is kept. Until there is one, a heartbeat sends the interface table's address
of the moment if it is not a placeholder (the lowest-index interface with one),
which names a router whose ACP never answered this process (ACPd hung, or no
process to fork), else `"mac":null`. With no serial either there is no router ID:
the heartbeat fails `acp_unavailable`, and the planner's retries collect again.

A heartbeat never needs to fork while the device is in trouble: HTTP/1.0 and DNS
are native (`http.c`, `dns.c`; libc `getaddrinfo` would add about 250 KB), the
response head lands in a static buffer, and identity and network plan come from one
acp collection (`heartbeat_facts.c`): `sySN`, `syAP`, `syAM`, then the plan's ten
keys (`syNm` among them), one child at a time under the 30 s budget, stopping at
the first timeout, the first child that cannot start (a full process table stays
full) or the first that starts but cannot run `acp` (exit 126 or 127: no
descriptor for `/dev/null`, no `acp`), which the next would meet too; `acp`
killed by a signal fails only its own key. A process table read within 2 of
`kern.maxproc` forks no acp child at all (`tc_health_room_for_child`, the probes'
rule) and counts `acp_skipped`: the facts kept serve whatever their age; with
none, the interface table's address names the router and the plan is built from
the interface table and the flash config alone (`plan_error` `acp-skipped`, no
`plan_age_sec`). The skip is no failure of the attempt, whose outcome is the
POST's own. A table that cannot be read stops nothing. A key stopped because the budget ran out is `BUDGET`, not a timeout, and is
counted in `acp_budget_exhausted`. Values once read are kept for the process's life, and an
empty answer never replaces one: `acp` prints nothing and exits 0 for any failed get, so
an ACPd that cannot answer reads as every key empty (a collection that loses the serial
this process read before is not complete, so a retry reads acp again; a unit that never
gave a serial keeps its facts). The plan is
built from the last validated one (`device_plan_history_update`, shared with
discovery's plan loop), so a collection that loses keys reports the roles it kept,
with `plan_error` and `plan_stale_sec`. A heartbeat that collects nothing resends
the last plan with `plan_age_sec`; that includes a retry after a failed POST, so a
boot heartbeat delivered on its second try carries one of about a minute. A value never read goes out empty: the router
is named by its serial or hardware address, so a missing model or name does not
change which router a heartbeat is from.

The POST tries the server's addresses in order, IPv6 first. An attempt that ends
before the response headers (connect error or timeout, a reset, a close or a stall)
moves to the next address and sends the request again, so a broken IPv6 path falls
back to IPv4; every address but the last gets 25 s of the 70 s request limit. A
close before any byte of an answer is a network failure (a middlebox can accept and
hang up), and a connect or send that fails for want of buffers or memory is a local
one, which gets the local retry rules. A
complete head, a non-2xx one included, is never retried elsewhere. The server stores
a heartbeat before it answers, so a 2xx head is delivery and the body is never read:
a long, cut-short or stalled body cannot make a stored heartbeat look undelivered. A
heartbeat keeps one id from its first attempt until it is delivered,
retries by the planner included, and the server keeps one row per id: a later
attempt (higher `uptime_sec`) replaces a row whose answer never reached the device,
so what the device noted between the attempts is not lost. A new reason or router ID
starts a new id, and any delivered heartbeat ends the pending one (a delivered
manager report restarts the schedule, so the heartbeat it outranked is not
retried). A manager report's id is made from its token instead, so every daemon
that sends one report sends one id, under a new reason too: a buffer-stall report
handed to a new daemon after the last one exited carries the episodes that ended
meanwhile. The resolver asks
each `resolv.conf` nameserver for A and AAAA (127.0.0.1 only when the file does not
exist or names no usable server; a link-local one needs its scope, `%bridge0` or
`%3`, mapped through the interface table), on NetBSD libc's schedule: two rounds over the
list, in which the first server gets 5 s and then 10 s and every later one that time
divided by the number of servers (at least 1 s), the second round resending under the
same ids, on the socket each server was first asked on (so a late reply to the first
still counts), only what a server left unanswered. Each server is asked for A and AAAA
at once, where libc's `getaddrinfo` asks for AAAA and then A, each through the whole
schedule. A SERVFAIL, REFUSED or truncated reply counts as that type answered
with nothing, so once the other type is answered too it moves on without waiting
out the server, and a server that answered both is not asked again. An answer
whose A reply failed or was lost is held while the other nameservers and the A
resend get their turn, as libc takes its separate A query on, and a better answer
from them wins. A later nameserver that says the name has no address does not throw
it away: libc's `res_queryN` sends A and AAAA apart and returns the records any query
brought. It goes as AAAA records beside an NXDOMAIN for A do (below). One function (`judge()` in `dns.c`, with its table)
gives each nameserver's answers a verdict. NXDOMAIN for A, or nothing to both types
(clean empty replies, or NXDOMAIN for AAAA beside a clean empty A reply), is final
unless another nameserver already gave half an answer: the lookup fails without
asking another nameserver or falling back, as libc's does, but the kept answer for the name stays for a later
lookup that no nameserver answers. AAAA records beside an NXDOMAIN for A are used
at once (not kept), as libc uses them; the AAAA reply is waited for within the
server's time, and if it does not come the lookup fails unless another nameserver
already gave half an answer (libc would ask the next nameserver for AAAA; a server
that answers A and loses AAAA is broken). NXDOMAIN
for AAAA alone is AAAA answered with nothing. An answer whose A reply came back clean is
cached for the shortest TTL among its addresses and CNAMEs (60 s to a day) and kept
7 days as a fallback for a DNS outage (no usable answer from any nameserver). An
answer with addresses but no clean A reply is used but not kept, and the IPv4
addresses from the last clean answer, while it is under 7 days old, follow its own:
a device whose IPv6 does not reach the server can still get there over IPv4.

The daemon keeps every decision in one `struct telemetry_daemon` (`main.c`):

- `planner.c`: one machine for the boot heartbeat (held 60 s from the daemon's
  start; `--once` never waits), the report the manager handed over, the
  scheduled one every 12 hours, and the extra `resource_high` one health requests (spaced 1, 2, 4, 8,
  then 12 hours, back to 1 after a quiet day), in that order when several are
  wanted; each daemon start sends its boot heartbeat before any report. Failures back off by kind: a local
  failure (no process, descriptor or memory) retries every minute ten times, then
  every five minutes; network, server and missing identity double from a minute, up to
  six hours. What waits caps that wait when the next attempt is planned, counted
  from the failure: while health requests a heartbeat, at most the extra spacing;
  while a report is held, at most 10 minutes. A request or report that comes
  during a long back-off so shortens it at once. A report keeps facts as
  resource_high does.
  A boot or scheduled retry after a network or server failure sends the facts
  it has, without forking acp, while they come from a complete collection
  under an hour old; an extra one keeps any facts under 12 hours old, counted
  from the last collection, so a chronic health event still reads acp twice a
  day; a local failure keeps whatever it has; a missing identity always reads
  again. Any delivered heartbeat restarts the 12-hour schedule.
  The top of `planner.h` has the transition table and the facts table.
- `health.c`, `health_read.c`, `health_json.c`: readers take a sample every 15 s
  (`sysctl` only: process table, files, memory, the kernel message buffer)
  and probe rounds of loopback sshd and smbd (sshd and smbd over IPv4, then
  smbd over IPv6, one probe per service at a time): the first when the boot
  hold ends, so the boot heartbeat carries it, then every 90 minutes. A round
  is skipped (and retried in 5 minutes, which forks nothing) unless the last
  sample read the table and it is more than 2 below `kern.maxproc`, where a
  probe's own child could refuse a client; the IPv6 probe asks the same of
  the table read again after the IPv4 pair, whose children may not have
  exited yet. sshd logs every probe (ACPd runs it with `-e` and writes its
  stderr to `/var/log/ACPd.log` on the RAM disk; AirPort Utility's log, `acp
  -q logm`, does not show it), so sshd is probed over IPv4 only, which shows
  a wedged sshd as well as both families would. sshd gets one
  short line that is not an SSH identification, so it
  logs the probe by name and closes before forking a pre-auth child; both
  servers then get a clean shutdown. A probe ends `ok`, `closed` (accepted, then
  hung up before answering), `silent`, `refused`, `timeout` (no connect within
  2 s: nothing accepts), `down` (another connect error, which is this kernel's own,
  such as no route to `::1`; sent with its `errno`) or `absent`; a connect,
  send or receive that fails for want of buffers or descriptors is skipped and
  counted as a socket failure, and no `::1` on the kernel skips the probe. A refusal is
  `refused` only from a target that answered before, and for smbd only while its
  listener runs (the manager stops smbd on purpose and reports why); otherwise
  `absent`. An sshd that answered and then died is refused, so it triggers. `closed` and `silent` always count as
  failures (the port accepted); `refused` and `timeout` count only from a target
  that answered before, so one that never did cannot fail every round; `down`
  never counts, since no server causes it and real clients never use loopback.
  Each target has a phase (`probe_track` in `health.c`): a counted failure below
  the trigger makes it `confirming` and brings the next round 5 minutes later;
  reaching the trigger reports it once (`reported`) and goes back to 90
  minutes; `ok` or `absent` ends the episode. A skipped probe, a whole round
  skipped near a full table, or an uncounted failure ends a confirmation and
  clears its count, so a failure from long ago never joins a later one. A
  lasting failure costs one or two extra rounds, not one every 5 minutes; a
  round skipped near a full table is retried after 5 minutes, or after 90 when
  a target's latest result was a counted failure, so a table that stays near
  full costs at most one extra round per 90 minutes. A
  target's result expires after 12 hours without a probe of it (rounds
  skipped near a full table): every sample checks, and the target then goes
  out as `none` with its episode over, so no heartbeat carries a result
  older than the heartbeat before it. A
  service already refusing or not accepting when telemetry starts is never
  counted; issue 429's wedge accepts and closes, which counts. The kernel message scan keeps the
  previous read and treats what follows the largest overlap with its end as
  new. A count is close, not exact: new copies of a line that floods the whole
  buffer can hide, and a ring that moved more than its size less 128 bytes
  between reads is read as all new, so a sighting in what is left of the old
  text counts twice, as one does in a read the kernel tore (a message printed
  just as the buffer is copied: neither kernel locks the copy). Pure detectors (`threshold`, `probe_track`,
  `kmsg_scan`) note events in a ledger, documented at each. Requesting events
  (`procs`, `files`, `kmsg` for a full process or file table, `probe`) ask for an
  extra heartbeat once armed (after the boot heartbeat, or 15 minutes of uptime;
  before that they go out only as `news`, with the boot heartbeat); the rest (`kmsg_warning`, `ram`, `fork`, `socket`, `acp_timeout`,
  `acp_empty`)
  ride along as `news`. An mbuf or cluster pool at its limit is a
  `kmsg_warning` (`pool_limit`): neither kernel counts mbuf drops
  (`kern.mbuf.stats` `m_drops` stays 0), and `m_drain` also counts the
  pagedaemon's reclaims. The JSON writer returns the events it
  wrote; only a delivered heartbeat clears them.

Each heartbeat carries `delivery` (failed attempts since the last delivered one,
by kind, and when the first failed) and `health`: `procs`, `procs_peak` and
`procs_first_high` snapshots (counts, the largest groups by name and depth, wait
channels, largest resident sizes, most descriptors, smbd's children), files, memory,
`kmsg` (per pattern: first and last new sighting, count, `at_start`),
`probes` (per target: the last result, `none` if no probe of it ran yet; the
streak of counted failures; counts per result; `errno` beside a `down` result; `first_fail_at` and
`last_fail_at`, the first and latest counted failure of the current or last
episode; `probed_at`, its latest real probe), `probe_rounds_skipped`, fork failures (one
per acp collection) and socket failures, `acp_timeouts`,
`acp_budget_exhausted`, `acp_empty` (collections where every identity key
answered with nothing: an ACPd that cannot answer), `acp_skipped` (collections
not run because the process table was near full), `triggers` and `news`. Times are monotonic seconds since
boot, the clock of `uptime_sec`, so they compare across telemetry restarts. A health object that does not
fit goes as null and its events wait. `procs_peak`, `procs_first_high`, the files
`peak` and `mem.min_free` cover the time since the last delivered heartbeat, which
reported the ones before.

The manager's own heartbeats (stuck processes, buffer stalls, a disk that
will not mount, a payload or rsync verdict, a slow copy, a lock-directory
reset, diskd) go through the daemon. Its stdin is a socketpair (lifetime as
for every role, and a channel, `common/linechan.h`): the manager writes
`report <token> <reason>`, one report at a time, and the daemon answers
`delivered <token>` once the report's POST is delivered. The daemon sends the
report as a heartbeat of its own, under the manager's reason and an id made
from the token, so every daemon that sends one report sends one id and the
server keeps one row. It keeps the report through failed tries, on its
planner's back-off. A daemon that exits while an acp child still holds its
process group is started again once the manager has killed that group
(TERM, then SIGKILL after `TC_CHILD_GRACE_MS`), and the manager keeps its
reports until then. Neither side selects on the socket: the manager reads it
first in each pass, before it reaps the daemon, so an answer written before an
exit is read; the daemon reads it at the start of each pass and while an acp
collection waits, and keeps what it reads. A daemon that crashes with the
report unanswered leaves it to the manager, which hands it to the next daemon
under the same token; an answer lost between the manager's read and the reap,
or to a stop, costs one more POST under that id. Telemetry turned off drops
the report and its token, and a manager that stops keeps nothing (its reports
live only in the manager). A daemon whose channel closes (the manager died)
exits at the start of its next pass. An acp collection that sees the close
first stops as on TERM, and its heartbeat is not sent, since keys cut short
would read as an ACP that fails; a POST already under way finishes, and a
report it delivers goes unanswered. A report's row carries the daemon's health
and delivery record, and its delivery resets them, so the server reads both
from every row, not only scheduled ones. The manager hands nothing while the
buffer cache is stalled. A second report, or a line that is no report, is a
bug: the daemon logs it once and ignores it. Its acp children get `/dev/null`
on stdin, not the channel.

`--once [reason]` performs one cycle; `--print-payload [reason]` only prints.
Both take one sample and one probe round first. `--once` shares nothing with a
running daemon, so it can run beside one. Opt-out is read again just before the
POST, so turning telemetry off while an attempt collects sends nothing (the
daemon then exits).

The POST to `/v1/router-heartbeats` uses schema version 2 and preserves the
original device fields. It adds `target_lane` (`6`, `4le`, `4be`), which tells the
server a native agent sent it. A 2xx head ends the heartbeat; the body is never
read, so a reply from an older server that asks for a debug job is delivery like
any other.

Agent version 4 and older (v3.9.0 and before) ran a signed debug executable
when the server asked; version 5 removed that, along with its Ed25519 key and
the `/mnt/Memory` workspace lock. `telemetry --cleanup` stays as a no-op that
exits 0, for the uninstall of older apps, which runs it. No debug job has
been sent for a long time, so nothing waits for one or removes its files.
Every stop ends the standalone `telemetry` and `heartbeat` daemons from
before v3 with the other processes it stops by name, in one SSH command.

## Builds and checks

Run `./build/service.sh`, `./build/serviceoldle.sh`, and
`./build/serviceoldbe.sh` in the existing NetBSD VM as root, or use
`make -C build service-all`. These commands build only the unified service and
never download or rebuild a toolchain.

After copying stripped outputs back, wait five seconds and refresh the artifact
manifest hashes. All three service artifacts must be static ARM ELF executables
with the correct byte order and NetBSD note.

From the repository root:

```sh
./build/native/host-check.sh
.venv/bin/pytest
.venv/bin/pytest -n 4 --dist loadfile
TC_NATIVE_SANITIZERS=1 UBSAN_OPTIONS=halt_on_error=1 .venv/bin/pytest tests/native tests/test_deploy_modules.py
make coverage-native
```

The native suite includes checked-in packet and interface regression cases,
pure parser and planner tests, and a local HTTP server and DNS server. Test-only
builds use local endpoints; production endpoints are not used by integration
tests. Test children have deadlines and isolated workspaces. Coverage uses LLVM tools and retains its HTML
report under the temporary output directory printed at completion.

## Firmware facts

Measured on the devices. The runtime's design rests on them; code comments
cite them by number. ([DETAIL.md](../../DETAIL.md) has the user-facing side.)

### mDNSResponder, diskd and the network stack

| # | Fact |
| --- | --- |
| F1 | Both lanes ship `mDNSResponder-397.32` inside one crunched static binary (`/sbin/mDNSResponder`, `diskd`, `printd`, `afpserver`, `wcifsfs`, … are hard links). The IPC is the standard `dns_sd` Unix-socket protocol, `VERSION 1`, at `/var/run/mDNSResponder` (created only while the daemon runs). |
| F2 | Apple's client stub from tag `mDNSResponder-379.38.1` (`dnssd/`) compiles unchanged with `-D_DNS_SD_LIBDISPATCH=0` on all three lanes (gcc 4.1.2 on NetBSD 4) and registers/browses against the 397.32 daemon; cost ≈60 KB over a hello-world. |
| F3 | The daemon's interface indexes are the kernel's (`bridge0` = `ifconfig … scopeid`). `interfaceIndex=0` means all interfaces. |
| F4 | Apple's kernel `struct if_msghdr` is 152 bytes on NetBSD 4 while the SDK's is 144, so libc `getifaddrs()` reads the `AF_LINK` sockaddr from inside `if_data`: names are garbage and `if_nametoindex()` returns 0. Walking `sysctl(NET_RT_IFLIST)` ourselves and locating the `sockaddr_dl` by `sdl_family==AF_LINK && sdl_index==ifm_index` yields correct names and indexes. On NetBSD 6 the messages are `RTM_VERSION 4` (`RTM_IFINFO` 0x14, 24-byte `ifa_msghdr` with the index at offset 16, 8-byte `RT_ROUNDUP`); on NetBSD 4 they are version 3 (`RTM_IFINFO` 0xf, 20-byte header, index at 12, 4-byte roundup). Fixtures: `tests/native/fixtures/iflist/`. |
| F5 | Under the Apple stack `ACPd` registers `_airport._tcp`; `diskd` registers `_smb._tcp`, `_adisk._tcp,_airport` and `_afpovertcp._tcp`; the daemon itself registers `_device-info._tcp` (`model=` from `/etc/mdnsd.conf`); `printd` registers printers. `wcifsfs`, `wcifsnd`, `afpserver` register nothing. |
| F6 | `diskd` registers unconditionally: killing `wcifsfs`/`wcifsnd`/`afpserver` closes the ports but leaves the records. ACPd respawns none of them. |
| F7 | `diskd` is load-bearing: it populates `acp -q MaSt` and serves `acp rpc diskd.useVolume`. |
| F8 | The original firmware experiment launched `/sbin/diskd -i lo0 -d local.` (the manager now uses the verified native link). The loopback process served MaSt and `diskd.useVolume` while its `_smb`/`_adisk`/`_afpovertcp` registrations stayed on loopback. |
| F9 | Registering a name another client already holds auto-renames to "Name (2)" unless `kDNSServiceFlagsNoAutoRename` is passed (then the callback reports `kDNSServiceErr_NameConflict`). A stock `diskd` renames SMB and ADisk together after an SMB-only conflict, leaving `syNm` and the hostname alone. |
| F10 | Apple's host records on the LAN: fe80 plus every IPv4 including 169.254, no GUA. Hostname `AirPort-Time-Capsule.local.` (mixed case); SRV targets of our registrations are that hostname automatically. |
| F11 | Killing the daemon is unrecoverable without a reboot: ACPd never respawns it and a hand-started daemon lacks `_airport`. The runtime must never kill it. |
| F13 | `/etc/mdnsd.conf` (RAM root, regenerated each boot) carries `Hardware TimeCapsule6,116` / `TimeCapsule8,119`, `Software 7.8.1` / `7.9.1`, `PrimaryIPv4Interface bridge0`. |
| F14 | Samba's IPv6 `interfaces=` tokens must use the embedded-scope form `fe80:<index hex>::…/64`; Apple's pf opens 445/139/137/138/548 on the WAN iff `usbF & 0x8` in NAT mode; router mode is `(raNA,raDS)`: `(0,0)` bridge, `(0,1)` DHCP-only, `(1,1)` NAT; the guest bridge owns `gnRo`. |
| F15 | Device shell quirks: NetBSD 4 `sed` has no `\|` alternation; `reboot`, `ifconfig` need full paths in non-login shells; `/etc` edits do not persist; `/mnt/Memory` is the 15 MB RAM staging area; `/mnt/Flash` is ≈1 MB. |
| F16 | ACPd keeps one table of `diskd.*` RPC names. A second diskd's duplicate registration is rejected, but when it exits ACPd deletes the names it tried, which are the first diskd's, in registration order (`getHomeVolumeInfo`, `getVolumeCounts`, `useVolume`, ...). `acp rpc` exits 22 on routing failure. A routed call can exit zero with a nonzero handler status in the reply. Stderr carries -6727 for a missing name. Measured on NetBSD 4 LE. |
| F17 | Diskd processes SIGTERM through its event loop and unregisters RPCs before unmounting volumes. NetBSD 4 LE cleanup is at `0xed950`, volume removal at `0xe98c8`, and mount preparation at `0xe9a20`. A failed initial mount frees the volume record but retains the seen device name, so an unchanged device is not retried on the next scan. Local ARM emulation reproduced this failure path. Persistent filesystem damage on the affected device remains unproven. |
| F18 | The initial scan precedes event-loop RPC dispatch in the saved NetBSD 4 LE, 4 BE and 6 firmware. Scan/dispatch call sites: LE `0xee17c`/`0xee160`, BE `0xcae74`/`0xcae58`, 6 `0x1040e8`/`0x1040cc`. The read-only getVolumeCounts handlers are LE `0xe8e94`, BE `0xc5de0`, 6 `0xfec74`. The inspected binaries' SHA-256 values are LE `16539fccbe32dae85bf4267e12fcc59d4599fbbf11f4e02c1b3ed790d7dbfde3`, BE `a446998662315592b61f8264d21438453e9234a0fa7ad567cd20fdff3abdd5c3`, 6 `7a1e5fae541f8fd112d98f261b18eb3ac3ac1c8be02e3223660d5b1b7cc2e05b`. |
| F19 | A TERM that reaches diskd before it is back in its event loop can deadlock it with ACPd. Its cleanup sends 13 unregisters on its request socket, each a blocking `recv(MSG_WAITALL)` with no timeout (LE `0x4070b0`, `0x4074d4`): eraseDisk, cancelEraseDisk, archiveDisk, cancelArchiveDisk, MaSt, then the nine `diskd.*` RPC names, getVolumeCounts twelfth. ACPd answers an unregister only once no call to that name is in flight, waiting in an unbounded 100 ms loop (`0x261444`; properties `0x261af4`). A forwarded call stays in flight in `recv` on diskd's callback socket, which diskd reads only from its event loop. ACPd's main thread calls `diskd.getVolumeCounts` synchronously after diskd's `acpd.processDiskChanges` (`0x24bdf0`), and the same thread accepts TCP 5009 (`0x410338`). So diskd sleeps in `netio`, `acp -A MaSt` fails, and 5009 accepts but never answers, while local `acp` (one ACPd thread per Unix client) keeps working, until diskd is killed (5009 answers again within seconds) or the device is unplugged. In all three images the main loop's `kevent` is the only one diskd's own code waits in (LE `0xee0d4`, BE `0xcadcc`, NetBSD 6 `0x104060`); its other calls only change events, and the ACP client library's waiting thread is one diskd never starts. Startup scan, per volume: `sh -c /sbin/fsck -q`, a mount, `sh -c /sbin/umount`. On a NetBSD 4 LE, a hand-started stock diskd TERMed during that scan (wmesg `wait`) wedged every time, with r8 = "diskd.getVolumeCounts" in its trapframe; TERMed asleep in `kqread` it exited every time. BE (`0xca64c`, `0x239514`, `0x225250`) and NetBSD 6 (`0x1038b4`, `0x28ff0c`, `0x2790e4`) have the same cleanup order, drain and main-thread call. ACPd's main thread gets its codes (code 14 among them) as bytes in a level-triggered pipe and takes one `kevent` event per wakeup (LE `0x410284`, BE `0x3c5bb0`, NetBSD 6 `0x4d2f88`), so the kernel serves the pipe and the listener in turn: each accepted 5009 connection follows at most one handled code. The idle gate cannot see a code still queued there ("Watching the TERM" under "Disk owner handoff"). In the field, the one wedged TERM whose line was logged found ACPd running (`acpd=190:2:select:0:...`) with none of its wcifsfs, wcifsnd or afpserver started yet, and all eight acpd reads after it answered within 350 ms; every TERM that went well found ACPd asleep in `netio` for 10 s or more. That wedged ACPd never started its file servers. The manager also waits for ACPd to be quiet ("ACPd quiet" under "Observation"). All three images ignore SIGPIPE, set in that event constructor (LE `0x4106e4`, BE `0x3c601c`, NetBSD 6 `0x4d338c`): a client that closes mid-reply ends only its own session thread. |
| F20 | Apple writes the Time Machine marker `.com.apple.timemachine.supported`, and nothing reads it. In the NetBSD 4 LE binary of F18, diskd's mount preparation (F17) creates a hidden `ShareRoot/.com.apple.timemachine.supported` in a `ShareRoot` that already exists on a mounted HFS volume (`0xe9dfc`: `O_WRONLY\|O_CREAT\|O_EXCL`, then file flag `0x8000`, macOS's `UF_HIDDEN`), behind a global flag and with no internal-disk check; the AFP server creates one at a share point (`0xc13e4`). Neither reads it back. diskd creates it with mode 0777, which umask 022 makes 0755; the service's had 0644. Samba 4.25 never names it, macOS 26's `backupd` and dyld shared cache do not contain it, and macOS File Sharing (`SharePointManagementService`) only creates it. The service therefore never writes it. |
| F21 | The same diskd function, behind a per-volume flag (`[r6,#0x10c]`, meaning unknown), creates a missing `ShareRoot` on an HFS volume and renames every root entry except `.SUProxy` and `ShareRoot` into it (`0xe9c08`-`0xe9d5c`). Not yet observed on a device: it would matter to an internal disk shared from its root whose `ShareRoot` was deleted. |
| F22 | Apple's wcifsnd reads its IPv4 addresses once, at startup (the enumeration in `addr_is_nbns_address`), and holds only wildcard sockets: UDP 137, 138, 922 and 923. Its replies leave from the address it started with, even to a query sent to another of its addresses. With that address replaced the way `dhclient-script` replaces a lease that changed, it answered no node status or name query on any address, and kept running, until the address came back; then the same process answered again. SIGHUP refreshes the list but only adds: after an alias was added and removed, the child's answers still listed the alias. A new child answered with the current addresses only. boot.sh's guard logged an ACPd start of wcifsnd at every IPv4 address change (an alias added or removed, the lease moved) and none in the 20 hours before, with an unchanged 24-hour lease. Measured on NetBSD 4 LE with discovery's own child. On NetBSD 6, in the 2 s between such a lease move and discovery replacing its child, the old child answered node status and name queries from the new address, and its name answers listed only the gone one; whether it later stops answering, as on NetBSD 4, was not measured. |
| F23 | Only 5th generation firmware (7.9.1) has `statsd`, another hard link to ACPd's binary. NetBSD 4 firmware 7.8.1 has neither it nor ACP `dSpn`. ACPd starts `/sbin/statsd` once per boot, from a launcher (`0x274fa4`) that its main calls before the event loop, only when the bool ACP property `sttE` is true, and never restarts it. `sttE` is unset on the lab NetBSD 6. statsd builds reports about once an hour (the walks on the reporter's router came 60 to 61 minutes apart) and posts them gzipped to `iphonesubmissions.apple.com`. Its Time Machine report (`0x260804`) calls `diskd.useVolume path=APdata`, walks the whole share and calls `diskd.unuseVolume`, but only while ACP `dSpn` reports `DiskHasSpunDown = 0` (`0x25c8fc`; an unreadable `dSpn` counts as spun down). ACPd's `dSpn` getter (`0x267dec`) returns bit 6 of `/dev/applgpio0`, the disk power switch that the kernel's `GPIO_hdd_powerctl` drives (it prints "GPIO hd power down"). The drive's own ATA idle timer leaves that bit 0, so statsd walks a disk in standby each time. `statsd.inet.reachability` and `statsd.wifi.stats` are ACPd handlers (`0x290194`, `0x2a1f1c`) that only read state, and statsd is their only caller. Nothing in ACPd calls statsd. |
| F24 | Apple loses track of its DHCPv6 clients. rtsold runs `/sbin/rtsol-script` on a router advertisement and waits for it (`0x1a90a0`). When the advertisement has the managed or other-configuration flag, the script runs one dhclient in the foreground and waits too: `-N` (an address) with the managed flag, else `-S` (DNS servers only). When `/etc/dhclient6-request-pd` exists, which ACPd creates (`0x283cd8`) and removes (`0x28343c`), it runs `-P` (a prefix for the LAN) instead, with `-N` as well under the managed flag. dhclient sends until it is answered, and only then forks into the background, in a session and process group of its own (`setsid`), and writes `/var/run/dhclient6.pid` (`0x173914`). `-N` and `-P` clients stay there to renew. An answered `-S` exits at once (`0x17df98`), because the `/etc/dhclient6.conf` ACPd writes does not ask for the information refresh time, and the script deletes its file. The file is ACPd's only way to stop a client. When the WAN link comes up, ACPd (`0x276f78`, which logs `(WAN) link state is Up`) sends rtsold a SIGTERM, which it does not handle, then, if the file exists, runs `dhclient -6 -r` and `-6 -x` (`0x27f844`, each waited for without a timeout), and starts another rtsold (`0x27f960`). So an unanswered client, which has written no file, stays under init with its sh: two more at each link-up. An answered client is lost when a later one overwrites the file. That takes no link-up: rtsold also runs the script again (`0x1a9b60`) when the DNS servers in the advertisement change and when the managed flag first appears, and the script does not stop the older client first. Within one rtsold the request only grows (`0x1a9758`: nothing, `-S`, `-N`; `-P` depends on the file alone), so the client answered last holds all that the older ones do. An orphan answered after the next rtsold's client would break that, if the flags had changed in between; the manager stops orphans within a second or two of seeing them. The IPv4 client never looks like an answered one: ACPd runs it with `-q -d` (`0x2797a0`; NetBSD 4 LE and BE 7.8.1 do too), so it never calls `setsid` and stays in ACPd's group, even after ACPd has quit. Process listings from users' devices agree: every IPv4 client whose command line they show ran that way, and none led its own group, not even one under init. They show unanswered clients left behind by each of the four requests (`-S`, `-N`, `-P`, `-N -P`), up to 18 answered ones on one device, and no `-S` in the background. Devices whose process table filled (90 processes on NetBSD 6, 103 on NetBSD 4) held 27 to 30 of the unanswered pairs, and then neither sshd nor smbd can fork. That a link-up is what leaves the unanswered ones is read from the firmware, not seen happening: on NetBSD 6 and 4 LE the script was run by hand with its own dhclient and no DHCPv6 server, and its parent killed. Addresses are from the NetBSD 6 firmware of F18; NetBSD 4 LE has the same functions. |
| F25 | One cause of an ACPd that stops answering TCP 5009; others exist and are not explained. ACPd's event loop (`0x297c48`; NetBSD 4 LE has the same code) both accepts those connections and returns events to `main`, which handles a WAN link-up itself. If `/var/run/dhclient6.pid` exists, it runs `/sbin/dhclient -6 -r`, then `-6 -x` (`0x27f844`; NetBSD 4 LE `0x25101c`), and waits for each with no timeout (`0x28d014`; `0x25e9d8`). It only checks that the file exists. Both first send SIGTERM to the PID in the file, whatever process has it by then (`0x1794c4`-`0x1794e4` in the NetBSD 6 dhclient), so a file left behind long enough can stop an unrelated process; the manager does not guard against that. Without a lease for the interface, a release starts nothing (`0x17dbd4`; `0x1676f8`) and sleeps in `select` for good, so ACPd accepts no connection. The device's own `acp` uses a Unix socket and other threads and still answers. In bridge mode both kernels report a WAN link-up whenever any Ethernet port comes up (`0x2ab014`; `0x27baa8`), so a wired computer waking is enough. Run by hand on both lab units: with no lease, or only another interface's, the release never exited; with one (fresh, expired or released) and no server answering it exited after 57 to 69 s, its sleeps between sends at most about 35 s; `-6 -x` exited within 1 s; a release wrote its own PID into the file. A release with a lease also waits (`wait`, not `select`) for its script. Seen under ACPd on NetBSD 4 LE, with an empty PID file made by hand during boot: 5009 went silent as the release started, local `acp` kept answering, and after a SIGTERM to the release 86 s later ACPd deleted the file, started rtsold and answered 5009 again within 2 s. The same on NetBSD 6, where the link-up was another device's restart on one of its ports and the SIGTERM came from the Mac. How the file comes to exist without a lease is not established; one reading is that an answered `-S` client's parent exits first, so `rtsol-script` deletes the file before the child writes it. The audit stops a release once it has slept 60 s in `select` (`inspect.c`), so 5009 is back 60 to 95 s after it fell silent. A command on the Mac waits for a release too (`device/dhcp6_release.py`, `settle_release`) and stops a stuck one over SSH by the same rule, for a device whose manager is older than this or stopped by the command itself. Every command that needs ACPd over the network does, a flash backup too, and the flash commands again at each ACP read that goes unanswered (`services/acpd_release.py`, `settled_read`); Checkup only waits. One that outlives the wait is reported as `acpd_release_held`. A release can also begin beside a restart request, which ACPd then has accepted but does not act on: the wait for the restart stops it once, from 60 s after the request (Restart marker, below). It never matches the IPv4 client, `-q -d`. On NetBSD 6, ACPd's wait channel tells the cases apart: `kqueue` in its event loop, `nanoslp` while it waits for a child; devices silent in `parked` have another cause, not known. NetBSD 4's shows `netio` or `kqread` either way. |
| F26 | `diskd` stops idle disks itself, in both firmwares. It polls every 20 s (`diCS`), and once a non-removable disk has had no transfers for ACP `diSD` seconds it sends ATA STANDBY IMMEDIATE (`E0`), or powers some `wd` disks off by ioctl `0x20006463` (7.8.1: loop near `0xee2a0`, sender `0xe9580`; 7.9.1: `0x10473c`, `0xff3bc`). The check does not exclude USB disks, but whether one takes the command was not tested. `diSD` is saved in ACPData.bin and read once, when diskd starts: unset or 0 is rewritten as 180, and `0xFFFFFFFF` skips the check (from the code, not tried). Both lab devices read 180. NetBSD 4 LE (`sd0`, WD20EARS): the disk stopped after 185 s with our ATA timer at 0, 201 s at 240 and 366 s at 300 (why so late is not known), and a 60 s timer had not stopped it after 120 s, so our timer has no proven effect there. NetBSD 6 (`wd0`, ST2000DM001): it stopped after 60 s with the timer at 60, and with 0 ran 210 to 231 s in four runs without diskd stopping it, cause unknown. We leave `diSD` alone: a write makes ACPd rewrite the user's settings file in place. `atactl setidle` (`E3`) and `setstandby` (`E2`) load one drive timer: on the NetBSD 6 disk the last command won, in both orders. |

### Apple ACPd

- **Restart hang.** ACPd can accept an `acRB` reboot request, stop
  mDNSResponder, diskd, printd, afpserver, iCloudd, link_local and rtsold, stop
  answering port 5009, and never restart the kernel. The kernel keeps running
  with the same PIDs; sshd, ACPd's child stopped late in that path, survives,
  so SSH still works. The device stays off the network until unplugged. The
  predictor is a child process also named `ACPd`, asleep in nanosleep (`ps`
  shows `nanoslp`; NetBSD 4 truncates it to `nanoslee`); a healthy device runs
  one ACPd whose parent is init. A NetBSD 4 variant also takes SSH and the
  network down.
- **Restart marker.** Before each restart request it can see over SSH, the
  Mac writes `/mnt/Memory/acp-reboot` (`device/acpd.py`) holding the output of
  `sysctl -n kern.cp_time`: the statistics clock's ticks since boot, five
  counters whose sum grows 100 a second on both families, with no part for
  ACPd and none for the device clock. A real restart empties the RAM disk, so
  any process reads from one SSH command how long ago a restart that has not
  happened yet was asked for (`restart_verdict`). Under 60 s it is a restart
  under way, and commands refuse with `device_restarting`. Past that, ACPd's
  teardown having run (mDNSResponder gone) or a device whose own `acp` gets
  no `syUT` is the hang; a healthy ACPd beside the marker means the request
  never started a restart, and nothing is blamed. The wait for a restart then
  stops a DHCPv6 release that may hold the request (F25), at most once, counts
  its limits and its next look from that moment, and never sends the request
  again: ACPd acts on it or has dropped it. When the device's manager stops
  the release first, the restart runs beside the old marker, so the wait calls
  it a hang only once two looks in a row, 15 s apart, find it. NetBSD 4's
  counters are
  32-bit and wrap after about 248 days of uptime. Versions up to v3.8.2 wrote
  the marker empty; such a marker is aged by the device clock (`ls -lT`
  against `date`), which NTP's step just after boot can make look older. So
  is a marker whose tick count cannot be read now; the debug field
  `restart_marker_clock` says which clock gave the age.
- **Real restart timing.** ACPd writes `ACPData.bin` to flash for about 4 s
  after the request, closes port 5009 at about 4.3 s, then stops its daemons in
  a fixed order (iCloudd, printd, wcifsfs and afpserver, sntpd and snmpd,
  link_local and dhclient, then mDNSResponder and rtsold). The old kernel stops
  about 7.5 s after the request on NetBSD 4 and 4.5 s on NetBSD 6, CPU and disk
  load or not; port 22 closes with it, 2.5-5.6 s after 5009. No `shutdown` or
  `reboot` process ever shows in `ps`, and ACPd, sshd and the runtime run
  until the kernel stops. The new boot answers ACP 54 s (NetBSD 6) to 64 s
  (NetBSD 4) later, and SSH 2-3 s after ACP. NTP steps the clock by weeks just
  after boot, so no restart check may trust the device clock. Some field
  restarts kept the old kernel answering SSH with the marker for 100-300 s
  before a new boot; whether those were slow restarts or hangs a user
  unplugged is unknown.
- **Failed gets.** `acp` prints `### get 'X' failed: <<UNKNOWN FORMAT
  CONVERSION CODE %m>>` to stderr and exits 0 for any failed get, unknown
  properties included. Only a failing `acp -q syUT` (`syUT` always exists)
  blames ACPd.
- **IPC vs network listener.** The device's own `/usr/bin/acp` reaches ACPd
  over a Unix socket (`/var/run/ACPIPC` on NetBSD 6, `/tmp/ACPIPC` on
  NetBSD 4), never TCP 5009, so a local answer says nothing about the listener
  a Mac uses. The listener can stop answering for hours while sharing and the
  local `acp` work. Two causes are known: a DHCPv6 release that ACPd waits for
  (F25) and a diskd deadlocked with it (F19). Other silent devices showed
  neither, and their cause is not established. A full file table looks the same
  from outside (both kernels' `accept()` takes a file before dequeuing a
  connection), but the local `acp` and SSH, which need files too, worked in the
  same minute.
- **ACPd quits.** On NetBSD 4 TC6,116 and TC6,113 units, ACPd has exited when
  file sharing started about 25 s after a restart (the same start also
  worked; cause unknown). Its surviving children (sshd, mDNSResponder, snmpd,
  printd, sntpd, dhclient) reparent to init; diskd, wcifsnd, wcifsfs and
  afpserver go. NetBSD 4 never starts ACPd again. A Samba already serving keeps
  serving, since it is the manager's child. ACPd is among the last rows `ps`
  prints, so only a complete listing can show it gone.
- **Disk stalls look like ACPd.** ACPd waits on diskd, which waits on the disk,
  so a disk that stops answering (processes asleep in `biowait`, `biolock` or
  `genput`, or `diskd`/`mount_hfs`/`fsck_hfs`/`newfs_hfs` stuck on any channel)
  stops MaSt, `syUT` and the TCP listener too. ACPd's reads take up to 45 s,
  long enough for a stalled `mount_hfs` to cross a 120 s threshold between two
  process listings.
- **Kernel memory runs short.** `vmmapva` is a wait for free kernel address
  space. Two TC6,109 units have had processes asleep there for minutes after
  days of uptime: smbd and mDNSResponder on one, diskd on the other. A diskd
  there holds up MaSt and ACPd like a disk stall. No signal ends the wait, and
  the manager waits to reap an smbd there, so a stop of Samba runs out its
  budget. Every preflight therefore refuses any process stuck there
  (`processes.preflight_stalls`), as `kernel_memory_low`; the diskd case
  deployed normally after a restart. Nothing on the device measures kernel
  memory yet, so which map filled is unknown.

### Disks and HFS

- `gpt` exits 0 after `gpt: error: bogus map` and after `no room for the backup
  header` (a legacy MBR partition reaching the last sector), and diskd's erase
  stops only on a failing `gpt create`, `add` or `label`, so Erase Disk then
  formats wedges that exist only in memory. NetBSD 6's `gpt` names the internal
  disk `rwd0c`.
- diskd's erase formats `dk0`-`dk2` by name; wedge names are unique across
  disks, so a USB disk holding those names (from APconfig/APswap/APdata GPT
  labels) gets formatted instead.
- A volume's MaSt `uuid` is not stored on the disk. diskd computes it, as a
  version-5 UUID, from the kernel's name for the partition, its start, the
  creation date of the volume's root folder and the volume's size. On an MBR disk
  the kernel names the partition after the unit (`sd0e`), so a USB disk that
  attaches as another `sdN` comes back with a new UUID, unchanged. Apple's
  layout on an internal disk uses fixed labels, and its UUID stays.
- Apple's HFS stores at most 3,802 bytes in one attribute: Darwin 8's
  inline-only `hfs_setxattr` allows (attributes B-tree node size - 20) / 2 -
  284, rounded down to even, for its 8 KiB nodes, and fails larger values with
  `E2BIG`. It is the only writer of attribute records, AFP included.
- The HFS driver's journal can panic (`jnl: start_tr: active_tr is NULL`,
  recorded in `/mnt/Flash/dmesg.panic`) under bursts of link conversions, and
  replay after that unclean restart can overwrite recently reused blocks. Each
  native symlink conversion therefore ends with `sync()`.
- Once an HFS volume has about 1 to 2 GiB free, each new block takes seconds
  and pegs the CPU in the kernel: a 4 KB append or a file create took 10-23 s on
  a 2 TB NetBSD 4 volume and 18-29 s on a 4 TB NetBSD 6 one, against 0.05 s with
  3 GiB free. The cost grows with the volume, so it looks like a scan of the
  whole allocation bitmap; running out of free space outside HFS's metadata
  zone is a guess. Deleting 131 MB of ordinary files made allocations 0.05 s
  again. To reproduce it, extend a file past its end from a process that keeps
  it open (`(printf x; exec sleep 100000) | dd of=fill bs=1 seek=N`), which
  allocates at once; `rm` it while open, then end the `sleep`, and it is freed
  at once with no zero-fill. With debug logging on, smbd must hold out through
  this as it starts (`TC_ROLE_READY_MS`).
- `fsck_hfs` holds its output until exit on a pipe; on a terminal (`ssh -tt`)
  each `** Checking …` line arrives as the step starts. It has crashed with
  SIGBUS (status 138) repeatably on one volume.
