// PII scanner: finds personal data and secrets in UTF-8 text with hand-written detectors (no std::regex).
// See decisions A4 and R3, and decision R4 for the streaming scanner and the strict card and NPWP detectors.
//
// Detectors (each one is a structural check, see core/src/pii.cpp for the exact rules):
//   email   local@domain.tld (ASCII only)
//   phone   Indonesian mobile in +62, 62 and 08 forms; E.164 international (+ and 8 to 15 digits)
//   card    13 to 19 digits with a known card network prefix that pass the Luhn check (prefix table UNVERIFIED)
//   nik     16 digits: region code, birth date DDMMYY (day + 40 for women), serial. UNVERIFIED rule, no checksum
//   npwp    99.999.999.9-999.999, or 15 plain digits after the keyword "NPWP" (32 bytes window). UNVERIFIED rule
//   iban    country letters, check digits, BBAN; mod-97 check
//   secret  provider key prefixes (the F502 list), 16 or more key characters
//
// Limits: only these formats are found. The scanner is not a guarantee of anonymisation.
// Thread-safety: pure functions with no global state; safe to call from any thread.
#pragma once

#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

#include "epigram/result.hpp"

namespace epigram::pii {

enum class Kind : uint8_t { Email = 1, Phone = 2, Card = 3, Nik = 4, Npwp = 5, Iban = 6, Secret = 7 };

// UTF-8 byte offsets into the scanned text, end exclusive.
struct Span {
  uint32_t begin;
  uint32_t end;
  Kind kind;
};

// Bit (kind - 1) enables a detector. Bits outside 0x7F are Invalid.
struct ScanConfig {
  uint32_t kinds_mask = 0x7F;
};

// Largest accepted input: 16 MiB. Longer inputs return Invalid.
inline constexpr size_t kMaxInputBytes = size_t{16} * 1024 * 1024;

// Spans sorted by begin, never overlapping. Overlapping candidates: the longest span wins, then the lower Kind.
// Invalid UTF-8 is allowed: invalid bytes never belong to a match and never move offsets.
Result<std::vector<Span>> scan(std::string_view text, const ScanConfig& cfg);

// Replaces every span with its placeholder (<EMAIL>, <PHONE>, <CARD>, <NIK>, <NPWP>, <IBAN>, <SECRET>).
// When found is not null it receives the spans (offsets into the input text).
Result<std::string> redact(std::string_view text, const ScanConfig& cfg, std::vector<Span>* found = nullptr);

// "email", "phone", "card", "nik", "npwp", "iban", "secret"; "" for a value outside the enum.
std::string_view kind_name(Kind k);

// ------------------------------------------------------------------ streaming
// max_holdback: 64 to 4096 bytes (the [guard] max_holdback_bytes range); outside it feed() returns Invalid.
struct StreamConfig {
  ScanConfig scan;
  uint32_t max_holdback = 512;
};

// Feeds the chunks of one stream and returns the text that is safe to release, already redacted.
//
// Dynamic hold-back, aware of the enabled detectors (ScanConfig::kinds_mask): text is held only while it could still
// be part of a match of an enabled detector. When no enabled detector could have a match that includes the last
// byte known so far, everything is released at once. Otherwise text is released up to the last "break", a byte
// boundary that no match of an enabled detector can cross. A hard break is two adjacent bytes that never sit next to
// each other inside such a match (for example a letter and a comma, or a space and a lowercase letter); it is used
// as soon as the byte after it arrives. A soft break is a space inside a run that could hold a phone, card or IBAN
// (the only kinds with spaces, all at most 46 bytes long): it is used once 96 more bytes are known and no candidate
// contains it. What stays held: with e-mail on, the trailing word (it may be a local part); with phone, card, NIK or
// NPWP on, trailing digits, '+' and digit groups; with IBAN on, trailing uppercase or digit groups; with secret on,
// a trailing token that is, or starts with, a provider key prefix (for example "s", "sk-", "AKIA", "ghp_", "xox").
// With only the secret detector on (the default output guard), "Hello wor" is released whole.
//
// Equivalence: for every split of a text into chunks, concat(feed(c_i)...) + finish() == redact(text), as long as
// the held text never exceeds max_holdback. Past the cap the scanner fails closed: it scans the held text as if the
// stream ended there; a match still open at the cap is masked as its kind, from the earliest candidate that overlaps
// it, and the rest of its run (up to the next hard break) is dropped; otherwise the held text is released except its last min(80, max_holdback - 16) bytes, or
// from the start of a possible e-mail local part (up to 72 bytes) when that comes earlier.
// held_bytes() is at most max_holdback after every call. A chunk longer than max_holdback is fed in pieces of at
// most max_holdback bytes (one more chunking of the same text), so the work of one call stays linear in its size.
//
// Spans (found) carry stream byte offsets; a span masked at the cap ends at the last byte held at that moment.
// Streams longer than 4 GiB return Invalid (offsets are 32-bit). Pure per instance, no global state, not
// thread-safe (one instance per stream). After finish() the instance only returns Invalid.
class StreamScanner {
 public:
  explicit StreamScanner(const StreamConfig& cfg);
  Result<std::string> feed(std::string_view chunk, std::vector<Span>* found = nullptr);
  Result<std::string> finish(std::vector<Span>* found = nullptr);
  uint32_t held_bytes() const;

 private:
  Status release(std::string& out, std::vector<Span>* found, bool final);
  void emit(std::string& out, std::vector<Span>* found, size_t upto, const std::vector<Span>& spans);
  void drop_front(size_t n);
  void feed_piece(std::string_view piece);
  size_t run_start(size_t at);  // start of the run of overlapping candidates (cand_) around window offset at

  StreamConfig cfg_;
  std::string win_;        // context (up to 64 released bytes) followed by the held bytes
  size_t ctx_ = 0;         // bytes of win_ that are context
  uint64_t base_ = 0;      // stream offset of win_[ctx_]
  uint64_t total_ = 0;     // bytes fed so far
  bool swallow_ = false;   // dropping the rest of a run masked at the cap
  unsigned char last_ = 0; // last byte dropped while swallowing
  bool done_ = false;
  std::vector<Span> cand_;  // scratch: candidates of the current call
  std::vector<Span> sorted_;   // scratch: cand_ sorted by begin (run_start)
  std::vector<int32_t> cover_; // scratch: candidates crossing each held position (soft breaks with many candidates)
};

}  // namespace epigram::pii
