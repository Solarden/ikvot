"""Finds the start and the end of a run in what Valetudo says about the robot. No I/O, all times in Unix ms."""

from dataclasses import dataclass
from enum import StrEnum

# Valetudo sends the flag and the battery level just after the status, so an end is settled once they had time to come.
SETTLE_MS = 60_000
ERROR_WINDOW_MS = 30 * 60_000
# A robot that docks with this much or less may only be recharging in the middle of a run.
LOW_BATTERY = 30
# Valetudo sends a map at least this often, whatever the robot does. A longer silence hides a part of the run.
SILENCE_MS = 5 * 60_000

MISSED_END = "Ikvot did not see the run end"
MAP_LOST = "map lost"


class Status(StrEnum):
    ERROR = "error"
    DOCKED = "docked"
    IDLE = "idle"
    RETURNING = "returning"
    CLEANING = "cleaning"
    PAUSED = "paused"
    MANUAL_CONTROL = "manual_control"
    MOVING = "moving"


class Result(StrEnum):
    FINISHED = "finished"
    STOPPED = "stopped"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Started:
    at: int
    battery: int | None


@dataclass(frozen=True, slots=True)
class Ended:
    at: int
    result: Result
    message: str | None
    battery: int | None


type Event = Started | Ended


class RunDetector:
    """A run starts at `cleaning` and ends when the robot has stopped working and does not go on in time.

    `last_seen` is the last stored moment of a run that was open when Ikvot stopped, or None.
    """

    def __init__(self, resume_window: int, last_seen: int | None = None) -> None:
        self._resume_window = resume_window
        self._last_seen = last_seen or 0
        self._in_run = last_seen is not None
        self._status: Status | None = None
        self._resumable = False
        self._battery: int | None = None
        self._map_lost = False
        self._go_on()

    def _go_on(self) -> None:
        """Forget every sign that the run was ending."""
        self._waiting_in: Status | None = None
        self._waiting_since = 0
        self._ended_at = 0
        self._end_battery: int | None = None
        self._stopped = False
        self._error: str | None = None
        self._missed_end = False
        self._new_clean_asked = False

    @property
    def in_run(self) -> bool:
        return self._in_run

    @property
    def knows_status(self) -> bool:
        return self._status is not None

    @property
    def cleaning(self) -> bool:
        return self._status is Status.CLEANING

    def status(self, status: Status, now: int) -> list[Event]:
        # Valetudo repeats the status at every poll.
        if status is self._status:
            return []

        events = self.tick(now)
        self._status = status
        if status is Status.CLEANING:
            events += self._clean(now)
        elif self._in_run:
            self._stop_working(status, now)

        self.seen(now)

        return events

    def _stop_working(self, status: Status, now: int) -> None:
        if status in (Status.RETURNING, Status.PAUSED):
            self._waiting_in = None
            self._stopped |= status is Status.PAUSED
        elif self._ends_work(status):
            self._missed_end |= status is not Status.ERROR and self._silence(now) > SILENCE_MS
            self._stopped |= status is Status.IDLE
            if status is Status.ERROR:
                self._error = "unknown error"

            self._waiting_in, self._waiting_since = status, now
            self._ended_at = self._last_seen if self._missed_end else now
            self._end_battery = self._battery

    def _ends_work(self, status: Status) -> bool:
        # An error or an idle robot on the dock says nothing about the run that got it there. Docking always counts.
        if status is Status.DOCKED:
            return self._waiting_in is not Status.DOCKED

        return status in (Status.IDLE, Status.ERROR) and self._waiting_in is None

    def _clean(self, now: int) -> list[Event]:
        events: list[Event] = []
        if self._new_clean_asked and not self._resumable:
            events.append(self._end())
        elif self._in_run and self._waiting_in is None and self._silence(now) > max(self._resume_window, SILENCE_MS):
            self._missed_end, self._ended_at = True, self._last_seen
            events.append(self._end())

        if not self._in_run:
            self._in_run, self._map_lost = True, False
            events.append(Started(now, self._battery))

        self._go_on()

        return events

    def seen(self, now: int) -> None:
        """The robot has just been heard from."""
        self._last_seen = now

    def _silence(self, now: int) -> int:
        return now - self._last_seen

    def flag(self, flag: str) -> None:
        self._resumable = flag == "resumable"

    def battery(self, level: int) -> None:
        self._battery = level
        if self._waiting_in is not None and self._end_battery is None:
            self._end_battery = level

    def error_description(self, text: str) -> None:
        if self._error is not None and self._status is Status.ERROR:
            self._error = text

    def stop_asked(self) -> None:
        """Someone told the robot to stop or go home. Without this a run cut short looks like a finished one."""
        if self._status is Status.CLEANING:
            self._stopped = True

    def clean_asked(self) -> None:
        """Someone told the robot to clean, so a `cleaning` that follows is a new run and not the old one resumed.

        After an error it is the old one: that is how a freed robot is sent on.
        """
        self._new_clean_asked = self._waiting_in in (Status.DOCKED, Status.IDLE)

    def map_lost(self) -> None:
        self._map_lost = True

    def tick(self, now: int) -> list[Event]:
        if self._waiting_in is None or now - self._waiting_since < self._window():
            return []

        return [self._end()]

    def _window(self) -> int:
        if self._waiting_in is Status.ERROR:
            return ERROR_WINDOW_MS

        low = self._waiting_in is Status.DOCKED and self._end_battery is not None and self._end_battery <= LOW_BATTERY

        return max(self._resume_window, SETTLE_MS) if low or self._resumable else SETTLE_MS

    def _end(self) -> Ended:
        if self._map_lost:
            result, message = Result.ERROR, MAP_LOST
        elif self._missed_end:
            result, message = Result.ERROR, MISSED_END
        elif self._error is not None:
            result, message = Result.ERROR, self._error
        else:
            result, message = Result.STOPPED if self._stopped or self._resumable else Result.FINISHED, None

        ended = Ended(self._ended_at, result, message, self._end_battery)
        self._in_run = False
        self._go_on()

        return ended
