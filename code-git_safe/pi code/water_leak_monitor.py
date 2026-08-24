#!/usr/bin/env python3

import argparse
import configparser
import json
import os
import sqlite3
import subprocess
import threading
import time
import uuid
import urllib.parse
import urllib.request
from datetime import datetime

CONFIG_FILE = "/home/pi/gasmon/water_monitor.ini"
PLOT_LOCK = threading.Lock()


def log(s):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), s, flush=True)


def cfg_load():
    c = configparser.ConfigParser()
    if not c.read(CONFIG_FILE):
        raise RuntimeError(f"Cannot read {CONFIG_FILE}")
    return c


def state_load(c):
    path = c["general"]["state_file"]
    state = {
        "slow_leak_enabled": c.getboolean("slow_leak", "default_enabled", fallback=False),
        "slow_enabled_at": None,
        "telegram_initialized": False,
        "telegram_offset": 0,
    }

    try:
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            state.update(saved)
    except FileNotFoundError:
        state_save(c, state)
    except (OSError, ValueError, TypeError) as e:
        log(f"WARNING: could not read state file: {e}")

    return state


def state_save(c, state):
    path = c["general"]["state_file"]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(tmp, path)


def latest_row_ts(c):
    db = c["general"]["db_path"]
    topic = c["general"]["mqtt_topic"]
    with sqlite3.connect(db) as con:
        row = con.execute("SELECT MAX(timestamp) FROM log WHERE topic=?", (topic,)).fetchone()
    return None if not row or row[0] is None else float(row[0])


def load_bins(c, latest_ts):
    """Return rolling water history as [(5-minute-bin-centre-time, pulse-count), ...]."""
    db = c["general"]["db_path"]
    topic = c["general"]["mqtt_topic"]
    history_h = c.getfloat("general", "history_hours")
    fallback_bin_s = c.getfloat("general", "bin_minutes") * 60.0
    cutoff = latest_ts - history_h * 3600.0

    sql = """
        SELECT timestamp, message
        FROM log
        WHERE topic=? AND timestamp>=? AND timestamp<=?
        ORDER BY timestamp
    """
    with sqlite3.connect(db) as con:
        rows = con.execute(sql, (topic, cutoff - 3600.0, latest_ts)).fetchall()

    out = []
    for row_ts, raw in rows:
        try:
            d = json.loads(raw)
            counts = d.get("water_counts")
            if not isinstance(counts, list) or not counts:
                continue

            bin_s = float(d.get("bin_s", fallback_bin_s))
            first_start = float(row_ts) - len(counts) * bin_s

            for i, x in enumerate(counts):
                centre = first_start + (i + 0.5) * bin_s
                if cutoff <= centre <= latest_ts:
                    out.append((centre, max(0, int(x))))
        except (ValueError, TypeError, json.JSONDecodeError):
            continue

    out.sort()
    return out


def slow_detector(c, bins, latest_ts, litres_per_pulse, runtime):
    """Detect a persistent low-flow floor, but only when manually armed."""
    enabled = bool(runtime.get("slow_leak_enabled", False))
    enabled_at = runtime.get("slow_enabled_at")
    period_h = c.getfloat("slow_leak", "period_hours")
    window_h = c.getfloat("slow_leak", "rate_window_hours")
    threshold_lph = c.getfloat("slow_leak", "minimum_rate_lph")
    bin_min = c.getfloat("general", "bin_minutes")

    if not enabled or enabled_at is None:
        return False, False, None, 0.0

    enabled_at = float(enabled_at)
    armed_h = max(0.0, (latest_ts - enabled_at) / 3600.0)
    if armed_h < period_h:
        return False, False, None, armed_h

    period_start = latest_ts - period_h * 3600.0
    w = [(t, n) for t, n in bins if period_start <= t <= latest_ts]

    expected_period_bins = max(1, round(period_h * 60.0 / bin_min))
    window_bins = max(1, round(window_h * 60.0 / bin_min))
    if len(w) < expected_period_bins or len(w) < window_bins:
        return False, False, None, armed_h

    w = w[-expected_period_bins:]

    # If a substantial chunk of source data is missing, do not claim a slow leak.
    max_step = bin_min * 60.0 * 2.5
    if any((b[0] - a[0]) > max_step for a, b in zip(w, w[1:])):
        return False, False, None, armed_h

    rates = []
    for i in range(len(w) - window_bins + 1):
        pulses = sum(n for _, n in w[i:i + window_bins])
        rates.append(pulses * litres_per_pulse / window_h)

    if not rates:
        return False, False, None, armed_h

    min_rate = min(rates)
    fired = min_rate >= threshold_lph
    return fired, True, min_rate, armed_h


def flow_detector(c, section, bins, latest_ts, litres_per_pulse):
    duration_min = c.getfloat(section, "minimum_duration_minutes")
    min_lpm = c.getfloat(section, "minimum_rate_lpm")
    allowed_zeros = c.getint(section, "allowed_zero_bins")
    bin_min = c.getfloat("general", "bin_minutes")

    expected = max(1, round(duration_min / bin_min))
    cutoff = latest_ts - duration_min * 60.0
    w = [(t, n) for t, n in bins if cutoff <= t <= latest_ts]
    if len(w) < expected:
        return False, 0.0

    w = w[-expected:]
    max_step = bin_min * 60.0 * 1.5
    if any((b[0] - a[0]) > max_step for a, b in zip(w, w[1:])):
        return False, 0.0

    pulses = sum(n for _, n in w)
    zeros = sum(1 for _, n in w if n == 0)
    rate = pulses * litres_per_pulse / duration_min
    fired = zeros <= allowed_zeros and rate >= min_lpm
    return fired, rate


def analyse(c, latest_ts, runtime):
    bins = load_bins(c, latest_ts)
    if not bins:
        raise RuntimeError("No water_counts data found")

    litres_per_pulse = c.getfloat("calibration", "litres_per_pulse")

    slow, slow_ready, slow_min_rate, slow_armed_h = slow_detector(
        c, bins, latest_ts, litres_per_pulse, runtime
    )
    sustained, sustained_rate = flow_detector(
        c, "sustained_flow", bins, latest_ts, litres_per_pulse
    )
    high, high_rate = flow_detector(
        c, "high_flow", bins, latest_ts, litres_per_pulse
    )

    if high:
        state = "URGENT"
    elif sustained:
        state = "SERIOUS"
    elif slow:
        state = "WARNING"
    else:
        state = "NORMAL"

    return {
        "state": state,
        "latest_ts": latest_ts,
        "slow": slow,
        "slow_enabled": bool(runtime.get("slow_leak_enabled", False)),
        "slow_ready": slow_ready,
        "slow_min_rate": slow_min_rate,
        "slow_armed_h": slow_armed_h,
        "sustained": sustained,
        "sustained_rate": sustained_rate,
        "high": high,
        "high_rate": high_rate,
    }


def repeat_minutes(c, state):
    key = {
        "WARNING": "warning_repeat_minutes",
        "SERIOUS": "serious_repeat_minutes",
        "URGENT": "urgent_repeat_minutes",
    }.get(state)
    return None if key is None else c.getfloat("alerts", key)


def telegram_token(c):
    with open(c["telegram"]["token_file"], encoding="utf-8") as f:
        token = f.read().strip()
    if not token:
        raise RuntimeError("Telegram token is empty")
    return token


def telegram(c, text):
    token = telegram_token(c)
    chat_id = c["telegram"]["chat_id"].strip()
    if not chat_id:
        raise RuntimeError("Telegram chat_id is empty")

    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "disable_notification": "false",
    }).encode()

    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=15) as r:
        reply = json.loads(r.read().decode())

    if not reply.get("ok"):
        raise RuntimeError(f"Telegram error: {reply}")


def telegram_photo(c, path, caption=""):
    token = telegram_token(c)
    chat_id = c["telegram"]["chat_id"].strip()
    if not chat_id:
        raise RuntimeError("Telegram chat_id is empty")
    if not os.path.isfile(path):
        raise RuntimeError(f"Plot file not found: {path}")

    boundary = uuid.uuid4().hex
    filename = os.path.basename(path)
    with open(path, "rb") as f:
        image = f.read()

    parts = []
    def field(name, value):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())

    field("chat_id", chat_id)
    if caption:
        field("caption", caption)
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{filename}\"\r\n"
        f"Content-Type: image/png\r\n\r\n".encode() + image + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        reply = json.loads(r.read().decode())
    if not reply.get("ok"):
        raise RuntimeError(f"Telegram sendPhoto error: {reply}")


def plot_command_spec(cmd):
    specs = {
        "/plot48": ("last48", ("gas", "water")),
        "/plot30": ("last30", ("gas", "water")),
        "/water48": ("last48", ("water",)),
        "/water30": ("last30", ("water",)),
        "/gas48": ("last48", ("gas",)),
        "/gas30": ("last30", ("gas",)),
    }
    return specs.get(cmd if cmd.startswith("/") else "/" + cmd)


def run_plot_command(cmd):
    c = cfg_load()
    spec = plot_command_spec(cmd)
    if spec is None:
        return

    if not PLOT_LOCK.acquire(blocking=False):
        telegram(c, "A plot is already being generated. Try again shortly.")
        return

    try:
        mode, meters = spec
        label = "48-hour" if mode == "last48" else "30-day"
        python_bin = c["plots"].get("python_bin", "/usr/bin/python3")
        timeout_s = c.getint("plots", "timeout_seconds", fallback=240)

        for meter in meters:
            script = c["plots"][f"{meter}_script"]
            png = c["plots"][f"{meter}_png"]
            telegram(c, f"Generating {label} {meter} plot...")

            try:
                result = subprocess.run(
                    [python_bin, script, mode],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=timeout_s,
                )
            except subprocess.TimeoutExpired:
                telegram(c, f"{meter.capitalize()} plot timed out after {timeout_s} seconds.")
                continue

            if result.returncode != 0:
                tail = "\n".join(result.stdout.strip().splitlines()[-6:])
                telegram(c, f"{meter.capitalize()} plot failed.\n\n{tail or 'No output.'}")
                continue

            if not os.path.isfile(png):
                telegram(c, f"{meter.capitalize()} plot finished but PNG was not found:\n{png}")
                continue

            telegram_photo(c, png, f"{label} {meter} plot")
            log(f"Sent {label} {meter} plot to Telegram")
    except Exception as e:
        log(f"PLOT ERROR: {e}")
        try:
            telegram(c, f"Plot command failed: {e}")
        except Exception:
            pass
    finally:
        PLOT_LOCK.release()


def start_plot_command(cmd):
    threading.Thread(target=run_plot_command, args=(cmd,), daemon=True).start()


def telegram_get_commands(c, runtime):
    """Return new commands from the configured chat and consume Telegram updates once."""
    token = telegram_token(c)
    offset = int(runtime.get("telegram_offset", 0))
    initialized = bool(runtime.get("telegram_initialized", False))

    query = urllib.parse.urlencode({"offset": offset, "timeout": 0})
    url = f"https://api.telegram.org/bot{token}/getUpdates?{query}"

    with urllib.request.urlopen(url, timeout=15) as r:
        reply = json.loads(r.read().decode())

    if not reply.get("ok"):
        raise RuntimeError(f"Telegram getUpdates error: {reply}")

    updates = reply.get("result", [])
    if updates:
        runtime["telegram_offset"] = max(int(u["update_id"]) for u in updates) + 1

    # First run discards old pending messages so stale commands cannot arm the detector.
    if not initialized:
        runtime["telegram_initialized"] = True
        state_save(c, runtime)
        return []

    commands = []
    allowed_chat = c["telegram"]["chat_id"].strip()

    for u in updates:
        msg = u.get("message")
        if not isinstance(msg, dict):
            continue
        if str(msg.get("chat", {}).get("id", "")) != allowed_chat:
            continue

        text = str(msg.get("text", "")).strip()
        if text:
            commands.append(text)

    if updates:
        state_save(c, runtime)

    return commands


def normalise_command(text):
    cmd = text.strip().lower()
    if cmd.startswith("/"):
        cmd = cmd.split()[0].split("@", 1)[0]
    return cmd


def alert_text(c, a):
    state = a["state"]
    header = {
        "WARNING": "WATER LEAK WARNING",
        "SERIOUS": "*** SERIOUS WATER LEAK ***",
        "URGENT": "!!! URGENT WATER LEAK !!!",
    }[state]

    reasons = []
    if a["slow"]:
        period_h = c.getfloat("slow_leak", "period_hours")
        window_h = c.getfloat("slow_leak", "rate_window_hours")
        reasons.append(
            f'Slow-leak floor: minimum {window_h:g} h rate ~{a["slow_min_rate"]:.2f} L/h '
            f'across the last {period_h:g} h.'
        )
    if a["sustained"]:
        reasons.append(f'Sustained-flow pattern: ~{a["sustained_rate"]:.1f} L/min.')
    if a["high"]:
        reasons.append(f'High-flow pattern: ~{a["high_rate"]:.1f} L/min.')

    rpt = repeat_minutes(c, state)
    when = datetime.fromtimestamp(a["latest_ts"]).strftime("%Y-%m-%d %H:%M")
    return (f"{header}\n\n" + "\n".join(reasons) +
            f"\n\nLatest meter upload: {when}\nRepeats every {rpt:g} min while this state persists.")


def status_text(c, runtime, state, analysis, newest):
    enabled = bool(runtime.get("slow_leak_enabled", False))
    period_h = c.getfloat("slow_leak", "period_hours")
    window_h = c.getfloat("slow_leak", "rate_window_hours")
    threshold = c.getfloat("slow_leak", "minimum_rate_lph")

    if not enabled:
        slow_line = "Slow-leak detection: DISABLED"
    else:
        enabled_at = runtime.get("slow_enabled_at")
        armed_h = 0.0 if enabled_at is None else max(0.0, (time.time() - float(enabled_at)) / 3600.0)
        if analysis and analysis.get("slow_ready"):
            min_rate = analysis.get("slow_min_rate")
            slow_line = f"Slow-leak detection: ENABLED / READY\nCurrent minimum rate: {min_rate:.2f} L/h"
        else:
            slow_line = f"Slow-leak detection: ENABLED / ARMING ({min(armed_h, period_h):.1f}/{period_h:g} h)"

    when = "none" if newest is None else datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M")
    return (
        f"WATER MONITOR STATUS\n\n"
        f"State: {state or 'UNKNOWN'}\n"
        f"{slow_line}\n"
        f"Slow settings: {period_h:g} h period / {window_h:g} h window / {threshold:g} L/h threshold\n"
        f"Latest meter upload: {when}"
    )


def summary(a):
    if not a["slow_enabled"]:
        slow = "OFF"
    elif not a["slow_ready"]:
        slow = f'ARMING({a["slow_armed_h"]:.1f}h)'
    else:
        slow = f'{a["slow"]}(min={a["slow_min_rate"]:.2f} L/h)'

    return (f'state={a["state"]} slow={slow} '
            f'sustained={a["sustained"]}({a["sustained_rate"]:.2f} L/min) '
            f'high={a["high"]}({a["high_rate"]:.2f} L/min)')


def apply_analysis(c, new_a, old_state, last_alert):
    """Apply a new measured state. NORMAL silently stops alerts; positive states alert."""
    new_state = new_a["state"]

    if old_state is None:
        if new_state != "NORMAL":
            telegram(c, alert_text(c, new_a))
            last_alert = time.time()
    elif new_state != old_state:
        if new_state == "NORMAL":
            last_alert = None
        else:
            telegram(c, alert_text(c, new_a))
            last_alert = time.time()

    return new_state, last_alert


def run():
    log("Water leak monitor starting")
    c = cfg_load()
    runtime = state_load(c)

    last_row = None
    state = None
    analysis = None
    last_alert = None

    while True:
        try:
            c = cfg_load()
            poll_s = c.getfloat("general", "poll_seconds")
            newest = latest_row_ts(c)

            # Reanalyse the full history only when a new normal hourly DB record appears.
            if newest is not None and (last_row is None or newest > last_row):
                new_a = analyse(c, newest, runtime)
                state, last_alert = apply_analysis(c, new_a, state, last_alert)
                analysis = new_a
                last_row = newest
                log("New hourly data: " + summary(new_a))

            # Process Telegram control and plot commands.
            for raw_cmd in telegram_get_commands(c, runtime):
                cmd = normalise_command(raw_cmd)

                if cmd in ("/slow_on", "slow_on", "slow on"):
                    runtime["slow_leak_enabled"] = True
                    runtime["slow_enabled_at"] = time.time()
                    state_save(c, runtime)
                    telegram(
                        c,
                        "Slow-leak detection ENABLED\n\n"
                        f"Fresh {c.getfloat('slow_leak', 'period_hours'):g} h observation starts now.\n"
                        f"Rate window: {c.getfloat('slow_leak', 'rate_window_hours'):g} h\n"
                        f"Threshold: {c.getfloat('slow_leak', 'minimum_rate_lph'):g} L/h"
                    )
                    if newest is not None:
                        new_a = analyse(c, newest, runtime)
                        state, last_alert = apply_analysis(c, new_a, state, last_alert)
                        analysis = new_a
                        log("Slow-leak detector enabled: " + summary(new_a))

                elif cmd in ("/slow_off", "slow_off", "slow off"):
                    runtime["slow_leak_enabled"] = False
                    runtime["slow_enabled_at"] = None
                    state_save(c, runtime)
                    telegram(c, "Slow-leak detection DISABLED")
                    if newest is not None:
                        new_a = analyse(c, newest, runtime)
                        state, last_alert = apply_analysis(c, new_a, state, last_alert)
                        analysis = new_a
                        log("Slow-leak detector disabled: " + summary(new_a))

                elif cmd in ("/status", "status"):
                    telegram(c, status_text(c, runtime, state, analysis, newest))

                elif cmd in ("/help", "help"):
                    telegram(
                        c,
                        "WATER MONITOR COMMANDS\n\n"
                        "/status - show monitor and slow-leak status\n"
                        "/slow_on - enable slow-leak detection and start a fresh 24 h observation\n"
                        "/slow_off - disable slow-leak detection\n"
                        "/plot48 - send gas and water plots for the last 48 hours\n"
                        "/plot30 - send gas and water plots for the last 30 days\n"
                        "/water48 - send water plot for the last 48 hours\n"
                        "/water30 - send water plot for the last 30 days\n"
                        "/gas48 - send gas plot for the last 48 hours\n"
                        "/gas30 - send gas plot for the last 30 days\n"
                        "/help - show this command list"
                    )

                elif plot_command_spec(cmd) is not None:
                    start_plot_command(cmd)

            # Repeat only positive alarm states. When the measured state clears, repeats simply stop.
            if state in ("WARNING", "SERIOUS", "URGENT") and analysis:
                rpt = repeat_minutes(c, state)
                if rpt and (last_alert is None or time.time() - last_alert >= rpt * 60):
                    telegram(c, alert_text(c, analysis))
                    last_alert = time.time()
                    log(f"Repeated {state} Telegram alert")

            time.sleep(max(5.0, poll_s))

        except KeyboardInterrupt:
            return
        except Exception as e:
            log(f"ERROR: {e}")
            time.sleep(30)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    p.add_argument("--test-telegram", action="store_true")
    args = p.parse_args()

    c = cfg_load()
    runtime = state_load(c)

    if args.test_telegram:
        telegram(c, "Water Alarm test from Raspberry Pi")
        print("Telegram test sent")
        return

    if args.once:
        ts = latest_row_ts(c)
        if ts is None:
            raise RuntimeError("No metering/counts rows found")
        print(summary(analyse(c, ts, runtime)))
        return

    run()


if __name__ == "__main__":
    main()
