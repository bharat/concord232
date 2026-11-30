import argparse
import configparser
import logging
import logging.handlers
import os
import ssl
import threading
from typing import Any

from concord232 import concord
from concord232.mqtt_events import (
    PanelMqttPublisher,
    make_arming_change_handler,
    make_zone_handler,
)
from concord232.server import api

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None  # type: ignore[assignment]

LOG_FORMAT = "%(asctime)-15s %(module)s %(levelname)s %(message)s"

# Backoff, in seconds, between MQTT (re)connect attempts: paho starts at the
# minimum and doubles after every failed attempt up to the maximum.
_MQTT_RECONNECT_MIN_DELAY = 1
_MQTT_RECONNECT_MAX_DELAY = 60


def _load_user_names(
    config: configparser.ConfigParser, logger: logging.Logger
) -> dict[int, str]:
    """Read the optional [users] section: user number = display name."""
    names: dict[int, str] = {}
    if "users" not in config:
        return names
    # raw=True: a "%" in a display name must not trip interpolation.
    for key, value in config.items("users", raw=True):
        try:
            number = int(key)
        except ValueError:
            logger.warning("Ignoring [users] entry %r: not a user number", key)
            continue
        if value.strip():
            names[number] = value.strip()
    return names


def _setup_mqtt(
    ctrl: Any,
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    topic_prefix: str,
    client_id: str,
    publish_touchpad: bool,
    publish_zones: bool,
    discovery_prefix: str,
    tls: bool,
    logger: logging.Logger,
) -> None:
    if mqtt is None:
        logger.error("MQTT requested but paho-mqtt is not installed")
        return
    if not username and not password:
        logger.warning(
            "MQTT has no username or password configured; connecting anonymously. "
            "Brokers that require authentication (e.g. Home Assistant Mosquitto) will "
            "reject the client with errors such as 'not authorised' or "
            "'null username or password'. Set mqtt_username and mqtt_password to "
            "match your broker credentials."
        )
    elif password and not username:
        logger.warning(
            "MQTT password is set but username is empty; set mqtt_username as well "
            "(most brokers, including HA Mosquitto, require both)."
        )
    elif username and not password:
        logger.warning(
            "MQTT username is set but password is empty; the broker may reject the "
            "connection if a password is required."
        )
    client = mqtt.Client(client_id=client_id, clean_session=True)
    if username or password:
        client.username_pw_set(username, password)
    if tls:
        client.tls_set(tls_version=ssl.PROTOCOL_TLS_CLIENT)
    publisher = PanelMqttPublisher(
        client,
        topic_prefix,
        publish_touchpad=publish_touchpad,
        publish_zones=publish_zones,
        discovery_prefix=discovery_prefix,
        logger=logger,
    )
    # Last will marks us offline (retained) so HA availability tracks reality.
    client.will_set(
        publisher.status_topic, publisher.offline_payload(), qos=1, retain=True
    )

    # What the connection callbacks last logged at warning. An outage (the
    # broker down at startup, a broker restart, a refused login) is reported
    # once at warning and its retries only at debug, so a long outage does
    # not fill the log. All three callbacks run on paho's network thread.
    outage_logged = False

    def _on_connect(_client: Any, _userdata: Any, _flags: Any, rc: Any) -> None:
        # Fires on every connect, including paho's automatic reconnects.
        # The birth must be republished here: a broker disconnect publishes
        # the retained last-will "offline", and a silent reconnect would
        # otherwise leave it in place forever while zone states keep flowing.
        # The retained state follows it, so subscribers see the current
        # picture however long the broker was unreachable.
        nonlocal outage_logged
        if rc != 0:
            logger.log(
                logging.DEBUG if outage_logged else logging.WARNING,
                "MQTT connect refused rc=%s; will keep retrying",
                rc,
            )
            outage_logged = True
            return
        logger.info("MQTT connected to %s:%s", host, port)
        outage_logged = False
        # paho re-raises an exception from this callback and that would end
        # its network thread, and with it all reconnecting.
        try:
            publisher.publish_online()
            publisher.republish_state(ctrl.zones, ctrl.last_arming_changes)
        except Exception:
            logger.exception("MQTT state republish after connect failed")

    def _on_connect_fail(_client: Any, _userdata: Any) -> None:
        # The broker could not be reached at all (down, no route, DNS). paho
        # retries on its own with the backoff set below.
        nonlocal outage_logged
        logger.log(
            logging.DEBUG if outage_logged else logging.WARNING,
            "MQTT broker %s:%s is unreachable; retrying in the background "
            "every %s to %s seconds",
            host,
            port,
            _MQTT_RECONNECT_MIN_DELAY,
            _MQTT_RECONNECT_MAX_DELAY,
        )
        outage_logged = True

    def _on_disconnect(_client: Any, _userdata: Any, rc: Any) -> None:
        nonlocal outage_logged
        if rc == 0:
            return
        logger.log(
            logging.DEBUG if outage_logged else logging.WARNING,
            "MQTT connection to %s:%s lost rc=%s; reconnecting in the background",
            host,
            port,
            rc,
        )
        outage_logged = True

    client.on_connect = _on_connect
    client.on_connect_fail = _on_connect_fail
    client.on_disconnect = _on_disconnect
    client.reconnect_delay_set(
        min_delay=_MQTT_RECONNECT_MIN_DELAY, max_delay=_MQTT_RECONNECT_MAX_DELAY
    )
    # connect_async only records where to connect; the network thread started
    # by loop_start makes the attempt and keeps retrying, both when the broker
    # is unreachable at startup and after any later disconnect. Only invalid
    # settings (empty host, port out of range) raise here.
    try:
        client.connect_async(host, port, 60)
    except Exception:
        logger.exception(
            "MQTT settings rejected host=%r port=%r; continuing without MQTT",
            host,
            port,
        )
        return
    # Handlers are registered before the first attempt and stay registered
    # whether or not it succeeds.
    ctrl.register_message_handler("ALARM", publisher.publish_alarm)
    ctrl.register_message_handler(
        "ARM_LEVEL", make_arming_change_handler(publisher, ctrl.last_arming_changes)
    )
    if publish_touchpad:
        ctrl.register_message_handler("TOUCHPAD", publisher.publish_touchpad)
    if publish_zones:
        zone_handler = make_zone_handler(publisher, ctrl.zones)
        ctrl.register_message_handler("ZONE_STATUS", zone_handler)
        ctrl.register_message_handler("ZONE_DATA", zone_handler)
    client.loop_start()
    logger.info(
        "MQTT panel events enabled prefix=%s host=%s:%s zones=%s discovery=%s",
        topic_prefix,
        host,
        port,
        publish_zones,
        discovery_prefix or "off",
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="GE Concord 4 RS232 Serial Interface Server. Provides a Flask API for interacting with the alarm panel.",
        epilog="""
Example usage:
  concord232_server --serial /dev/ttyUSB0 --config myconfig.ini --debug

For more information, see: https://github.com/JasonCarter80/concord232
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--config",
        default="config.ini",
        metavar="FILE",
        help="Path to config file (default: config.ini)",
    )
    parser.add_argument(
        "--debug",
        default=False,
        action="store_true",
        help="Enable debug logging output",
    )
    parser.add_argument(
        "--log",
        default=None,
        metavar="FILE",
        help="Path to log file (default: none; logs to stdout if not set)",
    )
    parser.add_argument(
        "--serial",
        default=None,
        metavar="PORT",
        help="Serial port to open for stream (e.g., /dev/ttyUSB0 or COM3) [REQUIRED]",
    )
    parser.add_argument(
        "--listen",
        default=None,
        metavar="ADDR",
        help="Listen address for the API server (default: 0.0.0.0, all interfaces)",
    )
    parser.add_argument(
        "--port",
        default=None,
        type=int,
        help="Listen port for the API server (default: 5007)",
    )
    parser.add_argument(
        "--mqtt-host",
        default=None,
        metavar="HOST",
        help="MQTT broker host; enables MQTT panel events when set (or use [mqtt] host in config)",
    )
    parser.add_argument(
        "--mqtt-port",
        default=None,
        type=int,
        metavar="PORT",
        help="MQTT broker port (default: 1883 or [mqtt] port)",
    )
    parser.add_argument(
        "--mqtt-username",
        default=None,
        metavar="USER",
        help="MQTT username (optional)",
    )
    parser.add_argument(
        "--mqtt-password",
        default=None,
        metavar="PASS",
        help="MQTT password (optional)",
    )
    parser.add_argument(
        "--mqtt-topic-prefix",
        default=None,
        metavar="PREFIX",
        help="MQTT topic prefix for events (default: concord232)",
    )
    parser.add_argument(
        "--mqtt-client-id",
        default=None,
        metavar="ID",
        help="MQTT client id (default: concord232)",
    )
    parser.add_argument(
        "--mqtt-no-touchpad",
        default=False,
        action="store_true",
        help="Do not publish TOUCHPAD messages to MQTT",
    )
    parser.add_argument(
        "--mqtt-zones",
        default=False,
        action="store_true",
        help="Publish retained per-zone states to MQTT (or use [mqtt] zones in config)",
    )
    parser.add_argument(
        "--mqtt-discovery-prefix",
        default=None,
        metavar="PREFIX",
        help=(
            "Publish Home Assistant MQTT discovery configs for zones under this "
            "prefix (typically 'homeassistant'); requires --mqtt-zones "
            "(or use [mqtt] discovery_prefix in config)"
        ),
    )
    parser.add_argument(
        "--mqtt-tls",
        default=False,
        action="store_true",
        help="Use TLS for MQTT (also see [mqtt] tls in config)",
    )
    args = parser.parse_args()

    # Load config file
    config = configparser.ConfigParser()
    config.read(args.config)
    # Do NOT rewrite these as config.get(section, {}): ConfigParser.get is
    # get(section, option), so the dict-style default becomes an option name
    # and crashes with AttributeError at startup (SIM401 is a false positive
    # here and is ignored in pyproject.toml).
    cfg = config["server"] if "server" in config else {}
    mqtt_cfg = config["mqtt"] if "mqtt" in config else {}

    # Use config values if CLI args are not set
    serial = args.serial or cfg.get("serial")
    listen = args.listen or cfg.get("listen", "0.0.0.0")
    port = args.port or int(cfg.get("port", 5007))
    log_file = args.log or cfg.get("log")

    mqtt_host = (args.mqtt_host or mqtt_cfg.get("host") or "").strip()
    mqtt_port = args.mqtt_port
    if mqtt_port is None:
        mqtt_port = int(mqtt_cfg.get("port", 1883))
    mqtt_username = args.mqtt_username
    if mqtt_username is None:
        mqtt_username = mqtt_cfg.get("username") or ""
    mqtt_password = args.mqtt_password
    if mqtt_password is None:
        mqtt_password = mqtt_cfg.get("password") or ""
    mqtt_topic_prefix = args.mqtt_topic_prefix or mqtt_cfg.get(
        "topic_prefix", "concord232"
    )
    mqtt_client_id = args.mqtt_client_id or mqtt_cfg.get("client_id", "concord232")
    mqtt_publish_touchpad = not args.mqtt_no_touchpad
    if "mqtt" in config and config.has_option("mqtt", "publish_touchpad"):
        mqtt_publish_touchpad = mqtt_publish_touchpad and config.getboolean(
            "mqtt", "publish_touchpad"
        )
    mqtt_tls = args.mqtt_tls
    if not mqtt_tls and "mqtt" in config and config.has_option("mqtt", "tls"):
        mqtt_tls = config.getboolean("mqtt", "tls")
    mqtt_zones = args.mqtt_zones
    if not mqtt_zones and "mqtt" in config and config.has_option("mqtt", "zones"):
        mqtt_zones = config.getboolean("mqtt", "zones")
    mqtt_discovery_prefix = args.mqtt_discovery_prefix
    if mqtt_discovery_prefix is None:
        mqtt_discovery_prefix = mqtt_cfg.get("discovery_prefix") or ""

    LOG = logging.getLogger()
    LOG.setLevel(logging.DEBUG)
    formatter = logging.Formatter(LOG_FORMAT)
    istty = os.isatty(0)

    if args.debug and not istty:
        debug_handler = logging.handlers.RotatingFileHandler(
            "debug.log", maxBytes=1024 * 1024 * 10, backupCount=3
        )
        debug_handler.setFormatter(formatter)
        debug_handler.setLevel(logging.DEBUG)
        LOG.addHandler(debug_handler)

    if istty:
        verbose_handler = logging.StreamHandler()
        verbose_handler.setFormatter(formatter)
        verbose_handler.setLevel(args.debug and logging.DEBUG or logging.INFO)
        LOG.addHandler(verbose_handler)

    if log_file:
        log_handler = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=1024 * 1024 * 10, backupCount=3
        )
        log_handler.setFormatter(formatter)
        log_handler.setLevel(logging.DEBUG)
        LOG.addHandler(log_handler)

    LOG.info("Ready")
    logging.getLogger("connectionpool").setLevel(logging.WARNING)

    if not serial:
        parser.error(
            "The --serial argument or a [server] serial entry in the config file is required. Example: --serial /dev/ttyUSB0"
        )

    # Start Flask first in a non-daemon thread so the API is always reachable
    # on port 5007 even if the serial connection fails or takes time.
    flask_thread = threading.Thread(
        target=lambda: api.app.run(debug=False, host=listen, port=port, threaded=True),
        daemon=False,
        name="flask",
    )
    flask_thread.start()
    LOG.info("API server started on %s:%s", listen, port)

    try:
        ctrl = concord.AlarmPanelInterface(serial, 0.25, LOG)
        ctrl.user_names = _load_user_names(config, LOG)
        api.CONTROLLER = ctrl
        if mqtt_host:
            _setup_mqtt(
                ctrl,
                host=mqtt_host,
                port=mqtt_port,
                username=mqtt_username,
                password=mqtt_password,
                topic_prefix=str(mqtt_topic_prefix),
                client_id=str(mqtt_client_id),
                publish_touchpad=mqtt_publish_touchpad,
                publish_zones=mqtt_zones,
                discovery_prefix=str(mqtt_discovery_prefix),
                tls=mqtt_tls,
                logger=LOG,
            )
        t = threading.Thread(target=ctrl.message_loop, daemon=True, name="serial-loop")
        t.start()
        t.join()
    except Exception:
        LOG.exception(
            "Serial connection failed; API remains available but panel control is offline"
        )
        flask_thread.join()
