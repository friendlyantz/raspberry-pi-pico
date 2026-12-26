import math
import random
import time

import board
import busio
import digitalio
import rtc
import socketpool
import ssl
import wifi
import adafruit_ntp
import adafruit_requests
import adafruit_ssd1306

from secrets import WIFI_SSID, WIFI_PASSWORD, HA_LOCAL_URL, HA_CLOUD_URL, HA_TOKEN

HOTSPOT_WIFI_SSID = None
HOTSPOT_WIFI_PASSWORD = None
try:
    from secrets import (
        HOTSPOT_WIFI_SSID,
        HOTSPOT_WIFI_PASSWORD,
    )
except ImportError:
    pass

# Home Assistant's REST API returns the current state of this entity.
HA_ENTITY_ID = "sensor.arpansa_melbourne_uv_index"
RETRY_S = 15
BEEP_ON_S = 0.001
BEEPS_PER_UV_PER_S = 1.0
HA_POLL_INTERVAL_S = 60
DISPLAY_REFRESH_S = 5
BUTTON_DEBOUNCE_S = 0.05

HA_URLS = []
if HA_LOCAL_URL:
    HA_URLS.append(("LOCAL", HA_LOCAL_URL))
if HA_CLOUD_URL:
    HA_URLS.append(("CLOUD", HA_CLOUD_URL))
if not HA_TOKEN or not HA_URLS:
    raise ValueError("Set HA_TOKEN and at least one HA URL in secrets.py")
for _name, _url in HA_URLS:
    if not _url.startswith(("http://", "https://")):
        raise ValueError("{} HA URL must start with http:// or https://".format(_name))
if HA_CLOUD_URL and not HA_CLOUD_URL.startswith("https://"):
    raise ValueError("HA_CLOUD_URL must use HTTPS")

PROFILES = [{
    "name": "HOME",
    "wifi_ssid": WIFI_SSID,
    "wifi_password": WIFI_PASSWORD,
    "ha_urls": HA_URLS,
}]
if HOTSPOT_WIFI_SSID:
    if not HOTSPOT_WIFI_PASSWORD:
        raise ValueError("Set HOTSPOT_WIFI_PASSWORD in secrets.py")
    if not HA_CLOUD_URL:
        raise ValueError("Set HA_CLOUD_URL to use the hotspot profile")
    PROFILES.append({
        "name": "HOTSPOT",
        "wifi_ssid": HOTSPOT_WIFI_SSID,
        "wifi_password": HOTSPOT_WIFI_PASSWORD,
        "ha_urls": list(reversed(HA_URLS)),
    })

i2c = busio.I2C(board.GP5, board.GP4, frequency=400000)
oled = adafruit_ssd1306.SSD1306_I2C(128, 64, i2c)

buzzer = digitalio.DigitalInOut(board.GP22)
buzzer.direction = digitalio.Direction.OUTPUT
buzzer.value = False

led = digitalio.DigitalInOut(board.GP18)
led.direction = digitalio.Direction.OUTPUT
led.value = False

mute_button = digitalio.DigitalInOut(board.GP16)
mute_button.direction = digitalio.Direction.INPUT
mute_button.pull = digitalio.Pull.UP
muted = False
mute_button_state = mute_button.value
mute_button_raw_state = mute_button_state
mute_button_changed_at = time.monotonic()

pool = socketpool.SocketPool(wifi.radio)
ntp = adafruit_ntp.NTP(pool, tz_offset=0, cache_seconds=3600)
requests = adafruit_requests.Session(pool, ssl.create_default_context())
profile_index = 0
active_profile_index = None
current_uv = None
next_retry = 0
next_ha_poll = 0
next_ntp_sync = 0
next_beep = 0
last_uv_update = None
last_ha_source = None
ha_ok = False
clock_synced = False
last_error = None


def update_mute_button(now):
    global muted, mute_button_state, mute_button_raw_state, mute_button_changed_at

    raw_state = mute_button.value
    if raw_state != mute_button_raw_state:
        mute_button_raw_state = raw_state
        mute_button_changed_at = now
    elif (
        raw_state != mute_button_state
        and now - mute_button_changed_at >= BUTTON_DEBOUNCE_S
    ):
        mute_button_state = raw_state
        if not mute_button_state:
            muted = not muted
            print("Buzzer muted" if muted else "Buzzer unmuted")


def show_status(now, actual_rate):
    oled.fill(0)
    uv_text = "--" if current_uv is None else "{:.1f}".format(current_uv)
    profile_name = PROFILES[profile_index]["name"]
    wifi_text = "UP" if wifi.radio.connected else "DOWN"
    ha_text = "UP" if ha_ok else "DOWN"
    ip_text = str(wifi.radio.ipv4_address) if wifi.radio.connected else "--"
    age_text = "--" if last_uv_update is None else "{}s".format(
        int(now - last_uv_update)
    )
    rate = 0 if current_uv is None else current_uv * BEEPS_PER_UV_PER_S

    oled.text("UV: " + uv_text, 0, 0, 1)
    oled.text("{} W:{} HA:{}".format(profile_name, wifi_text, ha_text), 0, 12, 1)
    oled.text("IP:" + ip_text, 0, 24, 1)
    source_text = last_ha_source or "--"
    oled.text("{} update: {} ago".format(source_text, age_text), 0, 36, 1)
    rate_text = "T:{:.0f}/s A:{:.0f}/s".format(rate, actual_rate)
    if muted:
        rate_text += " MUTE"
    oled.text(rate_text, 0, 48, 1)
    error_text = "none" if last_error is None else str(last_error)[:15]
    oled.text("Err: " + error_text, 0, 56, 1)
    oled.show()


def fetch_uv():
    errors = []
    for source, base_url in PROFILES[profile_index]["ha_urls"]:
        if base_url.startswith("https://") and not clock_synced:
            errors.append("{}: device clock not synchronized".format(source))
            continue
        response = None
        try:
            url = base_url.rstrip("/") + "/api/states/" + HA_ENTITY_ID
            response = requests.get(
                url,
                headers={"Authorization": "Bearer " + HA_TOKEN},
                timeout=5,
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise RuntimeError("HTTP {}".format(response.status_code))
            state = response.json().get("state")
            if state in ("", "unknown", "unavailable", "none"):
                raise ValueError("UV sensor state is " + str(state))
            uv = float(state)
            if not math.isfinite(uv) or uv < 0:
                raise ValueError("UV state must be finite and non-negative")
            return uv, source
        except Exception as error:
            errors.append("{}: {}".format(source, error))
        finally:
            if response is not None:
                response.close()
    raise RuntimeError("; ".join(errors))


def ensure_wifi(now):
    global current_uv, next_retry, active_profile_index, profile_index
    global next_ha_poll, ha_ok, last_error

    if active_profile_index == profile_index and wifi.radio.connected:
        return True
    ha_ok = False
    if now < next_retry:
        return False
    next_retry = now + RETRY_S

    try:
        profile = PROFILES[profile_index]
        if active_profile_index != profile_index or not wifi.radio.connected:
            wifi.radio.stop_station()
            wifi.radio.start_station()
            wifi.radio.connect(
                profile["wifi_ssid"], profile["wifi_password"], timeout=6
            )
        active_profile_index = profile_index
        next_ha_poll = 0
        last_error = None
        print("Wi-Fi connected using", profile["name"])
        return True
    except Exception as error:
        current_uv = None
        ha_ok = False
        last_error = str(error)
        if len(PROFILES) > 1:
            profile_index = (profile_index + 1) % len(PROFILES)
            print("Connection failed; next trying", PROFILES[profile_index]["name"], error)
        else:
            print("Wi-Fi connection failed:", error)
        return False


def sync_clock(now):
    global clock_synced, next_ntp_sync

    if now < next_ntp_sync:
        return
    try:
        rtc.RTC().datetime = ntp.datetime
        clock_synced = True
        next_ntp_sync = time.monotonic() + 3600
        print("Clock synchronized:", time.localtime())
    except Exception as error:
        clock_synced = False
        next_ntp_sync = time.monotonic() + RETRY_S
        print("NTP clock sync failed:", error)


def click_rate(uv):
    return uv * BEEPS_PER_UV_PER_S


def random_click_delay(rate):
    return -math.log(max(random.random(), 1e-6)) / rate


show_status(time.monotonic(), 0)
next_display = 0
click_window_start = time.monotonic()
clicks_in_window = 0
actual_click_rate = 0

try:
    while True:
        now = time.monotonic()
        update_mute_button(now)
        wifi_ready = ensure_wifi(now)
        if wifi_ready:
            sync_clock(now)
        if wifi_ready and now >= next_ha_poll:
            try:
                current_uv, last_ha_source = fetch_uv()
                last_uv_update = time.monotonic()
                ha_ok = True
                last_error = None
                next_ha_poll = last_uv_update + HA_POLL_INTERVAL_S
                print("UV index:", current_uv, "via", last_ha_source)
            except Exception as error:
                print("Home Assistant request failed:", error)
                current_uv = None
                ha_ok = False
                last_error = str(error)
                next_ha_poll = time.monotonic() + RETRY_S

        now = time.monotonic()
        rate = click_rate(current_uv) if current_uv is not None else 0
        if rate > 0 and now >= next_beep:
            buzzer.value = not muted
            led.value = True
            time.sleep(BEEP_ON_S)
            buzzer.value = False
            led.value = False
            next_beep = time.monotonic() + random_click_delay(rate)
            clicks_in_window += 1

        if now >= next_display:
            elapsed = now - click_window_start
            actual_click_rate = clicks_in_window / elapsed if elapsed > 0 else 0
            show_status(now, actual_click_rate)
            clicks_in_window = 0
            click_window_start = now
            next_display = now + DISPLAY_REFRESH_S

        if rate > 0:
            time.sleep(0.001)
        elif not wifi_ready:
            time.sleep(0.1)
        else:
            time.sleep(0.01)
finally:
    buzzer.value = False
    buzzer.deinit()
    led.value = False
    led.deinit()
    mute_button.deinit()
