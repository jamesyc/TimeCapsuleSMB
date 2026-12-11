"""Run the quick or full test tier (AGENTS.md, "Test tiers").

    .venv/bin/python -m tests.samba.check --tier quick --out DIR --build
    .venv/bin/python -m tests.samba.check --tier full --out DIR --build
    .venv/bin/python -m tests.samba.check --tier quick --out DIR --binaries DIR --device 6

Phases, in order, each step's output in DIR/<device>-<step>.log:
  mac      pytest and the host regression run in Docker, in parallel;
  build    (--build) all three lanes on the VM (tests/samba/vm_build.py), into
           DIR/binaries; the full tier also installs smbd and the migrators
           into bin/ and updates the manifest;
  install  quick: swap the built smbd in without deploying
           (tests/samba/swap_smbd.py); full: deploy NetBSD 6, then NetBSD 4;
  devices  per device, the devices in parallel: the regression drivers
           (quick: three of them; full: the whole device plan of
           tests/samba/run.py) from a RAM disk of their own, doctor,
           dir_device, growth_device, srvsvc_device, full only durable_device and
           links_device, then smbtorture (tests/samba/torture.py).

Without --build or --binaries there is nothing new to install or to run the
drivers from, so those steps are skipped and the devices are tested as they
are. On a device that serves several shares, --share6 or --share4le names the
one its suites test; the drivers and the swapped smbd use the disk the
runtime runs smbd from either way. The lock rows are held for each phase that needs them. The quick tier
stops at the first failed phase; the full tier runs everything. A summary
with each step's time ends the run; the exit status is nonzero if any step
failed.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import dataclass, field
import os
from pathlib import Path
import resource
import shlex
import subprocess
import sys
import time
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
ENVS = {"6": ".env.backup6", "4le": ".env.backup4"}
# The quick tier's regression drivers; the full tier runs every one.
QUICK_DRIVERS = ("tc_at_emulation_test", "tc_file_growth_test", "tc_fork_repair_test")
# The drivers run from a RAM disk of their own. /mnt/Memory has 3-5 MB free
# with the runtime installed, less than the largest drivers (9.7 MB), and on
# NetBSD 4 large drivers aborted in talloc when run from the HFS disk and one
# run there stayed in disk wait (tests/samba/README.md). Mounted as boot.sh
# mounts /mnt/Locks: tmpfs on NetBSD 6, mfs on NetBSD 4 (which has no tmpfs;
# mfs sizes are 512-byte sectors). 12 MiB holds the largest driver, one at a
# time; both devices have 256 MiB of RAM.
DRIVER_RAM = "/mnt/TcTests"
DRIVER_RAM_MOUNT = {"6": "/sbin/mount_tmpfs -s 12m tmpfs", "4": "/sbin/mount_mfs -s 24576 swap"}
# tc_xattr_migrate_test makes its off-HFS scratch under /tmp, which on NetBSD 4
# is a nearly full 10 MB RAM disk (its oversized cases failed with ENOSPC):
# point it at the drivers' RAM disk there, UFS like /tmp. NetBSD 6's /tmp has
# room.
DRIVER_ENV = {"6": "", "4": f"TC_MIGRATE_SCRATCH={DRIVER_RAM} "}
# links_device.Remote's limit for one command.
DEVICE_COMMAND_SECONDS = 180
GROWTH_SYNC = ("write:maxfilesize", "write:past-volume", "allowed:hole", "allowed:sequential")


@dataclass
class Step:
    name: str
    device: str | None
    argv: list[str] | None = None
    func: Callable[[Path], bool] | None = None


@dataclass
class Phase:
    name: str
    steps: list[Step]
    parallel: bool = True
    locks: list[str] = field(default_factory=list)
    # The devices phase: each device's steps, run in order, devices in parallel.
    per_device: dict[str, list[Step]] = field(default_factory=dict)


def py(*args: str) -> list[str]:
    return [sys.executable, "-m", *args]


def device_steps(tier: str, lane: str, env: str, out: Path, drivers_from: Path | None,
                 skip: set[str], share: str | None = None) -> list[Step]:
    quick = tier == "quick"
    # The suites that test a share need one named when the device serves several.
    on = ["--env", env, *(["--share", share] if share else [])]
    steps: list[Step] = []
    if drivers_from is not None:
        steps.append(Step("drivers", lane, func=functools.partial(run_drivers, tier, env, lane, drivers_from)))
    steps.append(Step("doctor", lane, py("timecapsulesmb.cli.main", "doctor", "--config", env)))
    steps.append(Step("dir_device", lane, py("tests.samba.dir_device", *on,
                                             *(["--quick"] if quick else ["--record", str(out / f"{lane}-dir.json")]))))
    steps.append(Step("growth_device", lane, py("tests.samba.growth_device", *on, *(["--quick"] if quick else []))))
    steps.append(Step("srvsvc_device", lane, py("tests.samba.srvsvc_device", *on)))
    if not quick:
        steps.append(Step("growth_device_sync", lane, py("tests.samba.growth_device", *on, "--no-aio",
                                                         *[a for case in GROWTH_SYNC for a in ("--case", case)])))
        steps.append(Step("durable_device", lane, py("tests.samba.durable_device", *on)))
        steps.append(Step("links_device", lane, py("tests.samba.links_device", *on)))
    steps.append(Step("smbtorture", lane, py("tests.samba.torture", *on, "--tier", tier,
                                             "--device", lane, "--out", str(out / f"{lane}-smbtorture"))))
    return [step for step in steps if step.name not in skip]


def plan(tier: str, lanes: list[str], envs: dict[str, str], out: Path, build: bool,
         binaries: Path | None, skip: set[str], shares: dict[str, str | None] | None = None) -> list[Phase]:
    from tests.samba.locks import DEVICE_ROWS

    phases = []
    mac = [Step("pytest", None, func=run_pytest), Step("host_regression", None, func=run_host_regression)]
    phases.append(Phase("mac", [s for s in mac if s.name not in skip]))
    if build and "build" not in skip:
        binaries = out / "binaries"
        # The VM password is NetBSD 6's (AGENTS.md). vm_build's default, the
        # checkout's own .env.backup6, does not exist in a worktree.
        phases.append(Phase("build", [Step("vm_build", None, py(
            "tests.samba.vm_build", "--out", str(binaries), "--lanes", "6,4le,4be", "--vm-env", envs["6"],
            *(["--install"] if tier == "full" else [])))], parallel=False, locks=[]))
        # vm_build holds the VM rows itself.
    # A reboot of NetBSD 6 drops NetBSD 4's network, so a full run holds both.
    device_rows = [DEVICE_ROWS[lane] for lane in lanes]
    if tier == "full" and "6" in lanes and DEVICE_ROWS["4le"] not in device_rows:
        device_rows.append(DEVICE_ROWS["4le"])
    if "install" not in skip:
        if tier == "quick" and binaries is not None:
            phases.append(Phase("install", [Step("swap_smbd", lane, py(
                "tests.samba.swap_smbd", "swap", "--env", envs[lane], str(binaries / f"smbd.{lane}")))
                for lane in lanes], locks=device_rows))
        elif tier == "full":
            order = [lane for lane in ("6", "4le") if lane in lanes]
            phases.append(Phase("install", [Step("deploy", lane, py(
                "timecapsulesmb.cli.main", "deploy", "--config", envs[lane], "--debug-logging", "--yes"))
                for lane in order], parallel=False, locks=device_rows))
    phases.append(Phase("devices", [], locks=device_rows,
                        per_device={lane: device_steps(tier, lane, envs[lane], out, binaries, skip,
                                                                (shares or {}).get(lane))
                                    for lane in lanes}))
    return phases


def run_pytest(log: Path) -> bool:
    def limit() -> None:
        # Native children close descriptors up to the soft limit (AGENTS.md).
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
    with log.open("w") as out:
        return subprocess.run(py("pytest", "-n", "auto", "--dist", "worksteal", "-q", "-p", "no:cacheprovider"),
                              cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, preexec_fn=limit).returncode == 0


# The host regression's build dependencies, baked into a local image once (its
# tag follows this text) rather than installed on every run.
HOST_PACKAGES = ("build-essential", "pkg-config", "python3", "git", "bison", "flex", "libparse-yapp-perl",
                 "libgnutls28-dev", "zlib1g-dev", "libpopt-dev", "patch", "rsync", "ccache")
HOST_DOCKERFILE = ("FROM ubuntu:26.04\n"
                   "RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
                   + " ".join(HOST_PACKAGES) + " >/dev/null && rm -rf /var/lib/apt/lists/*\n")
HOST_IMAGE = "tc-samba-host:" + hashlib.sha256(HOST_DOCKERFILE.encode()).hexdigest()[:12]
# The last build, reused while its inputs are unchanged (tests/samba/run.py's
# --tree-cache), and ccache, which keys objects by preprocessed source and
# flags, so a build after a change recompiles only what changed.
HOST_TREE_VOLUME = "tc-samba-host-tree"
HOST_CCACHE_VOLUME = "tc-samba-host-ccache"


def ensure_host_image(out, run=subprocess.run) -> bool:
    if run(["docker", "image", "inspect", HOST_IMAGE], stdout=subprocess.DEVNULL,
           stderr=subprocess.DEVNULL).returncode == 0:
        return True
    return run(["docker", "build", "-t", HOST_IMAGE, "-"], input=HOST_DOCKERFILE.encode(),
               stdout=out, stderr=subprocess.STDOUT).returncode == 0


def run_host_regression(log: Path) -> bool:
    name = f"tc-host-{os.getpid()}"
    script = (
        f"docker rm -f {name} >/dev/null 2>&1; "
        f"docker run -d --name {name} -v {HOST_CCACHE_VOLUME}:/root/.cache/ccache -v {HOST_TREE_VOLUME}:/root/tree "
        "-e CCACHE_DIR=/root/.cache/ccache -e CCACHE_MAXSIZE=5G "
        "-e PATH=/usr/lib/ccache:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "
        f"{HOST_IMAGE} sleep infinity >/dev/null && "
        "tar --exclude=./bin --exclude=./.git --exclude='*.pyc' --exclude=./macos --exclude=./.venv -cf - . | "
        f"docker exec -i {name} sh -c 'mkdir -p /root/repo && tar -xf - -C /root/repo' && "
        f"docker exec {name} sh -c 'cd /root/repo && python3 -m tests.samba.run host --work /root/work "
        "--jobs 8 --sanitizers --tree-cache /root/tree'; rc=$?; "
        f"docker rm -f {name} >/dev/null 2>&1; exit $rc")
    with log.open("wb") as out:
        if not ensure_host_image(out):
            return False
        out.flush()
        return subprocess.run(["sh", "-c", script], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT).returncode == 0


def driver_plan(tier: str) -> dict[str, list[tuple[str, ...]]]:
    """Each driver's invocations in order: tests/samba/run.py's device plan
    (which runs its large drivers once with "all"), the quick tier's drivers
    only."""
    from tests.samba.run import execution_cases

    drivers: dict[str, list[tuple[str, ...]]] = {}
    for target, arguments in execution_cases(cross_exec=True):
        if tier == "full" or target in QUICK_DRIVERS:
            drivers.setdefault(target, []).append(tuple(arguments))
    return drivers


def free_bytes(device, path: str) -> int:
    """Free bytes on path's filesystem; 0 when df's answer cannot be read."""
    lines = device.sh(f"/bin/df -k {path}", check=False).strip().splitlines()
    try:
        return int(lines[-1].split()[3]) * 1024
    except (IndexError, ValueError):
        return 0


def ram_mounted(device) -> bool:
    return any(f" on {DRIVER_RAM} " in line for line in device.sh("/sbin/mount").splitlines())


def mount_driver_ram(device, lane: str) -> None:
    """Mount the drivers' RAM disk, after unmounting one a crashed run left."""
    if ram_mounted(device):
        device.sh(f"/sbin/umount {DRIVER_RAM}")
    device.sh(f"mkdir -p {DRIVER_RAM} && {DRIVER_RAM_MOUNT[lane[0]]} {DRIVER_RAM}")


def unmount_driver_ram(device) -> bool:
    """Unmount and remove the drivers' RAM disk; False if it is still mounted
    (its memory stays taken until someone unmounts it)."""
    if ram_mounted(device):
        device.sh(f"/sbin/umount {DRIVER_RAM}", check=False)
    if ram_mounted(device):
        return False
    device.sh(f"rmdir {DRIVER_RAM}", check=False)
    return True


def run_drivers(tier: str, env: str, lane: str, binaries: Path, log: Path) -> bool:
    """Each driver from the drivers' RAM disk, one at a time, its cases one at
    a time with the working directory and TMPDIR on the data disk."""
    from tests.samba.links_device import Remote
    from tests.samba.run import case_timeout
    from timecapsulesmb.core.config import parse_env_file

    device = Remote(parse_env_file(ROOT / env))
    tmp = f"{device.payload_disk()}/__tc_drivers__"
    failed: list[str] = []
    with log.open("w") as out:
        device.sh(f"rm -rf {tmp} && mkdir -p {tmp}")
        try:
            mount_driver_ram(device, lane)
            for driver, invocations in driver_plan(tier).items():
                data = (binaries / f"{driver}.{lane}").read_bytes()
                free = free_bytes(device, DRIVER_RAM)
                if len(data) > free:
                    out.write(f"== {driver} FAILED: {len(data)} bytes do not fit {DRIVER_RAM} ({free} free)\n")
                    failed.append(driver)
                    continue
                path = f"{DRIVER_RAM}/{driver}"
                try:
                    device.put(path, data)
                    device.sh(f"chmod 755 {path}")
                    for arguments in invocations:
                        name = " ".join((driver, *arguments))
                        # At least the device's usual command limit, longer
                        # where run.py says a driver needs it.
                        text = device.sh(f"cd {tmp} && TMPDIR={tmp} {DRIVER_ENV[lane[0]]}{path} "
                                         f"{shlex.join(arguments)} 2>&1; echo rc=$?", check=False,
                                         timeout=max(DEVICE_COMMAND_SECONDS, case_timeout(driver, True)))
                        out.write(f"== {name}\n{text}")
                        if not text.rstrip().endswith("rc=0"):
                            failed.append(name)
                finally:
                    device.sh(f"rm -f {path}", check=False)
        finally:
            if not unmount_driver_ram(device):
                out.write(f"FAILED: {DRIVER_RAM} is still mounted; unmount it by hand\n")
                failed.append(f"unmount {DRIVER_RAM}")
            device.sh(f"rm -rf {tmp}", check=False)
            out.write(f"{len(failed)} failed: {failed}\n")
    return not failed


@dataclass
class Outcome:
    phase: str
    step: str
    device: str | None
    ok: bool
    seconds: float


def run_step(step: Step, out: Path) -> Outcome:
    log = out / f"{step.device or 'mac'}-{step.name}.log"
    start = time.monotonic()
    if step.func is not None:
        try:
            ok = step.func(log)
        except Exception as error:  # a step that crashes is a failed step
            log.write_text(f"{type(error).__name__}: {error}\n")
            ok = False
    else:
        with log.open("w") as handle:
            ok = subprocess.run(step.argv, cwd=ROOT, stdout=handle, stderr=subprocess.STDOUT,
                                env=dict(os.environ, PYTHONPATH=f"{ROOT}:{ROOT / 'src'}")).returncode == 0
    return Outcome("", step.name, step.device, ok, time.monotonic() - start)


def run_phases(phases: list[Phase], out: Path, stop_on_failure: bool, holder: str,
               runner: Callable[[Step, Path], Outcome] = run_step, locks_cls=None) -> list[Outcome]:
    if locks_cls is None:
        from tests.samba.locks import Locks as locks_cls
    outcomes: list[Outcome] = []
    for phase in phases:
        per_device = phase.per_device
        print(f"== {phase.name}", flush=True)
        with locks_cls(phase.locks, holder, f"check {phase.name}") if phase.locks else contextlib.nullcontext():
            if per_device:
                def device_run(steps: list[Step]) -> list[Outcome]:
                    done = []
                    for step in steps:
                        result = runner(step, out)
                        done.append(result)
                        print(f"   {result.device}:{result.step} {'ok' if result.ok else 'FAILED'} "
                              f"{result.seconds:.0f} s", flush=True)
                    return done
                with ThreadPoolExecutor(len(per_device)) as pool:
                    results = [r for group in pool.map(device_run, per_device.values()) for r in group]
            elif phase.parallel and len(phase.steps) > 1:
                with ThreadPoolExecutor(len(phase.steps)) as pool:
                    results = list(pool.map(lambda s: runner(s, out), phase.steps))
            else:
                results = []
                for step in phase.steps:
                    results.append(runner(step, out))
                    if not results[-1].ok and stop_on_failure:
                        break
        for result in results:
            result.phase = phase.name
            if not per_device:
                print(f"   {result.device or 'mac'}:{result.step} {'ok' if result.ok else 'FAILED'} "
                      f"{result.seconds:.0f} s", flush=True)
        outcomes += results
        if stop_on_failure and not all(r.ok for r in results):
            break
    return outcomes


def describe(phases: list[Phase]) -> str:
    """The plan, for --dry-run."""
    lines = []
    for phase in phases:
        mode = "parallel" if phase.parallel else "in order"
        lines.append(f"{phase.name} ({mode}{'; locks ' + ', '.join(phase.locks) if phase.locks else ''})")
        groups = phase.per_device or {None: phase.steps}
        for device, steps in groups.items():
            for step in steps:
                what = shlex.join(step.argv) if step.argv else f"{getattr(step.func, 'func', step.func).__name__}()"
                lines.append(f"  {step.device or 'mac'}:{step.name}  {what}")
    return "\n".join(lines)


def summary(outcomes: list[Outcome], total: float) -> str:
    lines = [f"{'phase':8} {'device':6} {'step':18} {'result':7} time"]
    for o in outcomes:
        lines.append(f"{o.phase:8} {o.device or 'mac':6} {o.step:18} {'ok' if o.ok else 'FAILED':7} "
                     f"{o.seconds / 60:.1f} min")
    failed = [o for o in outcomes if not o.ok]
    lines.append(f"{len(outcomes) - len(failed)} ok, {len(failed)} failed, {total / 60:.1f} min in all")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tier", choices=("quick", "full"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--device", action="append", choices=tuple(ENVS), help="default: both")
    parser.add_argument("--build", action="store_true", help="build all three lanes on the VM first")
    parser.add_argument("--binaries", type=Path, help="a directory of vm_build outputs to test instead")
    parser.add_argument("--skip", action="append", default=[],
                        help="a step or phase to leave out (e.g. host_regression, smbtorture, install)")
    parser.add_argument("--env6", default=ENVS["6"])
    parser.add_argument("--env4le", default=ENVS["4le"])
    parser.add_argument("--share6", help="the share NetBSD 6's suites test (default: its only share)")
    parser.add_argument("--share4le", help="the share NetBSD 4's suites test (default: its only share)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    args = parser.parse_args()
    if args.build and args.binaries:
        parser.error("--build and --binaries are exclusive")
    from tests.samba.locks import default_holder

    lanes = args.device or ["6", "4le"]
    # The env files live in the main checkout; steps run from the repo root.
    envs = {"6": str(Path(args.env6).resolve()), "4le": str(Path(args.env4le).resolve())}
    phases = plan(args.tier, lanes, envs, args.out, args.build, args.binaries, set(args.skip),
                  {"6": args.share6, "4le": args.share4le})
    if args.dry_run:
        print(describe(phases))
        return 0
    args.out.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    outcomes = run_phases(phases, args.out, args.tier == "quick", default_holder(ROOT))
    print(summary(outcomes, time.monotonic() - start))
    return 0 if outcomes and all(o.ok for o in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
