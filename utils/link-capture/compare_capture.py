#!/usr/bin/env python3
"""Compare a fed NMEA file with a BLE capture and write a Markdown report.

The source is the file sent into the board (e.g. clean.bin through feed_uart.py),
the capture is the raw .bin written by ble_capture.py. Each part of the capture
is matched back to its position in the source, which shows exactly which bytes
were lost, whether anything was altered or reordered, and how the loss is spread
inside each epoch (from one $GNGGA to the next).

Usage:
  python compare_capture.py clean.bin ble_capture_20261204_210414_190758.bin
  python compare_capture.py clean.bin capture.bin --report report.md --epoch-marker '$GPGGA'

If a .json summary with the capture's name exists next to it, its BLE figures
(duration, notifications, sizes, largest gap) are added to the report.
Standard library only.
"""

import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ble_capture import analyze_nmea  # noqa: E402  (Bleak is only imported when capturing)

MIN_MATCH = 8      # shorter pieces are counted as unmatched capture bytes
MAX_MATCH = 4096   # longest piece matched in one step
POSITION_BIN = 100  # bytes per bin in the "kept by position in epoch" profile


def align(src, cap, window):
    """Match the capture to the source, piece by piece.

    Returns (segments, unmatched): segments are (cap_offset, length, src_offset).
    Each piece is searched forward from the end of the previous one, within
    `window` bytes, so repeated NMEA text is not matched far away. If nothing is
    found there, the whole source is searched (counted later as a jump).
    """
    segments, unmatched = [], 0
    i, hint = 0, None
    while i < len(cap):
        length, offset = longest_match(src, cap, i, hint, window)
        if length < MIN_MATCH:
            unmatched += 1
            i += 1
            continue
        segments.append((i, length, offset))
        hint = offset + length
        i += length
    return segments, unmatched


GOOD_MATCH = 32    # a candidate that matches this far is taken without looking further
MAX_CANDIDATES = 64


def extend(src, cap, offset, i):
    """Length of the common run of src[offset:] and cap[i:]."""
    lo, hi = 0, min(MAX_MATCH, len(cap) - i, len(src) - offset)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if src[offset:offset + mid] == cap[i:i + mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def longest_match(src, cap, i, hint, window):
    """Find where cap[i:] continues in the source.

    Candidates are taken nearest first. NMEA repeats a lot of text, so the
    longest match is not always the right one; the nearest candidate that runs
    on for GOOD_MATCH bytes (or to the end of the capture) wins.
    """
    key = cap[i:i + MIN_MATCH]
    if len(key) < MIN_MATCH:
        return 0, -1

    def search(start, stop, nearest):
        best = (0, -1)
        pos = src.find(key, start, stop)
        tried = 0
        while pos >= 0 and (not nearest or tried < MAX_CANDIDATES):
            length = extend(src, cap, pos, i)
            if nearest and (length >= GOOD_MATCH or i + length == len(cap)):
                return length, pos
            if length > best[0]:
                best = (length, pos)
            tried += 1
            pos = src.find(key, pos + 1, stop)
        return best

    if hint is not None:
        found = search(hint, hint + window, nearest=True)
        if found[0] >= MIN_MATCH:
            return found
    # No previous position (start of the capture) or lost track: longest match anywhere
    return search(0, len(src), nearest=False)


def pct(part, whole):
    return 100.0 * part / whole if whole else 0.0


def capture_summary(cap_path):
    json_path = cap_path.with_suffix(".json")
    if not json_path.exists():
        return None
    try:
        return json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def compare(src, cap, window, marker):
    segments, unmatched = align(src, cap, window)
    if not segments:
        return None
    s0 = min(o for _, _, o in segments)
    s1 = max(o + n for _, n, o in segments)
    covered = bytearray(len(src))
    for _, n, o in segments:
        covered[o:o + n] = b"\x01" * n
    kept = sum(covered[s0:s1])

    gaps, jumps_back = [], 0
    for a, b in zip(segments, segments[1:]):
        delta = b[2] - (a[2] + a[1])
        if delta < 0:
            jumps_back += 1
        elif delta > 0:
            gaps.append((a[0] + a[1], a[2] + a[1], delta))  # cap offset, src offset, size

    # Epochs fully inside the fed span
    starts = []
    pos = src.find(marker)
    while pos >= 0:
        starts.append(pos)
        pos = src.find(marker, pos + 1)
    bounds = list(zip(starts, starts[1:] + [len(src)]))
    epochs = []
    for a, b in bounds:
        if a >= s0 and b <= s1:
            part = covered[a:b]
            lost_at = next((k for k, v in enumerate(part) if not v), None)
            epochs.append({"start": a, "size": b - a, "kept": sum(part), "first_loss": lost_at})

    profile_kept, profile_total = Counter(), Counter()
    for a, b in ((e["start"], e["start"] + e["size"]) for e in epochs):
        for k in range(b - a):
            profile_total[k // POSITION_BIN] += 1
            profile_kept[k // POSITION_BIN] += covered[a + k]

    # Where the sentences sit inside a typical epoch
    layout = []
    if epochs:
        e = epochs[len(epochs) // 2]
        offset = 0
        for line in src[e["start"]:e["start"] + e["size"]].split(b"\n"):
            if line.strip():
                layout.append((offset, line[:6].decode("ascii", "replace")))
            offset += len(line) + 1

    return {"segments": segments, "unmatched": unmatched, "span": (s0, s1), "kept": kept,
            "gaps": gaps, "jumps_back": jumps_back, "epochs": epochs,
            "profile": [(k, pct(profile_kept[k], profile_total[k])) for k in sorted(profile_total)],
            "layout": layout}


def table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(out)


def whole_notification_lines(args, summary, gap_sizes, gap_count):
    """Report lines saying how many gaps could be whole notifications.

    --notify-size N tests multiples of N. Otherwise the notification sizes seen in the
    capture's JSON summary are used (sizes that are at least 1% of the notifications, so
    the full payload and the usual epoch-end tails), and a gap matches when it is a sum of
    those sizes. With no summary the old 20 B payload is assumed. A match is necessary
    for a whole-notification loss, not proof of it.
    """
    if args.notify_size == 0:
        return []
    if args.notify_size:
        sizes = [args.notify_size]
        label = f"multiples of {args.notify_size} B"
    else:
        seen = {int(k): v for k, v in (summary or {}).get("notification_sizes", {}).items()}
        total = sum(seen.values())
        sizes = sorted((s for s, c in seen.items() if s > 0 and c * 100 >= total), reverse=True)
        if not sizes:
            sizes = [20]
        label = "sums of the notification sizes seen (" + ", ".join(f"{s} B" for s in sizes) + ")"

    largest = max(gap_sizes)
    reachable = [True] + [False] * largest
    for n in range(1, largest + 1):
        reachable[n] = any(n >= s and reachable[n - s] for s in sizes)
    whole = sum(c for n, c in gap_sizes.items() if reachable[n])
    return [f"{whole:,} of {gap_count:,} gaps are {label} (whole notifications).", ""]


def render(args, src, cap, result, summary):
    s0, s1 = result["span"]
    fed = s1 - s0
    kept = result["kept"]
    lost = fed - kept
    lines = [f"# Capture comparison: {args.capture.name}", "",
             f"Generated {datetime.now():%Y-%m-%d %H:%M} by `compare_capture.py`.", "",
             f"- **Source:** `{args.source.name}` ({len(src):,} B)",
             f"- **Capture:** `{args.capture.name}` ({len(cap):,} B)", ""]

    lines += ["## Summary", "", table(["Measure", "Value"], [
        ["Source bytes covered by the capture", f"{s0:,} → {s1:,} ({fed:,} B, {pct(fed, len(src)):.1f}% of the source)"],
        ["Bytes kept", f"{kept:,} ({pct(kept, fed):.1f}%)"],
        ["Bytes lost", f"{lost:,} ({pct(lost, fed):.1f}%) in {len(result['gaps']):,} gaps"],
        ["Capture bytes not found in the source", f"{result['unmatched']:,}"],
        ["Matched pieces / jumps back", f"{len(result['segments']):,} / {result['jumps_back']:,}"],
    ]), ""]
    if result["unmatched"] == 0 and result["jumps_back"] == 0:
        lines += ["Every capture byte comes from the source, in order: bytes were only dropped, "
                  "never altered, duplicated or reordered.", ""]
    else:
        lines += ["Some capture bytes are not in the source, or pieces come back in a different "
                  "order (a looped feed, a feed that started before the capture, or altered data).", ""]

    if summary:
        nmea = summary.get("nmea", {})
        sizes = ", ".join(f"{k} B: {v:,}" for k, v in sorted(summary.get("notification_sizes", {}).items(),
                                                              key=lambda kv: -kv[1]))
        lines += ["## BLE capture (from the JSON summary)", "", table(["Measure", "Value"], [
            ["Duration / stop reason", f"{summary.get('elapsed_seconds', 0):.1f} s / {summary.get('stop_reason', '?')}"],
            ["Average rate", f"{summary.get('average_bytes_per_second', 0):,.0f} B/s"],
            ["Notifications", f"{summary.get('notifications', 0):,} ({sizes})"],
            ["Largest gap between notifications", f"{summary.get('largest_notification_gap_ms', 0):,.0f} ms"],
            ["Valid sentences", f"{nmea.get('valid', 0):,}/{nmea.get('complete', 0):,} ({nmea.get('valid_percent') or 0:.1f}%)"],
        ]), ""]

    sizes = Counter(g[2] for g in result["gaps"])
    if sizes:
        common = ", ".join(f"{size} B ×{count}" for size, count in sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0]))[:12])
        lines += ["## Gaps", "", f"Most frequent sizes: {common}. Largest: {max(sizes)} B.", ""]
        lines += whole_notification_lines(args, summary, sizes, len(result["gaps"]))
        rows = [[f"{c:,}", f"{o:,}", f"{n:,}", repr(src[o:o + min(n, 40)])[2:-1] + ("…" if n > 40 else "")]
                for c, o, n in result["gaps"][:args.max_gaps]]
        lines += [table(["Capture offset", "Source offset", "Lost (B)", "Lost bytes (start)"], rows), ""]
        if len(result["gaps"]) > args.max_gaps:
            lines += [f"Only the first {args.max_gaps} gaps are listed (`--max-gaps`).", ""]

    epochs = result["epochs"]
    if epochs:
        complete = sum(1 for e in epochs if e["first_loss"] is None)
        kept_share = [pct(e["kept"], e["size"]) for e in epochs]
        first = Counter(e["first_loss"] // 50 * 50 for e in epochs if e["first_loss"] is not None)
        lines += [f"## Epochs (split at `{args.epoch_marker}`)", "", table(["Measure", "Value"], [
            ["Whole epochs in the capture", f"{len(epochs):,}"],
            ["Epoch size", f"{min(e['size'] for e in epochs):,}–{max(e['size'] for e in epochs):,} B"],
            ["Epochs received complete", f"{complete:,} ({pct(complete, len(epochs)):.0f}%)"],
            ["Kept per epoch", f"min {min(kept_share):.0f}%, average {sum(kept_share) / len(kept_share):.0f}%, max {max(kept_share):.0f}%"],
            ["First lost byte in the epoch", ", ".join(f"{k}–{k + 49} B: {v}" for k, v in sorted(first.items())) or "none"],
        ]), ""]
        lines += ["### Kept by position in the epoch", "",
                  table(["Bytes", "Kept", ""], [[f"{k * POSITION_BIN}–{(k + 1) * POSITION_BIN - 1}", f"{v:.0f}%",
                                                  "█" * round(v / 5)] for k, v in result["profile"]]), ""]
        if result["layout"]:
            lines += ["Sentence offsets in a typical epoch: " +
                      ", ".join(f"{o} `{name}`" for o, name in result["layout"]) + ".", ""]

    sent = analyze_nmea(src[s0:s1], 1.0)["types"]
    received = analyze_nmea(cap, 1.0)
    rows = []
    for name in sorted(sent):
        s = sent[name]["received"]
        r = received["types"].get(name, {})
        rows.append([f"`{name}`", f"{s:,}", f"{r.get('received', 0):,}", f"{r.get('valid', 0):,}",
                     f"{pct(r.get('valid', 0), s):.0f}%"])
    others = {name: v for name, v in received["types"].items() if name not in sent}
    if others:
        rows.append([f"other IDs ({len(others)}, e.g. `{next(iter(sorted(others)))}`): spliced headers", "0",
                     f"{sum(v['received'] for v in others.values()):,}",
                     f"{sum(v['valid'] for v in others.values()):,}", "—"])
    lines += ["## Sentences", "", table(["Type", "Sent", "Received", "Valid", "Valid / sent"], rows), "",
              table(["Integrity (capture)", "Count"], [[k, f"{received[k]:,}"] for k in (
                  "complete", "valid", "checksum_error", "checksum_missing", "malformed",
                  "interrupted", "trailing", "unframed_bytes")]), ""]

    n = len(cap)
    rows, prev = [], s0
    for k in range(1, 11):
        end = n * k // 10
        last = [s for s in result["segments"] if s[0] < end]
        if not last:
            continue
        c, length, o = last[-1]
        here = o + min(end - c, length)
        advanced = here - prev
        delivered = n // 10
        rows.append([f"{10 * (k - 1)}–{10 * k}%", f"{advanced:,}", f"{delivered:,}",
                     f"{pct(delivered, advanced):.0f}%" if advanced > 0 else "—"])
        prev = here
    lines += ["## Along the capture", "", "Source bytes consumed for each tenth of the capture.", "",
              table(["Capture part", "Source advanced (B)", "Delivered (B)", "Kept"], rows), ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="file fed into the board (e.g. clean.bin)")
    parser.add_argument("capture", type=Path, help="raw capture written by ble_capture.py (.bin)")
    parser.add_argument("--report", type=Path, help="Markdown report path (default: <capture>_report.md)")
    parser.add_argument("--epoch-marker", default="$GNGGA", help="sentence that starts an epoch (default: $GNGGA)")
    parser.add_argument("--window", type=int, default=8192,
                        help="forward search window in source bytes (default: 8192)")
    parser.add_argument("--notify-size", type=int, default=None,
                        help="test gap sizes as multiples of this payload (default: use the notification "
                             "sizes in the capture's JSON summary, else 20; 0 = skip)")
    parser.add_argument("--max-gaps", type=int, default=50, help="gaps listed in the report (default: 50)")
    args = parser.parse_args()

    try:
        src, cap = args.source.read_bytes(), args.capture.read_bytes()
    except OSError as error:
        sys.exit(f"cannot read input: {error}")
    if not src or not cap:
        sys.exit("source and capture must not be empty")

    result = compare(src, cap, args.window, args.epoch_marker.encode("ascii"))
    if result is None:
        sys.exit("no part of the capture was found in the source: wrong source file?")
    report = render(args, src, cap, result, capture_summary(args.capture))
    path = args.report or args.capture.with_name(args.capture.stem + "_report.md")
    path.write_text(report + "\n", encoding="utf-8")

    s0, s1 = result["span"]
    print(f"Source {s0:,}-{s1:,}: kept {result['kept']:,} of {s1 - s0:,} B "
          f"({pct(result['kept'], s1 - s0):.1f}%), {len(result['gaps']):,} gaps, "
          f"{result['unmatched']:,} unmatched, {result['jumps_back']:,} jumps back")
    print(f"Report: {path}")


if __name__ == "__main__":
    main()
