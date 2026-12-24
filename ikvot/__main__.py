"""`python -m ikvot record --config ikvot.toml`"""

import argparse
import logging
import signal
import sqlite3
import sys
import threading
from pathlib import Path

from ikvot.config import ConfigError, load_config
from ikvot.home_assistant import Sensors
from ikvot.mqtt import record
from ikvot.recorder import Recorder
from ikvot.store import Store, StoreError


def main() -> int:
    parser = argparse.ArgumentParser(prog="ikvot", description="A cleaning journal for Valetudo robot vacuums.")
    commands = parser.add_subparsers(dest="command", required=True)
    record_command = commands.add_parser("record", help="watch the robot and store its runs")
    record_command.add_argument("--config", type=Path, default=Path("ikvot.toml"))
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    stop = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: stop.set())

    try:
        config = load_config(arguments.config)
        store = Store(config.store_path)
    except (ConfigError, StoreError, OSError, sqlite3.Error) as error:
        print(f"ikvot: {error}", file=sys.stderr)

        return 2

    try:
        base_topic = f"{config.mqtt.topic_prefix}/{config.mqtt.identifier}"
        recorder = Recorder(store, base_topic, config.resume_window * 1000, config.cleaning_width)
        sensors = Sensors(store, recorder, config.mqtt.identifier, config.discovery_prefix)
        record(config.mqtt, recorder, sensors, stop.is_set)
    except ConfigError as error:
        print(f"ikvot: {error}", file=sys.stderr)

        return 2
    finally:
        store.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
