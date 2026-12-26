from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Optional

from timecapsulesmb.checks.doctor_debug import (
    _add_bonjour_debug_fields,
    _doctor_add_fatal_runtime_log_tails,
    _doctor_add_disk_evidence_on_failure,
)
from timecapsulesmb.checks.doctor_state import DoctorInputs, DoctorOptions, DoctorSink
from timecapsulesmb.checks.doctor_steps import (
    cannot_start_programs_result,
    _acpd_silent,
    DoctorNetworkProbe,
    _add_active_smb_conf_results,
    _add_bonjour_results,
    _doctor_check_usb_printer,
    _build_doctor_target,
    _doctor_add_bonjour_naming_info,
    _doctor_check_active_smb_conf,
    _doctor_check_admin_password,
    _doctor_report_blocked_network,
    _doctor_check_authenticated_smb,
    _doctor_check_local_smbclient,
    _doctor_check_deployed_config,
    _doctor_check_legacy_metadata,
    _doctor_check_running_migration,
    _doctor_check_deployed_version,
    _doctor_settings_state,
    _doctor_device_blocks,
    _doctor_check_device_smb,
    _doctor_check_local_network_permission,
    _doctor_read_device,
    _doctor_report_device_not_checked,
    _doctor_airport_mac,
    _doctor_check_device_compatibility,
    _doctor_check_direct_smb_port,
    _doctor_check_managed_mdns,
    _doctor_check_managed_rsync,
    _doctor_check_device_hostname,
    _doctor_check_disk_errors_after_failure,
    _doctor_check_disk_errors_under_verdict,
    _doctor_check_disk_errors_logged,
    _doctor_check_disk_health,
    _doctor_check_disk_mounting,
    _doctor_check_disk_payload,
    _doctor_check_diskd_handoff,
    _doctor_look_at_internal_disk,
    _doctor_manager_starting,
    _doctor_refresh_diskd_handoff,
    _doctor_refresh_payload_problems,
    _doctor_check_diskd_rpc,
    _doctor_check_managed_smbd,
    _doctor_check_nbns,
    _doctor_check_runtime_naming_identity,
    _doctor_check_runtime_ram_root,
    _doctor_check_ssh_login,
    _doctor_check_restart_under_way,
    _doctor_check_stuck_processes,
    _doctor_check_apple_acpd,
    _doctor_check_unshared_network,
    _doctor_report_unanswered_device,
    _doctor_probe_startup_age,
    _doctor_wait_for_startup,
    _doctor_validate_config,
)
from timecapsulesmb.checks.connection import check_ssh_login
from timecapsulesmb.checks.internal_disk import InternalDiskCheck
from timecapsulesmb.checks.models import DOMAIN_COMPUTER, CheckResult
from timecapsulesmb.checks.network import ssh_login_failure_code
from timecapsulesmb.core.smb_config import parse_active_share_names
from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.core.install import running_in_app
from timecapsulesmb.core.runtime_settings import SettingsSource
from timecapsulesmb.device.disk_errors import read_disk_inventory_conn
from timecapsulesmb.device.probe import AirportAcpReading, ManagerVerdicts
from timecapsulesmb.transport.errors import SshCannotForkError, TransportError
from timecapsulesmb.transport.ssh import SshConnection


def run_doctor_checks(
    config: AppConfig,
    *,
    repo_root: Path,
    connection: SshConnection | None = None,
    device_reading: AirportAcpReading | None = None,
    skip_ssh: bool = False,
    skip_bonjour: bool = False,
    skip_smb: bool = False,
    local_network_permission: str | None = None,
    settings_source: SettingsSource = SettingsSource.env(),
    on_result: Optional[Callable[[CheckResult], None]] = None,
    on_stage: Optional[Callable[[str, str | None], None]] = None,
    debug_fields: dict[str, object] | None = None,
) -> tuple[list[CheckResult], bool]:
    options = DoctorOptions(
        skip_ssh=skip_ssh,
        skip_bonjour=skip_bonjour,
        skip_smb=skip_smb,
    )
    inputs = DoctorInputs(
        config=config,
        repo_root=repo_root,
        connection=connection,
        options=options,
        device_reading=device_reading,
        local_network_permission=local_network_permission,
        settings_source=settings_source,
    )
    sink = DoctorSink(
        on_result=on_result,
        debug_fields=debug_fields,
        on_stage=on_stage,
    )
    try:
        _run_checks(inputs, sink)
    except SshCannotForkError as exc:
        # The device ran out of processes or memory partway, and still had none
        # when asked again (acpd.ask_twice). As at the start
        # (_doctor_check_stuck_processes), nothing more is asked of it.
        sink.add(cannot_start_programs_result(exc))
    except TransportError as exc:
        # A check that needs its answer got none. What was found before stays.
        with sink.in_section(DOMAIN_COMPUTER):
            sink.add(_no_answer_result(_build_doctor_target(inputs).connection, exc))
    return sink.results, sink.fatal()


def _run_checks(inputs: DoctorInputs, sink: DoctorSink) -> None:
    """Every check in order, into `sink`; ends early at a verdict that leaves
    the rest nothing to say, or by raising the TransportError of a read that
    got no answer."""
    options = inputs.options
    # This computer's own setup first: it decides whether anything else can run.
    with sink.in_section(DOMAIN_COMPUTER):
        config_decision = _doctor_validate_config(inputs, sink)
        _doctor_check_local_network_permission(inputs, sink)
        if config_decision.stop:
            return
        target = _build_doctor_target(inputs)
        remote = _doctor_check_ssh_login(target, options, sink, inputs.device_reading)
        # Before anything else is read from the device: it can wait minutes.
        network_reading = _doctor_read_device(inputs.device_reading, target, remote, sink)
        password_match = _doctor_check_admin_password(network_reading, target, remote, sink)
    # The device, measured on the device over SSH: its verdict does not depend
    # on the network between this computer and the device.
    _doctor_report_device_not_checked(remote, sink)
    if _doctor_check_restart_under_way(target, remote, sink).restarting:
        # Every later read would only wait on a device going down.
        return
    processes = _doctor_check_stuck_processes(target, remote, sink)
    if processes.cannot_start_programs:
        return
    acpd_decision = _doctor_check_apple_acpd(target, remote, processes, sink, network_reading)
    if acpd_decision.restarting:
        # Every later read would only wait on a device going down.
        return
    if acpd_decision.stop:
        # Kernel disk errors remain meaningful without ACPd. Its missing
        # inventory makes manager verdicts unreliable, so do not use them.
        _doctor_check_disk_errors_after_failure(target, remote, None, None, sink, samba_serving=False)
        # The manager's log shows what it could not read without ACPd.
        _doctor_add_fatal_runtime_log_tails(target, remote, sink, processes)
        return
    manager = _doctor_probe_startup_age(target, remote, sink)
    # Apple's diskd reports the disks with or without our runtime, so ahead of
    # every check that can stop on it.
    disks = _doctor_check_disk_health(target, remote, processes, sink)
    internal = InternalDiskCheck(target, sink)
    try:
        _doctor_look_at_internal_disk(internal, disks, manager, processes, sink)
        if not internal.starting:
            internal.report()

        if _doctor_check_running_migration(target, remote, sink).stop:
            return
        if _doctor_check_deployed_config(target, remote, sink).stop:
            return
        deployed = _doctor_check_deployed_version(target, remote, sink)
        if deployed.stop:
            return
        settings_state = _doctor_settings_state(inputs, deployed, sink)
        if _doctor_check_runtime_ram_root(target, remote, internal, sink).stop:
            return

        if (_doctor_check_disk_errors_under_verdict(target, remote, manager, internal, sink).stop
                or _doctor_check_disk_payload(manager, internal, sink, final=not _doctor_manager_starting(manager)).stop):
            if internal.usb_fault is not None or manager is not None and manager.unmounted_since is not None:
                _doctor_add_disk_evidence_on_failure(target, remote, sink, always=True)
            # The manager's log shows what removed the payload, such as an Erase.
            _doctor_add_fatal_runtime_log_tails(target, remote, sink, processes)
            return
        if _doctor_check_disk_mounting(manager, internal, sink).stop:
            _doctor_add_disk_evidence_on_failure(target, remote, sink, always=True)
            _doctor_add_fatal_runtime_log_tails(target, remote, sink, processes)
            return
        startup_age = manager.manager_started_seconds_ago if manager is not None else None
        verdicts = ManagerVerdicts(manager.payload_problems if manager is not None else ())
        readiness = _doctor_wait_for_startup(target, remote, sink, startup_age, verdicts)
        manager = _doctor_refresh_payload_problems(target, remote, manager, verdicts)
        manager = _doctor_refresh_diskd_handoff(target, remote, manager, sink)
        if internal.look_again:
            # A disk may have appeared, or its volume mounted, during the wait. An
            # ACPd that was silent before is not asked again.
            disks = None if _acpd_silent(sink) else read_disk_inventory_conn(target.connection)
            _doctor_look_at_internal_disk(internal, disks, manager, processes, sink, window_over=readiness.outlasted)
        if (_doctor_check_disk_errors_under_verdict(target, remote, manager, internal, sink).stop
                or _doctor_check_disk_payload(manager, internal, sink).stop):
            if internal.usb_fault is not None:
                _doctor_add_disk_evidence_on_failure(target, remote, sink, always=True)
            _doctor_add_fatal_runtime_log_tails(target, remote, sink, processes)
            return
        _doctor_check_diskd_handoff(manager, sink)
        internal.report()
        _doctor_check_legacy_metadata(target, remote, internal.disks, sink)

        naming = _doctor_check_runtime_naming_identity(target, remote, sink)
        probed_mac = _doctor_check_device_compatibility(target, remote, sink)
        _doctor_check_device_hostname(target, remote, sink)
        smbd_serving = _doctor_check_managed_smbd(target, remote, sink, readiness.smbd, manager)
        native_nbns, bonjour_registered, link_plan = _doctor_check_managed_mdns(target, remote, sink, readiness.mdns)
        _doctor_check_managed_rsync(target, remote, sink, manager, internal, readiness.rsync)
        _doctor_check_diskd_rpc(target, remote, sink)
        smb_config = _doctor_check_active_smb_conf(target, remote, sink)
        if remote.remote_checks_enabled:
            _add_active_smb_conf_results(smb_config.text, smb_config.reason, sink.add)
        device_smb = _doctor_check_device_smb(inputs, target, remote, smb_config, processes, password_match, sink)
        # Everything below checks the device from this computer over the network;
        # what the device already reported down is not counted against it.
        sink.blocked_by_device = _doctor_device_blocks(smbd_serving, native_nbns, bonjour_registered)
        with sink.in_section(DOMAIN_COMPUTER):
            _doctor_check_local_smbclient(inputs, sink)
            if remote.device_unreachable:
                _doctor_report_unanswered_device(inputs, target, sink)
            elif sink.local_network_blocked and running_in_app():
                _doctor_report_blocked_network(target, sink)
            elif not _doctor_check_unshared_network(remote, link_plan, sink):
                network = DoctorNetworkProbe(target, remote, sink.debug_fields)
                bonjour_result = _add_bonjour_results(
                    inputs.config,
                    naming.identity,
                    skip_bonjour=inputs.options.skip_bonjour,
                    active_share_names=parse_active_share_names(smb_config.text or ""),
                    add_result=sink.add,
                    network=network,
                    airport_mac=_doctor_airport_mac(inputs, probed_mac),
                    afp=settings_state.afp,
                )
                direct_smb = _doctor_check_direct_smb_port(target, remote, bonjour_result.addresses, sink)
                _add_bonjour_debug_fields(
                    sink.debug_fields,
                    bonjour_debug_needed=bonjour_result.debug_needed,
                    bonjour_expected_debug=bonjour_result.expected_debug,
                    bonjour_discovery_debug=bonjour_result.discovery_debug,
                )
                if bonjour_result.adisk_recheck is not None and sink.debug_fields is not None:
                    sink.debug_fields["adisk_recheck"] = bonjour_result.adisk_recheck
                _doctor_add_bonjour_naming_info(bonjour_result, sink)
                _doctor_check_usb_printer(target, remote, bonjour_result, sink, network)
                _doctor_check_nbns(target, remote, smb_config, naming, direct_smb, sink, native_nbns, network)
                _doctor_check_authenticated_smb(
                    inputs, target, remote, smb_config, naming, bonjour_result, direct_smb, processes, device_smb, sink,
                )
        _doctor_add_disk_evidence_on_failure(target, remote, sink)
        _doctor_check_disk_errors_after_failure(
            target, remote, manager, internal, sink, samba_serving=smbd_serving is True)
        _doctor_check_disk_errors_logged(target, remote, sink)
        _doctor_add_fatal_runtime_log_tails(target, remote, sink, processes)
    finally:
        # Once, wherever the checks above ended.
        internal.report()
        logged = internal.logged_errors_result()
        if logged is not None:
            sink.add(logged)


def _no_answer_result(connection: SshConnection, exc: TransportError) -> CheckResult:
    """What the SSH login says now; the failed command's own error when the
    login works."""
    login = check_ssh_login(connection)
    if login.status == "FAIL":
        return login
    return CheckResult("FAIL", f"SSH command failed for {connection.host}: {exc}", {"code": ssh_login_failure_code(exc)})
