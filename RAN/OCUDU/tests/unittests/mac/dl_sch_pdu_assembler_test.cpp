// SPDX-FileCopyrightText: Copyright (C) 2021-2026 Software Radio Systems Limited
// SPDX-License-Identifier: BSD-3-Clause-Open-MPI
// Portions of this file may implement 3GPP specifications, which may be subject to additional licensing requirements.

#include "lib/mac/mac_dl/cell_dl_harq_buffer_pool.h"
#include "lib/mac/mac_dl/dl_sch_pdu_assembler.h"
#include "mac_test_helpers.h"
#include "tests/test_doubles/utils/test_rng.h"
#include "ocudu/mac/mac_pdu_format.h"
#include "ocudu/ran/pdsch/pdsch_constants.h"
#include "ocudu/scheduler/result/pdsch_info.h"
#include "ocudu/support/bit_encoding.h"
#include <deque>
#include <gtest/gtest.h>

using namespace ocudu;

auto& test_logger = []() -> ocudulog::basic_logger& {
  ocudulog::fetch_basic_logger("MAC").set_level(ocudulog::basic_levels::info);
  ocudulog::fetch_basic_logger("TEST").set_level(ocudulog::basic_levels::info);
  ocudulog::init();
  return ocudulog::fetch_basic_logger("TEST");
}();

TEST(mac_dl_sch_pdu, mac_ce_con_res_id_pack)
{
  // MAC PDU with DL-SCH subheader with UE Contention Resolution Identity MAC CE field (6 B payload + 1 B header)
  // |   |   |   |   |   |   |   |   |
  // | R |F=1|         LCID          |  Octet 1
  // |-------------------------------|
  // |  UE Contention Resolution Id  |  Octet 2
  // |             ...               |  ...
  // |  UE Contention Resolution Id  |  Octet 6

  std::vector<uint8_t> bytes(MAX_DL_PDU_LENGTH);
  dl_sch_pdu           pdu(bytes);
  ue_con_res_id_t      conres = {};
  for (unsigned i = 0; i != UE_CON_RES_ID_LEN; ++i) {
    conres[i] = test_rng::uniform_int<uint8_t>();
  }
  pdu.add_ue_con_res_id(conres);
  span<const uint8_t> result = pdu.get();

  byte_buffer expected = byte_buffer::create({0b00111110}).value();
  ASSERT_TRUE(expected.append(conres));
  ASSERT_EQ(result, expected);
}

TEST(mac_dl_sch_pdu, mac_sdu_8bit_L_pack)
{
  // MAC PDU with DL-SCH subheader with 8-bit L field and MAC SDU (<256 B payload + 2 B header)
  // |   |   |   |   |   |   |   |   |
  // | R |F=0|         LCID          |  Octet 1
  // |               L               |  Octet 2
  // |-------------------------------|
  // |            Payload            |  Octet 3
  // |             ...               |  ...
  // |            Payload            |  Octet <256 + 2

  std::vector<uint8_t> bytes(MAX_DL_PDU_LENGTH);
  dl_sch_pdu           pdu(bytes);
  unsigned             payload_len = test_rng::uniform_int<unsigned>(1, 255);
  byte_buffer          payload;
  for (unsigned i = 0; i != payload_len; ++i) {
    ASSERT_TRUE(payload.append(test_rng::uniform_int<uint8_t>()));
  }
  lcid_t lcid = (lcid_t)test_rng::uniform_int<unsigned>(0, MAX_NOF_RB_LCIDS);
  pdu.add_sdu(lcid, payload);
  span<const uint8_t> result = pdu.get();

  byte_buffer expected;
  bit_encoder enc(expected);
  enc.pack(0b00, 2);        // R | F
  enc.pack(lcid, 6);        // LCID
  enc.pack(payload_len, 8); // L
  enc.pack_bytes(payload);
  ASSERT_EQ(result, expected);
}

TEST(mac_dl_sch_pdu, mac_sdu_16bit_L_pack)
{
  // MAC PDU with DL-SCH subheader with 16-bit L field and MAC SDU (>=256 B payload + 3 B header)
  // |   |   |   |   |   |   |   |   |
  // | R |F=1|         LCID          |  Octet 1
  // |               L               |  Octet 2
  // |               L               |  Octet 3
  // |-------------------------------|
  // |            Payload            |  Octet 4
  // |             ...               |  ...
  // |            Payload            |  Octet >=256 + 3

  static constexpr unsigned HEADER_LEN = 3;
  std::vector<uint8_t>      bytes(MAX_DL_PDU_LENGTH);
  dl_sch_pdu                pdu(bytes);
  unsigned                  payload_len = test_rng::uniform_int<unsigned>(256, bytes.size() - HEADER_LEN);
  byte_buffer               payload;
  for (unsigned i = 0; i != payload_len; ++i) {
    ASSERT_TRUE(payload.append(test_rng::uniform_int<uint8_t>()));
  }
  lcid_t lcid = (lcid_t)test_rng::uniform_int<unsigned>(0, MAX_NOF_RB_LCIDS);
  ASSERT_EQ(pdu.add_sdu(lcid, payload), payload.length() + HEADER_LEN);
  span<const uint8_t> result = pdu.get();

  byte_buffer expected;
  bit_encoder enc(expected);
  enc.pack(0b01, 2);         // R | F
  enc.pack(lcid, 6);         // LCID
  enc.pack(payload_len, 16); // L
  enc.pack_bytes(payload);

  ASSERT_EQ(result, expected);
}

class dummy_dl_bearer : public mac_sdu_tx_builder
{
public:
  std::vector<byte_buffer> last_sdus;
  std::deque<unsigned>     next_rlc_pdu_sizes;

  size_t on_new_tx_sdu(span<uint8_t> mac_sdu_buf) override
  {
    unsigned nof_bytes = mac_sdu_buf.size();
    if (not next_rlc_pdu_sizes.empty()) {
      nof_bytes = std::min(nof_bytes, next_rlc_pdu_sizes.front());
      next_rlc_pdu_sizes.pop_front();
    }
    for (unsigned i = 0; i != nof_bytes; ++i) {
      mac_sdu_buf[i] = test_rng::uniform_int<uint8_t>();
    }
    last_sdus.emplace_back(byte_buffer::create(mac_sdu_buf.first(nof_bytes)).value());
    return nof_bytes;
  }

  rlc_buffer_state on_buffer_state_update() override { return rlc_buffer_state{}; }
};

class mac_dl_sch_assembler_tester : public testing::Test
{
  static constexpr unsigned max_test_ues = 16;

public:
  mac_dl_sch_assembler_tester() :
    ue_mng(rnti_table),
    dl_bearers(2),
    harqs(MAX_NOF_PRBS, pdsch_constants::MAX_NOF_LAYERS_PER_CODEWORD, MAX_NOF_HARQS * max_test_ues),
    dl_sch_enc(ue_mng, harqs)
  {
    ocudulog::fetch_basic_logger("MAC", true).set_level(ocudulog::basic_levels::debug);
    ocudulog::init();

    for (unsigned i = 0; i != UE_CON_RES_ID_LEN; ++i) {
      report_fatal_error_if_not(msg3_pdu.append(test_rng::uniform_int<uint8_t>()), "failed to allocate bytes");
    }

    // Create UE.
    req.bearers.resize(dl_bearers.size());
    for (unsigned i = 0; i != dl_bearers.size(); ++i) {
      req.bearers[i].lcid      = (lcid_t)i;
      req.bearers[i].dl_bearer = &dl_bearers[i];
    }
    req.ul_ccch_msg = &msg3_pdu;

    rnti_table.add_ue(req.crnti, req.ue_index);

    harqs.allocate_ue_buffers(req.ue_index, MAX_NOF_HARQS);

    mac_dl_ue_context u{req};
    ue_mng.add_ue(std::move(u));
  }

  ~mac_dl_sch_assembler_tester() { ocudulog::flush(); }

protected:
  std::string fmt_range_difference(const byte_buffer& expected, const byte_buffer& actual)
  {
    std::string fmt_diff;
    if (expected.length() != actual.length()) {
      return fmt::format("Expected length: {}, Actual length: {}\n", expected.length(), actual.length());
    } else {
      for (unsigned i = 0; i != expected.length(); ++i) {
        if (expected[i] != actual[i]) {
          return fmt::format("Expected: 0x{:02x}, Actual: 0x{:02x} at index {}\n", expected[i], actual[i], i);
        }
      }
    }
    return "ERROR";
  }

  byte_buffer                  msg3_pdu;
  mac_ue_create_request        req = test_helpers::make_default_ue_creation_request();
  du_rnti_table                rnti_table;
  mac_dl_ue_repository         ue_mng;
  std::vector<dummy_dl_bearer> dl_bearers;
  cell_dl_harq_buffer_pool     harqs;
  dl_sch_pdu_assembler         dl_sch_enc;
};

TEST_F(mac_dl_sch_assembler_tester, msg4_correctly_assembled)
{
  const unsigned sdu_subheader_size = 2;
  const unsigned sdu_size           = test_rng::uniform_int<unsigned>(5, 255);
  const unsigned conres_ce_size     = UE_CON_RES_ID_LEN + 1;
  const unsigned tb_size = sdu_subheader_size + sdu_size + conres_ce_size + test_rng::uniform_int<unsigned>(0, 100);

  dl_msg_tb_info tb_info;
  tb_info.lc_chs_to_sched.push_back(dl_msg_lc_info{lcid_dl_sch_t::UE_CON_RES_ID, conres_ce_size});
  tb_info.lc_chs_to_sched.push_back(dl_msg_lc_info{LCID_SRB0, sdu_size});
  auto result = this->dl_sch_enc.assemble_newtx_pdu(this->req.crnti, to_harq_id(0), 0, tb_info, tb_size);

  byte_buffer expected;
  bit_encoder enc(expected);
  // UE ConRes Id.
  enc.pack(0b00, 2);                         // R | F
  enc.pack(lcid_dl_sch_t::UE_CON_RES_ID, 6); // LCID
  enc.pack_bytes(this->msg3_pdu);            // UE ConRes Id.
  // MAC SDU.
  enc.pack(0b00, 2);                              // R | F
  enc.pack(LCID_SRB0, 6);                         // LCID
  enc.pack(sdu_size, 8);                          // L
  enc.pack_bytes(dl_bearers[0].last_sdus.back()); // SDU
  ASSERT_GE(tb_size, expected.length());
  if (expected.length() < tb_size) {
    // Padding.
    enc.pack(0b00, 2);                   // R | F
    enc.pack(lcid_dl_sch_t::PADDING, 6); // LCID
    std::vector<uint8_t> zeros(tb_size - expected.length(), 0);
    enc.pack_bytes(zeros);
  }

  ASSERT_EQ(tb_size, expected.length());
  ASSERT_EQ(tb_size, result.get_buffer().size()) << "PDU was not padded correctly";
  ASSERT_EQ(dl_bearers[0].last_sdus.size(), 1);
  ASSERT_EQ(dl_bearers[0].last_sdus.back().length(), sdu_size);
  ASSERT_EQ(result.get_buffer(), expected);
}

TEST_F(mac_dl_sch_assembler_tester, pack_multiple_sdus_of_same_lcid)
{
  const unsigned nof_sdus                = test_rng::uniform_int<unsigned>(2, 6);
  const unsigned MIN_LC_SCHED_BYTES_SIZE = 3; // Need to account MAC subheader.

  std::vector<unsigned> sdu_payload_sizes(nof_sdus);
  for (unsigned i = 0; i != nof_sdus; ++i) {
    // Generate SDU size.
    sdu_payload_sizes[i] = test_rng::uniform_int<unsigned>(MIN_LC_SCHED_BYTES_SIZE, 1000);
  }

  // Derive TB size.
  unsigned              tb_size = 0;
  std::vector<unsigned> sdu_req_sizes(nof_sdus);
  for (unsigned i = 0; i != nof_sdus; ++i) {
    sdu_req_sizes[i] = get_mac_sdu_required_bytes(sdu_payload_sizes[i]);
    tb_size += sdu_req_sizes[i];

    // Add pending SDU in MAC Tx SDU dummy notifier.
    this->dl_bearers[1].next_rlc_pdu_sizes.push_back(sdu_payload_sizes[i]);
  }

  // MAC schedules one TB with one LCID.
  dl_msg_tb_info tb_info;
  // Note: +1 added for the case tb_size=258 (impossible MAC SDU+subh size).
  const unsigned lcid_sched_bytes = get_mac_sdu_payload_size(tb_size) + 1;
  tb_info.lc_chs_to_sched.push_back(dl_msg_lc_info{LCID_SRB1, lcid_sched_bytes});

  // Encode MAC PDU with multiple SDUs.
  auto result = this->dl_sch_enc.assemble_newtx_pdu(this->req.crnti, to_harq_id(0), 0, tb_info, tb_size);
  ASSERT_EQ(result.get_buffer().size(), tb_size);
  ASSERT_EQ(this->dl_bearers[1].last_sdus.size(), nof_sdus);
  for (unsigned i = 0; i != nof_sdus; ++i) {
    ASSERT_EQ(this->dl_bearers[1].last_sdus[i].length(), sdu_payload_sizes[i])
        << fmt::format("SDU size mismatch for SDU {}/{}. First SDU len={}", i + 1, nof_sdus, sdu_payload_sizes[i]);
  }

  // Check if MAC PDU contains the MAC SDUs composed by a MAC subheader and the data passed by the upper layer.
  byte_buffer expected_result;
  bit_encoder enc(expected_result);
  for (unsigned i = 0; i != nof_sdus; ++i) {
    enc.pack(0b0, 1);                                                                           // R
    enc.pack(sdu_payload_sizes[i] >= MAC_SDU_SUBHEADER_LENGTH_THRES, 1);                        // F
    enc.pack(LCID_SRB1, 6);                                                                     // LCID
    enc.pack(sdu_payload_sizes[i], 8 * (get_mac_sdu_subheader_size(sdu_payload_sizes[i]) - 1)); // L
    enc.pack_bytes(dl_bearers[1].last_sdus[i]);                                                 // SDU payload.
  }
  if (expected_result.length() < tb_size) {
    // Padding.
    enc.pack(0b00, 2);                   // R | F
    enc.pack(lcid_dl_sch_t::PADDING, 6); // LCID
    std::vector<uint8_t> padding_bits(result.get_buffer().begin() + expected_result.length(),
                                      result.get_buffer().end());
    enc.pack_bytes(padding_bits);
  }

  byte_buffer result_pdu = byte_buffer::create(result.get_buffer()).value();
  ASSERT_EQ(expected_result, result_pdu) << fmt_range_difference(expected_result, result_pdu);
}

namespace {

/// Result of parsing a DL-SCH MAC PDU the way the reference UE does.
struct ue_parsed_dl_pdu {
  std::vector<slice_hint_ce_payload>         hints;
  std::vector<std::pair<unsigned, unsigned>> sdus; // (LCID, payload length)
  bool                                       malformed  = false;
  bool                                       padding    = false;
  unsigned                                   nof_ta_cmd = 0;
};

/// Port of the subheader loop of the reference UE (nr_ue_process_mac_pdu_dl) for the subPDUs this test produces: the
/// slice hint CE (LCID 0x2E, fixed size, 3 payload octets), the TA command CE (LCID 0x3D, fixed size, 1 octet), SDUs of
/// LCIDs 0-32 with an 8-bit or a 16-bit length field, and padding (LCID 0x3F), which ends the parsing.
ue_parsed_dl_pdu parse_like_the_ue(span<const uint8_t> pdu)
{
  ue_parsed_dl_pdu out;
  size_t           pos = 0;
  while (pos < pdu.size() and not out.padding) {
    const unsigned lcid = pdu[pos] & 0x3fU;
    const bool     f    = (pdu[pos] >> 6U) & 1U;
    size_t         subheader_len = 1;
    size_t         mac_len       = 0;
    if (lcid == 0x2E) {
      mac_len = 3;
      if (pos + subheader_len + mac_len > pdu.size()) {
        out.malformed = true;
        break;
      }
      // The fixed-size CE has no F and L fields: bit 6 of the subheader is reserved and must be zero.
      if (f) {
        out.malformed = true;
        break;
      }
      out.hints.push_back(slice_hint_ce_payload{pdu[pos + 1], pdu[pos + 2], pdu[pos + 3]});
    } else if (lcid == 0x3D) {
      mac_len = 1;
      ++out.nof_ta_cmd;
    } else if (lcid == 0x3F) {
      out.padding = true;
      break;
    } else if (lcid <= 32) {
      // Variable length subheader, as get_mac_len() of the reference.
      if (pdu.size() - pos < 2 or (f and pdu.size() - pos < 3)) {
        out.malformed = true;
        break;
      }
      if (f) {
        subheader_len = 3;
        mac_len       = (static_cast<size_t>(pdu[pos + 1]) << 8U) | pdu[pos + 2];
      } else {
        subheader_len = 2;
        mac_len       = pdu[pos + 1];
      }
      if (pos + subheader_len + mac_len > pdu.size()) {
        out.malformed = true;
        break;
      }
      out.sdus.emplace_back(lcid, mac_len);
    } else {
      out.malformed = true;
      break;
    }
    pos += subheader_len + mac_len;
  }
  return out;
}

} // namespace

TEST(mac_dl_sch_pdu, mac_ce_slice_hint_pack)
{
  // MAC PDU with the slice hint CE (3 B payload + 1 B header, fixed size CE, so no F and L fields)
  // |   |   |   |   |   |   |   |   |
  // | R | R |       LCID=0x2E       |  Octet 1
  // |-------------------------------|
  // |           Slice ID            |  Octet 2
  // |          Target LCID          |  Octet 3
  // |            Weight             |  Octet 4

  std::vector<uint8_t> bytes(MAX_DL_PDU_LENGTH);
  dl_sch_pdu           pdu(bytes);
  pdu.add_slice_hint(slice_hint_ce_payload{1, 4, 60});
  span<const uint8_t> result = pdu.get();

  const std::vector<uint8_t> expected = {0x2E, 0x01, 0x04, 0x3C};
  ASSERT_EQ(std::vector<uint8_t>(result.begin(), result.end()), expected);
  ASSERT_EQ(lcid_dl_sch_t{lcid_dl_sch_t::SLICE_HINT}.value(), 46U);
  ASSERT_EQ(lcid_dl_sch_t{lcid_dl_sch_t::SLICE_HINT}.sizeof_ce(), 3U);
  ASSERT_TRUE(lcid_dl_sch_t{lcid_dl_sch_t::SLICE_HINT}.is_ce());
  ASSERT_FALSE(lcid_dl_sch_t{lcid_dl_sch_t::SLICE_HINT}.is_sdu());
  ASSERT_TRUE(lcid_dl_sch_t{lcid_dl_sch_t::SLICE_HINT}.is_valid());
  // The neighbouring reserved value stays reserved.
  ASSERT_FALSE(lcid_dl_sch_t{45}.is_ce());
  ASSERT_FALSE(lcid_dl_sch_t{45}.is_valid());
}

TEST(mac_dl_sch_pdu, mac_ce_slice_hints_followed_by_sdu_subheaders_are_read_back_by_the_ue_parser)
{
  std::vector<uint8_t> bytes(MAX_DL_PDU_LENGTH);
  dl_sch_pdu           pdu(bytes);

  // Three hints, as the scheduler sends them to a UE with three slices, then an SDU with an 8-bit L field, an SDU with a
  // 16-bit L field, and padding.
  const std::vector<slice_hint_ce_payload> hints = {{1, 4, 60}, {2, 5, 30}, {3, 6, 10}};
  for (const auto& h : hints) {
    pdu.add_slice_hint(h);
  }
  byte_buffer sdu_small;
  for (unsigned i = 0; i != 100; ++i) {
    ASSERT_TRUE(sdu_small.append(test_rng::uniform_int<uint8_t>()));
  }
  byte_buffer sdu_large;
  for (unsigned i = 0; i != 300; ++i) {
    ASSERT_TRUE(sdu_large.append(test_rng::uniform_int<uint8_t>()));
  }
  pdu.add_sdu(uint_to_lcid(4), sdu_small);
  pdu.add_sdu(uint_to_lcid(5), sdu_large);
  pdu.add_padding(20);
  span<const uint8_t> result = pdu.get();

  // Exact bytes: the hints occupy octets 0-11; the first SDU subheader follows with F=0 and L=100; the second one has F=1
  // and a 16-bit L=300 (0x012C); the padding subheader is last.
  ASSERT_EQ(result.size(), 12U + 2 + 100 + 3 + 300 + 20);
  const std::vector<uint8_t> expected_head = {0x2E, 1, 4, 60, 0x2E, 2, 5, 30, 0x2E, 3, 6, 10, 0x04, 100};
  ASSERT_EQ(std::vector<uint8_t>(result.begin(), result.begin() + expected_head.size()), expected_head);
  const size_t second_sdu = 12 + 2 + 100;
  ASSERT_EQ(result[second_sdu], 0x45); // F=1, LCID=5
  ASSERT_EQ(result[second_sdu + 1], 0x01);
  ASSERT_EQ(result[second_sdu + 2], 0x2C);
  ASSERT_EQ(result[second_sdu + 3 + 300], 0x3F); // padding subheader
  // The weight octets are never zero.
  ASSERT_NE(result[3], 0);
  ASSERT_NE(result[7], 0);
  ASSERT_NE(result[11], 0);

  // The UE parser reads back what was sent: three hints, then both SDUs, then the padding, with nothing malformed.
  const ue_parsed_dl_pdu parsed = parse_like_the_ue(result);
  ASSERT_FALSE(parsed.malformed);
  ASSERT_TRUE(parsed.padding);
  ASSERT_EQ(parsed.hints, hints);
  ASSERT_EQ(parsed.sdus, (std::vector<std::pair<unsigned, unsigned>>{{4, 100}, {5, 300}}));
}

TEST_F(mac_dl_sch_assembler_tester, slice_hint_ces_and_sdu_correctly_assembled_from_the_scheduler_grant)
{
  // The scheduler places the pending CEs first, then the SDUs of one slice. Here: two hints and SRB1 data.
  const std::vector<slice_hint_ce_payload> hints     = {{1, 4, 60}, {3, 6, 10}};
  const unsigned                           ce_size   = 4;
  const unsigned                           sdu_size  = test_rng::uniform_int<unsigned>(5, 200);
  const unsigned                           tb_size   = 2 * ce_size + 2 + sdu_size + test_rng::uniform_int<unsigned>(1, 50);

  dl_msg_tb_info tb_info;
  for (const auto& h : hints) {
    tb_info.lc_chs_to_sched.push_back(dl_msg_lc_info{lcid_dl_sch_t::SLICE_HINT, 3, h});
  }
  tb_info.lc_chs_to_sched.push_back(dl_msg_lc_info{LCID_SRB1, sdu_size});
  auto result = this->dl_sch_enc.assemble_newtx_pdu(this->req.crnti, to_harq_id(0), 0, tb_info, tb_size);
  ASSERT_EQ(result.get_buffer().size(), tb_size);

  const ue_parsed_dl_pdu parsed = parse_like_the_ue(result.get_buffer());
  ASSERT_FALSE(parsed.malformed);
  ASSERT_TRUE(parsed.padding);
  ASSERT_EQ(parsed.hints, hints);
  ASSERT_EQ(parsed.sdus, (std::vector<std::pair<unsigned, unsigned>>{{1, sdu_size}}));
  // First eight octets are the two hints, in the order they were scheduled.
  const std::vector<uint8_t> expected_head = {0x2E, 1, 4, 60, 0x2E, 3, 6, 10};
  ASSERT_EQ(std::vector<uint8_t>(result.get_buffer().begin(), result.get_buffer().begin() + 8), expected_head);
}
