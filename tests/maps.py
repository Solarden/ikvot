"""Synthetic Valetudo maps of a made-up flat, in the JSON format of `GET /api/v2/robot/state/map`.

A real map is someone's floor plan, so every map fixture in this repository comes from here.
"""

import json
import math
import random
import uuid
import zlib
from collections import deque
from itertools import pairwise

PIXEL_SIZE = 5  # cm
CELL = 4  # pixels per character of PLAN, so one character is 20 cm
GRID = 800  # pixels per side, a 4000 cm map
OFFSET = (360, 380)  # pixel position of PLAN's top left character
ORIGIN = (2000, 2000)  # cm; the firmware's own origin, where a robot that lost its map is drawn
JITTER = 3  # cm of noise on each path point, well inside a 20 cm cell

# '#' is wall and '.' floor outside every room. An uppercase letter is a room's floor the robot can reach, the same
# letter in lowercase is that room's floor it can't (under the sofa). The '.' floor at the bottom left is a closet
# behind a closed door, so no run reaches it either.
PLAN = """
##########################
#KKKKKKKK#LLLLLLLLLLLLLLL#
#KKKKKKKK#LLLLLLLLLLLLLLL#
#KKKKKKKK#LLLLLLLLLLLLLLL#
#KKKKKKKK#LLLLLLLLLLlllll#
#KKKKKKKK#LLLLLLLLLLlllll#
#KKKKKKKK#LLLLLLLLLLlllll#
#KKKKKKKK#LLLLLLLLLLLLLLL#
####.#####LLLLLLLLLLLLLLL#
#HHHHHHHH.LLLLLLLLLLLLLLL#
#HHHHHHHH#LLLLLLLLLLLLLLL#
#HHHHHHHH#################
#HHHHHHHH#BBBBBBBBBBBBBBB#
#####HHHH#BBBBBBBBBBBBBBB#
#...#HHHH.BBBBBBBBBBBBBBB#
#...#HHHH#BBBBBBBBBBBBBBB#
#...#HHHH#BBBBBBBBBBBBBBB#
##########################
""".split()

# Segment id and name per room, in the order a run cleans them. The ids are strings, and "9" sorts after "10" as text.
# The hallway has no name: Valetudo leaves `name` out for a room nobody named.
ROOMS = {"H": ("12", None), "K": ("7", "Kitchen"), "L": ("9", "Living room"), "B": ("10", "Bedroom")}
CHARGER = (16, 6)  # row and column in PLAN
CHARGER_ANGLE = 270
VIRTUAL_WALL = [2200, 1980, 2200, 2040]  # cm, along the front of the sofa

VARIANTS = ("cleaning", "docked", "placeholder", "lost_without_segments", "lost_at_origin", "temporary", "remap")
_ROBOT_AT_ORIGIN = {"lost_without_segments", "lost_at_origin", "temporary"}
_WITHOUT_SEGMENTS = {"lost_without_segments", "temporary"}

type Cell = tuple[int, int]
type Rect = tuple[int, int, int, int]


def make_map(variant: str = "cleaning", *, seed: int = 0, skip: Rect | None = None, upto: int | None = None) -> dict:
    """One map of the flat.

    - `cleaning`: during or after a run, with the path of `path(seed, skip)`; `upto` keeps its first points only,
      so the maps of one run in pieces each hold a prefix of the next. The robot sits at the path's last point.
    - `docked`: no path entity at all, the robot on the charger.
    - `placeholder`: Valetudo's own map (`defaultMap: true`) from its start until the robot's first upload.
    - `lost_without_segments`: no segment layers, all room floor in `floor`, the robot at ORIGIN.
    - `lost_at_origin`: the segments kept, the robot at ORIGIN.
    - `temporary`: the firmware's temporary map, `vendorMapId` 0, no segments.
    - `remap`: the same rooms under a new `vendorMapId` and new segment ids.

    Both lost forms keep the `vendorMapId` of the good map.
    """
    nonce = str(uuid.UUID(int=random.Random(f"{seed}/{variant}/{upto}").getrandbits(128), version=4))
    if variant == "placeholder":
        return _placeholder(nonce)

    vendor_map_id = random.Random(seed).randrange(10**9, 10**10)
    robot, angle = list(_centre(CHARGER)), CHARGER_ANGLE
    entities = [
        _entity("LineMapEntity", "virtual_wall", VIRTUAL_WALL),
        _entity("PointMapEntity", "charger_location", list(_centre(CHARGER)), angle=CHARGER_ANGLE),
    ]
    if variant == "cleaning":
        points = path(seed, skip)[: None if upto is None else 2 * upto]
        entities.append(_entity("PathMapEntity", "path", points))
        robot, angle = points[-2:], _heading(points, angle)
    elif variant in _ROBOT_AT_ORIGIN:
        robot, angle = list(ORIGIN), 0
    elif variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}")

    if variant == "remap":
        vendor_map_id += 1
    if variant == "temporary":
        vendor_map_id = 0
    entities.append(_entity("PointMapEntity", "robot_position", robot, angle=angle))
    layers = _layers(segments=variant not in _WITHOUT_SEGMENTS, id_shift=10 if variant == "remap" else 0)

    return _map(GRID * PIXEL_SIZE, layers, entities, nonce, vendorMapId=vendor_map_id)


def path(seed: int = 0, skip: Rect | None = None) -> list[int]:
    """A whole run as a flat `[x0, y0, x1, y1, ...]` in cm, one point per 20 cm.

    The robot leaves the charger, cleans each room in boustrophedon lanes and drives back. `skip` is a rectangle
    `(x0, y0, x1, y1)` in cm, end exclusive: the cells whose centre lies in it are neither cleaned nor crossed.
    """
    reachable = {
        (row, col)
        for row, line in enumerate(PLAN)
        for col, char in enumerate(line)
        if (char in ROOMS or char == ".") and not _inside(_centre((row, col)), skip)
    }
    stops = [CHARGER]
    for room in ROOMS:
        rows = sorted({row for row, col in reachable if PLAN[row][col] == room})
        for lane, row in enumerate(rows):
            cols = sorted(col for r, col in reachable if r == row and PLAN[r][col] == room)
            stops += [(row, col) for col in (reversed(cols) if lane % 2 else cols)]

    stops.append(CHARGER)
    cells = [CHARGER]
    for start, end in pairwise(stops):
        cells += _route(start, end, reachable)[1:]

    rng = random.Random(seed)

    return [value + rng.randint(-JITTER, JITTER) for cell in cells for value in _centre(cell)]


def deflate(valetudo_map: dict) -> bytes:
    """The payload of Valetudo's `MapData/map-data` MQTT topic: the same JSON, zlib-deflated."""
    return zlib.compress(json.dumps(valetudo_map, separators=(",", ":")).encode())


def _route(start: Cell, end: Cell, reachable: set[Cell]) -> list[Cell]:
    came_from: dict[Cell, Cell | None] = {start: None}
    queue = deque([start])
    while queue:
        cell = queue.popleft()
        if cell == end:
            break

        row, col = cell
        for step in ((row - 1, col), (row + 1, col), (row, col - 1), (row, col + 1)):
            if step in reachable and step not in came_from:
                came_from[step] = cell
                queue.append(step)
    else:
        raise ValueError(f"no way from {start} to {end}: the skipped strip cuts the flat in two")

    route = [end]
    while route[-1] != start:
        route.append(came_from[route[-1]])

    return route[::-1]


def _layers(*, segments: bool, id_shift: int) -> list[dict]:
    def cells(chars: str) -> list[Cell]:
        return [(row, col) for row, line in enumerate(PLAN) for col, char in enumerate(line) if char in chars]

    rooms = "".join(ROOMS) + "".join(ROOMS).lower()
    layers = [_layer("floor", cells("." if segments else "." + rooms)), _layer("wall", cells("#"))]
    if segments:
        for room, (segment_id, name) in sorted(ROOMS.items(), key=lambda item: int(item[1][0])):
            meta = {"segmentId": str(int(segment_id) + id_shift)} | ({"name": name} if name else {})
            layers.append(_layer("segment", cells(room + room.lower()), **meta, active=False))

    return layers


def _layer(layer_type: str, cells: list[Cell], **meta) -> dict:
    pixels = [
        (OFFSET[0] + col * CELL + dx, OFFSET[1] + row * CELL + dy)
        for row, col in cells
        for dx in range(CELL)
        for dy in range(CELL)
    ]

    return _pixel_layer(layer_type, pixels, **meta)


def _pixel_layer(layer_type: str, pixels: list[Cell], **meta) -> dict:
    pixels = sorted(pixels, key=lambda pixel: (pixel[1], pixel[0]))
    runs: list[list[int]] = []
    for x, y in pixels:
        if runs and runs[-1][1] == y and runs[-1][0] + runs[-1][2] == x:
            runs[-1][2] += 1
        else:
            runs.append([x, y, 1])

    def axis(values: list[int]) -> dict:
        low, high = min(values), max(values)
        mid, avg = _js_round((low + high) / 2), _js_round(sum(values) / len(values))

        return {"min": low, "max": high, "mid": mid, "avg": avg}

    return {
        "__class": "MapLayer",
        "metaData": meta | {"area": len(pixels) * PIXEL_SIZE**2},
        "type": layer_type,
        "pixels": [],
        "dimensions": {
            "x": axis([x for x, _ in pixels]),
            "y": axis([y for _, y in pixels]),
            "pixelCount": len(pixels),
        },
        "compressedPixels": [value for run in runs for value in run],
    }


def _placeholder(nonce: str) -> dict:
    # Valetudo draws its placeholder on a 5120 cm grid around (2560, 2560): a floor, a robot, a charger and a path.
    floor = [(x, y) for y in range(484, 520) for x in range(500, 600)]
    wall = [(x, y) for y in range(483, 521) for x in range(499, 601) if not (484 <= y < 520 and 500 <= x < 600)]
    points = [value for i in range(11) for value in (2560 + 40 * i, 2560 - 120 * (i % 2))]
    entities = [
        _entity("PointMapEntity", "charger_location", [2560, 2560]),
        _entity("PointMapEntity", "robot_position", points[-2:], angle=90),
        _entity("PathMapEntity", "path", points),
    ]
    layers = [_pixel_layer("floor", floor), _pixel_layer("wall", wall)]

    return _map(5120, layers, entities, nonce, defaultMap=True)


def _map(size: int, layers: list[dict], entities: list[dict], nonce: str, **meta) -> dict:
    return {
        "__class": "ValetudoMap",
        "metaData": meta
        | {"version": 2, "nonce": nonce, "totalLayerArea": sum(layer["metaData"]["area"] for layer in layers)},
        "size": {"x": size, "y": size},
        "pixelSize": PIXEL_SIZE,
        "layers": layers,
        "entities": entities,
    }


def _entity(entity_class: str, entity_type: str, points: list[int], **meta) -> dict:
    return {"__class": entity_class, "metaData": meta, "points": list(points), "type": entity_type}


def _centre(cell: Cell) -> tuple[int, int]:
    row, col = cell
    half = CELL * PIXEL_SIZE // 2

    return (OFFSET[0] + col * CELL) * PIXEL_SIZE + half, (OFFSET[1] + row * CELL) * PIXEL_SIZE + half


def _inside(point: tuple[int, int], rect: Rect | None) -> bool:
    return rect is not None and rect[0] <= point[0] < rect[2] and rect[1] <= point[1] < rect[3]


def _heading(points: list[int], default: int) -> int:
    if len(points) < 4 or points[-4:-2] == points[-2:]:
        return default

    return round(math.degrees(math.atan2(points[-1] - points[-3], points[-2] - points[-4]))) % 360


def _js_round(value: float) -> int:
    # Valetudo computes `mid` and `avg` with JavaScript's Math.round, which rounds .5 up, not to even.
    return math.floor(value + 0.5)
