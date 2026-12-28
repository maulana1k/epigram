/* epigram Studio, the drawer of Logs: what one request did, or one exception with its stack. First a sentence and the
   main steps, then everything else, folded. */
import { api, exact, fmt, h, ms, plural, usd, when } from "./core.js";
import { codeBlock, copyBtn, copyItem, empty, errBox, facts, fold, idCell, loading, moreMenu, openDrawer, pill, section, sm, statusEl, table } from "./ui.js";
import { outcome } from "./records.js";
import { fileLink } from "./editor.js";
import { evalCase } from "./evalcase.js";
import { agentItem, curlOf, runAgain } from "./rerun.js";
import { errorStack, fromCache, guardTable, linkTo, masked, messages, names, notes, statePill, text, timeline, took } from "./timeline.js";

function title(t) { document.getElementById("drawer-title").textContent = t; }
function sub() { document.getElementById("drawer-sub").replaceChildren.apply(document.getElementById("drawer-sub"), Array.prototype.slice.call(arguments).filter(Boolean)); }

// `id` can also be that of an agent run or a job. Their own pages have the decisions and the actions.
export function openRequest(id, onClose) {
  var gone = false, timer = null, sig = "", box = h("div", { class: "tl-page" }, loading(8));
  openDrawer("req:" + id, "Request", null, box, function (moved) { gone = true; clearTimeout(timer); if (!moved) onClose(); });
  (function load() {
    api("/requests/" + encodeURIComponent(id)).then(function (t) {
      var now = JSON.stringify([t.steps, t.started, t.record, t.about]);
      if (gone) return;
      if (now !== sig) { sig = now; draw(t); }
      // A job or a run that it started can still be busy.
      if (t.started.concat([t.about]).some(function (s) { return s.state === "queued" || s.state === "running"; }) || !t.steps.length) timer = setTimeout(load, 2000);
    }).catch(function (e) { if (!gone && !sig) box.replaceChildren(errBox(e)); });
  })();
  function draw(t) {
    var r = t.record, body = document.getElementById("drawer-body"), at = body.scrollTop, open = Array.prototype.map.call(box.querySelectorAll("details"), function (d) { return d.open; }), all = !!box.querySelector(".tl.all");
    title(r ? r.route : t.about.name || t.id); sub(r ? statusEl(r.status) : t.about.state ? statePill(t.about.state) : null, t.ts ? when(t.ts) : null);
    var said = story(t);
    box.replaceChildren(h("div", { class: "story" }, h("p", { class: "lead" }, said.tone ? h("span", { class: "dot " + said.tone }) : null, h("span", null, said.text)), said.note ? h("p", { class: "muted", text: said.note }) : null), actions(t),
      h("div", { class: "tl-notes" }, notes(t).map(function (n) { return h("p", { class: "muted small", text: n }); })),
      t.steps.length ? timeline(t.steps, { self: t.id, names: names(t), main: true }) : empty("Nothing recorded yet", "Steps show up when the request, run or job attempt ends.", null, "clock"),
      h("div", { class: "folds" }, details(t).filter(Boolean)));
    // A redraw of a request that is still busy keeps what the reader opened, and the place.
    if (all) box.querySelector(".tl-more").click();
    Array.prototype.forEach.call(box.querySelectorAll("details"), function (d, i) { if (i < open.length && open.length === box.querySelectorAll("details").length) d.open = open[i]; });
    body.scrollTop = at;
  }
}

// What happened, in one sentence: { tone, text, note }.
function story(t) {
  var r = t.record, bad, note;
  var error = t.steps.filter(function (s) { return s.kind === "error"; }).pop(), waits = t.steps.filter(function (s) { return s.kind === "decision" && s.waits; }), tools = t.steps.filter(function (s) { return s.kind === "tool"; }).length;
  var raised = error ? [h("b", { text: error.type }), error.message ? ": " + error.message : ""] : null;
  if (!r) return raised ? { tone: "err", text: ["Raised "].concat(raised) } : { tone: "", text: { run: "An agent run", job: "A background job" }[t.about.kind] || "A request that is still going on" };
  bad = outcome(r);
  note = r.model && !fromCache(r) ? [r.model, fmt((r.tokens_in || 0) + (r.tokens_out || 0)) + " tokens", usd(r.cost_usd)].join(", ") : null;
  if (bad && r.status >= 400) note = [r.status + (r.error_code ? " " + r.error_code : ""), note].filter(Boolean).join(", ");
  if (bad && raised && r.status >= 500) return { tone: "err", text: ["Failed after " + took(r.latency_ms) + " with "].concat(raised), note: note };
  if (bad) return { tone: bad.tone, text: bad.word + " after " + took(r.latency_ms) + (bad.why ? ", because " + bad.why : ""), note: note };
  if (waits.length) return { tone: "warn", text: "Waits for your decision on " + (waits.length === 1 ? waits[0].tool : plural(waits.length, "tool call")), note: note };
  if (fromCache(r)) return { tone: "ok", text: "Answered from the cache in " + took(r.latency_ms), note: "No model was called" + (r.saved_usd ? ", which saved " + usd(r.saved_usd) : "") };
  var tried = t.steps.filter(function (s) { return s.kind === "model" && s.outcome === "error"; }).map(function (s) { return s.model; }).filter(function (m, i, a) { return m !== r.model && a.indexOf(m) === i; });
  return { tone: "ok", text: "Answered in " + took(r.latency_ms) + (tools ? " after " + plural(tools, "tool call") : "") + (tried.length ? ", after " + tried.join(" and ") + " failed" : ""), note: note };
}

var NO_AGAIN = { no_text: "It cannot be sent again from here, because its input is not stored", file: "It cannot be sent again from here, because files are not stored", no_route: "The app has no such route now" };
function actions(t) {
  var r = t.record, a = t.again, says, waits = t.steps.filter(function (s) { return s.kind === "decision" && s.waits; })[0];
  if (t.about.kind === "run" || t.about.kind === "job") return h("div", { class: "tl-acts" }, h("a", { class: "btn primary sm", href: linkTo(t.about.kind, t.id), text: t.about.kind === "run" ? "Open the agent run" : "Open the job" }));
  if (!r) return "";
  if (a.why === "plain") says = r.route.indexOf("{") >= 0 || r.method !== "GET" ? "Path parameters and bodies of plain routes are not stored, so fill them in yourself" : null;
  else says = NO_AGAIN[a.why] || (a.masked ? "Personal data in its input was masked, so what you send again differs from the original" : null);
  return h("div", null, h("div", { class: "tl-acts" }, waits ? h("a", { class: "btn primary sm", href: linkTo("run", waits.owner), text: "Decide" }) : null,
    a.body == null ? null : h("button", { class: "btn sm" + (waits ? "" : " primary"), title: "Opens the Playground with this request filled in. Nothing is sent yet", onclick: function () { runAgain(t); }, text: "Run again" }),
    moreMenu([t.agent ? agentItem(t.agent, t.text) : null, { label: "Copy as eval case", hint: "Keep this request as a case of an eval suite", run: function () { evalCase(t.id); } },
      copyItem("Copy as curl", curlOf(t), "Copied the curl command", "$EPIGRAM_KEY stands in place of a key"), copyItem("Copy ID", t.id, "Copied the request ID")])), says ? h("p", { class: "muted small", text: says }) : null);
}

// The rest that is known about it: the facts, what went in and out, every guard check, and the record itself.
function details(t) {
  var r = t.record, by = t.started_by, checks = [], raw;
  var started = by ? ["Started by", h("a", { class: "text-link", href: linkTo(by.kind, by.id) }, by.kind + " ", h("span", { class: "mono", text: by.name || by.id }))] : null;
  if (!r) return [fold("Details", facts([[{ run: "Run ID", job: "Job ID" }[t.about.kind] || "Request ID", idCell(t.id, "ID")], t.ts ? ["Started", exact(t.ts)] : null, started]))];
  t.steps.forEach(function (s) { if (s.kind === "guard") checks = checks.concat(s.hits, s.passed.map(function (c) { return Object.assign({ side: s.side }, c); })); });
  raw = JSON.stringify(r, null, 2);
  return [
    fold("Details", [facts([["Request ID", idCell(r.request_id, "request ID")], ["Time", exact(r.ts)], ["Method", r.method === "RUN" ? "Agent run" : r.method], t.route ? ["Route file", fileLink(t.route.file, t.route.line)] : null, ["Status", [String(r.status), r.error_code ? h("span", { class: "mono dim", text: r.error_code }) : null]],
      r.model ? ["Model", h("span", { class: "mono", text: r.model })] : null, r.model ? ["Tokens", fmt(r.tokens_in) + " in, " + fmt(r.tokens_out) + " out" + (r.tokens_cached ? ", " + fmt(r.tokens_cached) + " cached" : "")] : null, r.model ? ["Cost", usd(r.cost_usd)] : null,
      ["Latency", ms(r.latency_ms) + (r.ttft_ms != null ? ", first token " + ms(r.ttft_ms) : "")], r.finish_reason ? ["Finish", r.finish_reason] : null, r.key_id ? ["Key", idCell(r.key_id, "key ID", 12)] : null,
      r.guard && r.guard.policy ? ["Guard policy", idCell(r.guard.policy, "guard policy")] : null, r.trace ? ["Trace ID", idCell(r.trace.trace_id, "trace ID")] : null, started]), masked(t) ? h("p", { class: "muted small", text: masked(t) }) : null]),
    checks.length ? fold(plural(checks.length, "guard check"), guardTable(checks, [])) : null,
    r.input != null ? fold("Input and output", [messages(r.input), r.output != null && r.output !== "" ? h("div", { class: "under" }, codeBlock(text(r.output))) : null]) : null,
    fold("Full record", [h("div", { class: "raw-bar" }, copyBtn("Copy JSON", raw)), codeBlock(raw)])];
}

// ---------- one exception, with the line that raised it ----------
export function openException(fingerprint, onClose) {
  var gone = false, box = h("div", { class: "tl-page" }, loading(8));
  openDrawer("error:" + fingerprint, "Exception", null, box, function (moved) { gone = true; if (!moved) onClose(); });
  function load(occurrence) {
    api("/errors/" + encodeURIComponent(fingerprint) + (occurrence ? "?occurrence=" + encodeURIComponent(occurrence) : "")).then(function (d) { if (!gone) draw(d.error, d.agent); }).catch(function (e) { if (!gone) box.replaceChildren(errBox(e)); });
  }
  function draw(e, agent) {
    var many = (e.occurrences || []).length > 1, from = source(e, "btn primary sm");
    title(e.type); sub(pill("err", plural(e.count, "time")), when(e.last_ts));
    box.replaceChildren(h("div", { class: "story" }, h("p", { class: "lead" }, h("span", { class: "dot err" }), h("span", { text: e.message == null ? "The message is not stored" + (e.text === "off" ? ", because log_prompts is off" : e.text === "flagged" ? ", because a guard flagged the request" : "") : e.message || "It has no message" })),
      e.file ? h("p", { class: "muted" }, "Raised in " + (e.where || "the app") + ", ", fileLink(e.file, e.line)) : h("p", { class: "muted", text: "Raised in " + (e.where || "the app") })),
    h("div", { class: "tl-acts" }, from, moreMenu([agentItem(agent, e.text), copyItem("Copy message", e.type + (e.message ? ": " + e.message : ""), "Copied the message")])),
    section("Stack, newest call first", errorStack(e)),
    many ? fold(plural(e.occurrences.length, "occurrence"), h("div", { class: "box" }, table([{ label: "Time" }, { label: "Route" }, { label: "" }], e.occurrences.map(function (o) {
      return h("tr", { class: o.id === e.id ? "selected" : "" }, h("td", { title: exact(o.ts) }, when(o.ts)), h("td", { class: "mono name", title: o.route, text: o.route || "-" }), h("td", { class: "act" }, h("div", null, o.id === e.id ? null : sm(h("button", { class: "btn", text: "Show", onclick: function () { load(String(o.id)); } })), source(o, "btn sm"))));
    })))) : "");
  }
  // A link to another drawer of this page: the address changes, so the page opens it.
  function source(o, cls) {
    var kind = o.job_id ? "job" : "request", id = o.job_id || o.request_id;
    return id ? h("a", { class: cls, href: linkTo(kind, id), text: kind === "job" ? "Open the job" : "Open the request" }) : null;
  }
  load("");
}
