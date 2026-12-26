from __future__ import annotations

import argparse
from typing import Optional

from timecapsulesmb.cli.context import CommandContext
from timecapsulesmb.cli.runtime import (
    add_boolean_override_arguments,
    add_config_argument,
    add_no_input_argument,
    confirm,
    confirm_despite_failing_disk,
    confirm_usb_disk,
    no_input_enabled,
    print_json,
)
from timecapsulesmb.core.config import (
    airport_family_display_name_from_identity,
    effective_smb_security,
)
from timecapsulesmb.core.paths import resolve_app_paths
from timecapsulesmb.identity import ensure_install_id, load_install_identity
from timecapsulesmb.device.disk_errors import disk_failing_fields, read_disk_failing_evidence_conn
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.telemetry import TelemetryClient
from timecapsulesmb.cli.util import color_green
from timecapsulesmb.services.deploy import (
    DEFAULT_APPLE_MOUNT_WAIT_SECONDS,
    DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE,
    RSYNC_ENABLED_WARNING,
    DeployArtifactValidationError,
    DeployCompletionMessages,
    DeployOptions,
    DeployRuntimeConfig,
    complete_deployment_after_upload,
    deployment_plan_to_jsonable,
    format_deployment_plan,
    payload_family_description,
    pre_upload_action_message,
    prepare_deploy_preflight,
    prepare_deployment_plan,
    uploaded_file_message,
    upload_and_verify_deployment_payload,
)
from timecapsulesmb.services.context import message_with_exception_cause
from timecapsulesmb.services.payload_disk import picked_disk_evidence
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.services.runtime import load_env_config


def _target_family_display_name(target) -> str:
    probe = target.probe_state.probe_result if target.probe_state is not None else None
    return airport_family_display_name_from_identity(
        model=None if probe is None else probe.airport_model,
        syap=None if probe is None else probe.airport_syap,
)


def fail_device_error(command_context: CommandContext, exc: DeviceError) -> None:
    command_context.fail_with_error(message_with_exception_cause(str(exc), exc))


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError("must be an integer") from e
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return parsed


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deploy the checked-in Samba 4 payload to an AirPort storage device.",
        usage="%(prog)s [options]",
    )
    add_config_argument(parser)
    parser.add_argument(
        "--no-wait",
        action="store_true",
        help="Request reboot and return without waiting for SSH or runtime verification",
    )
    parser.add_argument("--yes", action="store_true", help="Answer yes to every question, such as installing to a USB disk and the reboot")
    add_no_input_argument(parser)
    parser.add_argument("--dry-run", action="store_true", help="Print actions without making changes")
    parser.add_argument("--json", action="store_true", help="Output the dry-run deployment plan as JSON")
    parser.add_argument("--allow-unsupported", action="store_true", help="Proceed even if the detected device is not currently supported")
    parser.add_argument(
        "--enable-rsync",
        action="store_true",
        help="Enable the bundled writable rsync daemon on TCP port 873",
    )
    # Public flags go before the internal-only groups below (Python 3.9
    # argparse usage formatting; see configure).
    add_boolean_override_arguments(
        parser,
        dest="require_smb_signing",
        positive_flags=("--require-smb-signing",),
        negative_flags=("--no-require-smb-signing",),
        help="Require every SMB client to sign its traffic, for this deploy only",
    )
    add_boolean_override_arguments(
        parser,
        dest="require_smb_encryption",
        positive_flags=("--require-smb-encryption",),
        negative_flags=("--no-require-smb-encryption",),
        help="Require encrypted SMB3 connections, for this deploy only",
    )
    add_boolean_override_arguments(
        parser,
        dest="disable_smb_encryption",
        positive_flags=("--disable-smb-encryption",),
        negative_flags=("--no-disable-smb-encryption",),
        help="Turn off SMB encryption, so no client can use it, for this deploy only",
        hidden_positive_flags=("--force-disable-smb-signing-and-encryption",),
        hidden_negative_flags=("--no-force-disable-smb-signing-and-encryption",),
    )
    add_boolean_override_arguments(
        parser,
        dest="internal_share_use_disk_root",
        positive_flags=("--internal-share-use-disk-root",),
        negative_flags=("--no-internal-share-use-disk-root",),
    )
    add_boolean_override_arguments(
        parser,
        dest="smb_browse_compatibility",
        positive_flags=("--smb-browse-compatibility",),
        negative_flags=("--no-smb-browse-compatibility",),
    )
    add_boolean_override_arguments(
        parser,
        dest="mdns_advertise_afp",
        positive_flags=("--mdns-advertise-afp",),
        negative_flags=("--no-mdns-advertise-afp",),
    )
    add_boolean_override_arguments(
        parser,
        dest="any_protocol",
        positive_flags=("--any-protocol",),
        negative_flags=("--no-any-protocol",),
    )
    add_boolean_override_arguments(
        parser,
        dest="vfs_aio_fork_enabled",
        positive_flags=("--enable-vfs-aio-fork",),
        negative_flags=("--disable-vfs-aio-fork",),
    )
    add_boolean_override_arguments(
        parser,
        dest="fruit_metadata_netatalk",
        positive_flags=("--netatalk",),
        negative_flags=("--no-netatalk",),
    )
    add_boolean_override_arguments(
        parser,
        dest="debug_logging",
        positive_flags=("--debug-logging",),
        negative_flags=("--no-debug-logging",),
    )
    parser.add_argument(
        "--mount-wait",
        type=_non_negative_int,
        default=DEFAULT_APPLE_MOUNT_WAIT_SECONDS,
        metavar="SECONDS",
        help=f"Seconds for each deployment-time diskd.useVolume mount guard attempt to wait (default: {DEFAULT_APPLE_MOUNT_WAIT_SECONDS})",
    )
    args = parser.parse_args(argv)

    if args.json and not args.dry_run:
        parser.error("--json currently requires --dry-run")

    rsync_enabled = bool(args.enable_rsync)
    mdns_advertise_afp = args.mdns_advertise_afp
    any_protocol = args.any_protocol
    vfs_aio_fork_enabled = args.vfs_aio_fork_enabled
    require_smb_signing = args.require_smb_signing
    require_smb_encryption = args.require_smb_encryption
    disable_smb_encryption = args.disable_smb_encryption
    deploy_options = DeployOptions(
        dry_run=args.dry_run,
        no_wait=args.no_wait,
        rsync_enabled=rsync_enabled,
        mount_wait_seconds=args.mount_wait,
        allow_unsupported=args.allow_unsupported,
    )
    no_wait = deploy_options.no_wait
    ensure_install_id()
    app_paths = resolve_app_paths(config_path=args.config)
    telemetry_enabled = load_install_identity().telemetry_enabled
    config = load_env_config(env_path=args.config)
    try:
        effective_smb_security(
            config,
            any_protocol=any_protocol,
            require_smb_encryption=require_smb_encryption,
            disable_smb_encryption=disable_smb_encryption,
        )
    except ValueError as exc:
        parser.error(str(exc))
    telemetry = TelemetryClient.from_config(config)
    with CommandContext(telemetry, "deploy", "deploy_started", "deploy_finished", config=config, args=args) as command_context:
        command_context.update_fields(
            rsync_enabled=rsync_enabled,
            reboot_was_attempted=False,
            device_came_back_after_reboot=False,
        )
        if no_input_enabled(args) and not args.yes and not args.dry_run:
            command_context.set_stage("noninteractive_confirmation")
            message = (
                "Running `deploy` with reboot in non-interactive mode requires `--yes` "
                "to approve the reboot."
            )
            print(message)
            command_context.fail_with_error(message)
            return 1
        command_context.set_stage("resolve_managed_target")
        if not args.json:
            print("Resolving deployment target...", flush=True)
        target = command_context.resolve_validated_managed_target(profile="deploy", include_probe=True)
        connection = target.connection

        if not args.json:
            print("Validating local artifacts...", flush=True)
        if not args.json:
            print("Checking device compatibility...", flush=True)
        try:
            preflight = prepare_deploy_preflight(
                connection,
                target,
                app_paths.distribution_root,
                deploy_options,
                callbacks=command_context.to_operation_callbacks(),
                device_reading=command_context.reading_at(connection),
            )
        except DeployArtifactValidationError as exc:
            raise SystemExit(str(exc)) from exc
        except DeviceError as exc:
            fail_device_error(command_context, exc)
            raise SystemExit(str(exc)) from exc
        payload_context = preflight.payload_context
        payload_family = preflight.payload_family
        startup_mode = preflight.startup_mode
        if not args.json:
            print(f"Using {payload_family_description(payload_family)} payload.", flush=True)

        # Before the pick, which can fail on the disk that logged the errors;
        # what to warn about depends on the disk picked.
        disk_errors = None if args.dry_run else read_disk_failing_evidence_conn(
            connection, update_fields=command_context.update_fields)
        if not args.dry_run and not args.json:
            print("Finding payload volume...", flush=True)
        try:
            prepared_plan = prepare_deployment_plan(
                connection,
                app_paths.distribution_root,
                payload_context,
                dry_run=args.dry_run,
                payload_dir_name=deploy_options.payload_dir_name,
                mount_wait_seconds=deploy_options.mount_wait_seconds,
                callbacks=command_context.to_operation_callbacks(),
                artifacts=preflight.artifacts,
                wait_after_reboot=not no_wait,
                rsync_enabled=deploy_options.rsync_enabled,
                disk_errors=disk_errors,
            )
        except DeviceError as exc:
            fail_device_error(command_context, exc)
            raise SystemExit(str(exc)) from exc
        payload_home = prepared_plan.payload_home
        plan = prepared_plan.plan
        disk = prepared_plan.disk
        disk_failing = picked_disk_evidence(
            connection, disk, disk_errors, update_fields=command_context.update_fields)
        if disk.needs_question:
            # The question names a failing disk itself, either of the two.
            if disk_failing is not None:
                command_context.update_fields(**disk_failing_fields(disk_failing, "install"))
            if not confirm_usb_disk(
                    disk.question(usb_errors=disk_failing is not None, client="cli"), yes=args.yes, command="deploy"):
                print("Deployment cancelled.", flush=True)
                command_context.update_fields(usb_question="declined")
                command_context.cancel_with_error("Cancelled by user at the USB disk question.")
                return 0
            command_context.update_fields(usb_question="accepted")
        else:
            if disk.summary is not None:
                command_context.to_operation_callbacks().message(disk.summary)
            if confirm_despite_failing_disk(
                disk_failing, "install", yes=args.yes, command="deploy", update_fields=command_context.update_fields,
            ) is False:
                print("Deployment cancelled.", flush=True)
                command_context.cancel_with_error("Cancelled by user at the failing-disk warning.")
                return 0
        if not args.dry_run and not args.json:
            print(f"Using payload directory {payload_home.payload_dir}.", flush=True)
        # A deploy without --enable-rsync turns rsync off, so each one that
        # turns it on says what that exposes: before the reboot prompt, and
        # with --yes or --dry-run too.
        if deploy_options.rsync_enabled and not args.json:
            print(RSYNC_ENABLED_WARNING, flush=True)

        if args.dry_run:
            if args.json:
                print_json(deployment_plan_to_jsonable(plan))
            else:
                print(format_deployment_plan(plan))
            command_context.succeed()
            return 0

        if plan.reboot_required and not args.yes:
            device_name = _target_family_display_name(target)
            if startup_mode == DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE:
                if no_wait:
                    prompt = (
                        f"This will request a reboot of the {device_name} and return without "
                        "post-reboot Samba activation or verification. Continue?"
                    )
                else:
                    prompt = f"This will reboot the {device_name}, then activate Samba after SSH returns. Continue?"
            elif no_wait:
                prompt = f"This will request a reboot of the {device_name} and return without waiting for verification. Continue?"
            else:
                prompt = f"This will reboot the {device_name} now. Continue?"
            proceed = confirm(
                prompt,
                default=True,
                noninteractive_message="No answer was read for the reboot confirmation. Use `deploy --yes` to skip the prompt.",
            )
            if not proceed:
                print("Deployment cancelled.", flush=True)
                command_context.cancel_with_error("Cancelled by user before installation.")
                return 0

        print("Deleting old deployed files...", flush=True)
        print("Stopping existing runtime...", flush=True)

        def report_pre_upload_action(action, _index: int, _total: int) -> None:
            message = pre_upload_action_message(action)
            if message is not None:
                print(message, flush=True)

        def report_uploaded_file(transfer) -> None:
            message = uploaded_file_message(transfer)
            if message is not None:
                print(message, flush=True)

        try:
            upload_and_verify_deployment_payload(
                command_context.config or config,
                connection=connection,
                prepared_plan=prepared_plan,
                runtime_config=DeployRuntimeConfig(
                    telemetry_enabled=telemetry_enabled,
                    rsync_enabled=deploy_options.rsync_enabled,
                    debug_logging=args.debug_logging,
                    internal_share_use_disk_root=args.internal_share_use_disk_root,
                    smb_browse_compatibility=args.smb_browse_compatibility,
                    mdns_advertise_afp=mdns_advertise_afp,
                    any_protocol=any_protocol,
                    require_smb_signing=require_smb_signing,
                    require_smb_encryption=require_smb_encryption,
                    disable_smb_encryption=disable_smb_encryption,
                    fruit_metadata_netatalk=args.fruit_metadata_netatalk,
                    vfs_aio_fork_enabled=vfs_aio_fork_enabled,
                ),
                callbacks=command_context.to_operation_callbacks(),
                on_pre_upload_action_done=report_pre_upload_action,
                on_before_upload=lambda: print("Uploading deployment payload...", flush=True),
                on_after_upload=lambda: print("Upload phase complete.", flush=True),
                on_uploaded=report_uploaded_file,
                on_before_post_upload_actions=lambda: print("Applying file permissions...", flush=True),
                on_before_verify=lambda: print("Verifying uploaded payload...", flush=True),
                on_before_flush=lambda: print("Flushing payload to disk...", flush=True),
            )
        except DeviceError as exc:
            fail_device_error(command_context, exc)
            raise SystemExit(str(exc)) from exc

        print("Verified uploaded payload.", flush=True)
        print(f"Deployed Samba payload to {plan.payload_dir}", flush=True)
        print("Updated /mnt/Flash boot files.", flush=True)

        try:
            completion = complete_deployment_after_upload(
                connection,
                prepared_plan,
                no_wait=no_wait,
                callbacks=command_context.to_operation_callbacks(),
                messages=DeployCompletionMessages(
                    netbsd4_heading="Waiting for NetBSD 4 device activation, this can take a few minutes for Samba to start up...",
                    reboot_request_message="Requesting reboot...",
                    reboot_runtime_wait_message="Waiting for managed runtime to finish starting...",
                    reboot_heading="Wait for device to finish loading; it can take a few minutes for Samba to start up...",
                ),
            )
        except RebootFlowError as exc:
            print(command_context.with_next_steps(str(exc), exc))
            command_context.fail_with_error(str(exc))
            return 1
        except DeviceError as exc:
            print(command_context.with_next_steps(str(exc), exc))
            fail_device_error(command_context, exc)
            return 1

        if completion.message:
            print(completion.message)
        if completion.reboot_requested and not completion.waited:
            print("Reboot requested; not waiting for the device to go down or come back.")
            print("Post-reboot runtime verification skipped.")
        print(color_green("Deploy Finished."))
        command_context.succeed()
        return 0
    return 1
