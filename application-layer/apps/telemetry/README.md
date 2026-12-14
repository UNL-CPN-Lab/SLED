# Telemetry (URLLC-RT)

Robot state at 50 Hz, echoed by the core so the UE measures the round trip on its own clock.

| part | file | what it does |
|---|---|---|
| client (UE) | `client.py` | builds a robot-state frame (IMU, pose, GPS, battery, motors, ...) every 20 ms, sends it on the telemetry slice (`TELEMETRY_TUNNEL`), records each echo's round-trip time and loss |
| server (core) | `server.py` | stamps its receive time on every packet and sends it straight back |
| data | simulated in `client.py` (`update_sensors`); replace with real readings for a real robot |

Settings: the `TELEMETRY_*` entries in `../../config.py`.
