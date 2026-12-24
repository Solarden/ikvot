"""Turns Valetudo's MQTT messages into stored runs."""

import json
import logging
from collections.abc import Callable

from ikvot.coverage import cover
from ikvot.path import PathTracker
from ikvot.runs import Ended, Event, RunDetector, Started, Status
from ikvot.store import Store
from ikvot.valetudo_map import Classifier, Kind, MapError, ValetudoMap, inflate, parse

log = logging.getLogger(__name__)

# A robot starts a few seconds after it is asked to. Later than this, something else started it.
REQUEST_VALID_MS = 60_000
SAVE_EVERY_MS = 60_000


class Recorder:
    """Takes messages and the time in one thread, writes to the store. All times are Unix ms."""

    def __init__(self, store: Store, base_topic: str, resume_window: int, cleaning_width: int) -> None:
        self._store = store
        self._cleaning_width = cleaning_width
        self._handlers: dict[str, Callable[[bytes, int], None]] = {
            f"{base_topic}/MapData/map-data": self._on_map,
            f"{base_topic}/StatusStateAttribute/status": self._on_status,
            f"{base_topic}/StatusStateAttribute/flag": self._on_flag,
            f"{base_topic}/StatusStateAttribute/error_description": self._on_error_description,
            f"{base_topic}/BatteryStateAttribute/level": self._on_battery,
            f"{base_topic}/CurrentStatisticsCapability/area": self._on_area,
            f"{base_topic}/BasicControlCapability/operation/set": self._on_operation,
            f"{base_topic}/ZoneCleaningCapability/start/set": self._on_zone_clean,
            f"{base_topic}/MapSegmentationCapability/clean/set": self._on_segment_clean,
        }
        # Home Assistant's vacuum entity sends its commands here. The level in the middle holds the entity's id.
        self._entity_commands = f"{base_topic}/hass/+/command"

        last_map = store.last_map()
        self._classifier = Classifier(parse(last_map) if last_map else None)
        run = store.open_run()
        self._run_id = run.id if run else None
        self._saved: dict | None = None
        self._saved_at = 0
        self._detector = RunDetector(resume_window, run.last_seen, run.detector) if run else RunDetector(resume_window)
        self._tracker = PathTracker(run.strand, run.points) if run else PathTracker()
        self._map: dict | None = None
        self._area: int | None = None
        self._rooms_active = False
        self._requested: tuple[int, list[str]] | None = None
        self._path: tuple[int, ...] | None = None
        self._old_path: tuple[int, ...] | None = None
        self._warned_of_lines = False
        self._early_map: tuple[dict, ValetudoMap] | None = None
        self._work_out_coverage()

    @property
    def topics(self) -> list[str]:
        return [*self._handlers, self._entity_commands]

    @property
    def rooms(self) -> tuple[int | None, dict[str, str | None]] | None:
        """The vendorMapId of the last good map and its rooms' names by segment id, or None before the first one."""
        last = self._classifier.segmented

        return (last.vendor_map_id, {segment.id: segment.name for segment in last.segments}) if last else None

    def on_message(self, topic: str, payload: bytes, now: int) -> None:
        # The only topic outside the table is the one with the wildcard.
        handler = self._handlers.get(topic, self._on_operation)
        try:
            handler(payload, now)
        except MapError as error:
            log.warning("%s: dropped, %s", topic, error)
        except UnreadableError:
            log.warning("%s: dropped, unreadable", topic)

        self._save_open_run()

    def tick(self, now: int) -> None:
        """Call this about once a second: a run ends when nothing has happened for a while."""
        self._apply(self._detector.tick(now))

    def _save_open_run(self) -> None:
        """Keep what a restart would lose."""
        if self._run_id is None:
            return

        state, last_seen = self._detector.state, self._detector.last_seen
        if state == self._saved and last_seen - self._saved_at < SAVE_EVERY_MS:
            return

        # The run may end while Ikvot is down, and no map comes before that is noticed.
        if self._map and state["ending"]["waiting_in"]:
            self._store.set_map(self._run_id, self._map)

        self._store.save_open_run(self._run_id, state, last_seen, self._area)
        self._saved, self._saved_at = state, last_seen

    def _on_status(self, payload: bytes, now: int) -> None:
        text = _text(payload)
        if text not in Status:
            raise UnreadableError

        self._apply(self._detector.status(Status(text), now))
        if self._early_map:
            self._use_map(*self._early_map, now)

    def _on_flag(self, payload: bytes, now: int) -> None:
        self._detector.flag(_text(payload))

    def _on_error_description(self, payload: bytes, now: int) -> None:
        self._detector.error_description(_text(payload))

    def _on_battery(self, payload: bytes, now: int) -> None:
        self._detector.battery(_number(payload))

    def _on_area(self, payload: bytes, now: int) -> None:
        self._area = _number(payload)

    def _on_operation(self, payload: bytes, now: int) -> None:
        operation = _text(payload)

        if operation in ("STOP", "HOME"):
            self._detector.stop_asked()
        elif operation == "START":
            self._detector.clean_asked()

    def _on_zone_clean(self, payload: bytes, now: int) -> None:
        self._requested = None
        self._detector.clean_asked(new_task=True)

    def _on_segment_clean(self, payload: bytes, now: int) -> None:
        try:
            segment_ids = [str(segment_id) for segment_id in json.loads(payload)["segment_ids"]]
        except (ValueError, KeyError, TypeError, RecursionError):
            raise UnreadableError from None

        self._requested = now, segment_ids
        self._detector.clean_asked(new_task=True)

    def _on_map(self, payload: bytes, now: int) -> None:
        raw = inflate(payload)
        valetudo_map = parse(raw)
        # Valetudo draws the placeholder itself, before it has heard from the robot.
        if valetudo_map.placeholder:
            return

        # The broker and Valetudo may send the map before the status. Without the status it is not known yet whether
        # this map belongs to the run that is open in the store.
        if self._detector.knows_status(now):
            self._use_map(raw, valetudo_map, now)
        else:
            self._early_map = raw, valetudo_map

    def _use_map(self, raw: dict, valetudo_map: ValetudoMap, now: int) -> None:
        self._early_map = None
        self._detector.seen(now)
        kind = self._classifier.classify(valetudo_map, now=now, cleaning=self._detector.cleaning)
        if kind is Kind.LOST:
            self._detector.map_lost()

        if kind is not Kind.USABLE:
            return

        path = self._newest_line(valetudo_map)
        if self._run_id is not None:
            self._record_map(self._run_id, raw, valetudo_map, path, now)

        self._path = path

    def _newest_line(self, valetudo_map: ValetudoMap) -> tuple[int, ...] | None:
        if len(valetudo_map.paths) > 1 and not self._warned_of_lines:
            self._warned_of_lines = True
            log.warning("this robot sends its path in several lines, which Ikvot follows only roughly")

        return valetudo_map.paths[-1] if valetudo_map.paths else None

    def _record_map(
        self, run_id: int, raw: dict, valetudo_map: ValetudoMap, path: tuple[int, ...] | None, now: int
    ) -> None:
        active = [segment.id for segment in valetudo_map.segments if segment.active]

        if active and not self._rooms_active:
            self._rooms_active = True
            self._store.set_rooms(run_id, active, "active")

        if path is None or path == self._old_path:
            self._map = self._map or raw

            return

        self._map = raw
        self._old_path = None
        piece = self._tracker.add(path)
        if piece:
            self._store.add_piece(run_id, piece, now)

    def _apply(self, events: list[Event]) -> None:
        for event in events:
            if isinstance(event, Started):
                self._start(event)
            else:
                self._end(event)

    def _start(self, started: Started) -> None:
        self._run_id, self._saved = self._store.start_run(started), None
        self._tracker = PathTracker()
        # Some firmwares keep the last run's path on the map until the new run has one.
        self._old_path = self._path
        self._map, self._area, self._rooms_active = None, None, False
        if self._requested and started.at - self._requested[0] <= REQUEST_VALID_MS:
            self._store.set_rooms(self._run_id, self._requested[1], "command")

        self._requested = None
        log.info("run %d started", self._run_id)

    def _end(self, ended: Ended) -> None:
        if self._map:
            self._store.set_map(self._run_id, self._map)

        self._store.end_run(self._run_id, ended, self._area)
        log.info("run %d ended: %s%s", self._run_id, ended.result, f", {ended.message}" if ended.message else "")
        self._run_id = None
        self._work_out_coverage()

    def _work_out_coverage(self) -> None:
        for run_id in self._store.runs_without_coverage(self._cleaning_width):
            run = self._store.stored_run(run_id)
            try:
                rooms = cover(run.map, run.strands, self._cleaning_width, run.rooms)
            except (ArithmeticError, KeyError, TypeError, ValueError):
                # Stored as a run without rooms, so that it is not tried again at every start.
                log.warning("run %d: no coverage, its map can't be read", run_id)
                rooms = []

            self._store.set_coverage(run_id, self._cleaning_width, rooms)


class UnreadableError(ValueError):
    pass


def _text(payload: bytes) -> str:
    try:
        return payload.decode()
    except UnicodeDecodeError:
        raise UnreadableError from None


def _number(payload: bytes) -> int:
    try:
        number = round(float(payload))
    except (ValueError, OverflowError):
        raise UnreadableError from None

    # SQLite takes no whole number above 64 bits, and a retained one would stop Ikvot at every start.
    if abs(number) >= 2**63:
        raise UnreadableError

    return number
