import signal
import sys

import pytest

from ikvot import __main__ as main_module
from ikvot.store import Store


@pytest.fixture
def run(monkeypatch, tmp_path):
    path = tmp_path / "ikvot.toml"

    def run(text: str) -> int:
        path.write_text(text)
        monkeypatch.setattr(sys, "argv", ["ikvot", "record", "--config", str(path)])
        # The real handlers would stay in place for the rest of the test run.
        monkeypatch.setattr(signal, "signal", lambda *_: None)

        return main_module.main()

    return run


GOOD = (
    '[mqtt]\nhost = "h"\nidentifier = "robot"\n[store]\npath = "ikvot.sqlite"\n'
    "[recorder]\nresume_window = 60\n[coverage]\ncleaning_width = 30\n[home_assistant]\ndiscovery_prefix = \"ha\"\n"
)


def test_a_recorder_is_started_from_the_config_and_the_store_closed_after_it(run, monkeypatch):
    seen = []

    def record(config, recorder, sensors, stopped):
        settings = recorder._detector._resume_window, recorder._cleaning_width
        seen.append((config.host, recorder.topics[0], settings, sensors._setup_topic, stopped()))

    closed = []
    monkeypatch.setattr(main_module, "record", record)
    monkeypatch.setattr(Store, "close", lambda store: closed.append(True))

    assert run(GOOD) == 0
    assert seen == [("h", "valetudo/robot/MapData/map-data", (60_000, 30), "ha/device/ikvot_robot/config", False)]
    assert closed == [True]


def test_a_ca_file_that_is_not_there_ends_with_one_line(run, capsys):
    assert run(GOOD.replace("[store]", 'tls = true\nca_file = "authority"\n[store]')) == 2
    assert capsys.readouterr().err == "ikvot: mqtt.ca_file: No such file or directory\n"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "ikvot: mqtt.host: required"),
        (GOOD.replace("ikvot.sqlite", "missing/ikvot.sqlite"), "No such file or directory"),
        (GOOD.replace("ikvot.sqlite", "ikvot.toml"), "file is not a database"),
    ],
)
def test_a_start_that_cannot_work_ends_with_one_line(run, capsys, text, message):
    assert run(text) == 2

    error = capsys.readouterr().err
    assert message in error
    assert error.count("\n") == 1
