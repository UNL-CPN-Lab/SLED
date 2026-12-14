# How the IQ slice works, and how much data it moves (updated 2026-10-01)

This document follows the two-slice over-the-air test: SD5 carries IQ with 90 % of the uplink and SD3 carries telemetry with 10 %.
The results of record are **pass C** (`finalpaper/S2_IQTEL_20261001/`, RESULTS.md).

## 0. What changed since the first explanation

| part | changed? | what |
|---|---|---|
| UE image `oai-nr-ue-slicing:v2.1-tdm-cap8-iq` (the capture code inside the softmodem) | **no** | Pass C and the later run C2 both ran the same image (laptop id 870172361a58). |
| How often the UE captures | it's a setting | Pass C: 1 ms every 1 s. Run C2: 1 ms every 10 ms. The options are `--iqsnap.period_ms` and `--iqsnap.frame_mod`. |
| How the laptop picks what to send | **new: `--latest`** | Latest-first: it always sends the newest complete snapshot and leaves the backlog behind (section 5). The default is still oldest-first. |
| What goes over the air | **changed 2026-10-07** | Our own frame, `IQS1` (section 4), now carrying the SigMF meta built on the UE. The UE saves each SigMF pair first; the server stores it unchanged. |

**Would re-running pass C give different results? No.** The capture code is the same. At 1 snapshot per second the link is
never busy, so latest-first and oldest-first send the same 120 snapshots in the same order. "Skipped" would be 0.
A re-run would only move the radio-dependent numbers, such as the telemetry latency and the received power, by
run-to-run noise. So pass C stands. Only a high-rate run (section 6, C2) produces new numbers.

## 1. Where the IQ comes from

```
X300 ADC -> UHD -> nr-uesoftmodem UE_thread reads one slot (0.5 ms) into rxdata
                                   -> hands the slot to RX processing (unchanged)
                                   -> iqsnap_on_slot(): memcpy of that slot into the ring  (new, ~10-40 us)
ring = /dev/shm/iqsnap/ue/iqsnap.ring (host RAM, 8 entries)  <- iq_sender.py on the laptop reads it (read-only)
```

These are the raw time-domain samples the UE demodulates: after the ADC, before the FFT. Each sample is complex
int16 (I, Q), taken at 46.08 Msps on the 40 MHz carrier at 5508.3 MHz. Capture starts only once the UE is synced to
the cell, so every snapshot is time-aligned to the gNB's frame and slot numbering.

## 2. Snapshots are always whole slots

One snapshot is 1 ms = **2 whole slots** = 2 × 23,040 samples. The code makes sure no partial slot can reach the server.
It has four layers:

1. **It starts on a slot boundary.** A capture opens only at slot `start_slot` (0) of a frame where
   `frame % frame_mod == frame_rem`. Pass C used frame_mod 2, i.e. the even frames, which are the SSB frames.
   C2 used frame_mod 1, every frame.
2. **It copies whole slots.** Each `UE_thread` iteration delivers exactly one slot, and the patch copies all of it.
   The entry is published as OK only after the last slot is in:
   ```c
   r->off += n; r->slot_i++;
   if (r->slot_i == r->nparts || (sf & IQSNAP_SF_CLIPPED)) iqs_publish(r, IQSNAP_ENTRY_OK, wall_ns);
   ```
3. **A gap aborts the capture.** On every slot the code checks that the slot number advanced by exactly 1 and that
   the sample counter advanced by exactly the slot length, with zero tolerance. If either fails, a capture in progress is
   published as `ABORTED_DISCONT` and is never sent:
   ```c
   const bool contig = r->have_prev && !in->first_after_sync && in->abs_slot == r->prev_abs + 1
                       && ticks == r->prev_ticks + (int64_t)r->prev_len;           /* zero tolerance */
   if (!contig) { ...; if (r->active) iqs_publish(r, IQSNAP_ENTRY_ABORTED_DISCONT, wall_ns); }
   ```
4. **A seqlock on every entry.** The UE sets the entry's `seq` to an odd value before writing and to an even value once the
   entry is complete. The laptop copies the entry, then checks that `seq` is unchanged and even. If the UE overwrote the
   entry during the copy, the result is "torn" and is dropped. The server also checks a CRC32 over the payload.

**Checked on the stored files:** all 120 pass-C files and all 2,187 C2 files have `status OK`, `nslots 2`,
`nsamps 46080` and exactly 184,320 bytes. None is clipped, aborted or torn.

## 3. Data size: the math

The "1.4" is **1.47 gigabits per second**, a rate. In bytes that is **184 megabytes per second**, not 1.4 GB.

| step | value |
|---|---|
| sample rate | 1536-point FFT × 30 kHz = **46.08 Msps** |
| one sample | complex int16: 2 B for I and 2 B for Q = **4 B** |
| raw stream | 46.08 M × 4 B = **184.32 MB/s** = 184.32 × 8 = **1,474.6 Mbit/s ≈ 1.47 Gbit/s** |
| per minute / per hour | 11.06 GB / 663.6 GB |
| one slot (0.5 ms) | 23,040 samples × 4 B = **92,160 B** |
| one snapshot (1 ms = 2 slots) | **184,320 B = 1.475 Mbit** |
| one snapshot on the air, measured at the UPF | **1.547 Mbit**: 4.9 % framing (JSON meta and the TCP/IP headers) |

### What the 90 % slice can carry: about 47 Mb/s

The capacity was measured with two greedy flows for 120 s at 90/10 (passes A and B):

| | SD5 IQ (90 %) | SD3 telemetry (10 %) | whole uplink |
|---|---|---|---|
| pass A | 45.50 Mb/s | 6.56 Mb/s | 52.06 Mb/s |
| pass B | **46.83 Mb/s** | 6.47 Mb/s | **53.31 Mb/s** |

The split comes out at 87-88 / 12-13, not exactly 90/10. The scheduler gives each uplink slot to one slice, and slots differ in size (the mixed slot has only 4 UL symbols), so the byte split follows the weights only approximately. Both flows were greedy TCP (iperf3, cubic).

**How much of the receiver stream fits in that slice:**

- 46.83 Mb/s ÷ 1,474.6 Mb/s = **3.2 %** of the stream, before any framing.
- With framing: 46.83 ÷ 1.547 = **about 30 snapshots per second**, i.e. about 30 ms of every 1,000 ms (3.0 %).
- Sending everything would take 1,474.6 ÷ 46.83 = **31×** the IQ slice, or 1,474.6 ÷ 53.31 = **28×** the whole
  uplink (100 % to IQ, nothing left for telemetry).

### What pass C actually sent (1 ms every 1 s)

- In 120 s the receiver produced 120 × 184.32 MB = **22.1 GB**. We sent 120 × 184,320 B = **22.1 MB**. That is
  exactly **0.1 %**: 1 ms out of every 1,000 ms.
- That costs 1.475 Mbit/s of payload, or 1.547 Mb/s on the air: **3.3 % of the IQ slice** in use.

## 4. On the air: our own frame, not SigMF

Each snapshot travels as one TCP message over PDU session 5, from tunnel 10.49.x on the UE to 10.55.0.10:9520:

```
IQS1 | meta_len (4 B) | payload_len (8 B) | CRC32 of payload (4 B) | JSON meta (~6 KB, incl. the SigMF meta) | raw payload (184,320 B)
```

- **Downlink: a signal report per recording, computed at NERSC (since 2026-10-07).** If the sender's hello asks
  (`want_reports`), the edge forwards each newly written recording to the Perlmutter worker (`hpc/iq_nersc.py`; it also
  stores the pair on `$PSCRATCH`), and relays the report as `IQR1 | length (4 B) | JSON (~3 KB)` after the ack, about one
  NERSC round trip (~60 ms) plus the upload later. The ack never waits. NERSC down: the edge computes it
  (`computed_at: edge`, with `nersc_error`). The report holds: power (dBFS and
  dBFS minus the RX gain; dBm once `DBM_AT_0DBFS_0DB_GAIN` is calibrated), clipping share and headroom, frequency offset
  (raw, and residual after the UE's `cont_fo_hz`), per-PRB SNR and occupancy, and the SNR of the cells in use. Computed
  on downlink slots only, in about 3 ms (`signal_report.py`). Both ends save it as `<pair>.report.json`; the UE also keeps
  `latest.report.json` and warns in its log when clipping. At ~6 recordings/s that is about 0.15 Mb/s of downlink.
  First look at the 2026-10-01 recordings: -34.4 dBFS, about 21 dB headroom, no clipping, 0.6-1.8 kHz offset still in
  the samples (no UE correction recorded), 6-15 % of the downlink cells in use (an idle carrier).
- The server answers `IQK1 | pub_index (8 B) | code (4 B)`. The codes are 0 written, 1 duplicate, 2 CRC error (resent up to 3 times),
  3 disk full, 4 bad meta.
- A hello exchange (`IQH1`/`IQA1`) at connect time tells the sender the last snapshot the server already holds, so a
  restart neither re-sends nor skips.
- **SigMF is made on the UE (since 2026-10-07).** The sender builds the `.sigmf-meta` (`sigmf_meta.py`) and saves the pair
  `iq_<instance>_<pub_index>.sigmf-data` (184,320 B, ci16_le: the ring bytes unchanged) plus `.sigmf-meta` (~3.2 KB) in
  `/dev/shm/iq_sigmf/ue/` (tmpfs; the newest 120 are kept). It then sends the same bytes: the meta text rides in the IQS1
  JSON as `sigmf_meta`. The **server** checks it matches the snapshot and stores the pair unchanged, so both copies are
  byte-identical. Both ends write a temporary file first and rename it, so a half-written file never appears. An older
  sender without `sigmf_meta` still works: the server builds the meta itself.
- Cost on the UE: one 184 kB copy plus ~1 ms of JSON per snapshot, in RAM. At 1 snapshot/s that is far below 1 % of a
  core. At the 10 ms capture setting (run C2, 100 snapshots/s) it is about 18 MB/s into tmpfs and a few % of one core,
  and 120 kept pairs cover only the last 1.2 s; raise `UE_SIGMF_KEEP_PAIRS` or set `UE_SIGMF_DIR = ""` for that mode.

## 5. Latest-first sending (`--latest`, new)

The default (oldest-first) sends every snapshot in order. If the UE captures faster than the slice can send, the
backlog grows, the 8-entry ring overwrites unsent entries ("lost"), and whatever does get sent is old.

Latest-first (`iq_sender.py --latest --inflight N`) works like this:

- whenever fewer than N snapshots are waiting for an ack, take the **newest complete** entry in the ring;
- leave everything older behind and count it as `skipped`, not `lost`;
- check each entry the same way as the default mode (seqlock, sanity, CRC). ABORTED, torn or corrupt entries are never sent.

```python
# abridged from Ring.consume_latest in client/iq_sender.py
for k in range(pub - 1, self.cur - 1, -1):          # newest first
    r = self._read_one(k)
    if r[0] != "ok": ...; continue                   # torn / corrupt / aborted: never sent
    # deliver this one, count the older unsent ones as skipped, cursor jumps to the newest
```

It matters only when captures outpace the link. In pass C (1 per second) every snapshot fits, so it changes nothing.
It also adds two measurements to the SUMMARY line: `age_send_ms` (from capture to the start of sending) and
`age_ack_ms` (from capture to the server's ack).

## 6. Results

### Pass C: results of record (1 ms every 1 s, 120 s, oldest-first)

| quantity | value |
|---|---|
| snapshots sent / acked / written | **120 / 120 / 120** |
| lost / torn / aborted / CRC errors / reconnects | 0 / 0 / 0 / 0 / 0 |
| data written | 22,118,400 B (120 × 184,320) |
| IQ uplink (SD5) | payload 1.475 Mbit/s; **1.547 Mb/s** measured at upf-s5 |
| telemetry uplink (SD3), 50 Hz | **0.401 Mb/s**, 0 % loss, round trip p50 38.0 ms / p95 68.1 ms |
| UE copy time inside the real-time thread | max 10.7 µs (limit 60 µs) |
| IQ content | about -34.4 dBFS; the 40 MHz DL is visible; an unexplained narrow tone near 5487 MHz, outside the channel |

### Run C2: first try at high rate, latest-first (a caveated data point, not a result)

Settings: 1 ms every 10 ms (100 captures/s, i.e. 10 % of the stream captured into the ring), `--latest --inflight 2`, 120 s.

| quantity | value |
|---|---|
| captured by the UE | 12,000 snapshots (2.2 GB through the ring) |
| sent / acked / written | 2,189 / 2,187 / 2,187 (403 MB); skipped 9,801 by design |
| lost / torn / CRC errors | 0 / 0 / 0 |
| IQ uplink while the link was up (t = 2-104 s) | **about 32.4 Mb/s** (20.5-37.8 per second), about 21 snapshots/s = 2.1 % of the stream |
| IQ uplink averaged over 120 s | 28.2 Mb/s, including the dead seconds after the link failed |
| age at send, p50 / p95 | 51 / 57 ms |
| age at ack, p50 / p95 / max | 105 / 135 / 461 ms |
| UE copy time, max | 38.5 µs (limit 60 µs) |

Three problems keep this from being a result:

- **The link failed at about 105 s.** The UE saw a garbage slice hint and an RRC Reject; the gNB logged maximum retransmissions and radio link failure.
  After that the UE would not resync. The run does not tell us whether the 100/s capture load or the reference
  clock caused this. The UE X300 reports "GPS not locked". This is not resolved.
- **The telemetry echo was 100 % lost.** Telemetry uplink did reach the core (0.374 Mb/s at upf-s3), but no echo came
  back down to the UE. In pass C the echo was 0 % lost. The cause has not been found.
- **32 Mb/s is below the 46.8 Mb/s that greedy TCP reached on the same slice.** The likely limit is `--inflight 2`:
  the sender waits for an ack before it sends a third snapshot, and one snapshot takes about 33 ms to cross the slice
  even at 46.8 Mb/s, so the link idles while each ack comes back. This has not been tested; higher `--inflight` has
  not been tried.

## 7. Where the data is now

- **UE side (laptop): deleted on 2026-10-01 at 07:13 after the experiment.** The UE container was stopped. The ring
  `/dev/shm/iqsnap/ue/iqsnap.ring` (1,581,056 B in RAM, at most 8 snapshots) and its lock file were removed, and so was
  the sender's resume file `~/.local/state/iqsnap/ue.json`. The laptop never writes IQ to disk; a search found no
  SigMF or ring files anywhere else. The empty directory `/dev/shm/iqsnap/ue` is kept because the UE compose
  bind-mounts it.
- **Server side (workstation): kept.** `/home/user/iq_runtime/sigmf/20261001/` holds 2,307 pairs (415 MB):
  - 120 from pass C (instance ce6eca8c578017e4);
  - 2,187 from C2 (instance b13fbf888cc9dcd9).
- **UE compose on the laptop:** restored to the pass-C setting (`period_ms 1000`). The C2 version is kept as
  `compose-ue-iq.yaml.bak-20261001-period10`. The stopped `ue` container was created with the C2 setting, so start
  the next run with `docker compose up` (which recreates it), not `docker start`.
