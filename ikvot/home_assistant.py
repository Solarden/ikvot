"""Ikvot's sensors in Home Assistant, through MQTT discovery."""

import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from ikvot.coverage import RoomRun, areas, reachable, same_floor
from ikvot.recorder import Recorder
from ikvot.runs import Result
from ikvot.store import Store

DAY_MS = 24 * 60 * 60_000
HISTORY_MS = 90 * DAY_MS
# Runs get older than 30 days without any message from the robot.
REFRESH_MS = 60 * 60_000

ROOM_SENSORS = {
    "last_cleaned": {"device_class": "timestamp"},
    "coverage": {"unit_of_measurement": "%", "state_class": "measurement", "suggested_display_precision": 0},
    "missed_area": {
        "device_class": "area",
        "unit_of_measurement": "m²",
        "state_class": "measurement",
        "suggested_display_precision": 1,
    },
    "runs_30d": {"state_class": "measurement"},
}
LAST_RUN_SENSORS = {
    "coverage": ROOM_SENSORS["coverage"],
    "result": {"device_class": "enum", "options": [str(result) for result in Result]},
}

type Publish = Callable[[str, str], None]


class Sensors:
    """Publishes the sensors' setup and values, each only when it has changed. Every message is meant to be retained."""

    def __init__(self, store: Store, recorder: Recorder, identifier: str, discovery_prefix: str) -> None:
        self._store = store
        self._recorder = recorder
        # Home Assistant allows only these characters in the ids it reads from a topic.
        self._id = "ikvot_" + re.sub(r"[^A-Za-z0-9_-]", "_", identifier)
        self._setup_topic = f"{discovery_prefix}/device/{self._id}/config"
        self._state_topic = f"ikvot/{self._id}/state"
        self.availability_topic = f"ikvot/{self._id}/availability"
        self._connected = False
        self._basis: object = None
        self._published: dict[str, str] = {}

    def connected(self) -> None:
        """Call this at every connection. The broker may have lost what it held."""
        self._connected = True
        self._basis = None
        self._published = {}

    def tick(self, now: int, publish: Publish) -> None:
        """Call this about once a second."""
        if not self._connected:
            return

        rooms = self._recorder.rooms
        last_run = self._store.last_run()
        basis = rooms, last_run, now // REFRESH_MS
        if basis == self._basis:
            return

        announced = self._store.announced_rooms()
        if rooms is None and announced:
            # The next map tells which of them are still there.
            return

        self._basis = basis
        vendor_map_id, names = rooms or (None, {})
        gone = announced - names.keys()
        if gone:
            self._publish(publish, self._setup_topic, self._setup(names, gone))

        self._publish(publish, self._setup_topic, self._setup(names))
        if announced != names.keys():
            self._store.set_announced_rooms(names)

        self._publish(publish, self._state_topic, self._state(vendor_map_id, names, last_run, now))
        self._publish(publish, self.availability_topic, "online")

    def _publish(self, publish: Publish, topic: str, value: object) -> None:
        payload = value if isinstance(value, str) else json.dumps(value)
        if self._published.get(topic) != payload:
            publish(topic, payload)
            self._published[topic] = payload

    def _setup(self, names: Mapping[str, str | None], gone: frozenset[str] = frozenset()) -> dict:
        components = {
            f"last_run_{key}": self._sensor(f"last_run_{key}", f"Last run {key}", f"value_json.last_run.{key}", options)
            for key, options in LAST_RUN_SENSORS.items()
        }
        for segment_id, name in names.items():
            for key, options in ROOM_SENSORS.items():
                component_id = f"room_{segment_id}_{key}"
                label = f"{name or f'Room {segment_id}'} {key.replace('_', ' ')}"
                value = f"value_json.rooms['{segment_id}'].{key}"
                components[component_id] = self._sensor(component_id, label, value, options)

        # A component with nothing but its platform is how Home Assistant is told to remove it.
        for segment_id in sorted(gone):
            components |= {f"room_{segment_id}_{key}": {"platform": "sensor"} for key in ROOM_SENSORS}

        return {
            "device": {"identifiers": [self._id], "name": "Ikvot"},
            "origin": {"name": "Ikvot", "support_url": "https://github.com/Solarden/ikvot"},
            "availability_topic": self.availability_topic,
            "state_topic": self._state_topic,
            "components": components,
        }

    def _sensor(self, component_id: str, name: str, value: str, options: dict) -> dict:
        return {
            "platform": "sensor",
            "unique_id": f"{self._id}_{component_id}",
            "name": name,
            "value_template": f"{{{{ {value} }}}}",
            **options,
        }

    def _state(
        self, vendor_map_id: int | None, names: Mapping[str, str | None], last_run: tuple[int, str] | None, now: int
    ) -> dict:
        cleaned_at = self._store.last_cleaned(vendor_map_id)
        room_runs = self._store.room_runs(now - HISTORY_MS)
        rooms = {}
        # Covered and missed floor of the last run, in cm².
        totals = [0, 0]
        for segment_id in names:
            runs = same_floor([run for run in room_runs.get(segment_id, []) if run.vendor_map_id == vendor_map_id])
            covered, missed = areas(runs[0], reachable(runs)) if runs else (0, 0)
            if runs and last_run and runs[0].run_id == last_run[0]:
                totals = [totals[0] + covered, totals[1] + missed]

            rooms[segment_id] = {
                "last_cleaned": _iso(cleaned_at.get(segment_id)),
                "coverage": _percent(covered, missed),
                "missed_area": round(missed / 10_000, 2) if runs else None,
                "runs_30d": _count_since(runs, now - 30 * DAY_MS),
            }

        return {
            "last_run": {"coverage": _percent(*totals), "result": last_run[1] if last_run else None},
            "rooms": rooms,
        }


def _percent(covered: int, missed: int) -> float | None:
    return round(100 * covered / (covered + missed), 1) if covered + missed else None


def _count_since(runs: list[RoomRun], since: int) -> int:
    return sum(run.ended_at >= since for run in runs)


def _iso(ms: int | None) -> str | None:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="seconds") if ms is not None else None
