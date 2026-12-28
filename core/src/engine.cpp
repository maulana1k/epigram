// epigram::Engine: loads the llama.cpp backend and runs the scheduler (scheduler.cpp) on its own thread.
#include "epigram/engine.hpp"

#include <algorithm>
#include <cstdio>
#include <random>

#include "llama_backend.hpp"
#include "scheduler.hpp"

namespace epigram {

const char* finish_name(Finish f) noexcept {
  switch (f) {
    case Finish::None: return "none";
    case Finish::Stop: return "stop";
    case Finish::Length: return "length";
    case Finish::Cancelled: return "cancelled";
    case Finish::Error: return "error";
  }
  return "none";
}

namespace {

void json_escape(std::string& out, std::string_view s) {
  for (char ch : s) {
    const auto c = static_cast<unsigned char>(ch);
    switch (c) {
      case '"': out += "\\\""; break;
      case '\\': out += "\\\\"; break;
      case '\n': out += "\\n"; break;
      case '\r': out += "\\r"; break;
      case '\t': out += "\\t"; break;
      default:
        if (c < 0x20) {
          char buf[8];
          std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned>(c));
          out += buf;
        } else {
          out.push_back(ch);
        }
    }
  }
}

// A fresh 64-bit value per call for chat sentinels (unguessable, so message content cannot forge one).
uint64_t random_nonce() {
  std::random_device rd;
  return (static_cast<uint64_t>(rd()) << 32) ^ static_cast<uint64_t>(rd());
}

}  // namespace

namespace detail {

std::string chat_sentinel(uint64_t nonce, size_t i) {
  char buf[64];
  std::snprintf(buf, sizeof(buf), "\x1E" "EPIGRAM_%016llx_%zu\x1E", static_cast<unsigned long long>(nonce), i);
  return buf;
}

Result<std::vector<ChatSegment>> split_chat_render(std::string_view rendered, const std::vector<std::string>& sentinels) {
  struct Hit {
    size_t pos;
    size_t len;
    int32_t message;
  };
  std::vector<Hit> hits;
  hits.reserve(sentinels.size());
  for (size_t i = 0; i < sentinels.size(); ++i) {
    const std::string& s = sentinels[i];
    if (s.empty()) return Status(Code::Invalid, "empty chat sentinel");
    const size_t pos = rendered.find(s);
    if (pos == std::string_view::npos || rendered.find(s, pos + 1) != std::string_view::npos) {
      return Status(Code::Invalid, "chat template did not render each message's content exactly once");
    }
    hits.push_back({pos, s.size(), static_cast<int32_t>(i)});
  }
  std::sort(hits.begin(), hits.end(), [](const Hit& a, const Hit& b) { return a.pos < b.pos; });
  std::vector<ChatSegment> out;
  out.reserve(hits.size() * 2 + 1);
  size_t at = 0;
  for (const Hit& h : hits) {
    if (h.pos < at) return Status(Code::Invalid, "overlapping chat sentinels");
    out.push_back({at, h.pos, -1});
    out.push_back({h.pos, h.pos + h.len, h.message});
    at = h.pos + h.len;
  }
  out.push_back({at, rendered.size(), -1});
  return out;
}

Result<std::vector<int32_t>> tokenize_chat(const llm::BackendLike& backend, const std::vector<ChatMessage>& msgs,
                                           bool add_assistant, uint64_t nonce) {
  if (msgs.empty()) return Status(Code::Invalid, "no messages");
  std::vector<std::string> sentinels;
  std::vector<std::pair<std::string, std::string>> m;
  sentinels.reserve(msgs.size());
  m.reserve(msgs.size());
  for (size_t i = 0; i < msgs.size(); ++i) {
    sentinels.push_back(chat_sentinel(nonce, i));
    m.emplace_back(msgs[i].role, sentinels.back());
  }
  auto rendered = backend.apply_chat_template(m, add_assistant);
  if (!rendered.is_ok()) return rendered.status();
  const std::string_view r = rendered.value();
  auto segs = split_chat_render(r, sentinels);
  if (!segs.is_ok()) return segs.status();
  std::vector<int32_t> out;
  bool first = true;
  for (const ChatSegment& seg : segs.value()) {
    Result<std::vector<int32_t>> t = Status(Code::Invalid, "unset");
    if (seg.message < 0) {
      if (!first && seg.end == seg.begin) continue;
      t = backend.tokenize(r.substr(seg.begin, seg.end - seg.begin), first, true);
      first = false;
    } else {
      const std::string& content = msgs[static_cast<size_t>(seg.message)].content;
      if (content.empty()) continue;
      t = backend.tokenize(content, false, false);
    }
    if (!t.is_ok()) return t.status();
    out.insert(out.end(), t.value().begin(), t.value().end());
  }
  return out;
}

void CountedChats::put(const std::vector<ChatMessage>& msgs, std::vector<int32_t> tokens) {
  Entry e{msgs, std::move(tokens)};  // copied outside the lock
  std::lock_guard<std::mutex> lk(mu_);
  if (entries_.size() >= kEntries) entries_.pop_front();
  entries_.push_back(std::move(e));
}

std::optional<std::vector<int32_t>> CountedChats::take(const std::vector<ChatMessage>& msgs) {
  auto same = [&](const Entry& e) {
    return std::equal(e.msgs.begin(), e.msgs.end(), msgs.begin(), msgs.end(),
                      [](const ChatMessage& a, const ChatMessage& b) { return a.role == b.role && a.content == b.content; });
  };
  std::lock_guard<std::mutex> lk(mu_);
  const auto it = std::find_if(entries_.rbegin(), entries_.rend(), same);
  if (it == entries_.rend()) return std::nullopt;
  std::vector<int32_t> tokens = std::move(it->tokens);
  entries_.erase(std::next(it).base());
  return tokens;
}

}  // namespace detail

std::string gen_result_json(const GenResult& r) {
  char buf[256];
  std::snprintf(buf, sizeof(buf),
                "{\"finish\":\"%s\",\"tokens_in\":%d,\"tokens_out\":%d,\"tokens_cached\":%d,"
                "\"queue_ms\":%.3f,\"ttft_ms\":%.3f,\"total_ms\":%.3f,\"error\":\"",
                finish_name(r.finish), r.tokens_in, r.tokens_out, r.tokens_cached, r.queue_ms, r.ttft_ms,
                r.total_ms);
  std::string out(buf);
  json_escape(out, r.error);
  out += "\"}";
  return out;
}

Stream::Stream(uint64_t id, size_t ring_bytes) : id_(id), ring_(ring_bytes) {}

GenResult Stream::result() const {
  if (!finished_.load(std::memory_order_acquire)) return GenResult{};
  return result_;
}

Result<std::unique_ptr<Engine>> Engine::load(const EngineConfig& cfg) {
  if (cfg.n_ctx < 1 || cfg.max_seqs < 1) return Status(Code::Invalid, "n_ctx and max_seqs must be >= 1");
  // Upper bounds first: max_seqs + slots and 4 * max_seqs (the queue limit) are int32 arithmetic.
  if (cfg.max_seqs > kMaxEngineSeqs) {
    return Status(Code::Invalid, "max_seqs must be at most " + std::to_string(kMaxEngineSeqs));
  }
  if (cfg.prefix_cache && (cfg.prefix_slots < 1 || cfg.prefix_block_tokens < 1)) {
    return Status(Code::Invalid, "prefix_slots and prefix_block_tokens must be >= 1 when prefix_cache is on");
  }
  if (cfg.prefix_cache && cfg.prefix_slots > kMaxEngineSeqs) {
    return Status(Code::Invalid, "prefix_slots must be at most " + std::to_string(kMaxEngineSeqs));
  }
  if (cfg.ring_bytes > kMaxRingBytes) return Status(Code::Invalid, "ring_bytes must be at most 64 MiB");
  const int32_t slots = (cfg.prefix_cache && !cfg.embedding) ? cfg.prefix_slots : 0;
  llm::LoadParams lp{cfg.path, cfg.n_ctx, cfg.max_seqs + slots, cfg.n_threads, cfg.n_gpu_layers, cfg.embedding};
  auto backend = llm::Backend::load(lp);
  if (!backend.is_ok()) return backend.status();
  const llm::ModelInfo mi = backend.value()->info();

  detail::Scheduler::Config sc;
  sc.n_ctx = cfg.n_ctx;
  sc.max_seqs = cfg.max_seqs;
  sc.prefix_slots = slots;
  sc.prefix_block_tokens = cfg.prefix_block_tokens;
  sc.ring_bytes = cfg.ring_bytes;
  sc.embedding = cfg.embedding;
  auto sched = detail::Scheduler::start(std::move(backend).value(), sc);
  if (!sched.is_ok()) return sched.status();

  std::unique_ptr<Engine> e(new Engine());
  e->info_ = EngineInfo{mi.name, mi.n_ctx_train, mi.n_vocab, mi.n_embd, cfg.embedding};
  e->sched_ = std::move(sched).value();
  return e;
}

Engine::Engine() : counted_(std::make_unique<detail::CountedChats>()) {}
Engine::~Engine() = default;  // ~Scheduler cancels all streams and joins the thread

EngineInfo Engine::info() const { return info_; }

Result<std::string> Engine::apply_chat_template(const std::vector<ChatMessage>& msgs, bool add_assistant) const {
  std::vector<std::pair<std::string, std::string>> m;
  m.reserve(msgs.size());
  for (const auto& x : msgs) m.emplace_back(x.role, x.content);
  return sched_->backend().apply_chat_template(m, add_assistant);
}

Result<int32_t> Engine::count_tokens(std::string_view text) const {
  auto t = sched_->backend().tokenize(text, true, false);
  if (!t.is_ok()) return t.status();
  return static_cast<int32_t>(t.value().size());
}

Result<int32_t> Engine::count_chat_tokens(const std::vector<ChatMessage>& msgs) const {
  auto t = detail::tokenize_chat(sched_->backend(), msgs, true, random_nonce());
  if (!t.is_ok()) return t.status();
  const auto n = static_cast<int32_t>(t.value().size());
  counted_->put(msgs, std::move(t).value());
  return n;
}

Result<std::shared_ptr<Stream>> Engine::submit(GenRequest req) {
  // Raw prompt (@generate): control-token text in it stays plain text.
  auto toks = sched_->backend().tokenize(req.prompt, true, false);
  if (!toks.is_ok()) return toks.status();
  return sched_->submit(std::move(toks).value(), std::move(req.sampling), std::move(req.prefix_scope));
}

Result<std::shared_ptr<Stream>> Engine::submit_chat(const std::vector<ChatMessage>& msgs, SamplingParams sampling,
                                                    std::string prefix_scope) {
  if (info_.embedding) return Status(Code::Invalid, "engine was loaded with embedding = true");
  auto counted = counted_->take(msgs);
  if (counted) return sched_->submit(std::move(*counted), std::move(sampling), std::move(prefix_scope));
  auto toks = detail::tokenize_chat(sched_->backend(), msgs, true, random_nonce());
  if (!toks.is_ok()) return toks.status();
  return sched_->submit(std::move(toks).value(), std::move(sampling), std::move(prefix_scope));
}

Result<std::vector<std::vector<float>>> Engine::embed(const std::vector<std::string>& texts) {
  if (!info_.embedding) return Status(Code::Invalid, "engine was not loaded with embedding = true");
  std::vector<std::vector<int32_t>> inputs;
  inputs.reserve(texts.size());
  for (const auto& t : texts) {
    auto toks = sched_->backend().tokenize(t, true, false);
    if (!toks.is_ok()) return toks.status();
    inputs.push_back(std::move(toks).value());
  }
  return sched_->embed(std::move(inputs));
}

int Engine::notify_fd() const noexcept { return sched_->notify_fd(); }

std::vector<uint64_t> Engine::take_ready() { return sched_->take_ready(); }

EngineStats Engine::stats() const { return sched_->stats(); }

}  // namespace epigram
