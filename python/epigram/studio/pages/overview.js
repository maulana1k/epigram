import { api, changed, clock, compact, fmt, h, icon, logHref, ms, pages, play, plural, Q, setQuery, usd, when } from "../core.js";
import {
  cells, copyBtn, empty, errBox, frame, head, link, loading, menuOpen, meter, metric, picker, refreshBtn, sec, seg, skelStats, sm,
  statusEl, table
} from "../ui.js";
import { areaChart, C1, C2, CE, legend } from "../charts.js";
import { buckets, feed, feedSpan, groupBy, isError, mergeRecords, pctOf, pluck, quant, sum, syncFeed } from "../records.js";
import { linkTo } from "../timeline.js";

var RANGES = { "15m": 15 * 60000, "1h": 3600000, "1d": 86400000 };
var PERIODS = { Auto: "Latest requests", "15m": "Last 15 minutes", "1h": "Last hour", "1d": "Last day" };
// The lines the chart can show.
var LINES = [["requests", "Requests"], ["latency", "Latency"], ["spend", "Spend"], ["tokens", "Tokens"]];
var ov = { range: "Auto", line: "requests", budgets: null, routes: null, models: null, prompts: null, evals: null, runs: null, errors: null, hooks: null, failed: [] };
// Overview: is the app healthy, what waits for the developer, four numbers with one chart, and the last failed requests.
pages.overview = function () {
  var gone = false, timer = null, lastWin = null, chart = null, stale = true, stepsOpen = false, sig = "";
  ov.range = RANGES[Q.range] ? Q.range : "Auto";
  ov.line = LINES.some(function (l) { return l[0] === Q.chart; }) ? Q.chart : "requests";
  var rangePick = picker({ items: Object.keys(PERIODS).map(function (v) { return [v, PERIODS[v]]; }), value: ov.range, label: "Range", range: true, onPick: function (v) { ov.range = v; setQuery({ range: v === "Auto" ? "" : v }); draw(); } });
  head("Overview", "", [rangePick.el, refreshBtn(load), h("a", { class: "btn primary", href: "#/playground", text: "Open Playground" })]);
  var linePick = seg(LINES.map(function (l) { return l[0]; }), ov.line, function (v) { ov.line = v; setQuery({ chart: v === "requests" ? "" : v }); draw(); }, function (v) { return LINES.filter(function (l) { return l[0] === v; })[0][1]; }, "Chart");
  var grid = frame(null, [skelStats(), loading(6)]);
  function win() {
    if (ov.range === "Auto") return feedSpan();
    var t1 = Date.now();
    return { t0: t1 - RANGES[ov.range], t1: t1 };
  }
  function label(t, precise) { return clock(t, precise || (lastWin && lastWin.t1 - lastWin.t0 < 20 * 60000)); }
  function goTrace(r) { return function () { location.hash = logHref(r.request_id); }; }
  // The latest failed requests of the whole log, oldest first.
  function fails() { return mergeRecords(ov.failed, feed.records.filter(isError)); }
  // The numbers cover the loaded records only. True when the period has older ones that are not in them.
  function cut(w) { return feed.total > feed.records.length && (ov.range === "Auto" || feed.records[0].ts > w.t0); }
  // Failed requests that are the same (route, status and error) are one row with their number.
  function errorRows(recs, n) {
    return groupBy(recs.filter(isError).reverse(), function (r) { return [r.route, r.status, r.error_code || ""].join(" "); }).sort(function (a, b) { return b.recs[0].ts - a.recs[0].ts; }).slice(0, n).map(function (g) {
      var r = g.recs[0], many = g.recs.length > 1;
      return h("tr", { class: "click", onclick: many ? function () { location.hash = "#/logs?view=errors&route=" + encodeURIComponent(r.route) + "&status=" + r.status; } : goTrace(r) }, h("td", { class: "mono", text: r.route }), h("td", null, statusEl(r.status)),
        h("td", { class: "dim" }, r.error_code || "-", many ? h("span", { class: "times", text: "\u00d7" + fmt(g.recs.length) }) : null), h("td", { class: "num dim" }, when(r.ts)));
    });
  }
  var ERR_COLS = [{ label: "Route" }, { label: "Status" }, { label: "Error" }, { label: "When", num: 1 }];

  // Health: a verdict and the next steps, each with the link or the command that fixes it. Built only from what
  // Studio already reads: routes, models, the loaded records, budgets, prompts, eval results, agent runs,
  // recorded exceptions and failed webhooks.
  function nextSteps(recs, w) {
    var out = [], ai = (ov.routes || []).filter(function (r) { return r.kind !== "plain"; });
    if (ov.routes && !ai.length) out.push({ sev: "todo", text: "Add an AI route", sub: "Creates app/routes/chat.py with a streaming chat route", cmd: "epigram generate route chat" });
    (ov.models || []).filter(function (m) { return !m.loaded; }).forEach(function (m) {
      out.push({ sev: "err", text: "Model " + m.name + " is not loaded", sub: m.error || "Check its provider settings in epigram.toml", href: "#/models?model=" + encodeURIComponent(m.name) });
    });
    var waits = (ov.runs || []).filter(function (r) { return r.state === "waiting_approval" || r.state === "needs_review"; });
    if (waits.length) {
      var tools = waits.reduce(function (all, r) { return all.concat(r.open_tools); }, []).filter(function (t, i, all) { return all.indexOf(t) === i; });
      out.push({ sev: "warn", text: waits.length === 1 ? "An agent run waits for your decision" : fmt(waits.length) + " agent runs wait for your decision", sub: tools.length ? (waits.length === 1 ? "It wants" : "They want") + " to call " + tools.join(", ") : "Open it to see what it asks", href: waits.length === 1 ? "#/runs?id=" + encodeURIComponent(waits[0].run_id) : "#/runs" });
    }
    var e5 = fails().filter(function (r) { return r.status >= 500 && r.ts >= w.t0 && r.ts < w.t1; }), raised = (ov.errors || []).filter(function (e) { return e.last_ts >= w.t0; });
    function at(e) { return e.type + (e.file ? " at " + e.file + ":" + e.line : ""); }
    if (e5.length) {
      var ids = e5.map(function (r) { return r.request_id; }), why = raised.filter(function (e) { return ids.indexOf(e.request_id) >= 0; })[0];
      out.push({ sev: "err", text: plural(e5.length, "server error") + " in this window", sub: why ? (e5.length > 1 ? "The latest is " : "") + at(why) : "The app or a model failed. Open one to see its steps", href: e5.length === 1 ? logHref(ids[0]) : "#/logs?view=errors" });
    }
    var inJobs = raised.filter(function (e) { return e.job_id; });
    if (inJobs.length) out.push({ sev: "err", text: plural(sum(inJobs, "count"), "error") + " in background jobs", sub: at(inJobs[0]), href: inJobs.length === 1 ? linkTo("job", inJobs[0].job_id) : "#/jobs" });
    var lost = (ov.hooks || []).filter(function (d) { return Date.parse(d.finished_at) >= w.t0; });
    if (lost.length) out.push({ sev: "err", text: plural(lost.length, "webhook") + " not delivered", sub: lost[0].webhook + ": " + (lost[0].error || { text: "an unknown error" }).text, href: lost.length === 1 ? "#/webhooks?id=" + encodeURIComponent(lost[0].id) : "#/webhooks?state=failed" });
    var e4 = recs.filter(function (r) { return r.status >= 400 && r.status < 500; });
    if (e4.length) {
      var code = groupBy(e4, "status")[0].k;
      out.push({ sev: "warn", text: plural(e4.length, "request") + " refused", sub: "Most often " + code + " " + (groupBy(e4.filter(function (r) { return String(r.status) === String(code); }), "error_code")[0] || { k: "" }).k, href: "#/logs?status=" + code });
    }
    var keys = ov.budgets ? ov.budgets.keys : [];
    keys.forEach(function (k) {
      [["today", k.spent_today_usd, k.budget_usd_per_day], ["this month", k.spent_month_usd, k.budget_usd_per_month]].forEach(function (p) {
        if (p[2] == null) return;
        var part = p[2] > 0 ? p[1] / p[2] : 1;
        if (part >= 1) out.push({ sev: "err", text: k.tenant + " is over its budget " + p[0], sub: usd(p[1]) + " of " + usd(p[2]) + ". Its requests get 402 until the window resets", href: "#/keys" });
        else if (part >= 0.8) out.push({ sev: "warn", text: k.tenant + " used " + fmt(100 * part) + "% of its budget " + p[0], sub: usd(p[1]) + " of " + usd(p[2]), href: "#/keys" });
      });
    });
    if (ov.budgets && !keys.some(function (k) { return k.budget_usd_per_day != null || k.budget_usd_per_month != null; })) {
      out.push({ sev: "todo", text: "Set a spend limit", sub: "Add it to a [limits.<profile>] table in epigram.toml", cmd: "budget_usd_per_day = <usd>" });
    }
    if (ov.budgets && !keys.some(function (k) { return k.scope === "api"; })) out.push({ sev: "todo", text: "Create an API key for a tenant", sub: "The dev key is for Studio. Clients get their own key", href: "#/keys?new=1" });
    (ov.prompts || []).filter(function (p) { return p.status === "changed"; }).forEach(function (p) {
      out.push({ sev: "err", text: p.ref + " changed after it was recorded", sub: "Restore the file and put the change in a new version", href: "#/prompts/" + encodeURIComponent(p.name) + "@" + p.version });
    });
    var seenSuite = {};
    (ov.evals || []).forEach(function (r) {
      if (seenSuite[r.suite]) return; seenSuite[r.suite] = 1;
      if (r.result !== "pass") out.push({ sev: "warn", text: "Eval " + r.suite + " failed its last run", sub: "Open the run to see which cases fell short", href: "#/evals/" + encodeURIComponent(r.file) });
    });
    if (ai.length && !feed.records.length) out.push({ sev: "todo", text: "Send a first request", sub: "Try " + ai[0].method + " " + ai[0].path + " with the dev key", href: "#/playground", onclick: function () { play.routePath = ai[0].path; play.messages = []; } });
    var rank = { err: 0, warn: 1, todo: 2 };
    return out.sort(function (a, b) { return rank[a.sev] - rank[b.sev]; });
  }
  function healthCells(recs, w) {
    var steps = nextSteps(recs, w), worst = steps.length ? steps[0].sev : "ok", n = recs.length, good = recs.filter(function (r) { return !isError(r); }).length;
    var verdict = { err: ["err", "Needs attention"], warn: ["warn", "Check these"], todo: ["ok", "Healthy"], ok: ["ok", "Healthy"] }[worst];
    var b = dayBudget(), models = ov.models || [], loaded = models.filter(function (m) { return m.loaded; }).length, rest = steps.length - 4;
    var list = h("ul", { class: "steps" }, steps.map(function (st, i) {
      var inner = [h("span", { class: "dot " + st.sev }), h("span", null, h("b", { text: st.text }), h("small", { title: st.sub || null, text: st.sub || "" })), st.cmd ? sm(copyBtn("Copy", st.cmd)) : icon("arrow")];
      return h("li", { hidden: !stepsOpen && i > 3 && rest > 0 }, st.href ? h("a", { class: "step", href: st.href, onclick: st.onclick || null }, inner) : h("div", { class: "step" }, inner));
    }), rest > 0 && !stepsOpen ? h("li", null, h("button", { class: "more", text: "Show " + fmt(rest) + " more", onclick: function (e) {
      stepsOpen = true; e.target.parentNode.remove(); Array.prototype.forEach.call(list.querySelectorAll("li[hidden]"), function (li, i) { li.hidden = false; li.classList.add("reveal"); if (!i) li.firstChild.focus({ preventScroll: true }); });
    } })) : null);
    return [h("section", { class: "health w2", "aria-label": "Health" }, h("div", { class: "cell-label" }, "Health"),
      h("strong", { class: changed("verdict", verdict[1]) ? "tick" : "" }, h("span", { class: "dot " + verdict[0] }), verdict[1]),
      steps.length ? list : h("p", { class: "muted", text: "Nothing to fix. Routes, models and budgets look fine." })),
    h("section", { class: "health w2", "aria-label": "Checks" }, h("div", { class: "cell-label" }, "Checks"),
      h("div", { class: "meters" },
        meter("Success rate", pctOf(good, n), n ? good / n : 0, n ? fmt(good) + " of " + (cut(w) ? "the latest " : "") + fmt(n) : "no requests", recs.some(function (r) { return r.status >= 500; }) ? "err" : good < n ? "warn" : "ok"),
        b.limit ? meter("Daily budget, all keys", usd(b.spent), b.spent / b.limit, "of " + usd(b.limit), b.spent >= b.limit ? "err" : b.spent >= 0.8 * b.limit ? "warn" : "") : null,
        models.length ? meter("Models loaded", fmt(loaded), loaded / models.length, "of " + fmt(models.length), loaded < models.length ? "err" : "ok") : null),
      h("div", { class: "ship" }, h("span", { text: "Before you ship" }), cmdBtn("epigram check"), cmdBtn("epigram run")))];
  }
  function dayBudget() {
    var keys = ov.budgets ? ov.budgets.keys.filter(function (k) { return k.budget_usd_per_day != null; }) : [];
    return { spent: keys.reduce(function (a, k) { return a + k.spent_today_usd; }, 0), limit: keys.reduce(function (a, k) { return a + k.budget_usd_per_day; }, 0) };
  }
  function cmdBtn(cmd) { var b = sm(copyBtn(cmd, cmd)); b.classList.add("mono"); return b; }
  function msAxis(v, exact) { return exact ? ms(v) : fmt(v, v < 1 ? 2 : v < 10 ? 1 : 0) + " ms"; }
  function parts(recs, all, bs, w) {
    function ser(fn) { return bs.map(function (b) { return fn(b.recs); }); }
    var n = recs.length, errs = recs.filter(isError), none = "No requests in this window", lat = pluck(recs, "latency_ms"), cost = sum(recs, "cost_usd"), mins = Math.max(1 / 60, (w.t1 - w.t0) / 60000), budget = dayBudget();
    var part = cut(w), latest = "Latest " + fmt(n) + " requests only", loaded = "Counted from the " + fmt(feed.records.length) + " request records loaded from the event log: the latest 200, plus any that arrive while Studio is open. The log holds " + fmt(feed.total) + ".";
    var line = {
      requests: ["Requests", [{ name: "Requests", color: C1 }, { name: "Errors", color: CE }], function (r) { return [r.length, r.filter(isError).length]; }, compact, true],
      latency: ["Mean latency", [{ name: "Mean latency", color: C1 }], function (r) { return [r.length ? sum(r, "latency_ms") / r.length : null]; }, msAxis, false],
      spend: ["Spend", [{ name: "Spend", color: C1 }], function (r) { return [sum(r, "cost_usd")]; }, usd, false],
      tokens: ["Tokens", [{ name: "Tokens in", color: C1 }, { name: "Tokens out", color: C2 }], function (r) { return [sum(r, "tokens_in"), sum(r, "tokens_out")]; }, compact, true]
    }[ov.line];
    var el = h("div", { class: "chart" }), recent = errorRows(fails(), 6);
    chart = function () {
      areaChart(el, { buckets: bs.map(function (b) { return { t0: b.t0, t1: b.t1, v: line[2](b.recs) }; }), series: line[1], fmtY: function (v, exact) { return line[3] === compact ? compact(v) : line[3](v, exact); }, label: label, whole: line[4], title: line[0] + " over time" });
    };
    return [healthCells(recs, w),
      metric("Requests", fmt(n), part && n ? latest : n ? fmt(n / mins, 2) + " per minute" : none, ser(function (r) { return r.length; }), { more: ["Logs", "#/logs"], tip: loaded, color: "c3" }),
      metric("Error rate", pctOf(errs.length, n), n ? part ? fmt(errs.length) + " of the latest " + fmt(n) : plural(errs.length, "failed request") : none, ser(function (r) { return r.filter(isError).length; }), { more: ["Errors", "#/logs?view=errors"], err: true }),
      metric("Median latency", ms(quant(lat, 0.5)), n ? "p95 " + ms(quant(lat, 0.95)) : none, ser(function (r) { return quant(pluck(r, "latency_ms"), 0.5) || 0; })),
      metric("Spend", usd(cost), budget.limit ? usd(budget.spent) + " today" : n ? "in this window" : "", ser(function (r) { return sum(r, "cost_usd"); }), { more: ["Usage", "#/usage"], color: "c4" }),
      sec(line[0], (ov.range === "Auto" ? "Since " + clock(w.t0) : PERIODS[ov.range]) + (part ? ", latest " + fmt(n) + " requests only" : ""), [legend(line[1]), linePick], el),
      sec("Recent errors", null, link("Logs", "#/logs?view=errors"),
        recent.length ? table(ERR_COLS, recent) : empty("No failed requests", "Refused and failed requests show up here with their error.", null, "check"))];
  }
  function draw() {
    var w = lastWin = win(), all = feed.records, bs = buckets(all, w.t0, w.t1, 30), focused = document.activeElement;
    stale = false;
    grid.replaceChildren(cells(parts(all.filter(function (r) { return r.ts >= w.t0 && r.ts < w.t1; }), all, bs, w)));
    chart();
    if (focused !== document.activeElement && grid.contains(focused)) focused.focus({ preventScroll: true });
  }
  // A part that cannot be read leaves its line out; the page still shows the others.
  function soft(path, key) { return api(path).then(function (d) { return d[key]; }, function () { return null; }); }
  function load(force) {
    clearTimeout(timer);
    var before = feed.cursor;
    Promise.all([syncFeed(), force === true ? api("/logs?failed=1").then(function (d) { ov.failed = d.records; }) : null]).then(function () {
      var fresh = force === true || !ov.budgets || !ov.routes || feed.cursor !== before;
      return Promise.all([soft("/runs", "runs"), soft("/errors", "errors"), soft("/webhooks?state=failed", "deliveries")].concat(fresh ? [api("/budgets"), api("/routes"), soft("/models", "models"), soft("/prompts", "prompts"), soft("/evals", "runs")] : [])).then(function (d) {
        var now = JSON.stringify([d[0], d[1], d[2]]), moved = now !== sig;
        sig = now; ov.runs = d[0]; ov.errors = d[1]; ov.hooks = d[2];
        if (fresh) { ov.budgets = d[3]; ov.routes = d[4].routes; ov.models = d[5]; ov.prompts = d[6]; ov.evals = d[7]; }
        return fresh || moved;
      });
    }).then(function (changed) { if (gone) return; stale = stale || changed || !lastWin; if (stale && !menuOpen()) draw(); })
      .catch(function (e) { if (!gone && !lastWin) grid.replaceChildren(errBox(e)); })
      .then(function () { clearTimeout(timer); if (!gone) timer = setTimeout(load, 5000); });
  }
  load(true);
  return function () { gone = true; clearTimeout(timer); };
};
