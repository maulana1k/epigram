/* epigram Studio, "Copy as eval case": the dialog that turns a recorded request into a case of an eval suite. The server
   builds the text and checks it with the parser of `epigram eval`. Nothing here writes a file: the developer pastes it. */
import { add, api, h, icon, plural } from "./core.js";
import { callout, codeBlock, copy, copyIcon, copyMarks, empty, errBox, iconBtn, loading, openDialog } from "./ui.js";
import { fileLink } from "./editor.js";

// The scorers of epigram.evals.scorers, as the end of the sentence "The answer must".
var SCORERS = [["contains", "contain this text"], ["exact", "be exactly this text"], ["regex", "match this pattern"], ["json_schema", "be JSON that fits this schema"],
  ["similarity", "mean the same as this text"], ["llm_judge", "make a model say yes to this question"]];
var HINT = { contains: "30 days", exact: "Leave empty for an empty answer", regex: "(?i)refund", json_schema: '{"type": "object", "required": ["label"]}', similarity: "A text with the right meaning", llm_judge: "Does the answer name the refund window?" };
var NO_CASE = {
  no_route: ["The app has no such route now", "An eval case calls a route or a prompt of the app."],
  kind: ["Evals do not run this kind of route", "A case runs a chat route, a generate route or a prompt. For other routes, write a test in tests/."],
  file: ["This request has a file", "Files are never stored, and an eval case holds only text."]
};
var NO_TEXT = { flagged: "A guard flagged this request, so its text is not stored. Write the message yourself", off: 'The text is not stored, because log_prompts is "off". Write the message yourself' };
var PLACE = { new: "Save as", end: "Paste at the end of", line: "Paste as the last line of", list: "For" };

export function evalCase(id) {
  var gone = false, body = h("div", { class: "case-body" }, loading(5)), x = iconBtn("close", "Close", function () { close(); });
  var wrap = h("div", { class: "dialog-wrap", role: "dialog", "aria-modal": "true", "aria-labelledby": "case-title", hidden: true },
    h("div", { class: "dialog-box case-box" }, h("div", { class: "case-head" }, h("div", null, h("h2", { id: "case-title", text: "Copy as eval case" }), h("p", { text: "Keep this request, and check every new version of a prompt with it" })), x), body));
  document.body.appendChild(wrap);
  var shut = openDialog(wrap, x, function () { close(); });
  function close() { if (gone) return; gone = true; window.removeEventListener("hashchange", close); shut(); setTimeout(function () { wrap.remove(); }, 250); }
  window.addEventListener("hashchange", close);
  api("/requests/" + encodeURIComponent(id) + "/case").then(function (d) {
    if (gone) return;
    var no = NO_CASE[d.why];
    body.replaceChildren();
    add(body, no ? empty(no[0], no[1], null, "evals") : form(d, function () { return gone; }));
  }).catch(function (e) { if (!gone) body.replaceChildren(errBox(e)); });
}

function form(d, gone) {
  var at = d.targets[0], input = d.input, vars = {}, checks = [{ scorer: "contains", value: "" }], turn = 0, timer = null, ready = "";
  var given = h("div", { class: "case-part" }), rows = h("div", { class: "case-part" }), notes = h("div", { class: "case-notes" }), place = h("div", { class: "case-place" }), out = h("div", { class: "case-out" });
  var copyIt = h("button", { class: "btn primary sm", disabled: true, onclick: function () { copy(ready, copyIt); } }, copyMarks(), h("span", { text: "Copy" }));
  var where = h("select", { onchange: function () { at = d.targets[Number(where.value)]; drawGiven(); change(); } }, d.targets.map(function (t, i) {
    return h("option", { value: String(i), text: (t.new ? "New file " : "") + t.file + ", for the " + (t.route ? "route " + t.route : "prompt " + t.prompt) });
  }));

  function area(value, set, props) {
    var el = h("textarea", Object.assign({ oninput: function () { set(el.value); change(); } }, props));
    el.value = value; return el;
  }
  function drawGiven() {
    given.replaceChildren();
    if (at.route) add(given, h("label", { class: "field" }, "Message of the user", area(input, function (v) { input = v; }, { rows: "4" })));
    else add(given, at.variables.length ? at.variables.map(function (name) {
      // The recorded message is a guess for the only variable, and the note says so.
      if (vars[name] == null) vars[name] = at.variables.length === 1 ? d.input : "";
      return h("label", { class: "field" }, h("span", { class: "mono", text: name }), area(vars[name], function (v) { vars[name] = v; }, { rows: "2" }));
    }) : h("p", { class: "muted", text: "The prompt " + at.prompt + " has no variables, so the case has none" }));
  }
  function drawChecks(focus) {
    rows.replaceChildren(h("h3", { text: "The answer must" }));
    add(rows, checks.map(function (c, i) {
      var kind = h("select", { "aria-label": "Check " + (i + 1), onchange: function () { c.scorer = kind.value; value.placeholder = HINT[c.scorer]; change(); } }, SCORERS.map(function (s) { return h("option", { value: s[0], text: s[1] }); }));
      var value = area(c.value, function (v) { c.value = v; }, { rows: "1", "aria-label": "Value of check " + (i + 1), placeholder: HINT[c.scorer] });
      kind.value = c.scorer;
      if (focus === i) setTimeout(function () { value.focus(); }, 0);
      return h("div", { class: "case-check" }, kind, value, checks.length > 1 ? iconBtn("trash", "Remove check " + (i + 1), function () { checks.splice(i, 1); drawChecks(Math.min(i, checks.length - 1)); change(); }) : null);
    }));
    if (checks.length < 20) add(rows, h("button", { class: "btn sm", onclick: function () { checks.push({ scorer: "contains", value: "" }); drawChecks(checks.length - 1); change(); } }, icon("plus"), "Add a check"));
  }
  function say(r) {
    var used = checks.map(function (c) { return c.scorer; }), lines = [];
    if (r.holds.length) lines.push(["warn", "This looks like personal data: " + r.holds.join(", ") + ". Replace it before you save the case"]);
    if (d.text === "full") lines.push(["", "Text is stored in full. The case goes into the repository of your project with everything it contains"]);
    if (d.masked) lines.push(["", "Personal data was masked, so the case has placeholders such as <EMAIL>. Replace them with made-up values if the answer depends on them"]);
    if (!d.input) lines.push(["", NO_TEXT[d.text] || "The text of this request is not stored. Write the message yourself"]);
    if (d.left_out) lines.push(["", plural(d.left_out, "other message") + " of the conversation " + (d.left_out === 1 ? "is" : "are") + " left out, because a case holds one message. The answer can depend on " + (d.left_out === 1 ? "it" : "them")]);
    if (at.prompt) lines.push(["", "A prompt suite sends only the filled-in prompt. The values of its variables are not recorded" + (at.variables.length === 1 && d.input ? ", so the message is a guess for " + at.variables[0] : at.variables.length ? ", so fill them in" : "")]);
    if (used.indexOf("llm_judge") >= 0 || used.indexOf("similarity") >= 0) lines.push(["", "This check calls a model for every answer. Its name is judge_model or similarity_model at the top of the suite"]);
    return lines.map(function (l) { return l[0] ? callout(l[0], h("p", { text: l[1] })) : h("p", { class: "muted small", text: l[1] }); });
  }
  function change() { copyIt.disabled = true; clearTimeout(timer); timer = setTimeout(build, 150); }
  function build() {
    var mine = ++turn, send = { suite: at.suite, expect: checks };
    if (d.model) send.model = d.model;
    if (at.route) { send.route = at.route; send.input = input; }
    else { send.prompt = at.prompt; send.vars = {}; at.variables.forEach(function (v) { send.vars[v] = vars[v] || ""; }); }
    api("/evals/case", { method: "POST", body: send }).then(function (r) {
      if (gone() || mine !== turn) return;
      ready = r.text; copyIt.disabled = !!r.problem || !r.text;
      notes.replaceChildren(); add(notes, say(r));
      place.replaceChildren(h("span", { text: PLACE[r.place] }), r.new ? h("span", { class: "file-link" }, h("span", { class: "mono", text: r.file }), copyIcon(r.file, "path")) : fileLink(r.file));
      out.replaceChildren(); add(out, [r.problem ? h("p", { class: "case-problem", role: "status", text: r.problem }) : null, r.text ? codeBlock(r.text) : null]);
      out.querySelectorAll("pre").forEach(function (p) { p.tabIndex = 0; });
    }).catch(function (e) { if (!gone() && mine === turn) out.replaceChildren(errBox(e)); });
  }
  drawGiven(); drawChecks(); build();
  return [h("label", { class: "field" }, "Goes into", where), given, notes, rows,
    d.answer ? h("details", { class: "raw" }, h("summary", null, icon("chevron"), "The recorded answer"), codeBlock(d.answer)) : null,
    h("div", { class: "case-part" }, h("div", { class: "toolbar" }, place, h("span", { class: "grow" }), copyIt), out,
      h("p", { class: "muted small", text: "Studio does not write the file. Save it yourself, then run the suite under Evals" }))];
}
