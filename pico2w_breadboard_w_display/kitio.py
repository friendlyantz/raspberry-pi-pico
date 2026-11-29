# kitio.py - RGB LED, beeper, LEDs, buttons and joystick for the 52Pi Pico Breadboard Kit Plus
# MicroPython, Pico 2W. Save this file ON THE PICO next to kitlcd.py.
#
# Non-blocking: call kitio.tick() often from the main loop (every ~10 ms).
#   kitio.rgb(r, g, b)          RGB LED (PIO driver - the neopixel module glitches on RP2350)
#   kitio.play("alert")         beeper pattern, see PATTERNS
#   kitio.led1(on), led2(on)    D1 / D2
#   for ev in kitio.events():   ("K1", "short"|"long"), ("K2", ...)
#                               ("JOY", "up"|"down"|"left"|"right")       first push
#                               ("JOY_HOLD", "up"|...)                    auto-repeat while held
#                                 -> use JOY for navigation, JOY + JOY_HOLD for dimming/volume
# Physical layout: K2 is the LEFT button, K1 the RIGHT button. Joystick has no click.

import rp2, time
from machine import Pin, PWM, ADC

# ---------------- RGB LED (WS2812 on GP12 via PIO) ----------------
@rp2.asm_pio(sideset_init=rp2.PIO.OUT_LOW, out_shiftdir=rp2.PIO.SHIFT_LEFT,
             autopull=True, pull_thresh=24)
def _ws2812():
    T1, T2, T3 = 2, 5, 3
    wrap_target()
    label("bitloop")
    out(x, 1)               .side(0) [T3 - 1]
    jmp(not_x, "do_zero")   .side(1) [T1 - 1]
    jmp("bitloop")          .side(1) [T2 - 1]
    label("do_zero")
    nop()                   .side(0) [T2 - 1]
    wrap()

_sm = rp2.StateMachine(0, _ws2812, freq=8_000_000, sideset_base=Pin(12))
_sm.active(1)

def rgb(r, g, b):
    _sm.put((g << 16) | (r << 8) | b, 8)   # GRB order

rgb(0, 0, 0)   # known state at boot (the LED powers up random)

# ---------------- D1 / D2 ----------------
_d1, _d2 = Pin(16, Pin.OUT, value=0), Pin(17, Pin.OUT, value=0)
def led1(on): _d1.value(1 if on else 0)
def led2(on): _d2.value(1 if on else 0)

# ---------------- Beeper (passive, GP13) ----------------
_bz = PWM(Pin(13)); _bz.duty_u16(0)
VOLUME = 20000   # duty 0..32768; lower = quieter

# (freq_hz, ms) steps; freq 0 = silence
PATTERNS = {
    "click":  [(2500, 15)],
    "info":   [(1800, 80)],
    "notify": [(1500, 90), (0, 60), (2000, 120)],
    "alert":  [(2200, 150), (0, 80), (2200, 150), (0, 80), (2200, 150)],
    "urgent": [(2600, 120), (1800, 120)] * 4,
    "ok":     [(1200, 80), (1600, 80), (2100, 140)],   # rising = back to normal
    "snooze": [(1600, 80), (1100, 140)],               # falling
}
_queue = []
_step_end = 0

def play(name):
    global _queue, _step_end
    _queue = list(PATTERNS.get(name, []))
    _step_end = 0

def _beep_tick(now):
    global _step_end
    if _step_end and time.ticks_diff(now, _step_end) < 0:
        return
    if not _queue:
        if _step_end:
            _bz.duty_u16(0); _step_end = 0
        return
    f, ms = _queue.pop(0)
    if f:
        _bz.freq(f); _bz.duty_u16(VOLUME)
    else:
        _bz.duty_u16(0)
    _step_end = time.ticks_add(now, ms)

# ---------------- Buttons (active-low) ----------------
LONG_MS = 700
class _Btn:
    def __init__(self, name, pin):
        self.name = name
        self.pin = Pin(pin, Pin.IN, Pin.PULL_UP)
        self.down_at = None
        self.long_sent = False
        self.last = 1
        self.changed = 0

    def poll(self, now, out):
        v = self.pin.value()
        if v != self.last and time.ticks_diff(now, self.changed) > 25:   # debounce
            self.last = v; self.changed = now
            if v == 0:
                self.down_at = now; self.long_sent = False
            elif self.down_at is not None:
                if not self.long_sent:
                    out.append((self.name, "short"))
                self.down_at = None
        if self.down_at is not None and not self.long_sent \
                and time.ticks_diff(now, self.down_at) > LONG_MS:
            out.append((self.name, "long")); self.long_sent = True

_btns = [_Btn("K1", 14), _Btn("K2", 15)]

# ---------------- Joystick (ADC0 = X, ADC1 = Y) ----------------
_jx, _jy = ADC(26), ADC(27)
_cx, _cy = _jx.read_u16(), _jy.read_u16()   # centre measured at boot - don't touch it then
THRESH = 14000          # how far from centre counts as a push
REPEAT_MS = 350         # auto-repeat while held
_joy_dir = None
_joy_next = 0
# Direction signs: flip if up/down or left/right come out reversed
JOY_X_SIGN, JOY_Y_SIGN = 1, 1

def _joy_poll(now, out):
    global _joy_dir, _joy_next
    dx = (_jx.read_u16() - _cx) * JOY_X_SIGN
    dy = (_jy.read_u16() - _cy) * JOY_Y_SIGN
    d = None
    if max(abs(dx), abs(dy)) > THRESH:
        if abs(dx) > abs(dy):
            d = "right" if dx > 0 else "left"
        else:
            d = "down" if dy > 0 else "up"
    if d is None:
        _joy_dir = None
        return
    if d != _joy_dir:
        out.append(("JOY", d))                         # first push
        _joy_next = time.ticks_add(now, REPEAT_MS * 2) # wait a bit longer before repeating
        _joy_dir = d
    elif time.ticks_diff(now, _joy_next) >= 0:
        out.append(("JOY_HOLD", d))                    # repeat while held
        _joy_next = time.ticks_add(now, REPEAT_MS)

# ---------------- main-loop hooks ----------------
_events = []

def tick():
    now = time.ticks_ms()
    _beep_tick(now)
    for b in _btns:
        b.poll(now, _events)
    _joy_poll(now, _events)

def events():
    global _events
    ev, _events = _events, []
    return ev

# ---------------- quick self-test: run this file directly ----------------
if __name__ == "__main__":
    print("kitio test: press K1/K2 (short + long), move the joystick, Ctrl-C to stop")
    for c in ((40, 0, 0), (0, 40, 0), (0, 0, 40), (0, 0, 0)):
        rgb(*c); time.sleep_ms(400)
    play("ok")
    while True:
        tick()
        for ev in events():
            print(ev)
            if ev[0] == "K1":      # right button
                play("urgent" if ev[1] == "long" else "notify"); rgb(0, 30, 0); led1(True); led2(False)
            elif ev[0] == "K2":    # left button
                play("alert" if ev[1] == "long" else "snooze"); rgb(30, 0, 0); led1(False); led2(True)
            elif ev[0] == "JOY":   # first push only: click
                play("click"); rgb(0, 0, 30)
            # JOY_HOLD: printed but silent (in the real UI it would e.g. keep dimming)
        time.sleep_ms(10)