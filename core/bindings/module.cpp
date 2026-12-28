// nanobind module epigram._core. Non-Ok Status values raise epigram.errors.CoreError with .code set to the
// C++ Code name. Never call into Python from C++ threads: every function here runs on the calling thread.
#include <nanobind/nanobind.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/string_view.h>
#include <nanobind/stl/tuple.h>
#include <nanobind/stl/unique_ptr.h>
#include <nanobind/stl/vector.h>

#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <tuple>
#include <vector>

#include "epigram/evlog.hpp"
#include "epigram/ratelimit.hpp"
#include "epigram/result.hpp"
#include "epigram/tokcount.hpp"
#include "gguf_info.hpp"
#include "llama_backend.hpp"

namespace nb = nanobind;

void epigram_bind_engine(nb::module_& m);  // engine_bindings.cpp
void epigram_bind_pii(nb::module_& m);     // pii_bindings.cpp
void epigram_bind_onnx(nb::module_& m);    // onnx_bindings.cpp
void epigram_bind_egress(nb::module_& m);  // egress_bindings.cpp

namespace {

// Raises epigram.errors.CoreError(message) with .code = code_name(status.code()). Requires the GIL.
[[noreturn]] void raise_status(const epigram::Status& st) {
  nb::object cls = nb::module_::import_("epigram.errors").attr("CoreError");
  nb::object exc = cls(nb::str(st.message().c_str(), st.message().size()));
  exc.attr("code") = nb::str(epigram::code_name(st.code()));
  PyErr_SetObject(cls.ptr(), exc.ptr());
  throw nb::python_error();
}

void check(const epigram::Status& st) {
  if (!st.is_ok()) raise_status(st);
}

using PyRecord = std::tuple<int, std::string, uint64_t, uint64_t>;  // (type, json, segment, offset)

// Iterable wrapper around EventLogReader. Records are fetched in batches with the GIL released.
// Thread-safety: mu_ serialises iteration from several Python threads. After StopIteration, iterating
// again picks up records appended since (the reader tails the newest segment).
class PyEventLogReader {
 public:
  explicit PyEventLogReader(std::unique_ptr<epigram::EventLogReader> r) : reader_(std::move(r)) {}

  PyRecord next() {
    // Take mu_ with the GIL released: a thread holding mu_ releases the GIL while it reads, so waiting for
    // mu_ while holding the GIL could deadlock.
    std::unique_lock<std::mutex> lock(mu_, std::defer_lock);
    {
      nb::gil_scoped_release release;
      lock.lock();
    }
    if (pending_.empty()) {
      if (!deferred_.is_ok()) {
        // An error met after a batch of records is raised once those records have been yielded.
        epigram::Status err = std::move(deferred_);
        deferred_ = epigram::Status();
        raise_status(err);
      }
      epigram::Status err;
      {
        nb::gil_scoped_release release;
        while (pending_.size() < kBatch) {
          auto rec = reader_->next();
          if (!rec.is_ok()) {
            err = rec.status();
            break;
          }
          if (!rec.value().has_value()) break;
          epigram::EvRecord& r = *rec.value();
          pending_.emplace_back(r.type, std::move(r.json), r.segment, r.offset);
        }
      }
      if (!err.is_ok()) {
        if (pending_.empty()) raise_status(err);
        deferred_ = std::move(err);
      }
      if (pending_.empty()) throw nb::stop_iteration();
    }
    PyRecord out = std::move(pending_.front());
    pending_.pop_front();
    return out;
  }

 private:
  static constexpr size_t kBatch = 256;
  std::mutex mu_;
  std::unique_ptr<epigram::EventLogReader> reader_;
  std::deque<PyRecord> pending_;
  epigram::Status deferred_;
};

}  // namespace

NB_MODULE(_core, m) {
  m.def("version", [] { return EPIGRAM_VERSION_STRING; });
  m.def("llama_system_info", [] { return epigram::llm::system_info(); });
  epigram_bind_engine(m);
  epigram_bind_pii(m);
  epigram_bind_onnx(m);
  epigram_bind_egress(m);
  // GGUF header fields for memory estimates (`epigram build`). Raises CoreError (NotFound or Invalid).
  m.def(
      "gguf_info",
      [](const std::string& path) {
        epigram::Result<epigram::llm::GgufInfo> r = epigram::Status(epigram::Code::Invalid, "unset");
        {
          nb::gil_scoped_release release;
          r = epigram::llm::gguf_info(path);
        }
        if (!r.is_ok()) raise_status(r.status());
        const epigram::llm::GgufInfo& i = r.value();
        nb::dict d;
        d["n_layer"] = i.n_layer;
        d["n_embd"] = i.n_embd;
        d["n_head"] = i.n_head;
        d["n_head_kv"] = i.n_head_kv;
        d["n_embd_head_k"] = i.n_embd_head_k;
        d["file_bytes"] = i.file_bytes;
        return d;
      },
      nb::arg("path"));

  // ------------------------------------------------------------ ratelimit (thread-safe, fast: GIL kept)
  nb::class_<epigram::RateLimiter>(m, "RateLimiter")
      .def(nb::init<size_t>(), nb::arg("shards") = 64)
      .def(
          "take",
          [](epigram::RateLimiter& rl, std::string_view key, double capacity, double refill_per_sec, double cost,
             int64_t now_ns) {
            auto res = rl.take(epigram::key_hash(key), epigram::BucketSpec{capacity, refill_per_sec}, cost, now_ns);
            if (!res.is_ok()) raise_status(res.status());
            const epigram::TakeResult& r = res.value();
            return std::make_tuple(r.allowed, r.retry_after_ns, r.remaining);
          },
          nb::arg("key"), nb::arg("capacity"), nb::arg("refill_per_sec"), nb::arg("cost"), nb::arg("now_ns"))
      .def(
          "adjust",
          [](epigram::RateLimiter& rl, std::string_view key, double capacity, double refill_per_sec, double delta,
             int64_t now_ns) {
            check(rl.adjust(epigram::key_hash(key), epigram::BucketSpec{capacity, refill_per_sec}, delta, now_ns));
          },
          nb::arg("key"), nb::arg("capacity"), nb::arg("refill_per_sec"), nb::arg("delta"), nb::arg("now_ns"))
      .def("sweep", &epigram::RateLimiter::sweep, nb::arg("now_ns"), nb::arg("idle_ns"))
      .def("size", &epigram::RateLimiter::size);

  // ------------------------------------------------------------ tokcount
  m.def("estimate_tokens", &epigram::estimate_tokens, nb::arg("text"), nb::arg("chars_per_token"));

  // ------------------------------------------------------------ evlog
  nb::class_<epigram::EventLog>(m, "EventLog")
      .def_static(
          "open",
          [](const std::string& dir, uint64_t segment_bytes) {
            epigram::Result<std::unique_ptr<epigram::EventLog>> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = epigram::EventLog::open(epigram::EvlogConfig{dir, segment_bytes});
            }
            if (!r.is_ok()) raise_status(r.status());
            return std::move(r).value();
          },
          nb::arg("dir"), nb::arg("segment_bytes"))
      .def(
          "append",
          [](epigram::EventLog& log, uint8_t type, std::string_view json) {
            // GIL released: append can wait on the log mutex while another thread writes, and a rotation syncs the disk.
            // json points into the str's UTF-8 buffer, which stays alive and immutable during the call.
            epigram::Status st;
            {
              nb::gil_scoped_release release;
              st = log.append(type, json);
            }
            check(st);
          },
          nb::arg("type"), nb::arg("json"))
      .def("flush",
           [](epigram::EventLog& log) {
             epigram::Status st;
             {
               nb::gil_scoped_release release;
               st = log.flush();
             }
             check(st);
           })
      .def(
          "delete_segments_before",
          [](epigram::EventLog& log, int64_t unix_ms) {
            epigram::Status st;
            {
              nb::gil_scoped_release release;
              st = log.delete_segments_before(unix_ms);
            }
            check(st);
          },
          nb::arg("unix_ms"));

  // Tenant purge scan: (records [(type, json, segment, offset)], corrupt) of one closed segment file.
  m.def(
      "read_segment",
      [](const std::string& path) {
        epigram::Result<std::vector<epigram::EvRecord>> r = epigram::Status(epigram::Code::Invalid, "unset");
        bool corrupt = false;
        {
          nb::gil_scoped_release release;
          r = epigram::read_segment(path, &corrupt);
        }
        if (!r.is_ok()) raise_status(r.status());
        nb::list out;
        for (epigram::EvRecord& rec : r.value()) {
          out.append(nb::make_tuple(static_cast<int>(rec.type), nb::str(rec.json.data(), rec.json.size()),
                                    rec.segment, rec.offset));
        }
        return nb::make_tuple(out, corrupt);
      },
      nb::arg("path"));

  // Tenant purge: rewrite one closed segment without the records at the given offsets.
  // Only while holding the data directory lock exclusively (epigram.storage.lock). Raises CoreError: Invalid
  // (an offset is not a record start), Corrupt (mid-file corruption, file unchanged), NotFound, Io.
  m.def(
      "rewrite_segment",
      [](const std::string& path, const std::vector<uint64_t>& drop_offsets) {
        epigram::Status st;
        {
          nb::gil_scoped_release release;
          st = epigram::rewrite_segment(path, drop_offsets);
        }
        check(st);
      },
      nb::arg("path"), nb::arg("drop_offsets"));

  nb::class_<PyEventLogReader>(m, "EventLogReader")
      .def_static(
          "open",
          [](const std::string& dir, uint64_t from_segment) {
            epigram::Result<std::unique_ptr<epigram::EventLogReader>> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = epigram::EventLogReader::open(dir, from_segment);
            }
            if (!r.is_ok()) raise_status(r.status());
            return std::make_unique<PyEventLogReader>(std::move(r).value());
          },
          nb::arg("dir"), nb::arg("from_segment") = 0)
      .def("__iter__", [](nb::handle self) { return self; })
      .def("__next__", &PyEventLogReader::next);
}
