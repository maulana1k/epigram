/* epigram Studio, the answers of one eval result: the candidate next to the baseline, case by case. Answers are model
   output: always inserted as text. */
import { add, api, fmt, h, icon, plural, score } from "./core.js";
import { empty, errBox, loading, pill, seg, table } from "./ui.js";
import { text } from "./timeline.js";

var PAGE = 50, show = "all";
var SHOW = [["all", "All", function () { return true; }], ["worse", "Got worse", function (c) { return c.change === "worse"; }],
  ["better", "Got better", function (c) { return c.change === "better"; }], ["changed", "Changed", function (c) { return c.changed === true; }]];

// run: the results file, for the names of the two sides
export function answersOf(file, run) {
  var box = h("div", { class: "answers" }, loading(6));
  api("/evals/answers?file=" + encodeURIComponent(file)).then(function (d) { box.replaceChildren(); add(box, view(d, run)); }).catch(function (e) { box.replaceChildren(errBox(e)); });
  return box;
}
function view(d, run) {
  if (!d.cases.length) return empty("No cases in this run", "", null, "evals");
  var list = h("div", { class: "ans-list" }), counts = SHOW.map(function (s) { return d.cases.filter(s[2]).length; });
  function name(id) { var i = SHOW.map(function (s) { return s[0]; }).indexOf(id); return SHOW[i][1] + " " + fmt(counts[i]); }
  function draw() {
    var hits = d.cases.filter(SHOW.filter(function (s) { return s[0] === (d.baseline ? show : "all"); })[0][2]), at = 0;
    list.replaceChildren();
    function more() {
      var next = hits.slice(at, at + PAGE), first = at === 0;
      at += next.length;
      add(list, next.map(function (c, i) { return row(c, d, run, first && i === 0); }));
      if (at < hits.length) {
        var left = hits.length - at, btn = h("button", { class: "btn sm ans-more", text: "Show " + fmt(Math.min(PAGE, left)) + " more of " + fmt(left), onclick: function () {
          var was = list.children.length - 1; btn.remove(); more(); list.children[was].querySelector("summary").focus({ preventScroll: true });
        } });
        list.appendChild(btn);
      }
    }
    if (hits.length) more();
    else list.appendChild(empty({ worse: "No case got worse", better: "No case got better", changed: "No answer changed" }[show] || "No cases", "", null, "check"));
  }
  draw();
  return [d.baseline ? h("div", { class: "ans-bar" }, seg(SHOW.map(function (s) { return s[0]; }), show, function (v) { show = v; draw(); }, name, "Which cases")) : null,
    d.notes.map(function (n) { return h("p", { class: "muted small ans-note", text: n }); }), list];
}
function question(c) { return c.input != null ? c.input : c.vars ? Object.keys(c.vars).map(function (k) { return c.vars[k]; }).join(", ") : ""; }

function row(c, d, run, open) {
  var tags = [c.candidate.error ? pill("err", "Error") : null, c.change === "worse" ? pill("err", "Got worse") : c.change === "better" ? pill("ok", "Got better") : null, c.changed ? pill("", "Changed") : null];
  var el = h("details", { class: "tl-open ans" }, h("summary", { class: "tl-line" }, icon("chevron"), h("b", { text: "Case " + fmt(c.index + 1) }), tags, h("span", { class: "ans-q", text: question(c) }),
    h("span", { class: "ans-score", title: c.baseline ? "Score of the baseline, then of the candidate" : "Score", text: (c.baseline ? score(c.baseline.score) + " \u2192 " : "") + score(c.candidate.score) }))), done = false;
  // Built when it first opens, so a run with many long answers costs nothing until then.
  function fill() { if (done) return; done = true; add(el, body(c, d, run)); }
  el.addEventListener("toggle", function () { if (el.open) fill(); });
  if (open) { fill(); el.open = true; }
  return el;
}

function body(c, d, run) {
  var n = Math.max(c.candidate.answers.length, c.baseline ? c.baseline.answers.length : 0), sides = h("div"), pick = null;
  if (n > 1) {
    pick = h("select", { onchange: function () { draw(Number(pick.value)); } });
    for (var i = 0; i < n; i++) pick.appendChild(h("option", { value: String(i), text: fmt(i + 1) + " of " + fmt(n) }));
  }
  function draw(at) {
    var a = c.baseline && c.baseline.answers[at], b = c.candidate.answers[at];
    sides.replaceChildren(h("div", { class: "ans-sides" + (c.baseline ? "" : " one") }, c.baseline ? side("Baseline", run.baseline.ref, c.baseline, at, n) : null, side(c.baseline ? "Candidate" : "Answer", run.candidate.ref, c.candidate, at, n)));
    if (!a || !b || a.text == null || b.text == null) return;
    var out = h("div", null, a.text === b.text ? h("p", { class: "muted", text: "Both answers are the same" }) : loading(2));
    sides.appendChild(h("section", { class: "tl-part" }, h("h4", { text: "Difference, from the baseline to the candidate" }), out));
    if (a.text !== b.text) api("/evals/diff?file=" + encodeURIComponent(d.file) + "&case=" + c.index + "&repeat=" + at).then(function (r) { out.replaceChildren(difference(r)); }).catch(function (e) { out.replaceChildren(errBox(e)); });
  }
  draw(0);
  return h("div", { class: "ans-body" },
    c.input != null ? part("Message", block(c.input, "Message")) : c.vars ? part("Variables", Object.keys(c.vars).map(function (k) { return h("div", { class: "ans-var" }, h("span", { class: "mono muted", text: k }), block(String(c.vars[k]), k)); })) : null,
    pick ? h("label", { class: "field-inline" }, "Repeat", pick) : null, sides,
    c.checks.length ? part("Checks" + (n > 1 ? ", the mean of " + plural(n, "repeat") : ""), h("div", { class: "box" }, table([{ label: "Check" }, { label: "Expected" }].concat(c.baseline ? [{ label: "Baseline", num: 1 }] : [], [{ label: c.baseline ? "Candidate" : "Score", num: 1 }]), c.checks.map(function (k) {
      return h("tr", null, h("td", { title: k.scorer, text: k.label === k.scorer ? k.label : k.label + " (" + k.scorer + ")" }), h("td", { class: "wrap-text dim", text: k.value == null ? "-" : text(k.value) }),
        c.baseline ? h("td", { class: "num dim", text: score(k.baseline) }) : null, h("td", { class: "num", text: score(k.score) }));
    })))) : null);
}
function part(title, inner) { return h("section", { class: "tl-part" }, h("h4", { text: title }), inner); }
// A long text scrolls in its own box, which the keyboard can reach.
function block(value, label) { return h("div", { class: "code-block ans-text", tabindex: "0", role: "region", "aria-label": label, text: value }); }
function side(label, ref, s, at, n) {
  var a = s.answers[at], own = n > 1 && a && a.score != null ? a.score : s.score;
  return h("section", { class: "ans-side" }, h("h4", null, h("b", { text: label }), h("span", { class: "mono", text: ref }), h("span", { class: "ans-score", text: score(own) })),
    s.error ? h("p", { class: "err-text", text: s.error }) : null,
    a && a.text ? block(a.text, label) : a && a.text === "" ? h("p", { class: "muted", text: "Empty answer" }) : a && !s.error ? h("p", { class: "muted", text: "Not stored, because log_prompts was off" })
      : h("p", { class: "muted", text: s.error ? "No answer" : "The answer is not in this file" }));
}
function difference(r) {
  if (!r.by) return h("p", { class: "muted", text: "Too long to compare. Read the two answers above" });
  return h("div", { class: "code-block ans-text ans-diff", tabindex: "0", role: "region", "aria-label": "Difference" }, r.parts.map(function (p) { return h({ "-": "del", "+": "ins" }[p[0]] || "span", { text: p[1] }); }));
}
