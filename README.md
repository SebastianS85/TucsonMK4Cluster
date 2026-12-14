# ESP32-C5 Hyundai Tucson Cluster Simulator

This project uses the ESP32-C5 Dual Isolated CAN-FD board and a Python
dashboard to simulate Hyundai Tucson CAN messages for an instrument-cluster
bench. The ESP-IDF firmware generates the messages; the dashboard sends
requested settings to it over Wi-Fi.

**Use only with an electrically isolated bench setup, never on a vehicle CAN
bus.** Message definitions and cluster behavior are not fully verified.
Experimental messages may introduce warnings or hide genuine faults.

## Hardware Availability

The ESP32-C5 Dual Isolated CAN-FD board is available at:

- [Get it on Lectronz](https://lectronz.com/products/esp32-c5-dual-isolated-can-fd-board-first-batch)
- [Get it on Tindie](https://www.tindie.com/products/smuqdev/esp32-c5-dual-isolated-can-fd-board-first-batch/)

![ESP32-C5 Dual Isolated CAN FD board](PXL_20260826_152152717.jpg)

## What the Firmware Does

The default entry point, `main/main_.c`, initializes the board's CAN, I2C and
other services, then periodically transmits simulated cluster-related traffic
on **CAN 1**. It starts with an automatic demo; dashboard changes switch it
to manual control.

- Simulates wheel speeds, steering, accelerator, gear, indicators, driver door,
  seat belt, drive mode and cluster information.
- Supports an optional heartbeat profile with candidate engine, gear, chassis
  and body messages. RPM, coolant and outside-temperature controls use this
  profile as described below.
- Accepts dashboard controls and diagnostic requests on TCP port `3334`
  when the Wi-Fi/TCP service is enabled.
- Retains the board's CAN bridge, SD logger, TCP monitoring, OLED, RTC and
  status LED services. The simulator still transmits in these operating modes.
- Provides serial and dashboard controls for experimental EPB and CAN ID
  sweep tests. The sweep is off at boot.

The Tucson simulator configures CAN 1 for **500 kbit/s arbitration and
2 Mbit/s CAN-FD data**, with bit-rate switching. It resets CAN 1 to these
rates at startup. Protected frames use counters and Hyundai CAN-FD CRC;
see the [reference implementation](https://github.com/commaai/opendbc/blob/3846073c45e548167ffb62d1a85b8f4932c5966a/opendbc/car/hyundai/hyundaicanfd.py).

## What the Python Dashboard Does

`tucson_simulator_gui.py` is a PyQt6 desktop application. Enter the ESP32 IP
address and TCP port, then change the dashboard controls to send requests to
the firmware. The IP address is remembered in Qt settings.

- Adjusts vehicle speed, steering, accelerator, gear, blinkers, driver door
  and seat belt. Wheel speeds follow the requested vehicle speed.
- Provides experimental RPM, coolant and outside-temperature controls and
  an optional heartbeat profile.
- Offers gear-frame selection, EPB byte selection and CAN ID sweep controls
  for bench investigation.
- Sends changes automatically in manual mode. **Resume auto demo** returns to
  the firmware's automatic demo; **Retry / send now** retries after an error.

The dashboard gauges show **requested values**, not feedback from the
cluster. A successful TCP acknowledgement means a command was accepted or
queued, not that a CAN frame reached the cluster or produced the intended
display. Scanner status is polled and can lag behind the serial log.

### Experimental Engine and Temperature Controls

Enable the heartbeat profile to use the candidate `0x006A` and `0x145` frames:

| Control | Profile behavior |
| --- | --- |
| RPM | Writes RPM x 4 to both RPM fields in `0x006A`; also writes RPM x 4 to the candidate engine-RPM-display field in `0x040`. |
| Coolant | Writes degrees Celsius to byte 5 of `0x006A`; supported range is 0-250 °C. |
| Outside temperature | Writes `(°C + 40) x 2` to byte 21 of `0x145`; range is -40 to 87.5 °C in 0.5 °C steps. |

These are candidate signal definitions and have not been verified on this
cluster. The optional **4x RPM correction** is an unverified calibration and
limits the requested RPM to 4095. The heartbeat profile's automatic demo
overrides the RPM and coolant controls; change a control to use manual mode.
Coolant gauges may stay centered around normal operating temperatures, so a
change near 90 °C may not visibly move the needle.

With the heartbeat profile disabled, the separate RPM `0x0B5` and coolant
`0x100` experiments use different, unverified encodings and may cause warnings.
The coolant candidate is based on a
[reverse-engineered Hyundai database](https://github.com/CHaucke89/opendbc/blob/0d6f409606058ff95a95126ffe23387c49018bcc/opendbc/dbc/generator/hyundai/_hyundai_reversed_ccnc_canfd.dbc).
Fuel-gauge control is not implemented.

## Hardware & Pinout

GPIO numbers are ESP32-C5 chip GPIO numbers.

| Function | GPIO | Connection |
| --- | --- | --- |
| I2C SDA | GPIO0 | OLED, DS3231MZ and PCF8574 SDA |
| I2C SCL | GPIO1 | OLED, DS3231MZ and PCF8574 SCL |
| CAN 1 TX / RX | GPIO23 / GPIO24 | Transceiver 1 TXD / RXD |
| CAN 2 TX / RX | GPIO4 / GPIO5 | Transceiver 2 TXD / RXD |
| SD eject button | GPIO28 | Active-low push button with internal pull-up |

### PCF8574 I/O Expander

The PCF8574 is at I2C address `0x20`; its LEDs are active-low.

| Pin | Function |
| --- | --- |
| P0 | Remote mode selection enable, active low |
| P1 | SD logger mode, active low |
| P2 | TCP server mode, active low |
| P4 | Bridge mode LED |
| P5 | SD logger mode LED |
| P6 | TCP server mode LED |
| P7 | Remote mode enabled LED |

At startup, P0 low or all four low-order switch inputs high enables remote
mode and starts Wi-Fi/TCP services. Otherwise P1 selects SD logging, P2 selects
TCP mode, and the remaining case selects bridge mode. If reading the switches
fails, bridge mode is used. Use TCP server or remote mode for the dashboard.

### SD-Card SPI

| Signal | GPIO |
| --- | --- |
| MOSI | GPIO8 |
| MISO | GPIO9 |
| SCLK | GPIO10 |
| CS | GPIO6 |

## Build, Flash and Run

1. Install ESP-IDF 6.0.2 and enable PSRAM. The project includes `sdkconfig`
   and `partitions.csv`; keep the included partition configuration.
2. Set `WIFI_SSID` and `WIFI_PASS` in `main/secrets.h` for your network.
   Keep credentials private.
3. Build and flash from an ESP-IDF terminal, replacing `COMx` with your port:

   ```sh
   idf.py build
   idf.py -p COMx flash monitor
   ```

4. Select TCP server or remote mode on the board. Connect the isolated
   cluster to CAN 1 and use the IP address shown on the OLED or serial log.
5. On the computer, install PyQt6 and start the dashboard:

   ```sh
   python -m pip install PyQt6
   python tucson_simulator_gui.py
   ```

6. Enter the board's IP address and port `3334`. Enable the heartbeat profile
   if testing its RPM, coolant or outside-temperature controls.

The dashboard does not change board operating modes. The separate standard
firmware entry point can be selected with
`idf.py -DCAN_APP_MAIN_SOURCE=main.c build`.

## Bench Diagnostics

The dashboard can select EPB byte 3 for the profile's `0x165` frame and start,
hold, resume or stop an experimental CAN 1 ID sweep. The same operations are
available on the serial console at 115200 baud:

| Command | Action |
| --- | --- |
| `epb 0`, `epb 1`, `epb 2` | Set byte 3 of `0x165` when the heartbeat profile is enabled. |
| `sweep start zero` | Start a sweep with an all-zero payload. |
| `sweep start pattern` | Start a sweep with `00 00 00 40 12 0C 00 00`. |
| `sweep hold`, `sweep resume` | Hold or resume the current test ID. |
| `sweep status`, `sweep stop` | Print status or stop the sweep. |

The sweep listens first and skips observed and reserved IDs, but an
unobserved ID can still belong to another device. Do not inject other traffic
during a sweep. A warning change does not establish that a message is valid.

## Special Thanks

Thanks to PCBWay for sponsoring and manufacturing the PCBs for the board.
