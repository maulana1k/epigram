// Bindings for epigram::egress. The scanner returns whole code points, so every released text is a valid str; a lone
// surrogate in the input is not valid UTF-8 and comes back as U+FFFD characters. Runs on the calling thread with the
// GIL held: a chunk of an answer is small.
#include <nanobind/nanobind.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/string_view.h>
#include <nanobind/stl/vector.h>

#include <atomic>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "epigram/egress.hpp"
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

// UTF-8 of a str; keep holds the bytes when the str has lone surrogates.
std::string_view utf8_of(nb::handle s, nb::object& keep) {
  Py_ssize_t n = 0;
  const char* p = PyUnicode_AsUTF8AndSize(s.ptr(), &n);
  if (p != nullptr) return std::string_view(p, static_cast<size_t>(n));
  PyErr_Clear();
  PyObject* b = PyUnicode_AsEncodedString(s.ptr(), "utf-8", "surrogatepass");
  if (b == nullptr) throw nb::python_error();
  keep = nb::steal(b);
  return std::string_view(PyBytes_AS_STRING(b), static_cast<size_t>(PyBytes_GET_SIZE(b)));
}

epigram::egress::Config config(int images, int links, int leak, std::vector<std::string> hosts, nb::str system) {
  const auto action = [](int v) {
    if (v < 0 || v > 3) throw std::invalid_argument("action must be from 0 to 3");
    return static_cast<epigram::egress::Action>(v);
  };
  epigram::egress::Config c;
  c.images = action(images);
  c.links = action(links);
  c.leak = action(leak);
  c.hosts = std::move(hosts);
  nb::object keep;
  c.system = std::string(utf8_of(system, keep));
  return c;
}

struct EgressStream {
  epigram::egress::EgressScanner scanner;
  std::atomic<bool> busy{false};  // one caller at a time, as for PiiStream
  explicit EgressStream(const epigram::egress::Config& c) : scanner(c) {}

  static nb::str text(epigram::Result<std::string>&& r) {
    if (!r.is_ok()) raise_status(r.status());
    return nb::str(r.value().data(), r.value().size());
  }
};

struct Busy {
  EgressStream& s;
  explicit Busy(EgressStream& stream) : s(stream) {
    if (s.busy.exchange(true, std::memory_order_acquire)) {
      throw std::runtime_error("EgressStream is already in use on another thread");
    }
  }
  ~Busy() { s.busy.store(false, std::memory_order_release); }
  Busy(const Busy&) = delete;
  Busy& operator=(const Busy&) = delete;
};

}  // namespace

void epigram_bind_egress(nb::module_& m) {
  // EgressStream(images, links, leak, hosts, system): actions are epigram::egress::Action values (0 allow, 1 observe,
  // 2 strip, 3 block). feed(text) and finish() return the released text. blocked is an epigram::egress::Blocked value.
  // counts is (image, link, image_stripped, link_stripped, control, leak_run).
  nb::class_<EgressStream>(m, "EgressStream")
      .def("__init__",
           [](EgressStream* self, int images, int links, int leak, std::vector<std::string> hosts, nb::str system) {
             new (self) EgressStream(config(images, links, leak, std::move(hosts), system));
           },
           nb::arg("images"), nb::arg("links"), nb::arg("leak"), nb::arg("hosts"), nb::arg("system"))
      .def("feed",
           [](EgressStream& self, nb::str text) {
             const Busy busy(self);
             nb::object keep;
             return EgressStream::text(self.scanner.feed(utf8_of(text, keep)));
           },
           nb::arg("text"))
      .def("finish",
           [](EgressStream& self) {
             const Busy busy(self);
             return EgressStream::text(self.scanner.finish());
           })
      .def_prop_ro("held_bytes", [](const EgressStream& self) { return self.scanner.held_bytes(); })
      .def_prop_ro("blocked", [](const EgressStream& self) { return static_cast<int>(self.scanner.blocked()); })
      .def_prop_ro("counts", [](const EgressStream& self) {
        const epigram::egress::Counts& c = self.scanner.counts();
        return nb::make_tuple(c.image, c.link, c.image_stripped, c.link_stripped, c.control, c.leak_run);
      });

  // The same rules on their own. egress_address_allowed takes the raw text of an address.
  m.def("egress_host_allowed",
        [](std::string_view host, const std::vector<std::string>& hosts) {
          return epigram::egress::HostSet(hosts).contains(host);
        },
        nb::arg("host"), nb::arg("hosts"));
  m.def("egress_address_allowed",
        [](std::string_view address, const std::vector<std::string>& hosts) {
          return epigram::egress::address_allowed(address, epigram::egress::HostSet(hosts));
        },
        nb::arg("address"), nb::arg("hosts"));
}
