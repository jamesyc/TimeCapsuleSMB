"""Deploy orchestration tests. Native value/extent conversion also runs on NetBSD.

Apple owns the HFS mounts; failed or missing mounts are partial migration, never
proof that their TDB records are orphans. Completed volumes must not be walked.
"""
import copy
from dataclasses import replace
import hashlib
import json
import os
import shlex
from pathlib import Path
import signal
import subprocess
from types import SimpleNamespace

import pytest

from timecapsulesmb.deploy import migration as m
from timecapsulesmb.device.storage import MaStDiscoveryResult, MaStVolume, VolumeClaims
from timecapsulesmb.services import storage as storage_service
from timecapsulesmb.transport import ssh as ssh_transport
from timecapsulesmb.transport.errors import SshCannotForkError, SshCommandTimeout, SshError
from timecapsulesmb.transport.ssh import SshConnection

UUID_A = "11111111-1111-1111-1111-111111111111"
UUID_B = "22222222-2222-2222-2222-222222222222"
KEY_A = "01000000000000000100000000000000"
KEY_B = "02000000000000000100000000000000"
# A disk the legacy database has rows for but that is not attached (not in MaSt).
UUID_C = "33333333-3333-3333-3333-333333333333"
KEY_C = "03000000000000000100000000000000"
NO_OVERSIZED = {"tdb": 0, "appledouble": 0, "folder_forks": 0, "items": []}
NO_SKIPPED = {"name_too_long": 0, "not_found": 0, "malformed": 0, "unsupported": 0, "not_a_file": 0, "items": []}
CONTAINER = "/Volumes/dk2/Users/me/Library/Containers/com.example.app"
PERSONALITY = "com.apple.data-container-personality"


def oversized_item(path=CONTAINER, name=PERSONALITY, size=12979, kind="tdb", reason="size"):
    return {"kind": kind, "reason": reason, "path_hex": os.fsencode(path).hex(),
            "name_hex": os.fsencode(name).hex(), "size": size}


def skipped_item(path="/Volumes/dk2/Music/Song#7A45B.tmp", reason="name_too_long"):
    return {"reason": reason, "path_hex": os.fsencode(path).hex()}


def skipped_block(items=(), **counts):
    return {**NO_SKIPPED, **counts, "items": list(items)}


def fake_inventory():
    """Installer tests inject discovery, while exercising the real action order.
    A test that mocked the deploy's first read of the disks gets its volumes
    again here, and another one the volume it installs on (INSTALL_VOLUME)."""
    first = getattr(storage_service.wait_for_mast_volumes_conn, "return_value", None)
    volumes = first.volumes if isinstance(first, MaStDiscoveryResult) else (INSTALL_VOLUME,)
    return m.MigrationInventory(volumes, [{"path": "/Volumes/dk2/.samba4/private/xattr.tdb"}], [], [], "")


def volume(root, name, uuid):
    return MaStVolume("sd0", name, str(root), name, uuid, True, "hfs")


INSTALL_VOLUME = volume("/Volumes/dk2", "dk2", UUID_A)


@pytest.fixture
def device(tmp_path, monkeypatch):
    volumes = [volume(tmp_path / "disk A", "dk2", UUID_A), volume(tmp_path / "disk B", "dk3", UUID_B)]
    source = Path(volumes[0].volume_root) / ".samba4/private/xattr.tdb"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"legacy metadata")
    Path(volumes[1].volume_root).mkdir()
    config = tmp_path / "old-config"
    config.write_text("FRUIT_METADATA_NETATALK=1\n")
    # rows: the attached volumes each source (uuid, relative) still holds rows
    # for. absent: every source also holds a row of disk C, which is never
    # attached, so retirement waits, as the helper decides it.
    # fail_save_after_drop: receipt paths whose writes fail once rows were
    # dropped. moved: after a drop, inspect finds the database under another
    # canonical path. dev: st_dev that inspect-root reports for a volume root,
    # as Apple's dkN renumbering changes it.
    state = SimpleNamespace(volumes=volumes, source=source, calls=[], mounted={UUID_A, UUID_B}, fail=None,
                            reads=[], native={UUID_A: "old", UUID_B: "old"},
                            kind={UUID_A: "M", UUID_B: "M"}, oversized={}, skipped={}, rows={}, absent=True,
                            dropped=False, fail_save_after_drop=set(), moved=False, dev={}, available={})
    keys = {UUID_A: KEY_A, UUID_B: KEY_B, UUID_C: KEY_C}
    monkeypatch.setattr(m, "read_mast_volumes_conn", lambda _conn: state.volumes)
    monkeypatch.setattr(m, "ensure_volume_root_mounted_conn", lambda _c, root, *_a, **_k: any(v.volume_root == root and v.adisk_uuid in state.mounted for v in state.volumes))

    def read(_conn, path, **_kwargs):
        state.reads.append(path)
        path = config if path == "/mnt/Flash/tcapsulesmb.conf" else Path(path)
        return path.read_bytes() if path.is_file() else b""

    def ssh(_conn, command, *, input_bytes=b"", check=True, **_kwargs):
        if command.startswith("umask") and (state.fail == "save" or (state.fail == "save_after_drop" and state.dropped)
                                            or (state.dropped and any(shlex.quote(path) in command
                                                                      for path in state.fail_save_after_drop))):
            raise RuntimeError("flush failed")
        return subprocess.run(command.replace("/bin/sync", "true"), shell=True, executable="/bin/sh",
                              input=input_bytes, capture_output=True, check=check)

    def native(_conn, args, *, request=b"", **kwargs):
        state.calls.append((args, request, kwargs))
        if args[0] in {"inspect", "inspect-root"}:
            path = Path(args[1]); st = path.stat()
            canonical = path.resolve()
            if args[0] == "inspect" and state.moved and state.dropped:
                canonical = canonical.with_name(canonical.name + ".moved")
            return {"path_hex": os.fsencode(canonical).hex(), "dev": state.dev.get(str(path), st.st_dev), "inode": st.st_ino,
                    "size": st.st_size, "mtime": st.st_mtime_ns // 10**9, "nsec": st.st_mtime_ns % 10**9,
                    "hash": hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.is_file() else "0" * 16}
        lines = request.decode().splitlines()
        roots = [line.split() for line in lines if line.startswith("R ")]
        sources = [line.split() for line in lines if line.startswith("S ")]
        rows = [state.rows.setdefault((words[2], words[3]), {UUID_A, UUID_B}) for words in sources]
        phase = args[1]
        if state.fail == phase or (roots and state.fail == roots[0][1]):
            raise RuntimeError("injected migration failure")
        if phase == "retire":
            covered = [[] for _ in sources]
            for words in (line.split() for line in lines if line.startswith("K ")):
                volume_uuid = next(uuid for uuid, key in keys.items() if key == words[3])
                if volume_uuid not in rows[int(words[1])]:
                    raise RuntimeError("K names a row the database does not hold")
                covered[int(words[1])].append((words[2], volume_uuid))
            # The helper's whole-cohort preflight: any unnamed row anywhere defers.
            deferred = state.absent or any(
                held - {uuid for _kind, uuid in named} for held, named in zip(rows, covered))
            report = {"version": 1, "entries": 0, "oversized": NO_OVERSIZED, "skipped": NO_SKIPPED, "sources": [
                {"index": i, "total": 2, "coverage": [], "retired": 0, "deleted": 0} for i in range(len(sources))]}
            if not deferred:
                # Aliases first, then the file: quarantined whole when an orphaned
                # or kept row remains, deleted otherwise.
                aliases = [line.split() for line in lines if line.startswith("A ")]
                for index, words in enumerate(sources):
                    path = Path(os.fsdecode(bytes.fromhex(words[4])))
                    quarantine = any(kind in {"O", "X"} for kind, _uuid in covered[index])
                    for alias in aliases:
                        if int(alias[1]) == index:
                            Path(os.fsdecode(bytes.fromhex(alias[2]))).unlink()
                    if quarantine:
                        path.rename(next(slot for slot in (Path(f"{path}.orphaned.{n}") for n in range(1, 100))
                                         if not slot.exists()))
                    else:
                        path.unlink()
                    report["sources"][index]["retired"] = 2 if quarantine else 1
            if "D" in lines and deferred:
                verified = {uuid for kind, uuid in covered[0] if kind == "M"}
                if verified:
                    path = Path(os.fsdecode(bytes.fromhex(sources[0][4])))
                    slot = next(Path(f"{path}.orphaned.{n}") for n in range(1, 100) if not Path(f"{path}.orphaned.{n}").exists())
                    slot.write_bytes(path.read_bytes())
                    path.write_bytes(path.read_bytes() + b" dropped")
                    rows[0] -= verified
                    state.dropped = True
                    report["sources"][0]["deleted"] = len(verified)
                    report["backup_hex"] = os.fsencode(slot).hex()
            return report
        key = roots[0][1]
        if phase == "copy" and any(key in held for held in rows):
            state.native[key] = "migrated"
        return {"version": 1, "entries": 3, "oversized": state.oversized.get(key, NO_OVERSIZED),
                "skipped": state.skipped.get(key, NO_SKIPPED), "sources": [
            {"index": i, "total": 2, "retired": 0, "deleted": 0, "available_kib": state.available.get(key),
             "coverage": [[state.kind[key], keys[key]]] if phase == "cleanup" and key in rows[i] else []}
            for i in range(len(sources))]}

    def ssh_text(conn, command, **kwargs):
        # run_ssh returns text; run_ssh_input bytes.
        done = ssh(conn, command, **kwargs)
        return subprocess.CompletedProcess(done.args, done.returncode, done.stdout.decode(), done.stderr.decode())

    monkeypatch.setattr(m, "_read", read)
    monkeypatch.setattr(m, "run_ssh", ssh_text)
    monkeypatch.setattr(m, "run_ssh_input", ssh)
    monkeypatch.setattr(m, "_native", native)
    state.connection = SshConnection("test", "", "")
    state.plan = SimpleNamespace(payload_dir=str(source.parent.parent), apple_mount_wait_seconds=1)
    # One deploy's claims, shared by its inventory and both phases.
    state.claims = VolumeClaims()
    state.inventory = lambda: m.inventory_metadata(state.connection, state.plan, claims=state.claims)
    state.inspect = lambda inv: m.inspect_sources(state.connection, inv)
    state.phase = lambda inv, phase: m.migrate_phase(state.connection, state.plan, inv, phase, claims=state.claims)
    state.scan_calls = lambda: [call for call in state.calls if call[0] in [["multi", "copy"], ["multi", "cleanup"]]]
    return state


def test_detects_incomplete_payload_and_old_decoder_without_an_executable(device):
    inv = device.inventory()
    assert inv.candidates == [{"uuid": UUID_A, "relative": ".samba4/private/xattr.tdb", "path": str(device.source), "mode": "netatalk"}]
    device.inspect(inv)
    assert inv.sources[0]["mode"] == "netatalk"


def test_a_copy_that_runs_again_reports_each_value_once(device):
    # The first run stopped after the first disk, on a database the install
    # then set aside.
    device.oversized[UUID_A] = {"tdb": 1, "appledouble": 0, "folder_forks": 0, "items": [oversized_item()]}
    device.skipped[UUID_A] = {**NO_SKIPPED, "not_found": 2}
    inv = device.inventory()
    device.inspect(inv)
    device.fail = UUID_B
    with pytest.raises(RuntimeError, match="injected"):
        device.phase(inv, "copy")
    device.fail = None
    device.phase(inv, "copy")
    assert (inv.oversized["copy"].tdb, len(inv.oversized["copy"].values)) == (1, 1)
    assert sum(inv.skipped["copy"].counts.values()) == 2


def test_an_internal_disk_the_install_keeps_off_counts_as_not_connected(device):
    # Mounted read-only, its database could not even get a receipt.
    device.volumes[1] = replace(device.volumes[1], builtin=False)
    device.source.parent.chmod(0o555)
    try:
        with pytest.raises(subprocess.CalledProcessError):
            device.inspect(device.inventory())
        inv = m.inventory_metadata(device.connection, device.plan, claims=device.claims, skip_internal=True)
        device.inspect(inv)
        assert "no_legacy_tdb" in device.phase(inv, "copy")
    finally:
        device.source.parent.chmod(0o755)
    assert ([v.partition_device for v in inv.volumes], inv.candidates, inv.payload_dirs) == (["dk3"], [], [])
    assert inv.unavailable == [device.volumes[0].volume_root]
    # The next install that uses the disk finds it.
    assert device.source.read_bytes() == b"legacy metadata"
    assert [c["path"] for c in device.inventory().candidates] == [str(device.source)]
    # An uninstall would not have looked at it either.
    assert not m.uninstall_removes_sources(inv)


def test_no_tdb_never_invokes_native_scanner(device):
    device.source.unlink()
    inv = device.inventory()
    assert not inv.candidates
    assert "no_legacy_tdb" in device.phase(inv, "copy")
    assert not device.calls


def test_a_receipt_left_without_its_database_is_removed(device):
    # A deploy stopped after retire, before migrate_phase removed the receipt.
    receipt = Path(str(device.source) + m.RECEIPT_SUFFIX)
    receipt.write_text("{}")
    device.source.unlink()
    inv = device.inventory()
    assert not inv.candidates and not receipt.exists()
    assert "no_legacy_tdb" in device.phase(inv, "copy")


def test_inventory_keeps_the_receipt_beside_its_database(device):
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    receipt = Path(str(device.source) + m.RECEIPT_SUFFIX)
    assert receipt.is_file()
    device.inventory()
    assert receipt.is_file()


def test_completed_disk_survives_absent_disk_and_native_edits(device):
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv)
    device.phase(inv, "copy"); device.phase(inv, "cleanup")
    receipt = Path(str(device.source) + m.RECEIPT_SUFFIX)
    assert m.decode_receipt(receipt.read_bytes())["completed"].keys() == {UUID_A}
    device.native[UUID_A] = "new native edit"
    device.mounted.add(UUID_B)
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv)
    device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert device.native[UUID_A] == "new native edit"
    assert len(device.scan_calls()) == 2
    assert all(UUID_B.encode() in request for _, request, _ in device.scan_calls())
    assert inv.completed.keys() == {UUID_A, UUID_B}


def test_unresolved_multi_source_cohort_preserves_completed_native_edits(device):
    second = Path(device.volumes[0].volume_root) / "tc-netbsd7/private/xattr.tdb"
    second.parent.mkdir(parents=True)
    second.write_bytes(b"newer legacy metadata")
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv)
    device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert len(inv.sources) == 2
    assert all(Path(source["path"] + m.RECEIPT_SUFFIX).is_file() for source in inv.sources)

    device.native[UUID_A] = "new native edit"
    device.mounted.add(UUID_B)
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv)
    device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert device.native[UUID_A] == "new native edit"
    assert all(f"R {UUID_A} ".encode() not in request for _, request, _ in device.scan_calls())
    assert inv.completed.keys() == {UUID_A, UUID_B}


@pytest.mark.parametrize("failure", ["copy", "cleanup", "save"])
def test_failure_never_saves_unverified_volume(device, failure):
    inv = device.inventory(); device.inspect(inv)
    if failure != "copy":
        device.phase(inv, "copy")
    device.fail = failure
    with pytest.raises(RuntimeError):
        device.phase(inv, "copy" if failure == "copy" else "cleanup")
    saved = m.decode_receipt(Path(str(device.source) + m.RECEIPT_SUFFIX).read_bytes())
    assert saved is not None and not saved["completed"]
    assert device.source.read_bytes() == b"legacy metadata"


def test_first_completed_volume_is_saved_before_next_volume_fails(device):
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    device.fail = UUID_B
    with pytest.raises(RuntimeError):
        device.phase(inv, "cleanup")
    saved = m.decode_receipt(Path(str(device.source) + m.RECEIPT_SUFFIX).read_bytes())
    assert saved["completed"].keys() == {UUID_A}


@pytest.mark.parametrize("change", ["corrupt", "missing", "same_size", "new_source", "new_uuid", "format"])
def test_invalid_completion_rescans(device, change):
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    receipt = Path(str(device.source) + m.RECEIPT_SUFFIX)
    if change == "corrupt": receipt.write_text('{"version":1,')
    elif change == "missing": receipt.unlink()
    elif change == "same_size": device.source.write_bytes(b"changed content")
    elif change == "new_source":
        other = Path(device.volumes[1].volume_root) / ".samba4/private/xattr.tdb"
        other.parent.mkdir(parents=True); other.write_bytes(b"new source")
    elif change == "new_uuid":
        device.volumes[0] = volume(Path(device.volumes[0].volume_root), "dk2", "33333333-3333-3333-3333-333333333333")
        device.mounted.add(device.volumes[0].adisk_uuid)
    else:
        doc = json.loads(receipt.read_bytes()); doc["version"] += 1; receipt.write_text(json.dumps(doc))
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    assert device.scan_calls()


def test_disk_number_reordering_keeps_completion_and_decoder(device):
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    # Apple's dk number and mount pathname are not the volume identity.
    old = Path(device.volumes[0].volume_root); renamed = old.parent / "renumbered dk9"
    old.rename(renamed)
    device.volumes[0] = volume(renamed, "dk9", UUID_A)
    device.source = renamed / ".samba4/private/xattr.tdb"
    device.plan.payload_dir = str(device.source.parent.parent)
    device.calls.clear()
    inv = device.inventory()
    inv.candidates[0]["mode"] = "stream"  # new runtime preference must not reinterpret the old TDB
    device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert inv.sources[0]["mode"] == "netatalk"
    assert not device.scan_calls()


@pytest.mark.parametrize("kind", ["O", "X"])
def test_disk_renumbered_to_a_completed_disks_old_number_waits_until_the_number_is_free(device, kind):
    # v3.2.0-2 telemetry: disk A completed while it was dk4; after a reboot the
    # other disk became dk4. HFS inode numbers repeat across volumes, so walking
    # it matched A's rows to its own files and recorded conflicting coverage.
    # A's orphaned (O) and kept (X) rows stay in the database after the lone
    # source drops its verified rows.
    device.kind[UUID_A] = kind
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert inv.completed.keys() == {UUID_A}
    a_number = int.from_bytes(bytes.fromhex(KEY_A)[:8], "little")

    device.mounted.add(UUID_B)
    device.dev[device.volumes[1].volume_root] = a_number
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    output = device.phase(inv, "cleanup")
    assert not device.scan_calls()
    assert device.native[UUID_B] == "old"
    # Deferred in copy; cleanup then walks only volumes copy walked.
    assert output.count(f"uuid={UUID_B} deferred reason=device_renumbered owner={UUID_A}") == 1
    assert f"phase=copy uuid={UUID_B} deferred" in output
    assert inv.completed.keys() == {UUID_A}
    # The cleanup still ends in retirement, which keeps B's unresolved rows.
    assert any(call[0] == ["multi", "retire"] for call in device.calls)
    assert device.source.exists()

    # Once B's number no longer belongs to A, B is walked and completes.
    device.dev.clear()
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert [request.count(f"R {UUID_B} ".encode()) for _args, request, _kw in device.scan_calls()] == [1, 1]
    assert device.native[UUID_B] == "migrated"
    assert inv.completed.keys() == {UUID_A, UUID_B}


def test_disk_renumbered_to_a_number_whose_rows_were_all_dropped_is_walked(device):
    # The lone source dropped A's verified rows: none of A's rows is left to
    # match B's files, so B's walk is safe and goes ahead.
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert device.dropped and inv.completed[UUID_A]["coverage"] == {m.source_id(inv.sources[0]): []}

    device.mounted.add(UUID_B)
    device.dev[device.volumes[1].volume_root] = int.from_bytes(bytes.fromhex(KEY_A)[:8], "little")
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); output = device.phase(inv, "cleanup")
    assert "deferred" not in output
    assert len(device.scan_calls()) == 2
    assert inv.completed.keys() == {UUID_A, UUID_B}


@pytest.mark.parametrize("uuid", ["", UUID_A])
def test_missing_or_duplicate_uuid_never_skips(device, uuid):
    device.volumes[1] = volume(Path(device.volumes[1].volume_root), "dk3", uuid)
    device.mounted.add(uuid)
    with pytest.raises(RuntimeError, match="UUID"):
        device.inventory()


def test_all_sources_are_sent_in_one_walk_per_volume_per_phase(device):
    second = Path(device.volumes[1].volume_root) / ".samba4/private/xattr.tdb"
    second.parent.mkdir(parents=True); second.write_bytes(b"other database")
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert len(device.scan_calls()) == 4
    assert all(request.count(b"\nS ") == 2 for _, request, _ in device.scan_calls())
    for source in inv.sources:
        saved = m.decode_receipt(Path(source["path"] + m.RECEIPT_SUFFIX).read_bytes())
        assert all(len(entry["coverage"]) == 2 for entry in saved["completed"].values())


def test_known_absent_source_preserves_existing_completion_but_cannot_prove_new_volumes(device):
    second = Path(device.volumes[1].volume_root) / ".samba4/private/xattr.tdb"
    second.parent.mkdir(parents=True); second.write_bytes(b"other database")
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    # Save A only, then its peer source disk disappears on the next deployment.
    device.fail = UUID_B
    with pytest.raises(RuntimeError): device.phase(inv, "cleanup")
    device.fail = None; device.volumes = device.volumes[:1]; device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert UUID_A in inv.completed and not device.scan_calls()
    assert "source_volume_absent" in inv.output[-1]


@pytest.mark.parametrize("text, expected", [("FRUIT_METADATA_NETATALK=1", "netatalk"), ("fruit:metadata = stream", "stream"),
    ("FRUIT_METADATA_NETATALK=$(touch /tmp/do-not-run)", "netatalk"), ("FRUIT_METADATA_NETATALK='false' # old config", "stream")])
def test_legacy_config_is_only_parsed_as_data(text, expected):
    assert m.legacy_mode(text) == expected


def test_native_command_is_one_guarded_attempt_carrying_the_request(monkeypatch):
    """One ssh attempt with no timeout, the request on stdin and the raw
    status; test_native_command_reports_the_signal_that_ended_the_migrator
    runs the command itself."""
    captured = []
    def run(_conn, command, **kwargs):
        captured.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, b'{"version":1}', b"")
    monkeypatch.setattr(m, "run_ssh_input", run)
    assert m._native(
        SshConnection("test", "", ""),
        ["multi", "copy"],
        request=b"request",
        log="/disk/log",
    ) == {"version": 1}
    command, kwargs = captured[0]
    assert len(captured) == 1
    assert shlex.split(command.split(";")[0]) == [
        "/mnt/Memory/tc-xattr-hfs-migrate", "--stall-seconds", "300", "--log", "/disk/log", "multi", "copy"]
    assert kwargs == {
        "input_bytes": b"request",
        "timeout": None,
        "raw_remote_status": True,
    }


def test_native_stall_reports_saved_log_with_bounded_diagnostic_read(monkeypatch):
    monkeypatch.setattr(
        m,
        "run_ssh_input",
        lambda *_a, **_k: subprocess.CompletedProcess([], 75, b"", b""),
    )
    reads = []
    def read_log(*_args, **kwargs):
        reads.append(kwargs)
        return SimpleNamespace(stdout="last progress entries=10000")
    monkeypatch.setattr(m, "run_ssh", read_log)
    with pytest.raises(m.MigrationStalledError, match="last progress entries=10000"):
        m._native(SshConnection("test", "", ""), ["multi", "copy"], log="/disk/log")
    assert reads == [{"check": False, "timeout": 30}]


def test_native_call_survives_a_rejected_login(monkeypatch):
    """A device that refuses a login now and then: the migrator never
    started, so its request is sent again (v3.1.x deploys failed)."""
    from timecapsulesmb.transport import ssh as transport
    attempts = []

    def run(command, **kwargs):
        if "-E" not in command:
            return subprocess.CompletedProcess(command, 0, b"", b"")
        attempts.append(kwargs.get("input"))
        log = Path(command[command.index("-E") + 1])
        if len(attempts) == 1:
            log.write_text("root@device: Permission denied (publickey,password,keyboard-interactive).\n")
            return subprocess.CompletedProcess(command, 255, b"", b"")
        log.write_text('Authenticated to device ([192.0.2.1]:22) using "password".\n')
        return subprocess.CompletedProcess(command, 0, b'{"version":1,"entries":0}', b"")

    monkeypatch.setattr(transport, "_ssh_option_supported", lambda _name: True)
    monkeypatch.setattr(transport, "_local_ssh_macs", lambda: ())
    monkeypatch.setattr(transport, "run_process", run)
    monkeypatch.setattr(transport.time, "sleep", lambda _seconds: None)
    report = m._native(SshConnection("root@device", "pw", ""), ["multi", "cleanup"], request=b"TCMIGRATE1\nE\n")
    assert report == {"version": 1, "entries": 0}
    assert attempts == [b"TCMIGRATE1\nE\n", b"TCMIGRATE1\nE\n"]


@pytest.mark.parametrize(
    "status, stdout, message",
    [
        (4, b'{"version":1}', "exit status 4"),
        (0, b"not json", "invalid JSON"),
    ],
)
def test_native_requires_zero_status_and_valid_json(monkeypatch, status, stdout, message):
    monkeypatch.setattr(
        m,
        "run_ssh_input",
        lambda *_a, **_k: subprocess.CompletedProcess([], status, stdout, b"native diagnostic"),
    )
    with pytest.raises(RuntimeError, match=message):
        m._native(SshConnection("test", "", ""), ["inspect", "/disk/tdb"])


@pytest.mark.parametrize("helper, status, stderr", [
    ("kill -9 $$", 137, "migrator stopped by signal 9\n"),
    ("kill -SEGV $$", 128 + signal.SIGSEGV, f"migrator stopped by signal {signal.SIGSEGV}\n"),
    ("exit 75", 75, ""),
    ("exit 4", 4, ""),
    ('printf \'{"version":1}\'', 0, ""),
])
def test_native_command_reports_the_signal_that_ended_the_migrator(monkeypatch, tmp_path, helper, status, stderr):
    """The remote command, run by a real shell around a helper that ends as
    the migrator might: a signal becomes 128 + N and a named stderr line
    instead of ssh's bare 255; any other status passes through."""
    fake = tmp_path / "helper"
    fake.write_text(f"#!/bin/sh\n{helper}\n")
    fake.chmod(0o755)
    monkeypatch.setattr(m, "RAM_HELPER", str(fake))
    ran = []

    def run(_conn, command, **_kwargs):
        ran.append(subprocess.run(["/bin/sh", "-c", command], capture_output=True))
        return ran[-1]
    monkeypatch.setattr(m, "run_ssh_input", run)
    monkeypatch.setattr(m, "run_ssh", lambda *_a, **_k: SimpleNamespace(stdout=""))
    try:
        m._native(SshConnection("test", "", ""), ["inspect", "/disk/tdb"])
    except (m.MigrationExitError, m.MigrationStalledError):
        pass
    # A shell may report the kill itself first (macOS sh prints "Killed: 9").
    assert ran[0].returncode == status
    assert ran[0].stderr.decode().endswith(stderr) if stderr else ran[0].stderr == b""


@pytest.mark.parametrize("status, signal_number", [(137, 9), (139, 11), (134, 6), (4, None), (128, None), (255, None)])
def test_native_failure_carries_its_exit_status_and_signal(monkeypatch, status, signal_number):
    """255 is ssh's own: it raises every failure before its login, so a 255
    it returns means the connection dropped after the migrator started."""
    monkeypatch.setattr(m, "run_ssh_input",
                        lambda *_a, **_k: subprocess.CompletedProcess([], status, b"", b"migrator stopped"))
    monkeypatch.setattr(m, "run_ssh", lambda *_a, **_k: SimpleNamespace(stdout=""))
    with pytest.raises(m.MigrationExitError, match=f"exit status {status}: migrator stopped") as caught:
        m._native(SshConnection("test", "", ""), ["multi", "copy"], log="/disk/log")
    # 255 is ssh's own failure: the shell around the migrator never reports it.
    assert (caught.value.status, caught.value.signal) == (status, signal_number)
    assert caught.value.connection_lost is (status == 255)


def test_native_command_still_passes_the_request_to_the_migrator(monkeypatch, tmp_path):
    """The shell around the migrator must hand it ssh's stdin untouched: the
    request goes in there and the report comes back on stdout."""
    fake = tmp_path / "helper"
    fake.write_text("#!/bin/sh\ncat\n")
    fake.chmod(0o755)
    monkeypatch.setattr(m, "RAM_HELPER", str(fake))
    request = json.dumps({"version": 1, "request": "TCMIGRATE1\n" + "R x\n" * 2000}).encode()

    def run(_conn, command, *, input_bytes=b"", **_kwargs):
        return subprocess.run(["/bin/sh", "-c", command], input=input_bytes, capture_output=True)
    monkeypatch.setattr(m, "run_ssh_input", run)
    assert m._native(SshConnection("test", "", ""), ["multi", "copy"], request=request) == json.loads(request)


@pytest.mark.parametrize("status, error", [(5, m.MigrationMemoryError), (4, m.MigrationExitError)])
def test_only_the_memory_status_says_the_migrator_changed_nothing(monkeypatch, status, error):
    """5 is the migrator's TC_MEMORY_EXIT: the records did not fit in the
    device's free memory, found before any write. Deploy installs without
    migrating on that one status and fails on any other."""
    monkeypatch.setattr(m, "run_ssh_input",
                        lambda *_a, **_k: subprocess.CompletedProcess([], status, b"", b"not enough memory"))
    monkeypatch.setattr(m, "run_ssh", lambda *_a, **_k: SimpleNamespace(stdout=""))
    with pytest.raises(m.MigrationExitError) as caught:
        m._native(SshConnection("test", "", ""), ["multi", "copy"], log="/disk/log")
    assert type(caught.value) is error
    assert (caught.value.status, caught.value.signal, caught.value.connection_lost) == (status, None, False)


LOG_WITH_REFUSALS = (
    "source db=1/2 uuid=11111111-1111-1111-1111-111111111111 path=/Volumes/dk2/a: b/xattr.tdb\n"
    "memory records=300000 need_kib=6152 available_kib=150000\n"
    "source db=2/2 uuid=22222222-2222-2222-2222-222222222222 path=/Volumes/dk3/xattr.tdb\n"
    "memory records=7000000 need_kib=143554 available_kib=143000\n"
    "not enough memory for the records of /Volumes/dk2/a: b/xattr.tdb: 7000000 records need 143554 KiB, "
    "143000 KiB available\n"
    "unable to enumerate TDB records: Cannot allocate memory\n"
)


@pytest.mark.parametrize("log, figures", [
    # The deploy log holds the migrator's stderr; the last refusal counts.
    (LOG_WITH_REFUSALS, (7_000_000, 143_554, 143_000)),
    # NetBSD 4's allocator refused, past its data limit.
    ("not enough memory for the records of /x.tdb: 3000000 records need 61523 KiB, 120000 KiB available, "
     "and the allocation failed\n", (3_000_000, 61_523, 120_000)),
    # A coverage allocation that failed has no refusal line.
    ("multi migration failed phase=copy error=Cannot allocate memory\n", (None, None, None)),
])
def test_the_memory_error_carries_the_migrators_figures(monkeypatch, log, figures):
    monkeypatch.setattr(m, "run_ssh_input", lambda *_a, **_k: subprocess.CompletedProcess([], 5, b"", b""))
    monkeypatch.setattr(m, "run_ssh", lambda *_a, **_k: SimpleNamespace(stdout=log))
    with pytest.raises(m.MigrationMemoryError) as caught:
        m._native(SshConnection("test", "", ""), ["multi", "copy"], log="/disk/log")
    assert (caught.value.records, caught.value.need_kib, caught.value.available_kib) == figures


DAMAGED_LOG = (
    "phase=copy sources=1 stall_seconds=300\n"
    "tdb(/Volumes/dk2/.samba4/private/xattr.tdb): tdb_rec_read bad magic 0x0 at offset=8712\n"
    "unable to enumerate TDB records: NT_STATUS_INTERNAL_DB_CORRUPTION\n"
    "multi migration failed phase=copy error=No such file or directory\n"
)


@pytest.mark.parametrize("status, stderr, log, reason", [
    (5, b"", LOG_WITH_REFUSALS, "insufficient_memory"),
    *[(128 + number, b"migrator stopped by signal", "", "crashed") for number in (4, 6, 8, 10, 11)],
    (4, b"", DAMAGED_LOG, "database_damaged"),
    # inspect has no log: what it prints comes back itself.
    (4, DAMAGED_LOG.encode(), "", "database_damaged"),
    # Something else ended it, or its connection dropped.
    (137, b"migrator stopped by signal 9", "", None),
    (143, b"migrator stopped by signal 15", "", None),
    (255, b"", "", None),
    # TDB could not open the database: inspect says which, and that a
    # read-write open, which repairs an interrupted write, did not help.
    (3, b"read-only open failed path=/Volumes/dk2/.samba4/private/xattr.tdb; read-write open failed too\n", "",
     "database_damaged"),
    # It exits so for a path that is gone too, and that open may have helped.
    (3, b"", "", None),
    (3, b"read-only open failed path=/Volumes/dk2/x.tdb; read-write open replayed any interrupted transaction\n", "", None),
    # A walk that failed on a file, and a file whose name spells the damage.
    (4, b"", "multi migration failed phase=copy error=Input/output error path=/Volumes/dk2/a\n", None),
    (4, b"", "readdir failed path=/Volumes/dk2/unable to enumerate TDB records: NT_STATUS_INTERNAL_DB_CORRUPTION "
             "error=Input/output error\n", None),
])
def test_only_a_failure_that_would_repeat_sets_the_databases_aside(monkeypatch, status, stderr, log, reason):
    monkeypatch.setattr(m, "run_ssh_input", lambda *_a, **_k: subprocess.CompletedProcess([], status, b"", stderr))
    monkeypatch.setattr(m, "run_ssh", lambda *_a, **_k: SimpleNamespace(stdout=log))
    with pytest.raises(m.MigrationExitError) as caught:
        m._native(SshConnection("test", "", ""), ["multi", "copy"], log="/disk/log")
    assert m.set_aside_reason(caught.value) == reason


OPENED = "source db={0}/3 uuid=" + UUID_A + " path=/Volumes/dk2/{0}.tdb mtime=5.000000000 decoder=stream\n"
READ = "source db={0} keys=12 bytes=8192 collected\n"


@pytest.mark.parametrize("log, failed", [
    (OPENED.format(1), 0),
    (OPENED.format(1) + READ.format(1) + OPENED.format(2) + "memory records=9 need_kib=1 available_kib=0\n", 1),
    # The run for the volume before this one, in the same log, read them all.
    ("".join(OPENED.format(n) + READ.format(n) for n in (1, 2, 3)) + OPENED.format(1), 0),
    # Every database was read: the walk crashed.
    ("".join(OPENED.format(n) + READ.format(n) for n in (1, 2, 3)) + "entries=42\n", None),
    # Nothing was opened, or the log could not be read.
    ("phase=copy sources=3 stall_seconds=300\n", None), ("unavailable", None),
    # Not one of the databases it was given, and a file named like the line.
    (OPENED.format(4), None), ("readdir failed path=/a/source db=1/3 uuid=x error=Input/output error\n", None),
])
def test_the_log_names_the_database_the_migrator_was_reading(log, failed):
    inventory = m.MigrationInventory((), [], [], [], "")
    inventory.sources = [{"path": f"/Volumes/dk2/{n}.tdb"} for n in (1, 2, 3)]
    found = m.source_being_read(inventory, m.MigrationExitError("failed", 139, log))
    assert found is (None if failed is None else inventory.sources[failed])


@pytest.mark.parametrize("error", [
    m.MigrationStalledError("no progress"), SshCommandTimeout("Timed out"),
    RuntimeError("Invalid migration response"), KeyboardInterrupt(),
])
def test_a_failure_without_an_exit_status_never_sets_the_databases_aside(error):
    assert m.set_aside_reason(error) is None


def test_a_migrator_the_device_could_not_start_says_so(monkeypatch):
    """The shell around it exits before the migrator runs: that says nothing
    about the database, and its own guidance names the device's shortage."""
    monkeypatch.setattr(ssh_transport, "_run_ssh", lambda *_a, **_k: subprocess.CompletedProcess([], 2, b"", b"sh: Cannot fork\n"))
    with pytest.raises(SshCannotForkError):
        m._native(SshConnection("test", "", ""), ["multi", "copy"], log="/disk/log")


class TestSetDatabasesAside:
    """set_databases_aside runs a real sh on real files: one volume with the
    database, whose folder names hold spaces and quotes."""

    PLAN = SimpleNamespace(apple_mount_wait_seconds=1)

    @pytest.fixture
    def disk(self, tmp_path, monkeypatch):
        root = tmp_path / "James's disk"
        database = root / ".samba4/private/xattr.tdb"
        database.parent.mkdir(parents=True)
        database.write_bytes(b"legacy metadata")
        Path(f"{database}{m.RECEIPT_SUFFIX}").write_text("{}")
        state = SimpleNamespace(root=root, database=database, mounted=True, commands=[],
                                volumes=(volume(root, "dk2", UUID_A),))
        monkeypatch.setattr(m, "ensure_volume_root_mounted_conn", lambda *_a, **_k: state.mounted)

        def ssh(_conn, command, *, check=True, **_kwargs):
            state.commands.append(command)
            result = subprocess.run(["/bin/sh", "-c", command.replace("/bin/sync", "true")],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if check and result.returncode:
                raise SshError(result.stdout)
            return result

        monkeypatch.setattr(m, "run_ssh", ssh)
        return state

    def inventory(self, disk, *paths, sources=()):
        inventory = m.MigrationInventory(
            disk.volumes, [{"path": str(path)} for path in paths or (disk.database,)], [], [], "")
        inventory.sources = [{"path": str(path), "aliases": [str(alias) for alias in aliases], "mtime": 1, "nsec": 0,
                              "uuid": UUID_A, "relative": str(path)} for path, aliases in sources]
        return inventory

    def set_aside(self, inventory, **kwargs):
        return m.set_databases_aside(SshConnection("test", "", ""), self.PLAN, inventory, claims=None, **kwargs)

    def test_the_database_keeps_its_bytes_under_the_first_free_quarantine_name(self, disk):
        folder = disk.database.parent
        for taken in (1, 2, 4):
            (folder / f"xattr.tdb.orphaned.{taken}").write_text(f"earlier {taken}")
        inventory = self.inventory(disk)
        assert self.set_aside(inventory) == [f"{disk.database}.orphaned.3"]
        assert (folder / "xattr.tdb.orphaned.3").read_bytes() == b"legacy metadata"
        # An earlier quarantine is never replaced, and the receipt, which
        # describes a database that is gone, does not stay.
        assert sorted(path.name for path in folder.iterdir()) == [f"xattr.tdb.orphaned.{n}" for n in (1, 2, 3, 4)]
        assert (folder / "xattr.tdb.orphaned.2").read_text() == "earlier 2"
        # Nothing is left for a later phase of this deploy to migrate.
        assert (inventory.candidates, inventory.sources) == ([], [])

    def test_every_database_is_set_aside_and_one_found_twice_is_renamed_once(self, disk):
        other = disk.root / "samba4/private/xattr.tdb"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"another")
        # A symlinked folder and a symlinked file spell the first database again.
        (disk.root / "tc-old").symlink_to(disk.root / ".samba4")
        spelled = disk.root / "tc-old/private/xattr.tdb"
        link = disk.root / "link/xattr.tdb"
        link.parent.mkdir()
        link.symlink_to(disk.database)
        inventory = self.inventory(disk, spelled, other, link, sources=[(disk.database, [spelled, link])])
        kept = self.set_aside(inventory)
        assert kept == [f"{disk.database}.orphaned.1", f"{link}.orphaned.1", f"{other}.orphaned.1"]
        assert (disk.database.parent / "xattr.tdb.orphaned.1").read_bytes() == b"legacy metadata"
        assert Path(kept[2]).read_bytes() == b"another"
        assert not any(path.is_symlink() or path.exists() for path in (disk.database, other, link))

    @pytest.mark.parametrize("failed, renamed", [("oldest", ["oldest"]), ("middle", ["oldest", "middle"]),
                                                 ("newest", ["oldest", "middle", "newest"])])
    def test_a_database_that_failed_takes_the_older_ones_along_and_leaves_the_newer(self, disk, failed, renamed):
        """The newest database wins a file's value, so an older one is of no
        use without the one that had replaced its values."""
        names = {"newest": (9, 0), "oldest": (5, 1), "middle": (5, 2)}
        sources, spelled = {}, {}
        for name, (mtime, nsec) in names.items():
            path = disk.root / name / "xattr.tdb"
            path.parent.mkdir()
            path.write_bytes(name.encode())
            spelled[name] = disk.root / f"{name}-link"
            spelled[name].symlink_to(path)
            sources[name] = {"path": str(path), "aliases": [str(spelled[name])], "uuid": UUID_A,
                             "relative": f"{name}/xattr.tdb", "mtime": mtime, "nsec": nsec}
        inventory = m.MigrationInventory(disk.volumes, [{"path": str(path)} for path in spelled.values()], [], [], "")
        inventory.sources = list(sources.values())
        kept = self.set_aside(inventory, failed=sources[failed])
        assert {Path(path).read_bytes().decode() for path in kept if Path(path).is_file()} == set(renamed)
        left = [name for name in names if name not in renamed]
        assert [name for name in names if Path(sources[name]["path"]).exists()] == left
        # What is left is read again before anything migrates it.
        assert inventory.candidates == [{"path": str(spelled[name])} for name in left]
        assert inventory.sources == []

    @pytest.mark.parametrize("inspected", [("newest", "oldest", "middle"), ("newest",), ()])
    def test_an_interruption_never_leaves_an_older_database_alone(self, disk, inspected):
        """The next deploy migrates what is left. The newest says what is
        right, and one that cannot be read has them all renamed again."""
        times = {"newest": 9, "oldest": 5, "middle": 7}
        paths = {name: disk.root / name / "xattr.tdb" for name in times}
        for path in paths.values():
            path.parent.mkdir()
            path.write_bytes(b"")
        inventory = self.inventory(disk, *paths.values(), sources=[(paths[name], ()) for name in inspected])
        for name, source in zip(inspected, inventory.sources):
            source["mtime"] = times[name]
        renamed = [Path(path).parent.name for path in self.set_aside(inventory)]
        # Without all of them read, the first one that was not is what failed.
        last = "newest" if len(inspected) == 3 else [name for name in times if name not in inspected][0]
        assert sorted(renamed) == sorted(times) and renamed[-1] == last
        if len(inspected) == 3:
            assert renamed == ["oldest", "middle", "newest"]

    def test_running_it_again_after_an_interruption_changes_nothing_more(self, disk):
        other = disk.root / "samba4/private/xattr.tdb"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"another")
        self.set_aside(self.inventory(disk))
        assert self.set_aside(self.inventory(disk, disk.database, other)) == [f"{other}.orphaned.1"]
        assert [path.name for path in disk.database.parent.iterdir()] == ["xattr.tdb.orphaned.1"]

    def test_a_volume_that_is_not_mounted_is_not_taken_for_a_database_that_is_gone(self, disk):
        disk.mounted = False
        inventory = self.inventory(disk)
        with pytest.raises(RuntimeError, match="is not mounted"):
            self.set_aside(inventory)
        assert disk.commands == []
        # Apple unmounted it after that check: the folder is gone too.
        disk.mounted = True
        disk.database.parent.rename(disk.root / "elsewhere")
        with pytest.raises(SshError, match="is not there"):
            self.set_aside(inventory)
        assert inventory.candidates

    @pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a read-only folder")
    def test_a_rename_the_disk_refuses_raises_and_leaves_the_database(self, disk):
        inventory = self.inventory(disk)
        disk.database.parent.chmod(0o555)
        try:
            with pytest.raises(SshError, match="Permission denied"):
                self.set_aside(inventory)
        finally:
            disk.database.parent.chmod(0o755)
        assert disk.database.read_bytes() == b"legacy metadata"
        assert Path(f"{disk.database}{m.RECEIPT_SUFFIX}").exists()
        assert inventory.candidates


@pytest.mark.parametrize("absent_source", [False, True])
def test_a_finished_disk_stays_finished_when_an_older_database_is_set_aside(device, absent_source):
    """A deploy finished disk A, and a later one cannot read the older
    database: walking A again takes hours, and would put back the values of the
    one that is left over what changed on A since."""
    os.utime(device.source, (100, 100))
    newer = Path(device.volumes[0].volume_root) / "tc-netbsd7/private/xattr.tdb"
    newer.parent.mkdir(parents=True)
    newer.write_bytes(b"newer legacy metadata")
    if absent_source:
        # A third one, on disk B, which is not connected later.
        third = Path(device.volumes[1].volume_root) / ".samba4/private/xattr.tdb"
        third.parent.mkdir(parents=True)
        third.write_bytes(b"other database")
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    device.fail = UUID_B
    with pytest.raises(RuntimeError):
        device.phase(inv, "cleanup")
    device.fail = None
    if absent_source:
        device.volumes = device.volumes[:1]
    inv = device.inventory(); device.inspect(inv)
    [oldest] = [source for source in inv.sources if source["path"] == str(device.source)]
    kept = m.set_databases_aside(device.connection, device.plan, inv, claims=device.claims, failed=oldest)
    assert kept == [f"{device.source}.orphaned.1"]
    device.native[UUID_A] = "new native edit"
    device.calls.clear()
    device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert device.native[UUID_A] == "new native edit"
    assert all(f"R {UUID_A} ".encode() not in request for _, request, _ in device.scan_calls())
    assert inv.completed.keys() == ({UUID_A} if absent_source else {UUID_A, UUID_B})
    assert len(inv.cohort) == (2 if absent_source else 1)


@pytest.mark.parametrize("after", ["inventory", "inspect", "copy", "cleanup"])
def test_a_database_set_aside_at_any_point_is_migrated_by_no_later_step_or_deploy(device, after):
    """What the install does with a database the migrator cannot use: its
    later phases and the next install, which starts with the same inventory,
    find nothing to migrate, whether this install finishes or not."""
    inv = device.inventory()
    if after != "inventory":
        device.inspect(inv)
    if after in ("copy", "cleanup"):
        device.phase(inv, "copy")
    if after == "cleanup":
        device.fail = "retire"
        with pytest.raises(RuntimeError):
            device.phase(inv, "cleanup")
        device.fail = None
    kept = m.set_databases_aside(device.connection, device.plan, inv, claims=device.claims)
    assert [Path(path).read_bytes() for path in kept] == [b"legacy metadata"]
    assert [path.name for path in device.source.parent.iterdir()] == ["xattr.tdb.orphaned.1"]
    device.calls.clear()
    assert "no_legacy_tdb" in device.phase(inv, "cleanup")
    again = device.inventory()
    assert again.candidates == []
    # Its folder is still a payload the next install cleans and installs into.
    assert again.payload_dirs == inv.payload_dirs
    assert device.calls == []


def test_a_receipt_is_read_whole_in_time_for_its_size(monkeypatch, tmp_path):
    """A receipt lists a key per legacy row, so its size follows the rows the
    migrator could hold, not a byte count: it is read whole, with a time limit
    that grows with it. The other documents deploy reads stay bounded."""
    timeouts: list[int] = []

    def ssh(_conn, command, *, input_bytes=b"", check=True, timeout=120, **_kwargs):
        timeouts.append(timeout)
        return subprocess.run(["/bin/sh", "-c", command], input=input_bytes, capture_output=True, check=check)

    monkeypatch.setattr(m, "run_ssh", lambda conn, command, **kwargs: subprocess.run(
        ["/bin/sh", "-c", command], capture_output=True, text=True, check=kwargs.get("check", True)))
    monkeypatch.setattr(m, "run_ssh_input", ssh)
    connection = SshConnection("test", "", "")
    small, large = tmp_path / "small.json", tmp_path / "large.json"
    small.write_bytes(b"x" * 300_000)
    with large.open("wb") as sparse:
        sparse.truncate(8 * 1024 * 1024)
    assert m._read_receipt(connection, str(small)) == small.read_bytes()
    assert timeouts[-1] == 120
    assert m._read_receipt(connection, str(large)) == large.read_bytes()
    # 8 MiB at the half MiB a second the limit allows.
    assert timeouts[-1] == 120 + 16
    timeouts.clear()
    assert m._read_receipt(connection, str(tmp_path / "missing")) == b""
    assert timeouts == []
    assert 65536 <= len(m._read(connection, str(small))) < 300_000


def test_a_receipt_without_a_readable_size_is_logged_and_walked_again(device, monkeypatch):
    """A receipt that is there but whose size ls does not give is read as no
    receipt, so the volumes are walked again, and the deploy log says why."""
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert set(inv.completed) == {UUID_A, UUID_B}
    plain = m.run_ssh

    def odd_ls(conn, command, **kwargs):
        if "/bin/ls -ln" in command:
            return subprocess.CompletedProcess(command, 0, "?\n", "")
        return plain(conn, command, **kwargs)

    monkeypatch.setattr(m, "run_ssh", odd_ls)
    device.calls.clear()
    later = device.inventory(); device.inspect(later)
    receipt = str(device.source) + m.RECEIPT_SUFFIX
    assert later.completed == {} and f"receipt_unreadable path={receipt}" in later.output


def test_a_receipt_is_written_in_time_for_its_size(device, monkeypatch):
    """Each copy of a receipt, beside every source path and alias, gets the
    time its size needs: about 2 MiB/s reach the devices' disks."""
    inv = device.inventory(); device.inspect(inv)
    keys = [f"{index:032x}" for index in range(100_000)]
    inv.completed[UUID_A] = {"coverage": {m.source_id(inv.sources[0]): [["M", key] for key in keys]},
                             "completed_at": 1, "entries": len(keys)}
    written: list[tuple[int, int]] = []
    plain = m.run_ssh_input

    def run(connection, command, *, input_bytes=b"", **kwargs):
        if command.startswith("umask"):
            written.append((len(input_bytes), kwargs["timeout"]))
        return plain(connection, command, input_bytes=input_bytes, **kwargs)

    monkeypatch.setattr(m, "run_ssh_input", run)
    m.save_progress(device.connection, inv)
    assert written and all(timeout == m.receipt_timeout(size) for size, timeout in written)
    assert all(size > 4_000_000 and timeout > 120 for size, timeout in written)


KEY_X = "04000000000000000100000000000000"


def saved_receipt(device) -> dict:
    """A receipt deploy's own writer saved, recording one of each coverage kind.

    Built without a retire step, so its format does not depend on whether
    retirement dropped any rows."""
    inv = device.inventory(); device.inspect(inv)
    inv.completed[UUID_A] = {"coverage": {m.source_id(inv.sources[0]): [["M", KEY_A], ["O", KEY_B], ["X", KEY_X]]},
                             "completed_at": 1, "entries": 3}
    m.save_progress(device.connection, inv)
    return json.loads(Path(str(device.source) + m.RECEIPT_SUFFIX).read_bytes())


def records_of(doc: dict) -> list:
    return next(iter(doc["completed"][UUID_A]["coverage"].values()))


@pytest.mark.parametrize("change", ["repeated_key", "key_repeated_as_another_kind", "unknown_source"])
def test_rejects_unknown_duplicate_and_excess_key_coverage(device, change):
    doc = saved_receipt(device)
    assert m.decode_receipt(json.dumps(doc).encode()) is not None
    bad = copy.deepcopy(doc)
    if change == "repeated_key": records_of(bad).append(["M", KEY_A])
    elif change == "key_repeated_as_another_kind": records_of(bad).append(["O", KEY_A])
    else: bad["completed"][UUID_A]["coverage"]["unknown"] = []
    assert m.decode_receipt(json.dumps(bad).encode()) is None


@pytest.mark.parametrize("change", ["version", "entries", "count", "index", "total", "retired", "coverage",
                                    "coverage_kind", "oversized_missing", "oversized_negative", "oversized_type",
                                    "oversized_more_items_than_counted", "oversized_over_limit", "oversized_path_hex",
                                    "oversized_name_hex", "oversized_kind", "oversized_fits_natively",
                                    "oversized_reason", "oversized_folder_forks_missing",
                                    "oversized_folder_forks_over_count", "oversized_empty_folder_fork",
                                    "skipped_missing", "skipped_reason_missing", "skipped_negative", "skipped_type",
                                    "skipped_more_items_than_counted", "skipped_more_items_than_their_reason",
                                    "skipped_over_limit", "skipped_over_reason_limit", "skipped_item_reason", "skipped_path_hex", "skipped_item_type",
                                    "deleted_missing", "deleted_type", "deleted_negative", "deleted_without_d",
                                    "backup_without_deleted"])
def test_native_report_validation_rejects_status_and_schema_mismatches(device, change):
    inv = device.inventory(); device.inspect(inv)
    report = {
        "version": 1,
        "entries": 1,
        "oversized": {"tdb": 1, "appledouble": 0, "folder_forks": 0, "items": [oversized_item()]},
        "skipped": skipped_block([skipped_item(), skipped_item("/Volumes/dk2/._x", "malformed")],
                                 name_too_long=1, malformed=1),
        "sources": [{"index": 0, "total": 1, "retired": 0, "deleted": 0, "coverage": [["M", KEY_A]]}],
    }
    m.validate_native_report(copy.deepcopy(report), inv)
    item = report["oversized"]["items"][0]
    skipped = report["skipped"]
    if change == "version": report["version"] = True
    elif change == "entries": report["entries"] = True
    elif change == "count": report["sources"] = []
    elif change == "index": report["sources"][0]["index"] = 1
    elif change == "total": report["sources"][0]["total"] = 0
    elif change == "retired": report["sources"][0]["retired"] = 3
    elif change == "coverage": report["sources"][0]["coverage"] = [["M", "bad"]]
    elif change == "coverage_kind": report["sources"][0]["coverage"] = [["Z", KEY_A]]
    elif change == "oversized_missing": del report["oversized"]
    elif change == "oversized_negative": report["oversized"]["appledouble"] = -1
    elif change == "oversized_type": report["oversized"]["tdb"] = True
    elif change == "oversized_more_items_than_counted": report["oversized"]["tdb"] = 0
    elif change == "oversized_over_limit":
        report["oversized"] = {"tdb": 51, "appledouble": 0, "folder_forks": 0, "items": [oversized_item()] * 51}
    elif change == "oversized_path_hex": item["path_hex"] = "not hex"
    elif change == "oversized_name_hex": item["name_hex"] = ""
    elif change == "oversized_kind": item["kind"] = "sidecar"
    elif change == "oversized_reason": item["reason"] = "unknown"
    elif change == "oversized_folder_forks_missing": del report["oversized"]["folder_forks"]
    elif change == "oversized_folder_forks_over_count": report["oversized"]["folder_forks"] = 2
    elif change == "oversized_empty_folder_fork": item.update(reason="folder_fork", size=0)
    elif change == "oversized_fits_natively": item["size"] = m.NATIVE_XATTR_LIMIT
    elif change == "skipped_missing": del report["skipped"]
    elif change == "skipped_reason_missing": del skipped["not_a_file"]
    elif change == "skipped_negative": skipped["not_found"] = -1
    elif change == "skipped_type": skipped["unsupported"] = True
    elif change == "skipped_more_items_than_counted": skipped.update(name_too_long=0, malformed=0)
    # The total covers both items, but no malformed entry was counted.
    elif change == "skipped_more_items_than_their_reason": skipped.update(name_too_long=2, malformed=0)
    elif change == "skipped_over_limit":
        skipped.update(**dict.fromkeys(m.SKIP_REASONS, 11),
                       items=[skipped_item(reason=reason) for reason in m.SKIP_REASONS for _ in range(10)] * 2)
    # The native report lists at most SKIPPED_EXAMPLES paths per reason.
    elif change == "skipped_over_reason_limit":
        skipped.update(not_found=11, items=[skipped_item(reason="not_found")] * 11)
    elif change == "skipped_item_reason": skipped["items"][0]["reason"] = "vanished"
    elif change == "skipped_path_hex": skipped["items"][0]["path_hex"] = "not hex"
    elif change == "skipped_item_type": skipped["items"][0] = "/Volumes/dk2/a"
    elif change == "deleted_missing": del report["sources"][0]["deleted"]
    elif change == "deleted_type": report["sources"][0]["deleted"] = True
    elif change == "deleted_negative": report["sources"][0]["deleted"] = -1
    elif change == "deleted_without_d": report.update(backup_hex="2f78"); report["sources"][0]["deleted"] = 1
    elif change == "backup_without_deleted": report["backup_hex"] = "2f78"
    else: raise AssertionError(change)
    with pytest.raises(RuntimeError, match="Invalid migration"):
        m.validate_native_report(report, inv)


@pytest.mark.parametrize("available", [-1, "9000", True, 1.5])
def test_a_reported_budget_must_be_a_count_of_kib(device, available):
    inv = device.inventory(); device.inspect(inv)
    report = {"version": 1, "entries": 1, "oversized": NO_OVERSIZED, "skipped": NO_SKIPPED,
              "sources": [{"index": 0, "total": 1, "retired": 0, "deleted": 0, "coverage": []}]}
    # Missing (an older migrator) or null (a kernel that does not say) is fine.
    m.validate_native_report(copy.deepcopy(report), inv)
    report["sources"][0]["available_kib"] = None
    m.validate_native_report(copy.deepcopy(report), inv)
    report["sources"][0]["available_kib"] = available
    with pytest.raises(RuntimeError, match="Invalid migration"):
        m.validate_native_report(report, inv)


def test_a_phase_keeps_the_most_rows_and_the_least_memory_its_runs_saw(device):
    """Each volume's run reports its sources' rows and the memory it could
    take; deploy records the closest the phase came to the limit."""
    device.available = {UUID_A: 9000, UUID_B: 7000}
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    figures = inv.memory["copy"]
    rows = sum(2 for _source in inv.sources)
    assert (figures.records, figures.available_kib) == (rows, 7000)
    assert figures.need_kib == rows * 21 // 1024
    # Without a figure from the kernel there is none to keep.
    device.available = {}
    later = device.inventory(); device.inspect(later); device.phase(later, "copy")
    assert later.memory["copy"].available_kib is None and later.memory["copy"].records == rows


def drop_report(deleted=1, retired=0, backup="/x.orphaned.1"):
    report = {"version": 1, "entries": 0, "oversized": NO_OVERSIZED, "skipped": NO_SKIPPED,
              "sources": [{"index": 0, "total": 3, "retired": retired, "deleted": deleted, "coverage": [["O", KEY_B]]}]}
    if backup is not None:
        report["backup_hex"] = os.fsencode(backup).hex()
    return report


@pytest.mark.parametrize("report, verified", [
    (drop_report(), 1),                                  # deferred: every verified row named was dropped
    (drop_report(deleted=0, backup=None), 0),            # deferred with nothing verified: no copy either
    (drop_report(deleted=0, retired=2, backup=None), 1),  # not deferred: whole-file retirement drops none
])
def test_native_report_accepts_dropped_rows_only_as_requested(device, report, verified):
    inv = device.inventory(); device.inspect(inv)
    m.validate_native_report(report, inv, verified_rows=verified)


@pytest.mark.parametrize("report, verified", [
    (drop_report(deleted=1), 2),                          # fewer rows dropped than were verified
    (drop_report(deleted=0, backup=None), 1),             # a deferred retire that kept verified rows
    (drop_report(deleted=1, retired=2), 1),               # retired and dropped at once
    (drop_report(deleted=1, backup=None), 1),             # dropped rows without their copy
    (drop_report(deleted=0), 0),                          # a copy without dropped rows
    (drop_report(backup="not hex"), 1),
])
def test_native_report_rejects_dropped_rows_that_do_not_match_the_request(device, report, verified):
    inv = device.inventory(); device.inspect(inv)
    if report.get("backup_hex") == os.fsencode("not hex").hex():
        report["backup_hex"] = "not hex"
    with pytest.raises(RuntimeError, match="Invalid migration"):
        m.validate_native_report(report, inv, verified_rows=verified)


def test_native_report_accepts_kept_values_and_decodes_them(device):
    inv = device.inventory(); device.inspect(inv)
    report = {
        "version": 1,
        "entries": 1,
        "oversized": {"tdb": 60, "appledouble": 1, "folder_forks": 0, "items": [oversized_item(size=3803)] * 49 + [
            oversized_item("/Volumes/dk2/Photos/._x", "com.apple.big", 5000, "appledouble")]},
        "skipped": NO_SKIPPED,
        "sources": [{"index": 0, "total": 2, "retired": 0, "deleted": 0, "coverage": [["X", KEY_A], ["M", KEY_B]]}],
    }
    coverage = m.validate_native_report(report, inv)
    assert coverage == {m.source_id(inv.sources[0]): [["X", KEY_A], ["M", KEY_B]]}
    kept = m.decode_oversized(report)
    assert (kept.tdb, kept.appledouble, kept.total, len(kept.values)) == (60, 1, 61, 50)
    assert kept.values[0] == m.OversizedValue("tdb", CONTAINER, PERSONALITY, 3803)
    assert kept.values[-1] == m.OversizedValue("appledouble", "/Volumes/dk2/Photos/._x", "com.apple.big", 5000)


def test_native_report_accepts_folder_forks_of_any_size(device):
    """HFS folders hold no resource fork, so even a small one stays in the ._ file."""
    inv = device.inventory(); device.inspect(inv)
    report = {
        "version": 1,
        "entries": 2,
        "oversized": {"tdb": 1, "appledouble": 2, "folder_forks": 2, "items": [
            oversized_item("/Volumes/dk2/pass.txt.rtfd", "com.apple.ResourceFork", 64, "appledouble", "folder_fork"),
            oversized_item("/Volumes/dk2/Old.rtfd", "com.apple.ResourceFork", 10, "tdb", "folder_fork"),
            oversized_item("/Volumes/dk2/Photos/._x", "com.apple.big", 5000, "appledouble")]},
        "skipped": NO_SKIPPED,
        "sources": [{"index": 0, "total": 2, "retired": 0, "deleted": 0, "coverage": [["X", KEY_A], ["M", KEY_B]]}],
    }
    m.validate_native_report(report, inv)
    kept = m.decode_oversized(report)
    assert (kept.tdb, kept.appledouble, kept.folder_forks, kept.total) == (1, 2, 2, 3)
    assert kept.values[0] == m.OversizedValue(
        "appledouble", "/Volumes/dk2/pass.txt.rtfd", "com.apple.ResourceFork", 64, "folder_fork")
    assert kept.values[2].reason == "size"


def test_kept_values_complete_the_volume_like_orphans_and_quarantine_on_retirement(device):
    """Issue 345: a record with a value too large for HFS is done, never rescanned."""
    device.kind[UUID_A] = "X"
    device.oversized[UUID_A] = {"tdb": 2, "appledouble": 1, "folder_forks": 1, "items": [
        oversized_item(), oversized_item(size=41409),
        oversized_item("/Volumes/dk2/Music/song.rtfd", "com.apple.ResourceFork", 50, "appledouble", "folder_fork")]}
    # Deploy 1: the second disk is absent, and retirement keeps the DB.
    device.absent = False  # disk B is the only one missing
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv)
    device.phase(inv, "copy")
    output = device.phase(inv, "cleanup")
    assert (f"phase=copy uuid={UUID_A} entries=3 oversized_tdb=2 oversized_appledouble=1 folder_forks=1 "
            "complete") in output
    assert inv.oversized["copy"].total == 3 and inv.oversized["cleanup"].total == 3
    assert inv.oversized["copy"].folder_forks == 1 and inv.oversized["cleanup"].folder_forks == 1
    # Retirement did not set the database aside, so it is still live.
    assert inv.oversized["copy"].database_outcome is None
    assert inv.oversized["cleanup"].database_outcome == "in_place"
    assert inv.oversized["copy"].values[0] == m.OversizedValue("tdb", CONTAINER, PERSONALITY, 12979)
    saved = m.decode_receipt(Path(str(device.source) + m.RECEIPT_SUFFIX).read_bytes())
    assert list(saved["completed"][UUID_A]["coverage"].values()) == [[["X", KEY_A]]]
    retire = next(request for args, request, _ in device.calls if args == ["multi", "retire"])
    assert f"K 0 X {KEY_A}\n".encode() in retire
    assert device.source.read_bytes() == b"legacy metadata"

    # Deploy 2: the completed volume is not walked again, the returning disk
    # is, and retirement replays X from the receipt and quarantines the DB.
    device.mounted.add(UUID_B)
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv)
    device.phase(inv, "copy")
    output = device.phase(inv, "cleanup")
    assert all(f"R {UUID_A} ".encode() not in request for _, request, _ in device.scan_calls())
    assert inv.oversized["copy"].total == 0
    retire = next(request for args, request, _ in device.calls if args == ["multi", "retire"])
    assert f"K 0 X {KEY_A}\n".encode() in retire and f"K 0 M {KEY_B}\n".encode() in retire
    assert (f"retired source=.samba4/private/xattr.tdb uuid={UUID_A} outcome=quarantined "
            "orphaned=0 oversized=1") in output
    assert not Path(str(device.source) + m.RECEIPT_SUFFIX).exists()


@pytest.mark.parametrize("absent_disk, absent_source, outcome", [
    (False, False, "quarantined"), (True, False, "in_place"), (False, True, "in_place")])
def test_cleanup_records_where_kept_database_values_ended_up(device, absent_disk, absent_source, outcome):
    device.kind[UUID_A] = "X"
    device.oversized[UUID_A] = {"tdb": 1, "appledouble": 0, "folder_forks": 0, "items": [oversized_item()]}
    device.absent = absent_disk
    if absent_source:
        other = Path(device.volumes[1].volume_root) / ".samba4/private/xattr.tdb"
        other.parent.mkdir(parents=True); other.write_bytes(b"other database")
        inv = device.inventory(); device.inspect(inv)
        device.mounted.remove(UUID_B)  # its source disk leaves before this deploy migrates
        device.volumes = device.volumes[:1]
        inv = device.inventory(); device.inspect(inv)
    else:
        inv = device.inventory(); device.inspect(inv)
    device.phase(inv, "copy"); output = device.phase(inv, "cleanup")
    assert inv.oversized["cleanup"].database_outcome == outcome
    assert inv.oversized["copy"].database_outcome is None
    assert ("source_volume_absent" in output) is absent_source


def test_reported_names_are_decoded_for_display_only():
    """A ._ file can hold any bytes; a strict UTF-8 terminal must still print them."""
    report = {"oversized": {"tdb": 0, "appledouble": 1, "folder_forks": 0, "items": [
        {"kind": "appledouble", "reason": "size", "path_hex": b"/Volumes/dk2/caf\xe9".hex(),
         "name_hex": b"com.apple.\xff".hex(), "size": 5000}]}}
    value = m.decode_oversized(report).values[0]
    assert value.path == "/Volumes/dk2/caf\ufffd" and value.name == "com.apple.\ufffd"
    (value.path + value.name).encode("utf-8", "strict")


def test_skipped_entries_complete_the_volume_and_their_rows_quarantine_the_database(device):
    """A name the device cannot open no longer fails the volume. Its row stays
    unmatched, so cleanup marks it orphaned and retirement keeps the database
    as xattr.tdb.orphaned.N instead of deleting it."""
    device.skipped[UUID_A] = skipped_block([skipped_item(), skipped_item("/Volumes/dk2/Photos/._x", "malformed")],
                                           name_too_long=1, malformed=1)
    device.kind[UUID_A] = "O"
    device.absent = False
    inv = device.inventory(); device.inspect(inv)
    copy_output = device.phase(inv, "copy")
    output = device.phase(inv, "cleanup")
    for phase, text in (("copy", copy_output), ("cleanup", output)):
        assert (f"phase={phase} uuid={UUID_A} entries=3 oversized_tdb=0 oversized_appledouble=0 folder_forks=0 "
                "skipped_name_too_long=1 skipped_malformed=1 complete") in text
        assert inv.skipped[phase].counts == {"name_too_long": 1, "not_found": 0, "malformed": 1,
                                             "unsupported": 0, "not_a_file": 0}
        assert inv.skipped[phase].entries == [
            m.SkippedEntry("name_too_long", "/Volumes/dk2/Music/Song#7A45B.tmp"),
            m.SkippedEntry("malformed", "/Volumes/dk2/Photos/._x")]
    # The volume without skips says nothing about them.
    assert f"phase=copy uuid={UUID_B} entries=3 oversized_tdb=0 oversized_appledouble=0 folder_forks=0 complete" \
        in copy_output
    assert (f"retired source=.samba4/private/xattr.tdb uuid={UUID_A} outcome=quarantined "
            "orphaned=1 oversized=0") in output
    assert not device.source.exists() and Path(f"{device.source}.orphaned.1").exists()


def test_skipped_examples_of_every_reason_survive_a_volume_that_filled_the_list():
    full = m.SkippedSummary({**dict.fromkeys(m.SKIP_REASONS, 0), "not_found": 80},
                            [m.SkippedEntry("not_found", f"/Volumes/dk2/{i}") for i in range(m.SKIPPED_EXAMPLES)])
    later = m.SkippedSummary({**dict.fromkeys(m.SKIP_REASONS, 0), "not_found": 3, "name_too_long": 1},
                             [m.SkippedEntry("not_found", "/Volumes/dk3/a"),
                              m.SkippedEntry("name_too_long", "/Volumes/dk3/Song#1F.tmp")])
    total = m.SkippedSummary()
    total.add(full)
    total.add(later)
    assert total.counts["not_found"] == 83 and total.counts["name_too_long"] == 1 and total.total == 84
    # Each reason keeps up to SKIPPED_EXAMPLES examples of its own.
    assert sum(entry.reason == "not_found" for entry in total.entries) == m.SKIPPED_EXAMPLES
    assert m.SkippedEntry("not_found", "/Volumes/dk3/a") not in total.entries
    assert m.SkippedEntry("name_too_long", "/Volumes/dk3/Song#1F.tmp") in total.entries


def test_skipped_paths_are_decoded_for_display_only():
    report = {"skipped": skipped_block([{"reason": "not_found", "path_hex": b"/Volumes/dk2/caf\xe9".hex()}],
                                       not_found=1)}
    entry = m.decode_skipped(report).entries[0]
    assert entry.path == "/Volumes/dk2/caf\ufffd"
    entry.path.encode("utf-8", "strict")


def test_receipt_accepts_known_coverage_kinds_and_rescans_on_unknown_ones(device):
    """Builds older than X reject it the same way this build rejects Z: a rescan."""
    doc = saved_receipt(device)
    decoded = m.decode_receipt(json.dumps(doc).encode())
    assert decoded is not None and sorted(kind for kind, _key in records_of(decoded)) == ["M", "O", "X"]
    for index in range(3):
        bad = copy.deepcopy(doc)
        records_of(bad)[index][0] = "Z"
        assert m.decode_receipt(json.dumps(bad).encode()) is None


def test_a_receipt_past_the_old_key_limit_is_saved_trusted_and_retired(device):
    """A disk whose database holds 274,872 rows, more than 2^18 (issue 454).
    Its receipt (about 11 MB) is saved, read back whole by the next deploy,
    trusted, and every row is named in that deploy's retirement request."""
    count = 274_872
    keys = [f"{index:032x}" for index in range(count)]
    inv = device.inventory(); device.inspect(inv)
    inv.completed[UUID_A] = {"coverage": {m.source_id(inv.sources[0]): [["M", key] for key in keys]},
                             "completed_at": 1, "entries": count}
    m.save_progress(device.connection, inv)
    assert len(Path(str(device.source) + m.RECEIPT_SUFFIX).read_bytes()) > 10 * 1024 * 1024
    later = device.inventory(); device.inspect(later)
    assert set(later.completed) == {UUID_A}
    assert m.covered_keys(later, later.sources[0]) == dict.fromkeys(keys, "M")
    lines = m.request_bytes(later).decode().splitlines()
    assert sum(line.startswith("K 0 M ") for line in lines) == count


def test_aliases_are_deduplicated_and_each_receipt_keeps_the_original_decoder(device):
    other = Path(device.volumes[0].volume_root) / "tc-netbsd7/private/xattr.tdb"
    other.parent.mkdir(parents=True)
    other.symlink_to(device.source)
    inv = device.inventory(); device.inspect(inv)
    assert len(inv.sources) == 1
    assert inv.sources[0]["path"] == str(device.source)
    assert inv.sources[0]["aliases"] == [str(other)]
    assert inv.sources[0]["relative"] == "tc-netbsd7/private/xattr.tdb"
    for path in [other, device.source]:
        doc = m.decode_receipt(Path(str(path) + m.RECEIPT_SUFFIX).read_bytes())
        assert doc is not None and doc["sources"][0]["mode"] == "netatalk" and not doc["completed"]


def retire_request(device):
    return next(request for args, request, _ in reversed(device.calls) if args == ["multi", "retire"])


def test_lone_source_drops_verified_rows_so_a_lost_receipt_cannot_replay(device):
    """Retirement waits for disk B, so the database stays. Its verified rows
    for disk A go: losing A's receipt later costs a walk, not native edits."""
    device.mounted.remove(UUID_B)
    original = device.source.read_bytes()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    output = device.phase(inv, "cleanup")
    backup = Path(f"{device.source}.orphaned.1")
    lines = retire_request(device).decode().splitlines()
    assert lines.index("D") < lines.index(f"K 0 M {KEY_A}")
    assert f"dropped_verified_rows source=.samba4/private/xattr.tdb uuid={UUID_A} count=1 backup={backup}" in output
    assert (inv.dropped_rows, inv.backup) == (1, str(backup))
    assert backup.read_bytes() == original and device.source.read_bytes() != original
    # The receipt names the changed database and no longer lists A's dropped key.
    receipt = Path(str(device.source) + m.RECEIPT_SUFFIX)
    saved = m.decode_receipt(receipt.read_bytes())
    assert list(saved["completed"][UUID_A]["coverage"].values()) == [[]]
    assert saved["sources"][0]["hash"] == hashlib.sha256(device.source.read_bytes()).hexdigest()[:16]

    device.native[UUID_A] = "new native edit"
    receipt.write_text('{"version":1,')
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert any(f"R {UUID_A} ".encode() in request for _, request, _ in device.scan_calls())
    assert device.native[UUID_A] == "new native edit"
    assert UUID_A in inv.completed and inv.dropped_rows == 0
    assert not Path(f"{device.source}.orphaned.2").exists()


def test_receipt_lost_after_the_drop_costs_only_a_walk(device):
    device.mounted.remove(UUID_B)
    device.fail = "save_after_drop"
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    with pytest.raises(RuntimeError, match="flush failed"):
        device.phase(inv, "cleanup")
    device.fail = None
    device.native[UUID_A] = "new native edit"
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    # The receipt still names the database before the drop: a walk, no replay.
    assert any(f"R {UUID_A} ".encode() in request for _, request, _ in device.scan_calls())
    assert device.native[UUID_A] == "new native edit"
    assert UUID_A in inv.completed


def test_redeploy_after_the_drop_changes_nothing(device):
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    receipt = Path(str(device.source) + m.RECEIPT_SUFFIX)
    database, saved = device.source.read_bytes(), receipt.read_bytes()
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); output = device.phase(inv, "cleanup")
    assert not device.scan_calls() and "D" in retire_request(device).decode().splitlines()
    assert "K 0 M" not in retire_request(device).decode()
    assert inv.dropped_rows == 0 and inv.backup is None and "dropped_verified_rows" not in output
    assert device.source.read_bytes() == database and receipt.read_bytes() == saved
    assert not Path(f"{device.source}.orphaned.2").exists()


def test_receipt_from_before_row_dropping_drops_its_rows_without_a_walk(device, monkeypatch):
    """A v3.1.x receipt still lists verified rows in a retained database."""
    device.mounted.remove(UUID_B)
    with monkeypatch.context() as old_build:
        old_build.setattr(m, "drops_verified_rows", lambda _inventory: False)
        inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert "D" not in retire_request(device).decode().splitlines()
    assert device.source.read_bytes() == b"legacy metadata"
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert not device.scan_calls()
    assert f"K 0 M {KEY_A}" in retire_request(device).decode()
    assert inv.dropped_rows == 1 and Path(f"{device.source}.orphaned.1").read_bytes() == b"legacy metadata"


def test_returning_disk_retires_the_database_whole_after_a_drop(device):
    device.absent = False  # disk B is the only one missing
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    backup = Path(f"{device.source}.orphaned.1")
    copied = backup.read_bytes()
    device.mounted.add(UUID_B)
    device.kind[UUID_B] = "O"
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); output = device.phase(inv, "cleanup")
    request = retire_request(device).decode()
    assert f"K 0 O {KEY_B}" in request and "K 0 M" not in request
    assert "outcome=quarantined" in output and inv.dropped_rows == 0
    assert not Path(str(device.source) + m.RECEIPT_SUFFIX).exists() and not device.source.exists()
    # The quarantine takes the next slot; the copy made before the drop stays.
    assert backup.read_bytes() == copied
    assert Path(f"{device.source}.orphaned.2").read_bytes() == copied + b" dropped"


def test_lone_source_with_every_row_resolved_is_deleted_whole(device):
    """Nothing waits for a disk, so D asks for nothing: no drop, no copy."""
    device.absent = False
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); output = device.phase(inv, "cleanup")
    assert "D" in retire_request(device).decode().splitlines()
    assert f"retired source=.samba4/private/xattr.tdb uuid={UUID_A} outcome=deleted orphaned=0 oversized=0" in output
    assert "retirement complete" in output and inv.dropped_rows == 0 and inv.backup is None
    assert not device.source.exists() and not Path(str(device.source) + m.RECEIPT_SUFFIX).exists()
    assert not Path(f"{device.source}.orphaned.1").exists()


def test_several_sources_never_drop_rows(device):
    """Their precedence is their mtimes, and a cohort source may be absent."""
    second = Path(device.volumes[0].volume_root) / "tc-netbsd7/private/xattr.tdb"
    second.parent.mkdir(parents=True)
    second.write_bytes(b"newer legacy metadata")
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert "D" not in retire_request(device).decode().splitlines()
    assert device.source.read_bytes() == b"legacy metadata" and second.read_bytes() == b"newer legacy metadata"
    assert inv.dropped_rows == 0


def test_only_a_retire_request_can_ask_to_drop_rows(device):
    inv = device.inventory(); device.inspect(inv)
    stat = {"dev": 1, "inode": 2}
    with pytest.raises(ValueError):
        m.request_bytes(inv, (inv.volumes[0], stat), drop_verified=True)
    assert "D" not in m.request_bytes(inv).decode().splitlines()


def test_database_path_changing_during_the_drop_saves_nothing(device):
    """Deploy cannot tell which file it changed: it stops before pruning its
    coverage or writing a receipt. The receipt from before the drop no longer
    matches the file, so the next deploy walks again; the dropped rows were
    verified, so the walk rewrites nothing."""
    device.mounted.remove(UUID_B)
    device.moved = True
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    with pytest.raises(RuntimeError, match="moved while dropping"):
        device.phase(inv, "cleanup")
    key = m.source_id(inv.sources[0])
    assert ["M", KEY_A] in inv.completed[UUID_A]["coverage"][key] and inv.dropped_rows == 0
    saved = m.decode_receipt(Path(str(device.source) + m.RECEIPT_SUFFIX).read_bytes())
    assert ["M", KEY_A] in records_of(saved)
    assert saved["sources"][0]["hash"] == hashlib.sha256(b"legacy metadata").hexdigest()[:16]

    device.moved = False
    device.native[UUID_A] = "new native edit"
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert any(f"R {UUID_A} ".encode() in request for _, request, _ in device.scan_calls())
    assert device.native[UUID_A] == "new native edit"


def aliased_source(device) -> Path:
    """A second payload spelling of the same database: a symlinked file."""
    alias = Path(device.volumes[0].volume_root) / "tc-netbsd7/private/xattr.tdb"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(device.source)
    return alias


def test_after_a_drop_every_spelling_of_the_database_has_a_current_receipt(device):
    alias = aliased_source(device)
    device.mounted.remove(UUID_B)
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert inv.dropped_rows == 1 and inv.sources[0]["aliases"] == [str(alias)]
    current = hashlib.sha256(device.source.read_bytes()).hexdigest()[:16]
    receipts = [Path(str(path) + m.RECEIPT_SUFFIX).read_bytes() for path in (device.source, alias)]
    assert receipts[0] == receipts[1]
    saved = m.decode_receipt(receipts[0])
    assert saved["sources"][0]["hash"] == current and records_of(saved) == []

    device.calls.clear()
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert not device.scan_calls() and "K 0 M" not in retire_request(device).decode()
    assert inv.dropped_rows == 0


def test_an_aliased_receipt_crosses_ssh_once_and_is_copied_on_the_device(device, monkeypatch):
    """Every path of a source gets the receipt, but only the first gets it
    over SSH: the device copies it to the others, each with the time its size
    needs."""
    alias = aliased_source(device)
    inv = device.inventory(); device.inspect(inv)
    keys = [f"{index:032x}" for index in range(50_000)]
    inv.completed[UUID_A] = {"coverage": {m.source_id(inv.sources[0]): [["M", key] for key in keys]},
                             "completed_at": 1, "entries": len(keys)}
    sent: list[tuple[str, int, int]] = []
    plain = m.run_ssh_input

    def run(connection, command, *, input_bytes=b"", **kwargs):
        if command.startswith("umask"):
            sent.append((command, len(input_bytes), kwargs["timeout"]))
        return plain(connection, command, input_bytes=input_bytes, **kwargs)

    monkeypatch.setattr(m, "run_ssh_input", run)
    m.save_progress(device.connection, inv)
    canonical = Path(str(device.source) + m.RECEIPT_SUFFIX)
    copied = Path(str(alias) + m.RECEIPT_SUFFIX)
    assert [(size > 2_000_000, timeout) for _command, size, timeout in sent] == [
        (True, m.receipt_timeout(len(canonical.read_bytes()))), (False, m.receipt_timeout(len(canonical.read_bytes())))]
    assert sent[1][0] == f"umask 077; cat {shlex.quote(str(canonical))} > {shlex.quote(str(copied))} && /bin/sync"
    assert copied.read_bytes() == canonical.read_bytes()
    assert set(m.decode_receipt(copied.read_bytes())["completed"]) == {UUID_A}


def test_a_receipt_is_checked_before_it_is_written(device, monkeypatch):
    """An invalid document is refused before anything reaches the disk."""
    inv = device.inventory(); device.inspect(inv)
    canonical = Path(str(device.source) + m.RECEIPT_SUFFIX)
    before = canonical.read_bytes()
    inv.completed[UUID_A] = {"coverage": {m.source_id(inv.sources[0]): [["M", "not-a-key"]]},
                             "completed_at": 1, "entries": 1}
    with pytest.raises(RuntimeError, match="Invalid migration completion document"):
        m.save_progress(device.connection, inv)
    assert canonical.read_bytes() == before


def test_a_stale_alias_receipt_after_a_drop_is_ignored_and_rewritten(device):
    """The canonical receipt is written first. If the alias's write fails, the
    current receipt is trusted, the stale one ignored, and the next inspect
    rewrites both."""
    alias = aliased_source(device)
    alias_receipt = Path(str(alias) + m.RECEIPT_SUFFIX)
    canonical_receipt = Path(str(device.source) + m.RECEIPT_SUFFIX)
    device.mounted.remove(UUID_B)
    device.fail_save_after_drop = {str(alias_receipt)}
    inv = device.inventory(); device.inspect(inv); device.phase(inv, "copy")
    with pytest.raises(RuntimeError, match="flush failed"):
        device.phase(inv, "cleanup")
    current = hashlib.sha256(device.source.read_bytes()).hexdigest()[:16]
    assert m.decode_receipt(canonical_receipt.read_bytes())["sources"][0]["hash"] == current
    stale = m.decode_receipt(alias_receipt.read_bytes())
    assert stale["sources"][0]["hash"] != current and ["M", KEY_A] in records_of(stale)

    device.fail_save_after_drop = set()
    device.native[UUID_A] = "new native edit"
    device.calls.clear()
    inv = device.inventory(); device.inspect(inv)
    assert UUID_A in inv.completed and alias_receipt.read_bytes() == canonical_receipt.read_bytes()
    device.phase(inv, "copy"); device.phase(inv, "cleanup")
    assert not device.scan_calls() and "K 0 M" not in retire_request(device).decode()
    assert device.native[UUID_A] == "new native edit" and inv.dropped_rows == 0


def run_locally(monkeypatch, *, fail=None):
    """Run the device command in a local shell: the folder parser is sed, and
    its patterns are what needs testing. fail is an exception to raise
    instead."""
    def run(_connection, command, *, check, timeout):
        if fail is not None:
            raise fail
        proc = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True)
        return SimpleNamespace(stdout=proc.stdout, returncode=proc.returncode)

    monkeypatch.setattr(m, "run_ssh", run)


def migration_log(tmp_path, *lines):
    log = tmp_path / "xattr migration-copy.log"
    log.write_text("".join(line + "\n" for line in lines))
    return str(log)


BANDS = "/Volumes/dk2/ShareRoot/Mac de Eric.incomplete/bands"
# A path may hold " error=": strerror() text never holds "=".
ODD = "/Volumes/dk2/ShareRoot/odd error=x/dir"
NEWLINE = "/Volumes/dk2/ShareRoot/two\nlines"


@pytest.mark.parametrize("last_error", [ODD, BANDS])
def test_unreadable_folder_names_the_folder_that_failed_the_walk_first(tmp_path, monkeypatch, last_error):
    run_locally(monkeypatch)
    log = migration_log(
        tmp_path,
        "phase=copy sources=1 stall_seconds=300",
        f"readdir failed path={BANDS} error=Bad file descriptor",
        "progress phase=copy volume=x entries=17152 matched=48 total=3056",
        f"readdir failed path={ODD} error=Input/output error",
        f"multi migration failed phase=copy error=Input/output error path={last_error}",
    )
    assert m.unreadable_folder(SshConnection("host", "pw", ""), log) == last_error


@pytest.mark.parametrize("lines", [
    # The disk went away mid-walk: the last line names no path.
    [f"readdir failed path={BANDS} error=Bad file descriptor",
     "multi migration failed phase=copy error=Stale NFS file handle"],
    # The walk's first error was a file, not a folder it could not list.
    [f"readdir failed path={BANDS} error=Bad file descriptor",
     "multi migration failed phase=copy error=Invalid argument path=/Volumes/dk2/ShareRoot/file.txt"],
    # A path with a newline splits both lines, so neither pattern matches it.
    [f"readdir failed path={NEWLINE} error=Bad file descriptor",
     f"multi migration failed phase=copy error=Bad file descriptor path={NEWLINE}"],
])
def test_unreadable_folder_is_none_unless_a_folder_was_the_first_error(tmp_path, monkeypatch, lines):
    run_locally(monkeypatch)
    assert m.unreadable_folder(SshConnection("host", "pw", ""), migration_log(tmp_path, *lines)) is None


def test_unreadable_folder_is_none_when_the_log_cannot_be_read(tmp_path, monkeypatch):
    run_locally(monkeypatch)
    assert m.unreadable_folder(SshConnection("host", "pw", ""), str(tmp_path / "missing.log")) is None
    log = migration_log(tmp_path, f"readdir failed path={BANDS} error=Bad file descriptor",
                        f"multi migration failed phase=copy error=Bad file descriptor path={BANDS}")
    for error in (m.SshError("connection refused"), SshCommandTimeout("timed out")):
        run_locally(monkeypatch, fail=error)
        assert m.unreadable_folder(SshConnection("host", "pw", ""), log) is None


def test_unreadable_folder_only_swallows_ssh_failures(tmp_path, monkeypatch):
    # Any other exception is a bug, not a log the device could not read.
    run_locally(monkeypatch, fail=ValueError("bad command"))
    with pytest.raises(ValueError):
        m.unreadable_folder(SshConnection("host", "pw", ""), str(tmp_path / "x.log"))


def legacy_source(volume_root, uuid, relative, aliases=()):
    return {"uuid": uuid, "path": f"{volume_root}/{relative}", "aliases": [f"{volume_root}/{a}" for a in aliases]}


@pytest.mark.parametrize("sources, removed", [
    ([], False),
    ([legacy_source("/Volumes/dk2", UUID_A, ".samba4/private/xattr.tdb")], True),
    ([legacy_source("/Volumes/dk2", UUID_A, ".samba4/var/locks/xattr.tdb"),
      legacy_source("/Volumes/dk3", UUID_B, ".samba4/private/xattr.tdb")], True),
    # Uninstall deletes only .samba4: the next deploy would find this one.
    ([legacy_source("/Volumes/dk2", UUID_A, ".samba4/private/xattr.tdb"),
      legacy_source("/Volumes/dk3", UUID_B, "tc-netbsd4le/private/xattr.tdb")], False),
    # A hard link outside .samba4 keeps the database after uninstall.
    ([legacy_source("/Volumes/dk2", UUID_A, ".samba4/private/xattr.tdb", aliases=("samba4/private/xattr.tdb",))],
     False),
    # A name that only starts like the payload folder is another folder.
    ([legacy_source("/Volumes/dk2", UUID_A, ".samba4-old/private/xattr.tdb")], False),
    # A volume MaSt no longer lists is not one uninstall mounts.
    ([legacy_source("/Volumes/dk4", UUID_C, ".samba4/private/xattr.tdb")], False),
])
def test_uninstall_removes_sources_only_when_every_name_is_in_the_managed_payload(sources, removed):
    inventory = m.MigrationInventory(
        (volume("/Volumes/dk2", "dk2", UUID_A), volume("/Volumes/dk3/", "dk3", UUID_B)), [], [], [], "")
    inventory.sources = sources
    assert m.uninstall_removes_sources(inventory) is removed


def test_uninstall_removes_sources_is_unknown_while_a_volume_did_not_mount():
    # The deploy never searched an unmounted volume, which may hold a legacy
    # database that survives uninstall.
    inventory = m.MigrationInventory(
        (volume("/Volumes/dk2", "dk2", UUID_A), volume("/Volumes/dk3", "dk3", UUID_B)), [], [], ["/Volumes/dk3"], "")
    inventory.sources = [legacy_source("/Volumes/dk2", UUID_A, ".samba4/private/xattr.tdb")]
    assert m.uninstall_removes_sources(inventory) is False
    inventory.unavailable = []
    assert m.uninstall_removes_sources(inventory) is True
