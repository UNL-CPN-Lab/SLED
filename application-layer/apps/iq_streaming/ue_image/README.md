# iqsnap UE image: `oai-nr-ue-slicing:v2.1-tdm-cap8-iq`

This directory turns the frozen design `docs/three_slices/IQSNAP_SPEC_v1.0.md` (revision 3) into a patch for the cap8 UE, plus the scripts to build, check and test it. The patched `nr-uesoftmodem` copies 1 ms of post-sync IQ once a second into a shared-memory ring on a host tmpfs. A host reader (`app_layer/apps/iq_streaming/`, written separately) picks the captures up from there. The UE side adds no thread and makes no syscall on the real-time path. It is off unless `--iqsnap.enable 1` is passed.

**Status (2026-10-01, written and verified while an experiment was running; nothing built yet):**
- the patch applies cleanly to the exact cap8 tree;
- the new code compiles with zero warnings using the image's own GCC 13.3 and the real OAI headers;
- the real-time audit passes;
- the standalone ring tests pass (182 C checks, plus the layout cross-check and a Python check of a real mock ring).

The image itself has **not** been built. That happens in an idle window with `build_iq_image.sh`.

## Files

| file | what it is |
|---|---|
| `patches/0001-iqsnap-ring.patch` | **The patch.** `-p1`, relative to `/root/openairinterface5g` in the cap8 image. It adds 5 files under `executables/` and edits `nr-ue.c` (2 hunks), `nr-uesoftmodem.c` (4) and `CMakeLists.txt` (1), exactly per spec §4. Generated from `src/` by `make_patch.sh`; do not edit it by hand. |
| `src/executables/` | Patch sources. `iqsnap_abi.h`, `nr-ue-iqsnap.h` and `iqsnap_ring.h` are verbatim from spec §5.2, §4.1 and §7.2. `nr-ue-iqsnap.c` is §7.3 verbatim plus `iqsnap_init`, written from §8.1. `iqsnap_ring.c` is the §8.3 guard and §8.2 helpers verbatim, plus `iqsnap_ring_create` written from §8.2. |
| `make_patch.sh TREE` | Regenerates the patch from `src/` and a pristine cap8 tree. It asserts every anchor line by its text before inserting anything. |
| `Dockerfile.nrue-iq` | The §15 recipe: FROM cap8, COPY, `RUN bash /tmp/build_iq.sh`, then `ENV IQSNAP_IMAGE`. It never creates `/iqsnap`. Kept as the reference; use `build_iq_image.sh` on the workstation. |
| `build_iq.sh` + `iq_gates.sh` | The in-image build: §15 `build_iq.sh`, with its gate functions moved verbatim into `iq_gates.sh` so the smoke test can reuse them. Steps: base pins and lineage markers; `patch --dry-run`, then `patch -p1 -N --batch`; exactly `./build_oai -w USRP --ninja --nrUE --noavx512 --build-tool-opt -j8`; copy to `/opt`; strings, ISA, `.so`, RUNPATH and RT-audit gates. The build dir is kept. |
| `build_iq_image.sh` | **The idle-window builder** (below). |
| `preflight.sh` | Light, read-only checks against the cap8 image (below). The output of tonight's run is in `preflight_result.txt`. |
| `iqsnap_layout.json` | Every struct size, field offset, constant and Python format of the ring ABI. It is printed by `test/abi_dump.c` with `offsetof`/`sizeof`, for `app_layer/apps/iq_streaming/iqsnap_layout.py`. |
| `test/` | Standalone tests (no OAI): `run_tests.sh`, `test_ring.c`, `iqs_sim.h` (synthetic UE plus a glue mock shaped like §7.3), `abi_dump.c`, `check_layout.py`, `image_compile_check.sh`, `mock_writer.c` and `run_in_ns.sh`. |

## Build in the idle window (one command)

```bash
cd <app-layer>/apps/iq_streaming/ue_image && ./build_iq_image.sh
```

What it does:
- **Campaign guard.** It refuses to start while `pgrep -f "exp1_campaign.sh|ul_pass.sh|dl_pass.sh|capacity_ul.sh"` matches anything other than its own process ancestry. It polls every 10 s, and if a campaign appears it kills **its own** build container (by ID) and stops.
  - The pattern also matches watcher loops whose command line merely contains those names. The script prints every match and flags any that contain `pgrep`.
  - If a match is a watcher, rerun with `IQ_BUILD_IGNORE_PIDS="<pid>" ./build_iq_image.sh`.
  - Mid-build and mid-save, a **new** match whose command line contains `pgrep` (a watcher loop) is logged once and does not abort. A real campaign always runs as its own `bash …/exp1_campaign.sh` (`ul_pass.sh`, …) process, so it is still caught and aborts the build.
  - Use `./build_iq_image.sh --dry-run` to run only the guard and the base checks.
- **Build.** `docker create` from the exact cap8 tag. Before anything else it checks that the layer-list sha256 starts with `9563dd3e` and that there are 20 GB free.
  - The build container is confined with `--cpuset-cpus ${BUILD_CPUS:-0-7} --cpus=8`; buildx is not used.
  - It copies in the patch and the scripts (as the Dockerfile's COPY does) and runs `nice -n 10 bash /tmp/build_iq.sh`.
- **Commit.** `docker commit` to `oai-nr-ue-slicing:v2.1-tdm-cap8-iq` with `ENV IQSNAP_IMAGE`, the restored `CMD ["/bin/bash"]` and `WORKDIR /root`, and labels: `org.unl.iqsnap.source`, `patch_md5`, `build_iq_md5`, `iq_gates_md5`, base id and layer hash, `built_at`. It then checks that the result is the cap8 layers plus exactly one layer.
- **Smoke tests** (throwaway, `--rm --network none --cpus=1`, no radio):
  - `nr-uesoftmodem --help`;
  - `strings` gates: `NAS_SEC_DBG`, `OAIQSNAP-1.0-SRC`, `iqsnap: disabled (iqsnap.enable=0)`;
  - `cmp` of `/opt` against the build dir, RUNPATH, `ldd` with nothing "not found", `/iqsnap` absent, `so.sha256` re-verified;
  - `rt_selftest` + `rt_audit` on `nr-ue-iqsnap.c.o`.
- **Save.** `docker save` to `<image-backups>/oai-nr-ue-slicing_v2.1-tdm-cap8-iq.tar`, with the md5 written next to it (`.tar.md5`). There is **no registry push**; count a push only after a `docker pull` succeeds.
- **Log.** Everything goes to `image-backups/build_logs/build_iq_image_<timestamp>.log`.

**Expected duration [E, not measured]:** about 20-40 min. That is a cmake reconfigure, about 5 compiles and a relink, two `objdump` ISA scans of the 47 MB binary, the commit, and a `docker save` of a ~6.5 GB tar. A T-tracer or genids header regeneration could widen the rebuild. The `.so` hash gate catches any change to a shared object.

**Knobs:** `BUILD_CPUS`, `IQ_BUILD_TIMEOUT` (default 5400 s), `IQ_FORCE=1` (re-tags an existing `-iq` image as `-iq-prev-<ts>` and rebuilds), `IQ_SKIP_SAVE=1`, `LOG_DIR`.

## Deploy tomorrow (UE host)

1. **Get the image to the UE host.** Copy the tar and check its md5, then `docker load -i oai-nr-ue-slicing_v2.1-tdm-cap8-iq.tar` (D3). The local tag is `oai-nr-ue-slicing:v2.1-tdm-cap8-iq`, with **no registry prefix**, so the compose file must use exactly that name or a retag of it.
2. **Host directory** (the mandatory `iq_preflight.sh` of spec §15 does this; that script is not in this directory yet):
   ```bash
   sudo install -d -m 0755 -o root -g root /dev/shm/iqsnap /dev/shm/iqsnap/ue
   cat /sys/kernel/mm/transparent_hugepage/shmem_enabled   # must be [never], [deny] or [advise] (spec 11, check 9)
   findmnt -no OPTIONS --target /dev/shm/iqsnap/ue          # no huge= other than huge=never
   ```
   The directory must be root-owned and not group- or world-writable. The UE refuses anything else (`DIR_PERMS`).
3. **`compose-ue-iq.yaml`** is written by another agent in `app_layer/rig/six_slice/`. It is a copy of `compose-ue.yaml` with exactly these changes:
   - `image: oai-nr-ue-slicing:v2.1-tdm-cap8-iq`
   - an extra volume `- /dev/shm/iqsnap/ue:/iqsnap`, one directory per container (spec D-18 and §15). **Note:** the task text said `/dev/shm/iqsnap:/iqsnap`. The frozen spec uses the per-container subdirectory, so a second UE on the same host never shares a ring directory.
   - optionally, `environment: IQSNAP_PROVENANCE=config4-n46-5500/compose-ue-iq.yaml`
   - `USE_ADDITIONAL_OPTIONS` gains `--iqsnap.enable 1 --iqsnap.period_ms 1000 --iqsnap.dur_ms 1 --iqsnap.start_slot 0`

   Everything else is unchanged: cpuset `0-7`, privileged, `IPC_LOCK`, memlock -1, `network_mode: host`. Never add `ipc: host` (the UE would refuse its own `/dev/shm`) or a `tmpfs:` entry.
4. **Never pass `--iqsnap.*` to the cap8 image.** OAI exits at `nr-uesoftmodem.c:467` on an unknown option.
5. **Check the UE log for one of these lines:**
   - `iqsnap: ENABLED path=/iqsnap/iqsnap.ring instance=... bytes=1581056 entries=8 ... mlock=yes guard=1 mode=0644 ...`
   - `iqsnap: DISABLED reason=<NO_DIR|NOT_TMPFS|DIR_PERMS|MLOCK|...> ...`: the UE keeps running without IQ.
   - `iqsnap: disabled (iqsnap.enable=0)`

   The ring is `/dev/shm/iqsnap/ue/iqsnap.ring` on the host: root, 0644, 1,581,056 B, with an OFD write lock held by the UE.
6. **Test order (spec T4):**
   - T4.1: `--iqsnap.enable 1 --iqsnap.period_ms 0` (heartbeat only) for 120 s. Expect `discont_events == 1`; this gates the UHD timestamp unknown.
   - T4.2: `enable 0` against cap8 for parity.
   - T4.3: 1 Hz capture for 120 s.

### `--iqsnap.*` knobs (spec §9)

| knob | default | allowed |
|---|---|---|
| `enable` | 0 | 0/1 |
| `path` | `/iqsnap/iqsnap.ring` | absolute, < 200 chars, basename ≤ 48 |
| `period_ms` | 1000 | 0 (requests only), or a multiple of 10·frame_mod in [10·frame_mod, 3600000] |
| `dur_ms` | 1 | 1..10 |
| `start_slot` | 0 | `start_slot + dur_ms·slots_per_subframe ≤ slots_per_frame` |
| `frame_mod` / `frame_rem` | 2 / 0 | 1,2,4..64 / < frame_mod (2/0 = SSB frames) |
| `ring_entries` | 8 | 2..64 |
| `n_ant` | 1 | clamped to 1..min(4, nb_rx) |
| `req_min_gap_ms` | 100 | 10·frame_mod..60000 |
| `pause_lease_ms` | 5000 | 1000..600000 |
| `require_mlock` / `sigbus_guard` | 1 / 1 | 0/1 |
| `file_mode` / `file_gid` | 0644 / -1 | 0600, 0644; 0640/0660/0664 only with file_gid ≥ 1 (octal on the command line only) |
| `max_ring_mb` | 64 | 1..1024 |

Stress configuration (every slot, includes the slot-19 shift path): `--iqsnap.frame_mod 1 --iqsnap.period_ms 10 --iqsnap.dur_ms 10 --iqsnap.start_slot 0`.

## Rollback

`compose-ue.yaml` stays pinned to cap8. To go back:
1. `docker stop ue`. **Never** use `docker compose down`, which wipes subscriber SQNs.
2. Start with `compose-ue.yaml`.

`--iqsnap.enable 0` on the `-iq` image is the other fallback: it costs one untaken branch per slot. A stale ring file left in `/dev/shm/iqsnap/ue` is harmless.

## Verification tonight

**`preflight.sh` (all PASS).** Full output in `preflight_result.txt`.
- Base and patch: cap8 tag `8dc35acb950a`, layer-list sha256 `9563dd3e…`, 8/8 spec §0 pins, 10 lineage markers, and 57/57 anchor lines. F2 (no control flow in `nr-ue.c:975-1067`) holds. The patch is byte-identical to a regeneration from `src/`, its dry run is clean (8 files, no fuzz), and `-N` refuses a re-apply.
- cap8 binary: `/opt` == build dir; `NAS_SEC_DBG` present, no iqsnap literal; RUNPATH is the build dir; `--help` rc 0.
- **Image toolchain** (GCC 13.3, binutils 2.42, real OAI headers and exact build.ninja flags; throwaway container, patch applied only in its discarded layer):
  - `nr-ue-iqsnap.c` and `iqsnap_ring.c` compile with 0 warnings;
  - `nr-ue.c` and `nr-uesoftmodem.c` have 0 warnings before and after the patch;
  - `rt_selftest` passes (2 clean cases accepted, 5 bad ones rejected);
  - `rt_audit iqsnap_on_slot` passes: relocated branch targets are only `memcpy` and `__stack_chk_fail`, with 2 `rdtsc`, 4 `sfence` and no `.cold` part.

**`test/run_tests.sh` (all PASS)**, plain `gcc -O2`, private user+mount namespace, two pinned cores:
- T0.3 layout cross-check against spec §5.3 (6 blocks, 41 fixed offsets);
- create, header, OFD write lock, and orphan-lock visibility after `rm`;
- 20 s at 1 Hz with payload verification, and lapping;
- cadence over 10⁶ slots with random slot-19 shifts;
- discontinuities, the unsynced odd entry (reader never spins), requests and rate limit, slot-19 geometry and clipping, pause lease;
- the seqlock under load (0 inconsistent entries accepted, torn and lost detected), also with glibc non-temporal memcpy forced;
- 16 create-failure cases (each disables cleanly and leaves no temp file);
- SIGBUS guard: a truncation is survived at 1.6 MB and 59 MB with a stall of about 160-270 µs that does not depend on ring size;
- `kill`/`sigqueue`/unrelated faults still kill the process;
- 4 same-size refill variants trip the identity check with ≤ 1 minor fault;
- the `mock_writer` ring verified from Python.

**Not verified:**
- the real build: the `.so`-unchanged gate, the T-tracer regeneration cascade, the layer size;
- whether the `docker commit --change` config restore and the labels come out exactly as intended (the script checks them after commit);
- THP and mount options on the UE host;
- UHD block-split timestamps (T4.1);
- everything that needs the radio or rfsim (T3/T4).
