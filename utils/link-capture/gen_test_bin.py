#!/usr/bin/env python3
"""Generate a fake NMEA capture (test.bin) for exercising the integrity analysis.

Simulates a moving RTK rover at 1 Hz (GGA, RMC, VTG, GSA, GST, GSV) with valid
checksums and CRLF endings, then injects a known number of each defect that
ble_capture.analyze_nmea() classifies:

  checksum_error    checksum present but wrong
  checksum_missing  '*hh' removed
  malformed         bad header, non-printable byte, or bad checksum field
  interrupted       sentence cut short by the next '$' (lost BLE notification)
  unframed bytes    garbage between sentences
  trailing          last sentence cut by the end of the file

Usage: python gen_test_bin.py [--output test.bin] [--seconds 600] [--errors 0.02] [--seed 42]
The expected counts are printed so they can be compared with the analysis.
Standard library only.
"""

import argparse
import math
import random
from collections import Counter
from datetime import datetime, timedelta, timezone

DEFECTS = ("checksum_error", "checksum_missing", "malformed", "interrupted", "unframed")

# (GSV talker, NMEA 4.10 system ID, satellites in view). GPS comes first and alone by default.
CONSTELLATIONS = (
    ("GP", 1, (2, 5, 7, 9, 13, 15, 18, 20, 24, 29, 30)),
    ("GL", 2, (65, 66, 67, 71, 72, 73, 74, 79, 80, 81, 87, 88)),
    ("GA", 3, (1, 4, 5, 9, 11, 12, 19, 24, 25, 26, 31, 33)),
    ("GB", 4, (6, 9, 11, 12, 14, 16, 19, 20, 21, 22, 23, 27, 28, 29, 30, 32, 37)),
)


def with_checksum(body):
    value = 0
    for byte in body.encode("ascii"):
        value ^= byte
    return f"${body}*{value:02X}"


def lat_field(lat):
    hemisphere = "N" if lat >= 0 else "S"
    lat = abs(lat)
    degrees = int(lat)
    return f"{degrees:02d}{(lat - degrees) * 60:010.7f}", hemisphere


def lon_field(lon):
    hemisphere = "E" if lon >= 0 else "W"
    lon = abs(lon)
    degrees = int(lon)
    return f"{degrees:03d}{(lon - degrees) * 60:010.7f}", hemisphere


def epoch_bodies(rng, state, index):
    """Return the sentence bodies (no '$', no checksum) for one 1 Hz epoch."""
    t = state["time"]
    hhmmss = t.strftime("%H%M%S") + ".00"
    ddmmyy = t.strftime("%d%m%y")
    state["heading"] = (state["heading"] + rng.uniform(-3, 3)) % 360
    state["speed"] = max(0.0, state["speed"] + rng.uniform(-0.1, 0.1))
    heading, speed = state["heading"], state["speed"]
    state["lat"] += speed * math.cos(math.radians(heading)) / 111320
    state["lon"] += speed * math.sin(math.radians(heading)) / (111320 * math.cos(math.radians(state["lat"])))
    state["alt"] += rng.uniform(-0.02, 0.02)
    lat, ns = lat_field(state["lat"])
    lon, ew = lon_field(state["lon"])

    fix = 4 if index > 30 else (5 if index > 10 else 1)
    systems = state["systems"]
    in_view = sum(len(sats) for _, _, sats in systems)
    hdop = rng.uniform(0.6, 0.9)
    age = f"{rng.uniform(0.5, 1.5):.1f}" if fix in (4, 5) else ""
    station = "0001" if age else ""
    knots = speed * 1.943844
    mode = {4: "R", 5: "F"}.get(fix, "A")

    bodies = [
        f"GNGGA,{hhmmss},{lat},{ns},{lon},{ew},{fix},{min(in_view, 99):02d},{hdop:.2f},{state['alt']:.3f},M,47.300,M,{age},{station}",
        f"GNRMC,{hhmmss},A,{lat},{ns},{lon},{ew},{knots:.3f},{heading:.2f},{ddmmyy},,,{mode},V",
        f"GNVTG,{heading:.2f},T,,M,{knots:.3f},N,{speed * 3.6:.3f},K,{mode}",
    ]
    for _, system_id, sats in systems:  # one GSA per constellation (NMEA 4.10 system ID last)
        used = ",".join(f"{n:02d}" for n, *_ in sats[:12]) + "," * (12 - min(12, len(sats)))
        bodies.append(f"GNGSA,A,3,{used},1.20,{hdop:.2f},0.95,{system_id}")
    bodies.append(f"GNGST,{hhmmss},0.012,0.010,0.008,45.0,0.010,0.009,0.020")
    for talker, _, sats in systems:
        total = math.ceil(len(sats) / 4)
        for part in range(total):
            chunk = sats[part * 4:(part + 1) * 4]
            fields = ",".join(f"{n:02d},{el:02d},{az:03d},{max(0, min(99, snr + rng.randint(-2, 2))):02d}"
                              for n, el, az, snr in chunk)
            bodies.append(f"{talker}GSV,{total},{part + 1},{len(sats):02d},{fields},1")
    state["time"] = t + timedelta(seconds=1)
    return bodies


def corrupt(rng, sentence, defect):
    """Return the bytes that replace a valid sentence (with its CRLF) for a defect."""
    line = sentence + "\r\n"
    if defect == "checksum_error":
        good = int(sentence[-2:], 16)
        return f"{sentence[:-2]}{good ^ rng.randint(1, 255):02X}\r\n".encode("ascii")
    if defect == "checksum_missing":
        return (sentence[:-3] + "\r\n").encode("ascii")
    if defect == "malformed":
        kind = rng.choice(("header", "byte", "star"))
        if kind == "header":  # lower-case talker ID
            return ("$" + sentence[1:6].lower() + sentence[6:] + "\r\n").encode("ascii")
        if kind == "byte":  # non-printable byte inside the payload
            cut = rng.randint(8, len(sentence) - 4)
            return line[:cut].encode("ascii") + bytes([rng.choice((0x01, 0x07, 0x1B, 0xB0, 0xFF))]) + line[cut:].encode("ascii")
        return (sentence[:-3] + "*Z" + sentence[-1] + "\r\n").encode("ascii")  # non-hex checksum
    if defect == "interrupted":  # lost tail: next '$' arrives before CRLF
        return line[:rng.randint(6, len(sentence) - 2)].encode("ascii")
    if defect == "unframed":  # junk between sentences, then the sentence intact
        junk = bytes(rng.choice(b"\x00\x0d\x0a\x20ABC123\xff\x7f") for _ in range(rng.randint(1, 12)))
        return junk.replace(b"$", b"").replace(b"!", b"") + line.encode("ascii")
    raise ValueError(defect)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", default="test.bin", help="output file (default: test.bin)")
    parser.add_argument("--seconds", type=int, default=600, help="epochs at 1 Hz (default: 600)")
    parser.add_argument("--errors", type=float, default=0.02,
                        help="fraction of sentences damaged, spread over all defect types (default: 0.02)")
    parser.add_argument("--seed", type=int, default=42, help="random seed (default: 42)")
    parser.add_argument("--no-trailing", action="store_true", help="end the file on a complete sentence")
    parser.add_argument("--constellations", type=int, choices=range(1, len(CONSTELLATIONS) + 1), default=1,
                        help="1 = GPS only (~540 B/epoch), 4 = GPS+GLONASS+Galileo+BeiDou (~1.5 KB/epoch) (default: 1)")
    args = parser.parse_args()

    rng = random.Random(args.seed)
    state = {
        "time": datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc),
        "lat": 45.7640, "lon": 4.8357, "alt": 170.0, "heading": 90.0, "speed": 1.2,
        "systems": [(talker, system_id,
                     [(n, rng.randint(10, 85), rng.randint(0, 359), rng.randint(25, 50)) for n in prns])
                    for talker, system_id, prns in CONSTELLATIONS[:args.constellations]],
    }

    sentences = [with_checksum(body) for i in range(args.seconds) for body in epoch_bodies(rng, state, i)]
    counts = Counter()
    out = bytearray()
    for sentence in sentences[:-1]:
        if rng.random() < args.errors:
            defect = rng.choice(DEFECTS)
            counts[defect] += 1
            out += corrupt(rng, sentence, defect)
        else:
            counts["valid"] += 1
            out += (sentence + "\r\n").encode("ascii")
    last = sentences[-1]
    if args.no_trailing:
        counts["valid"] += 1
        out += (last + "\r\n").encode("ascii")
    else:
        counts["trailing"] += 1
        out += last[:len(last) // 2].encode("ascii")

    with open(args.output, "wb") as handle:
        handle.write(out)
    complete = sum(counts[k] for k in ("valid", "checksum_error", "checksum_missing", "malformed", "unframed"))
    print(f"Wrote {args.output}: {len(out)} B, {len(sentences)} sentences")
    print(f"Expected: {complete} complete, {counts['valid'] + counts['unframed']} valid, "
          f"{counts['checksum_error']} checksum mismatch, {counts['checksum_missing']} no checksum, "
          f"{counts['malformed']} malformed, {counts['interrupted']} interrupted, "
          f"{counts['trailing']} trailing, {counts['unframed']} with unframed junk before them")


if __name__ == "__main__":
    main()
