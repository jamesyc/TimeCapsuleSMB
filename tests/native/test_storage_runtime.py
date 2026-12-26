"""Real filesystem setup with injected Apple mount/activation observations."""
import os
import plistlib
import shutil
import subprocess
import sys
import uuid
import zlib

import pytest

from tests.native.build import ROOT, compile_modules
from timecapsulesmb.services.deploy import payload_record


INTERNAL,USB=uuid.UUID(bytes=bytes([0xAB])*16),uuid.UUID(bytes=bytes([0xCD])*16)


def named(volume=INTERNAL,**changed):
    '''The lines deploy writes for a payload on that volume; None leaves a
    line out.'''
    record=payload_record(volume_uuid=str(volume),builtin=volume==INTERNAL,smbd_path=ROOT/'README.md',
                          rsync_path=ROOT/'DETAIL.md')|changed
    return ''.join(f'{key}={value}\n' for key,value in record.items() if value is not None)


@pytest.fixture(scope="module")
def storage_tools(tmp_path_factory):
    root=tmp_path_factory.mktemp("storage-native")
    config=root/"runtime.conf"
    acp=root/"acp"
    acp.write_text(f"#!{sys.executable}\n" + '''
import os,sys
from pathlib import Path
assert sys.argv[1:3]==['rpc','diskd.useVolume']
root=sys.argv[3].removeprefix('path:s:')
with open(os.environ['CLAIMS'],'a') as log:log.write(root+'\\n')
print('<plist>status</plist>')
if os.environ.get('CLAIM_FAIL')=='1':
    print('### RPC function "diskd.useVolume" failed: -6727',file=sys.stderr);sys.exit(22)
if os.environ.get('CLAIM_FAIL')=='2':sys.exit(1)
mounts=Path(os.environ['TC_TEST_MOUNTS'])
rows=[row for row in mounts.read_text().splitlines() if not row.startswith(root+' ')]
rows.append(root+' '+Path(root).name+' 1')
mounts.write_text('\\n'.join(rows)+'\\n')
''')
    acp.chmod(0o755)
    binary=root/"storage"
    modules=["native/storage/mast.c","native/storage/shares.c","native/storage/runtime.c","native/samba/config.c",
             "native/common/config.c","native/common/worker.c","native/common/process.c","native/common/parent.c","native/common/acp.c"]
    compile_modules(binary, modules,
                    flags=(f'-DTC_FLASH_CONFIG_PATH="{config}"', f'-DTC_ACP_PATH="{acp}"',
                           f'-DTC_VOLUMES_ROOT="{root}"', "-I", str(ROOT / "build/native")),
                    extra_sources=(ROOT / "tests/native/unit/test_storage_runtime.c",))
    return root,config,binary


@pytest.fixture
def storage(storage_tools):
    root,config,binary=storage_tools
    for name in ['dk2','dk3','dk4']:
        path=root/name
        shutil.rmtree(path,ignore_errors=True)
        path.mkdir()
    mounts=root/'mounts';mounts.write_text('')
    claims=root/'claims';claims.write_text('')
    config.write_text('DISKD_USE_VOLUME_ATTEMPTS=1\nDISKD_USE_VOLUME_MOUNT_TIMEOUT_SECONDS=0\n'+named())
    disks=[dict(deviceName='sd0',builtin=True,partitions=[dict(deviceName='dk2',name='Data',format='hfs',users=1,uuid=INTERNAL.bytes)]),
           dict(deviceName='sd1',partitions=[dict(deviceName='dk3',name='USB',format='hfs',users=1,uuid=USB.bytes)])]
    def run(*args,fail=0,**env):
        return subprocess.run([str(binary),*args],input=plistlib.dumps(disks),capture_output=True,timeout=10,
                              env={**os.environ,'TC_TEST_MOUNTS':str(mounts),'CLAIMS':str(claims),'CLAIM_FAIL':str(int(fail)),**env})
    return root,config,mounts,claims,disks,run


def payload(root,device):
    home=root/device/'.samba4';home.mkdir();(home/'private').mkdir()
    (home/'smbd').write_bytes(b'fake executable payload');(home/'smbd').chmod(0o755)
    return home


def chosen(result):
    '''The payload the pass found (None for none), its retry bits, and whether
    it is definitely nowhere.'''
    assert result.returncode==0,result.stderr
    first=result.stdout.decode().splitlines()[0].split()
    last=dict(part.split('=') for part in result.stdout.decode().splitlines()[-1].split())
    return first[1].removeprefix('payload=') or None,int(last['retry']),int(last['absent'])


def test_new_volumes_claimed_once_and_internal_payload_preferred(storage):
    root,_,_,claims,_,run=storage
    selected=payload(root,'dk2');payload(root,'dk3')
    first=run();assert first.returncode==0,first.stderr
    assert f'available=3 payload={selected} shares=2'.encode() in first.stdout
    assert claims.read_text().splitlines()==[str(root/'dk2'),str(root/'dk3')]
    # Each share's folder exists; the Time Machine marker is Apple's diskd's
    # to write (build/native/README.md, F20), never ours.
    assert (root/'dk2/ShareRoot').is_dir() and not (root/'dk3/ShareRoot').exists()
    assert not list(root.glob('dk*/**/.com.apple.timemachine.supported'))
    claims.write_text('')
    second=run('already-active');assert second.returncode==0,second.stderr
    assert claims.read_text()==''


def test_users_zero_reclaims_unchanged_apple_volume(storage):
    root,_,mounts,claims,disks,run=storage
    payload(root,'dk2');mounts.write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    disks[0]['partitions'][0]['users']=0
    result=run('already-active');assert result.returncode==0,result.stderr
    assert claims.read_text().splitlines()==[str(root/'dk2')]


def test_activation_failure_never_writes_to_unmounted_directories(storage):
    root,_,_,_,_,run=storage
    payload(root,'dk2')
    result=run(fail=True);assert result.returncode==0,result.stderr
    assert b'available=0 payload= shares=0' in result.stdout
    assert not (root/'dk2/ShareRoot').exists()
    assert not list((root/'dk3').iterdir())


def test_activation_failure_logs_the_error_acp_printed(storage):
    root,_,_,_,_,run=storage
    # acp exits 22 for every failed RPC; only its stderr line names the cause.
    result=run(fail=1);assert result.returncode==0,result.stderr
    assert result.stderr.count(f'storage: claim {root}/dk2 failed: ### RPC function "diskd.useVolume" failed: -6727\n'.encode()) == 1, result.stderr
    assert b'<plist>' not in result.stderr
    result=run(fail=2);assert result.returncode==0,result.stderr
    assert f'storage: claim {root}/dk2 failed: acp printed no error\n'.encode() in result.stderr


def test_readonly_volume_excluded_and_external_payload_used(storage):
    root,config,mounts,_,_,run=storage
    payload(root,'dk2');selected=payload(root,'dk3');config.write_text(named(USB))
    mounts.write_text(f'{root}/dk2 dk2 0\n{root}/dk3 dk3 1\n')
    result=run('already-active');assert result.returncode==0,result.stderr
    assert f'available=2 payload={selected} shares=1'.encode() in result.stdout
    assert not (root/'dk2/ShareRoot').exists()


def test_root_option_and_missing_disabled_rsync_do_not_hide_valid_payload(storage):
    root,config,_,_,_,run=storage
    home=payload(root,'dk2');config.write_text('INTERNAL_SHARE_USE_DISK_ROOT=1\n'+named())
    result=run();assert result.returncode==0,result.stderr
    assert f'payload={home}'.encode() in result.stdout
    assert not (root/'dk2/ShareRoot').exists()
    assert not (root/'dk2/.com.apple.timemachine.supported').exists()


def test_apples_time_machine_markers_are_left_as_they_are(storage):
    # Apple's diskd writes the marker into a ShareRoot it mounts, and older
    # releases wrote it at every share root: whatever is there, a file or a
    # link, is left alone and does not hold the volume back.
    root,_,_,_,_,run=storage
    selected=payload(root,'dk2')
    (root/'dk2/ShareRoot').mkdir()
    apple=root/'dk2/ShareRoot/.com.apple.timemachine.supported';apple.write_bytes(b'')
    protected=root/'protected';protected.write_text('preserve')
    link=root/'dk3/.com.apple.timemachine.supported';link.symlink_to(protected)
    result=run();assert result.returncode==0,result.stderr
    assert f'available=3 payload={selected} shares=2'.encode() in result.stdout
    assert apple.read_bytes()==b'' and link.is_symlink() and protected.read_text()=='preserve'


def test_retained_guard_rejects_replaced_root_at_same_path(storage):
    root, _, mounts, _, _, run = storage
    mounts.write_text(f'{root}/dk2 dk2 1\n')
    result = run('guard')
    assert result.returncode == 0, result.stderr


def test_partial_payload_retry_maps_cache_by_identity_not_inventory_order(storage):
    root,_,_,_,_,run=storage
    home=payload(root,'dk2');payload(root,'dk3')
    (home/'private').rmdir()
    result=run('retry-cache')
    assert result.returncode==0,result.stderr
    assert chosen(result)==(None,0,1) and b'available=3 payload= shares=2' in result.stdout


@pytest.mark.parametrize('ours,theirs,volume',[('dk2','dk3',INTERNAL),('dk3','dk2',USB)])
def test_only_the_volume_the_config_names_is_looked_at_for_the_payload(storage,ours,theirs,volume):
    # Another disk can hold an old copy that an install could not delete. The
    # internal disk gets no preference, and what is wrong with the other copy
    # does not matter.
    root,config,_,_,_,run=storage
    selected=payload(root,ours);old=payload(root,theirs);config.write_text(named(volume))
    assert chosen(run())==(str(selected),0,0)
    (old/'private').rmdir()
    result=run()
    assert chosen(result)==(str(selected),0,0) and b'payload inspection' not in result.stderr


def test_a_copy_on_another_volume_is_never_used_even_alone(storage):
    # On another disk or on another volume of the same disk: the disk an
    # install moved Samba away from comes back, or the named one was erased.
    root,config,_,_,disks,run=storage
    disks[0]['partitions'].append(dict(deviceName='dk4',name='More',format='hfs',users=1,uuid=bytes([0x33])*16))
    payload(root,'dk3');payload(root,'dk4')
    result=run()
    assert chosen(result)==(None,0,1)
    # The shares do not depend on a payload.
    assert b'shares=3' in result.stdout


def test_a_named_volume_that_is_not_listed_is_absent_until_it_is_back(storage):
    root,_,_,_,disks,run=storage
    home=payload(root,'dk2');payload(root,'dk3')
    internal=disks.pop(0)
    assert chosen(run())==(None,0,1)
    disks.append(internal) # and late in the list
    assert chosen(run())==(str(home),0,0)


NOT_NAMED=[
    ('no-lines',dict.fromkeys(('TC_PAYLOAD_VOLUME','TC_SMBD_CRC32','TC_RSYNC_CRC32'))),
    ('no-volume',{'TC_PAYLOAD_VOLUME':None}),('empty-volume',{'TC_PAYLOAD_VOLUME':''}),
    ('volume-too-long',{'TC_PAYLOAD_VOLUME':str(INTERNAL)+'0000'}),
    ('volume-cut-short',{'TC_PAYLOAD_VOLUME':str(INTERNAL)[:-1]}),
    *((f'{name}-{why}',{f'TC_{name}_CRC32':value}) for name in ('SMBD','RSYNC') for why,value in (
        ('missing',None),('empty',''),('not-hex','0123456g'),('too-short','0123456'),('too-long','012345678'))),
]


@pytest.mark.parametrize('changed',[lines for _,lines in NOT_NAMED],ids=[name for name,_ in NOT_NAMED])
def test_a_record_without_all_three_lines_names_no_payload(storage,changed):
    # Never a copy that cannot be checked, and never a wait without a verdict.
    root,config,_,_,_,run=storage
    payload(root,'dk2');payload(root,'dk3');config.write_text(named(**changed))
    assert chosen(run())==(None,0,1)


def test_a_volume_without_a_uuid_is_never_the_one_an_empty_name_means(storage):
    root,config,_,_,disks,run=storage
    del disks[0]['partitions'][0]['uuid']
    payload(root,'dk2');config.write_text(named(TC_PAYLOAD_VOLUME=''))
    assert chosen(run())==(None,0,1)


def not_executable(home):(home/'smbd').chmod(0o644)
def a_folder_for_smbd(home):(home/'smbd').unlink();(home/'smbd').mkdir()
def no_private_folder(home):(home/'private').rmdir()
def a_file_for_private(home):no_private_folder(home);(home/'private').write_text('')
INCOMPLETE=[not_executable,a_folder_for_smbd,no_private_folder,a_file_for_private]


@pytest.mark.parametrize('broken',INCOMPLETE,ids=lambda f:f.__name__)
def test_an_incomplete_payload_is_inspected_again(storage,broken):
    root,_,_,_,_,run=storage
    broken(payload(root,'dk2'));payload(root,'dk3')
    result=run()
    assert chosen(result)==(None,1,0)
    assert f'root={root}/dk2 stage=payload inspection'.encode() in result.stderr


@pytest.mark.parametrize('waits',['read-only','not claimed'])
def test_a_named_volume_that_is_not_ready_is_not_absent(storage,waits):
    # It may yet hold the payload, whatever the other disk does.
    root,_,mounts,_,_,run=storage
    payload(root,'dk2');payload(root,'dk3')
    mounts.write_text((f'{root}/dk2 dk2 0\n' if waits=='read-only' else '')+f'{root}/dk3 dk3 1\n')
    result=run('already-active',fail=waits!='read-only')
    assert chosen(result)==(None,0,0) and b'available=2' in result.stdout


@pytest.mark.parametrize('trouble',['read-only','not claimed'])
def test_another_disks_trouble_does_not_hide_that_the_payload_is_gone(storage,trouble):
    root,_,mounts,_,_,run=storage
    payload(root,'dk3')
    mounts.write_text(f'{root}/dk2 dk2 1\n'+(f'{root}/dk3 dk3 0\n' if trouble=='read-only' else ''))
    result=run('already-active',fail=trouble!='read-only')
    assert chosen(result)==(None,0,1) and b'available=1' in result.stdout


def test_a_folder_without_smbd_is_no_payload(storage):
    # As an Uninstall that kept another tool's files, or an interrupted
    # install, leaves it.
    root,_,_,_,_,run=storage
    (payload(root,'dk2')/'smbd').unlink()
    assert chosen(run())==(None,0,1)


OTHER=uuid.UUID(bytes=bytes([0x44])*16)


def installed(root,config,disks,device,**changed):
    '''An install on that device, whose volume then came back with another
    UUID. A second disk of its kind, dk4, is there too, without a payload.'''
    home=payload(root,device);builtin=device=='dk2'
    config.write_text(named(OTHER,**{'TC_PAYLOAD_DISK':'internal' if builtin else 'usb',
                                     'TC_SMBD_CRC32':f"{zlib.crc32((home/'smbd').read_bytes()):08x}",**changed}))
    disks.append(dict(deviceName='sd2',builtin=builtin,partitions=[
        dict(deviceName='dk4',name='More',format='hfs',users=1,uuid=bytes([0x33])*16)]))
    return home


@pytest.mark.parametrize('first',[True,False])
@pytest.mark.parametrize('device',['dk2','dk3'])
def test_the_disk_with_the_deployed_smbd_is_found_under_a_new_uuid(storage,device,first):
    root,config,_,_,disks,run=storage
    home=installed(root,config,disks,device)
    if not first:disks.reverse()
    assert chosen(run())==(str(home),0,0)
    # Another release's copy on a disk of that kind, before it or after it,
    # is not what deploy wrote.
    (payload(root,'dk4')/'smbd').write_bytes(b'an older release')
    assert chosen(run())==(str(home),0,0)
    # Alone it does not run either.
    shutil.rmtree(home)
    assert chosen(run())==(None,0,1)


def test_the_volume_with_the_uuid_goes_first_and_alone(storage):
    root,config,_,_,disks,run=storage
    copy=installed(root,config,disks,'dk3')
    disks[2]['partitions'][0]['uuid']=OTHER.bytes
    # Listed, it is the one: the same files elsewhere do not stand in.
    assert chosen(run())==(None,0,1)
    home=payload(root,'dk4')
    assert chosen(run())==(str(home),0,0)
    disks.pop()
    assert chosen(run())==(str(copy),0,0)


@pytest.mark.parametrize('kind',['internal','',None,'USB'])
def test_the_same_files_on_the_other_kind_of_disk_never_run(storage,kind):
    # An install left them on the USB disk before it moved to the internal
    # one, or the record does not say which kind it was.
    root,config,_,_,disks,run=storage
    installed(root,config,disks,'dk3',TC_PAYLOAD_DISK=kind)
    result=run()
    assert chosen(result)==(None,0,1) and b'payload inspection' not in result.stderr


@pytest.mark.parametrize('broken',INCOMPLETE,ids=lambda f:f.__name__)
def test_an_incomplete_payload_under_another_uuid_counts_as_none(storage,broken):
    # It may be any disk's: a retry would wake that disk again and again, and
    # hold back the verdict doctor reports.
    root,config,_,_,disks,run=storage
    broken(installed(root,config,disks,'dk3'))
    result=run()
    assert chosen(result)==(None,0,1) and b'payload inspection' not in result.stderr


def test_a_disk_that_cannot_read_an_unnamed_smbd_counts_as_one_without_it(storage):
    root,config,_,_,disks,run=storage
    home=installed(root,config,disks,'dk3')
    assert chosen(run(TC_TEST_EIO=f'{home}/smbd'))==(None,0,1)


@pytest.mark.parametrize('waits',['read-only','not claimed'])
def test_a_disk_of_the_kind_that_is_not_ready_may_yet_hold_the_payload(storage,waits):
    root,config,mounts,_,disks,run=storage
    installed(root,config,disks,'dk3')
    mounts.write_text(f'{root}/dk2 dk2 1\n{root}/dk4 dk4 1\n'+(f'{root}/dk3 dk3 0\n' if waits=='read-only' else ''))
    assert chosen(run('already-active',fail=waits!='read-only'))==(None,0,0)
