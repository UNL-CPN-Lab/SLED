# six_slice: the IQ and continual-learning slices on the OTA testbed

Prepared 2026-10-01 overnight, read-only. Nothing here has been applied or run against the rig. Every
change to a tracked file is a diff for you to apply. Plan: `docs/three_slices/PHASE1_PLAN.md` sections 2,
4, 6.2, 6.3, 6.7, 7, 8 and 9. Decisions: D5, D6, D7, D9, D27, D28.

| stage | slices (snssaiList / UL rank order) | images | morning? |
|---|---|---|---|
| `s4_cl` | SD1 SD8 SD3 + CL (SD6) | today's: gNB v2.2-pcellfix, UE cap8 | yes |
| `s4_iq` | SD1 SD8 SD3 + IQ (SD5) | gNB v2.2-pcellfix, UE **cap8-iq** (compose-ue-iq.yaml) | yes, once cap8-iq is on the UE host |
| `s5_iq_cl` | SD1 SD8 SD3 + CL (SD6) + IQ (SD5) | gNB **v2.2-pcellfix-e1ap8**, UE cap8-iq | **BLOCKED**: the gNB tag must be built and rfsim-tested first (D7) |
| `s2_iq_tel` | IQ (SD5) 90 + telemetry (SD3) 10, **RAN side only**; the core stays a superset | gNB v2.2-pcellfix (2 sessions fit E1AP 4), UE cap8-iq | yes (added 2026-10-01 morning) |

## Files

| path | what |
|---|---|
| `gen_patches.py` | the one-command generator. Cuts every diff below against the WORKING TREE, records the md5 of every file it cut against, then runs `patch --dry-run -p1` on each. Writes only under this directory. |
| `ownership_model.py` | exact port of `nr_ul_slice_index_for_slot()`: rank -> slice, slot-equivalents, stability, and the rules (`--stage s4_iq`, or `30/10/10/50 --names ...`) |
| `proposed_patches/s2_iq_tel.diff` | gnb.conf snssaiList rewritten to [bare, SD5, SD3]; slice_policy.json rows SD5 90, SD3 10 (SD1/SD8 rows dropped); the core part identical to s4_iq (SD5 added; SD1/SD8/SD3 untouched); compose-ue-iq.yaml |
| `s2_pass.sh` | the s2 tests, self-contained (no harness diff needed): `check` (gates), `capacity` (2 greedy flows), `apps` (telemetry + the real IQ sender; `IQ=0` telemetry only) |
| `proposed_patches/s4_cl.diff`, `s4_iq.diff`, `s5_iq_cl.diff` | stage diffs, each standalone against the 3-slice tree: gnb.conf snssaiList, slice_policy.json, core/open5gs-5gc.yml (smf.info, pfcp upf, session, amf plmn_support, nssf nsi), core/add_user_slices.py (default slice cut to [srsapn]), compose.yaml (upf-sN + gnb depends_on), new core/upf-sN.yaml; IQ stages add compose-ue-iq.yaml; s5 also sets `.env` GNB_IMAGE |
| `proposed_patches/30_harness.diff` | N-aware harness (below) |
| `proposed_patches/MANIFEST.json` | md5s, weights, expected log counts, rank table per stage |
| `ue_side/apply_ue_conf.py` + `pdu_sessions_<stage>.conf` | swaps only the `pdu_sessions` block of the LIVE ue.conf on the UE host; backup, in-place write, masked diff |
| `ue_side/start-ue.sh.diff`, `start-ue.poll.snippet.sh` | poll for N tunnels instead of the fixed 20 s wait |
| `selftest/test_six_slice.py` | 89 checks: every PHASE1_PLAN 6.3 assert on each patched stage, forward + reverse round trip on a scratch copy, dry run on the working tree, cut-md5 drift, harness helper and UE tools |
| `gnb_image/` | `Dockerfile.gnb-e1ap8`, `0002-e1ap-max-pdu-8.patch`, `in_container_build.sh`, `build_gnb_image.sh` (written, NOT run), `E1AP_AUDIT.md` |

## Weights: DEFAULTS, they need your yes

UL slot ownership (source: `nr_mac_common.c:4994`, used identically by the gNB and the cap8 UE): the
owner of rank r in frame f is the slice whose cumulative GCD-reduced weight interval holds
`(f*10 + r) % sumw`, over the UE's established slices in sid order = gnb.conf snssaiList order. With
every weight a multiple of 10 the table is the same every frame. 10 UL-capable slots per frame (5, 6-9,
15, 16-19); ranks 0 and 5 are the mixed slots (~0.2 of a full slot). Mb/s use the stale 7.5 Mb/s per
full slot: re-derive from a same-session `capacity_ul.sh`. On cap8 the uplink is owner-or-nothing, so a
slice that trickles still occupies (pads) what it owns.

**s4_cl = 30/10/10/50** (SD1/SD8/SD3/CL). The plan's stage-4 ladder with CL in the twin's seat. SD1, SD8
and SD3 keep ranks 0-2 / 3 / 4.

| slice | weight | ranks | slot-eq | Mb/s [E] |
|---|---|---|---|---|
| SD1 | 30 | 0*,1,2 | 2.2 | ~16.5 |
| SD8 | 10 | 3 | 1.0 | ~7.5 |
| SD3 | 10 | 4 | 1.0 | ~7.5 |
| CL SD6 | 50 | 5*,6,7,8,9 | 4.2 | ~31.5 |

**s4_iq = 30/50/10/10** (SD1/SD8/SD3/IQ). Any slice appended last owns the trailing rank block, so
keeping 30/10/10 for the first three would hand IQ ranks 5-9 (4.2 slot-eq for a ~1.5 Mb/s flow, about 4
slots of padding). Default: IQ owns exactly one full slot; SD8 (greedy, best effort) absorbs ranks 4-7.
SD1 keeps 0-2, SD8 keeps 3, **SD3 moves 4 -> 8** (still one full slot, still a 10 ms cycle). IQ's rank 9
is the same as in s5.

| slice | weight | ranks | slot-eq | Mb/s [E] |
|---|---|---|---|---|
| SD1 | 30 | 0*,1,2 | 2.2 | ~16.5 |
| SD8 | 50 | 3,4,5*,6,7 | 4.2 | ~31.5 |
| SD3 | 10 | 8 | 1.0 | ~7.5 |
| IQ SD5 | 10 | 9 | 1.0 | ~7.5 |

**s5_iq_cl = 30/10/10/40/10** (SD1/SD8/SD3/CL/IQ), bare {sst=1} min 0 / max 10 (D6). The plan's
stage-5 weights, CL in the twin's seat, IQ on rank 9. **CL is listed before IQ on purpose**: whichever
new slice comes first starts on rank 5 (mixed), and a weight-10 IQ there would own no full slot
(30/10/10/10/40 with IQ first: IQ = rank 5 only, 0.2 slot-eq; `ownership_model.py` rejects it).

| slice | weight | ranks | slot-eq | Mb/s [E] |
|---|---|---|---|---|
| SD1 | 30 | 0*,1,2 | 2.2 | ~16.5 |
| SD8 | 10 | 3 | 1.0 | ~7.5 |
| SD3 | 10 | 4 | 1.0 | ~7.5 |
| CL SD6 | 40 | 5*,6,7,8 | 3.2 | ~24.0 |
| IQ SD5 | 10 | 9 | 1.0 | ~7.5 |

At a mixed-slot value of 0.29 (map 7) SD1 and CL each gain about 0.1 slot-eq; ownership is unchanged.

Alternatives (regenerate with `--weights`, the generator refuses any vector that breaks the rules):
- s4_iq **30/10/10/50**: SD1/SD8/SD3 keep 0-2/3/4 exactly across all three stages, but IQ owns ranks 5-9
  and pads about 4 slots. `--weights s4_iq=30/10/10/50`
- s4_cl **30/50/10/10**: CL on one full slot (rank 9, ~7.5 Mb/s: 1000 images in ~90 s, as in plan 6.6);
  then s4_cl and s4_iq share one rank table. `--weights s4_cl=30/50/10/10`

Bare {sst=1}: N=4 keeps the working-tree row (min 0 / max 1 tonight); N=5 is min 0 / max 10.

**s2_iq_tel = 90/10** (IQ/telemetry), requested by you on 2026-10-01. IQ is listed first, so telemetry owns
the one full rank 9 and IQ owns 0-8, both mixed ranks included. Telemetry first would put SD3 on mixed rank 0
only (0.2 slot-eq); the model rejects that.

| slice | weight | ranks | slot-eq | Mb/s [E] |
|---|---|---|---|---|
| IQ SD5 | 90 | 0*,1,2,3,4,5*,6,7,8 | 7.4 | ~55.5 |
| SD3 telemetry | 10 | 9 | 1.0 | ~7.5 |

On owner-or-nothing cap8, IQ at about 1.5 Mb/s pads most of its 7.4 slot-eq; only the greedy capacity
run fills it. Telemetry keeps one full slot every 10 ms, as today.

## Morning procedure

Never `docker compose down` (it wipes the subscriber SQNs). Every radio start is behind your RF-safety
gate. Run everything from the repo root, `<repo>`.

### Step 0, once: the tree moved overnight, so re-cut and re-check

1. Confirm the campaign is finished. This must print nothing:
   `pgrep -af 'ratio_sweep|exp1_campaign|exp1_keepalive|set_ratio_and_attach|ul_pass|dl_pass|capacity_ul|mcs_watchdog'`
2. `python3 app_layer/rig/six_slice/gen_patches.py`. Every line under "patch --dry-run" must say OK. A
   `CHANGED` line means the working tree moved since 02:00; the diff header lists the md5 of each file
   it was cut against now. If it says WORKING TREE IS NOT THE 3-SLICE BASELINE, a stage is applied:
   reverse it first.
3. `python3 app_layer/rig/six_slice/selftest/test_six_slice.py`. It must end with OK.
4. Read the diff you are about to apply, and `patch --dry-run -p1 < app_layer/rig/six_slice/proposed_patches/<stage>.diff`.

### Step H, once: the N-aware harness (after the campaign has ended)

`patch --dry-run -p1 < app_layer/rig/six_slice/proposed_patches/30_harness.diff`, then
`patch -p1 -b -z .bak-20261001 < app_layer/rig/six_slice/proposed_patches/30_harness.diff`, then re-stage the
UE launcher with `bash app_layer/paper_harness/ota_pass/stage_ue_generators.sh` (it copies `app_layer/paper_harness/ota_pass/uldl_multi.sh` to the UE's /tmp).

What it changes:
- New `finalpaper/scripts/slice_table.sh` (sourced): the slice identities in one place. N, the order and
  the weights come from the live slice_policy.json, so at N=3 the old behaviour is unchanged.
- `ul_pass.sh`, `dl_pass.sh`, `exp1_campaign.sh` (healthy), `set_ratio_and_attach.sh`: `-ge 3` becomes
  "exactly N oaitun interfaces, each slice's UPF subnet on exactly one of them" (catches a 3-of-4 attach and
  a DNN swap). Tunnels are found by subnet, never by name (the first PDU session is oaitun_ue1 whatever its
  id). ul_pass/dl_pass/exp1 drive camera/bulk/telemetry and refuse a policy that does not start SD1 SD8 SD3
  (s2_iq_tel uses s2_pass.sh). The DL health probe in set_ratio_and_attach.sh uses SD8 if present, else the
  largest slice.
- N flows: `ul_pass.sh` / `dl_pass.sh` read N UPF counters and pass the extra slices to `uldl_multi.sh`. That
  script runs one iperf3 per extra slice on E-cores 14-19, as stand-ins until the real senders exist: CL
  is greedy TCP (port 5216), IQ is TCP `-b 1.5M` (port 5215). `capacity_ul.sh` runs N greedy flows on
  5201-5206.
- `set_ratio_and_attach.sh` takes exactly N weights and refuses otherwise. The old form left the 4th row at
  its old weight; the mins could then sum past 100, and the gNB zeroes every min with one LOG_W.
  `exp1_campaign.sh`: RATIO carries N weights, POLICY_STR covers every slice, and score() rejects a pass
  in which an extra slice moved no bytes.
- `outdoor/verify-link.sh`: N-row table, the expected init/'Updated slice' counts, DRB order for every
  slice, an exact-N tunnel count, and each slice
  found by its subnet, with the interface that holds it. Its default UE host is still audrey: pass
  `<UE_USER>@<UE_HOST>`.
- `delivered.py`: a row per extra slice (from `x_SD*.json`). Stalled seconds per slice (plan 6.7) are not
  done: no per-second delivered source exists (upf_steady.sh reads only two points).

### Stage s4_cl (CL as the 4th slice, no new images)

On the workstation:
1. Back up, then apply:
   `D=app_layer/rig/six_slice/proposed_patches/s4_cl.diff; for f in $(awk '$1=="#" && length($2)==32 {print $3}' $D); do cp -p $f $f.bak-20261001-s4_cl; done; patch -p1 < $D`
2. `docker restart open5gs-5gc` (re-provisions the subscribers), wait until healthy, then
   `docker compose -f configs/config4-n46-5500/compose.yaml up -d --no-deps upf-s6`. Check that
   `docker exec upf-s6 ip -4 addr show ogstun6` shows 10.50.0.1/16.
3. `docker restart gnb`.
4. gNB gates:
   - `docker exec gnb env | grep TDM_ROUND_ROBIN` must show 1;
   - `docker logs gnb --tail 4000 2>&1 | grep -a 'Slice initialization complete'` must say **6 slices configured**;
   - `... | grep -a 'Updated slice' | tail -5`: 5 lines (SD=0xffffff max 1; 0x1 30/30; 0x8 10/10; 0x3 10/10; 0x6 50/50);
   - the B210 max-hold sweep shows the gNB radiating.

On the UE host (you, or whoever has it; copy `app_layer/rig/six_slice/ue_side/` there):
5. `python3 apply_ue_conf.py ~/Documents/oai-slicing/configs/config4-n46-5500/ue.conf --stage s4_cl --dry-run`, then run it
   without `--dry-run`. It prints att_tx / max_rxgain / clock_src for the D28 check and never changes them.
6. start-ue.sh: `md5sum` it (Gate 0: eb74953a…). If it matches, `patch -p1 < start-ue.sh.diff` from the
   repo root there. If not, paste `start-ue.poll.snippet.sh` by hand. Without this, the fixed 20 s wait can
   start policy routing before the 4th tunnel exists.
7. Cold restart: `docker stop ue; sleep 25; docker start ue`.

If 3 cold attaches fail, the first suspect is the bare {sst=1} row. N=4 keeps tonight's max 1, but
SensorScaling saw 6/6 attach failures with max 1 at N=5 (D6). To retry with min 0 / max 10: `patch -R`,
run `gen_patches.py --bare-n4 0/10`, re-apply, then `docker restart gnb`. Or edit the bare row's
max_ratio in slice_policy.json by hand and `docker restart gnb`.

Gates (stop and roll back if any fail after 3 cold attaches):
- **4 tunnels, each in its own subnet**: oaitun_ue1 10.45.x, oaitun_ue1p2 10.46.x, oaitun_ue1p3 10.47.x,
  oaitun_ue1p6 10.50.x (`outdoor/verify-link.sh <UE_USER>@<UE_HOST>`, or `ip -o -4 addr | grep oaitun`);
- **DRB order**: `Bearer Context Setup: PDU Session ID=` 1 -> 10.55.0.11, 2 -> .12, 3 -> .13, 6 -> .16;
- **UE**: `docker logs ue 2>&1 | grep 'Registered slice' | tail -4` shows **total=4**, w=30/10/10/50;
  start-ue prints `4/4 tunnels up`.

Then (plan section 9): `DUR=120 bash finalpaper/scripts/capacity_ul.sh <outdir>` (4 greedy flows); each
app alone, then all together (ul_pass/dl_pass with the CL stand-in); record per-slice delivered bytes,
image IDs and UHD late counts. Ratio changes go through `set_ratio_and_attach.sh 30 10 10 50` (4 weights).

### Stage s4_iq (IQ as the 4th slice)

Needs `oai-nr-ue-slicing:v2.1-tdm-cap8-iq` on the UE host. At 02:00 it was not on the workstation
(`docker image inspect`: no such image). If it ends up under the registry name, regenerate with
`--iq-image <name>`.

1. Leave s4_cl: `patch -R -p1 < app_layer/rig/six_slice/proposed_patches/s4_cl.diff`, then `docker stop upf-s6`.
2. Step 0.2-0.4 again: re-run the generator, which must now report the baseline, and dry-run `s4_iq.diff`.
3. Back up, then `patch -p1 < .../s4_iq.diff`, `docker restart open5gs-5gc`, `up -d --no-deps upf-s5`,
   `docker restart gnb`. gNB gates: 6 configured; 5 'Updated slice' lines (0x8 50/50, 0x5 10/10).
4. UE host: `apply_ue_conf.py <ue.conf> --stage s4_iq`. compose-ue-iq.yaml was derived from the repo's
   compose-ue.yaml, and Gate 0 did not md5 the UE host's copy. First `diff` the UE host's compose-ue.yaml
   against the repo's. If they match, copy the new `configs/config4-n46-5500/compose-ue-iq.yaml` to the UE
   host's config4 directory.
5. **A, plain baseline:** keep the cap8 UE (compose-ue.yaml); cold restart; gates; then capacity plus the passes.
6. **B, IQ image with `--iqsnap.enable 0`** (as generated):
   `sudo install -d -m 0755 -o root -g root /dev/shm/iqsnap /dev/shm/iqsnap/ue` (or `iq_preflight.sh` if
   it exists), then `docker stop ue; docker rm ue; docker compose -f configs/config4-n46-5500/compose-ue-iq.yaml up -d`.
   Run the same gates and the same passes as A, and compare: attach, delivered per slice, BLER, UHD late counts.
7. **C, only if B matches A and you say so:** set `--iqsnap.enable 1` in compose-ue-iq.yaml, recreate the UE,
   and start the host reader (app_layer/apps/iq_streaming, not in the repo yet).

Gates: 4 tunnels including oaitun_ue1p5 at 10.49.x; DRB 5 -> 10.55.0.15; `Registered slice … total=4`;
`docker inspect ue --format '{{.Config.Image}}'` shows the image you meant.

### Stage s5_iq_cl (BLOCKED)

Prerequisites: you say yes to D7; `gnb_image/build_gnb_image.sh` is run while the rig is idle; the new tag
passes an rfsim test with 5-6 PDU sessions (and a re-establishment if one can be provoked); the tag is
ledgered in BUILDS.md and backed up with `docker save`. Then:
1. Reverse s4_iq; stop upf-s5. Re-run the generator and dry-run.
2. Apply `s5_iq_cl.diff` (it also sets `.env` GNB_IMAGE=oai-gnb-slicing:v2.2-pcellfix-e1ap8).
3. `docker restart open5gs-5gc`; `up -d --no-deps upf-s6 upf-s5`; recreate the gNB on the new image with
   `docker compose -f configs/config4-n46-5500/compose.yaml up -d --no-deps gnb` (recreate, not down).
4. gNB gates: **7 slices configured**; **6 'Updated slice'** lines (bare SD=0xffffff max 10); the gnb
   container runs the e1ap8 image ID.
5. UE: `apply_ue_conf.py <ue.conf> --stage s5_iq_cl`; compose-ue-iq.yaml; cold restart.
6. Gates: **5 tunnels** (10.45/46/47/49/50); DRB 5 -> .15, 6 -> .16; `Registered slice … total=5`.

### Stage s2_iq_tel (IQ 90 + telemetry 10, RAN side only)

What changes. On the gNB and UE side there are only 2 data slices: snssaiList [bare, SD5, SD3], policy rows
SD5 90/90 and SD3 10/10, and UE pdu_sessions [id 5, id 3]. The core stays a superset: SD1/SD8/SD3 exactly as
today plus SD5, the same core edits as s4_iq (smf/pfcp/session/amf/nssf, add_user_slices with the
default slice cut to [srsapn], upf-s5). No extra core change is needed. The UE requests a PDU session only
when its NSSAI is in the Allowed NSSAI (nr_nas_msg.c:1898-1907); SD5 and SD3 are subscribed and in the
AMF's plmn_support. The gNB only stores the Allowed NSSAI (ngap_gNB_handlers.c:819), so allowed but
unconfigured SD1/SD8 are harmless.

**Tunnel names.** The UE names the FIRST pdu_sessions entry `oaitun_ue1` whatever its PDU id
(nr_nas_msg.c:1571, `is_default = idx == 0`). With no id 1, IQ (id 5, listed first) is **oaitun_ue1** and
telemetry is **oaitun_ue1p3**. Everything here finds tunnels by UPF subnet (10.49 = SD5, 10.47 = SD3), so
names are reported, not trusted. The IQ sender is run with `--tunnel oaitun_ue1` (s2_pass.sh passes the
interface it finds). **Do not run the 3-slice tools at s2**: ul_pass/dl_pass/exp1 (they refuse after
30_harness.diff), modeb_senders, ota_uldl, outdoor/*, app_layer/apps/video_analytics/client.py and others
hard-code `oaitun_ue1` as SD1's camera tunnel, and at s2 that is IQ's.

**UL weights.** The UE takes its table from the gNB's slice-hint CE (`SLICE_ID` = sid = snssaiList position
+ 1, `TARGET_SLOT` = policy max_ratio; gNB_scheduler_dlsch.c:184-200) and keeps it sorted by sid. So the UE
logs `Registered slice 2 -> LCID x w=90 (total=1)`, then `Registered slice 3 -> LCID y w=10 (total=2)`.
Both inputs are in s2_iq_tel.diff; nothing on the UE side sets weights.

The rig is down: the campaign session stopped its containers at 04:39 (stopped, not removed). Never `compose down`.

1. Step 0: `python3 app_layer/rig/six_slice/gen_patches.py` (all OK), the selftest (OK), then
   `patch --dry-run -p1 < app_layer/rig/six_slice/proposed_patches/s2_iq_tel.diff`.
2. Back up, then apply:
   `D=app_layer/rig/six_slice/proposed_patches/s2_iq_tel.diff; for f in $(awk '$1=="#" && length($2)==32 {print $3}' $D); do cp -p $f $f.bak-20261001-s2; done; patch -p1 < $D`
   (30_harness.diff is optional for s2. If applied, capacity_ul.sh, set_ratio_and_attach.sh `90 10` and
   verify-link.sh work at N=2, and ul_pass/dl_pass/exp1 refuse.)
3. UE host (whoever has it): sync `app_layer/rig/six_slice/ue_side/`, `app_layer/apps/iq_streaming/` (untracked, so not in
   the rsync copy yet) and the new `configs/config4-n46-5500/compose-ue-iq.yaml`; first `diff` the UE host's
   compose-ue.yaml against the repo's. Then:
   - `python3 apply_ue_conf.py ~/Documents/oai-slicing/configs/config4-n46-5500/ue.conf --stage s2_iq_tel --dry-run`,
     then without `--dry-run`;
   - start-ue.sh: md5 eb74953a… -> `patch -p1 < start-ue.sh.diff` (its poll reads N=2 from ue.conf);
   - `bash app_layer/paper_harness/ota_pass/stage_ue_generators.sh` from the workstation, if /tmp/robot_telemetry_sender.py is missing there.
4. Core and gNB (workstation, behind your RF gate): `docker start open5gs-5gc` (re-provisions the
   subscribers), wait healthy; `docker start upf-s1 upf-s8 upf-s3`; `docker compose -f
   configs/config4-n46-5500/compose.yaml up -d --no-deps upf-s5`; `docker start gnb`. If they are running,
   use `docker restart` instead.
5. gNB gates: `TDM_ROUND_ROBIN=1`; **'Slice initialization complete: 4 slices configured'**; **3 'Updated
   slice' lines** (SD=0xffffff max 1, SD=0x5 90/90, SD=0x3 10/10); the B210 sweep shows the gNB radiating.
   This gate also proves the gNB is reading the patched files. `patch` writes new inodes, and `docker start`
   should re-resolve the single-file bind mounts. If it shows **5 slices configured** with SD1/SD8 lines,
   the gNB is reading the old files: recreate it with `docker compose -f configs/config4-n46-5500/compose.yaml up -d --no-deps gnb`.
6. **A, plain cap8** (compose-ue.yaml, today's ue container): `docker start ue` (cold: if it was just stopped, wait 25 s).
   `bash app_layer/rig/six_slice/s2_pass.sh check` must print ALL OK:
   - exactly **2 tunnels**: 10.49.x on oaitun_ue1 and 10.47.x on oaitun_ue1p3;
   - DRB **5 -> 10.55.0.15** and **3 -> 10.55.0.13**;
   - init 4 and 3 'Updated slice' lines;
   - UE **'Registered slice … total=2'** with w=90 and w=10.

   Then `DUR=120 bash app_layer/rig/six_slice/s2_pass.sh capacity <dir>` (2 greedy flows: SD5 5205, SD3 5203)
   and `IQ=0 DUR=120 bash app_layer/rig/six_slice/s2_pass.sh apps <dir>` (telemetry only).
7. **B, cap8-iq with `--iqsnap.enable 0`** (compose-ue-iq.yaml as generated):
   `sudo install -d -m 0755 -o root -g root /dev/shm/iqsnap /dev/shm/iqsnap/ue` (or iq_slice's preflight),
   `docker stop ue; docker rm ue; docker compose -f configs/config4-n46-5500/compose-ue-iq.yaml up -d`.
   Same check, capacity and `IQ=0` apps runs. Compare with A: attach, per-slice delivered, BLER, UHD late counts.
8. **C, only if B matches A and you say so:**
   `sed -i 's/--iqsnap.enable 0/--iqsnap.enable 1/' configs/config4-n46-5500/compose-ue-iq.yaml` on the UE host,
   recreate the UE (as in 7), run `check`, then `DUR=120 bash app_layer/rig/six_slice/s2_pass.sh apps <dir>`.
   That pass starts tel-srv and `app_layer/apps/iq_streaming/server/run_iq_server.sh start`, runs on the UE the
   50 Hz telemetry generator plus `run_iq_sender.sh 120 --tunnel oaitun_ue1`, and reports delivered =
   upf-s5/ogstun5 and upf-s3/ogstun3 rx bytes over each generator's own duration, plus zero-byte
   ("stalled") seconds per slice.
   By hand, the same thing is:
   - workstation: `bash app_layer/apps/iq_streaming/server/run_iq_server.sh start`;
   - UE host: `cd ~/Documents/oai-slicing/app_layer/apps/iq_streaming/client && ./run_iq_sender.sh 120 --tunnel oaitun_ue1`;
   - read `docker exec upf-s5 cat /sys/class/net/ogstun5/statistics/rx_bytes` and
     `docker exec upf-s3 cat /sys/class/net/ogstun3/statistics/rx_bytes` before and after.

Rollback for s2:
1. `patch -R -p1 < app_layer/rig/six_slice/proposed_patches/s2_iq_tel.diff`.
2. `docker stop upf-s5`.
3. `docker restart open5gs-5gc gnb`.
4. UE host: `apply_ue_conf.py <ue.conf> --baseline`, then back to cap8 with
   `docker stop ue; docker rm ue; docker compose -f configs/config4-n46-5500/compose-ue.yaml up -d`.

Decisions for you at s2:
- the bare {sst=1} row stays at tonight's max 1. Max 1 works over the air at N=3, and D6's failure evidence
  is N=5 in rfsim. If attaches fail, regenerate with `--bare s2_iq_tel=0/10`;
- 90/10 as asked: IQ's 9 ranks are mostly padding at 1 snapshot/s;
- the ue.conf order (IQ first, so IQ is oaitun_ue1). Telemetry first would keep IQ on oaitun_ue1p5, but the
  generator keeps ue.conf's first entry equal to the first policy slice, and the selftest enforces it.

### Rollback (any stage)

1. `patch -R -p1 < app_layer/rig/six_slice/proposed_patches/<stage>.diff` (or restore the `.bak-20261001-<stage>` copies).
2. `docker stop upf-s5 upf-s6` (whichever exists); `docker restart open5gs-5gc`.
3. gNB: s4 stages, `docker restart gnb`. s5: `patch -R` puts `.env` back to v2.2-pcellfix, so recreate the gNB with
   `docker compose -f configs/config4-n46-5500/compose.yaml up -d --no-deps gnb`.
4. UE host: `apply_ue_conf.py <ue.conf> --baseline` (or `--restore <backup>`). For IQ stages, go back to cap8 with
   `docker stop ue; docker rm ue; docker compose -f configs/config4-n46-5500/compose-ue.yaml up -d`.
   start-ue.sh can stay: it reads N from ue.conf, so at N=3 it waits for 3 tunnels.
5. Harness: 30_harness.diff behaves the same at N=3. Reverse it only if you want the old scripts back.

## Deviations from the brief, and why

- **compose-ue-iq.yaml mounts `/dev/shm/iqsnap/ue:/iqsnap`, not `/dev/shm/iqsnap:/iqsnap`.** The frozen
  IQSNAP_SPEC_v1.0 (section 15, D-18) requires a per-container directory, and the mandatory
  `iq_preflight.sh` (check 7) refuses any other bind source. To use the brief's path instead, regenerate
  with `--iq-bind /dev/shm/iqsnap`.
- CL is placed before IQ in the s5 snssaiList (see Weights).
- `delivered.py` is included in 30_harness.diff (plan 6.7), because ul_pass/dl_pass now write per-slice
  bytes that nothing else reads.

## Unverified or blocked

- s2_iq_tel: never run over the air. That covers a gNB set that drops SD1/SD8 while the core keeps them, no
  PDU id 1 (IQ on oaitun_ue1), and 90/10.

- **s5_iq_cl is blocked** on the gNB tag (D7). 0002 dry-runs clean against the image's own tree and the
  repo tree. It has not been compiled. The rfsim test has not been run.
- The cap8-iq image is not present on the workstation. The `--iqsnap.*` option names come from the spec
  and have not been checked against a built binary.
- **Never run OTA:** a PDU-id gap (ids 1,2,3,6 at s4_cl), more than 3 slices, and the default-slice cut
  to [srsapn]. The cut was validated only in rfsim (SensorScaling N3-N7). The gap is safe by reading:
  every E1AP/NGAP array is count-indexed.
- Mb/s figures are stale (7.5 Mb/s per slot, from 08-19); the mixed-slot value is 0.2 or 0.29 [E].
- apply_ue_conf.py was tested on a copy of the repo ue.conf only. The live file differs: run it with
  `--dry-run` first.
- The harness changes were checked with `bash -n`, `ast.parse`, and the slice_table.sh functions on
  fixtures. The scripts themselves were never executed. The CL and IQ flows are iperf3 stand-ins.
- The 'Updated slice' tail can include lines from an earlier gNB start. Read the block after the latest
  'Slice initialization complete'.
- `docker restart open5gs-5gc` re-runs add_user_slices.py, which deletes and re-inserts the subscribers
  (fresh SQN, as on every core start). This is plan step 2, but the campaign has lately restarted only
  the gNB. Treat the first attach after a core restart as untested.
- The `#` comments inside the snssaiList (`}, # SD6 ...`) were not parsed by libconfig (no libconfig on
  the host). The selftest checks the comma structure with the comments stripped. A parse error would show
  at gNB restart; dropping the inline comments costs nothing.
