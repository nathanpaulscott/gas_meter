#!/usr/bin/env python3

import argparse
import configparser
import json
import threading
import time
from datetime import datetime

import paho.mqtt.client as mqtt

import water_telegram as tg

CONFIG_FILE = "/home/pi/gasmon/water_monitor.ini"


def log(s):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), s, flush=True)


def cfg_load():
    c = configparser.ConfigParser()
    if not c.read(CONFIG_FILE):
        raise RuntimeError(f"Cannot read {CONFIG_FILE}")
    return c




def parse_leak_message(payload):
    try:
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8")
        d = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as e:
        raise ValueError(f"invalid leak JSON: {e}") from e

    if not isinstance(d, dict):
        raise ValueError("leak payload is not a JSON object")

    state = str(d.get("state", "")).strip().upper()
    if state not in ("CLEAR", "HIGH_USAGE", "SERIOUS", "URGENT"):
        raise ValueError(f"invalid leak state: {state!r}")

    def number(name):
        value = d.get(name)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def integer(name):
        value = d.get(name)
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    return {
        "state": state,
        "device": str(d.get("device", "")).strip() or None,
        "duration_min": number("duration_min"),
        "volume_l": number("volume_l"),
        "avg_lpm": number("avg_lpm"),
        "pulses": integer("pulses"),
        "litres_per_pulse": number("litres_per_pulse"),
        "episode_gap_s": number("episode_gap_s"),
        "received_ts": time.time(),
    }


def repeat_minutes(c, state):
    key = {
        "HIGH_USAGE": "high_usage_repeat_minutes",
        "SERIOUS": "serious_repeat_minutes",
        "URGENT": "urgent_repeat_minutes",
    }.get(state)
    if key is None:
        return None

    fallback = {
        "HIGH_USAGE": 10.0,
        "SERIOUS": 10.0,
        "URGENT": 1.0,
    }[state]
    return c.getfloat("alerts", key, fallback=fallback)


# Display rules match ESP32 v13. Only the gap is sent in the MQTT payload.
def rules(event):
    state = event["state"]
    gap = (event.get("episode_gap_s") or 360) / 60
    trigger = {
        "HIGH_USAGE": "≥8 L/min after 15 min",
        "SERIOUS": "≥1 L/min after 45 min",
        "URGENT": "≥5 L/min after 45 min",
    }[state]
    clear = f"{gap:g} min without a meter pulse"
    if state == "HIGH_USAGE":
        clear += " or episode average below 8 L/min (unless escalated)"
    return f"Trigger: episode average {trigger}\nClears after {clear}."


def alert_text(c, event, repeated=False, status=False):
    state = event["state"]
    name = {"HIGH_USAGE": "HIGH WATER USAGE", "SERIOUS": "SERIOUS WATER LEAK",
            "URGENT": "URGENT WATER LEAK"}[state]
    header = f"ESP32 — {name}"
    if repeated:
        header += " — REMINDER"
    elif status or event.get("retained"):
        header += " — LAST REPORTED"

    details = []
    avg = event.get("avg_lpm")
    dur = event.get("duration_min")
    vol = event.get("volume_l")
    pulses = event.get("pulses")
    device = event.get("device")

    if avg is not None:
        details.append(f"Average at trigger: {avg:.2f} L/min")
    if dur is not None:
        details.append(f"Duration at trigger: {dur:.1f} min")
    if vol is not None:
        details.append(f"Inferred volume: {vol:.1f} L")
    if pulses is not None:
        details.append(f"Water-meter pulses: {pulses}")
    if device:
        details.append(f"Device: {device}")

    rpt = repeat_minutes(c, state)
    body = "\n".join(details) if details else "ESP water event received."
    timing = f"Reminders every {rpt:g} min." if rpt else "Reminders off."
    return (f"{header}\n\nTrigger snapshot (not live flow)\n{body}\n\n"
            f"{rules(event)}\n{timing}")


def status_report(c, timeout=3):
    """Read one broker snapshot with a separate, automatically assigned client ID."""
    done = threading.Event()
    result = []
    client = None
    try:
        client = mqtt.Client()
        topic = c.get("mqtt", "leak_topic", fallback="metering/leak")

        def connected(client, userdata, flags, rc, *args):
            if rc or client.subscribe(topic)[0] != mqtt.MQTT_ERR_SUCCESS:
                done.set()

        def received(client, userdata, msg):
            try:
                result.append(parse_leak_message(msg.payload))
            except ValueError as exc:
                log(f"Invalid ESP status: {exc}")
            finally:
                done.set()

        client.on_connect = connected
        client.on_message = received
        client.connect_async(c.get("mqtt", "broker", fallback="localhost"),
                             c.getint("mqtt", "port", fallback=1883))
        client.loop_start()
        if done.wait(timeout) and result:
            event = result[-1]
            if event["state"] == "CLEAR":
                return "ESP32 — CLEAR (last reported)\nNo active ESP alarm reported."
            return alert_text(c, event, status=True)
    except Exception as exc:
        log(f"ESP status unavailable: {exc}")
    finally:
        if client is not None:
            client.disconnect()
            client.loop_stop()
    return "ESP32 — UNKNOWN (no valid MQTT state available)"


class EspLeakMonitor:
    """Independent MQTT -> Telegram monitor for ESP leak alarms only."""

    def __init__(self, c):
        self.c = c
        self.lock = threading.Lock()
        self.state = "CLEAR"
        self.event = {"state": "CLEAR"}
        self.last_alert = None

    def handle_event(self, event):
        new_state = event["state"]

        with self.lock:
            old_state = self.state
            self.state = new_state
            self.event = event

            if new_state == "CLEAR":
                self.last_alert = None
                if old_state != "CLEAR":
                    log("ESP leak state CLEAR; alarm repeats stopped")
                else:
                    log("ESP leak state CLEAR")

            # A retained HIGH_USAGE/SERIOUS/URGENT received at startup must
            # alert, as must any state change while the service is running.
            should_alert = old_state != new_state or old_state == "CLEAR"

        if new_state == "CLEAR":
            if old_state != "CLEAR":
                # Firmware also sends zero-pulse CLEAR at boot.
                if event.get("pulses") == 0:
                    reason = "Device restart. Flow cessation unconfirmed."
                elif event.get("retained"):
                    reason = "Last reported state from MQTT."
                elif old_state == "HIGH_USAGE":
                    reason = "High usage advisory ended."
                else:
                    gap = (event.get("episode_gap_s") or 360) / 60
                    reason = f"No meter pulse for {gap:g} min."
                tg.send(self.c, f"ESP32 — ALARM CLEARED\nPrevious: {old_state}\n{reason}\nReminders stopped.")
            return

        if should_alert:
            self.send_alarm(event, repeated=False)
        else:
            log(f"ESP leak state {new_state} received again; state unchanged")

    def send_alarm(self, event, repeated):
        state = event["state"]
        try:
            tg.send(self.c, alert_text(self.c, event, repeated=repeated))
            log(("Repeated " if repeated else "Sent ") + f"{state} Telegram alert")
        except Exception as e:
            log(f"TELEGRAM ERROR for {state}: {e}")
        finally:
            # Avoid a rapid retry storm if Telegram is temporarily unavailable.
            with self.lock:
                if self.state == state:
                    self.last_alert = time.time()

    def check_repeat(self):
        with self.lock:
            state = self.state
            event = dict(self.event)
            last_alert = self.last_alert

        if state not in ("HIGH_USAGE", "SERIOUS", "URGENT"):
            return

        rpt = repeat_minutes(self.c, state)
        if not rpt:
            return

        if last_alert is None or time.time() - last_alert >= rpt * 60:
            self.send_alarm(event, repeated=True)


def build_mqtt_client(c, monitor):
    broker = c.get("mqtt", "broker", fallback="localhost")
    port = c.getint("mqtt", "port", fallback=1883)
    keepalive = c.getint("mqtt", "keepalive_seconds", fallback=60)
    client_id = c.get("mqtt", "client_id", fallback="water-leak-monitor-esp")
    leak_topic = c.get("mqtt", "leak_topic", fallback="metering/leak")

    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id)
    except (AttributeError, TypeError):
        client = mqtt.Client(client_id=client_id)

    def on_connect(client, userdata, flags, rc, properties=None):
        if rc == 0:
            client.subscribe(leak_topic)
            log(f"MQTT connected; subscribed to {leak_topic}")
        else:
            log(f"MQTT connect failed rc={rc}")

    def on_disconnect(client, userdata, rc, properties=None):
        if rc != 0:
            log(f"MQTT disconnected unexpectedly rc={rc}; reconnect will be attempted")

    def on_message(client, userdata, msg):
        try:
            event = parse_leak_message(msg.payload)
            event["retained"] = msg.retain
            log(
                "MQTT leak event: "
                f'{event["state"]} avg={event.get("avg_lpm")} '
                f'duration={event.get("duration_min")} volume={event.get("volume_l")}'
            )
            monitor.handle_event(event)
        except ValueError as e:
            log(f"WARNING: ignored bad {msg.topic} payload: {e}")
        except Exception as e:
            # Never let a Telegram or parsing-side problem kill Paho's network thread.
            log(f"ERROR handling {msg.topic}: {e}")

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    return client, broker, port, keepalive


def run():
    c = cfg_load()
    monitor = EspLeakMonitor(c)
    client, broker, port, keepalive = build_mqtt_client(c, monitor)

    log("Water ESP leak monitor starting")
    log(f"Connecting to MQTT broker {broker}:{port}")

    client.connect_async(broker, port, keepalive)
    client.loop_start()

    try:
        while True:
            monitor.check_repeat()
            time.sleep(1.0)
    except KeyboardInterrupt:
        return
    finally:
        client.loop_stop()
        client.disconnect()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--test-telegram", action="store_true")
    args = p.parse_args()

    c = cfg_load()
    if args.test_telegram:
        tg.send(c, "Water ESP leak monitor test")
        print("Telegram test sent")
        return

    run()


if __name__ == "__main__":
    main()
