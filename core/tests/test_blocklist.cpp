// Blocklist matcher tests (rules in epigram/blocklist.hpp, decision R4). Every
// phrase is an invented word.
#include <cstdint>
#include <memory>
#include <random>
#include <string>
#include <thread>
#include <vector>

#include "check.hpp"
#include "epigram/blocklist.hpp"

extern "C" int epigram_fuzz_blocklist(const uint8_t* data, size_t size);  // core/fuzz/fuzz_blocklist.cpp

namespace {

using epigram::blocklist::Hit;
using epigram::blocklist::Matcher;
using epigram::blocklist::StreamMatcher;

std::shared_ptr<const Matcher> build(const std::vector<std::string>& phrases) {
  auto r = Matcher::build(phrases);
  return r.is_ok() ? r.value() : nullptr;
}

std::vector<Hit> scan(const std::shared_ptr<const Matcher>& m, const std::string& text) {
  auto r = m->scan(text);
  return r.is_ok() ? r.value() : std::vector<Hit>{Hit{0, 0, 999}};
}

// "begin-end:phrase" of every hit, in order.
std::string show(const std::vector<Hit>& hits) {
  std::string out;
  for (const Hit& h : hits) {
    if (!out.empty()) out += " ";
    out += std::to_string(h.begin) + "-" + std::to_string(h.end) + ":" + std::to_string(h.phrase);
  }
  return out;
}

}  // namespace

EPIGRAM_TEST(blocklist_case_and_boundary) {
  const auto m = build({"zorbex", "Kwazi Mart", "flimbo"});
  CHECK(m != nullptr);
  CHECK_EQ(show(scan(m, "try ZORBEX now")), std::string("4-10:0"));
  CHECK_EQ(show(scan(m, "zorbex")), std::string("0-6:0"));
  CHECK_EQ(show(scan(m, "(Zorbex), flimbo.")), std::string("1-7:0 10-16:2"));
  CHECK_EQ(show(scan(m, "zorbexes zorbex1 xzorbex _zorbex_")), std::string("26-32:0"));  // '_' is a boundary
  CHECK_EQ(show(scan(m, "at kwazi mart today")), std::string("3-13:1"));
  CHECK_EQ(show(scan(m, "at KWAZI \t\n  MART!")), std::string("3-17:1"));  // any whitespace run
  CHECK_EQ(show(scan(m, "kwazimart kwazi-mart")), std::string(""));       // a phrase space needs whitespace
  CHECK_EQ(show(scan(m, "\xC3\xA9zorbex\xC3\xA9")), std::string("2-8:0"));  // bytes >= 0x80 are boundaries
  // Non-ASCII letters match exactly (no Unicode case folding).
  const auto u = build({"caf\xC3\xA9 rouge"});
  CHECK_EQ(show(scan(u, "CAF\xC3\xA9 ROUGE")), std::string("0-11:0"));
  CHECK_EQ(show(scan(u, "CAF\xC3\x89 ROUGE")), std::string(""));
  // Overlapping and nested phrases are all reported, ordered by end, longer first at the same end.
  const auto o = build({"blue zap", "zap", "blue", "zap zap"});
  CHECK_EQ(show(scan(o, "blue zap zap")), std::string("0-4:2 0-8:0 5-8:1 5-12:3 9-12:1"));
  // Leading and trailing whitespace of a phrase is ignored; equal phrases report the first index.
  const auto d = build({"  quix  ", "QUIX"});
  CHECK_EQ(show(scan(d, "a quix b")), std::string("2-6:0"));
  CHECK_EQ(d->max_phrase_bytes(), 4u);
}

EPIGRAM_TEST(blocklist_stream_hit_across_chunks) {
  const auto m = build({"Kwazi Mart", "zorbex"});
  const std::string text = "hello kwazi   mart and Zorbex";
  const std::string want = show(scan(m, text));
  CHECK_EQ(want, std::string("6-18:0 23-29:1"));
  for (size_t a = 0; a <= text.size(); ++a) {
    for (size_t b = a; b <= text.size(); ++b) {
      StreamMatcher s(m);
      std::vector<Hit> got;
      const std::string parts[3] = {text.substr(0, a), text.substr(a, b - a), text.substr(b)};
      uint64_t pos = 0;
      for (const std::string& p : parts) {
        const uint64_t held_from = pos - s.lookahead();
        auto r = s.feed(p);
        CHECK(r.is_ok());
        for (const Hit& h : r.value()) {
          CHECK(h.begin >= held_from);  // the caller held the hit's bytes back
          got.push_back(h);
        }
        pos += p.size();
      }
      auto f = s.finish();
      CHECK(f.is_ok());
      for (const Hit& h : f.value()) got.push_back(h);
      CHECK_EQ(show(got), want);
    }
  }
  // The hit is only reported once the byte after it is known.
  StreamMatcher s(m);
  CHECK(s.feed("say zorbex").value().empty());
  CHECK_EQ(s.lookahead(), 6u);
  CHECK_EQ(show(s.feed("!").value()), std::string("4-10:1"));
  CHECK_EQ(s.lookahead(), 0u);
  CHECK(s.feed(" zorbe").value().empty());
  CHECK_EQ(s.lookahead(), 5u);
  CHECK(s.feed("xy").value().empty());  // "zorbexy": no boundary after
  CHECK_EQ(s.lookahead(), 0u);
  CHECK(s.feed(" zorbex").value().empty());
  CHECK_EQ(show(s.finish().value()), std::string("20-26:1"));  // end of stream is a boundary
  CHECK(!s.feed("x").is_ok());
  CHECK(!s.finish().is_ok());
}

namespace {

// Hits of the text fed in the given parts, then finish().
std::string stream_parts(const std::shared_ptr<const Matcher>& m, const std::vector<std::string>& parts) {
  StreamMatcher s(m);
  std::vector<Hit> got;
  for (const std::string& p : parts) {
    auto r = s.feed(p);
    if (!r.is_ok()) return "feed failed";
    for (const Hit& h : r.value()) got.push_back(h);
  }
  auto f = s.finish();
  if (!f.is_ok()) return "finish failed";
  for (const Hit& h : f.value()) got.push_back(h);
  return show(got);
}

}  // namespace

EPIGRAM_TEST(blocklist_unicode_whitespace_and_zero_width) {
  const auto m = build({"Kwazi Mart", "zorbex"});
  CHECK(m != nullptr);
  CHECK_EQ(show(scan(m, "at kwazi\xC2\xA0" "mart")), std::string("3-14:0"));                 // U+00A0
  CHECK_EQ(show(scan(m, "kwazi\xE3\x80\x80\xE2\x80\x8B mart")), std::string("0-16:0"));  // U+3000, U+200B, space
  const char* const spaces[] = {"\xE2\x80\x80", "\xE2\x80\x85", "\xE2\x80\x8A", "\xE2\x80\xAF", "\xE2\x81\x9F"};
  for (const char* sp : spaces) CHECK_EQ(show(scan(m, std::string("kwazi") + sp + "mart")), std::string("0-12:0"));
  CHECK_EQ(show(scan(m, "zor\xE2\x80\x8B" "bex")), std::string("0-9:1"));        // zero-width space skipped
  CHECK_EQ(show(scan(m, "z\xE2\x80\x8Co\xE2\x80\x8Drbex")), std::string("0-12:1"));  // ZWNJ, ZWJ
  CHECK_EQ(show(scan(m, "\xEF\xBB\xBFzorbex")), std::string("3-9:1"));        // BOM skipped, start still a boundary
  CHECK_EQ(show(scan(m, "zorbex\xE2\x81\xA0s")), std::string(""));            // U+2060 skipped: "zorbexs"
  CHECK_EQ(show(scan(m, "zor\xE2\x80\x8E" "bex")), std::string(""));             // U+200E is not skipped
  CHECK_EQ(show(scan(m, "zorbex\xE2\x80")), std::string("0-6:1"));             // incomplete sequence at the end
  CHECK_EQ(show(scan(m, "kwazi\xC2mart")), std::string(""));                    // a lone 0xC2 is no whitespace
  // Phrases follow the same rules.
  const auto p = build({"kwazi\xC2\xA0\xE2\x80\x8Bmart", "\xE2\x80\x8Bzorbex"});
  CHECK(p != nullptr);
  CHECK_EQ(p->max_phrase_bytes(), 10u);
  CHECK_EQ(show(scan(p, "kwazi mart zorbex")), std::string("0-10:0 11-17:1"));
  CHECK(!Matcher::build({"\xE2\x80\x8B\xC2\xA0"}).is_ok());  // only zero-width and whitespace: empty
  // Every split into three chunks equals the whole text (sequences cut by a chunk boundary wait in the carry).
  const std::string text = "kwazi\xE2\x80\x8B\xC2\xA0" "mart \xEF\xBB\xBFzor\xE2\x81\xA0" "bex\xE3\x80\x80x\xE2\x80";
  const std::string want = show(scan(m, text));
  CHECK_EQ(want, std::string("0-14:0 18-27:1"));
  for (size_t a = 0; a <= text.size(); ++a) {
    for (size_t b = a; b <= text.size(); ++b) {
      CHECK_EQ(stream_parts(m, {text.substr(0, a), text.substr(a, b - a), text.substr(b)}), want);
    }
  }
  // Bytes of a cut sequence are held back: lookahead counts them.
  StreamMatcher s(m);
  CHECK(s.feed("ok \xE2\x80").value().empty());
  CHECK_EQ(s.lookahead(), 2u);
  CHECK(s.feed("\x8B").value().empty());
  CHECK_EQ(s.lookahead(), 0u);
}

EPIGRAM_TEST(blocklist_stream_hold_cap) {
  const auto m = build({"zorbex kwazi"});
  CHECK(m != nullptr);
  const std::string run(1000, ' ');
  // Without a cap, "zorbex" followed by a whitespace run is held back whole.
  StreamMatcher u(m);
  CHECK(u.feed("zorbex").value().empty());
  for (size_t i = 0; i < run.size(); i += 10) CHECK(u.feed(run.substr(i, 10)).value().empty());
  CHECK_EQ(u.lookahead(), 1006u);
  // With a cap of 64 bytes the hold never exceeds it; matching goes on, so the hit is still reported.
  StreamMatcher c(m, 64);
  CHECK(c.feed("zorbex").value().empty());
  for (size_t i = 0; i < run.size(); i += 10) {
    CHECK(c.feed(run.substr(i, 10)).value().empty());
    CHECK(c.lookahead() <= 64u);
  }
  CHECK_EQ(c.lookahead(), 64u);
  CHECK(c.feed("kwazi").value().empty());
  CHECK_EQ(show(c.finish().value()), std::string("0-1011:0"));
  // The cap is never below twice the longest phrase (here 2 x 12 bytes).
  StreamMatcher f(m, 1);
  CHECK(f.feed("zorbex" + std::string(100, '\t')).value().empty());
  CHECK_EQ(f.lookahead(), 24u);
  // Ordinary text is not affected by the cap.
  StreamMatcher o(m, 64);
  CHECK(o.feed("a zorbex kwaz").value().empty());
  CHECK_EQ(o.lookahead(), 11u);
}

EPIGRAM_TEST(blocklist_limits) {
  CHECK(Matcher::build({}).is_ok());
  CHECK_EQ(show(scan(build({}), "anything")), std::string(""));
  CHECK(!Matcher::build({""}).is_ok());
  CHECK(!Matcher::build({" \t\n"}).is_ok());
  CHECK(Matcher::build({std::string(256, 'q')}).is_ok());
  CHECK(!Matcher::build({std::string(257, 'q')}).is_ok());
  CHECK(Matcher::build({std::string(250, 'q') + std::string(6, ' ')}).is_ok());
  CHECK(!Matcher::build({std::string(250, 'q') + std::string(7, ' ')}).is_ok());  // counted before trimming
  CHECK(Matcher::build({"x"}).status().is_ok());
  auto bad = Matcher::build({std::string(300, 'q')});
  CHECK(bad.status().code() == epigram::Code::Invalid);
  // 10,000 phrases of 256 bytes (too many states for the dense table: the sparse automaton is used).
  std::vector<std::string> many;
  std::mt19937 rng(6);
  for (size_t i = 0; i < epigram::blocklist::kMaxPhrases; ++i) {
    std::string p(256, 'a');
    for (char& c : p) c = static_cast<char>('a' + rng() % 26);
    many.push_back(p);
  }
  const std::string probe = many[1234];
  auto big = Matcher::build(many);
  CHECK(big.is_ok());
  CHECK_EQ(show(scan(big.value(), "x " + probe + " y")), std::string("2-258:1234"));
  many.push_back("one too many");
  CHECK(!Matcher::build(many).is_ok());
  // 1,000 short phrases: dense table.
  std::vector<std::string> words;
  for (int i = 0; i < 1000; ++i) words.push_back("wq" + std::to_string(i * 7919) + "zz");
  auto mid = Matcher::build(words);
  CHECK(mid.is_ok());
  CHECK_EQ(show(scan(mid.value(), "see WQ7919ZZ and wq0zz.")), std::string("4-12:1 17-22:0"));
  // Text limit.
  CHECK(!build({"q"})->scan(std::string(size_t{16} * 1024 * 1024 + 1, 'a')).is_ok());
}

EPIGRAM_TEST(blocklist_threads) {
  // A Matcher is shared read-only by many threads (TSan checks for races).
  const auto m = build({"zorbex", "kwazi mart"});
  std::vector<std::thread> ts;
  std::vector<int> ok(8, 0);
  for (int t = 0; t < 8; ++t) {
    ts.emplace_back([&, t] {
      int n = 0;
      for (int i = 0; i < 200; ++i) {
        StreamMatcher s(m);
        auto a = s.feed("a zorbex b kwazi ");
        auto b = s.feed("mart");
        auto c = s.finish();
        n += (scan(m, "zorbex kwazi mart").size() == 2 && a.value().size() == 1 && b.value().empty() &&
              c.value().size() == 1)
                 ? 1
                 : 0;
      }
      ok[static_cast<size_t>(t)] = n;
    });
  }
  for (auto& t : ts) t.join();
  for (int n : ok) CHECK_EQ(n, 200);
}

EPIGRAM_TEST(blocklist_fuzz_smoke) {
  std::mt19937 rng(6);
  const std::vector<std::string> bits = {"zorbex", "Zor", "bex", " ", "  ", "\t", "\n", "kwazi", "mart", "a", "1",
                                         "-", "\xC3\xA9", "\xFF", "ZORBEX", "x", "\xC2\xA0", "\xE2\x80\x8B",
                                         "\xE3\x80\x80", "\xEF\xBB\xBF", "\xE2\x80\xAF", "\xE2\x81\xA0", "\xE2\x80",
                                         "\xE2", "\xC2", "\xEF\xBB"};
  for (int it = 0; it < 3000; ++it) {
    std::string s(2, '\0');
    s[0] = static_cast<char>(rng() % 256);
    s[1] = static_cast<char>(rng() % 256);
    const int n_phr = 1 + static_cast<int>(rng() % 4);
    for (int p = 0; p < n_phr; ++p) {
      const int k = 1 + static_cast<int>(rng() % 3);
      for (int i = 0; i < k; ++i) s += bits[rng() % bits.size()];
      s += "\n";
    }
    const int n = static_cast<int>(rng() % 30);
    for (int i = 0; i < n; ++i) s += rng() % 4 == 0 ? std::string(1, static_cast<char>(rng() % 256)) : bits[rng() % bits.size()];
    epigram_fuzz_blocklist(reinterpret_cast<const uint8_t*>(s.data()), s.size());
  }
  CHECK(true);
}

// A list with more states than the dense table has rows: matches deep in long phrases, a fall back from a deep state
// to another phrase, and the same hits when the text comes in pieces.
EPIGRAM_TEST(blocklist_long_phrases_in_a_large_list) {
  std::mt19937 rng(11);
  std::vector<std::string> phrases;
  for (int i = 0; i < 1500; ++i) {
    std::string p = "q" + std::to_string(i);
    while (p.size() < 200) p += static_cast<char>('a' + rng() % 26);
    phrases.push_back(p);
  }
  const uint32_t tail = static_cast<uint32_t>(phrases.size());
  phrases.push_back("zorbex kwazi");
  phrases.push_back("kwazi mart");
  const auto m = build(phrases);
  CHECK(m != nullptr);
  for (uint32_t i = 0; i < tail; i += 37) {
    const std::string cut = phrases[i].substr(0, 199);
    const std::string text = cut + " " + phrases[i] + " zorbex kwazi mart " + phrases[(i + 1) % tail];
    const std::vector<Hit> hits = scan(m, text);
    CHECK_EQ(hits.size(), 4u);
    if (hits.size() != 4) return;
    CHECK_EQ(hits[0].phrase, i);
    CHECK_EQ(hits[0].begin, 200u);
    CHECK_EQ(hits[1].phrase, tail);
    CHECK_EQ(hits[2].phrase, tail + 1);
    CHECK_EQ(hits[3].phrase, (i + 1) % tail);
    StreamMatcher sm(m);
    std::vector<Hit> got;
    for (size_t at = 0; at < text.size(); at += 7) {
      const auto part = sm.feed(std::string_view(text).substr(at, 7));
      for (const Hit& h : part.value()) got.push_back(h);
    }
    const auto last = sm.finish();
    for (const Hit& h : last.value()) got.push_back(h);
    CHECK_EQ(show(got), show(hits));
  }
}
