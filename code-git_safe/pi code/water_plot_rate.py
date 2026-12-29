#!/usr/bin/env python3
# /home/pi/gasmon/water_plot_rate.py
#
# Water pulses are read from the configured SQLite/MQTT log.
# Produces a time-series PNG and emails it to the configured recipient.
#
# COMMAND-LINE USAGE (no optional flags):
#   python3 water_plot_rate.py last48
#   python3 water_plot_rate.py last30
#   python3 water_plot_rate.py YYYY-MM-DD YYYY-MM-DD
#
# AUTOMATIC PLOT SELECTION BY REQUESTED DURATION:
#   Up to and including 10 days -> detailed flow rate: 100s resampling and
#                                  centred EMA of inferred inter-pulse rates.
#   More than 10 days           -> daily trend: centred 24h pulse-volume
#                                  average sampled every 15m, then light EMA.
#   Exactly 10 days uses the detailed mode. 'last48' uses detailed; 'last30'
#   uses daily trend. There are no command-line smoothing overrides.
#
# EXAMPLES:
#   python3 water_plot_rate.py 2026-11-01 2026-11-03  # 2 days: detailed
#   python3 water_plot_rate.py 2026-11-01 2026-11-11  # 10 days: detailed
#   python3 water_plot_rate.py 2026-11-01 2026-11-15  # 14 days: daily trend
#   python3 water_plot_rate.py 2026-01-01 2026-11-01  # 304 days: daily trend
#
# NOTES:
#   Explicit dates retain their existing interpretation: midnight UTC (08:00
#   Perth time). Custom date ranges have NO 31-day limit.
#   In daily mode, only complete centred 24h windows are plotted. The red
#   curve ends 12h before the requested end; the final 12h are shaded.
#   The blue raw-pulse underlay and reported totals cover the requested range.


import sys
import configparser
import sqlite3
import json
import os
import time
from datetime import datetime, timezone, timedelta
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates

import smtplib
import email


# ======================================================
# CONFIGURATION
# ======================================================

CONFIG_FILE = "/home/pi/gasmon/water_monitor.ini"
_cfg = configparser.ConfigParser()
if not _cfg.read(CONFIG_FILE):
    raise RuntimeError(f"Cannot read {CONFIG_FILE}")

DB_PATH = _cfg["general"]["db_path"]
TOPIC = _cfg["general"]["mqtt_topic"]
PULSE_LITRES = _cfg.getfloat("calibration", "litres_per_pulse")
PNG_FILE = "/home/pi/gasmon/water_plot_rate.png"

EMAIL_TO = _cfg.get("email", "to", raw=True)
EMAIL_ACCOUNT = _cfg.get("email", "account", raw=True)
SMTP_SERVER = "smtp.mail.yahoo.com"
SMTP_PORT = 465

#passwords are stored locally only...
###########################################
PASSWORD_FILE = "/home/pi/gasmon/yp.sec"
with open(PASSWORD_FILE, "r", encoding="utf-8") as f:
    EMAIL_PASSWORD = f.read().strip()
###########################################

LOCAL_TZ = timezone(timedelta(hours=8))  # Perth GMT+8
AUTO_DAILY_THRESHOLD_DAYS = 10  # <= 10 days: detailed; > 10 days: daily trend.

# Centered exponential moving-average settings.
# Pulse-derived rates are first treated as constant-rate intervals between
# consecutive pulses. Those intervals are resampled onto a regular time grid
# using duration-weighted overlap, then smoothed using a centered exponential
# weighted average. The smoother uses past and future samples.
RESAMPLE_GRID_S = 100.0       # 100 second grid. Try 300.0 for a calmer curve.
CENTERED_EMA_RADIUS = 8       # 8 before + current + 8 after = 17 samples.
CENTERED_EMA_DECAY = 2.0      # lower = more local; higher = flatter/smoother.

# Daily mode (automatic for ranges longer than 10 days):
# a pulse-based centred 24h mean followed by a light centred EMA.
# The last complete averaging window reaches the requested end time, but its
# centre (the last red point) is 12h before that end. Detail mode is unchanged.
DAILY_AVG_WINDOW_S = 24 * 3600.0
DAILY_AVG_GRID_S = 900.0       # 15-minute sample grid for the daily trend.
DAILY_EMA_RADIUS = 12         # Additional smoothing: +/- 3 hours at 15m/grid.
DAILY_EMA_DECAY = 4.0        # Exponential e-folding distance: 1 hour.

# Blue underlay mode.
#   "pulses"   = original raw DB pulse-count bins on a right-side y-axis
#   "raw_rate" = unsmoothed derived flow-rate grid on the main y-axis
UNDERLAY_MODE = "pulses"


# ======================================================
# ARGUMENT PARSING
# ======================================================

def parse_args(argv: Sequence[str]) -> Tuple[float, float, datetime, datetime]:
    """Interpret 'last48', 'last30', or two explicit YYYY-MM-DD dates."""
    args = list(argv)

    if len(args) == 1 and args[0].lower() == "last48":
        end_epoch = time.time()
        start_epoch = end_epoch - 48 * 3600
        start_dt = datetime.fromtimestamp(start_epoch, LOCAL_TZ)
        end_dt = datetime.fromtimestamp(end_epoch, LOCAL_TZ)
        return start_epoch, end_epoch, start_dt, end_dt

    if len(args) == 1 and args[0].lower() == "last30":
        end_epoch = time.time()
        start_epoch = end_epoch - 30 * 86400
        start_dt = datetime.fromtimestamp(start_epoch, LOCAL_TZ)
        end_dt = datetime.fromtimestamp(end_epoch, LOCAL_TZ)
        return start_epoch, end_epoch, start_dt, end_dt

    if len(args) == 2:
        try:
            start_dt = datetime.strptime(args[0], "%Y-%m-%d")
            end_dt = datetime.strptime(args[1], "%Y-%m-%d")
        except ValueError:
            print("Invalid date format. Use YYYY-MM-DD YYYY-MM-DD")
            raise SystemExit(1)

        if end_dt < start_dt:
            print("End date must be ≥ start date.")
            raise SystemExit(1)

        start_epoch = start_dt.replace(tzinfo=timezone.utc).timestamp()
        end_epoch = end_dt.replace(tzinfo=timezone.utc).timestamp()

        start_dt_local = datetime.fromtimestamp(start_epoch, LOCAL_TZ)
        end_dt_local = datetime.fromtimestamp(end_epoch, LOCAL_TZ)
        return start_epoch, end_epoch, start_dt_local, end_dt_local

    print(
        "Usage:\n"
        "  water_plot_rate.py last48\n"
        "  water_plot_rate.py last30\n"
        "  water_plot_rate.py <YYYY-MM-DD> <YYYY-MM-DD>"
    )
    raise SystemExit(1)


def select_smoothing_mode(start_epoch: float, end_epoch: float) -> str:
    """Use detailed EMA for <= 10 days, pulse-based daily trend for > 10."""
    span_days = (end_epoch - start_epoch) / 86400.0
    return "daily" if span_days > AUTO_DAILY_THRESHOLD_DAYS else "ema"


# ======================================================
# DATA FETCH
# ======================================================

def fetch_rows(db_path: str, topic: str, start_epoch: float, end_epoch: float) -> List[Tuple[float, str]]:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT timestamp, message
        FROM log
        WHERE topic = ?
          AND timestamp >= ?
          AND timestamp <= ?
        ORDER BY timestamp ASC
        """,
        (topic, start_epoch, end_epoch),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


# ======================================================
# BIN / PULSE RECONSTRUCTION
# ======================================================

def iter_bin_windows(row_end_epoch: float, counts: Sequence[int], bin_s: float) -> Iterable[Tuple[float, float, int]]:
    n_bins = len(counts)
    for i, count in enumerate(counts):
        bin_end = row_end_epoch - (n_bins - (i + 1)) * bin_s
        bin_start = bin_end - bin_s
        yield bin_start, bin_end, int(count)


def infer_pulse_times_in_bin(bin_start: float, bin_end: float, count: int) -> List[float]:
    if count <= 0:
        return []

    width = bin_end - bin_start
    if width <= 0:
        return []

    # Using sub-bin centres avoids placing pulses exactly on bin edges.
    # count=1 gives the bin centre. count=N spreads N pulses evenly inside the bin.
    return [
        bin_start + ((idx + 0.5) * width / count)
        for idx in range(count)
    ]


def build_inferred_pulse_epochs(rows: Sequence[Tuple[float, str]]) -> List[float]:
    pulse_epochs: List[float] = []

    for row_end_epoch, msg_json in rows:
        try:
            data = json.loads(msg_json)
            if "water_counts" not in data:
                continue
            counts = data["water_counts"]
            bin_s = float(data["bin_s"])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            print(f"Skipping bad row at {row_end_epoch}: {exc}")
            continue

        if not isinstance(counts, list) or bin_s <= 0:
            print(f"Skipping malformed row at {row_end_epoch}")
            continue

        for bin_start, bin_end, count in iter_bin_windows(row_end_epoch, counts, bin_s):
            pulse_epochs.extend(infer_pulse_times_in_bin(bin_start, bin_end, count))

    pulse_epochs.sort()
    return pulse_epochs


def build_raw_bin_count_series(rows: Sequence[Tuple[float, str]]) -> Tuple[List[datetime], List[int]]:
    """
    Build the original raw water-pulse bin-count series for underlay plotting.

    This is the direct DB/bin-count view: one timestamp per bin midpoint and
    one value equal to the number of pulses detected in that bin. It is kept
    separate from the derived flow-rate series because the units are different.
    """
    bin_times: List[datetime] = []
    bin_counts: List[int] = []

    for row_end_epoch, msg_json in rows:
        try:
            data = json.loads(msg_json)
            if "water_counts" not in data:
                continue
            counts = data["water_counts"]
            bin_s = float(data["bin_s"])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            print(f"Skipping bad row at {row_end_epoch}: {exc}")
            continue

        if not isinstance(counts, list) or bin_s <= 0:
            print(f"Skipping malformed row at {row_end_epoch}")
            continue

        for bin_start, bin_end, count in iter_bin_windows(row_end_epoch, counts, bin_s):
            midpoint_epoch = bin_start + (bin_end - bin_start) / 2.0
            bin_times.append(datetime.fromtimestamp(midpoint_epoch, tz=LOCAL_TZ))
            bin_counts.append(int(count))

    pairs = sorted(zip(bin_times, bin_counts))
    if not pairs:
        return [], []

    times, counts = zip(*pairs)
    return list(times), list(counts)


# ======================================================
# RATE DERIVATION
# ======================================================

def build_rate_intervals(pulse_epochs: Sequence[float]) -> Tuple[List[float], List[float], List[float]]:
    """
    Convert inferred pulse timestamps into constant-rate pulse intervals.

    Each consecutive pulse pair defines one interval [pulse_i, pulse_i+1].
    The rate over that full interval is one water pulse volume divided by the interval
    duration, expressed as L/min.
    """
    interval_starts: List[float] = []
    interval_ends: List[float] = []
    interval_rates: List[float] = []

    if len(pulse_epochs) < 2:
        return interval_starts, interval_ends, interval_rates

    prev = pulse_epochs[0]
    for now in pulse_epochs[1:]:
        dt_s = now - prev

        if dt_s > 0:
            rate_l_per_min = PULSE_LITRES * 60.0 / dt_s
            interval_starts.append(float(prev))
            interval_ends.append(float(now))
            interval_rates.append(float(rate_l_per_min))

        prev = now

    return interval_starts, interval_ends, interval_rates


def resample_rate_intervals_step(
    interval_starts: Sequence[float],
    interval_ends: Sequence[float],
    interval_rates: Sequence[float],
    grid_s: float = RESAMPLE_GRID_S,
) -> Tuple[List[datetime], List[float]]:
    """
    Resample constant-rate pulse intervals onto a regular time grid.

    Each pulse interval is treated as a step function. Each output grid value
    is the duration-weighted average rate over that grid cell. This avoids
    assigning interval rates to midpoints and linearly interpolating them.
    """
    if not interval_starts or not interval_ends or not interval_rates:
        return [], []

    if not (len(interval_starts) == len(interval_ends) == len(interval_rates)):
        raise ValueError("interval_starts, interval_ends, and interval_rates must have the same length")

    grid_s = float(grid_s)
    if grid_s <= 0:
        raise ValueError("grid_s must be > 0")

    start_epoch = float(interval_starts[0])
    end_epoch = float(interval_ends[-1])

    if end_epoch <= start_epoch:
        return [], []

    grid_starts = np.arange(start_epoch, end_epoch, grid_s, dtype=float)
    grid_ends = np.minimum(grid_starts + grid_s, end_epoch)
    grid_vals = np.zeros(len(grid_starts), dtype=float)

    for int_start, int_end, rate in zip(interval_starts, interval_ends, interval_rates):
        int_start = float(int_start)
        int_end = float(int_end)
        rate = float(rate)

        if int_end <= int_start:
            continue

        first_idx = max(0, int((int_start - start_epoch) // grid_s))
        last_idx = min(len(grid_starts) - 1, int((int_end - start_epoch) // grid_s))

        for idx in range(first_idx, last_idx + 1):
            overlap_start = max(int_start, grid_starts[idx])
            overlap_end = min(int_end, grid_ends[idx])
            overlap_s = overlap_end - overlap_start

            if overlap_s > 0:
                cell_duration_s = grid_ends[idx] - grid_starts[idx]
                grid_vals[idx] += rate * (overlap_s / cell_duration_s)

    grid_centres = grid_starts + (grid_ends - grid_starts) / 2.0
    grid_times = [datetime.fromtimestamp(float(t), tz=LOCAL_TZ) for t in grid_centres]
    return grid_times, [float(v) for v in grid_vals]


def centered_exponential_average(
    grid_times: Sequence[datetime],
    grid_vals: Sequence[float],
    radius: int = CENTERED_EMA_RADIUS,
    decay: float = CENTERED_EMA_DECAY,
) -> Tuple[List[datetime], List[float]]:
    """
    Smooth a regular-grid water flow-rate series using a centered exponential
    weighted average.

    For each point, the smoother looks both backward and forward by `radius`
    samples. Nearby samples receive more weight than distant samples.
    """
    if not grid_times or not grid_vals:
        return [], []

    if len(grid_times) != len(grid_vals):
        raise ValueError("grid_times and grid_vals must have the same length")

    y = np.array(grid_vals, dtype=float)
    n = len(y)

    if n < 3:
        return list(grid_times), [float(v) for v in y]

    radius = max(1, int(radius))
    decay = max(float(decay), 1e-9)

    offsets = np.arange(-radius, radius + 1, dtype=float)
    weights_full = np.exp(-np.abs(offsets) / decay)

    smooth = np.empty_like(y)

    for i in range(n):
        left = max(0, i - radius)
        right = min(n, i + radius + 1)

        # Slice the full symmetric weight vector to match the truncated data
        # window at the start/end of the series.
        w_left = radius - (i - left)
        w_right = radius + (right - i)
        weights = weights_full[w_left:w_right]
        vals = y[left:right]

        smooth[i] = float(np.sum(weights * vals) / np.sum(weights))

    return list(grid_times), [float(v) for v in smooth]


# ======================================================
# DAILY-MODE ROLLING AVERAGE
# ======================================================

def rolling_daily_average(
    pulse_epochs: Sequence[float],
    start_dt: datetime,
    end_dt: datetime,
    window_s: float = DAILY_AVG_WINDOW_S,
    grid_s: float = DAILY_AVG_GRID_S,
) -> Tuple[List[datetime], List[float]]:
    """Compute complete, centred pulse-volume rolling averages in L/min.

    Every result uses an entire `window_s` time window, including zero-usage
    periods. No partial windows are shown at the right edge: the last centre
    is end_dt - window_s/2, whose averaging window ends exactly at end_dt.
    This means the newest measured data ARE included, but the smoothed curve
    stops half a window before the rightmost x-axis timestamp.

    The caller retrieves an additional half-window of history before start_dt
    for complete left-edge windows (when those DB records are available).
    """
    if window_s <= 0 or grid_s <= 0:
        raise ValueError("window_s and grid_s must both be > 0")

    start_epoch = start_dt.timestamp()
    end_epoch = end_dt.timestamp()
    last_centre = end_epoch - window_s / 2.0
    if last_centre < start_epoch:
        return [], []

    grid = np.arange(start_epoch, last_centre, grid_s, dtype=float)
    grid = np.append(grid, last_centre)  # Include final complete window exactly.

    half_window = window_s / 2.0
    left_edges = grid - half_window
    right_edges = grid + half_window

    pulses = np.sort(np.asarray(pulse_epochs, dtype=float))
    counts = (
        np.searchsorted(pulses, right_edges, side="left")
        - np.searchsorted(pulses, left_edges, side="left")
    )
    rates = counts * PULSE_LITRES * 60.0 / window_s

    times = [datetime.fromtimestamp(float(t), tz=LOCAL_TZ) for t in grid]
    return times, [float(rate) for rate in rates]


# ======================================================
# PLOTTING
# ======================================================

def configure_time_axis(ax: plt.Axes, total_days: float, smoothing_mode: str = "ema") -> None:
    # Daily mode gets readable daily labels; detail mode keeps its old logic.
    if smoothing_mode == "daily":
        if total_days > 45:
            # Long custom ranges: automatically space labels to avoid clutter.
            ax.xaxis.set_major_locator(mdates.AutoDateLocator(tz=LOCAL_TZ, maxticks=15))
            ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b %Y", tz=LOCAL_TZ))
        else:
            # Keep the familiar one-label-per-day format of 'last30'.
            ax.xaxis.set_major_locator(mdates.DayLocator(interval=1, tz=LOCAL_TZ))
            ax.xaxis.set_minor_locator(mdates.HourLocator(byhour=[0, 12], tz=LOCAL_TZ))
            ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b", tz=LOCAL_TZ))
    elif total_days <= 2:
        ax.xaxis.set_major_locator(mdates.HourLocator(interval=1))
        ax.xaxis.set_minor_locator(mdates.MinuteLocator(byminute=[0, 15, 30, 45]))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d %H:%M", tz=LOCAL_TZ))
    elif total_days <= 5:
        ax.xaxis.set_major_locator(mdates.HourLocator(interval=2))
        ax.xaxis.set_minor_locator(mdates.MinuteLocator(byminute=[0, 30]))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d %H:%M", tz=LOCAL_TZ))
    else:
        ax.xaxis.set_major_locator(mdates.HourLocator(interval=6))
        ax.xaxis.set_minor_locator(mdates.HourLocator(interval=1))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d %H:%M", tz=LOCAL_TZ))


def style_xaxis_like_old_plot(
    fig: plt.Figure,
    ax_rate: plt.Axes,
    ax_secondary: Optional[plt.Axes] = None,
) -> None:
    """
    Force the bottom x-axis to behave like the old working plot.

    If a secondary axis exists for the raw pulse-count underlay, it must not
    own or draw x-axis labels. The primary rate axis always owns the vertical
    date labels.
    """
    if ax_secondary is not None:
        ax_secondary.tick_params(
            axis="x",
            which="both",
            bottom=False,
            top=False,
            labelbottom=False,
            labeltop=False,
        )

    ax_rate.tick_params(axis="x", which="major", labelrotation=90, labelsize=6, labelbottom=True)

    fig.canvas.draw()
    for label in ax_rate.get_xticklabels(which="major"):
        label.set_rotation(90)
        label.set_fontsize(6)
        label.set_horizontalalignment("center")
        label.set_verticalalignment("top")
        label.set_visible(True)


def underlay_description() -> str:
    mode = UNDERLAY_MODE.lower().strip()
    if mode == "pulses":
        return "raw water-pulse counts per bin"
    if mode == "raw_rate":
        return "unsmoothed resampled flow-rate grid"
    return f"unknown UNDERLAY_MODE={UNDERLAY_MODE!r}"


def plot_pulse_count_underlay(
    ax_rate: plt.Axes,
    raw_bin_times: Sequence[datetime],
    raw_bin_counts: Sequence[int],
    start_dt: datetime,
    end_dt: datetime,
) -> plt.Axes:
    """
    Plot the original DB pulse-count bins as a blue underlay on a secondary
    right-side y-axis.

    This is the original raw data view: count per bin, not derived flow rate.
    """
    ax_pulse = ax_rate.twinx()
    ax_pulse.set_zorder(1)
    ax_rate.set_zorder(2)
    ax_rate.patch.set_visible(False)

    if raw_bin_times and raw_bin_counts:
        pulse_times = [t for t, c in zip(raw_bin_times, raw_bin_counts) if c > 0]
        pulse_counts = [c for c in raw_bin_counts if c > 0]

        if pulse_times:
            ax_pulse.vlines(
                pulse_times,
                0,
                pulse_counts,
                linestyle="-",
                linewidth=1.0,
                alpha=0.25,
                color="blue",
                label="Raw water pulses per bin",
            )

        max_pulse_count = max(raw_bin_counts) if raw_bin_counts else 0
        ax_pulse.set_ylim(bottom=0, top=max(max_pulse_count * 1.15, 1.0))
    else:
        ax_pulse.set_ylim(bottom=0, top=1)

    ax_pulse.set_ylabel("Raw pulse count per bin")
    ax_pulse.set_xlim(left=start_dt, right=end_dt)
    return ax_pulse


def plot_unsmoothed_rate_underlay(
    ax_rate: plt.Axes,
    grid_times: Sequence[datetime],
    grid_vals: Sequence[float],
) -> None:
    """
    Plot the unsmoothed derived flow-rate grid as a blue underlay on the main
    flow-rate y-axis.

    This is not the raw DB count data. It is the duration-weighted regular-grid
    rate series before the centered EMA is applied.
    """
    if not grid_times or not grid_vals:
        return

    ax_rate.plot(
        grid_times,
        grid_vals,
        linestyle="-",
        linewidth=0.8,
        alpha=0.30,
        color="blue",
        label="Unsmoothed step-resampled rate grid",
    )


def plot_rate_series(
    interval_starts: Sequence[float],
    interval_ends: Sequence[float],
    interval_rates: Sequence[float],
    raw_bin_times: Sequence[datetime],
    raw_bin_counts: Sequence[int],
    start_dt: datetime,
    end_dt: datetime,
    total_water_m3: float,
    total_pulses: int,
    output_file: str,
    smoothing_mode: str = "ema",
    daily_pulse_epochs: Optional[Sequence[float]] = None,
) -> None:
    fig, ax_rate = plt.subplots(figsize=(14, 5))

    mode = UNDERLAY_MODE.lower().strip()
    if mode not in {"pulses", "raw_rate"}:
        raise ValueError('UNDERLAY_MODE must be "pulses" or "raw_rate"')

    ax_secondary: Optional[plt.Axes] = None

    if mode == "pulses":
        ax_secondary = plot_pulse_count_underlay(
            ax_rate=ax_rate,
            raw_bin_times=raw_bin_times,
            raw_bin_counts=raw_bin_counts,
            start_dt=start_dt,
            end_dt=end_dt,
        )

    if smoothing_mode == "daily":
        # Daily mode counts pulse volumes over 24h windows, independently
        # of the detailed mode's inter-pulse-rate model.
        daily_times, daily_vals = rolling_daily_average(
            daily_pulse_epochs if daily_pulse_epochs is not None else [],
            start_dt,
            end_dt,
            grid_s=DAILY_AVG_GRID_S,
        )
        # Use the existing exponential smoother with settings for the coarser
        # daily-trend grid. It smooths the *pulse-based mean*, not inter-pulse
        # rates, so daily volume accounting is preserved as the source signal.
        smooth_times, smooth_vals = centered_exponential_average(
            daily_times, daily_vals,
            radius=DAILY_EMA_RADIUS,
            decay=DAILY_EMA_DECAY,
        )

        if mode == "raw_rate" and interval_starts and interval_ends and interval_rates:
            grid_times, grid_vals = resample_rate_intervals_step(
                interval_starts, interval_ends, interval_rates,
            )
            plot_unsmoothed_rate_underlay(ax_rate, grid_times, grid_vals)

        ax_rate.plot(
            smooth_times,
            smooth_vals,
            linewidth=1.5,
            alpha=0.95,
            color="red",
            label="Centred 24h average + light EMA",
        )

        # The rightmost half-day is shaded rather than drawing misleading
        # partial-window averages. The final red point already includes all
        # measurements through the right-hand end of the plot.
        ax_rate.axvspan(
            end_dt - timedelta(seconds=DAILY_AVG_WINDOW_S / 2.0),
            end_dt,
            color="gray", alpha=0.10, linewidth=0,
            label="No complete centred window",
        )

        # A daily mean is much smaller than instantaneous peak rates.
        # Scale to the daily mean so the red line stays visible.
        max_y = max(smooth_vals, default=0.0)
        ax_rate.set_ylim(bottom=0, top=max_y * 1.10 if max_y > 0 else 1.0)
        ax_rate.set_xlim(left=start_dt, right=end_dt)

    elif smoothing_mode == "ema" and interval_starts and interval_ends and interval_rates:
        grid_times, grid_vals = resample_rate_intervals_step(
            interval_starts,
            interval_ends,
            interval_rates,
        )
        smooth_times, smooth_vals = centered_exponential_average(grid_times, grid_vals)

        if mode == "raw_rate":
            plot_unsmoothed_rate_underlay(ax_rate, grid_times, grid_vals)

        # Main visual line: centered exponential average on the regular-grid rate series.
        ax_rate.plot(
            smooth_times,
            smooth_vals,
            linewidth=1.5,
            alpha=0.95,
            color="red",
            label=f"Centered EMA, ±{CENTERED_EMA_RADIUS} samples",
        )

        max_y = max(max(interval_rates), max(grid_vals), max(smooth_vals))
        ymax = max_y * 1.10 if max_y > 0 else 1.0
        ax_rate.set_ylim(bottom=0, top=ymax)
        ax_rate.set_xlim(left=start_dt, right=end_dt)
    elif smoothing_mode == "ema":
        ax_rate.text(
            0.5,
            0.5,
            "Not enough pulses to derive a flow-rate series",
            ha="center",
            va="center",
            transform=ax_rate.transAxes,
        )
        ax_rate.set_ylim(bottom=0, top=1)
        ax_rate.set_xlim(left=start_dt, right=end_dt)
    else:
        raise ValueError('smoothing_mode must be "ema" or "daily"')

    total_days = max((end_dt.timestamp() - start_dt.timestamp()) / 86400.0, 1e-9)
    configure_time_axis(ax_rate, total_days, smoothing_mode=smoothing_mode)

    ax_rate.axhline(0, linewidth=0.8)
    ax_rate.set_ylabel("Flow rate (L/min)")
    ax_rate.set_title(
        f"Water Flow Rate – inferred from {PULSE_LITRES:g} L pulses\n"
        f"{start_dt.strftime('%Y-%m-%d %H:%M')} → {end_dt.strftime('%Y-%m-%d %H:%M')} (GMT+8)\n"
        f"Total usage: {total_water_m3 * 1000.0:.1f} L ({total_water_m3:.3f} m³)  |  Pulses: {total_pulses}"
    )

    handles_rate, labels_rate = ax_rate.get_legend_handles_labels()
    if ax_secondary is not None:
        handles_secondary, labels_secondary = ax_secondary.get_legend_handles_labels()
        handles = handles_rate + handles_secondary
        labels = labels_rate + labels_secondary
    else:
        handles = handles_rate
        labels = labels_rate

    if handles:
        ax_rate.legend(handles, labels, loc="upper right")

    style_xaxis_like_old_plot(fig, ax_rate, ax_secondary)
    plt.sca(ax_rate)
    plt.tight_layout()
    plt.savefig(output_file)
    plt.close(fig)
    print("SAVED PLOT:", output_file)


# ======================================================
# EMAIL
# ======================================================

def send_email(body: str, subj: str, files: Sequence[str], account: str, password: str) -> None:
    msg = email.message.EmailMessage()
    msg["From"] = account
    msg["To"] = EMAIL_TO
    msg["Subject"] = subj
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg.set_content(body)

    for fpath in files:
        with open(fpath, "rb") as f:
            msg.add_attachment(
                f.read(),
                maintype="application",
                subtype="octet-stream",
                filename=os.path.basename(fpath),
            )

    for attempt in range(5):
        try:
            with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT) as smtp:
                smtp.login(account, password)
                smtp.send_message(msg)
            print("EMAIL SENT OK")
            return
        except Exception as exc:
            print("EMAIL ERROR:", exc)
            if attempt == 3:
                os.system("sudo ifconfig wlan0 down")
                time.sleep(15)
                os.system("sudo ifconfig wlan0 up")
            time.sleep(10)

    print("FAILED TO SEND EMAIL")


# ======================================================
# MAIN
# ======================================================

def main() -> None:
    start_epoch, end_epoch, start_dt, end_dt = parse_args(sys.argv[1:])
    smoothing_mode = select_smoothing_mode(start_epoch, end_epoch)
    print(f"SMOOTHING MODE: {'daily' if smoothing_mode == 'daily' else 'detail'} (automatic)")

    rows = fetch_rows(DB_PATH, TOPIC, start_epoch, end_epoch)

    if not rows:
        print("NO DATA FOUND for requested date range.")
        raise SystemExit(1)

    pulse_epochs = build_inferred_pulse_epochs(rows)
    raw_bin_times, raw_bin_counts = build_raw_bin_count_series(rows)
    total_pulses = len(pulse_epochs)
    total_water_litres = total_pulses * PULSE_LITRES
    total_water_m3 = total_water_litres / 1000.0

    interval_starts, interval_ends, interval_rates = build_rate_intervals(pulse_epochs)

    daily_pulse_epochs: Optional[List[float]] = None
    if smoothing_mode == "daily":
        # Fetch 12h of history for correctly centred averages at the left edge.
        # Original rows and pulse totals stay exactly as before.
        extra_rows = fetch_rows(
            DB_PATH, TOPIC, start_epoch - DAILY_AVG_WINDOW_S / 2.0, start_epoch,
        )
        extra_rows = [row for row in extra_rows if row[0] < start_epoch]
        daily_pulse_epochs = build_inferred_pulse_epochs(extra_rows + rows)

    plot_rate_series(
        interval_starts=interval_starts,
        interval_ends=interval_ends,
        interval_rates=interval_rates,
        raw_bin_times=raw_bin_times,
        raw_bin_counts=raw_bin_counts,
        start_dt=start_dt,
        end_dt=end_dt,
        total_water_m3=total_water_m3,
        total_pulses=total_pulses,
        output_file=PNG_FILE,
        smoothing_mode=smoothing_mode,
        daily_pulse_epochs=daily_pulse_epochs,
    )

    smoothing_details = (
        f"\nCentred rolling average: {DAILY_AVG_WINDOW_S / 3600:g} hours (pulse-based)"
        f"\nDaily trend grid: {DAILY_AVG_GRID_S / 60:g} minutes"
        f"\nDaily EMA: +/-{DAILY_EMA_RADIUS * DAILY_AVG_GRID_S / 3600:g} hours,"
        f" decay={DAILY_EMA_DECAY:g} samples"
        "\nFinal centred average is plotted 12 hours before the end;"
        " its window includes measurements through the end."
        if smoothing_mode == "daily"
        else f"\nResample grid: {RESAMPLE_GRID_S / 60:.1f} minutes"
             f"\nCentered EMA radius: ±{CENTERED_EMA_RADIUS} samples"
             f"\nCentered EMA decay: {CENTERED_EMA_DECAY:.1f}"
    )

    body = (
        "\nWater Flow Rate Chart"
        f"\nRange: {start_dt.strftime('%Y-%m-%d %H:%M')} → {end_dt.strftime('%Y-%m-%d %H:%M')}"
        f"\nTotal usage: {total_water_m3 * 1000.0:.1f} L ({total_water_m3:.3f} m³)"
        f"\nPulses: {total_pulses}"
        f"{smoothing_details}"
        f"\nUnderlay: {underlay_description()}"
        "\nPulse timing within each bin is inferred by even spacing."
        "\n"
    )

    send_email(
        body=body,
        subj=f"Water Flow Rate – {start_dt.date()} to {end_dt.date()}",
        files=[PNG_FILE],
        account=EMAIL_ACCOUNT,
        password=EMAIL_PASSWORD,
    )

    print("DONE.")


if __name__ == "__main__":
    main()
