"""Select a BLE device, service, and notification channel for a raw capture.

Examples:
    python ble_capture.py                      # uses ble_config.json if present
    python ble_capture.py --config other.json  # uses another config file
    python ble_capture.py --seconds 30 --output capture

Configuration file:
    With no arguments, ble_config.json next to this script is loaded if it exists;
    otherwise the interactive menus start. --config PATH loads any JSON file.
    Keys mirror the options (use underscores, e.g. name_timeout):
        {"device": "18:8B:0E:04:10:D2",
         "service": "6e400001-b5a3-f393-e0a9-e50e24dcca9e",
         "characteristic": "6e400003-b5a3-f393-e0a9-e50e24dcca9e",
         "seconds": 120, "output": "capture"}
    Allowed keys: device, service, characteristic, seconds, name_timeout,
    output. Unknown keys are rejected; command-line options override the file.
    Passing any argument skips the automatic ble_config.json (for example
    "--seconds 30" alone starts the menus with a 30 s capture).
    capture_viewer.html can rebuild this file from a capture's JSON summary
    ("Download ble_config.json" below the Capture card) to repeat that capture.

Omit --device to select from nearby devices, including unnamed devices.
Before showing the device table, each device is briefly connected to read its
Bluetooth Device Name, then disconnected. Failed probes keep the advertised or
cached name. --name-timeout controls each connection/name-read budget (default 4 s).
Services and notification channels are selected after connection. For automation,
supply --device ADDRESS --service UUID --characteristic UUID instead.

--output is a filename prefix, optionally including a directory. All output
filenames receive the same local date/time suffix and .bin, .txt, or .json
extension (for example capture_YYYYMMDD_HHMMSS_ffffff.bin).
Alongside the raw binary and JSON summary, a matching .txt file contains
complete ASCII NMEA sentences. Fragmented BLE notifications are
reassembled before export; incomplete sentences remain in the binary capture.
Sentences with incorrect checksums are retained for diagnosis.
The JSON summary records the device, service and characteristic, requested and
elapsed seconds, BLE transport statistics, and NMEA integrity only (framing,
checksum, malformation) with per-sentence-ID counts/rates; field contents are
not interpreted. Open it in capture_viewer.html for a report.

Requires Bleak in the Python environment. Capture bytes stay in memory (up to
64 MiB) until the session ends, avoiding console/disk work per notification.
"""
import argparse
import asyncio
from collections import Counter
from contextlib import suppress
from datetime import datetime
from functools import reduce
import hashlib
import json
import math
from operator import xor
from pathlib import Path
import re
import sys
import time

TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
NUS_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
DEVICE_NAME_UUID = "00002a00-0000-1000-8000-00805f9b34fb"
GENERIC_ACCESS_SERVICE_UUID = "00001800-0000-1000-8000-00805f9b34fb"
MAX_CAPTURE_BYTES = 64 * 1024 * 1024
DEFAULT_CONFIG = Path(__file__).resolve().with_name("ble_config.json")
CONFIG_KEYS = {"device", "service", "characteristic", "seconds", "name_timeout", "output"}


class SelectionCancelled(Exception):
    """The user quit a selection menu."""


async def read_selection(prompt):
    # A worker keeps the BLE event loop running during console input. Windows
    # console polling also avoids an input worker remaining blocked on Ctrl+C.
    if sys.platform != "win32" or not sys.stdin.isatty():
        return await asyncio.to_thread(input, prompt)
    import msvcrt

    print(prompt, end="", flush=True)
    characters = []
    while True:
        if not msvcrt.kbhit():
            await asyncio.sleep(0.05)
            continue
        character = msvcrt.getwch()
        if character in ("\x00", "\xe0"):
            msvcrt.getwch()  # Ignore the second byte of an extended key.
        elif character in ("\r", "\n"):
            print()
            return "".join(characters)
        elif character in ("\x03", "\x1a", "\x04"):
            raise SelectionCancelled()
        elif character == "\b":
            if characters:
                characters.pop()
                print("\b \b", end="", flush=True)
        elif character.isprintable():
            characters.append(character)
            print(character, end="", flush=True)


async def choose_index(label, count, allow_rescan=False):
    extra = ", r=rescan" if allow_rescan else ""
    while True:
        answer = (await read_selection(f"Select {label} [1-{count}{extra}, q=quit]: ")).strip().casefold()
        if answer == "q":
            raise SelectionCancelled()
        if answer == "r" and allow_rescan:
            return None
        with suppress(ValueError):
            if 1 <= int(answer) <= count:
                return int(answer) - 1
        print(f"Enter a number between 1 and {count}.", flush=True)


def client_options(timeout, use_cached_services, **extra):
    options = {"timeout": timeout, **extra}
    if sys.platform == "win32":
        options["winrt"] = {"use_cached_services": use_cached_services}
    return options


async def read_device_name(client):
    """Read the GATT Device Name, without NUL padding or surrounding whitespace."""
    value = await client.read_gatt_char(DEVICE_NAME_UUID)
    return bytes(value).decode("utf-8", errors="replace").strip("\x00 \t\r\n")


def advertises_uart(advertisement):
    return NUS_SERVICE_UUID in {uuid.casefold() for uuid in getattr(advertisement, "service_uuids", None) or []}


def find_by_uuid(items, uuid, error):
    matches = [item for item in items if item.uuid.casefold() == uuid.casefold()]
    if len(matches) != 1:
        raise RuntimeError(error + uuid)
    return matches[0]


def capture_channels(service):
    return [characteristic for characteristic in service.characteristics
            if {"notify", "indicate"}.intersection(characteristic.properties)]


async def probe_device_name(client_factory, device, timeout=4.0):
    """Read a name without pairing, subscribing, or writing application data."""
    client = None
    name = None
    status = "unavailable"
    try:
        client = client_factory(device, **client_options(
            timeout, True, services=[GENERIC_ACCESS_SERVICE_UUID], pair=False))

        async def connect_and_read():
            await client.connect()
            return await read_device_name(client)

        name = await asyncio.wait_for(connect_and_read(), timeout=timeout) or None
        status = "read" if name else "empty name"
    except asyncio.TimeoutError:
        status = "timeout"
    except Exception as error:
        status = "unavailable (" + type(error).__name__ + ")"
    finally:
        # Also disconnect after a failed/cancelled connection: the OS may have
        # opened a partial session even when connect() did not return normally.
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=2.0)
            except Exception:
                status += "; disconnect incomplete"
    return name, status


async def select_device(scanner, client_factory, name_timeout=4.0):
    while True:
        print("Scanning nearby BLE devices for 8 seconds...", flush=True)
        discovered = await scanner.discover(timeout=8.0, return_adv=True)
        devices = sorted(discovered.values(), key=lambda entry: (
            not advertises_uart(entry[1]), -entry[1].rssi, entry[0].address))
        if not devices:
            raise RuntimeError("No BLE advertisements detected; check Bluetooth and the device power")
        print(f"Reading names from {len(devices)} device(s), with {name_timeout:g} s connection/read timeout each...", flush=True)
        probes = []
        for index, (device, advertisement) in enumerate(devices, 1):
            print(f"  Probing {index}/{len(devices)}: {device.address}...", end=" ", flush=True)
            name, status = await probe_device_name(client_factory, device, timeout=name_timeout)
            probes.append((name or advertisement.local_name or device.name, status))
            print(status, flush=True)
        print("\nNearby devices (GNSS UART candidates listed first):", flush=True)
        for index, ((device, advertisement), (name, status)) in enumerate(zip(devices, probes), 1):
            uart = " [GNSS UART service]" if advertises_uart(advertisement) else ""
            print(f"  {index}. device_name={name or '(unavailable)'} | {device.address} | {advertisement.rssi} dBm{uart} | name_probe={status}")
            if advertisement.service_uuids:
                print("     Advertised services: " + ", ".join(advertisement.service_uuids))
        selected = await choose_index("device", len(devices), allow_rescan=True)
        if selected is not None:
            return devices[selected][0], False, probes[selected][0]


async def find_device(scanner, requested):
    target = requested.strip().casefold()
    candidates = {}

    def matches(device, advertisement):
        if advertises_uart(advertisement):
            candidates[device.address.casefold()] = device
        return target in (device.address.casefold(), (advertisement.local_name or "").casefold(),
                          (device.name or "").casefold())

    print("Scanning for " + requested + "...", flush=True)
    device = await scanner.find_device_by_filter(matches, timeout=10.0)
    if device is not None:
        return device, False

    is_address = re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", target)
    if not is_address and len(candidates) == 1:
        device = next(iter(candidates.values()))
        print("Name absent or different in advertisements; trying UART-service candidate "
              + device.address + " and verifying its device name.", flush=True)
        return device, True

    addresses = ", ".join(device.address for device in candidates.values())
    detail = " UART-service candidates: " + addresses + ". Select one with --device ADDRESS." if addresses else " No UART-service advertisements were detected."
    raise RuntimeError("BLE device not found by name/address: " + requested + "." + detail)


async def select_channel(client, requested_service=None, requested_characteristic=None, device_name=None):
    device_label = device_name or "(unavailable)"
    services = list(client.services)
    if not any(capture_channels(service) for service in services):
        raise RuntimeError("This device has no notification or indication channels to capture")
    print("\nAvailable GATT services:", flush=True)
    for index, service in enumerate(services, 1):
        name = "Nordic UART / GNSS" if service.uuid.casefold() == NUS_SERVICE_UUID else service.description
        print(f"  {index}. device_name={device_label} | {name} | {service.uuid} | {len(capture_channels(service))} capture channel(s)")

    if requested_service:
        service = find_by_uuid(services, requested_service, "Service UUID was not found or is ambiguous: ")
        if not capture_channels(service):
            raise RuntimeError("Selected service has no notification or indication channels")
    else:
        while not capture_channels(service := services[await choose_index("service", len(services))]):
            print("That service has no notification channels. Choose another service.", flush=True)

    channels = capture_channels(service)
    print("\nCapture channels in service " + service.uuid + ":", flush=True)
    for index, characteristic in enumerate(channels, 1):
        name = "GNSS UART TX (device -> PC)" if characteristic.uuid.casefold() == TX_CHAR_UUID else characteristic.description
        print(f"  {index}. device_name={device_label} | {name} | {characteristic.uuid} | {', '.join(characteristic.properties)}")
    if requested_characteristic:
        characteristic = find_by_uuid(channels, requested_characteristic,
                                      "Capture characteristic was not found or is ambiguous in the selected service: ")
    else:
        characteristic = channels[await choose_index("capture channel", len(channels))]
    return service, characteristic


def nmea_sentences(raw):
    """Yield complete ASCII sentences, retaining original checksum and line ending.

    Match ordinary talker/message IDs and proprietary IDs. A new '$' or '!'
    resynchronizes after a partial sentence; control/binary bytes are excluded.
    Checksum validation is deliberately left to capture analysis.
    """
    for match in re.finditer(rb"[$!][A-Z0-9]{4,},[^$!\x00-\x1f\x7f-\xff]*(?:\r\n|\r|\n)", raw):
        yield match.group(0)


def classify_sentence(body):
    """Return (sentence ID or None, outcome) for a complete sentence without line ending."""
    header = re.match(rb"[$!]([A-Z]{2}[A-Z0-9]{3}|P[A-Z0-9]{3,}),", body)
    if header is None or any(value < 32 or value > 126 for value in body):
        return None, "malformed"
    identifier = header.group(1).decode("ascii")
    payload, separator, checksum_text = body.rpartition(b"*")
    if not separator:
        return identifier, "checksum_missing"
    if body.count(b"*") != 1 or re.fullmatch(rb"[0-9A-Fa-f]{2}", checksum_text) is None:
        return identifier, "malformed"
    valid = reduce(xor, payload[1:], 0) == int(checksum_text, 16)
    return identifier, "valid" if valid else "checksum_error"


def analyze_nmea(raw, elapsed_seconds):
    """Measure NMEA framing and checksum integrity; field contents are not interpreted.

    Every '$' or '!' starts a candidate. Complete candidates (ending in CR/LF) are
    classified as valid, checksum_error, checksum_missing or malformed (bad header,
    non-printable bytes, or a malformed checksum field). Incomplete candidates are
    counted as interrupted (cut by a new '$'/'!') or trailing (cut by capture end).
    """
    counts = Counter()
    types = {}
    framed_bytes = 0
    for match in re.finditer(rb"[$!][^$!\r\n]*(?:\r\n|\r|\n|(?=[$!])|$)", raw):
        sentence = match.group(0)
        framed_bytes += len(sentence)
        if not sentence.endswith((b"\r", b"\n")):
            counts["trailing" if match.end() == len(raw) else "interrupted"] += 1
            continue
        counts["complete"] += 1
        identifier, outcome = classify_sentence(sentence.rstrip(b"\r\n"))
        counts[outcome] += 1
        if identifier is not None:
            entry = types.setdefault(identifier, {"received": 0, "valid": 0})
            entry["received"] += 1
            entry["valid"] += outcome == "valid"
    result = {key: counts[key] for key in ("complete", "valid", "checksum_error",
                                           "checksum_missing", "malformed", "interrupted", "trailing")}
    result["valid_percent"] = round(counts["valid"] * 100 / counts["complete"], 3) if counts["complete"] else None
    result["unframed_bytes"] = len(raw) - framed_bytes
    for entry in types.values():
        entry["rate_hz"] = round(entry["received"] / elapsed_seconds, 3) if elapsed_seconds > 0 else None
    result["types"] = dict(sorted(types.items()))
    return result


def print_summary(summary):
    nmea = summary["nmea"]
    percent = f"{nmea['valid_percent']:.2f}%" if nmea["valid_percent"] is not None else "N/A"
    print(f"\nCapture: {summary['bytes']} B, {summary['notifications']} notifications, "
          f"{summary['elapsed_seconds']:.1f} s ({summary['stop_reason']})")
    print(f"NMEA:    {nmea['valid']}/{nmea['complete']} complete sentences checksum-valid ({percent})")
    print(f"Errors:  {nmea['checksum_error']} checksum mismatch, {nmea['checksum_missing']} no checksum, "
          f"{nmea['malformed']} malformed, {nmea['interrupted']} interrupted, {nmea['trailing']} trailing")
    print("Types:   " + (", ".join(f"{name} {entry['valid']}/{entry['received']}"
                                   for name, entry in nmea["types"].items()) or "none"))


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("seconds must be finite and greater than zero")
    return number


def sidecar_paths(output):
    return output.with_suffix(".json"), output.with_suffix(".txt")


def timestamped_output(prefix):
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    return prefix.with_name(prefix.name + "_" + stamp + ".bin")


def config_arguments(parser, config_path):
    """Turn a JSON config into command-line arguments (validated by the parser)."""
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        parser.error(f"cannot read config {config_path}: {error}")
    if not isinstance(config, dict):
        parser.error("config must be a JSON object")
    unknown = set(config) - CONFIG_KEYS
    if unknown:
        parser.error("unknown config key(s): " + ", ".join(sorted(unknown)))
    return [item for key, value in config.items() if value is not None
            for item in ("--" + key.replace("_", "-"), str(value))]


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--device", help="BLE name or address; omit for a device selection menu")
    parser.add_argument("--service", help="Service UUID; omit for a service selection menu")
    parser.add_argument("--characteristic", help="Notification characteristic UUID; omit to select a channel")
    parser.add_argument("--seconds", type=positive_seconds, default=30.0)
    parser.add_argument("--name-timeout", type=positive_seconds, default=4.0, help="Connection/name-read timeout per discovered device in seconds (default: 4)")
    parser.add_argument("--output", type=Path, default=Path("ble_capture"), help="Filename prefix, e.g. capture or logs/capture (default: ble_capture); adds a local timestamp and .bin/.txt/.json")
    parser.add_argument("--config", type=Path, help="JSON file of option values, e.g. {\"seconds\": 120}; command-line options override it. "
                        "With no arguments at all, ble_config.json next to this script is used if it exists")
    argv = list(sys.argv[1:] if argv is None else argv)
    config_path = parser.parse_known_args(argv)[0].config
    if not argv and DEFAULT_CONFIG.is_file():
        config_path = DEFAULT_CONFIG
        print("Using " + str(DEFAULT_CONFIG), flush=True)
    if config_path is not None:
        # Config values go first, so later command-line options take precedence.
        argv = config_arguments(parser, config_path) + argv
    args = parser.parse_args(argv)
    if args.characteristic and not args.service:
        parser.error("--characteristic requires --service")
    args.output = timestamped_output(args.output.expanduser().resolve())
    if not args.output.parent.is_dir():
        parser.error("output parent directory does not exist")
    if any(path.exists() for path in (args.output, *sidecar_paths(args.output))):
        parser.error("capture, summary, or NMEA text already exists; choose another --output")
    return args


def save_capture(output, summary, raw):
    summary_path, nmea_path = sidecar_paths(output)
    with output.open("xb") as file:
        file.write(raw)
    with nmea_path.open("xb") as file:
        file.writelines(nmea_sentences(raw))
    with summary_path.open("x", encoding="utf-8") as file:
        json.dump(summary, file, indent=2)
        file.write("\n")
    print_summary(summary)
    print("Raw capture: " + str(output))
    print("NMEA text:   " + str(nmea_path))
    print("Summary:     " + str(summary_path))


class Recorder:
    """Collect notifications in memory with minimal per-notification work."""

    def __init__(self):
        self.stop = asyncio.Event()
        self.raw = bytearray()
        self.sizes = Counter()
        self.previous_rx = None
        self.largest_gap = 0.0
        self.disconnected = self.limit_reached = self.closing = False

    def on_disconnect(self, _client):
        if not self.closing:
            self.disconnected = True
            self.stop.set()

    def on_notify(self, _characteristic, payload):
        if self.closing or self.limit_reached:
            return
        if len(self.raw) + len(payload) > MAX_CAPTURE_BYTES:
            self.limit_reached = True
            self.stop.set()
            return
        now = time.perf_counter()
        if self.previous_rx is not None:
            self.largest_gap = max(self.largest_gap, now - self.previous_rx)
        self.previous_rx = now
        self.raw.extend(payload)
        self.sizes[len(payload)] += 1

    def statistics(self, elapsed):
        return {
            "elapsed_seconds": round(elapsed, 6),
            "bytes": len(self.raw),
            "notifications": sum(self.sizes.values()),
            "average_bytes_per_second": round(len(self.raw) / elapsed, 2) if elapsed else 0,
            "largest_notification_gap_ms": round(self.largest_gap * 1000, 3),
            "notification_sizes": dict(sorted(self.sizes.items())),
            "sha256": hashlib.sha256(self.raw).hexdigest(),
        }


async def verified_device_name(client, args, name, verify):
    """Read the GATT name when it is unknown or must match --device."""
    if not (verify or not name):
        return name
    try:
        name = await asyncio.wait_for(read_device_name(client), timeout=5.0)
    except Exception:
        if verify:
            raise
    if verify and name.casefold() != args.device.strip().casefold():
        raise RuntimeError("UART-service candidate reports name " + repr(name)
                           + ", not " + repr(args.device) + "; no data captured")
    return name


async def capture(args):
    # Import here so help and argument validation also work without Bleak.
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError as error:
        raise RuntimeError("Bleak is missing. Install it with: python -m pip install bleak") from error

    if args.device:
        device, verify_name = await find_device(BleakScanner, args.device)
        name = device.name
    else:
        device, verify_name, name = await select_device(BleakScanner, BleakClient, name_timeout=args.name_timeout)
    print("Found " + (name or "unnamed BLE device") + " (" + device.address + ")", flush=True)

    recorder = Recorder()
    started = None
    elapsed = 0.0
    reason = "error"
    try:
        print("Connecting and discovering services...", flush=True)
        async with BleakClient(device, disconnected_callback=recorder.on_disconnect,
                               **client_options(20.0, False)) as client:
            name = await verified_device_name(client, args, name, verify_name)
            print(f"Connected to {name or args.device or 'unnamed device'} ({device.address})", flush=True)
            service, characteristic = await select_channel(client, args.service, args.characteristic, device_name=name)
            if not client.is_connected or recorder.disconnected:
                raise RuntimeError("The BLE device disconnected during selection; run the capture again")
            started = time.perf_counter()
            try:
                print("Subscribing to " + characteristic.uuid + "...", flush=True)
                await asyncio.wait_for(client.start_notify(characteristic, recorder.on_notify), timeout=10.0)
                print(f"Capturing for {args.seconds:g} seconds; Ctrl+C saves a partial capture.", flush=True)
                try:
                    await asyncio.wait_for(recorder.stop.wait(), timeout=args.seconds)
                except asyncio.TimeoutError:
                    reason = "duration_complete"
                else:
                    reason = "capture_limit" if recorder.limit_reached else "disconnected"
            except asyncio.CancelledError:
                reason = "interrupted"
                raise
            finally:
                elapsed = time.perf_counter() - started
                recorder.closing = True
                if client.is_connected:
                    with suppress(Exception):
                        await client.stop_notify(characteristic)
    finally:
        if started is not None:
            # Save partial data even after disconnection or interruption.
            summary = {
                "device_name": name,
                "device_address": device.address,
                "service_uuid": service.uuid,
                "characteristic_uuid": characteristic.uuid,
                "stop_reason": reason,
                "requested_seconds": args.seconds,
                **recorder.statistics(elapsed),
                "nmea": analyze_nmea(recorder.raw, elapsed),
            }
            save_capture(args.output, summary, recorder.raw)

    if recorder.disconnected:
        print("Capture ended early: BLE disconnected.", file=sys.stderr)
    if recorder.limit_reached:
        print("Capture stopped at the memory limit; the file is partial.", file=sys.stderr)
    if not recorder.raw:
        print("No notifications captured. Check that the selected channel's data source is active.", file=sys.stderr)
    return 0 if reason == "duration_complete" and recorder.raw else 2


def main(argv=None):
    args = parse_args(argv)
    try:
        return asyncio.run(capture(args))
    except (SelectionCancelled, EOFError):
        print("Selection cancelled; no capture started.")
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print("Capture failed: " + type(error).__name__ + ": " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
