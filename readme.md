# Gas + Water Meter Pulse Logger & Flow-Rate Plotting System

*A full end-to-end residential gas- and water-meter pulse logger using an ESP32, MQTT, SQLite storage, email-triggered commands, and daily flow-rate plots.*

---

## Overview

This project monitors both a residential **gas meter** and a residential **mechanical water meter** using Hall-effect sensors connected to one ESP32.

The ESP32 accumulates pulses into 5-minute bins and publishes both gas and water data in the same MQTT JSON message. A Raspberry Pi receives the MQTT payloads, stores them in SQLite, and runs separate gas and water plotting scripts.

### Main system components

- **ESP32 DevKit-C / DevKit-C V4**
- **Gas Hall sensor:** Allegro A3213-family digital Hall switch
- **Water Hall sensor:** Allegro A3213-family digital Hall switch
- **Gas sensor input:** ESP32 GPIO34
- **Water sensor input:** ESP32 GPIO35
- **Mosquitto MQTT broker** on Raspberry Pi
- **SQLite database** on Raspberry Pi
- **Python MQTT logger**
- **Gas plotting script:** `gas_plot_rate.py`
- **Water plotting script:** `water_plot_rate.py`
- **Python IMAP listener** for remote gas commands
- **Cron jobs** for automatic daily charts

### Pulse scaling

```text
Gas:
1 pulse = 0.01 m³

Water:
currently treated as 1 pulse = 5 L
```

The water pulse value is based on the meter/probe documentation and current field testing. A longer manual meter-reading comparison should still be used as the final calibration check.

---

# System Architecture

```text
                         GAS METER
                    magnetic digit-wheel pulse
                              │
                              ▼
                        A3213 Hall
                              │
                           GPIO34
                              │
                              │
                    ┌──────────────────┐
                    │      ESP32       │
                    │                  │
                    │ gas  -> GPIO34   │
                    │ water-> GPIO35   │
                    └──────────────────┘
                              ▲
                              │
                           GPIO35
                              │
                       ~20 m CAT5
                              │
                        A3213 Hall
                              ▲
                              │
                  WATER METER PULSE PORT
                  mechanical volumetric meter

                              │
                              │ Wi-Fi / MQTT
                              ▼
                    ┌──────────────────┐
                    │   Raspberry Pi   │
                    │                  │
                    │ Mosquitto        │
                    │ SQLite           │
                    │ plotting scripts │
                    └──────────────────┘
```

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

The permanent run therefore needs to cross:

- the side-of-house area,
- paving / concrete,
- lawn,
- the final approach to the water meter.

A useful route identified at the concrete area is an existing approximately **8–10 mm-wide slab joint**.

The intended approach is:

1. Clear the slab joint.
2. Recess a small protective tube / conduit into the joint.
3. Place the CAT5 inside the tube.
4. Bury the tube roughly 20–30 mm below the surface where practical.
5. Backfill and/or seal the upper part of the joint.

For the lawn:

- make a narrow trench,
- place the CAT5 inside small protective tubing,
- bury it below normal gardening / mowing disturbance.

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

The water channel currently uses a longer debounce interval than gas because normal water-meter pulses are slow and a conservative debounce is acceptable.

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

Current assumed pulse constant:

```python
PULSE_LITRES = 5.0
```

Water Y-axis:

```text
Flow rate (L/min)
```

The rate calculation is:

```text
rate_L_per_min = PULSE_LITRES × 60 / pulse_interval_seconds
```

For a 5 L pulse:

```text
1 pulse every 5 minutes
= 5 L / 5 min
= 1 L/min
```

This creates a convenient direct numerical relationship between the raw 5-minute bin count and the average flow over that bin:

```text
1 pulse in 5-minute bin  -> 1 L/min average
2 pulses                 -> 2 L/min average
5 pulses                 -> 5 L/min average
```

The red plotted curve is still derived from inferred pulse-to-pulse timing and smoothed, rather than simply plotting bin counts.

The raw underlay remains useful for checking the actual stored data.

---

# 11. Water Pulse Calibration

The factory-style meter documentation indicates that compatible meters with the appropriate register arrangement may produce a nominal pulse volume of:

```text
5 L per pulse
```

The current installation is therefore configured as:

```text
PULSE_LITRES = 5.0
```

Initial field checks support this value, but low-volume tests are strongly affected by pulse quantisation.

For example, with 5 L/pulse:

```text
50 L usage ≈ 10 pulses
```

A start/end reading can differ by roughly one pulse depending on where the rotating magnet is relative to the Hall-switch threshold at each endpoint.

For a reliable calibration:

1. Record physical water-meter reading.
2. Leave the logger running for at least 1–2 days.
3. Record the new physical meter reading.
4. Sum `water_total` over the same interval.
5. Calculate:

```text
litres_per_pulse =
physical_meter_change_litres / logged_water_pulses
```

A longer interval of a few hundred litres is preferable to a 20–50 L test.

---

# 12. Cron Automation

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

# 13. Email Listener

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

The water plot is currently run directly or by cron unless the listener is later extended with dedicated water commands.

---

# 14. Security / Git Safety

Secrets should not be committed to Git.

The Python scripts correctly read the email password from:

```text
/home/pi/gasmon/yp.sec
```

That file must remain local and untracked.

Suggested `.gitignore` entries:

```gitignore
yp.sec
*.db
*.log
*.err
rawdata.csv
*.png
__pycache__/
```

The ESP32 Wi-Fi password should also be kept in a separate local `secrets.h` or equivalent file rather than hardcoded into committed source.

Do not put:

- Wi-Fi password,
- Pi SSH password,
- email app password,

into a committed README.

Local IP addresses, MQTT topic names and filesystem paths are not authentication secrets by themselves.

---

# 15. Water Troubleshooting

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

## Too many water pulses

Possible causes:

- Hall probe is positioned where the magnetic field crosses the sensor threshold more than expected.
- Sensor movement inside the cavity.
- Electrical noise.
- Damaged or intermittent wiring.
- Incorrect debounce configuration.

Use the realtime debug topic to inspect pulse timing if needed.

## Missing water pulses

Possible causes:

- Probe not deep enough.
- Sensor face rotated away from the useful field.
- Hall probe moved in the bore.
- Long cable connection problem.
- Pull-up/filter wiring fault.
- Debounce too aggressive.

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

# 16. Gas Troubleshooting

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

# 17. Useful File Locations

```text
/home/pi/gasmon/mqtt_logger.py
/home/pi/gasmon/email_listener.py
/home/pi/gasmon/gas_plot_rate.py
/home/pi/gasmon/water_plot_rate.py
/home/pi/gasmon/rawdata_dump.py
/home/pi/gasmon/realtime_pulse_email_alert.py

/home/pi/gasmon/mqtt_log.db

/home/pi/gasmon/gas_plot_rate.png
/home/pi/gasmon/water_plot_rate.png

/home/pi/gasmon/gas_plot.log
/home/pi/gasmon/water_plot.log

/home/pi/gasmon/yp.sec
```

---

# 18. Summary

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
currently 5 L/pulse
```

Both channels are packed into one hourly MQTT JSON payload with 12 chronological 5-minute bins.

The Raspberry Pi stores the complete JSON payload unchanged in SQLite, and separate plotting scripts reconstruct gas and water flow-rate histories.

Gas is plotted in:

```text
m³/hour
```

Water is plotted in:

```text
L/min
```

The water hardware has been proven to detect real meter pulses through the factory probe cavity and over the long CAT5 run. The remaining task is simply to accumulate enough physical meter usage to confirm the exact litres-per-pulse calibration over a longer interval.
