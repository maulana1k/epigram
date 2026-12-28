#include "gguf_info.hpp"

#include <gguf.h>

#include <algorithm>
#include <filesystem>
#include <memory>
#include <optional>
#include <string>
#include <system_error>

namespace epigram::llm {
namespace {

struct GgufDeleter {
  void operator()(gguf_context* c) const noexcept { gguf_free(c); }
};

// Integer value of `key`, or the maximum element when the key holds an array (per-layer head counts).
std::optional<uint64_t> read_uint(const gguf_context* ctx, const std::string& key) {
  const int64_t id = gguf_find_key(ctx, key.c_str());
  if (id < 0) return std::nullopt;
  switch (gguf_get_kv_type(ctx, id)) {
    case GGUF_TYPE_UINT8: return gguf_get_val_u8(ctx, id);
    case GGUF_TYPE_UINT16: return gguf_get_val_u16(ctx, id);
    case GGUF_TYPE_UINT32: return gguf_get_val_u32(ctx, id);
    case GGUF_TYPE_UINT64: return gguf_get_val_u64(ctx, id);
    case GGUF_TYPE_INT8: return gguf_get_val_i8(ctx, id) < 0 ? 0 : gguf_get_val_i8(ctx, id);
    case GGUF_TYPE_INT16: return gguf_get_val_i16(ctx, id) < 0 ? 0 : gguf_get_val_i16(ctx, id);
    case GGUF_TYPE_INT32: return gguf_get_val_i32(ctx, id) < 0 ? 0 : static_cast<uint64_t>(gguf_get_val_i32(ctx, id));
    case GGUF_TYPE_INT64: return gguf_get_val_i64(ctx, id) < 0 ? 0 : static_cast<uint64_t>(gguf_get_val_i64(ctx, id));
    case GGUF_TYPE_ARRAY: {
      const size_t n = gguf_get_arr_n(ctx, id);
      const void* data = gguf_get_arr_data(ctx, id);
      if (n == 0 || data == nullptr) return std::nullopt;
      uint64_t best = 0;
      switch (gguf_get_arr_type(ctx, id)) {
        case GGUF_TYPE_UINT32:
          for (size_t i = 0; i < n; ++i) best = std::max<uint64_t>(best, static_cast<const uint32_t*>(data)[i]);
          return best;
        case GGUF_TYPE_INT32:
          for (size_t i = 0; i < n; ++i) {
            const int32_t v = static_cast<const int32_t*>(data)[i];
            best = std::max<uint64_t>(best, v < 0 ? 0 : static_cast<uint64_t>(v));
          }
          return best;
        default: return std::nullopt;
      }
    }
    default: return std::nullopt;
  }
}

}  // namespace

Result<GgufInfo> gguf_info(const std::string& path) {
  std::error_code ec;
  const auto size = std::filesystem::file_size(path, ec);
  if (ec) return Status(Code::NotFound, "cannot stat " + path + ": " + ec.message());

  gguf_init_params params{};
  params.no_alloc = true;  // metadata only
  params.ctx = nullptr;
  std::unique_ptr<gguf_context, GgufDeleter> ctx(gguf_init_from_file(path.c_str(), params));
  if (!ctx) return Status(Code::Invalid, "not a readable GGUF file: " + path);

  const int64_t arch_id = gguf_find_key(ctx.get(), "general.architecture");
  if (arch_id < 0 || gguf_get_kv_type(ctx.get(), arch_id) != GGUF_TYPE_STRING) {
    return Status(Code::Invalid, "GGUF file has no general.architecture: " + path);
  }
  const std::string arch = gguf_get_val_str(ctx.get(), arch_id);

  GgufInfo info;
  info.file_bytes = size;
  const auto layers = read_uint(ctx.get(), arch + ".block_count");
  const auto embd = read_uint(ctx.get(), arch + ".embedding_length");
  const auto heads = read_uint(ctx.get(), arch + ".attention.head_count");
  if (!layers || !embd || !heads || *heads == 0) {
    return Status(Code::Invalid, "GGUF file lacks block_count, embedding_length or attention.head_count: " + path);
  }
  info.n_layer = *layers;
  info.n_embd = *embd;
  info.n_head = *heads;
  info.n_head_kv = read_uint(ctx.get(), arch + ".attention.head_count_kv").value_or(*heads);
  info.n_embd_head_k = read_uint(ctx.get(), arch + ".attention.key_length").value_or(*embd / *heads);
  return info;
}

}  // namespace epigram::llm
