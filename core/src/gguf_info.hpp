// Private header: reads the few GGUF metadata fields `epigram build` needs to estimate memory.
// Kept apart from llama_backend.cpp; it only reads the file header (no tensor data is loaded).
#pragma once

#include <cstdint>
#include <string>

#include "epigram/result.hpp"

namespace epigram::llm {

struct GgufInfo {
  uint64_t n_layer = 0;
  uint64_t n_embd = 0;
  uint64_t n_head = 0;
  uint64_t n_head_kv = 0;
  uint64_t n_embd_head_k = 0;
  uint64_t file_bytes = 0;
};

// Invalid: not a GGUF file or the needed keys are missing. NotFound: no such file.
Result<GgufInfo> gguf_info(const std::string& path);

}  // namespace epigram::llm
