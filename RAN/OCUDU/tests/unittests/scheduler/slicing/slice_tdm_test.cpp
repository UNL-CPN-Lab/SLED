// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#include "lib/scheduler/slicing/slice_tdm.h"
#include "lib/scheduler/slicing/slice_tdm_scheduler.h"
#include "ocudu/ran/tdd/tdd_ul_dl_config.h"
#include "fmt/format.h"
#include <algorithm>
#include <array>
#include <gtest/gtest.h>
#include <map>
#include <optional>
#include <string>
#include <vector>

using namespace ocudu;

namespace {

// ---------------------------------------------------------------------------------------------------------------------
// Reference model of the UE and gNB side function that the credit-TDM mode reproduces.
//
// This is a straight C-style port of the frame structure helpers (set_tdd_bmap_period, is_ul_slot, is_dl_slot) and of
// nr_ul_slice_index_for_slot() of the reference implementation that the UE runs. It is written independently of the
// production code on purpose: the slot ownership must agree with it for every SFN and slot.
// ---------------------------------------------------------------------------------------------------------------------

enum class ref_slot_type { dl, ul, mixed };

struct ref_slot_bitmap {
  ref_slot_type slot_type    = ref_slot_type::dl;
  int           num_dl_symbols = 0;
  int           num_ul_symbols = 0;
};

struct ref_frame_structure {
  bool                         tdd = true;
  int                          numb_slots_frame  = 0;
  int                          numb_slots_period = 0;
  std::vector<ref_slot_bitmap> bitmap;
};

/// Same layout as set_tdd_bmap_period(): DL slots, then the mixed slot (if it has any DL or UL symbol), then UL slots.
void ref_set_tdd_bmap_period(const tdd_ul_dl_pattern& p, std::vector<ref_slot_bitmap>& bm)
{
  const bool has_mixed_slot = (p.nof_ul_symbols + p.nof_dl_symbols) > 0;
  const int  total_slot     = has_mixed_slot ? p.nof_dl_slots + p.nof_ul_slots + 1 : p.nof_dl_slots + p.nof_ul_slots;
  for (int i = 0; i < total_slot; i++) {
    ref_slot_bitmap b;
    if (i < static_cast<int>(p.nof_dl_slots)) {
      b.slot_type = ref_slot_type::dl;
    } else if (i == static_cast<int>(p.nof_dl_slots) && has_mixed_slot) {
      b.slot_type      = ref_slot_type::mixed;
      b.num_dl_symbols = p.nof_dl_symbols;
      b.num_ul_symbols = p.nof_ul_symbols;
    } else {
      b.slot_type = ref_slot_type::ul;
    }
    bm.push_back(b);
  }
}

ref_frame_structure ref_make_tdd_frame_structure(int mu, const tdd_ul_dl_config_common& cfg)
{
  ref_frame_structure fs;
  fs.tdd              = true;
  fs.numb_slots_frame = 10 << mu;
  ref_set_tdd_bmap_period(cfg.pattern1, fs.bitmap);
  if (cfg.pattern2.has_value()) {
    ref_set_tdd_bmap_period(*cfg.pattern2, fs.bitmap);
  }
  fs.numb_slots_period = static_cast<int>(fs.bitmap.size());
  return fs;
}

ref_frame_structure ref_make_fdd_frame_structure(int mu)
{
  ref_frame_structure fs;
  fs.tdd               = false;
  fs.numb_slots_frame  = 10 << mu;
  fs.numb_slots_period = fs.numb_slots_frame;
  return fs;
}

bool ref_is_ul_slot(int slot, const ref_frame_structure& fs)
{
  if (!fs.tdd) {
    return true;
  }
  const ref_slot_bitmap& b = fs.bitmap[slot % fs.numb_slots_period];
  return (b.slot_type == ref_slot_type::mixed && b.num_ul_symbols) || b.slot_type == ref_slot_type::ul;
}

bool ref_is_dl_slot(int slot, const ref_frame_structure& fs)
{
  if (!fs.tdd) {
    return true;
  }
  const ref_slot_bitmap& b = fs.bitmap[slot % fs.numb_slots_period];
  return (b.slot_type == ref_slot_type::mixed && b.num_dl_symbols) || b.slot_type == ref_slot_type::dl;
}

int ref_gcd(int a, int b)
{
  while (b) {
    int t = a % b;
    a     = b;
    b     = t;
  }
  return a > 0 ? a : 1;
}

/// Port of nr_ul_slice_index_for_slot() (uplink) and of its downlink copy, selected by \c ul.
int ref_slice_index_for_slot(int frame, int slot, const ref_frame_structure& fs, const uint8_t* weights, int num, bool ul)
{
  if (num < 1 || fs.numb_slots_frame <= 0) {
    return -1;
  }

  int rank = -1, k = 0;
  for (int s = 0; s < fs.numb_slots_frame; s++) {
    if (fs.tdd && !(ul ? ref_is_ul_slot(s, fs) : ref_is_dl_slot(s, fs))) {
      continue;
    }
    if (s == slot) {
      rank = k;
    }
    k++;
  }
  if (rank < 0 || k == 0) {
    return -1;
  }

  int w[8];
  int g = 0;
  for (int i = 0; i < num && i < 8; i++) {
    w[i] = weights[i] > 0 ? weights[i] : 1;
    g    = ref_gcd(g > 0 ? g : w[i], w[i]);
  }
  int sumw = 0;
  for (int i = 0; i < num && i < 8; i++) {
    w[i] /= g;
    sumw += w[i];
  }
  if (sumw <= 0) {
    return -1;
  }

  uint32_t pos = ((uint32_t)frame * (uint32_t)k + (uint32_t)rank) % (uint32_t)sumw;
  int      cum = 0;
  for (int i = 0; i < num && i < 8; i++) {
    cum += w[i];
    if ((int)pos < cum) {
      return i;
    }
  }
  return num - 1;
}

// ---------------------------------------------------------------------------------------------------------------------

struct pattern_case {
  std::string                      name;
  subcarrier_spacing               scs;
  std::optional<tdd_ul_dl_config_common> tdd;
};

std::vector<pattern_case> make_pattern_cases()
{
  std::vector<pattern_case> cases;
  // The testbed pattern: 5 DL slots, one special slot (6 DL / 4 UL symbols), 4 UL slots, 5 ms at 30 kHz.
  cases.push_back({"testbed_5D_1S_4U_30kHz",
                   subcarrier_spacing::kHz30,
                   tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {10, 5, 6, 4, 4}, std::nullopt}});
  // DDDSU, 2.5 ms at 30 kHz: three DL slots, a special slot and one UL slot.
  cases.push_back({"DDDSU_30kHz",
                   subcarrier_spacing::kHz30,
                   tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {5, 3, 6, 1, 4}, std::nullopt}});
  // No special slot: 7 DL and 3 UL slots.
  cases.push_back({"7D_3U_no_special_30kHz",
                   subcarrier_spacing::kHz30,
                   tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {10, 7, 0, 3, 0}, std::nullopt}});
  // A special slot that has only UL symbols.
  cases.push_back({"6D_S0D8U_3U_30kHz",
                   subcarrier_spacing::kHz30,
                   tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {10, 6, 0, 3, 8}, std::nullopt}});
  // 15 kHz, 5 ms period: 2 DL, special, 2 UL.
  cases.push_back({"2D_1S_2U_15kHz",
                   subcarrier_spacing::kHz15,
                   tdd_ul_dl_config_common{subcarrier_spacing::kHz15, {5, 2, 6, 2, 4}, std::nullopt}});
  // Two patterns in one period.
  cases.push_back({"two_patterns_30kHz",
                   subcarrier_spacing::kHz30,
                   tdd_ul_dl_config_common{subcarrier_spacing::kHz30,
                                           tdd_ul_dl_pattern{6, 3, 6, 2, 4},
                                           tdd_ul_dl_pattern{4, 2, 0, 2, 0}}});
  // FDD: every slot carries both directions.
  cases.push_back({"fdd_30kHz", subcarrier_spacing::kHz30, std::nullopt});
  return cases;
}

std::vector<std::vector<uint8_t>> weight_sets()
{
  return {{60, 30, 10}, {1, 1}, {1, 1, 1}, {5, 3, 2}, {2, 1}, {255, 1}, {100, 100, 100}, {7}, {3, 0, 5}, {10, 20, 30, 40}};
}

/// FNV-1a hashes of the owner sequences (every SFN 0..1023 and every slot of the frame; one byte per slot, owner + 1)
/// printed by a program that compiles the VERBATIM functions of the reference implementation (nr_ul_slice_index_for_slot,
/// is_ul_slot, is_dl_slot, is_mixed_slot, get_slot_idx_in_period, the bitmap loop of set_tdd_bmap_period, and the DL copy
/// ns_dl_index_for_slot of the single-slice patch), for the patterns of make_pattern_cases() and the weight sets of
/// weight_sets(). They pin the production function to the reference code itself, not to a port of it.
const std::map<std::string, uint64_t>& reference_owner_hashes()
{
  static const std::map<std::string, uint64_t> table = {
    {"testbed_5D_1S_4U_30kHz UL w0", 0x1601e2adcb887383ULL},
    {"testbed_5D_1S_4U_30kHz DL w0", 0xaed194d8197c46b9ULL},
    {"testbed_5D_1S_4U_30kHz UL w1", 0x65cfef0ab469f383ULL},
    {"testbed_5D_1S_4U_30kHz DL w1", 0xed32249786ddd383ULL},
    {"testbed_5D_1S_4U_30kHz UL w2", 0x71ece1469011bcb2ULL},
    {"testbed_5D_1S_4U_30kHz DL w2", 0x678d5912396d0383ULL},
    {"testbed_5D_1S_4U_30kHz UL w3", 0x8fd077a7701abb83ULL},
    {"testbed_5D_1S_4U_30kHz DL w3", 0xbb2611e03c0883acULL},
    {"testbed_5D_1S_4U_30kHz UL w4", 0xca15653c46236188ULL},
    {"testbed_5D_1S_4U_30kHz DL w4", 0x2c02a0f55c156383ULL},
    {"testbed_5D_1S_4U_30kHz UL w5", 0x05cd8bab351db523ULL},
    {"testbed_5D_1S_4U_30kHz DL w5", 0x927b51de7680a383ULL},
    {"testbed_5D_1S_4U_30kHz UL w6", 0x71ece1469011bcb2ULL},
    {"testbed_5D_1S_4U_30kHz DL w6", 0x678d5912396d0383ULL},
    {"testbed_5D_1S_4U_30kHz UL w7", 0xe9894f603923e383ULL},
    {"testbed_5D_1S_4U_30kHz DL w7", 0xbbc81895347e7383ULL},
    {"testbed_5D_1S_4U_30kHz UL w8", 0x7e182f7892974eb7ULL},
    {"testbed_5D_1S_4U_30kHz DL w8", 0x192952afa8dfcea0ULL},
    {"testbed_5D_1S_4U_30kHz UL w9", 0x403e3bc6eb5df383ULL},
    {"testbed_5D_1S_4U_30kHz DL w9", 0x39772d44bc1f6271ULL},
    {"DDDSU_30kHz UL w0", 0x482cb19079c47694ULL},
    {"DDDSU_30kHz DL w0", 0x35f20fd4acb96ca3ULL},
    {"DDDSU_30kHz UL w1", 0x211d3302c1827383ULL},
    {"DDDSU_30kHz DL w1", 0x274ccd94457f8383ULL},
    {"DDDSU_30kHz UL w2", 0xc40e91d738658aacULL},
    {"DDDSU_30kHz DL w2", 0x16002aa25ff84da6ULL},
    {"DDDSU_30kHz UL w3", 0x5a9ef6ae278068a0ULL},
    {"DDDSU_30kHz DL w3", 0x2b5693c8b8781203ULL},
    {"DDDSU_30kHz UL w4", 0x7ee2131cfcc20dcbULL},
    {"DDDSU_30kHz DL w4", 0x8df8273d33e91ed0ULL},
    {"DDDSU_30kHz UL w5", 0x938517279558a383ULL},
    {"DDDSU_30kHz DL w5", 0x1c569e32ef3be383ULL},
    {"DDDSU_30kHz UL w6", 0xc40e91d738658aacULL},
    {"DDDSU_30kHz DL w6", 0x16002aa25ff84da6ULL},
    {"DDDSU_30kHz UL w7", 0xce90b9becb6b0383ULL},
    {"DDDSU_30kHz DL w7", 0xd0c0f026b0d44383ULL},
    {"DDDSU_30kHz UL w8", 0xb390a53a3f8c8527ULL},
    {"DDDSU_30kHz DL w8", 0xe6ea615ecf53c242ULL},
    {"DDDSU_30kHz UL w9", 0x8b9dc66336f57230ULL},
    {"DDDSU_30kHz DL w9", 0x1d119d5762ce4ed1ULL},
    {"7D_3U_no_special_30kHz UL w0", 0xebf2fc5ccb4f7ffbULL},
    {"7D_3U_no_special_30kHz DL w0", 0xbd2e99b3b209eeeaULL},
    {"7D_3U_no_special_30kHz UL w1", 0x4f03c1dac8cef383ULL},
    {"7D_3U_no_special_30kHz DL w1", 0x90e0740bec1c4383ULL},
    {"7D_3U_no_special_30kHz UL w2", 0xed11655fa3f5e383ULL},
    {"7D_3U_no_special_30kHz DL w2", 0xe94873bd7cd24c40ULL},
    {"7D_3U_no_special_30kHz UL w3", 0xd5b7e64e958ee3dbULL},
    {"7D_3U_no_special_30kHz DL w3", 0x790241f213ed9125ULL},
    {"7D_3U_no_special_30kHz UL w4", 0xfc58a3326cae8383ULL},
    {"7D_3U_no_special_30kHz DL w4", 0xde35ee141e877633ULL},
    {"7D_3U_no_special_30kHz UL w5", 0x1c06538c6f1762a3ULL},
    {"7D_3U_no_special_30kHz DL w5", 0xa7baec0dd23d0b83ULL},
    {"7D_3U_no_special_30kHz UL w6", 0xed11655fa3f5e383ULL},
    {"7D_3U_no_special_30kHz DL w6", 0xe94873bd7cd24c40ULL},
    {"7D_3U_no_special_30kHz UL w7", 0xf9047fcda1862383ULL},
    {"7D_3U_no_special_30kHz DL w7", 0x33bcc1c2d6586383ULL},
    {"7D_3U_no_special_30kHz UL w8", 0x94f4dc35d28aebeaULL},
    {"7D_3U_no_special_30kHz DL w8", 0xd19f9b2df5fa1e6aULL},
    {"7D_3U_no_special_30kHz UL w9", 0x79020fd6ceffa7dfULL},
    {"7D_3U_no_special_30kHz DL w9", 0xa1b46cc09fb54b9dULL},
    {"6D_S0D8U_3U_30kHz UL w0", 0x87b080b29857c08cULL},
    {"6D_S0D8U_3U_30kHz DL w0", 0xaed194d8197c46b9ULL},
    {"6D_S0D8U_3U_30kHz UL w1", 0x85f9036188202383ULL},
    {"6D_S0D8U_3U_30kHz DL w1", 0xed32249786ddd383ULL},
    {"6D_S0D8U_3U_30kHz UL w2", 0x8918882ceda81994ULL},
    {"6D_S0D8U_3U_30kHz DL w2", 0x678d5912396d0383ULL},
    {"6D_S0D8U_3U_30kHz UL w3", 0x67006df46654e928ULL},
    {"6D_S0D8U_3U_30kHz DL w3", 0xbb2611e03c0883acULL},
    {"6D_S0D8U_3U_30kHz UL w4", 0xaa8891c8432fe2e9ULL},
    {"6D_S0D8U_3U_30kHz DL w4", 0x2c02a0f55c156383ULL},
    {"6D_S0D8U_3U_30kHz UL w5", 0xe0429da23138a383ULL},
    {"6D_S0D8U_3U_30kHz DL w5", 0x927b51de7680a383ULL},
    {"6D_S0D8U_3U_30kHz UL w6", 0x8918882ceda81994ULL},
    {"6D_S0D8U_3U_30kHz DL w6", 0x678d5912396d0383ULL},
    {"6D_S0D8U_3U_30kHz UL w7", 0xe06cea47e1a56383ULL},
    {"6D_S0D8U_3U_30kHz DL w7", 0xbbc81895347e7383ULL},
    {"6D_S0D8U_3U_30kHz UL w8", 0xeeeef52a9e7b8405ULL},
    {"6D_S0D8U_3U_30kHz DL w8", 0x192952afa8dfcea0ULL},
    {"6D_S0D8U_3U_30kHz UL w9", 0x191cafdf24e7cd66ULL},
    {"6D_S0D8U_3U_30kHz DL w9", 0x39772d44bc1f6271ULL},
    {"2D_1S_2U_15kHz UL w0", 0x57983951911e2707ULL},
    {"2D_1S_2U_15kHz DL w0", 0x2c79cef1b6a6bfa7ULL},
    {"2D_1S_2U_15kHz UL w1", 0x54be657b24282b83ULL},
    {"2D_1S_2U_15kHz DL w1", 0xf4504d102e336b83ULL},
    {"2D_1S_2U_15kHz UL w2", 0x76eafab9d5618383ULL},
    {"2D_1S_2U_15kHz DL w2", 0x01582db3196a8383ULL},
    {"2D_1S_2U_15kHz UL w3", 0x7f10fb2f36199107ULL},
    {"2D_1S_2U_15kHz DL w3", 0x80afaeb2e5e8b9a7ULL},
    {"2D_1S_2U_15kHz UL w4", 0x12863ddb15edb383ULL},
    {"2D_1S_2U_15kHz DL w4", 0x8b1eeb5b1e6e3383ULL},
    {"2D_1S_2U_15kHz UL w5", 0x4a78e6e12c0e5383ULL},
    {"2D_1S_2U_15kHz DL w5", 0xdea88f34d787d383ULL},
    {"2D_1S_2U_15kHz UL w6", 0x76eafab9d5618383ULL},
    {"2D_1S_2U_15kHz DL w6", 0x01582db3196a8383ULL},
    {"2D_1S_2U_15kHz UL w7", 0x2fb38712f8bd5b83ULL},
    {"2D_1S_2U_15kHz DL w7", 0xa6abf90be3a81b83ULL},
    {"2D_1S_2U_15kHz UL w8", 0xbc1817127dbe5120ULL},
    {"2D_1S_2U_15kHz DL w8", 0xb12933e9f5d3a8a8ULL},
    {"2D_1S_2U_15kHz UL w9", 0x11f59ee1339dc113ULL},
    {"2D_1S_2U_15kHz DL w9", 0x47217d0916c70f93ULL},
    {"two_patterns_30kHz UL w0", 0x2b75022f6d5cb383ULL},
    {"two_patterns_30kHz DL w0", 0x7e7ef480687de941ULL},
    {"two_patterns_30kHz UL w1", 0x105d1ddf9e843383ULL},
    {"two_patterns_30kHz DL w1", 0x263a7f3440f05383ULL},
    {"two_patterns_30kHz UL w2", 0x27d99e540a278042ULL},
    {"two_patterns_30kHz DL w2", 0x55f230a73acb4383ULL},
    {"two_patterns_30kHz UL w3", 0x8ad7eab593a93b83ULL},
    {"two_patterns_30kHz DL w3", 0xb2866bf872bf020cULL},
    {"two_patterns_30kHz UL w4", 0xd5850f2d45d102e8ULL},
    {"two_patterns_30kHz DL w4", 0x7df074f512d2a383ULL},
    {"two_patterns_30kHz UL w5", 0xf6f0e7a1b90a23a3ULL},
    {"two_patterns_30kHz DL w5", 0x2e89cf636849a383ULL},
    {"two_patterns_30kHz UL w6", 0x27d99e540a278042ULL},
    {"two_patterns_30kHz DL w6", 0x55f230a73acb4383ULL},
    {"two_patterns_30kHz UL w7", 0xc8418f0b0c32e383ULL},
    {"two_patterns_30kHz DL w7", 0xa65734b8f71ff383ULL},
    {"two_patterns_30kHz UL w8", 0x0b4fb92845f1c92fULL},
    {"two_patterns_30kHz DL w8", 0xe6d881be4017ece0ULL},
    {"two_patterns_30kHz UL w9", 0xafa7646622f8b383ULL},
    {"two_patterns_30kHz DL w9", 0xedf120a6b5ff5889ULL},
    {"fdd_30kHz UL w0", 0xdbcc92511534c383ULL},
    {"fdd_30kHz DL w0", 0xdbcc92511534c383ULL},
    {"fdd_30kHz UL w1", 0xf484a1e19ba07383ULL},
    {"fdd_30kHz DL w1", 0xf484a1e19ba07383ULL},
    {"fdd_30kHz UL w2", 0xc528365b5ff1a97cULL},
    {"fdd_30kHz DL w2", 0xc528365b5ff1a97cULL},
    {"fdd_30kHz UL w3", 0x256e3c41376f4383ULL},
    {"fdd_30kHz DL w3", 0x256e3c41376f4383ULL},
    {"fdd_30kHz UL w4", 0x83aa5d9df59de721ULL},
    {"fdd_30kHz DL w4", 0x83aa5d9df59de721ULL},
    {"fdd_30kHz UL w5", 0x73228b1d8e58a383ULL},
    {"fdd_30kHz DL w5", 0x73228b1d8e58a383ULL},
    {"fdd_30kHz UL w6", 0xc528365b5ff1a97cULL},
    {"fdd_30kHz DL w6", 0xc528365b5ff1a97cULL},
    {"fdd_30kHz UL w7", 0x22ef048b58331383ULL},
    {"fdd_30kHz DL w7", 0x22ef048b58331383ULL},
    {"fdd_30kHz UL w8", 0xd59c600f17b1d72fULL},
    {"fdd_30kHz DL w8", 0xd59c600f17b1d72fULL},
    {"fdd_30kHz UL w9", 0xa1504faf2de7e383ULL},
    {"fdd_30kHz DL w9", 0xa1504faf2de7e383ULL},
  };
  return table;
}

uint64_t fnv1a_owner_hash(const std::vector<uint8_t>& table, const std::vector<uint8_t>& w)
{
  uint64_t h = 1469598103934665603ULL;
  for (unsigned sfn = 0; sfn != 1024; ++sfn) {
    for (unsigned slot = 0; slot != table.size(); ++slot) {
      const int owner = slice_tdm::slot_owner_index(sfn, slot, table, w);
      h ^= static_cast<uint64_t>(static_cast<uint8_t>(owner + 1));
      h *= 1099511628211ULL;
    }
  }
  return h;
}

} // namespace

TEST(slice_tdm_slot_owner_test, matches_the_verbatim_reference_functions_by_hash)
{
  unsigned nof_checked = 0;
  for (const pattern_case& pc : make_pattern_cases()) {
    const auto sets = weight_sets();
    for (unsigned w = 0; w != sets.size(); ++w) {
      for (bool ul : {true, false}) {
        const std::string key = fmt::format("{} {} w{}", pc.name, ul ? "UL" : "DL", w);
        ASSERT_EQ(reference_owner_hashes().count(key), 1U) << key;
        const std::vector<uint8_t> table = slice_tdm::make_frame_slot_table(pc.tdd, pc.scs, ul);
        ASSERT_EQ(fnv1a_owner_hash(table, sets[w]), reference_owner_hashes().at(key)) << key;
        ++nof_checked;
      }
    }
  }
  ASSERT_EQ(nof_checked, reference_owner_hashes().size());
}

/// The slot ownership of the production code must be identical to the reference function, for every SFN and slot, for
/// the testbed TDD pattern and for several other patterns, in uplink and downlink, for several weight sets.
TEST(slice_tdm_slot_owner_test, matches_the_reference_function_for_all_sfns_and_slots)
{
  for (const pattern_case& pc : make_pattern_cases()) {
    const int                 mu = to_numerology_value(pc.scs);
    const ref_frame_structure fs = pc.tdd.has_value() ? ref_make_tdd_frame_structure(mu, *pc.tdd)
                                                      : ref_make_fdd_frame_structure(mu);
    for (bool ul : {true, false}) {
      const std::vector<uint8_t> table = slice_tdm::make_frame_slot_table(pc.tdd, pc.scs, ul);
      ASSERT_EQ(table.size(), static_cast<size_t>(fs.numb_slots_frame)) << pc.name;
      for (int s = 0; s != fs.numb_slots_frame; ++s) {
        ASSERT_EQ(table[s] != 0, ul ? ref_is_ul_slot(s, fs) : ref_is_dl_slot(s, fs))
            << pc.name << (ul ? " UL" : " DL") << " slot " << s;
      }

      for (const std::vector<uint8_t>& w : weight_sets()) {
        for (unsigned sfn = 0; sfn != 1024; ++sfn) {
          for (int slot = 0; slot != fs.numb_slots_frame; ++slot) {
            const int expected = ref_slice_index_for_slot(sfn, slot, fs, w.data(), w.size(), ul);
            const int actual   = slice_tdm::slot_owner_index(sfn, slot, table, w);
            ASSERT_EQ(actual, expected) << pc.name << (ul ? " UL" : " DL") << " sfn=" << sfn << " slot=" << slot
                                        << " nof_weights=" << w.size() << " w0=" << int(w[0]);
          }
        }
      }
    }
  }
}

/// Golden table for the testbed pattern with the 60/30/10 policy. The UL-capable slots of a frame are the special slot
/// (5) and the UL slots (6-9), twice per frame, so 10 per frame, and the cycle of the reduced weights 6/3/1 is 10 long:
/// every frame is the same and the owner follows the rank of the slot. The special slot counts as UL-capable because the
/// UE counts it too.
TEST(slice_tdm_slot_owner_test, testbed_pattern_60_30_10_uplink_golden_table)
{
  const std::optional<tdd_ul_dl_config_common> tdd = tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {10, 5, 6, 4, 4}, std::nullopt};
  const std::vector<uint8_t> ul = slice_tdm::make_frame_slot_table(tdd, subcarrier_spacing::kHz30, true);
  const std::vector<uint8_t> w  = {60, 30, 10};

  // Slots of a 20-slot frame: 0-4 DL, 5 special, 6-9 UL, 10-14 DL, 15 special, 16-19 UL.
  const std::vector<int> expected_owner = {-1, -1, -1, -1, -1, 0, 0, 0, 0, 0, -1, -1, -1, -1, -1, 0, 1, 1, 1, 2};
  for (unsigned sfn : {0U, 1U, 2U, 3U, 511U, 1023U}) {
    for (unsigned slot = 0; slot != 20; ++slot) {
      ASSERT_EQ(slice_tdm::slot_owner_index(sfn, slot, ul, w), expected_owner[slot]) << "sfn=" << sfn << " slot=" << slot;
    }
  }

  // 1/1: the ten UL-capable slots alternate between the two slices.
  const std::vector<uint8_t> w11 = {1, 1};
  const std::vector<int>     expected_11 = {-1, -1, -1, -1, -1, 0, 1, 0, 1, 0, -1, -1, -1, -1, -1, 1, 0, 1, 0, 1};
  for (unsigned sfn : {0U, 1U, 1023U}) {
    for (unsigned slot = 0; slot != 20; ++slot) {
      ASSERT_EQ(slice_tdm::slot_owner_index(sfn, slot, ul, w11), expected_11[slot]) << "sfn=" << sfn << " slot=" << slot;
    }
  }
}

/// Downlink ranking used for the cell-wide map of single-slice UEs: the testbed has 12 DL-capable slots per frame (the
/// special slot has DL symbols), so with 6/3/1 the cycle of 10 slides by 2 at every frame.
TEST(slice_tdm_slot_owner_test, testbed_pattern_60_30_10_downlink_cycle_slides_by_frame)
{
  const std::optional<tdd_ul_dl_config_common> tdd = tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {10, 5, 6, 4, 4}, std::nullopt};
  const std::vector<uint8_t> dl = slice_tdm::make_frame_slot_table(tdd, subcarrier_spacing::kHz30, false);
  const std::vector<uint8_t> w  = {60, 30, 10};
  ASSERT_EQ(std::count(dl.begin(), dl.end(), 1), 12);

  // Frame 0: ranks 0..11 map to positions 0..9, 0, 1 -> slices 0 x6, 1 x3, 2 x1, then 0, 0.
  // The DL-capable slots of frame 0 are 0-5 (ranks 0-5) and 10-15 (ranks 6-11).
  const int expected_rank_owner_f0[12] = {0, 0, 0, 0, 0, 0, 1, 1, 1, 2, 0, 0};
  unsigned  rank                       = 0;
  for (unsigned slot = 0; slot != 20; ++slot) {
    const int owner = slice_tdm::slot_owner_index(0, slot, dl, w);
    if (dl[slot] == 0) {
      ASSERT_EQ(owner, -1) << "slot " << slot;
    } else {
      ASSERT_EQ(owner, expected_rank_owner_f0[rank]) << "slot " << slot;
      ++rank;
    }
  }

  // Frame 1 starts at position 12 % 10 = 2.
  const int expected_rank_owner_f1[12] = {0, 0, 0, 0, 1, 1, 1, 2, 0, 0, 0, 0};
  rank                                 = 0;
  for (unsigned slot = 0; slot != 20; ++slot) {
    if (dl[slot] == 0) {
      continue;
    }
    ASSERT_EQ(slice_tdm::slot_owner_index(1, slot, dl, w), expected_rank_owner_f1[rank]) << "slot " << slot;
    ++rank;
  }
}

/// Over a long window the number of UL slots owned by each slice follows the weights, for any TDD pattern.
TEST(slice_tdm_slot_owner_test, shares_follow_the_weights)
{
  for (const pattern_case& pc : make_pattern_cases()) {
    const std::vector<uint8_t> ul = slice_tdm::make_frame_slot_table(pc.tdd, pc.scs, true);
    const std::vector<uint8_t> w  = {60, 30, 10};
    std::array<unsigned, 3>    counts{};
    unsigned                   total = 0;
    for (unsigned sfn = 0; sfn != 1000; ++sfn) {
      for (unsigned slot = 0; slot != ul.size(); ++slot) {
        const int owner = slice_tdm::slot_owner_index(sfn, slot, ul, w);
        if (owner >= 0) {
          ++counts[owner];
          ++total;
        }
      }
    }
    ASSERT_GT(total, 0U) << pc.name;
    EXPECT_NEAR(static_cast<double>(counts[0]) / total, 0.6, 0.02) << pc.name;
    EXPECT_NEAR(static_cast<double>(counts[1]) / total, 0.3, 0.02) << pc.name;
    EXPECT_NEAR(static_cast<double>(counts[2]) / total, 0.1, 0.02) << pc.name;
  }
}

TEST(slice_tdm_slot_owner_test, weights_are_reduced_by_their_gcd_and_degenerate_inputs_are_rejected)
{
  const std::optional<tdd_ul_dl_config_common> tdd = tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {10, 5, 6, 4, 4}, std::nullopt};
  const std::vector<uint8_t> ul = slice_tdm::make_frame_slot_table(tdd, subcarrier_spacing::kHz30, true);

  // 60/30/10 and 6/3/1 give the same owners.
  for (unsigned sfn = 0; sfn != 50; ++sfn) {
    for (unsigned slot = 0; slot != 20; ++slot) {
      ASSERT_EQ(slice_tdm::slot_owner_index(sfn, slot, ul, std::vector<uint8_t>{60, 30, 10}),
                slice_tdm::slot_owner_index(sfn, slot, ul, std::vector<uint8_t>{6, 3, 1}));
    }
  }
  // A DL slot and a table without capable slots have no owner; neither does an empty weight list.
  ASSERT_EQ(slice_tdm::slot_owner_index(0, 0, ul, std::vector<uint8_t>{1, 1}), -1);
  ASSERT_EQ(slice_tdm::slot_owner_index(0, 6, std::vector<uint8_t>(20, 0), std::vector<uint8_t>{1, 1}), -1);
  ASSERT_EQ(slice_tdm::slot_owner_index(0, 6, ul, std::vector<uint8_t>{}), -1);
  // A single slice owns every capable slot.
  ASSERT_EQ(slice_tdm::slot_owner_index(7, 9, ul, std::vector<uint8_t>{42}), 0);

  ASSERT_EQ(slice_tdm::gcd(60, 30), 30U);
  ASSERT_EQ(slice_tdm::gcd(0, 0), 1U);
  ASSERT_EQ(slice_tdm::to_weight(0), 1);
  ASSERT_EQ(slice_tdm::to_weight(60), 60);
  ASSERT_EQ(slice_tdm::to_weight(1000), 255);
}

TEST(slice_tdm_slot_owner_test, frame_slot_tables_of_the_testbed_pattern)
{
  const std::optional<tdd_ul_dl_config_common> tdd = tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {10, 5, 6, 4, 4}, std::nullopt};
  const std::vector<uint8_t> ul = slice_tdm::make_frame_slot_table(tdd, subcarrier_spacing::kHz30, true);
  const std::vector<uint8_t> dl = slice_tdm::make_frame_slot_table(tdd, subcarrier_spacing::kHz30, false);
  ASSERT_EQ(ul.size(), 20U);
  ASSERT_EQ(dl.size(), 20U);
  const std::vector<uint8_t> expected_ul = {0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 1, 1, 1, 1, 1};
  const std::vector<uint8_t> expected_dl = {1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0};
  ASSERT_EQ(ul, expected_ul);
  ASSERT_EQ(dl, expected_dl);

  // 15 kHz FDD frame has 10 slots.
  ASSERT_EQ(slice_tdm::make_frame_slot_table(std::nullopt, subcarrier_spacing::kHz15, true), std::vector<uint8_t>(10, 1));
}

TEST(slice_tdm_hint_id_test, slice_hint_ids_are_one_based_in_configuration_order)
{
  // RAN slice 0 is the SRB slice and RAN slice 1 the default DRB slice; the configured slices start at 2.
  ASSERT_FALSE(slice_tdm_scheduler::is_tdm_slice(SRB_RAN_SLICE_ID));
  ASSERT_FALSE(slice_tdm_scheduler::is_tdm_slice(DEFAULT_DRB_RAN_SLICE_ID));
  ASSERT_TRUE(slice_tdm_scheduler::is_tdm_slice(ran_slice_id_t{2}));
  ASSERT_EQ(slice_tdm_scheduler::to_hint_slice_id(ran_slice_id_t{2}), 1);
  ASSERT_EQ(slice_tdm_scheduler::to_hint_slice_id(ran_slice_id_t{3}), 2);
  ASSERT_EQ(slice_tdm_scheduler::to_hint_slice_id(ran_slice_id_t{4}), 3);
}
