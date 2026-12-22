"""Whole set-ssh commands against a simulated Mac and device, one of which
may change once, before any connect of the command.

Each rule holds for every start, change and moment. They cover what no single
probe shows: a command that says SSH is off, writes, or suggests an unplug did
so for what was true at some point while it ran.
"""
from __future__ import annotations

import contextlib
import io
import ipaddress
import itertools
import unittest
from dataclasses import astuple, dataclass
from types import SimpleNamespace
from unittest import mock

from timecapsulesmb.checks import connection, home
from timecapsulesmb.checks.connection import SshAnswer
from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
from timecapsulesmb.cli import set_ssh as cli
from timecapsulesmb.integrations.acp import ACPConnectError
from timecapsulesmb.services import acp_ssh, set_ssh
from timecapsulesmb.transport.local import Router

from tests.cli_support import app_config

ROUTER = "aa:00:00:00:00:01"
LAN = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
OTHER_LAN = (LocalInterfaceNetwork("en0", "192.168.50.7", ipaddress.ip_network("192.168.50.0/24")),)
OTHER_ROUTER = "bb:00:00:00:00:09"
REFUSED = "[Errno 61] Connection refused"
TURNED_DOWN = "[Errno 65] No route to host, without looking for the device"
# What a `World.mac` that reaches nothing of the device is.
NOT_REACHED = {"all", "nonet", "away", "alike"}
# More connects and ssh runs than any command makes.
MANY_STEPS = 30


@dataclass(frozen=True)
class World:
    """`ssh`: on, off or hung. `acp`: up, stuck, or gone, which refuses.
    `mac`: ok, "all", 22 or 5009 when it blocks this program there, nonet
    without a network, away on a network with other addresses, or alike on one
    with the device's, where another computer has its address, and SSH."""

    ssh: str = "off"
    acp: str = "up"
    mac: str = "ok"

    def connect(self, port: int) -> str | None:
        if self.mac == "nonet":
            return "[Errno 51] Network is unreachable"
        if self.mac in ("all", str(port)):
            return TURNED_DOWN
        if self.mac == "away":
            return "timed out"
        if self.mac == "alike":
            return None if port == 22 else REFUSED
        if port == 22:
            return {"on": None, "off": REFUSED, "hung": "timed out"}[self.ssh]
        return {"up": None, "stuck": "timed out", "gone": REFUSED}[self.acp]

    def ask_ssh(self) -> SshAnswer:
        # A Mac that blocks one port of this program lets ssh through.
        if self.mac in ("nonet", "all", "away"):
            return SshAnswer.NONE
        if self.mac == "alike":
            return SshAnswer.REACHED
        return {"on": SshAnswer.REACHED, "off": SshAnswer.REFUSED, "hung": SshAnswer.NONE}[self.ssh]

    def place(self) -> NetworkPlace:
        if self.mac == "nonet":
            return NetworkPlace((), ())
        router = OTHER_ROUTER if self.mac in ("away", "alike") else ROUTER
        return NetworkPlace(OTHER_LAN if self.mac == "away" else LAN, (Router("en0", "10.0.0.1", router),))


WORLDS = [World(*parts) for parts in itertools.product(("on", "off", "hung"), ("up", "stuck", "gone"), ("ok", "all", "22", "5009", "nonet", "away", "alike"))]


class Run:
    """One command while `before` becomes `after` once `steps` connects are made."""

    def __init__(self, before: World, after: World, steps: int) -> None:
        self.before, self.after, self.steps = before, after, steps
        self.taken, self.wrote, self.restarted, self.text = 0, False, False, ""

    @property
    def now(self) -> World:
        return self.before if self.taken <= self.steps else self.after

    def step(self) -> World:
        self.taken += 1
        return self.now

    def write(self) -> None:
        if (error := self.step().connect(5009)) is not None:
            raise ACPConnectError(f"Could not connect to ACP on 10.0.0.2:5009: {error}", error=error)
        self.wrote = True


class SetSshWorldTests(unittest.TestCase):
    run_now: Run

    def setUp(self) -> None:
        config = app_config({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_LAN_ROUTER_MAC": ROUTER})
        # Thousands of commands share this install. Avoid walking its artifact
        # manifest and retaining every telemetry event on every simulation.
        telemetry = SimpleNamespace(emit=lambda *_args, **_kwargs: None)

        def connect(_host: str, port: int, _timeout: float = 2.0) -> str | None:
            return self.run_now.step().connect(port)

        def restart(*_args, **_kwargs) -> None:
            self.run_now.restarted = True

        # Once for all runs: patching is most of a run's time. Only names of
        # the modules under test, as a module first imported meanwhile would
        # keep a stub it found in a shared one.
        for target, name, value in (
            (cli, "ensure_install_id", lambda: "test-install"),
            (cli, "TelemetryClient", SimpleNamespace(from_config=lambda _config: telemetry)),
            (connection, "tcp_connect_error", connect), (set_ssh, "tcp_connect_error", connect),
            (connection, "ask_ssh", lambda _host, _seconds: (self.run_now.step().ask_ssh(), "")),
            (connection, "on_a_mac", lambda: True), (connection, "_into_a_vpn", lambda _host: False),
            (home, "read_network_place", lambda: self.run_now.now.place()),
            (acp_ssh, "_record_port_probe_context", lambda *_args: None), (acp_ssh, "set_dbug", lambda *_args, **_kwargs: self.run_now.write()),
            (acp_ssh, "time", SimpleNamespace(sleep=lambda _seconds: None)), (set_ssh, "reboot_to_enable_ssh", restart),
            (set_ssh, "reboot_device", restart), (set_ssh, "disable_ssh_over_ssh", lambda *_args, **_kwargs: None),
            (set_ssh, "storage_service", SimpleNamespace(require_no_in_memory_volumes=lambda *_args: None)),
            (cli, "require_acpd_ready", lambda *_args, **_kwargs: None), (cli, "load_env_config", lambda **_kwargs: config),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def command(self, run: Run, mode: str) -> Run:
        self.run_now, out = run, io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                cli.main([mode])
            except SystemExit as exc:
                out.write(str(exc.code))
        run.text = out.getvalue()
        return run

    @staticmethod
    def broken(run: Run, mode: str, worlds: tuple[World, World]) -> list[str]:
        off = "SSH disabled." in run.text or "already disabled" in run.text
        on = "SSH enabled." in run.text or "already enabled" in run.text
        unplug = "nplug" in run.text
        rules = {
            "says that SSH is off only where it was": not off or run.restarted or "off" in {world.ssh for world in worlds},
            "says that SSH is on only where it was": not on or run.restarted or "on" in {world.ssh for world in worlds},
            "never restarts a device whose SSH was on throughout to turn it on":
                not run.wrote or mode == "--disable" or {world.ssh for world in worlds} != {"on"},
            "with no mode and nobody to ask, leaves SSH that answers nobody alone":
                not run.wrote or mode != "--no-input" or {world.ssh for world in worlds} != {"hung"},
            "never suggests an unplug for a device that was fine throughout":
                not unplug or any(world.acp != "up" or world.ssh == "hung" for world in worlds),
            "never suggests an unplug while this Mac reached nothing": not unplug or {world.mac for world in worlds} - NOT_REACHED != set(),
            "never calls the device silent while this Mac blocks everything":
                {world.mac for world in worlds} != {"all"} or not ("not answering" in run.text or "is stuck" in run.text),
            "writes nothing while this Mac is elsewhere": not run.wrote or {world.mac for world in worlds} - NOT_REACHED != set(),
            "ends": run.taken < MANY_STEPS,
        }
        return [rule for rule, holds in rules.items() if not holds]

    def check_every_world(self, mode: str) -> None:
        broken: dict[str, list[object]] = {}
        # Several devices can look identical behind a firewall. Run the CLI
        # once per sequence of inputs, then check its actions against every
        # underlying device state, including the ones the firewall hid.
        inputs = {w: (w.place(), w.connect(22), w.connect(5009), w.ask_ssh()) for w in WORLDS}
        runs: dict[tuple, Run] = {}
        for before, after in itertools.product(WORLDS, WORLDS):
            if sum(one != other for one, other in zip(astuple(before), astuple(after))) > 1:
                continue
            first, last = inputs[before], inputs[after]
            # The change comes after each connect the command makes, in turn.
            for steps in range(MANY_STEPS):
                key = (first, last, steps if first != last else 0)
                if key not in runs:
                    runs[key] = self.command(Run(before, after, steps), mode)
                run = runs[key]
                worlds = (before, after if run.taken > steps else before)
                for rule in self.broken(run, mode, worlds):
                    broken.setdefault(rule, []).append((before, after, steps, run.text.strip().splitlines()[-4:]))
                if before == after or steps >= run.taken:
                    break
        self.assertEqual({rule: (len(cases), cases[0]) for rule, cases in broken.items()}, {})

    # One test for each mode, so they can run side by side.
    def test_status(self) -> None:
        self.check_every_world("--status")

    def test_disable(self) -> None:
        self.check_every_world("--disable")

    def test_enable(self) -> None:
        self.check_every_world("--enable")

    def test_no_mode_with_nobody_to_ask(self) -> None:
        self.check_every_world("--no-input")

    def test_a_healthy_device_with_ssh_off_gets_it_turned_on(self) -> None:
        run = self.command(Run(World(), World(), 0), "--enable")
        self.assertTrue(run.wrote and run.restarted, run.text)


if __name__ == "__main__":
    unittest.main()
