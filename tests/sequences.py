"""What Valetudo sends during a clean, as lists of (second, topic, payload), drawn on the flat of `tests/maps.py`."""

import json

from tests.maps import deflate, make_map, path

BASE = "valetudo/robot"
MAP = f"{BASE}/MapData/map-data"
STATUS = f"{BASE}/StatusStateAttribute/status"
FLAG = f"{BASE}/StatusStateAttribute/flag"
ERROR = f"{BASE}/StatusStateAttribute/error_description"
BATTERY = f"{BASE}/BatteryStateAttribute/level"
AREA = f"{BASE}/CurrentStatisticsCapability/area"
OPERATION = f"{BASE}/BasicControlCapability/operation/set"
ENTITY = f"{BASE}/hass/robot_vacuum/command"
CLEAN_ROOMS = f"{BASE}/MapSegmentationCapability/clean/set"
CLEAN_ZONES = f"{BASE}/ZoneCleaningCapability/start/set"

type Message = tuple[float, str, bytes]

WHOLE = tuple(path())
POINTS = len(WHOLE) // 2


def status(at: float, value: str, flag: str = "none") -> list[Message]:
    """Valetudo sends the status first and the flag right after it."""
    return [(at, STATUS, value.encode()), (at + 0.01, FLAG, flag.encode())]


def push(at: float, variant: str = "cleaning", **options) -> Message:
    return at, MAP, deflate(make_map(variant, **options))


def pushes(start: float, end: float, first: int, last: int) -> list[Message]:
    """A map every 2 s whose path grows from `first` to `last` points."""
    count = int((end - start) // 2)

    return [push(start + 2 * i, upto=first + (last - first) * i // max(count - 1, 1)) for i in range(count)]


def clean_rooms(at: float, *segment_ids: str) -> Message:
    return at, CLEAN_ROOMS, json.dumps({"segment_ids": segment_ids}).encode()


def docked(at: float) -> list[Message]:
    return [*status(at, "docked"), push(at + 0.5, "docked")]


def whole_clean() -> list[Message]:
    """From the dock at 0 s, cleaning at 10 s, back on the dock at 100 s."""
    return [
        *docked(0),
        *status(10, "cleaning", "segment"),
        *pushes(12, 90, 1, POINTS - 10),
        *status(90, "returning"),
        *pushes(92, 100, POINTS - 9, POINTS),
        *docked(100),
    ]
