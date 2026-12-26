"""Run the real managed-rsync readiness script against fake ps and fstat.

Only the daemon is managed. A client run by hand on the device, or a server
sshd starts for a remote client, is also named rsync (issue #346) and must
neither satisfy nor fail the checks.
"""
import shlex
import subprocess
import sys
from unittest import mock

import pytest

from tests.device_ps import FakePs, process
from timecapsulesmb.checks.doctor_steps import TRANSIENT_RSYNC_READINESS_FAILURES, _readiness_probe_retryable
from timecapsulesmb.device.probe import (
    ReadinessProbeResult,
    probe_managed_rsync_conn,
    probe_managed_runtime_once_conn,
)
from timecapsulesmb.transport.errors import SshCommandTimeout
from timecapsulesmb.transport.ssh import SshConnection

DAEMON = '40 S rsync /mnt/Memory/samba4/sbin/rsync --daemon --no-detach --config=/mnt/Memory/samba4/etc/rsyncd.conf'
CHILD = '41 S rsync /mnt/Memory/samba4/sbin/rsync --daemon --no-detach --config=/mnt/Memory/samba4/etc/rsyncd.conf'
CLIENT = '50 S rsync /mnt/Memory/samba4/sbin/rsync -rlptD --info=progress2 /Volumes/dk2/ShareRoot/ 192.168.1.248::Data/'
SERVER = '51 S rsync rsync --server -logDtpre.iLsfxCIvu . /Volumes/dk2/ShareRoot/'
SSH_DAEMON = '52 S rsync rsync --server --daemon .'
GLOB_CLIENT = '53 S rsync rsync -a /Volumes/dk2/* /tmp/x'
ZOMBIE_DAEMON = '42 Z rsync (rsync) --daemon'


@pytest.fixture
def device(tmp_path):
    payload = tmp_path / 'payload'
    payload.mkdir()
    (payload / 'rsync').write_text('#!/bin/sh\n')
    (payload / 'rsync').chmod(0o755)
    # Deploy writes the daemon's settings; the manager adds a module per share.
    (payload / 'rsyncd.conf').write_text('port = 873\n')
    ram = tmp_path / 'ram'
    ram.mkdir()
    (ram / 'rsync').write_text('#!/bin/sh\n')
    (ram / 'rsync').chmod(0o755)
    (ram / 'rsyncd.conf').write_text('port = 873\n\n[Data]\npath = /Volumes/dk2/ShareRoot\n')
    bound = tmp_path / 'bound.txt'
    ipv4_only = tmp_path / 'ipv4-only.txt'
    fstat_log = tmp_path / 'fstat.log'
    fstat = tmp_path / 'fstat.py'
    fstat.write_text(
        'import sys\n'
        f'open({str(fstat_log)!r}, "a").write(sys.argv[-1] + "\\n")\n'
        f'if sys.argv[-1] in open({str(bound)!r}).read().split():\n'
        '    print("root rsync " + sys.argv[-1] + " 4* internet stream tcp *:873")\n'
        f'    if sys.argv[-1] not in open({str(ipv4_only)!r}).read().split():\n'
        '        print("root rsync " + sys.argv[-1] + " 5* internet6 stream tcp *:873")\n'
    )
    # The probe's working directory holds a file a client's glob would
    # expand to if the script let the shell expand ps output.
    cwd = tmp_path / 'cwd'
    cwd.mkdir()
    (cwd / '--daemon').write_text('')

    def run(rows, *, enabled, bound_pids=(), ipv4_only_pids=(), probe=probe_managed_rsync_conn):
        """rows: "pid stat ucomm command" strings, or tests.device_ps processes."""
        fake = FakePs(tmp_path, [process(row) if isinstance(row, str) else row for row in rows])
        bound.write_text(' '.join(bound_pids))
        ipv4_only.write_text(' '.join(ipv4_only_pids))
        fstat_log.write_text('')
        config = tmp_path / 'tcapsulesmb.conf'
        config.write_text(f'RSYNC_ENABLED={1 if enabled else 0}\n')

        def run_ssh(connection, command, **kwargs):
            argv = shlex.split(command)
            assert argv[:2] == ['/bin/sh', '-c']
            script = fake.install(argv[2])
            script = script.replace('/usr/bin/fstat', f'{sys.executable} {fstat}')
            env = {'PATH': '/usr/bin:/bin', 'RUNTIME_CONFIG_FILE': str(config),
                   'RUNTIME_RSYNC_BIN': str(ram / 'rsync'), 'RUNTIME_RSYNC_CONF': str(ram / 'rsyncd.conf')}
            return subprocess.run(['/bin/sh', '-c', script], capture_output=True, text=True, env=env, cwd=cwd)

        with mock.patch('timecapsulesmb.device.probe.read_runtime_payload_dir_conn', return_value=str(payload)), \
                mock.patch('timecapsulesmb.device.probe.run_ssh', side_effect=run_ssh):
            result = probe(SshConnection('host', 'pw', ''))
        return result, fstat_log.read_text().split()

    return run


def test_disabled_rsync_ignores_clients_and_ssh_servers(device):
    run = device
    result, fstat = run([CLIENT, SERVER, SSH_DAEMON, ZOMBIE_DAEMON], enabled=False)
    assert result.ready, result.lines
    assert 'SKIP:rsync daemon is disabled and not running' in result.lines
    assert fstat == []


def test_disabled_rsync_fails_on_a_running_daemon(device):
    run = device
    result, _ = run([CLIENT, DAEMON], enabled=False)
    assert not result.ready
    assert result.detail == 'rsync daemon is disabled but an rsync process is running'


def test_enabled_rsync_is_not_satisfied_by_a_client(device):
    run = device
    # The client even holds a connection to some :873; it is still not the daemon.
    result, fstat = run([CLIENT, SERVER, SSH_DAEMON], enabled=True, bound_pids=('50', '51', '52'))
    assert not result.ready
    assert 'FAIL:managed rsync process is not running' in result.lines
    assert 'FAIL:managed rsync has no wildcard TCP 873 listener for IPv4 or IPv6' in result.lines
    assert fstat == []


def test_enabled_rsync_checks_only_daemon_pids_for_the_listener(device):
    run = device
    result, fstat = run([CLIENT, DAEMON, CHILD, SERVER], enabled=True, bound_pids=('40',))
    assert result.ready, result.lines
    assert 'PASS:managed rsync process is running' in result.lines
    assert 'PASS:managed rsync owns IPv4 and IPv6 wildcard TCP 873 listeners' in result.lines
    assert fstat == ['40', '41']


def test_enabled_rsync_listening_on_ipv4_alone_fails(device):
    # rsync serves IPv4 and IPv6, as smbd does; a daemon bound for one family
    # alone is not ready.
    run = device
    result, _ = run([DAEMON], enabled=True, bound_pids=('40',), ipv4_only_pids=('40',))
    assert not result.ready
    assert 'FAIL:managed rsync has no wildcard TCP 873 listener for IPv6' in result.lines


@pytest.mark.parametrize('rows', [[CHILD, DAEMON], [DAEMON, CHILD]], ids=['child-first', 'daemon-first'])
def test_a_daemon_missing_one_family_is_named_over_its_children_holding_none(device, rows):
    # A connection child holds no listener; the message names what the
    # daemon lacks, whatever order the processes come in.
    run = device
    result, _ = run(rows, enabled=True, bound_pids=('40',), ipv4_only_pids=('40',))
    assert not result.ready
    assert 'FAIL:managed rsync has no wildcard TCP 873 listener for IPv6' in result.lines


@pytest.mark.parametrize('ipv4_only', [('40',), ()], ids=['one-family', 'no-listener'])
def test_doctor_waits_out_an_rsync_still_binding_its_listeners(device, ipv4_only):
    # Doctor retries a probe whose failures are all transient: a daemon that
    # has not bound every family yet is one, whichever it lacks.
    run = device
    result, _ = run([DAEMON], enabled=True, bound_pids=('40',) if ipv4_only else (), ipv4_only_pids=ipv4_only)
    assert not result.ready
    assert _readiness_probe_retryable(result, TRANSIENT_RSYNC_READINESS_FAILURES), result.lines


def test_enabled_rsync_ignores_a_zombie_daemon(device):
    run = device
    result, fstat = run([ZOMBIE_DAEMON, CLIENT], enabled=True, bound_pids=('42',))
    assert not result.ready
    assert 'FAIL:managed rsync process is not running' in result.lines
    assert fstat == []


def test_client_glob_arguments_are_not_expanded(device):
    run = device
    # Unexpanded, no argv holds a "--daemon" word. Expanded in the probe's
    # cwd, "*" and "--d*" would both become "--daemon".
    rows = [GLOB_CLIENT, '54 S rsync rsync -a * /tmp/x', '55 S rsync rsync -a --d* /tmp/x']
    result, fstat = run(rows, enabled=True, bound_pids=('53', '54', '55'))
    assert 'FAIL:managed rsync process is not running' in result.lines
    assert fstat == []


def test_runtime_readiness_is_not_held_back_by_a_client_while_rsync_is_disabled(device):
    run = device
    ready = ReadinessProbeResult(ready=True, detail='ready')
    with mock.patch('timecapsulesmb.device.probe.probe_managed_smbd_conn', return_value=ready), \
            mock.patch('timecapsulesmb.device.probe.probe_managed_mdns_conn', return_value=ready):
        result, _ = run([CLIENT, SERVER], enabled=False,
                        probe=lambda connection: probe_managed_runtime_once_conn(
                            connection, smbd_mdns_stagger_seconds=0, mdns_settle_seconds=0))
    assert result.ready, result.detail
    assert 'SKIP:rsync daemon is disabled and not running' in [step.line for step in result.steps]


def test_enabled_rsync_counts_a_daemon_it_could_not_read_as_not_running(device):
    # The daemon waits for connections, not on the disk, so one asleep in the
    # kernel is brief: doctor retries "not running" until it shows.
    run = device
    result, fstat = run([process(DAEMON, stat='D', stat_later='D'), CLIENT], enabled=True, bound_pids=('40',))
    assert not result.ready
    assert 'FAIL:managed rsync process is not running' in result.lines
    assert fstat == []


def test_an_unreadable_transfer_does_not_hide_the_daemon(device):
    run = device
    result, fstat = run([DAEMON, process(CHILD, argv='unreadable')], enabled=True, bound_pids=('40',))
    assert result.ready, result.lines
    assert fstat == ['40']


def test_disabled_rsync_ignores_an_unreadable_rsync(device):
    # It may be a user's transfer; only a daemon known to be one fails.
    run = device
    result, _ = run([process(CLIENT, argv='unreadable')], enabled=False)
    assert result.ready, result.lines


def test_a_probe_that_times_out_says_nothing_else_of_rsync():
    # Whether the script does, or the smb.conf read ahead of it.
    slow, conf = SshCommandTimeout("slow"), subprocess.CompletedProcess([], 0, "", "")
    for answers in ([slow], [conf, slow]):
        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=answers):
            result = probe_managed_rsync_conn(SshConnection("root@10.0.0.2", "pw", ""))
        assert (result.ready, result.lines) == (False, ("FAIL:managed rsync readiness probe timed out",))
