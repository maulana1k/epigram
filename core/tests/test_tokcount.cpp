#include <cstdint>
#include <string>

#include "check.hpp"
#include "epigram/tokcount.hpp"

EPIGRAM_TEST(tokcount_empty_is_zero) {
  CHECK_EQ(epigram::utf8_codepoints(""), int64_t{0});
  CHECK_EQ(epigram::estimate_tokens("", 4.0), int64_t{0});
}

EPIGRAM_TEST(tokcount_ascii) {
  CHECK_EQ(epigram::utf8_codepoints("hello world"), int64_t{11});
  CHECK_EQ(epigram::estimate_tokens("hello world", 4.0), int64_t{3});  // ceil(11/4)
  CHECK_EQ(epigram::estimate_tokens("hi", 4.0), int64_t{1});           // min 1 for non-empty
  CHECK_EQ(epigram::estimate_tokens("abcdefgh", 4.0), int64_t{2});
}

EPIGRAM_TEST(tokcount_multibyte_counts_codepoints) {
  CHECK_EQ(epigram::utf8_codepoints("h\xC3\xA9llo \xE4\xBD\xA0\xE5\xA5\xBD"), int64_t{8});  // "héllo 你好"
  CHECK_EQ(epigram::utf8_codepoints("\xF0\x9F\x98\x80"), int64_t{1});                     // one emoji
  CHECK_EQ(epigram::estimate_tokens("h\xC3\xA9llo \xE4\xBD\xA0\xE5\xA5\xBD", 2.0), int64_t{4});
}

EPIGRAM_TEST(tokcount_invalid_utf8_does_not_crash) {
  CHECK_EQ(epigram::utf8_codepoints("\x80\x80"), int64_t{2});       // stray continuations
  CHECK_EQ(epigram::utf8_codepoints("\xE4\xBD"), int64_t{2});       // truncated sequence
  CHECK_EQ(epigram::utf8_codepoints("\xFF" "a"), int64_t{2});       // invalid lead
  CHECK_EQ(epigram::utf8_codepoints("\xC3" "a"), int64_t{2});       // lead followed by non-continuation
  std::string all;
  for (int i = 0; i < 256; ++i) all.push_back(static_cast<char>(i));
  CHECK(epigram::utf8_codepoints(all) > 0);
  CHECK(epigram::estimate_tokens(all, 0.0) > 0);
  CHECK(epigram::estimate_tokens(all, -1.0) > 0);
}

EPIGRAM_TEST(tokcount_tiny_ratio_saturates) {
  // ceil(3 / 1e-300) is far beyond INT64_MAX: the estimate saturates instead of an undefined cast.
  CHECK_EQ(epigram::estimate_tokens("abc", 1e-300), INT64_MAX);
  CHECK_EQ(epigram::estimate_tokens("abc", 4.9e-324), INT64_MAX);  // smallest denormal: 3 / it is inf
}
