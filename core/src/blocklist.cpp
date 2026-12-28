// Blocklist matcher. See epigram/blocklist.hpp for the matching rules.
//
// How it works: phrases are normalised (ASCII lowercase, whitespace runs collapsed to one space, trimmed) and put
// in a trie over byte classes (each distinct normalised byte is a class; every other byte is class 0). Failure and
// dictionary links make it an Aho-Corasick automaton. States are numbered breadth first, and the first ones (those
// near the root, where ordinary text stays) have a row in a dense transition table, so their step is one load. Deeper
// states follow child and failure links (amortised linear). The table has a fixed budget: rows for all states of a
// large phrase list cost megabytes and are almost never read.
//
// The text goes through the same normalisation on the fly: the first byte of a whitespace run becomes one space,
// the rest of the run is skipped, so a hit's original offsets come from a ring of the last normalised bytes. A hit
// needs a boundary before it (checked at once from the ring) and after it (checked when the next byte arrives).
// ASCII bytes take one branch; only bytes >= 0x80 look at the UTF-8 sequence (Unicode whitespace, zero-width). A
// sequence cut by a chunk boundary waits in a 2-byte carry, so the stream normalises exactly like the whole text.
#include "epigram/blocklist.hpp"

#include <algorithm>
#include <array>
#include <cstring>
#include <deque>
#include <type_traits>
#include <utility>

namespace epigram::blocklist {
namespace {

constexpr size_t kMaxTextBytes = size_t{16} * 1024 * 1024;  // same limit as the PII scanner
constexpr size_t kDenseCells = size_t{64} * 1024;  // transitions in the dense table (256 KiB)
constexpr uint32_t kNone = UINT32_MAX;

bool is_ws(unsigned char c) { return c == ' ' || c == '\t' || c == '\n' || c == '\v' || c == '\f' || c == '\r'; }
bool is_alnum(unsigned char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'); }
unsigned char lower(unsigned char c) { return (c >= 'A' && c <= 'Z') ? static_cast<unsigned char>(c + 32) : c; }

// What a UTF-8 sequence starting with a byte >= 0x80 means to the matcher.
enum class Seq : uint8_t {
  Other,     // an ordinary byte: matched exactly
  Space,     // Unicode whitespace: U+00A0, U+2000 to U+200A, U+202F, U+205F, U+3000
  Skip,      // zero-width: U+200B to U+200D, U+2060, U+FEFF
  NeedMore,  // p[0..n) is a proper prefix of a Space or Skip sequence
};

struct SeqLen {
  Seq kind;
  uint8_t len;  // bytes of a Space or Skip sequence
};

// p[0] >= 0x80, n >= 1. Allocation-free; looks at most 3 bytes.
SeqLen classify(const unsigned char* p, size_t n) {
  switch (p[0]) {
    case 0xC2:  // U+00A0: C2 A0
      if (n < 2) return {Seq::NeedMore, 0};
      return p[1] == 0xA0 ? SeqLen{Seq::Space, 2} : SeqLen{Seq::Other, 1};
    case 0xE2: {  // U+2000 to U+206F: E2 80..81 xx
      if (n < 2) return {Seq::NeedMore, 0};
      if (p[1] != 0x80 && p[1] != 0x81) return {Seq::Other, 1};
      if (n < 3) return {Seq::NeedMore, 0};
      const unsigned char b = p[2];
      if (p[1] == 0x80) {
        if (b >= 0x80 && b <= 0x8A) return {Seq::Space, 3};  // U+2000 to U+200A
        if (b >= 0x8B && b <= 0x8D) return {Seq::Skip, 3};   // U+200B to U+200D
        if (b == 0xAF) return {Seq::Space, 3};               // U+202F
        return {Seq::Other, 1};
      }
      if (b == 0x9F) return {Seq::Space, 3};  // U+205F
      if (b == 0xA0) return {Seq::Skip, 3};   // U+2060
      return {Seq::Other, 1};
    }
    case 0xE3:  // U+3000: E3 80 80
      if (n < 2) return {Seq::NeedMore, 0};
      if (p[1] != 0x80) return {Seq::Other, 1};
      if (n < 3) return {Seq::NeedMore, 0};
      return p[2] == 0x80 ? SeqLen{Seq::Space, 3} : SeqLen{Seq::Other, 1};
    case 0xEF:  // U+FEFF: EF BB BF
      if (n < 2) return {Seq::NeedMore, 0};
      if (p[1] != 0xBB) return {Seq::Other, 1};
      if (n < 3) return {Seq::NeedMore, 0};
      return p[2] == 0xBF ? SeqLen{Seq::Skip, 3} : SeqLen{Seq::Other, 1};
    default:
      return {Seq::Other, 1};
  }
}

// Normalised phrase, or empty when the phrase is only whitespace (and zero-width characters).
std::string normalise(std::string_view p) {
  std::string out;
  out.reserve(p.size());
  bool ws = false;
  const auto* b = reinterpret_cast<const unsigned char*>(p.data());
  for (size_t i = 0; i < p.size(); ++i) {
    const unsigned char c = b[i];
    if (c >= 0x80) {
      const SeqLen q = classify(b + i, p.size() - i);
      if (q.kind == Seq::Skip) {
        i += q.len - 1u;
        continue;
      }
      if (q.kind == Seq::Space) {
        i += q.len - 1u;
        ws = true;
        continue;
      }
    } else if (is_ws(c)) {
      ws = true;
      continue;
    }
    if (ws && !out.empty()) out.push_back(' ');
    ws = false;
    out.push_back(static_cast<char>(lower(c)));
  }
  return out;
}

}  // namespace

uint32_t Matcher::step(uint32_t s, uint8_t c) const {
  while (true) {
    if (s < dense_states_) return dense_[static_cast<size_t>(s) * classes_ + c];
    if (s == 0) return root_[c];  // only while build() runs
    for (uint32_t ch = first_child_[s]; ch != kNone; ch = next_sibling_[ch]) {
      if (edge_cls_[ch] == c) return ch;
    }
    s = fail_[s];
  }
}

Result<std::shared_ptr<const Matcher>> Matcher::build(const std::vector<std::string>& phrases) {
  if (phrases.size() > kMaxPhrases) return Status(Code::Invalid, "blocklist: more than 10000 phrases");
  std::vector<std::string> norm;
  norm.reserve(phrases.size());
  for (size_t i = 0; i < phrases.size(); ++i) {
    if (phrases[i].size() > kMaxPhraseBytes) {
      return Status(Code::Invalid, "blocklist: phrase " + std::to_string(i) + " is longer than 256 bytes");
    }
    norm.push_back(normalise(phrases[i]));
    if (norm.back().empty()) return Status(Code::Invalid, "blocklist: phrase " + std::to_string(i) + " is empty");
  }

  std::shared_ptr<Matcher> m(new Matcher());
  // Byte classes.
  std::array<bool, 256> used{};
  for (const std::string& p : norm) {
    for (char c : p) used[static_cast<unsigned char>(c)] = true;
  }
  m->cls_of_.assign(256, 0);
  uint32_t next = 1;
  for (int c = 0; c < 256; ++c) {
    if (used[static_cast<size_t>(c)]) m->cls_of_[static_cast<size_t>(c)] = static_cast<uint8_t>(next++);
  }
  // Text bytes map through lower() and whitespace collapsing before classification, so uppercase letters share the
  // class of their lowercase form here too.
  for (int c = 'A'; c <= 'Z'; ++c) m->cls_of_[static_cast<size_t>(c)] = m->cls_of_[static_cast<size_t>(c + 32)];
  m->classes_ = next;

  // Trie.
  auto new_state = [&](uint8_t cls, uint16_t depth) {
    m->first_child_.push_back(kNone);
    m->next_sibling_.push_back(kNone);
    m->fail_.push_back(0);
    m->dict_.push_back(kNone);
    m->edge_cls_.push_back(cls);
    m->depth_.push_back(depth);
    m->out_.push_back(-1);
    return static_cast<uint32_t>(m->out_.size() - 1);
  };
  size_t most = 1;  // reserve once: growing these step by step left as much freed memory behind as they hold
  for (const std::string& p : norm) most += p.size();
  m->first_child_.reserve(most);
  m->next_sibling_.reserve(most);
  m->fail_.reserve(most);
  m->dict_.reserve(most);
  m->edge_cls_.reserve(most);
  m->depth_.reserve(most);
  m->out_.reserve(most);
  new_state(0, 0);
  m->root_.assign(m->classes_, 0);
  for (size_t i = 0; i < norm.size(); ++i) {
    uint32_t s = 0;
    for (char b : norm[i]) {
      const uint8_t c = m->cls_of_[static_cast<unsigned char>(b)];
      uint32_t ch = s == 0 ? (m->root_[c] == 0 ? kNone : m->root_[c]) : kNone;
      if (s != 0) {
        for (uint32_t k = m->first_child_[s]; k != kNone; k = m->next_sibling_[k]) {
          if (m->edge_cls_[k] == c) {
            ch = k;
            break;
          }
        }
      }
      if (ch == kNone) {
        ch = new_state(c, static_cast<uint16_t>(m->depth_[s] + 1));
        m->next_sibling_[ch] = m->first_child_[s];
        m->first_child_[s] = ch;
        if (s == 0) m->root_[c] = ch;
      }
      s = ch;
    }
    if (m->out_[s] < 0) m->out_[s] = static_cast<int32_t>(i);
    m->max_len_ = std::max<uint32_t>(m->max_len_, static_cast<uint32_t>(norm[i].size()));
  }

  // Failure and dictionary links, breadth first.
  std::deque<uint32_t> q;
  for (uint32_t ch = m->first_child_[0]; ch != kNone; ch = m->next_sibling_[ch]) q.push_back(ch);
  std::vector<uint32_t> order;
  order.reserve(m->out_.size());
  while (!q.empty()) {
    const uint32_t s = q.front();
    q.pop_front();
    order.push_back(s);
    for (uint32_t ch = m->first_child_[s]; ch != kNone; ch = m->next_sibling_[ch]) {
      // dense_states_ is still 0, so step() follows failure links of shallower states (already set).
      m->fail_[ch] = s == 0 ? 0 : m->step(m->fail_[s], m->edge_cls_[ch]);
      const uint32_t f = m->fail_[ch];
      m->dict_[ch] = m->out_[f] >= 0 ? f : m->dict_[f];
      q.push_back(ch);
    }
  }

  // Renumber breadth first, so that the states near the root are the first ones.
  const size_t states = m->out_.size();
  std::vector<uint32_t> id(states, 0);
  for (size_t i = 0; i < order.size(); ++i) id[order[i]] = static_cast<uint32_t>(i + 1);
  const auto link = [&](uint32_t s) { return s == kNone ? kNone : id[s]; };
  const auto renumber = [&](auto& v, auto&& value) {
    std::remove_reference_t<decltype(v)> w(states);
    for (size_t s = 0; s < states; ++s) w[id[s]] = value(v[s]);
    v = std::move(w);
  };
  const auto same = [](auto x) { return x; };
  renumber(m->first_child_, link);
  renumber(m->next_sibling_, link);
  renumber(m->fail_, link);
  renumber(m->dict_, link);
  renumber(m->edge_cls_, same);
  renumber(m->depth_, same);
  renumber(m->out_, same);
  for (uint32_t& s : m->root_) s = id[s];

  const size_t rows = std::min(states, std::max<size_t>(1, kDenseCells / m->classes_));
  m->dense_.assign(rows * m->classes_, 0);
  std::copy(m->root_.begin(), m->root_.end(), m->dense_.begin());
  for (uint32_t s = 1; s < rows; ++s) {  // a failure target is shallower, so its row is ready
    uint32_t* row = &m->dense_[static_cast<size_t>(s) * m->classes_];
    const uint32_t* frow = &m->dense_[static_cast<size_t>(m->fail_[s]) * m->classes_];
    std::copy(frow, frow + m->classes_, row);
    for (uint32_t ch = m->first_child_[s]; ch != kNone; ch = m->next_sibling_[ch]) row[m->edge_cls_[ch]] = ch;
  }
  m->dense_states_ = static_cast<uint32_t>(rows);
  return std::shared_ptr<const Matcher>(std::move(m));
}

Result<std::vector<Hit>> Matcher::scan(std::string_view text) const {
  if (text.size() > kMaxTextBytes) return Status(Code::Invalid, "blocklist: input is larger than 16 MiB");
  // A non-owning shared_ptr: the StreamMatcher lives only inside this call.
  StreamMatcher sm(std::shared_ptr<const Matcher>(std::shared_ptr<const Matcher>(), this));
  Result<std::vector<Hit>> a = sm.feed(text);
  if (!a.is_ok()) return a;
  Result<std::vector<Hit>> b = sm.finish();
  if (!b.is_ok()) return b;
  std::vector<Hit> out = std::move(a).value();
  for (const Hit& h : b.value()) out.push_back(h);
  return out;
}

// ------------------------------------------------------------------ stream
StreamMatcher::StreamMatcher(std::shared_ptr<const Matcher> m, uint32_t max_hold) : m_(std::move(m)), ring_(kRing) {
  // Never below twice the longest phrase: a match written with two-byte whitespace (\r\n) still fits.
  if (max_hold != 0) max_hold_ = std::max(max_hold, m_ != nullptr ? 2 * m_->max_len_ : 0u);
}

void StreamMatcher::push(uint8_t nb, uint64_t offset, std::vector<Hit>& out) {
  const bool alnum = is_alnum(nb);
  // Hits that ended at the previous normalised byte need this byte to be a boundary.
  if (!pending_.empty()) {
    if (!alnum) {
      for (const Hit& h : pending_) out.push_back(h);
    }
    pending_.clear();
  }
  const uint64_t j = n_norm_++;
  ring_[j % kRing] = Norm{offset, alnum};
  state_ = m_->step(state_, m_->cls_of_[nb]);
  for (uint32_t u = m_->out_[state_] >= 0 ? state_ : m_->dict_[state_]; u != kNone; u = m_->dict_[u]) {
    const uint64_t len = m_->depth_[u];
    const uint64_t b = j + 1 - len;
    if (b > 0 && ring_[(b - 1) % kRing].alnum) continue;  // no boundary before the hit
    pending_.push_back(Hit{ring_[b % kRing].offset, offset + 1, static_cast<uint32_t>(m_->out_[u])});
  }
}

size_t StreamMatcher::run(const unsigned char* p, size_t n, uint64_t base, bool final, std::vector<Hit>& out) {
  for (size_t i = 0; i < n; ++i) {
    const unsigned char c = p[i];
    if (c < 0x80) {
      if (is_ws(c)) {
        if (!in_ws_) push(' ', base + i, out);
        in_ws_ = true;
        continue;
      }
      in_ws_ = false;
      push(lower(c), base + i, out);
      continue;
    }
    const SeqLen q = classify(p + i, n - i);
    switch (q.kind) {
      case Seq::NeedMore:
        if (!final) return i;
        [[fallthrough]];
      case Seq::Other:
        in_ws_ = false;
        push(c, base + i, out);
        break;
      case Seq::Space:
        if (!in_ws_) push(' ', base + i, out);
        in_ws_ = true;
        i += q.len - 1u;
        break;
      case Seq::Skip:
        i += q.len - 1u;
        break;
    }
  }
  return n;
}

Result<std::vector<Hit>> StreamMatcher::feed(std::string_view chunk) {
  if (done_) return Status(Code::Invalid, "blocklist: stream already finished");
  if (m_ == nullptr) return Status(Code::Invalid, "blocklist: no matcher");
  std::vector<Hit> out;
  const auto* p = reinterpret_cast<const unsigned char*>(chunk.data());
  const size_t n = chunk.size();
  size_t start = 0;
  if (carry_n_ > 0) {
    // Finish the sequence cut at the end of the last chunk: the carry plus up to 3 bytes of this one.
    unsigned char tmp[6];
    const size_t k = carry_n_;
    std::memcpy(tmp, carry_, k);
    const size_t take = std::min<size_t>(3, n);
    if (take > 0) std::memcpy(tmp + k, p, take);
    const size_t used = run(tmp, k + take, total_ - k, false, out);
    carry_n_ = 0;
    if (used < k) {  // still incomplete: this chunk is shorter than the rest of the sequence
      carry_n_ = static_cast<uint8_t>(k + take - used);
      std::memcpy(carry_, tmp + used, carry_n_);
      total_ += n;
      return out;
    }
    start = used - k;
  }
  const size_t used = run(p + start, n - start, total_ + start, false, out);
  if (used < n - start) {
    carry_n_ = static_cast<uint8_t>(n - start - used);
    std::memcpy(carry_, p + start + used, carry_n_);
  }
  total_ += n;
  return out;
}

Result<std::vector<Hit>> StreamMatcher::finish() {
  if (done_) return Status(Code::Invalid, "blocklist: stream already finished");
  done_ = true;
  std::vector<Hit> out;
  if (carry_n_ > 0 && m_ != nullptr) {  // an incomplete sequence at the end: ordinary bytes
    run(carry_, carry_n_, total_ - carry_n_, true, out);
    carry_n_ = 0;
  }
  for (const Hit& h : pending_) out.push_back(h);
  pending_.clear();
  return out;
}

uint32_t StreamMatcher::lookahead() const {
  if (m_ == nullptr) return 0;
  uint64_t earliest = total_ - carry_n_;
  if (n_norm_ > 0) {
    const uint64_t depth = m_->depth_[state_];
    if (depth > 0) earliest = std::min(earliest, ring_[(n_norm_ - depth) % kRing].offset);
  }
  for (const Hit& h : pending_) earliest = std::min(earliest, h.begin);
  uint64_t la = total_ - earliest;
  if (max_hold_ != 0 && la > max_hold_) la = max_hold_;
  return static_cast<uint32_t>(la);
}

}  // namespace epigram::blocklist
