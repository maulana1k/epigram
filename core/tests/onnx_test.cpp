// ONNX engine tests. Batching, queueing, cancel and shutdown run against a fake backend, so they are
// deterministic and need no ONNX Runtime. The onnx_ort_* tests load the real library (EPIGRAM_TEST_ORT_LIBRARY, or the
// onnxruntime wheel found by CMake) and the fixture models in tests/fixtures/onnx; without a library they print SKIP.
#include <poll.h>

#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "check.hpp"
#include "epigram/onnx_engine.hpp"
#include "onnx_backend.hpp"

using epigram::Code;
using epigram::DType;
using epigram::OnnxConfig;
using epigram::OnnxEngine;
using epigram::OnnxJob;
using epigram::Tensor;

namespace {

Tensor f32(std::vector<int64_t> shape, const std::vector<float>& v) {
  Tensor t{DType::F32, std::move(shape), {}};
  t.data.assign(reinterpret_cast<const char*>(v.data()), v.size() * sizeof(float));
  return t;
}

std::vector<float> floats(const Tensor& t) {
  std::vector<float> v(t.data.size() / sizeof(float));
  std::memcpy(v.data(), t.data.data(), v.size() * sizeof(float));
  return v;
}

bool wait_finished(const std::shared_ptr<OnnxJob>& j, int ms = 5000) {
  const auto end = std::chrono::steady_clock::now() + std::chrono::milliseconds(ms);
  while (!j->finished()) {
    if (std::chrono::steady_clock::now() > end) return false;
    std::this_thread::sleep_for(std::chrono::microseconds(50));
  }
  return true;
}

// y = 2 * x for one float32 input [N, L] (L fixed at `cols`, or dynamic when cols == -1). Records batch row counts.
// With gated = true every run blocks until open() is called, so tests can build up a queue.
class FakeBackend final : public epigram::onnx::BackendLike {
 public:
  struct Shared {
    std::mutex mu;
    std::condition_variable cv;
    bool open = true;
    bool fail = false;
    int in_run = 0;
    std::vector<int64_t> batches;  // rows per run
  };

  FakeBackend(std::shared_ptr<Shared> s, bool batchable, int64_t cols) : s_(std::move(s)) {
    info_.inputs = {{"x", DType::F32, {batchable ? -1 : 1, cols}}};
    info_.outputs = {{"y", DType::F32, {batchable ? -1 : 1, cols}}};
    info_.batchable = batchable;
  }
  const epigram::OnnxInfo& info() const override { return info_; }
  epigram::Result<std::vector<Tensor>> run(const std::vector<Tensor>& in) override {
    std::unique_lock<std::mutex> lk(s_->mu);
    s_->batches.push_back(in[0].shape[0]);
    ++s_->in_run;
    s_->cv.notify_all();
    s_->cv.wait(lk, [&] { return s_->open; });
    --s_->in_run;
    if (s_->fail) return epigram::Status(Code::Backend, "injected failure");
    std::vector<float> v = floats(in[0]);
    for (float& x : v) x *= 2.0f;
    return std::vector<Tensor>{f32(in[0].shape, v)};
  }

 private:
  std::shared_ptr<Shared> s_;
  epigram::OnnxInfo info_{};
};

std::unique_ptr<OnnxEngine> fake_engine(const std::shared_ptr<FakeBackend::Shared>& s, OnnxConfig cfg,
                                        bool batchable = true, int64_t cols = 2) {
  auto r = OnnxEngine::start(std::make_unique<FakeBackend>(s, batchable, cols), cfg);
  if (!r.is_ok()) return nullptr;
  return std::move(r).value();
}

void close_gate(FakeBackend::Shared& s) {
  std::lock_guard<std::mutex> lk(s.mu);
  s.open = false;
}
void open_gate(FakeBackend::Shared& s) {
  {
    std::lock_guard<std::mutex> lk(s.mu);
    s.open = true;
  }
  s.cv.notify_all();
}
bool wait_in_run(FakeBackend::Shared& s) {
  std::unique_lock<std::mutex> lk(s.mu);
  return s.cv.wait_for(lk, std::chrono::seconds(5), [&] { return s.in_run > 0; });
}
std::vector<int64_t> batches(FakeBackend::Shared& s) {
  std::lock_guard<std::mutex> lk(s.mu);
  return s.batches;
}

// --------------------------------------------------------------------------------- real ONNX Runtime helpers

std::string ort_library() {
  const char* env = std::getenv("EPIGRAM_TEST_ORT_LIBRARY");
  if (env != nullptr && *env != '\0') return env;
  return EPIGRAM_TEST_ORT_LIBRARY_DEFAULT;
}

std::string fixture(const char* name) { return std::string(EPIGRAM_TEST_ONNX_DIR) + "/" + name; }

#define REQUIRE_ORT()                                                                    \
  const std::string lib = ort_library();                                                 \
  if (lib.empty()) {                                                                     \
    std::printf("SKIP %s: no ONNX Runtime library (set EPIGRAM_TEST_ORT_LIBRARY)\n", __func__); \
    return;                                                                              \
  }

// Mirrors make_fixtures.py (and mlp_ref in the Python tests).
std::vector<float> mlp_ref(const std::vector<float>& x) {
  std::vector<float> out;
  for (size_t r = 0; r < x.size() / 4; ++r) {
    float h[8];
    for (int j = 0; j < 8; ++j) {
      float acc = 0;
      for (int i = 0; i < 4; ++i) acc += x[r * 4 + static_cast<size_t>(i)] * static_cast<float>(((i * 7 + j * 3) % 11 - 5) / 10.0);
      acc += static_cast<float>((j % 3 - 1) / 20.0);
      h[j] = acc > 0 ? acc : 0;
    }
    const float b2[3] = {0.25f, -0.5f, 0.125f};
    for (int k = 0; k < 3; ++k) {
      float acc = 0;
      for (int j = 0; j < 8; ++j) acc += h[j] * static_cast<float>(((j * 5 + k * 2) % 9 - 4) / 8.0);
      out.push_back(acc + b2[k]);
    }
  }
  return out;
}

std::vector<float> row(int r) {  // same formula as the spike inputs
  std::vector<float> v(4);
  for (int c = 0; c < 4; ++c) v[static_cast<size_t>(c)] = static_cast<float>(((r * 13 + c * 7) % 17 - 8) / 4.0);
  return v;
}

bool close_to(const std::vector<float>& a, const std::vector<float>& b) {
  if (a.size() != b.size()) return false;
  for (size_t i = 0; i < a.size(); ++i) {
    if (std::fabs(a[i] - b[i]) > 1e-5f) return false;
  }
  return true;
}

}  // namespace

EPIGRAM_TEST(onnx_dtype_helpers) {
  CHECK_EQ(epigram::dtype_size(DType::F32), size_t{4});
  CHECK_EQ(epigram::dtype_size(DType::I64), size_t{8});
  CHECK_EQ(epigram::dtype_size(DType::I32), size_t{4});
  CHECK_EQ(epigram::dtype_size(DType::Bool), size_t{1});
  CHECK_EQ(std::string(epigram::dtype_name(DType::I64)), std::string("int64"));
  CHECK_EQ(std::string(epigram::dtype_name(DType::Bool)), std::string("bool"));
}

EPIGRAM_TEST(onnx_bad_config_invalid) {
  auto s = std::make_shared<FakeBackend::Shared>();
  OnnxConfig c;
  c.max_batch = 0;
  auto r = OnnxEngine::start(std::make_unique<FakeBackend>(s, true, 2), c);
  CHECK(!r.is_ok());
  CHECK(r.status().code() == Code::Invalid);
}

EPIGRAM_TEST(onnx_fake_batches_queued_items) {
  auto s = std::make_shared<FakeBackend::Shared>();
  OnnxConfig c;
  c.max_batch = 8;
  c.max_wait_us = 2'000'000;  // the batch must fill up long before this
  auto e = fake_engine(s, c);
  CHECK(e != nullptr);
  std::vector<std::shared_ptr<OnnxJob>> jobs;
  for (int i = 0; i < 8; ++i) {
    auto r = e->submit({f32({1, 2}, {float(i), float(i) + 0.5f})});
    CHECK(r.is_ok());
    jobs.push_back(r.value());
  }
  for (int i = 0; i < 8; ++i) {
    CHECK(wait_finished(jobs[static_cast<size_t>(i)]));
    auto out = jobs[static_cast<size_t>(i)]->result();
    CHECK(out.is_ok());
    CHECK_EQ(out.value().size(), size_t{1});
    CHECK(out.value()[0].shape == (std::vector<int64_t>{1, 2}));
    CHECK(floats(out.value()[0]) == (std::vector<float>{2.0f * float(i), 2.0f * float(i) + 1.0f}));
  }
  CHECK(batches(*s) == std::vector<int64_t>{8});
  const auto st = e->stats();
  CHECK_EQ(st.runs, uint64_t{1});
  CHECK_EQ(st.items, uint64_t{8});
  CHECK(st.mean_batch == 8.0);
}

EPIGRAM_TEST(onnx_fake_multi_row_jobs_split_back) {
  auto s = std::make_shared<FakeBackend::Shared>();
  OnnxConfig c;
  c.max_batch = 5;
  c.max_wait_us = 2'000'000;
  auto e = fake_engine(s, c);
  CHECK(e != nullptr);
  auto a = e->submit({f32({2, 2}, {1, 2, 3, 4})});
  auto b = e->submit({f32({3, 2}, {5, 6, 7, 8, 9, 10})});
  CHECK(a.is_ok() && b.is_ok());
  CHECK(wait_finished(a.value()) && wait_finished(b.value()));
  CHECK(floats(a.value()->result().value()[0]) == (std::vector<float>{2, 4, 6, 8}));
  CHECK(a.value()->result().value()[0].shape == (std::vector<int64_t>{2, 2}));
  CHECK(floats(b.value()->result().value()[0]) == (std::vector<float>{10, 12, 14, 16, 18, 20}));
  CHECK(batches(*s) == std::vector<int64_t>{5});
}

EPIGRAM_TEST(onnx_fake_max_wait_flushes_partial_batch) {
  auto s = std::make_shared<FakeBackend::Shared>();
  OnnxConfig c;
  c.max_batch = 32;
  c.max_wait_us = 1000;
  auto e = fake_engine(s, c);
  CHECK(e != nullptr);
  const auto t0 = std::chrono::steady_clock::now();
  auto r = e->submit({f32({1, 2}, {1, 1})});
  CHECK(r.is_ok());
  CHECK(wait_finished(r.value()));
  const auto ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
  CHECK(ms < 1000.0);  // flushed by max_wait (1 ms), not stuck waiting for 32 items
  CHECK(batches(*s) == std::vector<int64_t>{1});
}

EPIGRAM_TEST(onnx_fake_validation) {
  auto s = std::make_shared<FakeBackend::Shared>();
  auto e = fake_engine(s, OnnxConfig{});
  CHECK(e != nullptr);
  auto code = [&](std::vector<Tensor> in) {
    auto r = e->submit(std::move(in));
    return r.is_ok() ? Code::Ok : r.status().code();
  };
  CHECK(code({}) == Code::Invalid);                                              // count
  CHECK(code({f32({1, 2}, {1, 2}), f32({1, 2}, {1, 2})}) == Code::Invalid);      // count
  CHECK(code({Tensor{DType::I32, {1, 2}, std::string(8, '\0')}}) == Code::Invalid);  // dtype
  CHECK(code({f32({2}, {1, 2})}) == Code::Invalid);                              // rank
  CHECK(code({f32({1, 3}, {1, 2, 3})}) == Code::Invalid);                        // fixed dim
  CHECK(code({f32({0, 2}, {})}) == Code::Invalid);                               // empty batch
  CHECK(code({Tensor{DType::F32, {1, 2}, std::string(7, '\0')}}) == Code::Invalid);  // byte length
  CHECK(code({f32({1, 2}, {1, 2})}) == Code::Ok);
}

EPIGRAM_TEST(onnx_fake_queue_full) {
  auto s = std::make_shared<FakeBackend::Shared>();
  close_gate(*s);
  OnnxConfig c;
  c.max_batch = 1;
  c.max_queue = 2;
  auto e = fake_engine(s, c);
  CHECK(e != nullptr);
  auto first = e->submit({f32({1, 2}, {1, 2})});
  CHECK(first.is_ok());
  CHECK(wait_in_run(*s));  // the first job left the queue and blocks inside run()
  CHECK(e->submit({f32({1, 2}, {1, 2})}).is_ok());
  CHECK(e->submit({f32({1, 2}, {1, 2})}).is_ok());
  auto full = e->submit({f32({1, 2}, {1, 2})});
  CHECK(!full.is_ok());
  CHECK(full.status().code() == Code::Full);
  CHECK_EQ(e->stats().queued, uint64_t{2});
  open_gate(*s);
  CHECK(wait_finished(first.value()));
}

EPIGRAM_TEST(onnx_fake_cancel_queued_job) {
  auto s = std::make_shared<FakeBackend::Shared>();
  close_gate(*s);
  OnnxConfig c;
  c.max_batch = 1;
  auto e = fake_engine(s, c);
  CHECK(e != nullptr);
  auto first = e->submit({f32({1, 2}, {1, 2})});
  CHECK(wait_in_run(*s));
  auto second = e->submit({f32({1, 2}, {3, 4})});
  CHECK(second.is_ok());
  CHECK(!second.value()->finished());
  CHECK(second.value()->result().status().code() == Code::Empty);
  second.value()->cancel();
  second.value()->cancel();  // idempotent
  open_gate(*s);
  CHECK(wait_finished(second.value()));
  CHECK(second.value()->result().status().code() == Code::Cancelled);
  CHECK(first.value()->result().is_ok());
  CHECK(batches(*s) == std::vector<int64_t>{1});  // the cancelled job never reached the backend
}

EPIGRAM_TEST(onnx_fake_shutdown_cancels_queued) {
  auto s = std::make_shared<FakeBackend::Shared>();
  close_gate(*s);
  OnnxConfig c;
  c.max_batch = 1;
  auto e = fake_engine(s, c);
  CHECK(e != nullptr);
  auto first = e->submit({f32({1, 2}, {1, 2})});
  CHECK(wait_in_run(*s));
  auto queued = e->submit({f32({1, 2}, {1, 2})});
  CHECK(queued.is_ok());
  std::thread opener([&] {
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    open_gate(*s);
  });
  e.reset();  // joins the batcher once the running job returns
  opener.join();
  CHECK(first.value()->finished());
  CHECK(first.value()->result().is_ok());
  CHECK(queued.value()->finished());
  CHECK(queued.value()->result().status().code() == Code::Cancelled);
}

EPIGRAM_TEST(onnx_fake_incompatible_shapes_not_merged) {
  auto s = std::make_shared<FakeBackend::Shared>();
  close_gate(*s);
  OnnxConfig c;
  c.max_batch = 8;
  c.max_wait_us = 0;
  auto e = fake_engine(s, c, true, -1);  // [N, L] with L dynamic
  CHECK(e != nullptr);
  auto block = e->submit({f32({1, 1}, {0})});
  CHECK(wait_in_run(*s));
  auto a = e->submit({f32({1, 2}, {1, 2})});
  auto b = e->submit({f32({1, 3}, {1, 2, 3})});
  auto a2 = e->submit({f32({1, 2}, {3, 4})});
  CHECK(a.is_ok() && b.is_ok() && a2.is_ok());
  open_gate(*s);
  CHECK(wait_finished(a.value()) && wait_finished(b.value()) && wait_finished(a2.value()));
  CHECK(batches(*s) == (std::vector<int64_t>{1, 2, 1}));  // a + a2 together (L = 2), then b alone (L = 3)
  CHECK(floats(a2.value()->result().value()[0]) == (std::vector<float>{6, 8}));
  CHECK(floats(b.value()->result().value()[0]) == (std::vector<float>{2, 4, 6}));
}

EPIGRAM_TEST(onnx_fake_backend_error_fails_whole_batch) {
  auto s = std::make_shared<FakeBackend::Shared>();
  s->fail = true;
  OnnxConfig c;
  c.max_batch = 4;
  c.max_wait_us = 2'000'000;
  auto e = fake_engine(s, c);
  CHECK(e != nullptr);
  std::vector<std::shared_ptr<OnnxJob>> jobs;
  for (int i = 0; i < 4; ++i) jobs.push_back(e->submit({f32({1, 2}, {1, 2})}).value());
  for (auto& j : jobs) {
    CHECK(wait_finished(j));
    CHECK(j->result().status().code() == Code::Backend);
  }
}

EPIGRAM_TEST(onnx_fake_non_batchable_one_per_call) {
  auto s = std::make_shared<FakeBackend::Shared>();
  close_gate(*s);
  OnnxConfig c;
  c.max_batch = 8;
  c.max_wait_us = 2'000'000;  // never waited on for a non-batchable model
  auto e = fake_engine(s, c, false, 2);
  CHECK(e != nullptr);
  CHECK(!e->info().batchable);
  std::vector<std::shared_ptr<OnnxJob>> jobs;
  for (int i = 0; i < 3; ++i) jobs.push_back(e->submit({f32({1, 2}, {1, 2})}).value());
  CHECK(e->submit({f32({2, 2}, {1, 2, 3, 4})}).status().code() == Code::Invalid);  // dim 0 fixed at 1
  open_gate(*s);
  for (auto& j : jobs) CHECK(wait_finished(j));
  CHECK(batches(*s) == (std::vector<int64_t>{1, 1, 1}));
  CHECK_EQ(e->stats().runs, uint64_t{3});
}

EPIGRAM_TEST(onnx_fake_concurrent_submitters_and_notify) {
  auto s = std::make_shared<FakeBackend::Shared>();
  OnnxConfig c;
  c.max_batch = 16;
  c.max_wait_us = 200;
  auto e = fake_engine(s, c);
  CHECK(e != nullptr);
  constexpr int kThreads = 4;
  constexpr int kEach = 250;
  std::atomic<int> done_ids{0};
  std::atomic<bool> stop{false};
  std::thread consumer([&] {
    pollfd p{e->notify_fd(), POLLIN, 0};
    while (!stop.load()) {
      if (::poll(&p, 1, 20) > 0) done_ids += static_cast<int>(e->take_ready().size());
    }
    done_ids += static_cast<int>(e->take_ready().size());
  });
  std::vector<std::thread> producers;
  std::atomic<int> bad{0};
  for (int t = 0; t < kThreads; ++t) {
    producers.emplace_back([&, t] {
      for (int i = 0; i < kEach; ++i) {
        const float v = float(t * 1000 + i);
        auto r = e->submit({f32({1, 2}, {v, -v})});
        if (!r.is_ok() || !wait_finished(r.value())) {
          ++bad;
          continue;
        }
        auto out = r.value()->result();
        if (!out.is_ok() || floats(out.value()[0]) != std::vector<float>{2 * v, -2 * v}) ++bad;
      }
    });
  }
  for (auto& p : producers) p.join();
  const auto end = std::chrono::steady_clock::now() + std::chrono::seconds(5);
  while (done_ids.load() < kThreads * kEach && std::chrono::steady_clock::now() < end) {
    std::this_thread::sleep_for(std::chrono::milliseconds(1));
  }
  stop = true;
  consumer.join();
  CHECK_EQ(bad.load(), 0);
  CHECK_EQ(done_ids.load(), kThreads * kEach);  // every finished job was reported exactly once
  CHECK_EQ(e->stats().items, uint64_t{kThreads * kEach});
}

// ------------------------------------------------------------------------------------ real ONNX Runtime

EPIGRAM_TEST(onnx_ort_missing_files_not_found) {
  OnnxConfig c;
  c.model_path = fixture("tiny_mlp.onnx");
  c.library_path = "/nonexistent/libonnxruntime.dylib";
  auto r = OnnxEngine::load(c);
  CHECK(!r.is_ok());
  CHECK(r.status().code() == Code::NotFound);
  REQUIRE_ORT();
  c.library_path = lib;
  c.model_path = fixture("does_not_exist.onnx");
  r = OnnxEngine::load(c);
  CHECK(!r.is_ok());
  CHECK(r.status().code() == Code::NotFound);
  c.model_path = fixture("tiny_mlp.onnx");
  c.library_path = fixture("tiny_mlp.onnx");  // a file that is not a library
  r = OnnxEngine::load(c);
  CHECK(!r.is_ok());
  CHECK(r.status().code() == Code::Backend);
}

EPIGRAM_TEST(onnx_ort_info) {
  REQUIRE_ORT();
  OnnxConfig c;
  c.library_path = lib;
  c.threads = 1;
  c.model_path = fixture("tiny_mlp.onnx");
  auto r = OnnxEngine::load(c);
  if (!r.is_ok()) std::printf("load: %s\n", r.status().message().c_str());
  CHECK(r.is_ok());
  const auto& i = r.value()->info();
  CHECK_EQ(i.inputs.size(), size_t{1});
  CHECK_EQ(i.inputs[0].name, std::string("x"));
  CHECK(i.inputs[0].dtype == DType::F32);
  CHECK(i.inputs[0].shape == (std::vector<int64_t>{-1, 4}));
  CHECK_EQ(i.outputs[0].name, std::string("y"));
  CHECK(i.outputs[0].shape == (std::vector<int64_t>{-1, 3}));
  CHECK(i.batchable);
  c.model_path = fixture("tiny_mlp_fixed.onnx");
  auto f = OnnxEngine::load(c);
  CHECK(f.is_ok());
  CHECK(!f.value()->info().batchable);
  CHECK(f.value()->info().inputs[0].shape == (std::vector<int64_t>{1, 4}));
}

EPIGRAM_TEST(onnx_ort_batched_matches_reference) {
  REQUIRE_ORT();
  OnnxConfig c;
  c.library_path = lib;
  c.threads = 1;
  c.model_path = fixture("tiny_mlp.onnx");
  c.max_batch = 32;
  c.max_wait_us = 50'000;
  auto e = OnnxEngine::load(c);
  CHECK(e.is_ok());
  std::vector<std::shared_ptr<OnnxJob>> jobs;
  for (int r = 0; r < 32; ++r) jobs.push_back(e.value()->submit({f32({1, 4}, row(r))}).value());
  for (int r = 0; r < 32; ++r) {
    auto& j = jobs[static_cast<size_t>(r)];
    CHECK(wait_finished(j));
    auto out = j->result();
    CHECK(out.is_ok());
    CHECK(out.value()[0].shape == (std::vector<int64_t>{1, 3}));
    CHECK(close_to(floats(out.value()[0]), mlp_ref(row(r))));
  }
  const auto st = e.value()->stats();
  CHECK_EQ(st.items, uint64_t{32});
  CHECK(st.mean_batch > 1.0);
}

EPIGRAM_TEST(onnx_ort_fixed_model_one_per_call) {
  REQUIRE_ORT();
  OnnxConfig c;
  c.library_path = lib;
  c.threads = 1;
  c.model_path = fixture("tiny_mlp_fixed.onnx");
  auto e = OnnxEngine::load(c);
  CHECK(e.is_ok());
  std::vector<std::shared_ptr<OnnxJob>> jobs;
  for (int r = 0; r < 6; ++r) jobs.push_back(e.value()->submit({f32({1, 4}, row(r))}).value());
  for (int r = 0; r < 6; ++r) {
    CHECK(wait_finished(jobs[static_cast<size_t>(r)]));
    CHECK(close_to(floats(jobs[static_cast<size_t>(r)]->result().value()[0]), mlp_ref(row(r))));
  }
  CHECK_EQ(e.value()->stats().runs, uint64_t{6});
}

EPIGRAM_TEST(onnx_ort_multi_io_dtypes) {
  REQUIRE_ORT();
  OnnxConfig c;
  c.library_path = lib;
  c.threads = 1;
  c.model_path = fixture("multi_io.onnx");
  c.max_wait_us = 20'000;
  auto e = OnnxEngine::load(c);
  CHECK(e.is_ok());
  const auto& i = e.value()->info();
  CHECK_EQ(i.inputs.size(), size_t{4});
  CHECK(i.inputs[1].dtype == DType::I64 && i.inputs[2].dtype == DType::I32 && i.inputs[3].dtype == DType::Bool);
  CHECK(i.batchable);
  auto job = [&](int r) {
    const int64_t k[2] = {r, -3 * r};
    const int32_t cc = 7 * r;
    const char m = static_cast<char>(r % 2);
    return e.value()->submit({f32({1, 4}, row(r)), Tensor{DType::I64, {1, 2}, std::string(reinterpret_cast<const char*>(k), 16)},
                              Tensor{DType::I32, {1, 1}, std::string(reinterpret_cast<const char*>(&cc), 4)},
                              Tensor{DType::Bool, {1, 1}, std::string(1, m)}});
  };
  auto j1 = job(1);
  auto j2 = job(2);
  CHECK(j1.is_ok() && j2.is_ok());
  for (int r = 1; r <= 2; ++r) {
    auto& j = (r == 1 ? j1 : j2).value();
    CHECK(wait_finished(j));
    auto out = j->result();
    CHECK(out.is_ok());
    CHECK_EQ(out.value().size(), size_t{4});
    CHECK(close_to(floats(out.value()[0]), mlp_ref(row(r))));
    int64_t k2[2];
    std::memcpy(k2, out.value()[1].data.data(), 16);
    CHECK(k2[0] == 2 * r && k2[1] == -6 * r);
    CHECK(out.value()[1].dtype == DType::I64);
    int32_t c1 = 0;
    std::memcpy(&c1, out.value()[2].data.data(), 4);
    CHECK_EQ(c1, 7 * r + 1);
    CHECK(out.value()[3].dtype == DType::Bool);
    CHECK_EQ(static_cast<int>(out.value()[3].data[0]), r % 2 ? 0 : 1);
  }
}

EPIGRAM_TEST(onnx_ort_dynamic_second_dim) {
  REQUIRE_ORT();
  OnnxConfig c;
  c.library_path = lib;
  c.threads = 1;
  c.model_path = fixture("rowsum.onnx");
  c.max_wait_us = 20'000;
  auto e = OnnxEngine::load(c);
  CHECK(e.is_ok());
  CHECK(e.value()->info().inputs[0].shape == (std::vector<int64_t>{-1, -1}));
  auto a = e.value()->submit({f32({1, 3}, {1, 2, 3})});
  auto b = e.value()->submit({f32({2, 2}, {1, 1, 4, 5})});
  CHECK(a.is_ok() && b.is_ok());
  CHECK(wait_finished(a.value()) && wait_finished(b.value()));
  CHECK(floats(a.value()->result().value()[0]) == (std::vector<float>{6}));
  CHECK(floats(b.value()->result().value()[0]) == (std::vector<float>{2, 9}));
  CHECK(b.value()->result().value()[0].shape == (std::vector<int64_t>{2, 1}));
}

EPIGRAM_TEST(onnx_ort_two_engines_concurrently) {
  REQUIRE_ORT();
  OnnxConfig c;
  c.library_path = lib;
  c.threads = 1;
  c.model_path = fixture("tiny_mlp.onnx");
  c.max_wait_us = 100;
  auto e1 = OnnxEngine::load(c);
  auto e2 = OnnxEngine::load(c);
  CHECK(e1.is_ok() && e2.is_ok());
  std::atomic<int> bad{0};
  auto work = [&](OnnxEngine& e) {
    for (int r = 0; r < 200; ++r) {
      auto j = e.submit({f32({1, 4}, row(r))});
      if (!j.is_ok() || !wait_finished(j.value()) || !j.value()->result().is_ok() ||
          !close_to(floats(j.value()->result().value()[0]), mlp_ref(row(r)))) {
        ++bad;
      }
    }
  };
  std::thread t1(work, std::ref(*e1.value()));
  std::thread t2(work, std::ref(*e2.value()));
  t1.join();
  t2.join();
  CHECK_EQ(bad.load(), 0);
}
