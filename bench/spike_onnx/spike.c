/* Spike: load ONNX Runtime with dlopen and run tiny_mlp.onnx through the C API.
 *
 * No link-time dependency on ORT: only the vendored header (include/, see fetch_headers.sh) and dlopen/dlsym.
 * Build: see build.sh. Usage:
 *   spike <libonnxruntime path> <model.onnx> <ref dir> [threads=0] [iters=2000]
 * Built with -DSPIKE_LIB it becomes libspike.dylib exporting spike_run() for the in-process coexistence test.
 */
#include <dlfcn.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#ifdef __APPLE__
#include <mach/mach.h>
#endif

#include "onnxruntime_c_api.h"

#define IN 4
#define OUT 3
#define MAXB 32

static double now_ms(void) {
#ifdef __APPLE__
  return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e6;  /* ns resolution; CLOCK_MONOTONIC is 1 us on macOS */
#endif
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return ts.tv_sec * 1e3 + ts.tv_nsec / 1e6;
}

static double rss_mb(void) {
#ifdef __APPLE__
  mach_task_basic_info_data_t info;
  mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
  if (task_info(mach_task_self(), MACH_TASK_BASIC_INFO, (task_info_t)&info, &count) != KERN_SUCCESS) return -1;
  return info.resident_size / (1024.0 * 1024.0);
#else
  return -1;
#endif
}

static const OrtApi* g;  /* spike only; epigram-core keeps this in the engine object (no global state rule) */

static int check(OrtStatus* st, const char* what) {
  if (!st) return 0;
  fprintf(stderr, "ORT error in %s: code %d: %s\n", what, (int)g->GetErrorCode(st), g->GetErrorMessage(st));
  g->ReleaseStatus(st);
  return 1;
}
#define CK(expr) do { if (check((expr), #expr)) return 1; } while (0)

static void make_input(float* x, int n) {  /* same formula as inputs() in make_fixture.py */
  for (int r = 0; r < n; r++)
    for (int c = 0; c < IN; c++) x[r * IN + c] = (float)(((r * 13 + c * 7) % 17 - 8) / 4.0);
}

static int load_ref(const char* dir, int n, float* out) {
  char path[4096];
  snprintf(path, sizeof path, "%s/ref_%d.bin", dir, n);
  FILE* f = fopen(path, "rb");
  if (!f) { fprintf(stderr, "cannot open %s\n", path); return 1; }
  size_t got = fread(out, sizeof(float), (size_t)n * OUT, f);
  fclose(f);
  return got == (size_t)n * OUT ? 0 : 1;
}

static int cmp_double(const void* a, const void* b) {
  double x = *(const double*)a, y = *(const double*)b;
  return (x > y) - (x < y);
}

#ifdef SPIKE_LIB
__attribute__((visibility("default"))) int spike_run(const char* lib, const char* model, const char* refdir,
                                                     int threads, int iters) {
#else
int main(int argc, char** argv) {
  if (argc < 4) {
    fprintf(stderr, "usage: %s <libonnxruntime> <model.onnx> <refdir> [threads] [iters]\n", argv[0]);
    return 2;
  }
  const char* lib = argv[1];
  const char* model = argv[2];
  const char* refdir = argv[3];
  int threads = argc > 4 ? atoi(argv[4]) : 0;
  int iters = argc > 5 ? atoi(argv[5]) : 2000;
#endif
  double rss0 = rss_mb();
  double t0 = now_ms();
  void* h = dlopen(lib, RTLD_NOW | RTLD_LOCAL);
  if (!h) { fprintf(stderr, "dlopen failed: %s\n", dlerror()); return 1; }
  typedef const OrtApiBase* (*GetApiBaseFn)(void);
  GetApiBaseFn get_base = (GetApiBaseFn)dlsym(h, "OrtGetApiBase");
  if (!get_base) { fprintf(stderr, "dlsym OrtGetApiBase failed: %s\n", dlerror()); return 1; }
  const OrtApiBase* base = get_base();
  double t1 = now_ms();
  printf("library version string: %s; header ORT_API_VERSION=%d\n", base->GetVersionString(), ORT_API_VERSION);

  /* API version negotiation: older versions must be served, newer ones refused with NULL. */
  printf("GetApi(1)=%s GetApi(20)=%s GetApi(%d)=%s GetApi(%d)=%s\n", base->GetApi(1) ? "ok" : "NULL",
         base->GetApi(20) ? "ok" : "NULL", ORT_API_VERSION, base->GetApi(ORT_API_VERSION) ? "ok" : "NULL",
         ORT_API_VERSION + 1, base->GetApi(ORT_API_VERSION + 1) ? "ok" : "NULL");
  g = base->GetApi(ORT_API_VERSION);
  if (!g) { fprintf(stderr, "library does not support API version %d\n", ORT_API_VERSION); return 1; }
  double rss1 = rss_mb();

  double t2 = now_ms();
  OrtEnv* env = NULL;
  CK(g->CreateEnv(ORT_LOGGING_LEVEL_WARNING, "epigram-t56", &env));
  OrtSessionOptions* so = NULL;
  CK(g->CreateSessionOptions(&so));
  CK(g->SetIntraOpNumThreads(so, threads));
  CK(g->SetSessionGraphOptimizationLevel(so, ORT_ENABLE_ALL));
  /* CPU execution provider is the default; no Append* call. */
  OrtSession* sess = NULL;
  CK(g->CreateSession(env, model, so, &sess));
  double t3 = now_ms();
  double rss2 = rss_mb();

  /* Error path: a missing model must come back as an OrtStatus, not a crash. */
  {
    OrtSession* bad = NULL;
    OrtStatus* st = g->CreateSession(env, "/nonexistent/model.onnx", so, &bad);
    printf("missing model -> %s code %d\n", st ? "status" : "NO STATUS", st ? (int)g->GetErrorCode(st) : -1);
    if (st) g->ReleaseStatus(st);
  }

  /* Introspection (what OnnxInfo needs). */
  OrtAllocator* alloc = NULL;
  CK(g->GetAllocatorWithDefaultOptions(&alloc));
  size_t nin = 0, nout = 0;
  CK(g->SessionGetInputCount(sess, &nin));
  CK(g->SessionGetOutputCount(sess, &nout));
  char* in_name = NULL;
  char* out_name = NULL;
  CK(g->SessionGetInputName(sess, 0, alloc, &in_name));
  CK(g->SessionGetOutputName(sess, 0, alloc, &out_name));
  OrtTypeInfo* ti = NULL;
  CK(g->SessionGetInputTypeInfo(sess, 0, &ti));
  const OrtTensorTypeAndShapeInfo* tsi = NULL;
  CK(g->CastTypeInfoToTensorInfo(ti, &tsi));
  ONNXTensorElementDataType et;
  size_t ndim = 0;
  int64_t dims[8];
  CK(g->GetTensorElementType(tsi, &et));
  CK(g->GetDimensionsCount(tsi, &ndim));
  CK(g->GetDimensions(tsi, dims, ndim));
  printf("inputs=%zu outputs=%zu input0=%s dtype=%d shape=[%lld,%lld] output0=%s\n", nin, nout, in_name, (int)et,
         (long long)dims[0], (long long)dims[1], out_name);
  g->ReleaseTypeInfo(ti);

  OrtMemoryInfo* mem = NULL;
  CK(g->CreateCpuMemoryInfo(OrtArenaAllocator, OrtMemTypeDefault, &mem));

  const char* in_names[1] = {in_name};
  const char* out_names[1] = {out_name};
  static float x[MAXB * IN], ref[MAXB * OUT];
  static double lat[100000];
  if (iters > 100000) iters = 100000;
  int batches[3] = {1, 8, 32};
  int failed = 0;
  for (int bi = 0; bi < 3; bi++) {
    int n = batches[bi];
    make_input(x, n);
    if (load_ref(refdir, n, ref)) return 1;
    int64_t shape[2] = {n, IN};
    OrtValue* in = NULL;
    CK(g->CreateTensorWithDataAsOrtValue(mem, x, sizeof(float) * n * IN, shape, 2,
                                         ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT, &in));
    /* correctness */
    OrtValue* out = NULL;
    CK(g->Run(sess, NULL, in_names, (const OrtValue* const*)&in, 1, out_names, 1, &out));
    float* y = NULL;
    CK(g->GetTensorMutableData(out, (void**)&y));
    double maxdiff = 0;
    for (int i = 0; i < n * OUT; i++) maxdiff = fmax(maxdiff, fabs((double)y[i] - ref[i]));
    g->ReleaseValue(out);
    /* latency: 50 warm-up runs, then iters timed runs (fresh output each run, as the engine would) */
    for (int i = 0; i < 50; i++) {
      out = NULL;
      CK(g->Run(sess, NULL, in_names, (const OrtValue* const*)&in, 1, out_names, 1, &out));
      g->ReleaseValue(out);
    }
    double sum = 0;
    for (int i = 0; i < iters; i++) {
      double a = now_ms();
      out = NULL;
      CK(g->Run(sess, NULL, in_names, (const OrtValue* const*)&in, 1, out_names, 1, &out));
      g->ReleaseValue(out);
      lat[i] = (now_ms() - a) * 1e3;
      sum += lat[i];
    }
    qsort(lat, (size_t)iters, sizeof(double), cmp_double);
    printf("batch %2d: max abs diff %.3g %s | mean %.2f us p50 %.2f us p99 %.2f us (%d runs)\n", n, maxdiff,
           maxdiff <= 1e-5 ? "OK" : "MISMATCH", sum / iters, lat[iters / 2], lat[(int)(iters * 0.99)], iters);
    if (maxdiff > 1e-5) failed = 1;
    g->ReleaseValue(in);
  }
  double rss3 = rss_mb();

  alloc->Free(alloc, in_name);
  alloc->Free(alloc, out_name);
  g->ReleaseMemoryInfo(mem);
  g->ReleaseSession(sess);
  g->ReleaseSessionOptions(so);
  g->ReleaseEnv(env);
  int dc = dlclose(h);

  printf("timing: dlopen+OrtGetApiBase %.2f ms | CreateEnv+CreateSession %.2f ms | total load %.2f ms\n", t1 - t0,
         t3 - t2, (t1 - t0) + (t3 - t2));
  printf("rss MB: start %.1f | after dlopen %.1f (+%.1f) | after session %.1f (+%.1f) | after runs %.1f (+%.1f "
         "total) | dlclose=%d\n",
         rss0, rss1, rss1 - rss0, rss2, rss2 - rss1, rss3, rss3 - rss0, dc);
  printf("RESULT %s\n", failed ? "FAIL" : "PASS");
  return failed;
}
