# BLE NMEA capture

Capture the raw stream of a BLE GNSS receiver (for example over the Nordic UART service) and measure how cleanly the NMEA sentences arrive.

- **`ble_capture.py`** connects to a BLE device, subscribes to a notification channel, and records everything it receives.
- **`capture_viewer.html`** opens the resulting JSON summary as a report.
- **`gen_test_bin.py`** writes a fake capture, `test.bin`, with known errors for testing the analysis without a receiver (see [Test capture](#test-capture-gen_test_binpy)).
- **`feed_uart.py`** plays a capture into the board's GNSS UART through a USB-UART adapter, at varying speed (see [Feeding the board over UART](#feeding-the-board-over-uart-feed_uartpy)).
- **`compare_capture.py`** compares a capture with the file that was fed and writes a Markdown report of what was lost and where (see [Comparing a capture](#comparing-a-capture-with-the-fed-file-compare_capturepy)).
- **`ntrip_capture.py`** records RTCM corrections from any NTRIP caster (see [NTRIP capture](#ntrip-capture-ntrip_capturepy)).

The analysis checks **integrity only**: framing, checksums and malformed sentences, plus counts per sentence type. It does **not** interpret sentence contents (fix quality, position, satellites, DOP…), because these depend too much on the GNSS receiver's firmware.

## Contents

- [Overview: two data flows](#overview-two-data-flows)
- **BLE capture: NMEA from the receiver**
  - [Requirements](#requirements)
  - [Quick start](#quick-start)
  - [Command-line options](#command-line-options): [Device selection](#device-selection)
  - [Configuration file](#configuration-file)
  - [Output files](#output-files): [JSON summary](#json-summary), [NMEA integrity](#nmea-integrity-nmea), [Console output](#console-output)
  - [Viewer](#viewer-capture_viewerhtml): [Download ble_config.json](#download-ble_configjson)
  - [Exit codes](#exit-codes)
  - [Test capture](#test-capture-gen_test_binpy)
  - [Feeding the board over UART](#feeding-the-board-over-uart-feed_uartpy)
  - [Comparing a capture with the fed file](#comparing-a-capture-with-the-fed-file-compare_capturepy)
- **NTRIP capture: RTCM from a caster**
  - [NTRIP capture](#ntrip-capture-ntrip_capturepy)
  - [Options](#options)
  - [Which mountpoint?](#which-mountpoint)
  - [Configuration file](#configuration-file-1)
  - [Errors and reconnection](#errors-and-reconnection)
- [References](#references)

## Overview: two data flows

An RTK setup moves two different kinds of data in opposite directions. The tools capture each one separately:

- **RTCM corrections, from the network to the receiver.** A reference station measures GNSS errors at a known position. An NTRIP caster spreads these measurements over the internet as binary RTCM 3 messages. `ntrip_capture.py` records this stream as it leaves the caster.
- **NMEA output, from the receiver to the user.** The receiver computes its position, using the corrections when it gets them, and reports it as ASCII NMEA sentences. Over Bluetooth Low Energy these arrive as notifications, often on the Nordic UART TX characteristic. `ble_capture.py` records this stream and checks its integrity.

```text
  INTERNET                                     ROVER SIDE

+--------------------------+
| Reference station        |
| (base / CORS / VRS net)  |
+------------+-------------+
             | RTCM 3
             v
+--------------------------+  RTCM for RTK    +--------------------------+
| NTRIP caster             |. . . . . . . . .>| GNSS receiver (rover)    |
| (RTK2go, network, ...)   | (phone app/radio:|                          |
+--------------------------+  not these tools)+------------+-------------+
     |              ^                                      |
     | RTCM 3       : GGA position                         | NMEA 0183
     | TCP/HTTP(S)  : (VRS only)                           | BLE notifications
     | NTRIP 1 / 2  :                                      | (UART TX)
     v              :                                      v
=====|==============:======== THIS COMPUTER ===============|=================
     |              :                                      |
+----+--------------+------+                  +------------+-------------+
| ntrip_capture.py         |                  | ble_capture.py           |
+------------+-------------+                  +------------+-------------+
             |                                             |
             v                                             v
+--------------------------+                  +--------------------------+
| MOUNTPOINT.rtcm3         |                  | .bin   raw bytes         |
| raw RTCM (appended)      |                  | .txt   NMEA sentences    |
+--------------------------+                  | .json  integrity summary |
                                              +------------+-------------+
                                                           |
                                                           v
                                              +--------------------------+
                                              | capture_viewer.html      |
                                              | integrity report         |
                                              +--------------------------+

  ---->  data captured by the tools      . . .>  not handled by these tools
```

The dotted RTCM link is how a rover normally gets corrections in the field, through a phone app, a radio link or the receiver's own NTRIP client. These tools don't forward anything. Each one is a passive recorder for one side of the system, so you can check the two links separately:

- **Is the caster delivering corrections?** Use `ntrip_capture.py`.
- **Is the receiver's BLE output arriving intact?** Use `ble_capture.py` and the viewer.

| | BLE capture (`ble_capture.py`) | NTRIP capture (`ntrip_capture.py`) |
|---|---|---|
| **Data** | NMEA 0183: ASCII sentences such as `$GNGGA,…*hh` | RTCM 3: binary frames (`0xD3` preamble, CRC-24Q) |
| **Direction** | GNSS receiver → computer | Caster → computer (GGA position sent back when needed) |
| **Source** | A BLE device nearby (Bluetooth adapter required) | An internet server (host, port, mountpoint, credentials) |
| **Transport** | GATT notifications, often split into 20-byte pieces | TCP, NTRIP 1 (`ICY 200 OK`) or NTRIP 2 (HTTP/1.1, chunked), optional TLS |
| **Content** | Receiver output: position, satellites, status | Reference station observations and coordinates used for corrections |
| **Run length** | Fixed duration (`--seconds`), or Ctrl+C | Until Ctrl+C, reconnecting automatically |
| **Output** | `.bin` + `.txt` + `.json`, with a new timestamp per run | `<mountpoint>.rtcm3`, appended to |
| **Analysis** | Framing, checksum, malformed sentences, counts per type, shown in `capture_viewer.html` | None: raw bytes for RTKLIB, u-center or another RTCM tool |
| **Config file** | `ble_config.json` | `ntrip_config.json` |
| **Needs** | Python 3.9+, Bleak | Python 3.9+ only (standard library) |

## Requirements

- Python 3.9+
- [Bleak](https://github.com/hbldh/bleak): `python -m pip install bleak` (for `ble_capture.py`)
- [pyserial](https://pypi.org/project/pyserial/): `python -m pip install pyserial` (only for `feed_uart.py`)
- `gen_test_bin.py` and `compare_capture.py` need only the standard library.
- A modern browser for the viewer. It works offline and makes no network requests.

## Quick start

```
python ble_capture.py
```

- If `ble_config.json` exists next to the script, its settings are used and the capture starts straight away.
- Otherwise the script scans for nearby devices and lets you pick the device, service and notification channel from menus. Type `q` or press Ctrl+C to quit a menu.

Press Ctrl+C during a capture to stop it early. The data received so far is still saved.

## Command-line options

| Option | Default | Description |
|---|---|---|
| `--device NAME_OR_ADDRESS` | menu | BLE name or address. Omit to choose from a scan. |
| `--service UUID` | menu | GATT service UUID. |
| `--characteristic UUID` | menu | Notification/indication characteristic UUID. Requires `--service`. |
| `--seconds N` | 30 | Capture duration in seconds. |
| `--name-timeout N` | 4 | Time allowed per device when reading its name during the scan, in seconds. |
| `--output PREFIX` | `ble_capture` | Output filename prefix. It can include a folder, e.g. `logs/capture`. |
| `--config PATH` | — | Load option values from a JSON file. |

Example, fully automated:

```
python ble_capture.py --device 18:8B:0E:04:10:D2 --service 6e400001-b5a3-f393-e0a9-e50e24dcca9e --characteristic 6e400003-b5a3-f393-e0a9-e50e24dcca9e --seconds 120 --output capture
```

### Device selection

During the scan, each device is briefly connected to read its Bluetooth Device Name, then disconnected. Devices advertising the UART service are listed first. If a name can't be read, the advertised or cached name is shown instead.

With `--device NAME`, a device that doesn't advertise its name can still be found. If exactly one device advertises the UART service, the script connects to it and checks its reported name matches before capturing.

## Configuration file

`ble_config.json` holds the same options as the command line. The keys are the option names with underscores (`name_timeout`):

```json
{
  "device": "18:8B:0E:04:10:D2",
  "service": "6e400001-b5a3-f393-e0a9-e50e24dcca9e",
  "characteristic": "6e400003-b5a3-f393-e0a9-e50e24dcca9e",
  "seconds": 120,
  "output": "capture"
}
```

- **Allowed keys:** `device`, `service`, `characteristic`, `seconds`, `name_timeout`, `output`. Unknown keys are rejected.
- **No arguments:** `python ble_capture.py` loads the `ble_config.json` next to the script, if it exists.
- **Another file:** `python ble_capture.py --config other.json`.
- **Overrides:** command-line options win over the file. `--config ble_config.json --seconds 10` captures for 10 s.
- **Skipping the default file:** passing any argument without `--config` ignores `ble_config.json`. For example, `--seconds 30` alone starts the menus for a 30 s capture.

To start one, copy the template and replace the placeholder address `AA:BB:CC:DD:EE:FF` with your device's address. The service and characteristic in the template are the standard Nordic UART ones.

```
copy ble_config.json.example ble_config.json
```

The viewer can also generate this file from any capture summary (see below).

## Output files

Each run writes three files that share one timestamp, for example `capture_20261129_105808_530392.*`:

| File | Content |
|---|---|
| `.bin` | Every byte received, exactly as received. |
| `.txt` | Complete ASCII NMEA sentences, with fragmented notifications reassembled. Sentences with bad checksums are kept for diagnosis. |
| `.json` | Summary: capture details, BLE transport statistics and NMEA integrity. |

The capture is kept in memory (up to 64 MiB) and written to disk when it ends. The `.bin` file is written even if the capture stopped early.

### JSON summary

| Field | Meaning |
|---|---|
| `device_name`, `device_address`, `service_uuid`, `characteristic_uuid` | What was captured. |
| `stop_reason` | How it ended: `duration_complete`, `interrupted`, `disconnected`, `capture_limit` or `error`. |
| `requested_seconds`, `elapsed_seconds` | Requested and actual duration. |
| `bytes`, `notifications`, `average_bytes_per_second` | Volume of data. |
| `largest_notification_gap_ms` | Longest pause between two BLE notifications. |
| `notification_sizes` | Number of notifications of each size, in bytes. |
| `sha256` | Hash of the `.bin` file. |
| `nmea` | Integrity analysis, described below. |

### NMEA integrity (`nmea`)

Every `$` or `!` starts a candidate sentence. A **complete** candidate ends with CR and/or LF, and falls into exactly one category:

| Field | Meaning |
|---|---|
| `valid` | Checksum present and correct. |
| `checksum_error` | Checksum present but wrong. |
| `checksum_missing` | No `*hh` checksum. |
| `malformed` | Invalid header, non-printable bytes, or a malformed checksum field. |

So `complete` = `valid` + `checksum_error` + `checksum_missing` + `malformed`, and `valid_percent` = `valid` / `complete`.

Incomplete candidates are counted separately:

| Field | Meaning |
|---|---|
| `interrupted` | Cut off by the next `$` or `!` before its line ending, usually because data was lost in between. |
| `trailing` | Cut off by the end of the capture. This is normal, not an error. |
| `unframed_bytes` | Bytes outside any candidate sentence. |

`types` gives counts for each sentence ID (e.g. `GNGGA`, `GPGSV`, or proprietary `P…`), for sentences with a well-formed header:

```json
"GNRMC": { "received": 10, "valid": 7, "rate_hz": 0.997 }
```

`rate_hz` is the average number received per second over the capture.

A checksum-valid sentence was received intact. A clean result doesn't prove nothing was lost: a sentence that never arrived at all can't be detected without a reference stream.

### Console output

At the end of a capture the script prints a short summary:

```
Capture: 11271 B, 567 notifications, 10.0 s (duration_complete)
NMEA:    156/173 complete sentences checksum-valid (90.17%)
Errors:  16 checksum mismatch, 0 no checksum, 1 malformed, 3 interrupted, 1 trailing
Types:   GAGSV 22/22, GBGSV 29/35, GLGSV 14/16, GNGGA 10/10, ...
```

## Viewer (`capture_viewer.html`)

Open the file in a browser, then drop a capture `.json` onto the page or click **Open JSON**. Everything happens locally; no data leaves the computer.

The report shows:

- **Source file used:** the name of the loaded summary.
- **Headline numbers:** checksum-valid %, damaged sentences, captured data, and duration with stop reason.
- **Integrity:** a bar and table of valid, mismatch, missing, malformed and interrupted sentences, plus trailing fragments and unframed bytes.
- **Message types:** received, valid, valid % and rate for each sentence ID. Types below 100% valid are highlighted.
- **Capture:** device, address, characteristic, throughput, largest notification gap, SHA-256.
- **Download ble_config.json:** saves a configuration that repeats this capture.

Summaries from older versions of the script (with `nmea_quality` instead of `nmea`) also open; their receiver statistics are ignored.

### Download ble_config.json

The button below the Capture card rebuilds `ble_config.json` from the loaded summary:

| Key | Taken from |
|---|---|
| `device` | `device_address` |
| `service` | `service_uuid` |
| `characteristic` | `characteristic_uuid` |
| `seconds` | `requested_seconds`. Older summaries don't record it, so the actual duration is used, rounded to whole seconds. |
| `output` | The summary's filename without its timestamp, e.g. `capture_20261129_105808_530392.json` gives `capture`. |

Save it next to `ble_capture.py` and run `python ble_capture.py`, or run `python ble_capture.py --config path/to/ble_config.json`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Capture completed with data, or a selection menu was cancelled. |
| 1 | Error (device not found, connection failure, …). |
| 2 | Capture ended early (disconnected or memory limit) or received no data. Files are still written. |
| 130 | Interrupted with Ctrl+C. If the capture had started, its files are still written. |

## Test capture (`gen_test_bin.py`)

Writes a fake raw capture so the integrity analysis can be tested without a BLE receiver. It needs only the Python standard library.

```
python gen_test_bin.py                       # writes test.bin
python gen_test_bin.py --seconds 3600 --errors 0.05 --output long.bin
python gen_test_bin.py --errors 0 --no-trailing --constellations 4 --output clean.bin   # error-free, ~1.5 KB per epoch
```

The file simulates a moving RTK rover at 1 Hz. With the default `--constellations 1`, each second holds `GNGGA`, `GNRMC`, `GNVTG`, `GNGSA`, `GNGST` and three `GPGSV` sentences (about 540 B). With `--constellations 4`, it adds GLONASS, Galileo and BeiDou (about 1.5 KB per second). All sentences have correct checksums and CRLF endings. The `GGA` fix quality goes from standalone to RTK Float after 10 s, then to RTK Fixed after 30 s.

A share of the sentences is then damaged, covering each category of the [NMEA integrity](#nmea-integrity-nmea) analysis:

| Defect | How it is made |
|---|---|
| `checksum_error` | The `*hh` value is changed. |
| `checksum_missing` | The `*hh` checksum is removed. |
| `malformed` | Lower-case talker ID, a control or non-ASCII byte inside the sentence, or a non-hex checksum such as `*Z5`. |
| `interrupted` | The sentence is cut before its line ending, so the next `$` arrives early, as when a BLE notification is lost. |
| `unframed_bytes` | Junk bytes are inserted before an otherwise intact sentence. |
| `trailing` | The last sentence is cut in half by the end of the file. |

| Option | Default | Description |
|---|---|---|
| `--output PATH` | `test.bin` | Output file. |
| `--seconds N` | 600 | Number of 1 Hz epochs (8 sentences each). |
| `--errors F` | 0.02 | Fraction of sentences damaged, spread at random over the defect types. |
| `--seed N` | 42 | Random seed. The same seed gives the same file. |
| `--no-trailing` | off | End the file on a complete sentence. |
| `--constellations N` | 1 | 1 = GPS only (~540 B per epoch). 2–4 add GLONASS, Galileo and BeiDou, each with its own `GNGSA` (system ID 2–4) and `GLGSV` / `GAGSV` / `GBGSV` lines. 4 gives ~1.5 KB per epoch, like a multi-constellation receiver at 1 Hz. |

The script prints the counts it expects the analysis to report:

```
Wrote test.bin: 323229 B, 4800 sentences
Expected: 4778 complete, 4708 valid, 17 checksum mismatch, 21 no checksum, 32 malformed, 21 interrupted, 1 trailing, 17 with unframed junk before them
```

To compare, run the analysis of `ble_capture.py` on the file (Bleak isn't needed for this):

```
python -c "import ble_capture as b; r = b.analyze_nmea(open('test.bin', 'rb').read(), 600); r.pop('types'); print(r)"
```

Sentences with junk before them still count as `valid`. The junk shows up in `unframed_bytes`. Pass the same duration as `--seconds` so that `rate_hz` in `types` is correct.

## Feeding the board over UART (`feed_uart.py`)

Sends `test.bin`, or any raw capture, to a serial port in place of the GNSS receiver. Use it to test how the firmware relays NMEA over BLE, and `ble_capture.py` to record what comes out.

> **Known limitation (current firmware):** the firmware discards a BLE notification that the stack refuses, and does not resend it. With a burst of about 1.5 KB per second (a multi-constellation receiver at 1 Hz), only about the first 300 bytes of each second reach the phone or PC. Expect checksum errors, malformed sentences and interrupted sentences in the capture. See [ble-loss-report_2026-12-04.html](ble-loss-report_2026-12-04.html) for the measurements and the proposed fix.

Wiring: USB-UART adapter TX to the board's GNSS RX pin, and a common GND. Use 3.3 V logic levels. `--baud` must match the board's GNSS UART baud rate.

Requires pyserial: `python -m pip install pyserial`.

```
python feed_uart.py --port COM5                                  # random speed, 115200 baud
python feed_uart.py --port COM5 --mode realtime                  # one epoch per second, like a receiver
python feed_uart.py --port /dev/ttyUSB0 --mode ramp --min-rate 500 --period 30 --loop
```

The baud rate stays fixed. Only the throughput varies, by pausing between writes:

| Mode | Pacing |
|---|---|
| `realtime` | One epoch (from one `$GNGGA` to the next) per second, sent at full line speed. `--speed 2` sends two per second; `--jitter S` adds a random delay of up to S seconds per epoch. |
| `constant` | A fixed `--rate` in bytes/s. |
| `random` (default) | A new random rate between `--min-rate` and `--max-rate` every `--change-every` seconds. |
| `ramp` | Sweeps from `--min-rate` to `--max-rate` and back over `--period` seconds. |
| `burst` | Bursts at full line speed, separated by random pauses of up to `--max-pause` seconds. |

| Option | Default | Description |
|---|---|---|
| `--port PORT` | required | Serial port, e.g. `COM5` or `/dev/ttyUSB0`. |
| `--baud N` | 115200 | Baud rate. The line limit is baud / 10 bytes/s (8N1). Higher rates are capped to it. |
| `--file PATH` | `test.bin` | File to send. |
| `--mode MODE` | `random` | Pacing mode, see above. |
| `--rate`, `--min-rate`, `--max-rate` | 1000, 200, 11520 | Rates in bytes/s. |
| `--change-every S` | 2 | `random`: seconds between rate changes. |
| `--period S` | 20 | `ramp`: length of one sweep. |
| `--max-pause S` | 1.5 | `burst`: longest pause. |
| `--speed F`, `--jitter S` | 1, 0 | `realtime`: time factor and random extra delay. |
| `--chunk N` | 32 | Bytes per write. |
| `--loop` | off | Repeat the file until Ctrl+C. |
| `--seed N` | — | Random seed for repeatable runs. |

The script prints the bytes sent and the measured rate every second. Measured loss depends on how the bytes arrive: the same volume spread evenly (`constant`) lost under 1%, while the same volume in one burst per second (`realtime`) lost about half with the current firmware. Compare the BLE capture with the fed file using [compare_capture.py](#comparing-a-capture-with-the-fed-file-compare_capturepy).

## Comparing a capture with the fed file (`compare_capture.py`)

Matches each part of a BLE capture back to its position in the file fed by `feed_uart.py`. This shows exactly which bytes were lost, and whether anything was altered or reordered. It needs only the Python standard library and reuses the NMEA analysis of `ble_capture.py`.

```
python compare_capture.py clean.bin ble_capture_20261204_210414_190758.bin
python compare_capture.py clean.bin capture.bin --report results/run4.md
```

The report is written to `<capture>_report.md` unless `--report` is given. If the capture's `.json` summary sits next to it, its BLE figures are included. Sections:

| Section | Content |
|---|---|
| Summary | Part of the source covered, bytes kept and lost, capture bytes not found in the source, jumps back |
| BLE capture | Duration, rate, notification sizes, largest gap and valid sentences, from the JSON summary |
| Gaps | Most frequent gap sizes, how many are whole notifications (`--notify-size`), and the first gaps with their position and lost bytes |
| Epochs | Epochs received complete, share kept per epoch, where the first loss falls, share kept by position in the epoch, sentence offsets |
| Sentences | Sent, received and valid for each sentence type. IDs created by splicing are grouped. |
| Along the capture | Source bytes consumed against bytes delivered, for each tenth of the capture |

| Option | Default | Description |
|---|---|---|
| `--report PATH` | `<capture>_report.md` | Markdown output. |
| `--epoch-marker TEXT` | `$GNGGA` | Sentence that starts each epoch. |
| `--notify-size N` | from the capture | Test gap sizes as multiples of this payload. By default the notification sizes in the capture's JSON summary are used (sizes that are at least 1% of the notifications), and a gap matches when it is a sum of them; without a JSON summary, 20 is assumed. `0` skips the test. |
| `--window N` | 8192 | How far ahead in the source each piece is searched. Raise it if gaps are longer. |
| `--max-gaps N` | 50 | Gaps listed in the report. |

"Every capture byte comes from the source, in order" in the summary means bytes were only dropped. Compare a capture of a single pass through the file: with `feed_uart.py --loop`, the capture wraps back to the start of the source, which shows up as jumps back and makes the figures unreliable.

## NTRIP capture (`ntrip_capture.py`)

Receives RTCM correction data from an NTRIP caster and appends it to a file. It works with any provider: public casters such as RTK2go, national or commercial networks, or your own base station. It needs only the Python standard library.

```
python ntrip_capture.py                                   # uses ntrip_config.json if present
python ntrip_capture.py --config other_caster.json
python ntrip_capture.py --host caster.example.com --mountpoint MOUNT --user USER --password PASS
python ntrip_capture.py --host caster.example.com --sourcetable
```

Press Ctrl+C to stop. Progress is printed every 5 seconds.

### Options

| Option | Default | Description |
|---|---|---|
| `--host HOST` | required | Caster host name or IP address. |
| `--port N` | 2101 | Caster port. |
| `--mountpoint NAME` | required | Stream to receive. Not needed with `--sourcetable`. |
| `--user`, `--password` | none | Credentials for casters that require them. The password can also come from the `NTRIP_PASSWORD` environment variable, which keeps it out of the config file. |
| `--ntrip-version 1\|2` | 1 | NTRIP 1.0 (`ICY 200 OK`) or NTRIP 2.0 (HTTP/1.1 with chunked transfer encoding). |
| `--tls` | off | Connect over TLS, for casters served over HTTPS. |
| `--position LAT,LON,HEIGHT` | none | Rover position in decimal degrees and metres. It is sent as a GGA sentence, which network/VRS mountpoints need before they send corrections. |
| `--gga-interval N` | 10 | Seconds between GGA reports. |
| `--output FILE` | `<mountpoint>.rtcm3` next to the script | RTCM output file. New data is appended. |
| `--timeout N` | 15 | Socket timeout in seconds. |
| `--no-reconnect` | reconnects | Stop after the first failure. |
| `--reconnect-delay N` | 5 | Seconds before reconnecting. |
| `--max-retries N` | 0 (unlimited) | Consecutive failed attempts before giving up. A connection that keeps streaming for 30 s resets the count. |
| `--log-interval N` | 5 | Seconds between progress messages. |
| `--sourcetable` | — | Print the caster's mountpoints and exit. |
| `--config PATH` | — | Load option values from a JSON file. |

### Which mountpoint?

`--sourcetable` lists every stream on the caster: mountpoint, identifier, RTCM format, satellite systems, country, position, whether it needs GGA, and authentication type. If a mountpoint shows **needs GGA: yes**, add `--position`.

### Configuration file

`ntrip_config.json` works like `ble_config.json`:

- **No arguments:** the file next to the script is loaded automatically.
- **Another file:** use `--config` to load a different one.
- **Overrides:** command-line options win over the file.

The keys are the option names with underscores. On/off switches take `true`/`false` (`"tls": true`, `"reconnect": false`). `position` can be a list. Start from the template:

```
copy ntrip_config.json.example ntrip_config.json
```

```json
{
  "host": "caster.example.com",
  "port": 2101,
  "mountpoint": "MOUNTPOINT",
  "user": "your-user-name",
  "password": "your-password",
  "ntrip_version": 2,
  "tls": false,
  "position": [45.5, -73.6, 50.0]
}
```

Provider notes:
- **RTK2go:** use your email address as the user and `none` as the password.
- **Networks and VRS:** most need `--position`.
- **Where your provider differs:** use the port, NTRIP version and TLS setting it documents.

### Errors and reconnection

- **Stops at once:** rejected credentials (401) or an unknown mountpoint (404, or the caster answers with its sourcetable). Retrying can't fix these.
- **Reconnects:** network errors, timeouts and dropped connections, after `--reconnect-delay`.
- **Exit codes:** 0 after Ctrl+C or a sourcetable listing, 1 on a fatal error or after giving up.

## References

- [GNSS Calculators & Engineering Tools](https://gnsssimulator.com/tools/) (gnsssimulator.com): free browser-based GNSS tools that complement these scripts. They cover:
  - **Decoding the captured data:** an NMEA Parser & Checksum Validator for pasted logs, including the `.txt` file from `ble_capture.py`, and an RTCM Decoder for supported RTCM messages, such as those in the `.rtcm3` file from `ntrip_capture.py`.
  - **Analysing results:** position accuracy, skyplot and DOP, and RINEX inspection.
  - **Conversions:** time and coordinate conversion, and RF link calculations.
