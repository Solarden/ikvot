import json
import sqlite3
import stat
import zlib

import pytest

from ikvot import store as store_module
from ikvot.path import Piece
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


def test_a_new_file_gets_schema_1_and_is_readable_by_its_owner_only(store, file):
    assert rows(file, "PRAGMA user_version") == [(1,)]
    assert rows(file, "PRAGMA journal_mode") == [("wal",)]
    assert {stat.S_IMODE(path.stat().st_mode) for path in file.parent.iterdir()} == {0o600}


def test_a_file_from_a_newer_ikvot_is_refused_and_left_alone(file):
    db = sqlite3.connect(file)
    db.execute("PRAGMA user_version = 2")
    db.close()
    before = file.read_bytes()

    with pytest.raises(StoreError, match="written by a newer Ikvot"):
        Store(file)

    assert file.read_bytes() == before


def test_a_later_schema_is_applied_once_to_a_file_that_keeps_its_runs(file, monkeypatch):
    first = Store(file)
    first.start_run(1_000)
    first.close()
    monkeypatch.setattr(store_module, "MIGRATIONS", [*store_module.MIGRATIONS, "CREATE TABLE extra (id INTEGER);"])

    for _ in range(2):
        Store(file).close()

    assert rows(file, "PRAGMA user_version") == [(2,)]
    assert rows(file, "SELECT started_at FROM runs") == [(1_000,)]
    assert rows(file, "SELECT * FROM extra") == []


def test_a_schema_that_fails_halfway_leaves_the_file_as_it_was(file, monkeypatch):
    Store(file).close()
    broken = "CREATE TABLE extra (id INTEGER); CREATE TABLE runs (id INTEGER);"
    monkeypatch.setattr(store_module, "MIGRATIONS", [*store_module.MIGRATIONS, broken])

    with pytest.raises(sqlite3.OperationalError, match="runs already exists"):
        Store(file)

    assert rows(file, "PRAGMA user_version") == [(1,)]
    assert rows(file, "SELECT name FROM sqlite_master WHERE name = 'extra'") == []


def test_a_run_is_open_until_it_ends(store, file):
    assert store.open_run() is None

    run = store.start_run(1_000)
    assert store.open_run() == OpenRun(run, 1_000, 0, ())

    store.end_run(run, 9_000, "error", "stuck")
    assert store.open_run() is None
    assert rows(file, "SELECT started_at, ended_at, result, message FROM runs") == [(1_000, 9_000, "error", "stuck")]


def test_a_second_open_run_is_refused(store, file):
    store.end_run(store.start_run(1_000), 2_000, "finished")
    store.start_run(3_000)

    with pytest.raises(sqlite3.IntegrityError):
        store.start_run(4_000)

    assert rows(file, "SELECT started_at FROM runs") == [(1_000,), (3_000,)]


def test_a_run_that_ended_keeps_its_result(store, file):
    run = store.start_run(1_000)
    store.end_run(run, 2_000, "finished")

    with pytest.raises(StoreError, match="not open"):
        store.end_run(run, 3_000, "stopped")

    assert rows(file, "SELECT ended_at, result FROM runs") == [(2_000, "finished")]


def test_an_unknown_result_is_refused_and_the_run_stays_open(store):
    run = store.start_run(1_000)

    with pytest.raises(sqlite3.IntegrityError):
        store.end_run(run, 2_000, "failed")

    assert store.open_run().id == run


def test_pieces_are_committed_in_their_order_of_arrival(store, file):
    first = store.start_run(1_000)
    store.add_piece(first, Piece(0, (1, 2)), 1_100)
    store.add_piece(first, Piece(0, (3, 4, 5, 6)), 1_200)
    store.end_run(first, 2_000, "finished")
    second = store.start_run(3_000)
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
    ended = store.start_run(1_000)
    store.add_piece(ended, Piece(5, (0, 0)), 1_100)
    store.end_run(ended, 2_000, "finished")
    run = store.start_run(3_000)
    for at, piece in enumerate([Piece(0, (1, 2)), Piece(1, (3, 4)), Piece(1, (5, 6, 7, 8))]):
        store.add_piece(run, piece, 3_100 + at)

    # The first store is still open, as after a crash that closed nothing.
    again = Store(file)

    assert again.open_run() == OpenRun(run, 3_000, 1, (3, 4, 5, 6, 7, 8))
    again.close()


def test_maps_that_differ_in_nonce_and_path_are_stored_once(store, file):
    for number, upto in enumerate((40, 200)):
        run = store.start_run(number * 1_000)
        raw = make_map("cleaning", upto=upto)
        for entity in raw["entities"]:
            if entity["type"] == "robot_position":
                entity.update(points=[1900, 1900], metaData={"angle": 0})

        store.set_map(run, raw)
        store.end_run(run, number * 1_000 + 500, "finished")

    ((vendor_map_id, data),) = rows(file, "SELECT vendor_map_id, data FROM maps")
    assert rows(file, "SELECT count(DISTINCT map_id), count(map_id) FROM runs") == [(1, 2)]
    assert vendor_map_id == raw["metaData"]["vendorMapId"]

    del raw["metaData"]["nonce"]
    raw["entities"] = [entity for entity in raw["entities"] if entity["type"] != "path"]
    assert json.loads(zlib.decompress(data)) == raw


def test_a_different_map_replaces_the_runs_map(store, file):
    run = store.start_run(1_000)
    good, remap = make_map("docked"), make_map("remap")

    store.set_map(run, good)
    store.set_map(run, remap)

    assert rows(file, "SELECT vendor_map_id FROM runs JOIN maps ON maps.id = map_id") == [
        (remap["metaData"]["vendorMapId"],)
    ]


def test_storing_a_map_leaves_the_callers_map_untouched(store):
    raw = make_map("cleaning")

    store.set_map(store.start_run(1_000), raw)

    assert raw == make_map("cleaning")
