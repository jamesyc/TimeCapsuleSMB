from __future__ import annotations

import signal
import sys

from timecapsulesmb.core.error_codes import ErrorCode, coded_error_in, exception_chain
from timecapsulesmb.core.install import this_computer


class TransportError(Exception):
    """Base class for recoverable transport-layer failures."""


class SshError(TransportError):
    """Raised when an SSH command or tunnel operation fails."""


class SshAuthenticationError(SshError):
    """Raised when SSH reaches the device but credentials are rejected."""


class SshAlgorithmNegotiationError(SshError):
    """Raised when SSH reaches the device but cannot agree on a legacy algorithm."""

    def __init__(self, message: str, *, algorithm: str, offered: tuple[str, ...]) -> None:
        super().__init__(message)
        self.algorithm = algorithm
        self.offered = offered


class SshClientError(SshError):
    """The local SSH client could not run or was stopped externally."""


class SshClientConfigError(SshClientError):
    """Raised when the local SSH client rejects our options or user config."""


class SshNetworkError(SshError):
    """Raised when the SSH client reports a network-level failure."""


class SshLocalNetworkFilteredError(SshNetworkError):
    """Raised when this computer killed SSH's connection before it reached the device.

    ssh prints "connect to host ... Bad file descriptor" when its connecting
    socket's error is EBADF. macOS sets that only on a socket it marks defunct:
    a network content filter's drop verdict, or a VPN tunnel or drop policy
    applied mid-connect (XNU sodefunct()). Local Network privacy fails with
    "No route to host" instead. Seen in telemetry with a VPN on the Mac,
    while the app's own Python connection to port 22 succeeded.
    """


def local_network_filtered_message(*, platform: str = sys.platform) -> str:
    computer = this_computer(platform, capitalized=True)
    return (
        f"{computer} dropped the connection before it reached the device. "
        "A VPN, firewall or security app is filtering local network traffic."
    )


LOCAL_NETWORK_FILTERED_MESSAGE = local_network_filtered_message(platform="darwin")


# The signals a program raises on itself when it crashes.
CRASH_SIGNALS = frozenset({signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGABRT, signal.SIGFPE, signal.SIGTRAP})


class SshClientCrashedError(SshLocalNetworkFilteredError):
    """Raised when the local ssh program died from a crash signal.

    The one seen cause is a Network Extension on the Mac: our forked child
    crashed in Apple's fork handler before it could exec ssh (issue #371).
    Spawns no longer fork, but ssh itself forks and uses the same frameworks.
    It is reported like a filtered connection, whose guidance names the same
    apps.
    """

    def __init__(self, signal_number: int, *, platform: str = sys.platform) -> None:
        name = _signal_name(signal_number)
        computer = this_computer(platform)
        super().__init__(
            f"The ssh program on {computer} crashed ({name}) before it finished. "
            "A VPN, firewall or security app can cause this; try again, or turn that app off and retry."
        )
        self.signal_number = signal_number


class SshClientStoppedError(SshClientError):
    """Something outside ssh stopped it; this does not identify a network filter."""

    def __init__(self, signal_number: int, *, platform: str = sys.platform) -> None:
        computer = this_computer(platform)
        super().__init__(f"The ssh program on {computer} was stopped by {_signal_name(signal_number)} before it finished.")
        self.signal_number = signal_number


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def ssh_signal_error(number: int, *, platform: str = sys.platform) -> SshError:
    error_type = SshClientCrashedError if number in CRASH_SIGNALS else SshClientStoppedError
    return error_type(number, platform=platform)


class SshCommandTimeout(SshError):
    """Raised when the local SSH client times out waiting for command completion."""


class SshConnectTimeout(SshCommandTimeout):
    """ssh's own limit on reaching the device ran out (ConnectTimeout): the
    TCP connection or the SSH handshake did not finish. The device did not
    answer in time, as for a command that timed out, so it gets the same
    guidance; the command itself never started."""


class SshUploadTimeout(SshCommandTimeout):
    """An upload that timed out, with how many bytes reached the device and
    how long the upload ran before it was stopped (not counting the read of
    the size after it).

    The two tell a slow disk or link from a stuck one. The size is None when
    the device could not be asked.
    """

    def __init__(self, message: str, *, bytes_on_device: int | None, elapsed_sec: float = 0.0) -> None:
        super().__init__(message)
        self.bytes_on_device = bytes_on_device
        self.elapsed_sec = elapsed_sec


SSH_TIMEOUT_SLOW_DEVICE_FALLBACK_DEVICE_NAME = "device"


def ssh_timeout_slow_device_message(device_name: str | None = None) -> str:
    name = (device_name or "").strip() or SSH_TIMEOUT_SLOW_DEVICE_FALLBACK_DEVICE_NAME
    return (
        f"The {name} did not answer in time. Please reboot the device. Then wait for SSH to come back and retry. "
        "If it still does not answer, check the network connection to the device, such as Wi-Fi or a VPN."
    )


SSH_TIMEOUT_SLOW_DEVICE_MESSAGE = ssh_timeout_slow_device_message()


def is_ssh_timeout_error(exc: BaseException | None) -> bool:
    return any(isinstance(error, SshCommandTimeout) for error in exception_chain(exc))


def ssh_connection_failed(exc: TransportError) -> bool:
    """Whether SSH did not get through or was cut off, so that the same
    command may work once the network does. Not a rejected login, an algorithm
    or an ssh program that failed, or a connection this computer filters."""
    return isinstance(exc, SshError) and not isinstance(
        exc, (SshAuthenticationError, SshAlgorithmNegotiationError, SshClientError, SshLocalNetworkFilteredError),
    )


def bare_timeout(exc: BaseException | None) -> bool:
    """An SSH timeout that no error in its chain names a cause for: none has
    an error code, or only remote_error, the code of a failure the helper
    cannot name. It gets the timeout's guidance; an error that names its
    cause (a disk not responding, ACPd broken) keeps its own, even when it
    was found while handling a timeout.

    The chain follows `__context__` as well as `__cause__`
    (core.error_codes.exception_chain), so an error with no code raised
    anywhere inside an `except SshCommandTimeout:` block counts as that
    timeout, even when it has a definite cause of its own. Such an error
    must carry a code, or be raised `from None` when the timeout is not its
    cause."""
    if not is_ssh_timeout_error(exc):
        return False
    coded = coded_error_in(exc)
    return coded is None or coded.code == ErrorCode.REMOTE_ERROR


def transport_error_code(exc: TransportError) -> ErrorCode:
    """The code the app and the CLI both report for a connection failure: one
    this computer dropped gets its own guidance, not the device's."""
    if isinstance(exc, SshClientError):
        return ErrorCode.SSH_CLIENT_FAILED
    if isinstance(exc, SshLocalNetworkFilteredError):
        return ErrorCode.LOCAL_NETWORK_FILTERED
    return ErrorCode.REMOTE_ERROR
