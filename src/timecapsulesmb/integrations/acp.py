from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import socket
import struct
import zlib

from timecapsulesmb.core.error_codes import CodedError, ErrorCode
from timecapsulesmb.core.net import ipv4_literal, ipv6_literal
from timecapsulesmb.transport import deadline
from timecapsulesmb.transport.local import connect_error_text, numeric_address


ACP_PORT = 5009
# Apple's on-device ACP client: a hard link to /sbin/ACPd in every NetBSD 4 and
# NetBSD 6 firmware. No firmware ships /usr/sbin/acp.
DEVICE_ACP_PATH = "/usr/bin/acp"
ACP_VERSION = 0x00030001
# Older TimeCapsule6,106 ACPd replies have been observed using 0x00030000.
SUPPORTED_ACP_RESPONSE_VERSIONS = frozenset((
    0x00000001,
    0x00030000,
    ACP_VERSION,
))
ACP_MAGIC = b"acpp"
ACP_STATIC_KEY = bytes.fromhex("5b6faf5d9d5b0e1351f2da1de7e8d673")

COMMAND_GETPROP = 0x14
COMMAND_SETPROP = 0x15
# ACPd also has command 5 for the secondary bank (and 6 for the bootloader),
# but both need the factory `diag` unlock, which shipping units cannot set.
# The secondary is rewritten through flashctl and dd instead (flash_workflow).
COMMAND_FLASH_PRIMARY = 0x03

# Minimal Python 3 ACP packet framing. Keep this file stdlib-only so configure
# can enable SSH without bootstrapping extra dependencies.
HEADER = struct.Struct("!4s8i12x32s48x")
PROPERTY_HEADER = struct.Struct("!4s2I")

DBUG_SSH_VALUE = 0x3000

LogCallback = Callable[[str], None]


class ACPError(CodedError, RuntimeError):
    """Base error for Apple ACP protocol operations. One that names no code
    gets one from the operation that hit it, by its stage."""


class ACPConnectionError(ACPError):
    """Raised when the device cannot be reached or closes the ACP connection."""


class ACPConnectError(ACPConnectionError):
    """The connection could not be made, so nothing was sent. `error` is why
    (transport.local.connect_error_text)."""

    def __init__(self, message: str, *, error: str) -> None:
        super().__init__(message)
        self.error = error


class ACPAuthError(ACPError):
    """Raised when the device rejects an authenticated ACP command."""

    code = ErrorCode.AUTH_FAILED


class ACPProtocolError(ACPError):
    """Raised when an ACP response is malformed."""


class ACPPropertyError(ACPError):
    """Raised when an ACP property operation fails."""


@dataclass(frozen=True)
class ACPMessageHeader:
    version: int
    flags: int
    command: int
    error_code: int
    body_size: int
    body_checksum: int


@dataclass(frozen=True)
class ACPFlashResult:
    command: int
    reply_body: bytes


def _resolve_log(log: LogCallback | None, verbose: bool) -> LogCallback | None:
    if log is not None:
        return log
    if verbose:
        return print
    return None


def _emit(log: LogCallback | None, message: str) -> None:
    if log is not None:
        log(message)


def _signed_i32(value: int) -> int:
    value &= 0xFFFFFFFF
    if value >= 0x80000000:
        value -= 0x100000000
    return value


def _adler32_i32(data: bytes) -> int:
    return _signed_i32(zlib.adler32(data))


def _format_error_code(error_code: int) -> str:
    if error_code < 0:
        return f"-0x{-error_code:x}"
    return f"0x{error_code:x}"


def _generate_acp_keystream(length: int) -> bytes:
    return bytes(
        ((idx + 0x55) & 0xFF) ^ ACP_STATIC_KEY[idx % len(ACP_STATIC_KEY)]
        for idx in range(length)
    )


def _generate_acp_header_key(password: str) -> bytes:
    password_bytes = password.encode("utf-8")[:32].ljust(32, b"\x00")
    key = _generate_acp_keystream(32)
    return bytes(key[idx] ^ password_bytes[idx] for idx in range(32))


def _compose_header(
    *,
    command: int,
    password: str = "",
    flags: int = 0,
    error_code: int = 0,
    payload: bytes | None = None,
    body_size: int | None = None,
) -> bytes:
    if payload is None:
        resolved_body_size = -1 if body_size is None else body_size
        body_checksum = 1
    else:
        resolved_body_size = len(payload) if body_size is None else body_size
        body_checksum = _adler32_i32(payload)

    key = _generate_acp_header_key(password)
    tmp_header = HEADER.pack(
        ACP_MAGIC,
        ACP_VERSION,
        0,
        body_checksum,
        resolved_body_size,
        flags,
        0,
        command,
        error_code,
        key,
    )
    return HEADER.pack(
        ACP_MAGIC,
        ACP_VERSION,
        _adler32_i32(tmp_header),
        body_checksum,
        resolved_body_size,
        flags,
        0,
        command,
        error_code,
        key,
    )


def _compose_message(command: int, password: str, payload: bytes, *, flags: int = 0) -> bytes:
    return _compose_header(command=command, password=password, flags=flags, payload=payload) + payload


def _parse_header(data: bytes) -> ACPMessageHeader:
    if len(data) != HEADER.size:
        raise ACPProtocolError(f"ACP header has {len(data)} bytes, expected {HEADER.size}")

    magic, version, header_checksum, body_checksum, body_size, flags, _unused, command, error_code, key = HEADER.unpack(data)
    if magic != ACP_MAGIC:
        raise ACPProtocolError("ACP response had invalid magic")
    if version not in SUPPORTED_ACP_RESPONSE_VERSIONS:
        raise ACPProtocolError(f"ACP response had unsupported version {version:#x}")

    tmp_header = HEADER.pack(magic, version, 0, body_checksum, body_size, flags, _unused, command, error_code, key)
    expected_checksum = _adler32_i32(tmp_header)
    if header_checksum != expected_checksum:
        raise ACPProtocolError(
            f"ACP response header checksum mismatch: got {header_checksum:#x}, expected {expected_checksum:#x}"
        )

    return ACPMessageHeader(
        version=version,
        flags=flags,
        command=command,
        error_code=error_code,
        body_size=body_size,
        body_checksum=body_checksum,
    )


def _compose_property_element(name: str | None, value: int | bytes | None, *, flags: int = 0) -> bytes:
    name_bytes = b"\x00\x00\x00\x00" if name is None else name.encode("ascii")
    if len(name_bytes) != 4:
        raise ACPPropertyError(f"ACP property names must be exactly 4 bytes: {name!r}")

    if value is None:
        value_bytes = b"\x00\x00\x00\x00"
    elif isinstance(value, int):
        if value < 0 or value > 0xFFFFFFFF:
            raise ACPPropertyError(f"ACP integer property out of range: {value!r}")
        value_bytes = struct.pack(">I", value)
    else:
        value_bytes = value

    return PROPERTY_HEADER.pack(name_bytes, flags, len(value_bytes)) + value_bytes


def _parse_property_header(data: bytes) -> tuple[str | None, int, int]:
    if len(data) != PROPERTY_HEADER.size:
        raise ACPProtocolError(
            f"ACP property header has {len(data)} bytes, expected {PROPERTY_HEADER.size}"
        )
    raw_name, flags, size = PROPERTY_HEADER.unpack(data)
    name = None if raw_name == b"\x00\x00\x00\x00" else raw_name.decode("ascii", errors="replace")
    return name, flags, size


def _element_error(name: str | None, flags: int, data: bytes) -> ACPPropertyError | None:
    """The error a property element carries, if it is an error element."""
    if not flags & 1:
        return None
    if len(data) == 4:
        error_code = struct.unpack(">i", data)[0]
        return ACPPropertyError(f"ACP property {name or '<end>'} failed with error_code {_format_error_code(error_code)}")
    return ACPPropertyError(f"ACP property {name or '<end>'} failed")


def _body_element(body: bytes, offset: int) -> tuple[str | None, int, bytes, int]:
    end_header = offset + PROPERTY_HEADER.size
    if end_header > len(body):
        raise ACPProtocolError(
            f"ACP property header at offset {offset} extends past body size {len(body)}"
        )
    name, flags, size = _parse_property_header(body[offset:end_header])
    end_value = end_header + size
    if end_value > len(body):
        raise ACPProtocolError(
            f"ACP property {name or '<end>'} value extends past body size {len(body)}"
        )
    return name, flags, body[end_header:end_value], end_value


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        try:
            if deadline.bounded():
                sock.settimeout(deadline.cap(None))
            chunk = sock.recv(remaining)
        except OSError as exc:
            raise ACPConnectionError(f"ACP receive failed: {exc}") from exc
        if not chunk:
            raise ACPConnectionError(f"ACP connection closed while reading {size} bytes")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _connect_by_name(host: str, port: int, timeout: float) -> socket.socket:
    """To the first of the name's addresses that connects. create_connection
    keeps only the last address's error and not which address gave it, so a
    device that is off would look like a Mac that refuses the connection
    (connect_error_text). It fails with every address's, as
    transport.local.tcp_peer does."""
    # A lookup cannot be cut short, so it is not charged to a time limit: a
    # slow one would leave a device that answers no time at all.
    with deadline.outside():
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    errors: list[str] = []
    for i, (family, kind, proto, _, address) in enumerate(addresses):
        # Within a limit, leave time for the other family on a black-holed route.
        remaining = deadline.cap(None)
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(timeout if remaining is None else min(timeout, remaining / (len(addresses) - i)))
            sock.connect(address)
            return sock
        except OSError as exc:
            if sock is not None:
                sock.close()
            errors.append(connect_error_text(exc, numeric_address(address)))
    raise OSError("; ".join(dict.fromkeys(errors)) or "No address for ACP")


def _open_connection(host: str, *, timeout: float, port: int = ACP_PORT) -> socket.socket:
    literal = ipv4_literal(host) or ipv6_literal(host)
    try:
        if literal:
            sock = socket.create_connection((host, port), timeout=deadline.cap(timeout))
        else:
            sock = _connect_by_name(host, port, timeout)
        sock.settimeout(timeout)
        return sock
    except OSError as exc:
        error = connect_error_text(exc, host if literal else None)
        raise ACPConnectError(f"Could not connect to ACP on {host}:{port}: {error}", error=error) from exc


def _send_message(
    host: str,
    password: str,
    command: int,
    payload: bytes,
    *,
    flags: int = 0,
    on_sending: Callable[[], None] | None = None,
    timeout: float,
    port: int = ACP_PORT,
) -> socket.socket:
    sock = _open_connection(host, timeout=timeout, port=port)
    try:
        if on_sending:
            on_sending()
        sock.settimeout(deadline.cap(timeout))
        sock.sendall(_compose_message(command, password, payload, flags=flags))
        return sock
    except OSError as exc:
        sock.close()
        raise ACPConnectionError(f"ACP send failed: {exc}") from exc
    except BaseException:
        sock.close()
        raise


def _read_reply_header(sock: socket.socket, *, expected_command: int, refused: str | None = None) -> ACPMessageHeader:
    """The reply's header. A nonzero error code is a wrong password, unless
    `refused` says what the request was: then ACPd refused that request."""
    header = _parse_header(_recv_exact(sock, HEADER.size))
    if header.command != expected_command:
        raise ACPProtocolError(
            f"ACP response command mismatch: got {header.command:#x}, expected {expected_command:#x}"
        )
    if header.error_code != 0 and refused is not None:
        raise ACPError(f"ACPd refused {refused} with error_code {_format_error_code(header.error_code)}")
    if header.error_code != 0:
        raise ACPAuthError(
            f"ACP command failed with error_code {_format_error_code(header.error_code)} "
            "(likely wrong AirPort admin password)"
        )
    return header


def _read_reply_body(sock: socket.socket, header: ACPMessageHeader) -> bytes:
    if header.body_size in (-1, 0):
        return b""
    if header.body_size < -1:
        raise ACPProtocolError(f"ACP response had invalid body_size {header.body_size}")
    body = _recv_exact(sock, header.body_size)
    checksum = _adler32_i32(body)
    if checksum != header.body_checksum:
        raise ACPProtocolError(
            f"ACP response body checksum mismatch: got {checksum:#x}, expected {header.body_checksum:#x}"
        )
    return body


def _read_element(sock: socket.socket) -> tuple[str | None, int, bytes]:
    name, flags, size = _parse_property_header(_recv_exact(sock, PROPERTY_HEADER.size))
    return name, flags, _recv_exact(sock, size)


def _read_property_result(sock: socket.socket) -> tuple[str | None, int, bytes]:
    name, flags, data = _read_element(sock)
    if error := _element_error(name, flags, data):
        raise error
    return name, flags, data


def _iter_property_results_from_body(body: bytes) -> list[tuple[str | None, int, bytes]]:
    results: list[tuple[str | None, int, bytes]] = []
    offset = 0
    while offset < len(body):
        name, flags, data, offset = _body_element(body, offset)
        if error := _element_error(name, flags, data):
            raise error
        results.append((name, flags, data))
    return results


def _read_property_results(sock: socket.socket, header: ACPMessageHeader) -> list[tuple[str | None, int, bytes]] | None:
    if header.body_size in (-1, 0):
        return None
    return _iter_property_results_from_body(_read_reply_body(sock, header))


def set_property_int(
    host: str,
    password: str,
    name: str,
    value: int,
    *,
    timeout: float = 25.0,
    on_sending: Callable[[], None] | None = None,
) -> None:
    payload = _compose_property_element(name, value)
    sock = _send_message(host, password, COMMAND_SETPROP, payload, timeout=timeout, on_sending=on_sending)
    try:
        header = _read_reply_header(sock, expected_command=COMMAND_SETPROP)
        results = _read_property_results(sock, header)
        if results is None:
            _read_property_result(sock)
        elif not results:
            raise ACPProtocolError("ACP set-property response body did not contain a property result")
    finally:
        sock.close()


class Properties(dict):
    """Retain the peer that answered this read for the following ACP write."""

    peer: str | None = None


def get_properties(
    host: str,
    password: str,
    names: tuple[str, ...],
    *,
    timeout: float = 25.0,
    port: int = ACP_PORT,
) -> dict[str, bytes | ACPPropertyError]:
    """Read several properties in one request.

    ACPd answers the names in order. One it cannot read gets an error element
    and the rest still follow (NetBSD 4 and 6 firmware, 2026-10-08), so that
    name maps to its error. A wrong password raises ACPAuthError.

    A streamed reply is read only until every name has answered: the end
    marker after them was seen on both firmware families, but older ACPd
    replies (TimeCapsule6,106) were only ever read up to the asked name.

    `port` differs only for an SSH forward to the device's ACP.
    """
    payload = b"".join(_compose_property_element(name, None) for name in names)
    sock = _send_message(host, password, COMMAND_GETPROP, payload, flags=4, timeout=timeout, port=port)
    peer = host if ipv4_literal(host) or ipv6_literal(host) else None
    try:
        if peer is None:
            with suppress(OSError):  # A reset connection has no peer any more.
                peer = numeric_address(sock.getpeername())
        header = _read_reply_header(sock, expected_command=COMMAND_GETPROP)
        # A reply streams its elements unless the header gives a body size.
        body = None if header.body_size in (-1, 0) else _read_reply_body(sock, header)
        values = Properties()
        values.peer = peer
        offset = 0
        while body is None or offset < len(body):
            if body is None:
                name, flags, data = _read_element(sock)
            else:
                name, flags, data, offset = _body_element(body, offset)
            if name is None:
                break
            values[name] = _element_error(name, flags, data) or data
            if body is None and all(asked in values for asked in names):
                break
        return values
    finally:
        sock.close()


def property_uint32(name: str, data: bytes) -> int:
    if len(data) != 4:
        raise ACPProtocolError(f"ACP property {name} returned {len(data)} bytes, expected 4")
    return struct.unpack(">I", data)[0]


def get_property_int(
    host: str,
    password: str,
    name: str,
    *,
    timeout: float = 25.0,
) -> int:
    value = get_properties(host, password, (name,), timeout=timeout).get(name)
    if value is None:
        raise ACPPropertyError(f"ACP property {name} was not returned")
    if isinstance(value, ACPPropertyError):
        raise value
    return property_uint32(name, value)


def flash_firmware_bank(
    host: str,
    password: str,
    payload: bytes,
    *,
    timeout: float = 120.0,
    on_sending: Callable[[], None] | None = None,
) -> ACPFlashResult:
    """Write `payload` into the primary bank: the only bank ACPd writes on shipping units.

    `on_sending` is called once ACPd has taken the connection, just before
    the write is sent: an error before it means nothing reached ACPd.
    """
    command = COMMAND_FLASH_PRIMARY
    sock = _open_connection(host, timeout=timeout)
    try:
        if on_sending is not None:
            on_sending()
        try:
            sock.sendall(_compose_message(command, password, payload))
        except OSError as exc:
            raise ACPConnectionError(f"ACP send failed: {exc}") from exc
        # The plan behind every flash write read cks1 and cks2 through ACP with
        # this password, so an error code here is ACPd refusing the image.
        header = _read_reply_header(sock, expected_command=command, refused="the firmware write")
        return ACPFlashResult(command=command, reply_body=_read_reply_body(sock, header))
    finally:
        sock.close()


def set_dbug(
    host: str,
    password: str,
    value_hex: str | int,
    *,
    on_sending: Callable[[], None] | None = None,
    log: LogCallback | None = None,
    verbose: bool = False,
    timeout: float = 25.0,
) -> None:
    logger = _resolve_log(log, verbose)
    value = int(value_hex, 0) if isinstance(value_hex, str) else value_hex
    _emit(logger, f"Setting ACP dbug={value:#x} on {host}")
    set_property_int(host, password, "dbug", value, timeout=timeout, on_sending=on_sending)


def reboot(
    host: str,
    password: str,
    *,
    log: LogCallback | None = None,
    verbose: bool = False,
    timeout: float = 25.0,
    on_sending: Callable[[], None] | None = None,
) -> None:
    logger = _resolve_log(log, verbose)
    _emit(logger, f"Sending ACP reboot request to {host}")
    set_property_int(host, password, "acRB", 0, timeout=timeout, on_sending=on_sending)
