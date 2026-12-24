"""Which floor of each room a run covered, and which spots the robot keeps missing. No I/O."""

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import product

from ikvot.valetudo_map import segment_id, segment_name

SPOT_PIXELS = 2
SPOT_CM2 = 100
# A room nobody asked for counts as cleaned from this share of its floor up. Less is a robot passing through.
CLEANED_SHARE = 0.5
# Below this share of matching floor the room has been mapped anew.
SAME_FLOOR_SHARE = 0.9
SHADED_FROM = 2
MAX_PIXELS = 5_000_000  # A room of 1000 m² has 400,000.

type Spot = tuple[int, int]
type Spots = frozenset[Spot]


@dataclass(frozen=True, slots=True, repr=False)
class RoomSpots:
    """The floor of one room, split by how close a run's path came to the centre of each spot."""

    segment_id: str
    name: str | None
    reached: Spots
    # Further than reached, by no more than the pixel that two runs over the same floor can differ by.
    near: Spots
    missed: Spots

    @property
    def floor(self) -> Spots:
        return self.reached | self.near | self.missed


@dataclass(frozen=True, slots=True, repr=False)
class RoomRun:
    run_id: int
    ended_at: int
    vendor_map_id: int | None
    spots: RoomSpots


def cover(raw: dict, strands: Iterable[Sequence[int]], width: int, asked_for: Sequence[str] | None) -> list[RoomSpots]:
    """The rooms a run cleaned, from its map JSON, its path and the cleaning width in cm.

    Raises ValueError for a map whose layers can't be read.
    """
    pixel = raw["pixelSize"]
    rooms = _rooms(raw)
    floor = set().union(*(spots for _, spots in rooms.values()))
    distances = _distances(floor, strands, pixel * SPOT_PIXELS, width / 2 + pixel * math.sqrt(2))
    covered = []

    for room, (name, spots) in rooms.items():
        near = {spot for spot in spots if spot in distances}
        reached = {spot for spot in near if distances[spot] <= width / 2}
        cleaned = len(reached) >= CLEANED_SHARE * len(spots) if asked_for is None else room in asked_for
        if spots and cleaned:
            covered.append(
                RoomSpots(room, name, frozenset(reached), frozenset(near - reached), frozenset(spots - near))
            )

    return covered


def same_floor(runs: Sequence[RoomRun]) -> list[RoomRun]:
    """The runs of one room, newest first, up to the first one from before the room was mapped anew."""
    kept: list[RoomRun] = []

    for run in runs:
        if run.vendor_map_id != runs[0].vendor_map_id or not _floors_match(run.spots.floor, runs[0].spots.floor):
            break

        kept.append(run)

    return kept


def reachable(runs: Iterable[RoomRun]) -> Spots:
    return frozenset().union(*(run.spots.reached for run in runs))


def missed(run: RoomRun, reachable_spots: Spots) -> Spots:
    """The reachable spots a run skipped."""
    skipped = run.spots.missed & reachable_spots

    # The near spots at the rim of a skipped patch were not cleaned either.
    return skipped | (run.spots.near & reachable_spots & _grown(skipped))


def areas(run: RoomRun, reachable_spots: Spots) -> tuple[int, int]:
    """Covered and missed floor in cm²."""
    skipped = missed(run, reachable_spots)

    return len(run.spots.floor & reachable_spots - skipped) * SPOT_CM2, len(skipped) * SPOT_CM2


def often_missed(runs: Sequence[RoomRun]) -> dict[Spot, int]:
    """How many of the runs missed each spot, for the spots missed more than once."""
    reachable_spots = reachable(runs)
    counts = Counter(spot for run in runs for spot in missed(run, reachable_spots))

    return {spot: count for spot, count in counts.items() if count >= SHADED_FROM}


def _rooms(raw: dict) -> dict[str, tuple[str | None, set[Spot]]]:
    pixels: Counter[tuple[Spot, str]] = Counter()
    names: dict[str, str | None] = {}

    for layer in raw["layers"]:
        if layer["type"] != "segment":
            continue

        room = segment_id(layer)
        names[room] = segment_name(layer)
        runs = layer["compressedPixels"]
        if sum(map(abs, runs[2::3])) > MAX_PIXELS:
            raise ValueError("a room larger than any map")

        for x, y, count in zip(runs[::3], runs[1::3], runs[2::3], strict=True):
            for pixel in range(x, x + count):
                pixels[(pixel // SPOT_PIXELS, y // SPOT_PIXELS), room] += 1

    # A spot has four pixels, so only an even split leaves two rooms here, and then the last one gets it.
    owners = {spot: room for (spot, room), count in sorted(pixels.items()) if count >= 2}
    rooms = {room: (name, set()) for room, name in names.items()}
    for spot, room in owners.items():
        rooms[room][1].add(spot)

    return rooms


def _distances(floor: set[Spot], strands: Iterable[Sequence[int]], size: int, limit: float) -> dict[Spot, float]:
    """The distance in cm from the centre of each spot to the path, for the spots within `limit` of it."""
    distances: dict[Spot, float] = {}
    if not floor:
        return distances

    # A point far outside the map would otherwise ask for a huge box.
    low = [min(spot[axis] for spot in floor) for axis in (0, 1)]
    high = [max(spot[axis] for spot in floor) for axis in (0, 1)]

    def cells(axis: int, a: int, b: int) -> range:
        first = math.floor((min(a, b) - limit) / size)
        last = math.floor((max(a, b) + limit) / size)

        return range(max(first, low[axis]), min(last, high[axis]) + 1)

    for x0, y0, x1, y1 in _lines(strands):
        columns, rows = cells(0, x0, x1), cells(1, y0, y1)

        # The box around a long slanted line can be far larger than the floor.
        for spot in product(columns, rows) if len(columns) * len(rows) < len(floor) else floor:
            if spot in floor:
                distance = _to_line((spot[0] + 0.5) * size, (spot[1] + 0.5) * size, x0, y0, x1, y1)
                if distance <= limit and distance < distances.get(spot, math.inf):
                    distances[spot] = distance

    return distances


def _lines(strands: Iterable[Sequence[int]]) -> set[tuple[int, int, int, int]]:
    lines = set()

    for points in strands:
        # A strand of one point is a line of no length.
        ends = [*points[2:], *points[-2:]] if len(points) > 2 else points
        lines |= set(zip(points[::2], points[1::2], ends[::2], ends[1::2], strict=True))

    return lines


def _to_line(x: float, y: float, x0: int, y0: int, x1: int, y1: int) -> float:
    dx, dy = x1 - x0, y1 - y0
    length2 = dx * dx + dy * dy
    along = min(1.0, max(0.0, ((x - x0) * dx + (y - y0) * dy) / length2)) if length2 else 0.0

    return math.hypot(x - x0 - along * dx, y - y0 - along * dy)


def _floors_match(floor: Spots, other: Spots) -> bool:
    return all(len(a & _grown(b)) >= SAME_FLOOR_SHARE * len(a) for a, b in ((floor, other), (other, floor)))


def _grown(spots: Iterable[Spot]) -> Spots:
    """The spots and all their neighbours."""
    return frozenset((x + dx, y + dy) for x, y in spots for dx in (-1, 0, 1) for dy in (-1, 0, 1))
