"""Exercise runner failure propagation without downloading or building Samba."""
import os
import signal
import subprocess
import sys
import time

import pytest

from tests.samba import run
from tests.samba.stall_clients import SMB_CONF


@pytest.mark.parametrize("status", [0, 1, 2, 86, 90])
def test_runner_propagates_test_exit_status(tmp_path, monkeypatch, status):
    binary = tmp_path / "bin/default/source3/modules/fixture"
    binary.parent.mkdir(parents=True)
    binary.write_text(f"#!{sys.executable}\nraise SystemExit({status})\n")
    binary.chmod(0o755)
    monkeypatch.setattr(run, "cases", lambda: iter([("fixture", ())]))
    if status:
        with pytest.raises(subprocess.CalledProcessError) as error:
            run.run_tests(tmp_path)
        assert error.value.returncode == status
    else:
        run.run_tests(tmp_path)


def fixture_driver(tmp_path, monkeypatch, script):
    binary = tmp_path / "bin/default/source3/modules/fixture"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n" + script)
    binary.chmod(0o755)
    monkeypatch.setattr(run, "cases", lambda: iter([("fixture", ())]))


def wait_gone(pid):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(.02)
    pytest.fail(f"driver descendant {pid} outlived its test")


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
@pytest.mark.parametrize("status", [0, 2])
def test_runner_accepts_either_answer_for_a_group_with_no_live_member(tmp_path, monkeypatch, error, status):
    # Linux answers ESRCH; Darwin can answer EPERM just after the reap.
    fixture_driver(tmp_path, monkeypatch, f"exit {status}\n")
    groups = []
    def killpg(pgid, sig):
        groups.append((pgid, sig))
        raise error(1, "no live member")
    monkeypatch.setattr(run.os, "killpg", killpg)
    if status:
        with pytest.raises(subprocess.CalledProcessError) as raised:
            run.run_tests(tmp_path)
        assert raised.value.returncode == status
    else:
        run.run_tests(tmp_path)
    assert len(groups) == 1 and groups[0][1] == signal.SIGKILL


@pytest.mark.parametrize("status", [0, 3])
def test_runner_kills_what_a_finished_driver_left_in_its_group(tmp_path, monkeypatch, status):
    fixture_driver(tmp_path, monkeypatch, f'sleep 30 &\necho $! > "{tmp_path}/child"\nexit {status}\n')
    if status:
        with pytest.raises(subprocess.CalledProcessError):
            run.run_tests(tmp_path)
    else:
        run.run_tests(tmp_path)
    wait_gone(int((tmp_path / "child").read_text()))


def test_runner_timeout_kills_the_whole_driver_group(tmp_path, monkeypatch):
    child = tmp_path / "child"
    fixture_driver(tmp_path, monkeypatch, f'sleep 60 &\necho $! > "{child}.new"\nmv "{child}.new" "{child}"\nsleep 3\n')
    def timeout_once_started(_target, _cross_exec):
        # The runner asks after starting the driver; time out only once its
        # child exists, however long a loaded host takes to get there.
        deadline = time.monotonic() + 30
        while not child.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        return .1
    monkeypatch.setattr(run, "case_timeout", timeout_once_started)
    with pytest.raises(subprocess.TimeoutExpired):
        run.run_tests(tmp_path)
    wait_gone(int(child.read_text()))


def test_runner_rejects_missing_test_without_running_later_cases(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "cases", lambda: iter([("missing", ()), ("later", ())]))
    with pytest.raises(FileNotFoundError):
        run.run_tests(tmp_path)


@pytest.mark.parametrize("remote_dir", [None, "/tmp/probes", "/mnt/Memory/probes", "/Volumes/"])
def test_device_execution_rejects_root_and_ram_scratch_before_running(
    tmp_path, monkeypatch, remote_dir
):
    if remote_dir is None:
        monkeypatch.delenv("CROSS_EXEC_REMOTE_DIR", raising=False)
    else:
        monkeypatch.setenv("CROSS_EXEC_REMOTE_DIR", remote_dir)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("unsafe scratch must fail before execution"),
    )

    with pytest.raises(RuntimeError, match="CROSS_EXEC_REMOTE_DIR under /Volumes/"):
        run.run_tests(tmp_path, "cross-exec")


def test_device_execution_uploads_large_native_fixture_once():
    device_cases = list(run.execution_cases(True))
    host_cases = list(run.execution_cases(False))

    assert [item for item in device_cases if item[0] == run.TARGETS[4]] == [
        (run.TARGETS[4], ("all",)),
    ]
    assert [item for item in host_cases if item[0] == run.TARGETS[4]] == [
        *((run.TARGETS[4], (case,)) for case in run.NATIVE_METADATA_CASES),
        (run.TARGETS[4], ("all",)),
    ]
    assert [item for item in device_cases if item[0] == run.TARGETS[5]] == [
        (run.TARGETS[5], ("all",)),
    ]
    assert [item for item in host_cases if item[0] == run.TARGETS[5]] == [
        *((run.TARGETS[5], (case,)) for case in run.XATTR_MIGRATE_CASES),
        (run.TARGETS[5], ("all",)),
    ]
    assert run.case_timeout(run.TARGETS[5], True) == 600  # the memory case's 24 MB database
    assert run.case_timeout(run.TARGETS[5], False) == 60
    assert run.case_timeout(run.TARGETS[4], True) == 180
    assert run.case_timeout(run.TARGETS[9], True) == 180  # time_range's vnode churn on HFS
    assert run.case_timeout(run.TARGETS[3], True) == 60
    assert run.case_timeout(run.TARGETS[4], False) == 25


def test_staged_targets_compile_current_fixtures_and_preserve_existing_rules(tmp_path):
    modules = tmp_path / "source3/modules"
    modules.mkdir(parents=True)
    script = modules / "wscript_build"
    script.write_text("bld.SAMBA3_BINARY('existing', source='existing.c')\n")
    smbd = tmp_path / "source3/smbd"
    smbd.mkdir()
    names = ("smbd_parent_conf_updated", "smbd_parent_sig_hup_handler", "smbd_sig_hup_handler", "smbd_conf_updated")
    bodies = [f"static void {name}(void)\n{{\n    observed += {1 << i};\n}}\n" for i, name in enumerate(names)]
    (smbd / "server.c").write_text("\n".join(bodies[:2]))
    (smbd / "smb2_process.c").write_text("\n".join(bodies[2:]))
    # Each growth caller region sits between unrelated code; its function has an
    # indented inner block, so only the column-0 brace may end the cut.
    regions = []
    for filename, first, last in run.GROWTH_CALLERS:
        region = (first + " /* state */\n};\n\n" if first != last else "") + last + (
            "off_t n)\n{\n\tif (n) {\n\t\treturn tc_file_growth_check(0, n);\n\t}\n\treturn 0;\n}")
        regions.append(region)
        (tmp_path / filename).write_text("static int before;\n\n" + region + "\n\nstatic void after(void)\n{\n}\n")
    # The scavenger hello wait comes with the timeout block above it, and only
    # its own column-0 closing brace ends the cut.
    hello = ("#ifndef SCAVENGER_HELLO_TIMEOUT_SECONDS\n#define SCAVENGER_HELLO_TIMEOUT_SECONDS 30\n#endif\n\n"
             "static bool scavenger_wait_hello(int fd, pid_t pid, struct server_id *child)\n{\n"
             "\tif (fd) {\n\t\treturn false;\n\t}\n\treturn true;\n}")
    # The rescan after an unclean exit (0077) comes with the message it
    # builds, cut from above the hello wait, and the walk ends at its own
    # column-0 brace too.
    message = "struct scavenger_message {\n\tuint64_t open_persistent_id;\n};"
    rescan = ("struct scavenger_rescan_rec {\n\tstruct scavenger_message msg;\n};\n\n"
              "static size_t scavenger_rescan(void)\n{\n\tif (before) {\n\t\treturn;\n\t}\n}")
    # The one-open expiry the walk calls sits between them, alone in its cut.
    cleanup = ("static bool scavenger_cleanup(const struct scavenger_message *msg)\n{\n"
               "\tif (msg) {\n\t\treturn true;\n\t}\n\treturn false;\n}")
    (smbd / "scavenger.c").write_text("static int before;\n\n" + message + "\n\nstatic int between;\n\n" + hello
                                      + "\n\n" + cleanup + "\n\nstatic void timer(void)\n{\n}\n\n"
                                      + rescan + "\n\nstatic void after(void)\n{\n}\n")
    # The brlock cut: the private struct, the parse definition (not its
    # declaration, which comes first), the store, the read, the reconnect
    # steps and the wrapper, each ending at its last function's column-0
    # brace, in the order callers need them, whatever order the file has.
    locking = tmp_path / "source3/locking"
    locking.mkdir()
    lock_struct = "struct byte_range_lock {\n\tunsigned int num_locks;\n};"
    parse_head = ("static bool brl_parse_data(TALLOC_CTX *mem_ctx,\n\t\t\t   struct byte_range_lock *br_lck,\n"
                  "\t\t\t   TDB_DATA data)")
    parse = parse_head + "\n{\n\tif (data.dsize) {\n\t\treturn true;\n\t}\n\treturn false;\n}"
    flush = "static void byte_range_lock_flush(struct byte_range_lock *br_lck)\n{\n}"
    read = ("struct brl_get_locks_readonly_state {\n\tint mem_ctx;\n};\n\n"
            "static void brl_get_locks_readonly_parser(void)\n{\n}\n\n"
            "static struct byte_range_lock *brl_get_locks_readonly_parse(void)\n{\n}")
    reconnect = ("bool brl_reconnect_disconnected(void)\n{\n\tif (1) {\n\t\treturn false;\n\t}\n\treturn true;\n}\n\n"
                 "/* undo */\nvoid brl_drop_reconnected(void)\n{\n}")
    wrapper = ("struct share_mode_do_locked_brl_state {\n\tint cb;\n};\n\n"
               "static void share_mode_do_locked_brl_fn(void)\n{\n}")
    (locking / "brlock.c").write_text(
        "static int before;\n\n" + lock_struct + "\n\n" + reconnect + "\n\n" + parse_head + ";\n\n"
        + "static int brl_traverse_fn(void)\n{\n}\n\n" + flush + "\n\n" + parse + "\n\n" + read
        + "\n\nstruct brl_forall_cb {\n};\n\n" + wrapper + "\n\nNTSTATUS after(void)\n{\n}\n")
    rename = ("static void rename_open_files(void)\n{\n}\n\n"
              "NTSTATUS rename_open_files_below(void)\n{\n    return NT_STATUS_OK;\n}")
    (smbd / "smb2_reply.c").write_text(rename)
    (smbd / "open.c").write_text("void msg_file_was_renamed(void)\n{\n}\n")
    # The reparse tag lookup, alone in its cut, hook included.
    tag = ("NTSTATUS fsctl_get_reparse_tag(struct files_struct *fsp,\n\t\t\t       uint32_t *_reparse_tag)\n{\n"
           "\tif (tc_native_links_reparse_tag(fsp, _reparse_tag)) {\n\t\treturn NT_STATUS_OK;\n\t}\n"
           "\treturn NT_STATUS_OK;\n}")
    (modules / "util_reparse.c").write_text("static int before;\n\n" + tag
                                            + "\n\nNTSTATUS fsctl_set_reparse_point(void)\n{\n}\n")
    util = tmp_path / "lib/util"
    util.mkdir(parents=True)
    conversion = ("struct timespec nt_time_to_unix_timespec_raw(NTTIME nt)\n{\n"
                  "\tstruct timespec ts = { nt, 0 };\n\treturn ts;\n}")
    (util / "time.c").write_text("#define TIME_FIXUP_CONSTANT_INT INT64_C(11644473600)\n" + conversion)
    # 0072's limits, check, walk and decision come with the NBT length macro,
    # which sits far above them; the cut ends at the decision's column-0 brace.
    length = "#define smb2_len(buf) (PVAL(buf,3)|(PVAL(buf,2)<<8)|(PVAL(buf,1)<<16))"
    short_write = ("#define TC_DESYNC_TICK_MS 250\n\nenum tc_short_write {\n\tTC_WRITE_WHOLE,\n};\n\n"
                   "static bool tc_desync_end_now(void)\n{\n\tif (1) {\n\t\treturn 0;\n\t}\n\treturn 1;\n}")
    (smbd / "smb2_server.c").write_text("static int before;\n" + length + "\n\nstatic int between;\n\n"
                                        + short_write + "\n\nstatic void after(void)\n{\n}\n")
    # 0074's wait runs from its tick length to the answer, whose prototype comes
    # first; the state it keeps sits far above, before the unrelated send.
    login_state = ("struct smbd_smb2_session_setup_state {\n\tunsigned previous_ticks;\n};\n\n"
                   "static void smbd_smb2_session_setup_auth_return(struct tevent_req *req);\n\n")
    login_wait = ("#define TC_PREVIOUS_TICK_SECONDS 50\n\nstatic void tick(void)\n{\n}\n\n"
                  "static void smbd_smb2_session_setup_auth_return(struct tevent_req *req)\n{\n"
                  "\tif (req) {\n\t\treturn;\n\t}\n}")
    (smbd / "smb2_sesssetup.c").write_text(
        "static int before;\n\n" + login_state
        + "static struct tevent_req *smbd_smb2_session_setup_send(void)\n{\n}\n\n"
        + login_wait + "\n\nstatic void after(void)\n{\n}\n")
    idle_check = "static bool deadtime_fn(void)\n{\n\tif (1) {\n\t\treturn false;\n\t}\n\treturn true;\n}"
    with (smbd / "smb2_process.c").open("a") as stream:
        stream.write("\n" + idle_check + "\n\nstatic void after(void)\n{\n}\n")
    run.stage(tmp_path)
    run.stage(tmp_path)
    assert (modules / "tc_login_wait.inc").read_text() == login_state + login_wait + "\n"
    assert (modules / "tc_deadtime.inc").read_text() == idle_check + "\n"
    assert (modules / "tc_short_write.inc").read_text() == length + "\n\n" + short_write + "\n"
    assert (modules / "tc_reparse_tag.inc").read_text() == tag + "\n"
    assert (modules / "tc_file_growth_callers.inc").read_text() == "\n\n".join(regions) + "\n"
    assert (modules / "tc_scavenger_hello.inc").read_text() == hello + "\n"
    assert (modules / "tc_scavenger_rescan.inc").read_text() == message + "\n\n" + rescan + "\n"
    assert (modules / "tc_scavenger_cleanup.inc").read_text() == cleanup + "\n"
    assert (modules / "tc_brlock_reconnect.inc").read_text() == "\n\n".join(
        (lock_struct, parse, flush, read, reconnect, wrapper)) + "\n"
    calls = []

    class Builder:
        def SAMBA3_BINARY(self, name, **kwargs):
            calls.append((name, kwargs))

    exec(compile(script.read_text(), str(script), "exec"), {"bld": Builder()})
    assert [name for name, _ in calls] == ["existing", *run.TARGETS]
    for name, arguments in calls[1:]:
        expected_deps = {
            "tc_pthreadpool_sync_test": ["PTHREADPOOL"],
            "tc_streams_xattr_test": ["smbd_base", "HASH_INODE"],
            "tc_native_metadata_test": [
                "smbd_base", "HASH_INODE", "ADOUBLE", "OFFLOAD_TOKEN",
                "STRING_REPLACE", "dbwrap", "xattr_tdb",
            ],
            "tc_xattr_migrate_test": ["smbd_base", "dbwrap", "xattr_tdb"],
            # Includes vfs_catia.c, which maps names through STRING_REPLACE.
            "tc_catia_links_test": ["smbd_base", "STRING_REPLACE"],
            # The *at emulation lives in libreplace; the driver needs nothing else.
            "tc_at_emulation_test": ["replace"],
            # So does the NetBSD 6 fork repair (patch 0070).
            "tc_fork_repair_test": ["replace"],
            # Calls the real srvsvc server code.
            "tc_srvsvc_enum_test": ["smbd_base", "RPC_SRVSVC"],
        }.get(name, ["smbd_base"])
        assert arguments["deps"].split() == expected_deps
        assert arguments["install"] is False
        assert (modules / arguments["source"]).read_bytes() == (run.HERE / (name + ".c")).read_bytes()
    driver = modules / "callbacks.c"
    driver.write_text('static int observed;\n#include "tc_storage_reload_callbacks.inc"\n'
                      'int main(void) {\n' +
                      "".join(f"{name}();\n" for name in names) +
                      "return observed == 15 ? 0 : 1;\n}\n")
    binary = tmp_path / "callbacks"
    subprocess.run(["cc", str(driver), "-o", str(binary)], check=True, capture_output=True)
    subprocess.run([str(binary)], check=True, timeout=5)


def test_host_refuses_existing_directory_before_external_commands(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("must not run external commands for an existing checkout")

    monkeypatch.setattr(subprocess, "run", unexpected)
    monkeypatch.setattr(subprocess, "check_output", unexpected)
    marker = tmp_path / "keep"
    marker.write_text("user data")
    with pytest.raises(FileExistsError):
        run.host(tmp_path, 2, False)
    assert marker.read_text() == "user data"


def build_inputs(root):
    files = {
        "build/_patch_helpers.sh": "patch_apply_series() { :; }\n",
        "build/patches/samba4x/series": "0001-a.patch\n",
        "build/patches/samba4x/0001-a.patch": "--- a\n+++ b\n",
        "build/patches/samba4x/overlay/lib/replace/x.c": "int x;\n",
        "tests/samba/run.py": "# runner\n",
        "tests/samba/targets.py": "# targets\n",
        "tests/samba/tc_a_test.c": "int main(void) { return 0; }\n",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return list(files)


SANITIZED = {"PATH": os.environ["PATH"], "CFLAGS": "-fsanitize=address", "LDFLAGS": "-fsanitize=address"}


def test_host_build_key_follows_every_build_input_and_nothing_else(tmp_path):
    inputs = build_inputs(tmp_path)
    key = run.host_build_key("url", "samba-4.25.0rc2", SANITIZED, tmp_path)
    assert run.host_build_key("url", "samba-4.25.0rc2", SANITIZED, tmp_path) == key
    for name in inputs:
        path = tmp_path / name
        original = path.read_text()
        path.write_text(original + "changed\n")
        assert run.host_build_key("url", "samba-4.25.0rc2", SANITIZED, tmp_path) != key, name
        path.write_text(original)
    assert run.host_build_key("url", "samba-4.25.0rc1", SANITIZED, tmp_path) != key
    assert run.host_build_key("other", "samba-4.25.0rc2", SANITIZED, tmp_path) != key
    # A new overlay file, or a new driver, is an input too.
    (tmp_path / "build/patches/samba4x/overlay/new.c").write_text("int y;\n")
    assert run.host_build_key("url", "samba-4.25.0rc2", SANITIZED, tmp_path) != key
    (tmp_path / "build/patches/samba4x/overlay/new.c").unlink()
    (tmp_path / "tests/samba/tc_b_test.c").write_text("int main(void) { return 1; }\n")
    assert run.host_build_key("url", "samba-4.25.0rc2", SANITIZED, tmp_path) != key
    (tmp_path / "tests/samba/tc_b_test.c").unlink()
    # Documentation and device-only tools are not.
    (tmp_path / "tests/samba/README.md").write_text("notes\n")
    (tmp_path / "tests/samba/dir_device.py").write_text("# device\n")
    (tmp_path / "build/service.sh").write_text("# service\n")
    assert run.host_build_key("url", "samba-4.25.0rc2", SANITIZED, tmp_path) == key


@pytest.mark.parametrize("change", [
    {"CFLAGS": None, "LDFLAGS": None},  # no sanitizers
    {"CFLAGS": "-fsanitize=address -O3"},
    {"CPPFLAGS": "-DNDEBUG"},
    {"LDFLAGS": "-fsanitize=address -static-libasan"},
    {"LINKFLAGS": "-Wl,-z,now"},
    {"CC": "compiler-b"},
])
def test_host_build_key_follows_the_compiler_and_flags_configure_reads(tmp_path, change):
    build_inputs(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("compiler-a", "compiler-b"):
        (bin_dir / name).write_text(f"#!/bin/sh\necho {name}\n")
        (bin_dir / name).chmod(0o755)
    env = {**SANITIZED, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CC": "compiler-a"}
    key = run.host_build_key("url", "ref", env, tmp_path)
    changed = {name: value for name, value in {**env, **change}.items() if value is not None}
    assert run.host_build_key("url", "ref", changed, tmp_path) != key
    # Settings configure does not read, such as the drivers' runtime options, are not inputs.
    assert run.host_build_key("url", "ref", {**env, "ASAN_OPTIONS": "detect_leaks=1"}, tmp_path) == key


def test_host_build_key_without_cc_follows_the_gcc_waf_picks(tmp_path):
    build_inputs(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("gcc", "cc"):
        (bin_dir / name).write_text(f"#!/bin/sh\necho {name} 13\n")
        (bin_dir / name).chmod(0o755)
    env = {**SANITIZED, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    key = run.host_build_key("url", "ref", env, tmp_path)
    (bin_dir / "cc").write_text("#!/bin/sh\necho cc 14\n")
    assert run.host_build_key("url", "ref", env, tmp_path) == key
    (bin_dir / "gcc").write_text("#!/bin/sh\necho gcc 14\n")
    assert run.host_build_key("url", "ref", env, tmp_path) != key


def test_host_build_key_follows_the_compiler_cc_names_not_just_its_name(tmp_path):
    # The same CC string, but a different compiler behind it (an upgrade).
    build_inputs(tmp_path)
    compiler = tmp_path / "bin" / "cc-wrapper"
    compiler.parent.mkdir()
    compiler.write_text("#!/bin/sh\necho gcc 13\n")
    compiler.chmod(0o755)
    env = {**SANITIZED, "CC": f"{compiler} -m64"}
    key = run.host_build_key("url", "ref", env, tmp_path)
    compiler.write_text("#!/bin/sh\necho gcc 14\n")
    assert run.host_build_key("url", "ref", env, tmp_path) != key


class FakeHostBuild:
    """Stands in for the clone/configure/build and the driver run."""

    def __init__(self, monkeypatch, key="first"):
        self.key = key
        self.builds = []
        self.runs = []
        self.fail = False
        self.fail_tests = False
        monkeypatch.setattr(run.subprocess, "check_output", lambda *a, **k: "url\nref\n")
        monkeypatch.setattr(run, "host_build_key", lambda url, ref, env: self.key)
        monkeypatch.setattr(run, "build_host", self.build)
        monkeypatch.setattr(run, "run_host_tests", self.run_tests)

    def build(self, url, ref, source, jobs, env):
        # Every build starts from an empty directory: never on an old tree.
        assert not source.exists()
        self.builds.append(source)
        if self.fail:
            raise subprocess.CalledProcessError(2, ["waf", "build"])
        (source / "bin").mkdir(parents=True)

    def run_tests(self, source, env):
        self.runs.append(source)
        if self.fail_tests:
            raise subprocess.CalledProcessError(86, ["driver"])


@pytest.mark.parametrize("build_only", [False, True])
def test_tree_cache_builds_once_and_obeys_test_mode_while_inputs_match(tmp_path, monkeypatch, build_only):
    fake = FakeHostBuild(monkeypatch)
    cache = tmp_path / "tree"
    run.host(tmp_path / "work1", 8, True, cache, build_only=build_only)
    run.host(tmp_path / "work2", 8, True, cache, build_only=build_only)
    assert fake.builds == [cache / "source"]
    assert fake.runs == ([] if build_only else [cache / "source", cache / "source"])
    assert (cache / "build-key").read_text() == "first"


def test_tree_cache_rebuilds_from_scratch_when_an_input_changes(tmp_path, monkeypatch):
    fake = FakeHostBuild(monkeypatch)
    cache = tmp_path / "tree"
    run.host(tmp_path / "work1", 8, True, cache)
    (cache / "source/stale-object.o").write_text("old")
    fake.key = "second"
    run.host(tmp_path / "work2", 8, True, cache)
    assert fake.builds == [cache / "source", cache / "source"]
    assert not (cache / "source/stale-object.o").exists()
    assert (cache / "build-key").read_text() == "second"
    assert len(fake.runs) == 2


def test_tree_cache_failed_build_runs_nothing_and_is_rebuilt_next_time(tmp_path, monkeypatch):
    fake = FakeHostBuild(monkeypatch)
    cache = tmp_path / "tree"
    fake.fail = True
    with pytest.raises(subprocess.CalledProcessError):
        run.host(tmp_path / "work1", 8, True, cache)
    assert not (cache / "build-key").exists() and fake.runs == []
    fake.fail = False
    run.host(tmp_path / "work2", 8, True, cache)
    assert len(fake.builds) == 2 and fake.runs == [cache / "source"]


def test_without_tree_cache_every_run_builds_its_new_work_directory(tmp_path, monkeypatch):
    fake = FakeHostBuild(monkeypatch)
    run.host(tmp_path / "work1", 8, True)
    run.host(tmp_path / "work2", 8, True)
    assert fake.builds == [tmp_path / "work1/source", tmp_path / "work2/source"]
    assert fake.runs == fake.builds


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("build_only", [False, True])
@pytest.mark.parametrize("failure", [None, "build", "test"])
def test_host_cli_keeps_build_errors_fatal_and_tests_strict_by_default(
    tmp_path, monkeypatch, cached, build_only, failure
):
    fake = FakeHostBuild(monkeypatch)
    fake.fail = failure == "build"
    fake.fail_tests = failure == "test"
    work = tmp_path / "work"
    cache = tmp_path / "cache"
    args = ["run.py", "host", "--work", str(work), "--sanitizers"]
    if cached:
        args += ["--tree-cache", str(cache)]
    if build_only:
        args += ["--build-only"]
    monkeypatch.setattr(sys, "argv", args)

    if failure == "build" or (failure == "test" and not build_only):
        with pytest.raises(subprocess.CalledProcessError) as raised:
            run.main()
        assert raised.value.returncode == (2 if failure == "build" else 86)
    else:
        run.main()

    source = (cache if cached else work) / "source"
    assert fake.builds == [source]
    assert fake.runs == ([] if build_only or failure == "build" else [source])
    if cached:
        assert (cache / "build-key").exists() == (failure != "build")


# Sections 1 and 2 of the series go upstream, so build_host() checks that they
# apply in order to the pristine clone, before the overlay or any later patch.

def _repo_with_patches(tmp_path, series_text, patches):
    repo = tmp_path / "samba"
    repo.mkdir()
    (repo / "file.txt").write_text("one\ntwo\nthree\n")
    for args in (["init", "-q"], ["add", "file.txt"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pristine"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    pdir = tmp_path / "patches"
    pdir.mkdir()
    (pdir / "series").write_text(series_text)
    for name, (old, new) in patches.items():
        (pdir / name).write_text(
            "diff --git a/file.txt b/file.txt\n--- a/file.txt\n+++ b/file.txt\n"
            f"@@ -1,3 +1,3 @@\n one\n-{old}\n+{new}\n three\n")
    return repo, pdir


SERIES = """# header
#
# 1. Fixes to stock Samba.
# a note
0001-first.patch|first
0002-second.patch|second
# 2. Upstream proposals.
0003-third.patch|third
# 3. Build and toolchain.
0004-needs-overlay.patch|not for upstream
"""


def test_stock_sections_are_sections_1_and_2_in_order(tmp_path):
    series = tmp_path / "series"
    series.write_text(SERIES)
    assert run.stock_sections(series) == ["0001-first.patch", "0002-second.patch", "0003-third.patch"]


def test_stock_sections_of_this_series():
    names = run.stock_sections(run.ROOT / "build/patches/samba4x/series")
    assert names[0].startswith("0063-") and names[-1].startswith("0086-")
    assert any(n.startswith("0084-") for n in names) and any(n.startswith("0085-") for n in names)
    assert not any(n.startswith(("0001-", "0038-", "0072-")) for n in names)


def test_check_stock_sections_applies_them_in_order_and_resets(tmp_path):
    # 0002 changes what 0001 wrote; 0004, in section 3, applies to nothing.
    repo, pdir = _repo_with_patches(tmp_path, SERIES, {
        "0001-first.patch": ("two", "2"), "0002-second.patch": ("2", "deux"),
        "0003-third.patch": ("deux", "zwei"), "0004-needs-overlay.patch": ("missing", "x")})
    run.check_stock_sections(repo, pdir)
    staged = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--name-only"],
                            capture_output=True, text=True, check=True).stdout
    assert staged == "" and (repo / "file.txt").read_text() == "one\ntwo\nthree\n"


class RecordedRuns:
    """subprocess.run that records every command, and fails one on request."""

    def __init__(self, monkeypatch, fail_on=None):
        self.commands = []
        self.fail_on = fail_on
        monkeypatch.setattr(run.subprocess, "run", self)

    def __call__(self, command, **_):
        self.commands.append([str(word) for word in command])
        if self.fail_on and self.fail_on in " ".join(self.commands[-1]):
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    def indexes(self, word):
        return [i for i, command in enumerate(self.commands) if word in " ".join(command)]


def test_the_host_build_applies_nothing_until_the_stock_sections_passed(tmp_path, monkeypatch):
    runs = RecordedRuns(monkeypatch)

    def refuse(source):
        raise SystemExit("0002 does not apply")

    monkeypatch.setattr(run, "check_stock_sections", refuse)
    with pytest.raises(SystemExit, match="0002"):
        run.build_host("url", "ref", tmp_path / "source", 2, {})
    assert runs.indexes("git clone") == [0] and not runs.indexes("patch_apply_series")


def test_the_host_build_checks_the_stock_sections_on_the_clone_first(tmp_path, monkeypatch):
    runs = RecordedRuns(monkeypatch)
    checked = []
    monkeypatch.setattr(run, "check_stock_sections",
                        lambda source: checked.append((source, len(runs.commands))))
    monkeypatch.setattr(run, "stage", lambda source: None)
    monkeypatch.setattr(run, "host_flags", lambda source: None)
    source = tmp_path / "source"
    run.build_host("url", "ref", source, 2, {})
    assert checked == [(source, 1)] and runs.indexes("patch_apply_series")[0] == 1


def test_build_stock_builds_the_sections_alone_with_warnings_as_errors(tmp_path, monkeypatch):
    runs = RecordedRuns(monkeypatch)
    pdir = tmp_path / "patches"
    pdir.mkdir()
    (pdir / "series").write_text(SERIES)
    run.build_stock("url", "ref", tmp_path / "source", 3, {}, pdir)
    applied = [command[-1] for command in runs.commands if command[3:4] == ["apply"]]
    assert applied == [str(pdir / name) for name in ("0001-first.patch", "0002-second.patch", "0003-third.patch")]
    configure = next(command for command in runs.commands if command[0] == "./configure")
    assert "--enable-developer" in configure
    assert not [word for word in configure if "pthread" in word]
    assert runs.indexes("--targets=smbd/smbd") == [len(runs.commands) - 1]
    # Only the patches: nothing copies the overlay in.
    assert not [command for command in runs.commands if "overlay" in " ".join(command)]


def test_build_stock_stops_at_a_section_that_does_not_apply(tmp_path, monkeypatch):
    runs = RecordedRuns(monkeypatch, fail_on="0002-second.patch")
    pdir = tmp_path / "patches"
    pdir.mkdir()
    (pdir / "series").write_text(SERIES)
    with pytest.raises(subprocess.CalledProcessError):
        run.build_stock("url", "ref", tmp_path / "source", 3, {}, pdir)
    assert not runs.indexes("./configure")


def test_build_stock_fails_when_the_developer_build_does(tmp_path, monkeypatch):
    RecordedRuns(monkeypatch, fail_on="--targets=smbd/smbd")
    pdir = tmp_path / "patches"
    pdir.mkdir()
    (pdir / "series").write_text(SERIES)
    with pytest.raises(subprocess.CalledProcessError):
        run.build_stock("url", "ref", tmp_path / "source", 3, {}, pdir)


def test_the_stock_cli_starts_from_an_empty_tree(tmp_path, monkeypatch):
    builds = []
    monkeypatch.setattr(run, "samba_source", lambda: ("url", "ref"))
    monkeypatch.setattr(run, "build_stock", lambda url, ref, source, jobs, env: builds.append(
        (url, ref, source.exists(), jobs, env["PYTHONHASHSEED"])))
    work = tmp_path / "work"
    (work / "stock").mkdir(parents=True)
    monkeypatch.setattr(sys, "argv", ["run.py", "stock", "--work", str(work), "--jobs", "4"])
    run.main()
    assert builds == [("url", "ref", False, 4, "1")]


def test_the_smbd_build_has_every_patch_and_the_device_modules_linked_in(tmp_path, monkeypatch):
    runs = RecordedRuns(monkeypatch)
    flagged = []
    monkeypatch.setattr(run, "host_flags", lambda source: flagged.append((source, len(runs.commands))))
    source = tmp_path / "source"

    built = run.build_smbd("url", "ref", source, 3, {})

    [series] = runs.indexes("patch_apply_series")
    [configure] = runs.indexes("./configure")
    [build] = runs.indexes("waf")
    assert runs.indexes("git clone") == [0] and 0 < series < configure < build
    # The flags go into what configure wrote, before anything is compiled.
    assert flagged == [(source, build)]
    [static] = [word for word in runs.commands[configure] if word.startswith("--with-static-modules=")]
    # What stall_clients.py's smb.conf loads must be in the binary.
    served = {f"vfs_{name}" for line in SMB_CONF.splitlines() if line.strip().startswith("vfs objects =")
              for name in line.partition("=")[2].split()}
    assert served and served <= set(static.partition("=")[2].split(","))
    [target] = [word.partition("=")[2] for word in runs.commands[build] if word.startswith("--targets=")]
    assert built == source / "bin/default/source3" / target


def test_the_smbd_cli_leaves_the_binary_in_its_new_work_directory(tmp_path, monkeypatch):
    def build(url, ref, source, jobs, env):
        assert (url, ref, jobs, env["PYTHONHASHSEED"]) == ("url", "ref", 4, "1")
        source.mkdir()
        (source / "smbd").write_bytes(b"built")
        return source / "smbd"

    monkeypatch.setattr(run, "samba_source", lambda: ("url", "ref"))
    monkeypatch.setattr(run, "build_smbd", build)
    work = tmp_path / "work"
    monkeypatch.setattr(sys, "argv", ["run.py", "smbd", "--work", str(work), "--jobs", "4"])
    run.main()
    assert (work / "smbd").read_bytes() == b"built"

    # An old tree would mix with this one.
    with pytest.raises(FileExistsError):
        run.main()


def test_the_smbd_build_stops_when_the_series_does_not_apply(tmp_path, monkeypatch):
    runs = RecordedRuns(monkeypatch, fail_on="patch_apply_series")
    with pytest.raises(subprocess.CalledProcessError):
        run.build_smbd("url", "ref", tmp_path / "source", 3, {})
    assert not runs.indexes("./configure")


def test_check_stock_sections_refuses_one_that_needs_a_later_patch(tmp_path):
    repo, pdir = _repo_with_patches(tmp_path, SERIES, {
        "0001-first.patch": ("two", "2"), "0002-second.patch": ("missing", "x"),
        "0003-third.patch": ("2", "3"), "0004-needs-overlay.patch": ("two", "x")})
    with pytest.raises(SystemExit, match="0002-second.patch"):
        run.check_stock_sections(repo, pdir)
    staged = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--name-only"],
                            capture_output=True, text=True, check=True).stdout
    assert staged == ""
