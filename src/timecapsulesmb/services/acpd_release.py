"""device.dhcp6_release for commands: a DHCPv6 release that holds ACPd's
network listener (build/native/README.md, F25) is waited for, and stopped once
it will never end, by every command that needs ACPd over the network, whether
it changes the device or, like a firmware backup, only reads it. The command
says what it waits for and what it stopped, and how it went goes to telemetry,
on runs that go well too. Checkup stops nothing, so it does not come here."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import TypeVar

from timecapsulesmb.device import dhcp6_release
from timecapsulesmb.device.dhcp6_release import ReleaseWait
from timecapsulesmb.device.probe import AirportAcpReading
from timecapsulesmb.integrations.acp import ACPConnectionError
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.ssh import SshConnection

_Value = TypeVar("_Value")


@contextmanager
def _command_wait(callbacks: OperationCallbacks, step: str, *, report_none: bool = True) -> Iterator[ReleaseWait]:
    """A command's wait at `step` ("preflight", "read" or "restart"), reported
    when it is over. `report_none`: also when no release ran, which tells how often a
    silence has another cause."""
    wait = ReleaseWait(
        may_stop=True,
        on_start=lambda: callbacks.message(dhcp6_release.WAITING_FOR_AIRPORT_SERVICE),
        on_stop=lambda: callbacks.message(dhcp6_release.STOPPED_STUCK_RELEASE),
        # Not later: at the restart file sharing is off, and stays off unless
        # the restart follows, and a read may be what verifies a firmware write.
        on_pause=callbacks.stop_if_disconnected if step == "preflight" else None,
    )
    try:
        yield wait
    finally:
        if wait.seen or report_none:
            fields = {"step": step, **wait.fields()}
            callbacks.measurement("acpd_release_wait", **fields)
            callbacks.debug(acpd_release=fields)


def settled_reading(
    connection: SshConnection, unanswered: AirportAcpReading, callbacks: OperationCallbacks,
) -> AirportAcpReading:
    """dhcp6_release.settled_reading for a command's preflight. Raises TransportError."""
    with _command_wait(callbacks, "preflight") as wait:
        return dhcp6_release.settled_reading(connection, unanswered, wait)


def settled_read(connection: SshConnection, read: Callable[[], _Value], callbacks: OperationCallbacks) -> _Value:
    """What `read`, an ACP read later in a command, returns: a release can
    begin at any time after the preflight. One that ACPd leaves unanswered is
    made again once no release holds the listener (dhcp6_release.settle_release),
    and raises its ACPConnectionError when it still goes unanswered, or when SSH
    cannot tell. Any other error is ACPd's answer, raised at once."""
    try:
        return read()
    except ACPConnectionError as exc:
        unanswered = exc
    value: list[_Value] = []

    def again() -> bool:
        nonlocal unanswered
        try:
            value[:] = [read()]
        except ACPConnectionError as exc:
            unanswered = exc
            return False
        return True

    answered = False
    with suppress(TransportError), _command_wait(callbacks, "read") as wait:
        answered = dhcp6_release.settle_release(connection, again, wait)
    if not answered:
        raise unanswered
    return value[0]


def settle_release_before_restart(
    connection: SshConnection, read: Callable[[], bool], callbacks: OperationCallbacks,
) -> bool:
    """dhcp6_release.settle_release for the restart's own read of the
    listener. Raises TransportError."""
    with _command_wait(callbacks, "restart") as wait:
        return dhcp6_release.settle_release(connection, read, wait)


def clear_release_before_restart(connection: SshConnection, callbacks: OperationCallbacks) -> None:
    """dhcp6_release.clear_release for a restart request that reads nothing
    first. Raises TransportError."""
    with _command_wait(callbacks, "restart", report_none=False) as wait:
        dhcp6_release.clear_release(connection, wait)
