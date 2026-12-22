"""Waiting on the device over a network this computer may leave.

For a restart that cannot be requested while this computer is away
(services.reboot.reboot_device), and for the waits after one that only look:
the last look at port 22 (services.reboot) and the check that file sharing
started (services.runtime_verification, services.configure). The restart wait
between them has its own machine, which also has a device that is down to
judge.

  HOME  away() finds this computer elsewhere, or without a network: AWAY
  AWAY  after AWAY_HINT_SECONDS the user is told, once
        away() finds it back: HOME, and the hint is withdrawn

Time away does not count toward the wait's deadline, up to AWAY_LIMIT_SECONDS
in all, so a computer that never comes back ends the wait too.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from timecapsulesmb.checks.connection import Diagnosis, Verdict, away_from_home
from timecapsulesmb.checks.home import HomeNetwork, Observation
from timecapsulesmb.discovery.models import normalize_airport_mac
from timecapsulesmb.integrations import acp
from timecapsulesmb.transport import deadline
from timecapsulesmb.core.install import this_computer
from timecapsulesmb.services.callbacks import OperationCallbacks

# As long as a restart may take to come back (services.reboot).
AWAY_LIMIT_SECONDS = 600
# macOS leaves the device's Wi-Fi for a moment while its radio starts.
AWAY_HINT_SECONDS = 15
POLL_SECONDS = 5


def client_back_message(*, platform: str | None = None) -> str:
    return f"{this_computer(platform, capitalized=True)} is back on the device's network."


@dataclass
class HomeWait:
    host: str
    home: HomeNetwork
    # How long the wait is for a computer that stays home.
    seconds: float
    callbacks: OperationCallbacks
    # The step whose progress line shows the hint.
    stage: str
    wifi_name: str | None = None
    password: str | None = field(default=None, repr=False)
    # What the last work begun may take past the wait (limit).
    extra: float = 0
    left_at: float | None = field(default=None, init=False)
    away_before: float = field(default=0.0, init=False)
    hinted: bool = field(default=False, init=False)
    deadline: float = field(init=False)

    def __post_init__(self) -> None:
        self.deadline = time.monotonic() + self.seconds

    def remaining(self) -> float:
        self.callbacks.stop_if_disconnected()
        return self.left()

    def begin(self) -> tuple[float, Observation]:
        self.callbacks.stop_if_disconnected()
        return time.monotonic(), self.home.observe()

    def interrupted(self, start: tuple[float, Observation]) -> bool:
        # Account for departure before deciding whether the read ran out
        # of time. A successful return after a move is just as stale.
        at, observation = start
        now = self.home.observe()
        away = self.away(since=at, observed=now)
        return away is not None or observation.change(now) is not None

    def away(self, *, since: float | None = None, observed: Observation | None = None) -> Diagnosis | None:
        """The reason this computer is away, or None while it is home."""
        self.callbacks.stop_if_disconnected()
        now = time.monotonic()
        away = away_from_home(self.host, self.home, observed=observed)
        if away and self.left_at is None:
            self.left_at = now if since is None else since
        # Only a fresh identity match can establish a different home. Never
        # send a change while waiting, or query an offline interface.
        if (away and since is None and away.verdict is Verdict.OTHER_NETWORK
                and self.home.airport_mac and self.password and self.left() > 0):
            start = self.home.observe()
            try:
                end = time.monotonic() + min(POLL_SECONDS, self.remaining())
                with deadline.limit(lambda: end - time.monotonic()):
                    reading = acp.get_properties(self.host, self.password, ("waMA",), timeout=POLL_SECONDS)
            except (deadline.Expired, acp.ACPError):
                reading = {}
            if self.left() <= 0:
                return away
            raw = reading.get("waMA")
            if isinstance(raw, bytes) and self.home.accept_read(
                self.host, normalize_airport_mac(raw.hex(":")), start, following=True, peer=getattr(reading, "peer", None),
            ):
                away = None
            now = time.monotonic()
        if away is None:
            if self.left_at is not None:
                self.away_before += now - self.left_at
                self.left_at = None
            if self.hinted:
                self.hinted = False
                self._show(away=False)
                self.callbacks.message(client_back_message())
            return None
        if not self.hinted and now - self.left_at >= AWAY_HINT_SECONDS:
            self.hinted = True
            self._show(away=True)
            wifi = f" (its Wi-Fi network is \u201c{self.wifi_name}\u201d)" if self.wifi_name else ""
            self.callbacks.message(
                f"{this_computer(capitalized=True)} left the device's network{wifi}. Reconnect it; TimeCapsuleSMB "
                "keeps waiting."
            )
        return away

    def left(self) -> float:
        """Seconds until the wait ends."""
        # While away the home budget is frozen, possibly a fraction of a
        # second before expiry. Poll against the hard limit until we return.
        extension = AWAY_LIMIT_SECONDS if self.left_at is not None else min(self.away_before, AWAY_LIMIT_SECONDS)
        return self.deadline + extension - time.monotonic()

    def limit(self) -> float:
        """Seconds until work already begun has to end: new work begins only
        while some of the wait is left, and gets `extra` to finish."""
        return self.remaining() + self.extra

    def clear(self) -> None:
        if self.hinted:
            self.hinted = False
            self._show(away=False)

    def pause(self, seconds: float = POLL_SECONDS) -> bool:
        """Sleep until the next poll; False when the wait is over."""
        remaining = self.remaining()
        if remaining <= 0:
            self.clear()
            return False
        time.sleep(min(seconds, remaining))
        return True

    def until_home(self) -> bool:
        """Pause, and for as long as this computer is away; False when the
        wait is over."""
        while self.pause():
            if not self.away():
                return True
        return False

    def _show(self, *, away: bool) -> None:
        self.callbacks.progress(self.stage, client_away=away, network_name=self.wifi_name or "")
