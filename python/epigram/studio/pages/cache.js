import { api, bytes, compact, exact, fmt, h, logHref, pages, plural, usd, when } from "../core.js";
import {
  callout, cells, codeBlock, confirmDialog, docsBtn, empty, errBox, facts, frame, head, iconBtn, loading, metric,
  openDrawer, refreshBtn, sec, skelStats, table, toast, two
} from "../ui.js";
import { pctOf } from "../records.js";
import { MISS, NOT_STORED } from "../timeline.js";

var SCOPES = { "public": "Everyone without a key", shared: "All tenants" }, FIRST = 10;
function span(s) { return s % 86400 === 0 ? s / 86400 + " d" : s % 3600 === 0 ? s / 3600 + " h" : s % 60 === 0 ? s / 60 + " min" : s + " s"; }
function why(m) { return m.not_stored ? "Its answer was not stored: " + (NOT_STORED[m.not_stored] || "of another reason") : (MISS[m.reason] || MISS.no_entry).replace(/^./, function (c) { return c.toUpperCase(); }); }
function left(e) { var s = e.expires_at - Date.now() / 1000; return s <= 0 ? "Expired" : "in " + (s < 60 ? "under a minute" : s < 7200 ? fmt(Math.floor(s / 60)) + " min" : s < 172800 ? fmt(s / 3600) + " h" : fmt(s / 86400) + " d"); }

// Cache: is it worth it, per route and why not, and what is stored now. The prefix cache of local models is at the end.
pages.cache = function () {
  var gone = false, all = false, data = null;
  var clear = h("button", { class: "btn", text: "Clear all", disabled: true, onclick: clearAll });
  head("Cache", "Studio never shows a cached answer, because it can hold personal data", [refreshBtn(load), clear]);
  var out = frame(null, [skelStats(), loading(6)]);
  function act(path, body, says) {
    api(path, { method: "POST", body: body }).then(function (d) { toast(says(d)); load(); }).catch(function (e) { toast(String(e.message || e), "err"); load(); });
  }
  function clearAll() {
    confirmDialog("Clear the answer cache?", "Every stored answer is deleted, for all tenants. The next request of each kind calls the model again, which can cost money.", "Clear all").then(function (yes) {
      if (yes) act("/cache/clear", undefined, function (d) { return plural(d.removed, "answer") + " deleted"; });
    });
  }
  function clearOne(e) {
    confirmDialog("Delete this stored answer?", "It was stored " + exact(e.created_at * 1000) + (e.route ? " by " + e.route : "") + ". The next request like it calls the model again, which can cost money.", "Delete").then(function (yes) {
      if (yes) act("/cache/remove", { id: e.id, created_at: e.created_at }, function () { return "Answer deleted"; });
    });
  }
  function owner(e) { return e.tenant || SCOPES[e.scope] || "-"; }
  function openEntry(e) {
    openDrawer("entry:" + e.id, "Stored answer", left(e) === "Expired" ? "Expired" : "Expires " + left(e), [facts([["Route", e.route ? h("span", { class: "mono", text: e.route }) : "Unknown: no request, or more than one, fits it"], e.request_id ? ["Made by", h("a", { class: "text-link", href: logHref(e.request_id), text: "Open the request" })] : null, ["Used by", owner(e)], ["Model", e.model ? h("span", { class: "mono", text: e.model }) : "-"],
      ["Each hit saves", usd(e.saves_usd)], ["Size", bytes(e.size)], ["Stored", exact(e.created_at * 1000)], ["Last used", exact(e.last_used_at * 1000)], ["Expires", exact(e.expires_at * 1000)]]),
      h("p", { class: "muted small under", text: "The answer itself is never shown, because it can hold personal data" })]);
  }
  function answers(d) {
    var st = d.entries, rest = all ? 0 : st.list.length - FIRST;
    var el = sec("Stored answers", st.count > st.list.length ? "The last used " + fmt(st.list.length) + " of " + fmt(st.count) : null, null, table([{ label: "Route" }, { label: "Each hit saves", num: 1, opt: 1 }, { label: "Expires", num: 1 }, { label: "" }], st.list.slice(0, all ? st.list.length : FIRST).map(function (e) {
      var del = iconBtn("trash", "Delete this stored answer", function (ev) { ev.stopPropagation(); clearOne(e); }); del.classList.add("del");
      return h("tr", { class: "click", onclick: function () { openEntry(e); } }, h("td", { class: "name" }, two(e.route ? h("span", { class: "mono", text: e.route }) : h("span", { class: "muted", text: "Unknown" }), owner(e))), h("td", { class: "num opt", text: usd(e.saves_usd) }),
        h("td", { class: "num dim", title: exact(e.expires_at * 1000), text: left(e) }), h("td", { class: "act" }, h("div", null, del)));
    }), empty("Nothing is stored now", "Send a request to a cached route. Its answer is stored after it was sent.", h("a", { class: "btn", href: "#/playground", text: "Open Playground" }), "cache")));
    if (rest > 0) el.appendChild(h("button", { class: "more", text: "Show " + fmt(rest) + " more", onclick: function () { all = true; draw(data); } }));
    return el;
  }
  function draw(d) {
    var hits = 0, misses = 0, saved = 0, st = d.entries, parts = [], held = document.activeElement;
    data = d;
    d.routes.forEach(function (r) { hits += r.hits; misses += r.misses; saved += r.saved_usd; });
    clear.disabled = !st.count;
    if (!d.routes.length && !st.count) {
      parts.push(h("div", { class: "teach" }, empty("No route uses the cache", "Put @cache under the decorator of a route. An equal request then gets the stored answer, without a model call.", docsBtn("epigram docs read guides/caching"), "cache"),
        codeBlock('from epigram import cache, chat\n\n@chat(model="<model>")\n@cache(ttl="1h")\nasync def post(req, ctx):\n    ...')));
    } else {
      d.routes.filter(function (r) { return r.not_keyed; }).forEach(function (r) {
        parts.push(callout("warn", h("p", { text: "Requests to " + r.route + " are not cached: their input holds a value that the cache key cannot read. The log names it." })));
      });
      parts.push(cells(metric("Hit rate", pctOf(hits, hits + misses), hits + misses ? fmt(hits) + " of " + plural(hits + misses, "request") : "no request to a cached route yet"), metric("Saved", usd(saved), hits ? "by " + plural(hits, "hit") : "no hit yet"),
        metric("Stored answers", fmt(st.count), "for all tenants"), metric("Size", bytes(st.bytes), "of " + bytes(d.max_bytes) + " at most"),
        sec("By route", null, null, table([{ label: "Route" }, { label: "Hit rate", num: 1 }, { label: "Requests", num: 1, opt: 1 }, { label: "Kept for", num: 1, opt: 1 }], d.routes.map(function (r) {
          return h("tr", null, h("td", { class: "mono name", title: r.route, text: r.route }), h("td", { class: "num", text: pctOf(r.hits, r.hits + r.misses) }), h("td", { class: "num opt", text: fmt(r.hits + r.misses) }), h("td", { class: "num dim opt", text: r.options ? span(r.options.ttl_s) : "Not cached now" }));
        }), empty("No route uses @cache now", "Put @cache under the decorator of a route.", null, "cache")), "w2"),
        sec("Why requests missed", null, null, table([{ label: "Reason" }, { label: "Requests", num: 1 }, { label: "Last", num: 1, opt: 1 }], d.misses.map(function (m) {
          return h("tr", { class: "click", title: "Open the last one", onclick: function () { location.hash = logHref(m.request_id); } }, h("td", { class: "clip", title: why(m), text: why(m) }), h("td", { class: "num", text: fmt(m.count) }), h("td", { class: "num dim opt" }, when(m.ts)));
        }), empty("No misses", hits ? "Every request was answered from the cache." : "Send the same request twice from the Playground. The second one is a hit.", null, "check")), "w2"),
        answers(d)));
    }
    if (d.prefix.length) parts.push(cells(sec("Prefix cache of local models", "Start of a prompt that a model did not read again, since the app started", null, table([{ label: "Model" }, { label: "Hits", num: 1 }, { label: "Misses", num: 1 }, { label: "Tokens reused", num: 1 }], d.prefix.map(function (p) {
      return h("tr", null, h("td", { class: "name" }, h("span", { class: "mono", text: p.model }), !p.on || !p.loaded ? h("span", { class: "says", text: p.on ? "not loaded" : "off" }) : null), h("td", { class: "num", text: fmt(p.hits) }), h("td", { class: "num", text: fmt(p.misses) }), h("td", { class: "num", title: fmt(p.tokens_reused), text: compact(p.tokens_reused) }));
    })))));
    out.replaceChildren.apply(out, parts);
    if (held === clear && clear.disabled) document.querySelector("#page-actions .icon-btn").focus({ preventScroll: true });
  }
  function load() { api("/cache").then(function (d) { if (!gone) draw(d); }).catch(function (e) { if (!gone) out.replaceChildren(errBox(e)); }); }
  load();
  return function () { gone = true; };
};
