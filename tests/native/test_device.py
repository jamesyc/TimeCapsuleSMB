"""Fault injection around the shared ACP reader (common/acp.c): real collector
processes, pipes, and process groups."""
import os
from pathlib import Path
import subprocess

import pytest

from tests.native.build import ROOT, compile_program, instrumentation_flags
from tests.processes import kill_acp_fixture_groups, kill_group


@pytest.fixture(scope='module')
def device_driver(tmp_path_factory):
    work = tmp_path_factory.mktemp('acp-driver')
    native = ROOT / 'build/native/common'
    unit = Path(__file__).parent / 'unit'
    acp = compile_program(work / 'acp', Path(__file__).parent / 'integration/acp_fixture.c')
    flags = ['cc', '-D_GNU_SOURCE', '-Wall', '-Wextra', '-Werror', *instrumentation_flags(),
             '-I', str(native), '-I', str(unit), f'-DTC_ACP_PATH="{acp}"']
    binaries = {}
    for name, extra in [('production', []), ('short', ['-DTC_ACP_TIMEOUT_SECONDS=1'])]:
        obj = work / f'{name}.o'
        subprocess.run([*flags, *extra, '-DTC_TEST_DEVICE_FAULTS', '-include', str(unit / 'device_faults.h'),
                        '-c', str(native / 'acp.c'), '-o', str(obj)], check=True, capture_output=True, timeout=30)
        binaries[name] = compile_program(work / f'test-device-{name}', *flags[1:], *extra,
                                         unit / 'test_device.c', obj)
    return binaries



@pytest.mark.parametrize('scenario', [
    'normal', 'byte_reads', 'pipe', 'fork', 'nonblock', 'read_cloexec', 'write_cloexec',
    'cancel_before_group', 'child_group', 'initial_clock', 'running_clock',
    'select_error', 'select_eintr', 'read_error', 'read_eintr', 'read_eagain', 'wait_eintr',
    'cancel_before_fork', 'cancel_after_fork', 'reap_stuck',
    'deadline_success', 'deadline_timeout', 'deadline_each', 'deadline_skip', 'deadline_edge', 'fork_skip', 'pipe_skip',
    'invalid_request', 'deadline_pump', 'deadline_pump_edge',
])
def test_collector_syscall_failures_and_retries(device_driver, tmp_path, scenario):
    calls = tmp_path / 'calls'
    env = {**os.environ, 'TC_TEST_ACP_CALLS': str(calls)}
    # Only this fault needs deadline expiry before exercising failed reaping.
    if scenario == 'reap_stuck': env['TC_TEST_ACP_MODE'] = 'ignore_term'
    # The production-timeout driver advances its clock through the waits.
    if scenario == 'deadline_timeout': env['TC_TEST_ACP_MODE'] = 'hang'
    # The async driver: syAP answers, syAM hangs until the budget or its
    # own timeout stops it.
    if scenario.startswith('deadline_pump'): env.update(TC_TEST_ACP_MODE='hang', TC_TEST_ACP_KEY='syAM')
    binary = device_driver['short' if scenario == 'reap_stuck' else 'production']
    process = subprocess.Popen([str(binary), scenario], env=env, start_new_session=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        # A bound for a loaded host, not a timing claim: reap_stuck alone takes
        # about 4 s unloaded.
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, (scenario, stdout.decode(), stderr.decode())
    finally:
        # Kill only groups created by this test if a regression interrupted its
        # own cleanup. ACP deliberately belongs to a separate process group.
        kill_acp_fixture_groups(calls)
        kill_group(process.pid)
        process.communicate(timeout=5)


def parent_calls(calls):
    """The keys the fake acp was run for, in order."""
    if not calls.exists():
        return []
    return [line.split()[0] for line in calls.read_text().splitlines() if line.split()[2] == 'parent']


@pytest.mark.parametrize('code', [126, 127, 1, 'signal'])
@pytest.mark.parametrize('scenario', ['exit_stop', 'exit_run'])
def test_a_child_that_cannot_run_acp_stops_an_early_stopping_collection(device_driver, tmp_path, scenario, code):
    # The first key's child exits 126 (setup failed) or 127 (exec failed):
    # with ACP_STOP_EARLY no later key gets a child, without it every key
    # runs. Exit 1 is acp's "not set" answer and stops nothing, and acp
    # killed by a signal fails only its own key.
    calls = tmp_path / 'calls'
    env = {**os.environ, 'TC_TEST_ACP_CALLS': str(calls), 'TC_TEST_ACP_FILE': os.devnull, 'TC_TEST_ACP_KEY': 'syAP',
           **({'TC_TEST_ACP_MODE': 'crash'} if code == 'signal' else
              {'TC_TEST_ACP_MODE': 'file', 'TC_TEST_ACP_EXIT': str(code)})}
    process = subprocess.Popen([str(device_driver['production']), scenario], env=env, start_new_session=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, (scenario, code, stdout.decode(), stderr.decode())
    finally:
        kill_acp_fixture_groups(calls)
        kill_group(process.pid)
        process.communicate(timeout=5)
    stopped = scenario == 'exit_stop' and code in (126, 127)
    assert parent_calls(calls) == (['syAP'] if stopped else ['syAP', 'syAM', 'syNm'])
