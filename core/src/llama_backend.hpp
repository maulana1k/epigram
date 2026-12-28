// Private header for the llama.cpp backend. All llama.cpp calls live in llama_backend.cpp; this header does not
// include llama.h so the rest of epigram-core never sees llama.cpp types.
//
// BackendLike is the interface the scheduler uses. Backend implements it with llama.cpp; tests implement it with a
// deterministic FakeBackend (core/tests/fake_backend.hpp) so the scheduler can be stress-tested under TSan without a
// model.
//
// Thread-safety: info(), tokenize(), token_piece(), is_eog(), apply_chat_template() and max_batch_tokens() are
// const and safe from any thread (they read the immutable vocabulary and model metadata). Everything else (decode,
// logits, seq_*, embedding, sample) belongs to one thread at a time: the engine's scheduler thread. make_sampler() is
// const and safe from any thread (the scheduler calls it on the submitting thread so a bad grammar fails submit());
// each Sampler it returns is then used by one thread at a time.
#pragma once

#include <cstdint>
#include <memory>
#include <span>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "epigram/result.hpp"

namespace epigram::llm {

struct LoadParams {
  std::string path;
  int32_t n_ctx;         // KV cache cells, shared by all sequences (unified KV cache)
  int32_t n_seq_max;     // distinct sequence ids (active sequences + prefix cache slots)
  int32_t n_threads;     // 0: llama.cpp default
  int32_t n_gpu_layers;  // -1: all layers
  bool embedding;
};
struct ModelInfo {
  std::string name;
  int32_t n_ctx_train;
  int32_t n_vocab;
  int32_t n_embd;
  bool has_chat_template;
};
struct BatchItem {
  int32_t seq;
  int32_t pos;
  int32_t token;
  bool want_logits;
};
struct SamplerParams {
  float temperature, top_p, min_p, repeat_penalty;
  int32_t top_k;
  uint32_t seed;
  std::string grammar = {};  // GBNF; empty: no grammar sampler
  std::string grammar_root = "root";
};

class BackendLike {
 public:
  struct Sampler {
    virtual ~Sampler() = default;
  };

  virtual ~BackendLike() = default;
  virtual ModelInfo info() const = 0;
  // add_special: add BOS/EOS as the model requires. parse_special: turn control-token text (such as
  // "<|im_start|>") into control tokens; only trusted template text may be tokenized with it, never user content.
  virtual Result<std::vector<int32_t>> tokenize(std::string_view text, bool add_special, bool parse_special) const = 0;
  virtual std::string token_piece(int32_t token) const = 0;  // raw bytes, may be partial UTF-8
  virtual bool is_eog(int32_t token) const = 0;
  virtual Result<std::string> apply_chat_template(const std::vector<std::pair<std::string, std::string>>& msgs,
                                                  bool add_assistant) const = 0;
  // Most tokens one decode() call accepts (the context's logical batch size).
  virtual int32_t max_batch_tokens() const = 0;
  // One forward pass. Code::Full when the KV cache has no room for the batch (state unchanged), Code::Backend on
  // other failures, Code::Invalid for a malformed batch.
  virtual Status decode(const std::vector<BatchItem>& items) = 0;
  virtual std::span<const float> logits(int batch_index) const = 0;
  virtual void seq_remove(int32_t seq, int32_t p0, int32_t p1) = 0;  // KV cells [p0, p1); p1 = -1 means to end
  virtual void seq_copy(int32_t src, int32_t dst, int32_t p0, int32_t p1) = 0;
  virtual Result<std::vector<float>> embedding(int32_t seq) const = 0;  // pooled, L2-normalized
  // Invalid when the grammar does not parse (or its root rule is missing).
  virtual Result<std::unique_ptr<Sampler>> make_sampler(const SamplerParams&) const = 0;
  // Samples from the logits at batch_index and accepts the token into the sampler. With a grammar the token is one the
  // grammar allows. Code::Backend when the grammar has no allowed token or llama.cpp fails; the sequence then ends.
  virtual Result<int32_t> sample(Sampler&, int batch_index) = 0;
};

class Backend final : public BackendLike {
 public:
  // NotFound when the file does not exist, Backend when llama.cpp cannot load it or create a context.
  static Result<std::unique_ptr<Backend>> load(const LoadParams&);
  ~Backend() override;
  Backend(const Backend&) = delete;
  Backend& operator=(const Backend&) = delete;

  ModelInfo info() const override;
  Result<std::vector<int32_t>> tokenize(std::string_view text, bool add_special, bool parse_special) const override;
  std::string token_piece(int32_t token) const override;
  bool is_eog(int32_t token) const override;
  bool is_control(int32_t token) const;  // a control token such as <|im_start|> (tests and diagnostics)
  Result<std::string> apply_chat_template(const std::vector<std::pair<std::string, std::string>>& msgs,
                                          bool add_assistant) const override;
  int32_t max_batch_tokens() const override;
  Status decode(const std::vector<BatchItem>& items) override;  // one llama_process call
  std::span<const float> logits(int batch_index) const override;
  void seq_remove(int32_t seq, int32_t p0, int32_t p1) override;
  void seq_copy(int32_t src, int32_t dst, int32_t p0, int32_t p1) override;
  Result<std::vector<float>> embedding(int32_t seq) const override;
  Result<std::unique_ptr<Sampler>> make_sampler(const SamplerParams&) const override;
  Result<int32_t> sample(Sampler&, int batch_index) override;
  // The grammar path of sample() over logits given by the caller, info().n_vocab of them. short_list = false always
  // masks the whole vocabulary: the reference that tests compare the short list with. Invalid without a grammar.
  Result<int32_t> sample_with_grammar(Sampler&, std::span<const float> logits, bool short_list);

  struct Impl;

 private:
  explicit Backend(std::unique_ptr<Impl> impl) noexcept;
  std::unique_ptr<Impl> impl_;
};

// The token greedy sampling picks: index of the largest of the n >= 1 logits, the first one on ties (see the .cpp for
// NaN). Pure function; declared here for tests.
int32_t argmax_first(const float* v, int32_t n) noexcept;

// The k best of the n logits, best first: larger logits first, the smaller index first on ties. NaN and -inf are left
// out, so there can be fewer than k. Pure function; declared here for tests.
void top_tokens(const float* v, int32_t n, int32_t k, std::vector<int32_t>& out);

// llama.cpp's build and CPU/GPU feature string (llama_print_system_info).
// Thread-safe: reads static build information only.
std::string system_info();

}  // namespace epigram::llm
