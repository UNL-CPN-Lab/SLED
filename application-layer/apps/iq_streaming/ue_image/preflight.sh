#!/usr/bin/env bash
# preflight.sh - light, read-only checks of the cap8 base and of 0001-iqsnap-ring.patch (no build, no radio, no running
# container is touched). Safe while an experiment runs: docker image inspect, an UNSTARTED container for docker cp,
# and throwaway `docker run --rm --cpus=1 --network none` containers only.
#
#   ./preflight.sh [--no-image-compile] [--dir SCRATCH] [--out FILE]
#
#  1. base image: exact cap8 tag (b2xxfix rejected), RootFS layer-list sha256 prefix 9563dd3e
#  2. sources: docker create (unstarted) + docker cp + docker rm -> SCRATCH/tree (never runs the softmodem)
#  3. spec section 0 sha256 pins (8 files); lineage markers (cap8, not b2xxfix/nasfix/stock/ul-proto); iqsnap files absent
#  4. anchors: exact text at every line the spec's hunks and hook inputs cite; F2 (no control flow in nr-ue.c:975-1067)
#  5. patch: regenerated from src/ == patches/0001 (current); patch --dry-run -p1 on a fresh copy; -N refuses a re-apply
#  6. binary facts (throwaway container): /opt == build-dir binary, NAS_SEC_DBG present, no iqsnap literal, RUNPATH =
#     build dir, CMakeCache AVX512=OFF + Ninja, /iqsnap absent, nr-uesoftmodem --help rc 0
#  7. (default) image-toolchain compile, test/image_compile_check.sh: T0.4 (zero warnings, GCC 13.3, real OAI headers),
#     T0.6 (rt_selftest) and T0.2 (rt_audit of iqsnap_on_slot) before the real build. ~10 s on 1 CPU.
#  8. campaign status (informational only)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
BASE=<registry>/oai-nr-ue-slicing:v2.1-tdm-cap8
LAYERS_PREFIX=9563dd3e
OAI=/root/openairinterface5g
IMAGE_COMPILE=1; S=${PREFLIGHT_DIR:-${TMPDIR:-/tmp}/iq_ue_preflight}; OUT=$HERE/preflight_result.txt
while [ $# -gt 0 ]; do
  case "$1" in
    --no-image-compile) IMAGE_COMPILE=0; shift ;;
    --dir) S=$2; shift 2 ;;
    --out) OUT=$2; shift 2 ;;
    *) echo "usage: $0 [--no-image-compile] [--dir SCRATCH] [--out FILE]" >&2; exit 2 ;;
  esac
done
exec > >(tee "$OUT") 2>&1
NFAIL=0
ok()   { echo "  PASS  $*"; }
bad()  { echo "  FAIL  $*"; NFAIL=$((NFAIL + 1)); }
info() { echo "  info  $*"; }
echo "iqsnap UE-image preflight  $(date -Is)  host $(hostname)"
echo "scratch: $S"

echo "[1] base image"
ID=$(docker image inspect "$BASE" --format '{{.Id}}' 2>/dev/null || true)
if [ -z "$ID" ]; then bad "$BASE not loaded"; echo "RESULT: FAIL (base missing)"; exit 1; fi
ok "$BASE present: $ID"
L=$(docker image inspect "$ID" --format '{{json .RootFS.Layers}}' | sha256sum | cut -d' ' -f1)
case "$L" in "$LAYERS_PREFIX"*) ok "RootFS layer-list sha256 $L (prefix $LAYERS_PREFIX)";; *) bad "layer-list sha256 $L does not start with $LAYERS_PREFIX";; esac
info "other cap8-family tags (not the base): $(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E 'cap8-' | tr '\n' ' ')"

echo "[2] extract sources (unstarted container, docker cp, docker rm)"
rm -rf "$S/tree" "$S/dry"; mkdir -p "$S/tree/cmake_targets/ran_build/build"
CID=$(docker create --network none "$BASE" /bin/true)
for p in executables CMakeLists.txt common openair1 openair2 openair3 nfapi radio; do nice -n 19 docker cp "$CID:$OAI/$p" "$S/tree/$p"; done
for f in CMakeCache.txt build.ninja; do docker cp "$CID:$OAI/cmake_targets/ran_build/build/$f" "$S/tree/cmake_targets/ran_build/build/"; done
docker cp "$CID:$OAI/cmake_targets/build_oai" "$S/tree/cmake_targets/"
st=$(docker inspect -f '{{.State.Status}}' "$CID"); docker rm "$CID" > /dev/null
ok "extracted $(du -sh "$S/tree" | cut -f1) from container ${CID:0:12} (state '$st', never started; removed)"
T=$S/tree

echo "[3] spec section 0 pins and lineage markers"
if (cd "$T" && sha256sum --quiet -c - <<'SUMS'
1a8d4d3193fb0b40b764b92373ddf6a9680d2fc2004d49ae30d06e6bfb44b373  executables/nr-ue.c
face72a94330cd8f9a2e413c3a8d47735c0acbbe0ca02fd59b805ea56e4afae4  executables/nr-uesoftmodem.c
0e1439a90b41f69224d8570796e1528139f37ba286adf6b7b6264036172afc17  CMakeLists.txt
e102bddb5e32c59a978b39d1d7ed867a76be8bbbfbec71b379a77bc7517ab178  executables/nr-ue-ru.c
845a457d7305ac0316194f5f6523276bed3478c60abe5b983164f844eb8a21ae  radio/USRP/usrp_lib.cpp
adb1ab02c7149976f6a46f20682dba8ead6860eff0932ccab5a7a89d7a2b2415  openair1/PHY/NR_REFSIG/sss_nr.h
200621f5db319acc6ddc39180995476134c622aaa9764c8b9e9e20f08b2382b3  openair1/PHY/NR_UE_TRANSPORT/sss_nr.c
f45a892c9542fe01dbae323fc62274b3c2368fcfabcef806b394cf7646b7524f  openair1/PHY/NR_UE_TRANSPORT/nr_prach.c
SUMS
); then ok "8/8 sha256 pins match (nr-ue.c, nr-uesoftmodem.c, CMakeLists.txt, nr-ue-ru.c, usrp_lib.cpp, sss_nr.h, sss_nr.c, nr_prach.c)"
else bad "sha256 pins"; fi
mk() { # mk WANT(1=present,0=absent) FIXED-STRING FILE LABEL
  if grep -Fq -- "$2" "$T/$3"; then f=1; else f=0; fi
  if [ "$f" = "$1" ]; then ok "$4"; else bad "$4"; fi
}
mk 1 'NAS_SEC_DBG' openair3/NAS/NR_UE/nr_nas_msg.c "NAS_SEC_DBG present (nasfix/cap8 lineage)"
mk 1 'ul_slice_lcids[8]' openair2/LAYER2/NR_MAC_UE/mac_defs.h "ul_slice_lcids[8] present (cap8 8-entry table)"
mk 1 'ul_slice_count < 8' openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c "ul_slice_count < 8 present"
mk 1 'define SSS_METRIC_FLOOR_NR   (30000)' openair1/PHY/NR_REFSIG/sss_nr.h "SSS_METRIC_FLOOR_NR (30000) in sss_nr.h (b2xxfix has 8000)"
mk 1 'define SSS_METRIC_FLOOR_NR   (30000)' openair1/PHY/NR_UE_TRANSPORT/sss_nr.c "SSS_METRIC_FLOOR_NR (30000) in sss_nr.c"
mk 0 'define SSS_METRIC_FLOOR_NR   (8000)' openair1/PHY/NR_REFSIG/sss_nr.h "SSS_METRIC_FLOOR_NR (8000) absent"
mk 1 'const int16_t amp = prach_pdu->prach_tx_power;' openair1/PHY/NR_UE_TRANSPORT/nr_prach.c "stock PRACH amplitude line present"
mk 0 'dBm was used as amplitude' openair1/PHY/NR_UE_TRANSPORT/nr_prach.c "b2xxfix PRACH comment absent"
mk 0 'Tolerate short reads' executables/nr-ue-ru.c "ul-proto short-read masking absent"
mk 0 'ret = nsamps' executables/nr-ue-ru.c "ul-proto 'ret = nsamps' absent"
for f in nr-ue-iqsnap.c nr-ue-iqsnap.h iqsnap_abi.h iqsnap_ring.h iqsnap_ring.c; do
  if [ -e "$T/executables/$f" ]; then bad "executables/$f already exists"; fi
done
ok "no iqsnap source in the base tree"
grep -qx 'AVX512:BOOL=OFF' "$T/cmake_targets/ran_build/build/CMakeCache.txt" && ok "CMakeCache AVX512:BOOL=OFF" || bad "CMakeCache AVX512"
grep -qx 'CMAKE_GENERATOR:INTERNAL=Ninja' "$T/cmake_targets/ran_build/build/CMakeCache.txt" && ok "CMakeCache generator Ninja" || bad "CMakeCache generator"
grep -q '^build CMakeFiles/nr-uesoftmodem.dir/executables/nr-ue.c.o:' "$T/cmake_targets/ran_build/build/build.ninja" \
  && ok "object dir CMakeFiles/nr-uesoftmodem.dir/executables/ (build_iq.sh OBJ path)" || bad "nr-uesoftmodem object path"

echo "[4] anchors cited by the spec (exact line text)"
na=0; nb=0
while IFS='|' read -r file line text; do
  [ -z "$file" ] && continue
  got=$(sed -n "${line}p" "$T/$file")
  if [ "$got" = "$text" ]; then na=$((na + 1)); else nb=$((nb + 1)); bad "$file:$line is '$got', spec context wants '$text'"; fi
done <<'ANCHORS'
executables/nr-ue.c|44|#include "log.h"
executables/nr-ue.c|521|    UE->is_synchronized = 0;
executables/nr-ue.c|523|    return 0;
executables/nr-ue.c|711|static inline int get_readBlockSize(uint16_t slot, NR_DL_FRAME_PARMS *fp) {
executables/nr-ue.c|724|  void *rxp[NB_ANTENNAS_RX];
executables/nr-ue.c|759|  int absolute_slot = 0, decoded_frame_rx = MAX_FRAME_NUMBER - 1, trashed_frames = 0;
executables/nr-ue.c|808|        stream_status = STREAM_STATUS_UNSYNC;
executables/nr-ue.c|825|        continue;
executables/nr-ue.c|851|      continue;
executables/nr-ue.c|855|      stream_status = STREAM_STATUS_SYNCING;
executables/nr-ue.c|905|      continue;
executables/nr-ue.c|909|    if (handle_sync_req_from_mac(UE) == 0)
executables/nr-ue.c|910|      continue;
executables/nr-ue.c|913|    absolute_slot++;
executables/nr-ue.c|940|      curMsg.proc.rx_slot_type = NR_DOWNLINK_SLOT;
executables/nr-ue.c|944|    int firstSymSamp = get_firstSymSamp(slot_nr, fp);
executables/nr-ue.c|946|      rxp[i] = (void *)&UE->common_vars.rxdata[i][firstSymSamp + get_samples_slot_timestamp(fp, slot_nr)];
executables/nr-ue.c|948|    int iq_shift_to_apply = 0;
executables/nr-ue.c|949|    if (slot_nr == nb_slot_frame - 1) {
executables/nr-ue.c|965|    const int readBlockSize = get_readBlockSize(slot_nr, fp) - iq_shift_to_apply;
executables/nr-ue.c|966|    openair0_timestamp_t rx_timestamp;
executables/nr-ue.c|967|    int tmp = nrue_ru_read(UE, &rx_timestamp, rxp, readBlockSize, fp->nb_antennas_rx);
executables/nr-ue.c|969|    UEscopeCopyWithMetadata(UE, ueTimeDomainSamples, rxp[0] - firstSymSamp * sizeof(c16_t), sizeof(c16_t), 1, readBlockSize, 0, &meta);
executables/nr-ue.c|970|    AssertFatal(readBlockSize == tmp, "");
executables/nr-ue.c|971|    struct timespec current_time;
executables/nr-ue.c|976|    if(slot_nr == (nb_slot_frame - 1)) {
executables/nr-ue.c|982|        int tmp = nrue_ru_read(UE, &ignore_timestamp, (void **)UE->common_vars.rxdata, first_symbols, fp->nb_antennas_rx);
executables/nr-ue.c|990|    const openair0_timestamp_t writeTimestamp =
executables/nr-ue.c|1055|    int slot = curMsgTx->proc.nr_slot_tx;
executables/nr-ue.c|1058|    int wait_for_prev_slot = stream_status == STREAM_STATUS_SYNCED ? 1 : 0;
executables/nr-ue.c|1066|    stream_status = STREAM_STATUS_SYNCED;
executables/nr-ue.c|1067|    tx_wait_for_dlsch[slot] = 0;
executables/nr-ue.c|1068|  }
executables/nr-uesoftmodem.c|83|#include "executables/nr-ue-ru.h"
executables/nr-uesoftmodem.c|135|void exit_function(const char *file, const char *function, const int line, const char *s, const int assert)
executables/nr-uesoftmodem.c|139|  oai_exit = 1;
executables/nr-uesoftmodem.c|143|  if (assert) {
executables/nr-uesoftmodem.c|144|    abort();
executables/nr-uesoftmodem.c|193|  UE->cont_fo_comp         = nrUE_params.cont_fo_comp;
executables/nr-uesoftmodem.c|254|  //set_softmodem_sighandler();
executables/nr-uesoftmodem.c|372|      set_UE_options(CC_id, UE_CC, cell.ru_id);
executables/nr-uesoftmodem.c|397|      UE_CC->frame_parms = *fp;
executables/nr-uesoftmodem.c|416|      init_nr_ue_vars(UE_CC, inst);
executables/nr-uesoftmodem.c|437|  nrue_init_openair0();
executables/nr-uesoftmodem.c|439|  lock_memory_to_ram();
executables/nr-uesoftmodem.c|453|  nrue_ru_start();
executables/nr-uesoftmodem.c|457|    init_NR_UE_threads(PHY_vars_UE_g[inst][0]);
executables/nr-uesoftmodem.c|467|  config_check_unknown_cmdlineopt(uniqCfg, CONFIG_CHECKALLSECTIONS);
executables/nr-uesoftmodem.c|472|  itti_wait_tasks_end(trigger_deregistration);
executables/nr-uesoftmodem.c|474|  oai_exit = 1;
executables/nr-uesoftmodem.c|486|        int ret = pthread_join(phy_vars->main_thread, NULL);
executables/nr-uesoftmodem.c|494|  }
executables/nr-uesoftmodem.c|496|  nrue_ru_end();
CMakeLists.txt|1923|add_executable(nr-uesoftmodem
CMakeLists.txt|1929|  ${OPENAIR_DIR}/executables/nr-ue-ru.c
CMakeLists.txt|1930|  ${OPENAIR1_DIR}/PHY/TOOLS/phy_scope_interface.c
CMakeLists.txt|1933|  )
ANCHORS
if [ "$nb" = 0 ]; then ok "$na/$na anchor lines match (nr-ue.c :44 :724 :759 :913 :944-971 :1055 :1058 :1066-1068; nr-uesoftmodem.c :83 :135-144 :437 :439 :457 :467 :486 :494 :496; CMakeLists.txt :1923-1933)"; fi
if sed -n '975,1067p' "$T/executables/nr-ue.c" | grep -Eq '(^|[^a-z_])(continue|break|return|goto)([^a-z_]|$)'; then
  bad "F2: control flow inside nr-ue.c:975-1067"; else ok "F2: no continue/break/return/goto in nr-ue.c:975-1067"; fi

echo "[5] patch"
P=$HERE/patches/0001-iqsnap-ring.patch
if TMPDIR=$S "$HERE/make_patch.sh" "$T" "$S/regen.patch" > /dev/null && cmp -s "$S/regen.patch" "$P"; then
  ok "patches/0001 is current: regenerated from src/ is byte-identical (md5 $(md5sum < "$P" | cut -c1-32))"
else bad "patches/0001 differs from a regeneration from src/ (run make_patch.sh)"; fi
mkdir -p "$S/dry"; cp -a "$T/executables" "$T/CMakeLists.txt" "$S/dry/"
if (cd "$S/dry" && patch --dry-run -p1 < "$P" > "$S/dry.log"); then ok "patch --dry-run -p1: clean ($(grep -c '^checking file' "$S/dry.log") files, no fuzz/offset: $(grep -cE 'fuzz|offset' "$S/dry.log" || true) lines)"
else bad "patch --dry-run -p1"; cat "$S/dry.log"; fi
(cd "$S/dry" && patch -p1 -N --batch < "$P" > /dev/null)
if (cd "$S/dry" && patch -p1 -N --batch --dry-run < "$P" > /dev/null 2>&1); then bad "-N did not refuse a second apply"; else ok "patch -p1 -N --batch applies once and refuses a re-apply"; fi
ok "patch touches: $(grep -E '^\+\+\+ ' "$P" | sed 's|^+++ b/||' | tr '\n' ' ')"

echo "[6] binary facts (throwaway container: --rm --cpus=1 --network none)"
if docker run --rm --cpus=1 --network none --entrypoint /bin/bash "$BASE" -c '
  set -e; B=/root/openairinterface5g/cmake_targets/ran_build/build; BIN=/opt/oai-nr-ue/bin/nr-uesoftmodem
  cmp "$BIN" "$B/nr-uesoftmodem"; echo "  PASS  /opt binary == build-dir binary (sha256 $(sha256sum < $BIN | cut -c1-16)...)"
  grep -Faq NAS_SEC_DBG "$BIN"; echo "  PASS  binary carries NAS_SEC_DBG"
  if grep -Faq OAIQSNAP-1.0-SRC "$BIN"; then echo "  FAIL  cap8 binary already carries iqsnap"; exit 1; fi; echo "  PASS  binary has no iqsnap literal (negative control)"
  readelf -d "$BIN" | grep -E "RUNPATH|RPATH" > /tmp/r; grep -q "\[$B\]" /tmp/r; echo "  PASS  RUNPATH = build dir ($B): the build dir must be kept"
  test ! -e /iqsnap; echo "  PASS  /iqsnap absent in the base"
  cd /tmp; timeout 20 nice -n 10 "$BIN" --help > /tmp/h 2>&1; grep -q "Help for section (root section)" /tmp/h; echo "  PASS  nr-uesoftmodem --help rc 0 ($(wc -l < /tmp/h) lines)"
  echo "  info  image toolchain: $(gcc --version | head -1); $(objdump --version | head -1)"'; then :; else bad "binary facts"; fi

if [ "$IMAGE_COMPILE" = 1 ]; then
  echo "[7] image-toolchain compile + RT audit (throwaway container, patch applied only in its discarded layer)"
  if timeout 600 docker run --rm --cpus=1 --network none -v "$HERE:/iq:ro" --entrypoint /bin/bash "$BASE" /iq/test/image_compile_check.sh > "$S/image_compile.log" 2>&1; then
    grep -E '^== (toolchain|compiled|nr-ue|sm|rt_|relocated|iqsnap_on_slot|literals)' "$S/image_compile.log" | sed 's/^== /  PASS  /'
  else bad "image compile check (see $S/image_compile.log)"; tail -20 "$S/image_compile.log"; fi
fi

echo "[8] campaign status (informational)"
info "campaign processes: $(pgrep -fa 'exp1_campaign.sh|ul_pass.sh|dl_pass.sh|capacity_ul.sh' | grep -v pgrep | cut -c1-90 | tr '\n' ';' || true)"
echo
if [ "$NFAIL" = 0 ]; then echo "RESULT: PASS (all checks)"; else echo "RESULT: FAIL ($NFAIL)"; fi
exit $((NFAIL > 0))
