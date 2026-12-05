# Ikvot

A cleaning journal for robot vacuums running [Valetudo](https://valetudo.cloud).

Ikvot records every cleaning run with its path and map, works out how much of each room the robot
covered, and points out the spots it keeps missing. It shows the history on its own web page, as
Home Assistant sensors through MQTT discovery, and as a Lovelace card.

## Status

Pre-alpha. There is nothing to install yet: this repository holds the project skeleton, and the
recorder comes next.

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
