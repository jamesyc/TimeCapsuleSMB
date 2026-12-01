"""What a firmware bank holds, as Check Apple Firmware, patch and restore see it.

A valid bank's content is one of:

    content                when
    apple                  byte-identical to an Apple build for the model
    apple_with_boot_hook   an Apple build with the boot hook in place of
                           Apple's LOGIN script, exactly as patching made it
    boot_hook_not_in_catalog  the boot hook, and no build in Apple's catalog is
                           the bank with the hook removed: it was patched from
                           a firmware file outside the catalog
    unchecked              nothing matched, and some build in scope could not
                           be compared (download, key or an unusable file)
    no_match               every build in the search's scope was compared and
                           none matched: the one build or file the user named,
                           or the whole catalog for a bank with Apple's script
    unrecognized           the whole catalog was compared, nothing matched, and
                           the boot script is neither Apple's nor the boot hook

The content comes from the bank's LOGIN classification and the catalog
verdict (flash_catalog); a match always wins, whatever the script. The
others are decided in the order above, so a claim about the catalog is only
made once all of it was compared.

A Check Apple Firmware result as a whole has one CheckOutcome, which picks
the app's title:

    outcome     when
    mismatch    a bank is unrecognized, or does not match the build or file named
    incomplete  otherwise, some bank is unchecked
    complete    otherwise: every bank is Apple firmware, with or without the boot
                hook, or firmware Apple's catalog no longer lists
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.flash_boot import KNOWN_LOGINS
from timecapsulesmb.flash_catalog import UNCHECKED_CAUSE_ORDER, BuildOutcome, VerdictKind
from timecapsulesmb.flash_payloads import AppleFirmwareMatch


class BankContent(str, Enum):
    APPLE = "apple"
    APPLE_WITH_BOOT_HOOK = "apple_with_boot_hook"
    BOOT_HOOK_NOT_IN_CATALOG = "boot_hook_not_in_catalog"
    NO_MATCH = "no_match"
    UNCHECKED = "unchecked"
    UNRECOGNIZED = "unrecognized"


class CheckOutcome(str, Enum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    MISMATCH = "mismatch"


@dataclass(frozen=True)
class AppleCheckResult:
    """What a Check Apple Firmware result leads with: its sentence and its outcome."""

    summary: Summary
    outcome: CheckOutcome


APPLE_CONTENTS = frozenset({BankContent.APPLE, BankContent.APPLE_WITH_BOOT_HOOK})


def bank_content(login_classification: str | None, match: AppleFirmwareMatch) -> BankContent:
    if match.matched:
        return BankContent.APPLE
    if match.matched_with_boot_hook:
        return BankContent.APPLE_WITH_BOOT_HOOK
    verdict = match.verdict
    # A search that compared no build at all raises instead (find_apple_firmware_match),
    # so a key that decrypts nothing never reaches here.
    if verdict is not None and verdict.kind is VerdictKind.INCOMPLETE:
        return BankContent.UNCHECKED
    if verdict is not None and verdict.scope != "catalog":
        # One named build says nothing about the rest of the catalog.
        return BankContent.NO_MATCH
    if login_classification not in KNOWN_LOGINS:
        return BankContent.UNRECOGNIZED
    if login_classification == "already_patched":
        return BankContent.BOOT_HOOK_NOT_IN_CATALOG
    return BankContent.NO_MATCH


def _results(plan: Mapping[str, object]) -> list[Mapping[str, object]]:
    """Each bank's result. Check Apple Firmware and restore give every one its content."""
    return [result for result in plan.get("apple_matches") or [] if isinstance(result, Mapping)]


def _content(result: Mapping[str, object]) -> BankContent:
    return BankContent(result.get("content"))


def _verdict(result: Mapping[str, object]) -> Mapping[str, object]:
    match = result.get("match")
    verdict = match.get("verdict") if isinstance(match, Mapping) else None
    return verdict if isinstance(verdict, Mapping) else {}


def _version(match: object) -> str | None:
    version = match.get("template_version") if isinstance(match, Mapping) else None
    return version if isinstance(version, str) and version.strip() else None


def _unchecked_cause(results: list[Mapping[str, object]]) -> BuildOutcome:
    """The reason the unchecked banks' builds went uncompared that decides the advice (flash_catalog)."""
    causes = {str(_verdict(result).get("unchecked_cause")) for result in results}
    return next((cause for cause in UNCHECKED_CAUSE_ORDER if cause.value in causes), BuildOutcome.DOWNLOAD_FAILED)


def apple_check_result(plan: Mapping[str, object]) -> AppleCheckResult:
    """The sentence a Check Apple Firmware result leads with, and its outcome.

    Each variant is a whole sentence so translations never splice fragments.
    The first case that applies wins: what needs attention before what is fine.
    """
    results = _results(plan)
    contents = [_content(result) for result in results]
    # A version only when every bank holds that one; each bank's own is on its line.
    versions = {_version(result.get("match")) for result in results}
    version = versions.pop() if len(versions) == 1 else None
    with_version = (version,) if version else ()
    suffix = f" {version}" if version else ""
    variant = "_version" if version else ""

    if contents and all(content is BankContent.APPLE for content in contents):
        if len(contents) > 1:
            return _complete(f"flash.apple_all_match{variant}", f"Both firmware banks match Apple stock firmware{suffix}.", with_version)
        # The other bank's firmware could not be read.
        return _complete(f"flash.apple_stock_match{variant}", f"The firmware bank checked matches Apple stock firmware{suffix}.", with_version)
    if BankContent.UNRECOGNIZED in contents:
        return AppleCheckResult(Summary(
            "flash.apple_check_unrecognized",
            "A firmware bank matches no Apple firmware for this model, and its boot script is not recognized.",
        ), CheckOutcome.MISMATCH)
    no_match = [result for result, content in zip(results, contents) if content is BankContent.NO_MATCH]
    if any(_verdict(result).get("scope") not in (None, "catalog") for result in no_match):
        return AppleCheckResult(
            Summary("flash.apple_check_no_match_selected", "A firmware bank does not match the Apple firmware you selected."),
            CheckOutcome.MISMATCH,
        )
    if not contents or BankContent.UNCHECKED in contents:
        unchecked = [result for result, content in zip(results, contents) if content is BankContent.UNCHECKED]
        return AppleCheckResult(_INCOMPLETE_SUMMARIES[_unchecked_cause(unchecked)], CheckOutcome.INCOMPLETE)
    if BankContent.BOOT_HOOK_NOT_IN_CATALOG in contents:
        return _complete(
            "flash.apple_check_boot_hook_unpublished",
            "The primary bank has the boot hook, but the firmware it was patched from is not in Apple's catalog, so "
            "restore needs that firmware file. Without it, install Apple's firmware again with AirPort Utility: "
            "select the device, hold Option and click its version number, then choose the newest version.",
        )
    if no_match:
        if any(result.get("bank") == "primary" for result in no_match):
            return _complete(
                "flash.apple_check_primary_unpublished",
                "The primary bank matches none of the firmware Apple publishes for this model. It passes its checksum, "
                "so it is not damaged. Patching replaces it with Apple's newest firmware.",
            )
        return _complete(
            "flash.apple_check_secondary_unpublished",
            "The secondary (backup) bank matches none of the firmware Apple publishes for this model. It passes its "
            "checksum, so it is not damaged: it may hold firmware Apple no longer lists, such as the firmware the "
            "device shipped with. It can stay as it is.",
        )
    return _complete(
        "flash.apple_check_boot_hook",
        "Every firmware bank checked is Apple firmware. The one with the boot hook differs from Apple's only in its boot script.",
    )


def _complete(key: str, text: str, args: tuple[object, ...] = ()) -> AppleCheckResult:
    return AppleCheckResult(Summary(key, text, args), CheckOutcome.COMPLETE)


_INCOMPLETE_SUMMARIES = {
    BuildOutcome.DOWNLOAD_FAILED: Summary(
        "flash.apple_check_incomplete",
        "Some of Apple's firmware for this model could not be downloaded, so this check is incomplete. Try again later.",
    ),
    BuildOutcome.KEY_MISSING: Summary(
        "flash.apple_check_incomplete_key",
        "Some of Apple's firmware for this model could not be decrypted with any known key, so this check is "
        "incomplete. Report it so the key can be added.",
    ),
    BuildOutcome.UNUSABLE: Summary(
        "flash.apple_check_incomplete_unusable",
        "A firmware file to compare with could not be used, so this check is incomplete.",
    ),
}


def apple_check_bank_line(result: Mapping[str, object], *, syap: object) -> str:
    """One bank's result in the CLI's words (English only, so it can carry counts)."""
    bank = str(result.get("bank") or "bank")
    match = result.get("match")
    version = _version(match)
    content = _content(result)
    verdict = _verdict(result)
    compared = [str(item) for item in verdict.get("compared_versions") or [] if item]
    source = match.get("template_source") if isinstance(match, Mapping) else None
    build = f"Apple firmware {version}" if version else f"the Apple firmware in {source or 'the file given'}"
    if content is BankContent.APPLE:
        return f"{bank}: {build}"
    if content is BankContent.APPLE_WITH_BOOT_HOOK:
        return f"{bank}: {build}, with the boot hook"
    if content is BankContent.UNCHECKED:
        reasons = {"download_failed": "could not be downloaded", "key_missing": "could not be decrypted",
                   "unusable": "could not be used"}
        unchecked = verdict.get("unchecked")
        causes = [
            f"{item.get('version') or item.get('source')} {reasons.get(str(item.get('outcome')), 'could not be checked')}"
            for item in unchecked if isinstance(item, Mapping)
        ] if isinstance(unchecked, list) else []
        return f"{bank}: not checked; " + ("; ".join(causes) or "Apple's firmware could not be checked")
    if content is BankContent.BOOT_HOOK_NOT_IN_CATALOG:
        return f"{bank}: has the boot hook, but the firmware it was patched from is not in Apple's catalog"
    if content is BankContent.UNRECOGNIZED:
        return f"{bank}: matches no Apple firmware, and its boot script is not recognized"
    scope = verdict.get("scope")
    if scope == "version":
        return f"{bank}: does not match Apple firmware {compared[0] if compared else version}"
    if scope == "file":
        return f"{bank}: does not match the Apple firmware in {source or 'the file given'}"
    if len(compared) > 1:
        span = f"{compared[-1]} to {compared[0]}"
        return f"{bank}: matches none of the {len(compared)} firmware versions Apple publishes for syAP {syap} ({span})"
    return f"{bank}: does not match the firmware Apple publishes for syAP {syap} ({compared[0] if compared else version})"
