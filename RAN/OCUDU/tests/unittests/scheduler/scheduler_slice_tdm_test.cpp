// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

/// \file
/// Tests of the credit-TDM network slicing mode through the whole MAC scheduler, with the testbed TDD pattern (5 DL
/// slots, one special slot with 6 DL and 4 UL symbols, 4 UL slots, 30 kHz SCS) and three slices with the weights
/// 60/30/10.

#include "lib/scheduler/slicing/slice_tdm.h"
#include "tests/test_doubles/scheduler/cell_config_builder_profiles.h"
#include "tests/test_doubles/scheduler/scheduler_config_helper.h"
#include "tests/unittests/scheduler/test_utils/scheduler_test_simulator.h"
#include "ocudu/ran/du_types.h"
#include "ocudu/scheduler/scheduler_feedback_handler.h"
#include <algorithm>
#include <array>
#include <gtest/gtest.h>
#include <map>
#include <set>

using namespace ocudu;

namespace {

s_nssai_t make_nssai(unsigned sst, unsigned sd)
{
  return s_nssai_t{slice_service_type{(uint8_t)sst}, slice_differentiator::create(sd).value()};
}

rrm_policy_member make_policy_member(unsigned sst, unsigned sd)
{
  return rrm_policy_member{plmn_identity::test_value(), make_nssai(sst, sd)};
}

/// One data bearer of a UE: its LCID, slice and logical channel group.
struct test_bearer {
  lcid_t    lcid;
  s_nssai_t nssai;
  unsigned  lcg;
};

/// The three slices of the testbed, in configuration order: sd 1 (60), sd 8 (30) and sd 3 (10).
constexpr std::array<unsigned, 3> slice_sds{1, 8, 3};
constexpr std::array<unsigned, 3> slice_weights{60, 30, 10};

class slice_tdm_test_bench : public scheduler_test_simulator
{
protected:
  static scheduler_expert_config make_expert_cfg(bool tdm, bool ul_work_conserving, bool dl_fixed_debit)
  {
    scheduler_expert_config cfg           = config_helpers::make_default_scheduler_expert_config();
    cfg.ue.slice_tdm.enabled              = tdm;
    cfg.ue.slice_tdm.ul_work_conserving   = ul_work_conserving;
    cfg.ue.slice_tdm.dl_fixed_credit_debit = dl_fixed_debit;
    cfg.ue.slice_tdm.hint_period          = std::chrono::milliseconds{10};
    return cfg;
  }

  explicit slice_tdm_test_bench(bool tdm, bool ul_work_conserving = false, bool dl_fixed_debit = false) :
    scheduler_test_simulator(make_expert_cfg(tdm, ul_work_conserving, dl_fixed_debit), 4, subcarrier_spacing::kHz30)
  {
    auto_uci = true;
    auto_crc = true;

    cell_config_builder_params params = cell_config_builder_profiles::create(duplex_mode::TDD);
    // The testbed pattern: 5 DL slots, one special slot (6 DL and 4 UL symbols), 4 UL slots.
    params.tdd_ul_dl_cfg_common = tdd_ul_dl_config_common{subcarrier_spacing::kHz30, {10, 5, 6, 4, 4}, std::nullopt};

    auto cell_req = sched_config_helper::make_default_sched_cell_configuration_request(params);
    for (unsigned i = 0; i != slice_sds.size(); ++i) {
      slice_rrm_policy_config slice;
      slice.rrc_member = make_policy_member(1, slice_sds[i]);
      slice.rbs        = rrm_policy_ratio_rb_limits{0, MAX_NOF_PRBS};
      slice.tdm_weight = slice_weights[i];
      cell_req.rrm_policy_members.push_back(slice);
    }
    this->add_cell(cell_req);

    ul_table = slice_tdm::make_frame_slot_table(cell_cfg().params.tdd_cfg, subcarrier_spacing::kHz30, true);
    dl_table = slice_tdm::make_frame_slot_table(cell_cfg().params.tdd_cfg, subcarrier_spacing::kHz30, false);
  }

  rnti_t add_ue_with_bearers(unsigned ue_idx, const std::vector<test_bearer>& bearers)
  {
    std::vector<lcid_t> lcids;
    for (const auto& b : bearers) {
      lcids.push_back(b.lcid);
    }
    auto ue_cfg = sched_config_helper::create_default_sched_ue_creation_request(cell_cfg().params, lcids);
    for (const auto& b : bearers) {
      auto it = std::find_if(ue_cfg.cfg.lc_config_list->begin(),
                             ue_cfg.cfg.lc_config_list->end(),
                             [&b](const auto& l) { return l.lcid == b.lcid; });
      it->rrm_policy.s_nssai = b.nssai;
      it->lc_group           = uint_to_lcg_id(b.lcg);
    }
    ue_cfg.crnti    = to_rnti(0x4601 + ue_idx);
    ue_cfg.ue_index = to_du_ue_index(ue_idx);
    scheduler_test_simulator::add_ue(ue_cfg);

    // Report a high CQI.
    uci_indication uci;
    uci.slot_rx    = next_slot_rx();
    uci.cell_index = to_du_cell_index(0);
    uci.ucis.resize(1);
    uci.ucis[0].crnti    = ue_cfg.crnti;
    uci.ucis[0].ue_index = ue_cfg.ue_index;
    uci.ucis[0].pdu      = uci_indication::uci_pdu::uci_pucch_f2_or_f3_or_f4_pdu{
             .csi = csi_report_data{.first_tb_wideband_cqi = 15, .valid = true}};
    this->sched->handle_uci_indication(uci);
    return ue_cfg.crnti;
  }

  /// One UE with the three testbed slices, one bearer (and one LCG) per slice: LCIDs 4, 5, 6 and LCGs 2, 3, 4.
  rnti_t add_ss_ue(unsigned ue_idx)
  {
    return add_ue_with_bearers(ue_idx,
                               {{uint_to_lcid(4), make_nssai(1, 1), 2},
                                {uint_to_lcid(5), make_nssai(1, 8), 3},
                                {uint_to_lcid(6), make_nssai(1, 3), 4}});
  }

  /// Slice index (0, 1, 2) of the data LCIDs 4, 5, 6 of an SS UE.
  static unsigned ss_slice_of_lcid(lcid_t lcid) { return static_cast<unsigned>(lcid) - 4U; }

  void push_ul_bsr(unsigned ue_idx, rnti_t rnti, const std::vector<unsigned>& lcgs)
  {
    ul_bsr_indication_message bsr{
        to_du_cell_index(0), to_du_ue_index(ue_idx), rnti, bsr_format::LONG_BSR, ul_bsr_lcg_report_list{}};
    for (unsigned lcg : lcgs) {
      bsr.reported_lcgs.push_back(ul_bsr_lcg_report{uint_to_lcg_id(lcg), 100000000});
    }
    this->push_bsr(bsr);
  }

  /// Index (0, 1, 2) of the slice that owns the UL slot, in the weights order 60/30/10, or -1.
  int ul_owner(slot_point sl) const
  {
    const std::vector<uint8_t> w = {60, 30, 10};
    return slice_tdm::slot_owner_index(sl.sfn(), sl.slot_index(), ul_table, w);
  }

  int dl_owner(slot_point sl) const
  {
    const std::vector<uint8_t> w = {60, 30, 10};
    return slice_tdm::slot_owner_index(sl.sfn(), sl.slot_index(), dl_table, w);
  }

  /// Three-phase DL scenario for a UE with the three testbed slices, all with a DL buffer: (1) all slices have data, (2) only
  /// slice 1 has data, (3) all slices have data again. Returns the DL new transmissions per slice of phases 2 and 3.
  /// \remark The lone slice is picked without earning or paying credits (as in the reference gNB), so when the other
  /// slices return the credits are those from before phase 2 and the split is 60/30/10 at once.
  struct lone_slice_scenario_result {
    std::array<unsigned, 3> lone;
    std::array<unsigned, 3> resumed;
  };
  lone_slice_scenario_result run_lone_slice_scenario();

  std::vector<uint8_t> ul_table;
  std::vector<uint8_t> dl_table;
};

class slice_tdm_on_test : public slice_tdm_test_bench, public ::testing::Test
{
protected:
  slice_tdm_on_test() : slice_tdm_test_bench(true) {}
};

class slice_tdm_off_test : public slice_tdm_test_bench, public ::testing::Test
{
protected:
  slice_tdm_off_test() : slice_tdm_test_bench(false) {}
};

class slice_tdm_work_conserving_test : public slice_tdm_test_bench, public ::testing::Test
{
protected:
  slice_tdm_work_conserving_test() : slice_tdm_test_bench(true, true) {}
};

class slice_tdm_fixed_debit_test : public slice_tdm_test_bench, public ::testing::Test
{
protected:
  slice_tdm_fixed_debit_test() : slice_tdm_test_bench(true, false, true) {}
};

/// Counts the DL new transmissions of the UE per slice index (0, 1, 2) over a number of slots.
std::array<unsigned, 3> count_dl_slots_per_slice(slice_tdm_test_bench& bench, rnti_t rnti, unsigned nof_slots)
{
  std::array<unsigned, 3> counts{};
  for (unsigned i = 0; i != nof_slots; ++i) {
    bench.run_slot();
    for (const dl_msg_alloc& grant : bench.last_sched_result()->dl.ue_grants) {
      if (grant.pdsch_cfg.rnti != rnti or not grant.pdsch_cfg.codewords[0].new_data) {
        continue;
      }
      for (const dl_msg_lc_info& lc : grant.tb_list[0].lc_chs_to_sched) {
        if (lc.lcid.is_sdu() and lc.lcid.to_lcid() >= LCID_MIN_DRB) {
          ++counts[static_cast<unsigned>(lc.lcid.to_lcid()) - 4U];
          break;
        }
      }
    }
  }
  return counts;
}

slice_tdm_test_bench::lone_slice_scenario_result slice_tdm_test_bench::run_lone_slice_scenario()
{
  const rnti_t rnti = this->add_ss_ue(0);
  auto         push = [this](unsigned lcid, unsigned bytes) {
    this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(lcid), bytes});
  };
  for (unsigned lcid = 4; lcid != 7; ++lcid) {
    push(lcid, 100000000);
  }
  // Phase 1: all three slices have data (warm-up).
  count_dl_slots_per_slice(*this, rnti, 1200);

  // Phase 2: only slice 1 has data, for much longer than the credits of the slices need to fall apart if they moved.
  push(5, 0);
  push(6, 0);
  push(4, 100000000);
  lone_slice_scenario_result res{};
  res.lone = count_dl_slots_per_slice(*this, rnti, 2400);

  // Phase 3: slices 2 and 3 have data again.
  push(4, 100000000);
  push(5, 100000000);
  push(6, 100000000);
  res.resumed = count_dl_slots_per_slice(*this, rnti, 600);
  return res;
}

} // namespace

/// One UE with three slices: each new PDSCH carries the logical channels of exactly one slice, the slices own the DL
/// slots in the proportions 60/30/10, and the slice hints of the three slices are sent.
TEST_F(slice_tdm_on_test, ss_ue_each_dl_slot_belongs_to_one_slice_in_proportion_to_the_weights)
{
  const rnti_t rnti = this->add_ss_ue(0);
  for (unsigned lcid = 4; lcid != 7; ++lcid) {
    this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(lcid), 100000000});
  }

  std::array<unsigned, 3> slots_per_slice{};
  unsigned                nof_mixed_tbs = 0;
  std::vector<std::pair<unsigned, slice_hint_ce_payload>> hints; // (slot count since start, payload)
  for (unsigned i = 0; i != 4000; ++i) {
    run_slot();
    for (const dl_msg_alloc& grant : last_sched_result()->dl.ue_grants) {
      if (grant.pdsch_cfg.rnti != rnti or not grant.pdsch_cfg.codewords[0].new_data) {
        continue;
      }
      std::set<unsigned> slices;
      for (const dl_msg_lc_info& lc : grant.tb_list[0].lc_chs_to_sched) {
        if (lc.lcid.is_sdu() and lc.lcid.to_lcid() >= LCID_MIN_DRB) {
          slices.insert(ss_slice_of_lcid(lc.lcid.to_lcid()));
        } else if (lc.lcid == lcid_dl_sch_t::SLICE_HINT) {
          hints.emplace_back(i, std::get<slice_hint_ce_payload>(lc.ce_payload));
        }
      }
      if (slices.size() > 1) {
        ++nof_mixed_tbs;
      }
      if (slices.size() == 1) {
        ++slots_per_slice[*slices.begin()];
      }
    }
  }

  // Hard isolation: no transport block carries the data of two slices.
  ASSERT_EQ(nof_mixed_tbs, 0U);

  const unsigned total = slots_per_slice[0] + slots_per_slice[1] + slots_per_slice[2];
  ASSERT_GT(total, 1000U) << "the UE was hardly scheduled";
  test_logger.info("DL new transmissions per slice: {} {} {} (total {})",
                   slots_per_slice[0],
                   slots_per_slice[1],
                   slots_per_slice[2],
                   total);
  EXPECT_NEAR(static_cast<double>(slots_per_slice[0]) / total, 0.6, 0.03);
  EXPECT_NEAR(static_cast<double>(slots_per_slice[1]) / total, 0.3, 0.03);
  EXPECT_NEAR(static_cast<double>(slots_per_slice[2]) / total, 0.1, 0.03);

  // The hints: slice 1 -> LCID 4, weight 60; slice 2 -> LCID 5, weight 30; slice 3 -> LCID 6, weight 10. They start right
  // after the configuration is applied and repeat every 10 ms (20 slots), one round of three per period.
  ASSERT_GE(hints.size(), 3U * 100U) << "expected about one round of hints per 10 ms over 2 s";
  ASSERT_LT(hints.front().first, 40U) << "the first hint round must be sent right after the UE is configured";
  const std::map<unsigned, slice_hint_ce_payload> expected = {
      {1, {1, 4, 60}}, {2, {2, 5, 30}}, {3, {3, 6, 10}}};
  for (const auto& h : hints) {
    ASSERT_TRUE(expected.count(h.second.slice_id) != 0) << "unexpected slice id " << int(h.second.slice_id);
    ASSERT_EQ(h.second, expected.at(h.second.slice_id));
    ASSERT_GT(h.second.weight, 0);
  }
}

/// The same UE, UL: with data in the slices 1 and 3 only, a new PUSCH is granted only in the slots that those slices own
/// (all UL-capable slots except 16, 17, 18, which belong to slice 2) and the share follows the weights.
TEST_F(slice_tdm_on_test, ss_ue_ul_grants_follow_the_shared_slot_owner_function)
{
  const rnti_t rnti = this->add_ss_ue(0);
  // BSR for the LCG of slice 1 (LCG 2) and of slice 3 (LCG 4) only.
  this->push_ul_bsr(0, rnti, {2, 4});

  std::array<unsigned, 3> grants_by_owner{};
  std::array<unsigned, 3> owner_slots{};
  for (unsigned i = 0; i != 4000; ++i) {
    run_slot();
    const slot_point sl = last_result_slot();
    const int        owner = ul_owner(sl);
    if (owner >= 0 and i > 100) {
      ++owner_slots[owner];
    }
    for (const ul_sched_info& pusch : last_sched_result()->ul.puschs) {
      if (pusch.pusch_cfg.rnti != rnti or not pusch.pusch_cfg.new_data) {
        continue;
      }
      ASSERT_GE(owner, 0) << "PUSCH in a slot that is not UL capable";
      ASSERT_NE(owner, 1) << "new PUSCH in a slot of the slice that has no data, slot " << fmt::format("{}", sl);
      ++grants_by_owner[owner];
    }
  }

  test_logger.info("UL new PUSCH per owner: {} {} {}; owner slots: {} {} {}",
                   grants_by_owner[0],
                   grants_by_owner[1],
                   grants_by_owner[2],
                   owner_slots[0],
                   owner_slots[1],
                   owner_slots[2]);
  ASSERT_GT(grants_by_owner[0], 0U);
  ASSERT_GT(grants_by_owner[2], 0U);
  ASSERT_EQ(grants_by_owner[1], 0U);
  // Slice 1 owns 6 of the 10 UL turns of a cycle, slice 3 owns 1: slice 1 gets several times more grants.
  EXPECT_GT(grants_by_owner[0], 2 * grants_by_owner[2]);
}

/// With only the data of slice 3, the strict mode grants just the slots of slice 3 (the last UL slot of the frame).
TEST_F(slice_tdm_on_test, ss_ue_ul_owner_or_nothing_when_only_the_small_slice_has_data)
{
  const rnti_t rnti = this->add_ss_ue(0);
  this->push_ul_bsr(0, rnti, {4});

  unsigned grants = 0;
  for (unsigned i = 0; i != 4000; ++i) {
    run_slot();
    for (const ul_sched_info& pusch : last_sched_result()->ul.puschs) {
      if (pusch.pusch_cfg.rnti != rnti or not pusch.pusch_cfg.new_data) {
        continue;
      }
      ASSERT_EQ(ul_owner(last_result_slot()), 2)
          << "new PUSCH outside of the slots of slice 3, slot " << fmt::format("{}", last_result_slot());
      ++grants;
    }
  }
  ASSERT_GT(grants, 20U);
}

/// With the work-conserving option, a slot owned by an idle slice may be granted to the slice that has data.
TEST_F(slice_tdm_work_conserving_test, ss_ue_ul_slots_of_an_idle_slice_are_given_to_a_busy_one)
{
  const rnti_t rnti = this->add_ss_ue(0);
  this->push_ul_bsr(0, rnti, {4});

  unsigned grants_in_own_slots   = 0;
  unsigned grants_in_other_slots = 0;
  for (unsigned i = 0; i != 4000; ++i) {
    run_slot();
    for (const ul_sched_info& pusch : last_sched_result()->ul.puschs) {
      if (pusch.pusch_cfg.rnti != rnti or not pusch.pusch_cfg.new_data) {
        continue;
      }
      (ul_owner(last_result_slot()) == 2 ? grants_in_own_slots : grants_in_other_slots)++;
    }
  }
  ASSERT_GT(grants_in_own_slots, 0U);
  ASSERT_GT(grants_in_other_slots, grants_in_own_slots) << "idle slices' slots were not reused";
}

/// Several UEs with one slice each: a UE starts a new PDSCH or PUSCH only in the slots its slice owns in the cell-wide
/// map (the DL ranking over DL-capable slots, the UL ranking over UL-capable slots).
TEST_F(slice_tdm_on_test, ns_ues_transmit_only_in_the_slots_of_their_slice)
{
  std::array<rnti_t, 3> rntis;
  for (unsigned k = 0; k != 3; ++k) {
    rntis[k] = this->add_ue_with_bearers(k, {{uint_to_lcid(4), make_nssai(1, slice_sds[k]), 2}});
    this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(k), uint_to_lcid(4), 100000000});
    this->push_ul_bsr(k, rntis[k], {2});
  }

  std::array<unsigned, 3> dl_slots{};
  std::array<unsigned, 3> ul_slots{};
  for (unsigned i = 0; i != 4000; ++i) {
    run_slot();
    const slot_point sl = last_result_slot();
    for (const dl_msg_alloc& grant : last_sched_result()->dl.ue_grants) {
      if (not grant.pdsch_cfg.codewords[0].new_data) {
        continue;
      }
      for (unsigned k = 0; k != 3; ++k) {
        if (grant.pdsch_cfg.rnti == rntis[k]) {
          ASSERT_EQ(dl_owner(sl), static_cast<int>(k)) << "UE of slice " << k << " got a new PDSCH in slot " << fmt::format("{}", sl);
          ++dl_slots[k];
        }
      }
    }
    for (const ul_sched_info& pusch : last_sched_result()->ul.puschs) {
      if (not pusch.pusch_cfg.new_data) {
        continue;
      }
      for (unsigned k = 0; k != 3; ++k) {
        if (pusch.pusch_cfg.rnti == rntis[k]) {
          ASSERT_EQ(ul_owner(sl), static_cast<int>(k)) << "UE of slice " << k << " got a new PUSCH in slot " << fmt::format("{}", sl);
          ++ul_slots[k];
        }
      }
    }
  }
  test_logger.info("NS DL slots: {} {} {}; UL slots: {} {} {}",
                   dl_slots[0],
                   dl_slots[1],
                   dl_slots[2],
                   ul_slots[0],
                   ul_slots[1],
                   ul_slots[2]);
  for (unsigned k = 0; k != 3; ++k) {
    ASSERT_GT(dl_slots[k], 0U) << "UE of slice " << k;
    ASSERT_GT(ul_slots[k], 0U) << "UE of slice " << k;
  }
  EXPECT_NEAR(static_cast<double>(dl_slots[0]) / dl_slots[1], 2.0, 0.4);
}

/// A single UE with a single slice is not gated: the map needs two slices held by single-slice UEs.
TEST_F(slice_tdm_on_test, a_lone_single_slice_ue_is_not_gated)
{
  const rnti_t rnti = this->add_ue_with_bearers(0, {{uint_to_lcid(4), make_nssai(1, 3), 2}});
  this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(4), 100000000});
  unsigned nof_dl_tx = 0;
  for (unsigned i = 0; i != 1000; ++i) {
    run_slot();
    for (const dl_msg_alloc& grant : last_sched_result()->dl.ue_grants) {
      if (grant.pdsch_cfg.rnti == rnti and grant.pdsch_cfg.codewords[0].new_data) {
        ++nof_dl_tx;
      }
    }
  }
  // 12 of every 20 slots can carry DL: the UE is served in most of them.
  ASSERT_GT(nof_dl_tx, 400U);
}

/// With the mode off the scheduler behaves as before: no slice hint is ever sent.
TEST_F(slice_tdm_off_test, no_slice_hint_is_sent_and_nothing_is_gated)
{
  const rnti_t rnti = this->add_ss_ue(0);
  for (unsigned lcid = 4; lcid != 7; ++lcid) {
    this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(lcid), 100000000});
  }
  unsigned nof_dl_tx = 0;
  for (unsigned i = 0; i != 2000; ++i) {
    run_slot();
    for (const dl_msg_alloc& grant : last_sched_result()->dl.ue_grants) {
      if (grant.pdsch_cfg.rnti != rnti) {
        continue;
      }
      for (const dl_msg_lc_info& lc : grant.tb_list[0].lc_chs_to_sched) {
        ASSERT_FALSE(lc.lcid == lcid_dl_sch_t::SLICE_HINT);
      }
      if (grant.pdsch_cfg.codewords[0].new_data) {
        ++nof_dl_tx;
      }
    }
  }
  ASSERT_GT(nof_dl_tx, 400U);
}

/// With only slices 1 (weight 60) and 3 (weight 10) holding DL data, the default credit rule splits the DL slots in
/// proportion to the weights of the active slices (6:1) and nothing goes to slice 2.
TEST_F(slice_tdm_on_test, ss_ue_dl_split_among_active_slices_is_proportional_to_their_weights)
{
  const rnti_t rnti = this->add_ss_ue(0);
  this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(4), 100000000});
  this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(6), 100000000});

  const auto     counts = count_dl_slots_per_slice(*this, rnti, 4000);
  const unsigned total  = counts[0] + counts[1] + counts[2];
  test_logger.info("DL new transmissions, slices 1 and 3 active: {} {} {}", counts[0], counts[1], counts[2]);
  ASSERT_GT(total, 1000U);
  ASSERT_EQ(counts[1], 0U);
  EXPECT_NEAR(static_cast<double>(counts[0]) / total, 6.0 / 7.0, 0.03);
  EXPECT_NEAR(static_cast<double>(counts[2]) / total, 1.0 / 7.0, 0.03);
}

/// With the fixed debit of 100, as the reference gNB does, the same subset is split 3:1 instead.
TEST_F(slice_tdm_fixed_debit_test, ss_ue_dl_split_among_active_slices_follows_the_fixed_debit_of_the_reference)
{
  const rnti_t rnti = this->add_ss_ue(0);
  this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(4), 100000000});
  this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(6), 100000000});

  const auto     counts = count_dl_slots_per_slice(*this, rnti, 4000);
  const unsigned total  = counts[0] + counts[1] + counts[2];
  test_logger.info("DL new transmissions, slices 1 and 3 active, fixed debit: {} {} {}", counts[0], counts[1], counts[2]);
  ASSERT_GT(total, 1000U);
  ASSERT_EQ(counts[1], 0U);
  EXPECT_NEAR(static_cast<double>(counts[0]) / total, 0.75, 0.03);
  EXPECT_NEAR(static_cast<double>(counts[2]) / total, 0.25, 0.03);
}

/// With all three slices active and the weights adding up to 100 the two rules are the same.
TEST_F(slice_tdm_fixed_debit_test, ss_ue_dl_all_slices_active_gives_the_weights_split_with_the_fixed_debit_too)
{
  const rnti_t rnti = this->add_ss_ue(0);
  for (unsigned lcid = 4; lcid != 7; ++lcid) {
    this->push_dl_buffer_state(dl_buffer_state_indication_message{to_du_ue_index(0), uint_to_lcid(lcid), 100000000});
  }
  const auto     counts = count_dl_slots_per_slice(*this, rnti, 4000);
  const unsigned total  = counts[0] + counts[1] + counts[2];
  ASSERT_GT(total, 1000U);
  EXPECT_NEAR(static_cast<double>(counts[0]) / total, 0.6, 0.03);
  EXPECT_NEAR(static_cast<double>(counts[1]) / total, 0.3, 0.03);
  EXPECT_NEAR(static_cast<double>(counts[2]) / total, 0.1, 0.03);
}

/// Slices 1 and 2 are saturated and slice 3 has very little data: slice 3 must still get its turn in every frame. The UL
/// grants of the other slices in flight carry data of other logical channel groups and must not be subtracted from the
/// buffer of slice 3.
TEST_F(slice_tdm_on_test, ss_ue_ul_small_slice_is_not_starved_by_the_grants_in_flight_of_other_slices)
{
  const rnti_t rnti = this->add_ss_ue(0);
  ul_bsr_indication_message bsr{
      to_du_cell_index(0), to_du_ue_index(0), rnti, bsr_format::LONG_BSR, ul_bsr_lcg_report_list{}};
  bsr.reported_lcgs.push_back(ul_bsr_lcg_report{uint_to_lcg_id(2), 100000000});
  bsr.reported_lcgs.push_back(ul_bsr_lcg_report{uint_to_lcg_id(3), 100000000});
  bsr.reported_lcgs.push_back(ul_bsr_lcg_report{uint_to_lcg_id(4), 100});
  this->push_bsr(bsr);

  unsigned slice3_owner_slots = 0;
  unsigned slice3_grants      = 0;
  for (unsigned i = 0; i != 4000; ++i) {
    run_slot();
    const int owner = ul_owner(last_result_slot());
    if (owner == 2 and i > 100) {
      ++slice3_owner_slots;
    }
    for (const ul_sched_info& pusch : last_sched_result()->ul.puschs) {
      if (pusch.pusch_cfg.rnti == rnti and pusch.pusch_cfg.new_data and owner == 2) {
        ++slice3_grants;
      }
    }
  }
  test_logger.info("slice 3 owner slots {}, grants {}", slice3_owner_slots, slice3_grants);
  ASSERT_GT(slice3_owner_slots, 100U);
  EXPECT_GE(slice3_grants, (slice3_owner_slots * 9) / 10);
}

/// A slice that is alone with DL data for a long time must not lose its share when the other slices return. With the fixed
/// debit of the reference (earn the weight, pay 100) the credit of a lone slice would fall by 40 per DL slot if it were
/// charged like the others; the reference picks a lone slice without touching any credit, so the 60/30/10 split holds
/// again from the first slot after the others return.
TEST_F(slice_tdm_fixed_debit_test, ss_ue_dl_lone_slice_keeps_its_credit_and_the_split_resumes_at_once)
{
  const auto res = run_lone_slice_scenario();
  test_logger.info("fixed debit: lone phase {} {} {}; resumed {} {} {}",
                   res.lone[0],
                   res.lone[1],
                   res.lone[2],
                   res.resumed[0],
                   res.resumed[1],
                   res.resumed[2]);
  ASSERT_GT(res.lone[0], 1000U);
  ASSERT_EQ(res.lone[1], 0U);
  ASSERT_EQ(res.lone[2], 0U);
  const unsigned total = res.resumed[0] + res.resumed[1] + res.resumed[2];
  ASSERT_GT(total, 300U);
  EXPECT_NEAR(static_cast<double>(res.resumed[0]) / total, 0.6, 0.06);
  EXPECT_NEAR(static_cast<double>(res.resumed[1]) / total, 0.3, 0.06);
  EXPECT_NEAR(static_cast<double>(res.resumed[2]) / total, 0.1, 0.05);
}

/// The same scenario with the default (proportional) rule, which nets to zero for a lone slice.
TEST_F(slice_tdm_on_test, ss_ue_dl_lone_slice_then_all_slices_resume_the_weights_split_at_once)
{
  const auto res = run_lone_slice_scenario();
  test_logger.info("default rule: lone phase {} {} {}; resumed {} {} {}",
                   res.lone[0],
                   res.lone[1],
                   res.lone[2],
                   res.resumed[0],
                   res.resumed[1],
                   res.resumed[2]);
  ASSERT_GT(res.lone[0], 1000U);
  ASSERT_EQ(res.lone[1], 0U);
  ASSERT_EQ(res.lone[2], 0U);
  const unsigned total = res.resumed[0] + res.resumed[1] + res.resumed[2];
  ASSERT_GT(total, 300U);
  EXPECT_NEAR(static_cast<double>(res.resumed[0]) / total, 0.6, 0.06);
  EXPECT_NEAR(static_cast<double>(res.resumed[1]) / total, 0.3, 0.06);
  EXPECT_NEAR(static_cast<double>(res.resumed[2]) / total, 0.1, 0.05);
}
