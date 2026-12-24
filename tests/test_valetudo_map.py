import json
import zlib

import pytest

from ikvot import valetudo_map
from ikvot.valetudo_map import Classifier, Kind, MapError, Segment, inflate, parse
from tests.maps import VARIANTS, deflate, make_map, path


def kinds(*pushes: tuple[int, dict], cleaning: bool = True) -> list[str]:
    classifier = Classifier()

    return [classifier.classify(parse(raw), now=at, cleaning=cleaning) for at, raw in pushes]


def with_robot_at(raw: dict, point: list[int]) -> dict:
    for entity in raw["entities"]:
        if entity["type"] == "robot_position":
            entity["points"] = point

    return raw


@pytest.mark.parametrize("variant", VARIANTS)
def test_every_variant_inflates_to_the_json_it_was_made_from(variant):
    assert inflate(deflate(make_map(variant))) == make_map(variant)


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (b"", "cut short"),
        (b"living room", "not zlib data"),
        (deflate(make_map())[:-20], "cut short"),
        (zlib.compress(b"living room"), "not JSON"),
        (zlib.compress(b"\xff\xfe\xfd"), "not JSON"),
        (zlib.compress(b"[" * 1_000_000), "not JSON"),
        (zlib.compress(b"[1]"), "not a JSON object"),
    ],
)
def test_a_broken_payload_is_refused_without_quoting_it(payload, reason):
    with pytest.raises(MapError) as caught:
        inflate(payload)

    assert str(caught.value) == reason


def test_a_payload_that_inflates_past_the_cap_is_refused(monkeypatch):
    raw = json.dumps({"a": "b"}).encode()
    monkeypatch.setattr(valetudo_map, "MAX_JSON_BYTES", len(raw))
    assert inflate(zlib.compress(raw)) == {"a": "b"}

    monkeypatch.setattr(valetudo_map, "MAX_JSON_BYTES", len(raw) - 1)
    with pytest.raises(MapError, match="larger than"):
        inflate(zlib.compress(raw))


def test_a_cleaning_map_gives_the_rooms_the_robot_and_the_path():
    raw = make_map("cleaning", seed=3, upto=40)
    raw["layers"][-1]["metaData"]["active"] = True

    parsed = parse(raw)

    assert parsed.segments == (
        Segment("7", "Kitchen", False),
        Segment("9", "Living room", False),
        Segment("10", "Bedroom", False),
        Segment("12", None, True),
    )
    points = tuple(path(3)[:80])
    assert (parsed.paths, parsed.robot, parsed.origin) == ((points,), points[-2:], (2000, 2000))
    assert parsed.vendor_map_id == raw["metaData"]["vendorMapId"]
    assert not parsed.placeholder


def test_a_docked_map_has_no_path():
    assert parse(make_map("docked")).paths == ()


def test_separate_path_lines_stay_separate_and_a_predicted_path_is_left_out():
    raw = make_map("docked")
    raw["entities"] += [
        {"type": "path", "points": [1, 2, 3, 4]},
        {"type": "predicted_path", "points": [5, 6]},
        {"type": "path", "points": [7, 8]},
    ]

    assert parse(raw).paths == ((1, 2, 3, 4), (7, 8))


def test_a_map_without_a_robot_or_a_vendor_map_id_is_read():
    raw = make_map("docked")
    raw["entities"] = []
    del raw["metaData"]["vendorMapId"]

    parsed = parse(raw)

    assert (parsed.robot, parsed.vendor_map_id) == (None, None)


@pytest.mark.parametrize("missing", ["metaData", "layers", "entities", "size"])
def test_a_map_without_a_required_part_is_refused(missing):
    raw = make_map()
    del raw[missing]

    with pytest.raises(MapError, match="not in Valetudo's map format"):
        parse(raw)


@pytest.mark.parametrize("points", [[], [1], [1, 2, 3], [1.5, 2], [True, 2], ["1", "2"], [2**63, 1], None, 7])
@pytest.mark.parametrize("entity_type", ["path", "robot_position"])
def test_points_that_are_not_pairs_of_whole_numbers_are_refused(entity_type, points):
    raw = make_map("docked")
    raw["entities"] = [{"type": entity_type, "points": points}]

    with pytest.raises(MapError, match="not in Valetudo's map format"):
        parse(raw)


def test_the_repr_leaves_out_where_the_robot_was():
    parsed = parse(make_map("cleaning", upto=1))

    assert "Kitchen" in repr(parsed)
    assert str(parsed.robot[0]) not in repr(parsed)


@pytest.mark.parametrize(
    ("variant", "kind"),
    [
        ("cleaning", Kind.USABLE),
        ("docked", Kind.USABLE),
        ("remap", Kind.USABLE),
        ("placeholder", Kind.PLACEHOLDER),
        ("lost_without_segments", Kind.LOST),
        ("temporary", Kind.LOST),
    ],
)
def test_a_map_after_a_good_one(variant, kind):
    assert kinds((0, make_map("docked")), (2_000, make_map(variant))) == [Kind.USABLE, kind]


def test_the_first_map_of_a_flat_with_no_rooms_yet_is_usable():
    assert kinds((0, make_map("temporary"))) == [Kind.USABLE]


def test_a_new_map_with_no_rooms_yet_is_usable():
    new = with_robot_at(make_map("lost_without_segments"), [1900, 1900])
    new["metaData"]["vendorMapId"] += 1

    assert kinds((0, make_map("docked")), (2_000, new)) == [Kind.USABLE, Kind.USABLE]


def test_rooms_under_map_id_zero_are_usable():
    good = make_map("cleaning")
    good["metaData"]["vendorMapId"] = 0

    assert kinds((0, good), (2_000, good)) == [Kind.USABLE, Kind.USABLE]


def test_the_map_is_lost_until_its_rooms_are_back():
    good, lost = make_map("cleaning"), with_robot_at(make_map("lost_without_segments"), [1900, 1900])

    assert kinds((0, good), (2_000, lost), (4_000, lost), (6_000, good)) == [
        Kind.USABLE,
        Kind.LOST,
        Kind.LOST,
        Kind.USABLE,
    ]


def test_a_robot_held_at_the_origin_for_15_seconds_is_lost():
    held = make_map("lost_at_origin")

    assert kinds((1_000, held), (15_999, held), (16_000, held), (18_000, held)) == [
        Kind.USABLE,
        Kind.USABLE,
        Kind.LOST,
        Kind.LOST,
    ]


def test_a_robot_that_leaves_the_origin_starts_the_15_seconds_again():
    held, good = make_map("lost_at_origin"), make_map("cleaning")

    assert set(kinds((0, held), (10_000, good), (12_000, held), (20_000, held))) == {Kind.USABLE}


def test_a_placeholder_does_not_restart_the_15_seconds():
    held, placeholder = make_map("lost_at_origin"), make_map("placeholder")

    assert kinds((0, held), (8_000, placeholder), (16_000, held)) == [Kind.USABLE, Kind.PLACEHOLDER, Kind.LOST]


def test_a_docked_robot_at_the_origin_is_not_lost():
    held = make_map("lost_at_origin")

    assert kinds((0, held), (60_000, held), cleaning=False) == [Kind.USABLE, Kind.USABLE]


@pytest.mark.parametrize("vendor_map_id", [[1], "1", 1.5, True, 2**63])
def test_a_map_id_that_is_not_a_whole_number_is_refused(vendor_map_id):
    raw = make_map("docked")
    raw["metaData"]["vendorMapId"] = vendor_map_id

    with pytest.raises(MapError):
        parse(raw)


@pytest.mark.parametrize("segment_id", ["", "7'] }}", "a b", "7" * 65])
def test_a_segment_id_with_other_characters_is_refused(segment_id):
    raw = make_map("docked")
    raw["layers"][-1]["metaData"]["segmentId"] = segment_id

    with pytest.raises(MapError):
        parse(raw)


@pytest.mark.parametrize(("name", "stored"), [("Kid \ud83d", "Kid ?"), ("", None), (7, "7"), ("Łazienka", "Łazienka")])
def test_a_room_name_can_always_be_stored(name, stored):
    raw = make_map("docked")
    raw["layers"][-1]["metaData"]["name"] = name

    assert parse(raw).segments[-1].name == stored
