for display
https://learn.adafruit.com/micropython-hardware-ssd1306-oled-display/circuitpython
```shell
# you need  font to be in root of the chip
wget -O font5x8.bin https://github.com/adafruit/Adafruit_CircuitPython_framebuf/blob/main/examples/font5x8.bin\?raw\=true
```


need these libs:
- adafruit_ssd1306
- AND adafruit_framebuf

on CircuitPython main script is called `code.py`, on MicroPython `main.py`

## UV buzzer

`code.py` uses GP14 for the buzzer, GP18 for LED1, and reads
`sensor.arpansa_melbourne_uv_index` from Home Assistant's REST API. It uses the
same token with the local and Cloudflare URLs, trying local first on home Wi-Fi
and Cloudflare first on the phone hotspot. The 128x64 SSD1306 display uses SCL
GP5 and SDA GP4. Move the buzzer signal to GP14. The buttons are GP10
start/pause, GP11 reset dose, GP12 sunscreen mode, and GP13 mute; connect each
momentary button between its GPIO and GND. The internal pull-ups are enabled, so
no external resistors are needed. Reset requires a two-second hold. Sunscreen
mode is a toggle that counts dose at one fifth; reset clears dose without
changing the tracking or sunscreen states. Put the Adafruit SSD1306, Framebuf,
Requests, and their dependencies
(`adafruit_requests.mpy` and `adafruit_connection_manager.mpy`) in the board's
`/lib`, and copy `secrets_example.py` to the board as `secrets.py` with the
URLs, Pico user's long-lived token, and Wi-Fi settings filled in. Install
Adafruit NTP as well; the Pico syncs its clock before HTTPS certificate
validation. No CO2 sensor or MQTT broker is needed.

The tracker accumulates UVI-minutes from the latest valid UV reading while
tracking is running. Its dose and running/sunscreen states are restored from
Pico NVM after restart; no dose is added while the Pico is off or lacks a valid
UV reading. State changes are saved immediately and active tracking is
checkpointed every five minutes, so a sudden power loss can lose dose since the
last checkpoint. Click intervals use an exponential random distribution, with
an average rate of UV index times `BEEPS_PER_UV_PER_S`; each click uses the
pulse length in `BEEP_ON_S`.

Home Assistant is polled every 60 seconds. The OLED displays UVI and dose with
scaled text, showing the main screen for 15 seconds and network diagnostics for
five seconds per cycle. Pressing any button returns immediately to the main
screen; the main screen labels the states as `TRACKING: RUNNING/PAUSED` and
`PROTECTION: ON/OFF`. The board must have Wi-Fi (Pico W or Pico 2 W).

For travel, optionally fill in `HOTSPOT_WIFI_SSID` and
`HOTSPOT_WIFI_PASSWORD` in `secrets.py`. If the Pico cannot join a Wi-Fi profile,
it tries the other one. HTTP request failures retry the URLs on the connected
network. Configure `HA_CLOUD_URL` as HTTPS; redirects are not followed so the
Bearer token is never forwarded to another host.
