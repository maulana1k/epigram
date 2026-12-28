// libFuzzer target for the PII scanner: the input is untrusted text. scan() and redact() must never crash, hang
// or trip a sanitizer, and their output must hold the API invariants (sorted, disjoint, in bounds, valid kinds,
// redact() equal to splicing placeholders into the input). A broken invariant aborts.
// Built as `fuzz_pii` only when the compiler supports -fsanitize=fuzzer; also linked into epigram_core_tests (with
// EPIGRAM_FUZZ_NO_ENTRY), where pii_fuzz_smoke calls epigram_fuzz_pii.
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <string>
#include <string_view>
#include <vector>

#include "epigram/pii.hpp"

extern "C" int epigram_fuzz_pii(const uint8_t* data, size_t size) {
  using epigram::pii::Kind;
  using epigram::pii::Span;
  // First byte picks the detector mask, so the fuzzer also explores single detectors.
  uint32_t mask = 0x7F;
  if (size > 0) {
    mask = data[0] & 0x7Fu;
    if (mask == 0) mask = 0x7F;
    ++data;
    --size;
  }
  const std::string_view text(reinterpret_cast<const char*>(data), size);
  const epigram::pii::ScanConfig cfg{mask};
  auto r = epigram::pii::scan(text, cfg);
  if (!r.is_ok()) std::abort();  // every input up to 16 MiB is valid
  const std::vector<Span>& spans = r.value();
  uint32_t prev_end = 0;
  for (const Span& s : spans) {
    const auto k = static_cast<unsigned>(s.kind);
    if (k < 1 || k > 7 || (mask & (1u << (k - 1))) == 0) std::abort();
    if (s.begin >= s.end || s.end > size || s.begin < prev_end) std::abort();
    if (epigram::pii::kind_name(s.kind).empty()) std::abort();
    prev_end = s.end;
  }
  std::vector<Span> found;
  auto red = epigram::pii::redact(text, cfg, &found);
  if (!red.is_ok() || found.size() != spans.size()) std::abort();
  std::string expect;
  size_t pos = 0;
  for (const Span& s : found) {
    expect.append(text.substr(pos, s.begin - pos));
    expect.append("<");
    for (char c : epigram::pii::kind_name(s.kind)) expect.push_back(static_cast<char>(c - 'a' + 'A'));
    expect.append(">");
    pos = s.end;
  }
  expect.append(text.substr(pos));
  if (expect != red.value()) std::abort();
  return 0;
}

#ifndef EPIGRAM_FUZZ_NO_ENTRY
extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) { return epigram_fuzz_pii(data, size); }
#endif
