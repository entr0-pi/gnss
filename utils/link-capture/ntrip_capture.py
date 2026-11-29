#!/usr/bin/env python3
"""Receive RTCM corrections from any NTRIP caster and append them to a file.

Examples:
    python ntrip_capture.py                                   # uses ntrip_config.json if present
    python ntrip_capture.py --config other_caster.json
    python ntrip_capture.py --host caster.example.com --mountpoint MOUNT --user USER --password PASS
    python ntrip_capture.py --host caster.example.com --sourcetable   # list mountpoints

Works with any NTRIP caster: NTRIP 1.0 ("ICY 200 OK") and NTRIP 2.0 (HTTP/1.1,
chunked transfer encoding), plain TCP or TLS (--tls). Network/VRS mountpoints
that need the rover position receive a GGA sentence built from --position
LAT,LON,HEIGHT every --gga-interval seconds.

Configuration file:
    With no arguments, ntrip_config.json next to this script is loaded if it
    exists. --config PATH loads any JSON file. Keys are the option names with
    underscores (e.g. "ntrip_version"); true/false switch flags such as "tls".
    Command-line options override the file. The password can also come from
    the NTRIP_PASSWORD environment variable instead of the file.

Output:
    RTCM bytes are appended to --output (default: <mountpoint>.rtcm3 next to
    this script). Reconnection is automatic unless --no-reconnect is given;
    rejected credentials or an unknown mountpoint stop immediately.
"""
import argparse
import base64
from datetime import datetime, timezone
from functools import reduce
import json
from operator import xor
import os
from pathlib import Path
import socket
import ssl
import sys
import time

DEFAULT_CONFIG = Path(__file__).resolve().with_name("ntrip_config.json")
USER_AGENT = "NTRIP PythonClient/2.0"  # NTRIP requires the "NTRIP " prefix.
MAX_HEADER_BYTES = 65536
STABLE_CONNECTION_S = 30.0  # A connection streaming this long resets the retry counter.


class FatalError(Exception):
    """A caster answer that retrying cannot fix (credentials, mountpoint)."""


def log(message):
    print("[NTRIP] " + message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- GGA position reports

def nmea(body):
    return f"${body}*{reduce(xor, body.encode('ascii'), 0):02X}\r\n"


def degrees_minutes(value, degree_digits):
    degrees = int(abs(value))
    minutes = round((abs(value) - degrees) * 60, 7)
    if minutes >= 60:
        degrees, minutes = degrees + 1, minutes - 60
    return f"{degrees:0{degree_digits}d}{minutes:010.7f}"


def gga_sentence(latitude, longitude, height, now=None):
    """GGA for casters that select or compute corrections from the rover position."""
    now = now or datetime.now(timezone.utc)
    return nmea(f"GPGGA,{now:%H%M%S}.00,{degrees_minutes(latitude, 2)},{'N' if latitude >= 0 else 'S'},"
                f"{degrees_minutes(longitude, 3)},{'E' if longitude >= 0 else 'W'},1,12,1.0,"
                f"{height:.3f},M,0.000,M,,")


def position(value):
    try:
        latitude, longitude, height = (float(part) for part in value.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("expected LAT,LON,HEIGHT in decimal degrees and metres")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise argparse.ArgumentTypeError("latitude must be within ±90 and longitude within ±180")
    return latitude, longitude, height


# ---------------------------------------------------------------- caster protocol

def build_request(args, mountpoint):
    version_2 = args.ntrip_version == 2
    lines = [f"GET /{mountpoint} HTTP/{'1.1' if version_2 else '1.0'}",
             f"Host: {args.host}:{args.port}" if version_2 else f"Host: {args.host}",
             "User-Agent: " + USER_AGENT, "Accept: */*"]
    if version_2:
        lines += ["Ntrip-Version: Ntrip/2.0", "Connection: close"]
        if args.position and mountpoint:
            lines.append("Ntrip-GGA: " + gga_sentence(*args.position).strip())
    if args.user is not None:
        token = base64.b64encode(f"{args.user}:{args.password or ''}".encode("utf-8")).decode("ascii")
        lines.append("Authorization: Basic " + token)
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")


def open_connection(args):
    sock = socket.create_connection((args.host, args.port), timeout=args.timeout)
    if args.tls:
        sock = ssl.create_default_context().wrap_socket(sock, server_hostname=args.host)
    return sock


def read_response(sock):
    """Return (status line, lower-case headers, first body bytes).

    NTRIP 1.0 streams start with "ICY 200 OK\\r\\n" directly followed by data;
    sourcetables and NTRIP 2.0 use HTTP-style headers ending in a blank line.
    """
    buffer = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Connection closed before the caster answered")
        buffer += chunk
        if buffer.startswith(b"ICY") and b"\r\n" in buffer:
            status, _, body = buffer.partition(b"\r\n")
            return status.decode("iso-8859-1").strip(), {}, body.removeprefix(b"\r\n")
        if b"\r\n\r\n" in buffer:
            head, _, body = buffer.partition(b"\r\n\r\n")
            status, *lines = head.decode("iso-8859-1").split("\r\n")
            headers = {key.strip().casefold(): value.strip()
                       for key, _, value in (line.partition(":") for line in lines)}
            return status.strip(), headers, body
        if len(buffer) > MAX_HEADER_BYTES:
            raise ConnectionError("No recognizable NTRIP response header")


def check_status(status, headers, expect_sourcetable=False):
    parts = status.split(None, 2)
    code = parts[1] if len(parts) > 1 else ""
    is_sourcetable = status.startswith("SOURCETABLE") or "sourcetable" in headers.get("content-type", "")
    if code == "401":
        raise FatalError(f"Credentials rejected ({status}); check --user and --password")
    if code == "404" or (is_sourcetable and not expect_sourcetable):
        raise FatalError(f"Mountpoint not available ({status}); list them with --sourcetable")
    if code != "200":
        raise ConnectionError("Request rejected: " + status)


class ChunkDecoder:
    """Incremental decoder for HTTP chunked transfer encoding (NTRIP 2.0)."""

    def __init__(self):
        self.buffer = b""
        self.remaining = 0
        self.expect_crlf = False
        self.finished = False

    def feed(self, data):
        self.buffer += data
        output = bytearray()
        while not self.finished:
            if self.remaining:
                piece = self.buffer[:self.remaining]
                output += piece
                self.buffer = self.buffer[len(piece):]
                self.remaining -= len(piece)
                if self.remaining:
                    break
                self.expect_crlf = True
            if self.expect_crlf:
                if len(self.buffer) < 2:
                    break
                self.buffer, self.expect_crlf = self.buffer[2:], False
            line, separator, rest = self.buffer.partition(b"\r\n")
            if not separator:
                break
            self.buffer = rest
            self.remaining = int(line.split(b";")[0], 16)
            self.finished = self.remaining == 0
        return bytes(output)


def body_reader(headers):
    """Return a function turning received bytes into payload bytes, and the decoder (if any)."""
    if headers.get("transfer-encoding", "").casefold() == "chunked":
        decoder = ChunkDecoder()
        return decoder.feed, decoder
    return (lambda data: data), None


# ---------------------------------------------------------------- sourcetable

def print_sourcetable(args):
    with open_connection(args) as sock:
        sock.sendall(build_request(args, ""))
        status, headers, body = read_response(sock)
        check_status(status, headers, expect_sourcetable=True)
        decode, decoder = body_reader(headers)
        table = bytearray(decode(body))
        while b"ENDSOURCETABLE" not in table and not (decoder and decoder.finished):
            chunk = sock.recv(4096)
            if not chunk:
                break
            table += decode(chunk)
    streams = [line.split(";") for line in table.decode("utf-8", "replace").splitlines() if line.startswith("STR;")]
    log(f"{len(streams)} mountpoint(s) on {args.host}:{args.port}")
    print("mountpoint | identifier | format | systems | country | lat | lon | needs GGA | auth")
    for fields in streams:
        fields += [""] * (18 - len(fields))
        print(" | ".join([fields[1], fields[2], fields[3], fields[6], fields[8], fields[9], fields[10],
                          "yes" if fields[11] == "1" else "no", fields[15]]))
    return 0


# ---------------------------------------------------------------- streaming

class Totals:
    def __init__(self):
        self.bytes = 0
        self.last_log = time.monotonic()


def receive(args, output_path, totals):
    """Stream one connection into the output file until it fails."""
    with open_connection(args) as sock, output_path.open("ab") as output:
        sock.sendall(build_request(args, args.mountpoint))
        if args.position:  # Some VRS casters only answer once they know the rover position.
            sock.sendall(gga_sentence(*args.position).encode("ascii"))
        next_gga = time.monotonic() + args.gga_interval
        status, headers, body = read_response(sock)
        log("Status: " + status)
        check_status(status, headers)
        decode, decoder = body_reader(headers)
        log(f"Writing to: {output_path}")
        log("Streaming RTCM started. Ctrl+C to stop.")
        data = body
        while True:
            if args.position and time.monotonic() >= next_gga:
                sock.sendall(gga_sentence(*args.position).encode("ascii"))
                next_gga = time.monotonic() + args.gga_interval
            payload = decode(data)
            output.write(payload)
            totals.bytes += len(payload)
            if decoder and decoder.finished:
                raise ConnectionError("Caster ended the stream")
            if time.monotonic() - totals.last_log >= args.log_interval:
                log(f"Received: {totals.bytes / 1024:.1f} KiB")
                totals.last_log = time.monotonic()
                output.flush()
            data = sock.recv(4096)
            if not data:
                raise ConnectionError("Connection closed by caster")
            yield  # Lets run() see that data keeps flowing.


def run(args):
    output_path = args.output or Path(__file__).resolve().with_name(args.mountpoint + ".rtcm3")
    totals = Totals()
    attempt = 0
    while True:
        attempt += 1
        log(f"Connecting to {args.host}:{args.port} mount={args.mountpoint} "
            f"(NTRIP {args.ntrip_version}{', TLS' if args.tls else ''}, attempt {attempt})")
        connected_at = time.monotonic()
        try:
            for _ in receive(args, output_path, totals):
                # Casters that accept and then drop at once must still count as failures.
                if time.monotonic() - connected_at >= STABLE_CONNECTION_S:
                    attempt = 0
        except KeyboardInterrupt:
            log(f"Stopped. Total received: {totals.bytes / 1024:.1f} KiB")
            return 0
        except FatalError as error:
            log("Error: " + str(error))
            return 1
        except (OSError, ValueError) as error:  # socket, TLS, timeout, connection and chunk errors
            log(f"Error: {error or type(error).__name__}")
        if not args.reconnect or (args.max_retries and attempt >= args.max_retries):
            log(f"Giving up. Total received: {totals.bytes / 1024:.1f} KiB")
            return 1
        log(f"Reconnecting in {args.reconnect_delay:g}s...")
        try:
            time.sleep(args.reconnect_delay)
        except KeyboardInterrupt:
            log(f"Stopped. Total received: {totals.bytes / 1024:.1f} KiB")
            return 0


# ---------------------------------------------------------------- arguments

def positive(value):
    number = float(value)
    if not number > 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def config_arguments(parser, config_path):
    """Turn a JSON config into command-line arguments, validated by the parser."""
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        parser.error(f"cannot read config {config_path}: {error}")  # exits
        raise
    if not isinstance(config, dict):
        parser.error("config must be a JSON object")
    actions = {action.dest: action for action in parser._actions if action.dest not in ("help", "config")}
    unknown = set(config) - set(actions)
    if unknown:
        parser.error("unknown config key(s): " + ", ".join(sorted(unknown)))
    arguments = []
    for key, value in config.items():
        action = actions[key]
        if action.nargs == 0:  # on/off switch such as --tls or --no-reconnect
            if not isinstance(value, bool):
                parser.error(f'config key "{key}" must be true or false')
            if value != action.default:
                arguments.append(action.option_strings[0])
        elif value is not None:
            if key == "position" and isinstance(value, list):
                value = ",".join(str(part) for part in value)
            arguments += [action.option_strings[0], str(value)]
    return arguments


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", help="Caster host name or IP address")
    parser.add_argument("--port", type=int, default=2101, help="Caster port (default: 2101)")
    parser.add_argument("--mountpoint", help="Mountpoint (stream) name; omit with --sourcetable")
    parser.add_argument("--user", help="User name; omit for casters without authentication")
    parser.add_argument("--password", default=os.environ.get("NTRIP_PASSWORD"),
                        help="Password (default: NTRIP_PASSWORD environment variable)")
    parser.add_argument("--ntrip-version", type=int, choices=(1, 2), default=1, help="Protocol version (default: 1)")
    parser.add_argument("--tls", action="store_true", help="Connect with TLS (HTTPS casters)")
    parser.add_argument("--position", type=position, help="Rover position LAT,LON,HEIGHT sent as GGA (VRS/network mountpoints)")
    parser.add_argument("--gga-interval", type=positive, default=10.0, help="Seconds between GGA reports (default: 10)")
    parser.add_argument("--output", type=Path, help="RTCM output file, appended to (default: <mountpoint>.rtcm3 next to this script)")
    parser.add_argument("--timeout", type=positive, default=15.0, help="Socket timeout in seconds (default: 15)")
    parser.add_argument("--no-reconnect", dest="reconnect", action="store_false", help="Stop after the first failure")
    parser.add_argument("--reconnect-delay", type=positive, default=5.0, help="Seconds before reconnecting (default: 5)")
    parser.add_argument("--max-retries", type=int, default=0, help="Consecutive failed attempts before giving up (a connection that streams "
                        f"{STABLE_CONNECTION_S:g} s resets the count); 0 = unlimited")
    parser.add_argument("--log-interval", type=positive, default=5.0, help="Seconds between progress messages (default: 5)")
    parser.add_argument("--sourcetable", action="store_true", help="Print the caster's mountpoints and exit")
    parser.add_argument("--config", type=Path, help="JSON file of option values; command-line options override it. "
                        "With no arguments at all, ntrip_config.json next to this script is used if it exists")
    argv = list(sys.argv[1:] if argv is None else argv)
    config_path = parser.parse_known_args(argv)[0].config
    if not argv and DEFAULT_CONFIG.is_file():
        config_path = DEFAULT_CONFIG
        log("Using " + str(DEFAULT_CONFIG))
    if config_path is not None:
        argv = config_arguments(parser, config_path) + argv
    args = parser.parse_args(argv)
    if not args.host:
        parser.error("--host is required (on the command line or in the config file)")
    if not args.sourcetable and not args.mountpoint:
        parser.error("--mountpoint is required; use --sourcetable to list the caster's mountpoints")
    if args.mountpoint:
        args.mountpoint = args.mountpoint.lstrip("/")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.sourcetable:
        try:
            return print_sourcetable(args)
        except (OSError, ValueError, FatalError) as error:
            log(f"Error: {error or type(error).__name__}")
            return 1
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
