"""The deploy command."""
from __future__ import annotations

import io
import json
import unittest
from contextlib import ExitStack
from dataclasses import replace
from contextlib import redirect_stderr, redirect_stdout
from itertools import product
from types import SimpleNamespace
from unittest import mock
from timecapsulesmb.cli import deploy
from timecapsulesmb.device.wipe import GptVerdict
from timecapsulesmb.services.deploy import (
    UPDATE_STARTS_NOTE,
    update_waits_note,
    DEPLOY_REBOOT_NO_DOWN_MESSAGE,
    RSYNC_ENABLED_WARNING,
)
from timecapsulesmb.services.reboot import ACPD_STOPPED_MESSAGE
from timecapsulesmb.services.runtime import AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE, WIFI_LINK_SLOW_MESSAGE
from timecapsulesmb.core.config import MANAGED_PAYLOAD_DIR_NAME
from timecapsulesmb.device.compat import DeviceCompatibility, classify_device_compatibility
from timecapsulesmb.device.probe import ProbeResult, ProbedDeviceState, SshAccessStatus
from timecapsulesmb.device.storage import (
    MaStDiscoveryResult,
    MaStVolume,
    PayloadCandidateCheck,
    PayloadCopies,
    PayloadHome,
    PayloadHomeSelection,
    PayloadVerificationResult,
    VolumeMountResult,
)
from timecapsulesmb.deploy.commands import RunScriptAction
from timecapsulesmb.deploy.planner import (
    DEFAULT_APPLE_MOUNT_WAIT_SECONDS,
    DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE,
    DEPLOY_STARTUP_REBOOT_THEN_VERIFY,
    GENERATED_FLASH_CONFIG_SOURCE,
    GENERATED_RSYNC_CONFIG_SOURCE,
    PACKAGED_BOOT_SOURCE,
    BINARY_SERVICE_SOURCE,
)
from timecapsulesmb.transport.errors import SshUploadTimeout, ssh_timeout_slow_device_message
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection
from timecapsulesmb.cli.util import ANSI_RED, ANSI_RESET
from timecapsulesmb.core.release import CLI_VERSION_CODE, RELEASE_TAG

from tests import disk_lists
from tests.cli_support import CliTestCase
from tests.device_ps import stuck_stop_output
from tests.reboot_support import FakeAcpDevice, acp_password_answer
from timecapsulesmb.integrations.acp import ACPConnectionError
from timecapsulesmb.device.acpd import RestartVerdict


class CliDeployTests(CliTestCase):
    def _payload_home(self, volume_root: str = "/Volumes/dk2", payload_dir_name: str = "samba4") -> PayloadHome:
        disk_key = volume_root.rstrip("/").rsplit("/", 1)[-1]
        return PayloadHome(volume_root, f"/dev/{disk_key}", payload_dir_name)

    def run_deploy_cli(
        self,
        argv: list[str] | None = None,
        *,
        values: dict[str, str] | None = None,
        artifacts: list[tuple[str, bool, str]] | None = None,
        compatibility: DeviceCompatibility | None = None,
        mount_root: str = "/Volumes/dk2",
        command_context=None,
        ensure_install_id: bool = False,
        telemetry_enabled: bool = True,
        patch_actions: bool = False,
        patch_upload: bool = False,
        upload_side_effect=None,
        mast_volumes: tuple[MaStVolume, ...] | None = None,
        mast_discovery: MaStDiscoveryResult | None = None,
        payload_home_selection: PayloadHomeSelection | None = None,
        select_payload_home_side_effect=None,
        payload_verification: PayloadVerificationResult | None = None,
        flush_side_effect=None,
        login_autostart_enabled: bool = False,
        verify_runtime=None,
        device: FakeAcpDevice | None = None,
        input_side_effect=None,
        raises=None,
        disk_evidence: dict[str, object] | None = None,
    ):
        output = io.StringIO()
        mocks = SimpleNamespace()
        raised = None
        if artifacts is None:
            artifacts = [("smbd", True, "ok"), ("discovery", True, "ok")]
        config_values = values or self.make_valid_env()
        payload_home = self._payload_home(mount_root, MANAGED_PAYLOAD_DIR_NAME)
        if mast_volumes is None:
            mast_volumes = (self._mast_volume(mount_root.rstrip("/").rsplit("/", 1)[-1]),)
        if mast_discovery is None:
            mast_discovery = disk_lists.list_with(*mast_volumes)
        if payload_home_selection is None:
            checks = (PayloadCandidateCheck(mast_volumes[0], VolumeMountResult(True), True),) if mast_volumes else ()
            payload_home_selection = PayloadHomeSelection(payload_home, checks)
        with ExitStack() as stack:
            if disk_evidence is not None:
                stack.enter_context(mock.patch("timecapsulesmb.services.deploy.read_disk_evidence_conn",
                                               return_value=disk_evidence))
            if ensure_install_id:
                mocks.ensure_install_id = stack.enter_context(mock.patch("timecapsulesmb.cli.deploy.ensure_install_id"))
            mocks.load_install_identity = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.cli.deploy.load_install_identity",
                    return_value=SimpleNamespace(telemetry_enabled=telemetry_enabled),
                )
            )
            mocks.load_env_config = stack.enter_context(
                mock.patch("timecapsulesmb.cli.deploy.load_env_config", return_value=self.make_app_config(config_values))
            )
            if command_context is not None:
                mocks.command_context = stack.enter_context(mock.patch("timecapsulesmb.cli.deploy.CommandContext", side_effect=command_context.opened_as))
            mocks.validate_artifacts = stack.enter_context(mock.patch("timecapsulesmb.services.deploy.validate_artifacts", return_value=artifacts))
            mocks.wait_for_mast_volumes_conn = stack.enter_context(
                mock.patch("timecapsulesmb.services.storage.wait_for_mast_volumes_conn", return_value=mast_discovery)
            )
            # No install yet: neither the Flash config nor an smb.conf names a disk.
            stack.enter_context(mock.patch("timecapsulesmb.device.probe.read_active_smb_conf_conn", return_value=""))
            if select_payload_home_side_effect is None:
                mocks.select_payload_home_with_diagnostics_conn = stack.enter_context(
                    mock.patch(
                        "timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn",
                        return_value=payload_home_selection,
                    )
                )
            else:
                mocks.select_payload_home_with_diagnostics_conn = stack.enter_context(
                    mock.patch(
                        "timecapsulesmb.services.deploy.select_payload_home_with_diagnostics_conn",
                        side_effect=select_payload_home_side_effect,
                    )
                )
            deploy_compatibility = compatibility or self.make_supported_compatibility()
            deploy_probe_result = ProbeResult(
                ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
                error=None,
                os_name=deploy_compatibility.os_name,
                os_release=deploy_compatibility.os_release,
                arch=deploy_compatibility.arch,
                elf_endianness=deploy_compatibility.elf_endianness,
                airport_model=config_values.get("TC_MDNS_DEVICE_MODEL"),
                airport_syap=config_values.get("TC_AIRPORT_SYAP"),
                # The device probe reads /etc/rc.d/LOGIN before the deploy.
                rc_local_autostart=login_autostart_enabled,
            )
            deploy_probe_state = ProbedDeviceState(
                probe_result=deploy_probe_result,
                compatibility=deploy_compatibility,
            )
            deploy_target = SimpleNamespace(
                connection=SshConnection("root@10.0.0.2", "pw", "-o foo"),
                probe_state=deploy_probe_state,
            )

            def fake_resolve_validated_managed_target(command_context, *, profile, include_probe):
                return command_context._apply_managed_target_state(deploy_target)

            mocks.resolve_validated_managed_target = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.cli.context.CommandContext.resolve_validated_managed_target",
                    autospec=True,
                    side_effect=fake_resolve_validated_managed_target,
                )
            )
            mocks.require_compatibility = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.cli.context.CommandContext.require_compatibility",
                    return_value=deploy_compatibility,
                )
            )
            if patch_actions:
                mocks.run_remote_actions = stack.enter_context(mock.patch("timecapsulesmb.services.deploy.run_remote_actions"))
            if patch_upload:
                mocks.upload_deployment_payload = stack.enter_context(
                    mock.patch("timecapsulesmb.services.deploy.upload_deployment_payload", side_effect=upload_side_effect)
                )
            mocks.flush_remote_filesystem_writes = stack.enter_context(
                mock.patch("timecapsulesmb.services.deploy.flush_remote_filesystem_writes",
                           side_effect=flush_side_effect)
            )
            payload_verification_patch_kwargs = {
                "return_value": payload_verification or PayloadVerificationResult(True, "ok"),
            }
            mocks.verify_payload_home_conn = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.services.deploy.verify_payload_home_conn",
                    **payload_verification_patch_kwargs,
                )
            )
            mocks.verify_managed_runtime = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn",
                    return_value=verify_runtime or self.managed_runtime_probe(True),
                )
            )
            # The reboot goes to the simulated device's ACP; nothing else on
            # the network may change an ACP property.
            mocks.device = stack.enter_context((device or FakeAcpDevice()).patched())
            stack.enter_context(
                mock.patch(
                    "timecapsulesmb.integrations.acp.set_property_int",
                    side_effect=AssertionError("deploy must not set other ACP properties"),
                )
            )
            if input_side_effect is not None:
                mocks.input = stack.enter_context(mock.patch("builtins.input", side_effect=input_side_effect))
            if raises is None:
                with redirect_stdout(output):
                    rc = deploy.main(argv or [])
            else:
                with self.assertRaises(raises) as raised_context:
                    with redirect_stdout(output):
                        deploy.main(argv or [])
                rc = None
                raised = raised_context.exception
        return SimpleNamespace(rc=rc, output=output, text=output.getvalue(), mocks=mocks, exception=raised)

    def test_deploy_dry_run_prints_mast_payload_placeholder(self) -> None:
        result = self.run_deploy_cli(
            ["--dry-run"],
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            patch_actions=True,
            patch_upload=True,
        )

        self.assertEqual(result.rc, 0)
        text = result.text
        self.assertIn("Dry run: deployment plan", text)
        self.assertIn("host: root@10.0.0.2", text)
        self.assertIn("volume root: resolved from MaSt at deploy time", text)
        self.assertIn("payload dir: resolved from MaSt at deploy time/.samba4", text)
        self.assertIn(f"diskd.useVolume wait: {DEFAULT_APPLE_MOUNT_WAIT_SECONDS}s per attempt", text)
        self.assertIn("generated flash runtime config", text)
        self.assertNotIn("generated smbpasswd", text)
        self.assertNotIn("generated:username.map", text)
        self.assertNotIn("rendered:smb.conf.template", text)
        self.assertNotIn("generated adisk", text)
        self.assertNotIn("generated nbns marker", text)
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()
        result.mocks.wait_for_mast_volumes_conn.assert_not_called()
        result.mocks.select_payload_home_with_diagnostics_conn.assert_not_called()

    def test_deploy_no_input_requires_yes_before_remote_mutation(self) -> None:
        result = self.run_deploy_cli(
            ["--no-input"],
            patch_actions=True,
            patch_upload=True,
        )

        self.assertEqual(result.rc, 1)
        self.assertIn("Running `deploy` with reboot in non-interactive mode requires `--yes`", result.text)
        result.mocks.validate_artifacts.assert_not_called()
        result.mocks.wait_for_mast_volumes_conn.assert_not_called()
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()

    def test_deploy_dry_run_json_outputs_modern_multivolume_plan(self) -> None:
        values = self.make_valid_env()
        result = self.run_deploy_cli(["--dry-run", "--json"], values=values)

        self.assertEqual(result.rc, 0)
        payload = json.loads(result.text)
        self.assertEqual(payload["startup_mode"], DEPLOY_STARTUP_REBOOT_THEN_VERIFY)
        self.assertEqual(payload["host"], "root@10.0.0.2")
        self.assertEqual(payload["volume_root"], "resolved from MaSt at deploy time")
        self.assertEqual(payload["device_path"], "resolved from MaSt at deploy time")
        self.assertEqual(payload["payload_dir"], "resolved from MaSt at deploy time/.samba4")
        self.assertEqual(payload["apple_mount_wait_seconds"], DEFAULT_APPLE_MOUNT_WAIT_SECONDS)
        self.assertEqual(payload["flash_targets"]["service"], "/mnt/Flash/service")
        self.assertIn(
            {
                "source_id": GENERATED_FLASH_CONFIG_SOURCE,
                "destination": "/mnt/Flash/tcapsulesmb.conf",
                "timeout_seconds": 120,
                "description": "generated flash runtime config",
            },
            [payload["config_upload"]],
        )
        self.assertNotIn("rendered:smb.conf.template", {upload["source_id"] for upload in payload["uploads"]})
        self.assertNotIn("generated:adisk.uuid", {upload["source_id"] for upload in payload["uploads"]})
        self.assertNotIn("generated:nbns.enabled", {upload["source_id"] for upload in payload["uploads"]})
        self.assertNotIn("initialize_data_root", {action["kind"] for action in payload["pre_upload_actions"]})
        self.assertIn("ensure_volume_mounted", {action["kind"] for action in payload["pre_upload_actions"]})
        self.assertEqual(payload["reboot_request"]["strategy"], "network_acp")
        self.assertEqual(
            [check["id"] for check in payload["post_deploy_checks"]],
            [
                "ssh_goes_down_after_reboot",
                "ssh_returns_after_reboot",
                "managed_runtime_smbd_binary_present",
                "managed_runtime_smb_conf_present",
                "active_smb_conf_passdb_ram",
                "active_smb_conf_username_map_ram",
                "active_smb_conf_xattr_tdb_persistent",
                "managed_share_volumes_mounted",
                "managed_runtime_manager_process",
                "managed_smbd_parent_process",
                "managed_smbd_bound_445",
                "managed_mdns_registrant_ready",
                "managed_mdns_settle_healthy",
                "managed_rsync_disabled",
            ],
        )

    def test_deploy_mount_wait_dry_run_json_uses_custom_value(self) -> None:
        result = self.run_deploy_cli(["--dry-run", "--json", "--mount-wait", "123"], values=self.make_valid_env())
        self.assertEqual(result.rc, 0)
        self.assertEqual(json.loads(result.text)["apple_mount_wait_seconds"], 123)

    def test_deploy_mount_wait_rejects_negative_values(self) -> None:
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                deploy.main(["--dry-run", "--mount-wait", "-1"])
        self.assertEqual(raised.exception.code, 2)

    def test_deploy_selects_payload_home_from_mast_for_real_deploy(self) -> None:
        volumes = (
            self._mast_volume("dk3", disk_device="sd0", name="USB", builtin=False),
            self._mast_volume("dk2", disk_device="wd0", name="Data", builtin=True),
        )
        from tests.test_xattr_migration import fake_inventory
        inventory_claims = []

        def inventory(_connection, _plan, *, claims, **_kwargs):
            inventory_claims.append(claims)
            return fake_inventory()

        with mock.patch("timecapsulesmb.services.deploy.inventory_metadata", side_effect=inventory):
            result = self.run_deploy_cli(
                ["--yes", "--mount-wait", "7"],
                mast_volumes=volumes,
                mount_root="/Volumes/dk2",
                patch_actions=True,
                patch_upload=True,
            )

        self.assertEqual(result.rc, 0)
        result.mocks.wait_for_mast_volumes_conn.assert_called_once()
        self.assertEqual(result.mocks.wait_for_mast_volumes_conn.call_args.kwargs["attempts"], 10)
        self.assertEqual(result.mocks.wait_for_mast_volumes_conn.call_args.kwargs["delay_seconds"], 3)
        result.mocks.select_payload_home_with_diagnostics_conn.assert_called_once_with(
            result.mocks.wait_for_mast_volumes_conn.call_args.args[0],
            # Only the internal disk's: the USB disk is not touched while it works.
            (volumes[1],),
            ".samba4",
            wait_seconds=7,
            claims=mock.ANY,
        )
        self.assertEqual(result.mocks.run_remote_actions.call_count, 7)
        self.assertEqual(result.mocks.upload_deployment_payload.call_count, 4)
        # Every later mount in this deploy shares the claims that chose the home.
        claims = result.mocks.select_payload_home_with_diagnostics_conn.call_args.kwargs["claims"]
        for upload_call in result.mocks.upload_deployment_payload.call_args_list:
            self.assertIs(upload_call.kwargs["claims"], claims)
        # Both legacy-metadata inventories, before and after the stop.
        self.assertEqual(len(inventory_claims), 2)
        self.assertTrue(all(inventory_claim is claims for inventory_claim in inventory_claims))
        payload_home =PayloadHome("/Volumes/dk2", "/dev/dk2", ".samba4")
        result.mocks.verify_payload_home_conn.assert_called_once_with(
            result.mocks.wait_for_mast_volumes_conn.call_args.args[0], payload_home,
            wait_seconds=7, claims=claims,
        )
        self.assertEqual(result.mocks.flush_remote_filesystem_writes.call_count, 3)
        self.assertTrue(all(
            call.args == (result.mocks.wait_for_mast_volumes_conn.call_args.args[0],)
            for call in result.mocks.flush_remote_filesystem_writes.call_args_list
        ))
        self.assertIn("Deleting old deployed files...", result.text)
        self.assertIn("Flushing payload to disk...", result.text)
        self.assertIn("Deployed Samba payload to /Volumes/dk2/.samba4", result.text)
        self.assertIn("Updated /mnt/Flash boot files.", result.text)
        self.assertIn("Requesting reboot...", result.text)
        self.assertEqual(result.mocks.device.calls.count("request"), 1)
        result.mocks.verify_managed_runtime.assert_called_once()
        self.assertIn("Deploy Finished.", result.text)

    def test_deploy_upload_source_resolver_contains_flash_config_and_no_legacy_generated_files(self) -> None:
        captured: dict[str, object] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["host"] = connection.host
            captured["source_ids"] = set(source_resolver)
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--debug-logging", "--yes"],
            values=self.make_valid_env(TC_SAMBA_USER="admin"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertEqual(captured["host"], "root@10.0.0.2")
        self.assertNotIn("generated:smbpasswd", captured["source_ids"])
        self.assertNotIn("generated:username.map", captured["source_ids"])
        self.assertIn(GENERATED_FLASH_CONFIG_SOURCE, captured["source_ids"])
        self.assertIn(PACKAGED_BOOT_SOURCE, captured["source_ids"])
        self.assertIn(BINARY_SERVICE_SOURCE, captured["source_ids"])
        self.assertNotIn("rendered:smb.conf.template", captured["source_ids"])
        self.assertNotIn("generated:adisk.uuid", captured["source_ids"])
        self.assertNotIn("generated:nbns.enabled", captured["source_ids"])
        flash_config = str(captured["flash_config"])
        self.assertNotIn("TC_CONFIG_VERSION", flash_config)
        self.assertIn(f"TC_DEPLOY_RELEASE_TAG={RELEASE_TAG}\n", flash_config)
        self.assertIn(f"TC_DEPLOY_CLI_VERSION_CODE={CLI_VERSION_CODE}\n", flash_config)
        self.assertIn("TELEMETRY=true\n", flash_config)
        self.assertNotIn("PAYLOAD_DIR_NAME=", flash_config)
        self.assertNotIn("NBNS_ENABLED=", flash_config)
        self.assertIn("ANY_PROTOCOL=0\n", flash_config)
        self.assertIn("VFS_AIO_FORK_ENABLED=1\n", flash_config)
        self.assertIn("MDNS_ADVERTISE_AFP=0\n", flash_config)
        self.assertIn("SMBD_DEBUG_LOGGING=1\n", flash_config)
        self.assertIn("MDNS_DEBUG_LOGGING=1\n", flash_config)
        self.assertNotIn("SMB_SAMBA_USER", flash_config)
        self.assertNotIn("MDNS_DEVICE_MODEL", flash_config)
        self.assertNotIn("AIRPORT_SYAP", flash_config)
        self.assertNotIn("PAYLOAD_VOLUME_HINT", flash_config)
        self.assertNotIn("PAYLOAD_DEVICE_HINT", flash_config)
        self.assertNotIn("TC_SHARE_NAME", flash_config)

    def test_deploy_writes_disabled_install_telemetry_preference_to_flash_config(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--yes"],
            telemetry_enabled=False,
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("TELEMETRY=false\n", captured["flash_config"])

    def test_deploy_rejects_removed_no_nbns_flag(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            deploy.main(["--no-nbns", "--dry-run"])
        self.assertEqual(error.exception.code, 2)
        self.assertIn("unrecognized arguments: --no-nbns", stderr.getvalue())

    def test_deploy_enable_rsync_writes_flag_and_always_uploads_daemon_config(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()
            captured["rsync_config"] = source_resolver[GENERATED_RSYNC_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--enable-rsync", "--yes"],
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("RSYNC_ENABLED=1\n", captured["flash_config"])
        self.assertIn("port = 873\n", captured["rsync_config"])
        self.assertNotIn("path", captured["rsync_config"])
        # --yes skips the prompt, not the warning.
        self.assertEqual(result.text.count(RSYNC_ENABLED_WARNING), 1)
        finished = self.telemetry_payload("deploy_finished")
        self.assertTrue(finished["rsync_enabled"])

    def test_deploy_enable_rsync_warns_before_the_reboot_prompt(self) -> None:
        # Declining at the prompt stops the deploy there: the warning was
        # already printed, so it was read before the answer.
        result = self.run_deploy_cli(
            ["--enable-rsync"],
            patch_actions=True,
            patch_upload=True,
            input_side_effect=["n"],
        )

        self.assertEqual(result.rc, 0)
        self.assertLess(result.text.index(RSYNC_ENABLED_WARNING), result.text.index("Deployment cancelled."))
        result.mocks.upload_deployment_payload.assert_not_called()

    def test_deploy_without_enable_rsync_does_not_warn_about_rsync(self) -> None:
        result = self.run_deploy_cli(["--yes"], patch_actions=True, patch_upload=True)

        self.assertEqual(result.rc, 0)
        self.assertNotIn(RSYNC_ENABLED_WARNING, result.text)

    def test_deploy_dry_run_with_enable_rsync_warns_in_text_but_keeps_json_clean(self) -> None:
        text = self.run_deploy_cli(["--dry-run", "--enable-rsync"], values=self.make_valid_env())
        self.assertEqual(text.rc, 0)
        self.assertIn(RSYNC_ENABLED_WARNING, text.text)

        plan = self.run_deploy_cli(["--dry-run", "--json", "--enable-rsync"], values=self.make_valid_env())
        self.assertEqual(plan.rc, 0)
        self.assertNotIn("Warning", plan.text)
        json.loads(plan.text)

    def test_deploy_debug_logging_arg_writes_enabled_flash_config(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--debug-logging", "--yes"],
            values=self.make_valid_env(TC_DEBUG_LOGGING="false"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("SMBD_DEBUG_LOGGING=1\n", captured["flash_config"])
        self.assertIn("MDNS_DEBUG_LOGGING=1\n", captured["flash_config"])

    def test_deploy_uses_configured_smb_browse_compatibility(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--yes"],
            values=self.make_valid_env(TC_SMB_BROWSE_COMPATIBILITY="true"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("SMB_BROWSE_COMPATIBILITY=1\n", captured["flash_config"])

    def test_deploy_uses_configured_mdns_advertise_afp(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--yes"],
            values=self.make_valid_env(TC_MDNS_ADVERTISE_AFP="true"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("MDNS_ADVERTISE_AFP=1\n", captured["flash_config"])

    def test_deploy_mdns_advertise_afp_arg_overrides_config(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--yes", "--mdns-advertise-afp"],
            values=self.make_valid_env(TC_MDNS_ADVERTISE_AFP="false"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("MDNS_ADVERTISE_AFP=1\n", captured["flash_config"])

    def test_deploy_require_smb_encryption_arg_overrides_config(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--yes", "--require-smb-encryption"],
            values=self.make_valid_env(TC_REQUIRE_SMB_ENCRYPTION="false"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("REQUIRE_SMB_ENCRYPTION=1\n", captured["flash_config"])

    def test_deploy_smb_signing_and_encryption_args_override_config(self) -> None:
        for argv, expected in (
            (["--require-smb-signing"], ("REQUIRE_SMB_SIGNING=1\n", "DISABLE_SMB_ENCRYPTION=0\n")),
            (["--no-require-smb-signing"], ("REQUIRE_SMB_SIGNING=0\n",)),
            (["--disable-smb-encryption"], ("DISABLE_SMB_ENCRYPTION=1\n",)),
            (["--require-smb-signing", "--disable-smb-encryption"],
             ("REQUIRE_SMB_SIGNING=1\n", "DISABLE_SMB_ENCRYPTION=1\n")),
        ):
            with self.subTest(argv=argv):
                captured: dict[str, str] = {}

                def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
                    captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

                saved = "false" if "--require-smb-signing" in argv else "true"
                result = self.run_deploy_cli(
                    ["--yes", *argv],
                    values=self.make_valid_env(TC_REQUIRE_SMB_SIGNING=saved),
                    patch_actions=True,
                    patch_upload=True,
                    upload_side_effect=fake_upload,
                )

                self.assertEqual(result.rc, 0)
                for line in expected:
                    self.assertIn(line, captured["flash_config"])

    def test_deploy_help_lists_security_flags_and_refuses_contradictions(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(SystemExit) as raised:
            deploy.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        for flag in ("--require-smb-signing", "--require-smb-encryption", "--disable-smb-encryption"):
            self.assertIn(flag, stdout.getvalue())
        self.assertNotIn("signing-and-encryption", stdout.getvalue())
        for argv in (
            ["--disable-smb-encryption", "--no-force-disable-smb-signing-and-encryption"],
            ["--force-disable-smb-signing-and-encryption", "--no-disable-smb-encryption"],
            ["--require-smb-signing", "--no-require-smb-signing"],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as raised:
                deploy.main(argv)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("not allowed with argument", stderr.getvalue())

    def test_deploy_rejects_any_protocol_with_smb_encryption(self) -> None:
        with redirect_stderr(io.StringIO()):
            result = self.run_deploy_cli(
                ["--yes", "--any-protocol", "--require-smb-encryption"],
                raises=SystemExit,
            )
        self.assertEqual(result.exception.code, 2)

    def test_deploy_uses_configured_netatalk_metadata(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--yes"],
            values=self.make_valid_env(TC_FRUIT_METADATA_NETATALK="true"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("FRUIT_METADATA_NETATALK=1\n", captured["flash_config"])

    def test_deploy_vfs_aio_fork_args_override_config(self) -> None:
        captured: list[str] = []

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            if _plan.uploads != [_plan.config_upload]:
                return
            captured.append(source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text())

        enabled = self.run_deploy_cli(
            ["--yes", "--enable-vfs-aio-fork"],
            values=self.make_valid_env(TC_VFS_AIO_FORK_DISABLED="true"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )
        disabled = self.run_deploy_cli(
            ["--yes", "--disable-vfs-aio-fork"],
            values=self.make_valid_env(TC_VFS_AIO_FORK_DISABLED="false"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(enabled.rc, 0)
        self.assertEqual(disabled.rc, 0)
        self.assertIn("VFS_AIO_FORK_ENABLED=1\n", captured[0])
        self.assertIn("VFS_AIO_FORK_ENABLED=0\n", captured[1])

    def test_deploy_preserves_configured_debug_logging_without_arg(self) -> None:
        captured: dict[str, str] = {}

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            captured["flash_config"] = source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text()

        result = self.run_deploy_cli(
            ["--yes"],
            values=self.make_valid_env(TC_DEBUG_LOGGING="true"),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("SMBD_DEBUG_LOGGING=1\n", captured["flash_config"])
        self.assertIn("MDNS_DEBUG_LOGGING=1\n", captured["flash_config"])

    def test_deploy_profile_boolean_override_pairs_enable_and_disable_values(self) -> None:
        captured: list[str] = []

        def fake_upload(_plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            if _plan.uploads != [_plan.config_upload]:
                return
            captured.append(source_resolver[GENERATED_FLASH_CONFIG_SOURCE].read_text())

        enabled = self.run_deploy_cli(
            [
                "--yes",
                "--internal-share-use-disk-root",
                "--smb-browse-compatibility",
                "--netatalk",
                "--debug-logging",
            ],
            values=self.make_valid_env(
                TC_INTERNAL_SHARE_USE_DISK_ROOT="false",
                TC_SMB_BROWSE_COMPATIBILITY="false",
                TC_FRUIT_METADATA_NETATALK="false",
                TC_DEBUG_LOGGING="false",
            ),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )
        disabled = self.run_deploy_cli(
            [
                "--yes",
                "--no-internal-share-use-disk-root",
                "--no-smb-browse-compatibility",
                "--no-netatalk",
                "--no-debug-logging",
            ],
            values=self.make_valid_env(
                TC_INTERNAL_SHARE_USE_DISK_ROOT="true",
                TC_SMB_BROWSE_COMPATIBILITY="true",
                TC_FRUIT_METADATA_NETATALK="true",
                TC_DEBUG_LOGGING="true",
            ),
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=fake_upload,
        )

        self.assertEqual(enabled.rc, 0)
        self.assertEqual(disabled.rc, 0)
        for line in (
            "INTERNAL_SHARE_USE_DISK_ROOT=1\n",
            "SMB_BROWSE_COMPATIBILITY=1\n",
            "FRUIT_METADATA_NETATALK=1\n",
            "SMBD_DEBUG_LOGGING=1\n",
        ):
            self.assertIn(line, captured[0])
        for line in (
            "INTERNAL_SHARE_USE_DISK_ROOT=0\n",
            "SMB_BROWSE_COMPATIBILITY=0\n",
            "FRUIT_METADATA_NETATALK=0\n",
            "SMBD_DEBUG_LOGGING=0\n",
        ):
            self.assertIn(line, captured[1])

    def test_deploy_dry_run_no_wait_json_outputs_request_only_plan(self) -> None:
        result = self.run_deploy_cli(["--dry-run", "--json", "--no-wait"], values=self.make_valid_env())
        self.assertEqual(result.rc, 0)
        payload = json.loads(result.text)
        self.assertTrue(payload["reboot_required"])
        self.assertFalse(payload["wait_after_reboot"])
        self.assertEqual(payload["reboot_request"]["follow_up"], ["return_after_reboot_request"])
        self.assertEqual(payload["activation_actions"], [])
        self.assertEqual(payload["post_deploy_checks"], [])

    def test_deploy_netbsd4_dry_run_no_wait_json_outputs_request_only_plan(self) -> None:
        result = self.run_deploy_cli(
            ["--dry-run", "--json", "--no-wait"],
            artifacts=[("smbd-netbsd4le", True, "ok")],
            compatibility=self.make_supported_netbsd4_compatibility(),
        )
        self.assertEqual(result.rc, 0)
        payload = json.loads(result.text)
        self.assertEqual(payload["startup_mode"], DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE)
        self.assertTrue(payload["reboot_required"])
        self.assertFalse(payload["wait_after_reboot"])
        self.assertEqual(payload["reboot_request"]["follow_up"], ["return_after_reboot_request"])
        self.assertEqual(payload["activation_actions"], [])
        self.assertEqual(payload["post_deploy_checks"], [])

    def test_deploy_rejects_removed_install_nbns_flag(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                deploy.main(["--install-nbns", "--dry-run"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("unrecognized arguments: --install-nbns", stderr.getvalue())

    def test_deploy_exits_when_mast_volumes_are_not_writable(self) -> None:
        volumes = (self._mast_volume("dk2"),)
        result = self.run_deploy_cli(
            ["--yes"],
            mast_volumes=volumes,
            payload_home_selection=PayloadHomeSelection(
                None, (PayloadCandidateCheck(volumes[0], VolumeMountResult(True, "use_volume_rcs=0 mounted=yes"), False),),
            ),
            patch_actions=True,
            patch_upload=True,
            raises=SystemExit,
        )

        self.assertEqual(
            str(result.exception),
            "Deploy could not write to any deployable HFS volume.\nMaSt found 1 deployable HFS volume(s).\n\n"
            "Next steps:\n"
            "  1. Wake or remount the disk.\n"
            "  2. Check available free space.\n"
            "  3. Run `tcapsule deploy` again.",
        )
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()
        telemetry_error = self.telemetry_payload("deploy_finished")["error"]
        self.assertIn("stage=select_payload_home", telemetry_error)
        self.assertIn("mast_volume_count=1", telemetry_error)
        self.assertIn("mast_candidates=[{disk:wd0,part:dk2", telemetry_error)
        self.assertIn("mast_candidate_checks=[{disk:wd0,part:dk2", telemetry_error)
        self.assertIn("mounted:true", telemetry_error)
        self.assertIn("writable:false", telemetry_error)

    def test_deploy_says_not_mounted_when_no_mast_volume_could_be_mounted(self) -> None:
        # MaSt lists the volume but diskd never mounted it: "could not write"
        # would send the user to check free space for a disk that is asleep.
        volumes = (self._mast_volume("dk2"),)
        check = PayloadCandidateCheck(volumes[0], VolumeMountResult(False, "use_volume_rcs=1,1 mounted=no"), None)
        result = self.run_deploy_cli(
            ["--yes"],
            mast_volumes=volumes,
            payload_home_selection=PayloadHomeSelection(None, (check,)),
            patch_actions=True,
            patch_upload=True,
            raises=SystemExit,
        )

        self.assertEqual(
            str(result.exception),
            "No deployable HFS volume was mounted, and the device did not mount one when asked.\n"
            "MaSt found 1 deployable HFS volume(s).\n\n"
            "Next steps:\n"
            "  1. Wait a minute, then run `tcapsule deploy` again.\n"
            # The volume MaSt lists did not mount when asked: it may hold the
            # backups, so no wipe (only an Apple layout MaSt lists nothing of
            # gets one, at stage read_mast).
            "  2. If the disk still does not mount, try restarting the device.",
        )
        result.mocks.run_remote_actions.assert_not_called()
        telemetry_error = self.telemetry_payload("deploy_finished")["error"]
        self.assertIn("mounted:false", telemetry_error)
        self.assertIn("mount:use_volume_rcs=1,1 mounted=no", telemetry_error)

    def test_deploy_says_the_device_did_not_confirm_a_volume_that_is_mounted(self) -> None:
        # diskd refused the claim, but the volume is mounted: "none of them
        # was mounted" would be wrong, and deploy must still not use it.
        volumes = (self._mast_volume("dk2"),)
        check = PayloadCandidateCheck(volumes[0], VolumeMountResult(False, "use_volume_rcs=1,1 mounted=yes"), None)
        result = self.run_deploy_cli(
            ["--yes"],
            mast_volumes=volumes,
            payload_home_selection=PayloadHomeSelection(None, (check,)),
            patch_actions=True,
            patch_upload=True,
            raises=SystemExit,
        )

        self.assertEqual(
            str(result.exception),
            "A volume is mounted, but the device would not keep it mounted for TimeCapsuleSMB, so it could be "
            "unmounted during deploy.\nMaSt found 1 deployable HFS volume(s).\n\n"
            "Next steps:\n"
            "  1. Wait a minute, then run `tcapsule deploy` again.\n"
            "  2. Restart the device if this keeps happening.",
        )
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()
        telemetry_error = self.telemetry_payload("deploy_finished")["error"]
        self.assertIn("mounted:false", telemetry_error)
        self.assertIn("mount:use_volume_rcs=1,1 mounted=yes", telemetry_error)

    def test_deploy_exits_when_mast_discovery_never_finds_disks(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            mast_volumes=(),
            mast_discovery=disk_lists.list_of(attempts=10),
            patch_actions=True,
            patch_upload=True,
            raises=SystemExit,
            disk_evidence={"remote_kernel_disknames": "md0 dk0"},
        )

        self.assertEqual(
            str(result.exception),
            "No internal disk was detected.\nAfter 10 MaSt queries spaced 3 seconds apart.\n\n"
            "Next steps:\n"
            "  1. Unplug the device, wait 10 seconds and plug it back in.\n"
            "  2. Wait 2 minutes for the device to start up, then run `tcapsule deploy`.\n"
            "  3. If the disk is still not detected, check that it is connected and seated.",
        )
        result.mocks.wait_for_mast_volumes_conn.assert_called_once()
        result.mocks.select_payload_home_with_diagnostics_conn.assert_not_called()
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()
        telemetry_error = self.telemetry_payload("deploy_finished")["error"]
        self.assertIn("stage=read_mast", telemetry_error)
        self.assertIn("mast_read_attempts=10", telemetry_error)
        self.assertIn("mast_volume_count=0", telemetry_error)
        self.assertIn("mast_candidates=[]", telemetry_error)
        self.assertIn(f"mast_acp_output_chars={len(disk_lists.mast_text())}", telemetry_error)
        self.assertIn("mast_acp_output=<?xml", telemetry_error)
        self.assertIn("mast_disk_inventory=[]", telemetry_error)
        # Whether the kernel saw the disk the list lacks.
        self.assertIn("remote_kernel_disknames=md0 dk0", telemetry_error)

    def test_deploy_exits_when_mast_finds_disk_without_hfs_partition(self) -> None:
        fat_disk = {
            "deviceName": "wd0", "name": "Seagate Expansion HDD", "size": 8_000_000_000_000, "builtin": True,
            "partitions": [{"deviceName": "dk2", "name": "PS3FAT", "format": "msdos"}],
        }
        # gpt finds the FAT partition MaSt listed, and no Apple HFS one.
        verdict = GptVerdict("foreign", ("fat32",))
        with mock.patch("timecapsulesmb.services.deploy.read_gpt_verdict_conn", return_value=verdict) as gpt:
            result = self.run_deploy_cli(
                ["--yes"],
                mast_volumes=(),
                mast_discovery=disk_lists.list_of(fat_disk),
                patch_actions=True,
                patch_upload=True,
                raises=SystemExit,
            )

        self.assertEqual(gpt.call_args.args[1], "wd0")
        self.assertEqual(
            str(result.exception),
            "A disk was found, but no valid HFS partition was detected. This disk is formatted as FAT32.\n\n"
            "Next steps:\n"
            "  1. Try running `tcapsule deploy` again in a few minutes.\n"
            "  2. If it still fails, restart the device and try again after the disk spins up.\n"
            "  3. If it is the internal disk and it holds nothing you need, use `tcapsule wipe-internal-disk`. It deletes "
            "everything on the internal disk and formats it for the device.\n"
            "  4. Run `tcapsule deploy` again after the wipe.",
        )
        result.mocks.wait_for_mast_volumes_conn.assert_called_once()
        result.mocks.select_payload_home_with_diagnostics_conn.assert_not_called()
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()
        telemetry_error = self.telemetry_payload("deploy_finished")["error"]
        self.assertIn("stage=read_mast", telemetry_error)
        self.assertIn("mast_read_attempts=1", telemetry_error)
        self.assertIn("mast_volume_count=0", telemetry_error)
        self.assertIn("mast_disk_inventory=[{disk:wd0", telemetry_error)
        self.assertIn("format:msdos", telemetry_error)
        self.assertIn("name:PS3FAT", telemetry_error)
        self.assertIn("size:8000000000000", telemetry_error)

    def test_deploy_on_a_device_without_an_internal_disk_says_to_erase_the_usb_disk_on_a_mac(self) -> None:
        # A USB disk with no usable volume, on an AirPort Extreme or a Time
        # Capsule that lists no internal disk: wipe-internal-disk refuses both,
        # so the steps say to erase the disk on a Mac, after trying to get a
        # Time Capsule's own disk back. An internal disk keeps the wipe.
        def mast(builtin):
            return disk_lists.list_of(disk_lists.listed_disk("sd0", builtin, None, ""))
        supported = self.make_supported_compatibility()
        extreme = replace(supported, syap_candidates=("120",), model_candidates=("AirPort7,120",))
        extreme_values = self.make_valid_env(TC_AIRPORT_SYAP="120", TC_MDNS_DEVICE_MODEL="AirPort7,120")
        cases = (
            (GptVerdict("foreign", ("apfs",)),
             "  1. Try running `tcapsule deploy` again in a few minutes.\n"
             "  2. If it still fails, restart the device and try again after the disk spins up.\n"),
            (GptVerdict("apple_hfs"),
             "  1. Wait a minute, then run `tcapsule deploy` again.\n"
             "  2. If the disk still does not mount, try restarting the device.\n"),
        )
        power_cycle = (
            "  1. Unplug the device, wait 10 seconds and plug it back in.\n"
            "  2. Wait 2 minutes for the device to start up, then run `tcapsule deploy`.\n"
            "  3. If the disk is still not detected, check that it is connected and seated.\n"
        )
        for verdict, extreme_steps in cases:
            with self.subTest(verdict=verdict.kind):
                for device in ({"values": extreme_values, "compatibility": extreme}, {}):
                    with mock.patch("timecapsulesmb.services.deploy.read_gpt_verdict_conn", return_value=verdict):
                        result = self.run_deploy_cli(
                            ["--yes"], **device, mast_volumes=(), mast_discovery=mast(False), patch_actions=True,
                            patch_upload=True, raises=SystemExit, disk_evidence={"remote_kernel_disknames": "sd0"},
                        )
                    text = str(result.exception)
                    first_steps, number = (extreme_steps, 3) if device else (power_cycle, 4)
                    self.assertTrue(text.endswith(
                        "Next steps:\n" + first_steps
                        + f"  {number}. If the USB disk holds nothing you need, erase it on a Mac in Disk Utility as "
                        "Mac OS Extended (Journaled). This deletes everything on it.\n"
                        f"  {number + 1}. Connect it to the device, then run `tcapsule deploy`."
                    ), text)
                    self.assertNotIn("wipe", text)
                    self.assertEqual(text.startswith("No internal disk was detected."), not device)
                    result.mocks.upload_deployment_payload.assert_not_called()

                with mock.patch("timecapsulesmb.services.deploy.read_gpt_verdict_conn", return_value=verdict):
                    result = self.run_deploy_cli(
                        ["--yes"], mast_volumes=(), mast_discovery=mast(True),
                        patch_actions=True, patch_upload=True, raises=SystemExit,
                    )
                self.assertIn("`tcapsule wipe-internal-disk`", str(result.exception))
                self.assertNotIn("erase it on a Mac", str(result.exception))

    def test_deploy_rejects_removed_no_reboot_before_remote_access(self) -> None:
        with mock.patch("timecapsulesmb.cli.deploy.load_env_config") as config:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                deploy.main(["--no-reboot"])
        self.assertEqual(error.exception.code, 2)
        config.assert_not_called()

    def test_deploy_no_wait_requests_reboot_without_wait_or_runtime_verify(self) -> None:
        result = self.run_deploy_cli(
            ["--yes", "--no-wait"],
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            patch_actions=True,
            patch_upload=True,
            verify_runtime=AssertionError("deploy --no-wait should not verify runtime"),
        )

        self.assertEqual(result.rc, 0)
        self.assertEqual(result.mocks.device.calls.count("request"), 1)
        self.assertEqual(result.mocks.device.calls, ["request"])
        result.mocks.verify_managed_runtime.assert_not_called()
        self.assertEqual(result.mocks.run_remote_actions.call_count, 7)
        self.assertIn("Requesting reboot...", result.text)
        self.assertIn("Reboot requested; not waiting for the device to go down or come back.", result.text)
        self.assertIn("Post-reboot runtime verification skipped.", result.text)
        finished = self.telemetry_payload("deploy_finished")
        self.assertTrue(finished["reboot_was_attempted"])
        self.assertFalse(finished["device_came_back_after_reboot"])

    def test_deploy_netbsd4_no_wait_requests_reboot_without_activation(self) -> None:
        result = self.run_deploy_cli(
            ["--yes", "--no-wait"],
            values=self.make_valid_env(TC_PAYLOAD_DIR_NAME="samba4"),
            artifacts=[("smbd-netbsd4le", True, "ok")],
            compatibility=self.make_supported_netbsd4_compatibility(),
            patch_actions=True,
            patch_upload=True,
            verify_runtime=AssertionError("deploy --no-wait should not verify runtime"),
        )

        self.assertEqual(result.rc, 0)
        self.assertEqual(result.mocks.device.calls.count("request"), 1)
        self.assertEqual(result.mocks.device.calls, ["request"])
        result.mocks.verify_managed_runtime.assert_not_called()
        self.assertEqual(result.mocks.run_remote_actions.call_count, 7)
        self.assertNotIn("Activating deployed runtime after reboot.", result.text)
        self.assertNotIn("NetBSD 4 activation completed.", result.text)
        self.assertIn("Post-reboot runtime verification skipped.", result.text)

    def test_deploy_payload_verification_failure_aborts_before_reboot(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            patch_actions=True,
            patch_upload=True,
            payload_verification=PayloadVerificationResult(False, "missing smbd"),
            raises=SystemExit,
        )

        self.assertEqual(
            str(result.exception),
            "The installed files could not be verified on the disk.\n"
            "managed payload verification failed at /Volumes/dk2/.samba4: missing smbd\n\n"
            "Next steps:\n"
            "  1. Wake the disk, then try again.\n"
            "  2. If it keeps failing, run `tcapsule fsck`.",
        )
        self.assertNotIn("request", result.mocks.device.calls)
        result.mocks.verify_payload_home_conn.assert_called_once()
        result.mocks.flush_remote_filesystem_writes.assert_called_once()
        telemetry_error = self.telemetry_payload("deploy_finished")["error"]
        self.assertIn("stage=verify_payload_upload", telemetry_error)
        self.assertIn("managed payload verification failed", telemetry_error)

    def test_deploy_sync_that_times_out_never_reaches_the_reboot(self) -> None:
        # The disk is the one thing a sync can fail on, and a failing disk shows
        # up as a timeout. Failing the payload sync (the second) must also keep
        # the config and the boot hook off Flash.
        for failing_sync, stage, flash_written in ((2, "flush_payload_upload", False),
                                                   (3, "flush_boot_hook", True)):
            with self.subTest(stage=stage):
                timeout = SshCommandTimeout("Timed out waiting for ssh command to finish: /bin/sync")
                result = self.run_deploy_cli(
                    ["--yes"],
                    patch_actions=True,
                    patch_upload=True,
                    flush_side_effect=[None] * (failing_sync - 1) + [timeout],
                    raises=SystemExit,
                )

                self.assertNotIn("request", result.mocks.device.calls)
                self.assertEqual(result.mocks.flush_remote_filesystem_writes.call_count, failing_sync)
                written = {
                    transfer.destination
                    for upload in result.mocks.upload_deployment_payload.call_args_list
                    for transfer in upload.args[0].uploads
                }
                self.assertEqual("/mnt/Flash/tcapsulesmb.conf" in written, flash_written)
                self.assertEqual("/mnt/Flash/rc.local" in written, flash_written)
                finished = self.telemetry_payload("deploy_finished")
                self.assertEqual(finished["result"], "failure")
                self.assertIn(f"stage={stage}", finished["error"])

    def test_deploy_declined_confirmation_returns_before_mutation(self) -> None:
        result = self.run_deploy_cli(
            [],
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            patch_actions=True,
            patch_upload=True,
            input_side_effect=["n"],
        )

        self.assertEqual(result.rc, 0)
        self.assertIn("Deployment cancelled.", result.text)
        self.assertNotIn("request", result.mocks.device.calls)
        result.mocks.verify_payload_home_conn.assert_not_called()
        result.mocks.flush_remote_filesystem_writes.assert_not_called()
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()

    def test_deploy_on_a_failing_disk_warns_and_stops_unless_told_to_go_on(self) -> None:
        # Asked once the payload volume is chosen, which decides whose errors
        # matter, and before anything changes; no is the default.
        errors = ("NetBSD IAL (ERROR)  [0 0] device error occured",)
        prompts: list[str] = []
        with mock.patch("timecapsulesmb.device.disk_errors.read_disk_errors_conn", return_value=errors), \
                mock.patch("timecapsulesmb.device.disk_errors.read_disk_inventory_conn", return_value=None):
            result = self.run_deploy_cli(
                [],
                artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
                patch_actions=True,
                patch_upload=True,
                input_side_effect=lambda prompt="": prompts.append(prompt) or "",
            )

        self.assertEqual(result.rc, 0)
        self.assertEqual(prompts, ["Install anyway? [y/N]: "])
        self.assertIn("Deployment cancelled.", result.text)
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()
        self.assertNotIn("request", result.mocks.device.calls)
        # What the warning was based on: kernel errors, and MaSt did not
        # answer, so it named no disk and did not suggest Wipe Internal Disk.
        finished = self.telemetry_payload("deploy_finished")
        self.assertEqual(
            {key: finished[key] for key in ("disk_failing_warned", "disk_failing_cause",
                                            "disk_failing_disk", "disk_failing_wipe_suggested")},
            {"disk_failing_warned": True, "disk_failing_cause": "disk_failing",
             "disk_failing_disk": "unknown", "disk_failing_wipe_suggested": False},
        )
        self.assertNotIn("wipe-internal-disk", result.text)

    def deploy_onto(self, *disks, argv=(), answers=(), broken=(), errors=(), verdict="blank", installed_on="dk2", **kwargs):
        """`tcapsule deploy` on a device listing `disks`; `answers` for its
        prompts in turn. Returns the result, the prompts and stderr."""
        from timecapsulesmb.device.wipe import GptVerdict

        self._payload_copies.return_value = PayloadCopies(disk_lists.UUIDS[installed_on])
        prompts: list[str] = []
        left = iter(answers)
        stderr = io.StringIO()
        with mock.patch("timecapsulesmb.device.disk_errors.read_disk_errors_conn", return_value=errors), \
                mock.patch("timecapsulesmb.device.disk_errors.read_disk_inventory_conn",
                           return_value=disk_lists.read_of(*disks).disks), \
                mock.patch("timecapsulesmb.services.deploy.read_gpt_verdict_conn", return_value=GptVerdict(verdict)), \
                mock.patch("timecapsulesmb.device.disk_state.read_gpt_verdict_conn", return_value=GptVerdict(verdict)), \
                redirect_stderr(stderr):
            result = self.run_deploy_cli(
                list(argv), mast_discovery=disk_lists.list_of(*disks),
                select_payload_home_side_effect=disk_lists.first_that_works(broken),
                patch_actions=True, patch_upload=True,
                input_side_effect=lambda prompt="": prompts.append(prompt) or next(left), **kwargs)
        return result, prompts, stderr.getvalue()

    USB_PROMPT = "Install on the USB disk? [y/N]: "
    FAILING_PROMPT = "Install anyway? [y/N]: "

    def test_deploy_asks_before_it_uses_a_usb_disk_and_no_changes_nothing(self) -> None:
        from tests.disk_lists import INTERNAL_BLANK, USB

        for answer in ("", "n"):
            with self.subTest(answer=answer):
                result, prompts, stderr = self.deploy_onto(INTERNAL_BLANK, USB, answers=[answer])
                self.assertEqual(result.rc, 0)
                self.assertEqual(prompts, [self.USB_PROMPT])
                self.assertIn("Warning: The device's internal disk has no volume TimeCapsuleSMB can use.", stderr)
                self.assertIn("wipe-internal-disk", stderr)
                self.assertIn("Install on the USB disk “Backups” instead?", stderr)
                self.assertIn("Deployment cancelled.", result.text)
                result.mocks.run_remote_actions.assert_not_called()
                result.mocks.upload_deployment_payload.assert_not_called()
                finished = self.telemetry_payload("deploy_finished")
                self.assertEqual((finished["usb_question"], finished["payload_disk"], finished["internal_disk_state"]),
                                 ("declined", "usb", "blank"))

    def test_deploy_goes_to_the_usb_disk_on_a_yes_or_with_yes_given(self) -> None:
        from tests.disk_lists import USB

        # The reboot's own question comes after it.
        result, prompts, _stderr = self.deploy_onto(USB, answers=["y", "n"])
        self.assertEqual(prompts[0], self.USB_PROMPT)
        self.assertEqual(len(prompts), 2)
        self.assertIn("Using payload directory /Volumes/dk5/.samba4.", result.text)

        result, prompts, stderr = self.deploy_onto(USB, argv=["--yes"])
        self.assertEqual((result.rc, prompts), (0, []))
        self.assertIn("Install on the USB disk “Backups” instead?", stderr)
        result.mocks.upload_deployment_payload.assert_called()
        self.assertEqual(self.telemetry_payload("deploy_finished")["usb_question"], "accepted")

    def test_deploy_already_on_the_usb_disk_says_so_without_asking(self) -> None:
        from tests.disk_lists import USB

        result, prompts, stderr = self.deploy_onto(USB, argv=["--yes"], installed_on="dk5")
        self.assertEqual((result.rc, prompts), (0, []))
        self.assertNotIn("instead?", stderr)
        self.assertIn("so the install uses the USB disk “Backups”.", result.text)
        self.assertEqual(self.telemetry_payload("deploy_finished")["usb_question"], "not_needed")

    def test_deploy_warns_about_a_failing_disk_once(self) -> None:
        from tests.disk_lists import INTERNAL, INTERNAL_SMART, USB

        errors, usb_errors = ("wd0a: error reading fsbn 8",), ("sd1a: error reading fsbn 8",)
        cases = (
            # name, disks, kernel errors, volumes that do not mount, the prompt, words, whether SMART is named
            ("SMART alone", (INTERNAL_SMART,), (), (), self.FAILING_PROMPT, "health check (SMART)", True),
            ("SMART and kernel errors", (INTERNAL_SMART,), errors, (), self.FAILING_PROMPT, "may be failing", False),
            ("errors on a disk not used", (INTERNAL_SMART, USB), errors, ("dk2",), self.USB_PROMPT, "instead?", True),
            ("SMART on a disk not used", (INTERNAL_SMART, USB), (), ("dk2",), self.USB_PROMPT, "instead?", True),
            # Samba goes on the internal disk, so its verdict is the one told.
            ("SMART, and a USB disk's errors", (INTERNAL_SMART, USB), usb_errors, (),
             self.FAILING_PROMPT, "health check (SMART)", True),
            ("only a USB disk's errors", (INTERNAL, USB), usb_errors, (), self.FAILING_PROMPT, usb_errors[0], False),
        )
        for name, disks, kernel, broken, expected, words, smart in cases:
            with self.subTest(name):
                result, prompts, stderr = self.deploy_onto(*disks, errors=kernel, broken=broken, answers=["y", "n"])
                self.assertEqual(prompts[:-1], [expected])
                self.assertEqual(stderr.count("Warning: "), 1)
                self.assertIn(words, stderr)
                self.assertEqual(stderr.count("(SMART)"), smart)
                result.mocks.upload_deployment_payload.assert_not_called()
                self.assertEqual("disk_failing_warned" in self.telemetry_payload("deploy_finished"),
                                 expected == self.FAILING_PROMPT)
        # Samba stays on its USB disk: that disk's errors come first, and
        # without any the user still hears about the internal one.
        for kernel, named in (((), "(SMART)"), (errors, errors[0]), (usb_errors, usb_errors[0]),
                              (errors + usb_errors, usb_errors[0]), (usb_errors + errors, usb_errors[0])):
            with self.subTest("stays on USB", kernel=kernel):
                result, prompts, stderr = self.deploy_onto(
                    INTERNAL_SMART, USB, errors=kernel, installed_on="dk5", answers=["y", "n"])
                self.assertEqual(prompts[:-1], [self.FAILING_PROMPT])
                self.assertEqual(stderr.count("Warning: "), 1)
                self.assertIn(named, stderr)
                self.assertIn("The install uses the USB disk “Backups”.", result.text)
                self.assertIn("Using payload directory /Volumes/dk5/.samba4.", result.text)
        result, prompts, _stderr = self.deploy_onto(INTERNAL_SMART, answers=[""])
        self.assertEqual((result.rc, prompts), (0, [self.FAILING_PROMPT]))
        self.assertIn("Deployment cancelled.", result.text)

    def test_a_deploy_with_no_disk_to_use_names_the_kernel_errors_that_explain_it(self) -> None:
        from tests.disk_lists import INTERNAL, USB
        from timecapsulesmb.cli.context import cli_error_code

        internal, usb = ("wd0a: error reading fsbn 8",), ("sd1a: error reading fsbn 8",)
        cases = (((), "deploy_disk_not_mounted"), (internal, "disk_failing"), (usb, "deploy_disk_not_mounted"))
        for errors, code in cases:
            with self.subTest(errors=errors):
                result, _prompts, _stderr = self.deploy_onto(
                    INTERNAL, USB, errors=errors, broken={"dk2", "dk5"}, argv=["--yes"], raises=SystemExit)
                self.assertEqual(cli_error_code(result.exception), code)
                self.assertEqual("reported errors it could not recover from" in str(result.exception.code), code == "disk_failing")
                result.mocks.upload_deployment_payload.assert_not_called()

    def test_deploys_usb_question_says_which_of_the_two_disks_logged_errors(self) -> None:
        from tests.disk_lists import INTERNAL_BLANK, USB

        internal, usb = ("wd0a: error reading fsbn 8",), ("sd1a: error reading fsbn 8",)
        for errors, internal_named, usb_named in (((), False, False), (internal, True, False), (usb, False, True),
                                                  (internal + usb, True, True)):
            with self.subTest(errors=errors):
                _result, prompts, stderr = self.deploy_onto(INTERNAL_BLANK, USB, errors=errors, answers=["y", "n"])
                # One question names both disks; the reboot's own comes next.
                self.assertEqual(prompts, [self.USB_PROMPT, mock.ANY])
                [question] = [f"Warning: {part}" for part in stderr.split("Warning: ")[1:]]
                self.assertIn("Install on the USB disk “Backups” instead?", question)
                self.assertEqual(question.startswith("Warning: The internal disk reported errors"), internal_named)
                self.assertEqual("That USB disk may be failing" in question, usb_named)

    def test_deploy_without_input_at_the_reboot_prompt_stops_before_mutation(self) -> None:
        result = self.run_deploy_cli(
            [],
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            patch_actions=True,
            patch_upload=True,
            input_side_effect=EOFError("EOF when reading a line"),
            raises=SystemExit,
        )

        message = "No answer was read for the reboot confirmation. Use `deploy --yes` to skip the prompt."
        self.assertEqual(result.exception.code, message)
        self.assertNotIn("request", result.mocks.device.calls)
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()
        payload = self.telemetry_payload("deploy_finished")
        self.assertEqual(payload["result"], "failure")
        self.assertTrue(payload["error"].startswith(message + "\nCaused by: EOF when reading a line"))

    def test_deploy_refuses_a_password_the_device_would_reject_before_asking(self) -> None:
        # SSH accepts a password right in its first 8 characters; the ACP
        # reboot would not. Refused before the prompt, nothing uploaded.
        compare = acp_password_answer(False)
        input_mock = mock.Mock(side_effect=AssertionError("deploy must not ask before the password check"))
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
            result = self.run_deploy_cli(
                [],
                artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
                patch_actions=True,
                patch_upload=True,
                input_side_effect=input_mock,
                raises=SystemExit,
            )

        self.assertIn(AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE, str(result.exception.code))
        compare.assert_called_once()
        input_mock.assert_not_called()
        self.assertNotIn("request", result.mocks.device.calls)
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()

    def test_deploy_refuses_a_broken_apple_acpd_before_asking(self) -> None:
        # The last restart never happened: this one would stop the services
        # and never restart the device either.
        input_mock = mock.Mock(side_effect=AssertionError("deploy must not ask before the ACPd check"))
        device = FakeAcpDevice()
        device.restart_verdict = lambda connection: RestartVerdict("hung")
        result = self.run_deploy_cli(
            [],
            device=device,
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            patch_actions=True,
            patch_upload=True,
            input_side_effect=input_mock,
            raises=SystemExit,
        )

        self.assertIn("Apple ACPd is broken: the device did not restart", str(result.exception.code))
        self.assertIn("Nothing was changed", str(result.exception.code))
        input_mock.assert_not_called()
        self.assertNotIn("request", result.mocks.device.calls)
        result.mocks.run_remote_actions.assert_not_called()
        result.mocks.upload_deployment_payload.assert_not_called()

    def test_deploy_whose_reboot_leaves_apple_acpd_torn_down_says_to_unplug(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            patch_actions=True,
            patch_upload=True,
            device=FakeAcpDevice(acpd_hangs=True),
            verify_runtime=self.managed_runtime_probe(True),
        )

        self.assertEqual(result.rc, 1)
        self.assertIn(f"{ACPD_STOPPED_MESSAGE} {UPDATE_STARTS_NOTE}", result.text)
        self.assertEqual(result.mocks.device.calls.count("request"), 1)
        result.mocks.verify_managed_runtime.assert_not_called()
        self.assertEqual(self.telemetry_payload("deploy_finished")["result"], "failure")

    def test_a_restart_that_never_came_back_names_activate_only_where_nothing_starts_at_boot(self) -> None:
        # Whatever ended the wait: the update is on the device.
        stopped = dict(acpd_hangs=True)
        refused_here = dict(kernel_after=10_000.0, down_read_error="[Errno 65] No route to host, without looking for the device")
        cases = (
            ("NetBSD 4 without the startup hook", "smbd-netbsd4le", self.make_supported_netbsd4_compatibility(), False,
             update_waits_note()),
            ("NetBSD 4 with the startup hook", "smbd-netbsd4le", self.make_supported_netbsd4_compatibility(), True,
             UPDATE_STARTS_NOTE),
            ("NetBSD 6", "smbd", None, False, UPDATE_STARTS_NOTE),
        )
        for (name, artifact, compatibility, autostart, note), (cause, device) in product(
            cases, ((ACPD_STOPPED_MESSAGE, stopped), ("did not let tcapsule connect to 10.0.0.2.", refused_here)),
        ):
            with self.subTest(name, cause=cause):
                result = self.run_deploy_cli(
                    ["--yes"],
                    artifacts=[(artifact, True, "ok"), ("discovery", True, "ok")],
                    compatibility=compatibility,
                    login_autostart_enabled=autostart,
                    patch_actions=True,
                    patch_upload=True,
                    device=FakeAcpDevice(**device),
                    verify_runtime=self.managed_runtime_probe(True),
                )
                self.assertEqual(result.rc, 1)
                self.assertIn(f"{cause} {note}", result.text)

    def test_deploy_reboot_timeout_returns_failure(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            patch_actions=True,
            patch_upload=True,
            device=FakeAcpDevice(reboots=False, request_error=ACPConnectionError("ACP receive failed: timed out")),
            verify_runtime=self.managed_runtime_probe(True),
        )

        self.assertEqual(result.rc, 1)
        self.assertIn("ACP reboot request failed; checking whether the device is restarting anyway...", result.text)
        self.assertIn(DEPLOY_REBOOT_NO_DOWN_MESSAGE, result.text)
        self.assertEqual(result.mocks.device.calls.count("request"), 1)
        result.mocks.verify_managed_runtime.assert_not_called()

    def test_deploy_failure_telemetry_includes_current_stage(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            patch_actions=True,
            patch_upload=True,
            upload_side_effect=RuntimeError("upload failed"),
            raises=RuntimeError,
        )

        self.assertEqual(str(result.exception), "upload failed")
        finished = self.telemetry_payload("deploy_finished")
        self.assertEqual(finished["result"], "failure")
        self.assertIn("stage=upload_xattr_migrator", finished["error"])
        self.assertIn("RuntimeError: upload failed", finished["error"])

    def test_deploy_ssh_timeout_shows_red_slow_device_guidance_and_keeps_telemetry_detail(self) -> None:
        timeout = "Timed out waiting for ssh command to finish: /bin/sh -c 'wc -c < /mnt/Flash/service'"

        def timeout_upload(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            if plan.uploads == [plan.migration_upload]:
                return
            if on_uploading is not None:
                on_uploading(next(transfer for transfer in plan.uploads if transfer.destination == "/mnt/Flash/service"))
            raise SshCommandTimeout(timeout)

        # A cabled device (no wpa_supplicant), recorded by the preflight.
        with mock.patch("timecapsulesmb.device.acpd.read_processes",
                        return_value="  107 1 15 S 0 select 0:00.32 sshd\n  190 1 15 Ia 127 select 0:01.40 ACPd\ntcapsule-ps: end"):
            result = self.run_deploy_cli(
                ["--yes"],
                patch_actions=True,
                patch_upload=True,
                upload_side_effect=timeout_upload,
                raises=SystemExit,
            )

        slow_message = ssh_timeout_slow_device_message("Time Capsule 5th generation")
        self.assertIn(f"{ANSI_RED}{slow_message}{ANSI_RESET}", str(result.exception))
        self.assertIn(timeout, str(result.exception))
        finished = self.telemetry_payload("deploy_finished")
        self.assertEqual(finished["result"], "failure")
        self.assertIn(slow_message, finished["error"])
        self.assertIn(timeout, finished["error"])
        self.assertIn("stage=upload_boot_files", finished["error"])
        self.assertNotIn(ANSI_RED, finished["error"])

    def test_deploy_payload_upload_timeout_names_the_connection_and_the_disk(self) -> None:
        timeout = "Timed out waiting for ssh command to finish: runtime probe"

        def timeout_upload(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            if plan.uploads == [plan.migration_upload]:
                return
            if on_uploading is not None:
                on_uploading(plan.uploads[0])
            raise SshUploadTimeout(timeout, bytes_on_device=4096)

        # A cabled device: no wpa_supplicant in its process list.
        with mock.patch("timecapsulesmb.device.acpd.read_processes",
                        return_value="  107 1 15 S 0 select 0:00.32 sshd\n  190 1 15 Ia 127 select 0:01.40 ACPd\ntcapsule-ps: end"):
            result = self.run_deploy_cli(
                ["--yes"],
                values=self.make_valid_env(TC_AIRPORT_SYAP="120", TC_MDNS_DEVICE_MODEL="AirPort7,120"),
                patch_actions=True,
                patch_upload=True,
                upload_side_effect=timeout_upload,
                raises=SystemExit,
            )

        self.assertIn("Copying the SMB payload timed out. A slow connection between this computer and the device can cause this, and so can a disk that is slow to respond.", str(result.exception))
        self.assertNotIn(timeout, str(result.exception))
        finished = self.telemetry_payload("deploy_finished")
        self.assertEqual(finished["result"], "failure")
        self.assertIn("Copying the SMB payload timed out. A slow connection between this computer and the device can cause this, and so can a disk that is slow to respond.", finished["error"])
        self.assertIn(f"Caused by: {timeout}", finished["error"])

    def test_each_device_situation_prints_its_own_lead_and_next_steps(self) -> None:
        # What a terminal user reads for each situation the app names: the
        # error's own sentence, never the shell's, then the card's steps.
        from timecapsulesmb.app.recovery import cli_steps
        from timecapsulesmb.device.processes import PS_LISTING_END
        from timecapsulesmb.transport.errors import SshError

        def upload_failing(text):
            def upload(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
                if plan.uploads != [plan.migration_upload]:
                    raise SshError(text)
            return upload

        stuck_smbd = f"  8115 1 8115 D 127 biowait 0:04.00 smbd\n{PS_LISTING_END}"

        def disk_stuck_at_sync(failing_sync):
            # The disk gets stuck during that sync, after the preflight looked:
            # the first runs right after the services stop, before any copy.
            synced: list[bool] = []

            def sync(_connection):
                synced.append(True)
                if len(synced) == failing_sync:
                    raise SshCommandTimeout("Timed out waiting for ssh command to finish: /bin/sync")

            def listing(_connection):
                return stuck_smbd if len(synced) >= failing_sync else PS_LISTING_END
            return {"flush": sync, "ps": listing}
        stuck_diskd = f"  204 1 204 D 572 tstile 0:03.00 diskd\n{PS_LISTING_END}"
        empty_mast = disk_lists.list_of(attempts=10)
        cases = (
            ("a process that will not stop", "manager_stop_timeout", "A service on the device is stuck",
             {"remote": SshError(stuck_stop_output().strip())}),
            # The disk filled up during the upload, after Samba was stopped.
            ("a full disk", "deploy_disk_filled_up", "The disk filled up during the install",
             {"upload": upload_failing("dd: /Volumes/dk2/.samba4/smbd: No space left on device")}),
            ("a full flash", "insufficient_flash_space", "Not enough free space on /mnt/Flash",
             {"upload": upload_failing("dd: /mnt/Flash/service: No space left on device")}),
            ("a folder the disk would not create", "deploy_disk_refused_folder", "The disk would not create",
             {"remote": SshError("mkdir: /Volumes/dk2/.samba4: Invalid argument")}),
            ("an empty MaSt behind a stuck diskd", "disk_not_responding", "A disk on the device has stopped responding",
             {"mast": empty_mast, "ps": stuck_diskd}),
            ("a sync timeout before the install behind a stuck disk", "disk_not_responding",
             "Writing out the disk before the install timed out. A disk on the device has stopped responding",
             disk_stuck_at_sync(1)),
            ("a sync timeout after the copies behind a stuck disk", "disk_not_responding",
             "The installation files could not be written out to the disk. A disk on the device has stopped responding",
             disk_stuck_at_sync(2)),
        )
        for name, code, lead, setup in cases:
            with self.subTest(name), ExitStack() as stack:
                listing = setup.get("ps")
                if listing is not None:
                    stack.enter_context(mock.patch("timecapsulesmb.device.acpd.read_processes",
                                                   **({"side_effect": listing} if callable(listing) else {"return_value": listing})))
                stack.enter_context(mock.patch("timecapsulesmb.services.deploy.run_remote_actions",
                                               side_effect=setup.get("remote")))
                result = self.run_deploy_cli(
                    ["--yes"], patch_upload=True, upload_side_effect=setup.get("upload"),
                    mast_discovery=setup.get("mast"), flush_side_effect=setup.get("flush"), raises=SystemExit,
                )
                text = str(result.exception)
                self.assertIn(lead, text)
                self.assertNotIn("dd: ", text.split("\n")[0])
                self.assertIn(cli_steps("deploy", code)[0], text)

    def test_a_full_disk_is_refused_before_anything_changes_with_its_own_steps(self) -> None:
        # The room check: the numbers once, the card's lead, then its steps.
        from timecapsulesmb.app.recovery import cli_steps
        from timecapsulesmb.deploy.migration import MigrationInventory
        from timecapsulesmb.device.storage import VolumeSpace

        with ExitStack() as stack:
            self._payload_disk.return_value = VolumeSpace(available_bytes=0, freed_bytes=0)
            stack.enter_context(mock.patch("timecapsulesmb.services.deploy.inventory_metadata",
                                           return_value=MigrationInventory((self._mast_volume("dk2"),), [],
                                                                           ["/Volumes/dk2/.samba4"], [], "")))
            remote = stack.enter_context(mock.patch("timecapsulesmb.services.deploy.run_remote_actions"))
            result = self.run_deploy_cli(["--yes"], patch_upload=True, raises=SystemExit)
        text = str(result.exception)
        remote.assert_not_called()
        self.assertIn("The disk does not have enough free space for the installation files. Nothing was changed.", text)
        # The numbers once, in MB: the log line, not the error again, and no
        # bytes (those are in the debug fields).
        self.assertEqual((result.text + text).count("has 0 MB free, and the install needs about"), 1)
        self.assertNotIn(" bytes", text)
        for step in cli_steps("deploy", "deploy_disk_full"):
            self.assertIn(step, text)
        self.assertEqual(self.telemetry_payload("deploy_finished")["stage"], "check_disk_space")

    def test_deploy_upload_timeout_on_a_wifi_device_names_the_link(self) -> None:
        timeout = "Timed out copying smbd to remote path /Volumes/dk2/.samba4/smbd over SSH"

        def timeout_upload(plan, *, connection, source_resolver, claims, on_uploading=None, on_uploaded=None):
            if plan.uploads == [plan.migration_upload]:
                return
            if on_uploading is not None:
                on_uploading(plan.uploads[0])
            raise SshUploadTimeout(timeout, bytes_on_device=4096)

        # The preflight's listing shows wpa_supplicant: the device joins
        # another Wi-Fi network, which the command records and reuses.
        listing = ("  107 1 15 S 0 select 0:00.32 sshd\n  190 1 15 Ia 127 select 0:01.40 ACPd\n"
                   "  381 190 15 S 6 select 0:00.14 wpa_supplicant\ntcapsule-ps: end")
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing) as read:
            result = self.run_deploy_cli(
                ["--yes"],
                values=self.make_valid_env(TC_AIRPORT_SYAP="120", TC_MDNS_DEVICE_MODEL="AirPort7,120"),
                patch_actions=True,
                patch_upload=True,
                upload_side_effect=timeout_upload,
                raises=SystemExit,
            )

        # The preflight's listing answered it: no second look at the device.
        read.assert_called_once()
        output = str(result.exception)
        # The Wi-Fi line, then deploy's own line, which says what timed out.
        self.assertIn(f"{ANSI_RED}{WIFI_LINK_SLOW_MESSAGE}{ANSI_RESET}\nCopying the SMB payload timed out.", output)
        self.assertIn("1. Restart the device, then try again", output)
        self.assertIn("2. If it times out again, connect this computer with a cable to one of the device's LAN ports",
                      output)
        self.assertNotIn("Disk Repair", output)
        self.assertNotIn("tcapsule fsck", output)
        # Telemetry keeps the error deploy raised, and the link it recorded.
        finished = self.telemetry_payload("deploy_finished")
        self.assertIn("Copying the SMB payload timed out.", finished["error"])
        self.assertIn("wifi_link_slow=true", finished["error"])
        self.assertIs(finished["wifi_client"], True)
        self.assertNotIn(ANSI_RED, finished["error"])

    def test_deploy_finished_telemetry_reports_ssh_pipe_upload_transport(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            patch_actions=True,
            patch_upload=True,
            verify_runtime=self.managed_runtime_probe(True),
        )

        self.assertEqual(result.rc, 0)
        finished = self.telemetry_payload("deploy_finished")
        self.assertEqual(finished["upload_transport"], "ssh_pipe")

    def test_deploy_finished_telemetry_reports_the_smb_settings_the_device_gets(self) -> None:
        saved = dict(TC_REQUIRE_SMB_SIGNING="true", TC_DISABLE_SMB_ENCRYPTION="true")
        for argv, expected_signing in ((["--yes"], True), (["--yes", "--no-require-smb-signing"], False)):
            with self.subTest(argv=argv):
                result = self.run_deploy_cli(
                    argv,
                    values=self.make_valid_env(**saved),
                    patch_actions=True,
                    patch_upload=True,
                    verify_runtime=self.managed_runtime_probe(True),
                )

                self.assertEqual(result.rc, 0)
                finished = self.telemetry_payload("deploy_finished")
                # Saved values count even when no flag was passed; a flag overrides them.
                self.assertEqual(finished["effective_require_smb_signing"], expected_signing)
                self.assertEqual(finished["effective_require_smb_encryption"], False)
                self.assertEqual(finished["effective_disable_smb_encryption"], True)
                self.assertEqual(finished["effective_any_protocol"], False)

    def test_deploy_netbsd4_dry_run_json_outputs_activation_plan(self) -> None:
        result = self.run_deploy_cli(
            ["--dry-run", "--json"],
            artifacts=[("smbd-netbsd4le", True, "ok")],
            compatibility=self.make_supported_netbsd4_compatibility(),
        )
        self.assertEqual(result.rc, 0)
        payload = json.loads(result.text)
        self.assertTrue(payload["reboot_required"])
        self.assertEqual(payload["startup_mode"], DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE)
        self.assertEqual(payload["reboot_request"]["strategy"], "network_acp")
        self.assertEqual(
            payload["runtime_startup"]["post_reboot_probe"],
            {
                "kind": "netbsd4_rc_local_autostart",
                "when": "before_reboot",
                "path": "/etc/rc.d/LOGIN",
                "marker": "/mnt/Flash/rc.local",
                "if_present": ["skip_post_reboot_start_actions", "verify_managed_runtime"],
                "if_missing": ["run_post_reboot_start_actions", "verify_managed_runtime"],
            },
        )
        self.assertEqual(
            [action["kind"] for action in payload["activation_actions"]],
            ["run_script"],
        )
        self.assertEqual(
            [action["args"] for action in payload["activation_actions"]],
            [["/mnt/Flash/rc.local"]],
        )
        self.assertEqual(
            [check["id"] for check in payload["post_deploy_checks"]],
            [
                "ssh_goes_down_after_reboot",
                "ssh_returns_after_reboot",
                "managed_runtime_smbd_binary_present",
                "managed_runtime_smb_conf_present",
                "active_smb_conf_passdb_ram",
                "active_smb_conf_username_map_ram",
                "active_smb_conf_xattr_tdb_persistent",
                "managed_share_volumes_mounted",
                "managed_runtime_manager_process",
                "managed_smbd_parent_process",
                "managed_smbd_bound_445",
                "managed_mdns_registrant_ready",
                "managed_mdns_settle_healthy",
                "managed_rsync_disabled",
            ],
        )

    def test_deploy_netbsd4_yes_reboots_then_runs_activation(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            values=self.make_valid_env(TC_PAYLOAD_DIR_NAME="samba4"),
            artifacts=[("smbd-netbsd4le", True, "ok")],
            compatibility=self.make_supported_netbsd4_compatibility(),
            patch_actions=True,
            patch_upload=True,
            verify_runtime=self.managed_runtime_probe(True),
        )

        self.assertEqual(result.rc, 0)
        self.assertEqual(result.mocks.run_remote_actions.call_count, 8)
        self.assertEqual(result.mocks.verify_payload_home_conn.call_count, 1)
        self.assertEqual(result.mocks.flush_remote_filesystem_writes.call_count, 3)
        self.assertEqual(result.mocks.device.calls.count("request"), 1)
        self.assertEqual(
            result.mocks.run_remote_actions.call_args_list[-1].args[1],
            [RunScriptAction("/mnt/Flash/rc.local")],
        )
        self.assertIn("Activating deployed runtime after reboot.", result.text)
        self.assertIn("NetBSD 4 activation completed.", result.text)

    def test_deploy_netbsd4_uses_transport_neutral_connection(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            values=self.make_valid_env(TC_PAYLOAD_DIR_NAME="samba4"),
            artifacts=[("smbd-netbsd4le", True, "ok")],
            compatibility=self.make_supported_netbsd4_compatibility(),
            patch_actions=True,
            patch_upload=True,
            verify_runtime=self.managed_runtime_probe(True),
        )

        self.assertEqual(result.rc, 0)
        upload_connection = result.mocks.upload_deployment_payload.call_args.kwargs["connection"]
        self.assertEqual(set(vars(upload_connection)), {"host", "password", "ssh_opts", "home"})

    def test_deploy_netbsd6_uses_transport_neutral_connection(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            patch_actions=True,
            patch_upload=True,
            verify_runtime=self.managed_runtime_probe(True),
        )

        self.assertEqual(result.rc, 0)
        upload_connection = result.mocks.upload_deployment_payload.call_args.kwargs["connection"]
        self.assertEqual(set(vars(upload_connection)), {"host", "password", "ssh_opts", "home"})

    def test_deploy_netbsd4_yes_waits_when_firmware_autostarts_runtime(self) -> None:
        result = self.run_deploy_cli(
            ["--yes"],
            values=self.make_valid_env(TC_PAYLOAD_DIR_NAME="samba4"),
            artifacts=[("smbd-netbsd4le", True, "ok")],
            compatibility=self.make_supported_netbsd4_compatibility(),
            patch_actions=True,
            patch_upload=True,
            login_autostart_enabled=True,
            verify_runtime=self.managed_runtime_probe(True),
        )

        self.assertEqual(result.rc, 0)
        self.assertEqual(result.mocks.run_remote_actions.call_count, 7)
        self.assertEqual(result.mocks.device.calls.count("request"), 1)
        result.mocks.verify_managed_runtime.assert_called_once()
        self.assertIn("NetBSD 4 firmware autostart is enabled; waiting for managed runtime.", result.text)
        self.assertIn("NetBSD 4 firmware autostart is enabled", result.text)
        self.assertNotIn("Activating deployed runtime after reboot.", result.text)
        self.assertIn("NetBSD 4 activation completed.", result.text)

    def test_deploy_rejects_unsupported_device(self) -> None:
        unsupported = DeviceCompatibility(
            os_name="Linux",
            os_release="6.8",
            arch="armv7",
            elf_endianness="unknown",
            payload_family=None,
            device_generation="unknown",
            supported=False,
            reason_code="unsupported_os",
        )
        result = self.run_deploy_cli(
            ["--dry-run"],
            values=self.make_valid_env(TC_PAYLOAD_DIR_NAME="samba4"),
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            compatibility=unsupported,
            raises=SystemExit,
        )

        self.assertIn("Linux", str(result.exception))

    def test_deploy_allow_unsupported_still_fails_without_payload_family(self) -> None:
        unsupported = DeviceCompatibility(
            os_name="Linux",
            os_release="6.8",
            arch="armv7",
            elf_endianness="unknown",
            payload_family=None,
            device_generation="unknown",
            supported=False,
            reason_code="unsupported_os",
        )
        result = self.run_deploy_cli(
            ["--dry-run", "--allow-unsupported"],
            values=self.make_valid_env(TC_PAYLOAD_DIR_NAME="samba4"),
            artifacts=[("smbd", True, "ok"), ("discovery", True, "ok")],
            compatibility=unsupported,
            raises=SystemExit,
        )

        text = str(result.exception)
        self.assertIn("Linux", text)
        self.assertIn("No deployable payload is available", text)


    def test_deploy_rejects_airport_express_even_with_allow_unsupported(self) -> None:
        # The real classification of an AirPort Express (NetBSD 4 on MIPS ar7240),
        # not a hand-built object: ARM payloads cannot run on it, so no override helps.
        express = classify_device_compatibility("NetBSD", "4.0_STABLE", "ar7240", "big")
        for argv in (["--dry-run"], ["--dry-run", "--allow-unsupported"]):
            with self.subTest(argv=argv):
                result = self.run_deploy_cli(
                    argv,
                    values=self.make_valid_env(TC_PAYLOAD_DIR_NAME="samba4"),
                    compatibility=express,
                    raises=SystemExit,
                )
                self.assertIn("ar7240 processor", str(result.exception))
                result.mocks.wait_for_mast_volumes_conn.assert_not_called()

if __name__ == "__main__":
    unittest.main()
