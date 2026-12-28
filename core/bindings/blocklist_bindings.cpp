// Bindings for epigram::blocklist. Offsets given to Python are str (code point)
// offsets; the matcher works on UTF-8 bytes. A str holding lone surrogates is encoded with "surrogatepass" (three
// bytes >= 0x80: matched exactly, a word boundary). Registered from epigram_bind_pii (pii_bindings.cpp).
//
//   Blocklist(phrases: list[str])            build once (Invalid limits raise CoreError); immutable, shareable
//   Blocklist.scan(text) -> [(start, end, phrase_index)]
//   Blocklist.max_phrase_bytes -> int
//   BlocklistStream(blocklist, max_hold=0)   one per stream; max_hold caps lookahead in bytes (0 = no cap, see
//                                            epigram::blocklist::StreamMatcher); a hit that starts in text released
//                                            past the cap reports the first code point still held as its start
//   BlocklistStream.feed(text) / .finish() -> [(start, end, phrase_index)]   stream code point offsets
//   BlocklistStream.lookahead -> int         code points at the end of the stream that must stay held back
#include <nanobind/nanobind.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/vector.h>

#include <cstdint>
#include <memory>
#include <string>
#include <string_view>
#include <vector>

#include "epigram/blocklist.hpp"
#include "epigram/result.hpp"

namespace nb = nanobind;

namespace {

[[noreturn]] void raise_status(const epigram::Status& st) {
  nb::object cls = nb::module_::import_("epigram.errors").attr("CoreError");
  nb::object exc = cls(nb::str(st.message().c_str(), st.message().size()));
  exc.attr("code") = nb::str(epigram::code_name(st.code()));
  PyErr_SetObject(cls.ptr(), exc.ptr());
  throw nb::python_error();
}

// UTF-8 bytes of a str (lone surrogates as their 3-byte forms).
std::string utf8(nb::handle s) {
  Py_ssize_t n = 0;
  const char* p = PyUnicode_AsUTF8AndSize(s.ptr(), &n);
  if (p != nullptr) return std::string(p, static_cast<size_t>(n));
  PyErr_Clear();
  PyObject* b = PyUnicode_AsEncodedString(s.ptr(), "utf-8", "surrogatepass");
  if (b == nullptr) throw nb::python_error();
  nb::object keep = nb::steal(b);
  return std::string(PyBytes_AS_STRING(b), static_cast<size_t>(PyBytes_GET_SIZE(b)));
}

int64_t cps(std::string_view s) {
  int64_t n = 0;
  for (unsigned char c : s) n += (c & 0xC0u) != 0x80u ? 1 : 0;
  return n;
}

struct Blocklist {
  std::shared_ptr<const epigram::blocklist::Matcher> m;
};

struct BlocklistStream {
  std::shared_ptr<const epigram::blocklist::Matcher> m;
  epigram::blocklist::StreamMatcher sm;
  std::string tail;            // stream bytes from tail_byte on (they cover every hit still to come)
  uint64_t tail_byte = 0;
  int64_t tail_cp = 0;

  BlocklistStream(const Blocklist& b, uint32_t max_hold) : m(b.m), sm(b.m, max_hold) {}

  int64_t cp_at(uint64_t byte) const {
    if (byte < tail_byte) return tail_cp;  // already released (hold cap): the bytes are gone
    return tail_cp + cps(std::string_view(tail).substr(0, static_cast<size_t>(byte - tail_byte)));
  }

  nb::list convert(epigram::Result<std::vector<epigram::blocklist::Hit>>&& r) {
    if (!r.is_ok()) raise_status(r.status());
    nb::list out;
    for (const epigram::blocklist::Hit& h : r.value()) out.append(nb::make_tuple(cp_at(h.begin), cp_at(h.end), h.phrase));
    // Keep only the bytes a later hit can still start in.
    const uint64_t keep_from = tail_byte + tail.size() - sm.lookahead();
    const size_t drop = static_cast<size_t>(keep_from - tail_byte);
    tail_cp += cps(std::string_view(tail).substr(0, drop));
    tail.erase(0, drop);
    tail_byte = keep_from;
    return out;
  }
};

}  // namespace

void epigram_bind_blocklist(nb::module_& m) {
  nb::class_<Blocklist>(m, "Blocklist")
      .def(
          "__init__",
          [](Blocklist* self, const nb::list& phrases) {
            std::vector<std::string> ps;
            ps.reserve(nb::len(phrases));
            for (nb::handle h : phrases) {
              if (!PyUnicode_Check(h.ptr())) throw nb::type_error("blocklist phrases must be str");
              ps.push_back(utf8(h));
            }
            auto r = epigram::blocklist::Matcher::build(ps);
            if (!r.is_ok()) raise_status(r.status());
            new (self) Blocklist{std::move(r).value()};
          },
          nb::arg("phrases"))
      .def(
          "scan",
          [](const Blocklist& self, nb::str text) {
            const std::string t = utf8(text);
            auto r = self.m->scan(t);
            if (!r.is_ok()) raise_status(r.status());
            nb::list out;
            const std::vector<epigram::blocklist::Hit>& hits = r.value();
            if (hits.empty()) return out;
            std::vector<int64_t> cp_of;  // code point offset of every byte offset (0..size)
            cp_of.resize(t.size() + 1);
            int64_t cp = 0;
            for (size_t i = 0; i < t.size(); ++i) {
              cp_of[i] = cp;
              if ((static_cast<unsigned char>(t[i]) & 0xC0u) != 0x80u) ++cp;
            }
            // str input is valid UTF-8 and hits start and end on code point boundaries.
            cp_of[t.size()] = cp;
            for (const epigram::blocklist::Hit& h : hits) {
              out.append(nb::make_tuple(cp_of[static_cast<size_t>(h.begin)], cp_of[static_cast<size_t>(h.end)], h.phrase));
            }
            return out;
          },
          nb::arg("text"))
      .def_prop_ro("max_phrase_bytes", [](const Blocklist& self) { return self.m->max_phrase_bytes(); });

  nb::class_<BlocklistStream>(m, "BlocklistStream")
      .def(nb::init<const Blocklist&, uint32_t>(), nb::arg("blocklist"), nb::arg("max_hold") = 0)
      .def(
          "feed",
          [](BlocklistStream& self, nb::str text) {
            const std::string t = utf8(text);
            auto r = self.sm.feed(t);
            if (!r.is_ok()) raise_status(r.status());  // before the tail changes: a failed feed keeps no bytes
            self.tail += t;
            return self.convert(std::move(r));
          },
          nb::arg("text"))
      .def("finish", [](BlocklistStream& self) { return self.convert(self.sm.finish()); })
      .def_prop_ro("lookahead", [](const BlocklistStream& self) {
        const uint32_t la = self.sm.lookahead();
        return cps(std::string_view(self.tail).substr(self.tail.size() - la));
      });
}
