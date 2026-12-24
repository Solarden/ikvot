"""Finds the start and the end of a run in what Valetudo says about the robot. No I/O, all times in Unix ms."""

from dataclasses import asdict, dataclass
from enum import StrEnum

# Valetudo sends the flag and the battery level just after the status, so an end is settled once they had time to come.
SETTLE_MS = 60_000
ERROR_WINDOW_MS = 30 * 60_000
# A robot that docks with this much or less may only be recharging in the middle of a run.
LOW_BATTERY = 30
# Valetudo sends a map at least this often, whatever the robot does. A longer silence hides a part of the run.
SILENCE_MS = 5 * 60_000
# After a lost connection Valetudo sends the map and, seconds later, the status.
STATUS_WAIT_MS = 30_000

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


@dataclass(slots=True)
class _Ending:
    """The signs that the run is ending, forgotten when the robot goes on."""

    # The status that ends the run when nothing follows it in time.
    waiting_in: Status | None = None
    waiting_since: int = 0
    ended_at: int = 0
    battery: int | None = None
    stopped: bool = False
    error: str | None = None
    missed_end: bool = False
    new_clean_asked: bool = False


class RunDetector:
    """A run starts at `cleaning` and ends when the robot has stopped working and does not go on in time.

    For a run that was open when Ikvot stopped, `last_seen` and `saved` are what `last_seen` and `state` were then.
    """

    def __init__(self, resume_window: int, last_seen: int | None = None, saved: dict | None = None) -> None:
        self._resume_window = resume_window
        self._last_seen = last_seen or 0
        self._in_run = last_seen is not None
        self._status: Status | None = None
        # The first and the last map of those that wait for a status.
        self._unsure_since = 0
        self._unsure_until = 0
        self._battery: int | None = None
        saved = saved or {}
        self._resumable: bool = saved.get("resumable", False)
        self._map_lost: bool = saved.get("map_lost", False)
        self._ending = _Ending(**saved.get("ending", {}))
        if self._ending.waiting_in is not None:
            self._ending.waiting_in = Status(self._ending.waiting_in)

    @property
    def state(self) -> dict:
        """What a restart in the middle of a run must not lose, ready for JSON."""
        return {"resumable": self._resumable, "map_lost": self._map_lost, "ending": asdict(self._ending)}

    @property
    def last_seen(self) -> int:
        """When the robot was last heard from."""
        return self._last_seen

    @property
    def cleaning(self) -> bool:
        return self._status is Status.CLEANING

    def knows_status(self, now: int) -> bool:
        """False at the start and after a silence: the run may be over, and the next status tells."""
        if self._status is None:
            return False

        if self._silence(now) <= SILENCE_MS:
            return True

        if now - self._unsure_until > SILENCE_MS:
            self._unsure_since = now

        self._unsure_until = now

        # No status comes when only the maps had stopped for a while.
        return now - self._unsure_since >= STATUS_WAIT_MS

    def status(self, status: Status, now: int) -> list[Event]:
        silence = self._silence(now)
        if status is self._status and silence <= SILENCE_MS:
            return []

        events = self.tick(now)

        if self._in_run and self._ending.waiting_in is None and silence > max(self._resume_window, SILENCE_MS):
            self._ending.missed_end, self._ending.ended_at = True, self._last_seen
            events.append(self._end())

        if status in (Status.DOCKED, Status.IDLE) and silence > SILENCE_MS and self._may_go_on():
            self._ending.missed_end = True

        self._status = status

        if status is Status.CLEANING:
            events += self._clean(now)
        elif self._in_run:
            self._stop_working(status, now)

        self.seen(now)

        return events

    def _stop_working(self, status: Status, now: int) -> None:
        ending = self._ending

        if status in (Status.RETURNING, Status.PAUSED):
            ending.stopped |= status is Status.PAUSED

            # A robot can report a pause once its error clears. It still has to go on in time.
            if status is Status.RETURNING or ending.waiting_in is not Status.ERROR:
                ending.waiting_in = None
                ending.ended_at, ending.battery = now, self._battery
        elif self._ends_work(status):
            ending.missed_end |= status is not Status.ERROR and self._silence(now) > SILENCE_MS
            ending.stopped |= status is Status.IDLE
            if status is Status.ERROR:
                ending.error = "unknown error"

            ending.waiting_in, ending.waiting_since = status, now
            ending.ended_at = self._last_seen if ending.missed_end else now
            ending.battery = self._battery

    def _ends_work(self, status: Status) -> bool:
        # An error or an idle robot on the dock says nothing about the run that got it there. Docking always counts.
        if status is Status.DOCKED:
            return self._ending.waiting_in is not Status.DOCKED

        return status in (Status.IDLE, Status.ERROR) and self._ending.waiting_in is None

    def _clean(self, now: int) -> list[Event]:
        events: list[Event] = []

        if self._ending.new_clean_asked:
            self._ending.ended_at = self._ending.ended_at or now
            events.append(self._end())

        if not self._in_run:
            self._in_run, self._map_lost = True, False
            events.append(Started(now, self._battery))

        self._ending = _Ending()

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
        if self._ending.waiting_in is not None and self._ending.battery is None:
            self._ending.battery = level

    def error_description(self, text: str) -> None:
        if self._status is Status.ERROR and self._ending.waiting_in is Status.ERROR:
            self._ending.error = text

    def stop_asked(self) -> None:
        """Someone told the robot to stop or go home. Without this a run cut short looks like a finished one."""
        if self._status is Status.CLEANING:
            self._ending.stopped = True

    def clean_asked(self, *, new_task: bool = False) -> None:
        """Someone told the robot to clean, so a `cleaning` that follows may be a new run.

        Without rooms or zones, which make a `new_task`, the command also sends on a robot freed from an error or one
        with an unfinished task.
        """
        waiting_in = self._ending.waiting_in

        if new_task:
            self._ending.new_clean_asked = self._in_run and self._status not in (None, Status.CLEANING)
        else:
            goes_on = waiting_in in (None, Status.ERROR) or self._resumable
            self._ending.new_clean_asked = not goes_on

    def map_lost(self) -> None:
        # On the dock it says nothing about the run that got the robot there.
        if self._ending.waiting_in is not Status.DOCKED:
            self._map_lost = True

    def tick(self, now: int) -> list[Event]:
        ending = self._ending
        if ending.waiting_in is None:
            return []

        # The clock was set back.
        ending.waiting_since = min(ending.waiting_since, now)
        if now - ending.waiting_since < self._window():
            return []

        if self._silence(now) > SILENCE_MS and self._may_go_on():
            ending.missed_end = True

        return [self._end()]

    def _may_go_on(self) -> bool:
        """Whether the robot is only recharging. Out of Ikvot's sight it may then clean the rest and dock again."""
        return self._ending.waiting_in in (Status.DOCKED, Status.IDLE) and self._window() > SETTLE_MS

    def _window(self) -> int:
        ending = self._ending
        if ending.waiting_in is Status.ERROR:
            return ERROR_WINDOW_MS

        low = ending.waiting_in is Status.DOCKED and ending.battery is not None and ending.battery <= LOW_BATTERY

        return max(self._resume_window, SETTLE_MS) if low or self._resumable else SETTLE_MS

    def _end(self) -> Ended:
        ending = self._ending

        if self._map_lost:
            result, message = Result.ERROR, MAP_LOST
        elif ending.missed_end:
            result, message = Result.ERROR, MISSED_END
        elif ending.error is not None:
            result, message = Result.ERROR, ending.error
        else:
            result, message = Result.STOPPED if ending.stopped or self._resumable else Result.FINISHED, None

        self._in_run = False
        self._ending = _Ending()

        return Ended(ending.ended_at, result, message, ending.battery)
