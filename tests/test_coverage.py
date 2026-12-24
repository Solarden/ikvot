import copy

import pytest

from ikvot.coverage import RoomRun, RoomSpots, areas, cover, missed, often_missed, reachable, same_floor
from tests.maps import make_map, path

WIDTH = 20  # The lanes of tests/maps.py are 20 cm apart.
# Two lanes of the living room, without the cells at their start. In cm: x0, y0, x1, y1.
STRIP = (2060, 1940, 2300, 1980)
SOFA = (2200, 1980, 2300, 2040)
ALL_ROOMS = ["7", "9", "10", "12"]


def spots_in(x0: int, y0: int, x1: int, y1: int) -> set[tuple[int, int]]:
    return {(x, y) for x in range(x0 // 10, x1 // 10) for y in range(y0 // 10, y1 // 10)}


def living_room(number: int, points: list[int], raw: dict | None = None) -> RoomRun:
    raw = raw or make_map("docked")
    (room,) = cover(raw, [points], WIDTH, ["9"])

    return RoomRun(number, number, raw["metaData"]["vendorMapId"], room)


def shifted(points: list[int], dx: int, dy: int) -> list[int]:
    return [value + (dy if i % 2 else dx) for i, value in enumerate(points)]


def test_a_whole_run_reaches_every_spot_but_the_ones_under_the_sofa():
    # Wide enough for the corners of the lanes, which the noise on the path moves by up to 3 cm.
    rooms = cover(make_map("docked"), [path()], 25, None)

    assert {room.segment_id: room.name for room in rooms} == {
        "7": "Kitchen",
        "9": "Living room",
        "10": "Bedroom",
        "12": None,
    }
    sofa = spots_in(*SOFA)
    for room in rooms:
        assert room.floor - room.reached <= sofa

    # 15 x 10 cells of 20 cm.
    assert len(next(room for room in rooms if room.segment_id == "9").floor) == 15 * 10 * 4


def test_a_run_that_skips_a_strip_misses_exactly_that_strip():
    whole, skipping = living_room(1, path()), living_room(2, path(1, skip=STRIP))
    known = reachable([whole, skipping])

    assert missed(whole, known) == set()
    assert missed(skipping, known) == spots_in(*STRIP)
    covered_cm2, missed_cm2 = areas(skipping, known)
    assert missed_cm2 == (2300 - 2060) * (1980 - 1940)
    assert covered_cm2 + missed_cm2 == areas(whole, known)[0]


def test_floor_no_run_reaches_is_neither_covered_nor_missed():
    runs = [living_room(number, path(number)) for number in range(5)]
    under_the_sofa = spots_in(2230, 2000, 2300, 2020)

    assert under_the_sofa <= runs[0].spots.missed
    assert not under_the_sofa & reachable(runs)
    assert often_missed(runs) == {}
    assert areas(runs[0], reachable(runs)) == (100 * len(reachable(runs)), 0)


@pytest.mark.parametrize("dx", [-5, 0, 5])
@pytest.mark.parametrize("dy", [-5, 0, 5])
def test_a_shift_of_one_pixel_paints_nothing(dx, dy):
    runs = [living_room(number, shifted(path(), dx * (number % 2), dy * (number % 2))) for number in range(6)]

    assert often_missed(runs) == {}
    assert all(missed(run, reachable(runs)) == set() for run in runs)


def test_a_spot_is_shaded_from_its_second_miss_on():
    whole, skipping = living_room(1, path()), living_room(2, path(skip=STRIP))

    assert often_missed([whole, skipping]) == {}
    assert often_missed([whole, skipping, skipping]) == dict.fromkeys(spots_in(*STRIP), 2)


def test_a_room_on_the_way_to_another_was_not_cleaned():
    # From the charger in the hallway up to the kitchen door and back.
    way = [1930, 2230, 1870, 2100, 1870, 1990]

    assert cover(make_map("docked"), [way], WIDTH, None) == []


def test_the_rooms_asked_for_are_the_ones_cleaned():
    rooms = cover(make_map("docked"), [path()], WIDTH, ["10", "99"])
    barely = cover(make_map("docked"), [[2100, 2100]], WIDTH, ["10"])

    assert [room.segment_id for room in rooms] == ["10"]
    assert [room.segment_id for room in barely] == ["10"]


def test_two_strands_are_not_joined_by_a_line():
    joined = cover(make_map("docked"), [[2010, 1950, 2290, 1950]], WIDTH, ["9"])
    apart = cover(make_map("docked"), [[2010, 1950], [2290, 1950]], WIDTH, ["9"])

    middle = spots_in(2100, 1940, 2200, 1960)
    assert middle <= joined[0].reached
    assert not middle & (apart[0].reached | apart[0].near)
    assert spots_in(2000, 1940, 2020, 1960) <= apart[0].reached


def test_a_spot_is_near_up_to_one_pixels_diagonal_beyond_half_the_width():
    # The centres of the spots right of x = 2100 lie 5, 15, 25 ... cm from a path along that line.
    (room,) = cover(make_map("docked"), [[2100, 1930, 2100, 2110]], 16, ["9"])

    row = {x: (x, 200) for x in (210, 211, 212)}
    assert row[210] in room.reached
    assert row[211] in room.near
    assert row[212] in room.missed


def test_a_spot_on_a_border_belongs_to_the_room_with_most_of_its_pixels():
    def segment(segment_id: str, *runs: int) -> dict:
        return {"type": "segment", "metaData": {"segmentId": segment_id}, "compressedPixels": list(runs)}

    raw = {
        "pixelSize": 5,
        "layers": [
            # Spot (0, 0) holds three pixels of "a" and one of "b"; (1, 0) two of each; (2, 0) one of "a".
            segment("a", 0, 0, 2, 0, 1, 1, 2, 0, 2, 4, 0, 1),
            segment("b", 1, 1, 1, 2, 1, 2),
        ],
    }

    rooms = {room.segment_id: room.floor for room in cover(raw, [], WIDTH, ["a", "b"])}

    assert rooms == {"a": {(0, 0)}, "b": {(1, 0)}}


def test_points_far_outside_the_map_are_survived():
    (room,) = cover(make_map("docked"), [[-(10**9), 1950, 10**9, 1950]], WIDTH, ["9"])

    assert spots_in(2000, 1940, 2300, 1960) <= room.reached


def test_a_map_without_rooms_has_no_coverage():
    assert cover(make_map("temporary"), [path()], WIDTH, None) == []


def test_a_room_without_floor_has_no_coverage():
    raw = make_map("docked")
    raw["layers"][-1]["compressedPixels"] = []
    empty = str(raw["layers"][-1]["metaData"]["segmentId"])

    assert empty not in [room.segment_id for room in cover(raw, [path()], WIDTH, None)]


def test_pixel_runs_cut_short_are_refused():
    raw = copy.deepcopy(make_map("docked"))
    raw["layers"][-1]["compressedPixels"].pop()

    with pytest.raises(ValueError):
        cover(raw, [path()], WIDTH, None)


def test_a_room_of_impossible_size_is_refused_before_it_is_unpacked():
    raw = make_map("docked")
    raw["layers"][-1]["compressedPixels"] = [0, 0, 10**15, 0, 1, -(10**15)]

    with pytest.raises(ValueError, match="larger than any map"):
        cover(raw, [path()], WIDTH, None)


def room_run(number: int, floor: set, vendor_map_id: int = 1) -> RoomRun:
    return RoomRun(number, number, vendor_map_id, RoomSpots("9", None, frozenset(floor), frozenset(), frozenset()))


HALLWAY = spots_in(0, 0, 100, 400)


@pytest.mark.parametrize(
    ("older", "kept"),
    [
        (room_run(1, HALLWAY), True),
        # One spot narrower on each long side: a fifth of the floor, all of it at the edge.
        (room_run(1, spots_in(10, 0, 90, 400)), True),
        (room_run(1, spots_in(0, 0, 100, 340)), False),
        (room_run(1, spots_in(0, 0, 100, 480)), False),
        (room_run(1, spots_in(300, 0, 400, 400)), False),
        (room_run(1, HALLWAY, vendor_map_id=2), False),
    ],
)
def test_a_history_goes_back_to_the_last_time_the_room_was_mapped(older, kept):
    newest, oldest = room_run(3, HALLWAY), room_run(0, HALLWAY)

    assert same_floor([newest, older, oldest]) == ([newest, older, oldest] if kept else [newest])


def test_an_empty_history_stays_empty():
    assert same_floor([]) == []
    assert often_missed([]) == {}


def test_one_stray_pixel_far_away_does_not_take_forever():
    raw = make_map("docked")
    raw["layers"][-1]["compressedPixels"] += [10**7, 10**7, 2]

    rooms = cover(raw, [[*path(), 5 * 10**7, 5 * 10**7]], 25, None)

    assert len(rooms) == 4


def test_a_room_name_can_always_be_stored():
    raw = make_map("docked")
    raw["layers"][-1]["metaData"]["name"] = "Kid \ud83d"

    assert "Kid ?" in [room.name for room in cover(raw, [path()], 25, None)]
