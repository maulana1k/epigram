// libFuzzer target for the streaming PII scanner. The input is untrusted text cut
// into chunks chosen by the input itself. With a hold-back cap larger than the text, the concatenated stream output
// must equal redact() of the whole text byte for byte, and the stream spans must equal the whole-text spans
// (the equivalence property), also when the whole text comes in one feed. With small caps (64, and one from 65 to
// 96 picked by the input) the scanner must stay within the cap after every call and fail closed (no matched value
// that redact() hides appears in the output), for small chunks and for a single feed larger than the cap. The
// small-cap checks run once more with the e-mail detector forced on, so the cap's e-mail branches (an address whose
// domain is still growing, a local part waiting for its '@') are reached whatever the input's detector mask.
// A broken property aborts.
// Built as `fuzz_pii_stream` only when the compiler supports -fsanitize=fuzzer; also linked into epigram_core_tests
// (with EPIGRAM_FUZZ_NO_ENTRY), where pii_stream_fuzz_smoke calls epigram_fuzz_pii_stream.
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <string>
#include <string_view>
#include <vector>

#include "epigram/pii.hpp"

namespace {

// Splits text into chunks of 1 to 17 bytes (sizes from a tiny generator seeded by the input).
std::vector<std::string_view> chunks(std::string_view text, uint32_t seed) {
  std::vector<std::string_view> out;
  uint32_t x = seed * 2654435761u + 1u;
  size_t pos = 0;
  while (pos < text.size()) {
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    const size_t n = 1 + x % 17;
    out.push_back(text.substr(pos, n));
    pos += n;
  }
  return out;
}

// Feeds the parts to a scanner with the given cap; aborts if a call fails or leaves more than the cap held, or if a
// matched value that redact() hides appears in the output (fail closed).
void check_capped(std::string_view text, const epigram::pii::ScanConfig& scan, uint32_t cap,
                  const std::vector<std::string_view>& parts) {
  std::vector<epigram::pii::Span> whole_spans;
  auto whole = epigram::pii::redact(text, scan, &whole_spans);
  if (!whole.is_ok()) std::abort();
  epigram::pii::StreamScanner s(epigram::pii::StreamConfig{scan, cap});
  std::string out;
  for (std::string_view c : parts) {
    auto r = s.feed(c);
    if (!r.is_ok() || s.held_bytes() > cap) std::abort();
    out += r.value();
  }
  auto fin = s.finish();
  if (!fin.is_ok() || s.held_bytes() != 0) std::abort();
  out += fin.value();
  for (const epigram::pii::Span& sp : whole_spans) {
    const std::string_view value = text.substr(sp.begin, sp.end - sp.begin);
    if (whole.value().find(value) == std::string::npos && out.find(value) != std::string::npos) std::abort();
  }
}

}  // namespace

extern "C" int epigram_fuzz_pii_stream(const uint8_t* data, size_t size) {
  using epigram::pii::Span;
  if (size < 2) return 0;
  uint32_t mask = data[0] & 0x7Fu;
  if (mask == 0) mask = 0x7F;
  const uint32_t seed = data[1];
  data += 2;
  size -= 2;
  if (size > 4096) size = 4096;
  const std::string_view text(reinterpret_cast<const char*>(data), size);
  const epigram::pii::ScanConfig scan{mask};

  std::vector<Span> whole_spans;
  auto whole = epigram::pii::redact(text, scan, &whole_spans);
  if (!whole.is_ok()) std::abort();

  // 1. Equivalence: the cap (4096) is never exceeded by a text of at most 4096 bytes.
  epigram::pii::StreamScanner s(epigram::pii::StreamConfig{scan, 4096});
  std::string out;
  std::vector<Span> spans;
  for (std::string_view c : chunks(text, seed)) {
    auto r = s.feed(c, &spans);
    if (!r.is_ok()) std::abort();
    out += r.value();
  }
  auto fin = s.finish(&spans);
  if (!fin.is_ok()) std::abort();
  out += fin.value();
  if (out != whole.value()) std::abort();
  if (spans.size() != whole_spans.size()) std::abort();
  for (size_t i = 0; i < spans.size(); ++i) {
    if (spans[i].begin != whole_spans[i].begin || spans[i].end != whole_spans[i].end ||
        spans[i].kind != whole_spans[i].kind) {
      std::abort();
    }
  }
  if (s.held_bytes() != 0 || s.feed("x").is_ok()) std::abort();  // finished

  // 1b. Equivalence with the whole text in one feed (split internally into pieces of at most the cap).
  epigram::pii::StreamScanner one(epigram::pii::StreamConfig{scan, 4096});
  auto r1 = one.feed(text);
  auto f1 = one.finish();
  if (!r1.is_ok() || !f1.is_ok() || r1.value() + f1.value() != whole.value()) std::abort();

  // 2. Smallest cap: never more than 64 bytes held after a call; never fails on valid input; fails closed: a
  //    matched value that redact() never leaves in its output is never in the stream output either.
  epigram::pii::StreamScanner small(epigram::pii::StreamConfig{scan, 64});
  std::string small_out;
  for (std::string_view c : chunks(text, seed + 1)) {
    auto r = small.feed(c);
    if (!r.is_ok() || small.held_bytes() > 64) std::abort();
    small_out += r.value();
  }
  auto sfin = small.finish();
  if (!sfin.is_ok() || small.held_bytes() != 0) std::abort();
  small_out += sfin.value();
  for (const Span& sp : whole_spans) {
    const std::string_view value = text.substr(sp.begin, sp.end - sp.begin);
    if (whole.value().find(value) == std::string::npos && small_out.find(value) != std::string::npos) std::abort();
  }

  // 3. A cap from 65 to 96 (the cap's tail is min(80, cap - 16), so this range covers both sides of it), with small
  //    chunks and with a single feed larger than the cap; then the same with the e-mail detector forced on.
  const uint32_t mid = 65 + seed % 32;
  const std::vector<std::string_view> single{text};
  const epigram::pii::ScanConfig with_email{mask | 1u};  // bit 0: Kind::Email
  for (const epigram::pii::ScanConfig& sc : {scan, with_email}) {
    check_capped(text, sc, mid, chunks(text, seed + 2));
    check_capped(text, sc, mid, single);
    check_capped(text, sc, 64, single);
  }
  check_capped(text, with_email, 64, chunks(text, seed + 3));
  return 0;
}

#ifndef EPIGRAM_FUZZ_NO_ENTRY
extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) { return epigram_fuzz_pii_stream(data, size); }
#endif
