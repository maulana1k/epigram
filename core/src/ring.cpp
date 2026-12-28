#include "epigram/ring.hpp"

#include <cstring>

namespace epigram {
namespace {

// Frame lengths are u32, so capacity is capped at 2^32: then capacity/2 (the payload limit) fits in a u32.
constexpr uint64_t kMaxCapacity = uint64_t{1} << 32;

size_t round_up_pow2(size_t n) noexcept {
  size_t c = 4096;
  while (c < n && c < kMaxCapacity) c <<= 1;
  return c;
}

}  // namespace

SpscRing::SpscRing(size_t capacity_bytes)
    : capacity_(round_up_pow2(capacity_bytes)),
      mask_(capacity_ - 1),
      buf_(new unsigned char[capacity_]) {}

void SpscRing::copy_in(uint64_t pos, const void* src, size_t len) noexcept {
  if (len == 0) return;
  const size_t off = static_cast<size_t>(pos & mask_);
  const size_t first = len < capacity_ - off ? len : capacity_ - off;
  std::memcpy(buf_.get() + off, src, first);
  if (first < len) std::memcpy(buf_.get(), static_cast<const unsigned char*>(src) + first, len - first);
}

void SpscRing::copy_out(uint64_t pos, void* dst, size_t len) const noexcept {
  if (len == 0) return;
  const size_t off = static_cast<size_t>(pos & mask_);
  const size_t first = len < capacity_ - off ? len : capacity_ - off;
  std::memcpy(dst, buf_.get() + off, first);
  if (first < len) std::memcpy(static_cast<unsigned char*>(dst) + first, buf_.get(), len - first);
}

bool SpscRing::try_push(FrameKind kind, std::string_view payload) {
  if (payload.size() > capacity_ / 2 || payload.size() > UINT32_MAX) return false;
  const size_t need = kHeader + payload.size();
  // head_ is only stored by this (producer) thread, so a relaxed load of our own index is enough.
  const uint64_t head = head_.load(std::memory_order_relaxed);
  if (capacity_ - (head - cached_tail_) < need) {
    // acquire pairs with the consumer's release store of tail_: once we see the new tail, the consumer has
    // finished reading those bytes, so we may overwrite them.
    cached_tail_ = tail_.load(std::memory_order_acquire);
    if (capacity_ - (head - cached_tail_) < need) return false;
  }
  const auto len = static_cast<uint32_t>(payload.size());
  unsigned char hdr[kHeader] = {static_cast<unsigned char>(len & 0xFFu), static_cast<unsigned char>((len >> 8) & 0xFFu),
                                static_cast<unsigned char>((len >> 16) & 0xFFu),
                                static_cast<unsigned char>((len >> 24) & 0xFFu), static_cast<unsigned char>(kind)};
  copy_in(head, hdr, kHeader);
  copy_in(head + kHeader, payload.data(), payload.size());
  // release publishes the frame bytes written above: a consumer that acquires this head sees them complete.
  head_.store(head + need, std::memory_order_release);
  return true;
}

std::optional<Frame> SpscRing::try_pop() {
  // tail_ is only stored by this (consumer) thread: relaxed load of our own index.
  const uint64_t tail = tail_.load(std::memory_order_relaxed);
  if (cached_head_ == tail) {
    // acquire pairs with the producer's release store of head_, making the frame bytes visible.
    cached_head_ = head_.load(std::memory_order_acquire);
    if (cached_head_ == tail) return std::nullopt;
  }
  unsigned char hdr[kHeader];
  copy_out(tail, hdr, kHeader);
  const uint32_t len = static_cast<uint32_t>(hdr[0]) | static_cast<uint32_t>(hdr[1]) << 8 |
                       static_cast<uint32_t>(hdr[2]) << 16 | static_cast<uint32_t>(hdr[3]) << 24;
  Frame f{static_cast<FrameKind>(hdr[4]), std::string(len, '\0')};
  copy_out(tail + kHeader, f.payload.data(), len);
  // release: our reads of these bytes complete before the producer (acquiring tail_) may overwrite them.
  tail_.store(tail + kHeader + len, std::memory_order_release);
  return f;
}

bool SpscRing::empty() const noexcept {
  // Snapshot only; acquire loads so a consumer that sees "not empty" also sees the published bytes.
  return head_.load(std::memory_order_acquire) == tail_.load(std::memory_order_acquire);
}

}  // namespace epigram
