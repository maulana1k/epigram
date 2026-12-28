// PII scanner tests (strict card and NPWP rules,
// streaming scanner). Every value here is synthetic: card numbers get their Luhn
// digit from a helper, IBANs use the made-up country code ZZ with computed check digits, NIK and NPWP values use
// the region or prefix 99, phones use made-up subscriber digits, secrets are obvious test strings.
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <fstream>
#include <random>
#include <string>
#include <thread>
#include <vector>

#include "check.hpp"
#include "epigram/pii.hpp"

extern "C" int epigram_fuzz_pii(const uint8_t* data, size_t size);         // core/fuzz/fuzz_pii.cpp
extern "C" int epigram_fuzz_pii_stream(const uint8_t* data, size_t size);  // core/fuzz/fuzz_pii_stream.cpp

namespace {

using epigram::pii::Kind;
using epigram::pii::ScanConfig;
using epigram::pii::Span;

std::vector<Span> scan(const std::string& s, uint32_t mask = 0x7F) {
  auto r = epigram::pii::scan(s, ScanConfig{mask});
  if (!r.is_ok()) return {Span{0, 0, Kind::Email}, Span{0, 0, Kind::Email}, Span{0, 0, Kind::Email}};
  return r.value();
}

// Exactly one span of kind k covering the substring m of s.
bool one(const std::string& s, const std::string& m, Kind k, uint32_t mask = 0x7F) {
  const auto spans = scan(s, mask);
  const size_t at = s.find(m);
  return spans.size() == 1 && at != std::string::npos && spans[0].begin == at && spans[0].end == at + m.size() &&
         spans[0].kind == k;
}

bool none(const std::string& s, uint32_t mask = 0x7F) { return scan(s, mask).empty(); }

// digits followed by their Luhn check digit.
std::string luhn(const std::string& digits) {
  int sum = 0;
  bool dbl = true;  // the check digit is appended, so the rightmost given digit is doubled
  for (size_t i = digits.size(); i-- > 0;) {
    int d = digits[i] - '0';
    if (dbl) {
      d *= 2;
      if (d > 9) d -= 9;
    }
    sum += d;
    dbl = !dbl;
  }
  return digits + static_cast<char>('0' + (10 - sum % 10) % 10);
}

// country + check digits + bban, check digits computed by ISO 7064 mod 97-10.
std::string iban(const std::string& country, const std::string& bban) {
  const std::string r = bban + country + "00";
  unsigned m = 0;
  for (char c : r) {
    if (c >= '0' && c <= '9') {
      m = (m * 10u + static_cast<unsigned>(c - '0')) % 97u;
    } else {
      m = (m * 100u + static_cast<unsigned>(c - 'A' + 10)) % 97u;
    }
  }
  const unsigned check = 98u - m;
  std::string cd = {static_cast<char>('0' + check / 10), static_cast<char>('0' + check % 10)};
  return country + cd + bban;
}

std::string group4(const std::string& s, char sep) {
  std::string out;
  for (size_t i = 0; i < s.size(); ++i) {
    if (i > 0 && i % 4 == 0) out.push_back(sep);
    out.push_back(s[i]);
  }
  return out;
}

const std::string kSecretBody = "TESTONLY0123456789abcdef";  // synthetic, not a key

}  // namespace

// ------------------------------------------------------------------ email
EPIGRAM_TEST(pii_email) {
  CHECK(one("write to user.name+tag@example.com today", "user.name+tag@example.com", Kind::Email));
  CHECK(one("(a_b@mail.example.org)", "a_b@mail.example.org", Kind::Email));
  CHECK(one("end of sentence x@example.net.", "x@example.net", Kind::Email));
  CHECK(one("..lead@example.com", "lead@example.com", Kind::Email));
  CHECK(none("user@localhost"));
  CHECK(none("user@example.c"));
  CHECK(none("user@example.123"));
  CHECK(none("a..b@example.com"));
  CHECK(none("trail.@example.com"));
  CHECK(none("user@-bad.example.com"));
  CHECK(none("@example.com and user@ and @@"));
  CHECK(none("decorator @app.route('/x') and x @ y"));
  CHECK(none(std::string(70, 'a') + "@example.com"));  // local part over 64
}

// ------------------------------------------------------------------ phone
EPIGRAM_TEST(pii_phone_indonesian) {
  CHECK(one("hubungi 081200001234 ya", "081200001234", Kind::Phone));
  CHECK(one("hubungi 0812-0000-1234.", "0812-0000-1234", Kind::Phone));
  CHECK(one("hubungi 0812 0000 1234,", "0812 0000 1234", Kind::Phone));
  CHECK(one("hubungi 0812.0000.1234", "0812.0000.1234", Kind::Phone));
  CHECK(one("WA 6281200001234", "6281200001234", Kind::Phone));
  CHECK(one("WA +62 812-0000-1234", "+62 812-0000-1234", Kind::Phone));
  CHECK(one("WA +6281200001234!", "+6281200001234", Kind::Phone));
  CHECK(none("kode 0812345", 1u << 1));            // national number too short
  CHECK(none("kode 0812000012345678", 1u << 1));   // too long
  CHECK(none("kode 0712 0000 1234"));     // not 08
  CHECK(none("kode 6271200001234", 1u << 1));      // 62 without the mobile 8
  CHECK(none("x081200001234"));           // no boundary
  CHECK(none("081200001234x"));
}

EPIGRAM_TEST(pii_phone_international) {
  CHECK(one("call +1 202 555 0123 now", "+1 202 555 0123", Kind::Phone));
  CHECK(one("call +1 (202) 555-0123", "+1 (202) 555-0123", Kind::Phone));
  CHECK(one("call +44 20 7946 0000", "+44 20 7946 0000", Kind::Phone));
  CHECK(none("score +1234567"));          // 7 digits
  CHECK(none("x +0123456789"));           // country code cannot start with 0
  CHECK(none("a+12025550123"));           // no boundary before '+'
  CHECK(none("+1234567890123456", 1u << 1));       // 16 digits
}

// ------------------------------------------------------------------ card
EPIGRAM_TEST(pii_card) {
  const std::string c16 = luhn("411111111111111");
  CHECK(one("card " + c16 + " ok", c16, Kind::Card));
  CHECK(one("card " + group4(c16, ' ') + ".", group4(c16, ' '), Kind::Card));
  CHECK(one("card " + group4(c16, '-'), group4(c16, '-'), Kind::Card));
  const std::string amex = luhn("37000000000000");  // 15 digits
  const std::string amex_fmt = amex.substr(0, 4) + " " + amex.substr(4, 6) + " " + amex.substr(10);
  CHECK(one("amex " + amex_fmt, amex_fmt, Kind::Card));
  const std::string c13 = luhn("400000000000");
  CHECK(one(c13, c13, Kind::Card));
  const std::string c19 = luhn("400000000000000000");
  CHECK(one(c19, c19, Kind::Card));
  std::string bad = c16;
  bad[15] = static_cast<char>(bad[15] == '9' ? '0' : bad[15] + 1);  // breaks Luhn
  CHECK(none("card " + bad, 1u << 2));
  CHECK(none("card " + luhn("40000000000"), 1u << 2));                  // 12 digits
  CHECK(none("card " + luhn("4000000000000000000"), 1u << 2));          // 20 digits
  const std::string mixed = c16.substr(0, 4) + " " + c16.substr(4, 4) + "-" + c16.substr(8, 4) + " " + c16.substr(12);
  CHECK(none(mixed, 1u << 2));                                          // separators must be consistent
  CHECK(none("pi 3." + c16, 1u << 2));                                  // digits after a decimal point
}

// Decision R4: a card needs a known network prefix (table UNVERIFIED, see pii.cpp) plus Luhn.
EPIGRAM_TEST(pii_card_network_prefix) {
  const std::vector<std::string> ok = {
      luhn("400000000000000"), luhn("510000000000000"), luhn("550000000000000"), luhn("222100000000000"),
      luhn("272000000000000"), luhn("34000000000000"),  luhn("37000000000000"),  luhn("601100000000000"),
      luhn("644000000000000"), luhn("649000000000000"), luhn("650000000000000"), luhn("352800000000000"),
      luhn("358900000000000"), luhn("620000000000000"),
  };
  for (const std::string& c : ok) CHECK(one("card " + c, c, Kind::Card, 1u << 2));
  const std::vector<std::string> bad = {
      luhn("100000000000000"), luhn("300000000000000"), luhn("500000000000000"), luhn("560000000000000"),
      luhn("222000000000000"), luhn("272100000000000"), luhn("350000000000000"), luhn("352700000000000"),
      luhn("359000000000000"), luhn("601200000000000"), luhn("643000000000000"), luhn("700000000000000"),
      luhn("800000000000000"), luhn("900000000000000"), luhn("000000000000000"), luhn("610000000000000"),
  };
  for (const std::string& c : bad) CHECK(none("order " + c, 1u << 2));
  // The prefix can span groups: "2 2 2 1" over a 3-digit first group.
  const std::string mc = luhn("222100000000000");
  const std::string grouped = mc.substr(0, 3) + " " + mc.substr(3, 4) + " " + mc.substr(7, 4) + " " + mc.substr(11);
  CHECK(one("card " + grouped, grouped, Kind::Card, 1u << 2));
}

// ------------------------------------------------------------------ nik (UNVERIFIED rule)
EPIGRAM_TEST(pii_nik) {
  CHECK(one("NIK 9901011501900001 tercatat", "9901011501900001", Kind::Nik));  // day 15, Jan, '90
  CHECK(one("NIK: 9901015501900002", "9901015501900002", Kind::Nik));          // day 55 = 15 + 40 (women)
  CHECK(one("9901012902000003", "9901012902000003", Kind::Nik));               // 29 Feb allowed
  auto nik_only = [](const std::string& s) { return none(s, 1u << 3); };
  CHECK(nik_only("0901011501900001"));   // province starts with 0
  CHECK(nik_only("9900011501900001"));   // regency 00
  CHECK(nik_only("9901001501900001"));   // district 00
  CHECK(nik_only("9901013201900001"));   // day 32
  CHECK(nik_only("9901017201900001"));   // day 72 (32 + 40)
  CHECK(nik_only("9901010001900001"));   // day 00
  CHECK(nik_only("9901011513900001"));   // month 13
  CHECK(nik_only("9901013002900001"));   // 30 Feb
  CHECK(nik_only("9901011501900000"));   // serial 0000
  CHECK(nik_only("99010115019000011"));  // 17 digits
  CHECK(nik_only("9901-0115-0190-0001"));  // NIK is contiguous only
}

// ------------------------------------------------------------------ npwp (UNVERIFIED rule)
EPIGRAM_TEST(pii_npwp) {
  CHECK(one("NPWP 99.123.456.7-890.123 aktif", "99.123.456.7-890.123", Kind::Npwp));
  CHECK(one("NPWP 991234567890123", "991234567890123", Kind::Npwp, 1u << 4));
  // Decision R4: a plain 15-digit number needs the keyword NPWP at most 32 bytes before it.
  CHECK(one("npwp: 991234567890123", "991234567890123", Kind::Npwp, 1u << 4));
  CHECK(one("No. NPWP-nya adalah 991234567890123.", "991234567890123", Kind::Npwp, 1u << 4));
  CHECK(one("NPWP" + std::string(31, ' ') + "991234567890123", "991234567890123", Kind::Npwp, 1u << 4));
  CHECK(one("(NPWP)\n991234567890123", "991234567890123", Kind::Npwp, 1u << 4));
  CHECK(one("\xC3\xA9" "NPWP\xC3\xA9" "991234567890123", "991234567890123", Kind::Npwp, 1u << 4));
  CHECK(one("99.123.456.7-890.123", "99.123.456.7-890.123", Kind::Npwp));  // dotted form needs no keyword
  auto npwp_only = [](const std::string& s) { return none(s, 1u << 4); };
  CHECK(npwp_only("order 991234567890123"));                                     // no keyword
  CHECK(npwp_only("NPWP" + std::string(33, ' ') + "991234567890123"));           // keyword too far
  CHECK(npwp_only("XNPWP 991234567890123"));                                     // not a whole word
  CHECK(npwp_only("NPWPX 991234567890123"));
  CHECK(npwp_only("991234567890123 NPWP"));                                      // keyword after the number
  CHECK(npwp_only("NPWP 9912345678901234"));                                     // 16 digits
  CHECK(npwp_only("99.123.456.7.890.123"));
  CHECK(npwp_only("99.123.456.7-890.1234"));
  CHECK(npwp_only("99.123.456.7-890.123.4"));
  CHECK(npwp_only("9.123.456.7-890.123"));
  CHECK(npwp_only("99123456789012"));    // 14 digits
}

// ------------------------------------------------------------------ iban
EPIGRAM_TEST(pii_iban) {
  const std::string a = iban("ZZ", "TEST0000123456789");
  CHECK(one("IBAN " + a + ".", a, Kind::Iban));
  CHECK(one("IBAN " + group4(a, ' ') + " please", group4(a, ' '), Kind::Iban));
  CHECK(one("IBAN " + group4(a, ' ') + " THEN", group4(a, ' '), Kind::Iban));  // uppercase word after it
  std::string bad = a;
  bad[2] = bad[2] == '9' ? '0' : static_cast<char>(bad[2] + 1);
  CHECK(none(bad, 1u << 5));
  CHECK(none("ZZ12", 1u << 5));
  CHECK(none(a + "x", 1u << 5));
  CHECK(none("x" + a, 1u << 5));
}

// ------------------------------------------------------------------ secret
EPIGRAM_TEST(pii_secret) {
  const std::string k = "sk-" + kSecretBody;
  CHECK(one("Authorization: Bearer " + k, k, Kind::Secret));
  CHECK(one("key=sk-ant-" + kSecretBody + ";", "sk-ant-" + kSecretBody, Kind::Secret));
  CHECK(one("AKIA" + kSecretBody, "AKIA" + kSecretBody, Kind::Secret));
  CHECK(one("ghp_" + kSecretBody, "ghp_" + kSecretBody, Kind::Secret));
  CHECK(one("xoxb-" + kSecretBody, "xoxb-" + kSecretBody, Kind::Secret));
  CHECK(none("sk-short"));                     // under 16 bytes
  CHECK(none("ask-" + kSecretBody));           // prefix inside a word
  CHECK(none("risk-assessment"));
  CHECK(none("task_sk-" + kSecretBody, 1u << 6));
}

// ------------------------------------------------------------------ cross-cutting
EPIGRAM_TEST(pii_unicode_around_matches) {
  // Multi-byte text right next to a match: offsets are bytes.
  const std::string s = "\xC3\xA9" "x@example.com" "\xE6\x97\xA5" "081200001234" "\xF0\x9F\x98\x80";
  const auto spans = scan(s);
  CHECK_EQ(spans.size(), size_t{2});
  CHECK_EQ(spans[0].begin, 2u);
  CHECK_EQ(spans[0].end, 15u);
  CHECK(spans[0].kind == Kind::Email);
  CHECK_EQ(spans[1].begin, 18u);
  CHECK_EQ(spans[1].end, 30u);
  CHECK(spans[1].kind == Kind::Phone);
}

EPIGRAM_TEST(pii_invalid_utf8) {
  // Invalid bytes are boundaries and never part of a match; scanning never fails on them.
  const std::string s = std::string("\xFF\xC0") + "x@example.com" + "\x80\xED\xA0\x80" + "081200001234" + "\xE6\x97";
  const auto spans = scan(s);
  CHECK_EQ(spans.size(), size_t{2});
  CHECK_EQ(spans[0].begin, 2u);
  CHECK_EQ(spans[1].begin, 19u);
  CHECK_EQ(spans[1].end, 31u);
  const std::string nul = std::string("a\0b ", 4) + "x@example.com";
  CHECK(one(nul, "x@example.com", Kind::Email));
}

EPIGRAM_TEST(pii_overlaps) {
  // Same length: card (3) beats nik (4). This 16-digit number has NIK shape, a Visa prefix and a valid Luhn digit.
  const std::string both = luhn("410101150190001");
  CHECK(one(both, both, Kind::Nik, 1u << 3));
  const auto spans = scan(both);
  CHECK_EQ(spans.size(), size_t{1});
  CHECK(spans[0].kind == Kind::Card);
  // Without a network prefix the same shape is a NIK only.
  const std::string nik = luhn("990101150190001");
  CHECK(one(nik, nik, Kind::Nik));
  // Same length: card (3) beats npwp (5) on 15 digits after the keyword.
  const std::string c15 = luhn("37000000000000");
  CHECK(one("NPWP " + c15, c15, Kind::Card));
  CHECK(one("NPWP " + c15, c15, Kind::Npwp, 1u << 4));
  // Longest wins: a phone that is the prefix of a grouped card (UnionPay prefix 62, Indonesian 62 phone form).
  const std::string card = luhn("628120000123456");
  const std::string fmt = group4(card, ' ');
  CHECK(one("x " + fmt, fmt, Kind::Card));
  CHECK(one("x " + fmt, fmt.substr(0, 14), Kind::Phone, 1u << 1));  // without card: the phone prefix
}

EPIGRAM_TEST(pii_mask_and_limits) {
  const std::string s = "x@example.com 081200001234";
  CHECK_EQ(scan(s, 1u << 0).size(), size_t{1});
  CHECK_EQ(scan(s, 1u << 1).size(), size_t{1});
  CHECK(none(s, 0));
  CHECK(!epigram::pii::scan(s, ScanConfig{0x80}).is_ok());
  CHECK(epigram::pii::scan(s, ScanConfig{0x80}).status().code() == epigram::Code::Invalid);
  CHECK(none(""));
  std::string big(epigram::pii::kMaxInputBytes, 'a');
  CHECK(epigram::pii::scan(big, ScanConfig{}).is_ok());
  big.push_back('a');
  auto r = epigram::pii::scan(big, ScanConfig{});
  CHECK(!r.is_ok());
  CHECK(r.status().code() == epigram::Code::Invalid);
  CHECK(!epigram::pii::redact(big, ScanConfig{}).is_ok());
}

EPIGRAM_TEST(pii_redact) {
  const std::string k = "sk-" + kSecretBody;
  const std::string s = "mail x@example.com, hp 0812-0000-1234, key " + k + ", nik 9901011501900001.";
  std::vector<Span> found;
  auto r = epigram::pii::redact(s, ScanConfig{}, &found);
  CHECK(r.is_ok());
  CHECK_EQ(r.value(), std::string("mail <EMAIL>, hp <PHONE>, key <SECRET>, nik <NIK>."));
  CHECK_EQ(found.size(), size_t{4});
  CHECK_EQ(s.substr(found[0].begin, found[0].end - found[0].begin), std::string("x@example.com"));
  auto plain = epigram::pii::redact("nothing here", ScanConfig{});
  CHECK(plain.is_ok());
  CHECK_EQ(plain.value(), std::string("nothing here"));
  CHECK_EQ(epigram::pii::kind_name(Kind::Npwp), std::string_view("npwp"));
  CHECK_EQ(epigram::pii::kind_name(static_cast<Kind>(9)), std::string_view(""));
}

EPIGRAM_TEST(pii_negative_prose) {
  CHECK(none("Order 12345 shipped on 2026-12-22 at 10:30, total Rp 1.500.000 (version 1.2.3)."));
  CHECK(none("for (int i = 0; i < 1024; ++i) { buf[i] = 0x7F; } // see RFC 5322"));
  CHECK(none("uuid 123e4567-e89b-12d3-a456-426614174000 sha 9f86d081884c7d659a2feaa0c55ad015"));
  CHECK(none("IP 192.168.100.200, port 8080, ISBN 978-0-00-000000-0, NOMOR INV-2026-000123"));
  CHECK(none("Pi is 3.14159265358979323846, e is 2.71828182845904523536."));
  CHECK(none("Harga naik 12,5% menjadi Rp 2.345.678.901 per tahun; email kami di halaman kontak."));
}

EPIGRAM_TEST(pii_threads) {
  // Pure function: many threads scanning the same text get the same answer (TSan checks for races).
  const std::string s = "x@example.com 081200001234 " + luhn("411111111111111");
  std::vector<std::thread> ts;
  std::vector<int> ok(8, 0);
  for (int t = 0; t < 8; ++t) {
    ts.emplace_back([&, t] {
      int n = 0;
      for (int i = 0; i < 200; ++i) n += scan(s).size() == 3 ? 1 : 0;
      ok[static_cast<size_t>(t)] = n;
    });
  }
  for (auto& t : ts) t.join();
  for (int n : ok) CHECK_EQ(n, 200);
}

EPIGRAM_TEST(pii_fuzz_smoke) {
  // Random bytes and spliced synthetic matches through the fuzz entry (it aborts on a broken invariant).
  std::mt19937 rng(55);
  const std::vector<std::string> parts = {
      "x@example.com", "081200001234", "+1 202 555 0123", luhn("411111111111111"), "9901011501900001",
      "99.123.456.7-890.123", iban("ZZ", "TEST0000123456789"), "sk-" + kSecretBody, " ", "-", ".", "@", "+",
      "\xC3\xA9", "\xFF", "(", ")", "0", "8", "ZZ",
  };
  for (int it = 0; it < 4000; ++it) {
    std::string s;
    const int n = static_cast<int>(rng() % 24);
    for (int i = 0; i < n; ++i) {
      if (rng() % 3 == 0) {
        s.push_back(static_cast<char>(rng() % 256));
      } else {
        s += parts[rng() % parts.size()];
      }
    }
    epigram_fuzz_pii(reinterpret_cast<const uint8_t*>(s.data()), s.size());
  }
  CHECK(true);
}

// ------------------------------------------------------------------ streaming
namespace {

using epigram::pii::StreamConfig;
using epigram::pii::StreamScanner;

std::string redact_whole(const std::string& s, uint32_t mask = 0x7F) {
  auto r = epigram::pii::redact(s, ScanConfig{mask});
  return r.is_ok() ? r.value() : std::string("<error>");
}

// Feeds the chunks; returns the concatenated output, or "<error>". max_held receives the largest held_bytes().
std::string stream(const std::vector<std::string>& parts, uint32_t cap = 512, uint32_t mask = 0x7F,
                   uint32_t* max_held = nullptr, std::vector<Span>* found = nullptr) {
  StreamScanner s(StreamConfig{ScanConfig{mask}, cap});
  std::string out;
  uint32_t held = 0;
  for (const std::string& p : parts) {
    auto r = s.feed(p, found);
    if (!r.is_ok()) return "<error>";
    out += r.value();
    held = std::max(held, s.held_bytes());
  }
  auto f = s.finish(found);
  if (!f.is_ok()) return "<error>";
  if (max_held != nullptr) *max_held = held;
  return out + f.value();
}

std::vector<std::string> split_at(const std::string& s, std::vector<size_t> cuts) {
  std::sort(cuts.begin(), cuts.end());
  std::vector<std::string> out;
  size_t pos = 0;
  for (size_t c : cuts) {
    out.push_back(s.substr(pos, c - pos));
    pos = c;
  }
  out.push_back(s.substr(pos));
  return out;
}

void put_utf8(std::string& out, uint32_t cp) {
  if (cp < 0x80) {
    out.push_back(static_cast<char>(cp));
  } else if (cp < 0x800) {
    out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
    out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
  } else if (cp < 0x10000) {
    out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
    out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
    out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
  } else {
    out.push_back(static_cast<char>(0xF0 | (cp >> 18)));
    out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
    out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
    out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
  }
}

// The "text" value of one corpus line (json.dumps with sort_keys: "text" is the last key). Enough JSON for the
// corpus: the escapes json.dumps writes, surrogate pairs, lone surrogates as their 3-byte forms.
std::string corpus_text(const std::string& line) {
  const std::string key = "\"text\": \"";
  size_t i = line.rfind(key);
  std::string out;
  if (i == std::string::npos) return out;
  i += key.size();
  auto hex4 = [&](size_t at) { return static_cast<uint32_t>(std::stoul(line.substr(at, 4), nullptr, 16)); };
  while (i < line.size() && line[i] != '"') {
    if (line[i] != '\\') {
      out.push_back(line[i++]);
      continue;
    }
    const char e = line[i + 1];
    i += 2;
    switch (e) {
      case 'n': out.push_back('\n'); break;
      case 't': out.push_back('\t'); break;
      case 'r': out.push_back('\r'); break;
      case 'b': out.push_back('\b'); break;
      case 'f': out.push_back('\f'); break;
      case 'u': {
        uint32_t cp = hex4(i);
        i += 4;
        if (cp >= 0xD800 && cp < 0xDC00 && line.compare(i, 2, "\\u") == 0) {
          const uint32_t lo = hex4(i + 2);
          if (lo >= 0xDC00 && lo < 0xE000) {
            cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
            i += 6;
          }
        }
        put_utf8(out, cp);
        break;
      }
      default: out.push_back(e); break;  // \" \\ \/
    }
  }
  return out;
}

std::vector<std::string> corpus_lines() {
  std::vector<std::string> texts;
  for (const char* name : {"positives.jsonl", "negatives.jsonl", "ambiguous.jsonl", "near_miss.jsonl", "chunking.jsonl"}) {
    std::ifstream f(std::string(EPIGRAM_TEST_PII_DIR) + "/" + name);
    std::string line;
    while (std::getline(f, line)) {
      if (!line.empty()) texts.push_back(corpus_text(line));
    }
  }
  return texts;
}

}  // namespace

EPIGRAM_TEST(pii_stream_equals_whole_text) {
  // Stream equivalence on every corpus line: every single split point, 1-byte chunks, and 20 random splits into 3 and
  // into 4 chunks per line.
  const std::vector<std::string> texts = corpus_lines();
  CHECK(texts.size() >= 1300);
  std::mt19937 rng(79);
  size_t runs = 0;
  for (const std::string& t : texts) {
    const std::string want = redact_whole(t);
    for (size_t c = 0; c <= t.size(); ++c) {
      CHECK_EQ(stream(split_at(t, {c})), want);
      ++runs;
    }
    std::vector<std::string> bytes;
    for (char ch : t) bytes.emplace_back(1, ch);
    CHECK_EQ(stream(bytes), want);
    if (t.empty()) continue;
    for (int k = 0; k < 20; ++k) {
      const size_t n = t.size() + 1;
      CHECK_EQ(stream(split_at(t, {rng() % n, rng() % n})), want);
      CHECK_EQ(stream(split_at(t, {rng() % n, rng() % n, rng() % n})), want);
      runs += 2;
    }
  }
  CHECK(runs > 100000);
}

EPIGRAM_TEST(pii_stream_spans_and_counts) {
  const std::string k = "sk-" + kSecretBody;
  const std::string s = "mail x@example.com, hp 0812-0000-1234, key " + k + ", NPWP 991234567890123.";
  std::vector<Span> whole;
  auto r = epigram::pii::redact(s, ScanConfig{}, &whole);
  CHECK(r.is_ok());
  std::vector<Span> found;
  std::vector<std::string> parts;
  for (size_t i = 0; i < s.size(); i += 5) parts.push_back(s.substr(i, 5));
  CHECK_EQ(stream(parts, 512, 0x7F, nullptr, &found), r.value());
  CHECK_EQ(found.size(), whole.size());
  for (size_t i = 0; i < found.size() && i < whole.size(); ++i) {
    CHECK_EQ(found[i].begin, whole[i].begin);
    CHECK_EQ(found[i].end, whole[i].end);
    CHECK(found[i].kind == whole[i].kind);
  }
}

EPIGRAM_TEST(pii_stream_releases_promptly) {
  StreamScanner s(StreamConfig{});
  auto a = s.feed("hello world, this is fine ");
  CHECK(a.is_ok());
  CHECK_EQ(a.value(), std::string("hello world, this is fine "));  // no enabled detector can use the last space
  CHECK_EQ(s.held_bytes(), 0u);
  auto b = s.feed("call 0812");
  CHECK(b.is_ok());
  CHECK_EQ(b.value(), std::string("call"));  // " 0812" may start a phone
  CHECK_EQ(s.held_bytes(), 5u);
  auto c = s.feed("-0000-1234 ok");
  CHECK(c.is_ok());
  CHECK_EQ(c.value(), std::string(" <PHONE> "));  // "ok" may still grow into a key-like token
  auto d = s.finish();
  CHECK(d.is_ok());
  CHECK_EQ(d.value(), std::string("ok"));
  CHECK(!s.feed("x").is_ok());
  CHECK(!s.finish().is_ok());
  // Uppercase groups and spaced digits release through soft breaks once 96 bytes follow them.
  std::string caps;
  for (int i = 0; i < 40; ++i) caps += "WORD ";
  StreamScanner u(StreamConfig{});
  auto e = u.feed(caps);
  CHECK(e.is_ok());
  CHECK(u.held_bytes() <= 96u);
  CHECK(e.value() + u.finish().value() == caps);
}

EPIGRAM_TEST(pii_stream_equals_whole_text_per_detector) {
  // The hold-back depends on the enabled detectors, so the equivalence is checked for each detector
  // alone, the default output guard (secret only), and a few combinations: every single split point and 1-byte
  // chunks of every corpus line.
  const std::vector<std::string> texts = corpus_lines();
  size_t runs = 0;
  for (uint32_t mask : {0x01u, 0x02u, 0x04u, 0x08u, 0x10u, 0x20u, 0x40u, 0x41u, 0x43u, 0x1Eu, 0x60u, 0x00u}) {
    for (const std::string& t : texts) {
      const std::string want = mask == 0 ? t : redact_whole(t, mask);
      for (size_t c = 0; c <= t.size(); ++c) {
        CHECK_EQ(stream(split_at(t, {c}), 512, mask), want);
        ++runs;
      }
      std::vector<std::string> bytes;
      for (char ch : t) bytes.emplace_back(1, ch);
      CHECK_EQ(stream(bytes, 512, mask), want);
    }
  }
  CHECK(runs > 100000);
}

EPIGRAM_TEST(pii_stream_secret_only_releases_prose) {
  // Default output guard (secret only): prose is released in the same call; only a token that is, or starts with,
  // a provider key prefix is held.
  const uint32_t secret = 0x40;
  auto fed = [](StreamScanner& sc, const std::string& chunk) -> std::string {  // a copy: no reference to a temporary
    auto r = sc.feed(chunk);
    return r.is_ok() ? r.value() : std::string("<error>");
  };
  StreamScanner s(StreamConfig{ScanConfig{secret}, 512});
  auto a = s.feed("Hel");
  CHECK(a.is_ok());
  CHECK_EQ(a.value(), std::string("Hel"));
  CHECK_EQ(s.held_bytes(), 0u);
  auto b = s.feed("lo wor");
  CHECK(b.is_ok());
  CHECK_EQ(b.value(), std::string("lo wor"));
  auto c = s.feed("tok ");
  CHECK(c.is_ok());
  CHECK_EQ(c.value(), std::string("tok "));
  auto d = s.feed("use s");
  CHECK(d.is_ok());
  CHECK_EQ(d.value(), std::string("use "));  // "s" may start "sk-"
  CHECK_EQ(s.held_bytes(), 1u);
  auto e = s.feed("ky");
  CHECK(e.is_ok());
  CHECK_EQ(e.value(), std::string("sky"));  // "sky" is no key prefix
  auto f = s.feed(" sk-" + kSecretBody);
  CHECK(f.is_ok());
  CHECK_EQ(f.value(), std::string(" "));  // the key is still growing
  auto g = s.feed(". AKI");
  CHECK(g.is_ok());
  CHECK_EQ(g.value(), std::string("<SECRET>. "));  // "AKI" may become "AKIA..."
  auto h = s.finish();
  CHECK(h.is_ok());
  CHECK_EQ(h.value(), std::string("AKI"));
  // "Hello wor" in one chunk: released whole; numbers and e-mail-like text are not held either.
  StreamScanner u(StreamConfig{ScanConfig{secret}, 512});
  CHECK_EQ(fed(u, "Hello wor"), std::string("Hello wor"));
  CHECK_EQ(fed(u, " 0812 x@exa"), std::string(" 0812 x@exa"));
  CHECK_EQ(u.held_bytes(), 0u);
  // Every prefix of the F502 list is held, and released unchanged when the token stops being a key.
  for (const char* pre : {"sk-", "sk-ant-", "sk_live_", "rk_live_", "AKIA", "AIza", "ghp_", "gho_", "github_pat_", "glpat-", "xox"}) {
    StreamScanner v(StreamConfig{ScanConfig{secret}, 512});
    const std::string p(pre);
    CHECK_EQ(fed(v, "x " + p), std::string("x "));
    CHECK_EQ(v.held_bytes(), static_cast<uint32_t>(p.size()));
    CHECK_EQ(fed(v, "ab."), p + "ab.");  // too short for a key
  }
  // Every split point of a prose line with one key: output equals the whole-text redaction, and every chunk that
  // ends in plain prose is released completely.
  const std::string line = "Hello world, the token is sk-" + kSecretBody + " and that is all.";
  const std::string want = redact_whole(line, secret);
  for (size_t cut = 0; cut <= line.size(); ++cut) {
    StreamScanner w(StreamConfig{ScanConfig{secret}, 512});
    auto r1 = w.feed(line.substr(0, cut));
    CHECK(r1.is_ok());
    if (cut <= 26) CHECK_EQ(r1.value(), line.substr(0, cut));  // "Hello world, the token is " and every prefix
    if (cut == 27) CHECK_EQ(r1.value(), line.substr(0, 26));   // the "s" of "sk-" waits
    auto r2 = w.feed(line.substr(cut));
    auto r3 = w.finish();
    CHECK(r2.is_ok() && r3.is_ok());
    CHECK_EQ(r1.value() + r2.value() + r3.value(), want);
  }
  // No detector enabled: nothing is ever held.
  StreamScanner z(StreamConfig{ScanConfig{0}, 512});
  CHECK_EQ(fed(z, "sk-" + kSecretBody), "sk-" + kSecretBody);
  CHECK_EQ(z.held_bytes(), 0u);
}

EPIGRAM_TEST(pii_stream_holdback_cap) {
  // A secret longer than the cap: masked as its kind when the cap is reached, the rest of the token dropped. Same
  // result as the whole text here, because the token ends at a hard break.
  const std::string key = "sk-" + std::string(700, 'a') + "b";
  const std::string text = "key " + key + " done.";
  std::vector<std::string> parts;
  for (size_t i = 0; i < text.size(); i += 16) parts.push_back(text.substr(i, 16));
  uint32_t held = 0;
  CHECK_EQ(stream(parts, 512, 0x7F, &held), std::string("key <SECRET> done."));
  CHECK(held <= 512u);
  CHECK_EQ(redact_whole(text), std::string("key <SECRET> done."));
  // A long digit run with no match: released at the cap, unchanged.
  const std::string digits = "id " + std::string(900, '7') + " end";
  parts.clear();
  for (size_t i = 0; i < digits.size(); i += 7) parts.push_back(digits.substr(i, 7));
  CHECK_EQ(stream(parts, 512, 0x7F, &held), digits);
  CHECK(held <= 512u);
  // Smallest cap: never more than 64 bytes held, whatever the text.
  for (uint32_t cap : {64u, 100u, 512u, 4096u}) {
    std::string mixed;
    for (int i = 0; i < 60; ++i) mixed += "AB12 " + luhn("411111111111111") + "-x@example.com+62812000012";
    parts.clear();
    for (size_t i = 0; i < mixed.size(); i += 11) parts.push_back(mixed.substr(i, 11));
    const std::string out = stream(parts, cap, 0x7F, &held);
    CHECK(out != "<error>");
    CHECK(held <= cap);
    CHECK(out.find("x@example.com") == std::string::npos);
  }
  // An address whose domain is still one label when the cap (64) is reached: masked, the rest of it dropped.
  const std::string longmail = "mail us.er@" + std::string(60, 'b') + ".example.com later";
  CHECK_EQ(redact_whole(longmail), std::string("mail <EMAIL> later"));
  parts.clear();
  for (size_t i = 0; i < longmail.size(); i += 9) parts.push_back(longmail.substr(i, 9));
  CHECK_EQ(stream(parts, 64, 0x7F, &held), std::string("mail <EMAIL> later"));
  CHECK(held <= 64u);
  // Configuration limits.
  CHECK(!StreamScanner(StreamConfig{ScanConfig{}, 63}).feed("x").is_ok());
  CHECK(!StreamScanner(StreamConfig{ScanConfig{}, 4097}).feed("x").is_ok());
  CHECK(!StreamScanner(StreamConfig{ScanConfig{0x80}, 512}).feed("x").is_ok());
  CHECK(StreamScanner(StreamConfig{ScanConfig{}, 64}).feed("x").is_ok());
  CHECK(StreamScanner(StreamConfig{ScanConfig{}, 4096}).feed("x").is_ok());
}

EPIGRAM_TEST(pii_stream_large_chunk_of_digits) {
  // One chunk of 4 MiB of digits and digit groups (the soft-break and cap paths with many candidates): split
  // internally into pieces of at most the cap, so it stays linear; the result equals the same text fed in small
  // chunks, and the cap holds after the call.
  std::string text;
  std::mt19937 rng(5);
  while (text.size() < (size_t{4} << 20)) {
    switch (rng() % 4) {
      case 0: text += luhn("411111111111111") + " "; break;
      case 1: text += "0812" + std::to_string(10000000 + rng() % 89999999) + " "; break;
      case 2: text += std::string(1 + rng() % 300, static_cast<char>('0' + rng() % 10)); break;
      default: text += std::to_string(rng() % 10000) + " "; break;
    }
  }
  for (uint32_t cap : {64u, 512u, 4096u}) {
    StreamScanner big(StreamConfig{ScanConfig{0x7F}, cap});
    const auto t0 = std::chrono::steady_clock::now();
    auto r = big.feed(text);
    CHECK(r.is_ok());
    CHECK(big.held_bytes() <= cap);
    auto f = big.finish();
    CHECK(f.is_ok());
    const double secs = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
    CHECK(secs < 30.0);  // generous: sanitizer builds; quadratic work would take far longer
    std::vector<std::string> parts;
    for (size_t i = 0; i < text.size(); i += 4096) parts.push_back(text.substr(i, 4096));
    CHECK_EQ(r.value() + f.value(), stream(parts, cap, 0x7F, nullptr));
    CHECK(r.value().find("<CARD>") != std::string::npos);
  }
}

EPIGRAM_TEST(pii_stream_split_inside_utf8) {
  // Multi-byte characters next to matches, cut at every byte (inside sequences too), and invalid bytes.
  const std::string s = "\xC3\xA9" "x@example.com" "\xE6\x97\xA5" "081200001234" "\xF0\x9F\x98\x80" "NPWP\xC2\xA0"
                        "991234567890123" "\xFF\xC0" + luhn("411111111111111") + "\xE6\x97";
  const std::string want = redact_whole(s);
  CHECK(want.find("<EMAIL>") != std::string::npos && want.find("<NPWP>") != std::string::npos);
  for (size_t a = 0; a <= s.size(); ++a) {
    for (size_t b = a; b <= s.size(); b += 3) CHECK_EQ(stream(split_at(s, {a, b})), want);
  }
  std::vector<std::string> bytes;
  for (char ch : s) bytes.emplace_back(1, ch);
  CHECK_EQ(stream(bytes), want);
}

EPIGRAM_TEST(pii_stream_fuzz_smoke) {
  // Random bytes and spliced synthetic matches through the stream fuzz entry (it aborts on a broken property).
  std::mt19937 rng(79);
  const std::vector<std::string> parts = {
      "x@example.com", "081200001234", "+1 202 555 0123", luhn("411111111111111"), "9901011501900001",
      "99.123.456.7-890.123", "NPWP ", "991234567890123", iban("ZZ", "TEST0000123456789"), "sk-" + kSecretBody,
      group4(iban("ZZ", "TEST0000123456789"), ' '), " ", "-", ".", "@", "+", "\xC3\xA9", "\xFF", "(", ")", "0", "8",
      "ZZ", "A", "a", ",", "\n",
      // E-mail pieces for the cap's e-mail branches: long local parts and domains, dots, a bare '@'.
      "first.last+tag", std::string(40, 'q'), "@example.com", "@" + std::string(70, 'd'), ".example", "x@", "_",
      // Long runs without a break, so a single feed passes caps from 64 to 96.
      std::string(120, '7'), std::string(90, 'k') + "@", "4111 1111 1111 1111 4111 1111 1111 1111",
  };
  for (int it = 0; it < 3000; ++it) {
    std::string s(2, '\0');
    s[0] = static_cast<char>(rng() % 256);
    s[1] = static_cast<char>(rng() % 256);
    const int n = static_cast<int>(rng() % 40);
    for (int i = 0; i < n; ++i) {
      if (rng() % 3 == 0) {
        s.push_back(static_cast<char>(rng() % 256));
      } else {
        s += parts[rng() % parts.size()];
      }
    }
    epigram_fuzz_pii_stream(reinterpret_cast<const uint8_t*>(s.data()), s.size());
  }
  CHECK(true);
}
