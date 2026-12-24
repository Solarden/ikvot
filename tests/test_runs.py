"""Each case is a sequence of steps. A step is (minute, method of RunDetector, argument)."""

import pytest

from ikvot.runs import Ended, Result, RunDetector, Started, Status

MINUTE = 60_000
WINDOW = 240 * MINUTE

type Step = tuple[float, str, object]


def play(
    *steps: Step, last_seen: int | None = None, silent: tuple[float, float] | None = None, window: int = WINDOW
) -> list[tuple]:
    """The events as (minute started) or (minute ended, result, message), with a tick after every step."""
    detector = RunDetector(window, last_seen)
    events = []

    for minute, method, argument in steps:
        now = round(minute * MINUTE)
        # The maps that Valetudo keeps sending, except in a silence.
        if silent is None or not silent[0] <= minute <= silent[1]:
            detector.seen(now)

        if method == "status":
            events += detector.status(Status(argument), now)
        elif argument is None and method != "tick":
            getattr(detector, method)()
        elif isinstance(argument, dict):
            getattr(detector, method)(**argument)
        elif method != "tick":
            getattr(detector, method)(argument)

        events += detector.tick(now)

    return [
        (event.at / MINUTE,) if isinstance(event, Started) else (event.at / MINUTE, event.result, event.message)
        for event in events
    ]


def statuses(*steps: tuple[float, str]) -> list[Step]:
    return [(minute, "status", status) for minute, status in steps]


GOOD_CLEAN = statuses((0, "docked"), (1, "cleaning"), (5, "returning"), (6, "docked"))
LOW = [(0, "battery", 100), *GOOD_CLEAN[:-1], (5.5, "battery", 20), GOOD_CLEAN[-1]]


def test_a_clean_is_one_run_that_ends_at_the_dock_a_minute_later():
    assert play(*GOOD_CLEAN, (6.9, "tick", None)) == [(1,)]
    assert play(*GOOD_CLEAN, (7, "tick", None)) == [(1,), (6, "finished", None)]


def test_repeated_statuses_change_nothing():
    repeated = [step for step in GOOD_CLEAN for _ in range(3)]

    assert play(*repeated, (6.5, "status", "docked"), (7, "tick", None)) == [(1,), (6, "finished", None)]


@pytest.mark.parametrize("status", ["docked", "idle", "returning", "paused", "error", "manual_control", "moving"])
def test_nothing_but_cleaning_starts_a_run(status):
    assert play((0, "status", status), (300, "tick", None)) == []


def test_a_robot_already_cleaning_starts_a_run():
    assert play((3, "status", "cleaning")) == [(3,)]


def test_a_pause_is_part_of_the_run():
    steps = statuses((0, "cleaning"), (2, "paused"), (200, "cleaning"), (203, "returning"), (204, "docked"))

    assert play(*steps, (205, "tick", None)) == [(0,), (204, "finished", None)]


@pytest.mark.parametrize(
    "steps",
    [
        statuses((0, "cleaning"), (2, "paused"), (3, "returning"), (4, "docked")),
        statuses((0, "cleaning"), (2, "paused"), (4, "docked")),
        statuses((0, "cleaning"), (2, "idle"), (2.5, "returning"), (4, "docked")),
        [(0, "status", "cleaning"), (2, "stop_asked", None), *statuses((3, "returning"), (4, "docked"))],
        [(0, "status", "cleaning"), (2, "stop_asked", None), *statuses((2.1, "cleaning"), (4, "docked"))],
    ],
)
def test_a_run_cut_short_is_stopped(steps):
    assert play(*steps, (5, "tick", None)) == [(0,), (4, "stopped", None)]


def test_a_robot_left_idle_on_the_floor_ends_the_run():
    assert play(*statuses((0, "cleaning"), (2, "idle")), (3, "tick", None)) == [(0,), (2, "stopped", None)]


def test_going_on_after_a_pause_takes_the_stop_back():
    steps = [(0, "status", "cleaning"), (1, "stop_asked", None), *statuses((1.1, "idle"), (1.5, "cleaning"))]

    assert play(*steps, *statuses((4, "docked")), (5, "tick", None)) == [(0,), (4, "finished", None)]


def test_a_stop_asked_after_the_work_was_done_does_not_count():
    steps = [*GOOD_CLEAN[:-1], (5.5, "stop_asked", None), GOOD_CLEAN[-1]]

    assert play(*steps, (7, "tick", None)) == [(1,), (6, "finished", None)]


def test_a_recharge_in_the_middle_is_one_run():
    steps = [*LOW, (10, "battery", 40), *statuses((200, "cleaning"), (210, "docked"))]

    assert play(*steps, (211, "tick", None)) == [(1,), (210, "finished", None)]


def test_a_recharge_longer_than_the_window_makes_two_runs():
    assert play(*LOW, (245.9, "tick", None)) == [(1,)]
    assert play(*LOW, *statuses((246, "cleaning"))) == [(1,), (6, "finished", None), (246,)]


def test_the_battery_level_that_counts_is_the_one_at_docking():
    charged = [(0, "battery", 90), *GOOD_CLEAN, (6.5, "battery", 20)]
    late = [*GOOD_CLEAN, (6.01, "battery", 20), (6.5, "battery", 90)]

    assert play(*charged, (7, "tick", None))[1:] == [(6, "finished", None)]
    assert play(*late, (7, "tick", None))[1:] == []


@pytest.mark.parametrize(("level", "waits"), [(30, True), (31, False)])
def test_a_run_waits_for_a_recharge_from_30_percent_down(level, waits):
    steps = [(0, "battery", level), *GOOD_CLEAN, (7, "tick", None)]

    assert (play(*steps) == [(1,)]) is waits


def test_an_unfinished_task_waits_and_is_stopped_when_nothing_follows():
    steps = [(0, "battery", 90), *GOOD_CLEAN, (6.01, "flag", "resumable")]

    assert play(*steps, (245.9, "tick", None)) == [(1,)]
    assert play(*steps, (246, "tick", None)) == [(1,), (6, "stopped", None)]

    resumed = [*statuses((200, "cleaning"), (210, "docked")), (210.1, "flag", "none"), (211, "tick", None)]

    assert play(*steps, *resumed) == [(1,), (210, "finished", None)]


def test_a_task_called_off_on_the_dock_ends_the_run():
    steps = [*GOOD_CLEAN, (6.01, "flag", "resumable"), (100, "flag", "none")]

    assert play(*steps) == [(1,), (6, "finished", None)]


def test_a_clean_asked_for_while_waiting_is_a_new_run():
    steps = [*LOW, (60, "clean_asked", None), *statuses((60.1, "cleaning"))]

    assert play(*steps) == [(1,), (6, "finished", None), (60.1,)]


def test_a_clean_asked_for_with_an_unfinished_task_resumes_it():
    steps = [*LOW, (7, "flag", "resumable"), (60, "clean_asked", None), *statuses((60.1, "cleaning"))]

    assert play(*steps) == [(1,)]


def test_a_clean_asked_for_before_the_run_does_not_split_it_later():
    steps = [(0, "clean_asked", None), *LOW, *statuses((60, "cleaning"))]

    assert play(*steps) == [(1,)]


STUCK = [*statuses((0, "cleaning"), (2, "error")), (2.01, "error_description", "Main brush jammed")]


def test_a_robot_freed_in_time_goes_on_with_the_same_run():
    steps = [*STUCK, (31, "clean_asked", None), *statuses((31.9, "cleaning"), (40, "docked"))]

    assert play(*steps, (41, "tick", None)) == [(0,), (40, "finished", None)]


def test_a_robot_that_is_idle_after_its_error_still_gets_the_half_hour():
    steps = [*STUCK, *statuses((3, "idle"), (20, "cleaning"))]

    assert play(*steps) == [(0,)]


def test_a_robot_that_stays_stuck_ends_the_run_with_its_error():
    assert play(*STUCK, (31.9, "tick", None)) == [(0,)]
    assert play(*STUCK, (32, "tick", None)) == [(0,), (2, "error", "Main brush jammed")]


@pytest.mark.parametrize("way_home", [[], statuses((3, "returning")), statuses((3, "idle"), (3.5, "returning"))])
def test_a_robot_brought_home_after_an_error_ends_the_run_with_it(way_home):
    steps = [*STUCK, *way_home, *statuses((4, "docked")), (4.01, "error_description", "No error")]

    assert play(*steps, (5, "tick", None)) == [(0,), (4, "error", "Main brush jammed")]


def test_an_error_on_the_dock_does_not_spoil_the_run():
    steps = [*GOOD_CLEAN, *statuses((6.2, "error")), (6.3, "error_description", "Water tank empty")]

    assert play(*steps, (7, "tick", None)) == [(1,), (6, "finished", None)]


def test_an_idle_robot_on_the_dock_does_not_turn_the_run_into_a_stopped_one():
    steps = [*GOOD_CLEAN, *statuses((6.2, "idle"), (6.4, "docked"))]

    assert play(*steps, (7, "tick", None)) == [(1,), (6, "finished", None)]


def test_a_lost_map_makes_the_whole_run_an_error():
    steps = [*GOOD_CLEAN[:2], (2, "map_lost", None), *statuses((3, "paused"), (4, "cleaning"), (6, "docked"))]

    assert play(*steps, (7, "tick", None)) == [(1,), (6, "error", "map lost")]


def test_a_lost_map_does_not_touch_the_next_run():
    lost = [*GOOD_CLEAN[:2], (2, "map_lost", None), *GOOD_CLEAN[2:], (7, "tick", None), (8, "map_lost", None)]

    assert play(*lost, *statuses((10, "cleaning"), (12, "docked")), (13, "tick", None))[2:] == [
        (10,),
        (12, "finished", None),
    ]


@pytest.mark.parametrize("status", ["cleaning", "paused", "returning"])
def test_a_run_still_going_after_a_restart_is_the_same_run(status):
    steps = [(50, "status", status), *statuses((51, "cleaning"), (55, "docked"))]

    assert play(*steps, (56, "tick", None), last_seen=40 * MINUTE, silent=(0, 50)) == [(55, "finished", None)]


@pytest.mark.parametrize("status", ["docked", "idle"])
def test_a_run_that_ended_during_a_restart_ends_at_the_last_stored_moment(status):
    steps = [(50, "status", status), (50.9, "tick", None)]
    missed = (40, "error", "Ikvot did not see the run end")
    restart = {"last_seen": 40 * MINUTE, "silent": (0, 50)}

    assert play(*steps, **restart) == []
    assert play(*steps, (51, "tick", None), **restart) == [missed]
    assert play(*steps, *statuses((60, "cleaning")), **restart) == [missed, (60,)]


def test_a_run_that_ended_during_a_short_restart_is_whole():
    assert play((45, "status", "docked"), (46, "tick", None), last_seen=40 * MINUTE, silent=(0, 45)) == [
        (45, "finished", None)
    ]


def test_a_robot_heard_from_again_only_at_the_dock_did_not_finish_as_far_as_we_know():
    steps = [(0, "status", "cleaning"), (9, "tick", None), (30, "status", "docked"), (31, "tick", None)]

    assert play(*steps, silent=(10, 30)) == [(0,), (9, "error", "Ikvot did not see the run end")]


def test_cleaning_after_a_silence_longer_than_the_window_is_a_new_run():
    def after(minute: float) -> list[tuple]:
        return play((minute, "status", "cleaning"), last_seen=10 * MINUTE, silent=(0, minute))

    assert after(250) == []
    assert after(251) == [(10, "error", "Ikvot did not see the run end"), (251,)]


def test_a_recharge_over_a_restart_is_still_one_run():
    steps = [(50, "status", "docked"), (50.01, "battery", 25), (199, "battery", 80)]
    end = [*statuses((200, "cleaning"), (210, "docked")), (211, "tick", None)]

    assert play(*steps, *end, last_seen=40 * MINUTE, silent=(0, 50)) == [(210, "finished", None)]


def test_the_battery_goes_with_the_start_and_the_end():
    detector = RunDetector(WINDOW)
    detector.battery(95)
    started = detector.status(Status.CLEANING, 1_000)
    detector.battery(60)
    detector.status(Status.DOCKED, 2_000)
    detector.battery(70)

    assert started == [Started(1_000, 95)]
    assert detector.tick(62_000) == [Ended(2_000, Result.FINISHED, None, 60)]


def test_an_error_after_a_silence_is_the_reason_the_run_ended():
    steps = [*statuses((0, "cleaning"), (30, "error")), (30.1, "error_description", "Main brush jammed")]

    assert play(*steps, (61, "tick", None), silent=(10, 30)) == [(0,), (30, "error", "Main brush jammed")]


def test_a_stopped_robot_with_a_low_battery_is_not_recharging():
    steps = [(0, "battery", 10), *statuses((0, "cleaning"), (2, "idle"))]

    assert play(*steps, (3, "tick", None)) == [(0,), (2, "stopped", None)]


def test_with_no_resume_window_a_run_still_survives_a_pause_and_an_error_and_settles_for_a_minute():
    pause = [(0, "battery", 10), *statuses((0, "cleaning"), (2, "paused"), (5, "cleaning"), (6, "docked"))]
    error = statuses((0, "cleaning"), (2, "error"), (20, "cleaning"))

    assert play(*pause, (6.9, "tick", None), silent=(3, 5), window=0) == [(0,)]
    assert play(*pause, (7, "tick", None), silent=(3, 5), window=0) == [(0,), (6, "finished", None)]
    assert play(*error, silent=(3, 20), window=0) == [(0,)]


def test_a_robot_paused_after_its_error_still_has_only_the_half_hour():
    paused = [*STUCK, *statuses((3, "paused"))]

    assert play(*paused, *statuses((31.9, "cleaning"))) == [(0,)]
    assert play(*paused, (32, "tick", None)) == [(0,), (2, "error", "Main brush jammed")]


def test_a_robot_on_its_way_home_after_an_error_is_waited_for():
    assert play(*STUCK, *statuses((3, "returning")), (40, "tick", None)) == [(0,)]


def test_the_message_of_an_error_that_cleared_does_not_replace_the_errors_own():
    steps = [*STUCK, *statuses((3, "paused")), (3.01, "error_description", "No error")]

    assert play(*steps, (32, "tick", None)) == [(0,), (2, "error", "Main brush jammed")]


def test_a_new_task_after_an_error_is_a_new_run():
    steps = [*STUCK, (10, "clean_asked", {"new_task": True}), *statuses((10.1, "cleaning"))]

    assert play(*steps) == [(0,), (2, "error", "Main brush jammed"), (10.1,)]


def test_a_new_task_does_not_resume_the_unfinished_one():
    steps = [*LOW, (7, "flag", "resumable"), (60, "clean_asked", {"new_task": True}), *statuses((60.1, "cleaning"))]

    assert play(*steps) == [(1,), (6, "stopped", None), (60.1,)]


@pytest.mark.parametrize("status", ["cleaning", "returning", "paused", "error", "docked", "idle"])
def test_a_run_left_behind_by_a_silence_longer_than_the_window_is_over(status):
    steps = [(0, "status", "cleaning"), (10, "tick", None), (300, "status", status), (301, "tick", None)]

    events = play(*steps, silent=(10.1, 300))
    assert events[:2] == [(0,), (10, "error", "Ikvot did not see the run end")]
    assert events[2:] == ([(300,)] if status == "cleaning" else [])


def test_a_station_error_does_not_replace_the_error_that_brought_the_robot_home():
    steps = [*STUCK, *statuses((4, "docked"), (4.5, "error")), (4.6, "error_description", "Dust bin missing")]

    assert play(*steps, (5, "tick", None)) == [(0,), (4, "error", "Main brush jammed")]


def test_a_map_lost_on_the_dock_does_not_spoil_the_run():
    assert play(*GOOD_CLEAN, (6.5, "map_lost", None), (7, "tick", None)) == [(1,), (6, "finished", None)]


def test_a_clock_set_back_does_not_keep_the_run_open():
    steps = [(100, "status", "cleaning"), (110, "status", "docked"), (50, "tick", None), (50.9, "tick", None)]

    assert play(*steps) == [(100,)]
    assert play(*steps, (51, "tick", None)) == [(100,), (110, "finished", None)]


def test_the_status_is_in_doubt_after_a_silence_until_it_comes_again_or_maps_come_for_half_a_minute():
    detector = RunDetector(WINDOW)
    assert not detector.knows_status(0)

    detector.status(Status.CLEANING, 0)
    assert detector.knows_status(5 * MINUTE)
    assert not detector.knows_status(5 * MINUTE + 1)
    assert not detector.knows_status(5.5 * MINUTE)
    assert detector.knows_status(5.5 * MINUTE + 1)

    detector.status(Status.CLEANING, 6 * MINUTE)
    assert detector.knows_status(6 * MINUTE)
    assert not detector.knows_status(12 * MINUTE)


def test_one_map_between_two_silences_does_not_end_the_doubt():
    detector = RunDetector(WINDOW)
    detector.status(Status.CLEANING, 0)

    assert not detector.knows_status(60 * MINUTE)
    assert not detector.knows_status(120 * MINUTE)


def test_a_recharging_robot_out_of_sight_may_have_cleaned_the_rest():
    steps = [*LOW, (90, "tick", None), (100, "status", "docked"), (246, "tick", None)]

    assert play(*steps, silent=(90.1, 100)) == [(1,), (6, "error", "Ikvot did not see the run end")]


def test_a_recharge_whose_time_runs_out_in_a_silence_has_an_unknown_end():
    assert play(*LOW, (90, "tick", None), (246, "tick", None), silent=(90.1, 250)) == [
        (1,),
        (6, "error", "Ikvot did not see the run end"),
    ]


@pytest.mark.parametrize("status", ["cleaning", "returning"])
def test_a_recharging_robot_that_goes_on_out_of_sight_is_still_one_run(status):
    steps = [*LOW, *statuses((100, status)), (105, "battery", 80), *statuses((110, "docked"))]

    assert play(*steps, (111, "tick", None), silent=(7, 100)) == [(1,), (110, "finished", None)]


@pytest.mark.parametrize("status", ["paused", "returning", "moving"])
def test_a_new_task_for_a_robot_that_was_not_done_ends_the_run_there(status):
    steps = [(0, "status", "cleaning"), (5, "status", status), (20, "clean_asked", {"new_task": True})]
    ended = {"paused": (5, "stopped", None), "returning": (5, "finished", None), "moving": (20.1, "finished", None)}

    assert play(*steps, *statuses((20.1, "cleaning"))) == [(0,), ended[status], (20.1,)]


def test_a_new_task_for_a_robot_that_is_cleaning_changes_nothing():
    steps = [(0, "status", "cleaning"), (5, "clean_asked", {"new_task": True})]

    assert play(*steps, *statuses((6, "paused"), (7, "cleaning"))) == [(0,)]


def test_a_plain_start_after_a_pause_goes_on_with_the_run():
    steps = [*statuses((0, "cleaning"), (5, "paused")), (20, "clean_asked", None), *statuses((20.1, "cleaning"))]

    assert play(*steps) == [(0,)]
