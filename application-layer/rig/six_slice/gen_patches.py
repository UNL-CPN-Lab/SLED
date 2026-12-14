#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""gen_patches.py — cut the six_slice stage diffs against the WORKING TREE, now.

    cd <repo>
    python3 app_layer/rig/six_slice/gen_patches.py            # regenerate everything + patch --dry-run each
    python3 app_layer/rig/six_slice/gen_patches.py --check    # regenerate in memory, report drift, write nothing

Writes ONLY under app_layer/rig/six_slice/ (proposed_patches/, ue_side/). It applies nothing; the only
thing it runs against the repo is `patch --dry-run -p1` (read-only).

Why a generator (PHASE1_PLAN section 4, D9): gnb.conf, slice_policy.json, .env and the harness scripts
carry uncommitted edits and keep moving (the campaign rewrote slice_policy.json at 00:27). A diff cut
yesterday goes stale. Every edit below is anchored on text that must occur exactly once (or an explicit
count) in the CURRENT file; if an anchor moved, the generator names it and writes no diff for that file
set. It never guesses.

Outputs
  proposed_patches/s4_cl.diff      SD1 SD8 SD3 + CL (SD6)            4 slices, today's images
  proposed_patches/s4_iq.diff      SD1 SD8 SD3 + IQ (SD5)            4 slices, UE image cap8-iq
  proposed_patches/s5_iq_cl.diff   SD1 SD8 SD3 + CL + IQ             5 slices, BLOCKED: gNB e1ap8 tag
  proposed_patches/30_harness.diff N-aware harness (exactly N tunnels + per-subnet check, N flows)
  proposed_patches/MANIFEST.json   md5 of every file each diff was cut against, weights, rank tables
  ue_side/pdu_sessions_<stage>.conf  the UE pdu_sessions block per stage (applied by apply_ue_conf.py)
  ue_side/start-ue.sh.diff         poll for N tunnels instead of a fixed 20 s wait

Each stage diff is STANDALONE against the 3-slice tree. To move between stages: `patch -R` the
applied one, then apply the next. Rollback is the same `patch -R`.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
CFG4 = "configs/config4-n46-5500"
PP = os.path.join(HERE, "proposed_patches")
UES = os.path.join(HERE, "ue_side")
sys.dont_write_bytecode = True   # keep app_layer/rig/six_slice free of __pycache__
sys.path.insert(0, HERE)
import ownership_model as OM  # noqa: E402

# --------------------------------------------------------------------------- identities
# PHASE1_PLAN section 2. PDU id -> tunnel: id 1 is the default session (oaitun_ue1), id n>1 is
# oaitun_ue1p<n> (tuntap_if.c:296, nr_sdap.c:201). ogstun<pdu> keeps the existing pattern.
IDENT = {
    "SD1": dict(sd=1, dnn="srsapn1", pdu=1, net=45, upf_ip=11, ogstun="ogstun1", role="camera / YOLO (eMBB-VA)"),
    "SD8": dict(sd=8, dnn="srsapn8", pdu=2, net=46, upf_ip=12, ogstun="ogstun2", role="iperf bulk (eMBB-BT)"),
    "SD3": dict(sd=3, dnn="srsapn3", pdu=3, net=47, upf_ip=13, ogstun="ogstun3", role="telemetry (URLLC-RT)"),
    "SD4": dict(sd=4, dnn="srsapn4", pdu=4, net=48, upf_ip=14, ogstun="ogstun4", role="indoor twin (not staged here)"),
    "SD5": dict(sd=5, dnn="srsapn5", pdu=5, net=49, upf_ip=15, ogstun="ogstun5", role="IQ snapshots (TCP 9520)"),
    "SD6": dict(sd=6, dnn="srsapn6", pdu=6, net=50, upf_ip=16, ogstun="ogstun6", role="continual learning (TCP 9530)"),
}
for _n, _d in IDENT.items():
    _d["name"] = _n
    _d["tun"] = "oaitun_ue1" if _d["pdu"] == 1 else "oaitun_ue1p%d" % _d["pdu"]
    _d["upf"] = "upf-s%d" % _d["sd"]
BASE3 = ["SD1", "SD8", "SD3"]

# --------------------------------------------------------------------------- stages
# Weights are DEFAULTS that need the user's yes (README "Weights"). Order = gnb.conf snssaiList order
# = slice_policy.json order = UL rank order (sid order). In s5 CL is listed BEFORE IQ on purpose:
# whichever new slice comes first lands on rank 5 (a mixed slot), and a weight-10 IQ slice there would
# own no full UL slot. ownership_model.violations() enforces this; the selftest re-checks it.
STAGES = {
    "s4_cl": dict(order=["SD1", "SD8", "SD3", "SD6"], weights=[30, 10, 10, 50], bare="keep",
                  iq=False, env_gnb=None, blocked=None,
                  note="CL as the 4th slice: the PHASE1_PLAN ladder's stage-4 weights with CL in the twin's seat."),
    "s4_iq": dict(order=["SD1", "SD8", "SD3", "SD5"], weights=[30, 50, 10, 10], bare="keep",
                  iq=True, env_gnb=None, blocked=None,
                  note="IQ as the 4th slice: IQ owns exactly one full slot (rank 9); SD8 (greedy, best effort) "
                       "absorbs ranks 4-7; SD1 keeps 0-2, SD8 keeps 3, SD3 moves 4 -> 8 (still one full slot)."),
    "s5_iq_cl": dict(order=["SD1", "SD8", "SD3", "SD6", "SD5"], weights=[30, 10, 10, 40, 10], bare=(0, 10),
                     iq=True, env_gnb="oai-gnb-slicing:v2.2-pcellfix-e1ap8",
                     blocked="needs the new gNB tag (E1AP_MAX_NUM_PDU_SESSIONS 4->8, PHASE1_PLAN 6.2, D7) "
                             "smoke-tested on rfsim first; NOT morning-testable",
                     note="Plan stage-5 weights with CL in the twin's seat (ranks 5-8) and IQ on rank 9."),
}
# s2_iq_tel (2026-10-01 morning request): ONLY IQ + telemetry on the RAN side (gnb.conf snssaiList,
# slice_policy.json, UE pdu_sessions). IQ comes BEFORE telemetry so SD3 owns the one full rank 9 and IQ
# owns 0-8 (both mixed ranks). The core stays a superset: SD1/SD8/SD3 exactly as today plus SD5, the
# same core edits as s4_iq. With no PDU id 1 the UE names the FIRST pdu_sessions entry oaitun_ue1
# (nr_nas_msg.c:1571 is_default = idx == 0): IQ -> oaitun_ue1, telemetry -> oaitun_ue1p3.
STAGES["s2_iq_tel"] = dict(order=["SD5", "SD3"], weights=[90, 10], bare="keep",
                           iq=True, env_gnb=None, blocked=None,
                           note="IQ + telemetry only on the RAN side (IQ first: SD3 owns full rank 9); "
                                "the core stays a superset (today's SD1/SD8/SD3 + SD5).")

# s3_cl_iq_tel (2026-10-07, the user): camera-CL / IQ / telemetry, 40/50/10. SD8 (iperf) leaves the RAN side; the
# core stays a superset (SD1/SD8/SD3 + SD5, as s4_iq). Camera first, telemetry last so it keeps a full slot, as in
# every campaign. Tunnels: SD1 -> oaitun_ue1, SD5 -> oaitun_ue1p5, SD3 -> oaitun_ue1p3.
STAGES["s3_cl_iq_tel"] = dict(order=["SD1", "SD5", "SD3"], weights=[40, 50, 10], bare="keep",
                              iq=True, env_gnb=None, blocked=None,
                              note="camera-CL 40 (60 fps of 640x360 weed frames ~18 Mb/s) / IQ 50 (downlink slots "
                                   "0-3 every frame, sent newest-first) / telemetry 10 (as in every campaign).")

ALT_WEIGHTS = {   # shown in the README as the alternatives the user can pick instead
    "s4_iq": [([30, 10, 10, 50], "strict: SD1/SD8/SD3 keep ranks 0-2/3/4 exactly; IQ owns ranks 5-9 "
                                 "(4.2 slot-eq for ~1.5 Mb/s: ~4 slots of padding on owner-or-nothing cap8)")],
    "s4_cl": [([30, 50, 10, 10], "CL on one full slot (rank 9, ~7.5 Mb/s: 1000 images in ~90 s); "
                                 "SD8 absorbs 4-7; same rank table as the s4_iq default")],
}
IQ_IMAGE_DEFAULT = "oai-nr-ue-slicing:v2.1-tdm-cap8-iq"
IQ_BIND_DEFAULT = "/dev/shm/iqsnap/ue"      # IQSNAP_SPEC_v1.0 section 15 (per-container dir, D-18)
IQ_OPTS_DEFAULT = "--iqsnap.enable 0 --iqsnap.period_ms 1000 --iqsnap.dur_ms 1 --iqsnap.start_slot 0"

HARNESS = ["finalpaper/scripts/ul_pass.sh", "finalpaper/scripts/dl_pass.sh",
           "finalpaper/scripts/exp1_campaign.sh", "finalpaper/scripts/set_ratio_and_attach.sh",
           "finalpaper/scripts/capacity_ul.sh", "outdoor/verify-link.sh",
           "app_layer/paper_harness/ota_pass/uldl_multi.sh", "finalpaper/scripts/delivered.py"]
SLICE_TABLE_SH = "finalpaper/scripts/slice_table.sh"

# Never let a credential-looking line into any emitted file (context lines included).
CRED_RE = re.compile(r"(?i)(sshpass\w*\s*=|_pw\b\s*=|\bue_pw\b|password|passwd|sshpass\s+-p\b)")
SECRET_RE = re.compile(r"""^\s*["']?(key|opc|k)["']?\s*[=:]\s*["'][0-9a-fA-F]{16,}""")


class AnchorError(Exception):
    pass


class NotBaseline(Exception):
    pass


# --------------------------------------------------------------------------- helpers
def rd(rel):
    with open(os.path.join(REPO, rel)) as fp:
        return fp.read()


def md5(rel):
    p = os.path.join(REPO, rel)
    if not os.path.exists(p):
        return None
    with open(p, "rb") as fp:
        return hashlib.md5(fp.read()).hexdigest()


def edit(text, rel, pairs):
    """pairs = [(old, new[, count])]: old must occur exactly `count` (default 1) times NOW."""
    for pr in pairs:
        old, new = pr[0], pr[1]
        cnt = pr[2] if len(pr) > 2 else 1
        n = text.count(old)
        if n != cnt:
            raise AnchorError("%s: anchor found %d times (need %d): %r" % (rel, n, cnt, old[:90]))
        text = text.replace(old, new)
    return text


def sd_hex(sd):
    return "0x%06x" % sd


def udiff(rel, old, new):
    """GNU `diff -u` (handles '\\ No newline at end of file'); old None = new file."""
    with tempfile.TemporaryDirectory() as td:
        a, b = os.path.join(td, "a"), os.path.join(td, "b")
        if old is not None:
            with open(a, "w") as fp:
                fp.write(old)
        with open(b, "w") as fp:
            fp.write(new)
        cmd = ["diff", "-u", "--label", "a/" + rel if old is not None else "/dev/null",
               "--label", "b/" + rel, a if old is not None else "/dev/null", b]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if r.returncode not in (0, 1):
            raise RuntimeError("diff failed for %s: %s" % (rel, r.stderr))
        return r.stdout


def leak_gate(name, text):
    for i, line in enumerate(text.splitlines(), 1):
        body = line[1:] if line[:1] in "+- " else line
        if CRED_RE.search(line) or SECRET_RE.search(body):
            raise AnchorError("%s: line %d looks like a credential; refusing to emit it (move the hunk)"
                              % (name, i))


# --------------------------------------------------------------------------- baseline detection
SNSSAI_RE = re.compile(r"(?ms)^([ \t]*)snssaiList\s*=\s*\((.*?)\);")
ENTRY_RE = re.compile(r"\{\s*sst\s*=\s*(\d+)\s*;\s*(?:sd\s*=\s*(0x[0-9a-fA-F]+)\s*;)?\s*\}")


def snssai_entries(gnb_text):
    m = list(SNSSAI_RE.finditer(gnb_text))
    if len(m) != 1:
        raise AnchorError("gnb.conf: %d snssaiList blocks (need 1)" % len(m))
    return [(int(s), int(d, 16) if d else None) for s, d in ENTRY_RE.findall(m[0].group(2))]


def baseline_state():
    """Raise NotBaseline (with a hint) unless config4 holds the 3-slice set."""
    why = []
    ent = snssai_entries(rd(CFG4 + "/gnb.conf"))
    if ent != [(1, None), (1, 1), (1, 8), (1, 3)]:
        why.append("gnb.conf snssaiList = %s" % ent)
    pol = json.loads(rd(CFG4 + "/slice_policy.json"))["rrmPolicyRatio"]
    sds = [e.get("sd") for e in pol]
    if sds != [None, 1, 8, 3]:
        why.append("slice_policy.json rows sd = %s" % sds)
    for n in ("SD4", "SD5", "SD6"):
        if os.path.exists(os.path.join(REPO, CFG4, "core", "upf-s%d.yaml" % IDENT[n]["sd"])):
            why.append("core/upf-s%d.yaml exists" % IDENT[n]["sd"])
    if os.path.exists(os.path.join(REPO, CFG4, "compose-ue-iq.yaml")):
        why.append("compose-ue-iq.yaml exists")
    if why:
        raise NotBaseline("; ".join(why))


# --------------------------------------------------------------------------- stage edits
def slices_of(stage):
    return [IDENT[n] for n in STAGES[stage]["order"]]


def new_slices(stage):
    return [IDENT[n] for n in STAGES[stage]["order"] if n not in BASE3]


def core_slices(stage):
    """The core is always a superset: today's SD1/SD8/SD3, plus every new slice of the stage."""
    return [IDENT[n] for n in BASE3] + new_slices(stage)


def ran_extends_base3(stage):
    return STAGES[stage]["order"][:3] == BASE3


def pdu_order(stage):
    """ue.conf order: the first policy slice first (it becomes the default session, oaitun_ue1),
    the rest by PDU id. For every BASE3 stage this is plain PDU-id order (SD1 = id 1 first)."""
    sl = slices_of(stage)
    return [sl[0]] + sorted(sl[1:], key=lambda s: s["pdu"])


def tunnel_map(stage):
    """The UE names the FIRST pdu_sessions entry oaitun_ue1 whatever its id (nr_nas_msg.c:1571,
    is_default = idx == 0); the others oaitun_ue1p<id> (tuntap_if.c:296)."""
    return {s["name"]: ("oaitun_ue1" if i == 0 else "oaitun_ue1p%d" % s["pdu"])
            for i, s in enumerate(pdu_order(stage))}


BASE_SNSSAI = ("      snssaiList = (\n"
               "        { sst = 1; },\n"
               "        { sst = 1; sd = 0x000001; },\n"
               "        { sst = 1; sd = 0x000008; },\n"
               "        { sst = 1; sd = 0x000003; }\n"
               "      );")


def gen_gnb_conf(stage):
    rel = CFG4 + "/gnb.conf"
    old = rd(rel)
    if not ran_extends_base3(stage):
        # the RAN set drops/reorders BASE3 entries: replace the whole block, but only if it is still
        # exactly today's 3-slice block (anchor discipline: refuse if it moved)
        sl = slices_of(stage)
        rows = ["        { sst = 1; },"]
        for i, s in enumerate(sl):
            rows.append("        { sst = 1; sd = %s; }%s   # %s %s (six_slice %s%s)" % (
                sd_hex(s["sd"]), "," if i < len(sl) - 1 else "", s["name"], s["role"].split(" (")[0], stage,
                ": UL rank order = this order" if i == 0 else ""))
        new = edit(old, rel, [(BASE_SNSSAI, "      snssaiList = (\n" + "\n".join(rows) + "\n      );")])
        if snssai_entries(new) != [(1, None)] + [(1, s["sd"]) for s in sl]:
            raise AnchorError("gnb.conf: rebuilt snssaiList does not match the stage order")
        return rel, old, new
    extra = new_slices(stage)
    # the separating comma goes BEFORE the comment, or libconfig reads it as part of the comment
    lines = "".join("\n        { sst = 1; sd = %s; }%s   # %s %s (six_slice %s)"
                    % (sd_hex(s["sd"]), "," if i < len(extra) - 1 else "", s["name"],
                       s["role"].split(" (")[0], stage) for i, s in enumerate(extra))
    new = edit(old, rel, [("        { sst = 1; sd = 0x000003; }\n      );",
                           "        { sst = 1; sd = 0x000003; }," + lines + "\n      );")])
    if [e for e in snssai_entries(new)] != [(1, None)] + [(1, s["sd"]) for s in slices_of(stage)]:
        raise AnchorError("gnb.conf: rebuilt snssaiList does not match the stage order")
    if len(snssai_entries(new)) > 7:
        raise AnchorError("gnb.conf: more than 7 snssaiList entries (NGAP / parser maximum)")
    return rel, old, new


def gen_slice_policy(stage):
    rel = CFG4 + "/slice_policy.json"
    old = rd(rel)
    d = json.loads(old)
    rows = d["rrmPolicyRatio"]
    bare = [e for e in rows if "sd" not in e]
    if len(bare) != 1 or rows[0] is not bare[0]:
        raise AnchorError("slice_policy.json: expected exactly one bare {sst=1} row, first")
    st = STAGES[stage]
    b = dict(bare[0])
    if st["bare"] != "keep":
        b.update(dedicated_ratio=0, min_ratio=st["bare"][0], max_ratio=st["bare"][1])
    by_sd = {e["sd"]: e for e in rows if "sd" in e}
    out = [b]
    for s, w in zip(slices_of(stage), st["weights"]):
        e = dict(by_sd.get(s["sd"], {"sst": 1, "sd": s["sd"], "dedicated_ratio": 0}))
        e["min_ratio"] = e["max_ratio"] = w
        e.setdefault("dedicated_ratio", 0)
        out.append({k: e[k] for k in ("sst", "sd", "dedicated_ratio", "min_ratio", "max_ratio")})
    d["rrmPolicyRatio"] = out
    new = json.dumps(d, indent=2) + ("\n" if old.endswith("\n") else "")
    return rel, old, new


def gen_open5gs(stage):
    rel = CFG4 + "/core/open5gs-5gc.yml"
    old = rd(rel)
    ex = new_slices(stage)
    smf_info = "".join("        - sst: 1\n          sd: %s\n          dnn:\n            - %s\n"
                       % (sd_hex(s["sd"]), s["dnn"]) for s in ex)
    pfcp = "".join("        - address: 10.55.0.%d\n          dnn: [%s]\n" % (s["upf_ip"], s["dnn"]) for s in ex)
    sess = "".join("    - subnet: 10.%d.0.1/16\n      dnn: %s\n" % (s["net"], s["dnn"]) for s in ex)
    amf = "".join("        - sst: 1\n          sd: %s\n" % sd_hex(s["sd"]) for s in ex)
    nsi = "".join("        - uri: http://127.0.0.10:7777\n          s_nssai:\n            sst: 1\n            sd: %s\n"
                  % sd_hex(s["sd"]) for s in ex)
    new = edit(old, rel, [
        ("          sd: 0x000003\n          dnn:\n            - srsapn3\n      tai:",
         "          sd: 0x000003\n          dnn:\n            - srsapn3\n" + smf_info + "      tai:"),
        ("        - address: 10.55.0.13\n          dnn: [srsapn3]\n",
         "        - address: 10.55.0.13\n          dnn: [srsapn3]\n" + pfcp),
        ("    - subnet: 10.47.0.1/16\n      dnn: srsapn3\n",
         "    - subnet: 10.47.0.1/16\n      dnn: srsapn3\n" + sess),
        ("        - sst: 1\n          sd: 0x000003\n  security:",
         "        - sst: 1\n          sd: 0x000003\n" + amf + "  security:"),
        ("          s_nssai:\n            sst: 1\n            sd: 0x000003\n",
         "          s_nssai:\n            sst: 1\n            sd: 0x000003\n" + nsi),
    ])
    return rel, old, new


def gen_add_user(stage):
    rel = CFG4 + "/core/add_user_slices.py"
    old = rd(rel)
    ex = new_slices(stage)
    doc = "".join("  SST=1, SD=%s -> DNN %s  -> UPF at 10.55.0.%d -> subnet 10.%d.0.0/16\n"
                  % (sd_hex(s["sd"]), s["dnn"], s["upf_ip"], s["net"]) for s in ex)
    ent = "".join(
        "            {\n"
        "                \"sst\": 1,\n"
        "                \"sd\": \"%06x\",\n"
        "                \"default_indicator\": True,\n"
        "                \"session\": [\n"
        "                    make_session(\"srsapn\"),\n"
        "                    make_session(\"%s\"),\n"
        "                ],\n"
        "            },\n" % (s["sd"], s["dnn"]) for s in ex)
    dnns = "/".join(s["dnn"].replace("srsapn", "") for s in core_slices(stage))
    new = edit(old, rel, [
        ("Each subscriber has three slice entries, one per (SST, SD, DNN):\n",
         "Each subscriber has a default sst-only slice (srsapn only) plus %d slice entries,\n"
         "one per (SST, SD, DNN) -- six_slice %s:\n" % (len(core_slices(stage)), stage)),
        ("  SST=1, SD=0x000003 -> DNN srsapn3  -> UPF at 10.55.0.13 -> subnet 10.47.0.0/16\n",
         "  SST=1, SD=0x000003 -> DNN srsapn3  -> UPF at 10.55.0.13 -> subnet 10.47.0.0/16\n" + doc),
        ("        # Each slice is subscribed to all four DNNs (srsapn + srsapn1/8/3).\n"
         "        # This mirrors the config1 subscription shape that makes the AMF\n"
         "        # return the full Allowed NSSAI set, while still exposing the\n"
         "        # per-slice DNNs the SMF needs to route to the right UPF.\n",
         "        # six_slice: the default sst-only slice lists ONLY srsapn; each sd slice lists\n"
         "        # srsapn + its own DNN. open5gs caps sessions per slice at OGS_MAX_NUM_OF_SESS=4,\n"
         "        # so a default slice holding srsapn + every per-slice DNN overflows at 4+ slices\n"
         "        # (SensorScaling N>=5: UDR HTTP 500 -> registration reject). The Allowed NSSAI\n"
         "        # comes from the sd entries below, not from the default slice's session list.\n"
         "        # (Was: the default slice listed srsapn + srsapn1/8/3, the config1 shape.)\n"),
        ("                \"session\": [\n"
         "                    make_session(\"srsapn\"),\n"
         "                    make_session(\"srsapn1\"),\n"
         "                    make_session(\"srsapn8\"),\n"
         "                    make_session(\"srsapn3\"),\n"
         "                ],\n",
         "                \"session\": [\n"
         "                    make_session(\"srsapn\"),\n"
         "                ],\n"),
        ("                    make_session(\"srsapn3\"),\n                ],\n            },\n        ],\n",
         "                    make_session(\"srsapn3\"),\n                ],\n            },\n" + ent + "        ],\n"),
        ("with per-DNN slice map (srsapn1/8/3).\")", "with per-DNN slice map (srsapn%s).\")" % dnns),
    ])
    return rel, old, new


UPF_SERVICE = """
  upf-s{sd}:
    image: ${{CORE_IMAGE}}
    container_name: upf-s{sd}
    privileged: true
    cap_add: [NET_ADMIN]
    devices: [/dev/net/tun]
    sysctls: {{ net.ipv4.ip_forward: 1 }}
    depends_on:
      open5gs-5gc: {{ condition: service_healthy }}
    volumes:
    - ./core/upf-s{sd}.yaml:/etc/open5gs/upf.yaml:ro
    - ./core/startup-upf.sh:/usr/local/bin/startup-upf.sh:ro
    networks:
      core5g: {{ ipv4_address: 10.55.0.{upf_ip} }}
    entrypoint: []
    healthcheck:
      test: [CMD-SHELL, pgrep -f open5gs-upfd]
      interval: 5s
      timeout: 3s
      retries: 20
    command: bash /usr/local/bin/startup-upf.sh /etc/open5gs/upf.yaml {ogstun} 10.{net}.0.1/16
"""


def gen_compose(stage):
    rel = CFG4 + "/compose.yaml"
    old = rd(rel)
    ex = new_slices(stage)
    svc = "".join("  # six_slice %s: %s %s\n" % (stage, s["name"], s["role"]) + UPF_SERVICE.lstrip("\n").format(**{
        "sd": s["sd"], "upf_ip": s["upf_ip"], "ogstun": s["ogstun"], "net": s["net"]}) + "\n" for s in ex)
    dep = "".join("      upf-s%d: { condition: service_healthy }\n" % s["sd"] for s in ex)
    new = edit(old, rel, [
        ("    command: bash /usr/local/bin/startup-upf.sh /etc/open5gs/upf.yaml ogstun3 10.47.0.1/16\n\n",
         "    command: bash /usr/local/bin/startup-upf.sh /etc/open5gs/upf.yaml ogstun3 10.47.0.1/16\n\n" + svc),
        ("      upf-s3: { condition: service_healthy }\n",
         "      upf-s3: { condition: service_healthy }\n" + dep),
    ])
    return rel, old, new


UPF_YAML = """logger:
  file: /var/log/open5gs/upf-s{sd}.log

global:
  max:
    ue: 1024

upf:
  pfcp:
    server:
      - address: 10.55.0.{upf_ip}
  gtpu:
    server:
      - address: 10.55.0.{upf_ip}
        advertise: 10.55.0.{upf_ip}
  session:
    - subnet: 10.{net}.0.1/16
      dnn: {dnn}
      dev: {ogstun}
  metrics:
    server:
      - address: 10.55.0.{upf_ip}
        port: 9090
"""


def gen_upf_yamls(stage):
    out = []
    tmpl_check = UPF_YAML.format(sd=3, upf_ip=13, net=47, dnn="srsapn3", ogstun="ogstun3")
    if tmpl_check != rd(CFG4 + "/core/upf-s3.yaml"):
        raise AnchorError("core/upf-s3.yaml no longer matches the upf-sN template; update UPF_YAML")
    for s in new_slices(stage):
        rel = CFG4 + "/core/upf-s%d.yaml" % s["sd"]
        if os.path.exists(os.path.join(REPO, rel)):
            raise NotBaseline("%s already exists" % rel)
        out.append((rel, None, UPF_YAML.format(sd=s["sd"], upf_ip=s["upf_ip"], net=s["net"],
                                               dnn=s["dnn"], ogstun=s["ogstun"])))
    return out


def gen_env(stage):
    tag = STAGES[stage]["env_gnb"]
    if not tag:
        return []
    rel = CFG4 + "/.env"
    old = rd(rel)
    new = edit(old, rel, [("GNB_IMAGE=oai-gnb-slicing:v2.2-pcellfix\n",
                           "# six_slice %s: 5 PDU sessions need E1AP_MAX_NUM_PDU_SESSIONS 8 (PHASE1_PLAN 6.2, D7).\n"
                           "# Rollback: GNB_IMAGE=oai-gnb-slicing:v2.2-pcellfix\n"
                           "GNB_IMAGE=%s\n" % (stage, tag))])
    return [(rel, old, new)]


def gen_compose_ue_iq(stage, iq_image, iq_bind, iq_opts):
    if not STAGES[stage]["iq"]:
        return []
    src = CFG4 + "/compose-ue.yaml"
    rel = CFG4 + "/compose-ue-iq.yaml"
    if os.path.exists(os.path.join(REPO, rel)):
        raise NotBaseline("%s already exists" % rel)
    base = rd(src)
    head = (
        "# compose-ue-iq.yaml -- UE side with the IQ-capable image (six_slice %s).\n"
        "# GENERATED by app_layer/rig/six_slice/gen_patches.py from compose-ue.yaml (md5 %s). It differs\n"
        "# from compose-ue.yaml in exactly these lines (IQSNAP_SPEC_v1.0.md section 15):\n"
        "#   * image %s (cap8 + the iqsnap ring; built FROM exact cap8)\n"
        "#   * bind mount %s:/iqsnap (host tmpfs, one directory per container, spec D-18;\n"
        "#     iq_preflight.sh check 7 refuses any other source). Create it before `up`:\n"
        "#     sudo install -d -m 0755 -o root -g root /dev/shm/iqsnap %s\n"
        "#   * iqsnap knobs (spec section 9) appended to USE_ADDITIONAL_OPTIONS. enable 0 by default:\n"
        "#     the first IQ run is enable 0 and is compared against a plain cap8 run; set enable 1 only\n"
        "#     after that. Knobs not listed run at their defaults: frame_mod 2, frame_rem 0,\n"
        "#     ring_entries 8, n_ant 1, path /iqsnap/iqsnap.ring, require_mlock 1, sigbus_guard 1.\n"
        "#   * IQSNAP_PROVENANCE environment line.\n"
        "# Unchanged: cpuset 0-7, privileged, IPC_LOCK, memlock -1, network_mode host. NEVER add\n"
        "# `ipc: host` (the st_dev check would then refuse /iqsnap). Same container_name (ue) as\n"
        "# compose-ue.yaml, so only one of the two can run. compose-ue.yaml stays pinned to cap8 and\n"
        "# is the rollback: docker stop ue; docker rm ue; docker compose -f compose-ue.yaml up -d\n"
        "#\n" % (stage, hashlib.md5(base.encode()).hexdigest(), iq_image, iq_bind, iq_bind))
    img_old = "    image: <registry>/oai-nr-ue-slicing:v2.1-tdm-cap8\n"
    new = edit(base, src, [
        (img_old, "    # six_slice: IQ-capable cap8 (rollback = compose-ue.yaml, which keeps cap8)\n"
                  "    image: %s\n" % iq_image),
        ("    - TZ=UTC\n", "    - TZ=UTC\n    - IQSNAP_PROVENANCE=config4-n46-5500/compose-ue-iq.yaml\n"),
        ("      --usrp-args type=x300,addr=192.168.40.2,master_clock_rate=184.32e6,num_recv_frames=512,num_send_frames=512\n",
         "      --usrp-args type=x300,addr=192.168.40.2,master_clock_rate=184.32e6,num_recv_frames=512,num_send_frames=512\n"
         "      %s\n" % iq_opts),
        ("    - /usr/share/uhd/images:/usr/local/share/uhd/images:ro   # UE-laptop UHD images path\n",
         "    - /usr/share/uhd/images:/usr/local/share/uhd/images:ro   # UE-laptop UHD images path\n"
         "    # iqsnap ring directory: host tmpfs, per container (IQSNAP_SPEC section 11/15)\n"
         "    - %s:/iqsnap\n" % iq_bind),
    ])
    if "ipc: host" in new.replace("`ipc: host`", ""):
        raise AnchorError("compose-ue-iq.yaml would carry ipc: host")
    return [(rel, None, head + new)]


def build_stage(stage, iq_image, iq_bind, iq_opts):
    files = [gen_gnb_conf(stage), gen_slice_policy(stage), gen_open5gs(stage), gen_add_user(stage),
             gen_compose(stage)]
    files += gen_upf_yamls(stage)
    files += gen_env(stage)
    files += gen_compose_ue_iq(stage, iq_image, iq_bind, iq_opts)
    return files


# --------------------------------------------------------------------------- UE side
UE_BASE_BLOCK_ENTRIES = [(1, "srsapn1", 1, 1), (2, "srsapn8", 1, 8), (3, "srsapn3", 1, 3)]


def pdu_block(stage):
    """The pdu_sessions block in the live ue.conf's one-line-per-session style, in pdu_order()."""
    sl = pdu_order(stage)
    body = ",\n".join('    { id = %d; type = "IPv4"; dnn = "%s"; nssai_sst = 1; nssai_sd = %s; }'
                      % (s["pdu"], s["dnn"], sd_hex(s["sd"])) for s in sl)
    return "  pdu_sessions = (\n" + body + "\n  );\n"


START_UE_OLD = (
    "# Allow time for additional PDU sessions / additional UEs to attach.\n"
    "echo \"[start-ue] Waiting 20s for additional sessions/UEs...\"\n"
    "sleep 20\n")
START_UE_NEW = (
    "# Allow time for additional PDU sessions / additional UEs to attach.\n"
    "# six_slice: single-UE mode polls for ALL configured PDU sessions instead of a fixed 20 s.\n"
    "# N = number of pdu_sessions entries in the mounted ue.conf (or N_TUNNELS from the env).\n"
    "# Waits until N oaitun_ue* interfaces hold an IPv4 address, at most PDU_WAIT_MAX s (90),\n"
    "# then settles 5 s. On timeout it carries on with what it has and says so: the harness\n"
    "# gate (exactly N tunnels, each in its own subnet) is what rejects a partial attach.\n"
    "if [ \"${MULTI_UE:-0}\" = \"1\" ]; then\n"
    "    echo \"[start-ue] Waiting 20s for additional sessions/UEs...\"\n"
    "    sleep 20\n"
    "else\n"
    "    N_WANT=${N_TUNNELS:-$(awk '/pdu_sessions[[:space:]]*=/{f=1} f{n+=gsub(/[{;[:space:]]id[[:space:]]*=/,\"\")} f&&/\\);/{exit} END{print n+0}' \"$UE_CONF\" 2>/dev/null)}\n"
    "    [ \"${N_WANT:-0}\" -ge 1 ] 2>/dev/null || N_WANT=1\n"
    "    PDU_WAIT_MAX=${PDU_WAIT_MAX:-90}\n"
    "    echo \"[start-ue] Waiting up to ${PDU_WAIT_MAX}s for ${N_WANT} PDU-session tunnel(s)...\"\n"
    "    W=0\n"
    "    while true; do\n"
    "        HAVE=$(ip -o -4 addr show 2>/dev/null | grep -c \"oaitun_ue\")\n"
    "        if [ \"$HAVE\" -ge \"$N_WANT\" ]; then echo \"[start-ue] ${HAVE}/${N_WANT} tunnels up after ${W}s\"; break; fi\n"
    "        if [ \"$W\" -ge \"$PDU_WAIT_MAX\" ]; then echo \"[start-ue] WARNING: only ${HAVE}/${N_WANT} tunnels after ${W}s; continuing\"; break; fi\n"
    "        if ! kill -0 $UE_PID 2>/dev/null; then echo \"[start-ue] ERROR: softmodem exited while waiting\"; break; fi\n"
    "        sleep 1; W=$((W + 1))\n"
    "    done\n"
    "    sleep 5\n"
    "fi\n")


def build_start_ue():
    rel = CFG4 + "/start-ue.sh"
    old = rd(rel)
    return rel, old, edit(old, rel, [(START_UE_OLD, START_UE_NEW)])


# --------------------------------------------------------------------------- harness
SLICE_TABLE_TEXT = r'''#!/usr/bin/env bash
# slice_table.sh -- SOURCED (never run) by the OTA harness: ul_pass.sh, dl_pass.sh, capacity_ul.sh,
# exp1_campaign.sh, set_ratio_and_attach.sh, outdoor/verify-link.sh.
#
# The one place that knows the slice identities (docs/three_slices/PHASE1_PLAN.md section 2). WHICH
# slices are active, their ORDER and their WEIGHTS come from the live slice_policy.json, so the harness
# follows whichever six_slice stage diff is applied, and on today's 3-slice policy it reproduces the old
# hard-coded SD1/SD8/SD3 behaviour. Policy row order = gnb.conf snssaiList order = UL rank order (the
# six_slice selftest asserts it).
#
# Tunnels are found by their UPF SUBNET, never by name: the UE names its FIRST pdu_sessions entry
# oaitun_ue1 whatever its PDU id (nr_nas_msg.c is_default = idx == 0), so at s2_iq_tel the IQ session
# (id 5) is oaitun_ue1. SL_TUN is only the expected name, for display.
#
# GENERATED by app_layer/rig/six_slice/gen_patches.py (one owner per shared file, PHASE1_PLAN section 4).
# Change the generator, not this file.
#
# Defines N_SLICES; per active slice i (0-based, policy order): SL_NAME SL_SD SL_PDU SL_UPF SL_UPFIP
# SL_OGS SL_TUN SL_NET SL_CPORT SL_XPORT SL_FLOW SL_W (and SL_DEV after tunnels_ok). SLICE_TABLE_ERR is
# non-empty when the table cannot be trusted (callers abort on it). SLICE_BASE3=yes when the first three
# slices are SD1 SD8 SD3, which the camera/bulk/telemetry passes (ul_pass, dl_pass, exp1) require.
# Functions: tunnels_ok <`ip -o -4 addr` text> (sets TUN_WHY, SL_DEV) . slice_xflows . slice_xports .
#            policy_str [w1 w2 ...] . probe_net
SLICE_POLICY=${SLICE_POLICY:-configs/config4-n46-5500/slice_policy.json}

# name sd pdu upf upf-ip ogstun subnet capacity-port extra-port extra-flow
#   extra-flow = what ul_pass/dl_pass run on a slice beyond SD1/SD8/SD3 until that slice's own sender
#   exists: "greedy" = iperf3 TCP, no cap (CL is a greedy batch); "1.5M" = iperf3 TCP -b 1.5M (the
#   IQ ring's ~1.47 Mb/s average, IQSNAP_SPEC section 19). Both are stand-ins, labelled as such.
_SLICE_IDS='
SD1 1 1 upf-s1 10.55.0.11 ogstun1 10.45. 5201 -    cam
SD8 8 2 upf-s8 10.55.0.12 ogstun2 10.46. 5202 -    iperf
SD3 3 3 upf-s3 10.55.0.13 ogstun3 10.47. 5203 -    telem
SD4 4 4 upf-s4 10.55.0.14 ogstun4 10.48. 5204 5214 greedy
SD5 5 5 upf-s5 10.55.0.15 ogstun5 10.49. 5205 5215 1.5M
SD6 6 6 upf-s6 10.55.0.16 ogstun6 10.50. 5206 5216 greedy
'
SL_NAME=(); SL_SD=(); SL_PDU=(); SL_UPF=(); SL_UPFIP=(); SL_OGS=(); SL_TUN=(); SL_NET=()
SL_CPORT=(); SL_XPORT=(); SL_FLOW=(); SL_W=(); SL_DEV=()
SLICE_TABLE_ERR=""
while read -r _sd _w; do
  [ -n "$_sd" ] || continue
  _row=$(awk -v s="$_sd" '$2==s' <<<"$_SLICE_IDS")
  if [ -z "$_row" ]; then SLICE_TABLE_ERR="SD $_sd in $SLICE_POLICY has no identity row"; continue; fi
  read -r _n _s _p _u _ui _o _net _cp _xp _f <<<"$_row"
  # expected name only: the first policy slice is ue.conf's first entry (six_slice keeps them aligned)
  if [ "${#SL_NAME[@]}" -eq 0 ]; then _t=oaitun_ue1; else _t=oaitun_ue1p$_p; fi
  SL_NAME+=("$_n"); SL_SD+=("$_s"); SL_PDU+=("$_p"); SL_UPF+=("$_u"); SL_UPFIP+=("$_ui"); SL_OGS+=("$_o")
  SL_TUN+=("$_t"); SL_NET+=("$_net"); SL_CPORT+=("$_cp"); SL_XPORT+=("$_xp"); SL_FLOW+=("$_f"); SL_W+=("$_w")
done <<<"$(python3 -c '
import json, sys
for e in json.load(open(sys.argv[1]))["rrmPolicyRatio"]:
    if "sd" in e:
        print(e["sd"], e.get("max_ratio", 100))
' "$SLICE_POLICY" 2>/dev/null)"
N_SLICES=${#SL_NAME[@]}
[ "$N_SLICES" -ge 1 ] || SLICE_TABLE_ERR=${SLICE_TABLE_ERR:-"could not read any slice from $SLICE_POLICY"}
if [ "$N_SLICES" -ge 3 ] && [ "${SL_NAME[*]:0:3}" = "SD1 SD8 SD3" ]; then SLICE_BASE3=yes; else SLICE_BASE3=no; fi
unset _sd _w _row _n _s _p _u _ui _o _t _net _cp _xp _f

# tunnels_ok "<output of ip -o -4 addr on the UE host>": exactly N oaitun interfaces with IPv4, and each
# active slice's UPF subnet on exactly one of them. `-ge 3` passed a 3-of-4 attach and could not see a
# DNN/SD swap. Sets TUN_WHY either way, and SL_DEV[i] = the interface holding slice i.
tunnels_ok(){
  local out="$1" n i hits note=""
  TUN_WHY=""; SL_DEV=()
  [ -z "$SLICE_TABLE_ERR" ] || { TUN_WHY="slice table: $SLICE_TABLE_ERR"; return 1; }
  n=$(awk '$2 ~ /^oaitun/' <<<"$out" | grep -c .)
  for i in "${!SL_NET[@]}"; do
    hits=$(awk -v p="${SL_NET[$i]}" '$2 ~ /^oaitun/ && index($4,p)==1 {print $2}' <<<"$out")
    if [ "$(grep -c . <<<"$hits")" -ne 1 ]; then
      TUN_WHY="${SL_NAME[$i]}: ${hits:-no oaitun interface} in ${SL_NET[$i]}x.x (need exactly one)"; break
    fi
    SL_DEV[$i]=$hits
    [ "$hits" = "${SL_TUN[$i]}" ] || note+=" ${SL_NAME[$i]}=$hits"
  done
  if [ "$n" -ne "$N_SLICES" ]; then
    TUN_WHY="$n tunnel(s), expected exactly $N_SLICES (${SL_NAME[*]})${TUN_WHY:+; $TUN_WHY}"; return 1
  fi
  [ -z "$TUN_WHY" ] || return 1
  TUN_WHY="$N_SLICES tunnels, each in its own subnet${note:+ (names:$note)}"
  return 0
}

# "NAME:SUBNET:PORT:FLOW ..." for the slices that have a stand-in flow (beyond SD1/SD8/SD3)
slice_xflows(){ local i s=""; for i in "${!SL_NAME[@]}"; do
  [ "${SL_XPORT[$i]}" = - ] || s+="${SL_NAME[$i]}:${SL_NET[$i]}:${SL_XPORT[$i]}:${SL_FLOW[$i]} "; done; echo "${s% }"; }
slice_xports(){ local i s=""; for i in "${!SL_NAME[@]}"; do
  [ "${SL_XPORT[$i]}" = - ] || s+="${SL_XPORT[$i]} "; done; echo "${s% }"; }
# "(1, 30), (8, 10), (3, 10), (6, 50)": the form ul_pass.sh logs as "policy: [...]". Weights from the
# arguments when given (exp1_campaign RATIO), else from the live policy.
policy_str(){ local i s="" w=("$@"); for i in "${!SL_SD[@]}"; do
  s+="${s:+, }(${SL_SD[$i]}, ${w[$i]:-${SL_W[$i]}})"; done; echo "$s"; }
# subnet for the DL health probe: SD8's (as before) when active, else the largest slice's
probe_net(){ local i b=0 w=-1; for i in "${!SL_NAME[@]}"; do
  if [ "${SL_NAME[$i]}" = SD8 ]; then echo "${SL_NET[$i]}"; return; fi
  if [ "${SL_W[$i]}" -gt "$w" ]; then w=${SL_W[$i]}; b=$i; fi; done; echo "${SL_NET[$b]}"; }
'''


def H(rel, pairs):
    old = rd(rel)
    return rel, old, edit(old, rel, pairs)


SOURCE_LINE = ". finalpaper/scripts/slice_table.sh\n"
TUN_CHECK_OLD = ("[ \"$(ue 'ip -o -4 addr|grep -c oaitun' 2>/dev/null)\" -ge 3 ] || "
                 "{ log \"ABORT: fewer than 3 tunnels\"; exit 1; }\nlog \"servers up, tunnels ok\"\n")
TUN_CHECK_NEW = (
    "# N-aware (six_slice): exactly N tunnels, each in its own UPF subnet. `-ge 3` passed a 3-of-4\n"
    "# attach and a swapped DNN. The slice set comes from the live slice_policy.json.\n"
    + SOURCE_LINE +
    "[ -z \"$SLICE_TABLE_ERR\" ] || { log \"ABORT: slice table: $SLICE_TABLE_ERR\"; exit 1; }\n"
    "# this pass drives camera/bulk/telemetry generators on SD1/SD8/SD3 (s2_iq_tel: six_slice/s2_pass.sh)\n"
    "[ \"$SLICE_BASE3\" = yes ] || { log \"ABORT: needs SD1 SD8 SD3 first; live policy is ${SL_NAME[*]}\"; exit 1; }\n"
    "tunnels_ok \"$(ue 'ip -o -4 addr' 2>/dev/null | tr -d '\\r')\" || { log \"ABORT: $TUN_WHY\"; exit 1; }\n"
    "XFLOWS=$(slice_xflows); XPORTS=$(slice_xports)\n"
    "# virgin single-session servers for the extra slices' flows (the pkill above cleared old ones)\n"
    "for p in $XPORTS; do docker exec open5gs-5gc sh -c \"(iperf3 -s -p $p --logfile /tmp/ip$p.log >/dev/null 2>&1 &)\" 2>/dev/null; done\n"
    "log \"servers up, tunnels ok: $TUN_WHY (${SL_NAME[*]})${XFLOWS:+; extra flows: $XFLOWS}\"\n")


def _pass_edits(fn, kind, iperf_dir, label):
    """Shared edits for ul_pass.sh (fn upf_bytes, rx) and dl_pass.sh (fn upf_tx, tx)."""
    return [
        (TUN_CHECK_OLD, TUN_CHECK_NEW),
        ("%s(){ for c in upf-s1:ogstun1 upf-s8:ogstun2 upf-s3:ogstun3; do\n"
         "  docker exec \"${c%%%%:*}\" cat /sys/class/net/\"${c##*:}\"/statistics/%s_bytes 2>/dev/null || echo 0; done; }\n"
         "read u0 i0 t0 <<<\"$(%s | tr '\\n' ' ')\"; W0=$(date +%%s)\n" % (fn, kind, fn),
         "%s(){ for i in \"${!SL_UPF[@]}\"; do\n"
         "  docker exec \"${SL_UPF[$i]}\" cat /sys/class/net/\"${SL_OGS[$i]}\"/statistics/%s_bytes 2>/dev/null || echo 0; done; }\n"
         "B0=($(%s)); u0=${B0[0]}; i0=${B0[1]}; t0=${B0[2]}; W0=$(date +%%s)\n" % (fn, kind, fn)),
        ("IPERF_DIR='%s' bash /tmp/uldl_multi.sh\"" % iperf_dir,
         "IPERF_DIR='%s' XFLOWS='$XFLOWS' bash /tmp/uldl_multi.sh\"" % iperf_dir),
        ("read u1 i1 t1 <<<\"$(%s | tr '\\n' ' ')\"; W1=$(date +%%s);" % fn,
         "B1=($(%s)); u1=${B1[0]}; i1=${B1[1]}; t1=${B1[2]}; W1=$(date +%%s);" % fn),
        ("echo \"dir=%s window_s=$EL cam_bytes=$((u1-u0)) iperf_bytes=$((i1-i0)) telem_bytes=$((t1-t0))\" >> \"$D/upf_delivered.txt\"\n"
         % label,
         "XKV=\"\"; for i in \"${!SL_NAME[@]}\"; do [ \"$i\" -lt 3 ] || XKV+=\" ${SL_NAME[$i]}_bytes=$((B1[i]-B0[i]))\"; done\n"
         "echo \"dir=%s window_s=$EL cam_bytes=$((u1-u0)) iperf_bytes=$((i1-i0)) telem_bytes=$((t1-t0))$XKV\" >> \"$D/upf_delivered.txt\"\n"
         "[ -z \"$XKV\" ] || log \"    UPF %s, extra slices (bytes over the ${EL}s window):$XKV\"\n"
         % (label, "up delivered" if label == "up" else "down PRE-RADIO (offered, not delivered)")),
        ("for f in rm_persec.csv rm_tel.txt rm_ip.json; do\n",
         "for f in rm_persec.csv rm_tel.txt rm_ip.json $(for x in $XFLOWS; do echo \"rm_x_${x%%:*}.json\"; done); do\n"),
        ("docker exec iperf-srv cat /tmp/ip5200.log > \"$D/iperf_srvside.txt\" 2>/dev/null\n",
         "docker exec iperf-srv cat /tmp/ip5200.log > \"$D/iperf_srvside.txt\" 2>/dev/null\n"
         "[ -z \"$XPORTS\" ] || for p in $XPORTS; do docker exec open5gs-5gc cat /tmp/ip$p.log 2>/dev/null; done > \"$D/xflow_srvside.txt\"\n"),
    ]


def build_harness():
    files = [(SLICE_TABLE_SH, None, SLICE_TABLE_TEXT)]
    if os.path.exists(os.path.join(REPO, SLICE_TABLE_SH)):
        raise NotBaseline("%s exists (30_harness.diff already applied?)" % SLICE_TABLE_SH)
    files.append(H("finalpaper/scripts/ul_pass.sh", _pass_edits("upf_bytes", "rx", "", "up")))
    files.append(H("finalpaper/scripts/dl_pass.sh", _pass_edits("upf_tx", "tx", "-R", "down")))
    files.append(H("app_layer/paper_harness/ota_pass/uldl_multi.sh", [
        ("#      POOL (image dir, default /tmp/yolo_pool) . GEN_CPUS (default 8-13)\n".replace(" . ", " \u00b7 "),
         "#      POOL (image dir, default /tmp/yolo_pool) \u00b7 GEN_CPUS (default 8-13)\n"
         "#      XFLOWS (\"NAME:SUBNET:PORT:FLOW ...\" extra slices, from slice_table.sh) \u00b7 XGEN_CPUS (14-19)\n"),
        ("GEN_CPUS=${GEN_CPUS:-8-13}\n",
         "GEN_CPUS=${GEN_CPUS:-8-13}\n"
         "XFLOWS=${XFLOWS:-}\n"
         "# extra-slice senders on the free E-cores 14-19 (docs/three_slices/GATE0_UE_HOST.md), never 0-7\n"
         "XGEN_CPUS=${XGEN_CPUS:-14-19}\n"),
        ("if [ \"$(nproc)\" -ge 14 ]; then TS=\"taskset -c $GEN_CPUS\"; else TS=\"\"; fi\n",
         "if [ \"$(nproc)\" -ge 14 ]; then TS=\"taskset -c $GEN_CPUS\"; else TS=\"\"; fi\n"
         "if [ \"$(nproc)\" -ge 20 ]; then XTS=\"taskset -c $XGEN_CPUS\"; else XTS=\"$TS\"; fi\n"),
        ("ip_of(){ ip -o -4 addr show \"$1\" 2>/dev/null | awk '{split($4,a,\"/\");print a[1]}'; }\n",
         "ip_of(){ ip -o -4 addr show \"$1\" 2>/dev/null | awk '{split($4,a,\"/\");print a[1]}'; }\n"
         "# extra slices are found by UPF subnet (six_slice): address and interface of the oaitun in $1\n"
         "ip_net(){ ip -o -4 addr 2>/dev/null | awk -v p=\"$1\" '$2 ~ /^oaitun/ && index($4,p)==1 {split($4,a,\"/\");print a[1];exit}'; }\n"
         "dev_net(){ ip -o -4 addr 2>/dev/null | awk -v p=\"$1\" '$2 ~ /^oaitun/ && index($4,p)==1 {print $2;exit}'; }\n"),
        ("telem=$B3)\"; exit 1; }\n",
         "telem=$B3)\"; exit 1; }\n"
         "for x in $XFLOWS; do IFS=: read -r xn xs xp xf <<<\"$x\"\n"
         "  [ -n \"$(ip_net \"$xs\")\" ] || { echo \"ABORT: no tunnel in ${xs}x.x for $xn\"; exit 1; }; done\n"),
        ("cam=$B1 iperf=$B8 telem=$B3\"\n",
         "cam=$B1 iperf=$B8 telem=$B3${XFLOWS:+ extra=$XFLOWS}\"\n"),
        ("    > /tmp/rm_ip.json 2>&1 &\n",
         "    > /tmp/rm_ip.json 2>&1 &\n"
         "\n"
         "# --- extra slices (six_slice): one iperf3 per slice beyond SD1/SD8/SD3, in the same direction\n"
         "#     as SD8. \"greedy\" = uncapped TCP (CL is a greedy batch); a rate such as 1.5M = TCP -b\n"
         "#     (the IQ ring's average). Stand-ins until the slice's own sender exists.\n"
         "for x in $XFLOWS; do\n"
         "  IFS=: read -r xn xs xp xf <<<\"$x\"\n"
         "  XB=\"\"; [ \"$xf\" = greedy ] || XB=\"-b $xf\"\n"
         "  $XTS iperf3 -c \"$CP\" -p \"$xp\" -B \"$(ip_net \"$xs\")\" $IPERF_DIR -C cubic $XB -t \"$DUR\" -J --get-server-output \\\n"
         "      > \"/tmp/rm_x_$xn.json\" 2>&1 &\n"
         "done\n"),
        ("python3 - \"$DUR\" > /tmp/rm_persec.csv 2>&1 <<'PY' &\n",
         "python3 - \"$DUR\" $(for x in $XFLOWS; do IFS=: read -r xn xs _ <<<\"$x\"; echo \"$xn=$(dev_net \"$xs\")\"; done) \\\n"
         "    > /tmp/rm_persec.csv 2>&1 <<'PY' &\n"),
        ("ifs = {'cam': 'oaitun_ue1', 'iperf': 'oaitun_ue1p2', 'telem': 'oaitun_ue1p3'}\n",
         "ifs = {'cam': 'oaitun_ue1', 'iperf': 'oaitun_ue1p2', 'telem': 'oaitun_ue1p3'}\n"
         "ifs.update(a.split('=', 1) for a in sys.argv[2:])   # extra slices (six_slice), NAME=tunnel\n"),
    ]))
    files.append(H("finalpaper/scripts/capacity_ul.sh", [
        ("# slice : upf container : ogstun iface : UE tunnel : port\n"
         "SLICES=(\"SD1 upf-s1 ogstun1 oaitun_ue1 5201\" \\\n"
         "        \"SD8 upf-s8 ogstun2 oaitun_ue1p2 5202\" \\\n"
         "        \"SD3 upf-s3 ogstun3 oaitun_ue1p3 5203\")\n",
         "# slice : upf container : ogstun iface : UE tunnel : port. N-aware (six_slice): the active\n"
         "# slices, their order and ports come from the live slice_policy.json via slice_table.sh.\n"
         + SOURCE_LINE +
         "[ -z \"$SLICE_TABLE_ERR\" ] || { log \"ABORT: slice table: $SLICE_TABLE_ERR\"; exit 1; }\n"
         "SLICES=(); for i in \"${!SL_NAME[@]}\"; do\n"
         "  SLICES+=(\"${SL_NAME[$i]} ${SL_UPF[$i]} ${SL_OGS[$i]} ${SL_TUN[$i]} ${SL_CPORT[$i]}\"); done\n"
         "CPORTS=\"${SL_CPORT[*]}\"\n"
         "# UE-side pairs carry the slice's UPF SUBNET, not a tunnel name (the first PDU session is oaitun_ue1\n"
         "# whatever its id); the remote loop binds to the address it finds in that subnet\n"
         "WARM=$(for i in \"${!SL_NAME[@]}\"; do printf \"'%s %s' \" \"${SL_NET[$i]}\" \"${SL_CPORT[$i]}\"; done)\n"
         "FLOWS=$(for i in \"${!SL_NAME[@]}\"; do printf \"'%s %s %s' \" \"${SL_NET[$i]}\" \"${SL_CPORT[$i]}\" \"${SL_NAME[$i]}\"; done)\n"),
        ("      ip=\\$(ip -4 -o addr show \\$1 | awk '{split(\\$4,a,\\\"/\\\");print a[1]}')\n",
         "      ip=\\$(ip -4 -o addr | awk -v p=\\$1 'index(\\$4,p)==1{split(\\$4,a,\\\"/\\\");print a[1];exit}')\n", 2),
        ("greedy TCP on all three slices ===\"", "greedy TCP on all $N_SLICES slices (${SL_NAME[*]}) ===\""),
        ("log \"starting fresh iperf3 servers on 5201/5202/5203\"\n",
         "log \"starting fresh iperf3 servers on ${CPORTS// //}\"\n"),
        ("  for p in 5201 5202 5203; do (iperf3 -s -p $p --logfile /tmp/ip$p.log >/dev/null 2>&1 &); done; sleep 2' 2>/dev/null\n",
         "  for p in '\"$CPORTS\"'; do (iperf3 -s -p $p --logfile /tmp/ip$p.log >/dev/null 2>&1 &); done; sleep 2' 2>/dev/null\n",
         2),
        ("ue \"for pair in 'oaitun_ue1 5201' 'oaitun_ue1p2 5202' 'oaitun_ue1p3 5203'; do\n",
         "ue \"for pair in $WARM; do\n"),
        ("log \"launching 3 greedy TCP flows for ${DUR}s\"\n",
         "log \"launching $N_SLICES greedy TCP flows for ${DUR}s\"\n"),
        ("    for pair in 'oaitun_ue1 5201 SD1' 'oaitun_ue1p2 5202 SD8' 'oaitun_ue1p3 5203 SD3'; do\n",
         "    for pair in $FLOWS; do\n"),
        ("for s in SD1 SD8 SD3; do ", "for s in \"${SL_NAME[@]}\"; do "),
        ("for p in 5201 5202 5203; do docker exec open5gs-5gc cat /tmp/ip$p.log 2>/dev/null; done",
         "for p in $CPORTS; do docker exec open5gs-5gc cat /tmp/ip$p.log 2>/dev/null; done"),
        ("python3 - \"$EL\" \"$OUT\" \"${B0[@]}\" \"${B1[@]}\" <<'PY'",
         "python3 - \"$EL\" \"$OUT\" \"$N_SLICES\" \"${SL_NAME[*]}\" \"${B0[@]}\" \"${B1[@]}\" <<'PY'"),
        ("el=int(sys.argv[1]); out=sys.argv[2]\n"
         "b0=[int(x) for x in sys.argv[3:6]]; b1=[int(x) for x in sys.argv[6:9]]\n"
         "names=['SD1','SD8','SD3']; weights=[60,30,10]\n",
         "el=int(sys.argv[1]); out=sys.argv[2]; n=int(sys.argv[3]); names=sys.argv[4].split()\n"
         "b0=[int(x) for x in sys.argv[5:5+n]]; b1=[int(x) for x in sys.argv[5+n:5+2*n]]\n"
         "weights=[0]*n\n"),
        ("    weights=[m.get(1,60),m.get(8,30),m.get(3,10)]\n",
         "    weights=[m.get(int(s[2:]),0) for s in names]\n"),
        ("mb=[(b1[i]-b0[i])*8/el/1e6 for i in range(3)]\n",
         "mb=[(b1[i]-b0[i])*8/el/1e6 for i in range(n)]\n"),
        ("for r in [(80,10,10),(60,30,10),(45,45,10),(30,60,10),(10,80,10)]:\n",
         "for r in [tuple(weights)]+[(80,10,10),(60,30,10),(45,45,10),(30,60,10),(10,80,10)]:   # first row = live policy\n"),
    ]))
    files.append(H("finalpaper/scripts/set_ratio_and_attach.sh", [
        ("#   ./set_ratio_and_attach.sh 80 10 10\n",
         "#   ./set_ratio_and_attach.sh 80 10 10\n"
         "#   ./set_ratio_and_attach.sh 30 10 10 50   # six_slice: one weight per active slice, policy order\n"),
        ("CAM=$1; IPF=$2; TEL=$3\n", "WEIGHTS=(\"$@\")\n"),
        ("log \"=== setting policy ${CAM}/${IPF}/${TEL} ===\"\n"
         "python3 - \"$CAM\" \"$IPF\" \"$TEL\" <<'PY'\n"
         "import json,sys\n"
         "p='configs/config4-n46-5500/slice_policy.json'\n"
         "m={1:int(sys.argv[1]),8:int(sys.argv[2]),3:int(sys.argv[3])}\n"
         "d=json.load(open(p))\n",
         "# N-aware (six_slice): exactly one weight per active slice, in slice_policy.json order. The old\n"
         "# form set SD1/SD8/SD3 only: on a 4- or 5-slice policy the extra row kept its old weight, the mins\n"
         "# could sum past 100, and the gNB then zeroes EVERY min_ratio with one LOG_W\n"
         "# (nr_update_slice_policy). Refuse instead.\n"
         + SOURCE_LINE +
         "[ -z \"$SLICE_TABLE_ERR\" ] || { log \"slice table: $SLICE_TABLE_ERR\"; exit 2; }\n"
         "if [ \"${#WEIGHTS[@]}\" -ne \"$N_SLICES\" ]; then\n"
         "  log \"need exactly $N_SLICES weights (${SL_NAME[*]}), got ${#WEIGHTS[@]}: ${WEIGHTS[*]:-none}\"; exit 2; fi\n"
         "log \"=== setting policy $(IFS=/; echo \"${WEIGHTS[*]}\") (${SL_NAME[*]}) ===\"\n"
         "python3 - \"${WEIGHTS[@]}\" <<'PY' || { log \"policy NOT changed\"; exit 2; }\n"
         "import json,sys\n"
         "p='configs/config4-n46-5500/slice_policy.json'\n"
         "d=json.load(open(p))\n"
         "sds=[e['sd'] for e in d['rrmPolicyRatio'] if 'sd' in e]\n"
         "w=[int(x) for x in sys.argv[1:]]\n"
         "if len(w)!=len(sds): sys.exit('  %d weights for %d slices' % (len(w), len(sds)))\n"
         "if sum(w)>100: sys.exit('  weights sum to %d: the min_ratio sum must stay <= 100' % sum(w))\n"
         "if sum(w)<100: print('  WARNING: weights sum to %d, not 100' % sum(w))\n"
         "if any(x % 10 for x in w): print('  WARNING: a weight that is not a multiple of 10 makes UL slot ownership rotate between frames')\n"
         "m=dict(zip(sds,w))\n"),
        ("grep -aE \"Updated slice\" | tail -4\n",
         "grep -aE \"Updated slice\" | tail -$((N_SLICES+1))\n"),
        ("  N=0\n"
         "  for i in $(seq 1 26); do\n"
         "    N=$(ue 'ip -br addr | grep -c \"^oaitun_ue1\"' 2>/dev/null | tr -d '\\r')\n"
         "    [ \"${N:-0}\" -ge 3 ] && break\n"
         "    sleep 5\n"
         "  done\n"
         "  if [ \"${N:-0}\" -lt 3 ]; then log \"  only ${N:-0} tunnel(s)\"; continue; fi\n"
         "  log \"  3 tunnels up\"\n",
         "  UE_ADDRS=\"\"\n"
         "  for i in $(seq 1 26); do\n"
         "    UE_ADDRS=$(ue 'ip -o -4 addr' 2>/dev/null | tr -d '\\r')\n"
         "    tunnels_ok \"$UE_ADDRS\" && break\n"
         "    sleep 5\n"
         "  done\n"
         "  if ! tunnels_ok \"$UE_ADDRS\"; then log \"  $TUN_WHY\"; continue; fi\n"
         "  log \"  $TUN_WHY\"\n"),
        ("  ue 'ip8=$(ip -o -4 addr show oaitun_ue1p2 | cut -d\" \" -f7 | cut -d/ -f1); iperf3 -c 10.55.0.10 -p 5200 -B $ip8 -R -t 5 >/dev/null 2>&1' >/dev/null 2>&1\n",
         "  # six_slice: probe SD8 when active, else the largest slice, found by its UPF subnet (names vary)\n"
         "  PROBE_CMD=$(printf 'ip8=$(ip -o -4 addr | awk -v p=%s %s); iperf3 -c 10.55.0.10 -p 5200 -B $ip8 -R -t 5 >/dev/null 2>&1' \\\n"
         "    \"$(probe_net)\" \"'index(\\$4,p)==1{split(\\$4,a,\\\"/\\\");print a[1];exit}'\")\n"
         "  ue \"$PROBE_CMD\" >/dev/null 2>&1\n"),
        ("log \"FAILED to reach a healthy 3-tunnel attach\"; exit 1\n",
         "log \"FAILED to reach a healthy $N_SLICES-tunnel attach\"; exit 1\n"),
    ]))
    files.append(H("finalpaper/scripts/exp1_campaign.sh", [
        ("set -- $RATIO; R_CAM=$1; R_IPF=$2; R_TEL=$3\n"
         "POLICY_STR=\"(1, $R_CAM), (8, $R_IPF), (3, $R_TEL)\"\n",
         "# N-aware (six_slice): RATIO carries one weight per active slice, in slice_policy.json order\n"
         "# (\"30 10 10 50\" at s4_cl). POLICY_STR covers every slice, so score() rejects a pass whose 4th or\n"
         "# 5th weight is wrong, and set_ratio_and_attach.sh refuses a RATIO of the wrong length.\n"
         + SOURCE_LINE +
         "[ -z \"$SLICE_TABLE_ERR\" ] || { echo \"slice table: $SLICE_TABLE_ERR\"; exit 1; }\n"
         "[ \"$SLICE_BASE3\" = yes ] || { echo \"exp1_campaign drives SD1/SD8/SD3; the live policy is ${SL_NAME[*]}\"; exit 1; }\n"
         "set -- $RATIO; R_CAM=$1; R_IPF=$2; R_TEL=$3\n"
         "[ \"$#\" -eq \"$N_SLICES\" ] || { echo \"RATIO='$RATIO' has $# weights; the live policy has $N_SLICES slices (${SL_NAME[*]})\"; exit 1; }\n"
         "POLICY_STR=\"$(policy_str $RATIO)\"\n"),
        ("  [ \"$(ue 'ip -o -4 addr|grep -c oaitun' 2>/dev/null | tr -d '\\r')\" -ge 3 ] 2>/dev/null || return 1\n",
         "  tunnels_ok \"$(ue 'ip -o -4 addr' 2>/dev/null | tr -d '\\r')\" || { log \"  tunnels: $TUN_WHY\"; return 1; }\n"),
        ("  [ \"${tb:-0}\" -gt 1000000 ] 2>/dev/null || v=\"${v:-no-telemetry}\"\n",
         "  [ \"${tb:-0}\" -gt 1000000 ] 2>/dev/null || v=\"${v:-no-telemetry}\"\n"
         "  # extra slices (six_slice): each must have moved bytes, or it was not attached or not loaded\n"
         "  local i xb\n"
         "  for i in \"${!SL_NAME[@]}\"; do [ \"$i\" -ge 3 ] || continue\n"
         "    xb=$(grep -oE \"${SL_NAME[$i]}_bytes=-?[0-9]+\" \"$d/upf_delivered.txt\" 2>/dev/null | cut -d= -f2)\n"
         "    [ \"${xb:-0}\" -gt 0 ] 2>/dev/null || v=\"${v:-no-${SL_NAME[$i]}}\"\n"
         "  done\n"),
        ("=== campaign: ratio $R_CAM/$R_IPF/$R_TEL, ", "=== campaign: ratio ${RATIO// //} (${SL_NAME[*]}), "),
    ]))
    files.append(H("outdoor/verify-link.sh", [
        ("  \"SD1 upf-s1 oaitun_ue1   60\"\n  \"SD8 upf-s8 oaitun_ue1p2 30\"\n  \"SD3 upf-s3 oaitun_ue1p3 10\"\n)\n",
         ")\n"
         "# N-aware (six_slice): the active slices, their order and weights come from the live\n"
         "# slice_policy.json through finalpaper/scripts/slice_table.sh (the one owner of the identities).\n"
         "R=$(cd \"$(dirname \"$0\")/..\" && pwd)\n"
         "SLICE_POLICY=$R/configs/config4-n46-5500/slice_policy.json\n"
         ". \"$R/finalpaper/scripts/slice_table.sh\"\n"
         "[ -z \"$SLICE_TABLE_ERR\" ] || { echo \"slice table: $SLICE_TABLE_ERR\"; exit 1; }\n"
         "for i in \"${!SL_NAME[@]}\"; do SLICES+=(\"${SL_NAME[$i]} ${SL_UPF[$i]} ${SL_NET[$i]} ${SL_W[$i]}\"); done\n"),
        ("docker logs gnb 2>&1 | grep -aE 'Updated slice' | tail -4\n",
         "docker logs gnb 2>&1 | grep -aE 'Slice initialization complete' | tail -1\n"
         "docker logs gnb 2>&1 | grep -aE 'Updated slice' | tail -$((N_SLICES+1))\n"
         "echo \"  expect: 'Slice initialization complete: $((N_SLICES+2)) slices configured' and $((N_SLICES+1)) 'Updated slice' lines (data slices + bare sst=1)\"\n"),
        ("echo \"=== DRB order (must be session 1->upf-s1, 2->upf-s8, 3->upf-s3) ===\"\n"
         "docker logs gnb 2>&1 | grep -aE 'Bearer Context Setup: PDU Session ID=' | tail -3\n",
         "echo \"=== DRB order (must be session $(for i in \"${!SL_NAME[@]}\"; do echo \"${SL_PDU[$i]}->${SL_UPF[$i]}/${SL_UPFIP[$i]}\"; done | sort -n | tr '\\n' ' ')) ===\"\n"
         "docker logs gnb 2>&1 | grep -aE 'Bearer Context Setup: PDU Session ID=' | tail -\"$N_SLICES\"\n"),
        ("  echo \"  UE has no tunnels -- not attached. Check: docker logs ue\"\n  exit 1\nfi\n",
         "  echo \"  UE has no tunnels -- not attached. Check: docker logs ue\"\n  exit 1\nfi\n"
         "NT=$(grep -c '^oaitun' <<<\"$UE_ADDRS\")\n"
         "if [ \"$NT\" -eq \"$N_SLICES\" ]; then echo \"  $NT tunnels (expected exactly $N_SLICES)\"\n"
         "else echo \"  WARN: $NT tunnels, expected exactly $N_SLICES (${SL_NAME[*]})\"; fi\n"),
        ("  read -r name upf iface weight <<<\"$row\"\n"
         "  addr=$(awk -v i=\"$iface\" '$1==i {split($3,a,\"/\"); print a[1]}' <<<\"$UE_ADDRS\")\n",
         "  read -r name upf net weight <<<\"$row\"\n"
         "  # six_slice: find the slice's tunnel by its UPF subnet; the UE names its FIRST PDU session\n"
         "  # oaitun_ue1 whatever its id, so names are shown, not trusted\n"
         "  addr=$(awk -v n=\"$net\" '$1 ~ /^oaitun/ && index($3,n)==1 {split($3,a,\"/\"); print a[1]; exit}' <<<\"$UE_ADDRS\")\n"
         "  dev=$(awk -v n=\"$net\" '$1 ~ /^oaitun/ && index($3,n)==1 {print $1; exit}' <<<\"$UE_ADDRS\")\n"),
        ("    \"$name\" \"$upf\" \"$addr\" \"$weight\" \"$loss\" \"${rtt:-n/a}\"\n",
         "    \"$name\" \"$upf\" \"$addr\" \"$weight\" \"$loss on $dev\" \"${rtt:-n/a}\"\n"),
    ]))
    files.append(H("finalpaper/scripts/delivered.py", [
        ("            out['telem_rtt_p50'] = float(rm.group(1))\n    return out\n",
         "            out['telem_rtt_p50'] = float(rm.group(1))\n"
         "\n"
         "    # extra slices (six_slice): x_<NAME>.json is the iperf3 stand-in flow on that slice;\n"
         "    # delivered = its sum_received (UE-side receiver on DL), exactly like iperf/SD8\n"
         "    for f in sorted(glob.glob(os.path.join(p, 'x_SD*.json'))):\n"
         "        name = os.path.basename(f)[2:-5]\n"
         "        try:\n"
         "            r = json.load(open(f))['end']['sum_received']\n"
         "            out.setdefault('extra', {})[name] = (r['bits_per_second'] / 1e6\n"
         "                                                 if r.get('bits_per_second') else None)\n"
         "        except (OSError, ValueError, KeyError) as e:\n"
         "            out.setdefault('extra', {})[name] = None\n"
         "            out.setdefault('extra_err', {})[name] = str(e)\n"
         "    return out\n"),
        ("                return {'cam': int(pairs.get('1', 60)), 'iperf': int(pairs.get('8', 30)),\n"
         "                        'telem': int(pairs.get('3', 10))}, True\n",
         "                w = {'cam': int(pairs.get('1', 60)), 'iperf': int(pairs.get('8', 30)),\n"
         "                     'telem': int(pairs.get('3', 10))}\n"
         "                w.update({'SD' + k: int(v) for k, v in pairs.items() if k and k not in ('1', '8', '3')})\n"
         "                return w, True\n"),
        ("        return {'cam': mm.get(1, 60), 'iperf': mm.get(8, 30), 'telem': mm.get(3, 10)}, False\n",
         "        w = {'cam': mm.get(1, 60), 'iperf': mm.get(8, 30), 'telem': mm.get(3, 10)}\n"
         "        w.update({'SD%d' % k: v for k, v in mm.items() if k not in (1, 8, 3)})\n"
         "        return w, False\n"),
        ("        vals = [r.get('cam_mbps'), r.get('iperf_mbps'), r.get('telem_mbps')]\n",
         "        vals = [r.get('cam_mbps'), r.get('iperf_mbps'), r.get('telem_mbps')] + list(r.get('extra', {}).values())\n"),
        ("        print(f'    {\"TOTAL\":<10}{tot:>9.2f} Mb')\n",
         "        for name, v in sorted(r.get('extra', {}).items()):\n"
         "            src = 'x_%s.json sum_received (iperf3 stand-in)' % name\n"
         "            wx = w.get(name, 0)\n"
         "            if v is None:\n"
         "                print(f'    {name:<10}{\"n/a\":>11}{\"\":>9}{wx:>7}%{\"\":>9}   {r.get(\"extra_err\", {}).get(name, src)}')\n"
         "                continue\n"
         "            sh = v / tot * 100 if tot else 0\n"
         "            print(f'    {name:<10}{v:>9.2f} Mb{sh:>8.1f}%{wx:>7}%{sh-wx:>+8.1f}pp   {src}')\n"
         "        print(f'    {\"TOTAL\":<10}{tot:>9.2f} Mb')\n"),
    ]))
    return files


# --------------------------------------------------------------------------- emit
def header(name, title, files, extra_lines=()):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    h = ["# %s -- %s" % (name, title),
         "# GENERATED by app_layer/rig/six_slice/gen_patches.py at %s against the WORKING TREE." % now,
         "# Re-run the generator before applying (the tree moves); then: patch --dry-run -p1 < this file",
         "# Cut against (md5 of the working-tree file; '-' = new file):"]
    for rel, old, _ in files:
        h.append("#   %s  %s" % (md5(rel) if old is not None else "-", rel))
    h += ["# " + x for x in extra_lines]
    return "\n".join(h) + "\n"


def assemble(name, title, files, extra_lines=()):
    body = "".join(udiff(rel, old, new) for rel, old, new in files)
    text = header(name, title, files, extra_lines) + body
    leak_gate(name, text)
    return text


def dry_run(path):
    r = subprocess.run(["patch", "--dry-run", "-p1", "-d", REPO, "-i", path],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    return r.returncode, r.stdout


def rank_tables(stage, weights=None):
    st = STAGES[stage]
    w = weights or st["weights"]
    return "\n".join([OM.format_table(w, st["order"], mixed_value=m) for m in (0.2, 0.29)])


def main(argv=None):
    ap = argparse.ArgumentParser(description="six_slice stage-diff generator (writes app_layer/rig/six_slice only)")
    ap.add_argument("--check", action="store_true", help="build in memory, report, write nothing")
    ap.add_argument("--iq-image", default=IQ_IMAGE_DEFAULT)
    ap.add_argument("--iq-bind", default=IQ_BIND_DEFAULT,
                    help="host source of the /iqsnap bind mount (spec: /dev/shm/iqsnap/<container>)")
    ap.add_argument("--iq-opts", default=IQ_OPTS_DEFAULT)
    ap.add_argument("--weights", action="append", default=[],
                    help="override, e.g. s4_iq=30/10/10/50 (must pass the ownership rules)")
    ap.add_argument("--bare-n4", metavar="MIN/MAX",
                    help="bare {sst=1} row for the N=4 stages instead of keeping the working tree's, "
                         "e.g. 0/10 (D6's N>=5 setting) if s4 attaches fail")
    ap.add_argument("--bare", action="append", default=[], metavar="STAGE=MIN/MAX",
                    help="bare {sst=1} row for one stage, e.g. s2_iq_tel=0/10")
    a = ap.parse_args(argv)
    for ov in a.bare:
        st, mm = ov.split("=", 1)
        STAGES[st]["bare"] = tuple(int(x) for x in mm.split("/"))
    if a.bare_n4:
        lo, hi = (int(x) for x in a.bare_n4.split("/"))
        for st in STAGES.values():
            if len(st["order"]) == 4:
                st["bare"] = (lo, hi)

    for ov in a.weights:
        st, w = ov.split("=", 1)
        STAGES[st]["weights"] = [int(x) for x in w.split("/")]
    rc = 0
    for st, d in STAGES.items():
        v = OM.violations(d["weights"], d["order"])
        if sum(d["weights"]) != 100:
            v.append("weights sum to %d, not 100" % sum(d["weights"]))
        if v:
            print("REFUSING %s weights %s: %s" % (st, d["weights"], "; ".join(v)))
            return 2

    try:
        baseline_state()
        base_ok = True
    except NotBaseline as e:
        base_ok = False
        print("WORKING TREE IS NOT THE 3-SLICE BASELINE: %s" % e)
        print("  A stage diff is probably applied. Reverse it first: patch -R -p1 < app_layer/rig/six_slice/proposed_patches/<stage>.diff")
        for st in STAGES:
            p = os.path.join(PP, st + ".diff")
            if os.path.exists(p):
                r = subprocess.run(["patch", "--dry-run", "-R", "-p1", "-d", REPO, "-i", p],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                if r.returncode == 0:
                    print("  -> %s.diff reverse-applies cleanly: the tree is AT %s" % (st, st))
        print("  Stage diffs NOT regenerated.")
        rc = 3

    outputs = {}
    manifest = {"generated": datetime.datetime.now().isoformat(timespec="seconds"),
                "repo": REPO, "stages": {}, "harness": {}, "ue_side": {}}
    if base_ok:
        for st, d in STAGES.items():
            try:
                files = build_stage(st, a.iq_image, a.iq_bind, a.iq_opts)
            except (AnchorError, NotBaseline) as e:
                print("STAGE %s: %s -- no diff written" % (st, e))
                rc = 4
                continue
            extra = ["Stage %s: %s (N=%d data slices)." % (st, " ".join(d["order"]), len(d["order"])),
                     "UL weights %s -- DEFAULTS, need the user's yes (README 'Weights')." %
                     "/".join(map(str, d["weights"])),
                     "Bare {sst=1}: %s." % ("kept as in the working tree" if d["bare"] == "keep"
                                            else "min %d / max %d (D6)" % d["bare"])]
            if not ran_extends_base3(st):
                extra.append("RAN side (gNB snssaiList, policy, UE) = %s only; the core stays a superset: %s."
                             % (" ".join(d["order"]), " ".join(s["name"] for s in core_slices(st))))
                extra.append("UE tunnels: %s (the first pdu_sessions entry is oaitun_ue1 whatever its id)."
                             % ", ".join("%s=%s" % kv for kv in tunnel_map(st).items()))
            if d["blocked"]:
                extra.append("BLOCKED: " + d["blocked"])
            if d["iq"]:
                extra.append("IQ: compose-ue-iq.yaml (image %s, bind %s:/iqsnap, %s)."
                             % (a.iq_image, a.iq_bind, a.iq_opts))
            extra.append("UE side (NOT in this diff): ue_side/pdu_sessions_%s.conf via ue_side/apply_ue_conf.py"
                         % st)
            outputs[st + ".diff"] = assemble(st, d["note"], files, extra)
            outputs["../ue_side/pdu_sessions_%s.conf" % st] = (
                "# pdu_sessions block for six_slice %s -- %s\n"
                "# GENERATED by gen_patches.py. Apply on the UE host with apply_ue_conf.py (anchor-robust:\n"
                "# replaces only the pdu_sessions = ( ... ); block, backs the file up, prints a diff).\n"
                % (st, " ".join(d["order"])) + pdu_block(st))
            manifest["stages"][st] = {
                "order": d["order"], "weights": d["weights"],
                "bare": d["bare"], "blocked": d["blocked"], "iq": d["iq"],
                "files": {rel: (md5(rel) if old is not None else None) for rel, old, _ in files},
                "expected": {"snssaiList_entries": len(d["order"]) + 1,
                             "slice_init_complete": len(d["order"]) + 2,
                             "updated_slice_lines": len(d["order"]) + 1,
                             "tunnels": tunnel_map(st),
                             "core_slices": [s["name"] for s in core_slices(st)],
                             "ue_pdu_order": [s["pdu"] for s in pdu_order(st)],
                             "ue_registered_total": len(d["order"])},
                "rank_table_0.2": OM.format_table(d["weights"], d["order"]),
            }
    try:
        hf = build_harness()
        outputs["30_harness.diff"] = assemble(
            "30_harness", "N-aware OTA harness: exactly N tunnels + per-subnet check, N flows", hf,
            ["Adds finalpaper/scripts/slice_table.sh (sourced). N and the slice order come from the live",
             "slice_policy.json, so this diff is stage-independent and keeps 3-slice behaviour at N=3.",
             "These scripts are in use by the live campaign: apply only after it has ended.",
             "After applying: re-stage the UE launcher (finalpaper/scripts/stage_ue_generators.sh)."])
        manifest["harness"] = {rel: (md5(rel) if old is not None else None) for rel, old, _ in hf}
    except (AnchorError, NotBaseline) as e:
        print("HARNESS: %s -- 30_harness.diff not written" % e)
        rc = rc or 5
    try:
        su = [build_start_ue()]
        outputs["../ue_side/start-ue.sh.diff"] = assemble(
            "start-ue.sh", "poll for N PDU-session tunnels instead of a fixed 20 s wait", su,
            ["GATE0_UE_HOST.md: the UE host's live start-ue.sh is identical to the repo copy (md5 eb74953a...).",
             "Check `md5sum start-ue.sh` on the UE host before applying there; N is read from the live ue.conf."])
        manifest["ue_side"]["start-ue.sh"] = md5(su[0][0])
        outputs["../ue_side/start-ue.poll.snippet.sh"] = (
            "# start-ue.sh snippet (six_slice): replaces the 3 lines\n#\n"
            + "".join("#   " + l + "\n" for l in START_UE_OLD.splitlines())
            + "#\n# Use it by hand only if the UE host's start-ue.sh differs from the repo copy\n"
              "# (else apply start-ue.sh.diff). It needs $UE_CONF and $UE_PID, which start-ue.sh sets.\n"
            + START_UE_NEW)
    except AnchorError as e:
        print("START-UE: %s" % e)
        rc = rc or 6

    # report + write
    for name, text in sorted(outputs.items()):
        path = os.path.normpath(os.path.join(PP, name))
        prev = open(path).read() if os.path.exists(path) else None
        same = prev is not None and prev.split("\n# Cut against")[1:] == text.split("\n# Cut against")[1:]
        status = "unchanged" if same else ("NEW" if prev is None else "CHANGED")
        if not a.check:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fp:
                fp.write(text)
        print("%-34s %s" % (os.path.relpath(path, HERE), status))
    if not a.check:
        with open(os.path.join(PP, "MANIFEST.json"), "w") as fp:
            json.dump(manifest, fp, indent=2)
            fp.write("\n")
        with open(os.path.join(UES, "MANIFEST.json"), "w") as fp:
            json.dump({"ue_side": manifest["ue_side"], "generated": manifest["generated"]}, fp, indent=2)
            fp.write("\n")

    # dry-run every diff against the working tree (read-only)
    print("\npatch --dry-run -p1 against the working tree:")
    for name in sorted(outputs):
        if not name.endswith(".diff"):
            continue
        if a.check:
            fd, path = tempfile.mkstemp(suffix=".diff")
            with os.fdopen(fd, "w") as fp:
                fp.write(outputs[name])
        else:
            path = os.path.normpath(os.path.join(PP, name))
        code, out = dry_run(path)
        if a.check:
            os.unlink(path)
        print("  %-28s %s" % (os.path.basename(name), "OK" if code == 0 else "FAILED (rc %d)" % code))
        if code:
            print("    " + out.replace("\n", "\n    "))
            rc = rc or 7
    for st, d in STAGES.items():
        if d["blocked"]:
            print("\nNOTE: %s is BLOCKED: %s" % (st, d["blocked"]))
    return rc


if __name__ == "__main__":
    sys.exit(main())
