// libFuzzer target for the blocklist matcher. The input holds 1 to 8 phrases (one
// per line) and then the text. Matcher::scan() must return exactly the hits of a naive reference matcher, and a
// StreamMatcher fed random chunks must return the same hits as scan() (stream equals whole text), each hit starting
// inside the lookahead the matcher announced before the chunk that reported it; a stream with a hold cap returns the
// same hits and never announces more lookahead than the cap allows. A broken property aborts.
// Built as `fuzz_blocklist` only when the compiler supports -fsanitize=fuzzer; also linked into epigram_core_tests
// (with EPIGRAM_FUZZ_NO_ENTRY), where blocklist_fuzz_smoke calls epigram_fuzz_blocklist.
#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <set>
#include <string>
#include <string_view>
#include <tuple>
#include <vector>

#include "epigram/blocklist.hpp"

namespace {

bool ws(unsigned char c) { return c == ' ' || c == '\t' || c == '\n' || c == '\v' || c == '\f' || c == '\r'; }
bool alnum(unsigned char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'); }
unsigned char low(unsigned char c) { return (c >= 'A' && c <= 'Z') ? static_cast<unsigned char>(c + 32) : c; }

// The documented multi-byte rules, as a plain table: Unicode whitespace and zero-width characters (UTF-8).
const char* const kSpaceSeqs[] = {"\xC2\xA0",     "\xE2\x80\x80", "\xE2\x80\x81", "\xE2\x80\x82", "\xE2\x80\x83",
                                  "\xE2\x80\x84", "\xE2\x80\x85", "\xE2\x80\x86", "\xE2\x80\x87", "\xE2\x80\x88",
                                  "\xE2\x80\x89", "\xE2\x80\x8A", "\xE2\x80\xAF", "\xE2\x81\x9F", "\xE3\x80\x80"};
const char* const kSkipSeqs[] = {"\xE2\x80\x8B", "\xE2\x80\x8C", "\xE2\x80\x8D", "\xE2\x81\xA0", "\xEF\xBB\xBF"};

bool at(std::string_view t, size_t i, std::string_view seq) { return t.substr(i, seq.size()) == seq; }

// One unit of text after the multi-byte rules: a whitespace character or a byte (zero-width characters are gone).
struct Unit {
  bool space;
  unsigned char c;  // the byte (unused for a space)
  size_t off;       // offset of its first byte
};

std::vector<Unit> units(std::string_view t) {
  std::vector<Unit> out;
  size_t i = 0;
  while (i < t.size()) {
    const auto c = static_cast<unsigned char>(t[i]);
    size_t len = 0;
    for (const char* q : kSkipSeqs) {
      if (at(t, i, q)) len = std::string_view(q).size();
    }
    if (len > 0) {
      i += len;
      continue;
    }
    for (const char* q : kSpaceSeqs) {
      if (at(t, i, q)) len = std::string_view(q).size();
    }
    if (len > 0 || ws(c)) {
      out.push_back(Unit{true, ' ', i});
      i += len > 0 ? len : 1;
      continue;
    }
    out.push_back(Unit{false, c, i});
    ++i;
  }
  return out;
}

std::string norm(std::string_view p) {
  std::string out;
  bool w = false;
  for (const Unit& u : units(p)) {
    if (u.space) {
      w = true;
      continue;
    }
    if (w && !out.empty()) out.push_back(' ');
    w = false;
    out.push_back(static_cast<char>(low(u.c)));
  }
  return out;
}

using Key = std::tuple<uint64_t, uint64_t, uint32_t>;

// Every (begin, end, phrase) of the documented rules, by brute force.
std::set<Key> reference(const std::vector<std::string>& phrases, std::string_view text) {
  std::vector<std::string> n;
  for (const auto& p : phrases) n.push_back(norm(p));
  const std::vector<Unit> t = units(text);
  std::set<Key> out;
  for (size_t i = 0; i < n.size(); ++i) {
    size_t first = i;  // equal normalised phrases report the first index
    for (size_t k = 0; k < i; ++k) {
      if (n[k] == n[i]) {
        first = k;
        break;
      }
    }
    if (first != i) continue;
    const std::string& p = n[i];
    for (size_t s = 0; s < t.size(); ++s) {
      if (s > 0 && t[s - 1].space && t[s].space) continue;
      size_t j = s;
      bool ok = true;
      for (char pc : p) {
        if (pc == ' ') {
          if (j >= t.size() || !t[j].space) {
            ok = false;
            break;
          }
          while (j < t.size() && t[j].space) ++j;
        } else {
          if (j >= t.size() || t[j].space || low(t[j].c) != static_cast<unsigned char>(pc)) {
            ok = false;
            break;
          }
          ++j;
        }
      }
      if (!ok) continue;
      if (s > 0 && !t[s - 1].space && alnum(t[s - 1].c)) continue;
      if (j < t.size() && !t[j].space && alnum(t[j].c)) continue;
      out.emplace(t[s].off, t[j - 1].off + 1, static_cast<uint32_t>(i));
    }
  }
  return out;
}

}  // namespace

extern "C" int epigram_fuzz_blocklist(const uint8_t* data, size_t size) {
  if (size < 2) return 0;
  const size_t n_phrases = 1 + data[0] % 8;
  const uint32_t seed = data[1];
  std::string_view rest(reinterpret_cast<const char*>(data + 2), size - 2);
  std::vector<std::string> phrases;
  while (phrases.size() < n_phrases) {
    const size_t nl = rest.find('\n');
    if (nl == std::string_view::npos) return 0;
    phrases.emplace_back(rest.substr(0, std::min<size_t>(nl, 256)));
    rest.remove_prefix(nl + 1);
  }
  if (rest.size() > 4096) rest = rest.substr(0, 4096);
  auto built = epigram::blocklist::Matcher::build(phrases);
  if (!built.is_ok()) {
    for (const auto& p : phrases) {
      if (norm(p).empty()) return 0;  // the only invalid case reachable here
    }
    std::abort();
  }
  const auto m = built.value();
  auto r = m->scan(rest);
  if (!r.is_ok()) std::abort();
  std::set<Key> got;
  for (const auto& h : r.value()) got.emplace(h.begin, h.end, h.phrase);
  if (got.size() != r.value().size() || got != reference(phrases, rest)) std::abort();

  epigram::blocklist::StreamMatcher sm(m);
  std::set<Key> streamed;
  size_t count = 0;
  uint32_t x = seed * 2246822519u + 7u;
  size_t pos = 0;
  while (pos < rest.size()) {
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    const size_t n = std::min<size_t>(1 + x % 13, rest.size() - pos);
    const uint64_t held_from = pos - sm.lookahead();
    auto f = sm.feed(rest.substr(pos, n));
    if (!f.is_ok()) std::abort();
    for (const auto& h : f.value()) {
      if (h.begin < held_from) std::abort();
      streamed.emplace(h.begin, h.end, h.phrase);
      ++count;
    }
    pos += n;
  }
  const uint64_t held_from = pos - sm.lookahead();
  auto fin = sm.finish();
  if (!fin.is_ok()) std::abort();
  for (const auto& h : fin.value()) {
    if (h.begin < held_from) std::abort();
    streamed.emplace(h.begin, h.end, h.phrase);
    ++count;
  }
  if (count != streamed.size() || streamed != got) std::abort();

  // With a hold cap the hits are the same and the lookahead never exceeds max(cap, 2 x longest phrase).
  const uint32_t cap = 1 + seed % 64;
  const uint64_t bound = std::max<uint64_t>(cap, 2 * uint64_t{m->max_phrase_bytes()});
  epigram::blocklist::StreamMatcher capped(m, cap);
  std::set<Key> capped_hits;
  pos = 0;
  while (pos < rest.size()) {
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    const size_t n = std::min<size_t>(1 + x % 29, rest.size() - pos);
    auto f = capped.feed(rest.substr(pos, n));
    if (!f.is_ok() || capped.lookahead() > bound) std::abort();
    for (const auto& h : f.value()) capped_hits.emplace(h.begin, h.end, h.phrase);
    pos += n;
  }
  auto cfin = capped.finish();
  if (!cfin.is_ok()) std::abort();
  for (const auto& h : cfin.value()) capped_hits.emplace(h.begin, h.end, h.phrase);
  if (capped_hits != got) std::abort();
  return 0;
}

#ifndef EPIGRAM_FUZZ_NO_ENTRY
extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) { return epigram_fuzz_blocklist(data, size); }
#endif
