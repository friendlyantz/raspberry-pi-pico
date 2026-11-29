# kitlcd.py - ST7796 display + GT911 touch driver for the 52Pi Pico Breadboard Kit Plus (EP-0172)
# MicroPython, Pico 2W. Save this file ON THE PICO (Thonny: File > Save as > Raspberry Pi Pico).
#
# Confirmed on this board (29 Nov 2026): ST7796 (ID 77 96), MADCTL 0x28 landscape 480x320,
# inversion ON, RGB565. GT911 at 0x5D, configured 320x480 (portrait-native).
# SPI runs at 24 MHz max in MicroPython (peripheral clock 48 MHz): full-screen fill ~124 ms.

import time, framebuf
from machine import Pin, SPI, I2C

W, H = 480, 320
MADCTL = 0x28
INVERT = True

# Touch calibration: screen = a * raw + b, with swap meaning screen_x comes from raw_y.
# Replace with the line printed by kit_touch_calib.py.
TOUCH_CAL = (True, 0.9901, 0.9, -0.9639, 313.7)   # (swap, ax, bx, ay, by) - calibrated 29 Nov 2026

def rgb(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)

BLACK, WHITE, GREY = rgb(0, 0, 0), rgb(255, 255, 255), rgb(60, 60, 60)
RED, GREEN, BLUE = rgb(255, 0, 0), rgb(0, 255, 0), rgb(0, 0, 255)
YELLOW, ORANGE = rgb(255, 220, 0), rgb(255, 140, 0)

# ---------------- display ----------------
_cs = Pin(5, Pin.OUT, value=1)
_dc = Pin(6, Pin.OUT, value=1)
_rst = Pin(7, Pin.OUT, value=1)
_spi = SPI(0, baudrate=62_500_000, polarity=0, phase=0, sck=Pin(2), mosi=Pin(3), miso=Pin(4))

def _cmd(c, data=None):
    _cs(0); _dc(0); _spi.write(bytes([c]))
    if data:
        _dc(1); _spi.write(bytes(data))
    _cs(1)

def init():
    _rst(0); time.sleep_ms(20); _rst(1); time.sleep_ms(150)
    _cmd(0x01); time.sleep_ms(150)
    _cmd(0x11); time.sleep_ms(150)
    _cmd(0xF0, [0xC3]); _cmd(0xF0, [0x96])
    _cmd(0x36, [MADCTL])
    _cmd(0x3A, [0x55])
    _cmd(0xB4, [0x01])
    _cmd(0xB6, [0x80, 0x02, 0x3B])
    _cmd(0xE8, [0x40, 0x8A, 0x00, 0x00, 0x29, 0x19, 0xA5, 0x33])
    _cmd(0xC1, [0x06]); _cmd(0xC2, [0xA7]); _cmd(0xC5, [0x18])
    _cmd(0xE0, [0xF0, 0x09, 0x0B, 0x06, 0x04, 0x15, 0x2F, 0x54, 0x42, 0x3C, 0x17, 0x14, 0x18, 0x1B])
    _cmd(0xE1, [0xE0, 0x09, 0x0B, 0x06, 0x04, 0x03, 0x2B, 0x43, 0x42, 0x3B, 0x16, 0x14, 0x17, 0x1B])
    _cmd(0xF0, [0x3C]); _cmd(0xF0, [0x69])
    _cmd(0x21 if INVERT else 0x20)
    _cmd(0x29); time.sleep_ms(50)
    _touch_init()

def _window(x0, y0, x1, y1):
    _cmd(0x2A, [x0 >> 8, x0 & 255, x1 >> 8, x1 & 255])
    _cmd(0x2B, [y0 >> 8, y0 & 255, y1 >> 8, y1 & 255])
    _cs(0); _dc(0); _spi.write(b"\x2c"); _dc(1)

_CHUNK = 2400
def fill_rect(x, y, w, h, color):
    if w <= 0 or h <= 0:
        return
    _window(x, y, x + w - 1, y + h - 1)
    n = w * h
    mv = memoryview(bytes([color >> 8, color & 255]) * min(n, _CHUNK))
    while n > 0:
        k = min(n, _CHUNK)
        _spi.write(mv[:k * 2])
        n -= k
    _cs(1)

def fill(color):
    fill_rect(0, 0, W, H, color)

def text(s, x, y, fg=WHITE, bg=BLACK, scale=2):
    """8x8 built-in font, scaled. Returns the width in pixels."""
    if not s:
        return 0
    w = len(s) * 8
    src = bytearray(w * 16)
    fb = framebuf.FrameBuffer(src, w, 8, framebuf.RGB565)
    fb.fill(bg); fb.text(s, 0, 0, fg)
    line = bytearray(w * scale * 2)
    _window(x, y, x + w * scale - 1, y + 8 * scale - 1)
    for row in range(8):
        o = 0; base = row * w * 2
        for col in range(w):
            lo = src[base + col * 2]; hi = src[base + col * 2 + 1]
            for _ in range(scale):
                line[o] = hi; line[o + 1] = lo; o += 2
        for _ in range(scale):
            _spi.write(line)
    _cs(1)
    return w * scale

# ---------------- touch (GT911) ----------------
_GT = 0x5D
_i2c = None

def _touch_init():
    global _i2c
    tp_int = Pin(11, Pin.OUT, value=0)
    tp_rst = Pin(10, Pin.OUT, value=0)
    time.sleep_ms(20); tp_rst(1); time.sleep_ms(60)
    tp_int.init(Pin.IN)
    _i2c = I2C(0, sda=Pin(8), scl=Pin(9), freq=400_000)

def touch_raw():
    """Returns (raw_x, raw_y), 'up' when the finger lifted, or None if nothing new."""
    st = _i2c.readfrom_mem(_GT, 0x814E, 1, addrsize=16)[0]
    if not st & 0x80:
        return None
    pt = "up"
    if st & 0x0F:
        d = _i2c.readfrom_mem(_GT, 0x8150, 4, addrsize=16)
        pt = (d[0] | d[1] << 8, d[2] | d[3] << 8)
    _i2c.writeto_mem(_GT, 0x814E, b"\x00", addrsize=16)
    return pt

def map_touch(raw, cal=None):
    swap, ax, bx, ay, by = cal or TOUCH_CAL
    u, v = (raw[1], raw[0]) if swap else raw
    x = int(ax * u + bx); y = int(ay * v + by)
    return min(max(x, 0), W - 1), min(max(y, 0), H - 1)

def touch():
    """Returns screen (x, y), 'up', or None."""
    r = touch_raw()
    if r is None or r == "up":
        return r
    return map_touch(r)
