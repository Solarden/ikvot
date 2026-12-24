"""The client against a stand-in for paho's network side. The real connection needs a broker."""

import logging
from types import SimpleNamespace

import pytest
from paho.mqtt.client import Client

from ikvot import mqtt
from ikvot.config import MqttConfig

MARKER = "marker-pass-7781"


def config(**changes) -> MqttConfig:
    values = {
        "host": "broker.test",
        "port": 1883,
        "tls": False,
        "ca_file": None,
        "username": "u",
        "password": MARKER,
        "topic_prefix": "valetudo",
        "identifier": "robot",
    }

    return MqttConfig(**values | changes)


class FakeSensors:
    id = "ikvot_robot"
    availability_topic = "ikvot/availability"

    def __init__(self):
        self.calls = []

    def connected(self):
        self.calls.append("connected")

    def tick(self, now, publish):
        self.calls.append(now)


class FakeRecorder:
    topics = ["a", "b/+"]

    def __init__(self):
        self.calls = []

    def on_message(self, topic, payload, now):
        self.calls.append(("message", topic, payload, now))

    def tick(self, now):
        self.calls.append(("tick", now))


@pytest.fixture
def network(monkeypatch):
    """Records what the client asks of the network, and connects and delivers two messages once its loop starts."""
    calls = []

    def loop_start(client):
        calls.append("loop_start")
        client.on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        for topic in ("a", "b/c"):
            client.on_message(client, None, SimpleNamespace(topic=topic, payload=b"x"))

    monkeypatch.setattr(Client, "connect_async", lambda client, host, port: calls.append((host, port)))
    monkeypatch.setattr(Client, "loop_start", loop_start)
    monkeypatch.setattr(Client, "subscribe", lambda client, topics: calls.append("subscribe"))
    monkeypatch.setattr(Client, "disconnect", lambda client: calls.append("disconnect"))
    monkeypatch.setattr(Client, "loop_stop", lambda client: calls.append("loop_stop"))

    return calls


def test_messages_reach_the_recorder_with_a_tick_after_each(network, monkeypatch):
    clock = iter([50, 100, 200])
    monkeypatch.setattr(mqtt, "_now", lambda: next(clock))
    recorder, sensors = FakeRecorder(), FakeSensors()

    mqtt.record(config(), recorder, sensors, stopped=lambda: len(recorder.calls) == 5)

    assert sensors.calls == ["connected", 50, 100, 200]
    assert recorder.calls == [
        ("tick", 50),
        ("message", "a", b"x", 100),
        ("tick", 100),
        ("message", "b/c", b"x", 200),
        ("tick", 200),
    ]
    assert network == [("broker.test", 1883), "loop_start", "subscribe", "disconnect", "loop_stop"]


@pytest.mark.parametrize("connected", [True, False])
def test_home_assistant_hears_when_ikvot_goes_away(network, monkeypatch, connected):
    published = []

    def publish(client, topic, payload, qos, retain):
        published.append((topic, payload, qos, retain))

        return SimpleNamespace(wait_for_publish=lambda timeout: None)

    monkeypatch.setattr(Client, "publish", publish)
    monkeypatch.setattr(Client, "will_set", lambda client, *will, **options: published.append((*will, options)))
    monkeypatch.setattr(Client, "is_connected", lambda client: connected)
    sensors = FakeSensors()
    sensors.tick = lambda now, publish: publish("ikvot/state", "{}")

    mqtt.record(config(), FakeRecorder(), sensors, stopped=lambda: len(published) == 2)

    will = ("ikvot/availability", "offline", {"qos": 1, "retain": True})
    goodbye = [("ikvot/availability", "offline", 1, True)] if connected else []

    assert published == [will, ("ikvot/state", "{}", 1, True), *goodbye]


def test_every_connection_has_the_same_client_id(network, monkeypatch):
    ids = []
    monkeypatch.setattr(Client, "connect_async", lambda client, host, port: ids.append(client._client_id))

    for _ in range(2):
        mqtt.record(config(), FakeRecorder(), FakeSensors(), stopped=lambda: True)

    assert ids == [b"ikvot_robot", b"ikvot_robot"]


def test_the_connection_is_closed_when_the_recorder_fails(network):
    recorder = FakeRecorder()
    recorder.tick = lambda now: 1 / 0

    with pytest.raises(ZeroDivisionError):
        mqtt.record(config(), recorder, FakeSensors(), stopped=lambda: False)

    assert network[-2:] == ["disconnect", "loop_stop"]


@pytest.mark.parametrize(("failure", "subscribed"), [(False, [[("a", 0), ("b/+", 0)], "connected"]), (True, [])])
def test_every_connection_subscribes_again_unless_it_was_refused(monkeypatch, caplog, failure, subscribed):
    calls = []
    monkeypatch.setattr(Client, "subscribe", lambda client, topics: calls.append(topics))
    client = mqtt._client(config(), "id", ["a", "b/+"], lambda: calls.append("connected"))

    with caplog.at_level(logging.DEBUG):
        client.on_connect(client, None, None, SimpleNamespace(is_failure=failure), None)
        client.on_connect_fail(client, None)
        client.on_disconnect(client, None, None, SimpleNamespace(is_failure=True), None)

    assert calls == subscribed
    assert "broker.test:1883 as u" in caplog.text
    assert MARKER not in caplog.text


def test_a_topic_the_broker_refuses_is_logged(caplog):
    client = mqtt._client(config(), "id", ["a", "b/+"], lambda: None)
    granted, refused = SimpleNamespace(is_failure=False), SimpleNamespace(is_failure=True)

    client.on_subscribe(client, None, 1, [granted, granted], None)
    assert caplog.messages == []

    client.on_subscribe(client, None, 1, [granted, refused], None)

    assert caplog.messages == ["broker.test:1883 as u: may not read b/+"]


def test_the_login_and_tls_come_from_the_config(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(Client, "username_pw_set", lambda client, name, password: calls.append((name, password)))
    monkeypatch.setattr(Client, "tls_set", lambda client, ca_certs: calls.append(ca_certs))

    mqtt._client(config(username="", password=""), "id", [], lambda: None)
    assert calls == []

    mqtt._client(config(tls=True), "id", [], lambda: None)
    mqtt._client(config(tls=True, ca_file=tmp_path / "ca"), "id", [], lambda: None)

    assert calls == [("u", MARKER), None, ("u", MARKER), str(tmp_path / "ca")]
