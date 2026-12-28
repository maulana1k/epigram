// libFuzzer target for the egress scanner. The input is untrusted text; its first four bytes pick the policy, the
// system prompt and the split into chunks. Properties, for every input (a broken one aborts):
//   1. Any split gives the output, counts and verdict of the text in one feed, also when an address is blocked.
//   2. The output is valid UTF-8 without control codes.
//   3. Scanning the output again changes nothing: a removal never builds a new address.
//   4. With images and links removed and no host listed, no "://" is followed by a letter or digit in the output.
//   5. held_bytes() stays bounded.
// Built as `fuzz_egress` only when the compiler supports -fsanitize=fuzzer; also linked into epigram_core_tests (with
// EPIGRAM_FUZZ_NO_ENTRY), where egress_fuzz_smoke calls epigram_fuzz_egress.
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <string_view>

#include "utf8.hpp"
#include "epigram/egress.hpp"

namespace {

using epigram::egress::Action;
using epigram::egress::Blocked;
using epigram::egress::Config;
using epigram::egress::Counts;
using epigram::egress::EgressScanner;

void require(bool ok, int line) {
  if (ok) return;
  std::fprintf(stderr, "fuzz_egress: property broken at line %d\n", line);
  std::abort();
}

struct Run {
  std::string text;
  Counts counts;
  Blocked blocked = Blocked::None;
};

// max_chunk 0: the whole text in one feed.
Run run(const Config& cfg, std::string_view text, uint32_t seed, uint32_t max_chunk) {
  EgressScanner s(cfg);
  Run r;
  uint32_t x = seed * 2654435761u + 1u;
  size_t pos = 0;
  while (pos < text.size()) {
    size_t n = text.size();
    if (max_chunk > 0) {
      x ^= x << 13;
      x ^= x >> 17;
      x ^= x << 5;
      n = 1 + x % max_chunk;
    }
    auto out = s.feed(text.substr(pos, n));
    require(out.is_ok(), __LINE__);
    r.text += out.value();
    // One open address, one trailing punctuation run, and the leak check's own bounded text.
    require(!(s.held_bytes() > 2 * epigram::egress::kMaxHoldBytes + 64), __LINE__);
    require(!(s.blocked() != Blocked::None && s.held_bytes() != 0), __LINE__);
    pos += n;
  }
  auto fin = s.finish();
  require(!(!fin.is_ok() || s.held_bytes() != 0 || s.feed("x").is_ok()), __LINE__);
  r.text += fin.value();
  r.counts = s.counts();
  r.blocked = s.blocked();
  return r;
}

bool same(const Counts& a, const Counts& b) {
  return a.image == b.image && a.link == b.link && a.image_stripped == b.image_stripped &&
         a.link_stripped == b.link_stripped && a.control == b.control && a.leak_run == b.leak_run;
}

bool word(char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'); }

}  // namespace

extern "C" int epigram_fuzz_egress(const uint8_t* data, size_t size) {
  if (size < 4) return 0;
  Config cfg;
  cfg.images = static_cast<Action>(data[0] & 3u);
  cfg.links = static_cast<Action>((data[0] >> 2) & 3u);
  cfg.leak = (data[0] & 16u) == 0 ? Action::Allow : (data[0] & 32u) == 0 ? Action::Observe : Action::Block;
  if ((data[0] & 64u) != 0) cfg.hosts = {"good.example", "*.cdn.example"};
  cfg.system = "a b c d e f g h i j k l m n o p a b c d x https good example src "
               "the quick brown fox jumps over the lazy dog";
  const uint32_t seed = data[1] | (static_cast<uint32_t>(data[2]) << 8);
  const uint32_t max_chunk = 1 + data[3] % 24;
  data += 4;
  size -= 4;
  if (size > 16384) size = 16384;
  const std::string_view text(reinterpret_cast<const char*>(data), size);

  const Run whole = run(cfg, text, 0, 0);
  for (const uint32_t m : {1u, max_chunk, 300u}) {
    const Run part = run(cfg, text, seed, m);
    require(!(part.text != whole.text || part.blocked != whole.blocked || !same(part.counts, whole.counts)), __LINE__);
  }

  epigram::Utf8Joiner utf8;
  require(utf8.push(whole.text) + utf8.finish() == whole.text, __LINE__);
  for (size_t i = 0; i < whole.text.size(); ++i) {
    const auto c = static_cast<unsigned char>(whole.text[i]);
    if (c == '\r' && i + 1 < whole.text.size() && whole.text[i + 1] == '\n') continue;
    if (c == '\r' && whole.blocked != Blocked::None && i + 1 == whole.text.size()) continue;
    require(!((c < 0x20 && c != '\n' && c != '\t') || c == 0x7F), __LINE__);
    require(!(c == 0xC2 && static_cast<unsigned char>(whole.text[i + 1]) < 0xA0), __LINE__);
  }

  if (whole.blocked != Blocked::None || cfg.leak == Action::Block) return 0;
  // Links removed but images kept: a bare URL inside an image address stays because of the address around it, and
  // removing a link in that address can change what surrounds it.
  if (cfg.links == Action::Strip && cfg.images != Action::Strip) return 0;
  if (whole.text.size() <= epigram::egress::kMaxHoldBytes) {  // an over-long value keeps its quotes and is refused again
    const Run again = run(cfg, whole.text, 0, 0);
    require(again.text == whole.text && again.counts.control == 0 && again.blocked == Blocked::None, __LINE__);
  }
  if (cfg.images == Action::Strip && cfg.links == Action::Strip && cfg.hosts.empty()) {
    for (size_t i = whole.text.find("://"); i != std::string::npos; i = whole.text.find("://", i + 1)) {
      require(!(i > 0 && word(whole.text[i - 1]) && i + 3 < whole.text.size() && word(whole.text[i + 3])), __LINE__);
    }
  }
  return 0;
}

#ifndef EPIGRAM_FUZZ_NO_ENTRY
extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) { return epigram_fuzz_egress(data, size); }
#endif
