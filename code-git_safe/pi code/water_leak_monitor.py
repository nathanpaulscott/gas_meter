import argparse
import configparser
import json
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime

CONFIG_FILE = "/home/pi/gasmon/water_monitor.ini"


def log(s):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), s, flush=True)


def cfg_load():
    c = configparser.ConfigParser()
    if not c.read(CONFIG_FILE):
        raise RuntimeError(f"Cannot read {CONFIG_FILE}")
    return c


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

    # Fetch one extra hour so the oldest hourly record can overlap the cutoff.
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


def slow_detector(c, bins, latest_ts):
    hours = c.getfloat("slow_leak", "window_hours")
    min_pulses = c.getint("slow_leak", "minimum_pulses")
    max_gap_limit = c.getfloat("slow_leak", "maximum_dry_gap_minutes")
    start = latest_ts - hours * 3600.0

    w = [(t, n) for t, n in bins if start <= t <= latest_ts]
    pulses = sum(n for _, n in w)
    active = [t for t, n in w if n > 0]
    if not active:
        return False, pulses, None

    # Include window boundaries when finding the longest period with no pulse.
    points = [start] + active + [latest_ts]
    max_gap = max(b - a for a, b in zip(points, points[1:])) / 60.0
    fired = pulses >= min_pulses and max_gap <= max_gap_limit
    return fired, pulses, max_gap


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

    # Use only the current trailing window and reject gaps caused by missing hourly data.
    w = w[-expected:]
    max_step = bin_min * 60.0 * 1.5
    if any((b[0] - a[0]) > max_step for a, b in zip(w, w[1:])):
        return False, 0.0

    pulses = sum(n for _, n in w)
    zeros = sum(1 for _, n in w if n == 0)
    rate = pulses * litres_per_pulse / duration_min
    fired = zeros <= allowed_zeros and rate >= min_lpm
    return fired, rate


def analyse(c, latest_ts):
    bins = load_bins(c, latest_ts)
    if not bins:
        raise RuntimeError("No water_counts data found")

    litres_per_pulse = c.getfloat("calibration", "litres_per_pulse")

    # Independent detectors.
    slow, slow_pulses, slow_gap = slow_detector(c, bins, latest_ts)
    sustained, sustained_rate = flow_detector(c, "sustained_flow", bins, latest_ts, litres_per_pulse)
    high, high_rate = flow_detector(c, "high_flow", bins, latest_ts, litres_per_pulse)

    # State machine: highest active detector wins.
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
        "slow_pulses": slow_pulses,
        "slow_gap": slow_gap,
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


def telegram(c, text):
    token_file = c["telegram"]["token_file"]
    with open(token_file, encoding="utf-8") as f:
        token = f.read().strip()

    chat_id = c["telegram"]["chat_id"].strip()
    if not token or not chat_id:
        raise RuntimeError("Telegram token/chat_id is empty")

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


def alert_text(c, a):
    state = a["state"]
    header = {
        "WARNING": "WATER LEAK WARNING",
        "SERIOUS": "*** SERIOUS WATER LEAK ***",
        "URGENT": "!!! URGENT WATER LEAK !!!",
    }[state]

    reasons = []
    if a["slow"]:
        gap = "?" if a["slow_gap"] is None else f'{a["slow_gap"]:.0f} min'
        reasons.append(f'Slow-leak pattern: {a["slow_pulses"]} pulses; max dry gap {gap}.')
    if a["sustained"]:
        reasons.append(f'Sustained-flow pattern: ~{a["sustained_rate"]:.1f} L/min.')
    if a["high"]:
        reasons.append(f'High-flow pattern: ~{a["high_rate"]:.1f} L/min.')

    rpt = repeat_minutes(c, state)
    when = datetime.fromtimestamp(a["latest_ts"]).strftime("%Y-%m-%d %H:%M")
    return (f"{header}\n\n" + "\n".join(reasons) +
            f"\n\nLatest meter upload: {when}\nRepeats every {rpt:g} min while this state persists.")


def summary(a):
    gap = "n/a" if a["slow_gap"] is None else f'{a["slow_gap"]:.1f}m'
    return (f'state={a["state"]} slow={a["slow"]}({a["slow_pulses"]} pulses,gap={gap}) '
            f'sustained={a["sustained"]}({a["sustained_rate"]:.2f} L/min) '
            f'high={a["high"]}({a["high_rate"]:.2f} L/min)')


def run():
    log("Water leak monitor starting")
    last_row = None
    state = None
    analysis = None
    last_alert = None

    while True:
        try:
            # Reload config continuously so config changes take effect without restarting.
            c = cfg_load()
            poll_s = c.getfloat("general", "poll_seconds")
            newest = latest_row_ts(c)

            # Reanalyse the full history only when a new normal hourly DB record appears.
            if newest is not None and (last_row is None or newest > last_row):
                new_a = analyse(c, newest)
                old_state = state
                analysis = new_a
                state = new_a["state"]
                last_row = newest
                log("New hourly data: " + summary(new_a))

                if old_state is None:
                    if state != "NORMAL":
                        telegram(c, alert_text(c, analysis))
                        last_alert = time.time()

                elif state != old_state:
                    if state == "NORMAL":
                        if c.getboolean("alerts", "send_clear", fallback=True):
                            telegram(c, f"WATER ALARM CLEARED\n\nPrevious state: {old_state}\nCurrent analysis: NORMAL")
                        last_alert = None
                    else:
                        telegram(c, alert_text(c, analysis))
                        last_alert = time.time()

            # Repeat Telegram alerts according to the current state between hourly uploads.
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

    if args.test_telegram:
        telegram(c, "Water Alarm test from Raspberry Pi")
        print("Telegram test sent")
        return

    if args.once:
        ts = latest_row_ts(c)
        if ts is None:
            raise RuntimeError("No metering/counts rows found")
        print(summary(analyse(c, ts)))
        return

    run()


if __name__ == "__main__":
    main()
