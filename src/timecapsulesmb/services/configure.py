from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Mapping

from timecapsulesmb.checks.home import HomeNetwork, home_of
from timecapsulesmb.checks.network import router_mac_toward
from timecapsulesmb.configure_defaults import existing_config_value_or_default, validated_value_or_empty
from timecapsulesmb.core.config import (
    ATA_IDLE_MAX_SECONDS,
    AIRPORT_SYAP_TO_MODEL,
    DEFAULTS,
    CONFIG_VALIDATORS,
    device_ata_idle_seconds,
    effective_smb_security,
    parse_bool,
    preserved_env_file_values,
    REMOVED_ENV_FILE_KEYS,
    write_env_file,
    vfs_aio_fork_enabled_in,
)
from timecapsulesmb.core.error_codes import CodedError, ErrorCode
from timecapsulesmb.core.net import canonical_ssh_target, endpoint_host
from timecapsulesmb.device import acpd
from timecapsulesmb.device import probe as device_probe
from timecapsulesmb.device.compat import (
    DeviceCompatibility,
    airport_syap_supported,
    render_compatibility_message,
    unsupported_syap_message,
)
from timecapsulesmb.device.probe import (
    AirportAcpReading,
    ProbedDeviceState,
    SshAccessStatus,
    password_check_fields,
    read_admin_password,
    probe_connection_state,
)
from timecapsulesmb.discovery.bonjour import BonjourResolvedService
from timecapsulesmb.integrations.acp import ACPAuthError, ACPError
from timecapsulesmb.services.acp_ssh import AirportIdentityMismatchError, enable_ssh_with_port_preflight
from timecapsulesmb.services.home_wait import HomeWait
from timecapsulesmb.transport import deadline
from timecapsulesmb.services.reboot import SSH_ENABLE_FAILURE_CODES, RebootFlowError, followed, reboot_to_enable_ssh
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.runtime import (
    AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE,
    PROBE_STATUS_ERROR_CODES,
    SSH_PASSWORD_REJECTED_MESSAGE,
    DeviceAccessError,
    confirm_device_address,
    left_network_error,
    ssh_password_error,
    ssh_user_not_root_error,
)
from timecapsulesmb.transport.local import connect_unanswered, normalize_hardware_address
from timecapsulesmb.transport.errors import SshNetworkError
from timecapsulesmb.transport.ssh import SSH_LOGIN_SECONDS, SshConnection, close_ssh_masters

# SSH's port did not answer, where a device with SSH off refuses it at once.
SSH_PROBE_AFTER_RESTART_SECONDS = 60
SSH_UNANSWERED_MESSAGE = "SSH did not answer. It may be turned off, or the device or the connection may be slow."


SSH_ONLY_PASSWORD_DEBUG = "SSH accepted the password, but it is not the device's AirPort admin password (syPW)."
# The stage configure fails in when the selected Bonjour record's syAP names an
# unsupported model. The CLI asks for another device before it gets this far.
CHECK_DEVICE_MODEL_STAGE = "check_device_model"


class ConfigureFlowError(CodedError):
    code: ErrorCode

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | str,
        detail: str | None = None,
        debug: str | None = None,
    ) -> None:
        super().__init__(message, code=code, detail=detail)
        self.debug = debug


class AirportAlreadySavedError(ConfigureFlowError):
    """The AirPort at the address is one the app has saved (saved_airport_macs).

    Raised before configure writes a config, so the app can set up that saved
    device instead, with its own settings and checks. ACP names the device
    before anything changes on it; where ACP did not answer then, SSH names it
    later, after configure may have turned SSH on there.
    """

    def __init__(self, airport_mac: str) -> None:
        super().__init__("This AirPort is already saved.", code=ErrorCode.DEVICE_ALREADY_SAVED,
                         detail=f"AirPort MAC {airport_mac}.")
        self.airport_mac = airport_mac


# Where ObservedDeviceIdentity.syap came from: the device's own ACP reading, or
# the selected record standing in when the device gave none.
SyapSource = Literal["probed", "selected_record"]


@dataclass(frozen=True)
class ObservedDeviceIdentity:
    syap: str | None
    syap_source: SyapSource | None
    model: str | None


@dataclass(frozen=True)
class ConfigureFlowRequest:
    existing: dict[str, str]
    env_path: Path
    host: str
    password: str
    ssh_opts: str
    configure_id: str
    persist_password: bool
    # The Bonjour record the host came from: ConfigureTargetResolution's, none
    # for a typed or saved host. Its syAP rejects an unsupported model
    # before ACP enables SSH, and stands in for the device's own when the probe
    # has no ACP identity. Its MAC pins the device, and ACP probe telemetry
    # reports it.
    selected_record: BonjourResolvedService | None = None
    # The MAC of the saved device whose settings these are (the app's
    # profile). Another AirPort at the host is refused before ACP enables SSH
    # and reboots it, and the device is looked for where it moved.
    expected_airport_mac: str | None = None
    # Every saved AirPort's MAC, when the app adds a device it has not matched
    # to a saved one: configure stops at one of them (AirportAlreadySavedError).
    saved_airport_macs: frozenset[str] = frozenset()
    enable_ssh: bool = True
    internal_share_use_disk_root: bool | None = None
    smb_browse_compatibility: bool | None = None
    mdns_advertise_afp: bool | None = None
    any_protocol: bool | None = None
    require_smb_signing: bool | None = None
    require_smb_encryption: bool | None = None
    disable_smb_encryption: bool | None = None
    fruit_metadata_netatalk: bool | None = None
    vfs_aio_fork_enabled: bool | None = None
    debug_logging: bool | None = None
    ata_idle_seconds: object | None = None
    ata_standby: object | None = None
    probe: Callable[[SshConnection], ProbedDeviceState] | None = None
    write_env: Callable[[Path, Mapping[str, str]], None] | None = None


@dataclass(frozen=True)
class ConfigureFlowHooks:
    after_probe: Callable[[SshConnection, ProbedDeviceState], None] | None = None
    # Runs before configure checks AirPort ACP to turn SSH on, to refuse
    # enabling SSH at all. Returns a new probe when SSH turned out to be on.
    before_enable_ssh: Callable[[SshConnection, ProbedDeviceState], ProbedDeviceState | None] | None = None
    # Gets the address that answered AirPort ACP, just before SSH is turned on
    # there: the place to ask before a device reboots. The flag says SSH's
    # port only did not answer, so SSH may be on already.
    confirm_enable_ssh: Callable[[str, bool], None] | None = None
    # Whether to save a password the device refused anyway; told whether the
    # AirPort service accepts it (ssh_password_not_applied), which a restart may fix.
    save_without_authentication: Callable[[ProbedDeviceState, bool], bool] | None = None


@dataclass(frozen=True)
class ConfigureFlowResult:
    values: dict[str, str]
    host: str
    configure_id: str
    connection: SshConnection
    probe_state: ProbedDeviceState
    compatibility: DeviceCompatibility | None
    identity: ObservedDeviceIdentity
    airport_mac: str | None = None


def configure_ssh_target(
    value: str,
    ssh_opts: str,
    *,
    label: str = "Device SSH target",
    validate_config_value: bool = False,
) -> str:
    target = canonical_ssh_target(value)
    if validate_config_value:
        validation_error = CONFIG_VALIDATORS["TC_HOST"](target, label)
        if validation_error is not None:
            raise ValueError(validation_error)
    opts_error = CONFIG_VALIDATORS["TC_SSH_OPTS"](ssh_opts, "TC_SSH_OPTS")
    if opts_error is not None:
        raise ValueError(opts_error)
    return target


def _saved_router_mac(request: ConfigureFlowRequest, host: str) -> str | None:
    """The router toward the device that an earlier configure saved, when this
    run is for the same device: at the saved address, or by its AirPort MAC.
    It says nothing about a new device."""
    record = request.selected_record
    named = {request.expected_airport_mac, record.airport_mac if record is not None else None} - {None}
    same_device = endpoint_host(request.existing.get("TC_HOST", "")) == endpoint_host(host)
    if not same_device and request.existing.get("TC_AIRPORT_MAC") not in named:
        return None
    return normalize_hardware_address(request.existing.get("TC_LAN_ROUTER_MAC", ""))


def enable_ssh_and_reprobe(
    connection: SshConnection,
    *,
    callbacks: OperationCallbacks | None = None,
    probe: Callable[[SshConnection], ProbedDeviceState] | None = None,
    record: BonjourResolvedService | None = None,
    before_enable: Callable[[str, bool], None] | None = None,
    ssh_error: str | None = None,
) -> tuple[SshConnection, ProbedDeviceState, bool]:
    """Turn SSH on through ACP, reboot, and probe again.
    `ssh_error`: port 22's failed connect, which may only not have answered.
    SSH that turns out to be on is probed as it is, and nothing is restarted.

    Returns the connection to the address SSH was turned on at, which moves
    when the device is found at a new address by its AirPort MAC, the new
    probe, and whether the device was restarted. SSH that did not open in time
    raises ConfigureFlowError with reboot.reboot_to_enable_ssh's code: whether
    the device came back at all decides what the user does next.
    """
    callbacks = callbacks or OperationCallbacks()
    if probe is None:
        probe = probe_connection_state
    callbacks.debug(
        configure_acp_enable_attempted=True,
        ssh_initially_reachable=False,
    )
    if connect_unanswered(ssh_error):
        callbacks.message(f"\n{SSH_UNANSWERED_MESSAGE} Checking AirPort ACP so SSH can be turned on...")
    else:
        callbacks.message("\nSSH is not reachable. Checking AirPort ACP so SSH can be turned on...")
    try:
        turned_on = enable_ssh_with_port_preflight(
            endpoint_host(connection.host),
            connection.password,
            callbacks=callbacks,
            record=record,
            before_enable=before_enable,
            home=home_of(connection),
            ssh_error=ssh_error,
        )
    except ACPAuthError:
        callbacks.debug(
            configure_acp_enable_succeeded=False,
            configure_retry_reason="acp_authentication_failed",
        )
        raise
    except ACPError:
        callbacks.debug(configure_acp_enable_succeeded=False)
        raise

    host = turned_on.host
    if host != endpoint_host(connection.host):
        connection = replace(connection, host=canonical_ssh_target(host))
    if turned_on.already_on:
        callbacks.debug(configure_ssh_already_on=True)
        callbacks.message("SSH is on after all, so nothing is restarted.")
        callbacks.stage("ssh_probe_after_acp")
        return connection, probe_connection_state(connection, ssh_works=True), False
    callbacks.debug(configure_acp_enable_succeeded=True)
    try:
        connection = followed(
            connection,
            reboot_to_enable_ssh(
                host, connection.password, wait=True, callbacks=callbacks,
                # The device's Wi-Fi name, for the hint if this Mac leaves it.
                wifi_name=record.properties.get("raNm") if record is not None else None,
                home=home_of(connection),
            ),
        )
    except RebootFlowError as exc:
        if exc.code not in SSH_ENABLE_FAILURE_CODES:
            raise
        callbacks.update(ssh_final_reachable=False)
        raise ConfigureFlowError(str(exc), code=exc.code) from exc

    callbacks.update(ssh_final_reachable=True)
    callbacks.stage("ssh_probe_after_acp")
    return connection, _probe_after_restart(connection, probe, callbacks), True


def _probe_after_restart(
    connection: SshConnection, probe: Callable[[SshConnection], ProbedDeviceState], callbacks: OperationCallbacks,
) -> ProbedDeviceState:
    """The probe of a device whose SSH was just seen open. One whose connection
    is lost is made again, as the runtime's checks are after a deploy
    (services.home_wait). Raises ConfigureFlowError when none got through:
    SSH is on by then, so trying again does not restart the device."""
    wait = HomeWait(endpoint_host(connection.host), home_of(connection), SSH_PROBE_AFTER_RESTART_SECONDS,
                    callbacks, "ssh_probe_after_acp", password=connection.password, extra=SSH_LOGIN_SECONDS)
    interrupted = "This computer's network changed, or it slept, during the check."
    why = interrupted
    try:
        while wait.remaining() > 0:
            if wait.away() and not wait.until_home():
                break
            start = wait.begin()
            try:
                with deadline.limit(wait.limit):
                    deadline.cap(None)
                    state = probe(connection)
                    if not state.probe_result.ssh_port_reachable:
                        deadline.cap(None)
                        state = probe_connection_state(connection, ssh_works=True)
                why = state.probe_result.error or state.probe_result.ssh_port_error or "No answer."
            except deadline.Expired:
                state, why = None, "Timed out."
            if wait.interrupted(start):
                state, why = None, interrupted
            if state and state.probe_result.ssh_status not in (SshAccessStatus.CLOSED, SshAccessStatus.TRANSPORT_FAILED):
                return state
            close_ssh_masters(endpoint_host(connection.host))
            if not wait.until_home():
                break
        callbacks.debug(configure_failure_reason="ssh_not_checked_after_restart", configure_probe_error=why)
        left = left_network_error(SshNetworkError(why), connection, came_back=True)
        if left is not None:
            raise ConfigureFlowError(left.message, code=left.code, detail=left.detail)
        raise ConfigureFlowError(
            "SSH is on and the device restarted, but it did not answer in time to be checked.",
            code=ErrorCode.SSH_ENABLED_NOT_CHECKED, detail=why,
        )
    finally:
        wait.clear()


def observed_device_identity(
    compatibility: DeviceCompatibility | None,
    *,
    record_airport_syap: str | None = None,
) -> ObservedDeviceIdentity:
    syap_source: SyapSource | None = "probed"
    syap = None if compatibility is None else compatibility.exact_syap
    if syap is None:
        syap = validated_value_or_empty(
            "TC_AIRPORT_SYAP",
            record_airport_syap or "",
            "Airport Utility syAP code",
        ) or None
        syap_source = "selected_record" if syap is not None else None

    model = None if compatibility is None else compatibility.exact_model
    if model is None and syap is not None:
        model = AIRPORT_SYAP_TO_MODEL.get(syap)

    return ObservedDeviceIdentity(
        syap=syap,
        syap_source=syap_source,
        model=model,
    )


def run_configure_flow(
    request: ConfigureFlowRequest,
    *,
    callbacks: OperationCallbacks | None = None,
    hooks: ConfigureFlowHooks | None = None,
) -> ConfigureFlowResult:
    callbacks = callbacks or OperationCallbacks()
    hooks = hooks or ConfigureFlowHooks()

    # What the record advertised, checked before the device is contacted; the
    # device's own syAP comes from the probe below.
    record_syap = request.selected_record.properties.get("syAP") if request.selected_record is not None else None
    if airport_syap_supported(record_syap) is False:
        callbacks.stage(CHECK_DEVICE_MODEL_STAGE)
        callbacks.debug(configure_failure_reason="unsupported_device")
        raise ConfigureFlowError(unsupported_syap_message(record_syap or ""), code=ErrorCode.UNSUPPORTED_DEVICE)

    values = build_configure_env_values(
        request.existing,
        host=request.host,
        password=request.password,
        ssh_opts=request.ssh_opts,
        configure_id=request.configure_id,
        internal_share_use_disk_root=request.internal_share_use_disk_root,
        smb_browse_compatibility=request.smb_browse_compatibility,
        mdns_advertise_afp=request.mdns_advertise_afp,
        any_protocol=request.any_protocol,
        require_smb_signing=request.require_smb_signing,
        require_smb_encryption=request.require_smb_encryption,
        disable_smb_encryption=request.disable_smb_encryption,
        fruit_metadata_netatalk=request.fruit_metadata_netatalk,
        vfs_aio_fork_enabled=request.vfs_aio_fork_enabled,
        debug_logging=request.debug_logging,
        ata_idle_seconds=request.ata_idle_seconds,
        ata_standby=request.ata_standby,
    )

    callbacks.stage("ssh_probe")
    host = request.host
    confirmed: tuple[str, AirportAcpReading] | None = None
    if request.expected_airport_mac:
        try:
            # One read: configure's own ACP preflight waits for a slow device,
            # and a second try would add 10 s before an address that is dead.
            confirmed = confirm_device_address(host, request.password, request.expected_airport_mac,
                                               callbacks, attempts=1)
            host = confirmed[0]
        except DeviceAccessError as exc:
            raise ConfigureFlowError(str(exc), code=exc.code) from exc
        values["TC_HOST"] = host
    elif request.saved_airport_macs:
        # ACP names the device before anything here changes it, SSH included.
        # The password check below reuses this read.
        reading = device_probe.read_airport_acp(host, request.password, attempts=1)
        if reading.password_matches and reading.airport_mac in request.saved_airport_macs:
            raise AirportAlreadySavedError(reading.airport_mac)
        confirmed = (host, reading)
    connection = SshConnection(
        host, request.password, request.ssh_opts, home=HomeNetwork(
            _saved_router_mac(request, host),
            airport_mac=request.expected_airport_mac or (confirmed[1].airport_mac if confirmed else None),
        ))
    probe_connection = request.probe or probe_connection_state
    probed_state = probe_connection(connection)
    if hooks.after_probe is not None:
        hooks.after_probe(connection, probed_state)
    probe = probed_state.probe_result

    # Set once this flow restarted the device to turn SSH on (below).
    restarted_for_ssh = False
    if not probe.ssh_port_reachable:
        if not request.enable_ssh:
            raise ConfigureFlowError("SSH is not reachable and enable_ssh is false.", code=ErrorCode.SSH_UNREACHABLE)
        works = hooks.before_enable_ssh(connection, probed_state) if hooks.before_enable_ssh is not None else None
        if works is not None:
            probed_state, probe = works, works.probe_result
    if not probe.ssh_port_reachable:
        try:
            connection, probed_state, restarted_for_ssh = enable_ssh_and_reprobe(
                connection,
                callbacks=callbacks,
                probe=probe_connection,
                record=request.selected_record,
                ssh_error=probe.ssh_port_error,
                before_enable=hooks.confirm_enable_ssh,
            )
        except ACPAuthError as exc:
            raise ConfigureFlowError(
                AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE,
                code=ErrorCode.AUTH_FAILED,
                debug=str(exc),
            ) from exc
        except AirportIdentityMismatchError as exc:
            raise ConfigureFlowError(str(exc), code=ErrorCode.DEVICE_IDENTITY_MISMATCH) from exc
        except RebootFlowError as exc:
            raise ConfigureFlowError(str(exc), code=exc.code) from exc
        # The device answered at a new address: that is the one to save.
        values["TC_HOST"] = connection.host
        if hooks.after_probe is not None:
            hooks.after_probe(connection, probed_state)
        probe = probed_state.probe_result
        if not probe.ssh_port_reachable:
            raise ConfigureFlowError("SSH did not become reachable after enabling via ACP.", code=ErrorCode.SSH_UNREACHABLE)

    # SSH accepts a password whose first 8 characters are right; every later
    # reboot goes through ACP, which wants all of it, so both must accept it.
    password_rejected = probe.ssh_status == SshAccessStatus.AUTH_REJECTED
    password_error = probe.error

    def acp_password_reading() -> AirportAcpReading:
        # The identity read above already told whether ACP takes the password,
        # when it reached the address SSH did and the device has not restarted
        # since.
        if (not restarted_for_ssh and confirmed is not None and confirmed[1].password_matches is not None
                and endpoint_host(confirmed[0]) == endpoint_host(connection.host)):
            return confirmed[1]
        return read_admin_password(connection)

    if probe.ssh_status == SshAccessStatus.OPEN_AUTHENTICATED:
        password_reading = acp_password_reading()
        callbacks.debug(**password_check_fields(password_reading))
        if password_reading.password_matches is False:
            password_rejected = True
            password_error = SSH_ONLY_PASSWORD_DEBUG
    if password_rejected:
        callbacks.update(ssh_final_reachable=probe.ssh_port_reachable)
        # SSH accepted a password ACP rejects (SSH_ONLY_PASSWORD_DEBUG): the
        # password is wrong.
        refusal = DeviceAccessError(AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE, code=ErrorCode.AUTH_FAILED,
                                    detail=password_error)
        if probe.ssh_status == SshAccessStatus.AUTH_REJECTED:
            # SSH rejected it: what ACP says of it tells why, as every command
            # says it (ssh_password_error), except for a user other than root,
            # whose login ACP says nothing of. A password ACP accepts is one
            # the device may not have applied yet, which re-entering it would
            # not fix, so saving it anyway is right then.
            not_root = ssh_user_not_root_error(connection, probe.error)
            if not_root is not None:
                refusal = not_root
            else:
                password_reading = acp_password_reading()
                callbacks.debug(**password_check_fields(password_reading))
                refusal = ssh_password_error(connection, probe.error, reading=password_reading)
            if refusal.code == ErrorCode.SSH_PASSWORD_NOT_APPLIED and restarted_for_ssh:
                # This flow just restarted the device, which applies its
                # settings: asking for another restart would not help.
                refusal = DeviceAccessError(SSH_PASSWORD_REJECTED_MESSAGE, code=ErrorCode.AUTH_FAILED,
                                            detail=probe.error)
        not_applied = refusal.code == ErrorCode.SSH_PASSWORD_NOT_APPLIED
        save = hooks.save_without_authentication
        if save is None or not save(probed_state, not_applied):
            raise ConfigureFlowError(refusal.message, code=refusal.code, debug=refusal.detail)
    elif probe.ssh_status == SshAccessStatus.OPEN_AUTHENTICATED:
        callbacks.debug(ssh_final_reachable=True)
        callbacks.update(ssh_final_reachable=True)
    elif probe.ssh_status == SshAccessStatus.ALGORITHM_NEGOTIATION_FAILED:
        callbacks.update(ssh_final_reachable=probe.ssh_port_reachable)
        raise ConfigureFlowError(
            probe.error or "SSH algorithm negotiation failed.",
            code=PROBE_STATUS_ERROR_CODES[probe.ssh_status],
        )
    elif probe.ssh_status == SshAccessStatus.CLIENT_FAILED:
        callbacks.update(ssh_final_reachable=probe.ssh_port_reachable)
        raise ConfigureFlowError(
            probe.error or "Local SSH client failed.",
            code=PROBE_STATUS_ERROR_CODES[probe.ssh_status],
        )
    elif probe.ssh_status in (SshAccessStatus.TRANSPORT_FAILED, SshAccessStatus.LOCAL_NETWORK_FILTERED):
        callbacks.update(ssh_final_reachable=probe.ssh_port_reachable)
        if probe.timeout is not None:
            # The device did not answer in time: the timeout stays the cause.
            raise ConfigureFlowError(probe.error or str(probe.timeout), code=ErrorCode.REMOTE_ERROR) from probe.timeout
        raise ConfigureFlowError(probe.error or "SSH transport failed.", code=PROBE_STATUS_ERROR_CODES[probe.ssh_status])
    elif probe.ssh_status == SshAccessStatus.DEVICE_PROBE_FAILED:
        callbacks.update(ssh_final_reachable=probe.ssh_port_reachable)
        raise ConfigureFlowError(
            probe.error or "Failed to probe device compatibility.",
            code=PROBE_STATUS_ERROR_CODES[probe.ssh_status],
        )
    else:
        callbacks.update(ssh_final_reachable=probe.ssh_port_reachable)
        raise ConfigureFlowError(probe.error or "SSH did not become reachable.", code=ErrorCode.SSH_UNREACHABLE)

    compatibility = probed_state.compatibility
    if compatibility is not None and not compatibility.supported:
        callbacks.debug(configure_failure_reason="unsupported_device")
        raise ConfigureFlowError(render_compatibility_message(compatibility), code=ErrorCode.UNSUPPORTED_DEVICE)

    identity = observed_device_identity(
        compatibility,
        record_airport_syap=record_syap,
    )
    airport_mac = probe.airport_mac if probe.ssh_authenticated else None
    gone = acpd.acpd_quit(connection, acpd.read_processes(connection)) if probe.ssh_authenticated and airport_mac is None else None
    if gone is not None:
        # The MAC comes from ACPd: without it the profile would be saved
        # with none, and the device needs a restart before anything works.
        callbacks.debug(configure_failure_reason="acpd_quit", acpd_problems=["quit"], **gone.details)
        raise ConfigureFlowError(
            f"{acpd.acpd_broken_message(gone.what, note=gone.note)} Its AirPort identity cannot be read.",
            code=ErrorCode.ACPD_QUIT,
        )
    # Where ACP did not name the device first, SSH does. Nothing is written
    # yet, though SSH may have been turned on if ACP answered only later. A
    # saved device's own run (an expected MAC) checks that MAC below instead.
    if not request.expected_airport_mac and airport_mac in request.saved_airport_macs:
        raise AirportAlreadySavedError(airport_mac)
    expected_mac = request.expected_airport_mac or (
        request.selected_record.airport_mac if request.selected_record is not None else None)
    if expected_mac and airport_mac and expected_mac != airport_mac:
        raise ConfigureFlowError("The device identity could not be confirmed.", code=ErrorCode.DEVICE_IDENTITY_MISMATCH)
    if identity.syap is not None:
        values["TC_AIRPORT_SYAP"] = identity.syap
    # Empty when the device could not say: a MAC kept from an earlier device
    # would send later commands looking for that one.
    values["TC_AIRPORT_MAC"] = airport_mac or ""
    # The router toward the device now, so a device that later answers
    # nothing is told apart from this computer being on another network
    # (checks.connection). None through a router or a VPN.
    values["TC_LAN_ROUTER_MAC"] = router_mac_toward(endpoint_host(values.get("TC_HOST") or connection.host)) or ""

    for removed_key, removed_reason in REMOVED_ENV_FILE_KEYS.items():
        if removed_key in request.existing:
            callbacks.message(f"Removing {removed_key} from {request.env_path}: {removed_reason}.")
    callbacks.stage("write_env")
    request.env_path.parent.mkdir(parents=True, exist_ok=True)
    write_configure_env_file(
        request.env_path,
        values,
        persist_password=request.persist_password,
        writer=request.write_env or write_env_file,
    )
    callbacks.update(
        configure_id=request.configure_id,
        device_syap=identity.syap,
        device_syap_source=identity.syap_source,
        device_model=identity.model,
    )

    return ConfigureFlowResult(
        values=values,
        host=connection.host,
        configure_id=request.configure_id,
        connection=connection,
        probe_state=probed_state,
        compatibility=compatibility,
        identity=identity,
        airport_mac=airport_mac,
    )


def _ata_idle_config_value(value: object) -> str:
    """The idle timer to save; refuses one the device would run as 300."""
    text = _optional_unsigned_config_value(value, "TC_ATA_IDLE_SECONDS")
    if text and int(text) > ATA_IDLE_MAX_SECONDS:
        raise ValueError(f"TC_ATA_IDLE_SECONDS must be no larger than {ATA_IDLE_MAX_SECONDS}")
    return text


def _optional_unsigned_config_value(value: object, key: str) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a non-negative integer")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"{key} must be a non-negative integer")
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer() or value < 0:
            raise ValueError(f"{key} must be a non-negative integer")
        return str(int(value))
    raw_value = str(value).strip()
    if raw_value == "":
        return ""
    if not raw_value.isdigit():
        raise ValueError(f"{key} must be a non-negative integer")
    return str(int(raw_value))


def build_configure_env_values(
    existing: dict[str, str],
    *,
    host: str,
    password: str,
    ssh_opts: str,
    configure_id: str,
    internal_share_use_disk_root: bool | None = None,
    smb_browse_compatibility: bool | None = None,
    mdns_advertise_afp: bool | None = None,
    any_protocol: bool | None = None,
    require_smb_signing: bool | None = None,
    require_smb_encryption: bool | None = None,
    disable_smb_encryption: bool | None = None,
    fruit_metadata_netatalk: bool | None = None,
    vfs_aio_fork_enabled: bool | None = None,
    debug_logging: bool | None = None,
    ata_idle_seconds: object | None = None,
    ata_standby: object | None = None,
) -> dict[str, str]:
    values = build_managed_config_env_values(
        existing,
        internal_share_use_disk_root=internal_share_use_disk_root,
        smb_browse_compatibility=smb_browse_compatibility,
        mdns_advertise_afp=mdns_advertise_afp,
        any_protocol=any_protocol,
        require_smb_signing=require_smb_signing,
        require_smb_encryption=require_smb_encryption,
        disable_smb_encryption=disable_smb_encryption,
        fruit_metadata_netatalk=fruit_metadata_netatalk,
        vfs_aio_fork_enabled=vfs_aio_fork_enabled,
        debug_logging=debug_logging,
        ata_idle_seconds=ata_idle_seconds,
        ata_standby=ata_standby,
    )
    values.update({
        "TC_HOST": host,
        "TC_PASSWORD": password,
        "TC_SSH_OPTS": ssh_opts,
        "TC_CONFIGURE_ID": configure_id,
    })
    return values


def build_managed_config_env_values(
    existing: dict[str, str],
    *,
    internal_share_use_disk_root: bool | None = None,
    smb_browse_compatibility: bool | None = None,
    mdns_advertise_afp: bool | None = None,
    any_protocol: bool | None = None,
    require_smb_signing: bool | None = None,
    require_smb_encryption: bool | None = None,
    disable_smb_encryption: bool | None = None,
    fruit_metadata_netatalk: bool | None = None,
    vfs_aio_fork_enabled: bool | None = None,
    debug_logging: bool | None = None,
    ata_idle_seconds: object | None = None,
    ata_standby: object | None = None,
) -> dict[str, str]:
    """Apply profile-managed settings without changing device identity or credentials."""
    smb = effective_smb_security(
        existing,
        any_protocol=any_protocol,
        require_smb_signing=require_smb_signing,
        require_smb_encryption=require_smb_encryption,
        disable_smb_encryption=disable_smb_encryption,
    )

    values = preserved_env_file_values(existing)
    values.update({
        "TC_INTERNAL_SHARE_USE_DISK_ROOT": "true" if (
            parse_bool(existing.get("TC_INTERNAL_SHARE_USE_DISK_ROOT", DEFAULTS["TC_INTERNAL_SHARE_USE_DISK_ROOT"]))
            if internal_share_use_disk_root is None
            else internal_share_use_disk_root
        ) else "false",
        "TC_SMB_BROWSE_COMPATIBILITY": "true" if (
            parse_bool(existing.get("TC_SMB_BROWSE_COMPATIBILITY", DEFAULTS["TC_SMB_BROWSE_COMPATIBILITY"]))
            if smb_browse_compatibility is None
            else smb_browse_compatibility
        ) else "false",
        "TC_MDNS_ADVERTISE_AFP": "true" if (
            parse_bool(existing.get("TC_MDNS_ADVERTISE_AFP", DEFAULTS["TC_MDNS_ADVERTISE_AFP"]))
            if mdns_advertise_afp is None
            else mdns_advertise_afp
        ) else "false",
        "TC_ANY_PROTOCOL": "true" if smb.any_protocol else "false",
        "TC_REQUIRE_SMB_SIGNING": "true" if smb.require_smb_signing else "false",
        "TC_REQUIRE_SMB_ENCRYPTION": "true" if smb.require_smb_encryption else "false",
        "TC_DISABLE_SMB_ENCRYPTION": "true" if smb.disable_smb_encryption else "false",
        "TC_FRUIT_METADATA_NETATALK": "true" if (
            parse_bool(existing.get("TC_FRUIT_METADATA_NETATALK", DEFAULTS["TC_FRUIT_METADATA_NETATALK"]))
            if fruit_metadata_netatalk is None
            else fruit_metadata_netatalk
        ) else "false",
        "TC_VFS_AIO_FORK_DISABLED": "false" if (
            vfs_aio_fork_enabled_in(existing) if vfs_aio_fork_enabled is None else vfs_aio_fork_enabled
        ) else "true",
        "TC_DEBUG_LOGGING": "true" if (
            parse_bool(existing.get("TC_DEBUG_LOGGING", DEFAULTS["TC_DEBUG_LOGGING"]))
            if debug_logging is None
            else debug_logging
        ) else "false",
        "TC_ATA_IDLE_SECONDS": (
            # One saved by an older release past ATA_IDLE_MAX_SECONDS is kept
            # as the 300 the device runs it as.
            device_ata_idle_seconds(
                existing_config_value_or_default(existing, "TC_ATA_IDLE_SECONDS", "ATA idle seconds")
            )
            if ata_idle_seconds is None
            else _ata_idle_config_value(ata_idle_seconds)
        ),
        "TC_ATA_STANDBY": (
            existing_config_value_or_default(existing, "TC_ATA_STANDBY", "ATA standby timer")
            if ata_standby is None
            else _optional_unsigned_config_value(ata_standby, "TC_ATA_STANDBY")
        ),
    })
    return values


def write_configure_env_file(
    path: Path,
    values: Mapping[str, str],
    *,
    persist_password: bool,
    writer: Callable[[Path, Mapping[str, str]], None] = write_env_file,
) -> None:
    output = dict(values)
    if not persist_password:
        output.pop("TC_PASSWORD", None)
    writer(path, output)
