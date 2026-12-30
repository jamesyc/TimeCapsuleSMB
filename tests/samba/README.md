# Patched Samba regression tests

These tests compile the actual Samba 4.25.4 sources after applying the repository's
ordered patch series. The AIO, durable and stream drivers include the production C files,
following Samba's existing VFS unit-test pattern. They use real bundled talloc,
tevent, worker processes and DB/NDR code. Only I/O failures, process liveness and
waiting are controlled. The existing pthreadpool lifecycle test runs alongside
them. Test executables are temporary and are removed after device validation.

The `Patched Samba regression tests` CI job runs on Linux with pthread
disabled and AddressSanitizer/UndefinedBehaviorSanitizer enabled. To reproduce:

```sh
python3 -m tests.samba.run host --work /tmp/my-new-samba-test-directory --jobs 2 --sanitizers
```

The work directory must not exist. Dependencies are listed in the CI job. Global
Samba allocations are retained at process exit, so leak detection is disabled;
address and undefined-behavior checking remain enabled.

`--tree-cache DIR` keeps the build in `DIR` and, while the Samba pin, the patch
series, the drivers and the toolchain are unchanged, the next run only runs the
drivers; any change rebuilds from a fresh clone. `tests.samba.check` runs the host
step in a local `tc-samba-host` image with this cache and ccache in two Docker
volumes (`tc-samba-host-tree`, about 4 GB, and `tc-samba-host-ccache`): about
45 s when nothing changed and 2.5 minutes after a change, against 3.7 minutes
before. Remove the volumes with `docker volume rm` to reclaim the space.

On the VM, `build/samba4xall.sh` and `tests.samba.vm_build` build the three lanes
at once, each through ccache (`build/env.sh`), so a clean build of all three takes
about 3.5 minutes when the cache is warm. For NetBSD release validation, use the
existing VM/toolchains and the matching test device credentials with the normal
lane wrapper:

```sh
SAMBA4X_CROSS_EXEC_REMOTE_DIR=/Volumes/dk2 \
    SAMBA4X_RUN_REGRESSION_TESTS=1 ./build/samba4x.sh
```

Use `samba4xoldle.sh` or `samba4xoldbe.sh` for the other lanes. The wrapper builds
static tests, executes all cases using `samba4-cross-exec.sh`, and stops before
staging `smbd` if any test fails or is missing. Ordinary offline builds remain
compile-only; run this validation before copying rebuilt release artifacts.
`SAMBA4X_BUILD_REGRESSION_TESTS=1` also compiles and strips the test executables
offline, but does not claim a device-validation pass.

Use the device's actual mounted HFS volume in that path; it is not always `dk2`.
The native-metadata fixture is too large for the appliance's root/RAM scratch
space. The runner refuses other locations, and the cross-exec helper verifies
that `/Volumes/...` is a distinct mounted filesystem before every upload and
removes each temporary executable afterward.

On the NetBSD 4 appliance, run the drivers from RAM with their working
directory on the HFS scratch volume. A disk-backed driver was observed
aborting in talloc before loading its first configuration; the identical
image passed every case from RAM, matching production Samba's placement.
`tests.samba.check`'s driver step does this on both devices: it mounts a
12 MiB RAM disk of its own at `/mnt/TcTests` (tmpfs on NetBSD 6, mfs on
NetBSD 4, as `boot.sh` mounts `/mnt/Locks`), copies one driver at a time
there, and unmounts it afterwards; `/mnt/Memory` has too little room for the
largest drivers (9.7 MB). On NetBSD 4 it also sets `TC_MIGRATE_SCRATCH` to
that RAM disk, because `tc_xattr_migrate_test` makes its off-HFS scratch under
`/tmp`, which there is a nearly full 10 MB RAM disk. Disable core dumps for
manual runs so Apple's default `/tmp/%n.core` does not exhaust that root RAM
disk.

The cases cover talloc isolation through the real AIO fork path, preservation of
worker errors, successful and failed synchronous fallback, worker limits and
share isolation, FIFO saturation, cancellation, worker failure recovery and idle
cleanup. The queue cases (`queue`, `cancel_queued`, `cancel_active`,
`queued_fork_failure`) also run as `NAME+fast_reply`: each helper reply is
already readable when the read starts, so `read_packet_send()` completes it in
its send and posts it ahead of the requests past the queue limit, as happens
at random on a loaded host. They must count the queue's turns the same way.
`cancel_active+fast_reply` also frees `requests[0]` after its reply was read
but before its callback ran, where the plain case frees it while its helper
still works. Only those cases take the suffix. The durable recreate cases run
`smb2srv_open_recreate()` itself: a disconnected open is taken over, a live one
of another smbd answers FILE_NOT_AVAILABLE at once (0024's deferral in
smb2_create.c does the waiting), one of this smbd answers OBJECT_NAME_NOT_FOUND
(`live_self`), and client, create GUID, owner and durability mismatches are
refused. The `scavenger_hello_*` cases run the smbd
parent's wait for a new scavenger's hello (patch 0075) against a forked child
that says hello, exits without one, or stays silent: only the silent child is
waited out and killed, with the limit set to 3 s for that case alone. The
`brlock_reconnect*` cases run a durable reconnect's byte-range lock steps
(patch 0082) inside the real `share_mode_do_locked_brl_fn()`, which reads,
stores and frees the lock record, with brlock.c's own record format: the
handle's disconnected lock is taken over; taken over and given up again when a
later step fails (`brl_drop_reconnected()`); or, with another open's lock before
or after the handle's own, the reconnect fails without freeing the record twice
and stores nothing. The `login_*` cases run the end of a session setup on a
simulated clock: its wait for the session it names (0074) while that session's
smbd never lets go, beside smbd's 60-second idle check. Each kind of client must
get its STATUS_PENDINGs and its answer within its own limits, and wait as long
as those allow; the wait must also end with the old session, with the client, and
when there is no memory for its timer. `stall_clients.py` and
`durable_device.py` check the same with real processes. `disconnect_leases` runs
durable.c's own check of which opens outlive a lost connection (0090).

Storage reload cases compile the production connection code and the unchanged
parent/worker callback bodies from the source being built. They check revoked
versus closed descriptors, sentinels, fake/closing/non-disk handles, volume UUID
and root replacement, configured export narrowing/widening (including retained
renamed shares), failed reloads, and asynchronous tree closure with AIO
pending while another tree stays usable. Apple can reuse the same disk path,
device number and inode after a cable bump; retained descriptor validity is the
additional signal. Error injection covers this decision, while physical USB
detach/reconnect and client durable reconnect remain device integration checks.

The sanitizer cases exposed two bugs fixed by patches 0033 and 0031: a
zero-length descriptor array on the worker shutdown message, and a cancelled
request's socket watcher surviving until after a replacement reused its fd.
The `read` and `cancel_active` cases cover these paths; sanitizer exit code 86
is deliberately distinct from the workers' expected shutdown codes 1 and 2.

The stream cases use the real `vfs_streams_xattr.c` with a controlled xattr
backend. ENOATTR is deliberately distinct from ENODATA even on Linux. They
cover root/nested deletion, missing and populated extents, read/shrink behavior,
missing primary streams, path lookup failures and real I/O errors. The charset
case checks const-preserving return types and single argument evaluation on
both the SDK compiler fallback and modern compilers.

The native-HFS cases include the real `vfs_xattr_tdb.c` and `vfs_fruit.c` with
controlled TDB, private-syscall, and lower-VFS backends. They cover the NetBSD
4/6 syscall return difference, native Apple-xattr stream translation, special
FinderInfo/resource filtering, non-HFS TDB fallback, FinderInfo synthesis,
native and async xattr reads, resource create/truncate open paths and flags,
stream stats, AAPL metadata, empty forks, directory rejection, and
synchronous/asynchronous dispatch decisions.

The migrator cases include the production one-shot parser. They cover valid,
ordinary, corrupt, duplicate, and unsupported AppleDouble records; embedded
FinderInfo and xattrs; oversized and missing native attributes; 1 MiB streamed
resource forks; copy/cleanup separation; resource-copy restart markers;
byte-for-byte verification; sidecar retention/deletion; and the intentionally
blank resource-fork payload. The `skips` case covers entries the walk leaves
alone instead of failing the volume: names lstat cannot find (vanished files,
Apple's shortened listing of a name past NetBSD's 511-byte limit, a whole folder), paths past
the limit, and damaged, unsupported or non-regular `._` files. It checks what
each reports, that their rows quarantine the database, and that read errors,
other lstat errors and a volume unmounted mid-walk still fail. A real temporary `xattr.tdb` case migrates
FinderInfo under both public metadata settings, canonical Apple xattrs,
ordinary ACL data, and a fragmented Windows stream, then verifies TDB deletion
and detached-volume orphan retention through the program entry point. Additional
cases cover per-file TDB retirement, failed transaction commits, subsequent deploys
with a previously absent volume, prevention of stale-value replay, directory-read
errors, and ordinary directories whose names begin with `._`. The `orphans` case
(v3.1.0) covers the proven-orphan versus unresolved split of unmatched rows,
quarantine of an all-orphan database to the first free `xattr.tdb.orphaned.N`
slot, retention when an unresolved row remains, no quarantine after a failed
walk, the `fingerprint` mode, and the filesystem-boundary skip. A detached disk
is modelled with a foreign device number in the row key; the unit test has one
device, so a same-device row for a missing inode is a proven orphan, which is
also why the test's `ENOATTR` override applies only where the platform aliases
it to `ENODATA` (Linux) — on NetBSD the real library returns the real value.
Real stream/backend
integration tests cover the 3,802-byte Apple-xattr boundary and unchanged Windows
ADS fragmentation. Resource tests inject read failures after an earlier mismatch
and check that cleanup retains the sidecar.
Host runs keep those cases isolated and repeat them once through `all` to check
cross-case cleanup under sanitizers. Device runs use that same reset-isolated
`all` invocation as their sole run so the 6.8 MiB static fixture is uploaded once.
The `guard` case covers inactivity expiry, progress resets in the real hashing,
directory, metadata, and resource loops, checked output flushing, and teardown.
The `multi` case opens real read-only TDBs through the deploy input parser. It
covers mtime and nanosecond precedence, UUID/path ties, unique older values,
fragment ownership, raw FinderInfo, source changes, failed flushes, unresolved
older sources retaining newer databases, and whole-file quarantine without
changing the original bytes. The `oversized` case (issue 345) covers values
larger than one native attribute: 3,802 bytes migrate without the stream
marker, 3,803 bytes and a 12,979-byte extent-stored container value stay in the
TDB while the rest of the file migrates, cleanup still verifies the rest, the
single-database program quarantines instead of deleting (and keeps the database
live beside an unresolved row), multi coverage marks every holding source `X`
and quarantines both databases byte for byte, the deploy parser accepts `X` and
rejects unknown kinds, the report lists at most 50 values while counting all,
a hard link to a record with kept values counts and lists it once (deploy
walks and the single-database stats line),
a `._` file keeps its oversized value (and is retired at 3,802 bytes), and an
anchor claiming 35 extents still fails the volume. Python deployment tests cover completion receipts,
absent volumes, subsequent native edits, interrupted software installation, and
a lone database dropping its verified rows so that a lost receipt costs a walk.
During deploy migration, merged TDB values replace conflicting native values;
cleanup requires exact readback before whole-database retirement. Native-only values and
resource-fork conflicts retain their existing behavior. `fruit:metadata=stream|netatalk` selects
the preferred legacy value only during migration, and `fruit:resource=file`
supplies AppleDouble sidecars to the migrator. Non-HFS shares retain the original
TDB and AppleDouble behavior.

The `drop_verified` case covers a lone retained database whose retirement is
deferred. Built through the deploy parser with real `K` and `D` lines, it
checks that a `D` retire drops exactly the verified rows and keeps orphaned,
kept and unresolved ones; that the unchanged file is first copied to the next
quarantine slot; that a rerun with nothing verified writes nothing; that
without `D`, or with every row covered, retirement is unchanged; that a commit
failing on the second 1,000-row chunk keeps the first chunk dropped and every
row of its own; that a copy which cannot be flushed drops nothing and leaves no
copy behind; that `D` is refused with two sources, in a walk, after a `K` line
or twice; and that `inspect` replays the recovery area a
`tdb_transaction_prepare_commit` left behind, which makes read-only opens fail.

The `memory` case covers deploy's key collection with no fixed record limit
(issue 454). It builds a database of 263,144 rows, more than 2^18, on `TMPDIR`
(about 24 MB, more than NetBSD 4's drivers' RAM disk; the case takes about 100
s there, 30 s on NetBSD 6). Collection counts the rows, then holds their keys
in one array of exactly that size: with the memory hook a byte short of 21
bytes per row, it stops after counting with `ENOMEM` and the database
unchanged; with exactly enough it reads every row, re-arms the stall guard
once per 1,024 records in each pass, and reports the memory it had to deploy.
Through the program's own entry, too little memory exits 5 (`TC_MEMORY_EXIT`,
which makes deploy set the database aside) and a malformed key still
exits 4. On NetBSD 4 a process of its own lowers its data limit below the
keys' size: phkmalloc refuses the array, and the status is still 5. Only the
little-endian device runs this; the big-endian lane builds the driver, but no
big-endian device runs it. It checks the kernel's real answer (below
`UINT64_MAX` and above the case's need on NetBSD, `UINT64_MAX` on other
hosts), and with it a retire request naming every row sets the database aside.

The `tdb` case also covers a legacy FinderInfo that is all zero (v3.1.1
telemetry). Apple's kernels accept such a write, drop the attribute and then
report it missing, and the syscall mock does the same, so verifying one failed
the migration on every run. In its netatalk, `AFP_AfpInfo` stream and raw forms
it now migrates as no FinderInfo: the program's copy and cleanup write none,
leave a native FinderInfo alone, move the row's other value and delete the
database, while one bit set in the extended half still replaces the native
value. The `hfs` case checks that kernel behavior and migrates two such rows on
the device.

The `long_names` and `folder_forks` cases (v3.1.1 telemetry) cover a 255-byte
name, whose 257-byte `._` name cannot exist, and a folder's resource fork, which
HFS cannot hold: its `._` file or TDB row keeps it and the rest of the folder
migrates. Those cases mock the kernel. The `hfs` case checks the same rules
against Apple's kernel and reports a skip anywhere else: with `TMPDIR` on the
device's HFS disk, which cross-exec sets, it checks ENAMETOOLONG for the long
`._` name and ENOENT and EPERM for a folder's fork, runs the single-database
program over a scratch tree holding a file and a folder bundle with `._` files
and a folder with a TDB row, and reads the real attributes back. Device runs of
`all` include it. To run only this case on a NetBSD 6 device, build the driver
in a lane tree (the fast single-driver loop: stage it with `run.py stage`, then
`waf build --targets=tc_xattr_migrate_test`) and, with the stripped driver in
`/Volumes/dk2`:

```sh
ssh root@<device> 'cd /Volumes/dk2 && TMPDIR=/Volumes/dk2 ./tc_xattr_migrate_test hfs; rc=$?; rm -f tc_xattr_migrate_test; exit $rc'
```

For a macOS mount of a device under test, also run:

```sh
.venv/bin/python -m tests.samba.manual_delete /path/to/mounted/share
```

This creates unique test objects at the share root and two nested depths and
checks first-attempt unlink/rmdir/rm -rf, metadata and a 90 KB stream roundtrip
and shrink. Cleanup retries cannot turn an observed failure into a pass.

### Installed native-manager integration

`device_supervision.py` is an opt-in test against a deployed device. It requires
`smbprotocol` on the host (not a runtime dependency), device SSH credentials, and
an available HFS share. It interrupts SMB service, so run it when backups can
be interrupted:

```sh
python -m tests.samba.device_supervision --config .env
```

The test verifies direct-child process groups, durable network reconnect,
SIGHUP reload, and disconnection of one replaced or reconfigured scratch
share root while a second tree in the same session stays usable. Root changes
cover narrowing, widening and a simultaneous rename without restarting smbd. It keeps a file open during
Samba, discovery, telemetry, and manager failures, checks fresh-client recovery,
and verifies that duplicate boot does not replace a healthy generation. Apple's
mDNSResponder, diskd, and afpserver must retain their PIDs. Native NBNS child
death must recover to one correctly owned, ready wcifsnd process.

It creates uniquely named scratch data and temporarily appends two shares to
the RAM configuration, restoring that configuration afterward. No Flash or
AirPort settings are changed. Root replacement checks the real Samba reload
path; physical USB revoke/reconnect still needs a spare disk and is a separate
hardware test.

Validation on 2026-09-20 used the installed unified service on the LAN NetBSD 6
and NetBSD 4 LE appliances. Deployment, Doctor, durable reconnect, targeted share
reload, duplicate boot, active-client process recovery, and native NBNS recovery
passed on both. The native reload and durable regression binaries also passed
on NetBSD 4 LE. On NetBSD 6, changing AFP advertising, telemetry opt-out, and
rsync enablement preserved Samba and Apple daemon PIDs; original settings were
restored afterward. The focused manager/process/storage/staging suite passed
53 tests under AddressSanitizer and UndefinedBehaviorSanitizer on the host.

The big-endian Samba artifact was rebuilt with the
existing NetBSD 4 SDK and checked as static ARM MSB; no big-endian device was available,
so that build does not constitute big-endian hardware validation.

Physical USB detach/reconnect after this refactor remains pending because the
spare disk was unavailable. The scratch-root test verifies targeted reload and
unchanged-share continuity, while the native tests inject Apple's observed
revoked-descriptor behavior. Neither substitutes for the missing cable test.

### Native symlinks (patches 0045, 0058-0060)

The `tc_native_links_test` cases run the real `source3/smbd/tc_native_links.c`
in a scratch directory under `$TMPDIR` or the working directory, with real
symlink, rename, unlink, readlink and stat calls; Samba's VFS indirection, the
share-mode table, xattr storage and change notification are replaced. They pin
the XSym body byte for byte to digests the macOS client wrote on a Time Capsule,
reject every malformed or ordinary 1067-byte file, and accept only symlink
reparse payloads (Windows, NFS and WSL forms), refusing FIFOs, sockets, devices,
junctions and unknown tags. Hooks inside the replaced rename let other "clients"
replace or recreate the name between the conversion's steps: nothing of theirs
is replaced, and every failure (symlink, rename, attribute copy, times) puts the
original file back. Hooks in the replaced `sync()`, symlink and unlink let them
also take the name while a failed conversion is undone: their object stays, and
the original is kept aside rather than put over it. The original is only
unlinked after its fd is closed. A
file created without read access, as Linux `mfsymlinks` does, is read through an
internal handle that must be the same file. Each
conversion commits the journal with `sync()`, and so does a rollback before it
checks and removes the link it made; the test counts these calls (see the HFS journal note
in `build/native/README.md`). The metadata case checks that attributes and
streams set before close move to the link, but never Finder info or resource
forks. Those are matched by their exact stored names, so a stream such as
`backup.AFP_AfpInfo.notes` still moves. Buffers must grow on `ERANGE`
(`vfs_acl_xattr` does not accept NULL-size queries). The read and write cases serve and
accept the XSym view a Mac still holds of a link it just created: its bytes,
and writes (such as the zero-length write at its end macOS sends) that leave it
unchanged.

`tc_catia_links_test` runs the real `vfs_catia.c` link hooks against a recording
NEXT module, with the mappings vfs_fruit sets for macOS. Link reads and creates,
and the xattr calls made by path on a link without an fd, must reach the name on
disk (`x:y`, not the private-use character the Mac sends). The caller's handle
must keep its client name. The `dot_space_names` case gives the module a fake
disk and checks names that end in a dot or a space (patches 0086 and 0087):
which spelling each name resolves to and how many lookups that takes, for every
call that takes a name or a path and for an open handle's own path. No name may
become `.` or `..`. The `rename_on_save` case gives it a fake tree that can
change, and checks what a completed save renames (patch 0088), what is no save,
what replaces or moves aside a name already taken, what a failed rename or lookup
leaves, that the path is still the saved file's, that open handles follow,
which writes count as stored, and what happens when another client's smbd
renames the same folder in the middle of a lookup or a save. The tree finds a
name whatever its case, as HFS does, and answers `getattrlist(2)` as Apple's
kernels do, rightly or wrongly, so the case also checks that a rename changes
only the last character. The `hidden_names` case removes and renames names that
hide another file server's: a hidden file goes too, a folder or link is moved
aside, and a file another client stores under the name just then stays. It is a separate
binary because including
`vfs_catia.c` pulls in most of the VFS layer. At that size, the other link cases
aborted in talloc when run from the HFS disk and passed from RAM; the cause is
not known. On NetBSD 4 the catia binary itself runs from the drivers' RAM disk above.

`links_device.py` exercises a deployed device from a Mac. It needs device SSH
credentials in the env file; its Windows and Linux client cases also need
`smbprotocol` on the host (not a runtime dependency) and are skipped without it:

```sh
.venv/bin/python -m tests.samba.links_device --env .env --afp
```

It uses `TC_SHARE_NAME`, or the device's only share; pass `--share` otherwise.

It creates links over SSH (including names with `: * ? " < > |`) and an XSym
file as an earlier release wrote it, then checks them from a macOS SMB mount:
listing, readlink, reading through, `ln -s`/`ln -sf`, xattrs on the link, `touch
-h`, `mv`, `cp -pR`, `rm`/`rm -rf`, and rewriting a legacy link. Issue #304's
shapes (links to `.`, `..`, nothing, a directory and outside the tree) are listed,
walked by Python `os.walk` and `find`, renamed in place, across folders and over a
file, and removed with `rm -rf`, leaving their targets alone. `--afp` checks
that links made over SMB and AFP read the same over the other protocol. The SMB2
cases check the reparse listing, `FSCTL_GET_REPARSE_POINT`, removing a directory
link, `mklink` and Linux NFS/WSL symlink creation, refusal of `mklink /D`,
Windows-only targets, FIFOs and sockets with nothing left behind, and that a
stream and DOS attributes set before close move to the new link. It works only
in a `__tc_links_test__` folder on the share and removes it at the end.

After changing the conversion path, run the suite several times in a row and
check `/mnt/Flash/dmesg.panic` on the device: without the journal commit, the
HFS panic appeared within one to three runs, while each run on its own passed.

`srvsvc_device.py` enumerates shares on a connection that holds a tree and
locks, from smbprotocol and from macOS's own client with a share mounted
(`smbutil view` finds that session). Patch 0005 serves srvsvc in that worker, so
a lock must survive the enumeration and the new share of a SIGHUP must appear
without one. `tc_srvsvc_enum_test` runs the same call on the real loadparm table.

```sh
.venv/bin/python -m tests.samba.srvsvc_device --env .env
```

`durable_device.py` checks durable-handle reconnect against a deployed device
from a Mac (it needs `smbprotocol` on the host):

```sh
.venv/bin/python -m tests.samba.durable_device --env .env
```

It opens a file with a lease and a durable v2 request, drops the connection by
FIN, by RST and half-open, and reconnects from a new connection. A half-open
connection's open is refused with OBJECT_NAME_NOT_FOUND once 0024's 90 s
deferral runs out (the case checks the full wait too, as an immediate refusal
has the same status) unless the new session names the old one;
`half-open+reset` resets the old connection after 15 s (past the old 10 s
limit), which must then take the open over. `stopped+previous` stops two
old smbds for 130 s, as ones stuck on the disk are, a Mac's and another client's,
while four clients name their sessions in new logins. 0074 gives each kind of
client the wait it can bear. A Mac's SMB 3.1.1 login must be kept waiting, with
STATUS_PENDING within the limits Windows documents, until its old smbd runs again,
and then take the open over at once. An old Mac's SMB 3.0.2 login must be answered
after 100 s, inside macOS's 120, and without STATUS_PENDING. Windows 8.1's must be
answered after 50 s, inside Windows' 60, and its reconnect must then wait for the
old smbd (0024) and take the open over. The fourth client hangs up after its first
STATUS_PENDING, and its smbd must end although the old ones are still stopped. Only the session before the
Mac's stopped one sent Apple's create context, so smbd must also pass that on from
session to session. `killed+previous`
kills the old smbd while a login waits for it; the login must go on within
seconds (0089). `late-tree` logs in 45 s after connecting and connects its first
tree 30 s later: smbd's 60 s check for connections without a tree falls between
the two and must spare it (0074), while one that never connects a tree must be
ended by the second check.
A durable-v2 request is granted the timeout it asks for, at most 300 s, and
60 s when it asks for none, since macOS's Time Machine setting fails on any
other answer; every handle still lives 300 s. `timemachine` asks for the
timeouts Time Machine has macOS set (30, 60, 120 and 180 s) as macOS does and
requires each back unchanged. `expiry` checks that a handle granted 30 s still
reconnects 60 s after server teardown.
`short-write` sends a WRITE whose data is cut short, as macOS
does (issue 221), with CREATEs, an ECHO, a CLOSE and a rename behind it, the last
CREATE straddling the end of the WRITE's frame, and a CHANGE_NOTIFY pending: 0072
must write nothing and never answer the WRITE, answer every request after it,
log `tc_desync:`, and end the connection no sooner than 0.4 s and within 4 s of its
last reply: it waits until nothing has been read or written for 500 ms, so
that a request the client sends in answer to it is read and answered, not cut
off by the FIN. The handle must then reconnect and a full write land. The CLOSE and the rename
are among the requests macOS refuses to reconnect with unanswered.
`short-write+twice` cuts a second WRITE that straddles the end of
the first, read partly from the first's data and partly from the socket.
`short-write+lost` puts plain data after the next request's header, so where
the client's next request starts is unknown: everything is discarded and the
connection still ends; after the reconnect the client writes data holding the
old session's header, which must land (a false catch costs one reconnect).
`short-write+lock` leaves a blocking LOCK pending behind another client's
lock: the connection ends only at 0072's 60 s limit, which logs the LOCK.
`short-write+stall` sends fewer bytes after the cut than the WRITE is missing,
so its frame never completes, as when the Mac stops to wait for replies: smbd
checks a WRITE as it arrives and must answer what follows at once, long before
macOS's 10 s ECHO. These cases need the device's smbd swapped for the
build under test, which restarts every client connection on the device.
`smb-in-data` writes data holding SMB2 headers that are not the client's next
request (a far message ID, a wrong structure size, a response, another
session, an old message ID); they must be written as sent. `smb-in-data+pause`
sends the same WRITE with a 5 s pause before its last 512 bytes, which smbd must
not take for a short WRITE that stopped arriving. `smb-in-data+compound` sends
a WRITE and a CLOSE as one compound, the WRITE's data ending in what looks like
an NBT header right before the CLOSE's: both must be answered and the data
written. All use unencrypted sessions, as macOS does: 0072 does not check
encrypted PDUs. The `rst+ipc-tdis` and
`rst+second-session` cases drop the connection after another tree or session
has closed, and the `doc:` cases end a session holding a delete-on-close file
without a CLOSE (by reset or a bare LOGOFF); without 0062 smbd closes those
files from `/` and loses the durable handle or the delete. The `settime:`
cases set a file's last-write time through a handle opened for data (as
Windows `CopyFile` does) and through one opened only for attributes (as macOS
does), then read it back; NetBSD 4's `futimens` replacement (0002) once failed
the data case with NOT_SUPPORTED. `--case NAME`
(repeatable) runs only the named cases. `expiry` resets three connections, each
holding a durable open granted 30 s, and waits out the 300 s (about 5.5
minutes). It first stops the scavenger and requires a new connection to be
served meanwhile. The scavenger is the smbd parent's only child serving no
client (no TCP socket with both ends in `fstat`; every child holds the
parent's listeners), counted once the reset connections' smbds have exited
(up to 120 s). One open must still reconnect 60 s after that teardown, and at
least 10 s after the scavenger is resumed, so that a scavenger that wrongly
expires it at its 30 s grant has already run. Another is reconnected with a
wrong lease key every 20 s until it should have expired: each refusal must leave
its own disconnect time, so that it still expires (bug 16390). Then the
scavenger must expire the last, so the reconnect is refused and another client's exclusive open gets the
file within 15 s (a stale lease's break would take
35 s; the margin covers a data disk that spun down during the wait). The
`orphan:` cases read `/mnt/Locks` over SSH (`tdb_records.py`, the devices
have no tdbdump) to check what stays once opens lose their owner (issue 384,
patches 0077 and 0081-0083). `orphan:superseded` and `orphan:failed-reconnect`
are the only tests of smbd's side of 0081 and 0082. A copy that does not parse
as a tdb counts as not yet, never as an empty one. `orphan:killed` kills the smbd that the client's 20 durable,
leased open records name, and only when they all name the same one, which
started serving a client with the test's connection;
within 60 s every open, replay and lease record of it must be gone, and the
log must name the signal and the release. `orphan:superseded` drops a
connection holding 5 durable, leased opens and opens the same files from a
new client GUID, as a Mac that wakes and mounts afresh does: the old leases
must go within 60 s, not stay for good, and the new client's must stay.
`orphan:failed-reconnect` grows a
dropped open's file over SSH so its reconnect fails after reattaching the
share entry and taking over the open's byte-range lock: the lease must go at
once, another client must get the same lock at once, and the open must keep
its own disconnect time until it expires (up to 5.5 minutes).
`lease:stale-break` holds a durable open with a read and handle lease and
read-only sharing (a holder refused a durable open stops the case: its reset
would close the open, and the file would be free with or without 0078), then
opens the file for writing from a second client. Once
the lease break reaches the holder, the holder resets its connection, and its
open becomes a disconnected durable one while the lease is still breaking. The
waiting open must then be granted within 15 s; before patch 0078 it waited out
its 70 s timeout (smbtorture's `smb2.durable-open.open2-lease` when the open
won that race). The `refused:` cases have a second client's open of a held file
refused, which costs the holder its lease's handle caching, and then reset the
holder's connection (patch 0090). `refused:exclusive` holds the file as macOS
does with O_EXLOCK, which is how Time Machine holds a sparsebundle's `lock`
file, and `refused:shared` as it does with O_SHLOCK: both still have write
caching and must get their open back. `refused:read-caching` has none left, and
its open must be gone. Once the second client opens the file while the holder is
away, the holder's reconnect must be refused. The
macOS case stops the smbd serving a mount for `--stall` seconds (default 60; 0 skips it) while a write is pending
and checks that the Mac's reconnect keeps the handle and its data, and also a file
locked with O_EXLOCK that another client was refused meanwhile (patch 0090). It works in a
`__tc_durable_test__` folder and removes it at the end.

The durable `rename:` cases negotiate AAPL, keep a band open through a parent
directory rename, reset the connection, and reconnect the same durable handle
under its new path. They cover one client, non-ASCII names, and another client
renaming the directory, including a case-only rename; in `other-client-save` the
directory is stored with a Mac's code point for its last dot, and another
client's save in it gives it the real dot (patch 0088). The host durable driver covers descendant name/hash updates,
streams, duplicate handles, internal path references, unrelated names and
case-sensitive versus case-insensitive parent matching, UTF-8 names, and the
real directory-message decoder and receiver. A delayed notification must leave
a replacement file at the reused old path alone; failed destination stats also
leave the open untouched.
Expiry deadlines start after server teardown; a simulated server retaining
handles for only 30 seconds must fail even when teardown takes 100 seconds.

### Short WRITEs (patch 0072)

`tc_short_write_test` runs 0072's own check, frame walk and end decision,
extracted from the patched `smb2_server.c`, on WRITEs built the way macOS
cuts them. `whole` holds the line for correct clients: data holding SMB2
headers of another session, responses, wrong structure sizes, message IDs
outside the credit window or the WRITE's own is a whole WRITE, and so is
anything that is not an unencrypted WRITE. `short` finds the next request
where the cut is; `several` reads on through requests with message IDs out of
order and a CANCEL repeating an old one, the last cut off at every length;
`keepalive` skips NBT keepalives between them. `false_match` skips a matching
header that no requests follow, and with no real cut after it refuses the
WRITE without knowing where to read on. `ids_and_offset` gives a multi-credit
WRITE the message IDs it charges for and looks for requests only after its
data offset. `partial_tail` checks a last request cut off inside its header as
far as it goes, its session ID too. `arriving` checks PDUs a chunk at a time,
as smbd checks a WRITE on each read while it arrives: in any chunks a real cut
is found where the whole PDU shows it and a correct WRITE is never taken for
one; a cut WRITE that never completes is found once a request after the cut has
wholly arrived; and it pins the one case acting early costs, a read ending
exactly where a matching frame inside the data ends. `compound` checks that a
WRITE with a CLOSE chained after it is never taken for a short one, over
thousands of random data blocks and data ending in what looks like an NBT
header. `cap` stops the search after 8 matching headers that no requests
follow, counted across reads, and below that still finds a real cut after
them. `read_idle` covers when no request is half read. `end_now` covers when smbd ends the connection after a catch: nothing
pending, unread, still to feed, queued or half read, and nothing read or
written for 500 ms, or the 60 s cap, whose budget against macOS's 120 s wait it
checks.

The `short-write` cases of `durable_device.py` build what macOS sends;
`cut_device.py` makes a real Mac send it. It mounts the share through a proxy on the Mac's
127.0.0.1, runs dd writers into a sparse bundle there (`--direct` and `--small`
add other traffic on the same connection), and once per connection forwards
only the first part of one WRITE of 64 KiB or more, then the Mac's next
requests: what macOS's send bug puts on the wire. The Mac reconnects through
the proxy and the next connection gets the next cut:

```sh
.venv/bin/python -m tests.samba.cut_device --env .env.backup6 --share 4TB --out DIR
.venv/bin/python -m tests.samba.cut_device --analyse DIR
```

For every cut connection it reports who ended it and when, what the Mac sent
after the cut and what was never answered (before the cut too), and it fails
when a cut connection never ended, when the Mac gave up before smbd ended it,
when smbd logged ending one at its 60 s cap, or when a lone CREATE, CLOSE,
LOCK, SET_INFO or IOCTL was left unanswered (macOS will not reconnect a Time
Machine mount with one); the Mac's smbfs kernel lines are kept in
`mac_kernel.log`. Cleanup ignores Ctrl-C so that no mount is left on a dead
proxy; it prints the `kill -9` and `umount -f` to use if `hdiutil` hangs. It
found the WRITE that never completes (the Mac sent less after the cut than was missing, then waited) and
requests that crossed smbd's FIN. Run it with the build under test swapped in
(`swap_smbd.py`; `run.log` records which smbd ran and warns when it is the
deployed one), one run at a time on an otherwise idle device: smbd's log
holds every connection's `tc_desync` lines. About 6 minutes for 8 cuts, more with `--direct`. A run that did not
finish leaves `__tc_cut_device__` on the share; the next run removes it.

### Directory operations: the *at emulation (patch 0002) and directory opens (0063)

Neither Apple kernel has the *at system calls (ENOSYS for openat, fstatat,
mkdirat, unlinkat, readlinkat, renameat, linkat, symlinkat, mknodat and
utimensat on NetBSD 4 and NetBSD 6; NetBSD 4 also lacks futimens and
fdopendir, and NetBSD 6's futimens mishandles UTIME_OMIT), so every call smbd
makes relative to a directory goes through `lib/replace/tc_at_emulation.c`.

`tc_at_emulation_test` runs that file against a real directory: every call
relative to a descriptor, absolute and with AT_FDCWD; the real calls' errno for
each failure; the working directory restored after every call and no descriptor
leaked over 200 rounds; names resolved from a descriptor's directory after it is
renamed; renames within a directory, through two descriptors of it, across
directories and onto existing names; a directory more than PATH_MAX from the
root; renames and links between directories past PATH_MAX (up, down, sibling,
cousin, deep to shallow and back, names sharing a prefix but not a component),
which the emulation makes with a name relative to one of the two directories,
including out of and into the deepest directory getcwd() can name (4,095
bytes); past that, and between branches too far apart for a relative name,
the emulation cannot make the call a real renameat() would, and the case
accepts either the move or a clean ENAMETOOLONG (never ERANGE, nothing
moved) rather than pinning the limitation; O_NOFOLLOW (ELOOP, not NetBSD's EFTYPE) and O_DIRECTORY (emulated on
NetBSD 4, whose kernel ignores it); utimensat/futimens with UTIME_NOW and
UTIME_OMIT; and fdopendir over a 2,500-entry directory (the caller's descriptor
number, rewinddir, a moved working directory, a renamed directory, close-on-exec
and closedir); and listings of a directory that changes while another
descriptor on it is closed between batches, deleting (nothing skipped),
creating (nothing repeated), reading again after the end (nothing repeated)
and rewinding, twice (the new contents). NetBSD 4's HFS drops a listing's
place on any such close, which smbd makes for every create and delete, so its
emulated fdopendir() reads the whole directory up front and its rewinddir()
reads it again. Both kernels' HFS repeat a listing's last entries when it is
read again after its end; NetBSD 6, whose HFS otherwise keeps a listing's
place, uses libc's fdopendir() and a readdir() that keeps reporting the end
until rewinddir(). That wrapper uses NetBSD's DIR, so only the NetBSD 6 device
runs it; the host runs the same checks against its own readdir(). Host builds compile the emulation into the driver. It needs only
libreplace and is small enough for `/mnt/Memory`; on NetBSD 4 run it from
there. On 2026-09-28 a driver run from the HFS disk there stayed in disk wait
and the device's next reboot hung; that one was not shown to cause the other,
and running from RAM avoids the question. Apple's HFS
accepts lutimes() on a symlink but keeps the link's times, so the link-time
check accepts either result; the target must never change.

`dir_device.py` checks the same paths over SMB against a deployed device:

```sh
.venv/bin/python -m tests.samba.dir_device --env .env --record /tmp/after.json --compare /tmp/before.json
```

Its open matrix tries every create disposition with and without
FILE_DIRECTORY_FILE and FILE_NON_DIRECTORY_FILE, for listing, attribute and
read/write access, on an existing directory: whatever opens must be a directory
handle (SMB2 READ is INVALID_DEVICE_REQUEST), must list, and must leave nothing
behind. The matrix reaches a directory through the lookup; patch 0063's race
(a directory appearing between lookup and open) has no test. The other cases list a
600-entry directory in small responses with RESTART_SCANS, REOPEN and
RETURN_SINGLE_ENTRY; open directories with catia-mapped names; keep listing a
directory handle's own directory after the directory is renamed on disk; nest
40 directories (1,363 bytes), create, list and rename at the bottom, and move a
file up a level, into a sibling, to the top of the test folder and back down (the old
vfs_default fallbacks renamed through absolute names and so refused to create a
directory within about 1,024 absolute bytes; smbd still looks up a few names,
such as a delete-on-close file's parent, by full path from the share root, and
NetBSD refuses those past PATH_MAX, so the deepest levels are deleted over SSH);
delete and rename directories; and set
last-write times through attribute-only handles. The Mac cases copy a
40-file tree with ditto and compare it, list a 150-entry directory twice
and create, fill and detach a sparsebundle (every smbfs create costs about
3 seconds on the appliance with debug logging, so they are kept small). `--record` and `--compare` save and
diff the status of every open and error case between two smbd builds.

For a wider comparison, run Samba's own smbtorture folder suites from a Linux
container against the device before and after a change (smbtorture built from
the pinned Samba with `--nonshared-binary=smbtorture`), and compare the
per-test outcomes: many tests fail against any appliance configuration, so only
a changed outcome matters.

### File growth on HFS (patch 0065)

HFS has no sparse files, so growing a file allocates every block up to its new
end. smbtorture's `smb2.rw.invalid` writes one byte at MAXFILESIZE - 1 (16 TiB);
before 0065 that request never finished on either device (2026-09-28), so keep
`smb2.rw.invalid` out of any smbtorture run against a device whose smbd lacks
0065. With the patch, a write, SET_INFO end-of-file or server-side copy that
would grow a file on HFS by more than the volume's available space fails with
DISK_FULL before anything is allocated. That is the answer `smb2.rw.invalid`
expects from Windows, so it passes when smbtorture runs without `--target`;
with `--target=samba3` or `samba4` it expects success (a sparse file) and fails
on a patched device. Either result is safe; only a hang is a regression.

`tc_file_growth_test` runs the real `source3/smbd/tc_file_growth.c` with the
file's size and its volume's statvfs answers controlled, so the 16 TiB request
against a 2 TB volume is decided without any allocation. Its cases cover growth
that needs no system call (appends, overwrites, shrinks and holes up to
64 MiB), a cached size behind smbd's own writes, growth that fits, growth past
the available space (the torture request included), the exact byte boundary in
`f_frsize` and `f_bsize` units, other filesystems, stream placeholders whose
descriptor has no volume, and a failed size refresh. `real_volume` asks the
real `fstatvfs()` about a new file in `$TMPDIR`: on a device's HFS disk, growth
past the available space is refused; on other systems it is allowed. The check
never writes, and the case confirms the file did not grow. `real_resource_fork`
checks, on a device, what an AFP_Resource handle relies on: the descriptor
patch 0056 opens (`<file>/..namedfork/rsrc`) reports the fork's size, not the
file's, and an HFS volume, so growth of the fork past the available space is
refused too.

The `call_` cases run the four callers 0065 patches, cut from the patched
source by `run.py stage()` (`tc_file_growth_callers.inc`), with the I/O below
them counted instead of done: synchronous writes (`real_write_file`, which also
serves every stream write), asynchronous writes (`pwrite_fsync_send`, used with
aio_fork), SET_INFO end-of-file (`vfs_set_filelen`) and server-side copies
(`vfswrap_offload_write_send`). A refused request must fail with ENOSPC or
DISK_FULL without reaching the write, truncate or copy; growth that fits, a
shrink, a zero-length write and a POSIX append must reach it. A size refresh
that fails without setting errno must still fail an asynchronous write with an
error of its own (EIO): tevent ignores an error of 0 and would finish the
request while it is still in progress, which smbd reports as INVALID_PARAMETER.

`growth_device.py` sends the refused requests to a deployed device over SMB
(it needs `smbprotocol` on the host):

```sh
.venv/bin/python -m tests.samba.growth_device --env .env [--no-aio]
```

It first looks for 0065's refusal message in the smbd the device runs and
stops if it is missing, because without the patch these requests make HFS
allocate the whole growth. Each refused request grows a file past the volume's
total size, which no amount of freed space can make fit, and must fail with
DISK_FULL within 10 seconds and leave the file's size unchanged: the torture
sequence (64 KiB, one byte at MAXFILESIZE - 1, then a zero-length write at
MAXFILESIZE, which succeeds), a one-byte write, SET_INFO end-of-file, a
one-byte server-side copy, and a one-byte write through a file's AFP_Resource
stream (the fork keeps its 10 bytes, and can still grow by 100 MiB). A write
32 MiB past the end, an end of file set to
96 MiB and back, and 96 MiB of sequential 4 MiB writes must still succeed.
`mac:sparsebundle` mounts the share and does to a sparse bundle what Time
Machine does, with the devices' backup band size (487,854,080 bytes): it
creates an HFS+ image that ends 400 MiB into a band, writes 600 MiB of files,
grows the image and reads the files back. Writing each image end starts its
last band hundreds of MiB past the band's beginning, growth beyond the 64 MiB
0065 leaves unchecked, so the case checks that those band files reached that
size. Files are opened delete-on-close in a `__tc_growth_test__` folder,
which is removed at the end.

The suite runs with the device's own settings, where aio_fork is on unless
`TC_VFS_AIO_FORK_DISABLED` turned it off. SMB2 sends stream writes and
zero-length writes synchronously either way; with aio_fork on and debug
logging, the suite checks that smbd logged the refused one-byte write
completing through aio_fork. `--no-aio` runs it with the synchronous writes of
`TC_VFS_AIO_FORK_DISABLED=true` (no aio_fork, aio sizes 0) written to the
running smb.conf in RAM only, and puts the original back at the end.

### rsync modules (issue 435)

`rsync_device.py` probes a deployed device's rsync daemon from a Mac, with an
rsync 3.x client in Docker (`rsync/Dockerfile`). rsync must be on: deploy with
`--enable-rsync`, or write `RSYNC_ENABLED=1` into `/mnt/Flash/tcapsulesmb.conf`
and HUP the manager. It reads the staged `rsyncd.conf` and probes every module
(`--module NAME` for one). A whole volume's module must hide the payload
under each HFS spelling (letter case, and a skipped invisible character from
each group at the start, inside and at the end) and through `..`, from
pulls, pushes and every option that names a folder (`--link-dest`,
`--copy-dest`, `--compare-dest`, `--fuzzy`, `--partial-dir`,
`--delay-updates`, `--backup-dir`, `--temp-dir`), and store uploaded
symlinks munged; a `ShareRoot` module must keep `..` inside it and store
symlinks as they are. On every module the daemon must refuse
`--write-devices`, `--copy-devices`, `--suffix` and a client `--log-file`,
ordinary transfers must work, and names that only hold the payload's letters
(`2019.06 Samba Beach Trip 4`) must stay visible. Checks that read, list or
delete the payload run only where the module's volume holds one; elsewhere the
tool reports them as skipped and checks instead that no client made one.
Pushes into a payload spelling and options aimed at it run on every module.
The probes are data (`Case`, `Rsync`, `Shell`), and the tool refuses to send
one whose shell step touches the module, that pushes outside its probe folder
anything but its run's plain files (no folder's contents, no path kept with
`-R`), that deletes on the device (any `--delete` form) outside its probe
folder without `-n` or `--dry-run` on its own, or that pulls with
`--remove-source-files` from outside it. The payload's listing before and
after (names, inodes, link counts, and the size and time of `smbd`, `rsync`
and `rsyncd.conf`) must match, and the tool removes every name of
its run when it ends, and a payload folder only a client could have made. It also checks that the daemon listens on TCP 873 for IPv4 and IPv6
and greets a client over the device's IPv6 address. Run it on both devices
after any change to rsync's staging, once
with the disk-root option on and once off (set live, as AGENTS.md
describes).

`stall_clients.py` needs no device, but Docker 27 or newer with IPv6 not turned
off in its settings, as each case makes an IPv6 network. It answers what each
kind of client does when the disk under smbd stops answering: the old smbd stays blocked in it with
the client's files open, and the client's next login has to wait for that smbd.
A Linux build of the patched smbd (`tests.samba.run smbd`, built first unless
`--smbd` names one) serves a share in a Docker container of its own per case,
with `stall_disk.c` preloaded, so the share's disk can be frozen under every
smbd at once. This Mac's SMB client (with and without the `timemachine` mount
option) and the Linux kernel's then work through the stall, and must end with
their open file written, a folder listed and a new file made. A Time Machine
mount only writes and looks a file up: macOS gives such a mount up, whatever the
server does, when a request it cannot repeat was in flight. No old Mac or
Windows PC is involved: for those a login is played and its answers are held
against their published limits (`RULES`), so a pass there means the server
stayed inside the limits, not that such a client was seen to work. Two of those,
Windows 10 and an old Mac, reach smbd over IPv6, and all other clients over IPv4.
A case of those two fails if it did not get to smbd over IPv6.

Last, the disk stops for good (`--dead`, 11 minutes; also part of a run without
options). Only played clients meet that: each login must be answered at the time
0074 sets for its client, 600 s for a new Mac, 150 for Windows 10 and later and
for Linux, 100 for an old Mac and 50 for Windows 8.1, and the clients that are
still there must then get to a share on another disk. They ask for that share
only. A real Linux client with both shares mounted asks for the stuck one too,
which holds up its new smbd, and gets neither back. A case that cannot start its
server is a failure. In the same round, `gone` hangs up while its login waits. Its
smbd must wait on, and once the disk is back and the old session closes it must
end within 10 s, well before the login's first 50-second look at its client.

```sh
.venv/bin/python -m tests.samba.stall_clients
.venv/bin/python -m tests.samba.stall_clients --smbd FILE --stall 150 --client timemachine
.venv/bin/python -m tests.samba.stall_clients --smbd FILE --dead
```

0074 decides these: it keeps the login waiting until the old smbd has closed the
session, or until the client is about to give up. For a Mac an earlier answer
fails the longer stalls: the share step then waits for the same disk under
shorter limits. Its comment in `smb2_sesssetup.c` lists the limits of each client.

## Test tiers and tooling

AGENTS.md ("Test tiers") defines a quick tier (every iteration, about 25
minutes) and a full tier (per commit batch, about 2.25-2.75 hours; its
smbtorture list adds `smb2.lease`, `smb2.durable-open`, `smb2.durable-v2-open`
and `smb2.oplock`, about 14 minutes on NetBSD 4).
`python -m tests.samba.check --tier quick|full --out DIR --build` runs one:
`vm_build.py` builds the three lanes on the VM, `swap_smbd.py` runs the
built smbd on a device without deploying (quick) or the full tier deploys,
and each device then runs the regression drivers from RAM, doctor,
`dir_device.py`, `growth_device.py` (both with `--quick` in the quick
tier), `srvsvc_device.py`, in the full tier also `durable_device.py` and
`links_device.py`, and
`torture.py`, which runs smbtorture in Docker and reports only failures
missing from `smbtorture/known_failures.txt`. Every `*_device.py` tool runs on a Mac against
a device and needs that device's lock row; `cut_device.py` is the one
`check.py` does not run, since it mounts the share on the Mac itself, through
its own proxy: run it by hand after a change to 0072. `stall_clients.py`
is not in either tier: run it by hand after a change to 0074 or to anything a
login waits for. On a device that serves several
shares, `--share6 NAME` or `--share4le NAME` picks the share those suites
test; the drivers and `swap_smbd.py` need no share and use the disk the
runtime runs smbd from. `locks.py` claims and releases
the rows of the shared lock file around each phase.
