// Bindings for epigram::pii. Python offsets are str (code point) offsets; the C++ scanner works on
// UTF-8 bytes, so spans are converted here. A str holding lone surrogates is encoded with "surrogatepass", so every
// str can be scanned (a surrogate is three non-ASCII bytes: a boundary, never part of a match).
// Every function runs on the calling thread; the GIL is released for large inputs only.
// Also binds PiiStream (epigram::pii::StreamScanner) and, through epigram_bind_blocklist, the
// blocklist matcher.
#include <nanobind/nanobind.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/tuple.h>

#include <atomic>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <string_view>
#include <tuple>
#include <vector>

#include "epigram/pii.hpp"
#include "epigram/result.hpp"

namespace nb = nanobind;

namespace {

constexpr size_t kReleaseGilBytes = 64 * 1024;  // below this, releasing the GIL costs more than it saves

[[noreturn]] void raise_status(const epigram::Status& st) {
  nb::object cls = nb::module_::import_("epigram.errors").attr("CoreError");
  nb::object exc = cls(nb::str(st.message().c_str(), st.message().size()));
  exc.attr("code") = nb::str(epigram::code_name(st.code()));
  PyErr_SetObject(cls.ptr(), exc.ptr());
  throw nb::python_error();
}

// UTF-8 view of a str. keep holds the encoded bytes when the str's own UTF-8 cache cannot be used.
struct Utf8 {
  std::string_view view;
  bool ascii = false;
  nb::object keep;
};

Utf8 utf8_of(nb::handle s) {
  Utf8 u;
  Py_ssize_t n = 0;
  const char* p = PyUnicode_AsUTF8AndSize(s.ptr(), &n);
  if (p != nullptr) {
    u.view = std::string_view(p, static_cast<size_t>(n));
    u.ascii = PyUnicode_IS_ASCII(s.ptr()) != 0;
    return u;
  }
  PyErr_Clear();  // lone surrogates: encode them as their 3-byte forms
  PyObject* b = PyUnicode_AsEncodedString(s.ptr(), "utf-8", "surrogatepass");
  if (b == nullptr) throw nb::python_error();
  u.keep = nb::steal(b);
  u.view = std::string_view(PyBytes_AS_STRING(b), static_cast<size_t>(PyBytes_GET_SIZE(b)));
  return u;
}

using PySpan = std::tuple<int64_t, int64_t, int>;  // (start, end, kind), code point offsets

// Converts byte offsets to code point offsets: spans are sorted and disjoint, so one forward walk suffices.
nb::list to_py(const Utf8& u, const std::vector<epigram::pii::Span>& spans) {
  nb::list out;
  const auto* p = reinterpret_cast<const unsigned char*>(u.view.data());
  size_t byte = 0;
  int64_t cp = 0;
  auto advance = [&](uint32_t to) {
    for (; byte < to; ++byte) {
      if ((p[byte] & 0xC0u) != 0x80u) ++cp;
    }
    return cp;
  };
  for (const epigram::pii::Span& s : spans) {
    int64_t b = 0;
    int64_t e = 0;
    if (u.ascii) {
      b = s.begin;
      e = s.end;
    } else {
      b = advance(s.begin);
      e = advance(s.end);
    }
    out.append(nb::make_tuple(b, e, static_cast<int>(s.kind)));
  }
  return out;
}

// Length of the longest prefix of s that ends on a UTF-8 sequence boundary (s is valid UTF-8 cut anywhere).
size_t complete_utf8(const std::string& s) {
  const size_t n = s.size();
  for (size_t back = 1; back <= 4 && back <= n; ++back) {
    const auto c = static_cast<unsigned char>(s[n - back]);
    if ((c & 0xC0u) == 0x80u) continue;  // continuation byte
    size_t need = 1;
    if (c >= 0xF0u) {
      need = 4;
    } else if (c >= 0xE0u) {
      need = 3;
    } else if (c >= 0xC0u) {
      need = 2;
    }
    return need > back ? n - back : n;
  }
  return n;
}

nb::str decode(const char* p, size_t n) {
  PyObject* s = PyUnicode_DecodeUTF8(p, static_cast<Py_ssize_t>(n), "surrogatepass");
  if (s == nullptr) throw nb::python_error();
  return nb::steal<nb::str>(s);
}

// One stream. Released bytes can end inside a UTF-8 sequence (a break may fall between its bytes); the incomplete
// tail is kept in carry and released with the next call, so every returned str is whole code points. counts[k - 1]
// is the number of spans of Kind k masked so far.
struct PiiStream {
  epigram::pii::StreamScanner scanner;
  std::atomic<bool> busy{false};  // one caller at a time (see Busy)
  std::string carry;
  std::vector<epigram::pii::Span> spans;  // scratch
  uint64_t counts[7] = {0, 0, 0, 0, 0, 0, 0};
  PiiStream(uint32_t mask, uint32_t max_holdback)
      : scanner(epigram::pii::StreamConfig{epigram::pii::ScanConfig{mask}, max_holdback}) {}

  nb::str wrap(epigram::Result<std::string>&& r) {
    if (!r.is_ok()) raise_status(r.status());
    for (const epigram::pii::Span& sp : spans) ++counts[static_cast<int>(sp.kind) - 1];
    spans.clear();
    const std::string& v = r.value();
    if (carry.empty()) {
      const size_t k = complete_utf8(v);
      if (k == v.size()) return decode(v.data(), v.size());
      carry.assign(v, k, std::string::npos);
      return decode(v.data(), k);
    }
    carry += v;
    const size_t k = complete_utf8(carry);
    nb::str out = decode(carry.data(), k);
    carry.erase(0, k);
    return out;
  }
};

// A PiiStream serves one stream, so one caller at a time. Under the GIL two threads can still interleave inside a
// call (a finalizer run by an allocation may switch threads), and free-threaded Python has no GIL: a second
// concurrent caller raises RuntimeError instead of corrupting the scanner.
struct Busy {
  PiiStream& p;
  explicit Busy(PiiStream& s) : p(s) {
    if (p.busy.exchange(true, std::memory_order_acquire)) {
      throw std::runtime_error("PiiStream is already in use on another thread");
    }
  }
  ~Busy() { p.busy.store(false, std::memory_order_release); }
  Busy(const Busy&) = delete;
  Busy& operator=(const Busy&) = delete;
};

}  // namespace

void epigram_bind_blocklist(nb::module_& m);  // blocklist_bindings.cpp

void epigram_bind_pii(nb::module_& m) {
  epigram_bind_blocklist(m);

  // PiiStream(mask, max_holdback): feed(text) and finish() return the released text; counts is a 7-tuple of the
  // number of spans masked so far per epigram::pii::Kind (index kind - 1). Errors raise CoreError (code "Invalid").
  nb::class_<PiiStream>(m, "PiiStream")
      .def(nb::init<uint32_t, uint32_t>(), nb::arg("mask"), nb::arg("max_holdback"))
      .def("feed",
           [](PiiStream& self, nb::str text) {
             const Busy busy(self);
             const Utf8 u = utf8_of(text);
             return self.wrap(self.scanner.feed(u.view, &self.spans));
           },
           nb::arg("text"))
      .def("finish",
           [](PiiStream& self) {
             const Busy busy(self);
             return self.wrap(self.scanner.finish(&self.spans));
           })
      .def_prop_ro("counts",
                   [](const PiiStream& self) {
                     const uint64_t* c = self.counts;
                     return nb::make_tuple(c[0], c[1], c[2], c[3], c[4], c[5], c[6]);
                   })
      .def_prop_ro("held_bytes", [](const PiiStream& self) { return self.scanner.held_bytes(); });

  // pii_scan(text, mask) -> [(start, end, kind)]; kind is the epigram::pii::Kind value (1 = email ... 7 = secret).
  m.def(
      "pii_scan",
      [](nb::str text, uint32_t mask) {
        const Utf8 u = utf8_of(text);
        epigram::Result<std::vector<epigram::pii::Span>> r = epigram::Status(epigram::Code::Invalid, "unset");
        if (u.view.size() >= kReleaseGilBytes) {
          nb::gil_scoped_release release;
          r = epigram::pii::scan(u.view, epigram::pii::ScanConfig{mask});
        } else {
          r = epigram::pii::scan(u.view, epigram::pii::ScanConfig{mask});
        }
        if (!r.is_ok()) raise_status(r.status());
        return to_py(u, r.value());
      },
      nb::arg("text"), nb::arg("mask"));

  // pii_redact(text, mask) -> (redacted, [(start, end, kind)]); offsets refer to the input text.
  m.def(
      "pii_redact",
      [](nb::str text, uint32_t mask) {
        const Utf8 u = utf8_of(text);
        std::vector<epigram::pii::Span> spans;
        epigram::Result<std::string> r = epigram::Status(epigram::Code::Invalid, "unset");
        if (u.view.size() >= kReleaseGilBytes) {
          nb::gil_scoped_release release;
          r = epigram::pii::redact(u.view, epigram::pii::ScanConfig{mask}, &spans);
        } else {
          r = epigram::pii::redact(u.view, epigram::pii::ScanConfig{mask}, &spans);
        }
        if (!r.is_ok()) raise_status(r.status());
        nb::list py_spans = to_py(u, spans);
        if (spans.empty()) return nb::make_tuple(text, py_spans);  // unchanged: return the same str
        const std::string& out = r.value();
        PyObject* s = PyUnicode_DecodeUTF8(out.data(), static_cast<Py_ssize_t>(out.size()), "surrogatepass");
        if (s == nullptr) throw nb::python_error();
        return nb::make_tuple(nb::steal(s), py_spans);
      },
      nb::arg("text"), nb::arg("mask"));
}
