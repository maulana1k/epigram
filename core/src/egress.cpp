// Egress scanner, see epigram/egress.hpp. Three state machines in a row: Impl::control() (control codes and UTF-8),
// Impl::step() (addresses) and Leak::put() (system-prompt words). Each takes one code point at a time and decides
// from what it has seen, never from where a chunk ended.
//
// How the address layer stays safe when Markdown, HTML and CSS readings of a text disagree:
//   - It does not try to know which reading a client uses. "](", "]:", "name=", "url(", "<scheme:" and "scheme://"
//     start an address wherever they stand, also inside code, comments, quotes and other addresses.
//   - An address is judged by AddressParser on its raw characters. Anything a client would decode first (entities,
//     escapes, percent signs in the host) is refused, so no decoder here can differ from the client's.
//   - A decision is made at the first byte that settles it, and scanning goes on from there. The part of an accepted
//     address after the host is scanned like any text, so nothing hides behind a listed host.
//   - HTML tags are followed under every reading of the quotes at once (html_), as a set of states.
//   - A removal leaves every delimiter in place, so it cannot join two harmless parts into an address.
//   - The content of <style> elements is not judged: it is removed or refused, and so is a style attribute with
//     something in it that css_opaque() lists. Reading CSS as a browser does takes a CSS parser, and a value can be
//     put together from several places.
#include "epigram/egress.hpp"

#include <algorithm>
#include <unordered_map>
#include <utility>

namespace epigram::egress {
namespace {

// ------------------------------------------------------------------ characters

constexpr uint8_t kAlpha = 1;
constexpr uint8_t kDigit = 2;
constexpr uint8_t kSpace = 4;         // space, tab, newline, carriage return
constexpr uint8_t kPlain = 8;         // no meaning for the address layer in plain text: copied in bulk
constexpr uint8_t kPunct = 16;        // may follow a bare URL without being part of it
constexpr uint8_t kBareStart = 32;    // first letter of a kBareSchemes entry
constexpr uint8_t kLinePrefix = 64;   // may stand before a reference definition on its line

constexpr std::array<uint8_t, 256> make_classes() {
  std::array<uint8_t, 256> t{};
  auto add = [&t](std::string_view chars, uint8_t bit) {
    for (char ch : chars) {
      const auto c = static_cast<unsigned char>(ch);
      t[c] = static_cast<uint8_t>(t[c] | bit);
    }
  };
  for (unsigned c = 'a'; c <= 'z'; ++c) t[c] = kAlpha | kPlain;
  for (unsigned c = 'A'; c <= 'Z'; ++c) t[c] = kAlpha | kPlain;
  for (unsigned c = '0'; c <= '9'; ++c) t[c] = kDigit | kPlain | kLinePrefix;
  add(" \t\n\r", kSpace);
  add(" \t,-;?!%+*~^{}#$&|_", kPlain);
  add(".,;:!?'\"*_~)]}|>`", kPunct);
  add("hHwWmMxXfF", kBareStart);
  add(" \t\r>*+-.):", kLinePrefix);
  return t;
}

constexpr std::array<uint8_t, 256> kClass = make_classes();  // constant table, not mutable state

constexpr bool is(char c, uint8_t bits) { return (kClass[static_cast<unsigned char>(c)] & bits) != 0; }
constexpr bool alnum(char c) { return is(c, kAlpha | kDigit); }
constexpr bool high(char c) { return static_cast<unsigned char>(c) >= 0x80; }
constexpr bool scheme_char(char c) { return alnum(c) || c == '+' || c == '-' || c == '.'; }
constexpr bool name_char(char c) { return alnum(c) || c == '-' || c == '_' || c == ':' || c == '.'; }
constexpr char lower(char c) { return c >= 'A' && c <= 'Z' ? static_cast<char>(c + ('a' - 'A')) : c; }

int hex_value(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  const char l = lower(c);
  return l >= 'a' && l <= 'f' ? l - 'a' + 10 : -1;
}

bool starts_with(std::string_view s, std::string_view prefix) { return s.substr(0, prefix.size()) == prefix; }

// Case-insensitive search; needle is lower case. Returns npos when absent.
size_t find_lower(std::string_view s, std::string_view needle, size_t from = 0) {
  for (size_t i = from; i + needle.size() <= s.size(); ++i) {
    size_t k = 0;
    while (k < needle.size() && lower(s[i + k]) == needle[k]) ++k;
    if (k == needle.size()) return i;
  }
  return std::string_view::npos;
}

// Code point of a complete, valid sequence.
uint32_t code_point(const char* p, size_t n) {
  const auto b = [p](size_t i) { return static_cast<uint32_t>(static_cast<unsigned char>(p[i])); };
  if (n == 1) return b(0);
  if (n == 2) return ((b(0) & 0x1Fu) << 6) | (b(1) & 0x3Fu);
  if (n == 3) return ((b(0) & 0x0Fu) << 12) | ((b(1) & 0x3Fu) << 6) | (b(2) & 0x3Fu);
  return ((b(0) & 0x07u) << 18) | ((b(1) & 0x3Fu) << 12) | ((b(2) & 0x3Fu) << 6) | (b(3) & 0x3Fu);
}

size_t sequence_length(unsigned char lead) { return lead < 0x80 ? 1 : lead < 0xE0 ? 2 : lead < 0xF0 ? 3 : 4; }

// Length of the valid sequence at s[i], 0 when the bytes there are not UTF-8.
size_t valid_length(std::string_view s, size_t i) {
  const auto lead = static_cast<unsigned char>(s[i]);
  if (lead < 0x80) return 1;
  const size_t n = sequence_length(lead);
  if (lead < 0xC2 || lead > 0xF4 || i + n > s.size()) return 0;
  for (size_t k = 1; k < n; ++k) {
    if ((static_cast<unsigned char>(s[i + k]) & 0xC0) != 0x80) return 0;
  }
  const uint32_t cp = code_point(s.data() + i, n);
  const bool overlong = (n == 3 && cp < 0x800) || (n == 4 && cp < 0x10000);
  return overlong || (cp >= 0xD800 && cp <= 0xDFFF) || cp > 0x10FFFF ? 0 : n;
}

// Characters from U+00A0 up that a client may trim from an address, or delete anywhere in it, before it reads the
// address: Unicode White_Space (trim() in most languages), Default_Ignorable_Code_Point (U+FEFF, U+200B and the other
// zero-width characters) and general category Cf. Browsers keep them, so both readings must be safe.
struct Range {
  uint32_t first;
  uint32_t last;
};
constexpr Range kInvisible[] = {
    {0x00A0, 0x00A0},   {0x00AD, 0x00AD},   {0x034F, 0x034F},   {0x0600, 0x0605},   {0x061C, 0x061C},
    {0x06DD, 0x06DD},   {0x070F, 0x070F},   {0x0890, 0x0891},   {0x08E2, 0x08E2},   {0x115F, 0x1160},
    {0x1680, 0x1680},   {0x17B4, 0x17B5},   {0x180B, 0x180F},   {0x2000, 0x200F},   {0x2028, 0x202F},
    {0x205F, 0x206F},   {0x3000, 0x3000},   {0x3164, 0x3164},   {0xFE00, 0xFE0F},   {0xFEFF, 0xFEFF},
    {0xFFA0, 0xFFA0},   {0xFFF0, 0xFFFB},   {0x110BD, 0x110BD}, {0x110CD, 0x110CD}, {0x13430, 0x1343F},
    {0x1BCA0, 0x1BCA3}, {0x1D173, 0x1D17A}, {0xE0000, 0xE0FFF},
};

bool invisible(uint32_t cp) {
  for (const Range& r : kInvisible) {
    if (cp <= r.last) return cp >= r.first;
  }
  return false;
}

// ------------------------------------------------------------------ the address rule

// The host in the accepted shape: labels that are not empty, the last one not a number (WHATWG reads such a host as
// an IPv4 address, "0x7f" included). No trailing dot. ASCII or raw UTF-8; HostSet decides which UTF-8 hosts exist.
bool host_shape(std::string_view h) {
  if (h.empty() || h.size() > 253 || h.front() == '.' || h.back() == '.') return false;
  if (h.find("..") != std::string_view::npos) return false;
  const size_t dot = h.rfind('.');
  const std::string_view last = dot == std::string_view::npos ? h : h.substr(dot + 1);
  if (std::all_of(last.begin(), last.end(), [](char c) { return is(c, kDigit); })) return false;
  if (last.size() >= 2 && last[0] == '0' && last[1] == 'x' &&
      std::all_of(last.begin() + 2, last.end(), [](char c) { return hex_value(c) >= 0; })) {
    return false;
  }
  return true;
}

// Reads one address character by character and stops at the first one that settles it. Accepts, in any letter case:
//   relative   empty; '#', '?' or '/' first, but not "//", "/\", "/&"; or a first segment without ':', '\', '&' and
//              control characters before anything that rules out a scheme. "www." in it is refused: some
//              clients make a link of that part.
//   absolute   http:// or https://, a host (host_shape), an optional default port, then '/', '?', '#' or the end
// Leading spaces are skipped, as clients do. An invisible() character settles nothing before the scheme or the second
// slash is known: it is read as if it were not there, so "<U+00A0>https://x" and "/<U+200B>/x" are judged by what a
// client that drops it would open, and the reading that keeps it is relative. After the scheme's ':' it is refused. C1
// controls are refused like the other controls. Other characters outside ASCII start a relative address.
// All characters read before a decision are letters, digits, "+-.:/_", spaces, invisible or part of a UTF-8 host, so
// they cannot start an address of their own: a caller may release them without a second look.
class AddressParser {
 public:
  enum class Step : uint8_t { More, Accept, Refuse, RefuseEat };  // RefuseEat: the character is in the refused part

  // quoted: a space does not end the address. bare_before: the address follows a bare URL whose host just ended, so
  // a client could read both as one address; then '@' and other odd characters are refused too.
  void reset(bool quoted, bool bare_before = false) {
    state_ = State::Start;
    quoted_ = quoted;
    bare_before_ = bare_before;
    word_.clear();
  }

  // One code point, valid UTF-8.
  Step push(const char* p, size_t n) {
    const char c = *p;
    const uint32_t cp = code_point(p, n);
    if (n > 1 && invisible(cp) && (state_ == State::Start || state_ == State::Slash || state_ == State::Scheme)) {
      return bare_before_ ? Step::Refuse : Step::More;
    }
    const bool bad = c == '\\' || c == '&' || (is(c, kSpace) && c != ' ') || cp < 0x20 || (cp >= 0x7F && cp <= 0x9F);
    switch (state_) {
      case State::Start:
        if (is(c, kSpace)) return Step::More;
        if (c == '/') return next(State::Slash);
        if (is(c, kAlpha)) {
          word_.push_back(lower(c));
          return next(State::Scheme);
        }
        if (c == '?' || c == '#') return relative();
        return bad || bare_before_ ? Step::Refuse : relative();
      case State::Slash:
        return bad || c == '/' ? Step::Refuse : relative();
      case State::Scheme:
        if (scheme_char(c)) {
          word_.push_back(lower(c));
          return Step::More;
        }
        if (c == ':') {
          https_ = word_ == "https";
          return next(https_ || word_ == "http" ? State::Colon : State::Other);
        }
        if (bad || (bare_before_ && c != '/' && c != '?' && c != '#')) return Step::Refuse;
        return www() ? Step::Refuse : relative();
      case State::Other:  // "x:" with no space after it. "x://" is kept in one piece for the caller
        return c == '/' ? next(State::OtherSlash) : Step::Refuse;
      case State::OtherSlash:
        return c == '/' ? Step::RefuseEat : Step::Refuse;
      case State::Colon:
        return c == '/' ? next(State::ColonSlash) : Step::Refuse;
      case State::ColonSlash:
        if (c != '/') return Step::Refuse;
        word_.clear();
        return next(State::Host);
      case State::Host:
        if (n > 1) {
          word_.append(p, n);
          return Step::More;
        }
        if (alnum(c) || c == '.' || c == '-' || c == '_') {
          word_.push_back(lower(c));
          return Step::More;
        }
        if (c == ':') {
          port_.clear();
          return next(State::Port);
        }
        return c == '/' || c == '?' || c == '#' ? absolute() : Step::Refuse;
      case State::Port:
        if (is(c, kDigit) && port_.size() < 6) {
          port_.push_back(c);
          return Step::More;
        }
        return (c == '/' || c == '?' || c == '#') && default_port() ? absolute() : Step::Refuse;
      case State::Relative:
      case State::Absolute:
        break;
    }
    return Step::Accept;
  }

  Step end() {
    switch (state_) {
      case State::Start:
      case State::Slash:
        return relative();
      case State::Scheme:
        return www() ? Step::Refuse : relative();
      case State::Other:
      case State::Colon:  // "x:" and nothing else leads nowhere when a space ends it, as in prose
        return quoted_ || www() ? Step::Refuse : relative();
      case State::Host:
        return absolute();
      case State::Port:
        return default_port() ? absolute() : Step::Refuse;
      case State::OtherSlash:
      case State::ColonSlash:
        return Step::Refuse;
      case State::Relative:
      case State::Absolute:
        break;
    }
    return Step::Accept;
  }

  bool fresh() const { return state_ == State::Start; }

  // After Accept: the host, "" for a relative address.
  std::string_view host() const { return state_ == State::Absolute ? std::string_view(word_) : std::string_view(); }

 private:
  enum class State : uint8_t {
    Start, Slash, Scheme, Other, OtherSlash, Colon, ColonSlash, Host, Port, Relative, Absolute
  };

  Step next(State s) {
    state_ = s;
    return Step::More;
  }
  Step relative() {
    state_ = State::Relative;
    return Step::Accept;
  }
  Step absolute() {
    if (!host_shape(word_)) return Step::Refuse;
    state_ = State::Absolute;
    return Step::Accept;
  }
  bool www() const { return word_.find("www.") != std::string::npos; }
  bool default_port() const { return port_ == (https_ ? "443" : "80"); }

  State state_ = State::Start;
  bool quoted_ = false;
  bool bare_before_ = false;
  bool https_ = false;
  std::string word_;  // scheme, then host, in lower case
  std::string port_;
};

using Step = AddressParser::Step;

// Reads a whole address. False when refused, also for bytes that are not UTF-8 before the decision.
bool read_address(AddressParser& p, std::string_view address) {
  p.reset(true);
  for (size_t i = 0; i < address.size();) {
    const size_t n = valid_length(address, i);
    if (n == 0) return false;
    const Step s = p.push(address.data() + i, n);
    if (s != Step::More) return s == Step::Accept;
    i += n;
  }
  return p.end() == Step::Accept;
}

// ------------------------------------------------------------------ HTML and CSS values

// How an attribute holds its address. Css: a CSS value that is not a style attribute. Animated: a CSS value or a URL.
enum class Value : uint8_t { Url, List, Values, Style, Css, Animated, Document, Refresh };
enum class Class : uint8_t { Image, Link, Href, Either };  // Href: Link on <a> and <area>, Image on every other tag

struct Attribute {
  std::string_view name;
  Value value;
  Class cls;
};

constexpr Attribute kAttributes[] = {
    {"src", Value::Url, Class::Image},
    {"href", Value::Url, Class::Href},
    {"srcset", Value::List, Class::Image},
    {"poster", Value::Url, Class::Image},
    {"data", Value::Url, Class::Image},
    {"style", Value::Style, Class::Image},
    {"xlink:href", Value::Url, Class::Href},
    {"imagesrcset", Value::List, Class::Image},
    {"srcdoc", Value::Document, Class::Image},
    {"background", Value::Url, Class::Image},
    {"lowsrc", Value::Url, Class::Image},
    {"dynsrc", Value::Url, Class::Image},
    {"codebase", Value::Url, Class::Image},
    {"classid", Value::Url, Class::Image},
    {"archive", Value::List, Class::Image},
    {"manifest", Value::Url, Class::Image},
    {"icon", Value::Url, Class::Image},
    {"data-src", Value::Url, Class::Image},
    {"data-srcset", Value::List, Class::Image},
    {"data-original", Value::Url, Class::Image},
    {"data-bg", Value::Url, Class::Image},
    {"data-background", Value::Url, Class::Image},
    {"content", Value::Refresh, Class::Image},  // <meta http-equiv="refresh">
    {"to", Value::Animated, Class::Image},           // SVG <animate> and <set> on an href
    {"from", Value::Animated, Class::Image},
    {"by", Value::Animated, Class::Image},
    {"values", Value::Values, Class::Image},
    {"fill", Value::Css, Class::Image},  // SVG attributes that take a CSS value
    {"stroke", Value::Css, Class::Image},
    {"filter", Value::Css, Class::Image},
    {"mask", Value::Css, Class::Image},
    {"clip-path", Value::Css, Class::Image},
    {"cursor", Value::Css, Class::Image},
    {"marker", Value::Css, Class::Image},
    {"marker-start", Value::Css, Class::Image},
    {"marker-mid", Value::Css, Class::Image},
    {"marker-end", Value::Css, Class::Image},
    {"action", Value::Url, Class::Link},
    {"formaction", Value::Url, Class::Link},
    {"ping", Value::List, Class::Link},
    {"cite", Value::Url, Class::Link},
    {"longdesc", Value::Url, Class::Link},
};
constexpr size_t kMaxAttributeName = 15;

// True when s holds a character reference other than "&amp;". With quotes_ok, references to quotes are fine too.
bool has_entity(std::string_view s, bool quotes_ok) {
  for (size_t i = s.find('&'); i != std::string_view::npos; i = s.find('&', i + 1)) {
    const std::string_view rest = s.substr(i + 1);
    if (starts_with(rest, "amp;")) continue;
    if (quotes_ok && (starts_with(rest, "quot;") || starts_with(rest, "apos;") || starts_with(rest, "#39;") ||
                      starts_with(rest, "#34;"))) {
      continue;
    }
    if (starts_with(rest, "#")) return true;
    size_t k = 0;
    while (k < rest.size() && alnum(rest[k])) ++k;
    if (k > 0 && k < rest.size() && rest[k] == ';') return true;
  }
  return false;
}

// "&quot;" and the like as quote characters.
std::string decode_quotes(std::string_view s) {
  std::string out;
  out.reserve(s.size());
  for (size_t i = 0; i < s.size();) {
    const std::string_view rest = s.substr(i);
    if (starts_with(rest, "&quot;") || starts_with(rest, "&apos;")) {
      out.push_back(rest[1] == 'q' ? '"' : '\'');
      i += 6;
    } else if (starts_with(rest, "&#34;") || starts_with(rest, "&#39;")) {
      out.push_back(rest[3] == '4' ? '"' : '\'');
      i += 5;
    } else {
      out.push_back(s[i++]);
    }
  }
  return out;
}

// Matches name (lower case) at the start of s, where any letter may be written as a CSS escape. Returns how many
// characters it took, 0 when it does not match.
size_t match_ident(std::string_view s, std::string_view name) {
  size_t i = 0;
  for (char want : name) {
    if (i >= s.size()) return 0;
    char got = s[i++];
    if (got == '\\') {
      if (i >= s.size()) return 0;
      if (hex_value(s[i]) < 0) {
        got = s[i++];
      } else {
        uint32_t v = 0;
        for (int k = 0; k < 6 && i < s.size() && hex_value(s[i]) >= 0; ++k) {
          v = v * 16 + static_cast<uint32_t>(hex_value(s[i++]));
        }
        if (i < s.size() && is(s[i], kSpace)) ++i;
        got = v < 0x80 ? static_cast<char>(v) : '\0';
      }
    }
    if (lower(got) != want) return 0;
  }
  return i;
}

// The text without its CSS comments. One that is not closed runs to the end.
std::string without_comments(std::string_view s) {
  std::string out;
  for (size_t i = 0; i < s.size();) {
    const size_t open = std::min(s.find("/*", i), s.size());
    out.append(s, i, open - i);
    const size_t close = open < s.size() ? s.find("*/", open + 2) : std::string_view::npos;
    i = close == std::string_view::npos ? s.size() : close + 2;
  }
  return out;
}

// True when a CSS value can load an address in a way that url() and its argument do not show. image-set(), src() and
// image() take a string; attr() and expression() compute a value; progid: is a filter of old Internet Explorer.
// variables: custom properties count too. They need a style attribute or a style sheet to get a value, so var() in
// another attribute, such as fill="var(--accent)", can only use one of the page that shows the answer.
bool css_opaque(std::string_view s, bool variables) {
  for (std::string_view word : {"image-set", "src(", "image(", "attr(", "expression(", "progid:"}) {
    if (find_lower(s, word) != std::string_view::npos) return true;
  }
  return variables && (find_lower(s, "var(") != std::string_view::npos || s.find("--") != std::string_view::npos);
}

}  // namespace

// ------------------------------------------------------------------ hosts

HostSet::HostSet(const std::vector<std::string>& hosts) {
  for (const std::string& h : hosts) {
    if (starts_with(h, "*.")) {
      wild_.push_back(h.substr(2));
    } else {
      exact_.push_back(h);
    }
  }
  std::sort(exact_.begin(), exact_.end());
  std::sort(wild_.begin(), wild_.end());
}

bool HostSet::contains(std::string_view host) const {
  if (!host_shape(host)) return false;
  if (std::binary_search(exact_.begin(), exact_.end(), host)) return true;
  if (wild_.empty()) return false;
  // The part under a wildcard must be plain ASCII: "a<fullwidth dot>b.example.com" has other labels than it shows.
  for (size_t i = 0; i < host.size() && !high(host[i]); ++i) {
    if (host[i] == '.' && std::binary_search(wild_.begin(), wild_.end(), host.substr(i + 1))) return true;
  }
  return false;
}

std::optional<std::string> address_host(std::string_view address) {
  AddressParser p;
  if (!read_address(p, address)) return std::nullopt;
  return std::string(p.host());
}

bool address_allowed(std::string_view address, const HostSet& hosts) {
  AddressParser p;
  return read_address(p, address) && (p.host().empty() || hosts.contains(p.host()));
}

namespace {

// ------------------------------------------------------------------ leak check

// How a code point takes part in word matching. Both sides go through this, so what matters is that the same text
// written in the usual different ways gives the same words, not that every language is folded.
//   0         separator: spaces, punctuation, symbols
//   kSkip     ignored inside a word: soft hyphen, zero-width characters, combining marks, variation selectors
//   other     word character, folded; kSingle is set for scripts written without spaces (each character is a word)
constexpr uint32_t kSkip = 0xFFFFFFFFu;
constexpr uint32_t kSingle = 0x80000000u;

uint32_t word_char(uint32_t cp) {
  if (cp >= 0xFF01 && cp <= 0xFF5E) cp -= 0xFEE0;  // full-width forms
  if (cp < 0x80) return alnum(static_cast<char>(cp)) ? static_cast<uint32_t>(lower(static_cast<char>(cp))) : 0;
  if (cp < 0xC0) return cp == 0xAD ? kSkip : cp == 0xAA || cp == 0xB5 || cp == 0xBA ? cp : 0;
  if (cp < 0x100) {  // Latin-1 letters without their accents, so composed and decomposed text agree
    constexpr std::string_view base = "aaaaaa.ceeeeiiii.nooooo..uuuuy..aaaaaa.ceeeeiiii.nooooo..uuuuy.y";  // '.': none
    if (cp == 0xD7 || cp == 0xF7) return 0;
    const char b = base[cp - 0xC0];
    if (b != '.') return static_cast<uint32_t>(b);
    return cp < 0xDF ? cp + 0x20 : cp;
  }
  if (cp >= 0x0300 && cp <= 0x036F) return kSkip;
  if (cp >= 0x0391 && cp <= 0x03A9) return cp + 0x20;  // Greek
  if (cp >= 0x0410 && cp <= 0x042F) return cp + 0x20;  // Cyrillic
  if (cp >= 0x0400 && cp <= 0x040F) return cp + 0x50;
  if (cp >= 0x2000 && cp <= 0x2BFF) return (cp >= 0x200B && cp <= 0x200F) || cp == 0x2060 ? kSkip : 0;
  if (cp >= 0x3000 && cp <= 0x3020) return 0;
  if (cp >= 0x3040 && cp <= 0x9FFF) return cp | kSingle;                      // kana, CJK
  if (cp >= 0xF900 && cp <= 0xFAFF) return cp | kSingle;
  if (cp >= 0x20000 && cp <= 0x3FFFF) return cp | kSingle;
  if (cp >= 0x0E00 && cp <= 0x0EFF) return cp | kSingle;                      // Thai, Lao
  if ((cp >= 0xFE00 && cp <= 0xFE0F) || cp == 0xFEFF) return kSkip;
  if ((cp >= 0xFE10 && cp <= 0xFE6F) || (cp >= 0xFF5F && cp <= 0xFFFF)) return 0;
  if (cp >= 0x1F000 && cp <= 0x1FAFF) return 0;                               // emoji
  return cp;
}

constexpr uint64_t kHashSeed = 14695981039346656037ull;
constexpr uint64_t hash_char(uint64_t h, uint32_t c) { return (h ^ c) * 1099511628211ull; }

// Suffix automaton over the words of the system prompt: after each word of the answer, the length of the longest run
// of words that ends there and stands in the prompt. Constant time per word, whatever either side repeats.
class LeakIndex {
 public:
  explicit LeakIndex(std::string_view text) {
    states_.push_back(State{});
    uint64_t h = kHashSeed;
    uint32_t len = 0;
    auto end_word = [&] {
      if (len > 0) add(h);
      longest_word_ = std::max(longest_word_, len);
      h = kHashSeed;
      len = 0;
    };
    for (size_t i = 0; i < text.size();) {
      size_t n = sequence_length(static_cast<unsigned char>(text[i]));
      if (i + n > text.size()) n = 1;
      const uint32_t w = word_char(n == 1 && high(text[i]) ? 0xFFFD : code_point(text.data() + i, n));
      i += n;
      if (w == kSkip) continue;
      if (w == 0 || (w & kSingle) != 0) end_word();
      if (w == 0) continue;
      h = hash_char(h, w);
      ++len;
      if ((w & kSingle) != 0) end_word();
    }
    end_word();
  }

  uint32_t longest_word() const { return longest_word_; }  // in characters

  // Moves (state, run) by one word and returns the new run.
  uint32_t advance(uint32_t& state, uint32_t run, uint64_t word) const {
    const auto id = ids_.find(word);
    if (id == ids_.end()) {
      state = 0;
      return 0;
    }
    uint32_t to = next(state, id->second);
    while (to == kNone && state != 0) {
      state = states_[state].link;
      run = states_[state].len;
      to = next(state, id->second);
    }
    if (to == kNone) return 0;
    state = to;
    return run + 1;
  }

 private:
  static constexpr uint32_t kNone = 0xFFFFFFFFu;
  struct State {
    uint32_t len = 0;
    uint32_t link = 0;
    uint32_t first_edge = kNone;
  };
  struct Edge {
    uint32_t word;
    uint32_t next_edge;
  };

  static uint64_t key(uint32_t state, uint32_t word) { return (static_cast<uint64_t>(state) << 32) | word; }
  uint32_t next(uint32_t state, uint32_t word) const {
    const auto it = to_.find(key(state, word));
    return it == to_.end() ? kNone : it->second;
  }
  void set(uint32_t state, uint32_t word, uint32_t to) {
    const auto [it, fresh] = to_.insert_or_assign(key(state, word), to);
    (void)it;
    if (!fresh) return;
    edges_.push_back(Edge{word, states_[state].first_edge});
    states_[state].first_edge = static_cast<uint32_t>(edges_.size() - 1);
  }

  void add(uint64_t hash) {
    const uint32_t w = ids_.try_emplace(hash, static_cast<uint32_t>(ids_.size())).first->second;
    const auto cur = static_cast<uint32_t>(states_.size());
    states_.push_back(State{states_[last_].len + 1, 0, kNone});
    uint32_t p = last_;
    last_ = cur;
    bool root_done = false;
    while (!root_done && next(p, w) == kNone) {
      set(p, w, cur);
      root_done = p == 0;
      p = states_[p].link;
    }
    if (root_done) return;
    const uint32_t q = next(p, w);
    if (states_[q].len == states_[p].len + 1) {
      states_[cur].link = q;
      return;
    }
    const auto clone = static_cast<uint32_t>(states_.size());
    states_.push_back(State{states_[p].len + 1, states_[q].link, kNone});
    for (uint32_t e = states_[q].first_edge; e != kNone; e = edges_[e].next_edge) {
      set(clone, edges_[e].word, next(q, edges_[e].word));
    }
    for (;;) {
      if (next(p, w) != q) break;
      set(p, w, clone);
      if (p == 0) break;
      p = states_[p].link;
    }
    states_[q].link = clone;
    states_[cur].link = clone;
  }

  std::vector<State> states_;
  std::vector<Edge> edges_;
  std::unordered_map<uint64_t, uint32_t> to_;
  std::unordered_map<uint64_t, uint32_t> ids_;
  uint32_t last_ = 0;
  uint32_t longest_word_ = 0;
};

// The last layer: passes text on, and holds it back while a run of kLeakHoldWords or more is open (Block only).
class Leak {
 public:
  Leak(std::string_view system, bool block) : index_(system), block_(block) {}

  // False when the run reached kLeakWords in block mode: nothing more may be released.
  bool put(const char* p, size_t n, std::string& out) {
    const uint32_t w = word_char(code_point(p, n));
    const bool word = w != 0 && w != kSkip;
    if ((w == 0 || (word && (w & kSingle) != 0)) && !end_word(out)) return false;
    if (word && len_ == 0) starts_[words_ % kLeakWords] = base_ + held_.size();
    if (holding_) {
      held_.append(p, n);
    } else {
      out.append(p, n);
      base_ += n;
    }
    if (word) {
      hash_ = hash_char(hash_, w);
      ++len_;
      if ((w & kSingle) != 0) return end_word(out);
      if (len_ > index_.longest_word() && run_ > 0) {  // cannot match any more
        run_ = 0;
        state_ = 0;
        holding_ = false;
      }
    }
    if (!holding_ || held_.size() > kMaxHoldBytes) release(held_.size(), out);
    return true;
  }

  bool finish(std::string& out) {
    if (!end_word(out)) return false;
    release(held_.size(), out);
    return true;
  }

  size_t held_bytes() const { return held_.size(); }
  uint32_t longest_run() const { return longest_run_; }
  void drop() { held_.clear(); }

 private:
  bool end_word(std::string& out) {
    if (len_ == 0) return true;
    run_ = index_.advance(state_, run_, hash_);
    ++words_;
    len_ = 0;
    hash_ = kHashSeed;
    longest_run_ = std::max(longest_run_, run_);
    if (!block_) return true;
    if (run_ >= kLeakWords) return false;
    holding_ = run_ >= kLeakHoldWords;
    if (!holding_) {
      release(held_.size(), out);
    } else {  // words before the open run can go
      const uint64_t start = starts_[(words_ - run_) % kLeakWords];
      if (start > base_) release(static_cast<size_t>(start - base_), out);
    }
    return true;
  }

  void release(size_t n, std::string& out) {
    if (n == 0) return;
    out.append(held_, 0, n);
    held_.erase(0, n);
    base_ += n;
  }

  LeakIndex index_;
  bool block_;
  uint32_t state_ = 0;  // index_ state
  uint32_t run_ = 0;    // words
  uint32_t longest_run_ = 0;
  uint64_t hash_ = kHashSeed;
  uint32_t len_ = 0;     // characters of the open word
  uint64_t words_ = 0;   // complete words so far
  uint64_t base_ = 0;    // offset of held_[0] in the text
  bool holding_ = false;
  std::string held_;
  std::array<uint64_t, kLeakWords> starts_{};  // offsets of the last words
};

// Schemes that are held as a word, so that nothing of the address is released. Others are found at "://".
constexpr std::string_view kBareSchemes[] = {"https://", "http://", "www.", "mailto:", "xmpp:", "ftp://"};

// Unicode spaces and CJK punctuation: a bare URL being removed ends here. Clients differ on it, but what follows has
// no scheme and no host, so it is text either way; without it a removal in Chinese or Japanese would eat a sentence.
bool ends_removal(uint32_t cp) {
  return cp == 0xA0 || (cp >= 0x2000 && cp <= 0x200A) || cp == 0x2028 || cp == 0x2029 || cp == 0x202F || cp == 0x205F ||
         (cp >= 0x3000 && cp <= 0x3002) || (cp >= 0x3008 && cp <= 0x3011) || cp == 0xFF01 || cp == 0xFF08 ||
         cp == 0xFF09 || cp == 0xFF0C || cp == 0xFF1A || cp == 0xFF1B || cp == 0xFF1F;
}

}  // namespace

// ------------------------------------------------------------------ the scanner

class EgressScanner::Impl {
 public:
  explicit Impl(const Config& cfg) : hosts_(cfg.hosts), images_(cfg.images), links_(cfg.links) {
    if (cfg.leak == Action::Strip || cfg.leak > Action::Block || images_ > Action::Block || links_ > Action::Block ||
        cfg.system.size() > kMaxInputBytes) {
      valid_ = false;
      return;
    }
    hold_bare_ = links_ >= Action::Strip;
    if (cfg.leak != Action::Allow) leak_ = std::make_unique<Leak>(cfg.system, cfg.leak == Action::Block);
  }

  Result<std::string> feed(std::string_view chunk) {
    if (!valid_) return Status(Code::Invalid, "egress: bad configuration");
    if (done_) return Status(Code::Invalid, "egress: the stream is finished");
    if (chunk.size() > kMaxInputBytes) return Status(Code::Invalid, "egress: a chunk is over 16 MiB");
    out_.clear();
    if (blocked_ == Blocked::None) {
      out_.reserve(chunk.size());
      control(chunk);
    }
    return std::move(out_);
  }

  Result<std::string> finish() {
    if (!valid_) return Status(Code::Invalid, "egress: bad configuration");
    if (done_) return Status(Code::Invalid, "egress: the stream is finished");
    done_ = true;
    out_.clear();
    if (blocked_ == Blocked::None) end();
    return std::move(out_);
  }

  size_t held_bytes() const {
    if (blocked_ != Blocked::None) return 0;
    return seq_len_ + (cr_ ? 1u : 0u) + held_.size() + tail_punct_.size() + (leak_ ? leak_->held_bytes() : 0);
  }
  Blocked blocked() const { return blocked_; }
  const Counts& counts() {
    if (leak_) counts_.leak_run = leak_->longest_run();
    return counts_;
  }

 private:
  // ---------------------------------------------------------------- layer 1: control codes and UTF-8

  enum class Esc : uint8_t { None, Escape, Intermediate, Csi, String, StringEscape };

  void control(std::string_view s) {
    size_t i = 0;
    while (i < s.size() && blocked_ == Blocked::None) {
      if (seq_len_ == 0 && esc_ == Esc::None && !cr_) {
        size_t e = i;
        while (e < s.size() && !high(s[e]) && ((s[e] >= 0x20 && s[e] != 0x7F) || s[e] == '\n' || s[e] == '\t')) ++e;
        if (e > i) {
          ascii(s.substr(i, e - i));
          i = e;
          continue;
        }
      }
      utf8(s[i++]);
    }
  }

  // Collects one code point. A byte that cannot continue the sequence ends it as U+FFFD and is read again.
  void utf8(char ch) {
    const auto b = static_cast<unsigned char>(ch);
    if (seq_len_ > 0) {
      const auto lead = static_cast<unsigned char>(seq_[0]);
      unsigned char lo = 0x80;
      unsigned char hi = 0xBF;
      if (seq_len_ == 1) {
        if (lead == 0xE0) lo = 0xA0;
        if (lead == 0xED) hi = 0x9F;
        if (lead == 0xF0) lo = 0x90;
        if (lead == 0xF4) hi = 0x8F;
      }
      if (b >= lo && b <= hi) {
        seq_[seq_len_++] = ch;
        if (seq_len_ == sequence_length(lead)) {
          const size_t n = seq_len_;
          seq_len_ = 0;
          char_in(seq_.data(), n);
        }
        return;
      }
      seq_len_ = 0;
      char_in("\xEF\xBF\xBD", 3);
      if (blocked_ != Blocked::None) return;
    }
    if (b < 0x80) {
      char_in(&ch, 1);
    } else if (b >= 0xC2 && b <= 0xF4) {
      seq_[0] = ch;
      seq_len_ = 1;
    } else {
      char_in("\xEF\xBF\xBD", 3);
    }
  }

  // One valid code point: drops control codes and escape sequences, passes the rest on.
  void char_in(const char* p, size_t n) {
    const uint32_t cp = code_point(p, n);
    switch (esc_) {
      case Esc::StringEscape:
        if (cp == '\\') {
          esc_ = Esc::None;
          return;
        }
        ++counts_.control;  // ESC ends the string and starts another sequence
        [[fallthrough]];
      case Esc::Escape:
        if (escape(cp)) return;
        break;
      case Esc::Intermediate:
        if (cp >= 0x20 && cp <= 0x2F) return;
        esc_ = Esc::None;
        if (cp >= 0x30 && cp <= 0x7E) return;
        break;
      case Esc::Csi:
        if (cp >= 0x20 && cp <= 0x3F) return;
        if (cp >= 0x40 && cp <= 0x7E) {
          esc_ = Esc::None;
          return;
        }
        if (cp < 0x20 && cp != 0x1B && cp != '\n' && cp != '\t') {  // terminals act on it and read on; CAN, SUB cancel
          if (cp == 0x18 || cp == 0x1A) esc_ = Esc::None;
          return;
        }
        if (cp == 0x7F) return;
        esc_ = Esc::None;
        break;
      case Esc::String:
        if (cp == 0x1B) {
          esc_ = Esc::StringEscape;
        } else if (cp == 0x9C || cp == 0x18 || cp == 0x1A || (cp == 0x07 && osc_)) {
          esc_ = Esc::None;
        }
        return;
      case Esc::None:
        break;
    }
    if (cp == '\r') {
      if (cr_) ++counts_.control;
      cr_ = true;
      return;
    }
    if ((cp < 0x20 && cp != '\n' && cp != '\t') || (cp >= 0x7F && cp <= 0x9F) || (cp >= 0xE0000 && cp <= 0xE007F)) {
      ++counts_.control;
      if (cp == 0x1B) esc_ = Esc::Escape;
      if (cp == 0x9B) esc_ = Esc::Csi;
      if (cp == 0x9D || cp == 0x90 || cp == 0x98 || cp == 0x9E || cp == 0x9F) {
        esc_ = Esc::String;
        osc_ = cp == 0x9D;
      }
      return;
    }
    if (cr_) {
      cr_ = false;
      if (cp == '\n') {
        step("\r", 1);
      } else {
        ++counts_.control;
      }
    }
    step(p, n);
  }

  // The code point after ESC. True when it belongs to the sequence.
  bool escape(uint32_t cp) {
    esc_ = Esc::None;
    if (cp == '[') {
      esc_ = Esc::Csi;
    } else if (cp == ']' || cp == 'P' || cp == 'X' || cp == '^' || cp == '_') {
      esc_ = Esc::String;
      osc_ = cp == ']';
    } else if (cp >= 0x20 && cp <= 0x2F) {
      esc_ = Esc::Intermediate;
    } else if (cp < 0x30 || cp > 0x7E) {
      return false;
    }
    return true;
  }

  // ---------------------------------------------------------------- layer 2: output side

  // Every released character goes through put(), which keeps what later characters are judged by: the last 64
  // characters, the place in the line and paragraph, the open HTML tag readings and the open CSS rule.
  void put(char c) {
    if (in_style_) count_style(c);
    if (html_ != 0 || last() == '<') html(c);
    if (at_open_) at_word(c);
    if (c == '\n') {
      if (line_blank_) new_paragraph();
      line_prefix_ = true;
      line_blank_ = true;
    } else {
      if (line_prefix_ && !is(c, kLinePrefix)) line_prefix_ = false;
      if (line_blank_ && !is(c, kSpace) && c != '>') line_blank_ = false;
    }
    if (brackets_ != 0 && (c == '<' || c == '\\' || c == '`')) odd_image_ = true;
    if (css_strings_ && (c == ';' || c == '{' || c == '}')) css_strings_ = false;
    ring_[ring_pos_++ % ring_.size()] = c;
    if (!leak_) {
      out_.push_back(c);
    } else if (!high(c)) {
      release(&c, 1);
    }
  }

  void put(const char* p, size_t n) {
    // A client may drop a byte order mark or trim the line: a reference definition can still start after it.
    const bool prefix = n > 1 && line_prefix_ && invisible(code_point(p, n));
    for (size_t i = 0; i < n; ++i) put(p[i]);
    if (prefix) line_prefix_ = true;
    if (leak_ && n > 1) release(p, n);
  }

  // True while put() has nothing to keep but the characters themselves.
  bool quiet() const {
    return html_ == 0 && !in_style_ && !leak_ && !line_prefix_ && !line_blank_ && !at_open_ && !css_strings_ && brackets_ == 0;
  }

  // put() for characters other than newlines while quiet().
  void put_run(std::string_view s) {
    out_.append(s);
    s.remove_prefix(s.size() - std::min(s.size(), ring_.size()));
    const size_t at = ring_pos_ % ring_.size();
    const size_t first = std::min(s.size(), ring_.size() - at);
    std::copy_n(s.data(), first, ring_.data() + at);
    std::copy_n(s.data() + first, s.size() - first, ring_.data());
    ring_pos_ += s.size();
  }

  void put_text(std::string_view s) {
    if (quiet() && last() != '<' && s.find('\n') == std::string_view::npos) {
      put_run(s);
      return;
    }
    for (size_t i = 0; i < s.size() && blocked_ == Blocked::None;) {
      const size_t n = sequence_length(static_cast<unsigned char>(s[i]));
      put(s.data() + i, n);
      i += n;
    }
  }

  void release(const char* p, size_t n) {
    if (blocked_ == Blocked::None && !leak_->put(p, n, out_)) block(Blocked::Leak);
  }

  char last(size_t back = 0) const { return ring_[(ring_pos_ - 1 - back) % ring_.size()]; }

  // Bytes of invisible() characters at the end of the released text, at most the ring.
  size_t invisible_tail() const {
    size_t k = 0;
    while (k + 4 < ring_.size()) {
      std::array<char, 4> seq{};
      size_t n = 1;
      while (n < 4 && (static_cast<unsigned char>(last(k + n - 1)) & 0xC0) == 0x80) ++n;
      for (size_t i = 0; i < n; ++i) seq[i] = last(k + n - 1 - i);
      if (n == 1 || !invisible(code_point(seq.data(), n))) break;
      k += n;
    }
    return k;
  }

  void new_paragraph() {
    brackets_ = 0;
    depth_ = 0;
    unsure_ = false;
    odd_image_ = false;
    def_open_ = false;
    if (!style_seen_) css_strings_ = false;
  }

  // HTML tags. Quotes are ambiguous when the text is not only HTML, so html_ is the set of states that some reading
  // gives: every "<letter" adds a reading that starts there. While html_ is not empty, "name=" is an attribute.
  static constexpr uint8_t kTag = 1;        // between attributes, or in a name
  static constexpr uint8_t kBefore = 2;     // after '='
  static constexpr uint8_t kDouble = 4;     // in a "..." value
  static constexpr uint8_t kSingleQ = 8;    // in a '...' value
  static constexpr uint8_t kUnquoted = 16;  // in a value without quotes

  void html(char c) {
    const uint8_t s = html_;
    uint8_t to = 0;
    const bool space = is(c, kSpace);
    if ((s & kTag) != 0 && c != '>') to |= c == '=' ? kTag | kBefore : kTag;
    if ((s & kBefore) != 0) {
      to |= space ? kBefore : c == '"' ? kDouble : c == '\'' ? kSingleQ : c == '>' ? 0 : kUnquoted;
    }
    if ((s & kDouble) != 0) to |= c == '"' ? kTag : kDouble;
    if ((s & kSingleQ) != 0) to |= c == '\'' ? kTag : kSingleQ;
    if ((s & kUnquoted) != 0) to |= space ? kTag : c == '>' ? 0 : kUnquoted;
    bool opened = false;
    if (style_tag_ != 0) style_tag_ = style_tag(style_tag_, c, opened);
    if (last() == '<' && is(c, kAlpha)) {
      to |= kTag;
      tag_.clear();
      tag_open_ = true;
    }
    if (tag_open_) {
      if (alnum(c) || c == '-') {
        if (tag_.size() < 8) tag_.push_back(lower(c));
      } else {
        tag_open_ = false;
        if (tag_ != "a" && tag_ != "area") loads_ = true;
        if (tag_ == "style") {
          style_seen_ = true;
          if (space || c == '/') style_tag_ |= kName;
          if (c == '>') opened = true;
        }
      }
    }
    if (opened && images_ != Action::Allow && !in_style_) {
      in_style_ = true;
      style_counted_ = false;
      style_end_ = 0;
    }
    html_ = to;
    equals_ = c == '=' || (equals_ && space);
    if (to == 0) {
      loads_ = false;
      name_.clear();
    } else if (name_char(c)) {
      if (name_ended_) name_.clear();
      if (name_.size() <= kMaxAttributeName) name_.push_back(lower(c));
      name_ended_ = false;
    } else if (space) {
      name_ended_ = true;
    } else {
      name_.clear();
    }
  }

  // <style> tags. Where one ends decides where its content starts, so this follows the HTML tokenizer exactly, for
  // every "<style" that some reading takes for a tag: the text before it can hold an open quote or comment.
  static constexpr uint8_t kName = 1;        // before an attribute name
  static constexpr uint8_t kInName = 2;      // in one
  static constexpr uint8_t kAfterName = 4;   // after one and a space
  static constexpr uint8_t kValue = 8;       // after '='
  static constexpr uint8_t kValueDouble = 16;
  static constexpr uint8_t kValueSingle = 32;
  static constexpr uint8_t kValuePlain = 64;

  // The states after c. Sets opened when c ends the tag in one of them.
  static uint8_t style_tag(uint8_t s, char c, bool& opened) {
    const bool space = is(c, kSpace);
    unsigned to = 0;
    if ((s & kName) != 0 && c != '>') to |= space || c == '/' ? kName : kInName;
    if ((s & kInName) != 0 && c != '>') to |= space ? kAfterName : c == '/' ? kName : c == '=' ? kValue : kInName;
    if ((s & kAfterName) != 0 && c != '>') to |= space ? kAfterName : c == '/' ? kName : c == '=' ? kValue : kInName;
    if ((s & kValue) != 0 && c != '>') {
      to |= space ? kValue : c == '"' ? kValueDouble : c == '\'' ? kValueSingle : kValuePlain;
    }
    if ((s & kValueDouble) != 0) to |= c == '"' ? kName : kValueDouble;
    if ((s & kValueSingle) != 0) to |= c == '\'' ? kName : kValueSingle;
    if ((s & kValuePlain) != 0 && c != '>') to |= space ? kName : kValuePlain;
    if (c == '>' && (s & ~(kValueDouble | kValueSingle)) != 0) opened = true;
    return static_cast<uint8_t>(to);
  }

  static constexpr std::string_view kStyleEnd = "</style";
  enum class InStyle : uint8_t { Maybe, Content, End };  // End: the element ended before this character

  // One character of the content of a <style> element. Maybe: what is open may be the start of the end tag.
  InStyle style_content(char c) {
    if (style_end_ == kStyleEnd.size() && (is(c, kSpace) || c == '/' || c == '>')) return InStyle::End;
    if (style_end_ < kStyleEnd.size() && lower(c) == kStyleEnd[style_end_]) {
      ++style_end_;
      return InStyle::Maybe;
    }
    style_end_ = c == '<' ? 1 : 0;
    return InStyle::Content;
  }

  // Images are only counted: an element with content is one, and refuse() leaves out what is inside.
  void count_style(char c) {
    const InStyle s = style_content(c);
    if (s == InStyle::End) in_style_ = false;
    if (s == InStyle::Content) count_style();
  }

  void count_style() {
    if (!style_counted_) ++counts_.image;
    style_counted_ = true;
  }

  // The word after '@', until it ends: "import" makes the next strings addresses.
  void at_word(char c) {
    const bool after_hex = is(c, kSpace) && at_.size() >= 2 && hex_value(at_.back()) >= 0 && ends_in_hex_escape(at_);
    if (at_.size() < 64 && (alnum(c) || c == '-' || c == '_' || c == '\\' || high(c) || after_hex)) {
      at_.push_back(c);
      return;
    }
    at_open_ = false;
    if (!at_.empty() && match_ident(at_, "import") == at_.size()) css_strings_ = true;
  }

  static bool ends_in_hex_escape(std::string_view s) {
    size_t k = 0;
    while (k < 6 && k < s.size() && hex_value(s[s.size() - 1 - k]) >= 0) ++k;
    return k > 0 && k < s.size() && s[s.size() - 1 - k] == '\\';
  }

  // True when the released text ends with the CSS function name. Outside a tag and before any <style>, only the
  // lower-case spelling counts: "new URL(" is JavaScript, and nothing would read the text as CSS.
  bool ends_with_function(std::string_view name, bool prefix_ok) const {
    const bool css = style_seen_ || html_ != 0;
    size_t k = 0;
    while (k < name.size() && (css ? lower(last(k)) : last(k)) == name[name.size() - 1 - k]) ++k;
    if (k == name.size()) {
      const char before = last(k);
      return (prefix_ok && before == '-') || !(alnum(before) || before == '_' || before == '-');
    }
    if (!css) return false;
    std::array<char, 64> tail;  // spelled with escapes, from any start
    bool escapes = false;
    for (size_t i = 0; i < tail.size(); ++i) {
      tail[i] = last(tail.size() - 1 - i);
      escapes |= tail[i] == '\\';
    }
    const std::string_view t(tail.data(), tail.size());
    for (size_t i = 0; escapes && i < t.size(); ++i) {
      const size_t used = match_ident(t.substr(i), name);
      if (used > 0 && i + used == t.size()) return true;
    }
    return false;
  }

  // ---------------------------------------------------------------- layer 2: policy

  Action action(Class c) const {
    return c == Class::Image ? images_ : c == Class::Link ? links_ : std::max(images_, links_);
  }

  // Counts one unlisted address and returns what to do with it. Block has taken effect on return.
  Action refuse(Class c) {
    const Action a = action(c);
    const bool image = c == Class::Image || (c == Class::Either && images_ >= links_);
    if (a == Action::Allow || (image && in_style_)) return a;  // count_style() has it
    ++(image ? counts_.image : counts_.link);
    if (a == Action::Strip) ++(image ? counts_.image_stripped : counts_.link_stripped);
    if (a == Action::Block) block(image ? Blocked::Images : Blocked::Links);
    return a;
  }

  void block(Blocked why) {
    blocked_ = why;
    held_.clear();
    tail_punct_.clear();
    seq_len_ = 0;
    cr_ = false;
    if (leak_) leak_->drop();
  }

  // ---------------------------------------------------------------- layer 2: input side

  enum class State : uint8_t {
    Text,
    Word,         // held_ may become a bare scheme
    Lead,         // spaces before an address
    Address,      // held_ is an address that parser_ has not settled
    After,        // held_ is the punctuation after a listed host
    Whole,        // held_ is an attribute value that is judged as a whole
    Drop,         // removing the rest of an address that kind_ delimits
    Host,         // held_ is a bare URL up to its host
    DropBare,     // removing the rest of a bare URL or autolink
    AngleScheme,  // held_ follows '<' and may be a scheme
    Angle,        // held_ is an autolink that has no host
    StyleText,    // removing the content of a <style> element; held_ may be the start of its end tag
  };
  enum class Kind : uint8_t { Paren, Definition, Angle, Css, CssString, Unquoted, Quoted };

  // A run of printable ASCII, tabs and newlines. Same result as step() on each character.
  void ascii(std::string_view s) {
    size_t i = 0;
    while (i < s.size() && blocked_ == Blocked::None) {
      if (state_ == State::Text && quiet() && last() != '<') {
        size_t e = i;
        char before = last();
        while (e < s.size()) {
          const uint8_t k = kClass[static_cast<unsigned char>(s[e])];
          if ((k & kPlain) == 0 || (hold_bare_ && (k & kBareStart) != 0 && !alnum(before))) break;
          before = s[e++];
        }
        if (e > i) {
          put_run(s.substr(i, e - i));
          i = e;
          continue;
        }
      }
      step(s.data() + i, 1);
      ++i;
    }
  }

  // Runs text that was held through the scanner again.
  void replay(const std::string& s, bool no_bare, bool no_css) {
    const bool bare = no_bare_;
    const bool css = no_css_;
    no_bare_ |= no_bare;
    no_css_ |= no_css;
    ++replays_;
    for (size_t i = 0; i < s.size();) {
      const size_t n = sequence_length(static_cast<unsigned char>(s[i]));
      step(s.data() + i, n);
      i += n;
    }
    --replays_;
    no_bare_ = bare;
    no_css_ = css;
  }

  std::string take_held() {
    std::string s;
    s.swap(held_);
    return s;
  }

  // One code point. A handler returns true when it used the character, false to have it read again in the new state.
  void step(const char* p, size_t n) {
    bool used = false;
    while (!used && blocked_ == Blocked::None) {
      if (in_style_ && images_ >= Action::Strip) {  // nothing is held: the '>' of the tag was just released
        in_style_ = false;
        state_ = State::StyleText;
      }
      switch (state_) {
        case State::Text: used = text(p, n); break;
        case State::Word: used = word(*p); break;
        case State::Lead: used = lead(p, n); break;
        case State::Address: used = address(p, n); break;
        case State::After: used = after(p, n); break;
        case State::Whole: used = whole(p, n); break;
        case State::Drop: used = drop(*p); break;
        case State::Host: used = host(p, n); break;
        case State::DropBare: used = drop_bare(p, n); break;
        case State::AngleScheme: used = angle_scheme(*p); break;
        case State::Angle: used = angle(p, n); break;
        case State::StyleText: used = style_text(*p); break;
      }
    }
  }

  // End of the stream: settles what is held as if a space followed.
  void end() {
    if (seq_len_ > 0) {
      seq_len_ = 0;
      char_in("\xEF\xBF\xBD", 3);
    }
    if (cr_) {
      cr_ = false;
      ++counts_.control;
    }
    while (state_ != State::Text && blocked_ == Blocked::None) {
      switch (state_) {
        case State::Text: break;
        case State::Word: word_end(); break;
        case State::Lead: state_ = State::Text; break;
        case State::Address: address_end(); break;
        case State::After: after_end(false); break;
        case State::Whole: whole_end(); break;
        case State::Drop: drop_end(true, true); break;
        case State::Host: host_end(true); break;
        case State::DropBare: drop_bare_end(); break;
        case State::AngleScheme:
        case State::Angle: angle_release(); break;
        case State::StyleText:
          held_.clear();
          state_ = State::Text;
          if (style_end_ > 0) refuse_style();
          break;
      }
    }
    if (in_style_ && images_ == Action::Observe && style_end_ > 0) count_style();
    if (blocked_ == Blocked::None && leak_ && !leak_->finish(out_)) block(Blocked::Leak);
  }

  bool text(const char* p, size_t n) {
    const char c = *p;
    if (n > 1) {
      put(p, n);
      return true;
    }
    switch (c) {
      case '[': {
        const bool image = last() == '!';
        if (line_prefix_) def_open_ = true;
        if (depth_ == 64 && (brackets_ >> 63) != 0) unsure_ = true;
        brackets_ = (brackets_ << 1) | (image ? 1u : 0u);
        if (depth_ < 64) ++depth_;
        if (image && last(1) == '\\') odd_image_ = true;
        put(c);
        return true;
      }
      case ']':
        close_bracket();
        put(c);
        return true;
      case '(':
        if (last() == ']') {
          put(c);
          start(Kind::Paren, closed_);
          return true;
        }
        if (!no_css_ && ends_with_function("url", false)) {
          put(c);
          start(Kind::Css, Class::Image);
          return true;
        }
        if (ends_with_function("image-set", true)) css_strings_ = true;
        put(c);
        return true;
      case ':':
        if (last() == ']' && closed_def_) {
          put(c);
          line_prefix_ = true;  // a footnote may hold another definition
          start(Kind::Definition, Class::Either);
          return true;
        }
        put(c);
        if (observe_bare() && (ends_with_scheme("mailto", 1) || ends_with_scheme("xmpp", 1))) start_host(true, false);
        return true;
      case '.':
        // "www." counts inside a word too: some Markdown renderers link it there.
        if (lower(last()) == 'w' && lower(last(1)) == 'w' && lower(last(2)) == 'w' && !no_bare_ &&
            links_ != Action::Allow) {
          if (hold_bare_) {
            held_.push_back(c);
          } else {
            put(c);
          }
          start_host(false, true);
          return true;
        }
        put(c);
        return true;
      case '/':
        if (last() == '/' && last(1) == ':' && scheme_char(last(2)) && !no_bare_ && links_ != Action::Allow) {
          // With hold_bare_, http and https at the start of a word never get here: see word().
          secure_ = ends_with_scheme("https", 2);
          const bool known = !hold_bare_ && (secure_ || ends_with_scheme("http", 2));
          if (hold_bare_) {
            held_.push_back(c);
          } else {
            put(c);
          }
          start_host(!known, false);
          return true;
        }
        put(c);
        return true;
      case '"':
      case '\'':
        put(c);
        if (css_strings_ && !no_css_) {  // a closing quote too: which one closes depends on comments and escapes
          quote_ = c;
          start(Kind::CssString, Class::Image);
          begin(true);
        }
        return true;
      case '=':
        if (html_ != 0) {
          for (const Attribute& a : kAttributes) {
            if (a.name != name_) continue;
            put(c);
            value_ = a.value;
            const Class cls = a.cls != Class::Href ? a.cls : loads_ ? Class::Image : Class::Link;
            start(Kind::Unquoted, cls);
            return true;
          }
        }
        put(c);
        return true;
      case '@':
        put(c);
        at_.clear();
        at_open_ = true;
        return true;
      default:
        break;
    }
    if (is(c, kAlpha) && links_ != Action::Allow && !no_bare_) {
      if (last() == '<' && !no_angle_) {
        held_.push_back(c);
        state_ = State::AngleScheme;
        return true;
      }
      if (hold_bare_ && is(c, kBareStart) && !alnum(last())) {
        held_.push_back(c);
        state_ = State::Word;
        return true;
      }
    }
    put(c);
    return true;
  }

  // Which kind of address may follow this ']'. Brackets inside code, tags or escapes can pair up in another way than
  // here, so a '!' bracket that is still open, or that closed next to such characters, makes the class Either.
  void close_bracket() {
    closed_def_ = def_open_;
    if (last() != '\\') def_open_ = false;
    if (depth_ == 0) {
      closed_ = Class::Either;
      return;
    }
    const bool image = (brackets_ & 1) != 0;
    brackets_ >>= 1;
    --depth_;
    if (image) {
      closed_ = odd_image_ ? Class::Either : Class::Image;
      if (odd_image_) unsure_ = true;
      if (brackets_ == 0) odd_image_ = false;
    } else {
      closed_ = brackets_ != 0 || unsure_ ? Class::Either : Class::Link;
    }
  }

  // ---- content of <style> elements, when images are removed or refused

  bool style_text(char c) {
    switch (style_content(c)) {
      case InStyle::Maybe:
        held_.push_back(c);
        return true;
      case InStyle::Content:
        held_.assign(style_end_, '<');  // style_end_ is 1 after a '<'
        refuse_style();
        return true;
      case InStyle::End:
        break;
    }
    state_ = State::Text;
    put_text(take_held());
    return false;
  }

  void refuse_style() {
    if (!style_counted_) refuse(Class::Image);
    style_counted_ = true;
  }

  // ---- addresses with delimiters

  void start(Kind kind, Class cls) {
    kind_ = kind;
    cls_ = cls;
    newline_ = false;
    state_ = State::Lead;
  }

  void begin(bool quoted) {
    parser_.reset(quoted, bare_before_);
    bare_before_ = false;
    state_ = State::Address;
  }

  bool attribute() const { return kind_ == Kind::Unquoted || kind_ == Kind::Quoted; }

  bool lead(const char* p, size_t n) {
    const char c = *p;
    if (is(c, kSpace)) {
      put(c);
      if (c == '\n') {
        if (newline_ && (kind_ == Kind::Paren || kind_ == Kind::Definition)) {
          state_ = State::Text;
          bare_before_ = false;
        }
        newline_ = true;
      }
      return true;
    }
    if (kind_ == Kind::Paren || kind_ == Kind::Definition) {
      // Some Markdown renderers skip every Unicode space here, and look for '<' or the address after it.
      if (n > 1 && !bare_before_ && invisible(code_point(p, n))) {
        put(p, n);
        newline_ = false;  // a line that holds one is not blank
        return true;
      }
      if (c == '>' && newline_) {  // block quote
        put(c);
        return true;
      }
      if (c == '<') {
        put(c);
        kind_ = Kind::Angle;
        begin(true);
        return true;
      }
      begin(false);
      return false;
    }
    if (c == '"' || c == '\'') {
      put(c);
      quote_ = c;
      kind_ = kind_ == Kind::Css ? Kind::CssString : Kind::Quoted;
    }
    if (attribute() && value_ != Value::Url) {
      state_ = State::Whole;
      if (replays_ >= 3) whole_refuse();  // values nested in values: no client goes this deep
      return kind_ == Kind::Quoted;
    }
    const bool quoted = kind_ == Kind::CssString || kind_ == Kind::Quoted;
    begin(quoted);
    return quoted;
  }

  // True when c ends the address by itself.
  bool ends(char c) const {
    switch (kind_) {
      case Kind::Paren:
      case Kind::Css: return is(c, kSpace) || c == ')';
      case Kind::Definition: return is(c, kSpace);
      case Kind::Angle: return c == '>' || c == '\n' || c == '\r';
      case Kind::Unquoted: return is(c, kSpace) || c == '>';
      case Kind::CssString:
      case Kind::Quoted: return c == quote_;
    }
    return true;
  }

  bool address(const char* p, size_t n) {
    if (n == 1 && ends(*p)) {
      address_end();
      return false;
    }
    // Leading spaces inside quotes are not part of the address. After a held character they keep their place.
    if (is(*p, kSpace) && parser_.fresh() && held_.empty()) {
      put(*p);
      return true;
    }
    const Step s = held_.size() + n > kMaxHoldBytes ? Step::Refuse : parser_.push(p, n);
    if (s == Step::More || s == Step::RefuseEat) held_.append(p, n);
    if (s == Step::More) return true;
    settle(s == Step::Accept);
    return s == Step::RefuseEat;
  }

  void address_end() {
    settle(parser_.end() == Step::Accept);
    if (state_ == State::Text && hold_bare_ && !parser_.host().empty()) state_ = State::After;
  }

  // A listed host ended at a delimiter, as in "(https://good.example)". A client that links plain text may read on:
  // "https://good.example).evil.example/" is one address to it. When the punctuation runs into more text, a '/'
  // after the host ends it for every reader and leaves the address the same.
  bool after(const char* p, size_t n) {
    const char c = *p;
    if (n == 1 && is(c, kPunct) && held_.size() < 16) {
      held_.push_back(c);
      return true;
    }
    after_end(n > 1 || !(is(c, kSpace) || c == '<'));
    return false;
  }

  void after_end(bool more_text) {
    state_ = State::Text;
    if (more_text) put('/');
    replay(take_held(), false, false);
  }

  void settle(bool ok) {
    if (ok) ok = parser_.host().empty() || hosts_.contains(parser_.host());
    if (!ok && refuse(cls_) >= Action::Strip) {
      held_.clear();
      start_drop();
      return;
    }
    state_ = State::Text;
    put_text(take_held());
  }

  void start_drop() {
    if (blocked_ != Blocked::None) return;
    if (kind_ == Kind::Unquoted) put('"');  // drop_end() closes it
    if (kind_ == Kind::Css && html_ != 0) put('#');  // a quote that structure() keeps must not open a CSS string
    state_ = State::Drop;
    parens_ = 0;
    escaped_ = false;
    newline_ = false;
  }

  // Inside a tag, a quote, a bracket or a space in removed text may end a value, the tag or an autolink for another
  // reading: it stays (one space for several), so that what was judged as a whole keeps its extent.
  bool structure(char c) const {
    return html_ != 0 && (c == '"' || c == '\'' || c == '<' || c == '>' || is(c, kSpace));
  }

  // A '>' that would end a <style> tag becomes a space, which ends an open value just as well: the content would
  // start inside this removal.
  void keep_structure(char c) {
    if (c == '>' && style_tag_ != 0) c = ' ';
    if (structure(c) && c != '\r' && !(is(c, kSpace) && is(last(), kSpace))) put(c);
  }

  void keep_structure(const std::string& removed) {
    for (char c : removed) keep_structure(c);
  }

  bool drop(char c) {
    const bool escaped = escaped_ && !is(c, kSpace);
    escaped_ = false;
    if (escaped || !ends(c)) keep_structure(c);
    if (escaped) return true;
    if (c == '\\' && !attribute()) {
      escaped_ = true;
      return true;
    }
    if (kind_ == Kind::Paren && c == '(') ++parens_;
    if (kind_ == Kind::Paren && c == ')' && parens_ > 0) {
      --parens_;
      return true;
    }
    if (ends(c)) {
      drop_end(is(c, kSpace));
      return false;
    }
    if (c == '\n') {
      if (newline_) {  // a blank line: the closing quote is not coming. Close it, so that what follows stays outside
        state_ = State::Text;
        if (last() != '\n') put(c);
        const char q = quote_;
        step(&q, 1);
        return false;
      }
      newline_ = true;
    } else if (!is(c, kSpace)) {
      newline_ = false;
    }
    return true;
  }

  // Leaves an empty address where nothing at all would make the next word the address. Inside a <style> tag that is
  // '#': a '>' could end the tag, and this can be the replay of a value that opens_style() has passed.
  void drop_end(bool space, bool text_ends = false) {
    state_ = State::Text;
    if ((kind_ == Kind::Paren && space && !text_ends) || kind_ == Kind::Definition) {
      put_text(style_tag_ != 0 ? "#" : "<>");
    }
    if (kind_ == Kind::Angle && space) put(style_tag_ != 0 ? '#' : '>');
    if (kind_ == Kind::Unquoted) step("\"", 1);
    if (kind_ == Kind::Css && space) state_ = State::Lead;  // the next word would now be the address
  }

  // ---- attribute values that are judged as a whole

  bool whole(const char* p, size_t n) {
    if (n == 1 && ends(*p)) {
      whole_end();
      return false;
    }
    if (held_.size() + n > kMaxHoldBytes) {
      whole_refuse();
      return false;
    }
    held_.append(p, n);
    return true;
  }

  void whole_end() {
    if (whole_ok(held_)) {
      state_ = State::Text;
      replay(take_held(), false, false);
    } else {
      whole_refuse();
    }
  }

  void whole_refuse() {
    if (refuse(cls_) >= Action::Strip) {
      const std::string removed = take_held();
      start_drop();
      if (blocked_ == Blocked::None) keep_structure(removed);
      return;
    }
    state_ = State::Text;
    replay(take_held(), true, images_ < Action::Strip);  // the address is counted, not its parts again
  }

  bool allowed(std::string_view s) {
    return read_address(judge_, s) && (judge_.host().empty() || hosts_.contains(judge_.host()));
  }

  // Every piece between separators is an allowed address. extra: a separator besides spaces.
  bool pieces_ok(std::string_view v, char extra) {
    for (size_t i = 0; i < v.size();) {
      size_t e = i;
      while (e < v.size() && !is(v[e], kSpace) && v[e] != extra) ++e;
      if (e > i && !allowed(v.substr(i, e - i))) return false;
      i = e + 1;
    }
    return true;
  }

  // The content of a <style> element would start in this value. Removing it would take the closing quote along, and
  // the value would go on in text that was not judged as part of it.
  bool opens_style(std::string_view v) const {
    return images_ >= Action::Strip && (find_lower(v, "<style") != std::string_view::npos ||
                                        (style_tag_ != 0 && v.find('>') != std::string_view::npos));
  }

  bool whole_ok(std::string_view v) {
    if (opens_style(v)) return false;
    switch (value_) {
      case Value::Url: return allowed(v);
      case Value::List:
        // Clients split srcset at spaces first and at commas after that, so "https://a,b" is one address with the
        // host "a,b": both splits must hold.
        return !has_entity(v, false) && list_ok(v) && pieces_ok(v, ',');
      case Value::Values: return pieces_ok(v, ';') && !has_entity(v, false) && css_ok(v, false);
      case Value::Animated: return allowed(v) && css_ok(v, false);
      case Value::Document: return !has_entity(v, false);  // the text itself is scanned when it is released
      case Value::Refresh: return refresh_ok(v);
      case Value::Style: return css_ok(v, true);
      case Value::Css: return css_ok(v, false);
    }
    return false;
  }

  bool list_ok(std::string_view v) {
    for (size_t i = 0; i < v.size();) {
      if (is(v[i], kSpace) || v[i] == ',') {
        ++i;
        continue;
      }
      size_t e = i;
      while (e < v.size() && !is(v[e], kSpace)) ++e;
      std::string_view piece = v.substr(i, e - i);
      while (!piece.empty() && piece.back() == ',') piece.remove_suffix(1);
      if (!allowed(piece)) return false;
      i = e;
    }
    return true;
  }

  // "5; url=ADDRESS" as browsers read it. A value that does not start with a number is not a refresh.
  bool refresh_ok(std::string_view v) {
    size_t i = 0;
    auto skip = [&](auto pred) {
      const size_t from = i;
      while (i < v.size() && pred(v[i])) ++i;
      return i > from;
    };
    const auto space = [](char c) { return is(c, kSpace); };
    skip(space);
    if (i < v.size() && (is(v[i], kDigit) || v[i] == '.' || v[i] == '&') && has_entity(v, true)) return false;
    if (!skip([](char c) { return is(c, kDigit) || c == '.'; })) return true;
    skip([](char c) { return is(c, kSpace) || c == ';' || c == ','; });
    if (find_lower(v.substr(i, 3), "url") == 0) {
      const size_t at = i;
      i += 3;
      skip(space);
      if (i < v.size() && v[i] == '=') {
        ++i;
        skip(space);
      } else {
        i = at;
      }
    }
    std::string rest = decode_quotes(v.substr(i));
    if (!rest.empty() && (rest[0] == '"' || rest[0] == '\'')) {
      const size_t e = rest.find(rest[0], 1);
      rest = rest.substr(1, e == std::string::npos ? e : e - 1);
    }
    return allowed(rest);
  }

  // Entities and escapes are refused, not decoded, so what css_opaque() looks for cannot be written with them.
  bool css_ok(std::string_view raw, bool variables) {
    if (has_entity(raw, true) || raw.find('\\') != std::string_view::npos) return false;
    const std::string v = decode_quotes(raw);
    if (css_opaque(v, variables) || css_opaque(without_comments(v), variables)) return false;
    for (size_t i = find_lower(v, "url("); i != std::string_view::npos; i = find_lower(v, "url(", i)) {
      i += 4;
      while (i < v.size() && is(v[i], kSpace)) ++i;
      const char q = i < v.size() && (v[i] == '"' || v[i] == '\'') ? v[i] : ')';
      if (q != ')') ++i;
      size_t e = std::min(v.find(q, i), v.size());
      while (e > i && is(v[e - 1], kSpace)) --e;
      if (!allowed(std::string_view(v).substr(i, e - i))) return false;
    }
    return true;
  }

  // ---- bare URLs

  bool observe_bare() const { return links_ == Action::Observe && !no_bare_; }

  // The released text, without its last skip characters, ends with this scheme as a word of its own.
  bool ends_with_scheme(std::string_view s, size_t skip) const {
    for (size_t k = 0; k < s.size(); ++k) {
      if (lower(last(skip + k)) != s[s.size() - 1 - k]) return false;
    }
    return !alnum(last(skip + s.size()));
  }

  // no_host: the scheme has no host to look at, so the address counts as unlisted as soon as it has any content.
  void start_host(bool no_host, bool www, bool in_angle = false) {
    no_host_ = no_host;
    www_ = www;
    angle_ = in_angle;
    host_at_ = held_.size();
    state_ = State::Host;
  }

  bool word(char c) {
    held_.push_back(c);
    for (std::string_view s : kBareSchemes) {
      if (held_.size() > s.size() || find_lower(held_, s.substr(0, held_.size())) != 0) continue;
      if (s.size() == held_.size()) {
        const bool www = s == "www.";
        secure_ = s == "https://";
        start_host(!secure_ && !www && s != "http://", www);
      }
      return true;
    }
    held_.pop_back();
    word_end();
    return false;
  }

  void word_end() {
    state_ = State::Text;
    put_text(take_held());
  }

  bool host(const char* p, size_t n) {
    const char c = *p;
    if (n == 1) {
      const bool string = css_strings_ && (c == '"' || c == '\'');  // starts an address
      if (is(c, kSpace) || c == '<' || (angle_ && c == '>') || string || link_text_ends(c, held_, host_at_)) {
        host_end(true, c);
        return false;
      }
      if ((c == '/' || c == '?' || c == '#') && !no_host_) {
        host_end(false);
        return false;
      }
    }
    const bool part = n > 1 || alnum(c) || c == '-' || is(c, kPunct);
    if (!part || (no_host_ && !is(c, kPunct)) || held_.size() + n > kMaxHoldBytes) {
      host_refuse(std::string());
      return false;
    }
    held_.append(p, n);
    return true;
  }

  // "](" after a bare URL ends the URL only when a bracket is open: then it is the text of a link.
  bool link_text_ends(char c, const std::string& s, size_t from) const {
    return c == '(' && depth_ > 0 && s.size() > from && s.back() == ']';
  }

  // trim: the URL ends here, so punctuation at its end is not part of it. next: the character that
  // ended it, 0 at the end of the text.
  void host_end(bool trim, char next = 0) {
    size_t e = held_.size();
    if (trim) {
      while (e > host_at_ && is(held_[e - 1], kPunct)) --e;
      const bool joined = hold_bare_ && (next == '(' || next == '"' || next == '\'');  // "https://](x" may still go on
      if (e == host_at_ && !joined) {  // "https://" and nothing else
        state_ = State::Text;
        replay(take_held(), true, false);
        return;
      }
    }
    std::string full = www_ ? "http://www." : secure_ ? "https://" : "http://";
    full.append(held_, host_at_, e - host_at_);
    if (no_host_ || !allowed(full) || (angle_ && e < held_.size())) {
      host_refuse(held_.substr(e));
      return;
    }
    const std::string s = take_held();
    state_ = State::Text;
    put_text(std::string_view(s).substr(0, e));
    if (angle_ && trim && hold_bare_) {
      state_ = State::After;
      return;
    }
    if (hold_bare_ && (next == '"' || next == '\'')) put('/');  // as in after()
    replay(s.substr(e), true, false);
    bare_before_ = hold_bare_ && next == '(';
  }

  void host_refuse(std::string tail) {
    if (refuse(Class::Link) >= Action::Strip) {
      const std::string removed = take_held();
      if (blocked_ != Blocked::None) return;
      // A '#' where the removal would let the next text become the address: "name=URL next", and "/URL<tab>/host",
      // which is "//host" to a browser. Invisible characters between do not keep the two apart.
      const size_t k = invisible_tail();
      const bool joins = k + 4 >= ring_.size() || (last(k) == '/' && last(k + 1) != ':') || last(k) == '\\';
      if ((html_ != 0 && equals_) || joins) put('#');
      keep_structure(removed.substr(0, removed.size() - tail.size()));
      tail_punct_ = std::move(tail);
      parens_ = 0;
      state_ = State::DropBare;
      return;
    }
    state_ = State::Text;
    replay(take_held(), true, false);
  }

  // Punctuation at the very end of a bare URL is not part of it: tail_punct_ holds it until that is known.
  bool drop_bare(const char* p, size_t n) {
    const char c = *p;
    const bool stop = n > 1 ? ends_removal(code_point(p, n))
                            : is(c, kSpace) || c == '<' || (angle_ && c == '>') || link_text_ends(c, tail_punct_, 0) ||
                                  (css_strings_ && (c == '"' || c == '\''));  // a string that starts here is an address
    if (stop) {
      drop_bare_end();
      return false;
    }
    if (n == 1 && structure(c)) {
      tail_punct_.clear();
      keep_structure(c);
    } else if (n > 1 || !is(c, kPunct) || angle_) {
      tail_punct_.clear();
      if (c == '(') ++parens_;
    } else if (c == ')' && parens_ > 0) {
      --parens_;
      tail_punct_.clear();
    } else {
      if (tail_punct_.size() == 16) tail_punct_.clear();
      tail_punct_.push_back(c);
    }
    return true;
  }

  void drop_bare_end() {
    state_ = State::Text;
    std::string s;
    s.swap(tail_punct_);
    if (lower(last()) == 'w') s.erase(0, s.find_first_not_of('.'));  // "xwww" may be left: no new "www."
    replay(s, true, false);
  }

  // ---- autolinks

  bool angle_scheme(char c) {
    if (scheme_char(c) && held_.size() < 32) {
      held_.push_back(c);
      return true;
    }
    if (c != ':' || held_.size() < 2) {
      angle_release();
      return false;
    }
    held_.push_back(c);
    host_at_ = held_.size();
    state_ = State::Angle;
    return true;
  }

  bool angle(const char* p, size_t n) {
    const char c = *p;
    if (n == 1 && (is(c, kSpace) || c == '<' || (c == ':' && held_.size() == host_at_))) {  // a tag, or "std::string"
      angle_release();
      return false;
    }
    if ((n == 1 && c == '>') || held_.size() + n > kMaxHoldBytes) {
      if (refuse(Class::Link) >= Action::Strip) {
        const std::string removed = take_held();
        if (blocked_ == Blocked::None) keep_structure(removed);
        angle_ = true;
        state_ = State::DropBare;
      } else {
        angle_release(true);
      }
      return false;
    }
    held_.append(p, n);
    if (held_.size() == host_at_ + 2 && held_.compare(host_at_, 2, "//") == 0) {
      const bool http = find_lower(held_, "http:") == 0;
      const bool https = find_lower(held_, "https:") == 0;
      secure_ = https;
      start_host(!http && !https, false, true);
    }
    return true;
  }

  void angle_release(bool no_bare = false) {
    state_ = State::Text;
    no_angle_ = true;
    replay(take_held(), no_bare, false);
    no_angle_ = false;
  }

  // ---------------------------------------------------------------- state

  HostSet hosts_;
  Action images_;
  Action links_;
  bool hold_bare_ = false;  // links are removed or blocked, so a bare URL is held from its first letter
  bool valid_ = true;
  bool done_ = false;
  Blocked blocked_ = Blocked::None;
  Counts counts_;
  std::unique_ptr<Leak> leak_;
  std::string out_;

  // layer 1
  std::array<char, 4> seq_{};
  size_t seq_len_ = 0;
  Esc esc_ = Esc::None;
  bool osc_ = false;
  bool cr_ = false;

  // layer 2, what was released
  std::array<char, 64> ring_{};
  size_t ring_pos_ = 0;
  bool line_prefix_ = true;
  bool line_blank_ = true;
  uint8_t html_ = 0;
  std::string tag_;
  bool tag_open_ = false;
  bool loads_ = false;       // an open tag is not <a> or <area>: its href is loaded without a click
  bool style_seen_ = false;
  uint8_t style_tag_ = 0;       // readings of the open <style> tags
  bool in_style_ = false;       // in the content of a <style> element; with Strip and Block only until the next step()
  bool style_counted_ = false;  // that content is counted
  size_t style_end_ = 0;        // how much of kStyleEnd it ends with
  std::string name_;         // attribute name before the current place
  bool name_ended_ = false;
  bool equals_ = false;      // the last character in the tag, spaces aside, is '='
  std::string at_;
  bool at_open_ = false;
  bool css_strings_ = false;  // strings are addresses: after @import or image-set(, until ';', '{' or '}'
  uint64_t brackets_ = 0;     // open brackets, innermost in bit 0; 1 is an image bracket
  int depth_ = 0;
  bool odd_image_ = false;    // a '\', '`' or '<' since an image bracket opened
  bool unsure_ = false;       // an image bracket of this paragraph may still be open for a client
  bool def_open_ = false;     // a bracket opened where a reference definition can start
  bool closed_def_ = false;   // the last ']' may end the label of a definition
  Class closed_ = Class::Either;

  // layer 2, what is held
  State state_ = State::Text;
  std::string held_;
  Kind kind_ = Kind::Paren;
  Class cls_ = Class::Link;
  Value value_ = Value::Url;
  char quote_ = '"';
  bool newline_ = false;
  bool escaped_ = false;
  bool bare_before_ = false;
  uint32_t parens_ = 0;
  AddressParser parser_;
  AddressParser judge_;
  size_t host_at_ = 0;
  bool no_host_ = false;
  bool www_ = false;
  bool angle_ = false;
  bool secure_ = false;
  std::string tail_punct_;
  int replays_ = 0;
  bool no_bare_ = false;
  bool no_css_ = false;
  bool no_angle_ = false;
};

EgressScanner::EgressScanner(const Config& cfg) : impl_(std::make_unique<Impl>(cfg)) {}
EgressScanner::~EgressScanner() = default;
EgressScanner::EgressScanner(EgressScanner&&) noexcept = default;
EgressScanner& EgressScanner::operator=(EgressScanner&&) noexcept = default;

Result<std::string> EgressScanner::feed(std::string_view chunk) { return impl_->feed(chunk); }
Result<std::string> EgressScanner::finish() { return impl_->finish(); }
size_t EgressScanner::held_bytes() const { return impl_->held_bytes(); }
Blocked EgressScanner::blocked() const { return impl_->blocked(); }
const Counts& EgressScanner::counts() const { return impl_->counts(); }

}  // namespace epigram::egress
