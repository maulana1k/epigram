/* epigram Studio, the request records behind Overview, Logs and Usage: the feed, counting over them, and what the
   guards of a request did. */
import { api, fixed, fmt, h, ms } from "./core.js";
import { callout, pill } from "./ui.js";

// ---------- the feed ----------
// The first call gets the last 200 records; later calls follow the cursor, so nothing is read twice.
var FEED_MAX = 2000;
// `total` counts every request in the log, also those that were not loaded.
export var feed = { records: [], cursor: "", busy: null, total: 0 };
export function syncFeed() {
  if (feed.busy) return feed.busy;
  feed.busy = (function step(round) {
    var had = !!feed.cursor;
    return api("/logs" + (had ? "?after=" + encodeURIComponent(feed.cursor) : "")).then(function (d) {
      if (d.cursor) feed.cursor = d.cursor;
      feed.total += d.matched;
      if (d.records.length) feed.records = feed.records.concat(d.records).slice(-FEED_MAX);
      if (had && d.records.length >= 200 && round < 10) return step(round + 1);
    });
  })(0).then(function () { feed.busy = null; return feed.records; }, function (e) { feed.busy = null; throw e; });
  return feed.busy;
}
export function buckets(records, t0, t1, n) {
  var out = [], w = (t1 - t0) / n;
  for (var i = 0; i < n; i++) out.push({ t0: t0 + i * w, t1: t0 + (i + 1) * w, recs: [] });
  records.forEach(function (r) { if (r.ts >= t0 && r.ts < t1) out[Math.min(n - 1, Math.floor((r.ts - t0) / w))].recs.push(r); });
  return out;
}
export function sum(recs, key) { return recs.reduce(function (a, r) { return a + (Number(r[key]) || 0); }, 0); }
export function isError(r) { return r.status >= 400; }
// Two lists of records as one, oldest first. A record that is in both is there once.
export function mergeRecords(a, b) {
  var seen = {};
  return a.concat(b).filter(function (r) { if (seen[r.cursor]) return false; seen[r.cursor] = 1; return true; }).sort(function (x, y) { return x.ts - y.ts; });
}
// How a request ended when it did not end well: { tone, word, why }, or null. `why` can end a sentence, and may be empty.
var WHY = { unauthorized: "it had no valid API key", forbidden: "its key may not do this", invalid_request: "its input is not valid", not_found: "nothing exists at that address", rate_limited: "its key reached the limit per minute",
  budget_exceeded: "its budget is spent", guard_blocked: "a guard blocked it", guard_unavailable: "a guard could not check it", schema_failed: "the answer did not match the schema", input_too_large: "its input is too long",
  idempotency_conflict: "its Idempotency-Key was used before", run_conflict: "the run was decided already", provider_key_missing: "the tenant has no provider key", unsupported_media_type: "the route cannot read this type of body",
  timeout: "it waited too long for an answer", request_timeout: "it ran longer than request_timeout_s", upstream_unavailable: "no model could answer" };
export function outcome(r) {
  if (r.cancelled) return { tone: "warn", word: "Cut off", why: "the client disconnected" };
  if (r.status < 400) return null;
  return { tone: r.status >= 500 ? "err" : "warn", word: r.status >= 500 ? "Failed" : "Refused", why: WHY[r.error_code] || "" };
}
export function feedSpan() {
  var now = Date.now(), first = feed.records.length ? feed.records[0].ts : now;
  return { t0: now - Math.max(now - first, 5 * 60000) * 1.02, t1: now };
}

// ---------- guards: what the checks of a request did, from the record's audit entries ----------
// Records hold actions, rule ids, scores and counts. They never hold the matched text or a URL.
// Strongest first: a row shows the first one that applies.
var GUARD_ACTIONS = { block: ["err", "Blocked"], error: ["fail", "Check error"], would_block: ["warn", "Would block"], strip: ["", "Stripped"], mask: ["", "Masked"], replace: ["", "Replaced"], retry: ["", "Retried"], pass: ["", "Passed"] };
var GUARD_ORDER = Object.keys(GUARD_ACTIONS);
export function guardPill(action) { var a = GUARD_ACTIONS[action] || ["", String(action)]; return pill(a[0], a[1]); }
export function guardDid() { var acts = Array.prototype.slice.call(arguments); return function (r) { return (r.guard_hits || []).some(function (g) { return acts.indexOf(g.action) >= 0; }); }; }
export function guardName(check) { return String(check).replace(/_/g, " "); }
export function guardSorted(hits) { return hits.slice().sort(function (a, b) { return GUARD_ORDER.indexOf(a.action) - GUARD_ORDER.indexOf(b.action); }); }
// What inside a check matched: rule ids, else the kinds of personal data or hidden characters, else which custom guard.
export function guardRules(g) {
  if (g.rules && g.rules.length) return g.rules;
  if (g.check === "pii" || g.check === "hidden_text") return Object.keys(g.counts || {});
  return (g.guards || []).map(function (n) { return "guard " + n; });
}
export function guardCounts(g) { return Object.keys(g.counts || {}).map(function (k) { return guardName(k) + " " + fmt(g.counts[k]); }).join(", "); }
// One check in one line, for a tooltip.
function guardLine(g) {
  return [g.side + " " + guardName(g.check) + ": " + (GUARD_ACTIONS[g.action] || ["", g.action])[1].toLowerCase(), g.rules && g.rules.length ? "rules " + g.rules.join(", ") : guardRules(g).join(", "),
    g.score != null ? "score " + fmt(g.score, 4) : "", g.mode ? g.mode + " mode" : "", g.ms != null ? ms(g.ms) : ""].filter(Boolean).join(", ");
}
// The guards of a request in one table cell: the strongest result, then what each check matched.
export function guardCell(r) {
  var hits = guardSorted(r.guard_hits || []);
  if (!hits.length) return h("span", { class: "muted", text: "-" });
  var names = hits.map(function (g) { return [guardName(g.check)].concat(guardRules(g)).join(" "); }).filter(function (v, i, a) { return a.indexOf(v) === i; });
  return h("span", { class: "guard-cell", title: hits.map(guardLine).join("\n") }, guardPill(hits[0].action), h("span", { class: "dim opt", text: names.join(", ") }));
}
// Says when guards only observe. Read from the newest entry of each check per route, under the route's newest policy,
// so it goes away with the first request after the setting changed.
var GUARD_FIX = { injection: 'injection = "block"', untrusted: 'untrusted = "drop"', links: 'links = "strip"', images: 'images = "strip"', moderation: 'moderation = "block"', leak: 'leak="block" on guard.output' };
export function guardNotice(recs) {
  var last = {}, whole = [], single = [];
  recs.forEach(function (r) {
    var g = r.guard;
    if (!g) return;
    if (!last[r.route] || last[r.route].policy !== g.policy) last[r.route] = { policy: g.policy, modes: {} };
    ["input", "output"].forEach(function (side) { ((g[side] || {}).checks || []).forEach(function (c) { last[r.route].modes[side + "|" + c.check] = c.mode; }); });
  });
  Object.keys(last).sort().forEach(function (route) {
    var modes = last[route].modes, all = {};
    // These checks have no observe setting of their own, so their mode is the mode of the side.
    Object.keys(modes).forEach(function (k) { var p = k.split("|"); if (!GUARD_FIX[p[1]] && modes[k] === "observe") all[p[0]] = 1; });
    if (Object.keys(all).length) whole.push(route);
    Object.keys(modes).forEach(function (k) { var p = k.split("|"); if (GUARD_FIX[p[1]] && modes[k] === "observe" && !all[p[0]] && single.indexOf(p[1]) < 0) single.push(p[1]); });
  });
  if (!whole.length && !single.length) return null;
  function names(list) { return list.slice(0, 3).join(", ") + (list.length > 3 ? " and " + fmt(list.length - 3) + " more" : ""); }
  var lines = [];
  if (whole.length) lines.push(h("p", { text: "Guards on " + names(whole) + " only observe. A request they would block goes through; masking and stripping still happen. To block, set mode = \"enforce\" under [guard] in epigram.toml, or on the route's guard." }));
  if (single.length) lines.push(h("p", { text: "Only observing: " + single.map(guardName).join(", ") + ". What they find is recorded and goes through. To act on it, set " + single.map(function (c) { return GUARD_FIX[c]; }).join(", ") + (single.every(function (c) { return c === "leak"; }) ? "." : " under [guard] in epigram.toml.") }));
  return callout("", lines);
}

// ---------- counting ----------
export function quant(values, q) {
  var v = values.filter(function (x) { return x != null; }).sort(function (a, b) { return a - b; });
  return v.length ? v[Math.min(v.length - 1, Math.floor(q * v.length))] : null;
}
export function pluck(recs, key) { return recs.map(function (r) { return r[key]; }); }
export function groupBy(recs, key) {
  var map = {}, out = [];
  recs.forEach(function (r) { var k = typeof key === "function" ? key(r) : r[key]; if (k == null || k === "") return; if (!map[k]) { map[k] = { k: k, recs: [] }; out.push(map[k]); } map[k].recs.push(r); });
  return out.sort(function (a, b) { return b.recs.length - a.recs.length; });
}
export function pctOf(a, b) { var p = b ? 100 * a / b : 0; return !b ? "-" : (p === 0 || p === 100 ? p : fixed(p, 1)) + "%"; }
