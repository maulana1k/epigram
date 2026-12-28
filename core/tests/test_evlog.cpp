#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <map>
#include <mutex>
#include <random>
#include <string>
#include <thread>
#include <vector>

#include "check.hpp"
#include "epigram/crc32c.hpp"
#include "epigram/evlog.hpp"

namespace fs = std::filesystem;
using epigram::EventLog;
using epigram::EventLogReader;
using epigram::EvlogConfig;
using epigram::EvRecord;

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size);  // core/fuzz/fuzz_evlog_recover.cpp

namespace {

// A fresh temporary directory, removed on scope exit.
struct TempDir {
  std::string path;
  TempDir() {
    std::string tmpl = (fs::temp_directory_path() / "epigram-evlog-XXXXXX").string();
    char* p = mkdtemp(tmpl.data());
    path = p != nullptr ? std::string(p) + "/log" : std::string();
  }
  ~TempDir() {
    std::error_code ec;
    if (!path.empty()) fs::remove_all(fs::path(path).parent_path(), ec);
  }
};

std::string seg_path(const std::string& dir, uint64_t seg) {
  char name[32];
  std::snprintf(name, sizeof name, "%010llu.evlog", static_cast<unsigned long long>(seg));
  return (fs::path(dir) / name).string();
}

std::unique_ptr<EventLog> open_log(const std::string& dir, uint64_t segment_bytes = 64ull << 20) {
  auto r = EventLog::open(EvlogConfig{dir, segment_bytes});
  return r.is_ok() ? std::move(r).value() : nullptr;
}

// Reads every record; stops at the first error (returned through ok=false).
std::vector<EvRecord> read_all(const std::string& dir, bool* ok, int* corrupt = nullptr) {
  std::vector<EvRecord> out;
  *ok = true;
  auto rr = EventLogReader::open(dir);
  if (!rr.is_ok()) {
    *ok = false;
    return out;
  }
  auto reader = std::move(rr).value();
  for (int guard = 0; guard < 10'000'000; ++guard) {
    auto n = reader->next();
    if (!n.is_ok()) {
      if (corrupt != nullptr && n.status().code() == epigram::Code::Corrupt) {
        ++*corrupt;
        continue;
      }
      *ok = false;
      break;
    }
    if (!n.value().has_value()) break;
    out.push_back(std::move(*n.value()));
  }
  return out;
}

std::string json_for(int i) { return "{\"i\":" + std::to_string(i) + ",\"pad\":\"" + std::string(static_cast<size_t>(i % 17), 'x') + "\"}"; }

}  // namespace

EPIGRAM_TEST(evlog_append_read_roundtrip) {
  TempDir t;
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    CHECK_EQ(log->active_segment(), uint64_t{1});
    for (int i = 0; i < 100; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
    CHECK(log->append(epigram::EV_KEY, "").is_ok());
    CHECK(log->flush().is_ok());
  }
  bool ok = false;
  auto recs = read_all(t.path, &ok);
  CHECK(ok);
  CHECK_EQ(recs.size(), size_t{101});
  uint64_t off = 0;
  for (int i = 0; i < 100; ++i) {
    CHECK_EQ(recs[static_cast<size_t>(i)].type, uint8_t{epigram::EV_REQUEST});
    CHECK_EQ(recs[static_cast<size_t>(i)].json, json_for(i));
    CHECK_EQ(recs[static_cast<size_t>(i)].segment, uint64_t{1});
    CHECK_EQ(recs[static_cast<size_t>(i)].offset, off);
    off += 9 + json_for(i).size();
  }
  CHECK_EQ(recs[100].type, uint8_t{epigram::EV_KEY});
  CHECK_EQ(recs[100].json, std::string());
  CHECK(!EventLogReader::open(t.path + "/missing").is_ok());
  CHECK(!EventLog::open(EvlogConfig{"", 1024}).is_ok());
}

EPIGRAM_TEST(evlog_rotation) {
  TempDir t;
  constexpr uint64_t kSeg = 256;
  {
    auto log = open_log(t.path, kSeg);
    CHECK(log != nullptr);
    for (int i = 0; i < 200; ++i) CHECK(log->append(epigram::EV_SYSTEM, json_for(i)).is_ok());
    CHECK(log->flush().is_ok());
    CHECK(log->active_segment() > uint64_t{10});
  }
  for (const auto& e : fs::directory_iterator(t.path)) CHECK(fs::file_size(e.path()) <= kSeg);
  bool ok = false;
  auto recs = read_all(t.path, &ok);
  CHECK(ok);
  CHECK_EQ(recs.size(), size_t{200});
  for (size_t i = 0; i < recs.size(); ++i) {
    CHECK_EQ(recs[i].json, json_for(static_cast<int>(i)));
    if (i > 0) CHECK(recs[i].segment >= recs[i - 1].segment);
  }
  CHECK(recs.back().segment > recs.front().segment);
  // Reopen continues in the last segment.
  auto log = open_log(t.path, kSeg);
  CHECK(log != nullptr);
  CHECK_EQ(log->active_segment(), recs.back().segment);
}

EPIGRAM_TEST(evlog_recovers_torn_tail) {
  TempDir t;
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    for (int i = 0; i < 10; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
    CHECK(log->flush().is_ok());
  }
  const std::string seg = seg_path(t.path, 1);
  const auto full = fs::file_size(seg);
  fs::resize_file(seg, full - 5);  // cut the last record mid-way
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    CHECK_EQ(log->active_segment(), uint64_t{1});
    CHECK_EQ(fs::file_size(seg), full - (9 + json_for(9).size()));  // torn record removed
    CHECK(log->append(epigram::EV_SYSTEM, "{\"after\":1}").is_ok());
    CHECK(log->flush().is_ok());
  }
  bool ok = false;
  auto recs = read_all(t.path, &ok);
  CHECK(ok);
  CHECK_EQ(recs.size(), size_t{10});
  for (int i = 0; i < 9; ++i) CHECK_EQ(recs[static_cast<size_t>(i)].json, json_for(i));
  CHECK_EQ(recs[9].json, std::string("{\"after\":1}"));
}

EPIGRAM_TEST(evlog_crc_mismatch_tail_dropped) {
  TempDir t;
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    for (int i = 0; i < 5; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
    CHECK(log->flush().is_ok());
  }
  const std::string seg = seg_path(t.path, 1);
  const auto full = fs::file_size(seg);
  {
    FILE* f = std::fopen(seg.c_str(), "r+b");
    CHECK(f != nullptr);
    std::fseek(f, static_cast<long>(full - 2), SEEK_SET);  // flip a byte inside the last record's json
    const int c = std::fgetc(f);
    std::fseek(f, static_cast<long>(full - 2), SEEK_SET);
    std::fputc(c ^ 0x5A, f);
    std::fclose(f);
  }
  bool ok = false;
  auto before = read_all(t.path, &ok);  // a bad tail is not Corrupt for the reader
  CHECK(ok);
  CHECK_EQ(before.size(), size_t{4});
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    CHECK_EQ(log->active_segment(), uint64_t{1});
    CHECK_EQ(fs::file_size(seg), full - (9 + json_for(4).size()));
  }
  // Mid-file corruption: a bad record followed by valid ones is reported, and open starts a new segment.
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    CHECK(log->append(epigram::EV_REQUEST, json_for(100)).is_ok());
    CHECK(log->flush().is_ok());
  }
  {
    FILE* f = std::fopen(seg.c_str(), "r+b");
    CHECK(f != nullptr);
    std::fseek(f, 9, SEEK_SET);  // first json byte of record 0
    std::fputc('#', f);
    std::fclose(f);
  }
  auto log = open_log(t.path);
  CHECK(log != nullptr);
  CHECK_EQ(log->active_segment(), uint64_t{2});
  int corrupt = 0;
  auto recs = read_all(t.path, &ok, &corrupt);
  CHECK(ok);
  CHECK_EQ(corrupt, 1);
  CHECK_EQ(recs.size(), size_t{4});  // records 1..3 and 100
  CHECK_EQ(recs.back().json, json_for(100));
}

EPIGRAM_TEST(evlog_delete_segments_before_keeps_active) {
  TempDir t;
  auto log = open_log(t.path, 128);
  CHECK(log != nullptr);
  for (int i = 0; i < 50; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
  CHECK(log->flush().is_ok());
  const uint64_t active = log->active_segment();
  CHECK(active > uint64_t{3});
  // Age every segment (the active one too) by one day.
  const auto day_ago = std::chrono::system_clock::now() - std::chrono::hours(24);
  const auto secs = std::chrono::duration_cast<std::chrono::seconds>(day_ago.time_since_epoch()).count();
  for (const auto& e : fs::directory_iterator(t.path)) {
    timeval tv[2] = {{static_cast<time_t>(secs), 0}, {static_cast<time_t>(secs), 0}};
    CHECK_EQ(utimes(e.path().c_str(), tv), 0);
  }
  // Segment 1 made recent again: it must survive.
  CHECK_EQ(utimes(seg_path(t.path, 1).c_str(), nullptr), 0);
  const auto hour_ago = std::chrono::system_clock::now() - std::chrono::hours(1);
  const int64_t cutoff = std::chrono::duration_cast<std::chrono::milliseconds>(hour_ago.time_since_epoch()).count();
  CHECK(log->delete_segments_before(cutoff).is_ok());
  std::vector<std::string> left;
  for (const auto& e : fs::directory_iterator(t.path)) left.push_back(e.path().filename().string());
  CHECK_EQ(left.size(), size_t{2});
  CHECK(fs::exists(seg_path(t.path, 1)));
  CHECK(fs::exists(seg_path(t.path, active)));
  CHECK(log->append(epigram::EV_REQUEST, "{}").is_ok());
  CHECK(log->flush().is_ok());
}

EPIGRAM_TEST(evlog_concurrent_appends) {
  TempDir t;
  {
    auto log = open_log(t.path, 1 << 20);
    CHECK(log != nullptr);
    std::vector<std::thread> threads;
    for (int th = 0; th < 4; ++th) {
      threads.emplace_back([&, th] {
        for (int i = 0; i < 10'000; ++i) {
          if (!log->append(epigram::EV_REQUEST, "{\"t\":" + std::to_string(th) + ",\"i\":" + std::to_string(i) + "}").is_ok()) return;
          if (i % 2500 == 0) (void)log->flush();
        }
      });
    }
    for (auto& th : threads) th.join();
    CHECK(log->flush().is_ok());
  }
  bool ok = false;
  auto recs = read_all(t.path, &ok);
  CHECK(ok);
  CHECK_EQ(recs.size(), size_t{40'000});
  int next[4] = {0, 0, 0, 0};  // per-thread order is preserved
  for (const auto& r : recs) {
    const int th = r.json[5] - '0';
    CHECK(th >= 0 && th < 4);
    CHECK_EQ(r.json, "{\"t\":" + std::to_string(th) + ",\"i\":" + std::to_string(next[th]) + "}");
    ++next[th];
  }
}

namespace {

// Holds a sync until open() is called. Gives up after 10 s, so that a regression fails instead of hanging.
struct Gate {
  std::mutex mu;
  std::condition_variable cv;
  bool reached = false;
  bool opened = false;
  bool pass() {
    std::unique_lock<std::mutex> lock(mu);
    reached = true;
    cv.notify_all();
    return cv.wait_for(lock, std::chrono::seconds(10), [this] { return opened; });
  }
  bool wait_reached() {
    std::unique_lock<std::mutex> lock(mu);
    return cv.wait_for(lock, std::chrono::seconds(10), [this] { return reached; });
  }
  void open() {
    std::lock_guard<std::mutex> lock(mu);
    opened = true;
    cv.notify_all();
  }
};

ino_t inode_of(int fd) {
  struct stat st {};
  return ::fstat(fd, &st) == 0 ? st.st_ino : 0;
}

ino_t inode_of(const std::string& path) {
  struct stat st {};
  return ::stat(path.c_str(), &st) == 0 ? st.st_ino : 0;
}

int lowest_free_fd() {
  const int fd = ::dup(0);
  if (fd >= 0) ::close(fd);
  return fd;
}

}  // namespace

EPIGRAM_TEST(evlog_append_does_not_wait_for_the_disk) {
  TempDir t;
  Gate gate;
  std::atomic<bool> in_time{false};
  auto log = open_log(t.path);  // after what the sync function uses: the destructor flushes
  CHECK(log != nullptr);
  CHECK(log->append(epigram::EV_REQUEST, json_for(0)).is_ok());
  log->set_sync_fn_for_testing([&](int) {
    in_time = gate.pass();
    return epigram::Status::ok();
  });
  epigram::Status flushed(epigram::Code::Invalid, "not run");
  std::thread flusher([&] { flushed = log->flush(); });
  const bool reached = gate.wait_reached();
  bool appended = true;
  for (int i = 1; i <= 100; ++i) appended = appended && log->append(epigram::EV_REQUEST, json_for(i)).is_ok();
  gate.open();
  flusher.join();
  CHECK(reached && appended);
  CHECK(flushed.is_ok());
  CHECK(in_time.load());  // false: the appends waited until the sync gave up
  log->set_sync_fn_for_testing(nullptr);
  CHECK(log->flush().is_ok());
  bool ok = false;
  CHECK_EQ(read_all(t.path, &ok).size(), size_t{101});
  CHECK(ok);
}

EPIGRAM_TEST(evlog_rotation_during_flush_syncs_the_right_file) {
  TempDir t;
  Gate gate;
  std::atomic<int> calls{0};
  std::atomic<ino_t> after{0};
  auto log = open_log(t.path, 4096);
  CHECK(log != nullptr);
  for (int i = 0; i < 5; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
  const std::string seg1 = seg_path(t.path, 1);
  const ino_t want = inode_of(seg1);
  log->set_sync_fn_for_testing([&](int fd) {
    if (calls++ == 0) {
      gate.pass();
      after = inode_of(fd);  // the rotation has closed the log's own descriptor by now
    }
    return epigram::Status::ok();
  });
  epigram::Status flushed(epigram::Code::Invalid, "not run");
  std::thread flusher([&] { flushed = log->flush(); });
  const bool reached = gate.wait_reached();
  const bool rotated = log->append(epigram::EV_REQUEST, std::string(5000, 'x')).is_ok();
  const uint64_t active = log->active_segment();
  // The flush still uses segment 1, so the segment keeps its active mark until the flush is done.
  const auto during = epigram::rewrite_segment(seg1, {0});
  gate.open();
  flusher.join();
  CHECK(reached && rotated);
  CHECK_EQ(active, uint64_t{2});
  CHECK(during.code() == epigram::Code::Invalid);
  CHECK(flushed.is_ok());
  CHECK(after.load() == want);
  CHECK_EQ(calls.load(), 2);  // the flush and the rotation
  CHECK(epigram::rewrite_segment(seg1, {0}).is_ok());
}

EPIGRAM_TEST(evlog_flushes_run_one_at_a_time) {
  TempDir t;
  std::atomic<int> now{0};
  std::atomic<int> most{0};
  std::atomic<int> syncs{0};
  auto log = open_log(t.path);
  CHECK(log != nullptr);
  log->set_sync_fn_for_testing([&](int) {
    const int k = ++now;
    if (k > most) most = k;
    std::this_thread::sleep_for(std::chrono::milliseconds(1));
    --now;
    ++syncs;
    return epigram::Status::ok();
  });
  std::vector<std::thread> threads;
  for (int th = 0; th < 4; ++th) {
    threads.emplace_back([&] {
      for (int i = 0; i < 10; ++i) (void)log->flush();
    });
  }
  for (auto& th : threads) th.join();
  CHECK_EQ(most.load(), 1);
  CHECK_EQ(syncs.load(), 40);  // a flush with nothing to write still syncs: an earlier one may have failed to
}

EPIGRAM_TEST(evlog_failed_sync_is_reported_and_retried) {
  TempDir t;
  Gate gate;
  const epigram::Status io(epigram::Code::Io, "fsync: simulated");
  std::atomic<int> calls{0};
  auto log = open_log(t.path, 4096);
  CHECK(log != nullptr);
  CHECK(log->append(epigram::EV_REQUEST, json_for(0)).is_ok());
  const int free_fd = lowest_free_fd();
  log->set_sync_fn_for_testing([&](int) { return calls++ < 50 ? io : epigram::Status::ok(); });
  for (int i = 0; i < 50; ++i) CHECK(log->flush().code() == epigram::Code::Io);
  CHECK(log->flush().is_ok());
  CHECK_EQ(calls.load(), 51);
  CHECK_EQ(lowest_free_fd(), free_fd);  // no descriptor is left open, also not after a failure

  // The sync of a rotation fails while a flush syncs the same file: the kernel may have given the error for the
  // flush's records to the rotation, so the flush must not report success.
  calls = 0;
  log->set_sync_fn_for_testing([&](int) {
    const int k = calls++;
    if (k == 0) gate.pass();
    return k == 1 ? io : epigram::Status::ok();
  });
  epigram::Status flushed = epigram::Status::ok();
  std::thread flusher([&] { flushed = log->flush(); });
  const bool reached = gate.wait_reached();
  const auto rotated = log->append(epigram::EV_REQUEST, std::string(5000, 'x'));
  gate.open();
  flusher.join();
  CHECK(reached);
  CHECK(rotated.code() == epigram::Code::Io);
  CHECK(flushed.code() == epigram::Code::Io);
  CHECK_EQ(log->active_segment(), uint64_t{1});
  CHECK(log->flush().is_ok());
  CHECK_EQ(lowest_free_fd(), free_fd);
}

EPIGRAM_TEST(evlog_flush_works_without_a_free_descriptor) {
  TempDir t;
  std::atomic<int> syncs{0};
  auto log = open_log(t.path);
  CHECK(log != nullptr);
  CHECK(log->append(epigram::EV_REQUEST, json_for(0)).is_ok());
  log->set_sync_fn_for_testing([&](int) {
    ++syncs;
    return epigram::Status::ok();
  });
  struct rlimit old {};
  CHECK_EQ(::getrlimit(RLIMIT_NOFILE, &old), 0);
  struct rlimit low = old;
  low.rlim_cur = static_cast<rlim_t>(lowest_free_fd());
  CHECK_EQ(::setrlimit(RLIMIT_NOFILE, &low), 0);
  const auto st = log->flush();
  CHECK_EQ(::setrlimit(RLIMIT_NOFILE, &old), 0);
  CHECK(st.is_ok());
  CHECK_EQ(syncs.load(), 1);
}

// Power loss model: only bytes that a sync covered survive. Whenever flush() returns Ok, a log that is cut back to
// those bytes must still hold every record appended before the call, also with rotations and other flushes running.
EPIGRAM_TEST(evlog_flush_ok_means_on_disk) {
  TempDir t;
  constexpr int kRecords = 6000;
  std::mutex mu;
  std::map<ino_t, off_t> durable;  // guarded by mu
  std::atomic<int> appended{0};
  std::atomic<int> checks{0};
  std::atomic<int> lost{0};
  std::atomic<int> failures{0};
  auto log = open_log(t.path, 4096);
  CHECK(log != nullptr);
  log->set_sync_fn_for_testing([&](int fd) {
    struct stat st {};
    if (::fstat(fd, &st) != 0) return epigram::Status(epigram::Code::Io, "fstat");
    std::this_thread::sleep_for(std::chrono::microseconds(200));  // the disk takes time; later writes are not covered
    std::lock_guard<std::mutex> lock(mu);
    off_t& size = durable[st.st_ino];
    size = std::max(size, st.st_size);
    return epigram::Status::ok();
  });
  std::thread writer([&] {
    for (int i = 0; i < kRecords; ++i) {
      if (!log->append(epigram::EV_REQUEST, json_for(i)).is_ok()) ++failures;
      appended = i + 1;
      if (i % 16 == 0) std::this_thread::sleep_for(std::chrono::microseconds(100));
    }
  });
  std::vector<std::thread> flushers;
  for (int th = 0; th < 2; ++th) {
    flushers.emplace_back([&] {
      for (bool last = false; !last;) {
        const int before = appended;
        last = before == kRecords;
        if (!log->flush().is_ok()) ++failures;
        std::map<ino_t, off_t> disk;
        {
          std::lock_guard<std::mutex> lock(mu);
          disk = durable;
        }
        int found = 0;
        for (uint64_t seg = 1; fs::exists(seg_path(t.path, seg)); ++seg) {
          const std::string path = seg_path(t.path, seg);
          const auto it = disk.find(inode_of(path));
          if (it == disk.end()) break;
          auto recs = epigram::read_segment(path, nullptr);
          if (!recs.is_ok()) break;
          for (const auto& r : recs.value()) {
            if (static_cast<off_t>(r.offset + 9 + r.json.size()) > it->second) break;
            if (r.json != json_for(found)) break;
            ++found;
          }
        }
        if (found < before) ++lost;
        ++checks;
      }
    });
  }
  writer.join();
  for (auto& th : flushers) th.join();
  CHECK_EQ(failures.load(), 0);
  CHECK_EQ(lost.load(), 0);
  CHECK(checks.load() > 10);
  CHECK(log->active_segment() > uint64_t{20});
}

EPIGRAM_TEST(evlog_fuzz_recover_smoke) {
  // Runs the libFuzzer entry point on deterministic inputs so the recovery path is exercised under
  // ASan/UBSan even where -fsanitize=fuzzer is unavailable.
  TempDir t;
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    for (int i = 0; i < 20; ++i) CHECK(log->append(static_cast<uint8_t>(i % 4), json_for(i)).is_ok());
    CHECK(log->flush().is_ok());
  }
  std::string valid;
  {
    FILE* f = std::fopen(seg_path(t.path, 1).c_str(), "rb");
    CHECK(f != nullptr);
    int c;
    while ((c = std::fgetc(f)) != EOF) valid.push_back(static_cast<char>(c));
    std::fclose(f);
  }
  std::mt19937 rng(12345);
  for (int iter = 0; iter < 300; ++iter) {
    std::string in = valid;
    const int edits = 1 + static_cast<int>(rng() % 6);
    for (int e = 0; e < edits && !in.empty(); ++e) {
      const size_t at = rng() % in.size();
      switch (rng() % 3) {
        case 0: in[at] = static_cast<char>(rng() & 0xFF); break;
        case 1: in.resize(at); break;
        default: in.insert(at, 1, static_cast<char>(rng() & 0xFF)); break;
      }
    }
    LLVMFuzzerTestOneInput(reinterpret_cast<const uint8_t*>(in.data()), in.size());
  }
  std::string random(4096, '\0');
  for (auto& ch : random) ch = static_cast<char>(rng() & 0xFF);
  LLVMFuzzerTestOneInput(reinterpret_cast<const uint8_t*>(random.data()), random.size());
  LLVMFuzzerTestOneInput(nullptr, 0);
}

namespace {

// Byte offset of record i when records json_for(0..) were appended into one segment.
uint64_t offset_of(int i) {
  uint64_t off = 0;
  for (int k = 0; k < i; ++k) off += 9 + json_for(k).size();
  return off;
}

void poke(const std::string& path, uint64_t at, unsigned char value) {
  FILE* f = std::fopen(path.c_str(), "r+b");
  if (f == nullptr) return;
  std::fseek(f, static_cast<long>(at), SEEK_SET);
  std::fputc(value, f);
  std::fclose(f);
}

}  // namespace

EPIGRAM_TEST(evlog_short_write_then_failure_retry_keeps_records_once) {
  TempDir t;
  const std::string seg = seg_path(t.path, 1);
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    for (int i = 0; i < 50; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
    int calls = 0;
    log->set_write_fn_for_testing([&calls](int fd, const char* p, size_t n) -> ssize_t {
      if (calls++ == 0) return ::write(fd, p, n / 2);  // short write: half the buffer reaches the file
      errno = ENOSPC;                                   // then the disk is full
      return -1;
    });
    CHECK(!log->flush().is_ok());
    CHECK_EQ(calls, 2);
    log->set_write_fn_for_testing(nullptr);
    CHECK(log->flush().is_ok());  // retry writes only the rest
    CHECK(log->append(epigram::EV_REQUEST, json_for(50)).is_ok());
    CHECK(log->flush().is_ok());
  }
  const auto size = fs::file_size(seg);
  CHECK_EQ(size, offset_of(51));
  bool ok = false;
  int corrupt = 0;
  auto recs = read_all(t.path, &ok, &corrupt);
  CHECK(ok);
  CHECK_EQ(corrupt, 0);
  CHECK_EQ(recs.size(), size_t{51});
  for (int i = 0; i < 51; ++i) CHECK_EQ(recs[static_cast<size_t>(i)].json, json_for(i));
  auto log = open_log(t.path);  // recovery keeps everything that was flushed
  CHECK(log != nullptr);
  CHECK_EQ(log->active_segment(), uint64_t{1});
  CHECK_EQ(fs::file_size(seg), size);
}

EPIGRAM_TEST(evlog_corrupt_length_mid_file_keeps_later_records) {
  TempDir t;
  constexpr int kN = 1000;
  constexpr int kBad = 500;
  const std::string seg = seg_path(t.path, 1);
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    for (int i = 0; i < kN; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
    CHECK(log->flush().is_ok());
  }
  const auto full = fs::file_size(seg);
  poke(seg, offset_of(kBad) + 3, 0x7F);  // high byte of record 500's length: far beyond the file end

  auto check_reader = [&](size_t extra) -> bool {
    bool ok = false;
    int corrupt = 0;
    auto recs = read_all(t.path, &ok, &corrupt);
    if (!ok || corrupt != 1 || recs.size() != static_cast<size_t>(kN - 1) + extra) return false;
    for (int i = 0; i < kN - 1; ++i) {
      const int want = i < kBad ? i : i + 1;
      if (recs[static_cast<size_t>(i)].json != json_for(want)) return false;
    }
    return true;
  };
  CHECK(check_reader(0));  // reader: Corrupt once, then resyncs by byte scan
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    CHECK_EQ(log->active_segment(), uint64_t{2});  // mid-file corruption: segment kept, new segment
    CHECK_EQ(fs::file_size(seg), full);
    CHECK(log->append(epigram::EV_SYSTEM, json_for(kN)).is_ok());
    CHECK(log->flush().is_ok());
  }
  CHECK(check_reader(1));
}

EPIGRAM_TEST(evlog_reader_follows_writer_restart_that_truncated_tail) {
  TempDir t;
  const std::string seg = seg_path(t.path, 1);
  {
    auto log = open_log(t.path);
    CHECK(log != nullptr);
    for (int i = 0; i < 10; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
    CHECK(log->flush().is_ok());
  }
  {
    // A crash mid-write: a header claiming 1000 bytes followed by 20 of them.
    FILE* f = std::fopen(seg.c_str(), "ab");
    CHECK(f != nullptr);
    const unsigned char hdr[8] = {0xE8, 0x03, 0, 0, 1, 2, 3, 4};
    std::fwrite(hdr, 1, sizeof hdr, f);
    const std::string junk(20, 'j');
    std::fwrite(junk.data(), 1, junk.size(), f);
    std::fclose(f);
  }
  auto rr = EventLogReader::open(t.path);
  CHECK(rr.is_ok());
  auto reader = std::move(rr).value();
  for (int i = 0; i < 10; ++i) {
    auto n = reader->next();
    CHECK(n.is_ok() && n.value().has_value());
    CHECK_EQ(n.value()->json, json_for(i));
  }
  auto end = reader->next();
  CHECK(end.is_ok() && !end.value().has_value());  // torn tail: wait for more
  {
    auto log = open_log(t.path);  // restart truncates the torn tail, then appends
    CHECK(log != nullptr);
    CHECK_EQ(log->active_segment(), uint64_t{1});
    for (int i = 100; i < 103; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
    CHECK(log->flush().is_ok());
  }
  for (int i = 100; i < 103; ++i) {
    auto n = reader->next();
    CHECK(n.is_ok() && n.value().has_value());
    CHECK_EQ(n.value()->json, json_for(i));
  }
  end = reader->next();
  CHECK(end.is_ok() && !end.value().has_value());
}

// ------------------------------------------------------------------ rewrite_segment (tenant purge)

namespace {

std::string file_bytes(const std::string& path) {
  std::string out;
  FILE* f = std::fopen(path.c_str(), "rb");
  if (f == nullptr) return out;
  int c;
  while ((c = std::fgetc(f)) != EOF) out.push_back(static_cast<char>(c));
  std::fclose(f);
  return out;
}

// Writes records json_for(0..n) into segment 1 and closes the log.
bool write_closed_segment(const std::string& dir, int n) {
  auto log = open_log(dir);
  if (log == nullptr) return false;
  for (int i = 0; i < n; ++i) {
    if (!log->append(epigram::EV_REQUEST, json_for(i)).is_ok()) return false;
  }
  return log->flush().is_ok();
}

// Offsets of records whose index is a multiple of 3.
std::vector<uint64_t> every_third(int n) {
  std::vector<uint64_t> out;
  for (int i = 0; i < n; i += 3) out.push_back(offset_of(i));
  return out;
}

// True when the log reads back exactly json_for(i) for every i in [0, n) with keep(i).
template <class Keep>
bool reads_exactly(const std::string& dir, int n, Keep keep) {
  bool ok = false;
  int corrupt = 0;
  auto recs = read_all(dir, &ok, &corrupt);
  if (!ok || corrupt != 0) return false;
  size_t at = 0;
  for (int i = 0; i < n; ++i) {
    if (!keep(i)) continue;
    if (at >= recs.size() || recs[at].json != json_for(i)) return false;
    ++at;
  }
  return at == recs.size();
}

bool not_third(int i) { return i % 3 != 0; }
bool all(int) { return true; }

void set_old_mtime(const std::string& path) {
  struct timeval tv[2] = {{1'000'000'000, 0}, {1'000'000'000, 0}};  // 2001-09-09
  ::utimes(path.c_str(), tv);
}

}  // namespace

EPIGRAM_TEST(evlog_rewrite_segment_drops_offsets) {
  TempDir t;
  constexpr int kN = 40;
  CHECK(write_closed_segment(t.path, kN));
  const std::string seg = seg_path(t.path, 1);
  ::chmod(seg.c_str(), 0600);
  set_old_mtime(seg);
  auto drop = every_third(kN);
  std::reverse(drop.begin(), drop.end());  // order and duplicates do not matter
  drop.push_back(offset_of(0));
  CHECK(epigram::rewrite_segment(seg, drop).is_ok());
  CHECK(reads_exactly(t.path, kN, not_third));
  uint64_t want = 0;
  for (int i = 0; i < kN; ++i) want += not_third(i) ? 9 + json_for(i).size() : 0;
  CHECK_EQ(fs::file_size(seg), want);
  struct stat st {};
  CHECK(::stat(seg.c_str(), &st) == 0);
  CHECK_EQ(static_cast<unsigned>(st.st_mode & 0777), 0600u);
#if defined(__APPLE__)
  CHECK_EQ(st.st_mtimespec.tv_sec, 1'000'000'000);  // retention age unchanged
#else
  CHECK_EQ(st.st_mtim.tv_sec, 1'000'000'000);
#endif
  CHECK(!fs::exists(seg + ".tmp"));
  // Retention still sees the segment as old once a newer one exists.
  auto log = open_log(t.path, 1);  // segment_bytes 1: the next append rotates
  CHECK(log != nullptr);
  CHECK(log->append(epigram::EV_SYSTEM, "{}").is_ok());
  CHECK(log->flush().is_ok());
  CHECK(log->delete_segments_before(1'500'000'000'000).is_ok());  // cutoff in 2017
  CHECK(!fs::exists(seg));
}

EPIGRAM_TEST(evlog_rewrite_rejects_non_record_offset) {
  TempDir t;
  CHECK(write_closed_segment(t.path, 10));
  const std::string seg = seg_path(t.path, 1);
  const std::string before = file_bytes(seg);
  for (uint64_t bad : {offset_of(3) + 1, uint64_t{1}, offset_of(10), offset_of(10) + 100}) {
    epigram::Status s = epigram::rewrite_segment(seg, {offset_of(2), bad});
    CHECK(s.code() == epigram::Code::Invalid);
    CHECK(file_bytes(seg) == before);
    CHECK(!fs::exists(seg + ".tmp"));
  }
  CHECK(epigram::rewrite_segment(seg_path(t.path, 7), {}).code() == epigram::Code::NotFound);
  CHECK(epigram::rewrite_segment(seg, {}).is_ok());  // nothing to drop: no write
  CHECK(file_bytes(seg) == before);
}

EPIGRAM_TEST(evlog_rewrite_corrupt_segment_left_unchanged) {
  TempDir t;
  constexpr int kN = 30;
  CHECK(write_closed_segment(t.path, kN));
  const std::string seg = seg_path(t.path, 1);
  poke(seg, offset_of(10) + 12, 'Z');  // a byte of record 10's JSON: CRC fails, valid records follow
  const std::string before = file_bytes(seg);
  epigram::Status s = epigram::rewrite_segment(seg, {offset_of(20)});
  CHECK(s.code() == epigram::Code::Corrupt);
  CHECK(file_bytes(seg) == before);
  CHECK(!fs::exists(seg + ".tmp"));
}

EPIGRAM_TEST(evlog_rewrite_drops_torn_tail) {
  TempDir t;
  CHECK(write_closed_segment(t.path, 10));
  const std::string seg = seg_path(t.path, 1);
  {
    FILE* f = std::fopen(seg.c_str(), "ab");
    CHECK(f != nullptr);
    const unsigned char hdr[8] = {0xE8, 0x03, 0, 0, 1, 2, 3, 4};  // claims 1000 bytes, 5 follow
    std::fwrite(hdr, 1, sizeof hdr, f);
    std::fwrite("jjjjj", 1, 5, f);
    std::fclose(f);
  }
  CHECK(epigram::rewrite_segment(seg, {offset_of(4)}).is_ok());
  CHECK(reads_exactly(t.path, 10, [](int i) { return i != 4; }));
  CHECK_EQ(fs::file_size(seg), offset_of(10) - (9 + json_for(4).size()));
  CHECK(epigram::rewrite_segment(seg, {offset_of(4)}).is_ok());  // offsets of the current file: now record 5
  CHECK(reads_exactly(t.path, 10, [](int i) { return i != 4 && i != 5; }));
}

EPIGRAM_TEST(evlog_rewrite_every_record_leaves_empty_segment) {
  TempDir t;
  constexpr int kN = 5;
  CHECK(write_closed_segment(t.path, kN));
  const std::string seg = seg_path(t.path, 1);
  std::vector<uint64_t> drop;
  for (int i = 0; i < kN; ++i) drop.push_back(offset_of(i));
  CHECK(epigram::rewrite_segment(seg, drop).is_ok());
  CHECK_EQ(fs::file_size(seg), uint64_t{0});
  CHECK(reads_exactly(t.path, kN, [](int) { return false; }));
  auto log = open_log(t.path);  // a writer continues in the empty segment
  CHECK(log != nullptr);
  CHECK_EQ(log->active_segment(), uint64_t{1});
  CHECK(log->append(epigram::EV_REQUEST, json_for(0)).is_ok());
  CHECK(log->flush().is_ok());
  CHECK(reads_exactly(t.path, 1, all));
}

namespace {

// Runs a rewrite that "crashes" at step, then checks the segment is whole (old or new), recovery, and re-run.
bool crash_case(epigram::RewriteStep step, bool expect_new, bool expect_tmp) {
  TempDir t;
  constexpr int kN = 30;
  if (!write_closed_segment(t.path, kN)) return false;
  const std::string seg = seg_path(t.path, 1);
  const std::string old_bytes = file_bytes(seg);
  epigram::RewriteTestHooks hooks;
  hooks.crash_at = [step](epigram::RewriteStep at) { return at == step; };
  epigram::Status s = epigram::rewrite_segment(seg, every_third(kN), hooks);
  if (s.is_ok() || s.code() != epigram::Code::Io) return false;
  if (fs::exists(seg + ".tmp") != expect_tmp) return false;
  if (expect_new ? !reads_exactly(t.path, kN, not_third) : file_bytes(seg) != old_bytes) return false;
  // The reader ignores the leftover; the writer's recovery deletes it.
  if (!reads_exactly(t.path, kN, expect_new ? not_third : all)) return false;
  {
    auto log = open_log(t.path);
    if (log == nullptr || fs::exists(seg + ".tmp")) return false;
  }
  if (expect_new) return true;
  // Re-running the purge after the crash completes it (same offsets: the old segment is still in place).
  if (expect_tmp) {
    std::FILE* f = std::fopen((seg + ".tmp").c_str(), "wb");  // a leftover from a crash, written over
    if (f == nullptr) return false;
    std::fputs("leftover garbage", f);
    std::fclose(f);
  }
  if (!epigram::rewrite_segment(seg, every_third(kN)).is_ok()) return false;
  return reads_exactly(t.path, kN, not_third) && !fs::exists(seg + ".tmp");
}

}  // namespace

EPIGRAM_TEST(evlog_rewrite_crash_after_write_keeps_old_segment) {
  CHECK(crash_case(epigram::RewriteStep::Written, /*expect_new=*/false, /*expect_tmp=*/true));
}

EPIGRAM_TEST(evlog_rewrite_crash_before_rename_keeps_old_segment) {
  CHECK(crash_case(epigram::RewriteStep::BeforeRename, /*expect_new=*/false, /*expect_tmp=*/true));
}

EPIGRAM_TEST(evlog_rewrite_crash_after_rename_before_dir_fsync_has_new_segment) {
  CHECK(crash_case(epigram::RewriteStep::Renamed, /*expect_new=*/true, /*expect_tmp=*/false));
}

EPIGRAM_TEST(evlog_rewrite_write_failure_removes_tmp) {
  TempDir t;
  constexpr int kN = 30;
  CHECK(write_closed_segment(t.path, kN));
  const std::string seg = seg_path(t.path, 1);
  const std::string before = file_bytes(seg);
  int calls = 0;
  epigram::RewriteTestHooks hooks;
  hooks.write_fn = [&calls](int fd, const char* p, size_t n) -> ssize_t {
    if (calls++ == 0) return ::write(fd, p, n / 2);  // short write, then the disk is full
    errno = ENOSPC;
    return -1;
  };
  epigram::Status s = epigram::rewrite_segment(seg, every_third(kN), hooks);
  CHECK(s.code() == epigram::Code::Io);
  CHECK_EQ(calls, 2);
  CHECK(file_bytes(seg) == before);
  CHECK(!fs::exists(seg + ".tmp"));
}

EPIGRAM_TEST(evlog_rewrite_distinct_segments_concurrently) {
  TempDir t;
  constexpr int kSegs = 4;
  constexpr int kN = 60;
  {
    auto log = open_log(t.path, offset_of(kN));  // exactly kN records per segment
    CHECK(log != nullptr);
    for (int s = 0; s < kSegs; ++s) {
      for (int i = 0; i < kN; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
    }
    CHECK(log->flush().is_ok());
  }
  std::vector<std::thread> threads;
  std::atomic<int> ok{0};
  for (int s = 1; s <= kSegs; ++s) {
    threads.emplace_back([&, s] {
      if (epigram::rewrite_segment(seg_path(t.path, static_cast<uint64_t>(s)), every_third(kN)).is_ok()) ++ok;
    });
  }
  for (auto& th : threads) th.join();
  CHECK_EQ(ok.load(), kSegs);
  bool good = false;
  auto recs = read_all(t.path, &good);
  CHECK(good);
  CHECK_EQ(recs.size(), static_cast<size_t>(kSegs * (kN - (kN + 2) / 3)));
}

EPIGRAM_TEST(evlog_read_segment_reports_corruption_and_resyncs) {
  TempDir t;
  constexpr int kN = 30;
  CHECK(write_closed_segment(t.path, kN));
  const std::string seg = seg_path(t.path, 1);
  bool corrupt = true;
  auto r = epigram::read_segment(seg, &corrupt);
  CHECK(r.is_ok());
  CHECK(!corrupt);
  CHECK_EQ(r.value().size(), static_cast<size_t>(kN));
  CHECK_EQ(r.value()[7].offset, offset_of(7));
  CHECK_EQ(r.value()[7].segment, uint64_t{1});
  CHECK_EQ(r.value()[7].json, json_for(7));
  poke(seg, offset_of(10) + 12, 'Z');
  {
    FILE* f = std::fopen(seg.c_str(), "ab");  // and a torn tail
    CHECK(f != nullptr);
    const char torn[8] = {0x40, 0, 0, 0, 't', 'o', 'r', 'n'};  // claims 64 bytes, 4 follow
    std::fwrite(torn, 1, sizeof torn, f);
    std::fclose(f);
  }
  r = epigram::read_segment(seg, &corrupt);
  CHECK(r.is_ok());
  CHECK(corrupt);
  CHECK_EQ(r.value().size(), static_cast<size_t>(kN - 1));
  CHECK_EQ(r.value()[10].json, json_for(11));
  CHECK(epigram::read_segment(seg_path(t.path, 9), &corrupt).status().code() == epigram::Code::NotFound);
}

EPIGRAM_TEST(evlog_rewrite_refuses_active_segment) {
  TempDir t;
  auto log = open_log(t.path, 4096);
  CHECK(log != nullptr);
  for (int i = 0; i < 5; ++i) CHECK(log->append(epigram::EV_REQUEST, json_for(i)).is_ok());
  CHECK(log->flush().is_ok());
  const std::string seg = seg_path(t.path, 1);
  const auto before = fs::file_size(seg);
  // The log appends to segment 1: a rewrite would replace the file under it, so it is refused.
  auto st = epigram::rewrite_segment(seg, {offset_of(0)});
  CHECK(st.code() == epigram::Code::Invalid);
  CHECK_EQ(fs::file_size(seg), before);
  CHECK(!fs::exists(seg + ".tmp"));
  // Once the log has moved on to segment 2, segment 1 is closed and may be rewritten; segment 2 may not.
  CHECK(log->append(epigram::EV_REQUEST, std::string(5000, 'x')).is_ok());  // larger than segment_bytes: rotates
  CHECK(log->flush().is_ok());
  CHECK_EQ(log->active_segment(), uint64_t{2});
  CHECK(epigram::rewrite_segment(seg, {offset_of(0)}).is_ok());
  CHECK(epigram::rewrite_segment(seg_path(t.path, 2), {0}).code() == epigram::Code::Invalid);
  // A closed log leaves no mark.
  log.reset();
  CHECK(epigram::rewrite_segment(seg_path(t.path, 2), {0}).is_ok());
}

EPIGRAM_TEST(evlog_resync_scan_is_linear_on_corrupt_bytes) {
  // 1 MiB of bytes whose length field claims about 557 KB at every fourth offset of its first half: a full CRC per
  // claim would read about 60 GB. The bounded scan must still find the valid record after the garbage.
  TempDir t;
  CHECK(write_closed_segment(t.path, 3));
  const std::string seg = seg_path(t.path, 1);
  std::string tail;
  for (size_t i = 0; i < (size_t{1} << 20) / 4; ++i) tail += std::string("\x80\x80\x08\x00", 4);
  const std::string json = json_for(42);
  const char type = static_cast<char>(epigram::EV_REQUEST);
  const auto len = static_cast<uint32_t>(1 + json.size());
  const uint32_t crc = epigram::crc32c(epigram::crc32c(0, &type, 1), json.data(), json.size());
  for (int i = 0; i < 4; ++i) tail.push_back(static_cast<char>((len >> (8 * i)) & 0xFFu));
  for (int i = 0; i < 4; ++i) tail.push_back(static_cast<char>((crc >> (8 * i)) & 0xFFu));
  tail.push_back(type);
  tail += json;
  {
    FILE* f = std::fopen(seg.c_str(), "ab");
    CHECK(f != nullptr);
    CHECK_EQ(std::fwrite(tail.data(), 1, tail.size(), f), tail.size());
    std::fclose(f);
  }
  const auto t0 = std::chrono::steady_clock::now();
  bool corrupt = false;
  auto r = epigram::read_segment(seg, &corrupt);
  const double secs = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
  CHECK(r.is_ok());
  CHECK(corrupt);
  CHECK_EQ(r.value().size(), size_t{4});
  CHECK_EQ(r.value()[3].json, json);
  CHECK_EQ(r.value()[3].offset, offset_of(3) + (size_t{1} << 20));
  CHECK(secs < 20.0);  // generous for sanitizer builds; the unbounded scan takes minutes
}
