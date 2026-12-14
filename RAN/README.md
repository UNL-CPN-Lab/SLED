# RAN implementations of SLED

| Folder | Implementation |
|---|---|
| [`OAI/`](OAI/) | OpenAirInterface-based implementation (this release): gNB and UE source with SLED sensor-level slicing, TDM scheduling in DL and UL, configurations, build scripts and the diff against upstream OAI. See [`OAI/README.md`](OAI/README.md). |
| [`OCUDU/`](OCUDU/) | OCUDU-based implementation: gNB source with SLED sensor-level slicing (credit-based DL slot ownership, deterministic UL slot ownership with the slice hint MAC CE), the diff against upstream OCUDU, the UE patches and the RF-simulation set-up of the OAI / OCUDU comparison (Fig. 7). See [`OCUDU/README.md`](OCUDU/README.md). |
