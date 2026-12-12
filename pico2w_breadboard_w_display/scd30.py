# scd30.py - Sensirion SCD30 CO2 / temperature / humidity sensor, MicroPython (Pico 2W)
#
# The SCD30 is fussy on I2C, which is usually why it "doesn't work" in MicroPython:
#   - max 100 kHz (50 kHz recommended)
#   - it stretches the clock while it works, so the I2C timeout must be generous
#   - after sending a command it needs >= 3 ms before you read the answer, as a SEPARATE
#     read transaction (write + stop, wait, read) - not a repeated-start writeto_then_readfrom
#   - every 16-bit word on the wire carries a CRC-8 byte
#
# Settings such as measurement interval, auto self-calibration (ASC), altitude and temperature
# offset are stored inside the sensor, so they survive moving it to another board.
#
#   import scd30
#   s = scd30.SCD30(sda=18, scl=19)        # I2C1 on GP18 / GP19
#   if s.data_ready():
#       co2, temp, rh = s.read()

import time, struct
from machine import I2C, Pin

ADDR = 0x61

_START = 0x0010        # arg: ambient pressure in mbar, 0 = no pressure compensation
_STOP = 0x0104
_INTERVAL = 0x4600     # arg: 2..1800 s
_READY = 0x0202
_READ = 0x0300
_ASC = 0x5306          # arg: 1 = on, 0 = off
_FRC = 0x5204          # arg: reference ppm (400..2000) - forced recalibration
_TEMP_OFFSET = 0x5403  # arg: offset in 0.01 degC
_ALTITUDE = 0x5102     # arg: metres above sea level
_FIRMWARE = 0xD100
_RESET = 0xD304


def _crc(b0, b1):
    crc = 0xFF
    for byte in (b0, b1):
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


class SCD30:
    def __init__(self, i2c_id=1, sda=18, scl=19, freq=50_000, i2c=None):
        if i2c is None:
            try:   # timeout (us) covers the sensor's clock stretching
                i2c = I2C(i2c_id, sda=Pin(sda), scl=Pin(scl), freq=freq, timeout=200_000)
            except TypeError:
                i2c = I2C(i2c_id, sda=Pin(sda), scl=Pin(scl), freq=freq)
        self.i2c = i2c

    # ---- low level ----
    def _send(self, cmd, arg=None):
        if arg is None:
            buf = bytes((cmd >> 8, cmd & 0xFF))
        else:
            hi, lo = arg >> 8, arg & 0xFF
            buf = bytes((cmd >> 8, cmd & 0xFF, hi, lo, _crc(hi, lo)))
        self.i2c.writeto(ADDR, buf)

    def _words(self, cmd, n):
        """Send cmd, wait, read n 16-bit words (each followed by a CRC byte)."""
        self._send(cmd)
        time.sleep_ms(4)
        raw = self.i2c.readfrom(ADDR, n * 3)
        out = []
        for i in range(0, n * 3, 3):
            if _crc(raw[i], raw[i + 1]) != raw[i + 2]:
                raise OSError("SCD30 CRC error")
            out.append((raw[i] << 8) | raw[i + 1])
        return out

    def _set(self, cmd, value):
        self._send(cmd, value)
        time.sleep_ms(4)

    # ---- measurements ----
    def start(self, pressure_mbar=0):
        self._set(_START, pressure_mbar)

    def stop(self):
        self._send(_STOP)
        time.sleep_ms(4)

    def data_ready(self):
        return self._words(_READY, 1)[0] == 1

    def read(self):
        """(co2 ppm, temperature degC, humidity %). Call only when data_ready()."""
        w = self._words(_READ, 6)
        vals = [struct.unpack(">f", struct.pack(">HH", w[i], w[i + 1]))[0] for i in (0, 2, 4)]
        return vals[0], vals[1], vals[2]

    # ---- settings (stored in the sensor) ----
    @property
    def interval(self):
        return self._words(_INTERVAL, 1)[0]

    @interval.setter
    def interval(self, seconds):
        self._set(_INTERVAL, int(seconds))

    @property
    def asc(self):
        return self._words(_ASC, 1)[0] == 1

    @asc.setter
    def asc(self, on):
        self._set(_ASC, 1 if on else 0)

    @property
    def altitude(self):
        return self._words(_ALTITUDE, 1)[0]

    @altitude.setter
    def altitude(self, metres):
        self._set(_ALTITUDE, int(metres))

    @property
    def temperature_offset(self):
        return self._words(_TEMP_OFFSET, 1)[0] / 100

    @temperature_offset.setter
    def temperature_offset(self, degc):
        self._set(_TEMP_OFFSET, int(round(degc * 100)))

    def calibrate(self, ppm):
        """Forced recalibration. Only after >= 2-5 min in fresh outdoor air (~420 ppm)."""
        self._set(_FRC, int(ppm))

    def firmware(self):
        v = self._words(_FIRMWARE, 1)[0]
        return "{}.{}".format(v >> 8, v & 0xFF)

    def reset(self):
        self._send(_RESET)
        time.sleep_ms(2000)
