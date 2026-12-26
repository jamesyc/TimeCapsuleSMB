from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Iterable, Mapping, get_args

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.disk_errors import (
    DiskFailingCause,
    DiskFailingEvidence,
    disk_failing_fields,
    disk_failing_variant,
    disk_failing_warning,
)
from timecapsulesmb.services.app import AppOperationError, jsonable


CONFIRMATION_SCHEMA_VERSION = 1
_CONFIRMATION_ONLY_KEYS = frozenset({
    "confirmation_id",
    "confirmation",
})
_SECRET_PARAM_KEYS = frozenset({"password", "credentials"})
# What the app sees about itself, sent with every request for telemetry
# (HelperRunner). It describes the Mac when the request was sent, not what is
# confirmed, and the app works it out again for the confirmed request.
APP_FACT_PARAM_KEYS = frozenset({"macos_app_just_updated", "macos_app_other_copies"})


@dataclass(frozen=True)
class ConfirmationRequest:
    operation: str
    title: str
    message: str
    action_title: str
    risk: str
    confirmation_id: str
    summary: str
    context: Mapping[str, object]
    presentation_id: str
    presentation_values: Mapping[str, object]

    def to_jsonable(self) -> dict[str, object]:
        return {
            "schema_version": CONFIRMATION_SCHEMA_VERSION,
            "operation": self.operation,
            "title": self.title,
            "message": self.message,
            "action_title": self.action_title,
            "risk": self.risk,
            "confirmation_id": self.confirmation_id,
            "summary": self.summary,
            "context": jsonable(dict(self.context)),
            "presentation_id": self.presentation_id,
            "presentation_values": jsonable(dict(self.presentation_values)),
        }


class AppConfirmationRequired(AppOperationError):
    def __init__(self, confirmation: ConfirmationRequest) -> None:
        super().__init__(confirmation.message, code=ErrorCode.CONFIRMATION_REQUIRED)
        self.confirmation = confirmation


def _safe_params(params: Mapping[str, object]) -> dict[str, object]:
    return {
        str(key): value
        for key, value in params.items()
        if str(key) not in _CONFIRMATION_ONLY_KEYS | _SECRET_PARAM_KEYS | APP_FACT_PARAM_KEYS
    }


def _confirmation_id(operation: str, params: Mapping[str, object], context: Mapping[str, object]) -> str:
    canonical = {
        "schema_version": CONFIRMATION_SCHEMA_VERSION,
        "operation": operation,
        "params": jsonable(_safe_params(params)),
        "context": jsonable(dict(context)),
    }
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_confirmation(
    *,
    operation: str,
    params: Mapping[str, object],
    title: str,
    message: str,
    action_title: str,
    risk: str,
    summary: str,
    context: Mapping[str, object],
    presentation_id: str,
    presentation_values: Mapping[str, object] | None = None,
) -> ConfirmationRequest:
    return ConfirmationRequest(
        operation=operation,
        title=title,
        message=message,
        action_title=action_title,
        risk=risk,
        confirmation_id=_confirmation_id(operation, params, context),
        summary=summary,
        context=context,
        presentation_id=presentation_id,
        presentation_values=presentation_values or {},
    )


# The preflight before an operation that may not fix a failing disk: its
# confirmation says so instead, and the app makes Cancel its default.
_DISK_FAILING_KINDS = {"deploy": ("install", "Install Anyway", "Install anyway?"),
                       "uninstall": ("uninstall", "Uninstall Anyway", "Uninstall anyway?"),
                       "fsck": ("repair", "Repair Anyway", "Repair anyway?"),
                       "wipe-disk": ("wipe", "Wipe Anyway", "Wipe anyway?")}


_VARIANT_SUFFIXES = {"wipe": "_wipe", "usb": "_usb", "plain": ""}


def disk_failing_presentation_id(operation: str, evidence: DiskFailingEvidence) -> str:
    """The app confirmation for this warning: one per cause and wording
    (disk_errors.disk_failing_variant), as the app shows a fixed translation
    for each presentation id."""
    kind = _DISK_FAILING_KINDS[operation][0]
    return f"{operation}.{evidence.cause}{_VARIANT_SUFFIXES[disk_failing_variant(evidence, kind)]}"


# Every failing-disk confirmation the helper can send. Each needs a title,
# message and action in every app language, and the app makes Cancel their
# default (PendingConfirmation.prefersCancel).
DISK_FAILING_PRESENTATION_IDS = (
    *(f"{operation}.{suffix}" for operation in ("deploy", "uninstall", "fsck")
      for suffix in ("disk_failing", "disk_failing_wipe", "disk_failing_usb", "disk_unreadable")),
    "deploy.disk_failing_smart",
    "wipe-disk.disk_failing",
    "wipe-disk.disk_unreadable",
)


def disk_failing_confirmation_fields(operation: str, evidence: DiskFailingEvidence) -> dict[str, str]:
    """build_confirmation's title, message, action_title and presentation_id
    for what says the disk may be failing (device.disk_errors.read_disk_failing_evidence_conn)."""
    kind, action_title, question = _DISK_FAILING_KINDS[operation]
    return {
        "title": ("The Disk Reports That It Is Failing" if evidence.cause == "disk_failing_smart"
                  else "The Disk May Be Failing"),
        "message": f"{disk_failing_warning(evidence, kind)} {question}",
        "action_title": action_title,
        "presentation_id": disk_failing_presentation_id(operation, evidence),
    }


def disk_failing_context(evidence: DiskFailingEvidence | None) -> dict[str, str]:
    """What the confirmation id covers about the warning: its cause, so the
    user's yes to one cause's warning does not confirm the other's. Not the
    wording: a disk MaSt named on one request and not the next would ask
    again for nothing."""
    return {_DISK_FAILING_CONTEXT_KEY: evidence.cause} if evidence else {}


_DISK_FAILING_CONTEXT_KEY = "disk_failing"


_USB_VOLUME_CONTEXT_KEY = "usb_volume"
_USB_ASKED_CONTEXT_KEY = "usb_asked"


def usb_disk_context(volume_uuid: str, *, asked: bool) -> dict[str, object]:
    """What the confirmation id covers about installing on a USB disk because
    the internal one cannot be used: which volume, so a yes to one USB disk
    does not confirm another, and whether the user was `asked` about that, so
    a yes to the plain question does not count as one. Not why the internal
    disk is not used: one that goes from missing to unreadable would ask again
    for nothing."""
    return {_USB_VOLUME_CONTEXT_KEY: volume_uuid, **({_USB_ASKED_CONTEXT_KEY: True} if asked else {})}


def _deploy_confirmation_ids(
    params: Mapping[str, object], context: Mapping[str, object], volume_uuid: str | None, *, moves: bool = False,
) -> set[str]:
    """The ids of every question Install can ask about this USB volume, or
    (None) about no USB volume, with a failing-disk warning or without.
    `context`: what the id covers besides the disk. `moves`: without those
    whose warning came with staying on this volume, which kept Samba off a
    failing internal disk."""
    usb = ({},) if volume_uuid is None else tuple(usb_disk_context(volume_uuid, asked=asked) for asked in (False, True))
    warnings = ({}, *({_DISK_FAILING_CONTEXT_KEY: cause} for cause in get_args(DiskFailingCause)))
    return {
        _confirmation_id("deploy", params, {**context, **disk, **warning}) for disk in usb for warning in warnings
        if not (moves and warning and disk and _USB_ASKED_CONTEXT_KEY not in disk)
    }


def deploy_yes_names_usb_volume(
    params: Mapping[str, object], context: Mapping[str, object], volume_uuid: str,
) -> bool:
    """Whether the yes sent with this Install answers a question asked when it
    was going to use this USB volume because the internal disk was out."""
    supplied = supplied_confirmation_id(params)
    return bool(supplied) and supplied in _deploy_confirmation_ids(params, context, volume_uuid)


def disk_failing_telemetry_fields(operation: str, evidence: DiskFailingEvidence) -> dict[str, object]:
    """disk_errors.disk_failing_fields for an app operation's warning."""
    return disk_failing_fields(evidence, _DISK_FAILING_KINDS[operation][0])


def supplied_confirmation_id(params: Mapping[str, object]) -> str:
    direct = params.get("confirmation_id")
    if isinstance(direct, str):
        return direct.strip()
    nested = params.get("confirmation")
    if isinstance(nested, Mapping):
        nested_id = nested.get("id") or nested.get("confirmation_id")
        if isinstance(nested_id, str):
            return nested_id.strip()
    return ""


def require_confirmation(
    params: Mapping[str, object],
    confirmation: ConfirmationRequest,
) -> None:
    if supplied_confirmation_id(params) == confirmation.confirmation_id:
        return
    raise AppConfirmationRequired(confirmation)


def require_ssh_confirmation(params: Mapping[str, object], confirmation: ConfirmationRequest) -> None:
    """require_confirmation, where a yes to SSH that answers nobody covers SSH
    that refuses by now. The other way round, or for another device, the
    question is a new one."""
    warned = {**confirmation.context, "ssh_silent": True}
    if supplied_confirmation_id(params) == _confirmation_id(confirmation.operation, params, warned):
        return
    require_confirmation(params, confirmation)


def require_disk_failing_confirmation(
    params: Mapping[str, object],
    confirmation: ConfirmationRequest,
) -> None:
    """require_confirmation for an operation the failing-disk warning applies
    to (disk_failing_context in its context). When this request found no
    evidence, a yes to the same operation and parameters with the warning,
    of either cause, confirms it too: the user agreed to a stronger warning.
    The evidence can be gone on the confirmed request (a kernel log that
    could not be read, or MaSt answering only then and the volume filter
    leaving no line), and asking again would show the plain question, whose
    default is to go on, without the disk in it. A yes to the plain question
    still does not confirm a warning, nor a yes to one cause's warning the
    other's, while the request has evidence of its own."""
    supplied = supplied_confirmation_id(params)
    if supplied and _DISK_FAILING_CONTEXT_KEY not in confirmation.context:
        warned = {
            _confirmation_id(confirmation.operation, params, {**confirmation.context, _DISK_FAILING_CONTEXT_KEY: cause})
            for cause in get_args(DiskFailingCause)
        }
        if supplied in warned:
            return
    require_confirmation(params, confirmation)


def require_deploy_confirmation(
    params: Mapping[str, object],
    confirmation: ConfirmationRequest,
    *,
    usb_volume_uuids: Iterable[str],
) -> None:
    """require_disk_failing_confirmation for Install, whose plain question an
    earlier yes covers. An install on the internal disk, once that works
    again, is covered by any yes: to no USB disk, or to one that is still
    attached (`usb_volume_uuids`). Not by one to staying on USB beside a
    failing internal disk: the kernel log that showed the errors is empty
    after a restart, which makes the disk no better. One that stays on the USB
    disk it is on is covered by a yes to no USB disk or to that one, not to
    another. A yes to the plain question never covers the USB question, nor
    any yes a failing-disk warning it did not have."""
    supplied = supplied_confirmation_id(params)
    if supplied and not {_USB_ASKED_CONTEXT_KEY, _DISK_FAILING_CONTEXT_KEY} & confirmation.context.keys():
        context = dict(confirmation.context)
        stays_on = context.pop(_USB_VOLUME_CONTEXT_KEY, None)
        named = usb_volume_uuids if stays_on is None else (str(stays_on),)
        if any(supplied in _deploy_confirmation_ids(params, context, volume_uuid, moves=stays_on is None)
               for volume_uuid in (None, *named)):
            return
    require_disk_failing_confirmation(params, confirmation)
