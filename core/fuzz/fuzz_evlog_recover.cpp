// libFuzzer target: the input becomes a segment file; the log is opened (recovery runs), one record is
// appended, and every record is read back. Must never crash, hang or trip a sanitizer.
// Built as `fuzz_evlog_recover` only when the compiler supports -fsanitize=fuzzer; also linked into
// epigram_core_tests, where evlog_fuzz_recover_smoke calls it.
#include <stdlib.h>
#include <unistd.h>

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <filesystem>
#include <string>

#include "epigram/evlog.hpp"

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) {
  namespace fs = std::filesystem;
  std::error_code ec;
  std::string tmpl = (fs::temp_directory_path(ec) / "epigram-fuzz-XXXXXX").string();
  if (mkdtemp(tmpl.data()) == nullptr) return 0;
  const std::string dir = tmpl;
  {
    FILE* f = std::fopen((fs::path(dir) / "0000000001.evlog").c_str(), "wb");
    if (f != nullptr) {
      if (size > 0) std::fwrite(data, 1, size, f);
      std::fclose(f);
    }
    auto log = epigram::EventLog::open(epigram::EvlogConfig{dir, 1 << 16});
    if (log.is_ok()) {
      (void)log.value()->append(epigram::EV_SYSTEM, "{\"fuzz\":true}");
      (void)log.value()->flush();
    }
    auto reader = epigram::EventLogReader::open(dir);
    if (reader.is_ok()) {
      // Each call either returns a record, ends, or skips past a corrupt record, so this terminates.
      for (size_t guard = 0; guard < size + 16; ++guard) {
        auto rec = reader.value()->next();
        if (rec.is_ok() && !rec.value().has_value()) break;
        if (!rec.is_ok() && rec.status().code() != epigram::Code::Corrupt) break;
      }
    }
  }
  fs::remove_all(dir, ec);
  return 0;
}
