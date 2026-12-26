from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum

from timecapsulesmb.checks.connection import Attempt, Verdict, away_from_home, diagnose, interrupted
from timecapsulesmb.checks.home import HomeNetwork, home_of
from timecapsulesmb.checks.network import SSH_PORT
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.net import canonical_ssh_target, endpoint_host, ipv4_literal, ipv6_literal
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.device.acp import DEVICE_ACP_PATH, run_acp_conn
from timecapsulesmb.device.command import NEVER_RAN
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.integrations.acp import ACP_PORT, ACPConnectionError
from timecapsulesmb.services import storage as storage_service
from timecapsulesmb.services.acp_ssh import ACPUnreachableError, enable_ssh_with_port_preflight
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.reboot import reboot_device, reboot_to_enable_ssh
from timecapsulesmb.services.runtime import connection_error
from timecapsulesmb.transport.local import connect_answered, tcp_connect_error, tcp_peer
from timecapsulesmb.transport.errors import (
    SshAuthenticationError,
    SshClientStoppedError,
    SshConnectTimeout,
    TransportError,
    ssh_connection_failed,
)
from timecapsulesmb.transport.ssh import SshConnection


@dataclass(frozen=True)
class SetSshStatusResult:
    host: str
    acp_port_reachable: bool
    ssh_port_reachable: bool
    acp_port_error: str | None = None
    ssh_port_error: str | None = None
    ssh_peer: str | None = None

    @property
    def ssh_disabled_likely(self) -> bool:
        """Only a refusal says so: SSH that did not answer may be on."""
        return self.acp_port_reachable and Attempt(self.ssh_port_error).refused

    @property
    def summary(self) -> Summary:
        if self.ssh_port_reachable:
            return Summary("ssh.reachable", "SSH is reachable.")
        if self.ssh_disabled_likely:
            return Summary("ssh.acp_reachable_ssh_closed", "AirPort ACP is reachable, but SSH is closed.")
        if self.acp_port_reachable:
            return Summary("ssh.acp_reachable_ssh_unanswered", "AirPort ACP is reachable, but SSH did not answer.")
        return Summary("ssh.unreachable", "AirPort ACP and SSH are not reachable.")


@dataclass(frozen=True)
class SetSshResult:
    host: str
    action: str
    ssh_initially_reachable: bool
    ssh_final_reachable: bool
    acp_port_reachable: bool
    reboot_requested: bool
    waited: bool
    summary: Summary
    acp_port_error: str | None = None
    ssh_port_error: str | None = None
    ssh_verification_skipped: bool = False


class SetSshAction(Enum):
    ENABLE = "enable_ssh"
    ENABLE_NOOP = "enable_noop"
    DISABLE = "disable_ssh"
    DISABLE_NOOP = "disable_noop"
    PROMPT_DISABLE = "prompt_disable_ssh"


def ssh_unanswered_question(device: str) -> str:
    """What to ask before turning SSH on where it answers nobody."""
    return (
        f"SSH on {device} did not answer. It may be turned off, or the device or the connection may be slow. "
        "Enable SSH using AirPort ACP and reboot this AirPort device? If SSH was already on, the restart changes nothing."
    )


def select_set_ssh_action(*, explicit_enable: bool, explicit_disable: bool, ssh_open: bool) -> SetSshAction:
    if explicit_enable:
        return SetSshAction.ENABLE_NOOP if ssh_open else SetSshAction.ENABLE
    if explicit_disable:
        return SetSshAction.DISABLE if ssh_open else SetSshAction.DISABLE_NOOP
    return SetSshAction.PROMPT_DISABLE if ssh_open else SetSshAction.ENABLE


def probe_set_ssh_status(
    host: str,
    *,
    timeout: float = 2.0,
    tcp_connect_error_func: Callable[[str, int, float], str | None] | None = None,
) -> SetSshStatusResult:
    target_host = endpoint_host(host)
    if not target_host:
        return SetSshStatusResult(
            host="",
            acp_port_reachable=False,
            ssh_port_reachable=False,
            acp_port_error="No host is configured.",
            ssh_port_error="No host is configured.",
        )
    tcp_probe = tcp_connect_error_func or tcp_connect_error
    acp_error = tcp_probe(target_host, ACP_PORT, timeout)
    # A name without an address has none for the other port either.
    ssh_peer = None
    if Attempt(acp_error).unresolved:
        ssh_error = acp_error
    elif tcp_connect_error_func is None and not (ipv4_literal(target_host) or ipv6_literal(target_host)):
        ssh_peer, ssh_error = tcp_peer(target_host, SSH_PORT, timeout)
    else:
        ssh_error = tcp_probe(target_host, SSH_PORT, timeout)
    return SetSshStatusResult(
        host=target_host,
        acp_port_reachable=acp_error is None,
        ssh_port_reachable=ssh_error is None,
        acp_port_error=acp_error,
        ssh_port_error=ssh_error,
        ssh_peer=ssh_peer,
    )


def enable_failure_code(exc: ACPConnectionError, stage: str | None) -> ErrorCode:
    """What a failed ACP enable reports, in the app and the CLI alike: the
    port probe's own cause (services.acp_ssh, where this computer is included),
    else device_unreachable when neither SSH nor ACP answered at the saved
    address (the probe's stage, after which the app looks for the device
    elsewhere, or a later step's connection could not be made and nothing
    names a cause), else remote_error."""
    if exc.code is not None:
        return exc.code
    unreachable = stage == "acp_port_probe" or isinstance(exc, ACPUnreachableError)
    return ErrorCode.DEVICE_UNREACHABLE if unreachable else ErrorCode.REMOTE_ERROR


def status_at_home(status: SetSshStatusResult, home: HomeNetwork) -> SetSshStatusResult:
    """`status` for a look that must not take longer, as the app's background
    check: SSH that answered on another network with the same addresses is
    another host's, so nothing is known of the device's."""
    if status.acp_port_reachable or not connect_answered(status.ssh_port_error):
        return status
    away = away_from_home(status.host, home, answered=True)
    if away is None:
        return status
    return replace(status, ssh_port_reachable=False, ssh_port_error=away.message, acp_port_error=away.message)


def settled_ssh_status(
    status: SetSshStatusResult, home: HomeNetwork, *, say: Callable[[str], None] | None = None,
) -> SetSshStatusResult:
    """`status`, once it says for certain whether SSH is on: for work that goes
    by that answer. An open port says so, and so does a refusal beside ACP that
    opens: a refusal alone may be another host's. Both only on the device's
    network. Otherwise the connection is diagnosed (checks.connection), and
    what keeps the answer from being known is raised."""
    answered = status.ssh_port_reachable or (status.acp_port_reachable and Attempt(status.ssh_port_error).refused)
    if answered and away_from_home(status.host, home) is None:
        return status
    found = diagnose(
        status.host, home, ssh=Attempt(status.ssh_port_error), acp=Attempt(status.acp_port_error), say=say)
    if found.verdict is Verdict.WORKS_NOW:
        return replace(status, ssh_port_reachable=True, ssh_port_error=None)
    # With only ACP stuck, or blocked from here, the refusal is the device's.
    refused = found.evidence.ssh is not None and found.evidence.ssh.refused
    if found.verdict is Verdict.SSH_OFF or (refused and found.verdict in (Verdict.ACP_STUCK, Verdict.FILTERED)):
        return replace(status, ssh_port_reachable=False, ssh_port_error=found.evidence.ssh.error)
    raise connection_error(found)


def enable_set_ssh(
    connection: SshConnection,
    *,
    no_wait: bool,
    callbacks: OperationCallbacks | None = None,
    initial: SetSshStatusResult | None = None,
    probe: Callable[[str], SetSshStatusResult] | None = None,
    before_enable: Callable[[str, bool], None] | None = None,
) -> SetSshResult:
    """Turn SSH on through ACP and reboot, unless it is already open.
    `before_enable` gets the address once its ACP answers, before anything
    changes, and whether SSH there answers nobody, so that it may be on
    already (acp_ssh.enable_ssh_with_port_preflight)."""
    callbacks = callbacks or OperationCallbacks()
    target_host = endpoint_host(connection.host)
    initial_status = initial or (probe or probe_set_ssh_status)(connection.host)
    callbacks.debug(
        ssh_initially_reachable=initial_status.ssh_port_reachable,
        acp_initially_reachable=initial_status.acp_port_reachable,
        acp_host=target_host,
    )

    def already_on(host: str) -> SetSshResult:
        return SetSshResult(
            host=host,
            action=SetSshAction.ENABLE_NOOP.value,
            ssh_initially_reachable=True,
            ssh_final_reachable=True,
            acp_port_reachable=initial_status.acp_port_reachable,
            reboot_requested=False,
            waited=False,
            acp_port_error=initial_status.acp_port_error,
            ssh_port_error=initial_status.ssh_port_error,
            summary=Summary("ssh.already_enabled", "SSH is already enabled."),
        )

    if initial_status.ssh_port_reachable:
        initial_status = settled_ssh_status(initial_status, home_of(connection), say=callbacks.message)
    if initial_status.ssh_port_reachable:
        return already_on(target_host)
    turned_on = enable_ssh_with_port_preflight(
        target_host, connection.password, callbacks=callbacks, before_enable=before_enable,
        ssh_error=initial_status.ssh_port_error, home=home_of(connection),
    )
    target_host = turned_on.host
    if turned_on.already_on:
        return already_on(target_host)
    moved = reboot_to_enable_ssh(
        target_host, connection.password, wait=not no_wait, callbacks=callbacks, home=home_of(connection))
    target_host = endpoint_host(moved or target_host)
    if no_wait:
        return SetSshResult(
            host=target_host,
            action=SetSshAction.ENABLE.value,
            ssh_initially_reachable=False,
            ssh_final_reachable=False,
            acp_port_reachable=True,
            reboot_requested=True,
            waited=False,
            acp_port_error=initial_status.acp_port_error,
            ssh_port_error=initial_status.ssh_port_error,
            ssh_verification_skipped=True,
            summary=Summary("ssh.enable_requested", "SSH enable requested; not waiting for SSH to open."),
        )
    callbacks.update(ssh_final_reachable=True)
    return SetSshResult(
        host=target_host,
        action=SetSshAction.ENABLE.value,
        ssh_initially_reachable=False,
        ssh_final_reachable=True,
        acp_port_reachable=True,
        reboot_requested=True,
        waited=True,
        acp_port_error=initial_status.acp_port_error,
        ssh_port_error=None,
        summary=Summary("ssh.configured", "SSH is configured."),
    )


def disable_set_ssh(
    connection: SshConnection,
    *,
    no_wait: bool,
    callbacks: OperationCallbacks | None = None,
    initial: SetSshStatusResult | None = None,
) -> SetSshResult:
    callbacks = callbacks or OperationCallbacks()
    target_host = endpoint_host(connection.host)
    initial_status = initial or probe_set_ssh_status(connection.host)
    callbacks.debug(
        ssh_initially_reachable=initial_status.ssh_port_reachable,
        acp_initially_reachable=initial_status.acp_port_reachable,
        acp_host=target_host,
    )
    if not initial_status.ssh_port_reachable:
        return SetSshResult(
            host=target_host,
            action=SetSshAction.DISABLE_NOOP.value,
            ssh_initially_reachable=False,
            ssh_final_reachable=False,
            acp_port_reachable=initial_status.acp_port_reachable,
            reboot_requested=False,
            waited=False,
            acp_port_error=initial_status.acp_port_error,
            ssh_port_error=initial_status.ssh_port_error,
            summary=Summary("ssh.already_disabled", "SSH already disabled."),
        )

    # The restart that keeps SSH closed would take a volume that exists only
    # until then.
    home = home_of(connection)
    # Keep the logical target for ACP, persistence and reporting. OpenSSH
    # uses the peer that actually answered on port 22 for this change.
    ssh = (replace(connection, host=canonical_ssh_target(initial_status.ssh_peer))
           if initial_status.ssh_peer else connection)
    before = home.observe()
    callbacks.work.setting = "unsent"
    callbacks.stage("check_in_memory_volumes")
    storage_service.require_no_in_memory_volumes(ssh, callbacks)
    callbacks.stage("disable_ssh")
    if (between := away_from_home(target_host, home) or interrupted(target_host, home, before)) is not None:
        raise connection_error(between)
    callbacks.stop_if_disconnected()
    callbacks.work.setting = "uncertain"
    try:
        disable_ssh_over_ssh(ssh, log=callbacks.log)
        callbacks.work.setting = "accepted"
    except SettingRejected:
        callbacks.work.setting = "rejected"
        raise
    except TransportError as exc:
        cut_short = ssh_connection_failed(exc) or isinstance(exc, SshClientStoppedError)
        if isinstance(exc, SshConnectTimeout) or not cut_short:
            # The command never started.
            callbacks.work.setting = "unsent"
            raise
        away = away_from_home(target_host, home)
        raise DeviceError(
            f"The device did not confirm that SSH stays off after its next restart. {away.message if away else exc}",
            code=ErrorCode.SSH_DISABLE_UNCONFIRMED,
        ) from exc
    finally:
        callbacks.debug(setting_delivery=callbacks.work.setting)
    # SSH must stay closed on the new boot: the uptime proves the reboot,
    # which a closed port alone cannot.
    target_host = endpoint_host(reboot_device(
        target_host,
        connection.password,
        wait=not no_wait,
        callbacks=callbacks,
        expect_ssh=False,
        up_timeout_message="Device went down after disable request but did not come back within timeout.",
        ssh=ssh,
    ) or target_host)
    if no_wait:
        return SetSshResult(
            host=target_host,
            action=SetSshAction.DISABLE.value,
            ssh_initially_reachable=True,
            ssh_final_reachable=True,
            acp_port_reachable=initial_status.acp_port_reachable,
            reboot_requested=True,
            waited=False,
            acp_port_error=initial_status.acp_port_error,
            ssh_port_error=initial_status.ssh_port_error,
            ssh_verification_skipped=True,
            summary=Summary("ssh.disable_requested", "SSH disable requested; not waiting for reboot or verifying SSH stays closed."),
        )

    callbacks.update(ssh_final_reachable=False)
    callbacks.message("SSH disabled (remains closed after reboot). Enable SSH again if this was not intended.")
    return SetSshResult(
        host=target_host,
        action=SetSshAction.DISABLE.value,
        ssh_initially_reachable=True,
        ssh_final_reachable=False,
        acp_port_reachable=initial_status.acp_port_reachable,
        reboot_requested=True,
        waited=True,
        acp_port_error=initial_status.acp_port_error,
        ssh_port_error="SSH port is closed.",
        summary=Summary("ssh.disabled", "SSH disabled (remains closed after reboot)."),
    )


class SettingRejected(RuntimeError):
    """The SSH session or the remote acp command explicitly refused the change."""


def disable_ssh_over_ssh(connection: SshConnection, *, log: Callable[[str], None] | None = None) -> None:
    command = f"{DEVICE_ACP_PATH} remove dbug"
    try:
        reply = run_acp_conn(connection, "remove", "dbug")
    except SshAuthenticationError as exc:
        raise SettingRejected("SSH authentication failed while trying to disable SSH over SSH.") from exc
    except NEVER_RAN as exc:
        raise SettingRejected(f"Failed to remove 'dbug': the device did not run acp. Output: {exc}") from exc
    if reply.status == 0:
        _emit(log, f"Removed 'dbug' via: {command}")
    elif _dbug_property_already_absent(reply.text):
        _emit(log, f"SSH debug flag 'dbug' already absent via: {command}")
    else:
        raise SettingRejected(f"Failed to remove 'dbug' via on-device acp (rc={reply.status}). Output: {reply.text}")


def _dbug_property_already_absent(output: str) -> bool:
    # Verified on NetBSD 6 and NetBSD 4 Time Capsules: removing an absent
    # dbug property returns rc=22 and this message.
    return "remove property error: -10" in output


def _emit(log: Callable[[str], None] | None, message: str) -> None:
    if log is not None:
        log(message)
