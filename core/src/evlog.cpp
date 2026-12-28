#include "epigram/evlog.hpp"

#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <system_error>

#include "epigram/crc32c.hpp"

namespace epigram {
namespace {

namespace fs = std::filesystem;

constexpr size_t kHeader = 8;                    // u32 len | u32 crc
constexpr size_t kSpillBytes = 1u << 20;         // write the buffer out (without fsync) beyond this size
constexpr uint64_t kMaxLen = 0xFFFFFFFFull;      // len is a u32

Status io_error(const std::string& what, int err) {
  return Status(Code::Io, what + ": " + std::strerror(err));
}

uint32_t load_u32(const char* p) noexcept {
  const auto* u = reinterpret_cast<const unsigned char*>(p);
  return static_cast<uint32_t>(u[0]) | static_cast<uint32_t>(u[1]) << 8 | static_cast<uint32_t>(u[2]) << 16 |
         static_cast<uint32_t>(u[3]) << 24;
}

void store_u32(std::string& out, uint32_t v) {
  for (int i = 0; i < 4; ++i) out.push_back(static_cast<char>((v >> (8 * i)) & 0xFFu));
}

std::string segment_name(uint64_t seg) {
  char name[32];
  std::snprintf(name, sizeof name, "%010llu.evlog", static_cast<unsigned long long>(seg));
  return name;
}

std::string segment_path(const std::string& dir, uint64_t seg) { return (fs::path(dir) / segment_name(seg)).string(); }

bool parse_segment_name(const std::string& name, uint64_t* seg) {
  if (name.size() != 16 || name.compare(10, 6, ".evlog") != 0) return false;
  uint64_t v = 0;
  for (size_t i = 0; i < 10; ++i) {
    if (name[i] < '0' || name[i] > '9') return false;
    v = v * 10 + static_cast<uint64_t>(name[i] - '0');
  }
  *seg = v;
  return true;
}

constexpr const char* kTmpSuffix = ".tmp";  // rewrite_segment writes <segment>.tmp, then renames it

// NNNNNNNNNN.evlog.tmp: a file left by an interrupted rewrite_segment.
bool is_rewrite_leftover(const std::string& name) {
  uint64_t seg = 0;
  return name.size() == 20 && name.compare(16, 4, kTmpSuffix) == 0 && parse_segment_name(name.substr(0, 16), &seg);
}

Status remove_rewrite_leftovers(const std::string& dir) {
  std::error_code ec;
  fs::directory_iterator it(dir, ec);
  if (ec) return Status(Code::Io, "list " + dir + ": " + ec.message());
  for (const auto& entry : it) {
    if (!is_rewrite_leftover(entry.path().filename().string())) continue;
    const std::string p = entry.path().string();
    if (::unlink(p.c_str()) != 0 && errno != ENOENT) return io_error("unlink " + p, errno);
  }
  return Status::ok();
}

// Sorted segment numbers in dir.
Result<std::vector<uint64_t>> list_segments(const std::string& dir) {
  std::error_code ec;
  std::vector<uint64_t> segs;
  fs::directory_iterator it(dir, ec);
  if (ec) {
    return Status(ec == std::errc::no_such_file_or_directory ? Code::NotFound : Code::Io,
                  "list " + dir + ": " + ec.message());
  }
  for (const auto& entry : it) {
    uint64_t seg = 0;
    if (parse_segment_name(entry.path().filename().string(), &seg)) segs.push_back(seg);
  }
  std::sort(segs.begin(), segs.end());
  return segs;
}

enum class Parse { Ok, End, Bad };

struct Parsed {
  Parse kind;
  size_t next;  // Ok: offset after the record. Bad: offset after the bad record if its length is plausible, else 0
};

// Parses the record at off in data[0, n).
Parsed parse_at(const char* data, size_t n, size_t off, EvRecord* out) {
  if (off >= n) return {Parse::End, off};
  const size_t avail = n - off;
  if (avail < kHeader) return {Parse::Bad, 0};
  const uint32_t len = load_u32(data + off);
  const uint32_t crc = load_u32(data + off + 4);
  if (len == 0 || len > avail - kHeader) return {Parse::Bad, 0};
  const char* body = data + off + kHeader;
  const size_t end = off + kHeader + len;
  if (crc32c(0, body, len) != crc) return {Parse::Bad, end};
  if (out != nullptr) {
    out->type = static_cast<uint8_t>(body[0]);
    out->json.assign(body + 1, len - 1);
    out->offset = off;
  }
  return {Parse::Ok, end};
}

// Offset of the first byte position >= from where a CRC-valid record parses, or n when none does. Used to
// tell mid-file corruption (a valid record follows) from a bad tail, and to resync after a bad record.
//
// Bounded work: corrupt bytes can claim a plausible length at almost every offset, and checking each claim with a
// full CRC would take time quadratic in the segment size. Short claims (up to kDirectCrc bytes) are checked
// directly; a longer one gets its CRC from prefix CRCs taken every kCheckpoint bytes (built once, on the first long
// claim) plus at most 2 x kCheckpoint bytes read and one crc32c_combine. The scan is then linear in n - from, and
// it finds exactly the offset a full check would.
constexpr size_t kDirectCrc = 4096;
constexpr size_t kCheckpoint = 64;

size_t next_valid_record(const char* data, size_t n, size_t from) {
  std::vector<uint32_t> prefix;  // prefix[j] = crc32c of data[from, from + j * kCheckpoint)
  auto body_crc = [&](size_t a, size_t len) -> uint32_t {
    const size_t b = a + len;
    if (len <= kDirectCrc) return crc32c(0, data + a, len);
    if (prefix.empty()) {
      prefix.reserve((n - from) / kCheckpoint + 1);
      uint32_t c = 0;
      prefix.push_back(c);
      for (size_t p = from; p + kCheckpoint <= n; p += kCheckpoint) {
        c = crc32c(c, data + p, kCheckpoint);
        prefix.push_back(c);
      }
    }
    const size_t j1 = (a - from + kCheckpoint - 1) / kCheckpoint;  // first checkpoint at or after a
    const size_t j2 = (b - from) / kCheckpoint;                    // last checkpoint at or before b
    const size_t p1 = from + j1 * kCheckpoint;
    const size_t p2 = from + j2 * kCheckpoint;
    // crc(a, p2) = combine(crc(a, p1) ^ prefix[j1], prefix[j2], p2 - p1): the prefix up to p1 cancels out.
    const uint32_t head = crc32c(0, data + a, p1 - a);
    const uint32_t mid = crc32c_combine(head ^ prefix[j1], prefix[j2], p2 - p1);
    return crc32c(mid, data + p2, b - p2);
  };
  for (size_t off = from; off + kHeader < n; ++off) {
    const uint32_t len = load_u32(data + off);
    if (len == 0 || len > n - off - kHeader) continue;
    if (body_crc(off + kHeader, len) == load_u32(data + off + 4)) return off;
  }
  return n;
}

Status fsync_fd(int fd, const std::string& what) {
#if defined(__APPLE__)
  // fsync on macOS does not flush the drive cache; F_FULLFSYNC does. Fall back to fsync where unsupported.
  for (;;) {
    if (::fcntl(fd, F_FULLFSYNC) == 0) return Status::ok();
    if (errno != EINTR) break;
  }
#endif
  while (::fsync(fd) != 0) {
    if (errno != EINTR) return io_error("fsync " + what, errno);
  }
  return Status::ok();
}

Status fsync_dir(const std::string& dir) {
  const int fd = ::open(dir.c_str(), O_RDONLY | O_CLOEXEC);
  if (fd < 0) return io_error("open " + dir, errno);
  Status s = fsync_fd(fd, dir);
  ::close(fd);
  return s;
}

Result<std::string> read_file_from(const std::string& path, uint64_t from) {
  const int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
  if (fd < 0) {
    if (errno == ENOENT) return Status(Code::NotFound, "open " + path + ": no such file");
    return io_error("open " + path, errno);
  }
  std::string out;
  char chunk[1 << 16];
  auto off = static_cast<off_t>(from);
  for (;;) {
    const ssize_t r = ::pread(fd, chunk, sizeof chunk, off);
    if (r < 0) {
      if (errno == EINTR) continue;
      const int err = errno;
      ::close(fd);
      return io_error("read " + path, err);
    }
    if (r == 0) break;
    out.append(chunk, static_cast<size_t>(r));
    off += r;
  }
  ::close(fd);
  return out;
}

// Opens the segment an EventLog appends to, and marks it active with an advisory exclusive flock(2) held as long as
// the descriptor is open (released by close or rotation). rewrite_segment refuses a segment it cannot lock, so a
// purge never replaces a file under a running writer (whose later appends would go to the replaced inode and be
// lost). The mark is best effort: a failing flock does not stop the log.
Result<int> open_segment(const std::string& path) {
  const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
  if (fd < 0) return io_error("open " + path, errno);
  while (::flock(fd, LOCK_EX | LOCK_NB) != 0 && errno == EINTR) {
  }
  return fd;
}

int64_t mtime_ms(const struct stat& st) noexcept {
#if defined(__APPLE__)
  return static_cast<int64_t>(st.st_mtimespec.tv_sec) * 1000 + st.st_mtimespec.tv_nsec / 1'000'000;
#else
  return static_cast<int64_t>(st.st_mtim.tv_sec) * 1000 + st.st_mtim.tv_nsec / 1'000'000;
#endif
}

}  // namespace

// ------------------------------------------------------------------ EventLog

EventLog::EventLog(EvlogConfig cfg, uint64_t active, int fd, uint64_t size) noexcept
    : cfg_(std::move(cfg)), active_(active), fd_(fd), size_(size) {}

Result<std::unique_ptr<EventLog>> EventLog::open(const EvlogConfig& cfg) {
  if (cfg.dir.empty()) return Status(Code::Invalid, "evlog dir is empty");
  if (cfg.segment_bytes == 0) return Status(Code::Invalid, "evlog segment_bytes must be > 0");
  std::error_code ec;
  fs::create_directories(cfg.dir, ec);
  if (ec) return Status(Code::Io, "create " + cfg.dir + ": " + ec.message());

  Status cleaned = remove_rewrite_leftovers(cfg.dir);
  if (!cleaned.is_ok()) return cleaned;
  auto listed = list_segments(cfg.dir);
  if (!listed.is_ok()) return listed.status();
  const std::vector<uint64_t>& segs = listed.value();

  uint64_t active = 1;
  uint64_t size = 0;
  if (!segs.empty()) {
    const uint64_t last = segs.back();
    const std::string path = segment_path(cfg.dir, last);
    auto content = read_file_from(path, 0);
    if (!content.is_ok()) return content.status();
    const std::string& d = content.value();
    size_t off = 0;
    Parsed p{Parse::End, 0};
    for (;;) {
      p = parse_at(d.data(), d.size(), off, nullptr);
      if (p.kind != Parse::Ok) break;
      off = p.next;
    }
    if (p.kind == Parse::End) {
      active = last;
      size = d.size();
    } else if (next_valid_record(d.data(), d.size(), off + 1) < d.size()) {
      // Mid-file corruption: keep the evidence for the reader, continue in a fresh segment.
      if (last == UINT64_MAX) return Status(Code::Invalid, "evlog segment numbers exhausted");
      active = last + 1;
    } else {
      // Torn or CRC-failing tail: cut it away.
      if (::truncate(path.c_str(), static_cast<off_t>(off)) != 0) return io_error("truncate " + path, errno);
      active = last;
      size = off;
    }
  }
  const std::string path = segment_path(cfg.dir, active);
  auto fd = open_segment(path);
  if (!fd.is_ok()) return fd.status();
  if (size == 0) {
    Status s = fsync_fd(fd.value(), path);
    if (s.is_ok()) s = fsync_dir(cfg.dir);
    if (!s.is_ok()) {
      ::close(fd.value());
      return s;
    }
  }
  return std::unique_ptr<EventLog>(new EventLog(cfg, active, fd.value(), size));
}

EventLog::~EventLog() {
  (void)flush();
  std::lock_guard<std::mutex> lock(mu_);
  if (fd_ >= 0) ::close(fd_);
}

Status EventLog::write_out_locked() {
  // Bytes that reach the file leave buf_ even when a later write fails, so a retry continues exactly where
  // the file ends (no duplicated records). A failed write leaves a torn tail until the retry completes it;
  // if the process dies first, recovery removes it.
  size_t done = 0;
  Status s = Status::ok();
  while (done < buf_.size()) {
    const size_t want = buf_.size() - done;
    const ssize_t w = write_fn_ ? write_fn_(fd_, buf_.data() + done, want) : ::write(fd_, buf_.data() + done, want);
    if (w < 0) {
      if (errno == EINTR) continue;
      s = io_error("write", errno);
      break;
    }
    done += std::min(static_cast<size_t>(w), want);
  }
  buf_.erase(0, done);
  return s;
}

void EventLog::set_write_fn_for_testing(WriteFn fn) {
  std::lock_guard<std::mutex> lock(mu_);
  write_fn_ = std::move(fn);
}

void EventLog::set_sync_fn_for_testing(SyncFn fn) {
  std::lock_guard<std::mutex> lock(mu_);
  sync_fn_ = std::move(fn);
}

Status EventLog::rotate_locked() {
  Status s = write_out_locked();
  if (!s.is_ok()) return s;
  // Synced under mu_: a segment is whole on disk before the next one exists. This happens once per segment_bytes.
  s = sync_fn_ ? sync_fn_(fd_) : fsync_fd(fd_, segment_path(cfg_.dir, active_));
  if (!s.is_ok()) {
    ++rotate_sync_failures_;
    return s;
  }
  if (active_ == UINT64_MAX) return Status(Code::Invalid, "evlog segment numbers exhausted");
  const std::string path = segment_path(cfg_.dir, active_ + 1);
  auto fd = open_segment(path);
  if (!fd.is_ok()) return fd.status();
  ::close(fd_);
  fd_ = fd.value();
  active_ += 1;
  size_ = 0;
  return fsync_dir(cfg_.dir);
}

Status EventLog::append(uint8_t type, std::string_view json) {
  const uint64_t len = 1 + static_cast<uint64_t>(json.size());
  if (len > kMaxLen) return Status(Code::Invalid, "evlog record too large");
  const uint64_t rec = kHeader + len;

  std::lock_guard<std::mutex> lock(mu_);
  // Rotate when the active segment would exceed segment_bytes; an oversized record goes into an empty segment.
  if (size_ > 0 && size_ + rec > cfg_.segment_bytes) {
    Status s = rotate_locked();
    if (!s.is_ok()) return s;
  }
  const char t = static_cast<char>(type);
  uint32_t crc = crc32c(0, &t, 1);
  crc = crc32c(crc, json.data(), json.size());
  store_u32(buf_, static_cast<uint32_t>(len));
  store_u32(buf_, crc);
  buf_.push_back(t);
  buf_.append(json.data(), json.size());
  size_ += rec;
  if (buf_.size() >= kSpillBytes) return write_out_locked();
  return Status::ok();
}

Status EventLog::flush() {
  std::lock_guard<std::mutex> flushing(flush_mu_);
  int fd = -1;
  uint64_t failures_before = 0;
  std::string path;
  SyncFn sync;
  {
    std::lock_guard<std::mutex> lock(mu_);
    if (fd_ < 0) return Status(Code::Invalid, "evlog is closed");
    Status s = write_out_locked();
    if (!s.is_ok()) return s;
    path = segment_path(cfg_.dir, active_);
    // A duplicate, because a rotation may close fd_ while we sync. It shares the open file, so it also keeps the
    // active mark (flock) of a segment that is rotated meanwhile until the sync is done.
    fd = ::fcntl(fd_, F_DUPFD_CLOEXEC, 0);
    if (fd < 0) return sync_fn_ ? sync_fn_(fd_) : fsync_fd(fd_, path);  // no free descriptor: sync under mu_
    failures_before = rotate_sync_failures_;
    sync = sync_fn_;
  }
  // Without mu_: append() runs on the server's event loop and must not wait for the disk.
  Status s = sync ? sync(fd) : fsync_fd(fd, path);
  ::close(fd);
  if (!s.is_ok()) return s;
  // Linux reports a write-back error once per open file. A rotation that synced the same file meanwhile may have taken
  // the error that belongs to our records, so its failure is ours too.
  std::lock_guard<std::mutex> lock(mu_);
  if (rotate_sync_failures_ != failures_before) return Status(Code::Io, "fsync " + path + " failed while rotating");
  return Status::ok();
}

Status EventLog::delete_segments_before(int64_t unix_ms) {
  std::lock_guard<std::mutex> lock(mu_);  // keeps active_ stable while deleting
  auto listed = list_segments(cfg_.dir);
  if (!listed.is_ok()) return listed.status();
  for (uint64_t seg : listed.value()) {
    if (seg >= active_) continue;
    const std::string path = segment_path(cfg_.dir, seg);
    struct stat st {};
    if (::stat(path.c_str(), &st) != 0) {
      if (errno == ENOENT) continue;
      return io_error("stat " + path, errno);
    }
    if (mtime_ms(st) >= unix_ms) continue;
    if (::unlink(path.c_str()) != 0 && errno != ENOENT) return io_error("unlink " + path, errno);
  }
  return Status::ok();
}

uint64_t EventLog::active_segment() const {
  std::lock_guard<std::mutex> lock(mu_);
  return active_;
}

// ------------------------------------------------------------------ read_segment, rewrite_segment

Result<std::vector<EvRecord>> read_segment(const std::string& path, bool* corrupt) {
  if (corrupt != nullptr) *corrupt = false;
  auto content = read_file_from(path, 0);
  if (!content.is_ok()) return content.status();
  const std::string& d = content.value();
  uint64_t seg = 0;
  if (!parse_segment_name(fs::path(path).filename().string(), &seg)) seg = 0;
  std::vector<EvRecord> out;
  size_t off = 0;
  for (;;) {
    EvRecord rec{};
    const Parsed p = parse_at(d.data(), d.size(), off, &rec);
    if (p.kind == Parse::End) break;
    if (p.kind == Parse::Bad) {
      const size_t resync = next_valid_record(d.data(), d.size(), off + 1);
      if (resync >= d.size()) break;  // torn tail
      if (corrupt != nullptr) *corrupt = true;
      off = resync;
      continue;
    }
    rec.segment = seg;
    out.push_back(std::move(rec));
    off = p.next;
  }
  return out;
}

Status rewrite_segment(const std::string& path, const std::vector<uint64_t>& drop_offsets) {
  return rewrite_segment(path, drop_offsets, RewriteTestHooks{});
}

Status rewrite_segment(const std::string& path, const std::vector<uint64_t>& drop_offsets,
                       const RewriteTestHooks& hooks) {
  struct stat st {};
  if (::stat(path.c_str(), &st) != 0) {
    if (errno == ENOENT) return Status(Code::NotFound, "rewrite " + path + ": no such file");
    return io_error("stat " + path, errno);
  }
  // Refuse the active segment: an EventLog holds an exclusive flock on the file it appends to (open_segment). The
  // lock is held until this call returns, so a writer that opens the segment meanwhile does not get the mark.
  const int lock_fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
  if (lock_fd < 0) return io_error("open " + path, errno);
  struct LockGuard {
    int fd;
    ~LockGuard() { ::close(fd); }
  } lock_guard{lock_fd};
  for (;;) {
    if (::flock(lock_fd, LOCK_EX | LOCK_NB) == 0) break;
    if (errno == EINTR) continue;
    if (errno == EWOULDBLOCK) {
      return Status(Code::Invalid, "rewrite " + path + ": the segment is open for writing by an event log (active)");
    }
    return io_error("lock " + path, errno);
  }
  auto content = read_file_from(path, 0);
  if (!content.is_ok()) return content.status();
  const std::string& d = content.value();

  std::vector<uint64_t> drop(drop_offsets);
  std::sort(drop.begin(), drop.end());
  drop.erase(std::unique(drop.begin(), drop.end()), drop.end());

  // One pass over the records: copy the kept ones, remember every record start.
  std::string out;
  out.reserve(d.size());
  std::vector<uint64_t> starts;
  size_t off = 0;
  bool torn_tail = false;
  for (;;) {
    const Parsed p = parse_at(d.data(), d.size(), off, nullptr);
    if (p.kind == Parse::End) break;
    if (p.kind == Parse::Bad) {
      if (next_valid_record(d.data(), d.size(), off + 1) < d.size()) {
        return Status(Code::Corrupt, "evlog corrupt record in " + path + " at offset " + std::to_string(off));
      }
      torn_tail = true;  // nothing valid follows: recovery would cut it away, so the rewrite drops it too
      break;
    }
    starts.push_back(off);
    if (!std::binary_search(drop.begin(), drop.end(), static_cast<uint64_t>(off))) out.append(d, off, p.next - off);
    off = p.next;
  }
  for (uint64_t o : drop) {
    if (!std::binary_search(starts.begin(), starts.end(), o)) {
      return Status(Code::Invalid, "rewrite " + path + ": offset " + std::to_string(o) + " is not a record start");
    }
  }
  if (drop.empty() && !torn_tail) return Status::ok();

  const std::string tmp = path + kTmpSuffix;
  const fs::path parent = fs::path(path).parent_path();
  const std::string dir = parent.empty() ? std::string(".") : parent.string();
  const auto mode = static_cast<mode_t>(st.st_mode & 0777);
  const int fd = ::open(tmp.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, mode);
  if (fd < 0) return io_error("open " + tmp, errno);
  auto fail = [&](Status s) {
    ::close(fd);
    ::unlink(tmp.c_str());
    return s;
  };
  if (::fchmod(fd, mode) != 0) return fail(io_error("chmod " + tmp, errno));
  size_t done = 0;
  while (done < out.size()) {
    const size_t want = out.size() - done;
    const ssize_t w = hooks.write_fn ? hooks.write_fn(fd, out.data() + done, want) : ::write(fd, out.data() + done, want);
    if (w < 0) {
      if (errno == EINTR) continue;
      return fail(io_error("write " + tmp, errno));
    }
    done += std::min(static_cast<size_t>(w), want);
  }
  // Keep the old segment's times: retention deletes segments by mtime, and a purge must not extend their life.
#if defined(__APPLE__)
  const struct timespec times[2] = {st.st_atimespec, st.st_mtimespec};
#else
  const struct timespec times[2] = {st.st_atim, st.st_mtim};
#endif
  if (::futimens(fd, times) != 0) return fail(io_error("set times " + tmp, errno));
  auto crashed = [&](RewriteStep step) { return hooks.crash_at && hooks.crash_at(step); };
  if (crashed(RewriteStep::Written)) {
    ::close(fd);
    return Status(Code::Io, "simulated crash after write");
  }
  Status s = fsync_fd(fd, tmp);
  if (!s.is_ok()) return fail(s);
  if (crashed(RewriteStep::BeforeRename)) {
    ::close(fd);
    return Status(Code::Io, "simulated crash before rename");
  }
  if (::close(fd) != 0) {
    const int err = errno;
    ::unlink(tmp.c_str());
    return io_error("close " + tmp, err);
  }
  if (::rename(tmp.c_str(), path.c_str()) != 0) {
    const int err = errno;
    ::unlink(tmp.c_str());
    return io_error("rename " + tmp, err);
  }
  if (crashed(RewriteStep::Renamed)) return Status(Code::Io, "simulated crash after rename");
  return fsync_dir(dir);
}

// ------------------------------------------------------------------ EventLogReader

EventLogReader::EventLogReader(std::string dir, uint64_t from_segment) noexcept
    : dir_(std::move(dir)), from_segment_(from_segment) {}

Result<std::unique_ptr<EventLogReader>> EventLogReader::open(const std::string& dir, uint64_t from_segment) {
  std::error_code ec;
  if (!fs::is_directory(dir, ec)) return Status(Code::NotFound, "evlog dir not found: " + dir);
  return std::unique_ptr<EventLogReader>(new EventLogReader(dir, from_segment));
}

Status EventLogReader::refresh() {
  // Everything after pos_ is re-read, not appended to: a writer restart may have truncated a torn tail we
  // already hold and written new records in its place.
  const std::string path = segment_path(dir_, segment_);
  struct stat st {};
  if (::stat(path.c_str(), &st) != 0) {
    // A segment deleted by retention while we read it simply ends.
    return errno == ENOENT ? Status::ok() : io_error("stat " + path, errno);
  }
  const auto file_size = static_cast<uint64_t>(st.st_size);
  if (file_size < pos_) {
    // Truncated below records already returned: the writer continues from the new end.
    pos_ = static_cast<size_t>(file_size);
  }
  data_.resize(pos_);
  auto more = read_file_from(path, pos_);
  if (!more.is_ok()) {
    return more.status().code() == Code::NotFound ? Status::ok() : more.status();
  }
  data_ += more.value();
  return Status::ok();
}

Result<std::optional<EvRecord>> EventLogReader::next() {
  for (;;) {
    if (!have_segment_) {
      auto listed = list_segments(dir_);
      if (!listed.is_ok()) return listed.status();
      auto it = std::lower_bound(listed.value().begin(), listed.value().end(), from_segment_);
      if (it == listed.value().end()) return std::optional<EvRecord>();
      segment_ = *it;
      have_segment_ = true;
      data_.clear();
      pos_ = 0;
      Status s = refresh();
      if (!s.is_ok()) return s;
    }

    EvRecord rec{};
    Parsed p = parse_at(data_.data(), data_.size(), pos_, &rec);
    if (p.kind != Parse::Ok) {
      // Pick up bytes written since we last read, then parse again.
      Status s = refresh();
      if (!s.is_ok()) return s;
      p = parse_at(data_.data(), data_.size(), pos_, &rec);
    }
    if (p.kind == Parse::Ok) {
      rec.segment = segment_;
      pos_ = p.next;
      return std::optional<EvRecord>(std::move(rec));
    }
    const size_t resync = p.kind == Parse::Bad ? next_valid_record(data_.data(), data_.size(), pos_ + 1) : 0;
    if (p.kind == Parse::Bad && resync < data_.size()) {
      const size_t bad_at = pos_;
      pos_ = resync;  // resume at the next valid record
      return Status(Code::Corrupt, "evlog corrupt record in " + segment_name(segment_) + " at offset " +
                                       std::to_string(bad_at));
    }
    // End of this segment's valid data (End, or a bad tail). Move on if a later segment exists; otherwise
    // stay here so a growing active segment (or a tail being written) is picked up on the next call.
    auto listed = list_segments(dir_);
    if (!listed.is_ok()) return listed.status();
    auto it = std::upper_bound(listed.value().begin(), listed.value().end(), segment_);
    if (it == listed.value().end()) return std::optional<EvRecord>();
    // A later segment exists, so the writer has finished this one. Read it once more: its last bytes may
    // have been written between our refresh and the listing.
    const size_t before = data_.size();
    Status s = refresh();
    if (!s.is_ok()) return s;
    if (data_.size() != before) continue;
    from_segment_ = *it;
    have_segment_ = false;
  }
}

}  // namespace epigram
