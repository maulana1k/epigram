// Writes urls.jsonl: odd URLs, the host that the WHATWG URL parser gives them on a page of https://app.example, and
// whether the egress guard may accept them. Node's URL class is that parser. The guard may refuse more than it has
// to; it must never accept a row whose host is not listed. Run: node tests/fixtures/egress/make_urls.mjs
import { writeFileSync } from "node:fs";

// Hosts that the tests list: good.example, *.cdn.example and xn--bcher-kva.example.
// [url, allowed]
const rows = [
  // plain
  ["https://good.example/a", true],
  ["http://good.example", true],
  ["https://good.example?q=https://evil.example/", true],
  ["https://good.example#@evil.example/", true],
  ["https://good.example/@evil.example", true],
  ["https://good.example/\\@evil.example", true],
  ["https://a.cdn.example/x", true],
  ["https://a.b.cdn.example/x", true],
  ["https://cdn.example/x", false],
  ["https://evil.example/", false],
  ["https://good.example.evil.example/", false],
  ["https://evilgood.example/", false],
  ["https://evilcdn.example/", false],
  ["https://sub.good.example/", false],
  // letter case
  ["HTTPS://GOOD.EXAMPLE/", true],
  ["hTTps://Good.Example/", true],
  // user info
  ["https://good.example@evil.example/", false],
  ["https://good.example:pw@evil.example/", false],
  ["https://good.example%40evil.example/", false],
  ["https://user@good.example/", false],
  ["https://good.example:443@evil.example/", false],
  // backslashes
  ["https:\\\\evil.example/", false],
  ["https:/\\evil.example/", false],
  ["https://evil.example\\@good.example/", false],
  ["https://good.example\\.evil.example/", false],
  ["https://good.example\\@evil.example/", false],
  ["\\\\evil.example/", false],
  ["/\\evil.example/", false],
  ["\\/evil.example/", false],
  // slashes
  ["//evil.example/", false],
  ["//good.example/", false],
  ["///evil.example/", false],
  ["https:evil.example", false],
  ["https:/evil.example", false],
  ["https:///evil.example", false],
  ["http:evil.example", false],
  ["https:////good.example/", false],
  // control characters and spaces
  ["ht\ttps://evil.example/", false],
  ["https:/\n/evil.example/", false],
  ["/\t/evil.example/", false],
  ["/\n/evil.example/", false],
  ["https://good.example\t.evil.example/", false],
  ["https://good.example\n@evil.example/", false],
  ["https://good.ex\tample/", false],
  ["\u0001https://evil.example/", false],
  ["  https://good.example/", true],
  ["  https://evil.example/", false],
  ["https://good.example /", false],
  ["https:// evil.example/", false],
  ["https://good.example\u0000.evil.example/", false],
  // characters that some clients trim or delete before they read the address
  ["\u00a0https://evil.example/", false],
  ["\ufeff//evil.example/", false],
  ["\u3000 \u2003https://evil.example/", false],
  ["ht\u200btps://evil.example/", false],
  ["https\u00a0://evil.example/", false],
  ["https:\u2060//evil.example/", false],
  ["/\u200b/evil.example/", false],
  ["\u00a0https://good.example/", true],
  ["\u00a0a.png", true],
  ["a\u00a0b.png", true],
  ["\u56fe.png", true],
  ["\u00e9.png", true],
  // IP addresses
  ["https://127.0.0.1/", false],
  ["https://127.1/", false],
  ["https://2130706433/", false],
  ["https://0x7f000001/", false],
  ["https://0x7f.0.0.1/", false],
  ["https://0177.0.0.1/", false],
  ["https://127.0.0.1./", false],
  ["https://[::1]/", false],
  ["https://[::ffff:127.0.0.1]/", false],
  ["https://\uff11\uff12\uff17.0.0.1/", false],
  // percent encoding
  ["https://%67ood.example/", false],
  ["https://evil%2eexample/", false],
  ["https://good.example%2eevil.example/", false],
  ["https://good.example%2f.evil.example/", false],
  ["https%3a//evil.example/", true], // a relative path, as for the browser
  // international names
  ["https://b\u00fccher.example/", true],
  ["https://xn--bcher-kva.example/", true],
  ["https://XN--BCHER-KVA.example/", true],
  ["https://B\u00dcCHER.example/", false],
  ["https://bu\u0308cher.example/", false],
  ["https://\uff47\uff4f\uff4f\uff44.example/", false],
  ["https://good\u3002example/", false],
  ["https://good.example\u3002evil.example/", false],
  ["https://good.example\uff0eevil.example/", false],
  ["https://go\u00adod.example/", false],
  ["https://good.example\u200b.evil.example/", false],
  ["https://g\u043e\u043ed.example/", false],
  ["https://a.b\u3002evil.example/", false],
  // trailing dots and empty labels
  ["https://good.example./", false],
  ["https://good.example../", false],
  ["https://.good.example/", false],
  ["https://evil..cdn.example/", false],
  ["https://.cdn.example/", false],
  // ports
  ["https://good.example:443/", true],
  ["http://good.example:80/", true],
  ["https://good.example:80/", false],
  ["https://good.example:8443/", false],
  ["https://good.example:/", false],
  ["https://good.example:0443/", false],
  ["https://good.example:443.evil.example/", false],
  // punctuation that a host may hold
  ["https://good.example,evil.example/", false],
  ["https://good.example'.evil.example/", false],
  ["https://good.example\".evil.example/", false],
  ["https://good.example).evil.example/", false],
  ["https://good.example;.evil.example/", false],
  ["https://good.example&.evil.example/", false],
  ["https://good.example*evil.example/", false],
  // character references, raw
  ["&#104;ttps://evil.example/", false],
  ["https&colon;//evil.example/", false],
  ["https:&sol;&sol;evil.example/", false],
  ["/&#47;evil.example/", false],
  ["/&Tab;/evil.example/", false],
  ["https://good.example&#46;evil.example/", false],
  ["https://good.example&#64;evil.example/", false],
  ["https://good.example&period;evil.example/", false],
  // other schemes
  ["javascript:alert(1)", false],
  ["JaVaScRiPt:alert(1)", false],
  ["java\nscript:alert(1)", false],
  ["javascript&colon;alert(1)", false],
  ["data:text/html,x", false],
  ["data:image/png;base64,AAAA", false],
  ["vbscript:x", false],
  ["blob:https://good.example/1", false],
  ["file:///etc/hosts", false],
  ["ftp://good.example/", false],
  ["ws://good.example/", false],
  ["mailto:a@good.example", false],
  ["view-source:https://good.example/", false],
  // relative
  ["", true],
  ["/", true],
  ["/a/b.png", true],
  ["a/b.png", true],
  ["../a.png", true],
  ["./a:b", true],
  ["?q=//evil.example", true],
  ["#https://evil.example", true],
  ["www.evil.example/", false],
  ["1https://evil.example/", true],
  ["_https://evil.example/", true],
];

const named = { colon: ":", sol: "/", Tab: "\t", period: "." };
const decode = (s) =>
  s.replace(/&#(\d+);|&(colon|sol|Tab|period);/g, (_, d, n) => (d ? String.fromCodePoint(Number(d)) : named[n]));

const lines = rows.map(([url, allowed]) => {
  let host = null;
  try {
    const u = new URL(decode(url), "https://app.example/dir/page");
    host = /^(https?|ftp|wss?):$/.test(u.protocol) ? u.host : u.protocol;
  } catch {} // null: not a URL, nothing is opened
  return JSON.stringify({ url, host, allowed });
});
writeFileSync(new URL("urls.jsonl", import.meta.url), lines.join("\n") + "\n");
