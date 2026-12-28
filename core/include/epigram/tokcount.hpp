// Pre-flight token estimate (chars per token). Exact counts come from providers or the engine.
// Thread-safety: pure functions.
#pragma once

#include <cstdint>
#include <string_view>

namespace epigram {

// Number of UTF-8 code points; each invalid byte counts as 1.
int64_t utf8_codepoints(std::string_view s) noexcept;

// ceil(codepoints / chars_per_token), minimum 1 for non-empty input, 0 for empty input.
// A chars_per_token that is not a positive finite number is treated as 1.0.
int64_t estimate_tokens(std::string_view s, double chars_per_token) noexcept;

}  // namespace epigram
