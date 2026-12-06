# Test A results: where the BLE notification loss happens

Date: 2026-12-05. Context: `ble-loss-report_2026-12-04.html`, section 8, Test A.

**Update, same day:** follow-up runs (sections "Follow-up runs" and "Result of modification 3" below) located the cause and showed that modification 3 removes the loss on the iPhone. The "Implications" and "Open points" sections below are the state after Test A and are kept for the record.

## Setup

- Firmware: current code plus modification 2 (counters), `WEBUI_ENABLE=1`.
- MTU 23, so 20 B per notification.
- Feed: `clean60.bin` (89,743 B, 59.2 s), `feed_uart.py --mode realtime`. This is a quick run, not the full `clean.bin`.
- Counters were read after restarting the board and after the feed ended.
- Runs 1 and 2 are excluded: their counter readings may not have started from a restart.

## Results

| Measure | PC capture (run 4) | iPhone |
|---|---|---|
| Fed | 89,743 B | 89,743 B |
| Accepted by `notify()` (`txBytes`, 87.6 KB) | about 89,700 B | about 89,700 B |
| `notifyFails` / `notifyDropBytes` / `uart2bleDrops` | 0 / 0 / 0 | 0 / 0 / 0 |
| Received | 35,001 B (39.0%) | 34,738 B (38.7%) |
| Lost after `notify()` | about 54,700 B | about 55,000 B |

Run 3 (PC) gave the same figures: 35,034 B received, 38.8% of the source kept.

## Conclusions

1. **The Test A identity holds.** Fed − `txBytes` is about 40 B, against a counted loss of 0 (within the UI's 0.1 KB rounding).
2. **The report's hypothesis is rejected.** `notify()` never returned false, so refusals and discarded chunks do not explain the loss. The stream buffer never overflowed either.
3. **The loss is after `notify()` accepted the data.** About 61% of the accepted bytes never arrived. The result is the same on two different centrals (PC and iPhone), so the PC capture setup is unlikely to be the cause.
4. **The delivery rate is flat.** About 25–30 notifications per second arrive, against about 76 per second accepted, at 20 B each.
5. **Sentence impact.** Each sentence (33–90 B) spans 2–5 notifications, so a lost notification corrupts a sentence. In the PC runs, 75–82% of the sentences that arrived were valid.

## Implications for the modifications

- **Modification 1 (retry):** would not act, because there are no refusals.
- **Modification 2 (counters):** done. It is what ruled out refusals.
- **Modification 3 (notifications sized to the MTU):** untested candidate. If the limit is notifications per second, larger notifications deliver more bytes at the same rate.
- **Modification 4 (connection parameters):** untested candidate. Only the connection-interval request could matter here. The `BLE_FAIL_DELAY` change only applies after a refusal.

The notifications-per-second explanation is a hypothesis from one flat number. Nothing has tested it yet.

## Open points

- Why accepted notifications are lost (the board's stack queue, the connection interval, or the 20 B size) is not established.
- The MTU row showed 23 on the iPhone, but the firmware has no `onMTUChange` callback, so the row may not reflect the negotiated MTU. The board never sends more than 20 B per notification regardless, because the `out[]` buffer is 20 B.

## Follow-up runs (MTU 23, 20 B notifications)

All runs use `clean60.bin` (89,743 B), `feed_uart.py`, board on its previous build with `BLE_MTU_CFG=23`. "Kept" is the share of the fed bytes received. Only the iPhone was used unless stated. Wi-Fi/web UI was off unless stated, so the counters could not be read in these runs.

### Effect of Wi-Fi

| Feed | Wi-Fi | iPhone | PC |
|---|---|---|---|
| Even, 1.5 KB/s, 32 B writes | on | about 80% | about 80% |
| Even, 1.5 KB/s, 32 B writes | off | 100% | about 80% (several other Bluetooth devices connected to the PC) |
| 1 Hz burst (`--mode realtime`) | on | 38.7% (Test A) | 39.0% (Test A) |
| 1 Hz burst (`--mode realtime`) | off | about 33% (30 KB of 90 KB) | not run |

Wi-Fi costs about 20% on an even feed. It does not explain the burst loss.

### Burst size at the same average rate (1.5 KB/s, Wi-Fi off, iPhone)

| `--chunk` (bytes written at once) | Kept |
|---|---|
| 32 | 100% |
| 128 | 99.2% |
| 256 | 99.6% |
| 512 | 74.9% |
| about 1,500 (1 Hz burst) | about 33% |

Loss starts between 256 B and 512 B per burst, which is 13 to 26 notifications of 20 B. This matches the "about 300 B intact at the start of each burst" in the 2026-12-04 report. The average rate is the same in every row.

### Sustained rate (even feed, 32 B writes, Wi-Fi off, iPhone)

| Rate | Kept | Delivered (kept × rate) |
|---|---|---|
| 1000 B/s | 100% | 1000 B/s |
| 1500 B/s | 100% | 1500 B/s |
| 2000 B/s | 97.7% | about 1950 B/s |
| 2900 B/s | 65.8% | about 1910 B/s |
| 3500 B/s | 55% | about 1925 B/s |
| 4000 B/s | 47% | about 1880 B/s |

Delivery plateaus near 1.9 KB/s, about 95 notifications per second at 20 B. This does not reproduce the "2.9 KB/s carried with no loss" figure of the 2026-12-04 report (T3), which came from a ramp.

### Reading of the follow-up runs

- The loss has two components, and both are limits on the **number of notifications**, not on bytes: about 13 to 26 notifications queued at once, and about 95 notifications per second sustained.
- The connection interval does not look like the limit: an even feed reaches 100% at 1.5 KB/s with the default parameters.
- The PC result (80% with Wi-Fi off) is separate from the burst loss. It may come from the other Bluetooth devices connected to the PC; this was not tested.

### Code reading: why `notify()` never returned false

Not measured, from the NimBLE-Arduino 2.x source in `.pio/libdeps`. `task_ble_tx` calls `setValue(out, got)` then `notify()` with no payload. That path ends in `ble_gatts_chr_updated()`, which only sets a "modified" flag per characteristic and connection and schedules the host task (`ble_gatts.c`, around lines 2132 to 2141). The host reads the characteristic value later, when it runs. Several `setValue` calls before the host runs overwrite each other, and only the last value is sent, while every `notify()` returns true. This would explain 0 refusals with loss after acceptance, whole-notification gaps, and the dependence on burst size. It was not tested directly (for example by calling `notify(data, len)` with the payload).

## Result of modification 3 (MTU 185, notifications up to 182 B)

Applied alone: `BLE_MTU_CFG` default 185; `g_ble_mtu` starts at 23; new `onMTUChange` callback; payload size computed on each loop of `task_ble_tx`. No retry, no connection-parameter request. iPhone, Wi-Fi off, `clean60.bin`:

| Feed | Before (MTU 23) | After |
|---|---|---|
| 1 Hz burst (`--mode realtime`) | about 33% | **100%** |
| Even 4000 B/s, 32 B writes | 47% | **100%** |
| Even 6000 B/s, 32 B writes | not run | **100%** |
| 2900 B/s, 512 B writes | not run (512 B writes at 1500 B/s: 74.9%) | **100%** |

PC (`ble_capture.py`), MTU 185 requested: **99.5%** received (89,269 of 89,743 B), from `ble_capture_20261205_205442_666026_report.md`. The feed mode, Wi-Fi state and whether the other Bluetooth devices were still connected were not recorded for this run; the 60 epochs of 1,490 to 1,497 B are consistent with the 1 Hz epoch feed. With MTU 23 and Wi-Fi off the PC kept about 80% on an even 1.5 KB/s feed.

Details of the PC run:

- **Notification sizes:** 775 notifications, 717 of 120 B, 47 of 57 B and 11 of 50 B. The PC therefore negotiated an ATT MTU of about 123, not 185, which still gives 6 times the payload of MTU 23. The 57 B and 50 B notifications are the ends of epochs.
- **Loss:** 474 B in 2 gaps, 297 B and 177 B (offsets 53,518 and 75,798). Both are sums of whole notifications (297 = 120 + 120 + 57, 177 = 120 + 57), so about 5 notifications lost out of 775, even though the first version of `compare_capture.py` reported "0 of 2 gaps are multiples of 20 B" (it tested 20 B only). It now tests sums of the notification sizes in the capture's JSON summary, and reports 2 of 2.
- **Position:** both gaps fall in the last 300 B of an epoch (positions 1,200 to 1,499, the BeiDou GSV sentences); positions 0 to 1,199 were kept at 100%. 57 of 60 epochs were complete, and every sentence received was valid (1,312 of 1,312).
- **Largest gap between notifications:** 960 ms, which is the idle time between 1 Hz bursts.

A 1.5 KB second is about 9 notifications at 182 B instead of about 75 at 20 B, which is below the limit of about 13 to 26 queued. The sustained ceiling is now above the 6 KB/s tested.

## Not measured

- The **negotiated MTU on the iPhone**. The web UI was off, so the MTU shown by `onMTUChange` was not read. On the PC it is known from the capture (120 B notifications, ATT MTU about 123). For the iPhone, the results assume notifications larger than 20 B; confirm this (for example from the notification sizes in the iPhone app).
- MTU 185 with **Wi-Fi on**. At MTU 23, Wi-Fi cost about 20% on an even feed.
- The **conditions of the PC run at MTU 185** (99.5%): feed mode, Wi-Fi state, other Bluetooth devices. The PC's earlier 80% at MTU 23 therefore looks tied to the notification count, not to the PC's radio, but this was not tested separately.
- The **full `clean.bin`** (600 s); all runs used the 60 s file. The 512 B writes at 1500 B/s were not repeated at MTU 185.
- The ceiling above 6 KB/s (the UART line limit is about 11.5 KB/s at 115200 baud).
- The effect of the larger low-rate threshold: with 182 B payloads, a chunk under about 91 B is followed by a 100 ms delay (`BLE_LOW_RATE_DELAY_MS`) instead of a 1-tick one.

## Status of the modifications

| # | Modification | Status |
|---|---|---|
| 1 | Retry a refused notification | Not applied. No refusals were seen, so it would not act. |
| 2 | Counters (`notifyFails`, `notifyDropBytes`) | Applied. |
| 3 | Notifications sized to the negotiated MTU | Applied. 100% on the iPhone in the four runs above. |
| 4 | Connection parameters, `BLE_FAIL_DELAY` | Not applied in the repository. Not needed for the iPhone results above. |

## Next step

1. Read the negotiated MTU and confirm it is above 23.
2. Repeat `--mode realtime` on the iPhone with the full `clean.bin`, then with Wi-Fi on.
3. Explain the PC's remaining 0.5% (about 5 whole notifications lost in 70 s, in the last 300 B of an epoch). Check whether it repeats on a second PC run, and whether the iPhone shows any loss on the full `clean.bin`.
4. If any loss remains, test `notify(data, len)` (payload in the call) to check the coalescing described above.
