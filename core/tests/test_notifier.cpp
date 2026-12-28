#include <poll.h>
#include <unistd.h>

#include <string>
#include <thread>

#include "check.hpp"
#include "epigram/notifier.hpp"
#include "epigram/ring.hpp"

using epigram::FrameKind;
using epigram::Notifier;
using epigram::SpscRing;

EPIGRAM_TEST(notifier_coalesces) {
  auto created = Notifier::create();
  CHECK(created.is_ok());
  auto n = std::move(created).value();
  for (int i = 0; i < 1000; ++i) n->notify();
  unsigned char buf[64];
  ssize_t total = 0;
  for (;;) {
    const ssize_t got = read(n->read_fd(), buf, sizeof buf);
    if (got <= 0) break;  // non-blocking: EAGAIN ends the loop
    total += got;
  }
  CHECK(total <= 1);
  CHECK_EQ(total, ssize_t{1});
  n->drain();
  n->notify();  // flag was cleared by drain: a new byte is written
  pollfd p{n->read_fd(), POLLIN, 0};
  CHECK_EQ(poll(&p, 1, 0), 1);
  n->drain();
  CHECK_EQ(poll(&p, 1, 0), 0);
}

EPIGRAM_TEST(notifier_no_lost_wakeup) {
  auto created = Notifier::create();
  CHECK(created.is_ok());
  auto n = std::move(created).value();
  SpscRing ring(4096);
  constexpr int kFrames = 100'000;
  std::thread producer([&] {
    for (int i = 0; i < kFrames; ++i) {
      const std::string p = std::to_string(i);
      while (!ring.try_push(FrameKind::Text, p)) std::this_thread::yield();
      n->notify();
    }
  });
  int next = 0;
  bool ok = true;
  while (next < kFrames && ok) {
    pollfd p{n->read_fd(), POLLIN, 0};
    const int rc = poll(&p, 1, 10'000);  // a lost wakeup shows up as a 10 s timeout
    if (rc != 1) {
      ok = false;
      break;
    }
    n->drain();
    while (auto f = ring.try_pop()) {
      if (f->payload != std::to_string(next)) {
        ok = false;
        break;
      }
      ++next;
    }
  }
  producer.join();
  CHECK(ok);
  CHECK_EQ(next, kFrames);
}
