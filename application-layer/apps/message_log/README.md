# Message Log (mMTC-MSG)

Small, delay-tolerant messages from many low-power sensors, gathered by the robot and relayed in batches.

| part | file | what it does |
|---|---|---|
| client (UE) | `client.py` | sends the files in `data/` in name order (looping), each cut into 1,400 B chunks with the same 14 B header Video Analytics uses, paced to `MESSAGE_RATE_MBPS` on the `MESSAGE_TUNNEL` slice; rebuilds the echoes and times each batch |
| server (core) | `server.py` | rebuilds each batch from its chunks, writes one CSV line per batch (`MESSAGE_SERVER_LOG`), and echoes it back down the same slice when `MESSAGE_ECHO` is on |
| data | `data/` | 200 message batches of 65,000 B (47 chunks each), as the paper's runs sent them, random bytes written by `python3 ../../common/make_pools.py` (not in git; only the size matters) |

Both files are thin: the sending, pacing, rebuilding and echo are `../../common/payload_stream.py`, shared with the
other payload app. Defaults: SD5, oaitun_ue1p5, 5 Mbit/s (paper Table II, 7-slice run). Add `"message_log"` to `APPS` in
`../../config.py` to run it with the others; `../../common/probe.py` checks its server first.

Results: `rm_message_log.json` (and a `SUMMARY` line) and `rm_message_log.csv` (one row per batch: id, send time, bytes,
chunks, round-trip time) from the client; the server prints its own `SUMMARY` (rebuilt, incomplete, delivery
ratio, received and echoed Mbit/s) when the stream goes quiet or on `docker stop`. A batch counts as delivered only
if every chunk arrives (raw UDP, no retransmission). The round-trip time runs from the first chunk sent to the last
echo chunk back, so it includes the batch's own sending time at the configured rate (65,000 B at 7.5 Mbit/s is
about 69 ms).

In the paper's runs this stream used the paper-era Video Analytics sender pointed at the payload pool, received by a
second gateway instance, `blob-srv` (`../../paper_harness/`).
