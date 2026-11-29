# BLE NMEA capture

Capture the raw stream of a BLE GNSS receiver (for example over the Nordic UART service) and measure how cleanly the NMEA sentences arrive.

- **`ble_capture.py`** connects to a BLE device, subscribes to a notification channel, and records everything it receives.
- **`capture_viewer.html`** opens the resulting JSON summary as a report.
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
- [Bleak](https://github.com/hbldh/bleak): `python -m pip install bleak`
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
