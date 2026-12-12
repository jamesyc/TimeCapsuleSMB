from __future__ import annotations

import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal

from timecapsulesmb.core.error_codes import CodedError, ErrorCode
from timecapsulesmb.core.net import normalize_endpoint_host, resolve_host_ips
from timecapsulesmb.device.probe import apple_name_key
from timecapsulesmb.discovery.bonjour import (
    AIRPORT_SERVICE,
    DEFAULT_BROWSE_TIMEOUT_SEC,
    BonjourDiscoveryError,
    BonjourDiscoverySnapshot,
    BonjourPermissionDenied,
    BonjourQuery,
    BonjourQueryDiagnostics,
    BonjourResolvedService,
    discovered_record_has_only_link_local_ips,
    discovered_record_root_host,
    discovery_record_to_jsonable,
)
from timecapsulesmb.discovery.devices import DiscoveredDeviceCandidate, device_candidates_from_records
from timecapsulesmb.integrations.acp import ACP_PORT
from timecapsulesmb.services import configure as configure_service
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.transport.local import tcp_connect_error


ConfigureTargetSource = Literal["explicit_host", "device_name", "selected_record", "existing_config"]

Browse = Callable[..., tuple[BonjourDiscoverySnapshot, BonjourQueryDiagnostics]]

# A hostname or IP address the user typed: its parts other than one plain
# word (a domain, a port, an IPv6 address or its zone, a user).
_ADDRESS_MARKS = frozenset(".:[]@%")
# The apostrophes an iPhone or a word processor types, for the one a Mac
# keyboard types.
_APOSTROPHES = str.maketrans("\u2018\u2019\u02bc", "'''")


class ConfigureTargetError(CodedError, ValueError):
    """What was typed or selected leads to no device configure can reach."""


class DeviceNameNotFoundError(ConfigureTargetError):
    """No single AirPort on this computer's networks has the typed name."""

    code = ErrorCode.DEVICE_NAME_NOT_FOUND


class DeviceNameSearchFailedError(ConfigureTargetError):
    """The search for the typed name did not finish: Bonjour reported an
    error, or the named AirPort gave no address in time."""

    code = ErrorCode.DEVICE_NAME_SEARCH_FAILED


class DeviceNameSearchDeniedError(ConfigureTargetError):
    """macOS denied the search Local Network access."""

    code = ErrorCode.LOCAL_NETWORK_PERMISSION_DENIED


class DeviceLinkLocalOnlyError(ConfigureTargetError):
    """The device advertised only link-local addresses, and none answered."""

    code = ErrorCode.DEVICE_LINK_LOCAL_ONLY


@dataclass(frozen=True)
class ConfigureTargetResolution:
    host: str
    source: ConfigureTargetSource
    # The record the host came from. A host typed over a selected record may be
    # another device, so it gets none.
    selected_record: BonjourResolvedService | None = None


def selected_record_properties(selected: Mapping[str, object] | None) -> dict[str, str]:
    if selected is None:
        return {}
    properties = selected.get("properties")
    if not isinstance(properties, Mapping):
        return {}
    return {str(key): str(value) for key, value in properties.items()}


def bonjour_record_from_selected_record(selected: Mapping[str, object] | None) -> BonjourResolvedService | None:
    if selected is None:
        return None
    return BonjourResolvedService(
        name=str(selected.get("name") or ""),
        hostname=str(selected.get("hostname") or ""),
        service_type=str(selected.get("service_type") or ""),
        port=int(selected.get("port") or 0),
        ipv4=tuple(str(ip) for ip in selected.get("ipv4", ()) if ip),
        ipv6=tuple(str(ip) for ip in selected.get("ipv6", ()) if ip),
        properties=selected_record_properties(selected),
        fullname=str(selected.get("fullname") or ""),
        interface_index=selected.get("interface_index") if type(selected.get("interface_index")) is int else None,
    )


def reachable_record_host(record: BonjourResolvedService) -> str | None:
    """The first of the record's ACP addresses that answers on the ACP port."""
    for address in record.acp_addresses():
        if tcp_connect_error(address, ACP_PORT) is None:
            return f"root@{normalize_endpoint_host(address)}"
    return None


def could_be_device_name(target: str) -> bool:
    """Whether typed text has a space in it or is one plain word: text that
    names a device unless it is a hostname this computer resolves."""
    name = target.removeprefix("root@")
    return any(ch.isspace() for ch in name) or (bool(name) and _ADDRESS_MARKS.isdisjoint(name))


def typed_device_name(target: str) -> str | None:
    """The device name in text typed as an address, or None for an address.

    A hostname or IP address never has a space in it, but the name AirPort
    Utility shows for a device usually does. A name of one word is taken as
    one when it is no address and this computer cannot resolve it as a
    hostname. A "root@" before it names the device's only SSH user.
    """
    name = target.removeprefix("root@")
    if not could_be_device_name(name):
        return None
    if any(ch.isspace() for ch in name) or not resolve_host_ips(name):
        return name
    return None


def airport_named(
    name: str, *, browse: Browse | None = None, callbacks: OperationCallbacks | None = None,
) -> BonjourResolvedService:
    """The record of the one AirPort advertising `name`.

    Names compare as Apple's mDNSResponder compares them (ASCII letters
    without case). Only where no AirPort matches that way do they compare as a
    person types them (_loose_name_key).

    Records a `device_name_lookup` measurement: the result (found, found_loose,
    none, several, no_address, search_failed, denied, cancelled, or error for
    an exception of another kind), the AirPorts seen and the time taken. The
    record found becomes the `selected_bonjour_record` debug field, as a
    device chosen from discovery is.
    """
    callbacks = callbacks or OperationCallbacks()
    lookup: dict[str, object] = {"result": "error", "airports_seen": 0}
    started = time.monotonic()
    try:
        record = _airport_named(name, browse or BonjourQuery().browse, lookup)
    except KeyboardInterrupt:
        # The app cancels with SIGINT.
        lookup["result"] = "cancelled"
        raise
    finally:
        callbacks.measurement("device_name_lookup", **lookup, browse_sec=round(time.monotonic() - started, 3))
    callbacks.debug(selected_bonjour_record=discovery_record_to_jsonable(record))
    return record


def _loose_name_key(name: str) -> str:
    """A name as a person may type it: any case, any apostrophe, and any run
    of spaces, a no-break space included, as one space."""
    return " ".join(unicodedata.normalize("NFKC", name).translate(_APOSTROPHES).casefold().split())


def _airports_named(
    airports: list[DiscoveredDeviceCandidate], name: str,
) -> tuple[list[DiscoveredDeviceCandidate], bool]:
    """The AirPorts with the name, and whether they matched only loosely."""
    exact = [airport for airport in airports if apple_name_key(airport.name) == apple_name_key(name)]
    if exact:
        return exact, False
    key = _loose_name_key(name)
    return [airport for airport in airports if _loose_name_key(airport.name) == key], True


def _airport_named(name: str, browse: Browse, lookup: dict[str, object]) -> BonjourResolvedService:
    try:
        # Discovery's own browse: the name gets one search, and an AirPort
        # can be slow to answer one.
        snapshot, diagnostics = browse(AIRPORT_SERVICE, timeout=DEFAULT_BROWSE_TIMEOUT_SEC)
    except BonjourPermissionDenied as exc:
        lookup["result"] = "denied"
        raise DeviceNameSearchDeniedError(f"Could not search this network for an AirPort named “{name}”: {exc}") from exc
    except BonjourDiscoveryError as exc:
        # zeroconf, where dns-sd is not installed.
        lookup["result"] = "search_failed"
        raise DeviceNameSearchFailedError(f"Could not search this network for an AirPort named “{name}”: {exc}") from exc
    airports = device_candidates_from_records(snapshot.resolved)
    lookup["airports_seen"] = len(airports)
    named, loose = _airports_named(airports, name)
    if len(named) > 1:
        lookup["result"] = "several"
        raise DeviceNameNotFoundError(f"More than one AirPort on this network is named “{name}”.")
    if named:
        airport = named[0]
        if not airport.addresses:
            lookup["result"] = "no_address"
            raise DeviceNameSearchFailedError(
                f"An AirPort named “{airport.name}” answered the search, but did not give its address in time."
            )
        lookup["result"] = "found_loose" if loose else "found"
        # Discovery hands configure one observation of the device; the
        # addresses of its others, on this computer's other interfaces, give
        # configure more to try. Each link-local one carries its own zone.
        return replace(airport.selected_record, ipv4=airport.ipv4, ipv6=airport.ipv6)
    if not airports and diagnostics.errors:
        # dns-sd reports a failed browse beside an empty result.
        lookup["result"] = "search_failed"
        errors = "; ".join(diagnostics.errors.values())
        raise DeviceNameSearchFailedError(f"Could not search this network for an AirPort named “{name}”: {errors}")
    lookup["result"] = "none"
    seen = ", ".join(f"“{airport.name}”" for airport in airports)
    raise DeviceNameNotFoundError(
        f"No AirPort on this network is named “{name}”.", detail=f"AirPorts found: {seen}." if seen else None,
    )


def resolve_configure_target(
    *,
    explicit_host: str,
    selected_record: Mapping[str, object] | BonjourResolvedService | None,
    existing: Mapping[str, str],
    ssh_opts: str,
    browse: Browse | None = None,
    callbacks: OperationCallbacks | None = None,
) -> ConfigureTargetResolution:
    record = (
        selected_record
        if isinstance(selected_record, BonjourResolvedService)
        else bonjour_record_from_selected_record(selected_record)
    )

    # Each step takes its stage before it starts, so its time is not booked to
    # the caller's step before: the hostname lookup that decides whether one
    # word is a name, the search for the name, and the ACP port checks of a
    # record's addresses (2 s when its LAN one is off this computer's network).
    stages = callbacks or OperationCallbacks()
    source: ConfigureTargetSource
    target = explicit_host.strip()
    name = None
    if could_be_device_name(target):
        stages.stage("find_device_by_name")
        name = typed_device_name(target)
        if name is not None:
            # The named device stands in for a selected record, which a typed
            # address would otherwise replace.
            record, target = airport_named(name, browse=browse, callbacks=callbacks), ""
    stages.stage("select_target")
    if target:
        source = "explicit_host"
    else:
        target = (reachable_record_host(record) or discovered_record_root_host(record)) if record is not None else None
        if target:
            source = "device_name" if name is not None else "selected_record"
        elif record is not None and discovered_record_has_only_link_local_ips(record):
            # Falling back to the saved TC_HOST here would either report a blank
            # target or silently configure whichever device was saved last.
            device = f"The AirPort named “{record.name}”" if name is not None else "Selected device"
            raise DeviceLinkLocalOnlyError(
                f"{device} only advertised link-local addresses, and none answered from this computer.",
                detail=f"Addresses: {', '.join([*record.ipv4, *record.ipv6])}.",
            )
        else:
            target = existing.get("TC_HOST", "")
            source = "existing_config"

    return ConfigureTargetResolution(
        host=configure_service.configure_ssh_target(target, ssh_opts, validate_config_value=True),
        source=source,
        selected_record=record if source in ("device_name", "selected_record") else None,
    )
