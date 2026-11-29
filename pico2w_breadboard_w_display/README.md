install mqtt and aux libs on chip

```py
import network, time, mip
from secrets import WIFI_SSID, WIFI_PASSWORD
w = network.WLAN(network.STA_IF); w.active(True); w.connect(WIFI_SSID, WIFI_PASSWORD)
while not w.isconnected(): time.sleep(0.5)
print(w.ifconfig()[0]); mip.install("umqtt.simple")
```