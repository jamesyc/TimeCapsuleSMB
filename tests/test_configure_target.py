from __future__ import annotations

import unittest
from unittest import mock

from timecapsulesmb.core import net
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.discovery.bonjour import (
    AIRPORT_SERVICE,
    DEFAULT_BROWSE_TIMEOUT_SEC,
    BonjourDiscoveryError,
    BonjourDiscoverySnapshot,
    BonjourPermissionDenied,
    BonjourQueryDiagnostics,
    BonjourResolvedService,
)
from timecapsulesmb.discovery.models import BonjourFamilyDiscoveryAttempt
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.configure_target import (
    DeviceLinkLocalOnlyError,
    DeviceNameNotFoundError,
    DeviceNameSearchDeniedError,
    DeviceNameSearchFailedError,
    bonjour_record_from_selected_record,
    resolve_configure_target,
    typed_device_name,
)


def airport(name: str, mac: str, *, ipv4=(), ipv6=(), interface_index=None) -> BonjourResolvedService:
    return BonjourResolvedService(
        name, f"{name.replace(' ', '-')}.local.", "_airport._tcp.local.", port=5009,
        ipv4=list(ipv4), ipv6=list(ipv6), properties={"syAP": "119", "waMA": mac},
        fullname=f"{name}._airport._tcp.local.", interface_index=interface_index,
    )


class FakeBrowse:
    """Bonjour's AirPort browse: `records` and the browse's own `errors`, or `error` raised."""

    def __init__(self, *records: BonjourResolvedService, errors=None, error: Exception | None = None) -> None:
        self.records, self.errors, self.error, self.calls = list(records), dict(errors or {}), error, []

    def __call__(self, service, timeout):
        self.calls.append((service, timeout))
        if self.error is not None:
            raise self.error
        diagnostics = BonjourQueryDiagnostics(
            "dns-sd", [service], timeout, 0.1, len(self.records), len(self.records), errors=self.errors,
        )
        return BonjourDiscoverySnapshot([], self.records), diagnostics


def never_browse(*_args, **_kwargs):
    raise AssertionError("an address must not start a Bonjour browse")


class ConfigureTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        # Every address of a selected record answers ACP unless a test says
        # otherwise, so configure keeps the record's preferred address.
        patcher = mock.patch("timecapsulesmb.services.configure_target.tcp_connect_error", return_value=None)
        self.record_acp_probe = patcher.start()
        self.addCleanup(patcher.stop)

    def test_explicit_host_wins_over_selected_record_and_existing_config(self) -> None:
        record = BonjourResolvedService("Office", "office.local.", "_airport._tcp.local.", ipv4=["10.0.0.5"])

        target = resolve_configure_target(
            explicit_host="root@10.0.0.9",
            selected_record=record,
            existing={"TC_HOST": "root@10.0.0.2"},
            ssh_opts="",
        )

        self.assertEqual(target.host, "root@10.0.0.9")
        self.assertEqual(target.source, "explicit_host")
        self.assertIsNone(target.selected_record)

    def test_explicit_bare_host_is_canonicalized_before_validation(self) -> None:
        target = resolve_configure_target(
            explicit_host="10.0.0.9",
            selected_record=None,
            existing={},
            ssh_opts="",
        )

        self.assertEqual(target.host, "root@10.0.0.9")
        self.assertEqual(target.source, "explicit_host")

    def test_proxy_ssh_opts_are_rejected_before_any_name_lookup(self) -> None:
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", side_effect=AssertionError("must not resolve")):
            with self.assertRaises(ValueError) as raised:
                resolve_configure_target(
                    explicit_host="root@capsule.local",
                    selected_record=None,
                    existing={},
                    ssh_opts="-o ProxyJump=bastion",
                )

        self.assertIn("TC_SSH_OPTS must not use ProxyJump", str(raised.exception))

    def test_explicit_link_local_host_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as raised:
            resolve_configure_target(
                explicit_host="root@169.254.44.9",
                selected_record=None,
                existing={},
                ssh_opts="",
            )

        self.assertIn("Device SSH target host must not be a link-local address", str(raised.exception))

    def test_explicit_hostname_is_kept_without_a_name_lookup(self) -> None:
        # An AirPort's .local name also resolves to its 169.254 and fe80
        # addresses; the name is saved as typed and resolved at connect time.
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo") as getaddrinfo:
            resolution = resolve_configure_target(
                explicit_host="root@AirPort-Time-Capsule.local",
                selected_record=None,
                existing={},
                ssh_opts="",
            )

        self.assertEqual(resolution.host, "root@AirPort-Time-Capsule.local")
        self.assertEqual(resolution.source, "explicit_host")
        getaddrinfo.assert_not_called()

    def test_explicit_scoped_link_local_host_is_kept_with_its_zone(self) -> None:
        resolution = resolve_configure_target(
            explicit_host="FE80:0000:0000:0000:82EA:96FF:FEE6:5868%en0",
            selected_record=None,
            existing={},
            ssh_opts="",
        )

        self.assertEqual(resolution.host, "root@fe80::82ea:96ff:fee6:5868%en0")

    def test_explicit_unscoped_link_local_ipv6_host_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as raised:
            resolve_configure_target(explicit_host="root@fe80::1", selected_record=None, existing={}, ssh_opts="")

        self.assertIn("fe80::1 is a link-local IPv6 address without its interface", str(raised.exception))

    def test_existing_link_local_host_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as raised:
            resolve_configure_target(
                explicit_host="",
                selected_record=None,
                existing={"TC_HOST": "root@169.254.44.9"},
                ssh_opts="",
            )

        self.assertIn("Device SSH target host must not be a link-local address", str(raised.exception))

    def test_selected_record_refreshes_stale_existing_ip(self) -> None:
        record = BonjourResolvedService(
            "Office",
            "office.local.",
            "_airport._tcp.local.",
            ipv4=["10.0.0.80"],
            properties={"syAP": "119"},
            fullname="Office._airport._tcp.local.",
        )

        target = resolve_configure_target(
            explicit_host="",
            selected_record=record,
            existing={"TC_HOST": "root@10.0.0.2"},
            ssh_opts="",
        )

        self.assertEqual(target.host, "root@10.0.0.80")
        self.assertEqual(target.source, "selected_record")
        self.assertIs(target.selected_record, record)

    def test_existing_config_is_used_when_no_explicit_or_selected_host_exists(self) -> None:
        target = resolve_configure_target(
            explicit_host="",
            selected_record=None,
            existing={"TC_HOST": "root@10.0.0.2"},
            ssh_opts="",
        )

        self.assertEqual(target.host, "root@10.0.0.2")
        self.assertEqual(target.source, "existing_config")

    def test_link_local_only_selected_record_is_rejected_without_using_existing_config(self) -> None:
        record = BonjourResolvedService(
            "Office",
            "office.local.",
            "_airport._tcp.local.",
            ipv4=["169.254.108.120"],
            ipv6=["fe80::9272:40ff:fe07:36a2%7"],
        )

        self.record_acp_probe.return_value = "timed out"
        for existing in ({}, {"TC_HOST": "root@10.0.0.2"}):
            with self.subTest(existing=existing):
                with self.assertRaises(DeviceLinkLocalOnlyError) as raised:
                    resolve_configure_target(
                        explicit_host="",
                        selected_record=record,
                        existing=existing,
                        ssh_opts="",
                    )

                # Its own card, not a form field to fix.
                self.assertEqual(raised.exception.code, ErrorCode.DEVICE_LINK_LOCAL_ONLY)
                self.assertEqual(
                    raised.exception.message,
                    "Selected device only advertised link-local addresses, and none answered from this computer.",
                )
                self.assertEqual(
                    raised.exception.detail, "Addresses: 169.254.108.120, fe80::9272:40ff:fe07:36a2%7.",
                )

    def test_link_local_only_selected_record_uses_its_fe80_address_when_it_answers(self) -> None:
        record = BonjourResolvedService(
            "Office",
            "office.local.",
            "_airport._tcp.local.",
            ipv4=["169.254.108.120"],
            ipv6=["fe80::9272:40ff:fe07:36a2%7"],
        )

        resolution = resolve_configure_target(explicit_host="", selected_record=record, existing={}, ssh_opts="")

        self.assertEqual(resolution.host, "root@fe80::9272:40ff:fe07:36a2%7")
        self.assertEqual(resolution.source, "selected_record")
        # 169.254 is never tried.
        self.record_acp_probe.assert_called_once_with("fe80::9272:40ff:fe07:36a2%7", 5009)

    def test_selected_record_falls_back_to_fe80_when_its_lan_address_is_off_this_network(self) -> None:
        # The #368 record: the Mac is on 192.168.178.0/24, the AirPort got
        # 192.168.1.83 from another router on the same wire.
        record = BonjourResolvedService(
            "AirPort Time Capsule",
            "AirPort-Time-Capsule.local",
            "_airport._tcp.local.",
            ipv4=["192.168.1.83", "169.254.205.45"],
            ipv6=["FE80:0000:0000:0000:66A5:C3FF:FE60:FC22%en0"],
        )
        self.record_acp_probe.side_effect = lambda address, port: None if address.lower().startswith("fe80") else "timed out"

        resolution = resolve_configure_target(explicit_host="", selected_record=record, existing={}, ssh_opts="")

        self.assertEqual(resolution.host, "root@fe80::66a5:c3ff:fe60:fc22%en0")
        self.assertEqual(
            [call.args for call in self.record_acp_probe.call_args_list],
            [("192.168.1.83", 5009), ("FE80:0000:0000:0000:66A5:C3FF:FE60:FC22%en0", 5009)],
        )

    def test_selected_record_lan_address_wins_without_trying_fe80(self) -> None:
        record = BonjourResolvedService(
            "Office", "office.local.", "_airport._tcp.local.",
            ipv4=["169.254.1.2", "10.0.0.4"], ipv6=["fe80::4%en0"],
        )

        resolution = resolve_configure_target(explicit_host="", selected_record=record, existing={}, ssh_opts="")

        self.assertEqual(resolution.host, "root@10.0.0.4")
        self.record_acp_probe.assert_called_once_with("10.0.0.4", 5009)

    def test_selected_record_keeps_its_lan_address_when_nothing_answers(self) -> None:
        # Configure then reports the ACP failure for the LAN address, as before.
        record = BonjourResolvedService(
            "Office", "office.local.", "_airport._tcp.local.",
            ipv4=["10.0.0.4"], ipv6=["fe80::4%en0", "fe80::5"],
        )
        self.record_acp_probe.return_value = "timed out"

        resolution = resolve_configure_target(explicit_host="", selected_record=record, existing={}, ssh_opts="")

        self.assertEqual(resolution.host, "root@10.0.0.4")
        # A zoneless fe80 names no interface and is never tried.
        self.assertEqual(
            [call.args for call in self.record_acp_probe.call_args_list],
            [("10.0.0.4", 5009), ("fe80::4%en0", 5009)],
        )

    def test_explicit_and_saved_hosts_are_used_without_probing(self) -> None:
        record = BonjourResolvedService("Office", "office.local.", "_airport._tcp.local.", ipv4=["10.0.0.4"])

        explicit = resolve_configure_target(explicit_host="10.0.0.9", selected_record=record, existing={}, ssh_opts="")
        saved = resolve_configure_target(explicit_host="", selected_record=None, existing={"TC_HOST": "root@10.0.0.7"}, ssh_opts="")

        self.assertEqual((explicit.host, saved.host), ("root@10.0.0.9", "root@10.0.0.7"))
        self.record_acp_probe.assert_not_called()

    def test_explicit_host_is_used_for_link_local_only_selected_record(self) -> None:
        record = BonjourResolvedService("Office", "office.local.", "_airport._tcp.local.", ipv4=["169.254.108.120"])

        target = resolve_configure_target(
            explicit_host="root@10.0.0.9",
            selected_record=record,
            existing={},
            ssh_opts="",
        )

        self.assertEqual(target.host, "root@10.0.0.9")
        self.assertEqual(target.source, "explicit_host")

    def test_selected_record_describes_target_only_when_host_came_from_record(self) -> None:
        record = BonjourResolvedService(
            "Express",
            "express.local.",
            "_airport._tcp.local.",
            ipv4=["10.0.0.40"],
            properties={"syAP": "115"},
        )

        from_record = resolve_configure_target(explicit_host="", selected_record=record, existing={}, ssh_opts="")
        typed = resolve_configure_target(explicit_host="root@10.0.0.9", selected_record=record, existing={}, ssh_opts="")
        saved = resolve_configure_target(explicit_host="", selected_record=None, existing={"TC_HOST": "root@10.0.0.2"}, ssh_opts="")

        self.assertEqual(from_record.source, "selected_record")
        self.assertIs(from_record.selected_record, record)
        # A typed host may be another device, so configure gets none of the
        # record: not its syAP for the model check or identity, nor its MAC.
        self.assertEqual(typed.source, "explicit_host")
        self.assertIsNone(typed.selected_record)
        self.assertEqual(saved.source, "existing_config")
        self.assertIsNone(saved.selected_record)

    def test_jsonable_selected_record_is_parsed_for_resolution(self) -> None:
        record = bonjour_record_from_selected_record({
            "name": "Office",
            "hostname": "office.local.",
            "service_type": "_airport._tcp.local.",
            "port": 5009,
            "ipv4": ["10.0.0.80"],
            "properties": {"syAP": "119"},
            "fullname": "Office._airport._tcp.local.",
        })

        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.fullname, "Office._airport._tcp.local.")
        self.assertEqual(record.properties["syAP"], "119")


class TypedDeviceNameTests(unittest.TestCase):
    """Text typed as an address that is no address is the device's name as
    AirPort Utility shows it, and leads to the AirPort Bonjour finds by it."""

    def setUp(self) -> None:
        patcher = mock.patch("timecapsulesmb.services.configure_target.tcp_connect_error", return_value=None)
        self.record_acp_probe = patcher.start()
        self.addCleanup(patcher.stop)
        # No one-word test name is a hostname, wherever the tests run.
        patcher = mock.patch("timecapsulesmb.services.configure_target.resolve_host_ips", return_value=())
        self.resolve_host = patcher.start()
        self.addCleanup(patcher.stop)
        self.measurements: list[tuple[str, dict[str, object]]] = []
        self.stages: list[str] = []
        self.debug: dict[str, object] = {}
        self.callbacks = OperationCallbacks(
            set_stage=self.stages.append,
            add_debug_fields=self.debug.update,
            record_execution_measurement=lambda kind, **fields: self.measurements.append((kind, fields)),
        )

    def resolve(self, typed: str, browse, existing=None):
        return resolve_configure_target(
            explicit_host=typed, selected_record=None, existing=existing or {}, ssh_opts="", browse=browse,
            callbacks=self.callbacks,
        )

    def lookup(self) -> dict[str, object]:
        (kind, fields), = self.measurements
        self.assertEqual(kind, "device_name_lookup")
        self.assertIsInstance(fields.pop("browse_sec"), float)
        return fields

    def test_a_typed_name_resolves_to_that_airport(self) -> None:
        office = airport("Fred's AirPort Time Capsule", "80-EA-96-E7-F7-BC", ipv4=["192.168.1.20"])
        other = airport("Basement Express", "34-12-98-05-0C-C7", ipv4=["192.168.1.30"])
        browse = FakeBrowse(other, office)
        stages_at_probe: list[str] = []
        self.record_acp_probe.side_effect = lambda host, port: stages_at_probe.append(self.stages[-1])

        target = self.resolve("  Fred's AirPort Time Capsule ", browse)

        self.assertEqual(target.host, "root@192.168.1.20")
        self.assertEqual(target.source, "device_name")
        # The record goes on to configure, which checks the device's identity
        # by its MAC as for a device chosen from discovery.
        assert target.selected_record is not None
        self.assertEqual(target.selected_record.airport_mac, "80:ea:96:e7:f7:bc")
        # Discovery's browse: the name gets one search.
        self.assertEqual(browse.calls, [(AIRPORT_SERVICE, DEFAULT_BROWSE_TIMEOUT_SEC)])
        self.assertEqual(self.lookup(), {"result": "found", "airports_seen": 2})
        # The search is a step of its own; finding the address that answers
        # ACP follows it.
        self.assertEqual(self.stages, ["find_device_by_name", "select_target"])
        self.assertEqual(stages_at_probe, ["select_target"])
        # Telemetry keeps the record a failure later on can be read against.
        self.assertEqual(self.debug["selected_bonjour_record"]["name"], "Fred's AirPort Time Capsule")
        self.assertEqual(self.debug["selected_bonjour_record"]["ipv4"], ["192.168.1.20"])

    def test_a_name_of_one_word_is_a_name_when_it_resolves_as_no_hostname(self) -> None:
        browse = FakeBrowse(airport("GLaDOS", "80-EA-96-E7-F7-BC", ipv4=["10.0.0.4"]))
        stages_at_lookup: list[list[str]] = []
        self.resolve_host.side_effect = lambda name: stages_at_lookup.append(list(self.stages)) or ()

        target = self.resolve("GLaDOS", browse)

        self.assertEqual(target.host, "root@10.0.0.4")
        self.assertEqual(target.source, "device_name")
        self.resolve_host.assert_called_once_with("GLaDOS")
        # The hostname lookup, which can wait on DNS, is part of the search.
        self.assertEqual(stages_at_lookup, [["find_device_by_name"]])
        self.assertEqual(self.stages, ["find_device_by_name", "select_target"])

    def test_a_word_that_resolves_is_a_hostname(self) -> None:
        # A router's DNS may name the device by its DHCP name.
        self.resolve_host.return_value = ("10.0.0.9",)

        target = self.resolve("root@timecapsule", never_browse)

        self.assertEqual((target.host, target.source), ("root@timecapsule", "explicit_host"))
        # The lookup that found the hostname ran as the search's first step;
        # no search followed it.
        self.assertEqual((self.measurements, self.stages), ([], ["find_device_by_name", "select_target"]))

    def test_which_typed_text_is_a_name(self) -> None:
        self.assertEqual(typed_device_name("root@Fred's TC"), "Fred's TC")
        self.assertEqual(typed_device_name("Bob@Home TC"), "Bob@Home TC")
        self.assertEqual(typed_device_name("Bob's TC @ home"), "Bob's TC @ home")
        self.assertEqual(typed_device_name("root@Lars"), "Lars")
        self.assertEqual(typed_device_name("TommyWU的AirPort时间返回舱"), "TommyWU的AirPort时间返回舱")
        # Addresses, dotted hostnames and targets with a port or user are
        # never looked up, as names or as hostnames.
        for address in (
            "10.0.0.9", "root@10.0.0.9", "root@AirPort-Time-Capsule.local", "fe80::1%en0", "[fd00::2]", "tc:22",
            "admin@tc", "",
        ):
            with self.subTest(address=address):
                self.assertIsNone(typed_device_name(address))
        self.resolve_host.assert_has_calls([mock.call("Lars"), mock.call("TommyWU的AirPort时间返回舱")])
        self.assertEqual(self.resolve_host.call_count, 2)

    def test_names_compare_as_apple_compares_them_first(self) -> None:
        # mDNSResponder folds ASCII A-Z and nothing else.
        browse = FakeBrowse(
            airport("Office Capsule", "80-EA-96-E7-F7-BC", ipv4=["10.0.0.4"]),
            airport("Fred's TC", "34-12-98-05-0C-C7", ipv4=["10.0.0.5"]),
            airport("Fred’s TC", "34-12-98-05-0C-C8", ipv4=["10.0.0.6"]),
        )

        self.assertEqual(self.resolve("office CAPSULE", browse).host, "root@10.0.0.4")
        # Apple's match wins over a loose one, which would have made two.
        self.assertEqual(self.resolve("Fred's TC", browse).host, "root@10.0.0.5")
        self.assertEqual([fields["result"] for _, fields in self.measurements], ["found", "found"])

    def test_names_compare_as_a_person_types_them_where_apple_s_comparison_finds_none(self) -> None:
        browse = FakeBrowse(
            airport("Jaco’s Airport Extreme", "80-EA-96-E7-F7-BC", ipv4=["10.0.0.4"]),
            airport("Time Capsule", "34-12-98-05-0C-C7", ipv4=["10.0.0.5"]),
            airport("Été Capsule", "34-12-98-05-0C-C8", ipv4=["10.0.0.6"]),
        )

        for typed, host in (
            ("Jaco's Airport Extreme", "root@10.0.0.4"),  # a Mac keyboard's apostrophe
            ("Time Capsule", "root@10.0.0.5"),  # a space for a no-break space
            ("été  capsule", "root@10.0.0.6"),  # case beyond ASCII, a doubled space
        ):
            with self.subTest(typed=typed):
                self.assertEqual(self.resolve(typed, browse).host, host)
        self.assertEqual([fields["result"] for _, fields in self.measurements], ["found_loose"] * 3)

    def test_a_loose_match_of_two_airports_is_refused(self) -> None:
        browse = FakeBrowse(
            airport("été capsule", "80-EA-96-E7-F7-BC", ipv4=["10.0.0.4"]),
            airport("ÉTÉ CAPSULE", "34-12-98-05-0C-C7", ipv4=["10.0.0.5"]),
        )

        with self.assertRaises(DeviceNameNotFoundError):
            self.resolve("Été Capsule", browse)

        self.assertEqual(self.lookup(), {"result": "several", "airports_seen": 2})

    def test_one_airport_seen_on_two_interfaces_keeps_every_address(self) -> None:
        # The Mac's Wi-Fi and Ethernet both see the device: one AirPort, and
        # its first answering address wins as for a discovered device.
        wifi = airport("Office Capsule", "80-EA-96-E7-F7-BC", ipv6=["fe80::1%en1"], interface_index=6)
        ethernet = airport("Office Capsule", "80-EA-96-E7-F7-BC", ipv4=["10.0.0.4"], interface_index=4)

        target = self.resolve("Office Capsule", FakeBrowse(wifi, ethernet))

        self.assertEqual(target.host, "root@10.0.0.4")
        assert target.selected_record is not None
        self.assertEqual((list(target.selected_record.ipv4), list(target.selected_record.ipv6)), (["10.0.0.4"], ["fe80::1%en1"]))
        self.assertEqual(self.lookup(), {"result": "found", "airports_seen": 1})

    def test_an_unknown_name_names_the_airports_that_were_found(self) -> None:
        browse = FakeBrowse(
            airport("Office Capsule", "80-EA-96-E7-F7-BC", ipv4=["10.0.0.4"]),
            airport("Basement Express", "34-12-98-05-0C-C7", ipv4=["10.0.0.5"]),
        )

        with self.assertRaises(DeviceNameNotFoundError) as raised:
            self.resolve("root@Lars Time Capsule", browse, existing={"TC_HOST": "root@10.0.0.2"})

        self.assertEqual(raised.exception.code, ErrorCode.DEVICE_NAME_NOT_FOUND)
        self.assertEqual(raised.exception.message, "No AirPort on this network is named “Lars Time Capsule”.")
        self.assertEqual(raised.exception.detail, "AirPorts found: “Basement Express”, “Office Capsule”.")
        self.assertEqual(self.lookup(), {"result": "none", "airports_seen": 2})
        # Close is not the same: no AirPort is guessed at.
        with self.assertRaises(DeviceNameNotFoundError):
            self.resolve("Office Capsul", browse)

    def test_one_word_too_long_for_a_hostname_is_searched_for_as_a_name(self) -> None:
        # Python's getaddrinfo refuses a label over 63 bytes with a
        # UnicodeError; the word is then no hostname, and is searched for.
        self.resolve_host.side_effect = net.resolve_host_ips
        typed = "OfficeTimeCapsuleOfficeTimeCapsuleOfficeTimeCapsuleOfficeTimeCap"
        refused = UnicodeError("encoding with 'idna' codec failed (UnicodeEncodeError: label too long)")
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", side_effect=refused):
            with self.assertRaises(DeviceNameNotFoundError) as raised:
                self.resolve(typed, FakeBrowse(airport("Office Capsule", "80-EA-96-E7-F7-BC", ipv4=["10.0.0.4"])))

        self.assertEqual(raised.exception.message, f"No AirPort on this network is named “{typed}”.")
        self.assertEqual(self.lookup(), {"result": "none", "airports_seen": 1})

    def test_a_browse_that_finds_nothing_never_falls_back_to_the_saved_device(self) -> None:
        with self.assertRaises(DeviceNameNotFoundError) as raised:
            self.resolve("Lars Time Capsule", FakeBrowse(), existing={"TC_HOST": "root@10.0.0.2"})

        self.assertEqual(str(raised.exception), "No AirPort on this network is named “Lars Time Capsule”.")
        self.assertEqual(self.lookup(), {"result": "none", "airports_seen": 0})

    def test_the_named_airport_without_an_address_is_a_search_that_did_not_finish(self) -> None:
        # It answered the browse, but its address did not arrive in time: it
        # is there, so the user is not told no AirPort has the name.
        browse = FakeBrowse(
            airport("Office Capsule", "80-EA-96-E7-F7-BC"),
            airport("Basement Express", "34-12-98-05-0C-C7", ipv4=["10.0.0.5"]),
        )

        with self.assertRaises(DeviceNameSearchFailedError) as raised:
            self.resolve("Office Capsule", browse)

        self.assertEqual(
            str(raised.exception),
            "An AirPort named “Office Capsule” answered the search, but did not give its address in time.",
        )
        self.assertEqual(self.lookup(), {"result": "no_address", "airports_seen": 2})

    def test_two_airports_with_the_name_are_refused_rather_than_guessed(self) -> None:
        # Different networks on two interfaces: each kept its name.
        browse = FakeBrowse(
            airport("Office Capsule", "80-EA-96-E7-F7-BC", ipv4=["10.0.0.4"], interface_index=4),
            airport("Office Capsule", "34-12-98-05-0C-C7", ipv4=["192.168.1.4"], interface_index=6),
        )

        with self.assertRaises(DeviceNameNotFoundError) as raised:
            self.resolve("Office Capsule", browse)

        self.assertEqual(str(raised.exception), "More than one AirPort on this network is named “Office Capsule”.")
        self.record_acp_probe.assert_not_called()
        self.assertEqual(self.lookup(), {"result": "several", "airports_seen": 2})

    def test_a_named_airport_with_only_link_local_addresses_gets_its_own_error(self) -> None:
        # Bonjour found it, but neither address answers: the saved device is
        # never configured in its place.
        browse = FakeBrowse(
            airport("Office Capsule", "80-EA-96-E7-F7-BC", ipv4=["169.254.44.9"], ipv6=["fe80::1%en0"]),
        )
        self.record_acp_probe.return_value = "timed out"

        with self.assertRaises(DeviceLinkLocalOnlyError) as raised:
            self.resolve("Office Capsule", browse, existing={"TC_HOST": "root@10.0.0.2"})

        self.assertEqual(raised.exception.code, ErrorCode.DEVICE_LINK_LOCAL_ONLY)
        self.assertEqual(
            raised.exception.message,
            "The AirPort named “Office Capsule” only advertised link-local addresses, and none answered from this "
            "computer.",
        )
        self.assertEqual(raised.exception.detail, "Addresses: 169.254.44.9, fe80::1%en0.")
        # 169.254 is never tried; the fe80 address is.
        self.record_acp_probe.assert_called_once_with("fe80::1%en0", 5009)
        self.assertEqual(self.lookup()["result"], "found")

    def test_a_split_family_browse_that_failed_is_a_failed_search(self) -> None:
        # zeroconf, where dns-sd is not installed (the CLI on Linux, for a
        # one-word target): on a computer without IPv6 the IPv6 pass raised
        # and the IPv4 pass found nothing.
        failure = BonjourDiscoveryError([
            BonjourFamilyDiscoveryAttempt(family="ipv6", error="RuntimeError: No interfaces to listen on"),
        ])

        with self.assertRaises(DeviceNameSearchFailedError) as raised:
            self.resolve("Office Capsule", FakeBrowse(error=failure))

        self.assertEqual(raised.exception.code, ErrorCode.DEVICE_NAME_SEARCH_FAILED)
        self.assertIn("Could not search this network for an AirPort named “Office Capsule”", str(raised.exception))
        self.assertIn("No interfaces to listen on", str(raised.exception))
        self.assertEqual(self.lookup(), {"result": "search_failed", "airports_seen": 0})

    def test_a_dns_sd_error_beside_an_empty_result_is_a_failed_search(self) -> None:
        with self.assertRaises(DeviceNameSearchFailedError) as raised:
            self.resolve("Office Capsule", FakeBrowse(errors={"query": "Bonjour query error -65563"}))

        self.assertIn("Bonjour query error -65563", str(raised.exception))
        self.assertEqual(self.lookup()["result"], "search_failed")

    def test_a_browse_error_is_no_failure_when_airports_answered(self) -> None:
        browse = FakeBrowse(airport("Basement Express", "34-12-98-05-0C-C7", ipv4=["10.0.0.5"]), errors={"query": "late"})

        with self.assertRaises(DeviceNameNotFoundError):
            self.resolve("Office Capsule", browse)

        self.assertEqual(self.lookup(), {"result": "none", "airports_seen": 1})

    def test_a_local_network_denial_is_the_local_network_error(self) -> None:
        # The app and the CLI show the Local Network card for it, not a
        # missing device.
        denied = BonjourPermissionDenied("Bonjour query error -65570")

        with self.assertRaises(DeviceNameSearchDeniedError) as raised:
            self.resolve("Office Capsule", FakeBrowse(error=denied))

        self.assertEqual(raised.exception.code, ErrorCode.LOCAL_NETWORK_PERMISSION_DENIED)
        self.assertIs(raised.exception.__cause__, denied)
        self.assertEqual(self.lookup(), {"result": "denied", "airports_seen": 0})

    def test_a_cancelled_search_is_counted_as_cancelled(self) -> None:
        # The app cancels with SIGINT, which reaches the browse as KeyboardInterrupt.
        with self.assertRaises(KeyboardInterrupt):
            self.resolve("Office Capsule", FakeBrowse(error=KeyboardInterrupt()))

        self.assertEqual(self.lookup(), {"result": "cancelled", "airports_seen": 0})
        self.assertNotIn("selected_bonjour_record", self.debug)

    def test_an_unexpected_browse_error_is_counted_as_an_error(self) -> None:
        with self.assertRaises(OSError):
            self.resolve("Office Capsule", FakeBrowse(error=OSError("dns-sd: no such file")))

        self.assertEqual(self.lookup(), {"result": "error", "airports_seen": 0})

    def test_addresses_and_hostnames_never_start_a_browse(self) -> None:
        for typed in ("10.0.0.9", "root@10.0.0.9", "root@AirPort-Time-Capsule.local", "fe80::1%en0"):
            with self.subTest(typed=typed):
                self.assertEqual(self.resolve(typed, never_browse).source, "explicit_host")
        self.assertEqual((self.measurements, self.stages), ([], ["select_target"] * 4))
        self.resolve_host.assert_not_called()


if __name__ == "__main__":
    unittest.main()
