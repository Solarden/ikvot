import json
import math
import zlib
from itertools import pairwise

import pytest

from tests.maps import PLAN, VARIANTS, deflate, make_map, path

# Lanes 2 and 3 of the living room without their first three cells, which keep the top lane connected.
STRIP = (2060, 1940, 2300, 1980)
SOFA = (2200, 1980, 2300, 2040)
CLOSET = (1820, 2180, 1880, 2240)


def decode(compressed: list[int]) -> list[tuple[int, int]]:
    runs = [compressed[i : i + 3] for i in range(0, len(compressed), 3)]

    return [(x + i, y) for x, y, count in runs for i in range(count)]


def layer(valetudo_map: dict, layer_type: str, segment_id: str | None = None) -> dict:
    (found,) = (
        item
        for item in valetudo_map["layers"]
        if item["type"] == layer_type and item["metaData"].get("segmentId") == segment_id
    )

    return found


def entity(valetudo_map: dict, entity_type: str) -> dict | None:
    found = [item for item in valetudo_map["entities"] if item["type"] == entity_type]
    assert len(found) <= 1

    return found[0] if found else None


def traced(points: list[int]) -> set[tuple[int, int]]:
    """Every whole cm on the straight lines between the path's points."""
    corners = list(zip(points[::2], points[1::2], strict=True))
    seen = set(corners)
    for (x0, y0), (x1, y1) in pairwise(corners):
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        seen |= {(round(x0 + (x1 - x0) * i / steps), round(y0 + (y1 - y0) * i / steps)) for i in range(steps)}

    return seen


def inside(point: tuple[int, int], rect: tuple[int, int, int, int]) -> bool:
    return rect[0] <= point[0] < rect[2] and rect[1] <= point[1] < rect[3]


def cells_20cm(points: list[int]) -> set[tuple[int, int]]:
    return {(x // 20, y // 20) for x, y in zip(points[::2], points[1::2], strict=True)}


@pytest.mark.parametrize("variant", VARIANTS)
def test_every_variant_round_trips_through_json_and_mqtt_deflate(variant):
    valetudo_map = make_map(variant, seed=7)

    assert json.loads(json.dumps(valetudo_map)) == valetudo_map
    assert json.loads(zlib.decompress(deflate(valetudo_map))) == valetudo_map


@pytest.mark.parametrize("variant", VARIANTS)
def test_layers_hold_sorted_maximal_runs_and_matching_dimensions(variant):
    valetudo_map = make_map(variant, seed=7)

    for item in valetudo_map["layers"]:
        runs = [item["compressedPixels"][i : i + 3] for i in range(0, len(item["compressedPixels"]), 3)]
        pixels = decode(item["compressedPixels"])
        xs, ys = [x for x, _ in pixels], [y for _, y in pixels]
        assert (item["__class"], item["pixels"]) == ("MapLayer", [])
        assert [(y, x) for x, y, _ in runs] == sorted((y, x) for x, y, _ in runs)
        assert all(a[1] != b[1] or a[0] + a[2] < b[0] for a, b in pairwise(runs))
        assert sum(count for _, _, count in runs) == item["dimensions"]["pixelCount"] == len(set(pixels))
        assert item["metaData"]["area"] == len(pixels) * 25
        for axis, values in (("x", xs), ("y", ys)):
            assert item["dimensions"][axis]["min"] == min(values)
            assert item["dimensions"][axis]["max"] == max(values)
            assert item["dimensions"][axis]["mid"] == math.floor((min(values) + max(values)) / 2 + 0.5)
            assert item["dimensions"][axis]["avg"] == math.floor(sum(values) / len(values) + 0.5)

    areas = [item["metaData"]["area"] for item in valetudo_map["layers"]]
    assert valetudo_map["metaData"]["totalLayerArea"] == sum(areas)


@pytest.mark.parametrize("variant", VARIANTS)
def test_entities_have_integer_cm_points_inside_the_map(variant):
    valetudo_map = make_map(variant, seed=7)

    for item in valetudo_map["entities"]:
        points = item["points"]
        assert {"__class", "metaData", "points", "type"} <= item.keys()
        assert points and len(points) % 2 == 0
        assert all(type(value) is int and 0 <= value < valetudo_map["size"]["x"] for value in points)
        assert {"PointMapEntity": 2, "LineMapEntity": 4}.get(item["__class"], len(points)) == len(points)


def test_the_flat_has_four_rooms_and_layers_that_tile_the_plan_without_overlap():
    valetudo_map = make_map("docked")

    segments = [layer for layer in valetudo_map["layers"] if layer["type"] == "segment"]
    assert [(s["metaData"]["segmentId"], s["metaData"].get("name"), s["metaData"]["active"]) for s in segments] == [
        ("7", "Kitchen", False),
        ("9", "Living room", False),
        ("10", "Bedroom", False),
        ("12", None, False),
    ]
    pixels = [pixel for item in valetudo_map["layers"] for pixel in decode(item["compressedPixels"])]
    assert len(pixels) == len(set(pixels)) == 26 * 18 * 16
    assert len(decode(layer(valetudo_map, "wall")["compressedPixels"])) == "".join(PLAN).count("#") * 16
    # A pixel under the sofa belongs to the living room, one in the closet to the floor outside every room.
    assert (450, 400) in decode(layer(valetudo_map, "segment", "9")["compressedPixels"])
    assert (370, 440) in decode(layer(valetudo_map, "floor")["compressedPixels"])


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_no_run_reaches_the_floor_under_the_sofa_or_in_the_closet(seed):
    seen = traced(path(seed))

    assert not [point for point in seen if inside(point, SOFA) or inside(point, CLOSET)]


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_a_skipped_strip_is_absent_from_the_path_and_nothing_else_is(seed):
    full, skipping = path(seed), path(seed, skip=STRIP)

    assert not [point for point in traced(skipping) if inside(point, STRIP)]
    strip_cells = {(x // 20, y // 20) for x in range(2070, 2300, 20) for y in (1950, 1970)}
    assert cells_20cm(full) - cells_20cm(skipping) == strip_cells
    assert cells_20cm(skipping) <= cells_20cm(full)


def test_a_strip_that_cuts_the_flat_in_two_is_refused():
    with pytest.raises(ValueError, match="cuts the flat in two"):
        path(skip=(0, 1940, 4000, 1980))


def test_the_maps_of_one_run_in_pieces_each_hold_a_prefix_of_the_next():
    full = path(3)

    pieces = [make_map("cleaning", seed=3, upto=n) for n in (1, 40, 200)] + [make_map("cleaning", seed=3)]
    paths = [entity(piece, "path")["points"] for piece in pieces]
    assert [len(points) for points in paths] == [2, 80, 400, len(full)]
    assert all(paths[-1][: len(points)] == points for points in paths)
    assert [entity(piece, "robot_position")["points"] for piece in pieces] == [points[-2:] for points in paths]


def test_a_finished_run_starts_and_ends_on_the_charger():
    valetudo_map = make_map("cleaning")

    points = entity(valetudo_map, "path")["points"]
    charger = entity(valetudo_map, "charger_location")["points"]
    assert all(abs(a - b) <= 3 for a, b in zip(points[:2] + points[-2:], charger * 2, strict=True))


def test_the_same_seed_gives_the_same_map_and_every_map_a_fresh_nonce():
    assert make_map(seed=5) == make_map(seed=5)
    assert path(5) != path(6)
    assert len({make_map(variant, seed=5)["metaData"]["nonce"] for variant in VARIANTS}) == len(VARIANTS)


def test_docked_and_lost_maps_have_no_path_entity():
    for variant in ("docked", "lost_without_segments", "lost_at_origin", "temporary", "remap"):
        assert entity(make_map(variant), "path") is None, variant


def test_both_lost_forms_keep_the_vendor_map_id_and_hold_the_robot_at_the_origin():
    good, without_segments, at_origin = (make_map(v) for v in ("docked", "lost_without_segments", "lost_at_origin"))

    for lost in (without_segments, at_origin):
        assert lost["metaData"]["vendorMapId"] == good["metaData"]["vendorMapId"]
        assert entity(lost, "robot_position")["points"] == [2000, 2000]

    assert [item["type"] for item in without_segments["layers"]] == ["floor", "wall"]
    good_floor = sum(item["dimensions"]["pixelCount"] for item in good["layers"] if item["type"] != "wall")
    assert layer(without_segments, "floor")["dimensions"]["pixelCount"] == good_floor
    assert at_origin["layers"] == good["layers"]


def test_valetudos_placeholder_is_marked_and_carries_a_path():
    placeholder = make_map("placeholder")

    assert placeholder["metaData"]["defaultMap"] is True
    assert "vendorMapId" not in placeholder["metaData"]
    assert placeholder["size"] == {"x": 5120, "y": 5120}
    assert len(entity(placeholder, "path")["points"]) > 2


def test_a_temporary_map_has_vendor_map_id_zero_and_no_segments():
    temporary = make_map("temporary")

    assert temporary["metaData"]["vendorMapId"] == 0
    assert [item["type"] for item in temporary["layers"]] == ["floor", "wall"]


def test_a_remap_brings_a_new_vendor_map_id_and_new_segment_ids():
    good, remap = make_map("docked"), make_map("remap")

    assert remap["metaData"]["vendorMapId"] != good["metaData"]["vendorMapId"]
    segment_ids = [{item["metaData"].get("segmentId") for item in m["layers"]} - {None} for m in (good, remap)]
    assert segment_ids == [{"7", "9", "10", "12"}, {"17", "19", "20", "22"}]


def test_an_unknown_variant_is_refused():
    with pytest.raises(ValueError, match="unknown variant"):
        make_map("cleaned")
