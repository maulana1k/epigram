// Coalesced self-pipe wakeups for the event loop.
// Thread-safety: notify() may be called from any number of threads concurrently. drain() and read_fd()
// polling belong to one consumer (the event loop thread).
#pragma once

#include <atomic>
#include <memory>

#include "epigram/result.hpp"

namespace epigram {

class Notifier {
 public:
  // Self-pipe, non-blocking both ends, close-on-exec.
  static Result<std::unique_ptr<Notifier>> create();
  ~Notifier();
  Notifier(const Notifier&) = delete;
  Notifier& operator=(const Notifier&) = delete;

  int read_fd() const noexcept { return read_fd_; }
  // Writes one byte only if no wakeup is pending (atomic flag).
  void notify() noexcept;
  // Reads the pipe until EAGAIN, THEN clears the pending flag (the opposite order loses wakeups).
  // After drain() the caller must consume ALL data the producers have published. A partial consume can go
  // to sleep with data left: producers that saw the flag still set wrote no new byte. A consumer that stops
  // early must re-arm by calling notify() itself.
  void drain() noexcept;

 private:
  Notifier(int read_fd, int write_fd) noexcept : read_fd_(read_fd), write_fd_(write_fd) {}

  int read_fd_;
  int write_fd_;
  std::atomic<bool> pending_{false};
};

}  // namespace epigram
