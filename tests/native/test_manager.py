"""Run the actual manager with fake Apple observations and real owned children.

The fixtures replace only appliance interfaces (ACP, ps/fstat, mounted volumes,
and daemon executables). Fork/exec, groups, signals, file staging, reloads,
configuration publication, and the manager select loop remain real.
"""
import errno
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
import zlib

import pytest
from tests.executables import write_executable
from tests.loopback import has_ipv6_loopback
from tests.native.build import compile_service, header_define
from tests.processes import signal_if_ours
from timecapsulesmb.device import probe
from timecapsulesmb.services.deploy import payload_record


# This host build shortens the manager's waits; the device keeps the defaults.
# tests/native/unit/test_storage_settle.c pins the device settle and retry.
TIMINGS=dict(
    TC_STORAGE_SETTLE_MS=500,   # device 5 s
    TC_STORAGE_RETRY_MS=500,    # device 5 s; automatic retries back off 1x, 3x, then 12x
    INVENTORY_MS=1000,          # device 10 s: how often MaSt is read
    JOB_RETRY_MS=500,           # device 5 s
    TC_PAYLOAD_RECHECK_MS=3000, # device 30 s
    TC_STALE_KILL_MS=2000,      # device 10 s
    TC_ROLE_READY_MS=4000,      # device 120 s; doubled per restart for missing listeners
    TC_ROLE_READY_MAX_MS=16000, # device 1 h
    TC_ROLE_STEADY_MS=3000,     # device 10 min
    # device 24 h: the longest a restart waits for clients. Long here too, so
    # only test_a_wait_for_clients_ends_at_its_ceiling waits it out.
    TC_ROLE_DEFER_MAX_MS=30000,
    TC_ROLE_RELAUNCH_MS=500,    # device 5 s
    # test_stall_while_stopping_is_still_recovered injects a stall after the
    # stop begins; its raise and wake (about 1 s) must land before the drain ends.
    TC_CHILD_GRACE_MS=5000,     # device 10 s
    # The manager's loop wakes, and samples, at least this often.
    TC_MANAGER_PASS_MS=250,      # device 1 s
    TC_BUFSTALL_SAMPLE_MS=250,   # device 1 s
    TC_BUFSTALL_TRIGGER_MS=500,  # device 5 s
    TC_BUFSTALL_QUIET_MS=1000,   # device 10 s
    TC_BUFSTALL_HOLD_MS=3000,    # device 60 s
    # Outlasts test_buffer_stall_raises_wakes_in_process_and_restores_after_the_stall's
    # second episode, which must not be reported again.
    TC_BUFSTALL_REPORT_MS=8000,  # device 1 hour after delivery
    TC_STUCK_MS=1000,            # device 120 s
    TC_STUCK_REPORT_MS=3000,     # device 300 s
    # A role that exits waits this, doubled per exit; repeated damage tests
    # go through several exits.
    TC_ROLE_RETRY_MS=100,        # device 1 s
    TC_UNMOUNTED_MS=2000,        # device 600 s; whole seconds: tests compare the logged "for N s"
    ONCE_REPORTS=2,              # device 24: test_a_full_once_report_list_sends_no_new_report fills it
    # Checks of files the disk could not read double from 12x
    # TC_STORAGE_RETRY_MS (6 s here) up to this.
    TC_UNREADABLE_MAX_MS=12000,  # device 1 day
    TC_LOCKS_CHECK_MS=200,       # device 5 s
    # The refill test's quiet window lasts about 3 s; this leaves it 5x.
    TC_LOCKS_RESET_GAP_MS=15000, # device 10 min
    # A fake ACPd listener answers at once; an unanswered read waits this out.
    TC_ACPD_READ_MS=3000,        # device 15 s
    TC_DISKD_WATCH_MS=500,       # device 30 s
    TC_DISKD_WATCH_FAST_MS=2000, # device 5 min
    TC_DISKD_WATCH_SLOW_MS=4000, # device 10 min
    TC_DISKD_WATCH_REPORT_MS=3000, # device 60 s
    TC_ACPD_QUIET_MS=500,        # device 3 s
)

CHILD = '''
import json,os,signal,sys,time,select
from pathlib import Path
role=sys.argv[1] if Path(sys.argv[0]).name=='roles' else Path(sys.argv[0]).name
if role=='stock-diskd':role='diskd'
log=Path(os.environ['TC_TEST_ROOT'])/'events'
def event(kind,**extra):
    # Events from different children need one clock origin; macOS Python 3.9's
    # time.monotonic() starts separately in each process.
    row=dict(kind=kind,role=role,pid=os.getpid(),ppid=os.getppid(),group=os.getpgrp(),args=sys.argv[1:],at=time.clock_gettime(time.CLOCK_MONOTONIC),**extra)
    if role=='smbd' and kind=='start':
        # What smbd's own-name lookups would have found when it started.
        hosts=Path(os.environ['TC_TEST_ROOT'])/'hosts'
        row['hosts']=hosts.read_text() if hosts.is_file() else None
    if role=='smbd' and kind in ('start','reload'):
        # The NetBIOS name this smbd started or reloaded with.
        conf=Path(os.environ['TC_TEST_ROOT'])/'ram/etc/smb.conf'
        names=[line.split('=',1)[1].strip() for line in (conf.read_text().splitlines() if conf.is_file() else [])
               if line.strip().startswith('netbios name')]
        row['netbios']=names[0] if names else None
    if role=='smbd' and kind=='start':
        # The sysctls this smbd started under, including the untouched pool.
        kern=Path(os.environ['TC_TEST_ROOT'])/'kern'
        for name in ('sbmax','maxfiles','maxproc','sendbuf_auto','sendbuf_max','nmbclusters'):
            row[name]=(kern/name).read_text().split()[0] if (kern/name).is_file() else None
    with log.open('a') as f:f.write(json.dumps(row)+'\\n')
# Like a RAM copy damaged after staging verified it: the program damages its
# own image and crashes before it serves. smbd-corrupt counts the times left.
corrupt=Path(os.environ['TC_TEST_ROOT'])/'smbd-corrupt'
if role=='smbd' and corrupt.exists() and int(corrupt.read_text())>0:
    corrupt.write_text(str(int(corrupt.read_text())-1))
    image=bytearray(Path(sys.argv[0]).read_bytes());image[len(image)//2]^=1
    Path(sys.argv[0]).write_bytes(bytes(image))
    event('corrupted');sys.exit(1)
# Like smbd still starting up: no signal handlers yet, so SIGHUP kills it.
while role=='smbd' and (Path(os.environ['TC_TEST_ROOT'])/'smbd-hold').exists():time.sleep(.05)
def stopped(sig,frame):
    event('stop')
    sys.exit(0)
signal.signal(signal.SIGTERM,stopped)
# Like a Samba worker stuck in the kernel: ignores SIGTERM and its parent's exit.
stuck=role=='smbd' and (Path(os.environ['TC_TEST_ROOT'])/'smbd-ignore-term').exists()
if stuck:signal.signal(signal.SIGTERM,signal.SIG_IGN)
signal.signal(signal.SIGHUP,lambda sig,frame:event('reload'))
# Like the program exiting on its own with some status: the next start exits
# with the status this file holds. Read before the start event, so a start a
# test has seen has already passed this check and a file the test writes
# after it reaches the next start, not this one.
own=Path(os.environ['TC_TEST_ROOT'])/f'{role}-exit-status'
if own.exists():
    status=int(own.read_text());own.unlink();event('start');sys.exit(status)
event('start')
# smbd-worker: a worker in smbd's group that ignores SIGTERM, as one stuck in
# the kernel would, so the group drains after its leader is gone.
if role=='smbd' and (Path(os.environ['TC_TEST_ROOT'])/'smbd-worker').exists() and os.fork()==0:
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
    event('worker')
    while True:time.sleep(1)
# A diskd that dies before it is listed, so no probe can answer it and
# reset the manager's backoff.
if role=='diskd' and (Path(os.environ['TC_TEST_ROOT'])/'diskd-fail').exists():sys.exit(7)
if role=='diskd':
    # The process table the manager reads in place of the kernel's
    # (proctable.h); dropped once this PID is gone.
    procs=Path(os.environ['TC_TEST_ROOT'])/'procs'
    command=' '.join(['/sbin/diskd',*sys.argv[1:]])
    # The reader skips names starting with a dot, so it never sees this row twice.
    (procs/f'.diskd-{os.getpid()}.new').write_text(
        f'live {os.getpid()} {os.getppid()} {os.getpgrp()} 3 0x80 0 0 select diskd {command}\\n')
    os.replace(procs/f'.diskd-{os.getpid()}.new',procs/f'diskd-{os.getpid()}')
# telemetry-worker: a child in the daemon's group that ignores SIGTERM and,
# as the daemon's acp children do, reads /dev/null rather than the report
# channel, so the group outlives a crashed daemon until the SIGKILL.
if role=='telemetry' and '--daemon' in sys.argv and (Path(os.environ['TC_TEST_ROOT'])/'telemetry-worker').exists() \
        and os.fork()==0:
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
    null=os.open(os.devnull,os.O_RDWR);os.dup2(null,0)
    event('worker')
    while True:time.sleep(1)
if role=='telemetry' and '--daemon' in sys.argv:
    # The daemon's report channel, its stdin (linechan.h): each report the
    # manager hands over is recorded, then answered "delivered" (report-hold
    # delays that, like a POST retrying through an outage). A nonzero
    # report-exit makes the daemon exit with that status instead, the
    # report unanswered, as a daemon that dies does; report-answer-exit
    # makes it exit right after it answers. report-bogus makes it write
    # lines that answer nothing before each answer; report-bogus-exit (once:
    # the daemon removes it) writes them and exits 3 without answering, and
    # report-partial-exit (once too) part of an answer with no newline, then
    # exits 3.
    root=Path(os.environ['TC_TEST_ROOT']);pending=b''
    while True:
        if not select.select([0],[],[],0.1)[0]:continue
        data=os.read(0,128)
        if not data:event('eof');break
        pending+=data
        while b'\\n' in pending:
            line,pending=pending.split(b'\\n',1)
            word,token,reason=line.decode().split(' ',2)
            event('report',reason=reason,token=token)
            junk=b'delivered ffffffffffffffff\\nnot a line\\n'
            if (root/'report-bogus').exists():os.write(0,junk)
            for toggle,written in (('report-bogus-exit',junk),('report-partial-exit',b'deliv')):
                if (root/toggle).exists():
                    (root/toggle).unlink();os.write(0,written)
                    event('report-done',status=3,reason=reason,token=token);sys.exit(3)
            while (root/'report-hold').exists():time.sleep(.05)
            # The manager hands one report at a time: a line already here
            # came while this one was unanswered (or the channel closed).
            if b'\\n' in pending or select.select([0],[],[],0)[0]:event('handed-while-held',token=token)
            status=int((root/'report-exit').read_text()) if (root/'report-exit').exists() else 0
            event('report-done',status=status,reason=reason,token=token)
            if status:sys.exit(status)
            os.write(0,f'delivered {token}\\n'.encode())
            if (root/'report-answer-exit').exists():sys.exit(3)
    sys.exit(0)
if role=='diskd':
    root=Path(os.environ['TC_TEST_ROOT'])
    if (root/'mounts-after-diskd').exists():
        (root/'mounts').write_text((root/'mounts-after-diskd').read_text())
    # A diskd that dies this many seconds after it starts.
    if (root/'diskd-lifetime').exists():
        time.sleep(float((root/'diskd-lifetime').read_text()));event('exit');sys.exit(1)
while True:
    if role=='diskd' or stuck:time.sleep(.1);continue
    if select.select([0],[],[],0.1)[0] and not os.read(0,128):
        event('eof');break
'''


@pytest.fixture(scope='module')
def manager_tools(tmp_path_factory,request):
    # A test can pass extra compiler flags, such as -D__ARMEB__ for the
    # big-endian NetBSD 4 build, by parametrizing this fixture indirectly.
    extra_flags=getattr(request,'param',())
    root=tmp_path_factory.mktemp('manager-native')
    def executable(name,code):
        # Every worker's fake tools are the same file (tests/executables.py).
        return write_executable(root/name,f'#!{sys.executable}\n'+code)
    # Not shared: the manager locks the image it runs from (TC_SERVICE_BIN),
    # and a worker's lock must not hold off another worker's manager.
    (root/'roles').write_text(f'#!{sys.executable}\n'+CHILD)
    (root/'roles').chmod(0o755)
    # A file of its own rather than a hard link to the cross-worker
    # executable cache: tests rename and replace it.
    (root/'diskd').write_text(f'#!{sys.executable}\n'+CHILD)
    (root/'diskd').chmod(0o755)
    executable('atactl','''
import os,sys,json
from pathlib import Path
# NetBSD resolves bare wdN names to the raw disk. An absolute block-device
# path fails to open while its HFS volume is mounted (issue #360).
# It refuses a timer of 1-4 s or over 5.5 hours.
root=Path(os.environ['TC_TEST_ROOT']);seconds=int(sys.argv[3])
result=1 if sys.argv[1].startswith('/dev/') or 0<seconds<5 or seconds>19800 or (root/'atactl-fails').exists() else 0
with (Path(os.environ['TC_TEST_ROOT'])/'events').open('a') as out:
    out.write(json.dumps(dict(kind='command',role='ata',args=sys.argv[1:],result=result))+'\\n')
if result:print('atactl: '+sys.argv[1]+': refused',file=sys.stderr)
sys.exit(result)
''')
    executable('acp','''
import os,sys,time
from pathlib import Path
root=Path(os.environ['TC_TEST_ROOT'])
key=sys.argv[-1]
if (root/'record-acp').exists():
    import json
    with (root/'events').open('a') as out:
        out.write(json.dumps(dict(kind='command',role='acp',pid=os.getpid(),ppid=os.getppid(),group=os.getpgrp(),key=key,
                                  method=sys.argv[2] if sys.argv[1:2]==['rpc'] else None,at=time.monotonic()))+'\\n')
if key=='syNm' and (root/'bad-name').exists():sys.exit(1)
if key=='syPW' and (root/'bad-auth').exists():sys.exit(1)
if key=='MaSt':
    if (root/'slow-mast').exists():time.sleep(60)
    if (root/'bad-mast').exists():sys.exit(1)
    if (root/'mast-hold').exists():
        import json
        with (root/'events').open('a') as out:
            out.write(json.dumps(dict(kind='blocked',role='inventory',pid=os.getpid()))+'\\n')
        # Until the hold is gone, or another one is asked for.
        def hold():
            try:return (root/'mast-hold').read_text()
            except FileNotFoundError:return None
        first=hold()
        while first is not None and hold()==first:time.sleep(.05)
    captured=(root/'inventory').read_text()
    if (root/'claim-counts').exists():
        import json,plistlib
        disks=plistlib.loads(captured.encode())
        counts=json.loads((root/'claim-counts').read_text())
        for disk in disks:
            for part in disk['partitions']:
                part['users']=counts.get('path:s:'+str(root/part['deviceName']),0)
        captured=plistlib.dumps(disks).decode()
    print(captured);sys.exit(0)
if sys.argv[1:3]==['rpc','diskd.getVolumeCounts']:
    if (root/'missing-rpc').exists():
        # acp's own line, after another one when the test asks for noise.
        if (root/'missing-rpc').read_text():print((root/'missing-rpc').read_text(),file=sys.stderr)
        print('### RPC function "diskd.getVolumeCounts" failed: -6727',file=sys.stderr)
        sys.exit(22)
    if (root/'probe-fail').exists():
        print((root/'probe-fail').read_text(),file=sys.stderr);sys.exit(1)
    if (root/'diskd-probe-hold').exists():
        import json
        if (root/'diskd-probe-ignore-term').exists():
            # Like acp waiting on ACPd: a stopped probe stays until the grace kill.
            import signal;signal.signal(signal.SIGTERM,signal.SIG_IGN)
        with (root/'events').open('a') as out:
            out.write(json.dumps(dict(kind='blocked',role='diskd-probe'))+'\\n')
        while (root/'diskd-probe-hold').exists():time.sleep(.05)
    print((root/'diskd-reply').read_text() if (root/'diskd-reply').exists()
          else '<dict><key>status</key><integer>0</integer><key>outputs</key><dict>'
               '<key>afpCount</key><integer>0</integer><key>smbCount</key><integer>0</integer></dict></dict>')
    sys.exit(0)
if sys.argv[1:3]==['rpc','diskd.useVolume']:
    if (root/'hold-activation').exists():
        import json
        def event(kind):
            with (root/'events').open('a') as out:
                out.write(json.dumps(dict(kind=kind,role='activation',pid=os.getpid()))+'\\n')
        event('blocked')
        while (root/'hold-activation').exists():time.sleep(.05)
        event('released')
    failed=root/'fail-claim'
    if failed.exists() and failed.read_text() in sys.argv[-1]:
        print('### RPC function "diskd.useVolume" failed: -6727',file=sys.stderr)
        sys.exit(22)
    counter=root/'claim-counts'
    if counter.exists():
        import json
        counts=json.loads(counter.read_text());counts[key]=counts.get(key,0)+1
        pending=counter.with_suffix('.new')
        pending.write_text(json.dumps(counts));pending.replace(counter)
    if (root/'claim-status').exists():
        status=(root/'claim-status').read_text().strip()
        print('<dict><key>status</key><integer>'+status+'</integer></dict>')
        sys.exit(0)
    print('<dict><key>status</key><integer>0</integer></dict>')
    sys.exit(0)
print({'syNm':(root/'name').read_text() if (root/'name').exists() else 'Capsule','syAP':'116','syAM':'TimeCapsule6,116','syPW':'password'}[key])
''')
    executable('fstat','''
import json,os,sys
from pathlib import Path
root=Path(os.environ['TC_TEST_ROOT'])
pid=int(sys.argv[-1])
if (root/'record-fstat').exists():
    with (root/'events').open('a') as out:out.write(json.dumps(dict(kind='command',role='fstat',pid=pid))+'\\n')
# fstat-fails: no probe can read a program's sockets.
if (root/'fstat-fails').exists():sys.exit(1)
if not (root/'no-listener').exists():
    os.kill(pid,0)
    # A listener makes smbd ready, and the manager then reloads it with
    # SIGHUP. A fake daemon logs its start event after installing its
    # handlers; until then SIGHUP kills it, so it is not listening yet. On a
    # loaded host the manager can probe before the fake gets that far.
    # Each program's own sockets, so the audit must probe the right port.
    roles={row['role'] for row in map(json.loads,(root/'events').read_text().splitlines())
           if row['kind']=='start' and row['pid']==pid}
    if 'smbd' in roles:
        print('root smbd 1 3* internet stream tcp deadbeef *:445')
        # smbd-no-ipv6-probes: that many probes find no IPv6 listener, then
        # it is back by itself, so a test never races the grace.
        counted=root/'smbd-no-ipv6-probes'
        skip=counted.exists() and int(counted.read_text())>0
        if skip:counted.write_text(str(int(counted.read_text())-1))
        if not (root/'no-ipv6').exists() and not skip:print('root smbd 1 4* internet6 stream tcp deadbeef *:445')
    if 'rsync' in roles:
        print('root rsync 1 5* internet stream tcp deadbeef *:873')
        if not (root/'rsync-no-ipv6').exists():print('root rsync 1 6* internet6 stream tcp deadbeef *:873')
''')
    binary=compile_service(root/'manager',flags=[
        f'-DTC_SERVICE_BIN="{root}/roles"',f'-DTC_RAM_ROOT="{root}/ram"',f'-DTC_HOSTS_PATH="{root}/hosts"',
        f'-DTC_FLASH_CONFIG_PATH="{root}/config"',f'-DTC_VOLUMES_ROOT="{root}"',
        f'-DTC_ACP_PATH="{root}/acp"',f'-DTC_DISKD_PATH="{root}/diskd"',
        f'-DTC_DISKD_STOCK="{root}/stock-diskd"',f'-DTC_ATACTL_PATH="{root}/atactl"',f'-DTC_FSTAT_PATH="{root}/fstat"',
        f'-DTC_BUFWAKE_DIR="{root}/wake"',f'-DTC_LOCKS_ROOT="{root}/locks"',
        *(f'-D{name}={value}' for name,value in TIMINGS.items()),
        *extra_flags,
    ])
    return root,binary


@pytest.fixture
def manager(manager_tools):
    root,binary=manager_tools
    for path in ('ram','dk2','dk3','procs','kern','locks'):
        shutil.rmtree(root/path,ignore_errors=True)
    hosts=root/'hosts'
    if hosts.is_dir():hosts.rmdir()
    else:hosts.unlink(missing_ok=True)
    for name in ('claim-status','claim-counts','bad-mast','bad-name','bad-auth','name','slow-mast','no-listener','no-ipv6','diskd-absent','diskd-fail','record-acp','fail-claim','record-audit','record-fstat','smbd-hold','hold-activation',
                 'mounts-after-diskd','diskd-probe-hold','diskd-probe-ignore-term','diskd-reply','missing-rpc','probe-fail','stock-diskd',
                 'diskd-lifetime','mast-hold','no-acpd',
                 'bufcache','bufcache.writes','bufcache.wakes','bufcache.tmp','bufcache.new','fork-fail','smbd-ignore-term',
                 'report-hold','report-exit','report-answer-exit','report-bogus','report-bogus-exit','report-partial-exit','report-short','report-invalid','titles','trace','rsync-no-ipv6','fstat-fails','smbd-no-ipv6-probes','connections','audit-fail','smbd-worker','smbd-corrupt','smbd-exit-status','rsync-exit-status','discovery-exit-status','disk-events','audit-hold'):
        (root/name).unlink(missing_ok=True)
    (root/'wake').mkdir(exist_ok=True)
    (root/'procs').mkdir()
    (root/'kern').mkdir()
    (root/'locks').mkdir()
    kern(root,**APPLE_KERN,**APPLE_TCP)
    (root/'ram/var').mkdir(parents=True)
    (root/'dk2/.samba4/private').mkdir(parents=True)
    (root/'dk3').mkdir()
    image=root/'dk2/.samba4/smbd'
    image.write_text(f'#!{sys.executable}\n'+CHILD);image.chmod(0o755)
    (root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    deploy_checksum(root)
    (root/'events').write_text('')
    (root/'hostname').write_text('capsule\n')
    volumes=[dict(deviceName='sd0',builtin=True,partitions=[dict(deviceName='dk2',name='Data',format='hfs',users=1,
                  uuid=bytes([0x11])*16)]),
             dict(deviceName='sd1',partitions=[dict(deviceName='dk3',name='USB',format='hfs',users=1,
                  uuid=bytes([0x22])*16)])]
    def inventory(disks): (root/'inventory').write_bytes(plistlib.dumps(disks))
    inventory(volumes)
    process=None
    def start():
        nonlocal process
        # Apple's own diskd, unless the test has the manager start one.
        if not (root/'diskd-absent').exists():
            processes(root,'apple-diskd','2 1 2 S diskd /sbin/diskd -i lo0 -d local.\n')
        # ACPd asleep with its CPU time unchanged, so quiet (README F19),
        # unless the test lists its own or removes it ('no-acpd').
        if not (root/'procs/apple-acpd').exists() and not (root/'no-acpd').exists():
            processes(root,'apple-acpd','190 1 190 S ACPd /sbin/ACPd\n')
        log=(root/'stderr').open('w')
        process=subprocess.Popen([str(binary),'manager'],
            stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True,
            env={**os.environ,'TC_TEST_ROOT':str(root),'TC_TEST_MOUNTS':str(root/'mounts'),
                 'TC_TEST_HOSTNAME':str(root/'hostname'),'TC_TEST_BUFCACHE':str(root/'bufcache'),
                 'TC_TEST_KERN':str(root/'kern'),
                 'TC_TEST_PROCS':str(root/'procs'),
                 # The established TCP connections the client count reads (inspect.h).
                 'TC_TEST_CONNECTIONS':str(root/'connections'),
                 'TC_TEST_FORK_FAIL':str(root/'fork-fail'),
                 'TC_TEST_LINE_SHORT_WRITE':str(root/'report-short'),
                 'TC_TEST_REPORT_INVALID':str(root/'report-invalid'),
                 # Lines the manager records for events no output shows (testhook.h).
                 'TC_TEST_TRACE':str(root/'trace'),
                 # A FIFO standing in for Apple's device notifications, when a
                 # test makes one (common/events.c).
                 'TC_TEST_DISK_EVENTS':str(root/'disk-events'),
                 # Holds an audit after it read its process table (manager.c).
                 'TC_TEST_AUDIT_HOLD':str(root/'audit-hold'),
                 # ACPd's listener for the acpd reads after a TERM: port 1,
                 # which nothing listens on, unless a test runs a fake.
                 'TC_TEST_ACPD_PORT':os.environ.get('TC_TEST_ACPD_PORT','1')})
        log.close()
        return process
    def events():
        return [json.loads(line) for line in (root/'events').read_text().splitlines() if line]
    def wait(predicate,timeout=15):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            values=events()
            if predicate(values):return values
            if process and process.poll() is not None:
                pytest.fail(f'manager exited {process.returncode}: {(root/"stderr").read_text()}')
            time.sleep(.05)
        pytest.fail(f'manager deadline: {events()}\n{(root/"stderr").read_text()}\n{(root/"ram/var/runtime.log").read_text() if (root/"ram/var/runtime.log").exists() else ""}')
    yield root,start,events,wait,inventory,volumes
    try:
        if process and process.poll() is None:
            process.terminate()
            try:process.wait(timeout=15)
            except subprocess.TimeoutExpired:process.kill();process.wait();pytest.fail('manager did not stop')
    finally:
        stop_recorded_children(events(),root)


def stop_recorded_children(events,root):
    # Kill the recorded children a failed test left running. SIGKILL: a stuck
    # fake ignores TERM and its parent's exit, and nothing reads events after
    # the test. A pid reaped long ago may now belong to an unrelated process.
    signal_if_ours([e['pid'] for e in events if e['kind']=='start'],root,signal.SIGKILL)


def test_teardown_kills_children_a_dead_manager_left_behind(manager):
    root,start,events,wait,_,_=manager
    # A stuck smbd outlives both SIGTERM and its manager's death.
    (root/'smbd-ignore-term').touch()
    process=start()
    smbd=smbd_starts(wait(started('smbd')))[0]
    process.kill();process.wait()
    os.kill(smbd['pid'],0)
    children=[e['pid'] for e in events() if e['kind']=='start']
    stop_recorded_children(events(),root)
    deadline=time.monotonic()+10
    while left:=[pid for pid in children if alive(pid)]:
        assert time.monotonic()<deadline,f'children survived teardown: {left}'
        time.sleep(.05)


def alive(pid):
    # An orphan waits for init to reap it; a zombie no longer runs.
    state=subprocess.run(['ps','-o','stat=','-p',str(pid)],capture_output=True,text=True).stdout.strip()
    return bool(state) and not state.startswith('Z')


def started(role):return lambda events:any(e['kind']=='start' and e['role']==role for e in events)


def processes(root,name,ps_lines,live=False,wmesg='-',slept=0,cpu_us=0,born=None):
    """Process-table rows (proctable.h) from "PID PPID PGID STATE NAME COMMAND" lines as ps prints them,
    each sleeping on `wmesg` for `slept` seconds after `cpu_us` of CPU, started at `born` if given.
    STATE R is runnable."""
    rows=[]
    for line in ps_lines.splitlines():
        pid,ppid,pgid,state,name_,command=line.split(None,5)
        stat=5 if 'Z' in state else 2 if state.startswith('R') else 3
        start='' if born is None else f' born={born}'
        rows.append(f"{'live ' if live else ''}{pid} {ppid} {pgid} {stat} 0x80 {slept} {cpu_us} {wmesg} {name_}{start} {command}")
    write_rows(root,name,rows)


def write_rows(root,name,rows):
    # Replace atomically: the manager may read the directory at any moment.
    # The reader skips names starting with a dot, so a sample taken before the
    # rename does not read these rows twice.
    (root/'procs'/f'.{name}.new').write_text(''.join(row+'\n' for row in rows))
    os.replace(root/'procs'/f'.{name}.new',root/'procs'/name)


def external(root,ps_lines,wmesg='-',slept=0,born=None):
    """Processes the manager did not start, listed while they are alive."""
    processes(root,'external',ps_lines,live=True,wmesg=wmesg,slept=slept,born=born)


# Apple's diskd idle in its event loop long enough to take its TERM (README F19).
IDLE_STOCK={'wmesg':'kqread','slept':5}


def test_supervision_direct_smb_child_and_applied_discovery(manager):
    root,start,events,wait,_,_=manager
    process=start()
    values=wait(started('smbd'))
    smb=next(e for e in values if e['kind']=='start' and e['role']=='smbd')
    assert smb['ppid']==process.pid and smb['group']==smb['pid']
    assert smb['args'][:2]==['-F','--no-process-group']
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows))
    assert (root/'ram/etc/smb.conf').is_file()
    assert '[Data]' in (root/'ram/etc/smb.conf').read_text()
    assert not any(e['role']=='telemetry' for e in values)
    os.kill(smb['pid'],signal.SIGKILL)
    wait(lambda rows:len([e for e in rows if e['role']=='smbd' and e['kind']=='start'])==2)
    process.terminate();assert process.wait(timeout=10)==0
    for item in events():
        if item['kind']=='start':
            with pytest.raises(ProcessLookupError):os.kill(item['pid'],0)


# Apple's kern. limits, and what the manager sets them to on NetBSD 6 and on
# little- and big-endian NetBSD 4. maxproc keeps user address spaces within the
# 90 the ARM pmap allocates at boot, after each build's kernel threads.
APPLE_KERN={'sbmax':262144,'maxfiles':1024,'maxproc':84}
APPLE_TCP={'sendbuf_auto':1,'sendbuf_max':262144,'nmbclusters':8192}
SMBD_KERN={'sbmax':2048*1024//8*9,'maxfiles':4096,'maxproc':90}
SMBD_TCP={'sendbuf_auto':1,'sendbuf_max':2048*1024,'nmbclusters':8192}
SMBD_KERN_NETBSD4={'sbmax':512*1024//8*9,'maxfiles':4096,'maxproc':103}
SMBD_KERN_NETBSD4_BE={'sbmax':512*1024//8*9,'maxfiles':4096,'maxproc':99}


def kern(root,**values):
    for name,value in values.items():(root/'kern'/name).write_text(f'{value}\n')


def smbd_starts(rows):return [e for e in rows if e['role']=='smbd' and e['kind']=='start']


def check_kern_limits_set_before_every_smbd_start(manager,monkeypatch,netbsd4,wanted,socket_options):
    root,start,events,wait,_,_=manager
    if netbsd4:monkeypatch.setenv('TC_TEST_NETBSD4','1')
    tcp={**APPLE_TCP,'sendbuf_auto':0}
    wanted={**wanted,**(tcp if netbsd4 else SMBD_TCP)}
    kern(root,**APPLE_KERN,**tcp)
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    assert {name:smb[name] for name in wanted}=={name:str(value) for name,value in wanted.items()}
    conf=(root/'ram/etc/smb.conf').read_text()
    actual=next(line.split('=',1)[1].strip() for line in conf.splitlines()
                if line.strip().startswith('socket options ='))
    assert actual==socket_options
    assert next(line.split('=',1)[1].strip() for line in conf.splitlines()
                if line.strip().startswith('max smbd processes ='))=='12'
    # Something set them back while smbd ran: the restarted smbd gets them again.
    kern(root,**APPLE_KERN,**tcp)
    os.kill(smb['pid'],signal.SIGKILL)
    again=smbd_starts(wait(lambda rows:len(smbd_starts(rows))==2))[1]
    assert {name:again[name] for name in wanted}=={name:str(value) for name,value in wanted.items()}


@pytest.mark.parametrize('netbsd4,wanted,socket_options',[
    (False,SMBD_KERN,'TCP_NODELAY SO_RCVBUF=2097152'),
    (True,SMBD_KERN_NETBSD4,'TCP_NODELAY SO_SNDBUF=229376 SO_RCVBUF=393216'),
],ids=['netbsd6','netbsd4-le'])
def test_kern_limits_are_set_before_every_smbd_start(manager,monkeypatch,netbsd4,wanted,socket_options):
    check_kern_limits_set_before_every_smbd_start(manager,monkeypatch,netbsd4,wanted,socket_options)


# The big-endian NetBSD 4 build: the same manager compiled as the armeb
# compiler compiles it, with __ARMEB__ defined.
@pytest.mark.parametrize('manager_tools',[('-D__ARMEB__',)],indirect=True,ids=['netbsd4-be'])
def test_big_endian_netbsd4_build_sets_its_own_maxproc(manager,monkeypatch):
    check_kern_limits_set_before_every_smbd_start(
        manager,monkeypatch,True,SMBD_KERN_NETBSD4_BE,'TCP_NODELAY SO_SNDBUF=229376 SO_RCVBUF=393216')


def test_larger_kern_limits_are_left_alone_but_maxproc_is_capped(manager):
    root,start,events,wait,_,_=manager
    # 128 is what an older release set; a larger maxproc can panic the kernel.
    kern(root,sbmax=8388608,maxfiles=16384,maxproc=128)
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    assert (smb['sbmax'],smb['maxfiles'],smb['maxproc'])==('8388608','16384','90')
    assert 'kern.' not in runtime_log(root)


@pytest.mark.parametrize('auto,ceiling',[(0,262144),(1,4*1024*1024),(1,2*1024*1024)])
def test_netbsd6_keeps_send_autosizing_with_exactly_a_2mib_ceiling(manager,auto,ceiling):
    root,start,events,wait,_,_=manager
    kern(root,sendbuf_auto=auto,sendbuf_max=ceiling)
    # Already-correct values must not need a write.
    if auto==1:(root/'kern/sendbuf_auto').chmod(0o444)
    if ceiling==2*1024*1024:(root/'kern/sendbuf_max').chmod(0o444)
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    assert {name:smb[name] for name in SMBD_TCP}=={name:str(value) for name,value in SMBD_TCP.items()}
    assert 'could not set' not in runtime_log(root)


@pytest.mark.parametrize('name',['sbmax','maxfiles','maxproc','sendbuf_auto','sendbuf_max'])
@pytest.mark.parametrize('readonly,error',[(True,'Permission denied'),(False,'No such file or directory')])
def test_smbd_starts_when_a_sysctl_cannot_be_set(manager,name,readonly,error):
    root,start,events,wait,_,_=manager
    kern(root,**APPLE_KERN,sendbuf_auto=0)
    if readonly:(root/'kern'/name).chmod(0o444)
    else:(root/'kern'/name).unlink()
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    wanted={**SMBD_KERN,**SMBD_TCP}
    prefix='kern' if name in SMBD_KERN else 'net.inet.tcp'
    wait_log(root,f'manager: could not set {prefix}.{name} to {wanted[name]}: {error}')
    # The other settings are still applied, and the pool stays unchanged.
    assert all(smb[other]==str(value) for other,value in wanted.items() if other!=name)


# The manager restarts smbd with an empty lock directory once its files take
# TC_LOCKS_RESET_BYTES (4 MiB), before a full one makes smbd abort.
LOCKS_RESET=4*1024*1024
# Within TC_LOCKS_RESET_GAP_MS of a reset, only past 4.75 MiB.
LOCKS_FULL=4864*1024
LOCKS_RESET_LOG='restarting smbd with it empty'


def locks_resets(root):
    """(epoch seconds, KiB) of each reset the manager logged. The whole local
    date and time, so that a run across midnight still orders them."""
    return [(int(time.mktime(time.strptime(stamp,'%Y-%m-%d %H:%M:%S'))),int(kib)) for stamp,kib in
            re.findall(r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) manager: \S* holds (\d+) KiB; restarting smbd with it empty',
                       runtime_log(root))]


def test_lock_resets_keep_their_order_across_midnight(tmp_path):
    (tmp_path/'stderr').write_text(
        '2026-11-01 23:59:59 manager: /x/locks holds 4864 KiB; restarting smbd with it empty\n'
        '2026-11-01 23:59:59 manager: smbd started\n'
        '2026-11-02 00:00:14 manager: /x/locks holds 4160 KiB; restarting smbd with it empty\n')
    (before,before_kib),(after,after_kib)=locks_resets(tmp_path)
    assert after-before==15 and (before_kib,after_kib)==(4864,4160)


def fill(path,size):
    # Written, not truncated: the manager counts the space files take.
    with path.open('ab') as f:f.write(b'\0'*size)


def test_a_lock_directory_past_the_limit_restarts_smbd_with_it_empty(manager):
    root,start,events,wait,_,_=manager
    locks=root/'locks'
    write_config(root,'TELEMETRY=1\n')
    start()
    # Staging empties the directory before smbd's first start; Samba's files
    # come after it.
    first=smbd_starts(wait(started('smbd')))[0]
    (locks/'msg.lock').mkdir()
    fill(locks/'msg.lock'/'123',64)
    fill(locks/'smbXsrv_open_global.tdb',3*1024*1024)
    # Well under the limit: many checks pass and nothing happens.
    time.sleep(2)
    assert LOCKS_RESET_LOG not in runtime_log(root)
    assert len(smbd_starts(events()))==1 and (locks/'smbXsrv_open_global.tdb').exists()
    fill(locks/'leases.tdb',LOCKS_RESET-3*1024*1024+64*1024)
    log=wait_log(root,LOCKS_RESET_LOG)
    assert re.search(r'manager: \S*locks holds 4\d{3} KiB; restarting smbd with it empty',log)
    rows=wait(lambda rows:len(smbd_starts(rows))==2)
    again=smbd_starts(rows)[1]
    # The usual graceful stop, then a start with every file gone.
    stops=[e for e in rows if e['kind']=='stop' and e['pid']==first['pid']]
    assert stops and stops[0]['at']<=again['at']
    assert list(locks.iterdir())==[]
    # One heartbeat per reset, with the size the manager logged.
    [(_,kib)]=locks_resets(root)
    wait(lambda rows:[r for r in reports(events) if r.startswith('locks_reset')]==[f'locks_reset:{kib}'])
    # The emptied directory is under the limit: no second reset.
    time.sleep(1)
    assert runtime_log(root).count(LOCKS_RESET_LOG)==1 and len(smbd_starts(events()))==2


def test_a_refill_soon_after_a_reset_restarts_smbd_only_when_nearly_full(manager):
    root,start,events,wait,_,_=manager
    locks=root/'locks'
    gap=TIMINGS['TC_LOCKS_RESET_GAP_MS']/1000
    start()
    wait(started('smbd'))
    fill(locks/'locking.tdb',LOCKS_RESET+4096)
    wait_log(root,LOCKS_RESET_LOG)
    wait(lambda rows:len(smbd_starts(rows))==2)
    # Past the first limit again, within the gap: smbd keeps running.
    fill(locks/'locking.tdb',LOCKS_RESET+64*1024)
    time.sleep(2)
    [(reset_at,_)]=locks_resets(root)
    # The window ran inside the gap on the manager's clock (its log's).
    assert int(time.time())-reset_at<gap-1
    assert len(smbd_starts(events()))==2
    # Nearly full: it restarts at once, gap or not.
    fill(locks/'leases.tdb',LOCKS_FULL-LOCKS_RESET)
    wait(lambda rows:len(locks_resets(root))==2)
    first,second=locks_resets(root)
    assert second[0]-first[0]<gap and second[1]>=LOCKS_FULL//1024
    wait(lambda rows:len(smbd_starts(rows))==3)
    # Past the first limit once more: the next restart waits out the gap
    # from the last one, on the manager's own clock.
    fill(locks/'locking.tdb',LOCKS_RESET+64*1024)
    wait(lambda rows:len(locks_resets(root))==3,gap+10)
    third=locks_resets(root)[2]
    assert gap-1<=third[0]-second[0] and LOCKS_RESET//1024<=third[1]<LOCKS_FULL//1024


def test_the_lock_directory_is_emptied_only_once_smbd_has_exited(manager):
    root,start,events,wait,_,_=manager
    locks=root/'locks'
    # An smbd that ignores SIGTERM keeps its files open until the manager's
    # SIGKILL after TC_CHILD_GRACE_MS; emptying the directory under it would
    # lose them while it still runs.
    (root/'smbd-ignore-term').write_text('')
    start()
    first=smbd_starts(wait(started('smbd')))[0]
    fill(locks/'locking.tdb',LOCKS_RESET+4096)
    wait_log(root,LOCKS_RESET_LOG)
    while True:
        try:os.kill(first['pid'],0)
        except ProcessLookupError:break
        assert (locks/'locking.tdb').exists()
        time.sleep(.05)
    wait(lambda rows:len(smbd_starts(rows))==2)
    assert list(locks.iterdir())==[]
    # Telemetry is off: the reset sends no heartbeat.
    assert reports(events)==[]


def test_smbd_restarts_when_the_lock_directory_cannot_be_emptied(manager):
    root,start,events,wait,_,_=manager
    locks=root/'locks'
    stuck=locks/'stuck'
    try:
        start()
        smbd_starts(wait(started('smbd')))
        stuck.mkdir()
        fill(stuck/'held',LOCKS_RESET+4096)
        stuck.chmod(0o500)
        wait_log(root,LOCKS_RESET_LOG)
        # Samba truncates its volatile tdb files itself: smbd still starts.
        wait(lambda rows:len(smbd_starts(rows))==2)
        assert f'manager: could not empty {locks}; starting smbd anyway' in runtime_log(root)
        # Still past the first limit, but the gap keeps smbd running.
        time.sleep(2)
        assert len(locks_resets(root))==1 and len(smbd_starts(events()))==2
    finally:
        if stuck.exists():stuck.chmod(0o700)


def test_smbd_starts_when_a_too_high_maxproc_cannot_be_lowered(manager):
    root,start,events,wait,_,_=manager
    kern(root,**{**APPLE_KERN,'maxproc':128})
    (root/'kern'/'maxproc').chmod(0o444)
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    wait_log(root,'manager: could not set kern.maxproc to 90: Permission denied')
    assert smb['maxproc']=='128' and smb['maxfiles']=='4096'


def runtime_log(root):
    # On the device the manager's own stderr is runtime.log too; here the rig
    # captures it separately from its jobs' log.
    return ''.join(path.read_text() for path in (root/'stderr',root/'ram/var/runtime.log') if path.exists())


def wait_log(root,text,timeout=15):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if text in runtime_log(root):return runtime_log(root)
        time.sleep(.05)
    pytest.fail(f'{text!r} not logged: {runtime_log(root)}')


def found_after_ms(log,name):
    match=re.search(rf'hostname found: {re.escape(name)} after (\d+) ms',log)
    assert match,log
    return int(match.group(1))


def test_samba_waits_for_the_hostname_and_starts_once_it_is_mapped(manager):
    # ACPd sets the hostname seconds after boot and gives no notice. Discovery
    # stays up in diskless mode (AirPort Utility needs _airport) meanwhile.
    root,start,events,wait,_,_=manager
    (root/'hostname').write_text('')
    start()
    wait(lambda rows:any(e['role']=='discovery' and '--diskless' in e['args'] for e in rows))
    time.sleep(2) # Samba otherwise starts about a second after the manager.
    assert not smbd_starts(events())
    assert not (root/'hosts').exists()
    (root/'hostname').write_text('capsule\n')
    rows=wait(lambda rows:smbd_starts(rows))
    # smbd found its own name mapped from its very first lookup.
    assert smbd_starts(rows)[0]['hosts']=='127.0.0.1\tcapsule capsule.local\n'
    log=runtime_log(root)
    assert log.count('manager: waiting for the device hostname before starting Samba')==1
    # Staging waited for the name; it did not run and fail on an empty one.
    assert 'stage: could not update' not in log and 'staging failed' not in log
    assert found_after_ms(log,'capsule')>=2000
    assert f'stage: mapped capsule in {root}/hosts' in log
    wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows))


def manager_titles(root):
    path=root/'titles'
    return path.read_text().splitlines() if path.exists() else []


def test_manager_title_carries_its_monotonic_start_through_every_change(manager):
    # Doctor's startup age is the device's monotonic clock minus the title's
    # started=. The title is rewritten only on changes, so started= must be in
    # the first one and keep its value through the hostname wait and after.
    root,start,events,wait,_,_=manager
    (root/'hostname').write_text('')
    before=int(time.clock_gettime(time.CLOCK_MONOTONIC))
    start()
    wait(lambda rows:any(e['role']=='discovery' and '--diskless' in e['args'] for e in rows))
    (root/'hostname').write_text('capsule\n')
    wait(lambda rows:smbd_starts(rows))
    after=int(time.clock_gettime(time.CLOCK_MONOTONIC))
    titles=manager_titles(root)
    started={title.split()[1] for title in titles}
    assert len(started)==1, titles
    value=started.pop()
    assert value.startswith('started=') and before<=int(value.removeprefix('started='))<=after
    assert titles[0].startswith(f'role=manager {value} diskd=inspect:')
    assert any('waiting=hostname' in title for title in titles)
    assert 'waiting=hostname' not in titles[-1] and 'diskd=ready:' in titles[-1]


def discovery_names(rows):
    # The NetBIOS name of each payload discovery generation, in launch order.
    return [e['args'][e['args'].index('--netbios-name')+1] for e in rows
            if e['role']=='discovery' and e['kind']=='start' and '--netbios-name' in e['args']]


def test_samba_and_discovery_never_use_the_name_read_before_the_hostname_was_set(manager):
    # The first settings read runs before ACPd sets the hostname, so its
    # NetBIOS name comes from syNm. On the device, Samba and discovery started
    # under it and were renamed 30 s later, when the next read saw the
    # hostname: a NetBIOS outage, a Bonjour re-registration and a Samba reload
    # on every boot.
    root,start,events,wait,_,_=manager
    (root/'name').write_text("Kevin's AirPort Time Capsule")
    (root/'hostname').write_text('')
    write_config(root,'TELEMETRY=0\n')
    process=start()
    wait(lambda rows:any(e['role']=='discovery' and '--diskless' in e['args'] for e in rows))
    time.sleep(2) # The first settings read has finished without a hostname.
    assert not smbd_starts(events())
    (root/'hostname').write_text('kevins-airport-time-capsule\n')
    rows=wait(lambda rows:smbd_starts(rows) and discovery_names(rows))
    assert [e['netbios'] for e in smbd_starts(rows)]==['kevins-airport-']
    assert discovery_names(rows)==['kevins-airport-']
    # The next read now has the hostname. It must derive the same name and
    # change nothing. Telemetry starting proves that read was applied (a
    # telemetry change alone does not reload Samba).
    write_config(root,'TELEMETRY=1\n');process.send_signal(signal.SIGHUP)
    rows=wait(started('telemetry'))
    assert not any(e['role']=='smbd' and e['kind'] in ('reload','stop') for e in rows)
    assert len(smbd_starts(rows))==1
    assert discovery_names(rows)==['kevins-airport-']
    assert 'netbios name = kevins-airport-' in (root/'ram/etc/smb.conf').read_text()


def test_hostname_set_at_start_is_found_without_waiting(manager):
    root,start,events,wait,_,_=manager
    start()
    rows=wait(lambda rows:smbd_starts(rows) and discovery_names(rows))
    assert smbd_starts(rows)[0]['hosts']=='127.0.0.1\tcapsule capsule.local\n'
    assert [e['netbios'] for e in smbd_starts(rows)]==['capsule']
    assert discovery_names(rows)==['capsule']
    log=runtime_log(root)
    assert found_after_ms(log,'capsule')<1500
    assert 'waiting for the device hostname' not in log


def test_existing_mapping_is_left_as_it_is(manager):
    root,start,events,wait,_,_=manager
    apple='::1\tlocalhost localhost.\n127.0.0.1\tlocalhost capsule\n'
    (root/'hosts').write_text(apple)
    start()
    rows=wait(lambda rows:smbd_starts(rows))
    assert smbd_starts(rows)[0]['hosts']==apple
    assert 'stage: mapped' not in runtime_log(root)


def test_rename_remaps_the_hostname_and_reloads_samba_without_restarting_it(manager):
    root,start,events,wait,_,_=manager
    start()
    first=smbd_starts(wait(lambda rows:smbd_starts(rows) and discovery_names(rows)))[0]
    (root/'hostname').write_text('renamed\n')
    # One restage takes both the mapping and the NetBIOS name, within the
    # wait, well before the 30 s settings refresh.
    rows=wait(lambda rows:discovery_names(rows)==['capsule','renamed'])
    reloads=[e for e in rows if e['role']=='smbd' and e['kind']=='reload']
    assert [e['netbios'] for e in reloads]==['renamed']
    assert (root/'hosts').read_text()=='127.0.0.1\trenamed renamed.local\n'
    log=runtime_log(root)
    assert 'manager: hostname changed from capsule to renamed' in log
    assert 'stage: removed the stale mapping for capsule' in log
    assert [e['pid'] for e in smbd_starts(events())]==[first['pid']]
    assert not any(e['role']=='smbd' and e['kind']=='stop' for e in events())


@pytest.mark.parametrize(('returns','logged'),[
    ('capsule','manager: hostname found again: capsule after '),
    ('other','manager: hostname changed from capsule to other'),
])
def test_losing_the_hostname_keeps_samba_running_until_a_name_returns(manager,returns,logged):
    root,start,events,wait,_,_=manager
    start()
    first=smbd_starts(wait(lambda rows:smbd_starts(rows)))[0]
    (root/'hostname').write_text('')
    wait_log(root,'manager: hostname is no longer set; Samba keeps running, new staging waits')
    time.sleep(1.5)
    assert runtime_log(root).count('hostname is no longer set')==1
    assert not any(e['role']=='smbd' and e['kind']=='stop' for e in events())
    (root/'hostname').write_text(returns+'\n')
    wait_log(root,logged)
    if returns=='other':
        wait(lambda rows:any(e['role']=='smbd' and e['kind']=='reload' for e in rows))
        assert (root/'hosts').read_text()=='127.0.0.1\tother other.local\n'
    assert [e['pid'] for e in smbd_starts(events())]==[first['pid']]


def test_stale_mapping_from_an_earlier_manager_this_boot_is_removed(manager):
    # /etc/hosts lives on the RAM root: only a manager earlier in this boot,
    # under another hostname, can have left one of our lines behind.
    root,start,events,wait,_,_=manager
    (root/'hosts').write_text('127.0.0.1\tlocalhost\n127.0.0.1\toldname oldname.local\n')
    start()
    rows=wait(lambda rows:smbd_starts(rows))
    assert smbd_starts(rows)[0]['hosts']=='127.0.0.1\tlocalhost\n127.0.0.1\tcapsule capsule.local\n'
    assert 'stage: removed the stale mapping for oldname' in runtime_log(root)


def wait_for_fifo_reader(path,timeout=20):
    """Return a write end of FIFO path once a reader has it open.

    Only the staging job opens the hosts file, so a reader means staging is
    running. Holding the returned end open keeps it blocked in read().
    """
    deadline=time.monotonic()+timeout
    while True:
        try:return os.open(path,os.O_WRONLY|os.O_NONBLOCK)
        except OSError as error:
            if error.errno!=errno.ENXIO:raise
        assert time.monotonic()<deadline,f'nothing opened {path}'
        time.sleep(.05)


def test_rename_while_staging_is_in_flight_restages_with_the_new_name(manager):
    root,start,events,wait,_,_=manager
    hosts=root/'hosts';os.mkfifo(hosts)
    start()
    held=[wait_for_fifo_reader(hosts)] # staging now waits for our writer to finish
    try:
        assert not smbd_starts(events())
        (root/'hostname').write_text('renamed\n')
        # The manager stops the stale run, which cannot finish while our end
        # stays open, and starts another that opens the FIFO again.
        wait_log(root,'manager: smbd staging superseded; staging again',timeout=30)
        held.append(wait_for_fifo_reader(hosts))
    finally:
        for fd in held:os.close(fd) # end of file: staging writes the real file
    rows=wait(lambda rows:smbd_starts(rows),30)
    # Nothing mapped the old name first: smbd saw only the new mapping.
    assert smbd_starts(rows)[0]['hosts']=='127.0.0.1\trenamed renamed.local\n'
    assert len(smbd_starts(events()))==1
    assert 'manager: hostname changed from capsule to renamed' in runtime_log(root)
    # The stopped run said nothing about the payload.
    assert not any('payload=' in title for title in manager_titles(root))


def test_failed_mapping_holds_samba_and_staging_retries_until_it_works(manager):
    # The mapping is load-bearing: a write failure fails staging, which
    # retries. A failure that is not damage never makes the retries wait
    # longer, however often it repeats: a disk can simply not be ready yet.
    root,start,events,wait,_,_=manager
    (root/'hosts').mkdir() # reading a directory fails with EISDIR
    start()
    wait_log(root,f'stage: could not update {root}/hosts for capsule: Is a directory')
    # Five runs at JOB_RETRY_MS (0.5 s here) fit in 10 s; growing waits
    # would take 14 s. The same wait is logged once.
    until(root,lambda:runtime_log(root).count('stage: could not update')>=5,10)
    assert stage_retries(root)==[500]
    assert not smbd_starts(events())
    (root/'hosts').rmdir()
    rows=wait(lambda rows:smbd_starts(rows))
    assert smbd_starts(rows)[0]['hosts']=='127.0.0.1\tcapsule capsule.local\n'


def test_shutdown_remains_responsive_during_slow_mast(manager):
    root,start,_,wait,_,_=manager
    (root/'slow-mast').touch();(root/'record-acp').touch()
    process=start()
    # Stop only once the 60 s MaSt read is in flight. A fixed delay could land
    # before a slow (sanitizer, loaded) manager has installed its handlers.
    wait(lambda rows:any(e['role']=='acp' and e.get('key')=='MaSt' for e in rows))
    process.terminate()
    # Half the fake's 60 s MaSt read: waiting it out fails, while the ACP
    # child's stop and a whole TC_CHILD_GRACE_MS drain fit three times over.
    assert process.wait(timeout=30)==0


def test_failed_stage_never_advertises_desired_shares_and_retries(manager):
    root,start,_,wait,_,_=manager
    # A valid payload with an unusable logs path fails after volume selection.
    (root/'dk2/.samba4/logs').write_text('collision')
    process=start()
    wait(lambda rows:any(e['role']=='discovery' and '--diskless' in e['args'] for e in rows))
    time.sleep(1)
    assert not (root/'ram/etc/smb.conf').exists()
    (root/'dk2/.samba4/logs').unlink()
    process.send_signal(signal.SIGHUP)
    wait(started('smbd'),20)
    wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows))


# The fixture's volumes: dk2 on the internal disk, dk3 on the USB one.
VOLUMES={'dk2':uuid.UUID(bytes=bytes([0x11])*16),'dk3':uuid.UUID(bytes=bytes([0x22])*16)}


def write_config(root,text):
    """Other settings beside the lines about the payload the last install
    wrote (deploy_checksum), without which no payload runs."""
    config=root/'config'
    named=[line for line in config.read_text().splitlines()
           if line.startswith(('TC_PAYLOAD_VOLUME=','TC_PAYLOAD_DISK=','TC_SMBD_CRC32=','TC_RSYNC_CRC32='))]
    config.write_text(''.join(line+'\n' for line in [*text.splitlines(),*named]))


def deploy_checksum(root,rsync=False,disk='dk2'):
    """What deploy writes: the payload's binaries, and the config that names
    its volume and their checksums. rsync, when asked for, gets other bytes
    than smbd, so a check against the wrong binary's checksum shows."""
    payload=root/disk/'.samba4'
    good=(payload/'smbd').read_bytes()
    lines=['TELEMETRY=0']
    if rsync:
        (payload/'rsync').write_bytes(good+b'# rsync\n');(payload/'rsync').chmod(0o755)
        (payload/'rsyncd.conf').write_text('[Data]\npath = /old/ShareRoot\n')
        lines.append('RSYNC_ENABLED=1')
    elif not (payload/'rsync').exists():
        (payload/'rsync').write_bytes(good+b'# rsync\n')
    record=payload_record(volume_uuid=str(VOLUMES[disk]),builtin=disk=='dk2',smbd_path=payload/'smbd',rsync_path=payload/'rsync')
    (root/'config').write_text(''.join(line+'\n' for line in [*lines,*(f'{key}={value}' for key,value in record.items())]))
    return good


def name_payload(root,volume):
    """The config of an install that put the same binaries on this volume."""
    config=root/'config'
    # Replaced atomically: the manager may read it at any moment, and half a
    # config names no volume, which stops Samba and rsync.
    (root/'config.new').write_text(re.sub('TC_PAYLOAD_DISK=.*',f"TC_PAYLOAD_DISK={'internal' if volume=='dk2' else 'usb'}",
        re.sub('TC_PAYLOAD_VOLUME=.*',f'TC_PAYLOAD_VOLUME={VOLUMES.get(volume,volume)}',config.read_text())))
    os.replace(root/'config.new',config)


def install_on_usb(root):
    """An install on the USB disk that could not delete the payload on the
    internal one: both hold working files, with the same binaries."""
    shutil.copytree(root/'dk2/.samba4',root/'dk3/.samba4');name_payload(root,'dk3')


def verdicts(root):
    """The manager's verdicts as doctor and deploy read them: the last title
    through probe's own parser, so a token renamed on one side fails here."""
    titles=manager_titles(root)
    return probe._title_payload_problems(titles[-1].split()) if titles else ()


def console_log(root):
    path=root/'dk2/.samba4/logs/smbd-console.log'
    return path.read_text() if path.exists() else ''


def logged_waits(root,message):
    """The waits the manager logged with message, in order."""
    return [int(d) for d in re.findall(rf'{re.escape(message)} (\d+) ms',runtime_log(root))]


def copy_delays(root,name='smbd'):
    """The wait the manager logged before each fresh copy of a damaged RAM image."""
    return logged_waits(root,f'manager: {name} in RAM is damaged; copying it again from the disk in')


def stage_retries(root,name='smbd'):
    """The waits a unit's failed runs logged: each only when it changed."""
    return logged_waits(root,f'manager: {name} staging failed; retry in')


def smbd_reloads(rows):
    """The NetBIOS name smbd had at each SIGHUP."""
    return [e['netbios'] for e in rows if e['role']=='smbd' and e['kind']=='reload']


def serving(rows):
    """smbd answers: discovery advertises its shares only then."""
    return any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows)


def discovery_starts(rows):return [e for e in rows if e['role']=='discovery' and e['kind']=='start']


def connections(root,*lines):
    """The fake kernel's established TCP connections (inspect.h tc_tcp_clients): "PORT STATE" lines."""
    (root/'connections').write_text(''.join(line+'\n' for line in lines))


def advertised_since_last_smbd_start(rows):
    """Discovery advertises the shares of the smbd that started last."""
    starts=smbd_starts(rows)
    return bool(starts) and any('--adisk-share' in e['args'] and e['at']>starts[-1]['at'] for e in discovery_starts(rows))


def damage(path,good):
    """Same size, one bit flipped past the header: a copy that would still run."""
    data=bytearray(good);data[len(data)//2]^=1;path.write_bytes(bytes(data))
    return bytes(data)


@pytest.mark.parametrize('kind',['middle','missing'])
def test_a_damaged_or_missing_smbd_image_in_ram_is_copied_again_before_it_runs(manager,kind):
    # The launch checks the RAM image against its payload's checksum, so
    # damage anywhere in it is caught, not only a header the kernel refuses:
    # an image damaged past the header would run and crash at every relaunch.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root)
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    image=root/'ram/sbin/smbd'
    if kind=='middle':data=damage(image,good)
    else:image.unlink()
    os.kill(smb['pid'],signal.SIGKILL)
    rows=wait(lambda rows:len(smbd_starts(rows))==2,30)
    assert copy_delays(root)==[500]
    assert image.read_bytes()==good
    if kind=='middle':
        assert f'launch: {image} has CRC-32 {zlib.crc32(data):08x}, deployed {zlib.crc32(good):08x}; not starting it' in console_log(root)
    else:
        assert f'launch: {image} unreadable: No such file or directory' in console_log(root)
    assert smbd_starts(rows)[1]['pid']!=smb['pid']


def test_smbd_gone_from_the_payload_is_the_payload_missing(manager):
    # Samba's files are what makes a payload: smbd gone from it while Samba
    # serves is reported by storage, as payload=missing, not as a verdict of
    # Samba's own, and the run that found it out says which file.
    root,start,events,wait,_,_=manager
    deploy_checksum(root)
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    (root/'dk2/.samba4/smbd').unlink()
    (root/'ram/sbin/smbd').unlink()
    os.kill(smb['pid'],signal.SIGKILL)
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_MISSING,),40)
    assert f"stage: {root}/dk2/.samba4/smbd is missing" in runtime_log(root)
    assert len(smbd_starts(events()))==1


@pytest.mark.parametrize(('switch','missing'),[('no-listener','IPv4 and IPv6 listeners'),('rsync-no-ipv6','IPv6 listener')])
def test_an_rsync_missing_a_listener_is_restarted_and_says_so(manager,switch,missing):
    # The same audit as smbd's: rsync serves IPv4 and IPv6, so one that never
    # binds its port, or binds it for IPv4 alone, is restarted once its time
    # to get ready has passed, and the log names what it lacks.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    (root/switch).touch()
    start()
    wait(lambda rows:rsync_starts(rows),40)
    # Each restart for missing listeners doubles the next wait (lifecycle.h:
    # 4, 8, then the 16 s cap here; 2 min to 1 h on a device).
    until(root,lambda:f'manager: rsync is missing its {missing}; restarting, next wait 8 s' in runtime_log(root),40)
    until(root,lambda:f'manager: rsync is missing its {missing}; restarting, next wait 16 s' in runtime_log(root),40)


def test_a_listener_lost_while_serving_is_waited_for_and_its_return_needs_no_restart(manager):
    # smbd serving loses its IPv6 listener for one probe: it still answers
    # IPv4, so its shares stay advertised, and once the listener is back
    # nothing restarts. The fake fstat restores IPv6 by itself after that
    # probe, so the return never races the 4 s grace (device 2 min).
    root,start,events,wait,_,_=manager
    process=start()
    rows=wait(serving,40)
    starts,before=smbd_starts(rows),len(discovery_starts(rows))
    (root/'smbd-no-ipv6-probes').write_text('1')
    # A SIGHUP starts an audit at once, where a serving smbd's next one comes
    # after AUDIT_MS (30 s).
    process.send_signal(signal.SIGHUP)
    until(root,lambda:'manager: smbd lost its IPv6 listener; restarting in 4 s unless it returns' in runtime_log(root),20)
    until(root,lambda:'manager: smbd has its required listeners' in runtime_log(root),20)
    rows=events()
    assert 'restarting, next wait' not in runtime_log(root)
    assert smbd_starts(rows)==starts
    assert not [e for e in discovery_starts(rows)[before:] if '--diskless' in e['args']]


def test_losing_every_listener_withdraws_the_shares_until_the_restart(manager):
    # A serving smbd that answers on no listener any more is not advertised:
    # its shares go at once, and the grace ends in a restart.
    root,start,events,wait,_,_=manager
    process=start()
    before=len(wait(serving,40))
    (root/'no-listener').touch()
    process.send_signal(signal.SIGHUP)
    until(root,lambda:'manager: smbd lost its IPv4 and IPv6 listeners; restarting in 4 s unless it returns' in runtime_log(root),20)
    wait(lambda rows:[e for e in discovery_starts(rows[before:]) if '--diskless' in e['args']],20)
    until(root,lambda:'manager: smbd is missing its IPv4 and IPv6 listeners; restarting, next wait 8 s' in runtime_log(root),20)
    (root/'no-listener').unlink()
    wait(advertised_since_last_smbd_start,40)


def test_a_publish_while_smbd_lacks_a_listener_reloads_it_at_once(manager):
    # smbd that lost its IPv6 listener still answers IPv4: a rename published
    # then reaches it at once, not after the listener returns. A client keeps
    # it from restarting at its deadline, so the publish never races that.
    root,start,events,wait,_,_=manager
    process=start()
    first=smbd_starts(wait(serving,40))[0]
    connections(root,'445 established')
    (root/'no-ipv6').touch()
    process.send_signal(signal.SIGHUP)
    until(root,lambda:'manager: smbd lost its IPv6 listener' in runtime_log(root),20)
    (root/'hostname').write_text('renamed\n')
    rows=wait(lambda rows:smbd_reloads(rows)==['renamed'],20)
    assert [e['pid'] for e in rows if e['role']=='smbd' and e['kind']=='reload']==[first['pid']]


def test_steady_serving_clears_the_restart_count(manager):
    # rsync restarted once for a missing listener, then serving both families
    # for TC_ROLE_STEADY_MS (3 s here, device 10 min): its next restart waits
    # 8 s again, not 16.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    (root/'rsync-no-ipv6').touch()
    process=start()
    until(root,lambda:'manager: rsync is missing its IPv6 listener; restarting, next wait 8 s' in runtime_log(root),40)
    (root/'rsync-no-ipv6').unlink()
    until(root,lambda:'complete rsync' in traces(root),20)
    time.sleep(TIMINGS['TC_ROLE_STEADY_MS']/1000+.5) # at least that long on the manager's clock too
    process.send_signal(signal.SIGHUP) # complete programs are audited every AUDIT_MS (30 s)
    until(root,lambda:'steady rsync' in traces(root),20)
    (root/'rsync-no-ipv6').touch()
    process.send_signal(signal.SIGHUP)
    until(root,lambda:'manager: rsync lost its IPv6 listener; restarting in 4 s unless it returns' in runtime_log(root),20)
    until(root,lambda:runtime_log(root).count('restarting, next wait 8 s')==2,20)
    assert 'next wait 16 s' not in runtime_log(root)


def test_a_deadline_still_restarts_a_program_whose_listeners_cannot_be_read(manager):
    # fstat fails on every probe: the audit cannot tell what smbd answers, so
    # nothing is advertised, and its start window still ends in a restart.
    root,start,events,wait,_,_=manager
    (root/'fstat-fails').touch()
    start()
    wait(lambda rows:len(smbd_starts(rows))>=2,40)
    assert 'manager: smbd listeners could not be read by its deadline; restarting, next wait 8 s' in runtime_log(root)
    assert not serving(events())
    (root/'fstat-fails').unlink()
    wait(serving,40)


def test_a_missed_audit_changes_no_lifecycle(manager):
    # An audit that does not run tells nothing about smbd: past its deadline
    # it is left as the last audit found it, and the next audit that runs
    # judges it. The manager counts each missed audit (a trace), so "not
    # restarted" is read from its own clock: 12 misses at JOB_RETRY_MS (0.5 s
    # here) outlast the 4 s deadline.
    root,start,events,wait,_,_=manager
    (root/'no-listener').touch()
    start()
    wait(started('smbd'),40)
    (root/'audit-fail').touch()
    until(root,lambda:traces(root).count('audit missed')>=12,30)
    assert 'missing its' not in runtime_log(root)
    assert len(smbd_starts(events()))==1
    (root/'audit-fail').unlink()
    until(root,lambda:'manager: smbd is missing its IPv4 and IPv6 listeners; restarting, next wait 8 s' in runtime_log(root),20)


def test_a_failed_audit_is_retried_after_job_retry_ms(manager):
    # Nothing else wants an audit (smbd has both listeners, the disk owner
    # handoff is ready): an audit that fails, here the one a SIGHUP asked
    # for, is retried after JOB_RETRY_MS (0.5 s here, device 5 s), not at the
    # next AUDIT_MS (30 s) nor the handoff's 10 s, which the 8 s bound is
    # below.
    root,start,events,wait,_,_=manager
    process=start()
    wait(serving,40)
    until(root,lambda:'complete smbd' in traces(root),20)
    (root/'audit-fail').touch()
    process.send_signal(signal.SIGHUP)
    until(root,lambda:traces(root).count('audit missed')>=2,8)


def test_a_partial_program_is_audited_each_second_then_at_its_deadline(manager):
    # smbd that cannot get IPv6, restarted once: its second window is 8 s here.
    # It is audited each second for TC_ROLE_READY_MS (4 s) after the start,
    # then at its deadline: a gap of seconds comes before the deadline audit,
    # and the restart comes at the deadline, not at the next AUDIT_MS (30 s).
    root,start,events,wait,_,_=manager
    (root/'no-ipv6').touch();(root/'record-audit').touch()
    start()
    rows=wait(lambda rows:len(smbd_starts(rows))>=3,60)
    second,third=[e['at'] for e in smbd_starts(rows)[1:3]]
    audits=sorted(e['at'] for e in rows if e['role']=='audit' and second<e['at']<third)
    gaps=[b-a for a,b in zip(audits,audits[1:])]
    # Without the deadline audit, the next AUDIT_MS one (30 s after the last
    # fast one, about 4 s in) would restart it about 34 s after its start.
    assert third-second<30
    assert len(audits)>=2 and max(gaps)>=2.5


@pytest.mark.parametrize(('program','switch','port'),[('smbd','no-ipv6',445),('rsync','rsync-no-ipv6',873)])
def test_a_partial_program_waits_for_its_clients_before_restarting(manager,program,switch,port):
    # Past its deadline a program that answers one family, with clients
    # connected on its port (a Mac with the share mounted, a transfer), is not
    # restarted under them: it waits, still answering, and its title says
    # why; once they are gone it restarts. The clients are on the fake
    # kernel's connection list before it starts, so nothing races the deadline.
    root,start,events,wait,_,_=manager
    if program=='rsync':deploy_checksum(root,rsync=True)
    (root/switch).touch()
    connections(root,f'{port} established')
    process=start()
    until(root,lambda:f'manager: {program} is missing its IPv6 listener; restarting once its clients are gone'
          in runtime_log(root),20)
    titles=manager_titles(root)
    assert any(f'wait={program}:IPv6:deadline' in title for title in titles)
    assert f'wait={program}:IPv6:clients' in titles[-1]
    assert len([e for e in events() if e['role']==program and e['kind']=='start'])==1
    if program=='smbd':assert serving(events())
    connections(root)
    process.send_signal(signal.SIGHUP) # a waiting program is audited every AUDIT_MS (30 s)
    until(root,lambda:f'manager: {program} has no clients left; restarting for its IPv6 listener, next wait 8 s'
          in runtime_log(root),20)
    wait(lambda rows:len([e for e in rows if e['role']==program and e['kind']=='start'])>=2,20)


def test_a_wait_for_clients_ends_at_its_ceiling(manager):
    # A client that never leaves holds the restart for TC_ROLE_DEFER_MAX_MS
    # (30 s here, device 24 h), then the program restarts anyway.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    (root/'rsync-no-ipv6').touch()
    connections(root,'873 established')
    start()
    until(root,lambda:'restarting once its clients are gone' in runtime_log(root),20)
    until(root,lambda:'manager: rsync waited 30 s for its clients; restarting for its IPv6 listener, next wait 8 s'
          in runtime_log(root),60)


@pytest.mark.skipif(os.geteuid()==0,reason='root reads a file whatever its mode')
def test_clients_that_cannot_be_counted_hold_the_restart(manager):
    # A connection list the manager cannot read counts as clients: the restart
    # waits rather than cut anyone off, and the log says the count was unread.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    (root/'rsync-no-ipv6').touch()
    connections(root,'873 established')
    (root/'connections').chmod(0)
    start()
    until(root,lambda:'manager: rsync is missing its IPv6 listener; restarting once its clients are gone '
          '(they could not be counted)' in runtime_log(root),20)


def test_each_program_counts_only_established_connections_on_its_own_port(manager):
    # One read of the connection tables counts each program's own: smbd and
    # rsync both lack IPv6, a transfer is connected to rsync's port, and
    # smbd's has only a closing connection and its listener. rsync waits for
    # its client; smbd, with none, restarts at its deadline.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    (root/'no-ipv6').touch();(root/'rsync-no-ipv6').touch()
    connections(root,'873 established','445 time_wait','445 listen')
    start()
    wait(lambda rows:len(smbd_starts(rows))>=2,40)
    until(root,lambda:'manager: rsync is missing its IPv6 listener; restarting once its clients are gone'
          in runtime_log(root),20)
    log=runtime_log(root)
    assert 'manager: smbd is missing its IPv6 listener; restarting, next wait 8 s' in log
    assert 'smbd is missing its IPv6 listener; restarting once' not in log


def test_clients_are_counted_only_for_a_program_missing_a_listener(manager):
    # Counting copies the kernel's whole TCP tables, so an audit counts only
    # for a program whose next judgment reads the clients: none while smbd
    # has both listeners; after it loses one, the audits that follow count.
    root,start,events,wait,_,_=manager
    (root/'record-connections').touch()
    process=start()
    wait(serving,40)
    until(root,lambda:'complete smbd' in traces(root),20)
    (root/'record-audit').touch()
    before=len(events())
    # Two audits: the second starts only once the first has finished.
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:[e for e in rows[before:] if e['role']=='audit'],20)
    process.send_signal(signal.SIGHUP)
    rows=wait(lambda rows:len([e for e in rows[before:] if e['role']=='audit'])>=2,20)
    assert not [e for e in rows[before:] if e['role']=='connections']
    (root/'no-ipv6').touch()
    process.send_signal(signal.SIGHUP)
    until(root,lambda:'manager: smbd lost its IPv6 listener' in runtime_log(root),20)
    wait(lambda rows:[e for e in rows[before:] if e['role']=='connections'],20)


def test_a_restart_for_a_listener_is_reported_once_per_manager(manager):
    # How often a program misses a listener in the field: one listener: report
    # per manager and program, whatever the number of restarts.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'no-ipv6').touch()
    start()
    wait(lambda rows:len(smbd_starts(rows))>=3,60)
    until(root,lambda:'listener:smbd:IPv6' in reports(events),20)
    assert reports(events).count('listener:smbd:IPv6')==1


def test_an_smbd_whose_leader_exits_is_withdrawn_while_its_group_drains(manager):
    # smbd's parent is gone but a worker stuck in the kernel holds its group
    # until the SIGKILL after TC_CHILD_GRACE_MS: nothing accepts connections,
    # so its shares are withdrawn at once, not when the group is gone.
    root,start,events,wait,_,_=manager
    (root/'smbd-worker').touch()
    start()
    rows=wait(lambda rows:serving(rows) and any(e['kind']=='worker' for e in rows),40)
    leader=smbd_starts(rows)[0]['pid']
    worker=next(e['pid'] for e in rows if e['kind']=='worker')
    before=len(rows)
    try:
        os.kill(leader,signal.SIGKILL)
        wait(lambda rows:[e for e in discovery_starts(rows[before:]) if '--diskless' in e['args']],20)
        os.kill(worker,0) # still draining
    finally:
        signal_if_ours([worker],root,signal.SIGKILL)


@pytest.mark.parametrize(('switch','missing','advertised'),
                         [('no-listener','IPv4 and IPv6 listeners',False),('no-ipv6','IPv6 listener',True)])
def test_an_smbd_missing_a_listener_is_restarted_and_advertised_for_what_it_answers(manager,switch,missing,advertised):
    # no-ipv6 is a port another program held for one family as smbd started:
    # it answers on the other, so its shares are advertised until the restart;
    # one that answers nothing is not.
    root,start,events,wait,_,_=manager
    (root/switch).touch()
    start()
    rows=wait(lambda rows:len(smbd_starts(rows))>=2,40)
    assert f'manager: smbd is missing its {missing}; restarting, next wait 8 s' in runtime_log(root)
    restarted=smbd_starts(rows)[1]['at']
    assert bool([e for e in discovery_starts(rows) if '--adisk-share' in e['args'] and e['at']<restarted])==advertised
    (root/switch).unlink()
    wait(advertised_since_last_smbd_start,40)


def test_an_image_that_fails_to_exec_is_not_copied_again_unless_it_fails_its_checksum(manager):
    # A copy that matches what deploy wrote would come back the same:
    # relaunching backs off, nothing is copied.
    root,start,events,wait,_,_=manager
    payload=root/'dk2/.samba4/smbd'
    payload.write_bytes(b'not an executable\n');payload.chmod(0o755)
    deploy_checksum(root)
    start()
    until(root,lambda:console_log(root).count(f'exec {root}/ram/sbin/smbd: Exec format error')>=2)
    inode=(root/'ram/sbin/smbd').stat().st_ino
    until(root,lambda:console_log(root).count('Exec format error')>=3)
    assert (root/'ram/sbin/smbd').stat().st_ino==inode
    assert not copy_delays(root) and 'not starting it' not in console_log(root)
    assert not smbd_starts(events())


def test_an_image_damaged_after_every_copy_is_copied_again_each_time_and_never_left(manager):
    # Real damage after each verified copy. Copies wait 1x, 3x, then 12x
    # TC_STORAGE_RETRY_MS (0.5, 1.5, 6 s here) and go on at 12x: no number of
    # them ends the copies, and a verified copy alone does not end the waits.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root)
    (root/'smbd-corrupt').write_text('4')
    start()
    rows=wait(serving,90)
    assert copy_delays(root)==[500,1500,6000,6000]
    assert len([e for e in rows if e['kind']=='corrupted'])==4
    assert len(smbd_starts(rows))==1 and (root/'ram/sbin/smbd').read_bytes()==good


def test_serving_from_a_copy_starts_the_damage_waits_over(manager):
    # Waits grow while copies keep coming back damaged, and start over once
    # smbd serves from one, however it stops later.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root)
    (root/'smbd-corrupt').write_text('1')
    start()
    smb=smbd_starts(wait(serving,40))[0]
    damage(root/'ram/sbin/smbd',good)
    os.kill(smb['pid'],signal.SIGKILL)
    wait(lambda rows:len(smbd_starts(rows))==2,30)
    assert copy_delays(root)==[500,500]


def test_a_test_build_linked_into_ram_runs_without_being_copied_over(manager):
    # tests.samba.swap_smbd links a test build at the RAM path: only the
    # regular file staging writes must match its checksum, and the link is
    # not read through for one.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root)
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    build=root/'dk2/swap/smbd';build.parent.mkdir()
    build.write_bytes(good+b'# a test build\n');build.chmod(0o755)
    image=root/'ram/sbin/smbd';image.unlink();image.symlink_to(build)
    os.kill(smb['pid'],signal.SIGKILL)
    wait(lambda rows:len(smbd_starts(rows))==2,30)
    assert image.is_symlink() and not copy_delays(root)


def test_a_link_to_a_build_that_is_gone_is_replaced_by_a_fresh_copy(manager):
    # A linked test build whose disk went away would fail every relaunch.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root)
    start()
    smb=smbd_starts(wait(started('smbd')))[0]
    image=root/'ram/sbin/smbd';image.unlink();image.symlink_to(root/'dk2/swap/gone')
    os.kill(smb['pid'],signal.SIGKILL)
    wait(lambda rows:len(smbd_starts(rows))==2,30)
    assert copy_delays(root)==[500]
    assert not image.is_symlink() and image.read_bytes()==good
    assert f'launch: {image} unreadable: No such file or directory' in console_log(root)


def test_a_damaged_rsync_while_smbd_serves_is_copied_again_alone_and_never_holds_samba(manager):
    # rsync is checked against its own checksum and copied again by its own
    # run. While its disk copy stays damaged smbd keeps serving, comes back
    # after an exit and takes a rename, and the title names rsync, not the
    # payload, which doctor would take as Samba being off.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    payload=root/'dk2/.samba4/rsync';good=payload.read_bytes()
    start()
    rows=wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    assert not copy_delays(root,'rsync') # its own checksum, not smbd's
    rsync=rsync_starts(rows)[0];smb=smbd_starts(rows)[0]
    # The disk copy goes bad, and so does the RAM one, which the next launch refuses.
    payload.write_bytes(good[:-1]+b'!')
    damage(root/'ram/sbin/rsync',good)
    os.kill(rsync['pid'],signal.SIGKILL)
    until(root,lambda:verdicts(root)==(probe.RSYNC_DAMAGED,))
    assert copy_delays(root,'rsync')==[500]
    assert runtime_log(root).count(f'copy verify failed: {payload} ->')==1
    assert not any(e['role']=='smbd' and e['kind']=='stop' for e in events())
    os.kill(smb['pid'],signal.SIGKILL)
    wait(lambda rows:len(smbd_starts(rows))==2,30)
    (root/'hostname').write_text('renamed\n')
    wait(lambda rows:smbd_reloads(rows)==['renamed'],30)
    payload.write_bytes(good)
    wait(lambda rows:len(rsync_starts(rows))==2,40)
    assert (root/'ram/sbin/rsync').read_bytes()==good
    assert verdicts(root)==()
    # rsync's own run brought it back: smbd, which reads none of it, got no
    # SIGHUP, which one still starting would not take.
    assert smbd_reloads(events())==['renamed']


def test_a_damaged_rsync_at_startup_leaves_only_rsync_off_and_says_why(manager):
    # rsync stages on its own: its damaged copy keeps only rsync off.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    payload=root/'dk2/.samba4/rsync';good=payload.read_bytes()
    payload.write_bytes(good[:-1]+b'!')
    start()
    wait(serving,40)
    until(root,lambda:verdicts(root)==(probe.RSYNC_DAMAGED,))
    assert f'copy verify failed: {payload} ->' in runtime_log(root)
    assert not rsync_starts(events()) and not (root/'ram/sbin/rsync').exists()
    payload.write_bytes(good)
    wait(lambda rows:rsync_starts(rows),40)
    assert (root/'ram/sbin/rsync').read_bytes()==good


@pytest.mark.parametrize('lost',['rsync','rsyncd.conf'])
def test_rsync_files_missing_from_the_payload_never_keep_samba_off(manager,lost):
    # Only Samba's files make a payload: a payload whose rsync is gone serves
    # Samba, the title says rsync's files are missing, as it says Samba's,
    # and rsync's own runs wait longer each time, logging the cause once.
    # Putting the file back clears it.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    payload=root/'dk2/.samba4';lost=payload/lost;kept=lost.read_bytes()
    lost.unlink()
    start()
    wait(serving,40)
    until(root,lambda:verdicts(root)==(probe.RSYNC_MISSING,))
    until(root,lambda:stage_retries(root,'rsync')[:3]==[500,1500,6000],40)
    assert runtime_log(root).count(f'stage: {lost} is missing')==1
    assert not rsync_starts(events())
    lost.write_bytes(kept);lost.chmod(0o755)
    wait(lambda rows:rsync_starts(rows),40)
    until(root,lambda:verdicts(root)==())


def test_a_payload_without_rsync_stops_the_rsync_of_the_old_one(manager):
    # The payload moves to a disk whose payload has no rsync: the old rsync
    # stops, and the title says rsync's files are missing.
    root,start,events,wait,inventory,volumes=manager
    deploy_checksum(root,rsync=True)
    other=root/'dk3/.samba4'
    shutil.copytree(root/'dk2/.samba4',other)
    (other/'rsync').unlink()
    process=start()
    rows=wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    old=rsync_starts(rows)[0]
    inventory(volumes[1:]);name_payload(root,'dk3')
    (root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    until(root,lambda:verdicts(root)==(probe.RSYNC_MISSING,),40)
    until(root,lambda:any(e['role']=='rsync' and e['kind']=='stop' for e in events()),20)
    assert [e['pid'] for e in rsync_starts(events())]==[old['pid']]


def test_samba_runs_never_stop_copy_or_remove_a_healthy_rsync(manager):
    # smbd's RAM copy is refused and copied again, and later smbd's disk copy
    # turns out damaged: rsync, verified and serving, is untouched by either.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root,rsync=True)
    start()
    rows=wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    rsync=rsync_starts(rows)[0];inode=(root/'ram/sbin/rsync').stat().st_ino
    damage(root/'ram/sbin/smbd',good)
    os.kill(smbd_starts(rows)[0]['pid'],signal.SIGKILL)
    rows=wait(lambda rows:len(smbd_starts(rows))==2,30)
    payload=root/'dk2/.samba4/smbd';payload.write_bytes(good[:-1]+b'!')
    damage(root/'ram/sbin/smbd',good)
    os.kill(smbd_starts(rows)[1]['pid'],signal.SIGKILL)
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_DAMAGED,))
    assert [e['pid'] for e in rsync_starts(events())]==[rsync['pid']]
    assert not any(e['role']=='rsync' and e['kind']=='stop' for e in events())
    assert (root/'ram/sbin/rsync').stat().st_ino==inode


def test_a_stalled_rsync_read_never_holds_samba(manager):
    # rsync's run blocks on its source (a disk retrying a bad sector, here a
    # FIFO nobody writes): Samba is staged and serves meanwhile.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    source=root/'dk2/.samba4/rsync';source.unlink();os.mkfifo(source)
    start()
    wait(serving,40)
    assert not rsync_starts(events())


def test_a_failed_run_for_samba_leaves_rsync_alone(manager):
    # A rename's restage fails at the hosts write, then works. Samba's runs,
    # failed or published, never stop, copy or restart rsync.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    start()
    wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    inode=(root/'ram/sbin/rsync').stat().st_ino
    (root/'hosts').unlink(missing_ok=True);(root/'hosts').mkdir()
    (root/'hostname').write_text('renamed\n')
    until(root,lambda:'stage: could not update' in runtime_log(root),40)
    (root/'hosts').rmdir()
    wait(lambda rows:smbd_reloads(rows)==['renamed'],30)
    assert len(rsync_starts(events()))==1 and (root/'ram/sbin/rsync').stat().st_ino==inode


def test_a_publish_while_smbd_starts_reloads_it_once_it_is_ready(manager):
    # smbd still starting has no SIGHUP handler: a rename published then would
    # kill it. It gets the reload once ready instead.
    root,start,events,wait,_,_=manager
    (root/'smbd-hold').touch();(root/'record-fstat').touch()
    start()
    wait(lambda rows:any(e['role']=='fstat' for e in rows),30) # smbd launched, not ready
    (root/'hostname').write_text('renamed\n')
    until(root,lambda:'manager: hostname changed from capsule to renamed' in runtime_log(root))
    time.sleep(1)
    (root/'smbd-hold').unlink()
    wait(lambda rows:smbd_reloads(rows)==['renamed'],30)
    assert len(smbd_starts(events()))==1
    assert 'manager: smbd exited' not in runtime_log(root)


def test_an_rsync_that_keeps_failing_waits_longer_each_time_and_says_why(manager):
    # Not damage: rsync's configuration on the disk holds a line too long to
    # stage. Samba
    # serves without rsync, and rsync's runs wait 1x, 3x, then 12x
    # TC_STORAGE_RETRY_MS (0.5, 1.5, 6 s here), not the short staging retry,
    # each wait logged once.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    conf=root/'dk2/.samba4/rsyncd.conf';conf.write_text(UNSTAGEABLE_RSYNC_CONF)
    start()
    wait(serving,40)
    until(root,lambda:stage_retries(root,'rsync')==[500,1500,6000],40)
    assert f'stage: {conf} could not be staged' in runtime_log(root)
    assert not rsync_starts(events()) and not (root/'ram/sbin/rsync').exists()
    assert verdicts(root)==()
    conf.write_text('port = 873\n')
    wait(lambda rows:rsync_starts(rows),40)


def test_a_run_that_fails_before_reading_rsync_keeps_its_damage_quiet(manager):
    # rsync's disk copy is damaged, then for a while its configuration is
    # bad too, so runs fail before reading the binary: they say nothing new
    # about it, and once the configuration is good the unchanged damage is
    # not logged again.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root,rsync=True)
    payload=root/'dk2/.samba4'
    damage(payload/'rsync',good+b'# rsync\n')
    start()
    wait(serving,40)
    until(root,lambda:verdicts(root)==(probe.RSYNC_DAMAGED,))
    conf=payload/'rsyncd.conf';text=conf.read_text()
    conf.write_text(UNSTAGEABLE_RSYNC_CONF)
    until(root,lambda:f'stage: {conf} could not be staged' in runtime_log(root),40)
    conf.write_text(text)
    time.sleep(7.5) # the next run, 6 s on, probes the unchanged copy
    log=runtime_log(root)
    assert log.count(f'copy verify failed: {payload}/rsync')==1, log
    assert verdicts(root)==(probe.RSYNC_DAMAGED,)


def test_rsync_failing_again_after_it_was_turned_back_on_starts_over(manager):
    # rsync turned off and on again is another episode: its retries start
    # over, and its first failure is logged again.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    conf=root/'dk2/.samba4/rsyncd.conf';conf.write_text(UNSTAGEABLE_RSYNC_CONF)
    process=start()
    wait(serving,40)
    until(root,lambda:stage_retries(root,'rsync')==[500,1500,6000],40)
    config=root/'config'
    config.write_text(config.read_text().replace('RSYNC_ENABLED=1','RSYNC_ENABLED=0'))
    process.send_signal(signal.SIGHUP)
    time.sleep(1)
    config.write_text(config.read_text().replace('RSYNC_ENABLED=0','RSYNC_ENABLED=1'))
    process.send_signal(signal.SIGHUP)
    until(root,lambda:stage_retries(root,'rsync')==[500,1500,6000,500],40)


def test_a_failed_copy_from_another_payload_stops_the_rsync_of_the_old_one(manager):
    # The payload moves to a disk whose rsync is damaged: the rsync serving
    # the old disk stops with it, as the title's "rsync is off" says, rather
    # than go on serving a disk that is no longer the payload's.
    root,start,events,wait,inventory,volumes=manager
    deploy_checksum(root,rsync=True)
    other=root/'dk3/.samba4'
    shutil.copytree(root/'dk2/.samba4',other)
    damage(other/'rsync',(other/'rsync').read_bytes())
    process=start()
    rows=wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    old=rsync_starts(rows)[0]
    inventory(volumes[1:]);name_payload(root,'dk3')
    (root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    until(root,lambda:verdicts(root)==(probe.RSYNC_DAMAGED,),40)
    until(root,lambda:any(e['role']=='rsync' and e['kind']=='stop' for e in events()),20)
    assert [e['pid'] for e in rsync_starts(events())]==[old['pid']]
    assert not (root/'ram/sbin/rsync').exists()


def test_a_foreign_rsync_holds_back_only_rsync(manager):
    # An earlier manager's rsync daemon must be gone before ours starts, but
    # Samba stages and serves meanwhile: rsync is optional. The fake process
    # table lists the killed daemon until it is reaped.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    foreign=sleeper(ignore_term=True)
    try:
        external(root,
            f'{foreign.pid} 1 {foreign.pid} S rsync /mnt/Memory/samba4/sbin/rsync --daemon --no-detach\n')
        start()
        wait(serving,40)
        os.kill(foreign.pid,0) # still listed, so rsync is still blocked
        assert not rsync_starts(events())
        assert foreign.wait(timeout=15)==-signal.SIGKILL
        wait(started('rsync'),30)
    finally:
        if foreign.poll() is None:foreign.kill()
        foreign.wait()


@pytest.mark.parametrize('role',['rsync','discovery'])
def test_a_programs_own_exit_status_is_never_taken_for_a_damaged_image(manager,role):
    # rsync exits 125 (RERR_CMD_KILLED) of its own accord, and discovery,
    # which has no RAM image, exits 120: each a plain relaunch with its
    # backoff, never a fresh copy.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    start()
    rows=wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    inode=(root/'ram/sbin/rsync').stat().st_ino
    (root/f'{role}-exit-status').write_text('125' if role=='rsync' else '120')
    # The one running now: discovery restarts once smbd serves.
    starts=lambda rows:[e for e in rows if e['role']==role and e['kind']=='start']
    before=len(starts(rows))
    os.kill(starts(rows)[-1]['pid'],signal.SIGKILL)
    wait(lambda rows:len(starts(rows))>=before+2,30)
    # One line for the kill, one for the exit status: both plain exits.
    assert runtime_log(root).count(f'manager: {role} exited; retry in ')==2
    assert not copy_delays(root,role) and (root/'ram/sbin/rsync').stat().st_ino==inode


def test_a_refused_launch_adds_nothing_to_the_programs_own_relaunch_wait(manager):
    # Exits double the relaunch wait; a launch that refused a damaged image is
    # not an exit of smbd's, so only the two kills count.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root)
    start()
    smb=smbd_starts(wait(serving,40))[0]
    damage(root/'ram/sbin/smbd',good)
    os.kill(smb['pid'],signal.SIGKILL)
    smb=smbd_starts(wait(lambda rows:len(smbd_starts(rows))==2,30))[1]
    assert copy_delays(root)==[500]
    os.kill(smb['pid'],signal.SIGKILL)
    wait(lambda rows:len(smbd_starts(rows))==3,30)
    step=TIMINGS['TC_ROLE_RETRY_MS']
    assert logged_waits(root,'manager: smbd exited; retry in')==[2*step,4*step]


def test_a_damaged_payload_stays_reported_through_a_run_that_read_nothing(manager):
    # A staging run that fails before reading the file (here the hosts
    # write) says nothing new about it: payload=damaged stays.
    root,start,events,wait,_,_=manager
    payload=root/'dk2/.samba4/smbd'
    good=deploy_checksum(root)
    payload.write_bytes(good[:-1]+b'!')
    start()
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_DAMAGED,))
    (root/'hosts').unlink(missing_ok=True);(root/'hosts').mkdir()
    until(root,lambda:'stage: could not update' in runtime_log(root),40)
    titles=manager_titles(root)
    first=min(i for i,t in enumerate(titles) if 'payload=damaged' in t)
    assert all(probe._title_payload_problems(t.split())==(probe.DISK_PAYLOAD_DAMAGED,) for t in titles[first:])
    (root/'hosts').rmdir();payload.write_bytes(good)
    wait(lambda rows:smbd_starts(rows),40)
    assert verdicts(root)==()


# On the simulated clock (worker.c), a read that takes longer than the read
# budget (worker.h): the next read of the file is refused.
SLOW_READ_MS=header_define('common/worker.h','TC_PAYLOAD_READ_BUDGET_MS')+1


def pad(path):
    """Grow a fake program past one 32 KiB read with a trailing comment, so a
    stalled disk leaves bytes unread."""
    path.write_bytes(path.read_bytes()+b'\n#'+b'x'*40000+b'\n')


def fault_setting(fault,path):
    return str(path) if fault=='TC_TEST_EIO' else f'{SLOW_READ_MS}:{path}'


@pytest.mark.parametrize('fault',['TC_TEST_EIO','TC_TEST_SLOW_READ'])
def test_a_disk_that_cannot_read_smbd_is_unreadable_not_damaged(manager,monkeypatch,fault):
    # A bad sector inside smbd (EIO), or a disk that returns it only after the
    # read budget (a failing disk retrying each read): not other bytes, which
    # a reinstall fixes, but a disk that needs replacing. Its checks wait 1x,
    # 3x, then 12x TC_STORAGE_RETRY_MS as damage's do, then go on doubling
    # (to the cap here) where damage's stay at 12x, so a failing disk is not
    # kept reading; smbd never starts from it.
    root,start,events,wait,_,_=manager
    pad(root/'dk2/.samba4/smbd')
    deploy_checksum(root)
    monkeypatch.setenv(fault,fault_setting(fault,root/'dk2/.samba4/smbd'))
    start()
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_UNREADABLE,))
    until(root,lambda:stage_retries(root)[:4]==[500,1500,6000,12000],40)
    assert not smbd_starts(events())
    titles=manager_titles(root)
    assert not any('payload=damaged' in title for title in titles)


def test_a_disk_that_cannot_read_rsync_leaves_samba_serving(manager,monkeypatch):
    # rsync=unreadable keeps only rsync off, as rsync=damaged does.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    start()
    wait(serving,40)
    until(root,lambda:verdicts(root)==(probe.RSYNC_UNREADABLE,))
    assert not rsync_starts(events())


@pytest.mark.parametrize('fault',['TC_TEST_EIO','TC_TEST_SLOW_READ'])
def test_a_disk_that_reads_again_clears_the_verdict_on_its_own(manager,monkeypatch,fault,tmp_path):
    # The manager keeps checking the disk copy (after 0.5, 1.5, then 6 s
    # here, doubling after that): once the disk returns smbd whole, the
    # verdict goes and Samba starts, with no Activate or restart.
    root,start,events,wait,_,_=manager
    pad(root/'dk2/.samba4/smbd')
    deploy_checksum(root)
    control=tmp_path/'fault';control.write_text(fault_setting(fault,root/'dk2/.samba4/smbd'))
    monkeypatch.setenv(fault,f'@{control}')
    start()
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_UNREADABLE,))
    # Each check of the disk copy fails the same way: the verdict stays.
    until(root,lambda:stage_retries(root)[:2]==[500,1500],20)
    assert verdicts(root)==(probe.DISK_PAYLOAD_UNREADABLE,)
    control.unlink()
    wait(lambda rows:smbd_starts(rows),40)
    assert verdicts(root)==()


def verdict_reports(events):
    return [reason for reason in reports(events) if reason.startswith(('payload:','rsync:'))]


def verdict_outcomes(events):
    """How each verdict report the daemon finished ended, in order: 0
    delivered, else the status the daemon exited with."""
    return [e['status'] for e in events() if e['role']=='telemetry' and e['kind']=='report-done'
            and e['reason'].startswith(('payload:','rsync:'))]


def test_a_verdict_that_changes_is_reported_again(manager,monkeypatch,tmp_path):
    # Other bytes first (payload:damaged), then the disk stops returning them
    # at all: the title's new verdict is a report of its own, each once.
    root,start,events,wait,_,_=manager
    payload=root/'dk2/.samba4/smbd'
    good=deploy_checksum(root)
    write_config(root,'TELEMETRY=1\n')
    damage(payload,good)
    control=tmp_path/'eio'
    monkeypatch.setenv('TC_TEST_EIO',f'@{control}')
    start()
    wait(lambda rows:verdict_reports(events)==['payload:damaged'],20)
    control.write_text(str(payload))
    wait(lambda rows:verdict_reports(events)==['payload:damaged','payload:unreadable'],40)
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_UNREADABLE,))
    time.sleep(2)
    assert verdict_reports(events)==['payload:damaged','payload:unreadable']


def test_a_slow_copy_is_reported_once_per_manager(manager,monkeypatch):
    # A copy that went through but took TC_SLOW_COPY_MS (30 s) or more: how
    # close healthy disks come to the read budget. Three reads of 20 s each
    # on the simulated clock: 60 s.
    root,start,events,wait,_,_=manager
    pad(root/'dk2/.samba4/smbd')
    deploy_checksum(root)
    write_config(root,'TELEMETRY=1\n')
    monkeypatch.setenv('TC_TEST_SLOW_READ',f"20000:{root/'dk2/.samba4/smbd'}")
    start()
    wait(lambda rows:smbd_starts(rows),40)
    wait(lambda rows:[r for r in reports(events) if r.startswith('slow_copy:')]==['slow_copy:smbd:60'],20)
    assert 'stage: copied smbd in 60000 ms' in runtime_log(root)
    assert verdicts(root)==()


def test_a_slow_copy_dropped_from_a_full_queue_is_sent_once_it_fits(manager,monkeypatch):
    # Stuck processes fill the report queue and every report fails, so the
    # slow copy's report finds no room; it is queued again until delivered,
    # once. Samba stages only once the hostname is set, after the queue fills.
    root,start,events,wait,_,_=manager
    pad(root/'dk2/.samba4/smbd')
    deploy_checksum(root)
    write_config(root,'TELEMETRY=1\n')
    (root/'report-exit').write_text('1')
    (root/'hostname').write_text('')
    sleepers(root,*[(8101+i,8101+i,0,LSSLEEP,0,400,0,'biowait',f'q{i+1}') for i in range(5)])
    monkeypatch.setenv('TC_TEST_SLOW_READ',f"20000:{root/'dk2/.samba4/smbd'}")
    start()
    until(root,lambda:'report queue full; dropping' in stderr(root))
    (root/'hostname').write_text('capsule\n')
    until(root,lambda:'stage: copied smbd in 60000 ms' in runtime_log(root))
    time.sleep(1)
    assert not [r for r in reports(events) if r.startswith('slow_copy:')]
    (root/'report-exit').unlink()
    wait(lambda rows:'slow_copy:smbd:60' in reports(events),20)
    time.sleep(2)
    assert [r for r in reports(events) if r.startswith('slow_copy:')]==['slow_copy:smbd:60']


def test_a_full_once_report_list_sends_no_new_report(manager,monkeypatch,tmp_path):
    # The list of delivered once-reports holds ONCE_REPORTS (2 here). Once it
    # is full, a new reason is logged once and not sent, rather than sent
    # again and again because it was never recorded.
    root,start,events,wait,_,_=manager
    payload=root/'dk2/.samba4'
    good=deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    damage(payload/'smbd',good)
    monkeypatch.setenv('TC_TEST_EIO_OPEN',str(payload/'rsync'))
    control=tmp_path/'eio'
    monkeypatch.setenv('TC_TEST_EIO',f'@{control}')
    start()
    # Both delivered, not just started: the list is full of delivered ones.
    wait(lambda rows:sorted(verdict_reports(events))==['payload:damaged','rsync:unreadable']
         and verdict_outcomes(events)==[0,0],30)
    control.write_text(str(payload/'smbd'))
    until(root,lambda:'manager: once-report list full; not sending payload:unreadable' in runtime_log(root),40)
    time.sleep(2)
    assert sorted(verdict_reports(events))==['payload:damaged','rsync:unreadable']
    assert runtime_log(root).count('once-report list full')==1


def test_once_reports_waiting_or_in_flight_fill_the_list(manager,monkeypatch,tmp_path):
    # One of payload:damaged and rsync:unreadable is handed and the other
    # waits behind it when the payload verdict changes: those two take both
    # places (ONCE_REPORTS is 2 here), so payload:unreadable is not sent,
    # though none is delivered yet. Counting only delivered ones sent it with
    # no place left to record it.
    root,start,events,wait,_,_=manager
    payload=root/'dk2/.samba4'
    good=deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    damage(payload/'smbd',good)
    monkeypatch.setenv('TC_TEST_EIO_OPEN',str(payload/'rsync'))
    control=tmp_path/'eio'
    monkeypatch.setenv('TC_TEST_EIO',f'@{control}')
    (root/'report-hold').touch()
    start()
    wait(lambda rows:verdict_reports(events),30)
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_DAMAGED,probe.RSYNC_UNREADABLE),30)
    control.write_text(str(payload/'smbd'))
    until(root,lambda:'manager: once-report list full; not sending payload:unreadable' in runtime_log(root),40)
    assert verdict_outcomes(events)==[]
    (root/'report-hold').unlink()
    wait(lambda rows:verdict_outcomes(events)==[0,0],40)
    time.sleep(2)
    assert set(verdict_reports(events))=={'payload:damaged','rsync:unreadable'}
    assert verdict_outcomes(events)==[0,0]
    assert runtime_log(root).count('once-report list full')==1


def test_verdicts_are_not_reported_with_telemetry_off(manager,monkeypatch):
    root,start,events,wait,_,_=manager
    deploy_checksum(root) # TELEMETRY=0
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/smbd'))
    start()
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_UNREADABLE,))
    until(root,lambda:stage_retries(root)[:2]==[500,1500],20)
    assert reports(events)==[]


@pytest.mark.parametrize('fault,reason',[('eio','payload:unreadable'),('crc','payload:damaged')])
def test_a_payload_verdict_is_reported_once_per_manager(manager,monkeypatch,fault,reason):
    # The title's verdict lasts while the manager runs, through every retry
    # of the copy: one heartbeat says it, as for a disk that will not mount.
    root,start,events,wait,_,_=manager
    good=deploy_checksum(root)
    write_config(root,'TELEMETRY=1\n')
    if fault=='eio':
        monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/smbd'))
    else:
        damage(root/'dk2/.samba4/smbd',good)
    start()
    wait(lambda rows:verdict_reports(events)==[reason],20)
    # The report waits for the telemetry daemon, which can come after the
    # third retry: these are the retries' first waits, however many ran.
    until(root,lambda:stage_retries(root)[:2]==[500,1500],20)
    stuck_marker(root,events,wait)
    assert verdict_reports(events)==[reason]


def test_a_short_write_restarts_telemetry_and_the_report_goes_to_the_next_daemon(manager,monkeypatch):
    # Half a line reached the daemon: the stream is out of step, so the
    # manager restarts telemetry, and the next daemon gets the whole line.
    # The manager names each daemon a line went to: one killed while it
    # starts writes no event of its own.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    (root/'report-short').touch()
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    start()
    wait_log(root,'manager: telemetry report channel out of step; restarting telemetry',30)
    (root/'report-short').unlink()
    wait(lambda rows:verdict_outcomes(events)==[0],30)
    # The half line was never a report to the daemon that got it.
    assert verdict_reports(events)==['rsync:unreadable']
    short={int(l.split()[-1]) for l in traces(root) if l.startswith('report short pid ')}
    handed=[int(l.split()[-1]) for l in traces(root) if l.startswith('report handed pid ')]
    delivered=[e['pid'] for e in events() if e['role']=='telemetry' and e['kind']=='report']
    assert short and handed==delivered and not short&set(handed)


def test_a_report_with_an_invalid_reason_is_dropped_not_handed(manager,monkeypatch):
    # No reason the manager makes is invalid; a bug that made one must not
    # jam the queue: it is dropped with a line in the log. The verdict,
    # never delivered, is queued again once reasons are valid.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    (root/'report-invalid').touch()
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    start()
    wait_log(root,'manager: dropping report with an invalid reason: rsync:unreadable x',30)
    assert reports(events)==[]
    (root/'report-invalid').unlink()
    wait(lambda rows:verdict_outcomes(events)==[0],30)
    assert verdict_reports(events)==['rsync:unreadable']


def test_a_report_waits_for_a_daemon_that_cannot_start_and_keeps_its_token(manager,monkeypatch):
    # The daemon dies with the report handed and cannot be started again
    # while fork fails: the report waits, then goes to the next daemon under
    # its token, so the server keeps one row for both.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    (root/'report-exit').write_text('1')
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    # Held until fork fails, so no daemon can replace it at once.
    (root/'report-hold').touch()
    start()
    wait(lambda rows:verdict_reports(events),30)
    (root/'fork-fail').touch()
    (root/'report-hold').unlink()
    wait(lambda rows:verdict_outcomes(events)==[1],30)
    (root/'report-exit').unlink()
    wait_log(root,'manager: telemetry exited; retry in ')
    assert len(reports(events))==1
    (root/'fork-fail').unlink()
    wait(lambda rows:0 in verdict_outcomes(events),30)
    tokens=[t for reason,t in zip(reports(events),report_tokens(events)) if reason=='rsync:unreadable']
    assert len(tokens)==2 and len(set(tokens))==1


def stuck_marker(root,events,wait,pid=9001):
    """A stuck-process report made now and waited for: the next report the
    manager hands over. A report waiting ahead of it would be handed first."""
    sleepers(root,(pid,pid,0,LSSLEEP,0,400,0,'biowait','marker'))
    wait(lambda rows:any(r.startswith('stuck:marker:') for r in reports(events)),30)
    sleepers(root)


def test_an_answer_written_before_the_daemon_exits_is_read_before_the_reap(manager,monkeypatch):
    # The daemon answers and exits at once: the manager reads the answer at
    # the start of its next pass, before the reap closes the channel, so the
    # report is delivered once and not handed to the next daemon.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    (root/'report-answer-exit').touch()
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    start()
    wait(lambda rows:verdict_outcomes(events)==[0],30)
    wait(lambda rows:sum(e['role']=='telemetry' and e['kind']=='start' for e in rows)>=2,30)
    (root/'report-answer-exit').unlink()
    stuck_marker(root,events,wait)
    assert verdict_reports(events)==['rsync:unreadable']


@pytest.mark.parametrize('toggle,outcomes',[('report-bogus',[0]),('report-bogus-exit',[3,0])],
                         ids=['then-answers','then-exits'])
def test_lines_that_answer_no_handed_report_are_logged_once_and_ignored(manager,monkeypatch,toggle,outcomes):
    # The daemon writes "delivered" with another token and a line that is no
    # answer. Before its real answer (report-bogus) they cost nothing: that
    # answer ends the report, handed once. Before it dies (report-bogus-exit)
    # they end nothing: the next daemon gets the report under the same
    # token, and its answer ends it.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    (root/toggle).touch()
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    start()
    wait(lambda rows:0 in verdict_outcomes(events),30)
    stuck_marker(root,events,wait)
    assert verdict_outcomes(events)==outcomes
    tokens=[t for reason,t in zip(reports(events),report_tokens(events)) if reason=='rsync:unreadable']
    assert len(tokens)==len(outcomes) and len(set(tokens))==1
    assert runtime_log(root).count('telemetry sent a line that answers no handed report')==1


def test_part_of_a_line_from_a_daemon_that_died_does_not_reach_the_next(manager,monkeypatch):
    # The daemon wrote part of its answer and died: the next daemon's channel
    # starts empty, so its own answer reads whole and ends the report, and
    # the next report goes. Kept, the part would make the answer a line that
    # answers nothing, and the report would wait out that daemon's life.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    (root/'report-partial-exit').touch()
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    start()
    wait(lambda rows:0 in verdict_outcomes(events),30)
    stuck_marker(root,events,wait)
    assert verdict_outcomes(events)==[3,0]
    assert verdict_reports(events)==['rsync:unreadable']*2
    assert 'telemetry sent a line that answers no handed report' not in runtime_log(root)


def test_telemetry_off_ends_a_handed_report_and_its_token(manager,monkeypatch):
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    # The daemon holds the report (a POST retrying) while telemetry goes off.
    (root/'report-hold').touch()
    process=start()
    wait(lambda rows:verdict_reports(events),30)
    first=report_tokens(events)[0]
    write_config(root,'TELEMETRY=0\nRSYNC_ENABLED=1\n');process.send_signal(signal.SIGHUP)
    # The daemon is stopped with it unanswered: dropped with its token.
    wait(lambda rows:any(e['role']=='telemetry' and e['kind']=='stop' for e in rows))
    (root/'report-hold').unlink()
    assert verdict_outcomes(events)==[]
    # On again: the verdict, never delivered, is a new report.
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n');process.send_signal(signal.SIGHUP)
    wait(lambda rows:0 in verdict_outcomes(events),30)
    assert verdict_reports(events)==['rsync:unreadable']*2
    assert report_tokens(events)[1]!=first


def test_a_failed_verdict_report_is_sent_again_until_delivered(manager,monkeypatch):
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    write_config(root,'TELEMETRY=1\nRSYNC_ENABLED=1\n')
    (root/'report-exit').write_text('1')
    monkeypatch.setenv('TC_TEST_EIO',str(root/'dk2/.samba4/rsync'))
    start()
    # Each daemon that exits with it unanswered is replaced, and the report
    # handed to the next one.
    wait(lambda rows:verdict_outcomes(events)[:2]==[1,1],30)
    assert set(verdict_reports(events))=={'rsync:unreadable'}
    (root/'report-exit').unlink()
    wait(lambda rows:0 in verdict_outcomes(events),30)
    # Every try, the delivered one too, is one heartbeat: one token.
    assert len({t for reason,t in zip(reports(events),report_tokens(events)) if reason=='rsync:unreadable'})==1
    # Delivered: never sent again, though the verdict stays in the title. A
    # later report is the next one handed; the verdict's would come first.
    stuck_marker(root,events,wait)
    outcomes=verdict_outcomes(events)
    assert outcomes==[1]*(len(outcomes)-1)+[0]
    assert len(verdict_reports(events))==len(outcomes)
    assert verdicts(root)==(probe.RSYNC_UNREADABLE,)


def test_another_disks_copy_never_runs_when_the_payloads_disk_goes_away(manager):
    root,start,events,wait,inventory,volumes=manager
    install_on_usb(root)
    process=start();wait(serving,40)
    inventory(volumes[:1]);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='stop' for e in rows),20)
    # Two passes missed it: a definite absence, which doctor reports.
    wait(lambda _:manager_titles(root)[-1].endswith(' payload=missing'),20)
    assert len(smbd_starts(events()))==1
    assert stderr(root).count(f"manager: storage: the Samba files were installed on volume {VOLUMES['dk3']}, "
                              'which is not connected or lacks them')==1
    # The disk is back.
    inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len(smbd_starts(rows))==2,40)
    wait(lambda _:'payload=missing' not in manager_titles(root)[-1],20)
    assert f'{root}/dk3/.samba4' in (root/'ram/etc/smb.conf').read_text()


def test_the_disk_with_the_payload_may_come_back_under_another_uuid(manager):
    # diskd makes a volume's UUID from the kernel's name for its partition
    # too, so a USB disk that attaches as another sdN has another one.
    root,start,events,wait,inventory,volumes=manager
    install_on_usb(root)
    process=start();wait(serving,40)
    inventory(volumes[:1]);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='stop' for e in rows),20)
    renamed=dict(volumes[1],deviceName='sd3',partitions=[dict(volumes[1]['partitions'][0],uuid=bytes([0x44])*16)])
    inventory([volumes[0],renamed]);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len(smbd_starts(rows))==2,40)
    wait(lambda _:'payload=missing' not in manager_titles(root)[-1],20)
    assert f'{root}/dk3/.samba4' in (root/'ram/etc/smb.conf').read_text()


def test_an_internal_disk_that_comes_back_never_starts_its_old_samba(manager):
    # Installed on the USB disk while the internal one could not be used: it
    # comes first in every other way.
    root,start,events,wait,inventory,volumes=manager
    install_on_usb(root)
    inventory(volumes[1:]);(root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process=start();rows=wait(serving,40)
    inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    # Its share is served, by the same Samba.
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='reload' for e in rows),25)
    conf=(root/'ram/etc/smb.conf').read_text()
    assert '[Data]' in conf and f'{root}/dk3/.samba4' in conf and f'{root}/dk2/.samba4' not in conf
    assert smbd_starts(events())==smbd_starts(rows)
    # Nor after a restart, when both are there from the start.
    process.terminate();process.wait(timeout=30)
    start();wait(lambda rows:len(smbd_starts(rows))==2,40)
    assert f'{root}/dk3/.samba4' in (root/'ram/etc/smb.conf').read_text()
    assert not any(probe._title_payload_problems(t.split()) for t in manager_titles(root))


@pytest.mark.parametrize('change',['another-volume','no-checksum'])
def test_a_config_that_names_no_listed_volume_keeps_samba_off_until_it_does(manager,change):
    root,start,events,wait,_,_=manager
    config=(root/'config').read_text()
    process=start();wait(serving,40)
    if change=='another-volume':name_payload(root,uuid.UUID(int=0x44))
    else:(root/'config').write_text(re.sub('TC_SMBD_CRC32=.*\n','',config))
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='stop' for e in rows),20)
    wait(lambda _:manager_titles(root)[-1].endswith(' payload=missing'),20)
    assert ('the config names no volume with the Samba files' in stderr(root))==(change=='no-checksum')
    (root/'config').write_text(config)
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len(smbd_starts(rows))==2,40)


def test_new_checksums_for_the_same_volume_have_the_binaries_copied_again(manager):
    root,start,_,wait,_,_=manager
    good=deploy_checksum(root,rsync=True)
    process=start();wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    (root/'dk2/.samba4/smbd').write_bytes(good+b'# new\n')
    deploy_checksum(root,rsync=True)
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len(smbd_starts(rows))==2 and len(rsync_starts(rows))==2,40)
    assert (root/'ram/sbin/smbd').read_bytes()==good+b'# new\n'
    assert (root/'ram/sbin/rsync').read_bytes()==good+b'# new\n# rsync\n'
    assert not any(probe._title_payload_problems(t.split()) for t in manager_titles(root))


def test_rsync_files_leave_ram_with_the_payload_and_come_back_with_it(manager):
    root,start,events,wait,inventory,volumes=manager
    deploy_checksum(root,rsync=True)
    process=start();wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    inventory(volumes[1:]);(root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    until(root,lambda:not (root/'ram/sbin/rsync').exists() and not (root/'ram/etc/rsyncd.conf').exists())
    assert any(e['role']=='rsync' and e['kind']=='stop' for e in events())
    inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len(rsync_starts(rows))==2,40)
    assert (root/'ram/etc/rsyncd.conf').exists()


def test_rsync_disabled_after_its_disk_copy_failed_leaves_no_files_in_ram(manager):
    # The failed copy removed the binary; the configuration an earlier run
    # published goes once rsync is disabled, damaged or not.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    payload=root/'dk2/.samba4/rsync';good=payload.read_bytes()
    process=start()
    rows=wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    payload.write_bytes(good[:-1]+b'!')
    damage(root/'ram/sbin/rsync',good)
    os.kill(rsync_starts(rows)[0]['pid'],signal.SIGKILL)
    until(root,lambda:verdicts(root)==(probe.RSYNC_DAMAGED,))
    assert (root/'ram/etc/rsyncd.conf').exists()
    (root/'config').write_text((root/'config').read_text().replace('RSYNC_ENABLED=1','RSYNC_ENABLED=0'))
    process.send_signal(signal.SIGHUP)
    until(root,lambda:not (root/'ram/etc/rsyncd.conf').exists() and not (root/'ram/sbin/rsync').exists())
    until(root,lambda:verdicts(root)==())


def traces(root):
    """What the manager recorded for events no output shows (testhook.h)."""
    trace=root/'trace'
    return trace.read_text().splitlines() if trace.exists() else []


def rsync_deliveries(root):
    """What the manager did with the running rsync at each publish of rsync's
    files, in order (rsync_deliver)."""
    trace=root/'trace'
    return [l for l in (trace.read_text().splitlines() if trace.exists() else []) if l.startswith('rsync delivered:')]


@pytest.mark.parametrize('initial',[0,1])
def test_rsync_modules_follow_the_shares_and_the_running_rsync_keeps_serving(manager,initial):
    # rsync serves each share as a module (tests/native/test_staging.py) and
    # rereads its configuration at every connection: a disk coming or going,
    # or the disk-root option, republishes the modules and leaves the running
    # rsync alone. The manager records each delivery after the publish it
    # follows, so the files are in place once the line is.
    root,start,events,wait,inventory,volumes=manager
    deploy_checksum(root,rsync=True)
    def configure(disk_root):
        write_config(root,f'TELEMETRY=0\nRSYNC_ENABLED=1\nINTERNAL_SHARE_USE_DISK_ROOT={disk_root}\n')
    def modules():
        # The payload rules hold bytes that are no text on their own.
        text=(root/'ram/etc/rsyncd.conf').read_bytes().decode('utf-8','replace')
        return re.findall(r'^\[(.*)\]\npath = (.*)$',text,re.M)
    def data(disk_root):
        return ('Data',f'{root}/./dk2' if disk_root else f'{root}/dk2/ShareRoot')
    usb=('USB',f'{root}/./dk3')
    def republished(change):
        count=len(rsync_deliveries(root))
        change()
        process.send_signal(signal.SIGHUP)
        until(root,lambda:len(rsync_deliveries(root))>count,30)
        assert set(rsync_deliveries(root)[count:])=={'rsync delivered: no restart'}
    configure(initial)
    process=start()
    rows=wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    # rsync answers once the audit finds its own listeners (port 873); the
    # manager records the change.
    until(root,lambda:'answering rsync' in traces(root),20)
    rsync=rsync_starts(rows);smbd=smbd_starts(rows)
    assert modules()==[data(initial),usb]
    def usb_leaves():
        inventory(volumes[:1]);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n')
    republished(usb_leaves)
    assert modules()==[data(initial)]
    republished(lambda:configure(1-initial))
    assert modules()==[data(1-initial)]
    def usb_returns():
        inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    republished(usb_returns)
    assert modules()==[data(1-initial),usb]
    assert rsync_starts(events())==rsync and smbd_starts(events())==smbd
    assert not any(e['role']=='rsync' and e['kind']=='stop' for e in events())


def test_a_new_copy_of_rsync_restarts_the_running_one(manager):
    # Unlike new modules, a new copy of rsync, here from the payload's new
    # disk, reaches clients only through a restart: rsync_prepare kept the old
    # copy running while the new one was written. The old disk stays: were it
    # gone before the manager read the new config, rsync would stop with it and
    # the new copy would find none running.
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    shutil.copytree(root/'dk2/.samba4',root/'dk3/.samba4')
    process=start()
    rows=wait(lambda rows:rsync_starts(rows) and serving(rows),40)
    old=rsync_starts(rows)[0]
    count=len(rsync_deliveries(root))
    name_payload(root,'dk3')
    process.send_signal(signal.SIGHUP)
    rows=wait(lambda rows:len(rsync_starts(rows))==2,40)
    assert rsync_deliveries(root)[count:]==['rsync delivered: restart']
    assert [e['pid'] for e in rows if e['role']=='rsync' and e['kind']=='stop']==[old['pid']]


def test_rsync_files_an_earlier_manager_left_are_removed_when_rsync_is_off(manager):
    root,start,events,wait,_,_=manager
    (root/'ram/sbin').mkdir(parents=True,exist_ok=True);(root/'ram/etc').mkdir(parents=True,exist_ok=True)
    (root/'ram/sbin/rsync').write_bytes(b'old');(root/'ram/etc/rsyncd.conf').write_text('[Data]\n')
    start();wait(serving,40)
    until(root,lambda:not (root/'ram/sbin/rsync').exists() and not (root/'ram/etc/rsyncd.conf').exists())


def test_a_damaged_payload_gives_way_to_missing_when_no_disk_holds_it(manager):
    # payload=damaged speaks for the payload a disk holds; once none does, the
    # title says nothing about it until payload=missing is confirmed.
    root,start,events,wait,inventory,volumes=manager
    payload=root/'dk2/.samba4/smbd'
    good=deploy_checksum(root)
    payload.write_bytes(good[:-1]+b'!')
    process=start()
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_DAMAGED,))
    inventory(volumes[1:]);(root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_MISSING,))
    titles=[probe._title_payload_problems(t.split()) for t in manager_titles(root)]
    last_damaged=max(i for i,t in enumerate(titles) if probe.DISK_PAYLOAD_DAMAGED in t)
    first_missing=min(i for i,t in enumerate(titles) if probe.DISK_PAYLOAD_MISSING in t)
    assert last_damaged<first_missing
    assert any(t==() for t in titles[last_damaged+1:first_missing])


def test_smbd_that_fails_its_checksum_never_runs_and_staging_waits_longer(manager):
    root,start,events,wait,_,_=manager
    payload=root/'dk2/.samba4/smbd'
    good=deploy_checksum(root)
    # Same size, other bytes: what a disk returning stale blocks would give.
    payload.write_bytes(good[:-1]+b'!')
    start()
    # Retries wait 1x, 3x, then 12x TC_STORAGE_RETRY_MS (0.5, 1.5, 6 s here)
    # and go on at 12x; each wait is logged once, and the damage once, since
    # a retry checks the disk copy where it is.
    until(root,lambda:stage_retries(root)[:3]==[500,1500,6000],40)
    time.sleep(6.5)
    assert stage_retries(root)==[500,1500,6000]
    assert runtime_log(root).count('copy verify failed: ')==1
    assert not smbd_starts(events()) and not (root/'ram/sbin/smbd').exists()
    assert not serving(events())
    # Doctor and deploy read this to say "reinstall" instead of waiting.
    assert verdicts(root)==(probe.DISK_PAYLOAD_DAMAGED,)
    payload.write_bytes(good)
    rows=wait(lambda rows:smbd_starts(rows),30)
    assert (root/'ram/sbin/smbd').read_bytes()==good
    assert len(smbd_starts(rows))==1
    assert verdicts(root)==()


def test_payload_removal_stops_samba_even_with_other_disk_available(manager):
    root,start,_,wait,inventory,volumes=manager
    process=start();wait(started('smbd'))
    inventory(volumes[1:]);(root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='stop' for e in rows),20)
    # Keep a data-only disk present throughout; RAM's old smbd image is not
    # sufficient authority to resume without a valid payload, by user choice.
    inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len([e for e in rows if e['role']=='smbd' and e['kind']=='start'])==2,20)


def test_title_names_a_payload_missing_from_every_disk_until_it_returns(manager):
    # An Erase in AirPort Utility leaves the disk without a payload while other
    # disks stay usable. Doctor and activation read payload=missing from the
    # title to say "reinstall" instead of waiting for Samba.
    root,start,_,wait,inventory,volumes=manager
    def last_title():
        titles=manager_titles(root)
        return titles[-1] if titles else ''
    process=start();wait(started('smbd'))
    assert not any('payload=missing' in title for title in manager_titles(root))
    inventory(volumes[1:]);(root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='stop' for e in rows),20)
    wait(lambda _:last_title().endswith(' payload=missing'),20)
    inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len([e for e in rows if e['role']=='smbd' and e['kind']=='start'])==2,20)
    wait(lambda _:'payload=missing' not in last_title(),20)


@pytest.mark.parametrize('case',['unclaimed-disk','failed-inspection','read-only-disk'])
def test_title_never_calls_a_payload_missing_without_a_definite_absence(manager,case):
    # The payload disk could not be claimed, its inspection failed, or it is
    # mounted read-only and so never inspected: each may yet hold the payload,
    # so none is reported as missing, even with another usable disk that holds
    # none and after the confirming second pass.
    root,start,_,wait,_,_=manager
    if case=='unclaimed-disk':
        (root/'fail-claim').write_text('dk2')
    elif case=='failed-inspection':
        home=root/'dk2/.samba4';(home/'private').rename(home/'private.saved')
    else:
        (root/'mounts').write_text(f'{root}/dk2 dk2 0\n{root}/dk3 dk3 1\n')
    start()
    if case!='read-only-disk':
        # The storage pass finished: it logged the failure it will retry.
        wait_storage_failure(root,'activate' if case=='unclaimed-disk' else 'payload inspection')
    wait(lambda rows:any(e['role']=='discovery' and '--diskless' in e['args'] for e in rows))
    # Past the confirming pass a definite absence would have had.
    time.sleep(TIMINGS['TC_PAYLOAD_RECHECK_MS']/1000+2)
    assert manager_titles(root)
    assert not any('payload=missing' in title for title in manager_titles(root))


def test_a_disk_that_cannot_be_claimed_does_not_hide_that_the_payload_is_gone(manager):
    # Samba never runs from that disk, so it is no reason to wait, nor what the
    # title says of the disks (unmounted=), which doctor would take as the
    # whole answer.
    root,start,events,wait,inventory,volumes=manager
    broken=dict(deviceName='sd2',partitions=[dict(deviceName='dk4',name='More',format='hfs',users=1,uuid=bytes([0x33])*16)])
    inventory([volumes[1],broken]);(root/'fail-claim').write_text('/dk4')
    start();wait_storage_failure(root,'activate')
    until(root,lambda:verdicts(root)==(probe.DISK_PAYLOAD_MISSING,))
    time.sleep(TIMINGS['TC_UNMOUNTED_MS']/1000+1)
    assert not any('unmounted=' in title for title in manager_titles(root))
    assert not smbd_starts(events())


def test_a_device_without_a_volume_is_not_said_to_miss_the_payload(manager):
    # Its one disk is unplugged or lists no volume, which is what Checkup says
    # then: a reinstall has nowhere to go.
    root,start,_,wait,inventory,_=manager
    process=start();wait(serving,40)
    inventory([]);(root/'mounts').write_text('')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='stop' for e in rows),20)
    # Past the pass that would confirm it.
    time.sleep(TIMINGS['TC_PAYLOAD_RECHECK_MS']/1000+2)
    assert not any('payload=missing' in title for title in manager_titles(root))


def test_title_waits_for_a_second_pass_before_calling_the_payload_missing(manager):
    # One pass with no payload anywhere, as when a disk enumerates after boot
    # settles, is not enough: a payload back by the confirming pass is never
    # reported missing, and Samba starts again.
    root,start,_,wait,inventory,volumes=manager
    process=start();wait(started('smbd'))
    inventory(volumes[1:]);(root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='stop' for e in rows),20)
    # The disk arrives: the manager reads MaSt again at once.
    inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len([e for e in rows if e['role']=='smbd' and e['kind']=='start'])==2,20)
    # Past the confirming pass the first one scheduled.
    time.sleep(TIMINGS['TC_PAYLOAD_RECHECK_MS']/1000+1)
    assert not any('payload=missing' in title for title in manager_titles(root))


def storage_trace(root):
    """The manager's storage passes and payload verdicts, each with its time
    on the manager's own clock."""
    path=root/'trace'
    rows=[]
    for line in (path.read_text().splitlines() if path.exists() else []):
        what,sep,at=line.rpartition(' at ')
        if sep and what.startswith(('storage pass','payload ')):
            rows.append((what,int(at)))
    return rows


def test_a_pass_sooner_than_the_recheck_does_not_confirm_a_missing_payload(manager):
    # A disk event (or a settings change) runs another pass within
    # TC_PAYLOAD_RECHECK_MS of the first that found no payload: two passes,
    # but not far enough apart to tell a disk still enumerating from an erase.
    # Every time here is the manager's own, from its trace.
    root,start,_,wait,inventory,volumes=manager
    os.mkfifo(root/'disk-events')
    recheck=TIMINGS['TC_PAYLOAD_RECHECK_MS']
    def trace():return storage_trace(root)
    process=start();wait(started('smbd'))
    inventory(volumes[1:]);(root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda _:any(what=='storage pass: no payload' for what,_ in trace()),20)
    fd=os.open(root/'disk-events',os.O_WRONLY|os.O_NONBLOCK)
    try:os.write(fd,b'x')
    finally:os.close(fd)
    wait(lambda _:any(what=='payload missing' for what,_ in trace()),20)
    rows=trace()
    first=next(i for i,(what,_) in enumerate(rows) if what=='storage pass: no payload')
    verdict=next(i for i,(what,_) in enumerate(rows) if what=='payload missing')
    absent=rows[first:verdict];t0=absent[0][1]
    # Every pass from the first that found no payload to the verdict found
    # none; the disk event's came sooner than the recheck and confirmed
    # nothing; the verdict came with the first pass the recheck time later.
    assert all(what=='storage pass: no payload' for what,_ in absent), rows
    assert len(absent)>=3 and absent[1][1]-t0<recheck, rows
    assert all(at-t0<recheck for _,at in absent[1:-1]) and absent[-1][1]-t0>=recheck, rows
    assert rows[verdict][1]==absent[-1][1], rows
    wait(lambda _:manager_titles(root)[-1].endswith(' payload=missing'),20)


def blocked(rows,role):
    return len([e for e in rows if e.get('kind')=='blocked' and e['role']==role])


def first_pass_without_the_payload(root,wait):
    wait(lambda _:any(what=='storage pass: no payload' for what,_ in storage_trace(root)),20)


def test_an_unanswered_disk_list_never_confirms_a_missing_payload(manager):
    # The USB disk arrives after the first pass missed it, and diskd, scanning
    # it, does not answer MaSt until long past the recheck: the only list the
    # manager has is older than the disk.
    root,start,_,wait,inventory,volumes=manager
    install_on_usb(root)
    inventory(volumes[:1]);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n')
    (root/'mast-hold').touch()
    process=start()
    wait(lambda rows:blocked(rows,'inventory')>=1,20)
    # The first read gives the list without the disk, the next one waits.
    (root/'mast-hold').write_text('the next one')
    first_pass_without_the_payload(root,wait)
    inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:blocked(rows,'inventory')>=2,20)
    time.sleep(TIMINGS['TC_PAYLOAD_RECHECK_MS']/1000+2)
    assert not any('payload=missing' in title for title in manager_titles(root))
    (root/'mast-hold').unlink()
    wait(serving,40)
    assert not any('payload=missing' in title for title in manager_titles(root))


def test_a_disk_list_begun_before_the_first_pass_ended_never_confirms_a_missing_payload(manager):
    # The first pass is still running when the manager asks for the disks
    # again, and the answer, from before the USB disk arrived, comes after the
    # recheck time: it is newer than the first pass only by when it ended.
    root,start,_,wait,inventory,volumes=manager
    install_on_usb(root)
    inventory(volumes[:1]);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n')
    (root/'mast-hold').touch();(root/'hold-activation').touch()
    start();wait(lambda rows:blocked(rows,'inventory')>=1,20)
    (root/'mast-hold').write_text('the second')
    wait(lambda rows:blocked(rows,'activation')>=1 and blocked(rows,'inventory')>=2,20)
    (root/'hold-activation').unlink()
    first_pass_without_the_payload(root,wait)
    time.sleep(TIMINGS['TC_PAYLOAD_RECHECK_MS']/1000+1)
    (root/'mast-hold').write_text('the third')
    # Time enough for a recheck to run on the second list.
    wait(lambda rows:blocked(rows,'inventory')>=3,20);time.sleep(2)
    inventory(volumes);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    (root/'mast-hold').unlink()
    wait(serving,40)
    assert not any(what=='payload missing' for what,_ in storage_trace(root)), storage_trace(root)


def test_a_retry_pass_over_another_disk_never_confirms_a_missing_payload(manager):
    # The files are back right after the first pass missed them. Another disk
    # does not mount, and the passes that only retry it keep the first pass's
    # word about the files, the one that ends after the recheck time too.
    root,start,_,wait,inventory,volumes=manager
    broken=dict(deviceName='sd2',partitions=[dict(deviceName='dk4',name='More',format='hfs',users=1,uuid=bytes([0x33])*16)])
    inventory([*volumes,broken]);(root/'fail-claim').write_text('dk4')
    write_config(root,'TELEMETRY=0\nDISKD_USE_VOLUME_ATTEMPTS=1\n')
    smbd=root/'dk2/.samba4/smbd';away=smbd.with_name('smbd.away');smbd.rename(away)
    start();first_pass_without_the_payload(root,wait)
    away.rename(smbd)
    # The second retry starts 2 s after the first pass, with a newer disk list.
    wait(lambda _:len(storage_trace(root))>=2,20)
    (root/'hold-activation').touch()
    wait(lambda rows:blocked(rows,'activation')>=1,20)
    time.sleep(TIMINGS['TC_PAYLOAD_RECHECK_MS']/1000)
    (root/'hold-activation').unlink()
    wait(serving,60)
    assert not any(what=='payload missing' for what,_ in storage_trace(root)), storage_trace(root)


def test_data_disk_removal_reloads_without_restarting_unaffected_samba(manager):
    root,start,events,wait,inventory,volumes=manager
    process=start();initial=wait(started('smbd'))
    pid=next(e['pid'] for e in initial if e['role']=='smbd' and e['kind']=='start')
    inventory(volumes[:1]);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='reload' for e in rows),20)
    assert '[USB]' not in (root/'ram/etc/smb.conf').read_text()
    assert [e['pid'] for e in events() if e['role']=='smbd' and e['kind']=='start']==[pid]
    os.kill(pid,0)


def test_failed_payload_switch_then_reversion_recopies_ram_image(manager):
    root,start,events,wait,inventory,volumes=manager
    process=start();wait(started('smbd'))
    external=root/'dk3/.samba4'
    shutil.copytree(root/'dk2/.samba4',external);shutil.rmtree(external/'logs')
    (external/'logs').write_text('stage collision');name_payload(root,'dk3')
    inventory(volumes[1:]);(root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='stop' for e in rows),20)
    # The image is removed by the next stage job, after another storage job.
    deadline=time.monotonic()+20
    while (root/'ram/sbin/smbd').exists() and time.monotonic()<deadline:time.sleep(.05)
    assert not (root/'ram/sbin/smbd').exists()
    # Desired state reverts to the old applied config, whose image was already
    # removed. Comparing only desired/applied config would skip the required copy.
    inventory(volumes);name_payload(root,'dk2');(root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len([e for e in rows if e['role']=='smbd' and e['kind']=='start'])==2,25)
    assert (root/'ram/sbin/smbd').read_bytes()==(root/'dk2/.samba4/smbd').read_bytes()


def test_unavailable_mast_retains_service_and_singleton_refuses_duplicate(manager,manager_tools):
    root,start,events,wait,_,_=manager
    process=start();wait(started('smbd'))
    (root/'bad-mast').touch();process.send_signal(signal.SIGHUP)
    time.sleep(1)
    assert not any(e['role']=='smbd' and e['kind']=='stop' for e in events())
    # A live manager keeps the singleton through the 15-second contention window.
    duplicate=subprocess.run([str(manager_tools[1]),'manager'],capture_output=True,timeout=30)
    assert duplicate.returncode==1
    assert process.poll() is None


def test_telemetry_preference_does_not_reload_samba(manager):
    root,start,events,wait,_,_=manager
    process=start();wait(started('smbd'))
    write_config(root,'TELEMETRY=1\n');process.send_signal(signal.SIGHUP)
    wait(started('telemetry'))
    assert not any(e['role']=='smbd' and e['kind'] in ('reload','stop') for e in events())
    write_config(root,'TELEMETRY=0\n');process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='telemetry' and e['kind']=='stop' for e in rows))


def test_an_old_telemetry_daemon_holds_back_only_telemetry_until_it_is_killed(manager):
    # An earlier generation's daemon that ignores TERM: Samba starts and
    # serves meanwhile, ours waits, and the old one gets SIGKILL after
    # TC_STALE_KILL_MS like any other foreign role.
    root,start,events,wait,_,_=manager
    foreign=sleeper(ignore_term=True)
    try:
        external(root,f'{foreign.pid} 1 {foreign.pid} S telemetry /old/telemetry --daemon\n')
        write_config(root,'TELEMETRY=1\n')
        start();wait(started('smbd'))
        assert not any(e['role']=='telemetry' for e in events())
        assert foreign.wait(timeout=15)==-signal.SIGKILL
        wait(started('telemetry'),30)
    finally:
        if foreign.poll() is None:foreign.kill()
        foreign.wait()


def test_failed_name_read_keeps_last_identity_without_renaming_samba(manager):
    root,start,events,wait,_,_=manager
    process=start();wait(started('smbd'))
    before=(root/'ram/etc/smb.conf').read_bytes()
    (root/'bad-name').touch();write_config(root,'TELEMETRY=1\n')
    process.send_signal(signal.SIGHUP)
    # Telemetry starting proves the same settings job completed, avoiding a
    # timing assertion that could pass before the failed name read was handled.
    wait(started('telemetry'))
    assert (root/'ram/etc/smb.conf').read_bytes()==before
    assert not any(e['role']=='smbd' and e['kind'] in ('reload','stop') for e in events())


def test_rename_remaps_and_renames_samba_while_settings_reads_fail(manager):
    # smbd resolves its own hostname at every login (issue #54): an unmapped
    # new name stalls every login, so a rename must not wait for ACP.
    root,start,events,wait,_,_=manager
    start()
    wait(lambda rows:discovery_names(rows)==['capsule'])
    (root/'bad-auth').touch() # every settings read now fails
    (root/'hostname').write_text('renamed\n')
    rows=wait(lambda rows:discovery_names(rows)==['capsule','renamed'])
    assert [e['netbios'] for e in rows if e['role']=='smbd' and e['kind']=='reload']==['renamed']
    assert (root/'hosts').read_text()=='127.0.0.1\trenamed renamed.local\n'


def test_failed_name_read_keeps_the_server_string_but_follows_a_hostname_rename(manager):
    root,start,events,wait,_,_=manager
    (root/'name').write_text('Capsule Server')
    start()
    wait(lambda rows:discovery_names(rows)==['capsule'])
    (root/'bad-name').touch()
    (root/'hostname').write_text('renamed\n')
    wait(lambda rows:discovery_names(rows)==['capsule','renamed'])
    conf=(root/'ram/etc/smb.conf').read_text()
    assert 'netbios name = renamed' in conf
    assert 'server string = Capsule Server' in conf


def test_diskless_discovery_does_not_wait_for_authentication(manager):
    root,start,events,wait,inventory,_=manager
    inventory([]);(root/'bad-auth').touch()
    start()
    wait(lambda rows:any(e['role']=='discovery' and '--diskless' in e['args'] for e in rows))
    assert not any(e['role']=='smbd' for e in events())


def test_server_string_change_keeps_existing_discovery_generation(manager):
    root,start,events,wait,_,_=manager
    (root/'name').write_text('CapsuleLongName First')
    process=start()
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows))
    before=[e['pid'] for e in values if e['role']=='discovery' and e['kind']=='start']
    (root/'name').write_text('CapsuleLongName Second');process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='reload' for e in rows))
    assert [e['pid'] for e in events() if e['role']=='discovery' and e['kind']=='start']==before
    assert 'CapsuleLongName Second' in (root/'ram/etc/smb.conf').read_text()


def test_discovery_stays_diskless_until_smbd_listens(manager):
    root,start,_,wait,_,_=manager
    (root/'smbd-hold').touch();(root/'record-fstat').touch()
    start()
    def shared(rows):return [e for e in rows if e['role']=='discovery' and '--adisk-share' in e['args']]
    # A second probe starts only after the first one's result was applied.
    values=wait(lambda rows:len([e for e in rows if e['role']=='fstat'])>=2 or shared(rows))
    assert not shared(values)
    (root/'smbd-hold').unlink()
    values=wait(shared)
    smbd=next(e for e in values if e['role']=='smbd' and e['kind']=='start')
    assert smbd['at']<shared(values)[0]['at']


def test_rsync_is_owned_then_drained_before_its_ram_files_are_removed(manager):
    root,start,_,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    process=start();values=wait(started('rsync'))
    rsync=next(e for e in values if e['role']=='rsync' and e['kind']=='start')
    assert rsync['ppid']==process.pid and rsync['group']==rsync['pid']
    assert rsync['args'][:2]==['--daemon','--no-detach']
    write_config(root,'TELEMETRY=0\nRSYNC_ENABLED=0\n');process.send_signal(signal.SIGHUP)
    wait(lambda rows:any(e['role']=='rsync' and e['kind']=='stop' for e in rows)
         and not (root/'ram/sbin/rsync').exists() and not (root/'ram/etc/rsyncd.conf').exists())
    assert not (root/'ram/etc/rsyncd.conf').exists()
    with pytest.raises(ProcessLookupError):os.kill(rsync['pid'],0)


def sleeper(ignore_term=False):
    code=('import signal,time\n'+('signal.signal(signal.SIGTERM,signal.SIG_IGN)\n' if ignore_term else '')+
          'print("ready",flush=True)\ntime.sleep(60)\n')
    child=subprocess.Popen([sys.executable,'-c',code],stdout=subprocess.PIPE,text=True,start_new_session=True)
    assert child.stdout.readline().strip()=='ready'
    return child


def rsync_starts(rows):return [e for e in rows if e['role']=='rsync' and e['kind']=='start']
# A payload rsyncd.conf that staging refuses: a line longer than it reads.
UNSTAGEABLE_RSYNC_CONF='motd file = '+'x'*3000+'\n'


@pytest.mark.parametrize('enabled',[False,True])
def test_rsync_clients_and_ssh_servers_are_left_running(manager,enabled):
    root,start,events,wait,_,_=manager
    if enabled:deploy_checksum(root,rsync=True)
    # Issue #346: a client run by hand on the device, and the servers sshd
    # starts for a remote client, are named rsync too. They are the user's
    # transfers, not a stale daemon, and must not hold back the managed one.
    commands=['/mnt/Memory/samba4/sbin/rsync -rlptD --info=progress2 /Volumes/dk2/ShareRoot/ 192.168.1.248::Data/',
              'rsync --server -logDtpre.iLsfxCIvu . /Volumes/dk2/ShareRoot/',
              'rsync --server --daemon .']
    users=[sleeper() for _ in commands]
    try:
        external(root,''.join(
            f'{child.pid} 1 {child.pid} S rsync {command}\n' for child,command in zip(users,commands)))
        (root/'record-audit').touch()
        process=start()
        wait(started('rsync') if enabled else started('smbd'))
        for count in (2,3):
            process.send_signal(signal.SIGHUP)
            wait(lambda rows:sum(e['role']=='audit' for e in rows)>=count)
        assert all(child.poll() is None for child in users)
        assert len(rsync_starts(events()))==(1 if enabled else 0)
        assert 'SIGKILL' not in runtime_log(root)
    finally:
        for child in users:
            if child.poll() is None:child.kill()
            child.wait()


def test_foreign_rsync_daemon_is_stopped_before_the_managed_one_starts(manager):
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    foreign=sleeper()
    try:
        external(root,
            f'{foreign.pid} 1 {foreign.pid} S rsync /mnt/Memory/samba4/sbin/rsync --daemon --no-detach\n')
        start()
        values=wait(lambda rows:foreign.poll() is not None and rsync_starts(rows))
        assert foreign.returncode==-signal.SIGTERM
        assert len(rsync_starts(values))==1
        # Routine SIGTERM cleanup is not logged.
        assert 'foreign rsync' not in runtime_log(root)
    finally:
        if foreign.poll() is None:foreign.kill()
        foreign.wait()


def test_term_resistant_rsync_daemon_is_killed_and_logged_once(manager):
    root,start,events,wait,_,_=manager
    deploy_checksum(root,rsync=True)
    foreign=sleeper(ignore_term=True)
    try:
        external(root,
            f'{foreign.pid} 1 {foreign.pid} S rsync /mnt/Memory/samba4/sbin/rsync --daemon --no-detach\n')
        (root/'record-audit').touch()
        start()
        # timestamped_fprintf writes the prefix/body separately: wait for the
        # complete event, not the PID in a partially written log line.
        message=rf'foreign rsync pid {foreign.pid} \(group {foreign.pid}\) ignored SIGTERM for \d+ ms; sending SIGKILL\n'
        until(root,lambda:re.search(message,runtime_log(root)),timeout=25)
        # Leave the killed child unreaped: the fake ps keeps listing it, as
        # Apple's ps would list a process stuck in the kernel. Later audits
        # resend SIGKILL without logging again, and rsync stays blocked.
        audits=sum(e['role']=='audit' for e in events())
        wait(lambda rows:sum(e['role']=='audit' for e in rows)>=audits+3)
        assert runtime_log(root).count(f'foreign rsync pid {foreign.pid} ')==1
        assert not rsync_starts(events())
        assert foreign.wait(timeout=5)==-signal.SIGKILL
        wait(started('rsync'))
        assert runtime_log(root).count('sending SIGKILL')==1
    finally:
        if foreign.poll() is None:foreign.kill()
        foreign.wait()


def test_missing_diskd_is_started_on_loopback_and_survives_manager_stop(manager):
    root,start,_,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts').write_text('')
    process=start();values=wait(started('diskd'))
    diskd=next(e for e in values if e['role']=='diskd' and e['kind']=='start')
    assert diskd['args']==['-i','lo0','-d','local.']
    process.terminate();assert process.wait(timeout=10)==0
    # diskd is Apple's storage owner. Stopping our manager must not take it
    # down with Samba/discovery; it is adopted by init until the next boot.
    os.kill(diskd['pid'],0)


def test_diskd_handoff_blocks_claims_and_samba_until_old_owner_exits(manager):
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'record-acp').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    # A pipe holds Apple's deferred TERM cleanup, independent of a fake
    # process lifetime. The test advances only after the signal is observed.
    child=subprocess.Popen([sys.executable,'-c',
        'import os,signal,sys\nfrom pathlib import Path\n'
        'signal.signal(signal.SIGTERM,lambda s,f:print("term",flush=True))\n'
        'print("ready",flush=True)\nos.read(0,1)\nPath(sys.argv[1]).write_text("")\n',str(root/'mounts')],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,start_new_session=True)
    try:
        assert child.stdout.readline().strip()=='ready'
        external(root,f'{child.pid} 1 {child.pid} S diskd /sbin/diskd -i bridge0 -d local.\n',**IDLE_STOCK)
        start()
        import select
        assert select.select([child.stdout],[],[],15)[0]
        assert child.stdout.readline().strip()=='term'
        # Read the manager's own phase before releasing the old owner.
        wait_log(root,'diskd: stopping',timeout=15)
        assert child.poll() is None
        assert not smbd_starts(events())
        assert not any(e['role']=='acp' and str(e.get('key','')).startswith('path:s:') for e in events())
        child.stdin.write('x');child.stdin.flush();child.wait(timeout=5)
        wait(started('smbd'),timeout=30)
    finally:
        if child.poll() is None:child.kill()
        child.wait()


class StockDiskd:
    """Apple's diskd idle in its event loop (or asleep in `wmesg`): it notes
    its TERM and exits only when release() says so, as its cleanup can wait
    on ACPd for good."""
    def __init__(self,root,wmesg='kqread'):
        self.process=subprocess.Popen([sys.executable,'-c',
            'import os,signal,sys\nfrom pathlib import Path\n'
            'signal.signal(signal.SIGTERM,lambda s,f:print("term",flush=True))\n'
            'print("ready",flush=True)\nos.read(0,1)\nPath(sys.argv[1]).write_text("")\n',str(root/'mounts')],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,start_new_session=True)
        assert self.process.stdout.readline().strip()=='ready'
        (root/'diskd-absent').touch()
        (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
        external(root,f'{self.process.pid} 1 {self.process.pid} S diskd /sbin/diskd -i bridge0 -d local.\n',
                 wmesg=wmesg,slept=5)
    def termed(self,timeout=15):
        import select
        assert select.select([self.process.stdout],[],[],timeout)[0],'no TERM'
        assert self.process.stdout.readline().strip()=='term'
    def release(self):
        self.process.stdin.write('x');self.process.stdin.flush();self.process.wait(timeout=5)
    def close(self):
        if self.process.poll() is None:self.process.kill()
        self.process.wait()


class FakeAcpd:
    """ACPd's TCP listener on one loopback address. It keeps each request and
    answers it with a header and one element in two writes, as a streamed
    reply comes; connection N is handled as `behavior` says: 'silent' (held
    open, never answered), 'reset' (closed with a reset), 'close' (closed
    without a reply)."""
    def __init__(self,host,behavior=None):
        import socket,threading
        self.requests=[];self.behavior=behavior or {};self.held=[]
        self.server=socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET)
        self.server.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        self.server.bind((host,0));self.server.listen(16)
        self.port=self.server.getsockname()[1]
        threading.Thread(target=self.serve,daemon=True).start()
    def serve(self):
        import socket,struct
        from timecapsulesmb.integrations import acp
        while True:
            try:conn,_=self.server.accept()
            except OSError:return
            data=b''
            while len(data)<144:
                chunk=conn.recv(144-len(data))
                if not chunk:break
                data+=chunk
            self.requests.append(data)
            how=self.behavior.get(len(self.requests))
            if how=='silent':
                self.held.append(conn);continue
            if how=='reset':
                conn.setsockopt(socket.SOL_SOCKET,socket.SO_LINGER,struct.pack('ii',1,0));conn.close();continue
            if how!='close':
                # The client closes after the first byte, as ACPd's
                # clients may: the second write can find it reset.
                try:
                    conn.sendall(acp._compose_header(command=acp.COMMAND_GETPROP))
                    time.sleep(.05)
                    conn.sendall(acp._compose_property_element('syUT',123))
                except OSError:
                    pass
            conn.close()
    def close(self):
        self.server.close()
        for conn in self.held:conn.close()


def acpd_rows(root):
    # ACPd, a wcifsfs it has not reaped, as in the field's wedged devices, and
    # an sshd it started, which is only counted.
    processes(root,'apple-acpd','190 1 190 S ACPd /sbin/ACPd\n367 190 367 Z wcifsfs wcifsfs\n'
                                '402 190 402 S sshd /usr/sbin/sshd\n')


def acpd_reads(root,timeout=15):
    log=wait_log(root,'manager: diskd: acpd reads ',timeout)
    return re.search(r'manager: diskd: acpd reads (.*)',log)[1]


@pytest.mark.parametrize('host',['::1','127.0.0.1'])
def test_term_logs_the_owner_and_acpd_then_times_acpd_reads(manager,monkeypatch,host):
    # The reads go to whichever loopback address ACPd listens on, with the
    # admin password keyed in exactly as integrations/acp.py sends it, and
    # read each whole reply before closing.
    from timecapsulesmb.integrations import acp
    if ':' in host and not has_ipv6_loopback():pytest.skip('this computer has no IPv6 loopback')
    root,start,events,wait,_,_=manager
    listener=FakeAcpd(host);monkeypatch.setenv('TC_TEST_ACPD_PORT',str(listener.port))
    stock=StockDiskd(root)
    try:
        acpd_rows(root)
        start();stock.termed()
        line=wait_log(root,'manager: diskd: TERM ')
        term=re.search(r'manager: diskd: TERM (.*)',line)[1]
        assert term.startswith(f'diskd={stock.process.pid}:3:kqread:5:')
        assert ' acpd=190:3:-:0:0 acpd_children=wcifsfs:367:Z,+1 acp=0 ' in term
        # ACPd's CPU time never changes here: quiet since the manager's
        # first table, at least the window.
        quiet=int(re.search(r' acpd_quiet=(\d+) disk_work_ago=-1 netbios_ago=-1 uptime=\d+$',term)[1])
        assert quiet>=TIMINGS['TC_ACPD_QUIET_MS']
        assert re.fullmatch(r'ms=\d+(,\d+){7}',acpd_reads(root))
        assert listener.requests==[acp._compose_message(acp.COMMAND_GETPROP,'password',
            acp._compose_property_element('syUT',None),flags=4)]*8
        stock.release();wait(started('smbd'),timeout=30)
    finally:
        stock.close();listener.close()


@pytest.mark.parametrize('how,result',[('silent','timeout=3'),('reset','reset=3')])
def test_acpd_reads_stop_at_the_first_unanswered_one_without_holding_the_handoff(manager,monkeypatch,how,result):
    root,start,events,wait,_,_=manager
    listener=FakeAcpd('127.0.0.1',{3:how,2:'close'});monkeypatch.setenv('TC_TEST_ACPD_PORT',str(listener.port))
    stock=StockDiskd(root)
    try:
        start();stock.termed()
        # The TERM went out first, and the handoff carries on past the read.
        wait_log(root,'manager: diskd: TERM ')
        stock.release();wait(started('smbd'),timeout=30)
        # A close after the accept is an answer too; a reset is not.
        assert re.fullmatch(rf'ms=\d+,\d+ {result}',acpd_reads(root))
        assert len(listener.requests)==3
    finally:
        stock.close();listener.close()


def test_acpd_reads_report_no_listener_on_either_address(manager):
    # The fixture's port, which nothing listens on.
    root,start,events,wait,_,_=manager
    stock=StockDiskd(root)
    try:
        start();stock.termed()
        assert acpd_reads(root)=='ms= refused=1'
        stock.release();wait(started('smbd'),timeout=30)
    finally:
        stock.close()


def test_acpd_reads_stopped_with_the_manager_are_not_a_timeout(manager,monkeypatch):
    root,start,events,wait,_,_=manager
    listener=FakeAcpd('127.0.0.1',{1:'silent'});monkeypatch.setenv('TC_TEST_ACPD_PORT',str(listener.port))
    stock=StockDiskd(root)
    try:
        process=start();stock.termed()
        deadline=time.monotonic()+15
        while not listener.requests:
            assert time.monotonic()<deadline,'no read';time.sleep(.05)
        process.terminate();assert process.wait(timeout=20)==0
        assert acpd_reads(root)=='ms= stopped=1'
    finally:
        stock.close();listener.close()


def test_acpd_reads_without_the_password_are_not_run(manager):
    root,start,events,wait,_,_=manager
    (root/'bad-auth').touch()
    stock=StockDiskd(root)
    try:
        start();stock.termed()
        wait_log(root,'manager: diskd: acpd reads not run: no password (status 1)')
        assert 'manager: diskd: acpd reads ms=' not in runtime_log(root)
    finally:
        stock.close()


def watch_lines(root,what):
    return [int(n) for n in re.findall(rf'manager: diskd: {what} for (\d+) s: diskd=',runtime_log(root))]


def test_an_owner_that_never_exits_after_its_term_is_watched_and_reported_once(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    stock=StockDiskd(root)
    try:
        acpd_rows(root)
        start();stock.termed()
        # The cadence is tests/native/unit/test_diskd.c's; here the lines and
        # the one report come out of the manager.
        wait(lambda rows:reports(events)==['diskd:stopping:none'],timeout=60)
        held=watch_lines(root,'stopping')
        assert held and held==sorted(held)
        assert 'acpd_children=wcifsfs:367:Z,+1' in runtime_log(root)
        until(root,lambda:len(watch_lines(root,'stopping'))>len(held),timeout=60)
        assert reports(events)==['diskd:stopping:none']
        stock.release();wait(started('smbd'),timeout=30)
    finally:
        stock.close()


def test_an_owner_already_wedged_when_the_manager_starts_is_watched_while_busy(manager):
    # A manager started after the deadlock finds diskd asleep in netio: its
    # TERM waits for good, and the watch says so.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    stock=StockDiskd(root,wmesg='netio')
    try:
        start()
        wait(lambda rows:reports(events)==['diskd:quiesce:busy'],timeout=60)
        assert watch_lines(root,'busy')
        assert 'manager: diskd: TERM ' not in runtime_log(root)
    finally:
        stock.close()


def test_an_idle_owner_waits_while_acpd_runs_and_gets_its_term_once_acpd_is_quiet(manager):
    # ACPd running may be in a call into diskd that the TERM would deadlock
    # with (README F19). A runnable ACPd row starts the quiet stretch again at
    # every table read, with no timing in the test; one asleep with flat CPU
    # lets the TERM go.
    root,start,events,wait,_,_=manager
    stock=StockDiskd(root)
    try:
        processes(root,'apple-acpd','190 1 190 R ACPd /sbin/ACPd\n',cpu_us=7000)
        start()
        # The manager's own watch says the TERM is being held, ACPd not quiet.
        until(root,lambda:len(watch_lines(root,'busy'))>=2,timeout=30)
        assert re.findall(r'busy for \d+ s: .* acpd_quiet=0 ',runtime_log(root))
        assert 'manager: diskd: TERM ' not in runtime_log(root)
        processes(root,'apple-acpd','190 1 190 S ACPd /sbin/ACPd\n',wmesg='netio',slept=9,cpu_us=7000)
        stock.termed(timeout=30)
        term=re.search(r'manager: diskd: TERM (.*)',wait_log(root,'manager: diskd: TERM '))[1]
        assert int(re.search(r' acpd_quiet=(\d+) ',term)[1])>=TIMINGS['TC_ACPD_QUIET_MS']
        assert ' acpd=190:3:netio:9:7 ' in term
        stock.release();wait(started('smbd'),timeout=30)
    finally:
        stock.close()


def test_an_idle_owner_waits_while_no_acpd_runs(manager):
    # No ACPd is not quiet: the TERM waits, and the line says none.
    root,start,events,wait,_,_=manager
    (root/'no-acpd').touch()
    stock=StockDiskd(root)
    try:
        start()
        until(root,lambda:len(watch_lines(root,'busy'))>=2,timeout=30)
        assert re.findall(r'busy for \d+ s: .* acpd=none .* acpd_quiet=-1 ',runtime_log(root))
        assert 'manager: diskd: TERM ' not in runtime_log(root)
        processes(root,'apple-acpd','190 1 190 S ACPd /sbin/ACPd\n')
        stock.termed(timeout=30)
        stock.release();wait(started('smbd'),timeout=30)
    finally:
        stock.close()


def test_failed_diskd_restart_is_backed_off_without_holding_back_discovery(manager):
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch();(root/'diskd-fail').touch()
    (root/'mounts').write_text('')
    # Discovery does not wait for diskd.
    start();wait(started('discovery'))
    # Handoff retries wait 1x, 3x, then 12x TC_STORAGE_RETRY_MS from exit,
    # which follows the start. A loaded host only lengthens the gaps, so they
    # are measured rather than slept through.
    def diskd_starts(rows):return [e['at'] for e in rows if e['role']=='diskd' and e['kind']=='start']
    at=diskd_starts(wait(lambda rows:len(diskd_starts(rows))>=3,timeout=30))
    step=TIMINGS['TC_STORAGE_RETRY_MS']/1000
    assert at[1]-at[0]>=step and at[2]-at[1]>=3*step


def test_diskd_readiness_is_required_before_claims_and_staging(manager):
    root,start,events,wait,_,_=manager
    (root/'diskd-probe-hold').touch();(root/'record-acp').touch()
    start()
    wait(lambda rows:any(e['role']=='diskd-probe' for e in rows))
    assert not smbd_starts(events())
    assert not any(e['role']=='acp' and str(e.get('key','')).startswith('path:s:') for e in events())
    (root/'diskd-probe-hold').unlink()
    wait(started('smbd'))


@pytest.mark.parametrize('flag,text,line',[
    ('missing-rpc','','### RPC function "diskd.getVolumeCounts" failed: -6727'),
    ('probe-fail','acp: cannot reach ACPd','acp: cannot reach ACPd'),
],ids=['not-registered','other-error'])
def test_two_unanswered_probes_report_no_answer_until_one_is_answered(manager,flag,text,line):
    root,start,events,wait,_,_=manager
    (root/'record-acp').touch()
    (root/flag).write_text(text)
    start()
    wait_log(root,'diskd: starting reason=no_answer')
    assert sum(e.get('key')=='diskd.getVolumeCounts' for e in events()) >= 2
    # The title says only that it went unanswered; the log says how.
    assert f'diskd readiness: no answer: {line}' in runtime_log(root)
    assert not smbd_starts(events())
    (root/flag).unlink()
    wait(started('smbd'))
    assert handoff(root).startswith('ready:') and handoff(root).endswith(':none')


@pytest.mark.parametrize('reply',[
    '', '<dict/>', '<key>status</key><integer>8</integer>', '<key>status</key><integer>-6728</integer>',
])
def test_a_reply_with_a_handler_error_still_counts_as_an_answer(manager,reply):
    # acp exited 0: diskd dispatched the call, which is all readiness asks.
    root,start,events,wait,_,_=manager
    (root/'diskd-reply').write_text(reply)
    start()
    wait(started('smbd'))
    assert 'diskd readiness: no answer' not in runtime_log(root)


def test_diskd_absent_with_residual_mount_never_launches_over_it(manager):
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    start()
    wait_log(root,'diskd: inspect reason=residual_mounts')
    assert ':residual_mounts' in manager_titles(root)[-1]
    assert not any(e['kind']=='start' and e['role'] in ('smbd','diskd') for e in events())
    (root/'mounts').write_text('')
    wait(started('smbd'),timeout=30)


def test_adopt_existing_owner_with_missing_alias(manager):
    root,start,events,wait,_,_=manager
    image = root/'diskd'
    aside = root/'diskd-aside'
    image.rename(aside)
    try:
        start()
        wait(started('smbd'))
        assert not any(e['kind']=='start' and e['role']=='diskd' for e in events())
    finally:
        aside.rename(image)


def test_diskd_conflicting_owners_block_then_recover_without_signalling(manager):
    root,start,events,wait,_,_=manager
    processes(root,'duplicate-diskd','3 1 3 S diskd /sbin/diskd -i lo0 -d local.\n')
    start()
    wait_log(root,'diskd: inspect reason=conflict')
    assert not smbd_starts(events())
    assert not any(e['kind']=='start' and e['role']=='diskd' for e in events())
    (root/'procs/duplicate-diskd').unlink()
    wait(started('smbd'),timeout=30)
    assert 'sending SIGKILL' not in runtime_log(root)


def test_diskd_owner_change_discards_inflight_stage_and_same_pid_is_not_identity(manager):
    root,start,events,wait,inventory,volumes=manager
    hosts=root/'hosts';os.mkfifo(hosts)
    process=start()
    held=[wait_for_fifo_reader(hosts)]
    try:
        # The same numeric PID now identifies another process. Give it a
        # different share name while the old staging job cannot finish.
        volumes[0]['partitions'][0]['name']='NewOwner'
        inventory(volumes)
        write_rows(root,'apple-diskd',['2 1 2 3 0x80 0 0 select diskd born=99 /sbin/diskd -i lo0 -d local.'])
        process.send_signal(signal.SIGHUP)
        wait_log(root,'manager: smbd staging superseded; staging again',timeout=30)
        assert not smbd_starts(events())
        held.append(wait_for_fifo_reader(hosts))
    finally:
        for fd in held:os.close(fd)
    wait(started('smbd'),timeout=30)
    assert len(smbd_starts(events()))==1
    assert '[NewOwner]' in (root/'ram/etc/smb.conf').read_text()
    assert '[Data]' not in (root/'ram/etc/smb.conf').read_text()


def test_manager_restart_adopts_surviving_loopback_diskd(manager):
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    (root/'mounts').write_text('')
    first=start();wait(started('smbd'))
    first.terminate();assert first.wait(timeout=15)==0
    diskd=next(e['pid'] for e in events() if e['kind']=='start' and e['role']=='diskd')
    os.kill(diskd,0)
    start()
    wait(lambda rows:len(smbd_starts(rows))==2,timeout=30)
    assert len([e for e in events() if e['kind']=='start' and e['role']=='diskd'])==1
    os.kill(diskd,0)


@pytest.mark.parametrize('helper',['umount','fsck','fsck_hfs','mount','newfs_hfs','gpt'])
def test_diskd_maintenance_child_blocks_takeover_even_after_parent_is_gone(manager,helper):
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    (root/'mounts').write_text('')
    # An orphaned unmount command still has kernel work outstanding. Its
    # disappearance is the release event, not a real-time sleep budget.
    processes(root,'maintenance',f'7 1 7 D {helper} /sbin/{helper} /Volumes/dk2\n')
    start()
    wait_log(root,'diskd: inspect reason=maintenance')
    assert not any(e['kind']=='start' and e['role'] in ('smbd','diskd') for e in events())
    (root/'procs/maintenance').unlink()
    wait(started('smbd'),timeout=30)


def test_discovery_receives_exact_applied_names_devices_and_uuids_as_argv(manager):
    import configparser
    root,start,_,wait,inventory,volumes=manager
    name="James's café $(touch PWNED); Backup"
    for disk in volumes:disk['partitions'][0]['name']=name
    inventory(volumes);start()
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows))
    launched=next(e for e in values if e['role']=='discovery' and '--adisk-share' in e['args'])
    args=launched['args'];rows=[]
    for i,arg in enumerate(args):
        if arg=='--adisk-share':rows.append(args[i+1:i+5])
    conf=configparser.ConfigParser(interpolation=None,delimiters=('=',))
    conf.read(root/'ram/etc/smb.conf')
    assert [row[0] for row in rows]==conf.sections()[1:]
    assert [row[1] for row in rows]==['dk2','dk3']
    assert [row[2] for row in rows]==[str(uuid.UUID(bytes=disk['partitions'][0]['uuid'])) for disk in volumes]
    assert all(row[3]=='0x82' for row in rows)
    assert not (root/'PWNED').exists()


@pytest.mark.parametrize('apple_roles', [('wcifsfs',), ('wcifsfs', 'wcifsnd')])
def test_native_cifs_reappearance_keeps_discovery_and_samba(manager, apple_roles):
    root,start,events,wait,_,_=manager
    process=start()
    # Each child logs its start independently; establish both before testing reappearance.
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows)
                and any(e['role']=='smbd' and e['kind']=='start' for e in rows))
    before=len([e for e in values if e['role']=='discovery' and e['kind']=='start'])
    stopped=len([e for e in values if e['role']=='discovery' and e['kind']=='stop'])
    apple=[subprocess.Popen([sys.executable,'-c','import time; print("ready",flush=True); time.sleep(30)'],
                            stdout=subprocess.PIPE,text=True,start_new_session=True) for _ in apple_roles]
    try:
        for child in apple:assert child.stdout.readline().strip()=='ready'
        external(root,''.join(
            f'{child.pid} 1 {child.pid} S {role} /sbin/{role}\n' for child,role in zip(apple,apple_roles)))
        process.send_signal(signal.SIGHUP)
        wait(lambda rows:all(child.poll() is not None for child in apple))
        assert len([e for e in events() if e['role']=='discovery' and e['kind']=='start'])==before
        assert len([e for e in events() if e['role']=='discovery' and e['kind']=='stop'])==stopped
        assert len([e for e in events() if e['role']=='smbd' and e['kind']=='start'])==1
    finally:
        for child in apple:
            if child.poll() is None:child.kill()
            child.wait()


@pytest.mark.parametrize('owned', [False, True])
def test_native_nbns_audit_distinguishes_foreign_and_owned_children(manager, owned):
    root,start,events,wait,_,_=manager
    process=start()
    # Discovery's start does not order Samba's child log; establish the audit baseline.
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows)
                and started('smbd')(rows))
    controller=[e for e in values if e['role']=='discovery' and e['kind']=='start'][-1]
    before=len([e for e in values if e['role']=='discovery' and e['kind']=='start'])
    stopped=len([e for e in values if e['role']=='discovery' and e['kind']=='stop'])
    native=subprocess.Popen([sys.executable,'-c','import time; print("ready",flush=True); time.sleep(60)'],
                            stdout=subprocess.PIPE,text=True,start_new_session=True)
    assert native.stdout.readline().strip()=='ready'
    try:
        # NetBSD 6 boot observation: ACPd spawned wcifsnd after discovery,
        # without a remaining live wcifsfs. A live controller alone must not
        # protect that foreign daemon, but its own child must remain untouched.
        parent=controller['pid'] if owned else 1
        external(root,
            f"{controller['pid']} {process.pid} {controller['group']} S service service: role=discovery nbns=ready\n"
            f"{native.pid} {parent} {native.pid} S wcifsnd /sbin/wcifsnd\n")
        (root/'record-audit').touch()
        if owned:
            # A second audit can only start once the first result was applied.
            for count in (1, 2):
                process.send_signal(signal.SIGHUP)
                wait(lambda rows:sum(e['role']=='audit' for e in rows)>=count)
            assert native.poll() is None
            assert len([e for e in events() if e['role']=='discovery' and e['kind']=='start'])==before
        else:
            process.send_signal(signal.SIGHUP)
            wait(lambda rows:native.poll() is not None)
        assert len([e for e in events() if e['role']=='discovery' and e['kind']=='start'])==before
        assert len([e for e in events() if e['role']=='discovery' and e['kind']=='stop'])==stopped
        assert len([e for e in events() if e['role']=='smbd' and e['kind']=='start'])==1
    finally:
        if native.poll() is None:native.kill()
        native.wait()


def test_term_resistant_foreign_wcifsnd_does_not_reset_discovery(manager):
    root,start,events,wait,_,_=manager
    process=start()
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows)
                and started('smbd')(rows))
    starts=len([e for e in values if e['role']=='discovery' and e['kind']=='start'])
    stops=len([e for e in values if e['role']=='discovery' and e['kind']=='stop'])
    native=subprocess.Popen([sys.executable,'-c',
                             'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print("ready",flush=True); time.sleep(60)'],
                            stdout=subprocess.PIPE,text=True,start_new_session=True)
    assert native.stdout.readline().strip()=='ready'
    try:
        external(root,f'{native.pid} 1 {native.pid} S wcifsnd /sbin/wcifsnd\n')
        (root/'record-audit').touch()
        process.send_signal(signal.SIGHUP)
        wait(lambda rows:sum(e['role']=='audit' for e in rows)>=2)
        assert native.poll() is None
        assert len([e for e in events() if e['role']=='discovery' and e['kind']=='start'])==starts
        # SIGKILL follows TC_STALE_KILL_MS after first sighting, via ~1 s
        # audits that can each run for seconds on a loaded host.
        wait(lambda rows:native.poll() is not None,timeout=25)
        assert len([e for e in events() if e['role']=='discovery' and e['kind']=='start'])==starts
        assert len([e for e in events() if e['role']=='discovery' and e['kind']=='stop'])==stops
        assert len([e for e in events() if e['role']=='smbd' and e['kind']=='start'])==1
    finally:
        if native.poll() is None:native.kill()
        native.wait()


@pytest.mark.parametrize('role', ['wcifsnd', 'wcifsfs'])
def test_apple_netbios_daemon_is_stopped_without_waiting_for_the_next_audit(manager, role):
    root,start,events,wait,_,_=manager
    start()
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows)
                and started('smbd')(rows))
    discovery=[e for e in values if e['role']=='discovery' and e['kind']=='start']
    apple=sleeper()
    try:
        # ACPd's wcifsfs, or a wcifsnd discovery did not start, appears
        # between audits (AUDIT_MS, 30 s here too). The per-second table read
        # starts the audit itself: no SIGHUP.
        appeared=time.monotonic()
        external(root,f'{apple.pid} 1 {apple.pid} S {role} /sbin/{role}\n')
        apple.wait(timeout=10)
        assert apple.returncode==-signal.SIGTERM
        assert time.monotonic()-appeared<10
        assert [e for e in events() if e['role']=='discovery' and e['kind']=='start']==discovery
        assert len([e for e in events() if e['role']=='smbd' and e['kind']=='start'])==1
    finally:
        if apple.poll() is None:apple.kill()
        apple.wait()


def test_an_audit_signals_no_process_that_took_a_pid_after_it_read_its_table(manager):
    root,start,events,wait,_,_=manager
    (root/'record-audit').touch()
    start();wait(started('smbd'))
    other=sleeper()
    try:
        quiet_audits(events)
        (root/'audit-hold').touch()
        count=sum(e['role']=='audit' for e in events())
        # A foreign wcifsnd appears: the next pass starts an audit, which
        # reads it into its table and is held there.
        external(root,f'{other.pid} 1 {other.pid} S wcifsnd /sbin/wcifsnd\n',born=1)
        wait(lambda rows:sum(e['role']=='audit' for e in rows)>count)
        # The audit's table is the manager's at the fork, and wcifsnd needs no
        # command line read: the change below cannot reach it.
        # The wcifsnd exits and its PID goes to another program, which the
        # manager's own table read (every TC_BUFSTALL_SAMPLE_MS, 250 ms here)
        # shows before the held audit ends.
        external(root,f'{other.pid} 1 {other.pid} S sleep /bin/sleep 60\n',born=2)
        time.sleep(12*TIMINGS['TC_BUFSTALL_SAMPLE_MS']/1000)
        audits=sum(e['role']=='audit' for e in events())
        (root/'audit-hold').unlink()
        wait(lambda rows:sum(e['role']=='audit' for e in rows)>audits,40)
        assert other.poll() is None, other.returncode
    finally:
        if other.poll() is None:other.kill()
        other.wait()


def quiet_audits(events,quiet=5,timeout=40):
    """The audit count once no audit has started for `quiet` seconds: the
    one-second cadence plus an audit job slowed by a loaded host, still well
    short of AUDIT_MS."""
    count,changed=sum(e['role']=='audit' for e in events()),time.monotonic()
    deadline=changed+timeout
    while time.monotonic()-changed<quiet:
        assert time.monotonic()<deadline,f'audits never settled: {count}'
        time.sleep(.1)
        now=sum(e['role']=='audit' for e in events())
        if now!=count:count,changed=now,time.monotonic()
    return count


def test_discoverys_own_and_exited_wcifsnd_start_no_audit(manager):
    root,start,events,wait,_,_=manager
    process=start()
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows)
                and started('smbd')(rows))
    controller=[e for e in values if e['role']=='discovery' and e['kind']=='start'][-1]
    owned,exited=sleeper(),sleeper()
    try:
        # Discovery's own child, and an exited one the kernel still lists as
        # a zombie, are not foreign daemons: they leave the audit on its 30 s
        # cadence.
        external(root,
            f"{owned.pid} {controller['pid']} {owned.pid} S wcifsnd /sbin/wcifsnd\n"
            f"{exited.pid} 1 {exited.pid} Z wcifsnd /sbin/wcifsnd\n")
        (root/'record-audit').touch()
        process.send_signal(signal.SIGHUP)
        wait(lambda rows:sum(e['role']=='audit' for e in rows)>=1)
        # Until an audit sees Samba ready the manager audits every second, for
        # as long as that takes on a loaded host; then the next is 30 s away.
        audits=quiet_audits(events)
        time.sleep(4)
        assert sum(e['role']=='audit' for e in events())==audits
        assert owned.poll() is None and exited.poll() is None
    finally:
        for child in (owned,exited):
            if child.poll() is None:child.kill()
            child.wait()


class Dhcp6Script:
    """Apple's rtsol-script waiting on its dhclient, with a third process in the same group, as
    everything ACPd starts shares ACPd's. `after` appears if the script gets past its dhclient."""
    def __init__(self,path):
        self.after=path
        self.sh=subprocess.Popen(['/bin/sh','-c',
            'sleep 60 & client=$!; sleep 61 & echo $client $!; wait $client; : >"$0"',str(path)],
            stdout=subprocess.PIPE,text=True,start_new_session=True)
        self.dhclient,self.other=map(int,self.sh.stdout.readline().split())

    def rows(self,parent):
        # As the kernel lists them, newest first: dhclient before its sh.
        return [f'live {self.dhclient} {self.sh.pid} 190 3 0x80 0 0 select dhclient dhclient -S bridge0',
                f'live {self.sh.pid} {parent} 190 3 0x80 0 0 wait sh /bin/sh /sbin/rtsol-script']

    def close(self):
        try:os.killpg(self.sh.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        self.sh.wait();self.sh.stdout.close()


@pytest.fixture
def dhcp6_script(tmp_path):
    made=[]
    def make():
        made.append(Dhcp6Script(tmp_path/f'after-{len(made)}'))
        return made[-1]
    yield make
    for script in made:script.close()


def leftovers_stopped(root):return [int(l.split()[-1]) for l in traces(root) if l.startswith('leftover pid ')]


def test_leftover_dhcpv6_clients_are_stopped_each_script_before_its_client(manager,dhcp6_script):
    # Which processes are leftovers is test_procfacts.c's.
    root,start,events,wait,_,_=manager
    start();wait(started('smbd'))
    left,active=dhcp6_script(),dhcp6_script()
    write_rows(root,'dhcp6',['600 190 190 3 0x80 3600 0 wait rtsold /sbin/rtsold -f bridge0',
                             *left.rows(1),*active.rows(600)])
    assert left.sh.wait(timeout=15)==-signal.SIGKILL
    wait(lambda rows:not alive(left.dhclient))
    until(root,lambda:len(leftovers_stopped(root))>=2)
    assert leftovers_stopped(root)[:2]==[left.sh.pid,left.dhclient]
    wait_log(root,'left behind (processes 2, cleanup 1, next logged at 2)')
    # The script ran nothing after its dhclient, and its process group, which
    # is ACPd's on the device, was not signalled.
    assert not left.after.exists() and alive(left.other)
    time.sleep(4*TIMINGS['TC_BUFSTALL_SAMPLE_MS']/1000)
    assert active.sh.poll() is None and alive(active.dhclient) and not active.after.exists()
    assert len(smbd_starts(events()))==1


def test_leftover_dhcpv6_clients_are_logged_as_the_cleanups_double(manager):
    root,start,_,wait,_,_=manager
    start();wait(started('smbd'))
    # A process the kernel keeps after SIGKILL is found again by every pass:
    # here one that exited and is ours to reap, so its PID stays taken, though
    # its row says it sleeps.
    held=sleeper();held.kill()
    try:
        until(root,lambda:not alive(held.pid))
        write_rows(root,'dhcp6',[f'{held.pid} 1 {held.pid} 3 0x80 0 0 select dhclient born={born} dhclient' for born in (1,2)])
        log=wait_log(root,'left behind (processes 1, cleanup 8, next logged at 16)')
        assert re.findall(r"left behind \(processes 1, cleanup (\d+), next logged at (\d+)\)",log)[:4]==[
            ('1','2'),('2','4'),('4','8'),('8','16')]
    finally:
        held.wait();held.stdout.close()


def dhclient_row(pid,slept,wmesg='select',args='-6 -r'):
    return f'live {pid} 190 190 3 0x80 {slept} 0 {wmesg} dhclient /sbin/dhclient {args}'


@pytest.fixture
def dhclients():
    """Stand-ins for dhclients, listed by dhclient_row."""
    made=[]
    def make(**kwargs):
        made.append(sleeper(**kwargs))
        return made[-1]
    yield make
    for p in made:
        if p.poll() is None:p.kill()
        p.wait()
        p.stdout.close()


def release_counts(log):return re.findall(r"stopping Apple's dhclient -6 -r pid \d+, which would never exit \(count (\d+), next logged at (\d+)\)",log)


def test_only_the_stuck_dhcpv6_release_is_stopped(manager,dhclients):
    # Which dhclient is stuck is test_inspect.c's.
    root,start,events,wait,_,_=manager
    stuck,sending,scripting,ipv4=(dhclients() for _ in range(4))
    write_rows(root,'release',[dhclient_row(stuck.pid,60),dhclient_row(sending.pid,30),
                               dhclient_row(scripting.pid,90,'wait'),dhclient_row(ipv4.pid,3600,args='-q -d')])
    start()
    assert stuck.wait(timeout=30)==-signal.SIGTERM
    wait(started('smbd'))
    log=wait_log(root,f"stopping Apple's dhclient -6 -r pid {stuck.pid}, ")
    assert release_counts(log)==[('1','2')]
    assert all(p.poll() is None for p in (sending,scripting,ipv4))
    assert len(smbd_starts(events()))==1


def test_stuck_dhcpv6_releases_are_logged_as_their_count_doubles(manager,dhclients):
    # Each counts once, however many signals it takes: one outlives SIGTERM,
    # which every audit sends again until the SIGKILL.
    root,start,_,_,_,_=manager
    stubborn,*others=dhclients(ignore_term=True),dhclients(),dhclients()
    write_rows(root,'release',[dhclient_row(p.pid,127) for p in (stubborn,*others)])
    start()
    assert [p.wait(timeout=30) for p in others]==[-signal.SIGTERM]*2
    assert stubborn.wait(timeout=60)==-signal.SIGKILL
    log=wait_log(root,f'manager: dhclient -6 -r pid {stubborn.pid} ')
    assert 'foreign dhclient' not in log
    assert release_counts(log)==[('1','2'),('2','4')]


def test_a_stopping_manager_leaves_a_stuck_release_alone(manager,dhclients):
    root,start,_,wait,_,_=manager
    (root/'smbd-ignore-term').touch()
    process=start();wait(lambda events:started('smbd')(events) and started('discovery')(events))
    # smbd ignores SIGTERM, so the drain lasts the grace period.
    process.terminate()
    wait(lambda events:any(e['kind']=='stop' and e['role']=='discovery' for e in events))
    # The wcifsfs would have a running manager audit at once.
    release,wcifsfs=dhclients(),dhclients()
    write_rows(root,'release',[dhclient_row(release.pid,127),
                               f'live {wcifsfs.pid} 190 190 3 0x80 0 0 select wcifsfs /sbin/wcifsfs'])
    process.wait(timeout=30)
    assert release.poll() is None and wcifsfs.poll() is None


def test_a_stopping_manager_leaves_dhcpv6_clients_alone(manager,dhcp6_script):
    root,start,_,wait,_,_=manager
    (root/'smbd-ignore-term').touch()
    process=start();wait(lambda events:started('smbd')(events) and started('discovery')(events))
    # smbd ignores SIGTERM, so the drain, which still reads the process table,
    # lasts the grace period.
    process.terminate()
    wait(lambda events:any(e['kind']=='stop' and e['role']=='discovery' for e in events))
    script=dhcp6_script()
    write_rows(root,'dhcp6',script.rows(1))
    process.wait(timeout=30)
    assert script.sh.poll() is None and alive(script.dhclient)


def test_healthy_rechecks_do_not_restat_or_restage_disk_software(manager):
    root,start,events,wait,_,_=manager
    process=start();wait(started('smbd'))
    # Deploy owns software replacement. Reconciliation of unchanged MaSt and
    # Healthy reconciliation must not read the sleeping HDD to fingerprint executables.
    (root/'dk2/.samba4/smbd').unlink()
    write_config(root,'TELEMETRY=1\n');process.send_signal(signal.SIGHUP)
    wait(started('telemetry'))
    assert len([e for e in events() if e['role']=='smbd' and e['kind']=='start'])==1
    assert not any(e['role']=='smbd' and e['kind']=='stop' for e in events())


def test_controller_death_cleans_orphaned_native_nbns_before_replacement(manager):
    root,start,events,wait,_,_=manager
    process=start()
    values=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows)
                and started('smbd')(rows))
    controller=next(e for e in reversed(values) if e['role']=='discovery' and e['kind']=='start')
    before=len([e for e in values if e['role']=='discovery' and e['kind']=='start'])
    orphan=subprocess.Popen([sys.executable,'-c','import time; print("ready",flush=True); time.sleep(30)'],
                            stdout=subprocess.PIPE,text=True,start_new_session=True)
    assert orphan.stdout.readline().strip()=='ready'
    try:
        os.kill(controller['pid'],signal.SIGKILL)
        external(root,f'{orphan.pid} 1 {orphan.pid} S wcifsnd /sbin/wcifsnd\n')
        process.send_signal(signal.SIGHUP)
        wait(lambda rows:orphan.poll() is not None and len([e for e in rows if e['role']=='discovery' and e['kind']=='start'])>before)
        assert len([e for e in events() if e['role']=='smbd' and e['kind']=='start'])==1
    finally:
        if orphan.poll() is None:orphan.kill()
        orphan.wait()


@pytest.mark.parametrize('change',['recheck','hotplug'])
def test_boot_and_rechecks_never_migrate_or_consume_legacy_metadata(manager,change):
    root,start,_,wait,inventory,volumes=manager
    if change=='hotplug':
        inventory(volumes[:1])
        (root/'mounts').write_text(f'{root}/dk2 dk2 1\n')
    private=root/'dk2/.samba4/private'
    files={'xattr.tdb':b'pending metadata','xattr.tdb.orphaned.1':b'quarantine',
           'xattr-migration-completed.txt':b'old untrusted checkpoint'}
    for name,data in files.items():(private/name).write_bytes(data)
    helper=root/'dk2/.samba4/xattr-hfs-migrate'
    helper.write_text(f'#!{sys.executable}\nfrom pathlib import Path\nPath({str(root/"MIGRATED")!r}).touch()\n')
    helper.chmod(0o755)
    process=start();wait(started('smbd'))
    write_config(root,'TELEMETRY=1\n');process.send_signal(signal.SIGHUP)
    wait(started('telemetry'))
    if change=='hotplug':
        (root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
        inventory(volumes);process.send_signal(signal.SIGHUP)
        wait(lambda rows:any(e['role']=='smbd' and e['kind']=='reload' for e in rows))
    assert not (root/'MIGRATED').exists()
    assert {name:(private/name).read_bytes() for name in files}==files


def test_ata_tuning_runs_at_start_and_preference_change_not_healthy_rechecks(manager):
    root,start,events,wait,inventory,volumes=manager
    volumes[0]['deviceName']='wd0';inventory(volumes)
    process=start();wait(started('smbd'))
    assert [e['args'] for e in events() if e['role']=='ata']==[['wd0','setidle','300']]
    write_config(root,'TELEMETRY=1\n');process.send_signal(signal.SIGHUP)
    wait(started('telemetry'))
    assert len([e for e in events() if e['role']=='ata'])==1
    write_config(root,'TELEMETRY=1\nATA_IDLE_SECONDS=1800\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:len([e for e in rows if e['role']=='ata'])==2)
    assert [e['args'] for e in events() if e['role']=='ata'][-2:]==[
        ['wd0','setidle','300'],['wd0','setidle','1800']]


@pytest.mark.parametrize('disk,idle,timer', [
    ('wd0','100','100'),('wd1','0','0'),('sd0','100','100'),('sd0','0','0'),
    # atactl refuses 1-4 s and more than 5.5 hours.
    ('sd0','1','5'),('sd0','4','5'),('sd0','5','5'),
    ('sd0','19800','19800'),('sd0','19801','19800'),('sd0','86400','19800')])
def test_mounted_ata_disk_gets_a_timer_atactl_accepts(manager,disk,idle,timer):
    root,start,events,wait,inventory,volumes=manager
    volumes[0]['deviceName']=disk;inventory(volumes)
    write_config(root,f'ATA_IDLE_SECONDS={idle}\n')
    start();wait(started('smbd'))
    commands=[e for e in events() if e['role']=='ata']
    assert [(e['args'],e['result']) for e in commands]==[([disk,'setidle',timer],0)]


def test_failed_ata_timer_is_logged_and_does_not_stop_samba(manager):
    root,start,events,wait,inventory,volumes=manager
    (root/'atactl-fails').touch()
    start();wait(started('smbd'))
    until(root,lambda:f'command {root}/atactl failed or timed out (exit=1' in runtime_log(root))


def test_ata_timers_skip_usb_disks(manager):
    """A USB disk is sdN like the internal disk of some models (issue #468):
    only the internal one is tuned, even when both are mounted."""
    root,start,events,wait,inventory,volumes=manager
    assert (volumes[0]['deviceName'],volumes[1]['deviceName'])==('sd0','sd1')
    write_config(root,'ATA_IDLE_SECONDS=600\n')
    start();wait(started('smbd'))
    assert [e['args'] for e in events() if e['role']=='ata']==[
        ['sd0','setidle','600']]


def test_ata_timers_skip_a_device_with_only_a_usb_disk(manager):
    root,start,events,wait,inventory,volumes=manager
    inventory(volumes[1:])
    usb_payload(root)
    start();wait(started('smbd'))
    assert not [e for e in events() if e['role']=='ata']


def test_manager_death_cancels_inventory_job_and_its_acp(manager):
    root,start,events,wait,_,_=manager
    (root/'record-acp').touch();(root/'slow-mast').touch()
    process=start()
    rows=wait(lambda rows:any(e['role']=='acp' and e.get('key')=='MaSt' for e in rows))
    acp=next(e for e in rows if e['role']=='acp' and e.get('key')=='MaSt')
    assert acp['group']==acp['ppid'] and acp['group']!=process.pid
    process.kill();process.wait(timeout=5)
    deadline=time.monotonic()+8
    while time.monotonic()<deadline:
        try:os.kill(acp['pid'],0)
        except ProcessLookupError:break
        time.sleep(.05)
    else:pytest.fail('ACP escaped the dead manager inventory job')
    deadline=time.monotonic()+8
    while time.monotonic()<deadline:
        # Darwin can return EPERM for an orphaned, zombie-only group after its
        # session leader dies. Assert live members, not that kernel artifact.
        rows=subprocess.check_output(['ps','-axo','pgid=,stat='],text=True).splitlines()
        if not any(len(parts:=row.split())==2 and parts[0]==str(acp['group']) and not parts[1].startswith('Z') for row in rows):break
        time.sleep(.05)
    else:pytest.fail('inventory group still has live members after parent EOF')


def wait_storage_failure(root, stage):
    log=root/'ram/var/runtime.log'
    deadline=time.monotonic()+20
    while time.monotonic()<deadline:
        if log.exists() and ('stage='+stage) in log.read_text():
            time.sleep(.15) # Let the captured partial result reach the manager.
            return
        time.sleep(.02)
    pytest.fail('storage failure not observed: '+(log.read_text() if log.exists() else 'no log'))


# rsync's files are not part of the payload's inspection: see
# test_rsync_files_missing_from_the_payload_never_keep_samba_off.
@pytest.mark.parametrize('failure',['claim','guard','share','executable','private'])
def test_preparation_recovers_on_unchanged_inventory(manager,failure):
    root,start,events,wait,_,_=manager
    home=root/'dk2/.samba4'
    stage='payload inspection'
    if failure=='claim':
        block=root/'fail-claim';block.write_text('dk2');repair=block.unlink;stage='activate'
    elif failure=='guard':
        disk=root/'dk2';saved=root/'saved-disk';disk.rename(saved);disk.symlink_to(saved,target_is_directory=True)
        def repair():disk.unlink();saved.rename(disk)
        stage='root guard'
    elif failure=='share':
        block=root/'dk2/ShareRoot';block.write_text('collision');repair=block.unlink;stage='share preparation'
    elif failure=='executable':
        block=home/'smbd';block.chmod(0o600);repair=lambda:block.chmod(0o755)
    else:
        block=home/'private';block.rename(home/'private.saved');repair=lambda:(home/'private.saved').rename(block)
    process=start()
    wait_storage_failure(root,stage)
    assert not started('smbd')(events())
    repair()
    # No HUP/topology/mount/user-count change: the explicit retry must recover.
    # Automatic storage retries back off TC_STORAGE_RETRY_MS, then three times
    # that (storage/settle.c).
    wait(started('smbd'),25)
    wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows))
    assert '[Data]' in (root/'ram/etc/smb.conf').read_text()
    assert process.poll() is None


def test_partial_retry_preserves_healthy_payload_and_does_not_inspect_it(manager):
    root,start,events,wait,_,_=manager
    # The data-only USB disk cannot be claimed; the internal payload serves.
    block=root/'fail-claim';block.write_text('/dk3')
    process=start();wait(started('smbd'))
    wait_storage_failure(root,'activate')
    # If retry touches the healthy payload, this would stop Samba or recopy it.
    (root/'dk2/.samba4/smbd').unlink()
    block.unlink()
    wait(lambda rows:any(e['role']=='smbd' and e['kind']=='reload' for e in rows),25)
    assert '[USB]' in (root/'ram/etc/smb.conf').read_text()
    assert len([e for e in events() if e['role']=='smbd' and e['kind']=='start'])==1
    assert not any(e['role']=='smbd' and e['kind']=='stop' for e in events())
    # A healthy data-only disk stays classified absent across ordinary HUP.
    process.send_signal(signal.SIGHUP);time.sleep(.5)
    assert not any(e['role']=='smbd' and e['kind']=='stop' for e in events())


def test_an_incomplete_payload_serves_once_it_is_whole_whatever_the_other_disk_holds(manager):
    root,start,events,wait,_,_=manager
    shutil.copytree(root/'dk2/.samba4',root/'dk3/.samba4')
    home=root/'dk2/.samba4';(home/'private').rename(home/'private.saved')
    start();wait_storage_failure(root,'payload inspection')
    assert not smbd_starts(events())
    (home/'private.saved').rename(home/'private')
    wait(serving,40)
    assert str(home) in (root/'ram/etc/smb.conf').read_text()
    assert len(smbd_starts(events()))==1


@pytest.mark.parametrize('broken',['smbd','private'])
def test_another_disks_broken_copy_is_never_asked_for_and_counts_as_none(manager,broken):
    # Left on the internal disk by an install that moved to the USB disk. A
    # retry would wake that disk again and again, and hold back the verdict
    # doctor reports once the USB disk is gone.
    root,start,events,wait,inventory,volumes=manager
    install_on_usb(root)
    left=root/'dk2/.samba4'
    if broken=='smbd':(left/'smbd').chmod(0o644)
    else:shutil.rmtree(left/'private')
    process=start();wait(serving,40)
    time.sleep(4*TIMINGS['TC_STORAGE_RETRY_MS']/1000)
    assert 'stage=payload inspection' not in runtime_log(root)
    inventory(volumes[:1]);(root/'mounts').write_text(f'{root}/dk2 dk2 1\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda _:manager_titles(root)[-1].endswith(' payload=missing'),20)
    assert len(smbd_starts(events()))==1


@pytest.mark.parametrize('debug_key',[None,'SMBD_DEBUG_LOGGING','MDNS_DEBUG_LOGGING'])
def test_launch_trims_actual_payload_logs_and_preserves_debug(manager,debug_key):
    root,start,events,wait,_,_=manager
    debug = debug_key is not None
    write_config(root,'TELEMETRY=0\n'+(debug_key+'=1\n' if debug else ''))
    logs=root/'dk2/.samba4/logs';logs.mkdir()
    paths=[logs/'discovery.log',logs/'smbd-console.log']
    content=b'old data\n'*6000+b'tail data\n'*2000
    for path in paths:path.write_bytes(content)
    inodes=[p.stat().st_ino for p in paths]
    process=start()
    rows=wait(lambda rows:any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows))
    expected=content if debug else content[-16384:]
    assert [p.read_bytes() for p in paths]==[expected,expected]
    assert [p.stat().st_ino for p in paths]==inodes
    # Periodic/HUP audits may touch RAM logs, never these healthy HDD paths.
    for path in paths:path.write_bytes(content)
    (root/'ram/var/discovery.log').write_bytes(content)
    process.send_signal(signal.SIGHUP)
    # The trim runs at the start of an audit. HUP cannot start one while an
    # earlier audit (budget 20 s) is still reading the process table.
    deadline=time.monotonic()+25
    while (root/'ram/var/discovery.log').stat().st_size>32768 and time.monotonic()<deadline:time.sleep(.05)
    assert (root/'ram/var/discovery.log').stat().st_size==16384
    assert [p.read_bytes() for p in paths]==[content,content]
    old=next(e for e in reversed(rows) if e['role']=='discovery' and e['kind']=='start')
    os.kill(old['pid'],signal.SIGKILL)
    wait(lambda rows:any(e['role']=='discovery' and e['kind']=='start' and e['pid']!=old['pid'] and '--adisk-share' in e['args'] for e in rows))
    assert paths[0].read_bytes()==expected
    assert paths[1].read_bytes()==content


def test_payload_log_symlink_is_rejected_without_touching_target(manager):
    root,start,_,wait,_,_=manager
    logs=root/'dk2/.samba4/logs';logs.mkdir()
    protected=root/'protected-log';protected.write_bytes(b'preserve'*10000)
    (logs/'smbd-console.log').symlink_to(protected)
    process=start()
    # First launch follows the MaSt, settings, storage and stage jobs.
    deadline=time.monotonic()+20
    runtime=root/'ram/var/runtime.log'
    while time.monotonic()<deadline:
        if runtime.exists() and 'log destination unavailable' in runtime.read_text():break
        time.sleep(.05)
    else:pytest.fail('unsafe console log was not rejected')
    assert protected.read_bytes()==b'preserve'*10000
    (logs/'smbd-console.log').unlink()
    process.send_signal(signal.SIGHUP)
    wait(started('smbd'))


def test_pending_payload_does_not_reclaim_unchanged_users_zero_volume(manager):
    root,start,events,wait,inventory,volumes=manager
    volumes[0]['partitions'][0]['users']=0;inventory(volumes)
    (root/'record-acp').touch()
    home=root/'dk2/.samba4';(home/'private').rename(home/'private.saved')
    process=start();wait_storage_failure(root,'payload inspection')
    # The first automatic retry must inspect only the failed payload. Each
    # failed inspection logs its stage; the next retry is 3 × 500 ms after this one.
    log=root/'ram/var/runtime.log'
    deadline=time.monotonic()+15
    while log.read_text().count('stage=payload inspection')<2 and time.monotonic()<deadline:time.sleep(.05)
    # A retry's claim precedes its inspection's log line, and no retry may
    # reclaim this unchanged volume, so a third retry cannot change the count.
    assert log.read_text().count('stage=payload inspection')>=2
    claims=[e for e in events() if e['role']=='acp' and e.get('key')=='path:s:'+str(root/'dk2')]
    assert len(claims)==1
    (home/'private.saved').rename(home/'private')
    process.send_signal(signal.SIGHUP);wait(started('smbd'))


def test_unreadable_but_appendable_console_log_does_not_block_samba(manager):
    if os.geteuid()==0:pytest.skip('root bypasses the read-permission fault')
    root,start,_,wait,_,_=manager
    logs=root/'dk2/.samba4/logs';logs.mkdir()
    console=logs/'smbd-console.log';content=b'keep diagnostics\n'*4000
    console.write_bytes(content);console.chmod(0o200)
    try:
        start();wait(started('smbd'))
        assert 'unable to trim' in (root/'ram/var/runtime.log').read_text()
    finally:console.chmod(0o600)
    assert console.read_bytes()==content


@pytest.mark.parametrize('initial', [0, 1])
def test_internal_export_root_change_reloads_without_restarting(manager, initial):
    root, start, events, wait, _, _ = manager
    write_config(root,f'TELEMETRY=0\nINTERNAL_SHARE_USE_DISK_ROOT={initial}\n')
    process = start()
    rows = wait(started('smbd'))
    pid = next(e['pid'] for e in rows if e['role'] == 'smbd' and e['kind'] == 'start')
    before = (root/'ram/etc/smb.conf').read_text()
    usb = next(line for line in before.splitlines() if 'tc:volume dk3 =' in line)
    write_config(root,f'TELEMETRY=0\nINTERNAL_SHARE_USE_DISK_ROOT={1-initial}\n')
    process.send_signal(signal.SIGHUP)
    wait(lambda rows: any(e['role'] == 'smbd' and e['kind'] == 'reload' for e in rows))
    after = (root/'ram/etc/smb.conf').read_text()
    expected = str(root/'dk2') + ('/ShareRoot' if initial else '')
    assert f'path = {expected}\n' in after
    assert f'tc:volume dk2 = 11111111-1111-1111-1111-111111111111|{expected}\n' in after
    assert usb in after
    assert [e['pid'] for e in events() if e['role'] == 'smbd' and e['kind'] == 'start'] == [pid]
    assert not any(e['role'] == 'smbd' and e['kind'] == 'stop' for e in events())


# Buffer-cache stall recovery (kern/60584): the bufcache file stands in for
# vm.bufmem* (bufstall.c), and process-table rows for the processes' kernel
# wait messages, interruptible so stuck-process detection ignores them.
HIWATER=40243200
HOLD_S=TIMINGS['TC_BUFSTALL_HOLD_MS']//1000
APPLE_LOWATER=HIWATER>>3
RAISED_LOWATER=HIWATER-16


def kernel(root,*waits,bufmem=3000000,lowater=APPLE_LOWATER,readonly=False):
    lines=[f'bufmem {bufmem}',f'lowater {lowater}',f'hiwater {HIWATER}']
    # Replace atomically: the manager may read the file at any moment.
    (root/'bufcache.new').write_text('\n'.join(lines+(['readonly'] if readonly else []))+'\n')
    os.replace(root/'bufcache.new',root/'bufcache')
    write_rows(root,'bufstall-waits',[f'{pid} 1 {pid} 3 0x80 0 0 {wmesg} waiter waiter' for pid,wmesg in waits])


def lowater_writes(root):
    path=root/'bufcache.writes'
    return [int(value) for value in path.read_text().split()] if path.exists() else []


def wakes(root):
    path=root/'bufcache.wakes'
    return [int(value) for value in path.read_text().split()] if path.exists() else []


def stderr(root):
    return (root/'stderr').read_text()


def until(root,predicate,timeout=30):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if predicate():return
        time.sleep(.05)
    runtime=root/'ram/var/runtime.log'
    pytest.fail(f'deadline: writes {lowater_writes(root)} wakes {len(wakes(root))}\n{stderr(root)}\n'
                f'{runtime.read_text() if runtime.exists() else ""}')


def reports(events):
    """Each report handed to a telemetry daemon, in order: one per hand-off
    (the daemon's own retries are its own)."""
    return [e['reason'] for e in events() if e['role']=='telemetry' and e['kind']=='report']


def report_tokens(events):
    """Each hand-off's token."""
    return [e['token'] for e in events() if e['role']=='telemetry' and e['kind']=='report']


def report_matches(events,outcome):
    return lambda rows:len(reports(events))==1 and re.fullmatch(rf'bufstall:{outcome}:\d+',reports(events)[0])


def test_buffer_stall_raises_wakes_in_process_and_restores_after_the_stall(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'),(4243,'select'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    # Recovery writes and wakes first; the following log is a separate event.
    until(root,lambda:('buffer stall: 1 processes waiting for buffers' in stderr(root) and
                      f'raised vm.bufmem_lowater from {APPLE_LOWATER} to {RAISED_LOWATER} (bufmem 3000000, hiwater {HIWATER})'
                      in stderr(root)))
    # Woken on every sample while it stays stalled, all 128 passes each time.
    until(root,lambda:len(wakes(root))>=3)
    assert set(wakes(root))=={128}
    # No report while the stall lasts.
    assert reports(events)==[]
    kernel(root,(4243,'select'),lowater=RAISED_LOWATER)
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER])
    until(root,lambda:re.search(rf'buffer stall over \(resolved, longest wait \d+ s\); restored vm.bufmem_lowater to {APPLE_LOWATER}',
                               stderr(root)))
    wait(report_matches(events,'resolved'))
    count=len(wakes(root));time.sleep(1.5)
    assert len(wakes(root))==count
    # A second episode within the hour is fixed again but not reported again.
    kernel(root,(5000,'needbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER,RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER]*2)
    time.sleep(1)
    assert len(reports(events))==1


def test_buffer_stall_recovers_while_every_fork_fails(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    kernel(root)
    # The daemon the report goes to must run before forks fail.
    start();wait(started('smbd'));wait(started('telemetry'))
    (root/'fork-fail').touch()
    starts=lambda:[e for e in events() if e['kind']=='start']
    before=len(starts())
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    until(root,lambda:len(wakes(root))>=2)
    kernel(root,lowater=RAISED_LOWATER)
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER])
    # Detection, raise, wake and restore never started a process.
    assert len(starts())==before
    # Nor does the report: it goes to the daemon already running.
    wait(report_matches(events,'resolved'))
    assert len(starts())==before


def test_unsent_reports_are_merged_into_the_worst_outcome_and_longest_wait(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    kernel(root)
    start();wait(started('smbd'));wait(started('telemetry'))
    # No daemon to hand reports to: it exits and cannot start again.
    (root/'fork-fail').touch()
    daemon=next(e['pid'] for e in events() if e['role']=='telemetry' and e['kind']=='start')
    os.kill(daemon,signal.SIGTERM)
    wait_log(root,'manager: telemetry exited; retry in ')
    # A resolved episode, then a capped one, both with no daemon.
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    until(root,lambda:'buffer stall over (resolved' in stderr(root))
    kernel(root,(5000,'getnewbuf'),bufmem=RAISED_LOWATER)
    until(root,lambda:'cannot help' in stderr(root))
    kernel(root,bufmem=RAISED_LOWATER)
    until(root,lambda:'buffer stall over (capped' in stderr(root))
    longest=max(int(n) for n in re.findall(r'longest wait (\d+) s',stderr(root)))
    (root/'fork-fail').unlink()
    wait(report_matches(events,'capped'))
    assert reports(events)==[f'bufstall:capped:{longest}']


def test_a_stop_with_a_report_handed_waits_only_for_the_daemon(manager):
    # The daemon holds a report (a POST retrying) when the manager stops:
    # TERM ends the daemon, the report is dropped, and the manager exits.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-hold').touch()
    kernel(root)
    process=start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    wait(report_matches(events,'resolved'))
    process.terminate();process.wait(timeout=30)
    assert any(e['role']=='telemetry' and e['kind']=='stop' for e in events())
    assert not any(e['kind']=='report-done' for e in events())


def test_a_crashed_telemetry_daemon_whose_child_holds_its_group_is_killed_and_restarted(manager):
    # The daemon dies holding a report while a child that ignores TERM keeps
    # its group: the group gets TERM, then SIGKILL after TC_CHILD_GRACE_MS,
    # and the next daemon gets the report again under the same token.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'telemetry-worker').touch()
    (root/'report-hold').touch()
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    wait(report_matches(events,'resolved'))
    # The worker writes its event in its own time, after the daemon forks it.
    rows=wait(lambda rows:any(e['role']=='telemetry' and e['kind']=='worker' for e in rows))
    daemon=next(e['pid'] for e in rows if e['role']=='telemetry' and e['kind']=='start')
    worker=next(e['pid'] for e in rows if e['role']=='telemetry' and e['kind']=='worker')
    try:
        (root/'telemetry-worker').unlink()
        os.kill(daemon,signal.SIGKILL)
        os.kill(worker,0) # the group outlives its leader for the grace
        wait_log(root,'manager: telemetry exited; retry in ',30)
        with pytest.raises(ProcessLookupError):os.kill(worker,0)
        (root/'report-hold').unlink()
        wait(lambda rows:sum(e['role']=='telemetry' and e['kind']=='start' for e in rows)>=2,30)
        wait(lambda rows:any(e['kind']=='report-done' for e in rows),30)
        tokens=report_tokens(events)
        assert len(tokens)==2 and tokens[0]==tokens[1]
    finally:
        signal_if_ours([worker],root,signal.SIGKILL)


@pytest.mark.parametrize('status', [0, 1])
def test_report_completion_preserves_new_episodes_and_retries_failed_snapshot(manager, status):
    # The daemon holds the report while another episode ends. Delivered
    # (0): that episode is a report of its own, after the cool-down. The
    # daemon exited instead (1): the next daemon gets the report merged
    # with that episode, under the same token.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-hold').touch()
    (root/'report-exit').write_text(str(status))
    kernel(root)
    start();wait(started('smbd'))
    # The older, worse episode stays handed while a resolved one ends.
    kernel(root,(4242,'getnewbuf'),bufmem=RAISED_LOWATER)
    until(root,lambda:'cannot help' in stderr(root))
    kernel(root)
    wait(report_matches(events,'capped'))
    first=reports(events)[0]
    kernel(root,(5000,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    until(root,lambda:'buffer stall over (resolved' in stderr(root))
    assert len(reports(events))==1
    (root/'report-hold').unlink()
    wait(lambda rows:any(e['kind']=='report-done' for e in rows))
    (root/'report-exit').unlink()
    wait(lambda rows:len(reports(events))==2,timeout=35)
    sent=[e for e in events() if e['kind']=='report']
    done=next(e for e in events() if e['kind']=='report-done')
    delay=sent[1]['at']-done['at']
    tokens=report_tokens(events)
    if status==0:
        # Delivered: the episode that ended meanwhile is a report of its own.
        assert reports(events)[1].startswith('bufstall:resolved:')
        assert tokens[1]!=tokens[0]
        assert delay>=TIMINGS['TC_BUFSTALL_REPORT_MS']/1000
    else:
        # The daemon died with it: the next one gets the merged episodes as
        # the same report, one token, so the same heartbeat id whatever its
        # reason became, with no cool-down.
        assert reports(events)[1].startswith('bufstall:capped:')
        assert int(reports(events)[1].split(':')[-1])>=int(first.split(':')[-1])
        assert tokens[1]==tokens[0] and sent[1]['pid']!=sent[0]['pid']
        assert delay<TIMINGS['TC_BUFSTALL_REPORT_MS']/1000


def test_a_held_report_is_not_handed_again_while_its_daemon_lives(manager):
    # The daemon holds the report (a POST retrying through an outage): no
    # timeout, and nothing is handed again. A second copy would wait in the
    # socket and be read once the daemon answers, ahead of the next report.
    # The hold spans manager passes its log shows: one finds a stuck
    # process, a later one sees it gone (their reports wait their turn).
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-hold').touch()
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    wait(report_matches(events,'resolved'))
    sleepers(root,(9002,9002,0,LSSLEEP,0,400,0,'biowait','holder'))
    until(root,lambda:re.search(r'stuck: .*\(holder\) asleep uninterruptibly',stderr(root)))
    sleepers(root)
    until(root,lambda:re.search(r'stuck: .*\(holder\) no longer stuck',stderr(root)))
    (root/'report-hold').unlink()
    wait(lambda rows:any(e['kind']=='report-done' for e in rows))
    stuck_marker(root,events,wait)
    assert [r for r in reports(events) if r.startswith('bufstall:')]==[reports(events)[0]]
    assert not [e for e in events() if e['kind']=='handed-while-held']


def test_a_buffer_stall_report_with_an_invalid_reason_is_dropped_with_its_episode(manager):
    # No reason the manager makes is invalid; a bug that made one must not
    # jam reports: the episode's report is dropped with a line in the log,
    # never handed later, and the reports behind it go on.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-invalid').touch()
    kernel(root)
    start();wait(started('smbd'));wait(started('telemetry'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    until(root,lambda:re.search(r'dropping report with an invalid reason: bufstall:resolved:\d+ x',stderr(root)))
    assert reports(events)==[]
    (root/'report-invalid').unlink()
    stuck_marker(root,events,wait)
    assert not [r for r in reports(events) if r.startswith('bufstall:')]


def test_a_daemon_that_dies_holding_a_report_hands_it_to_the_next_under_its_token(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-hold').touch()
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    wait(report_matches(events,'resolved'))
    first=next(e for e in events() if e['kind']=='report')
    os.kill(first['pid'],signal.SIGKILL)
    wait(lambda rows:len(reports(events))==2)
    second=[e for e in events() if e['kind']=='report'][1]
    assert second['pid']!=first['pid'] and second['reason']==first['reason']
    tokens=report_tokens(events)
    assert tokens[0]==tokens[1] and re.fullmatch(r'[0-9a-f]{16}',tokens[0])
    (root/'report-hold').unlink()
    wait(lambda rows:[e['status'] for e in rows if e['kind']=='report-done']==[0])


def test_failed_wake_is_logged_once(manager):
    root,start,_,wait,_,_=manager
    (root/'wake').rmdir()
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    until(root,lambda:f'buffer-stall wake could not read {root}/wake' in stderr(root))
    time.sleep(2)
    assert stderr(root).count('buffer-stall wake could not read')==1 and wakes(root)==[]


def test_buffer_stall_that_outlasts_the_raise_is_restored_then_raised_again(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER])
    until(root,lambda:'processes still waiting' in stderr(root) and f'raising again in {HOLD_S} s' in stderr(root))
    # Raising again is cheap: it is retried while the stall lasts.
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER,RAISED_LOWATER])
    assert reports(events)==[]
    kernel(root,lowater=RAISED_LOWATER)
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER]*2)
    wait(report_matches(events,'stuck'))


def test_post_raise_stall_counts_as_stuck(manager):
    root,start,_,wait,_,_=manager
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    # The raise freed 4242; 5000 starts waiting afterwards and never stops.
    kernel(root,(5000,'getnewbuf'),lowater=RAISED_LOWATER)
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER])
    until(root,lambda:'processes still waiting' in stderr(root))


def test_capped_stall_is_rechecked_and_raised_once_the_cache_shrinks(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'),bufmem=RAISED_LOWATER)
    until(root,lambda:f'raising vm.bufmem_lowater cannot help; checking again every {HOLD_S} s' in stderr(root))
    time.sleep(1)
    assert lowater_writes(root)==[] and wakes(root)==[]
    kernel(root,(4242,'getnewbuf'),bufmem=3000000)
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    assert stderr(root).count('cannot help')==1
    kernel(root,lowater=RAISED_LOWATER)
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER])
    wait(report_matches(events,'capped'))


def test_capped_stall_that_clears_is_not_reported_with_telemetry_off(manager):
    root,start,events,wait,_,_=manager
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'),bufmem=RAISED_LOWATER)
    until(root,lambda:'cannot help' in stderr(root))
    kernel(root,bufmem=RAISED_LOWATER)
    until(root,lambda:re.search(r'buffer stall over \(capped, longest wait \d+ s\)\n',stderr(root)))
    time.sleep(1)
    assert lowater_writes(root)==[] and reports(events)==[]


def test_refused_raise_is_logged_once_and_wakes_nothing(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    kernel(root,readonly=True)
    start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'),readonly=True)
    until(root,lambda:f'could not set vm.bufmem_lowater to {RAISED_LOWATER}' in stderr(root))
    time.sleep(1)
    assert stderr(root).count('could not set vm.bufmem_lowater')==1 and wakes(root)==[]
    kernel(root,readonly=True)
    wait(report_matches(events,'failed'))


def test_start_restores_a_low_water_mark_left_raised(manager):
    root,start,_,wait,_,_=manager
    kernel(root,lowater=RAISED_LOWATER)
    start();wait(started('smbd'))
    until(root,lambda:lowater_writes(root)==[APPLE_LOWATER])
    until(root,lambda:f'restored vm.bufmem_lowater from {RAISED_LOWATER} to {APPLE_LOWATER}\n' in stderr(root))


def test_refused_restore_is_retried_until_it_works(manager):
    root,start,_,wait,_,_=manager
    kernel(root,lowater=RAISED_LOWATER,readonly=True)
    start();wait(started('smbd'))
    until(root,lambda:f'could not set vm.bufmem_lowater to {APPLE_LOWATER}' in stderr(root))
    time.sleep(1.5)
    assert stderr(root).count('could not set vm.bufmem_lowater')==1 and lowater_writes(root)==[]
    kernel(root,lowater=RAISED_LOWATER)
    until(root,lambda:lowater_writes(root)==[APPLE_LOWATER])


def test_unreadable_state_is_logged_once_until_it_returns(manager):
    root,start,_,wait,_,_=manager
    start();wait(started('smbd'))
    until(root,lambda:'cannot read buffer-cache state' in stderr(root))
    time.sleep(1.5)
    assert stderr(root).count('cannot read buffer-cache state')==1
    kernel(root)
    until(root,lambda:'buffer-cache state readable again' in stderr(root))


def test_a_disk_event_while_running_reads_the_inventory_again_at_once(manager):
    root,start,_,wait,_,_=manager
    os.mkfifo(root/'disk-events');(root/'record-acp').touch()
    process=start()
    def mast_reads(events):return [e for e in events if e['role']=='acp' and e.get('key')=='MaSt']
    seen=mast_reads(wait(lambda events:mast_reads(events)));first=seen[-1]
    fd=os.open(root/'disk-events',os.O_WRONLY|os.O_NONBLOCK)
    try:os.write(fd,b'x')
    finally:os.close(fd)
    # The next regular read starts INVENTORY_MS (10 s) after the first one:
    # the event's read, timed by the fake acp itself, comes well before it,
    # however late this test saw the first.
    second=mast_reads(wait(lambda events:len(mast_reads(events))>len(seen),timeout=15))[len(seen)]
    assert second['at']-first['at']<10-1.5, second['at']-first['at']
    process.terminate();process.wait(timeout=30)


def test_a_disk_event_during_a_stop_leaves_the_drain_idle(manager):
    root,start,_,wait,_,_=manager
    os.mkfifo(root/'disk-events')
    (root/'smbd-ignore-term').touch()
    process=start();wait(lambda events:started('smbd')(events) and started('discovery')(events))
    # smbd ignores SIGTERM, so the drain lasts the grace period (5 s here).
    process.terminate()
    wait(lambda events:any(e['kind']=='stop' and e['role']=='discovery' for e in events))
    # A disk detached while the manager drains: its notification must still
    # be read, or select returns at once on every pass until the drain ends.
    fd=os.open(root/'disk-events',os.O_WRONLY|os.O_NONBLOCK)
    try:os.write(fd,b'x')
    finally:os.close(fd)
    # The manager's own CPU time, not its children's, across a window far
    # inside the 5 s drain: passes every 250 ms take milliseconds of it, a
    # loop that spins all of it.
    before=manager_cpu_seconds(process)
    time.sleep(.8)
    spent=manager_cpu_seconds(process)-before
    assert process.poll() is None, 'the drain ended before the measurement did'
    assert spent<.3, spent
    process.wait(timeout=30)


def test_stall_while_stopping_is_still_recovered(manager):
    root,start,_,wait,_,_=manager
    (root/'smbd-ignore-term').touch()
    kernel(root)
    process=start();wait(started('smbd'))
    # smbd ignores SIGTERM, so the manager drains for the grace period, as
    # it would for Samba workers stuck in a buffer wait.
    process.terminate()
    kernel(root,(4242,'getnewbuf'))
    # Inspect the complete history: pytest may resume after the drain ended,
    # and the drain can span more than one raise and restore.
    process.wait(timeout=30)
    writes=lowater_writes(root)
    assert writes and writes==[RAISED_LOWATER,APPLE_LOWATER]*(len(writes)//2)
    assert wakes(root)


def test_stopping_during_a_stall_restores_apples_low_water_mark(manager):
    root,start,_,wait,_,_=manager
    kernel(root)
    process=start();wait(started('smbd'))
    kernel(root,(4242,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    process.terminate();process.wait(timeout=15)
    assert lowater_writes(root)==[RAISED_LOWATER,APPLE_LOWATER]
    assert f'to {APPLE_LOWATER} at stop' in stderr(root)


def test_unchanged_kernel_and_no_waits_are_never_written(manager):
    root,start,_,wait,_,_=manager
    kernel(root,(4242,'select'),(4243,'nanoslee'))
    start();wait(started('smbd'))
    time.sleep(2)
    assert lowater_writes(root)==[] and wakes(root)==[]
    assert 'vm.bufmem_lowater' not in stderr(root)


# Processes stuck in the kernel (stuck.c), from process-table rows: one
# (PID GROUP LID STAT FLAG SLEPT CPU_US WMESG COMM) tuple per sleeper; a
# nonzero LID is a thread of a multi-threaded process.
STUCK_S=TIMINGS['TC_STUCK_MS']/1000
LSSLEEP=3


def sleepers(root,*rows):
    lines=[]
    for pid,group,lid,stat,flag,slept,cpu,wmesg,comm in rows:
        if lid:
            # The process entry shows an idle representative thread.
            lines+=[f'{pid} 1 {group} 3 0x80 0 {cpu} kqueue {comm} {comm}',f'lwp {pid} 1 3 0x80 0 kqueue',
                    f'lwp {pid} {lid} {stat} {flag:#x} {slept} {wmesg}']
        else:
            lines.append(f'{pid} 1 {group} {stat} {flag:#x} {slept} {cpu} {wmesg} {comm} {comm}')
    write_rows(root,'sleepers',lines)


def smbd_ids(events):
    start=next(e for e in events() if e['role']=='smbd' and e['kind']=='start')
    return start['pid'],start['group']


def stuck_reports(events):
    return [reason for reason in reports(events) if reason.startswith('stuck')]


def test_stuck_smbd_worker_is_logged_with_its_role_and_cleared(manager):
    root,start,events,wait,_,_=manager
    start();wait(started('smbd'))
    pid,group=smbd_ids(events)
    # A worker in smbd's group, seen waiting in every sample with no CPU.
    worker=pid+100000
    sleepers(root,(worker,group,0,LSSLEEP,0,0,1500,'biowait','smbd'))
    until(root,lambda:re.search(rf'stuck: pid {worker} \(smbd, role smbd\) asleep uninterruptibly on biowait '
                               r'for \d+ s without running',stderr(root)))
    assert stderr(root).count(f'stuck: pid {worker} ')==1
    sleepers(root)
    until(root,lambda:re.search(rf'stuck: pid {worker} \(smbd, role smbd\) no longer stuck after \d+ s',stderr(root)))
    # Telemetry is off: nothing is reported.
    time.sleep(STUCK_S)
    assert stuck_reports(events)==[]


def test_stuck_process_outside_our_groups_is_logged_at_once_from_the_kernel_sleep_time(manager):
    root,start,events,wait,_,_=manager
    start();wait(started('smbd'))
    began=time.monotonic()
    # Asleep 90 s before the manager looked: no need to watch it for a minute.
    sleepers(root,(4242,2,3,LSSLEEP,0,90,800,'tstile','mDNSResponder'))
    until(root,lambda:'stuck: pid 4242 thread 3 (mDNSResponder) asleep uninterruptibly on tstile for 90 s' in stderr(root))
    assert time.monotonic()-began<STUCK_S+2


def test_interruptible_sleepers_kernel_threads_and_running_processes_are_never_stuck(manager):
    root,start,events,wait,_,_=manager
    start();wait(started('smbd'))
    sleepers(root,
             (5001,5001,0,LSSLEEP,0x80,127,0,'select','sshd'),   # interruptible
             (0,0,12,LSSLEEP,0x200,127,0,'syncer','system'),     # kernel thread
             (5002,5002,0,7,0,0,0,'-','dd'))                     # running
    time.sleep(3*STUCK_S)
    assert 'stuck:' not in stderr(root)


def test_waiting_process_that_keeps_running_is_not_stuck(manager):
    root,start,events,wait,_,_=manager
    start();wait(started('smbd'))
    began=written=time.monotonic();gap=0
    # In a disk wait at every sample, but using CPU in between.
    while written-began<3*STUCK_S:
        sleepers(root,(5003,5003,0,LSSLEEP,0,0,int((time.monotonic()-began)*1_000_000),'biowait','dd'))
        gap=max(gap,time.monotonic()-written);written=time.monotonic()
        time.sleep(.1)
    # Every write raises the CPU, so the manager may call this stuck only if
    # the loop itself, descheduled under load, went TC_STUCK_MS without one.
    assert 'stuck:' not in stderr(root) or gap>=STUCK_S


def test_long_stuck_episode_is_reported_then_its_end_is_reported(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    start();wait(started('smbd'))
    pid,group=smbd_ids(events)
    sleepers(root,(pid,group,0,LSSLEEP,0,0,2000,'needbuf','smbd'))
    until(root,lambda:'stuck: pid' in stderr(root))
    # The report's own duration proves the threshold, even if pytest wakes late.
    wait(lambda rows:len(stuck_reports(events))==1)
    assert re.fullmatch(r'stuck:smbd:needbuf:\d+',stuck_reports(events)[0])
    assert int(stuck_reports(events)[0].rsplit(':',1)[1])>=TIMINGS['TC_STUCK_REPORT_MS']//1000
    sleepers(root)
    wait(lambda rows:len(stuck_reports(events))==2)
    assert re.fullmatch(r'stuck-cleared:smbd:needbuf:\d+',stuck_reports(events)[1])


def test_stuck_episode_shorter_than_the_report_time_is_not_reported(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    start();wait(started('smbd'))
    sleepers(root,(6001,6001,0,LSSLEEP,0,0,0,'biowait','rsync'))
    until(root,lambda:'stuck: pid 6001' in stderr(root))
    sleepers(root)
    until(root,lambda:'pid 6001 (rsync) no longer stuck' in stderr(root))
    # How long it lasted on the manager's clock: pytest can clear it late, and
    # a clear at TC_STUCK_REPORT_MS or later ends a long episode instead.
    lasted=int(re.search(r'pid 6001 \(rsync\) no longer stuck after (\d+) s',stderr(root))[1])
    time.sleep(2*STUCK_S)
    if lasted<TIMINGS['TC_STUCK_REPORT_MS']//1000:
        assert stuck_reports(events)==[]


def test_failed_stuck_report_is_retried_and_keeps_its_order(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-exit').write_text('1')
    start();wait(started('smbd'))
    sleepers(root,(7001,7001,0,LSSLEEP,0,400,0,'biowait','smbd'))
    wait(lambda rows:len(stuck_reports(events))==1)
    sleepers(root)
    until(root,lambda:'pid 7001 (smbd) no longer stuck' in stderr(root))
    # The failed first report goes out again before the cleared one.
    wait(lambda rows:len(stuck_reports(events))>=2)
    (root/'report-exit').unlink()
    wait(lambda rows:any(reason.startswith('stuck-cleared') for reason in stuck_reports(events)))
    sent=stuck_reports(events)
    first_cleared=next(i for i,reason in enumerate(sent) if reason.startswith('stuck-cleared'))
    assert all(reason.startswith('stuck:smbd:biowait:') for reason in sent[:first_cleared])
    assert first_cleared>=2
    # Every try of the stuck report carries its token; the cleared one is a
    # report of its own.
    tokens=[t for reason,t in zip(reports(events),report_tokens(events)) if reason.startswith('stuck')]
    assert len(set(tokens[:first_cleared]))==1 and tokens[first_cleared] not in tokens[:first_cleared]


def test_buffer_stall_and_stuck_reports_are_handed_one_at_a_time(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    kernel(root)
    start();wait(started('smbd'))
    # One process, waiting for a buffer without a kill being able to wake it.
    sleepers(root,(4242,4242,0,LSSLEEP,0,400,0,'getnewbu','smbd'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    sleepers(root)
    wait(lambda rows:any(r.startswith('bufstall:') for r in reports(events)) and
                     any(r.startswith('stuck-cleared:') for r in reports(events)))
    starts=[e for e in events() if e['role']=='telemetry' and e['kind']=='report']
    dones=[e for e in events() if e['role']=='telemetry' and e['kind']=='report-done']
    # One at a time: each report finished before the next was handed over.
    for later,earlier in zip(starts[1:],dones):
        assert later['at']>=earlier['at']


def test_failing_buffer_stall_and_stuck_reports_each_keep_their_token(manager):
    # One report is handed at a time: the buffer-stall report, first when
    # both wait, is handed to each daemon that replaces one that died with
    # it, as itself, while the stuck report waits at the queue's front; once
    # it is delivered the stuck report goes, under its own token.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-exit').write_text('1')
    kernel(root)
    start();wait(started('smbd'))
    sleepers(root,(4242,4242,0,LSSLEEP,0,400,0,'getnewbu','smbd'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    kernel(root,lowater=RAISED_LOWATER)
    sleepers(root)
    wait(lambda rows:sum(r.startswith('bufstall:') for r in reports(events))>=2,30)
    # The stuck report may go once before the stall is found; from the first
    # buffer-stall hand-off on, that report holds the one place.
    sent=reports(events)
    first=next(i for i,reason in enumerate(sent) if reason.startswith('bufstall:'))
    assert not any(reason.startswith('stuck:') for reason in sent[first:])
    (root/'report-exit').unlink()
    delivered=lambda prefix,rows:any(e['kind']=='report-done' and e['status']==0 and e['reason'].startswith(prefix)
                                     for e in rows)
    wait(lambda rows:delivered('bufstall:',rows) and delivered('stuck:',rows),30)
    sent=list(zip(reports(events),report_tokens(events)))
    bufstall={t for reason,t in sent if reason.startswith('bufstall:')}
    stuck={t for reason,t in sent if reason.startswith('stuck:')}
    assert len({reason for reason,_ in sent if reason.startswith('bufstall:')})==1
    assert len(bufstall)==1 and len(stuck)==1 and bufstall!=stuck



def test_unreadable_process_table_is_logged_once_and_holds_audits_until_it_returns(manager):
    root,start,events,wait,_,_=manager
    (root/'record-audit').touch()
    process=start();wait(started('smbd'))
    wait(lambda rows:any(e['role']=='audit' for e in rows))
    # A file where the fixture directory was: every read fails.
    shutil.rmtree(root/'procs');(root/'procs').write_text('')
    until(root,lambda:'cannot read the process table' in stderr(root))
    audits=sum(e['role']=='audit' for e in events())
    for _ in range(3):
        process.send_signal(signal.SIGHUP);time.sleep(.5)
    assert sum(e['role']=='audit' for e in events())==audits
    assert stderr(root).count('cannot read the process table')==1
    (root/'procs').unlink();(root/'procs').mkdir()
    until(root,lambda:'process table readable again' in stderr(root))
    process.send_signal(signal.SIGHUP)
    wait(lambda rows:sum(e['role']=='audit' for e in rows)>audits)


def test_stuck_report_waits_for_a_buffer_stall_to_end(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    kernel(root)
    start();wait(started('smbd'))
    kernel(root,(5000,'getnewbuf'))
    until(root,lambda:lowater_writes(root)==[RAISED_LOWATER])
    # Stuck long enough to report at once, but no report goes to the daemon
    # while the buffer cache is stalled.
    sleepers(root,(6001,6001,0,LSSLEEP,0,400,0,'biowait','smbd'))
    until(root,lambda:'stuck: pid 6001' in stderr(root))
    time.sleep(1.5)
    assert reports(events)==[]
    kernel(root,lowater=RAISED_LOWATER)
    wait(lambda rows:any(r.startswith('stuck:smbd:biowait:') for r in reports(events)))
    assert any(r.startswith('bufstall:') for r in reports(events))


def test_failed_report_requeued_into_a_full_queue_drops_the_newest(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-hold').touch()
    (root/'report-exit').write_text('1')
    start();wait(started('smbd'))
    first=[(8001+i,8001+i,0,LSSLEEP,0,400,0,'biowait',f'w{i+1}') for i in range(4)]
    sleepers(root,*first)
    # The first report is held in flight; three wait in the queue.
    wait(lambda rows:len(reports(events))==1)
    sleepers(root,*first,(8005,8005,0,LSSLEEP,0,400,0,'biowait','w5'))
    until(root,lambda:'stuck: pid 8005' in stderr(root))
    time.sleep(.5)
    assert 'report queue full' not in stderr(root)
    # It fails and goes back to the front of a queue now full: w5 is dropped.
    (root/'report-hold').unlink()
    until(root,lambda:re.search(r'report queue full; dropping stuck:w5:biowait:\d+',stderr(root)))
    wait(lambda rows:len(reports(events))>=4)
    sent=reports(events)
    assert sent[1].startswith('stuck:w1:') and not any(r.startswith('stuck:w5:') for r in sent)
    assert stderr(root).count('report queue full')==1


UNMOUNTED_S=TIMINGS['TC_UNMOUNTED_MS']/1000


def title_words(root):
    titles=manager_titles(root)
    return dict(word.split('=',1) for word in titles[-1].split()[1:] if '=' in word) if titles else {}


def unmounted_reports(events):
    return [reason for reason in reports(events) if reason.startswith('unmounted')]


def unmounted_starts(root):
    """When each episode began, as the manager logs it on the started= clock."""
    return re.findall(r'manager: storage: file sharing is off, a listed disk has not mounted since (\d+)\n',stderr(root))


def never_mounts(root,how,disks=('dk2','dk3')):
    """The disks stay listed in MaSt but are not mounted and do not mount:
    diskd refuses the claim, or accepts it (useVolume exits 0, as on a hung
    disk) and mounts nothing. The other fixture disk stays mounted."""
    (root/'mounts').write_text(''.join(f'{root}/{disk} {disk} 1\n' for disk in ('dk2','dk3') if disk not in disks))
    (root/'config').write_text((root/'config').read_text()+'DISKD_USE_VOLUME_MOUNT_TIMEOUT_SECONDS=0\n')
    if how=='refused':
        (root/'fail-claim').write_text('/'+disks[0] if len(disks)==1 else '/dk')


def mounts_again(root):
    (root/'fail-claim').unlink(missing_ok=True)
    (root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')


def usb_payload(root):
    """The Samba files on the USB disk alone, as the config then says."""
    external=root/'dk3/.samba4';(root/'dk2/.samba4').rename(external);name_payload(root,'dk3')
    return external


@pytest.mark.parametrize('how',['refused','accepted'])
def test_disks_that_never_mount_are_titled_and_reported_once_until_one_mounts(manager,how):
    # Disks that stopped answering: doctor reads unmounted= to say "restart",
    # and the heartbeat counts it in the field. Both wait out TC_UNMOUNTED_MS.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    never_mounts(root,how)
    start()
    wait_storage_failure(root,'activate')
    wait(lambda _:'unmounted' in title_words(root),20)
    # Since when, on the started= clock: the episode's start.
    assert [title_words(root)['unmounted']]==unmounted_starts(root)
    wait(lambda rows:len(unmounted_reports(events))==1)
    # The internal disk is among them.
    assert unmounted_reports(events)==['unmounted:internal']
    duration=re.search(r'file sharing is off, a listed disk has not mounted for (\d+) s',stderr(root))
    assert duration and int(duration[1])>=TIMINGS['TC_UNMOUNTED_MS']//1000
    mounts_again(root)
    wait(started('smbd'),25)
    wait(lambda _:'unmounted' not in title_words(root),20)
    assert 'manager: storage: no listed disk that did not mount keeps file sharing off now, or diskd left ready' in stderr(root)
    assert len(unmounted_reports(events))==1


def test_usb_disk_holding_the_only_samba_files_is_reported_as_usb(manager):
    # An AirPort Extreme, or a Time Capsule serving from USB: no internal disk
    # is involved, which the heartbeat says.
    root,start,events,wait,inventory,volumes=manager
    write_config(root,'TELEMETRY=1\n')
    inventory(volumes[1:]);usb_payload(root)
    never_mounts(root,'refused',disks=('dk3',));(root/'mounts').write_text('')
    start()
    wait(lambda rows:len(unmounted_reports(events))==1,20)
    assert unmounted_reports(events)==['unmounted:usb']
    assert 'unmounted' in title_words(root)


def test_no_disk_mounts_and_the_one_with_the_samba_files_is_not_listed(manager):
    # Any listed disk may then be the one to repair or restart for: with none
    # in use, nothing shows that a reinstall is what is needed.
    root,start,events,wait,inventory,volumes=manager
    write_config(root,'TELEMETRY=1\n')
    usb_payload(root);inventory(volumes[:1]);never_mounts(root,'refused')
    start()
    wait(lambda _:'unmounted' in title_words(root),20)
    wait(lambda rows:len(unmounted_reports(events))==1)
    assert unmounted_reports(events)==['unmounted:internal']
    assert not any('payload=missing' in title for title in manager_titles(root))
    # Once it mounts, it is plain that the files are elsewhere.
    mounts_again(root)
    wait(lambda _:title_words(root).get('payload')=='missing',20)
    wait(lambda _:'unmounted' not in title_words(root),20)


@pytest.mark.parametrize('case',['usb-fails','internal-fails-usb-serves'])
def test_disk_failing_while_another_serves_the_samba_files_is_not_called_unmounted(manager,case):
    # File sharing still runs (the internal disk beside a dead USB disk, or a
    # USB disk with its own Samba files beside a hung internal one): the share
    # checks report the missing disk, and "file sharing is off" would be wrong.
    root,start,events,wait,_,_=manager
    if case=='usb-fails':
        never_mounts(root,'refused',disks=('dk3',))
    else:
        usb_payload(root);never_mounts(root,'refused',disks=('dk2',))
    start()
    wait(started('smbd'),25)
    wait_storage_failure(root,'activate')
    time.sleep(3*UNMOUNTED_S)
    assert not any('unmounted=' in title for title in manager_titles(root))
    assert unmounted_starts(root)==[]


def test_a_disk_that_cannot_help_is_not_the_one_file_sharing_waits_for(manager):
    # The disk with the Samba files is mounted, read-only: a restart, which is
    # what unmounted= stands for, helps neither it nor by mounting the other.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    never_mounts(root,'refused',disks=('dk3',))
    (root/'mounts').write_text(f'{root}/dk2 dk2 0\n')
    start()
    wait_storage_failure(root,'activate')
    time.sleep(TIMINGS['TC_UNMOUNTED_MS']/1000+2)
    assert unmounted_starts(root)==[] and unmounted_reports(events)==[]
    assert not started('smbd')(events()) and not any('unmounted=' in title for title in manager_titles(root))


def test_hung_internal_disk_beside_a_usb_disk_without_samba_files_is_called_unmounted(manager):
    # The USB disk mounts, but Samba runs only from a disk with its files, so
    # file sharing is off as surely as with no disk at all.
    root,start,events,wait,_,_=manager
    never_mounts(root,'refused',disks=('dk2',))
    start()
    wait(lambda _:'unmounted' in title_words(root),20)
    assert not started('smbd')(events())
    assert [title_words(root)['unmounted']]==unmounted_starts(root)
    # Telemetry is off: nothing is queued.
    time.sleep(1)
    assert unmounted_reports(events)==[] and 'report queue full' not in stderr(root)


@pytest.mark.parametrize('repair',['fsck_hfs','newfs_hfs'])
def test_time_diskd_spends_repairing_or_formatting_does_not_count(manager,repair):
    # diskd mounts nothing while its fsck_hfs repairs a volume (up to an hour
    # after an unclean power-off) or newfs_hfs formats one; the clock waits,
    # and the title still names when the episode began.
    root,start,events,wait,_,_=manager
    never_mounts(root,'refused')
    processes(root,'repair',f'7000 2 7000 D {repair} /sbin/{repair} /dev/rdk2\n')
    start()
    wait_storage_failure(root,'activate')
    time.sleep(3*UNMOUNTED_S)
    assert not any('unmounted=' in title for title in manager_titles(root))
    (root/'procs'/'repair').unlink()
    gone=time.monotonic()
    wait(lambda _:'unmounted' in title_words(root),20)
    # The interval in which the repair ended counts as the repair's, so all
    # TC_UNMOUNTED_MS comes after it, however far apart the samples are.
    assert time.monotonic()-gone>=UNMOUNTED_S
    assert [title_words(root)['unmounted']]==unmounted_starts(root)


def test_quick_checks_after_each_claim_do_not_restart_the_unmounted_clock(manager):
    # diskd runs a second-long fsck_hfs quick check after most claims; with a
    # sample a second, a clock that restarted on it would never get there.
    root,start,events,wait,_,_=manager
    never_mounts(root,'refused')
    start()
    wait_storage_failure(root,'activate')
    deadline=time.monotonic()+20
    while 'unmounted' not in title_words(root):
        assert time.monotonic()<deadline, stderr(root)
        processes(root,'quick','7001 2 7001 D fsck_hfs /sbin/fsck_hfs -q /dev/rdk2\n')
        time.sleep(.3)
        (root/'procs'/'quick').unlink()
        time.sleep(.6)
    assert len(unmounted_starts(root))==1


def test_disk_that_mounts_but_fails_share_preparation_is_not_called_unmounted(manager):
    root,start,events,wait,_,_=manager
    (root/'dk2/ShareRoot').write_text('collision')
    (root/'dk3/ShareRoot').write_text('collision')
    start()
    wait_storage_failure(root,'share preparation')
    time.sleep(3*UNMOUNTED_S)
    assert not any('unmounted=' in title for title in manager_titles(root))
    assert unmounted_starts(root)==[]


def test_storage_rechecks_keep_the_unmounted_clock(manager):
    # A HUP or settings change invalidates storage and runs a full pass; the
    # disks still fail, so the clock keeps the episode's start.
    root,start,events,wait,_,_=manager
    never_mounts(root,'refused')
    process=start()
    wait_storage_failure(root,'activate')
    for _ in range(3):
        process.send_signal(signal.SIGHUP);time.sleep(UNMOUNTED_S/4)
    wait(lambda _:'unmounted' in title_words(root),20)
    assert [title_words(root)['unmounted']]==unmounted_starts(root)


def test_unmounted_report_dropped_from_a_full_queue_is_sent_once_it_fits(manager):
    # Stuck processes fill the report queue behind the one in flight. Every
    # report fails, so the one in flight goes back to the front each time and
    # the full queue drops its newest, the unmounted report. Failed reports
    # keep the front, so it never goes out meanwhile; once reports succeed it
    # is queued again and delivered once.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-exit').write_text('1')
    sleepers(root,*[(8101+i,8101+i,0,LSSLEEP,0,400,0,'biowait',f'q{i+1}') for i in range(5)])
    never_mounts(root,'refused')
    start()
    until(root,lambda:'report queue full; dropping unmounted:internal' in stderr(root))
    assert unmounted_reports(events)==[]
    (root/'report-exit').unlink()
    wait(lambda rows:len(unmounted_reports(events))==1,20)
    time.sleep(1)
    assert unmounted_reports(events)==['unmounted:internal']


def test_unmounted_report_waiting_in_flight_is_not_queued_again(manager):
    # The report is retried until delivered, but never while one is queued or
    # in flight: a slow POST must not turn into a queue of duplicates.
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    (root/'report-hold').touch()
    never_mounts(root,'refused')
    start()
    wait(lambda rows:len(unmounted_reports(events))==1,20)
    # Several samples while it is held in flight.
    time.sleep(8*TIMINGS['TC_BUFSTALL_SAMPLE_MS']/1000)
    (root/'report-hold').unlink()
    wait(lambda rows:any(e['kind']=='report-done' for e in rows))
    time.sleep(2)
    assert unmounted_reports(events)==['unmounted:internal']


def test_second_unmounted_episode_in_one_manager_run_is_not_reported_again(manager):
    root,start,events,wait,_,_=manager
    write_config(root,'TELEMETRY=1\n')
    never_mounts(root,'refused')
    process=start()
    wait(lambda rows:len(unmounted_reports(events))==1,20)
    mounts_again(root)
    wait(started('smbd'),25)
    wait(lambda _:'unmounted' not in title_words(root),20)
    never_mounts(root,'refused')
    process.send_signal(signal.SIGHUP)
    wait(lambda _:'unmounted' in title_words(root),25)
    assert len(unmounted_starts(root))==2
    time.sleep(1)
    assert len(unmounted_reports(events))==1


def acted_on_fresh_table(root,process,events,wait):
    """Return once the manager has acted on a process table read after this call.
    An audit starts only on a table read in its own pass, and the next one only
    after that audit finished, so the second shows a whole pass went by."""
    (root/'record-audit').touch()
    for _ in range(2):
        count=sum(e['role']=='audit' for e in events())
        process.send_signal(signal.SIGHUP)
        wait(lambda rows:sum(e['role']=='audit' for e in rows)>count)


def handoff(root):
    return next(w for w in manager_titles(root)[-1].split() if w.startswith('diskd=')).removeprefix('diskd=')


def test_diskd_helper_child_never_counts_as_a_second_owner(manager):
    root,start,events,wait,_,_=manager
    (root/'record-acp').touch()
    process=start()
    first=smbd_starts(wait(started('smbd')))[0]['pid']
    wait(lambda _:handoff(root).startswith('ready:'))
    def calls(method):return sum(e.get('method')==method for e in events())
    before=(calls('diskd.getVolumeCounts'),calls('diskd.useVolume'))
    # diskd forks before it execs a tool: the child keeps its name and argv,
    # then becomes the shell that runs the tool.
    processes(root,'forked','3 2 2 S diskd /sbin/diskd -i lo0 -d local.\n')
    acted_on_fresh_table(root,process,events,wait)
    assert handoff(root).startswith('ready:') and handoff(root).endswith(':none')
    processes(root,'forked','3 2 2 S sh sh -c /sbin/mount_hfs /dev/dk2 /Volumes/dk2\n')
    acted_on_fresh_table(root,process,events,wait)
    assert handoff(root).startswith('ready:') and handoff(root).endswith(':none')
    assert (calls('diskd.getVolumeCounts'),calls('diskd.useVolume'))==before
    assert [e['pid'] for e in smbd_starts(events())]==[first]


def test_disk_work_from_the_stock_owner_holds_term_but_an_ssh_shell_does_not(manager):
    import select
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    # Apple's diskd unmounts on TERM; the pipe holds that cleanup until the
    # test lets it finish.
    child=subprocess.Popen([sys.executable,'-c',
        'import os,signal,sys\nfrom pathlib import Path\n'
        'signal.signal(signal.SIGTERM,lambda s,f:print("term",flush=True))\n'
        'print("ready",flush=True)\nos.read(0,1)\nPath(sys.argv[1]).write_text("")\n',str(root/'mounts')],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,start_new_session=True)
    try:
        assert child.stdout.readline().strip()=='ready'
        external(root,f'{child.pid} 1 {child.pid} S diskd /sbin/diskd -i bridge0 -d local.\n',**IDLE_STOCK)
        # The shell diskd's system() runs a check in.
        processes(root,'helper',f'7 {child.pid} 7 S sh sh -c /sbin/fsck_hfs -q /dev/dk2\n')
        process=start()
        wait_log(root,'diskd: quiesce reason=maintenance')
        acted_on_fresh_table(root,process,events,wait)
        assert not select.select([child.stdout],[],[],0)[0]
        # A shell of someone else's, as an SSH command runs in, is no disk work.
        processes(root,'helper','7 1 7 S sh sh -c echo checking\n')
        assert select.select([child.stdout],[],[],15)[0]
        assert child.stdout.readline().strip()=='term'
        wait_log(root,'diskd: stopping')
        assert not smbd_starts(events())
        child.stdin.write('x');child.stdin.flush();child.wait(timeout=5)
        wait(started('smbd'),timeout=30)
        assert sum(e['kind']=='start' and e['role']=='diskd' for e in events())==1
    finally:
        if child.poll() is None:child.kill()
        child.wait()


def stock_diskd_reporting(root,watched):
    """A stock diskd that, on TERM, prints whether process `watched` still
    exists, then waits for the test before its cleanup empties the mounts."""
    stock=subprocess.Popen([sys.executable,'-c',
        'import os,signal,subprocess,sys\nfrom pathlib import Path\n'
        'def term(s,f):\n'
        '    stat=subprocess.run(["ps","-o","stat=","-p",sys.argv[2]],capture_output=True,text=True).stdout.strip()\n'
        '    print("term",stat or "gone",flush=True)\n'
        'signal.signal(signal.SIGTERM,term)\n'
        'print("ready",flush=True)\nos.read(0,1)\nPath(sys.argv[1]).write_text("")\n',
        str(root/'mounts'),str(watched)],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,start_new_session=True)
    assert stock.stdout.readline().strip()=='ready'
    return stock


def term_found_it_gone(stock):
    import select
    assert select.select([stock.stdout],[],[],30)[0]
    line=stock.stdout.readline().split()
    return line[0]=='term' and (line[1]=='gone' or line[1].startswith('Z'))


@pytest.mark.parametrize('role,command',[('wcifsfs','wcifsfs /sbin/wcifsfs'),('smbd','smbd /sbin/smbd'),
                                         ('discovery','service service: role=discovery')])
def test_a_foreign_disk_user_holds_the_stock_term_until_it_is_gone(manager,role,command):
    import threading
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    # Apple's own SMB server, or an smbd or discovery (which logs to the
    # payload disk) no manager owns, still has files open on the volumes and
    # ignores TERM: the manager KILLs it after TC_STALE_KILL_MS. Reaped at
    # once, so its row goes when it dies.
    user=sleeper(ignore_term=True)
    reaper=threading.Thread(target=user.wait,daemon=True);reaper.start()
    stock=stock_diskd_reporting(root,user.pid)
    try:
        external(root,f'{stock.pid} 1 {stock.pid} S diskd /sbin/diskd -i bridge0 -d local.\n'
                      f'{user.pid} 1 {user.pid} S {command}\n',**IDLE_STOCK)
        start()
        wait_log(root,f'foreign {role} pid {user.pid}',timeout=30)
        # TERM reached Apple's diskd only once the other process was gone.
        assert term_found_it_gone(stock)
        assert user.returncode==-signal.SIGKILL
        wait_log(root,'diskd: stopping')
        stock.stdin.write('x');stock.stdin.flush();stock.wait(timeout=5)
        wait(started('smbd'),timeout=30)
    finally:
        for child in (stock,user):
            if child.poll() is None:child.kill()
        stock.wait()


def test_our_discovery_logging_to_the_disk_is_gone_before_the_stock_term(manager):
    root,start,events,wait,_,_=manager
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    start()
    rows=wait(lambda rows:started('smbd')(rows) and
              any(e['role']=='discovery' and e['kind']=='start' and '--adisk-share' in e['args'] for e in rows))
    # Serving, so discovery's log is <payload>/logs/discovery.log.
    serving=[e for e in rows if e['role']=='discovery' and e['kind']=='start' and '--adisk-share' in e['args']][-1]
    stock=stock_diskd_reporting(root,serving['pid'])
    try:
        # Our diskd is replaced by a stock one: quiesce stops smbd, so
        # discovery restarts with its log in RAM.
        (root/'procs/apple-diskd').unlink()
        external(root,f'{stock.pid} 1 {stock.pid} S diskd /sbin/diskd -i bridge0 -d local.\n',**IDLE_STOCK)
        wait_log(root,'diskd: quiesce',timeout=30)
        assert term_found_it_gone(stock)
        assert any(e['role']=='discovery' and e['kind']=='start' and '--diskless' in e['args'] for e in events())
        stock.stdin.write('x');stock.stdin.flush();stock.wait(timeout=5)
        wait(lambda rows:len(smbd_starts(rows))>=2,timeout=30)
    finally:
        if stock.poll() is None:stock.kill()
        stock.wait()


def test_a_new_owner_starts_no_unmounted_episode_from_its_predecessors_claims(manager):
    root,start,events,wait,_,_=manager
    never_mounts(root,'accepted')
    process=start()
    wait(lambda _:'unmounted' in title_words(root),20)
    (root/'diskd-probe-hold').touch()
    (root/'procs/apple-diskd').unlink()
    wait(lambda _:handoff(root).startswith('starting:'),30)
    # The disks would mount for the new diskd, but its first storage pass is
    # held in its claims: until it ends, only the old diskd's results exist.
    mounts_again(root)
    (root/'hold-activation').touch()
    def blocked():return sum(e['role']=='activation' and e['kind']=='blocked' for e in events())
    held,started_episodes=blocked(),stderr(root).count('file sharing is off, a listed disk has not mounted since')
    (root/'diskd-probe-hold').unlink()
    wait(lambda _:handoff(root).startswith('ready:'),30)
    wait(lambda _:blocked()>held,30)
    acted_on_fresh_table(root,process,events,wait)
    assert stderr(root).count('file sharing is off, a listed disk has not mounted since')==started_episodes
    assert 'unmounted' not in title_words(root)
    (root/'hold-activation').unlink()
    wait(started('smbd'),timeout=30)


def test_a_retired_owner_takes_its_unmounted_verdict_with_it(manager):
    root,start,events,wait,_,_=manager
    never_mounts(root,'accepted')
    start()
    wait(lambda _:'unmounted' in title_words(root),20)
    # The diskd that accepted claims without mounting them exits, and its
    # replacement has not answered yet: the verdict was about the old one.
    (root/'diskd-probe-hold').touch()
    (root/'procs/apple-diskd').unlink()
    wait(lambda _:handoff(root).startswith('starting:'),30)
    assert 'unmounted' not in title_words(root), manager_titles(root)[-1]
    (root/'diskd-probe-hold').unlink()
    ready_at=time.monotonic()
    wait(lambda _:handoff(root).startswith('ready:'),30)
    # Its claims do not mount either: a new episode, timed from its own ready.
    wait(lambda _:'unmounted' in title_words(root),20)
    assert time.monotonic()-ready_at>=UNMOUNTED_S


def test_a_wcifsfs_started_after_the_last_audit_holds_the_stock_term(manager):
    import threading
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    apple=sleeper(ignore_term=True)
    reaper=threading.Thread(target=apple.wait,daemon=True);reaper.start()
    stock=stock_diskd_reporting(root,apple.pid)
    def table(*extra):
        write_rows(root,'external',[f'live {stock.pid} 1 {stock.pid} 3 0x80 5 0 kqread diskd /sbin/diskd -i bridge0 -d local.',
                                    *extra])
    try:
        # A disk check holds the TERM, then ends in the same table read that
        # first shows ACPd's wcifsfs: no audit has seen it yet.
        table(f'7 {stock.pid} 7 3 0x80 0 0 - sh sh -c /sbin/fsck_hfs -q /dev/dk2')
        start()
        wait_log(root,'diskd: quiesce reason=maintenance')
        table(f'live {apple.pid} 1 {apple.pid} 3 0x80 0 0 - wcifsfs /sbin/wcifsfs')
        assert term_found_it_gone(stock)
        assert apple.returncode==-signal.SIGKILL
        stock.stdin.write('x');stock.stdin.flush();stock.wait(timeout=5)
        wait(started('smbd'),timeout=30)
    finally:
        for child in (stock,apple):
            if child.poll() is None:child.kill()
        stock.wait()


def test_stock_term_waits_until_apple_diskd_idles_in_its_event_loop(manager):
    """README F19: the TERM waits while Apple's diskd is not idle in its event
    loop or an acp client runs (tc_diskd_owner_idle and its unit tests cover
    each case), then goes once it is."""
    import select
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    stock=stock_diskd_reporting(root,os.getpid())
    row=f'{stock.pid} 1 {stock.pid} S diskd /sbin/diskd -i bridge0 -d local.\n'
    try:
        # Its startup scan waits on the shell running a tool.
        external(root,row,wmesg='wait',slept=30)
        process=start()
        wait_log(root,'diskd: quiesce reason=busy',timeout=30)
        # Idle, but an acp call may be forwarded to it.
        external(root,row,**IDLE_STOCK)
        processes(root,'client','99998 1 99998 S acp acp -q MaSt\n')
        acted_on_fresh_table(root,process,events,wait)
        assert not select.select([stock.stdout],[],[],0)[0] and handoff(root).endswith(':busy')
        assert not smbd_starts(events())
        (root/'procs/client').unlink()
        assert select.select([stock.stdout],[],[],30)[0] and stock.stdout.readline().split()[0]=='term'
        wait_log(root,'diskd: stopping')
        stock.stdin.write('x');stock.stdin.flush();stock.wait(timeout=5)
        wait(started('smbd'),timeout=30)
    finally:
        if stock.poll() is None:stock.kill()
        stock.wait()


def test_missing_diskd_link_launches_apple_binary_at_its_stock_path(manager):
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    (root/'mounts').write_text('')
    image=root/'diskd';aside=root/'diskd-aside';image.rename(aside)
    os.link(aside,root/'stock-diskd')
    try:
        start()
        rows=wait(started('smbd'),timeout=30)
        diskd=[e for e in rows if e['kind']=='start' and e['role']=='diskd']
        assert len(diskd)==1 and diskd[0]['args']==['-i','lo0','-d','local.']
    finally:aside.rename(image)


def test_failed_diskd_launch_backs_off_and_retries(manager):
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    (root/'mounts').write_text('')
    image=root/'diskd';aside=root/'diskd-aside';image.rename(aside)
    try:
        start()
        # Neither the link nor Apple's stock path exists: the exec fails.
        wait_log(root,'diskd: launch failed; retry in')
        wait(lambda _:':relaunch_wait' in handoff(root))
        assert not smbd_starts(events())
    finally:aside.rename(image)
    wait(started('smbd'),timeout=30)


def test_a_second_manager_exits_at_once_while_the_first_holds_the_lock(manager):
    root,start,events,wait,_,_=manager
    first=start()
    try:
        wait(started('smbd'))
        # It gives up at once rather than retrying while the lock is held.
        second=start()
        assert second.wait(timeout=5)==1
        assert first.poll() is None
    finally:
        # The fixture stops only the last manager it started.
        first.terminate();first.wait(timeout=20)


def test_new_owner_claims_every_volume_again_without_copying_or_restarting(manager):
    root,start,events,wait,_,_=manager
    (root/'record-acp').touch()
    process=start();wait(started('smbd'))
    def claims():return sorted(e['key'] for e in events() if e.get('method')=='diskd.useVolume')
    wait(lambda _:handoff(root).startswith('ready:'))
    before=claims()
    assert runtime_log(root).count('copied smbd')==1
    # Another loopback diskd: Apple's claims lived in the old process.
    processes(root,'apple-diskd','3 1 3 S diskd /sbin/diskd -i lo0 -d local.\n')
    process.send_signal(signal.SIGHUP)
    wait_log(root,'owner=3 generation=2')
    wait(lambda _:claims()==sorted(before*2),timeout=30)
    assert runtime_log(root).count('copied smbd')==1
    assert len(smbd_starts(events()))==1
    assert not any(e['kind']=='start' and e['role']=='diskd' for e in events())


def test_loopback_owner_exit_keeps_serving_and_waits_for_its_mounts(manager):
    root,start,events,wait,_,_=manager
    process=start()
    # Serving: smbd up and discovery advertising its shares.
    wait(lambda rows:smbd_starts(rows) and any(e['role']=='discovery' and '--adisk-share' in e['args'] for e in rows))
    acted_on_fresh_table(root,process,events,wait)
    rows=events()
    smbd=smbd_starts(rows)[-1]['pid']
    discovery=[e['pid'] for e in rows if e['role']=='discovery' and e['kind']=='start']
    # Our diskd is gone and its volumes are still mounted: a new diskd would
    # not adopt them (README F17).
    (root/'procs/apple-diskd').unlink()
    wait_log(root,'diskd: inspect reason=residual_mounts')
    acted_on_fresh_table(root,process,events,wait)
    assert not any(e['kind']=='start' and e['role']=='diskd' for e in events())
    os.kill(smbd,0)
    # Once the volumes are gone a loopback diskd starts and mounts them again.
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    (root/'mounts').write_text('')
    wait(started('diskd'),timeout=30)
    wait(lambda _:handoff(root).startswith('ready:'),timeout=30)
    acted_on_fresh_table(root,process,events,wait)
    assert smbd_starts(events())[-1]['pid']==smbd and len(smbd_starts(events()))==len(smbd_starts(rows))
    assert [e['pid'] for e in events() if e['role']=='discovery' and e['kind']=='start']==discovery


def test_handler_error_from_use_volume_still_shares_the_mounted_volume(manager):
    root,start,events,wait,_,_=manager
    # Apple's handler can increment its count and then fail its reply.
    (root/'claim-status').write_text('-6728')
    (root/'record-acp').touch()
    start();wait(started('smbd'))
    assert '[Data]' in (root/'ram/etc/smb.conf').read_text()
    assert any(e.get('method')=='diskd.useVolume' for e in events())


def test_refused_claims_recover_without_a_reload(manager):
    root,start,events,wait,_,_=manager
    (root/'fail-claim').write_text('/dk2')
    (root/'mounts').write_text(f'{root}/dk3 dk3 1\n')
    start()
    until(root,lambda:runtime_log(root).count(f'storage: claim {root}/dk2 failed')>=2)
    assert not smbd_starts(events())
    (root/'fail-claim').unlink()
    (root/'mounts').write_text(f'{root}/dk2 dk2 1\n{root}/dk3 dk3 1\n')
    wait(started('smbd'),timeout=30)


def test_cancelled_storage_passes_do_not_stop_later_claims(manager):
    root,start,events,wait,inventory,volumes=manager
    (root/'hold-activation').touch()
    process=start()
    def blocked():return sum(e['role']=='activation' and e['kind']=='blocked' for e in events())
    wait(lambda _:blocked()>=1)
    extra=dict(deviceName='sd2',partitions=[dict(deviceName='dk4',name='Spare',format='hfs',users=0,
                                                 uuid=bytes([0x44])*16)])
    for change in (lambda:volumes.append(extra),lambda:volumes.remove(extra)):
        # A confirmed topology change cancels the pass blocked in useVolume.
        count=blocked()
        change();inventory(volumes)
        process.send_signal(signal.SIGHUP)
        wait(lambda _:blocked()>count,timeout=30)
    (root/'hold-activation').unlink()
    wait(started('smbd'),timeout=30)
    assert '[Data]' in (root/'ram/etc/smb.conf').read_text()


def test_unlisted_mounted_volume_does_not_hold_back_sharing(manager):
    root,start,events,wait,_,_=manager
    with (root/'mounts').open('a') as mounts:mounts.write(f'{root}/dk9 dk9 1\n')
    start();wait(started('smbd'))
    assert '[Data]' in (root/'ram/etc/smb.conf').read_text()
    assert handoff(root).startswith('ready:') and handoff(root).endswith(':none')


def test_stop_leaves_diskd_and_its_claims_alone(manager):
    root,start,events,wait,_,_=manager
    counts=root/'claim-counts';counts.write_text('{}')
    (root/'record-acp').touch()
    process=start();wait(started('smbd'))
    wait(lambda _:handoff(root).startswith('ready:'))
    before=json.loads(counts.read_text())
    assert before
    process.terminate()
    assert process.wait(timeout=20)==0
    assert json.loads(counts.read_text())==before
    assert not any(e.get('method')=='diskd.unuseVolume' for e in events())


def test_waiting_on_the_handoff_does_not_spin(manager):
    root,start,events,wait,_,_=manager
    # The probe never answers: the manager waits in starting, where no MaSt
    # read is due, for as long as this test holds it.
    (root/'diskd-probe-hold').touch()
    process=start()
    wait(lambda rows:any(e['role']=='diskd-probe' for e in rows))
    before=manager_cpu_seconds(process);started=time.monotonic()
    while time.monotonic()-started<4:time.sleep(.1)
    # A loop that spins burns about 4 s here; an idle one a few hundredths.
    assert manager_cpu_seconds(process)-before<0.8, runtime_log(root)


def manager_cpu_seconds(process):
    """The manager's CPU time so far, user and system. Linux's ps rounds it to
    whole seconds, too coarse for the bounds here: /proc gives clock ticks.
    macOS's ps prints M:SS.ss."""
    stat=f'/proc/{process.pid}/stat'
    if os.path.exists(stat):
        # The fields after the parenthesised name: utime and stime are the 12th and 13th.
        with open(stat) as file:fields=file.read().rsplit(')',1)[1].split()
        return (int(fields[11])+int(fields[12]))/os.sysconf('SC_CLK_TCK')
    minutes,seconds=subprocess.run(['ps','-o','time=','-p',str(process.pid)],capture_output=True,text=True,
                                   check=True).stdout.strip().split(':')[-2:]
    return int(minutes)*60+float(seconds)


@pytest.mark.parametrize('answers',[True,False],ids=['answers','never-answers'])
def test_a_diskd_that_keeps_dying_waits_before_each_relaunch(manager,answers):
    root,start,events,wait,_,_=manager
    # No data volume, so nothing is left mounted when it dies.
    (root/'diskd-absent').touch()
    (root/'mounts').write_text('');(root/'mounts-after-diskd').write_text('')
    (root/'diskd-lifetime').write_text('1')
    if not answers:(root/'missing-rpc').touch()
    start()
    def starts(rows):return [e['at'] for e in rows if e['role']=='diskd' and e['kind']=='start']
    at=starts(wait(lambda rows:len(starts(rows))>=3,timeout=40))
    # Each life is 1 s. An answer resets the backoff, so a diskd that answers
    # waits 1x TC_STORAGE_RETRY_MS (0.5 s here) every time; one that never
    # answers waits 1x, then 3x. Relaunching at once gave about 1.3 s each.
    step=TIMINGS['TC_STORAGE_RETRY_MS']/1000
    second=1 if answers else 3
    assert at[1]-at[0]>=1+step and at[2]-at[1]>=1+second*step, at
    assert 'diskd: inspect reason=relaunch_wait' in runtime_log(root)


def test_an_owner_exit_with_an_inventory_read_in_flight_does_not_spin(manager):
    root,start,events,wait,_,_=manager
    process=start()
    wait(started('smbd'))
    wait(lambda _:handoff(root).startswith('ready:'))
    hold=root/'mast-hold';hold.touch()
    try:
        count=sum(e['role']=='inventory' and e['kind']=='blocked' for e in events())
        process.send_signal(signal.SIGHUP)  # an inventory read now, held in acp
        wait(lambda rows:sum(e['role']=='inventory' and e['kind']=='blocked' for e in rows)>count)
        # Our diskd dies with its volumes mounted: no launch over them.
        (root/'procs/apple-diskd').unlink()
        wait_log(root,'diskd: inspect reason=residual_mounts')
    finally:hold.unlink()
    before=manager_cpu_seconds(process);started_at=time.monotonic()
    while time.monotonic()-started_at<4:time.sleep(.1)
    # A loop that spins burns about 4 s here; an idle one a few hundredths.
    assert manager_cpu_seconds(process)-before<0.8, runtime_log(root)
    assert ':residual_mounts' in handoff(root)
    assert 'MaSt read stopped by a diskd owner change' in runtime_log(root)


def test_a_conflict_that_clears_asks_the_remaining_diskd_again(manager):
    root,start,events,wait,_,_=manager
    (root/'record-acp').touch()
    process=start()
    smbd=smbd_starts(wait(started('smbd')))[0]['pid']
    wait(lambda _:handoff(root).startswith('ready:'))
    def probes():return sum(e.get('method')=='diskd.getVolumeCounts' for e in events())
    def claims():return sum(e.get('method')=='diskd.useVolume' for e in events())
    before=probes()
    processes(root,'duplicate-diskd','3 1 3 S diskd /sbin/diskd -i lo0 -d local.\n')
    process.send_signal(signal.SIGHUP)
    # Two diskd: ready goes back to starting, so nothing claims meanwhile,
    # not even after a reload asks for a storage pass.
    wait_log(root,'diskd: starting reason=conflict')
    assert handoff(root).startswith('starting:') and handoff(root).endswith(':conflict')
    claimed=claims()
    acted_on_fresh_table(root,process,events,wait)
    assert claims()==claimed
    # Its exit may have deleted our diskd's RPC names (README F16).
    (root/'procs/duplicate-diskd').unlink()
    process.send_signal(signal.SIGHUP)
    wait_log(root,'diskd: starting reason=none')
    wait(lambda _:probes()>before and handoff(root).startswith('ready:') and handoff(root).endswith(':none'),
         timeout=30)
    assert smbd_starts(events())[-1]['pid']==smbd


def test_an_owner_change_during_a_probe_starts_the_next_only_after_the_first_is_reaped(manager):
    root,start,events,wait,_,_=manager
    hold=root/'diskd-probe-hold';hold.touch()
    # The stopped probe outlives TERM, so it still holds the slot for the
    # 10 s grace when the new owner is due its first probe at once.
    (root/'diskd-probe-ignore-term').touch()
    process=start()
    def held():return sum(e['role']=='diskd-probe' and e['kind']=='blocked' for e in events())
    wait(lambda _:held()>=1)
    # Another loopback diskd replaces the one being asked.
    processes(root,'apple-diskd','3 1 3 S diskd /sbin/diskd -i lo0 -d local.\n')
    wait_log(root,'previous readiness probe has not exited; counted as no answer',timeout=30)
    wait(lambda _:held()>=2,timeout=30)
    hold.unlink()
    wait(started('smbd'),timeout=30)
    zombies=[line for line in subprocess.run(['ps','-ax','-o','ppid=,stat='],capture_output=True,text=True,
                                             check=True).stdout.splitlines()
             if line.split()[0]==str(process.pid) and line.split()[1].startswith('Z')]
    assert zombies==[], zombies


def test_a_new_owner_is_classified_only_by_an_audit_after_it_appeared(manager):
    root,start,events,wait,_,_=manager
    (root/'diskd-absent').touch();(root/'record-audit').touch()
    (root/'mounts-after-diskd').write_text((root/'mounts').read_text())
    (root/'mounts').write_text('')
    start()
    wait_log(root,'diskd: starting reason=none')
    rows=events()
    launched=next(i for i,e in enumerate(rows) if e['kind']=='start' and e['role']=='diskd')
    assert any(e['role']=='audit' for e in rows[launched+1:]), rows


def test_a_failing_audit_keeps_an_adopted_owner_ready(manager):
    root,start,events,wait,_,_=manager
    process=start();wait(started('smbd'))
    wait(lambda _:handoff(root).startswith('ready:'))
    # A helper with an empty argv fails every audit from now on; the owner's
    # role was read before, from a row with its PID and start time.
    write_rows(root,'blank-helper',['7 2 2 3 0x80 0 0 - diskd'])
    acted_on_fresh_table(root,process,events,wait)
    assert handoff(root).startswith('ready:') and handoff(root).endswith(':none')
    assert 'diskd: ready reason=observation' not in runtime_log(root)

