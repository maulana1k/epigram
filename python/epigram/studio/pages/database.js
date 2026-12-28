import { api, bytes, exact, fmt, h, pages, plural, Q, setQuery, when } from "../core.js";
import {
  blank, callout, colSec, copyBtn, empty, errBox, facts, fieldRow, filters, frame, head, iconBtn, idCell, itemHead, loading,
  openDrawer, picker, refreshBtn, rowList, searchBox, table
} from "../ui.js";

// Database: epigram's own tables, read-only. The server decides which columns may be read; a hidden one is a name here.
// What each table holds, and how it gets its first row: a text, and a page or a command that does it.
var ABOUT = {
  api_keys: ["API keys, without the keys themselves", "Create one on the Keys page.", ["Open Keys", "#/keys?new=1"]],
  cache_entries: ["Stored answers of routes with @cache", "Send a request to a route that has @cache.", ["Open Cache", "#/cache"]],
  feedback: ["Scores that your users gave to answers", "A client adds one with POST /feedback/<request_id>.", ["epigram docs read guides/prompts-evals-feedback"]],
  jobs: ["Background jobs, without their payload", "Start one on the Jobs page.", ["Open Jobs", "#/jobs"]],
  prompt_versions: ["The prompt files that this app has started with", "Add a file to prompts/ and restart epigram dev.", ["epigram docs read guides/prompts-evals-feedback"]],
  public_usage_daily: ["Usage of requests that need no key", "Only routes with unsafe_public add to it.", ["epigram docs read guides/security"]],
  run_calls: ["Tool calls of agent runs", "Send a request to a route that uses tools.", ["Open Playground", "#/playground"]],
  runs: ["Agent runs, without their messages", "Send a request to a route that uses tools.", ["Open Playground", "#/playground"]],
  schema_version: ["The migrations that are applied", "epigram applies them when the app starts."],
  tenant_secrets: ["Provider keys that tenants brought, encrypted", "Store one with epigram byok set.", ["epigram docs read guides/byok"]],
  tenants: ["Who your API keys belong to", "Creating a key for a new tenant adds it.", ["Open Keys", "#/keys?new=1"]],
  usage_daily: ["Requests, tokens and cost per day, key, model and route", "Send a request.", ["Open Playground", "#/playground"]],
  webhook_deliveries: ["Calls to your webhooks after a job ended", "Submit a job with a webhook.", ["Open Webhooks", "#/webhooks"]]
};
var ISO = /^\d{4}-\d\d-\d\dT\d\d:\d\d/;
function timeOf(c, v) { return c.time && v ? v * 1000 : typeof v === "string" && ISO.test(v) ? Date.parse(v) : null; }

pages.database = function () {
  var gone = false, data = null, picked = Q.table || "", state = {}, seq = 0, wait = null;
  head("Database", "The tables epigram keeps for itself, read-only. Secrets and texts of users are hidden", [refreshBtn(load)]);
  frame(null, loading(6));
  var list = rowList("db", [], null, pick), search = searchBox("Find in the column"), column = picker({ items: [], label: "Column", mono: true, onPick: function (v) { col = v; filter(); } }), col = "", about = h("div", { class: "fields" }), top = h("div"), rowsEl = h("div");
  var bar = filters(search.el, column.el);
  function pick(id) { picked = id; state = {}; search.input.value = ""; setQuery({ table: id }); detail(); }
  function tableOf() { return data.tables.filter(function (t) { return t.name === picked; })[0]; }
  function filter() { clearTimeout(wait); wait = setTimeout(function () { if (gone) return; state.column = col; state.contains = search.input.value.trim(); state.page = 0; rows(); }, 250); }
  search.input.addEventListener("input", filter);
  function detail() {
    var t = tableOf(), hidden = t.columns.filter(function (c) { return c.hidden; }), shown = t.columns.filter(function (c) { return !c.hidden; });
    var cols = h("button", { class: "btn sm", title: "Every column, and why some are hidden", text: plural(t.columns.length, "column") + (hidden.length ? ", " + fmt(hidden.length) + " hidden" : ""), onclick: function () { columns(t); } });
    top.replaceChildren(itemHead(t.name, null, (ABOUT[t.name] || ["Studio does not know this table yet"])[0], cols));
    col = state.column || (shown.filter(function (c) { return c.main === 0; })[0] || shown[0] || {}).name || "";
    column.fill(shown.map(function (c) { return [c.name, c.name]; }), col);
    bar.hidden = !shown.length || !t.rows;
    if (shown.length) rows(); else { seq++; rowsEl.replaceChildren(empty("Every column is hidden", "Studio shows a column only once epigram lists it. The button above has the names.", null, "database")); }
  }
  function columns(t) {
    openDrawer("columns", t.name, plural(t.columns.length, "column"), h("div", { class: "box under" }, table([{ label: "Column" }, { label: "Type" }, { label: "Values" }], t.columns.map(function (c) {
      return h("tr", null, h("td", { class: "mono", text: c.name }), h("td", { class: "mono dim", text: c.type.toLowerCase() || "-" }), h("td", { class: "wrap-text dim", text: c.hidden ? "Hidden. " + c.hidden : "Shown" }));
    }))));
  }
  function rows() {
    var mine = ++seq, q = { table: picked, page: state.page || 0 };
    if (state.sort) { q.sort = state.sort; q.desc = state.desc ? 1 : 0; }
    if (state.contains) { q.column = state.column; q.contains = state.contains; }
    api("/database/rows?" + new URLSearchParams(q)).then(function (d) { if (!gone && mine === seq) drawRows(d); }).catch(function (e) { if (!gone && mine === seq) rowsEl.replaceChildren(errBox(e)); });
  }
  function cell(c, v) {
    var t = timeOf(c, v);
    if (t != null) return h("td", { class: "dim" }, t > Date.now() ? exact(t) : when(t));
    if (v == null || v === "") return h("td", { class: "muted", text: "-" });
    return typeof v === "number" ? h("td", { class: "num", title: String(v), text: fmt(v, 6) }) : h("td", { class: "mono mid", title: v, text: v });
  }
  function drawRows(d) {
    var shown = d.columns.filter(function (c) { return !c.hidden; });
    if (d.timed_out) { rowsEl.replaceChildren(callout("warn", h("p", { text: "This took too long, so Studio stopped. Search another column, or remove the sort." }))); return; }
    if (!d.rows.length) {
      var how = ABOUT[d.table], next = how && how[2];
      rowsEl.replaceChildren(state.contains ? empty("No row matches", "Search another column, or a shorter text.", null, "search") : d.page ? empty("No more rows", "", null, "database")
        : empty("No rows yet", how ? how[1] : "epigram fills this table when your app needs it.", !next ? null : next[1] ? h("a", { class: "btn", href: next[1], text: next[0] }) : copyBtn(next[0], next[0]), "database"));
      if (d.page) rowsEl.appendChild(pager(d));
      return;
    }
    // The list has the columns that tell rows apart; a click shows the whole row.
    var cols = shown.filter(function (c) { return c.main != null; }).sort(function (a, b) { return a.main - b.main; });
    var heads = cols.map(function (c, n) {
      var on = state.sort === c.name, i = shown.indexOf(c), num = !c.time && d.rows.some(function (r) { return typeof r[i] === "number"; });
      return h("th", { class: (num ? "num" : "") + (n > 2 ? " opt" : ""), "aria-sort": on ? (state.desc ? "descending" : "ascending") : null }, h("button", { class: "th-sort", title: "Sort by " + c.name, onclick: function () {
        // Up, down, then the newest first again.
        if (!on) { state.sort = c.name; state.desc = false; } else if (!state.desc) state.desc = true; else state.sort = null;
        state.page = 0; rows();
      } }, c.name, on ? h("span", { "aria-hidden": "true", text: state.desc ? " \u2193" : " \u2191" }) : null));
    });
    var held = rowsEl.contains(document.activeElement) && document.activeElement.matches(".th-sort") ? document.activeElement.title : "";
    rowsEl.replaceChildren(h("div", { class: "page-table" }, h("div", { class: "table-wrap" }, h("table", null, h("thead", null, h("tr", null, heads)), h("tbody", null, d.rows.map(function (r) {
      return h("tr", { class: "click", onclick: function () { openRow(d, shown, r); } }, cols.map(function (c, n) { var td = cell(c, r[shown.indexOf(c)]); if (n > 2) td.classList.add("opt"); return td; }));
    }))))), pager(d));
    if (held) Array.prototype.forEach.call(rowsEl.querySelectorAll(".th-sort"), function (b) { if (b.title === held) b.focus({ preventScroll: true }); });
  }
  function openRow(d, shown, r) {
    var hidden = d.columns.filter(function (c) { return c.hidden; });
    openDrawer("row", "Row of " + d.table, null, [facts(shown.map(function (c) {
      var v = r[shown.indexOf(c)], t = timeOf(c, v);
      return [c.name, v == null || v === "" ? h("span", { class: "muted", text: "-" }) : t != null ? exact(t) : typeof v === "number" ? String(v) : v.length < 12 ? h("span", { class: "mono", text: v }) : idCell(v, c.name)];
    })), hidden.length ? h("p", { class: "muted small under", text: "Hidden: " + hidden.map(function (c) { return c.name; }).join(", ") }) : null]);
  }
  function pager(d) {
    var from = d.page * d.page_rows, prev = iconBtn("arrow", "Previous page", function () { state.page = d.page - 1; rows(); }), next = iconBtn("arrow", "Next page", function () { state.page = d.page + 1; rows(); });
    prev.classList.add("back"); prev.disabled = !d.page; next.disabled = !d.more;
    return h("div", { class: "pager" }, h("span", { text: d.rows.length ? "Rows " + fmt(from + 1) + " to " + fmt(from + d.rows.length) + (state.sort ? "" : ", newest first") : "" }), h("span", { class: "grow" }), d.page || d.more ? [prev, next] : null);
  }
  function fact(label, value) { return fieldRow(label, h("output", { title: value, text: value })); }
  function load() {
    api("/database").then(function (d) {
      if (gone) return;
      var first = !data, waits = d.migrations.filter(function (m) { return !m.applied; }).length;
      data = d;
      if (!d.tables.length) { data = null; blank(empty("No tables yet", "epigram makes them when the app starts. Restart epigram dev.", null, "database")); return; }
      if (!tableOf()) picked = (d.tables.filter(function (t) { return t.rows; })[0] || d.tables[0]).name;
      if (first) frame([colSec("db-tables", "Tables", list.el, true), colSec("db-file", "File", about)], [top, bar, rowsEl]);
      list.fill(d.tables.map(function (t) { return { id: t.name, label: t.name, hint: t.rows == null ? "" : fmt(t.rows), mono: true }; }), picked);
      about.replaceChildren(fact("Path", d.file), fact("Size", bytes(d.bytes)), fact("Migrations", waits ? fmt(waits) + " not applied" : "All " + fmt(d.migrations.length) + " applied"));
      detail();
    }).catch(function (e) { if (!gone) { data = null; frame(null, errBox(e)); } });
  }
  load();
  return function () { gone = true; clearTimeout(wait); };
};
