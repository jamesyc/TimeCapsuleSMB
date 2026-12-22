from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from timecapsulesmb.app.context import AppOperationContext
from timecapsulesmb.app.confirmations import build_confirmation, require_confirmation
from timecapsulesmb.app.contracts import flash_backup_payload, flash_plan_payload, flash_write_payload
from timecapsulesmb.app.ops.common import (
    load_request_config,
    require_request_acpd_ready,
    resolve_request_target,
)
from timecapsulesmb.app.ops.deploy import device_operation_error
from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.flash import FlashAnalysisError, FlashInspection
from timecapsulesmb.flash_boot import FollowUp
from timecapsulesmb.flash_record import WriteRecord
from timecapsulesmb.flash_workflow import FlashPlan, PatchChange
from timecapsulesmb.services.app import (
    AppOperationError,
    OperationResult,
    bool_param,
    required_path_param,
    string_param,
)
from timecapsulesmb.services.flash import (
    WRITE_OPERATIONS,
    FlashTarget,
    backup_flash,
    finish_validated_write,
    firmware_source_field,
    inspection_fields,
    plan_fields,
    plan_flash_from_backup,
    record_follow_up_without_reboot,
    require_netbsd4_flash_target,
    save_write_record,
    validate_live_device_matches_backup,
    write_flash_plan,
)
from timecapsulesmb.services.runtime import (
    require_connection_compatibility,
)
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.transport.errors import TransportError


FLASH_ACTIONS = {"backup", "plan", "write"}
PLAN_OPERATIONS = {"patch", "restore", "check_apple", "download_only"}


def flash_operation(params: dict[str, object], context: AppOperationContext) -> OperationResult:
    action = string_param(params, "action", "backup").strip() or "backup"
    if action not in FLASH_ACTIONS:
        raise AppOperationError(f"Unsupported flash action: {action}", code=ErrorCode.VALIDATION_FAILED)
    context.update_fields(flash_action=action)
    if action == "backup":
        return _backup_operation(params, context)
    if action == "plan":
        return _plan_operation(params, context)
    return _write_operation(params, context)


def _optional_path_param(params: dict[str, object], name: str) -> Path | None:
    value = params.get(name)
    if value in (None, ""):
        return None
    return Path(str(value)).expanduser()


def _firmware_version_param(params: dict[str, object]) -> str | None:
    value = string_param(params, "firmware_version").strip()
    return value or None


def _plan_operation_param(params: dict[str, object]) -> str:
    plan_operation = string_param(params, "mode", "patch").strip() or "patch"
    if plan_operation not in PLAN_OPERATIONS:
        raise AppOperationError(f"Unsupported flash plan mode: {plan_operation}", code=ErrorCode.VALIDATION_FAILED)
    return plan_operation


def _write_operation_param(params: dict[str, object]) -> str:
    plan_operation = _plan_operation_param(params)
    if plan_operation not in WRITE_OPERATIONS:
        raise AppOperationError(f"Flash mode {plan_operation} does not write firmware", code=ErrorCode.VALIDATION_FAILED)
    return plan_operation


def _write_reboot_policy(params: dict[str, object], plan_operation: str) -> tuple[bool, bool]:
    # A restore restarts the device when its write leaves a restart to finish
    # (FlashPlan.restart_follows); a patch never asks for one.
    reboot_after_write = plan_operation == "restore"
    wait_after_reboot = bool_param(params, "wait_after_reboot", True) if reboot_after_write else False
    return reboot_after_write, wait_after_reboot


def _resolve_flash_target(config: AppConfig, context: AppOperationContext, *, restarts: bool) -> FlashTarget:
    target = resolve_request_target(config, context, profile="flash", include_probe=False)
    context.stage("check_compatibility")
    try:
        compatibility = require_connection_compatibility(
            target.connection, reading=context.reading_at(target.connection),
            say=context.to_operation_callbacks().message,
        )
    except DeviceError as exc:
        # A probe that did not log in keeps its own code (SSH off, device
        # unreachable, password rejected); it says nothing about the model.
        raise device_operation_error(context, exc) from exc
    try:
        flash_target = require_netbsd4_flash_target(
            target.connection,
            compatibility,
            update_fields=context.update_fields,
            log=context.log,
        )
    except DeviceError as exc:
        raise AppOperationError(str(exc), code=ErrorCode.UNSUPPORTED_DEVICE) from exc
    # Every flash read and write goes through ACPd, and a restore ends in an
    # ACP reboot: refuse a stuck ACPd before the first read. Only the reboot
    # could interrupt a disk check (`restarts`).
    require_request_acpd_ready(context, target.connection, restarts=restarts)
    return flash_target


def _backup_operation(params: dict[str, object], context: AppOperationContext) -> OperationResult:
    config = load_request_config(params, context)
    target = _resolve_flash_target(config, context, restarts=False)
    backup_dir = _optional_path_param(params, "backup_dir")
    context.update_fields(backup_dir=str(backup_dir) if backup_dir is not None else None)
    try:
        bundle = backup_flash(
            target=target,
            backup_dir=backup_dir,
            log=context.log,
            stage=context.stage,
            callbacks=context.to_operation_callbacks(),
        )
    except FlashAnalysisError as exc:
        raise AppOperationError(str(exc), code=exc.code or ErrorCode.OPERATION_FAILED) from exc
    except TransportError as exc:
        raise AppOperationError(f"SSH flash read failed: {exc}", code=ErrorCode.REMOTE_ERROR) from exc
    context.update_fields(**inspection_fields(bundle.inspection))
    return OperationResult(True, flash_backup_payload(bundle.manifest))


def _plan_operation(params: dict[str, object], context: AppOperationContext) -> OperationResult:
    plan_operation = _plan_operation_param(params)
    force = bool_param(params, "force")
    backup_dir = required_path_param(params, "backup_dir")
    firmware_template = _optional_path_param(params, "firmware_template")
    firmware_version = _firmware_version_param(params)
    context.update_fields(
        flash_mode=plan_operation,
        force=force,
        backup_dir=str(backup_dir),
        firmware_template=None if firmware_template is None else firmware_source_field(str(firmware_template)),
        firmware_version=firmware_version,
    )
    try:
        context.stage("inspect_backup")
        context.stage("plan_flash")
        bundle, plan = plan_flash_from_backup(
            backup_dir=backup_dir,
            operation=plan_operation,
            force=force,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
            on_inspected=_record_inspection(context),
        )
    except FlashAnalysisError as exc:
        raise AppOperationError(str(exc), code=exc.code or ErrorCode.OPERATION_FAILED) from exc
    if plan is not None:
        context.update_fields(**plan_fields(plan))
    return OperationResult(True, flash_plan_payload(bundle.manifest))


def _record_inspection(context: AppOperationContext) -> Callable[[FlashInspection], None]:
    """Record the device's firmware state as soon as it is known, refused plans included."""
    return lambda inspection: context.update_fields(**inspection_fields(inspection))


def _presentation_id(plan: FlashPlan) -> str:
    """The app's confirmation for this write: a "running" one when the device already runs what it leaves."""
    if plan.secondary_refresh is not None:
        return "flash.restore_secondary_write"
    if plan.patch_change is PatchChange.REPLACES_FIRMWARE:
        return "flash.patch_update_write"
    running = "_running" if plan.follow_up is FollowUp.NONE else ""
    return f"flash.{plan.mode}_write{running}"


def _confirmation_message(target: FlashTarget, plan: FlashPlan) -> str:
    if plan.secondary_refresh is not None:
        return (
            f"The backup (secondary) firmware bank on {target.acp_host} is invalid. The primary bank is not "
            "changed, so the device keeps running it; keep the device powered for a few minutes. "
            "Rewrite the backup bank with Apple stock firmware?"
        )
    if plan.mode == "patch":
        if plan.patch_change is PatchChange.REPLACES_FIRMWARE:
            return (
                f"This replaces the firmware in the primary bank with Apple firmware {plan.written_build} and adds "
                "the boot hook. A manual power cycle is required after a successful write. "
                f"Write it to the primary firmware bank on {target.acp_host}?"
            )
        if plan.follow_up is FollowUp.NONE:
            return (
                "The device still runs the boot hook, so no power cycle is needed after the write. "
                f"Patch the primary firmware bank boot hook on {target.acp_host}?"
            )
        return (
            f"Patch the primary firmware bank boot hook on {target.acp_host} "
            "and acknowledge that manual power cycle is required after a successful write?"
        )
    # Restore writes only the primary (require_restore_primary), and names the
    # build: after a patch that updated the firmware, it is the newer one.
    build = plan.written_build
    if plan.follow_up is FollowUp.NONE:
        return (
            "The device still runs Apple's boot script, so no restart is needed after the write. "
            f"Restore Apple stock firmware {build} to the primary firmware bank on {target.acp_host}?"
        )
    # The only other follow-up a restore leaves is the restart it asks for.
    return (
        f"Restore Apple stock firmware {build} to the primary firmware bank on {target.acp_host} "
        "and reboot after validation?"
    )


def _written_image_context(plan: FlashPlan) -> dict[str, object]:
    """The image the confirmation approves, when the saved bank does not decide it.

    A secondary rewrite has no saved bank to name, and a patch writes the
    catalog's newest build, which Apple can change between the request and
    its confirmation.
    """
    if plan.payload is None:
        return {}
    if plan.secondary_refresh is not None:
        return {"image_sha256": plan.secondary_refresh.image_sha256, "firmware_version": plan.payload.template_version}
    if plan.mode == "patch":
        return {"image_sha256": plan.payload.expected_prefix_sha256, "firmware_version": plan.payload.template_version}
    return {}


def _write_operation(params: dict[str, object], context: AppOperationContext) -> OperationResult:
    plan_operation = _write_operation_param(params)
    reboot_after_write, wait_after_reboot = _write_reboot_policy(params, plan_operation)
    force = bool_param(params, "force")
    backup_dir = required_path_param(params, "backup_dir")
    firmware_template = _optional_path_param(params, "firmware_template")
    firmware_version = _firmware_version_param(params)
    context.update_fields(
        flash_mode=plan_operation,
        force=force,
        backup_dir=str(backup_dir),
        firmware_template=None if firmware_template is None else firmware_source_field(str(firmware_template)),
        firmware_version=firmware_version,
        reboot_after_write=reboot_after_write,
        wait_after_reboot=wait_after_reboot,
    )

    try:
        context.stage("inspect_backup")
        context.stage("plan_flash")
        bundle, plan = plan_flash_from_backup(
            backup_dir=backup_dir,
            operation=plan_operation,
            force=force,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
            on_inspected=_record_inspection(context),
        )
    except FlashAnalysisError as exc:
        raise AppOperationError(str(exc), code=exc.code or ErrorCode.OPERATION_FAILED) from exc
    if plan is None:
        raise AppOperationError("Flash write has no plan", code=ErrorCode.VALIDATION_FAILED)
    context.update_fields(**plan_fields(plan))
    if plan.already_satisfied:
        save_write_record(bundle=bundle, plan=plan, record=WriteRecord().not_needed())
        # Nothing was confirmed, so no restart is asked for, as the CLI asks
        # only under --reboot; the plan's summary says what the device needs.
        record_follow_up_without_reboot(bundle=bundle, plan=plan)
        return OperationResult(True, flash_write_payload(bundle.manifest))

    secondary_refresh = plan.secondary_refresh is not None
    if not plan.restart_follows:
        # Nothing to restart for: the device already runs what the write
        # leaves, it needs unplugging, or only the secondary is rewritten.
        reboot_after_write = False
        wait_after_reboot = False
        context.update_fields(reboot_after_write=False, wait_after_reboot=False)
    config = load_request_config(params, context)
    target = _resolve_flash_target(config, context, restarts=reboot_after_write)
    bank = plan.target_name
    context.update_fields(target_bank=bank)
    presentation_id = _presentation_id(plan)
    context.stage("confirm_write")
    require_confirmation(
        params,
        build_confirmation(
            operation="flash",
            params=params,
            title="Confirm firmware flash write",
            message=_confirmation_message(target, plan),
            action_title="Write Firmware",
            risk="destructive",
            summary=f"Flash {plan_operation} firmware write",
            context={
                "host": target.acp_host,
                "backup_dir": str(bundle.backup_dir),
                "mode": plan_operation,
                "target_bank": bank,
                "target_sha256": None if plan.target_bank is None else plan.target_bank.sha256,
                "reboot_after_write": reboot_after_write,
                "wait_after_reboot": wait_after_reboot,
                **_written_image_context(plan),
            },
            presentation_id=presentation_id,
            presentation_values={
                "host": target.acp_host,
                "backup_dir": str(bundle.backup_dir),
                "mode": plan_operation,
                "target_bank": bank,
                # The build a patch or restore writes, as its confirmation names it.
                "firmware": plan.written_build,
                "reboot_after_write": reboot_after_write,
                "wait_after_reboot": wait_after_reboot,
            },
        ),
    )

    try:
        context.stage("pre_write_validation")
        validate_live_device_matches_backup(
            connection=target.connection,
            bundle=bundle,
            plan=plan,
            log=context.log,
        )
    except FlashAnalysisError as exc:
        raise AppOperationError(str(exc), code=exc.code or ErrorCode.OPERATION_FAILED) from exc
    except TransportError as exc:
        raise AppOperationError(
            f"The device could not be read again before the write, so nothing was written: {exc}",
            code=ErrorCode.REMOTE_ERROR,
        ) from exc
    try:
        if not secondary_refresh:
            # write_flash_plan logs the secondary bank write command itself.
            context.log("Sending ACP flash command...")
        # Every failure from here on is a FlashAnalysisError that says whether
        # the bank may have changed. write_flash_plan reports the write stage
        # once the write starts and records a failure in the manifest.
        write_flash_plan(
            target=target,
            bundle=bundle,
            plan=plan,
            log=context.log,
            stage=context.stage,
            callbacks=context.to_operation_callbacks(),
        )
    except FlashAnalysisError as exc:
        raise AppOperationError(str(exc), code=exc.code or ErrorCode.OPERATION_FAILED) from exc
    try:
        finish_validated_write(
            target=target,
            bundle=bundle,
            plan=plan,
            reboot=reboot_after_write,
            wait=wait_after_reboot,
            callbacks=context.to_operation_callbacks(),
        )
    except RebootFlowError as exc:
        raise AppOperationError(str(exc), code=exc.code) from exc
    return OperationResult(True, flash_write_payload(bundle.manifest))
