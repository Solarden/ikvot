import logging
import traceback
from pathlib import Path

import pytest

from ikvot.config import ConfigError, load_config

MARKER = "marker-pass-7781"
EXAMPLE = Path(__file__).parent.parent / "ikvot.example.toml"
MINIMAL = '[mqtt]\nhost = "broker.test"\nidentifier = "robot"\n{mqtt}\n[store]\npath = "ikvot.sqlite"\n'
WITH_FILE = 'username = "u"\npassword_file = "secret"'


def write(tmp_path: Path, mqtt: str = "") -> Path:
    path = tmp_path / "ikvot.toml"
    path.write_text(MINIMAL.format(mqtt=mqtt))

    return path


def test_a_minimal_config_gets_the_defaults(tmp_path):
    config = load_config(write(tmp_path), {})

    mqtt = config.mqtt
    assert (mqtt.host, mqtt.port, mqtt.tls, mqtt.ca_file) == ("broker.test", 1883, False, None)
    assert (mqtt.username, mqtt.password) == ("", "")
    assert (mqtt.topic_prefix, mqtt.identifier) == ("valetudo", "robot")
    assert config.store_path == tmp_path / "ikvot.sqlite"
    assert (config.resume_window, config.cleaning_width) == (14_400, 25)
    assert config.discovery_prefix == "homeassistant"


def test_tls_moves_the_default_port(tmp_path):
    assert load_config(write(tmp_path, "tls = true"), {}).mqtt.port == 8883
    assert load_config(write(tmp_path, "tls = true\nport = 1234"), {}).mqtt.port == 1234


@pytest.mark.parametrize(
    ("value", "expected"),
    [("ca.pem", "{tmp}/ca.pem"), ("/etc/ca.pem", "/etc/ca.pem"), ("~/ca.pem", "/home/someone/ca.pem")],
)
def test_a_path_starts_at_the_config_folder_unless_it_is_absolute(tmp_path, monkeypatch, value, expected):
    monkeypatch.setenv("HOME", "/home/someone")

    config = load_config(write(tmp_path, f'tls = true\nca_file = "{value}"'), {})

    assert config.mqtt.ca_file == Path(expected.format(tmp=tmp_path))


@pytest.mark.parametrize(
    ("content", "password"),
    [
        (f"{MARKER}\n", MARKER),
        (f"{MARKER}\r\n", MARKER),
        (MARKER, MARKER),
        (f" {MARKER} \n", f" {MARKER} "),
        (f"{MARKER}\n\n", f"{MARKER}\n"),
    ],
)
def test_the_password_file_loses_one_trailing_newline_and_nothing_else(tmp_path, content, password):
    (tmp_path / "secret").write_bytes(content.encode())

    config = load_config(write(tmp_path, WITH_FILE), {})

    assert config.mqtt.password == password


def test_the_password_can_come_from_the_environment(tmp_path):
    config = load_config(write(tmp_path, 'username = "u"'), {"IKVOT_MQTT_PASSWORD": MARKER})

    assert config.mqtt.password == MARKER


def test_the_password_is_in_no_repr_or_log_line(tmp_path, caplog):
    config = load_config(write(tmp_path, 'username = "u"'), {"IKVOT_MQTT_PASSWORD": MARKER})

    with caplog.at_level(logging.DEBUG):
        logging.getLogger("test").debug("%s %r", config, config.mqtt)

    assert "broker.test" in caplog.text
    assert MARKER not in caplog.text


@pytest.mark.parametrize(
    ("mqtt", "secret", "environ", "message"),
    [
        (f'password = "{MARKER}"', None, {}, "mqtt.password: put the password in mqtt.password_file"),
        (f'username = "u"\npassword_file = "{MARKER}"', None, {}, "mqtt.password_file: No such file or directory"),
        (WITH_FILE, MARKER.encode() + b"\xff", {}, "mqtt.password_file: not UTF-8"),
        (WITH_FILE, b"\n", {}, "mqtt.password_file: the file is empty"),
        (WITH_FILE, MARKER.encode(), {"IKVOT_MQTT_PASSWORD": MARKER}, "mqtt.password_file: IKVOT_MQTT_PASSWORD is set"),
        ('password_file = "secret"', MARKER.encode(), {}, "mqtt.username: required with a password"),
    ],
)
def test_a_password_error_names_the_key_and_never_the_value(tmp_path, mqtt, secret, environ, message):
    if secret is not None:
        (tmp_path / "secret").write_bytes(secret)

    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, mqtt), environ)

    assert str(caught.value).startswith(message)
    shown = "".join(traceback.format_exception(caught.value))
    assert MARKER not in shown
    assert "0xff" not in shown


@pytest.mark.parametrize(
    ("mqtt", "message"),
    [
        ("port = true", "mqtt.port: must be a whole number"),
        ('port = "1883"', "mqtt.port: must be a whole number"),
        ("port = 0", "mqtt.port: must be between 1 and 65535"),
        ("port = 65536", "mqtt.port: must be between 1 and 65535"),
        ('tls = "yes"', "mqtt.tls: must be true or false"),
        ("username = 1", "mqtt.username: must be a string"),
        ('usrname = "u"', "mqtt.usrname: unknown key"),
        ('ca_file = "ca.pem"', "mqtt.ca_file: set, but mqtt.tls is off"),
        ('topic_prefix = "#"', "mqtt.topic_prefix: must be a plain topic name"),
        ('topic_prefix = "a/+"', "mqtt.topic_prefix: must be a plain topic name"),
        ('topic_prefix = ""', "mqtt.topic_prefix: must be a plain topic name"),
    ],
)
def test_a_bad_mqtt_value_is_refused_by_its_key(tmp_path, mqtt, message):
    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, mqtt), {})

    assert str(caught.value).startswith(message)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "mqtt.host: required"),
        ('[mqtt]\nhost = "h"', "mqtt.identifier: required"),
        ('[mqtt]\nhost = "h"\nidentifier = "+"', "mqtt.identifier: must be a plain topic name"),
        ('[mqtt]\nhost = "h"\nidentifier = "r"', "store.path: required"),
        ("mqtt = 1", "mqtt: must be a section"),
        ("[mqqt]", "mqqt: unknown section"),
        (MINIMAL.format(mqtt="") + "[recorder]\nresume_window = -1", "recorder.resume_window: must not be negative"),
    ],
)
def test_a_missing_or_unknown_part_is_named(tmp_path, text, message):
    path = tmp_path / "ikvot.toml"
    path.write_text(text)

    with pytest.raises(ConfigError) as caught:
        load_config(path, {})

    assert str(caught.value).startswith(message)


@pytest.mark.parametrize(
    ("content", "message"),
    [(None, "No such file"), (b"[mqtt", "not valid TOML"), (b"\xff", "not valid TOML")],
)
def test_an_unreadable_config_file_is_a_config_error(tmp_path, content, message):
    path = tmp_path / "ikvot.toml"
    if content is not None:
        path.write_bytes(content)

    with pytest.raises(ConfigError, match=message):
        load_config(path, {})


def test_the_example_needs_only_the_identifier_filled_in(tmp_path):
    with pytest.raises(ConfigError, match="mqtt.identifier: required"):
        load_config(EXAMPLE, {})

    path = tmp_path / "ikvot.toml"
    path.write_text(EXAMPLE.read_text().replace('identifier = ""', 'identifier = "robot"'))

    assert load_config(path, {}).mqtt.host == "localhost"


def test_the_resume_window_and_the_cleaning_width_can_be_set(tmp_path):
    path = write(tmp_path)
    path.write_text(path.read_text() + "[recorder]\nresume_window = 0\n[coverage]\ncleaning_width = 100")

    config = load_config(path, {})

    assert (config.resume_window, config.cleaning_width) == (0, 100)


@pytest.mark.parametrize("width", [4, 101])
def test_a_cleaning_width_no_robot_has_is_refused(tmp_path, width):
    path = write(tmp_path)
    path.write_text(path.read_text() + f"[coverage]\ncleaning_width = {width}")

    with pytest.raises(ConfigError, match="coverage.cleaning_width: must be between 5 and 100"):
        load_config(path, {})


def test_the_discovery_prefix_can_be_set_and_is_a_plain_topic(tmp_path):
    path = write(tmp_path)
    good = path.read_text()
    path.write_text(good + '[home_assistant]\ndiscovery_prefix = "ha/discovery"')
    assert load_config(path, {}).discovery_prefix == "ha/discovery"

    path.write_text(good + '[home_assistant]\ndiscovery_prefix = "ha/#"')
    with pytest.raises(ConfigError, match="home_assistant.discovery_prefix: must be a plain topic name"):
        load_config(path, {})
