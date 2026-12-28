// Append-only segment event log.
// Segment files NNNNNNNNNN.evlog (10-digit zero padded, first segment 0000000001). Record:
//   u32 len (of type+json) | u32 crc32c(type+json) | u8 type | json        (integers little-endian)
// Thread-safety: EventLog is thread-safe. append() waits for another thread's flush() only while that flush writes the
// buffer out, never while it syncs the disk. An EventLogReader is used by one thread at a time; readers and a writer
// may run concurrently (a reader sees records once they are written out).
// rewrite_segment (tenant purge) has no shared state, but it must not run while an EventLog
// writes the same directory: callers hold the data directory lock exclusively (python/epigram/storage/lock.py).
#pragma once

#include <sys/types.h>

#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include "epigram/result.hpp"

namespace epigram {

struct EvlogConfig {
  std::string dir;
  uint64_t segment_bytes = 64ull << 20;
};

struct EvRecord {
  uint8_t type;
  std::string json;
  uint64_t segment;
  uint64_t offset;  // byte offset of the record header inside its segment file
};

enum EvType : uint8_t { EV_REQUEST = 1, EV_KEY = 2, EV_SYSTEM = 3 };

class EventLog {
 public:
  // Creates dir; recovers the last segment: a torn or CRC-failing tail record is truncated away. When a bad
  // record is followed by a valid one at any later byte offset (mid-file corruption, found by a byte scan) the
  // segment is left alone and a new one starts. Leftover NNNNNNNNNN.evlog.tmp files from an interrupted
  // rewrite_segment are deleted (the data directory lock guarantees no rewrite is running).
  static Result<std::unique_ptr<EventLog>> open(const EvlogConfig& cfg);
  ~EventLog();  // flushes (best effort)
  EventLog(const EventLog&) = delete;
  EventLog& operator=(const EventLog&) = delete;

  Status append(uint8_t type, std::string_view json);  // buffered
  // Write buffer + fsync. Ok: every record whose append() returned Ok before this call is on disk. Calls run one at a
  // time. Error: some of those records may not be on disk, and a later flush tries again.
  Status flush();
  Status delete_segments_before(int64_t unix_ms);       // by segment file mtime; never the active segment
  uint64_t active_segment() const;

  // Test-only fault injection: replaces ::write(2) for this log. An empty function restores ::write.
  using WriteFn = std::function<ssize_t(int fd, const char* p, size_t n)>;
  void set_write_fn_for_testing(WriteFn fn);
  // Test-only fault injection: replaces the fsync of a segment (not of the directory). An empty function restores it.
  using SyncFn = std::function<Status(int fd)>;
  void set_sync_fn_for_testing(SyncFn fn);

 private:
  EventLog(EvlogConfig cfg, uint64_t active, int fd, uint64_t size) noexcept;
  Status write_out_locked();               // write the buffer to the active file (no fsync)
  Status rotate_locked();                  // write out, fsync, close, start segment active_ + 1

  const EvlogConfig cfg_;
  std::mutex flush_mu_;  // held for a whole flush(), taken before mu_: one flush at a time, append() never takes it
  mutable std::mutex mu_;
  uint64_t active_;      // guarded by mu_
  int fd_;               // guarded by mu_
  uint64_t size_;        // bytes of the active segment, on disk plus buffered; guarded by mu_
  std::string buf_;      // not yet written to the file; guarded by mu_
  uint64_t rotate_sync_failures_ = 0;  // failed fsyncs in rotate_locked; guarded by mu_
  WriteFn write_fn_;     // guarded by mu_
  SyncFn sync_fn_;       // guarded by mu_
};

class EventLogReader {
 public:
  static Result<std::unique_ptr<EventLogReader>> open(const std::string& dir, uint64_t from_segment = 0);
  // nullopt at end (call again later to pick up new records); Corrupt status only for mid-file corruption.
  // After a Corrupt status the next call continues at the next byte offset holding a valid record.
  // A segment truncated under the reader (a writer restart cutting a torn tail) is re-read from the end of
  // the last record returned.
  Result<std::optional<EvRecord>> next();

 private:
  explicit EventLogReader(std::string dir, uint64_t from_segment) noexcept;
  Status refresh();  // re-read the current segment from pos_ (bytes after the last good record)

  std::string dir_;
  uint64_t from_segment_;
  bool have_segment_ = false;
  uint64_t segment_ = 0;
  std::string data_;  // bytes of the current segment read so far
  size_t pos_ = 0;
};

// Reads every valid record of one closed segment file (the purge scan). After a bad record that a valid one
// follows (mid-file corruption) the scan resyncs at the next valid record, as EventLogReader does, and sets
// *corrupt. A torn tail ends the scan. EvRecord::segment comes from the file name (0 if it is not a segment name).
Result<std::vector<EvRecord>> read_segment(const std::string& path, bool* corrupt);

// Rewrites one closed segment without the records at drop_offsets (EvRecord::offset values): writes
// <path>.tmp (same file mode and mtime as path, so retention by mtime is unchanged), fsyncs it (F_FULLFSYNC on
// macOS), renames it over path, fsyncs the directory. A crash at any step leaves either the old or the new
// segment whole; a leftover .tmp is harmless (readers ignore it, EventLog::open and the next rewrite replace it).
// Invalid if an offset is not a record start. Corrupt if the segment has mid-file corruption (a bad record
// followed by a valid one, the reader's definition); the file is left unchanged. A torn tail (a bad last record
// with no valid record after it) is dropped, as EventLog::open recovery would drop it. Nothing to drop and no
// torn tail: Ok without writing. Dropping every record leaves an empty segment file. Invalid, file unchanged, if
// the segment is an EventLog's active segment (the log holds an exclusive flock(2) on it while it appends there).
Status rewrite_segment(const std::string& path, const std::vector<uint64_t>& drop_offsets);

// Test-only fault injection for rewrite_segment.
enum class RewriteStep : uint8_t {
  Written,       // the new bytes are written to <path>.tmp, not yet fsynced
  BeforeRename,  // <path>.tmp is fsynced, not yet renamed
  Renamed,       // renamed over path, directory not yet fsynced
};
struct RewriteTestHooks {
  EventLog::WriteFn write_fn;                  // replaces ::write(2) for the .tmp file when set
  std::function<bool(RewriteStep)> crash_at;   // returning true simulates a crash: stop at once, no cleanup
};
Status rewrite_segment(const std::string& path, const std::vector<uint64_t>& drop_offsets,
                       const RewriteTestHooks& hooks);

}  // namespace epigram
