from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
from typing import Callable

from timecapsulesmb.apple_firmware import firmware_source_field, normalize_syap
from timecapsulesmb.core.config import AIRPORT_IDENTITIES_BY_SYAP
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.net import endpoint_host
from timecapsulesmb.core.paths import atomic_write_bytes, default_user_data_dir, safe_path_part
from timecapsulesmb.device.compat import DeviceCompatibility, is_netbsd4_payload_family, payload_family_description
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.flash import (
    FOOTER_SLOT_SIZE,
    FlashAnalysisError,
    FlashInspection,
    inspection_to_jsonable,
    inspect_flash_banks,
    require_zopfli_gzip_available,
    sha256_hex,
)
from timecapsulesmb.flash_record import WriteRecord
from timecapsulesmb.flash_workflow import (
    SECONDARY_BANK_DEVICE,
    SECONDARY_BANK_WRITE_COMMAND,
    FlashPlan,
    PatchChange,
    plan_check_apple,
    plan_download_only,
    plan_patch_primary,
    plan_restore_apple,
    read_twice,
    write_and_validate_plan,
    write_and_validate_secondary_refresh,
)
from timecapsulesmb.integrations.acp import ACPError, flash_firmware_bank, get_property_int
from timecapsulesmb.services.acpd_release import settled_read
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.reboot import RebootFlowError, reboot_device
from timecapsulesmb.transport.ssh import SshConnection, run_ssh_capture_bytes, run_ssh_input


FLASH_READ_TIMEOUT_SECONDS = 180
# Banks are read in blocks of this size: a whole number of them makes a bank.
FLASH_READ_BLOCK_SIZE = 65536
# ACPd answers the ACP flash command only after it has erased, written and
# verified the bank. Field writes took up to 200 s; 300 s cut off replies, and a
# user told "failed" while ACPd is still writing may power-cycle mid-write.
FLASH_WRITE_TIMEOUT_SECONDS = 600
WRITE_OPERATIONS = {"patch", "restore"}
READ_OPERATIONS = {"read_only", "patch", "restore", "check_apple", "download_only"}
STALE_BACKUP_AFTER_WRITE_MESSAGE = (
    "This flash backup was used for a firmware write. Back up and inspect again before planning another flash action."
)
FLASH_RESTORE_REBOOT_NO_DOWN_MESSAGE = (
    "Firmware restore write validated, but the device did not restart after the reboot request."
)
FLASH_UNSUPPORTED_DEVICE_MESSAGE = (
    "flash is only supported for NetBSD 4 AirPort storage devices. "
    "If your device should be supported, please add details to "
    "https://github.com/jamesyc/TimeCapsuleSMB/issues/160."
)


@dataclass(frozen=True)
class FlashTarget:
    connection: SshConnection
    acp_host: str
    compatibility: DeviceCompatibility


@dataclass(frozen=True)
class FlashInputs:
    primary: bytes
    secondary: bytes
    cks1: int | None
    cks2: int | None
    syap: str
    live_login: bytes
    # A second read of each bank's footer slot (flash.footer_reads); None when
    # it was not read.
    primary_footer_reread: bytes | None = None
    secondary_footer_reread: bytes | None = None


@dataclass(frozen=True)
class FlashAnalysisBundle:
    inspection: FlashInspection
    backup_dir: Path
    manifest: dict[str, object]


def _emit(log: object | None, message: str) -> None:
    if log is None:
        return
    log(message)  # type: ignore[misc]


def default_flash_backup_root() -> Path:
    return default_user_data_dir() / "flash-backups"


def build_flash_backup_dir(*, base_dir: Path | None, host: str, syap: str) -> Path:
    if base_dir is not None:
        return base_dir.expanduser().resolve()
    root = default_flash_backup_root()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%fZ")
    return root / f"{timestamp}-{safe_path_part(host)}-syAP{safe_path_part(syap)}"


def require_netbsd4_flash_target(
    connection: SshConnection,
    compatibility: DeviceCompatibility,
    *,
    update_fields: Callable[..., None] | None = None,
    log: Callable[[str], None] | None = None,
    unsupported_message: str = FLASH_UNSUPPORTED_DEVICE_MESSAGE,
) -> FlashTarget:
    if update_fields is not None:
        update_fields(device_family=compatibility.payload_family)
    if not is_netbsd4_payload_family(compatibility.payload_family):
        raise DeviceError(unsupported_message)
    if log is not None:
        log(f"Using {payload_family_description(compatibility.payload_family)} payload family for flash work.")
    return FlashTarget(
        connection=connection,
        acp_host=endpoint_host(connection.host),
        compatibility=compatibility,
    )


def dump_remote_bank(connection: SshConnection, device: str, *, log: object | None = None) -> bytes:
    _emit(log, f"SSH: /bin/dd if={device} bs={FLASH_READ_BLOCK_SIZE} 2>/dev/null")
    return run_ssh_capture_bytes(
        connection,
        f"/bin/dd if={device} bs={FLASH_READ_BLOCK_SIZE} 2>/dev/null",
        timeout=FLASH_READ_TIMEOUT_SECONDS,
    )


def read_footer_slot(connection: SshConnection, device: str, bank_size: int, *, log: object | None = None) -> bytes | None:
    """Read a bank's footer slot again, apart from the dump.

    It reads the bank's last block the way the dump reads every block, and
    returns the slot at its end: whatever came back when the read was short,
    so a failed read counts as a disagreeing one. None when the bank is not a
    whole number of blocks, so no block ends at the slot.
    """
    if bank_size < FLASH_READ_BLOCK_SIZE or bank_size % FLASH_READ_BLOCK_SIZE:
        return None
    command = f"/bin/dd if={device} bs={FLASH_READ_BLOCK_SIZE} skip={bank_size // FLASH_READ_BLOCK_SIZE - 1} count=1 2>/dev/null"
    _emit(log, f"SSH: {command}")
    block = run_ssh_capture_bytes(connection, command, timeout=60)
    return block[-FOOTER_SLOT_SIZE:] if len(block) == FLASH_READ_BLOCK_SIZE else block


def read_live_login(connection: SshConnection, *, log: object | None = None) -> bytes:
    _emit(log, "SSH: /bin/dd if=/etc/rc.d/LOGIN bs=4096 2>/dev/null")
    return run_ssh_capture_bytes(connection, "/bin/dd if=/etc/rc.d/LOGIN bs=4096 2>/dev/null", timeout=30)


def settled_property_reader(connection: SshConnection, callbacks: OperationCallbacks | None) -> Callable[..., int]:
    """integrations.acp.get_property_int for the device at `connection`, read
    again when one of Apple's own programs held ACPd's network port
    (acpd_release.settled_read). Every ACP read of the flash commands goes
    through it: they run minutes after the preflight, and one that fails after
    a write calls a good write unverified."""
    def read(host: str, password: str, name: str, **kwargs: object) -> int:
        return settled_read(
            connection, lambda: get_property_int(host, password, name, **kwargs), callbacks or OperationCallbacks())
    return read


def read_acp_property_int(read_property: Callable[..., int], acp_host: str, password: str, name: str) -> int:
    try:
        return read_property(acp_host, password, name)
    except ACPError as exc:
        raise FlashAnalysisError(f"ACP property {name} read failed: {exc}", code=ErrorCode.REMOTE_ERROR) from exc


def read_flash_inputs(
    connection: SshConnection,
    *,
    acp_host: str,
    password: str,
    log: object | None = None,
    callbacks: OperationCallbacks | None = None,
) -> FlashInputs:
    """Both banks, ACPd's checksums of them and its product, and the running
    LOGIN. `callbacks` hears a wait for ACPd's port (settled_property_reader)."""
    read_property = partial(read_acp_property_int, settled_property_reader(connection, callbacks), acp_host, password)
    _emit(log, "Reading primary firmware bank from /dev/rflash0.raw...")
    primary = dump_remote_bank(connection, "/dev/rflash0.raw", log=log)
    _emit(log, "Reading secondary firmware bank from /dev/rflash1.raw...")
    secondary = dump_remote_bank(connection, "/dev/rflash1.raw", log=log)
    _emit(log, "Reading each bank's footer slot again...")
    primary_footer_reread = read_footer_slot(connection, "/dev/rflash0.raw", len(primary), log=log)
    secondary_footer_reread = read_footer_slot(connection, "/dev/rflash1.raw", len(secondary), log=log)
    _emit(log, "Reading ACP checksum properties cks1 and cks2...")
    cks1 = read_property("cks1")
    cks2 = read_property("cks2")
    _emit(log, "Reading ACP product property syAP...")
    syap = normalize_syap(read_property("syAP"))
    _emit(log, "Reading live /etc/rc.d/LOGIN...")
    live_login = read_live_login(connection, log=log)
    return FlashInputs(
        primary=primary, secondary=secondary, cks1=cks1, cks2=cks2, syap=syap, live_login=live_login,
        primary_footer_reread=primary_footer_reread, secondary_footer_reread=secondary_footer_reread,
    )


def dump_remote_bank_for_validation(connection: SshConnection, device: str, *, log: object | None = None) -> bytes:
    _emit(log, f"Reading back written firmware bank from {device}...")
    return dump_remote_bank(connection, device, log=log)


def get_property_int_for_validation(
    read_property: Callable[..., int],
    host: str,
    password: str,
    name: str,
    *,
    log: object | None = None,
    **kwargs: object,
) -> int:
    # The secondary bank write reads cks1 before the write too.
    _emit(log, f"Reading ACP checksum property {name}...")
    return read_property(host, password, name, **kwargs)


def _mark_manifest_no_write(manifest: dict[str, object], decision: str) -> None:
    banks = manifest.get("banks")
    if not isinstance(banks, list):
        return
    for bank in banks:
        if isinstance(bank, dict):
            bank["would_write"] = False
            bank["write_decision"] = decision


def _manifest_banks(manifest: dict[str, object]) -> list[dict[str, object]]:
    banks = manifest.get("banks")
    if not isinstance(banks, list):
        return []
    return [bank for bank in banks if isinstance(bank, dict)]


def apply_flash_plan_to_manifest(manifest: dict[str, object], plan: FlashPlan) -> None:
    target_name = plan.target_name
    for bank in _manifest_banks(manifest):
        bank_name = str(bank.get("name") or "target")
        if bank.get("name") != target_name:
            bank["would_write"] = False
            if target_name is not None and plan.mode == "patch":
                bank["write_decision"] = "secondary backup left unmodified"
            elif target_name is not None:
                bank["write_decision"] = f"{bank_name} bank left unmodified"
            continue

        bank["would_write"] = plan.write_requested
        if plan.mode == "patch":
            if plan.already_satisfied:
                bank["write_decision"] = "primary bank already patched; no write needed"
            elif plan.patch_change is PatchChange.REPLACES_FIRMWARE:
                bank["write_decision"] = f"primary bank update to Apple firmware {plan.written_build} with the boot hook planned"
            elif plan.write_requested:
                bank["write_decision"] = "primary bank patch planned"
        elif plan.secondary_refresh is not None:
            bank["write_decision"] = f"invalid secondary bank rewrite with Apple firmware {plan.written_build} planned"
        elif plan.mode == "restore":
            if plan.write_requested:
                bank["write_decision"] = f"{target_name} bank restore from Apple firmware planned"
            elif plan.not_in_catalog:
                bank["write_decision"] = f"{target_name} bank has no boot hook and is not in Apple's catalog; no write needed"
            else:
                bank["write_decision"] = (
                    f"{target_name} bank already matches requested Apple stock firmware; no write needed"
                )
        elif plan.mode == "check_apple":
            bank["write_decision"] = "check only; no firmware write planned"
        elif plan.mode == "download_only":
            bank["write_decision"] = "download only; no firmware write planned"


def _write_policy_for_operation(operation: str) -> str:
    if operation == "patch":
        return "primary_bank_patch"
    if operation == "restore":
        return "target_bank_restore"
    return "read_only"


def manifest_from_inspection(
    *,
    operation: str,
    inspection: FlashInspection,
    target: FlashTarget,
    inputs: FlashInputs,
    backup_dir: Path,
) -> dict[str, object]:
    payload = inspection_to_jsonable(
        inspection,
        write_policy=_write_policy_for_operation(operation),
    )
    if operation != "patch":
        _mark_manifest_no_write(payload, "backup only; no firmware write planned")
    identity = AIRPORT_IDENTITIES_BY_SYAP.get(inputs.syap)
    files: dict[str, str] = {
        "primary": str(backup_dir / "primary.raw"),
        "secondary": str(backup_dir / "secondary.raw"),
        "manifest": str(backup_dir / "manifest.json"),
    }
    payload.update({
        "operation": operation,
        "host": target.acp_host,
        "syap": inputs.syap,
        "device_model": None if identity is None else identity.mdns_model,
        "os_release": target.compatibility.os_release,
        "backup_dir": str(backup_dir),
        "files": files,
        "acp_properties": {
            "cks1": inputs.cks1,
            "cks2": inputs.cks2,
        },
        # Planning reads the backup back; the footer slots this run read twice
        # are kept for flash.footer_reads.
        "footer_slot_rereads": {
            "primary": None if inputs.primary_footer_reread is None else inputs.primary_footer_reread.hex(),
            "secondary": None if inputs.secondary_footer_reread is None else inputs.secondary_footer_reread.hex(),
        },
        "live_login": {
            "size": len(inputs.live_login),
            "sha256": sha256_hex(inputs.live_login),
            # Planning reads the backup back, and only this run read the live
            # script, so its classification is kept for flash_boot.
            "classification": inspection.running_login,
        },
    })
    return payload


def inspection_fields(inspection: FlashInspection) -> dict[str, object]:
    """The telemetry fields of a firmware inspection, the same from the CLI and the app."""
    primary_analysis = inspection.primary.analysis
    secondary_analysis = inspection.secondary.analysis
    return {
        "active_bank": inspection.active_bank,
        "boot_state": inspection.boot.state.value,
        "primary_backup_valid": inspection.primary.backup_valid,
        "secondary_backup_valid": inspection.secondary.backup_valid,
        "primary_passes_bank_checks": inspection.primary.passes_bank_checks,
        "secondary_passes_bank_checks": inspection.secondary.passes_bank_checks,
        "primary_login": None if primary_analysis is None else primary_analysis.login.classification,
        "secondary_login": None if secondary_analysis is None else secondary_analysis.login.classification,
    }


def plan_fields(plan: FlashPlan) -> dict[str, object]:
    """The telemetry fields of a flash plan, the same from the CLI and the app."""
    fields: dict[str, object] = {
        "flash_plan_mode": plan.mode,
        "flash_plan_already_satisfied": plan.already_satisfied,
        "flash_plan_follow_up": plan.follow_up.value,
        "flash_patch_change": None if plan.patch_change is None else plan.patch_change.value,
    }
    if plan.target_name is not None:
        fields["flash_plan_target_bank"] = plan.target_name
    if plan.payload is not None:
        fields.update({
            "firmware_template_source": firmware_source_field(plan.payload.template_source),
            "firmware_template_version": plan.payload.template_version,
            "firmware_template_sha256": plan.payload.template_sha256,
            "firmware_payload_sha256": plan.payload.payload_sha256,
            "firmware_payload_size": len(plan.payload.data),
            "firmware_template_key_id": plan.payload.key_id,
        })
    return fields


def save_flash_banks(*, backup_dir: Path, primary: bytes, secondary: bytes) -> None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / "primary.raw").write_bytes(primary)
    (backup_dir / "secondary.raw").write_bytes(secondary)


def save_flash_manifest(*, backup_dir: Path, manifest: dict[str, object]) -> None:
    """Replace the manifest whole: a write records each step in it, and a save
    that fails, on a full disk for example, keeps the one before."""
    atomic_write_bytes(backup_dir / "manifest.json", (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def load_flash_manifest(backup_dir: Path) -> dict[str, object]:
    manifest_path = backup_dir.expanduser().resolve() / "manifest.json"
    try:
        data = json.loads(manifest_path.read_text())
    except OSError as exc:
        raise FlashAnalysisError(f"Flash manifest not found: {manifest_path}") from exc
    except json.JSONDecodeError as exc:
        raise FlashAnalysisError(f"Flash manifest is not valid JSON: {manifest_path}") from exc
    if not isinstance(data, dict):
        raise FlashAnalysisError(f"Flash manifest is not an object: {manifest_path}")
    return data


def _manifest_file_path(manifest: dict[str, object], backup_dir: Path, name: str) -> Path:
    files = manifest.get("files")
    if isinstance(files, dict) and isinstance(files.get(name), str):
        return Path(str(files[name])).expanduser().resolve()
    return backup_dir / f"{name}.raw"


def _parse_optional_int(value: object) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return int(text, 16) if text.lower().startswith("0x") else int(text, 10)
    return None


def _manifest_acp_checksum(manifest: dict[str, object], name: str) -> int | None:
    properties = manifest.get("acp_properties")
    if isinstance(properties, dict):
        value = properties.get("cks1" if name == "primary" else "cks2")
        parsed = _parse_optional_int(value)
        if parsed is not None:
            return parsed
    for bank in _manifest_banks(manifest):
        if bank.get("name") == name:
            return _parse_optional_int(bank.get("acp_checksum"))
    return None


def _manifest_footer_reread(manifest: dict[str, object], name: str) -> bytes | None:
    rereads = manifest.get("footer_slot_rereads")
    value = rereads.get(name) if isinstance(rereads, dict) else None
    if not isinstance(value, str):
        return None
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def _manifest_running_login(manifest: dict[str, object]) -> str | None:
    live_login = manifest.get("live_login")
    classification = live_login.get("classification") if isinstance(live_login, dict) else None
    return classification if isinstance(classification, str) else None


def _refresh_manifest_inspection(manifest: dict[str, object], inspection: FlashInspection, *, operation: str) -> None:
    payload = inspection_to_jsonable(
        inspection,
        write_policy=_write_policy_for_operation(operation),
    )
    if operation != "patch":
        _mark_manifest_no_write(payload, "backup only; no firmware write planned")
    for key in ("active_bank", "write_policy", "boot", "running_login", "banks"):
        manifest[key] = payload[key]


def _read_backup_raw(backup_dir: Path, manifest: dict[str, object]) -> tuple[bytes, bytes]:
    try:
        primary = _manifest_file_path(manifest, backup_dir, "primary").read_bytes()
        secondary = _manifest_file_path(manifest, backup_dir, "secondary").read_bytes()
    except OSError as exc:
        raise FlashAnalysisError(f"Flash backup raw bank file could not be read: {exc}") from exc
    return primary, secondary


def _backup_syap(manifest: dict[str, object]) -> str:
    syap = str(manifest.get("syap") or "").strip()
    if not syap:
        raise FlashAnalysisError("Flash manifest is missing syAP")
    return normalize_syap(syap)


def _backup_os_release(manifest: dict[str, object]) -> str:
    os_release = str(manifest.get("os_release") or "").strip()
    if not os_release:
        raise FlashAnalysisError("Flash manifest is missing os_release")
    return os_release


def _backup_was_used_for_write(manifest: dict[str, object]) -> bool:
    outcome = manifest.get("write_outcome")
    if not isinstance(outcome, dict):
        return False
    return bool(outcome.get("write_may_have_modified_device"))


def require_backup_fresh_for_plan(manifest: dict[str, object]) -> None:
    if _backup_was_used_for_write(manifest):
        # The write may have changed the firmware this backup describes.
        raise FlashAnalysisError(STALE_BACKUP_AFTER_WRITE_MESSAGE, code=ErrorCode.FLASH_BACKUP_OUTDATED)


def inspect_backup(
    backup_dir: Path,
    *,
    operation: str,
) -> FlashAnalysisBundle:
    if operation not in READ_OPERATIONS:
        raise FlashAnalysisError(f"Unsupported flash operation: {operation}")
    backup_dir = backup_dir.expanduser().resolve()
    manifest = load_flash_manifest(backup_dir)
    if operation != "read_only":
        require_backup_fresh_for_plan(manifest)
    primary, secondary = _read_backup_raw(backup_dir, manifest)
    inspection = inspect_flash_banks(
        primary_data=primary,
        secondary_data=secondary,
        cks1=_manifest_acp_checksum(manifest, "primary"),
        cks2=_manifest_acp_checksum(manifest, "secondary"),
        os_release=_backup_os_release(manifest),
        running_login=_manifest_running_login(manifest),
        primary_footer_reread=_manifest_footer_reread(manifest, "primary"),
        secondary_footer_reread=_manifest_footer_reread(manifest, "secondary"),
    )
    _refresh_manifest_inspection(manifest, inspection, operation=operation)
    return FlashAnalysisBundle(
        inspection=inspection,
        backup_dir=backup_dir,
        manifest=manifest,
    )


def backup_flash(
    *,
    target: FlashTarget,
    backup_dir: Path | None,
    log: object | None = None,
    stage: Callable[[str], None] | None = None,
    callbacks: OperationCallbacks | None = None,
) -> FlashAnalysisBundle:
    if stage is not None:
        stage("read_flash")
    inputs = read_flash_inputs(
        target.connection,
        acp_host=target.acp_host,
        password=target.connection.password,
        log=log,
        callbacks=callbacks,
    )
    return save_flash_backup(target=target, inputs=inputs, backup_dir=backup_dir, log=log, stage=stage)


def save_flash_backup(
    *,
    target: FlashTarget,
    inputs: FlashInputs,
    backup_dir: Path | None,
    log: object | None = None,
    stage: Callable[[str], None] | None = None,
) -> FlashAnalysisBundle:
    """Save the banks read from the device and a read-only manifest of them.

    Planning reads this backup back, so the running LOGIN script's
    classification is recorded here: only this run has the live /etc/rc.d/LOGIN.
    """
    resolved_backup_dir = build_flash_backup_dir(base_dir=backup_dir, host=target.acp_host, syap=inputs.syap)
    if stage is not None:
        stage("save_raw_backup")
    _emit(log, f"Saving raw flash backup to {resolved_backup_dir}...")
    save_flash_banks(backup_dir=resolved_backup_dir, primary=inputs.primary, secondary=inputs.secondary)
    if stage is not None:
        stage("analyze_flash")
    _emit(log, "Analyzing flash banks...")
    inspection = inspect_flash_banks(
        primary_data=inputs.primary,
        secondary_data=inputs.secondary,
        cks1=inputs.cks1,
        cks2=inputs.cks2,
        os_release=target.compatibility.os_release,
        live_login=inputs.live_login,
        primary_footer_reread=inputs.primary_footer_reread,
        secondary_footer_reread=inputs.secondary_footer_reread,
    )
    manifest = manifest_from_inspection(
        operation="read_only",
        inspection=inspection,
        target=target,
        inputs=inputs,
        backup_dir=resolved_backup_dir,
    )
    if stage is not None:
        stage("save_backup")
    _emit(log, "Writing flash manifest...")
    save_flash_manifest(backup_dir=resolved_backup_dir, manifest=manifest)
    return FlashAnalysisBundle(
        inspection=inspection,
        backup_dir=resolved_backup_dir,
        manifest=manifest,
    )


def plan_from_operation(
    *,
    operation: str,
    inspection: FlashInspection,
    force: bool,
    syap: str,
    firmware_template: Path | None,
    firmware_version: str | None,
) -> FlashPlan | None:
    if operation == "patch":
        return plan_patch_primary(
            inspection,
            force=force,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
        )
    if operation == "restore":
        return plan_restore_apple(
            inspection,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
        )
    if operation == "check_apple":
        return plan_check_apple(
            inspection,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
        )
    if operation == "download_only":
        return plan_download_only(
            inspection,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
        )
    if operation == "read_only":
        return None
    raise FlashAnalysisError(f"Unsupported flash plan operation: {operation}")


def save_acp_flash_payload(*, backup_dir: Path, plan: FlashPlan) -> Path | None:
    if plan.payload is None:
        return None
    if plan.target_name is None:
        if plan.mode != "download_only":
            return None
        path = backup_dir / f"{plan.mode}.basebinary"
        path.write_bytes(plan.payload.data)
        return path
    suffix = "patched" if plan.mode == "patch" else plan.mode
    path = backup_dir / f"{plan.target_name}.{suffix}.basebinary"
    path.write_bytes(plan.payload.data)
    return path


def plan_flash_from_backup(
    *,
    backup_dir: Path,
    operation: str,
    force: bool,
    firmware_template: Path | None,
    firmware_version: str | None,
    on_inspected: Callable[[FlashInspection], None] | None = None,
) -> tuple[FlashAnalysisBundle, FlashPlan | None]:
    """Inspect a saved backup again and plan `operation` from it.

    `on_inspected` sees the inspection before planning, so a caller can record
    the device's state even when the plan is refused.
    """
    if operation == "patch":
        require_zopfli_gzip_available()
    bundle = inspect_backup(backup_dir, operation=operation)
    if on_inspected is not None:
        on_inspected(bundle.inspection)
    syap = _backup_syap(bundle.manifest)
    bundle.manifest.pop("flash_plan_error", None)
    # An earlier run's write record goes with the plan it was made for.
    # inspect_backup has refused a record that may have changed the banks,
    # so only one that left them as backed up is dropped, and what follows a
    # write (saved_write_record) can find only this run's record.
    bundle.manifest.pop("write_outcome", None)
    bundle.manifest["operation"] = operation
    bundle.manifest["flash_plan_params"] = {
        "operation": operation,
        "force": force,
        "firmware_template": None if firmware_template is None else str(firmware_template),
        "firmware_version": firmware_version,
    }
    try:
        plan = plan_from_operation(
            operation=operation,
            inspection=bundle.inspection,
            force=force,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
        )
    except FlashAnalysisError as exc:
        # Keep the refusal with the backup it was made from, and drop any
        # earlier plan so the manifest never pairs this error with a stale plan.
        bundle.manifest.pop("flash_plan", None)
        bundle.manifest["flash_plan_error"] = {"stage": "plan_flash", "message": str(exc)}
        save_flash_manifest(backup_dir=bundle.backup_dir, manifest=bundle.manifest)
        raise
    if plan is not None:
        payload_path = save_acp_flash_payload(backup_dir=bundle.backup_dir, plan=plan)
        files = bundle.manifest.get("files")
        if isinstance(files, dict) and payload_path is not None:
            if plan.target_name is not None:
                files[f"{plan.target_name}_{plan.mode}_basebinary_payload"] = str(payload_path)
            elif plan.mode == "download_only":
                files[f"{plan.mode}_basebinary_payload"] = str(payload_path)
        bundle.manifest["flash_plan"] = plan.to_jsonable()
        apply_flash_plan_to_manifest(bundle.manifest, plan)
    save_flash_manifest(backup_dir=bundle.backup_dir, manifest=bundle.manifest)
    return bundle, plan


def write_outcome_payload(*, plan: FlashPlan, record: WriteRecord) -> dict[str, object]:
    """The manifest's write_outcome: the plan's bank and build, and what the write did (flash_record)."""
    outcome: dict[str, object] = {"mode": plan.mode}
    if plan.secondary_refresh is not None:
        outcome.update({"bank": "secondary", "device": SECONDARY_BANK_DEVICE})
    elif plan.target_bank is not None:
        outcome.update({
            "bank": plan.target_bank.name,
            "device": plan.target_bank.device,
        })
    if plan.patch_change is not None:
        outcome["patch_change"] = plan.patch_change.value
    if plan.payload is not None:
        outcome.update({
            "firmware": plan.written_build,
            "firmware_payload_sha256": plan.payload.payload_sha256,
            "firmware_payload_size": len(plan.payload.data),
            "expected_prefix_sha256": plan.payload.expected_prefix_sha256,
            "expected_prefix_size": len(plan.payload.expected_prefix),
        })
    outcome.update(record.to_jsonable())
    return outcome


def write_stage_for_plan(plan: FlashPlan) -> str:
    # Patch and restore write the primary; only the secondary rewrite writes the other.
    if plan.secondary_refresh is not None:
        return "write_secondary_bank"
    return "write_primary_bank"


def save_write_record(
    *,
    bundle: FlashAnalysisBundle,
    plan: FlashPlan,
    record: WriteRecord,
    write_result: dict[str, object] | None = None,
) -> WriteRecord:
    """Save the write's record (flash_record) in the backup's manifest, and return it."""
    bundle.manifest["write_outcome"] = write_outcome_payload(plan=plan, record=record)
    if write_result is not None:
        bundle.manifest["write_result"] = write_result
    save_flash_manifest(backup_dir=bundle.backup_dir, manifest=bundle.manifest)
    return record


def saved_write_record(bundle: FlashAnalysisBundle) -> WriteRecord:
    """The record this run saved: what follows the write always comes after it."""
    record = WriteRecord.from_manifest(bundle.manifest.get("write_outcome"))
    if record is None:
        raise ValueError("flash write record: nothing was recorded before what follows the write")
    return record


def validate_live_device_matches_backup(
    *,
    connection: SshConnection,
    bundle: FlashAnalysisBundle,
    plan: FlashPlan,
    log: object | None = None,
) -> None:
    """Refuse a write planned from a saved backup the device no longer matches.

    The bank to be written must still be the one the plan judged, and the
    running boot script the one the plan's follow-up was worked out from: it
    changes when the device restarts after a patch or restore.
    """
    _validate_live_bank(connection=connection, plan=plan, log=log)
    saved_sha256 = _manifest_live_login_sha256(bundle.manifest)
    if saved_sha256 is None:
        return
    _emit(log, "Verifying the running boot script still matches the saved backup...")
    live_sha256 = sha256_hex(read_live_login(connection, log=log))
    if live_sha256 != saved_sha256:
        raise FlashAnalysisError(
            "Refusing to write because the device's running boot script changed since the saved backup; "
            "the device may have restarted",
            code=ErrorCode.FLASH_BACKUP_OUTDATED,
            detail=f"live_login_sha256={live_sha256} backup_live_login_sha256={saved_sha256}",
        )


def _manifest_live_login_sha256(manifest: dict[str, object]) -> str | None:
    live_login = manifest.get("live_login")
    value = live_login.get("sha256") if isinstance(live_login, dict) else None
    return value if isinstance(value, str) and value else None


def _validate_live_bank(*, connection: SshConnection, plan: FlashPlan, log: object | None) -> None:
    if plan.secondary_refresh is not None:
        # The secondary is about to be overwritten; what must not have moved
        # is the primary the plan judged valid.
        _emit(log, "Verifying live primary bank still matches the saved backup...")
        expected = plan.secondary_refresh.primary_sha256
        live_sha256 = sha256_hex(read_twice(
            lambda: dump_remote_bank(connection, "/dev/rflash0.raw", log=log),
            lambda data: sha256_hex(data) == expected,
        ))
        if live_sha256 != plan.secondary_refresh.primary_sha256:
            raise FlashAnalysisError(
                "Refusing to write because the live primary firmware bank changed since the saved backup",
                code=ErrorCode.FLASH_BACKUP_OUTDATED,
                detail=f"live_sha256={live_sha256} backup_sha256={plan.secondary_refresh.primary_sha256}",
            )
        return
    if plan.target_bank is None:
        raise FlashAnalysisError("Flash plan has no target bank")
    _emit(log, f"Verifying live {plan.target_bank.name} bank still matches the saved backup...")
    target = plan.target_bank
    live_sha256 = sha256_hex(read_twice(
        lambda: dump_remote_bank(connection, target.device, log=log),
        lambda data: sha256_hex(data) == target.sha256,
    ))
    if live_sha256 != plan.target_bank.sha256:
        raise FlashAnalysisError(
            "Refusing to write because the live firmware bank changed since the saved backup",
            code=ErrorCode.FLASH_BACKUP_OUTDATED,
            detail=f"bank={plan.target_bank.name} live_sha256={live_sha256} backup_sha256={plan.target_bank.sha256}",
        )


def write_flash_plan(
    *,
    target: FlashTarget,
    bundle: FlashAnalysisBundle,
    plan: FlashPlan,
    log: object | None = None,
    stage: Callable[[str], None] | None = None,
    callbacks: OperationCallbacks | None = None,
) -> dict[str, object]:
    """Write the plan's bank and prove it, recording each step in the manifest.

    `stage` hears the write stage just before the write starts (after the
    reads that come first, such as ACPd's checksum of the primary before a
    secondary rewrite) and post_write_validation once the write itself has
    finished. `callbacks` hears a wait for ACPd's port at one of the ACP
    reads (settled_property_reader). A failure is recorded with the stage it
    reached and whether the write had started, then raised as the
    FlashAnalysisError it was.

    Nothing is sent before the manifest says the write may have started. A
    save that fails keeps the record before it (save_flash_manifest), which
    is never less cautious than what happened. A full disk after a verified
    write ends the run with its OSError, and the manifest still says the
    write was attempting, so the backup reads as outdated.
    """
    # A plan with nothing to write still names its bank and build: writing it
    # would send the build the bank already holds.
    if not plan.write_requested or plan.target_name is None or plan.payload is None:
        raise FlashAnalysisError("Flash plan has nothing to write")
    write_stage = write_stage_for_plan(plan)
    reached = "pre_write_validation"
    record = WriteRecord()

    def enter(name: str) -> None:
        nonlocal reached
        reached = name
        if stage is not None:
            stage(name)

    def writing() -> None:
        nonlocal record
        try:
            record = save_write_record(bundle=bundle, plan=plan, record=record.attempting(stage=write_stage))
        except OSError as exc:
            raise FlashAnalysisError(
                f"The backup's record of the firmware write could not be saved, so nothing was written: {exc}",
                code=ErrorCode.OPERATION_FAILED,
            ) from exc
        enter(write_stage)

    on_written = partial(enter, "post_write_validation")
    read_property = partial(
        get_property_int_for_validation, settled_property_reader(target.connection, callbacks), log=log)
    try:
        if plan.secondary_refresh is not None:
            _emit(log, f"Writing the secondary firmware bank with {SECONDARY_BANK_WRITE_COMMAND}; this takes a few minutes...")
            write_result = write_and_validate_secondary_refresh(
                connection=target.connection,
                acp_host=target.acp_host,
                plan=plan,
                run_write_func=run_ssh_input,
                dump_remote_bank_func=partial(dump_remote_bank_for_validation, log=log),
                get_property_int_func=read_property,
                timeout=FLASH_WRITE_TIMEOUT_SECONDS,
                on_writing=writing,
                on_written=on_written,
            )
        else:
            write_result = write_and_validate_plan(
                connection=target.connection,
                acp_host=target.acp_host,
                plan=plan,
                os_release=target.compatibility.os_release,
                flash_firmware_bank_func=flash_firmware_bank,
                dump_remote_bank_func=partial(dump_remote_bank_for_validation, log=log),
                get_property_int_func=read_property,
                timeout=FLASH_WRITE_TIMEOUT_SECONDS,
                on_writing=writing,
                on_written=on_written,
            )
    except FlashAnalysisError as exc:
        # Sent or not, as the record knows: failed after attempting means it
        # may have changed the bank. A save that fails here keeps the record
        # before it, and must not hide this error.
        with contextlib.suppress(OSError):
            save_write_record(bundle=bundle, plan=plan, record=record.failed(stage=reached, message=str(exc)))
        raise
    save_write_record(bundle=bundle, plan=plan, record=record.validated(), write_result=write_result)
    return write_result


def record_follow_up_without_reboot(*, bundle: FlashAnalysisBundle, plan: FlashPlan) -> None:
    """Record in the manifest what the plan leaves the user to do (flash_boot's follow-up), with no reboot asked."""
    save_write_record(bundle=bundle, plan=plan, record=saved_write_record(bundle).without_reboot(plan.follow_up))


def finish_validated_write(
    *,
    target: FlashTarget,
    bundle: FlashAnalysisBundle,
    plan: FlashPlan,
    reboot: bool,
    wait: bool,
    callbacks: OperationCallbacks,
) -> None:
    """Record what follows the plan in the manifest, and reboot if asked and needed.

    The plan's follow-up (flash_boot) decides: nothing when the device
    already runs what the primary holds; a manual power cycle to start the
    boot hook; a restart, which ACPd is asked for only when `reboot` is set
    and the plan rewrote no secondary (that confirmation promises none).
    A plan with nothing to write still finishes a restart it is waiting for.
    Raises RebootFlowError when the reboot request or wait fails, after
    recording that it failed.
    """
    if not (reboot and plan.restart_follows):
        record_follow_up_without_reboot(bundle=bundle, plan=plan)
        return

    record = save_write_record(bundle=bundle, plan=plan, record=saved_write_record(bundle).reboot_requested(wait=wait))
    try:
        reboot_device(
            target.connection.host,
            target.connection.password,
            wait=wait,
            callbacks=callbacks,
            no_down_message=FLASH_RESTORE_REBOOT_NO_DOWN_MESSAGE,
            ssh=target.connection,
        )
    except RebootFlowError:
        save_write_record(bundle=bundle, plan=plan, record=record.reboot_failed())
        raise
    if wait:
        save_write_record(bundle=bundle, plan=plan, record=record.rebooted())
