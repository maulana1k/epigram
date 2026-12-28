#include "epigram/notifier.hpp"

#include <fcntl.h>
#include <unistd.h>

#include <cerrno>
#include <cstring>
#include <string>

namespace epigram {
namespace {

bool set_flags(int fd) noexcept {
  const int fl = fcntl(fd, F_GETFL);
  if (fl < 0 || fcntl(fd, F_SETFL, fl | O_NONBLOCK) < 0) return false;
  const int fdfl = fcntl(fd, F_GETFD);
  return fdfl >= 0 && fcntl(fd, F_SETFD, fdfl | FD_CLOEXEC) >= 0;
}

}  // namespace

Result<std::unique_ptr<Notifier>> Notifier::create() {
  int fds[2];
  if (pipe(fds) != 0) return Status(Code::Io, std::string("pipe: ") + std::strerror(errno));
  if (!set_flags(fds[0]) || !set_flags(fds[1])) {
    const int err = errno;
    close(fds[0]);
    close(fds[1]);
    return Status(Code::Io, std::string("fcntl: ") + std::strerror(err));
  }
  return std::unique_ptr<Notifier>(new Notifier(fds[0], fds[1]));
}

Notifier::~Notifier() {
  close(read_fd_);
  close(write_fd_);
}

void Notifier::notify() noexcept {
  // Memory ordering: exchange is acq_rel. Its release half publishes everything the producer did before
  // notify() (for example a ring push) to the consumer whose drain() exchange later reads this `true`.
  // If the flag was already true a wakeup is pending: the consumer's drain() exchange will read our
  // `true` (an RMW always reads the latest value in the flag's modification order), synchronise with
  // us, and then see our data when it consumes. If drain() ran first, we read `false` and write a byte.
  // Either way no wakeup is lost.
  if (!pending_.exchange(true, std::memory_order_acq_rel)) {
    const unsigned char b = 1;
    ssize_t n;
    do {
      n = write(write_fd_, &b, 1);
    } while (n < 0 && errno == EINTR);
    // EAGAIN means the pipe is full, which already guarantees a readable fd: nothing to do.
  }
}

void Notifier::drain() noexcept {
  // Read the pipe empty FIRST, then clear the flag. The opposite order loses wakeups: if the flag is
  // cleared, a producer then sets it and writes its byte, and our read consumes that byte, the flag stays
  // `true` with an empty pipe, so every later notify() skips its write and the consumer sleeps forever.
  //
  // With this order: a notify() whose exchange lands before our exchange either already wrote a byte (we
  // read it, or it stays and causes one harmless extra wakeup) or sees `true` and skips writing; in that
  // case our acq_rel exchange reads its `true`, synchronises with it, and the caller's subsequent consume
  // sees that producer's data. A notify() after our exchange reads `false` and writes a new byte.
  // Stray extra bytes are possible and only cause spurious wakeups; a missing wakeup is not possible.
  unsigned char buf[64];
  for (;;) {
    const ssize_t n = read(read_fd_, buf, sizeof buf);
    if (n > 0) continue;
    if (n < 0 && errno == EINTR) continue;
    break;  // EAGAIN (empty), EOF or error
  }
  pending_.exchange(false, std::memory_order_acq_rel);
}

}  // namespace epigram
