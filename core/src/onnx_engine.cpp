// epigram::OnnxEngine: input validation, the job queue and the micro-batching thread. Backend calls go through
// onnx::BackendLike (onnx_backend.cpp for ONNX Runtime, a fake in core/tests).
#include "epigram/onnx_engine.hpp"

#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <deque>
#include <limits>
#include <mutex>
#include <thread>
#include <utility>

#include "epigram/notifier.hpp"
#include "onnx_backend.hpp"

namespace epigram {

size_t dtype_size(DType d) noexcept {
  switch (d) {
    case DType::F32: return 4;
    case DType::I64: return 8;
    case DType::I32: return 4;
    case DType::Bool: return 1;
  }
  return 0;
}

const char* dtype_name(DType d) noexcept {
  switch (d) {
    case DType::F32: return "float32";
    case DType::I64: return "int64";
    case DType::I32: return "int32";
    case DType::Bool: return "bool";
  }
  return "unknown";
}

Result<std::vector<Tensor>> OnnxJob::result() const {
  if (!finished_.load(std::memory_order_acquire)) return Status(Code::Empty, "job not finished");
  if (!status_.is_ok()) return status_;
  return outputs_;
}

namespace detail {
namespace {

int64_t now_ns() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

std::string dims_str(const std::vector<int64_t>& s) {
  std::string out = "[";
  for (size_t i = 0; i < s.size(); ++i) {
    if (i) out += ", ";
    out += std::to_string(s[i]);
  }
  return out + "]";
}

}  // namespace

// Owns the backend, the queue and the batcher thread. Thread-safety as documented on OnnxEngine.
class OnnxBatcher {
 public:
  OnnxBatcher(std::unique_ptr<onnx::BackendLike> backend, const OnnxConfig& cfg, std::unique_ptr<Notifier> n)
      : backend_(std::move(backend)), cfg_(cfg), notifier_(std::move(n)) {
    thread_ = std::thread([this] { loop(); });
  }

  ~OnnxBatcher() {
    {
      std::lock_guard<std::mutex> lk(mu_);
      stop_ = true;
    }
    cv_.notify_all();
    thread_.join();
    std::deque<std::shared_ptr<OnnxJob>> rest;
    {
      std::lock_guard<std::mutex> lk(mu_);
      rest.swap(queue_);
    }
    for (auto& j : rest) finish(*j, Status(Code::Cancelled, "engine shut down"), {});
  }

  const OnnxInfo& info() const { return backend_->info(); }
  int notify_fd() const noexcept { return notifier_->read_fd(); }

  Result<std::shared_ptr<OnnxJob>> submit(std::vector<Tensor> inputs) {
    int64_t rows = 0;
    Status st = validate(inputs, &rows);
    if (!st.is_ok()) return st;
    std::shared_ptr<OnnxJob> job;
    {
      std::lock_guard<std::mutex> lk(mu_);
      if (queue_.size() >= static_cast<size_t>(cfg_.max_queue)) {
        return Status(Code::Full, "onnx queue is full (" + std::to_string(cfg_.max_queue) + " jobs)");
      }
      job = std::make_shared<OnnxJob>(next_id_++);
      job->inputs_ = std::move(inputs);
      job->rows_ = rows;
      job->submitted_ns_ = now_ns();
      queue_.push_back(job);
    }
    cv_.notify_one();
    return job;
  }

  std::vector<uint64_t> take_ready() {
    notifier_->drain();
    std::vector<uint64_t> out;
    std::lock_guard<std::mutex> lk(ready_mu_);
    out.swap(ready_);
    return out;
  }

  OnnxStats stats() const {
    OnnxStats s{};
    s.runs = runs_.load(std::memory_order_relaxed);
    s.items = items_.load(std::memory_order_relaxed);
    s.mean_batch = s.runs ? static_cast<double>(s.items) / static_cast<double>(s.runs) : 0.0;
    std::lock_guard<std::mutex> lk(mu_);
    s.queued = queue_.size();
    return s;
  }

 private:
  Status validate(const std::vector<Tensor>& inputs, int64_t* rows) const {
    const OnnxInfo& in = backend_->info();
    if (inputs.size() != in.inputs.size()) {
      return Status(Code::Invalid, "model takes " + std::to_string(in.inputs.size()) + " input(s), got " +
                                       std::to_string(inputs.size()));
    }
    int64_t r = -1;
    for (size_t i = 0; i < inputs.size(); ++i) {
      const Tensor& t = inputs[i];
      const TensorSpec& s = in.inputs[i];
      const std::string where = "input '" + s.name + "'";
      if (t.dtype != s.dtype) {
        return Status(Code::Invalid, where + ": dtype " + dtype_name(t.dtype) + ", model expects " +
                                         dtype_name(s.dtype));
      }
      if (t.shape.size() != s.shape.size()) {
        return Status(Code::Invalid, where + ": shape " + dims_str(t.shape) + ", model expects " +
                                         dims_str(s.shape));
      }
      uint64_t count = 1;
      for (size_t d = 0; d < t.shape.size(); ++d) {
        const int64_t v = t.shape[d];
        if (v < (d == 0 ? 1 : 0) || (s.shape[d] != -1 && s.shape[d] != v)) {
          return Status(Code::Invalid, where + ": shape " + dims_str(t.shape) + ", model expects " +
                                           dims_str(s.shape));
        }
        const auto u = static_cast<uint64_t>(v);
        if (u != 0 && count > std::numeric_limits<uint64_t>::max() / u) {
          return Status(Code::Invalid, where + ": shape too large");
        }
        count *= u;
      }
      const uint64_t esz = dtype_size(t.dtype);
      if (count > std::numeric_limits<uint64_t>::max() / esz || count * esz != t.data.size()) {
        return Status(Code::Invalid, where + ": " + std::to_string(t.data.size()) + " bytes, shape " +
                                         dims_str(t.shape) + " needs " + std::to_string(count * esz));
      }
      const int64_t d0 = t.shape.empty() ? 1 : t.shape[0];
      if (in.batchable) {
        if (r != -1 && d0 != r) return Status(Code::Invalid, "inputs disagree on dim 0 (the batch dimension)");
        r = d0;
      }
    }
    *rows = in.batchable ? r : 1;
    return Status::ok();
  }

  // Same shape after dim 0 for every input (dtypes and ranks are equal after validate()).
  static bool compatible(const OnnxJob& a, const OnnxJob& b) {
    for (size_t i = 0; i < a.inputs_.size(); ++i) {
      const auto& x = a.inputs_[i].shape;
      const auto& y = b.inputs_[i].shape;
      if (!std::equal(x.begin() + 1, x.end(), y.begin() + 1, y.end())) return false;
    }
    return true;
  }

  // Requires mu_. Rows queued that could join a batch keyed by the first live job; 0 when none is live.
  int64_t ready_rows() const {
    const OnnxJob* key = nullptr;
    int64_t rows = 0;
    for (const auto& j : queue_) {
      if (j->cancel_.load(std::memory_order_relaxed)) continue;
      if (key == nullptr) key = j.get();
      if (compatible(*key, *j)) rows += j->rows_;
    }
    return rows;
  }

  void loop() {
    const bool batching = backend_->info().batchable && cfg_.max_batch > 1;
    for (;;) {
      std::vector<std::shared_ptr<OnnxJob>> batch;
      std::vector<std::shared_ptr<OnnxJob>> cancelled;
      {
        std::unique_lock<std::mutex> lk(mu_);
        cv_.wait(lk, [&] { return stop_ || !queue_.empty(); });
        if (stop_) return;
        if (batching) {
          // Wait for max_batch rows or until the oldest job has waited max_wait_us.
          const int64_t deadline = queue_.front()->submitted_ns_ + int64_t{cfg_.max_wait_us} * 1000;
          const auto tp = std::chrono::steady_clock::time_point(std::chrono::nanoseconds(deadline));
          while (!stop_ && ready_rows() < cfg_.max_batch && now_ns() < deadline) cv_.wait_until(lk, tp);
          if (stop_) return;
        }
        int64_t rows = 0;
        for (auto it = queue_.begin(); it != queue_.end();) {
          OnnxJob& j = **it;
          if (j.cancel_.load(std::memory_order_relaxed)) {
            cancelled.push_back(std::move(*it));
            it = queue_.erase(it);
            continue;
          }
          const bool take = batch.empty() || (batching && compatible(*batch.front(), j) &&
                                              rows + j.rows_ <= cfg_.max_batch);
          if (take) {
            rows += j.rows_;
            batch.push_back(std::move(*it));
            it = queue_.erase(it);
            if (!batching || rows >= cfg_.max_batch) break;
          } else {
            ++it;
          }
        }
      }
      for (auto& j : cancelled) finish(*j, Status(Code::Cancelled, "cancelled"), {});
      if (!batch.empty()) run(batch);
    }
  }

  void run(std::vector<std::shared_ptr<OnnxJob>>& batch) {
    runs_.fetch_add(1, std::memory_order_relaxed);
    items_.fetch_add(batch.size(), std::memory_order_relaxed);
    if (batch.size() == 1) {
      auto r = backend_->run(batch[0]->inputs_);
      if (r.is_ok()) {
        finish(*batch[0], Status::ok(), std::move(r).value());
      } else {
        finish(*batch[0], r.status(), {});
      }
      return;
    }
    // Concatenate along dim 0.
    int64_t total = 0;
    for (const auto& j : batch) total += j->rows_;
    const size_t n_in = batch[0]->inputs_.size();
    std::vector<Tensor> inputs(n_in);
    for (size_t i = 0; i < n_in; ++i) {
      Tensor& t = inputs[i];
      t.dtype = batch[0]->inputs_[i].dtype;
      t.shape = batch[0]->inputs_[i].shape;
      t.shape[0] = total;
      size_t bytes = 0;
      for (const auto& j : batch) bytes += j->inputs_[i].data.size();
      t.data.reserve(bytes);
      for (const auto& j : batch) t.data.append(j->inputs_[i].data);
    }
    auto r = backend_->run(inputs);
    if (!r.is_ok()) {
      for (auto& j : batch) finish(*j, r.status(), {});
      return;
    }
    std::vector<Tensor>& outs = r.value();
    for (const Tensor& o : outs) {
      if (o.shape.empty() || o.shape[0] != total || o.data.size() % static_cast<size_t>(total) != 0) {
        const Status bad(Code::Backend, "model output dim 0 does not match the batch size " + std::to_string(total));
        for (auto& j : batch) finish(*j, bad, {});
        return;
      }
    }
    // Split along dim 0.
    std::vector<size_t> offset(outs.size(), 0);
    for (auto& j : batch) {
      std::vector<Tensor> mine;
      mine.reserve(outs.size());
      for (size_t k = 0; k < outs.size(); ++k) {
        const size_t row_bytes = outs[k].data.size() / static_cast<size_t>(total);
        const size_t n = row_bytes * static_cast<size_t>(j->rows_);
        Tensor t{outs[k].dtype, outs[k].shape, outs[k].data.substr(offset[k], n)};
        t.shape[0] = j->rows_;
        offset[k] += n;
        mine.push_back(std::move(t));
      }
      finish(*j, Status::ok(), std::move(mine));
    }
  }

  void finish(OnnxJob& j, Status st, std::vector<Tensor> outputs) {
    j.status_ = std::move(st);
    j.outputs_ = std::move(outputs);
    std::vector<Tensor>().swap(j.inputs_);
    j.finished_.store(true, std::memory_order_release);
    {
      std::lock_guard<std::mutex> lk(ready_mu_);
      ready_.push_back(j.id());
    }
    notifier_->notify();
  }

  std::unique_ptr<onnx::BackendLike> backend_;
  const OnnxConfig cfg_;
  std::unique_ptr<Notifier> notifier_;

  mutable std::mutex mu_;  // guards queue_, stop_, next_id_
  std::condition_variable cv_;
  std::deque<std::shared_ptr<OnnxJob>> queue_;
  bool stop_ = false;
  uint64_t next_id_ = 1;

  std::mutex ready_mu_;  // guards ready_
  std::vector<uint64_t> ready_;

  std::atomic<uint64_t> runs_{0}, items_{0};
  std::thread thread_;  // last member: started in the constructor after everything else is initialised
};

}  // namespace detail

namespace {

Status check_config(const OnnxConfig& cfg) {
  if (cfg.max_batch < 1 || cfg.max_queue < 1 || cfg.max_wait_us < 0 || cfg.threads < 0) {
    return Status(Code::Invalid, "onnx config: max_batch and max_queue must be >= 1, max_wait_us and threads >= 0");
  }
  return Status::ok();
}

}  // namespace

Result<std::unique_ptr<OnnxEngine>> OnnxEngine::start(std::unique_ptr<onnx::BackendLike> backend,
                                                      const OnnxConfig& cfg) {
  Status st = check_config(cfg);
  if (!st.is_ok()) return st;
  if (!backend) return Status(Code::Invalid, "no backend");
  auto n = Notifier::create();
  if (!n.is_ok()) return n.status();
  std::unique_ptr<OnnxEngine> e(new OnnxEngine());
  e->batcher_ = std::make_unique<detail::OnnxBatcher>(std::move(backend), cfg, std::move(n).value());
  return e;
}

Result<std::unique_ptr<OnnxEngine>> OnnxEngine::load(const OnnxConfig& cfg) {
  Status st = check_config(cfg);
  if (!st.is_ok()) return st;
  auto b = onnx::load_backend(cfg);
  if (!b.is_ok()) return b.status();
  return start(std::move(b).value(), cfg);
}

OnnxEngine::~OnnxEngine() = default;

const OnnxInfo& OnnxEngine::info() const { return batcher_->info(); }

Result<std::shared_ptr<OnnxJob>> OnnxEngine::submit(std::vector<Tensor> inputs) {
  return batcher_->submit(std::move(inputs));
}

int OnnxEngine::notify_fd() const noexcept { return batcher_->notify_fd(); }

std::vector<uint64_t> OnnxEngine::take_ready() { return batcher_->take_ready(); }

OnnxStats OnnxEngine::stats() const { return batcher_->stats(); }

}  // namespace epigram
