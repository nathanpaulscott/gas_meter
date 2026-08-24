# Gas + Water Meter Pulse Logger & Flow-Rate Plotting System

*A full end-to-end residential gas- and water-meter pulse logger using an ESP32, MQTT, SQLite storage, automatic flow-rate plots, Telegram control, and water-leak alarms.*

---

## Overview

This project monitors both a residential **gas meter** and a residential **mechanical water meter** using Hall-effect sensors connected to one ESP32.

The ESP32 accumulates pulses into 5-minute bins and publishes both gas and water data in the same hourly MQTT JSON message. A Raspberry Pi receives the MQTT payloads, stores them unchanged in SQLite, runs separate gas and water plotting scripts, and runs an always-on water-leak monitor.

The leak monitor analyses only the normal hourly `metering/counts` records. It sends positive water alarms through Telegram, accepts remote Telegram commands, and can run the existing gas/water plotting scripts on demand and send the resulting PNGs back to the chat.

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
- **Water leak / Telegram controller:** `water_leak_monitor.py`
- **Central water configuration:** `water_monitor.ini`
- **Persistent runtime state:** `water_monitor_state.json`
- **Legacy Python IMAP listener** for email-triggered commands
- **Cron jobs** for automatic daily charts
- **systemd service** for the water leak monitor

### Pulse scaling

```text
Gas:
1 pulse = 0.01 m³

Water:
current working calibration = 2.81 L/pulse
```

The water value is an **interim field calibration**, not a factory constant. The A3213 installation can see multiple magnetic threshold crossings per mechanical register revolution, so the final conversion must come from a long physical-meter comparison:

```text
litres_per_pulse =
physical_meter_change_litres / logged_water_pulses
```

The current working value is stored centrally in `water_monitor.ini` and is shared by the water plotter and leak monitor.

---

# System Architecture

```text
                         GAS METER
                    magnetic digit-wheel pulse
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

                             │
                             │ Wi-Fi / MQTT
                             ▼
                    ┌───────────────────────┐
                    │     Raspberry Pi      │
                    │ Mosquitto             │
                    │ mqtt_logger.py        │
                    │ SQLite                │
                    │ gas_plot_rate.py      │
                    │ water_plot_rate.py    │
                    │ water_leak_monitor.py │
                    └───────────────────────┘
                         │             │
                         │             └── Telegram alarms / commands / plots
                         └── daily cron plots / existing email functions
```

The normal monitoring path is:

```text
ESP32 hourly metering/counts upload
        ↓
Mosquitto
        ↓
mqtt_logger.py
        ↓
SQLite mqtt_log.db
        ↓
water_leak_monitor.py
        ↓
water alarm state + Telegram control
```

The realtime debug topic is useful for commissioning, but the leak monitor deliberately ignores it.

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

# 6. MQTT Payload

Both gas and water are published on the **same MQTT topic**:

```text
metering/counts
```

This was deliberately retained for backward compatibility with the existing gas logger and database structure.

Example current payload:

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

---

# 7. Debug Pulse Topic

When the ESP32 is placed into realtime debug mode it publishes individual pulse events to:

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

This was useful during commissioning to confirm that the two Hall inputs were being detected independently.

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

Both channels are stored together in the JSON message.

Gas and water are separated later by JSON key:

```text
gas   -> counts
water -> water_counts
```

The logger subscribes to MQTT and records the complete message unchanged.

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
litres_per_pulse = 2.81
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

At the current 2.81 L/pulse calibration, for example:

```text
1 pulse every 60 s  ≈ 2.81 L/min
1 pulse every 169 s ≈ 1.00 L/min
```

The plotted curve is derived from inferred pulse-to-pulse timing and smoothing rather than simply plotting the 5-minute bin counts. The raw underlay remains useful for checking the stored data.

---

# 11. Water Pulse Calibration

The factory probe documentation is useful for understanding the mechanical register, but the installed A3213 Hall sensor is **not equivalent to the factory reed probe**. Its final position can detect multiple magnetic threshold crossings during one mechanical revolution.

Commissioning at the final sensor position commonly showed about four Hall events per 10 L register revolution, although occasional crossings can be missed. For that reason, the software must use an empirical whole-system calibration rather than assuming the factory 5 L/pulse value.

A clean field comparison produced:

```text
physical meter change = 132.0 L
logged Hall pulses     = 47

132.0 / 47 = 2.8085 L/pulse
```

The current working value is therefore:

```ini
[calibration]
litres_per_pulse = 2.81
```

This value remains provisional.

For a better final calibration:

1. Record the physical water-meter reading.
2. Leave the logger running over a long interval, preferably several hundred litres or more.
3. Record the new physical meter reading.
4. Sum the Hall pulses over the same interval.
5. Calculate:

```text
litres_per_pulse =
physical_meter_change_litres / logged_water_pulses
```

Then update only:

```text
/home/pi/gasmon/water_monitor.ini
```

Both the water plotter and leak monitor will use the revised value automatically.

---

# 12. Water Leak Monitoring + Telegram Control

## Files

Main daemon:

```text
/home/pi/gasmon/water_leak_monitor.py
```

Configuration:

```text
/home/pi/gasmon/water_monitor.ini
```

Persistent runtime state:

```text
/home/pi/gasmon/water_monitor_state.json
```

Telegram bot token:

```text
/home/pi/gasmon/telegram.sec
```

The bot token remains local and must not be committed to Git.

## Data source

The leak monitor uses only:

```text
metering/counts
```

from the SQLite database.

It deliberately ignores:

```text
metering/debug/pulse
```

even if realtime debug is enabled and the logger is recording those rows.

The monitor polls SQLite every 10 seconds for a new normal hourly row:

```sql
SELECT MAX(timestamp)
FROM log
WHERE topic='metering/counts';
```

When the latest timestamp advances, it reconstructs the rolling water history from `water_counts` and re-runs the detectors.

## Alarm states

The highest active detector wins:

```text
high flow       -> URGENT
sustained flow  -> SERIOUS
slow leak       -> WARNING
none            -> NORMAL
```

Only **positive alarm states** are sent to Telegram.

When the measured condition returns to `NORMAL`:

```text
alarm repeats stop
no "cleared" message is sent
```

Repeat timing:

```ini
[alerts]
warning_repeat_minutes = 60
serious_repeat_minutes = 10
urgent_repeat_minutes = 1
```

## SERIOUS sustained-flow detector

Always enabled.

Current configuration:

```ini
[sustained_flow]
minimum_duration_minutes = 45
minimum_rate_lpm = 1.0
allowed_zero_bins = 1
```

With 5-minute bins, the latest 45 minutes contains 9 bins.

`SERIOUS` requires:

```text
average rate over the 45 min >= 1.0 L/min
AND
no more than one of the 9 bins is zero
```

This is intended to detect substantial near-continuous flow rather than ordinary intermittent household use.

## URGENT high-flow detector

Always enabled.

Current configuration:

```ini
[high_flow]
minimum_duration_minutes = 45
minimum_rate_lpm = 5.0
allowed_zero_bins = 0
```

`URGENT` requires:

```text
average rate over the 45 min >= 5.0 L/min
AND
all 9 five-minute bins contain water pulses
```

If both `SERIOUS` and `URGENT` are true, `URGENT` wins.

## Slow-leak detector

Slow-leak detection is **manual and disabled by default**.

This is deliberate because normal household activity can resemble a tiny leak, and the evaporative cooling system can also consume water continuously at a slow rate outside winter.

Slow-leak monitoring should normally be armed only when the house is unoccupied and background water use is expected to be negligible.

Configuration:

```ini
[slow_leak]
default_enabled = no
period_hours = 24
rate_window_hours = 3
minimum_rate_lph = 0.8
```

When `/slow_on` is sent, the monitor starts a **fresh 24-hour observation period**. It does not use the previous occupied-house period to immediately make a slow-leak decision.

After the 24-hour period is available:

1. Take the most recent 24 hours.
2. Slide a 3-hour window through it in 5-minute steps.
3. Convert each 3-hour pulse total to L/hour.
4. Find the **minimum** 3-hour rate across the entire 24 hours.
5. Trigger `WARNING` only if that minimum never drops below 0.8 L/hour.

Conceptually:

```text
minimum rolling 3-hour rate >= 0.8 L/h
for the full 24-hour observation
        -> WARNING
```

At the current 2.81 L/pulse calibration, one pulse in a 3-hour window corresponds to roughly:

```text
2.81 / 3 ≈ 0.94 L/h
```

so the 0.8 L/h threshold gives a little tolerance for pulse quantisation.

If normal use never becomes quiet enough, very small leaks may simply be indistinguishable from legitimate household use. The detector is intentionally conservative rather than inventing confidence that the whole-house meter cannot provide.

## Telegram commands

The same always-running `water_leak_monitor.py` owns Telegram `getUpdates`, so there is only one consumer of bot commands.

Supported commands:

```text
/status
    Show monitor state, slow-leak arm status, settings and latest meter upload.

/slow_on
    Enable slow-leak detection and start a fresh 24-hour observation.

/slow_off
    Disable slow-leak detection immediately.

/plot48
    Generate and send both gas and water plots for the last 48 hours.

/plot30
    Generate and send both gas and water plots for the last 30 days.

/water48
    Generate and send the water plot for the last 48 hours.

/water30
    Generate and send the water plot for the last 30 days.

/gas48
    Generate and send the gas plot for the last 48 hours.

/gas30
    Generate and send the gas plot for the last 30 days.

/help
    Show the command list and descriptions.
```

Plot commands call the existing plotting scripts, for example:

```text
/water48
    -> /usr/bin/python3 /home/pi/gasmon/water_plot_rate.py last48

/gas30
    -> /usr/bin/python3 /home/pi/gasmon/gas_plot_rate.py last30
```

The resulting PNG is sent back to the Telegram chat.

Plot generation runs separately from the main monitoring loop so normal leak monitoring can continue.

## Persistent runtime state

`water_monitor_state.json` stores runtime control state such as:

```json
{
  "slow_leak_enabled": false,
  "slow_enabled_at": null,
  "telegram_initialized": true,
  "telegram_offset": 12345
}
```

This allows the slow-leak armed/disarmed state and Telegram update offset to survive service restarts and Pi reboots.

The state file is generated automatically; it is not a hand-edited configuration file.

## systemd service

Service:

```text
/etc/systemd/system/water_leak_monitor.service
```

Current service structure:

```ini
[Unit]
Description=Water Leak Monitor
After=network-online.target mqtt_logger.service
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/gasmon
ExecStart=/usr/bin/python3 /home/pi/gasmon/water_leak_monitor.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Useful commands:

```bash
sudo systemctl restart water_leak_monitor.service
systemctl status water_leak_monitor.service
journalctl -u water_leak_monitor.service -f
journalctl -u water_leak_monitor.service -n 20
```

`RestartSec=10` is systemd crash-restart delay. It is unrelated to the Python-side `poll_seconds = 10`.

## Hourly-upload limitation

The current ESP32 architecture still sends normal meter data hourly. Therefore the Pi cannot know about a new or cleared physical flow condition until a new hourly `metering/counts` upload arrives.

Once an alarm state has been detected, however, Telegram repeats run on the Pi's own schedule between ESP32 uploads.

A future ESP32 emergency-upload feature could reduce this detection latency without requiring a major redesign of the Pi-side monitor.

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
/home/pi/gasmon/water_leak_monitor.py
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

/etc/systemd/system/water_leak_monitor.service
```

---

# 19. Summary

The system now monitors two utilities with one ESP32:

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
current working calibration = 2.81 L/pulse
```

Both channels are packed into one hourly MQTT JSON payload with 12 chronological 5-minute bins.

The Raspberry Pi stores the complete JSON payload unchanged in SQLite. Separate plotting scripts reconstruct gas and water flow-rate histories, while `water_leak_monitor.py` independently analyses the stored water history for leak conditions.

Water leak monitoring now has three severity levels:

```text
WARNING -> optional manually armed slow-leak detector
SERIOUS -> sustained >=1 L/min flow over 45 minutes
URGENT  -> sustained >=5 L/min flow over 45 minutes
```

`SERIOUS` and `URGENT` are always active. Slow-leak detection is manually controlled because normal household use and the evaporative cooler can resemble tiny continuous consumption.

Telegram provides both alarm delivery and remote control:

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

Alarm messages repeat while a positive condition persists. When the condition clears, repeats simply stop; no separate NORMAL/cleared notification is sent.

The current water calibration is provisional. Continued physical-meter comparison should be used to refine `litres_per_pulse` in `water_monitor.ini`, after which both the water plotter and leak monitor automatically use the revised value.
