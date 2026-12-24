"""One map push from Valetudo: inflate it, read what Ikvot needs, and tell a usable map from a lost one."""

import json
import re
import zlib
from dataclasses import dataclass, field
from enum import StrEnum

MAX_JSON_BYTES = 8 * 1024 * 1024  # A flat's map is tens of KB.
ORIGIN_HOLD_MS = 15_000  # A robot on a good run can pass the origin, so one push there proves nothing.

type Point = tuple[int, int]


class MapError(ValueError):
    """A payload that is not a readable map. The message never quotes the payload, which is a floor plan."""


@dataclass(frozen=True, slots=True)
class Segment:
    id: str
    name: str | None
    active: bool


@dataclass(frozen=True, slots=True)
class ValetudoMap:
    placeholder: bool
    vendor_map_id: int | None
    segments: tuple[Segment, ...]
    origin: Point
    robot: Point | None = field(repr=False)
    # Flat [x0, y0, x1, y1, ...] in cm. Some firmwares send several separate lines; a docked map has none.
    paths: tuple[tuple[int, ...], ...] = field(repr=False)


# Robots number their rooms. The id also becomes part of Home Assistant's ids and templates.
_SEGMENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class Kind(StrEnum):
    PLACEHOLDER = "placeholder"
    LOST = "lost"
    USABLE = "usable"


def inflate(payload: bytes) -> dict:
    """The map JSON inside a `MapData/map-data` payload."""
    inflater = zlib.decompressobj()
    try:
        text = inflater.decompress(payload, MAX_JSON_BYTES + 1)
    except zlib.error:
        raise MapError("not zlib data") from None

    if len(text) > MAX_JSON_BYTES:
        raise MapError(f"larger than {MAX_JSON_BYTES} bytes inflated")

    if not inflater.eof:
        raise MapError("cut short")

    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        raise MapError("not JSON") from None

    if not isinstance(raw, dict):
        raise MapError("not a JSON object")

    return raw


def parse(raw: dict) -> ValetudoMap:
    try:
        return _parse(raw)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise MapError("not in Valetudo's map format") from None


def _parse(raw: dict) -> ValetudoMap:
    meta = raw["metaData"]
    vendor_map_id = meta.get("vendorMapId")
    if vendor_map_id is not None and not _is_whole(vendor_map_id):
        raise ValueError("vendorMapId is not a whole number")

    robots = _entities(raw, "robot_position")
    segments = tuple(
        Segment(id=segment_id(layer), name=segment_name(layer), active=_active(layer))
        for layer in raw["layers"]
        if layer["type"] == "segment"
    )

    return ValetudoMap(
        placeholder=meta.get("defaultMap") is True,
        vendor_map_id=vendor_map_id,
        segments=segments,
        # The firmware's own origin is drawn at the middle of the grid.
        origin=(raw["size"]["x"] // 2, raw["size"]["y"] // 2),
        robot=(robots[0][0], robots[0][1]) if robots else None,
        paths=_entities(raw, "path"),
    )


def segment_id(layer: dict) -> str:
    text = str(layer["metaData"]["segmentId"])
    if not _SEGMENT_ID.fullmatch(text):
        raise ValueError("a segmentId with other characters than letters, digits, _ and -")

    return text


def segment_name(layer: dict) -> str | None:
    name = layer["metaData"].get("name")

    # A name cut in the middle of an emoji can't be stored.
    return str(name).encode(errors="replace").decode() if name else None


def _active(layer: dict) -> bool:
    return layer["metaData"].get("active") is True


def _is_whole(value: object) -> bool:
    # Up to what SQLite can store.
    return type(value) is int and abs(value) < 2**63


def _entities(raw: dict, entity_type: str) -> tuple[tuple[int, ...], ...]:
    found = tuple(tuple(entity["points"]) for entity in raw["entities"] if entity["type"] == entity_type)

    for points in found:
        if not points or len(points) % 2 or not all(map(_is_whole, points)):
            raise ValueError("points are not pairs of whole numbers")

    return found


class Classifier:
    """Judges each map against the ones before it, since a lost map can look like a good one on its own."""

    def __init__(self, last_known: ValetudoMap | None = None) -> None:
        self._segmented = last_known if last_known and last_known.segments else None
        self._at_origin_since: int | None = None

    @property
    def segmented(self) -> ValetudoMap | None:
        """The last good map with rooms."""
        return self._segmented

    def classify(self, valetudo_map: ValetudoMap, *, now: int, cleaning: bool) -> Kind:
        """`now` is the map's arrival time in Unix ms."""
        # Valetudo draws the placeholder itself, so it says nothing about where the robot is.
        if valetudo_map.placeholder:
            return Kind.PLACEHOLDER

        if self._held_at_origin(valetudo_map, now, cleaning) or self._segments_gone(valetudo_map):
            return Kind.LOST

        if valetudo_map.segments:
            self._segmented = valetudo_map

        return Kind.USABLE

    def _held_at_origin(self, valetudo_map: ValetudoMap, now: int, cleaning: bool) -> bool:
        if not cleaning or valetudo_map.robot != valetudo_map.origin:
            self._at_origin_since = None

            return False

        if self._at_origin_since is None:
            self._at_origin_since = now

        return now - self._at_origin_since >= ORIGIN_HOLD_MS

    def _segments_gone(self, valetudo_map: ValetudoMap) -> bool:
        if valetudo_map.segments or self._segmented is None:
            return False

        # Id 0 is a temporary map on some robots and an ordinary first map on others. Any other new id is a new map,
        # which has no rooms yet.
        return valetudo_map.vendor_map_id in (self._segmented.vendor_map_id, 0)
