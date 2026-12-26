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

`code.py` uses GP22 for the buzzer, GP18 for LED1, and reads
`sensor.arpansa_melbourne_uv_index` from Home Assistant's REST API. It uses the
same token with the local and Cloudflare URLs, trying local first on home Wi-Fi
and Cloudflare first on the phone hotspot. The 128x64 SSD1306 display uses SCL
GP5 and SDA GP4. A momentary mute button connects GP16 to GND; the internal
pull-up is enabled, so no external resistor is needed. Pressing it toggles the
buzzer mute state while the LED continues to flash. Put the Adafruit SSD1306,
Framebuf, Requests, and their dependencies (`adafruit_requests.mpy` and
`adafruit_connection_manager.mpy`) in the board's `/lib`, and copy
`secrets_example.py` to the board as `secrets.py` with the URLs, Pico user's
long-lived token, and Wi-Fi settings filled in. Install Adafruit NTP as well;
the Pico syncs its clock before HTTPS certificate validation. No CO2 sensor or
MQTT broker is needed.

Click intervals use an exponential random distribution, with an average rate
of UV index times `BEEPS_PER_UV_PER_S` in `code.py`. This allows natural
clusters and occasional long gaps. Each click uses the pulse length in
`BEEP_ON_S`.
Home Assistant is polled every 60 seconds. The OLED refreshes every five
seconds and shows UV, Wi-Fi/HA status, IP, last successful URL and update age,
target and measured click rates, and the last error. The board must have Wi-Fi
(Pico W or Pico 2 W).

For travel, optionally fill in `HOTSPOT_WIFI_SSID` and
`HOTSPOT_WIFI_PASSWORD` in `secrets.py`. If the Pico cannot join a Wi-Fi profile,
it tries the other one. HTTP request failures retry the URLs on the connected
network. Configure `HA_CLOUD_URL` as HTTPS; redirects are not followed so the
Bearer token is never forwarded to another host.
