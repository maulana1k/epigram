#include "epigram/ratelimit.hpp"

#include <algorithm>
#include <cmath>
#include <limits>

namespace epigram {
namespace {

constexpr int64_t kNever = std::numeric_limits<int64_t>::max();

// Level after refilling up to now_ns (clock going backwards adds nothing).
double refilled(double level, double capacity, double refill_per_sec, int64_t last_ns, int64_t now_ns) {
  if (now_ns <= last_ns || refill_per_sec <= 0.0 || level >= capacity) return std::min(level, capacity);
  const double elapsed_s = static_cast<double>(now_ns - last_ns) * 1e-9;
  return std::min(capacity, level + elapsed_s * refill_per_sec);
}

bool finite_non_negative(double v) noexcept { return std::isfinite(v) && v >= 0.0; }

Status check_spec(const BucketSpec& spec) {
  if (!finite_non_negative(spec.capacity)) return Status(Code::Invalid, "ratelimit capacity must be finite and >= 0");
  if (!finite_non_negative(spec.refill_per_sec)) {
    return Status(Code::Invalid, "ratelimit refill_per_sec must be finite and >= 0");
  }
  return Status::ok();
}

}  // namespace

RateLimiter::RateLimiter(size_t shards) {
  if (shards == 0) shards = 1;
  shards_.reserve(shards);
  for (size_t i = 0; i < shards; ++i) shards_.push_back(std::make_unique<Shard>());
}

RateLimiter::Shard& RateLimiter::shard_for(uint64_t key) noexcept {
  // Mix the key (splitmix64 finaliser) so similar hashes spread across shards.
  uint64_t x = key;
  x ^= x >> 30;
  x *= 0xbf58476d1ce4e5b9ull;
  x ^= x >> 27;
  x *= 0x94d049bb133111ebull;
  x ^= x >> 31;
  return *shards_[x % shards_.size()];
}

// Caller holds s.mu. Finds or creates the bucket, applies the current spec and refills it.
RateLimiter::Bucket& RateLimiter::touch(Shard& s, uint64_t key, const BucketSpec& spec, int64_t now_ns) {
  auto [it, inserted] = s.buckets.try_emplace(key, Bucket{spec.capacity, spec.capacity, spec.refill_per_sec, now_ns, now_ns});
  Bucket& b = it->second;
  if (!inserted) {
    b.level = refilled(b.level, spec.capacity, spec.refill_per_sec, b.last_refill_ns, now_ns);
    b.capacity = spec.capacity;
    b.refill_per_sec = spec.refill_per_sec;
    b.last_refill_ns = std::max(b.last_refill_ns, now_ns);
    b.last_used_ns = std::max(b.last_used_ns, now_ns);
  }
  return b;
}

Result<TakeResult> RateLimiter::take(uint64_t key, const BucketSpec& spec, double cost, int64_t now_ns) {
  if (Status st = check_spec(spec); !st.is_ok()) return st;
  if (!finite_non_negative(cost)) return Status(Code::Invalid, "ratelimit cost must be finite and >= 0");
  Shard& s = shard_for(key);
  std::lock_guard<std::mutex> lock(s.mu);
  Bucket& b = touch(s, key, spec, now_ns);
  if (b.level >= cost) {
    b.level -= cost;
    return TakeResult{true, 0, b.level};
  }
  int64_t retry = kNever;
  if (spec.refill_per_sec > 0.0 && cost <= spec.capacity) {
    const double ns = std::ceil((cost - b.level) / spec.refill_per_sec * 1e9);
    retry = ns >= static_cast<double>(kNever) ? kNever : std::max<int64_t>(1, static_cast<int64_t>(ns));
  }
  return TakeResult{false, retry, b.level};
}

Status RateLimiter::adjust(uint64_t key, const BucketSpec& spec, double delta, int64_t now_ns) {
  if (Status st = check_spec(spec); !st.is_ok()) return st;
  if (!std::isfinite(delta)) return Status(Code::Invalid, "ratelimit delta must be finite");
  Shard& s = shard_for(key);
  std::lock_guard<std::mutex> lock(s.mu);
  Bucket& b = touch(s, key, spec, now_ns);
  b.level = std::min(b.capacity, b.level + delta);
  return Status::ok();
}

size_t RateLimiter::size() const {
  size_t n = 0;
  for (const auto& s : shards_) {
    std::lock_guard<std::mutex> lock(s->mu);
    n += s->buckets.size();
  }
  return n;
}

size_t RateLimiter::sweep(int64_t now_ns, int64_t idle_ns) {
  size_t removed = 0;
  for (auto& s : shards_) {
    std::lock_guard<std::mutex> lock(s->mu);
    for (auto it = s->buckets.begin(); it != s->buckets.end();) {
      const Bucket& b = it->second;
      const bool idle = now_ns - b.last_used_ns > idle_ns;
      const bool full = refilled(b.level, b.capacity, b.refill_per_sec, b.last_refill_ns, now_ns) >= b.capacity;
      if (idle && full) {
        it = s->buckets.erase(it);
        ++removed;
      } else {
        ++it;
      }
    }
  }
  return removed;
}

uint64_t key_hash(std::string_view key) noexcept {
  uint64_t h = 0xcbf29ce484222325ull;
  for (char c : key) {
    h ^= static_cast<unsigned char>(c);
    h *= 0x100000001b3ull;
  }
  return h;
}

}  // namespace epigram
