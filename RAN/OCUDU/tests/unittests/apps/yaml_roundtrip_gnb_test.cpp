// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI

#include "apps/gnb/gnb_appconfig.h"
#include "apps/gnb/gnb_appconfig_cli11_schema.h"
#include "apps/gnb/gnb_appconfig_yaml_writer.h"
#include "apps/units/flexible_o_du/flexible_o_du_application_unit.h"
#include "apps/units/flexible_o_du/o_du_high/du_high/du_high_config.h"
#include "apps/units/flexible_o_du/o_du_high/du_high/du_high_config_cli11_schema.h"
#include "apps/units/flexible_o_du/o_du_high/du_high/du_high_config_translators.h"
#include "apps/units/flexible_o_du/o_du_high/du_high/du_high_config_validator.h"
#include "apps/units/o_cu_cp/o_cu_cp_application_unit.h"
#include "apps/units/o_cu_up/o_cu_up_application_unit.h"
#include "yaml_roundtrip_test_helpers.h"
#include "ocudu/du/du_high/du_high_configuration.h"
#include "ocudu/scheduler/config/slice_tdm_env.h"
#include "ocudu/support/config_parsers.h"
#include "CLI/CLI11.hpp"
#include <cstdlib>

#ifndef CONFIGS_DIR
#error "CONFIGS_DIR must be defined to point at the repo's configs/ directory"
#endif

using namespace ocudu;
using namespace ocudu::yaml_roundtrip_test;

namespace {

YAML::Node load_and_emit(const std::string& yaml_text)
{
  temp_yaml_file tmp(yaml_text);

  CLI::App app("gnb yaml-roundtrip-test");
  app.config_formatter(create_yaml_config_parser());
  app.allow_config_extras(CLI::config_extras_mode::error);
  std::string cfg_path;
  app.set_config("-c,", cfg_path, "Read config from file", false);

  gnb_appconfig gnb_cfg;
  configure_cli11_with_gnb_appconfig_schema(app, gnb_cfg);

  auto o_cu_cp = create_o_cu_cp_application_unit("gnb");
  auto o_cu_up = create_o_cu_up_application_unit("gnb");
  auto o_du    = create_flexible_o_du_application_unit("gnb");
  o_cu_cp->on_parsing_configuration_registration(app);
  o_cu_up->on_parsing_configuration_registration(app);
  o_du->on_parsing_configuration_registration(app);

  // Mirror the unit-level autoderivation hooks the real gnb main() registers as a CLI11 callback. The
  // gnb-level static autoderivations are not externally linkable, so they remain skipped.
  app.callback([&]() {
    o_cu_cp->on_configuration_parameters_autoderivation(app);
    o_cu_up->on_configuration_parameters_autoderivation(app);
    o_du->on_configuration_parameters_autoderivation(app);
  });

  std::vector<const char*> argv = {"gnb", "-c", tmp.path().c_str()};
  app.parse(static_cast<int>(argv.size()), argv.data());

  YAML::Node node;
  fill_gnb_appconfig_in_yaml_schema(node, gnb_cfg);
  o_cu_cp->dump_config(node);
  o_cu_up->dump_config(node);
  o_du->dump_config(node);
  return node;
}

YAML::Node emit_defaults()
{
  gnb_appconfig gnb_cfg;
  auto          o_cu_cp = create_o_cu_cp_application_unit("gnb");
  auto          o_cu_up = create_o_cu_up_application_unit("gnb");
  auto          o_du    = create_flexible_o_du_application_unit("gnb");
  YAML::Node    node;
  fill_gnb_appconfig_in_yaml_schema(node, gnb_cfg);
  o_cu_cp->dump_config(node);
  o_cu_up->dump_config(node);
  o_du->dump_config(node);
  return node;
}

const std::string CONFIGS = CONFIGS_DIR;

class gnb_example_config_test : public ::testing::TestWithParam<std::string>
{};

TEST_P(gnb_example_config_test, roundtrip)
{
  const std::string& name = GetParam();
  assert_roundtrip(read_file(CONFIGS + "/" + name), &load_and_emit, name);
}

INSTANTIATE_TEST_SUITE_P(,
                         gnb_example_config_test,
                         ::testing::Values("gnb_rf_b200_tdd_n78_20mhz.yml",
                                           "gnb_rf_b210_fdd_srsUE.yml",
                                           "gnb_rf_n310_fdd_n3_20mhz.yml",
                                           "gnb_custom_cell_properties.yml",
                                           "gnb_ru_picocom_scb_tdd_n78_20mhz.yml",
                                           "gnb_ru_ran550_tdd_n78_100mhz_4x2.yml",
                                           "gnb_ru_rpqn4800e_tdd_n78_20mhz_2x2.yml"));

/// The credit-TDM slicing example configurations: the keys must be accepted by the gNB schema (unknown keys are errors)
/// and the three slices keep their order, their SD and their max PRB policy ratio, which is the TDM weight.
/// Note: the generic leaf-preservation check is not used here, because the YAML writer does not re-emit three leaves of
/// the validated qos/slicing blocks that these files share with the over-the-air configuration (slicing[].sst, which it
/// prints as a character, qos[].f1u_cu_up and the RLC UM queue-bytes); parsing them is fine.
class gnb_slicing_tdm_config_test : public ::testing::TestWithParam<std::string>
{};

/// Reads an example file that carries placeholders for the addresses of the machine that runs the gNB, and fills them.
std::string read_example_with_addresses(const std::string& name)
{
  std::string text = read_file(CONFIGS + "/" + name);
  for (const char* placeholder : {"AMF_ADDRESS_PLACEHOLDER", "GNB_BIND_ADDRESS_PLACEHOLDER"}) {
    for (std::size_t pos = text.find(placeholder); pos != std::string::npos; pos = text.find(placeholder, pos)) {
      text.replace(pos, std::string(placeholder).size(), "127.0.0.1");
    }
  }
  return text;
}

TEST_P(gnb_slicing_tdm_config_test, keys_are_accepted_and_slices_keep_order_and_weights)
{
  const std::string text = read_example_with_addresses(GetParam());
  YAML::Node        out  = load_and_emit(text);
  ASSERT_TRUE(out["cell_cfg"]["slicing"]);
  const YAML::Node slicing = out["cell_cfg"]["slicing"];
  ASSERT_EQ(slicing.size(), 3U);
  const unsigned expected_sd[3]     = {1, 8, 3};
  const unsigned expected_weight[3] = {60, 30, 10};
  for (unsigned i = 0; i != 3; ++i) {
    EXPECT_EQ(slicing[i]["sd"].as<unsigned>(), expected_sd[i]);
    EXPECT_EQ(slicing[i]["sched_cfg"]["max_prb_policy_ratio"].as<unsigned>(), expected_weight[i]);
  }
}

INSTANTIATE_TEST_SUITE_P(,
                         gnb_slicing_tdm_config_test,
                         ::testing::Values("gnb_n46_40mhz_slicing_tdm_ota.yml",
                                           "gnb_n46_40mhz_slicing_tdm_zmq.yml",
                                           "gnb_n46_40mhz_slicing_tdm_zmq_ul0.yml"));

/// Sets (or, for a null value, unsets) an environment variable and restores the previous state when destroyed.
class scoped_env
{
public:
  scoped_env(const char* name_, const char* value) : name(name_)
  {
    if (const char* previous = std::getenv(name)) {
      had_value      = true;
      previous_value = previous;
    }
    if (value != nullptr) {
      ::setenv(name, value, 1);
    } else {
      ::unsetenv(name);
    }
  }
  ~scoped_env()
  {
    if (had_value) {
      ::setenv(name, previous_value.c_str(), 1);
    } else {
      ::unsetenv(name);
    }
  }

private:
  const char* name;
  bool        had_value = false;
  std::string previous_value;
};

/// Parses the DU-high part of a gNB YAML text (the sections of the other units are ignored), and returns the parsed
/// configuration, which is what the gNB application validates and translates at start-up.
du_high_parsed_config parse_du_high_part(const std::string& yaml_text)
{
  temp_yaml_file tmp(yaml_text);

  CLI::App app("du_high slicing env test");
  app.config_formatter(create_yaml_config_parser());
  // The sections of the other units (log, cu_cp, ru_sdr, ...) are not part of the DU-high schema: capture them.
  app.allow_extras();
  app.allow_config_extras(CLI::config_extras_mode::capture);
  std::string cfg_path;
  app.set_config("-c,", cfg_path, "Read config from file", false);

  du_high_parsed_config parsed;
  configure_cli11_with_du_high_config_schema(app, parsed);
  std::vector<const char*> argv = {"gnb", "-c", tmp.path().c_str()};
  app.parse(static_cast<int>(argv.size()), argv.data());
  autoderive_du_high_parameters_after_parsing(app, parsed.config);
  return parsed;
}

/// The path from the environment of the gNB process to the scheduler: the example YAML files and the environment go
/// through the same translators as in the application, and the expert configuration and the slice weights that the
/// scheduler receives are checked. This is the link that the scheduler unit tests, which set their configuration
/// directly, do not cover.
class gnb_slicing_tdm_env_test : public ::testing::TestWithParam<std::string>
{
protected:
  odu::du_high_configuration translate(const du_high_parsed_config& parsed)
  {
    odu::du_high_configuration du_hi_cfg;
    generate_du_high_config(du_hi_cfg, parsed.config);
    return du_hi_cfg;
  }
};

TEST_P(gnb_slicing_tdm_env_test, with_the_environment_set_the_scheduler_gets_the_mode_and_the_slice_weights)
{
  scoped_env        keep_a("OCUDU_SLICE_TDM", "1");
  scoped_env        keep_b("OCUDU_SLICE_TDM_UL_FALLBACK", nullptr);
  scoped_env        keep_c("OCUDU_SLICE_TDM_DL_FIXED_DEBIT", nullptr);
  scoped_env        keep_d("OCUDU_SLICE_HINT_PERIOD_MS", nullptr);
  const std::string text   = read_example_with_addresses(GetParam());
  const auto        parsed = parse_du_high_part(text);
  ASSERT_EQ(parsed.config.cells_cfg.size(), 1U);

  const odu::du_high_configuration du_hi_cfg = translate(parsed);

  // Expert configuration of the scheduler.
  const scheduler_slice_tdm_expert_config& tdm = du_hi_cfg.ran.sched_cfg.ue.slice_tdm;
  EXPECT_TRUE(tdm.enabled);
  EXPECT_FALSE(tdm.ul_work_conserving);
  EXPECT_FALSE(tdm.dl_fixed_credit_debit);
  EXPECT_EQ(tdm.hint_period, std::chrono::milliseconds{10});

  // Slice weights in the cell configuration, in the order of the slicing section.
  ASSERT_EQ(du_hi_cfg.ran.cells.size(), 1U);
  const auto& members = du_hi_cfg.ran.cells[0].rrm_policy_members;
  ASSERT_EQ(members.size(), 3U);
  const unsigned expected_sd[3]     = {1, 8, 3};
  const unsigned expected_weight[3] = {60, 30, 10};
  for (unsigned i = 0; i != 3; ++i) {
    EXPECT_EQ(members[i].rrc_member.s_nssai.sst.value(), 1U);
    EXPECT_EQ(members[i].rrc_member.s_nssai.sd.value(), expected_sd[i]);
    EXPECT_EQ(members[i].tdm_weight, expected_weight[i]);
  }
}

TEST_P(gnb_slicing_tdm_env_test, without_the_environment_the_mode_is_off_and_start_up_warns_about_the_ratios)
{
  scoped_env keep_a("OCUDU_SLICE_TDM", nullptr);
  scoped_env keep_b("OCUDU_SLICE_TDM_UL_FALLBACK", nullptr);
  scoped_env keep_c("OCUDU_SLICE_TDM_DL_FIXED_DEBIT", nullptr);
  scoped_env keep_d("OCUDU_SLICE_HINT_PERIOD_MS", nullptr);
  const auto parsed = parse_du_high_part(read_example_with_addresses(GetParam()));
  EXPECT_FALSE(translate(parsed).ran.sched_cfg.ue.slice_tdm.enabled);

  // The start-up validation accepts the file and warns that the ratios will act as hard PRB limits.
  testing::internal::CaptureStdout();
  const bool valid = validate_du_high_config(parsed.config);
  const std::string out = testing::internal::GetCapturedStdout();
  ASSERT_TRUE(valid) << out;
  EXPECT_NE(out.find("WARNING: the slicing section sets max_prb_policy_ratio below 100"), std::string::npos) << out;
  EXPECT_NE(out.find("OCUDU_SLICE_TDM=1"), std::string::npos) << out;
  EXPECT_NE(out.find("sst=1 sd=1: 60, sst=1 sd=8: 30, sst=1 sd=3: 10"), std::string::npos) << out;

  // With the mode on there is no warning.
  scoped_env on("OCUDU_SLICE_TDM", "1");
  testing::internal::CaptureStdout();
  const bool valid_on = validate_du_high_config(parsed.config);
  const std::string out_on = testing::internal::GetCapturedStdout();
  ASSERT_TRUE(valid_on) << out_on;
  EXPECT_EQ(out_on.find("WARNING"), std::string::npos) << out_on;
}

INSTANTIATE_TEST_SUITE_P(,
                         gnb_slicing_tdm_env_test,
                         ::testing::Values("gnb_n46_40mhz_slicing_tdm_ota.yml",
                                           "gnb_n46_40mhz_slicing_tdm_zmq.yml",
                                           "gnb_n46_40mhz_slicing_tdm_zmq_ul0.yml"));

TEST(slice_tdm_env_test, every_switch_is_read_and_invalid_values_keep_the_defaults)
{
  {
    scoped_env a("OCUDU_SLICE_TDM", nullptr);
    scoped_env b("OCUDU_SLICE_TDM_UL_FALLBACK", nullptr);
    scoped_env c("OCUDU_SLICE_TDM_DL_FIXED_DEBIT", nullptr);
    scoped_env d("OCUDU_SLICE_HINT_PERIOD_MS", nullptr);
    const auto cfg = make_slice_tdm_expert_config_from_env();
    EXPECT_FALSE(cfg.enabled);
    EXPECT_FALSE(cfg.ul_work_conserving);
    EXPECT_FALSE(cfg.dl_fixed_credit_debit);
    EXPECT_EQ(cfg.hint_period, std::chrono::milliseconds{10});
    EXPECT_FALSE(slice_tdm_enabled_in_env());
  }
  {
    scoped_env a("OCUDU_SLICE_TDM", "0");
    EXPECT_FALSE(make_slice_tdm_expert_config_from_env().enabled);
    EXPECT_FALSE(slice_tdm_enabled_in_env());
  }
  {
    scoped_env a("OCUDU_SLICE_TDM", "1");
    scoped_env b("OCUDU_SLICE_TDM_UL_FALLBACK", "1");
    scoped_env c("OCUDU_SLICE_TDM_DL_FIXED_DEBIT", "1");
    scoped_env d("OCUDU_SLICE_HINT_PERIOD_MS", "25");
    const auto cfg = make_slice_tdm_expert_config_from_env();
    EXPECT_TRUE(cfg.enabled);
    EXPECT_TRUE(cfg.ul_work_conserving);
    EXPECT_TRUE(cfg.dl_fixed_credit_debit);
    EXPECT_EQ(cfg.hint_period, std::chrono::milliseconds{25});
    EXPECT_TRUE(slice_tdm_enabled_in_env());
  }
  for (const char* bad : {"0", "-5", "1001", "abc", ""}) {
    scoped_env d("OCUDU_SLICE_HINT_PERIOD_MS", bad);
    EXPECT_EQ(make_slice_tdm_expert_config_from_env().hint_period, std::chrono::milliseconds{10}) << "value '" << bad << "'";
  }
}

TEST(slice_tdm_warning_test, only_slices_limited_below_100_are_listed_and_the_mode_silences_the_warning)
{
  std::vector<du_high_unit_cell_slice_config> slices(3);
  slices[0].sst                         = 1;
  slices[0].sd                          = 1;
  slices[0].sched_cfg.max_prb_policy_ratio = 60;
  slices[1].sst                         = 1;
  slices[1].sd                          = 8;
  slices[2].sst                         = 2; // Default ratio 100 and no SD.

  testing::internal::CaptureStdout();
  EXPECT_TRUE(warn_if_slicing_ratios_are_used_without_tdm_mode(slices, false));
  const std::string out = testing::internal::GetCapturedStdout();
  EXPECT_NE(out.find("(sst=1 sd=1: 60)"), std::string::npos) << out;

  testing::internal::CaptureStdout();
  EXPECT_FALSE(warn_if_slicing_ratios_are_used_without_tdm_mode(slices, true));
  EXPECT_TRUE(testing::internal::GetCapturedStdout().empty());

  // No slice is limited: nothing to warn about.
  slices[0].sched_cfg.max_prb_policy_ratio = 100;
  testing::internal::CaptureStdout();
  EXPECT_FALSE(warn_if_slicing_ratios_are_used_without_tdm_mode(slices, false));
  EXPECT_TRUE(testing::internal::GetCapturedStdout().empty());
}

TEST(gnb_default_config_test, roundtrip)
{
  YAML::Node a = emit_defaults();
  assert_roundtrip(YAML::Dump(a), &load_and_emit, "gnb defaults");
}

TEST(gnb_expert_phy_config_test, preserves_managed_downlink_cuda_visible_grid_mode)
{
  YAML::Node input                                 = YAML::Load(read_file(CONFIGS + "/gnb_rf_b200_tdd_n78_20mhz.yml"));
  input["expert_phy"]["dl_cuda_visible_grid_mode"] = "managed";

  YAML::Node output = load_and_emit(YAML::Dump(input));

  ASSERT_TRUE(output["expert_phy"]);
  ASSERT_TRUE(output["expert_phy"]["dl_cuda_visible_grid_mode"]);
  EXPECT_EQ(output["expert_phy"]["dl_cuda_visible_grid_mode"].as<std::string>(), "managed");
}

} // namespace
