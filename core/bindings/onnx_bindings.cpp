// nanobind bindings for the ONNX engine: epigram._core.OnnxEngine and epigram._core.OnnxJob.
// Non-Ok Status values raise epigram.errors.CoreError with .code set to the C++ Code name.
//
// Tensors cross the boundary as (dtype, shape, data) tuples: dtype "float32", "int64", "int32" or "bool", shape a
// list of ints, data little-endian row-major bytes.
//
// Threading: every function runs on the calling Python thread; the batcher thread never calls Python. load(),
// submit() and close() release the GIL. Python must not drain notify_fd() itself: take_ready() drains it.
#include <nanobind/nanobind.h>
#include <nanobind/stl/shared_ptr.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/tuple.h>
#include <nanobind/stl/vector.h>

#include <cstdint>
#include <memory>
#include <string>
#include <tuple>
#include <utility>
#include <vector>

#include "epigram/onnx_engine.hpp"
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

epigram::DType parse_dtype(const std::string& s) {
  if (s == "float32") return epigram::DType::F32;
  if (s == "int64") return epigram::DType::I64;
  if (s == "int32") return epigram::DType::I32;
  if (s == "bool") return epigram::DType::Bool;
  raise_status(epigram::Status(epigram::Code::Invalid, "unsupported dtype '" + s + "'; supported: float32, int64, int32, bool"));
}

nb::list tensors_out(const std::vector<epigram::Tensor>& ts) {
  nb::list out;
  for (const auto& t : ts) {
    nb::list shape;
    for (int64_t d : t.shape) shape.append(d);
    out.append(nb::make_tuple(epigram::dtype_name(t.dtype), shape, nb::bytes(t.data.data(), t.data.size())));
  }
  return out;
}

nb::list specs_out(const std::vector<epigram::TensorSpec>& specs) {
  nb::list out;
  for (const auto& s : specs) {
    nb::dict d;
    d["name"] = s.name;
    d["dtype"] = epigram::dtype_name(s.dtype);
    nb::list shape;
    for (int64_t x : s.shape) shape.append(x);
    d["shape"] = shape;
    out.append(d);
  }
  return out;
}

// Owns the engine; same close() pattern as PyEngine in engine_bindings.cpp.
class PyOnnxEngine {
 public:
  explicit PyOnnxEngine(std::unique_ptr<epigram::OnnxEngine> e) : engine_(std::move(e)) {}
  ~PyOnnxEngine() { engine_.reset(); }

  std::shared_ptr<epigram::OnnxEngine> get() const {
    if (!engine_) raise_status(epigram::Status(epigram::Code::Invalid, "onnx engine is closed"));
    return engine_;
  }

  void close() {
    std::shared_ptr<epigram::OnnxEngine> e = std::move(engine_);
    engine_.reset();
    nb::gil_scoped_release release;
    e.reset();
  }

  bool closed() const { return engine_ == nullptr; }

 private:
  std::shared_ptr<epigram::OnnxEngine> engine_;
};

using PyTensor = std::tuple<std::string, std::vector<int64_t>, nb::bytes>;

}  // namespace

void epigram_bind_onnx(nb::module_& m) {
  nb::class_<epigram::OnnxJob>(m, "OnnxJob")
      .def_prop_ro("id", &epigram::OnnxJob::id)
      .def_prop_ro("finished", &epigram::OnnxJob::finished)
      .def("cancel", &epigram::OnnxJob::cancel, "Idempotent. A queued job finishes with CoreError code Cancelled.")
      .def(
          "result",
          [](const epigram::OnnxJob& j) {
            auto r = j.result();
            if (!r.is_ok()) raise_status(r.status());
            return tensors_out(r.value());
          },
          "Outputs as [(dtype, shape, data)] in model output order; raises CoreError (Empty before finished).");

  nb::class_<PyOnnxEngine>(m, "OnnxEngine")
      .def_static(
          "load",
          [](const std::string& model_path, const std::string& library_path, int32_t threads, int32_t max_batch,
             int32_t max_wait_us, int32_t max_queue) {
            epigram::OnnxConfig c;
            c.model_path = model_path;
            c.library_path = library_path;
            c.threads = threads;
            c.max_batch = max_batch;
            c.max_wait_us = max_wait_us;
            c.max_queue = max_queue;
            epigram::Result<std::unique_ptr<epigram::OnnxEngine>> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = epigram::OnnxEngine::load(c);
            }
            if (!r.is_ok()) raise_status(r.status());
            return new PyOnnxEngine(std::move(r).value());
          },
          nb::arg("model_path"), nb::kw_only(), nb::arg("library_path"), nb::arg("threads") = 0,
          nb::arg("max_batch") = 32, nb::arg("max_wait_us") = 2000, nb::arg("max_queue") = 1024,
          nb::rv_policy::take_ownership)
      .def("close", &PyOnnxEngine::close, "Fails queued jobs with Cancelled and stops the batcher (GIL released).")
      .def_prop_ro("closed", &PyOnnxEngine::closed)
      .def("info",
           [](const PyOnnxEngine& pe) {
             auto e = pe.get();
             const epigram::OnnxInfo& i = e->info();
             nb::dict d;
             d["inputs"] = specs_out(i.inputs);
             d["outputs"] = specs_out(i.outputs);
             d["batchable"] = i.batchable;
             return d;
           })
      .def(
          "submit",
          [](const PyOnnxEngine& pe, const std::vector<PyTensor>& inputs) {
            auto e = pe.get();
            std::vector<epigram::Tensor> ts;
            ts.reserve(inputs.size());
            for (const auto& [dtype, shape, data] : inputs) {
              ts.push_back(epigram::Tensor{parse_dtype(dtype), shape,
                                           std::string(static_cast<const char*>(data.data()), data.size())});
            }
            epigram::Result<std::shared_ptr<epigram::OnnxJob>> r = epigram::Status(epigram::Code::Invalid, "unset");
            {
              nb::gil_scoped_release release;
              r = e->submit(std::move(ts));
            }
            if (!r.is_ok()) raise_status(r.status());
            return r.value();
          },
          nb::arg("inputs"), "One item: [(dtype, shape, data)] per model input, in model input order.")
      .def("notify_fd", [](const PyOnnxEngine& pe) { return pe.get()->notify_fd(); })
      .def("take_ready", [](const PyOnnxEngine& pe) { return pe.get()->take_ready(); },
           "Drains the notifier, then returns ids of finished jobs. Do not drain notify_fd() yourself.")
      .def("stats", [](const PyOnnxEngine& pe) {
        const epigram::OnnxStats s = pe.get()->stats();
        nb::dict d;
        d["runs"] = s.runs;
        d["items"] = s.items;
        d["mean_batch"] = s.mean_batch;
        d["queued"] = s.queued;
        return d;
      });
}
