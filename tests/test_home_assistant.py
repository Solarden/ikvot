"""The sensors against a real store and recorder, with a list in place of the broker."""

import json
from datetime import UTC, datetime

import pytest

from ikvot.home_assistant import Sensors
from tests.maps import deflate, make_map
from tests.sequences import MAP, clean_rooms, docked, push, pushes, status, whole_clean
from tests.test_recorder import EPOCH, Home

DAY = 24 * 60 * 60
SETUP = "homeassistant/device/ikvot_robot/config"
STATE = "ikvot/ikvot_robot/state"
AVAILABILITY = "ikvot/ikvot_robot/availability"


class Watched(Home):
    """A home whose sensors are ticked after the messages. `sent` holds what they published."""

    def start(self, **options) -> None:
        super().start(**options)
        self.sensors = Sensors(self.store, self.recorder, "robot", "homeassistant")
        self.sent: list[tuple[str, str]] = []
        self.sensors.connected()

    def tick(self) -> list[str]:
        """The topics of what was published now."""
        before = len(self.sent)
        self.sensors.tick(self._ms(self.now), lambda topic, payload: self.sent.append((topic, payload)))

        return [topic for topic, _ in self.sent[before:]]

    def last(self, topic: str) -> dict:
        return json.loads([payload for sent_topic, payload in self.sent if sent_topic == topic][-1])


@pytest.fixture
def home(tmp_path):
    return Watched(tmp_path)


def map_with(rooms: dict[str, str | None]) -> dict:
    """The docked map with only these of its rooms, renamed."""
    raw = make_map("docked")
    kept = [layer for layer in raw["layers"] if layer["metaData"].get("segmentId", next(iter(rooms))) in rooms]
    for layer in kept:
        if "segmentId" in layer["metaData"]:
            layer["metaData"]["name"] = rooms[layer["metaData"]["segmentId"]]

    return raw | {"layers": kept}


def iso(second: float) -> str:
    return datetime.fromtimestamp(EPOCH / 1000 + second, UTC).isoformat()


def test_the_sensors_of_a_first_start_wait_for_a_run(home):
    home.play(*docked(0))

    assert home.tick() == [SETUP, STATE, AVAILABILITY]
    assert home.sent[-1] == (AVAILABILITY, "online")
    assert home.last(STATE) == {
        "last_run": {"coverage": None, "result": None},
        "rooms": {
            room: {"last_cleaned": None, "coverage": None, "missed_area": None, "runs_30d": 0}
            for room in ("7", "9", "10", "12")
        },
    }


def test_each_sensor_has_an_id_a_name_and_a_place_in_the_state(home):
    home.play(*docked(0))
    home.tick()

    setup = home.last(SETUP)
    assert setup["device"] == {"identifiers": ["ikvot_robot"], "name": "Ikvot"}
    assert (setup["state_topic"], setup["availability_topic"]) == (STATE, AVAILABILITY)
    assert len(setup["components"]) == 2 + 4 * 4
    assert setup["components"]["last_run_result"] == {
        "platform": "sensor",
        "unique_id": "ikvot_robot_last_run_result",
        "name": "Last run result",
        "value_template": "{{ value_json.last_run.result }}",
        "device_class": "enum",
        "options": ["finished", "stopped", "error"],
    }
    assert setup["components"]["room_7_runs_30d"] == {
        "platform": "sensor",
        "unique_id": "ikvot_robot_room_7_runs_30d",
        "name": "Kitchen runs 30d",
        "value_template": "{{ value_json.rooms['7'].runs_30d }}",
        "state_class": "measurement",
    }
    assert setup["components"]["room_12_coverage"]["name"] == "Room 12 coverage"


def test_the_values_follow_the_runs(home):
    strip = (2060, 1940, 2300, 1980)
    home.play(*whole_clean(), until=170)
    home.tick()
    whole = home.last(STATE)

    skipping = [push(1_000 + at, skip=strip) for at in (12, 14)]
    home.play(clean_rooms(1_008, "9"), *status(1_010, "cleaning"), *skipping, *docked(1_100), until=1_170)
    assert home.tick() == [STATE]
    after = home.last(STATE)

    assert whole["last_run"]["result"] == "finished"
    assert whole["last_run"]["coverage"] == 100
    assert whole["rooms"]["9"] == {
        "last_cleaned": iso(100),
        "coverage": 100,
        "missed_area": 0,
        "runs_30d": 1,
    }
    assert after["rooms"]["9"]["last_cleaned"] == iso(1_100)
    assert after["rooms"]["9"]["runs_30d"] == 2
    assert after["rooms"]["9"]["missed_area"] == pytest.approx(2.4 * 0.4, abs=0.1)
    # The last run cleaned this room only.
    assert after["last_run"]["coverage"] == after["rooms"]["9"]["coverage"] < 95
    assert after["rooms"]["7"] == whole["rooms"]["7"]


def test_a_failed_run_is_the_last_run_and_changes_no_room(home):
    home.play(*whole_clean(), until=170)
    home.tick()
    rooms = home.last(STATE)["rooms"]

    home.play(*status(200, "cleaning"), *pushes(202, 210, 1, 50), *status(210, "error"), until=2_100)
    home.tick()

    assert home.last(STATE) == {"last_run": {"coverage": None, "result": "error"}, "rooms": rooms}


def test_nothing_is_sent_twice_until_the_broker_is_back(home):
    home.play(*docked(0))
    assert home.tick() != []

    home.play(push(60, "docked"), push(4_000, "docked"))
    assert home.tick() == []

    home.sensors.connected()
    assert home.tick() == [SETUP, STATE, AVAILABILITY]


def test_nothing_is_sent_before_the_first_connection(home):
    home.sensors = Sensors(home.store, home.recorder, "robot", "homeassistant")
    home.play(*docked(0))

    assert home.tick() == []


def test_runs_leave_the_30_days_and_the_history_without_a_message(home):
    home.play(*whole_clean(), until=170)
    home.now = 30 * DAY
    home.tick()
    assert home.last(STATE)["rooms"]["7"]["runs_30d"] == 1

    home.now = 30 * DAY + 3_700
    assert home.tick() == [STATE]
    assert home.last(STATE)["rooms"]["7"]["runs_30d"] == 0
    assert home.last(STATE)["rooms"]["7"]["coverage"] == 100

    home.now = 91 * DAY
    home.tick()
    assert home.last(STATE)["rooms"]["7"] == {
        "last_cleaned": iso(100),
        "coverage": None,
        "missed_area": None,
        "runs_30d": 0,
    }


def test_a_renamed_room_keeps_its_sensors_under_the_new_name(home):
    home.play(*docked(0))
    home.tick()
    before = home.last(SETUP)["components"]["room_7_coverage"]

    renamed = {"7": "Galley", "9": "Living room", "10": "Bedroom", "12": None}
    home.play((60, MAP, deflate(map_with(renamed))))

    assert home.tick() == [SETUP]
    assert home.last(SETUP)["components"]["room_7_coverage"] == before | {"name": "Galley coverage"}


@pytest.mark.parametrize("restart", [False, True])
def test_a_removed_room_loses_its_sensors(home, restart):
    home.play(*docked(0))
    home.tick()
    if restart:
        home.crash()
        home.start()
        # Which rooms are left is not known before the first map.
        assert home.tick() == []

    home.play(*status(59, "docked"), (60, MAP, deflate(map_with({"7": "Kitchen", "9": "Living room"}))))
    home.tick()

    setups = [json.loads(payload)["components"] for topic, payload in home.sent if topic == SETUP]
    removing, final = setups[-2:]
    assert removing["room_10_coverage"] == {"platform": "sensor"}
    assert {key for key, value in removing.items() if value == {"platform": "sensor"}} == {
        f"room_{room}_{key}" for room in ("10", "12") for key in ("last_cleaned", "coverage", "missed_area", "runs_30d")
    }
    assert not [key for key in final if key.startswith(("room_10", "room_12"))]
    assert set(home.last(STATE)["rooms"]) == {"7", "9"}


def test_a_robot_without_rooms_has_the_sensors_of_its_last_run(home):
    home.play(*status(0, "docked"), push(1, "temporary"))
    home.tick()

    assert set(home.last(SETUP)["components"]) == {"last_run_coverage", "last_run_result"}


def test_a_new_map_starts_with_fresh_rooms(home):
    home.play(*whole_clean(), until=170)
    raw = make_map("docked")
    raw["metaData"]["vendorMapId"] += 1
    home.play((200, MAP, deflate(raw)))
    home.tick()

    assert home.last(STATE)["rooms"]["7"] == {
        "last_cleaned": None,
        "coverage": None,
        "missed_area": None,
        "runs_30d": 0,
    }


def test_a_room_drawn_anew_starts_afresh_but_was_still_cleaned(home):
    home.play(*whole_clean(), until=170)
    smaller = make_map("cleaning")
    living_room = next(layer for layer in smaller["layers"] if layer["metaData"].get("segmentId") == "9")
    living_room["compressedPixels"] = living_room["compressedPixels"][: 3 * 18]
    home.play(*status(200, "cleaning"), (202, MAP, deflate(smaller)), *docked(300), until=370)
    home.tick()

    rooms = home.last(STATE)["rooms"]
    assert (rooms["9"]["runs_30d"], rooms["7"]["runs_30d"]) == (1, 2)


def test_a_run_still_going_is_not_the_last_run(home):
    home.play(*whole_clean(), until=170)
    home.play(*status(200, "cleaning"), until=205)
    home.tick()

    assert home.last(STATE)["last_run"] == {"coverage": 100, "result": "finished"}


def test_the_topics_hold_only_what_home_assistant_allows(home):
    sensors = Sensors(home.store, home.recorder, "My robot/ü", "ha")

    assert sensors._setup_topic == "ha/device/ikvot_My_robot__/config"
    assert sensors.availability_topic == "ikvot/ikvot_My_robot__/availability"
