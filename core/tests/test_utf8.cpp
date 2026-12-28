#include <cstdint>
#include <random>
#include <string>

#include "check.hpp"
#include "utf8.hpp"

using epigram::Utf8Joiner;

namespace {

// Strict UTF-8 validation (no overlongs, no surrogates, max U+10FFFF).
bool valid_utf8(const std::string& s) {
  size_t i = 0;
  const size_t n = s.size();
  while (i < n) {
    const auto b = static_cast<unsigned char>(s[i]);
    size_t len = 0;
    unsigned char lo = 0x80, hi = 0xBF;
    if (b < 0x80) {
      ++i;
      continue;
    } else if (b >= 0xC2 && b <= 0xDF) {
      len = 2;
    } else if (b == 0xE0) {
      len = 3; lo = 0xA0;
    } else if ((b >= 0xE1 && b <= 0xEC) || b == 0xEE || b == 0xEF) {
      len = 3;
    } else if (b == 0xED) {
      len = 3; hi = 0x9F;
    } else if (b == 0xF0) {
      len = 4; lo = 0x90;
    } else if (b >= 0xF1 && b <= 0xF3) {
      len = 4;
    } else if (b == 0xF4) {
      len = 4; hi = 0x8F;
    } else {
      return false;
    }
    if (i + len > n) return false;
    for (size_t k = 1; k < len; ++k) {
      const auto c = static_cast<unsigned char>(s[i + k]);
      const unsigned char l = k == 1 ? lo : 0x80;
      const unsigned char h = k == 1 ? hi : 0xBF;
      if (c < l || c > h) return false;
    }
    i += len;
  }
  return true;
}

const std::string kReplacement = "\xEF\xBF\xBD";

}  // namespace

EPIGRAM_TEST(utf8_joiner_ascii_passthrough) {
  Utf8Joiner j;
  CHECK_EQ(j.push("Hello"), std::string("Hello"));
  CHECK_EQ(j.push(""), std::string(""));
  CHECK_EQ(j.push(", world!\n"), std::string(", world!\n"));
  CHECK_EQ(j.finish(), std::string(""));
  // Reusable after finish.
  CHECK_EQ(j.push("x"), std::string("x"));
  CHECK_EQ(j.finish(), std::string(""));
}

EPIGRAM_TEST(utf8_joiner_split_multibyte) {
  const std::string text = "日本語 ✓ 🙂";
  // Every split point into two pieces.
  for (size_t cut = 0; cut <= text.size(); ++cut) {
    Utf8Joiner j;
    const std::string a = j.push(std::string_view(text).substr(0, cut));
    CHECK(valid_utf8(a));
    const std::string b = j.push(std::string_view(text).substr(cut));
    CHECK(valid_utf8(b));
    const std::string c = j.finish();
    CHECK_EQ(c, std::string(""));
    CHECK_EQ(a + b, text);
  }
  // One byte at a time.
  Utf8Joiner j;
  std::string out;
  for (char ch : text) {
    std::string part = j.push(std::string_view(&ch, 1));
    CHECK(valid_utf8(part));
    out += part;
  }
  out += j.finish();
  CHECK_EQ(out, text);
}

EPIGRAM_TEST(utf8_joiner_invalid_bytes_replaced_on_finish) {
  {
    // Truncated 3-byte sequence (first two bytes of 日) is held, then replaced by one U+FFFD on finish.
    Utf8Joiner j;
    CHECK_EQ(j.push("ab\xE6\x97"), std::string("ab"));
    CHECK_EQ(j.finish(), kReplacement);
  }
  {
    // Truncated 4-byte sequence.
    Utf8Joiner j;
    CHECK_EQ(j.push("\xF0\x9F\x99"), std::string(""));
    CHECK_EQ(j.finish(), kReplacement);
  }
  {
    // Bytes that can never be valid are replaced as soon as they are seen; output stays valid UTF-8.
    Utf8Joiner j;
    const std::string out = j.push("a\xFF" "b\x80" "c\xC0\xAF" "d\xED\xA0\x80" "e");
    CHECK(valid_utf8(out));
    CHECK_EQ(out.front(), 'a');
    CHECK_EQ(out.back(), 'e');
    CHECK(out.find(kReplacement) != std::string::npos);
    CHECK_EQ(j.finish(), std::string(""));
  }
  {
    // A lead byte followed by a non-continuation: the lead is replaced and the next byte kept.
    Utf8Joiner j;
    std::string out = j.push("\xE6");
    CHECK_EQ(out, std::string(""));
    out = j.push("A");
    CHECK_EQ(out, kReplacement + "A");
    CHECK_EQ(j.finish(), std::string(""));
  }
}

EPIGRAM_TEST(utf8_joiner_never_emits_partial) {
  const std::string alphabet[] = {"a", "Z", " ", "\n", "é", "ß", "日", "語", "✓", "€", "🙂", "𝄞", "한"};
  std::mt19937 rng(12345);
  for (int c = 0; c < 10000; ++c) {
    std::string text;
    const int n_chars = static_cast<int>(rng() % 24);
    for (int i = 0; i < n_chars; ++i) text += alphabet[rng() % (sizeof(alphabet) / sizeof(alphabet[0]))];
    Utf8Joiner j;
    std::string out;
    size_t pos = 0;
    while (pos < text.size()) {
      const size_t len = std::min<size_t>(text.size() - pos, 1 + rng() % 6);
      const std::string part = j.push(std::string_view(text).substr(pos, len));
      CHECK(valid_utf8(part));
      out += part;
      pos += len;
    }
    const std::string tail = j.finish();
    CHECK_EQ(tail, std::string(""));
    CHECK_EQ(out, text);
  }
}
