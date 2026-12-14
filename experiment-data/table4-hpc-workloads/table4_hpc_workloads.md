Table IV (mean over 50 trials)

| Slice | Compute location | Required | Measured | Delivered (%) | UL (Mbps) |
|---|---|---|---|---:|---:|
| eMBB-CL | Campus HPC | 60 fps | 60.3 fps | 99.9 | 18.1 |
| eMBB-IQ | LCF | 0% loss | 0% loss | 100 | 25.6 |
| URLLC-RT | Edge | <=30 ms | 29 ms | 100 | 0.4 |

Latencies quoted in Sec. V-E2 (ms, mean over trials):

- eMBB-CL composed (telemetry RTT mean + network p95 + inference p95): 80.7 = 16.5 + 20.1 + 44.1
- eMBB-CL measured application round trip: p50 149.3, p95 219.5
- eMBB-IQ capture -> server acknowledgement: p50 215.7, p95 367.5 (the text's 285 ms and 165 ms are not computable from these data)
- URLLC-RT echo RTT p95: 29.0
- eMBB-IQ recordings: 49343 sent, 49343 acknowledged, 0 lost; telemetry: 300051 sent, 1 lost
