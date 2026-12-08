"""Which firmware bank the device starts from, and whether it runs what that bank holds.

Apple's bootloader (Airboot, syAP 116) starts the primary bank when the
checksum in its footer slot at bank end - 32 matches; an erased footer skips
it. Otherwise it starts the secondary bank without checking it at all, as long
as its first word is not erased, and with neither it stops at a serial shell
that nothing on the network can reach. When ACPd then starts from the
secondary, it copies the secondary over the primary if the secondary's own
footer checksum passes. The Orion models (syAP 106, 109) are assumed to do the
same; their bootloader has not been read.

ACPd writes only the primary on shipping units, and its bank writer erases the
footer first and writes it last, so an interrupted write leaves an erased
footer. Each state below is worked out again on every run from the banks and
the running LOGIN script; nothing remembers it between runs.

Each bank's footer is judged by three reads (flash.footer_reads): this
backup's dump and a second read of the footer slot alone, and ACPd's own read
(cks1, cks2). Some units' flash reads differently from one read to the next,
so a bank counts as failing only when every read fails it; when they
disagree, nothing is claimed about which bank starts. The secondary's first
word is read once, in the dump: when it reads erased beside a damaged
primary, the state is nothing_bootable even if the secondary's footer reads
disagree, since that state's advice (reinstall before any restart) is the
safe one either way.

    state                       primary bank    running LOGIN   next step
    in_sync                     starts          same as flash   none
    hook_waits_for_power_cycle  boot hook       Apple's         unplug: start the hook
    unhook_waits_for_restart    Apple's         boot hook       restart: drop the hook
    primary_damaged             fails check     (any)           restart: ACPd copies the
                                                                secondary over it
    nothing_bootable            fails check     (any)           never restart; reinstall
                                and the secondary is erased     firmware with AirPort
                                or fails its own checksum       Utility first
    reads_disagree              the reads of the primary disagree, or the primary
                                fails and the reads of the secondary disagree:
                                back up again; leave the firmware if it persists
    unknown                     starts          unread, or a script neither Apple's nor ours;
                                                or the primary itself could not be read

    event                               from               to
    patch write validated               in_sync (Apple's)  hook_waits_for_power_cycle
    patch write of another build        in_sync, *_waits_* hook_waits_for_power_cycle
                                        or unknown
    restore write validated             in_sync (hook)     unhook_waits_for_restart
    restore write validated             hook_waits_...     in_sync (the bank's build, unhooked)
    patch write validated               unhook_waits_...   in_sync (hook)
    write interrupted                   any                primary_damaged; nothing_bootable when the
                                                           secondary was not a valid backup (a forced patch)
    unplug and plug back in             *_waits_*          in_sync
    restart                             unhook_waits_...   in_sync
    restart                             primary_damaged    in_sync, at the secondary's build
    AirPort Utility firmware update     any                in_sync (Apple's)

Restore writes back the build the primary holds, without the boot hook: after
a patch that updated the firmware, that is the newer build. Only AirPort
Utility goes back to an older one.

A validated write leaves the primary intact and holding a known boot script,
and the running script unchanged, so the state it leads to is boot_info's for
those (after_primary_write), except after a patch that writes another build:
the device runs the build it started with until it starts again, so the new
build and its boot hook wait for the power cycle whatever script runs now.
That state decides what follows the write (follow_up), and so what every
message, confirmation and reboot says:

    state after the write        follow-up
    in_sync                      none: the device already runs what the bank holds
    hook_waits_for_power_cycle   power_cycle
    unhook_waits_for_restart     restart
    unknown                      what the operation needs when the device ran the
                                 other script (patch: power cycle; restore:
                                 restart); none when nothing was written

The states otherwise follow boot scripts, not builds: no run reads which
build the device runs, so a later run reads an old build running the boot
hook as in sync, and the new build starts at the next restart. Nothing breaks
meanwhile, and an AirPort Utility update never leaves this state, since it
restarts the device itself.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from timecapsulesmb.core.error_codes import ErrorCode


class BootState(str, Enum):
    IN_SYNC = "in_sync"
    HOOK_WAITS_FOR_POWER_CYCLE = "hook_waits_for_power_cycle"
    UNHOOK_WAITS_FOR_RESTART = "unhook_waits_for_restart"
    PRIMARY_DAMAGED = "primary_damaged"
    NOTHING_BOOTABLE = "nothing_bootable"
    READS_DISAGREE = "reads_disagree"
    UNKNOWN = "unknown"


class FollowUp(str, Enum):
    """What the device needs after a write, or after a plan with nothing to write."""

    NONE = "none"
    POWER_CYCLE = "power_cycle"
    RESTART = "restart"


KNOWN_LOGINS = frozenset({"stock", "already_patched"})

# What the CLI says about a state that needs something done; the app has the
# same sentences under flash.warning.<state>.
BOOT_STATE_NOTES = {
    BootState.HOOK_WAITS_FOR_POWER_CYCLE: (
        "The primary bank has the boot hook, but the device still runs the firmware it started with. "
        "Unplug the device, wait 10 seconds and plug it back in to start the boot hook."
    ),
    BootState.UNHOOK_WAITS_FOR_RESTART: (
        "The primary bank holds Apple's firmware again, but the device still runs the boot hook. "
        "To finish removing the boot hook, restart the device in AirPort Utility, or unplug it for 10 seconds and plug "
        "it back in."
    ),
    BootState.PRIMARY_DAMAGED: (
        "The primary bank fails its checksum, so the device starts from the secondary (backup) bank. "
        "Restart the device in AirPort Utility, or unplug it for 10 seconds and plug it back in: Apple's firmware "
        "then copies the backup bank over the primary. "
        "If the primary bank still fails its checksum after the restart, install the firmware again with AirPort "
        "Utility: select the device, hold Option and click its version number, then choose the newest version."
    ),
    BootState.NOTHING_BOOTABLE: (
        "Neither firmware bank passes its checksum, so the device may not start again. Do not restart or unplug "
        "the device. Install the firmware again with AirPort Utility now: select the device, hold Option and click "
        "its version number, then choose the newest version."
    ),
    BootState.READS_DISAGREE: (
        "Two reads of a firmware bank disagree, so it is not clear which bank the device starts from. "
        "Back up and inspect again. If the reads keep disagreeing, leave the firmware as it is: "
        "this device's flash may be failing."
    ),
}


# The states no write may start from, even a forced one: each refusal's code
# and reason (flash_workflow). The app shows that refusal's card instead of
# the state's warning, which would say the same.
UNSAFE_BOOT_STATES = {
    BootState.READS_DISAGREE: (
        ErrorCode.FLASH_READS_DISAGREE,
        "reads of a firmware bank disagree, so it is not clear which bank the device starts from",
    ),
    BootState.NOTHING_BOOTABLE: (
        ErrorCode.FLASH_NO_BOOTABLE_BANK,
        "neither firmware bank holds firmware the device can start from",
    ),
    BootState.PRIMARY_DAMAGED: (
        ErrorCode.FLASH_PRIMARY_DAMAGED,
        "the primary firmware bank fails its checksum, so the device starts from the secondary (backup) bank",
    ),
}


def unsafe_boot_state_code(state: BootState) -> ErrorCode | None:
    """The code a refusal over `state` carries; None when the state refuses nothing."""
    unsafe = UNSAFE_BOOT_STATES.get(state)
    return None if unsafe is None else unsafe[0]


@dataclass(frozen=True)
class BootInfo:
    state: BootState
    # The bank the bootloader starts next. None when no bank passes its
    # checksum or the reads disagree: nothing is claimed then.
    starts_from: str | None

    def to_jsonable(self) -> dict[str, object]:
        # needs_attention: the app shows flash.warning.<state>, the CLI the note,
        # unless the error shown is refusal_code's. The bank it starts from is
        # the inspection's active_bank.
        code = unsafe_boot_state_code(self.state)
        return {
            "state": self.state.value,
            "needs_attention": self.state in BOOT_STATE_NOTES,
            "refusal_code": None if code is None else code.value,
        }


def boot_info(
    *,
    primary_reads: str,
    secondary_reads: str,
    secondary_erased: bool,
    primary_login: str | None,
    running_login: str | None,
) -> BootInfo:
    """The state for one reading of both banks and the running LOGIN script.

    `primary_reads` and `secondary_reads` are flash.footer_reads verdicts on
    each bank's footer slot: "intact", "damaged" or "mismatch".
    `secondary_erased`: its first word is erased, so the bootloader will not
    start it. The LOGIN values are flash.classify_login's.
    """
    if primary_reads == "mismatch":
        return BootInfo(BootState.READS_DISAGREE, None)
    if primary_reads == "damaged":
        if secondary_erased or secondary_reads == "damaged":
            # An erased secondary is never started; one that fails its own
            # checksum is started unchecked, but ACPd will not copy it, and it
            # may not start at all.
            return BootInfo(BootState.NOTHING_BOOTABLE, None)
        if secondary_reads == "mismatch":
            return BootInfo(BootState.READS_DISAGREE, None)
        return BootInfo(BootState.PRIMARY_DAMAGED, "secondary")
    return _primary_starts(primary_login, running_login)


def after_primary_write(*, written_login: str, running_login: str | None, replaces_build: bool = False) -> BootInfo:
    """The state once a validated write left the primary intact, holding `written_login`.

    `replaces_build`: the write put another build in the bank, which only a
    patch does (restore writes the bank's own build back).
    """
    if replaces_build and written_login == "already_patched":
        return BootInfo(BootState.HOOK_WAITS_FOR_POWER_CYCLE, "primary")
    return _primary_starts(written_login, running_login)


def _primary_starts(primary_login: str | None, running_login: str | None) -> BootInfo:
    if primary_login not in KNOWN_LOGINS or running_login not in KNOWN_LOGINS:
        return BootInfo(BootState.UNKNOWN, "primary")
    if primary_login == running_login:
        return BootInfo(BootState.IN_SYNC, "primary")
    if primary_login == "already_patched":
        return BootInfo(BootState.HOOK_WAITS_FOR_POWER_CYCLE, "primary")
    return BootInfo(BootState.UNHOOK_WAITS_FOR_RESTART, "primary")


_FOLLOW_UPS = {
    BootState.IN_SYNC: FollowUp.NONE,
    BootState.HOOK_WAITS_FOR_POWER_CYCLE: FollowUp.POWER_CYCLE,
    BootState.UNHOOK_WAITS_FOR_RESTART: FollowUp.RESTART,
}


def follow_up(state: BootState, *, when_unknown: FollowUp) -> FollowUp:
    """What the device needs in `state`; `when_unknown` when the running script is not known."""
    return _FOLLOW_UPS.get(state, when_unknown)


def starts_from_text(boot: BootInfo) -> str:
    """The CLI's "Starts from:" value."""
    if boot.starts_from is not None:
        return boot.starts_from
    if boot.state is BootState.NOTHING_BOOTABLE:
        return "no bank passes its checksum"
    return "unknown"
