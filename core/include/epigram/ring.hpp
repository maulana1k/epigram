// Single-producer single-consumer framed byte ring, one per stream.
// Thread-safety: exactly one producer thread may call try_push and exactly one consumer thread may call
// try_pop at the same time. capacity() is safe anywhere; empty() is safe anywhere but only a snapshot.
#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <string_view>

namespace epigram {

enum class FrameKind : uint8_t { Text = 1, Done = 2, Error = 3 };

struct Frame {
  FrameKind kind;
  std::string payload;
};

class SpscRing {
 public:
  // Rounded up to a power of two, min 4096, max 2^32 (frame lengths are u32).
  explicit SpscRing(size_t capacity_bytes);
  SpscRing(const SpscRing&) = delete;
  SpscRing& operator=(const SpscRing&) = delete;

  // Producer only. False when there is not enough space or payload > capacity/2.
  bool try_push(FrameKind kind, std::string_view payload);
  // Consumer only.
  std::optional<Frame> try_pop();

  size_t capacity() const noexcept { return capacity_; }
  bool empty() const noexcept;

 private:
  static constexpr size_t kHeader = 5;  // u32 len | u8 kind (little-endian len)
  static constexpr size_t kCacheLine = 64;

  void copy_in(uint64_t pos, const void* src, size_t len) noexcept;
  void copy_out(uint64_t pos, void* dst, size_t len) const noexcept;

  size_t capacity_;
  size_t mask_;
  std::unique_ptr<unsigned char[]> buf_;

  // head_: total bytes ever written; stored only by the producer. tail_: total bytes ever read; stored only
  // by the consumer. Both grow without wrapping (u64), positions are masked when indexing buf_.
  alignas(kCacheLine) std::atomic<uint64_t> head_{0};
  alignas(kCacheLine) std::atomic<uint64_t> tail_{0};
  // Thread-local caches of the other side's index to avoid touching its cache line on every call.
  alignas(kCacheLine) uint64_t cached_tail_ = 0;  // producer only
  alignas(kCacheLine) uint64_t cached_head_ = 0;  // consumer only
};

}  // namespace epigram
