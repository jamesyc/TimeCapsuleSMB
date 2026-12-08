from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
import struct
from typing import TypeVar
import zlib

from timecapsulesmb.apple_firmware import FirmwareDownloads, normalize_syap
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.flash import (
    FIRMWARE_BANK_SIZE,
    FOOTER_SLOT_SIZE,
    BankAnalysis,
    FlashAnalysisError,
    FlashInspection,
    analyze_bank,
    bank_image,
    bank_inspection_status_line,
    footer_reads,
    sha256_hex,
)
from timecapsulesmb.flash_payloads import (
    AcpFlashPayload,
    AppleFirmwareMatch,
    FirmwareNotPublishedError,
    build_download_payload_for_syap,
    build_restore_payload_for_bank,
    choose_patch_build,
    compare_bank_with_build,
    find_apple_firmware_match,
    hooked_payload,
)
from timecapsulesmb.flash_boot import (
    KNOWN_LOGINS,
    UNSAFE_BOOT_STATES,
    BootInfo,
    FollowUp,
    after_primary_write,
    follow_up,
)
from timecapsulesmb.flash_catalog import BuildOutcome
from timecapsulesmb.flash_state import BankContent, CheckOutcome, apple_check_result, bank_content
from timecapsulesmb.integrations.acp import ACPError
from timecapsulesmb.transport.ssh import SshConnection, SshError


# Rewriting the secondary bank (plan/issue177-acpd/flash-secondary-20261007).
# ACPd cannot write it on shipping units: its write-secondary command needs the
# factory `diag` unlock, which has no ACP setter. Apple's own flashctl erases
# the bank and dd writes it through the same raw device ACPd programs a bank
# through. On both kernels below an erase of this unit cannot reach any other
# unit, and a raw write is cut off at the end of the bank. The image's footer
# is written last, so an interrupted write leaves an erased footer, which ACPd
# will not copy over the primary. The bootloader does not check the secondary
# (flash_boot), but it starts it only when the primary fails, and the primary
# is never touched.
SECONDARY_BANK_DEVICE = "/dev/rflash1.raw"
# flashctl reads no input, but </dev/null keeps it from ever taking image
# bytes off the stdin that dd must get whole.
SECONDARY_BANK_WRITE_COMMAND = (
    f"/sbin/flashctl {SECONDARY_BANK_DEVICE} erase </dev/null && /bin/dd of={SECONDARY_BANK_DEVICE} ibs=4096 obs=65536"
)
# Kirkwood (113, 116: SPI NOR, no lock bits) and Orion (106, 109: CFI NOR) are
# the kernels whose flash driver was checked for this write. Never run
# `flashctl unlock`: on Orion it erases every sector's protection bit chip-wide,
# the bootloader's included.
SECONDARY_REFRESH_SYAPS = frozenset({"106", "109", "113", "116"})
SECONDARY_BANK_WRITE_PROTECTED_MESSAGE = (
    "The secondary (backup) firmware bank may be write-protected: after the write it still read back "
    "its previous contents. The primary firmware is unchanged."
)
SECONDARY_BANK_WRITE_FAILED_MESSAGE = (
    "The secondary (backup) firmware bank could not be written. "
    "The primary firmware is unchanged; you can retry."
)
SECONDARY_BANK_UNVERIFIED_MESSAGE = (
    "The secondary (backup) firmware bank was written but could not be verified. "
    "The primary firmware is unchanged; you can retry. "
    "If it keeps failing, this Time Capsule's flash may be failing."
)


def _refuse_unsafe_boot_state(inspection: FlashInspection, action: str) -> None:
    """Refuse a write while the primary would not start or the reads disagree (flash_boot.UNSAFE_BOOT_STATES)."""
    unsafe = UNSAFE_BOOT_STATES.get(inspection.boot.state)
    if unsafe is not None:
        code, reason = unsafe
        raise FlashAnalysisError(f"Refusing to {action}: {reason}", code=code, detail=_bank_status(inspection))


@dataclass(frozen=True)
class SecondaryBankRefresh:
    image: bytes
    footer_checksum: int
    end_offset: int
    primary_sha256: str
    previous_secondary_sha256: str
    # The primary's LOGIN state decides the next step: patch a stock primary,
    # or restore again to put stock firmware back on a patched one.
    primary_login: str

    @property
    def image_sha256(self) -> str:
        return sha256_hex(self.image)

    def to_jsonable(self) -> dict[str, object]:
        return {
            "device": SECONDARY_BANK_DEVICE,
            "image_sha256": self.image_sha256,
            "image_size": len(self.image),
            "footer_checksum": f"0x{self.footer_checksum:08x}",
            "end_offset": self.end_offset,
            "previous_secondary_sha256": self.previous_secondary_sha256,
            "primary_login": self.primary_login,
        }


@dataclass(frozen=True)
class BankAppleFirmwareMatch:
    bank: str
    match: AppleFirmwareMatch
    # flash_state.bank_content, for a bank compared with Apple's catalog
    # (Check Apple Firmware, restore). None when only one downloaded build was
    # compared byte for byte (Validate Apple Restore Firmware), which says
    # nothing about the rest of the catalog.
    content: BankContent | None = None

    def to_jsonable(self) -> dict[str, object]:
        return {
            "bank": self.bank,
            "match": self.match.to_jsonable(),
            "content": None if self.content is None else self.content.value,
        }


class PatchChange(str, Enum):
    """What a patch write changes in the primary bank."""

    # The bank is the build written: only its boot script changes.
    ADDS_HOOK = "adds_hook"
    # Any other firmware, an older build, one Apple does not list or one with
    # a boot script that is not recognized: the build written replaces it, as
    # AirPort Utility's update would.
    REPLACES_FIRMWARE = "replaces_firmware"


@dataclass(frozen=True)
class FlashPlan:
    mode: str
    target_bank: BankAnalysis | None
    payload: AcpFlashPayload | None
    apple_match: AppleFirmwareMatch | None
    already_satisfied: bool
    # What the user should know before writing; the app shows them translated.
    warnings: tuple[Summary, ...] = ()
    apple_matches: tuple[BankAppleFirmwareMatch, ...] = ()
    # Set when restore rewrites an invalid secondary bank; it has no analysis.
    secondary_refresh: SecondaryBankRefresh | None = None
    # flash_boot: what the device starts and runs as this plan was made.
    boot: BootInfo | None = None
    # flash_boot.follow_up: what the device needs once the write is validated,
    # or now, when there is nothing to write.
    follow_up: FollowUp = FollowUp.NONE
    # Restore found a stock primary that matches no build in Apple's catalog.
    not_in_catalog: bool = False
    # A patch write: what it changes in the primary.
    patch_change: PatchChange | None = None

    @property
    def write_requested(self) -> bool:
        return self.mode in {"patch", "restore"} and not self.already_satisfied

    @property
    def target_name(self) -> str | None:
        if self.secondary_refresh is not None:
            return "secondary"
        return None if self.target_bank is None else self.target_bank.name

    @property
    def written_build(self) -> str:
        """The build this plan writes, as text names it (written_build_name)."""
        payload = self.payload
        return _build_name(None, None) if payload is None else _build_name(payload.template_version, payload.template_source)

    @property
    def speaks_for_boot_state(self) -> bool:
        """The plan's summary says what the boot state means for it, so no
        separate boot note is shown. A secondary rewrite leaves the primary,
        and what it waits for, as they are."""
        return self.mode in {"patch", "restore"} and self.secondary_refresh is None

    @property
    def restart_follows(self) -> bool:
        """A restart finishes what this plan leaves. A secondary rewrite never asks for one: its
        confirmation promises none, even while the primary still waits for one."""
        return self.follow_up is FollowUp.RESTART and self.secondary_refresh is None

    def to_jsonable(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "target_bank": self.target_name,
            "secondary_refresh": None if self.secondary_refresh is None else self.secondary_refresh.to_jsonable(),
            "write_requested": self.write_requested,
            "already_satisfied": self.already_satisfied,
            "speaks_for_boot_state": self.speaks_for_boot_state,
            "boot": None if self.boot is None else self.boot.to_jsonable(),
            "follow_up": self.follow_up.value,
            "not_in_catalog": self.not_in_catalog,
            "patch_change": None if self.patch_change is None else self.patch_change.value,
            "warnings": [warning.fields() for warning in self.warnings],
            "payload": None if self.payload is None else self.payload.to_jsonable(),
            "apple_match": None if self.apple_match is None else self.apple_match.to_jsonable(),
            "apple_matches": [match.to_jsonable() for match in self.apple_matches],
        }


def _pending(inspection: FlashInspection) -> FollowUp:
    """What the device needs when the plan leaves the primary as it is (flash_boot)."""
    return follow_up(inspection.boot.state, when_unknown=FollowUp.NONE)


def _after_write(
    inspection: FlashInspection, *, writes: str, when_unknown: FollowUp, replaces_build: bool = False,
) -> FollowUp:
    """What the device needs after a validated primary write of the boot script
    `writes` (classify_login's name), of another build when `replaces_build`."""
    boot = after_primary_write(written_login=writes, running_login=inspection.running_login, replaces_build=replaces_build)
    return follow_up(boot.state, when_unknown=when_unknown)


def _build_name(version: object, source: object) -> str:
    """A build as its version, or as the name of the file it came from.

    It fills translated sentences, so it is a value, never English words;
    every payload names its source, so it is not empty in practice.
    """
    if isinstance(version, str) and version.strip():
        return version
    if isinstance(source, str) and source:
        return Path(source).name
    return ""


def written_build_name(payload: object) -> str:
    """The build a plan's JSON payload writes, as text names it: its version, or the file it came from."""
    if not isinstance(payload, Mapping):
        return _build_name(None, None)
    return _build_name(payload.get("template_version"), payload.get("template_source"))


def write_plan_summary(plan: Mapping[str, object]) -> Summary:
    """The sentence a patch or restore plan leads with, from its JSON; the CLI
    prints it and the app shows it.

    What the device still needs comes first, before "nothing to write" or
    "not in the catalog"; a write the device already runs the result of says
    that no power cycle or restart follows.
    """
    mode = plan.get("mode")
    follow = plan.get("follow_up")
    if plan.get("already_satisfied"):
        if mode == "patch" and follow == FollowUp.POWER_CYCLE.value:
            return Summary(
                "flash.patch_satisfied_power_cycle_pending",
                "The primary bank already has the boot hook. Unplug the device, wait 10 seconds and plug it back in to "
                "start the boot hook.",
            )
        if mode == "restore" and follow == FollowUp.RESTART.value:
            return Summary(
                "flash.restore_satisfied_restart_pending",
                "The primary bank already holds Apple's firmware. Restart the device to finish removing the boot hook.",
            )
        if mode == "restore" and plan.get("not_in_catalog") is True:
            return Summary(
                "flash.restore_not_needed_unpublished",
                "The primary bank has Apple's boot script, so there is no boot hook to remove. Its firmware is not in "
                "Apple's catalog, so restore has nothing to write.",
            )
        return Summary("flash_plan_already_satisfied", "Flash plan is already satisfied; no write is needed.")
    if mode == "restore" and plan.get("secondary_refresh"):
        return Summary(
            "flash.restore_secondary_write_plan_generated",
            "Restore will rewrite the invalid secondary (backup) firmware bank with Apple firmware; "
            "the primary bank is not changed.",
        )
    if mode == "patch" and plan.get("patch_change") == PatchChange.REPLACES_FIRMWARE.value:
        build = written_build_name(plan.get("payload"))
        return Summary(
            "flash.patch_update_plan",
            f"Patch will replace the firmware in the primary bank with Apple firmware {build} and add the boot hook. "
            "After the write, unplug the device, wait 10 seconds and plug it back in to start the new firmware.",
            (build,),
        )
    if mode == "patch" and follow == FollowUp.NONE.value:
        return Summary(
            "flash.patch_write_plan_running",
            "Patch will put the boot hook back in the primary bank. The device still runs it, so no power cycle is "
            "needed after the write.",
        )
    if mode == "restore" and follow == FollowUp.NONE.value:
        return Summary(
            "flash.restore_write_plan_running",
            "Restore will put Apple's firmware back in the primary bank. The device still runs Apple's boot script, "
            "so no restart is needed after the write.",
        )
    # Every other patch or restore plan writes.
    return Summary(f"flash.{mode}_write_plan_generated", f"Flash {mode} write plan generated.")


def _bank_status(inspection: FlashInspection) -> str:
    """Each bank's inspection: the facts behind a refusal."""
    return "\n".join((bank_inspection_status_line(inspection.primary), bank_inspection_status_line(inspection.secondary)))


def _both_backup_banks_valid(inspection: FlashInspection) -> bool:
    return inspection.primary.backup_valid and inspection.secondary.backup_valid


def _only_secondary_invalid(inspection: FlashInspection) -> bool:
    """The primary is a valid backup and the bank this device runs; the secondary is not a valid backup."""
    return (
        inspection.primary.backup_valid
        and inspection.primary.passes_bank_checks
        and not inspection.secondary.backup_valid
    )


def _secondary_needs_refresh(inspection: FlashInspection) -> bool:
    """Only the secondary is bad, and every read of it fails its footer. When any
    read passes, the bank on the chip may be a good fallback, and rewriting it
    would only open a window without one."""
    return _only_secondary_invalid(inspection) and footer_reads(inspection.secondary)[0] == "damaged"


def _secondary_read_mismatch_reason(action: str, inspection: FlashInspection) -> str | None:
    """The refusal reason when the reads of the secondary disagree: it may not be a bank to start from
    if the write stops, and it may still be a good one, so it is not rewritten either."""
    state, detail = footer_reads(inspection.secondary)
    if state != "mismatch":
        return None
    return (
        f"Refusing to {action} because the secondary (backup) firmware bank's reads could not be confirmed: "
        f"{detail}."
    )


FORCED_WITHOUT_BACKUPS = Summary(
    "flash.plan_warning.forced_without_backups",
    "Patching is forced even though a firmware bank is not a valid copy.",
)
FORCED_PAST_READ_MISMATCH = Summary(
    "flash.plan_warning.forced_past_read_mismatch",
    "Patching is forced even though reads of the secondary (backup) firmware bank disagree, so the device may "
    "not start from it if the write stops.",
)
REPLACES_UNRECOGNIZED_SCRIPT = Summary(
    "flash.plan_warning.replaces_unrecognized_script",
    "The primary bank's boot script is neither Apple's nor the boot hook. Patching replaces it.",
)


def _force_warnings(inspection: FlashInspection) -> tuple[Summary, ...]:
    """One warning for each refusal of require_primary_patch_ready that force skips:
    the secondary rewrite refusal is one of the invalid backups."""
    warnings: tuple[Summary, ...] = ()
    if _secondary_read_mismatch_reason("patch primary", inspection) is not None:
        warnings += (FORCED_PAST_READ_MISMATCH,)
    if not _both_backup_banks_valid(inspection):
        warnings += (FORCED_WITHOUT_BACKUPS,)
    return warnings


def require_primary_patch_ready(
    inspection: FlashInspection, *, force: bool = False, secondary_refreshable: bool = True,
) -> BankAnalysis:
    """The primary, when it is safe to write: the secondary must be a backup to start from if the write stops.

    `secondary_refreshable` says whether restore can rewrite an invalid
    secondary here (secondary_refresh_supported), which decides what the
    refusal over one tells the user to do.

    What the primary holds does not matter (patch replaces it), only that the
    device starts it now and that it can be read: deciding what the write
    changes and checking the read-back both need its analysis, so firmware
    this program cannot read is left to AirPort Utility.
    """
    # Even forced: a bank the bootloader skips is not one to patch.
    _refuse_unsafe_boot_state(inspection, "patch primary")
    primary = inspection.primary
    if primary.analysis is None:
        raise _unreadable_bank("patch primary", "primary", inspection)

    mismatch = _secondary_read_mismatch_reason("patch primary", inspection)
    if not force and mismatch is not None:
        raise FlashAnalysisError(mismatch, code=ErrorCode.SECONDARY_BANK_READ_MISMATCH, detail=_bank_status(inspection))

    if not force and _secondary_needs_refresh(inspection):
        if not secondary_refreshable:
            raise _secondary_refresh_unsupported("patch primary", inspection)
        raise FlashAnalysisError(
            "Refusing to patch primary because the secondary (backup) firmware bank is not a valid backup",
            code=ErrorCode.SECONDARY_BANK_INVALID,
            detail=_bank_status(inspection),
        )

    if not force and not _both_backup_banks_valid(inspection):
        raise FlashAnalysisError(
            "Refusing to patch primary because both firmware banks must be valid backups",
            code=ErrorCode.FLASH_PATCH_REFUSED,
            detail=_bank_status(inspection),
        )
    return primary.analysis


def require_restore_primary(inspection: FlashInspection) -> BankAnalysis:
    """Restore writes the primary: the bank the device starts, and the only one ACPd can write.

    The caller has refused the unsafe boot states, a secondary whose reads
    disagree and one to rewrite, so a bank with no analysis passes its
    checksum but holds firmware this program cannot read. The secondary must
    be read too: a footer that passes says only that its bytes are whole, and
    only its analysis says they are firmware the bootloader can start if the
    write stops. A bank with an analysis whose footer every read passes is a
    valid backup (flash.footer_reads), so both banks are then valid backups.
    """
    for bank in (inspection.primary, inspection.secondary):
        if bank.analysis is None:
            raise _unreadable_bank("restore", bank.name, inspection)
    assert inspection.primary.analysis is not None
    return inspection.primary.analysis


def secondary_refresh_supported(inspection: FlashInspection, syap: str | int | None) -> bool:
    """Whether restore can rewrite an invalid secondary on this device: a model
    whose flash driver was checked for the write, with banks of the size checked."""
    return normalize_syap(syap) in SECONDARY_REFRESH_SYAPS and all(
        bank.size == FIRMWARE_BANK_SIZE for bank in (inspection.primary, inspection.secondary)
    )


def _secondary_refresh_unsupported(action: str, inspection: FlashInspection) -> FlashAnalysisError:
    sizes = f"primary {inspection.primary.size} bytes, secondary {inspection.secondary.size} bytes"
    return FlashAnalysisError(
        f"Refusing to {action} because the secondary (backup) firmware bank is not a valid backup, and rewriting it "
        "is not supported on this model yet",
        code=ErrorCode.FLASH_SECONDARY_REFRESH_UNSUPPORTED,
        detail=f"Rewriting is checked on syAP {', '.join(sorted(SECONDARY_REFRESH_SYAPS))} with {FIRMWARE_BANK_SIZE}-byte "
        f"banks; {sizes}\n{_bank_status(inspection)}",
    )


def _unreadable_bank(action: str, bank: str, inspection: FlashInspection) -> FlashAnalysisError:
    """Firmware this program cannot read is left to AirPort Utility: neither
    what a write changes nor its read-back can be checked against it."""
    return FlashAnalysisError(
        f"Refusing to {action} because the {bank} firmware bank could not be analyzed",
        code=ErrorCode.FLASH_BANK_UNREADABLE,
        detail=_bank_status(inspection),
    )


def _candidate_analyses(inspection: FlashInspection) -> tuple[BankAnalysis, ...]:
    """Every bank whose firmware could be read. A bank's own checks (ACPd's
    checksum, the running kernel) say whether the device could run it, not
    whether its bytes are Apple's."""
    return tuple(bank.analysis for bank in (inspection.primary, inspection.secondary) if bank.analysis is not None)


def _require_read_candidates(inspection: FlashInspection) -> tuple[BankAnalysis, ...]:
    candidates = _candidate_analyses(inspection)
    if candidates:
        return candidates
    # No bank could be read: what that means for starting the device comes first.
    _refuse_unsafe_boot_state(inspection, "check the firmware banks")
    raise FlashAnalysisError(
        "No firmware bank could be read, so none was checked against Apple firmware",
        code=ErrorCode.FLASH_BANK_UNREADABLE,
        detail=_bank_status(inspection),
    )


def _selected_active_for_read_plan(inspection: FlashInspection) -> BankAnalysis | None:
    active_bank = inspection.active_bank
    if active_bank == "primary" and inspection.primary.analysis is not None:
        return inspection.primary.analysis
    if active_bank == "secondary" and inspection.secondary.analysis is not None:
        return inspection.secondary.analysis
    return None


def _match_apple_firmware_for_candidates(
    candidates: tuple[BankAnalysis, ...],
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None,
    cache_dir: Path | None,
) -> tuple[BankAppleFirmwareMatch, ...]:
    results: list[BankAppleFirmwareMatch] = []
    # One catalog download for every bank, and once Apple's server cannot be
    # reached, no bank downloads again (apple_firmware.FirmwareDownloads).
    downloads = FirmwareDownloads()
    for bank in candidates:
        match = find_apple_firmware_match(
            bank,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
            cache_dir=cache_dir,
            downloads=downloads,
        )
        results.append(BankAppleFirmwareMatch(bank=bank.name, match=match, content=bank_content(bank.login.classification, match)))
    return tuple(results)


def plan_patch_primary(
    inspection: FlashInspection,
    *,
    force: bool = False,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> FlashPlan:
    """Plan writing Apple's newest build for the model, or the one named, with the boot hook into the primary.

    What the primary holds only decides what changes (PatchChange): nothing
    when it already is that build with the boot hook, only its boot script
    when it is that build, and the whole firmware otherwise.
    """
    primary = require_primary_patch_ready(
        inspection, force=force, secondary_refreshable=secondary_refresh_supported(inspection, syap),
    )
    warnings = _force_warnings(inspection) if force else ()
    build = choose_patch_build(
        syap=syap,
        os_release=inspection.os_release,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    # The boot hook keeps the image's length (flash.hook_image).
    if len(build.image) >= primary.size - FOOTER_SLOT_SIZE:
        raise FlashAnalysisError(
            "Refusing to patch: the firmware to write does not fit the primary bank",
            code=ErrorCode.FLASH_FIRMWARE_INCOMPATIBLE,
            detail=f"{len(build.image)} bytes; the bank holds {primary.size - FOOTER_SLOT_SIZE - 1}",
        )
    change = _patch_change(primary, build.image)
    if change is None:
        return FlashPlan(
            mode="patch",
            boot=inspection.boot,
            follow_up=_pending(inspection),
            target_bank=primary,
            payload=None,
            apple_match=None,
            already_satisfied=True,
            warnings=warnings,
        )
    if primary.login.classification not in KNOWN_LOGINS:
        warnings += (REPLACES_UNRECOGNIZED_SCRIPT,)
    return FlashPlan(
        mode="patch",
        boot=inspection.boot,
        follow_up=_after_write(
            inspection,
            writes="already_patched",
            when_unknown=FollowUp.POWER_CYCLE,
            replaces_build=change is PatchChange.REPLACES_FIRMWARE,
        ),
        target_bank=primary,
        payload=hooked_payload(build),
        apple_match=None,
        already_satisfied=False,
        warnings=warnings,
        patch_change=change,
    )


def _patch_change(primary: BankAnalysis, image: bytes) -> PatchChange | None:
    """What writing Apple's firmware `image` with the boot hook changes in the primary; None when it already holds it."""
    outcome = compare_bank_with_build(primary, image)
    if outcome is BuildOutcome.MATCHED_WITH_HOOK:
        return None
    if outcome is BuildOutcome.MATCHED:
        return PatchChange.ADDS_HOOK
    return PatchChange.REPLACES_FIRMWARE


def plan_restore_apple(
    inspection: FlashInspection,
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> FlashPlan:
    _refuse_unsafe_boot_state(inspection, "restore")
    mismatch = _secondary_read_mismatch_reason("restore", inspection)
    if mismatch is not None:
        raise FlashAnalysisError(mismatch, code=ErrorCode.SECONDARY_BANK_READ_MISMATCH, detail=_bank_status(inspection))
    if _secondary_needs_refresh(inspection):
        return plan_refresh_secondary(
            inspection,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
            cache_dir=cache_dir,
        )
    target = require_restore_primary(inspection)
    try:
        payload = build_restore_payload_for_bank(
            target,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
            cache_dir=cache_dir,
        )
    except FirmwareNotPublishedError as exc:
        if target.login.classification == "already_patched":
            # Patched from a file outside the catalog: only that file, or an
            # AirPort Utility update, can take the boot hook back off.
            raise FlashAnalysisError(
                "Refusing to restore: the primary firmware bank has the boot hook, but the firmware it was patched "
                "from is not in Apple's catalog",
                code=ErrorCode.FLASH_PATCHED_FIRMWARE_NOT_PUBLISHED,
                detail=exc.detail,
            ) from exc
        if target.login.classification != "stock":
            raise FlashAnalysisError(
                "Refusing to restore: the primary firmware bank's boot script is neither Apple's nor the boot hook, "
                "and its firmware matches none of the firmware Apple publishes for this model, so there is no Apple "
                "build to put back",
                code=ErrorCode.FLASH_RESTORE_UNRECOGNIZED,
                detail=exc.detail,
            ) from exc
        # Apple's own boot script and a build Apple's catalog does not list:
        # there is no boot hook to remove, and no build to put back.
        return FlashPlan(
            mode="restore",
            boot=inspection.boot,
            follow_up=_pending(inspection),
            target_bank=target,
            payload=None,
            apple_match=None,
            already_satisfied=True,
            not_in_catalog=True,
        )
    # The payload is the bank's own build, so a bank that differs from it is
    # that build with the boot hook.
    already_satisfied = compare_bank_with_build(target, payload.expected_prefix) is BuildOutcome.MATCHED
    match = apple_match_from_restore_payload(
        payload=payload, matched=already_satisfied, matched_with_boot_hook=not already_satisfied,
    )
    return FlashPlan(
        mode="restore",
        boot=inspection.boot,
        follow_up=(
            _pending(inspection) if already_satisfied
            else _after_write(inspection, writes="stock", when_unknown=FollowUp.RESTART)
        ),
        target_bank=target,
        payload=payload,
        apple_match=match,
        already_satisfied=already_satisfied,
        apple_matches=(
            BankAppleFirmwareMatch(bank=target.name, match=match, content=bank_content(target.login.classification, match)),
        ),
    )


def plan_refresh_secondary(
    inspection: FlashInspection,
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> FlashPlan:
    """Restore the backup bank: Apple's newest firmware for this model, or the version or file named, into the invalid secondary.

    The caller has checked that only the secondary is invalid and both reads of it fail its footer.
    """
    if not secondary_refresh_supported(inspection, syap):
        raise _secondary_refresh_unsupported("restore", inspection)
    payload = build_download_payload_for_syap(
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    image, checksum = bank_image(payload.expected_prefix)
    primary_analysis = inspection.primary.analysis
    assert primary_analysis is not None  # a valid backup has an analysis
    return FlashPlan(
        mode="restore",
        boot=inspection.boot,
        # The primary is not written: whatever it still needs, it needs after this.
        follow_up=_pending(inspection),
        target_bank=None,
        payload=payload,
        # The build to write is compared with no bank.
        apple_match=None,
        already_satisfied=False,
        secondary_refresh=SecondaryBankRefresh(
            image=image,
            footer_checksum=checksum,
            end_offset=len(payload.expected_prefix),
            primary_sha256=inspection.primary.sha256,
            previous_secondary_sha256=inspection.secondary.sha256,
            primary_login=primary_analysis.login.classification,
        ),
    )


def plan_check_apple(
    inspection: FlashInspection,
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> FlashPlan:
    candidates = _require_read_candidates(inspection)
    matches = _match_apple_firmware_for_candidates(
        candidates,
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    # Each bank's result is in apple_matches (flash_state reads them); there is no single match.
    # Nothing is left to do when the check is complete, as its title says.
    outcome = apple_check_result({"apple_matches": [result.to_jsonable() for result in matches]}).outcome
    return FlashPlan(
        mode="check_apple",
        boot=inspection.boot,
        target_bank=_selected_active_for_read_plan(inspection),
        payload=None,
        apple_match=None,
        already_satisfied=outcome is CheckOutcome.COMPLETE,
        apple_matches=matches,
    )


def plan_download_only(
    inspection: FlashInspection,
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> FlashPlan:
    active = _selected_active_for_read_plan(inspection)
    payload = build_download_payload_for_syap(
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    candidates = _candidate_analyses(inspection)
    matches = tuple(
        BankAppleFirmwareMatch(
            bank=bank.name,
            match=apple_match_from_restore_payload(
                payload=payload,
                matched=compare_bank_with_build(bank, payload.expected_prefix) is BuildOutcome.MATCHED,
            ),
        )
        for bank in candidates
    )
    # Each bank is byte for byte the one build downloaded, or not.
    all_apple = bool(matches) and all(result.match.matched for result in matches)
    selected_match = next((result.match for result in matches if active is not None and result.bank == active.name), None)
    if selected_match is None and matches:
        # No bank known to start: the first bank's match, matched only when every bank is.
        selected_match = replace(matches[0].match, matched=all_apple)
    return FlashPlan(
        mode="download_only",
        boot=inspection.boot,
        target_bank=active,
        payload=payload,
        apple_match=selected_match,
        already_satisfied=all_apple,
        apple_matches=matches,
    )


def apple_match_from_restore_payload(
    *, payload: AcpFlashPayload, matched: bool, matched_with_boot_hook: bool = False,
) -> AppleFirmwareMatch:
    return AppleFirmwareMatch(
        matched=matched,
        matched_with_boot_hook=matched_with_boot_hook,
        template_source=payload.template_source,
        template_path=payload.template_path,
        template_product_id=payload.template_product_id,
        template_version=payload.template_version,
        template_sha256=payload.template_sha256,
        inner_sha256=payload.expected_prefix_sha256,
        inner_size=len(payload.expected_prefix),
        key_id=payload.key_id,
        inner_model=payload.inner_model,
        inner_version=payload.inner_version,
    )


def written_bank_problem(previous: bytes, readback: bytes, prefix: bytes) -> str | None:
    """Why `readback` is not `previous` with the image `prefix` written as ACPd writes one, or None.

    ACPd writes the image, then the footer slot's checksum and end offset. How
    far it erases before writing an image shorter than the one it replaces is
    not known, so every other byte must be erased (0xFF) or what it was.
    """
    if len(readback) != len(previous):
        return f"read back {len(readback)} bytes, expected {len(previous)}"
    if readback[: len(prefix)] != prefix:
        return (
            f"the firmware image does not match: read back {sha256_hex(readback[: len(prefix)])}, "
            f"expected {sha256_hex(prefix)}"
        )
    footer = len(previous) - FOOTER_SLOT_SIZE
    if readback[footer : footer + 8] != struct.pack(">II", zlib.adler32(prefix) & 0xFFFFFFFF, len(prefix)):
        return "the footer slot does not hold the image's checksum and length"
    for start, end in ((len(prefix), footer), (footer + 8, len(previous))):
        if readback[start:end] == previous[start:end]:
            continue
        for index in range(start, end):
            if readback[index] != previous[index] and readback[index] != 0xFF:
                return f"byte {index} outside the image is neither erased nor what it was"
    return None


_Read = TypeVar("_Read")


def read_twice(read: Callable[[], _Read], accept: Callable[[_Read], bool]) -> _Read:
    """What `read` returns, read once more when it raised SshError or `accept`
    refused it: some units' flash reads differently from one read to the next,
    and ACPd's checksums are its own reads of that flash. The second read's
    result, or its SshError, is final."""
    try:
        data = read()
    except SshError:
        return read()
    return data if accept(data) else read()


def _not_verified(message: str, *, detail: str | None = None) -> FlashAnalysisError:
    return FlashAnalysisError(message, code=ErrorCode.FLASH_WRITE_NOT_VERIFIED, detail=detail)


def write_and_validate_plan(
    *,
    connection: SshConnection,
    acp_host: str,
    plan: FlashPlan,
    os_release: str,
    flash_firmware_bank_func: object,
    dump_remote_bank_func: object,
    get_property_int_func: object,
    timeout: int,
    on_writing: Callable[[], None] | None = None,
    on_written: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Send the primary write through ACP, then prove it by reading the bank back.

    `on_writing` is told once ACPd has taken the connection, just before the
    write is sent, and `on_written` when ACPd has answered it, before the
    read-back. A connection ACPd refuses writes nothing.
    """
    if plan.target_bank is None or plan.payload is None:
        raise FlashAnalysisError("Flash plan has no write payload")
    target = plan.target_bank
    if target.name != "primary":
        # Shipping units' ACPd writes only the primary (see integrations.acp).
        raise FlashAnalysisError(f"Refusing to write the {target.name} bank through ACP: ACPd writes only the primary")
    payload = plan.payload
    sending = False

    def connected() -> None:
        nonlocal sending
        sending = True
        if on_writing is not None:
            on_writing()

    try:
        result = flash_firmware_bank_func(
            acp_host, connection.password, payload.data, timeout=timeout, on_sending=connected,
        )
    except ACPError as exc:
        if not sending:
            raise FlashAnalysisError(
                f"ACPd did not take the connection for the firmware write, so nothing was written: {exc}",
                code=ErrorCode.REMOTE_ERROR,
            ) from exc
        # Once the write is sent the primary may have changed: every failure says the write is not verified.
        raise _not_verified(f"ACP flash command failed: {exc}") from exc
    if on_written is not None:
        on_written()

    expected_prefix = payload.expected_prefix
    try:
        readback = read_twice(
            lambda: dump_remote_bank_func(connection, target.device),  # type: ignore[operator]
            lambda data: written_bank_problem(target.data, data, expected_prefix) is None,
        )
    except SshError as exc:
        raise _not_verified(f"The {target.name} firmware bank could not be read back after the ACP write: {exc}") from exc
    problem = written_bank_problem(target.data, readback, expected_prefix)
    readback_sha256 = sha256_hex(readback)
    if problem is not None:
        raise _not_verified(
            "Read-back firmware bank does not hold what was written after ACP write.",
            detail=f"{problem}; read back {readback_sha256}.",
        )
    expected_footer_checksum = zlib.adler32(expected_prefix) & 0xFFFFFFFF

    checksum_property = "cks1"
    try:
        acp_checksum = read_twice(
            lambda: get_property_int_func(acp_host, connection.password, checksum_property),  # type: ignore[operator]
            lambda value: value == expected_footer_checksum,
        )
    except ACPError as exc:
        raise _not_verified(f"ACP checksum property {checksum_property} read failed after write: {exc}") from exc
    try:
        readback_analysis = analyze_bank(
            name=target.name,
            device=target.device,
            data=readback,
            acp_checksum=acp_checksum,
            os_release=os_release,
        )
    except FlashAnalysisError as exc:
        raise _not_verified(f"The read-back firmware bank could not be analyzed: {exc}") from exc
    # written_bank_problem has checked the footer slot holds the image's checksum and length.
    if readback_analysis.acp_checksum_matches is not True:
        raise _not_verified(f"ACP {checksum_property} does not match read-back firmware footer after write")
    # Only a restore that writes nothing has no boot script to expect, and nothing writes it.
    if readback_analysis.login.classification != payload.expected_login_classification:
        raise _not_verified(
            "Read-back firmware bank LOGIN classification is not the expected one.",
            detail=f"Got {readback_analysis.login.classification}, expected {payload.expected_login_classification}.",
        )

    return {
        "mode": plan.mode,
        "bank": target.name,
        "device": target.device,
        "command": f"0x{result.command:02x}",
        "reply_body_size": len(result.reply_body),
        "reply_body_sha256": sha256_hex(result.reply_body),
        "firmware_payload_sha256": payload.payload_sha256,
        "firmware_payload_size": len(payload.data),
        "expected_prefix_sha256": payload.expected_prefix_sha256,
        "expected_prefix_size": len(payload.expected_prefix),
        "readback_sha256": readback_sha256,
        "readback_prefix_sha256": sha256_hex(readback[: len(expected_prefix)]),
        "acp_checksum_property": checksum_property,
        "acp_checksum": f"0x{acp_checksum:08x}",
        "footer_checksum": f"0x{readback_analysis.footer.checksum:08x}",
        "expected_footer_checksum": f"0x{expected_footer_checksum:08x}",
        "login_classification": readback_analysis.login.classification,
    }


def _read_checksum_property(
    get_property_int_func: object, acp_host: str, password: str, name: str, when: str, *, expected: int | None = None,
) -> int:
    """ACPd's checksum `name`, read once more when it is not `expected` (read_twice)."""
    try:
        return read_twice(
            lambda: get_property_int_func(acp_host, password, name),  # type: ignore[operator]
            lambda value: expected is None or value == expected,
        )
    except ACPError as exc:
        if when == "before":
            raise FlashAnalysisError(
                f"ACP checksum property {name} could not be read before the secondary bank write, so nothing was "
                f"written: {exc}",
                code=ErrorCode.REMOTE_ERROR,
            ) from exc
        raise _secondary_not_verified(
            SECONDARY_BANK_UNVERIFIED_MESSAGE, detail=f"ACP checksum property {name} read failed after the write: {exc}",
        ) from exc


def _secondary_not_verified(message: str, *, detail: str | None = None) -> FlashAnalysisError:
    return FlashAnalysisError(message, code=ErrorCode.FLASH_SECONDARY_WRITE_NOT_VERIFIED, detail=detail)


def write_and_validate_secondary_refresh(
    *,
    connection: SshConnection,
    acp_host: str,
    plan: FlashPlan,
    run_write_func: object,
    dump_remote_bank_func: object,
    get_property_int_func: object,
    timeout: int,
    on_writing: Callable[[], None] | None = None,
    on_written: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Write the secondary bank image, then prove it with independent reads.

    `on_writing` is told just before the write command starts, once ACPd's
    checksum of the primary has been read, and `on_written` when the command
    has finished, before the read-back.

    The kernel neither verifies a raw write nor reports an erase that left a
    sector unerased, so the whole bank is read back. ACPd's own cks2 (its
    separate sector by sector read) must equal the footer, and cks1 must not
    move: nothing here may change the primary.
    """
    refresh = plan.secondary_refresh
    if refresh is None or plan.payload is None:
        raise FlashAnalysisError("Flash plan has no secondary bank image")
    password = connection.password
    cks1_before = _read_checksum_property(get_property_int_func, acp_host, password, "cks1", "before")
    if on_writing is not None:
        on_writing()
    try:
        run_write_func(connection, SECONDARY_BANK_WRITE_COMMAND, input_bytes=refresh.image, timeout=timeout)  # type: ignore[operator]
    except SshError as exc:
        raise _secondary_not_verified(SECONDARY_BANK_WRITE_FAILED_MESSAGE, detail=str(exc)) from exc
    if on_written is not None:
        on_written()

    try:
        readback = read_twice(
            lambda: dump_remote_bank_func(connection, SECONDARY_BANK_DEVICE),  # type: ignore[operator]
            lambda data: data == refresh.image,
        )
    except SshError as exc:
        raise _secondary_not_verified(SECONDARY_BANK_UNVERIFIED_MESSAGE, detail=f"Read-back failed: {exc}") from exc
    readback_sha256 = sha256_hex(readback)
    if readback != refresh.image:
        if readback_sha256 == refresh.previous_secondary_sha256:
            raise _secondary_not_verified(SECONDARY_BANK_WRITE_PROTECTED_MESSAGE)
        raise _secondary_not_verified(
            SECONDARY_BANK_UNVERIFIED_MESSAGE, detail=f"Read-back SHA-256 {readback_sha256}, expected {refresh.image_sha256}.",
        )

    cks2 = _read_checksum_property(get_property_int_func, acp_host, password, "cks2", "after",
                                   expected=refresh.footer_checksum)
    if cks2 != refresh.footer_checksum:
        raise _secondary_not_verified(
            SECONDARY_BANK_UNVERIFIED_MESSAGE, detail=f"ACP cks2 0x{cks2:08x}, footer 0x{refresh.footer_checksum:08x}.",
        )
    cks1_after = _read_checksum_property(get_property_int_func, acp_host, password, "cks1", "after", expected=cks1_before)
    if cks1_after != cks1_before:
        # Nothing here writes the primary, yet ACPd's checksum of it moved: it may have changed.
        raise _not_verified(
            "ACP cks1 changed during the secondary bank write.",
            detail=f"Before 0x{cks1_before:08x}, after 0x{cks1_after:08x}.",
        )

    return {
        "mode": plan.mode,
        "bank": "secondary",
        "device": SECONDARY_BANK_DEVICE,
        "firmware_version": plan.payload.template_version,
        "firmware_payload_sha256": plan.payload.payload_sha256,
        "expected_prefix_sha256": plan.payload.expected_prefix_sha256,
        "expected_prefix_size": len(plan.payload.expected_prefix),
        "image_sha256": refresh.image_sha256,
        "readback_sha256": readback_sha256,
        "previous_secondary_sha256": refresh.previous_secondary_sha256,
        "acp_checksum_property": "cks2",
        "acp_checksum": f"0x{cks2:08x}",
        "footer_checksum": f"0x{refresh.footer_checksum:08x}",
        "cks1_before": f"0x{cks1_before:08x}",
        "cks1_after": f"0x{cks1_after:08x}",
    }
