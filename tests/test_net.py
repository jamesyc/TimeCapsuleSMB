from __future__ import annotations

import socket
import sys
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.core.net import (  # noqa: E402
    canonical_ssh_target,
    endpoint_host,
    ipv4_literal,
    parse_endpoint,
    ipv6_literal,
    is_link_local_ip,
    is_link_local_ipv4,
    is_link_local_ipv6,
    resolve_host_ips,
    resolve_host_ipv4s,
    resolve_host_ipv6s,
    same_scoped_ip,
    scoped_ip_literal,
    ipv6_scope_index,
)


class NetTests(unittest.TestCase):
    def test_endpoint_host_strips_supported_wrappers_users_paths_and_ports(self) -> None:
        cases = {
            "root@192.168.1.1:22": "192.168.1.1",
            "airport.local:445": "airport.local",
            "root@airport.local:22": "airport.local",
            "smb://admin@airport.local:445/share": "airport.local",
            "root@[fd00::2]:22": "fd00::2",
            "[fd00::2]:445": "fd00::2",
            "fd00::2": "fd00::2",
            " capsule.local. ": "capsule.local",
            "010.000.001.007": "10.0.1.7",
            # A link-local IPv6 target keeps the zone that makes it usable.
            "root@fe80::82ea:96ff:fee6:5868%en0": "fe80::82ea:96ff:fee6:5868%en0",
            "root@[fe80::1%en0]:22": "fe80::1%en0",
            "FE80:0000:0000:0000:82EA:96FF:FEE6:5868%en0": "fe80::82ea:96ff:fee6:5868%en0",
            "fe80::1%7": "fe80::1%7",
            # Other addresses never carry one.
            "fd00::2%en0": "fd00::2",
            "fe80::1": "fe80::1",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(endpoint_host(raw), expected)

    def test_parse_endpoint_splits_ipv4_and_scoped_ipv6_targets(self) -> None:
        cases = {
            "root@10.0.0.2": ("root", "10.0.0.2", None, None),
            "root@10.0.0.2:22": ("root", "10.0.0.2", 22, None),
            "root@10.0.0.2:ssh": ("root", "10.0.0.2:ssh", None, "ssh"),
            "capsule.local": ("", "capsule.local", None, None),
            "root@[fd00::2]:22": ("root", "fd00::2", 22, None),
            "root@fe80::1%en0": ("root", "fe80::1%en0", None, None),
            "root@[fe80::1%en0]:22": ("root", "fe80::1%en0", 22, None),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                endpoint = parse_endpoint(raw)
                self.assertEqual((endpoint.user, endpoint.host, endpoint.port, endpoint.invalid_port), expected)

    def test_canonical_ssh_target_adds_root_and_strips_default_port(self) -> None:
        self.assertEqual(canonical_ssh_target("10.0.0.2:22"), "root@10.0.0.2")
        self.assertEqual(canonical_ssh_target("admin@capsule.local:22"), "admin@capsule.local")
        self.assertEqual(canonical_ssh_target("root@[fd00::2]:22"), "root@fd00::2")
        self.assertEqual(canonical_ssh_target("root@10.0.0.2"), "root@10.0.0.2")
        self.assertEqual(canonical_ssh_target("010.000.000.002"), "root@10.0.0.2")
        self.assertEqual(canonical_ssh_target("fe80::1%en0"), "root@fe80::1%en0")
        self.assertEqual(canonical_ssh_target("root@[fe80::1%en0]:22"), "root@fe80::1%en0")

    def test_canonical_ssh_target_rejects_non_default_or_invalid_ports(self) -> None:
        with self.assertRaises(ValueError):
            canonical_ssh_target("root@10.0.0.2:2222")
        with self.assertRaises(ValueError):
            canonical_ssh_target("root@capsule.local:ssh")

    def test_ipv4_literal_accepts_zero_padded_ipv4_and_rejects_non_ipv4(self) -> None:
        self.assertEqual(ipv4_literal("010.000.001.007"), "10.0.1.7")
        self.assertIsNone(ipv4_literal("fe80::1"))
        self.assertIsNone(ipv4_literal("10.0.1.999"))
        self.assertIsNone(ipv4_literal("capsule.local"))

    def test_ipv6_literal_accepts_ipv6_and_rejects_non_ipv6(self) -> None:
        self.assertEqual(ipv6_literal("FD00::1"), "fd00::1")
        self.assertEqual(ipv6_literal("fe80::1%en0"), "fe80::1")
        self.assertIsNone(ipv6_literal("10.0.1.7"))
        self.assertIsNone(ipv6_literal("capsule.local"))

    def test_link_local_and_loopback_detection(self) -> None:
        self.assertTrue(is_link_local_ipv4("169.254.44.9"))
        self.assertFalse(is_link_local_ipv4("10.0.0.2"))
        self.assertTrue(is_link_local_ipv6("fe80::1"))
        self.assertTrue(is_link_local_ipv6("fe80::1%en0"))
        self.assertFalse(is_link_local_ipv6("fd00::1"))
        self.assertTrue(is_link_local_ip("169.254.44.9"))
        self.assertTrue(is_link_local_ip("fe80::1"))
        self.assertFalse(is_link_local_ip("10.0.0.2"))

    def test_resolve_host_ipv4s_deduplicates_and_normalizes(self) -> None:
        addrinfo = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("010.000.000.002", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.2", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("169.254.44.9", 0)),
        ]
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", return_value=addrinfo):
            self.assertEqual(resolve_host_ipv4s("capsule.local"), ("10.0.0.2", "169.254.44.9"))

    def test_resolve_host_ipv4s_returns_empty_on_resolution_failure(self) -> None:
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", side_effect=OSError("no dns")):
            self.assertEqual(resolve_host_ipv4s("capsule.local"), ())

    def test_a_name_the_idna_codec_refuses_resolves_to_nothing(self) -> None:
        # One word of 64 letters, a device name someone may type: Python's
        # getaddrinfo refuses to encode it (labels end at 63 bytes) with a
        # UnicodeError, before asking DNS.
        refused = UnicodeError("encoding with 'idna' codec failed (UnicodeEncodeError: label too long)")
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", side_effect=refused) as getaddrinfo:
            self.assertEqual(resolve_host_ipv4s("a" * 64), ())
            self.assertEqual(resolve_host_ipv6s("a" * 64), ())
            self.assertEqual(resolve_host_ips("a" * 64), ())
        self.assertEqual(getaddrinfo.call_count, 4)
        # The codec's refusal, which the mock stands in for.
        with self.assertRaises(UnicodeError):
            ("a" * 64).encode("idna")

    def test_resolve_host_ipv6s_deduplicates_and_normalizes(self) -> None:
        addrinfo = [
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("FD00::2", 0, 0, 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("fd00::2", 0, 0, 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("fe80::1%en0", 0, 0, 4)),
        ]
        with (
            mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", return_value=addrinfo),
            mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", return_value=4),
            mock.patch("timecapsulesmb.core.net.socket.if_indextoname", return_value="en0"),
        ):
            self.assertEqual(resolve_host_ipv6s("capsule.local"), ("fd00::2", "fe80::1%en0"))

    def test_scoped_comparison_requires_matching_local_zones(self) -> None:
        with mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", side_effect=lambda name: {"en0": 17, "en1": 18}[name]):
            for left, right, expected in [
                ("fe80::1%en0", "fe80::1%17", True),
                ("fe80::1%en0", "fe80::1%18", False),
                ("fe80::1%en0", "fe80::1", False),
                ("fe80::1", "fe80::1", False),
                ("fe80::1%17", "fe80::2%17", False),
                ("fd00::1", "FD00::1", True),
                ("10.0.1.1", "10.0.1.1", True),
            ]:
                with self.subTest(left=left, right=right):
                    self.assertEqual(same_scoped_ip(left, right), expected)
        with mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", side_effect=OSError("gone")):
            self.assertIsNone(ipv6_scope_index("en0"))
            self.assertFalse(same_scoped_ip("fe80::1%en0", "fe80::1%en0"))
        for scope in ("0", "-1", "4294967296"):
            self.assertIsNone(ipv6_scope_index(scope))

    def test_sockaddr_scope_is_preserved_once_and_conflicts_are_rejected(self) -> None:
        with (
            mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", return_value=17),
            mock.patch("timecapsulesmb.core.net.socket.if_indextoname", return_value="en0"),
        ):
            self.assertEqual(scoped_ip_literal("fe80::1%en0", scope_id=17), "fe80::1%en0")
            self.assertEqual(scoped_ip_literal("fe80::1", scope_id=17), "fe80::1%en0")
            self.assertIsNone(scoped_ip_literal("fe80::1%18", scope_id=17))
        with mock.patch("timecapsulesmb.core.net.socket.if_indextoname", side_effect=OSError("gone")):
            self.assertEqual(scoped_ip_literal("fe80::1", scope_id=17), "fe80::1%17")

    def test_dns_deduplicates_equivalent_scopes_but_keeps_distinct_links(self) -> None:
        addresses = [("fe80::1%17", 0, 0, 0), ("fe80::1", 0, 0, 17), ("fe80::1", 0, 0, 18)]
        with (
            mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 0, "", address) for address in addresses]),
            mock.patch("timecapsulesmb.core.net.socket.if_indextoname", side_effect=lambda index: {17: "en0", 18: "en1"}[index]),
            mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", side_effect=lambda name: {"en0": 17, "en1": 18}[name]),
        ):
            self.assertEqual(resolve_host_ipv6s("capsule.local"), ("fe80::1%17", "fe80::1%en1"))

    def test_resolve_host_ips_preserves_ipv4_then_ipv6_order(self) -> None:
        with mock.patch("timecapsulesmb.core.net.resolve_host_ipv4s", return_value=("10.0.0.2",)):
            with mock.patch("timecapsulesmb.core.net.resolve_host_ipv6s", return_value=("fd00::2",)):
                self.assertEqual(resolve_host_ips("capsule.local"), ("10.0.0.2", "fd00::2"))


if __name__ == "__main__":
    unittest.main()
