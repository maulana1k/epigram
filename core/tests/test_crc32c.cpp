#include <string>

#include "check.hpp"
#include "epigram/crc32c.hpp"

EPIGRAM_TEST(crc32c_check_value) {
  const std::string s = "123456789";
  CHECK_EQ(epigram::crc32c(0, s.data(), s.size()), 0xE3069283u);
  CHECK_EQ(epigram::crc32c(0, nullptr, 0), 0u);
}

EPIGRAM_TEST(crc32c_incremental_equals_oneshot) {
  std::string s;
  for (int i = 0; i < 1000; ++i) s.push_back(static_cast<char>((i * 37 + 11) & 0xFF));
  const uint32_t one = epigram::crc32c(0, s.data(), s.size());
  for (size_t split : {size_t{0}, size_t{1}, size_t{7}, size_t{8}, size_t{9}, size_t{500}, size_t{999}, s.size()}) {
    uint32_t c = epigram::crc32c(0, s.data(), split);
    c = epigram::crc32c(c, s.data() + split, s.size() - split);
    CHECK_EQ(c, one);
  }
}

EPIGRAM_TEST(crc32c_combine_equals_oneshot) {
  std::string s;
  for (int i = 0; i < 5000; ++i) s.push_back(static_cast<char>((i * 131 + 7) & 0xFF));
  const uint32_t one = epigram::crc32c(0, s.data(), s.size());
  for (size_t split : {size_t{0}, size_t{1}, size_t{63}, size_t{64}, size_t{1000}, size_t{4999}, s.size()}) {
    const uint32_t a = epigram::crc32c(0, s.data(), split);
    const uint32_t b = epigram::crc32c(0, s.data() + split, s.size() - split);
    CHECK_EQ(epigram::crc32c_combine(a, b, s.size() - split), one);
  }
}
