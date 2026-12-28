#include "epigram/tokcount.hpp"

#include <cmath>
#include <limits>

namespace epigram {
namespace {

// Length of the sequence starting at lead byte b, or 0 when b cannot start one.
size_t seq_len(unsigned char b) noexcept {
  if (b < 0x80) return 1;
  if (b >= 0xC2 && b <= 0xDF) return 2;
  if (b >= 0xE0 && b <= 0xEF) return 3;
  if (b >= 0xF0 && b <= 0xF4) return 4;
  return 0;
}

}  // namespace

int64_t utf8_codepoints(std::string_view s) noexcept {
  int64_t n = 0;
  size_t i = 0;
  const size_t len = s.size();
  while (i < len) {
    const size_t want = seq_len(static_cast<unsigned char>(s[i]));
    size_t take = 1;  // invalid lead, stray continuation or truncated sequence: one byte, one count
    if (want > 1 && i + want <= len) {
      bool ok = true;
      for (size_t k = 1; k < want; ++k) {
        if ((static_cast<unsigned char>(s[i + k]) & 0xC0u) != 0x80u) {
          ok = false;
          break;
        }
      }
      if (ok) take = want;
    }
    ++n;
    i += take;
  }
  return n;
}

int64_t estimate_tokens(std::string_view s, double chars_per_token) noexcept {
  if (s.empty()) return 0;
  if (!(chars_per_token > 0.0) || !std::isfinite(chars_per_token)) chars_per_token = 1.0;
  const double est = std::ceil(static_cast<double>(utf8_codepoints(s)) / chars_per_token);
  // Clamp before the cast: a tiny chars_per_token makes est exceed INT64_MAX, and converting an out-of-range
  // double to int64_t is undefined behaviour. 2^63 is exactly representable; anything at or above it saturates.
  constexpr double kLimit = 9223372036854775808.0;  // 2^63
  if (est >= kLimit) return std::numeric_limits<int64_t>::max();
  const auto tokens = static_cast<int64_t>(est);
  return tokens < 1 ? 1 : tokens;
}

}  // namespace epigram
