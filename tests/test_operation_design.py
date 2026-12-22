"""Command-level invariants across transports, prompts and boot boundaries."""
from __future__ import annotations

import errno
import io
import socket
import subprocess
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from timecapsulesmb.app.confirmations import AppConfirmationRequired
from timecapsulesmb.app.ops.configure import require_enable_ssh_confirmation
from timecapsulesmb.app.recovery import recovery_for
from timecapsulesmb.checks import connection as machine
from timecapsulesmb.checks.connection import SshAnswer, Verdict, ssh_answer
from timecapsulesmb.checks.home import HomeNetwork, Observation
from timecapsulesmb.core.error_codes import unplug_may_help
from timecapsulesmb.core.install import this_computer
from timecapsulesmb.device import probe
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.integrations import acp
from timecapsulesmb.services import home_wait, reboot, runtime, set_ssh
from timecapsulesmb.services.acp_ssh import enable_ssh_with_port_preflight
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.runtime_verification import verify_managed_runtime_ready
from timecapsulesmb.transport import deadline, ssh
from timecapsulesmb.transport.errors import SshCommandTimeout, SshNetworkError
from timecapsulesmb.transport.local import tcp_connect_error
from timecapsulesmb.transport.ssh import SshConnection
from tests.reboot_support import DEVICE_AIRPORT_MAC, FakeAcpDevice, RecordingCallbacks, acp_reading
from tests.test_home import AT_HOME, DEVICE, ELSEWHERE, LOOKS_LIKE_HOME, OFFLINE


def test_refused_in_the_name_is_not_a_port_refusal():
    error = SshNetworkError("ssh: connect to host refused.local port 22: Operation timed out")
    assert ssh_answer(probe.SshCommandProbeResult(False, "timeout", error=error)) is SshAnswer.NONE


@pytest.mark.parametrize("ssh,control", [(DEVICE, "fe80::1%en0"), ("fe80::1%en0", DEVICE)])
def test_disable_uses_the_right_peer_for_each_protocol(ssh, control):
    home = HomeNetwork(airport_mac=DEVICE_AIRPORT_MAC)
    connection = SshConnection("root@office.local", "pw", "", home=home)
    device = FakeAcpDevice(ssh_up_after_boot=None)
    original = device.get_properties

    def read(*args, **kwargs):
        reply = acp.Properties(original(*args, **kwargs))
        reply.peer = control
        return reply

    # The winner may return while the other address is still in flight.
    # Submit the fake itself so neither worker outlives a socket patch.
    def connect(_family, _kind, _proto, address, timeout):
        assert timeout > 0
        return None if address[0] == ssh.partition("%")[0] else "timed out"

    answers = [(socket.AF_INET, 1, 6, "", (DEVICE, 22)), (socket.AF_INET6, 1, 6, "", ("fe80::1", 22, 0, 4))]
    with patch.object(socket, "getaddrinfo", return_value=answers), patch("timecapsulesmb.transport.local._connect_error", connect), \
            patch.object(socket, "if_indextoname", return_value="en0"), patch.object(set_ssh, "tcp_connect_error", return_value=None):
        initial = set_ssh.probe_set_ssh_status(connection.host)
    device.get_properties = read
    request = Mock(wraps=device.reboot)
    device.reboot = request
    with device.patched(), patch.object(set_ssh.storage_service, "require_no_in_memory_volumes"), \
            patch.object(set_ssh, "disable_ssh_over_ssh") as remove:
        result = set_ssh.disable_set_ssh(connection, initial=initial, no_wait=False)
    assert remove.call_args.args[0].host == "root@" + ssh
    assert request.call_args.args[0] == control
    assert connection.host == "root@office.local" and result.host == "office.local"


def test_enable_checks_the_same_action_after_the_prompt():
    answers = iter(["Connection refused", None])

    def connect(_host, port, *_args):
        return next(answers) if port == 22 else None

    with patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
            patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=connect), \
            patch("timecapsulesmb.services.acp_ssh.set_dbug") as change:
        result = enable_ssh_with_port_preflight(DEVICE, "pw", before_enable=lambda *_: None)
    assert result.already_on
    change.assert_not_called()


def test_an_approval_covers_only_what_it_was_given_for():
    def approve(silent, **replay):
        with pytest.raises(AppConfirmationRequired) as ask:
            require_enable_ssh_confirmation(replay, host=DEVICE, unanswered=silent, airport_mac=DEVICE_AIRPORT_MAC)
        return ask.value.confirmation

    warned, plain = approve(True), approve(False)
    # Told that SSH may be on: a refusal is what they hoped for.
    require_enable_ssh_confirmation({"confirmation_id": warned.confirmation_id}, host=DEVICE, airport_mac=DEVICE_AIRPORT_MAC)
    # Not told, or another device: the question that fits is asked, never an error.
    assert approve(True, confirmation_id=plain.confirmation_id) == warned
    with pytest.raises(AppConfirmationRequired) as other:
        require_enable_ssh_confirmation({"confirmation_id": warned.confirmation_id}, host=DEVICE, airport_mac="02:00:00:00:00:09")
    assert other.value.confirmation.confirmation_id not in (warned.confirmation_id, plain.confirmation_id)


def test_accepted_setting_and_rejected_restart_are_independent():
    device = FakeAcpDevice(ssh_open=False, request_error=acp.ACPAuthError("rejected"))
    callbacks = OperationCallbacks()
    with device.patched(), patch("timecapsulesmb.checks.connection.tcp_connect_error",
                                 side_effect=lambda _, port, *_a: "Connection refused" if port == 22 else None), \
            patch("timecapsulesmb.services.acp_ssh.set_dbug") as write, pytest.raises(reboot.RebootFlowError) as failure:
        set_ssh.enable_set_ssh(SshConnection("root@" + DEVICE, "pw", ""), callbacks=callbacks,
                               initial=set_ssh.SetSshStatusResult(DEVICE, True, False), no_wait=False)
    write.assert_called_once()
    assert (callbacks.work.setting, callbacks.work.restart) == ("accepted", "rejected")
    assert "SSH setting was changed" in str(failure.value)
    assert device.calls.count("request") == 1


class ClosedCheckDevice(FakeAcpDevice):
    """One whose SSH stays off after its restart. `later` changes it, or this
    computer, from the first look at port 22 on: called with the seconds since."""

    looked_at = None
    acp_error = None
    uptime_override = None

    def __init__(self, later, **kwargs):
        super().__init__(ssh_up_after_boot=None, **kwargs)
        self.later = later

    def since_look(self):
        if self.looked_at is None and "tcp 22" in self.calls:
            self.looked_at = self.now
        if self.looked_at is not None:
            self.later(self, self.now - self.looked_at)

    def acp_connect_error(self, host):
        self.since_look()
        return self.acp_error if self.acp_error not in (None, "no reply") else super().acp_connect_error(host)

    def get_property_int(self, *args, **kwargs):
        uptime = super().get_property_int(*args, **kwargs)
        if self.acp_error == "no reply":
            raise acp.ACPConnectionError("ACP receive failed: timed out")
        return uptime if self.uptime_override is None else self.uptime_override

    def turn_off(self, **kwargs):
        # The program ssh meets the same port 22.
        with self.patched(), patch.object(machine, "ask_ssh", lambda *_: (SshAnswer.REFUSED, "refused")), \
                patch("timecapsulesmb.checks.home.sleep_offset", lambda: self.slept), \
                patch.object(reboot, "sleep_offset", lambda: self.slept):
            reboot.reboot_device(DEVICE, "pw", wait=True, expect_ssh=False, **kwargs)


def test_disable_discards_refusal_during_a_second_boot():
    def restarts_again(device, seconds):
        device.uptime_override = int(8 + seconds)

    device = ClosedCheckDevice(restarts_again)
    device.turn_off()
    assert 52 <= device.now - device.looked_at <= 60


@pytest.mark.parametrize("acp_error", ["no reply", "timed out", "[Errno 61] Connection refused"])
def test_ssh_that_refuses_beside_a_silent_acpd_is_not_said_to_be_silent(acp_error):
    def goes_silent(device, _seconds):
        device.acp_error = acp_error

    with pytest.raises(reboot.RebootFlowError) as failure:
        ClosedCheckDevice(goes_silent).turn_off()
    text = str(failure.value)
    assert failure.value.result == "ssh_not_checked"
    assert failure.value.code == ("device_unreachable" if "refused" in acp_error else "acpd_broken")
    assert text.startswith(reboot.SSH_NOT_CHECKED_MESSAGE)
    assert "SSH port does not" not in text and "AirPort ACP answers" not in text and "is turned off" not in text
    if "refused" not in acp_error:
        assert "its AirPort service does not" in text


def test_ssh_that_refuses_on_a_boot_too_new_to_tell_says_that_it_restarted_again():
    def restarts_late(device, seconds):
        device.acp_error = "timed out" if seconds < 50 else None
        device.uptime_override = int(seconds - 45)

    with pytest.raises(reboot.RebootFlowError) as failure:
        ClosedCheckDevice(restarts_late).turn_off()
    assert (failure.value.code, failure.value.result) == ("reboot_not_finished", "ssh_not_checked")
    assert "restarted again during the check" in str(failure.value)


def test_acpd_back_at_the_very_end_of_the_check_confirms_that_ssh_is_off():
    def silent_for(device, seconds):
        device.acp_error = "timed out" if seconds < reboot.SSH_CLOSED_CHECK_TIMEOUT_SECONDS else None

    ClosedCheckDevice(silent_for).turn_off()


@pytest.mark.parametrize("opens,acp_error", [(True, None), (False, None), (False, "timed out")])
def test_ssh_is_looked_at_once_more_after_a_nap_at_the_end_of_the_wait(opens, acp_error):
    # It opens while this Mac sleeps through the wait's last look.
    device = FakeAcpDevice(ssh_open=False, ssh_up_after_boot=None)
    connect, first = device.tcp_connect_error, []

    def port_22(*args, **kwargs):
        first.append(device.now)
        if device.now - first[0] >= reboot.REBOOT_SSH_TIMEOUT_SECONDS - reboot.REBOOT_POLL_SECONDS and not device.slept:
            device.pause_host_clock(30)
            if acp_error:
                device.acp_connect_error = lambda _host: acp_error
            if opens:
                device.ssh_up_after_boot = 0.0
                return "timed out"
        return connect(*args, **kwargs)

    device.tcp_connect_error = port_22
    with device.patched(), patch("timecapsulesmb.checks.home.sleep_offset", lambda: device.slept), \
            patch.object(reboot, "sleep_offset", lambda: device.slept):
        if opens:
            reboot.reboot_to_enable_ssh(DEVICE, "pw", wait=True)
        else:
            with pytest.raises(reboot.RebootFlowError) as failure:
                reboot.reboot_to_enable_ssh(DEVICE, "pw", wait=True)
            assert failure.value.code == "ssh_closed_after_restart"
    assert device.slept == 30


def test_a_mac_asleep_at_the_end_of_the_check_says_so():
    def naps(device, seconds):
        if seconds:
            device.pause_host_clock(30)
        else:
            device.acp_error = "timed out"

    with pytest.raises(reboot.RebootFlowError) as failure:
        ClosedCheckDevice(naps).turn_off()
    assert (failure.value.code, failure.value.result) == ("restart_not_checked", "ssh_not_checked")
    assert "was asleep while the device was being checked" in str(failure.value)


@pytest.mark.parametrize("matches", [True, False])
def test_identity_read_can_resume_a_wait_on_a_replacement_router(matches):
    home = HomeNetwork(airport_mac=DEVICE_AIRPORT_MAC)
    with patch("timecapsulesmb.checks.home.read_network_place", return_value=AT_HOME):
        home.confirm(DEVICE)
    wait = home_wait.HomeWait(DEVICE, home, 60, OperationCallbacks(), "test", password="pw")
    reply = {"waMA": bytes.fromhex("020000000001" if matches else "020000000002")}
    with patch("timecapsulesmb.checks.home.read_network_place", return_value=LOOKS_LIKE_HOME), \
            patch.object(acp, "get_properties", return_value=reply) as identity:
        assert (wait.away() is None) == matches
        identity.assert_called_once()
    assert home.before == (LOOKS_LIKE_HOME if matches else AT_HOME)


DISK_ERRORS = ("wd0a: error reading fsbn 1234 of 1234-1235 (wd0 bn 1234; cn 1 tn 2 sn 3), retrying",) * 6


def start_state(_connection=None):
    return probe.ManagerStartupAgeProbeResult(5.0, "ok", started_monotonic_s=1, now_monotonic_ms=6000, acpd_running=True, acpd_pids=(1,))


def verify(connection=None, *, timeout_seconds=240, read_start_state=start_state, **kwargs):
    kwargs = {"read_disk_errors": lambda _c: None, "read_processes": lambda _c: "", "read_runtime_logs": lambda _c: {}, **kwargs}
    with patch("timecapsulesmb.services.runtime_verification.recheck_cached_adisk"):
        return verify_managed_runtime_ready(
            connection or SshConnection("root@" + DEVICE, "pw", ""), stage="verify_runtime", timeout_seconds=timeout_seconds,
            heading="Checking", failure_message="Samba did not start.", read_start_state=read_start_state, **kwargs)


def test_checks_that_never_answer_end_in_time_and_the_disk_is_still_named():
    # The wait and its last passes used all of their time. What a user can act
    # on is read after that, first, in a minute of its own.
    started = home_wait.time.monotonic()

    def timeout(_connection, _script, **options):
        home_wait.time.sleep(deadline.cap(options["timeout"]))
        raise SshCommandTimeout("no reply")

    def errors(_connection):
        assert home_wait.time.monotonic() - started == 60 + 60
        return DISK_ERRORS

    with patch.object(probe, "time", home_wait.time), patch.object(probe, "run_ssh", side_effect=timeout), pytest.raises(DeviceError) as failure:
        verify(timeout_seconds=60, read_disk_errors=errors, read_start_state=lambda c: timeout(c, "", timeout=30),
               read_runtime_logs=probe.read_runtime_log_tails_conn)
    assert failure.value.code == "disk_failing"
    assert home_wait.time.monotonic() - started <= 60 + 60 + 60
    assert not deadline.bounded()


@pytest.mark.parametrize("fails", ["read_start_state", "read_processes", "read_runtime_logs", "read_disk_errors"])
def test_one_read_that_fails_costs_no_other(fails):
    # A listing hangs on a disk that does, which is when the others matter.
    asked = []

    def look(name, answer):
        def read(_connection):
            asked.append(name)
            if name == fails:
                raise SshCommandTimeout("Timed out waiting for ssh command to finish: ps")
            return answer
        return read

    bad = probe.ReadinessProbeResult(False, "smbd not bound", (probe.ProbeStepResult("smbd", "fail", "smbd is not bound to TCP 445"),))
    result = probe.ManagedRuntimeProbeResult(False, "smbd not bound", bad, probe.ReadinessProbeResult(True, "ready"))
    with pytest.raises(DeviceError) as failure:
        verify(probe_runtime=lambda _c, **_k: result, read_start_state=look("read_start_state", start_state()),
               read_processes=look("read_processes", ""), read_runtime_logs=look("read_runtime_logs", {}),
               read_disk_errors=look("read_disk_errors", DISK_ERRORS))
    assert set(asked) == {"read_start_state", "read_processes", "read_runtime_logs", "read_disk_errors"}
    assert failure.value.code == (None if fails == "read_disk_errors" else "disk_failing")


def test_nothing_is_read_from_another_network():
    home = HomeNetwork()
    with patch("timecapsulesmb.checks.home.read_network_place", return_value=AT_HOME):
        home.confirm(DEVICE)
    never = Mock()
    with patch("timecapsulesmb.checks.home.read_network_place", return_value=LOOKS_LIKE_HOME), pytest.raises(DeviceError) as failure:
        verify(SshConnection("root@" + DEVICE, "pw", "", home=home), read_disk_errors=never, read_processes=never,
               read_runtime_logs=never, read_start_state=never)
    assert failure.value.code == "runtime_not_answered"
    never.assert_not_called()


def test_a_ready_runtime_counts_only_on_the_device_s_network():
    # Another device with this runtime answers there, or the pass ended there.
    home, here = HomeNetwork(), [AT_HOME]
    ready = probe.ReadinessProbeResult(True, "ready")
    passes = []

    def one_pass(*_args, **_kwargs):
        passes.append(here[0])
        home_wait.time.sleep(5)
        here[0] = LOOKS_LIKE_HOME if len(passes) == 1 else AT_HOME
        return probe.ManagedRuntimeProbeResult(True, "ready", ready, ready, samba_ready=True)

    def place():
        if len(passes) == 1 and home_wait.time.monotonic() - started > 60:
            here[0] = AT_HOME
        return here[0]

    with patch("timecapsulesmb.checks.home.read_network_place", side_effect=place):
        started = home_wait.time.monotonic()
        home.confirm(DEVICE)
        with patch.object(probe, "time", home_wait.time), patch.object(probe, "probe_managed_runtime_once_conn", side_effect=one_pass), \
                patch.object(probe, "read_manager_state", return_value=None):
            assert verify(SshConnection("root@" + DEVICE, "pw", "", home=home)).ready
    assert passes == [AT_HOME, AT_HOME]


def take(seconds):
    """Work of so many seconds, which a limit cuts as it does a command."""
    left = deadline.cap(1000.0)
    home_wait.time.sleep(min(seconds, left))
    if left < seconds:
        raise deadline.Expired


# At 75 and 100 a pass ends with the last second there is, so the listing after
# it finds no time left.
@pytest.mark.parametrize("taking", [5, 25, 35, 65, 75, 100])
def test_a_complete_pass_counts_however_late(taking):
    # Slow logins: the first pass that finds the runtime ready ends past the wait.
    starting = probe.ManagedRuntimeProbeResult(
        False, "starting", probe.ReadinessProbeResult(False, "starting", (probe.ProbeStepResult("smbd", "fail", "not bound"),)),
        probe.ReadinessProbeResult(True, "ready"))
    ready = probe.ReadinessProbeResult(True, "ready")
    serving = probe.ManagedRuntimeProbeResult(True, "ready", ready, ready, samba_ready=True)
    started = home_wait.time.monotonic()

    def one_pass(*_args, **_kwargs):
        take(taking)
        return serving if home_wait.time.monotonic() - started > 236 else starting

    def listing(_connection):
        deadline.cap(None)

    with patch.object(probe, "time", home_wait.time), patch.object(probe, "probe_managed_runtime_once_conn", side_effect=one_pass), \
            patch.object(probe, "read_manager_state", side_effect=listing):
        assert verify().ready


def not_bound():
    detail = "smbd is not bound to TCP 445"
    smbd = probe.ReadinessProbeResult(False, detail, (probe.ProbeStepResult("smbd", "fail", detail),))
    return probe.ManagedRuntimeProbeResult(False, detail, smbd, probe.ReadinessProbeResult(True, "ready"))


# At all but 5 s the time runs out in the middle of a pass.
@pytest.mark.parametrize("taking", [5, 35, 45, 65])
def test_a_pass_the_time_cut_off_leaves_what_the_ones_before_it_found(taking):
    def one_pass(*_args, **_kwargs):
        take(taking)
        return not_bound()

    with patch.object(probe, "time", home_wait.time), patch.object(probe, "probe_managed_runtime_once_conn", side_effect=one_pass), \
            patch.object(probe, "read_manager_state", return_value=None), pytest.raises(DeviceError) as failure:
        verify()
    assert "smbd is not bound to TCP 445" in str(failure.value)


@pytest.mark.parametrize("ends", ["moved", "slept", "lost"])
def test_what_was_found_before_a_move_a_sleep_or_a_lost_connection_does_not_stand(ends):
    # The passes after it are cut off, so nothing takes its place.
    state = {"passes": 0, "slept": 0.0, "place": AT_HOME}

    def one_pass(*_args, **_kwargs):
        state["passes"] += 1
        if state["passes"] == 1:
            take(30)
            return not_bound()
        if state["passes"] == 2:
            take(30)
            if ends == "lost":
                raise SshNetworkError("reset")
            state["slept" if ends == "slept" else "place"] = 600.0 if ends == "slept" else LOOKS_LIKE_HOME
            return not_bound()
        take(1000)

    def where():
        here, state["place"] = state["place"], AT_HOME
        return here

    home = HomeNetwork()
    with patch("timecapsulesmb.checks.home.read_network_place", side_effect=where), \
            patch("timecapsulesmb.checks.home.sleep_offset", side_effect=lambda: state["slept"]), \
            patch.object(probe, "time", home_wait.time), patch.object(probe, "probe_managed_runtime_once_conn", side_effect=one_pass), \
            patch.object(probe, "read_manager_state", return_value=None), \
            pytest.raises((DeviceError, SshNetworkError)) as failure:
        home.confirm(DEVICE)
        verify(SshConnection("root@" + DEVICE, "pw", "", home=home))
    assert state["passes"] == 3
    assert "not bound" not in str(failure.value)


def test_a_login_during_the_checks_gets_its_own_minute():
    # Apple's sshd looks the client up in DNS, 15 s or more for each lookup.
    given, real = [], ssh.run_process

    def run(cmd, **kwargs):
        if "/bin/echo ok" not in cmd[-1]:
            return real(cmd, **kwargs)
        given.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    connection = SshConnection("root@" + DEVICE, "", "")
    with patch.object(ssh, "run_process", run):
        for left in (240.0, 45.0):
            with deadline.limit(lambda left=left: left), pytest.raises(SshCommandTimeout):
                ssh.run_ssh(connection, "/bin/echo ok", timeout=30)
    # As much as without a limit, or whatever is left of it.
    assert given == [30 + ssh.SSH_LOGIN_SECONDS, 45.0]


@pytest.mark.parametrize("taken", [0.5, 2, 4, 12])
def test_ssh_that_gets_in_verifies_a_restart_whenever_the_wait_ends(taken):
    # This program's connects to port 22 are dropped, and ssh's are not.
    for ends in range(8):
        device = FakeAcpDevice(ssh_up_after_boot=10.0)
        original = device.tcp_connect_error

        def connect(host, port, timeout=2.0, device=device, original=original):
            if not device.served_new_boot or port != 22:
                return original(host, port, timeout)
            device.sleep(timeout)
            return "timed out"

        def ask(_host, _seconds, device=device):
            left = deadline.cap(100.0)
            device.sleep(min(taken, left))
            return (SshAnswer.REACHED if taken < left else SshAnswer.NONE), ""

        device.tcp_connect_error = connect
        with device.patched(), patch.object(reboot, "REBOOT_SSH_TIMEOUT_SECONDS", 240 + ends), \
                patch.object(machine, "on_a_mac", return_value=True), patch.object(machine, "ask_ssh", ask):
            reboot.reboot_device(DEVICE, "pw", wait=True)


def test_a_mac_that_leaves_as_the_wait_ends_is_what_is_said():
    home = HomeNetwork()
    started = home_wait.time.monotonic()
    silent = machine.Diagnosis(DEVICE, Verdict.SSH_SILENT, machine.Evidence())
    with patch("timecapsulesmb.checks.home.read_network_place",
               side_effect=lambda: AT_HOME if home_wait.time.monotonic() - started < 60 else LOOKS_LIKE_HOME), \
            patch.object(reboot, "tcp_connect_error", return_value="timed out"), patch.object(reboot, "diagnose", return_value=silent):
        home.confirm(DEVICE)
        wait = home_wait.HomeWait(DEVICE, home, 60, OperationCallbacks(), "wait_for_reboot_up")
        ssh_on, found = reboot._port_22_after_restart(DEVICE, wait, expect_ssh=True)
    assert ssh_on is None and found.verdict is Verdict.OTHER_NETWORK


def dropped(device, *, taken=None, opens_again=False):
    """acp.reboot whose first connection is dropped, for as long as it was given."""
    tries = []

    def request(host, password, *, timeout, on_sending, **_kwargs):
        tries.append(timeout)
        if opens_again and len(tries) > 1:
            on_sending()
            return device.reboot(host, password, timeout=timeout)
        device.sleep(timeout if taken is None else taken)
        raise acp.ACPConnectError(f"Could not connect to ACP on {host}:5009: timed out", error="timed out")

    return tries, patch.object(acp, "reboot", side_effect=request)


def test_a_request_that_could_not_connect_says_why():
    # The connect took as long as it may. That is no reason not to look.
    device = FakeAcpDevice()
    with device.patched():
        tries, requests = dropped(device)
        # The product's own connect, which a time limit applies to.
        device.tcp_connect_error = tcp_connect_error
        with requests, patch.object(machine, "_into_a_vpn", return_value=True), patch.object(machine, "on_a_mac", return_value=True), \
                patch("timecapsulesmb.transport.local._connect_error", return_value="timed out"), \
                patch.object(machine, "ask_ssh", return_value=(SshAnswer.NONE, "")), pytest.raises(reboot.RebootFlowError) as failure:
            reboot.reboot_device(DEVICE, "pw", wait=True)
    assert len(tries) == 1
    assert "into a VPN" in str(failure.value)
    assert not unplug_may_help(failure.value)


def test_a_connection_that_works_again_is_used_whatever_finding_out_took():
    device = FakeAcpDevice()

    @deadline.outside()  # As diagnose() is.
    def slow_look(*_args, **_kwargs):
        device.sleep(40)
        return machine.Diagnosis(DEVICE, machine.Verdict.WORKS_NOW, machine.Evidence())

    with device.patched():
        tries, requests = dropped(device, opens_again=True)
        with requests, patch.object(reboot, "diagnose", slow_look):
            reboot.reboot_device(DEVICE, "pw", wait=True)
    assert len(tries) == 2
    assert tries[0] == reboot.ACP_CONNECT_TIMEOUT_SECONDS


def test_time_spent_outside_a_limit_is_not_charged_to_it():
    clock = [0.0]

    def spend(seconds):
        clock[0] += seconds

    with deadline.limit(lambda: 25 - clock[0]):
        with deadline.limit(lambda: 5 - clock[0]):
            spend(1)
            with deadline.outside():
                assert not deadline.bounded() and deadline.cap(60) == 60
                spend(10)
            assert deadline.cap(None) == 4
            spend(4)
            with pytest.raises(deadline.Expired):
                deadline.cap(None)
        # The one around it still counts all of it, and bounds any inside it.
        assert deadline.cap(None) == 10
        with deadline.limit(lambda: 100.0):
            assert deadline.cap(None) == 10


class AcpdSocket:
    """One TCP connection to an ACPd that answers a property read."""

    def __init__(self, opened, clock, *, connects=1.0, peer_gone=False, fails=None):
        self.opened, self.clock, self.connects, self.peer_gone, self.fails = opened, clock, connects, peer_gone, fails
        self.reply = io.BytesIO(acp._compose_header(command=acp.COMMAND_GETPROP) + b"".join(
            acp._compose_property_element(name, value)
            for name, value in (("syUT", 5000), ("waMA", bytes.fromhex(DEVICE_AIRPORT_MAC.replace(":", ""))))))
        self.closed = False
        opened.append(self)

    def settimeout(self, seconds):
        self.timeout = seconds

    def connect(self, address):
        self.clock[0] += self.connects
        self.address = address
        if self.fails is not None:
            raise self.fails

    def sendall(self, _data):
        pass

    def recv(self, size):
        return self.reply.read(size)

    def getpeername(self):
        if self.peer_gone:
            raise OSError(22, "Invalid argument")
        return self.address

    def close(self):
        self.closed = True


@contextmanager
def acpd_by_name(*, lookup=0.0, no_ipv6=False, fails=None, addresses=(
    (socket.AF_INET6, 1, 6, "", ("fd00::5", 5009, 0, 0)), (socket.AF_INET, 1, 6, "", (DEVICE, 5009)),
), **answers):
    """`tc.lan`, with an IPv6 and an IPv4 address and a real ACP client.
    `fails`: each family's connect error."""
    clock, opened = [0.0], []

    def getaddrinfo(*_args, **_kwargs):
        clock[0] += lookup
        return list(addresses)

    def new_socket(family, *_args):
        if no_ipv6 and family == socket.AF_INET6:
            raise OSError(97, "Address family not supported by protocol")
        return AcpdSocket(opened, clock, fails=(fails or {}).get(family), **answers)

    fake = SimpleNamespace(**{name: getattr(socket, name) for name in ("AF_INET", "AF_INET6", "SOCK_STREAM", "gaierror")},
                           getaddrinfo=getaddrinfo, socket=new_socket, create_connection=None)
    with patch.object(acp, "socket", fake), patch.object(reboot, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
            patch.object(reboot, "clock_counting_sleep", lambda: clock[0]):
        yield opened


@pytest.mark.parametrize("lookup", [0.0, 4.9, 5.1, 30.0])
def test_a_slow_name_lookup_leaves_the_device_its_time_to_answer(lookup):
    with acpd_by_name(lookup=lookup) as opened:
        uptime, _, issue = reboot._read_uptime("tc.lan", "pw", HomeNetwork())
    assert (uptime, issue) == (5000, None)
    assert [sock.closed for sock in opened] == [True]


def test_an_address_this_computer_cannot_use_leaves_the_others():
    home = HomeNetwork()
    with acpd_by_name(no_ipv6=True) as opened:
        assert reboot._read_uptime("tc.lan", "pw", home)[0] == 5000
    assert [sock.address[0] for sock in opened] == [DEVICE]
    assert home.acp_peer == DEVICE


NO_ROUTE = OSError(errno.EHOSTUNREACH, "No route to host")


@pytest.mark.parametrize("ipv6,ipv4,looked,kind", [
    # Off: nobody replied when this Mac looked for it.
    (NO_ROUTE, NO_ROUTE, True, "no_route"),
    # Turned down by this Mac, which says nothing about the device.
    (NO_ROUTE, NO_ROUTE, False, "turned_down"),
    (NO_ROUTE, NO_ROUTE, None, "no_route_unclear"),
    # Every address's error counts, not just the last one's.
    (OSError(errno.ECONNREFUSED, "Connection refused"), TimeoutError("timed out"), True, "refused+timeout"),
    (TimeoutError("timed out"), OSError(errno.ECONNREFUSED, "Connection refused"), True, "timeout+refused"),
])
@pytest.mark.parametrize("limited", [True, False])
def test_a_name_fails_with_what_each_address_said(ipv6, ipv4, looked, kind, limited):
    asked = []

    def look(address):
        asked.append(address)
        return looked

    limit = deadline.limit(lambda: 5.0) if limited else nullcontext()
    with acpd_by_name(fails={socket.AF_INET6: ipv6, socket.AF_INET: ipv4}) as opened, limit, \
            patch("timecapsulesmb.transport.local.looked_for_device", look), \
            patch("timecapsulesmb.transport.local.sys", SimpleNamespace(platform="darwin")), \
            pytest.raises(acp.ACPConnectError) as failure:
        acp.get_properties("tc.lan", "pw", ["syUT"])
    assert reboot._read_error_kind(failure.value) == kind
    # The route table is asked about an address, never about a name.
    assert asked == (["fd00::5", DEVICE] if ipv6 is NO_ROUTE else [])
    assert [sock.closed for sock in opened] == [True, True]


def test_an_address_that_never_answers_leaves_the_next_one_its_share_of_the_limit():
    with acpd_by_name(fails={socket.AF_INET6: TimeoutError("timed out")}) as opened, deadline.limit(lambda: 5.0):
        assert acp.get_properties("tc.lan", "pw", ["syUT"])
    ipv6, ipv4 = opened
    assert ipv6.timeout == 2.5 and ipv4.address == (DEVICE, 5009)


def test_a_name_that_has_no_address_says_so():
    with acpd_by_name(addresses=()), pytest.raises(acp.ACPConnectError, match="No address for ACP"):
        acp.get_properties("tc.lan", "pw", ["syUT"])
    with acpd_by_name() as opened, \
            patch.object(acp.socket, "getaddrinfo", side_effect=socket.gaierror(8, "nodename nor servname provided")), \
            pytest.raises(acp.ACPConnectError) as failure:
        acp.get_properties("tc.lan", "pw", ["syUT"])
    assert not opened and reboot._read_error_kind(failure.value) == "name_lookup_failed"


def test_a_connection_reset_right_after_the_reply_still_answered():
    home = HomeNetwork()
    with acpd_by_name(peer_gone=True) as opened:
        assert reboot._read_uptime("tc.lan", "pw", home)[0] == 5000
    # Without the peer the name is used again.
    assert home.acp_peer is None and opened[0].closed


def at(place, slept=0.0):
    return Observation(place, slept)


@pytest.mark.parametrize("before,now,saved,verdict", [
    (at(AT_HOME), at(AT_HOME), None, None),
    (at(AT_HOME), at(AT_HOME, 0.5), None, None),
    (at(AT_HOME), at(AT_HOME, 30), None, Verdict.SLEPT),
    (at(AT_HOME), at(ELSEWHERE), None, Verdict.OTHER_NETWORK),
    # It woke up elsewhere: where it is now is what helps.
    (at(AT_HOME), at(LOOKS_LIKE_HOME, 30), "aa:00:00:00:00:01", Verdict.OTHER_NETWORK),
    (at(AT_HOME), at(OFFLINE), None, Verdict.OFFLINE),
    # Another router with the same addresses, and nothing to compare it with.
    (at(AT_HOME), at(LOOKS_LIKE_HOME), None, Verdict.UNSETTLED),
    (at(LOOKS_LIKE_HOME), at(AT_HOME), "aa:00:00:00:00:01", Verdict.UNSETTLED),
    # A place that cannot be read is no move.
    (at(None), at(AT_HOME), None, None),
    (at(AT_HOME), at(None), None, None),
])
def test_what_came_between_is_said_in_one_place(before, now, saved, verdict):
    with patch.object(HomeNetwork, "observe", return_value=now), \
            patch.object(machine, "tcp_connect_error", side_effect=AssertionError("contacted the device")):
        found = machine.interrupted("root@" + DEVICE, HomeNetwork(saved), before)
        assert (found and found.verdict) is verdict
        # A read from then was not accepted, so there is always an answer.
        assert machine.interrupted(DEVICE, HomeNetwork(saved), before, refused=True) is not None
    if found is not None:
        assert found.elsewhere and not found.unplug_may_help
        assert found.message.startswith(this_computer(capitalized=True)) or "device's address is not on" in found.message


def preflight(reads, *, offsets=(), places=(AT_HOME,), home=None):
    """require_acpd_ready with a healthy device. Each read of the password
    advances this computer to the next sleep offset and place."""
    state = {"n": 0}

    def step(values, default):
        return values[min(state["n"], len(values) - 1)] if values else default

    def read(*_args, **_kwargs):
        state["n"] += 1
        return reads[min(state["n"], len(reads)) - 1]

    connection = SshConnection("root@" + DEVICE, "pw", "", home=home or HomeNetwork("aa:00:00:00:00:01"))
    with patch("timecapsulesmb.checks.home.sleep_offset", side_effect=lambda: step(offsets, 0.0)), \
            patch("timecapsulesmb.checks.home.read_network_place", side_effect=lambda: step(places, AT_HOME)), \
            patch.object(runtime, "read_admin_password", side_effect=read), patch.object(runtime, "ssh_port_error", return_value=None), \
            patch.object(runtime, "acpd_problems_and_disk_stalls", return_value=([], [])):
        try:
            runtime.require_acpd_ready(connection, OperationCallbacks())
        except DeviceError as exc:
            return state["n"], exc
    return state["n"], None


def test_a_mac_that_slept_through_a_read_reads_again():
    assert preflight([acp_reading(True)]) == (1, None)
    assert preflight([acp_reading(True)], offsets=(0.0, 40.0)) == (2, None)
    # Asleep each time: no word of an unplug, and nothing about its network.
    reads, error = preflight([acp_reading(True)], offsets=(0.0, 40.0, 80.0))
    assert reads == 2 and "was asleep" in str(error) and not unplug_may_help(error)


def test_a_mac_that_moved_during_the_checks_hears_where_it_is():
    reads, error = preflight([acp_reading(True)], places=(AT_HOME, ELSEWHERE))
    assert (reads, error.code) == (1, "device_off_network")
    assert not unplug_may_help(error)
    # Awake again, with no network yet.
    _reads, error = preflight([acp_reading(True), acp_reading(None)], offsets=(0.0, 40.0), places=(AT_HOME, AT_HOME, OFFLINE))
    assert "no network connection" in str(error) and not unplug_may_help(error)
    # Another device's answer is still another device's.
    _reads, error = preflight([acp_reading(True)], home=HomeNetwork("aa:00:00:00:00:01", airport_mac="02:00:00:00:00:77"))
    assert error.code == "device_identity_mismatch"
    # Even one that took its place while this Mac slept.
    home = HomeNetwork("aa:00:00:00:00:01", airport_mac=DEVICE_AIRPORT_MAC)
    other = replace(acp_reading(True), airport_mac="02:00:00:00:00:77")
    reads, error = preflight([acp_reading(True), other], offsets=(0.0, 40.0, 40.0), home=home)
    assert (reads, error.code) == (2, "device_identity_mismatch")


@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("leaves", ["before anything", "after the uptime", "while connecting"])
def test_a_mac_that_left_before_the_restart_is_told_so(leaves, wait):
    if leaves == "after the uptime" and not wait:
        return
    device, home, here = FakeAcpDevice(), HomeNetwork("aa:00:00:00:00:01"), [AT_HOME]
    sent = Mock()

    def leave(*_args, **_kwargs):
        here[0] = LOOKS_LIKE_HOME
        # The device is not on that network.
        device.flaky_acp_at = ((0, 1e9),)

    def request(_host, _password, *, on_sending, **_kwargs):
        if leaves == "while connecting":
            leave()
        on_sending()
        sent()

    with device.patched(), patch("timecapsulesmb.checks.home.read_network_place", side_effect=lambda: here[0]), \
            patch.object(acp, "reboot", side_effect=request), \
            patch.object(reboot, "_mark", side_effect=leave if leaves == "after the uptime" else None, return_value=None):
        home.confirm(DEVICE)
        if leaves == "before anything":
            leave()
        with pytest.raises(reboot.RebootFlowError) as failure:
            reboot.reboot_device(DEVICE, "pw", wait=wait, home=home, work_note="The files were copied.")
    sent.assert_not_called()
    # It had time to come back.
    limit = home_wait.AWAY_LIMIT_SECONDS + reboot.ASK_AGAIN_SECONDS
    assert limit - 30 <= device.now - 1000 <= limit + 10
    text = str(failure.value)
    assert text.startswith(f"The restart was not requested. {this_computer(capitalized=True)} is on a different network")
    assert "did not answer" not in text and text.splitlines()[0].endswith("The files were copied.")
    # Back to its network, then a restart: the device needs no unplugging.
    for operation in ("deploy", "fsck", "flash"):
        steps = recovery_for(operation, failure.value.code, no_unplug=not unplug_may_help(failure.value))
        assert steps["localization_key"].endswith("reboot_not_requested.no_unplug")
        assert steps["actions"][0].startswith("Connect this Mac to the device's network again")
        assert not [step for step in steps["actions"] if "nplug" in step]


class InterruptedDevice(FakeAcpDevice):
    """This computer loses its network (`where`, for `seconds`) or falls
    asleep once the restart step reaches `at`."""

    def interrupt(self, at, seconds, where=None):
        self.at, self.seconds, self.where, self.began = at, seconds, where, None

    def reached(self, step):
        if step == self.at and self.began is None:
            self.began = self.now
            if self.where is None:
                self.pause_host_clock(self.seconds)

    def gone(self):
        return self.where is not None and self.began is not None and self.now < self.began + self.seconds

    def mac_networks(self):
        return self.where if self.gone() else super().mac_networks()

    def get_properties(self, *args, **kwargs):
        reply = super().get_properties(*args, **kwargs)
        self.reached("the uptime")
        return reply

    def mark_restart(self, connection):
        self.reached("the marker")
        return super().mark_restart(connection)

    def reboot(self, host, password, *, on_sending=None, **kwargs):
        self.reached("connecting")
        return super().reboot(host, password, on_sending=on_sending, **kwargs)

    def ask(self, *, wait, recorder=None):
        home = HomeNetwork(airport_mac=DEVICE_AIRPORT_MAC)
        ssh = SshConnection("root@" + DEVICE, "pw", "", home=home)
        with self.patched(), patch("timecapsulesmb.checks.home.sleep_offset", lambda: self.slept), \
                patch.object(reboot, "sleep_offset", lambda: self.slept), \
                patch.object(reboot, "clear_release_before_restart"), patch.object(reboot, "settle_release_before_restart"):
            home.confirm(DEVICE)
            self.reached("the start")
            reboot.reboot_device(DEVICE, "pw", wait=wait, ssh=ssh,
                                 callbacks=recorder.callbacks() if recorder else None)


@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("at", ["the start", "the uptime", "the marker", "connecting"])
@pytest.mark.parametrize("seconds,where", [(5, None), (3600, None), (3, ()), (40, ()), (500, ()), (40, ("192.168.7.0/24",))])
def test_an_interruption_before_the_request_does_not_lose_the_restart(seconds, where, at, wait):
    device, recorder = InterruptedDevice(), RecordingCallbacks()
    device.interrupt(at, seconds, where)
    device.ask(wait=wait, recorder=recorder)
    assert device.calls.count("request") == 1
    if where is not None and device.began is not None:
        # Asked again only from the device's network.
        assert device.requested_at >= device.began + seconds
        # The user hears that they can help, once it lasts.
        hints = [message for message in recorder.messages if "Reconnect it; TimeCapsuleSMB keeps waiting" in message]
        assert len(hints) == (seconds > home_wait.AWAY_HINT_SECONDS)
        away = [fields["client_away"] for _, stage, fields in recorder.progress if stage == "reboot"]
        assert away == [True, False] * len(hints)


def test_the_wait_before_the_request_belongs_to_a_stage_that_is_not_cancelled():
    # Quitting the app must not leave the device without its restart.
    device, recorder = InterruptedDevice(), RecordingCallbacks()
    device.interrupt("the start", 40, ())
    stages = []
    with patch.object(home_wait.HomeWait, "until_home", autospec=True, side_effect=lambda _wait: stages.append(recorder.stages[-1])), \
            pytest.raises(reboot.RebootFlowError):
        device.ask(wait=True, recorder=recorder)
    assert stages == ["reboot"]


def test_a_mac_that_traded_the_device_s_network_for_another_during_the_reads_waits():
    # The Wi-Fi it keeps is no sign that it stayed: the device's network is
    # gone, and it joined a new one.
    device = InterruptedDevice(mac_networks_before=("10.0.0.0/24", "192.168.50.0/24"))
    device.interrupt("the first read", 40, ("192.168.50.0/24", "172.20.10.0/28"))
    read = device.get_properties

    def cut(*args, **kwargs):
        device.reached("the first read")
        if device.gone():
            raise acp.ACPConnectionError("ACP receive failed: timed out")
        return read(*args, **kwargs)

    device.get_properties = cut
    device.ask(wait=True)
    assert device.calls.count("request") == 1 and device.requested_at >= device.began + 40


@pytest.mark.parametrize("during", ["get_properties", "mark_restart"])
@pytest.mark.parametrize("times", [3, 10_000])
def test_a_mac_that_keeps_falling_asleep_is_given_up_on_only_in_the_end(during, times):
    device, naps = InterruptedDevice(), []
    step = getattr(device, during)

    def nap(*args, **kwargs):
        done = step(*args, **kwargs)
        if len(naps) < times:
            naps.append(device.now)
            device.pause_host_clock(30)
            # Nothing else ends an endless wait on a simulated clock.
            assert len(naps) < 100
        return done

    setattr(device, during, nap)
    device.interrupt("never", 0)
    if times == 3:
        device.ask(wait=True)
        assert device.calls.count("request") == 1
        return
    with pytest.raises(reboot.RebootFlowError) as failure:
        device.ask(wait=True)
    assert failure.value.code == "reboot_not_requested" and "request" not in device.calls
    assert "was asleep" in str(failure.value)
    assert reboot.ASK_AGAIN_SECONDS - 10 <= device.now - 1000 <= reboot.ASK_AGAIN_SECONDS + 30


@pytest.mark.parametrize("wait", [True, False])
def test_a_request_that_was_sent_is_never_sent_again(wait):
    device = FakeAcpDevice(request_error=acp.ACPConnectionError("ACP receive failed: timed out"),
                           mac_network_changes=((0, ()), (30, ("10.0.0.0/24",))))
    home = HomeNetwork(airport_mac=DEVICE_AIRPORT_MAC)
    with device.patched():
        home.confirm(DEVICE)
        if wait:
            reboot.reboot_device(DEVICE, "pw", wait=True, home=home)
        else:
            with pytest.raises(reboot.RebootFlowError):
                reboot.reboot_device(DEVICE, "pw", wait=False, home=home)
    assert device.calls.count("request") == 1


@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("error", [
    acp.ACPConnectionError("ACP receive failed: timed out"),
    acp.ACPConnectError("Could not connect to ACP on 10.0.0.2:5009: timed out", error="timed out"),
])
@pytest.mark.parametrize("lost", [1, 10_000])
def test_a_reply_lost_right_after_coming_back_does_not_lose_the_restart(lost, error, wait):
    device, losses = InterruptedDevice(), []
    device.interrupt("the start", 40, ())
    read = device.get_properties

    def lose(*args, **kwargs):
        if device.began is not None and not device.gone() and len(losses) < lost:
            losses.append(device.now)
            device.now += 5
            raise error
        return read(*args, **kwargs)

    device.get_properties = lose
    if lost == 1:
        device.ask(wait=wait)
        assert device.calls.count("request") == 1
        return
    with pytest.raises(reboot.RebootFlowError) as failure:
        device.ask(wait=wait)
    # What it says is about now: this computer has its network back.
    assert failure.value.code == "reboot_not_requested" and "request" not in device.calls
    assert "no network connection" not in str(failure.value)


def test_a_password_the_device_rejects_after_an_absence_is_what_is_said():
    device = InterruptedDevice()
    device.interrupt("the start", 40, ())
    read = device.get_properties

    def reject(*args, **kwargs):
        if device.began is not None and not device.gone():
            raise acp.ACPAuthError("rejected")
        return read(*args, **kwargs)

    device.get_properties = reject
    with pytest.raises(reboot.RebootFlowError) as failure:
        device.ask(wait=False)
    assert failure.value.code == "auth_failed" and "request" not in device.calls


def test_a_request_not_waited_for_still_says_that_it_got_no_answer():
    # Asked again after an absence, it is still the last thing this command does.
    device = InterruptedDevice(request_error=acp.ACPConnectionError("ACP receive failed: timed out"))
    device.interrupt("the start", 40, ())
    with pytest.raises(reboot.RebootFlowError):
        device.ask(wait=False)
    assert device.calls.count("request") == 1


def test_another_airport_at_the_address_is_not_asked_after_an_interruption():
    device = InterruptedDevice()
    device.interrupt("connecting", 5)
    read = device.get_properties
    device.get_properties = lambda *args, **kwargs: {
        **read(*args, **kwargs), **({} if device.began is None else {"waMA": bytes.fromhex("020000000077")})}
    with pytest.raises(reboot.RebootFlowError) as failure:
        device.ask(wait=False)
    assert failure.value.code == "reboot_not_requested" and "request" not in device.calls


def test_a_device_that_did_not_answer_before_the_restart_may_still_need_an_unplug():
    device = FakeAcpDevice()
    device.get_properties = Mock(side_effect=acp.ACPConnectionError("ACP receive failed: timed out"))
    with device.patched(), pytest.raises(reboot.RebootFlowError) as failure:
        reboot.reboot_device(DEVICE, "pw", wait=True)
    assert "did not answer AirPort ACP" in str(failure.value)
    assert unplug_may_help(failure.value)


REFUSED = "[Errno 61] Connection refused"


def enable(answers, asked, *, home=None, reading=None):
    """enable_ssh_with_port_preflight; port 22 gives `answers` in turn, the
    last one again, and `asked` gets each question's flag."""
    left = list(answers)

    def connect(_host, port, *_args):
        return None if port != 22 else left.pop(0) if len(left) > 1 else left[0]

    with patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), patch.object(machine, "tcp_connect_error", side_effect=connect), \
            patch.object(machine, "ask_ssh", return_value=(SshAnswer.NONE, "")), \
            patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading or acp_reading(True)), \
            patch("timecapsulesmb.services.acp_ssh.set_dbug") as write:
        try:
            enable_ssh_with_port_preflight(DEVICE, "pw", home=home, before_enable=lambda _host, silent: asked.append(silent))
        except acp.ACPError as exc:
            return write.called, exc
    return write.called, None


def test_ssh_that_goes_silent_during_the_question_is_asked_about_once_more():
    for answers, questions in (([REFUSED], [False]), ([REFUSED, "timed out"], [False, True]), (["timed out"], [True]),
                               (["timed out", REFUSED], [True])):
        asked = []
        assert enable(answers, asked) == (True, None)
        assert asked == questions


def test_a_sleep_during_the_question_does_no_harm():
    home, slept = HomeNetwork(), [0.0]
    with patch("timecapsulesmb.checks.home.sleep_offset", side_effect=lambda: slept[0]), \
            patch("timecapsulesmb.checks.home.read_network_place", return_value=AT_HOME), \
            patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
            patch.object(machine, "tcp_connect_error", side_effect=lambda _h, port, *_a: REFUSED if port == 22 else None), \
            patch("timecapsulesmb.services.acp_ssh.set_dbug") as write:
        enable_ssh_with_port_preflight(DEVICE, "pw", home=home, before_enable=lambda *_: slept.__setitem__(0, 3600.0))
    write.assert_called_once()


def test_another_airport_s_ssh_is_not_taken_for_this_one_s_after_the_question():
    home, here = HomeNetwork(), [AT_HOME]

    def connect(_host, port, *_args):
        return REFUSED if port == 22 and here[0] is AT_HOME else None

    with patch("timecapsulesmb.checks.home.read_network_place", side_effect=lambda: here[0]), \
            patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), patch.object(machine, "tcp_connect_error", side_effect=connect), \
            patch("timecapsulesmb.services.acp_ssh.set_dbug") as write, pytest.raises(acp.ACPError) as failure:
        enable_ssh_with_port_preflight(DEVICE, "pw", home=home, before_enable=lambda *_: here.__setitem__(0, LOOKS_LIKE_HOME))
    write.assert_not_called()
    assert failure.value.code == "device_off_network"


def test_an_identity_read_this_mac_stopped_does_not_blame_acpd():
    turned_down, opens = "[Errno 65] No route to host, without looking for the device", [True]

    def read(*_args, **_kwargs):
        opens[0] = False
        return acp_reading(None)

    with patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), patch("timecapsulesmb.device.probe.read_airport_acp", side_effect=read), \
            patch.object(machine, "tcp_connect_error", side_effect=lambda _h, port, *_a: turned_down if not opens[0] else REFUSED if port == 22 else None), \
            patch.object(machine, "on_a_mac", return_value=True), patch("timecapsulesmb.services.acp_ssh.set_dbug") as write, \
            pytest.raises(acp.ACPError) as failure:
        enable_ssh_with_port_preflight(DEVICE, "pw", home=HomeNetwork(airport_mac=DEVICE_AIRPORT_MAC))
    write.assert_not_called()
    assert failure.value.code in ("acp_no_route", "local_network_filtered")


def test_an_acpd_that_takes_connections_and_never_replies_is_what_is_named():
    # Its port opens, so the address, this network and macOS are all fine.
    home = HomeNetwork(airport_mac=DEVICE_AIRPORT_MAC)
    wrote, error = enable([REFUSED], [], home=home, reading=acp_reading(None))
    assert (wrote, error.code) == (False, "acp_stopped_answering")


def test_diagnostics_cannot_buy_a_new_timeout_after_readiness():
    ready = probe.ReadinessProbeResult(True, "ready")
    result = probe.ManagedRuntimeProbeResult(True, "ready", ready, ready, samba_ready=True)
    after = Mock()

    def last_read(_connection):
        home_wait.time.sleep(deadline.cap(None))
        raise SshCommandTimeout("lost after readiness")

    with patch("timecapsulesmb.services.runtime_verification.recheck_cached_adisk", after):
        checked = verify_managed_runtime_ready(
            SshConnection("root@" + DEVICE, "pw", ""), timeout_seconds=200,
            stage="verify_runtime", heading="Checking", failure_message="not ready",
            probe_runtime=Mock(return_value=result), read_start_state=last_read,
        )
    assert checked.ready
    after.assert_not_called()


def test_interrupted_manager_listings_cannot_prove_acpd_quit():
    read = probe.ReadinessProbeResult(False, "waiting")
    waiting = probe.ManagedRuntimeProbeResult(False, "waiting", read, read)
    ready = probe.ManagedRuntimeProbeResult(True, "ready", read, read, samba_ready=True)
    absent = probe.ManagerState(acpd_running=False, present=True)
    passes = [waiting, SshNetworkError("reset"), waiting, ready]
    with patch.object(probe, "probe_managed_runtime_once_conn", side_effect=passes), \
            patch.object(probe, "read_manager_state", side_effect=[absent, absent, probe.ManagerState(acpd_running=True)]):
        outcome = verify_managed_runtime_ready(
            SshConnection("root@" + DEVICE, "pw", ""), timeout_seconds=60,
            stage="verify_runtime", heading="Checking", failure_message="not ready",
        )
    assert outcome.ready


def test_cancellation_while_away_does_not_wait_ten_minutes():
    home = HomeNetwork()
    with patch("timecapsulesmb.checks.home.read_network_place", return_value=AT_HOME):
        home.confirm(DEVICE)
    started = home_wait.time.monotonic()

    def check():
        if home_wait.time.monotonic() > started:
            raise KeyboardInterrupt

    wait = home_wait.HomeWait(DEVICE, home, 60, OperationCallbacks(checkpoint=check), "verify_runtime")
    with patch("timecapsulesmb.checks.home.read_network_place", return_value=LOOKS_LIKE_HOME), pytest.raises(KeyboardInterrupt):
        wait.away()
        wait.until_home()
    assert home_wait.time.monotonic() - started == home_wait.POLL_SECONDS


def test_partial_acp_send_closes_socket_without_replay():
    sock = Mock()
    sock.sendall.side_effect = BrokenPipeError("lost during write")
    callbacks = OperationCallbacks()
    with patch.object(acp, "_open_connection", return_value=sock) as connect, pytest.raises(reboot.RebootFlowError):
        reboot.reboot_device(DEVICE, "pw", wait=False, callbacks=callbacks)
    connect.assert_called_once()
    sock.sendall.assert_called_once()
    sock.close.assert_called_once()
    assert callbacks.work.restart == "uncertain"


def test_no_restart_bytes_if_the_network_moves_during_connect():
    somewhere = [AT_HOME]
    sock = Mock()

    def connect(*args, **kwargs):
        somewhere[0] = LOOKS_LIKE_HOME
        return sock

    callbacks = OperationCallbacks()
    with patch("timecapsulesmb.checks.home.read_network_place", side_effect=lambda: somewhere[0]), \
            patch.object(acp, "_open_connection", side_effect=connect), pytest.raises(reboot.RebootFlowError):
        reboot.reboot_device(DEVICE, "pw", wait=False, callbacks=callbacks)
    sock.sendall.assert_not_called()
    sock.close.assert_called_once()
    assert callbacks.work.restart == "unsent"
