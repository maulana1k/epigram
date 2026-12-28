// Blocklist matcher: finds listed phrases in UTF-8 text with an Aho-Corasick automaton
// (decision R4).
//
// Matching rules:
//   - ASCII case-insensitive. Bytes >= 0x80 match exactly (no Unicode case folding).
//   - Whole words: the byte before a hit and the byte after it must not be an ASCII letter or digit (start and end
//     of the text count as boundaries; bytes >= 0x80 are boundaries, as in the PII scanner).
//   - A whitespace run in a phrase matches any whitespace run in the text. Whitespace is ASCII space, \t, \n, \v,
//     \f, \r and the UTF-8 forms of U+00A0, U+2000 to U+200A, U+202F, U+205F and U+3000. Leading and trailing
//     whitespace of a phrase is ignored.
//   - Zero-width characters (U+200B to U+200D, U+2060, U+FEFF) are skipped in phrases and text: "zor<U+200B>bex"
//     matches "zorbex". A hit may contain them; they are neither letters nor boundaries.
//   Known limits: punctuation inside a word is not skipped ("z-o-r-b-e-x" does not match "zorbex"), and a non-ASCII
//   letter next to a hit is a boundary ("caf" matches inside "cafe" written with U+00E9).
// Limits: at most kMaxPhrases phrases of 1 to kMaxPhraseBytes bytes each (counted before whitespace is trimmed);
// a phrase that is empty after trimming, too long, or a list that is too long makes build() return Invalid.
// Phrases equal after normalisation report the index of the first one.
//
// Thread-safety: a Matcher is immutable after build() and may be shared by any number of threads. A StreamMatcher
// belongs to one stream (not thread-safe). No global state.
#pragma once

#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <string_view>
#include <vector>

#include "epigram/result.hpp"

namespace epigram::blocklist {

inline constexpr size_t kMaxPhrases = 10000;
inline constexpr size_t kMaxPhraseBytes = 256;

// Byte offsets into the text (scan) or the stream (StreamMatcher), end exclusive; phrase indexes the build() list.
struct Hit {
  uint64_t begin;
  uint64_t end;
  uint32_t phrase;
};

class StreamMatcher;

class Matcher {
 public:
  static Result<std::shared_ptr<const Matcher>> build(const std::vector<std::string>& phrases);
  // Every hit, ordered by end offset (then longer phrase first). Text longer than 16 MiB returns Invalid.
  Result<std::vector<Hit>> scan(std::string_view text) const;
  // Longest phrase after normalisation (whitespace runs count as one byte).
  uint32_t max_phrase_bytes() const { return max_len_; }

  Matcher(const Matcher&) = delete;
  Matcher& operator=(const Matcher&) = delete;

 private:
  friend class StreamMatcher;
  Matcher() = default;
  uint32_t step(uint32_t state, uint8_t cls) const;

  std::vector<uint8_t> cls_of_;     // 256 entries: byte -> class (0 = byte in no phrase)
  uint32_t classes_ = 1;
  std::vector<uint32_t> dense_;     // dense_states_ x classes transitions: the states nearest to the root
  uint32_t dense_states_ = 0;       // states below this number have a row in dense_
  std::vector<uint32_t> root_;      // root row (classes entries), always present
  std::vector<uint32_t> first_child_, next_sibling_, fail_, dict_;
  std::vector<uint8_t> edge_cls_;   // class of the edge into each state
  std::vector<uint16_t> depth_;     // normalised length of the path to each state
  std::vector<int32_t> out_;        // phrase index ending at the state, or -1
  uint32_t max_len_ = 0;
};

// Streams one text through a shared Matcher. A hit is returned once the byte after it is known (or by finish()).
// max_hold caps lookahead(): 0 means no cap; otherwise lookahead() is at most max(max_hold, 2 x max_phrase_bytes())
// bytes. Without a cap, a partial match followed by a long whitespace run would be held back without bound (the run
// counts as one byte in the automaton but every byte of it is held). Past the cap the caller releases the oldest held
// bytes; matching goes on, so a hit that completes later is still reported, with a begin offset that may lie in text
// already released.
class StreamMatcher {
 public:
  explicit StreamMatcher(std::shared_ptr<const Matcher> m, uint32_t max_hold = 0);
  Result<std::vector<Hit>> feed(std::string_view chunk);
  // End of stream: returns the hits that waited for the byte after them. Afterwards feed() and finish() are Invalid.
  Result<std::vector<Hit>> finish();
  // Bytes at the end of the stream that may still belong to a hit: the caller must hold them back.
  uint32_t lookahead() const;

 private:
  struct Norm {
    uint64_t offset;  // stream offset of the byte (first byte of a whitespace run)
    bool alnum;
  };
  static constexpr size_t kRing = 512;  // > 2 x kMaxPhraseBytes

  void push(uint8_t norm_byte, uint64_t offset, std::vector<Hit>& out);
  // Normalises p[0..n) (stream offsets from base) into push(). Returns the bytes consumed: all of them, or (when not
  // final) up to an incomplete multi-byte sequence at the end that could still become whitespace or zero-width.
  size_t run(const unsigned char* p, size_t n, uint64_t base, bool final, std::vector<Hit>& out);

  std::shared_ptr<const Matcher> m_;
  uint32_t state_ = 0;
  uint64_t n_norm_ = 0;     // normalised bytes so far
  uint64_t total_ = 0;      // stream bytes so far
  uint32_t max_hold_ = 0;   // 0 = no cap
  bool in_ws_ = false;
  bool done_ = false;
  uint8_t carry_n_ = 0;     // bytes of an incomplete sequence at the end of the last chunk (at most 2)
  unsigned char carry_[3] = {};
  std::vector<Norm> ring_;  // kRing entries, index = normalised position % kRing
  std::vector<Hit> pending_;  // hits waiting for the byte after them
};

}  // namespace epigram::blocklist
