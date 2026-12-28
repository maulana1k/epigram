// Engine micro-benchmark (not built by default): cmake --build build/dev --target epigram_engine_bench
//   build/dev/epigram_engine_bench <model.gguf> [runs]
// Reports single-stream greedy decode tokens/s (256 tokens), aggregate tokens/s for 16 concurrent streams of 128
// tokens, and time to first token for a ~1,500-token prompt with a cold vs warm prefix cache.
#include <poll.h>

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <memory>
#include <string>
#include <unordered_map>
#include <vector>

#include "epigram/engine.hpp"

namespace {

using Clock = std::chrono::steady_clock;

struct Run {
  epigram::GenResult res;
  std::string text;
};

// Event-loop style consumer: poll the notify fd, take_ready, read rings until every stream has its terminal frame.
std::vector<Run> wait_all(epigram::Engine& e, const std::vector<std::shared_ptr<epigram::Stream>>& streams) {
  std::vector<Run> out(streams.size());
  std::unordered_map<uint64_t, size_t> idx;
  for (size_t i = 0; i < streams.size(); ++i) idx[streams[i]->id()] = i;
  std::vector<bool> done(streams.size(), false);
  size_t n_done = 0;
  while (n_done < streams.size()) {
    pollfd pfd{e.notify_fd(), POLLIN, 0};
    ::poll(&pfd, 1, 100);
    for (uint64_t id : e.take_ready()) {
      const size_t i = idx.at(id);
      while (auto f = streams[i]->try_read()) {
        if (f->kind == epigram::FrameKind::Text) {
          out[i].text += f->payload;
        } else if (!done[i]) {
          done[i] = true;
          ++n_done;
        }
      }
    }
  }
  for (size_t i = 0; i < streams.size(); ++i) out[i].res = streams[i]->result();
  return out;
}

epigram::SamplingParams greedy(int32_t max_tokens) {
  epigram::SamplingParams p;
  p.temperature = 0.0f;
  p.max_tokens = max_tokens;
  return p;
}

using Msgs = std::vector<epigram::ChatMessage>;

Msgs chat(epigram::Engine& /*e*/, const std::string& system, const std::string& user) {
  return {{"system", system}, {"user", user}};
}

std::shared_ptr<epigram::Stream> submit(epigram::Engine& e, const Msgs& prompt, int32_t max_tokens) {
  auto r = e.submit_chat(prompt, greedy(max_tokens), "");
  if (!r.is_ok()) {
    std::fprintf(stderr, "submit failed: %s\n", r.status().message().c_str());
    std::exit(1);
  }
  return r.value();
}

double median(std::vector<double> v) {
  std::sort(v.begin(), v.end());
  return v.empty() ? 0.0 : v[v.size() / 2];
}

std::string long_system(int variant) {
  std::string s = "Variant " + std::to_string(variant) +
                  ". You are a support assistant for a fictional hardware store. Policy handbook follows.\n";
  for (int i = 1; i <= 48; ++i) {
    s += "Rule " + std::to_string(i) + ": items in aisle " + std::to_string((i + variant) % 17) +
         " may be returned within " + std::to_string(7 + (i * (variant + 1)) % 23) +
         " days with a receipt; staff code " + std::to_string(1000 + i * 37 + variant) + ".\n";
  }
  return s;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc < 2) {
    std::fprintf(stderr, "usage: %s <model.gguf> [runs]\n", argv[0]);
    return 2;
  }
  const int runs = argc > 2 ? std::max(1, std::atoi(argv[2])) : 3;
  epigram::EngineConfig cfg;
  cfg.path = argv[1];
  cfg.n_ctx = 8192;  // shared KV pool: 16 streams x (prompt + 128) and the cached 1,500-token prefixes fit
  const auto t_load = Clock::now();
  auto er = epigram::Engine::load(cfg);
  if (!er.is_ok()) {
    std::fprintf(stderr, "load failed: %s\n", er.status().message().c_str());
    return 1;
  }
  epigram::Engine& e = *er.value();
  const double load_ms = std::chrono::duration<double, std::milli>(Clock::now() - t_load).count();
  const auto info = e.info();
  std::printf("model: %s (n_vocab %d, n_embd %d), load %.0f ms, n_ctx %d, max_seqs %d\n", info.name.c_str(),
              info.n_vocab, info.n_embd, load_ms, cfg.n_ctx, cfg.max_seqs);

  // Warm-up: first decode compiles and allocates Metal pipelines.
  wait_all(e, {submit(e, chat(e, "You are terse.", "Say hi."), 8)});

  // 1. Single-stream greedy decode, 256 tokens.
  std::vector<double> single;
  for (int r = 0; r < runs; ++r) {
    auto out = wait_all(e, {submit(e, chat(e, "You are a novelist.",
                                          "Write a very long and detailed story about a lighthouse keeper "
                                          "and a storm. Do not stop early."),
                                   256)});
    const auto& res = out[0].res;
    const double decode_ms = res.total_ms - res.ttft_ms;
    const double tps = decode_ms > 0 ? (res.tokens_out - 1) / (decode_ms / 1000.0) : 0.0;
    single.push_back(tps);
    std::printf("  single run %d: %d tokens, ttft %.1f ms, decode %.1f tok/s\n", r + 1, res.tokens_out, res.ttft_ms,
                tps);
  }

  // 2. 16 concurrent streams, 128 tokens each.
  std::vector<double> agg;
  for (int r = 0; r < runs; ++r) {
    std::vector<std::shared_ptr<epigram::Stream>> streams;
    const auto t0 = Clock::now();
    for (int i = 0; i < 16; ++i) {
      streams.push_back(submit(e, chat(e, "You are a novelist.",
                                       "Story " + std::to_string(r * 16 + i) +
                                           ": write a long story about a traveller in a city of bridges."),
                               128));
    }
    auto out = wait_all(e, streams);
    const double secs = std::chrono::duration<double>(Clock::now() - t0).count();
    int64_t tokens = 0;
    double ttft_max = 0;
    for (const auto& o : out) {
      tokens += o.res.tokens_out;
      ttft_max = std::max(ttft_max, o.res.ttft_ms);
    }
    agg.push_back(static_cast<double>(tokens) / secs);
    std::printf("  16x run %d: %lld tokens in %.2f s = %.1f tok/s aggregate (max ttft %.1f ms)\n", r + 1,
                static_cast<long long>(tokens), secs, agg.back(), ttft_max);
  }

  // 3. TTFT, ~1,500-token prompt: cold (unique prefix) vs warm (same prompt again, prefix cache hit).
  std::vector<double> cold, warm;
  int prompt_tokens = 0;
  int cached = 0;
  for (int r = 0; r < runs; ++r) {
    const Msgs prompt = chat(e, long_system(100 + r), "Can I return a hammer from aisle 3 after 10 days?");
    prompt_tokens = e.count_chat_tokens(prompt).value();
    auto c = wait_all(e, {submit(e, prompt, 1)});
    auto w = wait_all(e, {submit(e, prompt, 1)});
    cold.push_back(c[0].res.ttft_ms);
    warm.push_back(w[0].res.ttft_ms);
    cached = w[0].res.tokens_cached;
    std::printf("  ttft run %d: %d prompt tokens, cold %.1f ms (cached %d), warm %.1f ms (cached %d)\n", r + 1,
                prompt_tokens, c[0].res.ttft_ms, c[0].res.tokens_cached, w[0].res.ttft_ms, w[0].res.tokens_cached);
  }

  const auto st = e.stats();
  std::printf("\nsummary (median of %d)\n", runs);
  std::printf("  single-stream decode, 256 tokens:     %.1f tok/s\n", median(single));
  std::printf("  16 concurrent streams x 128 tokens:   %.1f tok/s aggregate\n", median(agg));
  std::printf("  ttft %d-token prompt, cold:         %.1f ms (prefill %.0f tok/s)\n", prompt_tokens, median(cold),
              prompt_tokens / (median(cold) / 1000.0));
  std::printf("  ttft %d-token prompt, warm:         %.1f ms (%d tokens from the prefix cache), %.1fx faster\n",
              prompt_tokens, median(warm), cached, median(cold) / median(warm));
  std::printf("  stats: prefix hits %llu, misses %llu, tokens reused %llu, decode ewma %.1f tok/s\n",
              static_cast<unsigned long long>(st.prefix_hits), static_cast<unsigned long long>(st.prefix_misses),
              static_cast<unsigned long long>(st.prefix_tokens_reused), st.decode_tok_s_ewma);
  return 0;
}
