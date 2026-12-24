import json
import sqlite3
import stat
import zlib

import pytest

from ikvot import store as store_module
from ikvot.coverage import RoomRun, RoomSpots
from ikvot.path import Piece
from ikvot.runs import Ended, Result, Started
from ikvot.store import OpenRun, Store, StoreError
from tests.maps import make_map


@pytest.fixture
def file(tmp_path):
    return tmp_path / "ikvot.sqlite"


@pytest.fixture
def store(file):
    store = Store(file)
    yield store
    store.close()


def rows(file, sql: str) -> list[tuple]:
    """Read through a second connection, which sees committed data only."""
    db = sqlite3.connect(file)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def test_a_new_file_gets_the_schema_and_is_readable_by_its_owner_only(store, file):
    assert rows(file, "PRAGMA user_version") == [(3,)]
    assert rows(file, "PRAGMA journal_mode") == [("wal",)]
    assert {stat.S_IMODE(path.stat().st_mode) for path in file.parent.iterdir()} == {0o600}


def test_a_file_from_a_newer_ikvot_is_refused_and_left_alone(file):
    db = sqlite3.connect(file)
    db.execute("PRAGMA user_version = 4")
    db.close()
    before = file.read_bytes()

    with pytest.raises(StoreError, match="written by a newer Ikvot"):
        Store(file)

    assert file.read_bytes() == before


def test_a_later_schema_is_applied_once_to_a_file_that_keeps_its_runs(file, monkeypatch):
    first = Store(file)
    first.start_run(Started(1_000, None))
    first.close()
    monkeypatch.setattr(store_module, "MIGRATIONS", [*store_module.MIGRATIONS, "CREATE TABLE extra (id INTEGER);"])

    for _ in range(2):
        Store(file).close()

    assert rows(file, "PRAGMA user_version") == [(4,)]
    assert rows(file, "SELECT started_at FROM runs") == [(1_000,)]
    assert rows(file, "SELECT * FROM extra") == []


def test_a_schema_that_fails_halfway_leaves_the_file_as_it_was(file, monkeypatch):
    Store(file).close()
    broken = "CREATE TABLE extra (id INTEGER); CREATE TABLE runs (id INTEGER);"
    monkeypatch.setattr(store_module, "MIGRATIONS", [*store_module.MIGRATIONS, broken])

    with pytest.raises(sqlite3.OperationalError, match="runs already exists"):
        Store(file)

    assert rows(file, "PRAGMA user_version") == [(3,)]
    assert rows(file, "SELECT name FROM sqlite_master WHERE name = 'extra'") == []


def test_a_run_is_open_until_it_ends(store, file):
    assert store.open_run() is None

    run = store.start_run(Started(1_000, 90))
    assert store.open_run() == OpenRun(run, 1_000, 0, (), None)

    store.end_run(run, Ended(9_000, Result.ERROR, "stuck", 40), 125_000)
    assert store.open_run() is None
    assert rows(
        file, "SELECT started_at, battery_start, ended_at, result, message, battery_end, area_cm2 FROM runs"
    ) == [(1_000, 90, 9_000, "error", "stuck", 40, 125_000)]


def test_a_second_open_run_is_refused(store, file):
    store.end_run(store.start_run(Started(1_000, 90)), Ended(2_000, "finished", None, None))
    store.start_run(Started(3_000, 90))

    with pytest.raises(sqlite3.IntegrityError):
        store.start_run(Started(4_000, 90))

    assert rows(file, "SELECT started_at FROM runs") == [(1_000,), (3_000,)]


def test_a_run_that_ended_keeps_its_result(store, file):
    run = store.start_run(Started(1_000, 90))
    store.end_run(run, Ended(2_000, "finished", None, None))

    with pytest.raises(StoreError, match="not open"):
        store.end_run(run, Ended(3_000, "stopped", None, None))

    assert rows(file, "SELECT ended_at, result FROM runs") == [(2_000, "finished")]


def test_an_unknown_result_is_refused_and_the_run_stays_open(store):
    run = store.start_run(Started(1_000, 90))

    with pytest.raises(sqlite3.IntegrityError):
        store.end_run(run, Ended(2_000, "failed", None, None))

    assert store.open_run().id == run


def test_pieces_are_committed_in_their_order_of_arrival(store, file):
    first = store.start_run(Started(1_000, 90))
    store.add_piece(first, Piece(0, (1, 2)), 1_100)
    store.add_piece(first, Piece(0, (3, 4, 5, 6)), 1_200)
    store.end_run(first, Ended(2_000, "finished", None, None))
    second = store.start_run(Started(3_000, 90))
    store.add_piece(second, Piece(0, (7, 8)), 3_100)

    assert rows(file, "SELECT run_id, seq, strand, arrived_at, points FROM path_pieces ORDER BY run_id, seq") == [
        (first, 0, 0, 1_100, "[1, 2]"),
        (first, 1, 0, 1_200, "[3, 4, 5, 6]"),
        (second, 0, 0, 3_100, "[7, 8]"),
    ]


def test_a_piece_or_a_map_of_no_run_is_refused(store, file):
    with pytest.raises(sqlite3.IntegrityError):
        store.add_piece(5, Piece(0, (1, 2)), 1_000)

    assert rows(file, "SELECT * FROM path_pieces") == []


def test_a_restart_finds_the_open_run_with_its_last_strand(store, file):
    ended = store.start_run(Started(1_000, 90))
    store.add_piece(ended, Piece(5, (0, 0)), 1_100)
    store.end_run(ended, Ended(2_000, "finished", None, None))
    run = store.start_run(Started(3_000, 90))
    for at, piece in enumerate([Piece(0, (1, 2)), Piece(1, (3, 4)), Piece(1, (5, 6, 7, 8))]):
        store.add_piece(run, piece, 3_100 + at)

    # The first store is still open, as after a crash that closed nothing.
    again = Store(file)

    assert again.open_run() == OpenRun(run, 3_102, 1, (3, 4, 5, 6, 7, 8), None)
    again.close()


def test_an_open_run_without_pieces_was_last_seen_at_its_start(store):
    ended = store.start_run(Started(1_000, None))
    store.add_piece(ended, Piece(0, (1, 2)), 1_100)
    store.end_run(ended, Ended(2_000, "finished", None, None))

    run = store.start_run(Started(3_000, None))

    assert store.open_run() == OpenRun(run, 3_000, 0, (), None)


def test_maps_that_differ_in_nonce_and_path_are_stored_once(store, file):
    for number, upto in enumerate((40, 200)):
        run = store.start_run(Started(number * 1_000, 90))
        raw = make_map("cleaning", upto=upto)
        for entity in raw["entities"]:
            if entity["type"] == "robot_position":
                entity.update(points=[1900, 1900], metaData={"angle": 0})

        store.set_map(run, raw)
        store.end_run(run, Ended(number * 1_000 + 500, "finished", None, None))

    ((vendor_map_id, data),) = rows(file, "SELECT vendor_map_id, data FROM maps")
    assert rows(file, "SELECT count(DISTINCT map_id), count(map_id) FROM runs") == [(1, 2)]
    assert vendor_map_id == raw["metaData"]["vendorMapId"]

    del raw["metaData"]["nonce"]
    raw["entities"] = [entity for entity in raw["entities"] if entity["type"] != "path"]
    assert json.loads(zlib.decompress(data)) == raw


def test_a_different_map_replaces_the_runs_map(store, file):
    run = store.start_run(Started(1_000, 90))
    good, remap = make_map("docked"), make_map("remap")

    store.set_map(run, good)
    store.set_map(run, remap)

    assert rows(file, "SELECT vendor_map_id FROM runs JOIN maps ON maps.id = map_id") == [
        (remap["metaData"]["vendorMapId"],)
    ]


def test_storing_a_map_leaves_the_callers_map_untouched(store):
    raw = make_map("cleaning")

    store.set_map(store.start_run(Started(1_000, 90)), raw)

    assert raw == make_map("cleaning")


def test_the_rooms_asked_for_are_stored_with_their_source(store, file):
    store.set_rooms(store.start_run(Started(1_000, None)), ["7", "10"], "command")

    assert rows(file, "SELECT rooms_requested, rooms_source FROM runs") == [('["7", "10"]', "command")]


def test_the_last_map_is_the_one_of_the_newest_run_that_has_one(store):
    assert store.last_map() is None

    for number, variant in enumerate(("docked", "remap", None)):
        run = store.start_run(Started(number * 1_000, None))
        if variant:
            store.set_map(run, make_map(variant))

        store.end_run(run, Ended(number * 1_000 + 500, "finished", None, None))

    assert store.last_map()["metaData"]["vendorMapId"] == make_map("remap")["metaData"]["vendorMapId"]


def test_the_state_of_the_detector_lives_as_long_as_the_run_is_open(store, file):
    run = store.start_run(Started(1_000, 90))
    store.save_open_run(run, {"resumable": True}, last_seen=1_500, area_cm2=70_000)
    store.save_open_run(run, {"resumable": False}, last_seen=1_600, area_cm2=None)
    assert store.open_run() == OpenRun(run, 1_600, 0, (), {"resumable": False})

    store.end_run(run, Ended(2_000, "finished", None, None))
    assert rows(file, "SELECT detector, last_seen, area_cm2 FROM runs") == [(None, None, 70_000)]


def test_a_file_of_schema_1_gets_coverage_for_its_old_runs(file, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(store_module, "MIGRATIONS", store_module.MIGRATIONS[:1])
        old = Store(file)
        run = old.start_run(Started(1_000, None))
        old.set_map(run, make_map("docked"))
        old.end_run(run, Ended(2_000, "finished", None, None))
        old.close()

    store = Store(file)

    assert store.runs_without_coverage(25) == [run]
    store.close()


def test_coverage_comes_back_as_it_was_stored_and_replaces_the_one_before(store):
    first = RoomSpots("7", "Kitchen", frozenset({(1, 2), (3, 4)}), frozenset({(5, 6)}), frozenset())
    second = RoomSpots("9", None, frozenset(), frozenset(), frozenset({(7, 8)}))
    runs = []
    for number in range(2):
        runs.append(store.start_run(Started(number * 1_000, None)))
        store.set_map(runs[-1], make_map("docked"))
        store.end_run(runs[-1], Ended(number * 1_000 + 500, "finished", None, None))
        store.set_coverage(runs[-1], 20, [second])
        store.set_coverage(runs[-1], 25, [first, second])

    vendor_map_id = make_map("docked")["metaData"]["vendorMapId"]
    assert store.runs_without_coverage(25) == []
    assert store.runs_without_coverage(20) == runs
    assert store.room_runs(since=501) == {
        "7": [RoomRun(runs[1], 1_500, vendor_map_id, first)],
        "9": [RoomRun(runs[1], 1_500, vendor_map_id, second)],
    }
    assert [run.run_id for run in store.room_runs(since=500)["7"]] == runs[::-1]


def test_a_stored_run_gives_back_its_map_strands_and_rooms(store):
    run = store.start_run(Started(1_000, None))
    store.set_map(run, make_map("docked"))
    for piece in (Piece(0, (1, 2)), Piece(1, (3, 4)), Piece(1, (5, 6))):
        store.add_piece(run, piece, 1_100)

    assert store.stored_run(run).rooms is None
    store.set_rooms(run, ["7"], "command")

    stored = store.stored_run(run)
    assert (stored.strands, stored.rooms) == ([[1, 2], [3, 4, 5, 6]], ["7"])
    assert stored.map["layers"] == make_map("docked")["layers"]


def test_a_map_that_no_run_has_any_more_is_dropped(store, file):
    first = store.start_run(Started(1_000, 90))
    store.set_map(first, make_map("docked"))
    store.end_run(first, Ended(2_000, "finished", None, None))
    second = store.start_run(Started(3_000, 90))
    for variant in ("docked", "remap", "temporary"):
        store.set_map(second, make_map(variant))

    assert rows(file, "SELECT count(*) FROM maps") == [(2,)]
