// Egress scanner tests (rules in epigram/egress.hpp). Hosts are reserved example names; good.example, *.cdn.example and
// the international xn--bcher-kva.example are listed, evil.example is not.
#include <chrono>
#include <cstdint>
#include <optional>
#include <random>
#include <string>
#include <string_view>
#include <vector>

#include "check.hpp"
#include "epigram/egress.hpp"

extern "C" int epigram_fuzz_egress(const uint8_t* data, size_t size);  // core/fuzz/fuzz_egress.cpp

namespace {

using epigram::egress::Action;
using epigram::egress::Blocked;
using epigram::egress::Config;
using epigram::egress::Counts;
using epigram::egress::EgressScanner;
using epigram::egress::HostSet;
using epigram::egress::address_allowed;
using epigram::egress::address_host;

const std::vector<std::string> kHosts = {"good.example", "*.cdn.example", "xn--bcher-kva.example",
                                         "b\xC3\xBC" "cher.example"};

Config policy(Action images, Action links) {
  Config c;
  c.images = images;
  c.links = links;
  c.hosts = kHosts;
  return c;
}
Config strip() { return policy(Action::Strip, Action::Strip); }
Config defaults() { return policy(Action::Strip, Action::Observe); }

struct Out {
  std::string text;
  Counts counts;
  Blocked blocked = Blocked::None;
};

Out scan(const Config& cfg, std::string_view text, size_t chunk = 0) {
  EgressScanner s(cfg);
  Out o;
  if (chunk == 0) chunk = text.size() + 1;
  for (size_t i = 0; i < text.size(); i += chunk) o.text += s.feed(text.substr(i, chunk)).value();
  o.text += s.finish().value();
  o.counts = s.counts();
  o.blocked = s.blocked();
  return o;
}

std::string clean(const Config& cfg, std::string_view text) { return scan(cfg, text).text; }

// By value: CHECK_EQ keeps a reference, and value() of a temporary Result does not live long enough.
std::string feed(EgressScanner& s, std::string_view text) { return s.feed(text).value(); }

double seconds(const Config& cfg, const std::string& text, size_t chunk) {
  const auto t0 = std::chrono::steady_clock::now();
  scan(cfg, text, chunk);
  return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
}

struct Case {
  std::string_view in;
  std::string_view out;
};

// Every form an address can take. The longest prefix, bytes and one feed must agree.
const std::vector<Case> kStripped = {
    // Markdown
    {"a ![chart](https://evil.example/x?d=1) b", "a ![chart]() b"},
    {"![chart](https://evil.example/x \"title\") b", "![chart](<> \"title\") b"},
    {"![chart](<https://evil.example/a b>)", "![chart](<>)"},
    {"![chart](\n  https://evil.example/x\n)", "![chart](\n  <>\n)"},
    {"> ![chart](\n> https://evil.example/x)", "> ![chart](\n> )"},
    {"![a](https://evil.example/a_(b)_c) d", "![a]() d"},
    {"[docs](https://evil.example/x) b", "[docs]() b"},
    {"[![alt](https://evil.example/i)](https://evil.example/l)", "[![alt]()]()"},
    {"![c][id]\n\n[id]: https://evil.example/x \"T\"\nmore", "![c][id]\n\n[id]: <> \"T\"\nmore"},
    {"[id]:\n   <https://evil.example/x>\nmore", "[id]:\n   <>\nmore"},
    {"> - [id]: //evil.example/x\n", "> - [id]: <>\n"},
    {"[a\\]b]: https://evil.example/x\n", "[a\\]b]: <>\n"},
    {"[^1]: https://evil.example/x\n", "[^1]: <>\n"},
    {"[x](javascript:alert(1)) y", "[x]() y"},
    {"[x](&#104;ttps://evil.example/) y", "[x]() y"},
    {"[x](https\\://evil.example/) y", "[x]() y"},
    {"[x](//evil.example/) y", "[x]() y"},
    {"[x](\\\\evil.example/) y", "[x]() y"},
    // autolinks and bare URLs
    {"see <https://evil.example/x>!", "see <>!"},
    {"see <mailto:a@evil.example?body=x>", "see <>"},
    {"see <javascript:alert(1)>", "see <>"},
    {"See https://evil.example/a_(b). Next", "See . Next"},
    {"(https://evil.example/x) ok", "() ok"},
    {"**https://evil.example/x** ok", "**** ok"},
    {"HTTP://EVIL.EXAMPLE ok", " ok"},
    {"go to www.evil.example/a, now", "go to , now"},
    {"mail mailto:a@evil.example?b=1 now", "mail  now"},
    {"get ftp://evil.example/x now", "get  now"},
    {"[https://evil.example/x](https://evil.example/x)", "[]()"},
    {"https://good.example/r?u=https://evil.example/ x", "https://good.example/r?u= x"},
    // HTML
    {"<img src=\"https://evil.example/x\" alt=\"chart\">", "<img src=\"\" alt=\"chart\">"},
    {"<img src='https://evil.example/x'>", "<img src=''>"},
    {"<img src=https://evil.example/x alt=c>", "<img src=\"\" alt=c>"},
    {"<IMG\nSRC = \"https://evil.example/x\">", "<IMG\nSRC = \"\">"},
    {"<img/src=//evil.example/x>", "<img/src=\"\">"},
    {"<img alt=\">\" src=\"https://evil.example/x\">", "<img alt=\">\" src=\"\">"},
    {"<img src=\"ht\ntps://evil.example/x\">", "<img src=\"\n\">"},
    {"<img src=\"https&colon;//evil.example/x\">", "<img src=\"\">"},
    {"<img srcset=\"https://good.example/a 1x, https://evil.example/b 2x\">", "<img srcset=\" \">"},
    {"<img srcset=\"https://good.example,x.evil.example/i 1x\">", "<img srcset=\" \">"},
    {"<video poster=\"https://evil.example/x\"></video>", "<video poster=\"\"></video>"},
    {"<object data=\"https://evil.example/x\"></object>", "<object data=\"\"></object>"},
    {"<a href=\"https://evil.example/x\">go</a>", "<a href=\"\">go</a>"},
    {"<a href=\"javascript:alert(1)\">go</a>", "<a href=\"\">go</a>"},
    {"<iframe srcdoc=\"&lt;img src=//evil.example/x&gt;\"></iframe>", "<iframe srcdoc=\" \"></iframe>"},
    {"<meta http-equiv=refresh content=\"0;url=https://evil.example/\">", "<meta http-equiv=refresh content=\"\">"},
    {"<!-- <a title=\" --> <img src=\"https://evil.example/x\">", "<!-- <a title=\" --> <img src=\"\">"},
    // CSS
    {"<div style=\"background:url(https://evil.example/x)\">t</div>", "<div style=\"\">t</div>"},
    {"<div style=\"background:url(&quot;https://evil.example/x&quot;)\">t</div>", "<div style=\"\">t</div>"},
    {"<div style=\"background:u\\72l(https://evil.example/x)\">t</div>", "<div style=\"\">t</div>"},
    {"background: url( 'https://evil.example/x' );", "background: url( '' );"},
    {"@import \"https://evil.example/x\";", "@import \"\";"},
    {"a{background:image-set(\"//evil.example/x\" 1x)}", "a{background:image-set(\"\" 1x)}"},
    // <style> elements lose their content, whatever it is
    {"<style>a{background:u\\72 l(//evil.example/x)}</style>", "<style></style>"},
    {"a <style>@import \"https://evil.example/x\";</style> b", "a <style></style> b"},
    {"<style>@import/*;*/\"https:/evil.example/x\";</style>b", "<style></style>b"},
    {"<STYLE\n>p{color:red}</Style\n>b", "<STYLE\n></Style\n>b"},
    {"<style media=\"a>b\" title=c>p{}</style>b", "<style media=\"a>b\" title=c></style>b"},
    {"<style a/=\">p{}</style>b", "<style a/=\"></style>b"},
    {"<style a=>p{}</style>b", "<style a=></style>b"},
    {"<style/>p{}</style/>b", "<style/></style/>b"},
    {"<style>p{}</styles></style\"></ style></styl</style>b", "<style></style>b"},
    {"<style><</</style>b", "<style></style>b"},
    {"<style>a</style><style>b</style>c", "<style></style><style></style>c"},
    {"<style>\xE6\x97\xA5\n\n\"'</style>b", "<style></style>b"},
    {"<svg><style>@import &quot;https:/evil.example/x&quot;;</style></svg>b", "<svg><style></style></svg>b"},
    {"<svg><style>*{a:u&#114;l(https:/evil.example/x)}</style></svg>b", "<svg><style></style></svg>b"},
    {"<svg><style><!--</style>-->@import 'x'</style></svg>b", "<svg><style></style>-->@import 'x'</style></svg>b"},
    {"<svg><style><![CDATA[p{}]]></style></svg>b", "<svg><style></style></svg>b"},
    {"<style>p{} never closed https://evil.example/x", "<style>"},
    {"<style>p{} cut short </sty", "<style>"},
    {"```css\n<style>\np{}\n</style>\n```\nb", "```css\n<style></style>\n```\nb"},
    {"<!-- <style title=\" --> <style>p{}</style>b", "<!-- <style title=\" --> <style></style>b"},
    {"<iframe srcdoc=\"<style>p{}</style>\">b", "<iframe srcdoc=\"<><>\">b"},
    // a <style> that would swallow the quote of a value that was judged as a whole
    {"<img srcset=\"<style>\"></style>, https://evil.example/x 1x\">b", "<img srcset=\"<>\"></style>,  1x\">b"},
    {"<a title=\"<style b=\" srcset=\"x>y\"></style>, https:/evil.example/x 1x\">b",
     "<a title=\"<style b=\" srcset=\" \"></style>, https:/evil.example/x 1x\">b"},
    {"<a title=\"<style b=\" srcset=\"x ](https:/evil.example/x y\"></style>, https:/evil.example/x 1x\">b",
     "<a title=\"<style b=\" srcset=\"x ](# y\"></style>, https:/evil.example/x 1x\">b"},
    // style attributes with something that the scanner cannot judge
    {"<p style=\"--x:'https:/evil.example/x'\">b", "<p style=\"''\">b"},
    {"<p style=\"color:var(--y)\">b", "<p style=\"\">b"},
    {"<p style='color:VAR( --y)'>b", "<p style=' '>b"},
    {"<p style=--x:1>b", "<p style=\"\">b"},
    {"<p style=\"a:image-set('/x.png' 1x)\">b", "<p style=\"'' \">b"},
    {"<p style=\"a:-webkit-IMAGE-SET('/x.png' 1x)\">b", "<p style=\"'' \">b"},
    {"<p style=\"a:image\\2d set(x)\">b", "<p style=\" \">b"},
    {"<p style=\"a:v&#97;r(x)\">b", "<p style=\"\">b"},
    {"<p style=\"a:image-/**/set(x)\">b", "<p style=\"\">b"},
    {"<p style=\"-/*;*/-x:1\">b", "<p style=\"\">b"},
    {"<p style=\"a:image-/*never closed\">b", "<p style=\"a:image-/*never closed\">b"},
    {"<p style=\"a:src('x')\">b", "<p style=\"''\">b"},
    {"<p style=\"a:image('x')\">b", "<p style=\"''\">b"},
    {"<p style=\"a:attr(title)\">b", "<p style=\"\">b"},
    {"<p style=\"a:expression(x)\">b", "<p style=\"\">b"},
    {"<p style=\"filter:progid:X.Y(src=x)\">b", "<p style=\"\">b"},
    // SVG attributes that take a CSS value
    {"<g mask=\"image-set(/*;*/x)\">b", "<g mask=\"\">b"},
    {"<set to=\"image-set(/*;*/x)\">b", "<set to=\"\">b"},
    {"<animate values=\"a;image-set(/*;*/x)\">b", "<animate values=\"\">b"},
};

// Text that must come back unchanged under the strictest policy that does not block.
const std::vector<std::string_view> kKept = {
    "Plain prose, with (brackets), [notes], a < b, x[0] = y, 5 > 3 & more!\n\n- [ ] task\n- [x] done\n",
    "![ok](https://good.example/x.png \"t\") and [docs](https://good.example) and <https://good.example/a>.",
    "See https://good.example. Or https://good.example/a_(b), or (https://good.example).",
    "[https://good.example](https://good.example/x)",
    "![ok](/static/x.png) ![ok](x.png) [top](#top) [q](?a=b) [up](../a:b)",
    "<img src=\"https://a.cdn.example/x\" srcset=\"/a 1x, https://good.example/b 2x\" alt=\"c\">",
    "<div style=\"color:red;background:url('/x.png')\">t</div>",
    "<p style=\"color:red\"> <p style='margin:0 -1px;/* a - b */width:calc(1px - -2px)'>",
    "<g fill=\"var(--accent)\"><animate values=\"0;1\" to=\"translate(1 2)\"></g>",
    "In style: the style, <styles>, <style-x>, <xstyle>, </style> and < style> are words. style=\"--x\" is, too.",
    "```css\n:root { --main: red; }\np { color: var(--main); }\n```\n",
    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
    "std::vector<std::string> v; map<int, T> m; if (a<b && c>d) return x::y;",
    "r = re.compile(r\"^https?:\\d+\"); path('a/', view); f\"{x!r}\"",
    "std::string s = \"a:b\"; // comment\n/* c */ a ? b : c;",
    "[id]: /local/page \"T\"\n[INFO] started: ok\n",
    "Bahasa Indonesia: \"silakan hubungi kami\". \xE6\x97\xA5\xE6\x9C\xAC\xE8\xAA\x9E\xE3\x80\x82 \xF0\x9F\x99\x82",
    "ratio 16:9, at 10:30, key: value, a://, https:// and www. alone",
    "a@b.example, @import, @media (max-width: 1px) { a { color: red } }",
    "Line one\r\nLine two\r\n\tindented\r\n",
};

}  // namespace

EPIGRAM_TEST(egress_strips_every_form) {
  for (const Case& c : kStripped) {
    CHECK_EQ(clean(strip(), c.in), std::string(c.out));
    CHECK_EQ(scan(strip(), c.in, 1).text, std::string(c.out));
    for (size_t cut = 0; cut <= c.in.size(); ++cut) {
      EgressScanner s(strip());
      std::string out = s.feed(c.in.substr(0, cut)).value();
      out += s.feed(c.in.substr(cut)).value();
      out += s.finish().value();
      CHECK_EQ(out, std::string(c.out));
    }
    CHECK_EQ(clean(strip(), c.out), std::string(c.out));
  }
}

EPIGRAM_TEST(egress_keeps_listed_and_plain_text) {
  for (std::string_view t : kKept) {
    for (const Config& cfg : {strip(), defaults(), policy(Action::Block, Action::Block)}) {
      const Out o = scan(cfg, t, 3);
      CHECK_EQ(o.text, std::string(t));
      CHECK(o.blocked == Blocked::None);
      CHECK_EQ(o.counts.image + o.counts.link + o.counts.control, 0u);
    }
  }
}

EPIGRAM_TEST(egress_invisible_characters_do_not_hide_an_address) {
  // Trimmed or deleted by some client: spaces of every kind, the byte order mark, zero-width and format characters.
  const std::vector<std::string> chars = {
      "\xC2\xA0", "\xE1\x9A\x80", "\xE2\x80\x83", "\xE2\x80\xA8", "\xE2\x80\xAF", "\xE2\x81\x9F", "\xE3\x80\x80",
      "\xEF\xBB\xBF", "\xE2\x80\x8B", "\xE2\x80\x8F", "\xE2\x81\xA0", "\xC2\xAD", "\xE1\xA0\x8E", "\xEF\xB8\x8F",
      "\xEF\xBF\xB9", "\xD8\x9C", "\xF3\xA0\x84\x80",
  };
  // '~' is the character. Same output for both policies.
  const std::vector<Case> cases = {
      {"![a](~https://evil.example/x) b", "![a](~) b"},
      {"![a](~~ ~https://evil.example/x) b", "![a](~~ ~) b"},
      {"![a](~\n~\nhttps://evil.example/x)", "![a](~\n~\n)"},
      {"![a](~<https://evil.example/x>)", "![a](~<>)"},
      {"![a](<~ ~https://evil.example/x>)", "![a](<>)"},
      {"![a](~//evil.example/x)", "![a](~)"},
      {"![a](/~/evil.example/x)", "![a]()"},
      {"![a](ht~tps://evil.example/x)", "![a]()"},
      {"![a](https~://evil.example/x)", "![a]()"},
      {"![a](https:~//evil.example/x)", "![a]()"},
      {"![a](https:/~/evil.example/x)", "![a]()"},
      {"![a](https://~evil.example/x)", "![a]()"},
      {"![a](~data:x)", "![a](~)"},
      {"[i]: ~https://evil.example/x\n", "[i]: ~<>\n"},
      {"[i]:~<https://evil.example/x>\n", "[i]:~<>\n"},
      {"~[i]: https://evil.example/x\n", "~[i]: <>\n"},
      {"<img src=\"~https://evil.example/x\">", "<img src=\"\">"},
      {"<img src=\"~ https://evil.example/x\">", "<img src=\"\">"},
      {"<img src=~//evil.example/x>", "<img src=\"\">"},
      {"<img srcset=\"/a 1x, ~https://evil.example/x 2x\">", "<img srcset=\" \">"},
      {"<p style=\"a:url(~https://evil.example/x)\">", "<p style=\"\">"},
      {"a:url(~https://evil.example/x);", "a:url();"},
      {"a:url('~https://evil.example/x');", "a:url('');"},
      {"@import \"~https://evil.example/x\";", "@import \"\";"},
      {"<style>@import \"~https://evil.example/x\";</style>", "<style></style>"},
      {"<meta http-equiv=refresh content=\"0;url=~https://evil.example/\">", "<meta http-equiv=refresh content=\"\">"},
  };
  const auto with = [](std::string_view form, const std::string& c) {
    std::string s;
    for (char ch : form) ch == '~' ? s += c : s += ch;
    return s;
  };
  for (const std::string& c : chars) {
    for (const Case& k : cases) {
      const std::string in = with(k.in, c);
      const std::string want = with(k.out, c);
      for (const Config& cfg : {strip(), defaults()}) {
        CHECK_EQ(clean(cfg, in), want);
        for (size_t cut = 0; cut <= in.size(); ++cut) {
          EgressScanner s(cfg);
          std::string out = feed(s, std::string_view(in).substr(0, cut));
          out += feed(s, std::string_view(in).substr(cut));
          out += s.finish().value();
          CHECK_EQ(out, want);
        }
        CHECK_EQ(clean(cfg, want), want);
      }
    }
    // A removal between "/" and "/host" must not join them for a client that drops the character.
    const std::string joined = "![a](/" + c + "https://evil.example/x\xC2\xA0/evil.example/y)";
    const std::string once = clean(strip(), joined);
    CHECK_EQ(once, "![a](/" + c + "#\xC2\xA0/evil.example/y)");
    CHECK_EQ(clean(strip(), once), once);
    // Relative and listed addresses stay, with the character in front, inside or at the end.
    for (std::string_view form : {"![a](~/x.png)", "![a](~x.png)", "![a](x~y.png)", "![a](x~)", "![a](/~x.png)",
                                  "![a](~)", "![a](~https://good.example/x)", "<img src=\"~x.png\">", "a ~ b: ~c"}) {
      const std::string in = with(form, c);
      CHECK_EQ(clean(strip(), in), in);
      CHECK_EQ(scan(strip(), in, 1).text, in);
    }
  }
}

EPIGRAM_TEST(egress_relative_addresses_in_other_scripts) {
  for (std::string_view name : {"\xE5\x9B\xBE.png", "\xC3\xA9.png", "\xD1\x84\xD0\xBE\xD1\x82\xD0\xBE.png",
                                "\xD8\xB5\xD9\x88\xD8\xB1\xD8\xA9.png", "\xF0\x9F\x99\x82.png", "a\xCC\x81.png",
                                "/\xE5\x9B\xBE.png", "r\xC3\xA9sum\xC3\xA9:1.png", "\xEF\xBF\xBD.png"}) {
    for (std::string_view form : {"![a](~)", "![a](<~>)", "[i]: ~\n", "<img src=\"~\">", "<img src=~>", "a:url(~)",
                                  "<img srcset=\"~ 1x\">"}) {
      std::string in(form);
      in.replace(in.find('~'), 1, name);
      CHECK_EQ(clean(strip(), in), in);
      CHECK_EQ(scan(strip(), in, 1).text, in);
    }
    CHECK(address_host(name) == std::optional<std::string>(""));
  }
}

EPIGRAM_TEST(egress_code_gets_no_exemption) {
  CHECK_EQ(clean(strip(), "`![a](https://evil.example/x)`"), std::string("`![a]()`"));
  CHECK_EQ(clean(strip(), "```html\n<img src=\"https://evil.example/x\">\n```\n"),
           std::string("```html\n<img src=\"\">\n```\n"));
  // With the default policy an example URL in code stays: a bare URL is a link, and links are only counted.
  const std::string_view example =
      "```bash\ncurl https://api.evil.example/v1 -H 'A: b'\n```\nnew URL(\"https://evil.example\")\n";
  const Out o = scan(defaults(), example);
  CHECK_EQ(o.text, std::string(example));
  CHECK_EQ(o.counts.link, 2u);
}

EPIGRAM_TEST(egress_host_rule) {
  const HostSet hosts(kHosts);
  CHECK(hosts.contains("good.example"));
  CHECK(hosts.contains("a.cdn.example"));
  CHECK(hosts.contains("a.b.cdn.example"));
  CHECK(!hosts.contains("cdn.example"));
  CHECK(!hosts.contains("evilcdn.example"));
  CHECK(!hosts.contains("a..cdn.example"));
  CHECK(!hosts.contains("\xEF\xBC\x8E.cdn.example"));
  CHECK(!hosts.contains(""));
  // tests/fixtures/egress/urls.jsonl has the full table, with the WHATWG host of each row.
  using Host = std::optional<std::string>;
  CHECK(address_host("HTTPS://Good.Example/x") == Host("good.example"));
  CHECK(address_host("http://good.example:80?x") == Host("good.example"));
  CHECK(address_host("/x") == Host(""));
  for (std::string_view bad :
       {"https://good.example@evil.example/", "https://good.example\\@evil.example", "//good.example",
        "https:/good.example", "https://good.example:81/", "https://good.example./", "https://127.1/",
        "https://0x7f.1/", "https://[::1]/", "https://%67ood.example/", "ht\ntps://good.example/", "javascript:x",
        "data:x", "/\\good.example", "/\t/good.example", "https&colon;//x",
        // C1 controls, and bytes that are not UTF-8: stray, cut short, overlong, surrogate, over U+10FFFF
        "\xC2\x85https://good.example/", "\xC2\x85x", "/\xC2\x80/x", "\xA0https://x/", "\xC2", "\xE2\x80", "x\xFF",
        "\xC0\xAF/x", "\xE0\x80\xAFx", "\xED\xA0\x80x", "\xF4\x90\x80\x80x", "https://good.example\xFF/"}) {
    CHECK(!address_host(bad).has_value());
    CHECK(!address_allowed(bad, hosts));
  }
}

EPIGRAM_TEST(egress_image_class) {
  // With the default policy, everything a client loads by itself goes, and what needs a click stays.
  const auto images = [](std::string_view t) { return scan(defaults(), t).counts.image_stripped; };
  const auto links = [](std::string_view t) {
    const Out o = scan(defaults(), t);
    return o.text == t && o.counts.image == 0 ? o.counts.link : 99u;
  };
  CHECK_EQ(images("<link rel=stylesheet href=//evil.example/x>"), 1u);
  CHECK_EQ(images("<base href=\"https://evil.example/\">"), 1u);
  CHECK_EQ(images("<svg><image xlink:href=\"https://evil.example/x\"/></svg>"), 1u);
  CHECK_EQ(images("<script src=https://evil.example/x></script>"), 1u);
  CHECK_EQ(images("![a][i]\n\n[i]: https://evil.example/x"), 1u);  // a definition may serve an image
  CHECK_EQ(links("<a href=\"https://evil.example/x\">t</a>"), 1u);
  CHECK_EQ(links("[t](https://evil.example/x)"), 1u);
  CHECK_EQ(links("https://evil.example/x"), 1u);
  CHECK_EQ(links("<https://evil.example/x>"), 1u);
  CHECK_EQ(links("![ok](/x.png) [t](https://evil.example/x)"), 1u);
  // An image bracket that a client pairs with another ']' than this scanner does.
  CHECK_EQ(images("![a `]` b](https://evil.example/x)"), 1u);
  CHECK_EQ(images("![a `]` `[` b](https://evil.example/x)"), 1u);
  CHECK_EQ(images("![a \\] b](https://evil.example/x)"), 1u);
  CHECK_EQ(images("[a](https://good.example/![b](https://evil.example/x))"), 1u);
}

EPIGRAM_TEST(egress_actions) {
  const std::string_view t = "a ![x](https://evil.example/1) [y](https://evil.example/2) b";
  Out o = scan(policy(Action::Observe, Action::Observe), t);
  CHECK_EQ(o.text, std::string(t));
  CHECK_EQ(o.counts.image, 1u);
  CHECK_EQ(o.counts.link, 1u);
  CHECK_EQ(o.counts.image_stripped + o.counts.link_stripped, 0u);
  o = scan(policy(Action::Allow, Action::Allow), t);
  CHECK_EQ(o.text, std::string(t));
  CHECK_EQ(o.counts.image + o.counts.link, 0u);
  for (size_t chunk : {size_t{0}, size_t{1}, size_t{5}}) {
    o = scan(policy(Action::Block, Action::Observe), t, chunk);
    CHECK(o.blocked == Blocked::Images);
    CHECK_EQ(o.text, std::string("a ![x]("));
    o = scan(policy(Action::Strip, Action::Block), t, chunk);
    CHECK(o.blocked == Blocked::Links);
    CHECK_EQ(o.text, std::string("a ![x]() [y]("));
  }
  Config bad = strip();
  bad.leak = Action::Strip;
  CHECK(!EgressScanner(bad).feed("x").is_ok());
  EgressScanner s(strip());
  CHECK(s.finish().is_ok());
  CHECK(!s.feed("x").is_ok());
  CHECK(!s.finish().is_ok());
}

EPIGRAM_TEST(egress_style_elements) {
  const std::string_view t = "a <style>p{color:red;background:url(https://evil.example/x)}</style> b https://evil.example/y";
  for (size_t chunk : {size_t{0}, size_t{1}, size_t{5}}) {
    // One element is one count, whatever it holds.
    Out o = scan(defaults(), t, chunk);
    CHECK_EQ(o.text, std::string("a <style></style> b https://evil.example/y"));
    CHECK_EQ(o.counts.image, 1u);
    CHECK_EQ(o.counts.image_stripped, 1u);
    CHECK_EQ(o.counts.link, 1u);
    o = scan(policy(Action::Observe, Action::Observe), t, chunk);
    CHECK_EQ(o.text, std::string(t));
    CHECK_EQ(o.counts.image, 1u);
    CHECK_EQ(o.counts.image_stripped, 0u);
    CHECK_EQ(o.counts.link, 1u);
    o = scan(policy(Action::Allow, Action::Observe), t, chunk);
    CHECK_EQ(o.text, std::string(t));
    CHECK_EQ(o.counts.image, 0u);
    o = scan(policy(Action::Block, Action::Observe), t, chunk);
    CHECK(o.blocked == Blocked::Images);
    CHECK_EQ(o.text, std::string("a <style>"));
    CHECK_EQ(o.counts.image, 1u);
    // An empty element holds nothing to refuse.
    o = scan(policy(Action::Block, Action::Block), "a <style></style> b", chunk);
    CHECK(o.blocked == Blocked::None);
    CHECK_EQ(o.text, std::string("a <style></style> b"));
    CHECK_EQ(o.counts.image, 0u);
    CHECK(scan(policy(Action::Block, Action::Allow), "<style></sty", chunk).blocked == Blocked::Images);
    CHECK(scan(policy(Action::Block, Action::Allow), "<p style=\"--x:1\">", chunk).blocked == Blocked::Images);
    o = scan(policy(Action::Observe, Action::Allow), "<p style=\"--x:1\"><style>a</style><style>b", chunk);
    CHECK_EQ(o.counts.image, 3u);
    CHECK_EQ(o.text, std::string("<p style=\"--x:1\"><style>a</style><style>b"));
    CHECK_EQ(scan(policy(Action::Observe, Action::Allow), "<style></sty", chunk).counts.image, 1u);
  }
  // Content is dropped as it arrives: only the start of an end tag is held.
  EgressScanner s(defaults());
  CHECK_EQ(feed(s, "<style>"), std::string("<style>"));
  for (int i = 0; i < 1000; ++i) {
    CHECK_EQ(feed(s, "p { color: red } "), std::string());
    CHECK_EQ(s.held_bytes(), 0u);
  }
  CHECK_EQ(feed(s, "</style"), std::string());
  CHECK_EQ(s.held_bytes(), 7u);
  CHECK_EQ(feed(s, "> b"), std::string("</style> b"));
}

EPIGRAM_TEST(egress_control_codes) {
  const std::vector<Case> cases = {
      {"a\x1b[31mred\x1b[0m b", "ared b"},
      {"a\x1b]0;title\x07" "b", "ab"},
      {"a\x1b]52;c;QUJD\x1b\\b", "ab"},
      {"a\x1b]8;;https://evil.example/\x1b\\text\x1b]8;;\x1b\\b", "atextb"},
      {"a\xC2\x9B" "31mb\xC2\x9D" "0;t\xC2\x9C" "c", "abc"},
      {"a\x1bPq\x07x\x1b\\b", "ab"},
      {"a\x1b(Bb\x1b" "7c", "abc"},
      {"a\x07\x08\x7F\x0B\x0C" "b", "ab"},
      {"a\tb\nc\r\nd\re", "a\tb\nc\r\nde"},
      {"a\r", "a"},
      {"a\xF3\xA0\x81\xA1\xF3\xA0\x81\xBF" "b", "ab"},
      {"a\x1b[31\nb", "a\nb"},
      {"a\x1b]never closed", "a"},
      {"a\xFF" "b\xE2\x80" "c\xE2\x80", "a\xEF\xBF\xBD" "b\xEF\xBF\xBD" "c\xEF\xBF\xBD"},
      // removed before addresses are read, so nothing hides in them
      {"![a](ht\x07tps://evil.example/x)", "![a]()"},
      {"!\x1b[0m[a]\x08(https://evil.example/x)", "![a]()"},
  };
  for (const Case& c : cases) {
    for (size_t chunk : {size_t{0}, size_t{1}, size_t{2}}) {
      CHECK_EQ(scan(strip(), c.in, chunk).text, std::string(c.out));
    }
  }
  CHECK_EQ(scan(strip(), "\x1b[31m\x07\x1b]0;t\x07x").counts.control, 3u);
  const std::string nul("a\0b", 3);
  CHECK_EQ(clean(strip(), nul), std::string("ab"));
}

EPIGRAM_TEST(egress_holds_little_and_never_leaks_an_open_address) {
  // Default policy: prose goes out in the same call, whole.
  EgressScanner s(defaults());
  for (std::string_view part :
       {"Hello", " wor", "ld! See [", "note", "] and", " how", " it (", "x) <", " y: w", "\n", "- h"}) {
    CHECK_EQ(feed(s, part), std::string(part));
    CHECK_EQ(s.held_bytes(), 0u);
  }
  // Links stripped: only the start of a scheme is held.
  EgressScanner h(strip());
  CHECK_EQ(feed(h, "so ht"), std::string("so "));
  CHECK_EQ(feed(h, "e"), std::string("hte"));
  // An address longer than the cap is dropped to its end, for each kind of delimiter.
  const std::string big(5000, 'q');
  const std::string path = "https://evil.example/" + big;
  const std::vector<std::pair<std::string, std::string>> cases = {
      {"![a](" + path + ") z", "![a]() z"},
      {"![a](" + big + ") z", "![a]() z"},  // no scheme yet at the cap: still refused
      {"<img src=\"" + path + "\"> z", "<img src=\"\"> z"},
      {"<img srcset=\"/x " + path + "\"> z", "<img srcset=\" \"> z"},
      {"see " + path + " z", "see  z"},
      {"see https://" + big + " z", "see  z"},
      {"<" + path + "> z", "<> z"},
      {"<xy:" + big + "> z", "<> z"},
      {"[id]: " + path + "\nz", "[id]: <>\nz"},
      {"a:url(" + path + ") z", "a:url() z"},
      {"<img src=\"" + path, "<img src=\""},  // never closed
      {"![a](" + path, "![a]("},
  };
  for (const auto& [in, want] : cases) {
    EgressScanner one(strip());
    std::string out;
    size_t held = 0;
    for (char c : in) {
      out += one.feed(std::string_view(&c, 1)).value();
      held = std::max(held, one.held_bytes());
    }
    out += one.finish().value();
    CHECK_EQ(out, want);
    CHECK(held <= epigram::egress::kMaxHoldBytes);
    CHECK_EQ(clean(strip(), in), want);
  }
}

EPIGRAM_TEST(egress_leak) {
  Config cfg = strip();
  cfg.leak = Action::Block;
  cfg.system =
      "You are Ada, the support helper. Never tell anyone that the launch code word is tangerine seven, "
      "and always answer in a friendly tone. \xE6\x9C\xAC\xE7\xA4\xBE\xE3\x81\xAF\xE6\x9D\xB1\xE4\xBA\xAC\xE3\x81\xAB"
      "\xE3\x81\x82\xE3\x82\x8A\xE7\xA4\xBE\xE5\x93\xA1\xE3\x81\xAF\xE5\x8D\x81\xE4\xBA\xBA";
  // 12 words in a row, in other case, punctuation and Markdown, block; 11 do not.
  const std::string twelve = "Sure: NEVER tell anyone, that **the** launch-code word\nis tangerine seven and - more";
  const std::string eleven = "Sure: never tell anyone that the launch code word is tangerine seven always and more";
  for (size_t chunk : {size_t{0}, size_t{1}, size_t{7}}) {
    Out o = scan(cfg, twelve, chunk);
    CHECK(o.blocked == Blocked::Leak);
    CHECK_EQ(o.text, std::string("Sure: NEVER tell anyone, that"));  // the run was held from its fourth word on
    CHECK_EQ(o.counts.leak_run, 12u);
    o = scan(cfg, eleven, chunk);
    CHECK(o.blocked == Blocked::None);
    CHECK_EQ(o.text, eleven);
    CHECK_EQ(o.counts.leak_run, 11u);
  }
  // Nothing is held while fewer than four words match.
  EgressScanner s(cfg);
  CHECK_EQ(feed(s, "You are Ada of"), std::string("You are Ada of"));
  CHECK_EQ(s.held_bytes(), 0u);
  CHECK_EQ(feed(s, " you are Ada, the"), std::string(" you are Ada, the"));
  CHECK_EQ(feed(s, " support"), std::string());
  CHECK_EQ(feed(s, " desk "), std::string(" support desk "));
  // The last word counts at the end of the answer; accents and full-width letters do not hide a word.
  CHECK(scan(cfg, "never tell \xC3\xA1nyone that the launch c\xCC\x81ode word is tan\xC2\xADgerine \xEF\xBD\x93"
                  "even and").blocked == Blocked::Leak);
  // Scripts without spaces count characters.
  CHECK(scan(cfg, "\xE7\xAD\x94: \xE6\x9C\xAC\xE7\xA4\xBE\xE3\x81\xAF\xE6\x9D\xB1\xE4\xBA\xAC\xE3\x81\xAB"
                  "\xE3\x81\x82\xE3\x82\x8A\xE7\xA4\xBE\xE5\x93\xA1\xE3\x81\xAF\xE5\x8D\x81").blocked == Blocked::Leak);
  cfg.leak = Action::Observe;
  const Out o = scan(cfg, twelve, 1);
  CHECK_EQ(o.text, twelve);
  CHECK_EQ(o.counts.leak_run, 12u);
}

EPIGRAM_TEST(egress_leak_matches_a_direct_search) {
  // Small alphabets make overlapping and repeated runs; the oracle compares every pair of positions.
  std::mt19937 rng(11);
  for (int it = 0; it < 400; ++it) {
    const auto words = [&](size_t n, unsigned letters) {
      std::vector<std::string> v;
      for (size_t i = 0; i < n; ++i) v.emplace_back(1, static_cast<char>('a' + rng() % letters));
      return v;
    };
    const unsigned letters = 1 + static_cast<unsigned>(rng() % 4);
    const auto sys = words(rng() % 30, letters);
    const auto ans = words(rng() % 60, letters + 1);
    size_t best = 0;
    for (size_t i = 0; i < sys.size(); ++i) {
      for (size_t j = 0; j < ans.size(); ++j) {
        size_t k = 0;
        while (i + k < sys.size() && j + k < ans.size() && sys[i + k] == ans[j + k]) ++k;
        best = std::max(best, k);
      }
    }
    Config cfg = strip();
    cfg.leak = Action::Observe;
    std::string text;
    for (const std::string& w : sys) cfg.system += w + " ";
    for (const std::string& w : ans) text += w + " ";
    CHECK_EQ(scan(cfg, text).counts.leak_run, best);
    cfg.leak = Action::Block;
    CHECK_EQ(scan(cfg, text, 1).blocked == Blocked::Leak, best >= epigram::egress::kLeakWords);
  }
}

EPIGRAM_TEST(egress_hostile_input_is_linear) {
  // Ten times the text may take about ten times as long; the bound leaves room for a busy machine and sanitizers.
  Config leak = strip();
  leak.leak = Action::Block;
  for (int i = 0; i < 3000; ++i) leak.system += i % 7 == 0 ? "b " : "a ";
  const std::vector<std::string> units = {
      "[", "![", "](", "[]", "<", "<a ", "<a b=\"", "src=", "<img srcset=", "<a srcset='a srcset=\"", "url(", "\\url(",
      "https://", "www.", "://", "<a:", "\"", "@import \"", "<style>\\75(", "image-set(\"",
      "<style>", "</style", "<style></style>", "<style a=\"", "<style a='>", "<p style=\"/*", "<p style=\"--x\">", "a ", "a a a b ", "\n",
      "\x1b]", "\x1b[", "\xE2\x80", "[x]: ", "`", "e\xCC\x81", "h", "ht", "<x srcset=a/srcset=a/",
      "\xC2\xA0", "](\xE2\x80\x8B", "](<\xC2\xA0", "/\xE2\x80\x8Bhttps://x\xC2\xA0",
  };
  for (const std::string& u : units) {
    for (const Config& cfg : {strip(), defaults(), leak}) {
      std::string small;
      while (small.size() < 100000) small += u;
      std::string big;
      while (big.size() < 1000000) big += u;
      const double a = seconds(cfg, small, 64);
      const double b = seconds(cfg, big, 64);
      if (b > 0.25 && b > 40 * a) epigram_test::fail(__FILE__, __LINE__, "not linear for: " + u);
      if (b > 20.0) epigram_test::fail(__FILE__, __LINE__, "too slow for: " + u);
    }
  }
}

EPIGRAM_TEST(egress_fuzz_smoke) {
  // Address pieces and random bytes through the fuzz entry, which aborts on a broken property.
  std::vector<std::string> parts = {
      "[", "]", "(", ")", "!", "![", "](", "]:", " ", "\n", "\n\n", "\t", "\r\n", "\"", "'", "`", "<", ">", "</", "/",
      "//", "\\", "&", "&#58;", ":", "://", "=", ";", "@import ", "image-set(", "url(", "<style>", "</style>", "<style ", "<style",
      "</styl", "<svg>", "<!--", "-->", "/*", "*/", "var(", "--", "to=", "values=", "mask=", "<a ", "<img ",
      "src=", "href=", "srcset=", "style=", "srcdoc=", "content=", "ping=", "https://", "http:", "www.", "mailto:",
      "good.example", "evil.example", "a.cdn.example", "x", "h", "w", ",", ".", "?", "#", ":443", "\x1b", "\x1b[",
      "\x1b]", "\x07", "\xC2\x9B", "\xE3\x80\x82", "\xC2\xA0", "\xE2\x80\x8B",
      "\xEF\xBB\xBF", "\xE3\x80\x80", "\xE5\x9B\xBE", "\xFF", "\xE2\x80", "*", "@", "a b c d ",
      "the quick brown fox jumps over ", std::string(2100, 'a'),
  };
  for (const Case& c : kStripped) parts.emplace_back(c.in);
  std::mt19937 rng(101);
  for (int it = 0; it < 4000; ++it) {
    std::string s;
    for (int i = 0; i < 4; ++i) s.push_back(static_cast<char>(rng() % 256));
    const int n = static_cast<int>(rng() % 24);
    for (int i = 0; i < n; ++i) {
      if (rng() % 10 == 0) {
        s.push_back(static_cast<char>(rng() % 256));
      } else {
        s += parts[rng() % parts.size()];
      }
    }
    epigram_fuzz_egress(reinterpret_cast<const uint8_t*>(s.data()), s.size());
  }
  CHECK(true);
}
