"""The processes every stop ends by name (deploy, uninstall, activate, fsck,
wipe): Samba, Apple's daemons that would take its ports, and older
releases' executables. One SSH command stops them all, after the service
runtime that would start them again."""
from __future__ import annotations

import os
import subprocess

import pytest

from tests.device_ps import FakePs, process
from timecapsulesmb.deploy.commands import (
    LEGACY_PROCESS_NAMES,
    StopProcessesAction,
    StopServiceRuntimeAction,
    render_remote_action,
)
from timecapsulesmb.deploy.planner import (
    build_deployment_plan,
    build_runtime_activation_actions,
    build_uninstall_plan,
)
from timecapsulesmb.device.processes import stop_failure
from timecapsulesmb.device.storage import PayloadHome


def deploy_actions(tmp_path):
    binary = tmp_path / 'binary'
    binary.write_bytes(b'new executable\n')
    plan = build_deployment_plan('host', PayloadHome('/Volumes/dk2', '/dev/dk2', '.samba4'), binary,
                                 xattr_migrator_path=binary, rsync_path=binary, service_path=binary)
    return plan.pre_upload_actions


# Ubuntu CI's /bin/sh is dash; macOS has both.
SHELLS = [shell for shell in ('/bin/sh', '/bin/dash') if os.path.exists(shell)]


def run_legacy_stop(tmp_path, rows, shell='/bin/sh'):
    fake = FakePs(tmp_path, rows)
    script = fake.install(render_remote_action(StopProcessesAction(LEGACY_PROCESS_NAMES))).replace('sleep 1', ':')
    return subprocess.run([shell, '-c', script], capture_output=True, text=True), fake


@pytest.mark.parametrize('which,reboots', [('deploy', True), ('uninstall', False), ('activate', False)])
def test_one_action_stops_every_named_process_after_the_runtime(tmp_path, which, reboots):
    # Apple's AFP server is stopped only where a reboot brings it back:
    # ACPd never respawns it.
    actions = {
        'deploy': lambda: deploy_actions(tmp_path),
        'uninstall': lambda: build_uninstall_plan('host', ['/Volumes/dk2'], ['/Volumes/dk2/.samba4'],
                                                  reboot_after_uninstall=False).remote_actions,
        'activate': build_runtime_activation_actions,
    }[which]()
    [stop] = [action for action in actions if isinstance(action, StopProcessesAction)]
    assert actions.index(stop) > actions.index(StopServiceRuntimeAction())
    assert stop.names == (*(('afpserver',) if reboots else ()), 'smbd', 'wcifsfs', 'wcifsnd', 'rsync',
                          *LEGACY_PROCESS_NAMES)


@pytest.mark.parametrize('shell', SHELLS)
def test_the_legacy_stop_ends_each_name_and_leaves_other_processes_alone(tmp_path, shell):
    # An old telemetry daemon that ignores TERM gets SIGKILL; one that obeys
    # gets TERM alone; a process of another name is never signalled.
    result, fake = run_legacy_stop(tmp_path, shell=shell, rows=[
        process('40 S telemetry /mnt/Memory/samba4/sbin/telemetry --daemon', survives=('TERM',)),
        process('41 S heartbeat /mnt/Memory/heartbeat'),
        process('42 S debug /mnt/Memory/debug'),
    ])
    assert result.returncode == 0, result.stderr
    signals = fake.signals
    assert [s for s, pid in signals if pid == '40'] == ['-TERM', '-KILL']
    assert [s for s, pid in signals if pid == '41'] == ['-TERM']
    assert not [s for s, pid in signals if pid == '42']


@pytest.mark.parametrize('shell', SHELLS)
def test_a_legacy_process_that_outlives_sigkill_fails_the_stop_at_its_name(tmp_path, shell):
    # The first failure ends the command, as separate actions did: names
    # after it are not stopped, and the failure names the one left.
    stuck_name = LEGACY_PROCESS_NAMES[0]
    later_name = LEGACY_PROCESS_NAMES[-1]
    result, fake = run_legacy_stop(tmp_path, shell=shell, rows=[
        process(f'40 D {stuck_name} {stuck_name}', survives=('TERM', 'KILL'), sl=127, wchan='biowait'),
        process(f'41 S {later_name} {later_name}'),
    ])
    assert result.returncode == 1
    assert f'process {stuck_name} did not stop' in result.stderr
    assert not [s for s, pid in fake.signals if pid == '41']
    assert stop_failure(result.stderr).stuck


def test_deploy_says_it_cleans_up_once_after_the_stop_of_old_executables(tmp_path):
    # The CLI prints the message as each pre-upload action finishes: once,
    # for the stop that ends older releases' executables, never for another.
    from timecapsulesmb.services.deploy import pre_upload_action_message

    messages = [pre_upload_action_message(action) for action in deploy_actions(tmp_path)]
    assert [m for m in messages if m] == ['Cleaning up previous deployment files...']
    assert pre_upload_action_message(StopProcessesAction(('smbd',))) is None
