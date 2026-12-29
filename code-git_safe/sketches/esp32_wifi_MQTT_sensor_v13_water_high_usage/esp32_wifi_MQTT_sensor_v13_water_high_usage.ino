#include <WiFi.h>
#include <PubSubClient.h>
#include "esp_timer.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_idf_version.h"

#define GAS_SENSOR_PIN   34   // Existing gas Hall sensor (10k external pull-up)
#define WATER_SENSOR_PIN 35   // New water Hall sensor (4.7k external pull-up)

// ===== DEBUG =====
//debug test heatbeat so i can see the thing is working
#define SERIAL_HEARTBEAT_ENABLED false
#define SERIAL_HEARTBEAT_MS      5000UL

//regular debug
#define DEBUG_ENABLED  false      // set false to silence debug output
#if DEBUG_ENABLED
  #define DBG_PRINT(x)        Serial.print(x)
  #define DBG_PRINTLN(x)      Serial.println(x)
  #define DBG_PRINTF(...)     Serial.printf(__VA_ARGS__)
#else
  #define DBG_PRINT(x)
  #define DBG_PRINTLN(x)
  #define DBG_PRINTF(...)
#endif
//##################################################################
// LIVE MQTT PULSE DEBUG (optional troubleshooting mode)
//
// false = original behaviour
// true  = keep WiFi/MQTT connected and publish one MQTT message
//         every time a pulse is detected
//##################################################################
#define LIVE_PULSE_DEBUG_ENABLED false
//##################################################################

// ===== CONFIG =====
#define BIN_SECONDS      300
#define NUM_BINS         12

// ===== WATER LEAK DETECTOR =====
// Independent, event-based detector. No 5-minute bins are used here.
// A flow episode starts on the first water pulse and ends after a sufficiently
// long pulse-free gap. Volume is inferred directly from meter pulses.
#define WATER_LITRES_PER_PULSE          3.055f

// Water-event thresholds. All use sustained average flow rate over the
// current flow episode:
//   HIGH_USAGE: >= 15 minutes AND average flow >= 8.0 L/min (advisory)
//   SERIOUS:    >= 45 minutes AND average flow >= 1.0 L/min
//   URGENT:     >= 45 minutes AND average flow >= 5.0 L/min
#define HIGH_USAGE_MIN_DURATION_S       (15UL * 60UL)
#define HIGH_USAGE_MIN_AVG_LPM          8.0f
#define LEAK_SERIOUS_MIN_DURATION_S     (45UL * 60UL)
#define LEAK_SERIOUS_MIN_AVG_LPM        1.0f
#define LEAK_URGENT_MIN_DURATION_S      (45UL * 60UL)
#define LEAK_URGENT_MIN_AVG_LPM         5.0f

// At 1 L/min this meter produces one pulse about every 183 seconds.
// Six minutes without a pulse is therefore a clear break in a qualifying
// >=1 L/min flow episode, while still allowing normal meter pulse spacing.
#define LEAK_EPISODE_END_GAP_S          (6UL * 60UL)
#define LEAK_PUBLISH_RETRY_MS           30000UL

// Keep this false for the same behaviour as your current sketch.
// Set true later if you want to test not power-cycling WiFi every hour.
#define KEEP_WIFI_ON_BETWEEN_UPLOADS false

// If no hourly upload attempt happens for this long, reboot.
// This catches scheduler/main-loop wedges without being too aggressive.
#define UPLOAD_OVERDUE_MS (90UL * 60UL * 1000UL)

// Hardware/task watchdog. This catches real lockups where loop() stops
// returning because code is stuck in WiFi/MQTT or some other blocking path.
#define HARD_WDT_ENABLED   1
#define HARD_WDT_TIMEOUT_S 30
bool hardWdtTaskRegistered = false;

// ISR debounce
#define GAS_ISR_DEBOUNCE_US    500000ULL   // 500 ms
#define WATER_ISR_DEBOUNCE_US  500000ULL   // 500 ms; separate so it can be tuned for water pulse rate

// reboot timer
#define REBOOT_INTERVAL_MS (24ULL * 60ULL * 60ULL * 1000ULL)
uint64_t bootMillis = 0;
bool rebootAfterNextUpload = false;
unsigned long lastUploadAttemptMs = 0;

// =====================
// WIFI / MQTT CONFIG
// =====================
#include "gasmon_secrets.h"
const int   mqtt_port   = 1883;
const char* device_id   = "esp32_gas1";

// MQTT topic
const char* MQTT_PULSE_TOPIC = "metering/debug/pulse";
const char* MQTT_TOPIC = "metering/counts";
const char* MQTT_LEAK_TOPIC = "metering/leak";

WiFiClient   espClient;
PubSubClient client(espClient);

// =====================
// STATE
// =====================
// Existing gas counters remain the legacy "counts"/"total" data in MQTT.
volatile uint32_t counts[NUM_BINS] = {0};
volatile uint32_t totalPulses      = 0;
volatile uint64_t lastPulseUs      = 0;

// New water counters use the same time bins, but are completely independent.
volatile uint32_t waterCounts[NUM_BINS] = {0};
volatile uint32_t waterTotalPulses      = 0;
volatile uint64_t waterLastPulseUs      = 0;

// Monotonic pulse serial used only by the event-based leak detector.
// It is never reset by the hourly telemetry path. The main loop compares this
// with its last processed value to discover new accepted water pulses.
volatile uint32_t waterLeakPulseSerial  = 0;

// currentBin is read inside the ISR, so keep it volatile.
volatile uint32_t currentBin = 0;
uint64_t nextBin_us = 0;

uint32_t sendIndex = 0;
int      lastRSSI  = -999;

//##################################################################
// Live pulse debug state
//##################################################################
volatile uint32_t pendingPulseDebugCount = 0;
volatile uint32_t pendingWaterPulseDebugCount = 0;
unsigned long lastLiveReconnectAttemptMs = 0;
//##################################################################

// ===============================================
// WATER LEAK DETECTOR STATE
// ===============================================
enum LeakState {
    LEAK_CLEAR = 0,
    LEAK_HIGH_USAGE = 1,
    LEAK_SERIOUS = 2,
    LEAK_URGENT = 3
};

LeakState leakState = LEAK_CLEAR;

// Flow-episode state. All timing uses esp_timer_get_time() so millis() wrap is
// irrelevant. leakEpisodePulses is independent of the hourly water counters.
bool      leakEpisodeActive = false;
uint64_t  leakEpisodeStartUs = 0;
uint64_t  leakEpisodeLastPulseUs = 0;
uint32_t  leakEpisodePulses = 0;
uint32_t  leakLastProcessedPulseSerial = 0;

// Snapshot queued for immediate MQTT publication on a state change.
bool      leakPublishPending = false;
LeakState leakPendingState = LEAK_CLEAR;
float     leakPendingVolumeL = 0.0f;
float     leakPendingDurationMin = 0.0f;
float     leakPendingAvgLpm = 0.0f;
uint32_t  leakPendingPulses = 0;
unsigned long lastLeakPublishAttemptMs = 0;


// ===============================================
// DEBUG HELPERS
// ===============================================
void debugPrintArraySnapshot() {
    if (!DEBUG_ENABLED) return;

    noInterrupts();
    uint32_t localCounts[NUM_BINS];
    uint32_t localWaterCounts[NUM_BINS];
    uint32_t localTotal = totalPulses;
    uint32_t localWaterTotal = waterTotalPulses;
    for (int i = 0; i < NUM_BINS; i++) {
        localCounts[i] = counts[i];
        localWaterCounts[i] = waterCounts[i];
    }
    uint32_t localBin = currentBin;
    interrupts();

    DBG_PRINT("[DEBUG] bin=");
    DBG_PRINT(localBin);
    DBG_PRINT(", gas_counts=[");
    for (int i = 0; i < NUM_BINS; i++) {
        DBG_PRINT(localCounts[i]);
        if (i < NUM_BINS - 1) DBG_PRINT(",");
    }
    DBG_PRINT("], gas_total=");
    DBG_PRINT(localTotal);
    DBG_PRINT(", water_counts=[");
    for (int i = 0; i < NUM_BINS; i++) {
        DBG_PRINT(localWaterCounts[i]);
        if (i < NUM_BINS - 1) DBG_PRINT(",");
    }
    DBG_PRINT("], water_total=");
    DBG_PRINTLN(localWaterTotal);
}


// ===============================================
// ISR — FALLING EDGE COUNTER
// ===============================================
void IRAM_ATTR gasPulseISR() {
    static uint64_t lastAcceptedPulse = 0;
    uint64_t now = esp_timer_get_time();

    if (now - lastAcceptedPulse < GAS_ISR_DEBOUNCE_US) return;
    lastAcceptedPulse = now;

    uint32_t bin = currentBin;
    if (bin < NUM_BINS) {
        counts[bin]++;
        totalPulses++;
        lastPulseUs = now;
    }

    if (LIVE_PULSE_DEBUG_ENABLED) {
        pendingPulseDebugCount++;
    }
}


void IRAM_ATTR waterPulseISR() {
    static uint64_t lastAcceptedPulse = 0;
    uint64_t now = esp_timer_get_time();

    if (now - lastAcceptedPulse < WATER_ISR_DEBOUNCE_US) return;
    lastAcceptedPulse = now;

    uint32_t bin = currentBin;
    if (bin < NUM_BINS) {
        waterCounts[bin]++;
        waterTotalPulses++;
        waterLeakPulseSerial++;
        waterLastPulseUs = now;
    }

    if (LIVE_PULSE_DEBUG_ENABLED) {
        pendingWaterPulseDebugCount++;
    }
}


// ===============================================
// WIFI + MQTT
// ===============================================
void wifiConnect() {
    if (WiFi.status() == WL_CONNECTED) return;

    DBG_PRINTF("[WIFI] Connecting to SSID '%s'\n", ssid);

    WiFi.mode(WIFI_STA);
    WiFi.begin(ssid, password);

    for (int i = 0; i < 80 && WiFi.status() != WL_CONNECTED; i++) {
        delay(100);
        if (DEBUG_ENABLED && (i % 10 == 0)) {
            DBG_PRINTF("[WIFI] Waiting... status=%d elapsed=%d ms\n", WiFi.status(), (i + 1) * 100);
        }
    }

    if (WiFi.status() == WL_CONNECTED) {
        DBG_PRINTF("[WIFI] Connected. IP=%s RSSI=%d\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
    } else {
        DBG_PRINTF("[WIFI] FAILED to connect. Final status=%d\n", WiFi.status());
    }
}

bool mqttConnect() {
    if (client.connected()) return true;

    client.setServer(mqtt_server, mqtt_port);

    DBG_PRINTF("[MQTT] Connecting to %s:%d as '%s'\n", mqtt_server, mqtt_port, device_id);
    bool ok = client.connect(device_id);

    if (ok) {
        DBG_PRINTLN("[MQTT] Connected.");
    } else {
        DBG_PRINTF("[MQTT] FAILED. client.state()=%d\n", client.state());
    }

    return ok;
}

void wifiOff() {
    DBG_PRINTLN("[WIFI] Shutting down MQTT");
    client.disconnect();

    if (KEEP_WIFI_ON_BETWEEN_UPLOADS) {
        DBG_PRINTLN("[WIFI] Keeping WiFi on between uploads");
        return;
    }

    DBG_PRINTLN("[WIFI] Shutting down WiFi");
    WiFi.disconnect(true);
    WiFi.mode(WIFI_OFF);
}


// ===============================================
// WATER LEAK DETECTOR
// ===============================================
const char* leakStateName(LeakState state) {
    switch (state) {
        case LEAK_HIGH_USAGE: return "HIGH_USAGE";
        case LEAK_SERIOUS:    return "SERIOUS";
        case LEAK_URGENT:     return "URGENT";
        default:              return "CLEAR";
    }
}

void queueLeakPublish(
    LeakState state,
    float volumeL,
    float durationMin,
    float avgLpm,
    uint32_t pulses
) {
    leakPublishPending = true;
    leakPendingState = state;
    leakPendingVolumeL = volumeL;
    leakPendingDurationMin = durationMin;
    leakPendingAvgLpm = avgLpm;
    leakPendingPulses = pulses;
    lastLeakPublishAttemptMs = 0;

    DBG_PRINTF("[LEAK] State change -> %s, duration=%.2f min, volume=%.2f L, avg=%.3f L/min, pulses=%lu\n",
               leakStateName(state),
               durationMin,
               volumeL,
               avgLpm,
               (unsigned long)pulses);
}

void startLeakEpisode(uint64_t pulseUs, uint32_t pulseCount) {
    leakEpisodeActive = true;
    leakEpisodeStartUs = pulseUs;
    leakEpisodeLastPulseUs = pulseUs;
    leakEpisodePulses = pulseCount;

    DBG_PRINTF("[LEAK] Flow episode started, pulses=%lu\n",
               (unsigned long)pulseCount);
}

void endLeakEpisode(uint64_t nowUs) {
    if (!leakEpisodeActive) return;

    const float durationMin =
        (leakEpisodeLastPulseUs > leakEpisodeStartUs)
        ? (leakEpisodeLastPulseUs - leakEpisodeStartUs) / 60000000.0f
        : 0.0f;
    const float volumeL = leakEpisodePulses * WATER_LITRES_PER_PULSE;
    const float avgLpm = (durationMin > 0.0f) ? volumeL / durationMin : 0.0f;

    DBG_PRINTF("[LEAK] Flow episode ended after gap: duration=%.2f min, volume=%.2f L, pulses=%lu\n",
               durationMin,
               volumeL,
               (unsigned long)leakEpisodePulses);

    // CLEAR is published only if an advisory/alarm was previously active.
    // A normal household water-use episode does not generate MQTT leak traffic.
    if (leakState != LEAK_CLEAR) {
        leakState = LEAK_CLEAR;
        queueLeakPublish(LEAK_CLEAR, volumeL, durationMin, avgLpm, leakEpisodePulses);
    }

    leakEpisodeActive = false;
    leakEpisodeStartUs = 0;
    leakEpisodeLastPulseUs = 0;
    leakEpisodePulses = 0;
}

void evaluateLeakEpisode(uint64_t nowUs) {
    // Snapshot the ISR-owned pulse serial and latest pulse time atomically.
    uint32_t pulseSerial;
    uint64_t latestPulseUs;
    noInterrupts();
    pulseSerial = waterLeakPulseSerial;
    latestPulseUs = waterLastPulseUs;
    interrupts();

    // Process any accepted water pulses since the previous loop pass.
    const uint32_t newPulses = pulseSerial - leakLastProcessedPulseSerial;
    if (newPulses > 0) {
        // If the previous episode had already gone quiet for longer than the
        // allowed gap, close it before assigning the new pulse(s) to a new one.
        if (leakEpisodeActive &&
            latestPulseUs > leakEpisodeLastPulseUs &&
            latestPulseUs - leakEpisodeLastPulseUs >
                (uint64_t)LEAK_EPISODE_END_GAP_S * 1000000ULL) {
            endLeakEpisode(nowUs);
        }

        if (!leakEpisodeActive) {
            startLeakEpisode(latestPulseUs, newPulses);
        } else {
            leakEpisodePulses += newPulses;
            leakEpisodeLastPulseUs = latestPulseUs;
        }

        leakLastProcessedPulseSerial = pulseSerial;
    }

    if (!leakEpisodeActive) return;

    // No pulse for long enough means the water-use episode has finished.
    if (nowUs > leakEpisodeLastPulseUs &&
        nowUs - leakEpisodeLastPulseUs >=
            (uint64_t)LEAK_EPISODE_END_GAP_S * 1000000ULL) {
        endLeakEpisode(nowUs);
        return;
    }

    const float durationS = (nowUs - leakEpisodeStartUs) / 1000000.0f;
    const float durationMin = durationS / 60.0f;
    const float volumeL = leakEpisodePulses * WATER_LITRES_PER_PULSE;
    const float avgLpm = (durationMin > 0.0f) ? volumeL / durationMin : 0.0f;

    LeakState newState = leakState;

    // SERIOUS and URGENT are latched until the flow episode ends. SERIOUS can
    // still escalate to URGENT. HIGH_USAGE is only an advisory: before a real
    // leak alarm is reached it may return to CLEAR if the running average falls
    // below 8 L/min.
    if (leakState == LEAK_URGENT) {
        newState = LEAK_URGENT;
    }
    else if (leakState == LEAK_SERIOUS) {
        if (durationS >= LEAK_URGENT_MIN_DURATION_S &&
            avgLpm >= LEAK_URGENT_MIN_AVG_LPM) {
            newState = LEAK_URGENT;
        } else {
            newState = LEAK_SERIOUS;
        }
    }
    else {
        if (durationS >= LEAK_URGENT_MIN_DURATION_S &&
            avgLpm >= LEAK_URGENT_MIN_AVG_LPM) {
            newState = LEAK_URGENT;
        }
        else if (durationS >= LEAK_SERIOUS_MIN_DURATION_S &&
                 avgLpm >= LEAK_SERIOUS_MIN_AVG_LPM) {
            newState = LEAK_SERIOUS;
        }
        else if (durationS >= HIGH_USAGE_MIN_DURATION_S &&
                 avgLpm >= HIGH_USAGE_MIN_AVG_LPM) {
            newState = LEAK_HIGH_USAGE;
        }
        else {
            newState = LEAK_CLEAR;
        }
    }

    if (newState != leakState) {
        leakState = newState;
        queueLeakPublish(newState, volumeL, durationMin, avgLpm, leakEpisodePulses);
    }
}

bool publishLeakState() {
    char json[320];

    const int pos = snprintf(
        json, sizeof(json),
        "{\"device\":\"%s\",\"state\":\"%s\",\"duration_min\":%.2f,"
        "\"volume_l\":%.2f,\"avg_lpm\":%.3f,\"pulses\":%lu,"
        "\"litres_per_pulse\":%.3f,\"episode_gap_s\":%lu}",
        device_id,
        leakStateName(leakPendingState),
        leakPendingDurationMin,
        leakPendingVolumeL,
        leakPendingAvgLpm,
        (unsigned long)leakPendingPulses,
        WATER_LITRES_PER_PULSE,
        (unsigned long)LEAK_EPISODE_END_GAP_S
    );

    if (pos < 0 || pos >= (int)sizeof(json)) {
        DBG_PRINTLN("[LEAK] JSON buffer too small; publish skipped");
        return false;
    }

    // Retained state means the Pi can reconnect later and immediately learn
    // whether the ESP currently considers the meter CLEAR / HIGH_USAGE /
    // SERIOUS / URGENT.
    bool ok = client.publish(MQTT_LEAK_TOPIC, json, true);

    if (ok) {
        DBG_PRINTF("[LEAK] Published retained state to '%s': %s\n",
                   MQTT_LEAK_TOPIC, json);
        Serial.println(json);
    } else {
        DBG_PRINTF("[LEAK] Publish FAILED to topic '%s'\n", MQTT_LEAK_TOPIC);
    }

    return ok;
}

void handlePendingLeakPublish() {
    if (!leakPublishPending) return;

    const unsigned long nowMs = millis();
    if (lastLeakPublishAttemptMs != 0 &&
        nowMs - lastLeakPublishAttemptMs < LEAK_PUBLISH_RETRY_MS) {
        return;
    }
    lastLeakPublishAttemptMs = nowMs;

    DBG_PRINTF("[LEAK] Immediate publish requested for state %s\n",
               leakStateName(leakPendingState));

    if (WiFi.status() != WL_CONNECTED) {
        wifiConnect();
    }

    if (WiFi.status() == WL_CONNECTED && !client.connected()) {
        mqttConnect();
    }

    if (WiFi.status() == WL_CONNECTED && client.connected()) {
        lastRSSI = WiFi.RSSI();

        if (publishLeakState()) {
            leakPublishPending = false;

            // Give the network stack a brief chance to flush the outgoing packet.
            unsigned long t1 = millis();
            while (millis() - t1 < 150) {
                client.loop();
                delay(10);
            }
        }
    } else {
        DBG_PRINTLN("[LEAK] Publish deferred; WiFi/MQTT unavailable");
    }

    // Normal operating mode powers WiFi back down after the immediate leak publish.
    // Live pulse debug mode intentionally keeps the connection alive.
    if (!LIVE_PULSE_DEBUG_ENABLED) {
        wifiOff();
    }
}

//##################################################################
// Ensure WiFi/MQTT is connected in live pulse debug mode
//##################################################################
void ensureLiveDebugConnection() {
    if (!LIVE_PULSE_DEBUG_ENABLED) return;

    if (WiFi.status() == WL_CONNECTED && client.connected()) return;

    unsigned long nowMs = millis();
    if (nowMs - lastLiveReconnectAttemptMs < 5000UL) return;
    lastLiveReconnectAttemptMs = nowMs;

    if (WiFi.status() != WL_CONNECTED) {
        wifiConnect();
    }

    if (WiFi.status() == WL_CONNECTED && !client.connected()) {
        mqttConnect();
    }
}
//##################################################################


// ===============================================
// BIN SNAPSHOT
// ===============================================
void snapshotAndResetBins(
    uint32_t outCounts[NUM_BINS],
    uint32_t &outTotal,
    uint32_t outWaterCounts[NUM_BINS],
    uint32_t &outWaterTotal
) {
    uint64_t now = esp_timer_get_time();

    noInterrupts();
    for (int i = 0; i < NUM_BINS; i++) {
        outCounts[i] = counts[i];
        counts[i] = 0;

        outWaterCounts[i] = waterCounts[i];
        waterCounts[i] = 0;
    }
    outTotal = totalPulses;
    totalPulses = 0;

    outWaterTotal = waterTotalPulses;
    waterTotalPulses = 0;

    currentBin = 0;
    interrupts();

    // Start the next hour immediately. Pulses during WiFi/MQTT upload
    // are counted into bin 0 of the next hour.
    nextBin_us = now + (uint64_t)BIN_SECONDS * 1000000ULL;
}


// ===============================================
// JSON PUBLISH
// ===============================================
bool publishBinsSnapshot(
    const uint32_t localCounts[NUM_BINS],
    uint32_t localTotal,
    const uint32_t localWaterCounts[NUM_BINS],
    uint32_t localWaterTotal
) {
    char json[512];
    int pos = 0;

    // Keep existing "total" and "counts" fields as GAS for backward compatibility.
    pos += snprintf(json + pos, sizeof(json) - pos,
                    "{\"device\":\"%s\",\"idx\":%lu,\"rssi\":%d,\"bin_s\":%d,"
                    "\"total\":%lu,\"counts\":[",
                    device_id,
                    (unsigned long)sendIndex,
                    lastRSSI,
                    BIN_SECONDS,
                    (unsigned long)localTotal);

    for (int i = 0; i < NUM_BINS; i++) {
        pos += snprintf(json + pos, sizeof(json) - pos,
                        "%lu%s",
                        (unsigned long)localCounts[i],
                        (i < NUM_BINS - 1) ? "," : "");
    }

    pos += snprintf(json + pos, sizeof(json) - pos,
                    "],\"water_total\":%lu,\"water_counts\":[",
                    (unsigned long)localWaterTotal);

    for (int i = 0; i < NUM_BINS; i++) {
        pos += snprintf(json + pos, sizeof(json) - pos,
                        "%lu%s",
                        (unsigned long)localWaterCounts[i],
                        (i < NUM_BINS - 1) ? "," : "");
    }

    pos += snprintf(json + pos, sizeof(json) - pos, "]}");

    if (pos < 0 || pos >= (int)sizeof(json)) {
        DBG_PRINTLN("[MQTT] JSON buffer too small; publish skipped");
        Serial.println("{\"error\":\"json_buffer_too_small\"}");
        return false;
    }

    DBG_PRINTLN("[MQTT] Publishing payload:");
    DBG_PRINTLN(json);

    bool ok = client.publish(MQTT_TOPIC, json);

    if (ok) {
        DBG_PRINTF("[MQTT] Publish OK to topic '%s'\n", MQTT_TOPIC);
    } else {
        DBG_PRINTF("[MQTT] Publish FAILED to topic '%s'\n", MQTT_TOPIC);
    }

    Serial.println(json);
    sendIndex++;
    return ok;
}


//##################################################################
// Publish live pulse debug messages if any are pending
//##################################################################
void publishPulseDebugIfNeeded() {
    if (!LIVE_PULSE_DEBUG_ENABLED) return;
    if (WiFi.status() != WL_CONNECTED) return;
    if (!client.connected()) return;

    while (true) {
        uint32_t pendingGas;
        uint32_t pendingWater;
        uint32_t gasTotalSnapshot;
        uint32_t waterTotalSnapshot;
        uint32_t binSnapshot;
        uint64_t gasPulseUsSnapshot;
        uint64_t waterPulseUsSnapshot;

        noInterrupts();
        pendingGas = pendingPulseDebugCount;
        pendingWater = pendingWaterPulseDebugCount;
        gasTotalSnapshot = totalPulses;
        waterTotalSnapshot = waterTotalPulses;
        binSnapshot = currentBin;
        gasPulseUsSnapshot = lastPulseUs;
        waterPulseUsSnapshot = waterLastPulseUs;
        interrupts();

        if (pendingGas == 0 && pendingWater == 0) break;

        const bool sendGas = (pendingGas > 0);
        String json = "{\"device\":\"";
        json += device_id;
        json += "\",\"meter\":\"";
        json += sendGas ? "gas" : "water";
        json += "\",\"pulse\":";
        json += sendGas ? gasTotalSnapshot : waterTotalSnapshot;
        json += ",\"bin\":";
        json += binSnapshot;
        json += ",\"time_us\":";
        json += (unsigned long long)(sendGas ? gasPulseUsSnapshot : waterPulseUsSnapshot);
        json += ",\"uptime_ms\":";
        json += millis();
        json += "}";

        bool ok = client.publish(MQTT_PULSE_TOPIC, json.c_str());

        if (ok) {
            DBG_PRINTLN("[LIVE] pulse debug sent");
            DBG_PRINTLN(json);

            noInterrupts();
            if (sendGas) {
                if (pendingPulseDebugCount > 0) pendingPulseDebugCount--;
            } else {
                if (pendingWaterPulseDebugCount > 0) pendingWaterPulseDebugCount--;
            }
            interrupts();
        } else {
            DBG_PRINTLN("[LIVE] pulse debug publish failed");
            break;
        }

        client.loop();
        delay(5);
    }
}
//##################################################################


// ===============================================
// 24-HOUR REBOOT ARMING
// ===============================================
void check24HourRebootTimer() {
    if (!rebootAfterNextUpload &&
        (uint64_t)millis() - bootMillis >= REBOOT_INTERVAL_MS) {

        rebootAfterNextUpload = true;
        DBG_PRINTLN("[SYSTEM] 24h elapsed -> reboot armed for next successful upload");
    }
}


// ===============================================
// SAFETY / LIVENESS REBOOT CHECK
// ===============================================
void checkUploadOverdueReboot() {
    if (millis() - lastUploadAttemptMs >= UPLOAD_OVERDUE_MS) {
        DBG_PRINTLN("[SYSTEM] Upload overdue -> rebooting now");
        delay(100);
        esp_restart();
    }
}





// ===============================================
// HARD TASK WATCHDOG
// ===============================================
void setupHardWatchdog() {
    hardWdtTaskRegistered = false;

#if !HARD_WDT_ENABLED
    return;
#endif

    // Important: do NOT blindly call esp_task_wdt_init().
    // On Arduino-ESP32 the TWDT may already be initialised by the core.
    // Calling init() anyway prints:
    //   task_wdt: esp_task_wdt_init(...): TWDT already initialized
    // even if we later handle the returned error.
    esp_err_t status = esp_task_wdt_status(NULL);

#if ESP_IDF_VERSION_MAJOR >= 5
    esp_task_wdt_config_t wdt_config = {};
    wdt_config.timeout_ms = HARD_WDT_TIMEOUT_S * 1000;
    wdt_config.idle_core_mask = (1 << portNUM_PROCESSORS) - 1;
    wdt_config.trigger_panic = true;
#endif

    if (status == ESP_ERR_INVALID_STATE) {
        // TWDT is not running yet, so it is safe to initialise it.
#if ESP_IDF_VERSION_MAJOR >= 5
        esp_err_t err = esp_task_wdt_init(&wdt_config);
#else
        esp_err_t err = esp_task_wdt_init(HARD_WDT_TIMEOUT_S, true);
#endif
        if (err != ESP_OK) {
            DBG_PRINTF("[WDT] init failed: %d\n", err);
            return;
        }
    }
#if ESP_IDF_VERSION_MAJOR >= 5
    else {
        // TWDT is already running. Reconfigure it instead of calling init().
        esp_err_t err = esp_task_wdt_reconfigure(&wdt_config);

        if (err == ESP_OK) {
            DBG_PRINTF("[WDT] reconfigured: %d seconds\n", HARD_WDT_TIMEOUT_S);
        } else {
            DBG_PRINTF("[WDT] reconfigure failed: %d\n", err);
            // Do not return here. Still try to subscribe the loop task below.
        }
    }
#endif

    // If current task is already subscribed, we are done.
    status = esp_task_wdt_status(NULL);
    if (status == ESP_OK) {
        hardWdtTaskRegistered = true;
        DBG_PRINTF("[WDT] loop task already subscribed: %d seconds\n", HARD_WDT_TIMEOUT_S);
        return;
    }

    // TWDT is running, but this Arduino loop task is not subscribed yet.
    // Subscribe it before ever calling esp_task_wdt_reset().
    esp_err_t err = esp_task_wdt_add(NULL);
    if (err == ESP_OK || esp_task_wdt_status(NULL) == ESP_OK) {
        hardWdtTaskRegistered = true;
        DBG_PRINTF("[WDT] loop task subscribed: %d seconds\n", HARD_WDT_TIMEOUT_S);
        return;
    }

    DBG_PRINTF("[WDT] loop task subscribe failed: %d\n", err);
}

void feedHardWatchdog() {
#if HARD_WDT_ENABLED
    if (hardWdtTaskRegistered) {
        esp_task_wdt_reset();
    }
#endif
}


// ===============================================
// BIN ROLLOVER + POSSIBLE UPLOAD
// ===============================================
void handleBinsAndUpload() {
    while (true) {
        uint64_t now = esp_timer_get_time();
        if (now < nextBin_us) break;

        uint32_t localBin;
        noInterrupts();
        localBin = currentBin;
        interrupts();

        DBG_PRINTF("[BIN] Boundary crossed: %u -> %u\n", localBin, localBin + 1);
        debugPrintArraySnapshot();

        if (localBin + 1 >= NUM_BINS) {
            DBG_PRINTLN("[UPLOAD] Final bin reached. Snapshotting and starting upload sequence.");

            // Make sure a 24h expiry occurring at this boundary is armed
            // before this upload starts.
            check24HourRebootTimer();

            uint32_t uploadCounts[NUM_BINS];
            uint32_t uploadWaterCounts[NUM_BINS];
            uint32_t uploadTotal = 0;
            uint32_t uploadWaterTotal = 0;
            snapshotAndResetBins(
                uploadCounts,
                uploadTotal,
                uploadWaterCounts,
                uploadWaterTotal
            );

            lastUploadAttemptMs = millis();

            //##################################################################
            // In live debug mode keep WiFi/MQTT up continuously.
            // In normal mode use the configured connect/upload/disconnect behaviour.
            //##################################################################
            if (LIVE_PULSE_DEBUG_ENABLED) {
                ensureLiveDebugConnection();
            } else {
                wifiConnect();
                if (WiFi.status() == WL_CONNECTED && !client.connected()) {
                    mqttConnect();
                }
            }
            //##################################################################

            bool uploadSucceeded = false;

            if (WiFi.status() == WL_CONNECTED && client.connected()) {
                lastRSSI = WiFi.RSSI();
                uploadSucceeded = publishBinsSnapshot(
                    uploadCounts,
                    uploadTotal,
                    uploadWaterCounts,
                    uploadWaterTotal
                );

                unsigned long t1 = millis();
                while (millis() - t1 < 300) {
                    client.loop();

                    //##################################################################
                    // Flush any live pulse debug messages while connected
                    //##################################################################
                    publishPulseDebugIfNeeded();
                    //##################################################################

                    delay(10);
                }
            } else {
                DBG_PRINTLN("[UPLOAD] Upload skipped because Wi-Fi or MQTT was not connected.");
            }

            //##################################################################
            // Only shut WiFi down in normal mode
            //##################################################################
            if (!LIVE_PULSE_DEBUG_ENABLED) {
                wifiOff();
            }
            //##################################################################

            DBG_PRINTLN("[UPLOAD] Upload cycle complete. Bins already reset for next hour.");

            // 24h reboot is deferred until an upload has actually succeeded.
            // Also defer while a water-flow episode/alarm is active so the
            // leak detector cannot lose its event state during a routine reboot.
            if (rebootAfterNextUpload && uploadSucceeded) {
                if (!leakEpisodeActive &&
                    leakState == LEAK_CLEAR &&
                    !leakPublishPending) {
                    DBG_PRINTLN("[SYSTEM] 24h reboot armed and upload succeeded -> rebooting now");
                    delay(100);
                    esp_restart();
                } else {
                    DBG_PRINTLN("[SYSTEM] 24h reboot deferred because leak detector is active");
                }
            }

            break;

        } else {
            noInterrupts();
            currentBin = localBin + 1;
            interrupts();

            nextBin_us += (uint64_t)BIN_SECONDS * 1000000ULL;
        }
    }
}



void serialHeartbeat() {
#if SERIAL_HEARTBEAT_ENABLED
    static unsigned long lastHeartbeatMs = 0;

    if (millis() - lastHeartbeatMs >= SERIAL_HEARTBEAT_MS) {
        lastHeartbeatMs = millis();

        noInterrupts();
        uint32_t localBin = currentBin;
        uint32_t localTotal = totalPulses;
        uint32_t localWaterTotal = waterTotalPulses;
        uint64_t localLastPulseUs = lastPulseUs;
        uint64_t localWaterLastPulseUs = waterLastPulseUs;
        interrupts();

        Serial.printf("[ALIVE] ms=%lu bin=%lu gas_total=%lu water_total=%lu gas_last_us=%llu water_last_us=%llu wifi=%d mqtt=%d heap=%u\n",
                      (unsigned long)millis(),
                      (unsigned long)localBin,
                      (unsigned long)localTotal,
                      (unsigned long)localWaterTotal,
                      (unsigned long long)localLastPulseUs,
                      (unsigned long long)localWaterLastPulseUs,
                      WiFi.status(),
                      client.connected(),
                      ESP.getFreeHeap());
    }
#endif
}


// ===============================================
// SETUP
// ===============================================
void setup() {
    bootMillis = millis();
    lastUploadAttemptMs = millis();

    Serial.begin(115200);
    delay(5000);

    DBG_PRINTLN();
    DBG_PRINTLN("======================================");
    DBG_PRINTLN("[BOOT] ESP32 gas meter starting");
    DBG_PRINTF("[BOOT] device_id=%s\n", device_id);
    DBG_PRINTF("[BOOT] BIN_SECONDS=%d, NUM_BINS=%d\n", BIN_SECONDS, NUM_BINS);
    DBG_PRINTF("[BOOT] GAS_ISR_DEBOUNCE_US=%llu\n", GAS_ISR_DEBOUNCE_US);
    DBG_PRINTF("[BOOT] WATER_ISR_DEBOUNCE_US=%llu\n", WATER_ISR_DEBOUNCE_US);
    DBG_PRINTF("[BOOT] KEEP_WIFI_ON_BETWEEN_UPLOADS=%d\n", KEEP_WIFI_ON_BETWEEN_UPLOADS);
    DBG_PRINTF("[BOOT] CPU freq at start=%u MHz\n", getCpuFrequencyMhz());
    DBG_PRINTF("[BOOT] Free heap=%u\n", ESP.getFreeHeap());
    DBG_PRINTLN("======================================");

    WiFi.persistent(false);
    WiFi.setSleep(false);
    client.setSocketTimeout(5);     // limit MQTT connect/socket blocking
    client.setBufferSize(512);      // enlarged for gas + water JSON payload

    pinMode(GAS_SENSOR_PIN, INPUT);
    pinMode(WATER_SENSOR_PIN, INPUT);
    delay(20);

    DBG_PRINTF("[SENSOR] GAS_SENSOR_PIN=%d initial state=%d\n",
               GAS_SENSOR_PIN, digitalRead(GAS_SENSOR_PIN));
    DBG_PRINTF("[SENSOR] WATER_SENSOR_PIN=%d initial state=%d\n",
               WATER_SENSOR_PIN, digitalRead(WATER_SENSOR_PIN));
    DBG_PRINTLN("[SENSOR] Attaching FALLING-edge interrupts");

    attachInterrupt(GAS_SENSOR_PIN, gasPulseISR, FALLING);
    attachInterrupt(WATER_SENSOR_PIN, waterPulseISR, FALLING);

    uint64_t now = esp_timer_get_time();
    nextBin_us = now + (uint64_t)BIN_SECONDS * 1000000ULL;

    //##################################################################
    // Bring up WiFi/MQTT at boot if live pulse debug mode is enabled
    //##################################################################
    if (LIVE_PULSE_DEBUG_ENABLED) {
        ensureLiveDebugConnection();
    }
    //##################################################################

    setupHardWatchdog();

    // Publish a retained CLEAR once after every boot so metering/leak always
    // has a known current state, even before any advisory/alarm has occurred.
    // The normal loop will connect WiFi/MQTT and send this queued state.
    queueLeakPublish(LEAK_CLEAR, 0.0f, 0.0f, 0.0f, 0);

    DBG_PRINTF("[BIN] First boundary in %d seconds\n", BIN_SECONDS);
    DBG_PRINTLN("[BOOT] Initial retained leak state queued: CLEAR");
    DBG_PRINTLN("[BOOT] Setup complete (NO SLEEP, ISR-based counting)");
}


// ===============================================
// LOOP
// ===============================================
void loop() {
    // Feed the hard task watchdog only if this task was actually subscribed.
    // Calling esp_task_wdt_reset() when the task was not added causes:
    // "task_wdt: esp_task_wdt_reset(...): task not found".
    feedHardWatchdog();

    serialHeartbeat();

    check24HourRebootTimer();

    checkUploadOverdueReboot();

    //##################################################################
    // Optional live pulse MQTT debug path
    //##################################################################
    if (LIVE_PULSE_DEBUG_ENABLED) {
        ensureLiveDebugConnection();

        if (client.connected()) {
            client.loop();
            publishPulseDebugIfNeeded();
        }

        evaluateLeakEpisode(esp_timer_get_time());
        handlePendingLeakPublish();
        handleBinsAndUpload();
        delay(50);
        return;
    }
    //##################################################################

    // Leak detection is independent of the hourly/bin telemetry scheduler.
    // It is evaluated continuously from accepted water pulses.
    evaluateLeakEpisode(esp_timer_get_time());

    // Alarm publication gets priority over the routine hourly upload.
    handlePendingLeakPublish();
    handleBinsAndUpload();
    delay(1000);
}
