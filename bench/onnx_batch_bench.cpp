// onnx_batch_speedup: micro-batching speedup of the ONNX engine, measured at the C++
// engine level. It is measured here because the fixture model is tiny: through
// Python and HTTP the per-request overhead hides the batching gain.
//
// One round: 32 single-item jobs submitted back to back ("32 concurrent single-item requests"), then wait on the
// engine's notify fd until all 32 are finished. Aggregate items/s over `rounds` rounds, with max_batch = 32 and with
// max_batch = 1 (one backend call per item), interleaved `reps` times; the reported speedup is the median of the
// per-repetition ratios. Prints one JSON line.
//
//   epigram_onnx_bench --library <libonnxruntime> --model <file.onnx> [--rounds 300] [--reps 5] [--items 32]
//
// The model must take one float32 input [N, k] with k fixed (tests/fixtures/onnx/tiny_mlp.onnx: k = 4).
#include <poll.h>

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <string>
#include <unordered_set>
#include <vector>

#include "epigram/onnx_engine.hpp"

namespace {

struct Args {
  std::string library, model;
  int rounds = 300, reps = 5, items = 32;
};

bool parse(int argc, char** argv, Args& a) {
  for (int i = 1; i + 1 < argc; i += 2) {
    const std::string k = argv[i];
    const char* v = argv[i + 1];
    if (k == "--library") {
      a.library = v;
    } else if (k == "--model") {
      a.model = v;
    } else if (k == "--rounds") {
      a.rounds = std::atoi(v);
    } else if (k == "--reps") {
      a.reps = std::atoi(v);
    } else if (k == "--items") {
      a.items = std::atoi(v);
    } else {
      return false;
    }
  }
  return !a.library.empty() && !a.model.empty() && a.rounds > 0 && a.reps > 0 && a.items > 0;
}

// Items per second for `rounds` rounds of `items` jobs on an engine with `max_batch`; < 0 on error.
double measure(const Args& a, int32_t max_batch, double& mean_batch) {
  epigram::OnnxConfig c;
  c.model_path = a.model;
  c.library_path = a.library;
  c.threads = 1;
  c.max_batch = max_batch;
  c.max_wait_us = 2000;
  auto loaded = epigram::OnnxEngine::load(c);
  if (!loaded.is_ok()) {
    std::fprintf(stderr, "load failed: %s\n", loaded.status().message().c_str());
    return -1;
  }
  epigram::OnnxEngine& e = *loaded.value();
  const auto& spec = e.info().inputs.at(0);
  const int64_t cols = spec.shape.size() == 2 ? spec.shape[1] : -1;
  if (spec.dtype != epigram::DType::F32 || cols <= 0) {
    std::fprintf(stderr, "model must take one float32 input [N, k] with k fixed\n");
    return -1;
  }
  std::vector<float> row(static_cast<size_t>(cols));
  for (size_t i = 0; i < row.size(); ++i) row[i] = 0.1f * static_cast<float>(i + 1);
  const std::string bytes(reinterpret_cast<const char*>(row.data()), row.size() * sizeof(float));
  pollfd pfd{e.notify_fd(), POLLIN, 0};

  auto round = [&]() -> bool {
    std::unordered_set<uint64_t> left;
    std::vector<std::shared_ptr<epigram::OnnxJob>> jobs;
    jobs.reserve(static_cast<size_t>(a.items));
    for (int i = 0; i < a.items; ++i) {
      auto j = e.submit({epigram::Tensor{epigram::DType::F32, {1, cols}, bytes}});
      if (!j.is_ok()) return false;
      left.insert(j.value()->id());
      jobs.push_back(j.value());
    }
    while (!left.empty()) {
      if (::poll(&pfd, 1, 1000) < 0) return false;
      for (uint64_t id : e.take_ready()) left.erase(id);
    }
    for (const auto& j : jobs) {
      if (!j->result().is_ok()) return false;
    }
    return true;
  };

  for (int w = 0; w < 20; ++w) {
    if (!round()) return -1;
  }
  const auto t0 = std::chrono::steady_clock::now();
  for (int r = 0; r < a.rounds; ++r) {
    if (!round()) return -1;
  }
  const double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
  mean_batch = e.stats().mean_batch;
  return static_cast<double>(a.rounds) * a.items / s;
}

double median(std::vector<double> v) {
  std::sort(v.begin(), v.end());
  const size_t n = v.size();
  return n % 2 ? v[n / 2] : (v[n / 2 - 1] + v[n / 2]) / 2;
}

}  // namespace

int main(int argc, char** argv) {
  Args a;
  if (!parse(argc, argv, a)) {
    std::fprintf(stderr, "usage: epigram_onnx_bench --library <lib> --model <file.onnx> [--rounds N] [--reps N] [--items N]\n");
    return 2;
  }
  std::vector<double> one, many, ratio;
  double batch_one = 0, batch_many = 0;
  for (int r = 0; r < a.reps; ++r) {
    const double b1 = measure(a, 1, batch_one);
    const double bn = measure(a, a.items, batch_many);
    if (b1 <= 0 || bn <= 0) return 1;
    one.push_back(b1);
    many.push_back(bn);
    ratio.push_back(bn / b1);
  }
  std::printf("{\"items\": %d, \"rounds\": %d, \"reps\": %d, \"max_batch_1_items_per_s\": %.0f, "
              "\"max_batch_n_items_per_s\": %.0f, \"mean_batch\": %.2f, \"onnx_batch_speedup\": %.3f, "
              "\"ratios\": [",
              a.items, a.rounds, a.reps, median(one), median(many), batch_many, median(ratio));
  for (size_t i = 0; i < ratio.size(); ++i) std::printf("%s%.3f", i ? ", " : "", ratio[i]);
  std::printf("]}\n");
  return 0;
}
