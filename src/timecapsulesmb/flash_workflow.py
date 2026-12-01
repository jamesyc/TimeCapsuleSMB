from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
import struct
import zlib

from timecapsulesmb.apple_firmware import normalize_syap
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.flash import (
    BankAnalysis,
    FlashAnalysisError,
    FlashInspection,
    bank_checks_error_message,
    analyze_bank,
    bank_inspection_status_line,
    footer_reads,
    sha256_hex,
)
from timecapsulesmb.flash_payloads import (
    AcpFlashPayload,
    AppleFirmwareMatch,
    FirmwareNotPublishedError,
    build_download_payload_for_syap,
    build_patch_payload_for_bank,
    build_restore_payload_for_bank,
    find_apple_firmware_match,
)
from timecapsulesmb.flash_boot import BootInfo, BootState, FollowUp, after_primary_write, follow_up
from timecapsulesmb.flash_state import APPLE_CONTENTS, BankContent, bank_content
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
FIRMWARE_BANK_SIZE = 0x700000
FIRMWARE_BANK_FOOTER_OFFSET = FIRMWARE_BANK_SIZE - 32
# ACPd refuses bank images under 3 MiB.
MIN_FIRMWARE_BANK_IMAGE_SIZE = 3 * 1024 * 1024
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


class SecondaryBankInvalidError(FlashAnalysisError):
    """Patching was refused only because the secondary bank is not a valid backup."""

    code = ErrorCode.SECONDARY_BANK_INVALID


class SecondaryBankReadMismatchError(FlashAnalysisError):
    """This backup's read of the secondary bank and ACPd's own read disagree about its footer."""

    code = ErrorCode.SECONDARY_BANK_READ_MISMATCH


# The boot states no write may start from, even a forced one (flash_boot).
_UNSAFE_BOOT_STATES = {
    BootState.READS_DISAGREE: (
        ErrorCode.FLASH_READS_DISAGREE,
        "reads of a firmware bank disagree, so it is not clear which bank the device starts from",
    ),
    BootState.NOTHING_BOOTABLE: (
        ErrorCode.FLASH_NO_BOOTABLE_BANK,
        "neither firmware bank holds firmware the device can start from",
    ),
    BootState.PRIMARY_DAMAGED: (
        ErrorCode.FLASH_PRIMARY_DAMAGED,
        "the primary firmware bank fails its checksum, so the device starts from the secondary (backup) bank",
    ),
}


class PrimaryBankDamagedError(FlashAnalysisError):
    """The primary fails the bootloader's check; a restart starts the secondary, which ACPd copies over it."""

    code = ErrorCode.FLASH_PRIMARY_DAMAGED


def unsafe_boot_state_code(state: BootState) -> ErrorCode | None:
    """The code a refusal over `state` carries; None when the state refuses nothing."""
    unsafe = _UNSAFE_BOOT_STATES.get(state)
    return None if unsafe is None else unsafe[0]


class NoBootableBankError(FlashAnalysisError):
    """Neither bank passes its checksum: the device may not start again."""

    code = ErrorCode.FLASH_NO_BOOTABLE_BANK


class ReadsDisagreeError(FlashAnalysisError):
    """Reads of a firmware bank disagree, so which bank the device starts is not known."""

    code = ErrorCode.FLASH_READS_DISAGREE


class RestoreUnrecognizedError(FlashAnalysisError):
    """The primary's boot script is neither Apple's nor the boot hook, and no build in Apple's catalog is the bank."""

    code = ErrorCode.FLASH_RESTORE_UNRECOGNIZED


class PatchedFirmwareNotPublishedError(FlashAnalysisError):
    """Restore cannot find the build the primary was patched from in Apple's catalog."""

    code = ErrorCode.FLASH_PATCHED_FIRMWARE_NOT_PUBLISHED


def _refuse_unsafe_boot_state(inspection: FlashInspection, action: str) -> None:
    """Refuse a write, even a forced one, while the primary would not start or the reads disagree (flash_boot)."""
    state = inspection.boot.state
    if state is BootState.READS_DISAGREE:
        raise ReadsDisagreeError(
            f"Refusing to {action}: reads of a firmware bank disagree, so it is not clear which bank the device "
            "starts from",
            detail=_bank_status(inspection),
        )
    if state is BootState.NOTHING_BOOTABLE:
        raise NoBootableBankError(
            f"Refusing to {action}: neither firmware bank holds firmware the device can start from",
            detail=_bank_status(inspection),
        )
    if state is BootState.PRIMARY_DAMAGED:
        raise PrimaryBankDamagedError(
            f"Refusing to {action}: the primary firmware bank fails its checksum, so the device starts "
            "from the secondary (backup) bank",
            detail=_bank_status(inspection),
        )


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


@dataclass(frozen=True)
class FlashPlan:
    mode: str
    target_bank: BankAnalysis | None
    payload: AcpFlashPayload | None
    apple_match: AppleFirmwareMatch | None
    already_satisfied: bool
    warnings: tuple[str, ...] = ()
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

    @property
    def write_requested(self) -> bool:
        return self.mode in {"patch", "restore"} and not self.already_satisfied

    @property
    def target_name(self) -> str | None:
        if self.secondary_refresh is not None:
            return "secondary"
        return None if self.target_bank is None else self.target_bank.name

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
            "boot": None if self.boot is None else self.boot.to_jsonable(),
            "follow_up": self.follow_up.value,
            "not_in_catalog": self.not_in_catalog,
            "warnings": list(self.warnings),
            "payload": None if self.payload is None else self.payload.to_jsonable(),
            "apple_match": None if self.apple_match is None else self.apple_match.to_jsonable(),
            "apple_matches": [match.to_jsonable() for match in self.apple_matches],
        }


def _follow_up(inspection: FlashInspection, *, writes: str | None, when_unknown: FollowUp) -> FollowUp:
    """What the device needs once the plan is done (flash_boot): after a
    validated primary write of the boot script `writes` (classify_login's
    name), or in the current state when the primary is not written."""
    boot = inspection.boot if writes is None else after_primary_write(
        written_login=writes, running_login=inspection.running_login,
    )
    return follow_up(boot.state, when_unknown=when_unknown)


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
                "start it.",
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
    if not plan.get("write_requested"):
        return Summary(f"flash.{mode}_plan_generated", f"Flash {mode} plan generated.")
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
        f"Refusing to {action} because the secondary (backup) firmware bank read differently in two reads: "
        f"{detail}."
    )


def _force_warnings(inspection: FlashInspection) -> tuple[str, ...]:
    warnings: list[str] = []
    if not _both_backup_banks_valid(inspection):
        warnings.append("patch forced despite one or more invalid backup banks")
    if not inspection.primary.passes_bank_checks:
        warnings.append("patch forced even though the primary bank did not pass active-candidate checks")
    return tuple(warnings)


def require_primary_patch_ready(inspection: FlashInspection, *, force: bool = False) -> BankAnalysis:
    # Even forced: a bank the bootloader skips is not one to patch.
    _refuse_unsafe_boot_state(inspection, "patch primary")
    primary = inspection.primary
    if primary.analysis is None:
        raise _unreadable_bank("patch primary", "primary", inspection)

    mismatch = _secondary_read_mismatch_reason("patch primary", inspection)
    if not force and mismatch is not None:
        raise SecondaryBankReadMismatchError(mismatch, detail=_bank_status(inspection))

    if not force and _secondary_needs_refresh(inspection):
        raise SecondaryBankInvalidError(
            "Refusing to patch primary because the secondary (backup) firmware bank is not a valid backup",
            detail=_bank_status(inspection),
        )

    if not force and not _both_backup_banks_valid(inspection):
        raise FlashAnalysisError(
            "Refusing to patch primary because both firmware banks must be valid backups",
            code=ErrorCode.FLASH_PATCH_REFUSED,
            detail=_bank_status(inspection),
        )

    if not force and not primary.passes_bank_checks:
        raise FlashAnalysisError(
            "Refusing to patch primary because primary is not an active firmware candidate",
            code=ErrorCode.FLASH_PATCH_REFUSED,
            detail=_bank_status(inspection),
        )

    analysis = primary.analysis
    if analysis.login.classification == "already_patched":
        return analysis
    if analysis.login.classification != "stock":
        raise FlashAnalysisError(
            f"Refusing to patch primary bank with LOGIN classification {analysis.login.classification}"
        )
    if analysis.patch is None:
        detail = f": {analysis.patch_error}" if analysis.patch_error else ""
        raise FlashAnalysisError(f"Refusing to patch because primary bank has no patch candidate{detail}")
    return analysis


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


def _unreadable_bank(action: str, bank: str, inspection: FlashInspection) -> FlashAnalysisError:
    """Firmware this program cannot read is left to AirPort Utility: neither
    what a write changes nor its read-back can be checked against it."""
    return FlashAnalysisError(
        f"Refusing to {action} because the {bank} firmware bank could not be analyzed",
        code=ErrorCode.FLASH_BANK_UNREADABLE,
        detail=_bank_status(inspection),
    )


def _candidate_analyses(inspection: FlashInspection) -> tuple[BankAnalysis, ...]:
    candidates: list[BankAnalysis] = []
    for bank in (inspection.primary, inspection.secondary):
        if bank.passes_bank_checks and bank.analysis is not None:
            candidates.append(bank.analysis)
    return tuple(candidates)


def _require_read_candidates(inspection: FlashInspection) -> tuple[BankAnalysis, ...]:
    candidates = _candidate_analyses(inspection)
    if candidates:
        return candidates
    # No bank passes its checks: what that means for starting the device comes first.
    _refuse_unsafe_boot_state(inspection, "check the firmware banks")
    analysis = inspection.strict_analysis
    if analysis is not None:
        raise FlashAnalysisError(bank_checks_error_message(analysis))
    raise FlashAnalysisError("No firmware bank could be checked against Apple firmware")


def _selected_active_for_read_plan(inspection: FlashInspection) -> BankAnalysis | None:
    active_bank = inspection.active_bank
    if active_bank == "primary" and inspection.primary.analysis is not None:
        return inspection.primary.analysis
    if active_bank == "secondary" and inspection.secondary.analysis is not None:
        return inspection.secondary.analysis
    return None


def _is_apple(result: BankAppleFirmwareMatch) -> bool:
    # A download-only result has no content: it says only whether the bank
    # is byte for byte the one build downloaded.
    return result.match.matched if result.content is None else result.content in APPLE_CONTENTS


def _all_apple(matches: tuple[BankAppleFirmwareMatch, ...]) -> bool:
    """Every bank checked is Apple firmware, with or without the boot hook."""
    return bool(matches) and all(_is_apple(result) for result in matches)


def _match_apple_firmware_for_candidates(
    candidates: tuple[BankAnalysis, ...],
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None,
    cache_dir: Path | None,
) -> tuple[BankAppleFirmwareMatch, ...]:
    results: list[BankAppleFirmwareMatch] = []
    for bank in candidates:
        match = find_apple_firmware_match(
            bank,
            syap=syap,
            firmware_template=firmware_template,
            firmware_version=firmware_version,
            cache_dir=cache_dir,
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
    primary = require_primary_patch_ready(inspection, force=force)
    warnings = _force_warnings(inspection) if force else ()
    if primary.login.classification == "already_patched":
        return FlashPlan(
            mode="patch",
            boot=inspection.boot,
            follow_up=_follow_up(inspection, writes=None, when_unknown=FollowUp.NONE),
            target_bank=primary,
            payload=None,
            apple_match=None,
            already_satisfied=True,
            warnings=warnings,
        )
    payload = build_patch_payload_for_bank(
        primary,
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    return FlashPlan(
        mode="patch",
        boot=inspection.boot,
        follow_up=_follow_up(inspection, writes="already_patched", when_unknown=FollowUp.POWER_CYCLE),
        target_bank=primary,
        payload=payload,
        apple_match=None,
        already_satisfied=False,
        warnings=warnings,
    )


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
        raise SecondaryBankReadMismatchError(mismatch, detail=_bank_status(inspection))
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
            raise PatchedFirmwareNotPublishedError(
                "Refusing to restore: the primary firmware bank has the boot hook, but the firmware it was patched "
                "from is not in Apple's catalog",
                detail=exc.detail,
            ) from exc
        if target.login.classification != "stock":
            raise RestoreUnrecognizedError(
                "Refusing to restore: the primary firmware bank's boot script is neither Apple's nor the boot hook, "
                "and its firmware matches none of the firmware Apple publishes for this model, so there is no Apple "
                "build to put back",
                detail=exc.detail,
            ) from exc
        # Apple's own boot script and a build Apple's catalog does not list:
        # there is no boot hook to remove, and no build to put back.
        return FlashPlan(
            mode="restore",
            boot=inspection.boot,
            follow_up=_follow_up(inspection, writes=None, when_unknown=FollowUp.NONE),
            target_bank=target,
            payload=None,
            apple_match=None,
            already_satisfied=True,
            not_in_catalog=True,
        )
    # The payload is the bank's own build, so a bank that differs from it is
    # that build with the boot hook.
    already_satisfied = target.data[: len(payload.expected_prefix)] == payload.expected_prefix
    match = apple_match_from_restore_payload(
        payload=payload, matched=already_satisfied, matched_with_boot_hook=not already_satisfied,
    )
    return FlashPlan(
        mode="restore",
        boot=inspection.boot,
        follow_up=(
            _follow_up(inspection, writes=None, when_unknown=FollowUp.NONE) if already_satisfied
            else _follow_up(inspection, writes="stock", when_unknown=FollowUp.RESTART)
        ),
        target_bank=target,
        payload=payload,
        apple_match=match,
        already_satisfied=already_satisfied,
        apple_matches=(
            BankAppleFirmwareMatch(bank=target.name, match=match, content=bank_content(target.login.classification, match)),
        ),
    )


def build_secondary_bank_image(prefix: bytes) -> tuple[bytes, int]:
    """A whole bank as Apple lays it out: firmware, 0xFF, then the footer at bank end - 32."""
    if not MIN_FIRMWARE_BANK_IMAGE_SIZE <= len(prefix) <= FIRMWARE_BANK_FOOTER_OFFSET:
        raise FlashAnalysisError(
            "Apple firmware payload size does not fit a firmware bank.",
            detail=f"{len(prefix)} bytes; a bank holds {MIN_FIRMWARE_BANK_IMAGE_SIZE}..{FIRMWARE_BANK_FOOTER_OFFSET}.",
        )
    checksum = zlib.adler32(prefix) & 0xFFFFFFFF
    image = bytearray(b"\xff" * FIRMWARE_BANK_SIZE)
    image[: len(prefix)] = prefix
    image[FIRMWARE_BANK_FOOTER_OFFSET : FIRMWARE_BANK_FOOTER_OFFSET + 8] = struct.pack(">II", checksum, len(prefix))
    return bytes(image), checksum


def plan_refresh_secondary(
    inspection: FlashInspection,
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> FlashPlan:
    """Restore the backup bank: the newest Apple firmware for this model into the invalid secondary.

    The caller has checked that only the secondary is invalid and both reads of it fail its footer.
    """
    normalized_syap = normalize_syap(syap)
    if normalized_syap not in SECONDARY_REFRESH_SYAPS:
        raise FlashAnalysisError(
            "Refusing to restore because the secondary firmware bank is invalid "
            f"and rewriting it is not supported on syAP {normalized_syap} yet",
            detail=_bank_status(inspection),
        )
    for bank in (inspection.primary, inspection.secondary):
        if bank.size != FIRMWARE_BANK_SIZE:
            raise FlashAnalysisError(
                f"Refusing to restore the secondary bank: the {bank.name} bank read {bank.size} bytes, "
                f"expected {FIRMWARE_BANK_SIZE}",
                detail=_bank_status(inspection),
            )
    payload = build_download_payload_for_syap(
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    image, checksum = build_secondary_bank_image(payload.expected_prefix)
    primary_analysis = inspection.primary.analysis
    assert primary_analysis is not None  # a valid backup has an analysis
    return FlashPlan(
        mode="restore",
        boot=inspection.boot,
        # The primary is not written: whatever it still needs, it needs after this.
        follow_up=_follow_up(inspection, writes=None, when_unknown=FollowUp.NONE),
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
    return FlashPlan(
        mode="check_apple",
        boot=inspection.boot,
        target_bank=_selected_active_for_read_plan(inspection),
        payload=None,
        apple_match=None,
        already_satisfied=_all_apple(matches),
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
                matched=bank.data[: len(payload.expected_prefix)] == payload.expected_prefix,
            ),
        )
        for bank in candidates
    )
    all_apple = _all_apple(matches)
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


def expected_bank_after_write(active: BankAnalysis, payload: AcpFlashPayload) -> tuple[bytes, int]:
    if len(payload.expected_prefix) != active.footer.end_offset:
        raise FlashAnalysisError(
            "Flash payload expected prefix length does not match target bank footer end_offset.",
            detail=f"payload={len(payload.expected_prefix)}, target_end_offset={active.footer.end_offset}",
        )
    expected = bytearray(active.data)
    expected[: active.footer.end_offset] = payload.expected_prefix
    checksum = zlib.adler32(memoryview(expected)[: active.footer.end_offset]) & 0xFFFFFFFF
    expected[active.footer.offset : active.footer.offset + 4] = struct.pack(">I", checksum)
    return bytes(expected), checksum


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
) -> dict[str, object]:
    if plan.target_bank is None or plan.payload is None:
        raise FlashAnalysisError("Flash plan has no write payload")
    active = plan.target_bank
    if active.name != "primary":
        # Shipping units' ACPd writes only the primary (see integrations.acp).
        raise FlashAnalysisError(f"Refusing to write the {active.name} bank through ACP: ACPd writes only the primary")
    payload = plan.payload
    try:
        result = flash_firmware_bank_func(acp_host, connection.password, payload.data, timeout=timeout)
    except ACPError as exc:
        raise FlashAnalysisError(f"ACP flash command failed: {exc}") from exc

    readback = dump_remote_bank_func(connection, active.device)
    readback_sha256 = sha256_hex(readback)
    expected_prefix = payload.expected_prefix
    actual_prefix = readback[: len(expected_prefix)]
    actual_prefix_sha256 = sha256_hex(actual_prefix)
    if actual_prefix != expected_prefix:
        raise FlashAnalysisError(
            "Read-back firmware bank prefix SHA-256 mismatch after ACP write.",
            detail=f"Got {actual_prefix_sha256}, expected {payload.expected_prefix_sha256}.",
        )
    expected_bank, expected_footer_checksum = expected_bank_after_write(active, payload)
    expected_bank_sha256 = sha256_hex(expected_bank)
    if readback != expected_bank:
        raise FlashAnalysisError(
            "Read-back firmware bank SHA-256 mismatch after ACP write.",
            detail=f"Got {readback_sha256}, expected {expected_bank_sha256}.",
        )

    checksum_property = "cks1"
    try:
        acp_checksum = get_property_int_func(acp_host, connection.password, checksum_property)
    except ACPError as exc:
        raise FlashAnalysisError(f"ACP checksum property {checksum_property} read failed after write: {exc}") from exc
    readback_analysis = analyze_bank(
        name=active.name,
        device=active.device,
        data=readback,
        acp_checksum=acp_checksum,
        os_release=os_release,
        build_patch_candidate=False,
    )
    # written_bank_problem has checked the footer slot holds the image's checksum and length.
    if readback_analysis.acp_checksum_matches is not True:
        raise FlashAnalysisError(f"ACP {checksum_property} does not match read-back firmware footer after write")
    if payload.expected_login_classification is not None and readback_analysis.login.classification != payload.expected_login_classification:
        raise FlashAnalysisError(
            "Read-back firmware bank LOGIN classification is not the expected one.",
            detail=f"Got {readback_analysis.login.classification}, expected {payload.expected_login_classification}.",
        )

    return {
        "mode": plan.mode,
        "bank": active.name,
        "device": active.device,
        "command": f"0x{result.command:02x}",
        "reply_body_size": len(result.reply_body),
        "reply_body_sha256": sha256_hex(result.reply_body),
        "firmware_payload_sha256": payload.payload_sha256,
        "firmware_payload_size": len(payload.data),
        "expected_prefix_sha256": payload.expected_prefix_sha256,
        "expected_prefix_size": len(payload.expected_prefix),
        "expected_bank_sha256": expected_bank_sha256,
        "readback_sha256": readback_sha256,
        "readback_prefix_sha256": actual_prefix_sha256,
        "acp_checksum_property": checksum_property,
        "acp_checksum": f"0x{acp_checksum:08x}",
        "footer_checksum": f"0x{readback_analysis.footer.checksum:08x}",
        "expected_footer_checksum": f"0x{expected_footer_checksum:08x}",
        "login_classification": readback_analysis.login.classification,
    }


def _read_checksum_property(get_property_int_func: object, acp_host: str, password: str, name: str, when: str) -> int:
    try:
        return get_property_int_func(acp_host, password, name)  # type: ignore[operator]
    except ACPError as exc:
        raise FlashAnalysisError(f"ACP checksum property {name} read failed {when} the secondary bank write: {exc}") from exc


def write_and_validate_secondary_refresh(
    *,
    connection: SshConnection,
    acp_host: str,
    plan: FlashPlan,
    run_write_func: object,
    dump_remote_bank_func: object,
    get_property_int_func: object,
    timeout: int,
) -> dict[str, object]:
    """Write the secondary bank image, then prove it with independent reads.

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
    try:
        run_write_func(connection, SECONDARY_BANK_WRITE_COMMAND, input_bytes=refresh.image, timeout=timeout)  # type: ignore[operator]
    except SshError as exc:
        raise FlashAnalysisError(SECONDARY_BANK_WRITE_FAILED_MESSAGE, detail=str(exc)) from exc

    readback = dump_remote_bank_func(connection, SECONDARY_BANK_DEVICE)  # type: ignore[operator]
    if readback != refresh.image:
        # Some units' flash reads differently from one read to the next.
        readback = dump_remote_bank_func(connection, SECONDARY_BANK_DEVICE)  # type: ignore[operator]
    readback_sha256 = sha256_hex(readback)
    if readback != refresh.image:
        if readback_sha256 == refresh.previous_secondary_sha256:
            raise FlashAnalysisError(SECONDARY_BANK_WRITE_PROTECTED_MESSAGE)
        raise FlashAnalysisError(
            SECONDARY_BANK_UNVERIFIED_MESSAGE, detail=f"Read-back SHA-256 {readback_sha256}, expected {refresh.image_sha256}.",
        )

    cks2 = _read_checksum_property(get_property_int_func, acp_host, password, "cks2", "after")
    if cks2 != refresh.footer_checksum:
        raise FlashAnalysisError(
            SECONDARY_BANK_UNVERIFIED_MESSAGE, detail=f"ACP cks2 0x{cks2:08x}, footer 0x{refresh.footer_checksum:08x}.",
        )
    cks1_after = _read_checksum_property(get_property_int_func, acp_host, password, "cks1", "after")
    if cks1_after != cks1_before:
        raise FlashAnalysisError(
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
