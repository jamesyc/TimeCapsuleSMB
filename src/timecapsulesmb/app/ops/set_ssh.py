from __future__ import annotations

from timecapsulesmb.app.confirmations import build_confirmation, require_ssh_confirmation
from timecapsulesmb.app.context import AppOperationContext
from timecapsulesmb.checks.home import HomeNetwork, home_of
from timecapsulesmb.checks.network import saved_router_mac
from timecapsulesmb.app.contracts import set_ssh_payload
from timecapsulesmb.app.ops.common import load_request_config, refuse_if_local_network_denied, require_request_acpd_ready
from timecapsulesmb.core.error_codes import CodedError, ErrorCode
from timecapsulesmb.core.net import endpoint_host
from timecapsulesmb.integrations.acp import ACPAuthError, ACPConnectionError
from timecapsulesmb.services.app import AppOperationError, OperationResult, bool_param, string_param
from timecapsulesmb.services.credentials import saved_airport_mac
from timecapsulesmb.services.runtime import DeviceAccessError, learn_airport_identity, resolve_env_connection
from timecapsulesmb.services.set_ssh import (
    disable_set_ssh,
    enable_failure_code,
    enable_set_ssh,
    probe_set_ssh_status,
    settled_ssh_status,
    ssh_unanswered_question,
    status_at_home,
)


def set_ssh_operation(params: dict[str, object], context: AppOperationContext) -> OperationResult:
    action = string_param(params, "action", "status").strip().lower() or "status"
    config = load_request_config(params, context)
    host = config.require("TC_HOST")

    if action == "status":
        context.stage("probe_ssh")
        result = status_at_home(probe_set_ssh_status(host), HomeNetwork(saved_router_mac(config)))
        _update_status_fields(context, result)
        password = config.get("TC_PASSWORD")
        if result.acp_port_reachable and password and saved_airport_mac(config) is None:
            learn_airport_identity(host, password, context.to_operation_callbacks())
        return OperationResult(True, set_ssh_payload(result))

    if action not in {"enable", "disable"}:
        raise AppOperationError(f"Unsupported set-ssh action: {action}", code=ErrorCode.VALIDATION_FAILED)
    if action == "enable":
        # Enabling goes through ACP from this program, which macOS can block;
        # with SSH off, nothing else here could show that it does.
        refuse_if_local_network_denied(params, context)

    connection = resolve_env_connection(config)
    context.connection = connection
    acp_host = endpoint_host(connection.host)
    context.stage("probe_ssh")
    initial = probe_set_ssh_status(connection.host)
    _update_status_fields(context, initial)

    if action == "enable":
        def confirm_enable_ssh(answering_host: str, unanswered: bool) -> None:
            # Asked once ACP answers, so a device that does not is never offered a reboot.
            context.stage("confirm_enable_ssh")
            _require_enable_confirmation(
                params, context=context, connection_host=connection.host, acp_host=answering_host, unanswered=unanswered,
            )

        try:
            result = enable_set_ssh(
                connection,
                no_wait=bool_param(params, "no_wait"),
                callbacks=context.to_operation_callbacks(),
                initial=initial,
                before_enable=confirm_enable_ssh,
            )
        except AppOperationError:
            raise
        except DeviceAccessError as exc:
            raise AppOperationError(str(exc), code=exc.code) from exc
        except ACPAuthError as exc:
            raise AppOperationError(
                "The AirPort admin password did not work.",
                code=ErrorCode.AUTH_FAILED,
                debug=str(exc),
            ) from exc
        except ACPConnectionError as exc:
            code = enable_failure_code(exc, context.current_stage)
            message = f"Failed to enable SSH via ACP: {exc}" if code == ErrorCode.REMOTE_ERROR else str(exc)
            raise AppOperationError(message, code=code) from exc
        except Exception as exc:
            raise _failed("Failed to enable SSH via ACP", exc) from exc
    else:
        try:
            initial = settled_ssh_status(
                initial, home_of(connection), say=context.to_operation_callbacks().message)
        except DeviceAccessError as exc:
            raise AppOperationError(str(exc), code=exc.code) from exc
        if initial.ssh_port_reachable:
            # Disabling SSH ends in an ACP reboot: check ACPd and the password first.
            require_request_acpd_ready(context, connection)
            context.stage("confirm_disable_ssh")
            _require_disable_confirmation(params, context=context, connection_host=connection.host, acp_host=acp_host)
        try:
            result = disable_set_ssh(
                connection,
                no_wait=bool_param(params, "no_wait"),
                callbacks=context.to_operation_callbacks(),
                initial=initial,
            )
        except Exception as exc:
            raise _failed("Failed to disable SSH", exc) from exc

    context.update_fields(
        set_ssh_action=result.action,
        ssh_initially_reachable=result.ssh_initially_reachable,
        ssh_final_reachable=result.ssh_final_reachable,
        acp_port_reachable=result.acp_port_reachable,
        reboot_was_attempted=result.reboot_requested,
        ssh_verification_skipped=result.ssh_verification_skipped,
    )
    return OperationResult(True, set_ssh_payload(result))


def _failed(step: str, exc: Exception) -> AppOperationError:
    """An error that names its cause keeps it: each has steps of its own."""
    code = exc.code if isinstance(exc, CodedError) else None
    return AppOperationError(f"{step}: {exc}", code=code or ErrorCode.REMOTE_ERROR)


def _update_status_fields(context: AppOperationContext, result) -> None:
    context.update_fields(
        acp_host=result.host,
        acp_port_reachable=result.acp_port_reachable,
        ssh_port_reachable=result.ssh_port_reachable,
        ssh_disabled_likely=result.ssh_disabled_likely,
    )


def _require_enable_confirmation(
    params: dict[str, object],
    *,
    context: AppOperationContext,
    connection_host: str,
    acp_host: str,
    unanswered: bool,
) -> None:
    """`unanswered`: SSH answered nobody, so it may be on already."""
    question = f"Enable SSH using AirPort ACP on {acp_host} and reboot this AirPort device?"
    require_ssh_confirmation(
        params,
        build_confirmation(
            operation=context.operation,
            params=params,
            title="Enable SSH and reboot?",
            message=ssh_unanswered_question(acp_host) if unanswered else question,
            action_title="Enable SSH and reboot",
            risk="reboot",
            summary="Enable SSH through AirPort ACP and reboot the AirPort device",
            context={
                "ssh_action": "enable", "ssh_silent": unanswered, "airport_mac": home_of(context.connection).airport_mac,
                "host": connection_host,
                "acp_host": acp_host,
                "device_name": acp_host,
                "requires_reboot": True,
            },
            presentation_id="configure.enable_ssh_reboot_unanswered" if unanswered else "ssh_access.enable_reboot",
            presentation_values={
                "host": acp_host,
                "device_name": acp_host,
                "requires_reboot": True,
            },
        ),
    )


def _require_disable_confirmation(
    params: dict[str, object],
    *,
    context: AppOperationContext,
    connection_host: str,
    acp_host: str,
) -> None:
    require_ssh_confirmation(
        params,
        build_confirmation(
            operation=context.operation,
            params=params,
            title="Disable SSH and reboot?",
            message=f"Disable SSH on {acp_host} and reboot this AirPort device?",
            action_title="Disable SSH and reboot",
            risk="reboot",
            summary="Disable SSH and reboot the AirPort device",
            context={
                "ssh_action": "disable", "airport_mac": home_of(context.connection).airport_mac,
                "host": connection_host,
                "acp_host": acp_host,
                "device_name": acp_host,
                "requires_reboot": True,
            },
            presentation_id="ssh_access.disable_reboot",
            presentation_values={
                "host": acp_host,
                "device_name": acp_host,
                "requires_reboot": True,
            },
        ),
    )
