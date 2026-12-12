# scd30_test.py - check the SCD30 on the desk kit before wiring it into main.py
#
# Wiring (sensor -> Pico 2W):  VIN/VDD -> 3V3(OUT) pin 36,  GND -> pin 23 (GND),
#                              SDA -> GP18 (pin 24),         SCL -> GP19 (pin 25)
# In Thonny: Stop main.py first (Stop button = watchdog off), save scd30.py ON THE PICO,
# then open this file and Run it (it doesn't need to be saved on the Pico). Ctrl-C to end.

import time, scd30

s = scd30.SCD30(sda=18, scl=19)

found = s.i2c.scan()
print("I2C devices:", [hex(a) for a in found])
if scd30.ADDR not in found:
    raise SystemExit("SCD30 (0x61) not found - check wiring: SDA=GP18, SCL=GP19, 3V3, GND")

print("firmware", s.firmware(),
      "| interval", s.interval, "s",
      "| ASC", s.asc,
      "| altitude", s.altitude, "m",
      "| temp offset", s.temperature_offset, "C")

s.start()   # harmless if already measuring; the sensor keeps its interval
print("waiting for readings (first one can take a few seconds)...")
errors = 0
t0 = time.ticks_ms()
while True:
    try:
        if s.data_ready():
            co2, t, rh = s.read()
            print("{:6.1f}s  CO2 {:6.0f} ppm   {:5.1f} C   {:4.1f} %".format(
                time.ticks_diff(time.ticks_ms(), t0) / 1000, co2, t, rh))
    except OSError as e:
        errors += 1
        print("I2C error #{}: {}".format(errors, e))
    time.sleep_ms(1000)
