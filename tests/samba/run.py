"""Build and execute the downstream Samba regression targets.

Host validation owns a disposable checkout. NetBSD builds stage the same C
fixtures into their already-patched source and use their existing toolchain.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
TARGETS = ("tc_pthreadpool_sync_test", "tc_aio_fork_test", "tc_durable_reconnect_test",
           "tc_streams_xattr_test", "tc_native_metadata_test", "tc_xattr_migrate_test", "tc_storage_reload_test",
           "tc_native_links_test", "tc_catia_links_test", "tc_at_emulation_test", "tc_file_growth_test",
           "tc_fork_repair_test", "tc_short_write_test", "tc_srvsvc_enum_test")
MIGRATOR_TARGET = "tc_xattr_hfs_migrate"
SMBD_TARGET = "smbd/smbd"
# Compile the production accept/fork call site as well as the extracted helper.
BUILD_TARGETS = (SMBD_TARGET, *TARGETS, MIGRATOR_TARGET)
AIO_CASES = (
    "read", "short", "empty", "zero", "oversized", "read_error", "pwrite", "append", "fsync",
    "pwrite_error", "append_error", "fsync_error",
    "sync_read", "sync_read_error", "sync_pwrite", "sync_pwrite_error",
    "sync_append", "sync_append_error", "sync_fsync", "sync_fsync_error",
    "queue", "cancel_queued", "cancel_active", "queued_fork_failure", "fsync_past_bound",
    "fork_failure_waits",
    "queue+fast_reply", "cancel_queued+fast_reply", "cancel_active+fast_reply", "queued_fork_failure+fast_reply",
    "teardown", "orphan_error",
    "dispatch_failure", "allocation_failure", "response_failure",
    "limits", "unlimited", "cleanup", "full_buffer", "over_buffer",
    "exit_frames", "exit_frames_debug", "exit_no_frames", "exit_late_frames", "data_page_writes",
)
DURABLE_CASES = (
    "transition", "live", "live_self", "already_disconnected", "client_mismatch",
    "create_mismatch", "owner_mismatch", "not_durable", "database_failure", "v1_reconnect",
    "v1_transition", "rename_open_descendants", "rename_allocation_failure",
    "rename_case_sensitive", "rename_case_sensitive_match", "rename_unicode", "rename_emoji",
    "rename_message", "rename_message_other_share", "rename_message_chdir_failure", "rename_case_only",
    "rename_message_reused_path", "rename_stat_failure",
    "scavenger_hello_sent", "scavenger_hello_exited", "scavenger_hello_half", "scavenger_hello_silent",
    "rescan_dead_owners", "rescan_nothing_dead", "cleanup_dead_owner", "cleanup_live_owner",
    "cleanup_file_id", "cleanup_zero_file_id",
    "brlock_reconnect", "brlock_reconnect_dropped", "brlock_reconnect_foreign",
    "brlock_reconnect_foreign_first",
    "login_waits", "login_released", "login_client_gone", "login_without_timer", "login_idle",
    "disconnect_leases",
)

STREAM_CASES = ("hfs_windows_boundary", "charset_types", "root_delete", "nested_delete", "extent_delete", "missing_primary",
                "missing_path", "invalid_stream", "primary_error", "extent_error", "roundtrip_shrink",
                "shrink_missing", "short_read", "read_error")
NATIVE_METADATA_CASES = (
    "syscall_abi", "native_xattrs", "native_xattr_list", "non_hfs_tdb",
    "finderinfo", "finderinfo_views", "resource_backend", "resource_views", "stream_boundary",
    "refused_rewrite", "link_xattrs", "list_normalization",
)
XATTR_MIGRATE_CASES = (
    "guard", "appledouble", "embedded_xattrs", "resource", "cleanup", "stream_cut", "tdb", "errors", "resume", "scan",
    "orphans", "multi", "oversized", "long_names", "folder_forks", "drop_verified", "skips", "memory", "hfs",
)
NATIVE_LINKS_CASES = ("apple_format", "format_limits", "parse_rejects", "convert_created", "convert_write_only",
                      "convert_refused", "sole_open", "commit_races", "commit_failures", "rollback_races",
                      "metadata", "read_xsym", "write_xsym", "reparse_created", "reparse_refused", "capabilities",
                      "dos_mode", "nofollow_errno")
CATIA_LINKS_CASES = ("catia_links", "dot_space_names", "rename_on_save", "hidden_names")
AT_EMULATION_CASES = ("calls", "absolute", "errors", "flags", "renamed", "rename", "long_paths",
                      "cross_directory", "listing_changes", "fds", "times", "time_range", "time_conversion", "fdopendir")
FILE_GROWTH_CASES = ("unchecked", "stale_size", "fits", "exceeds", "boundary", "not_hfs", "no_volume",
                     "fstat_error", "real_volume", "real_resource_fork", "call_write", "call_pwrite_send",
                     "call_set_filelen", "call_offload")
# The NetBSD 6 fork() repair (patch 0070); "kernel" also checks that the
# NetBSD 4 kernel needs none, and on NetBSD 6 "kernel" and "needscopy" fail
# unless a plain fork() still leaks there, so the other cases test something.
# Skipped where the build does not link it.
FORK_REPAIR_CASES = ("kernel", "bounds", "registry", "regions", "read_after_repair", "nested", "fallback",
                     "free_then_fork", "stack_below", "stack_deep", "needscopy")
# Patch 0072's check for a short macOS WRITE, its frame walk and end decision.
SHORT_WRITE_CASES = ("whole", "short", "several", "keepalive", "false_match", "ids_and_offset",
                     "partial_tail", "end_now", "arriving", "compound", "cap", "read_idle", "feed_replace")
SRVSVC_ENUM_CASES = ("options", "table")
STORAGE_RELOAD_CASES = ("descriptors", "sentinels", "identity", "aio", "callbacks",
                        "root", "root_widen", "root_rename", "root_no_fds", "root_aio", "root_failed", "root_unchanged")


# Where patch 0065 checks HFS growth before any I/O: (file, first line of the
# region, head of the function that ends it). Each region is contiguous.
GROWTH_CALLERS = (
    ("source3/smbd/fileio.c", "static ssize_t real_write_file(", "static ssize_t real_write_file("),
    ("source3/smbd/smb2_aio.c", "struct pwrite_fsync_state {", "ssize_t pwrite_fsync_recv("),
    ("source3/smbd/vfs.c", "int vfs_set_filelen(", "int vfs_set_filelen("),
    ("source3/modules/vfs_default.c", "struct vfswrap_offload_write_state {",
     "static struct tevent_req *vfswrap_offload_write_send("),
)


def cut(text: str, first: str, last: str) -> str:
    """From first up to the end of the function whose head is last (Samba
    style: the body's braces are the only ones in column 0)."""
    start = text.index(first)
    end = text.index("\n}", text.index("\n{", text.index(last, start))) + 2
    return text[start:end]


def stage(source: Path) -> None:
    modules = source / "source3/modules"
    script = modules / "wscript_build"
    marker = "\n# TC_SAMBA_REGRESSION_TARGETS\n"
    original = script.read_text().split(marker)[0]
    for name in TARGETS:
        shutil.copy2(HERE / (name + ".c"), modules / (name + ".c"))
    # Compile the exact static callbacks in this patched tree. Their enclosing
    # server.c main is irrelevant to the routing test and cannot be linked into
    # a second executable; do not maintain copied callback implementations.
    callbacks = []
    for filename, names in {
        "server.c": ("smbd_parent_conf_updated", "smbd_parent_sig_hup_handler"),
        "smb2_process.c": ("smbd_sig_hup_handler", "smbd_conf_updated"),
    }.items():
        text = (source / "source3/smbd" / filename).read_text()
        for name in names:
            head = "static void " + name + "("
            callbacks.append(cut(text, head, head))
    (modules / "tc_storage_reload_callbacks.inc").write_text("\n\n".join(callbacks) + "\n")
    # Likewise the callers tc_file_growth_test drives, so that a hook dropped
    # from them, or moved after their I/O, fails on the host.
    callers = [cut((source / filename).read_text(), first, last) for filename, first, last in GROWTH_CALLERS]
    (modules / "tc_file_growth_callers.inc").write_text("\n\n".join(callers) + "\n")
    # The smbd parent's wait for a scavenger's hello, with its timeout, for
    # tc_durable_reconnect_test (patch 0075).
    scavenger = (source / "source3/smbd/scavenger.c").read_text()
    (modules / "tc_scavenger_hello.inc").write_text(
        cut(scavenger, "#ifndef SCAVENGER_HELLO_TIMEOUT_SECONDS", "static bool scavenger_wait_hello(") + "\n")
    # The walk after an unclean exit (patch 0077) and the message it builds.
    message = scavenger.index("struct scavenger_message {")
    (modules / "tc_scavenger_rescan.inc").write_text(
        scavenger[message:scavenger.index("};", message) + 2] + "\n\n"
        + cut(scavenger, "struct scavenger_rescan_rec {", "static size_t scavenger_rescan(void)") + "\n")
    # The expiry of one open (patch 0077), which the walk calls.
    head = "static bool scavenger_cleanup(const struct scavenger_message *msg)"
    (modules / "tc_scavenger_cleanup.inc").write_text(cut(scavenger, head, head) + "\n")
    # The durable reconnect's byte-range lock steps (patch 0082),
    # with the record parse and store and the locked-record wrapper that owns
    # their br_lck, for tc_durable_reconnect_test. Each piece is in the order
    # its callers need; brl_parse_data()'s definition, not its declaration.
    brlock = (source / "source3/locking/brlock.c").read_text()
    start = brlock.index("struct byte_range_lock {")
    parse = "static bool brl_parse_data(TALLOC_CTX *mem_ctx,\n\t\t\t   struct byte_range_lock *br_lck,\n\t\t\t   TDB_DATA data)\n{"
    (modules / "tc_brlock_reconnect.inc").write_text("\n\n".join((
        brlock[start:brlock.index("\n};", start) + 3],
        cut(brlock, parse, parse),
        cut(brlock, "static void byte_range_lock_flush(", "static void byte_range_lock_flush("),
        cut(brlock, "struct brl_get_locks_readonly_state {", "static struct byte_range_lock *brl_get_locks_readonly_parse("),
        cut(brlock, "bool brl_reconnect_disconnected(", "void brl_drop_reconnected("),
        cut(brlock, "struct share_mode_do_locked_brl_state {", "static void share_mode_do_locked_brl_fn("),
    )) + "\n")
    # A login's wait for the session it names (patch 0074), with the state it
    # keeps, and the idle check that must leave it alone.
    setup = (source / "source3/smbd/smb2_sesssetup.c").read_text()
    start = setup.index("struct smbd_smb2_session_setup_state {")
    (modules / "tc_login_wait.inc").write_text(
        setup[start:setup.index("static struct tevent_req *smbd_smb2_session_setup_send(", start)]
        + cut(setup, "#define TC_PREVIOUS_TICK_SECONDS",
              "static void smbd_smb2_session_setup_auth_return(struct tevent_req *req)\n{") + "\n")
    process = (source / "source3/smbd/smb2_process.c").read_text()
    head = "static bool deadtime_fn("
    (modules / "tc_deadtime.inc").write_text(cut(process, head, head) + "\n")
    # Exercise the real descendant rename and its per-file bookkeeping.
    reply = (source / "source3/smbd/smb2_reply.c").read_text()
    (modules / "tc_rename_open_files.inc").write_text(
        cut(reply, "static void rename_open_files(", "NTSTATUS rename_open_files_below(") + "\n")
    # fsctl_get_reparse_tag() with patch 0045's native link hook in front.
    reparse = (modules / "util_reparse.c").read_text()
    head = "NTSTATUS fsctl_get_reparse_tag("
    (modules / "tc_reparse_tag.inc").write_text(cut(reparse, head, head) + "\n")
    opened = (source / "source3/smbd/open.c").read_text()
    (modules / "tc_rename_message.inc").write_text(
        cut(opened, "void msg_file_was_renamed(", "void msg_file_was_renamed(") + "\n")
    # Compile the production conversion with both signed time_t widths, so
    # the host sanitizer run covers NetBSD 4's overflow paths too.
    time_source = (source / "lib/util/time.c").read_text()
    epoch = next(line for line in time_source.splitlines()
                 if line.startswith("#define TIME_FIXUP_CONSTANT_INT "))
    head = "struct timespec nt_time_to_unix_timespec_raw("
    (modules / "tc_time_conversion.inc").write_text(epoch + "\n" + cut(time_source, head, head) + "\n")
    # Patch 0072's limits, short-WRITE check, frame walk and end decision,
    # with the NBT length macro they use, for tc_short_write_test.
    server = (source / "source3/smbd/smb2_server.c").read_text()
    length = next(line for line in server.splitlines() if line.startswith("#define smb2_len("))
    (modules / "tc_short_write.inc").write_text(
        length + "\n\n" + cut(server, "#define TC_DESYNC_TICK_MS", "static bool tc_desync_end_now(") + "\n")
    script.write_text(original + marker + (HERE / "targets.py").read_text())


def host_flags(source: Path) -> None:
    # Patch 0001 isolates build-time generators from target flags. Supply the
    # Annex K define those real Samba headers require, also for native builds.
    for cache in (source / "bin/c4che").glob("*_cache.py"):
        with cache.open("a") as stream:
            stream.write("HOST_CFLAGS = ['-D__STDC_WANT_LIB_EXT1__=1']\n")
            # Links srvsvc's server code into smbd_base, for tc_srvsvc_enum_test.
            # Serving the pipe also needs the C macro of that name, which only
            # build/_samba4x.sh sets: a host smbd has no embedded srvsvc.
            stream.write("TC_SAMBA4X_EMBEDDED_SRVSVC = True\n")
    (source / "bin/c4che/sambadeps").unlink(missing_ok=True)


def cases():
    yield TARGETS[0], ()
    for case in AIO_CASES:
        yield TARGETS[1], (case,)
    for case in DURABLE_CASES:
        yield TARGETS[2], (case,)
    for case in STREAM_CASES:
        yield TARGETS[3], (case,)
    for case in NATIVE_METADATA_CASES:
        yield TARGETS[4], (case,)
    for case in XATTR_MIGRATE_CASES:
        yield TARGETS[5], (case,)
    for case in STORAGE_RELOAD_CASES:
        yield TARGETS[6], (case,)
    for case in NATIVE_LINKS_CASES:
        yield TARGETS[7], (case,)
    for case in CATIA_LINKS_CASES:
        yield TARGETS[8], (case,)
    for case in AT_EMULATION_CASES:
        yield TARGETS[9], (case,)
    for case in FILE_GROWTH_CASES:
        yield TARGETS[10], (case,)
    for case in FORK_REPAIR_CASES:
        yield TARGETS[11], (case,)
    for case in SHORT_WRITE_CASES:
        yield TARGETS[12], (case,)
    for case in SRVSVC_ENUM_CASES:
        yield TARGETS[13], (case,)


def execution_cases(cross_exec: bool):
    """Upload each large native fixture once on storage-constrained devices."""
    combined_targets = (TARGETS[4], TARGETS[5], TARGETS[6], TARGETS[7], TARGETS[10], TARGETS[13])
    seen: set[str] = set()
    for target, arguments in cases():
        if target in combined_targets:
            if cross_exec:
                if target in seen:
                    continue
                arguments = ("all",)
            seen.add(target)
        yield target, arguments
    if not cross_exec:
        # Also exercise cross-case cleanup/order under sanitizers. Device runs
        # use this same all-in-one form as their sole native invocation.
        for target in combined_targets:
            if target in seen:
                yield target, ("all",)


def case_timeout(target: str, cross_exec: bool) -> int:
    # The migrator's memory case builds a 263,144-row database (about 24 MB)
    # and reads it back several times: about 100 s of NetBSD 4's 110 s "all"
    # run on the data disk, 30 s of NetBSD 6's 33 s, seconds on a host with
    # sanitizers.
    if target == TARGETS[5]:
        return 600 if cross_exec else 60
    # time_range creates 1.5 x kern.maxvnodes files on the device's HFS (about
    # 20,000 on NetBSD 6) to read times back from the catalog.
    if cross_exec and target in {TARGETS[4], TARGETS[9]}:
        return 180
    return 60 if cross_exec else 25


def run_tests(source: Path, cross_exec: str | None = None) -> None:
    """Timeouts kill the whole local test group, including forked AIO workers."""
    if cross_exec is not None:
        remote_dir = os.environ.get("CROSS_EXEC_REMOTE_DIR", "").rstrip("/")
        if not remote_dir.startswith("/Volumes/"):
            raise RuntimeError(
                "device regression tests require CROSS_EXEC_REMOTE_DIR under /Volumes/"
            )
    for target, arguments in execution_cases(cross_exec is not None):
        binary = source / "bin/default/source3/modules" / target
        if cross_exec:
            binary = binary.with_suffix(".stripped")
        if not binary.is_file():
            raise FileNotFoundError(binary)
        command = ([cross_exec] if cross_exec else []) + [str(binary), *arguments]
        print("RUN", target, *arguments, flush=True)
        process = subprocess.Popen(command, start_new_session=True)
        try:
            result = process.wait(timeout=case_timeout(target, cross_exec is not None))
            if result:
                raise subprocess.CalledProcessError(result, command)
        finally:
            # Also collect descendants after an assertion failure in a driver.
            # Darwin can answer EPERM, not ESRCH, for a group with no live
            # member, even just after its only process was reaped. The same
            # rule as tests/processes.py's kill_group, which a plain-script
            # run of this file cannot import.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()


# What configure and waf read from the environment build_host() passes them
# (waflib's c_config add_os_flags, and CC).
HOST_BUILD_ENV = ("CC", "CFLAGS", "CPPFLAGS", "LDFLAGS", "LINKFLAGS")


def host_build_key(url: str, ref: str, env: dict[str, str], root: Path = ROOT) -> str:
    """Everything a host build depends on: the Samba pin, the patch series and
    its overlay, the staged drivers and this script, and the toolchain and
    compiler settings in the build's environment (sanitizers included)."""
    settings = [(name, env.get(name)) for name in HOST_BUILD_ENV]
    digest = hashlib.sha256(repr((url, ref, settings, sys.version)).encode())
    # Without CC, waf's compiler_c tries gcc first on Linux, where this runs.
    for tool in (shlex.split(env.get("CC") or "gcc"), ["ld"]):
        digest.update(subprocess.run([*tool, "--version"], env=env, capture_output=True).stdout)
    here = root / "tests/samba"
    inputs = [root / "build/_patch_helpers.sh", *sorted((root / "build/patches/samba4x").rglob("*")),
              *sorted(here.glob("*.c")), here / "targets.py", here / "run.py"]
    for path in inputs:
        if path.is_file():
            digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def samba_source() -> tuple[str, str]:
    """The build's source pin, including deliberate environment overrides.
    Loading only defaults keeps host tests independent of device credentials."""
    config = str(ROOT / "build/env.sh")
    url, ref = subprocess.check_output(
        ["sh", "-c", '. "$1"; printf "%s\\n%s\\n" "$SAMBA4X_GIT_URL" "$SAMBA4X_GIT_REF"',
         config, config], env=dict(os.environ, TC_ENV_FILE="/dev/null"), text=True,
    ).splitlines()
    return url, ref


def host(work: Path, jobs: int, sanitizers: bool, tree_cache: Path | None = None,
         *, build_only: bool = False) -> None:
    # --work must be a new directory. This command never resets a user's tree.
    work.mkdir(parents=True, exist_ok=False)
    source = work / "source"
    url, ref = samba_source()
    env = dict(os.environ, PYTHONHASHSEED="1", PYTHON=sys.executable)
    if sanitizers:
        flags = "-fsanitize=address,undefined -fno-omit-frame-pointer"
        env.update(CFLAGS=flags, LDFLAGS=flags,
                   ASAN_OPTIONS="detect_leaks=0:exitcode=86",
                   UBSAN_OPTIONS="halt_on_error=1:exitcode=86")
    if tree_cache is None:
        build_host(url, ref, source, jobs, env)
        if not build_only:
            run_host_tests(source, env)
    else:
        # One build kept between runs (the quick tier's Docker volume): a run
        # whose inputs all match reuses it and only runs the drivers; any change
        # rebuilds from a fresh clone. The path stays fixed so that ccache's
        # hashes, which include the build directory, keep matching.
        tree_cache.mkdir(parents=True, exist_ok=True)
        source = tree_cache / "source"
        stamp = tree_cache / "build-key"
        key = host_build_key(url, ref, env)
        with (tree_cache / "lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if source.is_dir() and stamp.is_file() and stamp.read_text() == key:
                print("Reusing the host build of these inputs in", source, flush=True)
            else:
                stamp.unlink(missing_ok=True)
                shutil.rmtree(source, ignore_errors=True)
                build_host(url, ref, source, jobs, env)
                stamp.write_text(key)
            if not build_only:
                run_host_tests(source, env)


def run_host_tests(source: Path, env: dict[str, str]) -> None:
    # Child processes must inherit sanitizer runtime settings as well.
    subprocess.run([sys.executable, "-m", "tests.samba.run", "run", "--source", str(source)],
                   cwd=ROOT, env=env, check=True)


def stock_sections(series: Path) -> list[str]:
    """The patches in the series' sections 1 and 2 (fixes to stock Samba and
    upstream proposals), in series order."""
    names, section = [], 0
    for line in series.read_text().splitlines():
        heading = re.match(r"# (\d+)\. ", line)
        if heading:
            section = int(heading.group(1))
        elif line and not line.startswith("#") and section in (1, 2):
            names.append(line.split("|", 1)[0])
    return names


def check_stock_sections(source: Path, patches: Path = ROOT / "build/patches/samba4x") -> None:
    """Sections 1 and 2 must apply, in order, to pristine Samba without the
    overlay or any later patch: they are what goes upstream (AGENTS.md).
    Applied to source's index only, which is reset afterwards."""
    try:
        for name in stock_sections(patches / "series"):
            result = subprocess.run(["git", "-C", str(source), "apply", "--cached", str(patches / name)],
                                    capture_output=True, text=True)
            if result.returncode != 0:
                raise SystemExit(f"{name} (section 1 or 2) does not apply to pristine Samba after the "
                                 "patches before it:\n" + result.stderr.strip())
    finally:
        subprocess.run(["git", "-C", str(source), "reset", "-q"], check=True)


# configure's options for a host build, apart from which binaries it links.
HOST_OPTIONS = (
    *("--without-" + item for item in (
        "ad-dc", "ads", "ldap", "acl-support", "pam", "json", "libarchive", "winbind",
        "quotas", "utmp", "automount", "dmapi", "gettext", "syslog", "ldb-lmdb")),
    *("--disable-" + item for item in (
        "python", "pthread", "pthreadpool", "tdb-mutex-locking", "cups", "iprint", "avahi")),
    "--bundled-libraries=ALL", "--with-shared-modules=!vfs_snapper")
DEVICE_VFS_MODULES = ("catia", "fruit", "streams_xattr", "acl_xattr", "xattr_tdb", "aio_fork")


def apply_series(source: Path) -> None:
    subprocess.run(["sh", "-c", '. "$1"; patch_apply_series Samba "$2" "$3"', "sh",
                    str(ROOT / "build/_patch_helpers.sh"),
                    str(ROOT / "build/patches/samba4x/series"), str(source)], check=True)


def build_host(url: str, ref: str, source: Path, jobs: int, env: dict[str, str]) -> None:
    subprocess.run(["git", "clone", "--depth", "1", "--branch", ref,
                    url, str(source)], check=True)
    check_stock_sections(source)
    apply_series(source)
    stage(source)
    options = [*HOST_OPTIONS, "--nonshared-binary=" + ",".join(BUILD_TARGETS)]
    subprocess.run(["./configure", *options], cwd=source, env=env, check=True)
    host_flags(source)
    subprocess.run([sys.executable, "buildtools/bin/waf", "build", "-j" + str(jobs),
                    "--targets=" + ",".join(BUILD_TARGETS)], cwd=source, env=env, check=True)


def build_smbd(url: str, ref: str, source: Path, jobs: int, env: dict[str, str]) -> Path:
    """One smbd with the whole patch series and the device's VFS modules linked
    in, to serve real clients (tests/samba/stall_clients.py). build_host()'s
    keeps them as shared modules, whose second copy of Samba's libraries
    cannot serve a share."""
    subprocess.run(["git", "clone", "--depth", "1", "--branch", ref, url, str(source)], check=True)
    apply_series(source)
    options = [*HOST_OPTIONS, "--with-static-modules=" + ",".join("vfs_" + name for name in DEVICE_VFS_MODULES),
               "--nonshared-binary=" + SMBD_TARGET]
    subprocess.run(["./configure", *options], cwd=source, env=env, check=True)
    host_flags(source)
    subprocess.run([sys.executable, "buildtools/bin/waf", "build", "-j" + str(jobs), "--targets=" + SMBD_TARGET],
                   cwd=source, env=env, check=True)
    return source / "bin/default/source3" / SMBD_TARGET


def smbd(work: Path, jobs: int) -> None:
    work.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ, PYTHONHASHSEED="1", PYTHON=sys.executable)
    shutil.copy2(build_smbd(*samba_source(), work / "source", jobs, env), work / "smbd")


def build_stock(url: str, ref: str, source: Path, jobs: int, env: dict[str, str],
                patches: Path = ROOT / "build/patches/samba4x") -> None:
    """Sections 1 and 2 on pristine Samba, alone and on stock's own terms, as
    upstream would build them: no overlay, pthreads on, and --enable-developer,
    whose warnings are errors. check_stock_sections only shows they apply."""
    subprocess.run(["git", "clone", "--depth", "1", "--branch", ref, url, str(source)], check=True)
    for name in stock_sections(patches / "series"):
        subprocess.run(["git", "-C", str(source), "apply", str(patches / name)], check=True)
    options = ["--without-" + item for item in (
        "ad-dc", "ads", "ldap", "acl-support", "pam", "json", "winbind", "quotas", "utmp",
        "automount", "dmapi", "gettext", "syslog", "ldb-lmdb")]
    options += ["--disable-" + item for item in ("python", "cups", "iprint", "avahi")]
    options += ["--enable-developer", "--bundled-libraries=ALL", "--with-shared-modules=!vfs_snapper",
                "--with-static-modules=vfs_xattr_tdb,vfs_streams_xattr,vfs_fruit,vfs_aio_fork",
                "--nonshared-binary=smbd/smbd"]
    subprocess.run(["./configure", *options], cwd=source, env=env, check=True)
    subprocess.run([sys.executable, "buildtools/bin/waf", "build", "-j" + str(jobs), "--targets=smbd/smbd"],
                   cwd=source, env=env, check=True)


def stock(work: Path, jobs: int) -> None:
    url, ref = samba_source()
    shutil.rmtree(work / "stock", ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    build_stock(url, ref, work / "stock", jobs, dict(os.environ, PYTHONHASHSEED="1", PYTHON=sys.executable))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("stage", "run"):
        command = commands.add_parser(name)
        command.add_argument("--source", required=True, type=Path)
        if name == "run":
            command.add_argument("--cross-exec")
    command = commands.add_parser("host")
    command.add_argument("--work", required=True, type=Path)
    command.add_argument("--jobs", default=2, type=int)
    command.add_argument("--sanitizers", action="store_true")
    command.add_argument("--build-only", action="store_true",
                         help="build without running drivers; run them separately with the run subcommand")
    command.add_argument("--tree-cache", type=Path,
                         help="keep the build here and reuse it while its inputs are unchanged")
    for name, text in (("stock", "build sections 1 and 2 alone with --enable-developer"),
                       ("smbd", "build WORK/smbd, one binary with the device's modules, for stall_clients")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--work", required=True, type=Path)
        command.add_argument("--jobs", default=2, type=int)
    args = parser.parse_args()
    if args.command == "stage":
        stage(args.source.resolve())
    elif args.command == "run":
        run_tests(args.source.resolve(), args.cross_exec)
    elif args.command == "stock":
        stock(args.work.resolve(), args.jobs)
    elif args.command == "smbd":
        smbd(args.work.resolve(), args.jobs)
    else:
        host(args.work.resolve(), args.jobs, args.sanitizers,
             args.tree_cache.resolve() if args.tree_cache else None,
             build_only=args.build_only)


if __name__ == "__main__":
    main()
