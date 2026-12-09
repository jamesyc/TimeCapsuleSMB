"""What a flash write did, as the backup's manifest records it (`write_outcome`).

A run rewrites the one record at each step; nothing else changes it. Its
status:

    status      from        when                                    the backup still
                                                                    describes the banks
    planned     -           nothing recorded yet (never saved)      yes
    cancelled   planned     the CLI's prompt was answered no        yes
    not_needed  planned     the plan had nothing to write           yes
    failed      planned     stopped before the write was sent       yes
    attempting  planned     the write is about to be sent           no: a run that
                                                                    dies now leaves this
    failed      attempting  stopped after the write was sent        no
    validated   attempting  the bank was read back as planned       no

What follows a validated write, or a plan with nothing to write (`after`):

    after               from                 when
    none                -                    the device already runs what the bank holds
    manual_power_cycle  -                    the boot hook starts once the device is unplugged
    manual_reboot       -                    a restart finishes it, and none was asked for
    reboot_requested    -                    ACPd is asked to restart; `wait` says whether
                                             the run waits for it
    rebooted            reboot_requested     the device went down and came back (wait only)
    reboot_failed       reboot_requested     the request, or the wait, failed

Any other step is a bug in the caller and raises ValueError.

The manifest also keeps the keys earlier versions wrote and read
(write_validated, write_may_have_modified_device, post_write_action,
reboot_requested, rebooted, waited_after_reboot), worked out from the record:
a backup saved by an earlier version is judged by them (services.flash), and
telemetry reports them.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum

from timecapsulesmb.flash_boot import FollowUp


class WriteStatus(str, Enum):
    PLANNED = "planned"
    CANCELLED = "cancelled"
    NOT_NEEDED = "not_needed"
    ATTEMPTING = "attempting"
    FAILED = "failed"
    VALIDATED = "validated"


class AfterWrite(str, Enum):
    NONE = "none"
    MANUAL_POWER_CYCLE = "manual_power_cycle"
    MANUAL_REBOOT = "manual_reboot"
    REBOOT_REQUESTED = "reboot_requested"
    REBOOTED = "rebooted"
    REBOOT_FAILED = "reboot_failed"


_NEXT_STATUS = {
    WriteStatus.PLANNED: frozenset({WriteStatus.CANCELLED, WriteStatus.NOT_NEEDED, WriteStatus.FAILED,
                                    WriteStatus.ATTEMPTING}),
    WriteStatus.ATTEMPTING: frozenset({WriteStatus.FAILED, WriteStatus.VALIDATED}),
}
# What a plan leaves the user to do when no restart is asked for (flash_boot's follow-up).
_MANUAL = {
    FollowUp.NONE: AfterWrite.NONE,
    FollowUp.POWER_CYCLE: AfterWrite.MANUAL_POWER_CYCLE,
    FollowUp.RESTART: AfterWrite.MANUAL_REBOOT,
}
# The post_write_action earlier versions wrote for each `after`.
_POST_WRITE_ACTION = {
    AfterWrite.NONE: "none",
    AfterWrite.MANUAL_POWER_CYCLE: "manual_power_cycle",
    AfterWrite.MANUAL_REBOOT: "manual_reboot",
    AfterWrite.REBOOT_REQUESTED: "ssh_reboot",
    AfterWrite.REBOOTED: "ssh_reboot",
    AfterWrite.REBOOT_FAILED: "ssh_reboot",
}


@dataclass(frozen=True)
class WriteRecord:
    status: WriteStatus = WriteStatus.PLANNED
    # A failed write that had been sent: it may have changed the bank.
    started: bool = False
    stage: str | None = None
    message: str | None = None
    after: AfterWrite | None = None
    # With a restart asked for: whether the run waits for the device to come back.
    wait: bool = False

    @property
    def may_have_modified(self) -> bool:
        """The bank may no longer be what the backup holds."""
        return self.status in (WriteStatus.ATTEMPTING, WriteStatus.VALIDATED) or (
            self.status is WriteStatus.FAILED and self.started
        )

    @property
    def manual_step(self) -> bool:
        """A validated write that leaves the user to unplug or restart the device."""
        return self.status is WriteStatus.VALIDATED and self.after in (
            AfterWrite.MANUAL_POWER_CYCLE, AfterWrite.MANUAL_REBOOT,
        )

    def _to(self, status: WriteStatus, **changes: object) -> WriteRecord:
        if status not in _NEXT_STATUS.get(self.status, ()):
            raise ValueError(f"flash write record: {self.status.value} cannot become {status.value}")
        return replace(self, status=status, **changes)  # type: ignore[arg-type]

    def cancelled(self, *, stage: str, message: str) -> WriteRecord:
        return self._to(WriteStatus.CANCELLED, stage=stage, message=message)

    def not_needed(self) -> WriteRecord:
        return self._to(WriteStatus.NOT_NEEDED)

    def attempting(self, *, stage: str) -> WriteRecord:
        return self._to(WriteStatus.ATTEMPTING, stage=stage)

    def failed(self, *, stage: str, message: str) -> WriteRecord:
        return self._to(WriteStatus.FAILED, started=self.status is WriteStatus.ATTEMPTING, stage=stage,
                        message=message)

    def validated(self) -> WriteRecord:
        return self._to(WriteStatus.VALIDATED, stage=None, message=None)

    def _then(self, after: AfterWrite, *, wait: bool = False) -> WriteRecord:
        if self.status not in (WriteStatus.VALIDATED, WriteStatus.NOT_NEEDED) or self.after is not None:
            raise ValueError(f"flash write record: nothing follows {self._name()} with {after.value}")
        return replace(self, after=after, wait=wait)

    def without_reboot(self, follow_up: FollowUp) -> WriteRecord:
        """What the plan's follow-up leaves the user to do, with no restart asked for."""
        return self._then(_MANUAL[follow_up])

    def reboot_requested(self, *, wait: bool) -> WriteRecord:
        return self._then(AfterWrite.REBOOT_REQUESTED, wait=wait)

    def rebooted(self) -> WriteRecord:
        if self.after is not AfterWrite.REBOOT_REQUESTED or not self.wait:
            raise ValueError(f"flash write record: {self._name()} did not wait for a restart")
        return replace(self, after=AfterWrite.REBOOTED)

    def reboot_failed(self) -> WriteRecord:
        if self.after is not AfterWrite.REBOOT_REQUESTED:
            raise ValueError(f"flash write record: {self._name()} asked for no restart")
        return replace(self, after=AfterWrite.REBOOT_FAILED)

    def _name(self) -> str:
        return self.status.value if self.after is None else f"{self.status.value}/{self.after.value}"

    def to_jsonable(self) -> dict[str, object]:
        if self.status is WriteStatus.PLANNED:
            raise ValueError("flash write record: nothing to save before a step")
        record: dict[str, object] = {
            "status": self.status.value,
            "write_validated": self.status is WriteStatus.VALIDATED,
            "write_may_have_modified_device": self.may_have_modified,
        }
        if self.stage is not None:
            record["stage"] = self.stage
        if self.message is not None:
            record["message"] = self.message
        if self.after is not None:
            record.update({
                "after_write": self.after.value,
                "post_write_action": _POST_WRITE_ACTION[self.after],
                "reboot_requested": self.after in (AfterWrite.REBOOT_REQUESTED, AfterWrite.REBOOTED,
                                                   AfterWrite.REBOOT_FAILED),
                "rebooted": self.after is AfterWrite.REBOOTED,
                "waited_after_reboot": self.after is AfterWrite.REBOOTED,
                "reboot_wait": self.wait,
            })
        return record

    @classmethod
    def from_manifest(cls, value: object) -> WriteRecord | None:
        """The record a manifest holds, or None. This version reads back only the
        records it saved itself; `after` is unknown in an earlier version's."""
        if not isinstance(value, Mapping):
            return None
        try:
            status = WriteStatus(value.get("status"))
            after = AfterWrite(value["after_write"]) if "after_write" in value else None
        except ValueError:
            return None
        if status is WriteStatus.PLANNED:
            return None
        stage, message = value.get("stage"), value.get("message")
        return cls(
            status=status,
            started=status is WriteStatus.FAILED and bool(value.get("write_may_have_modified_device")),
            stage=stage if isinstance(stage, str) else None,
            message=message if isinstance(message, str) else None,
            after=after,
            wait=bool(value.get("reboot_wait")),
        )
