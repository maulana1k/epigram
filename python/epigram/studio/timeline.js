/* epigram Studio, what one request, agent run or job did, step by step, oldest first. The steps come from
   GET /requests/{id}. Prompts, answers, tool results and log lines are untrusted: always inserted as text. */
import { add, exact, fixed, fmt, h, icon, logHref, ms, plural, usd } from "./core.js";
import { codeBlock, facts, pill, statusEl, table } from "./ui.js";
import { fileLink } from "./editor.js";
import { guardCounts, guardName, guardPill, guardRules, guardSorted } from "./records.js";

export function took(v) { return v == null ? "" : v < 1000 ? ms(v) : v < 120000 ? fixed(v / 1000, 1) + " s" : fmt(v / 60000, 1) + " min"; }
export function fromCache(r) { return !!r.cache && r.cache !== "miss"; }
export function text(v) { return typeof v === "string" ? v : JSON.stringify(v, null, 2); }
export function errorHref(fingerprint) { return "#/logs?view=exceptions&error=" + encodeURIComponent(fingerprint); }
export function linkTo(kind, id) { return kind === "run" || kind === "job" ? "#/" + kind + "s?id=" + encodeURIComponent(id) : logHref(id); }
var LEVELS = { WARNING: "warn", ERROR: "err", CRITICAL: "err" };
function levelPill(level) { return pill(LEVELS[level] || "", level); }
var STATES = { queued: ["", "Queued"], running: ["", "Running"], succeeded: ["ok", "Succeeded"], failed: ["err", "Failed"], cancelled: ["", "Cancelled"], completed: ["ok", "Completed"],
  waiting_approval: ["warn", "Waiting for approval"], needs_review: ["err", "Needs review"], stopped: ["warn", "Stopped"], expired: ["", "Expired"] };
export function statePill(state) { var a = STATES[state] || ["", String(state)]; return pill(a[0], a[1]); }

var WHY = { upstream_error: "fallback, because the model before it failed", schema_retry: "asked again, because the answer did not match the schema", schema_fallback: "another model, because the answer did not match the schema", guard: "asked by a guard" };
export var MISS = { no_entry: "no stored answer for this request", expired: "the stored answer is too old", lookup_failed: "the cache could not be read", no_cache_key: "this request cannot be cached" };
export var NOT_STORED = { error: "the request failed", cut_off: "the answer was cut off", agent_run: "answers of agent runs are not cached", guard: "a guard changed or refused it", finish_reason: "the model did not finish it", no_cache_key: "this request cannot be cached" };
var CALLS = { unknown: "was cut off, and nobody knows whether it happened", rejected: "was rejected", expired: "expired before anybody decided" };

// steps: from the API. o: { self: the id the page is about, names: { id: "job send-digest" }, main: the steps that say
// nothing new when all is well wait behind a button }.
export function timeline(steps, o) {
  var hides = o.main ? quiet : function (s) { return s.kind === "span"; };
  var list = h("ol", { class: "tl" }), more = steps.filter(hides).length;
  // Of an error that each attempt raised again, only the last one is open.
  steps.forEach(function (s, i) { s.repeated = s.kind === "error" && steps.slice(i + 1).some(function (x) { return x.kind === "error" && x.fingerprint === s.fingerprint; }); });
  add(list, steps.map(function (s) { return row(s, o, hides(s)); }));
  if (!more) return list;
  var says = "Show " + plural(more, "more step"), word = h("span", { text: says });
  var b = h("button", { class: "tl-more", "aria-expanded": "false", onclick: function () { var all = list.classList.toggle("all"); b.setAttribute("aria-expanded", String(all)); word.textContent = all ? "Show the main steps only" : says; } }, icon("chevron"), word);
  b.firstChild.classList.add("chev");
  return h("div", null, list, b);
}
// What epigram does for every request, checks that passed, a cache miss, an end without a text, and log lines below a
// warning. A log line of epigram itself repeats the error beside it.
function quiet(s) {
  return s.kind === "span" || (s.kind === "out" && (s.output == null || s.output === "")) || (s.kind === "guard" && !s.hits.length) || (s.kind === "cache" && s.result === "miss") || (s.kind === "log" && (!LEVELS[s.level] || /^epigram\//.test(s.file || "")));
}
// What somebody asked, for one line: the last thing the user said, or the input of another kind of route.
function asked(input) {
  var last = Array.isArray(input) ? input.filter(function (m) { return m && m.role === "user" && typeof m.content === "string"; }).pop() : null;
  return (last ? last.content : text(input)).slice(0, 240);
}
function row(s, o, hidden) {
  var v = view(s, o), other = s.owner !== o.self && o.names && o.names[s.owner];
  var line = [h("b", { class: v.mono ? "mono" : "", text: v.title }), v.sub ? h("span", { class: "tl-sub" }, [].concat(v.sub).filter(Boolean).map(function (x) { return typeof x === "string" ? h("span", { text: x }) : x; })) : null, other ? h("span", { class: "tl-of", text: "in " + other }) : null, h("span", { class: "tl-took", text: took(s.dur_ms) })];
  return h("li", { class: "tl-step" + (v.tone ? " " + v.tone : "") + (hidden ? " inner" : "") },
    h("time", { title: s.ts == null ? null : exact(s.ts) + "." + String(Math.floor(s.ts % 1000)).padStart(3, "0"), text: s.at_ms == null ? "now" : s.at_ms < 1 ? "0 ms" : took(s.at_ms) }),
    v.body ? opens(line, v.body, v.open) : h("div", { class: "tl-line" }, line), v.under || null);
}
// The body is built when it first opens, so a long prompt costs nothing until then.
function opens(line, make, open) {
  var el = h("details", { class: "tl-open" }, h("summary", { class: "tl-line" }, icon("chevron"), line)), done = false;
  function fill() { if (done) return; done = true; el.appendChild(h("div", { class: "tl-body" }, make())); }
  el.addEventListener("toggle", function () { if (el.open) fill(); });
  if (open) { fill(); el.open = true; }
  return el;
}

function view(s, o) {
  if (s.kind === "in") return { title: s.method === "RUN" ? "The run goes on" : "Request in", sub: o.main && s.input != null ? h("span", { class: "tl-said", text: asked(s.input) }) : h("span", { class: "mono", text: (s.method === "RUN" ? "" : s.method + " ") + s.route }), body: s.input == null ? null : function () { return messages(s.input); } };
  if (s.kind === "guard") {
    var hits = guardSorted(s.hits), bad = hits.length && ({ block: "err", error: "err", would_block: "warn" }[hits[0].action] || "");
    return { title: s.side === "input" ? "Guard on the input" : "Guard on the answer", tone: bad || "", sub: hits.length ? [guardPill(hits[0].action), hits.map(function (g) { return guardName(g.check); }).filter(function (n, i, a) { return a.indexOf(n) === i; }).join(", ")] : plural(s.passed.length, "check") + " passed",
      body: function () { return guardTable(hits, s.passed.map(function (c) { return Object.assign({ side: s.side }, c); })); }, open: hits.length > 0 };
  }
  if (s.kind === "cache") {
    var hit = s.result !== "miss", kept = s.stored ? "The new answer was stored" : s.not_stored ? "The new answer was not stored: " + (NOT_STORED[s.not_stored] || "of another reason") : "";
    return { title: hit ? "Answer from the cache" : "Not in the cache", tone: hit ? "ok" : "", sub: hit ? "no model was called" + (s.saved_usd ? ", saved " + usd(s.saved_usd) : "") : [MISS[s.reason], kept].filter(Boolean).join(". ") };
  }
  if (s.kind === "model") return modelView(s, o);
  if (s.kind === "tool") {
    var failed = s.failed || (s.outcome !== "done" && s.outcome !== "ok");
    return { title: "Tool", tone: failed ? "err" : "", sub: [h("span", { class: "mono", text: s.tool }), failed ? pill("err", s.outcome === "failed" || s.failed ? "Failed" : String(s.outcome).replace(/_/g, " ")) : null],
      body: s.arguments == null && s.result == null ? null : function () { return [part("Arguments", codeBlock(pretty(s.arguments))), s.result == null ? null : part("What the model got back", codeBlock(s.result))]; } };
  }
  if (s.kind === "decision") {
    var c = CALLS[s.status], by = s.by ? (s.by === "studio" ? " in Studio" : " with key " + String(s.by).slice(0, 12)) : "";
    return { title: s.waits ? "Waits for your decision" : "Decision", tone: s.waits ? "warn" : "", sub: [h("span", { class: "mono", text: s.tool }), s.status === "waiting" ? null : c ? c + (s.waits ? "" : by) : "was approved" + by, s.waits && o.self !== s.owner ? h("a", { class: "text-link", href: linkTo("run", s.owner), text: "Decide" }) : null] };
  }
  if (s.kind === "log") return { title: s.message == null ? "Log line" : s.message, mono: s.message != null, tone: "log" + (LEVELS[s.level] ? " " + LEVELS[s.level] : ""), sub: [levelPill(s.level), h("span", { text: s.logger })],
    under: s.file ? h("div", { class: "tl-under" }, fileLink(s.file, s.line)) : null };
  if (s.kind === "error") return { title: s.type, tone: "err", sub: s.message == null && s.frames ? "the message is not stored" : s.message, open: !!s.frames && !s.repeated, body: s.frames ? function () { return [errorStack(s), h("a", { class: "text-link", href: errorHref(s.fingerprint), text: "All occurrences of this error" })]; } : null,
    under: s.frames || !s.file ? null : h("div", { class: "tl-under" }, fileLink(s.file, s.line), s.fingerprint ? h("a", { class: "text-link", href: errorHref(s.fingerprint), text: "All occurrences of this error" }) : null) };
  if (s.kind === "started") return { title: { run: "Agent run started", job: "Job started" }[s.what] || "Request started", sub: [h("a", { class: "text-link mono", href: linkTo(s.what, s.id), text: s.name || s.id }), s.state ? statePill(s.state) : null] };
  if (s.kind === "out") {
    var ended = s.status >= 400 ? "Refused" : "Answer out";
    return { title: s.cancelled ? "Cut off" : s.status >= 500 ? "Failed" : ended, tone: s.status >= 500 ? "err" : s.status >= 400 || s.cancelled ? "warn" : "ok",
      sub: [s.status ? statusEl(s.status) : null, s.error_code ? h("span", { class: "mono", text: s.error_code }) : null, s.cancelled ? "the client disconnected" : s.finish_reason && s.finish_reason !== "stop" ? "finish reason " + s.finish_reason : null],
      body: s.output == null || s.output === "" ? null : function () { return codeBlock(text(s.output)); }, open: true };
  }
  var attrs = Object.keys(s.attrs || {}).map(function (k) { return k + "=" + s.attrs[k]; }).join(" ");
  return { title: String(s.name || s.kind).replace(/^epigram\./, ""), mono: true, tone: s.status === "error" ? "err" : "", sub: attrs || null };
}

function modelView(s, o) {
  var failed = s.outcome === "error", why = WHY[s.reason];
  var sub = [h("span", { class: "mono", text: s.model }), failed ? pill("err", s.status ? "Error " + s.status : "Error") : s.outcome === "cancelled" ? pill("warn", "Cut off") : null, why || null,
    s.asked && s.asked.length ? "asked for " + s.asked.join(", ") : null, s.tokens_in != null || s.tokens_out != null ? fmt((s.tokens_in || 0) + (s.tokens_out || 0)) + " tokens" : null, s.cost_usd != null ? usd(s.cost_usd) : null];
  return { title: { predict: "Prediction", embed: "Embedding" }[s.call] || "Model call", tone: failed ? "err" : "model", sub: sub, body: s.missing || o.brief ? null : function () { return modelBody(s); }, open: failed };
}
function modelBody(s) {
  var opts = Object.keys(s.options || {}), asked = s.tool_calls || [], hidden = s.text === "off" ? "Not stored, because log_prompts is off" : s.text === "flagged" ? "Not stored, because a guard flagged this request" : null, out = s.call === "predict" ? s.output : s.answer;
  return [
    s.error ? part("Error of the provider", codeBlock([s.error.type, s.error.message].filter(Boolean).join(": "))) : null,
    s.call === "predict" ? part("Input", hidden ? h("p", { class: "muted", text: hidden }) : codeBlock(text(s.input)))
      : part("Sent to the model", (s.messages || []).length ? messages(s.messages) : h("p", { class: "muted", text: hidden || "No messages" })),
    asked.length ? part("Tools it asked for", asked.map(function (c) { return h("div", { class: "tl-ask" }, h("b", { class: "mono", text: c.tool }), c.arguments == null ? null : codeBlock(pretty(c.arguments))); })) : null,
    !hidden && out != null && out !== "" ? part("Answer", codeBlock(text(out))) : asked.length || s.error ? null
      : part("Answer", h("p", { class: "muted", text: hidden || (s.unchecked ? "Not stored: a guard had not finished checking it" : s.call === "embed" ? plural((s.output || {}).count || 0, "vector") : "Empty") })),
    s.cut ? h("p", { class: "muted small", text: "Parts of the text were cut, because it is very long" }) : null,
    facts([["Model", h("span", { class: "mono", text: [s.provider, s.provider_model].filter(Boolean).join(" / ") || s.model })], ["Attempt", fmt(s.attempt) + (s.canary ? ", canary" : "") + (WHY[s.reason] ? ", " + WHY[s.reason] : "")],
      opts.length ? ["Options", h("span", { class: "mono", text: opts.map(function (k) { return k + " = " + text(s.options[k]); }).join(", ") })] : null, s.tools && s.tools.length ? ["Tools offered", h("span", { class: "mono", text: s.tools.join(", ") })] : null,
      s.tokens_in != null || s.tokens_out != null ? ["Tokens", fmt(s.tokens_in) + " in, " + fmt(s.tokens_out) + " out" + (s.tokens_cached ? ", " + fmt(s.tokens_cached) + " from the provider's cache" : "") + (s.estimated ? " (estimated)" : "")] : null,
      s.cost_usd != null ? ["Cost", usd(s.cost_usd)] : null, ["Time", took(s.dur_ms) + (s.ttft_ms != null ? ", first token after " + took(s.ttft_ms) : "")], s.finish_reason ? ["Finish reason", h("span", { class: "mono", text: s.finish_reason })] : null])];
}
function part(title, body) { return h("section", { class: "tl-part" }, h("h4", { text: title }), body); }
function pretty(json) { try { return JSON.stringify(JSON.parse(json), null, 2); } catch (e) { return json == null ? "Not stored" : String(json); } }
// Messages as they were sent: what was said, the tools a message asks for, and the results it carries.
export function messages(input) {
  if (!Array.isArray(input) || input.some(function (m) { return !m || typeof m !== "object"; })) return codeBlock(text(input));
  return h("div", { class: "msgs" }, input.map(function (m) {
    var given = m.content == null || m.content === "" ? null : h("div", { class: "text", text: m.content === undefined ? text(m) : text(m.content) });
    var calls = (m.calls || []).map(function (c) { return h("div", { class: "text mono", text: "calls " + c.tool + " " + (c.arguments == null ? "" : c.arguments) }); });
    var results = (m.results || []).map(function (r) { return h("div", { class: "text", text: r.content == null ? "(not stored)" : r.content }); });
    return h("div", { class: "m" }, h("div", { class: "who", text: (m.role || "item") + (results.length ? ", tool result" : "") }), given, calls, results, given || calls.length || results.length ? null : h("div", { class: "muted", text: "Empty or not stored" }));
  }));
}
export function guardTable(hits, passed) {
  return h("div", { class: "box" }, table([{ label: "Check" }, { label: "Result" }, { label: "Found" }, { label: "Mode", opt: 1 }, { label: "Time", num: 1, opt: 1 }], hits.concat(passed).map(function (g) {
    var counts = guardCounts(g), rules = guardRules(g).join(", "), more = [g.check === "pii" || g.check === "hidden_text" ? "" : rules, counts, g.score ? "score " + fmt(g.score, 4) : "", g.source ? "from " + g.source : ""].filter(Boolean).join(", ");
    return h("tr", null, h("td", { title: g.version ? "Version " + g.version : null, text: guardName(g.check) }), h("td", null, guardPill(g.action)), h("td", { class: "wrap-text dim", text: more || "-" }),
      h("td", { class: "dim opt", text: g.mode || "-" }), h("td", { class: "num dim opt", text: ms(g.ms) }));
  })));
}

// ---------- errors: the failing lines of the app first, the frames of libraries folded ----------
function code(f) {
  if (!f.code || !f.code.length) return null;
  return h("pre", { class: "code-block src" }, f.code.map(function (l) { return h("span", { class: l[0] === f.line ? "at" : "" }, h("i", { text: String(l[0]) }), l[1] + "\n"); }));
}
function frame(f, first) {
  return h("div", { class: "fr" + (f.own ? "" : " lib") }, h("div", { class: "fr-head" }, fileLink(f.file, f.line), h("span", { class: "muted", text: "in " + f.function })), f.own || first ? code(f) : null);
}
function frames(e) {
  var out = [], fold = [];
  function flush() {
    if (!fold.length) return;
    var items = fold; fold = [];
    out.push(h("details", { class: "raw fr-fold" }, h("summary", null, icon("chevron"), plural(items.length, "library frame")), items.map(function (f) { return frame(f); })));
  }
  // The newest call first: the line that raised is at the top.
  (e.frames || []).slice().reverse().forEach(function (f) { if (f.own) { flush(); out.push(frame(f)); } else fold.push(f); });
  flush();
  return out;
}
var HOW = { cause: "Caused by", context: "While handling", group: "One of the errors in the group:" };
export function errorStack(e) {
  var own = (e.frames || []).some(function (f) { return f.own; });
  return h("div", { class: "stack" }, own ? null : h("p", { class: "muted", text: "No line of your app is in this stack" }), frames(e),
    (e.causes || []).map(function (c) { return h("div", { class: "cause" }, h("p", null, h("span", { class: "muted", text: (HOW[c.how] || "Before it") + " " }), h("b", { class: "mono", text: c.type }), c.message == null ? null : h("span", { class: "mono", text: ": " + c.message })), frames(c)); }));
}

// ---------- notes: what is missing in a timeline, and why ----------
export function masked(t) { return t.text === "redacted" ? 'Personal data is masked in every text here. To see text exactly as it was sent, set log_prompts = "full" under [storage] in epigram.toml' : ""; }
export function notes(t) {
  var out = [], rec = t.recorder || {}, r = t.record;
  if (t.text === "off") out.push('Prompts and answers are not stored, because log_prompts is "off" under [storage] in epigram.toml');
  else if (t.text === "flagged") out.push("A guard flagged this request, so its text is not stored");
  if (!rec.recording) out.push("The dev recorder is not running" + (rec.stopped ? " (" + rec.stopped + ")" : "") + ", so model calls, errors and log lines are missing here");
  else if (!t.recorded && r && !fromCache(r) && (r.tokens_in || r.status >= 500)) out.push("Only the request record is left. Its model calls, errors and log lines were cleared, or were never recorded");
  return out;
}
export function names(t) { var out = {}; t.started.forEach(function (s) { out[s.id] = s.kind + " " + (s.name || s.id.slice(0, 8)); }); return out; }
