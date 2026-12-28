// Token buckets per key with sharded locks.
// Thread-safety: RateLimiter is thread-safe; every public method may be called concurrently.
#pragma once

#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string_view>
#include <unordered_map>
#include <vector>

#include "epigram/result.hpp"

namespace epigram {

struct BucketSpec {
  double capacity;
  double refill_per_sec;
};

struct TakeResult {
  bool allowed;
  int64_t retry_after_ns;  // 0 when allowed; INT64_MAX when cost can never be met (refill 0 or cost > capacity)
  double remaining;        // bucket level after the call
};

class RateLimiter {
 public:
  explicit RateLimiter(size_t shards = 64);
  RateLimiter(const RateLimiter&) = delete;
  RateLimiter& operator=(const RateLimiter&) = delete;

  // Refill, then debit `cost` if available. No debit when denied. A new bucket starts full.
  // Invalid (bucket untouched) when cost or a spec value is negative or not finite.
  Result<TakeResult> take(uint64_t key, const BucketSpec& spec, double cost, int64_t now_ns);
  // +delta refunds, -delta charges; the level may go negative and is capped at capacity.
  // Invalid (bucket untouched) when delta is not finite or a spec value is negative or not finite.
  Status adjust(uint64_t key, const BucketSpec& spec, double delta, int64_t now_ns);
  // Number of buckets.
  size_t size() const;
  // Removes buckets that are full and idle longer than idle_ns; returns the removed count.
  size_t sweep(int64_t now_ns, int64_t idle_ns);

 private:
  struct Bucket {
    double level;
    double capacity;
    double refill_per_sec;
    int64_t last_refill_ns;
    int64_t last_used_ns;
  };
  struct Shard {
    mutable std::mutex mu;
    std::unordered_map<uint64_t, Bucket> buckets;  // guarded by mu
  };

  Shard& shard_for(uint64_t key) noexcept;
  static Bucket& touch(Shard& s, uint64_t key, const BucketSpec& spec, int64_t now_ns);

  std::vector<std::unique_ptr<Shard>> shards_;
};

// FNV-1a 64-bit.
uint64_t key_hash(std::string_view key) noexcept;

}  // namespace epigram
