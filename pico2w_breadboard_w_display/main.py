# main.py - Pico desk kit (52Pi Breadboard Kit Plus + Pico 2W) <-> Home Assistant over MQTT
# MicroPython. Files on the Pico: main.py, kitlcd.py, kitio.py, scd30.py, secrets.py, lib/umqtt/simple.py
#
# What it does (v1):
#   - Boot screens, Wi-Fi + MQTT with auto-reconnect, availability (LWT), optional watchdog
#   - HA auto-discovery: "Do not disturb" switch + device triggers for buttons/joystick
#   - Air page: CO2 / temperature / humidity from the SCD30 wired to the kit (I2C1: SDA GP18,
#     SCL GP19), published to the old MQTT topics (CO2, sensirion_*) so HA's sensors carry on.
#     Without the sensor it falls back to reading those topics. Plus a 24 h CO2 graph (5-min
#     averages recorded on the Pico, saved to flash every 15 min) with 800 / 1200 ppm threshold
#     lines and 24 h min / avg / max. HA button "Calibrate CO2 to 420 ppm" (fresh air only).
#   - CO2 cards: >= 800 ppm "Ventilate soon" (warn), >= 1200 ppm "Open a window" (alert), repeated
#     every 15 min while it stays high; a rising tone when it's back below 750 ppm.
#   - Notification cards: HA publishes JSON to picokit/notify -> full-screen card, sound, RGB
#       K1 (right) short or tap = OK,   K2 (left) short = snooze sounds 30 min
#   - Notifications page: last 6 notifications
#   - Garden pages (one per area, e.g. Balcony / Kitchen / Living): soil moisture tiles from the
#     retained JSON that HA publishes to picokit/garden. Each tile: soil %, battery (incl.
#     "100%?" when a just-low battery suddenly reports full without a recorded replacement)
#     and a 7-day sparkline (one point per 2 h, day markers; the newest point follows the live
#     reading) recorded on the Pico itself and saved to flash.
#     Balcony plants dropping below the watering threshold raise a warn card, repeated every
#     6 h while still dry; newly low garden batteries raise an info card.
#   - Weather page: BOM St Kilda now, big UV block, today, 5-day strip, warnings and a wind graph
#     in knots: last 6 h recorded on the Pico (every 15 min, saved to flash) + next 24 h from the
#     BOM hourly forecast. Data from the retained JSON that HA publishes to picokit/weather.
#   - Pages cycle automatically (CYCLE_S), pause for CYCLE_PAUSE_S after any input; HA switch
#     "Auto cycle pages". Tap right third of the screen = next page, left third = previous.
#   - Joystick left/right = change page. When no card is shown:
#       K1 short / K1 long / K2 short / joystick up/down (+hold) are sent to HA as triggers
#       K2 long = toggle Do-not-disturb locally
#   - Silence: Do-not-disturb (HA switch or K2 long) and quiet hours mute EVERY sound (alerts,
#     reminders, clicks) and switch the RGB LED off; cards still show. Quiet hours are set from
#     HA (switch "Quiet hours" + texts "Quiet hours start/end", HH:MM) and saved on the Pico, so
#     they keep working when HA is down. Binary sensor "Silent" shows the current state.
#   - Reliability: watchdog on (reboots a hung Pico after 8 s), errors in the main loop are caught,
#     logged to crash.log on the Pico and reported to HA (diagnostic sensors: Uptime, Free memory,
#     Last reset, Last error, Errors). Thonny Stop switches the watchdog off so you can work in
#     Thonny; or hold K2 (left) while plugging in / resetting = safe mode, no watchdog.

import time, json, gc, network, machine, sys, io, os
from umqtt.simple import MQTTClient
import kitlcd as L
import kitio as IO
try:
    import scd30
except ImportError:
    scd30 = None
from secrets import WIFI_SSID, WIFI_PASSWORD, MQTT_BROKER, MQTT_PORT, MQTT_USERNAME, MQTT_PASSWORD

# ---------------- settings ----------------
DEVICE_ID = "picokit"
WATCHDOG = True            # reboot after 8 s if the loop hangs (Thonny Stop turns it off; K2 at boot = off)
LOG_FILE = "crash.log"     # last ~3 KB of caught errors (open it in Thonny's Files pane)
REASON_FILE = "reset_reason.txt"   # why the script itself rebooted the Pico (read once at boot)
DIAG_MIN = 5               # publish diagnostics to HA every 5 min
TZ_OFFSET_H = 10           # standard-time offset from UTC (10 = AEST, Melbourne)
DST_RULE = "AU"            # "AU" (1st Sun Oct..1st Sun Apr, VIC/NSW/ACT/TAS), "EU" or None
TOPIC_CO2, TOPIC_TEMP, TOPIC_RH = "CO2", "sensirion_temperature", "sensirion_humidity"
CO2_WARN, CO2_ALERT = 800, 1200
CO2_SDA, CO2_SCL = 18, 19  # SCD30 on I2C1; CO2_SDA = None = read CO2 from the MQTT topics instead
CO2_HYST = 50              # ppm below a threshold before its warning clears (no flapping)
CO2_REMIND_MIN = 15        # show the CO2 card again this often while CO2 stays high (0 = never)
CO2_STALE_S = 120          # no reading for this long -> restart the sensor's measurements
SNOOZE_MIN = 30
QUIET_DEFAULT = {"on": True, "start": "22:00", "end": "07:30"}   # until HA sets them
CFG_FILE = "kit_settings.json"     # quiet-hours settings received from HA, kept across reboots
ALERT_REPEAT_MIN = 5       # re-beep unacknowledged "alert" cards
HISTORY = 6
RGB_DIM = 6                # brightness of the idle CO2 colour on the RGB LED (0 = off)
ALERT_GROUPS = ("Balcony",)   # garden areas that raise a card when a plant gets dry
DRY_HYST = 5               # % above threshold before a plant counts as watered again
STALE_MIN = 6 * 60         # sensor shown as "no data" after this many minutes
LOW_BATT = 10              # battery % shown as low
DRY_REMIND_H = 6           # repeat the "water the plants" card while still dry (0 = never)
HIST_SLOT_S = 2 * 3600     # one history sample per 2 h
HIST_LEN = 84              # 84 x 2 h = 7 days
HIST_FILE = "garden_hist.json"
HIST_SAVE_MIN = 120        # write history to flash every 2 h
# Page order. "GARDEN" expands to the garden areas in the order HA sends them.
PAGE_ORDER = ["Weather", "GARDEN", "Air", "Notifications"]
CYCLE_S = 20               # seconds per page when auto-cycling
CYCLE_PAUSE_S = 120        # pause cycling this long after any button / joystick / touch
CYCLE_SKIP = ("Notifications",)
WEATHER_TITLE = "St Kilda"
WIND_PAST_H = 6            # hours of observed wind kept for the graph
WIND_FUTURE_H = 24         # hours of forecast shown
WIND_SAMPLE_S = 15 * 60    # observed wind sample interval
WIND_FILE = "wind_hist.json"   # observed wind, saved after every sample (survives reboots)
CO2_HIST_H = 24            # hours of CO2 shown on the Air page graph
CO2_SAMPLE_S = 5 * 60      # one averaged point per 5 min (24 h = 288 points, ~5 KB file)
CO2_SAVE_MIN = 15          # write CO2 history to flash this often (lose at most this on reboot)
CO2_FILE = "co2_hist.json"

T = DEVICE_ID
T_AVAIL = T + "/status"
T_NOTIFY = T + "/notify"
T_EVENT = T + "/event"
T_DND_SET, T_DND_STATE = T + "/dnd/set", T + "/dnd/state"
T_HA_STATUS = "homeassistant/status"
T_GARDEN = T + "/garden"
T_WEATHER = T + "/weather"
T_CYCLE_SET, T_CYCLE_STATE = T + "/cycle/set", T + "/cycle/state"
T_QON_SET, T_QON_STATE = T + "/quiet/enabled/set", T + "/quiet/enabled/state"
T_QSTART_SET, T_QSTART_STATE = T + "/quiet/start/set", T + "/quiet/start/state"
T_QEND_SET, T_QEND_STATE = T + "/quiet/end/set", T + "/quiet/end/state"
T_SILENT = T + "/silent"
T_DIAG = T + "/diag"
T_CO2_CAL = T + "/co2/calibrate"   # payload: reference ppm (HA button sends 420)

# ---------------- colours ----------------
rgb = L.rgb
BLACK, WHITE, GREY = L.BLACK, L.WHITE, rgb(120, 120, 120)
DARK = rgb(25, 25, 35)
HDR_BG = rgb(20, 40, 70)
C_GOOD, C_WARN, C_BAD = rgb(0, 200, 80), rgb(255, 170, 0), rgb(255, 40, 40)
CARD_BG = {"info": rgb(0, 70, 160), "warn": rgb(190, 100, 0), "alert": rgb(170, 0, 0)}
CARD_RGB = {"info": (0, 0, 40), "warn": (40, 18, 0), "alert": (60, 0, 0)}
CARD_SOUND = {"info": "info", "warn": "notify", "alert": "alert"}

# ---------------- state ----------------
S = {
    "page": 0, "card": None, "history": [], "dnd": False, "snooze_start": None,
    "co2": None, "temp": None, "rh": None,
    "redraw": True, "air_dirty": False, "dnd_dirty": True, "disc_dirty": True,
    "wifi": False, "mqtt": False, "last_alert_beep": 0,
    "garden": None, "dry": None, "garden_dirty": False,
    "lowset": None, "dry_alert_t": 0,
    "weather": None, "weather_dirty": False,
    "cycle": True, "cycle_dirty": True, "last_input": -10_000_000, "last_flip": 0,
    "q_dirty": True, "co2_graph_dirty": False, "co2_unsaved": False,
    "co2_level": 0, "co2_card_t": 0,
    "errs": 0, "last_err": "", "touch_errs": 0, "reset": "",
}

# ---------------- quiet-hours settings (from HA, saved on the Pico) ----------------
Q = dict(QUIET_DEFAULT)

def cfg_load():
    try:
        with open(CFG_FILE) as f:
            d = json.load(f)
        for k in ("on", "start", "end"):
            if k in d:
                Q[k] = d[k]
        print("quiet hours:", Q)
    except Exception:
        pass

def cfg_save():
    try:
        with open(CFG_FILE, "w") as f:
            json.dump(Q, f)
    except Exception as e:
        print("settings save failed:", e)

def valid_hm(v):
    try:
        h, m = v.split(":")
        return len(v) == 5 and 0 <= int(h) < 24 and 0 <= int(m) < 60
    except Exception:
        return False

# ---------------- garden history (kept on the Pico, saved to flash) ----------------
H = {"slot": None, "h": {}, "low": {}}   # h: name -> list of soil % (-1 = none); low: name -> epoch

def hist_load():
    try:
        with open(HIST_FILE) as f:
            d = json.load(f)
        H["low"] = d.get("low", {})
        if d.get("slot_s") == HIST_SLOT_S and d.get("len") == HIST_LEN:
            H["slot"] = d.get("slot"); H["h"] = d.get("h", {})
        else:
            print("history format changed, starting fresh")
        print("garden history loaded:", len(H["h"]), "sensors")
    except Exception as e:
        print("no garden history yet:", e)

def hist_save():
    try:
        H["slot_s"] = HIST_SLOT_S; H["len"] = HIST_LEN
        with open(HIST_FILE, "w") as f:
            json.dump(H, f)
    except Exception as e:
        print("history save failed:", e)

def hist_sample():
    t = time.time()
    if time.gmtime(t)[0] < 2024:          # clock not set yet
        return False
    slot = t // HIST_SLOT_S
    if H["slot"] == slot:
        return False
    current = {}
    if S["garden"]:
        for area, items in S["garden"]["groups"]:
            for it in items:
                current[it[0]] = it[1] if (it[3] >= 0 and it[3] <= STALE_MIN) else -1
    gap = HIST_LEN if H["slot"] is None else min(HIST_LEN, slot - H["slot"])
    for name in set(list(H["h"].keys()) + list(current.keys())):
        lst = H["h"].get(name) or [-1] * HIST_LEN
        if gap > 1:
            lst = lst[gap - 1:] + [-1] * (gap - 1)
        lst = lst[1:] + [current.get(name, -1)]
        H["h"][name] = lst[-HIST_LEN:]
    H["slot"] = slot
    return True

def hist_live(d):
    """Newest history point = latest fresh reading, so a watering shows on the graph at once.
    The point is fixed when the next 2-h slot starts (hist_sample)."""
    if H["slot"] is None:
        return
    for area, items in d["groups"]:
        for it in items:
            name, m, age = it[0], it[1], it[3]
            lst = H["h"].get(name)
            if lst and m >= 0 and 0 <= age <= STALE_MIN:
                lst[-1] = m

def pages():
    out = []
    for p in PAGE_ORDER:
        if p == "GARDEN":
            if S["garden"]:
                out += [x[0] for x in S["garden"]["groups"]]
        else:
            out.append(p)
    return out

def is_garden(name):
    return name not in ("Air", "Notifications", "Weather")

def page_name():
    p = pages()
    S["page"] %= len(p)
    return p[S["page"]]

# ---------------- helpers ----------------
def ticks():
    return time.ticks_ms()

def since(t0):
    return time.ticks_diff(ticks(), t0)

def text_c(s, y, fg, bg, scale):
    maxc = L.W // (8 * scale)
    s = s[:maxc]
    L.text(s, (L.W - len(s) * 8 * scale) // 2, y, fg, bg, scale)

def wrap(s, n):
    words, lines, cur = s.split(), [], ""
    for w in words:
        while len(w) > n:
            if cur:
                lines.append(cur); cur = ""
            lines.append(w[:n]); w = w[n:]
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= n:
            cur += " " + w
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines

def co2_colour(v):
    if v is None:
        return GREY
    return C_GOOD if v < CO2_WARN else C_WARN if v < CO2_ALERT else C_BAD

def _mins(hm):
    h, m = hm.split(":")
    return int(h) * 60 + int(m)

_quiet = [None, False]                   # cached per minute: [minute, result]

def quiet_now():
    if not Q["on"]:
        return False
    minute = time.time() // 60
    if _quiet[0] != minute:
        lt = local_time()
        if lt[0] < 2024:                 # clock not set yet
            return False
        now, a, b = lt[3] * 60 + lt[4], _mins(Q["start"]), _mins(Q["end"])
        _quiet[0] = minute
        if a == b:
            _quiet[1] = False            # empty window
        else:
            _quiet[1] = a <= now < b if a < b else (now >= a or now < b)   # may cross midnight
    return _quiet[1]

def set_quiet(key, value):
    if Q.get(key) == value:              # retained repeat after a reconnect: no flash write
        return
    Q[key] = value
    _quiet[0] = None                     # re-evaluate now
    cfg_save()
    S["q_dirty"] = True

def silent():
    return S["dnd"] or quiet_now()

def play(name):
    # every sound goes through here: nothing plays in Do-not-disturb or quiet hours
    if not silent():
        IO.play(name)

def sounds_allowed():
    if silent():
        return False
    if S["snooze_start"] is not None:
        if since(S["snooze_start"]) < SNOOZE_MIN * 60_000:
            return False
        S["snooze_start"] = None
    return True

# ---------------- clock (NTP + offset + optional EU DST) ----------------
def _last_sunday(y, m):
    d = 31
    while True:
        try:
            t = time.mktime((y, m, d, 1, 0, 0, 0, 0))   # 01:00 UTC
            if time.gmtime(t)[1] == m and time.gmtime(t)[6] == 6:
                return t
        except Exception:
            pass
        d -= 1

def _first_sunday(y, m):
    for d in range(1, 8):
        t = time.mktime((y, m, d, 0, 0, 0, 0, 0))   # 00:00 UTC
        if time.gmtime(t)[6] == 6:
            return t

def local_time():
    t = time.time()
    off = TZ_OFFSET_H * 3600
    y = time.gmtime(t)[0]
    if DST_RULE == "EU":
        if _last_sunday(y, 3) <= t < _last_sunday(y, 10):
            off += 3600
    elif DST_RULE == "AU":
        # starts 1st Sun Oct 02:00 AEST, ends 1st Sun Apr 03:00 AEDT = both Sat 16:00 UTC
        if t >= _first_sunday(y, 10) - 8 * 3600 or t < _first_sunday(y, 4) - 8 * 3600:
            off += 3600
    return time.localtime(t + off)

def hhmm():
    lt = local_time()
    if lt[0] < 2024:
        return "--:--"
    return "{:02d}:{:02d}".format(lt[3], lt[4])

def sync_time():
    try:
        import ntptime
        ntptime.settime()
        print("time synced", hhmm())
    except Exception as e:
        print("NTP failed:", e)

# ---------------- drawing ----------------
def draw_status():
    # small connection dot + DND marker, left of the clock
    col = C_GOOD if S["mqtt"] else (C_WARN if S["wifi"] else C_BAD)
    L.fill_rect(L.W - 118, 13, 10, 10, col)
    L.text("DND" if silent() else "   ", L.W - 172, 10, C_WARN, HDR_BG, 2)

def draw_clock():
    L.text(hhmm(), L.W - 90, 10, WHITE, HDR_BG, 2)

def draw_header():
    L.fill_rect(0, 0, L.W, 36, HDR_BG)
    name = page_name()
    if S["garden"] and is_garden(name):
        name = "{} <{}%".format(name, S["garden"]["thr"])
    elif name == "Weather":
        name = WEATHER_TITLE
    L.text(name[:17], 10, 10, WHITE, HDR_BG, 2)
    draw_status()
    draw_clock()

def draw_footer(left, right, bg=DARK):
    L.fill_rect(0, L.H - 30, L.W, 30, bg)
    L.text(left, 8, L.H - 22, GREY if bg == DARK else WHITE, bg, 2)
    L.text(right, L.W - 8 - len(right) * 16, L.H - 22, GREY if bg == DARK else WHITE, bg, 2)

# --- CO2 history: list of (epoch, ppm) 5-min averages, saved to flash ---
CO2H = []
_co2_acc = [None, 0, 0]          # [slot, sum, count] of the slot being averaged

def co2_load():
    try:
        with open(CO2_FILE) as f:
            for e, v in json.load(f):
                CO2H.append((e, v))
        print("CO2 history loaded:", len(CO2H), "points")
    except Exception as e:
        print("no CO2 history yet:", e)

def co2_save():
    try:
        with open(CO2_FILE, "w") as f:
            json.dump([list(p) for p in CO2H], f)
        S["co2_unsaved"] = False
    except Exception as e:
        print("CO2 save failed:", e)

def co2_add(v):
    t = time.time()
    if time.gmtime(t)[0] < 2024:          # clock not set yet
        return
    slot = t // CO2_SAMPLE_S
    a = _co2_acc
    if a[0] == slot:
        a[1] += v; a[2] += 1
        return
    if a[0] is not None and a[2]:          # slot finished -> store its average
        e = a[0] * CO2_SAMPLE_S + CO2_SAMPLE_S // 2
        if CO2H and CO2H[-1][0] // CO2_SAMPLE_S == a[0]:
            CO2H.pop()                     # same slot as a point loaded from flash
        CO2H.append((e, int(a[1] / a[2] + 0.5)))
        while CO2H and t - CO2H[0][0] > CO2_HIST_H * 3600 + CO2_SAMPLE_S:
            CO2H.pop(0)
        S["co2_graph_dirty"] = True; S["co2_unsaved"] = True
    a[0], a[1], a[2] = slot, v, 1

# --- SCD30 on the kit (I2C1). Without it, CO2 still comes from the MQTT topics as before ---
SCD = None
_scd = {"next": 0, "last": 0, "errs": 0}

def scd_init():
    global SCD
    if CO2_SDA is None or scd30 is None:
        return
    try:
        s = scd30.SCD30(sda=CO2_SDA, scl=CO2_SCL)
        if scd30.ADDR not in s.i2c.scan():
            print("no SCD30 on GP{}/GP{} - CO2 from MQTT".format(CO2_SDA, CO2_SCL))
            return
        s.start()                          # keeps the interval / ASC stored in the sensor
        SCD = s
        _scd["last"] = ticks()
        print("SCD30 ok, firmware", s.firmware(), "| interval", s.interval, "s | ASC", s.asc)
    except Exception as e:
        log_err("scd30 init", e)

def scd_poll():
    # called every loop; talks to the sensor about once a second (~10 ms each time)
    if SCD is None or since(_scd["next"]) < 0:
        return
    _scd["next"] = time.ticks_add(ticks(), 1000)
    try:
        if SCD.data_ready():
            c, t, h = SCD.read()
            _scd["errs"] = 0
            if c > 100:                    # the first reading after a start can be 0 / garbage
                _scd["last"] = ticks()
                on_air(c, t, h)
    except Exception as e:
        _scd["errs"] += 1
        if _scd["errs"] in (3, 30):        # log a run of errors once, not every second
            log_err("scd30", e)
    if since(_scd["last"]) > CO2_STALE_S * 1000:
        _scd["last"] = ticks()
        try:
            SCD.start()
        except Exception as e:
            log_err("scd30 restart", e)

def on_air(co2, temp, rh):
    S["co2"], S["temp"], S["rh"] = co2, temp, rh
    S["air_dirty"] = True
    co2_add(co2)
    co2_alarm(co2)
    update_rgb()
    publish(TOPIC_CO2, str(int(co2 + 0.5)), True)       # same topics/format as the old CO2 board,
    publish(TOPIC_TEMP, "{:.1f}".format(temp), True)    # so HA's sensor.co2 etc. keep working
    publish(TOPIC_RH, "{:.0f}".format(rh), True)

def co2_level(v, cur):
    # 0 = fine, 1 = >= CO2_WARN, 2 = >= CO2_ALERT; a level clears CO2_HYST below its threshold
    lvl = cur
    while lvl < 2 and v >= (CO2_WARN, CO2_ALERT)[lvl]:
        lvl += 1
    while lvl > 0 and v < (CO2_WARN, CO2_ALERT)[lvl - 1] - CO2_HYST:
        lvl -= 1
    return lvl

def co2_card(v, lvl):
    S["co2_card_t"] = ticks()
    new_notification(json.dumps({
        "title": "CO2 {} ppm".format(int(v + 0.5)),
        "message": "Open a window - the air is stale" if lvl == 2 else "Ventilate soon",
        "level": "alert" if lvl == 2 else "warn"}))
    S["card"]["co2"] = True

def co2_alarm(v):
    # sounds go through new_notification / play, so DND, quiet hours and snooze silence them
    old = S["co2_level"]
    new = co2_level(v, old)
    S["co2_level"] = new
    if new > old:
        co2_card(v, new)
    elif new == 0 and old:
        if S["card"] and S["card"].get("co2"):          # air is fine again: drop the open CO2 card
            S["card"] = None; S["redraw"] = True
            IO.led1(False)
        play("ok")                                      # rising tone = back to normal
    elif new and CO2_REMIND_MIN and not S["card"] \
            and since(S["co2_card_t"]) > CO2_REMIND_MIN * 60_000:
        co2_card(v, new)

def co2_calibrate(msg):
    try:
        ref = int(float(msg))
    except ValueError:
        return
    if SCD is None or not 400 <= ref <= 2000:
        return
    try:
        SCD.calibrate(ref)
        new_notification(json.dumps({"title": "CO2 sensor calibrated",
                                     "message": "Reference set to {} ppm".format(ref),
                                     "level": "info", "sound": False}))
    except Exception as e:
        log_err("scd30 calibrate", e)

def _dash_h(x0, y, w, col):
    for x in range(x0, x0 + w, 6):
        L.fill_rect(x, y, min(3, x0 + w - x), 1, col)

def draw_co2_graph(x0, y0, w, h):
    now = time.time()
    span = CO2_HIST_H
    pts = [((e - now) / 3600, v) for e, v in CO2H if (e - now) / 3600 >= -span]
    if S["co2"] is not None:
        pts.append((0, int(S["co2"])))     # live end of the line
    vals = [v for t, v in pts]
    lo = min([400] + vals) // 100 * 100
    hi = max([1400] + [v + 100 for v in vals])
    step = 200 if hi - lo <= 1200 else 400 if hi - lo <= 2400 else 1000
    hi = (hi + step - 1) // step * step
    def X(t):
        return x0 + int((t + span) * (w - 1) / span)
    def Y(v):
        return y0 + h - 1 - int((min(max(v, lo), hi) - lo) * (h - 2) / (hi - lo))
    # summary line above the graph
    L.fill_rect(0, y0 - 14, L.W, 12, BLACK)
    hv = [v for e, v in CO2H if now - e <= span * 3600]
    if hv:
        parts(x0, y0 - 13, [("{}h  ".format(span), GREY),
              ("min ", GREY), (str(min(hv)), co2_colour(min(hv))),
              ("  avg ", GREY), (str(sum(hv) // len(hv)), co2_colour(sum(hv) // len(hv))),
              ("  max ", GREY), (str(max(hv)), co2_colour(max(hv)))], 1)
    L.fill_rect(0, y0, x0, h + 12, BLACK)
    L.fill_rect(x0, y0, w, h, SPARK_BG)
    for k in range((lo // step + 1) * step, hi, step):    # grid + labels
        L.fill_rect(x0, Y(k), w, 1, GRID)
        L.text(str(k), x0 - 2 - len(str(k)) * 8, Y(k) - 3, GREY, BLACK, 1)
    if lo < CO2_WARN < hi:
        _dash_h(x0, Y(CO2_WARN), w, C_WARN)
    if lo < CO2_ALERT < hi:
        _dash_h(x0, Y(CO2_ALERT), w, C_BAD)
    L.fill_rect(x0, y0 + h + 1, w, 10, BLACK)
    for hh in range(-span, 1, 6):                         # time ticks
        x = X(hh)
        L.fill_rect(x, y0, 1, h, WHITE if hh == 0 else GRID)
        lab = "now" if hh == 0 else "{:+d}h".format(hh)
        lx = min(max(x - len(lab) * 4, x0), x0 + w - len(lab) * 8)
        L.text(lab, lx, y0 + h + 2, WHITE if hh == 0 else GREY, BLACK, 1)
    # line, 2 px thick, each segment coloured by its CO2 level; gaps (sensor/Pico off) left open
    gap = 3 * CO2_SAMPLE_S / 3600
    prev = None
    for t, v in pts:
        x, y = X(t), Y(v)
        col = co2_colour(v)
        if prev and t - prev[0] <= gap and x > prev[1]:
            px, py = prev[1], prev[2]
            ly = py
            for xx in range(px + 1, x + 1):
                yy = py + (y - py) * (xx - px) // (x - px)
                L.fill_rect(xx, min(ly, yy), 1, abs(yy - ly) + 2, col)
                ly = yy
        else:
            L.fill_rect(x, y, 1, 2, col)
        prev = (t, x, y)
    if len(CO2H) < 2:
        L.text("history fills in", x0 + 6, y0 + 6, GREY, SPARK_BG, 1)

def draw_air_values():
    v = S["co2"]
    col = co2_colour(v)
    L.fill_rect(0, 38, L.W, 74, BLACK)
    L.text("----" if v is None else str(int(v)), 14, 44, col, BLACK, 7)
    lvl = "" if v is None else ("good" if v < CO2_WARN else "ventilate soon" if v < CO2_ALERT else "OPEN A WINDOW")
    L.text("ppm CO2", 250, 44, GREY, BLACK, 2)
    L.text(lvl, 250, 66, col, BLACK, 2)
    t = "--.-" if S["temp"] is None else "{:.1f}".format(S["temp"])
    h = "--" if S["rh"] is None else "{:.0f}".format(S["rh"])
    L.text("{} C  {} %RH".format(t, h), 250, 90, WHITE, BLACK, 2)

def draw_air():
    draw_air_values()
    draw_co2_graph(40, 132, L.W - 48, 128)
    S["co2_graph_dirty"] = False

def draw_notifications():
    L.fill_rect(0, 36, L.W, L.H - 66, BLACK)
    if not S["history"]:
        text_c("no notifications", 140, GREY, BLACK, 2)
        return
    y = 44
    for n in S["history"]:
        col = CARD_BG.get(n["level"], GREY)
        L.fill_rect(0, y, 6, 36, col)
        L.text("{} {}".format(n["time"], n["title"])[:28], 14, y, WHITE, BLACK, 2)
        L.text(n["message"][:56], 14, y + 22, GREY, BLACK, 1)
        y += 40

def draw_card():
    n = S["card"]
    bg = CARD_BG.get(n["level"], CARD_BG["info"])
    L.fill(bg)
    text_c(n["title"], 24, WHITE, bg, 4)
    lines = wrap(n["message"], 20)[:5]
    y = 80 + (5 - len(lines)) * 16
    for ln in lines:
        text_c(ln, y, WHITE, bg, 3)
        y += 32
    L.text(n["time"], 8, 260, WHITE, bg, 2)
    draw_footer("< K2 snooze", "OK K1 >", bg)

TILE_BG = rgb(30, 30, 42)
SPARK_BG = rgb(18, 18, 26)
THR_LINE = rgb(110, 40, 40)

def _item(it):
    # tolerate older 4-field payloads
    it = list(it) + [0, -1]
    return it[0], it[1], it[2], it[3], it[4], it[5]

def battery_note(name, batt, low, rep_days):
    """Returns (text, colour). Remembers low events to catch fake 100% readings."""
    now = time.time()
    if low or (0 <= batt <= LOW_BATT):
        return "bat {}%".format(batt if batt >= 0 else "?"), C_BAD
    if batt >= 90 and name in H["low"]:
        replaced_at = now - rep_days * 86400 if rep_days >= 0 else 0
        if replaced_at < H["low"][name]:
            return "bat {}%?".format(batt), C_WARN     # jumped to full without a replacement
        del H["low"][name]                            # replacement recorded: trust it
    if batt < 0:
        return "bat --", GREY
    return "bat {}%".format(batt), GREY

def spark(x, y, w, h, data, thr, col):
    L.fill_rect(x, y, w, h, SPARK_BG)
    ty = y + h - 1 - (thr * (h - 1)) // 100                       # threshold line
    for xx in range(x, x + w, 4):
        L.fill_rect(xx, ty, 2, 1, THR_LINE)
    n = len(data)
    per_day = 86400 // HIST_SLOT_S                                  # day markers
    for k in range(n - 1 - per_day, 0, -per_day):
        L.fill_rect(x + (k * (w - 1)) // (n - 1), y, 1, h, TILE_BG)
    prev = None
    for i, v in enumerate(data):
        px = x + (i * (w - 1)) // (n - 1)
        if v < 0:
            prev = None
            continue
        py = y + h - 1 - (min(v, 100) * (h - 1)) // 100
        if prev is None:
            L.fill_rect(px, py, 1, 1, col)
        else:
            top, bot = min(prev[1], py), max(prev[1], py)
            L.fill_rect(prev[0] + 1, prev[1], max(px - prev[0] - 1, 0), 1, col)
            L.fill_rect(px, top, 1, bot - top + 1, col)
        prev = (px, py)

def draw_garden(area):
    L.fill_rect(0, 36, L.W, L.H - 66, BLACK)
    g = S["garden"]
    items = []
    for name, lst in g["groups"]:
        if name == area:
            items = lst
    if not items:
        return
    thr = g["thr"]
    n = len(items)
    cols = 3 if n > 4 else 2
    rows = (n + cols - 1) // cols
    top, gap = 40, 4
    tw = (L.W - gap * (cols + 1)) // cols
    th = (L.H - 30 - top - gap * rows) // rows
    for i, it in enumerate(items):
        pname, m, batt, age, low, rep_days = _item(it)
        x = gap + (i % cols) * (tw + gap)
        y = top + (i // cols) * (th + gap)
        stale = age < 0 or age > STALE_MIN
        if m < 0 or stale:
            col = GREY
        elif m < thr:
            col = C_BAD
        elif m < thr + 10:
            col = C_WARN
        else:
            col = C_GOOD
        L.fill_rect(x, y, tw, th, TILE_BG)
        L.fill_rect(x, y, 6, th, col)
        # name, then value, then sparkline, then battery / stale line
        L.text(pname[:(tw - 18) // 16], x + 12, y + 6, WHITE, TILE_BG, 2)
        val = "--" if m < 0 else "{}%".format(m)
        sc = 3 if th < 150 else 5
        L.text(val, x + 12, y + 26, col, TILE_BG, sc)
        sy = y + 26 + 8 * sc + 6
        sh = th - (sy - y) - 16
        if sh > 8:
            spark(x + 12, sy, tw - 18, sh, H["h"].get(pname, [-1] * HIST_LEN), thr, col)
        # bottom line: stale warning or battery
        if stale:
            note, ncol = ("no data" if age < 0 else "{}h old".format(age // 60)), C_WARN
        else:
            note, ncol = battery_note(pname, batt, low, rep_days)
        L.text(note[:(tw - 14) // 8], x + 12, y + th - 11, ncol, TILE_BG, 1)

def on_garden(payload):
    try:
        d = json.loads(payload)
        d["thr"] = int(d.get("thr", 30))
        d["groups"]
    except Exception as e:
        print("bad garden payload:", e)
        return
    thr = d["thr"]
    first = S["dry"] is None
    dry = set() if first else S["dry"]
    lowset = set() if S["lowset"] is None else S["lowset"]
    newly_dry, newly_low = [], []
    for area, items in d["groups"]:
        for it in items:
            pname, m, batt, age, low, rep_days = _item(it)
            is_low = bool(low) or (0 <= batt <= LOW_BATT)
            if is_low and pname not in H["low"] and time.gmtime()[0] >= 2024:
                H["low"][pname] = time.time()       # remember for fake-100% detection
            if is_low and pname not in lowset:
                lowset.add(pname)
                newly_low.append(pname)
            elif not is_low and pname in lowset:
                lowset.discard(pname)
            if area not in ALERT_GROUPS or m < 0 or age < 0 or age > STALE_MIN:
                continue
            if m < thr and pname not in dry:
                dry.add(pname)
                newly_dry.append("{} {}%".format(pname, m))
            elif m >= thr + DRY_HYST and pname in dry:
                dry.discard(pname)
    S["dry"] = dry
    S["lowset"] = lowset
    S["garden"] = d
    hist_live(d)
    S["garden_dirty"] = True
    if first:
        S["dry_alert_t"] = ticks()     # after boot: no burst of cards, reminders still apply
        return
    if newly_dry:
        S["dry_alert_t"] = ticks()
        new_notification(json.dumps({"title": "Water the plants",
                                     "message": ", ".join(newly_dry) + " (below {}%)".format(thr),
                                     "level": "warn"}))
    if newly_low:
        new_notification(json.dumps({"title": "Garden batteries",
                                     "message": "Replace batteries: " + ", ".join(newly_low),
                                     "level": "info"}))

def dry_reminder():
    if not DRY_REMIND_H or not S["dry"] or S["card"]:
        return
    if since(S["dry_alert_t"]) < DRY_REMIND_H * 3600_000:
        return
    S["dry_alert_t"] = ticks()
    vals = {}
    for area, items in S["garden"]["groups"]:
        for it in items:
            vals[it[0]] = it[1]
    names = ["{} {}%".format(p, vals.get(p, "?")) for p in sorted(S["dry"])]
    new_notification(json.dumps({"title": "Still dry",
                                 "message": ", ".join(names) + " - water the balcony",
                                 "level": "warn"}))

C_HOT, C_COLD, C_RAIN = rgb(255, 140, 60), rgb(110, 170, 255), rgb(80, 150, 255)
YELLOW = rgb(240, 220, 0)
C_UVX = rgb(170, 60, 230)
GRID = rgb(45, 45, 60)
C_OBS, C_OBS_G = WHITE, rgb(130, 130, 140)
C_FC, C_FC_G = rgb(80, 170, 255), rgb(40, 90, 150)

def _f(v, default=None):
    try:
        return float(v)
    except Exception:
        return default

def uv_info(v):
    """(colour, text colour, category) for a UV index."""
    v = _f(v)
    if v is None:
        return GREY, WHITE, "--"
    if v < 3:
        return C_GOOD, BLACK, "LOW"
    if v < 6:
        return YELLOW, BLACK, "MODERATE"
    if v < 8:
        return C_HOT, BLACK, "HIGH"
    if v < 11:
        return C_BAD, WHITE, "V HIGH"
    return C_UVX, WHITE, "EXTREME"

def uv_colour(v):
    return uv_info(v)[0]

def compass(b):
    if isinstance(b, str):
        return b[:3]
    d = _f(b)
    if d is None or d < 0:
        return ""
    pts = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")
    return pts[int((d % 360) / 22.5 + 0.5) % 16]

def parts(x, y, segs, scale, bg=BLACK):
    # draw [(text, colour), ...] side by side; returns end x
    for t, c in segs:
        if t:
            x += L.text(t, x, y, c, bg, scale)
    return x

# --- observed wind history: list of (epoch, speed_kn, gust_kn), saved to flash ---
WIND = []
_wind_slot = [None]

def _wind_trim(t):
    while WIND and t - WIND[0][0] > (WIND_PAST_H + 0.5) * 3600:
        WIND.pop(0)

def wind_load():
    try:
        with open(WIND_FILE) as f:
            for e, sp, g in json.load(f):
                WIND.append((e, sp, g))
        print("wind history loaded:", len(WIND), "points")
    except Exception as e:
        print("no wind history yet:", e)

def wind_save():
    try:
        with open(WIND_FILE, "w") as f:
            json.dump([list(p) for p in WIND], f)
    except Exception as e:
        print("wind save failed:", e)

def wind_sample():
    w = S["weather"]
    t = time.time()
    if not w or time.gmtime(t)[0] < 2024:
        return False
    slot = t // WIND_SAMPLE_S
    if slot == _wind_slot[0]:
        return False
    sp = _f(w.get("now", {}).get("ws"))
    if sp is None:
        return False
    _wind_slot[0] = slot
    _wind_trim(t)                          # also drops points that went stale while powered off
    if WIND and WIND[-1][0] // WIND_SAMPLE_S == slot:
        WIND.pop()                         # same slot as a point loaded from flash
    WIND.append((t, sp, _f(w["now"].get("wg"), -1)))
    wind_save()
    return True

def _polyline(pts, col, gap_h):
    # pts: [(t_hours, y_px)] sorted; draws 1-px line, breaks where points are > gap_h apart
    prev = None
    for t, x, y in pts:
        if prev and t - prev[0] <= gap_h:
            x0, y0 = prev[1], prev[2]
            if x == x0:
                L.fill_rect(x, min(y0, y), 1, abs(y - y0) + 1, col)
            else:
                ly = y0
                for xx in range(x0 + 1, x + 1):
                    yy = y0 + (y - y0) * (xx - x0) // (x - x0)
                    L.fill_rect(xx, min(ly, yy), 1, abs(yy - ly) + 1, col)
                    ly = yy
        else:
            L.fill_rect(x, y, 1, 1, col)
        prev = (t, x, y)

def draw_wind_graph(x0, y0, w, h, wf, src=""):
    span = WIND_PAST_H + WIND_FUTURE_H
    now = time.time()
    past = [((e - now) / 3600, sp, g) for e, sp, g in WIND]
    fut = [(_f(r[0], 99), _f(r[1], -1), _f(r[2], -1), r[3] if len(r) > 3 else "") for r in wf]
    fut = [r for r in fut if -1 <= r[0] <= WIND_FUTURE_H]
    vals = [v for p in past for v in p[1:]] + [v for p in fut for v in p[1:3]]
    top = max([20] + vals) + 5
    top = int((top + 9) // 10 * 10)
    def X(t):
        return x0 + int((t + WIND_PAST_H) * (w - 1) / span)
    def Y(v):
        return y0 + h - 1 - int(min(v, top) * (h - 1) / top)
    L.fill_rect(x0, y0, w, h, SPARK_BG)
    for k in range(10, top, 10):                       # horizontal grid + labels
        L.fill_rect(x0, Y(k), w, 1, GRID)
        L.text(str(k), x0 - 18, Y(k) - 3, GREY, BLACK, 1)
    L.text("kn", x0 - 18, y0, GREY, BLACK, 1)
    # vertical ticks every 6 h, labelled with forecast direction
    dir_at = {}
    for t, sp, g, b in fut:
        dir_at[int(round(t))] = compass(b)
    L.fill_rect(x0, y0 + h + 1, w, 10, BLACK)
    for hh in range(-WIND_PAST_H, WIND_FUTURE_H + 1, 6):
        x = X(hh)
        L.fill_rect(x, y0, 1, h, WHITE if hh == 0 else GRID)
        lab = "now" if hh == 0 else "{:+d}h".format(hh)
        if hh > 0 and dir_at.get(hh):
            lab += " " + dir_at[hh]
        lx = min(max(x - len(lab) * 4, x0), x0 + w - len(lab) * 8)
        L.text(lab, lx, y0 + h + 2, WHITE if hh == 0 else GREY, BLACK, 1)
    # lines: gusts first (dimmer), then mean wind
    _polyline([(t, X(t), Y(g)) for t, sp, g in past if g >= 0], C_OBS_G, 0.6)
    _polyline([(t, X(t), Y(sp)) for t, sp, g in past], C_OBS, 0.6)
    _polyline([(t, X(t), Y(g)) for t, sp, g, b in fut if g >= 0], C_FC_G, 1.6)
    _polyline([(t, X(t), Y(sp)) for t, sp, g, b in fut if sp >= 0], C_FC, 1.6)
    if not past:
        L.text("history fills in", x0 + 4, y0 + 4, GREY, SPARK_BG, 1)
    if not fut:
        msg = "no forecast" + (" from " + src if src else " - update HA automation")
        L.text(msg[:(w - 8) // 8], X(0) + 6, y0 + h - 12, C_WARN, SPARK_BG, 1)

def draw_uv_block(x, y, w, h, uv, uvmax):
    bg, fg, cat = uv_info(uv)
    L.fill_rect(x, y, w, h, bg)
    L.text("UV now", x + 6, y + 5, fg, bg, 1)
    mx = "max " + (uvmax or "--")
    L.text(mx, x + w - 6 - len(mx) * 8, y + 5, fg, bg, 1)
    v = _f(uv)
    val = "--" if v is None else ("{:.0f}".format(v) if v >= 10 else "{:.1f}".format(v))
    sc = 6 if len(val) * 48 <= w - 12 else 5
    L.text(val, x + (w - len(val) * 8 * sc) // 2, y + 16, fg, bg, sc)
    L.text(cat, x + (w - len(cat) * 16) // 2, y + h - 20, fg, bg, 2)

def draw_weather():
    L.fill_rect(0, 36, L.W, L.H - 66, BLACK)
    w = S["weather"]
    if not w:
        text_c("waiting for weather...", 140, GREY, BLACK, 2)
        return
    nw, td = w.get("now", {}), w.get("today", {})
    # --- left: now (x 8..200) ---
    L.text((nw.get("t") or "--") + "C", 8, 42, WHITE, BLACK, 5)
    parts(8, 88, [("feels ", GREY), ((nw.get("fl") or "--") + "C", WHITE)], 2)
    parts(8, 108, [("RH ", GREY), ((nw.get("rh") or "--") + "%", WHITE),
                   ("  rain ", GREY), ((nw.get("rain") or "0") + "mm", C_RAIN)], 1)
    sun = w.get("sun") or ["", ""]
    parts(8, 118, [("sun ", GREY), (sun[0], WHITE), (" - ", GREY), (sun[1], WHITE)], 1)
    # --- middle: today (x 206..328, 15 chars at scale 1) ---
    xm = 206
    L.text("Today", xm, 42, GREY, BLACK, 1)
    parts(xm, 54, [(td.get("max") or "--", C_HOT), ("/" if td.get("min") else "", GREY),
                   (td.get("min") or "", C_COLD)], 3)
    amt = (td.get("amt") or "").replace(" to ", "-").replace(" ", "")
    parts(xm, 82, [("rain ", GREY), ((td.get("pop") or "0") + "% ", C_RAIN), (amt[:7], C_RAIN)], 1)
    yy = 94
    for ln in wrap(td.get("txt") or "", 15)[:2]:
        L.text(ln, xm, yy, WHITE, BLACK, 1); yy += 10
    warn = w.get("warn") or ""
    if warn not in ("", "0"):
        L.fill_rect(xm, 114, 122, 10, C_BAD)
        L.text(("WARNINGS: " + warn)[:15], xm + 1, 115, WHITE, C_BAD, 1)
    elif td.get("fire"):
        parts(xm, 116, [("fire ", GREY), (td["fire"][:10], C_HOT)], 1)
    # --- right: big UV block ---
    draw_uv_block(334, 40, 142, 84, nw.get("uv"), td.get("uvmax"))
    # --- wind: header + graph ---
    L.fill_rect(0, 128, L.W, 16, BLACK)
    parts(8, 128, [("Wind ", GREY), (nw.get("wd") or "", WHITE), (" " + (nw.get("ws") or "--") + "kn", WHITE),
                   ("  gust " + nw["wg"] + "kn" if nw.get("wg") else "", C_OBS_G)], 2)
    draw_wind_graph(26, 148, L.W - 32, 66, w.get("wf") or [], w.get("wf_src") or "")
    parts(L.W - 6 - 15 * 8, 150, [("obs", C_OBS), (" / ", GREY), ("forecast", C_FC)], 1, SPARK_BG)
    # --- bottom: 5-day strip (y 230..286) ---
    days = w.get("days") or []
    if days:
        cw = (L.W - 6) // len(days)
        for i, d in enumerate(days):
            name, mx, mn, pop, icon = (list(d) + ["", "", "", "", ""])[:5]
            x = 4 + i * cw
            L.fill_rect(x, 230, cw - 4, 56, TILE_BG)
            L.text(name[:3], x + 4, 234, WHITE, TILE_BG, 2)
            pp = (pop or "0") + "%"
            L.text(pp, x + cw - 8 - len(pp) * 8, 238, C_RAIN, TILE_BG, 1)
            parts(x + 4, 254, [(mx or "--", C_HOT), ("/", GREY), (mn or "--", C_COLD)], 2, TILE_BG)
            L.text(icon.replace("_", " ").replace("-", " ")[:(cw - 12) // 8], x + 4, 274, GREY, TILE_BG, 1)

def on_weather(payload):
    try:
        S["weather"] = json.loads(payload)
        S["weather_dirty"] = True
        if not WIND:
            wind_sample()          # first point right away
    except Exception as e:
        print("bad weather payload:", e)

def redraw():
    if S["card"]:
        draw_card()
    else:
        draw_header()
        name = page_name()
        if name == "Air":
            L.fill_rect(0, 36, L.W, L.H - 66, BLACK)
            draw_air()
        elif name == "Notifications":
            draw_notifications()
        elif name == "Weather":
            draw_weather()
        else:
            draw_garden(name)
        draw_footer("< pages", "pages >")
    S["redraw"] = False
    S["air_dirty"] = False
    S["garden_dirty"] = False
    S["weather_dirty"] = False

def boot_screen(*lines):
    L.fill(BLACK)
    text_c("Pico desk kit", 40, WHITE, BLACK, 3)
    y = 120
    for ln in lines:
        text_c(ln, y, GREY, BLACK, 2)
        y += 30

def update_rgb():
    if S["card"] and not silent():
        IO.rgb(*CARD_RGB.get(S["card"]["level"], (0, 0, 30)))
    elif silent() or S["co2"] is None or RGB_DIM == 0:
        IO.rgb(0, 0, 0)
    else:
        v, d = S["co2"], RGB_DIM
        IO.rgb(*((0, d, 0) if v < CO2_WARN else (d, d // 2, 0) if v < CO2_ALERT else (d * 2, 0, 0)))

# ---------------- notifications ----------------
def new_notification(payload):
    try:
        d = json.loads(payload)
        if not isinstance(d, dict):
            raise ValueError
    except Exception:
        d = {"message": payload}
    n = {
        "title": str(d.get("title", "Home Assistant")),
        "message": str(d.get("message", "")),
        "level": d.get("level", "info") if d.get("level") in CARD_BG else "info",
        "time": hhmm(),
    }
    S["history"].insert(0, n)
    del S["history"][HISTORY:]
    S["card"] = n
    S["redraw"] = True
    S["last_alert_beep"] = ticks()
    if sounds_allowed() and d.get("sound", True):
        play(CARD_SOUND[n["level"]])
    IO.led1(True)
    update_rgb()

def close_card(action):
    S["card"] = None
    S["redraw"] = True
    IO.led1(False)
    publish(T_EVENT, "notification_" + action)
    update_rgb()

# ---------------- diagnostics ----------------
BOOT_TICKS = time.ticks_ms()
_uptime = [0, BOOT_TICKS]               # [ms counted, last ticks] - survives the 12-day ticks wrap
_log_t = [None]

def uptime_s():
    now = time.ticks_ms()
    _uptime[0] += time.ticks_diff(now, _uptime[1]); _uptime[1] = now
    return _uptime[0] // 1000

def reset_reason():
    try:
        with open(REASON_FILE) as f:
            r = f.read().strip()
        os.remove(REASON_FILE)
        if r:
            return r
    except Exception:
        pass
    c = machine.reset_cause()
    for name, label in (("PWRON_RESET", "power on"), ("WDT_RESET", "watchdog (hang)"),
                        ("HARD_RESET", "reset button"), ("SOFT_RESET", "soft reset"),
                        ("DEEPSLEEP_RESET", "deep sleep")):
        if getattr(machine, name, None) == c:
            return label
    return "cause {}".format(c)

def reboot(why):
    print("rebooting:", why)
    try:
        with open(REASON_FILE, "w") as f:
            f.write(why)
    except Exception:
        pass
    time.sleep_ms(200)
    machine.reset()

def log_err(where, e):
    buf = io.StringIO()
    sys.print_exception(e, buf)
    tb = buf.getvalue()
    print("ERROR in", where); print(tb)
    S["errs"] += 1
    S["last_err"] = "{} {}: {}".format(hhmm(), where, repr(e))[:200]
    if _log_t[0] is not None and since(_log_t[0]) < 60_000:
        return                              # at most one flash write per minute
    _log_t[0] = ticks()
    try:
        try:
            with open(LOG_FILE) as f:
                old = f.read()[-3000:]
        except Exception:
            old = ""
        lt = local_time()
        with open(LOG_FILE, "w") as f:
            f.write(old + "\n--- {:04d}-{:02d}-{:02d} {:02d}:{:02d} up {:.1f} h, free {} KB, {} ---\n{}".format(
                lt[0], lt[1], lt[2], lt[3], lt[4], uptime_s() / 3600, gc.mem_free() // 1024, where, tb))
    except Exception as e2:
        print("log write failed:", e2)

def publish_diag():
    gc.collect()
    publish(T_DIAG, json.dumps({
        "up": round(uptime_s() / 3600, 2), "mem": gc.mem_free() // 1024,
        "reset": S["reset"], "err": S["last_err"] or "none",
        "errs": S["errs"], "touch_errs": S["touch_errs"]}), True)

def wdt_off():
    # Thonny Stop: switch the hardware watchdog off so the Pico doesn't reboot under Thonny.
    # Clears WATCHDOG CTRL.ENABLE (bit 30) via the atomic-clear alias (+0x3000).
    if not wdt:
        return
    try:
        base = 0x400D8000 if "RP2350" in os.uname().machine else 0x40058000
        machine.mem32[base + 0x3000] = 1 << 30
        print("watchdog off - safe to use Thonny")
    except Exception as e:
        print("could not stop watchdog (Pico reboots in 8 s):", e)

# ---------------- MQTT ----------------
client = None

def on_msg(topic, msg):
    topic = topic.decode(); msg = msg.decode()
    if topic == T_NOTIFY:
        new_notification(msg)
    elif topic == T_GARDEN:
        on_garden(msg)
    elif topic == T_WEATHER:
        on_weather(msg)
    elif topic == T_QON_SET:
        set_quiet("on", msg.upper() in ("ON", "1", "TRUE"))
    elif topic in (T_QSTART_SET, T_QEND_SET):
        key = "start" if topic == T_QSTART_SET else "end"
        if valid_hm(msg.strip()):
            set_quiet(key, msg.strip())
        else:
            print("ignored quiet-hours time:", msg)
            S["q_dirty"] = True          # re-publish the valid value so HA shows it again
    elif topic == T_CYCLE_SET:
        S["cycle"] = msg.upper() in ("ON", "1", "TRUE")
        S["cycle_dirty"] = True
    elif topic == T_DND_SET:
        S["dnd"] = msg.upper() in ("ON", "1", "TRUE")
        S["dnd_dirty"] = True; S["redraw"] = True
        update_rgb()
    elif topic == T_HA_STATUS and msg == "online":
        S["disc_dirty"] = True             # HA restarted: re-send discovery
    elif topic == T_CO2_CAL:
        co2_calibrate(msg)
    elif SCD is not None:
        return                             # CO2 comes from the kit's own sensor
    else:
        try:
            v = float(msg)
        except ValueError:
            return
        key = {TOPIC_CO2: "co2", TOPIC_TEMP: "temp", TOPIC_RH: "rh"}.get(topic)
        if key:
            S[key] = v
            S["air_dirty"] = True
            if key == "co2":
                co2_add(v)
                update_rgb()

def publish(topic, msg, retain=False):
    if not S["mqtt"]:
        return
    try:
        if isinstance(msg, str):
            msg = msg.encode()
        client.publish(topic.encode(), msg, retain)
    except Exception as e:
        print("publish failed:", e)
        S["mqtt"] = False

DEVICE = {"identifiers": [DEVICE_ID], "name": "Pico desk kit",
          "model": "52Pi Breadboard Kit Plus + Pico 2W", "manufacturer": "DIY"}

TRIGGERS = [
    ("K1_short", "button_short_press", "right_button"),
    ("K1_long", "button_long_press", "right_button"),
    ("K2_short", "button_short_press", "left_button"),
    ("joy_up", "button_short_press", "joystick_up"),
    ("joy_down", "button_short_press", "joystick_down"),
    ("joy_up_hold", "button_long_press", "joystick_up"),
    ("joy_down_hold", "button_long_press", "joystick_down"),
    ("notification_ok", "button_short_press", "notification_ok"),
    ("notification_snooze", "button_short_press", "notification_snooze"),
]

def send_discovery():
    sw = {"name": "Do not disturb", "unique_id": DEVICE_ID + "_dnd", "command_topic": T_DND_SET,
          "state_topic": T_DND_STATE, "availability_topic": T_AVAIL, "retain": True,
          "icon": "mdi:bell-off", "device": DEVICE}
    publish("homeassistant/switch/{}/dnd/config".format(DEVICE_ID), json.dumps(sw), True)
    cy = {"name": "Auto cycle pages", "unique_id": DEVICE_ID + "_cycle", "command_topic": T_CYCLE_SET,
          "state_topic": T_CYCLE_STATE, "availability_topic": T_AVAIL, "retain": True,
          "icon": "mdi:autorenew", "device": DEVICE}
    publish("homeassistant/switch/{}/cycle/config".format(DEVICE_ID), json.dumps(cy), True)
    qs = {"name": "Quiet hours", "unique_id": DEVICE_ID + "_quiet", "command_topic": T_QON_SET,
          "state_topic": T_QON_STATE, "availability_topic": T_AVAIL, "retain": True,
          "icon": "mdi:sleep", "device": DEVICE}
    publish("homeassistant/switch/{}/quiet/config".format(DEVICE_ID), json.dumps(qs), True)
    for key, label, cmd, st, icon in (("start", "Quiet hours start", T_QSTART_SET, T_QSTART_STATE, "mdi:clock-start"),
                                      ("end", "Quiet hours end", T_QEND_SET, T_QEND_STATE, "mdi:clock-end")):
        tx = {"name": label, "unique_id": "{}_quiet_{}".format(DEVICE_ID, key), "command_topic": cmd,
              "state_topic": st, "availability_topic": T_AVAIL, "retain": True, "min": 5, "max": 5,
              "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$", "icon": icon, "device": DEVICE}
        publish("homeassistant/text/{}/quiet_{}/config".format(DEVICE_ID, key), json.dumps(tx), True)
    sl = {"name": "Silent", "unique_id": DEVICE_ID + "_silent", "state_topic": T_SILENT,
          "availability_topic": T_AVAIL, "payload_on": "ON", "payload_off": "OFF",
          "icon": "mdi:volume-off", "device": DEVICE}
    publish("homeassistant/binary_sensor/{}/silent/config".format(DEVICE_ID), json.dumps(sl), True)
    for key, label, tpl, unit, icon, dc in (
            ("uptime", "Uptime", "{{ value_json.up }}", "h", "mdi:timer-outline", "duration"),
            ("mem", "Free memory", "{{ value_json.mem }}", "KB", "mdi:memory", None),
            ("reset", "Last reset", "{{ value_json.reset }}", None, "mdi:restart", None),
            ("err", "Last error", "{{ value_json.err }}", None, "mdi:alert-circle-outline", None),
            ("errs", "Errors since boot", "{{ value_json.errs }}", None, "mdi:counter", None)):
        cfg = {"name": label, "unique_id": "{}_diag_{}".format(DEVICE_ID, key), "state_topic": T_DIAG,
               "value_template": tpl, "availability_topic": T_AVAIL, "icon": icon,
               "entity_category": "diagnostic", "device": DEVICE}
        if unit:
            cfg["unit_of_measurement"] = unit; cfg["state_class"] = "measurement"
        if dc:
            cfg["device_class"] = dc
        publish("homeassistant/sensor/{}/diag_{}/config".format(DEVICE_ID, key), json.dumps(cfg), True)
        feed()
    for payload, typ, sub in TRIGGERS:
        cfg = {"automation_type": "trigger", "topic": T_EVENT, "payload": payload,
               "type": typ, "subtype": sub, "device": DEVICE}
        publish("homeassistant/device_automation/{}/{}/config".format(DEVICE_ID, payload),
                json.dumps(cfg), True)
        feed()
    cal_topic = "homeassistant/button/{}/co2_cal/config".format(DEVICE_ID)
    if SCD is not None:
        cal = {"name": "Calibrate CO2 to 420 ppm (fresh air only)", "unique_id": DEVICE_ID + "_co2_cal",
               "command_topic": T_CO2_CAL, "payload_press": "420", "availability_topic": T_AVAIL,
               "icon": "mdi:tune-vertical", "entity_category": "config", "device": DEVICE}
        publish(cal_topic, json.dumps(cal), True)
    else:
        publish(cal_topic, "", True)       # no sensor on the kit: remove the button from HA
    S["disc_dirty"] = False

def mqtt_connect():
    global client
    S["mqtt"] = False
    try:
        client = MQTTClient(DEVICE_ID, MQTT_BROKER, port=MQTT_PORT, user=MQTT_USERNAME,
                            password=MQTT_PASSWORD, keepalive=60)
        client.set_last_will(T_AVAIL, "offline", retain=True)
        client.set_callback(on_msg)
        feed()
        try:
            client.connect(timeout=5)       # newer umqtt.simple: don't hang on a dead broker
        except TypeError:
            client.connect()                # older umqtt.simple without the timeout argument
        topics = [T_NOTIFY, T_DND_SET, T_CYCLE_SET, T_HA_STATUS, T_GARDEN, T_WEATHER,
                  T_QON_SET, T_QSTART_SET, T_QEND_SET]
        topics += [T_CO2_CAL] if SCD is not None else [TOPIC_CO2, TOPIC_TEMP, TOPIC_RH]
        for t in topics:
            client.subscribe(t)
        S["mqtt"] = True
        publish(T_AVAIL, "online", True)
        S["disc_dirty"] = True
        S["dnd_dirty"] = True
        S["cycle_dirty"] = True
        S["q_dirty"] = True
        S["diag_now"] = True
        print("MQTT connected")
    except Exception as e:
        print("MQTT connect failed:", e)

# ---------------- Wi-Fi ----------------
wlan = network.WLAN(network.STA_IF)

def wifi_start():
    try:
        network.hostname(DEVICE_ID)
    except Exception:
        pass
    wlan.active(True)
    wlan.config(pm=0xa11140)          # disable Wi-Fi power save (fewer dropouts)
    wlan.connect(WIFI_SSID, WIFI_PASSWORD)

# ---------------- watchdog ----------------
SAFE_MODE = machine.Pin(15, machine.Pin.IN, machine.Pin.PULL_UP).value() == 0   # K2 held at boot
wdt = machine.WDT(timeout=8000) if (WATCHDOG and not SAFE_MODE) else None

def feed():
    if wdt:
        wdt.feed()

# ---------------- input handling ----------------
def handle_event(kind, what):
    S["last_input"] = ticks()
    if S["card"]:
        if kind == "K1":
            play("click"); close_card("ok")
        elif kind == "K2":
            S["snooze_start"] = ticks()
            play("snooze"); close_card("snooze")
        return
    if kind == "JOY" and what in ("left", "right"):
        S["page"] = (S["page"] + (1 if what == "right" else -1)) % len(pages())
        S["redraw"] = True
        play("click")
        return
    if kind == "K2" and what == "long":
        S["dnd"] = not S["dnd"]
        S["dnd_dirty"] = True; S["redraw"] = True
        if not S["dnd"]:
            play("ok")                     # confirm leaving DND (silent if still in quiet hours)
        update_rgb()
        return
    if kind in ("K1", "K2"):
        publish(T_EVENT, "{}_{}".format(kind, what)); play("click")
    elif kind == "JOY" and what in ("up", "down"):
        publish(T_EVENT, "joy_" + what); play("click")
    elif kind == "JOY_HOLD" and what in ("up", "down"):
        publish(T_EVENT, "joy_{}_hold".format(what))

# ---------------- boot ----------------
S["reset"] = reset_reason()
print("start, last reset:", S["reset"], "| watchdog", "ON" if wdt else "OFF")
hist_load()
cfg_load()
wind_load()
co2_load()
scd_init()                                 # before MQTT: decides which CO2 topics to subscribe to
L.init()
IO.rgb(0, 0, 0)
if SAFE_MODE:
    boot_screen("SAFE MODE", "watchdog off")
    time.sleep_ms(1500)
boot_screen("connecting Wi-Fi...", WIFI_SSID)
wifi_start()
t0 = ticks()
while not wlan.isconnected() and since(t0) < 20_000:
    feed(); time.sleep_ms(250)
if wlan.isconnected():
    S["wifi"] = True
    ip = wlan.ifconfig()[0]
    boot_screen("Wi-Fi OK  " + ip, "syncing time...")
    feed(); sync_time(); feed()
    boot_screen("Wi-Fi OK  " + ip, "connecting MQTT...")
    mqtt_connect()
    boot_screen("Wi-Fi OK  " + ip, "MQTT OK" if S["mqtt"] else "MQTT failed - will retry")
else:
    boot_screen("Wi-Fi failed", "will keep retrying")
time.sleep_ms(1200)

# ---------------- main loop ----------------
last_ping = ticks()
next_net_try = ticks()
last_online = ticks()
last_minute = -1
touching = False
last_status = None
last_gc = ticks()
last_time_sync = ticks()
last_hist_check = ticks()
last_hist_save = ticks()
last_quiet = None
last_diag = ticks()
err_win, err_n = ticks(), 0
S["diag_now"] = True
last_co2_save = ticks()

while True:
    try:
        feed()
        IO.tick()
        scd_poll()

        # --- network ---
        S["wifi"] = wlan.isconnected()
        if not S["wifi"]:
            S["mqtt"] = False
        if S["wifi"] and S["mqtt"]:
            last_online = ticks()
            try:
                client.check_msg()
                if since(last_ping) > 30_000:
                    client.ping(); last_ping = ticks()
            except Exception as e:
                print("MQTT lost:", e)
                S["mqtt"] = False
        elif time.ticks_diff(ticks(), next_net_try) >= 0:
            next_net_try = time.ticks_add(ticks(), 15_000)
            if not S["wifi"]:
                print("Wi-Fi reconnect")
                try:
                    wlan.disconnect()
                except Exception:
                    pass
                wifi_start()
            else:
                mqtt_connect()
        if since(last_online) > 10 * 60_000:
            reboot("offline 10 min")

        if S["mqtt"]:
            if S["disc_dirty"]:
                send_discovery()
            if S["dnd_dirty"]:
                publish(T_DND_STATE, "ON" if S["dnd"] else "OFF", True)
                S["dnd_dirty"] = False
            if S["cycle_dirty"]:
                publish(T_CYCLE_STATE, "ON" if S["cycle"] else "OFF", True)
                S["cycle_dirty"] = False
            if S["q_dirty"]:
                publish(T_QON_STATE, "ON" if Q["on"] else "OFF", True)
                publish(T_QSTART_STATE, Q["start"], True)
                publish(T_QEND_STATE, Q["end"], True)
                publish(T_SILENT, "ON" if silent() else "OFF", True)
                S["q_dirty"] = False

        # --- auto cycle ---
        if S["cycle"] and not S["card"] and not S["redraw"] \
                and since(S["last_input"]) > CYCLE_PAUSE_S * 1000 \
                and since(S["last_flip"]) > CYCLE_S * 1000:
            p = pages()
            for _ in range(len(p)):
                S["page"] = (S["page"] + 1) % len(p)
                if p[S["page"]] not in CYCLE_SKIP:
                    break
            S["redraw"] = True
            S["last_flip"] = ticks()

        # --- inputs ---
        for kind, what in IO.events():
            handle_event(kind, what)

        try:
            p = L.touch()
        except OSError:                          # I2C glitch on the touch chip: skip this poll
            p = None
            S["touch_errs"] += 1
        if isinstance(p, tuple):
            if not touching:
                touching = True
                S["last_input"] = ticks()
                if S["card"]:
                    play("click"); close_card("ok")
                elif p[0] > L.W * 2 // 3 or p[0] < L.W // 3:
                    step = 1 if p[0] > L.W // 2 else -1
                    S["page"] = (S["page"] + step) % len(pages())
                    S["redraw"] = True
                    play("click")
        elif p == "up":
            touching = False

        # --- reminders ---
        if S["card"] and S["card"]["level"] == "alert" and sounds_allowed() \
                and since(S["last_alert_beep"]) > ALERT_REPEAT_MIN * 60_000:
            play("alert"); S["last_alert_beep"] = ticks()

        # --- quiet hours start/end: LED off/on, header marker ---
        q = silent()
        if q != last_quiet:
            last_quiet = q
            update_rgb()
            publish(T_SILENT, "ON" if q else "OFF", True)
            print("quiet" if q else "sound on")

        # --- drawing ---
        if S["redraw"]:
            redraw()
        elif not S["card"]:
            name = page_name()
            if name == "Air" and S["co2_graph_dirty"]:
                draw_air(); S["air_dirty"] = False        # new 5-min point: values + graph
            elif S["air_dirty"] and name == "Air":
                draw_air_values(); S["air_dirty"] = False
            if S["garden_dirty"]:
                if is_garden(name):
                    draw_header(); draw_garden(name)
                S["garden_dirty"] = False
            if S["weather_dirty"]:
                if name == "Weather":
                    draw_weather()
                S["weather_dirty"] = False
            status = (S["wifi"], S["mqtt"], silent())
            if status != last_status:
                draw_status(); last_status = status
            m = local_time()[4]
            if m != last_minute:
                draw_clock(); last_minute = m

        # --- garden history + reminders ---
        if since(last_hist_check) > 10_000:
            last_hist_check = ticks()
            if hist_sample():
                S["garden_dirty"] = True
            if wind_sample():
                S["weather_dirty"] = True
            if S["garden"]:
                dry_reminder()
            if since(last_hist_save) > HIST_SAVE_MIN * 60_000:
                hist_save(); last_hist_save = ticks()
            if S["co2_unsaved"] and since(last_co2_save) > CO2_SAVE_MIN * 60_000:
                co2_save(); last_co2_save = ticks()

        # --- daily NTP resync ---
        if S["wifi"] and since(last_time_sync) > 24 * 3600_000:
            sync_time(); last_time_sync = ticks()

        if S["mqtt"] and (S["diag_now"] or since(last_diag) > DIAG_MIN * 60_000):
            publish_diag(); last_diag = ticks(); S["diag_now"] = False

        if since(last_gc) > 60_000:
            gc.collect(); last_gc = ticks()
        time.sleep_ms(10)
    except KeyboardInterrupt:                # Thonny Stop / Ctrl-C
        wdt_off()
        raise
    except Exception as e:
        log_err("loop", e)
        if since(err_win) > 60_000:
            err_win, err_n = ticks(), 0
        err_n += 1
        if err_n > 20:                       # failing over and over: start clean
            reboot("error storm: " + S["last_err"][:80])
        S["redraw"] = True                   # repaint whatever was half drawn
        time.sleep_ms(200)