import { api, fmt, h, ms, pages, plural, Q, setQuery, when } from "../core.js";
import {
  addFilter, empty, errBox, filters, frame, head, iconBtn, loading, picker, saveFile, searchBox, statusEl, table, tabs, two
} from "../ui.js";
import { groupBy, guardCell, guardDid, guardName, guardNotice, guardRules, isError, mergeRecords } from "../records.js";
import { fileLink } from "../editor.js";
import { openException, openRequest } from "../request.js";
import { fromCache } from "../timeline.js";

var MAX_ROWS = 500, logState = { paused: false };
function hasHit(r) { return (r.guard_hits || []).length > 0; }
var VIEWS = [["all", "All requests", function () { return true; }], ["errors", "Errors", isError], ["exceptions", "Exceptions", null], ["guard", "Guard hits", hasHit],
  ["would", "Would be blocked", guardDid("would_block")], ["cancelled", "Cancelled", function (r) { return r.cancelled; }]];
// Logs: every request, newest first, live by default. A row opens the drawer with everything the request did. The view
// Exceptions lists what the code of the app raised, one row per cause. The view, the filters and the open row are in
// the address.
pages.logs = function (root, arg) {
  var note = h("span"), search = searchBox("Route, text or ID"), dl = h("datalist", { id: "routes-dl" }), paths = {};
  search.input.setAttribute("list", "routes-dl");
  var status = h("input", { type: "text", inputmode: "numeric", maxlength: "3", placeholder: "All", "aria-label": "Status code" }), statusBox = h("label", { class: "filter" }, h("span", { class: "k", text: "Status" }), status);
  var seen = VIEWS.some(function (v) { return v[0] === Q.view; }) ? Q.view : "all", only = { model: Q.model || "", key: Q.key || "", rule: Q.rule || "" };
  var rows = [], cursor = "", timer = null, gone = false, gen = 0, fresh = {}, first = true, openId = Q.id || Q.request || null;
  // The failed requests come from the whole log, the other views from the loaded rows. Both totals cover the whole log.
  var fails = null, matched = 0, failed = 0;
  var errors = null, recorder = {}, errTimer = null, openError = Q.error || null;
  search.input.value = arg || Q.route || Q.q || ""; status.value = Q.status || "";
  if (arg || Q.route) paths[search.input.value] = 1;
  var views = tabs(VIEWS, seen, function (id) { seen = id; only.rule = ""; setQuery({ view: id === "all" ? "" : id, rule: "" }); if (id === "errors") loadFails(); draw(); }, "View");
  // A filter shows once it is added from the menu or has a value.
  var added = {}, adder = addFilter(function () { return unused().map(function (f) { return [f[1], function () { added[f[0]] = 1; paintFilters(); if (picks[f[0]]) picks[f[0]].open(); else status.focus(); }]; }); });
  var picks = { model: narrow("model", "Model"), key: narrow("key", "Key"), rule: narrow("rule", "Rule") };
  function narrow(name, label) { return picker({ items: [], label: label, onPick: function (v) { var q = {}; only[name] = q[name] = v; setQuery(q); draw(); } }); }
  function clear() { search.input.value = ""; status.value = ""; only = { model: "", key: "", rule: "" }; added = {}; if (seen !== "exceptions") seen = "all"; views.set(seen); setQuery({ model: "", key: "", view: seen === "all" ? "" : seen, rule: "" }); reset(); }
  var clearBtn = h("button", { class: "more", text: "Clear filters", onclick: clear });
  var liveBtn = h("button", { class: "btn", onclick: function () { logState.paused = !logState.paused; paint(); if (!logState.paused) { poll(true); pollErrors(); } } });
  function paint() {
    liveBtn.replaceChildren(h("span", { class: "dot " + (logState.paused ? "" : "ok pulse") }), logState.paused ? "Paused" : "Live");
    liveBtn.title = logState.paused ? "Resume the live feed" : "Pause the live feed";
    liveBtn.setAttribute("aria-pressed", String(!logState.paused));
  }
  paint();
  head("Logs", "", [iconBtn("download", "Download the loaded records as JSON", function () { saveFile("epigram-logs.json", JSON.stringify(source(), null, 2), "application/json"); }), liveBtn], views);
  var tell = h("div", { class: "slot" }), out = h("div", { class: "page-table" }, loading(8));
  frame(null, [dl, filters(search.el, statusBox, picks.model.el, picks.key.el, picks.rule.el, adder, clearBtn, note), tell, out]);
  paintFilters();
  function text() { return search.input.value.trim(); }
  function narrowed() { return !!(text() || status.value.trim() || only.model || only.key || only.rule); }
  // The filters of this view that are not in the row yet: [name, label].
  function unused() {
    return [["status", "Status"], ["model", "Model"], ["key", "Key"], ["rule", "Rule"]].filter(function (f) {
      return seen !== "exceptions" && (f[0] !== "rule" || guards()) && !added[f[0]] && !(f[0] === "status" ? status.value.trim() : only[f[0]]);
    });
  }
  function guards() { return seen === "guard" || seen === "would"; }
  function ruleKeys(r) {
    var keys = {};
    (r.guard_hits || []).forEach(function (g) {
      if (seen === "would" && g.action !== "would_block") return;
      var found = guardRules(g); (found.length ? found : [""]).forEach(function (x) { keys[guardName(g.check) + (x ? " " + x : "")] = 1; });
    });
    return Object.keys(keys);
  }
  // The filters follow the loaded rows: a count per view and rule, and the models and keys they name.
  function paintFilters() {
    function uniq(key) { return groupBy(source(), key).map(function (g) { return g.k; }).sort(); }
    function fill(name, items) { var v = only[name]; if (v && !items.some(function (it) { return it[0] === v; })) items.push([v, v]); picks[name].fill([["", "All"]].concat(items), v); }
    var byRule = {}, plain = seen === "exceptions";
    if (guards()) rows.filter(viewOf()).forEach(function (r) { ruleKeys(r).forEach(function (k) { byRule[k] = (byRule[k] || 0) + 1; }); });
    VIEWS.forEach(function (v) { views.count(v[0], v[0] === "all" ? fmt(matched) : v[0] === "errors" ? fmt(failed) : v[2] ? fmt(rows.filter(v[2]).length) : errors ? fmt(errors.length) : ""); });
    fill("model", uniq("model").map(function (m) { return [m, m]; }));
    fill("key", uniq("key_id").map(function (k) { return [k, k.slice(0, 12)]; }));
    fill("rule", Object.keys(byRule).sort(function (a, b) { return byRule[b] - byRule[a]; }).map(function (k) { return [k, k, fmt(byRule[k])]; }));
    var off = unused().map(function (f) { return f[0]; });
    function idle(name) { return plain || off.indexOf(name) >= 0; }
    statusBox.hidden = idle("status"); picks.model.el.hidden = idle("model"); picks.key.el.hidden = idle("key"); picks.rule.el.hidden = !guards() || idle("rule");
    adder.hidden = !off.length;
    clearBtn.hidden = plain || !narrowed();
  }
  function source() { return seen === "errors" ? fails || [] : rows; }
  function viewOf() { return VIEWS.filter(function (v) { return v[0] === seen; })[0][2]; }
  api("/routes").then(function (d) { d.routes.forEach(function (r) { paths[r.path] = 1; dl.appendChild(h("option", { value: r.path })); }); }).catch(function () {});
  // A search that is exactly the path of a route finds that route only. Anything else is looked for in the whole record.
  function reset() {
    var t = text(), route = paths[t] ? t : "";
    setQuery({ route: route, q: route ? "" : t, status: status.value.trim() });
    gen++; rows = []; fails = null; matched = failed = 0; cursor = ""; fresh = {}; first = true; out.replaceChildren(loading(8)); poll(true); if (seen === "errors") loadFails();
  }
  var typing = null;
  search.input.addEventListener("input", function () { clearTimeout(typing); typing = setTimeout(function () { if (gone) return; if (seen === "exceptions") { setQuery({ q: text(), route: "" }); draw(); } else reset(); }, 250); });
  status.addEventListener("change", reset);
  function query(failing) {
    var t = text(), q = [];
    [failing ? ["failed", "1"] : ["after", cursor], [paths[t] ? "route" : "q", t], ["status", status.value.trim()]].forEach(function (p) { if (p[1]) q.push(p[0] + "=" + encodeURIComponent(p[1])); });
    return "/logs" + (q.length ? "?" + q.join("&") : "");
  }
  function loadFails() {
    var g = gen;
    api(query(true)).then(function (d) {
      if (g !== gen || gone) return;
      fails = mergeRecords(d.records, rows.filter(isError)).reverse();
      if (seen === "errors") draw();
    }).catch(function (e) { if (g === gen && !gone && !fails && seen === "errors") out.replaceChildren(errBox(e)); });
  }
  function poll(now) {
    clearTimeout(timer);
    if (gone) return;
    if (logState.paused && !now) { timer = setTimeout(poll, 1000); return; }
    var g = gen;
    api(query()).then(function (d) {
      if (g !== gen || gone) return;
      if (d.cursor) cursor = d.cursor;
      matched += d.matched; failed += d.failed;
      if (d.records.length) {
        if (!first) d.records.forEach(function (r) { fresh[r.request_id] = true; });
        if (fails) fails = mergeRecords(fails, d.records.filter(isError)).reverse().slice(0, MAX_ROWS);
        rows = d.records.reverse().concat(rows).slice(0, MAX_ROWS); draw();
      } else if (first) draw();
      first = false;
    }).catch(function (e) { if (first && g === gen && !gone && seen !== "exceptions") out.replaceChildren(errBox(e)); }).then(function () { if (!gone && g === gen) timer = setTimeout(poll, 1000); });
  }
  function pollErrors() {
    clearTimeout(errTimer);
    if (gone) return;
    api("/errors").then(function (d) {
      if (gone || (logState.paused && errors)) return;
      var same = JSON.stringify(d.errors) === JSON.stringify(errors);
      errors = d.errors; recorder = d.recorder;
      if (same) return;
      if (seen === "exceptions") draw(); else paintFilters();
    }).catch(function (e) { if (!gone && !errors && seen === "exceptions") out.replaceChildren(errBox(e)); }).then(function () { clearTimeout(errTimer); if (!gone) errTimer = setTimeout(pollErrors, 3000); });
  }
  function show(id) {
    openId = id; setQuery({ id: id, request: "" }); mark();
    openRequest(id, function () { openId = null; setQuery({ id: "" }); mark(); });
  }
  function showError(fingerprint) {
    openError = fingerprint; setQuery({ error: fingerprint }); mark();
    openException(fingerprint, function () { openError = null; setQuery({ error: "" }); mark(); });
  }
  function mark() { Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { var id = tr.getAttribute("data-id"); tr.classList.toggle("selected", id === openId || id === openError); }); }
  function put(node) {
    var held = document.activeElement && document.activeElement.getAttribute("data-id");
    out.replaceChildren(node); mark();
    if (held) Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { if (tr.getAttribute("data-id") === held) { tr.tabIndex = 0; tr.focus({ preventScroll: true }); } });
  }
  function draw() {
    paintFilters();
    if (seen === "exceptions") { drawErrors(); return; }
    if (seen === "errors" && !fails) { put(loading(8)); return; }
    var view = viewOf(), g = guards(), failing = seen === "errors", from = source(), total = failing ? failed : matched, hits = from.filter(function (r) { return view(r) && (!only.model || r.model === only.model) && (!only.key || r.key_id === only.key) && (!only.rule || ruleKeys(r).indexOf(only.rule) >= 0); });
    // A column that would only hold dashes is left out.
    var found = !failing && hits.some(hasHit);
    note.textContent = !from.length ? "" : total <= from.length ? plural(hits.length, "request") : hits.length === from.length ? "Latest " + fmt(from.length) + " of " + fmt(total) + " requests" : fmt(hits.length) + " of the latest " + fmt(from.length) + " requests";
    tell.replaceChildren(g && guardNotice(rows.slice().reverse()) || "");
    var trs = hits.map(function (r) {
      var cached = fromCache(r), asked = r.model && !cached;
      return h("tr", { class: "click" + (fresh[r.request_id] ? " fresh" : ""), "data-id": r.request_id, onclick: function () { show(r.request_id); } },
        h("td", { class: "name" }, two(h("span", { class: "mono", title: r.route, text: r.route }), [r.method === "RUN" ? "Agent run" : r.method, cached ? "from the cache" : r.model].filter(Boolean).join(" \u00b7 "))), h("td", null, statusEl(r.status)),
        failing ? h("td", { class: "mono dim mid", title: r.error_code || null, text: r.error_code || "-" }) : found ? h("td", { class: "guards" }, guardCell(r)) : null,
        h("td", { class: "num dim opt", text: asked ? fmt((r.tokens_in || 0) + (r.tokens_out || 0)) : "-" }),
        h("td", { class: "num opt3", text: ms(r.latency_ms) }), h("td", { class: "num dim" }, when(r.ts)));
    });
    fresh = {};
    put(table([{ label: "Route" }, { label: "Status" }].concat(failing ? [{ label: "Error" }] : found ? [{ label: "Guards" }] : [], [{ label: "Tokens", num: 1, opt: 1 }, { label: "Latency", num: 1, opt: 3 }, { label: "When", num: 1 }]), trs,
      narrowed() || seen !== "all" ? empty("No requests match", "Try another view, route or status code.", h("button", { class: "btn", text: "Clear filters", onclick: clear }), "search")
        : empty("No requests yet", "Send one from the Playground, or with curl and the dev key.", h("a", { class: "btn", href: "#/playground", text: "Open Playground" }), "logs")));
  }
  function drawErrors() {
    tell.replaceChildren();
    if (!errors) { put(loading(8)); return; }
    var q = text().toLowerCase(), hits = errors.filter(function (e) { return !q || [e.type, e.message, e.file, e.where, e.route].join(" ").toLowerCase().indexOf(q) >= 0; });
    note.textContent = errors.length ? plural(hits.length, "exception") : "";
    put(table([{ label: "Exception" }, { label: "Your line", opt: 1 }, { label: "Count", num: 1, opt: 3 }, { label: "Last", num: 1 }], hits.map(function (e) {
      return h("tr", { class: "click", "data-id": e.fingerprint, onclick: function () { showError(e.fingerprint); } }, h("td", { class: "clip", title: e.message || null }, two(h("span", { text: e.type }), e.message || "")),
        h("td", { class: "opt mid" }, e.file ? fileLink(e.file, e.line) : "-"), h("td", { class: "num dim opt3", text: fmt(e.count) }), h("td", { class: "num dim" }, when(e.last_ts)));
    }), q && errors.length ? empty("No exceptions match", "Search looks at the type, the message, the file and the route.", null, "search")
      : recorder.recording === false ? empty("Exceptions are not recorded", "The dev recorder is not running" + (recorder.stopped ? ": " + recorder.stopped : "") + ". Restart epigram dev.", null, "alert")
        : empty("No exceptions", "When a route, a tool or a job raises one, it shows up here with the line that did it.", null, "check")));
  }
  if (openId) show(openId); else if (openError) showError(openError);
  poll(true); pollErrors(); if (seen === "errors") loadFails();
  return function () { gone = true; clearTimeout(timer); clearTimeout(errTimer); clearTimeout(typing); };
};
