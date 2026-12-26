from __future__ import annotations

import errno
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from tests.acp_replies import acp_ran
from timecapsulesmb.services import set_ssh
from timecapsulesmb.integrations import acp
from timecapsulesmb.transport.ssh import SshAuthenticationError, SshConnection


def ssh_result(returncode: int, stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["ssh"], returncode, stdout=stdout, stderr="")


class FakeSocket:
    def __init__(self, response: bytes) -> None:
        self._response = bytearray(response)
        self.sent = b""
        self.closed = False
        self.timeout: float | None = None

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def recv(self, size: int) -> bytes:
        chunk = bytes(self._response[:size])
        del self._response[:size]
        return chunk

    def close(self) -> None:
        self.closed = True


def successful_setprop_response() -> bytes:
    return (
        acp._compose_header(command=acp.COMMAND_SETPROP)
        + acp._compose_property_element(None, None)
    )


def response_with_header_version(response: bytes, version: int) -> bytes:
    header = response[:acp.HEADER.size]
    body = response[acp.HEADER.size:]
    (
        magic,
        _old_version,
        _old_checksum,
        body_checksum,
        body_size,
        flags,
        unused,
        command,
        error_code,
        key,
    ) = acp.HEADER.unpack(header)
    checksum_input = acp.HEADER.pack(
        magic,
        version,
        0,
        body_checksum,
        body_size,
        flags,
        unused,
        command,
        error_code,
        key,
    )
    rewritten_header = acp.HEADER.pack(
        magic,
        version,
        acp._adler32_i32(checksum_input),
        body_checksum,
        body_size,
        flags,
        unused,
        command,
        error_code,
        key,
    )
    return rewritten_header + body


class ACPTests(unittest.TestCase):
    def test_header_key_matches_legacy_acp_algorithm(self) -> None:
        self.assertEqual(
            acp._generate_acp_header_key("password").hex(),
            "7e588b76b36e272b0cac857d868ab5173e09c835f431657f3c9cb56d969aa507",
        )

    def test_compose_int_property_element(self) -> None:
        self.assertEqual(
            acp._compose_property_element("dbug", 0x3000).hex(),
            "64627567000000000000000400003000",
        )

    def test_set_dbug_sends_self_contained_python3_acp_request(self) -> None:
        fake_socket = FakeSocket(successful_setprop_response())
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket) as create_mock:
            acp.set_dbug("10.0.0.2", "pw", "0x3000")

        create_mock.assert_called_once_with(("10.0.0.2", acp.ACP_PORT), timeout=25.0)
        self.assertIn(b"dbug", fake_socket.sent)
        self.assertIn(b"\x00\x00\x30\x00", fake_socket.sent)
        self.assertTrue(fake_socket.closed)

    def test_reboot_sets_acrb_property(self) -> None:
        fake_socket = FakeSocket(successful_setprop_response())
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            acp.reboot("10.0.0.2", "pw")

        self.assertIn(b"acRB", fake_socket.sent)
        self.assertIn(b"\x00\x00\x00\x00", fake_socket.sent)

    def test_flash_firmware_bank_sends_primary_command_with_raw_payload(self) -> None:
        response = acp._compose_header(command=acp.COMMAND_FLASH_PRIMARY, payload=b"accepted") + b"accepted"
        fake_socket = FakeSocket(response)
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            result = acp.flash_firmware_bank("10.0.0.2", "pw", b"raw-bank")

        self.assertEqual(result.command, acp.COMMAND_FLASH_PRIMARY)
        self.assertEqual(result.reply_body, b"accepted")
        self.assertIn(b"raw-bank", fake_socket.sent)

    def test_flash_firmware_bank_tells_on_sending_only_once_acpd_takes_the_connection(self) -> None:
        response = acp._compose_header(command=acp.COMMAND_FLASH_PRIMARY, payload=b"accepted") + b"accepted"
        fake_socket = FakeSocket(response)
        sent_before: list[bytes] = []
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            acp.flash_firmware_bank("10.0.0.2", "pw", b"raw-bank", on_sending=lambda: sent_before.append(fake_socket.sent))

        # Called once, before any byte of the write went out.
        self.assertEqual(sent_before, [b""])
        self.assertIn(b"raw-bank", fake_socket.sent)

        # A refused connection sends nothing and never calls it.
        called: list[bool] = []
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection",
                        side_effect=ConnectionRefusedError(61, "Connection refused")):
            with self.assertRaises(acp.ACPConnectionError) as raised:
                acp.flash_firmware_bank("10.0.0.2", "pw", b"raw-bank", on_sending=lambda: called.append(True))
        self.assertEqual(called, [])
        self.assertIn("Could not connect to ACP on 10.0.0.2", str(raised.exception))

    def test_a_connection_that_could_not_be_made_is_told_from_one_that_got_no_answer(self) -> None:
        # Turning SSH on tries again, or blames this Mac, only when nothing was sent.
        connect = "timecapsulesmb.integrations.acp.socket.create_connection"
        no_route = OSError(errno.EHOSTUNREACH, "No route to host")
        with mock.patch(connect, side_effect=no_route), \
                mock.patch("timecapsulesmb.transport.local.sys.platform", "darwin"), \
                mock.patch("timecapsulesmb.transport.local.looked_for_device", return_value=False), \
                self.assertRaises(acp.ACPConnectError) as raised:
            acp.set_dbug("10.0.0.2", "pw", acp.DBUG_SSH_VALUE)
        self.assertEqual(raised.exception.error, f"[Errno {errno.EHOSTUNREACH}] No route to host, without looking for the device")
        self.assertIn(raised.exception.error, str(raised.exception))
        with mock.patch(connect, return_value=FakeSocket(b"")), self.assertRaises(acp.ACPConnectionError) as raised:
            acp.set_dbug("10.0.0.2", "pw", acp.DBUG_SSH_VALUE)
        self.assertNotIsInstance(raised.exception, acp.ACPConnectError)

    def test_flash_firmware_bank_closes_the_socket_when_the_send_fails(self) -> None:
        fake_socket = FakeSocket(b"")
        fake_socket.sendall = mock.Mock(side_effect=BrokenPipeError(32, "Broken pipe"))  # type: ignore[method-assign]
        called: list[bool] = []
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            with self.assertRaisesRegex(acp.ACPConnectionError, "ACP send failed"):
                acp.flash_firmware_bank("10.0.0.2", "pw", b"raw-bank", on_sending=lambda: called.append(True))
        # The connection was taken, so the caller heard the write start.
        self.assertEqual(called, [True])
        self.assertTrue(fake_socket.closed)

    def test_flash_firmware_bank_rejects_bad_reply_body_checksum(self) -> None:
        response = acp._compose_header(command=acp.COMMAND_FLASH_PRIMARY, payload=b"accepted") + b"acceptEd"
        fake_socket = FakeSocket(response)
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            with self.assertRaises(acp.ACPProtocolError) as raised:
                acp.flash_firmware_bank("10.0.0.2", "pw", b"raw-bank")

        self.assertIn("body checksum mismatch", str(raised.exception))

    def test_flash_firmware_bank_reports_a_refused_write_without_blaming_the_password(self) -> None:
        response = acp._compose_header(command=acp.COMMAND_FLASH_PRIMARY, error_code=-0x6722)
        fake_socket = FakeSocket(response)
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            with self.assertRaises(acp.ACPError) as raised:
                acp.flash_firmware_bank("10.0.0.2", "pw", b"raw-bank")

        self.assertNotIsInstance(raised.exception, acp.ACPAuthError)
        self.assertIn("ACPd refused the firmware write with error_code", str(raised.exception))
        self.assertNotIn("password", str(raised.exception))

    def test_nonzero_acp_response_is_auth_error(self) -> None:
        response = acp._compose_header(command=acp.COMMAND_SETPROP, error_code=-0x1234)
        fake_socket = FakeSocket(response)
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            with self.assertRaises(acp.ACPAuthError) as exc:
                acp.set_dbug("10.0.0.2", "wrong", "0x3000")

        self.assertIn("-0x1234", str(exc.exception))
        self.assertIn("wrong AirPort admin password", str(exc.exception))

    def test_get_property_int_validates_sized_reply_body_checksum(self) -> None:
        body = acp._compose_property_element("dbug", 0x3000)
        response = acp._compose_header(command=acp.COMMAND_GETPROP, payload=body) + body
        fake_socket = FakeSocket(response)
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            value = acp.get_property_int("10.0.0.2", "pw", "dbug")

        self.assertEqual(value, 0x3000)

    def test_get_property_int_rejects_bad_sized_reply_body_checksum(self) -> None:
        body = acp._compose_property_element("dbug", 0x3000)
        corrupted = bytearray(body)
        corrupted[-1] ^= 0x01
        response = acp._compose_header(command=acp.COMMAND_GETPROP, payload=body) + bytes(corrupted)
        fake_socket = FakeSocket(response)
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
            with self.assertRaises(acp.ACPProtocolError) as raised:
                acp.get_property_int("10.0.0.2", "pw", "dbug")

        self.assertIn("body checksum mismatch", str(raised.exception))

    def device_reply_elements(self) -> bytes:
        # What both device families sent for syUT, raM2 and waMA (2026-10-08):
        # raM2 does not exist there, and the names after it still answer.
        return (
            acp._compose_property_element("syUT", 0x88AA)
            + acp._compose_property_element("raM2", struct.pack(">i", -0x1A37), flags=1)
            + acp._compose_property_element("waMA", bytes.fromhex("020000000001"))
            + acp._compose_property_element(None, None)
        )

    def test_get_properties_keeps_reading_past_a_failed_name(self) -> None:
        elements = self.device_reply_elements()
        replies = {
            "streamed": acp._compose_header(command=acp.COMMAND_GETPROP) + elements,
            "sized body": acp._compose_header(command=acp.COMMAND_GETPROP, payload=elements) + elements,
        }
        for shape, response in replies.items():
            with self.subTest(shape=shape):
                fake_socket = FakeSocket(response)
                with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=fake_socket):
                    values = acp.get_properties("10.0.0.2", "pw", ("syUT", "raM2", "waMA"))

                self.assertEqual(values["syUT"], struct.pack(">I", 0x88AA))
                self.assertEqual(values["waMA"], bytes.fromhex("020000000001"))
                self.assertIsInstance(values["raM2"], acp.ACPPropertyError)
                self.assertIn("-0x1a37", str(values["raM2"]))
                # One request names all three properties.
                request = fake_socket.sent[acp.HEADER.size:]
                self.assertEqual([request[i:i + 4] for i in range(0, len(request), 16)], [b"syUT", b"raM2", b"waMA"])
                self.assertTrue(fake_socket.closed)

    def test_get_properties_stops_once_every_asked_name_has_answered(self) -> None:
        # A streamed reply without the end marker: reading on for it would wait
        # until the connection drops.
        response = (
            acp._compose_header(command=acp.COMMAND_GETPROP)
            + acp._compose_property_element("syUT", 0x88AA)
            + acp._compose_property_element("waMA", bytes.fromhex("020000000001"))
        )
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=FakeSocket(response)):
            values = acp.get_properties("10.0.0.2", "pw", ("syUT", "waMA"))
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=FakeSocket(response)):
            uptime = acp.get_property_int("10.0.0.2", "pw", "syUT")

        self.assertEqual(values, {"syUT": struct.pack(">I", 0x88AA), "waMA": bytes.fromhex("020000000001")})
        self.assertEqual(uptime, 0x88AA)

    def test_get_properties_reads_a_forwarded_port_and_names_it_when_it_fails(self) -> None:
        # A forward to the device's ACP listens on a free local port.
        response = acp._compose_header(command=acp.COMMAND_GETPROP) + acp._compose_property_element("syUT", 0x10)
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=FakeSocket(response)) as create:
            values = acp.get_properties("127.0.0.1", "pw", ("syUT",), timeout=15, port=61234)
        create.assert_called_once_with(("127.0.0.1", 61234), timeout=15)
        self.assertEqual(values, {"syUT": struct.pack(">I", 0x10)})

        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", side_effect=ConnectionRefusedError("refused")):
            with self.assertRaises(acp.ACPConnectionError) as raised:
                acp.get_properties("127.0.0.1", "pw", ("syUT",), port=61234)
        self.assertIn("127.0.0.1:61234", str(raised.exception))

    def test_get_properties_reports_a_rejected_password(self) -> None:
        response = acp._compose_header(command=acp.COMMAND_GETPROP, error_code=-0x10)
        with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=FakeSocket(response)):
            with self.assertRaises(acp.ACPAuthError):
                acp.get_properties("10.0.0.2", "wrong", ("waMA",))

    def test_get_property_int_raises_for_a_failed_missing_or_misshaped_value(self) -> None:
        cases = {
            "failed": (self.device_reply_elements(), "raM2", acp.ACPPropertyError, "-0x1a37"),
            "missing": (acp._compose_property_element(None, None), "syUT", acp.ACPPropertyError, "was not returned"),
            "misshaped": (self.device_reply_elements(), "waMA", acp.ACPProtocolError, "returned 6 bytes, expected 4"),
        }
        for case, (elements, name, error, text) in cases.items():
            with self.subTest(case=case):
                response = acp._compose_header(command=acp.COMMAND_GETPROP) + elements
                with mock.patch("timecapsulesmb.integrations.acp.socket.create_connection", return_value=FakeSocket(response)):
                    with self.assertRaises(error) as raised:
                        acp.get_property_int("10.0.0.2", "pw", name)
                self.assertIn(text, str(raised.exception))

    def test_bad_header_checksum_is_protocol_error(self) -> None:
        header = bytearray(acp._compose_header(command=acp.COMMAND_SETPROP))
        header[8] ^= 0x01
        with self.assertRaises(acp.ACPProtocolError):
            acp._parse_header(bytes(header))

    def test_unsupported_response_version_is_protocol_error(self) -> None:
        response = response_with_header_version(
            acp._compose_header(command=acp.COMMAND_SETPROP),
            0x00030002,
        )
        with self.assertRaises(acp.ACPProtocolError) as raised:
            acp._parse_header(response[:acp.HEADER.size])

        self.assertIn("unsupported version 0x30002", str(raised.exception))

    def test_disable_ssh_over_ssh_removes_dbug_with_device_acp(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        messages: list[str] = []
        with mock.patch("timecapsulesmb.device.command.run_ssh", return_value=acp_ran("")) as run_ssh_mock:
            set_ssh.disable_ssh_over_ssh(connection, log=messages.append)

        run_ssh_mock.assert_called_once_with(
            connection, mock.ANY, check=False, raise_no_answer=False, name="/usr/bin/acp remove dbug", timeout=30)
        # Nothing on the device ends the request early.
        self.assertIn("; /usr/bin/acp remove dbug; status=$?;", run_ssh_mock.call_args.args[1])
        self.assertEqual(messages, ["Removed 'dbug' via: /usr/bin/acp remove dbug"])

    def test_disable_ssh_over_ssh_failure_raises(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        with mock.patch("timecapsulesmb.device.command.run_ssh", return_value=acp_ran("nope", 1)) as run_ssh_mock:
            with self.assertRaisesRegex(RuntimeError, r"Failed to remove 'dbug' via on-device acp \(rc=1\)\. Output: nope"):
                set_ssh.disable_ssh_over_ssh(connection)

        run_ssh_mock.assert_called_once()

    def test_disable_ssh_over_ssh_treats_absent_dbug_as_success(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        messages: list[str] = []
        with mock.patch(
            "timecapsulesmb.device.command.run_ssh",
            return_value=acp_ran("### remove property error: -10", 22),
        ) as run_ssh_mock:
            set_ssh.disable_ssh_over_ssh(connection, log=messages.append)

        self.assertEqual(run_ssh_mock.call_args.kwargs["name"], "/usr/bin/acp remove dbug")
        self.assertEqual(messages, ["SSH debug flag 'dbug' already absent via: /usr/bin/acp remove dbug"])

    def test_disable_ssh_over_ssh_reports_bad_ssh_password_as_auth_failure(self) -> None:
        connection = SshConnection("root@10.0.0.2", "bad", "-o foo")
        with mock.patch(
            "timecapsulesmb.device.command.run_ssh",
            side_effect=SshAuthenticationError("root@device: Permission denied (password)."),
        ):
            with self.assertRaises(RuntimeError) as exc:
                set_ssh.disable_ssh_over_ssh(connection)

        self.assertEqual(str(exc.exception), "SSH authentication failed while trying to disable SSH over SSH.")

if __name__ == "__main__":
    unittest.main()
