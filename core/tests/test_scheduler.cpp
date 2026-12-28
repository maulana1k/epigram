// Scheduler tests against FakeBackend (no model). scheduler_fake_backend_stress runs under TSan.
#include <poll.h>

#include <atomic>
#include <chrono>
#include <map>
#include <memory>
#include <mutex>
#include <random>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

#include "check.hpp"
#include "fake_backend.hpp"
#include "scheduler.hpp"
#include "utf8.hpp"

using epigram::Finish;
using epigram::FrameKind;
using epigram::SamplingParams;
using epigram::Stream;
using epigram::detail::Scheduler;
using epigram_test::FakeBackend;
using epigram_test::FakeReport;

namespace {

struct Expect {
  std::string text;
  Finish finish = Finish::None;
};

Expect expected(const std::vector<int32_t>& prompt, int32_t max_tokens, int32_t eog_mod,
                const std::vector<std::string>& stops) {
  Expect e;
  epigram::Utf8Joiner j;
  int32_t prev = prompt.back();
  auto pos = static_cast<int32_t>(prompt.size()) - 1;
  int32_t out = 0;
  e.finish = Finish::Length;
  for (;;) {
    const int32_t t = FakeBackend::next_token(prev, pos, eog_mod);
    if (t == 0) {
      e.finish = Finish::Stop;
      break;
    }
    e.text += j.push(FakeBackend::piece(t));
    ++out;
    if (out >= max_tokens) break;
    prev = t;
    ++pos;
  }
  e.text += j.finish();
  size_t best = std::string::npos;
  for (const auto& s : stops) {
    if (s.empty()) continue;
    best = std::min(best, e.text.find(s));
  }
  if (best != std::string::npos) {
    e.text.resize(best);
    e.finish = Finish::Stop;
  }
  return e;
}

std::vector<int32_t> toks(const std::string& s) {
  std::vector<int32_t> v;
  for (char c : s) v.push_back(static_cast<unsigned char>(c));
  return v;
}

struct Collected {
  std::string text;
  int terminals = 0;
  bool after_terminal = false;  // a frame arrived after the terminal frame
  FrameKind terminal_kind = FrameKind::Text;
  std::string terminal_payload;
};

void read_frames(Stream& st, Collected& c) {
  while (auto f = st.try_read()) {
    if (c.terminals > 0) c.after_terminal = true;
    if (f->kind == FrameKind::Text) {
      c.text += f->payload;
    } else {
      ++c.terminals;
      c.terminal_kind = f->kind;
      c.terminal_payload = f->payload;
    }
  }
}

// Event-loop style consumer for a fixed set of streams: poll the notify fd, take_ready, read.
bool collect_all(Scheduler& s, const std::vector<std::shared_ptr<Stream>>& streams, std::vector<Collected>& out,
                 int timeout_ms = 60000) {
  out.assign(streams.size(), Collected{});
  std::unordered_map<uint64_t, size_t> index;
  for (size_t i = 0; i < streams.size(); ++i) index[streams[i]->id()] = i;
  size_t done = 0;
  const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
  while (done < streams.size()) {
    if (std::chrono::steady_clock::now() > deadline) return false;
    pollfd pfd{s.notify_fd(), POLLIN, 0};
    ::poll(&pfd, 1, 50);
    for (uint64_t id : s.take_ready()) {
      auto it = index.find(id);
      if (it == index.end()) continue;
      Collected& c = out[it->second];
      const int before = c.terminals;
      read_frames(*streams[it->second], c);
      if (before == 0 && c.terminals > 0) ++done;
    }
  }
  return true;
}

Scheduler::Config small_config() {
  Scheduler::Config c;
  c.n_ctx = 4096;
  c.max_seqs = 4;
  c.ring_bytes = 4096;
  c.prefill_chunk = 16;
  return c;
}

SamplingParams sampling(int32_t max_tokens, std::vector<std::string> stop = {}) {
  SamplingParams p;
  p.temperature = 0.0f;
  p.max_tokens = max_tokens;
  p.stop = std::move(stop);
  return p;
}

bool report_clean(FakeReport& r) {
  std::lock_guard<std::mutex> lk(r.mu);
  for (const auto& v : r.violations) std::fprintf(stderr, "  violation: %s\n", v.c_str());
  return r.violations.empty();
}

bool kv_released(FakeReport& r, int32_t first_n) {
  std::lock_guard<std::mutex> lk(r.mu);
  for (int32_t i = 0; i < first_n && static_cast<size_t>(i) < r.kv_len_at_exit.size(); ++i) {
    if (r.kv_len_at_exit[static_cast<size_t>(i)] != 0) return false;
  }
  return true;
}

}  // namespace

EPIGRAM_TEST(scheduler_fake_single_and_stop_string) {
  auto report = std::make_shared<FakeReport>();
  FakeBackend::Options o;
  o.n_seq_max = 4;
  o.max_batch = 32;
  {
    auto sr = Scheduler::start(std::make_unique<FakeBackend>(o, report), small_config());
    CHECK(sr.is_ok());
    Scheduler& s = *sr.value();
    const std::string prompt = "The quick brown fox jumps over the lazy dog, twice over.";
    const Expect full = expected(toks(prompt), 40, 0, {});
    CHECK(full.text.size() > 20);
    // A stop string taken from the middle of the expected output.
    const std::string stop = full.text.substr(15, 3);
    const Expect stopped = expected(toks(prompt), 40, 0, {stop});
    CHECK(stopped.finish == Finish::Stop);

    auto a = s.submit(toks(prompt), sampling(40), "");
    auto b = s.submit(toks(prompt), sampling(40, {stop}), "");
    CHECK(a.is_ok() && b.is_ok());
    std::vector<Collected> got;
    CHECK(collect_all(s, {a.value(), b.value()}, got));
    CHECK_EQ(got[0].text, full.text);
    CHECK(got[0].terminal_kind == FrameKind::Done);
    CHECK(a.value()->finished());
    CHECK(a.value()->result().finish == Finish::Length);
    CHECK_EQ(a.value()->result().tokens_out, 40);
    CHECK_EQ(a.value()->result().tokens_in, static_cast<int32_t>(prompt.size()));
    CHECK(got[0].terminal_payload.find("\"finish\":\"length\"") != std::string::npos);
    CHECK_EQ(got[1].text, stopped.text);
    CHECK(b.value()->result().finish == Finish::Stop);

    // Validation.
    CHECK(s.submit({}, sampling(4), "").status().code() == epigram::Code::Invalid);
    CHECK(s.submit(toks("x"), sampling(0), "").status().code() == epigram::Code::Invalid);
    CHECK(s.submit(toks("x"), sampling(4096), "").status().code() == epigram::Code::Invalid);
    CHECK(s.submit(toks("x"), sampling(4095), "").is_ok());
  }
  CHECK(report_clean(*report));
  CHECK(kv_released(*report, 4));
}

EPIGRAM_TEST(scheduler_fake_backpressure) {
  auto report = std::make_shared<FakeReport>();
  FakeBackend::Options o;
  o.n_seq_max = 4;
  auto cfg = small_config();
  cfg.n_ctx = 16384;
  {
    auto sr = Scheduler::start(std::make_unique<FakeBackend>(o, report), cfg);
    CHECK(sr.is_ok());
    Scheduler& s = *sr.value();
    const std::string prompt = "backpressure";
    const Expect e = expected(toks(prompt), 12000, 0, {});
    CHECK(e.text.size() > 3 * 4096);
    auto r = s.submit(toks(prompt), sampling(12000), "");
    CHECK(r.is_ok());
    // Do not read until generation is finished: everything beyond the 4 KiB ring waits in the overflow buffer.
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(60);
    while (!r.value()->finished() && std::chrono::steady_clock::now() < deadline) {
      std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
    CHECK(r.value()->finished());
    std::vector<Collected> got;
    CHECK(collect_all(s, {r.value()}, got));
    CHECK_EQ(got[0].terminals, 1);
    CHECK(!got[0].after_terminal);
    CHECK(got[0].text == e.text);
  }
  CHECK(report_clean(*report));
}

EPIGRAM_TEST(scheduler_fake_decode_error_and_kv_full) {
  {
    // Injected backend failures fail the sequences in that batch with an Error frame; the scheduler keeps going.
    auto report = std::make_shared<FakeReport>();
    FakeBackend::Options o;
    o.n_seq_max = 4;
    o.fail_every = 7;
    {
      auto sr = Scheduler::start(std::make_unique<FakeBackend>(o, report), small_config());
      CHECK(sr.is_ok());
      Scheduler& s = *sr.value();
      std::vector<std::shared_ptr<Stream>> streams;
      for (int i = 0; i < 6; ++i) {
        auto r = s.submit(toks("prompt number " + std::to_string(i)), sampling(30), "");
        CHECK(r.is_ok());
        streams.push_back(r.value());
      }
      std::vector<Collected> got;
      CHECK(collect_all(s, streams, got));
      int errors = 0;
      for (size_t i = 0; i < streams.size(); ++i) {
        CHECK_EQ(got[i].terminals, 1);
        if (got[i].terminal_kind == FrameKind::Error) {
          ++errors;
          CHECK(streams[i]->result().finish == Finish::Error);
          CHECK(!streams[i]->result().error.empty());
        }
      }
      CHECK(errors >= 1);
    }
    CHECK(report_clean(*report));
    CHECK(kv_released(*report, 4));
  }
  {
    // A KV cache too small for all concurrent requests: prefills wait, then the newest sequence fails; nothing hangs.
    auto report = std::make_shared<FakeReport>();
    FakeBackend::Options o;
    o.n_seq_max = 4;
    o.kv_cells = 200;
    {
      auto sr = Scheduler::start(std::make_unique<FakeBackend>(o, report), small_config());
      CHECK(sr.is_ok());
      Scheduler& s = *sr.value();
      std::vector<std::shared_ptr<Stream>> streams;
      std::vector<Expect> exp;
      for (int i = 0; i < 6; ++i) {
        const std::string p = "request " + std::to_string(i) + " with a prompt of moderate length....";
        auto r = s.submit(toks(p), sampling(60), "");
        CHECK(r.is_ok());
        streams.push_back(r.value());
        exp.push_back(expected(toks(p), 60, 0, {}));
      }
      std::vector<Collected> got;
      CHECK(collect_all(s, streams, got));
      int ok = 0;
      for (size_t i = 0; i < streams.size(); ++i) {
        CHECK_EQ(got[i].terminals, 1);
        if (got[i].terminal_kind == FrameKind::Done) {
          CHECK_EQ(got[i].text, exp[i].text);
          ++ok;
        }
      }
      CHECK(ok >= 1);
    }
    CHECK(report_clean(*report));
    CHECK(report->full_count.load() >= 1);
    CHECK(kv_released(*report, 4));
  }
}

EPIGRAM_TEST(scheduler_fake_backend_stress) {
  constexpr int kProducers = 4;
  constexpr int kPerProducer = 60;
  constexpr int32_t kEogMod = 97;
  auto report = std::make_shared<FakeReport>();
  FakeBackend::Options o;
  o.n_seq_max = 8 + 4;  // max_seqs + prefix_slots
  o.max_batch = 64;
  o.eog_mod = kEogMod;
  o.decode_sleep_us = 20;
  Scheduler::Config cfg;
  cfg.n_ctx = 4096;
  cfg.max_seqs = 8;
  cfg.ring_bytes = 4096;
  cfg.prefill_chunk = 24;
  cfg.prefix_slots = 4;
  cfg.prefix_block_tokens = 16;
  const std::string shared[3] = {"You are a helpful assistant. Answer briefly.\n",
                                 "System: context document number two, with some text.\n",
                                 "Tenant-specific preamble for a third kind of request\n"};

  struct Entry {
    std::shared_ptr<Stream> stream;
    Expect exp;
    bool cancelled = false;
    Collected got;
  };
  std::mutex reg_mu;
  std::map<uint64_t, Entry> reg;  // guarded by reg_mu
  std::atomic<int> submitted{0};
  std::atomic<int> full_retries{0};
  std::atomic<bool> producers_done{false};
  std::atomic<bool> timed_out{false};
  int finished = 0;
  {
    auto sr = Scheduler::start(std::make_unique<FakeBackend>(o, report), cfg);
    CHECK(sr.is_ok());
    Scheduler& s = *sr.value();

    std::thread consumer([&] {
      std::vector<uint64_t> dirty;
      const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(120);
      std::mt19937 rng(7);
      for (;;) {
        if (std::chrono::steady_clock::now() > deadline) {
          timed_out = true;
          return;
        }
        pollfd pfd{s.notify_fd(), POLLIN, 0};
        ::poll(&pfd, 1, 5);
        for (uint64_t id : s.take_ready()) dirty.push_back(id);
        if (rng() % 8 == 0) std::this_thread::sleep_for(std::chrono::microseconds(500));  // slow consumer
        std::lock_guard<std::mutex> lk(reg_mu);
        std::vector<uint64_t> keep;
        for (uint64_t id : dirty) {
          auto it = reg.find(id);
          if (it == reg.end()) {
            keep.push_back(id);  // frames arrived before the producer registered the stream
            continue;
          }
          const int before = it->second.got.terminals;
          read_frames(*it->second.stream, it->second.got);
          if (before == 0 && it->second.got.terminals > 0) ++finished;
        }
        dirty.swap(keep);
        if (producers_done.load() && finished == submitted.load()) return;
      }
    });

    std::vector<std::thread> producers;
    for (int p = 0; p < kProducers; ++p) {
      producers.emplace_back([&, p] {
        std::mt19937 rng(static_cast<uint32_t>(1000 + p));
        for (int i = 0; i < kPerProducer; ++i) {
          const int kind = static_cast<int>(rng() % 4);  // 3 shared prefixes or none
          std::string prompt = kind < 3 ? shared[kind] : std::string();
          const std::string scope = rng() % 2 == 0 ? "" : "tenant-" + std::to_string(rng() % 3);
          const size_t len = 1 + rng() % 150;
          for (size_t k = 0; k < len; ++k) prompt.push_back(static_cast<char>(' ' + rng() % 90));
          const auto max_tokens = static_cast<int32_t>(1 + rng() % 120);
          std::vector<std::string> stop;
          if (rng() % 5 == 0) stop = {"qa", "zz"};
          auto t = s.backend().tokenize(prompt, true, false);
          if (!t.is_ok()) return;
          const Expect exp = expected(t.value(), max_tokens, kEogMod, stop);
          epigram::Result<std::shared_ptr<Stream>> r = epigram::Status(epigram::Code::Full, "");
          for (;;) {
            r = s.submit(t.value(), sampling(max_tokens, stop), scope);
            if (r.is_ok() || r.status().code() != epigram::Code::Full) break;
            ++full_retries;
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
          }
          if (!r.is_ok()) return;
          const bool cancel = rng() % 10 == 0;
          {
            std::lock_guard<std::mutex> lk(reg_mu);
            reg[r.value()->id()] = Entry{r.value(), exp, cancel, {}};
          }
          ++submitted;
          if (cancel) {
            if (rng() % 2 == 0) std::this_thread::sleep_for(std::chrono::microseconds(rng() % 2000));
            r.value()->cancel();
            r.value()->cancel();  // idempotent
          }
        }
      });
    }
    for (auto& t : producers) t.join();
    producers_done = true;
    consumer.join();
    CHECK(!timed_out.load());
    const auto st = s.stats();
    CHECK_EQ(st.queued, 0);
    CHECK(st.prefix_hits > 0);
    std::fprintf(stderr, "  prefix hits %llu, misses %llu, tokens reused %llu\n",
                 static_cast<unsigned long long>(st.prefix_hits), static_cast<unsigned long long>(st.prefix_misses),
                 static_cast<unsigned long long>(st.prefix_tokens_reused));
  }  // scheduler joins here
  CHECK_EQ(submitted.load(), kProducers * kPerProducer);
  CHECK_EQ(finished, submitted.load());
  int cancelled = 0;
  for (auto& [id, e] : reg) {
    CHECK_EQ(e.got.terminals, 1);
    CHECK(!e.got.after_terminal);
    CHECK(e.stream->finished());
    const auto res = e.stream->result();
    if (res.finish == Finish::Cancelled) {
      CHECK(e.cancelled);
      ++cancelled;
      CHECK(e.got.terminal_kind == FrameKind::Done);
      // Text so far is a prefix of the full output (stop-string holdback can only shorten it).
      CHECK(e.exp.text.compare(0, e.got.text.size(), e.got.text) == 0);
    } else {
      CHECK(res.finish == e.exp.finish);
      CHECK(e.got.text == e.exp.text);
      CHECK(res.tokens_cached >= 0 && res.tokens_cached < res.tokens_in);
    }
  }
  std::fprintf(stderr, "  %d requests, %d cancelled before finishing, %d Full retries, %lld decode calls\n",
               submitted.load(), cancelled, full_retries.load(),
               static_cast<long long>(report->decode_calls.load()));
  CHECK(report_clean(*report));
  CHECK(kv_released(*report, 8));
}

EPIGRAM_TEST(scheduler_fake_prefix_cache) {
  auto report = std::make_shared<FakeReport>();
  FakeBackend::Options o;
  o.n_seq_max = 4 + 2;
  auto cfg = small_config();
  cfg.prefix_slots = 2;
  cfg.prefix_block_tokens = 16;
  {
    auto sr = Scheduler::start(std::make_unique<FakeBackend>(o, report), cfg);
    CHECK(sr.is_ok());
    Scheduler& s = *sr.value();
    std::string prompt;
    for (int i = 0; i < 100; ++i) prompt.push_back(static_cast<char>('A' + i % 26));
    const Expect e = expected(toks(prompt), 20, 0, {});
    auto run = [&](const std::string& scope, epigram::GenResult* res) {
      auto r = s.submit(toks(prompt), sampling(20), scope);
      std::vector<Collected> got;
      if (!r.is_ok() || !collect_all(s, {r.value()}, got)) return std::string("<failed>");
      *res = r.value()->result();
      return got[0].text;
    };
    epigram::GenResult r1, r2, r3, r4;
    CHECK_EQ(run("tenant-a", &r1), e.text);
    CHECK_EQ(r1.tokens_cached, 0);
    CHECK_EQ(run("tenant-a", &r2), e.text);
    CHECK_EQ(r2.tokens_cached, 99);  // the whole prompt but its last token (6 blocks of 16 plus the tail)
    CHECK_EQ(run("tenant-b", &r3), e.text);
    CHECK_EQ(r3.tokens_cached, 0);  // other tenant: miss
    CHECK_EQ(run("tenant-b", &r4), e.text);
    CHECK_EQ(r4.tokens_cached, 99);
    const auto st = s.stats();
    CHECK_EQ(st.prefix_hits, uint64_t{2});
    CHECK_EQ(st.prefix_misses, uint64_t{2});
    CHECK_EQ(st.prefix_tokens_reused, uint64_t{198});
    // A prompt that is exactly 6 blocks long still re-decodes its last token.
    epigram::GenResult r5;
    const std::string p96 = prompt.substr(0, 96);
    auto r = s.submit(toks(p96), sampling(5), "tenant-a");
    CHECK(r.is_ok());
    std::vector<Collected> got;
    CHECK(collect_all(s, {r.value()}, got));
    CHECK_EQ(got[0].text, expected(toks(p96), 5, 0, {}).text);
    CHECK_EQ(r.value()->result().tokens_cached, 95);
  }
  CHECK(report_clean(*report));
  CHECK(report->copies.load() >= 4);
  CHECK(kv_released(*report, 4));
}

EPIGRAM_TEST(scheduler_fake_short_prompts_reused_per_tenant) {
  auto report = std::make_shared<FakeReport>();
  FakeBackend::Options o;
  o.n_seq_max = 4 + 8;
  auto cfg = small_config();
  cfg.prefix_slots = 8;
  cfg.prefix_block_tokens = 64;
  {
    auto sr = Scheduler::start(std::make_unique<FakeBackend>(o, report), cfg);
    CHECK(sr.is_ok());
    Scheduler& s = *sr.value();
    auto run = [&](const std::string& prompt, const std::string& scope) {
      auto r = s.submit(toks(prompt), sampling(8), scope);
      std::vector<Collected> got;
      if (!r.is_ok() || !collect_all(s, {r.value()}, got)) return -1;
      if (got[0].text != expected(toks(prompt), 8, 0, {}).text) return -2;
      return static_cast<int>(r.value()->result().tokens_cached);
    };
    const std::string p = "a short prompt";  // 14 tokens, under one block
    CHECK_EQ(run(p, "tenant-a"), 0);
    CHECK_EQ(run(p, "tenant-a"), 13);  // all but the last token
    CHECK_EQ(run(p, "tenant-b"), 0);   // never another tenant's
    CHECK_EQ(run(p, ""), 0);
    CHECK_EQ(run(p, "tenant-b"), 13);
    CHECK_EQ(run("a short story", "tenant-a"), 8);  // the common start of the two prompts
  }
  CHECK(report_clean(*report));
  CHECK(kv_released(*report, 4));
}

EPIGRAM_TEST(scheduler_fake_kv_full_evicts_one_prefix_at_a_time) {
  auto report = std::make_shared<FakeReport>();
  FakeBackend::Options o;
  o.n_seq_max = 4 + 4;
  o.kv_cells = 500;
  auto cfg = small_config();
  cfg.n_ctx = 500;
  cfg.prefix_slots = 4;
  cfg.prefix_block_tokens = 16;
  {
    auto sr = Scheduler::start(std::make_unique<FakeBackend>(o, report), cfg);
    CHECK(sr.is_ok());
    Scheduler& s = *sr.value();
    auto run = [&](char c, int len, int max_tokens) {
      const std::string prompt(static_cast<size_t>(len), c);
      auto r = s.submit(toks(prompt), sampling(max_tokens), "t");
      std::vector<Collected> got;
      if (!r.is_ok() || !collect_all(s, {r.value()}, got)) return -1;
      if (got[0].text != expected(toks(prompt), max_tokens, 0, {}).text) return -2;
      return static_cast<int>(r.value()->result().tokens_cached);
    };
    // Four cached prompts of 100 tokens fill 400 of 500 cells.
    for (char c : {'A', 'B', 'C', 'D'}) CHECK_EQ(run(c, 100, 2), 0);
    CHECK_EQ(report->full_count.load(), int64_t{0});
    // A request that needs about 150 cells takes the oldest one (A) only and never fails.
    CHECK_EQ(run('E', 140, 10), 0);
    CHECK_EQ(report->full_count.load(), int64_t{1});
    CHECK_EQ(run('D', 100, 2), 99);
    CHECK_EQ(run('C', 100, 2), 99);
    CHECK_EQ(run('A', 100, 2), 0);
    // A request that needs almost the whole pool takes all of them: running requests always win.
    CHECK_EQ(run('F', 460, 30), 0);
  }
  CHECK(report_clean(*report));
  CHECK(kv_released(*report, 4));
}

EPIGRAM_TEST(counted_chats_reused_only_for_the_same_messages) {
  using epigram::ChatMessage;
  epigram::detail::CountedChats c;
  const std::vector<ChatMessage> a{{"system", "be brief"}, {"user", "hello"}};
  CHECK(!c.take(a).has_value());
  c.put(a, {1, 2, 3});
  // A changed content or role, a missing message or moved text never matches.
  CHECK(!c.take({{"system", "be brief"}, {"user", "hell"}}).has_value());
  CHECK(!c.take({{"user", "be brief"}, {"user", "hello"}}).has_value());
  CHECK(!c.take({{"system", "be brief"}}).has_value());
  CHECK(!c.take({{"system", "be briefhel"}, {"user", "lo"}}).has_value());
  CHECK(!c.take({}).has_value());
  auto t = c.take(a);
  CHECK(t.has_value());
  CHECK(*t == (std::vector<int32_t>{1, 2, 3}));
  CHECK(!c.take(a).has_value());  // taken once
  // Bounded: the oldest entry goes first.
  for (int32_t i = 0; i <= static_cast<int32_t>(epigram::detail::CountedChats::kEntries); ++i) {
    c.put({{"user", std::to_string(i)}}, {i});
  }
  CHECK(!c.take({{"user", "0"}}).has_value());
  CHECK(c.take({{"user", "1"}}).has_value());
  CHECK(c.take({{"user", "8"}}).has_value());
}
