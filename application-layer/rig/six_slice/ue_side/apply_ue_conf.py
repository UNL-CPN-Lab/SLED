#!/usr/bin/env python3
# Code written by Anthropic Claude (Claude Code), direction by Avhi Biswas (2026).
"""apply_ue_conf.py -- swap the pdu_sessions block of a UE's ue.conf, on the UE host.

    python3 apply_ue_conf.py <ue.conf> --stage s4_cl --dry-run    # show the change, write nothing
    python3 apply_ue_conf.py <ue.conf> --stage s4_cl              # back up, edit in place, show the diff
    python3 apply_ue_conf.py <ue.conf> --baseline                 # back to the 3-slice block
    python3 apply_ue_conf.py <ue.conf> --restore <backup>         # put a backup back (in place)

Why this and not a diff: the live ue.conf on the UE host differs from the repo copy (att_tx 10,
max_rxgain 85, clock_src gpsdo: docs/three_slices/GATE0_UE_HOST.md), so a diff cut against the repo
copy would either fail or carry stale RU values. This touches ONLY the `pdu_sessions = ( ... );`
block, wherever it sits, and leaves every other line byte-for-byte.

Safety:
  * refuses unless the current block is the 3-slice baseline, one of the six_slice stage blocks, or
    you pass --force (it then shows what it found);
  * backup <ue.conf>.bak-six_slice-<stage>-<YYYYmmdd-HHMMSS> before writing;
  * writes IN PLACE (same inode), because the ue container bind-mounts this single file;
  * the printed diff masks the imsi/key/opc lines; nothing secret is printed;
  * prints the RU values it found (att_tx, max_rxgain, clock_src) next to what Gate 0 recorded, as a
    read-only reminder (D28). It never changes them.
The ue container reads ue.conf at start: cold-restart the UE afterwards (docker stop ue; sleep 25;
docker start ue). Standard library only (the UE host has Python 3.12).
"""
import argparse
import datetime
import difflib
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BLOCK_RE = re.compile(r"(?ms)^([ \t]*)pdu_sessions\s*=\s*\((.*?)\)\s*;[ \t]*\n?")
ENTRY_RE = re.compile(r"\{([^{}]*)\}")
FIELD_RE = re.compile(r"(\w+)\s*=\s*(\"[^\"]*\"|0x[0-9a-fA-F]+|\d+)\s*;")
SECRET_KEYS = re.compile(r"^\s*[-+ ]?\s*(imsi|key|opc|k)\s*=", re.I)
GATE0_RU = {"att_tx": "10", "max_rxgain": "85", "clock_src": "\"gpsdo\""}

BASELINE = ("  pdu_sessions = (\n"
            "    { id = 1; type = \"IPv4\"; dnn = \"srsapn1\"; nssai_sst = 1; nssai_sd = 0x000001; },\n"
            "    { id = 2; type = \"IPv4\"; dnn = \"srsapn8\"; nssai_sst = 1; nssai_sd = 0x000008; },\n"
            "    { id = 3; type = \"IPv4\"; dnn = \"srsapn3\"; nssai_sst = 1; nssai_sd = 0x000003; }\n"
            "  );\n")


def parse_entries(block_body):
    out = []
    for m in ENTRY_RE.finditer(block_body):
        f = dict(FIELD_RE.findall(m.group(1)))
        out.append((int(f.get("id", "-1")), f.get("dnn", "").strip('"'),
                    int(f.get("nssai_sst", "0")), int(f.get("nssai_sd", "0"), 0)))
    return out


def tunnels(entries):
    """The UE names the FIRST pdu_sessions entry oaitun_ue1 whatever its PDU id (nr_nas_msg.c:1571,
    is_default = idx == 0), the others oaitun_ue1p<id>. At s2_iq_tel (no id 1) the IQ session, id 5,
    listed first, is oaitun_ue1."""
    return ["oaitun_ue1" if i == 0 else "oaitun_ue1p%d" % e[0] for i, e in enumerate(entries)]


def load_snippet(path):
    with open(path) as fp:
        txt = fp.read()
    m = list(BLOCK_RE.finditer(txt))
    if len(m) != 1:
        sys.exit("snippet %s: need exactly one pdu_sessions block, found %d" % (path, len(m)))
    return m[0].group(0)


def known_blocks():
    """{label: entries} for the baseline and every pdu_sessions_<stage>.conf next to this file."""
    k = {"baseline (3 slices)": parse_entries(BLOCK_RE.search(BASELINE).group(2))}
    for fn in sorted(os.listdir(HERE)):
        mm = re.match(r"pdu_sessions_(\w+)\.conf$", fn)
        if mm:
            k[mm.group(1)] = parse_entries(BLOCK_RE.search(load_snippet(os.path.join(HERE, fn))).group(2))
    return k


def check_entries(entries):
    ids = [e[0] for e in entries]
    if len(set(ids)) != len(ids) or min(ids) < 1 or max(ids) > 15:
        sys.exit("bad PDU ids %s (unique, 1..15)" % ids)
    for pid, dnn, sst, sd in entries:
        if sst != 1 or not dnn.startswith("srsapn") or dnn != "srsapn%d" % sd:
            sys.exit("entry id=%d dnn=%s sst=%d sd=0x%06x does not follow the srsapn<SD> convention"
                     % (pid, dnn, sst, sd))


def masked_diff(old, new, path):
    out = []
    for line in difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                     "a/" + os.path.basename(path), "b/" + os.path.basename(path), n=3):
        if SECRET_KEYS.match(line):
            line = line[0] + "    <masked>\n"
        out.append(line if line.endswith("\n") else line + "\n")
    return "".join(out)


def ru_report(text):
    rows = []
    for k, want in GATE0_RU.items():
        m = re.search(r"^\s*%s\s*=\s*([^;#\n]+);" % k, text, re.M)
        got = m.group(1).strip() if m else "(absent)"
        rows.append("  %-10s = %-10s %s" % (k, got, "" if got == want else
                                            "(Gate 0 recorded %s on 2026-09-27; left untouched)" % want))
    return "RU values in this file (read-only; this tool never changes them):\n" + "\n".join(rows)


def write_in_place(path, text):
    with open(path, "r+") as fp:          # same inode: the container bind-mounts this file
        fp.seek(0)
        fp.write(text)
        fp.truncate()


def main(argv=None):
    ap = argparse.ArgumentParser(description="replace the pdu_sessions block of a ue.conf")
    ap.add_argument("conf")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--stage", help="s4_cl | s4_iq | s5_iq_cl (reads pdu_sessions_<stage>.conf next to this script)")
    g.add_argument("--snippet", help="explicit snippet file holding one pdu_sessions block")
    g.add_argument("--baseline", action="store_true", help="the 3-slice block (SD1 SD8 SD3)")
    g.add_argument("--restore", metavar="BACKUP", help="copy BACKUP's content back over conf, in place")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="accept an unrecognised current block")
    a = ap.parse_args(argv)

    old = open(a.conf).read()
    if a.restore:
        new = open(a.restore).read()
        sys.stdout.write(masked_diff(old, new, a.conf) or "(identical)\n")
        if not a.dry_run:
            write_in_place(a.conf, new)
            print("restored %s from %s" % (a.conf, a.restore))
        return 0

    m = list(BLOCK_RE.finditer(old))
    if len(m) != 1:
        sys.exit("%s: need exactly one pdu_sessions block, found %d" % (a.conf, len(m)))
    cur = parse_entries(m[0].group(2))
    if a.baseline:
        label, block = "baseline", BASELINE
    elif a.stage:
        label, block = a.stage, load_snippet(os.path.join(HERE, "pdu_sessions_%s.conf" % a.stage))
    else:
        label, block = os.path.basename(a.snippet), load_snippet(a.snippet)
    want = parse_entries(BLOCK_RE.search(block).group(2))
    check_entries(want)

    kb = known_blocks()
    found = [k for k, v in kb.items() if v == cur]
    print("current block: %d session(s) %s -> %s" % (
        len(cur), [(e[0], e[1]) for e in cur], ("= " + found[0]) if found else "UNRECOGNISED"))
    print("target  block: %d session(s) %s (%s); tunnels %s" % (
        len(want), [(e[0], e[1]) for e in want], label,
        " ".join("%s(id %d)" % (t, e[0]) for t, e in zip(tunnels(want), want))))
    print(ru_report(old))
    if cur == want:
        print("already at the target block; nothing to do")
        return 0
    if not found and not a.force:
        sys.exit("refusing: the current pdu_sessions block is not the baseline or a six_slice stage "
                 "(pass --force after reading it)")

    indent = m[0].group(1)
    body = re.sub(r"(?m)^  ", indent, block) if indent != "  " else block
    new = old[:m[0].start()] + body + old[m[0].end():]
    # nothing outside the block may change
    if old[:m[0].start()] != new[:m[0].start()] or old[m[0].end():] != new[m[0].start() + len(body):]:
        sys.exit("internal error: text outside the block would change")
    sys.stdout.write(masked_diff(old, new, a.conf))
    if a.dry_run:
        print("(dry run: nothing written)")
        return 0
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = "%s.bak-six_slice-%s-%s" % (a.conf, re.sub(r"\W", "_", label), stamp)
    shutil.copy2(a.conf, bak)
    write_in_place(a.conf, new)
    print("backup: %s\nwrote %s in place. Cold-restart the UE: docker stop ue; sleep 25; docker start ue"
          % (bak, a.conf))
    return 0


if __name__ == "__main__":
    sys.exit(main())
