from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.checks import connection
from timecapsulesmb.checks.connection import Attempt, Diagnosis, Verdict, away_from_home, diagnose, interrupted
from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import PORT_CHECK_TIMEOUT_SECONDS
from timecapsulesmb.core.net import endpoint_host, ipv4_literal, ipv6_literal
from timecapsulesmb.device import probe
from timecapsulesmb.discovery.bonjour import BonjourResolvedService
from timecapsulesmb.integrations.acp import (
    ACP_PORT,
    ACPAuthError,
    ACPConnectError,
    ACPConnectionError,
    ACPError,
    ACPPropertyError,
    DBUG_SSH_VALUE,
    set_dbug,
)
from timecapsulesmb.services import acp_diagnostics
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.locate import locate_airport
from timecapsulesmb.transport.local import connect_error_kind


ACP_PORT_PROBE_ATTEMPTS = 3
ACP_PORT_PROBE_RETRY_WINDOW_SECONDS = 4.0
ACP_PORT_PROBE_RETRY_DELAY_SECONDS = ACP_PORT_PROBE_RETRY_WINDOW_SECONDS / (ACP_PORT_PROBE_ATTEMPTS - 1)


ACP_STOPPED_ANSWERING_MESSAGE = "The device's AirPort service stopped answering while SSH was being turned on."

ACP_CONNECT_LOST_MESSAGE = (
    "The connection to the device's AirPort service failed just before SSH was turned on, and works again now. "
    "Nothing was changed."
)


class ACPUnreachableError(ACPConnectionError):
    """ACP could not be used, `found` being why (checks.connection). `code` is
    None where that names no cause, so the operation's stage picks it."""

    def __init__(self, found: Diagnosis) -> None:
        message, detail = "Could not connect to ACP.", f"No answer from {found.host}:{ACP_PORT}."
        if found.evidence.acp is None or found.evidence.acp.opened:
            message, detail = found.message, found.detail
        elif found.verdict is not Verdict.UNKNOWN:
            message = f"{message} {found.message}"
            detail = found.detail if f"port {ACP_PORT}" in found.detail else f"{detail} {found.detail}"
        super().__init__(message, detail=detail)
        self.found = found
        self.code = None if found.code == ErrorCode.DEVICE_UNREACHABLE else found.code
        self.unplug_may_help = found.unplug_may_help
        self.__cause__ = OSError(found.telemetry)


class AirportIdentityMismatchError(ACPError):
    """Another AirPort answers at the address, and the expected one was not
    found anywhere else."""


def _stopped_answering(detail: str | None) -> ACPConnectionError:
    """ACPd takes connections and does not reply."""
    stopped = ACPConnectionError(ACP_STOPPED_ANSWERING_MESSAGE, detail=detail)
    stopped.code = ErrorCode.ACP_STOPPED_ANSWERING
    return stopped


@dataclass(frozen=True)
class SshTurnedOn:
    """enable_ssh_with_port_preflight's answer: the address used, and whether
    SSH was on already, so that nothing was changed."""

    host: str
    already_on: bool = False


def _run_enable_ssh(
    host: str,
    password: str,
    *,
    timeout: float,
    callbacks: OperationCallbacks,
    home: HomeNetwork,
) -> bool:
    """Sends the request. False when SSH turned out to be on already, and
    nothing was sent."""
    callbacks.debug(acp_ssh_enable_attempted=True)
    callbacks.message(f"Enabling SSH through ACP on {host}...")
    callbacks.stage("acp_enable_ssh")
    before = home.observe()
    peer = home.acp_peer or host

    def sending() -> None:
        callbacks.stop_if_disconnected()
        if (between := interrupted(host, home, before)) is not None:
            raise ACPUnreachableError(between)
        callbacks.work.setting = "uncertain"

    try:
        set_dbug(peer, password, DBUG_SSH_VALUE, log=callbacks.log, timeout=timeout, on_sending=sending)
        callbacks.work.setting = "accepted"
    except ACPConnectError as exc:
        callbacks.work.setting = "unsent"
        # The port opened moments ago, and nothing was sent. This computer may
        # be what stopped the connection, so find out before blaming the
        # device. SSH may have opened meanwhile, on a device that was starting.
        callbacks.debug(acp_ssh_enable_succeeded=False, acp_ssh_enable_error=str(exc))
        ssh_state = _ask_about_ssh(host, ssh=None, acp=Attempt(exc.error), home=home, callbacks=callbacks)
        if ssh_state is Verdict.WORKS_NOW:
            return False
        lost = ACPConnectionError(ACP_CONNECT_LOST_MESSAGE, detail=str(exc))
        lost.code = ErrorCode.ACP_CONNECTION_LOST
        raise lost from exc
    except ACPAuthError:
        callbacks.work.setting = "rejected"
        callbacks.debug(
            acp_ssh_enable_succeeded=False,
            acp_ssh_enable_failure="authentication_failed",
        )
        raise
    except ACPUnreachableError:
        raise
    except ACPConnectionError as exc:
        callbacks.work.setting = "uncertain"
        # ACPd took the connection moments ago, so this may pass by itself.
        callbacks.debug(acp_ssh_enable_succeeded=False, acp_ssh_enable_error=str(exc))
        raise _stopped_answering(str(exc)) from exc
    except ACPError as exc:
        if isinstance(exc, ACPPropertyError):
            callbacks.work.setting = "rejected"
        callbacks.debug(acp_ssh_enable_succeeded=False)
        raise
    finally:
        if callbacks.work.setting != "accepted":
            callbacks.debug(setting_delivery=callbacks.work.setting)
    callbacks.debug(acp_ssh_enable_succeeded=True)
    return True


def _record_port_probe_context(
    host: str,
    record: BonjourResolvedService | None,
    callbacks: OperationCallbacks,
) -> None:
    # Sent on success too, as the baseline for failures. Diagnostics must never
    # change the outcome, so their own errors are only recorded.
    try:
        fields = acp_diagnostics.probe_context_fields(host, record)
    except Exception as exc:
        fields = {"acp_diagnostics_error": f"{type(exc).__name__}: {exc}"[:200]}
    callbacks.update(**fields)


def _probe_acp_port(
    host: str,
    record: BonjourResolvedService | None,
    callbacks: OperationCallbacks,
    sleep_func: Callable[[float], None],
    home: HomeNetwork,
    ssh_error: str | None = None,
) -> Verdict:
    """_ask_about_ssh's answer once ACP's port opens at `host`. `ssh_error` is
    port 22's failed connect, None when the caller did not look. It is used
    only when ACP opens at once: a device still starting may have opened port
    22 since. A name without an address has none for ACP either."""
    errors: list[dict[str, object]] = []
    opened = False
    for attempt in range(1, ACP_PORT_PROBE_ATTEMPTS + 1):
        nameless = Attempt(ssh_error).unresolved
        error = ssh_error if nameless else connection.tcp_connect_error(host, ACP_PORT, PORT_CHECK_TIMEOUT_SECONDS)
        if error is None:
            opened = True
            break
        error_text = str(error).strip() or "connection failed"
        errors.append({"attempt": attempt, "error": error_text, "kind": connect_error_kind(error_text)})
        if Attempt(error_text).unresolved:
            # Looking the name up again takes seconds each time.
            break
        if attempt < ACP_PORT_PROBE_ATTEMPTS:
            sleep_func(ACP_PORT_PROBE_RETRY_DELAY_SECONDS)
    debug_fields: dict[str, object] = {"acp_port_probe_succeeded": opened, "acp_port_probe_attempts": attempt}
    if errors:
        debug_fields["acp_port_probe_errors"] = errors
        debug_fields["acp_port_probe_last_error"] = errors[-1]["error"]
    callbacks.debug(**debug_fields)
    callbacks.update(acp_port_probe_succeeded=opened, acp_port_probe_error_kinds=[entry["kind"] for entry in errors])
    acp = Attempt(None if opened else "; ".join(dict.fromkeys(str(entry["error"]) for entry in errors)))
    if not acp.unresolved:
        _record_port_probe_context(host, record, callbacks)
    ssh = Attempt(ssh_error) if ssh_error is not None and (acp.unresolved or not errors) else None
    return _ask_about_ssh(host, ssh=ssh, acp=acp, home=home, callbacks=callbacks)


def _ask_about_ssh(
    host: str, *, ssh: Attempt | None, acp: Attempt, home: HomeNetwork, callbacks: OperationCallbacks,
) -> Verdict:
    """Whether SSH at `host` is on (WORKS_NOW), off (SSH_OFF), or answers
    nobody, so that it may be either (SSH_SILENT). Raises ACPUnreachableError
    when turning it on could not work."""
    found = diagnose(host, home, ssh=ssh, acp=acp, say=callbacks.message)
    looked = {} if acp.opened or found.evidence.ssh is None else {
        "acp_port_probe_ssh_port": connect_error_kind(found.evidence.ssh.error) or "open",
    }
    callbacks.update(connection=found.trace, **looked)
    if found.verdict in (Verdict.WORKS_NOW, Verdict.SSH_OFF, Verdict.SSH_SILENT):
        return found.verdict
    raise ACPUnreachableError(found)


def _follow(
    airport_mac: str,
    password: str,
    host: str,
    *,
    trigger: str,
    callbacks: OperationCallbacks,
) -> str | None:
    """The device's new address, or None where it was not found elsewhere."""
    result = locate_airport(airport_mac, password, current_host=host, trigger=trigger, callbacks=callbacks)
    if result.outcome == "password_rejected":
        callbacks.message(result.rejected_note)
    if result.host is None:
        return None
    return endpoint_host(result.host)


def _confirm_identity(
    host: str, password: str, home: HomeNetwork, callbacks: OperationCallbacks, *, follow: bool = True,
) -> str:
    """The AirPort at a saved address may have changed since selection."""
    started = home.observe()
    reading = probe.read_airport_acp(host, password)
    if reading.password_matches is False:
        callbacks.debug(acp_ssh_enable_succeeded=False, acp_ssh_enable_failure="authentication_failed")
        raise ACPAuthError(f"ACP on {host} rejected the AirPort admin password.")
    if not reading.password_matches:
        # The port opened moments ago. One that still does belongs to an ACPd
        # that hangs, and anything else has a reason of its own.
        callbacks.debug(acp_ssh_enable_succeeded=False, acp_ssh_enable_error=reading.error)
        found = diagnose(host, home, needs=ACP_PORT, say=callbacks.message)
        raise _stopped_answering(reading.error) if found.verdict is Verdict.WORKS_NOW else ACPUnreachableError(found)
    if home.accept_read(host, reading.airport_mac, started, peer=reading.peer):
        return host
    if home.accepts(reading.airport_mac):
        raise ACPUnreachableError(interrupted(host, home, started, refused=True))
    found = None
    if follow and home.airport_mac:
        found = _follow(home.airport_mac, password, host, trigger="identity_mismatch", callbacks=callbacks)
    if found is None:
        raise AirportIdentityMismatchError(
            f"A different AirPort answers at {host}, and the selected one was not found on this network."
        )
    return found


def enable_ssh_with_port_preflight(
    host: str,
    password: str,
    *,
    timeout: float = 25.0,
    callbacks: OperationCallbacks | None = None,
    record: BonjourResolvedService | None = None,
    ssh_error: str | None = None,
    sleep_func: Callable[[float], None] | None = None,
    before_enable: Callable[[str, bool], None] | None = None,
    home: HomeNetwork | None = None,
) -> SshTurnedOn:
    """Ask ACP to turn SSH on at the next boot, once its port answers.

    With `record`, the Bonjour record `host` came from, a device no longer at
    `host` is looked for by the record's AirPort MAC, and an AirPort with
    another MAC at `host` is never changed. `ssh_error`: port 22's failed
    connect at `host`. Turning SSH on restarts the device, so a port that did
    not refuse is asked about first (checks.connection), at the device's new
    address too, and SSH that is on already changes nothing.
    `before_enable` gets the address once ACP answers there and before
    anything is changed, so a confirmation names the device that will
    reboot and a device that does not answer is never offered a reboot. Its
    flag says that SSH there answered nobody, so it may be on already.
    `home`: the network the device is on, which decides whether what answers
    is the device (checks.home).
    """
    callbacks = callbacks or OperationCallbacks()
    sleep_func = sleep_func or time.sleep
    home = home or HomeNetwork()
    record_mac = record.airport_mac if record is not None else None
    if not home.accepts(record_mac):
        raise AirportIdentityMismatchError("The selected AirPort differs from the saved device.")
    home.airport_mac = airport_mac = home.airport_mac or record_mac
    callbacks.work.setting = "unsent"
    start = home.observe()
    asked_host = host
    callbacks.debug(acp_port_probe_attempted=True)
    callbacks.message(f"Checking AirPort ACP on {host}:{ACP_PORT}...")
    callbacks.stage("acp_port_probe")
    try:
        ssh_state = _probe_acp_port(host, record, callbacks, sleep_func, home, ssh_error)
    except ACPUnreachableError as exc:
        # This computer cannot reach another address either when it is the cause.
        # A saved target has just been looked up by follow_saved_device.
        # Only a fresh discovery record still needs that search.
        look = record_mac and not exc.found.own_fault
        found = _follow(airport_mac, password, host, trigger="acp_unreachable", callbacks=callbacks) if look else None
        if found is None:
            raise
        host = found
    else:
        if ssh_state is not Verdict.WORKS_NOW and (airport_mac or not (ipv4_literal(host) or ipv6_literal(host))):
            host = _confirm_identity(host, password, home, callbacks)
    if (between := interrupted(host, home, start)) is not None:
        raise ACPUnreachableError(between)
    if host != asked_host:
        # locate_airport already authenticated this peer and compared waMA.
        home.confirm(host)
        home.acp_peer = host
        callbacks.message(f"The device now answers at {host}.")
        callbacks.update(current_host=f"root@{host}")
        # Found there by its answer to ACP.
        ssh_state = _ask_about_ssh(host, ssh=None, acp=Attempt(None), home=home, callbacks=callbacks)
    if ssh_state is Verdict.WORKS_NOW:
        return SshTurnedOn(host, already_on=True)

    if home.before is None:
        # An open TCP port alone cannot establish a replacement network.
        if home.router_mac and home.now(host).verdict == "moved":
            _confirm_identity(host, password, home, callbacks, follow=False)
        else:
            home.confirm(host)
    approved = home.observe()
    if before_enable is not None:
        silent = ssh_state is Verdict.SSH_SILENT
        while True:
            before_enable(host, silent)
            if (away := away_from_home(host, home)) is not None:
                raise ACPUnreachableError(away)
            # The question can stand for hours, asleep too: what it was asked
            # for is looked at again. Only enablement is, so SSH that is on by
            # now changes nothing.
            approved = home.observe()
            current = _ask_about_ssh(host, ssh=None, acp=Attempt(None), home=home, callbacks=callbacks)
            if current is Verdict.WORKS_NOW:
                return SshTurnedOn(host, already_on=True)
            if silent or current is not Verdict.SSH_SILENT:
                break
            # SSH may be on after all, which the answer did not take into account.
            silent = True
        if home.airport_mac:
            _confirm_identity(host, password, home, callbacks, follow=False)
    if (between := away_from_home(host, home) or interrupted(host, home, approved)) is not None:
        raise ACPUnreachableError(between)
    sent = _run_enable_ssh(host, password, timeout=timeout, callbacks=callbacks, home=home)
    return SshTurnedOn(host, already_on=not sent)
