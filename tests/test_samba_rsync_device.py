"""tests/samba/rsync_device.py: what it reads from the staged rsyncd.conf, the
device's listing and the client's output, which probes it sends, that it
refuses a probe that could change more than its own names, what it cleans up,
and that a volume without a payload skips the payload checks."""
import re
import shutil
import subprocess

import pytest

from tests.samba import rsync_device as rd

CONF = """port = 873
list = true

[Data]
path = /Volumes/dk2/ShareRoot
use chroot = yes
munge symlinks = no

[My Disk]
path = /Volumes/./dk3
munge symlinks = yes
"""
WHOLE = rd.Module("D", "/Volumes/./dk2")
FOLDER = rd.Module("S", "/Volumes/dk2/ShareRoot")


def rsync_steps(module, probe="p"):
    return [(case, step) for case in rd.cases(module, probe) for step in case.steps if isinstance(step, rd.Rsync)]


def test_modules_are_read_with_their_kind_folder_payload_and_chroot():
    modules = rd.parse_modules(CONF)
    assert [(m.name, m.whole, m.folder, m.payload, m.chroot) for m in modules] == [
        ("Data", False, "/Volumes/dk2/ShareRoot", "/Volumes/dk2/.samba4", "/Volumes/dk2/ShareRoot"),
        ("My Disk", True, "/Volumes/dk3", "/Volumes/dk3/.samba4", "/Volumes"),
    ]


def test_the_global_section_and_globals_before_any_section_are_no_module():
    assert rd.parse_modules("path = /top\n[ Global ]\npath = /x\n[A]\npath=/V/./a\n") == [rd.Module("A", "/V/./a")]
    assert rd.parse_modules("port = 873\n") == []


def test_each_case_gets_its_exit_code_and_output_and_a_cut_off_case_none():
    out = "setup noise\n@@CASE a b\nline1\nline2\n@@RC 3\n@@CASE c\n@@RC 0\n@@CASE cut\npartial\n"
    assert rd.parse_run(out) == {"a b": (3, "line1\nline2"), "c": (0, "")}


def test_a_whole_volume_is_probed_on_every_path_that_reached_the_payload_on_the_devices():
    args = [a for _, step in rsync_steps(WHOLE) for a in step.args if isinstance(a, str)]
    for option in ("--link-dest=../../.samba4", "--copy-dest=../../.samba4", "--compare-dest=../../.samba4",
                   "-yy", "--backup-dir=../../.samba4", "--temp-dir=../../.samba4", "--delay-updates",
                   "--write-devices", "--copy-devices", "-M--log-file=/p-log"):
        assert option in args, option
    urls = [a.path for _, step in rsync_steps(WHOLE) for a in step.args if isinstance(a, rd.Url)]
    for spelling in rd.SPELLINGS:
        assert f"{spelling}/smbd" in urls and f"{spelling}/" in urls, spelling
    assert "p/a/../../.samba4/smbd" in urls


def test_a_folder_module_is_probed_for_leaving_its_folder_and_keeps_its_symlinks():
    names = [case.name for case in rd.cases(FOLDER, "p")]
    assert "cannot pull from outside its folder" in names and "stores uploaded symlinks as they are" in names
    assert not any("munged" in name for name in names)


# A real probe name: it holds an "n", as every one does.
PROBE = "tcrsyncprobe-0a1b2c"


@pytest.mark.parametrize("module", [WHOLE, FOLDER])
@pytest.mark.parametrize("has_payload", [True, False])
def test_every_probe_changes_only_names_of_its_run(module, has_payload):
    for case in rd.cases(module, PROBE, has_payload):
        rd.check_safe(case, PROBE)


@pytest.mark.parametrize("step,reason", [
    (rd.Rsync(("-r", "--delete", "empty/", rd.Url(""))), "dry run"),
    (rd.Rsync(("-r", "--delete", "empty/", rd.Url("other/"))), "dry run"),
    # Every --delete form deletes.
    (rd.Rsync(("-r", "--delete-after", "empty/", rd.Url(""))), "dry run"),
    (rd.Rsync(("-r", "--del", "empty/", rd.Url(""))), "dry run"),
    (rd.Rsync(("-r", "--delete-excluded", "empty/", rd.Url(""))), "dry run"),
    # A cluster holding an "n" is not -n.
    (rd.Rsync(("-a", "--delete", f"-T/{PROBE}/tmp", "empty/", rd.Url(""))), "dry run"),
    (rd.Rsync(("-rnv", "--delete", "empty/", rd.Url(""))), "dry run"),
    # A pull that removes what it sent, from the user's files.
    (rd.Rsync(("-r", "--remove-source-files", rd.Url("Photos/"), "out/")), "removes its sources"),
    (rd.Rsync(("tree/smbd", rd.Url(".samba4/"))), f"{PROBE}-named"),
    (rd.Rsync(("src/smbd", rd.Url("x/"))), f"{PROBE}-named"),
    # A probe-named folder's contents, or its path kept with -R, are not
    # probe-named at the top.
    (rd.Rsync(("-r", f"src/{PROBE}-d/", rd.Url(""))), f"{PROBE}-named"),
    (rd.Rsync(("-R", f"src/{PROBE}-x", rd.Url(""))), f"{PROBE}-named"),
    (rd.Rsync(("-aR", f"src/{PROBE}-x", rd.Url(""))), f"{PROBE}-named"),
    (rd.Rsync(("--relative", f"src/{PROBE}-x", rd.Url(""))), f"{PROBE}-named"),
    # The guard reads rsync steps; a shell step may not reach the module.
    (rd.Shell('rsync -r src/ "$U/"'), "shell step"),
])
def test_a_probe_that_could_delete_or_overwrite_other_names_is_refused(step, reason):
    with pytest.raises(ValueError, match=reason):
        rd.check_safe(rd.Case("bad", "works", (step,)), PROBE)


def test_a_dry_run_or_a_write_inside_the_probe_folder_is_allowed():
    for step in (rd.Rsync(("-rv", "--dry-run", "--delete", "empty/", rd.Url(""))),
                 rd.Rsync(("-r", "-n", "--delete-after", "empty/", rd.Url(""))),
                 rd.Rsync(("-a", "--delete", "tree/", rd.Url(f"{PROBE}/t/"))),
                 rd.Rsync((f"src/{PROBE}-new", rd.Url(".samba4/"))), rd.Rsync((rd.Url("x"), "out/")),
                 rd.Rsync(("-r", "--remove-source-files", rd.Url(f"{PROBE}/t/"), "out/")),
                 # --remove-source-files on a push removes the client's files.
                 rd.Rsync(("--remove-source-files", f"src/{PROBE}-x", rd.Url(f"{PROBE}/"))),
                 # Inside the probe folder a folder's contents and -R are its own.
                 rd.Rsync(("-rR", "tree/", rd.Url(f"{PROBE}/t/"))),
                 rd.Shell("printf 'x\\n' > tree/f1")):
        rd.check_safe(rd.Case("ok", "works", (step,)), PROBE)


def test_an_interrupted_step_counts_as_done_whatever_rsync_returns():
    case = rd.Case("c", "any", (rd.Rsync(("-r", f"src/{PROBE}-big", rd.Url(f"{PROBE}/b7/")), interrupt_after=4),))
    assert rd.render(case) == f'{{ timeout -s INT 4 rsync -r src/{PROBE}-big "$U/{PROBE}/b7/"; true; }}'
    assert subprocess.run(["/bin/sh", "-c", "{ timeout -s INT 1 false; true; }"]).returncode == 0


def test_the_top_delete_is_a_dry_run_limited_to_the_payload_names():
    case = next(c for c in rd.cases(WHOLE, PROBE) if c.name == "a dry-run --delete of the top spares the payload")
    args = case.steps[0].args
    assert "--dry-run" in args and args[-1] == rd.Url("")
    assert [a for a in args if isinstance(a, str) and a.startswith("--filter=")] == list(rd.top_payload_filters())


def matching_rsync():
    """An rsync whose filter matching is the device daemon's (3.x, or macOS's
    openrsync, which matches these filters the same)."""
    path = shutil.which("rsync")
    if not path:
        return None
    version = subprocess.run([path, "--version"], capture_output=True, text=True)
    text = version.stdout + version.stderr
    return path if re.match(r"rsync\s+version\s+3\.", text) or text.startswith("openrsync:") else None


@pytest.mark.skipif(matching_rsync() is None, reason="needs rsync 3.x or openrsync")
@pytest.mark.parametrize("payload", [".samba4", ".Samba4", ".SAMBA4"])
def test_the_top_delete_filters_select_the_payload_in_any_case_and_nothing_else(tmp_path, payload):
    # Without the daemon's rules (a local transfer) the filtered dry run must
    # list the payload for deletion: then on the device only those rules can
    # spare it. A folder an older deploy made keeps its letter case on HFS.
    tree = tmp_path / "tree"
    for name in (payload, ".samba4x", "Photos", "x.samba4"):
        (tree / name).mkdir(parents=True)
        (tree / name / "f").write_text("x")
    (tmp_path / "empty").mkdir()
    out = subprocess.run([matching_rsync(), "-rv", "--dry-run", "--delete", *rd.top_payload_filters(),
                          f"{tmp_path}/empty/", f"{tree}/"], capture_output=True, text=True, check=True, timeout=30).stdout
    deleting = sorted(line.split(" ", 1)[1].rstrip("/") for line in out.splitlines() if line.startswith("deleting "))
    assert deleting == sorted({f"{payload}/f", payload})


def test_without_a_payload_only_the_checks_that_need_one_are_left_out():
    for module in (WHOLE, FOLDER):
        every = rd.cases(module, PROBE)
        kept = rd.cases(module, PROBE, has_payload=False)
        assert [c for c in every if not c.needs_payload] == kept
        assert any(c.needs_payload for c in every)
    whole = [c.name for c in rd.cases(WHOLE, PROBE, has_payload=False)]
    # A client must not make a payload, or reach one through an option, on any volume.
    for name in ("stores uploaded symlinks munged", "refuses --suffix", "cannot push through ..",
                 "refuses --link-dest at the payload", "refuses --backup-dir at the payload",
                 "keeps an interrupted --partial-dir out of the payload", *(f"cannot push into {s!r}" for s in rd.SPELLINGS)):
        assert name in whole, name
    # Reading, listing or deleting it means something only where it is.
    for name in ("lists no payload at the top", "cannot pull through ..", "cannot list the payload through ..",
                 "a dry-run --delete of the top spares the payload", "cannot push through an uploaded symlink",
                 *(f"cannot pull {s!r}" for s in rd.SPELLINGS)):
        assert name not in whole, name
    assert "cannot pull from outside its folder" not in [c.name for c in rd.cases(FOLDER, PROBE, has_payload=False)]


class _Answers:
    """A Remote whose sh() answers with each of these in turn (an exception is raised)."""
    def __init__(self, *answers):
        self.answers = list(answers)

    def sh(self, command, check=True):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_whether_a_volume_holds_a_payload_is_yes_no_or_a_failure():
    assert rd.payload_present(_Answers("yes\n"), WHOLE) is True
    assert rd.payload_present(_Answers("no\n"), WHOLE) is False
    with pytest.raises(RuntimeError, match="could not tell"):
        rd.payload_present(_Answers(""), WHOLE)
    with pytest.raises(OSError):
        rd.payload_present(_Answers(OSError("ssh: connection closed")), WHOLE)


@pytest.mark.parametrize("module,expected", [
    (WHOLE, f"rm -rf /Volumes/dk2/{PROBE}* /Volumes/dk2/.{PROBE}* /Volumes/{PROBE}* /Volumes/.{PROBE}* "
            f"/Volumes/dk2/.samba4/{PROBE}* /Volumes/dk2/.samba4/.{PROBE}*; rmdir /Volumes/dk2/.samba4 2>/dev/null; true"),
    (FOLDER, f"rm -rf /Volumes/dk2/ShareRoot/{PROBE}* /Volumes/dk2/ShareRoot/.{PROBE}* "
             f"/Volumes/dk2/.samba4/{PROBE}* /Volumes/dk2/.samba4/.{PROBE}*; rmdir /Volumes/dk2/.samba4 2>/dev/null; true"),
])
def test_cleanup_removes_only_names_of_this_run(module, expected):
    assert rd.cleanup_command(module, PROBE) == expected


def test_cleanup_quotes_a_module_folder_with_spaces(tmp_path):
    module = rd.Module("My Disk", f"{tmp_path}/./My Disk")
    (tmp_path / "My Disk" / f"{PROBE}" / "t").mkdir(parents=True)
    (tmp_path / "My Disk" / f".{PROBE}-x.AbC123").write_text("partial")
    (tmp_path / "My Disk" / "keep").write_text("user file")
    (tmp_path / "My Disk" / ".samba4").mkdir()
    (tmp_path / "My Disk" / ".samba4" / f"{PROBE}-new").write_text("leaked")
    (tmp_path / "My Disk" / ".samba4" / "smbd").write_text("payload")
    subprocess.run(["/bin/sh", "-c", rd.cleanup_command(module, PROBE)], check=True)
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == [
        "My Disk", "My Disk/.samba4", "My Disk/.samba4/smbd", "My Disk/keep"]


def test_cleanup_removes_a_payload_folder_a_client_made_but_never_a_real_one(tmp_path):
    # Only a client the guard let through could make an empty payload folder
    # on a volume without one; a real payload is never empty.
    module = rd.Module("USB", f"{tmp_path}/./usb")
    (tmp_path / "usb" / ".samba4").mkdir(parents=True)
    (tmp_path / "usb" / ".samba4" / f"{PROBE}-new").write_text("leaked")
    subprocess.run(["/bin/sh", "-c", rd.cleanup_command(module, PROBE)], check=True)
    assert not (tmp_path / "usb" / ".samba4").exists()


def test_a_skipped_check_is_neither_passed_nor_failed(capsys):
    results = rd.Results()
    results.skip("[D] the payload checks", "no payload at /Volumes/dk3/.samba4 to hide")
    assert (results.passed, results.failed, results.skipped) == (0, [], ["[D] the payload checks"])
    assert capsys.readouterr().out == "SKIP [D] the payload checks: no payload at /Volumes/dk3/.samba4 to hide\n"


def test_urls_stay_inside_double_quotes_and_output_checks_follow_the_last_step():
    case = rd.Case("c", "works", (rd.Shell("true"), rd.Rsync(("--list-only", rd.Url('a "b" $x`y`')))),
                   hidden=".samba4", shown=("Trip 4",))
    assert rd.render(case) == (
        'true && out=$(rsync --list-only "$U/a \\"b\\" \\$x\\`y\\`") && '
        '! printf "%s" "$out" | grep -qiE -- \'(^|[ /])\\.samba4(/|$)\' && printf "%s" "$out" | grep -qF -- \'Trip 4\'')


@pytest.mark.parametrize("out,hidden", [
    ("drwxr-xr-x          4,096 2026/11/29 18:00:00 .samba4", False),
    ("deleting .samba4/smbd", False),
    ("deleting .SAMBA4/", False),
    ("drwxr-xr-x          4,096 2026/11/29 18:00:00 foo.samba4x", True),
    ("-rw-r--r--             12 2026/11/29 18:00:00 notes.samba4", True),
    ("drwxr-xr-x          4,096 2026/11/29 18:00:00 ord/.samba4x", True),
])
def test_the_hidden_check_matches_the_name_as_a_whole_path_component(out, hidden):
    # The check runs in the client container's shell; a user file that only
    # contains the payload's name is not the payload.
    case = rd.Case("c", "works", (rd.Rsync(("--list-only", rd.Url(""))),), hidden=".samba4")
    check = rd.render(case).split(" && ", 1)[1]
    result = subprocess.run(["/bin/sh", "-c", f"out={out!r} && {check}"])
    assert (result.returncode == 0) == hidden


def test_the_payload_listing_keeps_what_a_guard_failure_changes():
    text = """/Volumes/dk2/.samba4:
total 9
10 drwxr-xr-x  9 root wheel 306 Nov 29 06:42 .
2 drwxr-xr-x  12 root wheel 400 Nov 29 18:00 ..
11 -rwxr-xr-x  1 root wheel 10318512 Nov 29 06:42 smbd
12 drwxr-xr-x  3 root wheel 102 Nov 29 18:01 logs
13 -rw-r--r--  2 root wheel 60 Nov 29 06:42 rsyncd.conf

/Volumes/dk2/.samba4/private:
total 1
14 drwxr-xr-x  2 root wheel 68 Nov 29 06:42 .
10 drwxr-xr-x  9 root wheel 306 Nov 29 06:42 ..
15 -rw-r--r--  1 root wheel 8192 Nov 29 18:02 xattr.tdb
"""
    assert rd.parse_payload_listing(text).splitlines() == [
        "/Volumes/dk2/.samba4:", "10 9 .", "11 1 smbd 10318512 Nov 29 06:42", "12 3 logs",
        "13 2 rsyncd.conf 60 Nov 29 06:42",
        "/Volumes/dk2/.samba4/private:", "14 2 .", "15 1 xattr.tdb"]


@pytest.mark.parametrize("has_payload", [True, False])
def test_the_client_script_marks_every_case_and_sizes_the_basis_like_the_payloads_smbd(has_payload):
    module = rd.Module("My Disk", "/Volumes/./dk3")
    script = rd.client_script(module, "192.0.2.7", "p", 1234, has_payload)
    assert "U='rsync://192.0.2.7/My Disk'" in script
    assert "head -c 1234 /dev/zero > src/basis/smbd" in script
    assert script.count("@@CASE ") == len(rd.cases(module, "p", has_payload))
    for name in rd.ORDINARY_NAMES:
        assert f"src/ordinary/'{name}'" in script or f"src/ordinary/{name}" in script


def test_listener_families_count_only_wildcard_tcp_listeners_on_the_port():
    fstat = """root rsync 553 4* internet stream tcp 0x0 *:873
root rsync 553 5* internet6 stream tcp 0x0 *:873
root rsync 553 6* internet stream tcp 0x0 192.0.2.1:873 <-> 192.0.2.9:50000
root rsync 553 7* internet stream tcp 0x0 *:8873
"""
    assert rd.listener_families(fstat, 873) == {"IPv4", "IPv6"}
    assert rd.listener_families(fstat.splitlines()[0], 873) == {"IPv4"}
    assert rd.listener_families("root rsync 553 4* internet stream tcp 0x0 192.0.2.1:873\n", 873) == set()


def test_the_ipv6_greeting_goes_to_an_address_the_mac_reaches_without_a_scope():
    ifconfig = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> metric 0 mtu 33188
\tinet6 ::1 prefixlen 128
\tinet6 fe80::1%lo0 prefixlen 64 scopeid 0x3
bridge0: flags=e043<UP,BROADCAST,RUNNING> metric 0 mtu 1500
\tinet6 fe80::82ea:96ff:fee6:5868%bridge0 prefixlen 64 scopeid 0x9
\tinet6 2600:1700:83b7:20f:82ea:96ff:fee6:5868 prefixlen 64 autoconf
"""
    assert rd.routable_ipv6(ifconfig) == "2600:1700:83b7:20f:82ea:96ff:fee6:5868"
    assert rd.routable_ipv6(ifconfig.replace("\tinet6 2600:1700:83b7:20f:82ea:96ff:fee6:5868 prefixlen 64 autoconf\n", "")) is None
    assert rd.routable_ipv6("\tinet6 fd00::40 prefixlen 64\n") == "fd00::40"
