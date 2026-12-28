// Private: the continuous-batching scheduler behind epigram::Engine. Works against llm::BackendLike so tests can drive
// it with a FakeBackend. Thread-safety: public methods are safe from any thread (see engine.hpp); the backend is
// used only by the scheduler thread after start(), except its const thread-safe methods.
#pragma once

#include <condition_variable>
#include <cstdint>
#include <deque>
#include <future>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <vector>

#include "epigram/engine.hpp"
#include "epigram/notifier.hpp"
#include "epigram/prefix_cache.hpp"
#include "epigram/result.hpp"
#include "llama_backend.hpp"
#include "utf8.hpp"

namespace epigram::detail {

// ---- Chat tokenization that keeps message content out of control tokens (implemented in engine.cpp).
// The chat template is rendered with a unique sentinel in place of each message's content; the rendered text is split
// at the sentinels; template pieces are tokenized with special-token parsing, message contents without it.

// "\x1EEPIGRAM_<nonce as 16 hex digits>_<i>\x1E".
std::string chat_sentinel(uint64_t nonce, size_t i);
// A byte range of the rendered template: template text (message == -1) or the place of message `message`'s content.
struct ChatSegment {
  size_t begin = 0;
  size_t end = 0;
  int32_t message = -1;
};
// Splits `rendered` at the sentinels. The result always starts with a template segment (possibly empty) and alternates
// template text and content places in rendered order. Invalid unless every sentinel occurs exactly once.
Result<std::vector<ChatSegment>> split_chat_render(std::string_view rendered, const std::vector<std::string>& sentinels);
// Renders msgs through the backend's chat template and tokenizes as described above. The first template piece gets
// add_special (BOS as the model requires); nothing else does.
Result<std::vector<int32_t>> tokenize_chat(const llm::BackendLike& backend, const std::vector<ChatMessage>& msgs,
                                           bool add_assistant, uint64_t nonce);

// The tokens of the last few chats that were counted, so that a request that is counted (for the input limit and the
// budget) and then submitted is tokenized once. A hit needs the same messages, compared in full: a request whose text
// was changed in between (masked by a guard, for example) is tokenized again. take() removes the entry; what is never
// taken is pushed out by later requests. Thread-safe.
class CountedChats {
 public:
  static constexpr size_t kEntries = 8;
  void put(const std::vector<ChatMessage>& msgs, std::vector<int32_t> tokens);
  std::optional<std::vector<int32_t>> take(const std::vector<ChatMessage>& msgs);

 private:
  struct Entry {
    std::vector<ChatMessage> msgs;
    std::vector<int32_t> tokens;
  };
  std::mutex mu_;
  std::deque<Entry> entries_;  // guarded by mu_, oldest first
};

class Scheduler {
 public:
  struct Config {
    int32_t n_ctx = 4096;
    int32_t max_seqs = 16;
    int32_t prefix_slots = 0;  // 0 disables the prefix cache
    int32_t prefix_block_tokens = 64;
    size_t ring_bytes = 1 << 16;
    int32_t prefill_chunk = 512;
    bool embedding = false;
  };

  static Result<std::unique_ptr<Scheduler>> start(std::unique_ptr<llm::BackendLike> backend, const Config& cfg);
  ~Scheduler();  // cancels everything and joins the scheduler thread
  Scheduler(const Scheduler&) = delete;
  Scheduler& operator=(const Scheduler&) = delete;

  const llm::BackendLike& backend() const noexcept { return *backend_; }
  const Config& config() const noexcept { return cfg_; }

  Result<std::shared_ptr<Stream>> submit(std::vector<int32_t> tokens, SamplingParams sampling, std::string scope);
  Result<std::vector<std::vector<float>>> embed(std::vector<std::vector<int32_t>> inputs);
  int notify_fd() const noexcept { return notifier_->read_fd(); }
  std::vector<uint64_t> take_ready();
  EngineStats stats() const;

 private:
  using Clock = std::chrono::steady_clock;

  struct Pending {
    std::shared_ptr<Stream> stream;
    std::vector<int32_t> tokens;
    SamplingParams sampling;
    std::string scope;
    Clock::time_point t_submit;
    std::unique_ptr<llm::BackendLike::Sampler> sampler;  // created by submit() so a bad grammar fails there
  };
  struct EmbedJob {
    std::vector<std::vector<int32_t>> inputs;
    std::promise<Result<std::vector<std::vector<float>>>> done;
  };
  struct Seq {
    int32_t slot = -1;
    std::shared_ptr<Stream> stream;
    std::vector<int32_t> prompt;
    SamplingParams sampling;
    std::string scope;
    std::unique_ptr<llm::BackendLike::Sampler> sampler;
    Utf8Joiner joiner;
    std::string held;     // text withheld because it may be the start of a stop string
    int32_t n_done = 0;   // prompt tokens in the KV cache (cached + prefilled)
    int32_t n_past = 0;   // tokens in the KV cache for this sequence
    int32_t last_token = -1;
    int32_t tokens_out = 0;
    int32_t tokens_cached = 0;
    int32_t chunk = 0;      // prompt tokens in the current batch
    int batch_index = -1;   // batch index with logits in the current batch, -1 if none
    bool in_batch = false;
    uint64_t admit_order = 0;
    Clock::time_point t_submit, t_admit, t_first;
    bool have_first = false;
    bool done = false;
  };

  Scheduler(std::unique_ptr<llm::BackendLike> backend, const Config& cfg, std::unique_ptr<Notifier> notifier);
  void run();
  void admit(Pending p);
  void step();
  bool build_batch(std::vector<llm::BatchItem>& items, bool decode_only);
  void on_token(Seq& s, int32_t token);
  void on_text(Seq& s, const std::string& text);
  void finish(Seq& s, Finish f, std::string error = {});
  bool evict_prefix_slot();  // drops the least recently used cached prefix; false when none is left
  void on_release(Seq& s, Finish f);  // offers the finished prompt to the prefix cache
  void run_embed(EmbedJob& job);
  void emit_text(const std::shared_ptr<Stream>& sp, std::string_view text);
  void emit_terminal(const std::shared_ptr<Stream>& sp, FrameKind kind, std::string payload, GenResult result);
  void enqueue_frame(const std::shared_ptr<Stream>& sp, FrameKind kind, std::string payload);
  bool flush(const std::shared_ptr<Stream>& sp);  // true if a frame was pushed
  void flush_outbox();
  void mark_ready(const std::shared_ptr<Stream>& sp);
  void shutdown_all();

  const Config cfg_;
  std::unique_ptr<llm::BackendLike> backend_;
  std::unique_ptr<Notifier> notifier_;

  // Shared with submitters, guarded by mu_.
  mutable std::mutex mu_;
  std::condition_variable cv_;
  std::deque<Pending> queue_;
  std::deque<EmbedJob*> embed_jobs_;
  bool stop_ = false;
  uint64_t next_id_ = 1;

  // Ready set, guarded by ready_mu_.
  std::mutex ready_mu_;
  std::vector<std::shared_ptr<Stream>> ready_;

  // Stats, guarded by stats_mu_.
  mutable std::mutex stats_mu_;
  EngineStats stats_;

  // Scheduler thread only.
  std::vector<std::unique_ptr<Seq>> active_;
  std::vector<int32_t> free_slots_;
  std::vector<std::shared_ptr<Stream>> outbox_;
  std::optional<PrefixCache> prefix_;
  uint64_t admit_counter_ = 0;
  bool pushed_ = false;
  size_t max_text_frame_ = 1024;

  std::thread thread_;
};

}  // namespace epigram::detail
