from __future__ import annotations

import argparse
from typing import Optional

from timecapsulesmb.checks.connection import Verdict, interrupted
from timecapsulesmb.checks.home import HomeNetwork, home_of
from timecapsulesmb.checks.network import saved_router_mac
from timecapsulesmb.cli.context import CommandContext
from timecapsulesmb.cli.runtime import (
    add_config_argument,
    add_no_input_argument,
    add_no_wait_argument,
    confirm,
    no_input_enabled,
)
from timecapsulesmb.cli.util import color_red
from timecapsulesmb.core.config import ConfigError
from timecapsulesmb.core.install import tcapsule_command
from timecapsulesmb.core.net import endpoint_host
from timecapsulesmb.identity import ensure_install_id
from timecapsulesmb.integrations.acp import ACPConnectionError
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.services.runtime import connection_error, load_env_config, require_acpd_ready
from timecapsulesmb.services.set_ssh import (
    SetSshAction,
    SetSshResult,
    SetSshStatusResult,
    disable_set_ssh,
    enable_failure_code,
    enable_set_ssh,
    probe_set_ssh_status,
    select_set_ssh_action,
    settled_ssh_status,
    ssh_unanswered_question,
)
from timecapsulesmb.telemetry import TelemetryClient


def _update_fields_from_status(command_context: CommandContext, status: SetSshStatusResult) -> None:
    command_context.update_fields(
        acp_port_reachable=status.acp_port_reachable,
        ssh_port_reachable=status.ssh_port_reachable,
        ssh_disabled_likely=status.ssh_disabled_likely,
        ssh_initially_reachable=status.ssh_port_reachable,
    )


def _update_fields_from_result(command_context: CommandContext, result: SetSshResult) -> None:
    command_context.update_fields(
        set_ssh_action=result.action,
        ssh_final_reachable=result.ssh_final_reachable,
        ssh_verification_skipped=result.ssh_verification_skipped,
    )


class _SshLeftAlone(Exception):
    """SSH answers nobody, so it may be on already, and nobody agreed to a
    restart."""


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Use the configured device target from .env to enable SSH via ACP or disable SSH over SSH.")
    add_config_argument(parser)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--enable", action="store_true", help="Enable SSH via ACP if it is not already reachable")
    mode_group.add_argument("--disable", action="store_true", help="Disable SSH over SSH if it is currently reachable")
    mode_group.add_argument("--status", action="store_true", help="Report whether SSH is reachable without changing device state")
    parser.add_argument("--yes", action="store_true", help="Skip the question when SSH is already enabled or does not answer, and no mode was given")
    add_no_input_argument(parser)
    add_no_wait_argument(parser)
    args = parser.parse_args(argv)

    if args.status and args.no_wait:
        parser.error("--no-wait is not valid with --status")

    ensure_install_id()
    config = load_env_config(env_path=args.config, defaults={})
    telemetry = TelemetryClient.from_config(config)
    with CommandContext(telemetry, "set-ssh", "set_ssh_started", "set_ssh_finished", config=config, args=args) as command_context:
        command_context.set_stage("load_config")
        try:
            command_context.require_valid_config(profile="set_ssh_status" if args.status else "set_ssh")
        except ConfigError as exc:
            message = str(exc) or f"Missing {config.path} settings. Run '{tcapsule_command('configure')}' first."
            command_context.update_fields(set_ssh_action="missing_config")
            print(message)
            command_context.fail_with_error(message)
            return 1
        connection = None if args.status else command_context.resolve_env_connection()
        target_host = config.require("TC_HOST") if args.status else connection.host
        acp_host = endpoint_host(target_host)

        print(f"Using configured target from {config.path}: {target_host}")
        print(f"Probing SSH on {acp_host}:22 ...")
        command_context.set_stage("probe_ssh")
        status = probe_set_ssh_status(target_host)
        # An open port is taken at its word only where the device is; one that
        # does not open is judged before SSH is turned on.
        if args.status or args.disable or status.ssh_port_reachable:
            home = HomeNetwork(saved_router_mac(config)) if connection is None else home_of(connection)
            status = settled_ssh_status(status, home, say=print)
        ssh_open = status.ssh_port_reachable
        _update_fields_from_status(command_context, status)

        if args.status:
            command_context.update_fields(set_ssh_action="status", ssh_final_reachable=ssh_open)
            print("SSH enabled." if ssh_open else "SSH disabled.")
            command_context.succeed()
            return 0

        assert connection is not None
        action = select_set_ssh_action(
            explicit_enable=args.enable,
            explicit_disable=args.disable,
            ssh_open=ssh_open,
        )

        if action is SetSshAction.ENABLE_NOOP:
            command_context.update_fields(set_ssh_action=action.value, ssh_final_reachable=True)
            print("SSH already enabled.")
            command_context.succeed()
            return 0

        if action is SetSshAction.ENABLE:
            command_context.update_fields(set_ssh_action=action.value)
            print("SSH port 22 does not open from here. Asking the AirPort service about it...")

            def ask_first(host: str, unanswered: bool) -> None:
                # With no mode given, SSH is to be turned on only when it is off.
                if not unanswered or args.enable or args.yes:
                    return
                if no_input_enabled(args) or not confirm(
                    ssh_unanswered_question(host), default=False, eof_default=False, interrupt_default=False,
                ):
                    raise _SshLeftAlone

            try:
                result = enable_set_ssh(
                    connection,
                    no_wait=args.no_wait,
                    callbacks=command_context.to_operation_callbacks(),
                    initial=status,
                    before_enable=ask_first,
                )
            except _SshLeftAlone:
                command_context.update_fields(set_ssh_action="leave_unanswered")
                message = (
                    "SSH did not answer, so it may be on already. Nothing was changed. "
                    "Use `--enable` to turn it on anyway, which restarts the device."
                )
                print(message)
                if no_input_enabled(args):
                    command_context.fail_with_error(message)
                    return 1
                command_context.succeed()
                return 0
            except Exception as e:
                error_text = str(e)
                label = "Failed to enable SSH via ACP"
                message = f"{label}: {error_text}"
                print(color_red(f"{label}:"))
                # The same code as the app's, which picks the steps.
                code = enable_failure_code(e, command_context.debug_stage) if isinstance(e, ACPConnectionError) else None
                print(command_context.with_next_steps(error_text, e, code=code))
                command_context.fail_with_error(message)
                return 1

            _update_fields_from_result(command_context, result)
            if args.no_wait:
                print(result.summary.text)
            else:
                print("SSH is configured. You can connect as 'root' using the AirPort admin password.")
            command_context.succeed()
            return 0

        if action is SetSshAction.DISABLE_NOOP:
            command_context.update_fields(set_ssh_action=action.value, ssh_final_reachable=False)
            print("SSH already disabled.")
            command_context.succeed()
            return 0

        if action is SetSshAction.PROMPT_DISABLE:
            prompted = home_of(connection).observe()
            command_context.set_stage("prompt_disable_ssh")
            if not args.yes and no_input_enabled(args):
                message = (
                    "Running `set-ssh` in non-interactive legacy mode requires `--yes` "
                    "to disable SSH, or an explicit `--enable`, `--disable`, or `--status` mode."
                )
                print(message)
                command_context.fail_with_error(message)
                return 1
            if not args.yes:
                confirmed = confirm(
                    "SSH already enabled. Disable?",
                    default=False,
                    eof_default=False,
                    interrupt_default=False,
                )
            else:
                confirmed = True
            if not confirmed:
                command_context.update_fields(set_ssh_action="leave_enabled", ssh_final_reachable=True)
                print("Leaving SSH enabled.")
                command_context.succeed()
                return 0
            action = SetSshAction.DISABLE
            command_context.set_stage("probe_ssh")
            if not args.yes:
                home = home_of(connection)
                # Everything is looked at again, so a sleep did no harm.
                between = interrupted(target_host, home, prompted)
                if between is not None and between.verdict is not Verdict.SLEPT:
                    raise connection_error(between)
                status = settled_ssh_status(probe_set_ssh_status(target_host), home, say=print)
                if not status.ssh_port_reachable:
                    command_context.update_fields(set_ssh_action=SetSshAction.DISABLE_NOOP.value, ssh_final_reachable=False)
                    print("SSH already disabled.")
                    command_context.succeed()
                    return 0

        # Disabling SSH ends in an ACP reboot: check ACPd and the password
        # before SSH is turned off in the saved settings, but after the
        # prompt: the check can wait minutes for one of Apple's own programs
        # and stop it (services.acpd_release), and a "no" touches nothing.
        require_acpd_ready(connection, command_context.to_operation_callbacks(),
                           reading=command_context.reading_at(connection) if args.disable or args.yes else None)

        command_context.update_fields(set_ssh_action=action.value)
        try:
            result = disable_set_ssh(
                connection,
                no_wait=args.no_wait,
                callbacks=command_context.to_operation_callbacks(),
                initial=status,
            )
        except RebootFlowError as e:
            error_text = str(e)
            print(color_red("Failed to verify SSH disable:"))
            print(command_context.with_next_steps(error_text, e))
            command_context.fail_with_error(error_text)
            return 1
        except Exception as e:
            error_text = str(e)
            message = f"Failed to disable SSH over SSH: {error_text}"
            print(color_red("Failed to disable SSH over SSH:"))
            print(command_context.with_next_steps(error_text, e))
            command_context.fail_with_error(message)
            return 1

        _update_fields_from_result(command_context, result)
        if args.no_wait:
            print(result.summary.text)
        command_context.succeed()
        return 0

