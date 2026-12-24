import json
import logging
import sqlite3
import zlib
from itertools import pairwise

import pytest

from ikvot.config import load_config
from ikvot.coverage import missed, reachable
from ikvot.recorder import Recorder
from ikvot.store import Store
from tests.maps import deflate, make_map
from tests.sequences import (
    AREA,
    BASE,
    BATTERY,
    CLEAN_ZONES,
    ENTITY,
    ERROR,
    FLAG,
    MAP,
    OPERATION,
    POINTS,
    STATUS,
    WHOLE,
    Message,
    clean_rooms,
    docked,
    push,
    pushes,
    status,
    whole_clean,
)

EPOCH = 1_700_000_000_000
WINDOW = 4 * 60 * 60


class Home:
    """A recorder on a real database file, fed with messages and a tick every second in between."""

    def __init__(self, folder):
        self.file = folder / "ikvot.sqlite"
        self.now = 0.0
        self.start()

    def start(self, cleaning_width: int = 20) -> None:
        self.store = Store(self.file)
        self.recorder = Recorder(self.store, BASE, WINDOW * 1000, cleaning_width)

    def crash(self) -> None:
        """Drop the recorder as a kill would: nothing is closed or finished."""
        self.recorder = None

    def play(self, *messages: Message, until: float | None = None) -> None:
        for at, topic, payload in sorted(messages, key=lambda message: message[0]):
            self.wait(at)
            self.recorder.on_message(topic, payload, self._ms(at))

        if until is not None:
            self.wait(until)

    def wait(self, until: float) -> None:
        while self.now < until:
            self.now = min(self.now + 1, until)
            self.recorder.tick(self._ms(self.now))

    @staticmethod
    def _ms(second: float) -> int:
        return EPOCH + round(second * 1000)

    def rows(self, sql: str) -> list[tuple]:
        db = sqlite3.connect(self.file)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def runs(self) -> list[tuple]:
        """(second started, second ended, result, message) of every run."""
        return [
            ((start - EPOCH) / 1000, end and (end - EPOCH) / 1000, result, message)
            for start, end, result, message in self.rows(
                "SELECT started_at, ended_at, result, message FROM runs ORDER BY id"
            )
        ]

    def strands(self, run: int = 1) -> list[tuple[int, ...]]:
        strands: dict[int, tuple[int, ...]] = {}
        for strand, points in self.rows(f"SELECT strand, points FROM path_pieces WHERE run_id = {run} ORDER BY seq"):
            strands[strand] = strands.get(strand, ()) + tuple(json.loads(points))

        return list(strands.values())


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path)


def test_a_clean_is_stored_with_its_rooms_path_map_battery_and_area(home):
    home.play(
        (0, BATTERY, b"100"),
        (1, AREA, b"999999"),
        clean_rooms(8, "7", "10"),
        *whole_clean(),
        (95, BATTERY, b"81"),
        (96, AREA, b"250000"),
        until=170,
    )

    assert home.runs() == [(10, 100, "finished", None)]
    assert home.strands() == [WHOLE]
    assert home.rows("SELECT rooms_requested, rooms_source, battery_start, battery_end, area_cm2 FROM runs") == [
        ('["7", "10"]', "command", 100, 81, 250_000)
    ]
    arrived = [at for (at,) in home.rows("SELECT arrived_at FROM path_pieces ORDER BY seq")]
    assert len(arrived) > 30
    assert all(a < b for a, b in pairwise(arrived))

    ((data,),) = home.rows("SELECT data FROM runs JOIN maps ON maps.id = map_id")
    robot = [e["points"] for e in json.loads(zlib.decompress(data))["entities"] if e["type"] == "robot_position"]

    # The last map with a path, not the docked one after it.
    assert robot == [list(WHOLE[-2:])]


def test_messages_before_any_run_store_nothing(home):
    home.play(push(0, "placeholder"), *docked(1), push(60, "docked"), (61, BATTERY, b"50"), until=200)

    assert home.runs() == []
    assert home.rows("SELECT * FROM maps") == []


def test_a_pause_and_a_recharge_stay_one_run(home):
    half = POINTS // 2
    home.play(
        *status(10, "cleaning"),
        *pushes(12, 40, 1, half),
        *status(40, "paused"),
        *status(400, "cleaning"),
        (410, BATTERY, b"15"),
        *status(420, "returning"),
        *docked(430),
        (1_000, BATTERY, b"60"),
        *[push(at, "docked") for at in range(490, 7_200, 60)],
        *status(7_200, "cleaning"),
        *pushes(7_202, 7_230, half, POINTS),
        *docked(7_230),
        until=7_300,
    )

    assert home.runs() == [(10, 7_230, "finished", None)]
    assert home.strands() == [WHOLE]


def test_a_valetudo_restart_in_the_middle_leaves_the_path_whole(home):
    half = POINTS // 2
    home.play(
        *status(10, "cleaning"),
        *pushes(12, 40, 1, half),
        *[push(at, "placeholder") for at in range(40, 57)],
        *pushes(58, 80, half + 20, POINTS),
        *docked(80),
        until=150,
    )

    assert home.runs() == [(10, 80, "finished", None)]
    assert home.strands() == [WHOLE]


@pytest.mark.parametrize("map_first", [True, False])
def test_an_ikvot_restart_in_the_middle_goes_on_with_the_same_run(home, map_first):
    half = POINTS // 2
    home.play(*status(10, "cleaning"), *pushes(12, 40, 1, half), until=41)
    home.crash()
    home.now = 100
    home.start()

    retained = [push(100 if map_first else 101, upto=half + 30), *status(100.5, "cleaning")]
    home.play(*retained, *pushes(102, 130, half + 31, POINTS), *docked(130), until=200)

    assert home.runs() == [(10, 130, "finished", None)]
    assert home.strands() == [WHOLE]


def test_a_run_that_ended_while_ikvot_was_down_is_an_error_and_the_next_one_is_not(home):
    home.play(*status(10, "cleaning"), *pushes(12, 40, 1, 100), until=41)
    home.crash()
    home.now = 3_600
    home.start()

    home.play(*docked(3_600), *[(at + 4_000, topic, payload) for at, topic, payload in whole_clean()], until=4_200)

    assert home.runs() == [(10, 38, "error", "Ikvot did not see the run end"), (4_010, 4_100, "finished", None)]
    assert home.strands(2) == [WHOLE]


def test_a_map_from_a_later_run_does_not_get_into_the_run_left_open(home):
    home.play(*status(10, "cleaning"), *pushes(12, 40, 1, 100), until=41)
    home.crash()
    home.now = 90_000
    home.start()

    # The retained map comes before the status that tells the two runs apart.
    home.play(push(90_000, seed=5, upto=50), *status(90_000.5, "cleaning"), until=90_010)

    assert home.runs() == [(10, 38, "error", "Ikvot did not see the run end"), (90_000.5, None, None, None)]
    assert home.strands(1) == [WHOLE[:200]]
    assert [len(strand) for strand in home.strands(2)] == [100]


def test_a_new_firmware_path_in_the_middle_is_a_new_strand(home):
    home.play(*status(10, "cleaning"), *pushes(12, 40, 1, 200), *pushes(40, 60, 1, 50), *docked(60), until=130)

    assert home.strands() == [WHOLE[:400], WHOLE[:100]]


def test_the_last_runs_path_still_on_the_map_is_not_part_of_the_new_run(home):
    home.play(
        push(0, seed=5),
        *status(0.5, "docked"),
        *status(10, "cleaning"),
        push(11, seed=5),
        push(13, seed=5),
        *pushes(15, 60, 1, POINTS),
        *docked(60),
        until=130,
    )

    assert home.strands() == [WHOLE]


@pytest.mark.parametrize("variant", ["lost_without_segments", "lost_at_origin", "temporary"])
def test_a_lost_map_in_the_middle_makes_the_run_an_error(home, variant):
    home.play(
        *docked(0),
        *status(10, "cleaning"),
        *pushes(12, 20, 1, 20),
        *[push(at, variant) for at in range(20, 40, 2)],
        *docked(40),
        until=110,
    )

    assert home.runs() == [(10, 40, "error", "map lost")]
    assert home.strands() == [WHOLE[:40]]


def test_a_map_lost_from_the_first_push_after_a_restart_is_noticed(home):
    home.play(*whole_clean(), until=170)
    home.crash()
    home.now = 500
    home.start()

    lost = make_map("lost_without_segments")
    lost["entities"] = [entity for entity in lost["entities"] if entity["type"] != "robot_position"]
    home.play(*status(500, "docked"), *status(510, "cleaning"), (512, MAP, deflate(lost)), *docked(530), until=600)

    assert home.runs()[1:] == [(510, 530, "error", "map lost")]


def test_a_robot_that_passes_the_origin_once_has_not_lost_its_map(home):
    home.play(*status(10, "cleaning"), *pushes(12, 40, 1, 100), push(40, "lost_at_origin"), *docked(42), until=110)

    assert home.runs() == [(10, 42, "finished", None)]


def test_an_error_ends_the_run_with_its_message(home):
    home.play(*status(10, "cleaning"), *status(20, "error"), (20.02, ERROR, b"Main brush jammed"), until=1_900)

    assert home.runs() == [(10, 20, "error", "Main brush jammed")]


@pytest.mark.parametrize("topic", [OPERATION, ENTITY])
@pytest.mark.parametrize(("command", "result"), [(b"HOME", "stopped"), (b"STOP", "stopped"), (b"LOCATE", "finished")])
def test_a_robot_sent_home_was_stopped(home, topic, command, result):
    home.play(*status(10, "cleaning"), (20, topic, command), *status(21, "returning"), *docked(30), until=100)

    assert home.runs() == [(10, 30, result, None)]


@pytest.mark.parametrize("command", [(50, OPERATION, b"START"), (50, CLEAN_ZONES, b"{}"), clean_rooms(50, "7")])
def test_a_clean_asked_for_right_after_docking_is_a_run_of_its_own(home, command):
    home.play(*status(10, "cleaning"), *docked(40), command, *status(52, "cleaning"), *docked(80), until=150)

    assert home.runs() == [(10, 40, "finished", None), (52, 80, "finished", None)]


def test_rooms_marked_active_on_the_map_win_over_the_ones_asked_for(home):
    raw = make_map("cleaning", upto=5)
    raw["layers"][-1]["metaData"]["active"] = True
    home.play(clean_rooms(8, "7"), *status(10, "cleaning"), (12, MAP, deflate(raw)))

    assert home.rows("SELECT rooms_requested, rooms_source FROM runs") == [('["12"]', "active")]


def test_rooms_asked_for_long_before_or_given_up_for_zones_are_not_the_runs(home):
    home.play(clean_rooms(8, "7"), *status(69, "cleaning"), *docked(100), until=170)
    home.play(clean_rooms(200, "7"), (205, CLEAN_ZONES, b"{}"), *status(210, "cleaning"))

    assert home.rows("SELECT rooms_requested FROM runs") == [(None,), (None,)]


@pytest.mark.parametrize(
    ("topic", "payload", "reason"),
    [
        (MAP, b"living room", "not zlib data"),
        (MAP, zlib.compress(b"living room"), "not JSON"),
        (MAP, zlib.compress(b"{}"), "not in Valetudo's map format"),
        (STATUS, b"sleeping", "unreadable"),
        (STATUS, b"\xff", "unreadable"),
        (BATTERY, b"living room", "unreadable"),
        (BATTERY, b"inf", "unreadable"),
        (AREA, b"", "unreadable"),
        (AREA, b"1e300", "unreadable"),
        (BATTERY, b"9223372036854775808", "unreadable"),
        (clean_rooms(0)[1], b"living room", "unreadable"),
        (clean_rooms(0)[1], b"[]", "unreadable"),
    ],
)
def test_a_broken_message_is_logged_and_the_run_goes_on(home, caplog, topic, payload, reason):
    messages = whole_clean()

    home.play(*messages, (50.5, topic, payload), until=170)

    assert home.runs() == [(10, 100, "finished", None)]
    assert home.strands() == [WHOLE]
    assert [record.getMessage() for record in caplog.records] == [f"{topic}: dropped, {reason}"]


def test_a_long_pause_ended_by_hand_is_not_taken_for_a_silence(home):
    waiting = [push(at, upto=100) for at in range(40, 700, 60)]

    home.play(*status(10, "cleaning"), *status(40, "paused"), *waiting, *docked(700), until=770)

    assert home.runs() == [(10, 700, "stopped", None)]


def test_the_area_of_one_run_is_not_the_next_ones(home):
    home.play(*status(10, "cleaning"), (20, AREA, b"50000"), *docked(40), until=110)
    home.play(*status(200, "cleaning"), *docked(240), until=310)

    assert home.rows("SELECT area_cm2 FROM runs ORDER BY id") == [(50_000,), (None,)]


def test_the_topics_are_the_robots_own(home):
    assert all(topic.startswith(f"{BASE}/") for topic in home.recorder.topics)
    assert f"{BASE}/hass/+/command" in home.recorder.topics
    assert MAP in home.recorder.topics


def test_several_path_lines_are_warned_about_once(home, caplog):
    raw = make_map("cleaning", upto=5)
    raw["entities"].append({"type": "path", "points": [1, 2]})

    home.play(*status(0, "cleaning"), (1, MAP, deflate(raw)), (3, MAP, deflate(raw)))

    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert home.strands() == [(1, 2)]


def test_no_log_line_of_a_whole_run_holds_the_password_or_the_path(tmp_path, caplog):
    (tmp_path / "secret").write_text("marker-pass-7781\n")
    (tmp_path / "ikvot.toml").write_text(
        '[mqtt]\nhost = "h"\nidentifier = "robot"\nusername = "u"\npassword_file = "secret"\n[store]\npath = "s"\n'
    )
    config = load_config(tmp_path / "ikvot.toml", {})

    with caplog.at_level(logging.DEBUG):
        logging.getLogger("test").debug("%r", config)
        Home(tmp_path).play(*whole_clean(), until=170)

    assert "run 1 ended: finished" in caplog.text
    assert "marker-pass-7781" not in caplog.text
    assert str(WHOLE[0]) not in caplog.text


@pytest.mark.parametrize("variant", ["docked", "placeholder"])
def test_a_map_that_comes_before_the_status_does_not_hide_a_silence(home, variant):
    home.play(*status(10, "cleaning"), *pushes(12, 40, 1, 100), push(3_600, variant), *docked(3_605), until=3_670)

    assert home.runs() == [(10, 38, "error", "Ikvot did not see the run end")]


def test_a_later_run_found_after_a_long_silence_is_not_mixed_with_the_first(home):
    later = [(at + 90_000, topic, payload) for at, topic, payload in pushes(2, 40, 1, POINTS)]
    home.play(
        *status(10, "cleaning"),
        *pushes(12, 40, 1, 100),
        push(90_000, seed=5, upto=50),
        *status(90_000.5, "cleaning"),
        *later,
        *docked(90_040),
        until=90_110,
    )

    assert home.runs() == [
        (10, 38, "error", "Ikvot did not see the run end"),
        (90_000.5, 90_040, "finished", None),
    ]
    assert home.strands(1) == [WHOLE[:200]]


def test_maps_that_stop_for_a_while_without_a_new_status_go_on_in_the_same_run(home):
    half = POINTS // 2
    home.play(
        *status(10, "cleaning"),
        *pushes(12, 40, 1, half),
        *pushes(400, 500, half, POINTS),
        *status(500, "returning"),
        *docked(505),
        until=570,
    )

    assert home.runs() == [(10, 505, "finished", None)]
    assert home.strands() == [WHOLE]


@pytest.mark.parametrize("restart", [650, 1_800])
def test_an_ikvot_restart_during_a_recharge_keeps_the_run_in_one_piece(home, restart):
    half = POINTS // 2
    home.play(
        *status(10, "cleaning"),
        *pushes(12, 40, 1, half),
        (41, BATTERY, b"20"),
        *status(50, "returning"),
        *docked(60),
        until=restart - 5,
    )
    home.crash()
    home.now = restart
    home.start()

    # Charged above the level at which a docked robot is taken for a finished one.
    home.play(
        *docked(restart),
        (restart + 0.1, BATTERY, b"45"),
        *[push(at, "docked") for at in range(restart + 60, 7_200, 60)],
        *status(7_200, "cleaning"),
        *pushes(7_202, 7_230, half, POINTS),
        *docked(7_230),
        until=7_300,
    )

    assert home.runs() == [(10, 7_230, "finished", None)]
    assert home.strands() == [WHOLE]


def test_an_ikvot_restart_keeps_the_error_and_the_lost_map(home):
    home.play(*status(10, "cleaning"), *status(20, "error"), (20.02, ERROR, b"Main brush jammed"), until=30)
    home.crash()
    home.start()
    home.play(*status(31, "error"), until=1_900)

    home.play(*docked(2_000), *status(2_010, "cleaning"), *pushes(2_012, 2_020, 1, 50), until=2_020)
    home.play(push(2_020, "lost_without_segments"), until=2_021)
    home.crash()
    home.start()
    home.play(*status(2_022, "cleaning"), *docked(2_030), until=2_100)

    assert home.runs() == [(10, 20, "error", "Main brush jammed"), (2_010, 2_030, "error", "map lost")]


def test_an_ikvot_restart_keeps_an_unfinished_task(home):
    home.play((0, BATTERY, b"90"), *status(10, "cleaning"), *status(60, "docked", "resumable"), until=600)
    home.crash()
    home.start()
    # The flag may come a moment later than the status.
    home.play((601, STATUS, b"docked"), (603, FLAG, b"resumable"), *status(700, "cleaning"), until=800)

    assert home.runs() == [(10, None, None, None)]


@pytest.mark.parametrize(("command", "rooms"), [(clean_rooms(100, "7"), '["7"]'), ((100, CLEAN_ZONES, b"{}"), None)])
def test_a_new_task_given_on_the_dock_does_not_resume_the_unfinished_one(home, command, rooms):
    home.play(
        *status(10, "cleaning"),
        *docked(60),
        (60.1, FLAG, b"resumable"),
        command,
        *status(105, "cleaning", "segment"),
    )

    assert home.runs() == [(10, 60, "stopped", None), (105, None, None, None)]
    assert home.rows("SELECT rooms_requested FROM runs") == [(None,), (rooms,)]


def test_the_coverage_of_a_finished_run_is_there_when_it_ends(home):
    home.play(clean_rooms(8, "9"), *whole_clean(), until=170)
    strip = [*status(1_000, "cleaning"), push(1_002, skip=(2060, 1940, 2300, 1980)), *docked(1_010)]
    home.play(clean_rooms(995, "9"), *strip, until=1_080)

    rooms = home.store.room_runs(since=0)
    assert [run.run_id for run in rooms["9"]] == [2, 1]
    assert list(rooms) == ["9"]
    skipped = missed(rooms["9"][0], reachable(rooms["9"]))

    assert skipped == {(x, y) for x in range(206, 230) for y in range(194, 198)}


def test_runs_that_did_not_finish_get_no_coverage(home):
    home.play(*status(10, "cleaning"), push(12), *status(20, "paused"), *docked(30), until=100)

    assert home.runs() == [(10, 30, "stopped", None)]
    assert home.store.room_runs(since=0) == {}


def test_another_cleaning_width_works_out_the_old_runs_again(home):
    home.play(*whole_clean(), until=170)
    before = home.store.room_runs(since=0)["9"][0]
    home.crash()
    home.start(cleaning_width=14)

    (after,) = home.store.room_runs(since=0)["9"]
    assert home.rows("SELECT coverage_width FROM runs") == [(14,)]
    assert after.spots.reached < before.spots.reached


@pytest.mark.parametrize("broken", [{"pixelSize": 0}, {"pixelSize": None}, {"pixels": [1, 2]}])
def test_a_map_whose_rooms_cannot_be_read_costs_the_coverage_and_not_the_run(home, caplog, broken):
    raw = make_map("cleaning")

    if "pixels" in broken:
        raw["layers"][-1]["compressedPixels"] = broken["pixels"]
    else:
        raw |= broken

    home.play(*status(10, "cleaning"), (12, MAP, deflate(raw)), *docked(30), until=100)
    home.crash()
    home.start()

    assert home.runs() == [(10, 30, "finished", None)]
    assert home.store.room_runs(since=0) == {}
    assert [record.getMessage() for record in caplog.records] == ["run 1: no coverage, its map can't be read"]


@pytest.mark.parametrize(("battery", "back"), [(b"80", 200), (b"25", 5 * 3_600)])
def test_a_run_that_ends_while_ikvot_is_down_keeps_its_map_and_area(home, battery, back):
    home.play(*whole_clean()[:-1], (99, BATTERY, battery), (99.5, AREA, b"250000"), until=110)
    home.crash()
    home.now = back
    home.start()
    home.play(*docked(back), until=back + 70)

    ((map_id, area),) = home.rows("SELECT map_id, area_cm2 FROM runs WHERE ended_at IS NOT NULL")
    assert map_id is not None
    assert area == 250_000


def test_a_long_pause_with_an_ikvot_restart_in_it_is_one_run(home):
    waiting = [push(at, upto=100) for at in range(60, 16_200, 60)]
    home.play(*status(10, "cleaning"), *pushes(12, 40, 1, 100), *status(40, "paused"), *waiting, until=16_200)
    home.crash()
    home.start()
    home.play(*status(16_202, "paused"), *status(16_210, "cleaning"), *docked(16_300), until=16_370)

    assert home.runs() == [(10, 16_300, "finished", None)]


def test_a_short_ikvot_restart_during_a_recharge_does_not_hide_the_end(home):
    home.play(*status(10, "cleaning"), (41, BATTERY, b"20"), *docked(60), until=61)
    home.play(*[push(at, "docked") for at in range(120, 3_600, 60)], until=3_600)
    home.crash()
    home.start()
    home.play(*docked(3_602), *[push(at, "docked") for at in range(3_660, 14_600, 60)], until=14_600)

    assert home.runs() == [(10, 60, "finished", None)]


def test_placeholders_do_not_count_as_hearing_from_the_robot(home):
    placeholders = [push(3_600 + at, "placeholder") for at in range(0, 60, 2)]
    home.play(*status(10, "cleaning"), *pushes(12, 40, 1, 100), *placeholders, *docked(3_662), until=3_730)

    assert home.runs() == [(10, 38, "error", "Ikvot did not see the run end")]
