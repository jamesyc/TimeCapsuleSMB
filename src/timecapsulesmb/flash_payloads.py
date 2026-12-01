from __future__ import annotations

from collections.abc import Callable
from itertools import islice
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeVar

from timecapsulesmb.apple_firmware import (
    FirmwareTemplateCandidate,
    UNSUPPORTED_FIRMWARE_KEY_MESSAGE,
    firmware_template_scope,
    normalize_syap,
    resolve_firmware_template_candidates,
)
from timecapsulesmb.basebinary import (
    BasebinaryError,
    BasebinaryKeyError,
    NestedBasebinary,
    compose_nested_basebinary,
    parse_nested_basebinary,
)
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.flash import (
    BankAnalysis,
    FlashAnalysisError,
    bank_is_build_with_boot_hook,
    classify_firmware_prefix_login,
    sha256_hex,
)
from timecapsulesmb.flash_catalog import (
    BuildCheck,
    BuildOutcome,
    CatalogVerdict,
    TemplateBuildError,
    TemplateKeyMissingError,
    TemplateMismatchError,
    VerdictKind,
    WithBootHook,
    check_builds,
)


T = TypeVar("T")


@dataclass(frozen=True)
class AcpFlashPayload:
    data: bytes
    expected_prefix: bytes
    expected_login_classification: str | None
    template_source: str
    template_path: Path | None
    template_product_id: str | None
    template_version: str | None
    template_sha256: str
    payload_sha256: str
    key_id: str | None
    inner_model: int
    inner_version: int
    inner_payload_size: int

    @property
    def expected_prefix_sha256(self) -> str:
        return sha256_hex(self.expected_prefix)

    def to_jsonable(self) -> dict[str, object]:
        return {
            "template_source": self.template_source,
            "template_path": None if self.template_path is None else str(self.template_path),
            "template_product_id": self.template_product_id,
            "template_version": self.template_version,
            "template_sha256": self.template_sha256,
            "payload_sha256": self.payload_sha256,
            "payload_size": len(self.data),
            "expected_prefix_sha256": self.expected_prefix_sha256,
            "expected_prefix_size": len(self.expected_prefix),
            "expected_login_classification": self.expected_login_classification,
            "key_id": self.key_id,
            "inner_model": self.inner_model,
            "inner_version": f"0x{self.inner_version:08x}",
            "inner_payload_size": self.inner_payload_size,
        }


@dataclass(frozen=True)
class AppleFirmwareMatch:
    matched: bool
    template_source: str
    template_path: Path | None
    template_product_id: str | None
    template_version: str | None
    template_sha256: str
    inner_sha256: str
    inner_size: int
    key_id: str | None
    inner_model: int
    inner_version: int
    # The bank is this build with the boot hook in place of Apple's LOGIN
    # script (`matched` stays False: the bytes differ from Apple's).
    matched_with_boot_hook: bool = False
    # How the search ended: the builds compared and those it could not check.
    verdict: CatalogVerdict[AppleFirmwareMatch] | None = None

    def to_jsonable(self) -> dict[str, object]:
        return {
            "matched": self.matched,
            "template_source": self.template_source,
            "template_path": None if self.template_path is None else str(self.template_path),
            "template_product_id": self.template_product_id,
            "template_version": self.template_version,
            "template_sha256": self.template_sha256,
            "inner_sha256": self.inner_sha256,
            "inner_size": self.inner_size,
            "key_id": self.key_id,
            "inner_model": self.inner_model,
            "inner_version": f"0x{self.inner_version:08x}",
            "matched_with_boot_hook": self.matched_with_boot_hook,
            "verdict": None if self.verdict is None else self.verdict.to_jsonable(),
        }


def parse_firmware_template_for_syap(*, candidate: FirmwareTemplateCandidate, syap: str | int | None) -> NestedBasebinary:
    syap_model = int(normalize_syap(syap), 10)
    try:
        template = parse_nested_basebinary(candidate.data)
    except BasebinaryKeyError as exc:
        raise TemplateKeyMissingError(str(exc)) from exc
    except BasebinaryError as exc:
        raise FlashAnalysisError(str(exc)) from exc
    if template.inner.header.model != syap_model:
        raise FlashAnalysisError(
            f"firmware template model {template.inner.header.model} does not match device syAP {syap_model}"
        )
    return template


def _payload_from_template(
    *,
    candidate: FirmwareTemplateCandidate,
    template: NestedBasebinary,
    data: bytes,
    expected_prefix: bytes,
    expected_login_classification: str | None,
) -> AcpFlashPayload:
    return AcpFlashPayload(
        data=data,
        expected_prefix=expected_prefix,
        expected_login_classification=expected_login_classification,
        template_source=candidate.source,
        template_path=candidate.path,
        template_product_id=candidate.product_id,
        template_version=candidate.version,
        template_sha256=sha256_hex(candidate.data),
        payload_sha256=sha256_hex(data),
        key_id=template.inner.key_id,
        inner_model=template.inner.header.model,
        inner_version=template.inner.header.version,
        inner_payload_size=len(template.inner.payload),
    )


def build_patch_payload_from_template(
    *,
    bank: BankAnalysis,
    syap: str | int | None,
    candidate: FirmwareTemplateCandidate,
    target_label: str = "target bank",
) -> AcpFlashPayload:
    assert bank.patch is not None
    template = parse_firmware_template_for_syap(candidate=candidate, syap=syap)
    live_prefix = bank.data[: bank.footer.end_offset]
    if len(template.inner.payload) != len(live_prefix):
        raise TemplateMismatchError(
            f"firmware template payload length does not match {target_label} prefix: "
            f"template={len(template.inner.payload)}, target_prefix={len(live_prefix)}",
            outcome=BuildOutcome.LENGTH_MISMATCH,
        )
    if template.inner.payload != live_prefix:
        raise TemplateMismatchError(
            f"firmware template decrypted payload does not match the live {target_label}",
            outcome=BuildOutcome.CONTENT_MISMATCH,
        )

    patched_prefix = bank.patch.target_bank[: bank.footer.end_offset]
    payload = compose_nested_basebinary(template, patched_prefix)
    try:
        reparsed = parse_nested_basebinary(payload)
    except BasebinaryError as exc:
        raise TemplateBuildError(f"composed basebinary payload did not reparse: {exc}") from exc
    if reparsed.inner.payload != patched_prefix:
        raise TemplateBuildError("composed basebinary payload did not decrypt back to the patched bank prefix")
    if reparsed.inner.header != template.inner.header or reparsed.outer.header != template.outer.header:
        raise TemplateBuildError("composed basebinary payload changed template headers unexpectedly")

    return _payload_from_template(
        candidate=candidate,
        template=template,
        data=payload,
        expected_prefix=patched_prefix,
        expected_login_classification="already_patched",
    )


def build_restore_payload_from_template(
    *,
    bank: BankAnalysis,
    syap: str | int | None,
    candidate: FirmwareTemplateCandidate,
) -> AcpFlashPayload:
    template = parse_firmware_template_for_syap(candidate=candidate, syap=syap)
    if len(template.inner.payload) != bank.footer.end_offset:
        raise TemplateMismatchError(
            "Apple firmware payload length does not match target bank footer end_offset: "
            f"template={len(template.inner.payload)}, target_end_offset={bank.footer.end_offset}",
            outcome=BuildOutcome.LENGTH_MISMATCH,
        )
    # Restore puts back the build the bank is: the bank is that build, or that
    # build with the boot hook. Any other build would change the firmware.
    prefix = bank.data[: bank.footer.end_offset]
    if prefix == template.inner.payload:
        if bank.login.classification != "already_patched":
            # The bank already is the build, so restore writes nothing, even
            # when Apple's boot script in it is not the one this program knows.
            return _payload_from_template(
                candidate=candidate,
                template=template,
                data=candidate.data,
                expected_prefix=template.inner.payload,
                expected_login_classification=None,
            )
        # A build file that holds the boot hook is not Apple's: _stock_payload refuses it.
    elif not bank_is_build_with_boot_hook(bank, template.inner.payload):
        raise TemplateMismatchError(
            "Apple firmware payload is not the build in the target bank, with or without the boot hook",
            outcome=BuildOutcome.CONTENT_MISMATCH,
        )
    return _stock_payload(candidate, template)


def build_download_payload_from_template(
    *,
    syap: str | int | None,
    candidate: FirmwareTemplateCandidate,
) -> AcpFlashPayload:
    return _stock_payload(candidate, parse_firmware_template_for_syap(candidate=candidate, syap=syap))


def _stock_payload(candidate: FirmwareTemplateCandidate, template: NestedBasebinary) -> AcpFlashPayload:
    """Apple's build as Apple ships it, to write as it is.

    The file parsed and decrypted, so a boot script other than Apple's is one
    this program does not recognize, not a damaged file: TemplateBuildError
    stops the search instead of downloading the build again.
    """
    login = classify_firmware_prefix_login(template.inner.payload)
    if login.classification != "stock":
        raise FlashAnalysisError(
            f"Apple firmware template LOGIN classification is {login.classification}; expected stock"
        )
    return _payload_from_template(
        candidate=candidate,
        template=template,
        data=candidate.data,
        expected_prefix=template.inner.payload,
        expected_login_classification="stock",
    )


def _apple_match(bank: BankAnalysis, candidate: FirmwareTemplateCandidate, template: NestedBasebinary) -> AppleFirmwareMatch:
    matched = len(template.inner.payload) == bank.footer.end_offset and bank.data[: bank.footer.end_offset] == template.inner.payload
    return AppleFirmwareMatch(
        matched=matched,
        template_source=candidate.source,
        template_path=candidate.path,
        template_product_id=candidate.product_id,
        template_version=candidate.version,
        template_sha256=sha256_hex(candidate.data),
        inner_sha256=sha256_hex(template.inner.payload),
        inner_size=len(template.inner.payload),
        key_id=template.inner.key_id,
        inner_model=template.inner.header.model,
        inner_version=template.inner.header.version,
    )


def search_firmware_templates(
    compare: Callable[[FirmwareTemplateCandidate], T],
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> CatalogVerdict[T]:
    """Run `compare` over the Apple builds for this model (flash_catalog has the machine)."""
    candidates = resolve_firmware_template_candidates(
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    scope = firmware_template_scope(firmware_template=firmware_template, firmware_version=firmware_version)
    return check_builds(candidates, compare, scope=scope)


class FirmwareNotPublishedError(FlashAnalysisError):
    """Every build in Apple's catalog was compared and the bank is none of them."""

    code = ErrorCode.FLASH_FIRMWARE_NOT_PUBLISHED


class FirmwareUncheckedError(FlashAnalysisError):
    """Nothing matched, and a build could not be downloaded: trying again may help."""

    code = ErrorCode.FLASH_FIRMWARE_UNCHECKED


class FirmwareKeyMissingError(FlashAnalysisError):
    """Nothing matched, and no known key decrypts a build, even freshly downloaded."""

    code = ErrorCode.FLASH_FIRMWARE_KEY_MISSING


class FirmwareUnusableError(FlashAnalysisError):
    """Nothing matched, and a build or the file given is not usable firmware for this model."""

    code = ErrorCode.FLASH_FIRMWARE_UNUSABLE


class FirmwareNotSelectedError(FlashAnalysisError):
    """The one build or file the user named was compared, and the bank is not it."""

    code = ErrorCode.FLASH_FIRMWARE_NOT_SELECTED


def verdict_error(
    verdict: CatalogVerdict[object], *, syap: str | int | None, target_label: str | None,
) -> FlashAnalysisError:
    """The refusal for a search that found no build to use (flash_catalog has the verdicts).

    One error, with its own code, per reason, so the guidance says whether
    trying again can help. `target_label` names the bank compared, or is None
    when the search only picked a build to download.

        verdict, unchecked_cause            error
        uncompared: download_failed         FirmwareUncheckedError: try again
        uncompared: key_missing             FirmwareKeyMissingError: report the key
        uncompared: unusable                FirmwareUnusableError: names the file
        no_match over the whole catalog     FirmwareNotPublishedError
        no_match for a named build or file  FirmwareNotSelectedError
    """
    normalized_syap = normalize_syap(syap)
    detail = f"syAP {normalized_syap}: {verdict.failure_detail()}"
    cause = verdict.unchecked_cause
    if cause is not None:
        check = next(item for item in verdict.unchecked if item.outcome is cause)
        what = _build_name(check, verdict.scope)
        if target_label is None:
            what = f"{what} for syAP {normalized_syap}"
        after = "" if target_label is None else f", so the {target_label} could not be compared with it"
        if cause is BuildOutcome.DOWNLOAD_FAILED:
            return FirmwareUncheckedError(f"{what} could not be downloaded{after}", detail=detail)
        if cause is BuildOutcome.KEY_MISSING:
            if verdict.kind is VerdictKind.KEY_UNSUPPORTED:
                return FirmwareKeyMissingError(UNSUPPORTED_FIRMWARE_KEY_MESSAGE, detail=detail)
            return FirmwareKeyMissingError(f"No known key decrypts {_lowered(what)}{after}", detail=detail)
        return FirmwareUnusableError(f"{what} could not be used{after}", detail=detail)
    label = target_label or "bank"
    if verdict.scope == "catalog":
        return FirmwareNotPublishedError(f"The {label} matches none of the firmware Apple publishes for this model", detail=detail)
    named = "the firmware file given" if verdict.scope == "file" else f"Apple firmware {verdict.checks[0].version}"
    return FirmwareNotSelectedError(f"The {label} does not match {named}", detail=detail)


def _build_name(check: BuildCheck[object], scope: str) -> str:
    if scope == "file":
        return "The firmware file given"
    return f"Apple firmware {check.version}" if check.version else f"The Apple firmware at {check.source}"


def _lowered(what: str) -> str:
    return what[0].lower() + what[1:] if what.startswith("The ") else what


def _require_match(verdict: CatalogVerdict[T], *, syap: str | int | None, target_label: str) -> T:
    match = verdict.match
    if match is None:
        raise verdict_error(verdict, syap=syap, target_label=target_label)
    assert match.result is not None  # a matching build carries what compare returned
    return match.result


def find_apple_firmware_match(
    bank: BankAnalysis,
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> AppleFirmwareMatch:
    """The build this bank is (or is with the boot hook), or else the first build compared,
    with how the search ended."""

    def compare(candidate: FirmwareTemplateCandidate) -> AppleFirmwareMatch | WithBootHook[AppleFirmwareMatch]:
        template = parse_firmware_template_for_syap(candidate=candidate, syap=syap)
        match = _apple_match(bank, candidate, template)
        if match.matched:
            return match
        if bank_is_build_with_boot_hook(bank, template.inner.payload):
            return WithBootHook(replace(match, matched_with_boot_hook=True))
        outcome = BuildOutcome.LENGTH_MISMATCH if match.inner_size != bank.footer.end_offset else BuildOutcome.CONTENT_MISMATCH
        raise TemplateMismatchError("bank does not match this Apple firmware", outcome=outcome, result=match)

    verdict = search_firmware_templates(
        compare,
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    reported = verdict.match or next(iter(verdict.compared), None)
    if reported is None or reported.result is None:
        # Not one build was compared, so there is no build to report the bank against.
        raise verdict_error(verdict, syap=syap, target_label="bank")
    return replace(reported.result, verdict=verdict)


def build_patch_payload_for_bank(
    bank: BankAnalysis,
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> AcpFlashPayload:
    verdict = search_firmware_templates(
        lambda candidate: build_patch_payload_from_template(
            bank=bank,
            syap=syap,
            candidate=candidate,
            target_label="target bank",
        ),
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    return _require_match(verdict, syap=syap, target_label="primary firmware bank")


def build_restore_payload_for_bank(
    bank: BankAnalysis,
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> AcpFlashPayload:
    verdict = search_firmware_templates(
        lambda candidate: build_restore_payload_from_template(bank=bank, syap=syap, candidate=candidate),
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    return _require_match(verdict, syap=syap, target_label="primary firmware bank")


def build_download_payload_for_syap(
    *,
    syap: str | int | None,
    firmware_template: Path | None,
    firmware_version: str | None = None,
    cache_dir: Path | None = None,
) -> AcpFlashPayload:
    """The build to write when no bank is compared: the newest for the model, or the one named.

    Only that build: falling back to an older one when it cannot be had would
    write firmware the user did not ask for.
    """
    candidates = resolve_firmware_template_candidates(
        syap=syap,
        firmware_template=firmware_template,
        firmware_version=firmware_version,
        cache_dir=cache_dir,
    )
    scope = firmware_template_scope(firmware_template=firmware_template, firmware_version=firmware_version)
    verdict = check_builds(
        islice(candidates, 1),
        lambda candidate: build_download_payload_from_template(syap=syap, candidate=candidate),
        scope=scope,
    )
    match = verdict.match
    if match is not None and match.result is not None:
        return match.result
    raise verdict_error(verdict, syap=syap, target_label=None)
