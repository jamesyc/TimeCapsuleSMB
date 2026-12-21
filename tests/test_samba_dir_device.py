"""The host-side parts of tests/samba/dir_device.py: how --compare reads two
records, the SMB2 hard link request the deep case sends, the AAPL query a Mac
client sends, and how the rename-open-below, replace-case, dot-space-names,
rename-on-save and hidden-names cases judge a server."""
from __future__ import annotations

import itertools
import shlex
import struct
import unicodedata
import unittest
from unittest import mock

from smbprotocol.exceptions import SMBResponseException
from smbprotocol.header import SMB2HeaderResponse

from tests.samba import dir_device
from tests.samba.dir_device import (DISPOSITIONS, FILE_DIRECTORY_FILE, FILE_NON_DIRECTORY_FILE, HFS_FIRST,
                                    HFS_LAST, LAST_CHARACTERS, NETBSD4_LAST, RENAME_ACCESS,
                                    REPLACE_CASE_EXISTING, REPLACE_CASE_TARGET, STATUS_ACCESS_DENIED,
                                    STATUS_DIRECTORY_NOT_EMPTY, STATUS_OBJECT_NAME_COLLISION,
                                    STATUS_OBJECT_NAME_NOT_FOUND, TIME_RANGE, Client, aapl_query,
                                    compare_records, dot_space_names, filetime, hidden_names, kept_time, rel,
                                    rename_on_save, rename_open_below, replace_case, time_range)
from tests.samba.links_device import Results


class CompareRecordsTest(unittest.TestCase):
    def test_same_records_report_nothing(self) -> None:
        record = {"deep": {"levels": 40, "rename_up": "0x00000000"}}
        self.assertEqual(compare_records(record, record), [])

    def test_changed_value_is_a_change(self) -> None:
        before = {"deep": {"rename_up": "0xc0000095"}}
        after = {"deep": {"rename_up": "0x00000000"}}
        self.assertEqual(compare_records(before, after), ["CHANGED deep rename_up: 0xc0000095 -> 0x00000000"])

    def test_renamed_key_is_new_and_gone_not_a_change(self) -> None:
        # An older record has rename_across; the current script records rename_up.
        before = {"deep": {"levels": 40, "rename_across": "0xc0000095"}}
        after = {"deep": {"levels": 40, "rename_up": "0x00000000"}}
        self.assertEqual(compare_records(before, after), [
            "GONE deep rename_across: 0xc0000095",
            "NEW deep rename_up: 0x00000000",
        ])

    def test_case_only_in_one_record(self) -> None:
        # A case skipped in one run (None when it crashed, absent when not run).
        self.assertEqual(compare_records({"deep": None}, {"deep": {"levels": 40}}), ["NEW deep levels: 40"])
        self.assertEqual(compare_records({"times": {"file": 1}}, {}), ["GONE times file: 1"])

    def test_values_are_compared_exactly(self) -> None:
        before = {"deep": {"delete_refused_levels": [40]}}
        self.assertEqual(compare_records(before, {"deep": {"delete_refused_levels": [40]}}), [])
        self.assertEqual(compare_records(before, {"deep": {"delete_refused_levels": [39, 40]}}),
                         ["CHANGED deep delete_refused_levels: [40] -> [39, 40]"])


class LinkRequestTest(unittest.TestCase):
    def client(self) -> Client:
        client = Client.__new__(Client)  # no connection: only the request layout is under test
        client.set_info = mock.Mock()
        return client

    def test_link_sends_file_link_information(self) -> None:
        client = self.client()
        handle = object()
        client.link(handle, "__tc_dir_test__\\glink")
        name = "__tc_dir_test__\\glink".encode("utf-16-le")
        client.set_info.assert_called_once_with(
            handle, 11, struct.pack("<B7xQI", 0, 0, len(name)) + name)

    def test_link_replace_flag(self) -> None:
        client = self.client()
        client.link(object(), "x", replace=True)
        buffer = client.set_info.call_args.args[2]
        self.assertEqual(buffer[0], 1)
        self.assertEqual(struct.unpack_from("<I", buffer, 16)[0], 2)
        self.assertEqual(buffer[20:], "x".encode("utf-16-le"))

    def test_link_and_rename_share_the_layout(self) -> None:
        # FileLinkInformation (11) and FileRenameInformation (10) have the same
        # layout; only the class differs.
        client = self.client()
        client.link(object(), "a\\b")
        client.rename(object(), "a\\b")
        (_, link_class, link_buffer), (_, rename_class, rename_buffer) = (
            c.args for c in client.set_info.call_args_list)
        self.assertEqual((link_class, rename_class), (11, 10))
        self.assertEqual(link_buffer, rename_buffer)



class DeviceTimes:
    """A client over a device that keeps [first, last] of a write time the way
    tc_at_emulation.c clamps it, or returns what `answer` says."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.stored = None
        self.set_calls: list[int] = []

    def open(self, path, access, disposition, options):
        return mock.Mock(path=path)

    def set_write_time(self, handle, value: int) -> None:
        self.set_calls.append(value)
        self.stored = self.answer(value)

    def write_time(self, handle) -> int:
        return self.stored


def unix_of(value: int) -> int:
    return value // 10_000_000 - 11644473600


class TimeRangeTest(unittest.TestCase):
    def test_kept_time_per_device(self) -> None:
        self.assertEqual(kept_time(2147385600, netbsd4=False), 2147385600)   # 2038-01-18
        self.assertEqual(kept_time(2147385600, netbsd4=True), 2147385600)
        self.assertEqual(kept_time(2212012800, netbsd4=False), 2212012800)   # 2040-02-05
        self.assertEqual(kept_time(2212012800, netbsd4=True), NETBSD4_LAST)
        self.assertEqual(kept_time(HFS_LAST + 1, netbsd4=False), HFS_LAST)
        self.assertEqual(kept_time(HFS_FIRST - 1, netbsd4=False), HFS_FIRST)
        self.assertEqual(kept_time(HFS_FIRST - 1, netbsd4=True), HFS_FIRST)
        self.assertEqual(kept_time(-63158400, netbsd4=True), -63158400)      # 1968 while cached

    def run_range(self, netbsd4: bool, answer):
        client, r = DeviceTimes(answer), Results()
        with mock.patch("builtins.print"):
            time_range(r, client, netbsd4)
        return client, r

    def test_a_device_that_clamps_passes(self) -> None:
        for netbsd4 in (False, True):
            client, r = self.run_range(netbsd4, lambda v, n=netbsd4: filetime(kept_time(unix_of(v), n)))
            self.assertEqual(r.failed, [], netbsd4)
            self.assertEqual(r.passed, len(TIME_RANGE))
            self.assertEqual([unix_of(v) for v in client.set_calls], [unix for _, unix in TIME_RANGE])

    def test_samba_s_never_or_a_wrapped_time_fails(self) -> None:
        never = 0x7FFFFFFFFFFFFFFF
        _, r = self.run_range(False, lambda v: never if unix_of(v) > 2147483647 else v)
        # Today's smbd also hands 1903 to the kernel unclamped.
        self.assertEqual(r.failed, ["times: last-write time 2040-02-05 reads back as 2040-02-05 00:00:00",
                                    "times: last-write time 2106-02-07 reads back as 2040-02-06 06:28:15",
                                    "times: last-write time 1903-12-31 reads back as 1904-01-01 00:00:00"])
        # The kernel's own wrap: 2106 stored modulo 2^32 reads back as 1970.
        _, r = self.run_range(False, lambda v: filetime(0) if unix_of(v) > HFS_LAST else
                              filetime(kept_time(unix_of(v), False)))
        self.assertEqual(r.failed, ["times: last-write time 2106-02-07 reads back as 2040-02-06 06:28:15"])

    def test_netbsd4_expects_its_own_last_second(self) -> None:
        # A NetBSD 6 answer on NetBSD 4 fails where the two differ.
        _, r = self.run_range(True, lambda v: filetime(kept_time(unix_of(v), False)))
        self.assertEqual(r.failed, ["times: last-write time 2040-02-05 reads back as 2038-01-19 03:14:06",
                                    "times: last-write time 2106-02-07 reads back as 2038-01-19 03:14:06"])


class AaplQueryTest(unittest.TestCase):
    def test_the_query_is_the_24_byte_server_query_fruit_accepts(self) -> None:
        context = aapl_query()
        self.assertEqual(context["buffer_name"].get_value(), b"AAPL")
        data = context["buffer_data"].get_value()
        self.assertEqual(len(data), 24)
        # Command 1 (server query); server caps, volume caps and model; the client's caps.
        self.assertEqual(struct.unpack("<IIQQ", data), (1, 0, 7, 7))

    def connect(self, aapl: bool) -> mock.Mock:
        with mock.patch("smbprotocol.connection.Connection"), mock.patch("smbprotocol.session.Session"), \
                mock.patch("smbprotocol.tree.TreeConnect"), mock.patch.object(Client, "open") as open_:
            device = mock.Mock(host="tc", share="Data", env={"TC_PASSWORD": "pw"})
            Client(device, aapl=aapl)
        return open_

    def test_a_mac_client_opens_the_share_root_with_the_query_and_closes_it(self) -> None:
        open_ = self.connect(aapl=True)
        open_.assert_called_once()
        (path, _, disposition, options), kwargs = open_.call_args
        self.assertEqual((path, disposition, options), ("", 1, FILE_DIRECTORY_FILE))
        self.assertEqual([c["buffer_name"].get_value() for c in kwargs["contexts"]], [b"AAPL"])
        open_.return_value.close.assert_called_once()

    def test_a_windows_client_sends_no_query(self) -> None:
        self.connect(aapl=False).assert_not_called()


def refused(status: int) -> SMBResponseException:
    header = SMB2HeaderResponse()
    header["status"] = status
    return SMBResponseException(header)


class FakeDevice:
    """The test folder on a device: its paths, as `mkdir -p` and `test -e` see them."""

    def __init__(self) -> None:
        self.dir = "/Volumes/dk2/__tc_dir_test__"
        self.paths: dict[str, int] = {}  # path -> inode
        self.data: dict[int, bytearray] = {}
        self.inodes = itertools.count(1)

    def sh(self, command: str, check: bool = True) -> str:
        args = shlex.split(command)
        if args[:2] == ["mkdir", "-p"]:
            self.paths.setdefault(args[2], next(self.inodes))
            return ""
        if args[0] == "test":
            return "present" if self.exists(args[2]) else "absent"
        raise AssertionError(command)

    def exists(self, path: str) -> bool:
        return any(p == path or p.startswith(path + "/") for p in self.paths)


class FakeClient:
    """An smbd connection over FakeDevice. `allow(aapl)` is the server's rule for
    renaming a directory with this client's file open inside; `move` False makes
    a rename that reports success but moves nothing."""

    def __init__(self, device: FakeDevice, aapl: bool, allow, move: bool = True) -> None:
        self.device, self.aapl, self.allow, self.move = device, aapl, allow, move
        self.opens: list[tuple[str, int, int]] = []
        self.open_inodes: set[int] = set()
        self.closed = False

    def full(self, smb_path: str) -> str:
        return "/".join([self.device.dir] + smb_path.split("\\")[1:])

    def open(self, path: str, access: int, disposition: int = 1, options: int = 0):
        full = self.full(path)
        self.opens.append((path, access, options))
        if options & FILE_NON_DIRECTORY_FILE and full not in self.device.paths:
            self.device.paths[full] = next(self.device.inodes)
        inode = self.device.paths[full]
        data = self.device.data.setdefault(inode, bytearray())
        handle = mock.Mock(inode=inode, full=full)

        def write(chunk: bytes, offset: int) -> None:
            data[offset:offset + len(chunk)] = chunk

        handle.write.side_effect = write
        handle.read.side_effect = lambda offset, length: bytes(data[offset:offset + length])
        handle.close.side_effect = lambda: self.open_inodes.discard(inode)
        if options & FILE_NON_DIRECTORY_FILE:
            self.open_inodes.add(inode)
        return handle

    def rename(self, handle, new_path: str) -> None:
        old, new = handle.full, self.full(new_path)
        below = [p for p, i in self.device.paths.items() if p.startswith(old + "/") and i in self.open_inodes]
        if below and not self.allow(self.aapl):
            raise refused(STATUS_ACCESS_DENIED)
        if self.move:
            self.device.paths = {(new + p[len(old):] if p == old or p.startswith(old + "/") else p): i
                                 for p, i in self.device.paths.items()}

    def close(self) -> None:
        self.closed = True


class RenameOpenBelowTest(unittest.TestCase):
    WINDOWS = "rename-open-below: without AAPL a directory holding an open file is refused (Windows semantics)"
    MAC = "rename-open-below: a Mac renames a directory holding its open file"

    def run_case(self, allow, move: bool = True):
        device, clients, r, record = FakeDevice(), [], Results(), {}

        def connect(aapl: bool) -> FakeClient:
            clients.append(FakeClient(device, aapl, allow, move))
            return clients[-1]

        with mock.patch("builtins.print"):
            rename_open_below(r, device, record, connect=connect)
        return device, clients, r, record

    def test_a_fixed_smbd_refuses_windows_and_lets_a_mac_rename(self) -> None:
        device, clients, r, record = self.run_case(lambda aapl: aapl)

        self.assertEqual(r.failed, [])
        self.assertEqual(r.passed, 3)
        self.assertEqual(record, {"rename-open-below": {"windows": "0xc0000022", "mac": "0x00000000"}})
        self.assertEqual([c.aapl for c in clients], [False, True])
        for client in clients:
            # The band is open while the folder is opened the way macOS renames it.
            (band, _, band_options), (folder, access, options) = client.opens[:2]
            self.assertTrue(band.endswith("\\band") and band_options & FILE_NON_DIRECTORY_FILE)
            self.assertEqual((folder, access, options), (band.rsplit("\\", 1)[0], RENAME_ACCESS,
                                                         FILE_DIRECTORY_FILE))
            self.assertTrue(client.closed)
            self.assertEqual(client.open_inodes, set())
        self.assertTrue(device.exists(f"{device.dir}/windows bundle/band"))
        self.assertTrue(device.exists(f"{device.dir}/mac renamed.sparsebundle/band"))
        self.assertFalse(device.exists(f"{device.dir}/mac bundle"))
        mac_band = device.paths[f"{device.dir}/mac renamed.sparsebundle/band"]
        self.assertEqual(bytes(device.data[mac_band]), b"band data")

    def test_stock_smbd_refusing_the_mac_fails_only_the_mac_check(self) -> None:
        device, _, r, record = self.run_case(lambda aapl: False)

        self.assertEqual(r.failed, [f"{self.MAC} (0xc0000022)"])
        self.assertEqual(r.passed, 1)
        self.assertEqual(record["rename-open-below"]["mac"], "0xc0000022")
        self.assertTrue(device.exists(f"{device.dir}/mac bundle/band"))

    def test_losing_windows_semantics_fails_the_windows_check(self) -> None:
        _, _, r, _ = self.run_case(lambda aapl: True)

        self.assertEqual(r.failed, [f"{self.WINDOWS} (0x00000000)"])
        self.assertEqual(r.passed, 3)

    def test_a_success_that_moves_nothing_fails(self) -> None:
        _, _, r, _ = self.run_case(lambda aapl: aapl, move=False)

        self.assertEqual(r.failed, [f"{self.MAC} (0x00000000)"])
        # Only the Windows check passed: nothing moved, so no read under the new name.
        self.assertEqual(r.passed, 1)


class CaseServer:
    """Files on a share, name -> bytes, and how a rename with replace treats a
    target that matches an existing name only in case: "hfs" replaces it under
    the client's spelling (a case-insensitive file system), "existing" keeps the
    old spelling (Samba 4.25.1 on a case-sensitive one), "duplicate" leaves both
    (bug 16261), "refuse" fails, "noop" reports success and changes nothing."""

    def __init__(self, rule: str) -> None:
        self.rule = rule
        self.files: dict[str, bytes] = {}
        self.renames: list[tuple[str, str, bool]] = []


class CaseClient:
    def __init__(self, server: CaseServer, aapl: bool) -> None:
        self.server, self.aapl, self.closed = server, aapl, False
        self.open_handles = 0

    def open(self, path: str, access: int, disposition: int = 1, options: int = 0):
        files = self.server.files
        if disposition == DISPOSITIONS["create"]:
            assert path not in files, path
            files[path] = b""
        elif not options & FILE_DIRECTORY_FILE:
            assert path in files, path
        self.open_handles += 1
        handle = mock.Mock(path=path)

        def write(data: bytes, offset: int) -> None:
            files[path] = files[path][:offset] + data

        def close() -> None:
            self.open_handles -= 1

        handle.write.side_effect = write
        handle.read.side_effect = lambda offset, length: files[path][offset:offset + length]
        handle.close.side_effect = close
        return handle

    def names(self, handle) -> list[str]:
        prefix = handle.path + "\\"
        return [".", ".."] + [p[len(prefix):] for p in self.server.files if p.startswith(prefix)]

    def rename(self, handle, new_path: str, replace: bool = False) -> None:
        server, old = self.server, handle.path
        server.renames.append((old, new_path, replace))
        if server.rule == "refuse":
            raise refused(STATUS_ACCESS_DENIED)
        if server.rule == "noop":
            return
        match = next((p for p in server.files if p.lower() == new_path.lower() and p != old), None)
        data = server.files.pop(old)
        if match is not None and server.rule != "duplicate":
            del server.files[match]
            if server.rule == "existing":
                new_path = match
        server.files[new_path] = data

    def close(self) -> None:
        self.closed = True


class ReplaceCaseTest(unittest.TestCase):
    def run_case(self, rule: str):
        servers: dict[bool, CaseServer] = {}
        clients: list[CaseClient] = []

        def connect(aapl: bool) -> CaseClient:
            servers[aapl] = CaseServer(rule)
            clients.append(CaseClient(servers[aapl], aapl))
            return clients[-1]

        self.device, r, record = FakeDevice(), Results(), {}
        with mock.patch("builtins.print"):
            replace_case(r, self.device, record, connect=connect)
        return servers, clients, r, record

    def test_hfs_replaces_under_the_clients_spelling_for_both_clients(self) -> None:
        servers, clients, r, record = self.run_case("hfs")
        device = self.device

        self.assertEqual(r.failed, [])
        self.assertEqual(r.passed, 4)
        self.assertEqual([c.aapl for c in clients], [False, True])
        for label, aapl in (("windows", False), ("mac", True)):
            folder = f"replace-case {label}"
            self.assertEqual(servers[aapl].files, {rel(folder, REPLACE_CASE_TARGET): b"new"})
            # The temporary file is renamed with replace onto the case variant.
            self.assertEqual(servers[aapl].renames,
                             [(rel(folder, "tmpfile.tmp"), rel(folder, REPLACE_CASE_TARGET), True)])
            self.assertEqual(record["replace-case"][label],
                             {"status": "0x00000000", "names": [REPLACE_CASE_TARGET]})
            # Each client works in its own folder, made over SSH first.
            self.assertIn(f"{device.dir}/{folder}", device.paths)
        for client in clients:
            self.assertTrue(client.closed)
            self.assertEqual(client.open_handles, 0)

    def test_keeping_the_existing_spelling_fails_only_the_spelling_checks(self) -> None:
        _, _, r, record = self.run_case("existing")

        self.assertEqual(r.passed, 2)
        self.assertEqual(len(r.failed), 2)
        self.assertTrue(all("takes the spelling it sent" in name for name in r.failed))
        self.assertEqual(record["replace-case"]["windows"]["names"], [REPLACE_CASE_EXISTING])

    def test_a_duplicate_entry_fails_every_check(self) -> None:
        _, _, r, record = self.run_case("duplicate")

        self.assertEqual(r.passed, 0)
        self.assertEqual(len(r.failed), 4)
        self.assertEqual(record["replace-case"]["mac"]["names"], sorted([REPLACE_CASE_TARGET, REPLACE_CASE_EXISTING]))

    def test_a_refused_rename_fails_and_records_the_status(self) -> None:
        _, _, r, record = self.run_case("refuse")

        self.assertEqual(r.passed, 0)
        self.assertEqual(record["replace-case"]["windows"]["status"], "0xc0000022")
        # Both files are left as they were.
        self.assertEqual(record["replace-case"]["windows"]["names"], sorted([REPLACE_CASE_EXISTING, "tmpfile.tmp"]))

    def test_a_success_that_changes_nothing_fails(self) -> None:
        _, _, r, record = self.run_case("noop")

        self.assertEqual(r.passed, 0)
        self.assertEqual(record["replace-case"]["mac"]["status"], "0x00000000")


def nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


class NameDevice:
    """The files (their bytes) and folders (None) of a device, as the commands
    dot_space_names, rename_on_save and hidden_names send over SSH see them.
    Like HFS it decomposes names, and finds one whatever its case."""

    def __init__(self) -> None:
        self.dir = "/Volumes/dk2/__tc_dir_test__"
        self.paths: dict[str, bytearray | None] = {self.dir: None}

    def stored(self, path: str) -> str:
        """path as it is spelled on disk, or as it would be."""
        return next((p for p in self.paths if p.lower() == nfd(path).lower()), nfd(path))

    def below(self, path: str) -> list[str]:
        return [p for p in self.paths if p.startswith(path + "/")]

    def move(self, old: str, new: str) -> None:
        self.paths = {new + p[len(old):] if p == old or p.startswith(old + "/") else p: data
                      for p, data in self.paths.items()}

    def sh(self, command: str, check: bool = True) -> str:
        args = shlex.split(nfd(command))
        if args[0] == "test":
            return "present" if args[2] in self.paths else "absent"
        if args[0] == "cat":
            return bytes(self.paths.get(args[1]) or b"").decode()
        if args[0] == "ls":
            size = len(self.paths.get(args[2]) or b"")
            return f"-rw-r--r--  1 0  0  {size} Jan  1 00:00 {args[2]}\n" if args[2] in self.paths else ""
        while args:
            end = args.index("&&") if "&&" in args else len(args)
            words, args = args[:end], args[end + 1:]
            if words[:2] == ["mkdir", "-p"]:
                for path in words[2:]:
                    parts = path.split("/")
                    self.paths.update(("/".join(parts[:i]), None) for i in range(2, len(parts) + 1))
            elif words[0] == "mkdir":
                self.paths[words[1]] = None
            elif words[:2] == ["rm", "-rf"]:
                self.paths = {p: d for p, d in self.paths.items() if p != words[2] and not p.startswith(words[2] + "/")}
            elif words[0] == "echo" and words[2] == ">":
                self.paths[words[3]] = bytearray(f"{words[1]}\n".encode())
            else:
                raise AssertionError(command)
        return ""


class NameClient:
    """An smbd over NameDevice. `rule` is how it finds a name whose last
    character a Mac sent as a code point: "both" looks for the code point, then
    the real character (patch 0086), "real first" the other way round, and
    "real" and "code" know one (Samba from 4.25.2, and before).
    `dots` maps the last dot of "." and ".." too (no patch 0087).
    `renames` is what gives a name found under the code point its real one: a
    save ("save", patch 0088), nothing ("never"), any open ("open"), or a save
    that replaces folders too instead of moving them aside ("replace").
    `spelling` is whose the rest of the name then is, the "disk"'s or the
    "client"'s. `hidden` is what becomes of the other of two names when the
    client removes or renames the one it sees: "dealt with" (patch 0088),
    "left", "removed" even if it is a folder, or dealt with "by attributes"
    being removed too."""

    REAL = {code: real for real, code in LAST_CHARACTERS.values()}

    def __init__(self, device: NameDevice, rule: str, dots: bool = False, renames: str = "save",
                 spelling: str = "disk", hidden: str = "dealt with") -> None:
        self.device, self.rule, self.dots, self.renames = device, rule, dots, renames
        self.spelling, self.hidden = spelling, hidden
        self.closed, self.open_handles = False, 0

    def with_real_end(self, path: str) -> str:
        return path[:-1] + self.REAL.get(path[-1], path[-1])

    def move_aside(self, path: str) -> bool:
        aside = next(name for name in (f"{path.rstrip()} (AFP{n})" for n in ("", *(f" {i}" for i in range(2, 9))))
                     if name not in self.device.paths)
        if len(aside.rsplit("/", 1)[1]) > 255:
            return False
        self.device.move(path, aside)
        return True

    def store_real(self, smb_path: str) -> None:
        """Give what a save stored, and the folders above it, the real character."""
        path = self.device.dir
        for part in smb_path.split("\\")[1:]:
            old = self.device.stored(f"{path}/{part}")
            real = self.with_real_end(old if self.spelling == "disk" else nfd(f"{path}/{part}"))
            if old not in self.device.paths or old[-1] not in self.REAL or real.rsplit("/", 1)[1] in (".", ".."):
                path = self.device.stored(real)
                continue
            paths, taken = self.device.paths, self.device.stored(real)
            if taken in paths and self.renames == "save" and (paths[old] is None or paths[taken] is None):
                if not self.move_aside(taken):
                    path = old
                    continue
            self.remove(taken)
            self.device.move(old, real)
            path = real

    def remove(self, path: str) -> None:
        self.device.paths = {p: d for p, d in self.device.paths.items() if p != path and not p.startswith(path + "/")}

    def drop_hidden(self, path: str, was_file: bool) -> None:
        """path, which the client saw, is gone: what of the one it hid?"""
        real = self.device.stored(self.with_real_end(path))
        if path[-1] not in self.REAL or real not in self.device.paths or self.hidden == "left":
            return
        if self.hidden == "removed" or (was_file and self.device.paths[real] is not None):
            self.remove(real)
        else:
            self.move_aside(real)

    def find(self, smb_path: str) -> str:
        path = self.device.dir
        for part in smb_path.split("\\")[1:]:
            real = part[:-1] + self.REAL.get(part[-1], part[-1])
            if self.rule == "code" or (real in (".", "..") and not self.dots):
                real = part
            if real in (".", ".."):
                path = path.rsplit("/", 1)[0] if real == ".." else path
                continue
            if self.device.stored(f"{path}/{part}") in self.device.paths and (
                    self.rule == "both" or
                    (self.rule == "real first" and self.device.stored(f"{path}/{real}") not in self.device.paths)):
                real = part
            path = self.device.stored(f"{path}/{real}")
        return path

    def open(self, smb_path: str, access: int, disposition: int = 1, options: int = 0):
        smb_path, _, stream = smb_path.partition(":")
        path = self.find(smb_path)
        exists, creates = path in self.device.paths, disposition == DISPOSITIONS["create"]
        if disposition == DISPOSITIONS["open_if"] and stream and not exists:
            self.device.paths[path] = bytearray()  # a stream's base file is made with it
        elif creates:
            if exists:
                raise refused(STATUS_OBJECT_NAME_COLLISION)
            if path.rsplit("/", 1)[0] not in self.device.paths:
                raise refused(STATUS_OBJECT_NAME_NOT_FOUND)
            self.device.paths[path] = None if options == FILE_DIRECTORY_FILE else bytearray()
        elif not exists:
            raise refused(STATUS_OBJECT_NAME_NOT_FOUND)
        self.open_handles += 1
        handle = mock.Mock(path=path, smb_path=smb_path, stream=stream, saved=creates, open=True)
        data = bytearray() if stream else self.device.paths[path]
        if self.renames == "open":
            self.store_real(smb_path)

        def close() -> None:
            self.open_handles -= 1
            handle.open = False
            if handle.saved and self.renames in ("save", "replace"):
                self.store_real(handle.smb_path)

        def write(chunk: bytes, offset: int) -> None:
            data[offset:offset + len(chunk)] = chunk
            handle.saved = not stream

        handle.close.side_effect = close
        handle.write.side_effect = write
        handle.read.side_effect = lambda offset, length: bytes(data[offset:offset + length])
        return handle

    def names(self, handle) -> list[str]:
        prefix, paths = handle.path + "/", self.device.paths
        code = {real: code for real, code in LAST_CHARACTERS.values()}
        found = [p for p in self.device.below(handle.path) if "/" not in p[len(prefix):]]
        if self.hidden == "dealt with":
            hidden = {self.with_real_end(p) for p in found if p[-1] in self.REAL and paths[p] is not None}
            found = [p for p in found if p not in hidden or paths[p] is None]
        found = [p[len(prefix):] for p in found]
        return [".", ".."] + [n if self.rule == "code" else n[:-1] + code.get(n[-1], n[-1]) for n in found]

    def delete_on_close(self, handle) -> None:
        if handle.stream:
            if self.hidden == "by attributes":
                self.drop_hidden(handle.path, True)
            return
        if self.device.below(handle.path):
            raise refused(STATUS_DIRECTORY_NOT_EMPTY)
        data = self.device.paths.pop(handle.path)
        self.drop_hidden(handle.path, data is not None)

    def rename(self, handle, new_path: str, replace: bool = False) -> None:
        old, new = handle.path, self.find(new_path)
        was_file = self.device.paths[old] is not None
        self.device.paths.pop(new, None)
        self.device.move(old, new)
        self.drop_hidden(old, was_file)
        handle.smb_path, handle.saved = new_path, True

    def write_and_close(self, handle, data: bytes) -> None:
        handle.write(data, 0)
        handle.close()

    def set_write_time(self, handle, value: int) -> None:
        self.time = value

    def write_time(self, handle) -> int:
        return self.time

    def close(self) -> None:
        self.closed = True


class DotSpaceNamesTest(unittest.TestCase):
    def run_case(self, rule: str, dots: bool = False):
        device, r, record = NameDevice(), Results(), {}
        client = NameClient(device, rule, dots)
        with mock.patch("builtins.print"):
            dot_space_names(r, device, record, connect=lambda: client)
        self.assertTrue(client.closed)
        self.assertEqual(client.open_handles, 0)
        return device, r, record["dot-space-names"]

    def test_an_smbd_that_reads_both_spellings_passes(self) -> None:
        device, r, record = self.run_case("both")

        self.assertEqual(r.failed, [])
        # Saving gave every name the real character. The checks: the listing, six
        # for each of the four folders and two for each of
        # the four files, two for each pair of files, and the two dot names.
        self.assertEqual(r.passed, 1 + (6 + 2) * 4 + 2 * 2 + 2)
        self.assertEqual(record["both dot"], f"old, then 0x{STATUS_OBJECT_NAME_NOT_FOUND:08x}")
        self.assertEqual(record["old dot: open"], "0x00000000")
        self.assertEqual(record["dots: its parent"], f"0x{STATUS_OBJECT_NAME_NOT_FOUND:08x}")
        # Whatever a folder was called, its new name ends in the real character.
        base = f"{device.dir}/dot-space-names"
        self.assertEqual({p for p in device.paths if p.startswith(base + "/") and p.count("/") == base.count("/") + 1},
                         {f"{base}/{name} {label}{real}" for label, (real, _) in LAST_CHARACTERS.items()
                          for name in ("moved real", "moved old")})

    def test_preferring_the_real_character_opens_the_wrong_one_of_two_files(self) -> None:
        _, r, record = self.run_case("real first")

        self.assertEqual(record["both space"], "real, then 0x00000000")
        self.assertEqual(r.failed, [
            f"dot-space-names: {check}" for label in LAST_CHARACTERS for check in (
                f"with a {label} file in both spellings the code point's opens (real)",
                f"deleting it deletes both {label} files (0x00000000, then 0x00000000)")])

    def test_knowing_only_the_real_character_fails_every_old_name(self) -> None:
        _, r, record = self.run_case("real")

        self.assertEqual(record["old space: open"], f"0x{STATUS_OBJECT_NAME_NOT_FOUND:08x}")
        self.assertEqual(record["real space: open"], "0x00000000")
        self.assertTrue(all("the old " in name or "both spellings" in name
                            for name in r.failed), r.failed)
        self.assertIn(f"dot-space-names: the old dot file reads and is saved over "
                      f"(0x{STATUS_OBJECT_NAME_NOT_FOUND:08x}, )", r.failed)
        # A stream opened on an old folder "worked": on a second one made beside it.
        for label in LAST_CHARACTERS:
            self.assertIn(f"dot-space-names: the old {label} folder keeps a named stream (0x00000000)", r.failed)

    def test_knowing_only_the_code_point_fails_the_real_folders(self) -> None:
        _, r, record = self.run_case("code")

        self.assertEqual(record["real dot: open"], f"0x{STATUS_OBJECT_NAME_NOT_FOUND:08x}")
        self.assertEqual(record["old dot: open"], "0x00000000")
        self.assertTrue(any("the real dot folder opens" in name for name in r.failed), r.failed)

    def test_a_dot_name_that_leaves_the_folder_fails(self) -> None:
        _, r, record = self.run_case("both", dots=True)

        self.assertEqual(record["dots: its parent"], "0x00000000")
        self.assertEqual(r.failed, ["dot-space-names: no name opens as the folder itself (0x00000000)",
                                    "dot-space-names: no name opens as the folder its parent (0x00000000)"])


def name_tree(device, path: str) -> dict[str, str | None]:
    """disk_tree() of a NameDevice."""
    return {p[len(path) + 1:]: None if data is None else bytes(data).decode().rstrip("\n")
            for p, data in device.paths.items() if p.startswith(path + "/")}


class LastCharacterCase(unittest.TestCase):
    """A case that runs for the dot and for the space, over NameClients made with the given faults."""
    case, name = staticmethod(rename_on_save), "rename-on-save"

    def run_case(self, **faults: str):
        device, r, record = NameDevice(), Results(), {}
        clients = []

        def connect() -> NameClient:
            clients.append(NameClient(device, "both", **faults))
            return clients[-1]

        with mock.patch("builtins.print"), mock.patch.object(dir_device, "disk_tree", name_tree):
            self.case(r, device, record, connect=connect)
        self.assertTrue(all(client.closed for client in clients))
        return r, record[self.name]

    def failed(self, r: Results) -> set[str]:
        """The failed checks, without their results and the label."""
        return {name.split(": ", 2)[2].split(" (")[0] for name in r.failed}


class RenameOnSaveTest(LastCharacterCase):
    def test_an_smbd_that_renames_on_save_passes(self) -> None:
        r, record = self.run_case()

        self.assertEqual(r.failed, [])
        self.assertEqual(r.passed, 17 * len(LAST_CHARACTERS))
        self.assertEqual(set(record.values()), {"0x00000000"})

    def test_an_smbd_that_never_renames_fails_every_save(self) -> None:
        r, _ = self.run_case(renames="never")

        self.assertEqual(self.failed(r), {
            "a save renames the file and its folder", "a close that waits for its write renames too",
            "a new folder renames the folder it is in", "so does a new file that stays empty",
            "saving by other capitals changes only the last character", "a saved file replaces the one AFP stored",
            "and one with other capitals, keeping its own",
            "so does a new file renamed over the old one", "a folder AFP stored is moved aside",
            "and the next one to another name", "a folder moved aside opens",
            "a file open elsewhere reads, writes and takes a date while its folder is renamed"})

    def test_renaming_at_the_open_fails_the_reads(self) -> None:
        r, _ = self.run_case(renames="open")

        self.assertIn("reading and an open that writes nothing change no name", self.failed(r))

    def test_replacing_a_folder_fails(self) -> None:
        r, _ = self.run_case(renames="replace")

        self.assertEqual(self.failed(r), {
            "a folder AFP stored is moved aside", "and the next one to another name", "a folder moved aside opens",
            "a name too long to move aside: both stay, and the save succeeds"})

    def test_renaming_to_the_clients_spelling_fails(self) -> None:
        r, _ = self.run_case(spelling="client")

        self.assertEqual(self.failed(r), {"saving by other capitals changes only the last character",
                                          "and one with other capitals, keeping its own"})

    def test_one_label_that_breaks_off_does_not_hide_the_other(self) -> None:
        device, r, record = NameDevice(), Results(), {}
        clients = itertools.count()

        def connect() -> NameClient:
            if next(clients) == 0:
                raise ConnectionError("gone")
            return NameClient(device, "both")

        with mock.patch("builtins.print"), mock.patch.object(dir_device, "disk_tree", name_tree):
            rename_on_save(r, device, record, connect=connect)
        self.assertEqual(r.passed, 17)
        self.assertEqual(len(r.failed), 1)
        self.assertIn("rename-on-save: dot: ran without an unexpected error", r.failed[0])


class HiddenNamesTest(LastCharacterCase):
    case, name = staticmethod(hidden_names), "hidden-names"
    files = {"deleting a file deletes both", "renaming a file leaves only the renamed one",
             "so does moving it to another folder"}
    folders = {"deleting a folder moves the other aside", "also an empty one",
               "renaming a folder moves the other aside", "deleting a file moves a folder of that name aside"}

    def test_an_smbd_that_deals_with_hidden_names_passes(self) -> None:
        r, record = self.run_case()

        self.assertEqual(r.failed, [])
        self.assertEqual(r.passed, 11 * len(LAST_CHARACTERS))
        self.assertEqual(set(record.values()), {"0x00000000"})

    def test_leaving_them_fails_every_change(self) -> None:
        r, _ = self.run_case(hidden="left")

        self.assertEqual(self.failed(r), self.files | self.folders | {
            "a file stored both ways is listed once, a folder twice"})

    def test_removing_folders_fails(self) -> None:
        r, _ = self.run_case(hidden="removed")

        self.assertEqual(self.failed(r), self.folders | {"a file stored both ways is listed once, a folder twice"})

    def test_an_attribute_that_takes_the_file_along_fails(self) -> None:
        r, _ = self.run_case(hidden="by attributes")

        self.assertEqual(self.failed(r), {"adding and deleting an extended attribute leaves both",
                                          "a file stored both ways is listed once, a folder twice"})


if __name__ == "__main__":
    unittest.main()
