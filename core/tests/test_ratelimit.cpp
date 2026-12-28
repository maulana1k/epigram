#include <atomic>
#include <cstdint>
#include <cmath>
#include <thread>
#include <vector>

#include "check.hpp"
#include "epigram/ratelimit.hpp"

using epigram::BucketSpec;
using epigram::RateLimiter;

namespace {
constexpr int64_t kSec = 1'000'000'000;
bool near(double a, double b) { return std::fabs(a - b) < 1e-6; }
// take() for valid inputs; an unexpected error shows up as a denied result with NaN remaining.
epigram::TakeResult take(RateLimiter& rl, uint64_t key, const BucketSpec& spec, double cost, int64_t now_ns) {
  auto r = rl.take(key, spec, cost, now_ns);
  return r.is_ok() ? r.value() : epigram::TakeResult{false, -1, std::nan("")};
}
}  // namespace

EPIGRAM_TEST(ratelimit_new_bucket_full) {
  RateLimiter rl;
  const BucketSpec spec{10, 1};
  auto r = take(rl, epigram::key_hash("k"), spec, 10, 0);
  CHECK(r.allowed);
  CHECK_EQ(r.retry_after_ns, int64_t{0});
  CHECK(near(r.remaining, 0));
  CHECK_EQ(rl.size(), size_t{1});
}

EPIGRAM_TEST(ratelimit_denies_when_empty_with_retry_after) {
  RateLimiter rl;
  const BucketSpec spec{10, 2};  // 2 tokens per second
  CHECK(take(rl, 1, spec, 10, 0).allowed);
  auto r = take(rl, 1, spec, 3, 0);
  CHECK(!r.allowed);
  CHECK_EQ(r.retry_after_ns, int64_t{1'500'000'000});  // 3 tokens at 2/s
  CHECK(near(r.remaining, 0));                         // no debit when denied
  auto zero = take(rl, 2, BucketSpec{5, 0}, 6, 0);       // can never be met
  CHECK(!zero.allowed);
  CHECK_EQ(zero.retry_after_ns, INT64_MAX);
  auto too_big = take(rl, 3, BucketSpec{5, 1}, 6, 0);  // cost above capacity: also never
  CHECK(!too_big.allowed);
  CHECK_EQ(too_big.retry_after_ns, INT64_MAX);
}

EPIGRAM_TEST(ratelimit_rejects_invalid_cost_and_spec) {
  RateLimiter rl;
  const BucketSpec ok{10, 1};
  const double inf = INFINITY;
  const double nan = std::nan("");
  for (double cost : {-1.0, inf, nan}) {
    auto r = rl.take(1, ok, cost, 0);
    CHECK(!r.is_ok());
    CHECK(r.status().code() == epigram::Code::Invalid);
  }
  for (const BucketSpec& bad : {BucketSpec{-1, 1}, BucketSpec{inf, 1}, BucketSpec{nan, 1}, BucketSpec{10, -1},
                                BucketSpec{10, inf}, BucketSpec{10, nan}}) {
    auto r = rl.take(2, bad, 1, 0);
    CHECK(!r.is_ok());
    CHECK(r.status().code() == epigram::Code::Invalid);
    CHECK(rl.adjust(2, bad, 1, 0).code() == epigram::Code::Invalid);
  }
  CHECK(rl.adjust(1, ok, inf, 0).code() == epigram::Code::Invalid);
  CHECK(rl.adjust(1, ok, nan, 0).code() == epigram::Code::Invalid);
  CHECK_EQ(rl.size(), size_t{0});  // rejected calls create no bucket
  CHECK(rl.adjust(1, ok, -3, 0).is_ok());  // a negative delta is a charge, not an error
}

EPIGRAM_TEST(ratelimit_refills_over_time) {
  RateLimiter rl;
  const BucketSpec spec{10, 4};
  CHECK(take(rl, 1, spec, 10, 0).allowed);
  CHECK(!take(rl, 1, spec, 2, kSec / 4).allowed);  // 1 token after 250 ms
  auto r = take(rl, 1, spec, 2, kSec / 2);          // 2 tokens after 500 ms
  CHECK(r.allowed);
  CHECK(near(r.remaining, 0));
  auto full = take(rl, 1, spec, 0, 100 * kSec);     // refill caps at capacity
  CHECK(near(full.remaining, 10));
}

EPIGRAM_TEST(ratelimit_adjust_refund_caps_at_capacity) {
  RateLimiter rl;
  const BucketSpec spec{10, 0};
  CHECK(take(rl, 1, spec, 4, 0).allowed);
  CHECK(rl.adjust(1, spec, 3, 0).is_ok());
  CHECK(near(take(rl, 1, spec, 0, 0).remaining, 9));
  CHECK(rl.adjust(1, spec, 100, 0).is_ok());
  CHECK(near(take(rl, 1, spec, 0, 0).remaining, 10));
}

EPIGRAM_TEST(ratelimit_adjust_charge_goes_negative) {
  RateLimiter rl;
  const BucketSpec spec{10, 1};
  CHECK(rl.adjust(1, spec, -15, 0).is_ok());
  auto r = take(rl, 1, spec, 1, 0);
  CHECK(!r.allowed);
  CHECK(near(r.remaining, -5));
  CHECK_EQ(r.retry_after_ns, int64_t{6} * kSec);
}

EPIGRAM_TEST(ratelimit_concurrent_takes_exact) {
  RateLimiter rl;
  const BucketSpec spec{50'000, 0};
  std::atomic<int> allowed{0};
  std::vector<std::thread> threads;
  for (int t = 0; t < 8; ++t) {
    threads.emplace_back([&] {
      int mine = 0;
      for (int i = 0; i < 10'000; ++i) {
        if (take(rl, 42, spec, 1, i).allowed) ++mine;
      }
      allowed.fetch_add(mine);
    });
  }
  for (auto& th : threads) th.join();
  CHECK_EQ(allowed.load(), 50'000);
}

EPIGRAM_TEST(ratelimit_sweep_removes_idle_full) {
  RateLimiter rl(4);
  const BucketSpec spec{10, 1};
  (void)take(rl, 1, spec, 0, 0);            // full, idle
  (void)take(rl, 2, spec, 5, 0);            // not full until t=5s
  (void)take(rl, 3, spec, 0, 9 * kSec);     // full, recently used
  CHECK_EQ(rl.size(), size_t{3});
  CHECK_EQ(rl.sweep(3 * kSec, kSec), size_t{1});            // bucket 1 only (2 is at 8 of 10, 3 is not idle)
  CHECK_EQ(rl.size(), size_t{2});
  CHECK_EQ(rl.sweep(9 * kSec + kSec / 2, kSec), size_t{1});  // bucket 2 is full now; 3 idle only 0.5 s
  CHECK_EQ(rl.size(), size_t{1});
}
