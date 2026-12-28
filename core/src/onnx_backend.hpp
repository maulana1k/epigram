// ONNX Runtime backend: the only code that calls ONNX Runtime. Loads the library with
// dlopen, creates one session, introspects inputs and outputs, and runs one batch at a time.
//
// Thread-safety: Backend::run() is called from one thread at a time (the engine's batcher thread). info() reads
// immutable data.
#pragma once

#include <memory>
#include <vector>

#include "epigram/onnx_engine.hpp"
#include "epigram/result.hpp"

namespace epigram::onnx {

class BackendLike {
 public:
  virtual ~BackendLike() = default;
  virtual const OnnxInfo& info() const = 0;
  // inputs: one tensor per model input in info().inputs order, already validated. Returns one tensor per model
  // output in info().outputs order.
  virtual Result<std::vector<Tensor>> run(const std::vector<Tensor>& inputs) = 0;
};

// NotFound: model or library missing, or OrtGetApiBase not exported; Backend: any ONNX Runtime error.
Result<std::unique_ptr<BackendLike>> load_backend(const OnnxConfig& cfg);

}  // namespace epigram::onnx
