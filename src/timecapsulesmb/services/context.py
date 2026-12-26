from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from timecapsulesmb.services.callbacks import OperationProgress
from timecapsulesmb.telemetry.debug import debug_summary, render_debug_mapping
from timecapsulesmb.telemetry.execution import ExecutionTelemetryRecorder

if TYPE_CHECKING:
    from timecapsulesmb.core.config import AppConfig
    from timecapsulesmb.device.probe import AirportAcpReading, ProbedDeviceState
    from timecapsulesmb.services.callbacks import OperationCallbacks
    from timecapsulesmb.services.runtime import ManagedTargetState
    from timecapsulesmb.transport.ssh import SshConnection


# Facts an operation learned about the saved device: an address it moved to,
# and the identity it answered with (services.runtime.airport_identity_fields).
# The app saves them with the profile, failures included.
DEVICE_UPDATE_FIELDS = ("current_host", "airport_mac", "airport_instance_name", "airport_host_label",
                        "airport_host_label_source", "lan_router_mac")
# The names the user gave the device, and which name the host label came
# from, go to the app only, not to telemetry: not as operation fields, nor in
# the debug text of a failure.
DEVICE_APP_ONLY_FIELDS = ("airport_instance_name", "airport_host_label", "airport_host_label_source")


COMMAND_VALUE_BLACKLIST = {
    "TC_PASSWORD",
    # Removed naming keys may still exist in old .env files. They are
    # intentionally ignored and should not appear as command inputs.
    "TC_SAMBA_USER",
    "TC_PAYLOAD_DIR_NAME",
    "TC_MDNS_HOST_LABEL",
    "TC_MDNS_INSTANCE_NAME",
    "TC_NETBIOS_NAME",
    # These are already first-class operation fields.
    "TC_CONFIGURE_ID",
    # Retired device-model settings in old files are ignored as command input.
    "TC_MDNS_DEVICE_MODEL",
    "TC_AIRPORT_SYAP",
}
COMMAND_FIELD_BLACKLIST = {
    # A top-level telemetry field already (DEVICE_UPDATE_FIELDS); the debug
    # text does not repeat it.
    "airport_mac",
    *DEVICE_APP_ONLY_FIELDS,
    # These are already first-class operation fields.
    "configure_id",
    "device_model",
    "device_syap",
    "device_syap_source",
    "device_os_version",
    "device_family",
    "rsync_enabled",
    "reboot_was_attempted",
    "device_came_back_after_reboot",
}


def _render_connection_debug_lines(connection: SshConnection | None, values: Mapping[str, str] | None) -> list[str]:
    host = None
    ssh_opts = None
    if connection is not None:
        host = connection.host
        ssh_opts = connection.ssh_opts
    elif values is not None:
        host = values.get("TC_HOST") or None
        ssh_opts = values.get("TC_SSH_OPTS") or None
    lines: list[str] = []
    if host:
        lines.append(f"host={host}")
    if ssh_opts:
        lines.append(f"ssh_opts={ssh_opts}")
    return lines


def render_operation_debug_lines(
    *,
    operation_name: str,
    stage: str | None,
    connection: SshConnection | None,
    values: Mapping[str, str] | None,
    preflight_error: str | None,
    finish_fields: Mapping[str, object],
    probe_state: ProbedDeviceState | None,
    debug_fields: Mapping[str, object],
    config: AppConfig | None = None,
) -> list[str]:
    debug_values = config.values if config is not None else values
    lines = ["Debug context:", f"command={operation_name}"]
    if stage:
        lines.append(f"stage={stage}")
    if config is not None:
        lines.append(f"env_path={config.path}")
    lines.extend(_render_connection_debug_lines(connection, debug_values))
    if debug_values is not None:
        lines.extend(render_debug_mapping(debug_values, blacklist=COMMAND_VALUE_BLACKLIST))
    if preflight_error:
        lines.append(f"preflight_error={preflight_error}")
    lines.extend(render_debug_mapping(finish_fields, blacklist=COMMAND_FIELD_BLACKLIST))
    if probe_state is not None:
        lines.extend(render_debug_mapping(debug_summary(probe_state), blacklist=COMMAND_FIELD_BLACKLIST))
    lines.extend(render_debug_mapping(debug_fields, blacklist=COMMAND_FIELD_BLACKLIST))
    return lines


class OperationContext:
    """Shared operation diagnostics used by CLI and app/API entrypoints."""

    def __init__(
        self,
        operation_name: str,
        *,
        values: Mapping[str, str] | None = None,
        config: AppConfig | None = None,
    ) -> None:
        self.operation_name = operation_name
        self.values = values
        self.config = config
        self.work = OperationProgress()
        self.finish_fields: dict[str, object] = {}
        self.error_lines: list[str] = []
        self.preflight_error: str | None = None
        self.debug_stage: str | None = None
        self.debug_fields: dict[str, object] = {}
        self.connection: SshConnection | None = None
        self.probe_state: ProbedDeviceState | None = None
        # The SSH target and network ACP read follow_saved_device took of the
        # saved device, so the command's password check need not read again.
        self.device_reading: tuple[str, AirportAcpReading] | None = None
        self.execution = ExecutionTelemetryRecorder()

    def update_fields(self, **fields: object) -> None:
        for key, value in fields.items():
            if value is not None and key not in DEVICE_APP_ONLY_FIELDS:
                self.finish_fields[key] = value
        # What the command learned about the saved device reaches the app on
        # failures too: every error carries the debug fields.
        device_fields = {key: fields[key] for key in DEVICE_UPDATE_FIELDS if isinstance(fields.get(key), str)}
        if device_fields:
            self.add_debug_fields(**device_fields)
        # A device found at another address (services.locate) is reached
        # there from now on, and failures report that address.
        current_host = device_fields.get("current_host")
        if isinstance(current_host, str) and self.connection is not None:
            self.connection = replace(self.connection, host=current_host)

    def follow_saved_device(self, callbacks: OperationCallbacks) -> None:
        """Point this operation's config at where the saved device answers now.

        TC_HOST of this config is the one address every connection of the
        operation uses; names never are. Raises ValueError for a malformed
        TC_AIRPORT_MAC and services.runtime.DeviceAccessError for another
        AirPort at the saved address.
        """
        from timecapsulesmb.services.credentials import saved_airport_mac
        from timecapsulesmb.services.runtime import follow_saved_device

        airport_mac = saved_airport_mac(self.config) if self.config is not None else None
        if self.config is None or airport_mac is None:
            return
        self.config, self.device_reading = follow_saved_device(self.config, airport_mac, callbacks)

    def reading_at(self, connection: SshConnection | None) -> AirportAcpReading | None:
        """The read follow_saved_device took, when it was of this connection's address.

        None once this operation asked the device to restart
        (reboot_was_attempted): the restart can apply settings the read
        predates, so an SSH rejection after it is judged by a new read."""
        from timecapsulesmb.core.net import endpoint_host

        if self.device_reading is None or connection is None:
            return None
        if self.finish_fields.get("reboot_was_attempted") is True:
            return None
        host, reading = self.device_reading
        return reading if endpoint_host(host) == endpoint_host(connection.host) else None

    def apply_managed_target(self, target: ManagedTargetState) -> ManagedTargetState:
        self.connection = target.connection
        if target.probe_state is not None:
            self.apply_probe_state(target.probe_state)
        return target

    def apply_probe_state(self, probe_state: ProbedDeviceState) -> None:
        """Record the probed device's model, OS and payload family."""
        from timecapsulesmb.telemetry import build_device_os_version

        self.probe_state = probe_state
        probe = probe_state.probe_result
        self.update_fields(device_model=probe.airport_model, device_syap=probe.airport_syap)
        compatibility = probe_state.compatibility
        if compatibility is not None:
            self.update_fields(
                device_os_version=build_device_os_version(
                    compatibility.os_name,
                    compatibility.os_release,
                    compatibility.arch,
                ),
                device_family=compatibility.payload_family,
            )

    def has_no_internal_disk(self) -> bool:
        """Whether the next steps must not offer Wipe Internal Disk, which
        would refuse: the probed device is an AirPort Extreme, or the disk
        list this command read shows no internal disk (internal_disk_state,
        device.disk_state). Unknown means False."""
        return self.finish_fields.get("internal_disk_state") == "not_listed" or self._probed_an_extreme()

    def _probed_an_extreme(self) -> bool:
        from timecapsulesmb.device.compat import device_has_no_internal_disk

        return self.probe_state is not None and device_has_no_internal_disk(self.probe_state.compatibility)

    def known_airport_display_name(self) -> str | None:
        from timecapsulesmb.core.config import airport_exact_display_name_from_identity

        model = self.finish_fields.get("device_model")
        syap = self.finish_fields.get("device_syap")
        if not isinstance(model, str) and not isinstance(syap, str):
            return None
        return airport_exact_display_name_from_identity(
            model=model if isinstance(model, str) else None,
            syap=syap if isinstance(syap, str) else None,
        )

    def set_stage(self, stage: str) -> None:
        self.debug_stage = stage
        self.execution.set_stage(stage)

    def record_execution_measurement(self, kind: str, **fields: object) -> None:
        self.execution.record_measurement(kind, **fields)

    def execution_telemetry(self, *, result: str) -> dict[str, object]:
        return self.execution.to_jsonable(result=result)

    def add_debug_fields(self, **fields: object) -> None:
        for key, value in fields.items():
            if value is not None:
                self.debug_fields[key] = debug_summary(value)

    def set_error(self, message: str) -> None:
        self.error_lines = [line.rstrip() for line in message.splitlines() if line.strip()]

    def build_error(self) -> str | None:
        if not self.error_lines:
            return None
        return "\n".join([
            *self.error_lines,
            "",
            *render_operation_debug_lines(
                operation_name=self.operation_name,
                stage=self.debug_stage,
                connection=self.connection,
                values=self.values,
                preflight_error=self.preflight_error,
                finish_fields=self.finish_fields,
                probe_state=self.probe_state,
                debug_fields=self.debug_fields,
                config=self.config,
            ),
        ])


def exception_cause_detail(exc: BaseException) -> str | None:
    seen: set[int] = set()
    current = exc.__cause__ or exc.__context__
    while current is not None and id(current) not in seen:
        detail = str(current).strip()
        if detail:
            return detail
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def message_with_exception_cause(message: str, exc: BaseException) -> str:
    detail = exception_cause_detail(exc)
    if not detail or detail == message.strip():
        return message
    return f"{message}\nCaused by: {detail}"
