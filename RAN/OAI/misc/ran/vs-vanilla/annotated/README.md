# Annotated slicing sources — a reading guide

## 1. What this directory is

This is the OAI network-slicing fork's changes **rewritten as readable C**, one file per
area of the design, with every added or modified region carried under an explanatory
banner comment.

It exists because a `diff` is the wrong artefact for explaining a design. A unified patch
shows you the lines that changed but hides the function they sit in, the vanilla behaviour
they replaced, and the reason anyone bothered. These six files show the changed code
**verbatim**, in file order, wrapped in enough untouched context to place it, and each
region is preceded by a banner saying what it does, what upstream OAI did there before,
and why it exists — in plain English, assuming C but **no 5G knowledge**.

- **Fork:** the repository root (`../../../`) — gNB scheduler v8.5.0, UE MAC v2.0.0
  (images `oai-gnb-slicing:v2.1-tdm`, `oai-nr-ue-slicing:v2.1-tdm`)
- **Vanilla:** `/home/workstation/Documents/RAN_Research/vanilla-oai-baseline` — upstream
  OpenAirInterface 2.4.0, commit `5a339d66`
- **Policy under test:** three slices, 60 % / 30 % / 10 % of capacity, enforced every
  0.5 ms slot, in both directions.

**6 files · 5,899 lines · 76 annotated regions.**

---

## 2. Reading order

Read them in this order. It goes smallest-and-cleverest first, biggest-and-messiest last,
and each file supplies vocabulary the next one assumes.

| # | File | Why read it here |
|---|---|---|
| 1 | **`nr_mac_common.annotated.c`** | The best idea in the fork, in 62 lines of added code: one pure function compiled into **both** the base station and the handset, so the two ends agree on who owns each uplink slot with zero bits sent over the air. Start here — it is short, self-contained, and it frames everything else. |
| 2 | `config_and_ce.annotated.c` | Where the 60/30/10 numbers physically enter the system (a JSON file named from `gnb.conf`), and the wire format of the fork's one new air-interface message. Read before any scheduler file so "slice id", "S-NSSAI" and "slice hint" are concrete rather than abstract. |
| 3 | `nr_mac_gNB_h.annotated.c` | The data model. Names every struct and field the two schedulers manipulate, and states up front which of them are dead. Cheap to read and it stops the scheduler files from being a soup of unfamiliar field names. |
| 4 | `ue_side.annotated.c` | The other end of file 1's contract: the handset receives the slice hint, then recomputes slot ownership itself and obeys it. This is the file that explains *why* the uplink is the hard direction at all. |
| 5 | `gNB_scheduler_ulsch.annotated.c` | The base station's half of the uplink: slot ownership, hint emission, and an entire second (frequency-division) enforcement mechanism that is present but dormant. Also the most honest file about what is dead. |
| 6 | `gNB_scheduler_dlsch.annotated.c` | The downlink core, and the largest change by far. Read last: it contains the credit round-robin that decides the ratio and the hard filter that enforces it, but it also carries every alternative mode, the logging, and the scaffolding of the abandoned experiment. |

If you only have ten minutes: read file 1 end to end, then jump straight to block **[25]**
in file 6 (the hard-enforcement filter). Those two are the mechanism; everything else is
plumbing around them.

---

## 3. The files

### 1. `nr_mac_common.annotated.c` — 537 lines · 3 regions (3 added, 0 modified)

Annotates `openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c`, the shared MAC helper library
that CMake compiles into *both* the `nr-softmodem` (base station) and `nr-uesoftmodem`
(handset) binaries. The fork touches no upstream line here — the whole delta is 62 lines
appended at end of file.

**What you learn:** why uplink slicing is fundamentally harder than downlink (the base
station grants *bytes*, but 3GPP gives the handset the choice of *which queue fills them*),
and the fork's answer: `nr_ul_slice_index_for_slot()`, a stateless function both ends run
on inputs they already share, so both compute the same slot owner with no per-slot
signalling. Two design decisions get worked arithmetic: ranking uplink-capable slots
instead of `slot % N` (the naive version starves the 60 % slice to exactly zero under this
TDD pattern), and dividing weights by their GCD (60/30/10 → 6/3/1, same ratios, 10× lower
worst-case wait). Closes with eight numbered honesty notes: one unreachable `return`, two
redundant guards, a frame-counter wrap that skews one cycle every 10.24 s, and a comment
in the sibling scheduler that no longer describes what the handset does.

### 2. `config_and_ce.annotated.c` — 571 lines · 8 regions (8 added, 0 modified)

Covers three real files: `openair2/GNB_APP/gnb_config.c`,
`openair2/GNB_APP/MACRLC_nr_paramdef.h`, and `openair2/LAYER2/NR_MAC_COMMON/nr_mac.h`.

**What you learn:** the on/off switch for the entire feature. A ~48-line start-up block
reads a new `gnb.conf` key (`SliceConf`) pointing at a JSON policy file, re-parses the
standard `snssaiList` the signalling code already reads, and builds the scheduler's own
slice table — slice 0 = "unassigned", slices 1..N in config-file order, each with a
capacity policy. Everything downstream is gated on `dl_num_slice > 1`. The second half is
the genuine protocol extension: `NR_MAC_CE_SLICE_HINT`, a custom 3-byte MAC control element
sent on a *reserved* 3GPP codepoint (`0x2E`), whose third byte is named `TARGET_SLOT` but
in v8.5.0 actually carries the slice's policy weight. Interoperability consequence stated
plainly: this gNB only fully interworks with this UE.

### 3. `nr_mac_gNB_h.annotated.c` — 866 lines · 18 regions (18 added, 0 modified)

Annotates `openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h`, the gNB MAC's central header. Pure
insertion: 5 new struct types, 1 macro, 1 `#define`, and new fields appended to 3 existing
structs — no vanilla line touched, so the untouched parts of the MAC keep their field
order.

**What you learn:** the shape of the design rather than its edits — the cell-wide slice
table, the per-UE LCID→slice map, and the state for *two* enforcement strategies that were
both built and both kept (per-slot TDM credits vs. per-transport-block byte budgets). It is
also the file that lists the dead weight up front: nine declared-but-never-used fields and
one whole type (`nr_slice_stats_t`), plus a `mutex` that is initialised and never locked
and an array that is one element short of its own `MAX_NUM_SLICE`. 3 of the 18 regions are
marked `[DISABLED - failed experiment]` — see §6.

### 4. `ue_side.annotated.c` — 933 lines · 6 regions (4 added, 2 modified)

Covers both handset files: `openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c` (PART 1 — receive
and store the slice hint) and `nr_ue_scheduler.c` (PART 2 — apply it on every grant),
presented in that order because that is the direction the data flows. A short `[REFERENCE]`
appendix reproduces three definitions from other files that PARTs 1 and 2 are meaningless
without; those are not counted in the 6 regions.

**What you learn:** the clearest statement of the uplink problem, and the owner-priority
filter that solves it — including the fact that it is **work-conserving by default**: if
the slot's owning slice has nothing queued, the grant is given away rather than wasted, and
strict owner-or-nothing behaviour requires `UL_STRICT_ISOLATION=1` in the handset's
environment. Also flags that the 2 `[MODIFIED]` regions are *not* slicing work at all —
they are two `AssertFatal()` calls downgraded to soft returns, left over from the abandoned
experiment, one of which returns the wrong error code.

### 5. `gNB_scheduler_ulsch.annotated.c` — 972 lines · 9 regions (3 added, 6 modified)

Annotates `openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c`. Every hunk is a pure
insertion — `diff` produces no `-` lines — so `[MODIFIED]` here means "new code inserted
into an existing upstream function, changing its behaviour", and the vanilla/ours pairs
show statement sequences rather than altered lines.

**What you learn:** the base station's half of the uplink agreement —
`nr_ul_hard_slice_select()`, which calls the shared function from file 1 and stores the
result, plus the slice-hint emission and its post-attach cooldown. It also documents a
complete *second* mechanism (per-slice PRB caps inside `pf_ul()`, i.e. frequency division)
that is coherent, present, and **dormant**: its enforcement site is skipped for any UE
under hard isolation, which in the tested 3-slice setup is every UE with more than one
bearer. The closing "summary for reviewers" splits the file three ways — live, dormant,
dead — and lists three comments that contradict their own code.

### 6. `gNB_scheduler_dlsch.annotated.c` — 2,020 lines · 32 regions (20 added, 10 modified, 2 disabled)

Annotates `openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c` — vanilla 1,444 lines → fork
2,532. The largest single change in the fork and the one that produced the published
downlink numbers.

**What you learn:** the full downlink chain, in five blocks that are the whole mechanism —
`[7]` where the 60/30/10 numbers enter (JSON policy parse), `[8]` how a byte gets labelled
with a slice (LCID → slice id), `[9]` which slices are eligible this slot (queue depths),
`[18]` who wins the slot (credit-based weighted round robin: every active slice earns its
weight in credit each slot, the highest-credit slice wins and pays 100), and `[25]` why the
losers' bytes cannot sneak out (the hard filter inside the PDU-assembly loop, the single
most important change in the file). The remaining regions are the two alternative modes,
the uplink hint side-channel, diagnostics, and scaffolding. Honesty is carried inline: two
added regions are dead code, one added comment contradicts the function it labels, and
block `[18]` states the real scope limit — the credit rotation lives in the *per-UE* struct,
so it enforces the ratio **within** each UE's traffic, not across UEs.

---

## 4. How to read an annotation

Every changed region is introduced by a banner:

```c
/* ============================================================================
 * [ADDED] <short title>
 * ----------------------------------------------------------------------------
 * WHAT:    one or two sentences, plain English.
 * VANILLA: what upstream OAI did here before (or "did not exist").
 * WHY:     what problem this solves; any 5G term used is explained.
 * WHERE:   <path>:<line range in the fork>
 * ========================================================================= */
```

- **`[ADDED]`** — new code that has no upstream counterpart.
- **`[MODIFIED]`** — upstream code whose behaviour changed. These banners add a
  before/after pair:

  ```
   *   vanilla:  <the original line>
   *   ours:     <the new line>
  ```

  In files where the fork only *inserted* into existing functions without rewriting any
  line (`gNB_scheduler_ulsch.annotated.c`), the pair shows the statement **sequence**
  before and after instead.
- **`[DISABLED - failed experiment]`** — code from the abandoned multi-PDSCH work. Shown
  only where live code branches around it. See §6.
- **`[REFERENCE]`** — in `ue_side.annotated.c` only: a definition copied in from another
  file purely so the surrounding code makes sense. Not a change, not counted.

Other conventions:

- **`/* ... unchanged ... */`** elides a stretch of untouched upstream code, often with a
  one-line note on what was skipped. Enclosing function signatures and a few surrounding
  lines are always kept so a region can be located.
- **`WHERE:`** gives the path and line range **in the fork** (`../as-built/…`), so any
  block can be checked against the real source in one jump.
- **`HONESTY:` / `HONESTY NOTE:` / numbered `H1..H8` notes** flag dead code, unused fields,
  redundant guards, latent defects, and comments that contradict their own code. These are
  deliberate. Where the fork is untidy, the annotation says so rather than quietly
  presenting a cleaned-up version.
- Regions appear in **source order**; several files number them (`[1]`…`[32]`) and end with
  a short "reading path for a reviewer in a hurry".

---

## 5. This is derived, read-only documentation

**These `.c` files do not compile and must never be built.** They are a reading aid, not
source. Concretely:

- They are stitched from elided fragments, so they are not translation units.
- `nr_mac_gNB_h.annotated.c` is a **header's** contents in a file named `.c`.
- `ue_side.annotated.c` merges **two** real files; `config_and_ce.annotated.c` merges
  **three**.
- Nothing in this directory is in any build system, and nothing should import it.

The authoritative sources are:

| Want | Go to |
|---|---|
| The real, buildable code | the repository root (`../../../`) |
| The exact machine-checkable diffs | `../*.patch` (per file), `../ALL-slicing-core.patch` (all 8 files, 2,238 lines) |
| The upstream baseline being compared against | `/home/workstation/Documents/RAN_Research/vanilla-oai-baseline` |
| Context: what changed and why, at project level | `../README.md` |

Annotated file → real source → patch:

| Annotated file | Real source file(s) | Patch |
|---|---|---|
| `nr_mac_common.annotated.c` | `openair2/LAYER2/NR_MAC_COMMON/nr_mac_common.c` | `../nr_mac_common.c.patch` |
| `config_and_ce.annotated.c` | `openair2/GNB_APP/gnb_config.c`, `openair2/GNB_APP/MACRLC_nr_paramdef.h`, `openair2/LAYER2/NR_MAC_COMMON/nr_mac.h` | `../gnb_config.c.patch`, `../nr_mac.h.patch` (`MACRLC_nr_paramdef.h` has **no** patch file — read it in `../as-built/`) |
| `nr_mac_gNB_h.annotated.c` | `openair2/LAYER2/NR_MAC_gNB/nr_mac_gNB.h` | `../nr_mac_gNB.h.patch` |
| `ue_side.annotated.c` | `openair2/LAYER2/NR_MAC_UE/nr_ue_procedures.c`, `.../nr_ue_scheduler.c` | `../nr_ue_procedures.c.patch`, `../nr_ue_scheduler.c.patch` |
| `gNB_scheduler_ulsch.annotated.c` | `openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_ulsch.c` | `../gNB_scheduler_ulsch.c.patch` |
| `gNB_scheduler_dlsch.annotated.c` | `openair2/LAYER2/NR_MAC_gNB/gNB_scheduler_dlsch.c` | `../gNB_scheduler_dlsch.c.patch` |

If an annotation and the real source ever disagree, **the real source wins** — and the
annotation is a bug. All code fragments here were copied byte-for-byte from the fork at the
time of writing; nothing was reformatted, renamed, or tidied.

---

## 6. Two caveats worth repeating

**(a) The shipped design is time-division, not frequency-division.**
What ran in every published 60/30/10 result is `TDM_ROUND_ROBIN`: a weighted round robin
picks **one** slice to own each 0.5 ms slot, and that slice gets the **full bandwidth** for
that slot. It is pure time-domain slicing. Frequency-division machinery does exist in the
tree and is annotated — `FDM_ROUND_ROBIN` pins each slice to its own PRB sub-range in the
downlink, and `pf_ul()` carries per-slice PRB caps in the uplink — but neither is the
shipped configuration. The uplink PRB cap in particular is **dormant by construction**: its
enforcement site is skipped for any UE under hard isolation, which is every multi-bearer UE
in the tested setup. Read the FDM regions as "the alternative design, retained", not as
"how it works".

**(b) The multi-PDSCH FDM experiment never worked and is excluded.**
An earlier research line tried to transmit several slices as separate simultaneous
downlink transport blocks on disjoint frequency ranges, assembled off-thread. It never
functioned, it is off unless an environment variable turns it on, and no result in this
project depends on it. It is **not** documented here as a feature. It appears only where
live code physically branches around it, under an explicit
`[DISABLED - failed experiment]` banner — 2 regions in `gNB_scheduler_dlsch.annotated.c`
and 3 in `nr_mac_gNB_h.annotated.c`. A handful of other regions in those two files exist
solely as its scaffolding (the `post_process_dlsch` → `post_process_dlsch_into()` split,
the HARQ guards, the staging/rollback pair) and are labelled as such. Two `[MODIFIED]`
regions in `ue_side.annotated.c` are its leftovers too. If you are evaluating the slicing
work, skip all of it.
