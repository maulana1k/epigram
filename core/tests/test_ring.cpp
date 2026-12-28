#include <string>
#include <thread>

#include "check.hpp"
#include "epigram/ring.hpp"

using epigram::FrameKind;
using epigram::SpscRing;

namespace {

// Deterministic payload for sequence number i: "<i>:" followed by filler of varying length.
std::string payload_for(uint64_t i) {
  std::string s = std::to_string(i) + ":";
  const size_t fill = static_cast<size_t>((i * 2654435761u) % 300u);
  for (size_t k = 0; k < fill; ++k) s.push_back(static_cast<char>('a' + (i + k) % 26));
  return s;
}

}  // namespace

EPIGRAM_TEST(ring_push_pop_order) {
  SpscRing r(100);
  CHECK_EQ(r.capacity(), size_t{4096});
  CHECK(r.empty());
  CHECK(!r.try_pop().has_value());
  CHECK(r.try_push(FrameKind::Text, "one"));
  CHECK(r.try_push(FrameKind::Text, ""));
  CHECK(r.try_push(FrameKind::Done, "{\"ok\":true}"));
  CHECK(!r.empty());
  auto a = r.try_pop();
  CHECK(a.has_value());
  CHECK(a->kind == FrameKind::Text);
  CHECK_EQ(a->payload, std::string("one"));
  auto b = r.try_pop();
  CHECK(b.has_value());
  CHECK_EQ(b->payload, std::string(""));
  auto c = r.try_pop();
  CHECK(c.has_value());
  CHECK(c->kind == FrameKind::Done);
  CHECK_EQ(c->payload, std::string("{\"ok\":true}"));
  CHECK(!r.try_pop().has_value());
  CHECK(r.empty());
  CHECK_EQ(SpscRing(5000).capacity(), size_t{8192});
}

EPIGRAM_TEST(ring_wraparound) {
  SpscRing r(4096);
  // Frames of 5 + 1000 bytes do not divide 4096, so headers and payloads straddle the end repeatedly.
  for (uint64_t i = 0; i < 200; ++i) {
    std::string p(1000, static_cast<char>('A' + i % 26));
    p.replace(0, std::to_string(i).size(), std::to_string(i));
    CHECK(r.try_push(FrameKind::Text, p));
    CHECK(r.try_push(FrameKind::Error, payload_for(i)));
    auto f = r.try_pop();
    CHECK(f.has_value());
    CHECK_EQ(f->payload, p);
    auto g = r.try_pop();
    CHECK(g.has_value());
    CHECK(g->kind == FrameKind::Error);
    CHECK_EQ(g->payload, payload_for(i));
  }
  CHECK(r.empty());
}

EPIGRAM_TEST(ring_full_returns_false) {
  SpscRing r(4096);
  CHECK(!r.try_push(FrameKind::Text, std::string(2049, 'x')));  // > capacity/2
  const std::string p(2000, 'x');
  CHECK(r.try_push(FrameKind::Text, p));
  CHECK(r.try_push(FrameKind::Text, p));
  CHECK(!r.try_push(FrameKind::Text, p));  // 2 * 2005 used, 86 bytes left
  CHECK(r.try_push(FrameKind::Text, std::string(81, 'y')));  // exactly fills the ring
  CHECK(!r.try_push(FrameKind::Text, ""));
  CHECK(r.try_pop().has_value());
  CHECK(r.try_push(FrameKind::Text, p));  // space is reusable after a pop
}

EPIGRAM_TEST(ring_spsc_stress) {
  SpscRing r(1 << 14);
  constexpr uint64_t kFrames = 1'000'000;
  std::thread producer([&] {
    for (uint64_t i = 0; i < kFrames; ++i) {
      const std::string p = payload_for(i);
      while (!r.try_push(FrameKind::Text, p)) std::this_thread::yield();
    }
  });
  uint64_t next = 0;
  bool ok = true;
  while (next < kFrames) {
    auto f = r.try_pop();
    if (!f) {
      std::this_thread::yield();
      continue;
    }
    if (f->kind != FrameKind::Text || f->payload != payload_for(next)) {
      ok = false;
      break;
    }
    ++next;
  }
  producer.join();
  CHECK(ok);
  CHECK_EQ(next, kFrames);
  CHECK(r.empty());
}

EPIGRAM_TEST(ring_capacity_capped_at_u32_frames) {
  // Frame lengths are u32: a ring above 2^32 bytes would accept payloads whose length cannot be encoded.
  // The allocation is never touched, so only address space is used.
  SpscRing big(size_t{1} << 33);
  CHECK_EQ(big.capacity(), size_t{1} << 32);
}
