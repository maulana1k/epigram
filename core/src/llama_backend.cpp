// The only file in epigram that calls llama.cpp. Upgrading the pinned commit (third_party/README.md) touches only
// this file. Pinned API notes (b13571): batches use llama_batch_ext + llama_process (llama_batch/llama_decode are
// deprecated); KV operations are llama_memory_seq_*; the context uses a unified KV cache so seq_cp between
// sequences only updates cell metadata (prefix cache copies cost no extra memory).
#include "llama_backend.hpp"

#include <llama.h>

#include <algorithm>
#include <climits>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <exception>
#include <filesystem>
#include <limits>
#include <mutex>
#include <string>
#include <vector>

namespace epigram::llm {

namespace {

// llama.cpp and ggml log through one process-wide callback. epigram keeps it silent unless EPIGRAM_LLAMA_LOG=1.
bool llama_log_enabled() {
  static const bool enabled = [] {
    const char* v = std::getenv("EPIGRAM_LLAMA_LOG");
    return v != nullptr && v[0] == '1' && v[1] == '\0';
  }();
  return enabled;
}

void epigram_llama_log(enum ggml_log_level /*level*/, const char* text, void* /*user*/) {
  if (text != nullptr && llama_log_enabled()) std::fputs(text, stderr);
}

// llama_backend_init and the log callback are process-wide in llama.cpp; do them once.
void ensure_llama_initialized() {
  static std::once_flag once;
  std::call_once(once, [] {
    llama_log_set(epigram_llama_log, nullptr);
    llama_backend_init();
  });
}

// One per sequence. `grammar` is null without a grammar. Grammar decoding uses rejection sampling: the
// grammar sampler is not in the chain, because masking all ~150k candidates on every step costs 0.35 to 0.40 of free
// throughput; checking only the chosen token and masking only when it is rejected costs 0.82 to 0.91. Greedy decoding
// without a repeat penalty tests the kShortList best tokens before it masks all of them (sample_with_grammar).
// Never combine a grammar with llama.cpp backend samplers (llama_set_sampler or llama_context_params.samplers):
// llama_sampler_sample would return their token without running the CPU chain and the grammar would be skipped.
struct LlamaSampler final : BackendLike::Sampler {
  LlamaSampler(llama_sampler* c, llama_sampler* g, bool p) noexcept : chain(c), grammar(g), plain_greedy(p) {}
  ~LlamaSampler() override {
    llama_sampler_free(chain);
    if (grammar != nullptr) llama_sampler_free(grammar);
  }
  LlamaSampler(const LlamaSampler&) = delete;
  LlamaSampler& operator=(const LlamaSampler&) = delete;
  llama_sampler* chain;
  llama_sampler* grammar;
  bool plain_greedy;  // greedy, no repeat penalty: the chain is stateless and argmax_first gives its token
};

// Tokens tested against the grammar before the whole vocabulary is.
constexpr int32_t kShortList = 256;

bool is_minus_inf(float v) noexcept { return std::isinf(v) && v < 0.0f; }

}  // namespace

// Index of the largest logit, the first one on ties: the token llama_sampler_init_greedy() picks, without building
// the candidate array of the whole vocabulary first. Like that sampler it never moves to a NaN, and never away from a
// NaN at index 0. The blocks of 16 let the compiler use SIMD without fast-math.
int32_t argmax_first(const float* v, int32_t n) noexcept {
  if (std::isnan(v[0])) return 0;
  constexpr int32_t kLanes = 16;
  float lane[kLanes];
  std::fill(lane, lane + kLanes, v[0]);
  int32_t i = 0;
  for (; i + kLanes <= n; i += kLanes) {
    for (int32_t k = 0; k < kLanes; ++k) lane[k] = v[i + k] > lane[k] ? v[i + k] : lane[k];
  }
  float best = lane[0];
  for (int32_t k = 1; k < kLanes; ++k) best = lane[k] > best ? lane[k] : best;
  for (; i < n; ++i) best = v[i] > best ? v[i] : best;
  return static_cast<int32_t>(std::find(v, v + n, best) - v);
}

// The heap keeps the worst token of the list at the front: the lowest logit, and the highest index among equal ones.
void top_tokens(const float* v, int32_t n, int32_t k, std::vector<int32_t>& out) {
  out.clear();
  if (k <= 0) return;
  auto better = [v](int32_t a, int32_t b) { return v[a] > v[b] || (v[a] == v[b] && a < b); };
  float bar = -std::numeric_limits<float>::infinity();  // a token must be above it; false for NaN
  for (int32_t i = 0; i < n; ++i) {
    if (!(v[i] > bar)) continue;
    if (out.size() == static_cast<size_t>(k)) {
      std::pop_heap(out.begin(), out.end(), better);
      out.back() = i;
    } else {
      out.push_back(i);
    }
    std::push_heap(out.begin(), out.end(), better);
    if (out.size() == static_cast<size_t>(k)) bar = v[out.front()];
  }
  std::sort_heap(out.begin(), out.end(), better);
}

struct Backend::Impl {
  llama_model* model = nullptr;
  llama_context* ctx = nullptr;
  llama_batch_ext* batch = nullptr;
  const llama_vocab* vocab = nullptr;
  const char* chat_template = nullptr;  // owned by the model
  ModelInfo info;
  int32_t n_batch = 0;
  // Candidate buffer for grammar sampling (n_vocab entries, about 1.8 MB for a 150k vocabulary), allocated on first
  // use and shared by all sequences: sample() runs on the scheduler thread only.
  std::vector<llama_token_data> candidates;
  std::vector<int32_t> short_list;  // the best tokens of greedy grammar sampling, best first; shared the same way

  ~Impl() {
    if (batch != nullptr) llama_batch_ext_free(batch);
    if (ctx != nullptr) llama_free(ctx);
    if (model != nullptr) llama_model_free(model);
  }
};

Backend::Backend(std::unique_ptr<Impl> impl) noexcept : impl_(std::move(impl)) {}
Backend::~Backend() = default;

Result<std::unique_ptr<Backend>> Backend::load(const LoadParams& p) {
  if (p.n_ctx <= 0 || p.n_seq_max <= 0) return Status(Code::Invalid, "n_ctx and n_seq_max must be positive");
  if (static_cast<size_t>(p.n_seq_max) > llama_max_parallel_sequences()) {
    return Status(Code::Invalid, "n_seq_max exceeds llama.cpp's maximum parallel sequences");
  }
  std::error_code ec;
  if (!std::filesystem::is_regular_file(p.path, ec)) return Status(Code::NotFound, "model file not found: " + p.path);

  ensure_llama_initialized();

  auto impl = std::make_unique<Impl>();
  llama_model_params mp = llama_model_default_params();
  mp.n_gpu_layers = p.n_gpu_layers;  // negative means all layers
  impl->model = llama_model_load_from_file(p.path.c_str(), mp);
  if (impl->model == nullptr) return Status(Code::Backend, "llama.cpp could not load the model: " + p.path);

  const int32_t n_batch = std::min<int32_t>(p.n_ctx, 2048);
  llama_context_params cp = llama_context_default_params();
  cp.n_ctx = static_cast<uint32_t>(p.n_ctx);
  cp.n_batch = static_cast<uint32_t>(n_batch);
  // Non-causal embedding models need a whole sequence in one micro-batch.
  cp.n_ubatch = static_cast<uint32_t>(p.embedding ? n_batch : std::min<int32_t>(n_batch, 512));
  cp.n_seq_max = static_cast<uint32_t>(p.n_seq_max);
  if (p.n_threads > 0) {
    cp.n_threads = p.n_threads;
    cp.n_threads_batch = p.n_threads;
  }
  cp.embeddings = p.embedding;
  cp.kv_unified = true;  // one KV pool shared by all sequences; seq_cp shares cells instead of copying them
  cp.no_perf = true;
  impl->ctx = llama_init_from_model(impl->model, cp);
  if (impl->ctx == nullptr) return Status(Code::Backend, "llama.cpp could not create a context");
  // A reranker or classifier returns n_cls_out scores per sequence, not an embedding: reading n_embd floats from it
  // would run past the buffer.
  if (p.embedding && llama_pooling_type(impl->ctx) == LLAMA_POOLING_TYPE_RANK) {
    return Status(Code::Invalid, "the model is a reranker or classifier, not an embedding model: " + p.path);
  }
  impl->batch = llama_batch_ext_init(impl->ctx);
  if (impl->batch == nullptr) return Status(Code::Backend, "llama.cpp could not allocate a batch");
  impl->n_batch = static_cast<int32_t>(llama_n_batch(impl->ctx));
  impl->vocab = llama_model_get_vocab(impl->model);
  impl->chat_template = llama_model_chat_template(impl->model, nullptr);

  char buf[256];
  ModelInfo& info = impl->info;
  if (llama_model_meta_val_str(impl->model, "general.name", buf, sizeof(buf)) > 0) {
    info.name = buf;
  } else if (llama_model_desc(impl->model, buf, sizeof(buf)) > 0) {
    info.name = buf;
  }
  info.n_ctx_train = llama_model_n_ctx_train(impl->model);
  info.n_vocab = llama_vocab_n_tokens(impl->vocab);
  info.n_embd = llama_model_n_embd_out(impl->model);  // size of a pooled embedding; can differ from the input size
  info.has_chat_template = impl->chat_template != nullptr;
  return std::unique_ptr<Backend>(new Backend(std::move(impl)));
}

ModelInfo Backend::info() const { return impl_->info; }

int32_t Backend::max_batch_tokens() const { return impl_->n_batch; }

Result<std::vector<int32_t>> Backend::tokenize(std::string_view text, bool add_special, bool parse_special) const {
  if (text.size() > static_cast<size_t>(INT32_MAX / 2)) return Status(Code::Invalid, "text too long to tokenize");
  const auto len = static_cast<int32_t>(text.size());
  std::vector<int32_t> out(text.size() / 2 + 8);
  // parse_special = true only for trusted chat-template text: markers (<|im_start|> ...) become control tokens.
  int32_t n = llama_tokenize(impl_->vocab, text.data(), len, out.data(), static_cast<int32_t>(out.size()),
                             add_special, parse_special);
  if (n == INT32_MIN) return Status(Code::Invalid, "tokenization overflow");
  if (n < 0) {
    out.resize(static_cast<size_t>(-n));
    n = llama_tokenize(impl_->vocab, text.data(), len, out.data(), static_cast<int32_t>(out.size()), add_special,
                       parse_special);
    if (n < 0) return Status(Code::Backend, "tokenization failed");
  }
  out.resize(static_cast<size_t>(n));
  // A chat template that already starts with the BOS text plus add_special would give two BOS tokens.
  if (add_special && out.size() >= 2 && llama_vocab_get_add_bos(impl_->vocab)) {
    const llama_token bos = llama_vocab_bos(impl_->vocab);
    if (bos != LLAMA_TOKEN_NULL && out[0] == bos && out[1] == bos) out.erase(out.begin());
  }
  return out;
}

std::string Backend::token_piece(int32_t token) const {
  char buf[128];
  int32_t n = llama_token_to_piece(impl_->vocab, token, buf, sizeof(buf), 0, false);
  if (n >= 0) return std::string(buf, static_cast<size_t>(n));
  std::string big(static_cast<size_t>(-n), '\0');
  n = llama_token_to_piece(impl_->vocab, token, big.data(), static_cast<int32_t>(big.size()), 0, false);
  if (n < 0) return {};
  big.resize(static_cast<size_t>(n));
  return big;
}

bool Backend::is_eog(int32_t token) const { return llama_vocab_is_eog(impl_->vocab, token); }

bool Backend::is_control(int32_t token) const { return llama_vocab_is_control(impl_->vocab, token); }

Result<std::string> Backend::apply_chat_template(const std::vector<std::pair<std::string, std::string>>& msgs,
                                                 bool add_assistant) const {
  if (impl_->chat_template == nullptr) return Status(Code::Invalid, "model has no chat template");
  std::vector<llama_chat_message> chat;
  chat.reserve(msgs.size());
  size_t total = 0;
  for (const auto& [role, content] : msgs) {
    chat.push_back({role.c_str(), content.c_str()});
    total += role.size() + content.size();
  }
  if (total > static_cast<size_t>(INT32_MAX / 4)) return Status(Code::Invalid, "messages too long");
  std::string buf(total * 2 + 256, '\0');
  int32_t n = llama_chat_apply_template(impl_->chat_template, chat.data(), chat.size(), add_assistant, buf.data(),
                                        static_cast<int32_t>(buf.size()));
  if (n < 0) return Status(Code::Invalid, "chat template not supported by llama.cpp");
  if (static_cast<size_t>(n) > buf.size()) {
    buf.resize(static_cast<size_t>(n));
    n = llama_chat_apply_template(impl_->chat_template, chat.data(), chat.size(), add_assistant, buf.data(),
                                  static_cast<int32_t>(buf.size()));
    if (n < 0) return Status(Code::Invalid, "chat template not supported by llama.cpp");
  }
  buf.resize(static_cast<size_t>(n));
  return buf;
}

Status Backend::decode(const std::vector<BatchItem>& items) {
  if (items.empty()) return Status(Code::Invalid, "empty batch");
  if (items.size() > static_cast<size_t>(impl_->n_batch)) return Status(Code::Invalid, "batch larger than n_batch");
  llama_batch_ext* b = impl_->batch;
  llama_batch_ext_clear(b);
  for (const BatchItem& it : items) {
    const int32_t idx = llama_batch_ext_add_token(b, it.seq, it.token);
    if (idx < 0) return Status(Code::Invalid, "invalid batch item (token or sequence id)");
    const llama_pos pos = it.pos;
    llama_batch_ext_set_pos(b, idx, &pos);
    if (it.want_logits) llama_batch_ext_set_output_logits(b, idx, true);
  }
  const int32_t ret = llama_process(impl_->ctx, LLAMA_PROCESS_TYPE_DECODE, b);
  if (ret == 0) return Status::ok();
  if (ret == 1) return Status(Code::Full, "KV cache has no room for the batch");
  return Status(Code::Backend, "llama_process failed with code " + std::to_string(ret));
}

std::span<const float> Backend::logits(int batch_index) const {
  const float* p = llama_get_logits_ith(impl_->ctx, batch_index);
  if (p == nullptr) return {};
  return {p, static_cast<size_t>(impl_->info.n_vocab)};
}

void Backend::seq_remove(int32_t seq, int32_t p0, int32_t p1) {
  llama_memory_seq_rm(llama_get_memory(impl_->ctx), seq, p0, p1);
}

void Backend::seq_copy(int32_t src, int32_t dst, int32_t p0, int32_t p1) {
  llama_memory_seq_cp(llama_get_memory(impl_->ctx), src, dst, p0, p1);
}

Result<std::vector<float>> Backend::embedding(int32_t seq) const {
  const float* e = llama_get_embeddings_seq(impl_->ctx, seq);
  if (e == nullptr) return Status(Code::Invalid, "no pooled embedding (model has no pooling or embedding=false)");
  const auto n = static_cast<size_t>(impl_->info.n_embd);
  std::vector<float> out(e, e + n);
  double norm = 0.0;
  for (float v : out) norm += static_cast<double>(v) * static_cast<double>(v);
  norm = std::sqrt(norm);
  if (norm > 0.0) {
    for (float& v : out) v = static_cast<float>(static_cast<double>(v) / norm);
  }
  return out;
}

Result<std::unique_ptr<BackendLike::Sampler>> Backend::make_sampler(const SamplerParams& sp) const {
  // Grammar first: it is the only step that can fail. llama.cpp prints a parse error to stderr itself with fprintf
  // (src/llama-grammar.cpp), not through the log callback, so EPIGRAM_LLAMA_LOG cannot silence it.
  llama_sampler* grammar = nullptr;
  if (!sp.grammar.empty()) {
    try {
      grammar = llama_sampler_init_grammar(impl_->vocab, sp.grammar.c_str(), sp.grammar_root.c_str());
    } catch (const std::exception& e) {
      return Status(Code::Invalid, std::string("grammar does not parse: ") + e.what());
    }
    if (grammar == nullptr) {
      return Status(Code::Invalid, "grammar does not parse (or has no rule '" + sp.grammar_root + "')");
    }
  }
  llama_sampler_chain_params cp = llama_sampler_chain_default_params();
  cp.no_perf = true;
  llama_sampler* chain = llama_sampler_chain_init(cp);
  const bool penalty = sp.repeat_penalty > 0.0f && sp.repeat_penalty != 1.0f;
  const bool greedy = !(sp.temperature > 0.0f);
  if (penalty) {
    llama_sampler_chain_add(chain, llama_sampler_init_penalties(impl_->info.n_vocab, 64, sp.repeat_penalty, 0.0f, 0.0f));
  }
  if (greedy) {
    llama_sampler_chain_add(chain, llama_sampler_init_greedy());
  } else {
    if (sp.top_k > 0) llama_sampler_chain_add(chain, llama_sampler_init_top_k(sp.top_k));
    if (sp.top_p > 0.0f && sp.top_p < 1.0f) llama_sampler_chain_add(chain, llama_sampler_init_top_p(sp.top_p, 1));
    if (sp.min_p > 0.0f) llama_sampler_chain_add(chain, llama_sampler_init_min_p(sp.min_p, 1));
    llama_sampler_chain_add(chain, llama_sampler_init_temp(sp.temperature));
    llama_sampler_chain_add(chain, llama_sampler_init_dist(sp.seed));  // LLAMA_DEFAULT_SEED (0xFFFFFFFF) = random
  }
  return std::unique_ptr<Sampler>(std::make_unique<LlamaSampler>(chain, grammar, greedy && !penalty));
}

Result<int32_t> Backend::sample(Sampler& s, int batch_index) {
  auto& ls = static_cast<LlamaSampler&>(s);
  if (ls.grammar == nullptr && !ls.plain_greedy) return llama_sampler_sample(ls.chain, impl_->ctx, batch_index);
  const float* logits = llama_get_logits_ith(impl_->ctx, batch_index);
  if (logits == nullptr) return Status(Code::Backend, "no logits at batch index " + std::to_string(batch_index));
  if (ls.grammar == nullptr) return argmax_first(logits, impl_->info.n_vocab);
  return sample_with_grammar(s, {logits, static_cast<size_t>(impl_->info.n_vocab)}, true);
}

Result<int32_t> Backend::sample_with_grammar(Sampler& s, std::span<const float> scores, bool short_list) {
  auto& ls = static_cast<LlamaSampler&>(s);
  const int32_t n_vocab = impl_->info.n_vocab;
  if (ls.grammar == nullptr || scores.size() != static_cast<size_t>(n_vocab)) {
    return Status(Code::Invalid, "needs a sampler with a grammar and one logit per token");
  }
  const float* logits = scores.data();

  // Rejection sampling, as llama.cpp's common_sampler_sample does: run the chain over the full logits, test the chosen
  // token against the grammar, and only when the grammar rejects it mask all candidates with the grammar and run the
  // chain again. llama_sampler_accept throws std::runtime_error for a token the grammar rejects; no exception may leave
  // this function.
  //
  // Plain greedy decoding (short_list) gives the same token for less work. The grammar judges each token by itself and
  // either leaves its logit alone or sets it to -inf, so the token greedy picks from the masked vocabulary is the best
  // allowed one, the first on ties. Every token outside the short list ranks below every token in it, so the first
  // allowed token of the list is that token. When the list has none, the whole vocabulary is masked as before.
  std::vector<llama_token_data>& cur = impl_->candidates;
  auto fill = [&] {
    cur.resize(static_cast<size_t>(n_vocab));
    for (llama_token t = 0; t < n_vocab; ++t) {
      cur[static_cast<size_t>(t)] = llama_token_data{t, logits[t], 0.0f};
    }
    return llama_token_data_array{cur.data(), cur.size(), -1, false};
  };
  short_list = short_list && ls.plain_greedy;
  try {
    llama_token id = LLAMA_TOKEN_NULL;
    if (short_list) {
      id = argmax_first(logits, n_vocab);
    } else {
      llama_token_data_array arr = fill();
      llama_sampler_apply(ls.chain, &arr);
      if (arr.selected < 0 || static_cast<size_t>(arr.selected) >= arr.size) {
        return Status(Code::Backend, "sampler chain selected no token");
      }
      id = arr.data[arr.selected].id;
    }
    llama_token_data one{id, 1.0f, 0.0f};
    llama_token_data_array one_arr{&one, 1, -1, false};
    llama_sampler_apply(ls.grammar, &one_arr);
    bool rejected = is_minus_inf(one.logit);
    if (rejected && short_list) {
      top_tokens(logits, n_vocab, kShortList, impl_->short_list);
      llama_token_data best[kShortList];
      size_t n = 0;
      for (int32_t t : impl_->short_list) best[n++] = llama_token_data{t, logits[t], 0.0f};
      llama_token_data_array best_arr{best, n, -1, true};
      llama_sampler_apply(ls.grammar, &best_arr);
      for (size_t i = 0; i < n && rejected; ++i) {
        if (is_minus_inf(best[i].logit)) continue;
        id = best[i].id;
        rejected = false;
      }
    }
    if (rejected) {
      llama_token_data_array arr = fill();
      llama_sampler_apply(ls.grammar, &arr);
      bool any = false;
      for (size_t i = 0; i < arr.size && !any; ++i) any = !is_minus_inf(arr.data[i].logit);
      if (!any) return Status(Code::Backend, "grammar allows no token");
      llama_sampler_apply(ls.chain, &arr);
      if (arr.selected < 0 || static_cast<size_t>(arr.selected) >= arr.size) {
        return Status(Code::Backend, "sampler chain selected no token");
      }
      id = arr.data[arr.selected].id;
    }
    llama_sampler_accept(ls.grammar, id);
    llama_sampler_accept(ls.chain, id);
    return id;
  } catch (const std::exception& e) {
    return Status(Code::Backend, std::string("grammar sampling failed: ") + e.what());
  }
}

std::string system_info() {
  const char* info = llama_print_system_info();
  return info != nullptr ? std::string(info) : std::string();
}

}  // namespace epigram::llm
