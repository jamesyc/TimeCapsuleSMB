"""Exercise the installer against a filesystem, including interrupted retries.

Apple can unmount HFS between writes, and an interrupted software install need
not boot. Its metadata must survive and rc.local must only enable verified files.
"""
import subprocess
import zlib
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.disk_lists import INTERNAL, INTERNAL_BLANK, read_of
from tests.test_xattr_migration import INSTALL_VOLUME, fake_inventory
from timecapsulesmb.device.disk_state import DiskState
from timecapsulesmb.device.migration_jobs import MigrationActivity
from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.deploy import executor
from timecapsulesmb.deploy.commands import (
    EnsureVolumeMountedAction, RemovePathsAction,
    StopProcessesAction, StopServiceRuntimeAction,
    WaitForIdleJobsAction,
)
from timecapsulesmb.deploy.planner import build_deployment_plan
from timecapsulesmb.device.storage import PayloadHome, PayloadVerificationResult, VolumeClaims
from timecapsulesmb.services.payload_disk import PayloadDiskChoice
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.deploy import (
    FLASH_CAPACITY_MARGIN_BYTES, DeployDeviceError, DeployRuntimeConfig,
    upload_and_verify_deployment_payload, complete_deployment_after_upload,
)
from timecapsulesmb.transport.errors import SshCommandTimeout, SshConnectionLostError, SshNetworkError
from timecapsulesmb.transport.ssh import SshConnection, SshError, upload_file


SAMBA_LOGS = ('logs/log.smbd', 'logs/log.smbd.old')


class Device:
    def __init__(self, root, monkeypatch):
        monkeypatch.setattr('timecapsulesmb.services.deploy.probe_migration_activity', lambda *_a: MigrationActivity(()))
        monkeypatch.setattr('timecapsulesmb.services.deploy.inspect_sources', lambda *_a: None)
        self.root = root
        self.monkeypatch = monkeypatch
        self.binary = root / 'binary'
        self.binary.write_bytes(b'new executable\n')
        self.connection = SshConnection('host', 'unused', '')
        self.plan_onto(INSTALL_VOLUME)
        self.failure = None
        self.old_disk_mount_error = None
        self.messages, self.telemetry, self.debug = [], {}, {}
        self.flash_free_kb = 4096
        self.flash_row = '/mnt/Flash'
        self.uploading = None
        self.unmount_after = None
        self.parked = root / "unmounted"
        self.transfers = []
        self.events = []
        self.sources = {}
        self.protected = {
            '/mnt/Flash/ACPData.bin': b'Apple settings',
            '/mnt/Flash/ssh_host_key': b'SSH identity',
            '/Volumes/dk2/Backup.sparsebundle/data': b'user backup',
            '/Volumes/dk2/.samba4/private/xattr.tdb': b'pending metadata',
            '/Volumes/dk2/.samba4/private/xattr.tdb.orphaned.1': b'quarantine',
            '/Volumes/dk2/.samba4/logs/previous.log': b'diagnostics',
        }
        for name, content in self.protected.items():
            self.write(name, content)
        for name in ('/mnt/Flash/rc.local', '/mnt/Flash/service', '/mnt/Flash/.discoveryd.tmp',
                     '/mnt/Flash/mdns-advertiser', '/mnt/Flash/xattr-migrate-wrapper.sh',
                     '/Volumes/dk2/.samba4/mdns-smbd-advertiser',
                     '/Volumes/dk2/.samba4/sbin/smbd', '/Volumes/dk2/.samba4/smbd'):
            self.write(name, b'old or truncated software')
        # Samba's log and its rotated copy, as a debug log leaves them.
        for name in SAMBA_LOGS:
            self.write('/Volumes/dk2/.samba4/' + name, b'old samba log')
        monkeypatch.setattr(executor, 'upload_file', self.upload)
        monkeypatch.setattr(executor, 'run_ssh', self.ssh)
        monkeypatch.setattr(executor, 'ensure_volume_root_mounted_conn', self.mount)
        monkeypatch.setattr('timecapsulesmb.transport.ssh._run_ssh', self.piped)
        monkeypatch.setattr('timecapsulesmb.services.deploy.run_ssh', self.ssh)

    def plan_onto(self, volume):
        """The install goes onto this volume, the only one the device lists."""
        self.home = PayloadHome(volume.volume_root, volume.device_path, '.samba4')
        self.plan = build_deployment_plan(
            'host', self.home, self.binary, xattr_migrator_path=self.binary,
            rsync_path=self.binary, service_path=self.binary,
        )
        self.prepared = SimpleNamespace(
            plan=self.plan, payload_home=self.home, volume_claims=VolumeClaims(), disk=PayloadDiskChoice(self.home, volume),
            payload_context=SimpleNamespace(payload_family="netbsd6_samba4", is_netbsd4=False,
                                            startup_mode="reboot_then_verify"),
        )
        inventory = fake_inventory()
        inventory.volumes = (volume,)
        self.monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', lambda *_a, **_k: inventory)

    def mount(self, *args, **kwargs):
        if self.parked.exists():
            self.parked.rename(self.path('/Volumes/dk2'))
            self.events.append('remount')
        return True

    def path(self, name):
        return self.root / name.lstrip('/')

    def write(self, name, content):
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def upload(self, connection, source, destination, **kwargs):
        self.transfers.append(destination)
        self.sources[destination] = source.read_bytes()
        self.uploading = destination
        # The production upload, whose device command runs in a local shell.
        upload_file(connection, source, destination, **kwargs)
        if destination == self.unmount_after:
            self.path('/Volumes/dk2').rename(self.parked)
            self.events.append('unmount')

    def local(self, command):
        for prefix in ('/mnt/', '/Volumes/', '/root'):
            command = command.replace(prefix, str(self.root) + prefix)
        return command

    def piped(self, connection, remote_cmd, *, input_bytes=None, **kwargs):
        if input_bytes is None:  # a read, not an upload
            return subprocess.run(self.local(remote_cmd), shell=True, executable='/bin/sh', capture_output=True)
        destination = self.uploading
        if self.failure == 'transfer' and destination.endswith('/smbd'):
            self.write(destination, b'partial')
            raise RuntimeError('injected transfer')
        if self.failure == 'flash_transfer' and destination == '/mnt/Flash/service':
            self.write(destination, b'partial flash file')
            raise RuntimeError('injected flash transfer')
        # The stream ends early but the remote command still succeeds.
        if (self.failure == 'truncate_flash' and destination == '/mnt/Flash/service') or (
                self.failure == 'truncate' and destination.endswith('/smbd')):
            input_bytes = b'truncated'
        return subprocess.run(self.local(remote_cmd), shell=True, executable='/bin/sh',
                              input=input_bytes, capture_output=True)

    def ssh(self, connection, command, **kwargs):
        if command == '/bin/df -k /mnt/Flash':
            self.events.append('capacity')
            assert not self.path('/mnt/Flash/rc.local').exists()
            free = 0 if self.failure == 'capacity' else self.flash_free_kb
            return SimpleNamespace(stdout=f'Filesystem 1K-blocks Used Avail Capacity Mounted on\n/dev/flash 5000 100 {free} 2% {self.flash_row}\n')
        command = self.local(command)
        if self.failure == 'logs' and 'log.smbd' in command:
            command = command.replace('rm -rf', 'false')
        if self.failure == 'old disk' and command.startswith('rm -rf') and '/Volumes/dk3/' in command:
            command = command.replace('rm -rf', 'ls /missing 2>&1')
        if self.failure == 'permissions' and 'chmod' in command:
            raise RuntimeError('injected permissions')
        result = subprocess.run(command, shell=True, executable='/bin/sh', text=True, capture_output=True)
        if result.returncode and kwargs.get("check", True):
            raise RuntimeError(result.stderr or result.stdout)
        return result

    def actions(self, connection, actions, on_action_done=None, on_refused=None):
        for i, action in enumerate(actions, 1):
            if isinstance(action, (StopServiceRuntimeAction,
                                   StopProcessesAction, WaitForIdleJobsAction)):
                self.events.append('stop')
                if self.failure == 'stop':
                    raise RuntimeError('process service runtime did not stop')
            elif isinstance(action, EnsureVolumeMountedAction):
                if self.old_disk_mount_error is not None and action.volume_root == '/Volumes/dk3':
                    raise self.old_disk_mount_error
                self.mount()
            else:
                executor.run_remote_actions(connection, [action], on_refused=on_refused)
            if on_action_done:
                on_action_done(action, i, len(actions))

    def migrate(self, connection, plan, phase, **kwargs):
        self.events.append(phase)
        assert not self.path('/mnt/Flash/rc.local').exists()
        # Migration writes to the disk, so their space is free by now.
        for name in SAMBA_LOGS:
            assert self.failure == 'logs' or not self.path(f'{self.home.payload_dir}/{name}').exists()
        if self.failure == phase:
            raise RuntimeError('injected migration ' + phase)
        return executor.XattrMigrationResult('migration complete', ())

    def flush(self, connection):
        self.events.append('flush')
        if self.failure == 'flush':
            raise RuntimeError('injected flush')

    def stage(self, name):
        if self.failure == 'boot' and name == 'enable_boot':
            raise RuntimeError('injected boot')

    def install(self):
        upload_and_verify_deployment_payload(
            AppConfig.from_values({}), self.connection, self.prepared,
            DeployRuntimeConfig(),
            callbacks=OperationCallbacks(
                set_stage=self.stage, log_summary=self.messages.append,
                update_fields=lambda **fields: self.telemetry.update(fields),
                add_debug_fields=lambda **fields: self.debug.update(fields)),
            run_remote_actions_func=self.actions, migrate_xattrs_func=self.migrate,
            verify_payload_home=lambda *a, **k: PayloadVerificationResult(True, 'present'),
            flush_remote_writes=self.flush,
        )

    def assert_installed(self):
        assert self.transfers[-1] == '/mnt/Flash/rc.local'
        for name, content in self.sources.items():
            if name == "/mnt/Memory/tc-xattr-hfs-migrate":
                assert not self.path(name).exists()
                continue
            assert self.path(name).read_bytes() == content
            mode = 0o600 if name.endswith('.conf') else 0o755
            assert self.path(name).stat().st_mode & 0o777 == mode
        assert not self.path('/Volumes/dk2/.samba4/mdns-smbd-advertiser').exists()
        assert not self.path('/Volumes/dk2/.samba4/sbin/smbd').exists()
        assert not self.path('/mnt/Flash/xattr-migrate-wrapper.sh').exists()
        assert self.path('/mnt/Flash/service').is_file()
        assert not self.path('/mnt/Flash/mdns-advertiser').exists()
        assert not self.path('/mnt/Flash/.discoveryd.tmp').exists()
        for name in SAMBA_LOGS:
            assert not self.path('/Volumes/dk2/.samba4/' + name).exists()
        self.assert_protected()

    def assert_protected(self):
        for name, content in self.protected.items():
            assert self.path(name).read_bytes() == content


@pytest.mark.parametrize('failure', ['capacity', 'transfer', 'flash_transfer', 'truncate', 'truncate_flash', 'permissions', 'copy', 'cleanup', 'flush', 'boot'])
def test_interrupted_install_rerun_converges(tmp_path, monkeypatch, failure):
    device = Device(tmp_path, monkeypatch)
    device.failure = failure
    with pytest.raises((RuntimeError, DeployDeviceError, SshError)):
        device.install()
    assert not device.path('/mnt/Flash/rc.local').exists()
    device.assert_protected()
    device.failure = None
    device.install()
    device.assert_installed()
    # An identical third install has exactly the same software and settings.
    previous = dict(device.sources)
    device.install()
    device.assert_installed()
    assert device.sources == previous


def test_surviving_supervisor_blocks_deletion(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    before = device.path('/mnt/Flash/rc.local').read_bytes()
    device.failure = 'stop'
    with pytest.raises(RuntimeError, match='did not stop'):
        device.install()
    assert device.path('/mnt/Flash/rc.local').read_bytes() == before
    assert device.transfers == []
    assert 'capacity' not in device.events
    # smbd may still be writing them.
    for name in SAMBA_LOGS:
        assert device.path('/Volumes/dk2/.samba4/' + name).exists()


def test_absent_managed_software_installs_without_old_scripts(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    for action in device.plan.pre_upload_actions:
        if isinstance(action, RemovePathsAction):
            for name in action.paths:
                path = device.path(name)
                if path.is_file():
                    path.unlink()
    device.install()
    device.assert_installed()


def test_bad_local_configuration_does_not_stop_runtime(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    monkeypatch.setattr('timecapsulesmb.services.deploy.render_rsync_daemon_config',
                        lambda *a: (_ for _ in ()).throw(ValueError('invalid local config')))
    with pytest.raises(ValueError, match='invalid local config'):
        device.install()
    assert device.events == []
    assert device.path('/mnt/Flash/rc.local').exists()


def test_reboot_request_failure_can_be_retried_without_a_marker(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    device.install()
    requests = []

    def reboot(*args, **kwargs):
        requests.append("reboot")
        if len(requests) == 1:
            raise RuntimeError("request failed")

    monkeypatch.setattr("timecapsulesmb.services.deploy.reboot_device", reboot)
    with pytest.raises(RuntimeError, match="request failed"):
        complete_deployment_after_upload(device.connection, device.prepared, no_wait=True)
    # No automatic second request: observing an ambiguous reboot belongs to
    # the reboot flow. A later explicit deploy safely replaces the software.
    assert requests == ["reboot"]
    device.install()
    result = complete_deployment_after_upload(device.connection, device.prepared, no_wait=True)
    assert result.reboot_requested and not result.verified
    device.assert_installed()


@pytest.mark.parametrize('basename', ['smbd', 'rsyncd.conf'])
def test_diskd_unmount_after_verified_transfer_is_remounted_before_permissions(tmp_path, monkeypatch, basename):
    device = Device(tmp_path, monkeypatch)
    # Apple's diskd may release an idle HDD after an SSH upload closes it. rsyncd.conf is
    # the last HDD transfer, so that case exercises the post-upload mount guard;
    # smbd also exercises remounting before the next transfer.
    device.unmount_after = device.home.payload_dir + '/' + basename
    device.install()
    assert device.events.count('unmount') == 1
    assert device.events.count('remount') == 1
    device.assert_installed()


def test_no_legacy_tdb_skips_migrator_upload_and_both_phases(tmp_path, monkeypatch):
    from timecapsulesmb.deploy.migration import MigrationInventory
    device = Device(tmp_path, monkeypatch)
    tdb = '/Volumes/dk2/.samba4/private/xattr.tdb'
    device.path(tdb).unlink(); device.protected.pop(tdb)
    monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', lambda *_a, **_k: MigrationInventory((INSTALL_VOLUME,), [], [], [], ''))
    device.install()
    assert '/mnt/Memory/tc-xattr-hfs-migrate' not in device.transfers
    assert 'copy' not in device.events and 'cleanup' not in device.events
    device.assert_installed()


def test_copy_precedes_software_removal_and_cleanup_precedes_new_config(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    old_config = b'FRUIT_METADATA_NETATALK=1\n'
    device.write('/mnt/Flash/tcapsulesmb.conf', old_config)
    original = device.migrate
    def migrate(connection, plan, phase, **kwargs):
        assert device.path('/mnt/Flash/tcapsulesmb.conf').read_bytes() == old_config
        expected = b'old or truncated software' if phase == 'copy' else b'new executable\n'
        assert device.path('/mnt/Flash/service').read_bytes() == expected
        return original(connection, plan, phase, **kwargs)
    device.migrate = migrate
    device.install()
    assert device.path('/mnt/Flash/tcapsulesmb.conf').read_bytes() != old_config
    device.assert_installed()


def test_failed_copy_keeps_old_software_and_defers_ram_helper_removal(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    device.failure = 'copy'
    with pytest.raises(DeployDeviceError): device.install()
    assert device.path('/mnt/Flash/service').read_bytes() == b'old or truncated software'
    assert device.path('/mnt/Memory/tc-xattr-hfs-migrate').exists()
    assert not device.path('/mnt/Flash/rc.local').exists()
    device.assert_protected()
    device.failure = None
    device.install()
    assert not device.path('/mnt/Memory/tc-xattr-hfs-migrate').exists()
    device.assert_installed()


def test_known_software_removed_from_every_detected_payload_only(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    secondary = '/Volumes/dk3/.samba4'
    for name in ('sbin/telemetry', 'sbin/service', 'manager.sh', 'mdns-advertiser', *SAMBA_LOGS):
        device.write(secondary + '/' + name, b'old program')
    for name in ('private/xattr.tdb', 'private/xattr.tdb.orphaned.1', 'logs/old.log'):
        device.write(secondary + '/' + name, b'preserve')
    inv = fake_inventory()
    inv.volumes = (INSTALL_VOLUME, SimpleNamespace(volume_root='/Volumes/dk3', device_path='/dev/dk3', name='Old disk', builtin=False),)
    inv.payload_dirs = [secondary]
    monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', lambda *_a, **_k: inv)
    device.install()
    for name in ('sbin/telemetry', 'sbin/service', 'manager.sh', 'mdns-advertiser', *SAMBA_LOGS):
        assert not device.path(secondary + '/' + name).exists()
    for name in ('private/xattr.tdb', 'private/xattr.tdb.orphaned.1', 'logs/old.log'):
        assert device.path(secondary + '/' + name).read_bytes() == b'preserve'


def test_logs_that_cannot_be_deleted_do_not_stop_the_install(tmp_path, monkeypatch):
    # A debug log can sit on a bad block. On every payload, the software still
    # goes and the install finishes.
    device = Device(tmp_path, monkeypatch)
    secondary = '/Volumes/dk3/.samba4'
    for name in ('manager.sh', *SAMBA_LOGS):
        device.write(secondary + '/' + name, b'old')
    inv = fake_inventory()
    inv.volumes = (INSTALL_VOLUME, SimpleNamespace(volume_root='/Volumes/dk3', device_path='/dev/dk3', name='Old disk', builtin=False),)
    inv.payload_dirs = [secondary]
    monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', lambda *_a, **_k: inv)
    device.failure = 'logs'
    device.install()
    assert device.transfers[-1] == '/mnt/Flash/rc.local'
    assert not device.path(secondary + '/manager.sh').exists()
    for payload in ('/Volumes/dk2/.samba4/', secondary + '/'):
        for name in SAMBA_LOGS:
            assert device.path(payload + name).exists()


def _with_an_old_copy(device, monkeypatch, *, builtin=False):
    """A payload of an earlier install on another disk, /Volumes/dk3."""
    secondary = '/Volumes/dk3/.samba4'
    for name in ('smbd', 'manager.sh', 'private/xattr.tdb'):
        device.write(secondary + '/' + name, b'old')
    inv = fake_inventory()
    inv.volumes = (INSTALL_VOLUME, SimpleNamespace(volume_root='/Volumes/dk3', device_path='/dev/dk3', name='Old disk', builtin=builtin),)
    inv.payload_dirs = [secondary]
    monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', lambda *_a, **_k: inv)
    return secondary


@pytest.mark.parametrize('refusal', ['delete', 'mount'])
def test_an_old_copy_its_disk_will_not_give_up_does_not_stop_the_install(tmp_path, monkeypatch, refusal):
    # The device runs Samba only from the volume the config names.
    device = Device(tmp_path, monkeypatch)
    secondary = _with_an_old_copy(device, monkeypatch)
    if refusal == 'delete':
        device.failure = 'old disk'
    else:
        device.old_disk_mount_error = SshError('volume /Volumes/dk3 is not mounted')
    device.install()
    device.assert_installed()
    assert device.path(secondary + '/smbd').exists()
    assert [message.key for message in device.messages].count('deploy.old_copy_left') == 1
    [message] = [message for message in device.messages if message.key == 'deploy.old_copy_left']
    assert message.args == ('Old disk',)
    assert device.telemetry['other_copies_left'] == 1
    assert 'missing' in device.debug['other_copies_errors'][secondary] if refusal == 'delete' \
        else 'not mounted' in device.debug['other_copies_errors'][secondary]


def test_an_old_copy_that_was_deleted_is_not_mentioned(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    secondary = _with_an_old_copy(device, monkeypatch)
    device.install()
    assert not device.path(secondary + '/smbd').exists()
    assert device.path(secondary + '/private/xattr.tdb').read_bytes() == b'old'
    assert not [message for message in device.messages if message.key == 'deploy.old_copy_left']
    assert device.telemetry['other_copies_left'] == 0
    assert 'other_copies_errors' not in device.debug


@pytest.mark.parametrize('error', [SshCommandTimeout('timed out'), SshNetworkError('no route'),
                                   SshConnectionLostError('Connection to 10.0.0.2 closed by remote host.')])
def test_a_lost_connection_or_a_hang_on_the_old_disk_stops_the_install(tmp_path, monkeypatch, error):
    device = Device(tmp_path, monkeypatch)
    _with_an_old_copy(device, monkeypatch)
    device.old_disk_mount_error = error
    with pytest.raises(type(error)):
        device.install()
    assert not device.path('/mnt/Flash/rc.local').exists()


[INTERNAL_DISK] = read_of(INTERNAL).disks
[BLANK_DISK] = read_of(INTERNAL_BLANK).disks


@pytest.mark.parametrize('builtin, state, skipped, said', [
    (False, DiskState('usable', INTERNAL_DISK), False, False),
    (False, DiskState('read_only', INTERNAL_DISK), True, True),
    (False, DiskState('usable', INTERNAL_DISK, failing='errors'), True, True),
    (False, DiskState('usable', INTERNAL_DISK, failing='smart'), True, True),
    # No volume, so no metadata to speak of.
    (False, DiskState('blank', BLANK_DISK), True, False),
    (False, DiskState('not_listed'), True, False),
    (False, None, False, False),  # an AirPort Extreme, or a device that said nothing
    # The install goes on the failing disk itself: its files must go.
    (True, DiskState('usable', INTERNAL_DISK, failing='errors'), False, False),
])
def test_an_install_on_usb_leaves_an_internal_disk_that_is_out_or_failing_alone(
        tmp_path, monkeypatch, builtin, state, skipped, said):
    # A read-only database or a delete that hangs would stop an install that
    # needs nothing of that disk. The user hears once that metadata may wait
    # there.
    device = Device(tmp_path, monkeypatch)
    device.prepared.disk = replace(device.prepared.disk, volume=replace(INSTALL_VOLUME, builtin=builtin), internal=state)
    asked = []

    def inventory(*_args, skip_internal, **_kwargs):
        asked.append(skip_internal)
        return fake_inventory()

    monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', inventory)
    device.install()
    device.assert_installed()
    # Before the stop and after it.
    assert asked == [skipped, skipped]
    assert [message.key for message in device.messages].count('deploy.internal_metadata_left') == said


def _payload_record(device):
    return [line for line in device.path('/mnt/Flash/tcapsulesmb.conf').read_text().splitlines()
            if line.startswith(('TC_PAYLOAD_', 'TC_SMBD_', 'TC_RSYNC_'))]


def test_the_config_names_the_volume_and_the_binaries_the_install_wrote(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    # An earlier install's file, which nothing reads any more.
    device.write('/Volumes/dk2/.samba4/checksums', b'smbd 1')
    device.install()
    crc = [f"{zlib.crc32(device.path('/Volumes/dk2/.samba4/' + name).read_bytes()):08x}" for name in ('smbd', 'rsync')]
    assert _payload_record(device) == [
        f'TC_PAYLOAD_VOLUME={INSTALL_VOLUME.adisk_uuid}', 'TC_PAYLOAD_DISK=internal', f'TC_SMBD_CRC32={crc[0]}',
        f'TC_RSYNC_CRC32={crc[1]}']
    assert not device.path('/Volumes/dk2/.samba4/checksums').exists()


def test_a_move_to_another_disk_and_back_names_the_disk_in_use(tmp_path, monkeypatch):
    # Each time the disk left behind refuses to delete its copy, which must
    # not run, so the config names the other one.
    device = Device(tmp_path, monkeypatch)
    usb = replace(INSTALL_VOLUME, disk_device='sd1', partition_device='dk3', volume_root='/Volumes/dk3',
                  adisk_uuid='105b5aa0-ebe6-5928-84d0-9b3f959fe903', builtin=False)
    device.plan_onto(usb)
    device.install()
    assert _payload_record(device)[:2] == [f'TC_PAYLOAD_VOLUME={usb.adisk_uuid}', 'TC_PAYLOAD_DISK=usb']
    device.plan_onto(INSTALL_VOLUME)
    # Cut off before the config is written, the old one still names the USB
    # disk, and with no rc.local nothing starts.
    device.failure = 'transfer'
    with pytest.raises((RuntimeError, SshError)):
        device.install()
    assert not device.path('/mnt/Flash/rc.local').exists()
    device.failure = 'old disk'
    inv = fake_inventory()
    inv.volumes, inv.payload_dirs = (INSTALL_VOLUME, usb), ['/Volumes/dk3/.samba4']
    monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', lambda *_a, **_k: inv)
    device.install()
    assert device.path('/Volumes/dk3/.samba4/smbd').exists()
    assert _payload_record(device)[:2] == [
        f'TC_PAYLOAD_VOLUME={INSTALL_VOLUME.adisk_uuid}', 'TC_PAYLOAD_DISK=internal']


def test_other_payloads_lose_their_software_right_after_the_mount_check(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    secondary = '/Volumes/dk3/.samba4'
    device.write(secondary + '/manager.sh', b'old program')
    inv = fake_inventory()
    inv.volumes = (INSTALL_VOLUME, SimpleNamespace(volume_root='/Volumes/dk3', device_path='/dev/dk3', name='Old disk', builtin=False),)
    inv.payload_dirs = [secondary]
    monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', lambda *_a, **_k: inv)
    batches = []
    run_actions = device.actions

    def record(connection, actions, **kwargs):
        batches.append(list(actions))
        return run_actions(connection, actions, **kwargs)

    device.actions = record
    device.install()
    guard, software, logs = next(batch for batch in batches
                                 if isinstance(batch[0], EnsureVolumeMountedAction)
                                 and batch[0].volume_root == '/Volumes/dk3')
    assert secondary + '/manager.sh' in software.paths and software.best_effort
    assert logs.paths == tuple(secondary + '/' + name for name in SAMBA_LOGS) and logs.best_effort


@pytest.mark.parametrize('claimed', [True, False])
def test_other_payload_guard_reuses_only_a_claim_the_inventory_made(tmp_path, monkeypatch, claimed):
    device = Device(tmp_path, monkeypatch)
    secondary = '/Volumes/dk3/.samba4'
    device.write(secondary + '/manager.sh', b'old program')
    inv = fake_inventory()
    inv.volumes = (INSTALL_VOLUME, SimpleNamespace(volume_root='/Volumes/dk3', device_path='/dev/dk3', name='Old disk', builtin=False),)
    inv.payload_dirs = [secondary]

    def inventory(_connection, _plan, *, claims, **_kwargs):
        # The real inventory claims each volume it mounts; diskd may refuse.
        if claimed:
            claims.record('/Volumes/dk3')
        return inv

    monkeypatch.setattr('timecapsulesmb.services.deploy.inventory_metadata', inventory)
    guards = []
    run_actions = device.actions

    def record(connection, actions, **kwargs):
        guards.extend(action for action in actions
                      if isinstance(action, EnsureVolumeMountedAction) and action.volume_root == '/Volumes/dk3')
        return run_actions(connection, actions, **kwargs)

    device.actions = record
    device.install()
    assert guards
    assert all(guard.held is claimed for guard in guards)


FLASH_SOFTWARE =('/mnt/Flash/service', '/mnt/Flash/boot.sh', '/mnt/Flash/dfree.sh', '/mnt/Flash/tcapsulesmb.conf')


def test_rerun_keeps_flash_files_that_hold_their_new_bytes(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    device.install()
    inodes = {name: device.path(name).stat().st_ino for name in FLASH_SOFTWARE}
    device.path('/mnt/Flash/tcapsulesmb.conf').chmod(0o644)
    device.transfers.clear()
    device.install()
    # Neither removed nor written again; the HDD payload is never compared.
    assert {name: device.path(name).stat().st_ino for name in FLASH_SOFTWARE} == inodes
    assert not set(FLASH_SOFTWARE) & set(device.transfers)
    assert device.home.payload_dir + '/smbd' in device.transfers
    assert device.transfers[-1] == '/mnt/Flash/rc.local'
    # Kept files still get their modes, the config's 600 included.
    device.assert_installed()


def test_changed_or_unreadable_flash_files_are_replaced(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    device.install()
    device.write('/mnt/Flash/service', b'older service')
    device.write('/mnt/Flash/tcapsulesmb.conf', b'SMBD_DEBUG_LOGGING=1\n')
    # cat fails on a directory even for root; rm -rf then replaces it.
    device.path('/mnt/Flash/boot.sh').unlink()
    device.path('/mnt/Flash/boot.sh').mkdir()
    device.transfers.clear()
    device.install()
    assert {'/mnt/Flash/service', '/mnt/Flash/tcapsulesmb.conf', '/mnt/Flash/boot.sh'} <= set(device.transfers)
    assert '/mnt/Flash/dfree.sh' not in device.transfers
    device.assert_installed()


def test_flash_symlink_to_the_same_bytes_is_replaced_by_a_flash_file(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    device.install()
    # Identical bytes, but on the data disk, which Apple can unmount.
    on_disk = device.path('/Volumes/dk2/service-copy')
    on_disk.write_bytes(device.path('/mnt/Flash/service').read_bytes())
    device.path('/mnt/Flash/service').unlink()
    device.path('/mnt/Flash/service').symlink_to(on_disk)
    device.transfers.clear()
    device.install()
    assert '/mnt/Flash/service' in device.transfers
    assert not device.path('/mnt/Flash/service').is_symlink()
    assert '/mnt/Flash/boot.sh' not in device.transfers
    assert on_disk.exists()  # the target was never written through
    device.assert_installed()


def test_an_unmounted_flash_is_not_written_to(tmp_path, monkeypatch):
    # df then answers for the RAM root, and the install would go there, gone at
    # the next restart.
    device = Device(tmp_path, monkeypatch)
    device.flash_row = '/'
    with pytest.raises(DeployDeviceError) as raised:
        device.install()
    assert raised.value.code == ErrorCode.FLASH_CAPACITY_PROBE_FAILED
    assert not [path for path in device.transfers if path.startswith('/mnt/Flash')]


def test_flash_space_is_needed_only_for_files_written(tmp_path, monkeypatch):
    device = Device(tmp_path, monkeypatch)
    device.install()
    # The margin plus rc.local's 1 KiB, which every install writes.
    device.flash_free_kb = FLASH_CAPACITY_MARGIN_BYTES // 1024 + 1
    device.install()
    device.assert_installed()
    device.write('/mnt/Flash/service', b'older service')
    with pytest.raises(DeployDeviceError, match='Not enough free space on /mnt/Flash'):
        device.install()
