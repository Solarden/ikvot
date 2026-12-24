"""The config file, `ikvot.toml`, and the broker password that is kept out of it."""

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

PASSWORD_VARIABLE = "IKVOT_MQTT_PASSWORD"

_KEYS = {
    "mqtt": {
        "host": str,
        "port": int,
        "tls": bool,
        "ca_file": str,
        "username": str,
        "password_file": str,
        "topic_prefix": str,
        "identifier": str,
    },
    "store": {"path": str},
    "recorder": {"resume_window": int},
    "coverage": {"cleaning_width": int},
    "home_assistant": {"discovery_prefix": str},
}
_TYPE_NAMES = {str: "a string", int: "a whole number", bool: "true or false"}


class ConfigError(Exception):
    """A config Ikvot can't start with. The message names the key and never repeats its value."""


@dataclass(frozen=True, slots=True)
class MqttConfig:
    host: str
    port: int
    tls: bool
    ca_file: Path | None
    username: str
    password: str = field(repr=False)
    topic_prefix: str
    identifier: str


@dataclass(frozen=True, slots=True)
class Config:
    mqtt: MqttConfig
    store_path: Path
    resume_window: int  # seconds
    cleaning_width: int  # cm
    discovery_prefix: str


def load_config(path: Path, environ: Mapping[str, str] = os.environ) -> Config:
    """Read and check the config. Relative paths in it start at the config file's own folder."""
    raw = _read_toml(path)
    _check_keys(raw)
    mqtt, store = raw.get("mqtt", {}), raw.get("store", {})
    tls = mqtt.get("tls", False)
    ca_file = mqtt.get("ca_file", "")
    if ca_file and not tls:
        raise ConfigError("mqtt.ca_file: set, but mqtt.tls is off")

    username = mqtt.get("username", "")
    password = _password(mqtt.get("password_file", ""), path.parent, environ)
    if password and not username:
        raise ConfigError("mqtt.username: required with a password")

    return Config(
        mqtt=MqttConfig(
            host=_required(mqtt, "mqtt", "host"),
            port=_port(mqtt.get("port", 8883 if tls else 1883)),
            tls=tls,
            ca_file=_resolve(path.parent, ca_file) if ca_file else None,
            username=username,
            password=password,
            topic_prefix=_topic(mqtt.get("topic_prefix", "valetudo"), "mqtt.topic_prefix"),
            identifier=_topic(_required(mqtt, "mqtt", "identifier"), "mqtt.identifier"),
        ),
        store_path=_resolve(path.parent, _required(store, "store", "path")),
        resume_window=_resume_window(raw.get("recorder", {}).get("resume_window", 4 * 60 * 60)),
        cleaning_width=_cleaning_width(raw.get("coverage", {}).get("cleaning_width", 25)),
        discovery_prefix=_topic(
            raw.get("home_assistant", {}).get("discovery_prefix", "homeassistant"), "home_assistant.discovery_prefix"
        ),
    )


def _read_toml(path: Path) -> dict:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror}") from None
    except ValueError as error:
        raise ConfigError(f"{path}: not valid TOML: {error}") from None


def _check_keys(raw: dict) -> None:
    for section, table in raw.items():
        if section not in _KEYS:
            raise ConfigError(f"{section}: unknown section")

        if type(table) is not dict:
            raise ConfigError(f"{section}: must be a section, [{section}]")

        for key, value in table.items():
            _check_key(section, key, value)


def _check_key(section: str, key: str, value: object) -> None:
    name = f"{section}.{key}"
    if name == "mqtt.password":
        raise ConfigError(f"{name}: put the password in mqtt.password_file or in {PASSWORD_VARIABLE}")

    kind = _KEYS[section].get(key)
    if kind is None:
        raise ConfigError(f"{name}: unknown key")

    # `isinstance(True, int)` holds, so it would let `port = true` through.
    if type(value) is not kind:
        raise ConfigError(f"{name}: must be {_TYPE_NAMES[kind]}")


def _password(password_file: str, folder: Path, environ: Mapping[str, str]) -> str:
    from_environment = environ.get(PASSWORD_VARIABLE, "")
    if not password_file:
        return from_environment

    if from_environment:
        raise ConfigError(f"mqtt.password_file: {PASSWORD_VARIABLE} is set too, use one of them")

    # `from None`: a decode error's text names a byte of the password, and a traceback would show it.
    try:
        password = _resolve(folder, password_file).read_text(encoding="utf-8").removesuffix("\n")
    except OSError as error:
        raise ConfigError(f"mqtt.password_file: {error.strerror}") from None
    except UnicodeDecodeError:
        raise ConfigError("mqtt.password_file: not UTF-8 text") from None

    if not password:
        raise ConfigError("mqtt.password_file: the file is empty")

    return password


def _required(table: dict, section: str, key: str) -> str:
    if not table.get(key):
        raise ConfigError(f"{section}.{key}: required")

    return table[key]


def _port(port: int) -> int:
    if not 1 <= port <= 65535:
        raise ConfigError("mqtt.port: must be between 1 and 65535")

    return port


def _resume_window(seconds: int) -> int:
    if seconds < 0:
        raise ConfigError("recorder.resume_window: must not be negative")

    return seconds


def _cleaning_width(width: int) -> int:
    if not 5 <= width <= 100:
        raise ConfigError("coverage.cleaning_width: must be between 5 and 100")

    return width


def _topic(value: str, name: str) -> str:
    # A wildcard would subscribe to every robot on the broker and mix their runs.
    if not value or any(char in value for char in "+#\0"):
        raise ConfigError(f"{name}: must be a plain topic name, without + or #")

    return value


def _resolve(folder: Path, value: str) -> Path:
    return folder / Path(value).expanduser()
