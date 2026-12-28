/* epigram Studio, shared base: DOM helpers, calls to the Studio API, number and time formats, the page registry, the
   URL state, and the state two pages share. No dependency and no build step: native ES modules.
   All text from the server (logs, model output, routes) is inserted with textContent, never as HTML.

   An imported name cannot be assigned from another file. State that is replaced as a whole (`Q`, `shown`) is replaced by
   a function here; state that is an object (`play`, `feed`) is changed in place. */
var API = "/_epigram/api";
export var DEV_KEY = (document.querySelector('meta[name="epigram-dev-key"]') || {}).content || "";
if (DEV_KEY.indexOf("{{") === 0) DEV_KEY = "";
var SVG_NS = "http://www.w3.org/2000/svg";
export var main = document.getElementById("main"), root = document.documentElement;

// ---------- helpers ----------
export function h(tag, props) {
  var el = document.createElement(tag);
  props = props || {};
  Object.keys(props).forEach(function (k) {
    var v = props[k];
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.slice(0, 2) === "on") el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, "");
    else if (v !== false && v != null) el.setAttribute(k, v);
  });
  for (var i = 2; i < arguments.length; i++) add(el, arguments[i]);
  return el;
}
export function add(el, c) {
  if (c == null || c === false) return;
  if (Array.isArray(c)) c.forEach(function (x) { add(el, x); });
  else el.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
}
export function s(tag, attrs) {
  var el = document.createElementNS(SVG_NS, tag);
  Object.keys(attrs || {}).forEach(function (k) { if (attrs[k] != null) el.setAttribute(k, attrs[k]); });
  for (var i = 2; i < arguments.length; i++) add(el, arguments[i]);
  return el;
}
export function icon(name) { return s("svg", { class: "ic", "aria-hidden": "true" }, s("use", { href: "#i-" + name })); }
export var KEY_MOD = /Mac|iPhone|iPad/.test(navigator.platform || "") ? "\u2318" : "Ctrl+";
export var reduced = window.matchMedia ? matchMedia("(prefers-reduced-motion: reduce)") : { matches: false };

// Every call to the Studio API. One bar for the whole page says that epigram dev stopped (a network failure), or that it
// runs without the app: an error page instead of JSON, or no answer at all, which is how a failed start looks from here.
// The next good answer hides it.
export var appBtn = document.getElementById("app-btn");
var offlineEl = document.getElementById("offline"), connText = document.getElementById("conn-text"), connDot = document.getElementById("conn-dot");
var SLOW_MS = 3000, BEAT_MS = 5000, lastGood = Date.now(), beating = false;
function online(how) {
  if (how === "ok") lastGood = Date.now();
  offlineEl.hidden = how === "ok"; connDot.className = "dot " + (how === "ok" ? "ok" : "err");
  Array.prototype.forEach.call(offlineEl.querySelectorAll("[data-when]"), function (el) { el.hidden = el.getAttribute("data-when") !== how; });
  connText.textContent = how === "ok" ? "Connected" : "Not connected";
}
// Not every page asks again by itself, so a quiet one checks that the app still answers.
setInterval(function () {
  if (beating || document.hidden || Date.now() - lastGood < BEAT_MS) return;
  beating = true;
  api("/folder").catch(function () {}).then(function () { beating = false; });
}, BEAT_MS);
export function api(path, opts) {
  opts = opts || {};
  var headers = { "X-Epigram-Studio": "1" };
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  var asked = Date.now(), slow = opts.method && opts.method !== "GET" ? null : setTimeout(function () { if (lastGood < asked) online("broken"); }, SLOW_MS);
  return fetch(API + path, { method: opts.method || "GET", headers: headers, body: opts.body === undefined ? undefined : JSON.stringify(opts.body) })
    .then(function (res) {
      return res.json().then(function (data) { online("ok"); return data; }, function () { online(res.status >= 500 ? "broken" : "ok"); return {}; }).then(function (data) {
        clearTimeout(slow);
        if (!res.ok) { var err = new Error((data.error && data.error.message) || "request failed (" + res.status + ")"); err.status = res.status; throw err; }
        return data;
      });
    }, function () { clearTimeout(slow); online("gone"); throw new Error("No answer from epigram dev. Is it still running?"); });
}
export function fmt(n, d) { return n == null ? "-" : Number(n).toLocaleString(undefined, { maximumFractionDigits: d == null ? 0 : d }); }
export function compact(n) {
  if (n == null) return "-";
  var a = Math.abs(n);
  if (a >= 1e9) return fmt(n / 1e9, 2) + "B";
  if (a >= 1e6) return fmt(n / 1e6, 2) + "M";
  if (a >= 1e4) return fmt(n / 1e3, 1) + "k";
  return fmt(n, a < 10 && a % 1 ? 2 : 0);
}
// Dollars: 2 decimals, and 4 or 6 when a small amount needs them ($0.05, $0.1760, $0.000012), so columns line up.
export function usd(n) {
  if (n == null) return "-";
  var a = Math.abs(n);
  return "$" + Number(n).toFixed(a >= 1 || a === +a.toFixed(2) ? 2 : a >= 0.01 || a === +a.toFixed(4) ? 4 : 6);
}
export function fixed(n, d) { return Number(n).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }); }
export function bytes(n) { return n >= 1073741824 ? fmt(n / 1073741824, 1) + " GiB" : n >= 1048576 ? fmt(n / 1048576, 1) + " MiB" : n >= 1024 ? fmt(n / 1024, 1) + " KiB" : plural(n, "byte"); }
export function ms(v) { return v == null ? "-" : fixed(v, v < 1 ? 2 : v < 10 ? 1 : 0) + " ms"; }
export function plural(n, one, many) { return fmt(n) + " " + (n === 1 ? one : many || one + "s"); }
// A calendar date from an ISO string (2026-12-15 or a full timestamp); anything else is shown as it is.
export function day(iso) {
  if (!/^\d{4}-\d{2}-\d{2}/.test(String(iso || ""))) return iso || "-";
  var d = new Date(String(iso).length === 10 ? iso + "T00:00:00Z" : iso);
  return isNaN(d) ? iso : d.toLocaleDateString([], { day: "numeric", month: "short", year: "numeric", timeZone: String(iso).length === 10 ? "UTC" : undefined });
}
export function clock(t, withSeconds) {
  return new Date(t).toLocaleTimeString([], withSeconds ? { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false } : { hour: "2-digit", minute: "2-digit", hour12: false });
}
export function dayClock(t) { return new Date(t).toLocaleDateString([], { day: "numeric", month: "short" }) + ", " + clock(t); }
export function exact(t) { return new Date(t).toLocaleString([], { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }); }
// "12 s ago", "4 min ago", "3 h ago", then the date. The exact time is in the tooltip; a ticker keeps the text fresh.
function rel(t) {
  var d = Math.max(0, (Date.now() - t) / 1000);
  if (d < 5) return "just now";
  if (d < 60) return Math.floor(d) + " s ago";
  if (d < 3600) return Math.floor(d / 60) + " min ago";
  if (d < 86400) return Math.floor(d / 3600) + " h ago";
  return dayClock(t);
}
export function when(t) { return h("time", { "data-ts": String(t), datetime: new Date(t).toISOString(), title: exact(t), text: rel(t) }); }
setInterval(function () {
  Array.prototype.forEach.call(document.querySelectorAll("time[data-ts]"), function (el) { el.textContent = rel(Number(el.getAttribute("data-ts"))); });
}, 15000);
// Numbers that change while the page is open (a filter, a new record) fade in once; the first ones never move.
var shown = {};
export function changed(key, value) { var was = shown[key]; shown[key] = value; return was !== undefined && was !== value && !reduced.matches; }
// A page that opens starts afresh.
export function forgetShown() { shown = {}; }

// ---------- URL state: #/page/arg?key=value ----------
// Filters and the open row live in the hash query, so a refresh or the back button brings them back. Writing it
// uses replaceState, which does not re-render the page.
export var Q = {};
export function readQuery(text) {
  Q = {};
  text.split("&").forEach(function (kv) {
    if (!kv) return;
    var i = kv.indexOf("=");
    try { Q[decodeURIComponent(i < 0 ? kv : kv.slice(0, i))] = decodeURIComponent(i < 0 ? "" : kv.slice(i + 1)); } catch (e) { /* skip a malformed pair */ }
  });
}
export function setQuery(patch) {
  Object.keys(patch).forEach(function (k) { if (patch[k] === "" || patch[k] == null) delete Q[k]; else Q[k] = String(patch[k]); });
  var base = location.hash.split("?")[0] || "#/overview", qs = Object.keys(Q).map(function (k) { return encodeURIComponent(k) + "=" + encodeURIComponent(Q[k]); }).join("&");
  history.replaceState(null, "", base + (qs ? "?" + qs : ""));
}

// ---------- pages ----------
// Every page registers itself: `pages.<name> = function (main, arg) {...}` in a file under pages/. It draws into `main`,
// gets what follows its name in the address (or null), and may return a function that stops its timers. The server puts
// every file of pages/ into the page, so no list names them. An entry in the menu is a link in index.html.
export var pages = {};
// What the search offers beside the menu entries: { group, label, icon, href }. Groups: Pages, Actions.
// Within a group the order is that of the file names.
export var searchItems = [];
export function logHref(rid) { return "#/logs?id=" + encodeURIComponent(rid); }

// ---------- state two pages share ----------
// The Playground: the picked route and the conversation. Routes, Overview and the search open it on a route.
export var play = { messages: [], routePath: null };
export function tryRoute(path) { play.routePath = path; play.messages = []; location.hash = "#/playground"; }

// ---------- formats of several pages ----------
export function pct(x, d) { return x == null ? "-" : fmt(100 * x, d == null ? 1 : d) + "%"; }
export function score(v) { return v == null ? "-" : fixed(v, 3); }
export function signed(v, d) { return v == null ? "-" : (v > 0 ? "+" : "") + fixed(v, d == null ? 3 : d); }
