#!/usr/bin/env python3
"""OCUDU V-C2 simulation configs for N = 3, 5, 7 slices: gnb_N<N>.yml (OCUDU, ZMQ radio) and ue_N<N>.conf (OAI UE, rfsim).
   python3 mk_vc2_configs.py OUTDIR [--ulsym 0|4] [--quiet] [--gtpu-info] [--order weight] [--knobs]
--order weight: slices in descending weight (ties keep ORDER), as the co-developer's OAI sweep48 (2026-11-02); default: ORDER.
--knobs: CSI-RS on, DCI 0_1/1_1, OLLA as gnb_ota.yml (what gen-knobs/ was hand-derived with on 2026-10-29).
Slice set, order and weights: the paper's sensor-scaling table (oai-slicing/finalpaper/AIoT/Supplementary_ScalabilityOTA/README.md
section 4.2, = workshop paper Table III). CANDIDATE for V-C2 / Fig. 7 until the co-developer confirms his weights.
The list order is the gNB slicing order (slice ids 1..N the UE learns) and the UE PDU-session order (tunnels oaitun_ue1, ...p2, ...).
Base: gnb_slicing_tdm_zmq.template.yml (DGX bridge S2 config, 40 MHz n46, CPU L1), network 10.79 (run_core.sh)."""
import re, sys, os
ORDER = [  # label, SD, DNN, UE subnet. Every slice carries one saturating iperf3 UDP flow (no sensor apps, user 2026-10-29);
           # the order is the paper's slice order (there: telem, cam1, iperf1, lidar1, gifmap, msglog, audio)
    ("SD3", 3, "srsapn3", "10.47"), ("SD1", 1, "srsapn1", "10.45"), ("SD8", 8, "srsapn8", "10.46"),
    ("SD4", 4, "srsapn4", "10.48"), ("SD5", 5, "srsapn5", "10.49"), ("SD6", 6, "srsapn6", "10.50"),
    ("SD7", 7, "srsapn7", "10.51")]
WEIGHTS = {3: [10, 60, 30], 5: [10, 35, 20, 20, 15], 7: [10, 30, 15, 15, 10, 10, 10]}
UPF = {3: "10.79.0.13", 1: "10.79.0.11", 8: "10.79.0.12", 4: "10.79.0.14", 5: "10.79.0.15", 6: "10.79.0.16", 7: "10.79.0.17"}
out = sys.argv[1]; a = sys.argv[2:]
ulsym = a[a.index("--ulsym") + 1] if "--ulsym" in a else "0"
here = os.path.dirname(os.path.abspath(__file__))
T = open(os.path.join(here, "gnb_slicing_tdm_zmq.template.yml")).read()
os.makedirs(out, exist_ok=True)
for n, w in WEIGHTS.items():
    assert sum(w) == 100 and len(w) == n
    sl = ORDER[:n]; s = T
    if "--order" in a and a[a.index("--order") + 1] == "weight":
        pairs = sorted(zip(sl, w), key=lambda p: -p[1]); sl, w = [p[0] for p in pairs], [p[1] for p in pairs]
    s = s.replace("AMF_ADDRESS_PLACEHOLDER", "10.79.0.10").replace("GNB_BIND_ADDRESS_PLACEHOLDER", "10.79.0.1")
    s = re.sub(r"device_args: .*", "device_args: tx_port=tcp://*:12000,rx_port=tcp://127.0.0.1:12001,base_srate=46.08e6", s)
    s = s.replace("filename: /tmp/gnb_zmq.log", "filename: /out/gnb.log")
    s, k = re.subn(r"^(\s+)nof_ul_symbols: \d+", r"\g<1>nof_ul_symbols: %s" % ulsym, s, flags=re.M); assert k == 1
    tai = "".join("              - sst: 1\n                sd: %d\n" % sd for _, sd, _, _ in sl)
    s, k = re.subn(r"(tai_slice_support_list:\n)(?:              - sst: 1\n                sd: \d+\n)+", r"\g<1>" + tai, s); assert k == 1
    slc = "".join("    - sst: 1\n      sd: %d\n      sched_cfg:\n        max_prb_policy_ratio: %d    # TDM weight, slice id %d (%s)\n"
                  % (sd, wt, i + 1, nm) for i, ((nm, sd, _, _), wt) in enumerate(zip(sl, w)))
    s, k = re.subn(r"(  slicing:\n)(?:    - sst: 1\n      sd: \d+\n      sched_cfg:\n        max_prb_policy_ratio: \d+.*\n)+", r"\g<1>" + slc, s); assert k == 1
    s = s.replace("# Credit-TDM slices, in this order: slice id 1 (SD 1, weight 60), slice id 2 (SD 8, weight 30), slice id 3 (SD 3, weight 10).",
                  "# Credit-TDM slices, N = %d, in this order (slice ids 1..%d): %s" % (n, n, ", ".join("SD %d w %d" % (sd, wt) for (_, sd, _, _), wt in zip(sl, w))))
    if "--quiet" in a:
        s, k = re.subn(r"^(log:\n(?:  .*\n)*?  all_level: info\n)", r"\g<1>  rlc_level: warning\n  pdcp_level: warning\n  gtpu_level: %s\n  f1u_level: warning\n  sdap_level: warning\n"
                       % ("info" if "--gtpu-info" in a else "warning"), s, flags=re.M); assert k == 1
    knobs = "--knobs" in a
    if knobs:
        for o, r in (("csi_rs_enabled: false       # old OAI UE: no TRS handling", "csi_rs_enabled: true        # knob test 2026-10-29: as gnb_ota.yml (CQI from CSI-RS)"),
                     ("    nof_cell_csi_res: 0         # required when CSI is disabled\n", ""),
                     ("dci_format_0_1_and_1_1: false", "dci_format_0_1_and_1_1: true      # knob test: DCI 0_1/1_1 as gnb_ota.yml"),
                     ("    olla_max_cqi_offset: 12\n", "    olla_max_cqi_offset: 4\n    olla_target_bler: 0.15      # knob test: as gnb_ota.yml\n")):
            assert s.count(o) == 1, o; s = s.replace(o, r)
    s = ("# KNOB TEST (CSI-RS on, DCI 1_1, OLLA as gnb_ota.yml); " if knobs else "") + \
        ("GENERATED" if knobs else "# GENERATED") + " by mk_vc2_configs.py (N = %d, nof_ul_symbols = %s). Do not edit; edit the generator.\n" % (n, ulsym) + s
    open(os.path.join(out, "gnb_N%d.yml" % n), "w").write(s)
    pdu = ",\n".join('    { id = %d; type = "IPv4"; dnn = "%s"; nssai_sst = 1; nssai_sd = 0x%06x; }' % (i + 1, dnn, sd) for i, (_, sd, dnn, _) in enumerate(sl))
    ue = ('# GENERATED by mk_vc2_configs.py: OAI nr-uesoftmodem, N = %d PDU sessions in the paper order (%s)\n'
          'uicc0 = {\n  imsi = "001010000000001";\n  key = "fec86ba6eb707ed08905757b1bb44b8f";\n  opc = "C42449363BBAD02B66D16BC975D77CC1";\n'
          '  amf = "8000";\n  pdu_sessions = (\n%s\n  );\n}\n\nsa = 1;\n\nrfsimulator = (\n  {\n    serveraddr = "10.79.0.1";\n    serverport = 14043;\n  }\n);\n\n'
          'log_config = {\n  global_log_level = "info";\n  phy_log_level = "info";\n  mac_log_level = "info";\n  rlc_log_level = "info";\n'
          '  pdcp_log_level = "info";\n  rrc_log_level = "info";\n  nas_log_level = "info";\n};\n') % (n, ", ".join("SD%d" % sd for _, sd, _, _ in sl), pdu)
    open(os.path.join(out, "ue_N%d.conf" % n), "w").write(ue)
    with open(os.path.join(out, "slices_N%d.tsv" % n), "w") as f:
        for i, ((nm, sd, dnn, sub), wt) in enumerate(zip(sl, w)):
            f.write("%d\t%s\t%d\t%s\t%s\t%s\t%d\t%s\n" % (i + 1, nm, sd, dnn, sub, UPF[sd], wt, "oaitun_ue1" + ("" if i == 0 else "p%d" % (i + 1))))
print("wrote", out)
