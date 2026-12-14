# common — code every app uses

Standard library only, so the clients run on the UE with a stock `python3` (3.7 or newer).

| file | what it is |
|---|---|
| `protocol.py` | every byte on the wire: the 14 B chunk header, chunking and reassembly, telemetry and reply formats |
| `metrics.py` | the counters and the SUMMARY shapes |
| `experiment_log.py` | writes each client's result files and prints its SUMMARY line |
| `probe.py` | one packet per slice before a run; any failure stops `client.sh` |
| `postprocess_metrics.py` | a run folder -> `metrics/metrics_per_app.csv`, `metrics_per_frame.csv` (`collect.sh` runs it) |
| `payload_stream.py` | the paced payload sender and the receiving/echoing server that LiDAR and Message Log share |
| `make_pools.py` | writes the LiDAR and Message Log payloads into their apps' `data/` folders (sizes in `../config.py`) |
| `docker/Dockerfile` | the server image `app-layer-server` (Python packages + YOLO weights); `server.sh` builds it once |
| `selftest/test_contract.py` | runs the real Video Analytics server against a crafted traffic pattern and checks every counter |
| `selftest/test_payload_stream.py` | runs both payload servers, the probe and both clients on loopback and checks every payload was rebuilt and echoed |
