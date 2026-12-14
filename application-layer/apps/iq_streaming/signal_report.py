# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""signal_report.py: the signal report the workstation sends back down the IQ slice for every recording.

The UE records downlink IQ and sends it up as SigMF. For each recording the server computes, from the raw samples:

  * power: dBFS against oai:full_scale, and gain-normalised (dBFS minus the applied RX gain). Absolute dBm needs a
    one-time calibration constant (config_iq.DBM_AT_0DBFS_0DB_GAIN); until it is set, input_power_dbm is null;
  * clipping: the share of I/Q values at the ADC rail, and the headroom to it. The UE never checks this;
  * frequency offset: the CP-correlation estimate in the raw samples, and the residual after the UE's own
    correction (oai:cont_fo_hz), i.e. how well the UE's correction is working;
  * spectrum per PRB and occupancy: power of each of the 106 PRBs above the noise floor, over the downlink
    symbols, the share of (PRB, symbol) cells in use, and the SNR of the cells in use. This covers what the gNB
    sends to every UE, not just to ours.

Only downlink slots are used for the CFO and the spectrum (labels from the SigMF annotations). Needs numpy; the
server image (config_iq.SERVER_IMAGE) has it. The report is a few kB of JSON.
"""
import math
import os
import sys
import time

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
for _d in (_HERE, os.path.join(_HERE, "tools")):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import config_iq as C          # noqa: E402
import iq_read as R            # noqa: E402

VERSION = 1


def _db(x):
    """dB, clamped to [-200, 200] so the report stays valid JSON for silent or degenerate input."""
    x = float(x)
    if not math.isfinite(x):
        return 200.0
    return max(-200.0, min(200.0, 10.0 * math.log10(x))) if x > 0 else -200.0


def is_dl(annotation):
    """True for a downlink slot ('DL', or 'DL?' when the UE copied it before its config arrived)."""
    parts = str(annotation.get("core:label", "")).split()
    return len(parts) > 1 and parts[1].startswith("DL")


def samples(payload):
    """complex64 from ci16_le bytes."""
    raw = np.frombuffer(payload, dtype="<i2")
    return (raw[0::2].astype(np.float32) + 1j * raw[1::2].astype(np.float32)).astype(np.complex64), raw


def dl_symbols(meta):
    """[(start, cp)] of every complete OFDM symbol inside a downlink slot."""
    dl = dict(meta, annotations=[a for a in meta.get("annotations", []) if is_dl(a)])
    return R.symbols(dl), dl


def report(meta, payload):
    """The signal report (a JSON-able dict) for one antenna: meta is its SigMF dict, payload its .sigmf-data bytes."""
    t0 = time.monotonic()
    g = meta["global"]
    cap = (meta.get("captures") or [{}])[0]
    fs = float(g["core:sample_rate"])
    fsc = float(g.get("oai:full_scale") or 32768)
    n = int(g.get("oai:ofdm_symbol_size") or 0)
    n_rb = int(g.get("oai:n_rb_dl") or 0)
    fco = int(g.get("oai:first_carrier_offset") or 0)
    gain = g.get("oai:rx_gain_applied_db")
    x, raw = samples(payload)

    # power and clipping, over the whole recording and per slot
    p = float(np.mean(np.abs(x) ** 2)) if x.size else 0.0
    peak = float(np.max(np.abs(raw))) if raw.size else 0.0
    clip_n = int(np.count_nonzero(np.abs(raw.astype(np.int32)) >= C.CLIP_LEVEL * fsc))
    clip_fraction = clip_n / float(raw.size) if raw.size else 0.0
    slots = []
    for a in meta.get("annotations", []):
        s, c = int(a["core:sample_start"]), int(a["core:sample_count"])
        ps = float(np.mean(np.abs(x[s:s + c]) ** 2)) if c else 0.0
        slots.append({"label": a.get("core:label"), "power_dbfs": round(_db(ps / fsc ** 2), 2)})
    power_dbfs = _db(p / fsc ** 2)
    rel = None if gain is None else power_dbfs - float(gain)
    dbm = None if (rel is None or C.DBM_AT_0DBFS_0DB_GAIN is None) else rel + C.DBM_AT_0DBFS_0DB_GAIN

    # frequency offset, downlink symbols only
    syms, dl_meta = dl_symbols(meta)
    cfo_raw, rho_raw = R.cfo_cp(x, dl_meta) if syms else (None, 0.0)
    ue_fo, src = R.choose_cfo(meta, "auto", x)
    y = R.derotate(x, ue_fo, fs)
    cfo_res, rho = R.cfo_cp(y, dl_meta) if syms else (None, 0.0)

    # spectrum per PRB and occupancy, downlink symbols only
    prb_snr = occ_prb = None
    noise = inband_snr = occupancy = None
    if syms and n and n_rb:
        blk = np.stack([y[s + c:s + c + n] for s, c in syms])                    # CP removed
        pw = np.abs(np.fft.fft(blk, axis=1)) ** 2 / float(n) ** 2 / fsc ** 2      # per bin, in full-scale power
        used = (fco + np.arange(n_rb * 12)) % n
        guard = np.setdiff1d(np.arange(n), used)
        edge = C.GUARD_EDGE_BINS                                                # skip the band edges' skirts
        dist = np.minimum((guard - used[-1]) % n, (used[0] - guard) % n)       # bins to the nearest band edge
        guard = guard[dist >= edge] if np.count_nonzero(dist >= edge) else guard
        # noise power per bin is exponentially distributed, so its mean is median / ln 2 (robust to stray tones)
        noise = max(float(np.median(pw[:, guard])) / math.log(2.0), 1e-20)  # > 0 even for an all-zero input
        cell = pw[:, used].reshape(len(syms), n_rb, 12).mean(axis=2)            # (symbol, PRB)
        prb = cell.mean(axis=0)
        prb_snr = [round(_db(v / noise), 1) for v in prb]
        occupied = cell > noise * 10 ** (C.OCC_THRESHOLD_DB / 10.0)
        occ_prb = [round(float(v), 2) for v in occupied.mean(axis=0)]
        occupancy = float(occupied.mean())
        if occupied.any():                                   # SNR where the gNB actually transmits
            inband_snr = _db(float(cell[occupied].mean()) / noise)

    out = {
        "v": VERSION, "instance_id": g.get("oai:instance_id"), "pub_index": g.get("oai:pub_index"),
        "antenna": g.get("oai:antenna"), "n_ant": g.get("oai:n_ant"), "datetime": cap.get("core:datetime"), "frequency_hz": cap.get("core:frequency"),
        "dl_slots": sum(1 for a in meta.get("annotations", []) if is_dl(a)), "dl_symbols": len(syms),
        # power
        "power_dbfs": round(power_dbfs, 2), "peak_dbfs": round(_db((peak / fsc) ** 2), 2),
        "papr_db": round(_db((peak / fsc) ** 2) - power_dbfs, 2), "slot_power_dbfs": slots,
        "rx_gain_db": gain, "input_power_rel_db": None if rel is None else round(rel, 2),
        "input_power_dbm": None if dbm is None else round(dbm, 2),
        # clipping
        "clip_fraction": clip_fraction, "clip_samples": clip_n, "headroom_db": round(-_db((peak / fsc) ** 2), 2),
        "clipping": clip_fraction > C.CLIP_WARN_FRACTION,
        # frequency offset
        "cfo_raw_hz": None if cfo_raw is None else round(cfo_raw, 1), "cp_rho_raw": round(rho_raw, 3),
        "ue_fo_applied_hz": ue_fo, "ue_fo_source": src,
        "cfo_residual_hz": None if cfo_res is None else round(cfo_res, 1), "cp_rho": round(rho, 3),
        "ue_sync_cfo_hz": g.get("oai:sync_cfo_hz"), "ue_cont_fo_hz": g.get("oai:cont_fo_hz"),
        # spectrum and occupancy
        "noise_floor_dbfs_per_bin": None if noise is None else round(_db(noise), 2),
        "occupied_snr_db": None if inband_snr is None else round(inband_snr, 2),
        "occupancy": None if occupancy is None else round(occupancy, 3),
        "prb_snr_db": prb_snr, "prb_occupancy": occ_prb,
    }
    out["compute_ms"] = round((time.monotonic() - t0) * 1e3, 2)
    return out
