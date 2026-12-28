import { add, api, DEV_KEY, fmt, h, icon, KEY_MOD, logHref, ms, pages, play, plural, usd } from "../core.js";
import {
  blank, callout, colSec, copy, copyBtn, copyMarks, empty, errBox, fieldRow, frame, head, link, pill, rowList
} from "../ui.js";
import { fileLink } from "../editor.js";
import { failure, predictForm, runCell } from "../predict.js";

// A request that another page wants to send again. It is put into the Playground and never sent by itself.
//   route      the path of an AI route
//   messages   the messages of a chat request: [{ role, content }]
//   input      the prompt of a generate route, the text or list of texts of an embed route, or the JSON of a predict route
//   options    { max_tokens, temperature }, as far as they were set
//   redacted   true when the stored text is not the text that was sent
//   requestId  the request it comes from
var given = null;
export function openInPlayground(request) {
  given = request; play.routePath = request.route; play.messages = [];
  if (/^#\/playground/.test(location.hash)) window.dispatchEvent(new HashChangeEvent("hashchange")); else location.hash = "#/playground";
}

// The state of a tool call in a stream, and of a run when its answer ends.
var STEP = { started: ["", "Running"], done: ["ok", "Done"], failed: ["err", "Failed"], waiting: ["warn", "Waiting for approval"], unknown: ["err", "Outcome unknown"], cut: ["", "Cut off"] };
var RUN = { completed: ["ok", "Completed"], waiting_approval: ["warn", "Waiting for approval"], needs_review: ["err", "Needs review"], stopped: ["warn", "Stopped"], failed: ["err", "Failed"], running: ["", "Running"] };
var REASON = { max_steps: "It reached its step limit", max_cost_usd: "It reached its cost limit" };
function label(map, state) { var a = map[state] || ["", String(state)]; return pill(a[0], a[1]); }
function names(tools) { return tools.map(function (x) { return x.name; }).join(", "); }

pages.playground = function (root) {
  var curlBtn = h("button", { class: "btn", title: "Copy this call as a curl command, with $EPIGRAM_KEY in place of the key", onclick: function () { copy(curl(), curlBtn); } }, copyMarks(), h("span", { text: "Copy as curl" }));
  var clearBtn = h("button", { class: "btn", text: "Clear", hidden: true, onclick: function () { play.messages = []; notice.replaceChildren(); renderChat(); showMeta([]); input.focus(); } });
  head("Playground", "Requests go to your app with the dev key", [clearBtn, curlBtn]);
  var aborter = null, routes = [], predict = null;
  var maxTok = h("input", { type: "number", min: "1", placeholder: "Route default" });
  var temp = h("input", { type: "number", min: "0", max: "2", step: "0.1", placeholder: "Route default" });
  var notice = h("div", { class: "play-notice" }), toolsEl = h("div");
  var chat = h("div", { class: "chat", "aria-live": "polite" }), meta = h("div", { class: "run-meta", hidden: true });
  var input = h("textarea", { rows: "2", "aria-label": "Message" }), form = h("div"), out = h("div", { class: "predict-out", "aria-live": "polite" });
  var sendBtn = h("button", { class: "send", onclick: function () { if (aborter) aborter.abort(); else send(); } }), kindEl = h("span");
  var runBtn = h("button", { class: "btn primary", text: "Run", onclick: function () { if (predict) predict.run(); } });
  var composer = h("div", { class: "composer", onclick: function (e) { if (e.target === composer || e.target.className === "composer-foot") input.focus(); } }, input, h("div", { class: "composer-foot" }, kindEl, sendBtn));
  var predictEl = h("div", { class: "predict", hidden: true }, h("div", { class: "thread" }, form, runBtn, out));
  var list = rowList("play", [], null, function (path) { notice.replaceChildren(); choose(path); if (cur().kind !== "predict") input.focus(); });
  var facts2 = h("div", { class: "fields" }), optsEl = colSec("play-options", "Options", h("div", { class: "fields" }, fieldRow("Max tokens", maxTok), fieldRow("Temperature", temp)));
  var view = frame([colSec("play-route", "Route", list.el, true), optsEl, colSec("play-model", "Setup", facts2), toolsEl], [notice, chat, predictEl, composer]);
  view.classList.add("play");
  if (!DEV_KEY) {
    view.prepend(callout("warn", [h("p", { text: "No dev key is available, so requests from the Playground will fail." }),
      h("p", { text: "In the dev profile Studio uses the key in dev-key.txt inside the data directory. That file is missing or its key was revoked, and another admin key exists. Delete the stale dev-key.txt and revoke old admin keys on the Keys page, then restart epigram dev to get a fresh one." })]));
  }
  input.addEventListener("keydown", function (e) { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) send(); });
  input.addEventListener("input", paintSend);
  function paintSend() {
    sendBtn.replaceChildren(icon(aborter ? "stop" : "up")); sendBtn.disabled = !aborter && !input.value.trim();
    sendBtn.setAttribute("aria-label", aborter ? "Stop" : "Send"); sendBtn.title = aborter ? "Stop" : "Send (" + KEY_MOD + "Enter)";
  }
  // The options of the call, as they go into the request body.
  function options(body) {
    var mt = parseInt(maxTok.value, 10), tp = parseFloat(temp.value);
    if (mt > 0) body.max_tokens = mt; if (!isNaN(tp)) body.temperature = tp;
    return body;
  }
  function curl() {
    var r = cur(), text = input.value.trim() || "Hello", body;
    if (!r) return "";
    if (r.kind === "chat") body = options({ messages: [{ role: "user", content: text }], stream: true });
    else if (r.kind === "generate") body = options({ prompt: text, stream: true });
    else if (r.kind === "embed") body = { input: text.split("\n").filter(Boolean) };
    else body = null;
    return "curl -N " + location.origin + r.path + " \\\n  -H \"Authorization: Bearer $EPIGRAM_KEY\" \\\n  -H \"Content-Type: application/json\" \\\n  -d " + (body ? "'" + JSON.stringify(body).replace(/'/g, "'\\''") + "'" : "@body.json");
  }

  function cur() { return routes.filter(function (r) { return r.path === play.routePath; })[0]; }
  function choose(path, json) {
    if (aborter) aborter.abort();
    play.routePath = path; play.messages = []; showMeta([]);
    var r = cur(), isPredict = r.kind === "predict";
    chat.hidden = composer.hidden = isPredict; predictEl.hidden = !isPredict; optsEl.hidden = isPredict || r.kind === "embed";
    predict = isPredict ? predictForm(r, runBtn, out, json) : null;
    form.replaceChildren(); out.replaceChildren(); if (predict) form.appendChild(predict.el);
    input.placeholder = r.kind === "embed" ? "One text per line" : r.kind === "generate" ? "Write a prompt" : "Write a message";
    kindEl.textContent = r.method + " " + r.path;
    function row(k, v) { return fieldRow(k, h("output", { class: "mono", title: v, text: v })); }
    facts2.replaceChildren(); add(facts2, [row("Model", r.models[0] || "None"), r.models.length > 1 ? row("Fallback", r.models.slice(1).join(", ")) : null,
      r.prompt ? fieldRow("Prompt", h("a", { class: "text-link mono", href: "#/prompts/" + encodeURIComponent(r.prompt), text: r.prompt })) : null, fieldRow("File", fileLink(r.file, r.line)),
      link("How this route is set up", "#/routes?open=" + encodeURIComponent(r.method + " " + r.path))]);
    toolsEl.replaceChildren(); if (r.tools.length) toolsEl.appendChild(colSec("play-tools", "Tools", h("div", { class: "fields" }, r.tools.map(function (x) {
      return h("div", { class: "tool-row" }, h("span", { class: "mono", title: x.name, text: x.name }), x.writes ? pill("warn", "Changes data") : null);
    }))));
    renderChat();
  }
  function renderChat() {
    clearBtn.hidden = !play.messages.length;
    if (!play.messages.length) { chat.replaceChildren(empty("Your conversation shows up here", "Replies come from " + (play.routePath || "the route") + ", through its guards, limits and budget.", null, "chat")); return; }
    var thread = h("div", { class: "thread" }, play.messages.map(msgEl), meta);
    chat.replaceChildren(thread); follow();
  }
  function follow() { chat.scrollTop = chat.scrollHeight; }
  function atEnd() { return chat.scrollHeight - chat.scrollTop - chat.clientHeight < 40; }
  // An answer is a list of parts in the order they came: text, and the steps of an agent run.
  function msgEl(m) {
    m.el = h("div", { class: "msg " + m.role + (m.failed ? " failed" : "") }); drawMsg(m);
    return m.el;
  }
  function drawMsg(m) {
    var kids = [h("div", { class: "who", text: m.role })];
    if (m.error) kids.push(failure(m.error, m.retry ? h("button", { class: "btn sm", text: "Edit and send again", onclick: function () { again(m); } }) : null));
    else if (!m.parts) kids.push(h("div", { class: "text", text: m.content }));
    else {
      m.parts.forEach(function (p) { kids.push(p.tool ? stepEl(p) : h("div", { class: "text", text: p.text })); });
      if (m.live && !(m.parts.length && !m.parts[m.parts.length - 1].tool)) kids.push(h("div", { class: "text" }));
      if (m.stopped) kids.push(h("p", { class: "muted", text: "Stopped" }));
      if (m.run) kids.push(runEl(m.run));
    }
    m.el.replaceChildren(); add(m.el, kids);
  }
  function stepEl(p) {
    return h("div", { class: "run-step" }, icon("tools"), h("span", { class: "mono", text: p.tool }), label(STEP, p.status), p.ms == null ? null : h("span", { class: "muted", text: ms(p.ms) }));
  }
  function runEl(run) {
    var to = "#/runs?id=" + encodeURIComponent(run.id);
    if (run.state === "waiting_approval") {
      var waits = run.calls.filter(function (c) { return c.status === "waiting"; }).map(function (c) { return c.tool; });
      return callout("warn", [h("p", null, h("b", { text: "The run waits for approval" })), h("p", { text: waits.join(", ") + (waits.length === 1 ? " has" : " have") + " not run yet. Look at the arguments and decide on the Agent runs page." }),
        h("p", null, link("Open the run and decide", to))]);
    }
    return h("div", { class: "run-step end" }, h("span", { text: "Agent run" }), run.state ? label(RUN, run.state) : null, REASON[run.reason] ? h("span", { class: "muted", text: REASON[run.reason] }) : null, link("Open the run", to));
  }
  // Take the failed turn out of the conversation and put its text back into the composer.
  function again(m) {
    var from = play.messages.indexOf(m.retry);
    if (from >= 0) play.messages.splice(from, play.messages.length - from);
    input.value = m.retry.content; showMeta([]); renderChat(); paintSend(); input.focus();
  }
  // The numbers of the last response, in a grid under it.
  function showMeta(items) {
    meta.replaceChildren(); meta.hidden = !items.length;
    add(meta, items.map(runCell));
    follow();
  }

  api("/routes").then(function (d) {
    routes = d.routes.filter(function (r) { return r.kind !== "plain"; });
    if (!routes.length) { head("Playground"); blank(empty("No AI routes yet", "Add a streaming chat route, then call it from here.", copyBtn("epigram generate route chat", "epigram generate route chat"), "playground")); return; }
    var want = routes.filter(function (r) { return r.path === play.routePath; })[0], kept = play.messages, r = want || routes[0], g = given;
    given = null;
    list.fill(routes.map(function (r) { return { id: r.path, label: r.path, hint: r.kind, mono: true }; }), r.path);
    choose(r.path, g && want && r.kind === "predict" ? (typeof g.input === "string" ? g.input : JSON.stringify(g.input, null, 2)) : null);
    if (g) fill(g, want);
    else if (want && kept.length) { play.messages = kept; renderChat(); }
    if (r.kind !== "predict") input.focus({ preventScroll: true });
  }).catch(function (e) { view.prepend(errBox(e)); });

  // Put a request of another page into the form. It says what sending it again does.
  function fill(g, r) {
    if (!r) { notice.replaceChildren(callout("err", h("p", { text: "This app has no AI route " + g.route + " now, so the request cannot be sent again." }))); return; }
    var o = g.options || {}, all = (g.messages || []).map(function (m) { return { role: m.role, content: typeof m.content === "string" ? m.content : JSON.stringify(m.content) }; });
    maxTok.value = o.max_tokens == null ? "" : o.max_tokens; temp.value = o.temperature == null ? "" : o.temperature;
    if (r.kind === "chat") {
      var last = all.length && all[all.length - 1].role === "user" ? all.pop() : null;
      play.messages = all; input.value = last ? last.content : typeof g.input === "string" ? g.input : "";
    } else if (r.kind !== "predict") input.value = [].concat(g.input == null ? "" : g.input).join("\n");
    renderChat(); paintSend();
    var writes = r.tools.filter(function (x) { return x.writes; }), split = r.kind === "embed" && [].concat(g.input || "").some(function (x) { return String(x).indexOf("\n") >= 0; });
    notice.replaceChildren(callout(g.redacted || r.tools.length ? "warn" : "", [
      h("p", null, h("b", { text: "Not sent yet" }), g.requestId ? [" \u00b7 from request ", h("a", { class: "text-link mono", href: logHref(g.requestId), text: g.requestId })] : null),
      h("p", { text: "Sending it calls the model again and uses tokens. The answer can differ." }),
      r.tools.length ? h("p", { text: "This route can start tools: " + names(r.tools) + "." + (writes.length ? " " + names(writes) + (writes.length === 1 ? " changes" : " change") + " data, and such a call waits for your approval." : "") }) : null,
      g.redacted ? h("p", { text: "The stored text was redacted, so this text differs from the original." }) : null,
      split ? h("p", { text: "A text with a line break is sent as several texts, because this box holds one text per line." }) : null
    ]));
  }

  function lookup(rid, route, startedAt, done) {
    var tries = 0;
    (function go() {
      api("/logs?request_id=" + encodeURIComponent(rid)).then(function (d) {
        if (d.records.length) done(d.records[0]);
        else if (++tries < 8) setTimeout(go, 250);
        else done(null);
      }).catch(function () { done(null); });
    })();
  }

  function send() {
    var r = cur(), text = input.value.trim();
    if (!r || !text || aborter || r.kind === "predict") return;
    var body, userMsg = { role: "user", content: text }, reply = { role: "assistant", content: "", parts: [], live: true }, ended = false, runId = "";
    if (r.kind === "chat") {
      var before = play.messages.filter(function (m) { return !m.failed && !m.error && m.content; });
      body = { messages: before.concat([userMsg]).map(function (m) { return { role: m.role, content: m.content }; }), stream: true };
    } else {
      body = r.kind === "generate" ? { prompt: text, stream: true } : { input: text.split("\n").filter(Boolean) };
      play.messages = [];
    }
    if (r.kind !== "embed") options(body);
    play.messages.push(userMsg, reply);
    var mine = aborter = new AbortController();
    input.value = ""; notice.replaceChildren(); paintSend(); showMeta([]); renderChat();
    var t0 = performance.now(), headers = { "Content-Type": "application/json", Authorization: "Bearer " + DEV_KEY };
    fetch(r.path, { method: "POST", headers: headers, body: JSON.stringify(body), signal: mine.signal }).then(function (res) {
      var rid = res.headers.get("x-request-id") || "", ctype = res.headers.get("content-type") || "";
      runId = res.headers.get("x-epigram-run-id") || "";
      if (!res.ok || ctype.indexOf("text/event-stream") < 0) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          var er = data.error || {}, vecs = data.embeddings;
          if (!res.ok) return fail(res.status, er.code, er.message || "The answer has no error text", rid || er.request_id);
          ended = true;
          if (vecs) say(plural(vecs.length, "embedding") + ", " + plural(vecs[0] ? vecs[0].length : 0, "dimension"));
          else say(JSON.stringify(data, null, 2));
          settle();
          showMeta([["Tokens in", fmt(data.usage && data.usage.tokens_in)], ["Request ID", rid], ["Time", ms(performance.now() - t0)]]);
        });
      }
      return readSse(res, function (ev, data) {
        if (ended) return;
        if (ev === "delta") say(data.text);
        else if (ev === "tool") step(data);
        else if (ev === "done") { ended = true; if (data.run) reply.run = data.run; settle(); finished(data, rid); }
        else if (ev === "error") fail(res.status === 200 ? 0 : res.status, data.error.code, data.error.message, data.error.request_id || rid);
      }).then(function () { if (!ended) fail(0, "", "The stream ended before the answer was complete. The server may have restarted.", rid); });
    }).catch(function (e) {
      if (e.name === "AbortError") { ended = true; reply.stopped = true; cutRun(); settle(); if (play.messages.indexOf(reply) >= 0) showMeta([["Stopped", "Cancelled from Studio"]]); }
      else if (!ended) fail(0, "", String(e.message || e), "");
    }).then(function () { if (aborter === mine) { aborter = null; paintSend(); } });

    function redraw() { if (reply.el) { var end = atEnd(); drawMsg(reply); if (end) follow(); } }
    function settle() { reply.live = false; redraw(); }
    function say(text) {
      var last = reply.parts[reply.parts.length - 1];
      reply.content += text;
      if (last && !last.tool) last.text += text; else reply.parts.push({ text: text });
      redraw();
    }
    function step(data) {
      var p = reply.parts.filter(function (x) { return x.tool && x.id === data.id; })[0], now = performance.now();
      if (!p) { p = { id: data.id, tool: data.tool, t0: now }; reply.parts.push(p); }
      else if (data.status !== "started") p.ms = now - p.t0;
      p.status = data.status; redraw();
    }
    // The run of an answer that did not finish. Its state is on the Runs page.
    function cutRun() {
      reply.parts.forEach(function (p) { if (p.status === "started") p.status = "cut"; });
      if (runId && !reply.run) reply.run = { id: runId, calls: [] };
    }
    // The failed turn stays on the page and is left out of the next request.
    function fail(status, code, message, rid) {
      var i = play.messages.indexOf(reply);
      ended = true; cutRun(); reply.live = false; userMsg.failed = reply.failed = true;
      if (i < 0) return;  // the conversation was cleared meanwhile
      if (!reply.parts.length && !reply.run) play.messages.splice(i, 1);
      play.messages.push({ role: "error", content: "", error: { status: status, code: code, message: message, rid: rid }, retry: userMsg }); renderChat();
      showMeta([]);
    }
    function finished(done, rid) {
      var items = [["Tokens in / out", fmt(done.usage.tokens_in) + " / " + fmt(done.usage.tokens_out) + (done.usage.estimated ? " (estimated)" : "")],
        ["Cached tokens", fmt(done.usage.tokens_cached)], ["Cost", usd(done.cost_usd)], ["Finish", done.finish_reason],
        ["Served by", "\u2026"], ["Request ID", done.request_id || rid]];
      showMeta(items);
      lookup(done.request_id || rid, r.path, t0, function (rec) {
        items[4][1] = rec && rec.model ? rec.model : "Not logged yet";
        if (rec && rec.ttft_ms != null) items.push(["First token", ms(rec.ttft_ms)]);
        if (rec) items.push(["Total", ms(rec.latency_ms)]);
        showMeta(items);
      });
    }
  }
  paintSend(); renderChat();
  return function () { if (aborter) aborter.abort(); };
};

function readSse(res, onEvent) {
  var reader = res.body.getReader(), dec = new TextDecoder(), buf = "";
  function block(b) {
    var ev = "message", data = [], value;
    b.split("\n").forEach(function (line) {
      if (line.indexOf("event:") === 0) ev = line.slice(6).trim();
      else if (line.indexOf("data:") === 0) data.push(line.slice(5).replace(/^ /, ""));
    });
    if (!data.length) return;
    try { value = JSON.parse(data.join("\n")); } catch (e) { return; }  // a malformed frame
    onEvent(ev, value);
  }
  return (function pump() {
    return reader.read().then(function (r) {
      if (r.done) { if (buf.trim()) block(buf); return; }
      buf += dec.decode(r.value, { stream: true }).replace(/\r\n/g, "\n");
      var i;
      while ((i = buf.indexOf("\n\n")) >= 0) { block(buf.slice(0, i)); buf = buf.slice(i + 2); }
      return pump();
    });
  })();
}
