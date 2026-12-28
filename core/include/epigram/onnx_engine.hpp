// ONNX Runtime engine: one batcher thread per loaded model doing dynamic
// micro-batching for non-generative models.
//
// ONNX Runtime is loaded at runtime with dlopen from OnnxConfig::library_path. There is no
// link-time dependency; every ONNX Runtime call lives in core/src/onnx_backend.cpp.
//
// Micro-batching: the batcher takes the oldest queued job and waits until max_wait_us have passed since that job was
// submitted, or until max_batch rows are queued, whichever comes first. Jobs whose tensors have the same dtypes and
// the same shape after dim 0 are concatenated along dim 0, run once, and the outputs are split back by each job's
// dim 0 size. A job whose rows alone exceed max_batch runs on its own. Non-batchable models (dim 0 of some input is
// not dynamic) run one job per call and never wait.
//
// Thread-safety:
// - OnnxEngine: every method may be called from any thread. take_ready() and polling notify_fd() belong to one
//   consumer (the event loop thread). The destructor fails every unfinished job with Cancelled and joins the thread.
// - OnnxJob: every method is safe from any thread.
// C++ never calls Python: the batcher stores the result in the job, appends its id to the ready list and signals
// notify_fd().
#pragma once

#include <atomic>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "epigram/result.hpp"

namespace epigram {

namespace detail {
class OnnxBatcher;
}
namespace onnx {
class BackendLike;
}

enum class DType : uint8_t { F32 = 1, I64 = 2, I32 = 3, Bool = 4 };

// Bytes per element: 4, 8, 4, 1; 0 for a value outside the enum.
size_t dtype_size(DType d) noexcept;
// "float32", "int64", "int32", "bool"; "unknown" for a value outside the enum.
const char* dtype_name(DType d) noexcept;

struct TensorSpec {
  std::string name;
  DType dtype;
  std::vector<int64_t> shape;  // -1 = dynamic
};
struct Tensor {
  DType dtype;
  std::vector<int64_t> shape;
  std::string data;  // little-endian bytes, row-major, exactly product(shape) * dtype_size(dtype) bytes
};
struct OnnxConfig {
  std::string model_path, library_path;
  int32_t threads = 0, max_batch = 32, max_wait_us = 2000, max_queue = 1024;
};
struct OnnxInfo {
  std::vector<TensorSpec> inputs, outputs;
  bool batchable;  // dim 0 of every input and output is dynamic
};
struct OnnxStats {
  uint64_t runs, items;  // backend calls, jobs completed by a backend call
  double mean_batch;     // items / runs (0 before the first run)
  uint64_t queued;       // jobs waiting for the batcher
};

// One submitted item. Created by OnnxEngine::submit.
class OnnxJob {
 public:
  explicit OnnxJob(uint64_t id) : id_(id) {}
  OnnxJob(const OnnxJob&) = delete;
  OnnxJob& operator=(const OnnxJob&) = delete;

  uint64_t id() const noexcept { return id_; }
  bool finished() const noexcept { return finished_.load(std::memory_order_acquire); }
  // Valid once finished(): the outputs in OnnxInfo::outputs order, or Cancelled, Invalid or Backend.
  // Before that: Empty.
  Result<std::vector<Tensor>> result() const;
  // Idempotent. A queued job finishes with Cancelled; a job already inside a backend call keeps its result.
  void cancel() noexcept { cancel_.store(true, std::memory_order_relaxed); }

 private:
  friend class detail::OnnxBatcher;

  const uint64_t id_;
  std::atomic<bool> cancel_{false};
  std::atomic<bool> finished_{false};
  // Batcher thread only until finished_ is released; read-only afterwards.
  std::vector<Tensor> inputs_;
  int64_t rows_ = 0;
  int64_t submitted_ns_ = 0;
  Status status_;
  std::vector<Tensor> outputs_;
};

class OnnxEngine {
 public:
  // NotFound: model or library file missing, or the library lacks OrtGetApiBase; Backend: ORT error, library older
  // than API version 32, or a model with an unsupported input or output dtype; Invalid: bad config values.
  static Result<std::unique_ptr<OnnxEngine>> load(const OnnxConfig& cfg);
  ~OnnxEngine();
  OnnxEngine(const OnnxEngine&) = delete;
  OnnxEngine& operator=(const OnnxEngine&) = delete;

  const OnnxInfo& info() const;
  // One item: one tensor per model input, in OnnxInfo::inputs order. Invalid when the count, a dtype, a rank, a fixed
  // dimension or a byte length does not match (dim 0 must be >= 1); Full when max_queue jobs are waiting.
  Result<std::shared_ptr<OnnxJob>> submit(std::vector<Tensor> inputs);
  int notify_fd() const noexcept;
  // Drains the notifier, then returns ids of jobs finished since the last call.
  std::vector<uint64_t> take_ready();
  OnnxStats stats() const;

  // Tests: an engine over any backend (core/tests uses a fake one to drive batching deterministically).
  static Result<std::unique_ptr<OnnxEngine>> start(std::unique_ptr<onnx::BackendLike> backend, const OnnxConfig& cfg);

 private:
  OnnxEngine() = default;
  std::unique_ptr<detail::OnnxBatcher> batcher_;
};

}  // namespace epigram
