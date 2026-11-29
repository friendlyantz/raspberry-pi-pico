# main.py - Pico desk kit (52Pi Breadboard Kit Plus + Pico 2W) <-> Home Assistant over MQTT
# MicroPython. Files on the Pico: main.py, kitlcd.py, kitio.py, secrets.py, lib/umqtt/simple.py
#
# What it does (v1):
#   - Boot screens, Wi-Fi + MQTT with auto-reconnect, availability (LWT), optional watchdog
#   - HA auto-discovery: "Do not disturb" switch + device triggers for buttons/joystick
#   - Air page: CO2 / temperature / humidity straight from the old sensor's MQTT topics
#   - Notification cards: HA publishes JSON to picokit/notify -> full-screen card, sound, RGB
#       K1 (right) short or tap = OK,   K2 (left) short = snooze sounds 30 min
#   - Notifications page: last 6 notifications
#   - Joystick left/right = change page. When no card is shown:
#       K1 short / K1 long / K2 short / joystick up/down (+hold) are sent to HA as triggers
#       K2 long = toggle Do-not-disturb locally

import time, json, gc, network, machine
from umqtt.simple import MQTTClient
import kitlcd as L
import kitio as IO
from secrets import WIFI_SSID, WIFI_PASSWORD, MQTT_BROKER, MQTT_PORT, MQTT_USERNAME, MQTT_PASSWORD

# ---------------- settings ----------------
DEVICE_ID = "picokit"
WATCHDOG = False           # set True once things work (Thonny Stop then reboots it after 8 s!)
TZ_OFFSET_H = 1            # standard-time offset from UTC (1 = CET). <- set yours
DST_RULE = "EU"            # "EU" (last Sun Mar..last Sun Oct) or None
TOPIC_CO2, TOPIC_TEMP, TOPIC_RH = "CO2", "sensirion_temperature", "sensirion_humidity"
CO2_WARN, CO2_ALERT = 800, 1200
SNOOZE_MIN = 30
ALERT_REPEAT_MIN = 5       # re-beep unacknowledged "alert" cards
HISTORY = 6
RGB_DIM = 6                # brightness of the idle CO2 colour on the RGB LED (0 = off)

T = DEVICE_ID
T_AVAIL = T + "/status"
T_NOTIFY = T + "/notify"
T_EVENT = T + "/event"
T_DND_SET, T_DND_STATE = T + "/dnd/set", T + "/dnd/state"
T_HA_STATUS = "homeassistant/status"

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
}
PAGES = ("Air", "Notifications")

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

def sounds_allowed():
    if S["dnd"]:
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

def local_time():
    t = time.time()
    off = TZ_OFFSET_H * 3600
    if DST_RULE == "EU":
        y = time.gmtime(t)[0]
        if _last_sunday(y, 3) <= t < _last_sunday(y, 10):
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
    L.text("DND" if S["dnd"] else "   ", L.W - 172, 10, C_WARN, HDR_BG, 2)

def draw_clock():
    L.text(hhmm(), L.W - 90, 10, WHITE, HDR_BG, 2)

def draw_header():
    L.fill_rect(0, 0, L.W, 36, HDR_BG)
    L.text(PAGES[S["page"]], 10, 10, WHITE, HDR_BG, 2)
    draw_status()
    draw_clock()

def draw_footer(left, right, bg=DARK):
    L.fill_rect(0, L.H - 30, L.W, 30, bg)
    L.text(left, 8, L.H - 22, GREY if bg == DARK else WHITE, bg, 2)
    L.text(right, L.W - 8 - len(right) * 16, L.H - 22, GREY if bg == DARK else WHITE, bg, 2)

def draw_air_values():
    v = S["co2"]
    col = co2_colour(v)
    L.fill_rect(0, 50, L.W, 92, BLACK)
    text_c("----" if v is None else str(int(v)), 56, col, BLACK, 10)
    L.fill_rect(0, 150, L.W, 20, BLACK)
    lvl = "" if v is None else ("good" if v < CO2_WARN else "ventilate soon" if v < CO2_ALERT else "OPEN A WINDOW")
    text_c("ppm CO2  " + lvl, 150, col, BLACK, 2)
    L.fill_rect(0, 200, L.W, 40, BLACK)
    t = "--.-" if S["temp"] is None else "{:.1f}".format(S["temp"])
    h = "--" if S["rh"] is None else "{:.0f}".format(S["rh"])
    text_c("{} C    {} %RH".format(t, h), 204, WHITE, BLACK, 3)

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

def redraw():
    if S["card"]:
        draw_card()
    else:
        draw_header()
        if S["page"] == 0:
            L.fill_rect(0, 36, L.W, L.H - 66, BLACK)
            draw_air_values()
        else:
            draw_notifications()
        draw_footer("< pages", "pages >")
    S["redraw"] = False
    S["air_dirty"] = False

def boot_screen(*lines):
    L.fill(BLACK)
    text_c("Pico desk kit", 40, WHITE, BLACK, 3)
    y = 120
    for ln in lines:
        text_c(ln, y, GREY, BLACK, 2)
        y += 30

def update_rgb():
    if S["card"] and not S["dnd"]:
        IO.rgb(*CARD_RGB.get(S["card"]["level"], (0, 0, 30)))
    elif S["dnd"] or S["co2"] is None or RGB_DIM == 0:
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
        IO.play(CARD_SOUND[n["level"]])
    IO.led1(True)
    update_rgb()

def close_card(action):
    S["card"] = None
    S["redraw"] = True
    IO.led1(False)
    publish(T_EVENT, "notification_" + action)
    update_rgb()

# ---------------- MQTT ----------------
client = None

def on_msg(topic, msg):
    topic = topic.decode(); msg = msg.decode()
    if topic == T_NOTIFY:
        new_notification(msg)
    elif topic == T_DND_SET:
        S["dnd"] = msg.upper() in ("ON", "1", "TRUE")
        S["dnd_dirty"] = True; S["redraw"] = True
        update_rgb()
    elif topic == T_HA_STATUS and msg == "online":
        S["disc_dirty"] = True             # HA restarted: re-send discovery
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
    for payload, typ, sub in TRIGGERS:
        cfg = {"automation_type": "trigger", "topic": T_EVENT, "payload": payload,
               "type": typ, "subtype": sub, "device": DEVICE}
        publish("homeassistant/device_automation/{}/{}/config".format(DEVICE_ID, payload),
                json.dumps(cfg), True)
        feed()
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
        client.connect()
        for t in (T_NOTIFY, T_DND_SET, T_HA_STATUS, TOPIC_CO2, TOPIC_TEMP, TOPIC_RH):
            client.subscribe(t)
        S["mqtt"] = True
        publish(T_AVAIL, "online", True)
        S["disc_dirty"] = True
        S["dnd_dirty"] = True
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
wdt = machine.WDT(timeout=8000) if WATCHDOG else None

def feed():
    if wdt:
        wdt.feed()

# ---------------- input handling ----------------
def handle_event(kind, what):
    if S["card"]:
        if kind == "K1":
            IO.play("click"); close_card("ok")
        elif kind == "K2":
            S["snooze_start"] = ticks()
            IO.play("snooze"); close_card("snooze")
        return
    if kind == "JOY" and what in ("left", "right"):
        S["page"] = (S["page"] + (1 if what == "right" else -1)) % len(PAGES)
        S["redraw"] = True
        IO.play("click")
        return
    if kind == "K2" and what == "long":
        S["dnd"] = not S["dnd"]
        S["dnd_dirty"] = True; S["redraw"] = True
        IO.play("snooze" if S["dnd"] else "ok")
        update_rgb()
        return
    if kind in ("K1", "K2"):
        publish(T_EVENT, "{}_{}".format(kind, what)); IO.play("click")
    elif kind == "JOY" and what in ("up", "down"):
        publish(T_EVENT, "joy_" + what); IO.play("click")
    elif kind == "JOY_HOLD" and what in ("up", "down"):
        publish(T_EVENT, "joy_{}_hold".format(what))

# ---------------- boot ----------------
L.init()
IO.rgb(0, 0, 0)
boot_screen("connecting Wi-Fi...", WIFI_SSID)
wifi_start()
t0 = ticks()
while not wlan.isconnected() and since(t0) < 20_000:
    feed(); time.sleep_ms(250)
if wlan.isconnected():
    S["wifi"] = True
    ip = wlan.ifconfig()[0]
    boot_screen("Wi-Fi OK  " + ip, "syncing time...")
    sync_time()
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

while True:
    feed()
    IO.tick()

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
        print("offline 10 min, resetting"); machine.reset()

    if S["mqtt"]:
        if S["disc_dirty"]:
            send_discovery()
        if S["dnd_dirty"]:
            publish(T_DND_STATE, "ON" if S["dnd"] else "OFF", True)
            S["dnd_dirty"] = False

    # --- inputs ---
    for kind, what in IO.events():
        handle_event(kind, what)

    p = L.touch()
    if isinstance(p, tuple):
        if not touching:
            touching = True
            if S["card"]:
                IO.play("click"); close_card("ok")
    elif p == "up":
        touching = False

    # --- reminders ---
    if S["card"] and S["card"]["level"] == "alert" and sounds_allowed() \
            and since(S["last_alert_beep"]) > ALERT_REPEAT_MIN * 60_000:
        IO.play("alert"); S["last_alert_beep"] = ticks()

    # --- drawing ---
    if S["redraw"]:
        redraw()
    elif not S["card"]:
        if S["air_dirty"] and S["page"] == 0:
            draw_air_values(); S["air_dirty"] = False
        status = (S["wifi"], S["mqtt"], S["dnd"])
        if status != last_status:
            draw_status(); last_status = status
        m = local_time()[4]
        if m != last_minute:
            draw_clock(); last_minute = m

    # --- daily NTP resync ---
    if S["wifi"] and since(last_time_sync) > 24 * 3600_000:
        sync_time(); last_time_sync = ticks()

    if since(last_gc) > 60_000:
        gc.collect(); last_gc = ticks()
    time.sleep_ms(10)