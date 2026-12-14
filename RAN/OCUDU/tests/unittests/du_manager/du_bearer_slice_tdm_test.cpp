// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#include "du_manager_test_helpers.h"
#include "lib/du/du_high/du_manager/converters/scheduler_configuration_helpers.h"
#include "lib/du/du_high/du_manager/du_ue/du_ue.h"
#include "lib/du/du_high/du_manager/ran_resource_management/du_bearer_resource_manager.h"
#include "ocudu/du/du_high/du_qos_config_helpers.h"
#include <cstdlib>
#include <gtest/gtest.h>
#include <map>

using namespace ocudu;
using namespace odu;

namespace {

/// Sets an environment variable for the duration of a test.
class scoped_env
{
public:
  scoped_env(const char* name_, const char* value) : name(name_)
  {
    if (value != nullptr) {
      ::setenv(name, value, 1);
    } else {
      ::unsetenv(name);
    }
  }
  ~scoped_env() { ::unsetenv(name); }

private:
  const char* name;
};

class du_bearer_slice_tdm_tester : public ::testing::Test
{
protected:
  du_bearer_slice_tdm_tester() :
    qos_cfg_list(config_helpers::make_default_du_qos_config_list(true, 1000)),
    mng(srb_cfg_list, qos_cfg_list, ocudulog::fetch_basic_logger("TEST"))
  {
  }

  /// Sets up three DRBs of one UE.
  du_ue_resource_config setup_three_drbs()
  {
    du_ue_resource_config ue_cfg;
    auto req = create_f1ap_ue_context_update_request(
        to_du_ue_index(0), {srb_id_t::srb1}, {drb_id_t::drb1, drb_id_t::drb2, drb_id_t::drb3}, {});
    du_ue_bearer_resource_update_request upd{req.srbs_to_setup, req.drbs_to_setup, req.drbs_to_mod, req.drbs_to_rem};
    auto                                  resp = mng.update(ue_cfg, upd, nullptr);
    EXPECT_TRUE(resp.drbs_failed_to_setup.empty());
    return ue_cfg;
  }

  std::map<srb_id_t, du_srb_config>       srb_cfg_list;
  std::map<five_qi_t, du_qos_config>      qos_cfg_list;
  du_bearer_resource_manager              mng;
};

} // namespace

TEST_F(du_bearer_slice_tdm_tester, drbs_share_logical_channel_group_2_by_default)
{
  scoped_env            env("OCUDU_SLICE_TDM", nullptr);
  du_ue_resource_config ue_cfg = setup_three_drbs();
  for (drb_id_t drb : {drb_id_t::drb1, drb_id_t::drb2, drb_id_t::drb3}) {
    ASSERT_EQ(ue_cfg.drbs[drb].mac_cfg.lcg_id, uint_to_lcg_id(2));
  }
}

TEST_F(du_bearer_slice_tdm_tester, with_slice_tdm_each_drb_gets_its_own_logical_channel_group)
{
  scoped_env            env("OCUDU_SLICE_TDM", "1");
  du_ue_resource_config ue_cfg = setup_three_drbs();
  // DRB LCIDs are 4, 5, 6 and the groups 1, 2, 3: the UL buffer status of different slices of one UE does not share a group.
  ASSERT_EQ(ue_cfg.drbs[drb_id_t::drb1].lcid, uint_to_lcid(4));
  ASSERT_EQ(ue_cfg.drbs[drb_id_t::drb2].lcid, uint_to_lcid(5));
  ASSERT_EQ(ue_cfg.drbs[drb_id_t::drb3].lcid, uint_to_lcid(6));
  ASSERT_EQ(ue_cfg.drbs[drb_id_t::drb1].mac_cfg.lcg_id, uint_to_lcg_id(1));
  ASSERT_EQ(ue_cfg.drbs[drb_id_t::drb2].mac_cfg.lcg_id, uint_to_lcg_id(2));
  ASSERT_EQ(ue_cfg.drbs[drb_id_t::drb3].mac_cfg.lcg_id, uint_to_lcg_id(3));
  // The SRBs keep group 0.
  ASSERT_EQ(ue_cfg.srbs[srb_id_t::srb1].mac_cfg.lcg_id, uint_to_lcg_id(0));
}

namespace {

/// Logical channel group of each logical channel (by LCID) in the UE configuration that the DU hands to the scheduler.
std::map<unsigned, unsigned> scheduler_logical_channel_groups(du_ue_resource_config& ue_cfg)
{
  // The scheduler configuration needs the PCell entry to exist.
  ue_cfg.cell_group.cells.emplace(SERVING_PCELL_IDX, ue_cell_config{});
  du_ue_context ue_ctx(to_du_ue_index(0),
                       to_du_cell_index(0),
                       to_rnti(0x4601),
                       nr_cell_global_id_t{plmn_identity::test_value(), nr_cell_identity::create(1).value()});

  const sched_ue_config_request req = create_scheduler_ue_config_request(ue_ctx, ue_cfg);
  std::map<unsigned, unsigned>  groups;
  for (const logical_channel_config& lc : *req.lc_config_list) {
    groups[static_cast<unsigned>(lc.lcid)] = static_cast<unsigned>(lc.lc_group);
  }
  return groups;
}

} // namespace

/// The logical channel groups seen by the scheduler (not only those in the DU resource configuration) are 1, 2, 3 for the
/// three DRBs when the mode is on, because the scheduler attributes the UL buffer status of a slice per group.
TEST_F(du_bearer_slice_tdm_tester, scheduler_sees_groups_1_2_3_for_the_three_drbs_with_slice_tdm)
{
  scoped_env            env("OCUDU_SLICE_TDM", "1");
  du_ue_resource_config ue_cfg = setup_three_drbs();
  const auto            groups = scheduler_logical_channel_groups(ue_cfg);
  ASSERT_EQ(groups.count(4), 1U);
  ASSERT_EQ(groups.count(5), 1U);
  ASSERT_EQ(groups.count(6), 1U);
  EXPECT_EQ(groups.at(4), 1U);
  EXPECT_EQ(groups.at(5), 2U);
  EXPECT_EQ(groups.at(6), 3U);
  EXPECT_EQ(groups.at(1), 0U); // SRB1.
}

TEST_F(du_bearer_slice_tdm_tester, scheduler_sees_the_shared_group_2_for_the_three_drbs_without_slice_tdm)
{
  scoped_env            env("OCUDU_SLICE_TDM", nullptr);
  du_ue_resource_config ue_cfg = setup_three_drbs();
  const auto            groups = scheduler_logical_channel_groups(ue_cfg);
  EXPECT_EQ(groups.at(4), 2U);
  EXPECT_EQ(groups.at(5), 2U);
  EXPECT_EQ(groups.at(6), 2U);
}

/// Seven DRBs (seven slices of one UE, the most TS 38.331 allows with maxLCG-ID = 7 and the SRBs in group 0) get seven distinct
/// groups 1..7. With groups starting at 2 the 6th and 7th DRB shared group 7, and the 7th slice never got an UL grant.
TEST_F(du_bearer_slice_tdm_tester, with_slice_tdm_seven_drbs_get_seven_distinct_groups)
{
  scoped_env            env("OCUDU_SLICE_TDM", "1");
  du_ue_resource_config ue_cfg;
  auto                  req = create_f1ap_ue_context_update_request(to_du_ue_index(0),
                                                  {srb_id_t::srb1},
                                                  {drb_id_t::drb1,
                                                   drb_id_t::drb2,
                                                   drb_id_t::drb3,
                                                   drb_id_t::drb4,
                                                   drb_id_t::drb5,
                                                   drb_id_t::drb6,
                                                   drb_id_t::drb7},
                                                  {});
  du_ue_bearer_resource_update_request upd{req.srbs_to_setup, req.drbs_to_setup, req.drbs_to_mod, req.drbs_to_rem};
  auto                                  resp = mng.update(ue_cfg, upd, nullptr);
  ASSERT_TRUE(resp.drbs_failed_to_setup.empty());
  const auto groups = scheduler_logical_channel_groups(ue_cfg);
  for (unsigned lcid = 4; lcid != 11; ++lcid) {
    ASSERT_EQ(groups.count(lcid), 1U);
    EXPECT_EQ(groups.at(lcid), lcid - 3) << "LCID " << lcid;
  }
}
