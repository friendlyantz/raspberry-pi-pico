# code.py - SCD30 CO2 node, improved interim version (CircuitPython, Pico W / Pico 2W)
#
# Same hardware and MQTT topics as the old script, so sensor.co2 in HA keeps working.
# What changed:
#   - NO forced recalibration at boot (that skewed readings). Calibrate on demand via MQTT.
#   - Survives Wi-Fi / broker drops: reconnects with back-off, resets only after 10 min offline.
#   - Hardware watchdog (resets if anything hangs), Wi-Fi power save off.
#   - Availability (LWT): HA shows "unavailable" instead of stale values.
#   - Local alarm works even without Wi-Fi (network is handled inside the loop, not at boot).
#   - Beeps only when a CO2 level is CROSSED (with hysteresis), reminder every 15 min at the
#     top level, "mute" switch from HA (use it for quiet hours).
#   - Rounded, retained values; optional HA auto-discovery.
#
# Needs in /lib: adafruit_minimqtt, adafruit_scd30, adafruit_ssd1306, adafruit_framebuf
# (+ font5x8.bin in the root) - the same libraries the old script used.

import time, gc, json
import board, busio, digitalio, microcontroller
import wifi, socketpool, ssl
import adafruit_scd30
import adafruit_ssd1306
import adafruit_minimqtt.adafruit_minimqtt as MQTT

from secrets import WIFI_SSID, WIFI_PASSWORD, MQTT_BROKER, MQTT_PORT, MQTT_USERNAME, MQTT_PASSWORD
try:
    from secrets import MQTT_CLIENT_ID
except ImportError:
    MQTT_CLIENT_ID = "co2sensor"

# ---------------- settings ----------------
WATCHDOG = True            # set False while editing code if it keeps rebooting on you
USE_DISCOVERY = False      # True = HA auto-creates entities (then delete the old manual YAML sensors)

MEAS_INTERVAL = 5          # s, SCD30 measurement interval (2..1800)
ASC = True                 # automatic self-calibration: needs fresh air ~1 h/day, 7 days in a row
ALTITUDE_M = None          # e.g. 100  (None = leave sensor setting unchanged)
TEMP_OFFSET = None         # e.g. 1.5 °C (None = leave unchanged). Sensor stores it, only written if different.

LEVELS = (700, 800, 900, 1000)   # LED ladder thresholds (ppm)
LEVEL_NAMES = ("good", "ok", "elevated", "high", "OPEN WINDOW")
HYST = 50                  # ppm a level must drop below its threshold before it clears
BEEP_FROM_LEVEL = 2        # beep when rising into level 2 (>=800) or above
REMIND_S = 15 * 60         # repeat the top-level alarm this often while it lasts

RETRY_S = 15               # wait between network reconnect attempts
OFFLINE_RESET_S = 10 * 60  # reset the board after this long without Wi-Fi + MQTT
NO_DATA_RESET_S = 90       # reset if the sensor delivers nothing for this long

# Legacy topics (unchanged, HA reads these)
T_CO2, T_TEMP, T_RH = "CO2", "sensirion_temperature", "sensirion_humidity"
# New topics
BASE = MQTT_CLIENT_ID
T_AVAIL = BASE + "/status"            # online / offline (retained, LWT)
T_MUTE_SET = BASE + "/mute/set"       # ON / OFF
T_MUTE_STATE = BASE + "/mute/state"
T_CAL = BASE + "/calibrate"           # payload: reference ppm, e.g. 420

# ---------------- hardware ----------------
# SCD30 uses I2C clock stretching: 50 kHz as recommended. SCL=GP5, SDA=GP4.
i2c = busio.I2C(board.GP5, board.GP4, frequency=50000)
scd = adafruit_scd30.SCD30(i2c)
time.sleep(0.8)
oled = adafruit_ssd1306.SSD1306_I2C(128, 64, i2c)

def screen(*lines):
    oled.fill(0)
    for i, line in enumerate(lines):
        oled.text(line, 0, i * 12, 1)
    oled.show()

screen("booting...")

def out(pin):
    p = digitalio.DigitalInOut(pin)
    p.direction = digitalio.Direction.OUTPUT
    p.value = False
    return p

buzzer = out(board.GP22)
leds = [out(board.GP18), out(board.GP19), out(board.GP20), out(board.GP21)]

# ---------------- sensor configuration (written only when different) ----------------
def configure_sensor():
    try:
        if scd.measurement_interval != MEAS_INTERVAL:
            scd.measurement_interval = MEAS_INTERVAL
        if scd.self_calibration_enabled != ASC:
            scd.self_calibration_enabled = ASC
        if ALTITUDE_M is not None and scd.altitude != ALTITUDE_M:
            scd.altitude = ALTITUDE_M
        if TEMP_OFFSET is not None and abs(scd.temperature_offset - TEMP_OFFSET) > 0.05:
            scd.temperature_offset = TEMP_OFFSET
    except Exception as e:
        print("sensor config error:", e)
    print("interval", scd.measurement_interval, "ASC", scd.self_calibration_enabled,
          "altitude", scd.altitude, "temp offset", scd.temperature_offset)

configure_sensor()

# ---------------- watchdog ----------------
if WATCHDOG:
    from microcontroller import watchdog as wdt
    from watchdog import WatchDogMode
    wdt.timeout = 8          # RP2040/RP2350 maximum is ~8 s
    wdt.mode = WatchDogMode.RESET

def feed():
    if WATCHDOG:
        wdt.feed()

feed()

# ---------------- state ----------------
muted = False
mute_dirty = False
pending_cal = None
level = 0
last_alarm = 0
co2 = temp = rh = None
wifi_ok = mqtt_up = False
next_try = 0
now = time.monotonic()
last_online = now
last_data = now
sensor_errors = 0

# ---------------- beeper / LEDs ----------------
PATTERNS = {
    2: ((0.1, 0),),
    3: ((0.1, 0.1), (0.1, 0)),
    4: ((0.2, 0.2), (0.2, 0.2), (0.1, 0)),
    "clear": ((0.05, 0),),
}

def beep(key):
    if muted:
        return
    for on, off in PATTERNS[key]:
        buzzer.value = True; time.sleep(on)
        buzzer.value = False; time.sleep(off)
    feed()

def show_leds(lvl):
    for i, led in enumerate(leds):
        led.value = i < lvl

def compute_level(value, cur):
    lvl = cur
    while lvl < 4 and value >= LEVELS[lvl]:
        lvl += 1
    while lvl > 0 and value < LEVELS[lvl - 1] - HYST:
        lvl -= 1
    return lvl

# ---------------- display ----------------
def draw():
    oled.fill(0)
    if co2 is None:
        oled.text("waiting for", 0, 0, 1)
        oled.text("sensor...", 0, 12, 1)
    else:
        oled.text("{:4d}ppm".format(round(co2)), 0, 0, 1, size=2)
        oled.text("{:.1f}C   {:.0f}%RH".format(temp, rh), 0, 20, 1)
        oled.text(LEVEL_NAMES[level], 0, 34, 1)
    status = "WiFi {} MQTT {}".format("ok" if wifi_ok else "--", "ok" if mqtt_up else "--")
    oled.text(status, 0, 46, 1)
    if muted:
        oled.text("muted", 0, 56, 1)
    oled.show()

# ---------------- MQTT ----------------
pool = socketpool.SocketPool(wifi.radio)
USE_SSL = (MQTT_PORT == 8883)
mqtt = None

def on_message(client, topic, msg):
    # keep this short; act on the flags in the main loop
    global muted, mute_dirty, pending_cal
    msg = str(msg).strip()
    print("MQTT in:", topic, msg)
    if topic == T_MUTE_SET:
        muted = msg.upper() in ("ON", "1", "TRUE")
        mute_dirty = True
    elif topic == T_CAL:
        try:
            v = int(float(msg))
            if 380 <= v <= 2000:
                pending_cal = v
        except ValueError:
            pass

def make_client():
    # fresh client + sockets every (re)connect: the most reliable way with MiniMQTT
    try:
        import adafruit_connection_manager as acm
        acm.connection_manager_close_all(pool)
    except Exception:
        pass
    kw = dict(broker=MQTT_BROKER, port=MQTT_PORT, username=MQTT_USERNAME,
              password=MQTT_PASSWORD, client_id=MQTT_CLIENT_ID, socket_pool=pool,
              is_ssl=USE_SSL, ssl_context=ssl.create_default_context() if USE_SSL else None,
              keep_alive=60, socket_timeout=1)
    try:
        c = MQTT.MQTT(connect_retries=1, **kw)    # newer MiniMQTT: don't block for long
    except TypeError:
        c = MQTT.MQTT(**kw)                       # older MiniMQTT
    c.will_set(T_AVAIL, "offline", retain=True)
    c.on_message = on_message
    return c

def discovery():
    dev = {"identifiers": [BASE], "name": "CO2 sensor (SCD30)",
           "model": "SCD30 + Pico", "manufacturer": "DIY"}
    common = {"availability_topic": T_AVAIL, "device": dev}
    items = [
        ("sensor", "co2", {"name": "CO2", "state_topic": T_CO2, "unit_of_measurement": "ppm",
                           "device_class": "carbon_dioxide", "state_class": "measurement"}),
        ("sensor", "temperature", {"name": "Temperature", "state_topic": T_TEMP,
                                   "unit_of_measurement": "°C", "device_class": "temperature",
                                   "state_class": "measurement"}),
        ("sensor", "humidity", {"name": "Humidity", "state_topic": T_RH, "unit_of_measurement": "%",
                                "device_class": "humidity", "state_class": "measurement"}),
        ("switch", "mute", {"name": "Beeper mute", "command_topic": T_MUTE_SET,
                            "state_topic": T_MUTE_STATE, "retain": True, "icon": "mdi:volume-off"}),
        ("button", "calibrate", {"name": "Calibrate to 420 ppm (fresh air only!)",
                                 "command_topic": T_CAL, "payload_press": "420",
                                 "entity_category": "config"}),
    ]
    for comp, key, cfg in items:
        cfg.update(common)
        cfg["unique_id"] = "{}_{}".format(BASE, key)
        mqtt.publish("homeassistant/{}/{}/{}/config".format(comp, BASE, key),
                     json.dumps(cfg), retain=True)
        feed()

def mqtt_connect():
    global mqtt, mqtt_up, mute_dirty
    mqtt_up = False
    try:
        mqtt = make_client()
        feed()
        mqtt.connect()
        feed()
        mqtt.subscribe(T_MUTE_SET)
        mqtt.subscribe(T_CAL)
        mqtt.publish(T_AVAIL, "online", retain=True)
        if USE_DISCOVERY:
            discovery()
        mqtt_up = True
        mute_dirty = True
        print("MQTT connected")
    except Exception as e:
        print("MQTT connect failed:", e)

def ensure_network(t):
    global wifi_ok, mqtt_up, next_try, last_online
    wifi_ok = wifi.radio.connected
    if not wifi_ok:
        mqtt_up = False
    if wifi_ok and mqtt_up:
        last_online = t
        return
    if t < next_try:
        return
    next_try = t + RETRY_S
    if not wifi_ok:
        feed()
        try:
            wifi.radio.connect(WIFI_SSID, WIFI_PASSWORD, timeout=6)
            try:
                wifi.radio.power_management = wifi.PowerManagement.NONE
            except Exception:
                pass
            wifi_ok = True
            print("WiFi connected:", wifi.radio.ipv4_address)
        except Exception as e:
            print("WiFi failed:", e)
            return
    feed()
    mqtt_connect()
    if mqtt_up:
        last_online = t

def publish_reading():
    global mqtt_up
    if not mqtt_up:
        return
    try:
        mqtt.publish(T_CO2, str(round(co2)), retain=True)
        mqtt.publish(T_TEMP, "{:.1f}".format(temp), retain=True)
        mqtt.publish(T_RH, "{:.0f}".format(rh), retain=True)
    except Exception as e:
        print("publish failed:", e)
        mqtt_up = False

# ---------------- main loop ----------------
draw()
while True:
    feed()
    now = time.monotonic()

    # 1) network (never blocks for long; local alarm keeps working when offline)
    ensure_network(now)
    if mqtt_up:
        try:
            mqtt.loop(timeout=1)
        except Exception as e:
            print("MQTT loop error:", e)
            mqtt_up = False
    else:
        time.sleep(1)

    if mqtt_up and mute_dirty:
        try:
            mqtt.publish(T_MUTE_STATE, "ON" if muted else "OFF", retain=True)
            mute_dirty = False
        except Exception:
            mqtt_up = False

    # 2) calibration requested from HA (sensor must have been in fresh air >= 2-5 min)
    if pending_cal:
        ref, pending_cal = pending_cal, None
        try:
            scd.forced_recalibration_reference = ref
            print("Calibrated to", ref)
            screen("Calibrated to", "{} ppm".format(ref))
        except Exception as e:
            print("calibration failed:", e)
            screen("Calibration", "failed")
        time.sleep(2)
        feed()

    # 3) sensor
    try:
        if scd.data_available:
            c, t, h = scd.CO2, scd.temperature, scd.relative_humidity
            sensor_errors = 0
            if c > 100:                      # ignore the 0 / garbage first reading
                co2, temp, rh = c, t, h
                last_data = now
                new_level = compute_level(co2, level)
                if new_level > level and new_level >= BEEP_FROM_LEVEL:
                    beep(new_level); last_alarm = now
                elif new_level < BEEP_FROM_LEVEL <= level:
                    beep("clear")
                elif new_level == 4 and now - last_alarm > REMIND_S:
                    beep(4); last_alarm = now
                level = new_level
                show_leds(level)
                publish_reading()
                draw()
                print("CO2 {:.0f} ppm  T {:.1f} C  RH {:.0f} %  level {}".format(co2, temp, rh, level))
                gc.collect()
    except Exception as e:
        sensor_errors += 1
        print("sensor error:", e)
        if sensor_errors > 5:
            microcontroller.reset()

    # 4) self-healing
    if now - last_data > NO_DATA_RESET_S:
        print("no sensor data, resetting")
        microcontroller.reset()
    if now - last_online > OFFLINE_RESET_S:
        print("offline too long, resetting")
        screen("Offline 10 min", "Rebooting...")
        time.sleep(1)
        microcontroller.reset()

