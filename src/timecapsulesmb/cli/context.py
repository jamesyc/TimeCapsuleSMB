from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from typing import TYPE_CHECKING

from timecapsulesmb.checks.connection import CLI_NO_ROUTE_CHECKS
from timecapsulesmb.app.recovery import cli_steps
from timecapsulesmb.cli import runtime as cli_runtime
from timecapsulesmb.cli.util import color_red
from timecapsulesmb.core.config import ConfigError, airport_exact_display_name_from_identity
from timecapsulesmb.core.error_codes import ErrorCode, coded_error_in, exception_chain, unplug_may_help
from timecapsulesmb.core.errors import system_exit_message
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.probe import probe_remote_airport_identity_conn
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.context import (
    message_with_exception_cause,
    OperationContext,
)
from timecapsulesmb.services import runtime as service_runtime
from timecapsulesmb.device.compat import device_has_no_internal_disk
from timecapsulesmb.telemetry.operation import (
    OperationTelemetrySession,
    client_from_environment,
    telemetry_details_from_payload,
    telemetry_options_from_args,
    terminal_from_environment,
)
from timecapsulesmb.integrations.acp import ACPError
from timecapsulesmb.transport.errors import (
    bare_timeout,
    ssh_timeout_slow_device_message,
    transport_error_code,
    TransportError,
)

if TYPE_CHECKING:
    from timecapsulesmb.core.config import AppConfig
    from timecapsulesmb.device.compat import DeviceCompatibility
    from timecapsulesmb.device.probe import AirportAcpReading, ProbedDeviceState
    from timecapsulesmb.services.runtime import ManagedTargetState
    from timecapsulesmb.telemetry import TelemetryClient
    from timecapsulesmb.transport.ssh import SshConnection


OPTIONAL_IDENTITY_PROBE_FINISH_TIMEOUT_SECONDS = 0.1
CLI_PROGRESS_SECONDS = 30


def cli_error_code(exc: BaseException) -> ErrorCode | None:
    """The code the app's helper reports for the same failure (app.service):
    the error's own, else remote_error for a device or connection failure
    that names none. None for any other error, which has no next steps."""
    if bare_timeout(exc):
        # Its message already says the device did not answer and what to do.
        return None
    coded = coded_error_in(exc)
    if coded is not None:
        return coded.code
    for error in exception_chain(exc):
        if isinstance(error, TransportError):
            return transport_error_code(error)
        if isinstance(error, (DeviceError, ACPError)):
            return ErrorCode.REMOTE_ERROR
    return None


def error_with_next_steps(
    message: str,
    exc: BaseException | None = None,
    *,
    command: str,
    stage: str | None = None,
    config: AppConfig | None = None,
    code: ErrorCode | None = None,
    no_internal_disk: bool = False,
    unplug: bool | None = None,
) -> str:
    """The message, then the next steps for the code of the error behind it
    (app.recovery.cli_steps), as the app shows them for the same failure.
    `code` is the one the app reports when the command decides it, as
    set-ssh's does (services.set_ssh.enable_failure_code), or an outcome's.
    `no_internal_disk` says the device has no internal disk (an AirPort
    Extreme), so its steps never offer Wipe Internal Disk."""
    code = code or (cli_error_code(exc) if exc is not None else None)
    if code is None:
        return message
    if code == ErrorCode.ACP_NO_ROUTE:
        # The app's steps are about its own Local Network access; which cause
        # a command has depends on how it was started, so it lists them.
        return f"{message}\n\n{CLI_NO_ROUTE_CHECKS}"
    steps = list(cli_steps(
        command, code, stage=stage, no_internal_disk=no_internal_disk, no_unplug=not (unplug_may_help(exc) if unplug is None else unplug),
    ))
    if (
        code in (ErrorCode.DEVICE_UNREACHABLE, ErrorCode.DEVICE_SILENT)
        and config is not None and not config.get("TC_AIRPORT_MAC")
    ):
        steps.append(
            "This configuration has no AirPort MAC: run `tcapsule configure` once, so commands "
            "find the device when its address changes."
        )
    if not steps:
        return message
    numbered = "\n".join(f"  {index}. {step}" for index, step in enumerate(steps, 1))
    return f"{message}\n\nNext steps:\n{numbered}"


class CommandContext:
    def __init__(
        self,
        telemetry: TelemetryClient,
        command_name: str,
        started_event: str,
        finished_event: str,
        *,
        values: dict[str, str] | None = None,
        config: AppConfig | None = None,
        args: object | None = None,
        **fields: object,
    ) -> None:
        self.telemetry = telemetry
        self.command_name = command_name
        self.operation_context = OperationContext(command_name, values=values, config=config)
        self.args = args
        self.finished_event = finished_event
        self.finished = False
        self.command_id = str(uuid.uuid4())
        self.result = "failure"
        self.compatibility: DeviceCompatibility | None = None
        self._optional_airport_identity_thread: threading.Thread | None = None
        self._optional_airport_identity: tuple[str | None, str | None] | None = None
        # The stage and time of the last progress line printed.
        self._last_progress_print: tuple[str, float] | None = None
        # The saved device is looked for once, before the first connection.
        self._followed = False
        self._recovery: service_runtime.Recovery | None = None
        self.telemetry_session = OperationTelemetrySession(
            telemetry,
            command_name,
            entrypoint="cli",
            client=client_from_environment(entrypoint="cli"),
            started_event=started_event,
            finished_event=finished_event,
            operation_id=self.command_id,
            options=telemetry_options_from_args(args),
        )
        self.telemetry_session.start(**fields)
        self.update_fields(**terminal_from_environment())

    def __enter__(self) -> "CommandContext":
        # Under --json every command keeps stdout for its JSON document.
        self._stdout_scope = ExitStack()
        self._stdout_scope.enter_context(cli_runtime.json_mode_stdout(bool(getattr(self.args, "json", False))))
        return self

    @property
    def values(self) -> Mapping[str, str] | None:
        return self.operation_context.values

    @property
    def config(self) -> AppConfig | None:
        return self.operation_context.config

    @property
    def finish_fields(self) -> dict[str, object]:
        return self.operation_context.finish_fields

    @property
    def error_lines(self) -> list[str]:
        return self.operation_context.error_lines

    @property
    def preflight_error(self) -> str | None:
        return self.operation_context.preflight_error

    @preflight_error.setter
    def preflight_error(self, value: str | None) -> None:
        self.operation_context.preflight_error = value

    @property
    def debug_stage(self) -> str | None:
        return self.operation_context.debug_stage

    @property
    def debug_fields(self) -> dict[str, object]:
        return self.operation_context.debug_fields

    @property
    def connection(self) -> SshConnection | None:
        return self.operation_context.connection

    @connection.setter
    def connection(self, value: SshConnection | None) -> None:
        self.operation_context.connection = value

    @property
    def probe_state(self) -> ProbedDeviceState | None:
        return self.operation_context.probe_state

    @probe_state.setter
    def probe_state(self, value: ProbedDeviceState | None) -> None:
        self.operation_context.probe_state = value

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        try:
            return self._exit(exc_type, exc, tb)
        finally:
            self._stdout_scope.close()

    def _exit(self, exc_type: object, exc: object, _tb: object) -> bool:
        if exc_type is KeyboardInterrupt and self.result != "cancelled":
            self.result = "cancelled"
            if not self.error_lines:
                self.set_error("Cancelled by user")
        elif isinstance(exc, (TransportError, ConfigError, DeviceError)):
            # A rejected login says why, as a probe's does (services.runtime).
            exc = service_runtime.ssh_login_rejection(exc, self.connection, self.reading_at(self.connection)) or exc
            message = str(exc)
            display_message = message
            telemetry_message = message_with_exception_cause(message, exc)
            lead, code = self._lost_connection_lead(exc)
            if lead is not None:
                display_message = self._with_lead(lead, message)
                if code is None:
                    # The timeout's own advice goes to telemetry too, with the
                    # cause: for an error that wrapped the timeout, the cause
                    # says which command timed out.
                    telemetry_message = (f"{lead}\n{telemetry_message}" if telemetry_message.strip() else lead)
            self.result = "failure"
            if telemetry_message and not self.error_lines:
                self.set_error(telemetry_message)
            self.finish(result=self.result, **self.finish_fields)
            raise SystemExit(self.with_next_steps(display_message, exc, code=code)) from exc
        elif exc_type is SystemExit:
            message = system_exit_message(exc)
            if message and message not in {"0", "None"}:
                self.result = "failure"
                if not self.error_lines:
                    self.set_error(message)
                # A command that turned a coded error into its exit message
                # still prints that error's next steps. A numeric exit prints
                # nothing of its own, so it gets none.
                exit_code = getattr(exc, "code", None)
                lead, code = self._lost_connection_lead(exc) if isinstance(exit_code, str) else (None, None)
                shown = message if lead is None else self._with_lead(lead, message)
                with_steps = (
                    shown if not isinstance(exit_code, str) else self.with_next_steps(shown, exc, code=code)
                )
                if with_steps != message:
                    self.finish(result=self.result, **self.finish_fields)
                    raise SystemExit(with_steps) from exc
        elif exc_type is not None:
            self.result = "failure"
            if not self.error_lines:
                exc_name = getattr(exc_type, "__name__", str(exc_type))
                message = str(exc) if exc is not None else ""
                self.set_error(f"{exc_name}: {message}" if message else exc_name)
        self.finish(result=self.result, **self.finish_fields)
        return False

    def _decision(self, exc: BaseException) -> service_runtime.Recovery:
        if self._recovery is None or self._recovery.cause is not exc:
            self._recovery = service_runtime.recovery_decision(
                exc, self.connection, self.operation_context.work, self.finish_fields,
            )
        return self._recovery

    def _lost_connection_lead(self, exc: BaseException) -> tuple[str | None, ErrorCode | None]:
        decision = self._decision(exc)
        if decision.code == ErrorCode.WIFI_LINK_SLOW:
            self.add_debug_fields(wifi_link_slow=True)
        elif decision.code:
            self.add_debug_fields(left_network=str(decision.code))
        if decision.slow_timeout:
            return ssh_timeout_slow_device_message(self.known_airport_display_name()), None
        return decision.message, decision.code

    @staticmethod
    def _with_lead(lead: str, message: str) -> str:
        """The lead in red, then the error's own line, which says what timed
        out and how far it got."""
        return f"{color_red(lead)}\n{message}" if message.strip() else color_red(lead)

    def with_next_steps(self, message: str, exc: BaseException | None = None, *, code: ErrorCode | None = None) -> str:
        """The message, then the next steps for the code of the error behind it
        (or `code`, error_with_next_steps), for the device the command probed:
        a command that has not probed it gets the steps for a device with an
        internal disk."""
        state = self.probe_state
        decision = self._decision(exc) if exc else None
        if decision and decision.code:
            code = decision.code
        return error_with_next_steps(
            message, exc, command=self.command_name, stage=self.debug_stage, config=self.config, code=code,
            no_internal_disk=state is not None and device_has_no_internal_disk(state.compatibility),
            unplug=decision.unplug if decision else None,
        )

    def succeed(self) -> None:
        self.result = "success"

    def cancel_with_error(self, message: str = "Cancelled by user") -> None:
        self.result = "cancelled"
        self.set_error(message)

    def fail(self) -> None:
        self.result = "failure"

    def fail_with_error(self, message: str) -> None:
        self.result = "failure"
        self.set_error(message)

    def to_operation_callbacks(self) -> OperationCallbacks:
        return OperationCallbacks(
            work=self.operation_context.work,
            set_stage=self.set_stage,
            log=print,
            add_debug_fields=self.add_debug_fields,
            update_fields=self.update_fields,
            record_execution_measurement=self.record_execution_measurement,
            report_progress=self.print_progress,
        )

    def print_progress(
        self,
        stage: str,
        *,
        entries: int | None = None,
        now: Callable[[], float] = time.monotonic,
        **_fields: object,
    ) -> None:
        # Only a migration's file count prints here. fsck's steps reach the
        # terminal as fsck_hfs's own lines.
        if entries is None:
            return
        # A terminal line every half minute is enough for a walk of many
        # minutes; a new stage (cleanup after copy) gets its first line at once.
        current = now()
        last = self._last_progress_print
        if last is not None and last[0] == stage and current - last[1] < CLI_PROGRESS_SECONDS:
            return
        self._last_progress_print = (stage, current)
        print(f"  {entries:,} files checked", flush=True)

    def update_fields(self, **fields: object) -> None:
        self.operation_context.update_fields(**fields)
        current_host = fields.get("current_host")
        # The CLI follows the device only for this command; configure saves the
        # address it ends at, every other command leaves the saved one as it was.
        if isinstance(current_host, str) and self.command_name != "configure":
            print(f"Run `tcapsule configure` to save the device's new address ({current_host}).")

    def _update_device_identity_fields(self, *, model: str | None, syap: str | None) -> None:
        self.update_fields(device_model=model, device_syap=syap)

    def start_optional_airport_identity_probe(self, connection: SshConnection | None = None) -> None:
        if self.finish_fields.get("device_model") or self.finish_fields.get("device_syap"):
            return
        if self._optional_airport_identity_thread is not None:
            return
        connection = connection or self.connection
        if connection is None:
            return

        def probe_identity() -> None:
            try:
                identity = probe_remote_airport_identity_conn(connection)
            except Exception:
                return
            self._optional_airport_identity = (identity.model, identity.syap)

        thread = threading.Thread(target=probe_identity, name=f"{self.command_name}-airport-identity", daemon=True)
        self._optional_airport_identity_thread = thread
        thread.start()

    def harvest_optional_airport_identity_probe(self, *, timeout_seconds: float = 0.0) -> None:
        thread = self._optional_airport_identity_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, timeout_seconds))
        if thread is not None and thread.is_alive():
            return
        if self._optional_airport_identity is None:
            self._optional_airport_identity_thread = None
            return
        model, syap = self._optional_airport_identity
        self._update_device_identity_fields(model=model, syap=syap)
        self._optional_airport_identity_thread = None

    def optional_airport_display_name(self, *, timeout_seconds: float = 0.0) -> str:
        self.harvest_optional_airport_identity_probe(timeout_seconds=timeout_seconds)
        model = self.finish_fields.get("device_model")
        syap = self.finish_fields.get("device_syap")
        return airport_exact_display_name_from_identity(
            model=model if isinstance(model, str) else None,
            syap=syap if isinstance(syap, str) else None,
        )

    def known_airport_display_name(self) -> str | None:
        self.harvest_optional_airport_identity_probe(timeout_seconds=0.0)
        return self.operation_context.known_airport_display_name()

    def reading_at(self, connection: SshConnection | None) -> AirportAcpReading | None:
        """The ACP read following the saved device took at this connection's address."""
        return self.operation_context.reading_at(connection)

    def set_stage(self, stage: str) -> None:
        self.operation_context.set_stage(stage)

    def add_debug_fields(self, **fields: object) -> None:
        self.operation_context.add_debug_fields(**fields)

    def record_execution_measurement(self, kind: str, **fields: object) -> None:
        self.operation_context.record_execution_measurement(kind, **fields)

    def set_error(self, message: str) -> None:
        self.operation_context.set_error(message)

    def build_error(self) -> str | None:
        return self.operation_context.build_error()

    def _password_provider(self) -> service_runtime.PasswordProvider | None:
        # Without a provider the services refuse a missing TC_PASSWORD instead of prompting.
        return None if cli_runtime.no_input_enabled(self.args) else cli_runtime.prompt_device_password

    def resolve_env_connection(
        self,
        *,
        required_keys: tuple[str, ...] = (),
        allow_empty_password: bool = False,
    ) -> SshConnection:
        if self.config is None:
            raise RuntimeError("CommandContext config is not set.")
        self._follow_saved_device()
        self.connection = service_runtime.resolve_env_connection(
            self.config,
            required_keys=required_keys,
            allow_empty_password=allow_empty_password,
            password_provider=self._password_provider(),
        )
        return self.connection

    def open_device(self, *, restarts: bool, disk_check: bool = True) -> SshConnection:
        """The connection of a command that works on the device's disks, past
        the preflight of this mode (services.runtime.require_ready). Uninstall,
        Disk Repair and Wipe Internal Disk get theirs only here, so no mode of
        them that reads the device goes without. A restart goes through AirPort
        ACP, which needs the password, so it is asked for before anything is
        read or changed; key-only SSH does for the rest."""
        self.set_stage("resolve_connection")
        connection = self.resolve_env_connection(allow_empty_password=not restarts)
        if connection.password:
            self.start_optional_airport_identity_probe(connection)
        service_runtime.require_ready(
            connection, self.to_operation_callbacks(), restarts=restarts, disk_check=disk_check,
            reading=self.reading_at(connection),
        )
        return connection

    def _follow_saved_device(self) -> None:
        """Reach the device where it answers now, by the MAC configure saved.

        The CLI never saves what it finds: without TC_AIRPORT_MAC there is
        nothing to look for, and a new address is saved by `tcapsule configure`.
        """
        if self._followed or self.config is None:
            return
        self._followed = True
        try:
            self.operation_context.follow_saved_device(self.to_operation_callbacks())
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

    def require_valid_config(self, *, profile: str) -> None:
        if self.config is None:
            raise RuntimeError("CommandContext config is not set.")
        from timecapsulesmb.core.config import require_valid_app_config
        require_valid_app_config(
            self.config,
            profile=profile,
            command_name=self.command_name,
        )

    def _apply_managed_target_state(self, target: ManagedTargetState) -> ManagedTargetState:
        self.operation_context.apply_managed_target(target)
        if target.probe_state is not None:
            self.compatibility = target.probe_state.compatibility
        return target

    def resolve_validated_managed_target(self, *, profile: str, include_probe: bool = False) -> ManagedTargetState:
        if self.config is None:
            raise RuntimeError("CommandContext config is not set.")
        self._follow_saved_device()
        target = service_runtime.resolve_validated_managed_target(
            self.config,
            command_name=self.command_name,
            profile=profile,
            include_probe=include_probe,
            password_provider=self._password_provider(),
            say=self.to_operation_callbacks().message,
        )
        return self._apply_managed_target_state(target)

    def require_compatibility(self) -> DeviceCompatibility:
        if self.connection is None:
            raise RuntimeError("CommandContext connection is not set.")
        if self.probe_state is None:
            self.probe_state = service_runtime.probe_managed_connection_state(
                self.connection, say=self.to_operation_callbacks().message,
            )
        if self.probe_state.compatibility is None:
            # Say why SSH did not log in (SSH off, device unreachable, password
            # rejected) rather than leave it to look like an unsupported device.
            raise service_runtime.probe_failure_error(
                self.probe_state.probe_result, self.connection,
                reading=self.reading_at(self.connection),
            )
        self.compatibility = self.probe_state.compatibility
        self.operation_context.apply_probe_state(self.probe_state)
        return self.compatibility

    def finish(self, *, result: str, **fields: object) -> None:
        if self.finished:
            return
        self.finished = True
        self.harvest_optional_airport_identity_probe(timeout_seconds=OPTIONAL_IDENTITY_PROBE_FINISH_TIMEOUT_SECONDS)
        emit_fields = dict(self.finish_fields)
        emit_fields.update(fields)
        try:
            error = None if result == "success" else self.build_error()
        except Exception as exc:
            error = f"{self.command_name} failed, and debug context rendering also failed: {type(exc).__name__}: {exc}"
        if result != "success" and error is None:
            error = f"{self.command_name} failed without additional details."
        if self.args is None:
            params: Mapping[str, object] = {}
        elif isinstance(self.args, Mapping):
            params = self.args
        else:
            try:
                params = vars(self.args)
            except TypeError:
                params = {}
        details = telemetry_details_from_payload(self.command_name, params, emit_fields)
        self.telemetry_session.finish(
            result=result,
            error=error,
            stage=self.debug_stage,
            details=details,
            execution=self.operation_context.execution_telemetry(result=result),
            **emit_fields,
        )
