# SLED: Sensor SLicing from Edge to Datacenter

**OpenAirInterface 5G source with sensor-level slicing**

![C](https://img.shields.io/badge/C-OAI%205G%20NR-00599C?logo=c&logoColor=white)
![OAI](https://img.shields.io/badge/OAI-2026.w07-0A7BBB)
![5G NR SA](https://img.shields.io/badge/5G%20NR-SA-6f42c1)
![Open5GS](https://img.shields.io/badge/Core-Open5GS-2E8B57)
![SLED](https://img.shields.io/badge/SLED-v8.5.0-orange)
![License: Pending](https://img.shields.io/badge/License-Pending-lightgrey.svg)
![OAI: OAI-PL v1.1](https://img.shields.io/badge/OAI-OAI--PL%20v1.1-blue.svg)
![Venue](https://img.shields.io/badge/IEEE-AIoT%202026-00629B)

Reference implementation for the paper:

> Alan Subedi\*, Avhishek Biswas\*, Apala Pramanik, Amlan Balabantaray, Mikhail Titov, Santosh Pitla, Ozgur Kilic, Mehmet C. Vuran.
> *"SLED: Sensor SLicing from Edge to Datacenter."* IEEE AIoT 2026. (\*equal contribution)

This repository is the full **OpenAirInterface 5G** source tree with **SLED** (sensor-level network
slicing) built into the gNB and UE MAC. One UE can carry several sensors; each sensor gets its own
PDU session / S-NSSAI, and the MAC gives each sensor slice a configurable share of the radio
(e.g. 60/30/10) with **time-domain slot ownership**: every slot belongs to exactly one slice, in
both downlink and uplink.

| | |
|---|---|
| Upstream base | OAI `develop` @ `40e61d59a6` (2026-02-16, `2026.w07-3`) |
| SLED scheduler | **v8.5.0** (`SLICING_VERSION` in `gNB_scheduler_dlsch.c`) |

---

## Quick links

- [How it works](#how-it-works)
- [Where the SLED changes are](#where-the-sled-changes-are)
- [Full diff against upstream OAI](misc/ran/vs-vanilla/)
- [Testbed configurations](misc/configs/)
- [Authors](#authors)
- [Citing this work](#citation)
- [Related works](#related-works)
- [License](LICENSE)

---

## Repository layout

The top level is identical to stock OpenAirInterface 5G (`openair1/`, `openair2/`, `openair3/`,
`common/`, `executables/`, `cmake_targets/`, `docker/`, `ci-scripts/`, `doc/`, ...). Everything
SLED-specific that is not part of the OAI tree itself is in [`misc/`](misc/).

### Where the SLED changes are

| File | What it does |
|---|---|
| [`openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c`](openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c) | Slice policy loading, LCID-to-slice mapping, DL slot ownership, slice hint |
| [`openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c`](openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c) | UL slot ownership by weight, per-slice PRB cap |
| [`openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c`](openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c) | Shared UL slot-to-slice map (gNB and UE) |
| [`openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h`](openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h) | Slice data structures and per-UE slicing state |
| [`openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c`](openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c), [`nr_ue_scheduler.c`](openair2/LAYER2/NR_MAC_UE/nr_ue_scheduler.c) | UE: slice hint handling, UL filtering to the slot's owner |
| [`openair2/GNB_APP/gnb_config.c`](openair2/GNB_APP/gnb_config.c), [`MACRLC_nr_paramdef.h`](openair2/GNB_APP/MACRLC_nr_paramdef.h) | `SliceConf` parameter and policy loading |

The complete diff against upstream (per-file patches and one combined patch) is in
[`misc/ran/vs-vanilla/`](misc/ran/vs-vanilla/).

### What is in `misc/`

| Path | Contents |
|---|---|
| [`misc/configs/`](misc/configs/) | Testbed scenarios: `gnb.conf`, `ue.conf`, `slice_policy.json`, compose files and core setup (RF-sim `config1-tdm`, `config2-multi-upf-tdm`; over-the-air X300, n46 5.5 GHz and B210 variants) |
| [`misc/core-config/`](misc/core-config/) | Open5GS 5GC config and subscriber/slice provisioning |
| [`misc/dockerfiles/`](misc/dockerfiles/) | gNB, nrUE and UHD Dockerfiles |
| [`misc/scripts/`](misc/scripts/) | Ratio test, testbed health check, tunnel wait, image push |
| [`misc/ue/`](misc/ue/) | UE-side setup notes and scripts |
| [`misc/ran/`](misc/ran/) | Diff vs upstream (`vs-vanilla/`), the one UE-only source difference (`as-built-ue/nr-ue-ru.c`, T/R-switch GPIO), provenance patch |
| `misc/docker-compose.yaml`, `misc/.env.example` | Top-level testbed compose and scenario selection |
| `misc/full-build.sh`, `misc/quick-build.sh` | Full image build and incremental (ninja) build of the repository root |

---

## How it works

**1. Define the slice policy** in `slice_policy.json`: one entry per slice (S-NSSAI) with its share.

```json
{
  "rrmPolicyRatio": [
    { "sst": 1, "sd": 1, "dedicated_ratio": 0, "min_ratio": 60, "max_ratio": 60 },
    { "sst": 1, "sd": 8, "dedicated_ratio": 0, "min_ratio": 30, "max_ratio": 30 },
    { "sst": 1, "sd": 3, "dedicated_ratio": 0, "min_ratio": 10, "max_ratio": 10 }
  ]
}
```

and point the gNB at it in the `MACRLCs` section of `gnb.conf`:

```
SliceConf = "/opt/oai-gnb/etc/slice_policy.json";
```

**2. Run.**

```bash
cd misc
cp .env.example .env      # set ACTIVE_CONFIG, e.g. config1-tdm
docker compose up -d
```

---

## Build

The tree builds like stock OAI, e.g.:

```bash
cd cmake_targets
./build_oai -I            # first time: install dependencies
./build_oai --gNB --nrUE -w SIMU --ninja
```

`json-c` is required (linked in `CMakeLists.txt` for the slice policy loader).

---

## Authors

- **Alan Subedi**\*, **Avhishek Biswas**\*, **Apala Pramanik**, **Mehmet C. Vuran**: [Cyber Physical Networking (CPN) Lab](https://cpn.unl.edu/), School of Computing, University of Nebraska–Lincoln
- **Amlan Balabantaray**, **Santosh Pitla**: Department of Biological Systems Engineering, University of Nebraska–Lincoln
- **Mikhail Titov**, **Ozgur Kilic**: Brookhaven National Laboratory

\*Equal contribution.

**Lab:** [Cyber Physical Networking (CPN) Lab](https://cpn.unl.edu/), University of Nebraska–Lincoln.

---

## Citation

If you use this code or build on this work, please cite:

```bibtex
@inproceedings{subedisled2026,
  title     = {{SLED}: Sensor SLicing from Edge to Datacenter},
  author    = {Subedi, Alan and Biswas, Avhishek and Pramanik, Apala and
               Balabantaray, Amlan and Titov, Mikhail and Pitla, Santosh and
               Kilic, Ozgur and Vuran, Mehmet C.},
  booktitle = {Proc. IEEE AIoT},
  year      = {2026}
}
```

---

## Related works

**RAN slicing**

- OpenAirInterface Software Alliance, "OpenAirInterface: Open-Source 5G NR Software." <https://gitlab.eurecom.fr/oai/openairinterface5g>
- Software Radio Systems, "srsRAN Project: Open-Source 5G CU/DU." <https://www.srsran.com/5g>
- H. Cheng, S. D'Oro, R. Gangula, S. Velumani, D. Villa, et al., "ORANSlice: An Open-Source 5G Network Slicing Platform for O-RAN," *Proc. ACM MobiCom*, 2024.
- X. Foukas, M. K. Marina, K. Kontovasilis, "Orion: RAN Slicing for a Flexible and Cost-Effective Multi-Service Mobile Network Architecture," *Proc. ACM MobiCom*, 2017.
- C.-C. Chen, C.-Y. Chang, N. Nikaein, "FlexSlice: Flexible and Real-Time Programmable RAN Slicing Framework," *IEEE GLOBECOM*, 2023.
- M. Zhao, Y. Zhang, Q. Liu, A. Kak, N. Choi, "AdaSlicing: Adaptive Online Network Slicing Under Continual Network Dynamics in Open Radio Access Networks," *Proc. IEEE INFOCOM*, 2025.
- A. Ebrahimi Dorcheh, T. Seyfi, F. Afghah, "DORA: Dynamic O-RAN Resource Allocation for Multi-Slice 5G Networks," *IEEE Middle East Conference on Communications and Networking (MECOM)*, 2025.
- C. V. Nahum, V. H. Lopes, R. M. Dreifuerst, P. Batista, et al., "Intent-Aware Radio Resource Scheduling in a RAN Slicing Scenario Using Reinforcement Learning," *IEEE Trans. Wireless Communications*, 2024.
- 3GPP TS 23.501, "System architecture for the 5G System (5GS); Stage 2," clause 5.15 (Network slicing).

**Learning-based O-RAN control**

- M. Polese, L. Bonati, S. D'Oro, S. Basagni, T. Melodia, "ColO-RAN: Developing Machine Learning-Based xApps for Open RAN Closed-Loop Control on Programmable Experimental Platforms," *IEEE Trans. Mobile Computing*, 2023.
- M. Tsampazi, S. D'Oro, M. Polese, L. Bonati, et al., "PandORA: Automated Design and Comprehensive Evaluation of Deep Reinforcement Learning Agents for Open RAN," *IEEE Trans. Mobile Computing*, 2024.
- R. Barker, A. Ebrahimi Dorcheh, T. Seyfi, F. Afghah, "REAL: Reinforcement Learning-Enabled xApps for Experimental Closed-Loop Optimization in O-RAN with OSC RIC and srsRAN," *Proc. IEEE ICC Workshops*, 2025.

**LLM-driven RAN development and testing**

- M. Elkael, M. Polese, R. Prasad, S. Maxenti, T. Melodia, et al., "ALLSTaR: Automated LLM-Driven Scheduler Generation and Testing for Intent-Based RAN," *IEEE Trans. Mobile Computing*, 2026.
- X. Wu, J. Farooq, Y. Wang, J. Chen, "LLM-xApp: A Large Language Model Empowered Radio Resource Management xApp for 5G O-RAN," *FutureG Workshop*, 2025.
- J. Moore, A. S. Abdalla, P. Khanal, V. Marojevic, "Integrated LLM-Based Intrusion Detection with Secure Slicing xApp for Securing O-RAN-Enabled Wireless Network Deployments," *IEEE ICC Workshops*, 2025.
- A. Ganiyu, P. Gajjar, V. K. Shah, "AI5GTest: AI-Driven Specification-Aware Automated Testing and Validation of 5G O-RAN Components," *Proc. ACM WiSec*, 2025.
- P. Gajjar, V. K. Shah, "ORANSight-2.0: Foundational LLMs for O-RAN," *IEEE Trans. Machine Learning in Communications and Networking*, 2025.

---

## Contact

For questions about the code or paper, contact the corresponding authors:

- **Alan Subedi**: [asubedi8@huskers.unl.edu](mailto:asubedi8@huskers.unl.edu)
- **Avhishek Biswas**: [abiswas3@huskers.unl.edu](mailto:abiswas3@huskers.unl.edu)
- **Mehmet Can Vuran**: [mcv@unl.edu](mailto:mcv@unl.edu)
---

## License

The **SLED additions** (the sensor-slicing changes to the OAI source and everything under `misc/`)
are **All Rights Reserved, license terms pending**. See [LICENSE](LICENSE). No license is granted by
the publication of this code; contact the authors for permission to use it beyond review.

The **OpenAirInterface source** this repository is built on remains under the
**OAI Public License V1.1**; see [LICENSE.OAI](LICENSE.OAI) and [NOTICE.md](NOTICE.md).

---

## Acknowledgments

This work was supported in part by the U.S. Department of Energy and the Genesis Mission. It was
conducted at the **[Cyber Physical Networking (CPN) Lab](https://cpn.unl.edu/)**,
[School of Computing](https://computing.unl.edu/), [University of Nebraska–Lincoln](https://www.unl.edu/),
together with the Department of Biological Systems Engineering, University of Nebraska–Lincoln, and
[Brookhaven National Laboratory](https://www.bnl.gov/).

This research used resources of the
[National Energy Research Scientific Computing Center (NERSC)](https://www.nersc.gov/), a Department
of Energy User Facility, and was completed utilizing the [Holland Computing Center](https://hcc.unl.edu/)
of the University of Nebraska, which receives support from the UNL Office of Research and Innovation
and the Nebraska Research Initiative.

The authors thank the [OpenAirInterface Software Alliance](https://openairinterface.org/),
[Open5GS](https://open5gs.org/) and [Ettus Research](https://www.ettus.com/) communities.
