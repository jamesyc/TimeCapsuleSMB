from pathlib import Path
import subprocess
import pytest
from tests.native.build import ROOT, compile_modules, header_define

@pytest.mark.parametrize('module', ['planner', 'errclass'])
def test_unit_module(tmp_path, module):
    native = ROOT / 'build/native/telemetry'
    output = tmp_path / module
    compile_modules(output, (f'native/telemetry/{module}.c',), flags=('-I', str(native)),
                    extra_sources=(Path(__file__).parent / 'unit' / f'test_{module}.c',))
    subprocess.run([str(output)], check=True, capture_output=True, timeout=5)


def test_line_channel(tmp_path):
    native = ROOT / 'build/native/common'
    output = tmp_path / 'linechan'
    compile_modules(output, ('native/common/linechan.c',), flags=('-I', str(native)),
                    extra_sources=(Path(__file__).parent / 'unit/test_linechan.c',))
    run = subprocess.run([str(output), str(tmp_path / 'short-write')], capture_output=True, text=True, timeout=5)
    assert run.returncode == 0, run.stderr


def run_entropy(tmp_path, mode):
    native = ROOT / 'build/native/telemetry'
    output = tmp_path / 'entropy'
    compile_modules(output, ('native/telemetry/entropy.c', 'native/vendor/sha512.c'),
                    flags=('-I', str(native)), extra_sources=(Path(__file__).parent / 'unit/test_entropy.c',))
    return subprocess.run([str(output), *mode], capture_output=True, text=True, timeout=5)


@pytest.mark.parametrize('mode', [[], ['unseeded']])
def test_entropy_needs_one_descriptor_only_for_its_seed(tmp_path, mode):
    run = run_entropy(tmp_path, mode)
    assert run.returncode == 0, run.stderr


def test_unique_bytes_do_not_repeat_where_the_urandom_seed_does(tmp_path):
    run = run_entropy(tmp_path, ['repeated'])
    assert run.returncode == 0, run.stderr


def test_payload_device_boundary(tmp_path):
    import json
    native = ROOT / 'build/native'
    output = tmp_path / 'payload'
    # acp, the plan builder and the interface table are scripted in
    # test_payload.c; the payload, its heartbeat facts, the planner and the
    # role and mode names are the shipped code.
    compile_modules(output, ('native/telemetry/payload.c', 'native/telemetry/heartbeat_facts.c',
                             'native/telemetry/planner.c', 'native/telemetry/entropy.c',
                             'native/telemetry/errclass.c', 'native/telemetry/health.c', 'native/telemetry/health_json.c',
                             'native/common/plan_names.c', 'native/vendor/sha512.c'),
                    flags=('-I', str(native / 'telemetry'), '-I', str(native / 'common')),
                    extra_sources=(Path(__file__).parent / 'unit/test_payload.c',))
    run = subprocess.run([str(output)], capture_output=True, text=True, timeout=5)
    assert run.returncode == 0, run.stderr
    fresh, cached, worst = (json.loads(line) for line in run.stdout.splitlines() if line)
    assert fresh['schema_version'] == 2 and fresh['agent_version'] == '5'
    # The lane tells the server a native agent sent it; nothing asks for a
    # reply the agent would act on.
    assert fresh['target_lane'] == '6' and 'debug_nonce' not in fresh
    assert fresh['router_id'] == 'serial123' and fresh['mac'] == '80:ea:96:e6:58:68'
    assert fresh['device_name'] == 'Name\n"quoted"' and fresh['router_mode'] == 'unknown'
    assert fresh['links'] == [] and 'plan_error' not in fresh
    assert cached['router_id'] == fresh['router_id'] and cached['plan_age_sec'] == 0
    assert fresh['delivery'] == {'failed': 0, 'since': None,
                                 'classes': {'local_resource': 0, 'acp_unavailable': 0, 'network': 0, 'server': 0}}
    assert cached['delivery']['failed'] == 3 and cached['delivery']['classes']['local_resource'] == 2
    # The worst-case heartbeat (test_payload.c test_worst_case_heartbeat):
    # every escape decodes back to the bytes the device read, and the part
    # before the delivery record stays within TC_PAYLOAD_BASE_MAX.
    assert worst['router_id'] == worst['device_model'] == worst['device_syap'] == worst['device_name'] == '"' * 255
    assert worst['deploy_release_tag'] == '\x01' * 255
    assert worst['reason'] == '\x02' * 25 + '"' * 3 + 'r' * 35
    assert worst['plan_error'] == 'iflist-' + 'x' * 24
    assert worst['plan_stale_sec'] == worst['plan_age_sec'] == 4294967295
    assert worst['iflist_links'] == worst['iflist_addrs'] == 4294967295
    assert worst['uptime_sec'] == 2147483647
    assert worst['links'] == [{'name': '\x01' * 15, 'role': 'isolated', 'families': ['ipv4', 'ipv6']}] * 32
    raw = next(line for line in run.stdout.splitlines() if line.startswith('{') and '"plan_age_sec":4294967295' in line)
    assert raw.encode().index(b',"delivery":') + 2 <= header_define('telemetry/telemetry.h', 'TC_PAYLOAD_BASE_MAX')


def test_heartbeat_uptime_ignores_wall_clock_steps(tmp_path):
    native = ROOT / 'build/native'
    output = tmp_path / 'uptime'
    compile_modules(output, ('native/telemetry/device.c', 'native/common/acp.c', 'native/common/config.c'),
                    flags=('-I', str(native / 'telemetry'), '-I', str(native / 'common')),
                    extra_sources=(Path(__file__).parent / 'unit/test_uptime.c',))
    run = subprocess.run([str(output)], capture_output=True, text=True, timeout=5)
    assert run.returncode == 0, run.stderr
