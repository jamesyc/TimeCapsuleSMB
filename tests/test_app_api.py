from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import io
import ipaddress
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.device.migration_jobs import MigrationActivity
from timecapsulesmb.device.wipe import GptVerdict
from timecapsulesmb.checks.connection import SshAnswer
from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
from timecapsulesmb.transport.local import Router
from timecapsulesmb.core.net import RouteSelection
from timecapsulesmb.core.messages import NETBSD4_ACTIVATION_COMPLETED
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.app.events import AppClient, AppEvent, EventSink
from timecapsulesmb.app.context import AppOperationContext
from timecapsulesmb.app.confirmations import (
    DISK_FAILING_PRESENTATION_IDS,
    build_confirmation,
    disk_failing_confirmation_fields,
)
from timecapsulesmb.app.stage_policy import stage_policy
from timecapsulesmb.app import contracts, helper, service
from timecapsulesmb.flash import FlashAnalysisError, FlashInspection
from timecapsulesmb.flash_workflow import (
    FlashPlan,
    PatchChange,
)
from timecapsulesmb.flash_boot import BootState, FollowUp
from timecapsulesmb.flash_record import WriteRecord
from tests.flash_fixtures import inspect_banks, make_inspection, make_payload, plan_full_restore
from tests.device_ps import stuck_stop_output
from tests import disk_lists
from tests.acp_replies import failed_get
from tests.reboot_support import DEVICE_AIRPORT_MAC, acp_reading, ssh_off_connect
from tests.release_world import Release, ReleaseWorld
from timecapsulesmb.services import deploy as deploy_service
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.deploy import DeployCompletionResult, PreparedDeployPlan
from timecapsulesmb.services.acp_ssh import SshTurnedOn
from timecapsulesmb.services.configure import ConfigureFlowError
from timecapsulesmb.services.version_check import VersionCheckResult
from timecapsulesmb.cli import main as cli_main
from timecapsulesmb.checks.models import CheckResult
from timecapsulesmb.core.config import MANAGED_PAYLOAD_DIR_NAME, AppConfig, ConfigError, parse_env_file
from timecapsulesmb.device.compat import DeviceCompatibility
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.core.release import CLI_VERSION_CODE, RELEASE_TAG
from timecapsulesmb.device.compat import compatibility_from_probe_result
from timecapsulesmb.device.disk_errors import SMART_EVIDENCE, UNREADABLE_EVIDENCE, disk_failing_warning, kernel_evidence
from timecapsulesmb.device.probe import (
    DISK_PAYLOAD_DAMAGED,
    DISK_PAYLOAD_PROBLEMS,
    DISK_PAYLOAD_UNREADABLE,
    DISK_UNREADABLE_PROBLEMS,
    RSYNC_UNREADABLE,
    AirportAcpReading,
    DeployedVersionProbeResult,
    ManagedRuntimeProbeResult,
    ProbeResult,
    ProbeStepResult,
    ProbedDeviceState,
    ReadinessProbeResult,
    SshAccessStatus,
    SshCommandProbeResult,
)
from timecapsulesmb.device.storage import (
    MaStDiskSnapshot,
    MaStPartitionSnapshot,
    MaStVolume,
    PayloadCandidateCheck,
    PayloadCopies,
    PayloadHome,
    PayloadHomeSelection,
    StorageDeviceError,
    VolumeMountResult,
    wait_for_mast_volumes_conn,
)
from timecapsulesmb.deploy.commands import REMOVAL_REFUSED_LINE
from timecapsulesmb.deploy.executor import XattrMigrationResult
from timecapsulesmb.deploy.planner import GENERATED_FLASH_CONFIG_SOURCE
from timecapsulesmb.discovery.bonjour import (
    BonjourDiscoveryError,
    BonjourDiscoverySnapshot,
    BonjourPermissionDenied,
    BonjourQueryDiagnostics,
    BonjourResolvedService,
    BonjourServiceInstance,
)
from timecapsulesmb.discovery.models import BonjourFamilyDiscoveryAttempt
from timecapsulesmb.integrations.acp import DBUG_SSH_VALUE, ACPAuthError, ACPConnectError, ACPConnectionError, ACPError
from timecapsulesmb.services.reboot import SSH_ENABLE_NO_RETURN_MESSAGE, SSH_ENABLE_TIMEOUT_MESSAGE
from timecapsulesmb.services.activation import OLDEST_ACTIVATABLE_RELEASE_TAG
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.services.app import AppOperationError, jsonable
from timecapsulesmb.services.flash import (
    FLASH_UNSUPPORTED_DEVICE_MESSAGE,
    STALE_BACKUP_AFTER_WRITE_MESSAGE,
    require_backup_fresh_for_plan,
    write_outcome_payload,
)
from timecapsulesmb.services.maintenance import FSCK_NOT_UNMOUNTED_MESSAGE
from timecapsulesmb.services.reboot import RebootFlowError, reboot_device
from timecapsulesmb.services.storage import MountedVolumes
from timecapsulesmb.services.locate import LocateResult
from tests.reboot_support import FakeAcpDevice, FakeInstalledRuntime, acp_password_answer, acp_reading
from timecapsulesmb.services.set_ssh import SetSshResult, SetSshStatusResult
from timecapsulesmb.transport.errors import (
    local_network_filtered_message,
    LOCAL_NETWORK_FILTERED_MESSAGE,
    SshCannotForkError,
    SshClientConfigError,
    SshClientStoppedError,
    SshCommandTimeout,
    SshConnectTimeout,
    SshError,
    SshLocalNetworkFilteredError,
    SshNetworkError,
    SshUploadTimeout,
    TransportError,
    ssh_timeout_slow_device_message,
)
from timecapsulesmb.services.runtime import (
    AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE,
    SSH_PASSWORD_NOT_APPLIED_MESSAGE,
    DeviceAccessError,
)
from timecapsulesmb.services.acpd_release import settled_read
from timecapsulesmb.transport.ssh import SshConnection
from timecapsulesmb.device.acpd import RestartVerdict
from timecapsulesmb.core.runtime_settings import SettingsSource
from timecapsulesmb.device.storage import VolumeSpace


class SampleMode(Enum):
    FAST = "fast"


@dataclass(frozen=True)
class SamplePayload:
    mode: SampleMode


class CollectingSink:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []
        self.sink = EventSink(lambda event: self.events.append(event.to_jsonable()))

    def events_of_type(self, event_type: str) -> list[dict[str, object]]:
        return [event for event in self.events if event["type"] == event_type]


def supported_compatibility(payload_family: str = "netbsd6_samba4") -> DeviceCompatibility:
    return DeviceCompatibility(
        os_name="NetBSD",
        os_release="6.0",
        arch="earmv4",
        elf_endianness="little",
        payload_family=payload_family,
        device_generation="gen5",
        supported=True,
        reason_code="supported_netbsd6",
        syap_candidates=("119",),
        model_candidates=("TimeCapsule8,119",),
    )


def unsupported_compatibility() -> DeviceCompatibility:
    return DeviceCompatibility(
        os_name="NetBSD",
        os_release="3.0",
        arch="i386",
        elf_endianness="little",
        payload_family=None,
        device_generation=None,
        supported=False,
        reason_code="unsupported_os",
        syap_candidates=(),
        model_candidates=(),
    )


def probed_state() -> ProbedDeviceState:
    return ProbedDeviceState(
        probe_result=ProbeResult(
            ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
            error=None,
            os_name="NetBSD",
            os_release="6.0",
            arch="earmv4",
            elf_endianness="little",
            airport_model="TimeCapsule8,119",
            airport_syap="119",
        ),
        compatibility=supported_compatibility(),
    )


def netbsd4_probed_state() -> ProbedDeviceState:
    return ProbedDeviceState(
        probe_result=ProbeResult(
            ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
            error=None,
            os_name="NetBSD",
            os_release="4.0",
            arch="powerpc",
            elf_endianness="big",
            airport_model="TimeCapsule6,116",
            airport_syap="116",
        ),
        compatibility=supported_compatibility("netbsd4be_samba4"),
    )


def airport_express_probed_state() -> ProbedDeviceState:
    # An AirPort Express over SSH: NetBSD 4.0_STABLE on a MIPS ar7240.
    probe_result = ProbeResult(
        ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
        error=None,
        os_name="NetBSD",
        os_release="4.0_STABLE",
        arch="ar7240",
        elf_endianness="big",
    )
    return ProbedDeviceState(
        probe_result=probe_result,
        compatibility=compatibility_from_probe_result(probe_result),
    )


# transport.local.connect_error_text of a connect this Mac refused itself.
TURNED_DOWN = "[Errno 65] No route to host, without looking for the device"


def unreachable_probed_state() -> ProbedDeviceState:
    return ProbedDeviceState(
        probe_result=ProbeResult(
            ssh_status=SshAccessStatus.CLOSED,
            error="connection refused",
            os_name="",
            os_release="",
            arch="",
            elf_endianness="",
            ssh_port_error="[Errno 61] Connection refused",
        ),
        compatibility=None,
    )


def failed_probe_state(status: SshAccessStatus, error: str, *, port_error: str | None = None) -> ProbedDeviceState:
    return ProbedDeviceState(
        probe_result=ProbeResult(
            ssh_status=status,
            error=error,
            os_name="",
            os_release="",
            arch="",
            elf_endianness="unknown",
            ssh_port_error=port_error,
        ),
        compatibility=None,
    )


AUTH_REJECTED_ERROR = "root@10.0.0.2: Permission denied (publickey,password,keyboard-interactive)."
KEX_CLOSED_ERROR = "Connecting to the device failed, SSH error: kex_exchange_identification: Connection closed by remote host"


def managed_runtime_probe(ready: bool = True) -> ManagedRuntimeProbeResult:
    status = "PASS" if ready else "FAIL"
    detail = "managed runtime is ready" if ready else "managed runtime is not ready"
    smbd = readiness_result(ready, detail, (f"{status}:managed smbd ready",))
    mdns = readiness_result(ready, detail, (f"{status}:managed mDNS registrant active",))
    return ManagedRuntimeProbeResult(
        ready=ready,
        detail=detail,
        smbd=smbd,
        mdns=mdns,
    )


def readiness_result(ready: bool, detail: str, lines: tuple[str, ...]) -> ReadinessProbeResult:
    steps = []
    for index, line in enumerate(lines):
        if line.startswith("PASS:"):
            steps.append(ProbeStepResult(f"test_{index}", "pass", line.removeprefix("PASS:")))
        elif line.startswith("FAIL:"):
            steps.append(ProbeStepResult(f"test_{index}", "fail", line.removeprefix("FAIL:")))
        else:
            steps.append(ProbeStepResult(f"test_{index}", "fail", line))
    return ReadinessProbeResult(ready=ready, detail=detail, steps=tuple(steps))


def write_plan(mode: str, *, follow_up: FollowUp, **fields) -> FlashPlan:
    """A patch or restore plan of the primary, as plan_flash_from_backup returns it."""
    fields = {"payload": None, **fields}
    return FlashPlan(
        mode=mode,
        target_bank=SimpleNamespace(name="primary", device="/dev/rflash0.raw", sha256="bank-sha"),
        apple_match=None,
        already_satisfied=False,
        follow_up=follow_up,
        **fields,
    )


def planned_from(bundle, plan):
    """A stand-in for plan_flash_from_backup: it shows the caller the inspection, then plans."""
    def plan_flash_from_backup(**kwargs):
        on_inspected = kwargs.get("on_inspected")
        if on_inspected is not None:
            on_inspected(bundle.inspection)
        return bundle, plan
    return plan_flash_from_backup


FLASH_TARGET = SimpleNamespace(acp_host="10.0.0.2", connection=SshConnection("root@10.0.0.2", "pw", "-o foo"))


VALIDATED_WRITE = WriteRecord().attempting(stage="write_primary_bank").validated()


def recorded_outcome(mode: str, record: WriteRecord, **plan_fields: object) -> dict[str, object]:
    """A write_outcome as this version saves it: the plan's fields and the record (flash_record)."""
    return {"mode": mode, **plan_fields, **record.to_jsonable()}


def write_recorded(*, bundle: object, plan: FlashPlan, **_kwargs: object) -> dict[str, object]:
    """The write as write_flash_plan records a validated one in the manifest."""
    bundle.manifest["write_outcome"] = write_outcome_payload(plan=plan, record=VALIDATED_WRITE)  # type: ignore[attr-defined]
    return {"bank": plan.target_name}


class FlashWriteRun(CollectingSink):
    """A flash write request's events and exit code, and the mocks it ran against."""

    rc: int
    resolve_mock: mock.Mock
    validate_mock: mock.Mock
    write_mock: mock.Mock
    reboot_mock: mock.Mock


def run_flash_write(
    plan: FlashPlan,
    manifest: dict[str, object],
    params: dict[str, object],
    *,
    inspection: FlashInspection | None = None,
    validate: Exception | None = None,
    write: object = None,
    reboot: Exception | None = None,
) -> FlashWriteRun:
    """A flash write of `plan` from the backup `manifest` describes, against FLASH_TARGET.

    `params` go over a write of the plan's mode from the backup's directory.
    The live-bank check, the write and the restart are mocks that return, or
    raise the given error; `write` may also be a function to run as the write.
    By default the write records a validated write, as write_flash_plan does.
    """
    backup_dir = Path(str(manifest["backup_dir"]))
    bundle = SimpleNamespace(manifest=manifest, backup_dir=backup_dir, inspection=inspection or make_inspection())
    run = FlashWriteRun()
    with mock.patch("timecapsulesmb.app.ops.flash.plan_flash_from_backup", side_effect=planned_from(bundle, plan)), \
            mock.patch("timecapsulesmb.app.ops.flash.load_request_config", return_value=object()), \
            mock.patch("timecapsulesmb.app.ops.flash._resolve_flash_target", return_value=FLASH_TARGET) as resolve, \
            mock.patch("timecapsulesmb.app.ops.flash.validate_live_device_matches_backup",
                       side_effect=validate) as validate_mock, \
            mock.patch("timecapsulesmb.app.ops.flash.write_flash_plan",
                       side_effect=write_recorded if write is None else write) as write_mock, \
            mock.patch("timecapsulesmb.services.flash.reboot_device", return_value=None, side_effect=reboot) as reboot_mock:
        run.rc = service.run_api_request(
            {"operation": "flash",
             "params": {"action": "write", "backup_dir": str(backup_dir), "mode": plan.mode, **params}},
            run.sink,
        )
    run.resolve_mock, run.validate_mock, run.write_mock, run.reboot_mock = resolve, validate_mock, write_mock, reboot_mock
    return run


INTERNAL_VOLUME = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
INTERNAL_HOME = PayloadHome(INTERNAL_VOLUME.volume_root, INTERNAL_VOLUME.device_path, MANAGED_PAYLOAD_DIR_NAME)


class AppApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._exit_stack = ExitStack()
        self._telemetry_client = mock.Mock()
        # Every address of a selected record answers ACP unless a test says
        # otherwise, so configure keeps the record's preferred address.
        self._record_acp_probe = self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.services.configure_target.tcp_connect_error", return_value=None)
        )
        # App API tests exercise GUI/backend telemetry-enabled operations.
        # Keep telemetry mocked here so unit tests never POST to the live telemetry service.
        self._telemetry_factory = self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.app.service.TelemetryClient.from_config", return_value=self._telemetry_client)
        )
        # This tripwire catches future tests that accidentally bypass the app-service telemetry mock.
        self._telemetry_urlopen = self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.telemetry.http_post_json", side_effect=AssertionError("tests must not send telemetry"))
        )
        # Every operation that restarts the device runs the restart guard,
        # which has its own tests (tests/test_wipe_disk.py): here it finds
        # nothing, without an SSH read of the tests' made-up address.
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes"))
        # activate first checks the device holds an install of this version;
        # tests that model a missing or other install set these return values.
        self._installed_config_present = self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.services.activation.flash_runtime_config_present_conn", return_value=True)
        )
        self._installed_version = self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.services.activation.read_deployed_version_conn",
                return_value=DeployedVersionProbeResult(RELEASE_TAG, CLI_VERSION_CODE, "ok"),
            )
        )
        self._flash_capacity = self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.services.deploy._probe_flash_capacity", return_value=(1024 * 1024, 128 * 1024))
        )
        # A payload volume with room; tests about a full one set their own.
        self._payload_disk = self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.services.deploy.read_volume_space_conn",
                return_value=VolumeSpace(available_bytes=10**12, freed_bytes=0),
            )
        )
        self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.services.deploy._flash_files_holding_new_bytes", return_value=set())
        )
        self._install_identity = self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.app.ops.deploy.load_install_identity",
                return_value=SimpleNamespace(telemetry_enabled=True),
            )
        )
        self._xattr_migration = self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.services.deploy.migrate_xattr_tdb_to_hfs",
                return_value=XattrMigrationResult("migration=complete", ()),
            )
        )

        # Install picks its disk before it asks: a working internal disk, unless
        # a test sets another list.
        self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.services.storage.wait_for_mast_volumes_conn",
            return_value=disk_lists.list_with(INTERNAL_VOLUME)))
        self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn",
            return_value=PayloadHomeSelection(PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"), ())))

        from tests.test_xattr_migration import fake_inventory
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.services.deploy.inventory_metadata", side_effect=lambda *_a, **_k: fake_inventory()))
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.services.deploy.probe_migration_activity", return_value=MigrationActivity(())))
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.services.deploy.inspect_sources"))

        self._exit_stack.enter_context(mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes"))

    def tearDown(self) -> None:
        self._exit_stack.close()

    def assert_single_terminal_event(self, collector: CollectingSink, event_type: str) -> dict[str, object]:
        terminals = collector.events_of_type("result") + collector.events_of_type("error")
        self.assertEqual([event["type"] for event in terminals], [event_type])
        return terminals[0]

    def assert_confirmation(
        self,
        collector: CollectingSink,
        presentation_id: str,
        presentation_values: dict[str, object] | None = None,
    ) -> dict[str, object]:
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "confirmation_required")
        details = error["details"]
        self.assertEqual(details["presentation_id"], presentation_id)
        self.assertTrue(details["message"].endswith("?"), details["message"])
        self.assertIn("confirmation_id", details)
        for key, value in (presentation_values or {}).items():
            self.assertEqual(details["presentation_values"][key], value)
        return details

    def confirmation_id_for(
        self,
        operation: str,
        params: dict[str, object],
        context: dict[str, object],
    ) -> str:
        return build_confirmation(
            operation=operation,
            params=params,
            title="test",
            message="test?",
            action_title="test",
            risk="remote_write",
            summary="test",
            context=context,
            presentation_id="test",
        ).confirmation_id

    @staticmethod
    def fake_reboot_request(*_args, callbacks=None, **_kwargs) -> None:
        if callbacks is not None:
            if callbacks.set_stage is not None:
                callbacks.set_stage("reboot")
            if callbacks.update_fields is not None:
                callbacks.update_fields(reboot_was_attempted=True)
            if callbacks.add_debug_fields is not None:
                callbacks.add_debug_fields(reboot_request_strategy="network_acp", acp_reboot_succeeded=True)

    def test_event_redacts_sensitive_fields(self) -> None:
        event = AppEvent("result", "configure", {
            "ok": True,
            "payload": {
                "password": "secret",
                "nested": {
                    "TC_PASSWORD": "secret",
                    "credentials": {"password": "nested-secret"},
                    "session_token": "token-secret",
                    "localization_key": "remote_error.ssh_timeout_slow_device",
                    "key_id": "observed-k30a-78100",
                },
            },
        })

        data = event.to_jsonable()

        self.assertEqual(data["payload"]["password"], "<redacted>")
        self.assertEqual(data["payload"]["nested"]["TC_PASSWORD"], "<redacted>")
        self.assertEqual(data["payload"]["nested"]["credentials"], "<redacted>")
        self.assertEqual(data["payload"]["nested"]["session_token"], "<redacted>")
        self.assertEqual(data["payload"]["nested"]["localization_key"], "remote_error.ssh_timeout_slow_device")
        self.assertEqual(data["payload"]["nested"]["key_id"], "observed-k30a-78100")

    def test_result_event_preserves_falsey_payloads(self) -> None:
        collector = CollectingSink()

        collector.sink.result("capabilities", ok=True, payload=[])

        result = collector.events_of_type("result")[0]
        self.assertEqual(result["payload"], [])
        self.assertEqual(result["schema_version"], 1)
        self.assertTrue(result["request_id"])

    def test_app_operation_context_builds_operation_callbacks(self) -> None:
        collector = CollectingSink()
        context = AppOperationContext("deploy", collector.sink)
        callbacks = context.to_operation_callbacks()

        callbacks.set_stage("reboot")
        callbacks.update_fields(reboot_was_attempted=True)
        callbacks.add_debug_fields(reboot_request_strategy="network_acp")
        callbacks.measurement("reboot_request", strategy="network_acp")
        callbacks.log("reboot requested")

        self.assertEqual(context.current_stage, "reboot")
        self.assertEqual(context.finish_fields["reboot_was_attempted"], True)
        self.assertEqual(context.diagnostics.debug_fields["reboot_request_strategy"], "network_acp")
        self.assertEqual(
            context.execution_telemetry(result="success")["measurements"]["reboot_request"][0]["strategy"],
            "network_acp",
        )
        self.assertEqual(collector.events_of_type("log")[0]["message"], "reboot requested")

    def test_app_operation_context_runtime_callbacks_remain_compatible(self) -> None:
        collector = CollectingSink()
        context = AppOperationContext("deploy", collector.sink)

        context.to_operation_callbacks().set_stage("reboot")

        self.assertEqual(context.current_stage, "reboot")

    def test_jsonable_serializes_enum_values_inside_dataclasses(self) -> None:
        self.assertEqual(jsonable(SamplePayload(SampleMode.FAST)), {"mode": "fast"})

    def test_stage_events_include_policy_metadata(self) -> None:
        collector = CollectingSink()

        collector.sink.stage("capabilities", "resolve_paths")
        collector.sink.stage("deploy", "upload_payload")
        collector.sink.stage("uninstall", "uninstall_payload")
        collector.sink.stage("deploy", "reboot")
        collector.sink.stage("fsck", "list_fsck_volumes")

        stages = collector.events_of_type("stage")
        self.assertEqual(stages[0]["risk"], "local_read")
        self.assertTrue(stages[0]["cancellable"])
        self.assertEqual(stages[1]["risk"], "remote_write")
        self.assertEqual(stages[2]["risk"], "destructive")
        self.assertEqual(stages[3]["risk"], "reboot")
        self.assertIn("description", stages[3])
        self.assertEqual(stages[4]["risk"], "remote_read")
        self.assertTrue(stages[4]["cancellable"])
        self.assertIn("description", stages[4])

    def test_restart_stages_after_the_fsck_reboot_include_policy_metadata(self) -> None:
        collector = CollectingSink()
        for stage in ("post_reboot_activation", "verify_runtime_activation"):
            collector.sink.stage("fsck", stage)

        stages = collector.events_of_type("stage")
        self.assertEqual([stage["risk"] for stage in stages], ["remote_write", "remote_read"])
        self.assertEqual([stage["cancellable"] for stage in stages], [False, True])
        self.assertTrue(all(stage.get("description") for stage in stages))

    def test_legacy_metadata_and_software_replacement_stages_include_policy_metadata(self) -> None:
        collector = CollectingSink()

        collector.sink.stage("deploy", "inventory_legacy_metadata")
        collector.sink.stage("deploy", "replace_software")
        collector.sink.stage("deploy", "install_runtime_config")

        stages = collector.events_of_type("stage")
        self.assertEqual(stages[0]["risk"], "remote_read")
        self.assertTrue(stages[0]["cancellable"])
        self.assertEqual(stages[1]["risk"], "remote_write")
        self.assertFalse(stages[1]["cancellable"])
        self.assertEqual(stages[2]["risk"], "remote_write")
        self.assertFalse(stages[2]["cancellable"])
        for stage in stages:
            self.assertTrue(stage["description"])
        self.assertEqual(collector.sink.current_risk("deploy"), "remote_write")

    @pytest.mark.unlisted_stages
    def test_unknown_stage_omits_policy_metadata_and_keeps_previous_risk(self) -> None:
        collector = CollectingSink()

        collector.sink.stage("deploy", "reboot")
        collector.sink.stage("deploy", "not_a_stage")

        unknown = collector.events_of_type("stage")[1]
        self.assertEqual(unknown["stage"], "not_a_stage")
        self.assertNotIn("risk", unknown)
        self.assertNotIn("cancellable", unknown)
        self.assertNotIn("description", unknown)
        self.assertEqual(collector.sink.current_risk("deploy"), "reboot")

    def test_contract_builders_keep_stable_representative_shapes(self) -> None:
        deploy_plan = contracts.deploy_plan_payload(
            {"host": "root@10.0.0.2", "reboot_required": True},
            payload_family="netbsd6_samba4",
            netbsd4=False,
        )
        self.assertEqual(deploy_plan, {
            "host": "root@10.0.0.2",
            "reboot_required": True,
            "requires_reboot": True,
            "payload_family": "netbsd6_samba4",
            "netbsd4": False,
            "summary": "Deployment dry-run plan generated.",
            "schema_version": 1,
        })

        doctor = contracts.doctor_payload(
            fatal=True,
            results=[
                CheckResult("PASS", "ok"),
                CheckResult("WARN", "slow"),
                CheckResult("FAIL", "bad"),
            ],
            error="Doctor failures:\nFAIL bad",
        )
        self.assertEqual(doctor["counts"], {"PASS": 1, "WARN": 1, "FAIL": 1, "INFO": 0})
        self.assertEqual(doctor["summary"], "Doctor found one or more fatal problems.")
        self.assertEqual(doctor["schema_version"], 1)

    def test_request_id_propagates_to_every_event(self) -> None:
        collector = CollectingSink()

        rc = service.run_api_request({"request_id": "req-123", "operation": "capabilities", "params": {}}, collector.sink)

        self.assertEqual(rc, 0)
        self.assertTrue(collector.events)
        self.assertEqual({event["request_id"] for event in collector.events}, {"req-123"})
        self.assert_single_terminal_event(collector, "result")

    def test_capabilities_returns_helper_contract_details(self) -> None:
        collector = CollectingSink()

        rc = service.run_api_request({"operation": "capabilities", "params": {}}, collector.sink)

        self.assertEqual(rc, 0)
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["api_schema_version"], 1)
        self.assertIn("deploy", payload["operations"])
        self.assertIn("capabilities", payload["operations"])
        self.assertIn("set-telemetry", payload["operations"])
        self.assertIn("version-check", payload["operations"])
        self.assertIn("flash", payload["operations"])
        self.assertIn("reachability", payload["operations"])
        self.assertIn("set-ssh", payload["operations"])
        self.assertNotIn("update-config-settings", payload["operations"])
        self.assertNotIn("ssh-access", payload["operations"])
        self.assertNotIn("telemetry-identity", payload["operations"])
        self.assertNotIn("paths", payload["operations"])
        self.assertIn("helper_version", payload)
        self.assertIn("artifact_manifest_sha256", payload)

    def test_flash_backup_operation_returns_manifest_payload(self) -> None:
        collector = CollectingSink()
        manifest = {
            "backup_dir": "/tmp/flash-backup",
            "banks": [{"name": "primary"}, {"name": "secondary"}],
        }
        bundle = SimpleNamespace(manifest=manifest, inspection=make_inspection())

        with mock.patch("timecapsulesmb.app.ops.flash.load_request_config", return_value=object()):
            with mock.patch("timecapsulesmb.app.ops.flash._resolve_flash_target", return_value=object()):
                with mock.patch("timecapsulesmb.app.ops.flash.backup_flash", return_value=bundle) as backup_mock:
                    rc = service.run_api_request(
                        {"operation": "flash", "params": {"action": "backup", "credentials": {"password": "pw"}}},
                        collector.sink,
                    )

        self.assertEqual(rc, 0)
        backup_mock.assert_called_once()
        self.assertIn("stage", backup_mock.call_args.kwargs)
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["backup_dir"], "/tmp/flash-backup")
        self.assertEqual(payload["counts"], {"banks": 2})

    def test_flash_backup_reports_a_failed_acp_read_as_a_remote_error(self) -> None:
        # The device did not answer: no fault in the request.
        collector = CollectingSink()
        target = SimpleNamespace(connection=SimpleNamespace(password="pw"), acp_host="10.0.0.2")
        with mock.patch("timecapsulesmb.app.ops.flash.load_request_config", return_value=object()), \
                mock.patch("timecapsulesmb.app.ops.flash._resolve_flash_target", return_value=target), \
                mock.patch("timecapsulesmb.services.flash.dump_remote_bank", return_value=b"bank"), \
                mock.patch("timecapsulesmb.services.flash.read_footer_slot", return_value=None), \
                mock.patch("timecapsulesmb.services.flash.get_property_int", side_effect=ACPError("timed out")):
            rc = service.run_api_request(
                {"operation": "flash", "params": {"action": "backup", "credentials": {"password": "pw"}}},
                collector.sink,
            )

        self.assertNotEqual(rc, 0)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "remote_error")
        self.assertIn("ACP property cks1 read failed", error["message"])

    def test_flash_work_shows_what_it_waited_for_and_stopped(self) -> None:
        # A DHCPv6 release (README F25) held ACPd's port at a read of the
        # backup, or of the write's verification: the app names both lines
        # itself, by key.
        def read_beside_a_release(*, callbacks, **_kwargs: object):
            world = ReleaseWorld(Release(-5))
            with world.patched():
                settled_read(SshConnection("root@10.0.0.2", "pw", ""), world.acp_read(lambda: 113), callbacks)
            raise FlashAnalysisError("the rest is not run")

        backup = CollectingSink()
        with mock.patch("timecapsulesmb.app.ops.flash.load_request_config", return_value=object()), \
                mock.patch("timecapsulesmb.app.ops.flash._resolve_flash_target", return_value=FLASH_TARGET), \
                mock.patch("timecapsulesmb.app.ops.flash.backup_flash", side_effect=read_beside_a_release):
            service.run_api_request(
                {"operation": "flash", "params": {"action": "backup", "credentials": {"password": "pw"}}}, backup.sink)
        with tempfile.TemporaryDirectory() as tmp:
            plan, manifest = write_plan("patch", follow_up=FollowUp.POWER_CYCLE), {"backup_dir": tmp}
            first = run_flash_write(plan, manifest, {}, write=read_beside_a_release)
            details = self.assert_confirmation(first, "flash.patch_write", {"host": "10.0.0.2", "mode": "patch"})
            write = run_flash_write(
                plan, manifest, {"confirmation_id": details["confirmation_id"]}, write=read_beside_a_release)
        for name, events in (("backup", backup.events), ("write", write.events)):
            with self.subTest(name):
                self.assertEqual([event["message_key"] for event in events if event.get("message_key")],
                                 ["acpd.waiting_for_network", "acpd.stopped_stuck_release"])

    def test_flash_backup_records_the_boot_state_in_telemetry(self) -> None:
        collector = CollectingSink()
        inspection = make_inspection(boot=BootState.HOOK_WAITS_FOR_POWER_CYCLE)
        bundle = SimpleNamespace(manifest={"backup_dir": "/tmp/flash-backup", "banks": []}, inspection=inspection)

        with mock.patch("timecapsulesmb.app.ops.flash.load_request_config", return_value=object()):
            with mock.patch("timecapsulesmb.app.ops.flash._resolve_flash_target", return_value=object()):
                with mock.patch("timecapsulesmb.app.ops.flash.backup_flash", return_value=bundle):
                    rc = service.run_api_request(
                        {"operation": "flash", "params": {"action": "backup", "credentials": {"password": "pw"}}},
                        collector.sink,
                    )

        self.assertEqual(rc, 0)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["boot_state"], "hook_waits_for_power_cycle")
        self.assertEqual(finished["active_bank"], "primary")
        self.assertIs(finished["primary_backup_valid"], True)
        self.assertEqual(finished["primary_login"], inspection.primary.analysis.login.classification)
        self.assertNotIn("active_selection_candidate", finished)

    def test_flash_backup_accepts_request_scoped_password(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values(
            {"TC_HOST": "root@10.0.0.2"},
            file_values={"TC_HOST": "root@10.0.0.2"},
        )
        manifest = {
            "backup_dir": "/tmp/flash-backup",
            "banks": [{"name": "primary"}],
        }
        bundle = SimpleNamespace(manifest=manifest, inspection=make_inspection())

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch(
                "timecapsulesmb.app.ops.flash.require_connection_compatibility",
                return_value=supported_compatibility("netbsd4be_samba4"),
            ):
                with mock.patch("timecapsulesmb.app.ops.flash.backup_flash", return_value=bundle) as backup_mock:
                    rc = service.run_api_request(
                        {
                            "operation": "flash",
                            "params": {"action": "backup", "credentials": {"password": "request-pw"}},
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 0)
        target = backup_mock.call_args.kwargs["target"]
        self.assertEqual(target.connection.password, "request-pw")
        self.assertFalse(config.has_file_value("TC_PASSWORD"))

    def test_flash_backup_reports_unsupported_device_message_to_app(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values(
            {"TC_HOST": "root@10.0.0.2"},
            file_values={"TC_HOST": "root@10.0.0.2"},
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch(
                "timecapsulesmb.app.ops.flash.require_connection_compatibility",
                return_value=supported_compatibility("netbsd6_samba4"),
            ):
                with mock.patch("timecapsulesmb.app.ops.flash.backup_flash") as backup_mock:
                    rc = service.run_api_request(
                        {
                            "operation": "flash",
                            "params": {"action": "backup", "credentials": {"password": "request-pw"}},
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unsupported_device")
        self.assertEqual(error["message"], FLASH_UNSUPPORTED_DEVICE_MESSAGE)
        self.assertIn("https://github.com/jamesyc/TimeCapsuleSMB/issues/160", error["message"])
        # A NetBSD 6 Time Capsule is a supported device; flash just is not offered for it.
        self.assert_neutral_unsupported_device_recovery(error)
        backup_mock.assert_not_called()

    def assert_neutral_unsupported_device_recovery(self, error: dict[str, object]) -> None:
        recovery = error["recovery"]
        self.assertEqual(recovery["localization_key"], "unsupported_device")
        self.assertEqual(recovery["message"], "This operation is not supported on the detected AirPort model or OS.")
        self.assertFalse(any("Forget" in action for action in recovery["actions"]))
        self.assertNotIn("cannot run TimeCapsuleSMB", recovery["message"])

    def test_flash_plan_operation_uses_saved_backup_without_device_config(self) -> None:
        collector = CollectingSink()
        manifest = {
            "backup_dir": "/tmp/flash-backup",
            "flash_plan": {
                "mode": "check_apple",
                "write_requested": False,
                "already_satisfied": True,
                "apple_match": None,
                "apple_matches": [{
                    "bank": "primary",
                    "content": "apple",
                    "match": {
                        "matched": True,
                        "template_source": "catalog",
                        "template_version": "7.8.1",
                        "template_product_id": "116",
                        "template_sha256": "template-sha",
                        "inner_sha256": "inner-sha",
                        "inner_size": 123,
                        "key_id": "key-one",
                        "inner_model": 116,
                        "inner_version": "0x00070801",
                    },
                }],
            },
        }
        bundle = SimpleNamespace(
            manifest=manifest,
            inspection=make_inspection(boot=BootState.UNHOOK_WAITS_FOR_RESTART),
        )

        plan = SimpleNamespace(mode="check_apple", already_satisfied=False, follow_up=FollowUp.NONE, patch_change=None,
                               target_name=None, payload=None)
        with mock.patch("timecapsulesmb.app.ops.flash.plan_flash_from_backup", side_effect=planned_from(bundle, plan)) as plan_mock:
            with mock.patch("timecapsulesmb.app.ops.flash.load_request_config", side_effect=AssertionError("plan should not load device config")):
                rc = service.run_api_request(
                    {
                        "operation": "flash",
                        "params": {
                            "action": "plan",
                            "backup_dir": "/tmp/flash-backup",
                            "mode": "check_apple",
                            "firmware_template": "/Users/someone/Downloads/7.8.1.basebinary",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 0)
        plan_mock.assert_called_once()
        self.assertEqual(plan_mock.call_args.kwargs["operation"], "check_apple")
        self.assertEqual(plan_mock.call_args.kwargs["firmware_template"], Path("/Users/someone/Downloads/7.8.1.basebinary"))
        # Telemetry gets the file's name only.
        self.assertEqual(self._telemetry_client.emit.call_args_list[-1].kwargs["firmware_template"], "7.8.1.basebinary")
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["mode"], "check_apple")
        self.assertFalse(payload["write_requested"])
        self.assertEqual(payload["summary"], "The firmware bank checked matches Apple stock firmware 7.8.1.")
        self.assertEqual(payload["apple_check_outcome"], "complete")
        self.assertEqual(payload["apple_firmware_matches"][0]["match"]["template_version"], "7.8.1")
        self.assertIsNone(payload["firmware_payload"])
        # The plan records the boot state of the backup it planned from.
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["boot_state"], "unhook_waits_for_restart")
        self.assertEqual(finished["active_bank"], "primary")

    def test_a_refused_plan_still_records_the_boot_state(self) -> None:
        inspection = make_inspection(boot=BootState.NOTHING_BOOTABLE)

        def refuse(**kwargs):
            kwargs["on_inspected"](inspection)
            raise FlashAnalysisError(
                "Refusing to patch primary: neither firmware bank passes its checksum",
                code=ErrorCode.FLASH_NO_BOOTABLE_BANK,
            )

        with mock.patch("timecapsulesmb.app.ops.flash.plan_flash_from_backup", side_effect=refuse):
            rc = service.run_api_request(
                {"operation": "flash", "params": {"action": "plan", "backup_dir": "/tmp/flash-backup", "mode": "patch"}},
                CollectingSink().sink,
            )

        self.assertEqual(rc, 1)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["error_code"], "flash_no_bootable_bank")
        self.assertEqual(finished["boot_state"], "nothing_bootable")
        self.assertNotIn("active_bank", finished)

    def test_flash_plan_failure_is_recorded_in_the_saved_backup(self) -> None:
        from tests.flash_fixtures import save_live_login_backup

        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            save_live_login_backup(backup_dir)
            with mock.patch(
                "timecapsulesmb.services.flash.plan_from_operation",
                side_effect=FlashAnalysisError("no candidate firmware bank matches Apple stock firmware"),
            ):
                rc = service.run_api_request(
                    {
                        "operation": "flash",
                        "params": {"action": "plan", "backup_dir": str(backup_dir), "mode": "check_apple"},
                    },
                    collector.sink,
                )
            saved = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        # A refusal with no code of its own is no fault in the request.
        self.assertEqual(error["code"], "operation_failed")
        self.assertEqual(error["message"], "no candidate firmware bank matches Apple stock firmware")
        self.assertEqual(saved["flash_plan_error"], {
            "stage": "plan_flash",
            "message": "no candidate firmware bank matches Apple stock firmware",
        })
        self.assertEqual(saved["operation"], "check_apple")

    def test_flash_plan_refuses_a_version_beside_a_template_file_before_any_download(self) -> None:
        from tests.flash_fixtures import save_live_login_backup

        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backup"
            save_live_login_backup(backup_dir)
            with mock.patch("timecapsulesmb.apple_firmware.http_get") as http_get:
                rc = service.run_api_request(
                    {
                        "operation": "flash",
                        "params": {
                            "action": "plan", "backup_dir": str(backup_dir), "mode": "download_only",
                            "firmware_template": str(Path(tmp) / "TC.basebinary"), "firmware_version": "7.8.1",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "validation_failed")
        self.assertIn("A firmware file and a firmware version cannot both be given", error["message"])
        http_get.assert_not_called()

    def test_flash_plan_payload_promotes_download_payload_and_saved_path(self) -> None:
        payload = contracts.flash_plan_payload({
            "backup_dir": "/tmp/flash-backup",
            "files": {
                "secondary_download_only_basebinary_payload": "/tmp/flash-backup/secondary.download_only.basebinary",
            },
            "flash_plan": {
                "mode": "download_only",
                "target_bank": "secondary",
                "write_requested": False,
                "already_satisfied": False,
                "apple_match": {
                    "matched": False,
                    "template_source": "catalog",
                    "template_version": "7.8.1",
                },
                "payload": {
                    "template_source": "catalog",
                    "template_path": "/Users/example/Library/Application Support/TimeCapsuleSMB/firmware.basebinary",
                    "template_product_id": "116",
                    "template_version": "7.8.1",
                    "template_sha256": "template-sha",
                    "payload_sha256": "payload-sha",
                    "payload_size": 456,
                    "expected_prefix_sha256": "prefix-sha",
                    "expected_prefix_size": 123,
                    "key_id": "key-one",
                    "inner_model": 116,
                    "inner_version": "0x00070801",
                    "inner_payload_size": 123,
                },
            },
        })

        self.assertEqual(payload["summary"], "Apple restore firmware validated (version 7.8.1, product 116).")
        self.assertEqual(payload["firmware_payload"]["payload_sha256"], "payload-sha")
        self.assertEqual(
            payload["firmware_payload_path"],
            "/tmp/flash-backup/secondary.download_only.basebinary",
        )
        self.assertEqual(payload["apple_firmware_match"]["matched"], False)

    def test_flash_plan_payload_reports_multi_bank_apple_check(self) -> None:
        payload = contracts.flash_plan_payload({
            "backup_dir": "/tmp/flash-backup",
            "flash_plan": {
                "mode": "check_apple",
                "target_bank": None,
                "write_requested": False,
                "already_satisfied": True,
                "apple_match": None,
                "apple_matches": [
                    {
                        "bank": "primary",
                        "content": "apple",
                        "match": {
                            "matched": True,
                            "template_source": "catalog",
                            "template_version": "7.8.1",
                        },
                    },
                    {
                        "bank": "secondary",
                        "content": "apple",
                        "match": {
                            "matched": True,
                            "template_source": "catalog",
                            "template_version": "7.8.1",
                        },
                    },
                ],
            },
        })

        self.assertEqual(payload["summary"], "Both firmware banks match Apple stock firmware 7.8.1.")
        self.assertEqual(payload["apple_check_outcome"], "complete")
        self.assertEqual(len(payload["apple_firmware_matches"]), 2)

    def test_a_patch_write_result_names_the_build_only_when_it_replaced_the_firmware(self) -> None:
        def result(**outcome: object) -> dict[str, object]:
            return contracts.flash_write_payload({"backup_dir": "/tmp/flash-backup", "write_outcome": recorded_outcome(
                "patch", VALIDATED_WRITE.without_reboot(FollowUp.POWER_CYCLE), **outcome,
            )})

        cases = [
            ({"patch_change": "replaces_firmware", "firmware": "7.8.1"}, "flash_patch_update_validated", ["7.8.1"]),
            ({"patch_change": "adds_hook", "firmware": "7.8.1"}, "flash_patch_write_validated_power_cycle", []),
            # Without the build's name there is nothing to say it holds.
            ({"patch_change": "replaces_firmware"}, "flash_patch_write_validated_power_cycle", []),
        ]
        for outcome, key, args in cases:
            with self.subTest(outcome=outcome):
                payload = result(**outcome)
                self.assertEqual((payload["summary_key"], payload["summary_args"]), (key, args))

    def test_telemetry_names_a_firmware_file_without_where_it_sits(self) -> None:
        from timecapsulesmb.services.flash import firmware_source_field

        self.assertEqual(firmware_source_field("/Users/someone/Downloads/7.8.1.basebinary"), "7.8.1.basebinary")
        url = "http://apsu.apple.com/data/116/041-91284.20190524.Me3Dr/7.8.1.basebinary"
        self.assertEqual(firmware_source_field(url), url)

    def test_flash_plan_payload_promotes_plan_warnings_as_summaries_the_app_translates(self) -> None:
        from timecapsulesmb.flash_workflow import FORCED_WITHOUT_BACKUPS

        payload = contracts.flash_plan_payload({
            "backup_dir": "/tmp/flash-backup",
            "flash_plan": {
                "mode": "patch",
                "target_bank": "primary",
                "write_requested": True,
                "already_satisfied": False,
                # A warning without its English summary is not shown.
                "warnings": [FORCED_WITHOUT_BACKUPS.fields(), "an English-only warning", {"summary": ""}],
            },
        })

        self.assertEqual(payload["warnings"], [{
            "summary": "Patching is forced even though a firmware bank is not a valid copy.",
            "summary_key": "flash.plan_warning.forced_without_backups",
            "summary_args": [],
        }])

    def test_flash_plan_payload_promotes_generic_download_payload_path(self) -> None:
        payload = contracts.flash_plan_payload({
            "backup_dir": "/tmp/flash-backup",
            "files": {
                "download_only_basebinary_payload": "/tmp/flash-backup/download_only.basebinary",
            },
            "flash_plan": {
                "mode": "download_only",
                "target_bank": None,
                "write_requested": False,
                "already_satisfied": False,
                "payload": {
                    "template_source": "catalog",
                    "template_product_id": "116",
                    "template_version": "7.8.1",
                    "payload_sha256": "payload-sha",
                },
            },
        })

        self.assertEqual(payload["summary"], "Apple restore firmware validated (version 7.8.1, product 116).")
        self.assertEqual(payload["firmware_payload_path"], "/tmp/flash-backup/download_only.basebinary")

    def test_flash_plan_rejects_backup_manifest_used_for_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp)
            (backup_dir / "manifest.json").write_text(json.dumps({
                "write_outcome": {
                    "status": "validated",
                    "mode": "patch",
                    "write_may_have_modified_device": True,
                },
            }))
            collector = CollectingSink()

            rc = service.run_api_request(
                {
                    "operation": "flash",
                    "params": {
                        "action": "plan",
                        "backup_dir": str(backup_dir),
                        "mode": "restore",
                    },
                },
                collector.sink,
            )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "flash_backup_outdated")
        self.assertEqual(error["message"], STALE_BACKUP_AFTER_WRITE_MESSAGE)

    def test_flash_backup_freshness_allows_noop_or_cancelled_write_outcomes(self) -> None:
        for status in ("not_needed", "cancelled"):
            with self.subTest(status=status):
                require_backup_fresh_for_plan({
                    "write_outcome": {
                        "status": status,
                        "write_may_have_modified_device": False,
                    },
                })

    def test_flash_write_requires_confirmation_then_validates_and_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp)
            manifest = {"backup_dir": str(backup_dir)}
            plan = write_plan("patch", follow_up=FollowUp.POWER_CYCLE)
            inspection = make_inspection(boot=BootState.HOOK_WAITS_FOR_POWER_CYCLE)

            first = run_flash_write(plan, manifest, {}, inspection=inspection)

            self.assertEqual(first.rc, 1)
            details = self.assert_confirmation(first, "flash.patch_write", {"host": "10.0.0.2", "mode": "patch"})
            first.validate_mock.assert_not_called()
            first.write_mock.assert_not_called()
            self.assertEqual(self._telemetry_client.emit.call_args_list[-1].kwargs["boot_state"], "hook_waits_for_power_cycle")

            second = run_flash_write(plan, manifest, {"confirmation_id": details["confirmation_id"]}, inspection=inspection)

        self.assertEqual(second.rc, 0)
        second.validate_mock.assert_called_once()
        second.write_mock.assert_called_once()
        second.reboot_mock.assert_not_called()
        payload = self.assert_single_terminal_event(second, "result")["payload"]
        self.assertEqual(payload["write_status"], "validated")
        self.assertTrue(payload["write_validated"])
        self.assertEqual(payload["post_write_action"], "manual_power_cycle")
        self.assertFalse(payload["reboot_requested"])
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["boot_state"], "hook_waits_for_power_cycle")
        self.assertIs(finished["secondary_backup_valid"], True)

    def test_a_patch_that_replaces_the_firmware_asks_with_its_own_confirmation_bound_to_the_build(self) -> None:
        def replacing(version: str, image: str) -> FlashPlan:
            payload = replace(make_payload(expected_prefix=image.encode()), template_version=version)
            return write_plan("patch", follow_up=FollowUp.POWER_CYCLE, patch_change=PatchChange.REPLACES_FIRMWARE,
                              payload=payload)

        with tempfile.TemporaryDirectory() as tmp:
            manifest = {"backup_dir": tmp}
            first = run_flash_write(replacing("7.8.1", "image-781"), manifest, {})

            self.assertEqual(first.rc, 1)
            details = self.assert_confirmation(first, "flash.patch_update_write",
                                               {"firmware": "7.8.1", "host": "10.0.0.2", "mode": "patch"})
            self.assertEqual(
                details["message"],
                "This replaces the firmware in the primary bank with Apple firmware 7.8.1 and adds the boot hook. A "
                "manual power cycle is required after a successful write. Write it to the primary firmware bank on "
                "10.0.0.2?",
            )
            first.write_mock.assert_not_called()

            # Apple published a newer build before the user said yes: the yes was for 7.8.1.
            newer = run_flash_write(replacing("7.8.2", "image-782"), manifest,
                                    {"confirmation_id": details["confirmation_id"]})
            self.assertEqual(newer.rc, 1)
            self.assertEqual(self.assert_confirmation(newer, "flash.patch_update_write",
                                                      {"firmware": "7.8.2"})["message"].count("7.8.2"), 1)
            newer.write_mock.assert_not_called()

            same = run_flash_write(replacing("7.8.1", "image-781"), manifest,
                                   {"confirmation_id": details["confirmation_id"]})
            self.assertEqual(same.rc, 0)
            same.write_mock.assert_called_once()

        # Telemetry says what the write changed and which build it wrote, as the CLI's does.
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["flash_plan_mode"], "patch")
        self.assertEqual(finished["flash_plan_follow_up"], "power_cycle")
        self.assertEqual(finished["flash_patch_change"], "replaces_firmware")
        self.assertEqual(finished["firmware_template_version"], "7.8.1")

    def test_flash_write_reports_a_changed_live_bank_as_an_outdated_backup(self) -> None:
        plan = write_plan("patch", follow_up=FollowUp.POWER_CYCLE)
        changed = FlashAnalysisError(
            "Refusing to write because the live firmware bank changed since the saved backup",
            code=ErrorCode.FLASH_BACKUP_OUTDATED,
        )
        with tempfile.TemporaryDirectory() as tmp:
            manifest = {"backup_dir": tmp}
            first = run_flash_write(plan, manifest, {}, validate=changed)
            details = self.assert_confirmation(first, "flash.patch_write", {"host": "10.0.0.2", "mode": "patch"})
            second = run_flash_write(plan, manifest, {"confirmation_id": details["confirmation_id"]}, validate=changed)

        error = self.assert_single_terminal_event(second, "error")
        self.assertEqual(error["code"], "flash_backup_outdated")
        second.write_mock.assert_not_called()

    def test_a_read_before_the_write_that_fails_over_ssh_says_nothing_was_written(self) -> None:
        plan = write_plan("patch", follow_up=FollowUp.POWER_CYCLE)
        dropped = SshError("ssh command failed with rc=255")
        with tempfile.TemporaryDirectory() as tmp:
            manifest = {"backup_dir": tmp}
            first = run_flash_write(plan, manifest, {}, validate=dropped)
            details = self.assert_confirmation(first, "flash.patch_write", {"host": "10.0.0.2", "mode": "patch"})
            second = run_flash_write(plan, manifest, {"confirmation_id": details["confirmation_id"]}, validate=dropped)

        error = self.assert_single_terminal_event(second, "error")
        self.assertEqual(error["code"], "remote_error")
        self.assertIn("could not be read again before the write, so nothing was written: ssh command failed",
                      error["message"])
        self.assertNotIn("post-write", error["message"])
        second.write_mock.assert_not_called()

    def test_the_read_back_after_the_write_is_its_own_stage(self) -> None:
        # The timeline shows the write, then the read-back; a failure there is the read-back's.
        plan = write_plan("patch", follow_up=FollowUp.POWER_CYCLE)

        def write(**kwargs: object) -> None:
            # write_flash_plan reports the write as it starts, then the read-back.
            kwargs["stage"]("write_primary_bank")  # type: ignore[operator]
            kwargs["stage"]("post_write_validation")  # type: ignore[operator]
            raise FlashAnalysisError("Read-back firmware bank does not hold what was written after ACP write.",
                                     code=ErrorCode.FLASH_WRITE_NOT_VERIFIED)

        with tempfile.TemporaryDirectory() as tmp:
            manifest = {"backup_dir": tmp}
            first = run_flash_write(plan, manifest, {}, write=write)
            details = self.assert_confirmation(first, "flash.patch_write", {"host": "10.0.0.2", "mode": "patch"})
            second = run_flash_write(plan, manifest, {"confirmation_id": details["confirmation_id"]}, write=write)

        stages = [event["stage"] for event in second.events_of_type("stage")]
        self.assertEqual(stages[-3:], ["pre_write_validation", "write_primary_bank", "post_write_validation"])
        self.assertEqual(self.assert_single_terminal_event(second, "error")["code"], "flash_write_not_verified")

    def test_flash_write_reports_an_uncoded_flash_error_as_a_failed_operation(self) -> None:
        plan = write_plan("patch", follow_up=FollowUp.POWER_CYCLE)
        readback = FlashAnalysisError("Flash write readback did not match")
        with tempfile.TemporaryDirectory() as tmp:
            manifest = {"backup_dir": tmp}
            first = run_flash_write(plan, manifest, {}, write=readback)
            details = self.assert_confirmation(first, "flash.patch_write", {"host": "10.0.0.2", "mode": "patch"})
            second = run_flash_write(plan, manifest, {"confirmation_id": details["confirmation_id"]}, write=readback)

        self.assertEqual(self.assert_single_terminal_event(second, "error")["code"], "operation_failed")

    def test_flash_secondary_restore_confirms_its_own_text_and_never_reboots(self) -> None:
        plan, _download, _restore = plan_full_restore(inspect_banks())
        with tempfile.TemporaryDirectory() as tmp:
            manifest = {"backup_dir": tmp}
            params = {"mode": "restore"}

            first = run_flash_write(plan, manifest, params)
            details = self.assert_confirmation(
                first,
                "flash.restore_secondary_write",
                {"host": "10.0.0.2", "target_bank": "secondary", "reboot_after_write": False},
            )
            self.assertIn("backup (secondary) firmware bank on 10.0.0.2 is invalid", details["message"])
            first.write_mock.assert_not_called()
            # The confirmation approves this image: a plan that would write
            # another one (a newer firmware download, say) needs its own.
            assert plan.secondary_refresh is not None
            other_image = replace(plan, secondary_refresh=replace(plan.secondary_refresh, image=b"\x00" * 16))
            stale = run_flash_write(other_image, manifest, {**params, "confirmation_id": details["confirmation_id"]})
            self.assert_confirmation(stale, "flash.restore_secondary_write")
            stale.write_mock.assert_not_called()
            second = run_flash_write(plan, manifest, {**params, "confirmation_id": details["confirmation_id"]})

        self.assertEqual(second.rc, 0)
        second.write_mock.assert_called_once()
        second.reboot_mock.assert_not_called()
        payload = self.assert_single_terminal_event(second, "result")["payload"]
        self.assertEqual(payload["post_write_action"], "none")
        self.assertFalse(payload["reboot_requested"])
        self.assertEqual(payload["summary_key"], "flash_restore_secondary_write_validated")

    def test_an_already_satisfied_write_records_not_needed_without_asking_or_writing(self) -> None:
        # Nothing to write: no confirmation, no device connection, no write,
        # and no restart, which nobody confirmed; the manifest still records
        # what the device needs, as the CLI's does.
        for mode, follow_up, action in (
            ("patch", FollowUp.NONE, "none"),
            ("restore", FollowUp.NONE, "none"),
            ("patch", FollowUp.POWER_CYCLE, "manual_power_cycle"),
            ("restore", FollowUp.RESTART, "manual_reboot"),
        ):
            with self.subTest(mode=mode, follow_up=follow_up), tempfile.TemporaryDirectory() as tmp:
                plan = replace(write_plan(mode, follow_up=follow_up), already_satisfied=True)
                run = run_flash_write(plan, {"backup_dir": tmp}, {})
                saved = json.loads((Path(tmp) / "manifest.json").read_text())

                self.assertEqual(run.rc, 0)
                payload = self.assert_single_terminal_event(run, "result")["payload"]
                self.assertEqual((payload["write_status"], payload["summary_key"]), ("not_needed", "flash_write_not_needed"))
                self.assertEqual(saved["write_outcome"]["status"], "not_needed")
                self.assertFalse(saved["write_outcome"]["write_may_have_modified_device"])
                self.assertEqual((saved["write_outcome"]["post_write_action"], saved["write_outcome"]["reboot_requested"]),
                                 (action, False))
                for called in (run.resolve_mock, run.validate_mock, run.write_mock, run.reboot_mock):
                    called.assert_not_called()

    def test_a_secondary_rewrite_is_summarized_as_one_whatever_the_primary_still_waits_for(self) -> None:
        # The primary was not written: a pending power cycle or restart is the
        # primary's, which the app's post-write notice says, not a restore of it.
        for follow_up, step in ((FollowUp.NONE, False), (FollowUp.POWER_CYCLE, True), (FollowUp.RESTART, True)):
            with self.subTest(follow_up=follow_up.value):
                payload = contracts.flash_write_payload({"backup_dir": "/tmp/b", "write_outcome": recorded_outcome(
                    "restore", VALIDATED_WRITE.without_reboot(follow_up), bank="secondary",
                )})
                self.assertEqual(payload["summary_key"], "flash_restore_secondary_write_validated")
                self.assertEqual(payload["summary"], "Secondary (backup) firmware bank restored and verified.")
                # The app's notice says what the primary still waits for.
                self.assertIs(payload["manual_step_required"], step)

    def test_flash_patch_refused_for_a_bad_secondary_points_the_app_at_restore(self) -> None:
        collector = CollectingSink()
        refusal = FlashAnalysisError("Refusing to patch primary because the secondary (backup) firmware bank ...",
                                     code=ErrorCode.SECONDARY_BANK_INVALID)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("timecapsulesmb.app.ops.flash.plan_flash_from_backup", side_effect=refusal):
                service.run_api_request(
                    {"operation": "flash", "params": {"action": "plan", "backup_dir": tmp, "mode": "patch"}},
                    collector.sink,
                )

        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "secondary_bank_invalid")
        self.assertEqual(error["recovery"]["localization_key"], "flash.secondary_bank_invalid")
        self.assertEqual(error["recovery"]["title"], "Backup firmware bank is damaged")

    def test_flash_secondary_read_disagreement_asks_the_app_for_a_fresh_backup(self) -> None:
        # Our read finds the secondary damaged, ACPd's own read finds it intact.
        refusal = FlashAnalysisError(
            "Refusing to rewrite the secondary bank because the secondary (backup) firmware bank read differently ...",
            code=ErrorCode.SECONDARY_BANK_READ_MISMATCH,
        )
        for action, mode in (("plan", "restore"), ("plan", "patch"), ("write", "restore")):
            with self.subTest(action=action, mode=mode):
                collector = CollectingSink()
                with tempfile.TemporaryDirectory() as tmp:
                    with mock.patch("timecapsulesmb.app.ops.flash.plan_flash_from_backup", side_effect=refusal):
                        with mock.patch("timecapsulesmb.app.ops.flash.write_flash_plan") as write_mock:
                            service.run_api_request(
                                {"operation": "flash", "params": {"action": action, "backup_dir": tmp, "mode": mode}},
                                collector.sink,
                            )
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "secondary_bank_read_mismatch")
                self.assertEqual(error["recovery"]["localization_key"], "flash.secondary_bank_read_mismatch")
                self.assertEqual(error["recovery"]["title"], "Backup firmware bank read inconsistently")
                write_mock.assert_not_called()

    def test_flash_write_payload_patch_over_an_unrestarted_restore_needs_nothing(self) -> None:
        payload = contracts.flash_write_payload({
            "backup_dir": "/tmp/flash-backup",
            "write_outcome": recorded_outcome("patch", VALIDATED_WRITE.without_reboot(FollowUp.NONE)),
        })

        self.assertEqual(payload["summary_key"], "flash_patch_write_validated_running")
        self.assertEqual(payload["summary"], "Flash patch write validated; the device already runs the boot hook.")
        self.assertEqual(payload["post_write_action"], "none")

    def test_flash_write_payload_restore_summary_mentions_manual_reboot_without_reboot_request(self) -> None:
        payload = contracts.flash_write_payload({
            "backup_dir": "/tmp/flash-backup",
            "write_outcome": recorded_outcome("restore", VALIDATED_WRITE.without_reboot(FollowUp.RESTART)),
        })

        self.assertEqual(payload["summary"], "Flash restore write validated; manual reboot required.")

    def test_flash_restore_write_defaults_to_reboot_and_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp)
            manifest = {"backup_dir": str(backup_dir)}
            plan = write_plan("restore", follow_up=FollowUp.RESTART, payload=make_payload())
            params = {
                "action": "write",
                "backup_dir": str(backup_dir),
                "mode": "restore",
            }
            confirmation = run_flash_write(plan, manifest, params)

            self.assertEqual(confirmation.rc, 1)
            # The build restore puts back: after a patch that updated the firmware, the newer one.
            details = self.assert_confirmation(
                confirmation,
                "flash.restore_write",
                {"host": "10.0.0.2", "mode": "restore", "target_bank": "primary", "firmware": "7.8.1"},
            )
            self.assertEqual(
                details["message"],
                "Restore Apple stock firmware 7.8.1 to the primary firmware bank on 10.0.0.2 and reboot after validation?",
            )
            params["confirmation_id"] = self.confirmation_id_for(
                "flash",
                params,
                {
                    "host": "10.0.0.2",
                    "backup_dir": str(backup_dir),
                    "mode": "restore",
                    "target_bank": "primary",
                    "target_sha256": "bank-sha",
                    "reboot_after_write": True,
                    "wait_after_reboot": True,
                },
            )
            collector = run_flash_write(plan, manifest, params)

        self.assertEqual(collector.rc, 0)
        reboot_wait = collector.reboot_mock
        reboot_wait.assert_called_once()
        self.assertEqual(reboot_wait.call_args.args, ("root@10.0.0.2", "pw"))
        self.assertIs(reboot_wait.call_args.kwargs["wait"], True)
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["post_write_action"], "ssh_reboot")
        self.assertTrue(payload["reboot_requested"])
        self.assertTrue(payload["rebooted"])
        self.assertTrue(payload["waited_after_reboot"])
        self.assertEqual(payload["summary"], "Flash restore write validated; device rebooted.")

    def test_a_write_the_device_already_runs_the_result_of_asks_for_no_restart(self) -> None:
        # Patch before the restart a restore waits for, or restore before the
        # power cycle a patch waits for: the flash then holds what the device runs.
        cases = [
            ("patch", "flash.patch_write_running",
             "The device still runs the boot hook, so no power cycle is needed after the write. Patch the primary "
             "firmware bank boot hook on 10.0.0.2?",
             "Flash patch write validated; the device already runs the boot hook."),
            ("restore", "flash.restore_write_running",
             "The device still runs Apple's boot script, so no restart is needed after the write. Restore Apple stock "
             "firmware 7.8.1 to the primary firmware bank on 10.0.0.2?",
             "Flash restore write validated; the device already runs Apple's boot script."),
        ]
        for mode, presentation_id, message, summary in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                backup_dir = Path(tmp)
                manifest = {"backup_dir": str(backup_dir)}
                plan = write_plan(mode, follow_up=FollowUp.NONE, payload=make_payload() if mode == "restore" else None)
                # The app's restore default asks for a reboot; nothing needs one.
                params = {"action": "write", "backup_dir": str(backup_dir), "mode": mode}

                confirmation = run_flash_write(plan, manifest, params)
                self.assertEqual(confirmation.rc, 1)
                details = self.assert_confirmation(confirmation, presentation_id,
                                                   {"host": "10.0.0.2", "mode": mode, "target_bank": "primary"})
                self.assertEqual(details["message"], message)
                self.assertIs(confirmation.resolve_mock.call_args.kwargs["restarts"], False)
                params["confirmation_id"] = self.confirmation_id_for("flash", params, {
                    "host": "10.0.0.2", "backup_dir": str(backup_dir), "mode": mode, "target_bank": "primary",
                    "target_sha256": "bank-sha", "reboot_after_write": False, "wait_after_reboot": False,
                })

                collector = run_flash_write(plan, manifest, params)
                self.assertEqual(collector.rc, 0)
                collector.reboot_mock.assert_not_called()
                payload = self.assert_single_terminal_event(collector, "result")["payload"]
                self.assertEqual(payload["post_write_action"], "none")
                self.assertFalse(payload["reboot_requested"])
                self.assertEqual(payload["summary"], summary)

    def test_flash_restore_write_reports_a_reboot_that_never_started(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp)
            manifest = {"backup_dir": str(backup_dir)}
            plan = write_plan("restore", follow_up=FollowUp.RESTART)
            params: dict[str, object] = {"action": "write", "backup_dir": str(backup_dir), "mode": "restore"}
            params["confirmation_id"] = self.confirmation_id_for(
                "flash",
                params,
                {
                    "host": "10.0.0.2",
                    "backup_dir": str(backup_dir),
                    "mode": "restore",
                    "target_bank": "primary",
                    "target_sha256": "bank-sha",
                    "reboot_after_write": True,
                    "wait_after_reboot": True,
                },
            )
            failure = RebootFlowError("the device did not restart", code="reboot_not_started")
            collector = run_flash_write(plan, manifest, params, reboot=failure)
            saved = json.loads((backup_dir / "manifest.json").read_text())

        self.assertEqual(collector.rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "reboot_not_started")
        self.assertEqual(error["message"], "the device did not restart")
        self.assertEqual(error["recovery"]["localization_key"], "reboot_not_started")
        self.assertEqual(saved["write_outcome"]["post_write_action"], "ssh_reboot")
        self.assertTrue(saved["write_outcome"]["reboot_requested"])
        self.assertFalse(saved["write_outcome"]["rebooted"])

    def test_set_telemetry_operation_updates_bootstrap_preference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bootstrap_path = Path(tmp) / ".bootstrap"
            app_paths = SimpleNamespace(bootstrap_path=bootstrap_path)
            collector = CollectingSink()

            with mock.patch("timecapsulesmb.app.ops.readiness.resolve_app_paths", return_value=app_paths):
                rc = service.run_api_request(
                    {"operation": "set-telemetry", "params": {"enabled": False}},
                    collector.sink,
                )

            self.assertEqual(rc, 0)
            stages = collector.events_of_type("stage")
            self.assertEqual([stage["stage"] for stage in stages], ["resolve_paths", "write_bootstrap"])
            payload = self.assert_single_terminal_event(collector, "result")["payload"]
            self.assertFalse(payload["telemetry_enabled"])
            self.assertEqual(payload["bootstrap_path"], str(bootstrap_path))
            self.assertIn("TELEMETRY=false", bootstrap_path.read_text())

    def test_telemetry_identity_operation_is_not_exposed(self) -> None:
        collector = CollectingSink()

        rc = service.run_api_request({"operation": "telemetry-identity", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unknown_operation")

    def test_version_check_operation_returns_structured_update_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_paths = SimpleNamespace(version_check_cache_path=Path(tmp) / "version-cache.json")
            collector = CollectingSink()
            result = VersionCheckResult(
                should_block=True,
                message="Please update.",
                download_url="https://example.invalid/download",
                local_version_code=20000,
                current_version=20005,
                min_supported_version=20005,
                latest_tag="v2.0.5",
                source="network",
            )

            with mock.patch("timecapsulesmb.app.ops.readiness.resolve_app_paths", return_value=app_paths):
                with mock.patch("timecapsulesmb.app.ops.readiness.check_client_version", return_value=result) as check:
                    rc = service.run_api_request(
                        {"operation": "version-check", "params": {}},
                        collector.sink,
                    )

            self.assertEqual(rc, 0)
            # The app never names a URL or asks the update feed: only the
            # project's own version.json decides whether it may run.
            check.assert_called_once_with(cache_path=app_paths.version_check_cache_path)
            payload = self.assert_single_terminal_event(collector, "result")["payload"]
            self.assertTrue(payload["should_block"])
            self.assertNotIn("update_available", payload)
            self.assertEqual(payload["current_version"], 20005)
            self.assertEqual(payload["latest_tag"], "v2.0.5")
            self.assertEqual(payload["source"], "network")
            self.assertEqual(payload["summary"], "Update required.")

    def test_version_check_payload_reports_a_supported_version_without_naming_updates(self) -> None:
        # version.json is not bumped every release, so its current_version
        # cannot say whether a newer release exists; the update feed does.
        for current_version in (20005, 20000):
            with self.subTest(current_version=current_version):
                payload = contracts.version_check_payload(
                    VersionCheckResult(
                        should_block=False,
                        local_version_code=20000,
                        current_version=current_version,
                        min_supported_version=19999,
                        source="network",
                    )
                )

                self.assertFalse(payload["should_block"])
                self.assertNotIn("update_available", payload)
                self.assertEqual(payload["summary_key"], "version_supported")
                self.assertEqual(payload["summary"], "This version of TimeCapsuleSMB is supported.")

    def test_version_check_payload_preserves_unavailable_summary(self) -> None:
        payload = contracts.version_check_payload(
            VersionCheckResult(
                should_block=False,
                local_version_code=20000,
                current_version=None,
                min_supported_version=None,
                source="unavailable",
            )
        )

        self.assertFalse(payload["should_block"])
        self.assertEqual(payload["summary"], "Version metadata is unavailable.")

    def test_version_check_operation_rejects_a_url(self) -> None:
        # The app's custom version URL setting is gone; a request naming one
        # fails loudly instead of being ignored.
        collector = CollectingSink()

        rc = service.run_api_request(
            {"operation": "version-check", "params": {"url": "https://example.invalid/version.json"}},
            collector.sink,
        )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unknown_param")
        self.assertEqual(error["message"], "unknown parameter for version-check: url")

    def test_missing_params_defaults_to_empty_object(self) -> None:
        collector = CollectingSink()

        rc = service.run_api_request({"operation": "capabilities"}, collector.sink)

        self.assertEqual(rc, 0)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertEqual(result["operation"], "capabilities")

    def test_missing_operation_emits_invalid_request_error(self) -> None:
        collector = CollectingSink()

        rc = service.run_api_request({"params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["operation"], "api")
        self.assertEqual(error["code"], "invalid_request")
        self.assertEqual(error["recovery"]["localization_key"], "invalid_request")
        self.assertTrue(error["recovery"]["retryable"])

    def test_unknown_and_retired_operations_emit_error_without_result(self) -> None:
        for operation in ("nope", "repair-xattrs"):
            with self.subTest(operation=operation):
                collector = CollectingSink()

                rc = service.run_api_request({"operation": operation, "params": {}}, collector.sink)

                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "unknown_operation")
                self.assertEqual(error["recovery"]["localization_key"], "unknown_operation")

    def run_with_api_telemetry(self, request: dict[str, object], handlers: dict[str, object]) -> tuple[int, CollectingSink]:
        collector = CollectingSink()
        with mock.patch.dict(service.OPERATIONS, handlers):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request(request, collector.sink)
        return rc, collector

    def test_misspelled_param_is_rejected_before_the_operation_runs_and_recorded(self) -> None:
        handler = mock.Mock()

        rc, collector = self.run_with_api_telemetry(
            {"operation": "fsck", "params": {"no_reboot": True, "no_wiat": True, "volumee": "dk2"}},
            {"fsck": handler},
        )

        self.assertEqual(rc, 1)
        handler.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["operation"], "fsck")
        self.assertEqual(error["code"], "unknown_param")
        self.assertEqual(error["message"], "unknown parameters for fsck: no_wiat, volumee")
        self.assertIn("no_wait", error["debug"]["accepted_params"])
        self.assertIn("config", error["debug"]["accepted_params"])
        self.assertEqual(error["recovery"]["localization_key"], "unknown_param")
        self.assertFalse(error["recovery"]["retryable"])
        self.assertIn("If “Helper path” is set in “Settings”, clear it.", error["recovery"]["actions"])
        # A started and a finished event, like any other failed operation.
        self.assertEqual([call.kwargs["phase"] for call in self._telemetry_client.emit.call_args_list], ["started", "finished"])
        finished = self._telemetry_client.emit.call_args_list[1].kwargs
        self.assertEqual(finished["operation"], "fsck")
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["error"], "unknown parameters for fsck: no_wiat, volumee")
        self.assertEqual(finished["details"], {"unknown_params": ["no_wiat", "volumee"]})

    def test_finished_telemetry_carries_the_error_code_the_app_was_sent(self) -> None:
        def raising(exc: BaseException):
            def handler(_params, context):
                context.stage("run_fsck")
                raise exc
            return handler

        cases = (
            ("operation error", raising(service.AppOperationError("Disk did not mount.", code="deploy_disk_not_mounted")),
             {"volume": "Data"}, "deploy_disk_not_mounted", "failure"),
            ("config error", raising(ConfigError("TC_HOST is missing.")), {"volume": "Data"}, "config_error", "failure"),
            ("transport error", raising(SshError("Connection reset by 10.0.0.2 port 22")), {"volume": "Data"},
             "remote_error", "failure"),
            ("cancel", raising(KeyboardInterrupt()), {"volume": "Data"}, "cancelled", "cancelled"),
            ("system exit", raising(SystemExit("fsck stopped early")), {"volume": "Data"}, "operation_failed", "failure"),
            ("unexpected error", raising(RuntimeError("boom")), {"volume": "Data"}, "operation_failed", "failure"),
            ("unknown param", mock.Mock(), {"volumee": "Data"}, "unknown_param", "failure"),
        )
        for label, handler, params, code, result in cases:
            with self.subTest(label):
                self._telemetry_client.emit.reset_mock()
                _rc, collector = self.run_with_api_telemetry({"operation": "fsck", "params": params}, {"fsck": handler})

                error = self.assert_single_terminal_event(collector, "error")
                finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                self.assertEqual(error["code"], code)
                self.assertEqual(finished["result"], result)
                self.assertEqual(finished["error_code"], code)

    def test_finished_telemetry_has_no_error_code_without_an_error_event(self) -> None:
        for ok in (True, False):
            with self.subTest(ok=ok):
                self._telemetry_client.emit.reset_mock()
                rc, collector = self.run_with_api_telemetry(
                    {"operation": "fsck", "params": {"volume": "Data"}},
                    {"fsck": lambda _params, _context, ok=ok: service.OperationResult(ok, {"error": "fsck status 8"})},
                )

                self.assertEqual(rc, 0 if ok else 1)
                self.assert_single_terminal_event(collector, "result")
                self.assertIsNone(self._telemetry_client.emit.call_args_list[-1].kwargs.get("error_code"))

    def test_rejected_param_values_never_reach_telemetry(self) -> None:
        handler = mock.Mock()

        rc, _collector = self.run_with_api_telemetry(
            {"operation": "uninstall", "params": {"no_reboot": True, "credentails": {"password": "hunter2"}}},
            {"uninstall": handler},
        )

        self.assertEqual(rc, 1)
        handler.assert_not_called()
        self.assertEqual(self._telemetry_client.emit.call_count, 2)
        finished = self._telemetry_client.emit.call_args_list[1].kwargs
        self.assertEqual(finished["details"], {"unknown_params": ["credentails"]})
        self.assertNotIn("hunter2", repr(self._telemetry_client.emit.call_args_list))

    def test_rejected_request_for_an_operation_without_telemetry_records_nothing(self) -> None:
        for request in (
            {"operation": "reachability", "params": {"ssh_hots": "10.0.0.2"}},
            {"operation": "set-ssh", "params": {"action": "status", "no_wiat": True}},
        ):
            with self.subTest(operation=request["operation"]):
                self._telemetry_factory.reset_mock()
                self._telemetry_client.reset_mock()
                handler = mock.Mock()

                rc, collector = self.run_with_api_telemetry(request, {str(request["operation"]): handler})

                self.assertEqual(rc, 1)
                handler.assert_not_called()
                self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "unknown_param")
                self._telemetry_factory.assert_not_called()
                self._telemetry_client.emit.assert_not_called()

    def test_operation_without_own_params_still_takes_the_shared_request_params(self) -> None:
        collector = CollectingSink()
        handler = mock.Mock(return_value=service.OperationResult(True, {"summary": "ok"}))
        params = {
            "config": "/tmp/tcapsule.env",
            "credentials": {"password": "pw"},
            "password": "pw",
            "confirmation_id": "abc",
            "confirmation": {"id": "abc"},
        }

        with mock.patch.dict(service.OPERATIONS, {"validate-install": handler}):
            rc = service.run_api_request({"operation": "validate-install", "params": params}, collector.sink)

        self.assertEqual(rc, 0)
        handler.assert_called_once()
        self.assertEqual(handler.call_args.args[0], params)

    def test_operation_rejects_a_param_only_another_operation_takes(self) -> None:
        collector = CollectingSink()
        handler = mock.Mock()

        with mock.patch.dict(service.OPERATIONS, {"uninstall": handler}):
            rc = service.run_api_request({"operation": "uninstall", "params": {"volume": "dk2"}}, collector.sink)

        self.assertEqual(rc, 1)
        handler.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unknown_param")
        self.assertEqual(error["message"], "unknown parameter for uninstall: volume")

    def run_with_recorded_keep_awake(self, operation: str, handler) -> tuple[int, list[str]]:
        """Run one operation; the timeline interleaves keep-awake and sink events."""
        timeline: list[str] = []

        @contextmanager
        def recording_keep_awake():
            timeline.append("awake")
            try:
                yield
            finally:
                timeline.append("released")

        def recording_handler(params, context):
            timeline.append("handler")
            return handler(params, context)

        sink = EventSink(lambda event: timeline.append(str(event.to_jsonable()["type"])))
        with mock.patch.dict(service.OPERATIONS, {operation: recording_handler}):
            with mock.patch("timecapsulesmb.app.service.keep_system_awake", recording_keep_awake):
                with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                    with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                        with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                            rc = service.run_api_request({"operation": operation, "params": {}}, sink)
        return rc, timeline

    def test_long_device_operation_keeps_the_mac_awake_only_while_its_handler_runs(self) -> None:
        rc, timeline = self.run_with_recorded_keep_awake(
            "deploy",
            lambda _params, _context: service.OperationResult(True, {"summary": "ok"}),
        )

        self.assertEqual(rc, 0)
        self.assertEqual(timeline, ["awake", "handler", "released", "result"])

    def test_quick_operation_does_not_keep_the_mac_awake(self) -> None:
        rc, timeline = self.run_with_recorded_keep_awake(
            "discover",
            lambda _params, _context: service.OperationResult(True, {"summary": "ok"}),
        )

        self.assertEqual(rc, 0)
        self.assertEqual(timeline, ["handler", "result"])

    def test_keep_awake_is_released_before_a_confirmation_request_is_reported(self) -> None:
        def ask_for_confirmation(params, _context):
            raise service.AppConfirmationRequired(build_confirmation(
                operation="deploy",
                params=params,
                title="Confirm deploy",
                message="Deploy and reboot?",
                action_title="Deploy",
                risk="reboot",
                summary="Deploy",
                context={},
                presentation_id="deploy.reboot",
            ))

        rc, timeline = self.run_with_recorded_keep_awake("deploy", ask_for_confirmation)

        self.assertEqual(rc, 1)
        self.assertEqual(timeline, ["awake", "handler", "released", "error"])

    def test_keep_awake_is_released_before_an_unexpected_failure_is_reported(self) -> None:
        def crash(_params, _context):
            raise RuntimeError("connection reset")

        rc, timeline = self.run_with_recorded_keep_awake("deploy", crash)

        self.assertEqual(rc, 1)
        self.assertEqual(timeline, ["awake", "handler", "released", "error"])

    def test_request_param_fixture_matches_the_operation_specs(self) -> None:
        from tests.fixtures import operation_params

        self.assertEqual(operation_params.FIXTURE_PATH.read_text(), operation_params.render())

    def test_non_object_params_emits_invalid_request_error(self) -> None:
        collector = CollectingSink()

        rc = service.run_api_request({"operation": "capabilities", "params": []}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "invalid_request")

    def test_dispatcher_maps_recoverable_and_unexpected_error_states(self) -> None:
        cases = (
            ("config-error", ConfigError("bad config"), "config_error"),
            ("transport-error", TransportError("remote failed"), "remote_error"),
            ("cannot-fork", SshCannotForkError("sh: Cannot fork"), "device_cannot_start_programs"),
            ("unexpected-error", RuntimeError("boom"), "operation_failed"),
            # A device error keeps the cause it names, and only that.
            ("uncoded-device-error", DeviceError("device said no"), "operation_failed"),
            ("coded-device-error", StorageDeviceError("Apple ACPd is broken", code="acpd_broken"), "acpd_broken"),
        )
        for operation, exception, code in cases:
            with self.subTest(code=code):
                collector = CollectingSink()

                def fail(_params, _context, exc=exception):
                    raise exc

                with mock.patch.dict(service.OPERATIONS, {operation: fail}):
                    rc = service.run_api_request({"operation": operation, "params": {}}, collector.sink)

                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code)
                self.assertIn("recovery", error)

    def test_dispatcher_maps_ssh_timeout_to_slow_device_recovery_without_rewriting_telemetry(self) -> None:
        collector = CollectingSink()
        timeout = "Timed out waiting for ssh command to finish: /bin/sh -c 'wc -c < /mnt/Flash/.manager.sh.tmp'"

        def fail(_params, context):
            context.stage("upload_boot_files")
            context.update_fields(device_model="TimeCapsule6,113", device_syap="113")
            raise SshCommandTimeout(timeout)

        with mock.patch.dict(service.OPERATIONS, {"deploy": fail}):
            rc = service.run_api_request({"operation": "deploy", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "remote_error")
        self.assertEqual(error["message"], timeout)
        self.assertEqual(error["recovery"]["title"], "Device did not answer in time")
        # The reboot stays first; this Mac's connection is the last step.
        self.assertEqual(error["recovery"]["actions"][0], "Reboot the device.")
        self.assertIn("check the network connection to the device", error["recovery"]["actions"][-1])
        expected_message = ssh_timeout_slow_device_message("Time Capsule 3rd generation")
        self.assertEqual(error["recovery"]["message"], expected_message)
        self.assertEqual(error["recovery"]["localization_key"], "remote_error.ssh_timeout_slow_device")
        self.assertEqual(error["recovery"]["localization_values"], {"device_name": "Time Capsule 3rd generation"})
        self.assertEqual(error["recovery"]["action_ids"], ["run_checkup"])
        telemetry_error = self._telemetry_client.emit.call_args_list[-1].kwargs["error"]
        self.assertIn(timeout, telemetry_error)
        self.assertIn("stage=upload_boot_files", telemetry_error)
        self._telemetry_urlopen.assert_not_called()

    def run_failing(self, raise_error, *, wifi_client: bool | None = None, connection: SshConnection | None = None):
        """A deploy that fails with raise_error(); `wifi_client` is what its
        preflight recorded (None: nothing recorded)."""
        collector = CollectingSink()

        def fail(_params, context):
            context.stage("upload_smbd")
            context.connection = connection
            context.update_fields(device_model="TimeCapsule6,116", device_syap="116", wifi_client=wifi_client)
            raise raise_error()

        with mock.patch.dict(service.OPERATIONS, {"deploy": fail}):
            rc = service.run_api_request({"operation": "deploy", "params": {}}, collector.sink)
        self.assertEqual(rc, 1)
        return self.assert_single_terminal_event(collector, "error"), self._telemetry_client.emit.call_args_list[-1].kwargs

    def test_dispatcher_names_the_wifi_link_for_an_ssh_timeout_on_a_wifi_device(self) -> None:
        timeout = "Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt"
        error, finished = self.run_failing(lambda: SshCommandTimeout(timeout), wifi_client=True)
        self.assertEqual(error["code"], "wifi_link_slow")
        # The helper's own text stays as the diagnostic line.
        self.assertEqual(error["message"], timeout)
        self.assertEqual(error["recovery"]["localization_key"], "wifi_link_slow")
        self.assertEqual(error["recovery"]["title"], "The device did not answer in time over Wi-Fi")
        self.assertIn("A slow Wi-Fi link can cause this.", error["recovery"]["message"])
        self.assertNotIn("run_checkup", error["recovery"]["action_ids"])
        self.assertEqual(finished["error_code"], "wifi_link_slow")
        self.assertIs(finished["wifi_client"], True)

    def test_dispatcher_says_that_the_mac_left_before_it_blames_the_wifi(self) -> None:
        # A lost connection, on a device on Wi-Fi: once this Mac is elsewhere,
        # that is why, whatever the work was.
        lan = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        connection = SshConnection("root@10.0.0.2", "pw", "", home=HomeNetwork("aa:00:00:00:00:01"))
        for router, code in (("bb:00:00:00:00:09", "device_off_network"), ("aa:00:00:00:00:01", "wifi_link_slow")):
            with self.subTest(router=router), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place",
                               return_value=NetworkPlace(lan, (Router("en0", "10.0.0.1", router),))):
                error, finished = self.run_failing(
                    lambda: SshCommandTimeout("Timed out waiting for ssh command to finish: ps"), wifi_client=True, connection=connection)
                self.assertEqual((error["code"], error["recovery"]["localization_key"], finished["error_code"]), (code, code, code))
                if code == "device_off_network":
                    self.assertFalse([step for step in error["recovery"]["actions"] if "nplug" in step or "eboot" in step])

    def test_dispatcher_keeps_the_slow_device_advice_for_a_cabled_device(self) -> None:
        error, finished = self.run_failing(lambda: SshCommandTimeout("Timed out waiting for ssh command to finish: ps"),
                                           wifi_client=False)
        self.assertEqual(error["code"], "remote_error")
        self.assertEqual(error["recovery"]["localization_key"], "remote_error.ssh_timeout_slow_device")
        self.assertIs(finished["wifi_client"], False)

    def test_dispatcher_gives_a_connect_timeout_the_timeout_cards(self) -> None:
        # ssh's ConnectTimeout ran out: the device did not answer in time, so
        # the reboot comes first, or the Wi-Fi card on a device on Wi-Fi.
        line = "ssh: connect to host 10.0.0.2 port 22: Operation timed out"
        for wifi, key in ((False, "remote_error.ssh_timeout_slow_device"), (True, "wifi_link_slow")):
            with self.subTest(wifi_client=wifi):
                error, _finished = self.run_failing(
                    lambda: SshConnectTimeout(f"Timed out connecting to the device over SSH: {line}"), wifi_client=wifi,
                )
                self.assertEqual(error["recovery"]["localization_key"], key)
                self.assertIn(line, error["message"])

    def test_dispatcher_gives_a_wrapped_timeout_the_timeout_cards(self) -> None:
        # A step wrapped the timeout without naming a cause (code remote_error),
        # as a probe that did not answer is: the timeout's cards, not "The
        # device reported an error".
        def wrapped():
            timeout = SshCommandTimeout("Timed out waiting for ssh command to finish: uname")
            error = AppOperationError(str(timeout), code="remote_error")
            error.__cause__ = timeout
            return error

        for wifi, key in ((False, "remote_error.ssh_timeout_slow_device"), (True, "wifi_link_slow")):
            with self.subTest(wifi_client=wifi):
                error, _finished = self.run_failing(wrapped, wifi_client=wifi)
                self.assertEqual(error["recovery"]["localization_key"], key)

    def test_dispatcher_keeps_the_card_of_a_cause_found_while_handling_a_timeout(self) -> None:
        def verdict():
            # Raised while handling the timeout, as raise_if_acpd_silent does:
            # the timeout is its context.
            error = AppOperationError("A disk on the device has stopped responding.", code="disk_not_responding")
            error.__context__ = SshCommandTimeout("Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt")
            return error

        error, _finished = self.run_failing(verdict, wifi_client=True)
        self.assertEqual(error["code"], "disk_not_responding")
        self.assertEqual(error["recovery"]["localization_key"], "disk_not_responding")

    def test_dispatcher_names_the_wifi_link_for_a_payload_upload_timeout(self) -> None:
        for wifi, code in ((True, "wifi_link_slow"), (False, "payload_upload_timeout")):
            with self.subTest(wifi_client=wifi):
                error, finished = self.run_failing(
                    lambda: AppOperationError("Copying the SMB payload timed out.", code="payload_upload_timeout"),
                    wifi_client=wifi,
                )
                self.assertEqual(error["code"], code)
                self.assertEqual(error["recovery"]["localization_key"],
                                 "wifi_link_slow" if wifi else "deploy.payload_upload_timeout")
                self.assertEqual(finished["error_code"], code)

    def test_dispatcher_keeps_the_slow_device_advice_when_nothing_recorded_the_link(self) -> None:
        # No preflight listing finished: the device is not read again after
        # the timeout, and the reboot-first card stays.
        connection = SshConnection("root@10.0.0.2", "pw", "")
        with mock.patch("timecapsulesmb.device.acpd.read_processes") as look:
            error, _finished = self.run_failing(
                lambda: SshCommandTimeout("Timed out waiting for ssh command to finish: ps"), connection=connection,
            )
        look.assert_not_called()
        self.assertEqual(error["code"], "remote_error")
        self.assertEqual(error["recovery"]["localization_key"], "remote_error.ssh_timeout_slow_device")

    def test_dispatcher_gives_a_connection_this_mac_dropped_its_own_code_over_the_stages_advice(self) -> None:
        collector = CollectingSink()
        message = f"{LOCAL_NETWORK_FILTERED_MESSAGE} (ssh: connect to host 10.0.0.2 port 22: Bad file descriptor)"

        def fail(_params, context):
            # This stage has its own remote_error advice, about the device.
            context.stage("verify_runtime_reboot")
            raise SshLocalNetworkFilteredError(message)

        with mock.patch.dict(service.OPERATIONS, {"deploy": fail}):
            rc = service.run_api_request({"operation": "deploy", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual((error["code"], error["message"]), ("local_network_filtered", message))
        self.assert_local_network_filtered_recovery(error)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["error_code"], "local_network_filtered")
        self.assertIn("Bad file descriptor", finished["error"])

    def test_local_client_failures_do_not_get_device_or_filter_recovery(self) -> None:
        from timecapsulesmb.transport.errors import SshClientConfigError, ssh_signal_error
        import signal

        for failure in (SshClientConfigError("Upgrade OpenSSH"), ssh_signal_error(signal.SIGKILL)):
            with self.subTest(failure=failure):
                collector = CollectingSink()

                def fail(_params, context):
                    context.stage("verify_runtime_reboot")
                    raise failure

                with mock.patch.dict(service.OPERATIONS, {"deploy": fail}):
                    rc = service.run_api_request({"operation": "deploy", "params": {}}, collector.sink)
                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "ssh_client_failed")
                self.assertEqual(error["message"], str(failure))
                recovery = error["recovery"]
                self.assertEqual(recovery["localization_key"], "ssh_client_failed")
                self.assertEqual(recovery["title"], "SSH on this Mac failed")
                # A fault on this Mac: no step points at the device or a network filter.
                steps = " ".join(recovery["actions"])
                self.assertNotIn("unplug", steps.lower())
                self.assertNotIn("VPN", steps)
                self.assertNotIn("reboot", recovery["message"].lower())
                self.assertNotIn("VPN", recovery["message"])
                finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                self.assertEqual(finished["error_code"], "ssh_client_failed")

    def assert_local_network_filtered_recovery(self, error: dict[str, object]) -> None:
        recovery = error["recovery"]
        self.assertEqual(recovery["localization_key"], "local_network_filtered")
        self.assertEqual(recovery["title"], "Connection blocked on this Mac")
        self.assertEqual(recovery["message"], LOCAL_NETWORK_FILTERED_MESSAGE)
        # No step: the filtering app may be a VPN the user cannot turn off.
        self.assertEqual((recovery["actions"], recovery["action_ids"]), ([], []))
        self.assertTrue(recovery["retryable"])

    def test_dispatcher_includes_traceback_for_unexpected_errors(self) -> None:
        collector = CollectingSink()

        def fail(_params, _context):
            raise RuntimeError("boom")

        with mock.patch.dict(service.OPERATIONS, {"boom": fail}):
            rc = service.run_api_request({"operation": "boom", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "operation_failed")
        self.assertIn("Traceback", error["debug"]["traceback"])
        self.assertIn("RuntimeError: boom", error["debug"]["traceback"])

    def test_dispatcher_failure_event_includes_collected_redacted_debug_without_telemetry(self) -> None:
        collector = CollectingSink()

        def fail(_params, context):
            context.stage("verify_runtime_reboot")
            context.config = AppConfig.from_values({"TC_PASSWORD": "known-secret"})
            context.connection = SshConnection("root@10.0.0.2", "known-secret", "")
            context.add_debug_fields(remote_manager_log_tail="login failed with known-secret")
            context.record_execution_measurement("probe", detail="retried known-secret")
            raise AppOperationError(
                "Runtime verification failed.",
                code="remote_error",
                debug={"cause": "command rejected known-secret"},
            )

        with mock.patch.dict(service.OPERATIONS, {"deploy": fail}):
            with mock.patch("timecapsulesmb.app.service._should_emit_api_telemetry", return_value=False):
                rc = service.run_api_request({"operation": "deploy", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        self._telemetry_factory.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["message"], "Runtime verification failed.")
        self.assertEqual(error["code"], "remote_error")
        self.assertEqual(error["debug"]["stage"], "verify_runtime_reboot")
        self.assertIn("<redacted>", error["debug"]["cause"])
        self.assertIn("<redacted>", error["debug"]["remote_manager_log_tail"])
        self.assertIn("execution", error["debug"])
        self.assertNotIn("known-secret", json.dumps(error["debug"]))

    def test_dispatcher_unsuccessful_result_includes_collected_redacted_debug(self) -> None:
        collector = CollectingSink()

        def fail(_params, context):
            context.stage("run_fsck")
            context.config = AppConfig.from_values({"TC_PASSWORD": "known-secret"})
            context.add_debug_fields(fsck_log="device rejected known-secret")
            return service.OperationResult(False, {"error": "Disk repair exited with fsck status 8"})

        with mock.patch.dict(service.OPERATIONS, {"fsck": fail}):
            with mock.patch("timecapsulesmb.app.service._should_emit_api_telemetry", return_value=False):
                rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertFalse(result["ok"])
        self.assertEqual(result["debug"]["stage"], "run_fsck")
        self.assertIn("<redacted>", result["debug"]["fsck_log"])
        self.assertIn("execution", result["debug"])
        self.assertNotIn("known-secret", json.dumps(result["debug"]))

    def test_dispatcher_emits_api_operation_telemetry(self) -> None:
        collector = CollectingSink()

        def run_fsck(params, context):
            context.stage("run_fsck")
            return service.OperationResult(True, {
                "device": "/dev/dk2",
                "mountpoint": "/Volumes/Data",
                "returncode": 0,
                "reboot_requested": True,
                "waited": True,
                "verified": True,
            })

        with mock.patch.dict(service.OPERATIONS, {"fsck": run_fsck}):
            with mock.patch.dict(os.environ, {"TCAPSULE_CLIENT": "macos_gui"}, clear=False):
                with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                    with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                        with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                            rc = service.run_api_request(
                                {
                                    "operation": "fsck",
                                    "params": {
                                        "volume": "Data",
                                        "dry_run": False,
                                        "no_reboot": False,
                                        "no_wait": False,
                                        "mount_wait": 30,
                                    },
                                },
                                collector.sink,
                            )

        self.assertEqual(rc, 0)
        self.assertEqual(self._telemetry_client.emit.call_count, 2)
        started = self._telemetry_client.emit.call_args_list[0]
        finished = self._telemetry_client.emit.call_args_list[1]
        self.assertEqual(started.args, ("fsck_started",))
        self.assertEqual(started.kwargs["operation"], "fsck")
        self.assertEqual(started.kwargs["phase"], "started")
        self.assertEqual(started.kwargs["entrypoint"], "api")
        self.assertEqual(started.kwargs["client"], "macos_gui")
        self.assertEqual(started.kwargs["options"], {
            "dry_run": False,
            "mount_wait": 30,
            "no_reboot": False,
            "no_wait": False,
        })
        self.assertEqual(finished.args, ("fsck_finished",))
        self.assertEqual(finished.kwargs["phase"], "finished")
        self.assertEqual(finished.kwargs["operation_id"], started.kwargs["operation_id"])
        self.assertEqual(finished.kwargs["result"], "success")
        self.assertEqual(finished.kwargs["stage"], "run_fsck")
        self.assertEqual(finished.kwargs["risk"], "destructive")
        self.assertEqual(finished.kwargs["details"]["volume"], "Data")
        self.assertEqual(finished.kwargs["details"]["fsck_device"], "/dev/dk2")
        self.assertEqual(finished.kwargs["details"]["fsck_mountpoint"], "/Volumes/Data")
        self.assertEqual(finished.kwargs["details"]["returncode"], 0)
        self.assertTrue(finished.kwargs["details"]["reboot_requested"])
        self.assertTrue(finished.kwargs["details"]["waited"])
        self.assertTrue(finished.kwargs["details"]["verified"])

    def test_dispatcher_defaults_api_telemetry_client_when_environment_is_unset(self) -> None:
        collector = CollectingSink()

        def run_fsck(_params, context):
            context.stage("run_fsck")
            return service.OperationResult(True, {"returncode": 0, "summary": "Disk repair completed with fsck."})

        with mock.patch.dict(service.OPERATIONS, {"fsck": run_fsck}):
            with mock.patch.dict(os.environ, {"TCAPSULE_CLIENT": ""}, clear=False):
                with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                    with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                        with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                            rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 0)
        started = self._telemetry_client.emit.call_args_list[0]
        self.assertEqual(started.kwargs["entrypoint"], "api")
        self.assertEqual(started.kwargs["client"], "api")

    def test_dispatcher_emits_cancelled_telemetry_on_keyboard_interrupt(self) -> None:
        collector = CollectingSink()

        def run_fsck(_params, context):
            context.stage("run_fsck")
            raise KeyboardInterrupt

        with mock.patch.dict(service.OPERATIONS, {"fsck": run_fsck}):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 130)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "cancelled")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "cancelled")
        self.assertEqual(finished["stage"], "run_fsck")
        self.assertIn("Cancelled by user", finished["error"])

    def _run_disconnecting(self, operation: str, run, *, break_on: str) -> tuple[int, list[dict[str, object]]]:
        """Run `run` as `operation` through an app whose pipe breaks at the first
        event of type `break_on`, or at `stage` events naming that stage."""
        delivered: list[dict[str, object]] = []

        def emit(event: AppEvent) -> None:
            data = event.to_jsonable()
            if data["type"] == break_on or data.get("stage") == break_on:
                raise BrokenPipeError(32, "Broken pipe")
            delivered.append(data)

        with mock.patch.dict(service.OPERATIONS, {operation: run}):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": operation, "params": {}}, EventSink(emit))
        return rc, delivered

    @pytest.mark.unlisted_stages
    def test_lost_app_stops_where_the_cancel_button_would_have(self) -> None:
        # Each case: the operation, its stages, the event the pipe breaks at,
        # the stages that still run, and where it stops. Stages the app cannot
        # cancel run to the next one it can: a Flash write reaches its flush,
        # a firmware write is read back before a restore's reboot.
        cases = (
            # Deploy's install window runs to its end, its checks included.
            ("deploy", ("migrate_xattrs_copy", "replace_software", "check_flash_capacity", "upload_payload",
                        "verify_payload_upload", "flush_payload_upload", "reboot", "wait_for_reboot_down"),
             "log", ("migrate_xattrs_copy", "replace_software", "check_flash_capacity", "upload_payload",
                     "verify_payload_upload", "flush_payload_upload", "reboot"), "wait_for_reboot_down",
             "migrate_xattrs_copy"),
            ("deploy", ("migrate_xattrs_cleanup", "install_runtime_config", "enable_boot", "flush_boot_hook", "reboot",
                        "wait_for_reboot_down", "post_reboot_activation"),
             "log", ("migrate_xattrs_cleanup", "install_runtime_config", "enable_boot", "flush_boot_hook", "reboot"),
             "wait_for_reboot_down", "migrate_xattrs_cleanup"),
            ("flash", ("write_primary_bank", "post_write_validation", "reboot", "wait_for_reboot_down"),
             "log", ("write_primary_bank", "post_write_validation", "reboot"), "wait_for_reboot_down", "write_primary_bank"),
            ("flash", ("write_secondary_bank", "post_write_validation", "load_config"),
             "log", ("write_secondary_bank", "post_write_validation"), "load_config", "write_secondary_bank"),
            # A stage without a policy can be cancelled in the app.
            ("deploy", ("migrate_xattrs_copy", "unlisted_stage"),
             "log", ("migrate_xattrs_copy",), "unlisted_stage", "migrate_xattrs_copy"),
            # The pipe breaks at a stage event: the stage that was running then
            # is the one the app was lost during.
            ("deploy", ("migrate_xattrs_copy", "replace_software", "wait_for_reboot_down"),
             "replace_software", ("migrate_xattrs_copy", "replace_software"), "wait_for_reboot_down", "migrate_xattrs_copy"),
            # Lost during a stage the app could cancel: the operation stops
            # before the next stage even when that one cannot be cancelled,
            # as Cancel would have; deploy's install window never opens.
            ("deploy", ("check_disk_space", "pre_upload_actions", "migrate_xattrs_copy"),
             "log", ("check_disk_space",), "pre_upload_actions", "check_disk_space"),
            ("deploy", ("check_disk_space", "pre_upload_actions", "migrate_xattrs_copy"),
             "pre_upload_actions", ("check_disk_space",), "pre_upload_actions", "check_disk_space"),
        )
        for operation, stages, break_on, ran, stopped_before, during in cases:
            with self.subTest(operation=operation, during=during, break_on=break_on):
                self._telemetry_client.emit.reset_mock()
                reached: list[str] = []

                def run(_params, context, stages=stages):
                    for stage in stages:
                        context.stage(stage)
                        reached.append(stage)
                        context.log(f"{stage} done")
                    return service.OperationResult(True, {})

                rc, delivered = self._run_disconnecting(operation, run, break_on=break_on)

                self.assertEqual(rc, 130)
                self.assertEqual(tuple(reached), ran)
                # Nothing reaches the app after the pipe broke.
                self.assertEqual([event["type"] for event in delivered],
                                 ["stage"] if break_on == "log" else ["stage", "log"])
                finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                self.assertEqual(finished["phase"], "finished")
                self.assertEqual(finished["result"], "cancelled")
                self.assertEqual(finished["error_code"], "client_disconnected")
                self.assertEqual(finished["details"], {"stopped_before_stage": stopped_before,
                                                       "disconnected_during_stage": during})

    def test_lost_app_during_stages_that_cannot_be_cancelled_lets_the_operation_finish(self) -> None:
        def run_deploy(_params, context):
            for stage in ("enable_boot", "flush_boot_hook"):
                context.stage(stage)
                context.log(f"{stage} done")
                context.to_operation_callbacks().stop_if_disconnected()
            return service.OperationResult(True, {"summary": "Deployment completed."})

        rc, _delivered = self._run_disconnecting("deploy", run_deploy, break_on="log")

        self.assertEqual(rc, 0)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "success")

    def test_lost_app_ends_a_long_wait_at_its_next_checkpoint(self) -> None:
        polls: list[int] = []

        def run_deploy(_params, context):
            context.stage("wait_for_previous_migration")
            callbacks = context.to_operation_callbacks()
            for attempt in range(3):
                polls.append(attempt)
                context.log("still waiting")
                callbacks.stop_if_disconnected()
            return service.OperationResult(True, {})

        rc, _delivered = self._run_disconnecting("deploy", run_deploy, break_on="log")

        self.assertEqual(rc, 130)
        self.assertEqual(polls, [0])
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["error_code"], "client_disconnected")
        # It stopped inside the wait, not before a stage.
        self.assertEqual(finished["details"], {"disconnected_during_stage": "wait_for_previous_migration"})

    def test_lost_app_before_any_stage_reports_no_stage_names(self) -> None:
        def run_deploy(_params, context):
            context.log("starting")
            context.to_operation_callbacks().stop_if_disconnected()
            return service.OperationResult(True, {})

        rc, _delivered = self._run_disconnecting("deploy", run_deploy, break_on="log")

        self.assertEqual(rc, 130)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertIsNone(finished["details"])

    def test_lost_app_still_gets_finished_telemetry_for_every_outcome(self) -> None:
        def succeed(_params, context):
            context.stage("run_fsck")
            return service.OperationResult(True, {"summary": "Disk repair completed."})

        def fail(_params, context):
            context.stage("run_fsck")
            raise AppOperationError("fsck failed", code="operation_failed")

        def interrupt(_params, context):
            context.stage("run_fsck")
            raise KeyboardInterrupt

        cases = (
            ("result", succeed, 0, "success"),
            ("error", fail, 1, "failure"),
            ("error", interrupt, 130, "cancelled"),
        )
        for break_on, run, expected_rc, expected_result in cases:
            with self.subTest(break_on=break_on, result=expected_result):
                self._telemetry_client.emit.reset_mock()
                rc, _delivered = self._run_disconnecting("fsck", run, break_on=break_on)
                self.assertEqual(rc, expected_rc)
                finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                self.assertEqual(finished["phase"], "finished")
                self.assertEqual(finished["result"], expected_result)

    def test_event_sink_copies_share_the_app_connection(self) -> None:
        attempts: list[str] = []
        lost: list[bool] = []

        def emit(event: AppEvent) -> None:
            attempts.append(event.type)
            raise BrokenPipeError(32, "Broken pipe")

        sink = EventSink(emit, client=AppClient(on_disconnect=lambda: lost.append(True)))
        copy = sink.with_request_id("request")
        copy.log("deploy", "first")
        sink.log("deploy", "second")
        copy.log("deploy", "third")

        self.assertIs(copy.client, sink.client)
        self.assertTrue(sink.client.disconnected)
        self.assertEqual(attempts, ["log"])
        self.assertEqual(lost, [True])

    def test_event_sink_lets_other_write_errors_through(self) -> None:
        def emit(_event: AppEvent) -> None:
            raise OSError(28, "No space left on device")

        sink = EventSink(emit)
        with self.assertRaises(OSError):
            sink.log("deploy", "message")
        self.assertFalse(sink.client.disconnected)

    def test_helper_stream_writes_one_event_at_a_time_from_two_threads(self) -> None:
        # Deploy's migration progress poller sends events from its own thread.
        class Stream:
            def __init__(self) -> None:
                self.pending: str | None = None
                self.lines: list[str] = []
                self.interleaved = 0

            def write(self, text: str) -> None:
                if self.pending is not None:
                    self.interleaved += 1
                self.pending = text
                time.sleep(0.0005)

            def flush(self) -> None:
                if self.pending is not None:
                    self.lines.append(self.pending)
                self.pending = None

        stream = Stream()
        sink = helper._sink_for_stream(stream)

        def send(name: str) -> None:
            for index in range(200):
                sink.progress("deploy", "migrate_xattrs_copy", entries=index, sender=name)

        threads = [threading.Thread(target=send, args=(name,)) for name in ("poller", "main")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(stream.interleaved, 0)
        events = [json.loads(line) for line in stream.lines]
        self.assertEqual(len(events), 400)
        for name in ("poller", "main"):
            self.assertEqual([event["entries"] for event in events if event["sender"] == name], list(range(200)))

    def test_discarded_output_swallows_later_writes(self) -> None:
        saved = [os.dup(1), os.dup(2)]

        def restore() -> None:
            for fd, copy in zip((1, 2), saved):
                os.dup2(copy, fd)
                os.close(copy)

        self.addCleanup(restore)
        read_end, write_end = os.pipe()
        os.dup2(write_end, 1)
        os.close(write_end)
        os.close(read_end)
        with self.assertRaises(BrokenPipeError):
            os.write(1, b"x")
        helper._discard_output()
        self.assertEqual(os.write(1, b"event\n"), 6)
        self.assertEqual(os.write(2, b"warning\n"), 8)

    def test_dispatcher_emits_failure_telemetry_on_system_exit(self) -> None:
        collector = CollectingSink()

        def run_fsck(_params, context):
            context.stage("run_fsck")
            raise SystemExit("Disk repair stopped early during fsck")

        with mock.patch.dict(service.OPERATIONS, {"fsck": run_fsck}):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "operation_failed")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["stage"], "run_fsck")
        self.assertIn("Disk repair stopped early during fsck", finished["error"])

    def test_deploy_rejects_removed_nbns_option_before_device_access(self) -> None:
        for value in (False, True):
            with self.subTest(value=value):
                collector = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.deploy.load_request_config") as load_config:
                    rc = service.run_api_request(
                        {"operation": "deploy", "params": {"nbns_enabled": value}}, collector.sink,
                    )
                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "validation_failed")
                self.assertEqual(error["recovery"]["title"], "The install could not start")
                self.assertIn("always enabled", error["message"])
                load_config.assert_not_called()

    def test_dispatcher_emits_app_operation_finish_fields_in_telemetry(self) -> None:
        collector = CollectingSink()

        def run_deploy(_params, context):
            context.stage("verify_runtime_reboot")
            context.update_fields(
                device_family="netbsd6_samba4",
                device_os_version="NetBSD 6.0 (earmv4)",
                device_model="TimeCapsule8,119",
                device_syap="119",
                reboot_was_attempted=True,
                device_came_back_after_reboot=True,
            )
            return service.OperationResult(True, contracts.deploy_result_payload(
                payload_dir="/Volumes/dk2/.samba4",
                rebooted=True,
                reboot_requested=True,
                waited=True,
                verified=True,
                payload_family="netbsd6_samba4",
            ))

        with mock.patch.dict(service.OPERATIONS, {"deploy": run_deploy}):
            with mock.patch.dict(os.environ, {"TCAPSULE_CLIENT": "macos_gui"}, clear=False):
                with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                    with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                        with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({"TC_CONFIGURE_ID": "cfg-1"})):
                            rc = service.run_api_request(
                                {"operation": "deploy", "params": {}},
                                collector.sink,
                            )

        self.assertEqual(rc, 0)
        self.assertNotIn("nbns_enabled", self._telemetry_factory.call_args.kwargs)
        finished = self._telemetry_client.emit.call_args_list[1].kwargs
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["stage"], "verify_runtime_reboot")
        self.assertEqual(finished["device_family"], "netbsd6_samba4")
        self.assertEqual(finished["device_os_version"], "NetBSD 6.0 (earmv4)")
        self.assertEqual(finished["device_model"], "TimeCapsule8,119")
        self.assertEqual(finished["device_syap"], "119")
        self.assertNotIn("nbns_enabled", finished)
        self.assertEqual(finished["reboot_was_attempted"], True)
        self.assertEqual(finished["device_came_back_after_reboot"], True)
        self.assertEqual(finished["details"]["payload_family"], "netbsd6_samba4")
        self.assertEqual(finished["details"]["rebooted"], True)
        self.assertEqual(finished["details"]["verified"], True)

    def test_dispatcher_emits_flash_operation_details_in_telemetry(self) -> None:
        collector = CollectingSink()

        def run_flash(_params, context):
            context.stage("post_write_validation")
            context.update_fields(
                flash_action="write",
                flash_mode="restore",
                target_bank="primary",
                reboot_after_write=True,
                wait_after_reboot=True,
            )
            return service.OperationResult(True, contracts.flash_write_payload({
                "backup_dir": "/tmp/flash-backup",
                "write_outcome": recorded_outcome(
                    "restore", VALIDATED_WRITE.reboot_requested(wait=True).rebooted(), bank="primary",
                    device="/dev/rflash0.raw",
                ),
            }))

        with mock.patch.dict(service.OPERATIONS, {"flash": run_flash}):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request(
                            {
                                "operation": "flash",
                                "params": {
                                    "action": "write",
                                    "mode": "restore",
                                    "backup_dir": "/tmp/flash-backup",
                                    "wait_after_reboot": True,
                                },
                            },
                            collector.sink,
                        )

        self.assertEqual(rc, 0)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["stage"], "post_write_validation")
        self.assertEqual(finished["details"]["flash_action"], "write")
        self.assertEqual(finished["details"]["flash_mode"], "restore")
        self.assertTrue(finished["details"]["backup_dir_provided"])
        self.assertEqual(finished["details"]["write_status"], "validated")
        self.assertEqual(finished["details"]["after_write"], "rebooted")
        self.assertTrue(finished["details"]["write_validated"])
        self.assertEqual(finished["details"]["target_bank"], "primary")
        self.assertTrue(finished["details"]["reboot_requested"])
        self.assertTrue(finished["details"]["waited_after_reboot"])

    def test_dispatcher_emits_confirmation_required_telemetry(self) -> None:
        collector = CollectingSink()

        def run_fsck(params, context):
            context.stage("select_fsck_volume")
            raise service.AppConfirmationRequired(build_confirmation(
                operation="fsck",
                params=params,
                title="Confirm fsck",
                message="Run fsck on the selected HFS volume and reboot the device?",
                action_title="Run fsck",
                risk="destructive",
                summary="Filesystem check and repair",
                context={"volume": params.get("volume")},
                presentation_id="fsck.reboot",
                presentation_values={"volume": params.get("volume")},
            ))

        with mock.patch.dict(service.OPERATIONS, {"fsck": run_fsck}):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request(
                            {"operation": "fsck", "params": {"volume": "Data"}},
                            collector.sink,
                        )

        self.assertEqual(rc, 1)
        self.assertEqual(self._telemetry_client.emit.call_count, 2)
        finished_kwargs = self._telemetry_client.emit.call_args_list[1].kwargs
        self.assertEqual(finished_kwargs["result"], "confirmation_required")
        self.assertIsNone(finished_kwargs["error"])
        self.assertEqual(finished_kwargs["risk"], "destructive")
        self.assertEqual(finished_kwargs["details"]["presentation_id"], "fsck.reboot")
        self.assertEqual(finished_kwargs["details"]["presentation_values"]["volume"], "Data")

    def test_dispatcher_does_not_emit_readiness_operation_telemetry(self) -> None:
        collector = CollectingSink()
        self._telemetry_factory.reset_mock()

        rc = service.run_api_request({"operation": "capabilities", "params": {}}, collector.sink)

        self.assertEqual(rc, 0)
        self._telemetry_factory.assert_not_called()

    def test_app_api_telemetry_tests_do_not_open_network_connections(self) -> None:
        collector = CollectingSink()

        def run_fsck(_params, context):
            context.stage("run_fsck")
            return service.OperationResult(True, {"returncode": 0, "summary": "Disk repair completed with fsck."})

        with mock.patch.dict(service.OPERATIONS, {"fsck": run_fsck}):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 0)
        self._telemetry_factory.assert_called_once()
        self.assertEqual(self._telemetry_client.emit.call_count, 2)
        self._telemetry_urlopen.assert_not_called()

    def test_dispatcher_failure_telemetry_uses_app_operation_context(self) -> None:
        collector = CollectingSink()

        def run_fsck(_params, context):
            context.stage("read_mast")
            context.config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
            context.connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
            context.add_debug_fields(mast_candidates=[{"volume": "Data"}])
            raise service.AppOperationError("No writable MaSt volumes were found.", code="remote_error")

        with mock.patch.dict(service.OPERATIONS, {"fsck": run_fsck}):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        telemetry_error = self._telemetry_client.emit.call_args_list[-1].kwargs["error"]
        self.assertIn("No writable MaSt volumes were found.", telemetry_error)
        self.assertIn("Debug context:", telemetry_error)
        self.assertIn("command=fsck", telemetry_error)
        self.assertIn("stage=read_mast", telemetry_error)
        self.assertIn("host=root@10.0.0.2", telemetry_error)
        self.assertIn("TC_HOST=root@10.0.0.2", telemetry_error)
        self.assertIn("mast_candidates=[{volume:Data}]", telemetry_error)
        self.assertNotIn("TC_PASSWORD=pw", telemetry_error)

    def test_dispatcher_unsuccessful_result_telemetry_uses_app_operation_context(self) -> None:
        collector = CollectingSink()

        def run_fsck(_params, context):
            context.stage("run_fsck")
            context.config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
            context.connection = SshConnection("root@10.0.0.2", "pw", "")
            return service.OperationResult(False, {"error": "Disk repair exited with fsck status 8"})

        with mock.patch.dict(service.OPERATIONS, {"fsck": run_fsck}):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertFalse(result["ok"])
        self.assertNotIn("Debug context:", result["payload"]["error"])
        telemetry_error = self._telemetry_client.emit.call_args_list[-1].kwargs["error"]
        self.assertIn("Disk repair exited with fsck status 8", telemetry_error)
        self.assertIn("Debug context:", telemetry_error)
        self.assertIn("command=fsck", telemetry_error)
        self.assertIn("stage=run_fsck", telemetry_error)
        self.assertNotIn("TC_PASSWORD=pw", telemetry_error)

    def test_discover_operation_returns_snapshot_payload(self) -> None:
        collector = CollectingSink()
        snapshot = BonjourDiscoverySnapshot(
            instances=[BonjourServiceInstance("_airport._tcp.local.", "TC", "TC._airport._tcp.local.")],
            resolved=[
                BonjourResolvedService(
                    name="TC",
                    hostname="tc.local.",
                    service_type="_airport._tcp.local.",
                    port=5009,
                    ipv4=("169.254.44.9", "10.0.0.2"),
                    properties={"syAP": "119"},
                    fullname="TC._airport._tcp.local.",
                )
            ],
        )

        with mock.patch(
            "timecapsulesmb.app.ops.discovery.discover_snapshot_detailed",
            return_value=(snapshot, SimpleNamespace()),
        ):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": "discover", "params": {"timeout": 6.0}}, collector.sink)

        self.assertEqual(rc, 0)
        result = collector.events_of_type("result")[0]
        self.assertEqual(result["payload"]["resolved"][0]["name"], "TC")
        self.assertEqual(result["payload"]["resolved"][0]["ipv4"], ["169.254.44.9", "10.0.0.2"])
        self.assertEqual(result["payload"]["devices"][0]["name"], "TC")
        self.assertEqual(result["payload"]["devices"][0]["host"], "10.0.0.2")
        self.assertEqual(result["payload"]["devices"][0]["ssh_host"], "root@10.0.0.2")
        # The app reads ssh_host; the IPv4-only hints it never read are gone.
        self.assertNotIn("preferred_ipv4", result["payload"]["devices"][0])
        self.assertNotIn("link_local_only", result["payload"]["devices"][0])
        self.assertEqual(result["payload"]["devices"][0]["selected_record"]["fullname"], "TC._airport._tcp.local.")
        self.assertEqual(result["payload"]["schema_version"], 1)
        self.assertEqual(result["payload"]["counts"], {"instances": 1, "resolved": 1, "devices": 1})
        self.assertEqual(result["payload"]["summary"], "Discovered 1 device.")
        self.assertEqual(self._telemetry_client.emit.call_count, 2)
        started = self._telemetry_client.emit.call_args_list[0].kwargs
        finished = self._telemetry_client.emit.call_args_list[1].kwargs
        self.assertEqual(started["operation"], "discover")
        self.assertEqual(started["entrypoint"], "api")
        self.assertEqual(started["options"], {"timeout": 6.0})
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["stage"], "bonjour_discovery")
        self.assertEqual(finished["discovery_instance_count"], 1)
        self.assertEqual(finished["discovery_resolved_count"], 1)
        self.assertEqual(finished["discovery_device_count"], 1)
        self.assertNotIn("discovery_unsupported_syaps", finished)
        self.assertEqual(finished["details"]["instance_count"], 1)
        self.assertEqual(finished["details"]["resolved_count"], 1)
        self.assertEqual(finished["details"]["device_count"], 1)

    def test_discover_operation_exposes_deduped_devices_separately_from_raw_services(self) -> None:
        collector = CollectingSink()
        raw_records = [
            BonjourResolvedService(
                name=name,
                hostname=f"{name.lower()}.local.",
                service_type=service_type,
                port=5009,
                ipv4=ipv4,
                properties={"syAP": syap},
                fullname=f"{name}.{service_type}",
            )
            for name, ipv4, syap in (
                ("James", ("169.254.155.207", "192.168.1.217"), "119"),
                ("Office", ("10.0.0.9",), "116"),
            )
            for service_type in (
                "_adisk._tcp.local.",
                "_airport._tcp.local.",
                "_device-info._tcp.local.",
                "_smb._tcp.local.",
            )
        ]
        snapshot = BonjourDiscoverySnapshot(instances=[], resolved=raw_records)

        with mock.patch(
            "timecapsulesmb.app.ops.discovery.discover_snapshot_detailed",
            return_value=(snapshot, SimpleNamespace()),
        ):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": "discover", "params": {"timeout": 6.0}}, collector.sink)

        self.assertEqual(rc, 0)
        payload = collector.events_of_type("result")[0]["payload"]
        self.assertEqual(payload["counts"], {"instances": 0, "resolved": 8, "devices": 2})
        self.assertEqual([device["name"] for device in payload["devices"]], ["James", "Office"])
        self.assertEqual(payload["devices"][0]["host"], "192.168.1.217")
        self.assertEqual(payload["devices"][0]["selected_record"]["service_type"], "_airport._tcp.local.")

    def test_discover_marks_whether_each_device_model_is_supported(self) -> None:
        collector = CollectingSink()
        snapshot = BonjourDiscoverySnapshot(
            instances=[],
            resolved=[
                BonjourResolvedService(
                    name=name,
                    hostname=f"{name.lower()}.local.",
                    service_type="_airport._tcp.local.",
                    port=5009,
                    ipv4=(ip,),
                    properties=properties,
                    fullname=f"{name}._airport._tcp.local.",
                )
                for name, ip, properties in (
                    ("Capsule", "10.0.0.2", {"syAP": "119"}),
                    ("Express", "10.0.0.3", {"syAP": "115"}),
                    ("Unknown", "10.0.0.4", {}),
                )
            ],
        )

        with mock.patch(
            "timecapsulesmb.app.ops.discovery.discover_snapshot_detailed",
            return_value=(snapshot, SimpleNamespace()),
        ):
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request({"operation": "discover", "params": {"timeout": 6.0}}, collector.sink)

        self.assertEqual(rc, 0)
        devices = collector.events_of_type("result")[0]["payload"]["devices"]
        self.assertEqual(
            {device["name"]: device["supported_model"] for device in devices},
            {"Capsule": True, "Express": False, "Unknown": None},
        )
        # The picker stops on the Express before configure, so discovery telemetry
        # is where its advertised code is recorded.
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(self._telemetry_client.emit.call_args_list[-1].args[0], "discover_finished")
        self.assertEqual(finished["discovery_unsupported_syaps"], ["115"])

    def test_discover_rejects_invalid_timeout_values(self) -> None:
        for timeout in ("bad", "nan", -1, True):
            with self.subTest(timeout=timeout):
                collector = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.discovery.discover_snapshot_detailed") as discover:
                    with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                        with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                            with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                                rc = service.run_api_request(
                                    {"operation": "discover", "params": {"timeout": timeout}},
                                    collector.sink,
                                )

                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "discovery_timeout_too_short")
                self.assertEqual(error["recovery"]["title"], "Request validation failed")
                discover.assert_not_called()

    def test_discover_accepts_numeric_timeout_string(self) -> None:
        collector = CollectingSink()
        snapshot = BonjourDiscoverySnapshot(instances=[], resolved=[])

        with mock.patch(
            "timecapsulesmb.app.ops.discovery.discover_snapshot_detailed",
            return_value=(snapshot, SimpleNamespace()),
        ) as discover:
            with mock.patch("timecapsulesmb.app.service.resolve_app_paths", return_value=SimpleNamespace(bootstrap_path=Path("/tmp/bootstrap"))):
                with mock.patch("timecapsulesmb.app.service.ensure_install_id"):
                    with mock.patch("timecapsulesmb.app.service.load_optional_env_config", return_value=AppConfig.from_values({})):
                        rc = service.run_api_request(
                            {"operation": "discover", "params": {"timeout": "5.5"}},
                            collector.sink,
                        )

        self.assertEqual(rc, 0)
        discover.assert_called_once_with(timeout=5.5)

    def test_configure_returns_confirmed_hardware_identity_and_rejects_a_different_record(self) -> None:
        from dataclasses import replace
        base = probed_state()
        state = replace(base, probe_result=replace(base.probe_result, airport_mac="02:aa:bb:cc:dd:ee"))
        for advertised in ("02-AA-BB-CC-DD-EE", "02:aa:bb:cc:dd:ff"):
            with self.subTest(advertised=advertised), tempfile.TemporaryDirectory() as tmp:
                collector = CollectingSink()
                path = Path(tmp) / ".env"
                params = {"config": str(path), "password": "pw", "selected_record": {
                    "name": "Office", "hostname": "office.local", "service_type": "_airport._tcp.local.",
                    "ipv4": ["10.0.0.2"], "properties": {"waMA": advertised},
                }}
                with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=state):
                    rc = service.run_api_request({"operation": "configure", "params": params}, collector.sink)
                if advertised == "02:aa:bb:cc:dd:ff":
                    self.assertEqual(rc, 1)
                    self.assertFalse(path.exists())
                    self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "device_identity_mismatch")
                else:
                    self.assertEqual(rc, 0)
                    self.assertEqual(self.assert_single_terminal_event(collector, "result")["payload"]["airport_mac"], "02:aa:bb:cc:dd:ee")
                    # Saved for commands that look for the device after DHCP moves it.
                    self.assertIn("TC_AIRPORT_MAC=02:aa:bb:cc:dd:ee", path.read_text())

    def test_configure_telemetry_says_how_a_changed_address_was_found(self) -> None:
        for source, recorded in (("name", "name"), ("mac", "mac"), ("guess", None), (None, None)):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as tmp:
                self._telemetry_client.emit.reset_mock()
                params = {"config": str(Path(tmp) / ".env"), "host": "root@10.0.0.2", "password": "pw"}
                if source is not None:
                    params["address_source"] = source
                with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                    rc = service.run_api_request({"operation": "configure", "params": params}, CollectingSink().sink)
                self.assertEqual(rc, 0)
                finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                self.assertEqual(finished.get("address_source"), recorded)

    def test_configure_telemetry_says_where_the_syap_came_from(self) -> None:
        # The device's own ACP reading, or, when it gave none, the selected
        # record the host came from.
        from dataclasses import replace
        base = probed_state()
        no_identity = replace(
            base,
            probe_result=replace(base.probe_result, airport_model=None, airport_syap=None),
            compatibility=replace(base.compatibility, syap_candidates=(), model_candidates=()),
        )
        record = {
            "name": "Office", "hostname": "office.local", "service_type": "_airport._tcp.local.",
            "ipv4": ["10.0.0.2"], "properties": {"syAP": "119"},
        }
        for target, state, source in (
            ({"host": "root@10.0.0.2"}, base, "probed"),
            ({"selected_record": record}, no_identity, "selected_record"),
        ):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as tmp:
                self._telemetry_client.emit.reset_mock()
                params = {"config": str(Path(tmp) / ".env"), "password": "pw", **target}
                with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=state):
                    rc = service.run_api_request({"operation": "configure", "params": params}, CollectingSink().sink)
                self.assertEqual(rc, 0)
                finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                self.assertEqual(finished["device_syap"], "119")
                self.assertEqual(finished["device_syap_source"], source)

    def run_configure_for_a_saved_device(self, airport_mac: object, reading: AirportAcpReading):
        """Configure as the profile editor sends it: with the profile's saved MAC."""
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            params = {"config": str(path), "host": "root@10.0.0.2", "password": "pw", "airport_mac": airport_mac}
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading) as read, \
                    mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=LocateResult("not_found")), \
                    mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight") as enable, \
                    mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state",
                               return_value=probed_state()) as probe:
                rc = service.run_api_request({"operation": "configure", "params": params}, collector.sink)
            written = path.exists()
        return SimpleNamespace(rc=rc, collector=collector, read=read, enable=enable, probe=probe, written=written)

    def test_configure_of_a_saved_device_leaves_another_airport_alone(self) -> None:
        # The household's other AirPort took the address and shares the password:
        # ACP must not turn SSH on there and reboot it.
        other = AirportAcpReading(password_matches=True, airport_mac="02:aa:bb:cc:dd:ff")
        run = self.run_configure_for_a_saved_device("02:aa:bb:cc:dd:ee", other)

        self.assertEqual(run.rc, 1)
        self.assertEqual(self.assert_single_terminal_event(run.collector, "error")["code"], "device_identity_mismatch")
        run.read.assert_called_once_with("root@10.0.0.2", "pw", attempts=1)
        run.enable.assert_not_called()
        run.probe.assert_not_called()
        self.assertFalse(run.written)

    def test_configure_refuses_a_malformed_saved_mac(self) -> None:
        run = self.run_configure_for_a_saved_device("not-a-mac", AirportAcpReading(password_matches=True))

        self.assertEqual(run.rc, 1)
        self.assertEqual(self.assert_single_terminal_event(run.collector, "error")["code"], "validation_failed")
        run.read.assert_not_called()
        run.probe.assert_not_called()

    def run_configure_of_an_unmatched_device(self, saved_airport_macs: object, reading: AirportAcpReading):
        """Configure as Add Device sends it for a device it matched to no saved one."""
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            params = {"config": str(path), "host": "root@10.0.0.2", "password": "pw",
                      "saved_airport_macs": saved_airport_macs}
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading) as read, \
                    mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight") as enable, \
                    mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state",
                               return_value=probed_state()) as probe:
                rc = service.run_api_request({"operation": "configure", "params": params}, collector.sink)
            written = path.exists()
        return SimpleNamespace(rc=rc, collector=collector, read=read, enable=enable, probe=probe, written=written)

    def test_configure_stops_at_a_saved_airport_and_tells_the_app_which(self) -> None:
        saved = AirportAcpReading(password_matches=True, airport_mac="02:aa:bb:cc:dd:ee")
        run = self.run_configure_of_an_unmatched_device(["02:00:00:00:00:99", "02-AA-BB-CC-DD-EE"], saved)

        self.assertEqual(run.rc, 1)
        error = self.assert_single_terminal_event(run.collector, "error")
        self.assertEqual(error["code"], "device_already_saved")
        self.assertEqual(error["details"], {"airport_mac": "02:aa:bb:cc:dd:ee"})
        run.enable.assert_not_called()
        run.probe.assert_not_called()
        self.assertFalse(run.written)

    def test_a_stop_at_a_saved_airport_is_told_apart_by_its_code(self) -> None:
        # The server takes only success, failure, cancelled and
        # confirmation_required, and refuses a batch with any other result.
        def stopped(_params: dict[str, object], _context: object) -> object:
            raise AppOperationError("This AirPort is already saved.", code=ErrorCode.DEVICE_ALREADY_SAVED,
                                    details={"airport_mac": "02:aa:bb:cc:dd:ee"})

        rc, collector = self.run_with_api_telemetry(
            {"operation": "configure", "params": {"host": "root@10.0.0.2", "password": "pw"}},
            {"configure": stopped},
        )

        self.assertEqual(rc, 1)
        self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "device_already_saved")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["phase"], "finished")
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["error_code"], "device_already_saved")

    def test_configure_adds_an_airport_that_is_not_saved(self) -> None:
        other = AirportAcpReading(password_matches=True, airport_mac="02:aa:bb:cc:dd:ff")
        run = self.run_configure_of_an_unmatched_device(["02:aa:bb:cc:dd:ee"], other)

        self.assertEqual(run.rc, 0)
        self.assert_single_terminal_event(run.collector, "result")
        self.assertTrue(run.written)

    def test_configure_refuses_malformed_saved_macs(self) -> None:
        for saved in ("02:aa:bb:cc:dd:ee", ["not-a-mac"], [7]):
            with self.subTest(saved=saved):
                run = self.run_configure_of_an_unmatched_device(saved, AirportAcpReading(password_matches=True))

                self.assertEqual(run.rc, 1)
                self.assertEqual(self.assert_single_terminal_event(run.collector, "error")["code"], "validation_failed")
                run.read.assert_not_called()
                run.probe.assert_not_called()

    def test_configure_refuses_a_password_ssh_accepts_but_the_device_rejects(self) -> None:
        # SSH checks only 8 characters; the app reports the device's syPW
        # mismatch as the AirPort password being rejected and saves nothing.
        collector = CollectingSink()
        compare = acp_password_answer(False)
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                    rc = service.run_api_request(
                        {"operation": "configure",
                         "params": {"config": str(config_path), "host": "root@10.0.0.2", "password": "goodpw-typo"}},
                        collector.sink,
                    )
            self.assertFalse(config_path.exists())

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertEqual(error["message"], "The AirPort admin password did not work.")
        self.assertEqual(error["recovery"]["action_ids"], ["replace_password"])
        self.assertEqual(compare.call_args.args[1], "goodpw-typo")
        self.assertNotIn("goodpw-typo", json.dumps(collector.events))

    def test_configure_of_a_device_whose_acpd_quit_says_so_and_saves_nothing(self) -> None:
        collector = CollectingSink()
        quit_listing = "  107 1 15 S 0 select 0:00.32 sshd\ntcapsule-ps: end\n"
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()), \
                    mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=quit_listing):
                rc = service.run_api_request(
                    {"operation": "configure",
                     "params": {"config": str(config_path), "host": "root@10.0.0.2", "password": "goodpw"}},
                    collector.sink,
                )
            self.assertFalse(config_path.exists())

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "acpd_quit")
        self.assertIn("has quit", error["message"])
        recovery = error["recovery"]
        self.assertEqual(recovery["localization_key"], "configure.acpd_quit")
        self.assertIn("then try again", recovery["actions"][1])

    def test_configure_writes_env_without_persisting_or_leaking_password_by_default(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                        },
                    },
                    collector.sink,
                )

            self.assertEqual(rc, 0)
            self.assertIn("TC_HOST=root@10.0.0.2", config_path.read_text())
            self.assertNotIn("TC_PASSWORD=goodpw", config_path.read_text())
            self.assertEqual(parse_env_file(config_path)["TC_PASSWORD"], "")
            self.assertIn("TC_DEBUG_LOGGING=false", config_path.read_text())
            serialized_events = json.dumps(collector.events)
            self.assertNotIn("goodpw", serialized_events)

    def test_configure_rejects_link_local_host_before_writing_env(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch(
                "timecapsulesmb.app.ops.configure.probe_connection_state",
                side_effect=AssertionError("link-local host should fail before probing"),
            ):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@169.254.189.7",
                            "password": "goodpw",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "validation_failed")
        self.assertIn("Device SSH target host must not be a link-local address", error["message"])
        self.assertFalse(config_path.exists())

    def named_airport(self, name: str = "Fred's AirPort Time Capsule", *, mac: str = DEVICE_AIRPORT_MAC,
                      ipv4: str = "10.0.0.80") -> BonjourResolvedService:
        return BonjourResolvedService(
            name=name, hostname=f"{name.replace(' ', '-')}.local", service_type="_airport._tcp.local.", port=5009,
            ipv4=[ipv4], properties={"syAP": "119", "waMA": mac.upper().replace(":", "-")},
            fullname=f"{name}._airport._tcp.local.",
        )

    def browsing(self, *records: BonjourResolvedService, side_effect: Exception | None = None):
        """Bonjour's AirPort browse for a typed device name."""
        diagnostics = BonjourQueryDiagnostics("dns-sd", ["_airport._tcp.local."], 6, 6, len(records), len(records))
        return mock.patch(
            "timecapsulesmb.discovery.bonjour.BonjourQuery.browse",
            return_value=(BonjourDiscoverySnapshot([], list(records)), diagnostics),
            side_effect=side_effect,
        )

    def name_lookup(self) -> dict[str, object]:
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        (lookup,) = finished["execution"]["measurements"]["device_name_lookup"]
        return {key: value for key, value in lookup.items() if key != "browse_sec"}

    def test_configure_takes_a_typed_device_name_as_that_airport(self) -> None:
        # The app sends text with spaces in it as typed: the name AirPort
        # Utility shows, which Add Device's "Hostname or IP address" gets.
        collector = CollectingSink()
        probed_hosts: list[str] = []

        def capture_probe(connection: SshConnection) -> ProbedDeviceState:
            probed_hosts.append(connection.host)
            return probed_state()

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", side_effect=capture_probe), \
                    self.browsing(self.named_airport()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {"config": str(config_path), "host": "Fred's AirPort Time Capsule", "password": "pw"},
                    },
                    collector.sink,
                )
            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(probed_hosts, ["root@10.0.0.80"])
        self.assertEqual(values["TC_HOST"], "root@10.0.0.80")
        # The app saves the device at the address the name led to.
        self.assertEqual(self.assert_single_terminal_event(collector, "result")["payload"]["host"], "root@10.0.0.80")
        # Counted on success too, unlike the debug fields.
        self.assertEqual(self.name_lookup(), {"result": "found", "airports_seen": 1})
        # One timeline row each: the search, then finding the address that
        # answers ACP, after the config is loaded.
        stages = [event["stage"] for event in collector.events_of_type("stage")]
        self.assertEqual(stages[:3], ["load_existing_config", "find_device_by_name", "select_target"])
        self.assertEqual(stages.count("select_target"), 1)

    def test_configure_takes_a_one_word_name_that_is_no_hostname(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.services.configure_target.resolve_host_ips", return_value=()) as resolve, \
                    mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()), \
                    self.browsing(self.named_airport("GLaDOS")):
                rc = service.run_api_request(
                    {"operation": "configure", "params": {"config": str(config_path), "host": "GLaDOS", "password": "pw"}},
                    collector.sink,
                )
            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        resolve.assert_called_once_with("GLaDOS")
        self.assertEqual(values["TC_HOST"], "root@10.0.0.80")

    def test_a_name_that_leads_to_a_saved_airport_tells_the_app_where(self) -> None:
        # Add Device runs again as the saved device at this address, rather
        # than by the name, which would search a second time.
        collector = CollectingSink()
        saved = AirportAcpReading(password_matches=True, airport_mac="02:aa:bb:cc:dd:ee")
        with tempfile.TemporaryDirectory() as tmp:
            params = {"config": str(Path(tmp) / ".env"), "host": "Office Capsule", "password": "pw",
                      "saved_airport_macs": ["02:aa:bb:cc:dd:ee"]}
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=saved), \
                    mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state") as probe, \
                    self.browsing(self.named_airport("Office Capsule", mac="02:aa:bb:cc:dd:ee")):
                rc = service.run_api_request({"operation": "configure", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_already_saved")
        self.assertEqual(error["details"], {"airport_mac": "02:aa:bb:cc:dd:ee", "host": "root@10.0.0.80"})
        probe.assert_not_called()

    def test_configure_checks_the_named_airport_is_the_device_that_answers(self) -> None:
        # The name led to an address where another AirPort now answers.
        from dataclasses import replace
        base = probed_state()
        other = replace(base, probe_result=replace(base.probe_result, airport_mac="02:aa:bb:cc:dd:ff"))
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=other), \
                    self.browsing(self.named_airport(mac="02:aa:bb:cc:dd:ee")):
                rc = service.run_api_request(
                    {"operation": "configure", "params": {
                        "config": str(config_path), "host": "Fred's AirPort Time Capsule", "password": "pw",
                    }},
                    collector.sink,
                )

            self.assertFalse(config_path.exists())
        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_identity_mismatch")
        # Telemetry says what the name led to, as for a device chosen in discovery.
        self.assertEqual(error["debug"]["selected_bonjour_record"]["name"], "Fred's AirPort Time Capsule")
        self.assertEqual(error["debug"]["selected_bonjour_record"]["ipv4"], ["10.0.0.80"])

    def test_the_device_editor_refuses_the_name_of_another_airport(self) -> None:
        # The editor sends the profile's MAC: a name that leads to another
        # AirPort must not turn SSH on there or reboot it.
        collector = CollectingSink()
        reading = AirportAcpReading(password_matches=True, airport_mac="02:aa:bb:cc:dd:ff")
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            params = {
                "config": str(config_path), "host": "Basement Capsule", "password": "pw",
                "airport_mac": "02:aa:bb:cc:dd:ee", "address_source": "manual",
            }
            with self.browsing(self.named_airport("Basement Capsule", mac="02:aa:bb:cc:dd:ff")), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading) as read, \
                    mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=LocateResult("not_found")), \
                    mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight") as enable, \
                    mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state") as probe:
                rc = service.run_api_request({"operation": "configure", "params": params}, collector.sink)
            written = config_path.exists()

        self.assertEqual(rc, 1)
        self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "device_identity_mismatch")
        read.assert_called_once_with("root@10.0.0.80", "pw", attempts=1)
        enable.assert_not_called()
        probe.assert_not_called()
        self.assertFalse(written)

    def test_configure_confirms_enabling_ssh_on_the_named_device(self) -> None:
        # The confirmation names the device as typed, and the confirmed run
        # finds it again by that name.
        name = "Fred's AirPort Time Capsule"
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            params = {"config": str(config_path), "host": name, "password": "secret"}
            first = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                    self.browsing(self.named_airport(name)):
                service.run_api_request({"operation": "configure", "params": params}, first.sink)
            details = self.assert_confirmation(
                first, "configure.enable_ssh_reboot", {"device_name": name, "requires_reboot": True},
            )
            self.assertEqual(details["context"]["host"], "root@10.0.0.80")

            confirmed = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state",
                            side_effect=[unreachable_probed_state(), probed_state()]), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh, \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None), \
                    self.browsing(self.named_airport(name)):
                rc = service.run_api_request(
                    {"operation": "configure", "params": {**params, "confirmation_id": details["confirmation_id"]}},
                    confirmed.sink,
                )
            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(enable_ssh.call_args.args[:2], ("10.0.0.80", "secret"))
        self.assertEqual(values["TC_HOST"], "root@10.0.0.80")

    def test_configure_reports_a_typed_name_no_airport_has(self) -> None:
        collector = CollectingSink()
        other = self.named_airport("Basement Express", mac="34:12:98:05:0c:c7", ipv4="10.0.0.30")
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch(
                "timecapsulesmb.app.ops.configure.probe_connection_state",
                side_effect=AssertionError("an unknown name must fail before probing"),
            ), self.browsing(other):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {"config": str(config_path), "host": "Lars Time Capsule", "password": "goodpw"},
                    },
                    collector.sink,
                )
            saved = config_path.read_text()

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_name_not_found")
        self.assertEqual(error["recovery"]["title"], "Device not found by name")
        self.assertEqual(error["recovery"]["localization_key"], "device_name_not_found")
        self.assertEqual(
            error["message"],
            "No AirPort on this network is named “Lars Time Capsule”.\nAirPorts found: “Basement Express”.",
        )
        # Finding nothing may be another network or a Local Network block:
        # the card asks, and the app adds what it knows about the block.
        self.assertEqual(error["recovery"]["local_network_block"], "possible")
        self.assertEqual(error["debug"]["stage"], "find_device_by_name")
        self.assertEqual(self.name_lookup(), {"result": "none", "airports_seen": 1})
        # The device saved before is neither used nor overwritten.
        self.assertEqual(saved, "TC_HOST=root@10.0.0.2\n")

    def test_configure_reports_a_name_search_that_failed(self) -> None:
        collector = CollectingSink()
        failure = BonjourDiscoveryError([
            BonjourFamilyDiscoveryAttempt(family="ipv6", error="RuntimeError: No interfaces to listen on"),
        ])
        with tempfile.TemporaryDirectory() as tmp, self.browsing(side_effect=failure):
            rc = service.run_api_request(
                {"operation": "configure", "params": {
                    "config": str(Path(tmp) / ".env"), "host": "Office Capsule", "password": "pw",
                }},
                collector.sink,
            )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_name_search_failed")
        self.assertEqual(error["recovery"]["title"], "Search by name did not finish")
        self.assertIn("No interfaces to listen on", error["message"])
        self.assertEqual(self.name_lookup(), {"result": "search_failed", "airports_seen": 0})

    def test_configure_shows_the_local_network_card_when_the_name_search_is_denied(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp, \
                self.browsing(side_effect=BonjourPermissionDenied("Bonjour query error -65570")):
            rc = service.run_api_request(
                {"operation": "configure", "params": {
                    "config": str(Path(tmp) / ".env"), "host": "Office Capsule", "password": "pw",
                }},
                collector.sink,
            )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "local_network_permission_denied")
        self.assertEqual(self.name_lookup(), {"result": "denied", "airports_seen": 0})

    def test_configure_link_local_only_record_reports_its_addresses(self) -> None:
        # v3.1.1 telemetry: 12 installs hit this rejection 99 times, and the
        # failure carried no addresses, so nobody could tell whether the device
        # lacked a LAN IPv4 address or discovery missed one.
        collector = CollectingSink()
        self._record_acp_probe.return_value = "timed out"
        record = {
            "name": "Beaulieu",
            "hostname": "Beaulieu.local.",
            "service_type": "_airport._tcp.local.",
            "port": 5009,
            "ipv4": ["169.254.44.113"],
            "ipv6": ["fe80::bac7:5dff:fecf:d8ea%en0"],
            "properties": {"syAP": "116"},
            "fullname": "Beaulieu._airport._tcp.local.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch(
                "timecapsulesmb.app.ops.configure.probe_connection_state",
                side_effect=AssertionError("a link-local-only record must fail before probing"),
            ):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {"config": str(config_path), "selected_record": record, "password": "goodpw"},
                    },
                    collector.sink,
                )
            saved = config_path.read_text()

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        # Its own card: no form field is wrong.
        self.assertEqual(error["code"], "device_link_local_only")
        self.assertEqual(error["recovery"]["title"], "Device has no address from your network")
        self.assertIn("only advertised link-local addresses", error["message"])
        self.assertIn("Addresses: 169.254.44.113", error["message"])
        self.assertEqual(error["debug"]["stage"], "select_target")
        self.assertIn("169.254.44.113", json.dumps(error["debug"]["selected_bonjour_record"]))
        self.assertIn("fe80::bac7:5dff:fecf:d8ea%en0", json.dumps(error["debug"]["selected_bonjour_record"]))
        self.assertNotIn("configure_target_source", error["debug"])
        telemetry_error = self._telemetry_client.emit.call_args_list[-1].kwargs["error"]
        self.assertIn("only advertised link-local addresses", telemetry_error)
        self.assertIn("selected_bonjour_record=", telemetry_error)
        self.assertIn("169.254.44.113", telemetry_error)
        self.assertIn("fe80::bac7:5dff:fecf:d8ea%en0", telemetry_error)
        self.assertNotIn("goodpw", repr(self._telemetry_client.emit.call_args_list))
        # The saved target of another device is neither used nor overwritten.
        self.assertEqual(saved, "TC_HOST=root@10.0.0.2\n")

    def test_configure_without_a_selected_record_reports_none(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch(
                "timecapsulesmb.app.ops.configure.probe_connection_state",
                side_effect=AssertionError("a link-local host must fail before probing"),
            ):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@169.254.189.7",
                            # Not a record: ignored, as the resolver ignores it.
                            "selected_record": "Office Capsule",
                            "password": "goodpw",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "validation_failed")
        self.assertNotIn("selected_bonjour_record", error["debug"])
        telemetry_error = self._telemetry_client.emit.call_args_list[-1].kwargs["error"]
        self.assertNotIn("selected_bonjour_record=", telemetry_error)

    def test_configure_selected_record_refreshes_stale_existing_host(self) -> None:
        collector = CollectingSink()
        captured_connections: list[SshConnection] = []

        def capture_probe(connection: SshConnection) -> ProbedDeviceState:
            captured_connections.append(connection)
            return probed_state()

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", side_effect=capture_probe):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "selected_record": {
                                "name": "Office Capsule",
                                "hostname": "office-capsule.local.",
                                "service_type": "_airport._tcp.local.",
                                "port": 5009,
                                "ipv4": ["10.0.0.80"],
                                "ipv6": [],
                                "properties": {"syAP": "119"},
                                "fullname": "Office Capsule._airport._tcp.local.",
                            },
                            "password": "goodpw",
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(captured_connections[0].host, "root@10.0.0.80")
        self.assertEqual(values["TC_HOST"], "root@10.0.0.80")

    def test_configure_follows_a_device_that_took_a_new_dhcp_address(self) -> None:
        # Telemetry install 2e923635 (v3.3.0): the discovered record said .80,
        # the device had moved to .81, and every retry went back to .80.
        collector = CollectingSink()
        probed_hosts: list[str] = []
        states = iter([unreachable_probed_state(), probed_state()])

        def capture_probe(connection: SshConnection) -> ProbedDeviceState:
            probed_hosts.append(connection.host)
            return next(states)

        properties = {"syAP": "119", "waMA": DEVICE_AIRPORT_MAC.upper().replace(":", "-")}
        record = {
            "name": "Office Capsule",
            "hostname": "Office-Capsule.local",
            "service_type": "_airport._tcp.local.",
            "port": 5009,
            "ipv4": ["192.168.31.80"],
            "ipv6": [],
            "properties": properties,
            "fullname": "Office Capsule._airport._tcp.local.",
        }
        moved = BonjourResolvedService(
            name="Office Capsule", hostname="Office-Capsule.local", service_type="_airport._tcp.local.", port=5009,
            ipv4=["192.168.31.81"], properties=dict(properties), fullname="Office Capsule._airport._tcp.local.",
        )
        browse_diagnostics = BonjourQueryDiagnostics("zeroconf", ["_airport._tcp.local."], 2, 2, 0, 1)
        device = FakeAcpDevice(ssh_open=False)
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            params = {"config": str(config_path), "selected_record": record, "password": "pw"}
            # The confirmation names the address whose ACP answered: the one that reboots.
            params["confirmation_id"] = self.confirmation_id_for(
                "configure",
                params,
                {"host": "root@192.168.31.81", "device_name": "Office Capsule", "requires_reboot": True,
                 "ssh_action": "enable", "ssh_silent": False, "airport_mac": DEVICE_AIRPORT_MAC},
            )
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", side_effect=capture_probe), \
                    mock.patch(
                        "timecapsulesmb.checks.connection.tcp_connect_error",
                        side_effect=lambda address, port, _timeout: (
                            "timed out" if address == "192.168.31.80" else "Connection refused" if port == 22 else None),
                    ), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_diagnostics.local_interface_networks", return_value=()), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                    mock.patch(
                        "timecapsulesmb.discovery.bonjour.BonjourQuery.browse",
                        return_value=(BonjourDiscoverySnapshot([], [moved]), browse_diagnostics),
                    ), \
                    device.patched():
                rc = service.run_api_request({"operation": "configure", "params": params}, collector.sink)
            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(set_dbug.call_args.args[:2], ("192.168.31.81", "pw"))
        self.assertEqual(probed_hosts, ["root@192.168.31.80", "root@192.168.31.81"])
        self.assertEqual(values["TC_HOST"], "root@192.168.31.81")
        self.assertEqual(self.assert_single_terminal_event(collector, "result")["payload"]["host"], "root@192.168.31.81")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        follow = finished["execution"]["measurements"]["host_follow"][0]
        self.assertEqual((follow["trigger"], follow["result"], follow["candidates"]), ("acp_unreachable", "found", 1))
        self.assertEqual(finished["current_host"], "root@192.168.31.81")

    def test_configure_reaches_a_device_on_another_ipv4_subnet_over_fe80(self) -> None:
        # Discussion #368: same wire, two DHCP scopes. The record's IPv4 is off
        # this Mac's network; its link-local IPv6 answers, as AirPort Utility uses.
        collector = CollectingSink()
        captured_connections: list[SshConnection] = []
        self._record_acp_probe.side_effect = lambda address, port: None if address.lower().startswith("fe80") else "timed out"

        def capture_probe(connection: SshConnection) -> ProbedDeviceState:
            captured_connections.append(connection)
            return probed_state()

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", side_effect=capture_probe):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "selected_record": {
                                "name": "AirPort Time Capsule",
                                "hostname": "AirPort-Time-Capsule.local",
                                "service_type": "_airport._tcp.local.",
                                "port": 5009,
                                "ipv4": ["192.168.1.83", "169.254.205.45"],
                                "ipv6": ["FE80:0000:0000:0000:66A5:C3FF:FE60:FC22%en0"],
                                "properties": {"syAP": "119"},
                                "fullname": "AirPort Time Capsule._airport._tcp.local.",
                                "interface_index": 6,
                            },
                            "password": "goodpw",
                        },
                    },
                    collector.sink,
                )
            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(captured_connections[0].host, "root@fe80::66a5:c3ff:fe60:fc22%en0")
        self.assertEqual(values["TC_HOST"], "root@fe80::66a5:c3ff:fe60:fc22%en0")
        # The probing has its own stage, ahead of the SSH probe.
        stages = [event["stage"] for event in collector.events_of_type("stage")]
        self.assertLess(stages.index("select_target"), stages.index("ssh_probe"))
        select_stage = collector.events_of_type("stage")[stages.index("select_target")]
        self.assertEqual(select_stage["risk"], "remote_read")
        result = self.assert_single_terminal_event(collector, "result")
        self.assertEqual(result["payload"]["host"], "root@fe80::66a5:c3ff:fe60:fc22%en0")

    def test_configure_defaults_bare_host_to_root_user(self) -> None:
        collector = CollectingSink()
        captured_connections: list[SshConnection] = []

        def capture_probe(connection: SshConnection) -> ProbedDeviceState:
            captured_connections.append(connection)
            return probed_state()

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", side_effect=capture_probe):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": " 10.0.0.2 ",
                            "password": "goodpw",
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(captured_connections[0].host, "root@10.0.0.2")
        self.assertEqual(values["TC_HOST"], "root@10.0.0.2")
        self.assertEqual(collector.events_of_type("result")[0]["payload"]["host"], "root@10.0.0.2")

    def test_configure_canonicalizes_default_ssh_port_before_probe_and_save(self) -> None:
        collector = CollectingSink()
        captured_connections: list[SshConnection] = []

        def capture_probe(connection: SshConnection) -> ProbedDeviceState:
            captured_connections.append(connection)
            return probed_state()

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", side_effect=capture_probe):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2:22",
                            "password": "goodpw",
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(captured_connections[0].host, "root@10.0.0.2")
        self.assertEqual(values["TC_HOST"], "root@10.0.0.2")
        self.assertEqual(collector.events_of_type("result")[0]["payload"]["host"], "root@10.0.0.2")

    def test_configure_can_persist_password_for_env_compatibility_when_requested(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "persist_password": True,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_PASSWORD"], "goodpw")
        self.assertNotIn("goodpw", json.dumps(collector.events))

    def test_configure_preserves_custom_env_keys_and_drops_deprecated_runtime_keys(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text(
                "TC_HOST=root@10.0.0.1\n"
                "TC_PASSWORD=oldpw\n"
                "TC_CUSTOM_SETTING='keep me'\n"
                "TC_DEBUG_LOGGING=true\n"
                "TC_ATA_IDLE_SECONDS=42\n"
                "TC_ATA_STANDBY=0\n"
                "TC_SAMBA_USER=old-admin\n"
                "TC_PAYLOAD_DIR_NAME=old-payload\n"
            )
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "newpw",
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)
            config_text = config_path.read_text()

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_HOST"], "root@10.0.0.2")
        self.assertEqual(values["TC_PASSWORD"], "")
        self.assertEqual(values["TC_CUSTOM_SETTING"], "keep me")
        self.assertEqual(values["TC_DEBUG_LOGGING"], "true")
        # The saved standby time, which the drive ran with, is now the idle time.
        self.assertEqual(values["TC_ATA_IDLE_SECONDS"], "0")
        self.assertNotIn("TC_ATA_STANDBY", config_text)
        self.assertNotIn("TC_SAMBA_USER", values)
        self.assertNotIn("TC_PAYLOAD_DIR_NAME", values)

    def test_configure_debug_logging_param_writes_true(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "debug_logging": True,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_DEBUG_LOGGING"], "true")

    def test_configure_smb_browse_compatibility_param_writes_true(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "smb_browse_compatibility": True,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_SMB_BROWSE_COMPATIBILITY"], "true")

    def test_configure_netatalk_metadata_param_writes_true(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "fruit_metadata_netatalk": True,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_FRUIT_METADATA_NETATALK"], "true")

    def test_update_config_settings_is_local_and_preserves_credentials_and_custom_values(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text(
                "TC_HOST=root@10.0.0.2\n"
                "TC_CONFIGURE_ID=existing-id\n"
                "TC_CUSTOM_SETTING='kept value'\n"
            )

            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state") as probe:
                rc = service.run_api_request(
                    {
                        "operation": "update-config-settings",
                        "params": {
                            "config": str(config_path),
                            "internal_share_use_disk_root": True,
                            "smb_browse_compatibility": True,
                            "mdns_advertise_afp": True,
                            "any_protocol": True,
                            "require_smb_signing": True,
                            "require_smb_encryption": False,
                            "disable_smb_encryption": True,
                            "fruit_metadata_netatalk": False,
                            "vfs_aio_fork_enabled": True,
                            "debug_logging": True,
                            "ata_idle_seconds": 0,
                        },
                    },
                    collector.sink,
                )
                probe.assert_not_called()
            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_HOST"], "root@10.0.0.2")
        self.assertEqual(values["TC_CONFIGURE_ID"], "existing-id")
        self.assertEqual(values["TC_CUSTOM_SETTING"], "kept value")
        self.assertEqual(values["TC_PASSWORD"], "")
        self.assertEqual(values["TC_INTERNAL_SHARE_USE_DISK_ROOT"], "true")
        self.assertEqual(values["TC_SMB_BROWSE_COMPATIBILITY"], "true")
        self.assertEqual(values["TC_MDNS_ADVERTISE_AFP"], "true")
        self.assertEqual(values["TC_ANY_PROTOCOL"], "true")
        self.assertEqual(values["TC_REQUIRE_SMB_SIGNING"], "true")
        self.assertEqual(values["TC_REQUIRE_SMB_ENCRYPTION"], "false")
        self.assertEqual(values["TC_DISABLE_SMB_ENCRYPTION"], "true")
        self.assertEqual(values["TC_FRUIT_METADATA_NETATALK"], "false")
        self.assertEqual(values["TC_VFS_AIO_FORK_DISABLED"], "false")
        self.assertEqual(values["TC_DEBUG_LOGGING"], "true")
        self.assertEqual(values["TC_ATA_IDLE_SECONDS"], "0")
        self.assertEqual(
            [event["stage"] for event in collector.events_of_type("stage")],
            ["load_existing_config", "write_env"],
        )

    def test_update_config_settings_validation_failure_leaves_config_unchanged(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            original = "TC_HOST=root@10.0.0.2\nTC_ANY_PROTOCOL=false\n"
            config_path.write_text(original)

            rc = service.run_api_request(
                {
                    "operation": "update-config-settings",
                    "params": {
                        "config": str(config_path),
                        "any_protocol": True,
                        "require_smb_encryption": True,
                    },
                },
                collector.sink,
            )

            self.assertEqual(config_path.read_text(), original)

        self.assertEqual(rc, 1)
        self.assertEqual(collector.events_of_type("error")[0]["code"], "validation_failed")

    def test_configure_vfs_aio_fork_param_writes_true(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "vfs_aio_fork_enabled": True,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_VFS_AIO_FORK_DISABLED"], "false")

    def test_configure_mdns_advertise_afp_param_writes_true(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "mdns_advertise_afp": True,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_MDNS_ADVERTISE_AFP"], "true")

    def test_configure_require_smb_encryption_param_writes_true(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "require_smb_encryption": True,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_REQUIRE_SMB_ENCRYPTION"], "true")

    def test_configure_rejects_any_protocol_with_smb_encryption(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            rc = service.run_api_request(
                {
                    "operation": "configure",
                    "params": {
                        "config": str(config_path),
                        "host": "root@10.0.0.2",
                        "password": "goodpw",
                        "any_protocol": True,
                        "require_smb_encryption": True,
                    },
                },
                collector.sink,
            )

        self.assertEqual(rc, 1)
        self.assertIn("SMB encryption requires SMB3-only", collector.events_of_type("error")[0]["message"])

    def test_configure_require_smb_signing_param_writes_and_keeps_value(self) -> None:
        for saved, params, expected in (
            ("", {"require_smb_signing": True}, "true"),
            ("TC_REQUIRE_SMB_SIGNING=true\n", {}, "true"),
            ("TC_REQUIRE_SMB_SIGNING=true\n", {"require_smb_signing": False}, "false"),
        ):
            with self.subTest(saved=saved, params=params):
                collector = CollectingSink()
                with tempfile.TemporaryDirectory() as tmp:
                    config_path = Path(tmp) / ".env"
                    if saved:
                        config_path.write_text(saved)
                    with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                        rc = service.run_api_request(
                            {
                                "operation": "configure",
                                "params": {
                                    "config": str(config_path),
                                    "host": "root@10.0.0.2",
                                    "password": "goodpw",
                                    **params,
                                },
                            },
                            collector.sink,
                        )
                    values = parse_env_file(config_path)

                self.assertEqual(rc, 0)
                self.assertEqual(values["TC_REQUIRE_SMB_SIGNING"], expected)

    def test_update_config_settings_replaces_old_disable_key_and_keeps_its_value(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text(
                "TC_HOST=root@10.0.0.2\n"
                "TC_FORCE_DISABLE_SMB_SIGNING_AND_ENCRYPTION=true\n"
            )
            rc = service.run_api_request(
                {"operation": "update-config-settings", "params": {"config": str(config_path)}},
                collector.sink,
            )
            text = config_path.read_text()
            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_DISABLE_SMB_ENCRYPTION"], "true")
        self.assertNotIn("TC_FORCE_DISABLE_SMB_SIGNING_AND_ENCRYPTION", text)

    def test_configure_disable_smb_encryption_param_writes_true(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "disable_smb_encryption": True,
                        },
                    },
                    collector.sink,
                )
            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_DISABLE_SMB_ENCRYPTION"], "true")

    def test_configure_rejects_required_and_disabled_smb_encryption(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            rc = service.run_api_request(
                {
                    "operation": "configure",
                    "params": {
                        "config": str(Path(tmp) / ".env"),
                        "host": "root@10.0.0.2",
                        "password": "goodpw",
                        "require_smb_encryption": True,
                        "disable_smb_encryption": True,
                    },
                },
                collector.sink,
            )

        self.assertEqual(rc, 1)
        self.assertIn("cannot be used with Turn Off SMB Encryption", collector.events_of_type("error")[0]["message"])

    def test_configure_ata_idle_param_writes_the_drive_timer(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "ata_idle_seconds": 0,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_ATA_IDLE_SECONDS"], "0")

    def test_configure_ata_idle_param_replaces_a_saved_standby_time(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\nTC_ATA_IDLE_SECONDS=300\nTC_ATA_STANDBY=120\n")
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed_state()):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "goodpw",
                            "ata_idle_seconds": 600,
                        },
                    },
                    collector.sink,
                )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(values["TC_ATA_IDLE_SECONDS"], "600")

    def test_configure_requires_confirmation_before_enabling_ssh(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()):
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect) as tcp_connect_error:
                    with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                        rc = service.run_api_request(
                            {
                                "operation": "configure",
                                "params": {
                                    "config": str(config_path),
                                    "host": "root@10.0.0.2",
                                    "password": "secret",
                                },
                            },
                            collector.sink,
                        )

        self.assertEqual(rc, 1)
        # ACP answered before the reboot was offered; nothing was changed.
        self.assertEqual([call.args[1] for call in tcp_connect_error.call_args_list], [5009, 22, 5009])
        enable_ssh.assert_not_called()
        self.assertFalse(config_path.exists())
        details = self.assert_confirmation(
            collector,
            "configure.enable_ssh_reboot",
            {"device_name": "10.0.0.2", "requires_reboot": True},
        )
        self.assertEqual(details["context"]["host"], "root@10.0.0.2")
        stages = [event["stage"] for event in collector.events_of_type("stage")]
        self.assertLess(stages.index("acp_port_probe"), stages.index("confirm_enable_ssh"))
        self.assertNotIn("secret", json.dumps(collector.events))

    def configure_twice(self, first: str, then: str, *, matches: bool | None = True):
        """configure, then the answer to its question. Port 22 gives `first`,
        and `then` once the question was asked; the AirPort service opens and
        answers whether the password `matches`, or nothing."""
        port_22, events = [first], []

        def probed(*_args, **_kwargs) -> ProbedDeviceState:
            state = unreachable_probed_state()
            return replace(state, probe_result=replace(state.probe_result, ssh_port_error=port_22[0]))

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", side_effect=probed), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                           side_effect=lambda _host, port, _timeout: port_22[0] if port == 22 else None), \
                mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(SshAnswer.NONE, "")), \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(matches)), \
                mock.patch("timecapsulesmb.services.acp_ssh.locate_airport", return_value=LocateResult("not_found")), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug", side_effect=ACPConnectionError("ACP receive failed: timed out")) as write:
            params = {"config": str(Path(tmp) / ".env"), "host": "root@10.0.0.2", "password": "pw", "airport_mac": DEVICE_AIRPORT_MAC}
            for _ in range(2):
                sink = CollectingSink()
                service.run_api_request({"operation": "configure", "params": params}, sink.sink)
                events.append(self.assert_single_terminal_event(sink, "error"))
                port_22[0] = then
                if events[-1]["code"] != "confirmation_required":
                    break
                params["confirmation_id"] = events[-1]["details"]["confirmation_id"]
        return events, write

    def test_configure_asks_again_when_ssh_went_silent_during_its_question(self) -> None:
        refused = "[Errno 61] Connection refused"
        (first, second), write = self.configure_twice(refused, "timed out")
        write.assert_not_called()
        # Not "Review the highlighted fields": there are none.
        self.assertEqual(second["code"], "confirmation_required")
        self.assertNotEqual(first["details"]["confirmation_id"], second["details"]["confirmation_id"])
        self.assertIn("did not answer", second["details"]["message"])
        # The other way round, the yes was to more than is needed by now.
        (_first, second), write = self.configure_twice("timed out", refused)
        write.assert_called_once()
        self.assertEqual(second["code"], "acp_stopped_answering")

    def test_configure_names_an_airport_service_that_takes_connections_and_never_replies(self) -> None:
        (error,), write = self.configure_twice("[Errno 61] Connection refused", "", matches=None)
        write.assert_not_called()
        self.assertEqual((error["code"], error["recovery"]["localization_key"]), ("acp_stopped_answering", "acp_stopped_answering"))
        self.assertTrue(error["message"].startswith("Failed to enable SSH via ACP: The device's AirPort service stopped answering"))

    def test_configure_loses_the_network_after_the_reboot_confirmation(self) -> None:
        from timecapsulesmb.app.ops import configure

        confirm = configure.require_enable_ssh_confirmation
        network = mock.Mock(return_value=None)

        def confirm_then_disconnect(*args, **kwargs):
            confirm(*args, **kwargs)
            network.return_value = NetworkPlace((), ())

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(configure, "probe_connection_state", return_value=unreachable_probed_state()), \
                mock.patch.object(configure, "require_enable_ssh_confirmation", side_effect=confirm_then_disconnect), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", network), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable:
            params = {"config": str(Path(tmp) / ".env"), "host": "root@10.0.0.2", "password": "secret"}
            first, second = CollectingSink(), CollectingSink()
            service.run_api_request({"operation": "configure", "params": params}, first.sink)
            params["confirmation_id"] = self.assert_confirmation(first, "configure.enable_ssh_reboot")["confirmation_id"]
            rc = service.run_api_request({"operation": "configure", "params": params}, second.sink)

        self.assertEqual(rc, 1)
        enable.assert_not_called()
        error = self.assert_single_terminal_event(second, "error")
        self.assertEqual(error["code"], "client_offline")
        self.assertIn("has no network connection", error["message"])
        # Neither ACP nor turning SSH on is what failed.
        self.assertNotIn("ACP", error["message"].splitlines()[0])
        # The card says the same, and nothing about the device.
        self.assertEqual(error["recovery"]["localization_key"], "client_offline")
        self.assertEqual(error["recovery"]["title"], "This Mac has no network connection")
        self.assertEqual(len(error["recovery"]["actions"]), 1)

    def test_configure_on_a_mac_that_is_offline_from_the_start_does_not_blame_the_device(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=NetworkPlace((), ())), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="[Errno 51] Network is unreachable"), \
                mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                mock.patch("timecapsulesmb.services.acp_ssh.locate_airport", return_value=LocateResult("not_found")), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable:
            service.run_api_request({"operation": "configure", "params": {
                "config": str(Path(tmp) / ".env"), "host": "root@10.0.0.2", "password": "pw"}}, collector.sink)

        enable.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "client_offline")
        self.assertIn("has no network connection.", error["message"])
        self.assertNotIn("No AirPort ACP service responded", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "client_offline")

    def test_configure_that_could_not_check_the_device_says_ssh_is_on(self) -> None:
        # Nothing is saved yet: no Checkup, and no other restart.
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                mock.patch("timecapsulesmb.services.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                mock.patch("timecapsulesmb.app.ops.configure.require_enable_ssh_confirmation"), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(True)), \
                mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable:
            config_path = Path(tmp) / ".env"
            rc = service.run_api_request({"operation": "configure", "params": {
                "config": str(config_path), "host": "root@10.0.0.2", "password": "pw",
                "airport_mac": DEVICE_AIRPORT_MAC}}, collector.sink)
            self.assertFalse(config_path.exists())

        self.assertEqual(rc, 1)
        enable.assert_called_once()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "ssh_enabled_not_checked")
        self.assertIn("SSH is on and the device restarted", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "ssh_enabled_not_checked")
        self.assertEqual((error["recovery"]["action_ids"], error["recovery"]["suggested_operation"]), ([], "configure"))

    def test_configure_does_not_say_a_device_is_silent_because_the_mac_slept(self) -> None:
        # It answered each time; this Mac slept through every read.
        slept = [0.0]

        def read(*_args, **_kwargs):
            slept[0] += 600
            return acp_reading(True)

        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                mock.patch("timecapsulesmb.app.ops.configure.require_enable_ssh_confirmation"), \
                mock.patch("timecapsulesmb.checks.home.sleep_offset", side_effect=lambda: slept[0]), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", side_effect=read), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable:
            service.run_api_request({"operation": "configure", "params": {
                "config": str(Path(tmp) / ".env"), "host": "root@10.0.0.2", "password": "pw",
                "airport_mac": DEVICE_AIRPORT_MAC}}, collector.sink)

        enable.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "check_interrupted")
        self.assertIn("was asleep while the device was being checked", error["message"])
        self.assertNotIn("No AirPort ACP service responded", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "check_interrupted")
        self.assertTrue(error["recovery"]["retryable"])

    def test_configure_never_offers_a_reboot_to_a_device_whose_acp_does_not_answer(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "secret",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        enable_ssh.assert_not_called()
        self.assertFalse(config_path.exists())
        # The only terminal event is the ACP error, not a confirmation.
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "remote_error")
        self.assertIn("No AirPort ACP service responded at this address", error["message"])

    def test_configure_with_acp_timing_out_while_ssh_port_refuses_says_to_unplug_the_device(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                    mock.patch(
                        "timecapsulesmb.checks.connection.tcp_connect_error",
                        side_effect=lambda _host, port, _timeout: "Connection refused" if port == 22 else "timed out",
                    ), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {"config": str(config_path), "host": "root@10.0.0.2", "password": "secret"},
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        enable_ssh.assert_not_called()
        self.assertFalse(config_path.exists())
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "acpd_broken")
        self.assertEqual(
            error["message"],
            # The dashboard counts these by this prefix, whitespace collapsed.
            "No AirPort ACP service responded at this address: Could not connect to ACP. The device answers on "
            "the network, but its AirPort service does not.\nAirPort ACP port 5009 does not answer at 10.0.0.2 "
            "(timed out), while SSH port 22 refused a connection.",
        )
        self.assertEqual(error["recovery"]["localization_key"], "acpd_broken")
        self.assertEqual(error["recovery"]["actions"][0], "Unplug the device, wait 10 seconds and plug it back in.")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["error_code"], "acpd_broken")
        self.assertEqual(finished["stage"], "acp_port_probe")
        self.assertEqual(finished["acp_port_probe_error_kinds"], ["timeout"] * 3)
        self.assertEqual(finished["acp_port_probe_ssh_port"], "refused")

    def test_configure_confirmed_ssh_enable_reprobes_and_writes_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            first_collector = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "secret",
                        },
                    },
                    first_collector.sink,
                )
            confirmation_id = self.assert_confirmation(first_collector, "configure.enable_ssh_reboot")["confirmation_id"]

            confirmed_collector = CollectingSink()
            with mock.patch(
                "timecapsulesmb.app.ops.configure.probe_connection_state",
                side_effect=[unreachable_probed_state(), probed_state()],
            ) as probe:
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect) as tcp_connect_error:
                    with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                        with mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as wait_for_ssh:
                            rc = service.run_api_request(
                                {
                                    "operation": "configure",
                                    "params": {
                                        "config": str(config_path),
                                        "host": "root@10.0.0.2",
                                        "password": "secret",
                                        "confirmation_id": confirmation_id,
                                    },
                                },
                                confirmed_collector.sink,
                            )

            values = parse_env_file(config_path)

        self.assertEqual(rc, 0)
        self.assertEqual(probe.call_count, 2)
        # The last pair revalidates at the write boundary.
        self.assertEqual([call.args[1] for call in tcp_connect_error.call_args_list], [5009, 22, 5009, 22, 5009])
        enable_ssh.assert_called_once()
        wait_for_ssh.assert_called_once_with(
            "10.0.0.2",
            "secret",
            wait=True,
            callbacks=mock.ANY,
            up_timeout_message=SSH_ENABLE_NO_RETURN_MESSAGE,
            ssh_closed_message=SSH_ENABLE_TIMEOUT_MESSAGE,
            wifi_name=None,
            home=mock.ANY,
        )
        self.assertEqual(values["TC_HOST"], "root@10.0.0.2")
        stages = [event["stage"] for event in confirmed_collector.events_of_type("stage")]
        self.assertLess(stages.index("acp_port_probe"), stages.index("acp_enable_ssh"))
        self.assertNotIn("secret", json.dumps(confirmed_collector.events))

    def test_configure_keeps_each_restart_endings_code_for_its_guidance(self) -> None:
        # The restart that turns SSH on can end in ways with guidance of their
        # own; a generic remote_error would show none of it (Add Device's
        # card for a Mac that left the network, the unplug for a stuck one).
        codes = ("restart_stuck", "client_left_network", "reboot_not_started", "reboot_not_requested", "acpd_broken",
                 "ssh_enable_timeout", "acp_no_route", "local_network_filtered", "device_silent", "restart_not_checked", "ssh_enabled_not_checked", "client_offline",
                 "ssh_closed_after_restart")
        for code in codes:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                config_path = Path(tmp) / ".env"
                first_collector = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                        mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                    service.run_api_request(
                        {"operation": "configure",
                         "params": {"config": str(config_path), "host": "root@10.0.0.2", "password": "secret"}},
                        first_collector.sink,
                    )
                confirmation_id = self.assert_confirmation(first_collector, "configure.enable_ssh_reboot")["confirmation_id"]
                collector = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state",
                                return_value=unreachable_probed_state()), \
                        mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                        mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"), \
                        mock.patch("timecapsulesmb.services.reboot.reboot_device",
                                   side_effect=RebootFlowError("restart ended", code=code)):
                    rc = service.run_api_request(
                        {"operation": "configure",
                         "params": {"config": str(config_path), "host": "root@10.0.0.2", "password": "secret",
                                    "confirmation_id": confirmation_id}},
                        collector.sink,
                    )
                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code)

    def test_set_ssh_status_reports_acp_reachable_ssh_closed(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch(
                "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                return_value=SetSshStatusResult(
                    host="10.0.0.2",
                    acp_port_reachable=True,
                    ssh_port_reachable=False,
                    ssh_port_error="Connection refused",
                ),
            ) as probe:
                rc = service.run_api_request(
                    {
                        "operation": "set-ssh",
                        "params": {
                            "config": str(config_path),
                            "action": "status",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 0)
        probe.assert_called_once_with("root@10.0.0.2")
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["host"], "10.0.0.2")
        self.assertTrue(payload["acp_port_reachable"])
        self.assertFalse(payload["ssh_port_reachable"])
        self.assertTrue(payload["ssh_disabled_likely"])
        self.assertEqual(payload["summary"], "AirPort ACP is reachable, but SSH is closed.")
        self._telemetry_factory.assert_not_called()
        self._telemetry_client.emit.assert_not_called()

    def test_set_ssh_status_does_not_report_another_host_s_ssh(self) -> None:
        # The dashboard's background check, on a network with the same addresses.
        lan = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        for router, reachable in (("aa:00:00:00:00:01", True), ("bb:00:00:00:00:09", False)):
            collector = CollectingSink()
            with self.subTest(router=router), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch("timecapsulesmb.checks.home.read_network_place",
                               return_value=NetworkPlace(lan, (Router("en0", "10.0.0.1", router),))), \
                    mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=SetSshStatusResult(
                        host="10.0.0.2", acp_port_reachable=False, ssh_port_reachable=True, acp_port_error="timed out")):
                config_path = Path(tmp) / ".env"
                config_path.write_text("TC_HOST=root@10.0.0.2\nTC_LAN_ROUTER_MAC=aa:00:00:00:00:01\n")
                service.run_api_request({"operation": "set-ssh", "params": {"config": str(config_path), "action": "status"}}, collector.sink)
                payload = self.assert_single_terminal_event(collector, "result")["payload"]
                self.assertEqual(payload["ssh_port_reachable"], reachable)
                self.assertFalse(payload["ssh_disabled_likely"])

    def run_set_ssh_disable_with_password_answer(
        self, matches: bool | None, *, ssh_open: bool, extra_params: dict[str, object] | None = None,
    ) -> tuple[CollectingSink, int, mock.Mock, mock.Mock]:
        collector = CollectingSink()
        compare = acp_password_answer(matches)
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch(
                "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                return_value=SetSshStatusResult(
                    host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=ssh_open,
                    ssh_port_error=None if ssh_open else "[Errno 61] Connection refused"),
            ):
                with mock.patch("timecapsulesmb.app.ops.set_ssh.disable_set_ssh") as disable_ssh:
                    with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                        rc = service.run_api_request(
                            {"operation": "set-ssh",
                             "params": {"config": str(config_path), "action": "disable", "password": "secret", **(extra_params or {})}},
                            collector.sink,
                        )
        return collector, rc, compare, disable_ssh

    def test_set_ssh_disable_refuses_a_password_the_device_would_reject_before_asking(self) -> None:
        # Disabling SSH ends in an ACP reboot; refused before the confirmation
        # and before SSH is turned off in the saved settings.
        collector, rc, compare, disable_ssh = self.run_set_ssh_disable_with_password_answer(False, ssh_open=True)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertEqual(compare.call_args.args[1], "secret")
        disable_ssh.assert_not_called()

    def test_set_ssh_disable_asks_for_confirmation_when_the_password_matches(self) -> None:
        collector, rc, compare, disable_ssh = self.run_set_ssh_disable_with_password_answer(True, ssh_open=True)

        self.assertEqual(rc, 1)
        details = self.assert_confirmation(
            collector,
            "ssh_access.disable_reboot",
            {"host": "10.0.0.2", "device_name": "10.0.0.2", "requires_reboot": True},
        )
        self.assertEqual(details["message"], "Disable SSH on 10.0.0.2 and reboot this AirPort device?")
        compare.assert_called_once()
        disable_ssh.assert_not_called()

    def test_set_ssh_disable_runs_once_confirmed(self) -> None:
        result = SetSshResult(
            host="10.0.0.2", action="disable_ssh", ssh_initially_reachable=True, ssh_final_reachable=False,
            acp_port_reachable=True, reboot_requested=True, waited=True,
            summary=Summary("ssh.disabled", "SSH disabled."),
        )
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            params: dict[str, object] = {"config": str(config_path), "action": "disable", "password": "secret"}
            with mock.patch(
                "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                return_value=SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=True),
            ):
                with mock.patch("timecapsulesmb.app.ops.set_ssh.disable_set_ssh", return_value=result) as disable_ssh:
                    asking = CollectingSink()
                    service.run_api_request({"operation": "set-ssh", "params": params}, asking.sink)
                    confirmation_id = self.assert_confirmation(asking, "ssh_access.disable_reboot")["confirmation_id"]
                    disable_ssh.assert_not_called()

                    collector = CollectingSink()
                    rc = service.run_api_request(
                        {"operation": "set-ssh", "params": {**params, "confirmation_id": confirmation_id}},
                        collector.sink,
                    )

        self.assertEqual(rc, 0, collector.events)
        disable_ssh.assert_called_once()

    def test_set_ssh_keeps_the_cause_of_a_failure(self) -> None:
        # Each cause has steps of its own; remote_error's say that the device
        # reported an error and may be off.
        failures = (
            (DeviceAccessError("This Mac was asleep.", code="check_interrupted"), "check_interrupted"),
            (DeviceAccessError("Not on this Mac's network.", code="device_off_network"), "device_off_network"),
            (DeviceError("A volume is in memory.", code="disk_volumes_in_memory"), "disk_volumes_in_memory"),
            (RebootFlowError("It did not come back.", code="reboot_not_finished"), "reboot_not_finished"),
            (DeviceError("Not confirmed.", code="ssh_disable_unconfirmed"), "ssh_disable_unconfirmed"),
            (DeviceError("No cause named."), "remote_error"),
            (ValueError("broken"), "remote_error"),
        )
        for action, prefix in (("disable", "Failed to disable SSH: "), ("enable", "Failed to enable SSH via ACP: ")):
            for failure, code in failures:
                with self.subTest(action=action, code=code, failure=type(failure).__name__), tempfile.TemporaryDirectory() as tmp:
                    config_path = Path(tmp) / ".env"
                    config_path.write_text("TC_HOST=root@10.0.0.2\n")
                    collector = CollectingSink()
                    with mock.patch(
                        "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                        return_value=SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=action == "disable"),
                    ), mock.patch("timecapsulesmb.app.ops.set_ssh.require_request_acpd_ready"), \
                            mock.patch("timecapsulesmb.app.ops.set_ssh._require_disable_confirmation"), \
                            mock.patch(f"timecapsulesmb.app.ops.set_ssh.{action}_set_ssh", side_effect=failure):
                        rc = service.run_api_request({"operation": "set-ssh", "params": {
                            "config": str(config_path), "action": action, "password": "secret"}}, collector.sink)
                    self.assertEqual(rc, 1)
                    error = self.assert_single_terminal_event(collector, "error")
                    self.assertEqual(error["code"], code)
                    # Refused before anything was tried: that says it itself.
                    said = isinstance(failure, DeviceAccessError) and action == "enable"
                    self.assertEqual(error["message"], f"{'' if said else prefix}{failure}")

    def test_a_confirmation_holds_when_what_the_app_sees_about_itself_changes(self) -> None:
        # The app works its facts out again for the confirmed request: the user
        # may have ejected the disk image while the confirmation was showing.
        result = SetSshResult(
            host="10.0.0.2", action="disable_ssh", ssh_initially_reachable=True, ssh_final_reachable=False,
            acp_port_reachable=True, reboot_requested=True, waited=True,
            summary=Summary("ssh.disabled", "SSH disabled."),
        )
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            params: dict[str, object] = {"config": str(config_path), "action": "disable", "password": "secret"}
            with mock.patch(
                "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                return_value=SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=True),
            ), mock.patch("timecapsulesmb.app.ops.set_ssh.disable_set_ssh", return_value=result) as disable_ssh:
                asking = CollectingSink()
                service.run_api_request({"operation": "set-ssh", "params": {
                    **params, "macos_app_other_copies": 1, "macos_app_just_updated": True,
                }}, asking.sink)
                confirmation_id = self.assert_confirmation(asking, "ssh_access.disable_reboot")["confirmation_id"]

                collector = CollectingSink()
                rc = service.run_api_request({"operation": "set-ssh", "params": {
                    **params, "macos_app_other_copies": 0, "macos_app_just_updated": False,
                    "confirmation_id": confirmation_id,
                }}, collector.sink)

        self.assertEqual(rc, 0, collector.events)
        disable_ssh.assert_called_once()
        # What is confirmed still binds it.
        context = {"host": "10.0.0.2"}
        self.assertNotEqual(
            self.confirmation_id_for("set-ssh", {"action": "disable"}, context),
            self.confirmation_id_for("set-ssh", {"action": "enable"}, context),
        )

    def test_set_ssh_disable_with_ssh_already_off_does_not_compare_the_password(self) -> None:
        _collector, _rc, compare, _disable_ssh = self.run_set_ssh_disable_with_password_answer(False, ssh_open=False)

        compare.assert_not_called()

    def run_set_ssh_with_the_saved_mac(self, airport_mac: object, *, located):
        """set-ssh enable, with SSH already on, for a profile saved at .2 whose
        device no longer answers there."""
        collector = CollectingSink()
        probed: list[str] = []

        def status(host: str) -> SetSshStatusResult:
            probed.append(host)
            return SetSshStatusResult(host=host.removeprefix("root@"), acp_port_reachable=True, ssh_port_reachable=True)

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(None)), \
                    mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=located) as locate, \
                    mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", side_effect=status):
                rc = service.run_api_request(
                    {
                        "operation": "set-ssh",
                        "params": {"config": str(config_path), "action": "enable", "password": "secret", "airport_mac": airport_mac},
                    },
                    collector.sink,
                )
            saved = config_path.read_text()
        return rc, collector, probed, locate, saved

    def test_an_operation_reaches_the_saved_device_where_it_moved(self) -> None:
        moved = LocateResult("found", host="root@10.0.0.9", address="10.0.0.9")
        rc, collector, probed, locate, saved = self.run_set_ssh_with_the_saved_mac(DEVICE_AIRPORT_MAC.upper().replace(":", "-"), located=moved)

        self.assertEqual(rc, 0)
        self.assertEqual(locate.call_args.args[0], DEVICE_AIRPORT_MAC)
        self.assertEqual(probed, ["root@10.0.0.9"])
        result = self.assert_single_terminal_event(collector, "result")
        self.assertEqual(result["payload"]["current_host"], "root@10.0.0.9")
        # Only this operation used the new address: the app saves it after asking.
        self.assertEqual(saved, "TC_HOST=root@10.0.0.2\n")

    def test_a_failure_after_the_device_was_found_elsewhere_still_names_its_address(self) -> None:
        collector = CollectingSink()
        moved = LocateResult("found", host="root@10.0.0.9", address="10.0.0.9")
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(None)), \
                    mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=moved), \
                    mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", side_effect=OSError("connection reset")):
                rc = service.run_api_request(
                    {"operation": "set-ssh", "params": {
                        "config": str(config_path), "action": "enable", "password": "secret", "airport_mac": DEVICE_AIRPORT_MAC,
                    }},
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        self.assertEqual(self.assert_single_terminal_event(collector, "error")["debug"]["current_host"], "root@10.0.0.9")

    def test_an_operation_whose_device_was_not_found_elsewhere_reports_no_new_address(self) -> None:
        rc, collector, probed, _locate, _saved = self.run_set_ssh_with_the_saved_mac(DEVICE_AIRPORT_MAC, located=LocateResult("not_found"))

        self.assertEqual(rc, 0)
        self.assertEqual(probed, ["root@10.0.0.2"])
        self.assertNotIn("current_host", self.assert_single_terminal_event(collector, "result")["payload"])

    def run_set_ssh_status_learning(self, params: dict[str, object], *, acp_reachable: bool = True):
        collector = CollectingSink()
        named = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC, airport_name="Gregory's Capsule")
        read = mock.Mock(return_value=named)
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", read), \
                    mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=SetSshStatusResult(
                        host="10.0.0.2", acp_port_reachable=acp_reachable, ssh_port_reachable=True,
                    )):
                rc = service.run_api_request(
                    {"operation": "set-ssh", "params": {"config": str(config_path), "action": "status", **params}},
                    collector.sink,
                )
        self.assertEqual(rc, 0)
        return self.assert_single_terminal_event(collector, "result")["payload"], read

    def test_the_ssh_status_check_learns_a_saved_device_without_a_mac(self) -> None:
        # The app runs it for each saved device it sees at its address, so an
        # old profile learns its MAC before DHCP moves the device.
        payload, read = self.run_set_ssh_status_learning({"password": "secret"})

        read.assert_called_once_with("root@10.0.0.2", "secret", attempts=1)
        self.assertEqual(payload["airport_mac"], DEVICE_AIRPORT_MAC)
        self.assertEqual(payload["airport_instance_name"], "Gregory's Capsule")
        self.assertEqual(payload["airport_host_label"], "gregorys-capsule")

    def test_the_ssh_status_check_reads_nothing_more_it_does_not_need(self) -> None:
        cases = {
            "no password": ({}, True, []),
            "acp closed": ({"password": "secret"}, False, []),
            # A saved MAC: the follow's read already reported the device.
            "saved mac": ({"password": "secret", "airport_mac": DEVICE_AIRPORT_MAC}, True,
                          [mock.call("root@10.0.0.2", "secret", attempts=2)]),
        }
        for case, (params, acp_reachable, calls) in cases.items():
            with self.subTest(case=case):
                _payload, read = self.run_set_ssh_status_learning(params, acp_reachable=acp_reachable)
                self.assertEqual(read.call_args_list, calls)

    def test_the_device_identity_reaches_the_app_when_the_operation_fails(self) -> None:
        # A result carries it in its payload (the SSH status check above).
        collector = CollectingSink()
        named = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC, airport_name="Office")
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=named), \
                    mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", side_effect=OSError("connection reset")):
                rc = service.run_api_request(
                    {"operation": "set-ssh", "params": {
                        "config": str(config_path), "action": "enable", "password": "secret", "airport_mac": DEVICE_AIRPORT_MAC,
                    }},
                    collector.sink,
                )
        self.assertEqual(rc, 1)
        debug = self.assert_single_terminal_event(collector, "error")["debug"]
        self.assertEqual((debug["airport_mac"], debug["airport_instance_name"], debug["airport_host_label"]), (DEVICE_AIRPORT_MAC, "Office", "office"))

    def test_a_malformed_saved_mac_is_refused(self) -> None:
        rc, collector, probed, locate, _saved = self.run_set_ssh_with_the_saved_mac("80:ea", located=LocateResult("not_found"))

        self.assertEqual(rc, 1)
        self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "validation_failed")
        locate.assert_not_called()
        self.assertEqual(probed, [])

    def test_set_ssh_enable_requires_reboot_confirmation(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch(
                "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                return_value=SetSshStatusResult(
                    host="10.0.0.2",
                    acp_port_reachable=True,
                    ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused",
                ),
            ):
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect) as tcp_connect_error, \
                        mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                    rc = service.run_api_request(
                        {
                            "operation": "set-ssh",
                            "params": {
                                "config": str(config_path),
                                "action": "enable",
                                "password": "secret",
                            },
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        # ACP answered before the reboot was offered; nothing was changed.
        self.assertEqual([call.args[1] for call in tcp_connect_error.call_args_list], [5009, 22, 5009])
        enable_ssh.assert_not_called()
        details = self.assert_confirmation(
            collector,
            "ssh_access.enable_reboot",
            {
                "host": "10.0.0.2",
                "device_name": "10.0.0.2",
                "requires_reboot": True,
            },
        )
        self.assertEqual(details["context"]["host"], "root@10.0.0.2")
        self.assertEqual(details["context"]["device_name"], "10.0.0.2")
        self.assertNotIn("secret", json.dumps(collector.events))
        self.assertEqual(self._telemetry_client.emit.call_count, 2)
        started = self._telemetry_client.emit.call_args_list[0]
        finished = self._telemetry_client.emit.call_args_list[1]
        self.assertEqual(started.args, ("set_ssh_started",))
        self.assertEqual(started.kwargs["options"]["action"], "enable")
        self.assertEqual(finished.args, ("set_ssh_finished",))
        self.assertEqual(finished.kwargs["result"], "confirmation_required")

    def test_set_ssh_enable_stops_when_macos_denies_local_network_access(self) -> None:
        # With SSH off, nothing else could show that macOS blocks the ACP connect.
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status") as probe, \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                rc = service.run_api_request(
                    {
                        "operation": "set-ssh",
                        "params": {
                            "config": str(config_path),
                            "action": "enable",
                            "password": "secret",
                            "macos_local_network_preflight_result": "denied",
                            "macos_local_network_preflight_duration_ms": 4,
                            "macos_local_network_preflight_service": "_airport._tcp",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        probe.assert_not_called()
        enable_ssh.assert_not_called()
        self.assertEqual(collector.events_of_type("stage")[-1]["stage"], "local_network_preflight")
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "local_network_permission_denied")
        self.assertIn("open_system_settings", error["recovery"]["action_ids"])
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["stage"], "local_network_preflight")
        self.assertEqual(finished["options"]["macos_local_network_preflight_result"], "denied")

    def test_every_operation_records_what_the_app_sees_about_itself(self) -> None:
        # The app sends it with every request, so telemetry shows whether other
        # copies or an update explain a block on operations with no preflight.
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch(
                "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                return_value=SetSshStatusResult(
                    host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused"),
            ):
                rc = service.run_api_request(
                    {
                        "operation": "set-ssh",
                        "params": {
                            "config": str(config_path),
                            "action": "disable",
                            "password": "secret",
                            "macos_app_other_copies": 2,
                            "macos_app_just_updated": True,
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 0)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["options"]["macos_app_other_copies"], 2)
        self.assertIs(finished["options"]["macos_app_just_updated"], True)

    def test_set_ssh_status_and_disable_go_on_whatever_macos_answered(self) -> None:
        # Only enabling needs the app's own ACP connect; a status check and
        # disabling show a block themselves.
        for action in ("status", "disable"):
            with self.subTest(action=action):
                collector = CollectingSink()
                with tempfile.TemporaryDirectory() as tmp:
                    config_path = Path(tmp) / ".env"
                    config_path.write_text("TC_HOST=root@10.0.0.2\n")
                    with mock.patch(
                        "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                        return_value=SetSshStatusResult(
                    host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused"),
                    ) as probe:
                        rc = service.run_api_request(
                            {
                                "operation": "set-ssh",
                                "params": {
                                    "config": str(config_path),
                                    "action": action,
                                    "password": "secret",
                                    "macos_local_network_preflight_result": "denied",
                                },
                            },
                            collector.sink,
                        )
                self.assertEqual(rc, 0)
                probe.assert_called_once()
                self.assertNotIn("local_network_preflight", [event["stage"] for event in collector.events_of_type("stage")])
                self.assertEqual(collector.events_of_type("error"), [])

    def test_set_ssh_enable_goes_on_when_macos_allows_local_network_access(self) -> None:
        for result in ("allowed", "unknown"):
            with self.subTest(result=result):
                collector = CollectingSink()
                with tempfile.TemporaryDirectory() as tmp:
                    config_path = Path(tmp) / ".env"
                    config_path.write_text("TC_HOST=root@10.0.0.2\n")
                    with mock.patch(
                        "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                        return_value=SetSshStatusResult(
                    host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused"),
                    ), mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                            mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"):
                        service.run_api_request(
                            {
                                "operation": "set-ssh",
                                "params": {
                                    "config": str(config_path),
                                    "action": "enable",
                                    "password": "secret",
                                    "macos_local_network_preflight_result": result,
                                },
                            },
                            collector.sink,
                        )
                # It reaches the reboot confirmation as without a preflight.
                self.assert_confirmation(collector, "ssh_access.enable_reboot", {
                    "host": "10.0.0.2", "device_name": "10.0.0.2", "requires_reboot": True,
                })

    def test_set_ssh_enable_never_offers_a_reboot_to_a_device_whose_acp_does_not_answer(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch(
                "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                return_value=SetSshStatusResult(host="10.0.0.2", acp_port_reachable=False, ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused"),
            ), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                rc = service.run_api_request(
                    {"operation": "set-ssh", "params": {"config": str(config_path), "action": "enable", "password": "secret"}},
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        enable_ssh.assert_not_called()
        # The only terminal event says the saved address does not answer: no confirmation.
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_unreachable")
        self.assertIn("Could not connect to ACP.\nNo answer from 10.0.0.2:5009.", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "device_unreachable")
        self.assertEqual(self._telemetry_client.emit.call_args_list[-1].kwargs["result"], "failure")

    def test_set_ssh_enable_with_acp_timing_out_while_ssh_port_refuses_says_to_unplug_the_device(self) -> None:
        # The device answers at its saved address, so the app must not look
        # for it elsewhere as it does for device_unreachable.
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch(
                "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                return_value=SetSshStatusResult(host="10.0.0.2", acp_port_reachable=False, ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused"),
            ), \
                    mock.patch(
                        "timecapsulesmb.checks.connection.tcp_connect_error",
                        side_effect=lambda _host, port, _timeout: "Connection refused" if port == 22 else "timed out",
                    ), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                rc = service.run_api_request(
                    {"operation": "set-ssh", "params": {"config": str(config_path), "action": "enable", "password": "secret"}},
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        enable_ssh.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "acpd_broken")
        self.assertIn("its AirPort service does not.\nAirPort ACP port 5009 does not answer at 10.0.0.2", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "acpd_broken")
        self.assertEqual(error["recovery"]["actions"][0], "Unplug the device, wait 10 seconds and plug it back in.")
        # The dashboard offers Checkup, whose SSH check gives the same verdict
        # (checks.connection), not "not answering".
        self.assertEqual(error["recovery"]["action_ids"], ["run_checkup"])
        self.assertEqual(error["recovery"]["suggested_operation"], "doctor")

    def run_set_ssh_enable_at_a_stuck_address(self, located: LocateResult):
        """set-ssh enable for a profile saved at .2 with its MAC, where ACP's
        port drops every connect and port 22 refuses; .9 answers both."""
        collector = CollectingSink()
        acp_connects: list[str] = []

        def connect(host: str, port: int, _timeout: float) -> str | None:
            acp_connects.append(host)
            if port == 22:
                return "[Errno 61] Connection refused"
            return None if host == "10.0.0.9" else "timed out"

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp",
                            side_effect=lambda host, *_a, **_k: acp_reading(True if host.endswith(".9") else None)), \
                    mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=located) as locate, \
                    mock.patch(
                        "timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status",
                        side_effect=lambda host: SetSshStatusResult(
                            host=host.removeprefix("root@"), acp_port_reachable=False, ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused",
                        ),
                    ), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=connect), \
                    mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                rc = service.run_api_request(
                    {"operation": "set-ssh", "params": {
                        "config": str(config_path), "action": "enable", "password": "secret", "airport_mac": DEVICE_AIRPORT_MAC,
                    }},
                    collector.sink,
                )
        enable_ssh.assert_not_called()
        return rc, collector, locate, acp_connects

    def test_set_ssh_enable_looks_for_the_saved_device_before_calling_its_acpd_stuck(self) -> None:
        # What answers on port 22 at the saved address may be another host
        # that took it: the saved MAC is looked for first (load_request_config).
        moved = LocateResult("found", host="root@10.0.0.9", address="10.0.0.9")
        rc, collector, locate, acp_connects = self.run_set_ssh_enable_at_a_stuck_address(moved)

        self.assertEqual(rc, 1)
        self.assertEqual(locate.call_args.args[0], DEVICE_AIRPORT_MAC)
        self.assertEqual(locate.call_args.kwargs["trigger"], "unreachable")
        # The reboot is offered at the address the device answers at now.
        self.assertEqual(set(acp_connects), {"10.0.0.9"})
        self.assert_confirmation(collector, "ssh_access.enable_reboot", {"host": "10.0.0.9"})

    def test_set_ssh_enable_reports_a_stuck_acpd_where_the_saved_device_was_not_found_elsewhere(self) -> None:
        rc, collector, locate, acp_connects = self.run_set_ssh_enable_at_a_stuck_address(LocateResult("not_found"))

        self.assertEqual(rc, 1)
        locate.assert_called_once()
        # ACP three times, port 22, then both once more before saying unplug.
        self.assertEqual(acp_connects, ["10.0.0.2"] * 6)
        self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "acpd_broken")

    def test_set_ssh_enable_that_loses_acp_while_writing_says_what_stopped(self) -> None:
        # ACP answered and the reboot was confirmed: the device is there, so
        # this is not an address problem.
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            initial_status = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused")
            params = {"config": str(config_path), "action": "enable", "password": "secret"}
            first_collector = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                service.run_api_request({"operation": "set-ssh", "params": params}, first_collector.sink)
            params["confirmation_id"] = self.assert_confirmation(first_collector, "ssh_access.enable_reboot")["confirmation_id"]

            collector = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug", side_effect=ACPConnectionError("ACP connection closed")), \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device") as reboot:
                rc = service.run_api_request({"operation": "set-ssh", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        reboot.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "acp_stopped_answering")
        self.assertEqual(
            error["message"],
            "The device's AirPort service stopped answering while SSH was being turned on.\nACP connection closed",
        )
        # The password was accepted by then: its card is not this one's.
        self.assertEqual(error["recovery"]["localization_key"], "acp_stopped_answering")

    def test_set_ssh_enable_asks_the_other_question_where_ssh_answers_nobody(self) -> None:
        for port_error, presentation in (("timed out", "configure.enable_ssh_reboot_unanswered"),
                                         ("[Errno 61] Connection refused", "ssh_access.enable_reboot")):
            status = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False, ssh_port_error=port_error)
            collector = CollectingSink()
            with self.subTest(port_error=port_error), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=status), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                               side_effect=lambda _host, port, _timeout, port_error=port_error: port_error if port == 22 else None), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug:
                config_path = Path(tmp) / ".env"
                config_path.write_text("TC_HOST=root@10.0.0.2\n")
                service.run_api_request({"operation": "set-ssh", "params": {
                    "config": str(config_path), "action": "enable", "password": "secret"}}, collector.sink)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual((error["code"], error["details"]["presentation_id"]), ("confirmation_required", presentation))
                self.assertEqual("SSH on 10.0.0.2 did not answer." in error["details"]["message"], port_error == "timed out")
                set_dbug.assert_not_called()

    def test_configure_names_what_failed_when_acp_is_not_what_did(self) -> None:
        # Each failed step has its own code and card; "No AirPort ACP service
        # responded" and "Verify the admin password" are for their own causes.
        # Nobody answers after the port opened: nothing names a cause.
        turned_down = "[Errno 1] Operation not permitted"
        lost = ACPConnectError("Could not connect to ACP on 10.0.0.2:5009: timed out", error="timed out")
        for name, ssh, later, write, code, prefix, card in (
            ("this Mac blocks port 22 alone", turned_down, None, None, "local_network_filtered",
             f"Failed to enable SSH via ACP: {local_network_filtered_message()}", "local_network_filtered"),
            ("the device went silent before the write", "timed out", "timed out", lost, "device_unreachable",
             "Failed to enable SSH via ACP: Could not connect to ACP.", "device_unreachable"),
            ("the connection was lost for a moment", "[Errno 61] Connection refused", None, lost, "acp_connection_lost",
             "Failed to enable SSH via ACP: The connection to the device's AirPort service failed", "acp_connection_lost"),
            ("ACPd took the request and went silent", "[Errno 61] Connection refused", None, ACPConnectionError("ACP receive failed"),
             "acp_stopped_answering", "Failed to enable SSH via ACP: The device's AirPort service stopped answering", "acp_stopped_answering"),
        ):
            probed = unreachable_probed_state()
            probed = replace(probed, probe_result=replace(probed.probe_result, ssh_port_error=ssh))
            # ACP's own look and the diagnosis' find it open.
            acp_looks, collector = iter([None, None]), CollectingSink()
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probed), \
                    mock.patch("timecapsulesmb.app.ops.configure.require_enable_ssh_confirmation"), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                               side_effect=lambda _host, port, _timeout, ssh=ssh, later=later, looks=acp_looks: (
                                   ssh if port == 22 else next(looks, later))), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug", side_effect=write), \
                    mock.patch("timecapsulesmb.core.install.sys.platform", "darwin"), \
                    mock.patch("timecapsulesmb.transport.errors.sys.platform", "darwin"):
                service.run_api_request({"operation": "configure", "params": {
                    "config": str(Path(tmp) / ".env"), "host": "root@10.0.0.2", "password": "pw"}}, collector.sink)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code, error["message"])
                self.assertTrue(error["message"].startswith(prefix), error["message"])
                self.assertEqual(error["recovery"]["localization_key"], card)
                self.assertFalse(any("password" in step for step in error["recovery"]["actions"]))

    def test_set_ssh_confirmed_enable_returns_normalized_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            initial_status = SetSshStatusResult(
                host="10.0.0.2",
                acp_port_reachable=True,
                ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused",
            )
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                first_collector = CollectingSink()
                rc = service.run_api_request(
                    {
                        "operation": "set-ssh",
                        "params": {
                            "config": str(config_path),
                            "action": "enable",
                            "password": "secret",
                        },
                    },
                    first_collector.sink,
                )
                self.assertEqual(rc, 1)
            confirmation_id = self.assert_confirmation(first_collector, "ssh_access.enable_reboot")["confirmation_id"]

            # The confirmed run goes through the real enable path, where the
            # confirmation is checked once ACP answers: it must be accepted.
            confirmed_collector = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as reboot:
                rc = service.run_api_request(
                    {
                        "operation": "set-ssh",
                        "params": {
                            "config": str(config_path),
                            "action": "enable",
                            "password": "secret",
                            "confirmation_id": confirmation_id,
                        },
                    },
                    confirmed_collector.sink,
                )

        self.assertEqual(rc, 0)
        set_dbug.assert_called_once_with("10.0.0.2", "secret", DBUG_SSH_VALUE, log=mock.ANY, timeout=25.0, on_sending=mock.ANY)
        self.assertEqual(reboot.call_args.args, ("10.0.0.2", "secret"))
        self.assertTrue(reboot.call_args.kwargs["wait"])
        payload = self.assert_single_terminal_event(confirmed_collector, "result")["payload"]
        self.assertEqual(payload["action"], "enable_ssh")
        self.assertTrue(payload["ssh_port_reachable"])
        self.assertTrue(payload["ssh_final_reachable"])
        self.assertFalse(payload["ssh_disabled_likely"])
        self.assertIsNone(payload["ssh_port_error"])
        self.assertEqual(payload["summary"], "SSH is configured.")
        self.assertEqual(payload["summary_key"], "ssh.configured")
        self.assertNotIn("secret", json.dumps(confirmed_collector.events))

    def test_set_ssh_enable_timeout_uses_specific_gui_error_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\nTC_PASSWORD=secret\n")
            initial_status = SetSshStatusResult(
                host="10.0.0.2",
                acp_port_reachable=True,
                ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused",
            )
            first_collector = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                rc = service.run_api_request(
                    {
                        "operation": "set-ssh",
                        "params": {
                            "config": str(config_path),
                            "action": "enable",
                            "password": "secret",
                        },
                    },
                    first_collector.sink,
                )
            self.assertEqual(rc, 1)
            confirmation_id = self.assert_confirmation(first_collector, "ssh_access.enable_reboot")["confirmation_id"]

            collector = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status):
                with mock.patch(
                    "timecapsulesmb.app.ops.set_ssh.enable_set_ssh",
                    side_effect=RebootFlowError(SSH_ENABLE_TIMEOUT_MESSAGE, code="ssh_enable_timeout",
                                                result="did_not_come_back_up"),
                ):
                    rc = service.run_api_request(
                        {
                            "operation": "set-ssh",
                            "params": {
                                "config": str(config_path),
                                "action": "enable",
                                "password": "secret",
                                "confirmation_id": confirmation_id,
                            },
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "ssh_enable_timeout")
        self.assertEqual(error["message"], "Failed to enable SSH via ACP: SSH did not open after enabling via ACP.")
        self.assertEqual(error["recovery"]["localization_key"], "ssh_enable_timeout")
        self.assertTrue(error["recovery"]["retryable"])
        self.assertNotIn("secret", json.dumps(collector.events))

    def test_set_ssh_enable_for_a_saved_address_off_this_macs_network_says_so(self) -> None:
        # The Mac moved to another network since the device was saved: said
        # before any reboot is offered.
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            initial_status = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=False, ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused")
            params = {"config": str(config_path), "action": "enable", "password": "secret"}
            collector = CollectingSink()
            elsewhere = (LocalInterfaceNetwork("en0", "192.168.20.5", ipaddress.ip_network("192.168.20.0/24")),)
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=NetworkPlace(elsewhere, ())), \
                    mock.patch("timecapsulesmb.core.install.sys.platform", "darwin"), \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as reboot:
                rc = service.run_api_request({"operation": "set-ssh", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        reboot.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_off_network")
        self.assertIn("10.0.0.2 is not on this Mac's network (192.168.20.0/24)", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "device_off_network")
        self.assertEqual(error["recovery"]["title"], "Device not on this Mac's network")

    def run_set_ssh_with_no_route(self, no_route: str, action: str):
        """SSH Access where every connect to the device gets `no_route`, with
        the profile's MAC; the device is found nowhere else. Returns the error
        and that lookup."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            params = {"config": str(config_path), "action": action, "password": "secret", "airport_mac": "24:a0:74:74:79:08"}
            collector = CollectingSink()
            # The port probe never looks again: the request's lookup ran seconds before.
            preflight_locate = mock.Mock(side_effect=AssertionError("looked up twice"))
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=no_route), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=no_route), \
                    mock.patch("timecapsulesmb.checks.connection.on_a_mac", return_value=True), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.locate_airport", preflight_locate), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=AirportAcpReading(
                        password_matches=None, error=f"Could not connect to ACP on 10.0.0.2:5009: {no_route}",
                    )), \
                    mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=LocateResult("not_moved")) as locate, \
                    mock.patch("timecapsulesmb.core.install.sys.platform", "darwin"), \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as reboot, \
                    mock.patch.dict(os.environ, {"TCAPSULE_CLIENT": "macos_gui"}):
                rc = service.run_api_request({"operation": "set-ssh", "params": params}, collector.sink)
        self.assertEqual(rc, 1)
        reboot.assert_not_called()
        return self.assert_single_terminal_event(collector, "error"), locate

    def test_ssh_access_from_an_app_this_mac_refuses_shows_that_card(self) -> None:
        # The look at port 22 failed on this Mac: SSH may well be on, so
        # turning it off must not say that it is off already.
        for action in ("enable", "disable"):
            with self.subTest(action=action):
                error, locate = self.run_set_ssh_with_no_route(TURNED_DOWN, action)
                if action == "enable":
                    locate.assert_called_once()
                self.assertEqual(error["code"], "acp_no_route")
                # The app's helper names the app, not a terminal.
                self.assertIn("This Mac did not let TimeCapsuleSMB connect to 10.0.0.2.", error["message"])
                self.assertNotIn("Terminal", error["message"])
                self.assertEqual(error["recovery"]["localization_key"], "acp_no_route")
                self.assertEqual(error["recovery"]["action_ids"], ["open_system_settings", "retry"])
                # SSH Access retries its own operation; the card names no other one.
                self.assertIsNone(error["recovery"]["suggested_operation"])

    def test_ssh_access_to_a_device_nobody_answered_for_is_not_answering(self) -> None:
        # A device that is off or gone gets no route too, once this Mac has
        # looked for it.
        for action in ("enable", "disable"):
            with self.subTest(action=action):
                error, _locate = self.run_set_ssh_with_no_route("[Errno 65] No route to host", action)
                self.assertEqual(error["code"], "device_unreachable")

    def test_set_ssh_rejected_admin_password_uses_auth_failed_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            config_path.write_text("TC_HOST=root@10.0.0.2\n")
            initial_status = SetSshStatusResult(
                host="10.0.0.2",
                acp_port_reachable=True,
                ssh_port_reachable=False, ssh_port_error="[Errno 61] Connection refused",
            )
            first_collector = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                rc = service.run_api_request(
                    {
                        "operation": "set-ssh",
                        "params": {
                            "config": str(config_path),
                            "action": "enable",
                            "password": "secret",
                        },
                    },
                    first_collector.sink,
                )
            self.assertEqual(rc, 1)
            confirmation_id = self.assert_confirmation(first_collector, "ssh_access.enable_reboot")["confirmation_id"]

            collector = CollectingSink()
            with mock.patch("timecapsulesmb.app.ops.set_ssh.probe_set_ssh_status", return_value=initial_status):
                with mock.patch(
                    "timecapsulesmb.app.ops.set_ssh.enable_set_ssh",
                    side_effect=ACPAuthError("ACP command failed with error_code -0x10"),
                ):
                    rc = service.run_api_request(
                        {
                            "operation": "set-ssh",
                            "params": {
                                "config": str(config_path),
                                "action": "enable",
                                "password": "secret",
                                "confirmation_id": confirmation_id,
                            },
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertEqual(error["message"], "The AirPort admin password did not work.")
        self.assertEqual(error["recovery"]["action_ids"], ["replace_password"])
        self.assertNotIn("secret", json.dumps(collector.events))

    def test_ssh_access_operation_is_removed(self) -> None:
        collector = CollectingSink()

        rc = service.run_api_request(
            {
                "operation": "ssh-access",
                "params": {
                    "action": "status",
                },
            },
            collector.sink,
        )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unknown_operation")

    def test_configure_enable_ssh_false_fails_without_confirmation(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()):
                with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                    rc = service.run_api_request(
                        {
                            "operation": "configure",
                            "params": {
                                "config": str(config_path),
                                "host": "root@10.0.0.2",
                                "password": "secret",
                                "enable_ssh": False,
                            },
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        enable_ssh.assert_not_called()
        self.assertFalse(config_path.exists())
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "remote_error")
        self.assertNotEqual(error.get("details", {}).get("presentation_id"), "configure.enable_ssh_reboot")

    def test_configure_reports_acp_auth_failure_without_writing_env(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            params = {
                "config": str(config_path),
                "host": "root@10.0.0.2",
                "password": "badpw",
            }
            params["confirmation_id"] = self.confirmation_id_for(
                "configure",
                params,
                {
                    "host": "root@10.0.0.2",
                    "device_name": "10.0.0.2",
                    "requires_reboot": True,
                    "ssh_action": "enable", "ssh_silent": False, "airport_mac": None,
                },
            )
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()):
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                    with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug", side_effect=ACPAuthError("bad password")):
                        rc = service.run_api_request(
                            {
                                "operation": "configure",
                                "params": params,
                            },
                            collector.sink,
                        )

        self.assertEqual(rc, 1)
        self.assertFalse(config_path.exists())
        self.assertEqual(collector.events_of_type("error")[0]["code"], "auth_failed")
        self.assertEqual(collector.events_of_type("error")[0]["recovery"]["suggested_operation"], "configure")
        self.assertEqual(collector.events_of_type("error")[0]["recovery"]["action_ids"], ["replace_password"])
        self.assertNotIn("badpw", json.dumps(collector.events))

    def test_configure_reports_ssh_auth_rejection_as_password_failure_without_writing_env(self) -> None:
        collector = CollectingSink()
        ssh_error = "root@192.168.1.162: Permission denied (publickey,password,keyboard-interactive)."
        probe_state = ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.AUTH_REJECTED,
                error=ssh_error,
                os_name="",
                os_release="",
                arch="",
                elf_endianness="unknown",
            ),
            compatibility=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            # The AirPort service rejects it too: the password is wrong.
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probe_state), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(False)):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@192.168.1.162",
                            "password": "badpw",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        self.assertFalse(config_path.exists())
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertEqual(error["message"], "The AirPort admin password did not work.")
        self.assertEqual(error["debug"]["exception"], ssh_error)
        self.assertEqual(error["recovery"]["title"], "AirPort password rejected")
        self.assertEqual(error["recovery"]["localization_key"], "configure.auth_failed")
        self.assertEqual(error["recovery"]["suggested_operation"], "configure")
        self.assertEqual(error["recovery"]["action_ids"], ["replace_password"])
        self.assertNotIn("badpw", json.dumps(collector.events))

    def test_configure_reports_each_ssh_login_failure_with_its_own_code(self) -> None:
        # The same failures deploy names: a connection the device dropped
        # before login, or a device that logged in but could not be read.
        # Each card says what to do; remote_error's says only to try again.
        # Add Device has no saved device for a Checkup, so no card offers one.
        cases = (
            (SshAccessStatus.TRANSPORT_FAILED, KEX_CLOSED_ERROR, "ssh_transport_failed", "ssh_transport_failed"),
            (SshAccessStatus.TRANSPORT_FAILED, "Connection closed by 10.0.0.2 port 22", "ssh_transport_failed",
             "ssh_transport_failed"),
            (SshAccessStatus.DEVICE_PROBE_FAILED, "Failed to determine remote device OS compatibility.",
             "device_probe_failed", "configure.device_probe_failed"),
            (SshAccessStatus.CLIENT_FAILED, "Upgrade OpenSSH", "ssh_client_failed", "ssh_client_failed"),
        )
        for status, message, code, key in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as tmp:
                collector = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state",
                                return_value=failed_probe_state(status, message)):
                    rc = service.run_api_request(
                        {"operation": "configure",
                         "params": {"config": str(Path(tmp) / ".env"), "host": "root@10.0.0.2", "password": "pw"}},
                        collector.sink,
                    )
                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code)
                self.assertEqual(error["recovery"]["localization_key"], key)
                self.assertNotIn("run_checkup", error["recovery"]["action_ids"])
                self.assertFalse(any("Checkup" in step for step in error["recovery"]["actions"]))
                self.assertFalse((Path(tmp) / ".env").exists())

    def test_configure_tells_a_password_the_device_has_not_applied(self) -> None:
        # SSH rejects the password the AirPort service accepts: Add Device
        # says to restart the device, not to re-enter a password that works.
        probe_state = failed_probe_state(SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR)
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probe_state), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(True)):
                rc = service.run_api_request(
                    {"operation": "configure",
                     "params": {"config": str(config_path), "host": "root@10.0.0.2", "password": "pw"}},
                    collector.sink,
                )
            self.assertFalse(config_path.exists())

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "ssh_password_not_applied")
        self.assertEqual(error["message"], SSH_PASSWORD_NOT_APPLIED_MESSAGE)
        self.assertIn("AirPort Utility", error["recovery"]["actions"][0])
        self.assertNotIn("replace_password", error["recovery"]["action_ids"])

    def test_configure_reports_ssh_algorithm_failure_without_password_rejection(self) -> None:
        collector = CollectingSink()
        ssh_error = (
            "Unable to negotiate with 192.168.200.214 port 22: no matching MAC found. "
            "Their offer: hmac-md5,hmac-sha1,hmac-ripemd160,hmac-ripemd160@openssh.com,hmac-sha1-96,hmac-md5-96"
        )
        probe_state = ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.ALGORITHM_NEGOTIATION_FAILED,
                error=ssh_error,
                os_name="",
                os_release="",
                arch="",
                elf_endianness="unknown",
            ),
            compatibility=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probe_state):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@192.168.200.214",
                            "password": "pw",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        self.assertFalse(config_path.exists())
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "ssh_compatibility_failed")
        self.assertEqual(error["recovery"]["title"], "SSH connection could not be set up")
        self.assertNotEqual(error["recovery"]["title"], "AirPort password rejected")
        self.assertNotIn("replace_password", error["recovery"]["action_ids"])
        self.assertIn("no matching MAC found", error["message"])

    def test_configure_preserves_local_ssh_failures_through_probe_service_and_api(self) -> None:
        failures = (
            SshClientConfigError("Local SSH client is OpenSSH_8.0; OpenSSH 8.4 or newer is required."),
            SshClientStoppedError(signal.SIGTERM),
        )
        for failure in failures:
            for original in (None, "TC_HOST=root@192.0.2.1\n"):
                with self.subTest(failure=type(failure).__name__, existing=original is not None), \
                     tempfile.TemporaryDirectory() as tmp:
                    collector = CollectingSink()
                    config_path = Path(tmp) / ".env"
                    if original is not None:
                        config_path.write_text(original)
                    # Keep the real probe, Configure service and error translation.
                    # Only the SSH boundary fails; the device's port is reachable.
                    with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value=None), \
                         mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=failure) as ssh, \
                         mock.patch("timecapsulesmb.device.probe.mac_network_filters") as filters, \
                         mock.patch("timecapsulesmb.services.configure.enable_ssh_and_reprobe") as enable, \
                         mock.patch("timecapsulesmb.services.reboot.reboot_device") as reboot:
                        rc = service.run_api_request(
                            {
                                "operation": "configure",
                                "params": {"config": str(config_path), "host": "root@192.0.2.1", "password": "pw"},
                            },
                            collector.sink,
                        )
                    self.assertEqual(rc, 1)
                    ssh.assert_called_once()
                    filters.assert_not_called()
                    enable.assert_not_called()
                    reboot.assert_not_called()
                    self.assertEqual(config_path.read_text() if config_path.exists() else None, original)
                    error = self.assert_single_terminal_event(collector, "error")
                    self.assertEqual((error["code"], error["message"]), ("ssh_client_failed", str(failure)))
                    recovery = error["recovery"]
                    self.assertEqual(recovery["localization_key"], "ssh_client_failed")
                    self.assertEqual(recovery["title"], "SSH on this Mac failed")
                    # A fault on this Mac: no step points at the device or a network filter.
                    steps = " ".join(recovery["actions"])
                    self.assertNotIn("unplug", steps.lower())
                    self.assertNotIn("VPN", steps)
                    self.assertEqual(recovery["action_ids"], [])
                    self.assertIsNone(recovery["suggested_operation"])
                    finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                    self.assertEqual(finished["error_code"], "ssh_client_failed")
                    self.assertIn("probe_ssh_status=client_failed", finished["error"])

    def test_configure_reports_a_connection_this_mac_dropped_and_what_could_filter_it(self) -> None:
        collector = CollectingSink()
        message = f"{LOCAL_NETWORK_FILTERED_MESSAGE} (ssh: connect to host 192.168.1.22 port 22: Bad file descriptor)"
        probe_state = ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.LOCAL_NETWORK_FILTERED,
                error=message,
                os_name="",
                os_release="",
                arch="",
                elf_endianness="unknown",
                mac_network_filters={"mac_vpn_services": ["(Connected) VPN (io.tailscale.ipn.macos)"]},
            ),
            compatibility=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=probe_state):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {"config": str(config_path), "host": "root@192.168.1.22", "password": "pw"},
                    },
                    collector.sink,
                )

            self.assertEqual(rc, 1)
            self.assertFalse(config_path.exists())
        error = collector.events_of_type("error")[0]
        self.assertEqual((error["code"], error["message"]), ("local_network_filtered", message))
        self.assert_local_network_filtered_recovery(error)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["error_code"], "local_network_filtered")
        self.assertIn("probe_ssh_status=local_network_filtered", finished["error"])
        self.assertIn("mac_vpn_services=[(Connected) VPN (io.tailscale.ipn.macos)]", finished["error"])

    def test_configure_reports_acp_port_preflight_connection_failure(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            params = {
                "config": str(config_path),
                "host": "root@10.0.0.99",
                "password": "pw",
            }
            params["confirmation_id"] = self.confirmation_id_for(
                "configure",
                params,
                {
                    "host": "root@10.0.0.99",
                    "device_name": "10.0.0.99",
                    "requires_reboot": True,
                },
            )
            # This Mac is on the address's network, so the failure is not explained by where it is.
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                    mock.patch("timecapsulesmb.checks.network.local_lan_networks", return_value=(LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)):
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="Connection refused"):
                    with mock.patch("timecapsulesmb.services.acp_ssh.time.sleep") as sleep:
                        with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                            rc = service.run_api_request(
                                {
                                    "operation": "configure",
                                    "params": params,
                                },
                                collector.sink,
                            )

        self.assertEqual(rc, 1)
        self.assertEqual(sleep.call_args_list, [mock.call(2.0), mock.call(2.0)])
        enable_ssh.assert_not_called()
        self.assertFalse(config_path.exists())
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "remote_error")
        self.assertEqual(error["recovery"]["title"], "AirPort not reachable at this address")
        self.assertEqual(error["recovery"]["localization_key"], "configure.remote_error.acp_port_probe")
        self.assertEqual(
            error["recovery"]["actions"][0],
            "Disable VPN or security software that routes local network traffic, then try again.",
        )
        self.assertIn("No AirPort ACP service responded", error["message"])
        # What to check is the stage's guidance, not the helper's message.
        self.assertIn("Check that the IP address is the Time Capsule or AirPort address.", error["recovery"]["actions"])
        self.assertNotIn("Check", error["message"])
        telemetry_error = self._telemetry_client.emit.call_args_list[-1].kwargs["error"]
        self.assertIn("acp_port_probe_attempts=3", telemetry_error)
        self.assertIn("acp_port_probe_last_error=Connection refused", telemetry_error)

    def test_configure_acp_probe_failure_telemetry_says_where_the_device_is(self) -> None:
        # A reset AirPort serving its own 10.0.1.0/24 while this Mac is on another LAN.
        record = {
            "name": "Time Capsule b67fdb",
            "hostname": "Time-Capsule-b67fdb.local",
            "service_type": "_airport._tcp.local.",
            "port": 5009,
            "ipv4": ["10.0.1.1", "169.254.155.34"],
            "ipv6": ["fe80::7273:cbff:feb2:71a2%en0"],
            "properties": {
                "syAP": "116", "raNm": "Apple Network b67fdb", "raNA": "1", "prob": "waCF;opNW;pubP;+",
                "waMA": "70-73-CB-B2-71-A2",
            },
            "fullname": "Time Capsule b67fdb._airport._tcp.local.",
        }
        mac_lan = (LocalInterfaceNetwork("en0", "192.168.1.170", ipaddress.ip_network("192.168.1.0/24")),)
        browse_diagnostics = BonjourQueryDiagnostics("zeroconf", ["_airport._tcp.local."], 2, 2, 0, 0)
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            params = {"config": str(Path(tmp) / ".env"), "selected_record": record, "password": "pw"}
            params["confirmation_id"] = self.confirmation_id_for(
                "configure",
                params,
                {"host": "root@10.0.1.1", "device_name": "Time Capsule b67fdb", "requires_reboot": True},
            )
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                    mock.patch("timecapsulesmb.services.acp_diagnostics.local_interface_networks", return_value=mac_lan), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=NetworkPlace(mac_lan, ())), \
                    mock.patch("timecapsulesmb.core.install.sys.platform", "darwin"), \
                    mock.patch(
                        "timecapsulesmb.services.acp_diagnostics.select_route_to_address",
                        return_value=RouteSelection("available", source="192.168.1.170"),
                    ), \
                    mock.patch(
                        "timecapsulesmb.discovery.bonjour.BonjourQuery.browse",
                        return_value=(BonjourDiscoverySnapshot([], []), browse_diagnostics),
                    ):
                rc = service.run_api_request({"operation": "configure", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_off_network")
        self.assertEqual(
            error["message"],
            "Could not connect to ACP. The device's address is not on this Mac's network.\n"
            "No answer from 10.0.1.1:5009. 10.0.1.1 is not on this Mac's network (192.168.1.0/24).",
        )
        self.assertEqual(error["recovery"]["localization_key"], "device_off_network")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["error_code"], "device_off_network")
        self.assertEqual(finished["stage"], "acp_port_probe")
        self.assertFalse(finished["acp_port_probe_succeeded"])
        self.assertEqual(finished["acp_port_probe_error_kinds"], ["timeout"] * 3)
        target = finished["acp_target_addresses"][0]
        self.assertEqual(
            (target["role"], target["address"], target["link"], target["route"]),
            ("target", "10.0.1.1", "off_link", "gateway"),
        )
        self.assertEqual(finished["local_networks"][0]["networks"][0]["network"], "192.168.1.0/24")
        self.assertTrue(finished["acp_record_flags"]["default_network_name"])
        self.assertNotIn("Apple Network", json.dumps(finished["acp_record_flags"]))
        # The device was looked for by its AirPort MAC, and is not on this network.
        follow = finished["execution"]["measurements"]["host_follow"][0]
        self.assertEqual(
            {key: follow[key] for key in ("trigger", "result", "candidates", "from_scope")},
            {"trigger": "acp_unreachable", "result": "not_found", "candidates": 0, "from_scope": "private"},
        )
        self.assertNotIn("192.168.1.170", json.dumps(finished, default=str))

    def test_configure_aborts_on_denied_macos_local_network_preflight_and_emits_telemetry(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            rc = service.run_api_request(
                {
                    "operation": "configure",
                    "params": {
                        "config": str(config_path),
                        "host": "root@10.0.0.99",
                        "password": "pw",
                        "macos_local_network_preflight_result": "denied",
                        "macos_local_network_preflight_duration_ms": 7,
                        "macos_local_network_preflight_service": "_airport._tcp",
                        "macos_local_network_preflight_error": "policy denied",
                    },
                },
                collector.sink,
            )

        self.assertEqual(rc, 1)
        self.assertFalse(config_path.exists())
        stages = collector.events_of_type("stage")
        self.assertEqual(stages[0]["stage"], "local_network_preflight")
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "local_network_permission_denied")
        self.assertIn("open_system_settings", error["recovery"]["action_ids"])
        telemetry = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(telemetry["stage"], "local_network_preflight")
        self.assertEqual(telemetry["options"]["macos_local_network_preflight_result"], "denied")
        telemetry_error = telemetry["error"]
        self.assertIn("macos_local_network_preflight_result=denied", telemetry_error)
        self.assertIn("macos_local_network_preflight_error=policy denied", telemetry_error)

    def test_configure_of_a_typed_host_with_no_route_and_nothing_showing_it_is_up_stays_generic(self) -> None:
        # No route alone never decides a Local Network block: a typed host comes
        # with no Bonjour record and no saved MAC, and a device that is off or
        # gone gets no route too. With a record, the block is shown
        # (test_configure_service).
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            params = {
                "config": str(config_path),
                "host": "root@10.0.0.99",
                "password": "pw",
            }
            params["confirmation_id"] = self.confirmation_id_for(
                "configure",
                params,
                {
                    "host": "root@10.0.0.99",
                    "device_name": "10.0.0.99",
                    "requires_reboot": True,
                },
            )
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()), \
                    mock.patch("timecapsulesmb.checks.network.local_lan_networks", return_value=(LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)):
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="[Errno 65] No route to host"):
                    with mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"):
                        rc = service.run_api_request(
                            {
                                "operation": "configure",
                                "params": params,
                            },
                            collector.sink,
                        )

        self.assertEqual(rc, 1)
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "remote_error")
        self.assertEqual(
            error["message"],
            # The dashboard counts these by this prefix, whitespace collapsed.
            "No AirPort ACP service responded at this address: Could not connect to ACP.\nNo answer from 10.0.0.99:5009.",
        )
        self.assertNotEqual(error["recovery"]["localization_key"], "local_network_permission_denied")
        self.assertFalse(config_path.exists())
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["error_code"], "remote_error")
        self.assertIn("stage=acp_port_probe", finished["error"])
        self.assertIn("acp_port_probe_last_error=[Errno 65] No route to host", finished["error"])

    def test_configure_reports_unsupported_device(self) -> None:
        collector = CollectingSink()
        unsupported_state = ProbedDeviceState(
            probe_result=probed_state().probe_result,
            compatibility=unsupported_compatibility(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unsupported_state):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {
                            "config": str(config_path),
                            "host": "root@10.0.0.2",
                            "password": "pw",
                        },
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        self.assertFalse(config_path.exists())
        self.assertEqual(collector.events_of_type("error")[0]["code"], "unsupported_device")

    def test_configure_rejects_unsupported_selected_record_syap_before_probe_or_confirmation(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state") as probe:
                with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                    rc = service.run_api_request(
                        {
                            "operation": "configure",
                            "params": {
                                "config": str(config_path),
                                "selected_record": {
                                    "name": "Living Room Express",
                                    "hostname": "living-room-express.local.",
                                    "service_type": "_airport._tcp.local.",
                                    "port": 5009,
                                    "ipv4": ["10.0.0.40"],
                                    "ipv6": [],
                                    "properties": {"syAP": "115"},
                                    "fullname": "Living Room Express._airport._tcp.local.",
                                },
                                "password": "pw",
                            },
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        self.assertFalse(config_path.exists())
        probe.assert_not_called()
        enable_ssh.assert_not_called()
        # The model check needs the resolved target, so the record's address
        # was tried first: a TCP connect to the ACP port, no ACP message.
        self._record_acp_probe.assert_called_once_with("10.0.0.40", 5009)
        self.assertEqual(collector.events_of_type("confirmation_required"), [])
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unsupported_device")
        self.assertIn("syAP 115", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "configure.unsupported_device")
        self.assertFalse(error["recovery"]["retryable"])
        self.assertEqual(error["debug"]["stage"], "check_device_model")
        # Telemetry keeps what the record advertised.
        self.assertEqual(error["debug"]["selected_bonjour_record"]["properties"], {"syAP": "115"})

    def test_configure_rejects_airport_express_found_by_probe(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            with mock.patch(
                "timecapsulesmb.app.ops.configure.probe_connection_state",
                return_value=airport_express_probed_state(),
            ):
                rc = service.run_api_request(
                    {
                        "operation": "configure",
                        "params": {"config": str(config_path), "host": "root@10.0.0.40", "password": "pw"},
                    },
                    collector.sink,
                )

        self.assertEqual(rc, 1)
        self.assertFalse(config_path.exists())
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unsupported_device")
        self.assertIn("ar7240 processor", error["message"])

    def test_configure_ssh_enable_timeout_uses_specific_gui_error_code(self) -> None:
        collector = CollectingSink()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / ".env"
            params = {
                "config": str(config_path),
                "host": "root@10.0.0.2",
                "password": "secret",
            }
            params["confirmation_id"] = self.confirmation_id_for(
                "configure",
                params,
                {
                    "host": "root@10.0.0.2",
                    "device_name": "10.0.0.2",
                    "requires_reboot": True,
                },
            )
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()):
                with mock.patch("timecapsulesmb.services.configure.enable_ssh_and_reprobe",
                                side_effect=ConfigureFlowError("SSH did not open after enabling via ACP.",
                                                               code="ssh_enable_timeout")):
                    rc = service.run_api_request(
                        {
                            "operation": "configure",
                            "params": params,
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        self.assertFalse(config_path.exists())
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "ssh_enable_timeout")
        self.assertEqual(error["message"], "SSH did not open after enabling via ACP.")
        self.assertEqual(error["recovery"]["localization_key"], "ssh_enable_timeout")
        self.assertTrue(error["recovery"]["retryable"])
        self.assertNotIn("secret", json.dumps(collector.events))

    def test_configure_records_the_ssh_enable_reboot_cycle_in_telemetry(self) -> None:
        # The real enable-and-reboot runs against the simulated device; only the
        # ACP write is stubbed. SSH never opens on the new boot.
        collector = CollectingSink()
        device = FakeAcpDevice(ssh_open=False, ssh_up_after_boot=None)
        with tempfile.TemporaryDirectory() as tmp:
            params = {"config": str(Path(tmp) / ".env"), "host": "root@10.0.0.2", "password": "secret"}
            params["confirmation_id"] = self.confirmation_id_for(
                "configure",
                params,
                {"host": "root@10.0.0.2", "device_name": "10.0.0.2", "requires_reboot": True},
            )
            with mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=unreachable_probed_state()):
                with mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)):
                    with device.patched():
                        rc = service.run_api_request({"operation": "configure", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        # The device came back on a new boot, and only SSH stayed closed.
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "ssh_closed_after_restart")
        self.assertEqual(error["recovery"]["localization_key"], "ssh_closed_after_restart")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["phase"], "finished")
        cycle = finished["execution"]["measurements"]["reboot_cycle"][0]
        self.assertEqual(cycle["result"], "ssh_not_open")
        self.assertIn("reset_seen_after_sec", cycle)
        self.assertEqual(finished["execution"]["measurements"]["reboot_request"][0]["strategy"], "network_acp")

    def test_doctor_streams_check_events(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        def fake_run_doctor_checks(*_args, **kwargs):
            kwargs["on_result"](CheckResult("PASS", "smbd is bound to TCP 445", {"port": 445}))
            return [CheckResult("PASS", "smbd is bound to TCP 445", {"port": 445})], False

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")):
                    with mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
                        rc = service.run_api_request({"operation": "doctor", "params": {}}, collector.sink)

        self.assertEqual(rc, 0)
        checks = collector.events_of_type("check")
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["status"], "PASS")
        self.assertEqual(checks[0]["details"], {"port": 445})

    def run_doctor_with_params(self, params: dict[str, object], env: dict[str, str]) -> tuple[int, CollectingSink, dict]:
        """Run the doctor operation and keep the arguments it gave run_doctor_checks."""
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", **env})
        seen: dict[str, object] = {}

        def fake_run_doctor_checks(*_args, **kwargs):
            seen.update(kwargs)
            return [CheckResult("PASS", "ok")], False

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config) as load_config, \
             mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
             mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")), \
             mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
            rc = service.run_api_request({"operation": "doctor", "params": params}, collector.sink)
        seen["load_config_called"] = load_config.called
        return rc, collector, seen

    def test_doctor_compares_the_device_with_the_profile_settings_deploy_writes(self) -> None:
        # The profile says AFP on and the .env says off. Doctor takes the
        # profile's, as the app's deploy does.
        rc, _collector, seen = self.run_doctor_with_params(
            {"mdns_advertise_afp": True, "ata_idle_seconds": 600},
            {"TC_MDNS_ADVERTISE_AFP": "false", "TC_REQUIRE_SMB_SIGNING": "true"},
        )
        self.assertEqual(rc, 0)
        source = seen["settings_source"]
        self.assertEqual(source.kind, "app_profile")
        settings = source.settings
        self.assertIs(settings.mdns_advertise_afp, True)
        self.assertEqual(settings.ata_idle_seconds, 600)
        # A setting the app left out comes from the .env, as in deploy.
        self.assertIs(settings.require_smb_signing, True)
        # rsync is never in the .env: off unless the app sends it.
        self.assertIs(settings.rsync_enabled, False)

    def test_doctor_without_settings_params_compares_the_env_as_the_cli_does(self) -> None:
        # Nothing from a profile: the .env, without rsync and debug logging,
        # which it never holds (a profile filled in from it would say off).
        rc, _collector, seen = self.run_doctor_with_params({}, {"TC_MDNS_ADVERTISE_AFP": "true"})
        self.assertEqual(rc, 0)
        source = seen["settings_source"]
        self.assertEqual(source, SettingsSource.env())
        compared = {setting.setting_id for setting in source.compared}
        self.assertIn("mdns_advertise_afp", compared)
        self.assertNotIn("rsync_enabled", compared)
        self.assertNotIn("debug_logging", compared)

    def test_doctor_with_one_setting_param_takes_the_profile_source(self) -> None:
        rc, _collector, seen = self.run_doctor_with_params({"rsync_enabled": False}, {})
        self.assertEqual(rc, 0)
        self.assertEqual(seen["settings_source"].kind, "app_profile")

    def test_doctor_refuses_an_idle_time_the_device_would_run_as_300(self) -> None:
        rc, collector, seen = self.run_doctor_with_params({"ata_idle_seconds": 86401}, {})
        self.assertEqual(rc, 1)
        self.assertFalse(seen["load_config_called"])
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "validation_failed")
        self.assertIn("86400", error["message"])

        rc, _collector, seen = self.run_doctor_with_params({"ata_idle_seconds": 86400}, {})
        self.assertEqual(rc, 0)
        self.assertEqual(seen["settings_source"].settings.ata_idle_seconds, 86400)

    def test_doctor_rejects_a_mistyped_setting_before_reading_the_env(self) -> None:
        rc, collector, seen = self.run_doctor_with_params({"mdns_advertise_afp": "maybe"}, {})
        self.assertEqual(rc, 1)
        self.assertFalse(seen["load_config_called"])
        self.assertNotIn("settings_source", seen)
        self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "validation_failed")

    def test_doctor_runs_with_a_settings_combination_deploy_would_refuse(self) -> None:
        # The checkup still runs, and compares nothing with the device's settings.
        rc, _collector, seen = self.run_doctor_with_params(
            {"any_protocol": True, "require_smb_encryption": True}, {},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(seen["settings_source"].kind, "app_refused")

    def test_doctor_tells_the_app_when_it_waits_for_device_startup(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        def fake_run_doctor_checks(*_args, **kwargs):
            kwargs["on_stage"]("wait_for_device_startup", "device services started 42s ago; waiting up to 138s")
            kwargs["on_stage"]("finish_checks", None)
            return [CheckResult("PASS", "ok")], False

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")):
                    with mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
                        rc = service.run_api_request({"operation": "doctor", "params": {}}, collector.sink)

        self.assertEqual(rc, 0)
        # The app names the wait itself; the English detail line stays in the helper.
        stages = [event["stage"] for event in collector.events_of_type("stage")]
        self.assertEqual(stages[stages.index("run_checks"):], ["run_checks", "wait_for_device_startup", "finish_checks"])
        for stage in ("wait_for_device_startup", "finish_checks"):
            self.assertEqual(stage_policy("doctor", stage).cancellable, True)

    def test_doctor_tells_the_app_which_section_each_check_ran_in(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        results = [
            CheckResult("PASS", "found local tool ssh", domain="computer"),
            CheckResult("FAIL", "smbd is not bound to TCP 445", {"port": 445}, domain="device"),
        ]

        def fake_run_doctor_checks(*_args, **kwargs):
            for result in results:
                kwargs["on_result"](result)
            return results, True

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
             mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
             mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")), \
             mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
            service.run_api_request({"operation": "doctor", "params": {}}, collector.sink)

        checks = collector.events_of_type("check")
        self.assertEqual([check["details"].get("domain") for check in checks], ["computer", "device"])
        self.assertEqual(checks[1]["details"]["port"], 445)
        payload = collector.events_of_type("result")[-1]["payload"]
        self.assertEqual([item["details"]["domain"] for item in payload["results"]], ["computer", "device"])
        self.assertNotIn("domain", payload["results"][0])
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["doctor_sections"]["device"]["status"], "fail")
        self.assertEqual(finished["doctor_sections"]["computer"]["status"], "pass")
        self.assertEqual(payload["status"], "fail")
        self.assertEqual(payload["sections"]["device"]["status"], "fail")

    def test_doctor_reports_the_device_identity_its_ssh_probe_read(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        def fake_run_doctor_checks(*_args, **kwargs):
            kwargs["debug_fields"].update(
                airport_mac=DEVICE_AIRPORT_MAC,
                # ACPd builds the host label from syDN before syNm.
                runtime_naming_identity={"system_name": "Gregory's Capsule", "system_dns_name": "Den Capsule",
                                         "hostname": "gregorys-capsule"},
            )
            return [], False

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
             mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
             mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")), \
             mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
            service.run_api_request({"operation": "doctor", "params": {}}, collector.sink)

        payload = collector.events_of_type("result")[-1]["payload"]
        self.assertEqual(
            (payload["airport_mac"], payload["airport_instance_name"], payload["airport_host_label"]),
            (DEVICE_AIRPORT_MAC, "Gregory's Capsule", "den-capsule"),
        )

    def test_the_apps_mac_not_the_env_says_which_device_a_profile_is(self) -> None:
        # Doctor's "(this device)" marker and the follow both read the config's
        # TC_AIRPORT_MAC: the app's value goes there, and none when it sends none.
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_AIRPORT_MAC": "02:00:00:00:00:0b"})
        cases = {"app sends a MAC": ({"airport_mac": DEVICE_AIRPORT_MAC}, DEVICE_AIRPORT_MAC), "app sends none": ({}, "")}
        for case, (params, expected) in cases.items():
            with self.subTest(case=case):
                with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                     mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
                     mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "")), \
                     mock.patch("timecapsulesmb.services.runtime.follow_saved_device",
                                side_effect=lambda followed, _mac, _callbacks: (followed, None)) as follow, \
                     mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", return_value=([], False)) as checks:
                    service.run_api_request({"operation": "doctor", "params": params}, CollectingSink().sink)
                self.assertEqual(checks.call_args.args[0].get("TC_AIRPORT_MAC"), expected)
                self.assertEqual(follow.called, bool(expected))

    def test_doctor_telemetry_carries_this_macs_nsmb_conf(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        summary = {"global": {"present": True, "sections": [{"kind": "default", "protocol_vers_map": "2"}]}}

        def fake_run_doctor_checks(*_args, **kwargs):
            kwargs["debug_fields"]["nsmb_conf"] = summary
            return [CheckResult("FAIL", "/etc/nsmb.conf turns off SMB 3", {"code": "mac_smb3_disabled"}, domain="computer")], True

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
             mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
             mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")), \
             mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
            service.run_api_request({"operation": "doctor", "params": {}}, collector.sink)

        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["nsmb_conf"], summary)
        self.assertEqual(finished["doctor_sections"]["computer"]["fail_codes"], ["mac_smb3_disabled"])

    def test_doctor_passes_the_apps_local_network_permission_to_the_checks(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        for params, expected in (
            ({"macos_local_network_preflight_result": "denied", "macos_local_network_preflight_duration_ms": 9}, "denied"),
            ({}, None),
        ):
            with self.subTest(expected=expected):
                with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                     mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
                     mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")), \
                     mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", return_value=([], False)) as checks:
                    service.run_api_request({"operation": "doctor", "params": params}, collector.sink)
                self.assertEqual(checks.call_args.kwargs["local_network_permission"], expected)

    def test_doctor_given_the_saved_mac_passes_its_one_read_to_the_checks(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        read = acp_password_answer(True)
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
                mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")), \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", read), \
                mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", return_value=([], False)) as checks:
            rc = service.run_api_request(
                {"operation": "doctor", "params": {"airport_mac": DEVICE_AIRPORT_MAC}},
                collector.sink,
            )

        self.assertEqual(rc, 0)
        read.assert_called_once()
        self.assertEqual(checks.call_args.kwargs["device_reading"], read.return_value)

    def test_doctor_ignores_legacy_bonjour_timeout_param(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")):
                    with mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", return_value=([], False)) as checks:
                        rc = service.run_api_request(
                            {"operation": "doctor", "params": {"bonjour_timeout": "2.75"}},
                            collector.sink,
                        )

        self.assertEqual(rc, 0)
        self.assertNotIn("bonjour_timeout", checks.call_args.kwargs)

    def test_doctor_uses_request_credentials_without_requiring_saved_password(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values(
            {
                "TC_HOST": "root@10.0.0.2",
                "TC_SSH_OPTS": "-o foo",
            },
            file_values={
                "TC_HOST": "root@10.0.0.2",
                "TC_SSH_OPTS": "-o foo",
            },
        )

        def fake_run_doctor_checks(config_arg, **_kwargs):
            self.assertEqual(config_arg.get("TC_PASSWORD"), "keychain-pw")
            self.assertFalse(config_arg.has_file_value("TC_PASSWORD"))
            return [], False

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                with mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
                    rc = service.run_api_request(
                        {
                            "operation": "doctor",
                            "params": {
                                "skip_ssh": True,
                                "credentials": {"password": "keychain-pw"},
                            },
                        },
                        collector.sink,
                    )

        self.assertEqual(rc, 0)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertTrue(result["ok"])
        self.assertNotIn("keychain-pw", json.dumps(collector.events))

    def test_doctor_fatal_returns_nonzero_result_without_error_event(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        def fake_run_doctor_checks(*_args, **kwargs):
            kwargs["on_result"](CheckResult("FAIL", "SMB is not reachable", {"password": "pw"}))
            return [CheckResult("FAIL", "SMB is not reachable", {"password": "pw"})], True

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")):
                    with mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
                        rc = service.run_api_request({"operation": "doctor", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        self.assertEqual(collector.events_of_type("error"), [])
        result = collector.events_of_type("result")[0]
        self.assertEqual(result["ok"], False)
        self.assertTrue(result["payload"]["fatal"])
        self.assertNotIn("pw", json.dumps(collector.events))

    def test_doctor_telemetry_reports_nbns_subnet_outcome_on_a_passing_run(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        nbns_subnet = {
            "client_source": "192.168.24.102",
            "device_subnets": ["192.168.28.0/24"],
            "outcome": "off_subnet",
            "detail": None,
        }

        bonjour_link = {
            "verdict": "separate",
            "source": "device_ifconfig",
            "families": ["ipv4"],
            "device_networks": ["192.168.28.0/24"],
            "local_networks": ["192.168.24.0/24"],
            "detail": None,
            "skipped": ["bonjour"],
        }

        startup_wait = {"manager_age_sec": 42, "window_left_sec": 138.0, "waited_sec": 80.0, "probes": 9, "outcome": "ready"}
        device_ipv4 = {
            "ifconfig": {"bridge0": {"flags": "0xffffe043", "kinds": ["zero", "link_local"]}},
            "plan": {"bridge0": ["zero", "link_local"]},
        }

        def fake_run_doctor_checks(*_args, **kwargs):
            kwargs["debug_fields"]["nbns_subnet"] = nbns_subnet
            kwargs["debug_fields"]["bonjour_link"] = bonjour_link
            kwargs["debug_fields"]["startup_wait"] = startup_wait
            kwargs["debug_fields"]["device_ipv4"] = device_ipv4
            return [], False

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")):
                    with mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
                        rc = service.run_api_request({"operation": "doctor", "params": {}}, collector.sink)

        self.assertEqual(rc, 0)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["nbns_subnet"], nbns_subnet)
        self.assertEqual(finished["bonjour_link"], bonjour_link)
        # Whether a passing run waited for startup, which no error carries.
        self.assertEqual(finished["startup_wait"], startup_wait)
        # The device's IPv4 address kinds, which a passing run carries too.
        self.assertEqual(finished["device_ipv4"], device_ipv4)
        self.assertIsNone(finished.get("error"))

    def test_doctor_failure_telemetry_includes_shared_debug_context(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        def fake_run_doctor_checks(*_args, **kwargs):
            kwargs["debug_fields"]["bonjour_expected"] = {"instance_name": "Home"}
            kwargs["debug_fields"]["bonjour_zeroconf"] = {"instance_count": 0, "ip_version": "V4Only"}
            result = CheckResult("FAIL", "no discovered _smb._tcp instance matched expected device instance 'Home'")
            kwargs["on_result"](result)
            return [result], True

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.doctor.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")):
                    with mock.patch("timecapsulesmb.app.ops.doctor.run_doctor_checks", side_effect=fake_run_doctor_checks):
                        rc = service.run_api_request({"operation": "doctor", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        finished_kwargs = self._telemetry_client.emit.call_args_list[-1].kwargs
        telemetry_error = finished_kwargs["error"]
        self.assertIn("Doctor failures:", telemetry_error)
        self.assertIn("Discovery context:", telemetry_error)
        self.assertIn("Debug context:", telemetry_error)
        self.assertIn("command=doctor", telemetry_error)
        self.assertIn("stage=run_checks", telemetry_error)
        self.assertIn("host=root@10.0.0.2", telemetry_error)
        self.assertIn("TC_HOST=root@10.0.0.2", telemetry_error)
        self.assertIn("bonjour_zeroconf={instance_count:0,ip_version:V4Only}", telemetry_error)
        self.assertNotIn("TC_PASSWORD=pw", telemetry_error)

        payload_error = collector.events_of_type("result")[0]["payload"]["error"]
        self.assertIn("Doctor failures:", payload_error)
        self.assertNotIn("Debug context:", payload_error)

    def test_deploy_dry_run_returns_structured_plan_without_remote_actions(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_INTERNAL_SHARE_USE_DISK_ROOT": "true",
            "TC_ANY_PROTOCOL": "true",
            "TC_DEBUG_LOGGING": "true",
        })):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions", side_effect=AssertionError("dry run should not run remote actions")):
                                rc = service.run_api_request(
                                    {"operation": "deploy", "params": {"dry_run": True, "rsync_enabled": True}},
                                    collector.sink,
                                )

        self.assertEqual(rc, 0)
        result = collector.events_of_type("result")[0]
        self.assertEqual(result["payload"]["host"], "root@10.0.0.2")
        self.assertEqual(result["payload"]["reboot_required"], True)
        self.assertEqual(result["payload"]["requires_reboot"], True)
        self.assertEqual(result["payload"]["startup_mode"], "reboot_then_verify")
        self.assertEqual(result["payload"]["payload_family"], "netbsd6_samba4")
        self.assertEqual(result["payload"]["rsync_enabled"], True)
        self.assertEqual(result["payload"]["schema_version"], 1)

    def test_deploy_accepts_an_idle_time_an_older_release_saved_in_the_env(self) -> None:
        # Older releases saved any idle time in the profile's .env. The app's
        # profile has since been migrated to 300, but deploy still validates
        # the .env: the old value must not stop an install. A value the .env
        # check refuses still does.
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        for saved, params, error_code in (
            ("100000", {"ata_idle_seconds": 300}, None),
            ("100000", {}, None),
            ("soon", {"ata_idle_seconds": 300}, "config_error"),
        ):
            with self.subTest(saved=saved, params=params):
                collector = CollectingSink()
                values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_ATA_IDLE_SECONDS": saved}
                config = AppConfig.from_values(values, file_values=values)
                with ExitStack() as stack:
                    stack.enter_context(mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config))
                    probe = stack.enter_context(mock.patch(
                        "timecapsulesmb.services.runtime.probe_managed_connection_state", return_value=probed_state(),
                    ))
                    stack.enter_context(mock.patch(
                        "timecapsulesmb.app.ops.deploy.resolve_app_paths",
                        return_value=SimpleNamespace(distribution_root=REPO_ROOT),
                    ))
                    stack.enter_context(mock.patch(
                        "timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")],
                    ))
                    stack.enter_context(mock.patch(
                        "timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts,
                    ))
                    stack.enter_context(mock.patch(
                        "timecapsulesmb.services.deploy.run_remote_actions",
                        side_effect=AssertionError("dry run should not run remote actions"),
                    ))
                    rc = service.run_api_request(
                        {"operation": "deploy", "params": {"dry_run": True, **params}}, collector.sink,
                    )
                if error_code is None:
                    self.assertEqual(rc, 0)
                    self.assertEqual(collector.events_of_type("error"), [])
                    probe.assert_called_once()
                else:
                    self.assertEqual(rc, 1)
                    error = self.assert_single_terminal_event(collector, "error")
                    self.assertEqual(error["code"], error_code)
                    self.assertIn("TC_ATA_IDLE_SECONDS", error["message"])
                    probe.assert_not_called()

    def test_deploy_dry_run_no_wait_returns_request_only_plan(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions", side_effect=AssertionError("dry run should not run remote actions")):
                                rc = service.run_api_request(
                                    {"operation": "deploy", "params": {"dry_run": True, "no_wait": True}},
                                    collector.sink,
                                )

        self.assertEqual(rc, 0)
        payload = collector.events_of_type("result")[0]["payload"]
        self.assertTrue(payload["reboot_required"])
        self.assertFalse(payload["wait_after_reboot"])
        self.assertEqual(payload["reboot_request"]["follow_up"], ["return_after_reboot_request"])
        self.assertEqual(payload["post_deploy_checks"], [])

    def test_deploy_netbsd4_dry_run_no_wait_does_not_plan_activation(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=netbsd4_probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4-netbsd4be/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service-netbsd4be/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync-netbsd4be/rsync"),
        }

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            rc = service.run_api_request(
                                {"operation": "deploy", "params": {"dry_run": True, "no_wait": True}},
                                collector.sink,
                            )

        self.assertEqual(rc, 0)
        payload = collector.events_of_type("result")[0]["payload"]
        self.assertEqual(payload["startup_mode"], "reboot_then_activate")
        self.assertFalse(payload["wait_after_reboot"])
        self.assertEqual(payload["activation_actions"], [])
        self.assertEqual(payload["post_deploy_checks"], [])

    def test_deploy_requires_reboot_confirmation_before_remote_actions(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions") as remote_actions:
                                rc = service.run_api_request(
                                    {"operation": "deploy", "params": {"dry_run": False}},
                                    collector.sink,
                                )

        self.assertEqual(rc, 1)
        self.assert_confirmation(
            collector,
            "deploy.reboot",
            {
                "device_name": "Time Capsule",
                "requires_reboot": True,
                "no_wait": False,
                "startup_mode": "reboot_then_verify",
            },
        )
        remote_actions.assert_not_called()

    def run_deploy_with_password_answer(
        self, matches: bool | None, params: dict[str, object], probe_state: ProbedDeviceState | None = None,
    ) -> tuple[CollectingSink, int, mock.Mock, mock.Mock]:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probe_state or probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        compare = acp_password_answer(matches)
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions") as remote_actions:
                                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                                    rc = service.run_api_request({"operation": "deploy", "params": params}, collector.sink)
        return collector, rc, compare, remote_actions

    def test_deploy_judges_a_rejected_ssh_password_by_the_read_it_already_took(self) -> None:
        # The saved device was read at operation start; that read says ACP
        # takes the password SSH rejected, with no second read.
        probe_state = failed_probe_state(SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR)
        with mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=LocateResult("not_moved")):
            collector, rc, compare, remote_actions = self.run_deploy_with_password_answer(
                True, {"dry_run": False, "airport_mac": DEVICE_AIRPORT_MAC}, probe_state=probe_state,
            )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "ssh_password_not_applied")
        self.assertEqual(compare.call_count, 1)
        remote_actions.assert_not_called()

    def test_deploy_refuses_a_password_the_device_would_reject_before_asking(self) -> None:
        # Deploy ends in an ACP reboot. A password SSH accepted on its first 8
        # characters is refused before the confirmation, not after the upload.
        collector, rc, compare, remote_actions = self.run_deploy_with_password_answer(False, {"dry_run": False})

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertEqual(error["message"], AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE)
        compare.assert_called_once()
        remote_actions.assert_not_called()

    def test_deploy_asks_for_confirmation_when_the_device_cannot_compare_the_password(self) -> None:
        collector, rc, _compare, remote_actions = self.run_deploy_with_password_answer(None, {"dry_run": False})

        self.assertEqual(rc, 1)
        self.assert_confirmation(collector, "deploy.reboot")
        remote_actions.assert_not_called()

    def test_deploy_dry_run_does_not_compare_the_password(self) -> None:
        collector, rc, compare, _remote_actions = self.run_deploy_with_password_answer(False, {"dry_run": True})

        self.assertEqual(rc, 0, collector.events)
        compare.assert_not_called()

    def test_deploy_requires_netbsd4_activation_confirmation_before_remote_actions(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=netbsd4_probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4-netbsd4be/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service-netbsd4be/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync-netbsd4be/rsync"),
        }

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions") as remote_actions:
                                rc = service.run_api_request(
                                    {"operation": "deploy", "params": {"dry_run": False}},
                                    collector.sink,
                                )

        self.assertEqual(rc, 1)
        self.assert_confirmation(
            collector,
            "deploy.netbsd4",
            {
                "device_name": "Time Capsule",
                "netbsd4": True,
                "no_wait": False,
                "startup_mode": "reboot_then_activate",
            },
        )
        remote_actions.assert_not_called()

    def test_deploy_no_wait_confirmation_uses_reboot_request_copy(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions") as remote_actions:
                                rc = service.run_api_request(
                                    {"operation": "deploy", "params": {"dry_run": False, "no_wait": True}},
                                    collector.sink,
                                )

        self.assertEqual(rc, 1)
        self.assert_confirmation(
            collector,
            "deploy.reboot_no_wait",
            {
                "device_name": "Time Capsule",
                "requires_reboot": True,
                "no_wait": True,
                "startup_mode": "reboot_then_verify",
            },
        )
        remote_actions.assert_not_called()

    def test_deploy_netbsd4_no_wait_confirmation_does_not_promise_activation(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=netbsd4_probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4-netbsd4be/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service-netbsd4be/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync-netbsd4be/rsync"),
        }

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions") as remote_actions:
                                rc = service.run_api_request(
                                    {"operation": "deploy", "params": {"dry_run": False, "no_wait": True}},
                                    collector.sink,
                                )

        self.assertEqual(rc, 1)
        details = self.assert_confirmation(
            collector,
            "deploy.netbsd4_no_wait",
            {
                "device_name": "Time Capsule",
                "netbsd4": True,
                "requires_reboot": True,
                "no_wait": True,
                "startup_mode": "reboot_then_activate",
            },
        )
        self.assertIn("without running Samba activation", details["message"])
        remote_actions.assert_not_called()

    def test_deploy_rejects_legacy_no_reboot_before_target_access(self) -> None:
        for dry_run in (False, True):
            for no_wait in (False, True):
                with self.subTest(dry_run=dry_run, no_wait=no_wait):
                    collector = CollectingSink()
                    with mock.patch("timecapsulesmb.app.ops.common.load_env_config") as config:
                        rc = service.run_api_request(
                            {"operation": "deploy", "params": {
                                "dry_run": dry_run, "no_reboot": True, "no_wait": no_wait,
                            }}, collector.sink,
                        )
                    self.assertEqual(rc, 1)
                    error = self.assert_single_terminal_event(collector, "error")
                    self.assertEqual(error["code"], "validation_failed")
                    self.assertEqual(error["recovery"]["title"], "The install could not start")
                    self.assertIn("requires a reboot", error["message"])
                    config.assert_not_called()

    def test_deploy_accepts_backend_confirmation_id_before_remote_writes(self) -> None:
        first = CollectingSink()
        second = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        payload_home = INTERNAL_HOME
        base_params = {"dry_run": False, "no_reboot": False, "mount_wait": 30}

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            rc = service.run_api_request(
                                {"operation": "deploy", "params": dict(base_params)},
                                first.sink,
                            )

        self.assertEqual(rc, 1)
        confirmation_id = first.events_of_type("error")[0]["details"]["confirmation_id"]

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=disk_lists.list_with(INTERNAL_VOLUME)):
                                with mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", return_value=PayloadHomeSelection(payload_home, ())):
                                    with mock.patch("timecapsulesmb.services.deploy.verify_payload_home_conn", return_value=SimpleNamespace(ok=True, detail="ok")):
                                        with mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload") as upload:
                                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions"):
                                                with mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes"), mock.patch("timecapsulesmb.services.deploy.reboot_device", return_value=None):
                                                    with mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn", return_value=managed_runtime_probe()):
                                                        confirmed = dict(base_params)
                                                        confirmed["confirmation_id"] = confirmation_id
                                                        rc = service.run_api_request(
                                                            {"operation": "deploy", "params": confirmed},
                                                            second.sink,
                                                        )

        self.assertEqual(rc, 0)
        self.assertEqual(upload.call_count, 4)
        self.assertEqual(second.events_of_type("error"), [])

    def test_deploy_rejects_boolean_mount_wait_before_remote_connection(self) -> None:
        collector = CollectingSink()

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config") as load_config:
            rc = service.run_api_request(
                {
                    "operation": "deploy",
                    "params": {
                        "dry_run": True,
                        "mount_wait": True,
                    },
                },
                collector.sink,
            )

        self.assertEqual(rc, 1)
        load_config.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "validation_failed")
        self.assertIn("mount_wait must be an integer", error["message"])

    def test_deploy_rejects_an_invalid_ata_idle_time_before_remote_connection(self) -> None:
        collector = CollectingSink()
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config") as load_config:
            rc = service.run_api_request(
                {"operation": "deploy", "params": {"dry_run": True, "ata_idle_seconds": "bad"}},
                collector.sink,
            )

        self.assertEqual(rc, 1)
        load_config.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "validation_failed")
        self.assertIn("ata_idle_seconds must be an integer", error["message"])

    def test_deploy_rejects_a_null_or_empty_setting_before_reading_the_config(self) -> None:
        for value in (None, ""):
            with self.subTest(value=value):
                collector = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.common.load_env_config") as load_config:
                    rc = service.run_api_request(
                        {"operation": "deploy", "params": {"dry_run": True, "mdns_advertise_afp": value}},
                        collector.sink,
                    )
                self.assertEqual(rc, 1)
                load_config.assert_not_called()
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "validation_failed")
                self.assertIn("mdns_advertise_afp must be a boolean", error["message"])

    def test_deploy_uploads_and_reboots_with_runtime_settings(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        payload_home = PayloadHome(INTERNAL_VOLUME.volume_root, INTERNAL_VOLUME.device_path, MANAGED_PAYLOAD_DIR_NAME)
        params = {
            "dry_run": False,
            "no_reboot": False,
            "internal_share_use_disk_root": False,
            "smb_browse_compatibility": True,
            "any_protocol": False,
            "require_smb_signing": True,
            "require_smb_encryption": True,
            "disable_smb_encryption": False,
            "fruit_metadata_netatalk": True,
            "vfs_aio_fork_enabled": True,
            "debug_logging": False,
            "ata_idle_seconds": 0,
        }
        params["confirmation_id"] = self.confirmation_id_for(
            "deploy",
            params,
            {
                "host": "root@10.0.0.2",
                "payload_family": "netbsd6_samba4",
                "netbsd4": False,
                "requires_reboot": True,
                "no_wait": False,
                "startup_mode": "reboot_then_verify",
            },
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=disk_lists.list_with(INTERNAL_VOLUME)):
                                with mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", return_value=PayloadHomeSelection(payload_home, ())):
                                    with mock.patch("timecapsulesmb.services.deploy.verify_payload_home_conn", return_value=SimpleNamespace(ok=True, detail="ok")):
                                        with mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload") as upload:
                                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions") as remote_actions:
                                                with mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes"), mock.patch("timecapsulesmb.services.deploy.reboot_device", return_value=None) as wait:
                                                    with mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn", return_value=managed_runtime_probe()) as verify_runtime:
                                                        with mock.patch("timecapsulesmb.services.deploy.render_flash_runtime_config", return_value="runtime\n") as render_runtime:
                                                            rc = service.run_api_request(
                                                                {
                                                                    "operation": "deploy",
                                                                    "params": params,
                                                                },
                                                                collector.sink,
                                                            )

        self.assertEqual(rc, 0)
        self.assertEqual(upload.call_count, 4)
        upload_sources = upload.call_args.kwargs["source_resolver"]
        self.assertIn("packaged:boot.sh", upload_sources)
        self.assertIn("binary:service", upload_sources)
        self.assertNotIn("packaged:manager.sh", upload_sources)
        self.assertNotIn("packaged:start-samba.sh", upload_sources)
        self.assertNotIn("packaged:watchdog.sh", upload_sources)
        self.assertEqual(remote_actions.call_count, 7)
        wait.assert_called_once()
        verify_runtime.assert_called_once()
        render_runtime.assert_called_once()
        self.assertEqual(render_runtime.call_args.kwargs["internal_share_use_disk_root"], False)
        self.assertEqual(render_runtime.call_args.kwargs["smb_browse_compatibility"], True)
        self.assertEqual(render_runtime.call_args.kwargs["mdns_advertise_afp"], False)
        self.assertEqual(render_runtime.call_args.kwargs["any_protocol"], False)
        self.assertEqual(render_runtime.call_args.kwargs["require_smb_signing"], True)
        # The app's deploy reports what the device gets, like the CLI's.
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["effective_require_smb_signing"], True)
        self.assertEqual(finished["effective_require_smb_encryption"], True)
        self.assertEqual(finished["effective_disable_smb_encryption"], False)
        self.assertEqual(finished["effective_any_protocol"], False)
        self.assertEqual(render_runtime.call_args.kwargs["require_smb_encryption"], True)
        self.assertEqual(render_runtime.call_args.kwargs["disable_smb_encryption"], False)
        self.assertEqual(render_runtime.call_args.kwargs["fruit_metadata_netatalk"], True)
        self.assertEqual(render_runtime.call_args.kwargs["vfs_aio_fork_enabled"], True)
        self.assertEqual(render_runtime.call_args.kwargs["debug_logging"], False)
        self.assertEqual(render_runtime.call_args.kwargs["ata_idle_seconds"], 0)
        # The config names the volume chosen, and the very files uploaded.
        self.assertEqual(render_runtime.call_args.kwargs["payload"], {
            "TC_PAYLOAD_VOLUME": INTERNAL_VOLUME.adisk_uuid,
            "TC_PAYLOAD_DISK": "internal",
            "TC_SMBD_CRC32": f"{zlib.crc32(upload_sources['binary:smbd'].read_bytes()):08x}",
            "TC_RSYNC_CRC32": f"{zlib.crc32(upload_sources['binary:rsync'].read_bytes()):08x}",
        })
        self.assertEqual(upload_sources["binary:smbd"], REPO_ROOT / "bin/samba4/smbd")
        self.assertEqual(collector.events_of_type("result")[0]["payload"]["rebooted"], True)
        self.assertEqual(collector.events_of_type("result")[0]["payload"]["verified"], True)

    def test_deploy_emits_grouped_upload_stages_before_each_upload_group(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        payload_home = INTERNAL_HOME
        params = {"dry_run": False, "no_reboot": False}
        params["confirmation_id"] = self.confirmation_id_for(
            "deploy",
            params,
            {
                "host": "root@10.0.0.2",
                "payload_family": "netbsd6_samba4",
                "netbsd4": False,
                "requires_reboot": True,
                "no_wait": False,
                "startup_mode": "reboot_then_verify",
            },
        )

        def fake_upload(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            for transfer in plan.uploads:
                if on_uploading is not None:
                    on_uploading(transfer)

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=disk_lists.list_with(INTERNAL_VOLUME)):
                                with mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", return_value=PayloadHomeSelection(payload_home, ())):
                                    with mock.patch("timecapsulesmb.services.deploy.verify_payload_home_conn", return_value=SimpleNamespace(ok=True, detail="ok")):
                                        with mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload", side_effect=fake_upload):
                                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions"):
                                                with mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes"), mock.patch("timecapsulesmb.services.deploy.reboot_device", return_value=None):
                                                    with mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn", return_value=managed_runtime_probe()):
                                                        rc = service.run_api_request(
                                                            {
                                                                "operation": "deploy",
                                                                "params": params,
                                                            },
                                                            collector.sink,
                                                        )

        self.assertEqual(rc, 0)
        stages = [event["stage"] for event in collector.events_of_type("stage")]
        upload_stages = [stage for stage in stages if str(stage).startswith("upload_")]
        self.assertEqual(
            upload_stages,
            [
                "upload_xattr_migrator",
                "upload_smbd",
                "upload_rsync",
                "upload_boot_files",
                "upload_runtime_config",
            ],
        )

        self.assertGreater(stages.index("enable_boot"), stages.index("migrate_xattrs_cleanup"))
        # Every deploy stage carries its policy, so the app always has a risk,
        # a cancel flag and a fallback description for the running stage.
        for event in collector.events_of_type("stage"):
            with self.subTest(stage=event["stage"]):
                self.assertIn(event["risk"], {"local_read", "local_write", "remote_read", "remote_write", "destructive", "reboot"})
                self.assertIsInstance(event["cancellable"], bool)
                self.assertTrue(event["description"])
        for stage in ("inventory_legacy_metadata", "replace_software", "install_runtime_config"):
            self.assertIn(stage, stages)

    def test_deploy_failure_reports_the_risk_of_the_failing_stage(self) -> None:
        # The stage before each of these has a different risk (build_deployment_plan
        # is local_read, migrate_xattrs_copy is remote_write and
        # migrate_xattrs_cleanup is destructive), so a stage without its own policy
        # would report the previous stage's risk.
        cases = {
            "inventory_legacy_metadata": "remote_read",
            "replace_software": "remote_write",
            "install_runtime_config": "remote_write",
        }
        for failing_stage, expected_risk in cases.items():
            with self.subTest(stage=failing_stage):
                self._telemetry_client.emit.reset_mock()
                collector = CollectingSink()
                connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
                target = SimpleNamespace(connection=connection, probe_state=probed_state())
                artifacts = {
                    "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
                    "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
                    "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
                    "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
                }
                payload_home = INTERNAL_HOME
                params = {"dry_run": False, "no_reboot": False}
                params["confirmation_id"] = self.confirmation_id_for(
                    "deploy",
                    params,
                    {
                        "host": "root@10.0.0.2",
                        "payload_family": "netbsd6_samba4",
                        "netbsd4": False,
                        "requires_reboot": True,
                        "no_wait": False,
                        "startup_mode": "reboot_then_verify",
                    },
                )

                def fail_in_stage(*_args, **_kwargs):
                    if collector.sink.current_stage("deploy") == failing_stage:
                        raise RuntimeError(f"{failing_stage} failed")

                from tests.test_xattr_migration import fake_inventory

                def inventory(*_args, **_kwargs):
                    fail_in_stage()
                    return fake_inventory()

                with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
                    with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                        with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                            with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                                with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                                    with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=disk_lists.list_with(INTERNAL_VOLUME)):
                                        with mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", return_value=PayloadHomeSelection(payload_home, ())):
                                            with mock.patch("timecapsulesmb.services.deploy.verify_payload_home_conn", return_value=SimpleNamespace(ok=True, detail="ok")):
                                                with mock.patch("timecapsulesmb.services.deploy.inventory_metadata", side_effect=inventory):
                                                    with mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload", side_effect=fail_in_stage):
                                                        with mock.patch("timecapsulesmb.services.deploy.run_remote_actions", side_effect=fail_in_stage):
                                                            with mock.patch("timecapsulesmb.services.deploy.reboot_device", return_value=None) as reboot:
                                                                rc = service.run_api_request(
                                                                    {"operation": "deploy", "params": params},
                                                                    collector.sink,
                                                                )

                self.assertNotEqual(rc, 0)
                reboot.assert_not_called()
                error = self.assert_single_terminal_event(collector, "error")
                self.assertIn(f"{failing_stage} failed", json.dumps(error))
                self.assertEqual(collector.events_of_type("stage")[-1]["stage"], failing_stage)
                finished = self._telemetry_client.emit.call_args_list[-1]
                self.assertEqual(finished.args, ("deploy_finished",))
                self.assertEqual(finished.kwargs["stage"], failing_stage)
                self.assertEqual(finished.kwargs["risk"], expected_risk)

    def test_deploy_no_wait_requests_reboot_without_wait_or_runtime_verify(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        payload_home = INTERNAL_HOME
        params = {"dry_run": False, "no_wait": True}
        params["confirmation_id"] = self.confirmation_id_for(
            "deploy",
            params,
            {
                "host": "root@10.0.0.2",
                "payload_family": "netbsd6_samba4",
                "netbsd4": False,
                "requires_reboot": True,
                "no_wait": True,
                "startup_mode": "reboot_then_verify",
            },
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=disk_lists.list_with(INTERNAL_VOLUME)):
                                with mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", return_value=PayloadHomeSelection(payload_home, ())):
                                    with mock.patch("timecapsulesmb.services.deploy.verify_payload_home_conn", return_value=SimpleNamespace(ok=True, detail="ok")):
                                        with mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload"):
                                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions"):
                                                with mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes"):
                                                    with mock.patch("timecapsulesmb.services.deploy.reboot_device", side_effect=self.fake_reboot_request) as reboot:
                                                        with mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn") as verify_runtime:
                                                            rc = service.run_api_request(
                                                                {
                                                                    "operation": "deploy",
                                                                    "params": params,
                                                                },
                                                                collector.sink,
                                                            )

        self.assertEqual(rc, 0)
        reboot.assert_called_once()
        self.assertIs(reboot.call_args.kwargs["wait"], False)
        verify_runtime.assert_not_called()
        payload = collector.events_of_type("result")[0]["payload"]
        self.assertEqual(payload["reboot_requested"], True)
        self.assertEqual(payload["waited"], False)
        self.assertEqual(payload["verified"], False)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["reboot_was_attempted"], True)
        self.assertEqual(finished["device_came_back_after_reboot"], False)

    def test_deploy_netbsd4_no_wait_requests_reboot_without_activation(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=netbsd4_probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4-netbsd4be/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service-netbsd4be/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync-netbsd4be/rsync"),
        }
        payload_home = INTERNAL_HOME
        params = {"dry_run": False, "no_wait": True}
        params["confirmation_id"] = self.confirmation_id_for(
            "deploy",
            params,
            {
                "host": "root@10.0.0.2",
                "payload_family": "netbsd4be_samba4",
                "netbsd4": True,
                "requires_reboot": True,
                "no_wait": True,
                "startup_mode": "reboot_then_activate",
            },
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=disk_lists.list_with(INTERNAL_VOLUME)):
                                with mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", return_value=PayloadHomeSelection(payload_home, ())):
                                    with mock.patch("timecapsulesmb.services.deploy.verify_payload_home_conn", return_value=SimpleNamespace(ok=True, detail="ok")):
                                        with mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload"):
                                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions"):
                                                with mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes"):
                                                    with mock.patch("timecapsulesmb.services.deploy.reboot_device", side_effect=self.fake_reboot_request) as reboot:
                                                        with mock.patch("timecapsulesmb.services.deploy.start_netbsd4_runtime_after_reboot") as start_runtime:
                                                            rc = service.run_api_request(
                                                                {
                                                                    "operation": "deploy",
                                                                    "params": params,
                                                                },
                                                                collector.sink,
                                                            )

        self.assertEqual(rc, 0)
        self.assertEqual(set(vars(connection)), {"host", "password", "ssh_opts", "home"})
        reboot.assert_called_once()
        start_runtime.assert_not_called()
        payload = collector.events_of_type("result")[0]["payload"]
        self.assertEqual(payload["reboot_requested"], True)
        self.assertEqual(payload["waited"], False)
        self.assertEqual(payload["verified"], False)

    def test_deploy_no_wait_reports_reboot_request_failure(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        payload_home = INTERNAL_HOME
        params = {"dry_run": False, "no_wait": True}
        params["confirmation_id"] = self.confirmation_id_for(
            "deploy",
            params,
            {
                "host": "root@10.0.0.2",
                "payload_family": "netbsd6_samba4",
                "netbsd4": False,
                "requires_reboot": True,
                "no_wait": True,
                "startup_mode": "reboot_then_verify",
            },
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=disk_lists.list_with(INTERNAL_VOLUME)):
                                with mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", return_value=PayloadHomeSelection(payload_home, ())):
                                    with mock.patch("timecapsulesmb.services.deploy.verify_payload_home_conn", return_value=SimpleNamespace(ok=True, detail="ok")):
                                        with mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload"):
                                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions"):
                                                with mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes"):
                                                    with mock.patch("timecapsulesmb.services.deploy.reboot_device", side_effect=RebootFlowError("ACP reboot request failed: refused", code="remote_error")) as reboot:
                                                        with mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn") as verify_runtime:
                                                            rc = service.run_api_request(
                                                                {
                                                                    "operation": "deploy",
                                                                    "params": params,
                                                                },
                                                                collector.sink,
                                                            )

        self.assertEqual(rc, 1)
        reboot.assert_called_once()
        self.assertIs(reboot.call_args.kwargs["wait"], False)
        verify_runtime.assert_not_called()
        errors = collector.events_of_type("error")
        self.assertEqual(errors[0]["code"], "remote_error")
        self.assertIn("ACP reboot request failed: refused", errors[0]["message"])
        self.assertEqual(collector.events_of_type("result"), [])

    def run_deploy_with_reboot_failure(self, failure: RebootFlowError):
        """A confirmed NetBSD 6 deploy whose reboot wait fails as `failure`
        once the device went down."""
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        payload_home = INTERNAL_HOME
        params = {"dry_run": False, "no_wait": False}
        params["confirmation_id"] = self.confirmation_id_for(
            "deploy",
            params,
            {
                "host": "root@10.0.0.2",
                "payload_family": "netbsd6_samba4",
                "netbsd4": False,
                "requires_reboot": True,
                "no_wait": False,
                "startup_mode": "reboot_then_verify",
            },
        )

        def reboot_timeout(*_args, callbacks=None, **_kwargs):
            if callbacks is not None:
                callbacks.stage("wait_for_reboot_up")
                callbacks.update(device_came_back_after_reboot=False)
            raise failure

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=disk_lists.list_with(INTERNAL_VOLUME)):
                                with mock.patch("timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn", return_value=PayloadHomeSelection(payload_home, ())):
                                    with mock.patch("timecapsulesmb.services.deploy.verify_payload_home_conn", return_value=SimpleNamespace(ok=True, detail="ok")):
                                        with mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload"):
                                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions"):
                                                with mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes"):
                                                    with mock.patch("timecapsulesmb.services.deploy.reboot_device", side_effect=reboot_timeout) as reboot_wait:
                                                        rc = service.run_api_request(
                                                            {
                                                                "operation": "deploy",
                                                                "params": params,
                                                            },
                                                            collector.sink,
                                                        )

        self.assertEqual(rc, 1)
        reboot_wait.assert_called_once()
        self.assertEqual(collector.events_of_type("result"), [])
        return collector.events_of_type("error")

    def test_deploy_reboot_up_timeout_uses_app_recovery_guidance(self) -> None:
        errors = self.run_deploy_with_reboot_failure(
            RebootFlowError("Timed out waiting for SSH after reboot.", code="reboot_not_finished"),
        )
        self.assertEqual(errors[0]["code"], "reboot_not_finished")
        self.assertEqual(errors[0]["message"], "Timed out waiting for SSH after reboot.")
        self.assertEqual(errors[0]["recovery"]["localization_key"], "deploy.reboot_not_finished")
        # The app looks for the device again itself; no step asks the user to.
        self.assertFalse(any("Discover" in action for action in errors[0]["recovery"]["actions"]))

    def test_deploy_whose_acpd_stopped_says_the_update_is_installed(self) -> None:
        from timecapsulesmb.services.deploy import UPDATE_STARTS_NOTE
        from timecapsulesmb.services.reboot import ACPD_STOPPED_MESSAGE

        errors = self.run_deploy_with_reboot_failure(
            RebootFlowError(f"{ACPD_STOPPED_MESSAGE} {UPDATE_STARTS_NOTE}", code="acpd_broken"))

        self.assertEqual(errors[0]["code"], "acpd_broken")
        recovery = errors[0]["recovery"]
        # Not the refusal's "try again": the payload is on the device already.
        self.assertEqual(recovery["localization_key"], "deploy.acpd_broken.wait_for_reboot_up")
        self.assertIn("The update is installed", recovery["message"])
        self.assertEqual(recovery["actions"][1], "Wait 2 minutes for the device to start up, then run “Checkup”.")
        self.assertFalse(any("try again" in action for action in recovery["actions"]))
        self.assertEqual(recovery["action_ids"], ["run_checkup"])

    def test_deploy_reboot_records_lifecycle_fields(self) -> None:
        collector = CollectingSink()
        context = AppOperationContext("deploy", collector.sink)
        context.update_fields(reboot_was_attempted=False, device_came_back_after_reboot=False)
        device = FakeAcpDevice()
        with device.patched():
            reboot_device("root@10.0.0.2", "pw", wait=True, callbacks=context.to_operation_callbacks())

        self.assertEqual(device.calls.count("request"), 1)
        self.assertEqual(context.finish_fields["reboot_was_attempted"], True)
        self.assertEqual(context.finish_fields["device_came_back_after_reboot"], True)
        self.assertEqual(context.diagnostics.debug_fields["reboot_request_strategy"], "network_acp")
        self.assertEqual(context.diagnostics.debug_fields["acp_reboot_succeeded"], True)
        execution = context.execution_telemetry(result="success")
        self.assertEqual(execution["measurements"]["reboot_request"][0]["strategy"], "network_acp")
        cycle = execution["measurements"]["reboot_cycle"][0]
        self.assertEqual(cycle["result"], "success")
        self.assertEqual(cycle["u0_sec"], 3600)
        self.assertIn("uptime_at_return_sec", cycle)

    def test_a_device_found_at_another_address_moves_the_context_connection(self) -> None:
        context = AppOperationContext("deploy", CollectingSink().sink)
        context.connection = SshConnection("root@10.0.0.2", "pw", "-o foo")

        context.to_operation_callbacks().update_fields(current_host="root@10.0.0.9")

        self.assertEqual(context.connection, SshConnection("root@10.0.0.9", "pw", "-o foo"))

    def test_deploy_no_wait_reboot_request_error_is_raised(self) -> None:
        collector = CollectingSink()
        context = AppOperationContext("deploy", collector.sink)
        device = FakeAcpDevice(request_error=ACPConnectionError("ACP receive failed: timed out"))
        with device.patched():
            with self.assertRaises(RebootFlowError) as raised:
                reboot_device("root@10.0.0.2", "pw", wait=False, callbacks=context.to_operation_callbacks())

        self.assertIn("ACP receive failed: timed out", str(raised.exception))
        self.assertEqual(raised.exception.code, "remote_error")

    def run_confirmed_deploy_with_mast(
        self,
        mast_discovery,
        *,
        payload_home_selection: PayloadHomeSelection | None = None,
        select_payload_home_side_effect=None,
        run_remote_actions_side_effect=None,
        upload_side_effect=None,
        probe_state: ProbedDeviceState | None = None,
    ) -> tuple[int, CollectingSink]:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probe_state or probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        params = {"dry_run": False}
        params["confirmation_id"] = self.confirmation_id_for(
            "deploy",
            params,
            {
                "host": "root@10.0.0.2",
                "payload_family": "netbsd6_samba4",
                "netbsd4": False,
                "requires_reboot": True,
                "no_wait": False,
                "startup_mode": "reboot_then_verify",
            },
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=mast_discovery):
                                with ExitStack() as stack:
                                    self.disk_evidence = stack.enter_context(mock.patch(
                                        "timecapsulesmb.services.deploy.read_disk_evidence_conn",
                                        return_value={"remote_kernel_disknames": "sd0"}))
                                    if select_payload_home_side_effect is not None:
                                        stack.enter_context(
                                            mock.patch(
                                                "timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn",
                                                side_effect=select_payload_home_side_effect,
                                            )
                                        )
                                    elif payload_home_selection is not None:
                                        stack.enter_context(
                                            mock.patch(
                                                "timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn",
                                                return_value=payload_home_selection,
                                            )
                                        )
                                    if run_remote_actions_side_effect is not None:
                                        stack.enter_context(
                                            mock.patch(
                                                "timecapsulesmb.services.deploy.run_remote_actions",
                                                side_effect=run_remote_actions_side_effect,
                                            )
                                        )
                                    if upload_side_effect is not None:
                                        stack.enter_context(
                                            mock.patch(
                                                "timecapsulesmb.services.deploy.upload_deployment_payload",
                                                side_effect=upload_side_effect,
                                            )
                                        )
                                    rc = service.run_api_request(
                                        {
                                            "operation": "deploy",
                                            "params": params,
                                        },
                                        collector.sink,
                                    )
        return rc, collector

    def test_deploy_reports_no_mast_volumes_as_no_disk_code(self) -> None:
        rc, collector = self.run_confirmed_deploy_with_mast(
            disk_lists.list_of()
        )

        self.assertEqual(rc, 1)
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "deploy_no_disk_detected")
        self.assertEqual(error["recovery"]["title"], "No internal disk detected")
        self.assertEqual(error["recovery"]["action_ids"], [])
        self.assertNotIn("nbns_enabled", self._telemetry_factory.call_args.kwargs)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["stage"], "read_mast")
        self.assertEqual(finished["device_family"], "netbsd6_samba4")
        self.assertEqual(finished["device_os_version"], "NetBSD 6.0 (earmv4)")
        self.assertEqual(finished["device_model"], "TimeCapsule8,119")
        self.assertEqual(finished["device_syap"], "119")
        self.assertNotIn("nbns_enabled", finished)
        self.assertEqual(finished["reboot_was_attempted"], False)
        self.assertEqual(finished["device_came_back_after_reboot"], False)
        self.assertEqual(finished["deploy_startup_mode"], "reboot_then_verify")
        self.assertEqual(finished["internal_disk_state"], "not_listed")

    def test_deploy_that_gets_no_disk_list_does_not_say_there_is_no_disk(self) -> None:
        # The failed get says nothing about the disks: no reseating, no wipe.
        rc, collector = self.run_confirmed_deploy_with_mast(
            disk_lists.found_text(failed_get("MaSt"), attempts=10))

        self.assertEqual(rc, 1)
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "disks_unreadable")
        self.assertEqual(error["recovery"]["localization_key"], "disks_unreadable")
        self.assertEqual(error["recovery"]["action_ids"], [])
        self.assertTrue(error["recovery"]["retryable"])
        self.assertNotIn("detected", error["message"])
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertNotIn("internal_disk_state", finished)
        self.disk_evidence.assert_not_called()

    def airport_extreme_probed_state(self) -> ProbedDeviceState:
        state = probed_state()
        compatibility = replace(
            state.compatibility, syap_candidates=("120",), model_candidates=("AirPort7,120",),
        )
        return replace(state, compatibility=compatibility)

    def test_deploy_on_airport_extreme_without_usb_disk_asks_for_a_usb_disk(self) -> None:
        # An Extreme has no internal disk; "No internal disk detected" sent
        # AirPort Extreme owners to reseat a disk they do not have.
        rc, collector = self.run_confirmed_deploy_with_mast(
            disk_lists.list_of(attempts=10),
            probe_state=self.airport_extreme_probed_state(),
        )

        self.assertEqual(rc, 1)
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "deploy_no_usb_disk_detected")
        self.assertIn("An AirPort Extreme has no internal disk", error["message"])
        self.assertEqual(error["recovery"]["title"], "No USB disk detected")

    def test_deploy_reports_disk_without_hfs_as_no_hfs_partition_code(self) -> None:
        # gpt finds no partition table on the disk itself either.
        with mock.patch("timecapsulesmb.services.deploy.read_gpt_verdict_conn", return_value=GptVerdict("blank")) as gpt:
            rc, collector = self.run_confirmed_deploy_with_mast(
                disk_lists.list_of(disk_lists.INTERNAL_BLANK)
            )

        self.assertEqual(rc, 1)
        self.assertEqual(gpt.call_args.args[1], "wd0")
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "deploy_no_hfs_partition")
        self.assertEqual(error["recovery"]["title"], "The disk is not ready for installation")
        self.assertEqual(
            error["recovery"]["message"],
            "A disk was found, but it has no usable HFS partition for TimeCapsuleSMB. "
            "The disk may need formatting (for example, if it is formatted as APFS, exFAT, FAT32 or NTFS), "
            "its partition information may be damaged, or the disk itself may be failing.",
        )
        self.assertTrue(error["recovery"]["retryable"])
        # Retry first (healthy disks list no partitions for a while), then a
        # restart, then Wipe Internal Disk, which the error's button opens.
        self.assertEqual(error["recovery"]["actions"], [
            "Try running “Install / Update Samba” again in a few minutes.",
            "If it still fails, restart the device and try again after the disk spins up.",
            "If it is the internal disk and it holds nothing you need, use “Wipe Internal Disk”. It deletes everything "
            "on the internal disk and formats it for the device.",
            "Run “Install / Update Samba” again after the wipe.",
        ])
        self.assertEqual(error["recovery"]["action_ids"], ["wipe_disk"])
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["stage"], "read_mast")

    def test_a_device_without_an_internal_disk_is_told_to_erase_its_usb_disk_on_a_mac(self) -> None:
        # A USB disk with no usable volume, on an AirPort Extreme or on a Time
        # Capsule that lists no internal disk: Wipe Internal Disk would refuse
        # both, so the card says to erase the disk on a Mac and has no wipe
        # button. The Time Capsule's card is about its missing disk, and
        # erasing the USB disk comes last. An internal disk keeps the wipe.
        devices = (
            ("extreme", self.airport_extreme_probed_state(), False),
            ("time capsule without its disk", None, False),
            ("time capsule", None, True),
        )
        erase_on_a_mac = [
            "If the USB disk holds nothing you need, erase it on a Mac in Disk Utility as "
            "“Mac OS Extended (Journaled)”. This deletes everything on it.",
            "Connect it to the device, then run “Install / Update Samba”.",
        ]
        cases = (
            # An APFS disk: no HFS partition.
            (GptVerdict("foreign", ("apfs",)), "deploy_no_hfs_partition", "deploy.deploy_no_hfs_partition"),
            # Apple's HFS layout that Apple's disk service lists no volume of.
            (GptVerdict("apple_hfs"), "deploy_disk_not_mounted", "deploy.deploy_disk_not_mounted.read_mast"),
        )
        for verdict, code, key in cases:
            for name, probe_state, internal in devices:
                with self.subTest(code=code, device=name):
                    self._telemetry_client.emit.reset_mock()
                    with mock.patch("timecapsulesmb.services.deploy.read_gpt_verdict_conn", return_value=verdict):
                        rc, collector = self.run_confirmed_deploy_with_mast(
                            disk_lists.list_of(disk_lists.listed_disk("sd0", internal, None, "")), probe_state=probe_state,
                        )

                    self.assertEqual(rc, 1)
                    error = collector.events_of_type("error")[0]
                    missing = name == "time capsule without its disk"
                    self.assertEqual(error["code"], "deploy_internal_disk_not_detected" if missing else code)
                    recovery = error["recovery"]
                    steps = " ".join(recovery["actions"])
                    # Only the Time Capsule whose own disk is missing has
                    # something to say about it, and evidence to collect.
                    self.assertEqual("No internal disk was detected." in error["message"], missing)
                    self.assertEqual(self.disk_evidence.called, missing)
                    self.disk_evidence.reset_mock()
                    if missing:
                        self.assertEqual(recovery["localization_key"], "deploy.deploy_internal_disk_not_detected")
                        self.assertIn("did not report any internal disk", recovery["message"])
                        self.assertTrue(recovery["actions"][0].startswith("Unplug the device"))
                        self.assertEqual(recovery["action_ids"], [])
                        self.assertEqual(recovery["actions"][-2:], erase_on_a_mac)
                        self.assertNotIn("Wipe Internal Disk", steps)
                    elif not internal:
                        self.assertEqual(recovery["localization_key"], f"{key}.no_internal_disk")
                        self.assertEqual(recovery["action_ids"], [])
                        self.assertEqual(recovery["actions"][-2:], erase_on_a_mac)
                        self.assertNotIn("Wipe Internal Disk", steps)
                        self.assertNotIn("internal disk", steps)
                    else:
                        self.assertEqual(recovery["localization_key"], key)
                        self.assertEqual(recovery["action_ids"], ["wipe_disk"])
                        self.assertIn("“Wipe Internal Disk”", steps)
                        self.assertNotIn("erase it on a Mac", steps)
                    finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                    self.assertEqual(finished["stage"], "read_mast")
                    found = {"foreign": "foreign", "apple_hfs": "volume_not_listed"}[verdict.kind]
                    self.assertEqual(finished.get("internal_disk_state"),
                                     found if internal else "not_listed" if missing else None)

    def test_deploy_reports_each_unusable_volume_cause_with_its_own_code(self) -> None:
        # The app shows its own text for each code, so the cause decides it:
        # an unwritable volume, one the device would not keep mounted, and
        # one that never mounted.
        volume = MaStVolume(
            "wd0",
            "dk2",
            "/Volumes/dk2",
            "Data",
            "f42bdb83-c265-5522-a087-25606a4d0abf",
            True,
            "hfs",
        )
        cases = (
            (VolumeMountResult(True, "use_volume_rcs=0 mounted=yes"), False,
             "deploy_disk_not_writable", "No writable volume for the installation files"),
            (VolumeMountResult(False, "use_volume_rcs=1,1 mounted=yes"), None,
             "deploy_disk_not_confirmed", "Disk not kept mounted"),
            (VolumeMountResult(False, "use_volume_rcs=1,1 mounted=no"), None,
             "deploy_disk_not_mounted", "HFS disk not mounted"),
        )
        for mount, writable, code, title in cases:
            with self.subTest(code=code):
                self._telemetry_client.emit.reset_mock()
                rc, collector = self.run_confirmed_deploy_with_mast(
                    disk_lists.list_with(volume),
                    payload_home_selection=PayloadHomeSelection(None, (PayloadCandidateCheck(volume, mount, writable),)),
                )

                self.assertEqual(rc, 1)
                error = collector.events_of_type("error")[0]
                self.assertEqual(error["code"], code)
                self.assertEqual(error["recovery"]["title"], title)
                self.assertEqual(error["recovery"]["localization_key"], f"deploy.{code}")
                self.assertEqual(error["recovery"]["suggested_operation"], "deploy")
                # A volume that did not mount when asked may hold the backups:
                # no card here offers the wipe.
                self.assertNotIn("wipe_disk", error["recovery"].get("action_ids", []))
                finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                self.assertEqual(finished["result"], "failure")
                self.assertEqual(finished["stage"], "select_payload_home")

    def test_deploy_reports_write_test_timeout_code(self) -> None:
        volume = MaStVolume(
            "wd0",
            "dk2",
            "/Volumes/dk2",
            "Data",
            "f42bdb83-c265-5522-a087-25606a4d0abf",
            True,
            "hfs",
        )
        rc, collector = self.run_confirmed_deploy_with_mast(
            disk_lists.list_with(volume),
            select_payload_home_side_effect=StorageDeviceError(
                "The device did not finish a test write to the disk in time. A slow connection to the device can "
                "cause this, and so can a disk that is slow to respond.",
                code="disk_write_test_unresponsive",
            ),
        )

        self.assertEqual(rc, 1)
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "disk_write_test_unresponsive")
        self.assertIn("did not finish a test write to the disk in time", error["message"])
        self.assertEqual(error["recovery"]["title"], "The test write did not finish")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["stage"], "select_payload_home")

    def test_deploy_reports_manager_stop_timeout_code(self) -> None:
        volume = MaStVolume(
            "wd0",
            "dk2",
            "/Volumes/dk2",
            "Data",
            "f42bdb83-c265-5522-a087-25606a4d0abf",
            True,
            "hfs",
        )
        # Any process the stop left asleep on the disk: the manager, Samba,
        # an old release's helper.
        for name in ("service", "smbd", "mdns-advertiser"):
            with self.subTest(name=name):
                rc, collector = self.run_confirmed_deploy_with_mast(
                    disk_lists.list_with(volume),
                    payload_home_selection=PayloadHomeSelection(PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"), ()),
                    run_remote_actions_side_effect=SshError(stuck_stop_output(name).strip()),
                )

                self.assertEqual(rc, 1)
                error = collector.events_of_type("error")[0]
                self.assertEqual(error["code"], "manager_stop_timeout")
                self.assertEqual(error["recovery"]["localization_key"], "deploy.manager_stop_timeout")
                self.assertIn("A service on the device is stuck", error["message"])
                finished = self._telemetry_client.emit.call_args_list[-1].kwargs
                self.assertEqual(finished["result"], "failure")
                self.assertEqual(finished["stage"], "pre_upload_actions")

    def test_deploy_onto_a_disk_that_fills_up_says_so_instead_of_dd_output(self) -> None:
        # The room check passed (or could not tell), and the disk filled up
        # during the upload: Samba is already stopped, so Uninstall is the
        # way to free space.
        volume = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")

        def full_upload(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            if plan.uploads == [plan.migration_upload]:
                return
            raise SshError("dd: /Volumes/dk2/.samba4/smbd: No space left on device\n0+63 records in")

        rc, collector = self.run_confirmed_deploy_with_mast(
            disk_lists.list_with(volume),
            payload_home_selection=PayloadHomeSelection(PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"), ()),
            run_remote_actions_side_effect=lambda *args, **kwargs: None,
            upload_side_effect=full_upload,
        )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "deploy_disk_filled_up")
        self.assertTrue(error["message"].startswith("The disk filled up during the install. Samba is not running now."))
        self.assertEqual(error["recovery"]["localization_key"], "deploy.deploy_disk_filled_up")
        self.assertEqual(error["recovery"]["action_ids"], ["uninstall"])
        self.assertIn("Samba was stopped", error["recovery"]["message"])

    def test_deploy_onto_a_full_disk_stops_before_changing_anything(self) -> None:
        # The room check finds too little space: no remote action runs, and
        # the line naming the disk takes its name from the inventory's MaSt
        # volumes.
        from timecapsulesmb.deploy.migration import MigrationInventory

        volume = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        self._payload_disk.return_value = VolumeSpace(available_bytes=0, freed_bytes=0)
        remote_calls: list[object] = []
        with mock.patch("timecapsulesmb.services.deploy.inventory_metadata",
                        return_value=MigrationInventory((volume,), [], ["/Volumes/dk2/.samba4"], [], "")):
            rc, collector = self.run_confirmed_deploy_with_mast(
                disk_lists.list_with(volume),
                payload_home_selection=PayloadHomeSelection(PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"), ()),
                run_remote_actions_side_effect=lambda *args, **kwargs: remote_calls.append(args),
                upload_side_effect=lambda *args, **kwargs: None,
            )

        self.assertEqual(rc, 1)
        self.assertEqual(remote_calls, [])
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "deploy_disk_full")
        self.assertEqual(error["message"],
                         "The disk does not have enough free space for the installation files. Nothing was changed.")
        self.assertEqual(error["recovery"]["localization_key"], "deploy.deploy_disk_full")
        self.assertEqual(error["recovery"].get("action_ids", []), ["wipe_disk"])
        # The numbers reach the app once, as a translatable log line.
        lines = [event for event in collector.events_of_type("log")
                 if event.get("message_key") == "deploy.disk_space"]
        self.assertEqual([line["message_args"] for line in lines], [["Data", "0", "13"]])
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["stage"], "check_disk_space")

    def test_deploy_whose_write_the_disk_or_the_flash_failed_offers_what_can_help(self) -> None:
        # An I/O error with no kernel disk errors, and a volume mounted
        # read-only: the volume is mounted, so the card offers Disk Repair. An
        # error of the device's own flash: nothing done to the disk helps.
        volume = MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "f42bdb83-c265-5522-a087-25606a4d0abf", True, "hfs")
        cases = (
            ("dd: /Volumes/dk2/.samba4/smbd: Input/output error", "deploy_disk_io_error",
             "The disk reported an input/output error", "Input/output error on the disk"),
            ("dd: /Volumes/dk2/.samba4/smbd: Read-only file system", "deploy_disk_refused_folder",
             "The disk's volume is mounted read-only", "The disk refused the installation folder"),
            ("dd: /mnt/Flash/dfree.sh: Input/output error", "flash_write_failed",
             "The device's built-in flash storage reported an error", "Could not write to the device's flash storage"),
        )
        for text, code, lead, title in cases:
            with self.subTest(code=code):
                def failing_upload(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
                    if plan.uploads == [plan.migration_upload]:
                        return
                    raise SshError(text)

                with mock.patch("timecapsulesmb.services.deploy.read_disk_errors_conn", return_value=()), \
                        mock.patch("timecapsulesmb.device.probe.read_remote_command_conn", return_value=""):
                    rc, collector = self.run_confirmed_deploy_with_mast(
                        disk_lists.list_with(volume),
                        payload_home_selection=PayloadHomeSelection(PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"), ()),
                        run_remote_actions_side_effect=lambda *args, **kwargs: None,
                        upload_side_effect=failing_upload,
                    )

                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code)
                self.assertTrue(error["message"].startswith(lead))
                self.assertEqual(error["recovery"]["title"], title)
                self.assertEqual(error["recovery"]["localization_key"], f"deploy.{code}")
                self.assertEqual(error["recovery"].get("action_ids", []),
                                 [] if code == "flash_write_failed" else ["disk_repair"])

    def test_deploy_reports_payload_upload_timeout_code(self) -> None:
        volume = MaStVolume(
            "wd0",
            "dk2",
            "/Volumes/dk2",
            "Data",
            "f42bdb83-c265-5522-a087-25606a4d0abf",
            True,
            "hfs",
        )

        def timeout_upload(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            if plan.uploads == [plan.migration_upload]:
                return
            if on_uploading is not None:
                on_uploading(plan.uploads[0])
            raise SshUploadTimeout("Timed out copying smbd to remote path /Volumes/dk2/.samba4/smbd over SSH",
                                   bytes_on_device=4096)

        # A cabled device: no wpa_supplicant in its process list.
        with mock.patch("timecapsulesmb.device.acpd.read_processes",
                        return_value="  107 1 15 S 0 select 0:00.32 sshd\n  190 1 15 Ia 127 select 0:01.40 ACPd\ntcapsule-ps: end") as listing:
            rc, collector = self.run_confirmed_deploy_with_mast(
                disk_lists.list_with(volume),
                payload_home_selection=PayloadHomeSelection(PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"), ()),
                run_remote_actions_side_effect=lambda *args, **kwargs: None,
                upload_side_effect=timeout_upload,
            )

        self.assertEqual(rc, 1)
        listing.assert_called()
        error = collector.events_of_type("error")[0]
        self.assertEqual(error["code"], "payload_upload_timeout")
        self.assertIn("Copying the SMB payload timed out. A slow connection between this computer and the device can cause this, and so can a disk that is slow to respond.", error["message"])
        self.assertEqual(error["debug"]["cause"], "Timed out copying smbd to remote path /Volumes/dk2/.samba4/smbd over SSH")
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["stage"], "upload_smbd")
        self.assertIn("Caused by: Timed out copying smbd to remote path /Volumes/dk2/.samba4/smbd over SSH", finished["error"])

    def test_deploy_writes_disabled_install_telemetry_preference_to_flash_config(self) -> None:
        volume = MaStVolume(
            "wd0",
            "dk2",
            "/Volumes/dk2",
            "Data",
            "f42bdb83-c265-5522-a087-25606a4d0abf",
            True,
            "hfs",
        )
        captured: dict[str, str] = {}

        def capture_then_timeout(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()
            raise SshCommandTimeout("Timed out copying deployment payload")

        self._install_identity.return_value = SimpleNamespace(telemetry_enabled=False)
        rc, _collector = self.run_confirmed_deploy_with_mast(
            disk_lists.list_with(volume),
            payload_home_selection=PayloadHomeSelection(PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4"), ()),
            run_remote_actions_side_effect=lambda *args, **kwargs: None,
            upload_side_effect=capture_then_timeout,
        )

        self.assertEqual(rc, 1)
        self.assertIn("TELEMETRY=false\n", captured["flash_config"])

    def test_activate_requires_explicit_confirmation(self) -> None:
        collector = CollectingSink()

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target") as resolve_target:
                with mock.patch("timecapsulesmb.services.activation.probe_managed_runtime_conn") as runtime_probe:
                    with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as remote_actions:
                        rc = service.run_api_request({"operation": "activate", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        self.assert_confirmation(collector, "activate.netbsd4", {"netbsd4": True})
        resolve_target.assert_not_called()
        runtime_probe.assert_not_called()
        remote_actions.assert_not_called()

    def test_activate_accepts_confirmation_id(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=netbsd4_probed_state())
        params = {}
        params["confirmation_id"] = self.confirmation_id_for(
            "activate",
            params,
            {
                "host": "root@10.0.0.2",
                "netbsd4": True,
            },
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.services.activation.probe_managed_runtime_conn", return_value=managed_runtime_probe(True)):
                    with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as remote_actions:
                        rc = service.run_api_request(
                            {"operation": "activate", "params": params},
                            collector.sink,
                        )

        self.assertEqual(rc, 0)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertEqual(result["payload"]["already_active"], True)
        self.assertEqual(result["payload"]["schema_version"], 1)
        self.assertEqual(result["payload"]["summary"], "NetBSD 4 payload was already active.")
        remote_actions.assert_not_called()

    def test_activate_that_runs_actions_reports_the_netbsd4_followup(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=netbsd4_probed_state())
        params = {}
        params["confirmation_id"] = self.confirmation_id_for(
            "activate", params, {"host": "root@10.0.0.2", "netbsd4": True})

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.services.activation.probe_managed_runtime_conn", return_value=managed_runtime_probe(False)):
                    with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as remote_actions:
                        with mock.patch("timecapsulesmb.services.activation.verify_managed_runtime_ready"):
                            rc = service.run_api_request({"operation": "activate", "params": params}, collector.sink)

        self.assertEqual(rc, 0)
        remote_actions.assert_called_once()
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["already_active"], False)
        self.assertEqual(payload["summary_key"], "activation_completed_followup")
        self.assertEqual(payload["summary_args"], [])
        self.assertEqual(payload["summary"], NETBSD4_ACTIVATION_COMPLETED)
        self.assertEqual(payload["message"], NETBSD4_ACTIVATION_COMPLETED)

    def test_activate_rejects_saved_airport_express_before_touching_runtime(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.40", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=airport_express_probed_state())
        params = {}
        params["confirmation_id"] = self.confirmation_id_for(
            "activate", params, {"host": "root@10.0.0.40", "netbsd4": True})

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.40", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.services.activation.probe_managed_runtime_conn") as runtime_probe:
                    with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as remote_actions:
                        rc = service.run_api_request({"operation": "activate", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        runtime_probe.assert_not_called()
        remote_actions.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unsupported_device")
        self.assertIn("ar7240 processor", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "unsupported_device")

    def test_activate_on_netbsd6_reports_unsupported_operation_without_forget_advice(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        params = {}
        params["confirmation_id"] = self.confirmation_id_for(
            "activate", params, {"host": "root@10.0.0.2", "netbsd4": True})

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as remote_actions:
                    rc = service.run_api_request({"operation": "activate", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        remote_actions.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unsupported_device")
        self.assertIn("only supported for NetBSD 4", error["message"])
        self.assert_neutral_unsupported_device_recovery(error)

    def run_deploy_dry_run_against(
        self,
        probe_state: ProbedDeviceState,
        *,
        acp_error: str | None = None,
        ports: dict[int, str | None] | None = None,
    ):
        """A dry-run deploy whose port checks all get `acp_error`, port 22's the
        probe's own error where it has one, or each port's from `ports`."""
        collector = CollectingSink()
        given = ports or {22: probe_state.probe_result.ssh_port_error or acp_error, 5009: acp_error}
        target = SimpleNamespace(connection=SshConnection("root@10.0.0.2", "pw", "-o foo"), probe_state=probe_state)
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch(
                            "timecapsulesmb.checks.connection.tcp_connect_error",
                            side_effect=lambda _host, port, _timeout: given[port],
                        ) as acp_probe:
                            with mock.patch("timecapsulesmb.services.deploy.run_remote_actions", side_effect=AssertionError("no remote actions")):
                                rc = service.run_api_request({"operation": "deploy", "params": {"dry_run": True}}, collector.sink)
        return rc, collector, acp_probe

    def assert_not_unsupported_model_guidance(self, error: dict[str, object]) -> None:
        recovery = error["recovery"]
        self.assertTrue(recovery["retryable"])
        self.assertNotIn("cannot run TimeCapsuleSMB", recovery["message"])
        self.assertFalse(any("Forget" in action or "AirPort Express" in action for action in recovery["actions"]))

    def test_deploy_reports_ssh_turned_off_when_acp_still_answers(self) -> None:
        rc, collector, acp_probe = self.run_deploy_dry_run_against(
            failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet.", port_error="Connection refused"), acp_error=None,
        )

        self.assertEqual(rc, 1)
        # The probe's refusal is asked for again, from where this Mac is now.
        self.assertEqual([call.args[1] for call in acp_probe.call_args_list], [22, 5009])
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "ssh_disabled")
        self.assertIn("SSH is turned off on the device.\nAirPort ACP answers at 10.0.0.2", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "ssh_disabled")
        self.assertEqual(error["recovery"]["action_ids"], ["open_ssh_access"])
        self.assert_not_unsupported_model_guidance(error)
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        self.assertEqual((finished["stage"], finished["error_code"]), ("check_compatibility", "ssh_disabled"))

    def test_deploy_reports_unreachable_device_when_neither_ssh_nor_acp_answers(self) -> None:
        rc, collector, _acp_probe = self.run_deploy_dry_run_against(
            failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet."), acp_error="[Errno 64] Host is down",
        )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_unreachable")
        self.assertIn("The device is not answering.\nNeither SSH port 22 nor AirPort ACP port 5009 is reachable at 10.0.0.2", error["message"])
        self.assertIn("Host is down", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "device_unreachable")
        self.assert_not_unsupported_model_guidance(error)

    def test_a_silent_device_is_judged_against_the_router_the_app_saved(self) -> None:
        # The app sends the router it saved from the last operation that reached
        # the device; the helper compares this computer's router with it.
        home, other = "aa:00:00:00:00:01", "aa:00:00:00:00:02"
        networks = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        cases = (
            ("deploy", home, home, "device_silent"),
            ("deploy", home, other, "device_off_network"),
            ("deploy", None, home, "device_unreachable"),
        )
        for operation, saved, now, code in cases:
            with self.subTest(operation=operation, saved=saved, now=now), tempfile.TemporaryDirectory() as tmp:
                config_path = Path(tmp) / ".env"
                config_path.write_text("TC_HOST=root@10.0.0.2\nTC_PASSWORD=pw\n")
                params: dict[str, object] = {"config": str(config_path)}
                if saved is not None:
                    params["lan_router_mac"] = saved
                params["dry_run"] = True
                place = NetworkPlace(networks, (Router("en0", "10.0.0.1", now),))
                collector = CollectingSink()
                with mock.patch("timecapsulesmb.services.runtime.probe_managed_connection_state",
                                return_value=failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet.")), \
                        mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                        mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place), \
                        mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths",
                                   return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
                        mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                    rc = service.run_api_request({"operation": operation, "params": params}, collector.sink)
                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code)
                self.assertEqual(error["recovery"]["localization_key"], code)

    def test_every_device_operation_judges_a_silent_device_by_the_saved_router(self) -> None:
        # Nothing answers at the saved address, on either port, with the ACP
        # read and SSH's own look failing too. Every operation that talks to the
        # device ends with where this Mac is against the router the app saved,
        # never remote_error or a raw SSH failure: the probe failure (deploy,
        # activate, flash), the ACPd preflight (uninstall, Disk Repair, Wipe),
        # the ACP port probe (SSH Access, Add Device run again) and Checkup's
        # SSH check all reach checks.connection. Silence is a
        # timeout, or the "Host is down" macOS gives for a device on its network
        # that is off; in the app, no route may be macOS's Local Network block.
        home, other = "aa:00:00:00:00:01", "aa:00:00:00:00:02"
        networks = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        closed = failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet.")
        operations = {
            "deploy": {"dry_run": True},
            "activate": {},
            "doctor": {},
            "flash": {"action": "backup"},
            "fsck": {"volume": "dk2"},
            "set-ssh": {"action": "enable"},
            "uninstall": {},
            "wipe-disk": {},
            "configure": {"host": "root@10.0.0.2", "password": "pw"},
        }
        cases = [
            (silence, now, code)
            for silence in ("timed out", "[Errno 64] Host is down")
            for now, code in ((home, "device_silent"), (other, "device_off_network"))
        ]
        for silence, now, code in cases:
            place = NetworkPlace(networks, (Router("en0", "10.0.0.1", now),))
            unanswered = AirportAcpReading(password_matches=None, error=f"ACP receive failed: {silence}")
            ssh_error = SshNetworkError(f"ssh: connect to host 10.0.0.2 port 22: {silence}")
            ssh_failed = SshCommandProbeResult(ok=False, detail=str(ssh_error), error=ssh_error)
            for operation, extra in operations.items():
                with self.subTest(operation=operation, silence=silence, code=code), tempfile.TemporaryDirectory() as tmp:
                    config_path = Path(tmp) / ".env"
                    config_path.write_text("TC_HOST=root@10.0.0.2\nTC_PASSWORD=pw\n")
                    params: dict[str, object] = {"config": str(config_path), "lan_router_mac": home, **extra}
                    if operation == "activate":
                        params["confirmation_id"] = self.confirmation_id_for(
                            "activate", dict(params), {"host": "root@10.0.0.2", "netbsd4": True},
                        )
                    collector = CollectingSink()
                    with mock.patch("timecapsulesmb.services.runtime.probe_managed_connection_state", return_value=closed), \
                            mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=silence), \
                            mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=silence), \
                            mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                            mock.patch("timecapsulesmb.services.acp_ssh.locate_airport",
                                       return_value=LocateResult("not_found")), \
                            mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value=silence), \
                            mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=silence), \
                            mock.patch("timecapsulesmb.app.ops.configure.probe_connection_state", return_value=closed), \
                            mock.patch("timecapsulesmb.checks.connection.probe_ssh_command_conn", return_value=ssh_failed), \
                            mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=unanswered), \
                            mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place), \
                            mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths",
                                       return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
                            mock.patch("timecapsulesmb.services.deploy.validate_artifacts",
                                       return_value=[("smbd", True, "ok")]), \
                            mock.patch("timecapsulesmb.discovery.bonjour.BonjourQuery.browse", return_value=(
                                BonjourDiscoverySnapshot([], []), BonjourQueryDiagnostics("zeroconf", [], 0, 0, 0, 0),
                            )):
                        rc = service.run_api_request({"operation": operation, "params": params}, collector.sink)
                    self.assertEqual(rc, 1)
                    if operation == "doctor":
                        result = self.assert_single_terminal_event(collector, "result")
                        failed = [check["details"].get("code") for check in result["payload"]["results"]
                                  if check["status"] == "FAIL"]
                        self.assertIn(code, failed)
                    else:
                        error = self.assert_single_terminal_event(collector, "error")
                        self.assertEqual(error["code"], code, error.get("message"))
                        if operation == "configure" and code == "device_silent":
                            # Add Device has nothing saved to run a Checkup on.
                            self.assertEqual(error["recovery"]["localization_key"], "configure.device_silent")
                            self.assertNotIn("run_checkup", error["recovery"]["action_ids"])
                        elif code == "device_silent":
                            self.assertEqual(error["recovery"]["localization_key"], "device_silent")

    def test_every_operation_of_an_app_this_mac_refuses_shows_that_card(self) -> None:
        # An app the user denied Local Network access: macOS refuses its own
        # connects and its ssh. A connect it cannot explain is no proof, but
        # this Mac being on the device's network does not make that a silent
        # device, which the user would unplug.
        home = "aa:00:00:00:00:01"
        networks = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        place = NetworkPlace(networks, (Router("en0", "10.0.0.1", home),))
        operations = {
            "deploy": {"dry_run": True}, "activate": {}, "flash": {"action": "backup"}, "fsck": {"volume": "dk2"},
            "uninstall": {}, "wipe-disk": {}, "set-ssh": {"action": "enable"},
            # Work without a restart has a preflight of its own.
            "uninstall, no reboot": {"no_reboot": True}, "fsck, no reboot": {"volume": "dk2", "no_reboot": True},
        }
        for no_route, code in ((TURNED_DOWN, "acp_no_route"),
                               ("[Errno 65] No route to host, for an unknown reason", "device_unreachable")):
            closed = replace(unreachable_probed_state().probe_result, ssh_port_error=no_route)
            for operation, extra in operations.items():
                with self.subTest(operation=operation, code=code), tempfile.TemporaryDirectory() as tmp:
                    config_path = Path(tmp) / ".env"
                    config_path.write_text("TC_HOST=root@10.0.0.2\nTC_PASSWORD=pw\n")
                    params: dict[str, object] = {
                        "config": str(config_path), "lan_router_mac": home, "airport_mac": "24:a0:74:74:79:08", **extra,
                    }
                    if operation == "activate":
                        params["confirmation_id"] = self.confirmation_id_for(
                            "activate", dict(params), {"host": "root@10.0.0.2", "netbsd4": True},
                        )
                    collector = CollectingSink()
                    with mock.patch.dict(os.environ, {"TCAPSULE_CLIENT": "macos_gui"}), \
                            mock.patch("timecapsulesmb.core.install.sys.platform", "darwin"), \
                            mock.patch("timecapsulesmb.checks.connection.on_a_mac", return_value=True), \
                            mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=no_route), \
                            mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place), \
                            mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=AirportAcpReading(
                                password_matches=None, error=f"Could not connect to ACP on 10.0.0.2:5009: {no_route}")), \
                            mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=LocateResult("not_moved")) as lookup, \
                            mock.patch("timecapsulesmb.services.runtime.probe_connection_state",
                                       return_value=ProbedDeviceState(closed, compatibility=None)), \
                            mock.patch("timecapsulesmb.services.runtime.CLOSED_SSH_RECHECK_WINDOW_SECONDS", 0), \
                            mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value=no_route), \
                            mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=no_route), \
                            mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                            mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths",
                                       return_value=SimpleNamespace(distribution_root=REPO_ROOT)), \
                            mock.patch("timecapsulesmb.services.deploy.validate_artifacts",
                                       return_value=[("smbd", True, "ok")]):
                        rc = service.run_api_request({"operation": operation.split(",")[0], "params": params}, collector.sink)
                    self.assertEqual(rc, 1)
                    lookup.assert_called_once()
                    error = self.assert_single_terminal_event(collector, "error")
                    self.assertEqual(error["code"], code, error.get("message"))
                    if code == "acp_no_route":
                        self.assertIn("This Mac did not let TimeCapsuleSMB connect to 10.0.0.2.", error["message"])
                        self.assertEqual(error["recovery"]["localization_key"], "acp_no_route")
                        self.assertEqual(error["recovery"]["action_ids"], ["open_system_settings", "retry"])
                        self.assert_not_unsupported_model_guidance(error)
                    else:
                        self.assertEqual(error["recovery"]["local_network_block"], "possible")
                        # Nothing explains the error, so the device may be up.
                        self.assertEqual(error["recovery"]["localization_key"], "device_unreachable.no_unplug")
                        self.assertFalse(any("nplug" in step for step in error["recovery"]["actions"]))

    def test_deploy_reports_a_link_local_address_on_a_missing_interface_with_its_own_card(self) -> None:
        # 8db57d3a and 35f4dcc6: a saved fe80::...%en8 after en8 went away.
        with mock.patch("timecapsulesmb.checks.connection.link_local_interface_gone", return_value="en8"):
            rc, collector, acp_probe = self.run_deploy_dry_run_against(
                failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet."),
                acp_error="[Errno 65] No route to host",
            )

        self.assertEqual(rc, 1)
        acp_probe.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "link_local_interface_gone")
        self.assertIn("(en8)", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "link_local_interface_gone")
        # It offers the same way out as a device whose identity could not be confirmed.
        self.assertEqual(error["recovery"]["suggested_operation"], "configure")
        self.assert_not_unsupported_model_guidance(error)

    def test_work_without_a_restart_names_why_port_22_does_not_let_this_mac_in(self) -> None:
        # Uninstall and Disk Repair without a restart have no ACP step whose
        # preflight looks at port 22: the same look runs first, so a saved
        # link-local address on a missing interface, SSH turned off or a silent
        # device each get their own card, never ssh's raw "No route to host".
        cases = (
            ("link-local interface gone", "[Errno 65] No route to host", "en7", {}, "link_local_interface_gone"),
            ("SSH off", "[Errno 61] Connection refused", None, {5009: None}, "ssh_disabled"),
            ("nothing answers", "timed out", None, {5009: "timed out", 22: "timed out"}, "device_unreachable"),
            # A timeout beside an answering ACP may be a slow link, not SSH
            # off: the work goes on to its question.
            ("port 22 only timed out while ACP answers", "timed out", None, {5009: None}, "confirmation_required"),
        )
        for operation in ("uninstall", "fsck"):
            for name, port_error, interface, ports, code in cases:
                with self.subTest(operation=operation, case=name):
                    collector = CollectingSink()
                    config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
                    connection = SshConnection("root@10.0.0.2", "pw", "")
                    resolver = ("timecapsulesmb.app.ops.common.resolve_env_connection" if operation == "uninstall"
                                else "timecapsulesmb.app.ops.common.resolve_env_connection")
                    with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                            mock.patch(resolver, return_value=connection), \
                            mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value=port_error), \
                            mock.patch("timecapsulesmb.checks.connection.link_local_interface_gone", return_value=interface), \
                            mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                                       side_effect=lambda _host, port, *_args, **_kwargs: (
                                           port_error if port == 22 else ports.get(port, "timed out"))), \
                            mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall, \
                            mock.patch("timecapsulesmb.app.ops.maintenance.run_fsck") as fsck:
                        rc = service.run_api_request(
                            {"operation": operation, "params": {"no_reboot": True, "volume": "dk2"}
                             if operation == "fsck" else {"no_reboot": True}},
                            collector.sink,
                        )

                    self.assertEqual(rc, 1)
                    error = self.assert_single_terminal_event(collector, "error")
                    self.assertEqual(error["code"], code)
                    self.assertNotIn("No route to host", error["message"].split("\n")[0])
                    uninstall.assert_not_called()
                    fsck.assert_not_called()

    def test_deploy_reports_a_stuck_acpd_when_acp_goes_unanswered_while_ssh_refuses(self) -> None:
        rc, collector, acp_probe = self.run_deploy_dry_run_against(
            failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet."),
            ports={5009: "timed out", 22: "[Errno 61] Connection refused"},
        )

        self.assertEqual(rc, 1)
        # Both ports, and ACP's once more with both: an unplug needs it seen twice.
        self.assertEqual(sorted(call.args[1] for call in acp_probe.call_args_list), [22, 22, 5009, 5009])
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "acpd_broken")
        self.assertEqual(
            error["message"],
            "The device answers on the network, but its AirPort service does not.\n"
            "AirPort ACP port 5009 does not answer at 10.0.0.2 (timed out), while SSH port 22 refused a connection.",
        )
        self.assertEqual(error["recovery"]["localization_key"], "acpd_broken")
        self.assertEqual(error["recovery"]["actions"][0], "Unplug the device, wait 10 seconds and plug it back in.")
        self.assert_not_unsupported_model_guidance(error)

    def test_deploy_reports_each_ssh_login_failure_with_its_own_code(self) -> None:
        # A rejected SSH password is said in plain words, by what the AirPort
        # service says of it, with ssh's text as the facts; the others keep
        # ssh's text.
        cases = (
            (SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR, False, "auth_failed",
             f"{AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE}\n{AUTH_REJECTED_ERROR}"),
            (SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR, True, "ssh_password_not_applied",
             f"{SSH_PASSWORD_NOT_APPLIED_MESSAGE}\n{AUTH_REJECTED_ERROR}"),
            (SshAccessStatus.ALGORITHM_NEGOTIATION_FAILED, "no matching key exchange method found", True,
             "ssh_compatibility_failed", None),
            (SshAccessStatus.TRANSPORT_FAILED, KEX_CLOSED_ERROR, True, "ssh_transport_failed", None),
            (SshAccessStatus.CLIENT_FAILED, "Upgrade OpenSSH", True, "ssh_client_failed", None),
            (SshAccessStatus.LOCAL_NETWORK_FILTERED, LOCAL_NETWORK_FILTERED_MESSAGE, True, "local_network_filtered", None),
            (SshAccessStatus.DEVICE_PROBE_FAILED, "Failed to determine remote device OS compatibility.", True,
             "device_probe_failed", None),
        )
        for status, message, acp_matches, code, shown in cases:
            with self.subTest(code=code), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(acp_matches)):
                self._telemetry_client.emit.reset_mock()
                rc, collector, acp_probe = self.run_deploy_dry_run_against(failed_probe_state(status, message))

                self.assertEqual(rc, 1)
                # Only a closed SSH port needs the ACP port check to say why.
                acp_probe.assert_not_called()
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code)
                self.assertEqual(error["message"], shown or message)
                self.assert_not_unsupported_model_guidance(error)

    def test_deploy_still_rejects_an_airport_express_it_logged_in_to(self) -> None:
        rc, collector, acp_probe = self.run_deploy_dry_run_against(airport_express_probed_state())

        self.assertEqual(rc, 1)
        acp_probe.assert_not_called()
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unsupported_device")
        self.assertIn("ar7240 processor", error["message"])
        self.assertIn("AirPort Express", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "deploy.unsupported_device")
        self.assertIn("Forget this device", error["recovery"]["actions"][1])

    def test_deploy_reports_a_device_without_a_payload_as_unsupported(self) -> None:
        rc, collector, _acp_probe = self.run_deploy_dry_run_against(
            ProbedDeviceState(probe_result=probed_state().probe_result, compatibility=unsupported_compatibility()),
        )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unsupported_device")
        self.assertIn("Unsupported device OS", error["message"])

    def test_deploy_reports_an_uncoded_device_error_as_a_retryable_remote_error(self) -> None:
        collector = CollectingSink()
        target = SimpleNamespace(connection=SshConnection("root@10.0.0.2", "pw", "-o foo"), probe_state=probed_state())
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.app.ops.deploy.prepare_deploy_preflight", side_effect=DeviceError("probe output was cut short")):
                        rc = service.run_api_request({"operation": "deploy", "params": {"dry_run": True}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "remote_error")
        self.assertTrue(error["recovery"]["retryable"])

    def run_activate_against_probe(self, probe_state: ProbedDeviceState, *, acp_error: str | None = None):
        collector = CollectingSink()
        target = SimpleNamespace(connection=SshConnection("root@10.0.0.40", "pw", "-o foo"), probe_state=probe_state)
        params = {"confirmation_id": self.confirmation_id_for("activate", {}, {"host": "root@10.0.0.40", "netbsd4": True})}
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.40", "TC_PASSWORD": "pw"})
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=acp_error):
                    with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as remote_actions:
                        rc = service.run_api_request({"operation": "activate", "params": params}, collector.sink)
        remote_actions.assert_not_called()
        return rc, collector

    def test_activate_reports_unreachable_device_instead_of_an_unsupported_model(self) -> None:
        rc, collector = self.run_activate_against_probe(
            failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet."), acp_error="timed out",
        )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "device_unreachable")
        self.assertFalse(error["message"].startswith("DeviceError"))
        self.assert_not_unsupported_model_guidance(error)

    def test_activate_reports_rejected_password_so_the_app_can_ask_for_it(self) -> None:
        # SSH and the AirPort service both reject the saved password.
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(False)):
            rc, collector = self.run_activate_against_probe(failed_probe_state(SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR))

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertIn("replace_password", error["recovery"]["action_ids"])

    def run_flash_backup_against_probe(
        self, probe_state: ProbedDeviceState, *, acp_error: str | None = None, airport_mac: str | None = None,
    ):
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2"}, file_values={"TC_HOST": "root@10.0.0.2"})
        params: dict[str, object] = {"action": "backup", "credentials": {"password": "pw"}}
        if airport_mac:
            # A saved device: following it reads the password at its address.
            params["airport_mac"] = airport_mac
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.services.runtime.probe_connection_state", return_value=probe_state):
                # Diagnose the supplied port error without waiting for rechecks.
                with mock.patch("timecapsulesmb.services.runtime.CLOSED_SSH_RECHECK_WINDOW_SECONDS", 0.0):
                    port_error = probe_state.probe_result.ssh_port_error or acp_error
                    with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                                    side_effect=lambda _host, port, _timeout: port_error if port == 22 else acp_error):
                        with mock.patch("timecapsulesmb.app.ops.flash.backup_flash") as backup_mock:
                            rc = service.run_api_request(
                                {"operation": "flash", "params": params},
                                collector.sink,
                            )
        backup_mock.assert_not_called()
        return rc, collector

    def test_flash_reports_ssh_failures_with_their_own_codes(self) -> None:
        cases = (
            (failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet.", port_error="Connection refused"),
             None, "ssh_disabled"),
            (failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet.", port_error="timed out"),
             None, "ssh_not_answering"),
            (failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet."), "timed out", "device_unreachable"),
            (failed_probe_state(SshAccessStatus.TRANSPORT_FAILED, KEX_CLOSED_ERROR), None, "ssh_transport_failed"),
            (failed_probe_state(SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR), None, "auth_failed"),
            (failed_probe_state(SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR), None, "ssh_password_not_applied"),
        )
        for probe_state, acp_error, code in cases:
            # The AirPort service rejects the password too, or accepts it: the
            # device has not applied its settings.
            matches = code == "ssh_password_not_applied"
            with self.subTest(code=code, acp_error=acp_error), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(matches)):
                rc, collector = self.run_flash_backup_against_probe(probe_state, acp_error=acp_error)

                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code)
                self.assert_not_unsupported_model_guidance(error)

    def test_flash_password_verdict_reuses_the_read_that_followed_the_saved_device(self) -> None:
        # Following the saved device read the password at this address; the
        # verdict on SSH's refusal asks nothing again.
        probe_state = failed_probe_state(SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(True)) as read:
            rc, collector = self.run_flash_backup_against_probe(probe_state, airport_mac=DEVICE_AIRPORT_MAC)

        self.assertEqual(rc, 1)
        self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "ssh_password_not_applied")
        self.assertEqual(read.call_count, 1)

    def test_flash_still_rejects_an_airport_express_it_logged_in_to(self) -> None:
        rc, collector = self.run_flash_backup_against_probe(airport_express_probed_state())

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "unsupported_device")
        self.assert_neutral_unsupported_device_recovery(error)

    def run_activate_against_install(self, *, config_present: bool, version: DeployedVersionProbeResult):
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=netbsd4_probed_state())
        params = {}
        params["confirmation_id"] = self.confirmation_id_for(
            "activate", params, {"host": "root@10.0.0.2", "netbsd4": True})
        self._installed_config_present.return_value = config_present
        self._installed_version.return_value = version

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.services.activation.probe_managed_runtime_conn") as runtime_probe:
                    with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as remote_actions:
                        rc = service.run_api_request({"operation": "activate", "params": params}, collector.sink)

        runtime_probe.assert_not_called()
        remote_actions.assert_not_called()
        return rc, self.assert_single_terminal_event(collector, "error")

    def test_activate_without_an_install_offers_install_instead_of_running_rc_local(self) -> None:
        rc, error = self.run_activate_against_install(
            config_present=False, version=DeployedVersionProbeResult(None, None, "missing version metadata"),
        )

        self.assertEqual(rc, 1)
        self.assertEqual(error["code"], "runtime_not_installed")
        self.assertIn("not installed", error["message"])
        self.assertEqual(error["debug"]["stage"], "probe_runtime")
        self.assertEqual(error["recovery"]["suggested_operation"], "deploy")
        self.assertFalse(error["recovery"]["retryable"])

    def test_activate_against_an_older_install_offers_install(self) -> None:
        # v3.2.0 keeps Apple's mDNSResponder but has no boot.sh guard on
        # /sbin/diskd, which this version's readiness check requires.
        for tag, code in (("v2.2.7", 20207), ("v3.2.0", 30200)):
            with self.subTest(tag=tag):
                rc, error = self.run_activate_against_install(
                    config_present=True, version=DeployedVersionProbeResult(tag, code, "ok"),
                )

                self.assertEqual(rc, 1)
                self.assertEqual(error["code"], "runtime_outdated")
                self.assertIn(f"Installed {tag}; oldest startable release {OLDEST_ACTIVATABLE_RELEASE_TAG}", error["message"])
                self.assertEqual(error["recovery"]["suggested_operation"], "deploy")

    def test_activate_against_a_newer_install_asks_to_update_the_app(self) -> None:
        rc, error = self.run_activate_against_install(
            config_present=True, version=DeployedVersionProbeResult("v9.0.0", 90000, "ok"),
        )

        self.assertEqual(rc, 1)
        self.assertEqual(error["code"], "client_outdated")
        self.assertIsNone(error["recovery"]["suggested_operation"])

    def test_activate_runtime_failure_reports_remote_error_with_runtime_logs(self) -> None:
        collector = CollectingSink()
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=netbsd4_probed_state())
        params = {}
        params["confirmation_id"] = self.confirmation_id_for(
            "activate", params, {"host": "root@10.0.0.2", "netbsd4": True})
        smbd = readiness_result(True, "managed smbd ready", ("PASS:managed smbd ready",))
        mdns = readiness_result(False, "managed mDNS takeover probe timed out", ("FAIL:managed mDNS takeover probe timed out",))
        verification = ManagedRuntimeProbeResult(
            ready=False,
            detail="runtime verification timed out after 200s; managed smbd ready; managed mDNS takeover probe timed out",
            smbd=smbd,
            mdns=mdns,
            extra_steps=(ProbeStepResult("runtime_timeout", "fail", "runtime verification timed out after 200s"),),
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.services.activation.probe_managed_runtime_conn", return_value=managed_runtime_probe(False)):
                    with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as remote_actions:
                        with mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn", return_value=verification) as verify_probe:
                            with mock.patch(
                                "timecapsulesmb.services.runtime_verification.read_runtime_log_tails_conn",
                                return_value={
                                    "remote_manager_log_tail": "manager: mDNS startup deferred; no usable address has appeared yet",
                                    "remote_discovery_log_tail": "mdns: before interface probe",
                                },
                            ):
                                rc = service.run_api_request({"operation": "activate", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        remote_actions.assert_called_once()
        self.assertEqual(verify_probe.call_args.kwargs["timeout_seconds"], 200)
        self.assertEqual(verify_probe.call_args.kwargs["wait"].seconds, 200)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "remote_error")
        self.assertTrue(error["message"].startswith("NetBSD 4 activation failed.\nruntime verification timed out after 200s"))
        self.assertEqual(error["debug"]["stage"], "verify_runtime_activation")
        self.assertEqual(
            error["debug"]["remote_manager_log_tail"],
            "manager: mDNS startup deferred; no usable address has appeared yet",
        )
        self.assertEqual(error["debug"]["remote_discovery_log_tail"], "mdns: before interface probe")
        # The retired advertiser's auto-IP classification no longer runs.
        self.assertNotIn("runtime_startup_failure", error["debug"])

    def test_uninstall_requires_confirmation_before_remote_removal(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection",
                            return_value=SshConnection("root@10.0.0.2", "pw", "")) as resolve_connection:
                with mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall:
                    rc = service.run_api_request({"operation": "uninstall", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_confirmation(
            collector,
            "uninstall.reboot",
            {"requires_reboot": True, "no_reboot": False, "no_wait": False},
        )
        self.assertEqual(
            error["message"],
            "Remove managed TimeCapsuleSMB files from the device and reboot it?",
        )
        resolve_connection.assert_called_once()
        uninstall.assert_not_called()

    def test_uninstall_without_reboot_requires_question_form_confirmation(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection",
                            return_value=SshConnection("root@10.0.0.2", "pw", "")) as resolve_connection:
                with mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall:
                    rc = service.run_api_request(
                        {"operation": "uninstall", "params": {"no_reboot": True}},
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        error = self.assert_confirmation(
            collector,
            "uninstall.no_reboot",
            {"requires_reboot": False, "no_reboot": True, "no_wait": False},
        )
        self.assertEqual(error["message"], "Remove managed TimeCapsuleSMB files from the device?")
        resolve_connection.assert_called_once()
        uninstall.assert_not_called()

    def test_uninstall_without_a_disk_list_warns_and_removes_what_is_mounted(self) -> None:
        unread = DeviceError("no list", code=ErrorCode.DISKS_UNREADABLE)
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        params: dict[str, object] = {"no_reboot": True}
        params["confirmation_id"] = self.confirmation_id_for(
            "uninstall", params,
            {"host": "root@10.0.0.2", "requires_reboot": False, "no_reboot": True, "no_wait": False})
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection",
                           return_value=SshConnection("root@10.0.0.2", "pw", "")), \
                mock.patch("timecapsulesmb.app.ops.common.require_ready"), \
                mock.patch("timecapsulesmb.app.ops.maintenance.read_disk_failing_evidence_conn", return_value=None), \
                mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", side_effect=unread), \
                mock.patch("timecapsulesmb.device.storage.run_ssh", return_value=subprocess.CompletedProcess(
                    [], 0, "/dev/dk2 on /Volumes/dk2 type hfs (local)\n", "")), \
                mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as remove:
            rc = service.run_api_request({"operation": "uninstall", "params": params}, collector.sink)
        self.assertEqual(rc, 0, collector.events)
        self.assertEqual(remove.call_args.args[1].payload_dirs, ["/Volumes/dk2/.samba4"])
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["summary_key"], "uninstall_disks_unread")
        self.assertIn(payload["summary"], [event["message"] for event in collector.events_of_type("log")])
        self.assertIs(self._telemetry_client.emit.call_args_list[-1].kwargs["uninstall_disks_unread"], True)

    def test_uninstall_whose_disk_refuses_finishes_and_names_the_disk(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        params: dict[str, object] = {"no_reboot": True}
        params["confirmation_id"] = self.confirmation_id_for(
            "uninstall", params,
            {"host": "root@10.0.0.2", "requires_reboot": False, "no_reboot": True, "no_wait": False})
        volumes = [SimpleNamespace(volume_root=f"/Volumes/{device}", name=name) for device, name in (("dk2", "Data"), ("dk3", "Backup"))]

        def run_ssh(_connection, command, **_kwargs):
            refused = command.startswith("rm -rf /Volumes/dk3/")
            return subprocess.CompletedProcess([], 0, f"rm: Invalid argument\n{REMOVAL_REFUSED_LINE}\n" if refused else "", "")

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection",
                           return_value=SshConnection("root@10.0.0.2", "pw", "")), \
                mock.patch("timecapsulesmb.app.ops.common.require_ready"), \
                mock.patch("timecapsulesmb.app.ops.maintenance.read_disk_failing_evidence_conn", return_value=None), \
                mock.patch("timecapsulesmb.services.storage.mount_mast_volumes_with_diagnostics",
                           return_value=MountedVolumes(tuple(volumes))), \
                mock.patch("timecapsulesmb.deploy.executor.run_ssh", side_effect=run_ssh):
            rc = service.run_api_request({"operation": "uninstall", "params": params}, collector.sink)
        self.assertEqual(rc, 0, collector.events)
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual((payload["summary_key"], payload["summary_args"]), ("uninstall_files_left", ["Backup"]))
        self.assertIn(payload["summary"], [event["message"] for event in collector.events_of_type("log")])
        self.assertEqual(
            self._telemetry_client.emit.call_args_list[-1].kwargs["uninstall_refused_dirs"], ["/Volumes/dk3/.samba4"])

    def test_uninstall_waits_for_a_running_disk_check_before_asking_or_removing_anything(self) -> None:
        # A repair's volume is unmounted: with or without the restart, the
        # uninstall would report success and leave its files on the disk.
        repair = "  4211 4200 4200 R 0 - 1:12.04 fsck_hfs\ntcapsule-ps: end\n"
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        for params in ({}, {"no_reboot": True}):
            with self.subTest(params=params):
                collector = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                        mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection), \
                        mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=repair), \
                        mock.patch("timecapsulesmb.device.acpd.pause") as pause, \
                        mock.patch("timecapsulesmb.app.ops.maintenance.read_disk_failing_evidence_conn") as disk, \
                        mock.patch("timecapsulesmb.app.ops.maintenance.prepare_uninstall") as prepare, \
                        mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall:
                    rc = service.run_api_request({"operation": "uninstall", "params": params}, collector.sink)
                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "fsck_already_running")
                self.assertTrue(error["message"].startswith("A disk check (fsck_hfs) is still running on the device."))
                pause.assert_called_once()
                disk.assert_not_called()
                prepare.assert_not_called()
                uninstall.assert_not_called()

    def test_a_disk_check_wait_that_lets_the_command_go_on_reaches_telemetry(self) -> None:
        # Debug fields only go with a failure; the wait is a measurement, so the
        # finished event of a command that went on still carries it.
        quick_check = "  4211 379 39 R 0 - 0:00.40 fsck_hfs\ntcapsule-ps: end\n"
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        collector = CollectingSink()
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection), \
                mock.patch("timecapsulesmb.device.acpd.read_processes",
                           side_effect=[quick_check, "tcapsule-ps: end\n"]), \
                mock.patch("timecapsulesmb.device.acpd.pause"), \
                mock.patch("timecapsulesmb.app.ops.maintenance.read_disk_failing_evidence_conn", return_value=None), \
                mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall:
            rc = service.run_api_request({"operation": "uninstall", "params": {"no_reboot": True}}, collector.sink)
        self.assertEqual(rc, 1)
        self.assert_confirmation(collector, "uninstall.no_reboot")
        uninstall.assert_not_called()
        finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        wait = finished["execution"]["measurements"]["disk_check_wait"]
        self.assertEqual(len(wait), 1)
        self.assertEqual(wait[0]["result"], "ended")
        self.assertEqual(wait[0]["looks"], [["fsck_hfs (pid 4211)"], []])

    def test_flash_waits_for_a_disk_check_only_before_a_restart(self) -> None:
        # Only a restore's reboot could interrupt a repair: a backup and a patch
        # read or write flash, not the disk, and restart nothing.
        bundle = SimpleNamespace(manifest={"backup_dir": "/tmp/flash-backup", "banks": []}, inspection=make_inspection())
        with mock.patch("timecapsulesmb.app.ops.flash.load_request_config", return_value=object()), \
                mock.patch("timecapsulesmb.app.ops.flash._resolve_flash_target", return_value=object()) as resolve, \
                mock.patch("timecapsulesmb.app.ops.flash.backup_flash", return_value=bundle):
            rc = service.run_api_request({"operation": "flash", "params": {"action": "backup"}}, CollectingSink().sink)
        self.assertEqual(rc, 0)
        self.assertIs(resolve.call_args.kwargs["restarts"], False)

        for mode, params, restarts in (
            ("restore", {}, True),
            ("patch", {}, False),
        ):
            with self.subTest(mode=mode, params=params), tempfile.TemporaryDirectory() as tmp:
                plan = write_plan(mode, follow_up=FollowUp.POWER_CYCLE if mode == "patch" else FollowUp.RESTART)
                run = run_flash_write(plan, {"backup_dir": tmp}, params)
                self.assertIs(run.resolve_mock.call_args.kwargs["restarts"], restarts)

    DISK_ERRORS = ("NetBSD IAL (ERROR)  [0 0] device error occured",)

    @staticmethod
    def mast_disks(builtin: str | None, *usb: str):
        """MaSt's inventory for the warning's disk wording; None: MaSt unread."""
        if builtin is None and not usb:
            return None
        disks = [MaStDiskSnapshot(builtin, "", 1907729, True, ())] if builtin else []
        return (*disks, *(MaStDiskSnapshot(device, "", 1907729, False, ()) for device in usb))

    def run_uninstall_with_disk_errors(self, errors, params: dict[str, object], verdicts=(), builtin=None):
        collector = CollectingSink()
        # MaSt's disks, which say whose the errors are.
        inventory = mock.patch(
            "timecapsulesmb.device.disk_errors.read_disk_inventory_conn", return_value=self.mast_disks(builtin),
        )
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        with inventory, mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.device.disk_errors.read_disk_errors_conn", return_value=errors):
                    with mock.patch("timecapsulesmb.device.disk_errors.manager_payload_problems", return_value=verdicts):
                        with mock.patch("timecapsulesmb.app.ops.maintenance.prepare_uninstall") as prepare:
                            with mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall:
                                rc = service.run_api_request({"operation": "uninstall", "params": params},
                                                             collector.sink)
        return collector, rc, prepare, uninstall

    def test_uninstall_without_a_reboot_refuses_a_disk_that_stopped_responding(self) -> None:
        # Before the confirmation: a repair stuck on the disk (which the disk
        # check leaves out) refuses it, and nothing is planned or removed.
        stuck = "  4211 4200 4200 D 127 biowait 1:12.04 fsck_hfs\ntcapsule-ps: end\n"
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=stuck):
            collector, rc, prepare, uninstall = self.run_uninstall_with_disk_errors((), {"no_reboot": True})
        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "disk_check_not_responding")
        prepare.assert_not_called()
        uninstall.assert_not_called()

    def test_uninstall_warns_from_the_managers_verdict_when_the_kernel_kept_no_line(self) -> None:
        # NetBSD 4's kernel log wraps during boot; the manager's title still
        # says the disk could not read its files. A damaged copy, which a
        # reinstall fixes, gets the usual question.
        collector, rc, prepare, _uninstall = self.run_uninstall_with_disk_errors(
            (), {"no_reboot": True}, verdicts=(RSYNC_UNREADABLE,),
        )
        self.assertEqual(rc, 1)
        # Its own confirmation: the app words it from what the manager saw.
        details = self.assert_confirmation(collector, "uninstall.disk_unreadable", {"disk_failing": True})
        self.assertEqual(details["message"], f"{disk_failing_warning(UNREADABLE_EVIDENCE, 'uninstall')} Uninstall anyway?")
        prepare.assert_not_called()
        damaged, _rc, _prepare, _uninstall = self.run_uninstall_with_disk_errors(
            (), {"no_reboot": True}, verdicts=(DISK_PAYLOAD_DAMAGED,),
        )
        self.assert_confirmation(damaged, "uninstall.no_reboot")

    def test_uninstall_on_a_failing_disk_asks_with_its_warning_first(self) -> None:
        # Uninstall cannot fix the disk: the confirmation says so instead of
        # the usual one, and nothing is removed until it is answered.
        collector, rc, prepare, uninstall = self.run_uninstall_with_disk_errors(self.DISK_ERRORS, {"no_reboot": True})

        self.assertEqual(rc, 1)
        details = self.assert_confirmation(collector, "uninstall.disk_failing", {"disk_failing": True})
        self.assertEqual(details["title"], "The Disk May Be Failing")
        self.assertEqual(details["action_title"], "Uninstall Anyway")
        self.assertEqual(details["message"], f"{disk_failing_warning(kernel_evidence(self.DISK_ERRORS), 'uninstall')} Uninstall anyway?")
        self.assertNotIn("Wipe Internal Disk", details["message"])
        prepare.assert_not_called()
        uninstall.assert_not_called()

    def test_errors_on_the_internal_disk_get_the_confirmation_that_suggests_the_wipe(self) -> None:
        # MaSt names sd0 as the built-in disk, and the Marvell controller is
        # the internal disk's: the app shows the translation with the
        # bad-sector sentence, under its own presentation id.
        collector, rc, prepare, _uninstall = self.run_uninstall_with_disk_errors(
            self.DISK_ERRORS, {"no_reboot": True}, builtin="sd0",
        )
        self.assertEqual(rc, 1)
        details = self.assert_confirmation(collector, "uninstall.disk_failing_wipe", {"disk_failing": True})
        evidence = kernel_evidence(self.DISK_ERRORS, disks=self.mast_disks("sd0"))
        self.assertEqual(details["message"], f"{disk_failing_warning(evidence, 'uninstall')} Uninstall anyway?")
        self.assertTrue(details["message"].startswith("The internal disk reported errors"))
        self.assertIn("“Wipe Internal Disk” sometimes gets the disk working again", details["message"])
        prepare.assert_not_called()

    def test_uninstall_anyway_goes_on_and_a_healthy_disk_keeps_the_usual_question(self) -> None:
        first, _rc, _prepare, _uninstall = self.run_uninstall_with_disk_errors(self.DISK_ERRORS, {"no_reboot": True})
        warned_id = first.events_of_type("error")[0]["details"]["confirmation_id"]
        healthy, _rc, _prepare, _uninstall = self.run_uninstall_with_disk_errors((), {"no_reboot": True})
        details = self.assert_confirmation(healthy, "uninstall.no_reboot")
        # A confirmation of the usual question does not confirm the warning.
        self.assertNotEqual(details["confirmation_id"], warned_id)
        self.assertNotIn("disk_failing", details["presentation_values"])

        _collector, _rc, prepare, _uninstall = self.run_uninstall_with_disk_errors(
            self.DISK_ERRORS, {"no_reboot": True, "confirmation_id": warned_id},
        )
        prepare.assert_called_once()

    def test_a_yes_to_one_causes_warning_does_not_confirm_the_others(self) -> None:
        # Kernel errors when asked, unreadable files when confirmed (or the
        # reverse): the user agreed to other words, so it asks again.
        first, _rc, _prepare, _uninstall = self.run_uninstall_with_disk_errors(self.DISK_ERRORS, {"no_reboot": True})
        warned_id = first.events_of_type("error")[0]["details"]["confirmation_id"]
        second, _rc, prepare, _uninstall = self.run_uninstall_with_disk_errors(
            (), {"no_reboot": True, "confirmation_id": warned_id}, verdicts=(RSYNC_UNREADABLE,),
        )
        self.assert_confirmation(second, "uninstall.disk_unreadable", {"disk_failing": True})
        prepare.assert_not_called()

    def test_a_disk_mast_names_only_once_does_not_ask_twice(self) -> None:
        # MaSt unread when asked (the plain words), read when confirmed (the
        # wipe sentence): same cause, so the yes stands.
        first, _rc, _prepare, _uninstall = self.run_uninstall_with_disk_errors(self.DISK_ERRORS, {"no_reboot": True})
        self.assert_confirmation(first, "uninstall.disk_failing", {"disk_failing": True})
        warned_id = first.events_of_type("error")[0]["details"]["confirmation_id"]
        _second, _rc, prepare, _uninstall = self.run_uninstall_with_disk_errors(
            self.DISK_ERRORS, {"no_reboot": True, "confirmation_id": warned_id}, builtin="sd0",
        )
        prepare.assert_called_once()

    def test_a_yes_to_the_warning_stands_when_the_evidence_is_gone_when_confirmed(self) -> None:
        # Warned when asked; the confirmed request finds nothing (a kernel log
        # it could not read, the manager's title quiet). Asking again would
        # show the plain question, whose default is to go on, without the
        # disk: the user already agreed to the stronger warning, of either
        # cause.
        for name, errors, verdicts, presentation_id in (
            ("kernel lines", self.DISK_ERRORS, (), "uninstall.disk_failing"),
            ("unreadable files", (), (RSYNC_UNREADABLE,), "uninstall.disk_unreadable"),
        ):
            with self.subTest(name):
                first, _rc, _prepare, _uninstall = self.run_uninstall_with_disk_errors(
                    errors, {"no_reboot": True}, verdicts=verdicts,
                )
                warned_id = self.assert_confirmation(first, presentation_id)["confirmation_id"]
                for gone in (None, ()):
                    _second, _rc, prepare, _uninstall = self.run_uninstall_with_disk_errors(
                        gone, {"no_reboot": True, "confirmation_id": warned_id},
                    )
                    prepare.assert_called_once()

    def test_a_yes_to_the_plain_question_does_not_confirm_a_warning(self) -> None:
        # The reverse: no evidence when asked, errors when confirmed. The
        # user never saw the warning, so it is asked.
        first, _rc, _prepare, _uninstall = self.run_uninstall_with_disk_errors((), {"no_reboot": True})
        plain_id = self.assert_confirmation(first, "uninstall.no_reboot")["confirmation_id"]
        second, rc, prepare, _uninstall = self.run_uninstall_with_disk_errors(
            self.DISK_ERRORS, {"no_reboot": True, "confirmation_id": plain_id},
        )
        self.assertEqual(rc, 1)
        self.assert_confirmation(second, "uninstall.disk_failing", {"disk_failing": True})
        prepare.assert_not_called()

    def test_a_warning_yes_confirms_only_its_own_operation_and_parameters(self) -> None:
        # Evidence gone on the second request, but the yes was to another
        # uninstall (with a reboot wait left out) or to a disk repair: the
        # plain question is asked.
        first, _rc, _prepare, _uninstall = self.run_uninstall_with_disk_errors(
            self.DISK_ERRORS, {"no_reboot": True, "no_wait": True},
        )
        other_params_id = self.assert_confirmation(first, "uninstall.disk_failing")["confirmation_id"]
        repair = self.run_fsck_with_disk_errors(self.DISK_ERRORS, None, {"no_reboot": True})[0]
        other_operation_id = self.assert_confirmation(repair, "fsck.disk_failing")["confirmation_id"]
        for name, supplied in (("other parameters", other_params_id), ("other operation", other_operation_id)):
            with self.subTest(name):
                second, rc, prepare, _uninstall = self.run_uninstall_with_disk_errors(
                    None, {"no_reboot": True, "confirmation_id": supplied},
                )
                self.assertEqual(rc, 1)
                self.assert_confirmation(second, "uninstall.no_reboot")
                prepare.assert_not_called()

    def run_fsck_with_disk_errors(self, errors, disks, params: dict[str, object]):
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        repair = CollectingSink()
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.device.disk_errors.read_disk_errors_conn", return_value=errors):
                    with mock.patch("timecapsulesmb.device.disk_errors.read_disk_inventory_conn", return_value=disks):
                        with mock.patch("timecapsulesmb.app.ops.maintenance.run_fsck") as run_fsck:
                            rc = service.run_api_request({"operation": "fsck", "params": params}, repair.sink)
        return repair, rc, run_fsck

    def test_disk_repair_keeps_the_yes_when_mast_answers_only_when_confirmed(self) -> None:
        # MaSt unread when asked, so every kernel line counted; read when
        # confirmed, it puts the only line on another disk. The repair goes on.
        disks = (
            MaStDiskSnapshot("sd0", "", 1907729, True, (MaStPartitionSnapshot("dk2", "Data", "hfs"),)),
            MaStDiskSnapshot("sd1", "", 1907729, False, (MaStPartitionSnapshot("dk5", "USB", "hfs"),)),
        )
        params = {"no_reboot": True, "volume": "/dev/dk2"}
        usb_line = ("sd1a: error writing fsbn 8",)
        first, _rc, _run_fsck = self.run_fsck_with_disk_errors(usb_line, None, params)
        warned_id = self.assert_confirmation(first, "fsck.disk_failing")["confirmation_id"]
        with mock.patch("timecapsulesmb.app.ops.maintenance.storage_service.mount_mast_volumes_with_diagnostics",
                        side_effect=RuntimeError("past the confirmation")) as mount:
            second, _rc, _run_fsck = self.run_fsck_with_disk_errors(usb_line, disks, {**params, "confirmation_id": warned_id})
        mount.assert_called_once()
        self.assertNotIn("confirmation_required", [event.get("code") for event in second.events_of_type("error")])

    def test_deploy_and_disk_repair_on_a_failing_disk_ask_with_its_warning(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        target = SimpleNamespace(connection=connection, probe_state=probed_state())
        artifacts = {
            "smbd": SimpleNamespace(absolute_path=REPO_ROOT / "bin/samba4/smbd"),
            "xattr_migrator": SimpleNamespace(absolute_path=REPO_ROOT / "bin/xattr-migrate/xattr-hfs-migrate"),
            "service": SimpleNamespace(absolute_path=REPO_ROOT / "bin/service/service"),
            "rsync": SimpleNamespace(absolute_path=REPO_ROOT / "bin/rsync/rsync"),
        }
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        deploy = CollectingSink()
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_validated_managed_target", return_value=target):
                with mock.patch("timecapsulesmb.app.ops.deploy.resolve_app_paths", return_value=SimpleNamespace(distribution_root=REPO_ROOT)):
                    with mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=[("smbd", True, "ok")]):
                        with mock.patch("timecapsulesmb.services.deploy.resolve_payload_artifacts", return_value=artifacts):
                            with mock.patch("timecapsulesmb.device.disk_errors.read_disk_errors_conn", return_value=self.DISK_ERRORS):
                                with mock.patch("timecapsulesmb.device.disk_errors.read_disk_inventory_conn", return_value=self.mast_disks("sd0")):
                                    with mock.patch("timecapsulesmb.services.deploy.run_remote_actions") as remote_actions:
                                        service.run_api_request({"operation": "deploy", "params": {"dry_run": False}}, deploy.sink)
        details = self.assert_confirmation(deploy, "deploy.disk_failing_wipe", {"disk_failing": True})
        self.assertEqual(details["action_title"], "Install Anyway")
        remote_actions.assert_not_called()

        repair = CollectingSink()
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.device.disk_errors.read_disk_errors_conn", return_value=self.DISK_ERRORS):
                    with mock.patch("timecapsulesmb.device.disk_errors.read_disk_inventory_conn", return_value=None):
                        with mock.patch("timecapsulesmb.app.ops.maintenance.run_fsck") as run_fsck:
                            service.run_api_request({"operation": "fsck", "params": {"no_reboot": True}}, repair.sink)
        # MaSt named no built-in disk: no wipe sentence.
        details = self.assert_confirmation(repair, "fsck.disk_failing", {"disk_failing": True})
        self.assertIn("A disk repair may not fix this, and works the disk hard. Repair anyway?", details["message"])
        run_fsck.assert_not_called()

    def install(self, *disks, confirmation_id: str | None = None, broken=(), errors=(), verdict="blank",
                installed_on: str = "dk2", mounted=None, no_room=(), old_install=None, upload=None):
        """Install from the app on a device listing `disks`, up to the first
        step that changes something. The mount table shows the volumes that
        are not `broken`, or the `mounted` ones; the config names the volume
        `installed_on`, connected or not. The install does not fit on the
        `no_room` ones, and on those of `old_install` only once the software
        in that folder is deleted. Leaves the seconds waited for the disks,
        and the volumes claimed or written to."""
        volumes = disk_lists.read_of(*disks).volumes
        shown = {f"/Volumes/{part}": True for part in (
            mounted if mounted is not None else {v.partition_device for v in volumes} - set(broken))}
        # A volume that refuses the test write is mounted; read-only shows.
        shown.update({f"/Volumes/{part}": error != disk_lists.READ_ONLY
                      for part, error in (broken.items() if isinstance(broken, dict) else ())})
        self.touched: list[str] = []
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        self.installed: list[object] = []

        def copies(*_args, **_kwargs):
            return PayloadCopies(disk_lists.UUIDS[installed_on], writable=dict(shown))

        def room(_connection, root, removed):
            part = root.rsplit("/", 1)[1]
            folder = (old_install or {}).get(part)
            if folder is not None:
                return VolumeSpace(5_000_000, 40_000_000 if f"{root}/{folder}/smbd" in removed else 0)
            return VolumeSpace(0 if part in no_room else 10**12, 0)

        def record(*args, **kwargs):
            prepared = next(value for value in (*args, *kwargs.values()) if isinstance(value, PreparedDeployPlan))
            if upload is not None:
                upload(connection, prepared)
            self.installed.append(prepared.payload_home.volume_root)

        def complete(*_args, **_kwargs):
            return DeployCompletionResult(
                payload_dir="/Volumes/x/.samba4", payload_family="netbsd6_samba4", is_netbsd4=False,
                rebooted=True, reboot_requested=True, waited=True, verified=True)

        params: dict[str, object] = {"dry_run": False}
        if confirmation_id:
            params["confirmation_id"] = confirmation_id
        sink = CollectingSink()
        self._telemetry_client.emit.reset_mock()
        with ExitStack() as stack:
            for target, kwargs in {
                "app.ops.common.load_env_config": {"return_value": AppConfig.from_values(
                    {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})},
                "app.ops.common.resolve_validated_managed_target": {
                    "return_value": SimpleNamespace(connection=connection, probe_state=probed_state())},
                "app.ops.deploy.resolve_app_paths": {"return_value": SimpleNamespace(distribution_root=REPO_ROOT)},
                "services.deploy.validate_artifacts": {"return_value": [("smbd", True, "ok")]},
                # The real wait, which setUp fakes for the other tests.
                "services.storage.wait_for_mast_volumes_conn": {"new": wait_for_mast_volumes_conn},
                "device.storage.read_mast_volumes_with_output_conn": {"return_value": disk_lists.read_of(*disks)},
                "services.storage.require_no_in_memory_volumes": {},
                "services.deploy.select_payload_home_with_diagnostics_conn": {
                    "side_effect": disk_lists.first_that_works(broken, self.touched)},
                "services.deploy.read_gpt_verdict_conn": {"return_value": GptVerdict(verdict)},
                "device.disk_state.read_gpt_verdict_conn": {"return_value": GptVerdict(verdict)},
                "services.deploy.read_disk_evidence_conn": {"return_value": {}},
                "device.acpd.read_processes": {"return_value": disk_lists.IDLE_PS},
                "services.deploy.read_volume_space_conn": {"side_effect": room},
                "services.deploy.read_payload_copies_conn": {"side_effect": copies},
                "device.probe.read_active_smb_conf_conn": {"return_value": ""},
                "device.disk_errors.read_disk_errors_conn": {"return_value": errors},
                "device.disk_errors.read_disk_inventory_conn": {
                    "return_value": disk_lists.read_of(*disks).disks},
                "app.ops.deploy.upload_and_verify_deployment_payload": {"side_effect": record},
                "app.ops.deploy.complete_deployment_after_upload": {"side_effect": complete},
            }.items():
                stack.enter_context(mock.patch(f"timecapsulesmb.{target}", **kwargs))
            sleep = stack.enter_context(mock.patch("timecapsulesmb.device.storage.time.sleep"))
            service.run_api_request({"operation": "deploy", "params": params}, sink.sink)
        self.waited = sum(call.args[0] for call in sleep.call_args_list)
        self.finished = self._telemetry_client.emit.call_args_list[-1].kwargs
        return sink

    def asked(self, sink: CollectingSink) -> dict[str, object]:
        self.assertEqual(self.installed, [])
        error = self.assert_single_terminal_event(sink, "error")
        self.assertEqual(error["code"], "confirmation_required", error)
        return error["details"]

    INTERNAL_DISK_ERROR = ("wd0a: error reading fsbn 8",)
    USB_DISK_ERROR = ("sd1a: error reading fsbn 8",)

    def test_install_asks_before_it_uses_a_usb_disk_in_place_of_the_internal_one(self) -> None:
        cases = (
            ("restart", (disk_lists.USB,), {}, "not_listed"),
            ("restart", (disk_lists.INTERNAL, disk_lists.USB), {"broken": {"dk2"}}, "not_mounted"),
            ("repair", (disk_lists.INTERNAL, disk_lists.USB), {"broken": {"dk2": disk_lists.READ_ONLY}}, "read_only"),
            ("format", (disk_lists.INTERNAL_BLANK, disk_lists.USB), {}, "blank"),
            ("replace", (disk_lists.INTERNAL_FAILED, disk_lists.USB), {}, "seagate_failed"),
        )
        for outcome, disks, device, reason in cases:
            with self.subTest(reason):
                details = self.asked(self.install(*disks, **device))
                self.assertEqual((details["presentation_id"], details["title"], details["action_title"]),
                                 ("deploy.usb_disk", "Install on a USB Disk?", "Install on USB Disk"))
                values = details["presentation_values"]
                self.assertEqual((values["internal_disk_outcome"], values["usb_disk"], values["usb_disk_errors"]),
                                 (outcome, "Backups", False))
                self.assertEqual((self.finished["usb_question"], self.finished["payload_disk"],
                                  self.finished["internal_disk_state"]), ("asked", "usb", reason))
                # Yes installs there, and the log names the disk.
                sink = self.install(*disks, confirmation_id=details["confirmation_id"], **device)
                self.assertEqual(self.installed, ["/Volumes/dk5"])
                self.assertEqual(self.finished["usb_question"], "accepted")
                self.assertEqual(self.said_of_the_disk(sink), [("deploy.usb_disk_instead", ["Backups"])])

    def said_of_the_disk(self, sink: CollectingSink) -> list[tuple[str, list[str]]]:
        """The log lines about the disk picked. The app keeps an install's
        result and shows it later, when another disk may be in use, so the
        result does not name one."""
        self.assertEqual(self.assert_single_terminal_event(sink, "result")["payload"]["summary_key"], "deploy_completed")
        return [(event["message_key"], event["message_args"]) for event in sink.events_of_type("log")
                if str(event.get("message_key", "")).startswith("deploy.")]

    def test_the_app_builds_the_same_usb_question_from_its_own_strings(self) -> None:
        strings = (REPO_ROOT / "macos/TimeCapsuleSMB/Sources/TimeCapsuleSMBApp/Resources/en.lproj/Localizable.strings").read_text()
        def text(key: str) -> str:
            return re.search(rf'^"{re.escape(key)}" = "(.*)";$', strings, re.M).group(1)
        cases = (((disk_lists.USB,), (), ()), ((disk_lists.INTERNAL_BLANK, disk_lists.USB), (), ()),
                 ((disk_lists.INTERNAL, disk_lists.USB), (), {"dk2": disk_lists.READ_ONLY}),
                 ((disk_lists.INTERNAL, disk_lists.USB), (), {"dk2": disk_lists.NO_SPACE}),
                 ((disk_lists.INTERNAL_BLANK, disk_lists.USB), self.INTERNAL_DISK_ERROR, ()),
                 ((disk_lists.INTERNAL_FAILED, disk_lists.USB), self.USB_DISK_ERROR, ()))
        for disks, errors, broken in cases:
            details = self.asked(self.install(*disks, errors=errors, broken=broken))
            if disk_lists.NO_SPACE in dict(broken).values():
                # The mount table does not show a full disk: the test write
                # after the first yes finds it, and Install asks again.
                self.assertEqual(details["presentation_id"], "deploy.reboot")
                details = self.asked(self.install(
                    *disks, errors=errors, broken=broken, confirmation_id=details["confirmation_id"]))
            values = details["presentation_values"]
            with self.subTest(values["internal_disk_outcome"]):
                paragraphs = [text(f"internal_disk_out.{values['internal_disk_outcome']}"),
                              text("confirm.deploy.usb_disk.message").replace("%@", values["usb_disk"])]
                if values["usb_disk_errors"]:
                    paragraphs.append(text("confirm.deploy.usb_disk.disk_errors"))
                self.assertEqual(details["message"], "\n\n".join(paragraphs))
                self.assertEqual((details["title"], details["action_title"]),
                                 (text("confirm.deploy.usb_disk.title"), text("confirm.deploy.usb_disk.action")))

    def test_install_goes_on_without_the_usb_question_where_nothing_new_is_decided(self) -> None:
        cases = (
            ("internal disk", (disk_lists.INTERNAL, disk_lists.USB), {}, "/Volumes/dk2", None),
            ("already on that USB disk", (disk_lists.USB,), {"installed_on": "dk5"}, "/Volumes/dk5",
             "deploy.usb_disk_instead"),
            ("back to the internal disk", (disk_lists.INTERNAL, disk_lists.USB), {"installed_on": "dk5"}, "/Volumes/dk2",
             "deploy.back_to_internal"),
            ("its USB disk was asleep", (disk_lists.USB2, disk_lists.USB), {"installed_on": "dk5", "mounted": {"dk6"}},
             "/Volumes/dk5", "deploy.usb_disk_instead"),
        )
        for name, disks, device, root, summary in cases:
            with self.subTest(name):
                details = self.asked(self.install(*disks, **device))
                self.assertEqual(details["presentation_id"], "deploy.reboot")
                self.assertEqual(self.finished["usb_question"], "not_needed")
                sink = self.install(*disks, confirmation_id=details["confirmation_id"], **device)
                self.assertEqual(self.installed, [root])
                self.assertEqual([key for key, _args in self.said_of_the_disk(sink)], [summary] if summary else [])

    def test_the_log_says_that_the_internal_disk_is_used_after_a_yes_to_the_usb_disk(self) -> None:
        confirmation_id = self.asked(self.install(disk_lists.USB))["confirmation_id"]
        sink = self.install(disk_lists.INTERNAL, disk_lists.USB, confirmation_id=confirmation_id)
        self.assertEqual(self.installed, ["/Volumes/dk2"])
        self.assertEqual(self.said_of_the_disk(sink), [("deploy.internal_disk_back", [])])

    def test_a_yes_to_one_warning_about_the_internal_disk_does_not_cover_another(self) -> None:
        smart, plain = (disk_lists.INTERNAL_SMART,), (disk_lists.INTERNAL,)
        warned = self.asked(self.install(*smart))
        self.assertEqual(warned["presentation_id"], "deploy.disk_failing_smart")
        # The kernel has logged errors since the yes.
        again = self.asked(self.install(*smart, errors=self.INTERNAL_DISK_ERROR, confirmation_id=warned["confirmation_id"]))
        self.assertNotEqual(again["confirmation_id"], warned["confirmation_id"])
        self.install(*smart, errors=self.INTERNAL_DISK_ERROR, confirmation_id=again["confirmation_id"])
        self.assertEqual(self.installed, ["/Volumes/dk2"])
        # Nor does a yes to the plain question cover either.
        unwarned = self.asked(self.install(*plain))["confirmation_id"]
        self.asked(self.install(*smart, confirmation_id=unwarned))
        self.asked(self.install(*plain, errors=self.INTERNAL_DISK_ERROR, confirmation_id=unwarned))

    def test_a_full_usb_disk_is_never_answered_with_a_wipe_of_the_internal_one(self) -> None:
        cases = (
            # name, disks, volumes without room, what the first run asks
            ("the only disk of the install", (disk_lists.INTERNAL_BLANK, disk_lists.USB), {"dk5"}, "deploy.usb_disk"),
            ("the internal disk", (disk_lists.INTERNAL,), {"dk2"}, "deploy.reboot"),
        )
        for name, disks, no_room, asked in cases:
            with self.subTest(name):
                details = self.asked(self.install(*disks, no_room=no_room))
                self.assertEqual(details["presentation_id"], asked)
                error = self.refused_for_room(*disks, no_room=no_room, confirmation_id=details["confirmation_id"])
                self.assertEqual("wipe_disk" in error["recovery"]["action_ids"], disks == (disk_lists.INTERNAL,))

    def test_the_room_an_old_install_makes_counts_before_a_usb_disk_is_offered(self) -> None:
        both = (disk_lists.INTERNAL, disk_lists.USB)
        for folder in (".samba4", "samba4", "tc-netbsd4", "tc-netbsd7"):
            with self.subTest(folder):
                details = self.asked(self.install(*both, old_install={"dk2": folder}))
                self.assertEqual(details["presentation_id"], "deploy.reboot")
                self.install(*both, old_install={"dk2": folder}, confirmation_id=details["confirmation_id"])
                self.assertEqual(self.installed, ["/Volumes/dk2"])
        # Someone's own folder is not the install's to delete.
        details = self.asked(self.install(*both, old_install={"dk2": "Photos"}))
        self.assertEqual(details["presentation_id"], "deploy.usb_disk")

    def test_the_line_about_a_full_disk_is_logged_once_for_an_install(self) -> None:
        def lines(sink):
            return [event["message"] for event in sink.events_of_type("log") if event.get("message_key") == "deploy.disk_space"]
        both, full = (disk_lists.INTERNAL, disk_lists.USB), {"no_room": {"dk2"}}
        asked = self.install(*both, **full)
        # Before the question, which it explains; not again after the yes.
        self.assertEqual(len(lines(asked)), 1, asked.events)
        self.assertIn("Data", lines(asked)[0])
        confirmation_id = self.asked(asked)["confirmation_id"]
        self.assertEqual(lines(self.install(*both, confirmation_id=confirmation_id, **full)), [])
        self.assertEqual(self.installed, ["/Volumes/dk5"])
        # The same for an install that is on USB already, whose question does
        # not name the disk.
        stays = self.install(*both, installed_on="dk5", **full)
        self.assertEqual(len(lines(stays)), 1, stays.events)
        confirmation_id = self.asked(stays)["confirmation_id"]
        self.assertEqual(lines(self.install(*both, installed_on="dk5", confirmation_id=confirmation_id, **full)), [])
        self.assertEqual(self.installed, ["/Volumes/dk5"])
        # An error needs the numbers too.
        refused = self.install(*both, broken={"dk5"}, **full)
        self.assertEqual(len(lines(refused)), 1, refused.events)
        self.assertEqual(self.assert_single_terminal_event(refused, "error")["code"], "deploy_disk_full")

    def test_a_full_disk_that_logged_errors_is_told_both(self) -> None:
        # Deleting files is the way out of a full disk, and the wrong start on
        # one that is failing.
        for name, errors, told in (("its own errors", self.INTERNAL_DISK_ERROR, 1), ("the USB disk's", self.USB_DISK_ERROR, 0),
                                   ("none", (), 0)):
            with self.subTest(name):
                sink = self.install(disk_lists.INTERNAL, disk_lists.USB, no_room={"dk2"}, broken={"dk5"}, errors=errors)
                self.assertEqual(self.assert_single_terminal_event(sink, "error")["code"], "deploy_disk_full")
                lines = [event["message"] for event in sink.events_of_type("log") if event.get("message_key") == "deploy.disk_errors"]
                self.assertEqual(len(lines), told, lines)
                if told:
                    self.assertIn("Copy off the files you need", lines[0])

    def test_the_failing_disk_samba_goes_on_is_told_beside_another_ones_errors(self) -> None:
        smart, usb = disk_lists.INTERNAL_SMART, disk_lists.USB
        # A USB disk's errors say nothing of the internal disk, where it goes.
        warned = self.asked(self.install(smart, usb, errors=self.USB_DISK_ERROR))
        self.assertEqual(warned["presentation_id"], "deploy.disk_failing_smart")
        # The internal disk's own come first: they are why it asks.
        for disks, errors in (((smart, usb), self.INTERNAL_DISK_ERROR), ((disk_lists.INTERNAL, usb), self.INTERNAL_DISK_ERROR)):
            with self.subTest(disks=len(disks)):
                self.assertEqual(self.asked(self.install(*disks, errors=errors))["presentation_id"], "deploy.disk_failing_wipe")

    def refused_for_room(self, *disks, **device):
        """The error of an install that finds no room with the real check."""
        uploads = mock.patch("timecapsulesmb.services.deploy.inventory_metadata", return_value=deploy_service.MigrationInventory(
            disk_lists.read_of(*disks).volumes, [], [], [], ""))
        real = deploy_service._check_payload_disk_capacity

        def upload(connection, prepared, *_args, **_kwargs):
            real(connection, prepared.plan, {}, deploy_service.inventory_metadata(connection), OperationCallbacks(),
                 deploy_service.read_volume_space_conn)

        with uploads:
            sink = self.install(*disks, upload=upload, **device)
        return self.assert_single_terminal_event(sink, "error")

    def test_what_a_yes_covers_when_the_disks_changed_before_the_install(self) -> None:
        usb_only = (disk_lists.USB,)
        both = (disk_lists.INTERNAL, disk_lists.USB)
        two_usb = (disk_lists.USB2, disk_lists.USB)
        plain, question = "deploy.reboot", "deploy.usb_disk"
        cases = (
            # name, asked about, then found, where it installs or what it asks
            ("the internal disk is back", (usb_only, {}), (both, {}), "/Volumes/dk2"),
            ("the internal disk is listed but blank now", (usb_only, {}), ((disk_lists.INTERNAL_BLANK, disk_lists.USB), {}),
             "/Volumes/dk5"),
            ("another USB disk is there instead", (usb_only, {}), ((disk_lists.USB2,), {}), question),
            ("another USB disk holds the install", (usb_only, {}), ((disk_lists.USB2,), {"installed_on": "dk6"}), plain),
            ("a yes to the plain question, now on that USB disk", (both, {"installed_on": "dk5"}),
             (usb_only, {"installed_on": "dk5"}), "/Volumes/dk5"),
            ("on that USB disk, then a new install erased it", (usb_only, {"installed_on": "dk5"}), (usb_only, {}), question),
            ("on that USB disk, the internal disk is back", (usb_only, {"installed_on": "dk5"}), (both, {}), "/Volumes/dk2"),
            ("the internal disk does not take files after all", (both, {}), (both, {"broken": {"dk2"}}), question),
            ("the internal disk is back, the USB disk gone", (usb_only, {}), ((disk_lists.INTERNAL,), {}), plain),
            ("the internal disk is back, with errors", (usb_only, {}), (both, {"errors": self.INTERNAL_DISK_ERROR}),
             "deploy.disk_failing_wipe"),
            ("the internal disk is back, failing by SMART", (usb_only, {}), ((disk_lists.INTERNAL_SMART, disk_lists.USB), {}),
             "deploy.disk_failing_smart"),
            ("a yes to the plain question, the internal disk gone", (both, {}), (usb_only, {}), question),
            ("a yes to the failing disk, then gone", (both, {"errors": self.INTERNAL_DISK_ERROR}), (usb_only, {}), question),
            ("the USB disk has errors now", (usb_only, {}), (usb_only, {"errors": self.USB_DISK_ERROR}), question),
            # The yes names a disk, so an earlier install on another one that
            # is back does not take its place.
            ("another USB disk beside the one agreed to", (usb_only, {}), (two_usb, {}), "/Volumes/dk5"),
            ("the earlier install's USB disk is back", (usb_only, {}), (two_usb, {"installed_on": "dk6"}), "/Volumes/dk5"),
            ("the earlier install's disk is back, the internal one too", (usb_only, {}),
             ((disk_lists.INTERNAL, *two_usb), {"installed_on": "dk6"}), "/Volumes/dk2"),
            ("the disk agreed to does not mount, another does", (usb_only, {}), (two_usb, {"broken": {"dk5"}}), question),
            ("the disk agreed to does not mount, the install's does", (usb_only, {}),
             (two_usb, {"broken": {"dk5"}, "installed_on": "dk6"}), plain),
            ("the USB disk's errors were asked about, and are gone", (usb_only, {"errors": self.USB_DISK_ERROR}),
             (usb_only, {}), "/Volumes/dk5"),
            ("the internal disk filled up", (both, {}), (both, {"no_room": {"dk2"}}), question),
            ("a yes to the USB disk, and the internal disk is still full", (both, {"no_room": {"dk2"}}),
             (both, {"no_room": {"dk2"}}), "/Volumes/dk5"),
            ("room again on the internal disk", (both, {"no_room": {"dk2"}}), (both, {}), "/Volumes/dk2"),
            # Samba stays where it is, but the failing disk needs a word.
            ("on that USB disk, the internal disk is back and failing", (usb_only, {"installed_on": "dk5"}),
             ((disk_lists.INTERNAL_SMART, disk_lists.USB), {"installed_on": "dk5"}), "deploy.disk_failing_smart"),
            ("told that the internal disk is failing, staying on USB",
             (both, {"installed_on": "dk5", "errors": self.INTERNAL_DISK_ERROR}),
             (both, {"installed_on": "dk5", "errors": self.INTERNAL_DISK_ERROR}), "/Volumes/dk5"),
            # The errors are gone from the log after a restart, and the disk is
            # no better: no move onto it on the strength of that yes.
            ("told that the internal disk is failing, then the log is empty",
             (both, {"installed_on": "dk5", "errors": self.INTERNAL_DISK_ERROR}), (both, {"installed_on": "dk5"}), plain),
            ("told that by SMART, and it says so no more",
             ((disk_lists.INTERNAL_SMART, disk_lists.USB), {"installed_on": "dk5"}), (both, {"installed_on": "dk5"}), plain),
            ("told of the internal disk's errors, then they are gone",
             (both, {"errors": self.INTERNAL_DISK_ERROR}), (both, {}), "/Volumes/dk2"),
            # A yes covers one USB disk, in place of the internal one or beside
            # one that is failing.
            ("staying on USB beside a failing disk, another USB disk holds the install by then",
             (both, {"installed_on": "dk5", "errors": self.INTERNAL_DISK_ERROR}),
             ((disk_lists.INTERNAL, disk_lists.USB2), {"installed_on": "dk6", "errors": self.INTERNAL_DISK_ERROR}),
             "deploy.disk_failing_wipe"),
            ("the install's own USB disk is asleep", (two_usb, {"installed_on": "dk5", "mounted": {"dk6"}}),
             (two_usb, {"installed_on": "dk5", "mounted": {"dk6"}}), "/Volumes/dk5"),
        )
        for name, (disks, device), (later, later_device), expected in cases:
            with self.subTest(name):
                confirmation_id = self.asked(self.install(*disks, **device))["confirmation_id"]
                sink = self.install(*later, confirmation_id=confirmation_id, **later_device)
                if expected.startswith("/"):
                    self.assertEqual(self.installed, [expected], sink.events[-1])
                else:
                    self.assertEqual(self.asked(sink)["presentation_id"], expected)

    def test_install_waits_for_the_internal_disk_once(self) -> None:
        USB, USB2, BLANK = disk_lists.USB, disk_lists.USB2, disk_lists.INTERNAL_BLANK
        here = {"installed_on": "dk5"}
        cases = (
            # name, asked about, then found, seconds waited before the question and after the yes
            ("not listed", ((USB,), {}), ((USB,), {}), 27, 0),
            ("blank", ((BLANK, USB), {}), ((BLANK, USB), {}), 57, 0),
            ("already on that USB disk", ((USB,), here), ((USB,), here), 27, 0),
            ("the USB disk's errors asked about", ((USB,), {"errors": self.USB_DISK_ERROR}), ((USB,), {}), 27, 0),
            ("the internal disk is back", ((USB,), {}), ((disk_lists.INTERNAL, USB), {}), 27, 0),
            ("another USB disk beside the one asked about", ((USB,), {}), ((USB2, USB), {}), 27, 0),
            # The yes names no USB disk that is there, so nobody waited for this.
            ("only another USB disk", ((USB,), {}), ((USB2,), {}), 27, 27),
            ("a yes to the plain question", ((disk_lists.INTERNAL, USB), {}), ((USB,), {}), 0, 27),
            ("no yes at all", ((disk_lists.INTERNAL,), {}), ((disk_lists.INTERNAL,), {}), 0, 0),
        )
        for name, (disks, device), (later, later_device), before, after in cases:
            with self.subTest(name):
                confirmation_id = self.asked(self.install(*disks, **device))["confirmation_id"]
                self.assertEqual(self.waited, before)
                self.install(*later, confirmation_id=confirmation_id, **later_device)
                self.assertEqual(self.waited, after)

    def test_install_touches_no_volume_before_the_yes_unless_the_question_depends_on_it(self) -> None:
        INTERNAL, USB = disk_lists.INTERNAL, disk_lists.USB
        plain, question = "deploy.reboot", "deploy.usb_disk"
        cases = (
            # name, disks, device, asked, volumes tried before the yes and after it
            ("the internal disk works", (INTERNAL, USB), {}, plain, [], ["dk2"]),
            ("no USB disk to turn to", (INTERNAL,), {"mounted": ()}, plain, [], ["dk2"]),
            ("only the USB disk", (USB,), {}, question, [], ["dk5"]),
            # Whether to ask about a disk depends on whether it mounts.
            ("a USB disk nobody mounted", (USB,), {"mounted": ()}, question, ["dk5"], ["dk5"]),
            ("a sleeping USB disk with the install", (USB,), {"mounted": (), "installed_on": "dk5"}, plain, ["dk5"], ["dk5"]),
            ("the internal disk only slept", (INTERNAL, USB), {"mounted": {"dk5"}}, plain, ["dk2"], ["dk2"]),
            ("the internal disk does not mount", (INTERNAL, USB), {"broken": {"dk2"}}, question,
             ["dk2"], ["dk2", "dk5"]),
            ("neither is mounted", (INTERNAL, USB), {"broken": {"dk2"}, "mounted": ()}, question,
             ["dk2", "dk5"], ["dk2", "dk5"]),
        )
        for name, disks, device, asked, before, after in cases:
            with self.subTest(name):
                details = self.asked(self.install(*disks, **device))
                self.assertEqual((details["presentation_id"], self.touched), (asked, before))
                self.install(*disks, confirmation_id=details["confirmation_id"], **device)
                self.assertEqual(self.touched, after)
                self.assertEqual(len(self.installed), 1)

    def test_an_internal_disk_nobody_tested_is_not_reported_as_usable(self) -> None:
        details = self.asked(self.install(disk_lists.INTERNAL, mounted=()))
        self.assertNotIn("internal_disk_state", self.finished)
        self.install(disk_lists.INTERNAL, mounted=(), confirmation_id=details["confirmation_id"])
        self.assertEqual(self.finished["internal_disk_state"], "usable")

    def test_the_log_names_the_disk_once_and_only_after_the_yes(self) -> None:
        cases = (
            ((disk_lists.USB,), {}, "so the install uses the USB disk “Backups”"),
            ((disk_lists.USB,), {"installed_on": "dk5"}, "so the install uses the USB disk “Backups”"),
            ((disk_lists.INTERNAL, disk_lists.USB), {"installed_on": "dk5"}, "Samba moves from the USB disk back"),
        )
        for disks, device, line in cases:
            with self.subTest(line=line, device=device):
                def logged(sink):
                    return sum(line in str(event.get("message", "")) for event in sink.events_of_type("log"))
                sink = self.install(*disks, **device)
                self.assertEqual(logged(sink), 0)
                confirmation_id = self.asked(sink)["confirmation_id"]
                self.assertEqual(logged(self.install(*disks, confirmation_id=confirmation_id, **device)), 1)

    def test_the_usb_question_says_which_of_the_two_disks_logged_errors(self) -> None:
        for disks, (errors, internal, mentioned) in itertools.product(
                ((disk_lists.INTERNAL_BLANK, disk_lists.USB), (disk_lists.USB,)),
                (((), False, False), (self.INTERNAL_DISK_ERROR, True, False), (self.USB_DISK_ERROR, False, True),
                 (self.INTERNAL_DISK_ERROR + self.USB_DISK_ERROR, True, True))):
            with self.subTest(errors=errors, disks=len(disks)):
                details = self.asked(self.install(*disks, errors=errors))
                self.assertEqual(details["presentation_id"], "deploy.usb_disk")
                self.assertEqual(details["presentation_values"]["usb_disk_errors"], mentioned)
                self.assertEqual("That USB disk may be failing" in details["message"], mentioned)
                self.assertEqual(details["presentation_values"]["internal_disk_outcome"] == "failing", internal)
                self.assertEqual("The internal disk reported errors" in details["message"], internal)
                # That question answers both.
                self.install(*disks, errors=errors, confirmation_id=details["confirmation_id"])
                self.assertEqual(self.installed, ["/Volumes/dk5"])

    def test_the_usb_question_does_not_blame_the_usb_disk_for_files_it_does_not_hold(self) -> None:
        # The manager could not read the running install's files, which are on
        # the disk that is out.
        with mock.patch("timecapsulesmb.device.disk_errors.manager_payload_problems", return_value=(DISK_PAYLOAD_UNREADABLE,)), \
                mock.patch("timecapsulesmb.device.disk_errors.payload_on_disk", return_value=True):
            details = self.asked(self.install(disk_lists.USB))
        self.assertEqual(details["presentation_id"], "deploy.usb_disk")
        self.assertFalse(details["presentation_values"]["usb_disk_errors"])

    def test_a_smart_verdict_on_the_internal_disk_asks_with_its_own_words(self) -> None:
        details = self.asked(self.install(disk_lists.INTERNAL_SMART))
        self.assertEqual((details["presentation_id"], details["title"]),
                         ("deploy.disk_failing_smart", "The Disk Reports That It Is Failing"))
        self.assertIn("(SMART) says it is failing", details["message"])
        self.assertNotIn("errors", details["message"])
        self.assertEqual(self.finished["disk_failing_cause"], "disk_failing_smart")
        self.install(disk_lists.INTERNAL_SMART, confirmation_id=details["confirmation_id"])
        self.assertEqual(self.installed, ["/Volumes/dk2"])
        # The kernel's own errors say more, so they are the one warning.
        details = self.asked(self.install(disk_lists.INTERNAL_SMART, errors=self.INTERNAL_DISK_ERROR))
        self.assertEqual(details["presentation_id"], "deploy.disk_failing_wipe")

    def test_a_choice_that_fails_on_a_failing_disk_reports_the_disk(self) -> None:
        cases = (
            # name, disks, device, the question before the disk is tried, the error
            ("does not mount, errors logged", (disk_lists.INTERNAL,), {"broken": {"dk2"}, "errors": self.INTERNAL_DISK_ERROR},
             "deploy.disk_failing_wipe", "disk_failing"),
            ("does not mount, no errors", (disk_lists.INTERNAL,), {"broken": {"dk2"}}, "deploy.reboot",
             "deploy_disk_not_mounted"),
            ("missing, the USB disk's errors", (disk_lists.USB_BLANK,), {"errors": self.USB_DISK_ERROR}, None,
             "deploy_internal_disk_not_detected"),
        )
        for name, disks, device, asked, code in cases:
            with self.subTest(name):
                sink = self.install(*disks, **device)
                if asked is not None:
                    details = self.asked(sink)
                    self.assertEqual(details["presentation_id"], asked)
                    sink = self.install(*disks, confirmation_id=details["confirmation_id"], **device)
                self.assertEqual(self.assert_single_terminal_event(sink, "error")["code"], code)
                self.assertEqual(self.installed, [])

    def test_disk_repair_warns_only_about_the_disk_it_repairs(self) -> None:
        # The internal volume dk2 is repaired; the errors are the USB disk's
        # (or the internal disk's). Only the repaired disk's own errors warn.
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        disks = (
            MaStDiskSnapshot("sd0", "", 1907729, True, (MaStPartitionSnapshot("dk2", "Data", "hfs"),)),
            MaStDiskSnapshot("sd1", "", 1907729, False, (MaStPartitionSnapshot("dk5", "USB", "hfs"),)),
        )
        for errors, presentation_id in ((("sd1a: error writing fsbn 8",), "fsck.no_reboot"),
                                        (("sd0c: error reading fsbn 64",), "fsck.disk_failing_wipe")):
            with self.subTest(presentation_id):
                repair = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
                    with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                        with mock.patch("timecapsulesmb.device.disk_errors.read_disk_errors_conn", return_value=errors):
                            with mock.patch("timecapsulesmb.device.disk_errors.read_disk_inventory_conn", return_value=disks):
                                with mock.patch("timecapsulesmb.app.ops.maintenance.run_fsck") as run_fsck:
                                    service.run_api_request(
                                        {"operation": "fsck", "params": {"no_reboot": True, "volume": "/dev/dk2"}},
                                        repair.sink,
                                    )
                self.assert_confirmation(repair, presentation_id)
                run_fsck.assert_not_called()

    # Each failing-disk confirmation the helper can send: operation, the
    # evidence and the presentation id the app shows its own translation for.
    def failing_disk_confirmations(self):
        internal = kernel_evidence(self.DISK_ERRORS, disks=self.mast_disks("sd0"))
        usb = kernel_evidence(("sd1a: error writing fsbn 8",), disks=self.mast_disks("sd0", "sd1"))
        unknown = kernel_evidence(self.DISK_ERRORS)
        for operation in ("deploy", "uninstall", "fsck"):
            yield operation, unknown, f"{operation}.disk_failing"
            yield operation, internal, f"{operation}.disk_failing_wipe"
            yield operation, usb, f"{operation}.disk_failing_usb"
            yield operation, UNREADABLE_EVIDENCE, f"{operation}.disk_unreadable"
        # A wipe's warning always has its bad-sector sentence, under one id.
        yield "deploy", SMART_EVIDENCE, "deploy.disk_failing_smart"
        yield "wipe-disk", internal, "wipe-disk.disk_failing"
        yield "wipe-disk", UNREADABLE_EVIDENCE, "wipe-disk.disk_unreadable"

    def test_the_list_of_failing_disk_confirmations_is_complete(self) -> None:
        # The catalogs' coverage test and this file's tests go by the
        # helper's list: it must hold every id the helper sends.
        self.assertEqual(sorted(presentation_id for *_rest, presentation_id in self.failing_disk_confirmations()),
                         sorted(DISK_FAILING_PRESENTATION_IDS))

    def test_each_cause_of_a_failing_disk_has_its_own_confirmation(self) -> None:
        # The app shows its own words for each presentation id, so kernel
        # errors, unreadable files and a warning that suggests the wipe must
        # not share one.
        kinds = {"deploy": "install", "uninstall": "uninstall", "fsck": "repair", "wipe-disk": "wipe"}
        for operation, evidence, presentation_id in self.failing_disk_confirmations():
            with self.subTest(presentation_id):
                fields = disk_failing_confirmation_fields(operation, evidence)
                self.assertEqual(fields["presentation_id"], presentation_id)
                self.assertEqual(fields["title"], "The Disk Reports That It Is Failing" if evidence is SMART_EVIDENCE
                                 else "The Disk May Be Failing")
                self.assertTrue(fields["message"].startswith(disk_failing_warning(evidence, kinds[operation])))

    def test_the_apps_english_for_each_failing_disk_confirmation_is_the_helpers_text(self) -> None:
        # The app shows en.lproj's text for the presentation id; the helper's
        # message adds only the kernel's line in brackets. If they drift, the
        # app and the CLI tell the user different things.
        strings = (REPO_ROOT / "macos/TimeCapsuleSMB/Sources/TimeCapsuleSMBApp/Resources/en.lproj/Localizable.strings").read_text()
        def localized(key: str) -> str:
            match = re.search(rf'^"{re.escape(key)}" = "((?:[^"\\]|\\.)*)";$', strings, re.M)
            self.assertIsNotNone(match, key)
            return match.group(1).replace('\\"', '"')
        for operation, evidence, presentation_id in self.failing_disk_confirmations():
            with self.subTest(presentation_id):
                fields = disk_failing_confirmation_fields(operation, evidence)
                helper = fields["message"].replace(evidence.text, re.sub(r" \(.*\)$", "", evidence.text), 1)
                self.assertEqual(localized(f"confirm.{presentation_id}.message"), helper)
                self.assertEqual(localized(f"confirm.{presentation_id}.title"), fields["title"])
                self.assertEqual(localized(f"confirm.{presentation_id}.action"), fields["action_title"])

    def test_uninstall_requires_reboot_confirmation_before_remote_connection(self) -> None:
        collector = CollectingSink()

        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.services.storage.read_mast_list_conn") as read_mast:
                    rc = service.run_api_request(
                        {"operation": "uninstall", "params": {}},
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        self.assertEqual(collector.events_of_type("error")[0]["code"], "confirmation_required")
        read_mast.assert_not_called()

    def run_uninstall_with_password_answer(self, matches: bool | None, params: dict[str, object]) -> tuple[CollectingSink, int, mock.Mock, mock.Mock]:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        compare = acp_password_answer(matches)
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall:
                    with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                        rc = service.run_api_request({"operation": "uninstall", "params": params}, collector.sink)
        return collector, rc, compare, uninstall

    def test_a_command_given_the_saved_mac_reads_the_device_once(self) -> None:
        # The read that placed the device at operation start is also its
        # password check; an unanswered one is not repeated either.
        saved_mac = {"airport_mac": DEVICE_AIRPORT_MAC}
        runs = {
            "deploy": lambda matches: self.run_deploy_with_password_answer(matches, {"dry_run": False, **saved_mac}),
            "uninstall": lambda matches: self.run_uninstall_with_password_answer(matches, dict(saved_mac)),
            "set-ssh disable": lambda matches: self.run_set_ssh_disable_with_password_answer(
                matches, ssh_open=True, extra_params=saved_mac,
            ),
        }
        for command, run in runs.items():
            for matches in (True, False, None):
                with self.subTest(command=command, matches=matches):
                    with mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=LocateResult("not_moved")):
                        collector, _rc, compare, _work = run(matches)

                    self.assertEqual(compare.call_count, 1)
                    error = collector.events_of_type("error")[-1]
                    # Refused only for a rejected password; otherwise it asks to go ahead.
                    self.assertEqual(error["code"], "auth_failed" if matches is False else "confirmation_required")

    def test_a_read_taken_at_another_address_is_not_reused(self) -> None:
        from timecapsulesmb.app.ops.common import require_request_acpd_ready

        context = AppOperationContext("uninstall", CollectingSink().sink)
        context.device_reading = ("root@10.0.0.9", acp_reading(False))
        compare = acp_password_answer(True)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
            require_request_acpd_ready(context, SshConnection("root@10.0.0.2", "pw", ""))

        compare.assert_called_once()

    def test_a_restart_under_way_is_an_ordinary_preflight_refusal(self) -> None:
        from timecapsulesmb.app.ops.common import require_request_acpd_ready
        from timecapsulesmb.device.acpd import RestartVerdict

        context = AppOperationContext("uninstall", CollectingSink().sink)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", acp_password_answer(True)), \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("restarting", 3.0)):
            with self.assertRaises(AppOperationError) as raised:
                require_request_acpd_ready(context, SshConnection("root@10.0.0.2", "pw", ""))

        self.assertEqual(raised.exception.code, "device_restarting")
        self.assertTrue(str(raised.exception).endswith("Nothing was changed."))

    def test_uninstall_refuses_a_password_the_device_would_reject_before_asking(self) -> None:
        collector, rc, compare, uninstall = self.run_uninstall_with_password_answer(False, {})

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertEqual(error["message"], AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE)
        compare.assert_called_once()
        uninstall.assert_not_called()

    def test_uninstall_without_reboot_does_not_compare_the_password(self) -> None:
        # Without the ACP reboot the password is not needed for the removal.
        collector, rc, compare, _uninstall = self.run_uninstall_with_password_answer(False, {"no_reboot": True})

        self.assertEqual(rc, 1)
        self.assert_confirmation(collector, "uninstall.no_reboot")
        compare.assert_not_called()

    def test_uninstall_dry_run_bypasses_confirmation_and_returns_plan(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall:
                    rc = service.run_api_request(
                        {"operation": "uninstall", "params": {"dry_run": True}},
                        collector.sink,
                    )

        self.assertEqual(rc, 0)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertIn("remote_actions", result["payload"])
        self.assertEqual(result["payload"]["requires_reboot"], True)
        self.assertEqual(result["payload"]["schema_version"], 1)
        uninstall.assert_not_called()

    def test_uninstall_dry_run_no_wait_returns_request_only_plan(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload") as uninstall:
                    rc = service.run_api_request(
                        {"operation": "uninstall", "params": {"dry_run": True, "no_wait": True}},
                        collector.sink,
                    )

        self.assertEqual(rc, 0)
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertTrue(payload["reboot_required"])
        self.assertFalse(payload["wait_after_reboot"])
        self.assertEqual(payload["reboot_request"]["follow_up"], ["return_after_reboot_request"])
        self.assertEqual(payload["post_uninstall_checks"], [])
        uninstall.assert_not_called()

    def test_uninstall_no_wait_uses_mount_wait_and_skips_post_reboot_verification(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        mounted = [SimpleNamespace(volume_root="/Volumes/dk2", name="", builtin=True)]
        params = {
            "mount_wait": 13,
            "no_wait": True,
        }
        params["confirmation_id"] = self.confirmation_id_for(
            "uninstall",
            params,
            {
                "host": "root@10.0.0.2",
                "requires_reboot": True,
                "no_reboot": False,
                "no_wait": True,
            },
        )

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=disk_lists.read_of()):
                    with mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn", return_value=mounted) as mounted_mock:
                        with mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload"):
                            with mock.patch("timecapsulesmb.services.maintenance.reboot_device", side_effect=self.fake_reboot_request) as reboot:
                                with mock.patch("timecapsulesmb.services.maintenance.verify_post_uninstall") as verify:
                                    rc = service.run_api_request(
                                        {
                                            "operation": "uninstall",
                                            "params": params,
                                        },
                                        collector.sink,
                                    )

        self.assertEqual(rc, 0)
        self.assertEqual(mounted_mock.call_args.kwargs["wait_seconds"], 13)
        reboot.assert_called_once()
        self.assertIs(reboot.call_args.kwargs["wait"], False)
        verify.assert_not_called()
        payload = collector.events_of_type("result")[0]["payload"]
        self.assertEqual(payload["reboot_requested"], True)
        self.assertEqual(payload["waited"], False)
        self.assertEqual(payload["verified"], False)

    def test_uninstall_whose_process_will_not_stop_names_the_stuck_service(self) -> None:
        # An old release's helper asleep on the disk: the uninstall card says
        # to unplug the device and run Uninstall again, not to try again.
        from timecapsulesmb.transport.errors import SshError

        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        params: dict[str, object] = {"no_reboot": True}
        params["confirmation_id"] = self.confirmation_id_for(
            "uninstall", params, {"host": "root@10.0.0.2", "requires_reboot": False, "no_reboot": True, "no_wait": False},
        )

        def run_ssh(_connection, command, **_kwargs):
            if "pkill" in command and "mdns-advertiser" in command:
                raise SshError(stuck_stop_output("mdns-advertiser").strip())

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection), \
                mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=disk_lists.read_of()), \
                mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn",
                           return_value=[SimpleNamespace(volume_root="/Volumes/dk2", name="", builtin=True)]), \
                mock.patch("timecapsulesmb.deploy.executor.run_ssh", side_effect=run_ssh):
            rc = service.run_api_request({"operation": "uninstall", "params": params}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "manager_stop_timeout")
        self.assertEqual(error["recovery"]["localization_key"], "uninstall.manager_stop_timeout")
        self.assertIn("“Uninstall” again", error["recovery"]["actions"][-1])
        self.assertNotIn("traceback", error["debug"])

    def test_uninstall_whose_ssh_login_is_rejected_says_why_by_the_acp_answer(self) -> None:
        # A command that runs no probe first still says why SSH refused its
        # login: the AirPort service's answer for the same password decides,
        # and the read the command already took is the one asked.
        from timecapsulesmb.transport.errors import SshAuthenticationError

        cases = (
            (True, "ssh_password_not_applied", "may not have applied"),
            (False, "auth_failed", "AirPort admin password"),
        )
        for matches, code, wording in cases:
            with self.subTest(acp_accepts=matches):
                collector = CollectingSink()
                config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
                connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
                # The saved device: following it reads the password once.
                params: dict[str, object] = {"no_reboot": True, "airport_mac": DEVICE_AIRPORT_MAC}
                params["confirmation_id"] = self.confirmation_id_for(
                    "uninstall", params,
                    {"host": "root@10.0.0.2", "requires_reboot": False, "no_reboot": True, "no_wait": False},
                )
                acp = acp_password_answer(matches)

                with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                        mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection), \
                        mock.patch("timecapsulesmb.device.probe.read_airport_acp", acp), \
                        mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=LocateResult("not_found")), \
                        mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=disk_lists.read_of()), \
                        mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn",
                                   return_value=[SimpleNamespace(volume_root="/Volumes/dk2", name="", builtin=True)]), \
                        mock.patch("timecapsulesmb.deploy.executor.run_ssh",
                                   side_effect=SshAuthenticationError("Permission denied (publickey,password).")):
                    rc = service.run_api_request({"operation": "uninstall", "params": params}, collector.sink)

                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], code)
                # SSH's own text stays as the detail under the verdict.
                verdict, ssh_text = error["message"].split("\n", 1)
                self.assertIn(wording, verdict)
                self.assertEqual(ssh_text, "Permission denied (publickey,password).")
                self.assertEqual(error["recovery"]["localization_key"], code)
                self.assertEqual(acp.call_count, 1)

    def test_fsck_checks_the_password_then_asks_before_touching_the_disk(self) -> None:
        # The repair reboots through ACP, so the password is compared with the
        # device's before the confirmation; the disk waits for the answer.
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "")
        compare = acp_password_answer(True)

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                    with mock.patch(
                        "timecapsulesmb.app.ops.maintenance.storage_service.mount_mast_volumes_with_diagnostics",
                    ) as mount:
                        rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        self.assert_confirmation(collector, "fsck.reboot", {"requires_reboot": True, "no_reboot": False})
        compare.assert_called_once()
        mount.assert_not_called()

    def test_fsck_refuses_a_password_the_device_would_reject_before_asking(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw-typo"})
        connection = SshConnection("root@10.0.0.2", "pw-typo", "")
        mismatch = acp_password_answer(False)

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", mismatch):
                    with mock.patch(
                        "timecapsulesmb.app.ops.maintenance.storage_service.mount_mast_volumes_with_diagnostics",
                    ) as mount:
                        rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertEqual(error["message"], AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE)
        mount.assert_not_called()

    def test_fsck_refuses_a_broken_apple_acpd_before_asking(self) -> None:
        # The reboot would leave ACPd torn down and the device running.
        for patch, value in (
            ("timecapsulesmb.device.acpd.restart_verdict", RestartVerdict("hung")),
            ("timecapsulesmb.device.acpd.read_processes", "  119 1 2 Sl 0 kqueue 0:00.00 ACPd\n  352 119 2 S 1 nanoslp 0:00.00 ACPd\n"),
            ("timecapsulesmb.device.acpd.acpd_answers", False),
        ):
            with self.subTest(patch=patch):
                collector = CollectingSink()
                config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
                connection = SshConnection("root@10.0.0.2", "pw", "")
                with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                        mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection), \
                        mock.patch(patch, return_value=value), \
                        mock.patch(
                            "timecapsulesmb.app.ops.maintenance.storage_service.mount_mast_volumes_with_diagnostics",
                        ) as mount:
                    rc = service.run_api_request({"operation": "fsck", "params": {}}, collector.sink)

                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "acpd_broken")
                self.assertIn("Nothing was changed", error["message"])
                self.assertEqual(error["recovery"]["localization_key"], "acpd_broken")
                self.assertEqual(collector.events_of_type("confirmation_required"), [])
                mount.assert_not_called()

    def test_a_disk_read_that_finds_apple_acpd_broken_keeps_its_code(self) -> None:
        # Listing volumes is not guarded by a reboot check; the disk read
        # itself names the cause, and the app shows its own recovery for it.
        from timecapsulesmb.device.storage import StorageDeviceError

        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "")
        broken = StorageDeviceError("Apple ACPd is broken: disks cannot be read.", code="acpd_broken")
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection), \
                mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", side_effect=broken):
            rc = service.run_api_request({"operation": "fsck", "params": {"list_volumes": True}}, collector.sink)

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual((error["code"], error["message"]), ("acpd_broken", "Apple ACPd is broken: disks cannot be read."))
        self.assertEqual(error["recovery"]["localization_key"], "acpd_broken")

    def test_flash_refuses_a_broken_apple_acpd_before_reading_the_banks(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values(
            {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"},
            file_values={"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"},
        )
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                mock.patch(
                    "timecapsulesmb.app.ops.flash.require_connection_compatibility",
                    return_value=supported_compatibility("netbsd4be_samba4"),
                ), \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung")), \
                mock.patch("timecapsulesmb.app.ops.flash.backup_flash") as backup:
            rc = service.run_api_request({"operation": "flash", "params": {"action": "backup"}}, collector.sink)

        self.assertEqual(rc, 1)
        self.assertEqual(self.assert_single_terminal_event(collector, "error")["code"], "acpd_broken")
        backup.assert_not_called()

    def test_fsck_without_reboot_requires_question_form_confirmation(self) -> None:
        # The device is read before the question (its kernel log, for a
        # failing disk's warning), but nothing runs on it until confirmed.
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection",
                            return_value=SshConnection("root@10.0.0.2", "pw", "")) as resolve_connection:
                with mock.patch("timecapsulesmb.app.ops.maintenance.run_fsck") as run_fsck:
                    rc = service.run_api_request(
                        {"operation": "fsck", "params": {"no_reboot": True}},
                        collector.sink,
                    )

        self.assertEqual(rc, 1)
        self.assert_confirmation(collector, "fsck.no_reboot", {"requires_reboot": False, "no_reboot": True})
        resolve_connection.assert_called_once()
        run_fsck.assert_not_called()

    def test_fsck_rejects_non_integer_mount_wait_before_remote_connection(self) -> None:
        for value in (12.5, True):
            with self.subTest(value=value):
                collector = CollectingSink()
                with mock.patch("timecapsulesmb.app.ops.common.load_env_config") as load_config:
                    rc = service.run_api_request(
                        {
                            "operation": "fsck",
                            "params": {"list_volumes": True, "mount_wait": value},
                        },
                        collector.sink,
                    )

                self.assertEqual(rc, 1)
                load_config.assert_not_called()
                error = collector.events_of_type("error")[0]
                self.assertEqual(error["code"], "validation_failed")
                self.assertIn("mount_wait must be an integer", error["message"])

    def test_fsck_list_volumes_returns_targets_without_confirmation_or_remote_fsck(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        mounted = [MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "uuid", True, "hfs")]

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=disk_lists.read_of()):
                    with mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn", return_value=mounted) as mounted_mock:
                        with mock.patch("timecapsulesmb.services.maintenance.run_ssh") as run_ssh:
                            rc = service.run_api_request(
                                {
                                    "operation": "fsck",
                                    "params": {"list_volumes": True, "mount_wait": 14},
                                },
                                collector.sink,
                            )

        self.assertEqual(rc, 0)
        self.assertEqual(mounted_mock.call_args.kwargs["wait_seconds"], 14)
        run_ssh.assert_not_called()
        payload = collector.events_of_type("result")[0]["payload"]
        self.assertEqual(payload["counts"], {"targets": 1})
        self.assertEqual(payload["targets"][0]["device"], "/dev/dk2")

    def test_fsck_list_volumes_tells_the_app_what_may_bring_the_internal_disk_back(self) -> None:
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        for name, disks, out in (("not detected", (disk_lists.USB,), "restart"),
                                 ("blank", (disk_lists.INTERNAL_BLANK, disk_lists.USB), "format"),
                                 ("a failed Seagate", (disk_lists.INTERNAL_FAILED, disk_lists.USB), "replace"),
                                 ("mounted", (disk_lists.INTERNAL, disk_lists.USB), None),
                                 # The app must not pick the USB disk.
                                 ("did not mount", (disk_lists.INTERNAL, disk_lists.USB), "restart")):
            read = disk_lists.read_of(*disks)
            mounted = tuple(volume for volume in read.volumes if name != "did not mount" or not volume.builtin)
            collector = CollectingSink()
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                    mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection), \
                    mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=read), \
                    mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn", return_value=mounted), \
                    mock.patch("timecapsulesmb.device.disk_state.read_gpt_verdict_conn", return_value=GptVerdict("blank")), \
                    mock.patch("timecapsulesmb.device.disk_state.probe_remote_airport_identity_conn",
                               return_value=mock.Mock(model="AirPortTimeCapsule8,119", syap=None)):
                rc = service.run_api_request({"operation": "fsck", "params": {"list_volumes": True}}, collector.sink)

                self.assertEqual(rc, 0)
                payload = collector.events_of_type("result")[0]["payload"]
                self.assertEqual(payload["internal_disk_out"], out)
                # One that did not mount is there to be repaired.
                self.assertEqual({target["device"]: target["mounted"] for target in payload["targets"]},
                                 {volume.device_path: volume in mounted for volume in read.volumes})
                self.assertEqual(payload["summary"], f"Found {len(read.volumes)} HFS volume{'s' * (len(read.volumes) > 1)}.")

    def test_disk_repair_plans_the_repair_of_a_volume_that_does_not_mount(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config), \
                mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection",
                           return_value=SshConnection("root@10.0.0.2", "pw", "-o foo")), \
                mock.patch("timecapsulesmb.services.storage.read_mast_list_conn",
                           return_value=disk_lists.read_of(disk_lists.INTERNAL, disk_lists.USB)), \
                mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn", return_value=()):
            rc = service.run_api_request({"operation": "fsck", "params": {"dry_run": True, "volume": "/dev/dk2"}}, collector.sink)

        self.assertEqual(rc, 0, collector.events)
        self.assertEqual(collector.events_of_type("result")[0]["payload"]["device"], "/dev/dk2")
        [plan] = [event["message"] for event in collector.events_of_type("log") if "fsck plan" in str(event["message"])]
        self.assertIn("  mountpoint: not mounted\n", plan)
        self.assertNotIn("unmount:", plan)

    def test_fsck_and_uninstall_need_the_password_only_to_reboot(self) -> None:
        # Key-only SSH can list, plan or run without a reboot; the reboot goes
        # through AirPort ACP, so a run that reboots fails before mounting.
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": ""})
        mounted = [MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "uuid", True, "hfs")]

        def fsck_params(**flags: bool) -> dict[str, object]:
            params: dict[str, object] = {"volume": "dk2", **flags}
            params["confirmation_id"] = self.confirmation_id_for("fsck", params, {
                "volume": "dk2",
                "requires_reboot": not flags.get("no_reboot", False),
                "no_reboot": flags.get("no_reboot", False),
                "no_wait": flags.get("no_wait", False),
            })
            return params

        uninstall_no_reboot: dict[str, object] = {"no_reboot": True}
        uninstall_no_reboot["confirmation_id"] = self.confirmation_id_for("uninstall", uninstall_no_reboot, {
            "host": "root@10.0.0.2",
            "requires_reboot": False,
            "no_reboot": True,
            "no_wait": False,
        })
        cases = (
            ("fsck", {"list_volumes": True}, True),
            ("fsck", {"dry_run": True}, True),
            ("fsck", fsck_params(no_reboot=True), True),
            ("fsck", fsck_params(), False),
            ("uninstall", {"dry_run": True}, True),
            ("uninstall", uninstall_no_reboot, True),
            ("uninstall", {}, False),
        )
        for operation, params, allowed in cases:
            with self.subTest(operation=operation, params=sorted(params)):
                collector = CollectingSink()
                with ExitStack() as stack:
                    stack.enter_context(mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config))
                    stack.enter_context(mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config))
                    stack.enter_context(mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=disk_lists.read_of()))
                    mounted_mock = stack.enter_context(mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn", return_value=mounted))
                    stack.enter_context(mock.patch(
                        "timecapsulesmb.services.maintenance.run_ssh",
                        return_value=subprocess.CompletedProcess(["ssh"], 0, stdout="tcapsule-fsck: fsck_hfs exit status 0\n", stderr=""),
                    ))
                    stack.enter_context(mock.patch("timecapsulesmb.app.ops.maintenance.remote_uninstall_payload"))
                    device = stack.enter_context(FakeAcpDevice().patched())
                    service.run_api_request({"operation": operation, "params": params}, collector.sink)

                if allowed:
                    self.assertEqual(collector.events_of_type("error"), [])
                else:
                    error = self.assert_single_terminal_event(collector, "error")
                    self.assertEqual(error["code"], "config_error")
                    self.assertIn("TC_PASSWORD is required", error["message"])
                    mounted_mock.assert_not_called()
                self.assertEqual(device.calls, [])

    def test_fsck_dry_run_returns_plan_without_remote_fsck(self) -> None:
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        mounted = [MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "uuid", True, "hfs")]

        with mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config):
            with mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection):
                with mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=disk_lists.read_of()):
                    with mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn", return_value=mounted):
                        with mock.patch("timecapsulesmb.services.maintenance.run_ssh") as run_ssh:
                            rc = service.run_api_request(
                                {
                                    "operation": "fsck",
                                    "params": {"dry_run": True, "no_wait": True},
                                },
                                collector.sink,
                            )

        self.assertEqual(rc, 0)
        run_ssh.assert_not_called()
        payload = collector.events_of_type("result")[0]["payload"]
        self.assertEqual(payload["device"], "/dev/dk2")
        self.assertEqual(payload["wait_after_reboot"], False)

    def _run_confirmed_fsck(self, stdout: str, *, ssh_returncode: int, device: FakeAcpDevice | None = None,
                            runtime: FakeInstalledRuntime | None = None,
                            probe_state: ProbedDeviceState | None = None, fsck_runs: bool = True, **flags: bool):
        collector = CollectingSink()
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        mounted = [MaStVolume("wd0", "dk2", "/Volumes/dk2", "Data", "uuid", True, "hfs")]
        params: dict[str, object] = {"volume": "dk2", **flags}
        params["confirmation_id"] = self.confirmation_id_for(
            "fsck",
            params,
            {
                "volume": "dk2",
                "requires_reboot": not flags.get("no_reboot", False),
                "no_reboot": flags.get("no_reboot", False),
                "no_wait": flags.get("no_wait", False),
            },
        )
        with ExitStack() as stack:
            stack.enter_context(mock.patch("timecapsulesmb.app.ops.common.load_env_config", return_value=config))
            stack.enter_context(mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection", return_value=connection))
            stack.enter_context(mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", return_value=disk_lists.read_of()))
            stack.enter_context(mock.patch("timecapsulesmb.services.storage.mounted_mast_volumes_conn", return_value=mounted))
            def remote(*_args, on_line, **_kwargs):
                # The transport passes each line on as it arrives.
                for line in stdout.splitlines():
                    on_line(line)
                return subprocess.CompletedProcess(["ssh"], ssh_returncode, stdout=stdout, stderr="")

            run_ssh = stack.enter_context(mock.patch("timecapsulesmb.services.maintenance.run_ssh", side_effect=remote))
            # Before rebooting, fsck probes the device like deploy does.
            stack.enter_context(mock.patch(
                "timecapsulesmb.app.ops.maintenance.probe_managed_connection_state",
                return_value=probe_state or probed_state(),
            ))
            reboot = stack.enter_context((device or FakeAcpDevice()).patched())
            stack.enter_context((runtime or FakeInstalledRuntime()).patched())
            rc = service.run_api_request({"operation": "fsck", "params": params}, collector.sink)
        self.assertEqual(run_ssh.call_count, 1 if fsck_runs else 0)
        return rc, collector, reboot

    def test_fsck_clean_status_reboots_waits_and_succeeds(self) -> None:
        rc, collector, reboot = self._run_confirmed_fsck(
            "--- fsck_hfs /dev/dk2 ---\ntcapsule-fsck: fsck_hfs exit status 0\r\n",
            ssh_returncode=0,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(reboot.calls.count("request"), 1)
        self.assertTrue(reboot.served_new_boot)
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["summary"], "Disk repair completed with fsck.")
        self.assertNotIn("error", payload)
        self.assertTrue(payload["verified"])

    def test_fsck_reports_each_fsck_hfs_step_to_the_app_as_it_starts(self) -> None:
        rc, collector, _reboot = self._run_confirmed_fsck(
            "--- fsck_hfs /dev/dk2 ---\n** Checking HFS Plus volume.\n** Checking Catalog file.\n"
            "** Repairing volume.\n** Rechecking volume.\n** Checking Catalog file.\n"
            "tcapsule-fsck: fsck_hfs exit status 0\n",
            ssh_returncode=0,
        )

        self.assertEqual(rc, 0)
        progress = [
            (event["stage"], event["phase"], event["recheck"]) for event in collector.events_of_type("progress")
        ]
        self.assertEqual(progress, [
            ("run_fsck", "start", False),
            ("run_fsck", "catalog", False),
            ("run_fsck", "repairing", False),
            ("run_fsck", "rechecking", False),
            ("run_fsck", "catalog", True),
        ])
        # Each step comes after the stage it belongs to.
        events = collector.events
        stage_index = next(index for index, event in enumerate(events)
                           if event.get("type") == "stage" and event.get("stage") == "run_fsck")
        first_progress = next(index for index, event in enumerate(events) if event.get("type") == "progress")
        self.assertLess(stage_index, first_progress)

    def test_fsck_on_netbsd4_starts_file_sharing_after_the_reboot(self) -> None:
        runtime = FakeInstalledRuntime()
        rc, collector, _reboot = self._run_confirmed_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n",
            ssh_returncode=0,
            probe_state=netbsd4_probed_state(),
            runtime=runtime,
        )

        self.assertEqual(rc, 0)
        self.assertIn("run /mnt/Flash/rc.local", runtime.calls)
        stages = [event["stage"] for event in collector.events if event.get("type") == "stage"]
        self.assertEqual(stages[-3:], ["wait_for_reboot_up", "post_reboot_activation", "verify_runtime_activation"])
        payload = self.assert_single_terminal_event(collector, "result")["payload"]
        self.assertEqual(payload["summary"], "Disk repair completed with fsck.")

    def test_fsck_on_netbsd4_whose_file_sharing_does_not_restart_offers_activate(self) -> None:
        rc, collector, _reboot = self._run_confirmed_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n",
            ssh_returncode=0,
            probe_state=netbsd4_probed_state(),
            runtime=FakeInstalledRuntime(becomes_ready=False),
        )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "runtime_not_restarted")
        self.assertTrue(error["message"].startswith("Disk repair completed. File sharing did not restart"))
        self.assertEqual(error["recovery"]["localization_key"], "runtime_not_restarted")
        self.assertEqual(error["recovery"]["suggested_operation"], "activate")
        self.assertEqual(error["recovery"]["action_ids"], ["start_smb", "run_checkup"])

    def test_fsck_on_netbsd4_whose_start_meets_a_stuck_service_says_to_unplug_then_activate(self) -> None:
        # The repair is done; a process that would not stop for the start
        # after the restart needs an unplug, then Activate, as after a deploy.
        rc, collector, _reboot = self._run_confirmed_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n",
            ssh_returncode=0,
            probe_state=netbsd4_probed_state(),
            runtime=FakeInstalledRuntime(stuck_stop=True),
        )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "manager_stop_timeout")
        self.assertTrue(error["message"].startswith("Disk repair completed."))
        self.assertEqual(error["recovery"]["localization_key"], "deploy.manager_stop_timeout.post_reboot_activation")
        self.assertIn("Unplug", error["recovery"]["actions"][0])
        self.assertIn("“Activate”", error["recovery"]["actions"][-1])

    def test_fsck_on_netbsd4_whose_manager_reports_a_payload_verdict_offers_its_fix(self) -> None:
        # A reinstall for missing or damaged files; for a disk that could not
        # read them, the failing disk's guidance, which offers no Install.
        for problem in DISK_PAYLOAD_PROBLEMS:
            with self.subTest(problem.token):
                rc, collector, _reboot = self._run_confirmed_fsck(
                    "tcapsule-fsck: fsck_hfs exit status 0\n",
                    ssh_returncode=0,
                    probe_state=netbsd4_probed_state(),
                    runtime=FakeInstalledRuntime(payload_problem=problem),
                )

                self.assertEqual(rc, 1)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], problem.code)
                self.assertTrue(error["message"].startswith("Disk repair completed. "))
                self.assertEqual(error["recovery"]["localization_key"], problem.code)
                self.assertEqual(error["recovery"]["suggested_operation"],
                                 None if problem in DISK_UNREADABLE_PROBLEMS else "deploy")

    def test_fsck_whose_device_probe_meets_an_unexplained_error_suggests_no_unplug(self) -> None:
        # The error may be this Mac's own, which the card must know although
        # nothing was raised yet when it was wrapped.
        for port_error, card in (("[Errno 65] No route to host, for an unknown reason", "device_unreachable.no_unplug"),
                                 ("timed out", "device_unreachable")):
            state = failed_probe_state(SshAccessStatus.CLOSED, "SSH is not reachable yet.")
            state = replace(state, probe_result=replace(state.probe_result, ssh_port_error=port_error))
            with self.subTest(port_error=port_error), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=port_error):
                rc, collector, _reboot = self._run_confirmed_fsck("", ssh_returncode=0, probe_state=state, fsck_runs=False)
                self.assertEqual(rc, 1)
                recovery = self.assert_single_terminal_event(collector, "error")["recovery"]
                self.assertEqual(recovery["localization_key"], card)
                self.assertEqual(any("nplug" in step for step in recovery["actions"]), card == "device_unreachable")

    def test_fsck_whose_device_probe_fails_stops_before_touching_the_disk(self) -> None:
        # Without the probe fsck cannot know whether file sharing must be
        # started after the reboot; it fails before the repair, not after.
        runtime = FakeInstalledRuntime()
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(False)):
            rc, collector, reboot = self._run_confirmed_fsck(
                "tcapsule-fsck: fsck_hfs exit status 0\n",
                ssh_returncode=0,
                probe_state=failed_probe_state(SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR),
                runtime=runtime,
                fsck_runs=False,
            )

        self.assertEqual(rc, 1)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "auth_failed")
        self.assertNotIn("request", reboot.calls)
        self.assertEqual(runtime.calls, [])

    def test_fsck_without_reboot_does_not_probe_the_device(self) -> None:
        # Nothing restarts after a repair without a reboot, so a probe that
        # would fail does not stop it.
        rc, collector, _reboot = self._run_confirmed_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n",
            ssh_returncode=0,
            probe_state=failed_probe_state(SshAccessStatus.AUTH_REJECTED, AUTH_REJECTED_ERROR),
            no_reboot=True,
        )

        self.assertEqual(rc, 0)
        self.assertTrue(self.assert_single_terminal_event(collector, "result")["ok"])

    def test_fsck_failed_status_still_waits_for_reboot_then_fails(self) -> None:
        rc, collector, reboot = self._run_confirmed_fsck(
            "--- fsck_hfs /dev/dk2 ---\ntcapsule-fsck: fsck_hfs exit status 8\n",
            ssh_returncode=8,
        )

        self.assertEqual(rc, 1)
        # The reboot is what restarts file sharing, so it is still requested and observed.
        self.assertEqual(reboot.calls.count("request"), 1)
        self.assertTrue(reboot.served_new_boot)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["returncode"], 8)
        self.assertIn("fsck_hfs exited with status 8", result["payload"]["error"])
        self.assertNotEqual(result["payload"]["summary"], "Disk repair completed with fsck.")

    def test_fsck_failed_status_without_wait_is_not_reported_as_success(self) -> None:
        rc, collector, reboot = self._run_confirmed_fsck(
            "tcapsule-fsck: fsck_hfs exit status 8\n",
            ssh_returncode=8,
            no_wait=True,
        )

        self.assertEqual(rc, 1)
        self.assertEqual(reboot.calls.count("request"), 1)
        self.assertNotIn("read", reboot.calls)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"]["returncode"], 8)
        self.assertTrue(result["payload"]["reboot_requested"])

    def test_fsck_failed_status_without_reboot_fails(self) -> None:
        rc, collector, reboot = self._run_confirmed_fsck(
            "tcapsule-fsck: fsck_hfs exit status 8\n",
            ssh_returncode=8,
            no_reboot=True,
        )

        self.assertEqual(rc, 1)
        self.assertNotIn("request", reboot.calls)
        self.assertNotIn("read", reboot.calls)
        result = self.assert_single_terminal_event(collector, "result")
        self.assertFalse(result["ok"])
        self.assertFalse(result["payload"]["reboot_requested"])

    def test_fsck_that_never_ran_fails_without_waiting_for_a_reboot(self) -> None:
        # The script stopped before fsck, so no status line arrives and no
        # reboot is requested, even when asked for. A process the stop left
        # asleep on the disk is named, as deploy names it; anything else, one
        # still exiting included, says fsck did not run.
        cases = (
            (stuck_stop_output(), "manager_stop_timeout", "fsck.manager_stop_timeout"),
            (stuck_stop_output("service", 33, stat="S", sl=4, wchan="wait"), "remote_error", None),
            ("stopping file sharing failed\n", "remote_error", None),
        )
        for flags in ({}, {"no_wait": True}):
            for stdout, code, key in cases:
                with self.subTest(flags=flags, stdout=stdout):
                    rc, collector, reboot = self._run_confirmed_fsck(stdout, ssh_returncode=1, **flags)

                    self.assertEqual(rc, 1)
                    self.assertNotIn("request", reboot.calls)
                    self.assertNotIn("read", reboot.calls)
                    error = self.assert_single_terminal_event(collector, "error")
                    self.assertEqual(error["code"], code)
                    self.assertTrue(error["message"].startswith("fsck did not run"))
                    if key is not None:
                        self.assertEqual(error["recovery"]["localization_key"], key)
                        self.assertEqual(error["recovery"]["action_ids"], ["disk_repair"])

    def test_fsck_without_reboot_refuses_a_stuck_disk_before_stopping_file_sharing(self) -> None:
        # Its only preflight is in run_fsck: smbd stuck on the disk would not
        # stop, and the script would leave file sharing half off (5996b0f8).
        from timecapsulesmb.device.processes import PS_LISTING_END

        listing = f"  8115 1 8115 D 127 biowait 0:04.00 smbd\n{PS_LISTING_END}"
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing):
            rc, collector, reboot = self._run_confirmed_fsck(
                "tcapsule-fsck: fsck_hfs exit status 0\n", ssh_returncode=0, fsck_runs=False, no_reboot=True,
            )

        self.assertEqual(rc, 1)
        self.assertNotIn("request", reboot.calls)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "disk_not_responding")
        self.assertIn("Nothing was changed.", error["message"])
        # A refusal the operation expects, not a crash.
        self.assertNotIn("traceback", error["debug"])
        self.assertEqual(error["debug"]["disk_io_stalls"], ["smbd (pid 8115) waiting on biowait for 127+ s"])

    def test_fsck_while_an_earlier_repair_still_runs_says_so_and_offers_disk_repair_later(self) -> None:
        # Also when the script could not tell: its wait-and-retry way out fits
        # both, and the message says which.
        from timecapsulesmb.services.maintenance import (
            FSCK_ALREADY_RUNNING_LINE,
            FSCK_ALREADY_RUNNING_MESSAGE,
            FSCK_PROCESS_LIST_UNREADABLE_LINE,
            FSCK_PROCESS_LIST_UNREADABLE_MESSAGE,
        )
        for line, message in ((FSCK_ALREADY_RUNNING_LINE, FSCK_ALREADY_RUNNING_MESSAGE),
                              (FSCK_PROCESS_LIST_UNREADABLE_LINE, FSCK_PROCESS_LIST_UNREADABLE_MESSAGE)):
            with self.subTest(line=line):
                rc, collector, reboot = self._run_confirmed_fsck(f"{line}\n", ssh_returncode=1)

                self.assertEqual(rc, 1)
                self.assertNotIn("request", reboot.calls)
                error = self.assert_single_terminal_event(collector, "error")
                self.assertEqual(error["code"], "fsck_already_running")
                self.assertIn(message, error["message"])
                self.assertEqual(error["recovery"]["localization_key"], "fsck.fsck_already_running")
                self.assertEqual(error["recovery"]["action_ids"], ["disk_repair"])

    def test_fsck_whose_session_ends_mid_repair_says_the_repair_goes_on(self) -> None:
        rc, collector, reboot = self._run_confirmed_fsck(
            "--- fsck_hfs /dev/dk2 ---\n** Checking HFS Plus volume.\n** Checking Catalog file.\n",
            ssh_returncode=255,
        )

        self.assertEqual(rc, 1)
        # Restarting now would interrupt the repair still running on the device.
        self.assertNotIn("request", reboot.calls)
        error = self.assert_single_terminal_event(collector, "error")
        self.assertEqual(error["code"], "fsck_session_dropped")
        self.assertIn("keeps running on the device", error["message"])
        self.assertEqual(error["recovery"]["localization_key"], "fsck.fsck_session_dropped")

    def test_fsck_on_a_volume_that_stayed_mounted_reports_it_without_waiting(self) -> None:
        # The script refuses to repair a volume still in the mount table, so
        # the error names the unmount and no reboot is requested.
        for flags in ({}, {"no_reboot": True}):
            with self.subTest(flags=flags):
                rc, collector, reboot = self._run_confirmed_fsck(
                    "umount: /Volumes/Data: Device busy\ntcapsule-fsck: volume not unmounted\n",
                    ssh_returncode=1,
                    **flags,
                )

                self.assertEqual(rc, 1)
                self.assertNotIn("request", reboot.calls)
                self.assertNotIn("read", reboot.calls)
                error = self.assert_single_terminal_event(collector, "error")
                # Its own code: the guidance is to restart, then repair again.
                self.assertEqual(error["code"], "fsck_volume_not_unmounted")
                self.assertEqual(error["recovery"]["localization_key"], "fsck.fsck_volume_not_unmounted")
                self.assertEqual(error["message"], FSCK_NOT_UNMOUNTED_MESSAGE)

    def test_helper_reads_request_and_writes_ndjson(self) -> None:
        output = io.StringIO()
        fake_stdin = io.StringIO('{"operation":"capabilities","params":{}}')
        with mock.patch.object(sys, "stdin", fake_stdin):
            with mock.patch("timecapsulesmb.app.helper.run_api_request") as run_mock:
                run_mock.side_effect = lambda request, sink: (sink.result(request["operation"], ok=True, payload={"ok": True}) or 0)
                with redirect_stdout(output):
                    rc = helper.main([])

        self.assertEqual(rc, 0)
        line = json.loads(output.getvalue())
        self.assertEqual(line["type"], "result")
        self.assertEqual(line["operation"], "capabilities")
        self.assertEqual(line["schema_version"], 1)
        self.assertTrue(line["request_id"])

    def test_helper_rejects_invalid_json_without_leaking_pretty_error_details(self) -> None:
        output = io.StringIO()
        error_output = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO('{"operation":"capabilities","password":"secret"')):
            with redirect_stdout(output):
                with mock.patch.object(sys, "stderr", error_output):
                    rc = helper.main(["--pretty-error"])

        self.assertEqual(rc, 1)
        event = json.loads(output.getvalue())
        self.assertEqual(event["type"], "error")
        self.assertEqual(event["code"], "invalid_request")
        self.assertNotIn("secret", error_output.getvalue())

    def test_helper_rejects_oversized_request_without_leaking_body(self) -> None:
        output = io.StringIO()
        error_output = io.StringIO()
        secret = "secret"
        oversized = secret + ("x" * (helper.MAX_REQUEST_CHARS + 1))
        with mock.patch.object(sys, "stdin", io.StringIO(oversized)):
            with redirect_stdout(output):
                with mock.patch.object(sys, "stderr", error_output):
                    rc = helper.main(["--pretty-error"])

        self.assertEqual(rc, 1)
        event = json.loads(output.getvalue())
        self.assertEqual(event["type"], "error")
        self.assertEqual(event["code"], "invalid_request")
        self.assertIn("maximum size", event["message"])
        self.assertNotIn(secret, error_output.getvalue())

    def test_helper_rejects_top_level_non_object_json(self) -> None:
        output = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO('["capabilities"]')):
            with redirect_stdout(output):
                rc = helper.main([])

        self.assertEqual(rc, 1)
        event = json.loads(output.getvalue())
        self.assertEqual(event["type"], "error")
        self.assertEqual(event["operation"], "api")
        self.assertEqual(event["code"], "invalid_request")
        self.assertEqual(event["schema_version"], 1)
        self.assertTrue(event["request_id"])

    def test_api_command_is_registered(self) -> None:
        self.assertEqual(cli_main.COMMANDS["api"].__module__, "timecapsulesmb.cli.api")


if __name__ == "__main__":
    unittest.main()


class EnableSshConfirmationTests(unittest.TestCase):
    """The question before ACP turns SSH on and reboots: a port that refused
    is SSH off; one that only did not answer may be SSH on behind a slow link."""

    def ask(self, *, unanswered: bool):
        from timecapsulesmb.app.confirmations import AppConfirmationRequired
        from timecapsulesmb.app.ops.configure import require_enable_ssh_confirmation
        with self.assertRaises(AppConfirmationRequired) as raised:
            require_enable_ssh_confirmation({}, host="root@10.0.0.2", unanswered=unanswered)
        return raised.exception.confirmation

    def test_a_refused_port_says_ssh_is_closed(self) -> None:
        confirmation = self.ask(unanswered=False)
        self.assertEqual(confirmation.presentation_id, "configure.enable_ssh_reboot")
        self.assertIn("SSH is closed on 10.0.0.2", confirmation.message)

    def test_an_unanswered_port_names_every_cause_and_what_a_restart_changes(self) -> None:
        confirmation = self.ask(unanswered=True)
        self.assertEqual(confirmation.presentation_id, "configure.enable_ssh_reboot_unanswered")
        self.assertIn("SSH on 10.0.0.2 did not answer", confirmation.message)
        self.assertIn("It may be turned off, or the device or the connection may be slow", confirmation.message)
        self.assertIn("If SSH was already on, the restart changes nothing", confirmation.message)
        self.assertNotIn("closed", confirmation.message)
