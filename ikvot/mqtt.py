"""The connection to the broker. The recorder and the sensors do the rest."""

import logging
import time
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from queue import Empty, SimpleQueue

from paho.mqtt.client import Client, MQTTMessage
from paho.mqtt.enums import CallbackAPIVersion

from ikvot.config import ConfigError, MqttConfig
from ikvot.home_assistant import Sensors
from ikvot.recorder import Recorder

log = logging.getLogger(__name__)


def record(config: MqttConfig, recorder: Recorder, sensors: Sensors, stopped: Callable[[], bool]) -> None:
    """Feed the recorder and publish the sensors until `stopped()`. A lost connection is retried without end.

    Raises ConfigError when the CA file can't be used.
    """
    # paho calls back in its own thread. The queue keeps the recorder and its database in this one.
    events: SimpleQueue[tuple[int, Callable[[], None]]] = SimpleQueue()
    client = _client(config, sensors.id, recorder.topics, lambda: events.put((_now(), sensors.connected)))
    client.will_set(sensors.availability_topic, "offline", qos=1, retain=True)

    def on_message(client: Client, userdata, message: MQTTMessage) -> None:
        now = _now()
        events.put((now, partial(recorder.on_message, message.topic, message.payload, now)))

    client.on_message = on_message
    client.connect_async(config.host, config.port)
    client.loop_start()

    try:
        while not stopped():
            try:
                now, handle = events.get(timeout=1)
                handle()
            except Empty:
                now = _now()

            recorder.tick(now)
            sensors.tick(now, partial(client.publish, qos=1, retain=True))
    finally:
        _say_goodbye(client, sensors.availability_topic)
        client.disconnect()
        client.loop_stop()


def _say_goodbye(client: Client, availability_topic: str) -> None:
    # The broker sends the last will only when the connection breaks, not after an orderly disconnect.
    if client.is_connected():
        with suppress(RuntimeError, ValueError):
            client.publish(availability_topic, "offline", qos=1, retain=True).wait_for_publish(timeout=2)


def _client(config: MqttConfig, client_id: str, topics: list[str], connected: Callable[[], None]) -> Client:
    broker = f"{config.host}:{config.port} as {config.username or 'anonymous'}"

    def on_connect(client: Client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.error("%s: refused, %s", broker, reason_code)

            return

        log.info("%s: connected", broker)
        client.subscribe([(topic, 0) for topic in topics])
        connected()

    def on_subscribe(client: Client, userdata, message_id, reason_codes, properties) -> None:
        refused = [topic for topic, code in zip(topics, reason_codes, strict=False) if code.is_failure]
        if refused:
            log.error("%s: may not read %s", broker, ", ".join(refused))

    def on_disconnect(client: Client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("%s: disconnected, %s", broker, reason_code)

    # The broker drops the old connection when one with the same id comes. Under another id the old one would live on
    # for a minute or two, and then its last will would say `offline` about a working Ikvot.
    client = Client(CallbackAPIVersion.VERSION2, client_id)
    client.on_connect = on_connect
    client.on_connect_fail = lambda client, userdata: log.warning("%s: can't connect, trying again", broker)
    client.on_subscribe = on_subscribe
    client.on_disconnect = on_disconnect
    if config.username:
        client.username_pw_set(config.username, config.password or None)

    if config.tls:
        try:
            client.tls_set(ca_certs=str(config.ca_file) if config.ca_file else None)
        except OSError as error:
            raise ConfigError(f"mqtt.ca_file: {error.strerror}") from None

    return client


def _now() -> int:
    return time.time_ns() // 1_000_000
