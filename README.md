# ESP32-C5 Dual Isolated CAN FD Gateway

## Hardware Availability

The first batch of the ESP32-C5 Dual Isolated CAN-FD board is available for purchase at the following stores:
-   [Get it on Lectronz](https://lectronz.com/products/esp32-c5-dual-isolated-can-fd-board-first-batch)
-   [Get it on Tindie](https://www.tindie.com/products/smuqdev/esp32-c5-dual-isolated-can-fd-board-first-batch/)

An ESP-IDF application for the ESP32-C5 that acts as a versatile dual-channel CAN FD tool. It utilizes two on-chip TWAI-FD controllers and features **three dynamic, hardware-selectable operating modes**: a standalone CAN 1 ↔ CAN 2 bridge, an offline SD card logger, or a Wi-Fi TCP server for real-time PC analysis.

The firmware also provides an I2C OLED status panel, DS3231MZ RTC timekeeping, PCF8574-based DIP switch mode selection with LED indicators, and hardware-safe SD card unmounting. The host-side utilities include a high-performance GUI converter (`can_converter.py`) that exports raw logs directly to Vector ASC format for **SavvyCAN**.

## Features

-   **Three Dynamic Operating Modes** selected at boot via hardware DIP switches:
    *   **Mode 0: Hardware Bridge** Directly routes traffic between CAN 1 and CAN 2.
    *   **Mode 1: SD Logger** Captures CAN traffic directly to the SD card with RTC timestamps.
    *   **Mode 2: TCP Server** Hosts a Wi-Fi socket server for real-time PC monitoring/injection.
-   **Two independent CAN FD channels** using the ESP32-C5 TWAI peripherals.
-   Up to **5 Mbit/s** data-phase bitrates with payloads up to 64 bytes.
-   **Hardware safe eject** button (GPIO28) to flush buffers and safely unmount the SD card without corruption.
-   **I2C status ecosystem**:
    *   OLED display for real-time stats, IP address, and safe-to-remove status.
    *   PCF8574 I/O expander for reading DIP switches and driving active-low status LEDs.
    *   DS3231MZ RTC for accurate log file timestamping.
-   Large PSRAM-backed receive ring buffers (3 MB each) to prevent frame drops under heavy load.
-   High-performance Python GUI utility (`can_converter.py`) using CustomTkinter to convert binary logs to `.asc` for SavvyCAN.

![ESP32-C5 Dual Isolated CAN FD board](PXL_20260826_152152717.jpg)

---

## Hardware & Pinout

This table reflects the GPIO assignments compiled in `main/main.c`. GPIO numbers are ESP32-C5 chip GPIO numbers.

### Active Connections

| Function | ESP32-C5 GPIO | Direction | Connection |
| :--- | :---: | :--- | :--- |
| I2C SDA | GPIO0 | Bidirectional | OLED, DS3231MZ, PCF8574 SDA |
| I2C SCL | GPIO1 | Output | OLED, DS3231MZ, PCF8574 SCL |
| CAN Node 1 TX | GPIO23 | Output | Transceiver 1 TXD |
| CAN Node 1 RX | GPIO24 | Input | Transceiver 1 RXD |
| CAN Node 2 TX | GPIO4 | Output | Transceiver 2 TXD |
| CAN Node 2 RX | GPIO5 | Input | Transceiver 2 RXD |
| SD Eject Button | GPIO28 | Input | Active-Low push button (Internal Pull-up) |

### PCF8574 I/O Expander Mapping

The PCF8574 (`0x20`) is used to read hardware DIP switches and drive status LEDs. 
*Note: LEDs are wired Active-Low (connected to VCC).*

| PCF Pin | Function | Logic |
| :--- | :--- | :--- |
| **P0** | Mode Select: Bridge Only | Input (Pulled to GND when ON) |
| **P1** | Mode Select: SD Logger | Input (Pulled to GND when ON) |
| **P2** | Mode Select: TCP Server | Input (Pulled to GND when ON) |
| **P4** | Status LED: Bridge Mode | Output (Active-Low / `0` = ON) |
| **P5** | Status LED: SD Logger | Output (Active-Low / `0` = ON) |
| **P6** | Status LED: TCP Server | Output (Active-Low / `0` = ON) |

### SD-Card SPI Mapping

| SD-card SPI signal | ESP32-C5 GPIO |
| :--- | :---: |
| MOSI | GPIO8 |
| MISO | GPIO9 |
| SCLK | GPIO10 |
| CS | GPIO6 |

---

## CAN Configuration

Both channels use CAN FD frames with bit-rate switching (BRS) enabled.

| Channel | Arbitration | Data Phase |
| :--- | :---: | :---: |
| **CAN 1** | 500 kbit/s *(default)* | 5 Mbit/s |
| **CAN 2** | 500 kbit/s *(default)* | 2 Mbit/s |

> 💡 **Tip: Persistent CAN Bitrate Settings**
> 
> The default CAN arbitration bitrates are initialized to **500 kbit/s** on startup. Changes made through a remote CAN control command are saved to the **NVS (Non-Volatile Storage)** partition and restored on subsequent reboots.

---

## Operating Modes

At boot, the ESP32-C5 reads the PCF8574 P0-P2 pins. Only **one** mode is activated. 

The DS3231 is also checked at startup. Its time is read in either 12-hour or
24-hour mode and synchronized to the system clock. If its oscillator-stop flag
is set, the firmware restores its existing default of 2026-08-26 12:00:00;
set the RTC to the correct time afterward. RTC errors are reported in the log.

1. **Bridge Mode (P0 ON):**
   Passes CAN frames bidirectionally between CAN 1 and CAN 2. The OLED displays bridging statistics. The network and SD card are disabled to maximize routing speed.
   Optionally, a remote PC can enable **Bridge Frame Replace** (demo feature, disabled by default): frames routed from CAN 1 to CAN 2 can be fully substituted with a custom ID/DLC/data, either for every frame or only for frames matching a chosen original ID. Configured live over the TCP control port (see below).
2. **SD Logger Mode (P1 ON):**
   Logs all CAN traffic from both nodes to a raw `.bin` file on the SD card. The filename is generated using the DS3231MZ RTC (e.g., `log_20260829_174959.bin`).
   **Safe Eject:** Pressing the button on GPIO28 flushes the remaining buffer, cleanly unmounts the FAT filesystem, and shows "Safe to remove!" on the OLED.
3. **TCP Server Mode (P2 ON):**
   Connects to Wi-Fi and starts a TCP server. A host PC can connect to it to receive live frames and inject commands back onto the bus.

---

## Socket Interface (TCP Server Mode)

When in TCP Server Mode, the ESP32 acts as a host and listens for incoming connections from a PC/Client.

| Setting | Value | Meaning |
| :--- | :--- | :--- |
| Bind Address | `0.0.0.0` (Any) | ESP32 listens on its DHCP-assigned IP |
| TX Port | `3333` | ESP32 streams CAN logs to PC |
| RX Port | `3334` | PC sends commands to ESP32 |

The socket payload is a 74-byte packed binary structure formatted as follows (`<I B I B 64s` in Python struct):

| Field | Size | Description |
| :--- | :---: | :--- |
| `timestamp` | 4 bytes | Milliseconds from ESP timer startup |
| `node_id` | 1 byte | `1` (CAN 1) or `2` (CAN 2) |
| `id` | 4 bytes | CAN identifier; bit 31 marks an extended identifier |
| `dlc` | 1 byte | CAN FD DLC code (0-15) |
| `data` | 64 bytes | CAN payload storage; unused bytes are unspecified |

### Remote Control Commands (RX Port, TCP Packet Header `<B H` = type + payload size)

| `type` | Name | Payload struct | Purpose |
| :---: | :--- | :--- | :--- |
| `1` | `CAN_FRAME` | `<I B I B 64s` (`udp_cmd_frame_t`) | Inject a frame for immediate TX on a chosen node |
| `2` | `CAN_CONTROL` | `<I B I I B` (`can_control_command_t`) | Reconfigure a node's arbitration/data bitrate and listen-only mode |
| `4` | `MODE_CONTROL` | `<B` | Remotely switch operating mode (Bridge/SD Logger/TCP Server) |
| `5` | `BRIDGE_ID_MANIP` | `<I B B I I B 64s` (`bridge_frame_replace_command_t`) | Enable/configure the Bridge Frame Replace demo feature |

`bridge_frame_replace_command_t` fields: `magic`, `enabled`, `filter_enabled`, `filter_id` (original ID to match, only used when `filter_enabled`), `new_id` (bit 31 = extended), `new_dlc`, `new_data[64]`. Every control command replies with a single ack byte (`0` = accepted, `1` = rejected).

---

## Host-Side Utilities

-   **`can_converter.py`**: A high-performance Python desktop application with a CustomTkinter GUI. It converts large raw `.bin` SD card logs into standard Vector ASCII (`.asc`) format. This format can be imported natively into **SavvyCAN** for reverse engineering and analysis. *Requires: `pip install python-can customtkinter`*.

### Hyundai Tucson R130 simulation firmware

`main/main_.c` is the Tucson simulator entry point. CMake selects it by default
(`CAN_APP_MAIN_SOURCE=main_tucson.c`); use `CAN_APP_MAIN_SOURCE=main.c` to select
the standard entry point in `main/main_org.c`. The simulator keeps the normal bridge,
SD logger, TCP, remote-control, OLED, and status functionality while transmitting
periodic Tucson CAN-FD cluster-related traffic. It simulates wheel speed,
steering, accelerator, gear, SCC, blinkers, doors, seat belt, drive mode, and
cluster unit information.

For live bench controls, start the GUI with `python tucson_simulator_gui.py`.
Enter the ESP32 IP shown on the OLED and use TCP port `3334`. It controls speed,
steering, accelerator, gear code, blinkers, driver door, and seat-belt state;
wheel speeds follow the selected vehicle speed. The automatic demo can be resumed
at any time. Changes are sent automatically and switch the simulator to manual
mode; use **Resume auto demo** to return to automatic mode. Use **Retry / send
now** after a connection error. Set the board to a mode that starts its Wi-Fi/TCP
service before connecting.
The speed and RPM gauges display **requested values**, not feedback from the
cluster. The dashboard also exposes EPB byte selection and scanner controls;
these require the updated firmware. Use **Refresh / monitor sweep** to query
the current scanner ID and EPB setting. A diagnostic acknowledgement means
the command was accepted or queued, not that the cluster accepted a message.
The timestamped scanner status is polled and can lag; use the serial log for
the precise test-ID transitions.

The opt-in **experimental heartbeat profile** in the GUI sends the supplied
chassis, steering, brake, airbag, charging and body templates on CAN 1, using
the existing Hyundai CRC and independent counters. It also sends a candidate
`0x06A` engine frame and `0x040` gear frame. In this profile the RPM and
coolant checkboxes adjust `0x06A` using the supplied `RPM * 4` and
`raw = Celsius` assumptions (0–16383 RPM, 0–250 °C); when unchecked, the
frame uses its supplied baseline. RPM control also sets the engine-RPM-display
field in `0x040` bytes 16–17 to `RPM * 4`. Its scaling and effect on this
cluster are unverified. When RPM control is off, the gear frame retains its
Park/Drive baseline. The `0x040` Drive baseline represents fifth
gear in manual mode; Reverse/Neutral status fields beyond the gear code are
unverified. In automatic mode the profile overrides RPM and coolant with its
15-second Park/Drive demonstration and uses the supplied candidate gear
patterns 1, 2, 5 and 6.
The profile replaces the prior `0x060`, `0x1A0`, `0x100`, and `0x0B5` variants
while enabled. It retains the existing door, blinker and cluster-info frames
instead of sending conflicting supplied templates for those IDs.

The profile may hide genuine fault indications or create new warnings. It has
not been validated on this cluster; a successful TCP acknowledgement only means
the firmware accepted the settings. It is off by default and requires updated
firmware. Use it only on an electrically isolated bench. Both the normal
simulator and all experimental profile frames transmit on CAN 1.
Moving the RPM slider or changing its number enables RPM control automatically;
uncheck its box to disable it. Enable the heartbeat profile to use `0x06A`.
For a cluster showing 500 RPM when set to 2000, the optional **4× calibration**
in the RPM card multiplies the profile command by four. This is an experimental
single-point correction, not a verified signal definition. It is off by default;
test the display at multiple RPM values. Because the profile stores RPM in
16 bits, this correction supports only 0–4095 RPM and rejects higher values.
It does not change the automatic demo or the non-profile RPM experiment.

#### Bench serial diagnostics

The heartbeat profile sends the supplied experimental `0x165` EPB frame with
byte 3 initially `0x00` and the supplied driving variant of `0x20A`. These
payload meanings and warning-light effects remain unverified. On the primary
console UART (UART0 at 115200 baud in this project's configuration), send a
command followed by Enter:

| Command | Action |
| --- | --- |
| `epb 0`, `epb 1`, `epb 2` | Set byte 3 of `0x165` to `00`, `01`, or `02`; active only when the heartbeat profile is enabled. |
| `sweep start zero` | Scan using `00 00 00 00 00 00 00 00`. |
| `sweep start pattern` | Scan using `00 00 00 40 12 0C 00 00`. |
| `sweep hold` / `sweep resume` | Hold the current ID while continuing to send, or resume scanning. |
| `sweep status` / `sweep stop` | Print the current state, or stop sending scan frames. |

The sweep is off at boot. It first listens for two seconds, then sends one
classic CAN DLC-8 frame every 200 ms on CAN 1. Each ID is held for two seconds
and printed to the serial log, so a change can be associated with an ID.
It scans `0x380–0x39F` and `0x490–0x4FF`, skipping the simulator's reserved
IDs and standard IDs received on CAN 1 since boot. A newly received current ID
is skipped. The sweep stops at the end; select the other payload and start it
again to test both. It continues if the GUI closes; use Stop to end it early.
Queue failures stop the sweep and are logged.

An unobserved ID is **not necessarily unallocated**: a silent or slow ECU, a
transmission from another application, or a late-arriving frame can still
conflict. Do not inject other frames during a sweep. A queued frame or warning
change does not prove the payload is a valid TPMS or eCall heartbeat. Use these
diagnostics only on an electrically isolated bench, never on a vehicle.
Fuel control is not available without a verified adjustable CAN signal.

For gear testing, the default sends both existing `0x035` and `0x130` frames.
After building and flashing the updated firmware, choose a single-frame test
(`0x035`, `0x130`, `0x040`, `0x045`, or `0x070`), select Park/Reverse/Neutral/Drive,
and observe the cluster. These DBC-based candidates are unverified on this
cluster and may cause warnings; they do not establish manual gears or shifter
health. Single-frame modes without `0x035` stop the accelerator frame as well.
Return to the default to restore both frames. Speed and other
unrelated transmissions remain unchanged.

An optional experimental coolant control sends a candidate engine CAN-FD
message derived from a [reverse-engineered Hyundai database](https://github.com/CHaucke89/opendbc/blob/0d6f409606058ff95a95126ffe23387c49018bcc/opendbc/dbc/generator/hyundai/_hyundai_reversed_ccnc_canfd.dbc).
It is **off by default** and has not been validated on the 2022 Tucson cluster.
The following `0x100` details apply when the heartbeat profile is off.
The GUI's Celsius input uses the assumed mapping `raw = degrees C + 40`; this
has not been verified and may not correspond to the displayed temperature.
Enabling it sends other engine-message fields as zero and could introduce
additional warnings.
The supplied DBC also identifies `0x100` as an accelerator/brake message;
leave this experiment disabled unless the actual frame has been verified.
Uncheck the option to stop sending it. Moving the coolant slider also enables
the candidate automatically.

With the heartbeat profile and updated firmware, **Set outside temperature**
changes byte 21 of the existing `0x145` frame using `raw = (°C + 40) * 2`.
Enter -40–87.5 °C in 0.5 °C steps. Its counter and checksum are updated with
the frame; cluster response remains unverified. Disabling the control restores
the original frame. The frame remains on CAN 1. The coolant gauge may have a
normal-temperature deadband; try 50 °C or 115 °C to see a change.
Coolant values above 215 °C require the updated firmware and heartbeat profile.
No fuel-gauge control is implemented.

An independent opt-in RPM experiment sends candidate `0x0B5` every 10 ms with
a 24-bit raw value at bit 176. The source DBC declares an 8-byte frame that is
too short for this field; this experiment guesses a 32-byte frame, CRC, and
zeroes all other fields. The GUI accepts RPM and assumes `raw = RPM` (for
example, 2000 RPM sends raw 2000). This is **not calibrated**, and it may not
move the tachometer or could add warnings. Disable it to stop sending
the frame. The RPM experiment requires the updated firmware. These `0x0B5`
details apply when the heartbeat profile is off.

This tool is for an electrically isolated cluster bench only. Do not connect it
to a vehicle CAN bus.

This standalone Tucson project already selects the simulator by default. Build it
with:

```bash
idf.py build
```

The original `espc5_can_fd` project remains available for standard firmware.
To explicitly select the standard entry point in this copy, use:

```bash
idf.py -DCAN_APP_MAIN_SOURCE=main.c build
```

The simulator uses 500 kbit/s arbitration and 2 Mbit/s CAN-FD data rate and
transmits all simulator frames on CAN 1. Protected CAN-FD messages use the
Hyundai CAN-FD CRC with the message identifier and length-specific XOR values
([reference implementation](https://github.com/commaai/opendbc/blob/3846073c45e548167ffb62d1a85b8f4932c5966a/opendbc/car/hyundai/hyundaicanfd.py)).
The GUI remembers the ESP32 address using the operating system's Qt settings.
The cluster's response to the simulated signals and its warning lamps still
depend on its variant, wiring, and other missing ECU messages; this has not been
verified on a physical cluster.

---

🙏 Special Thanks
Special thanks to PCBWay for sponsoring and manufacturing the high-quality PCBs for this project! Their reliable PCB fabrication and fast turnaround made bringing this v2 hardware revision to life smoothly and on schedule. The boards arrived with crisp silkscreen, clean solder mask alignment, and solid via quality right out of the box—making assembly and testing effortless. If you're looking for dependable prototyping or small-batch production, working with PCBWay has been a great experience from ordering to final delivery.

## Building and Flashing

### 1. Prerequisites & Partition Table
- ESP-IDF **6.0.2** (or a compatible 6.x release).
- PSRAM must be enabled in `menuconfig`.
- Due to the application's complexity, the default 1 MB application partition is too small. You must use a custom partition table.

Create a `partitions.csv` file in your project root:
```csv
# Name,   Type, SubType, Offset,  Size, Flags
nvs,      data, nvs,     ,        0x4000,
otadata,  data, ota,     ,        0x2000,
phy_init, data, phy,     ,        0x1000,
factory,  app,  factory, ,        2M,
storage,  data, fat,     ,        10M,