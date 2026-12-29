# Gas + Water Meter Pulse Logger & Flow-Rate Plotting System

*A full end-to-end residential gas- and water-meter pulse logger using an ESP32, MQTT, SQLite storage, automatic flow-rate plots, Telegram control, and water-leak alarms.*

---

## Overview

This project monitors both a residential **gas meter** and a residential **mechanical water meter** using Hall-effect sensors connected to one ESP32.

The ESP32 has two distinct responsibilities:

1. **Normal metering telemetry** — accumulate gas and water pulses into 5-minute bins and publish both channels once per hour on `metering/counts`.
2. **Immediate water-leak detection** — independently track each continuous water-flow episode using elapsed time and inferred volume, and publish leak-state changes immediately on `metering/leak`.

The Raspberry Pi runs Mosquitto, logs the normal hourly metering data to SQLite, produces gas/water plots, runs the optional long-term slow-leak detector, receives immediate ESP leak alarms, and delivers Telegram alerts.

The leak architecture is deliberately split by responsibility:

```text
ESP32
    ├── hourly metering/counts
    │       └── Pi / SQLite / plots / optional slow-leak WARNING
    │
    └── immediate retained metering/leak
            └── Pi ESP alarm monitor / SERIOUS / URGENT
```

The ESP32 does **not** require a real date/time clock for leak detection. It uses monotonic elapsed time only. The Raspberry Pi is the authoritative source for wall-clock date/time.

### Main system components

- **ESP32 DevKit-C / DevKit-C V4**
- **Gas Hall sensor:** Allegro A3213-family digital Hall switch
- **Water Hall sensor:** Allegro A3213-family digital Hall switch
- **Gas sensor input:** ESP32 GPIO34
- **Water sensor input:** ESP32 GPIO35
- **Mosquitto MQTT broker** on Raspberry Pi
- **SQLite database** on Raspberry Pi
- **Python MQTT logger:** `mqtt_logger.py`
- **Gas plotting script:** `gas_plot_rate.py`
- **Water plotting script:** `water_plot_rate.py`
- **Pi slow-leak monitor:** `water_leak_monitor_pi.py`
- **ESP leak MQTT/alert monitor:** `water_leak_monitor_esp.py`
- **Shared Telegram helper:** `water_telegram.py`
- **Central water configuration:** `water_monitor.ini`
- **Persistent Pi slow-leak/Telegram state:** `water_monitor_state.json`
- **Legacy Python IMAP listener** for email-triggered commands
- **Cron jobs** for automatic daily charts
- **Separate systemd services** for the Pi slow-leak monitor and ESP leak alarm monitor

### Pulse scaling

```text
Gas:
1 pulse = 0.01 m³

Water:
current working calibration = 3.055 L/pulse
```

The water value is an **empirical whole-system calibration**, not a factory constant. The A3213 installation can see multiple magnetic threshold crossings per mechanical register revolution, so the conversion must come from physical-meter comparison:

```text
litres_per_pulse =
physical_meter_change_litres / logged_water_pulses
```

The current working value is stored centrally in `water_monitor.ini`. The water plotter and Pi slow-leak detector read that value. The ESP also carries the same `3.055 L/pulse` constant because it must infer leak-event volume locally.

---

# System Architecture

```text
                         GAS METER
                    magnetic digit-wheel
                             │
                             ▼
                        A3213 Hall
                             │ GPIO34
                             ▼
                    ┌──────────────────┐
                    │      ESP32       │
                    │ gas   -> GPIO34  │
                    │ water -> GPIO35  │
                    └──────────────────┘
                             ▲
                             │ GPIO35
                             │ ~20 m CAT5
                             │
                        A3213 Hall
                             ▲
                             │
                  WATER METER PROBE PORT
                  mechanical volumetric meter


             NORMAL TELEMETRY PATH
             =====================

ESP32
  │
  │ hourly, non-retained
  │ metering/counts
  ▼
Mosquitto on Raspberry Pi
  │
  ▼
mqtt_logger.py
  │
  ▼
SQLite mqtt_log.db
  ├── gas_plot_rate.py
  ├── water_plot_rate.py
  └── water_leak_monitor_pi.py
          │
          └── optional manually armed slow-leak WARNING


             IMMEDIATE LEAK PATH
             ===================

Water pulses
  │
  ▼
ESP32 event-based leak detector
  │
  │ retained state change
  │ metering/leak
  ▼
Mosquitto on Raspberry Pi
  │
  ▼
water_leak_monitor_esp.py
  │
  ├── SERIOUS
  ├── URGENT
  └── CLEAR
        │
        ▼
water_telegram.py
        │
        ▼
Telegram
```

The two leak paths are intentionally independent:

- **Pi slow-leak monitoring** analyses stored hourly `water_counts` history and is intended for very small background leakage while the house is deliberately quiet.
- **ESP leak monitoring** operates locally from live water pulses and does not wait for the hourly upload.

`water_telegram.py` contains the shared Telegram transport and plot-command helpers. It is imported by the two monitor programs; it is not a separate daemon.

The realtime pulse-debug topic is useful for commissioning but is not part of either leak decision path.

---

# 1. Gas Meter Hardware

## Hall Sensor

The gas meter uses an **Allegro A3213-family digital Hall-effect switch** mounted close to the magnetic digit-wheel path.

Important behaviour:

- Digital output, not analog.
- Output is normally HIGH through the pull-up resistor.
- Output switches LOW when sufficient magnetic field is present.
- ESP32 detects the pulse using a **FALLING-edge interrupt**.
- One gas pulse represents **0.01 m³**.
- A3213 is pole-independent / omnipolar.

## A3213 SIP pinout

Looking at the **front / branded / bevelled face**, pins pointing downward:

```text
       FRONT / BRANDED / BEVELLED FACE

            ┌───────────────┐
            │     A3213     │
            └───────────────┘
               │    │    │
               │    │    └── Pin 3: VOUT
               │    └─────── Pin 2: GND
               └──────────── Pin 1: VDD

             left → right:
             VDD, GND, VOUT
```

Do not assume this physical order for another A3213 package type.

## Gas wiring

```text
A3213 VDD   -> ESP32 3V3
A3213 GND   -> ESP32 GND
A3213 VOUT  -> ESP32 GPIO34

10 kΩ pull-up:
GPIO34/VOUT node -> 3.3 V

0.1 µF / 100 nF bypass capacitor:
A3213 VDD -> A3213 GND
```

Gas sensor schematic:

```text
                    3.3 V
                      │
                     10k
                      │
A3213 VOUT ------------+---------------- GPIO34

A3213 VDD -------------------------------- 3.3 V
A3213 GND -------------------------------- GND

A3213 VDD --------||-------- A3213 GND
                 100 nF
```

### Gas input notes

- GPIO34 is input-only.
- GPIO34 has no useful internal pull-up.
- The external 10 kΩ pull-up is therefore required.
- Sensor supply is 3.3 V.
- The bypass capacitor should be physically near the sensor.
- The gas installation has already proven reliable with this arrangement.

---

# 2. Water Meter Hardware

## Water meter type

The water meter is an older **mechanical volumetric domestic water meter**, similar to the Kent / Elster / Honeywell V100 / PSM family.

The exact meter model has not been positively identified, so this README deliberately treats the meter as a **generic compatible volumetric mechanical meter with a factory pulse-probe socket** rather than claiming an exact model.

These meter families commonly contain:

- a mechanical roller register,
- a small internal rotating magnet associated with the register,
- a narrow factory hole / socket intended for a retrofit reed-switch pulse probe.

The original factory probe is commonly referred to as a **T-Probe / T110-style pulse probe**.

## Factory probe hole

The useful feature of this meter is the existing **narrow pulse-probe hole next to the counter/register**.

The factory plastic protective plug was removed and the A3213 Hall sensor was inserted into this existing probe cavity.

Practical measurements from this installation:

```text
Probe-hole inside diameter: approximately 5 mm
Probe-hole depth: roughly 50–60 mm
Hall insertion target used: approximately 30 mm initially
```

The hole is much too narrow for a normal perfboard assembly, so only the Hall sensor body and thin wires are inserted into the bore.

## Water Hall probe construction

The A3213 was turned into a slim probe:

```text
A3213 Hall body
     │
     ├── three thin insulated wires
     │
     └── heat-shrink insulation
```

The sensor is pushed into the existing pulse-probe socket.

Important practical details:

- The bare A3213 package is approximately the right size to fit the narrow bore.
- A normal perfboard does not fit.
- Thin wires are soldered directly to the sensor pins.
- Heat-shrink is used to insulate the sensor and joints.
- A non-magnetic stiffener can be included if needed.
- Do not use a steel stiffening rod near the Hall sensor.
- Plastic, nylon or fibreglass is preferable.

## Sensor orientation in the water-meter hole

The A3213 senses magnetic field perpendicular to its Hall element.

For the SIP package used here, the **front / branded / bevelled face** is the preferred sensing face.

The probe is inserted so that this face is oriented inward toward the internal meter register / magnet path as well as practical.

The exact insertion depth is empirical because the Hall switch is not mechanically identical to the original reed probe.

The sensor was tested with an external magnet before insertion, then installed in the factory probe cavity. After installation it successfully detected real water usage.

---

# 3. Water Sensor Electrical Wiring

The water meter is approximately **20 m away from the ESP32**, so the Hall output is carried over CAT5 twisted-pair cable.

The final water-input circuit is:

```text
                                  3.3 V
                                    │
                                   4.7k
                                    │
Hall VOUT ==========================+── 1k ──+── GPIO35
              ~20 m CAT5                   │
                                          47 nF
                                           │
                                          GND
```

At the Hall sensor:

```text
A3213 VDD  -> 3.3 V over CAT5
A3213 GND  -> GND over CAT5
A3213 VOUT -> signal pair over CAT5

100 nF bypass capacitor:
VDD -> GND
```

Because the physical probe must stay extremely narrow, the 100 nF bypass capacitor is located a few centimetres back from the actual Hall body rather than directly against the package.

That is acceptable for this very slow pulse application.

## Why the water circuit differs from the gas circuit

Gas uses:

```text
10 kΩ pull-up
no extra GPIO-side RC filter
```

Water uses:

```text
4.7 kΩ pull-up
1 kΩ series resistor
47 nF GPIO-to-ground capacitor
```

The water run is much longer, so the lower pull-up resistance and RC input filtering provide a more robust signal over the cable.

## CAT5 allocation

A practical cable allocation is:

```text
Twisted pair 1:
Hall VOUT
GND

Twisted pair 2:
3.3 V
GND
```

The ground conductors are common at both ends.

This arrangement gives:

- one twisted pair carrying signal + return,
- one twisted pair carrying supply + return,
- low loop area,
- good immunity to induced noise.

The Hall sensor current is very low, so voltage drop over ~20 m of CAT5 is negligible for this application.

The 20 m run has been bench-tested and operates correctly.

---

# 4. Permanent Water Cable Route

The water meter is located in the lawn, while the ESP32 is near the house / electricity-meter area where mains-derived power and Wi-Fi are available.

The permanent run crosses:

- the side-of-house area,
- paving / concrete,
- lawn,
- the final approach to the water meter.

A useful route identified at the concrete area is an existing approximately **8–10 mm-wide slab joint**.

The installed/proven approach is:

1. Clear the slab joint.
2. Recess a small protective tube / conduit into the joint.
3. Place the CAT5 inside the tube.
4. Bury the tube roughly 20–30 mm below the surface where practical.
5. Backfill and/or seal the upper part of the joint.

For the lawn, the cable was routed through a narrow trench/protective path and buried below normal gardening and mowing disturbance.

The cable should not simply be left as exposed bare indoor CAT5 where it can be cut, crushed, UV-damaged or waterlogged.

A small flexible polyethylene / irrigation / pneumatic-style tube is suitable if its inside diameter comfortably accepts the CAT5.

If the slab joint is sealed, use an exterior flexible joint sealant rather than rigid mortar.

---

# 5. ESP32 Inputs

Current input allocation:

```text
GPIO34 -> gas Hall sensor
GPIO35 -> water Hall sensor
```

Both channels are independent.

Each has its own:

- ISR,
- pulse counter,
- debounce timing,
- hourly total,
- 5-minute count array.

Both gas and water currently use a 500 ms ISR debounce. Water commissioning showed that repeated water events separated by seconds or tens of seconds are real magnetic threshold crossings, not switch bounce, so increasing debounce is not an appropriate fix for those events.

---

# 6. MQTT Topics and Payloads

The ESP32 currently defines three MQTT topics:

| Topic | Purpose | Retained | Normal status |
|---|---|---:|---|
| `metering/counts` | Hourly gas + water telemetry | No | Active |
| `metering/leak` | Current ESP leak alarm state | Yes | Active |
| `metering/debug/pulse` | Individual pulse troubleshooting stream | No | Disabled unless debug mode is enabled |

## Hourly telemetry: `metering/counts`

Gas and water are published together on:

```text
metering/counts
```

This remains the normal historical telemetry topic for backward compatibility with the existing logger/database structure.

The publish is **non-retained**. Mosquitto does not maintain a current retained value for this topic; historical storage is handled by the Pi SQLite logger.

Example payload:

```json
{
  "device": "esp32_gas1",
  "idx": 12,
  "rssi": -64,
  "bin_s": 300,
  "total": 8,
  "counts": [1,0,6,0,0,0,0,0,0,0,0,1],
  "water_total": 3,
  "water_counts": [0,1,1,0,0,0,0,0,0,0,0,1]
}
```

Meaning:

```text
bin_s
    bin duration in seconds

counts
    gas pulse counts, left-to-right chronological

total
    total gas pulses represented by this upload

water_counts
    water pulse counts, left-to-right chronological

water_total
    total water pulses represented by this upload
```

The arrays contain **12 × 5-minute bins = 1 hour**.

The array order is chronological:

```text
index 0  = first 5-minute interval
index 1  = next interval
...
index 11 = final 5-minute interval before upload
```

## Immediate leak state: `metering/leak`

The ESP32 publishes leak-state transitions immediately to:

```text
metering/leak
```

This topic is **retained**:

```cpp
client.publish(MQTT_LEAK_TOPIC, json, true);
```

Retained MQTT does **not** accumulate an unlimited history. Mosquitto keeps only the **latest retained message for this topic** and replaces it on the next retained publish.

Possible states are:

```text
CLEAR
SERIOUS
URGENT
```

Example alarm payload:

```json
{
  "device": "esp32_gas1",
  "state": "SERIOUS",
  "duration_min": 46.20,
  "volume_l": 58.05,
  "avg_lpm": 1.256,
  "pulses": 19,
  "litres_per_pulse": 3.055,
  "episode_gap_s": 360
}
```

The retained state allows `water_leak_monitor_esp.py` to reconnect or restart and immediately learn the most recently published ESP leak state.

A normal household water-use episode that never becomes an alarm does **not** generate `metering/leak` traffic. `CLEAR` is published when a previously active ESP alarm episode ends.

---

# 7. Debug Pulse Topic

When the ESP32 is deliberately placed into realtime pulse-debug mode it publishes individual pulse events to:

```text
metering/debug/pulse
```

Example water event:

```json
{
  "device": "esp32_gas1",
  "meter": "water",
  "pulse": 1,
  "bin": 0,
  "time_us": 117430881,
  "uptime_ms": 117473
}
```

The `meter` field identifies:

```text
gas
water
```

This topic is **non-retained** and is intended only for commissioning/troubleshooting.

Normal configuration:

```cpp
#define LIVE_PULSE_DEBUG_ENABLED false
```

When disabled, this topic produces no normal traffic.

The `time_us` and `uptime_ms` fields are **elapsed-time values**, not real wall-clock timestamps.

---

# 8. Raspberry Pi / SQLite

Database:

```text
/home/pi/gasmon/mqtt_log.db
```

Logger:

```text
/home/pi/gasmon/mqtt_logger.py
```

Schema:

```sql
CREATE TABLE log (
    timestamp REAL,
    topic TEXT,
    message TEXT
);
```

The Raspberry Pi logger does not need separate gas and water tables.

Both channels are stored together in the hourly `metering/counts` JSON message.

Gas and water are separated later by JSON key:

```text
gas   -> counts
water -> water_counts
```

The normal logger path records the complete `metering/counts` message unchanged. The immediate `metering/leak` alarm path does not depend on SQLite; `water_leak_monitor_esp.py` subscribes directly to Mosquitto.

Useful live check:

```bash
mosquitto_sub -h localhost -t metering/counts -v
```

Recent rows:

```bash
sqlite3 -header -column /home/pi/gasmon/mqtt_log.db \
"select datetime(timestamp, 'unixepoch', 'localtime') as time, topic, message
 from log
 order by timestamp desc
 limit 5;"
```

---

# 9. Gas Plotting

Script:

```text
/home/pi/gasmon/gas_plot_rate.py
```

Output:

```text
/home/pi/gasmon/gas_plot_rate.png
```

Gas pulse constant:

```text
1 pulse = 0.01 m³
```

Gas Y-axis:

```text
Flow rate (m³/hour)
```

The plotter:

```text
raw 5-minute pulse-count bins
→ inferred pulse timestamps
→ pulse-to-pulse constant-rate intervals
→ duration-weighted regular-grid resampling
→ centered exponential moving average
→ flow-rate chart
```

Current smoothing settings:

```python
RESAMPLE_GRID_S = 100.0
CENTERED_EMA_RADIUS = 8
CENTERED_EMA_DECAY = 2.0
UNDERLAY_MODE = "pulses"
```

---

# 10. Water Plotting

Script:

```text
/home/pi/gasmon/water_plot_rate.py
```

Output:

```text
/home/pi/gasmon/water_plot_rate.png
```

The water plotter mirrors the gas plotter but reads:

```text
water_counts
```

instead of:

```text
counts
```

Water calibration is **not hard-coded in the plotter**. It is read from:

```text
/home/pi/gasmon/water_monitor.ini
```

Current configuration:

```ini
[calibration]
litres_per_pulse = 3.055
```

The plotter also reads the database path and MQTT topic from the same INI.

Plot-specific smoothing remains local to `water_plot_rate.py`:

```python
RESAMPLE_GRID_S = 100.0
CENTERED_EMA_RADIUS = 8
CENTERED_EMA_DECAY = 2.0
UNDERLAY_MODE = "pulses"
```

Water Y-axis:

```text
Flow rate (L/min)
```

The pulse-to-pulse rate calculation is:

```text
rate_L_per_min =
litres_per_pulse × 60 / pulse_interval_seconds
```

At the current 3.055 L/pulse calibration, for example:

```text
1 pulse every 60 s    ≈ 3.055 L/min
1 pulse every 183.3 s ≈ 1.00 L/min
```

The plotted curve is derived from inferred pulse-to-pulse timing and smoothing rather than simply plotting the 5-minute bin counts. The raw underlay remains useful for checking the stored data.

---

# 11. Water Pulse Calibration

The factory probe documentation is useful for understanding the mechanical register, but the installed A3213 Hall sensor is **not equivalent to the factory reed probe**. Its final position can detect multiple magnetic threshold crossings during one mechanical revolution.

Commissioning at the final sensor position commonly showed several Hall events per 10 L register revolution, and occasional crossings can be missed. For that reason, the software uses an empirical whole-system calibration rather than assuming the factory probe pulse value.

An earlier clean field comparison produced:

```text
physical meter change = 132.0 L
logged Hall pulses     = 47

132.0 / 47 = 2.8085 L/pulse
```

That earlier result established the approximate scale but is no longer the active software value.

The **current working calibration** is:

```ini
[calibration]
litres_per_pulse = 3.055
```

The ESP leak detector also uses:

```cpp
#define WATER_LITRES_PER_PULSE 3.055f
```

These two values should remain synchronized.

For future calibration improvement:

1. Record the physical water-meter reading.
2. Leave the logger running over a long interval, preferably several hundred litres or more.
3. Record the new physical meter reading.
4. Sum the Hall pulses over exactly the same interval.
5. Calculate:

```text
litres_per_pulse =
physical_meter_change_litres / logged_water_pulses
```

Then update:

```text
/home/pi/gasmon/water_monitor.ini
```

and the matching ESP constant before recompiling/flashing the ESP.

The water plotter and Pi slow-leak detector obtain the value from `water_monitor.ini`; the ESP requires its own local copy because it must infer leak-event volume even when Wi-Fi is off.

---

# 12. Water Leak Monitoring + Telegram Control

The leak system is deliberately split into two independent detectors and a shared Telegram helper.

## Files

```text
/home/pi/gasmon/water_leak_monitor_pi.py
/home/pi/gasmon/water_leak_monitor_esp.py
/home/pi/gasmon/water_telegram.py
/home/pi/gasmon/water_monitor.ini
/home/pi/gasmon/water_monitor_state.json
/home/pi/gasmon/telegram.sec
```

Responsibilities:

```text
water_leak_monitor_pi.py
    Pi-side optional slow-leak WARNING detector only
    reads historical metering/counts data from SQLite
    owns Telegram command polling (/slow_on, /slow_off, plots, etc.)

water_leak_monitor_esp.py
    immediate ESP alarm listener only
    subscribes directly to metering/leak
    handles CLEAR / SERIOUS / URGENT
    handles SERIOUS/URGENT Telegram repeats

water_telegram.py
    shared Telegram API transport
    send text
    send photos
    receive commands
    plot-command helpers
```

The old combined `water_leak_monitor.py` architecture is obsolete and should not be run alongside these split monitors.

## Required Python MQTT package

`water_leak_monitor_esp.py` uses Paho MQTT directly:

```bash
sudo apt update
sudo apt install python3-paho-mqtt
```

Verification:

```bash
python3 -c "import paho.mqtt.client as mqtt; print('Paho OK')"
```

## MQTT broker configuration

Mosquitto runs on the Raspberry Pi.

Pi-side ESP monitor configuration:

```ini
[mqtt]
broker = localhost
port = 1883
keepalive_seconds = 60
client_id = water-leak-monitor-esp
leak_topic = metering/leak
```

Current broker listener configuration is compatible with this:

```text
listener 1883
allow_anonymous true
```

The ESP connects to the Pi's LAN address on the same port; the Pi-side Python service uses `localhost`.

## Two independent leak detectors

### 1. ESP immediate detector: SERIOUS / URGENT

This detector runs completely on the ESP32 from live water-meter pulses.

It does **not** use the 5-minute bins and does **not** wait for the hourly telemetry upload.

A flow episode starts when water pulses begin. The ESP tracks:

```text
episode start
latest pulse
pulse count
inferred volume
elapsed duration
average L/min
```

Volume:

```text
volume_l =
episode_pulses × 3.055 L
```

Average flow:

```text
avg_lpm =
volume_l / elapsed_minutes
```

The episode ends after:

```text
6 minutes with no accepted water pulse
```

Current thresholds:

```text
SERIOUS
    episode duration >= 45 minutes
    AND average flow >= 1.0 L/min

URGENT
    episode duration >= 45 minutes
    AND average flow >= 5.0 L/min
```

Within one episode, alarm severity is monotonic:

```text
CLEAR -> SERIOUS -> URGENT
```

It does not downgrade from SERIOUS back to CLEAR merely because the running average later drops. The alarm clears when the flow episode actually ends.

When the state changes, the ESP immediately wakes/connects Wi-Fi/MQTT as required and publishes a retained state message to:

```text
metering/leak
```

Possible published states:

```text
SERIOUS
URGENT
CLEAR
```

A normal non-alarm household water-use episode produces no leak-state publication.

### ESP timing model

The ESP has **no reliable wall-clock/time-of-day source** and does not need one for leak detection.

All ESP leak timing uses monotonic elapsed time from:

```cpp
esp_timer_get_time()
```

Therefore the ESP can reliably determine:

```text
45 minutes elapsed
6 minutes since last pulse
episode duration
```

without knowing the date or time of day.

The ESP payload intentionally reports durations/rates/volumes rather than claiming a real timestamp.

The Raspberry Pi is the authoritative source for real wall-clock date/time.

### 2. Pi slow-leak detector: WARNING

The slow-leak detector remains on the Pi because it is fundamentally a long-history analysis.

It is implemented only in:

```text
water_leak_monitor_pi.py
```

and uses historical `metering/counts` records from SQLite.

Slow-leak detection is **manual and disabled by default** because normal household activity and the evaporative cooler can resemble tiny continuous water consumption.

Configuration:

```ini
[slow_leak]
default_enabled = no
period_hours = 24
rate_window_hours = 3
minimum_rate_lph = 0.8
```

When `/slow_on` is sent, the Pi starts a **fresh 24-hour observation period**.

After 24 hours of eligible data:

1. Take the most recent 24 hours.
2. Slide a 3-hour window through it in 5-minute steps.
3. Convert each 3-hour pulse total to L/hour.
4. Find the **minimum** 3-hour rate across the full 24 hours.
5. Trigger `WARNING` only if that minimum never drops below `0.8 L/hour`.

Conceptually:

```text
minimum rolling 3-hour rate >= 0.8 L/h
for the full 24-hour observation
        -> WARNING
```

At `3.055 L/pulse`, one pulse in a 3-hour window corresponds to:

```text
3.055 / 3 ≈ 1.02 L/h
```

The detector is intentionally conservative.

## ESP alarm listener on the Pi

`water_leak_monitor_esp.py` subscribes directly to:

```text
metering/leak
```

It does **not** read SQLite and does **not** recalculate whether a serious leak exists.

The ESP has already made that decision.

Paho MQTT runs its network loop in a background thread:

```python
client.connect_async(broker, port, keepalive)
client.loop_start()
```

When a message arrives, `on_message()`:

1. Parses the JSON.
2. Accepts only `CLEAR`, `SERIOUS`, or `URGENT`.
3. Passes the event directly to `EspLeakMonitor.handle_event()`.

There is no intermediate event queue.

The main Python thread simply checks once per second whether an existing SERIOUS/URGENT alarm is due for another Telegram repeat.

## Retained leak state

`metering/leak` is deliberately retained.

Mosquitto keeps only **one latest retained message for the topic**, not a history.

This means a Pi monitor restart normally behaves as:

```text
service starts
    ↓
subscribes to metering/leak
    ↓
Mosquitto immediately sends latest retained state
    ↓
CLEAR / SERIOUS / URGENT is restored
```

This is why the leak-state topic should remain retained.

## Telegram alert repeat timing

```ini
[alerts]
warning_repeat_minutes = 60
serious_repeat_minutes = 10
urgent_repeat_minutes = 1
```

Ownership is split:

```text
WARNING repeats
    -> water_leak_monitor_pi.py

SERIOUS / URGENT repeats
    -> water_leak_monitor_esp.py
```

When the ESP sends `CLEAR`, the ESP monitor stops SERIOUS/URGENT repeats immediately.

## Telegram commands

Only `water_leak_monitor_pi.py` polls Telegram `getUpdates`, so there remains a single consumer of bot commands.

`water_telegram.py` provides the shared Telegram implementation.

Supported commands:

```text
/status
    Show Pi slow-leak status.

/slow_on
    Enable slow-leak detection and start a fresh 24-hour observation.

/slow_off
    Disable slow-leak detection immediately.

/plot48
    Generate and send gas + water plots for the last 48 hours.

/plot30
    Generate and send gas + water plots for the last 30 days.

/water48
    Generate and send the water plot for the last 48 hours.

/water30
    Generate and send the water plot for the last 30 days.

/gas48
    Generate and send the gas plot for the last 48 hours.

/gas30
    Generate and send the gas plot for the last 30 days.

/help
    Show the command list.
```

Plot commands call the existing plot scripts through `water_telegram.py`.

## Persistent runtime state

`water_monitor_state.json` stores Pi-side slow-leak and Telegram-command state such as:

```json
{
  "slow_leak_enabled": false,
  "slow_enabled_at": null,
  "telegram_initialized": true,
  "telegram_offset": 12345
}
```

The ESP immediate alarm state is **not** stored in this file. Its current state is represented by the retained `metering/leak` MQTT message.

## systemd services

Run the two monitors as separate services.

Suggested Pi slow-leak service:

```ini
[Unit]
Description=Water PI Slow Leak Monitor
After=network-online.target mqtt_logger.service
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/gasmon
ExecStart=/usr/bin/python3 /home/pi/gasmon/water_leak_monitor_pi.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Suggested ESP alarm service:

```ini
[Unit]
Description=Water ESP Leak Alarm Monitor
After=network-online.target mosquitto.service
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/gasmon
ExecStart=/usr/bin/python3 /home/pi/gasmon/water_leak_monitor_esp.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Recommended unit names:

```text
/etc/systemd/system/water_leak_monitor_pi.service
/etc/systemd/system/water_leak_monitor_esp.service
```

Do not also run the obsolete combined `water_leak_monitor.py` service.

Useful commands:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now water_leak_monitor_pi.service
sudo systemctl enable --now water_leak_monitor_esp.service

systemctl status water_leak_monitor_pi.service
systemctl status water_leak_monitor_esp.service

journalctl -u water_leak_monitor_pi.service -f
journalctl -u water_leak_monitor_esp.service -f
```

## Detection latency

The old SERIOUS/URGENT detector had an hourly-upload limitation because the Pi could only analyse new flow after `metering/counts` arrived.

That limitation no longer applies to SERIOUS/URGENT.

Current behaviour:

```text
SERIOUS / URGENT
    detected locally on ESP
    -> MQTT state publish immediately on threshold transition
    -> Pi receives directly
    -> Telegram alert

slow-leak WARNING
    remains dependent on hourly metering/counts history
```

---

# 13. Cron Automation

Gas daily chart:

```cron
# Send gas chart every morning
0 7 * * * /usr/bin/python3 /home/pi/gasmon/gas_plot_rate.py last48 >> /home/pi/gasmon/gas_plot.log 2>&1
```

Water daily chart:

```cron
# Send water chart every morning
0 7 * * * /usr/bin/python3 /home/pi/gasmon/water_plot_rate.py last48 >> /home/pi/gasmon/water_plot.log 2>&1
```

Check installed crontab:

```bash
crontab -l
```

Manual gas test:

```bash
/usr/bin/python3 /home/pi/gasmon/gas_plot_rate.py last48
```

Manual water test:

```bash
/usr/bin/python3 /home/pi/gasmon/water_plot_rate.py last48
```

Useful logs:

```bash
tail -50 /home/pi/gasmon/gas_plot.log
tail -50 /home/pi/gasmon/water_plot.log
```

---

# 14. Email Listener

Service:

```text
/etc/systemd/system/email_listener.service
```

Script:

```text
/home/pi/gasmon/email_listener.py
```

The existing listener is primarily set up for gas plotting / raw-data commands.

Supported commands include:

```text
plot last48
plot last30
plot <date1> <date2>
rawdata <date1> <date2>
sendlogs
reboot
stop
```

The email listener remains available as a legacy remote-control path. New gas/water plot control and leak-monitor control are handled more conveniently through Telegram.

---

# 15. Security / Git Safety

Secrets should not be committed to Git.

The Python scripts correctly read the email password from:

```text
/home/pi/gasmon/yp.sec
```

That file must remain local and untracked.

Suggested `.gitignore` entries:

```gitignore
yp.sec
telegram.sec
*.db
*.log
*.err
rawdata.csv
*.png
__pycache__/
```

`telegram.sec` contains the Telegram bot token and must remain private.

`water_monitor.ini` contains thresholds, paths and the Telegram chat ID but **not** the bot token, so it can be kept with the project source if desired.

`water_monitor_state.json` is generated runtime state. It is not a credential, but it is normally better treated as local runtime data rather than a source-controlled configuration file.

The ESP32 Wi-Fi password should also be kept in a separate local `secrets.h` or equivalent file rather than hardcoded into committed source.

Do not put:

- Wi-Fi password,
- Pi SSH password,
- email app password,
- Telegram bot token,

into a committed README.

Local IP addresses, MQTT topic names and filesystem paths are not authentication secrets by themselves.

---

# 16. Water Troubleshooting

## No water pulses

Check:

- Hall sensor still responds to a handheld magnet.
- A3213 VDD is approximately 3.3 V.
- Sensor and ESP32 grounds are common.
- Water Hall output reaches GPIO35.
- 4.7 kΩ pull-up is connected to 3.3 V.
- 1 kΩ series resistor is intact.
- 47 nF capacitor is connected from GPIO35 side of the 1 kΩ resistor to GND.
- CAT5 continuity is good.
- Hall sensor is inserted deeply enough into the meter probe cavity.
- Hall branded/bevelled face is oriented toward the internal magnet path.

## More Hall events than the factory reed-probe count

The installed A3213 can legitimately cross its magnetic threshold several times during one register revolution. Commissioning showed repeated event spacings of seconds or tens of seconds at normal flow, confirming that these are magnetic field crossings rather than electrical bounce.

Do not automatically treat multiple Hall events per revolution as noise, and do not attempt to fix them by increasing debounce.

Use the realtime debug topic to inspect pulse timing if needed:

```bash
mosquitto_sub -h localhost -t metering/debug/pulse -v | grep '"meter":"water"'
```

## Missing water pulses

Possible causes include:

- long cable connection problem,
- pull-up/filter wiring fault,
- sensor movement or mechanical disturbance,
- occasional missed magnetic threshold crossings at the chosen fixed probe position.

The installed probe position is treated as fixed; calibration should absorb the real long-term pulse yield rather than repeatedly repositioning the sensor.

## Water plot looks wrong

Check:

```text
/home/pi/gasmon/water_plot_rate.py
```

is the current file and not an older copy.

The correct water plot version should contain:

```python
rate_l_per_min = PULSE_LITRES * 60.0 / dt_s
```

and:

```python
ax_rate.set_ylabel("Flow rate (L/min)")
```

---

# 17. Gas Troubleshooting

## Hall sensor not switching

Check:

- 3.3 V supply.
- Common ground.
- Correct A3213 pin orientation.
- 10 kΩ pull-up from GPIO34/VOUT to 3.3 V.
- 100 nF VDD-GND bypass capacitor.
- Sensor positioned close enough to gas-meter magnet.

## Missing gas pulses

Check:

- Hall face alignment.
- GPIO34 connection.
- Pull-up.
- sensor distance.
- debounce.
- mechanical movement of sensor mount.

---

# 18. Useful File Locations

```text
/home/pi/gasmon/mqtt_logger.py
/home/pi/gasmon/email_listener.py
/home/pi/gasmon/gas_plot_rate.py
/home/pi/gasmon/water_plot_rate.py

/home/pi/gasmon/water_leak_monitor_pi.py
/home/pi/gasmon/water_leak_monitor_esp.py
/home/pi/gasmon/water_telegram.py
/home/pi/gasmon/water_monitor.ini
/home/pi/gasmon/water_monitor_state.json

/home/pi/gasmon/rawdata_dump.py
/home/pi/gasmon/realtime_pulse_email_alert.py

/home/pi/gasmon/mqtt_log.db

/home/pi/gasmon/gas_plot_rate.png
/home/pi/gasmon/water_plot_rate.png

/home/pi/gasmon/gas_plot.log
/home/pi/gasmon/water_plot.log

/home/pi/gasmon/yp.sec
/home/pi/gasmon/telegram.sec

/etc/systemd/system/water_leak_monitor_pi.service
/etc/systemd/system/water_leak_monitor_esp.service
```

---

# 19. Summary

The system monitors two utilities with one ESP32:

```text
Gas:
A3213 -> GPIO34
10 kΩ pull-up
100 nF bypass
0.01 m³/pulse

Water:
A3213 inserted into factory meter pulse-probe hole
~20 m CAT5 twisted-pair run
4.7 kΩ pull-up
1 kΩ input series resistor
47 nF GPIO-side filter
100 nF Hall-supply bypass
GPIO35
current working calibration = 3.055 L/pulse
```

Normal gas and water telemetry is packed into one hourly, non-retained MQTT JSON payload:

```text
metering/counts
```

with 12 chronological 5-minute bins.

The Raspberry Pi stores those normal telemetry messages in SQLite and uses them for gas/water plotting and the optional manually armed Pi slow-leak detector.

Leak monitoring is now deliberately split:

```text
WARNING
    Pi-side optional slow-leak detector
    historical metering/counts / SQLite

SERIOUS
    ESP-side live flow episode
    >=45 min AND average >=1.0 L/min

URGENT
    ESP-side live flow episode
    >=45 min AND average >=5.0 L/min
```

The ESP immediate leak detector is event-based rather than bin-based. A flow episode ends after six minutes without a water pulse.

ESP state changes are published immediately to the retained topic:

```text
metering/leak
```

The Pi's `water_leak_monitor_esp.py` subscribes directly to this topic and handles SERIOUS/URGENT Telegram alerts. It does not recalculate the leak condition.

The ESP uses only monotonic elapsed time and does not need a real date/time clock. The Raspberry Pi is the system's authoritative wall-clock source.

The Python responsibilities are separated cleanly:

```text
water_leak_monitor_pi.py
    slow leak WARNING + Telegram command handling

water_leak_monitor_esp.py
    retained MQTT leak-state listener + SERIOUS/URGENT alerts

water_telegram.py
    Telegram transport + plot-command helpers
```

Telegram commands remain:

```text
/status
/slow_on
/slow_off
/plot48
/plot30
/water48
/water30
/gas48
/gas30
/help
```

Alarm repeat intervals are independent:

```text
WARNING -> 60 min
SERIOUS -> 10 min
URGENT  -> 1 min
```

`metering/leak` remains retained intentionally: Mosquitto stores only the latest state, allowing the Pi leak service to recover the most recently published `CLEAR`, `SERIOUS`, or `URGENT` state after reconnect/restart.

The current water calibration is `3.055 L/pulse` and should be kept synchronized between `water_monitor.ini` and the ESP constant.
