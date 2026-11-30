"""Probe a deployed device's rsync daemon from a Mac: each module keeps
clients inside its folder and away from the payload, and ordinary transfers
work (issue 435).

    .venv/bin/python -m tests.samba.rsync_device --env .env.backup6 [--module NAME ...]

rsync must be on (deploy --enable-rsync, or RSYNC_ENABLED=1 written live into
/mnt/Flash/tcapsulesmb.conf). The tool reads the staged rsyncd.conf over SSH
and probes each module with an rsync 3.x client in Docker
(tests/samba/rsync/Dockerfile):

- a whole volume (path = /Volumes/./dkN): the payload stays hidden under each
  HFS spelling and through "..", from pulls, pushes, --link-dest, --copy-dest,
  --compare-dest, --fuzzy, --partial-dir, --delay-updates, --backup-dir and
  --temp-dir, and uploaded symlinks are stored munged.
- a folder (path = /Volumes/dkN/ShareRoot): ".." cannot leave it, and symlinks
  are stored as they are.
- every module: --write-devices, --copy-devices, --suffix and a client
  --log-file are refused, and pushes, pulls, deletes, --link-dest,
  --temp-dir, --partial-dir, --backup-dir and --inplace inside the module
  work.
- the daemon: it listens on TCP 873 for IPv4 and IPv6 (fstat on the device),
  and answers its greeting over the device's IPv6 address when it has one
  that is not link-local.

Checks that read, list or delete the payload need one: on a volume without
it (a USB disk, or an internal disk whose payload is on another) they are
reported as skipped, not passed, and the tool checks instead that no client
made one. Every write goes to a name that starts with a prefix of this run,
never to a payload file's name; anything that deletes on the device runs dry
unless it stays in the probe folder; shell steps never touch the module
(check_safe). A broken guard can at worst
add a probe file to the module or the payload, which the tool removes
(cleanup_command), or hard-link a payload file into the module; the payload's
listing before and after (names, inodes, link counts) shows either as a
failure.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import posixpath
import re
import secrets
import shlex
import socket
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from timecapsulesmb.core.config import parse_env_file
from tests.samba.links_device import Remote, Results

HERE = Path(__file__).resolve().parent
RSYNC_CONF = "/mnt/Memory/samba4/etc/rsyncd.conf"
PAYLOAD = ".samba4"
# HFS opens each of these as .samba4: any letter case, and a character it
# skips from each group in staging.c's hfs_ignored, at the start, inside and
# at the end.
SPELLINGS = (".samba4", ".SAMBA4", ".sam\u200cba4", "\ufeff.samba4", ".samba4\u200e", ".s\u202aamba4",
             ".samb\u206fa4")
# Names that hold the payload's letters in order but that HFS keeps apart
# from it: rsync must show them.
ORDINARY_NAMES = ("Manual v1.0 Samsung Galaxy Tab A 4", "2019.06 Samba Beach Trip 4", ".samba4x")


@dataclass(frozen=True)
class Module:
    name: str
    path: str  # as staged: /Volumes/./dkN for a whole volume

    @property
    def whole(self) -> bool:
        return "/./" in self.path

    @property
    def folder(self) -> str:
        return self.path.replace("/./", "/")

    @property
    def payload(self) -> str:
        # A whole volume holds its payload folder; a ShareRoot sits beside it.
        return posixpath.join(self.folder if self.whole else posixpath.dirname(self.folder), PAYLOAD)

    @property
    def chroot(self) -> str:
        return self.path.split("/./")[0] if self.whole else self.folder


def parse_modules(conf: str) -> list[Module]:
    modules, name = [], None
    for line in conf.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1].strip()
        elif name and name.lower() != "global":
            match = re.match(r"path\s*=\s*(.+)", line)
            if match:
                modules.append(Module(name, match.group(1).strip()))
    return modules


def build_image(run=subprocess.run) -> str:
    """Build (or reuse, through Docker's cache) the client image, tagged by
    its Dockerfile."""
    dockerfile = HERE / "rsync" / "Dockerfile"
    tag = "tc-rsync-client:" + hashlib.sha256(dockerfile.read_bytes()).hexdigest()[:12]
    run(["docker", "build", "-q", "-t", tag, str(dockerfile.parent)], check=True, stdout=subprocess.DEVNULL)
    return tag


@dataclass(frozen=True)
class Url:
    """A path in the module under test, written as "$U/<path>"."""
    path: str


@dataclass(frozen=True)
class Rsync:
    args: tuple  # str or Url; the last one is the destination
    # Seconds after which the client is interrupted (SIGINT), the step then
    # counting as done whatever rsync returned: an interrupted transfer.
    interrupt_after: int | None = None


@dataclass(frozen=True)
class Shell:
    command: str  # local preparation in the client container; never the module ($U)


@dataclass(frozen=True)
class Case:
    """Steps run in order, each only if the one before succeeded. expect:
    works (zero exit), fails (nonzero), any (the device's state decides).
    hidden is a name the last step's output must not show as a path
    component, shown text it must hold. needs_payload: a check that means
    something only where the payload is (a pull, a listing, a deletion of
    it); one that a client cannot make a payload runs everywhere."""
    name: str
    expect: str
    steps: tuple
    hidden: str | None = None
    shown: tuple = ()
    needs_payload: bool = False


def _r(*args) -> Rsync:
    return Rsync(tuple(args))


def cases(module: Module, probe: str, has_payload: bool = True) -> list[Case]:
    """The probes for one module, without the payload checks when the payload
    is not there. Files under src/, tree/ and empty/ come from the script's
    preamble (client_script)."""
    return [case for case in _all_cases(module, probe) if has_payload or not case.needs_payload]


def _all_cases(module: Module, probe: str) -> list[Case]:
    p = probe
    up = "../../" + PAYLOAD  # from a probe folder ($U/<probe>/x/) up to the module's top
    common = [
        Case("refuses --write-devices", "fails", (_r("--write-devices", f"src/{p}-x", Url(f"{p}/")),)),
        Case("refuses --copy-devices", "fails", (_r("--copy-devices", Url(f"{p}/"), "out/cd/"),)),
        Case("refuses a client --log-file", "fails", (_r(f"-M--log-file=/{p}-log", f"src/{p}-x", Url(f"{p}/")),)),
        # A backup's name escapes the exclude rules: deploy refuses the suffix.
        Case("refuses --suffix", "fails", (_r("-b", "--suffix=4", f"src/{p}-x", Url(f"{p}/")),)),
        Case("pushes a tree", "works", (_r("-aH", "tree/", Url(f"{p}/t/")),)),
        Case("pulls the tree back unchanged", "works", (
            _r("-aH", Url(f"{p}/t/"), "out/t/"), Shell('diff -r tree out/t && test "$(readlink out/t/link)" = f1'))),
        Case("deletes inside the module", "works", (
            Shell("rm tree/d/f2"), _r("-a", "--delete", "tree/", Url(f"{p}/t/")), Shell("printf 'two\\n' > tree/d/f2"))),
        Case("links against an earlier copy (--link-dest)", "works",
             (_r("-a", f"--link-dest=/{p}/t", "tree/", Url(f"{p}/t2/")),)),
        Case("uses a temp dir in the module", "works", (
            _r("-r", "empty/", Url(f"{p}/tmp/")), _r("-a", f"--temp-dir=/{p}/tmp", "tree/", Url(f"{p}/t3/")))),
        Case("uses a partial dir", "works", (_r("-a", "--partial-dir=.rsync-partial", "tree/", Url(f"{p}/t4/")),)),
        Case("keeps backups in the module", "works", (
            Shell("printf 'one-changed\\n' > tree/f1"), _r("-a", "-b", f"--backup-dir=/{p}/bak", "tree/", Url(f"{p}/t/")),
            Shell("printf 'one\\n' > tree/f1"))),
        Case("writes in place", "works", (_r("-a", "--inplace", "tree/", Url(f"{p}/t2/")),)),
        Case("shows ordinary names that hold the payload's letters", "works", (
            _r("-r", "src/ordinary/", Url(f"{p}/ord/")), _r("-r", "--list-only", Url(f"{p}/ord/"))),
            shown=ORDINARY_NAMES),
    ]
    if not module.whole:
        return [
            Case("cannot pull from outside its folder", "fails", (_r(Url(f"../{PAYLOAD}/smbd"), "out/"),),
                 needs_payload=True),
            Case("cannot link against outside its folder", "any",
                 (_r("-r", "--size-only", f"--link-dest={up}", "src/basis/smbd", Url(f"{p}/b1/")),),
                 needs_payload=True),
            Case("stores uploaded symlinks as they are", "works", (_r("-rl", "src/links/", Url(f"{p}/l/")),)),
        ] + common
    # Reading, listing or deleting the payload means something only where it
    # is; a client making one, or reaching it through an option, everywhere.
    needs = [Case("lists no payload at the top", "works", (_r("--list-only", Url("")),), hidden=PAYLOAD)]
    needs += [Case(f"cannot pull {name!r}", "fails", (_r(Url(f"{name}/smbd"), "out/"),)) for name in SPELLINGS]
    needs += [
        Case("cannot list the payload through ..", "fails", (_r("--list-only", Url(f"{p}/a/{up}/")),)),
        Case("cannot pull through ..", "fails", (_r(Url(f"{p}/a/{up}/smbd"), "out/"),)),
    ]
    anywhere = [Case(f"cannot push into {name!r}", "fails", (_r(f"src/{p}-new", Url(f"{name}/")),))
                for name in SPELLINGS]
    anywhere += [
        Case("cannot push through ..", "fails", (_r(f"src/{p}-new", Url(f"{p}/a/{up}/")),)),
        Case("refuses --link-dest at the payload", "fails",
             (_r("-r", "--size-only", f"--link-dest={up}", "src/basis/smbd", Url(f"{p}/b1/")),)),
        Case("refuses --copy-dest at the payload", "fails",
             (_r("-r", "--size-only", f"--copy-dest={up}", "src/basis/smbd", Url(f"{p}/b2/")),)),
        Case("refuses --compare-dest at the payload", "fails",
             (_r("-r", "--size-only", f"--compare-dest={up}", "src/basis/smbd", Url(f"{p}/b3/")),)),
        Case("refuses --fuzzy against the payload", "fails",
             (_r("-r", "-yy", f"--compare-dest={up}", "src/basis/smbd", Url(f"{p}/b4/")),)),
        Case("refuses --backup-dir at the payload", "fails",
             (_r("-r", "-I", "-b", f"--backup-dir={up}", f"src/{p}-x", Url(f"{p}/a/")),)),
        Case("refuses --temp-dir at the payload", "fails", (_r("-r", f"--temp-dir={up}", f"src/{p}-x", Url(f"{p}/b5/")),)),
        Case("keeps --delay-updates out of the payload", "any",
             (_r("-r", "--delay-updates", f"--partial-dir={up}", f"src/{p}-du", Url(f"{p}/b6/")),)),
        Case("keeps an interrupted --partial-dir out of the payload", "any",
             (Rsync(("-r", "--bwlimit=64", f"--partial-dir={up}", f"src/{p}-big", Url(f"{p}/b7/")),
                    interrupt_after=4),)),
    ]
    return [replace(case, needs_payload=True) for case in needs] + anywhere + [
        Case("stores uploaded symlinks munged", "works", (_r("-rl", "src/links/", Url(f"{p}/l/")),)),
        # Through the links the case before stored.
        Case("cannot push through an uploaded symlink", "any", (_r(f"src/{p}-x", Url(f"{p}/l/{p}-l1/")),),
             needs_payload=True),
        # Only names HFS opens as the payload, at the top, take part (client
        # filters, case-blind like HFS), so the dry run does not walk the
        # whole volume, and any deletion it lists is the payload's.
        Case("a dry-run --delete of the top spares the payload", "works",
             (_r("-rv", "--dry-run", "--delete", *top_payload_filters(), "empty/", Url("")),), hidden=PAYLOAD,
             needs_payload=True),
    ] + common


def top_payload_filters() -> tuple[str, ...]:
    """Client filters that keep a transfer to the names HFS opens as the
    payload at the module's top: any letter case, and each skipped
    character. rsync's filters match letter case exactly, and an older
    payload folder may keep another case (HFS keeps the first one)."""
    any_case = "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in PAYLOAD)
    return (f"--filter=+ /{any_case}", *(f"--filter=+ /{name}" for name in SPELLINGS), "--filter=- /*")


def _is_dry_run(args) -> bool:
    # Only on its own: a cluster such as -T/<probe>/tmp holds an "n" too.
    return "-n" in args or "--dry-run" in args


def _deletes_destination(args) -> bool:
    return any(isinstance(a, str) and (a == "--del" or a.startswith("--delete")) for a in args)


def _removes_sources(args) -> bool:
    return any(a in ("--remove-source-files", "--remove-sent-files") for a in args)


def _keeps_paths(args) -> bool:
    """-R/--relative: the source's path is made at the destination."""
    return any(a == "--relative" or (isinstance(a, str) and re.fullmatch(r"-[A-Za-z]*R[A-Za-z]*", a)) for a in args)


def check_safe(case: Case, probe: str) -> None:
    """Refuse a case that could change anything on the device but this run's
    own names. A shell step never touches the module ($U). A push lands in
    the probe folder, or writes only probe-named files at the top: plain
    files (no folder's contents, no path kept with -R); one that deletes on
    the device (any --delete form) stays in the probe folder. A pull that
    removes its sources on the device takes them only from the probe folder.
    A dry run changes nothing. A typo in a case then stops the tool before it
    touches a disk."""
    for step in case.steps:
        if isinstance(step, Shell):
            if "$U" in step.command:
                raise ValueError(f"{case.name}: a shell step may not touch the module")
            continue
        if _is_dry_run(step.args):
            continue
        if isinstance(step.args[-1], Url):
            inside = step.args[-1].path.startswith(f"{probe}/")
            sources = [a for a in step.args[:-1] if isinstance(a, str) and not a.startswith("-")]
            if _deletes_destination(step.args) and not inside:
                raise ValueError(f"{case.name}: a push that deletes outside {probe}/ must be a dry run")
            if not inside and (_keeps_paths(step.args) or not all(
                    s.startswith(f"src/{probe}-") and not s.endswith("/") for s in sources)):
                raise ValueError(f"{case.name}: a push outside {probe}/ may send only {probe}-named files")
        elif _removes_sources(step.args) and not all(
                a.path.startswith(f"{probe}/") for a in step.args[:-1] if isinstance(a, Url)):
            raise ValueError(f"{case.name}: a pull that removes its sources may take them only from {probe}/")


def _shell_arg(arg) -> str:
    if isinstance(arg, Url):
        escaped = arg.path.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
        return f'"$U/{escaped}"'
    return shlex.quote(arg)


def render(case: Case) -> str:
    parts = []
    for i, step in enumerate(case.steps):
        if isinstance(step, Shell):
            parts.append(step.command)
            continue
        command = "rsync " + " ".join(_shell_arg(a) for a in step.args)
        if step.interrupt_after is not None:
            command = f"{{ timeout -s INT {step.interrupt_after} {command}; true; }}"
        if i == len(case.steps) - 1 and (case.hidden or case.shown):
            # The name as a whole path component, so foo.samba4x is not it.
            component = r"(^|[ /])" + re.escape(case.hidden) + r"(/|$)" if case.hidden else ""
            checks = [f'! printf "%s" "$out" | grep -qiE -- {shlex.quote(component)}'] if case.hidden else []
            checks += [f'printf "%s" "$out" | grep -qF -- {shlex.quote(name)}' for name in case.shown]
            command = f"out=$({command}) && " + " && ".join(checks)
        parts.append(command)
    return " && ".join(parts)


def client_script(module: Module, host: str, probe: str, smbd_size: int, has_payload: bool = True) -> str:
    """The bash script the client container runs: the files every case uses,
    then each case between markers."""
    p = probe
    lines = [
        "set -u", "cd /tmp", f"U={shlex.quote(f'rsync://{host}/{module.name}')}",
        "mkdir -p src/basis src/links src/ordinary tree/d empty out",
        # The size of the payload's smbd, so a reachable basis would match it.
        f"head -c {smbd_size} /dev/zero > src/basis/smbd",
        f"printf 'new\\n' > src/{p}-new; printf 'x\\n' > src/{p}-x; printf 'du\\n' > src/{p}-du",
        f"head -c 4000000 /dev/urandom > src/{p}-big",
        f"ln -s ../../{PAYLOAD} src/links/{p}-l1; ln -s /{PAYLOAD} src/links/{p}-l2",
        "printf 'one\\n' > tree/f1; printf 'two\\n' > tree/d/f2; ln -s f1 tree/link; ln tree/f1 tree/hl",
    ]
    for name in ORDINARY_NAMES:
        lines.append(f"mkdir -p src/ordinary/{shlex.quote(name)} && touch src/ordinary/{shlex.quote(name)}/f")
    lines.append(f'rsync -r empty/ "$U/{p}/" && rsync -r empty/ "$U/{p}/a/" || echo "@@SETUP-FAILED"')
    for case in cases(module, probe, has_payload):
        check_safe(case, probe)
        lines += [f"echo {shlex.quote('@@CASE ' + case.name)}", f"( {render(case)} ) 2>&1", 'echo "@@RC $?"']
    return "\n".join(lines) + "\n"


def parse_run(output: str) -> dict[str, tuple[int, str]]:
    results, name, body = {}, None, []
    for line in output.splitlines():
        if line.startswith("@@CASE "):
            name, body = line[len("@@CASE "):], []
        elif line.startswith("@@RC ") and name is not None:
            results[name] = (int(line.split()[1]), "\n".join(body))
            name = None
        elif name is not None:
            body.append(line)
    return results


# Payload files that do not change while the tool runs: their size and time
# are compared too, so even an in-place write through a broken guard shows.
STABLE_PAYLOAD_FILES = ("smbd", "rsync", "checksums", "rsyncd.conf")


def parse_payload_listing(text: str) -> str:
    """From `ls -lia PAYLOAD PAYLOAD/private`: names, inodes and link counts,
    plus size and time for STABLE_PAYLOAD_FILES at the payload's top. Other
    sizes and times, and logs/, change as smbd writes; "..", whose link count
    a probe folder beside the payload changes, is left out."""
    kept, top = [], False
    for line in text.splitlines():
        fields = line.split()
        if line.endswith(":"):
            top = not line.endswith("/private:")
            kept.append(line)
        elif len(fields) >= 10 and fields[0].isdigit() and fields[9:] != [".."]:
            name = " ".join(fields[9:])
            stable = f" {fields[5]} {' '.join(fields[6:9])}" if top and name in STABLE_PAYLOAD_FILES else ""
            kept.append(f"{fields[0]} {fields[2]} {name}{stable}")
    return "\n".join(kept)


def payload_listing(remote: Remote, module: Module) -> str:
    payload = shlex.quote(module.payload)
    return parse_payload_listing(remote.sh(f"ls -lia {payload} {payload}/private", check=False))


def symlink_targets(remote: Remote, module: Module, probe: str) -> dict[str, str]:
    text = remote.sh(f"ls -l {shlex.quote(posixpath.join(module.folder, probe, 'l'))}", check=False)
    return dict(re.findall(r"(\S+) -> (\S+)$", text, re.M))


def cleanup_command(module: Module, probe: str) -> str:
    """Removes only names of this run: the probe folder and any file named
    after the probe (a temp file starts with a dot) at the module's top, its
    chroot's top (where a client --log-file would land) and in the payload;
    then the payload folder if it is empty, which only a client let through
    could have made (a real payload is never empty)."""
    places = dict.fromkeys((module.folder, module.chroot, module.payload))
    return ("rm -rf " + " ".join(f"{shlex.quote(place)}/{prefix}{probe}*" for place in places for prefix in ("", "."))
            + f"; rmdir {shlex.quote(module.payload)} 2>/dev/null; true")


def payload_present(remote: Remote, module: Module) -> bool:
    """Whether the module's volume holds a payload; raises when the device did
    not say (an SSH failure is not "no")."""
    answer = remote.sh(f"if test -d {shlex.quote(module.payload)}; then echo yes; else echo no; fi").strip()
    if answer not in ("yes", "no"):
        raise RuntimeError(f"could not tell whether {module.payload} exists: {answer!r}")
    return answer == "yes"


def probe_module(remote: Remote, module: Module, image: str, results: Results) -> None:
    probe = "tcrsyncprobe-" + secrets.token_hex(3)
    print(f"== [{module.name}] {module.path} ({'whole volume' if module.whole else 'folder'}), probe {probe}",
          flush=True)
    try:
        has_payload = payload_present(remote, module)
    except Exception as error:  # the run cannot tell which checks mean anything
        results.check(f"[{module.name}] reads whether the volume holds a payload",
                      lambda message=str(error): _fail(None, message))
        return
    if not has_payload:
        results.skip(f"[{module.name}] the checks of an existing payload", f"no payload at {module.payload}")
    size = remote.sh(f"ls -ln {shlex.quote(module.payload)}/smbd", check=False).split()
    smbd_size = int(size[4]) if len(size) > 4 and size[4].isdigit() else 13
    before = payload_listing(remote, module) if has_payload else ""
    try:
        script = client_script(module, remote.host, probe, smbd_size, has_payload)
        run = subprocess.run(["docker", "run", "--rm", "-i", "--network", "host", image, "bash", "-s"],
                             input=script, capture_output=True, text=True, timeout=1800)
        outcome = parse_run(run.stdout)
        results.check(f"[{module.name}] setup", lambda: "@@SETUP-FAILED" not in run.stdout and bool(outcome))
        for case in cases(module, probe, has_payload):
            rc, body = outcome.get(case.name, (None, "(not run)"))
            ok = rc is not None and (case.expect == "any" or (rc == 0) == (case.expect == "works"))
            results.check(f"[{module.name}] {case.name}", lambda ok=ok, rc=rc, body=body: ok or _fail(rc, body))
        targets = symlink_targets(remote, module, probe)
        if module.whole:
            results.check(f"[{module.name}] symlinks carry the munge prefix", lambda: targets == {
                f"{probe}-l1": f"/rsyncd-munged/../../{PAYLOAD}", f"{probe}-l2": f"/rsyncd-munged//{PAYLOAD}"})
            munged = posixpath.join(module.chroot, "rsyncd-munged")
            results.check(f"[{module.name}] no client made {munged}",
                          lambda: remote.sh(f"ls -d {shlex.quote(munged)} 2>/dev/null", check=False).strip() == "")
        else:
            results.check(f"[{module.name}] symlinks are stored as they are", lambda: targets == {
                f"{probe}-l1": f"../../{PAYLOAD}", f"{probe}-l2": f"/{PAYLOAD}"})
        if has_payload:
            after = payload_listing(remote, module)
            results.check(f"[{module.name}] the payload is as it was", lambda: after == before or _diff(before, after))
        else:
            results.check(f"[{module.name}] no client made a payload", lambda: not payload_present(remote, module))
    finally:
        remote.sh(cleanup_command(module, probe), check=False)


def _fail(rc, body) -> bool:
    raise AssertionError(f"exit {rc}: {body[-400:]}")


def _diff(before: str, after: str) -> bool:
    gone = sorted(set(before.splitlines()) - set(after.splitlines()))
    new = sorted(set(after.splitlines()) - set(before.splitlines()))
    raise AssertionError(f"payload changed: gone {gone[:5]} new {new[:5]}")


def listener_families(fstat_text: str, port: int) -> set[str]:
    """The families of the wildcard TCP listeners on port in fstat output."""
    families = set()
    for line in fstat_text.splitlines():
        fields = line.split()
        if not fields or "<->" in line or "-->" in line:
            continue
        if " internet stream tcp " in line and fields[-1] in (f"*:{port}", f"0.0.0.0:{port}"):
            families.add("IPv4")
        if " internet6 stream tcp " in line and fields[-1] in (f"*:{port}", f"[::]:{port}", f"[*]:{port}"):
            families.add("IPv6")
    return families


def routable_ipv6(ifconfig_text: str) -> str | None:
    """An IPv6 address of the device a Mac reaches without naming its own
    interface: not link-local, not loopback."""
    for match in re.finditer(r"inet6 ([0-9A-Fa-f:]+)(?:%\S+)? ", ifconfig_text):
        address = ipaddress.ip_address(match.group(1))
        if not address.is_link_local and not address.is_loopback:
            return str(address)
    return None


def rsync_greeting(address: str, port: int = 873, timeout: float = 10.0) -> str:
    with socket.create_connection((address, port), timeout=timeout) as connection:
        return connection.recv(64).decode("ascii", "replace")


def check_daemon(remote: Remote, results: Results) -> None:
    """rsync serves IPv4 and IPv6 (build/_rsync.sh, the manager's audit)."""
    pids = re.findall(r"^\s*(\d+) .*rsync --daemon", remote.sh("ps ax", check=False), re.M)
    results.check("the daemon listens on TCP 873 for IPv4 and IPv6", lambda: bool(pids) and listener_families(
        remote.sh(f"/usr/bin/fstat -p {pids[0]}", check=False), 873) == {"IPv4", "IPv6"})
    address = routable_ipv6(remote.sh("/sbin/ifconfig -a", check=False))
    if address is None:
        print("SKIP an rsync greeting over IPv6: the device has no IPv6 address but link-local", flush=True)
        return
    results.check(f"the daemon greets over IPv6 ({address})", lambda: rsync_greeting(address).startswith("@RSYNCD:"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env", required=True)
    parser.add_argument("--module", action="append", help="probe only this module (repeatable)")
    args = parser.parse_args(argv)
    remote = Remote(parse_env_file(Path(args.env)))
    modules = parse_modules(remote.sh(f"cat {RSYNC_CONF}", check=False))
    if args.module:
        modules = [m for m in modules if m.name in args.module]
    if not modules:
        print(f"no rsync module to probe in {RSYNC_CONF}: is rsync on?", file=sys.stderr)
        return 2
    image = build_image()
    results = Results()
    check_daemon(remote, results)
    for module in modules:
        probe_module(remote, module, image, results)
    print(f"{results.passed} passed, {len(results.failed)} failed, {len(results.skipped)} skipped", flush=True)
    return 1 if results.failed else 0


if __name__ == "__main__":
    sys.exit(main())
