import math
import random
import time

import board
import busio
import digitalio
import microcontroller
import rtc
import socketpool
import struct
import ssl
import wifi
import adafruit_ntp
import adafruit_requests
import adafruit_ssd1306

from secrets import WIFI_SSID, WIFI_PASSWORD

HOTSPOT_WIFI_SSID = None
HOTSPOT_WIFI_PASSWORD = None
try:
    from secrets import (
        HOTSPOT_WIFI_SSID,
        HOTSPOT_WIFI_PASSWORD,
    )
except ImportError:
    pass

ARPANSA_URL = "https://uvdata.arpansa.gov.au/xml/uvvalues.xml"
ARPANSA_LOCATION_ID = "Melbourne"
ARPANSA_USER_AGENT = "CircuitPython-PicoUVTracker/1.0"
RETRY_S = 15
BEEP_ON_S = 0.001
BEEPS_PER_UV_PER_S = 1.0
UV_POLL_INTERVAL_S = 60
DISPLAY_REFRESH_S = 5
MAIN_SCREEN_S = 15
NETWORK_SCREEN_S = 5
BUTTON_DEBOUNCE_S = 0.05
RESET_HOLD_S = 2.0
DOSE_CHECKPOINT_S = 300
DOSE_STATE_MAGIC = b"UVD1"
DOSE_STATE_FORMAT = "<4sBfB"
DOSE_STATE_SIZE = struct.calcsize(DOSE_STATE_FORMAT)


class DebouncedButton:
    def __init__(self, pin):
        self.io = digitalio.DigitalInOut(pin)
        self.io.direction = digitalio.Direction.INPUT
        self.io.pull = digitalio.Pull.UP
        self.raw_state = self.io.value
        self.stable_state = self.raw_state
        self.changed_at = time.monotonic()
        self.press_started_at = None
        self.long_press_fired = False

    def pressed(self, now):
        raw_state = self.io.value
        if raw_state != self.raw_state:
            self.raw_state = raw_state
            self.changed_at = now
        elif (
            raw_state != self.stable_state
            and now - self.changed_at >= BUTTON_DEBOUNCE_S
        ):
            self.stable_state = raw_state
            if not self.stable_state:
                self.press_started_at = now
                self.long_press_fired = False
                return True
            self.press_started_at = None
            self.long_press_fired = False
        return False

    def held_for(self, now, duration):
        if (
            not self.stable_state
            and self.press_started_at is not None
            and not self.long_press_fired
            and now - self.press_started_at >= duration
        ):
            self.long_press_fired = True
            return True
        return False

    def deinit(self):
        self.io.deinit()


def encode_dose_state(dose_uv_minutes, tracking_active, sunscreen_active):
    flags = int(tracking_active) | (int(sunscreen_active) << 1)
    payload = struct.pack(
        "<4sBf", DOSE_STATE_MAGIC, flags, dose_uv_minutes
    )
    checksum = sum(payload) & 0xFF
    return payload + bytes((checksum,))


def decode_dose_state(record):
    if len(record) != DOSE_STATE_SIZE:
        raise ValueError("Saved UV dose state has the wrong size")
    magic, flags, dose_uv_minutes, checksum = struct.unpack(
        DOSE_STATE_FORMAT, record
    )
    if magic != DOSE_STATE_MAGIC or checksum != (sum(record[:-1]) & 0xFF):
        raise ValueError("Saved UV dose state failed its integrity check")
    if flags & ~0x03 or not math.isfinite(dose_uv_minutes) or dose_uv_minutes < 0:
        raise ValueError("Saved UV dose state contains invalid values")
    return dose_uv_minutes, bool(flags & 0x01), bool(flags & 0x02)


def load_dose_state():
    nvm = microcontroller.nvm
    if len(nvm) < DOSE_STATE_SIZE:
        raise RuntimeError("Pico NVM is too small for UV dose state")
    record = bytes(nvm[:DOSE_STATE_SIZE])
    if (
        record == b"\xff" * DOSE_STATE_SIZE
        or record == b"\x00" * DOSE_STATE_SIZE
    ):
        print("No saved UV dose state; starting fresh")
        return 0.0, False, False, False
    try:
        dose_uv_minutes, tracking_active, sunscreen_active = decode_dose_state(
            record
        )
        return dose_uv_minutes, tracking_active, sunscreen_active, True
    except ValueError as error:
        print("Saved UV dose state is invalid; starting fresh:", error)
        return 0.0, False, False, False


def save_dose_state(dose_uv_minutes, tracking_active, sunscreen_active):
    record = encode_dose_state(
        dose_uv_minutes, tracking_active, sunscreen_active
    )
    nvm = microcontroller.nvm
    if len(nvm) < len(record):
        raise RuntimeError("Pico NVM is too small for UV dose state")
    nvm[:len(record)] = record

PROFILES = [{
    "name": "HOME",
    "wifi_ssid": WIFI_SSID,
    "wifi_password": WIFI_PASSWORD,
}]
if HOTSPOT_WIFI_SSID:
    if not HOTSPOT_WIFI_PASSWORD:
        raise ValueError("Set HOTSPOT_WIFI_PASSWORD in secrets.py")
    PROFILES.append({
        "name": "HOTSPOT",
        "wifi_ssid": HOTSPOT_WIFI_SSID,
        "wifi_password": HOTSPOT_WIFI_PASSWORD,
    })

i2c = busio.I2C(board.GP5, board.GP4, frequency=400000)
oled = adafruit_ssd1306.SSD1306_I2C(128, 64, i2c)

buzzer = digitalio.DigitalInOut(board.GP14)
buzzer.direction = digitalio.Direction.OUTPUT
buzzer.value = False

led1 = digitalio.DigitalInOut(board.GP18)
led1.direction = digitalio.Direction.OUTPUT
led1.value = False

led2 = digitalio.DigitalInOut(board.GP19)
led2.direction = digitalio.Direction.OUTPUT
led2.value = False

led4 = digitalio.DigitalInOut(board.GP21)
led4.direction = digitalio.Direction.OUTPUT
led4.value = False

start_pause_button = DebouncedButton(board.GP10)
reset_dose_button = DebouncedButton(board.GP11)
sunscreen_button = DebouncedButton(board.GP12)
mute_button = DebouncedButton(board.GP13)
muted = False

pool = socketpool.SocketPool(wifi.radio)
ntp = adafruit_ntp.NTP(pool, tz_offset=0, cache_seconds=3600)
requests = adafruit_requests.Session(pool, ssl.create_default_context())
profile_index = 0
active_profile_index = None
current_uv = None
next_retry = 0
next_uv_poll = 0
next_ntp_sync = 0
next_beep = 0
last_uv_update = None
last_uv_source = None
uv_ok = False
clock_synced = False
last_error = None
(
    dose_uv_minutes,
    tracking_active,
    sunscreen_active,
    dose_state_found,
) = load_dose_state()
led2.value = sunscreen_active
led4.value = tracking_active
if not dose_state_found:
    save_dose_state(dose_uv_minutes, tracking_active, sunscreen_active)
    print("Initialized UV dose state")
else:
    print(
        "Restored UV dose: {:.1f} UVI-min; tracking {}; sunscreen {}".format(
            dose_uv_minutes,
            "on" if tracking_active else "paused",
            "on" if sunscreen_active else "off",
        )
    )
last_dose_update = time.monotonic()
next_dose_checkpoint = last_dose_update + DOSE_CHECKPOINT_S


def update_dose(now):
    global dose_uv_minutes, last_dose_update

    elapsed = now - last_dose_update
    if tracking_active and current_uv is not None and elapsed > 0:
        protection_factor = 0.2 if sunscreen_active else 1.0
        dose_uv_minutes += current_uv * elapsed * protection_factor / 60.0
    last_dose_update = now


def persist_dose_state():
    global next_dose_checkpoint

    save_dose_state(dose_uv_minutes, tracking_active, sunscreen_active)
    next_dose_checkpoint = time.monotonic() + DOSE_CHECKPOINT_S


def return_to_main_screen(now):
    global screen_cycle_start, next_display

    screen_cycle_start = now
    next_display = now


def update_control_buttons(now):
    global muted, tracking_active, dose_uv_minutes, sunscreen_active

    if mute_button.pressed(now):
        return_to_main_screen(now)
        muted = not muted
        print("Buzzer muted" if muted else "Buzzer unmuted")

    if start_pause_button.pressed(now):
        return_to_main_screen(now)
        tracking_active = not tracking_active
        persist_dose_state()
        print("UV tracking", "started" if tracking_active else "paused")

    if reset_dose_button.pressed(now):
        return_to_main_screen(now)
    if reset_dose_button.held_for(now, RESET_HOLD_S):
        return_to_main_screen(now)
        dose_uv_minutes = 0.0
        persist_dose_state()
        print("UV dose reset")

    if sunscreen_button.pressed(now):
        return_to_main_screen(now)
        sunscreen_active = not sunscreen_active
        persist_dose_state()
        print("Sunscreen mode", "on" if sunscreen_active else "off")


def show_main_screen(now):
    oled.fill(0)
    uv_text = "--" if current_uv is None else "{:.1f}".format(current_uv)
    if dose_uv_minutes < 1000:
        dose_text = "{:.1f}".format(dose_uv_minutes)
    elif dose_uv_minutes < 1000000:
        dose_text = "{:.1f}k".format(dose_uv_minutes / 1000)
    else:
        dose_text = "{:.1f}M".format(dose_uv_minutes / 1000000)
    age_text = "--" if last_uv_update is None else "{}s".format(
        int(now - last_uv_update)
    )

    oled.text("UVI", 0, 0, 1)
    oled.text("UVI-min", 68, 0, 1)
    oled.text(uv_text, 0, 10, 1, size=3)
    oled.text(dose_text, 68, 10, 1, size=2)

    tracking_text = "RUNNING" if tracking_active else "PAUSED"
    protection_text = "ON" if sunscreen_active else "OFF"
    if muted:
        protection_text += " MUTE"
    oled.text("TRACKING: " + tracking_text, 0, 36, 1)
    oled.text("PROTECTION: " + protection_text, 0, 46, 1)
    if reset_dose_button.stable_state is False:
        oled.text("Hold RESET 2s", 0, 56, 1)
    elif current_uv is None:
        oled.text("UV data unavailable", 0, 56, 1)
    else:
        oled.text("UV update: " + age_text, 0, 56, 1)
    oled.show()


def show_network_screen(now, actual_rate):
    oled.fill(0)
    profile_name = PROFILES[profile_index]["name"]
    wifi_text = "UP" if wifi.radio.connected else "DOWN"
    uv_text = "UP" if uv_ok else "DOWN"
    ip_text = str(wifi.radio.ipv4_address) if wifi.radio.connected else "--"
    age_text = "--" if last_uv_update is None else "{}s".format(
        int(now - last_uv_update)
    )
    rate = 0 if current_uv is None else current_uv * BEEPS_PER_UV_PER_S

    source_text = last_uv_source or "--"
    oled.text("NETWORK", 0, 0, 1)
    oled.text("{} W:{} UV:{}".format(profile_name, wifi_text, uv_text), 0, 8, 1)
    oled.text("IP:" + ip_text, 0, 16, 1)
    oled.text("{} updated:{}".format(source_text, age_text), 0, 24, 1)
    oled.text(
        "TRACKING: {}".format("RUNNING" if tracking_active else "PAUSED"),
        0,
        32,
        1,
    )
    protection_text = "ON" if sunscreen_active else "OFF"
    if muted:
        protection_text += " MUTE"
    oled.text("PROTECTION: " + protection_text, 0, 40, 1)
    rate_text = "T:{:.0f}/s A:{:.0f}/s".format(rate, actual_rate)
    oled.text(rate_text, 0, 48, 1)
    error_text = "none" if last_error is None else str(last_error)[:15]
    oled.text("Err:" + error_text, 0, 56, 1)
    oled.show()


def show_status(now, actual_rate):
    screen_cycle = MAIN_SCREEN_S + NETWORK_SCREEN_S
    phase = (now - screen_cycle_start) % screen_cycle
    if phase < MAIN_SCREEN_S:
        show_main_screen(now)
    else:
        show_network_screen(now, actual_rate)


def xml_tag_value(xml_text, tag):
    opening_tag = "<" + tag + ">"
    closing_tag = "</" + tag + ">"
    value_start = xml_text.find(opening_tag)
    if value_start < 0:
        raise ValueError("ARPANSA response missing " + opening_tag)
    value_start += len(opening_tag)
    value_end = xml_text.find(closing_tag, value_start)
    if value_end < 0:
        raise ValueError("ARPANSA response missing " + closing_tag)
    return xml_text[value_start:value_end].strip()


def parse_arpansa_uv(xml_text):
    location_tag = '<location id="' + ARPANSA_LOCATION_ID + '">'
    location_start = xml_text.find(location_tag)
    if location_start < 0:
        raise ValueError(
            "ARPANSA response missing station " + ARPANSA_LOCATION_ID
        )
    location_end = xml_text.find("</location>", location_start)
    if location_end < 0:
        raise ValueError("ARPANSA response has an incomplete station record")

    location_xml = xml_text[location_start:location_end]
    status = xml_tag_value(location_xml, "status")
    if status.lower() != "ok":
        raise ValueError("ARPANSA station status is " + status)
    uv = float(xml_tag_value(location_xml, "index"))
    if not math.isfinite(uv) or uv < 0:
        raise ValueError("ARPANSA UV index must be finite and non-negative")
    return uv


def fetch_uv():
    if not clock_synced:
        raise RuntimeError("Device clock not synchronized")
    response = None
    try:
        response = requests.get(
            ARPANSA_URL,
            headers={"User-Agent": ARPANSA_USER_AGENT},
            timeout=10,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise RuntimeError("ARPANSA HTTP {}".format(response.status_code))
        return parse_arpansa_uv(response.text), "ARPANSA"
    finally:
        if response is not None:
            response.close()


def ensure_wifi(now):
    global current_uv, next_retry, active_profile_index, profile_index
    global next_uv_poll, uv_ok, last_error

    if active_profile_index == profile_index and wifi.radio.connected:
        return True
    uv_ok = False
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
        next_uv_poll = 0
        last_error = None
        print("Wi-Fi connected using", profile["name"])
        return True
    except Exception as error:
        update_dose(time.monotonic())
        current_uv = None
        uv_ok = False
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


screen_cycle_start = time.monotonic()
show_status(screen_cycle_start, 0)
next_display = 0
click_window_start = time.monotonic()
clicks_in_window = 0
actual_click_rate = 0

try:
    while True:
        now = time.monotonic()
        update_dose(now)
        update_control_buttons(now)
        led2.value = sunscreen_active
        led4.value = tracking_active
        wifi_ready = ensure_wifi(now)
        if wifi_ready:
            sync_clock(now)
        if wifi_ready and now >= next_uv_poll:
            try:
                fetched_uv, fetched_source = fetch_uv()
                last_uv_update = time.monotonic()
                update_dose(last_uv_update)
                current_uv = fetched_uv
                last_uv_source = fetched_source
                uv_ok = True
                last_error = None
                next_uv_poll = last_uv_update + UV_POLL_INTERVAL_S
                print("UV index:", current_uv, "via", last_uv_source)
            except Exception as error:
                print("ARPANSA UV request failed:", error)
                update_dose(time.monotonic())
                current_uv = None
                uv_ok = False
                last_error = str(error)
                next_uv_poll = time.monotonic() + RETRY_S

        now = time.monotonic()
        rate = click_rate(current_uv) if current_uv is not None else 0
        if rate > 0 and now >= next_beep:
            buzzer.value = not muted
            led1.value = True
            time.sleep(BEEP_ON_S)
            buzzer.value = False
            led1.value = False
            next_beep = time.monotonic() + random_click_delay(rate)
            clicks_in_window += 1

        if (
            tracking_active
            and current_uv is not None
            and now >= next_dose_checkpoint
        ):
            persist_dose_state()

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
    led1.value = False
    led1.deinit()
    led2.value = False
    led2.deinit()
    led4.value = False
    led4.deinit()
    start_pause_button.deinit()
    reset_dose_button.deinit()
    sunscreen_button.deinit()
    mute_button.deinit()
