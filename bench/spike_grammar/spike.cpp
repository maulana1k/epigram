// Spike: llama.cpp GBNF grammar sampler inside a batched run (constrained and free sequences in one batch),
// per-token sampling overhead, and composition with prefix-cache style KV sharing (llama_memory_seq_cp).
// Uses the same llama.cpp calls as core/src/llama_backend.cpp (llama_batch_ext + llama_process, unified KV).
//
// Usage: spike_grammar <model.gguf> <out_dir>
// Writes <out_dir>/outputs.jsonl (one line per generation) and prints timing numbers. check.py validates.
#include <llama.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <fstream>
#include <memory>
#include <numeric>
#include <string>
#include <vector>

namespace {

// Hand-compiled from schema.json, in the shape epigram's schema compiler emits: fixed key order, compact.
const char* kGrammar = R"GBNF(
root   ::= "{" "\"name\":" str24 "," "\"age\":" int "," "\"tier\":" tier "," "\"tags\":" tags "," "\"active\":" bool "," "\"note\":" note "}"
char   ::= [^"\\\x7F\x00-\x1F] | "\\" (["\\/bfnrt] | "u" [0-9a-fA-F]{4})
str16  ::= "\"" char{0,16} "\""
str24  ::= "\"" char{0,24} "\""
str40  ::= "\"" char{0,40} "\""
int    ::= "-"? ("0" | [1-9] [0-9]{0,15})
tier   ::= "\"free\"" | "\"pro\"" | "\"team\""
tags   ::= "[" "]" | "[" str16 ("," str16){0,2} "]"
bool   ::= "true" | "false"
note   ::= str40 | "null"
)GBNF";

const char* kSystem =
    "You extract customer records. Reply with only one JSON object with keys name, age, tier (free, pro or team), "
    "tags (at most 3 short strings), active (boolean) and note (short string or null).";

const char* kCustomers[] = {
    "Rina, 34, pays for the team plan, loves dark mode and exports, account active.",
    "Budi is 51 and on the free tier; he has not logged in for a year.",
    "Sari (27) upgraded to pro last week, mobile user, asked about invoices.",
    "A 45 year old called Dewi, team plan, churned in March, wants a refund.",
    "Agus, 19, student, free plan, very active in the forum.",
    "Maya, 38, pro plan, uses the API heavily, active, prefers email contact.",
    "Tono is 62, team plan admin for a clinic, active, needs larger fonts.",
    "Lina, 23, signed up yesterday on the free plan, no activity yet.",
    "Hendra, 41, pro, paused his account during travel.",
    "Putri, 30, team plan, power user of reports and dashboards, active.",
};
constexpr int kNumCustomers = sizeof(kCustomers) / sizeof(kCustomers[0]);

using Clock = std::chrono::steady_clock;
double ns_since(Clock::time_point t0) {
  return static_cast<double>(std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - t0).count());
}

std::string json_escape(const std::string& s) {
  std::string o;
  for (unsigned char c : s) {
    switch (c) {
      case '"': o += "\\\""; break;
      case '\\': o += "\\\\"; break;
      case '\n': o += "\\n"; break;
      case '\r': o += "\\r"; break;
      case '\t': o += "\\t"; break;
      default:
        if (c < 0x20) {
          char b[8];
          std::snprintf(b, sizeof(b), "\\u%04x", c);
          o += b;
        } else {
          o += static_cast<char>(c);
        }
    }
  }
  return o;
}

enum class Mode { Free, ChainGrammar, Rejection };
const char* mode_name(Mode m) {
  switch (m) {
    case Mode::Free: return "free";
    case Mode::ChainGrammar: return "chain";
    case Mode::Rejection: return "rejection";
  }
  return "?";
}

struct Env {
  llama_model* model = nullptr;
  llama_context* ctx = nullptr;
  const llama_vocab* vocab = nullptr;
  llama_batch_ext* batch = nullptr;
  int32_t n_vocab = 0;
};

llama_sampler* make_chain(float temp, uint32_t seed, llama_sampler* grammar_first) {
  llama_sampler_chain_params cp = llama_sampler_chain_default_params();
  cp.no_perf = true;
  llama_sampler* c = llama_sampler_chain_init(cp);
  // Grammar must come before any truncating sampler and before the selector: if top_k ran first, every surviving
  // candidate could be grammar-invalid and the selector would pick a rejected token.
  if (grammar_first != nullptr) llama_sampler_chain_add(c, grammar_first);
  if (temp <= 0.0f) {
    llama_sampler_chain_add(c, llama_sampler_init_greedy());
  } else {
    llama_sampler_chain_add(c, llama_sampler_init_top_k(40));
    llama_sampler_chain_add(c, llama_sampler_init_top_p(0.95f, 1));
    llama_sampler_chain_add(c, llama_sampler_init_temp(temp));
    llama_sampler_chain_add(c, llama_sampler_init_dist(seed));
  }
  return c;
}

struct Seq {
  int32_t id = 0;
  Mode mode = Mode::Free;
  uint32_t seed = 0;
  int customer = 0;
  std::vector<llama_token> prompt;
  int32_t n_done = 0;   // prompt tokens already in the KV cache
  int32_t pos = 0;
  llama_token last = 0;
  bool decoding = false, finished = false;
  std::string finish, text;
  int32_t n_out = 0, max_tokens = 0;
  int32_t batch_index = -1;
  llama_sampler* chain = nullptr;    // owns grammar when mode == ChainGrammar
  llama_sampler* grammar = nullptr;  // separate (owned here) when mode == Rejection
  std::vector<llama_token_data> cur;
  int64_t resamples = 0;
  std::vector<double> sample_ns;
  bool threw = false;
  std::string error;
  ~Seq() {
    if (chain) llama_sampler_free(chain);
    if (grammar) llama_sampler_free(grammar);
  }
};

llama_token sample_rejection(Env& e, Seq& s) {
  const float* logits = llama_get_logits_ith(e.ctx, s.batch_index);
  auto fill = [&] {
    s.cur.resize(static_cast<size_t>(e.n_vocab));
    for (llama_token t = 0; t < e.n_vocab; ++t) s.cur[static_cast<size_t>(t)] = {t, logits[t], 0.0f};
    return llama_token_data_array{s.cur.data(), s.cur.size(), -1, false};
  };
  llama_token_data_array arr = fill();
  llama_sampler_apply(s.chain, &arr);
  llama_token id = arr.data[arr.selected].id;
  llama_token_data one{id, 1.0f, 0.0f};
  llama_token_data_array one_arr{&one, 1, -1, false};
  llama_sampler_apply(s.grammar, &one_arr);
  if (one.logit == -INFINITY) {
    ++s.resamples;
    arr = fill();
    llama_sampler_apply(s.grammar, &arr);
    llama_sampler_apply(s.chain, &arr);
    id = arr.data[arr.selected].id;
  }
  llama_sampler_accept(s.grammar, id);
  llama_sampler_accept(s.chain, id);
  return id;
}

std::string piece(const Env& e, llama_token t) {
  char buf[256];
  const int32_t n = llama_token_to_piece(e.vocab, t, buf, sizeof(buf), 0, false);
  return n > 0 ? std::string(buf, static_cast<size_t>(n)) : std::string();
}

std::vector<llama_token> tokenize(const Env& e, const std::string& text) {
  std::vector<llama_token> out(text.size() + 16);
  int32_t n = llama_tokenize(e.vocab, text.data(), static_cast<int32_t>(text.size()), out.data(),
                             static_cast<int32_t>(out.size()), true, true);
  if (n < 0) std::abort();
  out.resize(static_cast<size_t>(n));
  return out;
}

std::string render(const Env& e, int customer) {
  const char* tmpl = llama_model_chat_template(e.model, nullptr);
  std::string user = std::string("Customer: ") + kCustomers[customer];
  llama_chat_message msgs[2] = {{"system", kSystem}, {"user", user.c_str()}};
  std::string buf(8192, '\0');
  const int32_t n = llama_chat_apply_template(tmpl, msgs, 2, true, buf.data(), static_cast<int32_t>(buf.size()));
  if (n < 0 || n > static_cast<int32_t>(buf.size())) std::abort();
  buf.resize(static_cast<size_t>(n));
  return buf;
}

bool init_sampler(Env& e, Seq& s, float temp) {
  if (s.mode == Mode::ChainGrammar) {
    llama_sampler* g = llama_sampler_init_grammar(e.vocab, kGrammar, "root");
    if (g == nullptr) return false;
    s.chain = make_chain(temp, s.seed, g);
  } else if (s.mode == Mode::Rejection) {
    s.grammar = llama_sampler_init_grammar(e.vocab, kGrammar, "root");
    if (s.grammar == nullptr) return false;
    s.chain = make_chain(temp, s.seed, nullptr);
  } else {
    s.chain = make_chain(temp, s.seed, nullptr);
  }
  return true;
}

struct StepStats {
  double prefill_ns = 0;  // first step (prompt), excluded from decode figures
  double decode_ns = 0;   // later steps, wall time including sampling
  double process_ns = 0;  // later steps, llama_process + synchronize only
  int64_t steps = 0;
};

// Continuous-batching style loop (as in core/src/scheduler.cpp): each step decodes the last token of every decoding
// sequence plus whole prompts of prefilling ones, then samples per sequence with its own chain.
bool run_batch(Env& e, std::vector<Seq*>& seqs, StepStats* st) {
  bool first = true;
  for (;;) {
    auto t_step = Clock::now();
    llama_batch_ext_clear(e.batch);
    int n_items = 0;
    for (Seq* s : seqs) {
      s->batch_index = -1;
      if (s->finished) continue;
      if (s->decoding) {
        const int32_t idx = llama_batch_ext_add_token(e.batch, s->id, s->last);
        const llama_pos p = s->pos;
        llama_batch_ext_set_pos(e.batch, idx, &p);
        llama_batch_ext_set_output_logits(e.batch, idx, true);
        s->batch_index = idx;
        ++s->pos;
        ++n_items;
      } else {
        for (int32_t i = s->n_done; i < static_cast<int32_t>(s->prompt.size()); ++i) {
          const int32_t idx = llama_batch_ext_add_token(e.batch, s->id, s->prompt[static_cast<size_t>(i)]);
          const llama_pos p = i;
          llama_batch_ext_set_pos(e.batch, idx, &p);
          if (i + 1 == static_cast<int32_t>(s->prompt.size())) {
            llama_batch_ext_set_output_logits(e.batch, idx, true);
            s->batch_index = idx;
          }
          ++n_items;
        }
        s->n_done = static_cast<int32_t>(s->prompt.size());
        s->pos = s->n_done;
        s->decoding = true;
      }
    }
    if (n_items == 0) return true;
    auto t0 = Clock::now();
    const int32_t rc = llama_process(e.ctx, LLAMA_PROCESS_TYPE_DECODE, e.batch);
    llama_synchronize(e.ctx);
    const double proc_ns = ns_since(t0);
    if (rc != 0) {
      std::fprintf(stderr, "llama_process rc=%d\n", rc);
      return false;
    }
    for (Seq* s : seqs) {
      if (s->finished || s->batch_index < 0) continue;
      llama_token tok = 0;
      auto ts = Clock::now();
      try {
        tok = s->mode == Mode::Rejection ? sample_rejection(e, *s)
                                         : llama_sampler_sample(s->chain, e.ctx, s->batch_index);
      } catch (const std::exception& ex) {
        s->threw = true;
        s->error = ex.what();
        s->finished = true;
        s->finish = "error";
        continue;
      }
      s->sample_ns.push_back(ns_since(ts));
      if (llama_vocab_is_eog(e.vocab, tok)) {
        s->finished = true;
        s->finish = "eog";
        continue;
      }
      s->text += piece(e, tok);
      s->last = tok;
      ++s->n_out;
      if (s->n_out >= s->max_tokens) {
        s->finished = true;
        s->finish = "length";
      }
    }
    if (st) {
      if (first) {
        st->prefill_ns += ns_since(t_step);
      } else {
        st->decode_ns += ns_since(t_step);
        st->process_ns += proc_ns;
        ++st->steps;
      }
    }
    first = false;
  }
}

void clear_seqs(Env& e, const std::vector<Seq*>& seqs) {
  for (Seq* s : seqs) llama_memory_seq_rm(llama_get_memory(e.ctx), s->id, -1, -1);
}

double pct(std::vector<double> v, double p) {
  if (v.empty()) return 0;
  std::sort(v.begin(), v.end());
  return v[static_cast<size_t>(std::min<double>(static_cast<double>(v.size() - 1), p * static_cast<double>(v.size())))];
}
double mean(const std::vector<double>& v) {
  return v.empty() ? 0 : std::accumulate(v.begin(), v.end(), 0.0) / static_cast<double>(v.size());
}

void write_line(std::ofstream& f, const char* phase, const Seq& s) {
  f << "{\"phase\":\"" << phase << "\",\"mode\":\"" << mode_name(s.mode) << "\",\"seq\":" << s.id
    << ",\"seed\":" << s.seed << ",\"customer\":" << s.customer << ",\"finish\":\"" << s.finish
    << "\",\"tokens\":" << s.n_out << ",\"resamples\":" << s.resamples << ",\"error\":\"" << json_escape(s.error)
    << "\",\"text\":\"" << json_escape(s.text) << "\"}\n";
}

void log_silent(enum ggml_log_level, const char*, void*) {}

}  // namespace

int main(int argc, char** argv) {
  if (argc < 3) {
    std::fprintf(stderr, "usage: %s <model.gguf> <out_dir>\n", argv[0]);
    return 2;
  }
  if (std::getenv("SPIKE_LLAMA_LOG") == nullptr) llama_log_set(log_silent, nullptr);
  llama_backend_init();
  Env e;
  llama_model_params mp = llama_model_default_params();
  mp.n_gpu_layers = -1;
  e.model = llama_model_load_from_file(argv[1], mp);
  if (!e.model) return 1;
  llama_context_params cp = llama_context_default_params();
  cp.n_ctx = 8192;
  cp.n_batch = 2048;
  cp.n_ubatch = 512;
  cp.n_seq_max = 8;
  cp.kv_unified = true;
  cp.no_perf = true;
  e.ctx = llama_init_from_model(e.model, cp);
  if (!e.ctx) return 1;
  e.batch = llama_batch_ext_init(e.ctx);
  e.vocab = llama_model_get_vocab(e.model);
  e.n_vocab = llama_vocab_n_tokens(e.vocab);
  std::printf("model n_vocab=%d\n", e.n_vocab);
  std::ofstream out(std::string(argv[2]) + "/outputs.jsonl");
  int failures = 0;

  // ---- 1. API behaviour checks
  {
    auto t0 = Clock::now();
    llama_sampler* g = llama_sampler_init_grammar(e.vocab, kGrammar, "root");
    std::printf("[api] grammar init (parse) %.3f ms, ok=%d\n", ns_since(t0) / 1e6, g != nullptr);
    if (!g) ++failures;
    llama_sampler* bad = llama_sampler_init_grammar(e.vocab, "root ::= \"a", "root");
    std::printf("[api] unparsable grammar -> %s\n", bad == nullptr ? "NULL (ok)" : "non-NULL (unexpected)");
    if (bad) { ++failures; llama_sampler_free(bad); }
    llama_sampler* noroot = llama_sampler_init_grammar(e.vocab, kGrammar, "start");
    std::printf("[api] missing root symbol -> %s\n", noroot == nullptr ? "NULL (ok)" : "non-NULL (unexpected)");
    if (noroot) { ++failures; llama_sampler_free(noroot); }
    llama_sampler* empty = llama_sampler_init_grammar(e.vocab, "", "root");
    std::printf("[api] empty grammar string -> %s\n", empty ? "non-NULL pass-through sampler" : "NULL");
    if (empty) llama_sampler_free(empty);
    llama_sampler* lrec = llama_sampler_init_grammar(e.vocab, "root ::= root \"a\" | \"a\"", "root");
    std::printf("[api] left-recursive grammar -> %s\n", lrec == nullptr ? "NULL (ok)" : "non-NULL");
    if (lrec) llama_sampler_free(lrec);
    // Accepting a token the grammar rejects: llama.cpp throws std::runtime_error through the C API.
    if (g) {
      const auto toks = tokenize(e, "hello");
      try {
        llama_sampler_accept(g, toks.back());
        std::printf("[api] accept of invalid token -> no exception\n");
      } catch (const std::exception& ex) {
        std::printf("[api] accept of invalid token -> std::exception: %s\n", ex.what());
      }
      // clone copies grammar state (needed if a chain must be forked)
      llama_sampler* c = llama_sampler_clone(g);
      std::printf("[api] clone -> %s\n", c ? "ok" : "NULL");
      if (c) llama_sampler_free(c);
      llama_sampler_free(g);
    }
  }

  // ---- 2. Batched correctness: 25 rounds x (2 constrained + 1 free) per sampling mode, temperature 0.8.
  for (Mode cm : {Mode::ChainGrammar, Mode::Rejection}) {
    std::vector<double> ns_con, ns_free;
    int64_t resamples = 0, con_tokens = 0;
    for (int round = 0; round < 25; ++round) {
      Seq a, b, f;
      Seq* trio[3] = {&a, &b, &f};
      for (int k = 0; k < 3; ++k) {
        Seq& s = *trio[k];
        s.id = k;
        s.mode = k < 2 ? cm : Mode::Free;
        s.seed = static_cast<uint32_t>(1000 + round * 3 + k);
        s.customer = (round * 3 + k) % kNumCustomers;
        s.prompt = tokenize(e, render(e, s.customer));
        s.max_tokens = 160;
        if (!init_sampler(e, s, 0.8f)) return 1;
      }
      std::vector<Seq*> v(trio, trio + 3);
      if (!run_batch(e, v, nullptr)) return 1;
      clear_seqs(e, v);
      for (Seq* s : v) {
        write_line(out, "batched", *s);
        if (s->mode == Mode::Free) {
          ns_free.insert(ns_free.end(), s->sample_ns.begin(), s->sample_ns.end());
        } else {
          ns_con.insert(ns_con.end(), s->sample_ns.begin(), s->sample_ns.end());
          resamples += s->resamples;
          con_tokens += static_cast<int64_t>(s->sample_ns.size());
          if (s->threw) std::printf("[batched] seq threw: %s\n", s->error.c_str());
        }
      }
    }
    std::printf("[batched %s] constrained sample: n=%zu mean %.1f us p50 %.1f us p99 %.1f us | free sample: mean %.1f us "
                "p50 %.1f us | resample rate %.1f%%\n",
                mode_name(cm), ns_con.size(), mean(ns_con) / 1e3, pct(ns_con, 0.5) / 1e3, pct(ns_con, 0.99) / 1e3,
                mean(ns_free) / 1e3, pct(ns_free, 0.5) / 1e3,
                con_tokens ? 100.0 * static_cast<double>(resamples) / static_cast<double>(con_tokens) : 0.0);
  }

  // ---- 3. Single-stream throughput: same prompt, greedy and temp 0.8, free vs constrained, 5 repetitions.
  for (float temp : {0.0f, 0.8f}) {
    for (Mode m : {Mode::Free, Mode::ChainGrammar, Mode::Rejection}) {
      std::vector<double> tps, sample_us, decode_us;
      for (int rep = 0; rep < 5; ++rep) {
        Seq s;
        s.id = 0;
        s.mode = m;
        s.seed = 42;
        s.customer = 5;
        s.prompt = tokenize(e, render(e, s.customer));
        s.max_tokens = 120;
        if (!init_sampler(e, s, temp)) return 1;
        std::vector<Seq*> v{&s};
        StepStats st;
        if (!run_batch(e, v, &st)) return 1;
        clear_seqs(e, v);
        // generation rate after the first token: steps / wall time of those steps (decode + sample)
        tps.push_back(static_cast<double>(st.steps) / (st.decode_ns / 1e9));
        sample_us.push_back(mean(s.sample_ns) / 1e3);
        decode_us.push_back(st.process_ns / static_cast<double>(st.steps) / 1e3);
        if (rep == 0) write_line(out, temp > 0 ? "single_t08" : "single_greedy", s);
      }
      std::printf("[single temp=%.1f %-9s] tokens/s %.1f (min %.1f) | sample mean %.1f us | llama_process mean %.1f us\n",
                  temp, mode_name(m), pct(tps, 0.5), *std::min_element(tps.begin(), tps.end()), pct(sample_us, 0.5),
                  pct(decode_us, 0.5));
    }
  }

  // ---- 4. Prefix cache composition: shared prompt prefix decoded once in a cache slot, copied with
  // llama_memory_seq_cp, suffix decoded on the copy; greedy constrained output must equal a fresh run.
  {
    int same = 0;
    for (int c = 0; c < kNumCustomers; ++c) {
      const auto full = tokenize(e, render(e, c));
      // shared prefix = everything up to (not incl.) the last 8 prompt tokens; the cache slot is seq 7
      const int32_t n_prefix = static_cast<int32_t>(full.size()) - 8;
      {
        llama_batch_ext_clear(e.batch);
        for (int32_t i = 0; i < n_prefix; ++i) {
          const int32_t idx = llama_batch_ext_add_token(e.batch, 7, full[static_cast<size_t>(i)]);
          const llama_pos p = i;
          llama_batch_ext_set_pos(e.batch, idx, &p);
        }
        if (llama_process(e.ctx, LLAMA_PROCESS_TYPE_DECODE, e.batch) != 0) return 1;
      }
      llama_memory_seq_cp(llama_get_memory(e.ctx), 7, 0, 0, n_prefix);
      Seq hit, fresh;
      hit.id = 0;
      hit.mode = Mode::ChainGrammar;
      hit.prompt = full;
      hit.n_done = n_prefix;  // cached tokens are skipped, as the scheduler does on a prefix hit
      hit.customer = c;
      hit.max_tokens = 160;
      fresh.id = 1;
      fresh.mode = Mode::ChainGrammar;
      fresh.prompt = full;
      fresh.customer = c;
      fresh.max_tokens = 160;
      if (!init_sampler(e, hit, 0.0f) || !init_sampler(e, fresh, 0.0f)) return 1;
      std::vector<Seq*> v{&hit, &fresh};
      if (!run_batch(e, v, nullptr)) return 1;
      llama_memory_seq_rm(llama_get_memory(e.ctx), 7, -1, -1);
      clear_seqs(e, v);
      write_line(out, "prefix_hit", hit);
      write_line(out, "prefix_fresh", fresh);
      if (hit.text == fresh.text) ++same;
    }
    std::printf("[prefix] greedy constrained output identical (prefix hit vs fresh): %d/%d\n", same, kNumCustomers);
  }

  llama_batch_ext_free(e.batch);
  llama_free(e.ctx);
  llama_model_free(e.model);
  llama_backend_free();
  return failures == 0 ? 0 : 1;
}
