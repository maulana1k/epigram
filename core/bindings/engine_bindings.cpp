// nanobind bindings for the local inference engine: epigram._core.Engine and epigram._core.Stream.
// Non-Ok Status values raise epigram.errors.CoreError with .code set to the C++ Code name.
//
// Threading: every function runs on the calling Python thread; C++ engine threads never call Python. Model load,
// embedding batches, tokenization and Engine.close() release the GIL. Python must not drain notify_fd() itself:
// take_ready() drains it, and every stream it returns must be read until read_all() comes back empty.
#include <nanobind/nanobind.h>
#include <nanobind/stl/pair.h>
#include <nanobind/stl/shared_ptr.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/tuple.h>
#include <nanobind/stl/vector.h>

#include <cstdint>
#include <memory>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include "epigram/engine.hpp"
#include "epigram/result.hpp"

namespace nb = nanobind;

namespace {

[[noreturn]] void raise_status(const epigram::Status& st) {
  nb::object cls = nb::module_::import_("epigram.errors").attr("CoreError");
  nb::object exc = cls(nb::str(st.message().c_str(), st.message().size()));
  exc.attr("code") = nb::str(epigram::code_name(st.code()));
  PyErr_SetObject(cls.ptr(), exc.ptr());
  throw nb::python_error();
}

nb::dict result_dict(const epigram::GenResult& r) {
  nb::dict d;
  d["finish"] = epigram::finish_name(r.finish);
  d["tokens_in"] = r.tokens_in;
  d["tokens_out"] = r.tokens_out;
  d["tokens_cached"] = r.tokens_cached;
  d["queue_ms"] = r.queue_ms;
  d["ttft_ms"] = r.ttft_ms;
  d["total_ms"] = r.total_ms;
  d["error"] = r.error;
  return d;
}

epigram::SamplingParams sampling(float temperature, float top_p, int32_t top_k, float min_p, float repeat_penalty,
                                 uint32_t seed, int32_t max_tokens, std::vector<std::string> stop, std::string grammar,
                                 std::string grammar_root) {
  epigram::SamplingParams p;
  p.temperature = temperature;
  p.top_p = top_p;
  p.top_k = top_k;
  p.min_p = min_p;
  p.repeat_penalty = repeat_penalty;
  p.seed = seed;
  p.max_tokens = max_tokens;
  p.stop = std::move(stop);
  p.grammar = std::move(grammar);
  p.grammar_root = std::move(grammar_root);
  return p;
}

std::vector<epigram::ChatMessage> chat_messages(const std::vector<std::pair<std::string, std::string>>& msgs) {
  std::vector<epigram::ChatMessage> out;
  out.reserve(msgs.size());
  for (const auto& [role, content] : msgs) out.push_back({role, content});
  return out;
}

// Owns the engine. close() drops it with the GIL released (~Engine joins the scheduler thread). The GIL serialises
// access to engine_; calls that release the GIL keep their own reference, so close() during such a call only frees
// the engine once that call returns.
class PyEngine {
 public:
  explicit PyEngine(std::unique_ptr<epigram::Engine> e) : engine_(std::move(e)) {}
  ~PyEngine() {
    // Normally close() ran already. Dropping here holds the GIL while the scheduler thread joins, which is safe
    // (engine threads never take the GIL) but blocks other Python threads briefly.
    engine_.reset();
  }

  std::shared_ptr<epigram::Engine> get() const {
    if (!engine_) raise_status(epigram::Status(epigram::Code::Invalid, "engine is closed"));
    return engine_;
  }

  void close() {
    std::shared_ptr<epigram::Engine> e = std::move(engine_);
    engine_.reset();
    nb::gil_scoped_release release;
    e.reset();
  }

  bool closed() const { return engine_ == nullptr; }

 private:
  std::shared_ptr<epigram::Engine> engine_;
};

constexpr uint32_t kRandomSeed = 0xFFFFFFFFu;

}  // namespace

void epigram_bind_engine(nb::module_& m) {
  m.attr("FRAME_TEXT") = static_cast<int>(epigram::FrameKind::Text);
  m.attr("FRAME_DONE") = static_cast<int>(epigram::FrameKind::Done);
  m.attr("FRAME_ERROR") = static_cast<int>(epigram::FrameKind::Error);

  nb::class_<epigram::Stream>(m, "Stream")
      .def_prop_ro("id", &epigram::Stream::id)
      .def(
          "read_all",
          [](epigram::Stream& s) {
            // Single consumer: the ring has one reader. Under the GIL two threads can still interleave here (a
            // finalizer run by an allocation may switch threads), and free-threaded Python has no GIL: a second
            // concurrent reader raises instead of corrupting the ring. Drains every available frame in one call.
            if (!s.begin_read()) throw std::runtime_error("Stream.read_all is already running on another thread");
            struct Done {
              epigram::Stream& s;
              ~Done() { s.end_read(); }
            } done{s};
            nb::list out;
            while (auto f = s.try_read()) {
              out.append(nb::make_tuple(static_cast<int>(f->kind), nb::bytes(f->payload.data(), f->payload.size())));
            }
            return out;
          },
          "Every available frame as (kind, payload bytes); kinds FRAME_TEXT, FRAME_DONE, FRAME_ERROR.")
      .def("cancel", &epigram::Stream::cancel)
      .def_prop_ro("finished", &epigram::Stream::finished)
      .def("result", [](const epigram::Stream& s) { return result_dict(s.result()); });

  nb::class_<PyEngine>(m, "Engine")
      .def_static(
          "load",
          [](const std::string& path, int32_t n_ctx, int32_t max_seqs, int32_t n_threads, int32_t n_gpu_layers,
             bool embedding, bool prefix_cache, int32_t prefix_slots, int32_t prefix_block_tokens,
             size_t ring_bytes) {
            epigram::EngineConfig c;
            c.path = path;
            c.n_ctx = n_ctx;
            c.max_seqs = max_seqs;
            c.n_threads = n_threads;
            c.n_gpu_layers = n_gpu_layers;
            c.embedding = embedding;
            c.prefix_cache = prefix_cache;
            c.prefix_slots = prefix_slots;
            c.prefix_block_tokens = prefix_block_tokens;
            c.ring_bytes = ring_bytes;
            epigram::Result<std::unique_ptr<epigram::Engine>> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = epigram::Engine::load(c);
            }
            if (!r.is_ok()) raise_status(r.status());
            return new PyEngine(std::move(r).value());
          },
          nb::arg("path"), nb::kw_only(), nb::arg("n_ctx") = 4096, nb::arg("max_seqs") = 16,
          nb::arg("n_threads") = 0, nb::arg("n_gpu_layers") = -1, nb::arg("embedding") = false,
          nb::arg("prefix_cache") = true, nb::arg("prefix_slots") = 32, nb::arg("prefix_block_tokens") = 64,
          nb::arg("ring_bytes") = static_cast<size_t>(1 << 16), nb::rv_policy::take_ownership)
      .def("close", &PyEngine::close, "Stops the scheduler and frees the model (GIL released). Idempotent.")
      .def_prop_ro("closed", &PyEngine::closed)
      .def("info",
           [](const PyEngine& pe) {
             const epigram::EngineInfo i = pe.get()->info();
             nb::dict d;
             d["name"] = i.name;
             d["n_ctx_train"] = i.n_ctx_train;
             d["n_vocab"] = i.n_vocab;
             d["n_embd"] = i.n_embd;
             d["embedding"] = i.embedding;
             return d;
           })
      .def(
          "apply_chat_template",
          [](const PyEngine& pe, const std::vector<std::pair<std::string, std::string>>& msgs, bool add_assistant) {
            auto e = pe.get();
            auto r = e->apply_chat_template(chat_messages(msgs), add_assistant);
            if (!r.is_ok()) raise_status(r.status());
            return r.value();
          },
          nb::arg("messages"), nb::arg("add_assistant") = true)
      .def(
          "count_tokens",
          [](const PyEngine& pe, const std::string& text) {
            auto e = pe.get();
            epigram::Result<int32_t> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = e->count_tokens(text);
            }
            if (!r.is_ok()) raise_status(r.status());
            return r.value();
          },
          nb::arg("text"))
      .def(
          "count_chat_tokens",
          [](const PyEngine& pe, const std::vector<std::pair<std::string, std::string>>& msgs) {
            auto e = pe.get();
            const auto cm = chat_messages(msgs);
            epigram::Result<int32_t> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = e->count_chat_tokens(cm);
            }
            if (!r.is_ok()) raise_status(r.status());
            return r.value();
          },
          nb::arg("messages"))
      .def(
          "submit",
          [](const PyEngine& pe, const std::string& prompt, float temperature, float top_p, int32_t top_k,
             float min_p, float repeat_penalty, uint32_t seed, int32_t max_tokens, std::vector<std::string> stop,
             std::string prefix_scope, std::string grammar, std::string grammar_root) {
            auto e = pe.get();
            epigram::GenRequest req{prompt,
                                    sampling(temperature, top_p, top_k, min_p, repeat_penalty, seed, max_tokens,
                                             std::move(stop), std::move(grammar), std::move(grammar_root)),
                                    std::move(prefix_scope)};
            epigram::Result<std::shared_ptr<epigram::Stream>> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = e->submit(std::move(req));
            }
            if (!r.is_ok()) raise_status(r.status());
            return r.value();
          },
          nb::arg("prompt"), nb::kw_only(), nb::arg("temperature") = 0.8f, nb::arg("top_p") = 0.95f,
          nb::arg("top_k") = 40, nb::arg("min_p") = 0.05f, nb::arg("repeat_penalty") = 1.0f,
          nb::arg("seed") = kRandomSeed, nb::arg("max_tokens") = 1024, nb::arg("stop") = std::vector<std::string>{},
          nb::arg("prefix_scope") = "", nb::arg("grammar") = "", nb::arg("grammar_root") = "root")
      .def(
          "submit_chat",
          [](const PyEngine& pe, const std::vector<std::pair<std::string, std::string>>& msgs, float temperature,
             float top_p, int32_t top_k, float min_p, float repeat_penalty, uint32_t seed, int32_t max_tokens,
             std::vector<std::string> stop, std::string prefix_scope, std::string grammar, std::string grammar_root) {
            auto e = pe.get();
            const auto cm = chat_messages(msgs);
            auto sp = sampling(temperature, top_p, top_k, min_p, repeat_penalty, seed, max_tokens, std::move(stop),
                               std::move(grammar), std::move(grammar_root));
            epigram::Result<std::shared_ptr<epigram::Stream>> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = e->submit_chat(cm, std::move(sp), std::move(prefix_scope));
            }
            if (!r.is_ok()) raise_status(r.status());
            return r.value();
          },
          nb::arg("messages"), nb::kw_only(), nb::arg("temperature") = 0.8f, nb::arg("top_p") = 0.95f,
          nb::arg("top_k") = 40, nb::arg("min_p") = 0.05f, nb::arg("repeat_penalty") = 1.0f,
          nb::arg("seed") = kRandomSeed, nb::arg("max_tokens") = 1024, nb::arg("stop") = std::vector<std::string>{},
          nb::arg("prefix_scope") = "", nb::arg("grammar") = "", nb::arg("grammar_root") = "root")
      .def(
          "embed",
          [](const PyEngine& pe, const std::vector<std::string>& texts) {
            auto e = pe.get();
            epigram::Result<std::vector<std::vector<float>>> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = e->embed(texts);
            }
            if (!r.is_ok()) raise_status(r.status());
            return std::move(r).value();
          },
          nb::arg("texts"))
      .def("notify_fd", [](const PyEngine& pe) { return pe.get()->notify_fd(); })
      .def("take_ready", [](const PyEngine& pe) { return pe.get()->take_ready(); },
           "Drains the notifier, then returns ids of streams with new frames. Do not drain notify_fd() yourself.")
      .def("stats", [](const PyEngine& pe) {
        const epigram::EngineStats s = pe.get()->stats();
        nb::dict d;
        d["active"] = s.active;
        d["queued"] = s.queued;
        d["tokens_generated"] = s.tokens_generated;
        d["prompt_tokens"] = s.prompt_tokens;
        d["prefix_hits"] = s.prefix_hits;
        d["prefix_misses"] = s.prefix_misses;
        d["prefix_tokens_reused"] = s.prefix_tokens_reused;
        d["decode_tok_s_ewma"] = s.decode_tok_s_ewma;
        return d;
      });
}
