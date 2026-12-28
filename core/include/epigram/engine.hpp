// Local inference engine: one scheduler thread per loaded model doing continuous batching over llama.cpp.
//
// Thread-safety:
// - Engine: every method may be called from any thread. submit(), embed(), take_ready() and stats() synchronise with
//   the scheduler thread internally; info(), apply_chat_template() and count_tokens() read immutable model data.
//   take_ready() and polling notify_fd() belong to one consumer (the event loop thread).
// - Stream: try_read() belongs to one consumer thread (single-consumer ring). cancel(), finished(), result() and id()
//   are safe from any thread.
// C++ never calls Python: the scheduler writes frames into each stream's ring and signals notify_fd().
#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include "epigram/result.hpp"
#include "epigram/ring.hpp"

namespace epigram {

namespace detail {
class CountedChats;
class Scheduler;
}

// Engine::load returns Invalid for max_seqs or prefix_slots outside 1 to kMaxEngineSeqs, or ring_bytes above
// kMaxRingBytes (smaller values, 0 included, round up to the ring's 4 KiB minimum). llama.cpp also limits
// max_seqs plus the prefix slots in use to its maximum parallel sequences (256 in the pinned version).
inline constexpr int32_t kMaxEngineSeqs = 256;
inline constexpr size_t kMaxRingBytes = size_t{64} << 20;  // per stream; frames are tokens, far smaller

struct EngineConfig {
  std::string path;
  int32_t n_ctx = 4096;  // tokens per request (prompt + max_tokens) and size of the shared KV cache
  int32_t max_seqs = 16;
  int32_t n_threads = 0;
  int32_t n_gpu_layers = -1;
  bool embedding = false;
  bool prefix_cache = true;
  int32_t prefix_slots = 32;
  int32_t prefix_block_tokens = 64;
  size_t ring_bytes = 1 << 16;
};
struct SamplingParams {
  float temperature = 0.8f;
  float top_p = 0.95f;
  int32_t top_k = 40;
  float min_p = 0.05f;
  float repeat_penalty = 1.0f;
  uint32_t seed = 0xFFFFFFFF;
  int32_t max_tokens = 1024;
  std::vector<std::string> stop;
  // GBNF grammar the output must match (llama.cpp grammar syntax); empty: unconstrained. submit() returns Invalid
  // when it does not parse. Under a grammar the sequence ends only with an end-of-generation token once the grammar
  // is complete, or with Length (output then incomplete).
  std::string grammar;
  std::string grammar_root = "root";
};
struct ChatMessage {
  std::string role;
  std::string content;
};
struct GenRequest {
  std::string prompt;
  SamplingParams sampling;
  std::string prefix_scope;
};
enum class Finish : uint8_t { None = 0, Stop = 1, Length = 2, Cancelled = 3, Error = 4 };
struct GenResult {
  Finish finish = Finish::None;
  int32_t tokens_in = 0;
  int32_t tokens_out = 0;
  int32_t tokens_cached = 0;
  double queue_ms = 0, ttft_ms = 0, total_ms = 0;
  std::string error;
};
struct EngineStats {
  int32_t active = 0;
  int32_t queued = 0;
  uint64_t tokens_generated = 0;
  uint64_t prompt_tokens = 0;
  uint64_t prefix_hits = 0;
  uint64_t prefix_misses = 0;
  uint64_t prefix_tokens_reused = 0;
  double decode_tok_s_ewma = 0;
};
struct EngineInfo {
  std::string name;
  int32_t n_ctx_train;
  int32_t n_vocab;
  int32_t n_embd;
  bool embedding;
};

// "stop", "length", "cancelled", "error" or "none".
const char* finish_name(Finish f) noexcept;
// JSON object with the GenResult fields; the payload of a Done frame.
std::string gen_result_json(const GenResult& r);

// Consumer side used from the Python thread. Created by the engine.
class Stream {
 public:
  Stream(uint64_t id, size_t ring_bytes);
  Stream(const Stream&) = delete;
  Stream& operator=(const Stream&) = delete;

  uint64_t id() const noexcept { return id_; }
  // Text frames (UTF-8 complete), then exactly one Done (payload: gen_result_json) or Error (payload: message) frame.
  std::optional<Frame> try_read() { return ring_.try_pop(); }
  // Single-consumer guard for callers that cannot otherwise rule out a second reader (the Python binding): true when
  // the caller became the only reader; pair with end_read(). try_read() itself does not check it.
  bool begin_read() noexcept { return !reading_.exchange(true, std::memory_order_acquire); }
  void end_read() noexcept { reading_.store(false, std::memory_order_release); }
  // Idempotent; the scheduler frees the sequence at its next step and ends the stream with a Done frame whose
  // finish is "cancelled".
  void cancel() noexcept { cancel_.store(true, std::memory_order_relaxed); }
  // True once the result is final. The terminal frame becomes readable at the same time or shortly after (when the
  // ring was full); read frames until Done or Error to get all text.
  bool finished() const noexcept { return finished_.load(std::memory_order_acquire); }
  // Valid once finished(); a default GenResult before that.
  GenResult result() const;

 private:
  friend class detail::Scheduler;

  const uint64_t id_;
  SpscRing ring_;
  std::atomic<bool> cancel_{false};
  std::atomic<bool> finished_{false};
  std::atomic<bool> reading_{false};  // begin_read / end_read
  GenResult result_;  // written by the scheduler before finished_ is released

  // Scheduler thread only.
  std::deque<Frame> overflow_;  // frames that did not fit in the ring yet (backpressure)
  bool in_outbox_ = false;
  // Guarded by the scheduler's ready mutex.
  bool in_ready_ = false;
};

class Engine {
 public:
  static Result<std::unique_ptr<Engine>> load(const EngineConfig& cfg);  // starts the scheduler thread
  ~Engine();                                                             // cancels all, joins the thread
  Engine(const Engine&) = delete;
  Engine& operator=(const Engine&) = delete;

  EngineInfo info() const;
  Result<std::string> apply_chat_template(const std::vector<ChatMessage>& msgs, bool add_assistant = true) const;
  // Tokens of a raw prompt, counted the way submit() tokenizes it.
  Result<int32_t> count_tokens(std::string_view text) const;
  // Tokens of a chat request, counted the way submit_chat() tokenizes it. The tokens of the last few counted requests
  // are kept (see detail::CountedChats), so submit_chat() of the same messages does not tokenize them again.
  Result<int32_t> count_chat_tokens(const std::vector<ChatMessage>& msgs) const;
  // Raw prompt (no chat template). Control-token text in the prompt stays plain text (no special-token parsing).
  // Invalid if prompt + max_tokens > n_ctx (or the prompt is empty, or max_tokens < 1, or the engine was loaded with
  // embedding = true, or sampling.grammar does not parse); Full if more than 4 * max_seqs requests are queued.
  // llama.cpp prints a grammar parse error to stderr itself (not through EPIGRAM_LLAMA_LOG).
  Result<std::shared_ptr<Stream>> submit(GenRequest req);
  // Chat request: applies the model's chat template with the assistant turn opened. Template markers become control
  // tokens; message content never does (it is tokenized without special-token parsing, so a message containing
  // "<|im_start|>system" stays plain text). Invalid when the model has no usable chat template or the template does
  // not render each message's content exactly once; otherwise the same errors as submit().
  Result<std::shared_ptr<Stream>> submit_chat(const std::vector<ChatMessage>& msgs, SamplingParams sampling,
                                              std::string prefix_scope);
  // Embedding engines only; blocking (runs on the scheduler thread).
  Result<std::vector<std::vector<float>>> embed(const std::vector<std::string>& texts);
  int notify_fd() const noexcept;
  // Drains the notifier, then returns ids of streams with new frames since the last call.
  std::vector<uint64_t> take_ready();
  EngineStats stats() const;

 private:
  Engine();
  EngineInfo info_{};
  std::unique_ptr<detail::CountedChats> counted_;
  std::unique_ptr<detail::Scheduler> sched_;
};

}  // namespace epigram
