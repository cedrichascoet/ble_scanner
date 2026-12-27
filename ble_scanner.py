#!/usr/bin/env python3
"""
BLE device scanner for Home Assistant via MQTT.
Scans continuously and publishes presence/absence via MQTT discovery.
"""

import asyncio
import configparser
import json
import logging
import os
import socket
import signal
import sys
import time
from datetime import datetime, timezone

from bleak import BleakScanner
import paho.mqtt.client as mqtt

try:
    # Installed with recent versions of bleak. Without it, only the timers below apply.
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus
except ImportError:
    MessageBus = None

# --- Load configuration ---
# Every file found is read; later ones override earlier ones.
_CONF_SEARCH = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "ble_scanner.conf"),
    "/etc/ble_scanner.conf",
]

_cfg = configparser.ConfigParser(delimiters=("=",))
_loaded = _cfg.read(_CONF_SEARCH)
if not _loaded:
    print(f"ERROR: no config file found (searched: {_CONF_SEARCH})", file=sys.stderr)
    sys.exit(1)

SCAN_DURATION = _cfg.getfloat("bluetooth", "scan_duration", fallback=2.0)
EXPIRY_TIME   = _cfg.getfloat("bluetooth", "expiry_time", fallback=60.0)
ATTR_INTERVAL = _cfg.getfloat("bluetooth", "attr_interval", fallback=30.0)
# No advertisement from ANY device: BlueZ silently stopped scanning.
STOP_TIMEOUT  = _cfg.getfloat("bluetooth", "stop_timeout", fallback=15.0)    # restart the scan if BlueZ confirms it stopped
BLIND_TIMEOUT = _cfg.getfloat("bluetooth", "blind_timeout", fallback=30.0)   # stop trusting absences
STALL_TIMEOUT = _cfg.getfloat("bluetooth", "stall_timeout", fallback=120.0)  # restart the scan
RESET_TIMEOUT = _cfg.getfloat("bluetooth", "reset_timeout", fallback=600.0)  # exit: systemd resets Bluetooth
STALL_EXIT_CODE = 75  # also used by ExecStopPost in ble_scanner.service

if not _cfg.has_section("devices") or not _cfg.items("devices"):
    print("ERROR: no [devices] entries in config", file=sys.stderr)
    sys.exit(1)
# {MAC_UPPER: nickname}
DEVICES = {mac.upper(): nick for mac, nick in _cfg.items("devices")}

MQTT_HOST     = _cfg.get("mqtt", "host")
MQTT_PORT     = _cfg.getint("mqtt", "port", fallback=1883)
MQTT_USER     = _cfg.get("mqtt", "user")
MQTT_PASSWORD = _cfg.get("mqtt", "password")

HOSTNAME        = socket.gethostname()
MQTT_TOPIC_BASE = _cfg.get("mqtt", "topic", fallback=f"homeassistant/{HOSTNAME}").replace("$(hostname)", HOSTNAME)

logging.basicConfig(
    level=_cfg.get("logging", "level", fallback="INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)

# Last known state per MAC, shared by the scanner and MQTT reconnects.
last_seen: dict[str, float] = {}
last_rssi: dict[str, int] = {}
last_state: dict[str, str] = {}
last_attr: dict[str, float] = {}


class ScannerStalled(Exception):
    """Restarting the scan did not help: Bluetooth itself needs a reset."""


class DiscoveryMonitor:
    """Asks BlueZ whether it is scanning (the adapter's Discovering property)."""

    def __init__(self):
        self._bus = None
        # "no" means nothing until "yes" was seen once: bleak may be using
        # another adapter than hci0.
        self.trusted = False

    async def _query(self) -> bool:
        if self._bus is None or not self._bus.connected:
            self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        reply = await self._bus.call(Message(
            destination="org.bluez",
            path="/org/bluez/hci0",
            interface="org.freedesktop.DBus.Properties",
            member="Get",
            signature="ss",
            body=["org.bluez.Adapter1", "Discovering"],
        ))
        if reply.message_type != MessageType.METHOD_RETURN:
            raise RuntimeError(reply.error_name)
        return bool(reply.body[0].value)

    async def stopped(self) -> bool:
        """True only if BlueZ reliably says it is not scanning."""
        if MessageBus is None:
            return False
        try:
            discovering = await asyncio.wait_for(self._query(), timeout=5)
        except Exception as exc:
            log.debug("BlueZ query: %s", exc or type(exc).__name__)
            return False
        if discovering and not self.trusted:
            log.info("BlueZ scan state available")
            self.trusted = True
        return self.trusted and not discovering


def state_topic(nickname: str) -> str:
    return f"{MQTT_TOPIC_BASE}/{nickname}/state"

def attr_topic(nickname: str) -> str:
    return f"{MQTT_TOPIC_BASE}/{nickname}/attributes"

# One per scanner: the broker publishes "offline" here when it loses us.
AVAILABILITY_TOPIC = f"{MQTT_TOPIC_BASE}/availability"

def discovery_topic(nickname: str) -> str:
    return f"homeassistant/device_tracker/{HOSTNAME}_{nickname}/config"

def build_discovery_payload(mac: str, nickname: str) -> dict:
    return {
        "name": f"{nickname} {mac}",
        "unique_id": f"{HOSTNAME}_{nickname}",
        "state_topic": state_topic(nickname),
        "json_attributes_topic": attr_topic(nickname),
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "payload_not_available": "offline",
        "payload_home": "home",
        "payload_not_home": "not_home",
        "source_type": "bluetooth_le",
        "device": {
            "identifiers": [f"{HOSTNAME}_{nickname}"],
            "name": f"{nickname} {mac}",
            "connections": [["mac", mac]],
        },
    }

# Pre-built once; reused on every MQTT reconnect
_DISCOVERY_PAYLOADS = {
    mac: json.dumps(build_discovery_payload(mac, nick))
    for mac, nick in DEVICES.items()
}


def mqtt_connect() -> mqtt.Client:
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=f"ble_scanner_{HOSTNAME}", clean_session=True)
    except AttributeError:
        client = mqtt.Client(client_id=f"ble_scanner_{HOSTNAME}", clean_session=True)
    client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    # Crash, power loss or network loss: HA shows the trackers as unavailable
    # instead of keeping the last retained state forever.
    client.will_set(AVAILABILITY_TOPIC, "offline", retain=True)

    def on_connect(c, userdata, flags, rc):
        if rc == 0:
            log.info("MQTT connected")
            for mac, nick in DEVICES.items():
                c.publish(discovery_topic(nick), _DISCOVERY_PAYLOADS[mac], retain=True)
            # Anything published while disconnected was dropped: resend it.
            for mac, state in list(last_state.items()):
                c.publish(state_topic(DEVICES[mac]), state, retain=True)
            c.publish(AVAILABILITY_TOPIC, "online", retain=True)
        else:
            log.error("MQTT connect failed, rc=%d", rc)

    def on_disconnect(c, userdata, rc):
        # rc 0 is our own disconnect() at shutdown.
        if rc != 0:
            log.warning("MQTT disconnected rc=%d, will reconnect", rc)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()
    return client


async def scan_loop(client: mqtt.Client):
    def publish_state(mac: str, nick: str, state: str):
        if state != last_state.get(mac):
            client.publish(state_topic(nick), state, retain=True)
            log.info("[%s] state -> %s", nick, state)
            last_state[mac] = state

    def publish_attributes(mac: str, nick: str, rssi: int):
        attrs = {
            "last_seen": datetime.now(timezone.utc).isoformat(),
            "rssi": rssi,
            "mac": mac,
        }
        client.publish(attr_topic(nick), json.dumps(attrs), retain=True)
        last_attr[mac] = time.monotonic()

    def detection_callback(device, advertisement_data):
        nonlocal last_adv, started
        now = time.monotonic()
        # Hearing again after a blind period: give everyone a fresh delay.
        if now - last_adv >= BLIND_TIMEOUT:
            started = now
        last_adv = now
        mac = device.address.upper()
        if mac in DEVICES:
            nick = DEVICES[mac]
            last_seen[mac] = now
            last_rssi[mac] = advertisement_data.rssi
            arriving = last_state.get(mac) != "home"
            # Publish home immediately on first detection (don't wait for the check loop)
            publish_state(mac, nick, "home")
            # A tag advertises about once a second: throttle the attributes,
            # which HA would otherwise record on every advertisement.
            if arriving or now - last_attr.get(mac, 0.0) >= ATTR_INTERVAL:
                publish_attributes(mac, nick, advertisement_data.rssi)

    log.info("Scanning for %d device(s), expiry=%ss, attributes every %ss",
             len(DEVICES), EXPIRY_TIME, ATTR_INTERVAL)
    # Unseen devices count as seen at startup, so a restart does not flap
    # everyone to not_home before the first advertisement arrives.
    started = time.monotonic()
    last_adv = started   # last advertisement from any device
    monitor = DiscoveryMonitor()
    if MessageBus is None:
        log.warning("dbus_fast not found: stalled scans are detected by silence only")

    while True:
        scanner = None
        try:
            scanner = BleakScanner(detection_callback=detection_callback)
            await asyncio.wait_for(scanner.start(), timeout=20)
            # While blind we cannot tell who left: give everyone a fresh delay.
            started = time.monotonic()
            stopped_since = None
            while True:
                await asyncio.sleep(SCAN_DURATION)
                # No need to ask BlueZ while advertisements keep coming.
                if monitor.trusted and time.monotonic() - last_adv < SCAN_DURATION:
                    stopped = False
                else:
                    stopped = await monitor.stopped()
                now = time.monotonic()
                silence = now - last_adv
                # BlueZ may pause for a few seconds: only a lasting stop counts.
                if not stopped:
                    stopped_since = None
                elif stopped_since is None:
                    stopped_since = now
                if stopped_since is not None and min(silence, now - stopped_since) >= STOP_TIMEOUT:
                    if silence >= STALL_TIMEOUT:
                        raise ScannerStalled(f"BlueZ still not scanning after {silence:.0f}s")
                    log.warning("BlueZ stopped scanning, restarting the scan")
                    break
                if silence >= RESET_TIMEOUT:
                    break
                if silence >= STALL_TIMEOUT and now - started >= STALL_TIMEOUT:
                    log.warning("No advertisement for %.0fs, restarting the scan", silence)
                    break
                if silence >= BLIND_TIMEOUT:
                    continue
                for mac, nick in DEVICES.items():
                    elapsed = now - max(last_seen.get(mac, started), started)
                    if elapsed >= EXPIRY_TIME:
                        log.debug("[%s] not seen (%.0fs ago)", nick, elapsed)
                        publish_state(mac, nick, "not_home")
                    else:
                        log.debug("[%s] seen RSSI=%s", nick, last_rssi.get(mac))
        except (asyncio.CancelledError, ScannerStalled):
            raise
        except Exception as exc:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                log.info("Scan stopped")
                raise asyncio.CancelledError() from exc
            log.error("Scan error: %s", exc or type(exc).__name__)
            await asyncio.sleep(10)
        finally:
            if scanner is not None:
                try:
                    await asyncio.wait_for(scanner.stop(), timeout=10)
                except Exception as exc:
                    log.debug("Scan stop: %s", exc or type(exc).__name__)
        silence = time.monotonic() - last_adv
        if silence >= RESET_TIMEOUT:
            raise ScannerStalled(f"no advertisement for {silence:.0f}s")


async def main() -> int:
    # Connects in the background; on_connect resends whatever was missed.
    client = mqtt_connect()

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def _signal_handler(*_):
        log.info("Shutting down...")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    scan_task = asyncio.create_task(scan_loop(client))
    stop_task = asyncio.create_task(stop.wait())
    await asyncio.wait({scan_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    stop_task.cancel()
    scan_task.cancel()
    exit_code = 0
    try:
        await scan_task
    except asyncio.CancelledError:
        pass
    except ScannerStalled as exc:
        log.error("Scanner stalled (%s), exiting for a Bluetooth reset", exc)
        exit_code = STALL_EXIT_CODE

    # Wait for the last messages to leave before disconnecting, or they are lost.
    # Only "offline": a restart must not look like everyone leaving home.
    infos = [client.publish(AVAILABILITY_TOPIC, "offline", retain=True)]
    for info in infos:
        if info.rc == mqtt.MQTT_ERR_SUCCESS:
            info.wait_for_publish(timeout=2)
    client.disconnect()
    client.loop_stop()
    return exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
