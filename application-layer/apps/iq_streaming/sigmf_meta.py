# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""sigmf_meta.py: the SigMF metadata of one IQ snapshot, shared by both ends of the IQ slice.

The UE-host sender (client/iq_sender.py) builds each snapshot's SigMF pair, saves it on the UE host, and sends
the same bytes. The server (server/iq_server.py) stores the pair exactly as received. Keeping the builder in one
file means a pair on the UE and its copy on the workstation are byte-identical.

Spec: docs/three_slices/IQSNAP_SPEC_v1.0.md rev 3, section 14 (SigMF). Standard library only, Python 3.7+.
"""
import collections
import json
import os
import time

import iqsnap_layout as L


def encode(sigmf):
    """The exact bytes of a .sigmf-meta file."""
    return json.dumps(sigmf, indent=1, allow_nan=False).encode()


REPORT_EXT = ".report.json"         # the workstation's signal report for a pair (signal_report.py), beside the pair


def encode_report(rep):
    return json.dumps(rep, indent=1, allow_nan=False).encode()


def base_name(instance_id, pub_index, antenna, n_ant):
    """iq_<instance:016x>_<pub_index:09d>[_a<k>] (add .sigmf-data / .sigmf-meta)."""
    return "iq_%016x_%09d%s" % (instance_id, pub_index, ("_a%d" % antenna) if n_ant > 1 else "")


def iso_utc(ns):
    """ISO-8601 UTC with microseconds and a Z suffix (SigMF core:datetime)."""
    s, rem = divmod(int(ns), 1000000000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(s)) + ".%06dZ" % (rem // 1000)


def build_sigmf(m, antenna):
    """The SigMF meta dict for one antenna of one snapshot. m is the IQS1 meta JSON (iq_sender.build_meta)."""
    hdr = m.get("hdr", {})
    fs = m.get("sample_rate_hz") or hdr.get("sample_rate_hz")
    rxshift = int(m.get("rxshift", -1))
    when = m.get("wall_cal_ns") or m.get("wall_naive_ns") or m.get("wall_ns_first")
    g = collections.OrderedDict()
    g["core:datatype"] = "ci16_le"
    g["core:sample_rate"] = fs
    g["core:version"] = "1.0.0"
    g["core:num_channels"] = 1
    g["core:recorder"] = "oai-nr-uesoftmodem iqsnap 1.0"
    g["core:hw"] = L.hw_label(int(m.get("dev_type", 0)), rxshift)
    g["core:description"] = "iqsnap snapshot instance %s pub_index %d antenna %d" % (
        m["instance_id"], m["pub_index"], antenna)
    g["core:extensions"] = [{"name": "oai", "version": "1.0.0", "optional": True}]
    # identity
    g["oai:instance_id"] = m["instance_id"]
    g["oai:pub_index"] = m["pub_index"]
    g["oai:epoch"] = m.get("epoch")
    g["oai:status"] = m.get("status")
    g["oai:status_name"] = L.STATUS_NAMES.get(m.get("status"), "UNK")
    g["oai:flags"] = L.entry_flag_names(int(m.get("flags", 0)))
    g["oai:flags_raw"] = m.get("flags")
    g["oai:req_id"] = str(m.get("req_id", "0"))
    g["oai:src_tag"] = hdr.get("src_tag")
    g["oai:image"] = hdr.get("image")
    g["oai:provenance"] = hdr.get("provenance")
    g["oai:layout"] = "1"
    g["oai:ver_minor"] = m.get("ver_minor")
    g["oai:minor_features"] = m.get("minor_features")
    g["oai:host"] = m.get("host")
    # timing
    g["oai:t0_ticks"] = m.get("t0_ticks")
    g["oai:first_ts"] = m.get("first_ts")
    g["oai:global_index"] = m.get("global_index")
    g["oai:wall_ns_first"] = m.get("wall_ns_first")
    g["oai:wall_ns_last"] = m.get("wall_ns_last")
    g["oai:wall_naive_ns"] = m.get("wall_naive_ns")
    g["oai:wall_cal_ns"] = m.get("wall_cal_ns")
    g["oai:wall_cal_spread_us"] = m.get("wall_cal_spread_us")
    g["oai:tsc_first"] = m.get("tsc_first")
    g["oai:copy_tsc"] = m.get("copy_tsc")
    g["oai:created_realtime_ns"] = hdr.get("created_realtime_ns")
    # RF
    g["oai:dl_carrier_hz"] = m.get("dl_carrier_hz")
    g["oai:rx_center_hz"] = m.get("rx_center_hz")
    g["oai:tune_offset_hz"] = m.get("tune_offset_hz")
    g["oai:sync_cfo_hz"] = m.get("sync_cfo_hz")
    g["oai:cont_fo_hz"] = m.get("cont_fo_hz")
    g["oai:dl_doppler_hz"] = m.get("dl_doppler_hz")
    g["oai:dev_type"] = m.get("dev_type")
    g["oai:rxshift"] = rxshift
    g["oai:card"] = m.get("card")
    # gain: power calibration must use rx_gain_applied_db (an init-time UHD clamp is invisible to iqsnap)
    g["oai:rx_gain_applied_db"] = m.get("rx_gain_applied_db")
    g["oai:rx_gain_requested_db"] = m.get("rx_gain_requested_db")
    g["oai:rx_gain_offset_db"] = m.get("rx_gain_offset_db")
    g["oai:rx_total_gain_db"] = m.get("rx_total_gain_db")
    if rxshift >= 0:
        g["oai:full_scale"] = 2 ** (15 - rxshift)
    # grid
    for k in ("n_rb_dl", "first_carrier_offset", "ssb_start_subcarrier", "ofdm_symbol_size", "nb_prefix_samples0",
              "nb_prefix_samples", "first_sym_samp", "slots_per_frame", "slots_per_subframe", "samples_per_subframe",
              "numerology", "period_ms", "dur_ms", "start_slot", "frame_mod", "frame_rem", "static_flags"):
        g["oai:" + k] = hdr.get(k)
    g["oai:nid_cell"] = m.get("nid_cell")
    g["oai:antenna"] = antenna
    g["oai:n_ant"] = m.get("n_ant")
    g["oai:nsamps"] = m.get("nsamps")
    g["oai:nslots"] = m.get("nslots")
    cap = collections.OrderedDict()
    cap["core:sample_start"] = 0
    cap["core:frequency"] = m.get("rx_center_hz")          # the baseband centre (spec F9)
    if when is not None:
        cap["core:datetime"] = iso_utc(int(when))
    cap["core:global_index"] = m.get("global_index")
    cap["oai:hfn"] = m.get("first_hfn")
    cap["oai:frame"] = m.get("first_frame")
    cap["oai:slot"] = m.get("first_slot")
    anns = []
    for d in m.get("slots", []):
        sflags = int(d.get("sflags", 0))
        a = collections.OrderedDict()
        a["core:sample_start"] = d["offset"]
        a["core:sample_count"] = d["len"]
        a["core:label"] = "f%d.s%d %s" % (d["frame"], d["slot"], L.slot_type_label(int(d["rx_slot_type"]), sflags))
        a["oai:abs_slot"] = d.get("abs_slot")
        a["oai:ticks"] = d.get("ticks")
        a["oai:iq_shift"] = d.get("iq_shift")
        a["oai:read_block_size"] = d.get("read_block_size")
        a["oai:rx_slot_type"] = d.get("rx_slot_type")
        a["oai:cfg_received"] = bool(sflags & L.SF_CFG_RECEIVED)
        a["oai:sflags"] = L.slot_flag_names(sflags)
        a["oai:wall_ns"] = str(d.get("wall_ns"))
        a["oai:hfn"] = d.get("hfn")
        anns.append(a)
    return collections.OrderedDict([("global", g), ("captures", [cap]), ("annotations", anns)])


def meta_texts(meta):
    """The exact .sigmf-meta bytes of each antenna of one snapshot (m = iq_sender.build_meta output)."""
    return [encode(build_sigmf(meta, a)) for a in range(int(meta["n_ant"]))]


class LocalSigmf(object):
    """Saves each snapshot as a SigMF pair on the UE host before it is sent, and keeps only the newest ones.

    Cost per snapshot (1 ms, 184 kB): one copy of the ring bytes into a file plus a few kB of JSON, both in
    tmpfs. The samples are already ci16_le, so nothing is converted. A failed save is counted and logged once;
    it never stops the snapshot from being sent. It refuses a directory inside the ring's directory, so it can
    never touch the ring file."""

    def __init__(self, directory, keep=120, log=None, forbidden_dir=None):
        self.dir, self.keep = directory or "", keep
        self.log = log or (lambda msg: None)
        self.saved = 0
        self.errors = 0
        self.reports = 0
        self.report_errors = 0
        self.kept = collections.deque()             # base paths on disk, oldest first
        if self.dir and forbidden_dir:
            d, f = os.path.realpath(self.dir), os.path.realpath(forbidden_dir)
            if d == f or d.startswith(f + os.sep):
                self.log("SigMF on the UE disabled: %s is inside the ring directory %s" % (self.dir, forbidden_dir))
                self.dir = ""
        if self.dir:
            try:
                os.makedirs(self.dir, exist_ok=True)
            except OSError as e:
                self.log("SigMF on the UE disabled: cannot create %s: %s" % (self.dir, e))
                self.dir = ""

    def save(self, meta, payload, texts):
        if not self.dir:
            return
        n_ant, nb = int(meta["n_ant"]), int(meta["nsamps"]) * 4
        inst, idx = int(meta["instance_id"], 16), int(meta["pub_index"])
        try:
            bases = [os.path.join(self.dir, base_name(inst, idx, a, n_ant)) for a in range(n_ant)]
            for a, base in enumerate(bases):        # data first, meta last: a meta file means the pair is complete
                self._write(base + ".sigmf-data", payload[a * nb:(a + 1) * nb])
            for a, base in enumerate(bases):
                self._write(base + ".sigmf-meta", texts[a])
        except OSError as e:
            if not self.errors:
                self.log("SigMF save failed in %s: %s (snapshots are still sent)" % (self.dir, e))
            self.errors += 1
            return
        self.saved += 1
        self.kept.append(bases)
        while len(self.kept) > max(self.keep, 0):
            for base in self.kept.popleft():
                for ext in (".sigmf-meta", ".sigmf-data", REPORT_EXT):
                    try:
                        os.remove(base + ext)
                    except OSError:
                        pass

    def save_report(self, rep):
        """The workstation's signal report for one recording: <pair>.report.json beside the pair, and latest.report.json
        (always the newest, for other apps on the UE host to read). Kept and deleted with its pair."""
        if not self.dir:
            return
        try:
            body = encode_report(rep)
            base = os.path.join(self.dir, base_name(int(rep["instance_id"], 16), int(rep["pub_index"]),
                                                    int(rep.get("antenna") or 0), int(rep.get("n_ant") or 1)))
            if os.path.exists(base + ".sigmf-meta"):              # its pair is still kept on the UE
                self._write(base + REPORT_EXT, body)
            self._write(os.path.join(self.dir, "latest" + REPORT_EXT), body)
            self.reports += 1
        except (OSError, KeyError, TypeError, ValueError) as e:
            if not self.report_errors:
                self.log("signal report save failed in %s: %s" % (self.dir, e))
            self.report_errors += 1

    @staticmethod
    def _write(path, data):
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:                 # tmpfs: no fsync needed
            fh.write(data)
        os.replace(tmp, path)
