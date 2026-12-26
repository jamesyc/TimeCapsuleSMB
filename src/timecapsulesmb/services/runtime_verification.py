from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

from timecapsulesmb.checks.home import home_of
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.errors import system_exit_message
from timecapsulesmb.deploy.verify import render_managed_runtime_verification
from timecapsulesmb.core.net import endpoint_host
from timecapsulesmb.device import acpd
from timecapsulesmb.device.diskd import StuckDiskd, handoff_log_fields, stuck_diskd
from timecapsulesmb.device.disk_errors import DiskFailingError, disk_errors_explain, read_install_disk_errors_conn
from timecapsulesmb.device.processes import parse_ps_rows
from timecapsulesmb.device.errors import AcpdQuitError, DeviceError, RsyncNotRunningError
from timecapsulesmb.device.held_up import DeviceHeldUpError, HeldUp, held_up
from timecapsulesmb.device.probe import (
    ACPD_QUIT_STEP,
    MANAGER_NOT_RUNNING_STEP,
    ManagedRuntimeProbeResult,
    ManagerStartupAgeProbeResult,
    RuntimeNamingIdentityProbeResult,
    limit_remote_log_tail,
    probe_managed_runtime_conn,
    probe_manager_startup_age_conn,
    probe_remote_runtime_naming_identity_conn,
    read_runtime_log_tails_conn,
    runtime_payload_problem,
)
from timecapsulesmb.discovery.bonjour import BonjourQuery, BonjourServiceInstance
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.home_wait import HomeWait
from timecapsulesmb.transport import deadline
from timecapsulesmb.transport.ssh import SshConnection

# How long deploy and Activate wait for the runtime. Each must outlast the
# manager's restart of an smbd without listeners (lifecycle.h TC_ROLE_READY_MS).
RUNTIME_ACTIVATION_WAIT_SECONDS = 200
MANAGER_NOT_RUNNING_MESSAGE = "The runtime manager is not running."
# Every check that did not pass timed out: nothing says how the services are.
RUNTIME_NOT_ANSWERED_MESSAGE = (
    "The device did not answer the service checks in time, so it is not known whether file sharing started."
)
RUNTIME_REBOOT_WAIT_SECONDS = 240


def runtime_not_answered(verification: ManagedRuntimeProbeResult) -> bool:
    """Whether no check that failed answered, and smbd's checks did not pass:
    a slow link, a device still starting and a computer off its network look
    the same as services that did not start. Once smbd passed, file sharing
    started, and the checks say what is missing."""
    failures = [step for step in verification.steps
                if step.status in ("fail", "timeout") and step.id != "runtime_timeout"]
    return bool(failures) and not verification.smbd.ready and all(step.status == "timeout" for step in failures)


T = TypeVar("T")

# What the pass under way when the wait ends, and the final ones after it, may
# take beyond it. A single pass can involve many SSH commands, so counting
# passes alone is insufficient.
RUNTIME_FINAL_SECONDS = 60
# What the reads after the result may take, however long the wait for it took:
# on a failure they say why.
RUNTIME_DETAILS_SECONDS = 60


def verify_managed_runtime_ready(
    connection: SshConnection,
    *,
    callbacks: OperationCallbacks | None = None,
    stage: str,
    timeout_seconds: int,
    heading: str,
    failure_message: str,
    probe_runtime: Callable[..., ManagedRuntimeProbeResult] | None = None,
    read_runtime_logs: Callable[[SshConnection], dict[str, object]] | None = None,
    read_disk_errors: Callable[[SshConnection], tuple[str, ...] | None] | None = None,
    read_start_state: Callable[[SshConnection], ManagerStartupAgeProbeResult] | None = None,
    read_processes: Callable[[SshConnection], str] | None = None,
) -> ManagedRuntimeProbeResult:
    callbacks = callbacks or OperationCallbacks()
    if read_processes is None:
        read_processes = acpd.read_processes
    if read_runtime_logs is None:
        read_runtime_logs = read_runtime_log_tails_conn
    if read_disk_errors is None:
        read_disk_errors = read_install_disk_errors_conn
    if read_start_state is None:
        read_start_state = probe_manager_startup_age_conn
    callbacks.stage(stage)
    started = time.monotonic()
    wait = HomeWait(endpoint_host(connection.host), home_of(connection), timeout_seconds, callbacks, stage,
                    password=connection.password, extra=RUNTIME_FINAL_SECONDS)
    try:
        with deadline.limit(wait.limit):
            if probe_runtime is None:
                verification = probe_managed_runtime_conn(connection, timeout_seconds=timeout_seconds, wait=wait)
            else:
                verification = probe_runtime(connection, timeout_seconds=timeout_seconds)
    except Exception as exc:
        callbacks.measurement(
            "runtime_verification",
            stage=stage,
            timeout_sec=timeout_seconds,
            duration_sec=round(time.monotonic() - started, 3),
            result="probe_error",
            error_type=type(exc).__name__,
        )
        raise
    finally:
        wait.clear()
    callbacks.measurement(
        "runtime_verification",
        **_runtime_verification_measurement(
            verification,
            stage=stage,
            timeout_seconds=timeout_seconds,
            duration_seconds=time.monotonic() - started,
        ),
    )
    for line in render_managed_runtime_verification(verification, heading=heading):
        callbacks.message(line)
    disk_errors, listing, manager = None, "", None

    def read(name: str, look: Callable[[], T], otherwise: T) -> T:
        """`look`'s answer. One that fails costs none of the others, and does
        not turn a runtime that is ready into a failure."""
        if wait.left_at is not None:
            # This computer is not on the device's network.
            return otherwise
        try:
            deadline.cap(None)
            return look()
        except Exception as exc:
            callbacks.debug(**{f"{name}_error": system_exit_message(exc)[:200] or "no time left"})
            return otherwise

    # The result is in and shown. These reads have time of their own, as the
    # wait may have used all of its, and the cause a user can act on is first.
    details = HomeWait(wait.host, wait.home, RUNTIME_DETAILS_SECONDS, callbacks, stage)
    with deadline.limit(details.remaining):
        if not verification.ready:
            disk_errors = read("disk_errors", lambda: read_disk_errors(connection), None)
            # NetBSD 4's kernel log often keeps no line of a disk that stopped
            # answering; a process stuck on it says so instead. The listing also
            # shows a device that cannot start a process (device.held_up).
            listing = read("process_listing", lambda: read_processes(connection), "")
            if not any(step.id in (ACPD_QUIT_STEP, MANAGER_NOT_RUNNING_STEP) for step in verification.steps):
                # The manager's disk-owner handoff and the device clock, read once the
                # wait has ended: whether the handoff is what holds file sharing back,
                # and for how long.
                manager = read("manager_after_wait", lambda: read_start_state(connection), None)
        acpd_after_start = read("acpd_after_start", lambda: acpd_after_start_measurement(
            connection, stage, read_start_state,
            quit_confirmed=any(step.id == ACPD_QUIT_STEP for step in verification.steps),
        ), None)
        if acpd_after_start is not None:
            callbacks.measurement("acpd_after_start", **acpd_after_start)
        if verification.ready or verification.samba_ready:
            if acpd_after_start is not None and acpd_after_start["result"] == "quit":
                # Samba started before ACPd quit, so it serves, but nothing else
                # works until the device is unplugged; the next command's check of
                # ACPd refuses it (services.runtime.require_acpd_ready).
                callbacks.message(acpd.acpd_broken_message(acpd.ACPD_QUIT_WHAT, note=acpd.ACPD_QUIT_SERVING_NOTE))
            # File sharing serves, with rsync or without it: Time Machine finds
            # the device through this Mac's copy of its _adisk record either way.
            read("adisk_recheck", lambda: recheck_cached_adisk(connection, callbacks, stage=stage), None)
        if not verification.ready:
            handoff = manager.handoff if manager is not None else None
            if handoff is not None and not handoff.ready:
                callbacks.debug(**read("diskd_handoff", lambda: handoff_pending_details(connection, listing), {}))
            callbacks.debug(**read("remote_runtime_log_tail", lambda: read_runtime_logs(connection), {}))
    if verification.ready:
        return verification
    if disk_errors:
        callbacks.debug(disk_error_lines=list(disk_errors[-5:]))
    held = held_up(listing)
    if held is not None:
        callbacks.debug(**held.fields)
    if handoff is not None:
        callbacks.debug(diskd_handoff=handoff.detail)
    raise runtime_failure_error(verification, failure_message, disk_errors=disk_errors, held=held,
                                stuck=stuck_diskd(listing), manager=manager)


# The processes a pending handoff turns on: Apple's diskd and ACPd, ACPd's
# wcifsfs and wcifsnd, and acp clients (build/native/README.md, F19).
HANDOFF_PROCESSES = frozenset(("diskd", "ACPd", "acp", "wcifsfs", "wcifsnd"))


def handoff_pending_details(connection: SshConnection, listing: str) -> dict[str, object]:
    """What a failure with the disk handoff still pending records: the rows of
    the processes it turns on and of ACPd's children ("PID PPID STAT SLEPT
    WCHAN NAME"), ACPd's problems, and whether ACPd's own TCP listener
    answers. A diskd that never exits after its TERM, beside an ACPd whose
    listener is silent, is the deadlock only an unplug clears (F19). Best
    effort: a read that fails is recorded as its error."""
    rows = parse_ps_rows(listing)
    acpd_pids = {row.pid for row in rows if row.ucomm == "ACPd"}
    details: dict[str, object] = {"diskd_processes": [
        f"{row.pid} {row.ppid} {row.stat} {row.sl} {row.wchan} {row.ucomm}"
        for row in rows if row.ucomm in HANDOFF_PROCESSES or row.ppid in acpd_pids
    ]}
    try:
        details["acpd_problems"] = [problem.code for problem in acpd.acpd_problems(connection, listing)]
    except Exception as exc:
        details["acpd_problems_error"] = system_exit_message(exc)[:200]
    # Read whatever the problems' read gave: a silent listener is F19's sign.
    try:
        deadline.cap(None)
        details["acpd_network_answers"] = acpd.acpd_answers_network(connection)
    except Exception as exc:
        details["acpd_network_error"] = system_exit_message(exc)[:200]
    return details


def acpd_after_start_measurement(
    connection: SshConnection,
    stage: str,
    read_start_state: Callable[[SshConnection], ManagerStartupAgeProbeResult],
    *,
    quit_confirmed: bool,
) -> dict[str, object]:
    """Whether Apple's ACPd still runs once a wait for the runtime ended, on
    success too, with the manager's start and the check on the device's
    monotonic clock: in telemetry, how many starts of each kind keep ACPd.
    Unless the runtime wait already confirmed the exit, a reading without
    ACPd needs a second one, acpd.ACPD_RECHECK_SECONDS later (`rechecked`):
    one listing can fall between two ACPds (acpd.acpd_quit). Best effort:
    a read that fails is recorded as unreadable and never fails the
    operation. A death after this read is not seen here."""
    fields: dict[str, object] = {"stage": stage}
    try:
        state = read_start_state(connection)
        if state.acpd_running is False and not quit_confirmed:
            deadline.sleep(acpd.ACPD_RECHECK_SECONDS, acpd.pause)
            state = read_start_state(connection)
            fields["rechecked"] = True
    except Exception as exc:
        fields.update(result="unreadable", error=system_exit_message(exc)[:200])
        return fields
    running = state.acpd_running
    fields.update(
        result="unreadable" if running is None else "running" if running else "quit",
        acpd_running=running,
        acpd_pids=list(state.acpd_pids),
        manager_started_sec=state.started_monotonic_s,
        checked_at_sec=None if state.now_monotonic_ms is None else state.now_monotonic_ms // 1000,
    )
    if state.handoff_held_s is not None:
        # How long the manager's TERM waited for Apple's diskd to idle
        # (README F19): on successful starts too, which carry no log.
        fields["diskd_held_sec"] = state.handoff_held_s
    # This manager's TERM of a stock diskd and the acpd reads after it: how
    # far behind ACPd's main thread was then (README F19).
    fields.update(handoff_log_fields(state.handoff_log, state.started_monotonic_s))
    return fields


def runtime_failure_error(
    verification: ManagedRuntimeProbeResult,
    failure_message: str,
    *,
    disk_errors: tuple[str, ...] | None = None,
    held: HeldUp | None = None,
    stuck: StuckDiskd | None = None,
    manager: ManagerStartupAgeProbeResult | None = None,
) -> DeviceError:
    """The error for a runtime that is not ready: this boot's disk errors
    when they explain it (disk_errors_explain), else what holds the device up
    while Samba is off (device.held_up: the manager can stage nothing
    from a disk a process is stuck on), else ACPd gone (the wait's
    ACPD_QUIT_STEP: without it the manager sees no disk, so its verdicts say
    nothing), else Apple's diskd stuck for good (`stuck`, diskd.stuck_diskd:
    the unplug it needs restarts the manager too, and the handoff's own
    verdict would say to wait), else no manager, else a manager that has not
    taken over the disks when `manager` was read after the wait
    (DiskdHandoff.verdict, timed on that read's device clock; a title without
    a readable diskd= word says nothing), else the manager's verdict, or
    rsync's alone while file sharing serves (whose error must not say file
    sharing failed), or failure_message with the probe's detail."""
    problem = runtime_payload_problem(verification)
    if disk_errors_explain(disk_errors, (problem,) if problem else (), samba_ready=verification.samba_ready):
        return DiskFailingError(disk_errors)
    if held is not None and not verification.samba_ready:
        return DeviceHeldUpError(held)
    if any(step.id == ACPD_QUIT_STEP for step in verification.steps):
        # The checks that failed, without the ones that passed beside them.
        failed = "; ".join(step.detail for step in verification.steps
                           if step.status in ("fail", "timeout") and step.detail)
        return AcpdQuitError(f"{failure_message.rstrip()} {acpd.ACPD_QUIT_MESSAGE}", detail=failed or None)
    if stuck is not None:
        detail = "; ".join(part for part in (
            stuck.describe(), manager.handoff.detail if manager is not None and manager.handoff is not None else "",
            verification.detail.strip()) if part)
        return DeviceError(stuck.message, code=ErrorCode.DISKD_STUCK, detail=detail)
    if any(step.id == MANAGER_NOT_RUNNING_STEP for step in verification.steps):
        # Not RUNTIME_NOT_RESTARTED: its way out is Activate, which only
        # NetBSD 4 has, and this ends NetBSD 6 deploys too.
        return DeviceError(f"{failure_message.rstrip()} {MANAGER_NOT_RUNNING_MESSAGE}",
                           detail=verification.detail.strip() or None)
    handoff = manager.handoff if manager is not None else None
    verdict = handoff.verdict(manager.now_monotonic_ms) if handoff is not None and manager is not None else None
    if verdict is not None:
        # Read after the wait: the manager has not taken over the disks, so
        # nothing that needs them starts. One that finished since is no
        # longer the cause, and the errors below say what is.
        code, message = verdict
        detail = "; ".join(part for part in (handoff.detail, verification.detail.strip()) if part)
        return DeviceError(message, code=code, detail=detail)
    if problem is not None:
        return problem.error_type(problem.error_after(failure_message))
    if verification.samba_ready:
        # No verdict says why: Checkup's rsync check does.
        return RsyncNotRunningError(
            "File sharing and Time Machine are running, but rsync is not.",
            detail=verification.detail.strip() or None,
        )
    if runtime_not_answered(verification):
        return DeviceError(
            RUNTIME_NOT_ANSWERED_MESSAGE, code=ErrorCode.RUNTIME_NOT_ANSWERED,
            detail=verification.detail.strip() or None,
        )
    return DeviceError(failure_message.rstrip(), detail=verification.detail.strip() or None)


def recheck_cached_adisk(
    connection: SshConnection,
    callbacks: OperationCallbacks,
    *,
    stage: str,
    read_identity: Callable[[SshConnection], RuntimeNamingIdentityProbeResult] = probe_remote_runtime_naming_identity_conn,
    query: Callable[[], BonjourQuery] = BonjourQuery,
) -> None:
    """Have this computer re-check its cached copy of the device's _adisk record.

    A Mac that missed the device's announcements after this start keeps the
    TXT it had before for up to 75 minutes: Apple's own, which advertises AFP,
    after an install, or ours from before the AFP setting changed. Time Machine
    on macOS 26.x/27 hides a Time Capsule that advertises AFP. mDNSResponder
    drops a copy the device no longer confirms a few seconds later.

    The name is the one Apple derives from the device name. After a name
    conflict mDNSResponder registers the service as "Name (2)" instead, and a
    cached copy under that name is not re-checked here; discoveryd announces
    the renamed registration again later (registrant.c, reannounce()).

    Best effort: it never fails the operation. The measurement rides on the
    operation's event, successful ones included, and says what happened:
    rechecked, refused (mDNSResponder would not re-check the copies it has),
    nothing_cached, unsupported (no system cache this computer can re-check),
    unnamed (a device name over 63 bytes, which Apple replaces with a name of
    its own), name_unreadable (acp printed no device name) or error."""
    started = time.monotonic()
    fields: dict[str, object] = {"stage": stage}
    try:
        identity = read_identity(connection)
        name = identity.mdns_instance_name
        deadline.cap(None)
        counts = query().recheck_cached_txt(BonjourServiceInstance("_adisk._tcp.local.", name, "")) if name else None
        if not name:
            # acp prints a failed read on stderr and exits 0, which leaves the
            # name empty, the same as an unset one.
            fields["result"] = "unnamed" if identity.system_name else "name_unreadable"
        elif counts is None:
            fields["result"] = "unsupported"
        else:
            result = "rechecked" if counts[1] else "refused" if counts[0] else "nothing_cached"
            fields.update(result=result, copies=counts[0], rechecked=counts[1])
    except Exception as exc:
        fields.update(result="error", error=system_exit_message(exc)[:200])
    callbacks.measurement("adisk_cache_recheck", **fields, duration_sec=round(time.monotonic() - started, 3))


def _runtime_verification_measurement(
    verification: ManagedRuntimeProbeResult,
    *,
    stage: str,
    timeout_seconds: int,
    duration_seconds: float,
) -> dict[str, object]:
    steps = verification.steps
    status_counts = {
        status: sum(1 for step in steps if step.status == status)
        for status in ("pass", "fail", "timeout", "skip", "info")
    }
    failed_steps = [
        step
        for step in steps
        if step.status in {"fail", "timeout"} and step.id != "runtime_timeout"
    ]
    final_blocker = failed_steps[-1] if failed_steps else None
    attempts = verification.attempts
    soft_window_attempts = tuple(attempt for attempt in attempts if attempt.phase == "soft_window")
    final_check_attempts = tuple(attempt for attempt in attempts if attempt.phase == "final_check")
    last_attempt = attempts[-1] if attempts else None
    measurement: dict[str, object] = {
        "stage": stage,
        "timeout_sec": timeout_seconds,
        "duration_sec": round(duration_seconds, 3),
        "ready": verification.ready,
        # rsync_not_ready: file sharing serves and only rsync does not.
        "result": "success" if verification.ready else "rsync_not_ready" if verification.samba_ready else "not_ready",
        "smbd_ready": verification.smbd.ready,
        "mdns_ready": verification.mdns.ready,
        "samba_ready": verification.samba_ready,
        "step_count": len(steps),
        "pass_step_count": status_counts["pass"],
        "fail_step_count": status_counts["fail"],
        "timeout_step_count": status_counts["timeout"],
        "skip_step_count": status_counts["skip"],
        "info_step_count": status_counts["info"],
        "attempt_count": len(attempts),
        "soft_window_attempt_count": len(soft_window_attempts),
        "final_check_attempt_count": len(final_check_attempts),
        "final_check_attempts_allowed": verification.final_attempts_allowed,
    }
    if verification.soft_timeout_seconds is not None:
        measurement["soft_timeout_sec"] = verification.soft_timeout_seconds
    if last_attempt is not None:
        measurement.update(
            last_attempt_phase=last_attempt.phase,
            last_attempt_duration_sec=last_attempt.duration_seconds,
            last_attempt_ready=last_attempt.ready,
            last_attempt_smbd_ready=last_attempt.smbd_ready,
            last_attempt_mdns_ready=last_attempt.mdns_ready,
        )
        if last_attempt.final_blocker_step is not None:
            measurement.update(
                last_attempt_blocker_step=last_attempt.final_blocker_step,
                last_attempt_blocker_status=last_attempt.final_blocker_status,
                last_attempt_blocker_detail=last_attempt.final_blocker_detail,
            )
    # Deploy reports native NBNS without waiting for it (advisory); telemetry
    # keeps its result so NBNS failures stay visible.
    nbns = next((step for step in verification.mdns.steps if step.id == "native_nbns"), None)
    measurement["native_nbns_status"] = "none" if nbns is None else nbns.status
    if nbns is not None:
        measurement["native_nbns_detail"] = nbns.detail
    # Bonjour registration is reported the same way.
    bonjour = next((step for step in verification.mdns.steps if step.id == "mdns_registered"), None)
    measurement["native_mdns_status"] = "none" if bonjour is None else bonjour.status
    if bonjour is not None:
        measurement["native_mdns_detail"] = bonjour.detail
    if final_blocker is not None:
        measurement.update(
            final_blocker_step=final_blocker.id,
            final_blocker_status=final_blocker.status,
            final_blocker_detail=final_blocker.detail,
        )
        if final_blocker.status == "timeout" and final_blocker.stdout:
            # A process listing that timed out: the table without command
            # lines, read just after it.
            measurement["final_blocker_process_table"] = limit_remote_log_tail(final_blocker.stdout.rstrip())
        if final_blocker.asleep_in_kernel:
            measurement["final_blocker_asleep_in_kernel"] = final_blocker.asleep_in_kernel
    return measurement
