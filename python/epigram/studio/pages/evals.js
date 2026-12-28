import { add, api, fixed, fmt, h, pages, plural, score, signed, usd, when } from "../core.js";
import { answersOf } from "../answers.js";
import { spark } from "../charts.js";
import {
  blank, callout, confirmDialog, copyBtn, detailTabs, docsBtn, empty, errBox, facts, fold, frame, head, idCell, itemHead, link,
  loading, master, meter, pill, refreshBtn, section, sm, strip, table, toast
} from "../ui.js";
import { fileLink } from "../editor.js";

// Evals: the suites of the project with a form to run one, and the stored results.
// #/evals and #/evals/suites/<name> show the suites, #/evals/results and #/evals/<results file> the results.
pages.evals = function (root, arg) {
  if (arg === "results") return results("");
  if (arg && arg.indexOf("suites/") !== 0) return results(arg);
  return suites(arg ? arg.slice(7) : "");
};
function views(on) { return [["#/evals", "Suites", on === "suites"], ["#/evals/results", "Results", on === "results"]]; }
// A run fails only against a baseline or a min_score, or when it is incomplete. Without either, "pass" would say nothing.
function noBar(r) { return r.result === "pass" && r.min_score == null && !r.baseline; }
function verdict(r) { var result = r.result; return noBar(r) ? ["", "No bar set"] : [result === "pass" ? "ok" : "err", result ? result.charAt(0).toUpperCase() + result.slice(1) : "-"]; }
function full(c) { return c.score > 1 - 1e-9; }
function passedText(n, of) { return fmt(n) + " of " + plural(of, "case") + " passed"; }
function targetText(t) { return !t ? "-" : t.prompt ? "Prompt " + t.prompt : "Route " + t.route; }

// ---------- suites ----------
var evalForms = {};  // what was picked for each suite, kept while Studio is open
function suites(picked) {
  var gone = false, data = null, job = null, timer = null, jobEl = h("div", { "aria-live": "polite" }), startBtn = null, recent = h("div");
  head("Evals", "", [refreshBtn(load)], views("suites"));
  frame(null, loading(6));
  var view = master("Search suites", function (name) { picked = name; history.replaceState(null, "", "#/evals/suites/" + encodeURIComponent(name)); draw(); });
  function running() { return !!job && job.state === "running"; }
  function draw() {
    if (!data.suites.length) {
      blank(empty("No suites yet", "A suite is a file such as evals/support.toml with cases and what to expect from each answer.", docsBtn("epigram docs read guides/prompts-evals-feedback"), "evals"));
      return;
    }
    if (!data.suites.some(function (s) { return s.name === picked; })) picked = data.suites[0].name;
    view.set(data.suites.map(function (s) {
      return { id: s.name, title: s.name, find: s.file + " " + JSON.stringify(s.target || ""), sub: s.error ? s.file : targetText(s.target) + " \u00b7 " + plural(s.cases, "case"), pill: s.error ? ["err", "Error"] : null };
    }), picked);
    var s = data.suites.filter(function (x) { return x.name === picked; })[0];
    view.main.replaceChildren(itemHead(s.name, s.error ? pill("err", "Error") : null, s.error ? s.file : targetText(s.target)));
    if (s.error) { add(view.main, callout("err", [h("p", { text: s.error }), h("p", null, fileLink(s.file, s.line))])); startBtn = null; return; }
    // The last results first, then the form that makes a new one.
    add(view.main, h("div", { class: "suite" }, recent, section("Run it", h("div", null, form(s), jobEl)),
      section("Suite", facts([["File", fileLink(s.file)], ["Cases", fmt(s.cases)], ["Scorers", s.scorers.join(", ") || "None"], s.min_score != null ? ["Min score", fixed(s.min_score, 3)] : null]))));
    drawJob(); loadRecent(s.name);
  }
  function form(s) {
    var isRoute = !!s.target.route, was = evalForms[s.name] = evalForms[s.name] || { repeats: 1 }, plan = null, turn = 0, planEl = h("div", { class: "plan", "aria-live": "polite" });
    function select(key, items) {
      var el = h("select", { onchange: function () { was[key] = el.value; ask(); } }, items.map(function (x) { return h("option", { value: x[0], text: x[1] }); }));
      el.value = was[key] || ""; if (el.selectedIndex < 0) { el.value = ""; was[key] = ""; }
      return el;
    }
    function number(key, props) { var el = h("input", Object.assign({ type: "number", oninput: function () { was[key] = el.value; ask(); } }, props)); el.value = was[key] == null ? "" : was[key]; return el; }
    var others = data.models.filter(function (m) { return m.name !== "mock"; }).map(function (m) { return [m.name, m.name + (m.hosted ? " (hosted)" : "")]; });
    var latest = s.versions[s.versions.length - 1];
    var fields = [h("label", { class: "field" }, "Model", select("model", [["", isRoute ? "The models of the route" : s.model ? s.model + ", from the suite" : "Pick a model"], ["mock", "mock, free and scripted"]].concat(isRoute ? [] : others)))];
    if (!isRoute) fields.push(h("label", { class: "field" }, "Prompt version", select("prompt", [["", latest ? latest + ", the latest" : "The latest"]].concat(s.versions.map(function (v) { return [v, v]; })))),
      h("label", { class: "field" }, "Compare with", select("baseline", [["", "Nothing"]].concat(s.versions.map(function (v) { return [v, v]; })))));
    var more = [h("label", { class: "field" }, "Repeats of each case", number("repeats", { min: "1", max: "100", step: "1" })),
      h("label", { class: "field" }, "Stop at this cost, in USD", number("max_cost_usd", { min: "0", step: "any", placeholder: String(data.max_cost_usd) }))];
    startBtn = h("button", { class: "btn primary", text: "Run", disabled: true, onclick: function () { start(plan); } });
    startBtn._ready = false;
    function choice() {
      var c = { suite: s.name, repeats: Number(was.repeats) || 1 };
      ["model", "prompt", "baseline"].forEach(function (k) { if (was[k]) c[k] = was[k]; });
      return c;
    }
    function ask() {
      var mine = ++turn, btn = startBtn;
      btn._ready = false; paintStart();
      api("/evals/plan", { method: "POST", body: choice() }).then(function (d) {
        if (gone || mine !== turn) return;
        plan = d; btn._ready = true; planEl.replaceChildren(); add(planEl, planView(d)); paintStart();
      }).catch(function (e) { if (!gone && mine === turn) planEl.replaceChildren(errBox(e)); });
    }
    function start(p) {
      var body = choice(), cap = was.max_cost_usd === "" || was.max_cost_usd == null ? null : Number(was.max_cost_usd);
      if (cap != null) body.max_cost_usd = cap;
      if (p.paid_calls) body.confirm_calls = p.paid_calls;
      var first = !p.paid_calls ? Promise.resolve(true) : confirmDialog("Run " + s.name + " on a hosted model?",
        p.calls.filter(function (c) { return c.hosted.length; }).map(function (c) { return plural(c.calls, c.what === "answers" && isRoute ? "request" : "call") + " to " + (isRoute && c.what === "answers" ? s.target.route + ", which can call " : "") + c.hosted.join(", "); }).join("; ") +
        (isRoute ? ". This can cost money. The run stops once it has cost " : ". This costs money. The run stops once it has cost ") + usd(cap == null ? p.max_cost_usd : cap) + ".", "Run " + plural(p.cases, "case"));
      first.then(function (yes) {
        if (!yes) return;
        return api("/evals/start", { method: "POST", body: body }).then(function (d) { job = d.job; drawJob(); poll(); });
      }).catch(function (e) { toast(e.message, "err"); check(); });
    }
    ask();
    return h("div", { class: "eval-run" }, h("div", { class: "eval-fields" }, fields), fold("More options", h("div", { class: "eval-fields" }, more), Number(was.repeats) !== 1 || !!was.max_cost_usd), h("div", { class: "eval-go" }, startBtn, planEl));
  }
  // What the run calls, in a line for each model, and what it can cost.
  function planView(p) {
    if (!p.calls.length) return [h("p", { class: "muted", text: "Nothing to call: the suite has no cases" })];
    return p.calls.map(function (c) {
      return h("div", { class: "toolbar" }, h("span", null, plural(c.calls, c.what.replace(/s$/, ""), c.what) + " from ", h("span", { class: "mono", text: c.model })), c.hosted.length ? pill("warn", c.hosted.indexOf(c.model) >= 0 ? "Hosted, costs money" : "Can reach a hosted model") : pill("", c.provider === "mock" ? "Free, scripted" : "Runs here"));
    }).concat(p.notes.map(function (n) { return h("p", { class: "muted small", text: n }); }));
  }
  function paintStart() { if (startBtn) startBtn.disabled = !startBtn._ready || running(); }
  function drawJob() {
    paintStart();
    if (!job) { jobEl.replaceChildren(); return; }
    var j = job, kids;
    if (j.state === "running") {
      kids = [h("div", { class: "toolbar" }, h("b", { text: "Running " + j.suite }), h("span", { class: "muted", text: usd(j.cost_usd) + " so far" }), h("span", { class: "grow" }), h("button", { class: "btn sm", text: "Cancel", onclick: cancel })),
        meter("Cases", fmt(j.done) + " of " + fmt(j.total), j.total ? j.done / j.total : 0)];
    } else if (j.state === "done") {
      kids = [h("div", { class: "toolbar" }, pill.apply(null, verdict(j)), h("b", { text: j.suite + " has finished" }), h("span", { class: "muted", text: (j.passed == null ? plural(j.done, "case") : passedText(j.passed, j.cases)) + ", " + usd(j.cost_usd) }), j.file ? link("Open the result", "#/evals/" + encodeURIComponent(j.file)) : null),
        j.capped ? h("p", { class: "muted", text: "The cost limit stopped it before every case ran. Raise the limit or run fewer repeats." }) : null];
    } else if (j.state === "cancelled") {
      kids = [h("div", { class: "toolbar" }, pill("", "Cancelled"), h("span", { text: j.suite + " stopped after " + plural(j.done, "case") + " of " + fmt(j.total) + ". These cost " + usd(j.cost_usd) + ", without the call that was going on. No result was written" }))];
    } else kids = [callout("err", [h("p", null, h("b", { text: j.suite + " did not finish" })), h("p", { text: j.error || "" })])];
    jobEl.replaceChildren(h("div", { class: "eval-job" }, kids));
  }
  function cancel() { api("/evals/cancel", { method: "POST" }).then(function (d) { job = d.job; drawJob(); }).catch(function (e) { toast(e.message, "err"); check(); }); }
  function check() {
    return api("/evals/current").then(function (d) {
      if (gone) return;
      var was = running();
      if (was && !d.job) toast("epigram dev restarted, so the eval ended without a result", "err");
      job = d.job; drawJob();
      if (was && job && job.state === "done") loadRecent(picked);
    }).catch(function (e) { if (!gone) toast(e.message, "err"); });
  }
  function poll() { clearTimeout(timer); if (!gone && running()) timer = setTimeout(function () { check().then(poll); }, 700); }
  function loadRecent(name) {
    api("/evals?suite=" + encodeURIComponent(name)).then(function (d) {
      if (gone || picked !== name) return;
      recent.replaceChildren(section("Last results", d.runs.length ? table([{ label: "Result" }, { label: "Score", num: 1 }, { label: "Model" }, { label: "When", num: 1 }], d.runs.slice(0, 5).map(function (r) {
        return h("tr", { class: "click", tabindex: "0", onclick: function () { location.hash = "#/evals/" + encodeURIComponent(r.file); } }, h("td", null, pill.apply(null, verdict(r))), h("td", { class: "num", text: score(r.candidate && r.candidate.score) }),
          h("td", { class: "mono dim", text: (r.candidate && r.candidate.model) || "-" }), h("td", { class: "num dim" }, r.created_at ? when(Date.parse(r.created_at)) : "-"));
      })) : h("p", { class: "muted", text: "This suite has not run yet." })));
    }).catch(function (e) { recent.replaceChildren(errBox(e)); });
  }
  function load() {
    Promise.all([api("/evals/suites"), api("/evals/current")]).then(function (d) { if (gone) return; data = d[0]; job = d[1].job; draw(); poll(); }).catch(function (e) { if (!gone) frame(null, errBox(e)); });
  }
  load();
  return function () { gone = true; clearTimeout(timer); };
}

// ---------- results: the stored runs beside the picked one ----------
var evalTab = "checks";
function results(arg) {
  var gone = false, runs = null, picked = arg || "";
  head("Evals", "", [refreshBtn(load)], views("results"));
  frame(null, loading(6));
  var view = master("Search suites", function (file) { picked = file; history.replaceState(null, "", "#/evals/" + encodeURIComponent(file)); showRun(); });
  function at(r) { return r.created_at ? when(Date.parse(r.created_at)) : "-"; }
  function change(cmp) { return cmp ? signed(cmp.difference) + (cmp.within_noise ? " (noise)" : "") : "-"; }
  function draw() {
    if (!runs.length) {
      blank(empty("No eval results yet", "Run a suite on the Suites tab, or run epigram eval while epigram dev is stopped.", h("a", { class: "btn", href: "#/evals", text: "Open the suites" }), "evals"));
      return;
    }
    if (!runs.some(function (r) { return r.file === picked; })) {
      if (picked) toast("That run is not among the latest 100.", "err");
      picked = runs[0].file;
    }
    view.set(runs.map(function (r) {
      return { id: r.file, title: r.suite, key: r.file, find: r.file + " " + r.result, pill: verdict(r),
        sub: ["Score " + score(r.candidate && r.candidate.score) + (r.comparison ? " \u00b7 " + change(r.comparison) : "") + " \u00b7 ", at(r)] };
    }), picked);
    showRun();
  }
  function showRun() {
    var file = picked, sum = runs.filter(function (r) { return r.file === file; })[0];
    if (!view.main.firstChild) view.main.appendChild(loading(6));
    api("/evals/run?file=" + encodeURIComponent(file)).then(function (d) {
      if (gone || picked !== file) return;
      var r = d.run, c = r.candidate, b = r.baseline, cmp = r.comparison, target = r.target ? (r.target.prompt ? "prompt " + r.target.prompt : "route " + r.target.route) : "-";
      var bChecks = {};
      (b ? b.checks : []).forEach(function (k) { bChecks[k.check + "|" + k.scorer] = k.mean; });
      var trend = runs.filter(function (x) { return x.suite === r.suite; }).reverse().map(function (x) { return x.candidate ? x.candidate.score || 0 : 0; });
      var parts = {
        checks: function () {
          return table([{ label: "Check" }, { label: "Scorer" }, { label: "Candidate", num: 1 }, { label: "Baseline", num: 1 }], c.checks.map(function (k) {
            var bm = bChecks[k.check + "|" + k.scorer];
            return h("tr", null, h("td", { text: k.check }), h("td", { class: "dim", text: k.scorer }), h("td", { class: "num", text: score(k.mean) }), h("td", { class: "num dim", text: bm == null ? "-" : score(bm) }));
          }), empty("No checks in this run", "Add expect to the cases of the suite.", null, "evals"));
        },
        cases: function () { return answersOf(file, r); },
        details: function () {
          return facts([["File", idCell(file, "file name")], ["Target", target], ["Model", c.model || "-"], ["Candidate", c.ref + ", " + plural(c.n, "case") + ", " + plural(c.samples, "sample")],
            b ? ["Baseline", b.ref + (r.baseline_source && r.baseline_source !== "run" ? " (file)" : "")] : null, cmp && cmp.noise != null ? ["Noise band", "\u00b1" + fixed(cmp.noise, 3)] : null,
            ["Margin", fixed(r.margin, 3)], r.min_score != null ? ["Min score", fixed(r.min_score, 3)] : null, ["Cost", usd(r.cost_usd) + " of " + usd(r.max_cost_usd)],
            r.diagnostics.length ? ["Diagnostics", r.diagnostics.map(function (x) { return x.code; }).join(", ")] : null]);
        }
      };
      var body = h("div");
      function fill() { body.classList.toggle("pad", evalTab === "details"); body.replaceChildren(parts[evalTab]()); }
      view.main.replaceChildren(itemHead(r.suite, pill.apply(null, verdict(r)), [target + ", " + (c.model || "-") + ", ", sum ? at(sum) : at(r)], [h("a", { class: "btn sm", href: "#/evals/suites/" + encodeURIComponent(r.suite), text: "Run it again" }), sm(copyBtn("Copy command", "epigram eval " + r.suite + (c.model ? " --model " + c.model : "")))]));
      add(view.main, [noBar(r) ? callout("", [h("p", { text: "Nothing says how good is good enough, so this run could not fail" }), h("p", null, "Add ", h("code", { text: "min_score" }), " from 0 to 1 at the top of the suite file, or compare with a baseline")]) : null, strip([["Score", score(c.score)], ["Baseline", b ? score(b.score) : "-"], ["Change", change(cmp), cmp && cmp.within_noise ? "The change is inside the noise band, so it is neither a win nor a loss. Add cases until the band is narrower than the change you care about." : null],
        ["Cases passed", fmt(c.cases.filter(full).length) + " of " + fmt(c.n), "A case passes when it has the full score of 1 on every check."], trend.length > 1 ? ["Score per run", spark(trend), "The candidate score of each run of this suite, from 0 to 1, oldest to newest."] : null]),
        detailTabs([["checks", "Checks"], ["cases", "Cases"], ["details", "Details"]], evalTab, function (v) { evalTab = v; fill(); }), body]);
      fill();
    }).catch(function (e) { if (!gone) view.main.replaceChildren(errBox(e)); });
  }
  function load() {
    api("/evals").then(function (d) { if (!gone) { runs = d.runs; draw(); } }).catch(function (e) { frame(null, errBox(e)); });
  }
  load();
  return function () { gone = true; };
}
