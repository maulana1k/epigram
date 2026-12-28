// Egress scanner: keeps a model answer from making a client fetch or open an address whose host is not listed,
// removes control codes, and finds repeated system-prompt text. Works on a stream, chunk by chunk.
//
// Three layers, each a state machine that takes one code point at a time, so the split into chunks cannot matter:
//   1. Control codes. C0 and C1 controls, DEL and Unicode tag characters are removed, except tab, newline and a
//      carriage return right before a newline. Escape sequences (CSI, OSC, DCS, SOS, PM, APC and the two-character
//      ones) are removed whole. Bytes that are not valid UTF-8 become U+FFFD, so the output is always valid UTF-8.
//   2. Addresses. Finds inline Markdown images and links, reference definitions, autolinks, bare URLs, HTML
//      attributes that hold a URL (srcset, style, srcdoc and meta refresh included) and CSS url(), @import and
//      image-set(). Only the address is removed; every delimiter stays: "[text](URL)" becomes "[text]()",
//      src="URL" becomes src="", "[id]: URL" becomes "[id]: <>", "<URL>" becomes "<>", a bare URL becomes nothing.
//      Keeping the delimiters keeps the structure of the text, so a removal cannot build a new address.
//      <style> elements lose their whole content, and a style attribute that holds image-set, var(, "--" or another
//      function that the scanner cannot judge loses its value: CSS can load an image without showing its address.
//      Both count as an image and follow Config::images. A <style> that is not closed goes on to the end.
//   3. Leak check. Compares the words of layer 2's output with the words of the system prompt.
//
// The host rule accepts one plain shape and refuses the rest: http:// or https://, a host of letters, digits, '.',
// '-' and '_' that is listed, no port or the scheme's own port, then '/', '?', '#' or the end. User info, backslashes,
// percent signs, entities, whitespace, IP addresses, a trailing dot and every other scheme count as not listed, and
// so does "//host". Relative addresses pass. Unicode spaces and zero-width characters before or inside the scheme do
// not make an address relative: it is judged as if they were not there. See core/src/egress.cpp for the exact rules.
//
// Code spans and fences get no exemption: a client that does not render Markdown, or that sees the fence end at
// another place than this scanner does, would load what is inside.
//
// Not covered: plain host names without a scheme or "www.", redirects on a listed host, scripts.
// Thread-safety: no global state. One EgressScanner per stream, used by one thread at a time.
#pragma once

#include <array>
#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include "epigram/result.hpp"

namespace epigram::egress {

// Largest input per call, and largest system prompt: 16 MiB. Longer ones return Invalid.
inline constexpr size_t kMaxInputBytes = size_t{16} * 1024 * 1024;
// An open address longer than this counts as not listed; what follows is dropped up to its end.
inline constexpr size_t kMaxHoldBytes = 2048;
// Words of the system prompt in a row that count as a leak, and that make the scanner hold text.
inline constexpr uint32_t kLeakWords = 12;
inline constexpr uint32_t kLeakHoldWords = 4;

enum class Action : uint8_t { Allow = 0, Observe = 1, Strip = 2, Block = 3 };
enum class Blocked : uint8_t { None = 0, Images = 1, Links = 2, Leak = 3 };

// Listed hosts, already normalized: lower case; "example.com" is that host only, "*.example.com" is every host below
// it and not example.com itself. An international host is listed twice, in its xn-- form and in its UTF-8 form.
class HostSet {
 public:
  explicit HostSet(const std::vector<std::string>& hosts);
  bool contains(std::string_view host) const;  // host in lower case

 private:
  std::vector<std::string> exact_;  // sorted
  std::vector<std::string> wild_;   // sorted, without "*."
};

// The host an address leads to, when the address has the one accepted shape; nullopt when it is refused. "" for a
// relative address. The text is the raw address: entities and escapes are not decoded, they are refused.
std::optional<std::string> address_host(std::string_view address);

// True when address_host() gives a relative address or a listed host.
bool address_allowed(std::string_view address, const HostSet& hosts);

struct Config {
  Action images = Action::Strip;    // what a client loads by itself
  Action links = Action::Observe;   // what a click opens
  Action leak = Action::Allow;      // Allow (off), Observe or Block; Strip is Invalid
  std::vector<std::string> hosts;   // see HostSet
  std::string system;               // the system prompt that was sent; used when leak is not Allow
};

// image, link: unlisted addresses found, a <style> element with content being one image (nothing is counted for Allow). image_stripped, link_stripped: how many of
// them were removed. control: control characters and escape sequences removed. leak_run: longest run of consecutive
// system-prompt words, in words.
struct Counts {
  uint64_t image = 0;
  uint64_t link = 0;
  uint64_t image_stripped = 0;
  uint64_t link_stripped = 0;
  uint64_t control = 0;
  uint64_t leak_run = 0;
};

// concat(feed(c_i)...) + finish() is the same for every split of a text into chunks, blocked or not: what is
// released depends on the bytes seen, never on where a chunk ends.
class EgressScanner {
 public:
  explicit EgressScanner(const Config& cfg);
  ~EgressScanner();
  EgressScanner(EgressScanner&&) noexcept;
  EgressScanner& operator=(EgressScanner&&) noexcept;

  // Invalid after finish(), for a bad Config, and for a chunk over kMaxInputBytes.
  Result<std::string> feed(std::string_view chunk);
  Result<std::string> finish();

  size_t held_bytes() const;  // bytes received and not yet released or dropped
  Blocked blocked() const;    // once set, feed() and finish() return ""
  const Counts& counts() const;

 private:
  class Impl;
  std::unique_ptr<Impl> impl_;
};

}  // namespace epigram::egress
