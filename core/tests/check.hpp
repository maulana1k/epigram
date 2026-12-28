// Tiny test harness for epigram-core (no external framework).
//   EPIGRAM_TEST(name) { CHECK(cond); CHECK_EQ(a, b); }
// A failed check records "file:line expr" for the running test and returns from the enclosing function.
// Checks may run on helper threads; the record is mutex-protected.
#pragma once

#include <atomic>
#include <mutex>
#include <sstream>
#include <string>
#include <vector>

namespace epigram_test {

using TestFn = void (*)();

struct Case {
  const char* name;
  TestFn fn;
};

std::vector<Case>& registry();

struct State {
  std::atomic<bool> failed{false};
  std::mutex mu;
  std::string first_failure;  // guarded by mu
};

State& state();

inline void fail(const char* file, int line, const std::string& what) {
  State& s = state();
  std::lock_guard<std::mutex> lock(s.mu);
  if (!s.failed.exchange(true)) {
    std::ostringstream os;
    os << file << ":" << line << " " << what;
    s.first_failure = os.str();
  }
}

struct Registrar {
  Registrar(const char* name, TestFn fn) { registry().push_back({name, fn}); }
};

template <class A, class B>
std::string describe_eq(const char* ea, const char* eb, const A& a, const B& b) {
  std::ostringstream os;
  os << "CHECK_EQ(" << ea << ", " << eb << ") got " << a << " vs " << b;
  return os.str();
}

}  // namespace epigram_test

#define EPIGRAM_TEST(name)                                                       \
  static void epigram_test_fn_##name();                                          \
  static ::epigram_test::Registrar epigram_test_reg_##name(#name, &epigram_test_fn_##name); \
  static void epigram_test_fn_##name()

#define CHECK(cond)                                                    \
  do {                                                                 \
    if (!(cond)) {                                                     \
      ::epigram_test::fail(__FILE__, __LINE__, "CHECK(" #cond ")");    \
      return;                                                          \
    }                                                                  \
  } while (0)

#define CHECK_EQ(a, b)                                                                       \
  do {                                                                                       \
    const auto& epigram_a_ = (a);                                                            \
    const auto& epigram_b_ = (b);                                                            \
    if (!(epigram_a_ == epigram_b_)) {                                                       \
      ::epigram_test::fail(__FILE__, __LINE__, ::epigram_test::describe_eq(#a, #b, epigram_a_, epigram_b_)); \
      return;                                                                                \
    }                                                                                        \
  } while (0)
