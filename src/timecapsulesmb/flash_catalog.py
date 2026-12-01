"""Checking a firmware bank against the Apple firmware builds for its model.

Every build tried ends in exactly one BuildOutcome, and catalog_verdict folds
the outcomes into one CatalogVerdict:

    build outcome                       what it says about the bank
    matched, matched_with_hook          the bank is this build; the search stops
    length_mismatch, content_mismatch   compared: the bank is not this build
    key_missing                         not compared: no known key decrypts it
    download_failed                     not compared: the build could not be downloaded
                                        (or downloaded again) or saved
    unusable                            not compared: the file is not a build for this
                                        model (bad header, wrong model, damaged even
                                        after a fresh download), or Apple's catalog
                                        entry names no file

    verdict           when
    matched           a build matched
    key_unsupported   nothing matched and no build could be decrypted
    incomplete        nothing matched and some build was not compared
    no_match          every build was compared and none matched

The scope says what "every build" covers: the model's whole Apple catalog,
the one version the user named, or the one template file the user gave.

When builds went uncompared, unchecked_cause names the one reason that
decides what to tell the user, cheapest step first: a failed download may
work on a retry; a missing key or an unusable file will not.

A cached build is downloaded again, once, only when the cached file itself
fails (unusable or key_missing), since a damaged download fails the same way.
A comparison never refreshes the cache: a build that parses and passes its
own checksum is that build. A failure once the build is the one to use
(TemplateBuildError) is not about the file, so it stops the search.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Generic, TypeVar

from timecapsulesmb.apple_firmware import (
    FirmwareTemplateCandidate,
    TemplateDownloadError,
    firmware_source_field,
    refresh_cached_firmware_template_candidate,
)
from timecapsulesmb.flash import FlashAnalysisError


T = TypeVar("T")


class BuildOutcome(str, Enum):
    MATCHED = "matched"
    MATCHED_WITH_HOOK = "matched_with_hook"
    LENGTH_MISMATCH = "length_mismatch"
    CONTENT_MISMATCH = "content_mismatch"
    KEY_MISSING = "key_missing"
    DOWNLOAD_FAILED = "download_failed"
    UNUSABLE = "unusable"


MATCH_OUTCOMES = frozenset({BuildOutcome.MATCHED, BuildOutcome.MATCHED_WITH_HOOK})
MISMATCH_OUTCOMES = frozenset({BuildOutcome.LENGTH_MISMATCH, BuildOutcome.CONTENT_MISMATCH})
UNCHECKED_OUTCOMES = frozenset({BuildOutcome.KEY_MISSING, BuildOutcome.DOWNLOAD_FAILED, BuildOutcome.UNUSABLE})
# Which uncompared build decides the advice: a retry first, since it may work.
UNCHECKED_CAUSE_ORDER = (BuildOutcome.DOWNLOAD_FAILED, BuildOutcome.KEY_MISSING, BuildOutcome.UNUSABLE)


class VerdictKind(str, Enum):
    MATCHED = "matched"
    NO_MATCH = "no_match"
    INCOMPLETE = "incomplete"
    KEY_UNSUPPORTED = "key_unsupported"


class TemplateMismatchError(FlashAnalysisError):
    """The build parsed and decrypted, and the bank is not that build.

    `result` carries what the comparison learned about the build, for a caller
    that reports a mismatch rather than refusing on it.
    """

    def __init__(self, message: str, *, outcome: BuildOutcome, result: object = None) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.result = result


class TemplateKeyMissingError(FlashAnalysisError):
    """No known key decrypts the build."""


class TemplateBuildError(FlashAnalysisError):
    """The build is the one to use, but making what to write from it failed or
    is refused (its kernel is not the device's).

    That is about the build or this program, not the file, so the search stops
    instead of trying another build or downloading this one again.
    """


@dataclass(frozen=True)
class WithBootHook(Generic[T]):
    """What a comparison returns when the bank is the build with the boot hook in Apple's LOGIN script's place."""

    result: T


@dataclass(frozen=True)
class BuildCheck(Generic[T]):
    source: str
    version: str | None
    outcome: BuildOutcome
    detail: str | None = None
    result: T | None = None

    def to_jsonable(self) -> dict[str, object]:
        return {
            "source": self.source,
            "version": self.version,
            "outcome": self.outcome.value,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CatalogVerdict(Generic[T]):
    kind: VerdictKind
    scope: str
    checks: tuple[BuildCheck[T], ...]

    @property
    def match(self) -> BuildCheck[T] | None:
        return next((check for check in self.checks if check.outcome in MATCH_OUTCOMES), None)

    @property
    def compared(self) -> tuple[BuildCheck[T], ...]:
        return tuple(check for check in self.checks if check.outcome in MATCH_OUTCOMES | MISMATCH_OUTCOMES)

    @property
    def unchecked(self) -> tuple[BuildCheck[T], ...]:
        return tuple(check for check in self.checks if check.outcome in UNCHECKED_OUTCOMES)

    @property
    def unchecked_cause(self) -> BuildOutcome | None:
        """The reason for the uncompared builds that decides what to do about them."""
        outcomes = {check.outcome for check in self.unchecked}
        return next((outcome for outcome in UNCHECKED_CAUSE_ORDER if outcome in outcomes), None)

    @property
    def compared_versions(self) -> tuple[str, ...]:
        return tuple(check.version for check in self.compared if check.version)

    def failure_detail(self, limit: int = 3) -> str:
        """Each build that did not match and why, for an error's detail line (a file by its name only)."""
        failures = [
            f"{firmware_source_field(check.source)}: {check.detail}"
            for check in self.checks if check.outcome not in MATCH_OUTCOMES
        ]
        detail = "; ".join(failures[:limit])
        if len(failures) > limit:
            detail += f"; ... {len(failures) - limit} more template errors"
        return detail

    def to_jsonable(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "scope": self.scope,
            "compared_versions": list(self.compared_versions),
            "unchecked": [check.to_jsonable() for check in self.unchecked],
            "unchecked_cause": None if self.unchecked_cause is None else self.unchecked_cause.value,
        }


def catalog_verdict(checks: Iterable[BuildCheck[T]], *, scope: str) -> CatalogVerdict[T]:
    checks = tuple(checks)
    if not checks:
        # Every search tries a build: the catalog lists one for the model, or a file was given.
        raise FlashAnalysisError("No Apple firmware build was tried")
    outcomes = {check.outcome for check in checks}
    if outcomes & MATCH_OUTCOMES:
        kind = VerdictKind.MATCHED
    elif outcomes == {BuildOutcome.KEY_MISSING}:
        kind = VerdictKind.KEY_UNSUPPORTED
    elif outcomes & UNCHECKED_OUTCOMES:
        kind = VerdictKind.INCOMPLETE
    else:
        kind = VerdictKind.NO_MATCH
    return CatalogVerdict(kind=kind, scope=scope, checks=checks)


def check_builds(
    candidates: Iterable[FirmwareTemplateCandidate],
    compare: Callable[[FirmwareTemplateCandidate], T | WithBootHook[T]],
    *,
    scope: str,
) -> CatalogVerdict[T]:
    """Compare the bank with each build in turn, newest first, up to the first match.

    `compare` returns what the caller needs from a matching build (wrapped in
    WithBootHook when only the boot hook differs), raises TemplateMismatchError
    when the bank is not that build, and raises any other FlashAnalysisError
    when the build itself cannot be used.
    """
    checks: list[BuildCheck[T]] = []
    for candidate in candidates:
        check = _check_build(candidate, compare)
        checks.append(check)
        if check.outcome in MATCH_OUTCOMES:
            break
    return catalog_verdict(checks, scope=scope)


def _check_build(
    candidate: FirmwareTemplateCandidate,
    compare: Callable[[FirmwareTemplateCandidate], T | WithBootHook[T]],
) -> BuildCheck[T]:
    if candidate.error is not None:
        outcome = BuildOutcome.DOWNLOAD_FAILED if isinstance(candidate.error, TemplateDownloadError) else BuildOutcome.UNUSABLE
        return _check(candidate, outcome, detail=str(candidate.error))
    try:
        return _matched(candidate, compare(candidate))
    except TemplateMismatchError as exc:
        return _check(candidate, exc.outcome, detail=str(exc), result=exc.result)
    except TemplateBuildError:
        raise
    except FlashAnalysisError as exc:
        first_error = exc

    # The cached file itself failed; a fresh download may not.
    try:
        refreshed = refresh_cached_firmware_template_candidate(candidate)
    except TemplateDownloadError as exc:
        # Only a fresh copy could tell a damaged download from a bad build.
        return _check(candidate, BuildOutcome.DOWNLOAD_FAILED, detail=f"{first_error}; cache refresh failed: {exc}")
    if refreshed is None:
        return _file_problem(candidate, first_error, str(first_error))
    try:
        return _matched(refreshed, compare(refreshed))
    except TemplateMismatchError as exc:
        return _check(refreshed, exc.outcome, detail=str(exc), result=exc.result)
    except TemplateBuildError:
        raise
    except FlashAnalysisError as exc:
        return _file_problem(refreshed, exc, f"{first_error}; after cache refresh: {exc}")


def _matched(candidate: FirmwareTemplateCandidate, result: T | WithBootHook[T]) -> BuildCheck[T]:
    if isinstance(result, WithBootHook):
        return _check(candidate, BuildOutcome.MATCHED_WITH_HOOK, result=result.result)
    return _check(candidate, BuildOutcome.MATCHED, result=result)


def _file_problem(candidate: FirmwareTemplateCandidate, error: FlashAnalysisError, detail: str) -> BuildCheck[T]:
    outcome = BuildOutcome.KEY_MISSING if isinstance(error, TemplateKeyMissingError) else BuildOutcome.UNUSABLE
    return _check(candidate, outcome, detail=detail)


def _check(
    candidate: FirmwareTemplateCandidate,
    outcome: BuildOutcome,
    *,
    detail: str | None = None,
    result: T | None = None,
) -> BuildCheck[T]:
    return BuildCheck(source=candidate.source, version=candidate.version, outcome=outcome, detail=detail, result=result)
