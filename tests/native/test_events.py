"""The manager's select-loop wakeups: signals, and the host's disk events."""
import os
import subprocess

import pytest
from tests.native.build import ROOT, compile_modules


@pytest.mark.parametrize("disk_events", [False, True], ids=["signals", "disk-events"])
def test_events_wake_select_once_per_burst(tmp_path, disk_events):
    binary = tmp_path / "events"
    compile_modules(binary, ["native/common/events.c"], flags=("-I", str(ROOT / "build/native")),
                    extra_sources=(ROOT / "tests/native/unit/test_events.c",))
    env = {key: value for key, value in os.environ.items() if key != "TC_TEST_DISK_EVENTS"}
    if disk_events:
        fifo = tmp_path / "disk-events"
        os.mkfifo(fifo)
        env["TC_TEST_DISK_EVENTS"] = str(fifo)
    run = subprocess.run([str(binary)], env=env, capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr
