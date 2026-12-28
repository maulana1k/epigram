// UTF-8 boundary handling for streamed token pieces.
// Token pieces can end in the middle of a code point; Utf8Joiner only returns complete, valid code points
// and carries an incomplete tail (at most 3 bytes) to the next push.
// Thread-safety: none; one joiner per sequence, used by the scheduler thread only.
#pragma once

#include <cstddef>
#include <string>
#include <string_view>

namespace epigram {

class Utf8Joiner {
 public:
  // Returns the complete prefix of tail + piece. Bytes that can never start or continue a valid code point are
  // replaced with U+FFFD immediately, so the output is always valid UTF-8. A trailing sequence that may still
  // complete is kept (max 3 bytes).
  std::string push(std::string_view piece) {
    tail_.append(piece.data(), piece.size());
    return process(false);
  }

  // Flushes the tail, replacing an incomplete sequence with U+FFFD. The joiner is empty afterwards.
  std::string finish() { return process(true); }

 private:
  static constexpr std::string_view kReplacement = "\xEF\xBF\xBD";

  std::string process(bool final) {
    std::string out;
    out.reserve(tail_.size() + 3);
    const size_t n = tail_.size();
    size_t i = 0;
    while (i < n) {
      const auto b = static_cast<unsigned char>(tail_[i]);
      if (b < 0x80) {
        out.push_back(static_cast<char>(b));
        ++i;
        continue;
      }
      size_t len = 0;
      unsigned char lo = 0x80;
      unsigned char hi = 0xBF;
      if (b >= 0xC2 && b <= 0xDF) {
        len = 2;
      } else if (b == 0xE0) {
        len = 3;
        lo = 0xA0;
      } else if ((b >= 0xE1 && b <= 0xEC) || b == 0xEE || b == 0xEF) {
        len = 3;
      } else if (b == 0xED) {
        len = 3;
        hi = 0x9F;
      } else if (b == 0xF0) {
        len = 4;
        lo = 0x90;
      } else if (b >= 0xF1 && b <= 0xF3) {
        len = 4;
      } else if (b == 0xF4) {
        len = 4;
        hi = 0x8F;
      } else {
        out.append(kReplacement);  // stray continuation or invalid lead byte
        ++i;
        continue;
      }
      size_t k = 1;
      bool bad = false;
      while (k < len && i + k < n) {
        const auto c = static_cast<unsigned char>(tail_[i + k]);
        const unsigned char l = k == 1 ? lo : static_cast<unsigned char>(0x80);
        const unsigned char h = k == 1 ? hi : static_cast<unsigned char>(0xBF);
        if (c < l || c > h) {
          bad = true;
          break;
        }
        ++k;
      }
      if (bad) {
        out.append(kReplacement);  // maximal invalid subpart replaced by one U+FFFD
        i += k;
        continue;
      }
      if (k == len) {
        out.append(tail_, i, len);
        i += len;
        continue;
      }
      // Ran out of bytes inside a sequence that could still complete.
      if (final) {
        out.append(kReplacement);
        i = n;
      } else {
        tail_.erase(0, i);
        return out;
      }
    }
    tail_.clear();
    return out;
  }

  std::string tail_;
};

}  // namespace epigram
