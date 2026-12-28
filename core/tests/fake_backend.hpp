// Deterministic BackendLike for scheduler tests without a model.
// Tokens are bytes (tokenize maps each byte to its value); token 0 is end-of-generation. With parse_special, each
// "<|...|>" marker becomes the control token kControl instead of bytes; the chat template uses such markers.
// Generation is a pure function of (previous token, position), see next_token(), so the expected output of any prompt
// can be computed independently. Tokens 250 and 251 render as the two halves of U+1F642 to exercise UTF-8 joining.
// The fake checks the scheduler's use of the KV cache (contiguous positions per sequence, logits requested before
// sampling) and records violations, read by the test after the scheduler thread has joined.
// Grammars: the fake understands only `<root> ::= "<literal>"` (escapes \" and \\). A constrained sequence emits the
// literal's bytes, one per token, replacing each natural token that differs (counted as a resample, as rejection
// sampling would), then EOG. Any other grammar text is Invalid, like an unparsable grammar in llama.cpp.
// Thread-safety: const methods are pure and safe from any thread; the rest is scheduler-thread only.
#pragma once

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#include "llama_backend.hpp"

namespace epigram_test {

// Shared with the test so results survive the scheduler (which owns the backend).
struct FakeReport {
  std::mutex mu;
  std::vector<std::string> violations;  // guarded by mu
  std::atomic<int64_t> copies{0};
  std::atomic<int64_t> full_count{0};
  std::atomic<int64_t> decode_calls{0};
  std::atomic<int64_t> removes{0};    // seq_remove calls on a sequence that held cells
  std::atomic<int64_t> resamples{0};  // constrained tokens where the natural token was not allowed
  std::vector<int32_t> kv_len_at_exit;  // guarded by mu, set when the backend is destroyed
};

class FakeBackend final : public epigram::llm::BackendLike {
 public:
  struct Options {
    int32_t n_seq_max = 8;
    int32_t kv_cells = 1 << 20;   // total cells; decode returns Full beyond this
    int32_t max_batch = 64;
    int32_t eog_mod = 0;          // 0: never emit EOG; otherwise EOG when (prev * 7 + pos) % eog_mod == 0
    int32_t decode_sleep_us = 0;  // simulated compute per decode call
    int32_t fail_every = 0;       // 0: never; otherwise every n-th decode call fails with Code::Backend
    int32_t grammar_fail_at = -1; // -1: never; otherwise a constrained sample() at this output index fails (Backend)
  };

  struct FakeSampler final : Sampler {
    bool constrained = false;
    std::string literal;
    size_t next = 0;
  };

  // Parses `<root> ::= "<literal>"`; nullopt for anything else.
  static std::optional<std::string> parse_grammar(std::string_view g, std::string_view root) {
    auto trim = [](std::string_view v) {
      while (!v.empty() && (v.front() == ' ' || v.front() == '\n')) v.remove_prefix(1);
      while (!v.empty() && (v.back() == ' ' || v.back() == '\n')) v.remove_suffix(1);
      return v;
    };
    g = trim(g);
    if (root.empty() || g.substr(0, root.size()) != root) return std::nullopt;
    g = trim(g.substr(root.size()));
    if (g.substr(0, 3) != "::=") return std::nullopt;
    g = trim(g.substr(3));
    if (g.size() < 2 || g.front() != '"' || g.back() != '"') return std::nullopt;
    std::string out;
    for (size_t i = 1; i + 1 < g.size(); ++i) {
      char c = g[i];
      if (c == '"') return std::nullopt;
      if (c == '\\') {
        if (i + 2 >= g.size() || (g[i + 1] != '"' && g[i + 1] != '\\')) return std::nullopt;
        c = g[++i];
      }
      out.push_back(c);
    }
    return out;
  }

  FakeBackend(Options o, std::shared_ptr<FakeReport> report)
      : opt_(o), report_(std::move(report)), kv_len_(static_cast<size_t>(o.n_seq_max), 0) {}

  static int32_t next_token(int32_t prev, int32_t pos, int32_t eog_mod) {
    if (prev == 250) return 251;
    if (eog_mod > 0 && pos > 0 && (prev * 7 + pos) % eog_mod == 0) return 0;
    if ((prev + pos) % 17 == 0) return 250;
    return 'a' + (prev * 31 + pos) % 26;
  }
  static std::string piece(int32_t token) {
    if (token == 250) return "\xF0\x9F";
    if (token == 251) return "\x99\x82";
    if (token <= 0 || token > 255) return {};
    return std::string(1, static_cast<char>(token));
  }

  epigram::llm::ModelInfo info() const override { return {"fake", 4096, 256, 4, false}; }
  static constexpr int32_t kControl = 300;

  epigram::Result<std::vector<int32_t>> tokenize(std::string_view text, bool, bool parse_special) const override {
    std::vector<int32_t> out;
    out.reserve(text.size());
    for (size_t i = 0; i < text.size(); ++i) {
      if (parse_special && text.substr(i, 2) == "<|") {
        const size_t end = text.find("|>", i + 2);
        if (end != std::string_view::npos) {
          out.push_back(kControl);
          i = end + 1;
          continue;
        }
      }
      const auto b = static_cast<unsigned char>(text[i]);
      if (b != 0) out.push_back(static_cast<int32_t>(b));
    }
    return out;
  }
  std::string token_piece(int32_t token) const override { return piece(token); }
  bool is_eog(int32_t token) const override { return token == 0; }
  epigram::Result<std::string> apply_chat_template(const std::vector<std::pair<std::string, std::string>>& msgs,
                                                   bool add_assistant) const override {
    std::string s;
    for (const auto& [r, c] : msgs) s += "<|" + r + "|>" + c + "<|end|>\n";
    if (add_assistant) s += "<|assistant|>";
    return s;
  }
  int32_t max_batch_tokens() const override { return opt_.max_batch; }

  epigram::Status decode(const std::vector<epigram::llm::BatchItem>& items) override {
    const int64_t call = ++decode_calls_;
    report_->decode_calls.store(call);
    if (opt_.decode_sleep_us > 0) std::this_thread::sleep_for(std::chrono::microseconds(opt_.decode_sleep_us));
    if (items.empty() || items.size() > static_cast<size_t>(opt_.max_batch)) {
      violation("bad batch size " + std::to_string(items.size()));
      return epigram::Status(epigram::Code::Invalid, "bad batch");
    }
    if (opt_.fail_every > 0 && call % opt_.fail_every == 0) {
      return epigram::Status(epigram::Code::Backend, "injected failure");
    }
    int64_t used = 0;
    for (int32_t l : kv_len_) used += l;
    if (used + static_cast<int64_t>(items.size()) > opt_.kv_cells) {
      report_->full_count.fetch_add(1);
      return epigram::Status(epigram::Code::Full, "fake KV full");
    }
    std::vector<int32_t> len = kv_len_;
    for (const auto& it : items) {
      if (it.seq < 0 || it.seq >= opt_.n_seq_max) {
        violation("seq out of range");
        return epigram::Status(epigram::Code::Invalid, "seq");
      }
      if (it.pos != len[static_cast<size_t>(it.seq)]) {
        violation("non-contiguous pos " + std::to_string(it.pos) + " for seq " + std::to_string(it.seq) +
                  " (have " + std::to_string(len[static_cast<size_t>(it.seq)]) + ")");
      }
      len[static_cast<size_t>(it.seq)] = it.pos + 1;
    }
    kv_len_ = std::move(len);
    last_batch_ = items;
    return epigram::Status::ok();
  }
  std::span<const float> logits(int) const override { return {}; }
  void seq_remove(int32_t seq, int32_t p0, int32_t p1) override {
    if (seq < 0 || seq >= opt_.n_seq_max) return violation("seq_remove out of range");
    auto& l = kv_len_[static_cast<size_t>(seq)];
    const int32_t from = p0 < 0 ? 0 : p0;
    if (p1 >= 0 && p1 < l) return violation("seq_remove of a middle range");
    if (from < l) {
      l = from;
      report_->removes.fetch_add(1);
    }
  }
  void seq_copy(int32_t src, int32_t dst, int32_t p0, int32_t p1) override {
    if (src < 0 || src >= opt_.n_seq_max || dst < 0 || dst >= opt_.n_seq_max) {
      return violation("seq_copy out of range");
    }
    report_->copies.fetch_add(1);
    const int32_t have = kv_len_[static_cast<size_t>(src)];
    const int32_t end = p1 < 0 ? have : std::min(p1, have);
    if (p0 > 0 || p1 > have) violation("seq_copy beyond source");
    if (kv_len_[static_cast<size_t>(dst)] != 0) violation("seq_copy into a non-empty sequence");
    kv_len_[static_cast<size_t>(dst)] = end;
  }
  epigram::Result<std::vector<float>> embedding(int32_t) const override {
    return epigram::Status(epigram::Code::Invalid, "fake has no embeddings");
  }
  epigram::Result<std::unique_ptr<Sampler>> make_sampler(const epigram::llm::SamplerParams& p) const override {
    auto s = std::make_unique<FakeSampler>();
    if (!p.grammar.empty()) {
      auto lit = parse_grammar(p.grammar, p.grammar_root);
      if (!lit) return epigram::Status(epigram::Code::Invalid, "grammar does not parse");
      s->constrained = true;
      s->literal = std::move(*lit);
    }
    return std::unique_ptr<Sampler>(std::move(s));
  }
  epigram::Result<int32_t> sample(Sampler& smp, int batch_index) override {
    if (batch_index < 0 || static_cast<size_t>(batch_index) >= last_batch_.size() ||
        !last_batch_[static_cast<size_t>(batch_index)].want_logits) {
      violation("sample without logits at batch index " + std::to_string(batch_index));
      return 'x';
    }
    const auto& it = last_batch_[static_cast<size_t>(batch_index)];
    const int32_t natural = next_token(it.token, it.pos, opt_.eog_mod);
    auto& fs = static_cast<FakeSampler&>(smp);
    if (!fs.constrained) return natural;
    if (opt_.grammar_fail_at >= 0 && fs.next == static_cast<size_t>(opt_.grammar_fail_at)) {
      return epigram::Status(epigram::Code::Backend, "grammar allows no token");
    }
    const int32_t allowed = fs.next < fs.literal.size() ? static_cast<unsigned char>(fs.literal[fs.next]) : 0;
    if (natural != allowed) report_->resamples.fetch_add(1);
    ++fs.next;
    return allowed;
  }

  ~FakeBackend() override {
    // Every sequence's KV cells must have been released (prefix cache slots excepted, checked by the caller).
    std::lock_guard<std::mutex> lk(report_->mu);
    report_->kv_len_at_exit = kv_len_;
  }

 private:
  void violation(std::string what) {
    std::lock_guard<std::mutex> lk(report_->mu);
    if (report_->violations.size() < 20) report_->violations.push_back(std::move(what));
  }

  Options opt_;
  std::shared_ptr<FakeReport> report_;
  std::vector<int32_t> kv_len_;
  std::vector<epigram::llm::BatchItem> last_batch_;
  int64_t decode_calls_ = 0;
};


}  // namespace epigram_test
