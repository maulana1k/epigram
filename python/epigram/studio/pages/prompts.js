import { add, api, fmt, h, pages, plural, when } from "../core.js";
import {
  blank, callout, codeBlock, copyBtn, detailTabs, docsBtn, empty, errBox, facts, frame, head, idCell, itemHead,
  loading, master, picker, pill, refreshBtn, sm, strip, table
} from "../ui.js";
import { fileLink } from "../editor.js";

// A unified diff, one span per line, colored by its first character. Text only, never HTML.
function diffBlock(text) {
  var lines = text.replace(/\n$/, "").split("\n");
  return h("pre", { class: "code-block diff" }, lines.map(function (l) {
    var c = /^(\+\+\+|---)/.test(l) ? "hd" : l.charAt(0) === "@" ? "hunk" : l.charAt(0) === "+" ? "add" : l.charAt(0) === "-" ? "del" : "";
    return h("span", { class: c, text: l + "\n" });
  }));
}
var RECORD = { recorded: ["ok", "Recorded"], not_recorded: ["", "Not recorded"], changed: ["err", "Changed"] };
// `values` keeps what was typed for a variable, so it is still there in the next version of the prompt.
var promptState = { name: "", version: "", view: "text", other: "", values: {} };
pages.prompts = function (root, arg) {
  var gone = false, all = null;
  if (arg) { var at = arg.split("@"); promptState.name = at[0]; promptState.version = at[1] || ""; }
  head("Prompts", "A version is frozen once the app records it, so put each change in a new file", [refreshBtn(load)]);
  frame(null, loading(6));
  var view = master("Search prompts", function (name) { go(name, ""); });
  function go(name, version) {
    promptState.name = name; promptState.version = version; promptState.other = "";
    history.replaceState(null, "", "#/prompts/" + encodeURIComponent(name) + (version ? "@" + version : ""));
    draw();
  }
  function draw() {
    if (!all.length) {
      blank(empty("No prompts yet", "Add a file such as prompts/support.v1.md.", docsBtn("epigram docs read guides/prompts-evals-feedback"), "prompts"));
      return;
    }
    var order = [], by = {};
    all.forEach(function (p) { if (!by[p.name]) { by[p.name] = []; order.push(p.name); } by[p.name].push(p); });
    if (!by[promptState.name]) promptState.name = order[0];
    var versions = by[promptState.name], latest = versions[versions.length - 1];
    var cur = versions.filter(function (p) { return p.version === promptState.version; })[0] || latest;
    promptState.version = cur.version;
    view.set(order.map(function (k) {
      var vs = by[k], used = vs.reduce(function (a, p) { return a.concat(p.routes); }, []).filter(function (r, i, a) { return a.indexOf(r) === i; });
      return { id: k, title: k, find: vs.map(function (p) { return p.description || ""; }).join(" "), sub: plural(vs.length, "version") + " \u00b7 " + (used.length ? used.join(", ") : "no route"),
        pill: vs.some(function (p) { return p.status === "changed"; }) ? RECORD.changed : null };
    }), promptState.name);
    var body = h("div");
    view.main.replaceChildren(itemHead(cur.ref, pill.apply(null, RECORD[cur.status]), cur.description || cur.file, [sm(copyBtn("Copy text", cur.text)), sm(copyBtn("Copy reference", cur.ref))]));
    add(view.main, [cur.status === "changed" ? callout("err", [h("p", { text: cur.file + " changed after it was recorded (F211)." }),
      h("p", { text: "Recorded versions are immutable. Restore the file and put the change in a new version, for example " + cur.name + ".v" + (Number(latest.version.slice(1)) + 1) + ".md." })]) : null,
      strip([["Version", cur.version + (cur === latest ? ", latest" : "")], ["Versions", fmt(versions.length)], ["Variables", fmt(cur.variables.length), cur.variables.join(", ") || "This version has none."], ["Routes", fmt(cur.routes.length), cur.routes.join(", ") || "No route uses " + cur.ref + "."],
        ["Recorded", cur.recorded_at ? when(Date.parse(cur.recorded_at)) : "-", "At startup epigram records the SHA-256 of each version. Changed means the file no longer matches that record (F211): restore it and make a new version."]]),
      detailTabs([["text", "Text"], ["fill", "Fill in"], ["diff", "Diff"], ["versions", "Versions"]], promptState.view, function (v) { promptState.view = v; fill(); }), body]);
    function fill() {
      body.classList.toggle("pad", promptState.view !== "versions");
      if (promptState.view === "text") {
        body.replaceChildren(codeBlock(cur.text), h("div", { class: "dsec" }, facts([["File", fileLink(cur.file)], cur.model ? ["Model", cur.model] : null, ["Variables", cur.variables.join(", ") || "None"], ["Routes", cur.routes.length ? h("span", { class: "mono", text: cur.routes.join(", ") }) : "None"], ["SHA-256", idCell(cur.sha256, "SHA-256", 16)]])));
        return;
      }
      if (promptState.view === "fill") { body.replaceChildren(fillIn(cur)); return; }
      if (promptState.view === "versions") {
        body.replaceChildren(table([{ label: "Version" }, { label: "Description" }, { label: "Routes" }, { label: "Record" }], versions.slice().reverse().map(function (p) {
          return h("tr", { class: "click" + (p === cur ? " selected" : ""), onclick: function () { go(p.name, p.version); } }, h("td", { class: "mono", text: p.ref }), h("td", { class: "dim", text: p.description || "-" }),
            h("td", { class: "mono dim", text: p.routes.join(", ") || "-" }), h("td", null, pill.apply(null, RECORD[p.status])));
        })));
        return;
      }
      var others = versions.filter(function (p) { return p !== cur; });
      if (!others.length) { body.replaceChildren(empty("Nothing to compare", cur.name + " has one version. Add " + cur.name + ".v" + (Number(latest.version.slice(1)) + 1) + ".md to see a diff.", null, "prompts")); return; }
      var idx = versions.indexOf(cur), dflt = (versions[idx - 1] || versions[idx + 1]).ref;
      if (!others.some(function (p) { return p.ref === promptState.other; })) promptState.other = dflt;
      var pick = picker({ items: others.map(function (p) { return [p.ref, p.ref]; }), value: promptState.other, label: "Compare with", mono: true, onPick: function (v) { promptState.other = v; fill(); } });
      var out = h("div", { style: "margin-top:16px" }, loading());
      body.replaceChildren(h("div", { class: "toolbar" }, pick.el, h("span", { class: "grow" }), sm(copyBtn("Copy command", "epigram prompts diff " + promptState.other + " " + cur.ref))), out);
      api("/prompts/diff?old=" + encodeURIComponent(promptState.other) + "&new=" + encodeURIComponent(cur.ref)).then(function (d) {
        if (gone) return;
        out.replaceChildren(d.same ? empty("Same text", d.old + " and " + d.new + " have the same text.", null, "check") : diffBlock(d.diff));
        if (d.variables_added.length || d.variables_removed.length) out.appendChild(h("div", { class: "dsec" }, facts([d.variables_added.length ? ["Variables added", d.variables_added.join(", ")] : null, d.variables_removed.length ? ["Variables removed", d.variables_removed.join(", ")] : null])));
      }).catch(function (e) { out.replaceChildren(errBox(e)); });
    }
    fill();
  }
  // The text a handler gets from render(), as the values are typed. The server fills it in with the same code.
  function fillIn(cur) {
    var values = promptState.values[cur.name] = promptState.values[cur.name] || {}, out = h("div", { class: "fill-out", "aria-live": "polite" }), timer = null, turn = 0;
    function show() {
      var mine = ++turn, send = {};
      cur.variables.forEach(function (v) { send[v] = values[v] || ""; });
      api("/prompts/render", { method: "POST", body: { ref: cur.ref, values: send } }).then(function (d) {
        if (gone || mine !== turn) return;
        var size = d.tokens == null ? plural(d.chars, "character") + ". No model to count tokens for" : (d.exact ? "" : "About ") + plural(d.tokens, "token") + (d.exact ? " counted by " : " for ") + d.model + ", " + plural(d.chars, "character");
        var empties = cur.variables.filter(function (v) { return !send[v]; });
        out.replaceChildren(h("div", { class: "toolbar" }, h("b", { text: "Rendered text" }), h("span", { class: "muted", text: size }), h("span", { class: "grow" }), sm(copyBtn("Copy", d.text))), codeBlock(d.text));
        if (empties.length) out.appendChild(h("p", { class: "muted", text: "Still empty: " + empties.join(", ") }));
      }).catch(function (e) { if (!gone && mine === turn) out.replaceChildren(errBox(e)); });
    }
    show();
    return h("div", { class: "fill-in" }, h("div", { class: "fill-fields" }, cur.variables.length ? cur.variables.map(function (v) {
      var box = h("textarea", { rows: "2", placeholder: "Text for " + v, oninput: function () { values[v] = box.value; clearTimeout(timer); timer = setTimeout(show, 200); } });
      box.value = values[v] || "";
      return h("label", { class: "field" }, h("span", { class: "mono", text: v }), box);
    }) : h("p", { class: "muted", text: "This version has no variables, so its text is always the same." }), h("p", { class: "muted", text: "No model is called." })), out);
  }
  function load() {
    api("/prompts").then(function (d) { if (!gone) { all = d.prompts; draw(); } }).catch(function (e) { frame(null, errBox(e)); });
  }
  load();
  return function () { gone = true; };
};
