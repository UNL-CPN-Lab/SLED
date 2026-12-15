# SLED: Sensor SLicing from Edge to Datacenter

**Abstract.** Modern sensing systems generate large volumes of heterogeneous data streams from multiple sensor modalities, increasing reliance on datacenters for computation, artificial intelligence/superintelligence (AI/SI) inference, and AI/SI training. Each sensor stream may have different network and compute requirements depending on its type and data volume. However, current wireless systems typically allocate resources at the device level, leading to contention among co-located sensor streams, where bulk data transfers may starve latency-critical telemetry. To this end, this paper introduces Sensor Slicing (SL). SL provides deterministic, medium access control (MAC)-level isolation for individual sensors within a single user equipment (UE) in open radio access networks (O-RAN). Using agentic coding techniques, SL is implemented in two O-RAN-compliant packages, reducing development time by 400 times (2 h 40 min [OCUDU] vs. 6.5 weeks [OAI]), 228-fold fewer human prompts (4 vs. 913), and less than half the tokens (0.64B vs. 1.43B). An associated end-to-end framework, SLED, is implemented to establish per-sensor radio and network isolation across edge, campus, and remote high-performance computing (HPC) tiers. Over-the-air wireless experiments demonstrate that while conventional network slicing causes critical delays to increase more than 2,300-fold under high traffic load, SLED maintains stable latency. Scaling evaluations on the two RAN stacks show that throughput remains within 0.9% and 1.4% of expected allocations even as the number of sensor slices increases. The results demonstrate that SLED preserves latency-critical telemetry while effectively utilizing resources across the sensor-to-HPC pipeline. The SLED software and evaluation datasets are publicly available at https://github.com/UNL-CPN-Lab/SLED

Reference package for the paper:

> Alan Subedi, Avhishek Biswas, Apala Pramanik, Amlan Balabantaray, Mikhail Titov, Santosh Pitla, Ozgur Kilic, Mehmet C. Vuran, “SLED: Sensor SLicing from Edge to Datacenter,” in Proc. IEEE Annual Congress in Artificial Intelligence of Things (IEEE AIoT’26), Kobe, Japan, December 2026.

Paper: [arXiv:2611.21937](https://arxiv.org/pdf/2611.21937)

## Contents

The package is organized in three folders. [`RAN/`](RAN/) holds the two RAN implementations of SLED:
[`RAN/OAI/`](RAN/OAI/) is the full OpenAirInterface 5G source tree with SLED (sensor-level slicing) built into the gNB
and UE MAC, with the testbed configurations, core configuration, Dockerfiles, build scripts and the diff against
upstream OAI (see [`RAN/OAI/README.md`](RAN/OAI/README.md)); [`RAN/OCUDU/`](RAN/OCUDU/) is the full OCUDU gNB source
tree with SLED in its scheduler and MAC, with the diff against upstream OCUDU, the UE patches and the RF-simulation
set-up of the OAI / OCUDU comparison (see [`RAN/OCUDU/README.md`](RAN/OCUDU/README.md)).
[`experiment-data/`](experiment-data/) holds the data behind the paper's figures and tables, one folder per item with
its CSV and the script that redraws it; `python3 experiment-data/regenerate_all.py` regenerates them all (see
[`experiment-data/README.md`](experiment-data/README.md)). [`application-layer/`](application-layer/) holds the sensor
applications of the paper, each with its client (UE side), server (core side) and data source, and the compute tiers
they offload to (see [`application-layer/README.md`](application-layer/README.md)).

```
SLED/
  RAN/
    OAI/               OAI 5G source with SLED (gNB + UE), configs, scripts, diff vs upstream
    OCUDU/             OCUDU gNB source with SLED, diff vs upstream, UE patches, RF-simulation set-up (Fig. 7)
  experiment-data/     one folder per figure / table: CSV, script, figure; regenerate_all.py
  application-layer/   sensor applications (clients, servers, data sources) and compute tiers
```

## Authors

- **Alan Subedi**\*, **Avhishek Biswas**\*, **Apala Pramanik**, **Mehmet C. Vuran**: [Cyber Physical Networking (CPN) Lab](https://cpn.unl.edu/), School of Computing, University of Nebraska–Lincoln
- **Amlan Balabantaray**, **Santosh Pitla**: Department of Biological Systems Engineering, University of Nebraska–Lincoln
- **Mikhail Titov**, **Ozgur Kilic**: Brookhaven National Laboratory

\*Equal contribution.

## Citation

```bibtex
@inproceedings{subedisled2026,
  title     = {{SLED}: Sensor SLicing from Edge to Datacenter},
  author    = {Subedi, Alan and Biswas, Avhishek and Pramanik, Apala and
               Balabantaray, Amlan and Titov, Mikhail and Pitla, Santosh and
               Kilic, Ozgur and Vuran, Mehmet C.},
  booktitle = {Proc. IEEE AIoT},
  year      = {2026},
  url       = {https://arxiv.org/pdf/2611.21937}
}
```

## Contact

- **Alan Subedi**: asubedi8@huskers.unl.edu
- **Avhishek Biswas**: abiswas3@huskers.unl.edu
- **Mehmet Can Vuran**: mcv@unl.edu

## License

The SLED additions (the sensor-slicing changes to the OAI and OCUDU sources, everything under `RAN/OAI/misc/` and
`RAN/OCUDU/misc/`, `experiment-data/` and `application-layer/`) are covered by the SLED license in
[RAN/OAI/LICENSE](RAN/OAI/LICENSE).

The OpenAirInterface source in `RAN/OAI/` remains under the **OAI Public License V1.1**; see
[RAN/OAI/LICENSE.OAI](RAN/OAI/LICENSE.OAI) and [RAN/OAI/NOTICE.md](RAN/OAI/NOTICE.md). The OCUDU source in `RAN/OCUDU/`
remains under its own license (**BSD-3-Clause-Open-MPI**); see [RAN/OCUDU/LICENSE](RAN/OCUDU/LICENSE),
`RAN/OCUDU/LICENSES/` and `RAN/OCUDU/COPYRIGHTS.txt`.

## Acknowledgments

This work was supported in part by the U.S. Department of Energy and the Genesis Mission. It was conducted at the
[Cyber Physical Networking (CPN) Lab](https://cpn.unl.edu/), [School of Computing](https://computing.unl.edu/),
[University of Nebraska–Lincoln](https://www.unl.edu/), together with the Department of Biological Systems Engineering,
University of Nebraska–Lincoln, and [Brookhaven National Laboratory](https://www.bnl.gov/). This research used resources of the
[National Energy Research Scientific Computing Center (NERSC)](https://www.nersc.gov/), a Department of Energy User Facility, and
was completed utilizing the [Holland Computing Center](https://hcc.unl.edu/) of the University of Nebraska, which receives
support from the UNL Office of Research and Innovation and the Nebraska Research Initiative.
