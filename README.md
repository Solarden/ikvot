# Ikvot

A cleaning journal for robot vacuums running [Valetudo](https://valetudo.cloud).

Ikvot records every cleaning run with its path and map, works out how much of each room the robot
covered, and points out the spots it keeps missing. It shows the history on its own web page, as
Home Assistant sensors through MQTT discovery, and as a Lovelace card.

## Status

Pre-alpha. The recorder works: it stores every run in a SQLite file and gives Home Assistant its sensors. The web
page and the card are not there yet, and the database format can still change.

## Recording runs

Ikvot listens to what Valetudo publishes over MQTT and sends nothing to the robot. You need a broker that
Valetudo is connected to, and [uv](https://docs.astral.sh/uv/).

```sh
cp ikvot.example.toml ikvot.toml    # then fill in the broker and the robot's identifier
uv run python -m ikvot record --config ikvot.toml
```

- **The database holds your floor plan** and where the robot went, in the file named by `store.path`. Ikvot
  creates it readable for your user only, and leaves the rights of a file that is already there. Keep it, and its
  backups, somewhere private.
- **The broker user** needs read access to `<topic_prefix>/#`, and for the sensors write access to `ikvot/#` and
  `homeassistant/device/+/config`. Nothing else.
- **The password** goes into a file of its own (`mqtt.password_file`) or into `IKVOT_MQTT_PASSWORD`, never into
  `ikvot.toml`.
- **One Ikvot per robot.** The broker keeps throwing out two of them in turn, the log fills with `disconnected`, and
  both miss parts of the run.

How a run ends up in the database:

| What happens | What is stored |
|---|---|
| The robot cleans and docks | one run, `finished`, about a minute after docking |
| It docks with 30% battery or less, or with an unfinished task, and goes on within `recorder.resume_window` (4 hours) | still one run |
| It is sent to rooms or zones while it is paused, on its way home or waiting on the dock | a new run |
| It is paused and sent home, stopped, or sent home over MQTT (Home Assistant does that) | `stopped` |
| It gets stuck and goes on within half an hour, unless you send it to rooms or zones | still one run |
| It gets stuck and stays there, or is brought home | `error`, with the robot's message |
| It loses its map | `error`, `map lost` |
| Ikvot hears nothing for more than 5 minutes and finds the robot docked, also after a recharge | `error`, since a part of the path may be missing |

A robot sent home from Valetudo's own page or with its button looks the same as one that has finished, so that run
is stored as `finished`.

Dreame robots send their path in several lines. Ikvot follows it only roughly, and nobody has tested it.

## Sensors in Home Assistant

They appear on their own under a device named Ikvot, as long as Home Assistant uses the same broker and has MQTT
discovery on, which is its default.

| Sensor | Value |
|---|---|
| `sensor.ikvot_<room>_last_cleaned` | when the last finished run that cleaned the room ended |
| `sensor.ikvot_<room>_coverage` | how much of the room that run covered, in % |
| `sensor.ikvot_<room>_missed_area` | the floor it skipped, in m² |
| `sensor.ikvot_<room>_runs_30d` | how many finished runs cleaned the room in the last 30 days |
| `sensor.ikvot_last_run_coverage` | the same as the room's coverage, over all rooms of the last run |
| `sensor.ikvot_last_run_result` | `finished`, `stopped` or `error` |

Floor that no run of the last 90 days has reached, such as under a low sofa, counts neither as covered nor as missed.
The first run of a room therefore always shows 100%. The numbers mean something from the second run on.

A room you rename in Valetudo keeps its sensors and gets the new name. A room you remove or merge loses them. The
sensors are unavailable while Ikvot is not running.

## Development

Needs [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run pytest -q
uv run ruff check .
pre-commit install    # secret scan, lint, and no commits straight to main
```

## License

[AGPL-3.0-or-later](LICENSE). Copyright (C) 2026 Pawel Chraczynski. See [LICENSING.md](LICENSING.md).

Ikvot is an independent project and is not affiliated with Valetudo.
