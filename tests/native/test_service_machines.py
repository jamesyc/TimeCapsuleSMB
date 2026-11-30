"""The manager's pure state machines (build/native/service), each run against
its own C test on a simulated clock: a program's lifecycle (launch gate and
readiness), the audit schedule, and the delivery of published files."""
import subprocess

import pytest

from tests.native.build import ROOT, compile_modules


@pytest.mark.parametrize("module", ["lifecycle", "audit_schedule", "delivery"])
def test_machine(tmp_path, module):
    binary = tmp_path / module
    compile_modules(binary, [f"native/service/{module}.c"], flags=("-I", str(ROOT / "build/native")),
                    extra_sources=(ROOT / f"tests/native/unit/test_{module}.c",))
    subprocess.run([str(binary)], check=True, timeout=5)
