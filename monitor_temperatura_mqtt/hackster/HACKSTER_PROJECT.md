# Hackster.io project page (copy each section into the matching field)

## Title
ESP32 Temperature Monitor with Local Alarm, OLED and a Live Streamlit Dashboard over MQTT

## Cover image
`images/cover.png`

## Elevator pitch (short description)
An ESP32 reads a DHT11, sounds a local alarm (LED, buzzer, OLED) and streams data over Wi-Fi and MQTT to a Streamlit dashboard that stores history in SQLite and exports Excel reports.

## Things used in this project

**Hardware**
- ESP32 DevKit (with CP210x USB-UART bridge) x1
- DHT11 temperature and humidity sensor x1
- 0.96"/1.3" 128x64 I2C OLED display, SH1106 controller (SSD1306 also supported) x1
- Passive buzzer x1
- Breadboard and jumper wires
- 10 kOhm resistor (only if your DHT11 is the bare 4-pin sensor, not a 3-pin module)

**Software apps and online services**
- MicroPython for ESP32
- Thonny IDE
- Streamlit (Python)
- paho-mqtt, pandas, Altair, openpyxl, pyserial
- HiveMQ public MQTT broker (broker.hivemq.com)
- SQLite

## Story

### The idea
Most DHT11 tutorials stop at printing a number. I wanted something closer to a real monitoring station: an alarm that keeps working even when the network is down, a dashboard that works from anywhere, a history I can query, and reports I can hand to someone who does not read code.

### How it works
```
ESP32 (MicroPython) --Wi-Fi / MQTT--> broker.hivemq.com <--MQTT-- Streamlit dashboard --> SQLite --> Excel
 DHT11 + LED + buzzer + OLED          channel monitortemp/<ID>      charts, limit control, reports
```

- The ESP32 reads the DHT11 every 2 seconds and averages the last 3 readings.
- When the average crosses the limit (26.0 C by default), the LED blinks, the passive buzzer plays a two-tone siren and the OLED flashes in inverted colors. The alarm only stops once the average falls 0.5 C below the limit (hysteresis), so it does not flicker around the threshold.
- All of that runs locally. If Wi-Fi or MQTT is down, the alarm keeps working and the board retries the connection in the background (Wi-Fi every 20 s, MQTT every 15 s) without ever blocking the main loop.
- Every reading is published as a line of text to `monitortemp/<ID>/linha`, where `<ID>` comes from the chip's unique ID, so every board gets its own channel. The board also publishes `1` or `0` to `monitortemp/<ID>/online` (with a retained message and an MQTT last will), which lets the dashboard know instantly when the board drops off.
- The dashboard publishes commands to `monitortemp/<ID>/comando`: `L27.5` sets a new limit, `m` mutes or unmutes the buzzer, `q` stops the program. The same commands also work over USB, using the same `executar()` function.

### Wiring

![Wiring diagram](images/wiring_diagram.png)

| Component | Component pin | ESP32 pin |
|---|---|---|
| DHT11 | DATA | GPIO 4 |
| DHT11 | VCC / GND | 3V3 / GND |
| Passive buzzer | + | GPIO 19 (PWM) |
| Passive buzzer | - | GND |
| OLED (SH1106) | SDA | GPIO 21 |
| OLED (SH1106) | SCL | GPIO 22 |
| OLED (SH1106) | VCC / GND | 3V3 / GND |
| LED | on-board LED | GPIO 2 |

The OLED uses I2C address `0x3C`. Power everything from 3V3 and share a common GND.

### Firmware (MicroPython)
1. Flash MicroPython on the ESP32 and open Thonny with the "MicroPython (ESP32)" interpreter.
2. Make sure `sh1106.py` (or `ssd1306.py`) and `umqtt/simple.py` are in `/lib`. On a board that is already on Wi-Fi: `import mip; mip.install("umqtt.simple")`.
3. Create `config.py` on the board (see `config_example.py`) with your 2.4 GHz Wi-Fi credentials. The ESP32 cannot join 5 GHz networks. Without `config.py` the board simply runs local-only, with no error.
4. Save `main.py` to the board. Under that name it starts on power-up.
5. In the Thonny shell you should see `Wi-Fi conectado, IP: ...` followed by `Online pela internet. Canal: monitortemp/<ID>`. A small **W** appears on the OLED while the board is online.

Config you may want to change at the top of `main.py`: `DISPLAY_TIPO` (`"SH1106"` or `"SSD1306"`), `BUZZER_PASSIVO` (set `False` for an active buzzer), `LIMITE`, `HISTERESE`.

### The dashboard (Streamlit)
```
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m streamlit run app.py
```

In the sidebar, choose the data source: **ESP32 over the internet (Wi-Fi)**, **ESP32 over USB**, or **Demo (no board)**. For the internet option, type the channel your board printed in Thonny and press Connect. The demo mode generates simulated readings in the same format, so you can try the whole dashboard without any hardware.

![Dashboard in alarm state](images/dashboard_alarm.png)

![Dashboard in normal state](images/dashboard_normal.png)

What you get:
- **Live reading:** big temperature, status (normal or alarm), a 15-40 C scale with the limit marked, plus average, humidity, buzzer state and time of the last reading.
- **Connection status:** four states (connecting to the server, waiting for the ESP32, ESP32 online, ESP32 offline), driven by the retained `/online` message.
- **Controls:** change the alarm limit and mute the buzzer remotely. If the board reboots and falls back to the default limit, the dashboard re-sends the limit you chose.
- **History chart:** 15 min, 1 h, 6 h or 24 h, with the limit line and red dots wherever the alarm was active.

![History chart](images/dashboard_history.png)

### Storage and Excel reports
Everything is stored in a local SQLite file (`monitor_temperatura.db`) in three tables: `leituras` (readings), `ocorrencias` (events: alarms, limit changes, connection changes, read failures) and `config`.

A **Reports** tab lets you pick a start and end date and time and download an `.xlsx`:

- **Temperatures:** either every reading, or grouped by 1, 5, 15 or 30 minutes, 1 hour or 1 day. You choose the metrics (mean, min, max, median) and whether to add average humidity and the count of alarm readings. The file has a data sheet and a summary sheet.
- **Events:** filter by period and by event type, with a count per type; the file has an events sheet and a summary-by-type sheet.

![Temperature report](images/report_temperatures.png)

![Events report](images/report_events.png)

### Security note
The demo uses the free public HiveMQ broker, which has no authentication: anyone who knows your channel can read your data and send commands to your board. Treat the channel name like a password, never post it publicly, and for anything beyond a demo use a private broker with a username and password (and TLS).

### Ideas for next steps
- Private MQTT broker with authentication
- Push notifications when the alarm triggers
- Swap the DHT11 for a DHT22 or an SHT31 for better accuracy
- Deploy the dashboard on a small server so it is reachable from anywhere

## Schematics
`images/wiring_diagram.png`

## Code
Attach the files from the `code/` folder:
- `main.py` (ESP32, MicroPython)
- `app.py` (Streamlit dashboard)
- `requirements.txt`
- `config_example.py`

## Tags
esp32, micropython, mqtt, streamlit, dht11, oled, iot, temperature, alarm, dashboard
