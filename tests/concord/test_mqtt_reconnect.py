"""MQTT connection handling in ``_setup_mqtt``: a broker that is unreachable
at startup, reconnects after a disconnect, and the retained state that is
republished on every successful connect (GitHub issue #3).
"""

import json
import logging
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from concord232 import main as main_mod
from concord232.mqtt_events import PanelMqttPublisher

LOGGER_NAME = "test.mqtt_reconnect"

ZONE_1 = {
    "partition_number": 1,
    "area_number": 0,
    "group_number": 13,
    "zone_number": 1,
    "zone_text": "FRONT DOOR",
    "zone_state": ["Normal"],
    "zone_type": "Hardwired",
}
ZONE_2 = {
    "partition_number": 1,
    "area_number": 0,
    "group_number": 10,
    "zone_number": 2,
    "zone_text": "GARAGE DOOR",
    "zone_state": ["Tripped"],
    "zone_type": "RF",
}
ARMING_CHANGE = {
    "user_number": 3,
    "user_info": "Regular user 3",
    "is_keyfob": False,
    "arming_level": "Off",
    "arming_level_code": 1,
    "at": "2026-11-29T12:00:00+00:00",
}


class FakeCtrl:
    """The slice of AlarmPanelInterface that ``_setup_mqtt`` touches."""

    def __init__(self) -> None:
        self.zones: dict[str, dict[str, Any]] = {}
        self.last_arming_changes: dict[int, dict[str, Any]] = {}
        self.handlers: dict[str, list[Any]] = {}

    def register_message_handler(self, name: str, handler: Any) -> None:
        self.handlers.setdefault(name, []).append(handler)


def _unreachable_client() -> MagicMock:
    """A paho client stand-in whose broker cannot be reached.

    A blocking ``connect`` would raise, as it did in issue #3; the fix must
    not call it at all.
    """
    client = MagicMock()
    client.connect.side_effect = OSError(113, "Host is unreachable")
    return client


def _setup(
    client: MagicMock,
    ctrl: Any,
    *,
    publish_zones: bool = True,
    publish_touchpad: bool = True,
    discovery_prefix: str = "homeassistant",
) -> None:
    mqtt_module = MagicMock()
    mqtt_module.Client.return_value = client
    with patch.object(main_mod, "mqtt", mqtt_module):
        main_mod._setup_mqtt(
            ctrl,
            host="broker.local",
            port=1883,
            username="user",
            password="secret",
            topic_prefix="concord232",
            client_id="concord232-test",
            publish_touchpad=publish_touchpad,
            publish_zones=publish_zones,
            discovery_prefix=discovery_prefix,
            tls=False,
            logger=logging.getLogger(LOGGER_NAME),
        )


def _published(client: MagicMock, topic: str) -> list[Any]:
    """Payloads published to ``topic``, decoded, in order."""
    return [
        json.loads(c.args[1])
        for c in client.publish.call_args_list
        if c.args[0] == topic
    ]


def _topics(client: MagicMock) -> list[str]:
    return [c.args[0] for c in client.publish.call_args_list]


def _records(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == LOGGER_NAME and r.levelno == level
    ]


def test_startup_with_broker_unreachable_then_reachable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    client = _unreachable_client()
    ctrl = FakeCtrl()

    _setup(client, ctrl)

    # Non-blocking connect, retried by paho's network thread.
    client.connect.assert_not_called()
    client.connect_async.assert_called_once_with("broker.local", 1883, 60)
    client.loop_start.assert_called_once_with()
    client.reconnect_delay_set.assert_called_once_with(min_delay=1, max_delay=60)
    # The last will is still set, before the connection is started.
    client.will_set.assert_called_once()
    will_args, will_kwargs = client.will_set.call_args
    assert will_args[0] == "concord232/status"
    assert json.loads(will_args[1])["state"] == "offline"
    assert will_kwargs == {"qos": 1, "retain": True}
    names = [c[0] for c in client.method_calls]
    assert names.index("will_set") < names.index("connect_async")
    assert names.index("connect_async") < names.index("loop_start")
    # Nothing is published before the broker accepts the connection.
    client.publish.assert_not_called()

    # The panel bootstraps while the broker is still unreachable.
    client.on_connect_fail(client, None)
    ctrl.zones["p1z1"] = dict(ZONE_1)
    ctrl.zones["p1z2"] = dict(ZONE_2)
    ctrl.last_arming_changes[1] = dict(ARMING_CHANGE)
    client.on_connect_fail(client, None)
    client.on_connect_fail(client, None)
    client.publish.assert_not_called()

    # The broker comes up: birth first, then the whole retained state.
    client.on_connect(client, None, {}, 0)

    topics = _topics(client)
    assert topics[0] == "concord232/status"
    assert _published(client, "concord232/status") == [
        {"schema_version": 1, "state": "online"}
    ]
    (zone1,) = _published(client, "concord232/zone/1/state")
    assert zone1["name"] == "FRONT DOOR"
    assert zone1["tripped"] is False
    (zone2,) = _published(client, "concord232/zone/2/state")
    assert zone2["tripped"] is True
    (arming,) = _published(client, "concord232/partition/1/arming_change")
    assert arming == {"schema_version": 1, **ARMING_CHANGE}
    for number in (1, 2):
        discovery = f"homeassistant/binary_sensor/concord232/zone_{number}/config"
        assert len(_published(client, discovery)) == 1
    # Everything republished on connect is retained.
    assert all(c.kwargs.get("retain") is True for c in client.publish.call_args_list)

    # One warning for the whole outage; the retries are debug only.
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "unreachable" in warnings[0]
    assert len(_records(caplog, logging.DEBUG)) == 2
    assert any("MQTT connected" in m for m in _records(caplog, logging.INFO))
    assert not _records(caplog, logging.ERROR)


def test_reconnect_after_disconnect_republishes_birth_and_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    client = MagicMock()
    ctrl = FakeCtrl()
    ctrl.zones["p1z1"] = dict(ZONE_1)
    ctrl.last_arming_changes[1] = dict(ARMING_CHANGE)
    _setup(client, ctrl)
    client.on_connect(client, None, {}, 0)
    client.publish.reset_mock()
    caplog.clear()

    # The broker goes away (rc != 0 is an unexpected disconnect) and the
    # panel state changes while it is gone.
    client.on_disconnect(client, None, 7)
    client.on_connect_fail(client, None)
    client.on_connect_fail(client, None)
    ctrl.zones["p1z1"]["zone_state"] = ["Tripped"]
    ctrl.zones["p1z2"] = dict(ZONE_2)
    ctrl.last_arming_changes[1] = {**ARMING_CHANGE, "arming_level": "Away"}
    ctrl.last_arming_changes[2] = dict(ARMING_CHANGE)
    client.publish.assert_not_called()

    client.on_connect(client, None, {}, 0)

    assert _topics(client)[0] == "concord232/status"
    assert _published(client, "concord232/status") == [
        {"schema_version": 1, "state": "online"}
    ]
    (zone1,) = _published(client, "concord232/zone/1/state")
    assert zone1["tripped"] is True
    assert len(_published(client, "concord232/zone/2/state")) == 1
    (arming1,) = _published(client, "concord232/partition/1/arming_change")
    assert arming1["arming_level"] == "Away"
    assert len(_published(client, "concord232/partition/2/arming_change")) == 1
    # Discovery configs go out again too: a restarted broker may have lost
    # its retained messages.
    for number in (1, 2):
        discovery = f"homeassistant/binary_sensor/concord232/zone_{number}/config"
        assert len(_published(client, discovery)) == 1

    # One warning for the outage (the disconnect); the failed retries that
    # follow are debug only.
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "lost" in warnings[0]
    assert len(_records(caplog, logging.DEBUG)) == 2

    # A second outage is reported at warning again.
    caplog.clear()
    client.on_disconnect(client, None, 7)
    assert len(_records(caplog, logging.WARNING)) == 1


def test_clean_disconnect_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    client = MagicMock()
    _setup(client, FakeCtrl())
    client.on_connect(client, None, {}, 0)
    caplog.clear()

    client.on_disconnect(client, None, 0)

    assert not caplog.records


def test_refused_connect_warns_once_and_publishes_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    client = MagicMock()
    ctrl = FakeCtrl()
    ctrl.zones["p1z1"] = dict(ZONE_1)
    _setup(client, ctrl)

    # Bad credentials: the broker answers CONNACK rc=5, drops the socket,
    # and paho tries again, over and over.
    for _ in range(3):
        client.on_connect(client, None, {}, 5)
        client.on_disconnect(client, None, 5)

    client.publish.assert_not_called()
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "refused rc=5" in warnings[0]
    assert len(_records(caplog, logging.DEBUG)) == 5


@pytest.mark.parametrize("first_connect_succeeds", [True, False])
def test_handlers_registered_whether_or_not_first_connect_succeeds(
    first_connect_succeeds: bool,
) -> None:
    client = MagicMock() if first_connect_succeeds else _unreachable_client()
    ctrl = FakeCtrl()

    _setup(client, ctrl)
    if first_connect_succeeds:
        client.on_connect(client, None, {}, 0)
    else:
        client.on_connect_fail(client, None)

    assert sorted(ctrl.handlers) == [
        "ALARM",
        "ARM_LEVEL",
        "TOUCHPAD",
        "ZONE_DATA",
        "ZONE_STATUS",
    ]
    assert all(len(handlers) == 1 for handlers in ctrl.handlers.values())
    client.loop_start.assert_called_once_with()


def test_optional_handlers_follow_the_settings() -> None:
    client = _unreachable_client()
    ctrl = FakeCtrl()

    _setup(client, ctrl, publish_zones=False, publish_touchpad=False)

    assert sorted(ctrl.handlers) == ["ALARM", "ARM_LEVEL"]


def test_zone_states_not_republished_when_zone_publishing_is_off() -> None:
    client = MagicMock()
    ctrl = FakeCtrl()
    ctrl.zones["p1z1"] = dict(ZONE_1)
    ctrl.last_arming_changes[1] = dict(ARMING_CHANGE)
    _setup(client, ctrl, publish_zones=False, discovery_prefix="")

    client.on_connect(client, None, {}, 0)

    assert _topics(client) == [
        "concord232/status",
        "concord232/partition/1/arming_change",
    ]


def test_on_connect_survives_a_republish_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # paho re-raises exceptions from callbacks, which would end its network
    # thread and all further reconnecting.
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    client = MagicMock()
    ctrl = FakeCtrl()
    _setup(client, ctrl)

    with patch.object(
        PanelMqttPublisher, "republish_state", side_effect=RuntimeError("boom")
    ):
        client.on_connect(client, None, {}, 0)

    assert _published(client, "concord232/status") == [
        {"schema_version": 1, "state": "online"}
    ]
    assert len(_records(caplog, logging.ERROR)) == 1


def test_invalid_settings_do_not_start_mqtt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # connect_async makes no network attempt; it raises only for settings
    # that can never work, so there is nothing to retry.
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    client = MagicMock()
    client.connect_async.side_effect = ValueError("Invalid port number.")
    ctrl = FakeCtrl()

    _setup(client, ctrl)

    client.loop_start.assert_not_called()
    assert ctrl.handlers == {}
    assert len(_records(caplog, logging.ERROR)) == 1


def test_republish_state_snapshots_live_stores() -> None:
    client = MagicMock()
    pub = PanelMqttPublisher(client, "concord232", publish_zones=True)
    zones = {"p1z1": dict(ZONE_1), "p1z2": dict(ZONE_2)}
    changes = {1: dict(ARMING_CHANGE)}

    pub.republish_state(zones, changes)
    pub.republish_state(zones, changes)

    assert (
        _topics(client)
        == [
            "concord232/zone/1/state",
            "concord232/zone/2/state",
            "concord232/partition/1/arming_change",
        ]
        * 2
    )


def test_republish_state_with_empty_stores_publishes_nothing() -> None:
    client = MagicMock()
    pub = PanelMqttPublisher(client, "concord232", publish_zones=True)

    pub.republish_state({}, {})

    client.publish.assert_not_called()
