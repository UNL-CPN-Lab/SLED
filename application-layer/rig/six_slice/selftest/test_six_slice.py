#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""test_six_slice.py -- check every generated six_slice diff, offline.

    cd <repo>
    python3 app_layer/rig/six_slice/selftest/test_six_slice.py -v

For each stage diff it copies the files the diff touches into a temp dir, applies the diff there with
GNU patch (forward), runs the PHASE1_PLAN 6.3 asserts on the PATCHED copy, reverses it and checks the
copy is byte-identical to the working tree again (new files removed). It also dry-runs every diff
against the real working tree (read-only), checks the md5s each diff was cut against still match, and
exercises the harness helper (slice_table.sh) and the UE-side tools on scratch copies.

It never applies anything to the repo, never touches docker, never runs a harness or campaign script.
"""
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SIX = os.path.dirname(HERE)
REPO = os.path.abspath(os.path.join(SIX, "..", "..", ".."))
PP = os.path.join(SIX, "proposed_patches")
UES = os.path.join(SIX, "ue_side")
CFG4 = "configs/config4-n46-5500"
sys.dont_write_bytecode = True   # keep app_layer/rig/six_slice free of __pycache__
sys.path.insert(0, SIX)
import gen_patches as G  # noqa: E402
import ownership_model as OM  # noqa: E402

import yaml  # PyYAML 6 on the workstation

CRED_RE = G.CRED_RE


def readf(path):
    with open(path) as fp:
        return fp.read()


def md5_of(path):
    with open(path, "rb") as fp:
        return hashlib.md5(fp.read()).hexdigest()


def diff_targets(diff_text):
    """[(rel, cut_md5 or None)] from the header and the +++ lines."""
    cut = dict((rel, m) for m, rel in re.findall(r"^#   ([0-9a-f]{32}|-)  (\S+)$", diff_text, re.M))
    rels = re.findall(r"^\+\+\+ b/(\S+)", diff_text, re.M)
    return [(r, None if cut.get(r) in (None, "-") else cut[r]) for r in rels]


def config4_files():
    """Every config4 text file (the 47 MB softmodem binary and backups are skipped)."""
    out = []
    for sub in ("", "core"):
        d = os.path.join(REPO, CFG4, sub)
        for fn in sorted(os.listdir(d)):
            p = os.path.join(d, fn)
            if os.path.isfile(p) and os.path.getsize(p) < 1 << 20 and ".bak" not in fn:
                out.append(os.path.relpath(p, REPO))
    return out


def scratch_copy(rels):
    td = tempfile.mkdtemp(prefix="six_slice_")
    for rel in rels:
        src = os.path.join(REPO, rel)
        if os.path.exists(src):
            dst = os.path.join(td, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
    return td


def patch(td, diff_path, reverse=False):
    cmd = ["patch", "-p1", "--batch", "-d", td, "-i", diff_path] + (["-R"] if reverse else [])
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)


def strip_comments(conf):
    return re.sub(r"(?m)#.*$|//.*$", "", re.sub(r"/\*.*?\*/", "", conf, flags=re.S))


def snssai_list(gnb_text):
    """Entries plus a libconfig-syntax check of the list (commas between elements)."""
    body = re.search(r"snssaiList\s*=\s*\((.*?)\)\s*;", strip_comments(gnb_text), re.S).group(1)
    elems = re.findall(r"\{[^{}]*\}", body)
    rest = re.sub(r"\{[^{}]*\}", "E", body)
    ok = re.fullmatch(r"\s*E(\s*,\s*E)*\s*", rest) is not None
    ents = []
    for e in elems:
        sst = int(re.search(r"sst\s*=\s*(\d+)", e).group(1))
        m = re.search(r"sd\s*=\s*(0x[0-9a-fA-F]+)", e)
        ents.append((sst, int(m.group(1), 16) if m else None))
    return ents, ok


def load_add_user(path):
    """Import add_user_slices.py with pymongo stubbed; return make_subscriber's slice list."""
    stub = types.ModuleType("pymongo")
    stub.MongoClient = None
    saved = sys.modules.get("pymongo")
    sys.modules["pymongo"] = stub
    try:
        ns = {"__name__": "add_user_slices"}
        exec(compile(readf(path), path, "exec"), ns)
    finally:
        if saved is None:
            del sys.modules["pymongo"]
        else:
            sys.modules["pymongo"] = saved
    return ns["make_subscriber"]("x", "k", "o", "a")["slice"]


class StageChecks:
    """Mixin: the asserts for one stage, run on the patched scratch copy."""
    stage = None

    @classmethod
    def setUpClass(cls):
        cls.st = G.STAGES[cls.stage]
        cls.order = cls.st["order"]
        cls.N = len(cls.order)
        cls.diff_path = os.path.join(PP, cls.stage + ".diff")
        cls.diff = readf(cls.diff_path)
        cls.targets = diff_targets(cls.diff)
        cls.td = scratch_copy(config4_files() + [r for r, _ in cls.targets])
        cls.fwd = patch(cls.td, cls.diff_path)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.td, ignore_errors=True)

    def p(self, rel):
        return os.path.join(self.td, rel)

    def text(self, rel):
        return readf(self.p(rel))

    # ---- the diff itself
    def test_00_applies_forward_on_scratch_copy(self):
        self.assertEqual(self.fwd.returncode, 0, self.fwd.stdout)

    def test_01_dry_run_against_working_tree(self):
        r = subprocess.run(["patch", "--dry-run", "-p1", "-d", REPO, "-i", self.diff_path],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_02_cut_md5_matches_working_tree(self):
        stale = [(rel, m, md5_of(os.path.join(REPO, rel))) for rel, m in self.targets
                 if m and md5_of(os.path.join(REPO, rel)) != m]
        self.assertFalse(stale, "working tree moved since the cut; re-run gen_patches.py: %s" % stale)

    def test_03_no_credential_lines(self):
        bad = [l for l in self.diff.splitlines() if CRED_RE.search(l) or G.SECRET_RE.search(l[1:])]
        self.assertFalse(bad, "credential-looking lines in the diff")

    def test_04_reverse_restores_working_tree(self):
        td = scratch_copy([r for r, _ in self.targets])
        try:
            self.assertEqual(patch(td, self.diff_path).returncode, 0)
            r = patch(td, self.diff_path, reverse=True)
            self.assertEqual(r.returncode, 0, r.stdout)
            for rel, m in self.targets:
                src, dst = os.path.join(REPO, rel), os.path.join(td, rel)
                if m is None and not os.path.exists(src):
                    self.assertFalse(os.path.exists(dst), "patch -R left new file %s behind" % rel)
                else:
                    self.assertEqual(md5_of(dst), md5_of(src), "%s differs after patch -R" % rel)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    # ---- PHASE1_PLAN 6.3 asserts
    def test_10_snssai_at_most_7_and_syntax(self):
        ents, ok = snssai_list(self.text(CFG4 + "/gnb.conf"))
        self.assertTrue(ok, "snssaiList is not a comma-separated list after stripping comments")
        self.assertLessEqual(len(ents), 7)
        self.assertEqual(ents, [(1, None)] + [(1, G.IDENT[n]["sd"]) for n in self.order])

    def test_11_every_sd_has_policy_row_same_order_decimal_matches_hex(self):
        ents, _ = snssai_list(self.text(CFG4 + "/gnb.conf"))
        rows = json.loads(self.text(CFG4 + "/slice_policy.json"))["rrmPolicyRatio"]
        self.assertNotIn("sd", rows[0], "bare {sst=1} row must be first")
        self.assertEqual([e[1] for e in ents if e[1] is not None], [r["sd"] for r in rows[1:]],
                         "policy rows must equal the snssaiList SDs, in the same order")
        for r in rows[1:]:
            self.assertIsInstance(r["sd"], int)          # decimal in JSON; gNB matches it to the hex

    def test_12_min_equals_max_and_sum_min_le_100(self):
        rows = json.loads(self.text(CFG4 + "/slice_policy.json"))["rrmPolicyRatio"]
        for r in rows[1:]:
            self.assertEqual(r["min_ratio"], r["max_ratio"], r)
            self.assertEqual(r.get("dedicated_ratio", 0), 0)
        self.assertLessEqual(sum(r.get("min_ratio", 0) for r in rows), 100)
        self.assertEqual(sum(r["max_ratio"] for r in rows[1:]), 100, "data weights must sum to 100")
        self.assertEqual([r["max_ratio"] for r in rows[1:]], self.st["weights"])

    def test_13_bare_entry_rule(self):
        rows = json.loads(self.text(CFG4 + "/slice_policy.json"))["rrmPolicyRatio"]
        live = json.loads(readf(os.path.join(REPO, CFG4, "slice_policy.json")))["rrmPolicyRatio"][0]
        if self.st["bare"] == "keep":
            self.assertEqual(rows[0], live, "N<=4 stages keep the working-tree bare row")
        else:
            self.assertEqual((rows[0]["min_ratio"], rows[0]["max_ratio"]), tuple(self.st["bare"]))
        if self.N >= 5:
            self.assertEqual((rows[0]["min_ratio"], rows[0]["max_ratio"]), (0, 10), "N>=5: min 0 / max 10 (D6)")

    def test_14_ownership_full_slot_and_sd3_not_mixed_only(self):
        rows = json.loads(self.text(CFG4 + "/slice_policy.json"))["rrmPolicyRatio"]
        w = [r["max_ratio"] for r in rows[1:]]
        ul, mixed = OM.tdd_from_gnb_conf(self.p(CFG4 + "/gnb.conf"))
        self.assertEqual(OM.violations(w, self.order, ul_slots=ul, mixed_slots=mixed), [])
        o = OM.ownership(w, ul, mixed)
        self.assertTrue(o["stable"])
        sd3 = self.order.index("SD3")
        sd3_ranks = [r for r, x in enumerate(o["owners"][0]) if x == sd3]
        self.assertTrue(set(sd3_ranks) - {0, 5}, "SD3 only on mixed ranks %s" % sd3_ranks)

    def test_15_upf_subnets_equal_smf_session_and_pfcp(self):
        core = yaml.safe_load(self.text(CFG4 + "/core/open5gs-5gc.yml"))
        sess = {s["dnn"]: s["subnet"] for s in core["smf"]["session"]}
        pfcp = {u["dnn"][0]: u["address"] for u in core["smf"]["pfcp"]["client"]["upf"]}
        info = {(x["sd"], x["dnn"][0]) for x in core["smf"]["info"][0]["s_nssai"]}
        amf = [(x["sst"], x.get("sd")) for x in core["amf"]["plmn_support"][0]["s_nssai"]]
        nsi = [(x["s_nssai"]["sst"], x["s_nssai"].get("sd")) for x in core["nssf"]["sbi"]["client"]["nsi"]]
        core = [s["name"] for s in G.core_slices(self.stage)]      # the core is always a superset
        self.assertTrue(set(self.order) <= set(core))
        want_sd = [G.IDENT[n]["sd"] for n in core]
        self.assertEqual(amf, [(1, None)] + [(1, s) for s in want_sd])
        self.assertEqual(nsi, [(1, None)] + [(1, s) for s in want_sd])
        self.assertEqual(info, {(G.IDENT[n]["sd"], G.IDENT[n]["dnn"]) for n in core})
        ogs = set()
        for n in core:
            d = G.IDENT[n]
            upf = yaml.safe_load(self.text(CFG4 + "/core/upf-s%d.yaml" % d["sd"]))["upf"]
            us = upf["session"][0]
            self.assertEqual(us["subnet"], sess[d["dnn"]], n)
            self.assertEqual(us["dnn"], d["dnn"])
            self.assertEqual(upf["pfcp"]["server"][0]["address"], pfcp[d["dnn"]])
            self.assertEqual(upf["gtpu"]["server"][0]["address"], "10.55.0.%d" % d["upf_ip"])
            ogs.add(us["dev"])
        self.assertEqual(len(ogs), len(core), "ogstun names must be unique")
        self.assertEqual(len(set(sess.values())), len(sess), "subnets must be unique")

    def test_16_compose_upf_services_and_gnb_depends_on(self):
        c = yaml.safe_load(self.text(CFG4 + "/compose.yaml"))
        dep = set(c["services"]["gnb"]["depends_on"])
        for n in [s["name"] for s in G.core_slices(self.stage)]:
            d = G.IDENT[n]
            svc = c["services"][d["upf"]]
            self.assertEqual(svc["container_name"], d["upf"])
            self.assertEqual(svc["networks"]["core5g"]["ipv4_address"], "10.55.0.%d" % d["upf_ip"])
            self.assertIn("%s 10.%d.0.1/16" % (d["ogstun"], d["net"]), svc["command"])
            self.assertIn("./core/upf-s%d.yaml:/etc/open5gs/upf.yaml:ro" % d["sd"], svc["volumes"])
            self.assertIn(d["upf"], dep)
        self.assertEqual(c["services"]["gnb"]["network_mode"], "host")

    def test_17_default_slice_one_dnn_and_session_cap(self):
        sl = load_add_user(self.p(CFG4 + "/core/add_user_slices.py"))
        self.assertNotIn("sd", sl[0])
        self.assertEqual([s["name"] for s in sl[0]["session"]], ["srsapn"], "default slice must list only srsapn")
        got = [(s["sd"], [x["name"] for x in s["session"]]) for s in sl[1:]]
        core = [s["name"] for s in G.core_slices(self.stage)]
        self.assertEqual(got, [("%06x" % G.IDENT[n]["sd"], ["srsapn", G.IDENT[n]["dnn"]]) for n in core])
        for s in sl:
            self.assertLessEqual(len(s["session"]), 4, "OGS_MAX_NUM_OF_SESS=4")

    def test_18_tunnel_names_match_pdu_ids(self):
        snip = readf(os.path.join(UES, "pdu_sessions_%s.conf" % self.stage))
        ents = re.findall(r'id = (\d+); type = "IPv4"; dnn = "(\w+)"; nssai_sst = 1; nssai_sd = (0x[0-9a-f]+);', snip)
        self.assertEqual(len(ents), self.N)
        by_dnn = {G.IDENT[n]["dnn"]: G.IDENT[n] for n in self.order}
        tmap = G.tunnel_map(self.stage)
        ids = []
        for i, (pid, dnn, sd) in enumerate(ents):
            d = by_dnn[dnn]
            self.assertEqual(int(pid), d["pdu"])
            self.assertEqual(int(sd, 16), d["sd"])
            # nr_nas_msg.c:1571: the FIRST configured session is the default -> oaitun_ue1, whatever its id
            tun = "oaitun_ue1" if i == 0 else "oaitun_ue1p%s" % pid
            self.assertEqual(tun, tmap[d["name"]])
            ids.append(int(pid))
        self.assertEqual(ents[0][1], G.IDENT[self.order[0]]["dnn"],
                         "ue.conf's first entry must be the first policy slice (the harness expects it on oaitun_ue1)")
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(len(set(tmap.values())), self.N, "tunnel names must be unique")

    # ---- beyond the plan list
    def test_20_e1ap_and_gnb_image(self):
        env = self.text(CFG4 + "/.env")
        tag = re.search(r"^GNB_IMAGE=(\S+)$", env, re.M).group(1)
        if self.N <= 4:
            self.assertEqual(tag, "oai-gnb-slicing:v2.2-pcellfix", "4 sessions fit E1AP_MAX_NUM_PDU_SESSIONS=4")
            self.assertIsNone(self.st["blocked"])
        else:
            self.assertTrue(self.st["blocked"], "5+ sessions need the e1ap8 gNB: the stage must be marked BLOCKED")
            self.assertTrue(tag.endswith("-e1ap8"), tag)

    def test_21_expected_log_counts(self):
        ents, _ = snssai_list(self.text(CFG4 + "/gnb.conf"))
        rows = json.loads(self.text(CFG4 + "/slice_policy.json"))["rrmPolicyRatio"]
        # gnb_config.c: dl_num_slice = snssaiList entries + 1 (default slice 0)
        self.assertEqual(len(ents) + 1, self.N + 2)
        # gNB_scheduler_dlsch.c: one 'Updated slice' per policy row matching (sst, sd); bare sd = 0xffffff
        matched = [r for r in rows if (r["sst"], r.get("sd")) in set(ents)]
        self.assertEqual(len(matched), self.N + 1)

    def test_23_ue_registers_policy_order(self):
        # gNB_scheduler_dlsch.c:184-200: the hint carries sid (snssaiList position + 1) and the policy
        # max_ratio; the UE inserts sorted by sid. Expected 'Registered slice <sid> ... w=<w> (total=N)'.
        ents, _ = snssai_list(self.text(CFG4 + "/gnb.conf"))
        rows = json.loads(self.text(CFG4 + "/slice_policy.json"))["rrmPolicyRatio"]
        w_by_sd = {r["sd"]: r["max_ratio"] for r in rows if "sd" in r}
        reg = sorted((i + 1, w_by_sd[sd]) for i, (_, sd) in enumerate(ents) if sd is not None)
        self.assertEqual([w for _, w in reg], self.st["weights"])
        self.assertEqual(len(reg), self.N)
        self.assertLessEqual(self.N, 8, "cap8 UE slice table holds 8")

    def test_22_compose_ue_iq(self):
        rel = CFG4 + "/compose-ue-iq.yaml"
        if not self.st["iq"]:
            self.assertFalse(os.path.exists(self.p(rel)))
            return
        iq = yaml.safe_load(self.text(rel))["services"]["ue"]
        base = yaml.safe_load(readf(os.path.join(REPO, CFG4, "compose-ue.yaml")))["services"]["ue"]
        self.assertEqual(iq["image"], G.IQ_IMAGE_DEFAULT)
        self.assertIn(G.IQ_BIND_DEFAULT + ":/iqsnap", iq["volumes"])
        opts = [e for e in iq["environment"] if e.startswith("USE_ADDITIONAL_OPTIONS=")][0]
        self.assertIn("--iqsnap.enable 0", opts)
        self.assertNotIn("--iqsnap.enable 1", opts)
        self.assertNotIn("ipc", iq)
        self.assertNotIn("tmpfs", iq)
        for k in ("cpuset", "privileged", "cap_add", "ulimits", "network_mode", "container_name",
                  "entrypoint", "command"):
            self.assertEqual(iq.get(k), base.get(k), k)
        b_opts = [e for e in base["environment"] if e.startswith("USE_ADDITIONAL_OPTIONS=")][0]
        self.assertTrue(opts.startswith(b_opts.rstrip()), "radio options must be unchanged")
        self.assertEqual([v for v in iq["volumes"] if not v.endswith(":/iqsnap")], base["volumes"])


class S4CL(StageChecks, unittest.TestCase):
    stage = "s4_cl"


class S4IQ(StageChecks, unittest.TestCase):
    stage = "s4_iq"


class S5IQCL(StageChecks, unittest.TestCase):
    stage = "s5_iq_cl"


class S2IQTEL(StageChecks, unittest.TestCase):
    stage = "s2_iq_tel"

    def test_30_ran_only_iq_and_telemetry(self):
        ents, _ = snssai_list(self.text(CFG4 + "/gnb.conf"))
        self.assertEqual(ents, [(1, None), (1, 5), (1, 3)], "gNB: bare + IQ + telemetry, IQ first")
        rows = json.loads(self.text(CFG4 + "/slice_policy.json"))["rrmPolicyRatio"]
        self.assertEqual([(r.get("sd"), r["max_ratio"]) for r in rows[1:]], [(5, 90), (3, 10)])
        o = OM.ownership([90, 10])
        self.assertEqual(o["owners"][0], [0] * 9 + [1], "IQ ranks 0-8, telemetry rank 9")

    def test_31_core_untouched_for_sd1_sd8(self):
        core = yaml.safe_load(self.text(CFG4 + "/core/open5gs-5gc.yml"))
        dnns = [u["dnn"][0] for u in core["smf"]["pfcp"]["client"]["upf"]]
        self.assertEqual(dnns, ["srsapn1", "srsapn8", "srsapn3", "srsapn5"])
        for n in ("upf-s1.yaml", "upf-s8.yaml", "upf-s3.yaml"):
            self.assertEqual(md5_of(self.p(CFG4 + "/core/" + n)), md5_of(os.path.join(REPO, CFG4, "core", n)))


class Generator(unittest.TestCase):
    def test_regenerate_check_mode_is_clean(self):
        r = subprocess.run([sys.executable, os.path.join(SIX, "gen_patches.py"), "--check"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertNotIn("CHANGED", r.stdout, "outputs differ from a fresh cut; re-run gen_patches.py\n" + r.stdout)

    def test_s5_order_matters(self):
        # the reason CL precedes IQ in s5: the other order puts a weight-10 IQ on mixed rank 5
        self.assertTrue(OM.violations([30, 10, 10, 10, 40], ["SD1", "SD8", "SD3", "SD5", "SD6"]))
        self.assertFalse(OM.violations([30, 10, 10, 40, 10], ["SD1", "SD8", "SD3", "SD6", "SD5"]))

    def test_s2_order_matters(self):
        self.assertFalse(OM.violations([90, 10], ["SD5", "SD3"]))
        self.assertTrue(OM.violations([10, 90], ["SD3", "SD5"]), "telemetry first = mixed rank 0 only")

    def test_s2_pass_script_syntax(self):
        r = subprocess.run(["bash", "-n", os.path.join(SIX, "s2_pass.sh")], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_model_matches_plan_section7(self):
        _, rows = OM.summarize([60, 30, 10], ["SD1", "SD8", "SD3"])
        self.assertEqual([r["ranks_frame0"] for r in rows], [[0, 1, 2, 3, 4, 5], [6, 7, 8], [9]])
        self.assertEqual([round(r["slot_eq"], 1) for r in rows], [4.4, 3.0, 1.0])
        _, rows = OM.summarize([30, 10, 10, 40, 10], ["SD1", "SD8", "SD3", "SD4", "SD5"])
        self.assertEqual([round(r["slot_eq"], 1) for r in rows], [2.2, 1.0, 1.0, 3.2, 1.0])
        # a non-multiple-of-10 vector rotates between frames
        self.assertFalse(OM.ownership([25, 25, 25, 25])["stable"])

    def test_refuses_bad_weights(self):
        r = subprocess.run([sys.executable, os.path.join(SIX, "gen_patches.py"), "--check",
                            "--weights", "s5_iq_cl=30/10/10/10/40"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, 2, r.stdout)


class Harness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.diff_path = os.path.join(PP, "30_harness.diff")
        cls.diff = readf(cls.diff_path)
        cls.targets = diff_targets(cls.diff)
        cls.td = scratch_copy([r for r, _ in cls.targets])
        cls.fwd = patch(cls.td, cls.diff_path)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.td, ignore_errors=True)

    def test_applies_and_dry_runs(self):
        self.assertEqual(self.fwd.returncode, 0, self.fwd.stdout)
        r = subprocess.run(["patch", "--dry-run", "-p1", "-d", REPO, "-i", self.diff_path],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_cut_md5_and_no_credentials(self):
        stale = [rel for rel, m in self.targets if m and md5_of(os.path.join(REPO, rel)) != m]
        self.assertFalse(stale, "re-run gen_patches.py; moved: %s" % stale)
        self.assertFalse([l for l in self.diff.splitlines() if CRED_RE.search(l)])

    def test_reverse(self):
        td = scratch_copy([r for r, _ in self.targets])
        try:
            patch(td, self.diff_path)
            self.assertEqual(patch(td, self.diff_path, reverse=True).returncode, 0)
            for rel, m in self.targets:
                if m is None:
                    self.assertFalse(os.path.exists(os.path.join(td, rel)))
                else:
                    self.assertEqual(md5_of(os.path.join(td, rel)), m)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_syntax(self):
        for rel, _ in self.targets:
            p = os.path.join(self.td, rel)
            if rel.endswith(".sh"):
                r = subprocess.run(["bash", "-n", p], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   universal_newlines=True)
                self.assertEqual(r.returncode, 0, rel + ": " + r.stdout)
            elif rel.endswith(".py"):
                ast.parse(readf(p), p)

    def _table(self, policy_rows, script):
        pol = os.path.join(self.td, "policy.json")
        with open(pol, "w") as fp:
            json.dump({"rrmPolicyRatio": policy_rows}, fp)
        prog = "SLICE_POLICY=%s; . %s\n%s" % (pol, os.path.join(self.td, G.SLICE_TABLE_SH), script)
        r = subprocess.run(["bash", "-c", prog], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True)
        return r.stdout.strip()

    @staticmethod
    def _ip_out(tuns):
        return "\n".join("%d: %s    inet %s/16 scope global %s\\       valid_lft forever" % (i + 7, t, a, t)
                         for i, (t, a) in enumerate(tuns))

    def test_slice_table_every_stage(self):
        for st, d in list(G.STAGES.items()) + [("baseline", {"order": G.BASE3, "weights": [60, 30, 10]})]:
            rows = [{"sst": 1, "min_ratio": 0, "max_ratio": 1}] + [
                {"sst": 1, "sd": G.IDENT[n]["sd"], "min_ratio": w, "max_ratio": w}
                for n, w in zip(d["order"], d["weights"])]
            tmap = G.tunnel_map(st) if st in G.STAGES else {n: G.IDENT[n]["tun"] for n in d["order"]}
            good = [(tmap[n], "10.%d.0.7" % G.IDENT[n]["net"]) for n in d["order"]]
            swapped = [(t, a) for (t, _), (_, a) in zip(good, good[1:] + good[:1])] if len(good) > 1 else good
            lo = "1: lo    inet 127.0.0.1/8 scope host lo"
            fx = {"f1": lo + "\n" + self._ip_out(good),                       # all N, right subnets
                  "f2": self._ip_out(good[:-1]),                               # one missing
                  "f3": self._ip_out(good[:-1] + [(good[-1][0], "10.99.0.7")]),  # wrong subnet
                  "f4": self._ip_out(good + [("oaitun_ue1p9", "10.99.0.9")]),    # one too many
                  "f5": self._ip_out(swapped)}                                  # names shuffled, subnets right
            for k, v in fx.items():
                with open(os.path.join(self.td, k), "w") as fp:
                    fp.write(v + "\n")
            f = lambda k: '"$(cat %s)"' % os.path.join(self.td, k)  # noqa: E731
            out = self._table(rows, "\n".join([
                "echo N=$N_SLICES ERR=[$SLICE_TABLE_ERR]",
                "tunnels_ok %s && echo OK1 || echo BAD1:$TUN_WHY" % f("f1"),
                "tunnels_ok %s && echo OK2 || echo BAD2" % f("f2"),
                "tunnels_ok %s && echo OK3 || echo BAD3" % f("f3"),
                "tunnels_ok %s && echo OK4 || echo BAD4" % f("f4"),
                "tunnels_ok %s && echo OK5 || echo BAD5" % f("f5"),
                "echo BASE3=$SLICE_BASE3 PROBE=$(probe_net)",
                "echo XF=[$(slice_xflows)] XP=[$(slice_xports)]",
                "echo PS=[$(policy_str)]"]))
            self.assertIn("N=%d ERR=[]" % len(d["order"]), out, st)
            for tag in ("OK1", "BAD2", "BAD3", "BAD4", "OK5"):
                self.assertIn(tag, out, "%s: %s" % (st, out))
            ex = [n for n in d["order"] if n not in G.BASE3]
            xf = " ".join("%s:10.%d.:%d:%s" % (n, G.IDENT[n]["net"], 5210 + G.IDENT[n]["sd"],
                                           "1.5M" if n == "SD5" else "greedy") for n in ex)
            self.assertIn("XF=[%s]" % xf, out, st)
            # the policy string must be a substring of what ul_pass.sh logs as "policy: [...]"
            logged = str([(r.get("sd"), r["max_ratio"]) for r in rows])
            ps = re.search(r"PS=\[(.*)\]", out).group(1)
            self.assertIn(ps, logged, st)
            self.assertIn("BASE3=%s" % ("yes" if d["order"][:3] == G.BASE3 else "no"), out, st)
            want_probe = "10.46." if "SD8" in d["order"] else "10.%d." % G.IDENT[
                d["order"][d["weights"].index(max(d["weights"]))]]["net"]
            self.assertIn("PROBE=" + want_probe, out, st)

    def test_slice_table_non_base3_and_unknown_sd(self):
        rows = [{"sst": 1, "max_ratio": 1}] + [{"sst": 1, "sd": s, "min_ratio": 10, "max_ratio": 10}
                                               for s in (8, 1, 3)]
        out = self._table(rows, "echo ERR=[$SLICE_TABLE_ERR] BASE3=$SLICE_BASE3")
        self.assertIn("ERR=[] BASE3=no", out)
        rows.append({"sst": 1, "sd": 9, "min_ratio": 0, "max_ratio": 0})
        self.assertIn("no identity row", self._table(rows, "echo ERR=[$SLICE_TABLE_ERR]"))

    def test_passes_needing_base3_refuse_other_sets(self):
        for rel in ("finalpaper/scripts/ul_pass.sh", "finalpaper/scripts/dl_pass.sh",
                    "finalpaper/scripts/exp1_campaign.sh"):
            self.assertIn('[ "$SLICE_BASE3" = yes ] ||', readf(os.path.join(self.td, rel)), rel)


class UESide(unittest.TestCase):
    def test_apply_ue_conf_roundtrip_every_stage(self):
        td = tempfile.mkdtemp(prefix="six_slice_ue_")
        try:
            conf = os.path.join(td, "ue.conf")
            shutil.copy2(os.path.join(REPO, CFG4, "ue.conf"), conf)
            orig = md5_of(conf)
            ino = os.stat(conf).st_ino
            tool = os.path.join(UES, "apply_ue_conf.py")
            for st in G.STAGES:
                r = subprocess.run([sys.executable, tool, conf, "--stage", st], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, universal_newlines=True)
                self.assertEqual(r.returncode, 0, r.stdout)
                self.assertNotRegex(r.stdout, r"(?i)\b(key|opc)\s*=\s*\"[0-9a-f]{8}")
                self.assertEqual(os.stat(conf).st_ino, ino, "must edit in place (bind-mounted file)")
                self.assertIn(G.pdu_block(st), readf(conf))
                # the start-ue.sh poll counts exactly N sessions in this conf
                line = [l for l in G.START_UE_NEW.splitlines() if "N_WANT=${N_TUNNELS" in l][0].strip()
                n = subprocess.run(["bash", "-c", "UE_CONF=%s; %s; echo $N_WANT" % (conf, line)],
                                   stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
                self.assertEqual(n, str(len(G.STAGES[st]["order"])), st)
            r = subprocess.run([sys.executable, tool, conf, "--baseline"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertEqual(md5_of(conf), orig, "baseline must restore the original bytes")
            # refuses an unknown block
            txt = readf(conf).replace('dnn = "srsapn8"', 'dnn = "srsapn9"')
            with open(conf, "w") as fp:
                fp.write(txt)
            r = subprocess.run([sys.executable, tool, conf, "--stage", "s4_cl"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertNotEqual(r.returncode, 0)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_start_ue_diff(self):
        p = os.path.join(UES, "start-ue.sh.diff")
        r = subprocess.run(["patch", "--dry-run", "-p1", "-d", REPO, "-i", p], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stdout)
        td = scratch_copy([CFG4 + "/start-ue.sh"])
        try:
            self.assertEqual(patch(td, p).returncode, 0)
            r = subprocess.run(["bash", "-n", os.path.join(td, CFG4, "start-ue.sh")], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertEqual(r.returncode, 0, r.stdout)
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
