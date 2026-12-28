// epigram::onnx::Backend: every ONNX Runtime call in epigram-core lives in this file.
//
// The library is opened with dlopen(RTLD_NOW | RTLD_LOCAL) from an absolute path the caller resolved (Python finds it
// in the onnxruntime wheel or takes [models.x] onnx_library); C++ never searches. The API table is pinned to
// ORT_API_VERSION of the vendored header (32). The library handle is never closed: a library that registers
// Objective-C classes is not unloaded on macOS anyway, and ONNX Runtime keeps process-wide state.
// Only functions of the stable C API are used (none the header marks experimental). CPU execution provider only:
// it is the default, so no Append call is made.
#include "onnx_backend.hpp"

#include <dlfcn.h>
#include <sys/stat.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <utility>

#include "onnxruntime_c_api.h"

namespace epigram::onnx {
namespace {

bool file_exists(const std::string& path) {
  struct stat st {};
  return ::stat(path.c_str(), &st) == 0 && S_ISREG(st.st_mode);
}

Status to_status(const OrtApi* api, OrtStatus* st, const char* what) {
  const OrtErrorCode code = api->GetErrorCode(st);
  std::string msg = std::string("onnxruntime ") + what + ": " + api->GetErrorMessage(st);
  api->ReleaseStatus(st);
  return Status(code == ORT_NO_SUCHFILE ? Code::NotFound : Code::Backend, std::move(msg));
}

// "1.32.0" -> (1, 32); (0, 0) when the string does not parse.
std::pair<long, long> parse_version(const char* v) {
  if (v == nullptr) return {0, 0};
  char* end = nullptr;
  const long major = std::strtol(v, &end, 10);
  if (end == v || *end != '.') return {0, 0};
  const char* rest = end + 1;
  const long minor = std::strtol(rest, &end, 10);
  if (end == rest) return {0, 0};
  return {major, minor};
}

bool to_dtype(ONNXTensorElementDataType t, DType* out) {
  switch (t) {
    case ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT: *out = DType::F32; return true;
    case ONNX_TENSOR_ELEMENT_DATA_TYPE_INT64: *out = DType::I64; return true;
    case ONNX_TENSOR_ELEMENT_DATA_TYPE_INT32: *out = DType::I32; return true;
    case ONNX_TENSOR_ELEMENT_DATA_TYPE_BOOL: *out = DType::Bool; return true;
    default: return false;
  }
}

ONNXTensorElementDataType to_ort(DType d) {
  switch (d) {
    case DType::F32: return ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT;
    case DType::I64: return ONNX_TENSOR_ELEMENT_DATA_TYPE_INT64;
    case DType::I32: return ONNX_TENSOR_ELEMENT_DATA_TYPE_INT32;
    case DType::Bool: return ONNX_TENSOR_ELEMENT_DATA_TYPE_BOOL;
  }
  return ONNX_TENSOR_ELEMENT_DATA_TYPE_UNDEFINED;
}

class Backend final : public BackendLike {
 public:
  Backend() = default;
  Backend(const Backend&) = delete;
  Backend& operator=(const Backend&) = delete;
  ~Backend() override {
    if (api_ == nullptr) return;
    if (mem_ != nullptr) api_->ReleaseMemoryInfo(mem_);
    if (session_ != nullptr) api_->ReleaseSession(session_);
    if (env_ != nullptr) api_->ReleaseEnv(env_);
    // lib_ stays open on purpose (see the file comment).
  }

  Status open(const OnnxConfig& cfg);
  const OnnxInfo& info() const override { return info_; }
  Result<std::vector<Tensor>> run(const std::vector<Tensor>& inputs) override;

 private:
  Status introspect();
  Result<TensorSpec> spec_of(OrtTypeInfo* ti, std::string name, const char* kind);

  void* lib_ = nullptr;
  const OrtApi* api_ = nullptr;
  OrtEnv* env_ = nullptr;
  OrtSession* session_ = nullptr;
  OrtMemoryInfo* mem_ = nullptr;
  OnnxInfo info_{};
  std::vector<std::string> in_names_, out_names_;
  std::vector<const char*> in_ptrs_, out_ptrs_;
};

#define EPIGRAM_ORT(expr, what)                              \
  do {                                                       \
    if (OrtStatus* epigram_st_ = (expr)) return to_status(api_, epigram_st_, what); \
  } while (0)

Status Backend::open(const OnnxConfig& cfg) {
  if (cfg.library_path.empty()) return Status(Code::NotFound, "no ONNX Runtime library path given");
  if (!file_exists(cfg.library_path)) {
    return Status(Code::NotFound, "ONNX Runtime library not found: " + cfg.library_path);
  }
  if (!file_exists(cfg.model_path)) return Status(Code::NotFound, "ONNX model not found: " + cfg.model_path);
  lib_ = ::dlopen(cfg.library_path.c_str(), RTLD_NOW | RTLD_LOCAL);
  if (lib_ == nullptr) {
    const char* e = ::dlerror();
    return Status(Code::Backend, std::string("cannot load ONNX Runtime library: ") + (e ? e : "unknown error"));
  }
  using GetApiBaseFn = const OrtApiBase* (*)();
  auto get_base = reinterpret_cast<GetApiBaseFn>(::dlsym(lib_, "OrtGetApiBase"));
  if (get_base == nullptr) {
    return Status(Code::NotFound, "not an ONNX Runtime library (no OrtGetApiBase): " + cfg.library_path);
  }
  const OrtApiBase* base = get_base();
  if (base == nullptr) return Status(Code::Backend, "OrtGetApiBase returned null");
  // Check the version first, so epigram's message comes before ONNX Runtime's own stderr line from GetApi.
  const char* version = base->GetVersionString();
  const auto [major, minor] = parse_version(version);
  if (major < 1 || (major == 1 && minor < ORT_API_VERSION)) {
    char buf[160];
    std::snprintf(buf, sizeof buf, "ONNX Runtime library %s is too old: epigram needs 1.%d or newer (API version %d)",
                  version ? version : "(unknown)", ORT_API_VERSION, ORT_API_VERSION);
    return Status(Code::Backend, buf);
  }
  api_ = base->GetApi(ORT_API_VERSION);
  if (api_ == nullptr) {
    return Status(Code::Backend, std::string("ONNX Runtime library ") + (version ? version : "(unknown)") +
                                     " does not serve API version " + std::to_string(ORT_API_VERSION));
  }

  EPIGRAM_ORT(api_->CreateEnv(ORT_LOGGING_LEVEL_WARNING, "epigram", &env_), "CreateEnv");
  OrtSessionOptions* so = nullptr;
  EPIGRAM_ORT(api_->CreateSessionOptions(&so), "CreateSessionOptions");
  OrtStatus* st = api_->SetIntraOpNumThreads(so, cfg.threads);
  if (st == nullptr) st = api_->SetSessionGraphOptimizationLevel(so, ORT_ENABLE_ALL);
  if (st == nullptr) st = api_->CreateSession(env_, cfg.model_path.c_str(), so, &session_);
  api_->ReleaseSessionOptions(so);
  if (st != nullptr) return to_status(api_, st, "CreateSession");
  EPIGRAM_ORT(api_->CreateCpuMemoryInfo(OrtArenaAllocator, OrtMemTypeDefault, &mem_), "CreateCpuMemoryInfo");
  return introspect();
}

Result<TensorSpec> Backend::spec_of(OrtTypeInfo* ti, std::string name, const char* kind) {
  const OrtTensorTypeAndShapeInfo* tsi = nullptr;
  OrtStatus* st = api_->CastTypeInfoToTensorInfo(ti, &tsi);
  if (st != nullptr) return to_status(api_, st, "CastTypeInfoToTensorInfo");
  if (tsi == nullptr) return Status(Code::Backend, std::string(kind) + " '" + name + "' is not a tensor");
  ONNXTensorElementDataType et = ONNX_TENSOR_ELEMENT_DATA_TYPE_UNDEFINED;
  size_t ndim = 0;
  if ((st = api_->GetTensorElementType(tsi, &et)) != nullptr) return to_status(api_, st, "GetTensorElementType");
  if ((st = api_->GetDimensionsCount(tsi, &ndim)) != nullptr) return to_status(api_, st, "GetDimensionsCount");
  std::vector<int64_t> dims(ndim);
  if (ndim > 0 && (st = api_->GetDimensions(tsi, dims.data(), ndim)) != nullptr) {
    return to_status(api_, st, "GetDimensions");
  }
  for (auto& d : dims) {
    if (d < 0) d = -1;  // symbolic or unknown
  }
  DType dt{};
  if (!to_dtype(et, &dt)) {
    return Status(Code::Backend, std::string(kind) + " '" + name + "' has element type " +
                                     std::to_string(static_cast<int>(et)) +
                                     "; supported: float32, int64, int32, bool");
  }
  return TensorSpec{std::move(name), dt, std::move(dims)};
}

Status Backend::introspect() {
  OrtAllocator* alloc = nullptr;
  EPIGRAM_ORT(api_->GetAllocatorWithDefaultOptions(&alloc), "GetAllocatorWithDefaultOptions");
  for (int pass = 0; pass < 2; ++pass) {
    const bool is_in = pass == 0;
    size_t n = 0;
    EPIGRAM_ORT(is_in ? api_->SessionGetInputCount(session_, &n) : api_->SessionGetOutputCount(session_, &n),
                "SessionGetCount");
    for (size_t i = 0; i < n; ++i) {
      char* raw = nullptr;
      EPIGRAM_ORT(is_in ? api_->SessionGetInputName(session_, i, alloc, &raw)
                      : api_->SessionGetOutputName(session_, i, alloc, &raw),
                  "SessionGetName");
      std::string name(raw);
      (void)api_->AllocatorFree(alloc, raw);
      OrtTypeInfo* ti = nullptr;
      EPIGRAM_ORT(is_in ? api_->SessionGetInputTypeInfo(session_, i, &ti)
                      : api_->SessionGetOutputTypeInfo(session_, i, &ti),
                  "SessionGetTypeInfo");
      auto spec = spec_of(ti, name, is_in ? "input" : "output");
      api_->ReleaseTypeInfo(ti);
      if (!spec.is_ok()) return spec.status();
      (is_in ? info_.inputs : info_.outputs).push_back(std::move(spec).value());
      (is_in ? in_names_ : out_names_).push_back(std::move(name));
    }
  }
  if (info_.inputs.empty() || info_.outputs.empty()) {
    return Status(Code::Backend, "model must have at least one input and one output");
  }
  bool batchable = true;
  for (const auto* list : {&info_.inputs, &info_.outputs}) {
    for (const TensorSpec& s : *list) {
      if (s.shape.empty() || s.shape[0] != -1) batchable = false;
    }
  }
  info_.batchable = batchable;
  for (const auto& s : in_names_) in_ptrs_.push_back(s.c_str());
  for (const auto& s : out_names_) out_ptrs_.push_back(s.c_str());
  return Status::ok();
}

// Releases OrtValues on every exit path.
struct Values {
  const OrtApi* api;
  std::vector<OrtValue*> v;
  ~Values() {
    for (OrtValue* x : v) {
      if (x != nullptr) api->ReleaseValue(x);
    }
  }
};

Result<std::vector<Tensor>> Backend::run(const std::vector<Tensor>& inputs) {
  if (inputs.size() != in_ptrs_.size()) return Status(Code::Invalid, "wrong number of inputs");
  Values ins{api_, std::vector<OrtValue*>(inputs.size(), nullptr)};
  for (size_t i = 0; i < inputs.size(); ++i) {
    const Tensor& t = inputs[i];
    // ORT does not write to input buffers; the const_cast only satisfies the C signature.
    void* data = const_cast<char*>(t.data.data());
    EPIGRAM_ORT(api_->CreateTensorWithDataAsOrtValue(mem_, data, t.data.size(), t.shape.data(), t.shape.size(),
                                                     to_ort(t.dtype), &ins.v[i]),
                "CreateTensorWithDataAsOrtValue");
  }
  Values outs{api_, std::vector<OrtValue*>(out_ptrs_.size(), nullptr)};
  EPIGRAM_ORT(api_->Run(session_, nullptr, in_ptrs_.data(), ins.v.data(), ins.v.size(), out_ptrs_.data(),
                        out_ptrs_.size(), outs.v.data()),
              "Run");
  std::vector<Tensor> result;
  result.reserve(outs.v.size());
  for (size_t i = 0; i < outs.v.size(); ++i) {
    OrtTensorTypeAndShapeInfo* tsi = nullptr;
    EPIGRAM_ORT(api_->GetTensorTypeAndShape(outs.v[i], &tsi), "GetTensorTypeAndShape");
    ONNXTensorElementDataType et = ONNX_TENSOR_ELEMENT_DATA_TYPE_UNDEFINED;
    size_t ndim = 0;
    size_t count = 0;
    OrtStatus* st = api_->GetTensorElementType(tsi, &et);
    if (st == nullptr) st = api_->GetDimensionsCount(tsi, &ndim);
    std::vector<int64_t> dims(ndim);
    if (st == nullptr && ndim > 0) st = api_->GetDimensions(tsi, dims.data(), ndim);
    if (st == nullptr) st = api_->GetTensorShapeElementCount(tsi, &count);
    api_->ReleaseTensorTypeAndShapeInfo(tsi);
    if (st != nullptr) return to_status(api_, st, "output shape");
    DType dt{};
    if (!to_dtype(et, &dt)) return Status(Code::Backend, "output '" + out_names_[i] + "' has an unsupported dtype");
    Tensor out{dt, std::move(dims), {}};
    const size_t bytes = count * dtype_size(dt);
    if (bytes > 0) {
      void* p = nullptr;
      EPIGRAM_ORT(api_->GetTensorMutableData(outs.v[i], &p), "GetTensorMutableData");
      out.data.assign(static_cast<const char*>(p), bytes);
    }
    result.push_back(std::move(out));
  }
  return result;
}

#undef EPIGRAM_ORT

}  // namespace

Result<std::unique_ptr<BackendLike>> load_backend(const OnnxConfig& cfg) {
  auto b = std::make_unique<Backend>();
  Status st = b->open(cfg);
  if (!st.is_ok()) return st;
  return std::unique_ptr<BackendLike>(std::move(b));
}

}  // namespace epigram::onnx
