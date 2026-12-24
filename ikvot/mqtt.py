"""The connection to the broker. The recorder does the rest."""

import logging
import time
from collections.abc import Callable
from queue import Empty, SimpleQueue

from paho.mqtt.client import Client
from paho.mqtt.enums import CallbackAPIVersion

from ikvot.config import ConfigError, MqttConfig
from ikvot.recorder import Recorder

log = logging.getLogger(__name__)


def record(config: MqttConfig, recorder: Recorder, stopped: Callable[[], bool]) -> None:
    """Feed the recorder until `stopped()`. A lost connection is retried for as long as it takes.

    Raises ConfigError when the CA file can't be used.
    """
    # paho calls back in its own thread. The queue keeps the recorder and its database in this one.
    messages: SimpleQueue[tuple[str, bytes, int]] = SimpleQueue()
    client = _client(config, recorder.topics)
    client.on_message = lambda client, userdata, message: messages.put((message.topic, message.payload, _now()))
    client.connect_async(config.host, config.port)
    client.loop_start()

    try:
        while not stopped():
            try:
                topic, payload, now = messages.get(timeout=1)
                recorder.on_message(topic, payload, now)
            except Empty:
                now = _now()

            recorder.tick(now)
    finally:
        client.disconnect()
        client.loop_stop()


def _client(config: MqttConfig, topics: list[str]) -> Client:
    broker = f"{config.host}:{config.port} as {config.username or 'anonymous'}"

    def on_connect(client: Client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.error("%s: refused, %s", broker, reason_code)

            return

        log.info("%s: connected", broker)
        client.subscribe([(topic, 0) for topic in topics])

    def on_subscribe(client: Client, userdata, message_id, reason_codes, properties) -> None:
        refused = [topic for topic, code in zip(topics, reason_codes, strict=False) if code.is_failure]
        if refused:
            log.error("%s: may not read %s", broker, ", ".join(refused))

    def on_disconnect(client: Client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("%s: disconnected, %s", broker, reason_code)

    client = Client(CallbackAPIVersion.VERSION2)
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
