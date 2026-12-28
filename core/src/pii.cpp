// PII scanner: streaming, with strict card and NPWP rules (decision R4). Hand-written detectors, one pass over
// the bytes.
//
// How it works: a single loop visits every byte. At a byte that can start a match (a digit or '+' at a word
// boundary, an '@', an uppercase letter at a boundary, a secret prefix at a token boundary) the matching
// detectors run and add candidate spans. Every detector reads a bounded number of bytes from its start, so a scan
// is linear in the input. Candidates are then resolved: overlapping candidates form a cluster, and inside a
// cluster the longest span wins, then the lower Kind.
//
// Only ASCII bytes take part in a match. Bytes >= 0x80 (multi-byte UTF-8 or invalid bytes) are word
// boundaries, so text in any script may sit right next to a match and invalid bytes never shift offsets.
//
// Detector rules (implementation choices are marked "rule:"):
//   email   local part [A-Za-z0-9._%+-]{1,64} (no leading, trailing or double dot), '@', two or more domain labels
//           [A-Za-z0-9-]{1,63} (no leading or trailing '-'), domain at most 253 bytes, last label letters only and
//           at least 2 long. ASCII only: internationalised addresses are not found.
//   phone   Indonesian mobile: "08" or "62" followed by a national number that starts with 8 and has 9 to 12 digits.
//           With a '+' (E.164, which covers "+62"): first digit 1-9, 8 to 15 digits. rule: digit groups of 2 or more
//           (1 or more after '+') separated by one ' ', '-' or '.'; after '+' a group may be in parentheses.
//   card    13 to 19 digits that start with a known card network prefix and pass Luhn. rule: one contiguous run, or
//           groups of 3 or more digits separated by one consistent ' ' or '-'. Numbers that fail Luhn, or that start
//           with another prefix, are not cards. Prefixes (kCardPrefixes below, widely published IIN ranges,
//           UNVERIFIED against an official source): Visa 4; Mastercard 51-55 and 2221-2720; American Express 34
//           and 37; Discover 6011, 644-649 and 65; JCB 3528-3589; UnionPay 62. Lengths per network are not checked.
//   nik     UNVERIFIED (the structure facts are not checked against an official source).
//           Exactly 16 contiguous digits: province (first digit 1-9), regency (not 00), district (not 00), birth
//           date DDMMYY where DD is 01-31, or 41-71 for women (day + 40), MM 01-12 and the day fits the month
//           (29 February allowed), then a 4-digit serial that is not 0000. NIK has no checksum, so any 16-digit
//           number with this shape matches (documented false positives).
//   npwp    UNVERIFIED. The dotted form 99.999.999.9-999.999 anywhere, or 15 contiguous digits
//           only when the keyword "NPWP" (ASCII case-insensitive, a whole word) ends at most 32 bytes before the
//           first digit. A bare 15-digit number without the keyword is not an NPWP
//           (accepted risk, decision R4). 16-digit NPWP numbers are not handled separately.
//   iban    two uppercase letters, two digits, then uppercase letters or digits, 15 to 34 characters in total,
//           contiguous or in groups of 4 separated by one space (last group 1 to 4); ISO 7064 mod-97 must be 1.
//           rule: country codes and per-country lengths are not checked.
//   secret  a token of [A-Za-z0-9_-] that starts with a provider key prefix from F502 (sk-, sk-ant-, sk_live_,
//           rk_live_, AKIA, AIza, ghp_, gho_, github_pat_, glpat-, xox) and is at least 16 bytes long, the same
//           minimum length as F502.
//
// Number detectors need a word boundary before the first digit: not an ASCII letter or digit, and not a '.' or
// ',' that follows a digit (so the digits after a decimal point never start a match). The byte after a match
// must not be an ASCII letter or digit.
#include "epigram/pii.hpp"

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <set>
#include <utility>

namespace epigram::pii {
namespace {

// ------------------------------------------------------------------ character classes
enum : uint8_t {
  kDigit = 1u << 0,
  kUpper = 1u << 1,
  kLower = 1u << 2,
  kKey = 1u << 3,    // secret token byte: [A-Za-z0-9_-]
  kLocal = 1u << 4,  // email local part byte: [A-Za-z0-9._%+-]
  kLabel = 1u << 5,  // domain label byte: [A-Za-z0-9-]
};
constexpr uint8_t kAlnum = kDigit | kUpper | kLower;

constexpr std::array<uint8_t, 256> make_classes() {
  std::array<uint8_t, 256> t{};
  for (int c = 0; c < 256; ++c) {
    uint8_t v = 0;
    if (c >= '0' && c <= '9') v |= kDigit;
    if (c >= 'A' && c <= 'Z') v |= kUpper;
    if (c >= 'a' && c <= 'z') v |= kLower;
    if ((v & kAlnum) != 0 || c == '_' || c == '-') v |= kKey;
    if ((v & kAlnum) != 0 || c == '.' || c == '_' || c == '%' || c == '+' || c == '-') v |= kLocal;
    if ((v & kAlnum) != 0 || c == '-') v |= kLabel;
    t[static_cast<size_t>(c)] = v;
  }
  return t;
}
constexpr std::array<uint8_t, 256> kClass = make_classes();  // constant table, not mutable state

// Read-only view of the input with bounds-checked class tests (out of range counts as a boundary).
struct Text {
  const unsigned char* p;
  size_t n;

  bool is(size_t i, uint8_t cls) const { return i < n && (kClass[p[i]] & cls) != 0; }
  unsigned char at(size_t i) const { return i < n ? p[i] : 0; }
  bool digit(size_t i) const { return is(i, kDigit); }
  bool alnum(size_t i) const { return is(i, kAlnum); }
  // The byte after a match: end of input or not an ASCII letter or digit.
  bool right_ok(size_t i) const { return !alnum(i); }
};

constexpr uint32_t bit(Kind k) { return 1u << (static_cast<unsigned>(k) - 1u); }

using Cand = Span;  // a candidate span, before overlaps are resolved

void add(std::vector<Cand>& out, size_t b, size_t e, Kind k) {
  out.push_back(Cand{static_cast<uint32_t>(b), static_cast<uint32_t>(e), k});
}

// ------------------------------------------------------------------ email
// Called at an '@' at position at.
void try_email(const Text& t, size_t at, std::vector<Cand>& out) {
  constexpr size_t kMaxLocal = 64;
  constexpr size_t kMaxDomain = 253;
  constexpr size_t kMaxLabel = 63;
  size_t b = at;
  while (b > 0 && t.is(b - 1, kLocal)) {
    --b;
    if (at - b > kMaxLocal + 8) return;  // a run this long is not an address (bounded back scan)
  }
  while (b < at && t.p[b] == '.') ++b;  // leading dots belong to the text before the address
  if (b == at || at - b > kMaxLocal || t.p[at - 1] == '.') return;
  for (size_t i = b + 1; i < at; ++i) {
    if (t.p[i] == '.' && t.p[i - 1] == '.') return;
  }
  // Domain: labels separated by single dots; a dot not followed by a label byte ends the domain.
  size_t i = at + 1;
  size_t labels = 0;
  size_t last_begin = 0;
  size_t last_end = 0;
  while (true) {
    const size_t lb = i;
    while (t.is(i, kLabel)) {
      ++i;
      if (i - (at + 1) > kMaxDomain) return;
    }
    if (i == lb) break;
    if (i - lb > kMaxLabel || t.p[lb] == '-' || t.p[i - 1] == '-') return;
    ++labels;
    last_begin = lb;
    last_end = i;
    if (t.at(i) == '.' && t.is(i + 1, kLabel)) {
      ++i;
      continue;
    }
    break;
  }
  if (labels < 2 || last_end - last_begin < 2) return;
  for (size_t k = last_begin; k < last_end; ++k) {
    if (!t.is(k, kUpper | kLower)) return;
  }
  if (t.at(last_end) == '_') return;  // "a@b.com_x" is an identifier, not an address
  add(out, b, last_end, Kind::Email);
}

// ------------------------------------------------------------------ digit groups
struct Group {
  uint32_t begin;
  uint32_t end;
  char sep_before;  // 0 for the first group
};
constexpr size_t kMaxGroups = 10;

struct Groups {
  std::array<Group, kMaxGroups> g{};
  size_t count = 0;
};

bool is_sep(unsigned char c) { return c == ' ' || c == '-' || c == '.'; }

// Digit groups from a digit at start, joined by one separator byte. Stops after max_digits digits.
Groups read_groups(const Text& t, size_t start, size_t max_digits) {
  Groups gs;
  size_t i = start;
  size_t digits = 0;
  char sep = 0;
  while (gs.count < kMaxGroups) {
    const size_t b = i;
    while (t.digit(i)) ++i;
    digits += i - b;
    gs.g[gs.count++] = Group{static_cast<uint32_t>(b), static_cast<uint32_t>(i), sep};
    if (digits > max_digits) break;
    if (is_sep(t.at(i)) && t.digit(i + 1)) {
      sep = static_cast<char>(t.p[i]);
      ++i;
      continue;
    }
    break;
  }
  return gs;
}

// ------------------------------------------------------------------ card (Luhn)
bool luhn(const Text& t, const Groups& gs, size_t k) {
  // Walk the digits of the first k groups from the right.
  unsigned sum = 0;
  bool dbl = false;
  for (size_t gi = k; gi-- > 0;) {
    for (uint32_t i = gs.g[gi].end; i-- > gs.g[gi].begin;) {
      unsigned d = static_cast<unsigned>(t.p[i] - '0');
      if (dbl) {
        d *= 2;
        if (d > 9) d -= 9;
      }
      sum += d;
      dbl = !dbl;
    }
  }
  return sum % 10 == 0;
}

// Card network prefixes as [low, high] ranges of the leading `digits` digits. Widely published IIN ranges, UNVERIFIED
// against an official source; no citation is claimed.
struct CardPrefix {
  uint16_t low;
  uint16_t high;
  uint8_t digits;
};
constexpr std::array<CardPrefix, 9> kCardPrefixes = {{
    {4, 4, 1},          // Visa
    {51, 55, 2},        // Mastercard
    {2221, 2720, 4},    // Mastercard
    {34, 34, 2},        // American Express
    {37, 37, 2},        // American Express
    {6011, 6011, 4},    // Discover
    {644, 649, 3},      // Discover
    {65, 65, 2},        // Discover
    {3528, 3589, 4},    // JCB
}};
constexpr CardPrefix kUnionPay = {62, 62, 2};  // UnionPay

bool card_network(const Text& t, const Groups& gs) {
  unsigned lead[4] = {0, 0, 0, 0};  // lead[n - 1]: the first n digits as a number
  unsigned v = 0;
  size_t n = 0;
  for (size_t gi = 0; gi < gs.count && n < 4; ++gi) {
    for (uint32_t i = gs.g[gi].begin; i < gs.g[gi].end && n < 4; ++i) {
      v = v * 10u + static_cast<unsigned>(t.p[i] - '0');
      lead[n++] = v;
    }
  }
  auto in = [&](const CardPrefix& c) { return n >= c.digits && lead[c.digits - 1] >= c.low && lead[c.digits - 1] <= c.high; };
  for (const CardPrefix& c : kCardPrefixes) {
    if (in(c)) return true;
  }
  return in(kUnionPay);
}

void try_card(const Text& t, const Groups& gs, std::vector<Cand>& out) {
  if (!card_network(t, gs)) return;
  size_t digits = 0;
  size_t best = 0;
  for (size_t k = 1; k <= gs.count; ++k) {
    const Group& g = gs.g[k - 1];
    const size_t len = g.end - g.begin;
    digits += len;
    if (digits > 19) break;
    if (k >= 2) {
      if (g.sep_before != ' ' && g.sep_before != '-') break;
      if (g.sep_before != gs.g[1].sep_before) break;  // one consistent separator
      if (len < 3 || gs.g[0].end - gs.g[0].begin < 3) break;
    }
    if (digits >= 13 && t.right_ok(g.end) && luhn(t, gs, k)) best = k;
  }
  if (best != 0) add(out, gs.g[0].begin, gs.g[best - 1].end, Kind::Card);
}

// ------------------------------------------------------------------ nik (UNVERIFIED rule, see the file comment)
unsigned two(const unsigned char* p) { return static_cast<unsigned>(p[0] - '0') * 10u + static_cast<unsigned>(p[1] - '0'); }

bool nik_shape(const unsigned char* d) {
  if (d[0] == '0') return false;                      // province
  if (two(d + 2) == 0 || two(d + 4) == 0) return false;  // regency, district
  unsigned day = two(d + 6);
  if (day > 40) day -= 40;  // women: day + 40
  const unsigned month = two(d + 8);
  if (month < 1 || month > 12 || day < 1) return false;
  static constexpr std::array<unsigned, 12> kDays = {31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
  if (day > kDays[month - 1]) return false;
  return !(d[12] == '0' && d[13] == '0' && d[14] == '0' && d[15] == '0');  // serial
}

// ------------------------------------------------------------------ npwp (UNVERIFIED rule, see the file comment)
void try_npwp_dotted(const Text& t, const Groups& gs, std::vector<Cand>& out) {
  static constexpr std::array<uint32_t, 6> kLen = {2, 3, 3, 1, 3, 3};
  static constexpr std::array<char, 6> kSep = {0, '.', '.', '.', '-', '.'};
  if (gs.count < 6) return;
  for (size_t i = 0; i < 6; ++i) {
    if (gs.g[i].end - gs.g[i].begin != kLen[i] || gs.g[i].sep_before != kSep[i]) return;
  }
  if (!t.right_ok(gs.g[5].end)) return;
  if (t.at(gs.g[5].end) == '.' && t.digit(gs.g[5].end + 1)) return;  // longer dotted number
  add(out, gs.g[0].begin, gs.g[5].end, Kind::Npwp);
}

// The keyword "NPWP" (ASCII case-insensitive, whole word) ends at most kNpwpWindow bytes before start.
constexpr size_t kNpwpWindow = 32;

bool npwp_keyword_before(const Text& t, size_t start) {
  const size_t lo = start > kNpwpWindow ? start - kNpwpWindow : 0;
  for (size_t e = std::max<size_t>(lo, 4); e < start; ++e) {  // e: the byte after the keyword
    const size_t b = e - 4;
    if ((t.p[b] | 0x20u) == 'n' && (t.p[b + 1] | 0x20u) == 'p' && (t.p[b + 2] | 0x20u) == 'w' &&
        (t.p[b + 3] | 0x20u) == 'p' && (b == 0 || !t.alnum(b - 1)) && !t.alnum(e)) {
      return true;
    }
  }
  return false;
}

// ------------------------------------------------------------------ phone
// Groups for phones: like read_groups, but after '+' a group may be wrapped in parentheses: "+1 (555) 010-0199".
struct PhoneScan {
  std::array<uint32_t, kMaxGroups> group_end{};  // byte after each group (after ')' when wrapped)
  std::array<uint32_t, kMaxGroups> digits_upto{};
  std::array<uint32_t, kMaxGroups> group_len{};
  size_t count = 0;
};

PhoneScan read_phone(const Text& t, size_t start, bool parens) {
  PhoneScan ps;
  size_t i = start;
  uint32_t digits = 0;
  while (ps.count < kMaxGroups) {
    bool wrapped = false;
    if (parens && ps.count > 0 && t.at(i) == '(') {
      wrapped = true;
      ++i;
    }
    const size_t b = i;
    while (t.digit(i)) ++i;
    if (i == b) break;
    if (wrapped) {
      if (t.at(i) != ')') break;
      ++i;
    }
    digits += static_cast<uint32_t>(i - b - (wrapped ? 1 : 0));
    ps.group_end[ps.count] = static_cast<uint32_t>(i);
    ps.group_len[ps.count] = static_cast<uint32_t>(i - b - (wrapped ? 1 : 0));
    ps.digits_upto[ps.count] = digits;
    ++ps.count;
    if (digits > 15) break;
    // Next group: one separator, or none after a ')' ("(555)010"), or '(' straight after a separator.
    const unsigned char c = t.at(i);
    if (is_sep(c) && (t.digit(i + 1) || (parens && t.at(i + 1) == '('))) {
      ++i;
      continue;
    }
    if (wrapped && t.digit(i)) continue;
    if (parens && c == '(') continue;
    break;
  }
  return ps;
}

// Indonesian national number rule: starts with 8, 9 to 12 digits.
bool id_mobile(const Text& t, size_t nsn_first_digit_pos, uint32_t nsn_digits) {
  return t.at(nsn_first_digit_pos) == '8' && nsn_digits >= 9 && nsn_digits <= 12;
}

// Byte position of the n-th digit (0-based) at or after start; used to find the national number's first digit.
size_t nth_digit(const Text& t, size_t start, uint32_t n) {
  size_t i = start;
  uint32_t seen = 0;
  while (i < t.n) {
    if (t.digit(i)) {
      if (seen == n) return i;
      ++seen;
    }
    ++i;
  }
  return t.n;
}

// "08..." or "62..." at a digit boundary.
void try_phone_national(const Text& t, size_t start, std::vector<Cand>& out) {
  const unsigned char c0 = t.at(start);
  const unsigned char c1 = t.at(start + 1);
  uint32_t prefix = 0;
  if (c0 == '0' && c1 == '8') {
    prefix = 1;
  } else if (c0 == '6' && c1 == '2') {
    prefix = 2;
  } else {
    return;
  }
  const PhoneScan ps = read_phone(t, start, false);
  size_t best = 0;
  for (size_t k = 1; k <= ps.count; ++k) {
    if (ps.group_len[k - 1] < 2) break;
    const uint32_t d = ps.digits_upto[k - 1];
    if (d <= prefix) continue;
    if (!t.right_ok(ps.group_end[k - 1])) continue;
    if (id_mobile(t, nth_digit(t, start, prefix), d - prefix)) best = k;
  }
  if (best != 0) add(out, start, ps.group_end[best - 1], Kind::Phone);
}

// '+' followed by a digit 1-9: E.164, 8 to 15 digits (covers the +62 form, mobile and landline).
void try_phone_plus(const Text& t, size_t plus, std::vector<Cand>& out) {
  const unsigned char c = t.at(plus + 1);
  if (c < '1' || c > '9') return;
  const PhoneScan ps = read_phone(t, plus + 1, true);
  size_t best = 0;
  for (size_t k = 1; k <= ps.count; ++k) {
    const uint32_t d = ps.digits_upto[k - 1];
    if (d > 15) break;
    if (d >= 8 && t.right_ok(ps.group_end[k - 1])) best = k;
  }
  if (best != 0) add(out, plus, ps.group_end[best - 1], Kind::Phone);
}

// ------------------------------------------------------------------ iban (mod-97)
unsigned mod97_char(unsigned r, unsigned char ch) {
  if (ch >= '0' && ch <= '9') return (r * 10u + static_cast<unsigned>(ch - '0')) % 97u;
  const unsigned v = static_cast<unsigned>(ch - 'A') + 10u;  // A=10 ... Z=35
  return (r * 100u + v) % 97u;
}

bool iban_char(const Text& t, size_t i) { return t.is(i, kUpper | kDigit); }

// chars holds byte positions of the IBAN characters (separators skipped), in order.
bool iban_valid(const Text& t, const uint32_t* chars, size_t len) {
  if (len < 15 || len > 34) return false;
  unsigned r = 0;
  for (size_t i = 4; i < len; ++i) r = mod97_char(r, t.p[chars[i]]);
  for (size_t i = 0; i < 4; ++i) r = mod97_char(r, t.p[chars[i]]);
  return r == 1;
}

void try_iban(const Text& t, size_t start, std::vector<Cand>& out) {
  if (!(t.is(start + 1, kUpper) && t.digit(start + 2) && t.digit(start + 3))) return;
  std::array<uint32_t, 40> chars{};
  // Contiguous form: the whole run of [A-Z0-9].
  size_t i = start;
  while (iban_char(t, i) && i - start < 35) ++i;
  if (i - start >= 15 && i - start <= 34 && t.right_ok(i)) {
    for (size_t k = 0; k < i - start; ++k) chars[k] = static_cast<uint32_t>(start + k);
    if (iban_valid(t, chars.data(), i - start)) add(out, start, i, Kind::Iban);
    return;
  }
  // Grouped form: "CCdd XXXX XXXX ... X".
  if (i - start != 4 || t.at(start + 4) != ' ') return;
  size_t len = 0;
  std::array<uint32_t, 10> ends{};      // byte after each group
  std::array<uint32_t, 10> len_upto{};  // characters up to each group
  size_t groups = 0;
  size_t p = start;
  while (groups < 9) {
    const size_t b = p;
    while (iban_char(t, p) && p - b < 5) ++p;
    const size_t gl = p - b;
    if (gl == 0 || gl > 4 || t.alnum(p)) break;  // a group is 1 to 4 characters followed by a boundary
    for (size_t k = 0; k < gl; ++k) chars[len + k] = static_cast<uint32_t>(b + k);
    len += gl;
    ends[groups] = static_cast<uint32_t>(p);
    len_upto[groups] = static_cast<uint32_t>(len);
    ++groups;
    if (gl < 4 || t.at(p) != ' ' || !iban_char(t, p + 1)) break;
    ++p;
  }
  for (size_t g = groups; g-- > 1;) {
    if (iban_valid(t, chars.data(), len_upto[g])) {
      add(out, start, ends[g], Kind::Iban);
      return;
    }
  }
}

// ------------------------------------------------------------------ secret
constexpr std::array<std::string_view, 11> kSecretPrefixes = {
    "sk-", "sk-ant-", "sk_live_", "rk_live_", "AKIA", "AIza", "ghp_", "gho_", "github_pat_", "glpat-", "xox",
};
constexpr size_t kSecretMinLen = 16;  // F502 SECRET_MIN_LEN

void try_secret(const Text& t, size_t start, std::vector<Cand>& out) {
  const std::string_view rest(reinterpret_cast<const char*>(t.p + start), t.n - start);
  bool match = false;
  for (std::string_view pre : kSecretPrefixes) {
    if (rest.size() >= pre.size() && rest.compare(0, pre.size(), pre) == 0) {
      match = true;
      break;
    }
  }
  if (!match) return;
  size_t i = start;
  while (t.is(i, kKey)) ++i;
  if (i - start >= kSecretMinLen) add(out, start, i, Kind::Secret);
}

// ------------------------------------------------------------------ driver
bool number_boundary(const Text& t, size_t i) {
  if (i == 0) return true;
  if (t.alnum(i - 1)) return false;
  const unsigned char prev = t.p[i - 1];
  if ((prev == '.' || prev == ',') && i >= 2 && t.digit(i - 2)) return false;  // digits after a decimal point
  return true;
}

// Visits bytes from `from` on (earlier bytes are context for look-behind checks only). `from` must not be inside a
// digit run that started earlier; the stream scanner only passes break positions, where that cannot happen.
void collect(const Text& t, uint32_t mask, std::vector<Cand>& out, size_t from = 0) {
  const bool want_email = (mask & bit(Kind::Email)) != 0;
  const bool want_phone = (mask & bit(Kind::Phone)) != 0;
  const bool want_card = (mask & bit(Kind::Card)) != 0;
  const bool want_nik = (mask & bit(Kind::Nik)) != 0;
  const bool want_npwp = (mask & bit(Kind::Npwp)) != 0;
  const bool want_iban = (mask & bit(Kind::Iban)) != 0;
  const bool want_secret = (mask & bit(Kind::Secret)) != 0;
  const bool want_digits = want_phone || want_card || want_nik || want_npwp;

  for (size_t i = from; i < t.n; ++i) {
    const unsigned char c = t.p[i];
    const uint8_t cls = kClass[c];
    if ((cls & kDigit) != 0) {
      if (!want_digits || !number_boundary(t, i)) continue;
      const Groups gs = read_groups(t, i, 19);
      const Group& g0 = gs.g[0];
      const size_t run = g0.end - g0.begin;
      if (want_card) try_card(t, gs, out);
      if (want_nik && run == 16 && t.right_ok(g0.end) && nik_shape(t.p + g0.begin)) add(out, g0.begin, g0.end, Kind::Nik);
      if (want_npwp) {
        if (run == 15 && t.right_ok(g0.end) && npwp_keyword_before(t, g0.begin)) add(out, g0.begin, g0.end, Kind::Npwp);
        try_npwp_dotted(t, gs, out);
      }
      if (want_phone) try_phone_national(t, i, out);
      // Skip the rest of this digit run: no match starts inside it (no boundary).
      i = g0.end - 1;
      continue;
    }
    if (c == '@') {
      if (want_email) try_email(t, i, out);
      continue;
    }
    if (c == '+') {
      if (want_phone && (i == 0 || !(t.alnum(i - 1) || t.p[i - 1] == '+'))) try_phone_plus(t, i, out);
      continue;
    }
    if ((cls & (kUpper | kLower)) != 0) {
      const bool key_boundary = i == 0 || !t.is(i - 1, kKey);
      if (want_secret && key_boundary && (c == 's' || c == 'r' || c == 'A' || c == 'g' || c == 'x')) {
        try_secret(t, i, out);
      }
      if (want_iban && (cls & kUpper) != 0 && (i == 0 || !t.alnum(i - 1))) try_iban(t, i, out);
    }
  }
}

size_t len_of(const Cand& c) { return c.end - c.begin; }

// Longest first, then lower Kind, then earlier begin.
bool better(const Cand& a, const Cand& b) {
  if (len_of(a) != len_of(b)) return len_of(a) > len_of(b);
  if (a.kind != b.kind) return a.kind < b.kind;
  return a.begin < b.begin;
}

// Picks non-overlapping winners from one cluster of overlapping candidates. Appends them to out.
void resolve_cluster(std::vector<Cand>& cl, std::vector<Span>& out) {
  std::sort(cl.begin(), cl.end(), better);
  const size_t first = out.size();
  if (cl.size() <= 16) {
    for (const Cand& c : cl) {
      bool free = true;
      for (size_t k = first; k < out.size(); ++k) {
        if (c.begin < out[k].end && out[k].begin < c.end) {
          free = false;
          break;
        }
      }
      if (free) out.push_back(Span{c.begin, c.end, c.kind});
    }
  } else {
    std::set<std::pair<uint32_t, uint32_t>> taken;  // (begin, end), disjoint
    for (const Cand& c : cl) {
      auto it = taken.lower_bound({c.begin, 0});
      if (it != taken.end() && it->first < c.end) continue;
      if (it != taken.begin() && std::prev(it)->second > c.begin) continue;
      taken.emplace(c.begin, c.end);
      out.push_back(Span{c.begin, c.end, c.kind});
    }
  }
  std::sort(out.begin() + static_cast<std::ptrdiff_t>(first), out.end(),
            [](const Span& a, const Span& b) { return a.begin < b.begin; });
}

std::vector<Span> resolve(std::vector<Cand>& cand) {
  std::vector<Span> out;
  if (cand.empty()) return out;
  std::sort(cand.begin(), cand.end(), [](const Cand& a, const Cand& b) {
    if (a.begin != b.begin) return a.begin < b.begin;
    return better(a, b);
  });
  out.reserve(cand.size());
  std::vector<Cand> cl;
  size_t i = 0;
  while (i < cand.size()) {
    size_t j = i;
    uint32_t end = cand[i].end;
    while (j + 1 < cand.size() && cand[j + 1].begin < end) {
      ++j;
      end = std::max(end, cand[j].end);
    }
    if (j == i) {
      out.push_back(Span{cand[i].begin, cand[i].end, cand[i].kind});
    } else {
      cl.assign(cand.begin() + static_cast<std::ptrdiff_t>(i), cand.begin() + static_cast<std::ptrdiff_t>(j + 1));
      resolve_cluster(cl, out);
    }
    i = j + 1;
  }
  return out;
}

Status check_args(std::string_view text, const ScanConfig& cfg) {
  if (text.size() > kMaxInputBytes) return Status(Code::Invalid, "pii: input is larger than 16 MiB");
  if ((cfg.kinds_mask & ~0x7Fu) != 0) return Status(Code::Invalid, "pii: kinds_mask has bits outside 0x7F");
  return Status::ok();
}

}  // namespace

std::string_view kind_name(Kind k) {
  switch (k) {
    case Kind::Email: return "email";
    case Kind::Phone: return "phone";
    case Kind::Card: return "card";
    case Kind::Nik: return "nik";
    case Kind::Npwp: return "npwp";
    case Kind::Iban: return "iban";
    case Kind::Secret: return "secret";
  }
  return "";
}

namespace {
std::string_view placeholder(Kind k) {
  switch (k) {
    case Kind::Email: return "<EMAIL>";
    case Kind::Phone: return "<PHONE>";
    case Kind::Card: return "<CARD>";
    case Kind::Nik: return "<NIK>";
    case Kind::Npwp: return "<NPWP>";
    case Kind::Iban: return "<IBAN>";
    case Kind::Secret: return "<SECRET>";
  }
  return "";
}
}  // namespace

Result<std::vector<Span>> scan(std::string_view text, const ScanConfig& cfg) {
  Status st = check_args(text, cfg);
  if (!st.is_ok()) return st;
  std::vector<Cand> cand;
  if (cfg.kinds_mask != 0 && !text.empty()) {
    const Text t{reinterpret_cast<const unsigned char*>(text.data()), text.size()};
    collect(t, cfg.kinds_mask, cand);
  }
  return resolve(cand);
}

Result<std::string> redact(std::string_view text, const ScanConfig& cfg, std::vector<Span>* found) {
  Result<std::vector<Span>> r = scan(text, cfg);
  if (!r.is_ok()) return r.status();
  const std::vector<Span>& spans = r.value();
  std::string out;
  out.reserve(text.size());
  size_t pos = 0;
  for (const Span& s : spans) {
    out.append(text.data() + pos, s.begin - pos);
    out.append(placeholder(s.kind));
    pos = s.end;
  }
  out.append(text.data() + pos, text.size() - pos);
  if (found != nullptr) *found = std::move(r).value();
  return out;
}

// ------------------------------------------------------------------ streaming
//
// Why the breaks are safe (the equivalence argument, checked by test_pii.cpp and fuzz_pii_stream.cpp):
// - Every candidate is one contiguous byte range, and every two adjacent bytes inside it are "joinable" (see
//   joinable(), which only counts the enabled detectors). So no candidate crosses a hard break, and the scan of the text before a hard break never depends on
//   bytes after it except the byte right after the break (right_ok and similar one-byte peeks), which is known.
// - The only candidates that contain a space are phones, cards and IBANs, at most 46 bytes long, and the reads that
//   decide them stop within 50 bytes of their start. A space with kSoftMargin known bytes after it and no candidate
//   around it can therefore never be crossed either.
// - Candidates starting after a break read at most 38 bytes before their start (NPWP keyword, decimal point and
//   boundary checks; e-mail local parts cannot cross a break). The scanner keeps kContext released bytes in front
//   of the held text for those reads. No candidate can begin inside the context, except after a cut forced by the
//   cap; such a candidate is clipped to the held bytes (masks more, never less).
// - Tail release (decision R4): when no enabled detector could have a match that includes the last held
//   byte (tail_open() is false), every candidate is already final and no later candidate can reach back into the
//   held bytes, so all of them are released. With only the secret detector on, a word is held only while it is, or
//   starts with, a secret prefix ("s", "sk", "AKIA..."); other prose goes out in the same call.
namespace {

constexpr size_t kContext = 64;
constexpr size_t kSoftMargin = 96;
constexpr size_t kCapTail = 80;  // e-mail local parts (64 bytes plus leading dots) fit in it
constexpr uint32_t kMinHoldback = 64;
constexpr uint32_t kMaxHoldback = 4096;
constexpr size_t kFewCandidates = 16;  // up to this many, the soft-break search scans the candidates directly

// Bytes that can sit inside a match of one detector group, for the enabled detectors only (decision R4:
// only text that could belong to a match of an enabled detector is held).
bool email_byte(unsigned char c) { return (kClass[c] & kLocal) != 0 || c == '@'; }
bool digits_byte(unsigned char c) {  // phone, card, nik, npwp
  return (kClass[c] & kDigit) != 0 || c == ' ' || c == '-' || c == '.' || c == '+' || c == '(' || c == ')';
}
bool iban_byte(unsigned char c) { return (kClass[c] & (kUpper | kDigit)) != 0 || c == ' '; }

constexpr uint32_t kDigitKinds = bit(Kind::Phone) | bit(Kind::Card) | bit(Kind::Nik) | bit(Kind::Npwp);

// Can a and b be adjacent inside one match of an enabled detector? Conservative: true whenever some enabled detector
// might accept the pair. Only phones, cards and IBANs contain spaces.
bool joinable(unsigned char a, unsigned char b, uint32_t mask) {
  if (a == ' ' || b == ' ') {
    const unsigned char o = a == ' ' ? b : a;
    if (o == ' ') return false;
    const bool digits = (mask & kDigitKinds) != 0 && ((kClass[o] & kDigit) != 0 || o == (a == ' ' ? '(' : ')'));
    const bool iban = (mask & bit(Kind::Iban)) != 0 && (kClass[o] & (kUpper | kDigit)) != 0;
    return digits || iban;
  }
  if ((mask & bit(Kind::Secret)) != 0 && (kClass[a] & kKey) != 0 && (kClass[b] & kKey) != 0) return true;
  if ((mask & bit(Kind::Email)) != 0 && email_byte(a) && email_byte(b)) return true;
  if ((mask & kDigitKinds) != 0 && digits_byte(a) && digits_byte(b)) return true;
  if ((mask & bit(Kind::Iban)) != 0 && iban_byte(a) && iban_byte(b)) return true;
  return false;
}

// Could a match of an enabled detector include the last byte of the window and so still change with the bytes still
// to come? held_from is where the held bytes start. Conservative: true whenever unsure. Every detector peeks at most
// two bytes past a match (one byte, or a separator and the byte after it), and each such peek is covered here by the
// last byte, so when this is false every candidate in the window is final and no later candidate can include a held
// byte.
bool tail_open(const std::string& win, size_t held_from, uint32_t mask) {
  const Text t{reinterpret_cast<const unsigned char*>(win.data()), win.size()};
  const size_t n = t.n;
  if (n == 0) return false;
  const unsigned char last = t.p[n - 1];
  const unsigned char prev = n >= 2 ? t.p[n - 2] : 0;
  const uint8_t cl = kClass[last];
  const uint8_t cp = kClass[prev];
  if ((mask & bit(Kind::Email)) != 0 && email_byte(last)) return true;  // any word may be a local part
  if ((mask & kDigitKinds) != 0) {
    if ((cl & kDigit) != 0) return true;
    if (is_sep(last) && (cp & kDigit) != 0) return true;  // the next group may follow
    if ((mask & bit(Kind::Phone)) != 0 && (last == '+' || last == '(' || last == ')' || (is_sep(last) && prev == ')'))) {
      return true;
    }
  }
  if ((mask & bit(Kind::Iban)) != 0) {
    if ((cl & (kUpper | kDigit)) != 0) return true;
    if (last == ' ' && (cp & (kUpper | kDigit)) != 0) return true;
  }
  if ((mask & bit(Kind::Secret)) != 0 && (cl & kKey) != 0) {
    // Only a token that starts with a secret prefix (or is still a prefix of one) can grow into a secret. A token
    // that starts before the held bytes was already released, so it was judged here before (or masked at the cap).
    size_t s = n;
    while (s > 0 && t.is(s - 1, kKey)) --s;
    if (s >= held_from) {
      const std::string_view tok(win.data() + s, n - s);
      for (std::string_view pre : kSecretPrefixes) {
        const size_t k = std::min(tok.size(), pre.size());
        if (tok.compare(0, k, pre.substr(0, k)) == 0) return true;
      }
    }
  }
  return false;
}

// Candidates in the held bytes.
void collect_held_impl(const std::string& win, size_t ctx, uint32_t mask, std::vector<Cand>& cand) {
  if (mask == 0) return;
  const Text t{reinterpret_cast<const unsigned char*>(win.data()), win.size()};
  collect(t, mask, cand, ctx);
  // Only after a cut forced by the cap can a candidate begin inside the context; it is clipped to the held bytes
  // (masking more, never less).
  cand.erase(std::remove_if(cand.begin(), cand.end(), [ctx](const Cand& c) { return c.end <= ctx; }), cand.end());
  for (Cand& c : cand) c.begin = std::max<uint32_t>(c.begin, static_cast<uint32_t>(ctx));
}

}  // namespace

StreamScanner::StreamScanner(const StreamConfig& cfg) : cfg_(cfg) {}


uint32_t StreamScanner::held_bytes() const { return static_cast<uint32_t>(win_.size() - ctx_); }

void StreamScanner::drop_front(size_t n) {
  // Moves n held bytes into the context, then trims the context to kContext bytes.
  ctx_ += n;
  base_ += n;
  if (ctx_ > kContext) {
    win_.erase(0, ctx_ - kContext);
    ctx_ = kContext;
  }
}

// Appends the redaction of the held bytes [0, upto) to out; spans are window offsets and lie inside that range.
void StreamScanner::emit(std::string& out, std::vector<Span>* found, size_t upto, const std::vector<Span>& spans) {
  size_t pos = ctx_;
  for (const Span& sp : spans) {
    out.append(win_, pos, sp.begin - pos);
    out.append(placeholder(sp.kind));
    if (found != nullptr) {
      found->push_back(Span{static_cast<uint32_t>(base_ + (sp.begin - ctx_)), static_cast<uint32_t>(base_ + (sp.end - ctx_)), sp.kind});
    }
    pos = sp.end;
  }
  out.append(win_, pos, ctx_ + upto - pos);
  drop_front(upto);
}

Status StreamScanner::release(std::string& out, std::vector<Span>* found, bool final) {
  const size_t held = win_.size() - ctx_;
  if (held == 0) return Status::ok();
  const Text t{reinterpret_cast<const unsigned char*>(win_.data()), win_.size()};
  std::vector<Cand>& cand = cand_;
  cand.clear();
  collect_held_impl(win_, ctx_, cfg_.scan.kinds_mask, cand);

  // Cut point c (held-relative): everything before it is final.
  size_t c = 0;
  if (final || !tail_open(win_, ctx_, cfg_.scan.kinds_mask)) {
    c = held;  // nothing held can still change: release it all (plain prose goes out at once)
  } else {
    const unsigned char* h = t.p + ctx_;
    for (size_t k = held - 1; k >= 1; --k) {  // last hard break with the byte after it known
      if (!joinable(h[k - 1], h[k], cfg_.scan.kinds_mask)) {
        c = k;
        break;
      }
    }
    if (held > kSoftMargin && cand.size() <= kFewCandidates) {
      for (size_t k = held - kSoftMargin; k > c; --k) {  // last soft break after c
        if (h[k] != ' ') continue;
        const size_t w = ctx_ + k;
        bool crossed = false;
        for (const Cand& cd : cand) {
          if (cd.begin < w && cd.end > w) {
            crossed = true;
            break;
          }
        }
        if (!crossed) {
          c = k;
          break;
        }
      }
    } else if (held > kSoftMargin) {
      // Same search, linear in held + candidates: cover_[k] counts the candidates with begin < k < end.
      cover_.assign(held + 1, 0);
      for (const Cand& cd : cand) {
        const size_t b = cd.begin - ctx_ + 1;  // clipped candidates begin at ctx_ or later
        const size_t e = cd.end - ctx_;
        if (b < e) {
          ++cover_[b];
          --cover_[e];
        }
      }
      for (size_t k = 1; k <= held; ++k) cover_[k] += cover_[k - 1];
      for (size_t k = held - kSoftMargin; k > c; --k) {
        if (h[k] == ' ' && cover_[k] == 0) {
          c = k;
          break;
        }
      }
    }
  }
  if (c > 0) {
    // Candidates that begin before the cut also end before it; the rest are dropped (scanned again later).
    cand.erase(std::remove_if(cand.begin(), cand.end(), [&](const Cand& cd) { return cd.begin >= ctx_ + c; }),
               cand.end());
    const std::vector<Span> spans = resolve(cand);
    emit(out, found, c, spans);
  }
  if (final || win_.size() - ctx_ <= cfg_.max_holdback) return Status::ok();

  // Over the cap: the held bytes are one run without a break. Fail closed.
  const size_t p = win_.size() - ctx_;
  const Text u{reinterpret_cast<const unsigned char*>(win_.data()), win_.size()};
  cand.clear();
  collect_held_impl(win_, ctx_, cfg_.scan.kinds_mask, cand);
  const std::vector<Span> spans = resolve(cand);  // as if the stream ended here
  const size_t tail = std::min<size_t>(kCapTail, cfg_.max_holdback - 16);  // >= 48: holds a whole bounded match
  const size_t end = ctx_ + p;
  size_t cut = end - tail;
  size_t open_begin = SIZE_MAX;
  Kind open_kind = Kind::Email;
  // Raw candidates, not only the resolved spans: a candidate that lost an overlap here may win in the full text.
  auto crossing = [&](size_t at) -> const Cand* {
    const Cand* best = nullptr;
    for (const Cand& cd : cand) {
      if (cd.begin < at && cd.end > at && (best == nullptr || cd.begin < best->begin)) best = &cd;
    }
    return best;
  };
  if (const Cand* sp = crossing(cut)) {
    open_begin = sp->begin;
    open_kind = sp->kind;
  }
  const bool want_email = (cfg_.scan.kinds_mask & bit(Kind::Email)) != 0;
  if (open_begin == SIZE_MAX && want_email) {
    // An address whose domain is still growing at the cut may not be a valid candidate yet: mask it too.
    for (size_t a = cut; a-- > ctx_ && cut - a <= 254;) {
      if (u.p[a] == '@') {
        size_t b = a;
        while (b > ctx_ && u.is(b - 1, kLocal) && a - b < 72) --b;
        if (b < a) open_begin = b;
        break;
      }
      if (!(u.is(a, kLabel) || u.p[a] == '.')) break;
    }
  }
  if (open_begin == SIZE_MAX && want_email) {
    // A local part that starts before the cut and whose '@' is in the tail, or still to come, stays held whole.
    size_t start = cut;
    for (size_t a = cut; a < end; ++a) {
      if (u.p[a] != '@') continue;
      size_t b = a;
      while (b > ctx_ && u.is(b - 1, kLocal) && a - b <= 72) --b;
      if (a - b <= 72) start = std::min(start, b);
      break;
    }
    size_t r = end;
    while (r > ctx_ && u.is(r - 1, kLocal) && end - r <= 72) --r;
    if (end - r <= 72) start = std::min(start, r);
    if (start < cut) {
      cut = start;
      if (const Cand* sp = crossing(cut)) {  // never split a candidate
        cut = sp->begin;
        open_kind = sp->kind;
      }
      // Holding that much would pass the cap: mask it instead (fails closed).
      if (cut <= ctx_ || end - cut > cfg_.max_holdback) open_begin = std::max(cut, ctx_);
    }
  }
  if (open_begin != SIZE_MAX) {
    // Mask from the earliest candidate that overlaps the masked range (fails closed): the fixpoint of crossing(),
    // found in one sorted pass instead of one pass over the candidates per step.
    open_begin = run_start(open_begin);
    std::vector<Span> before;
    for (const Span& sp : spans) {
      if (sp.end <= open_begin) before.push_back(sp);
    }
    const size_t ob = open_begin - ctx_;
    const uint64_t masked_end = base_ + p;
    emit(out, found, ob, before);
    out.append(placeholder(open_kind));
    if (found != nullptr) found->push_back(Span{static_cast<uint32_t>(base_), static_cast<uint32_t>(masked_end), open_kind});
    last_ = static_cast<unsigned char>(win_.back());
    drop_front(win_.size() - ctx_);
    swallow_ = true;
    return Status::ok();
  }
  std::vector<Span> before;
  for (const Span& sp : spans) {
    if (sp.end <= cut) before.push_back(sp);
  }
  emit(out, found, cut - ctx_, before);
  return Status::ok();
}

size_t StreamScanner::run_start(size_t at) {
  // Candidates sorted by begin merge into runs while the next one begins strictly inside the run. Every point
  // strictly inside a run is strictly inside one of its candidates, and following crossing() (earliest begin first)
  // from such a point ends at the run's start; outside every run crossing() finds nothing.
  sorted_.assign(cand_.begin(), cand_.end());
  std::sort(sorted_.begin(), sorted_.end(), [](const Cand& a, const Cand& b) { return a.begin < b.begin; });
  for (size_t i = 0; i < sorted_.size();) {
    const size_t lo = sorted_[i].begin;
    size_t hi = sorted_[i].end;
    size_t j = i + 1;
    while (j < sorted_.size() && sorted_[j].begin < hi) hi = std::max<size_t>(hi, sorted_[j++].end);
    if (lo < at && at < hi) return lo;
    if (lo >= at) break;
    i = j;
  }
  return at;
}

void StreamScanner::feed_piece(std::string_view piece) {
  size_t i = 0;
  if (swallow_) {
    const auto* q = reinterpret_cast<const unsigned char*>(piece.data());
    while (i < piece.size() && joinable(last_, q[i], cfg_.scan.kinds_mask)) last_ = q[i++];
    if (i < piece.size()) swallow_ = false;
    win_.append(piece.data(), i);  // dropped bytes stay as context for look-behind checks
    drop_front(i);
  }
  win_.append(piece.data() + i, piece.size() - i);
}

Result<std::string> StreamScanner::feed(std::string_view chunk, std::vector<Span>* found) {
  if (done_) return Status(Code::Invalid, "pii: stream already finished");
  if ((cfg_.scan.kinds_mask & ~0x7Fu) != 0) return Status(Code::Invalid, "pii: kinds_mask has bits outside 0x7F");
  if (cfg_.max_holdback < kMinHoldback || cfg_.max_holdback > kMaxHoldback) {
    return Status(Code::Invalid, "pii: max_holdback must be 64 to 4096 bytes");
  }
  if (chunk.size() > kMaxInputBytes) return Status(Code::Invalid, "pii: chunk is larger than 16 MiB");
  if (total_ + chunk.size() > UINT32_MAX) return Status(Code::Invalid, "pii: stream is longer than 4 GiB");
  total_ += chunk.size();
  std::string out;
  // Pieces of at most max_holdback bytes: the window a release() scans stays below 2 x max_holdback + kContext
  // bytes, so a large chunk costs no more per byte than many small ones. Splitting is one more chunking, and the
  // output is the same for every chunking (see the equivalence above).
  const size_t piece = cfg_.max_holdback;
  size_t pos = 0;
  do {
    const size_t n = std::min(piece, chunk.size() - pos);
    feed_piece(chunk.substr(pos, n));
    pos += n;
    Status st = release(out, found, false);
    if (!st.is_ok()) return st;
  } while (pos < chunk.size());
  return out;
}

Result<std::string> StreamScanner::finish(std::vector<Span>* found) {
  if (done_) return Status(Code::Invalid, "pii: stream already finished");
  if ((cfg_.scan.kinds_mask & ~0x7Fu) != 0) return Status(Code::Invalid, "pii: kinds_mask has bits outside 0x7F");
  if (cfg_.max_holdback < kMinHoldback || cfg_.max_holdback > kMaxHoldback) {
    return Status(Code::Invalid, "pii: max_holdback must be 64 to 4096 bytes");
  }
  done_ = true;
  std::string out;
  Status st = release(out, found, true);
  if (!st.is_ok()) return st;
  return out;
}

}  // namespace epigram::pii
