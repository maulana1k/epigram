// Continuous-batching scheduler. One thread per engine:
//   1. admit queued requests into free sequence slots (FIFO),
//   2. build one batch: the last sampled token of every decoding sequence, then prompt chunks of prefilling ones,
//   3. decode once,
//   4. sample, detokenize through Utf8Joiner, check EOG / stop strings / max_tokens, push text into the ring,
//   5. finish sequences (terminal frame, free KV cells and slot),
//   6. signal the notifier when anything was pushed; sleep on a condition variable when idle.
#include "scheduler.hpp"

#include <algorithm>
#include <chrono>
#include <cstdio>

namespace epigram::detail {

namespace {

double ms_between(std::chrono::steady_clock::time_point a, std::chrono::steady_clock::time_point b) {
  return std::chrono::duration<double, std::milli>(b - a).count();
}

// Largest k <= max_len such that cutting text at k keeps whole UTF-8 code points on the left.
size_t utf8_cut(std::string_view text, size_t max_len) {
  if (text.size() <= max_len) return text.size();
  size_t k = max_len;
  while (k > 0 && (static_cast<unsigned char>(text[k]) & 0xC0) == 0x80) --k;
  return k == 0 ? max_len : k;
}

}  // namespace

Scheduler::Scheduler(std::unique_ptr<llm::BackendLike> backend, const Config& cfg, std::unique_ptr<Notifier> notifier)
    : cfg_(cfg), backend_(std::move(backend)), notifier_(std::move(notifier)) {}

Result<std::unique_ptr<Scheduler>> Scheduler::start(std::unique_ptr<llm::BackendLike> backend, const Config& cfg) {
  if (backend == nullptr) return Status(Code::Invalid, "no backend");
  if (cfg.max_seqs < 1 || cfg.n_ctx < 1 || cfg.prefill_chunk < 1 || cfg.prefix_slots < 0 ||
      cfg.prefix_block_tokens < 1) {
    return Status(Code::Invalid, "invalid scheduler configuration");
  }
  auto notifier = Notifier::create();
  if (!notifier.is_ok()) return notifier.status();
  std::unique_ptr<Scheduler> s(new Scheduler(std::move(backend), cfg, std::move(notifier).value()));
  s->free_slots_.reserve(static_cast<size_t>(cfg.max_seqs));
  for (int32_t i = cfg.max_seqs - 1; i >= 0; --i) s->free_slots_.push_back(i);
  // Text frames stay well below the ring's capacity / 2 limit so several fit at once.
  const size_t cap = SpscRing(cfg.ring_bytes).capacity();
  s->max_text_frame_ = std::max<size_t>(64, cap / 8);
  if (cfg.prefix_slots > 0) {
    s->prefix_.emplace(cfg.max_seqs, cfg.prefix_slots, cfg.prefix_block_tokens);
  }
  s->thread_ = std::thread([p = s.get()] { p->run(); });
  return s;
}

Scheduler::~Scheduler() {
  {
    std::lock_guard<std::mutex> lk(mu_);
    stop_ = true;
  }
  cv_.notify_all();
  if (thread_.joinable()) thread_.join();
}

Result<std::shared_ptr<Stream>> Scheduler::submit(std::vector<int32_t> tokens, SamplingParams sampling,
                                                  std::string scope) {
  if (cfg_.embedding) return Status(Code::Invalid, "engine was loaded with embedding = true; use embed()");
  if (tokens.empty()) return Status(Code::Invalid, "prompt is empty");
  if (sampling.max_tokens < 1) return Status(Code::Invalid, "max_tokens must be >= 1");
  if (static_cast<int64_t>(tokens.size()) + sampling.max_tokens > cfg_.n_ctx) {
    return Status(Code::Invalid, "prompt tokens (" + std::to_string(tokens.size()) + ") + max_tokens (" +
                                     std::to_string(sampling.max_tokens) + ") exceed n_ctx (" +
                                     std::to_string(cfg_.n_ctx) + ")");
  }
  std::erase_if(sampling.stop, [](const std::string& s) { return s.empty(); });
  // On the submitting thread (make_sampler is const and thread-safe): an invalid grammar is the caller's error.
  auto sampler = backend_->make_sampler(llm::SamplerParams{sampling.temperature, sampling.top_p, sampling.min_p,
                                                           sampling.repeat_penalty, sampling.top_k, sampling.seed,
                                                           sampling.grammar, sampling.grammar_root});
  if (!sampler.is_ok()) return sampler.status();
  std::shared_ptr<Stream> stream;
  {
    std::lock_guard<std::mutex> lk(mu_);
    if (stop_) return Status(Code::Cancelled, "engine is shutting down");
    if (queue_.size() >= static_cast<size_t>(4 * cfg_.max_seqs)) {
      return Status(Code::Full, "request queue is full");
    }
    stream = std::make_shared<Stream>(next_id_++, cfg_.ring_bytes);
    queue_.push_back(Pending{stream, std::move(tokens), std::move(sampling), std::move(scope), Clock::now(),
                             std::move(sampler).value()});
  }
  cv_.notify_one();
  return stream;
}

Result<std::vector<std::vector<float>>> Scheduler::embed(std::vector<std::vector<int32_t>> inputs) {
  if (!cfg_.embedding) return Status(Code::Invalid, "engine was not loaded with embedding = true");
  if (inputs.empty()) return std::vector<std::vector<float>>{};
  EmbedJob job;
  job.inputs = std::move(inputs);
  auto fut = job.done.get_future();
  {
    std::lock_guard<std::mutex> lk(mu_);
    if (stop_) return Status(Code::Cancelled, "engine is shutting down");
    embed_jobs_.push_back(&job);
  }
  cv_.notify_one();
  return fut.get();
}

std::vector<uint64_t> Scheduler::take_ready() {
  // Contract: drain the notifier first, then consume.
  notifier_->drain();
  std::vector<std::shared_ptr<Stream>> taken;
  {
    std::lock_guard<std::mutex> lk(ready_mu_);
    taken.swap(ready_);
    for (auto& s : taken) s->in_ready_ = false;
  }
  std::vector<uint64_t> ids;
  ids.reserve(taken.size());
  for (auto& s : taken) ids.push_back(s->id());
  return ids;
}

EngineStats Scheduler::stats() const {
  EngineStats st;
  {
    std::lock_guard<std::mutex> lk(stats_mu_);
    st = stats_;
  }
  {
    std::lock_guard<std::mutex> lk(mu_);
    st.queued = static_cast<int32_t>(queue_.size());
  }
  return st;
}

// ------------------------------------------------------------------ scheduler thread

void Scheduler::run() {
  for (;;) {
    std::vector<Pending> admitted;
    std::vector<EmbedJob*> jobs;
    {
      std::unique_lock<std::mutex> lk(mu_);
      auto has_work = [&] { return stop_ || !queue_.empty() || !embed_jobs_.empty() || !active_.empty(); };
      if (outbox_.empty()) {
        cv_.wait(lk, has_work);
      } else if (!has_work()) {
        // Only backpressured frames remain: retry shortly.
        cv_.wait_for(lk, std::chrono::milliseconds(1), has_work);
      }
      if (stop_) break;
      jobs.assign(embed_jobs_.begin(), embed_jobs_.end());
      embed_jobs_.clear();
      while (!queue_.empty() && active_.size() + admitted.size() < static_cast<size_t>(cfg_.max_seqs)) {
        admitted.push_back(std::move(queue_.front()));
        queue_.pop_front();
      }
    }
    for (EmbedJob* j : jobs) run_embed(*j);
    for (auto& p : admitted) admit(std::move(p));
    for (auto& s : active_) {
      if (s->stream->cancel_.load(std::memory_order_relaxed)) finish(*s, Finish::Cancelled);
    }
    std::erase_if(active_, [](const std::unique_ptr<Seq>& s) { return s->done; });
    if (!active_.empty()) step();
    std::erase_if(active_, [](const std::unique_ptr<Seq>& s) { return s->done; });
    flush_outbox();
    {
      std::lock_guard<std::mutex> lk(stats_mu_);
      stats_.active = static_cast<int32_t>(active_.size());
    }
    if (pushed_) {
      pushed_ = false;
      notifier_->notify();
    }
  }
  shutdown_all();
}

void Scheduler::shutdown_all() {
  std::deque<Pending> queued;
  std::deque<EmbedJob*> jobs;
  {
    std::lock_guard<std::mutex> lk(mu_);
    queued.swap(queue_);
    jobs.swap(embed_jobs_);
  }
  for (EmbedJob* j : jobs) j->done.set_value(Status(Code::Cancelled, "engine is shutting down"));
  for (auto& s : active_) {
    if (!s->done) finish(*s, Finish::Cancelled);
  }
  active_.clear();
  for (auto& p : queued) {
    GenResult r;
    r.finish = Finish::Cancelled;
    r.tokens_in = static_cast<int32_t>(p.tokens.size());
    emit_terminal(p.stream, FrameKind::Done, {}, r);
  }
  flush_outbox();
  // Frames that still do not fit are dropped; every stream is finished.
  if (pushed_) notifier_->notify();
}

void Scheduler::admit(Pending p) {
  const auto now = Clock::now();
  if (p.stream->cancel_.load(std::memory_order_relaxed)) {
    GenResult r;
    r.finish = Finish::Cancelled;
    r.tokens_in = static_cast<int32_t>(p.tokens.size());
    r.queue_ms = ms_between(p.t_submit, now);
    r.total_ms = r.queue_ms;
    emit_terminal(p.stream, FrameKind::Done, {}, r);
    return;
  }
  auto s = std::make_unique<Seq>();
  s->slot = free_slots_.back();
  free_slots_.pop_back();
  s->stream = std::move(p.stream);
  s->prompt = std::move(p.tokens);
  s->sampling = std::move(p.sampling);
  s->scope = std::move(p.scope);
  s->sampler = std::move(p.sampler);
  s->t_submit = p.t_submit;
  s->t_admit = now;
  s->admit_order = ++admit_counter_;
  bool hit = false;
  if (prefix_) {
    // Reuse the longest cached prefix, partial last block included (A12): an exact repeat re-decodes only its last
    // prompt token, which it always does so the first sample has fresh logits.
    const PrefixHit h = prefix_->lookup(s->scope, s->prompt);
    const int32_t reuse = std::min(h.tokens, static_cast<int32_t>(s->prompt.size()) - 1);
    if (h.slot_seq >= 0 && reuse > 0) {
      backend_->seq_copy(h.slot_seq, s->slot, 0, reuse);
      s->n_done = reuse;
      s->n_past = reuse;
      s->tokens_cached = reuse;
      hit = true;
    }
  }
  {
    std::lock_guard<std::mutex> lk(stats_mu_);
    stats_.prompt_tokens += s->prompt.size();
    if (prefix_) {
      if (hit) {
        ++stats_.prefix_hits;
        stats_.prefix_tokens_reused += static_cast<uint64_t>(s->tokens_cached);
      } else {
        ++stats_.prefix_misses;
      }
    }
  }
  active_.push_back(std::move(s));
}

bool Scheduler::build_batch(std::vector<llm::BatchItem>& items, bool decode_only) {
  items.clear();
  int32_t budget = backend_->max_batch_tokens();
  for (auto& sp : active_) {
    Seq& s = *sp;
    s.in_batch = false;
    s.batch_index = -1;
    s.chunk = 0;
  }
  // Decoding sequences first: each contributes its last sampled token.
  for (auto& sp : active_) {
    Seq& s = *sp;
    if (s.done || s.n_done < static_cast<int32_t>(s.prompt.size()) || budget <= 0) continue;
    s.batch_index = static_cast<int>(items.size());
    s.in_batch = true;
    items.push_back({s.slot, s.n_past, s.last_token, true});
    --budget;
  }
  if (!decode_only) {
    for (auto& sp : active_) {
      Seq& s = *sp;
      const auto n_prompt = static_cast<int32_t>(s.prompt.size());
      if (s.done || s.n_done >= n_prompt || budget <= 0) continue;
      const int32_t chunk = std::min({cfg_.prefill_chunk, n_prompt - s.n_done, budget});
      for (int32_t i = 0; i < chunk; ++i) {
        const int32_t k = s.n_done + i;
        const bool last = k == n_prompt - 1;
        if (last) s.batch_index = static_cast<int>(items.size());
        items.push_back({s.slot, k, s.prompt[static_cast<size_t>(k)], last});
      }
      s.chunk = chunk;
      s.in_batch = true;
      budget -= chunk;
    }
  }
  return !items.empty();
}

void Scheduler::step() {
  std::vector<llm::BatchItem> items;
  bool decode_only = false;
  const auto t0 = Clock::now();
  for (;;) {
    if (!build_batch(items, decode_only)) return;
    const Status st = backend_->decode(items);
    if (st.is_ok()) break;
    if (st.code() == Code::Full) {
      // KV cache exhausted: drop cached prefixes one at a time, the least recently used first, then let prefilling
      // sequences wait for decoding ones to finish, then fail the most recently admitted sequence in the batch.
      if (evict_prefix_slot()) continue;
      const bool has_prefill = std::any_of(active_.begin(), active_.end(), [](const std::unique_ptr<Seq>& s) {
        return s->in_batch && s->chunk > 0;
      });
      const bool has_decode = std::any_of(active_.begin(), active_.end(), [](const std::unique_ptr<Seq>& s) {
        return s->in_batch && s->chunk == 0;
      });
      if (!decode_only && has_prefill && has_decode) {
        decode_only = true;
        continue;
      }
      decode_only = false;
      Seq* newest = nullptr;
      for (auto& sp : active_) {
        if (sp->in_batch && (newest == nullptr || sp->admit_order > newest->admit_order)) newest = sp.get();
      }
      if (newest == nullptr) return;
      finish(*newest, Finish::Error, "KV cache is full (n_ctx too small for the concurrent requests)");
      continue;
    }
    // Other backend failure: fail every sequence in the batch and keep running.
    for (auto& sp : active_) {
      if (sp->in_batch && !sp->done) finish(*sp, Finish::Error, "decode failed: " + st.message());
    }
    return;
  }
  int32_t sampled = 0;
  for (auto& sp : active_) {
    Seq& s = *sp;
    if (!s.in_batch || s.done) continue;
    if (s.chunk > 0) {
      s.n_done += s.chunk;
      s.n_past += s.chunk;
    } else {
      s.n_past += 1;
    }
    if (s.batch_index < 0) continue;  // mid-prompt chunk, no logits yet
    auto tok = backend_->sample(*s.sampler, s.batch_index);
    if (!tok.is_ok()) {
      finish(s, Finish::Error, "sampling failed: " + tok.status().message());
      continue;
    }
    ++sampled;
    on_token(s, tok.value());
  }
  const double secs = std::chrono::duration<double>(Clock::now() - t0).count();
  std::lock_guard<std::mutex> lk(stats_mu_);
  stats_.tokens_generated += static_cast<uint64_t>(sampled);
  if (sampled > 0 && secs > 0) {
    const double rate = sampled / secs;
    stats_.decode_tok_s_ewma =
        stats_.decode_tok_s_ewma == 0 ? rate : 0.9 * stats_.decode_tok_s_ewma + 0.1 * rate;
  }
}

void Scheduler::on_token(Seq& s, int32_t token) {
  if (!s.have_first) {
    s.have_first = true;
    s.t_first = Clock::now();
  }
  if (backend_->is_eog(token)) {
    finish(s, Finish::Stop);
    return;
  }
  ++s.tokens_out;
  on_text(s, s.joiner.push(backend_->token_piece(token)));
  if (s.done) return;  // stop string
  if (s.tokens_out >= s.sampling.max_tokens) {
    finish(s, Finish::Length);
    return;
  }
  s.last_token = token;
}

void Scheduler::on_text(Seq& s, const std::string& text) {
  if (text.empty()) return;
  const auto& stops = s.sampling.stop;
  if (stops.empty()) {
    emit_text(s.stream, text);
    return;
  }
  std::string window = std::move(s.held);
  s.held.clear();
  window += text;
  // Earliest complete stop string: emit what precedes it and finish.
  size_t best = std::string::npos;
  for (const auto& stop : stops) {
    const size_t pos = window.find(stop);
    if (pos < best) best = pos;
  }
  if (best != std::string::npos) {
    emit_text(s.stream, std::string_view(window).substr(0, best));
    finish(s, Finish::Stop);
    return;
  }
  // Hold back the longest suffix that is a prefix of some stop string.
  size_t hold = 0;
  for (const auto& stop : stops) {
    const size_t max_k = std::min(stop.size() - 1, window.size());
    for (size_t k = max_k; k > hold; --k) {
      if (window.compare(window.size() - k, k, stop, 0, k) == 0) {
        hold = k;
        break;
      }
    }
  }
  emit_text(s.stream, std::string_view(window).substr(0, window.size() - hold));
  s.held = window.substr(window.size() - hold);
}

void Scheduler::finish(Seq& s, Finish f, std::string error) {
  if (s.done) return;
  if (f == Finish::Stop || f == Finish::Length) {
    // Flush the UTF-8 tail and any withheld text.
    on_text(s, s.joiner.finish());
    if (s.done) return;  // a stop string completed in the flushed tail; finish already ran
    if (!s.held.empty()) {
      emit_text(s.stream, s.held);
      s.held.clear();
    }
  }
  s.done = true;
  const auto now = Clock::now();
  GenResult r;
  r.finish = f;
  r.tokens_in = static_cast<int32_t>(s.prompt.size());
  r.tokens_out = s.tokens_out;
  r.tokens_cached = s.tokens_cached;
  r.queue_ms = ms_between(s.t_submit, s.t_admit);
  r.ttft_ms = s.have_first ? ms_between(s.t_submit, s.t_first) : 0.0;
  r.total_ms = ms_between(s.t_submit, now);
  r.error = std::move(error);
  if (f == Finish::Error) {
    std::string msg = r.error;
    emit_terminal(s.stream, FrameKind::Error, std::move(msg), std::move(r));
  } else {
    emit_terminal(s.stream, FrameKind::Done, {}, std::move(r));
  }
  on_release(s, f);
  backend_->seq_remove(s.slot, 0, -1);
  free_slots_.push_back(s.slot);
  s.sampler.reset();
}

void Scheduler::run_embed(EmbedJob& job) {
  std::vector<std::vector<float>> out(job.inputs.size());
  const int32_t max_batch = backend_->max_batch_tokens();
  const auto max_seqs = static_cast<size_t>(cfg_.max_seqs);
  for (const auto& in : job.inputs) {
    if (in.empty()) {
      job.done.set_value(Status(Code::Invalid, "empty input text"));
      return;
    }
    if (in.size() > static_cast<size_t>(max_batch) || static_cast<int64_t>(in.size()) > cfg_.n_ctx) {
      job.done.set_value(Status(Code::Invalid, "input text longer than the engine's batch size"));
      return;
    }
  }
  size_t i = 0;
  std::vector<llm::BatchItem> items;
  while (i < job.inputs.size()) {
    items.clear();
    size_t first = i;
    int32_t used = 0;
    while (i < job.inputs.size() && i - first < max_seqs &&
           used + static_cast<int32_t>(job.inputs[i].size()) <= max_batch) {
      const auto seq = static_cast<int32_t>(i - first);
      const auto& toks = job.inputs[i];
      for (size_t k = 0; k < toks.size(); ++k) items.push_back({seq, static_cast<int32_t>(k), toks[k], true});
      used += static_cast<int32_t>(toks.size());
      ++i;
    }
    const Status st = backend_->decode(items);
    for (size_t k = first; k < i; ++k) {
      const auto seq = static_cast<int32_t>(k - first);
      if (st.is_ok()) {
        auto e = backend_->embedding(seq);
        if (!e.is_ok()) {
          for (size_t m = first; m < i; ++m) backend_->seq_remove(static_cast<int32_t>(m - first), 0, -1);
          job.done.set_value(e.status());
          return;
        }
        out[k] = std::move(e).value();
      }
      backend_->seq_remove(seq, 0, -1);
    }
    if (!st.is_ok()) {
      job.done.set_value(Status(Code::Backend, "embedding decode failed: " + st.message()));
      return;
    }
  }
  job.done.set_value(std::move(out));
}

// ------------------------------------------------------------------ frames, backpressure, readiness

void Scheduler::emit_text(const std::shared_ptr<Stream>& sp, std::string_view text) {
  while (!text.empty()) {
    const size_t n = utf8_cut(text, max_text_frame_);
    enqueue_frame(sp, FrameKind::Text, std::string(text.substr(0, n)));
    text.remove_prefix(n);
  }
}

void Scheduler::emit_terminal(const std::shared_ptr<Stream>& sp, FrameKind kind, std::string payload,
                              GenResult result) {
  if (kind == FrameKind::Done) payload = gen_result_json(result);
  sp->result_ = std::move(result);
  sp->finished_.store(true, std::memory_order_release);
  enqueue_frame(sp, kind, std::move(payload));
}

void Scheduler::enqueue_frame(const std::shared_ptr<Stream>& sp, FrameKind kind, std::string payload) {
  Stream& st = *sp;
  if (st.overflow_.empty() && st.ring_.try_push(kind, payload)) {
    mark_ready(sp);
    return;
  }
  // Ring full: keep the frame (coalescing text) and retry on the next iteration. Other streams are unaffected.
  if (kind == FrameKind::Text && !st.overflow_.empty() && st.overflow_.back().kind == FrameKind::Text &&
      st.overflow_.back().payload.size() + payload.size() <= max_text_frame_) {
    st.overflow_.back().payload += payload;
  } else {
    st.overflow_.push_back(Frame{kind, std::move(payload)});
  }
  if (!st.in_outbox_) {
    st.in_outbox_ = true;
    outbox_.push_back(sp);
  }
}

bool Scheduler::flush(const std::shared_ptr<Stream>& sp) {
  Stream& st = *sp;
  bool any = false;
  while (!st.overflow_.empty()) {
    const Frame& f = st.overflow_.front();
    if (!st.ring_.try_push(f.kind, f.payload)) break;
    st.overflow_.pop_front();
    any = true;
  }
  if (any) mark_ready(sp);
  return any;
}

void Scheduler::flush_outbox() {
  for (auto& sp : outbox_) flush(sp);
  std::erase_if(outbox_, [](const std::shared_ptr<Stream>& sp) {
    if (!sp->overflow_.empty()) return false;
    sp->in_outbox_ = false;
    return true;
  });
}

void Scheduler::mark_ready(const std::shared_ptr<Stream>& sp) {
  pushed_ = true;
  std::lock_guard<std::mutex> lk(ready_mu_);
  if (!sp->in_ready_) {
    sp->in_ready_ = true;
    ready_.push_back(sp);
  }
}

// ------------------------------------------------------------------ prefix cache hooks

void Scheduler::on_release(Seq& s, Finish f) {
  // Offer only prompts whose KV cells are complete and trustworthy (not after a failed decode).
  if (!prefix_ || f == Finish::Error || s.n_done < static_cast<int32_t>(s.prompt.size())) return;
  int32_t n = 0;
  const auto slot = prefix_->offer(s.scope, s.prompt, &n);
  if (!slot || n <= 0) return;
  // Clear the slot first (it may share cells with this sequence; those stay tagged with s.slot), then copy.
  backend_->seq_remove(*slot, 0, -1);
  backend_->seq_copy(s.slot, *slot, 0, n);
}

bool Scheduler::evict_prefix_slot() {
  if (!prefix_) return false;
  const auto slot = prefix_->evict_lru();
  if (!slot) return false;
  backend_->seq_remove(*slot, 0, -1);
  return true;
}

}  // namespace epigram::detail
