"""What a process list says holds the device up: a stuck disk, kernel memory
that has run out, or no room for another process. Every command asks held_up,
and DeviceHeldUpError reports it."""
from __future__ import annotations

from dataclasses import dataclass

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.probe import DISK_STALL_REPLACE
from timecapsulesmb.device.processes import (
    StuckProcess,
    cannot_fork_line,
    disk_io_stalls,
    is_disk_check,
    kernel_memory_waits,
    preflight_stalls,
)
from timecapsulesmb.transport.errors import CANNOT_START_PROGRAMS_MESSAGE


# A process stuck on the disk for minutes (processes.disk_io_stalls): the disk
# has stopped answering. Apple's ACPd waits on diskd, which waits on the disk,
# so ACPd stops answering MaSt and the network as well. A restart clears a
# stall a passing fault caused; one that comes back may be a failing disk, but
# a wait like this is not proof of one (a diskd and ACPd race, F19, looked
# the same). The stuck processes do not say which disk, internal or USB, so
# the words fit either.
DISK_NOT_RESPONDING_MESSAGE = (
    "A disk on the device has stopped responding: a disk operation has waited for minutes without finishing. "
    "Apple's AirPort service waits for the disk too, so the device's disks cannot be read, and it cannot be "
    "updated or restarted over the network."
)
# Checkup's result says the way out; an error's next steps come from its code.
DISK_NOT_RESPONDING_WAY_OUT = (
    "Unplug the device, wait 10 seconds, plug it back in and wait 2 minutes, then check again. If the disk "
    f"stops responding again, it may be failing: {DISK_STALL_REPLACE}."
)


# A stuck disk checker's first step, before the unplug: a repair on a failing
# disk can wait minutes on one read and still finish.
DISK_CHECK_STALL_WAIT = "If a disk repair is running, give it a few more minutes first: unplugging the device stops it."

# The stuck processes all wait for kernel memory
# (processes.kernel_memory_waits), not on the disk: a disk process among them
# holds up the disk and ACPd as any stall does, and any of them stops the stop
# of Samba (processes.preflight_stalls), so the same refusals follow. The
# words name what they wait for and leave the disk out. Whether ACPd's restart
# goes through while they wait is not known, so the way out tries it first,
# from AirPort Utility, with the unplug beside it.
KERNEL_MEMORY_LOW_MESSAGE = (
    "The device has run short of memory: a process on it has waited for minutes for kernel memory and cannot be "
    "stopped while it waits. Until the device restarts, work on it may not finish."
)
KERNEL_MEMORY_LOW_WAY_OUT = (
    "Try restarting the device in AirPort Utility, or unplug it for 10 seconds and plug it back in. Then wait "
    "2 minutes and check again."
)


# Seen to clear by itself within minutes on some devices and only by a restart
# on others, so waiting comes first. Whether ACPd's restart, which starts
# processes too, goes through meanwhile is not known: the unplug is beside it.
# No list says whether a repair runs there.
CANNOT_START_PROGRAMS_WAY_OUT = (
    f"Check again in a minute. {DISK_CHECK_STALL_WAIT} If it happens again, try restarting the device in AirPort Utility, or unplug it for "
    "10 seconds and plug it back in. Then wait 2 minutes and check again."
)


@dataclass(frozen=True)
class HeldUp:
    """What one process list says holds the device up (held_up): why work on
    it cannot start or go on, whichever command asks. The code is the state,
    the first of these that fits:

    | Code                         | The process list                            |
    |------------------------------|---------------------------------------------|
    | device_cannot_start_programs | did not finish: sh could not start ps       |
    | kernel_memory_low            | every stuck process waits for kernel memory |
    | disk_check_not_responding    | a disk checker is among the stuck processes |
    | disk_not_responding          | any other process stuck on the disk         |

    `cannot_fork` is sh's line, `stalls` the stuck processes; one is set. With
    `disk_check`, a preflight's, a stuck checker (processes.is_disk_check) has
    its own code: a repair on a failing disk can wait minutes on one read and
    still finish, so its way out gives it time before the unplug. Errors
    raised after work began leave it out."""

    stalls: tuple[StuckProcess, ...] = ()
    cannot_fork: str = ""
    disk_check: bool = False

    @property
    def code(self) -> ErrorCode:
        if self.cannot_fork:
            return ErrorCode.DEVICE_CANNOT_START_PROGRAMS
        if len(kernel_memory_waits(self.stalls)) == len(self.stalls):
            return ErrorCode.KERNEL_MEMORY_LOW
        if self.disk_check and any(is_disk_check(stall.name) for stall in self.stalls):
            return ErrorCode.DISK_CHECK_NOT_RESPONDING
        return ErrorCode.DISK_NOT_RESPONDING

    @property
    def message(self) -> str:
        """What was seen, and what it means for the device."""
        return {
            ErrorCode.DEVICE_CANNOT_START_PROGRAMS: CANNOT_START_PROGRAMS_MESSAGE,
            ErrorCode.KERNEL_MEMORY_LOW: KERNEL_MEMORY_LOW_MESSAGE,
        }.get(self.code, DISK_NOT_RESPONDING_MESSAGE)

    @property
    def way_out(self) -> str:
        """Checkup's last sentences; an error's next steps come from its code."""
        return {
            ErrorCode.DEVICE_CANNOT_START_PROGRAMS: CANNOT_START_PROGRAMS_WAY_OUT,
            ErrorCode.KERNEL_MEMORY_LOW: KERNEL_MEMORY_LOW_WAY_OUT,
            ErrorCode.DISK_CHECK_NOT_RESPONDING: f"{DISK_CHECK_STALL_WAIT} {DISK_NOT_RESPONDING_WAY_OUT}",
        }.get(self.code, DISK_NOT_RESPONDING_WAY_OUT)

    @property
    def facts(self) -> str:
        """The evidence, as an error's detail."""
        if self.cannot_fork:
            return f"The device's answer to a listing of its processes: {self.cannot_fork}"
        what = "kernel memory" if self.code == ErrorCode.KERNEL_MEMORY_LOW else "the disk"
        return f"Waiting for {what}: {'; '.join(stall.describe() for stall in self.stalls)}."

    @property
    def fields(self) -> dict[str, object]:
        """The evidence, as debug fields."""
        if self.cannot_fork:
            return {"cannot_start_programs": self.cannot_fork}
        return {"disk_io_stalls": [stall.describe() for stall in self.stalls]}


def held_up(listing: str, *, preflight: bool = False) -> HeldUp | None:
    """What a process list (device.acpd.read_processes) says holds the device
    up, or None: nothing does, or the list cannot say (an empty one, or one
    cut short).

    `preflight` is for work that has not started: it also counts a process
    that waits for kernel memory away from the disk
    (processes.preflight_stalls), and names a stuck disk checker."""
    if line := cannot_fork_line(listing):
        return HeldUp(cannot_fork=line)
    stalls = preflight_stalls(listing) if preflight else disk_io_stalls(listing)
    return HeldUp(tuple(stalls), disk_check=preflight) if stalls else None


class DeviceHeldUpError(DeviceError):
    """Samba is off, and the process list says why (held_up). `prefix` and
    `suffix` frame the message for the command that stopped: what failed, and
    what it left as it was."""

    samba_off = True

    def __init__(self, held: HeldUp, *, prefix: str = "", suffix: str = "") -> None:
        self.held = held
        message = " ".join(part for part in (prefix, held.message, suffix) if part)
        super().__init__(message, code=held.code, detail=held.facts)
