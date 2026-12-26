from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from timecapsulesmb.checks.bonjour import AfpExpectation, BonjourServiceTarget
from timecapsulesmb.checks.models import DOMAIN_COMPUTER, DOMAIN_DEVICE, CheckResult, is_fatal
from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.core.runtime_settings import SettingsSource
from timecapsulesmb.device.probe import (
    AirportAcpReading,
    DeployedVersionProbeResult,
    RuntimeNamingIdentityProbeResult,
)
from timecapsulesmb.device.processes import StuckProcess, listing_complete
from timecapsulesmb.transport.ssh import SshConnection

# How long after its start a device may still be bringing up its disks and
# services.
DOCTOR_STARTUP_WINDOW_SECONDS = 180


@dataclass(frozen=True)
class DoctorBonjourResult:
    instance: str | None
    target: BonjourServiceTarget | None
    service_targets: dict[str, tuple[str, ...]]
    reason: str
    debug_needed: bool
    expected_debug: dict[str, str | None] | None
    discovery_debug: object | None
    addresses: tuple[str, ...] = ()
    # What re-checking this Mac's cached _adisk record did; None when nothing
    # differed from the installed AFP setting.
    adisk_recheck: dict[str, object] | None = None


@dataclass(frozen=True)
class DoctorOptions:
    skip_ssh: bool
    skip_bonjour: bool
    skip_smb: bool


@dataclass(frozen=True)
class DoctorInputs:
    config: AppConfig
    repo_root: Path
    connection: SshConnection | None
    options: DoctorOptions
    # The app's start-of-command read of the device at this connection's
    # address; the password check uses it instead of reading again.
    device_reading: AirportAcpReading | None = None
    # The macOS app's Local Network permission preflight ("allowed", "denied"
    # or "unknown"); None from the CLI, which has no such permission to ask.
    local_network_permission: str | None = None
    # Where this Mac's settings come from, which is where its deploy takes
    # them from: the CLI's .env, or the app's device profile.
    settings_source: SettingsSource = SettingsSource.env()


@dataclass
class DoctorSink:
    on_result: Callable[[CheckResult], None] | None
    debug_fields: dict[str, object] | None
    results: list[CheckResult] = field(default_factory=list)
    section: str = DOMAIN_DEVICE
    # Failure codes of this computer's checks that only repeat a device
    # service the device itself reported down, and that service: such a
    # failure is a SKIP that names the device, not this computer's fault.
    blocked_by_device: dict[str, str] = field(default_factory=dict)
    # Called with a stage name and, when the stage starts a wait, a line for
    # people watching (the CLI prints it; the app shows the stage).
    on_stage: Callable[[str, str | None], None] | None = None
    # This Mac refuses this program's connections to a device that is up
    # (connection.Verdict.REFUSED_HERE). In the app the checks of the device
    # over the network are then skipped; a command leaves out only port 445.
    local_network_blocked: bool = False

    def stage(self, stage: str, detail: str | None = None) -> None:
        if self.on_stage is not None:
            self.on_stage(stage, detail)

    @contextmanager
    def in_section(self, section: str) -> Iterator[None]:
        previous, self.section = self.section, section
        try:
            yield
        finally:
            self.section = previous

    def add(self, result: CheckResult) -> None:
        if result.domain is None:
            result.domain = self.section
        reason = self.blocked_by_device.get(result.details.get("code")) if (
            result.status == "FAIL" and result.domain == DOMAIN_COMPUTER
        ) else None
        if reason is not None:
            result = CheckResult(
                "SKIP",
                f"{result.message}; not counted against this computer: {reason} (see Device)",
                {**result.details, "blocked_by_device": True},
                domain=result.domain,
            )
        self.results.append(result)
        if self.on_result is not None:
            self.on_result(result)

    def told(self, *codes: str) -> bool:
        """Whether a result so far has one of these codes."""
        return any(result.details.get("code") in codes for result in self.results)

    def fatal(self) -> bool:
        return any(is_fatal(result) for result in self.results)

    def result_count(self) -> int:
        return len(self.results)

    def new_results_since(self, index: int) -> list[CheckResult]:
        return self.results[index:]


@dataclass(frozen=True)
class DoctorTarget:
    connection: SshConnection
    host: str
    smb_password: str


@dataclass(frozen=True)
class RemoteAccess:
    ssh_checked: bool
    ssh_ok: bool
    remote_checks_enabled: bool
    active_smb_conf_reason: str
    # Neither SSH nor ACP answered at the saved address (network.check_ssh_login).
    device_unreachable: bool = False


@dataclass(frozen=True)
class ProcessSnapshotState:
    stuck: tuple[StuckProcess, ...] = ()
    # ps did not answer: the device may be out of processes, so doctor starts
    # as few new ones as it can.
    timed_out: bool = False
    # The listing itself, when ps answered.
    snapshot: str | None = None
    # The device could not start ps (held_up.HeldUp): no other check runs.
    cannot_start_programs: bool = False
    # The stuck processes that wait for the disk (processes.disk_io_stalls).
    disk_stalls: tuple[StuckProcess, ...] = ()

    @property
    def complete(self) -> bool:
        """Every process is in the listing: only then does one that is not
        listed, such as a disk check, not run."""
        return self.snapshot is not None and listing_complete(self.snapshot)

    @property
    def smbd_stuck(self) -> bool:
        return any(process.name == "smbd" for process in self.stuck)


@dataclass(frozen=True)
class SmbConfigState:
    text: str | None
    reason: str


@dataclass(frozen=True)
class RuntimeNamingState:
    identity: RuntimeNamingIdentityProbeResult | None


@dataclass(frozen=True)
class DirectSmbState:
    observed_addresses: tuple[str, ...] = ()
    testable_addresses: tuple[str, ...] = ()
    reachable_addresses: tuple[str, ...] = ()
    # (address, this host's source address) for each route the kernel chose.
    route_sources: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class StepDecision:
    stop: bool = False
    # The device is about to go down (a restart under way): a stop reads
    # nothing more from it.
    restarting: bool = False


@dataclass(frozen=True)
class DeployedVersionDecision(StepDecision):
    # The device's installed version and settings; None when not read.
    version: DeployedVersionProbeResult | None = None

    @property
    def installed(self) -> dict[str, str]:
        return self.version.installed if self.version is not None else {}


@dataclass(frozen=True)
class DoctorSettingsState:
    """What doctor concluded about this Mac's settings and the device's, for
    the checks after it: what the device's _adisk record should say about
    AFP (None: not judged). The settings that differ from the installed ones
    are the step's warning and its settings_not_applied debug field."""
    afp: AfpExpectation | None
