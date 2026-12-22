from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Optional

from timecapsulesmb.configure_defaults import validated_value_or_empty
from timecapsulesmb.core.config import (
    ATA_IDLE_MAX_SECONDS,
    AppConfig,
    CONFIG_VALIDATORS,
    ConfigError,
    DEFAULTS,
    effective_smb_security,
    parse_env_file,
)
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.cli.context import CommandContext
from timecapsulesmb.cli.runtime import (
    add_boolean_override_arguments,
    add_config_argument,
    add_no_input_argument,
    add_password_source_arguments,
    confirm as confirm_prompt,
    no_input_enabled,
    print_json,
    read_password_source_args,
    read_terminal_line,
)
from timecapsulesmb.core.errors import missing_dependency_message, missing_required_python_module
from timecapsulesmb.core.install import tcapsule_command
from timecapsulesmb.core.paths import resolve_app_paths
from timecapsulesmb.identity import ensure_install_id
from timecapsulesmb.checks.connection import Attempt, Verdict, diagnose
from timecapsulesmb.checks.home import home_of
from timecapsulesmb.services import configure as configure_service
from timecapsulesmb.services.configure import build_configure_env_values, write_configure_env_file
from timecapsulesmb.services.set_ssh import ssh_unanswered_question
from timecapsulesmb.services.configure_target import (
    ConfigureTargetError,
    reachable_record_host,
    resolve_configure_target,
)
from timecapsulesmb.device.compat import airport_syap_supported, unsupported_syap_message, unsupported_syaps
from timecapsulesmb.device.probe import (
    ProbedDeviceState,
    probe_connection_state,
)
from timecapsulesmb.discovery.bonjour import (
    BonjourResolvedService,
    AIRPORT_SERVICE,
    DEFAULT_BROWSE_TIMEOUT_SEC,
    BonjourQueryDiagnostics,
    discover_snapshot_detailed,
    discovered_record_has_only_link_local_ips,
    discovered_record_root_host,
)
from timecapsulesmb.telemetry import TelemetryClient
from timecapsulesmb.transport.ssh import SshConnection
from timecapsulesmb.integrations.acp import ACPError
from timecapsulesmb.cli.util import color_red, color_cyan

REQUIRED_PYTHON_MODULES = ("zeroconf",)


class ScriptedConfigureInputError(RuntimeError):
    pass


def non_negative_integer_arg(value: str) -> str:
    if not value.isdigit():
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return str(int(value))


def ata_idle_seconds_arg(value: str) -> str:
    text = non_negative_integer_arg(value)
    if int(text) > ATA_IDLE_MAX_SECONDS:
        raise argparse.ArgumentTypeError(f"must be no larger than {ATA_IDLE_MAX_SECONDS}")
    return text


CONFIGURE_NONINTERACTIVE_MESSAGE = (
    "configure needs answers but no input was read. Run it in a terminal, or pass "
    "them as options: tcapsule configure --no-input --host root@<device IP> "
    "--password-stdin (or --password-env NAME / --password-file PATH)."
)


def prompt(label: str, default: str, secret: bool) -> str:
    suffix = f" [{color_cyan(default)}]" if default and not secret else ""
    text = f"{label}{suffix}: "
    while True:
        value = read_terminal_line(text, secret=secret, noninteractive_message=CONFIGURE_NONINTERACTIVE_MESSAGE)
        if value != "":
            return value
        if default != "":
            return default
        if secret:
            print(f"{label} cannot be blank.")
            continue
        return default


def confirm(prompt_text: str, default_no: bool = False) -> bool:
    return confirm_prompt(prompt_text, default=not default_no, eof_default=False)


def record_has_unsupported_model(record: BonjourResolvedService) -> bool:
    return airport_syap_supported(record.properties.get("syAP")) is False


def list_devices(records: Sequence[BonjourResolvedService]) -> None:
    print("Found devices:")
    for i, record in enumerate(records, start=1):
        pref = record.display_host() or "-"
        ipv4 = ",".join(record.ipv4) if record.ipv4 else "-"
        ipv6 = ",".join(record.ipv6) if record.ipv6 else "-"
        support = " | not supported (not a Time Capsule or AirPort Extreme)" if record_has_unsupported_model(record) else ""
        print(f"  {i}. {record.name} | host: {pref} | IPv4: {ipv4} | IPv6: {ipv6}{support}")


def choose_device(records: Sequence[BonjourResolvedService]) -> Optional[BonjourResolvedService]:
    while True:
        try:
            raw = read_terminal_line("Select a device by number (q to skip discovery): ").strip()
        except EOFError:
            # End of input (Ctrl-D or a closed stdin) skips discovery; a closed
            # stdin then fails at the SSH target prompt. Letting it escape
            # would reach the except Exception around discovery and be
            # reported as an mDNS failure.
            return None
        if raw.lower() in {"q", "quit", "exit"}:
            return None
        if not raw.isdigit():
            print("Please enter a valid number.")
            continue
        idx = int(raw)
        if not (1 <= idx <= len(records)):
            print("Out of range.")
            continue
        record = records[idx - 1]
        if record_has_unsupported_model(record):
            # Ask again rather than exit, so the user can pick their Time Capsule.
            print(unsupported_syap_message(record.properties.get("syAP") or ""))
            print("Choose another device, or q to skip discovery.")
            continue
        return record


def discover_default_record(
    existing: dict[str, str],
    *,
    on_diagnostics: Callable[[BonjourQueryDiagnostics], None] | None = None,
    on_unsupported_syaps: Callable[[list[str]], None] | None = None,
) -> Optional[BonjourResolvedService]:
    print("Attempting to discover Time Capsule/Airport Extreme devices on the local network via mDNS...", flush=True)
    snapshot, diagnostics = discover_snapshot_detailed(AIRPORT_SERVICE, timeout=DEFAULT_BROWSE_TIMEOUT_SEC)
    if on_diagnostics is not None:
        on_diagnostics(diagnostics)
    records = snapshot.resolved
    unsupported = unsupported_syaps(record.properties.get("syAP") for record in records)
    if unsupported and on_unsupported_syaps is not None:
        on_unsupported_syaps(unsupported)
    if not records:
        print("No Time Capsule/Airport Extreme devices discovered. Falling back to manual SSH target entry.\n", flush=True)
        return None
    list_devices(records)
    selected = choose_device(records)
    if selected is None:
        existing_target = validated_value_or_empty(
            "TC_HOST",
            existing.get("TC_HOST", ""),
            "Device SSH target",
        ) or DEFAULTS["TC_HOST"]
        print(f"Discovery skipped. Falling back to {existing_target}.\n", flush=True)
        return None

    selected_host = selected.display_host() or "manual SSH target required"
    print(f"Selected: {selected.name} ({selected_host})\n", flush=True)
    return selected


def exception_summary(exc: BaseException) -> str:
    message = str(exc)
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def prompt_ssh_target_value(
    existing: dict[str, str],
    values: dict[str, str],
    discovered_host: Optional[str],
    ssh_opts: str,
) -> str:
    host_default = values.get("TC_HOST") or discovered_host or validated_value_or_empty(
        "TC_HOST",
        existing.get("TC_HOST", ""),
        "Device SSH target",
    ) or DEFAULTS["TC_HOST"]
    while True:
        candidate = prompt_valid_config_value("TC_HOST", "Device SSH target", host_default)
        try:
            return configure_service.configure_ssh_target(candidate, ssh_opts)
        except ValueError as exc:
            print(str(exc))
        host_default = candidate


def prompt_host_and_password(
    existing: dict[str, str],
    values: dict[str, str],
    discovered_host: Optional[str],
    ssh_opts: str,
) -> None:
    password_default = values.get("TC_PASSWORD", existing.get("TC_PASSWORD", ""))
    values["TC_HOST"] = prompt_ssh_target_value(existing, values, discovered_host, ssh_opts)
    values["TC_PASSWORD"] = prompt("Device root password", password_default, True)


def _validate_config_value(key: str, label: str, value: str) -> str | None:
    validator = CONFIG_VALIDATORS.get(key)
    if validator is None:
        return None
    return validator(value, label)


def _scripted_ssh_target_value(
    existing: dict[str, str],
    *,
    host_arg: str | None,
    ssh_opts: str,
) -> tuple[str | None, str | None]:
    candidate = host_arg or validated_value_or_empty(
        "TC_HOST",
        existing.get("TC_HOST", ""),
        "Device SSH target",
    )
    if not candidate:
        return None, "configure --no-input requires --host or an existing valid TC_HOST in the config file."
    validation_error = _validate_config_value("TC_HOST", "Device SSH target", candidate)
    if validation_error is not None:
        return None, validation_error
    try:
        return configure_service.configure_ssh_target(candidate, ssh_opts), None
    except ValueError as exc:
        return None, str(exc)


def _scripted_password_value(existing: dict[str, str], args: argparse.Namespace) -> str:
    try:
        password = read_password_source_args(args)
    except ConfigError as exc:
        raise ScriptedConfigureInputError(str(exc)) from exc
    if password is None:
        password = existing.get("TC_PASSWORD", "")
    if not password:
        raise ScriptedConfigureInputError(
            "configure --no-input requires a device password from --password-env, "
            "--password-file, --password-stdin, or an existing TC_PASSWORD."
        )
    return password


def populate_scripted_host_and_password(
    existing: dict[str, str],
    values: dict[str, str],
    args: argparse.Namespace,
    ssh_opts: str,
) -> None:
    host, host_error = _scripted_ssh_target_value(existing, host_arg=args.host, ssh_opts=ssh_opts)
    if host_error is not None:
        raise ScriptedConfigureInputError(host_error)
    assert host is not None
    password = _scripted_password_value(existing, args)
    values["TC_HOST"] = host
    values["TC_PASSWORD"] = password


def prompt_valid_config_value(key: str, label: str, current: str, secret: bool = False) -> str:
    validator = CONFIG_VALIDATORS.get(key)
    while True:
        candidate = prompt(label, current, secret)
        if validator is not None:
            error = validator(candidate, label)
            if error:
                print(error)
                continue
        return candidate


def print_syap_choice(identity: configure_service.ObservedDeviceIdentity) -> None:
    if identity.syap_source == "selected_record":
        print(f"Using TC_AIRPORT_SYAP from the selected device: {identity.syap}")
    else:
        print(f"Using probed TC_AIRPORT_SYAP: {identity.syap}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Create or update the local TimeCapsuleSMB .env configuration.")
    add_config_argument(parser)
    add_no_input_argument(parser)
    add_password_source_arguments(parser)
    parser.add_argument("--host", help="Device SSH target, for example root@192.168.1.10")
    parser.add_argument("--skip-discovery", action="store_true", help="Skip Bonjour discovery and use the supplied or saved SSH target")
    parser.add_argument("--yes", action="store_true", help="Approve enabling SSH via ACP when SSH is closed")
    ssh_group = parser.add_mutually_exclusive_group()
    ssh_group.add_argument("--enable-ssh", action="store_true", help="Enable SSH via ACP if SSH is closed")
    ssh_group.add_argument("--no-enable-ssh", action="store_true", help="Fail instead of enabling SSH via ACP if SSH is closed")
    parser.add_argument("--json", action="store_true", help="Output a machine-readable configure result")
    # Python 3.9 argparse can fail while formatting usage when a visible option
    # follows fully suppressed mutually exclusive groups. Keep these public flags
    # before the internal-only groups below.
    add_boolean_override_arguments(
        parser,
        dest="require_smb_signing",
        positive_flags=("--require-smb-signing",),
        negative_flags=("--no-require-smb-signing",),
        help="Require every SMB client to sign its traffic",
    )
    add_boolean_override_arguments(
        parser,
        dest="require_smb_encryption",
        positive_flags=("--require-smb-encryption",),
        negative_flags=("--no-require-smb-encryption",),
        help="Require encrypted SMB3 connections",
    )
    add_boolean_override_arguments(
        parser,
        dest="disable_smb_encryption",
        positive_flags=("--disable-smb-encryption",),
        negative_flags=("--no-disable-smb-encryption",),
        help="Turn off SMB encryption, so no client can use it",
        hidden_positive_flags=("--force-disable-smb-signing-and-encryption", "--disable-smb-security"),
        hidden_negative_flags=("--no-force-disable-smb-signing-and-encryption", "--no-disable-smb-security"),
    )
    add_boolean_override_arguments(
        parser,
        dest="internal_share_use_disk_root",
        positive_flags=("--internal-share-use-disk-root",),
        negative_flags=("--no-internal-share-use-disk-root",),
    )
    add_boolean_override_arguments(
        parser,
        dest="smb_browse_compatibility",
        positive_flags=("--smb-browse-compatibility",),
        negative_flags=("--no-smb-browse-compatibility",),
    )
    add_boolean_override_arguments(
        parser,
        dest="mdns_advertise_afp",
        positive_flags=("--mdns-advertise-afp",),
        negative_flags=("--no-mdns-advertise-afp",),
    )
    add_boolean_override_arguments(
        parser,
        dest="any_protocol",
        positive_flags=("--any-protocol",),
        negative_flags=("--no-any-protocol",),
    )
    add_boolean_override_arguments(
        parser,
        dest="vfs_aio_fork_enabled",
        positive_flags=("--enable-vfs-aio-fork",),
        negative_flags=("--disable-vfs-aio-fork",),
    )
    add_boolean_override_arguments(
        parser,
        dest="fruit_metadata_netatalk",
        positive_flags=("--netatalk",),
        negative_flags=("--no-netatalk",),
    )
    add_boolean_override_arguments(
        parser,
        dest="debug_logging",
        positive_flags=("--debug-logging",),
        negative_flags=("--no-debug-logging",),
    )
    parser.add_argument("--ata-idle-seconds", type=ata_idle_seconds_arg, metavar="SECONDS", help=argparse.SUPPRESS)
    parser.add_argument("--ata-standby", type=non_negative_integer_arg, metavar="SECONDS", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.json and not no_input_enabled(args):
        parser.error("--json requires --no-input")

    ensure_install_id()
    env_path = resolve_app_paths(config_path=args.config).config_path
    env_exists = env_path.exists()
    existing = parse_env_file(env_path)
    any_protocol = args.any_protocol
    vfs_aio_fork_enabled = args.vfs_aio_fork_enabled
    require_smb_signing = args.require_smb_signing
    require_smb_encryption = args.require_smb_encryption
    disable_smb_encryption = args.disable_smb_encryption
    try:
        effective_smb_security(
            existing,
            any_protocol=any_protocol,
            require_smb_encryption=require_smb_encryption,
            disable_smb_encryption=disable_smb_encryption,
        )
    except ValueError as exc:
        parser.error(str(exc))
    configure_id = str(uuid.uuid4())
    telemetry_values = dict(existing)
    telemetry_values["TC_CONFIGURE_ID"] = configure_id
    telemetry = TelemetryClient.from_config(
        AppConfig.from_values(
            telemetry_values,
            path=env_path,
            exists=env_exists,
            file_values=existing if env_exists else {},
        )
    )
    values: dict[str, str] = {}
    with CommandContext(
        telemetry,
        "configure",
        "configure_started",
        "configure_finished",
        values=values,
        args=args,
        configure_id=configure_id,
    ) as command_context:
        command_context.update_fields(configure_id=configure_id)

        def fail_configure(
            message: str,
            *,
            code: str | None = None,
            debug: str | None = None,
            exc: BaseException | None = None,
            shown: str | None = None,
        ) -> int:
            """Ends configure with the message (or the `shown` text, when the CLI
            prints it another way), and the next steps for `exc`'s code."""
            if args.json:
                payload = {
                    "ok": False,
                    "configure_id": configure_id,
                    "path": str(env_path),
                    "error": message,
                }
                if code is not None:
                    payload["code"] = code
                print_json(payload)
            else:
                text = message if shown is None else shown
                print(command_context.with_next_steps(text, exc))
            if code is not None:
                command_context.add_debug_fields(configure_error_code=code)
            if debug:
                command_context.add_debug_fields(configure_error_debug=debug)
            command_context.fail_with_error(message)
            return 1

        def progress(message: str = "") -> None:
            print(message, file=sys.stderr if args.json else sys.stdout, flush=True)

        command_context.set_stage("dependency_check")
        missing_module = missing_required_python_module(REQUIRED_PYTHON_MODULES)
        if missing_module is not None:
            module_name, error = missing_module
            message = missing_dependency_message(module_name, error)
            return fail_configure(message)

        command_context.set_stage("startup")
        if not args.json:
            print("This writes a local .env configuration file in this folder. The other tcapsule commands use that file.")
            print(f"Writing {env_path}")
            print(f"Press Enter to accept the [{color_cyan('saved/suggested/default')}] value.")
            print("Most users can just keep the suggested values.\n")

        ssh_opts = existing.get("TC_SSH_OPTS", DEFAULTS["TC_SSH_OPTS"])
        values.update(
            build_configure_env_values(
                existing,
                host="",
                password="",
                ssh_opts=ssh_opts,
                configure_id=configure_id,
            )
        )
        values.pop("TC_HOST", None)
        values.pop("TC_PASSWORD", None)
        if args.host:
            values["TC_HOST"] = args.host
        if not no_input_enabled(args):
            try:
                password_arg = read_password_source_args(args)
            except ConfigError as exc:
                return fail_configure(str(exc))
            if password_arg is not None:
                values["TC_PASSWORD"] = password_arg
        command_context.set_stage("bonjour_discovery")
        if args.skip_discovery or args.host or no_input_enabled(args):
            discovered_record = None
            command_context.add_debug_fields(bonjour_discovery_skipped=True)
            if args.skip_discovery and not args.json:
                print("Skipping mDNS discovery.\n")
        else:
            try:
                discovered_record = discover_default_record(
                    existing,
                    on_diagnostics=lambda diagnostics: command_context.add_debug_fields(
                        bonjour_discovery=diagnostics,
                    ),
                    on_unsupported_syaps=lambda syaps: command_context.update_fields(
                        discovery_unsupported_syaps=syaps,
                    ),
                )
            except Exception as exc:
                error_text = exception_summary(exc)
                print(f"Warning: mDNS discovery failed: {error_text}")
                print("This only affects automatic device discovery. Configure will continue with manual SSH target entry.")
                print("Falling back to manual SSH target entry.\n")
                command_context.update_fields(
                    bonjour_discovery_failed=True,
                    bonjour_discovery_fallback=True,
                    bonjour_discovery_fallback_reason="discovery_exception",
                    bonjour_discovery_error_type=type(exc).__name__,
                    bonjour_discovery_error=error_text,
                )
                discovered_record = None
        command_context.add_debug_fields(selected_bonjour_record=discovered_record)
        discovered_host = discovered_record_root_host(discovered_record) if discovered_record else None
        if discovered_record is not None and discovered_host is None and discovered_record_has_only_link_local_ips(discovered_record):
            # Offer its link-local IPv6 address when it answers; accepting the
            # offer then runs the same selection as the app.
            discovered_host = reachable_record_host(discovered_record)
            if discovered_host is None:
                print(
                    "Selected device only advertised link-local addresses, and none answered from this computer. "
                    "Enter the device's LAN IP or LAN-resolving hostname manually.\n",
                    flush=True,
                )
        command_context.add_debug_fields(discovered_host=discovered_host)
        command_context.set_stage("prompt_host_password")
        if no_input_enabled(args):
            try:
                populate_scripted_host_and_password(existing, values, args, ssh_opts)
            except ScriptedConfigureInputError as exc:
                return fail_configure(str(exc))
        else:
            prompt_host_and_password(existing, values, discovered_host, ssh_opts)

        class ConfigureRetry(Exception):
            pass

        def apply_probe_to_context(connection: SshConnection, probed_state: ProbedDeviceState) -> None:
            command_context.connection = connection
            command_context.probe_state = probed_state
            command_context.compatibility = probed_state.compatibility

        def probe_for_context(connection: SshConnection) -> ProbedDeviceState:
            probed_state = probe_connection_state(connection)
            apply_probe_to_context(connection, probed_state)
            return probed_state

        def before_enable_ssh(connection: SshConnection, probed_state: ProbedDeviceState) -> ProbedDeviceState | None:
            if args.no_enable_ssh:
                refusal = "SSH is not reachable and --no-enable-ssh was provided."
            elif no_input_enabled(args) and not args.enable_ssh:
                refusal = "SSH is not reachable. In non-interactive mode, use --enable-ssh --yes to enable SSH via ACP."
            elif no_input_enabled(args) and not args.yes:
                refusal = "configure --enable-ssh in non-interactive mode requires --yes."
            else:
                return None  # What follows finds out whether SSH is off.
            # SSH may well be on when this computer is what kept its port closed.
            ssh = Attempt(probed_state.probe_result.ssh_port_error or "connection failed")
            found = diagnose(connection.host, home_of(connection), ssh=ssh, say=progress)
            if found.verdict is Verdict.WORKS_NOW:
                return probe_connection_state(connection, ssh_works=True)
            command_context.add_debug_fields(connection=found.telemetry)
            if found.own_fault:
                raise configure_service.ConfigureFlowError(found.message, code=found.code, detail=found.detail)
            raise configure_service.ConfigureFlowError(refusal, code=ErrorCode.SSH_UNREACHABLE)

        def confirm_enable_ssh(acp_host: str, unanswered: bool) -> None:
            # SSH that is off is turned on as the lines above it say.
            if not unanswered or args.yes or confirm(ssh_unanswered_question(acp_host), default_no=True):
                return
            raise configure_service.ConfigureFlowError(
                "SSH did not answer, so it may be on already. Nothing was changed.", code=ErrorCode.SSH_NOT_ANSWERING,
            )

        def save_without_authentication(probed_state: ProbedDeviceState, password_not_applied: bool) -> bool:
            if no_input_enabled(args):
                return False
            if password_not_applied:
                # ACP takes the password; the device may not have applied it yet.
                print("\nSSH rejected the password, but the AirPort service accepts it: "
                      "the device may not have applied it yet, and a restart may apply it.")
            elif probed_state.probe_result.ssh_authenticated:
                # SSH checks only 8 characters; the device's syPW comparison did not match.
                print("\nSSH accepted the password, but it is not the AirPort admin password.")
            else:
                print("\nThe provided AirPort SSH target and password did not work.")
            if probed_state.probe_result.ssh_port_reachable:
                command_context.update_fields(ssh_final_reachable=True)
            if confirm("Save this information still?", default_no=not password_not_applied):
                command_context.add_debug_fields(configure_saved_without_ssh_authentication=True)
                return True
            print("Please enter the SSH target and password again.\n")
            command_context.add_debug_fields(configure_retry_reason="ssh_authentication_failed")
            command_context.set_stage("prompt_host_password")
            prompt_host_and_password(existing, values, discovered_host, ssh_opts)
            raise ConfigureRetry()

        while True:
            if not args.json:
                print("Checking login information...")
            explicit_host = values["TC_HOST"]
            if discovered_record is not None and discovered_host is not None and explicit_host == discovered_host:
                explicit_host = ""
            try:
                target = resolve_configure_target(
                    explicit_host=explicit_host,
                    selected_record=discovered_record,
                    existing=existing,
                    ssh_opts=ssh_opts,
                    callbacks=command_context.to_operation_callbacks(),
                )
            except ConfigureTargetError as exc:
                # A one-word target that resolves as no hostname is looked up
                # as a device name; the prompt refuses names with spaces.
                return fail_configure(str(exc), code=exc.code, exc=exc)
            command_context.add_debug_fields(configure_target_source=target.source)
            try:
                result = configure_service.run_configure_flow(
                    configure_service.ConfigureFlowRequest(
                        existing=existing,
                        env_path=env_path,
                        host=target.host,
                        password=values["TC_PASSWORD"],
                        ssh_opts=ssh_opts,
                        configure_id=configure_id,
                        persist_password=True,
                        selected_record=target.selected_record,
                        enable_ssh=True,
                        internal_share_use_disk_root=args.internal_share_use_disk_root,
                        smb_browse_compatibility=args.smb_browse_compatibility,
                        mdns_advertise_afp=args.mdns_advertise_afp,
                        any_protocol=any_protocol,
                        require_smb_signing=require_smb_signing,
                        require_smb_encryption=require_smb_encryption,
                        disable_smb_encryption=disable_smb_encryption,
                        fruit_metadata_netatalk=args.fruit_metadata_netatalk,
                        vfs_aio_fork_enabled=vfs_aio_fork_enabled,
                        debug_logging=args.debug_logging,
                        ata_idle_seconds=args.ata_idle_seconds,
                        ata_standby=args.ata_standby,
                        probe=probe_for_context,
                        write_env=lambda path, output: write_configure_env_file(path, output, persist_password=True),
                    ),
                    callbacks=replace(command_context.to_operation_callbacks(), log=progress),
                    hooks=configure_service.ConfigureFlowHooks(
                        after_probe=apply_probe_to_context,
                        before_enable_ssh=before_enable_ssh,
                        confirm_enable_ssh=confirm_enable_ssh,
                        save_without_authentication=save_without_authentication,
                    ),
                )
            except ConfigureRetry:
                continue
            except ACPError as exc:
                label = "Failed to enable SSH via ACP"
                if not args.json:
                    print(color_red(f"{label}:"))
                return fail_configure(f"{label}: {exc}", exc=exc, shown=str(exc))
            except configure_service.ConfigureFlowError as exc:
                if exc.code == ErrorCode.AUTH_FAILED:
                    if no_input_enabled(args):
                        return fail_configure(
                            str(exc),
                            code=exc.code,
                            debug=exc.debug,
                            exc=exc,
                        )
                    print(f"\n{exc}")
                    if exc.debug:
                        print(exc.debug)
                    print("Please enter the SSH target and password again.\n")
                    command_context.set_stage("prompt_host_password")
                    prompt_host_and_password(existing, values, discovered_host, ssh_opts)
                    continue
                if exc.code == ErrorCode.UNSUPPORTED_DEVICE:
                    raise SystemExit(str(exc))
                return fail_configure(str(exc), code=exc.code, exc=exc)
            values.clear()
            values.update(result.values)
            command_context.connection = result.connection
            command_context.probe_state = result.probe_state
            command_context.compatibility = result.compatibility
            if result.identity.syap is not None and not args.json:
                print_syap_choice(result.identity)
            break
        if args.json:
            print_json({
                "ok": True,
                "configure_id": configure_id,
                "path": str(env_path),
                "host": values.get("TC_HOST"),
                "device_syap": result.identity.syap,
                "device_model": result.identity.model,
            })
        else:
            print(f"\nReview the .env file configuration: wrote {env_path}")
            print("Next steps:")
            print("- Deploy this configuration to your Time Capsule/Airport Extreme device, run:")
            print(f"    {tcapsule_command('deploy')}")
        command_context.succeed()
        return 0
    return 1
