#!/usr/bin/env python3

import argparse
import configparser
import json
import os
import sqlite3
import time
from datetime import datetime

import water_telegram as tg

CONFIG_FILE = "/home/pi/gasmon/water_monitor.ini"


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



def analyse_slow(c, latest_ts, runtime):
    """Analyse only the manually armed, long-term slow-leak detector."""
    bins = load_bins(c, latest_ts)
    if not bins:
        raise RuntimeError("No water_counts data found")

    litres_per_pulse = c.getfloat("calibration", "litres_per_pulse")
    slow, slow_ready, slow_min_rate, slow_armed_h = slow_detector(
        c, bins, latest_ts, litres_per_pulse, runtime
    )

    return {
        "latest_ts": latest_ts,
        "slow": slow,
        "slow_enabled": bool(runtime.get("slow_leak_enabled", False)),
        "slow_ready": slow_ready,
        "slow_min_rate": slow_min_rate,
        "slow_armed_h": slow_armed_h,
    }

















def warning_repeat_minutes(c):
    return c.getfloat("alerts", "warning_repeat_minutes")


def slow_rules(c):
    period = c.getfloat("slow_leak", "period_hours")
    window = c.getfloat("slow_leak", "rate_window_hours")
    limit = c.getfloat("slow_leak", "minimum_rate_lph")
    return (f"Trigger: every {window:g} h window over {period:g} h averages ≥{limit:g} L/h.\n"
            f"Clears on next evaluation with a {window:g} h average below {limit:g} L/h.")


def alert_text(c, a, repeated=False):
    header = "RASPBERRY PI — SLOW LEAK WARNING"
    if repeated:
        header += " — REMINDER"
    when = datetime.fromtimestamp(a["latest_ts"]).strftime("%Y-%m-%d %H:%M")
    return (f"{header}\nMinimum window average: {a['slow_min_rate']:.2f} L/h\n"
            f"{slow_rules(c)}\nLatest hourly upload: {when}\n"
            f"Reminders every {warning_repeat_minutes(c):g} min.")


def info_text(c):
    """ESP rules reflect firmware v13. Read Pi settings from the current INI."""
    period = c.getfloat("slow_leak", "period_hours")
    window = c.getfloat("slow_leak", "rate_window_hours")
    limit = c.getfloat("slow_leak", "minimum_rate_lph")
    return (
        "WATER ALARMS — QUICK GUIDE\n\n"
        "The ESP32 checks meter pulses and immediately tells the Pi when the alarm state changes. "
        "The Pi sends Telegram alerts. Reminders repeat the original readings. "
        "Plots update hourly.\n\n"
        "ESP32 (v13) uses average flow since the first pulse. "
        "After 15 min, ≥8 L/min triggers HIGH USAGE. It clears if the average drops below 8. "
        "After 45 min, ≥1 L/min triggers SERIOUS and ≥5 L/min triggers URGENT. "
        "Six minutes without a pulse clears any level. SERIOUS and URGENT stay active until that gap, even if flow slows.\n\n"
        f"Pi slow leak (optional) uses hourly uploads. /slow_on starts a fresh {period:g} h check. "
        f"It warns if every rolling {window:g} h window averages ≥{limit:g} L/h "
        f"and clears when one falls below that rate. /slow_off disables only this check.\n\n"
        "/status shows both detectors."
    )


def status_text(c, runtime, analysis, newest):
    try:
        from water_leak_monitor_esp import status_report
        esp = status_report(c)
    except Exception as exc:
        log(f"ESP status unavailable: {exc}")
        esp = "ESP32 — UNKNOWN (MQTT unavailable)"

    period = c.getfloat("slow_leak", "period_hours")
    if not runtime.get("slow_leak_enabled"):
        state = "DISABLED"
    elif not analysis or newest is None:
        state = "NO DATA"
    elif analysis.get("slow_ready"):
        state = "WARNING" if analysis["slow"] else "NORMAL"
        state += f"\nMinimum window average: {analysis['slow_min_rate']:.2f} L/h"
    elif runtime.get("slow_enabled_at") is None or analysis["slow_armed_h"] >= period:
        state = "INSUFFICIENT DATA"
    else:
        state = f"ARMING ({analysis['slow_armed_h']:.1f}/{period:g} h of data)"
    when = "none" if newest is None else datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M")
    return (f"WATER MONITOR STATUS\n\n{esp}\n\nRASPBERRY PI — SLOW LEAK\n"
            f"State: {state}\n{slow_rules(c)}\nLatest hourly upload: {when}")


def slow_summary(a):
    if a is None:
        return "slow=NO_DATA"
    if not a["slow_enabled"]:
        return "slow=OFF"
    if not a["slow_ready"]:
        return f'slow=ARMING({a["slow_armed_h"]:.1f}h)'
    return f'slow={a["slow"]}(min={a["slow_min_rate"]:.2f} L/h)'


def apply_slow_analysis(c, new_a, old_fired, last_alert):
    """Apply only the Pi slow-leak WARNING state."""
    fired = bool(new_a.get("slow"))

    if fired and not old_fired:
        tg.send(c, alert_text(c, new_a))
        last_alert = time.time()
    elif not fired:
        if old_fired and new_a.get("slow_ready"):
            tg.send(c, f"RASPBERRY PI — SLOW LEAK WARNING CLEARED\nMinimum window average: {new_a['slow_min_rate']:.2f} L/h")
        elif old_fired:
            tg.send(c, "RASPBERRY PI — SLOW LEAK STATUS UNKNOWN\nInsufficient data. Reminders paused.")
        last_alert = None

    return fired, last_alert


def run():
    log("Water PI slow-leak monitor starting")
    c = cfg_load()
    runtime = state_load(c)

    last_row = None
    slow_fired = False
    analysis = None
    last_alert = None

    while True:
        try:
            c = cfg_load()
            poll_s = c.getfloat("general", "poll_seconds")
            newest = latest_row_ts(c)

            # Hourly metering/counts is used only for the manually armed slow-leak detector.
            if newest is not None and (last_row is None or newest > last_row):
                new_a = analyse_slow(c, newest, runtime)
                slow_fired, last_alert = apply_slow_analysis(
                    c, new_a, slow_fired, last_alert
                )
                analysis = new_a
                last_row = newest
                log("New hourly data: " + slow_summary(new_a))

            # Telegram transport lives in water_telegram.py; this file only reacts to commands.
            commands, telegram_state_changed = tg.get_commands(c, runtime)
            if telegram_state_changed:
                state_save(c, runtime)

            for raw_cmd in commands:
                cmd = tg.normalise_command(raw_cmd)

                if cmd in ("/slow_on", "slow_on", "slow on"):
                    runtime["slow_leak_enabled"] = True
                    runtime["slow_enabled_at"] = time.time()
                    state_save(c, runtime)
                    tg.send(
                        c,
                        "Pi slow-leak detection ENABLED\n\n"
                        f"Fresh {c.getfloat('slow_leak', 'period_hours'):g} h observation starts now.\n"
                        f"Rate window: {c.getfloat('slow_leak', 'rate_window_hours'):g} h\n"
                        f"Threshold: {c.getfloat('slow_leak', 'minimum_rate_lph'):g} L/h"
                    )
                    if newest is not None:
                        analysis = analyse_slow(c, newest, runtime)
                        slow_fired, last_alert = apply_slow_analysis(
                            c, analysis, slow_fired, last_alert
                        )
                        log("Slow-leak detector enabled: " + slow_summary(analysis))

                elif cmd in ("/slow_off", "slow_off", "slow off"):
                    runtime["slow_leak_enabled"] = False
                    runtime["slow_enabled_at"] = None
                    state_save(c, runtime)
                    slow_fired = False
                    last_alert = None
                    tg.send(c, "Pi slow-leak detection DISABLED")
                    if newest is not None:
                        analysis = analyse_slow(c, newest, runtime)
                        log("Slow-leak detector disabled: " + slow_summary(analysis))

                elif cmd in ("/status", "status"):
                    tg.send(c, status_text(c, runtime, analysis, newest))

                elif cmd in ("/info", "info"):
                    tg.send(c, info_text(c))

                elif cmd in ("/help", "help"):
                    tg.send(
                        c,
                        "WATER MONITOR COMMANDS\n\n"
                        "/info - explain alarm triggers and how they clear\n"
                        "/status - show ESP32 and Pi slow-leak status\n"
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

                elif tg.plot_command_spec(cmd) is not None:
                    tg.start_plot_command(c, cmd, log)

            if slow_fired and analysis:
                rpt = warning_repeat_minutes(c)
                if rpt and (last_alert is None or time.time() - last_alert >= rpt * 60):
                    tg.send(c, alert_text(c, analysis, repeated=True))
                    last_alert = time.time()
                    log("Repeated slow-leak WARNING Telegram alert")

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
        tg.send(c, "Water PI slow-leak monitor test")
        print("Telegram test sent")
        return

    if args.once:
        ts = latest_row_ts(c)
        if ts is None:
            raise RuntimeError("No metering/counts rows found")
        print(slow_summary(analyse_slow(c, ts, runtime)))
        return

    run()


if __name__ == "__main__":
    main()
