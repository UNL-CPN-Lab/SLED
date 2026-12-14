#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""iq_read.py: where the app layer reads IQ. SigMF pair (iqsnap) -> numpy, plus a quick look.

    python3 iq_read.py FILE.sigmf-meta [...]          one line per snapshot: power, peak, CFO, occupancy
    python3 iq_read.py /home/user/iq_runtime/sigmf/20261002 --recursive
    python3 iq_read.py FILE.sigmf-meta --png out.png  spectrum + time-power plot (matplotlib, optional)
    python3 iq_read.py FILE --derotate cp             derotate by the CP-correlation CFO estimate
    python3 iq_read.py FILE --json                    machine-readable

    from iq_read import load
    x, meta = load("iq_<instance>_<pub_index>.sigmf-meta")   # complex64 samples, the SigMF dict

64-bit fields that iqsnap writes as decimal strings (wall_*_ns, tsc_first, req_id, created_realtime_ns, slot
wall_ns) are parsed here with int(...); instance_id and minor_features are 16-hex strings (spec 14).

CFO. --derotate auto (the default) derotates only by a CFO the metadata says is still in the samples:
  * oai:cont_fo_hz, when the ring says continuous FO compensation was on (static_flags bit CONT_FO_COMP):
    OAI tracks that offset but compensates it after FEP, not in the stored samples (spec F23, F26).
  * NOT oai:sync_cfo_hz: with cont_fo_comp=0 (this rig) the UE retunes its LO by the sync CFO (spec F4), so
    the samples no longer carry it. It is reported, never applied.
The residual CFO is estimated from cyclic-prefix correlation (range +-SCS/2 = +-15 kHz) and reported;
--derotate cp applies it, --derotate <Hz> applies a value you give, --derotate none applies nothing.
Power is in dBFS against oai:full_scale = 2^(15-rxshift) (8192 on the X300); calibrate with
oai:rx_gain_applied_db, not rx_total_gain_db.
"""
import argparse
import json
import math
import os
import sys

import numpy as np

SLOT_TYPE = {1: "DL", 2: "UL", 3: "MIX"}
CONT_FO_COMP_FLAG = 0x04            # iqsnap_layout.SFL_CONT_FO_COMP (hdr.static_flags)


def _base(path):
    for ext in (".sigmf-meta", ".sigmf-data"):
        if path.endswith(ext):
            return path[: -len(ext)]
    return path


def load(path):
    """(x, meta): x is complex64, meta the SigMF dict. Checks the data size against the annotations."""
    base = _base(path)
    with open(base + ".sigmf-meta") as fh:
        meta = json.load(fh)
    g = meta["global"]
    if g.get("core:datatype") != "ci16_le":
        raise ValueError("%s: datatype %r, expected ci16_le" % (base, g.get("core:datatype")))
    raw = np.fromfile(base + ".sigmf-data", dtype="<i2")
    if raw.size % 2:
        raise ValueError("%s: odd number of int16 values" % base)
    x = raw[0::2].astype(np.float32) + 1j * raw[1::2].astype(np.float32)
    total = sum(int(a["core:sample_count"]) for a in meta.get("annotations", []))
    if meta.get("annotations") and total != x.size:
        raise ValueError("%s: %d samples in the data file, annotations sum to %d" % (base, x.size, total))
    return x.astype(np.complex64), meta


def int_field(d, key):
    """A string-encoded (or plain) 64-bit integer field, or None."""
    v = d.get(key)
    return None if v is None else int(v)


def sample_rate(meta):
    return float(meta["global"]["core:sample_rate"])


def symbols(meta):
    """[(start, cp_len)] of every complete OFDM symbol, from the slot annotations (symbol 0 of each slot has the
    long CP at numerology 1). The CP occupies [start, start+cp) and repeats at [start+N, start+N+cp)."""
    g = meta["global"]
    n = int(g.get("oai:ofdm_symbol_size") or 0)
    cp0 = int(g.get("oai:nb_prefix_samples0") or 0)
    cp = int(g.get("oai:nb_prefix_samples") or 0)
    out = []
    if n <= 0:
        return out
    for a in meta.get("annotations", []):
        s0 = int(a["core:sample_start"])
        end = s0 + int(a["core:sample_count"])
        s = s0
        k = 0
        while True:
            c = cp0 if k == 0 else cp
            if s + c + n > end:
                break
            out.append((s, c))
            s += c + n
            k += 1
    return out


def cfo_cp(x, meta):
    """(cfo_hz, rho): CP-correlation CFO estimate and its normalised correlation (1 = clean CP)."""
    g = meta["global"]
    n = int(g.get("oai:ofdm_symbol_size") or 0)
    fs = sample_rate(meta)
    acc = 0j
    ea = eb = 0.0
    for s, c in symbols(meta):
        a = x[s:s + c]
        b = x[s + n:s + n + c]
        acc += np.vdot(a, b)                      # sum(conj(a) * b): phase = 2 pi f N / fs
        ea += float(np.vdot(a, a).real)
        eb += float(np.vdot(b, b).real)
    if n <= 0 or ea <= 0 or eb <= 0:
        return None, 0.0
    return float(np.angle(acc)) * fs / (2 * math.pi * n), float(abs(acc) / math.sqrt(ea * eb))


def derotate(x, f_hz, fs):
    if not f_hz:
        return x
    t = np.arange(x.size, dtype=np.float64) / fs
    return (x * np.exp(-2j * np.pi * f_hz * t)).astype(np.complex64)


def choose_cfo(meta, how, x):
    """(hz, source) to derotate by. how: auto | none | meta | cp | a number."""
    g = meta["global"]
    if how == "none":
        return 0.0, "none"
    if how == "cp":
        f, _rho = cfo_cp(x, meta)
        return (f or 0.0), "cp"
    if how in ("auto", "meta"):
        cont = g.get("oai:cont_fo_hz") or 0.0
        flags = int(g.get("oai:static_flags") or 0)
        if cont and (how == "meta" or flags & CONT_FO_COMP_FLAG):
            return float(cont), "meta:cont_fo_hz"
        return 0.0, "none (no CFO in the metadata is still in the samples)"
    return float(how), "manual"


def spectrum(x, fs, nfft):
    """Averaged periodogram (Hann, 50% overlap): (freqs_hz, psd_db) with DC in the middle."""
    nfft = min(nfft, x.size)
    w = np.hanning(nfft).astype(np.float32)
    step = max(1, nfft // 2)
    acc = np.zeros(nfft)
    k = 0
    for s in range(0, x.size - nfft + 1, step):
        acc += np.abs(np.fft.fft(x[s:s + nfft] * w)) ** 2
        k += 1
    acc /= max(k, 1) * float(np.sum(w ** 2))
    f = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
    return f, 10 * np.log10(np.fft.fftshift(acc) + 1e-12)


def analyse(path, how="auto", nfft=2048):
    x, meta = load(path)
    g = meta["global"]
    fs = sample_rate(meta)
    fsc = float(g.get("oai:full_scale") or 32768)
    f_hz, f_src = choose_cfo(meta, how, x)
    y = derotate(x, f_hz, fs)
    cfo, rho = cfo_cp(y, meta)
    p = float(np.mean(np.abs(y) ** 2)) if y.size else 0.0
    peak = float(max(np.max(np.abs(y.real)), np.max(np.abs(y.imag)))) if y.size else 0.0
    slots = []
    for a in meta.get("annotations", []):
        s, c = int(a["core:sample_start"]), int(a["core:sample_count"])
        ps = float(np.mean(np.abs(y[s:s + c]) ** 2)) if c else 0.0
        slots.append({"label": a.get("core:label"), "power_dbfs": 10 * math.log10(ps / fsc ** 2 + 1e-20)})
    freqs, psd = spectrum(y, fs, nfft)
    n_rb = int(g.get("oai:n_rb_dl") or 0)
    nsym = int(g.get("oai:ofdm_symbol_size") or 0)
    occ = None
    if n_rb and nsym:
        half_bw = n_rb * 12 * (fs / nsym) / 2.0              # 19.08 MHz for 106 PRB at 30 kHz
        inb = np.abs(freqs) <= half_bw
        oob = np.abs(freqs) > half_bw * 1.02
        if inb.any() and oob.any():
            lin = 10 ** (psd / 10)
            occ = {"half_bw_hz": half_bw,
                   "inband_fraction": float(lin[inb].sum() / lin.sum()),
                   "inband_minus_oob_db": float(np.median(psd[inb]) - np.median(psd[oob]))}
    cap = (meta.get("captures") or [{}])[0]
    return {
        "file": os.path.basename(_base(path)),
        "instance_id": g.get("oai:instance_id"), "pub_index": g.get("oai:pub_index"),
        "status": g.get("oai:status_name"), "flags": g.get("oai:flags"),
        "datetime": cap.get("core:datetime"), "frequency_hz": cap.get("core:frequency"),
        "nsamps": int(y.size), "sample_rate_hz": fs, "full_scale": fsc,
        "power_dbfs": 10 * math.log10(p / fsc ** 2 + 1e-20), "peak": peak, "peak_dbfs": 20 * math.log10(peak / fsc + 1e-12),
        "slots": slots, "derotated_hz": f_hz, "derotate_source": f_src,
        "sync_cfo_hz_meta": g.get("oai:sync_cfo_hz"), "cont_fo_hz_meta": g.get("oai:cont_fo_hz"),
        "cfo_cp_residual_hz": cfo, "cp_rho": rho, "occupancy": occ,
        "rx_gain_applied_db": g.get("oai:rx_gain_applied_db"),
        "wall_cal_ns": int_field(g, "oai:wall_cal_ns"), "global_index": g.get("oai:global_index"),
        "_x": y, "_meta": meta, "_psd": (freqs, psd),
    }


def plot(res, out_png):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    freqs, psd = res["_psd"]
    y = res["_x"]
    fs = res["sample_rate_hz"]
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(9, 6.5))
    a1.plot(freqs / 1e6, psd, lw=0.8)
    occ = res.get("occupancy")
    if occ:
        for s in (-1, 1):
            a1.axvline(s * occ["half_bw_hz"] / 1e6, color="grey", ls="--", lw=0.8)
    a1.set_xlabel("frequency offset from %.3f MHz (MHz)" % ((res["frequency_hz"] or 0) / 1e6))
    a1.set_ylabel("PSD (dB, arbitrary)")
    a1.set_title("%s  %s  %.1f dBFS" % (res["file"], res["status"], res["power_dbfs"]))
    pw = 10 * np.log10(np.abs(y) ** 2 / res["full_scale"] ** 2 + 1e-12)
    t_us = np.arange(y.size) / fs * 1e6
    dec = max(1, y.size // 20000)
    a2.plot(t_us[::dec], pw[::dec], lw=0.4)
    for a in res["_meta"].get("annotations", []):
        a2.axvline(int(a["core:sample_start"]) / fs * 1e6, color="grey", ls=":", lw=0.8)
        a2.text(int(a["core:sample_start"]) / fs * 1e6, 0, " " + str(a.get("core:label")), fontsize=7, va="top")
    a2.set_xlabel("time in snapshot (us)")
    a2.set_ylabel("|x|^2 (dBFS)")
    fig.tight_layout()
    fig.savefig(out_png, dpi=110)
    plt.close(fig)


def find(paths, recursive):
    out = []
    for p in paths:
        if os.path.isdir(p):
            for root, _dirs, files in os.walk(p):
                out.extend(os.path.join(root, f) for f in files if f.endswith(".sigmf-meta"))
                if not recursive:
                    break
        else:
            out.append(p)
    return sorted(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="iqsnap SigMF -> numpy quick look")
    ap.add_argument("paths", nargs="+", help=".sigmf-meta/.sigmf-data files or directories")
    ap.add_argument("--recursive", action="store_true")
    ap.add_argument("--derotate", default="auto", help="auto | none | meta | cp | <Hz>")
    ap.add_argument("--nfft", type=int, default=2048)
    ap.add_argument("--png", default=None, help="PNG path (one input) or directory (several)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    files = find(args.paths, args.recursive)
    if not files:
        print("no .sigmf-meta files found")
        return 1
    rc = 0
    for f in files:
        try:
            res = analyse(f, args.derotate, args.nfft)
        except (OSError, ValueError, KeyError) as e:
            print("ERROR %s: %s" % (f, e))
            rc = 1
            continue
        if args.png:
            out = args.png
            if len(files) > 1 or os.path.isdir(out):
                os.makedirs(out, exist_ok=True)
                out = os.path.join(out, res["file"] + ".png")
            try:
                plot(res, out)
            except ImportError:
                print("matplotlib not available: no PNG")
        if args.json:
            print(json.dumps({k: v for k, v in res.items() if not k.startswith("_")}, default=float))
        else:
            occ = res["occupancy"] or {}
            print("%s pub=%s %s %s power=%.1f dBFS peak=%.1f dBFS cfo_cp=%s Hz (rho %.2f) derotated=%.1f Hz [%s] "
                  "inband=%.3f in-oob=%.1f dB slots=%s" % (
                      res["file"], res["pub_index"], res["status"], res["datetime"], res["power_dbfs"],
                      res["peak_dbfs"], "na" if res["cfo_cp_residual_hz"] is None else "%.1f" % res["cfo_cp_residual_hz"],
                      res["cp_rho"], res["derotated_hz"], res["derotate_source"], occ.get("inband_fraction", float("nan")),
                      occ.get("inband_minus_oob_db", float("nan")),
                      ",".join("%s:%.1f" % (s["label"], s["power_dbfs"]) for s in res["slots"])))
    return rc


if __name__ == "__main__":
    sys.exit(main())
