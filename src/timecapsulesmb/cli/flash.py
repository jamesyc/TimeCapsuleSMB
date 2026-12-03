from __future__ import annotations

import argparse
import base64
from pathlib import Path
from typing import Optional

from timecapsulesmb.checks.network import saved_router_mac
from timecapsulesmb.cli.context import CommandContext
from timecapsulesmb.cli.runtime import (
    LogCallback,
    add_config_argument,
    add_no_input_argument,
    add_no_wait_argument,
    confirm,
    emit_progress,
    no_input_enabled,
    prefixed_logger,
    print_json,
    require_netbsd4_device_compatibility,
)
from timecapsulesmb.cli.util import color_green, color_red
from timecapsulesmb.core.config import AIRPORT_IDENTITIES_BY_SYAP
from timecapsulesmb.flash import (
    FlashAnalysisError,
    FlashInspection,
    STOCK_LOGIN_NETBSD4_DUMMY,
    require_zopfli_gzip_available,
    sha256_hex,
)
from timecapsulesmb.flash_workflow import (
    FlashPlan,
)
from timecapsulesmb.identity import ensure_install_id
from timecapsulesmb.services import flash as flash_service
from timecapsulesmb.services.flash import (
    FlashAnalysisBundle,
    FlashInputs,
    FlashTarget,
    FLASH_UNSUPPORTED_DEVICE_MESSAGE,
    finish_validated_write,
    plan_flash_from_backup,
    record_write_outcome,
    require_netbsd4_flash_target,
    save_flash_backup,
    write_flash_plan,
    write_stage_for_plan,
)
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.services.runtime import load_env_config, require_acpd_ready
from timecapsulesmb.telemetry import TelemetryClient
from timecapsulesmb.transport.ssh import SshError


MAX_LOGIN_ERROR_UPLOAD_BYTES = 8192
WRITE_OPERATIONS = {"patch", "restore"}
POWERCYCLE_REQUIRED_MESSAGE = (
    "POWER-CYCLE REQUIRED: unplug the device, wait 10 seconds, then plug it back in."
)
ProgressLogger = LogCallback


def _manifest_banks(manifest: dict[str, object]) -> list[dict[str, object]]:
    banks = manifest.get("banks")
    assert isinstance(banks, list)
    typed_banks: list[dict[str, object]] = []
    for bank in banks:
        assert isinstance(bank, dict)
        typed_banks.append(bank)
    return typed_banks


def live_login_mismatch_error_lines(live_login: bytes) -> list[str]:
    if live_login == STOCK_LOGIN_NETBSD4_DUMMY:
        return []
    upload = live_login[:MAX_LOGIN_ERROR_UPLOAD_BYTES]
    return [
        "flash_login_mismatch_file=/etc/rc.d/LOGIN",
        f"flash_login_mismatch_size={len(live_login)}",
        f"flash_login_mismatch_sha256={sha256_hex(live_login)}",
        f"flash_login_mismatch_truncated={len(live_login) > len(upload)}",
        f"flash_login_mismatch_base64={base64.b64encode(upload).decode('ascii')}",
    ]


def record_flash_error(
    command_context: CommandContext,
    message: str,
    *,
    stage: str,
    live_login: bytes | None = None,
    include_login_mismatch: bool = False,
) -> None:
    lines = [
        message,
        f"flash_error_stage={stage}",
    ]
    if include_login_mismatch and live_login is not None:
        lines.extend(live_login_mismatch_error_lines(live_login))
    command_context.set_error("\n".join(lines))


def print_flash_summary(manifest: dict[str, object]) -> None:
    print(f"Backed up firmware banks to: {manifest['backup_dir']}")
    print(f"Operation: {manifest['operation']}")
    selection = manifest.get("active_selection")
    if manifest["active_bank"]:
        print(f"Active bank: {manifest['active_bank']}")
    elif isinstance(selection, dict) and selection.get("status") == "multiple_candidates":
        # Both banks passing every check is the normal state; a patch writes
        # the primary bank regardless.
        print("Active bank: not determined (both banks valid; patch writes primary)")
    else:
        print("Active bank: unknown")
    if isinstance(selection, dict):
        candidates = selection.get("candidates")
        if isinstance(candidates, list) and candidates:
            candidate_text = ", ".join(str(candidate) for candidate in candidates)
        else:
            candidate_text = "none"
        selected_by = selection.get("selected_by") or "none"
        print(f"Active selection: {selection.get('status')} selected_by={selected_by} candidates={candidate_text}")
    for bank in manifest["banks"]:
        assert isinstance(bank, dict)
        footer = bank.get("footer")
        gzip_info = bank.get("gzip")
        login = bank.get("login")
        patch = bank.get("patch")
        if isinstance(footer, dict):
            footer_text = f"footer={footer['checksum']} acp_match={bank['acp_checksum_matches']}"
        else:
            footer_text = f"footer=unreadable acp_match={bank.get('acp_checksum_matches')}"
        print(f"{bank['name']}: size={bank['size']} sha256={bank['sha256']} {footer_text}")
        if isinstance(gzip_info, dict):
            print(
                f"  gzip offset={gzip_info['offset']} consumed={gzip_info['consumed_length']} "
                f"decompressed_sha256={gzip_info['decompressed_sha256']}"
            )
        else:
            print("  gzip unavailable")
        if isinstance(login, dict):
            print(f"  LOGIN={login['classification']} offset={login['offset']} length={login['length']}")
        else:
            print("  LOGIN=unavailable")
        print(f"  write decision={bank['write_decision']}")
        backup_failures = bank.get("backup_failures")
        if isinstance(backup_failures, list) and backup_failures:
            print(f"  backup failures={'; '.join(str(failure) for failure in backup_failures)}")
        failures = bank.get("active_selection_failures")
        if isinstance(failures, list) and failures:
            print(f"  active selection failures={'; '.join(str(failure) for failure in failures)}")
        if bank.get("would_write"):
            if isinstance(patch, dict):
                files = manifest.get("files", {})
                patch_file = files.get(f"{bank['name']}_patched") if isinstance(files, dict) else None
                print(
                    f"  patch target sha256={patch['target_bank_sha256']} "
                    f"method={patch['compression_method']}"
                )
                if patch_file:
                    print(f"  patch file={patch_file}")
            elif bank.get("patch_error"):
                print(f"  patch infeasible: {bank['patch_error']}")
    plan = manifest.get("flash_plan")
    if isinstance(plan, dict):
        warnings = plan.get("warnings")
        if isinstance(warnings, list):
            for warning in warnings:
                print(f"Warning: {warning}")
        payload = plan.get("payload")
        apple_match = plan.get("apple_match")
        if isinstance(payload, dict):
            print(
                f"Firmware payload: source={payload['template_source']} "
                f"version={payload['template_version']} sha256={payload['payload_sha256']}"
            )
        if isinstance(apple_match, dict):
            # Restoring an invalid secondary records matched=False without comparing
            # its prefix, so this would describe a comparison that did not happen.
            if plan.get("secondary_refresh") is None:
                comparison = (
                    "Each checked bank is compared from offset zero against the expected prefix "
                    "from the Apple firmware distribution, for the length of that prefix."
                )
                if plan.get("mode") == "check_apple":
                    comparison += (
                        " The bank footer's end offset must equal the Apple payload length before "
                        "those bytes are compared; a bank can contain the exact expected prefix and "
                        "still report matched=False because its footer declares a different length."
                    )
                print(comparison)
            print(
                f"Apple firmware match: matched={apple_match['matched']} "
                f"source={apple_match['template_source']} version={apple_match['template_version']}"
            )
        apple_matches = plan.get("apple_matches")
        if isinstance(apple_matches, list) and len(apple_matches) > 1:
            for result in apple_matches:
                if not isinstance(result, dict):
                    continue
                match = result.get("match")
                if not isinstance(match, dict):
                    continue
                print(
                    f"Apple firmware match ({result.get('bank')}): matched={match.get('matched')} "
                    f"source={match.get('template_source')} version={match.get('template_version')}"
                )


def _operation_from_args(args: argparse.Namespace) -> str:
    if args.patch:
        return "patch"
    if args.restore:
        return "restore"
    if args.check_apple:
        return "check_apple"
    if args.download_only:
        return "download_only"
    return "read_only"


def _confirmation_prompt(plan: FlashPlan) -> str:
    assert plan.target_name is not None
    if plan.mode == "restore":
        payload = plan.payload
        version = "unknown" if payload is None else payload.template_version or f"0x{payload.inner_version:08x}"
        product = "unknown" if payload is None else payload.template_product_id or str(payload.inner_model)
        if plan.secondary_refresh is not None:
            return (
                "The secondary (backup) firmware bank is invalid. "
                f"This will write Apple firmware {version} for product {product} to the secondary bank. "
                "The primary bank is not changed and no reboot is needed. Continue?"
            )
        return (
            f"This will flash Apple stock firmware {version} for product {product} "
            f"to the {plan.target_name} firmware bank. Continue?"
        )
    return "This will patch the primary firmware bank. Continue?"


def _update_context_with_plan(command_context: CommandContext, plan: FlashPlan) -> None:
    fields: dict[str, object] = {
        "flash_plan_mode": plan.mode,
        "flash_plan_already_satisfied": plan.already_satisfied,
    }
    if plan.target_name is not None:
        fields["flash_plan_target_bank"] = plan.target_name
    if plan.payload is not None:
        fields.update({
            "firmware_template_source": plan.payload.template_source,
            "firmware_template_sha256": plan.payload.template_sha256,
            "firmware_payload_sha256": plan.payload.payload_sha256,
            "firmware_payload_size": len(plan.payload.data),
            "firmware_template_key_id": plan.payload.key_id,
        })
    command_context.update_fields(**fields)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Analyze, patch, or restore the NetBSD 4 firmware boot hook.")
    add_config_argument(parser)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--read-only", action="store_true", help="Dump and back up firmware banks without patch planning")
    mode_group.add_argument("--patch", action="store_true", help="Patch the primary firmware bank LOGIN hook")
    mode_group.add_argument("--restore", action="store_true", help="Restore Apple stock firmware: rewrites an invalid secondary bank, otherwise the target bank")
    mode_group.add_argument("--check-apple", action="store_true", help="Check whether candidate firmware banks match Apple stock firmware")
    mode_group.add_argument("--download-only", action="store_true", help="Download and validate Apple firmware without writing")
    parser.add_argument("--yes", action="store_true", help="Do not prompt before --patch or --restore writes")
    add_no_input_argument(parser)
    parser.add_argument("--reboot", action="store_true", help="Reboot after a validated --restore write")
    add_no_wait_argument(parser)
    parser.add_argument("--poweroff", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="Output the flash analysis and plan as JSON")
    parser.add_argument("--backup-dir", type=Path, default=None, help="Directory where this run's firmware backup should be saved")
    parser.add_argument(
        "--force",
        action="store_true",
        help="With --patch, bypass backup/active-candidate preflight and target the primary bank",
    )
    parser.add_argument(
        "--firmware-template",
        type=Path,
        default=None,
        help="Apple .basebinary firmware template to use; defaults to Apple catalog auto-selection",
    )
    parser.add_argument("--firmware-version", default=None, help="Apple firmware version to select, for example 7.8.1")
    return parser


def _parse_args(argv: Optional[list[str]]) -> tuple[argparse.Namespace, str]:
    parser = _build_parser()
    args = parser.parse_args(argv)
    operation = _operation_from_args(args)

    if args.yes and operation not in WRITE_OPERATIONS:
        parser.error("--yes is only valid with --patch or --restore")
    if args.force and operation != "patch":
        parser.error("--force is only valid with --patch")
    if operation == "patch" and args.reboot:
        parser.error("flash --patch cannot use --reboot; power cycle manually after the validated write")
    if args.reboot and operation != "restore":
        parser.error("--reboot is only valid with --restore")
    if args.no_wait and not (operation == "restore" and args.reboot):
        parser.error("--no-wait is only valid with --restore --reboot")
    if args.poweroff:
        parser.error("--poweroff is not supported; power cycle manually after a validated patch write")
    if args.json and operation in WRITE_OPERATIONS:
        parser.error("--json is only valid for read-only flash modes")
    return args, operation


def _require_operation_dependencies(operation: str) -> None:
    if operation == "patch":
        try:
            require_zopfli_gzip_available()
        except FlashAnalysisError as exc:
            raise SystemExit(str(exc)) from exc


def _resolve_flash_target(
    command_context: CommandContext,
    *,
    args: argparse.Namespace,
    log: ProgressLogger,
    restarts: bool,
) -> FlashTarget:
    command_context.set_stage("resolve_connection")
    emit_progress(log, "Resolving SSH target...")
    target = command_context.resolve_validated_managed_target(profile="flash", include_probe=False)
    connection = target.connection

    command_context.set_stage("check_compatibility")
    emit_progress(log, "Checking NetBSD 4 device compatibility...")
    compatibility, _compatibility_message = require_netbsd4_device_compatibility(
        command_context,
        command_name="flash",
        json_output=args.json,
        unsupported_message=FLASH_UNSUPPORTED_DEVICE_MESSAGE,
    )
    flash_target = require_netbsd4_flash_target(
        connection,
        compatibility,
        update_fields=command_context.update_fields,
    )
    # Every flash read and write goes through ACPd, and a restore ends in an
    # ACP reboot: refuse a stuck ACPd before the first read. Only the reboot
    # could interrupt a disk check (`restarts`).
    require_acpd_ready(connection, command_context.to_operation_callbacks(),
                       reading=command_context.reading_at(connection),
                       router_mac=saved_router_mac(command_context.config), restarts=restarts)
    emit_progress(log, f"Using ACP host {flash_target.acp_host}.")
    return flash_target


def _read_flash(
    command_context: CommandContext,
    target: FlashTarget,
    *,
    log: ProgressLogger,
) -> FlashInputs | None:
    command_context.set_stage("read_flash")
    try:
        inputs = flash_service.read_flash_inputs(
            target.connection,
            acp_host=target.acp_host,
            password=target.connection.password,
            log=log,
        )
    except FlashAnalysisError as exc:
        message = str(exc)
        record_flash_error(command_context, message, stage="read_flash")
        print(message)
        command_context.fail()
        return None
    except SshError as exc:
        message = f"SSH flash read failed: {exc}"
        record_flash_error(command_context, message, stage="read_flash")
        print(message)
        command_context.fail()
        return None

    identity = AIRPORT_IDENTITIES_BY_SYAP.get(inputs.syap)
    command_context.update_fields(
        device_syap=inputs.syap,
        device_model=None if identity is None else identity.mdns_model,
    )
    return inputs


def _record_inspection_fields(command_context: CommandContext, inspection: FlashInspection) -> None:
    primary_analysis = inspection.primary.analysis
    secondary_analysis = inspection.secondary.analysis
    command_context.update_fields(
        active_bank=inspection.active_bank,
        active_selection_status=inspection.active_selection.status,
        active_selection_selected_by=inspection.active_selection.selected_by,
        primary_backup_valid=inspection.primary.backup_valid,
        secondary_backup_valid=inspection.secondary.backup_valid,
        primary_active_candidate=inspection.primary.active_candidate,
        secondary_active_candidate=inspection.secondary.active_candidate,
        primary_login=None if primary_analysis is None else primary_analysis.login.classification,
        secondary_login=None if secondary_analysis is None else secondary_analysis.login.classification,
    )


def _patch_login_is_unexpected(operation: str, backup: FlashAnalysisBundle) -> bool:
    """A refused patch reports the live LOGIN only when the primary bank's LOGIN is not one we know."""
    if operation != "patch":
        return False
    analysis = backup.inspection.primary.analysis
    return analysis is not None and analysis.login.classification not in {"stock", "already_patched"}


def _plan_flash(
    command_context: CommandContext,
    *,
    args: argparse.Namespace,
    operation: str,
    backup: FlashAnalysisBundle,
    inputs: FlashInputs,
    log: ProgressLogger,
) -> tuple[FlashAnalysisBundle, FlashPlan] | None:
    command_context.set_stage("plan_flash")
    if operation == "patch":
        emit_progress(log, "Building patched gzip candidate...")
    try:
        bundle, plan = plan_flash_from_backup(
            backup_dir=backup.backup_dir,
            operation=operation,
            force=args.force,
            firmware_template=args.firmware_template,
            firmware_version=args.firmware_version,
        )
    except FlashAnalysisError as exc:
        message = str(exc)
        record_flash_error(
            command_context,
            message,
            stage="plan_flash",
            live_login=inputs.live_login,
            include_login_mismatch=_patch_login_is_unexpected(operation, backup),
        )
        print(command_context.with_next_steps(message, exc))
        command_context.fail()
        return None
    assert plan is not None
    _update_context_with_plan(command_context, plan)
    return bundle, plan


def _prepare_write(
    command_context: CommandContext,
    *,
    args: argparse.Namespace,
    operation: str,
    bundle: FlashAnalysisBundle,
    plan: FlashPlan,
) -> tuple[bool, int]:
    if plan.already_satisfied:
        if operation == "patch":
            print("Primary firmware bank is already patched; no write needed.")
        else:
            target_name = (plan.target_name or "target").capitalize()
            print(f"{target_name} firmware bank already matches the requested Apple stock firmware; no write needed.")
        record_write_outcome(
            bundle=bundle,
            plan=plan,
            status="not_needed",
            write_validated=False,
            write_may_have_modified_device=False,
        )
        command_context.succeed()
        return False, 0

    if plan.secondary_refresh is not None and args.reboot:
        message = (
            "--reboot does not apply: restore is rewriting the secondary (backup) firmware bank, "
            "which needs no reboot. Run `tcapsule flash --restore` without --reboot."
        )
        record_flash_error(command_context, message, stage="plan_flash")
        print(message)
        command_context.fail()
        return False, 1

    if not args.yes:
        command_context.set_stage("confirm_write")
        proceed = confirm(
            _confirmation_prompt(plan),
            default=False,
            noninteractive_message=(
                "No answer was read for the flash write confirmation. "
                f"Use `flash --{operation} --yes` to skip the prompt."
            ),
        )
        if not proceed:
            print("Flash write cancelled.", flush=True)
            record_write_outcome(
                bundle=bundle,
                plan=plan,
                status="cancelled",
                write_validated=False,
                write_may_have_modified_device=False,
                stage="confirm_write",
                message="Cancelled by user at flash write confirmation prompt.",
            )
            command_context.cancel_with_error("Cancelled by user at flash write confirmation prompt.")
            return False, 0
    return True, 0


def _write_flash(
    command_context: CommandContext,
    *,
    target: FlashTarget,
    plan: FlashPlan,
    bundle: FlashAnalysisBundle,
    live_login: bytes,
    log: ProgressLogger,
) -> dict[str, object] | None:
    assert plan.target_name is not None
    stage = write_stage_for_plan(plan)
    command_context.set_stage(stage)
    if plan.secondary_refresh is None:
        # write_flash_plan logs the secondary bank write command itself.
        emit_progress(log, f"Sending ACP flash command for {plan.target_name} bank...")
    try:
        write_result = write_flash_plan(target=target, bundle=bundle, plan=plan, log=log)
    except FlashAnalysisError as exc:
        message = str(exc)
        record_write_outcome(
            bundle=bundle,
            plan=plan,
            status="failed",
            write_validated=False,
            write_may_have_modified_device=True,
            stage="post_write_validation",
            message=message,
        )
        record_flash_error(command_context, message, stage="post_write_validation", live_login=live_login)
        print(message)
        command_context.fail()
        return None
    except SshError as exc:
        message = f"SSH post-write validation failed: {exc}"
        record_write_outcome(
            bundle=bundle,
            plan=plan,
            status="failed",
            write_validated=False,
            write_may_have_modified_device=True,
            stage="post_write_validation",
            message=message,
        )
        record_flash_error(command_context, message, stage="post_write_validation", live_login=live_login)
        print(message)
        command_context.fail()
        return None

    record_write_outcome(
        bundle=bundle,
        plan=plan,
        status="validated",
        write_validated=True,
        write_may_have_modified_device=True,
        write_result=write_result,
    )
    command_context.update_fields(
        wrote_bank=write_result["bank"],
        readback_sha256=write_result["readback_sha256"],
        readback_prefix_sha256=write_result.get("readback_prefix_sha256"),
        acp_reply_body_size=write_result.get("reply_body_size"),
        flash_firmware_version=write_result.get("firmware_version"),
    )
    print(
        f"Firmware write validated for {write_result['bank']} bank; "
        f"readback_sha256={write_result['readback_sha256']}"
    )
    return write_result


def _finish_write(
    command_context: CommandContext,
    *,
    args: argparse.Namespace,
    operation: str,
    target: FlashTarget,
    bundle: FlashAnalysisBundle,
    plan: FlashPlan,
) -> int:
    reboot = operation == "restore" and args.reboot and plan.secondary_refresh is None
    wait = reboot and not args.no_wait
    try:
        finish_validated_write(
            target=target,
            bundle=bundle,
            plan=plan,
            reboot=reboot,
            wait=wait,
            callbacks=command_context.to_operation_callbacks(),
        )
    except RebootFlowError as exc:
        print(command_context.with_next_steps(str(exc), exc))
        command_context.fail_with_error(str(exc))
        # With a wait, the device may be stuck mid-reboot.
        if wait:
            print(color_red(POWERCYCLE_REQUIRED_MESSAGE), flush=True)
        return 1

    if plan.secondary_refresh is not None:
        print(f"{color_green('Backup firmware bank restored and verified.')} "
              "The primary firmware was not changed and no reboot is needed.", flush=True)
        # An unrecognized primary LOGIN gets no next step: patch would refuse it.
        # A patched primary came here either from patch's refusal (nothing
        # left to do) or to undo the patch (restore again).
        if plan.secondary_refresh.primary_login == "already_patched":
            print("The primary bank keeps the boot hook. To put Apple stock firmware back on it, "
                  "run `tcapsule flash --restore` again.", flush=True)
        elif plan.secondary_refresh.primary_login == "stock":
            print("Run `tcapsule flash --patch` to install the boot hook.", flush=True)
    elif operation == "patch":
        print(color_red(POWERCYCLE_REQUIRED_MESSAGE), flush=True)
        print(f"{color_green('Patch write successful.')} The device needs to be manually rebooted.", flush=True)
    elif not reboot:
        print(f"{color_green('Restore write successful.')} The device needs to be manually rebooted.", flush=True)
    elif not wait:
        print("Reboot requested; not waiting for the device to go down or come back.", flush=True)
    else:
        print("Device returned after reboot. Run `tcapsule flash --check-apple` to verify Apple stock firmware.", flush=True)
    command_context.succeed()
    return 0


def _run_flash(
    command_context: CommandContext,
    *,
    args: argparse.Namespace,
    operation: str,
    log: ProgressLogger,
) -> int:
    command_context.update_fields(read_only=operation not in WRITE_OPERATIONS, write_requested=operation in WRITE_OPERATIONS, operation=operation)
    target = _resolve_flash_target(command_context, args=args, log=log,
                                   restarts=operation == "restore" and args.reboot)
    inputs = _read_flash(command_context, target, log=log)
    if inputs is None:
        return 1

    bundle = save_flash_backup(
        target=target,
        inputs=inputs,
        backup_dir=args.backup_dir,
        log=log,
        stage=command_context.set_stage,
    )
    _record_inspection_fields(command_context, bundle.inspection)
    plan: FlashPlan | None = None
    if operation != "read_only":
        planned = _plan_flash(command_context, args=args, operation=operation, backup=bundle, inputs=inputs, log=log)
        if planned is None:
            return 1
        bundle, plan = planned

    if args.json:
        print_json(bundle.manifest)
    else:
        print_flash_summary(bundle.manifest)
    if operation not in WRITE_OPERATIONS:
        command_context.succeed()
        return 0

    assert plan is not None
    should_write, rc = _prepare_write(command_context, args=args, operation=operation, bundle=bundle, plan=plan)
    if not should_write:
        return rc

    if _write_flash(
        command_context,
        target=target,
        plan=plan,
        bundle=bundle,
        live_login=inputs.live_login,
        log=log,
    ) is None:
        return 1

    return _finish_write(command_context, args=args, operation=operation, target=target, bundle=bundle, plan=plan)


def main(argv: Optional[list[str]] = None) -> int:
    args, operation = _parse_args(argv)
    if no_input_enabled(args) and operation in WRITE_OPERATIONS and not args.yes:
        print(
            f"Running `flash --{operation}` in non-interactive mode requires `--yes` "
            "to approve the firmware write."
        )
        return 1
    _require_operation_dependencies(operation)

    log = prefixed_logger("flash", enabled=not args.json)
    if not args.json:
        print("Analyzing NetBSD 4 flash firmware...", flush=True)

    emit_progress(log, "Loading configuration and install identity...")
    ensure_install_id()
    config = load_env_config(env_path=args.config)
    telemetry = TelemetryClient.from_config(config)
    with CommandContext(telemetry, "flash", "flash_started", "flash_finished", config=config, args=args) as command_context:
        return _run_flash(command_context, args=args, operation=operation, log=log)
    return 1
