# iq_gates.sh - gate functions of IQSNAP_SPEC_v1.0 rev 3 section 15 (build_iq.sh), verbatim, factored into a sourced file
# so the same rt_audit / rt_selftest also run in the post-commit smoke test (build_iq_image.sh) and in preflight.sh.
# D-17 / F31: no '!'-negated gates, no 'producer | grep -q', no gate as a non-final member of an '&&' list.
# Callers set: BIN (binary for binhas), T (scratch dir for rt_audit/rt_selftest). Sourced under 'set -euo pipefail'.
fail()   { echo "BUILD_IQ FAIL: $*" >&2; exit 1; }
has()    { grep -Fq -- "$1" "$2" || fail "missing '$1' in $2"; }
hasnt()  { if grep -Fq -- "$1" "$2"; then fail "forbidden '$1' in $2"; fi; }
binhas() { grep -Faq -- "$1" "$BIN" || fail "binary lacks '$1'"; }            # reads the file: no SIGPIPE
isa_scan() { local n; n=$(objdump -d --no-show-raw-insn "$1" | { grep -cE '%zmm|%tmm|\{%k[1-7]\}' || true; })
             test "$n" = 0 || fail "ISA: $n AVX-512/AMX lines in $1"; }       # assignment propagates objdump failure
FORBID='[[:space:]](syscall|sysenter|int[[:space:]]+\$0x80|mfence|lfence|lock|cmpxchg[a-z0-9]*|xadd[a-z]*)([[:space:]]|$)|[[:space:]]xchg[a-z]*[[:space:]][^#]*\('
NOPS='[[:space:]](xchg[[:space:]]+%ax,%ax|(data16[[:space:]]+)*(cs[[:space:]]+)?nop[a-z]*)([[:space:]]|$)'
ALLOW='memcpy|memset|__memcpy_chk|__memset_chk|__stack_chk_fail|\.text(\.unlikely)?'
# rt_audit OBJ SYM: audits SYM and SYM.cold in a relocatable object. Explicit returns only: callers use it
# under 'if' / '||', where set -e is off (F31).
# Each direct branch (call|j*) is paired with the relocation objdump prints on the NEXT line.
#  - relocated branch: judged by its relocation target. Its displayed target is only the next byte, which at the
#    end of a section is the NEXT symbol (F39), so the display is ignored.
#  - unrelocated branch: its displayed target is exact and must stay inside SYM / SYM.cold (catches a tail jmp
#    or call to a local function).
# Indirect jumps (switch tables, 'notrack jmp *%reg') stay inside the function and are not flagged; an external
# tail call in a -fPIC .o always carries a relocation.
rt_audit() {
  local o=$1 f=$2 s="$T/rt.$2.s"
  objdump -dr --no-show-raw-insn "$o" > "$T/rt.all" || return 1
  awk -v f="$f" '/^Disassembly of section/ {on=0; next}
                 $0 ~ ("^[0-9a-f]+ <" f "(\\.cold)?>:$") {on=1; next}
                 /^[0-9a-f]+ <[^>]+>:$/ {on=0; next}
                 on' "$T/rt.all" > "$s" || return 1
  test -s "$s" || { echo "rt_audit: $f not in $o"; return 1; }
  grep -Ev "$NOPS" "$s" > "$s.nonop" || true              # gas pads with 66 90 = 'xchg %ax,%ax' (F32)
  if grep -En "$FORBID" "$s.nonop"; then echo "rt_audit: forbidden instruction in $f"; return 1; fi
  if grep -En '[[:space:]]call[a-z]*[[:space:]]+\*' "$s"; then echo "rt_audit: indirect call in $f"; return 1; fi
  awk -v tf="$s.tgt" -v uf="$s.unrel" '
    function flush() { if (pend != "") print pend > uf; pend = "" }
    BEGIN { printf "" > tf; printf "" > uf }
    /^[[:space:]]+[0-9a-f]+:[[:space:]]+(call|j[a-z]+)[[:space:]]/ { flush(); pend = $0; next }
    pend != "" && /R_X86_64_/ { t = $NF; sub(/[-+]0x[0-9a-f]+$/, "", t); print t > tf; pend = ""; next }
    { flush() }
    END { flush() }' "$s" || return 1                     # e.g. "memcpy-0x4" -> memcpy into .tgt
  sort -u -o "$s.tgt" "$s.tgt" || return 1
  if grep -Evx "$ALLOW|$f(\\.cold)?" "$s.tgt"; then echo "rt_audit: non-allowlisted branch target in $f"; return 1; fi
  sed -nE 's/.*[[:space:]][0-9a-f]+ <([^>]+)>[[:space:]]*$/\1/p' "$s.unrel" > "$s.utgt" || return 1
  if grep -Evx "$f(\\.cold)?(\\+0x[0-9a-f]+)?" "$s.utgt"; then echo "rt_audit: unrelocated branch leaves $f"; return 1; fi
  return 0
}
rt_selftest() {                                             # T0.6: 2 clean functions must pass, 5 bad ones must fail
  cat > "$T/st.c" <<'C'
#include <string.h>
#include <time.h>
void st_clean(char *d, const char *s, unsigned n) { __asm__ volatile(".byte 0x66,0x90"); memcpy(d, s, n); __builtin_ia32_sfence(); }
long st_lock(long *p) { return __atomic_fetch_add(p, 1, __ATOMIC_SEQ_CST); }
long st_call(void) { struct timespec t; clock_gettime(CLOCK_REALTIME, &t); return t.tv_nsec; }
long st_ind(long (*fp)(void)) { return fp() + 1; }
C
  cat > "$T/st2.c" <<'C'
#include <string.h>
void st_chk(char *d, const char *s, unsigned n) { char b[64]; if (n > 64) n = 64; memcpy(b, s, n); memcpy(d, b, n); }
void st_next(int *p) { *p = 1; }
__attribute__((noinline, noipa)) static long st_helper(long x) { return x * 3 + 1; }
long st_tail(long x) { return st_helper(x + 1); }
long st_lcall(long x) { return st_helper(x) + 7; }
C
  gcc -std=gnu11 -O2 -fPIC -c "$T/st.c" -o "$T/st.o" || fail "audit self-test: compile st.c"
  gcc -std=gnu11 -O2 -fPIC -fstack-protector-strong -falign-functions=1 -c "$T/st2.c" -o "$T/st2.o" || fail "audit self-test: compile st2.c"
  rt_audit "$T/st.o" st_clean || fail "audit self-test: clean object with a 66 90 pad rejected"
  rt_audit "$T/st2.o" st_chk || fail "audit self-test: relocated noreturn call at the end of st_chk rejected (F39)"
  grep -qx __stack_chk_fail "$T/rt.st_chk.s.tgt" || fail "audit self-test: st_chk has no stack-protector call (case not exercised)"
  for b in st_lock st_call st_ind; do
    if rt_audit "$T/st.o" "$b"; then fail "audit self-test: $b accepted"; fi
  done
  for b in st_tail st_lcall; do
    if rt_audit "$T/st2.o" "$b"; then fail "audit self-test: $b (unrelocated branch to a local function) accepted"; fi
  done
}
