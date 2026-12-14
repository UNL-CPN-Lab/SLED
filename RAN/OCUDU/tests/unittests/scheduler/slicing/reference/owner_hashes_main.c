/* SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
 * SPDX-License-Identifier: BSD-3-Clause-Open-MPI
 *
 * Prints, for several TDD/FDD patterns and weight sets, an FNV-1a hash of the slot-owner sequence of the REFERENCE
 * implementation (every SFN 0..1023 and every slot of the frame, uplink and downlink). run_owner_hashes.sh extracts the
 * reference functions (nr_ul_slice_index_for_slot, ul_slice_gcd, is_ul_slot, is_dl_slot, is_mixed_slot,
 * get_slot_idx_in_period and the DL copy ns_dl_index_for_slot of the single-slice patch) verbatim from the reference source
 * tree into verbatim_*.inc files next to this file's copy and compiles them with it, so nothing of the reference is stored
 * in this repository. The type declarations below only give the extracted functions the types they use; the frame structure
 * is filled with the bitmap loop of the reference's set_tdd_bmap_period().
 *
 * The patterns and the weight sets must stay in step with make_pattern_cases() and weight_sets() of slice_tdm_test.cpp. */
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef uint32_t slot_t;
typedef enum { FDD = 0, TDD = 1 } frame_type_t;
#define MAX_NUM_SLOTS_ALLOWED 80
enum slot_type { TDD_NR_DOWNLINK_SLOT, TDD_NR_UPLINK_SLOT, TDD_NR_MIXED_SLOT };
typedef struct tdd_bitmap {
  enum slot_type slot_type;
  uint8_t        num_dl_symbols;
  uint8_t        num_ul_symbols;
} tdd_bitmap_t;
typedef struct tdd_period_config_s {
  tdd_bitmap_t tdd_slot_bitmap[MAX_NUM_SLOTS_ALLOWED];
  uint8_t      num_dl_slots;
  uint8_t      num_ul_slots;
} tdd_period_config_t;
typedef struct frame_structure_s {
  tdd_period_config_t period_cfg;
  int8_t              numb_slots_frame;
  int8_t              numb_slots_period;
  int8_t              numb_period_frame;
  frame_type_t        frame_type;
} frame_structure_t;

bool is_mixed_slot(const slot_t slot, const frame_structure_t* fs);
int  get_slot_idx_in_period(const int slot, const frame_structure_t* fs);

#include "verbatim_idx.inc"
#include "verbatim_tdd.inc"
#include "verbatim_gcd.inc"
#include "verbatim_ul.inc"
#include "verbatim_ns_dl.inc"

/* Bitmap loop of set_tdd_bmap_period(): DL slots, then the mixed slot (if it has any DL or UL symbol), then UL slots. */
static int fill_period(tdd_period_config_t* pc,
                       int                  n_dl_slot,
                       int                  n_dl_symbols,
                       int                  n_ul_slot,
                       int                  n_ul_symbols,
                       int                  curr_total_slot)
{
  const bool has_mixed_slot = (n_ul_symbols + n_dl_symbols) > 0;
  int        total_slot     = has_mixed_slot ? n_dl_slot + n_ul_slot + 1 : n_dl_slot + n_ul_slot;
  for (int i = 0; i < total_slot; i++) {
    tdd_bitmap_t* bitmap = &pc->tdd_slot_bitmap[i + curr_total_slot];
    if (i < n_dl_slot) {
      bitmap->slot_type = TDD_NR_DOWNLINK_SLOT;
    } else if ((i == n_dl_slot) && has_mixed_slot) {
      bitmap->slot_type      = TDD_NR_MIXED_SLOT;
      bitmap->num_dl_symbols = n_dl_symbols;
      bitmap->num_ul_symbols = n_ul_symbols;
    } else if (n_ul_slot) {
      bitmap->slot_type = TDD_NR_UPLINK_SLOT;
    }
  }
  return total_slot;
}

typedef struct {
  const char* name;
  int         mu;
  int         fdd;
  int         p1[5]; /* period slots, DL slots, DL symbols, UL slots, UL symbols */
  int         has_p2;
  int         p2[5];
} pat_t;

static const pat_t pats[] = {
    {"testbed_5D_1S_4U_30kHz", 1, 0, {10, 5, 6, 4, 4}, 0, {0}},
    {"DDDSU_30kHz", 1, 0, {5, 3, 6, 1, 4}, 0, {0}},
    {"7D_3U_no_special_30kHz", 1, 0, {10, 7, 0, 3, 0}, 0, {0}},
    {"6D_S0D8U_3U_30kHz", 1, 0, {10, 6, 0, 3, 8}, 0, {0}},
    {"2D_1S_2U_15kHz", 0, 0, {5, 2, 6, 2, 4}, 0, {0}},
    {"two_patterns_30kHz", 1, 0, {6, 3, 6, 2, 4}, 1, {4, 2, 0, 2, 0}},
    {"fdd_30kHz", 1, 1, {0}, 0, {0}},
};
#define NPAT ((int)(sizeof(pats) / sizeof(pats[0])))

static const uint8_t wsets[][4] = {{60, 30, 10, 0},
                                   {1, 1, 0, 0},
                                   {1, 1, 1, 0},
                                   {5, 3, 2, 0},
                                   {2, 1, 0, 0},
                                   {255, 1, 0, 0},
                                   {100, 100, 100, 0},
                                   {7, 0, 0, 0},
                                   {3, 0, 5, 0},
                                   {10, 20, 30, 40}};
static const int     wn[]     = {3, 2, 3, 3, 2, 2, 3, 1, 3, 4};
#define NW ((int)(sizeof(wn) / sizeof(wn[0])))

int main(void)
{
  for (int p = 0; p < NPAT; p++) {
    frame_structure_t fs;
    memset(&fs, 0, sizeof(fs));
    fs.numb_slots_frame = 10 << pats[p].mu;
    if (pats[p].fdd) {
      fs.frame_type        = FDD;
      fs.numb_slots_period = fs.numb_slots_frame;
    } else {
      fs.frame_type = TDD;
      int n1        = fill_period(&fs.period_cfg, pats[p].p1[1], pats[p].p1[2], pats[p].p1[3], pats[p].p1[4], 0);
      int n2        = 0;
      if (pats[p].has_p2) {
        n2 = fill_period(&fs.period_cfg, pats[p].p2[1], pats[p].p2[2], pats[p].p2[3], pats[p].p2[4], n1);
      }
      fs.numb_slots_period = n1 + n2;
    }
    for (int w = 0; w < NW; w++) {
      for (int dir = 0; dir < 2; dir++) {
        uint64_t h = 1469598103934665603ULL;
        for (int sfn = 0; sfn < 1024; sfn++) {
          for (int slot = 0; slot < fs.numb_slots_frame; slot++) {
            int o = dir == 0 ? nr_ul_slice_index_for_slot(sfn, slot, &fs, wsets[w], wn[w])
                             : ns_dl_index_for_slot(sfn, slot, &fs, wsets[w], wn[w]);
            h ^= (uint64_t)(uint8_t)(o + 1);
            h *= 1099511628211ULL;
          }
        }
        printf("%s %s w%d 0x%016llxULL\n", pats[p].name, dir == 0 ? "UL" : "DL", w, (unsigned long long)h);
      }
    }
  }
  return 0;
}
