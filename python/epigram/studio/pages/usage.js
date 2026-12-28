import { api, compact, day, fmt, h, logHref, pages, Q, setQuery, usd, when } from "../core.js";
import {
  cells, colSec, copyBtn, csv, empty, errBox, frame, head, iconBtn, loading, meter, metric, picker, refreshBtn, rowList,
  saveFile, sec, seg, skelStats, table, toast
} from "../ui.js";
import { spark } from "../charts.js";
import { buckets, feed, feedSpan, pctOf, syncFeed } from "../records.js";

var PERIODS = [["0", "Today"], ["7", "Last 7 days"], ["30", "Last 30 days"]], BY = [["route", "Route"], ["model", "Model"], ["key", "Key"], ["tenant", "Tenant"]], TOP = 8;
var state = { by: "route", days: "7", metric: "cost_usd" };
// Usage: what this app spent by route, model, key or tenant, the requests that cost the most, and the budgets of the keys.
pages.usage = function () {
  var gone = false, data = null, daily = [], budgets = [];
  if (BY.some(function (b) { return b[0] === Q.by; })) state.by = Q.by;
  if (PERIODS.some(function (p) { return p[0] === Q.days; })) state.days = Q.days;
  head("Usage", "The numbers come from the usage store, and its days are in UTC. Each line has one point per day.", [picker({ items: PERIODS, value: state.days, label: "Range", range: true, onPick: function (v) { state.days = v; setQuery({ days: v }); load(); } }).el, refreshBtn(load), iconBtn("download", "Download these rows as CSV", download)]);
  var groups = rowList("by", BY.map(function (b) { return { id: b[0], label: b[1] }; }), state.by, function (v) { state.by = v; setQuery({ by: v }); load(); });
  var out = frame(colSec("usage-by", "Group by", groups.el, true), [skelStats(), loading(5)]);
  var metricPick = seg(["cost_usd", "requests", "tokens"], state.metric, function (v) { state.metric = v; draw(); }, function (v) { return { cost_usd: "Cost", requests: "Calls", tokens: "Tokens" }[v]; }, "Measure");
  function download() {
    if (!data || !data.rows.length) { toast("There are no rows to download.", "err"); return; }
    saveFile("epigram-usage-by-" + data.by + ".csv", csv([[data.by, "requests", "tokens_in", "tokens_out", "cost_usd"]].concat(data.rows.map(function (r) { return [r[data.by], r.requests, r.tokens_in, r.tokens_out, r.cost_usd]; }))), "text/csv");
  }
  function metricOf(r) { return state.metric === "tokens" ? (r.tokens_in || 0) + (r.tokens_out || 0) : r[state.metric] || 0; }
  function metricFmt(v) { return state.metric === "cost_usd" ? usd(v) : fmt(v); }
  function label(r) { return r[data.by] + (data.by === "key" && r.prefix ? " (" + r.prefix + ")" : ""); }
  function num(v, opt) { return h("td", { class: opt ? "num opt" : "num", text: fmt(v) }); }
  function budgetSec(span) {
    var rows = [];
    budgets.forEach(function (k) {
      [["today", k.spent_today_usd, k.budget_usd_per_day], ["this month", k.spent_month_usd, k.budget_usd_per_month]].forEach(function (b) {
        if (b[2] == null) return;
        var part = b[2] ? b[1] / b[2] : 1;
        rows.push([part, meter(k.tenant + ", " + b[0], usd(b[1]), part, "of " + usd(b[2]), part >= 1 ? "err" : part >= 0.8 ? "warn" : "")]);
      });
    });
    rows.sort(function (a, b) { return b[0] - a[0]; });
    return sec("Budgets", rows.length > TOP ? "The " + TOP + " closest to their limit, of " + fmt(rows.length) : null, null, rows.length ? h("div", { class: "meters" }, rows.slice(0, TOP).map(function (r) { return r[1]; }))
      : empty("No key has a budget", "Without one, a loop in your code can spend without a limit.", copyBtn("budget_usd_per_day = <usd>", "[limits.default]\nbudget_usd_per_day = <usd>"), "usage"), span);
  }
  function draw() {
    var d = data, tot = { requests: 0, tokens_in: 0, tokens_out: 0, cost_usd: 0, cache_hits: 0, saved_usd: 0 }, period = d.days ? "last " + d.days + " days" : "today";
    d.rows.forEach(function (r) { Object.keys(tot).forEach(function (k) { tot[k] += r[k] || 0; }); });
    if (!d.rows.length) {
      out.replaceChildren(empty(d.days ? "No usage in the last " + d.days + " days" : "No usage today", "Send a request from the Playground and its cost shows up here.", h("a", { class: "btn", href: "#/playground", text: "Open Playground" }), "usage"));
      return;
    }
    var sorted = d.rows.slice().sort(function (a, b) { return metricOf(b) - metricOf(a); }), all = sorted.reduce(function (a, r) { return a + metricOf(r); }, 0);
    var bars = h("div", { class: "meters" }, sorted.slice(0, TOP).map(function (r) { return meter(label(r), metricFmt(metricOf(r)), all ? metricOf(r) / all : 0, pctOf(metricOf(r), all), "", d.by !== "tenant"); }));
    var trend = (d.by === "route" || d.by === "model") && feed.records.length, w = feedSpan();
    var rows = sorted.map(function (r) {
      var mine = trend ? feed.records.filter(function (x) { return x[d.by] === r[d.by]; }) : [];
      return h("tr", null, h("td", { class: "name", title: label(r) }, h("span", { class: d.by === "tenant" ? "" : "mono", text: label(r) })), trend ? h("td", { class: "opt" }, spark(buckets(mine, w.t0, w.t1, 20).map(function (b) { return b.recs.length; }))) : null,
        num(r.requests), num(r.tokens_in, 1), num(r.tokens_out, 1), h("td", { class: "num", text: usd(r.cost_usd) }));
    });
    rows.push(h("tr", { class: "total" }, h("td", { text: "Total" }), trend ? h("td", { class: "opt" }) : null, num(tot.requests), num(tot.tokens_in, 1), num(tot.tokens_out, 1), h("td", { class: "num", text: usd(tot.cost_usd) })));
    var start = Date.parse(d.since + "T00:00:00Z"), dear = feed.records.filter(function (r) { return r.ts >= start && r.cost_usd > 0; }).sort(function (a, b) { return b.cost_usd - a.cost_usd; }).slice(0, 5);
    var byDay = {};
    daily.forEach(function (r) { byDay[r.day] = r; });
    // One point per day of the period, a day without requests is zero. Today alone is one point, which is no line.
    function line(fn) {
      if (!d.days) return null;
      return Array.from({ length: d.days }, function (_, i) { var r = byDay[new Date(start + i * 864e5).toISOString().slice(0, 10)]; return r ? fn(r) : 0; });
    }
    out.replaceChildren(cells(
      metric("Cost", usd(tot.cost_usd), "since " + day(d.since), line(function (r) { return r.cost_usd; })),
      metric("Calls", fmt(tot.requests), tot.cache_hits ? fmt(tot.cache_hits) + " answered from the cache" : period, line(function (r) { return r.requests; }), { color: "c3", tip: "Each answer of a model counts, and each one from the cache. One request of an agent can make several calls." }),
      metric("Tokens", compact(tot.tokens_in + tot.tokens_out), fmt(tot.tokens_in) + " in, " + fmt(tot.tokens_out) + " out", line(function (r) { return r.tokens_in + r.tokens_out; })),
      metric("Saved by the cache", usd(tot.saved_usd), period, line(function (r) { return r.saved_usd; }), { color: "c4" }),
      sec("Share by " + d.by, sorted.length > TOP ? "Top " + TOP + " of " + fmt(sorted.length) : null, metricPick, bars),
      sec("Usage by " + d.by, "Without requests that need no key, to routes with unsafe_public", null, table([{ label: d.by.charAt(0).toUpperCase() + d.by.slice(1) }].concat(trend ? [{ label: "Latest requests", opt: 1 }] : [], [{ label: "Calls", num: 1 }, { label: "Tokens in", num: 1, opt: 1 }, { label: "Tokens out", num: 1, opt: 1 }, { label: "Cost", num: 1 }]), rows)),
      budgetSec(dear.length ? "w2" : "w4"),
      dear.length ? sec("Most expensive requests", "Of those Studio has loaded", null, table([{ label: "Route" }, { label: "When", num: 1 }, { label: "Cost", num: 1 }], dear.map(function (r) {
        return h("tr", { class: "click", title: "Open the request", onclick: function () { location.hash = logHref(r.request_id); } }, h("td", { class: "mono", text: r.route }), h("td", { class: "num dim" }, when(r.ts)), h("td", { class: "num", text: usd(r.cost_usd) }));
      })), "w2") : null));
  }
  function load() {
    Promise.all([api("/costs?by=" + state.by + "&days=" + state.days), api("/budgets"), api("/costs?by=day&days=" + state.days), syncFeed().catch(function () {})]).then(function (res) {
      if (gone) return;
      data = res[0]; budgets = res[1].keys; daily = res[2].rows; draw();
    }).catch(function (e) { if (!gone) out.replaceChildren(errBox(e)); });
  }
  load();
  return function () { gone = true; };
};
