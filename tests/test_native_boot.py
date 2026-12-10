"""Execute the retained boot shell with controlled native platform utilities."""
import json
import os
import shlex
import subprocess
import sys

import pytest
from tests.executables import write_executable
from timecapsulesmb.deploy.boot_assets import load_boot_asset_text


@pytest.fixture
def boot(tmp_path):
    tools = tmp_path / 'tools'
    tools.mkdir()
    for name in ('mount', 'mount_tmpfs', 'mount_mfs', 'uname', 'sysctl', 'service'):
        # One shared file serves every tool name; each records argv[0].
        write_executable(tools / name, f'#!{sys.executable}\n' + '''
import os,sys,json
from pathlib import Path
root=Path(os.environ['BOOT_ROOT']);name=Path(sys.argv[0]).name
with (root/'calls').open('a') as log:log.write(json.dumps([name,*sys.argv[1:]])+'\\n')
if name==os.environ.get('FAIL_TOOL'):sys.exit(1)
if name=='mount' and os.environ.get('MOUNTED')=='1':print('tmpfs on '+str(root/'Locks')+' type tmpfs (local)')
if name=='uname':print(os.environ.get('KERNEL','6.0'))
if name=='sysctl' and sys.argv[1]=='-n':print(os.environ.get('BUFCACHE','5'))
''')
    # pkill records its arguments and whether /sbin/statsd was already the
    # guard when it ran; PKILL_STATUS=1 is pkill finding no process.
    write_executable(tools / 'pkill', f'#!{sys.executable}\n' + '''
import os,sys,json
from pathlib import Path
root=Path(os.environ['BOOT_ROOT']);statsd=root/'ram/sbin/statsd'
state='guard' if statsd.exists() and statsd.read_text(errors='replace').startswith('#!/bin/sh') else 'apple'
with (root/'calls').open('a') as log:log.write(json.dumps(['pkill',*sys.argv[1:],state])+'\\n')
sys.exit(int(os.environ.get('PKILL_STATUS','0')))
''')
    # The RAM root the guards edit: a fake multi-call ACPd records the name it
    # was started as (argv[0]'s basename) and its arguments. Only 5th
    # generation firmware has /sbin/statsd (_fifth_generation adds it).
    ram = tmp_path / 'ram'
    (ram / 'sbin').mkdir(parents=True)
    (ram / 'usr/libexec').mkdir(parents=True)
    write_executable(ram / 'sbin/ACPd', f'#!{sys.executable}\n' + '''
import os,sys,json
from pathlib import Path
with (Path(os.environ['BOOT_ROOT'])/'calls').open('a') as log:log.write(json.dumps(['multicall',Path(sys.argv[0]).name,*sys.argv[1:]])+'\\n')
''')
    text = load_boot_asset_text('boot.sh')
    replacements = {'/mnt/Memory': str(tmp_path / 'Memory'), '/mnt/Locks': str(tmp_path / 'Locks'),
                    '/sbin/ACPd': str(ram / 'sbin/ACPd'), '/sbin/$1': str(ram / 'sbin/$1'),
                    '/sbin/statsd': str(ram / 'sbin/statsd'), '/usr/bin/pkill': shlex.quote(str(tools / 'pkill')),
                    '/sbin/.$1.': str(ram / 'sbin/.$1.'), '/usr/libexec/': str(ram / 'usr/libexec') + '/',
                    '/root': str(tmp_path / 'root'), '/mnt/Flash/service': shlex.quote(str(tools / 'service')),
                    **{f'/sbin/{name}': shlex.quote(str(tools / name)) for name in ('mount', 'mount_mfs', 'mount_tmpfs', 'sysctl')},
                    '/usr/bin/uname': shlex.quote(str(tools / 'uname'))}
    for old, new in sorted(replacements.items(), key=lambda item: -len(item[0])):
        text = text.replace(old, new)
    script = tmp_path / 'boot.sh'
    script.write_text(text)
    def run(*args, **environment):
        return subprocess.run(['/bin/sh', str(script), *args], capture_output=True, timeout=10,
                              env={**os.environ, 'BOOT_ROOT': str(tmp_path), **environment})
    def calls(): return [json.loads(line) for line in (tmp_path / 'calls').read_text().splitlines()]
    return tmp_path, run, calls


@pytest.mark.parametrize('kernel,mount,amount', [('6.0','mount_tmpfs','6m'),('4.0','mount_mfs','13312')])
def test_boot_prepares_platform_then_execs_native_manager(boot, kernel, mount, amount):
    root, run, calls = boot
    result = run(KERNEL=kernel, BUFCACHE='10')
    assert result.returncode == 0, result.stderr
    operations = calls()
    assert [mount, '-s', amount, 'tmpfs' if kernel.startswith('6') else 'swap', str(root/'Locks')] in operations
    # Apple's kernel tunables stay as the firmware set them, even when the
    # buffer cache is not at the NetBSD default.
    assert not any(call[0] == 'sysctl' for call in operations)
    assert operations[-1] == ['service', 'manager']
    assert (root/'root/tc-netbsd7').resolve() == root/'Memory/samba4'
    assert (root/'Memory/samba4/private').stat().st_mode & 0o777 == 0o700


def test_repeated_boot_preserves_active_locks_and_existing_prefixes(boot):
    root, run, calls = boot
    (root/'Locks').mkdir(); lock = root/'Locks/locking.tdb'; lock.write_bytes(b'active locks')
    (root/'root/tc-netbsd7').mkdir(parents=True)
    (root/'root/tc-netbsd7/keep').write_text('old runtime')
    inode = lock.stat().st_ino
    for _ in range(2): assert run(MOUNTED='1').returncode == 0
    assert lock.stat().st_ino == inode and lock.read_bytes() == b'active locks'
    assert (root/'root/tc-netbsd7/keep').read_text() == 'old runtime'
    assert not any(call[0].startswith('mount_') for call in calls())


def test_existing_plain_locks_are_not_hidden_under_a_new_mount(boot):
    root, run, calls = boot
    (root/'Locks').mkdir(); (root/'Locks/locking.tdb').write_bytes(b'active')
    assert run().returncode == 0
    assert not any(call[0].startswith('mount_') for call in calls())
    assert (root/'Locks/locking.tdb').read_bytes() == b'active'


@pytest.mark.parametrize('kernel,failed,success', [('4.0','mount_mfs',False), ('6.0','mount_tmpfs',True), ('6.0','mount',False)])
def test_mount_failure_retains_firmware_specific_fallback(boot, kernel, failed, success):
    _, run, calls = boot
    result = run(KERNEL=kernel, FAIL_TOOL=failed)
    assert (result.returncode == 0) is success
    assert any(call == ['service','manager'] for call in calls()) is success


def test_boot_rejects_unexpected_arguments_before_preparation(boot):
    root, run, _ = boot
    assert run('restart').returncode == 2
    assert not (root/'Memory').exists()


def test_rc_local_detaches_boot_stdin_and_returns_without_waiting(tmp_path):
    import time
    boot = tmp_path/'boot'
    captured = tmp_path/'input'
    ready = tmp_path/'ready'
    boot.write_text('#!/bin/sh\ncat > '+shlex.quote(str(captured))+'\necho ready > '+shlex.quote(str(ready))+'\n')
    boot.chmod(0o755)
    script = load_boot_asset_text('rc.local').replace('/mnt/Flash/boot.sh',shlex.quote(str(boot)))
    result = subprocess.run(['/bin/sh','-c',script],input='must not reach boot',capture_output=True,text=True,timeout=5)
    assert result.returncode == 0
    deadline = time.monotonic()+5
    while not ready.exists() and time.monotonic()<deadline:time.sleep(.01)
    assert ready.exists() and captured.read_text()==''


def _wrapper(root, name='diskd'):
    return root/'ram/sbin'/name


GUARDS = ['diskd', 'wcifsnd']


def _fifth_generation(root):
    """5th generation firmware: /sbin/statsd is another name of ACPd's binary."""
    os.link(root/'ram/sbin/ACPd', root/'ram/sbin/statsd')
    return [*GUARDS, 'statsd']


# The daemons whose guard keeps a /usr/libexec link to Apple's binary, because
# the runtime still runs them; nothing runs Apple's statsd.
LINKED = set(GUARDS)


def _guard_start(root, calls, name, *args):
    before = len(calls())
    result = subprocess.run([str(_wrapper(root, name)), *args], capture_output=True, text=True, timeout=10,
                            env={**os.environ, 'BOOT_ROOT': str(root)})
    return result.returncode, calls()[before:]


def test_boot_without_statsd_installs_the_diskd_and_wcifsnd_guards_and_still_starts(boot):
    root, run, calls = boot
    result = run(KERNEL='4.0')
    assert result.returncode == 0, result.stderr
    for name in GUARDS:
        # Same inode as ACPd: the multi-call binary, reachable under the daemon's name.
        assert (root/'ram/usr/libexec'/name).stat().st_ino == (root/'ram/sbin/ACPd').stat().st_ino
        wrapper = _wrapper(root, name).read_text()
        assert wrapper.startswith('#!/bin/sh\n') and wrapper.rstrip().endswith('exit 0')
    assert (root/'ram/sbin/ACPd').read_text().startswith(f'#!{sys.executable}')
    assert sorted(path.name for path in (root/'ram/sbin').iterdir()) == ['ACPd', *GUARDS]
    # The commands after the guards still ran: their heredocs swallowed nothing.
    operations = calls()
    assert ['mount_mfs', '-s', '13312', 'swap', str(root/'Locks')] in operations
    assert operations[-1] == ['service', 'manager']


def test_diskd_guard_ignores_all_starts_and_the_native_link_runs(boot):
    root, run, calls = boot
    assert run().returncode == 0
    log = root/'Memory/samba4/var/runtime.log'

    def start(*args):
        return _guard_start(root, calls, 'diskd', *args)

    assert start('-i', 'lo0', '-d', 'local.') == (0, [])
    # ACPd's starts: nothing runs, one line each in the runtime log.
    assert start('-i', 'bridge0', '-d', 'local.') == (0, [])
    assert start('-i', '', '-d', 'local.') == (0, [])
    assert start() == (0, [])
    lines = log.read_text().splitlines()
    assert [line.split(' ', 2)[2] for line in lines] == [
        'diskd guard: ignored ACPd start: -i lo0 -d local.',
        'diskd guard: ignored ACPd start: -i bridge0 -d local.',
        'diskd guard: ignored ACPd start: -i  -d local.',
        'diskd guard: ignored ACPd start: ',
    ]
    before = len(calls())
    subprocess.run([str(root/'ram/usr/libexec/diskd'), '-i', 'lo0', '-d', 'local.'], check=True, timeout=10,
                   env={**os.environ, 'BOOT_ROOT': str(root)})
    assert calls()[before:] == [['multicall', 'diskd', '-i', 'lo0', '-d', 'local.']]
    # Before boot.sh creates the log directory, an ACPd start writes nothing.
    log.unlink()
    (root/'Memory/samba4/var').rename(root/'Memory/samba4/var.away')
    assert start('-i', 'bridge0', '-d', 'local.') == (0, [])
    assert not (root/'Memory/samba4/var').exists()


def test_wcifsnd_guard_runs_nothing_and_discovery_reaches_apple_wcifsnd_by_its_link(boot):
    root, run, calls = boot
    assert run().returncode == 0
    log = root/'Memory/samba4/var/runtime.log'
    # ACPd starts /sbin/wcifsnd without arguments: Apple's daemon never runs,
    # and each start is one line in the runtime log.
    assert _guard_start(root, calls, 'wcifsnd') == (0, [])
    assert _guard_start(root, calls, 'wcifsnd') == (0, [])
    assert [line.split(' ', 2)[2] for line in log.read_text().splitlines()] == [
        'wcifsnd guard: ignored ACPd start'] * 2
    # Discovery's path: the multi-call binary started under the name wcifsnd.
    before = len(calls())
    subprocess.run([str(root/'ram/usr/libexec/wcifsnd')], check=True, timeout=10,
                   env={**os.environ, 'BOOT_ROOT': str(root)})
    assert calls()[before:] == [['multicall', 'wcifsnd']]
    log.unlink()
    (root/'Memory/samba4/var').rename(root/'Memory/samba4/var.away')
    assert _guard_start(root, calls, 'wcifsnd') == (0, [])
    assert not (root/'Memory/samba4/var').exists()


def test_guards_keep_working_after_uninstall_removes_the_runtime(boot):
    # Uninstall leaves both guards until the reboot: the manager's loopback
    # diskd outlives it, and Apple's diskd beside it would delete its RPC names.
    import shutil
    root, run, calls = boot
    assert run().returncode == 0
    shutil.rmtree(root/'Memory/samba4')  # uninstall's RemovePathsAction
    assert _guard_start(root, calls, 'diskd', '-i', 'lo0', '-d', 'local.') == (0, [])
    assert _guard_start(root, calls, 'diskd', '-i', 'bridge0', '-d', 'local.') == (0, [])
    assert _guard_start(root, calls, 'wcifsnd') == (0, [])
    assert not (root/'Memory/samba4').exists()


def test_older_firmware_gets_no_statsd_guard_and_nothing_is_stopped(boot):
    # NetBSD 4 firmware has no statsd: boot creates neither name and runs no pkill.
    root, run, calls = boot
    result = run()
    assert result.returncode == 0, result.stderr
    assert not (root/'ram/sbin/statsd').exists()
    assert not (root/'ram/usr/libexec/statsd').exists()
    assert not [call for call in calls() if call[0] == 'pkill']
    assert calls()[-1] == ['service', 'manager']


def test_statsd_guard_ignores_acpd_and_a_statsd_started_first_is_stopped(boot):
    root, run, calls = boot
    guards = _fifth_generation(root)
    result = run()
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in (root/'ram/sbin').iterdir()) == sorted(['ACPd', *guards])
    # Nothing runs Apple's statsd, so its guard leaves no /usr/libexec link.
    assert sorted(path.name for path in (root/'ram/usr/libexec').iterdir()) == sorted(LINKED)
    operations = calls()
    # One stop, made once the guard is in place and before the manager starts.
    assert [call for call in operations if call[0] == 'pkill'] == [['pkill', '-x', 'statsd', 'guard']]
    assert operations.index(['pkill', '-x', 'statsd', 'guard']) < operations.index(['service', 'manager'])
    # ACPd's start: Apple's statsd never runs, and the start is one log line.
    assert _guard_start(root, calls, 'statsd') == (0, [])
    log = root/'Memory/samba4/var/runtime.log'
    assert [line.split(' ', 2)[2] for line in log.read_text().splitlines()] == ['statsd guard: ignored ACPd start']
    # Uninstall removes the runtime but the guard stays until the reboot.
    import shutil
    shutil.rmtree(root/'Memory/samba4')
    assert _guard_start(root, calls, 'statsd') == (0, [])
    assert not (root/'Memory/samba4').exists()


@pytest.mark.parametrize('pkill', ['finds nothing', 'missing'])
def test_boot_continues_when_no_statsd_is_stopped(boot, pkill):
    root, run, calls = boot
    _fifth_generation(root)
    if pkill == 'missing':
        (root/'tools/pkill').unlink()
    result = run(PKILL_STATUS='1')
    assert result.returncode == 0, result.stderr
    assert _wrapper(root, 'statsd').read_text().startswith('#!/bin/sh\n')
    assert calls()[-1] == ['service', 'manager']


def test_statsd_guard_failure_keeps_apple_statsd_but_still_stops_it(boot):
    root, run, calls = boot
    _fifth_generation(root)
    (root/'ram/sbin').chmod(0o555)  # no guard can be written beside the names
    try:
        result = run()
    finally:
        (root/'ram/sbin').chmod(0o755)
    assert result.returncode == 0, result.stderr
    assert (root/'ram/sbin/statsd').stat().st_ino == (root/'ram/sbin/ACPd').stat().st_ino
    # No temporary guard file is left behind, and statsd gets no link either way.
    assert sorted(path.name for path in (root/'ram/sbin').iterdir()) == sorted(['ACPd', 'statsd'])
    assert not (root/'ram/usr/libexec/statsd').exists()
    log = (root/'Memory/samba4/var/rc.local.log').read_text()
    assert "statsd guard unavailable; ACPd may start Apple's statsd" in log
    # ACPd never restarts statsd, so stopping this boot's one still keeps the disk asleep.
    assert ['pkill', '-x', 'statsd', 'apple'] in calls()
    assert calls()[-1] == ['service', 'manager']


@pytest.mark.parametrize('fifth_generation', [False, True])
def test_rerunning_boot_keeps_one_link_and_the_same_guard_for_each_daemon(boot, fifth_generation):
    root, run, _ = boot
    guards = _fifth_generation(root) if fifth_generation else GUARDS

    def state(name):
        link = root/'ram/usr/libexec'/name
        return (link.stat().st_ino if link.exists() else None), _wrapper(root, name).read_text()

    assert run(MOUNTED='1').returncode == 0
    before = {name: state(name) for name in guards}
    assert run(MOUNTED='1').returncode == 0
    # The second run links from /sbin/ACPd, never from the guard now at /sbin/NAME.
    for name in guards:
        assert state(name) == before[name]
        expected = (root/'ram/sbin/ACPd').stat().st_ino if name in LINKED else None
        assert before[name][0] == expected
    assert sorted(path.name for path in (root/'ram/sbin').iterdir()) == sorted(['ACPd', *guards])


def test_guard_failure_keeps_apple_daemons_and_still_boots(boot):
    root, run, calls = boot
    for name in GUARDS:
        _wrapper(root, name).write_text(f'apple {name}')
    (root/'ram/usr/libexec').chmod(0o555)  # ln fails
    try:
        result = run()
    finally:
        (root/'ram/usr/libexec').chmod(0o755)
    assert result.returncode == 0, result.stderr
    for name in GUARDS:
        assert _wrapper(root, name).read_text() == f'apple {name}'
    assert sorted(path.name for path in (root/'ram/sbin').iterdir()) == ['ACPd', *GUARDS]
    log = (root/'Memory/samba4/var/rc.local.log').read_text()
    assert 'diskd guard unavailable' in log and 'wcifsnd guard unavailable' in log
    assert calls()[-1] == ['service', 'manager']


def test_failed_guard_write_leaves_no_temporary_file_and_boot_continues(boot):
    root, run, calls = boot
    _wrapper(root, 'wcifsnd').write_text('apple wcifsnd')
    (root/'ram/sbin').chmod(0o555)  # the guard cannot be written beside it
    try:
        result = run()
    finally:
        (root/'ram/sbin').chmod(0o755)
    assert result.returncode == 0, result.stderr
    assert _wrapper(root, 'wcifsnd').read_text() == 'apple wcifsnd'
    assert sorted(path.name for path in (root/'ram/sbin').iterdir()) == ['ACPd', 'wcifsnd']
    assert 'wcifsnd guard unavailable' in (root/'Memory/samba4/var/rc.local.log').read_text()
    assert calls()[-1] == ['service', 'manager']
