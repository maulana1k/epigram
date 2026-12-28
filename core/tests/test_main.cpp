// Runs every registered EPIGRAM_TEST. Usage: epigram_core_tests [name-substring]
#include <cstdio>
#include <cstring>

#include "check.hpp"

namespace epigram_test {

std::vector<Case>& registry() {
  static std::vector<Case> cases;
  return cases;
}

State& state() {
  static State s;
  return s;
}

}  // namespace epigram_test

int main(int argc, char** argv) {
  const char* filter = argc > 1 ? argv[1] : nullptr;
  int passed = 0;
  int failed = 0;
  for (const auto& c : epigram_test::registry()) {
    if (filter != nullptr && std::strstr(c.name, filter) == nullptr) continue;
    epigram_test::State& s = epigram_test::state();
    s.failed.store(false);
    {
      std::lock_guard<std::mutex> lock(s.mu);
      s.first_failure.clear();
    }
    c.fn();
    if (s.failed.load()) {
      std::lock_guard<std::mutex> lock(s.mu);
      std::printf("FAIL %s: %s\n", c.name, s.first_failure.c_str());
      ++failed;
    } else {
      std::printf("PASS %s\n", c.name);
      ++passed;
    }
    std::fflush(stdout);
  }
  std::printf("%d passed, %d failed\n", passed, failed);
  if (passed + failed == 0) {
    std::printf("no test matched\n");
    return 1;
  }
  return failed == 0 ? 0 : 1;
}
