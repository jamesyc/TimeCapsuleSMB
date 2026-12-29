from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from dataclasses import replace

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.checks.bonjour import BonjourServiceTarget  # noqa: E402
from timecapsulesmb.core.smb_config import (  # noqa: E402
    SmbShare,
    apple_precompose,
    parse_active_netbios_name,
    parse_active_payload_dir,
    parse_active_share_names,
    parse_active_shares,
    parse_xattr_tdb_paths,
)
from timecapsulesmb.checks.smb_targets import doctor_smb_servers  # noqa: E402
from timecapsulesmb.core.config import AppConfig  # noqa: E402
from timecapsulesmb.device.probe import AirportAcpReading, RuntimeNamingIdentityProbeResult  # noqa: E402
from timecapsulesmb.checks import doctor_steps
from timecapsulesmb.checks.bonjour import AfpExpectation, BonjourExpectedIdentity
from timecapsulesmb.checks.doctor_state import DoctorSink
from timecapsulesmb.checks.models import CheckResult
from timecapsulesmb.core.net import RouteSelection
from timecapsulesmb.discovery.bonjour import BonjourDiscoverySnapshot, BonjourResolvedService, BonjourServiceInstance


@pytest.mark.parametrize("hint", ["Home", None])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case, failure", [
    ("healthy", None), ("port", "port is 1445"), ("missing_adisk", "Time Machine service missing"),
    ("bad_txt", "missing Time Machine system flags"),
    ("afp", "advertises AFP (dk0 adVF=0x83) although Advertise AFP over Bonjour is off"), ("cached_afp_ptr", None),
    ("conflict", "conflicting target, port or TXT"), ("other_link", None), ("partial_adisk", None),
])
def test_selected_record_validation_is_shared_by_name_and_ip_paths(hint, reverse, case, failure):
    def record(service, port, properties=None):
        return BonjourResolvedService("Home", "home.local", f"{service}._tcp.local.", port=port,
            ipv4=["192.0.2.10"], properties=properties or {}, fullname=f"Home.{service}._tcp.local.", interface_index=14)
    smb = record("_smb", 445)
    adisk = record("_adisk", 9, {"sys": "adVF=0x1010", "dk0": "adVF=0x82,adVN=Data,adVU=volume-id"})
    evidence = [smb, adisk, record("_device-info", 0, {"model": "TimeCapsule8,119"})]
    if case == "port": evidence[0] = replace(smb, port=1445)
    if case == "missing_adisk": evidence.remove(adisk)
    if case == "bad_txt": evidence[1] = replace(adisk, properties={"dk0": adisk.properties["dk0"]})
    if case == "afp": evidence[1] = replace(adisk, properties={**adisk.properties, "dk0": "adVF=0x83,adVN=Data,adVU=volume-id"})
    # A deploy reboot sends no goodbye, so the Mac can still list the old AFP service.
    if case == "cached_afp_ptr": evidence.append(record("_afpovertcp", 548))
    if case == "conflict": evidence.append(replace(adisk, port=10))
    if case == "other_link": evidence.append(replace(smb, hostname="peer.local", port=1445, ipv4=["192.0.2.20"], interface_index=18))
    if case == "partial_adisk": evidence[1] = replace(adisk, ipv4=[], ipv6=["fd00::10"])
    if reverse: evidence.reverse()
    snapshot = BonjourDiscoverySnapshot(
        [BonjourServiceInstance(r.service_type, r.name, r.fullname, r.interface_index) for r in evidence], evidence)
    with mock.patch("timecapsulesmb.checks.bonjour.resolve_host_ips", return_value=()):
        outcome = doctor_steps._evaluate_bonjour_snapshot(snapshot,
            BonjourExpectedIdentity(hint, "home", "192.0.2.10", afp=AfpExpectation(False, "settings")), target_ip="192.0.2.10", family="ipv4",
            interfaces=None, active_share_names=["Data"], resolver=mock.Mock(side_effect=AssertionError("already resolved")),
            browse_miss_message="browse miss", targeted_resolve_pass_message="targeted success")
    failures = [r.message for r in outcome.results if r.status == "FAIL"]
    if failure:
        assert any(failure in message for message in failures)
    else:
        assert failures == []
    assert outcome.instance == "Home"
    assert outcome.addresses == ("192.0.2.10",)


@pytest.mark.parametrize("disks, advertise_afp, failure, passed", [
    ({"dk0": "0x82", "dk1": "0x82"}, False, None, "advertises SMB only as configured"),
    ({"dk0": "0x83", "dk1": "0x83"}, True, None, "advertises AFP and SMB as configured"),
    ({"dk0": "0x82", "dk1": "0x83"}, False,
     "advertises AFP (dk1 adVF=0x83) although Advertise AFP over Bonjour is off; macOS 26.x/27 hides", None),
    ({"dk0": "0x81"}, False, "advertises AFP (dk0 adVF=0x81) although Advertise AFP over Bonjour is off; macOS 26.x/27 hides", None),
    ({"dk0": "0x83", "dk1": "0x82"}, True, "advertises SMB only (dk1 adVF=0x82) although Advertise AFP over Bonjour is on", None),
    ({"dk0": "0x8g", "dk1": "0x82"}, False, "disk dk0 adVF '0x8g' is not hexadecimal", "advertises SMB only as configured"),
    ({"dk0": "zz"}, True, "disk dk0 adVF 'zz' is not hexadecimal", None),
])
def test_adisk_afp_flag_must_match_the_setting_on_every_disk(disks, advertise_afp, failure, passed):
    properties = {"sys": "adVF=0x1010"}
    properties.update({key: f"adVF={advf},adVN=Data{key},adVU=uuid-{key}" for key, advf in disks.items()})
    adisk = BonjourResolvedService("Home", "home.local", "_adisk._tcp.local.", port=9, properties=properties)
    results: list[CheckResult] = []
    failed = doctor_steps._add_time_machine_adisk_results(
        [adisk], instance_name="Home", smb_hostname="home.local", active_share_names=[f"Data{key}" for key in disks],
        afp=AfpExpectation(advertise_afp, "settings"), add_result=results.append)
    failures = [r.message for r in results if r.status == "FAIL"]
    passes = [r.message for r in results if r.status == "PASS"]
    assert failed is (failure is not None)
    if failure:
        assert any(failure in message for message in failures), failures
    else:
        assert failures == []
    if passed:
        assert any(passed in message for message in passes), passes
    else:
        assert not any("as configured" in message for message in passes), passes
    # A bad flag does not hide the disk's share from the share comparison.
    assert not any("does not advertise active Samba share" in message for message in failures)


NFD_SWEDISH = "AirPort-hårddisk"
NFC_SWEDISH = "AirPort-hårddisk"
NFD_JAPANESE = "AirMac ディスク"
NFC_JAPANESE = "AirMac ディスク"


@pytest.mark.parametrize("listed, active, expected", [
    # smbutil prints every name decomposed; smb.conf holds the precomposed one.
    ([NFD_SWEDISH], [NFC_SWEDISH], NFC_SWEDISH),
    ([NFD_JAPANESE, "Data"], [NFC_JAPANESE], NFC_JAPANESE),
    # A device from before precomposed sections serves the decomposed name.
    ([NFD_SWEDISH], [NFD_SWEDISH], NFD_SWEDISH),
    (["Data"], ["Data"], "Data"),
    (["Public"], ["Data"], None),
    ([NFD_SWEDISH], [NFC_JAPANESE], None),
    # Apple composes only into the character just before a mark, so the
    # device's section keeps this one decomposed where NFC would not.
    (["x\u0323\u0308"], ["x\u0323\u0308"], "x\u0323\u0308"),
])
def test_file_ops_share_matches_the_listing_in_either_unicode_spelling(listed, active, expected):
    results: list[CheckResult] = []
    selected = doctor_steps._select_smb_file_ops_share(
        CheckResult("PASS", "listing ok", {"disk_shares": listed}), active, "", results.append)
    # The active spelling is what doctor then mounts; macOS composes it anyway.
    assert selected == expected
    statuses = [result.status for result in results]
    assert statuses == (["PASS"] if expected else ["FAIL"])


def test_adisk_afp_flag_is_not_judged_without_an_expectation():
    # The app's settings were refused and the device's are unknown: no AFP
    # line at all, whatever the flags say.
    properties = {"sys": "adVF=0x1010", "dk0": "adVF=0x83,adVN=Data,adVU=uuid-0"}
    adisk = BonjourResolvedService("Home", "home.local", "_adisk._tcp.local.", port=9, properties=properties)
    results: list[CheckResult] = []
    failed = doctor_steps._add_time_machine_adisk_results(
        [adisk], instance_name="Home", smb_hostname="home.local", active_share_names=["Data"],
        afp=None, add_result=results.append)
    assert not failed
    assert not [r for r in results if "AFP" in r.message]


@pytest.mark.parametrize("advertised, active, failure", [
    # The ADisk TXT keeps the disk's decomposed HFS name, as Apple's diskd does.
    ([NFD_SWEDISH, NFD_JAPANESE], [NFC_SWEDISH, NFC_JAPANESE], None),
    ([NFC_SWEDISH], [NFC_SWEDISH], None),
    ([NFD_SWEDISH], [NFC_SWEDISH, "Data"], "does not advertise active Samba share(s): Data"),
    ([NFD_SWEDISH, "Old"], [NFC_SWEDISH], "advertises stale share(s) not present in active Samba config: Old"),
])
def test_adisk_names_match_active_shares_in_either_unicode_spelling(advertised, active, failure):
    properties = {"sys": "adVF=0x1010"}
    properties.update({f"dk{i}": f"adVF=0x82,adVN={name},adVU=uuid-{i}" for i, name in enumerate(advertised)})
    adisk = BonjourResolvedService("Home", "home.local", "_adisk._tcp.local.", port=9, properties=properties)
    results: list[CheckResult] = []
    failed = doctor_steps._add_time_machine_adisk_results(
        [adisk], instance_name="Home", smb_hostname="home.local", active_share_names=active,
        afp=AfpExpectation(False, "settings"), add_result=results.append)
    failures = [r.message for r in results if r.status == "FAIL"]
    assert failed is (failure is not None)
    if failure:
        assert any(failure in message for message in failures), failures
    else:
        assert failures == []
        assert any("advertises active Time Machine shares" in r.message for r in results if r.status == "PASS")


@pytest.mark.parametrize("name, composed", [
    (NFD_SWEDISH, NFC_SWEDISH),
    (NFD_JAPANESE, NFC_JAPANESE),
    # Hangul composes arithmetically, through a final consonant; U+11A7 is no
    # final consonant and stays.
    ("\u1100\u1161\u11a8", "\uac01"),
    ("\uac00\u11a7", "\uac00\u11a7"),
    # Each character combines only into the one before it: a second mark
    # composes with a composite, an earlier mark that composes with nothing
    # blocks a later one, and so does a mark at the start.
    ("a\u0323\u0302", "\u1ead"),
    ("x\u0323\u0308", "x\u0323\u0308"),
    ("\u0301Data", "\u0301Data"),
    # Apple's table is Unicode 3.2's: the U+2000-2FFF composites HFS does
    # not decompose are in it, Balinese (Unicode 5.0) and the composition
    # exclusions are not.
    ("\u2203\u0338", "\u2204"),
    ("\u1b05\u1b35", "\u1b05\u1b35"),
    ("\u0915\u093c", "\u0915\u093c"),
    ("Data", "Data"),
])
def test_apple_precompose_follows_apples_table(name, composed):
    assert apple_precompose(name) == composed


@pytest.mark.parametrize("sections, failing", [
    (f"[{NFD_SWEDISH}]\n[Data]\n", [NFD_SWEDISH]),
    (f"[{NFD_SWEDISH}]\n[{NFD_JAPANESE}]\n", [NFD_SWEDISH, NFD_JAPANESE]),
    ("[\u2203\u0338]\n", ["\u2203\u0338"]),
    # Names a Mac sends unchanged: precomposed, ASCII, CJK without marks, and
    # pairs Apple's table does not compose.
    (f"[{NFC_SWEDISH}]\n[{NFC_JAPANESE}]\n[Data]\n[AirPort\u78c1\u76d8]\n", []),
    ("[\u1b05\u1b35]\n[x\u0323\u0308]\n", []),
])
def test_doctor_fails_each_share_no_mac_can_open(sections, failing):
    results: list[CheckResult] = []
    doctor_steps._add_active_smb_conf_results("[global]\n    netbios name = HOME\n" + sections, "", results.append)
    failures = [r.message for r in results if r.status == "FAIL"]
    assert len(failures) == len(failing)
    for message, name in zip(failures, failing):
        assert message.startswith(f"Macs cannot open share {name!r}: the device stores the name with its "
                                  "characters split into parts")
        assert message.endswith(
            'run "Install / Update Samba" in the macOS app, or tcapsule deploy from the command line')
    assert any(r.message.startswith("active Samba share names:") for r in results if r.status == "INFO")


class DoctorHelperTests(unittest.TestCase):
    def scope_snapshot(self, *, hostname="home.local", addresses=("fe80::40%18",), port=445):
        record = BonjourResolvedService("Home", hostname, "_smb._tcp.local.", port=port, ipv6=list(addresses), fullname="Home._smb._tcp.local.")
        instance = BonjourServiceInstance(record.service_type, record.name, record.fullname)
        return BonjourDiscoverySnapshot(instances=[instance], resolved=[record])

    def test_direct_smb_scope_alternatives_pin_authentication_to_the_working_scope(self):
        for successful in (True, False):
            with self.subTest(successful=successful):
                sink = DoctorSink(None, {})
                errors = {"fe80::40%17": "timeout", "fe80::40%18": None if successful else "no peer"}
                with (
                    mock.patch.object(doctor_steps, "select_route_to_address", return_value=RouteSelection("available")),
                    mock.patch.object(doctor_steps, "scoped_tcp_connect_errors", return_value=errors) as probe,
                    mock.patch.object(doctor_steps, "_add_remote_service_socket_debug") as debug,
                ):
                    state = doctor_steps._doctor_check_direct_smb_port(
                        SimpleNamespace(host="10.0.1.1"),
                        mock.Mock(),
                        ("fe80::40%17", "fe80::40%18"),
                        sink,
                    )
                probe.assert_called_once_with(["fe80::40%17", "fe80::40%18"], 445)
                self.assertEqual([result.status for result in sink.results], ["PASS" if successful else "FAIL"])
                self.assertEqual(state.reachable_addresses, ("fe80::40%18",) if successful else ())
                self.assertEqual(debug.called, not successful)
                if successful:
                    config = AppConfig(values={"TC_HOST": "10.0.1.1"})
                    targets = doctor_steps._doctor_smb_client_targets(config, None, None, state.reachable_addresses)
                    groups = doctor_steps._authenticated_smb_target_groups(targets, state.reachable_addresses)
                    self.assertEqual([target.ip_address for _family, group in groups for target in group], ["fe80::40%18"])

    def test_port_445_beside_a_block_is_a_finding_only_when_an_address_answered(self):
        # The block already says why this program's connects fail, a second
        # address that timed out included; a refused port is the device's.
        no_route = "[Errno 65] No route to host"
        for blocked, second, status in (
            (True, no_route, "SKIP"), (True, "timed out", "SKIP"), (True, "[Errno 61] Connection refused", "FAIL"),
            (True, None, "PASS"), (False, "timed out", "FAIL"),
        ):
            with self.subTest(blocked=blocked, second=second):
                sink = DoctorSink(None, {})
                sink.local_network_blocked = blocked
                errors = {"10.0.1.1": no_route, "169.254.3.4": second}
                with (
                    mock.patch.object(doctor_steps, "select_route_to_address", return_value=RouteSelection("available")),
                    mock.patch.object(doctor_steps, "check_smb_port", side_effect=lambda address: CheckResult(
                        "WARN" if errors[address] else "PASS", "port 445", {"error": errors[address]})),
                    mock.patch.object(doctor_steps, "_add_remote_service_socket_debug"),
                ):
                    doctor_steps._doctor_check_direct_smb_port(
                        SimpleNamespace(host="10.0.1.1"), mock.Mock(), tuple(errors), sink,
                    )
                self.assertEqual([result.status for result in sink.results], [status])

    def test_unscoped_link_local_is_bounded_across_client_interfaces(self):
        sink = DoctorSink(None, {})
        errors = {"fe80::40%en0": "timeout", "fe80::40%en1": None}
        with (
            mock.patch.object(doctor_steps, "local_interface_addresses", return_value=("fe80::1%en0", "fe80::1%en1")),
            mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", side_effect=lambda name: {"en0": 17, "en1": 18}[name]),
            mock.patch.object(doctor_steps, "select_route_to_address", return_value=RouteSelection("available")),
            mock.patch.object(doctor_steps, "scoped_tcp_connect_errors", return_value=errors) as probe,
        ):
            state = doctor_steps._doctor_check_direct_smb_port(
                SimpleNamespace(host="10.0.1.1"), mock.Mock(), ("fe80::40",), sink,
            )
        probe.assert_called_once_with(["fe80::40%en0", "fe80::40%en1"], 445)
        self.assertEqual(state.observed_addresses, ("fe80::40",))
        self.assertEqual(state.reachable_addresses, ("fe80::40%en1",))

    def test_unscoped_link_local_without_client_scope_fails_as_untested(self):
        sink = DoctorSink(None, {})
        with mock.patch.object(doctor_steps, "local_interface_addresses", return_value=()):
            state = doctor_steps._doctor_check_direct_smb_port(
                SimpleNamespace(host="10.0.1.1"), mock.Mock(), ("fe80::40",), sink,
            )
        self.assertEqual(state.testable_addresses, ())
        self.assertEqual(sink.results[-1].status, "FAIL")
        self.assertIn("no usable client route or IPv6 scope", sink.results[-1].message)

    def test_ipv4_ipv6_and_dual_stack_tcp_outcome_matrix(self):
        cases = {
            "ipv4-pass": (("10.0.0.2",), {}, {"10.0.0.2": None}, False, ["PASS"]),
            "ipv4-fail": (("10.0.0.2",), {}, {"10.0.0.2": "timed out"}, True, ["FAIL"]),
            "ipv6-pass": (("fd00::2",), {}, {"fd00::2": None}, False, ["PASS"]),
            "ipv6-fail": (("fd00::2",), {}, {"fd00::2": "timed out"}, True, ["FAIL"]),
            "dual-pass": (("10.0.0.2", "fd00::2"), {}, {"10.0.0.2": None, "fd00::2": None}, False, ["PASS", "PASS"]),
            "dual-fail": (("10.0.0.2", "fd00::2"), {}, {"10.0.0.2": "timed out", "fd00::2": "timed out"}, True, ["FAIL", "FAIL"]),
            "dual-degraded": (("10.0.0.2", "fd00::2"), {}, {"10.0.0.2": None, "fd00::2": "timed out"}, False, ["PASS", "WARN"]),
            "dual-unrouted-v4": (("10.0.0.2", "fd00::2"), {"10.0.0.2": "no route"}, {"fd00::2": None}, False, ["INFO", "PASS"]),
        }
        for name, (addresses, unavailable, tcp, fatal, statuses) in cases.items():
            with self.subTest(name=name):
                sink = DoctorSink(None, {})

                def route(address):
                    error = unavailable.get(address)
                    return RouteSelection("unavailable", error=error) if error else RouteSelection("available")

                def port(address):
                    error = tcp[address]
                    return CheckResult(
                        "PASS" if error is None else "WARN",
                        f"SMB {'reachable' if error is None else 'not reachable'} at {address}:445",
                        {} if error is None else {"error": error},
                    )

                with (
                    mock.patch.object(doctor_steps, "select_route_to_address", side_effect=route),
                    mock.patch.object(doctor_steps, "check_smb_port", side_effect=port),
                    mock.patch.object(doctor_steps, "_add_remote_service_socket_debug"),
                ):
                    doctor_steps._doctor_check_direct_smb_port(
                        SimpleNamespace(host="10.0.0.2"), mock.Mock(), addresses, sink,
                    )
                self.assertEqual([result.status for result in sink.results], statuses)
                self.assertEqual(sink.fatal(), fatal)

    def test_bonjour_finds_this_device_by_the_mac_ssh_reached_then_the_read_then_the_saved_one(self):
        def inputs(saved="", reading=None):
            return SimpleNamespace(config=AppConfig(values={"TC_HOST": "10.0.1.1", "TC_AIRPORT_MAC": saved}),
                                   device_reading=reading)

        probed, read, saved = "02:00:00:00:00:01", "02:00:00:00:00:02", "02:00:00:00:00:03"
        good_read = AirportAcpReading(password_matches=True, airport_mac=read)
        cases = [
            ("the device SSH reached", inputs(saved, good_read), probed, probed),
            ("the read that took the password", inputs(saved, good_read), None, read),
            # A read the password did not open says nothing about which device it is.
            ("the saved MAC", inputs(saved.upper().replace(":", "-"),
                                     AirportAcpReading(password_matches=False, airport_mac=read)), None, saved),
            ("none", inputs("not-a-mac"), None, None),
        ]
        for label, given, probe_mac, expected in cases:
            with self.subTest(label):
                self.assertEqual(doctor_steps._doctor_airport_mac(given, probe_mac), expected)

    def test_bonjour_merge_preserves_same_link_local_address_on_two_interfaces(self):
        results = []
        with (
            mock.patch.object(doctor_steps, "build_bonjour_expected_identity", return_value=BonjourExpectedIdentity("Home", "home", None)),
            mock.patch.object(
                doctor_steps,
                "discover_smb_services_detailed",
                return_value=(self.scope_snapshot(addresses=("fe80::40%17", "fe80::40%18")), None, None),
            ) as browse,
            mock.patch("timecapsulesmb.checks.bonjour.resolve_host_ips", return_value=()),
            mock.patch("timecapsulesmb.discovery.bonjour.command_exists", return_value=False),
            # A targeted resolve that nothing answers, as on a network without the device.
            mock.patch.object(doctor_steps, "resolve_smb_instance",
                              return_value=(None, CheckResult("FAIL", "could not resolve service target"))),
        ):
            result = doctor_steps._add_bonjour_results(
                AppConfig(values={"TC_HOST": "10.0.1.1"}), None,
                skip_bonjour=False, add_result=results.append, afp=None,
            )
        self.assertEqual(browse.call_count, 1)
        self.assertFalse(any(item.status == "FAIL" for item in results), results)
        self.assertEqual(result.instance, "Home")
        self.assertEqual(result.addresses, ("fe80::40%17", "fe80::40%18"))

    def test_parse_xattr_tdb_paths_ignores_comments_and_preserves_multiple_paths(self) -> None:
        smb_conf = """
        [global]
          # xattr_tdb:file = /mnt/Memory/bad.tdb
          ; xattr_tdb:file = /mnt/Memory/also-bad.tdb
          xattr_tdb:file = /Volumes/dk2/.samba4/private/xattr.tdb
          XATTR_TDB:FILE=/Volumes/dk3/.samba4/private/xattr.tdb
        """

        self.assertEqual(
            parse_xattr_tdb_paths(smb_conf),
            [
                "/Volumes/dk2/.samba4/private/xattr.tdb",
                "/Volumes/dk3/.samba4/private/xattr.tdb",
            ],
        )

    def test_parse_active_netbios_name_returns_first_non_comment_value_case_insensitively(self) -> None:
        smb_conf = """
        [global]
          ; netbios name = Ignored
          NETBIOS NAME = KitchenCapsule
          netbios name = Other
        """

        self.assertEqual(parse_active_netbios_name(smb_conf), "KitchenCapsule")

    def test_parse_active_share_names_skips_global_and_empty_sections(self) -> None:
        smb_conf = """
        [global]
        [Data]
        [ Time Machine ]
        []
        [GLOBAL]
        """

        self.assertEqual(parse_active_share_names(smb_conf), ["Data", "Time Machine"])

    def test_parse_active_share_names_collapses_whitespace_like_samba(self) -> None:
        # Samba compresses each whitespace run in a section name to one space,
        # so these sections serve "Nicholas McBride's Time Ca" and "Time Machine".
        smb_conf = "[Nicholas  McBride's Time Ca]\n  path = /Volumes/dk2/ShareRoot\n[\tTime \t Machine ]\n"

        self.assertEqual(parse_active_share_names(smb_conf), ["Nicholas McBride's Time Ca", "Time Machine"])

    def test_parse_active_share_names_keeps_single_spaces_and_other_characters(self) -> None:
        smb_conf = "[Data (dk3)]\n[Café Disk]\n"

        self.assertEqual(parse_active_share_names(smb_conf), ["Data (dk3)", "Café Disk"])

    def test_parse_active_shares_tracks_section_paths(self) -> None:
        smb_conf = """
        [global]
          path = /ignored/global
        [Data]
          path = /Volumes/dk2/ShareRoot
        [ Time Machine ]
          comment = backups
          path = /Volumes/dk3
        [Empty]
        """

        self.assertEqual(
            parse_active_shares(smb_conf),
            [
                SmbShare("Data", "/Volumes/dk2/ShareRoot"),
                SmbShare("Time Machine", "/Volumes/dk3"),
                SmbShare("Empty", None),
            ],
        )

    def test_the_payload_is_the_folder_that_holds_the_shares_xattr_database(self) -> None:
        def parse(xattr_tdb: str, log_file: str = "/mnt/Memory/samba4/var/log.smbd") -> str | None:
            return parse_active_payload_dir(
                f"[global]\n  log file = {log_file}\n[Data]\n  path = /Volumes/dk3/ShareRoot\n  {xattr_tdb}\n")

        # Wherever the log is: RAM, or the payload with debug logging on.
        for log_file in ("/mnt/Memory/samba4/var/log.smbd", "/Volumes/dk2/.samba4/logs/log.smbd"):
            self.assertEqual(parse("xattr_tdb:file = /Volumes/dk2/.samba4/private/xattr.tdb", log_file),
                             "/Volumes/dk2/.samba4")
        # Version 1 wrote the path relative to the share's folder.
        self.assertEqual(parse("xattr_tdb:file = /Volumes/dk2/ShareRoot/../samba4/private/xattr.tdb"),
                         "/Volumes/dk2/samba4")
        for unknown in ("", "xattr_tdb:file =", "xattr_tdb:file = private/xattr.tdb",
                        "xattr_tdb:file = /Volumes/dk2/.samba4/xattr.tdb",
                        "# xattr_tdb:file = /Volumes/dk2/.samba4/private/xattr.tdb"):
            self.assertIsNone(parse(unknown), unknown)

    def runtime_identity(self, host_label: str = "timecapsulesamba4") -> RuntimeNamingIdentityProbeResult:
        return RuntimeNamingIdentityProbeResult(
            system_name="Time Capsule",
            hostname=host_label,
            mdns_instance_name="Time Capsule",
            mdns_host_label=host_label,
            netbios_name="TimeCapsule",
            detail="ok",
        )

    def test_doctor_smb_servers_uses_probed_host_label(self) -> None:
        base_values = {"TC_HOST": "root@10.0.1.99"}
        self.assertEqual(
            doctor_smb_servers(AppConfig.from_values(base_values), None, self.runtime_identity()),
            ["timecapsulesamba4.local", "10.0.1.99"],
        )
        self.assertEqual(
            doctor_smb_servers(AppConfig.from_values(base_values), None),
            ["10.0.1.99"],
        )

    def test_doctor_smb_servers_orders_probed_bonjour_then_ssh_host_and_deduplicates(self) -> None:
        values = {
            "TC_HOST": "root@10.0.1.99",
        }
        target = BonjourServiceTarget("Time Capsule Samba 4", "timecapsulesamba4.local", 445)

        self.assertEqual(
            doctor_smb_servers(AppConfig.from_values(values), target, self.runtime_identity()),
            ["timecapsulesamba4.local", "10.0.1.99"],
        )


if __name__ == "__main__":
    unittest.main()
