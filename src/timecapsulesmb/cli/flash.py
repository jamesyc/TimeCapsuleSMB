from __future__ import annotations

import argparse
import base64
import signal
from collections.abc import Iterator
from contextlib import contextmanager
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
from timecapsulesmb.flash_boot import (
    BOOT_STATE_NOTES,
    BootInfo,
    BootState,
    FollowUp,
    starts_from_text,
    unsafe_boot_state_code,
)
from timecapsulesmb.flash_state import apple_check_bank_line, apple_check_result
from timecapsulesmb.flash_workflow import (
    REPLACES_UNRECOGNIZED_SCRIPT,
    FlashPlan,
    PatchChange,
    write_plan_summary,
)
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.identity import ensure_install_id
from timecapsulesmb.services import flash as flash_service
from timecapsulesmb.services.flash import (
    WRITE_OPERATIONS,
    FlashAnalysisBundle,
    FlashInputs,
    FlashTarget,
    FLASH_UNSUPPORTED_DEVICE_MESSAGE,
    finish_validated_write,
    inspection_fields,
    plan_flash_from_backup,
    record_write_outcome,
    require_netbsd4_flash_target,
    save_flash_backup,
    validate_live_device_matches_backup,
    write_flash_plan,
)
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.services.runtime import load_env_config, require_acpd_ready
from timecapsulesmb.telemetry import TelemetryClient
from timecapsulesmb.transport.ssh import SshConnection, SshError


MAX_LOGIN_ERROR_UPLOAD_BYTES = 8192
POWERCYCLE_REQUIRED_MESSAGE = (
    "POWER-CYCLE REQUIRED: unplug the device, wait 10 seconds, then plug it back in."
)
ProgressLogger = LogCallback


def _login_upload(live_login: bytes) -> dict[str, object] | None:
    """The running LOGIN for telemetry, at most its first 8 KiB; none for Apple's own script."""
    if live_login == STOCK_LOGIN_NETBSD4_DUMMY:
        return None
    upload = live_login[:MAX_LOGIN_ERROR_UPLOAD_BYTES]
    return {
        "size": len(live_login),
        "sha256": sha256_hex(live_login),
        "truncated": len(live_login) > len(upload),
        "base64": base64.b64encode(upload).decode("ascii"),
    }


def live_login_mismatch_error_lines(live_login: bytes) -> list[str]:
    upload = _login_upload(live_login)
    if upload is None:
        return []
    return ["flash_login_mismatch_file=/etc/rc.d/LOGIN", *(f"flash_login_mismatch_{key}={value}" for key, value in upload.items())]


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


def _writes(plan: object) -> bool:
    return isinstance(plan, dict) and plan.get("mode") in WRITE_OPERATIONS


def _speaks_for_boot_state(plan: object) -> bool:
    """The plan's summary says what the boot state means for it (FlashPlan.speaks_for_boot_state)."""
    return isinstance(plan, dict) and plan.get("speaks_for_boot_state") is True


def _print_boot_note(boot: BootInfo) -> None:
    """What the boot state means for restarting the device, red when it may not start again."""
    note = BOOT_STATE_NOTES.get(boot.state)
    if note is not None:
        print(color_red(note) if boot.state is BootState.NOTHING_BOOTABLE else note)


def print_flash_summary(manifest: dict[str, object], boot: BootInfo) -> None:
    """Print the backup and its plan; `boot` is the inspection's (flash_boot):
    the bank Apple's bootloader starts, and whether the device runs what it holds."""
    print(f"Backed up firmware banks to: {manifest['backup_dir']}")
    print(f"Operation: {manifest['operation']}")
    print(f"Starts from: {starts_from_text(boot)}")
    plan = manifest.get("flash_plan")
    if not _speaks_for_boot_state(plan):
        _print_boot_note(boot)
    for bank in manifest["banks"]:
        assert isinstance(bank, dict)
        footer = bank.get("footer")
        gzip_info = bank.get("gzip")
        login = bank.get("login")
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
        failures = bank.get("bank_check_failures")
        if isinstance(failures, list) and failures:
            print(f"  bank check failures={'; '.join(str(failure) for failure in failures)}")
    plan = manifest.get("flash_plan")
    if isinstance(plan, dict):
        warnings = plan.get("warnings")
        if isinstance(warnings, list):
            for warning in warnings:
                if isinstance(warning, dict):
                    print(f"Warning: {warning.get('summary')}")
        payload = plan.get("payload")
        apple_match = plan.get("apple_match")
        if isinstance(payload, dict):
            print(
                f"Firmware payload: source={payload['template_source']} "
                f"version={payload['template_version']} sha256={payload['payload_sha256']}"
            )
        if plan.get("mode") == "check_apple":
            # Each bank's result, then the sentence the app leads with.
            _print_apple_check_banks(plan, syap=manifest.get("syap"), banks=manifest["banks"])
            print(apple_check_result(plan).summary.text)
            return
        if _writes(plan):
            # What the target bank holds (the build restore puts back, with or
            # without the boot hook), then the sentence the app leads with.
            if plan.get("apple_matches"):
                _print_apple_check_banks(plan, syap=manifest.get("syap"))
            print(write_plan_summary(plan).text)
            return
        if isinstance(apple_match, dict):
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


def _print_apple_check_banks(plan: dict[str, object], *, syap: object, banks: object = ()) -> None:
    """Each bank's result; with `banks`, also each bank left out because its firmware could not be read."""
    print("Apple firmware check:")
    results = [result for result in plan.get("apple_matches") or [] if isinstance(result, dict)]
    for result in results:
        print(f"  {apple_check_bank_line(result, syap=syap)}")
    compared = {result.get("bank") for result in results}
    for bank in banks if isinstance(banks, list) else ():
        if isinstance(bank, dict) and bank.get("name") not in compared:
            print(f"  {bank.get('name')}: not compared; its firmware could not be read")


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


def _confirmation_prompt(plan: FlashPlan, *, reboot: bool = False) -> str:
    """What the write does and what follows it; `reboot`: the run restarts the device once the write is verified."""
    assert plan.target_name is not None
    if plan.mode == "restore":
        payload = plan.payload
        version = plan.written_build
        product = "unknown" if payload is None else payload.template_product_id or str(payload.inner_model)
        if plan.secondary_refresh is not None:
            return (
                "The secondary (backup) firmware bank is invalid. "
                f"This will write Apple firmware {version} for product {product} to the secondary bank. "
                "The primary bank is not changed, so the device keeps running it. Continue?"
            )
        if plan.follow_up is FollowUp.NONE:
            return (
                f"This will flash Apple stock firmware {version} for product {product} to the {plan.target_name} "
                "firmware bank. The device still runs Apple's boot script, so no restart is needed after the write. "
                "Continue?"
            )
        after = (
            "The device restarts once the write is verified." if reboot
            else "Restart the device afterwards to finish removing the boot hook."
        )
        return (
            f"This will flash Apple stock firmware {version} for product {product} "
            f"to the {plan.target_name} firmware bank. {after} Continue?"
        )
    if plan.patch_change is PatchChange.REPLACES_FIRMWARE:
        return (f"This will replace the firmware in the primary bank with Apple firmware {plan.written_build} "
                "and add the boot hook. After the write, unplug the device, wait 10 seconds and plug it back in to "
                "start the new firmware. Continue?")
    if plan.follow_up is FollowUp.NONE:
        return ("This will patch the primary firmware bank. The device still runs the boot hook, so no power cycle is "
                "needed after the write. Continue?")
    return ("This will patch the primary firmware bank. After the write, unplug the device, wait 10 seconds and plug "
            "it back in to start the boot hook. Continue?")


def _update_context_with_plan(command_context: CommandContext, plan: FlashPlan) -> None:
    command_context.update_fields(**flash_service.plan_fields(plan))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Analyze, patch, or restore the NetBSD 4 firmware boot hook.")
    add_config_argument(parser)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--read-only", action="store_true", help="Dump and back up firmware banks without patch planning")
    mode_group.add_argument(
        "--patch",
        action="store_true",
        help="Write Apple's newest firmware for the model, with the boot hook, into the primary firmware bank",
    )
    mode_group.add_argument("--restore", action="store_true", help="Restore Apple stock firmware: rewrites an invalid secondary bank, otherwise the primary bank")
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
        help="With --patch, write the primary bank even when the secondary is not a valid backup or its reads "
        "disagree; never while the primary fails its checksum or its reads disagree",
    )
    parser.add_argument(
        "--firmware-template",
        type=Path,
        default=None,
        help="Apple .basebinary file to write with --patch, or to restore with --restore, instead of Apple's catalog",
    )
    parser.add_argument(
        "--firmware-version",
        default=None,
        help="Apple firmware version, for example 7.8.1 (not with --firmware-template): the version --patch writes "
        "instead of the newest, the one --restore must find in the primary bank (or writes, when it rewrites an "
        "invalid secondary), or the one --check-apple compares with and --download-only downloads",
    )
    return parser


def _parse_args(argv: Optional[list[str]]) -> tuple[argparse.Namespace, str]:
    parser = _build_parser()
    args = parser.parse_args(argv)
    operation = _operation_from_args(args)

    if args.yes and operation not in WRITE_OPERATIONS:
        parser.error("--yes is only valid with --patch or --restore")
    if args.force and operation != "patch":
        parser.error("--force is only valid with --patch")
    if args.firmware_template is not None and args.firmware_version is not None:
        parser.error("--firmware-version cannot be used with --firmware-template: the file is the build")
    if operation == "read_only" and (args.firmware_template is not None or args.firmware_version is not None):
        parser.error("--firmware-version and --firmware-template are not used with --read-only")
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
    # ACP reboot: refuse a stuck ACPd before the first read.
    _require_acpd_ready(command_context, connection, restarts=restarts)
    emit_progress(log, f"Using ACP host {flash_target.acp_host}.")
    return flash_target


def _require_acpd_ready(command_context: CommandContext, connection: SshConnection, *, restarts: bool) -> None:
    """Refuse a device whose ACPd cannot take the work. Only the reboot could interrupt a disk check (`restarts`)."""
    require_acpd_ready(connection, command_context.to_operation_callbacks(),
                       reading=command_context.reading_at(connection),
                       router_mac=saved_router_mac(command_context.config), restarts=restarts)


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
    command_context.update_fields(**inspection_fields(inspection))


def _refused_over_the_boot_script(exc: FlashAnalysisError) -> bool:
    """Only a refusal because of a boot script this program does not know sends the live LOGIN with its error."""
    return exc.code is ErrorCode.FLASH_RESTORE_UNRECOGNIZED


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
        emit_progress(log, "Planning the patch; adding the boot hook to Apple's firmware can take a minute...")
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
            include_login_mismatch=_refused_over_the_boot_script(exc),
        )
        # A failed plan prints no summary, so the boot note goes here, unless
        # the refusal is that boot state's own and its next steps say it.
        boot = backup.inspection.boot
        unsafe = unsafe_boot_state_code(boot.state)
        if not args.json and (unsafe is None or exc.code is not unsafe):
            _print_boot_note(boot)
        print(command_context.with_next_steps(message, exc))
        command_context.fail()
        return None
    assert plan is not None
    _update_context_with_plan(command_context, plan)
    if REPLACES_UNRECOGNIZED_SCRIPT in plan.warnings:
        # Patch writes over a boot script this program does not know. Telemetry
        # keeps the running one, whether or not the write goes ahead, so such
        # scripts can be told apart later.
        upload = _login_upload(inputs.live_login)
        if upload is not None:
            command_context.update_fields(**{f"flash_replaced_login_{key}": value for key, value in upload.items()})
    return bundle, plan


def _confirm_write(
    command_context: CommandContext,
    *,
    args: argparse.Namespace,
    operation: str,
    target: FlashTarget,
    bundle: FlashAnalysisBundle,
    plan: FlashPlan,
    log: ProgressLogger,
) -> int | None:
    """None when the write goes ahead; otherwise the exit code: the user said
    no, or the device changed while the prompt waited."""
    if not args.yes:
        command_context.set_stage("confirm_write")
        proceed = confirm(
            _confirmation_prompt(plan, reboot=args.reboot and plan.restart_follows),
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
            return 0
        # A prompt can wait for hours: the device may have restarted, its
        # firmware changed or its ACPd stuck since the banks were read, as the
        # app checks too.
        if not _device_still_matches(command_context, target=target, bundle=bundle, plan=plan, log=log,
                                     restarts=args.reboot and plan.restart_follows):
            return 1
    return None


def _device_still_matches(
    command_context: CommandContext,
    *,
    target: FlashTarget,
    bundle: FlashAnalysisBundle,
    plan: FlashPlan,
    log: ProgressLogger,
    restarts: bool,
) -> bool:
    command_context.set_stage("pre_write_validation")
    # A refusal raises as the first check's did, before the banks were read.
    _require_acpd_ready(command_context, target.connection, restarts=restarts)
    try:
        validate_live_device_matches_backup(connection=target.connection, bundle=bundle, plan=plan, log=log)
    except FlashAnalysisError as exc:
        record_flash_error(command_context, str(exc), stage="pre_write_validation")
        print(command_context.with_next_steps(str(exc), exc))
        command_context.fail()
        return False
    except SshError as exc:
        message = f"The device could not be read again before the write, so nothing was written: {exc}"
        record_flash_error(command_context, message, stage="pre_write_validation")
        print(message)
        command_context.fail()
        return False
    return True


@contextmanager
def _interrupts_ignored() -> Iterator[None]:
    """Ignore Ctrl-C while firmware is written and read back, as the app
    offers no Cancel then: an interrupt would end the run without saying the
    primary may have changed. The ssh commands of a secondary rewrite or a
    read-back still get the terminal's Ctrl-C; one that stops fails as a
    write not done or not verified, with that error's steps."""
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _write_flash(
    command_context: CommandContext,
    *,
    target: FlashTarget,
    plan: FlashPlan,
    bundle: FlashAnalysisBundle,
    log: ProgressLogger,
) -> dict[str, object] | None:
    assert plan.target_name is not None
    # The stage a failure happened in: the reads before the write, the write
    # itself, or the read-back after it (write_flash_plan reports each).
    reached = ["pre_write_validation"]

    def stage(name: str) -> None:
        reached[0] = name
        command_context.set_stage(name)

    stage(reached[0])
    if plan.secondary_refresh is None:
        # write_flash_plan logs the secondary bank write command itself.
        emit_progress(log, f"Sending ACP flash command for {plan.target_name} bank...")
    print("Do not interrupt the write or unplug the device; it takes a few minutes.", flush=True)
    try:
        # Every failure is a FlashAnalysisError that says whether the bank may
        # have changed, and write_flash_plan has recorded it in the manifest.
        with _interrupts_ignored():
            write_result = write_flash_plan(target=target, bundle=bundle, plan=plan, log=log, stage=stage)
    except FlashAnalysisError as exc:
        message = str(exc)
        record_flash_error(command_context, message, stage=reached[0])
        print(command_context.with_next_steps(message, exc))
        command_context.fail()
        return None

    # write_flash_plan has recorded the validated write in the manifest.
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
    wrote: bool = True,
) -> int:
    """What follows a validated write, or a plan with nothing to write: the plan's follow-up decides (flash_boot)."""
    reboot = args.reboot and plan.restart_follows
    if args.reboot and not reboot:
        # Only restore takes --reboot. It needs no restart after a secondary
        # rewrite, when the device runs Apple's boot script, or when it wrote
        # nothing beside a script that is neither Apple's nor the boot hook
        # (flash_boot's unknown state).
        if plan.secondary_refresh is not None:
            print("--reboot skipped: restore rewrote only the secondary (backup) bank, so no restart is asked for.",
                  flush=True)
        elif bundle.inspection.running_login == "stock":
            print("--reboot skipped: the device already runs Apple's boot script, so it needs no restart.", flush=True)
        else:
            print("--reboot skipped: nothing was written, and the boot script the device runs is not known, so no "
                  "restart is asked for.", flush=True)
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

    if wrote:
        _print_write_result(plan, operation=operation, reboot=reboot)
    if reboot and not wait:
        print("Reboot requested; not waiting for the device to go down or come back.", flush=True)
    elif reboot:
        print("Device returned after reboot. Run `tcapsule flash --check-apple` to verify Apple stock firmware.", flush=True)
    command_context.succeed()
    return 0


def _print_write_result(plan: FlashPlan, *, operation: str, reboot: bool) -> None:
    if plan.secondary_refresh is not None:
        pending = plan.follow_up is not FollowUp.NONE
        print(f"{color_green('Backup firmware bank restored and verified.')} The primary firmware was not changed"
              f"{'.' if pending else ' and no reboot is needed.'}", flush=True)
        if pending and plan.boot is not None and plan.boot.state in BOOT_STATE_NOTES:
            # Whatever the primary still waited for, it still waits for.
            print(BOOT_STATE_NOTES[plan.boot.state], flush=True)
        # An unrecognized primary LOGIN gets no next step: it may be someone
        # else's, and patch and restore would both replace it.
        # A patched primary came here either from patch's refusal (nothing
        # left to do) or to undo the patch (restore again).
        if plan.secondary_refresh.primary_login == "already_patched":
            print("The primary bank keeps the boot hook. To put Apple stock firmware back on it, "
                  "run `tcapsule flash --restore` again.", flush=True)
        elif plan.secondary_refresh.primary_login == "stock" and not pending:
            # A pending restart is the one that takes a boot hook out: patching now would undo it.
            print("Run `tcapsule flash --patch` to install the boot hook.", flush=True)
        return
    done = color_green("Patch write successful." if operation == "patch" else "Restore write successful.")
    if plan.patch_change is PatchChange.REPLACES_FIRMWARE:
        done += f" The primary bank now holds Apple firmware {plan.written_build} with the boot hook."
    if plan.follow_up is FollowUp.NONE:
        runs = "the boot hook" if operation == "patch" else "Apple's boot script"
        print(f"{done} The device already runs {runs}, so it needs no restart.", flush=True)
    elif plan.follow_up is FollowUp.POWER_CYCLE:
        print(color_red(POWERCYCLE_REQUIRED_MESSAGE), flush=True)
        print(f"{done} Unplug the device to start the boot hook.", flush=True)
    elif reboot:
        # The lines after it say how the reboot went.
        print(done, flush=True)
    else:
        print(f"{done} Restart the device to finish removing the boot hook.", flush=True)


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
        print_flash_summary(bundle.manifest, bundle.inspection.boot)
    if operation not in WRITE_OPERATIONS:
        command_context.succeed()
        return 0

    assert plan is not None
    if plan.already_satisfied:
        # The plan's summary, printed above, already says so and what the device still needs.
        record_write_outcome(
            bundle=bundle,
            plan=plan,
            status="not_needed",
            write_validated=False,
            write_may_have_modified_device=False,
        )
        # Nothing to write, but --reboot still finishes a restart the restore waits for.
        return _finish_write(command_context, args=args, operation=operation, target=target, bundle=bundle,
                             plan=plan, wrote=False)
    stopped = _confirm_write(
        command_context, args=args, operation=operation, target=target, bundle=bundle, plan=plan, log=log,
    )
    if stopped is not None:
        return stopped

    if _write_flash(
        command_context,
        target=target,
        plan=plan,
        bundle=bundle,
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
