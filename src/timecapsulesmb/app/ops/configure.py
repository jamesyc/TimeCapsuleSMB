from __future__ import annotations

import uuid

from timecapsulesmb.app.context import AppOperationContext
from timecapsulesmb.transport.local import normalize_hardware_address
from timecapsulesmb.app.ops.common import refuse_if_local_network_denied
from timecapsulesmb.app.confirmations import build_confirmation, require_confirmation
from timecapsulesmb.app.contracts import configure_payload
from timecapsulesmb.core.config import (
    DEFAULTS,
    effective_smb_security,
    parse_bool,
    parse_env_file,
    vfs_aio_fork_enabled_in,
)
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.net import canonical_ssh_target, endpoint_host
from timecapsulesmb.core.paths import resolve_app_paths
from timecapsulesmb.device.probe import probe_connection_state
from timecapsulesmb.integrations.acp import ACPConnectionError, ACPError
from timecapsulesmb.services.app import (
    AppOperationError,
    OperationResult,
    bool_param,
    config_path,
    jsonable,
    optional_bool_param,
    require_string_param,
    string_param,
)
from timecapsulesmb.services import configure as configure_service
from timecapsulesmb.services.acp_ssh import ACPDeviceOffNetworkError
from timecapsulesmb.services.configure import (
    AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE,
    AirportAlreadySavedError,
    build_managed_config_env_values,
    ConfigureFlowError,
    ConfigureFlowHooks,
    ConfigureFlowRequest,
    write_configure_env_file,
)
from timecapsulesmb.services.configure_target import ConfigureTargetError, resolve_configure_target
from timecapsulesmb.services.credentials import request_airport_mac, request_saved_airport_macs
from timecapsulesmb.core.summaries import Summary


SETTINGS_SYNCHRONIZED = Summary("settings_synchronized", "Device profile settings synchronized.")


def selected_record_name(params: dict[str, object]) -> str:
    selected = params.get("selected_record")
    if not isinstance(selected, dict):
        return ""
    name = str(selected.get("name") or "").strip()
    return name


def require_enable_ssh_confirmation(
    params: dict[str, object], *, host: str, unanswered: bool = False, device_name: str | None = None,
) -> None:
    """Ask before ACP turns SSH on and reboots. `unanswered`: SSH's port did
    not answer rather than refuse, so SSH may be on already. `device_name`:
    the name of the record the host came from, as a typed device name has."""
    device_name = device_name or selected_record_name(params) or endpoint_host(host)
    if unanswered:
        message = (
            f"SSH on {device_name} did not answer. It may be turned off, or the device or the connection may be "
            "slow. Enable SSH using AirPort ACP and reboot this AirPort device? If SSH was already on, the "
            "restart changes nothing."
        )
    else:
        message = f"SSH is closed on {device_name}. Enable SSH using AirPort ACP and reboot this AirPort device?"
    require_confirmation(
        params,
        build_confirmation(
            operation="configure",
            params=params,
            title="Enable SSH and reboot?",
            message=message,
            action_title="Enable SSH and reboot",
            risk="reboot",
            summary="Enable SSH through AirPort ACP and reboot the AirPort device",
            context={
                "host": host,
                "device_name": device_name,
                "requires_reboot": True,
            },
            presentation_id="configure.enable_ssh_reboot_unanswered" if unanswered else "configure.enable_ssh_reboot",
            presentation_values={
                "device_name": device_name,
                "requires_reboot": True,
            },
        ),
    )


def update_config_settings_operation(
    params: dict[str, object],
    context: AppOperationContext,
) -> OperationResult:
    """Synchronize app-managed profile settings without contacting the device."""
    context.stage("load_existing_config")
    env_path = resolve_app_paths(config_path=config_path(params)).config_path
    if not env_path.is_file():
        raise AppOperationError(
            f"Missing device configuration file: {env_path}",
            code=ErrorCode.CONFIG_ERROR,
        )
    existing = parse_env_file(env_path)
    if not existing.get("TC_HOST", "").strip():
        raise AppOperationError(
            f"Missing required setting in {env_path}: TC_HOST",
            code=ErrorCode.CONFIG_ERROR,
        )
    try:
        values = build_managed_config_env_values(
            existing,
            internal_share_use_disk_root=optional_bool_param(params, "internal_share_use_disk_root"),
            smb_browse_compatibility=optional_bool_param(params, "smb_browse_compatibility"),
            mdns_advertise_afp=optional_bool_param(params, "mdns_advertise_afp"),
            any_protocol=optional_bool_param(params, "any_protocol"),
            require_smb_signing=optional_bool_param(params, "require_smb_signing"),
            require_smb_encryption=optional_bool_param(params, "require_smb_encryption"),
            disable_smb_encryption=optional_bool_param(params, "disable_smb_encryption"),
            fruit_metadata_netatalk=optional_bool_param(params, "fruit_metadata_netatalk"),
            vfs_aio_fork_enabled=optional_bool_param(params, "vfs_aio_fork_enabled"),
            debug_logging=optional_bool_param(params, "debug_logging"),
            ata_idle_seconds=params.get("ata_idle_seconds") if "ata_idle_seconds" in params else None,
            ata_standby=params.get("ata_standby") if "ata_standby" in params else None,
        )
    except ValueError as exc:
        raise AppOperationError(str(exc), code=ErrorCode.VALIDATION_FAILED) from exc

    context.stage("write_env")
    write_configure_env_file(
        env_path,
        values,
        persist_password="TC_PASSWORD" in existing,
    )
    context.values = values
    return OperationResult(True, {
        "config_path": str(env_path),
        **SETTINGS_SYNCHRONIZED.fields(),
    })


# How the app found a changed address: by the saved MAC, by the saved name
# (a profile from before the MAC was saved), or typed in. Telemetry only.
ADDRESS_SOURCES = frozenset({"mac", "name", "manual"})


def configure_operation(params: dict[str, object], context: AppOperationContext) -> OperationResult:
    address_source = params.get("address_source")
    if address_source in ADDRESS_SOURCES:
        context.update_fields(address_source=address_source)
    refuse_if_local_network_denied(params, context)

    context.stage("load_existing_config")
    app_paths = resolve_app_paths(config_path=config_path(params))
    env_path = app_paths.config_path
    existing = parse_env_file(env_path)
    # The router the app saved with the profile, newer than the one an earlier
    # configure wrote: it judges an address where nothing answers.
    router = params.get("lan_router_mac")
    if isinstance(router, str) and (router_mac := normalize_hardware_address(router)) is not None:
        existing = {**existing, "TC_LAN_ROUTER_MAC": router_mac}
    configure_id = str(uuid.uuid4())
    ssh_opts = string_param(params, "ssh_opts", existing.get("TC_SSH_OPTS", DEFAULTS["TC_SSH_OPTS"]))
    selected_record = params.get("selected_record")
    # Before resolving: a rejected record (only link-local addresses, v3.1.1
    # telemetry) must still report which addresses the device advertised.
    if isinstance(selected_record, dict):
        context.add_debug_fields(selected_bonjour_record=selected_record)
    try:
        target = resolve_configure_target(
            explicit_host=string_param(params, "host"),
            selected_record=selected_record if isinstance(selected_record, dict) else None,
            existing=existing,
            ssh_opts=ssh_opts,
            callbacks=context.to_operation_callbacks(),
        )
    except ConfigureTargetError as exc:
        raise AppOperationError(exc.message, code=exc.code, detail=exc.detail) from exc
    except ValueError as exc:
        raise AppOperationError(str(exc), code=ErrorCode.VALIDATION_FAILED) from exc
    host = target.host
    password = require_string_param(params, "password")
    context.add_debug_fields(configure_target_source=target.source)
    try:
        smb = effective_smb_security(
            existing,
            any_protocol=optional_bool_param(params, "any_protocol"),
            require_smb_signing=optional_bool_param(params, "require_smb_signing"),
            require_smb_encryption=optional_bool_param(params, "require_smb_encryption"),
            disable_smb_encryption=optional_bool_param(params, "disable_smb_encryption"),
        )
    except ValueError as exc:
        raise AppOperationError(str(exc), code=ErrorCode.VALIDATION_FAILED) from exc

    def confirm_enable_ssh(acp_host: str, unanswered: bool) -> None:
        # Name the address ACP answered at: the device may have moved.
        context.stage("confirm_enable_ssh")
        located = host if acp_host == endpoint_host(host) else canonical_ssh_target(acp_host)
        record_name = target.selected_record.name if target.selected_record is not None else None
        require_enable_ssh_confirmation(params, host=located, unanswered=unanswered, device_name=record_name)

    def probe_for_context(connection):
        context.connection = connection
        probed_state = probe_connection_state(connection)
        context.apply_probe_state(probed_state)
        return probed_state

    def apply_probe_to_context(connection, probed_state) -> None:
        context.connection = connection
        context.apply_probe_state(probed_state)

    try:
        result = configure_service.run_configure_flow(
            ConfigureFlowRequest(
                existing=existing,
                env_path=env_path,
                host=host,
                password=password,
                ssh_opts=ssh_opts,
                configure_id=configure_id,
                persist_password=bool_param(params, "persist_password"),
                selected_record=target.selected_record,
                expected_airport_mac=request_airport_mac(params),
                saved_airport_macs=request_saved_airport_macs(params),
                enable_ssh=bool_param(params, "enable_ssh", True),
                internal_share_use_disk_root=bool_param(
                    params,
                    "internal_share_use_disk_root",
                    parse_bool(existing.get("TC_INTERNAL_SHARE_USE_DISK_ROOT", DEFAULTS["TC_INTERNAL_SHARE_USE_DISK_ROOT"])),
                ),
                smb_browse_compatibility=bool_param(
                    params,
                    "smb_browse_compatibility",
                    parse_bool(existing.get("TC_SMB_BROWSE_COMPATIBILITY", DEFAULTS["TC_SMB_BROWSE_COMPATIBILITY"])),
                ),
                mdns_advertise_afp=bool_param(
                    params,
                    "mdns_advertise_afp",
                    parse_bool(existing.get("TC_MDNS_ADVERTISE_AFP", DEFAULTS["TC_MDNS_ADVERTISE_AFP"])),
                ),
                any_protocol=smb.any_protocol,
                require_smb_signing=smb.require_smb_signing,
                require_smb_encryption=smb.require_smb_encryption,
                disable_smb_encryption=smb.disable_smb_encryption,
                fruit_metadata_netatalk=bool_param(
                    params,
                    "fruit_metadata_netatalk",
                    parse_bool(existing.get("TC_FRUIT_METADATA_NETATALK", DEFAULTS["TC_FRUIT_METADATA_NETATALK"])),
                ),
                vfs_aio_fork_enabled=bool_param(
                    params,
                    "vfs_aio_fork_enabled",
                    vfs_aio_fork_enabled_in(existing),
                ),
                debug_logging=bool_param(
                    params,
                    "debug_logging",
                    parse_bool(existing.get("TC_DEBUG_LOGGING", DEFAULTS["TC_DEBUG_LOGGING"])),
                ),
                ata_idle_seconds=params.get("ata_idle_seconds") if "ata_idle_seconds" in params else None,
                ata_standby=params.get("ata_standby") if "ata_standby" in params else None,
                probe=probe_for_context,
            ),
            callbacks=context.to_operation_callbacks(),
            hooks=ConfigureFlowHooks(
                after_probe=apply_probe_to_context,
                confirm_enable_ssh=confirm_enable_ssh,
            ),
        )
    except AirportAlreadySavedError as exc:
        # A typed name led to the saved device's address: Add Device runs
        # again there, not by the name, which would search for it again.
        found = {"host": host} if target.source == "device_name" else {}
        raise AppOperationError(str(exc), code=exc.code, detail=exc.detail,
                                details={"airport_mac": exc.airport_mac, **found}) from exc
    except ConfigureFlowError as exc:
        if exc.code == ErrorCode.AUTH_FAILED:
            raise AppOperationError(
                AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE,
                code=ErrorCode.AUTH_FAILED,
                debug=exc.debug,
            ) from exc
        if exc.code == ErrorCode.SSH_COMPATIBILITY_FAILED:
            raise AppOperationError(str(exc), code=ErrorCode.SSH_COMPATIBILITY_FAILED) from exc
        # The restart that turns SSH on: each ending has guidance of its own
        # (services.reboot), which a generic remote_error would hide.
        if exc.code in (
            ErrorCode.SSH_ENABLE_TIMEOUT, ErrorCode.SSH_CLOSED_AFTER_RESTART, ErrorCode.RESTART_STUCK,
            ErrorCode.CLIENT_LEFT_NETWORK, ErrorCode.REBOOT_NOT_STARTED, ErrorCode.REBOOT_NOT_REQUESTED,
            ErrorCode.ACPD_BROKEN,
        ):
            raise AppOperationError(str(exc), code=exc.code) from exc
        # An SSH login that failed in a way of its own, as deploy reports it.
        if exc.code in (ErrorCode.DEVICE_IDENTITY_MISMATCH, ErrorCode.LOCAL_NETWORK_FILTERED, ErrorCode.SSH_CLIENT_FAILED,
                        ErrorCode.ACPD_QUIT, ErrorCode.SSH_TRANSPORT_FAILED, ErrorCode.DEVICE_PROBE_FAILED,
                        ErrorCode.SSH_PASSWORD_NOT_APPLIED):
            raise AppOperationError(str(exc), code=exc.code) from exc
        if exc.code == ErrorCode.UNSUPPORTED_DEVICE:
            raise AppOperationError(str(exc), code=ErrorCode.UNSUPPORTED_DEVICE) from exc
        raise AppOperationError(str(exc), code=ErrorCode.REMOTE_ERROR) from exc
    except ValueError as exc:
        raise AppOperationError(str(exc), code=ErrorCode.VALIDATION_FAILED) from exc
    except ACPDeviceOffNetworkError as exc:
        raise AppOperationError(str(exc), code=exc.code) from exc
    except ACPConnectionError as exc:
        if context.current_stage == "acp_port_probe":
            # The telemetry dashboard groups these failures by this prefix.
            raise AppOperationError(
                f"No AirPort ACP service responded at this address: {exc}",
                code=exc.code or ErrorCode.REMOTE_ERROR,
            ) from exc
        raise AppOperationError(f"Failed to enable SSH via ACP: {exc}", code=ErrorCode.REMOTE_ERROR) from exc
    except ACPError as exc:
        raise AppOperationError(f"Failed to enable SSH via ACP: {exc}", code=ErrorCode.REMOTE_ERROR) from exc

    context.connection = result.connection
    context.apply_probe_state(result.probe_state)
    context.values = result.values
    return OperationResult(True, configure_payload(
        config_path=str(env_path),
        host=result.host,
        configure_id=configure_id,
        ssh_authenticated=True,
        device_syap=result.identity.syap,
        device_model=result.identity.model,
        compatibility=jsonable(result.compatibility) if result.compatibility is not None else None,
        airport_mac=result.airport_mac,
    ))
