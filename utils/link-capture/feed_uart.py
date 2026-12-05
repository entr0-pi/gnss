#!/usr/bin/env python3
"""Feed a NMEA capture (default: test.bin) into a serial port at varying speed.

Use a USB-UART adapter in place of the GNSS receiver: adapter TX -> board GNSS RX,
common GND. The baud rate must match the board's GNSS UART setting. The byte
pacing, not the baud rate, is what varies:

  realtime  one epoch (from one $GNGGA to the next) per second, like a receiver
  constant  fixed rate (--rate bytes/s)
  random    a new random rate in [--min-rate, --max-rate] every --change-every s
  ramp      sweeps --min-rate -> --max-rate -> --min-rate over --period s
  burst     bursts at full line speed separated by random pauses up to --max-pause s

Rates above the line limit (baud / 10 bytes/s) are capped to it.
Requires pyserial: python -m pip install pyserial
"""

import argparse
import math
import random
import sys
import time
from pathlib import Path

MODES = ("realtime", "constant", "random", "ramp", "burst")


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="\n".join(__doc__.splitlines()[2:]))
    parser.add_argument("--port", required=True, help="serial port, e.g. COM5 or /dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=115200, help="baud rate (default: 115200)")
    parser.add_argument("--file", type=Path, default=Path(__file__).with_name("test.bin"),
                        help="file to send (default: test.bin next to this script)")
    parser.add_argument("--mode", choices=MODES, default="random", help="pacing mode (default: random)")
    parser.add_argument("--rate", type=positive, default=1000, help="constant mode rate, bytes/s (default: 1000)")
    parser.add_argument("--min-rate", type=positive, default=200, help="lowest rate, bytes/s (default: 200)")
    parser.add_argument("--max-rate", type=positive, default=11520,
                        help="highest rate, bytes/s (default: 11520, capped to baud/10)")
    parser.add_argument("--change-every", type=positive, default=2.0,
                        help="random mode: seconds between rate changes (default: 2)")
    parser.add_argument("--period", type=positive, default=20.0, help="ramp mode: sweep period in s (default: 20)")
    parser.add_argument("--max-pause", type=positive, default=1.5, help="burst mode: longest pause in s (default: 1.5)")
    parser.add_argument("--speed", type=positive, default=1.0,
                        help="realtime mode: time factor, 2 = two epochs per second (default: 1)")
    parser.add_argument("--jitter", type=float, default=0.0,
                        help="realtime mode: random extra delay per epoch, up to this many s (default: 0)")
    parser.add_argument("--chunk", type=int, default=32, help="bytes per write (default: 32)")
    parser.add_argument("--loop", action="store_true", help="repeat the file until Ctrl+C")
    parser.add_argument("--seed", type=int, help="random seed for repeatable runs")
    args = parser.parse_args()
    if args.min_rate > args.max_rate:
        parser.error("--min-rate must not exceed --max-rate")
    if args.chunk < 1 or args.baud < 1:
        parser.error("--chunk and --baud must be positive")
    return args


class RateSchedule:
    """Target rate in bytes/s as a function of elapsed time."""

    def __init__(self, args, line_limit, rng):
        self.args, self.limit, self.rng = args, line_limit, rng
        self.low = min(args.min_rate, line_limit)
        self.high = min(args.max_rate, line_limit)
        self.next_change, self.current = 0.0, self.high

    def rate(self, elapsed):
        mode = self.args.mode
        if mode == "constant":
            return min(self.args.rate, self.limit)
        if mode == "random":
            if elapsed >= self.next_change:
                self.current = self.rng.uniform(self.low, self.high)
                self.next_change = elapsed + self.args.change_every
            return self.current
        if mode == "ramp":
            phase = (elapsed % self.args.period) / self.args.period
            return self.low + (self.high - self.low) * (1 - abs(2 * phase - 1))
        return self.limit  # burst: full line speed between pauses


def epochs(data):
    """Split the file into 1 Hz epochs, each starting at '$GNGGA'."""
    starts = [i for i in range(len(data)) if data.startswith(b"$GNGGA", i)] or [0]
    if starts[0] != 0:
        starts.insert(0, 0)
    return [data[a:b] for a, b in zip(starts, starts[1:] + [len(data)])]


class Feeder:
    def __init__(self, port, line_limit):
        self.port, self.line_limit = port, line_limit
        self.sent = self.window_bytes = 0
        self.start = self.window_start = time.perf_counter()

    def write(self, chunk):
        self.port.write(chunk)
        self.sent += len(chunk)
        self.window_bytes += len(chunk)
        self.report()

    def report(self, rate=None):
        now = time.perf_counter()
        if now - self.window_start >= 1.0:
            actual = self.window_bytes / (now - self.window_start)
            target = f", target {rate:7.0f} B/s" if rate is not None else ""
            print(f"{now - self.start:7.1f} s  {self.sent:9d} B sent  {actual:7.0f} B/s{target}", flush=True)
            self.window_start, self.window_bytes = now, 0

    def elapsed(self):
        return time.perf_counter() - self.start


def sleep_until(deadline):
    remaining = deadline - time.perf_counter()
    if remaining > 0:
        time.sleep(remaining)


def send_paced(feeder, data, schedule, args, rng):
    """Send data in chunks, sleeping so the throughput follows the schedule."""
    deadline = time.perf_counter()
    next_pause = feeder.elapsed() + rng.uniform(0.2, 2.0)
    for offset in range(0, len(data), args.chunk):
        chunk = data[offset:offset + args.chunk]
        rate = schedule.rate(feeder.elapsed())
        if args.mode == "burst" and feeder.elapsed() >= next_pause:
            pause = rng.uniform(0.05, args.max_pause)
            time.sleep(pause)
            deadline = time.perf_counter()
            next_pause = feeder.elapsed() + rng.uniform(0.2, 2.0)
        sleep_until(deadline)
        deadline = max(deadline, time.perf_counter() - 0.1) + len(chunk) / rate
        feeder.port.write(chunk)
        feeder.sent += len(chunk)
        feeder.window_bytes += len(chunk)
        feeder.report(rate)


def send_realtime(feeder, data, args, rng):
    """Send one epoch per (1 / speed) second, at full line speed within the epoch."""
    period = 1.0 / args.speed
    deadline = time.perf_counter()
    for epoch in epochs(data):
        sleep_until(deadline)
        for offset in range(0, len(epoch), args.chunk):
            feeder.write(epoch[offset:offset + args.chunk])
        deadline += period + (rng.uniform(0, args.jitter) if args.jitter > 0 else 0)
        if len(epoch) > period * feeder.line_limit:
            print(f"warning: epoch of {len(epoch)} B does not fit in {period:.2f} s at this baud", file=sys.stderr)


def main():
    args = parse_args()
    try:
        import serial
    except ImportError:
        sys.exit("pyserial is missing. Install it with: python -m pip install pyserial")
    try:
        data = args.file.read_bytes()
    except OSError as error:
        sys.exit(f"cannot read {args.file}: {error}")
    if not data:
        sys.exit(f"{args.file} is empty")

    rng = random.Random(args.seed)
    line_limit = args.baud / 10  # 8N1: 10 bits per byte
    schedule = RateSchedule(args, line_limit, rng)
    try:
        port = serial.Serial(args.port, args.baud, write_timeout=10)
    except serial.SerialException as error:
        sys.exit(f"cannot open {args.port}: {error}")

    print(f"Feeding {args.file.name} ({len(data)} B) to {args.port} at {args.baud} baud, "
          f"mode {args.mode}, line limit {line_limit:.0f} B/s. Ctrl+C to stop.")
    feeder = Feeder(port, line_limit)
    passes = 0
    try:
        while True:
            if args.mode == "realtime":
                send_realtime(feeder, data, args, rng)
            else:
                send_paced(feeder, data, schedule, args, rng)
            passes += 1
            if not args.loop:
                break
        port.flush()
        code = 0
    except KeyboardInterrupt:
        code = 130
    except serial.SerialException as error:
        print(f"serial error: {error}", file=sys.stderr)
        code = 1
    finally:
        port.close()
    print(f"Sent {feeder.sent} B in {feeder.elapsed():.1f} s ({passes} full pass(es)).")
    return code


if __name__ == "__main__":
    sys.exit(main())
