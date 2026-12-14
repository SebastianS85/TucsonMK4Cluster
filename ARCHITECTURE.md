# CAN FD Analyzer Architecture

## Purpose

This firmware runs on an ESP32-C5 and provides three CAN/CAN FD operating modes selected at boot with a DIP switch:

- CAN bridge: forwards frames received on CAN bus 1 to CAN bus 2.
- SD logger: records received frames to a timestamped binary file on an SD card.
- TCP server: streams received frames to a TCP client and accepts TCP CAN-frame commands for transmission.

The application supports two independently configured TWAI/CAN FD nodes. Board-specific pins, rates, ports, and memory sizes are defined in `main/app_config.h`.

## Startup Flow

`app_main()` is the composition root. It performs configuration and starts components; it does not contain task implementations.

```mermaid
flowchart TD
    A[Boot] --> B[Delay and initialize NVS]
    B --> C[Create PSRAM ring buffers]
    C --> D[Initialize I2C peripherals]
    D --> E[Read DIP switch via PCF8574]
    E --> F{Selected mode}
    F -->|Bridge| G[Configure CAN routing]
    F -->|SD logger| H[Mount SD card and start logger]
    F -->|TCP server| I[Start Wi-Fi manager]
    G --> J[Configure CAN services]
    H --> J
    I --> J
    J --> K[Initialize CAN node 1 and node 2]
    K --> L[Start CAN health and routing tasks]
    L --> M[Start diagnostics and OLED UI]
    M --> N{TCP mode?}
    N -->|Yes| O[Start TCP sender and receiver]
    N -->|No| P[Run selected mode]
    O --> P
```

## Operating Modes

### CAN Bridge Mode

CAN bus 1 is the source and CAN bus 2 is the destination. Frames received by node 1 are placed in the route ring buffer. The CAN routing task takes each frame from that buffer and submits it to node 2.

Frames received by node 2 are counted but are not routed back to node 1. This avoids a forwarding loop.

### SD Logger Mode

All received CAN frames are placed in the log ring buffer. `can_logger` drains that buffer, batches data into 16 KiB blocks, and appends binary records to a timestamped file on the mounted SD card.

The eject button requests a clean stop. The logger writes pending data, synchronizes the filesystem, unmounts the SD card, and the OLED displays that removal is safe.

### TCP Server Mode

All received CAN frames are placed in the log ring buffer. `tcp_service` waits for Wi-Fi, then starts two TCP listeners:

- TCP transmit listener on port 3333: streams batches of `log_frame_t` CAN records to one client.
- TCP receive listener on port 3334: receives complete CAN command records and transmits them on CAN node 1 or node 2 according to `node_id`.

TCP is a stream protocol, so the receiver accumulates partial reads until it has one complete command record. The sender uses a send-all loop so a short socket write cannot truncate a record batch.

### Tucson Simulator Controls

The Tucson simulator build accepts a dedicated control packet on TCP port `3334`.
The 3-byte header is `<BH` (packet type, payload size); type `6` carries an
8-byte `<BHhBBB` payload or a 10-byte `<BHhBBBBB` extended payload: mode (`0` manual, `1` automatic demo), speed in km/h,
signed steering angle in tenths of a degree, accelerator percent, gear code, and
a flags byte. Flag bits 0-3 represent left blinker, right blinker, driver door
open, and driver seat belt latched. The extended payload adds an opt-in experimental
coolant-message enable byte and a raw coolant byte; the legacy payload disables
the experiment. An 11-byte `<BHhBBBBBB` payload adds a gear-frame selector:
0 is the existing `0x035` + `0x130` behavior; 1–5 select only `0x035`, `0x130`,
`0x040`, `0x045`, or `0x070` respectively. The 8- and 10-byte forms restore
the default gear frames. Single-frame modes without `0x035` also omit the
accelerator frame. A 15-byte packet adds four bytes after the 11-byte form:
experimental RPM enable (0 or 1) and a 24-bit little-endian raw value.
An optional 16th byte enables the supplied heartbeat profile (0 or 1).
An optional 18-byte form appends an outside-temperature enable byte (`1`) and
an experimental Celsius byte (`0–100`); it requires the heartbeat profile and
overrides byte 3 of the profile's `0x434` frame for older clients. The 19-byte
form instead encodes `(°C + 40) * 2` in byte 17 and sets byte 18 to `1`; it
updates byte 21 of the `0x145` frame before recalculating the checksum.
The 20-byte form uses the same outside fields and appends a direct `0x006A`
coolant byte (`216–250 °C`), with the legacy coolant byte set to `255`.
Packets shorter than 18 bytes restore the original outside-temperature frames.
Packets shorter than 16 bytes disable the heartbeat profile; packets shorter than 15 bytes
disable the RPM experiment. The GUI converts experimental
coolant Celsius to a raw byte using the unverified `raw = Celsius + 40`
assumption and RPM to raw using the unverified `raw = RPM` assumption;
the wire format remains raw. When the heartbeat profile is enabled, firmware
uses the corresponding inputs in candidate `0x06A` as `Celsius` and `RPM * 4`
instead. When RPM control is enabled, the profile also sets the `0x040`
engine-RPM-display field (bytes 16–17) to `RPM * 4`; that field's scaling is
unverified. Profile-specific invalid values are rejected. All simulator frames,
including the experimental profile and body frames, use CAN 1. The gear and RPM candidates
are unverified. Firmware validates the values and returns a
one-byte zero acknowledgement when accepted. Wheel speeds are derived from the
selected vehicle speed.

The dashboard's optional type `7` diagnostic packet has a two-byte payload:
command and argument. Commands are `0` status, `1` set EPB B3 (argument
`0–2`), `2` start zero-payload sweep, `3` start patterned sweep, `4` stop,
`5` hold, and `6` resume; all other arguments must be zero. The six-byte
response is acknowledgement, scanner state, pattern, current ID as
little-endian `uint16` (`0xFFFF` when inactive/listening), and EPB B3.
Scanner states are stopped `0`, listening `1`, scanning `2`, held `3`,
transmit failure `4`, and complete `5`; pattern is zero `0` or patterned `1`.
Sweep actions are queued, so the first response can reflect the previous
state. The dashboard polls for updates. These settings are bench-only and do
not report the cluster's actual warnings.

`tucson_simulator_gui.py` sends these controls without exposing arbitrary CAN
frame injection. Use it only with an electrically isolated cluster bench, never
with a vehicle CAN bus.

## Sending a CAN Frame from a PC

Set the DIP switch to TCP server mode, wait for Wi-Fi to connect, and obtain the ESP32 IP address from the OLED or serial output. Open a TCP connection to port `3334` and send one or more packed CAN command records.

Each record is exactly 74 bytes and uses little-endian byte order:

| Offset | Field | Type | Description |
| --- | --- | --- | --- |
| 0 | `timestamp` | `uint32_t` | Currently ignored on transmit. Send `0`. |
| 4 | `node_id` | `uint8_t` | `0` or `1` sends through CAN node 1. Any other value sends through CAN node 2. |
| 5 | `id` | `uint32_t` | CAN identifier. Set bit 31 for an extended 29-bit identifier. |
| 9 | `dlc` | `uint8_t` | CAN DLC from `0` to `15`. The firmware bounds larger values to `15`. |
| 10 | `data` | `uint8_t[64]` | Payload bytes, padded with zeroes to 64 bytes. |

CAN FD DLC values map to payload lengths as follows: `0..8` map directly, then `9=12`, `10=16`, `11=20`, `12=24`, `13=32`, `14=48`, and `15=64` bytes. Only the bytes defined by the DLC are placed on the CAN bus.

Example: send a standard CAN FD frame with ID `0x123`, DLC `8`, and payload `01 02 03 04 05 06 07 08` through CAN node 1:

```python
import socket
import struct

ESP_IP = "192.168.1.50"
TCP_RX_PORT = 3334

node_id = 1
can_id = 0x123
dlc = 8
payload = bytes([1, 2, 3, 4, 5, 6, 7, 8])

# <IBIB64s: uint32 timestamp, uint8 node, uint32 CAN ID, uint8 DLC, 64 data bytes
frame = struct.pack("<IBIB64s", 0, node_id, can_id, dlc, payload.ljust(64, b"\x00"))

with socket.create_connection((ESP_IP, TCP_RX_PORT)) as connection:
    connection.sendall(frame)
```

For an extended identifier, OR the 29-bit identifier with `0x80000000`. For example, use `can_id = 0x80000000 | 0x18DAF110`.

## Components

| Component | Responsibility |
| --- | --- |
| `main` | Board configuration, mode selection, and component wiring. |
| `app_buffers` | Creates log and route ring buffers in PSRAM. |
| `app_peripherals` | Initializes I2C, OLED, DS3231 RTC, and PCF8574. |
| `app_stats_ui` | Owns runtime counters, serial diagnostics, OLED rendering, and mode LEDs. |
| `twai_manager` | Wraps ESP-IDF TWAI node creation, RX callback dispatch, safe queued TX, and bus recovery. |
| `can_services` | Owns CAN nodes, CAN RX frame conversion, CAN health monitoring, and bridge routing. |
| `can_logger` | Mounts/unmounts the SD card, handles eject requests, and writes logged CAN records. |
| `tcp_service` | Owns TCP CAN streaming and TCP-to-CAN command reception. |
| `wifi_manager` | Connects and maintains the configured Wi-Fi connection. |

## CAN Receive Flow

```mermaid
flowchart LR
    A[CAN frame arrives] --> B[TWAI RX ISR]
    B --> C[twai_manager RX callback]
    C --> D[can_services_rx_handler]
    D --> E{Mode}
    E -->|Bridge and node 1| F[Route ring buffer]
    E -->|SD or TCP| G[Log ring buffer]
    E -->|Bridge and node 2| H[Count only]
    F --> I[CAN routing task]
    I --> J[CAN node 2 transmit]
    G --> K{Mode consumer}
    K -->|SD| L[SD writer task]
    K -->|TCP| M[TCP sender task]
```

Every received frame is copied into `log_frame_t`, which contains the timestamp, source node ID, CAN identifier, DLC, and up to 64 data bytes.

## Safe CAN Transmission and Back-pressure

The ESP-IDF TWAI driver may defer formatting and transmitting a queued frame until a later ISR. Application stack memory therefore cannot be used as the payload storage for a queued transmit.

`twai_manager` copies each submitted frame and payload into a per-node software
queue with internal-RAM control structures and PSRAM payload storage. A per-node
task submits one frame to the ESP-IDF driver from its internal stack and retains
its payload until transmission completes before submitting the next. This avoids
the ESP-IDF 6.0.2 driver queue race without changing the native driver.
Reconfiguration discards queued frames, with a warning; the queue depth cannot
be changed at runtime.

When the software queue is full, `twai_mgr_async_transmit()` returns
`ESP_ERR_TIMEOUT` and increments `tx_queue_full_count`. The CAN health task
reports queue-full events and unsuccessful transmissions. A successful submit
means the frame was queued, not that it was transmitted or acknowledged.

```mermaid
flowchart LR
    A[Producer submits frame] --> B{Software queue has space?}
    B -->|Yes| C[Copy frame and payload into queue]
    C --> D[TX task submits one frame]
    D --> E[Wait for driver completion]
    E --> F[Submit next queued frame]
    B -->|No| G[Return ESP_ERR_TIMEOUT]
    G --> H[Count queue-full event]
```

## Runtime Monitoring

`app_stats_ui` prints one diagnostic line per second:

```text
[SYSTEM] Mode: <mode> | RX: <frames> | GW Drops: <frames> | Backlog: <frames>
```

The OLED updates every 200 ms and shows the selected mode, transmit/receive counters for both CAN nodes, and either the TCP IP address or gateway drop count.

## Important Configuration

The values most likely to require board or deployment changes are in `main/app_config.h`:

- CAN node bitrates and GPIO pins.
- TCP ports.
- SD card SPI pins.
- I2C pins and device addresses.
- CAN TX queue depth.
- PSRAM log and route ring-buffer sizes.

Changing the configured TX queue depth also changes the number of queued
payloads allocated by `twai_manager` for each CAN node.
