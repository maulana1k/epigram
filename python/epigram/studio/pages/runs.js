import { add, api, dayClock, exact, fmt, h, logHref, main, pages, plural, Q, setQuery, usd, when } from "../core.js";
import {
  callout, cells, confirmDialog, copyBtn, empty, errBox, facts, frame, head, idCell, loading, openDrawer, pill,
  refreshBtn, sec, section, table, toast, two
} from "../ui.js";
import { timeline } from "../timeline.js";

// Runs: agent runs. The ones that wait for a person come first; the drawer shows a run and takes the decision.
// Arguments and answers come from a model, so they are untrusted: always inserted as text, like everything here.
var RUN_STATES = { waiting_approval: ["warn", "Waiting for approval"], needs_review: ["err", "Needs review"], running: ["", "Running"], completed: ["ok", "Completed"], stopped: ["warn", "Stopped"], failed: ["err", "Failed"], expired: ["", "Expired"] };
var RUN_REASONS = { max_steps: "It reached its step limit", max_cost_usd: "It reached its cost limit", interrupted: "The request ended before the run did", approval_expired: "Nobody decided in time",
  key_revoked: "The key that started it was revoked", route_removed: "Its route or model is no longer in the app", internal: "An error in the server; the terminal of epigram dev has the details" };
function runPill(state) { var a = RUN_STATES[state] || ["", String(state)]; return pill(a[0], a[1]); }
function runOpen(r) { return r.state === "waiting_approval" || r.state === "needs_review"; }
function callOpen(c) { return c.status === "waiting" || c.status === "unknown"; }
function timeOver(r) { return r.expires_at != null && r.expires_at * 1000 <= Date.now(); }
function timeLeft(at) {
  var m = Math.floor((at * 1000 - Date.now()) / 60000);
  return at * 1000 <= Date.now() ? "Time is over" : m < 1 ? "Under a minute" : m < 60 ? m + " min" : Math.floor(m / 60) + " h " + (m % 60) + " min";
}
// What happened to a call, in a pill and one line. A tool that failed after a person approved it may have done part of its work.
function callResult(c) {
  var decided = c.decided_at != null;
  if (c.status === "waiting") return ["warn", "Waiting for approval", "It has not run yet"];
  if (c.status === "unknown") return ["err", "Outcome unknown", null];
  if (c.status === "ready") return ["", decided ? "Approved" : "Not started", decided ? "It runs once every call of this step is decided" : null];
  if (c.status === "started") return ["", "Running", null];
  if (c.status === "done") return ["ok", "Done", null];
  if (c.status === "failed") return ["err", "Failed", c.writes ? (decided ? "The tool gave an error. It may or may not have changed something" : "It did not run: the call was not valid") : null];
  if (c.status === "expired") return ["", "Expired", "It did not run: the time to decide was over"];
  if (c.left_unknown) return ["", "Not run again", "It was cut off before. Nobody knows whether that first try happened"];
  if (c.status === "rejected") return ["", "Rejected", "It did not run"];
  return ["", String(c.status), null];
}

pages.runs = function (root) {
  var gone = false, timer = null, sig = "", data = null, opened = null;
  head("Agent runs", "A tool that changes data waits here until a person decides", [refreshBtn(function () { load(); if (opened) opened.load(); })]);
  var out = frame(null, loading(8));
  function row(r) {
    var waits = runOpen(r), t = Date.parse(r.created_at);
    return h("tr", { class: "click" + (opened && opened.id === r.run_id ? " selected" : ""), "data-id": r.run_id, onclick: function () { show(r.run_id); } },
      h("td", { class: "name", title: r.route }, two(h("span", { class: "mono", text: r.route }), r.tenant)), h("td", null, runPill(r.state)),
      waits ? h("td", { class: "mid tools opt", title: r.open_tools.join(", ") }, h("span", { class: "mono", text: r.open_tools.join(", ") || "-" })) : h("td", { class: "num dim opt", text: fmt(r.steps) }),
      waits ? h("td", { class: "dim opt3" }, r.expires_at == null ? "No limit" : h("span", { "data-until": String(r.expires_at), text: timeLeft(r.expires_at) })) : h("td", { class: "num dim opt", text: usd(r.cost_usd) }),
      h("td", { class: "num dim" + (waits ? " opt3" : "") }, when(t)));
  }
  function draw() {
    var open = data.runs.filter(runOpen), rest = data.runs.filter(function (r) { return !runOpen(r); }), START = { label: "Started", num: 1 };
    var held = main.contains(document.activeElement) && document.activeElement.getAttribute("data-id");
    if (!data.runs.length) {
      out.replaceChildren(data.tools.length
        ? empty("No agent runs yet", "A run starts when a route returns ctx.model.run. Calls of tools that change data then wait here for you.", h("a", { class: "btn", href: "#/playground", text: "Open Playground" }), "runs")
        : empty("This app has no tools", "Add a tool that a model may call, then use it in a route with ctx.model.run.", copyBtn("epigram generate tool", "epigram generate tool <name>"), "runs"));
      return;
    }
    out.replaceChildren(cells(
      open.length ? sec("Needs a decision", plural(open.length, "run") + (open.length === 1 ? " waits" : " wait") + " for a person", null,
        table([{ label: "Route" }, { label: "State" }, { label: "Tools", opt: 1 }, { label: "Time left", opt: 3 }, Object.assign({ opt: 3 }, START)], open.map(row))) : null,
      sec("Recent", open.length ? null : "Nothing waits for a decision", null,
        table([{ label: "Route" }, { label: "State" }, { label: "Steps", num: 1, opt: 1 }, { label: "Cost", num: 1, opt: 1 }, START], rest.map(row), empty("No other runs", null, null, "runs")))),
      data.runs.length >= data.limit ? h("p", { class: "note", text: "Studio lists " + fmt(data.limit) + " runs at most: those that wait for a decision, then the newest." }) : "");
    if (held) Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { if (tr.getAttribute("data-id") === held) { tr.tabIndex = 0; tr.focus({ preventScroll: true }); } });
  }
  function load() {
    clearTimeout(timer);
    return api("/runs").then(function (d) {
      var now = JSON.stringify(d);
      if (gone) return;
      if (now !== sig) { sig = now; data = d; draw(); }
    }).catch(function (e) { if (!gone && !data) out.replaceChildren(errBox(e)); }).then(function () { clearTimeout(timer); if (!gone) timer = setTimeout(load, 5000); });
  }
  function mark() { Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { tr.classList.toggle("selected", !!opened && tr.getAttribute("data-id") === opened.id); }); }
  function show(id) {
    setQuery({ id: id });
    opened = openRun(id, load, function () {
      opened = null; setQuery({ id: "" }); mark();
      // The list may have been drawn again since: the focus goes back to the row of this run.
      Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { if (tr.getAttribute("data-id") === id) tr.focus({ preventScroll: true }); });
    });
    mark();
  }
  var ticker = setInterval(function () { Array.prototype.forEach.call(document.querySelectorAll("[data-until]"), function (el) { el.textContent = timeLeft(Number(el.getAttribute("data-until"))); }); }, 5000);
  load(); if (Q.id) show(Q.id);
  return function () { gone = true; clearTimeout(timer); clearInterval(ticker); if (opened) opened.stop(); };
};

// The drawer for one run. It reads the run again every 2 s, and redraws only when something changed.
function openRun(id, onChange, onClose) {
  var gone = false, timer = null, sig = "", run = null, busy = false, key = "run:" + id, box = h("div", null, loading(6)), did = h("div"), url = "/runs/" + encodeURIComponent(id);
  openDrawer(key, "Run", null, box, function (moved) { stop(); if (!moved) onClose(); });
  function stop() { gone = true; clearTimeout(timer); }
  function take(d) {
    var now = JSON.stringify([d, timeOver(d)]);
    run = d;
    if (gone || now === sig) return;
    var inside = box.contains(document.activeElement);
    sig = now; draw(); steps(); setTimeout(steps, 1500);  // the last steps are recorded just after the state changed
    if (inside) document.getElementById("drawer-close").focus({ preventScroll: true });
  }
  function load() {
    clearTimeout(timer);
    return api(url).then(take).catch(function (e) { if (!gone && (!run || e.status === 404)) box.replaceChildren(errBox(e)); })
      .then(function () { clearTimeout(timer); if (!gone) timer = setTimeout(load, 2000); });
  }
  // What the run did, under everything a decision needs. It never holds what a user wrote or what a tool returned.
  function steps() {
    if (!gone) api(url + "/steps").then(function (d) {
      if (gone) return;
      did.replaceChildren(d.steps.length ? section("Steps", timeline(d.steps, { self: id, brief: true })) : "",
        d.request ? h("p", { class: "tl-notes" }, h("a", { class: "text-link", href: logHref(d.request.id), text: d.request.kind === "job" ? "Open the job that started this run" : "Open the request that started this run" }), h("span", { class: "muted small", text: " It has the prompts, the answers and what the tools returned, as far as they are stored" })) : "");
    }).catch(function () { did.replaceChildren(); });
  }
  function find(callId) { return run.calls.filter(function (c) { return c.id === callId; })[0] || {}; }
  // The run as it is now. Null, with a message, when the call is not in the state the person looked at. A call that
  // waited can be approved elsewhere and then be cut off: approving it here would run it a second time.
  function same(c) {
    return api(url).then(function (d) {
      take(d);
      if (gone) return null;
      if (find(c.id).status === c.status && !timeOver(d)) return d;
      changedMeanwhile(c); return null;
    });
  }
  function changedMeanwhile(c) {
    var now = find(c.id);
    toast(callOpen(now) && !timeOver(run) ? "Not saved. This call changed while you looked at it: read it again." : callOpen(now) || now.status === "expired" ? "Not saved. The time to decide is over, and the tool did not run."
      : "Not saved. This call was decided already: " + callResult(now)[1].toLowerCase() + ".", "err");
  }
  function ask(c, approve) {
    var others = run.calls.filter(function (o) { return callOpen(o) && o.id !== c.id; }).length, goes = others ? " The run goes on once the other " + plural(others, "call") + (others === 1 ? " is" : " are") + " decided." : " The run then goes on.";
    if (c.status === "unknown") return approve
      ? confirmDialog("Run " + c.tool + " a second time?", "The first try may have worked already. If it did, this does the same change twice for " + run.tenant + ". Go on only if you checked that it did not happen.", "Run it again", c.arguments)
      : confirmDialog("Leave " + c.tool + " as it is?", "The tool does not run again. If the first try worked, its change stays. If it did not, the change is still missing." + goes, "Leave it");
    return approve
      ? confirmDialog("Approve " + c.tool + "?", "The tool runs with " + (c.arguments ? "these arguments" : "arguments that are not stored") + (c.writes ? " and changes data" : "") + " for " + run.tenant + ". You cannot take this back." + (others ? goes : ""), others ? "Approve" : "Approve and run", c.arguments)
      : confirmDialog("Reject " + c.tool + "?", "The tool does not run. The model is told that a person rejected the call." + goes, "Reject");
  }
  function decide(c, approve) {
    if (busy) return;
    busy = true;
    same(c).then(function (d) { return d && ask(c, approve); })
      .then(function (yes) { return yes && same(c); })
      .then(function (d) {
        if (!d) return;
        return api(url + (approve ? "/approve" : "/reject"), { method: "POST", body: { call_id: c.id, status: c.status } }).then(function (after) {
          var waits = after.calls.some(callOpen);
          toast(!approve ? (c.status === "unknown" ? "Left as it is" : "Rejected. The tool does not run") : waits ? "Approved. It runs once the other calls are decided" : "Approved. The tool runs now");
          take(after); onChange();
        }, function (e) {
          if (e.status !== 409) throw e;
          return api(url).then(function (now) { take(now); changedMeanwhile(c); onChange(); });
        });
      })
      .catch(function (e) { toast(String(e.message || e), "err"); })
      .then(function () { busy = false; if (!gone) load(); });
  }
  function callCard(c) {
    var res = callResult(c), open = callOpen(c), unknown = c.status === "unknown", over = timeOver(run);
    var by = c.decided_at ? (c.left_unknown ? "Decided" : c.status === "rejected" ? "Rejected" : "Approved") + (c.decided_by === "studio" ? " in Studio" : " with key " + String(c.decided_by).slice(0, 12)) + ", " + dayClock(Date.parse(c.decided_at)) : null;
    return h("div", { class: "call" + (open ? " open" : "") }, h("div", { class: "call-head" }, h("b", { text: c.tool }), pill(res[0], res[1])),
      h("p", { text: "Step " + c.step + ", " + (c.writes ? "changes data" : "only reads") }),
      res[2] ? h("p", { text: res[2] }) : null, by ? h("p", { text: by }) : null,
      unknown ? callout("warn", [h("p", { text: "This call was cut off while the tool was changing data. The change may have happened already, and epigram cannot tell." }), h("p", { text: "Check the system it changes before you decide. Running it again can do the same change twice." })]) : null,
      h("h4", { text: "Arguments" }), c.arguments ? h("pre", { class: "code-block", text: c.arguments }) : h("p", { text: "No arguments are stored for this call" }),
      open && over ? h("p", { text: "The time to decide is over. The tool does not run" }) : null,
      open && !over ? h("div", { class: "call-acts" }, h("button", { class: "btn", text: unknown ? "Leave it as it is" : "Reject", onclick: function () { decide(c, false); } }),
        h("button", { class: "btn" + (unknown ? " danger" : " primary"), text: unknown ? "Run it again" : run.calls.filter(callOpen).length > 1 ? "Approve" : "Approve and run", onclick: function () { decide(c, true); } })) : null);
  }
  function draw() {
    var open = run.calls.filter(callOpen), rest = run.calls.filter(function (c) { return !callOpen(c); }), sub = document.getElementById("drawer-sub");
    document.getElementById("drawer-title").textContent = run.route;
    sub.replaceChildren(runPill(run.state), when(Date.parse(run.created_at)));
    box.replaceChildren(); add(box, [
      facts([["Tenant", run.tenant], ["Route", h("span", { class: "mono", text: run.route })], runOpen(run) ? ["Time left", run.expires_at == null ? "No limit" : h("span", { "data-until": String(run.expires_at), title: "Ends " + exact(run.expires_at * 1000), text: timeLeft(run.expires_at) })] : null,
        run.reason ? ["Reason", RUN_REASONS[run.reason] || h("span", { class: "mono", text: run.reason })] : null, ["Steps", fmt(run.steps) + " of at most " + fmt(run.max_steps)]]),
      open.length ? section("Needs a decision", h("div", { class: "calls" }, open.map(callCard))) : null,
      run.text ? section("Answer", h("pre", { class: "code-block", text: run.text })) : null,
      rest.length ? section(open.length ? "Other tool calls" : "Tool calls", h("div", { class: "calls" }, rest.map(callCard))) : null,
      run.calls.length ? null : h("p", { class: "muted", style: "margin-top:28px", text: run.state === "running" ? "No tool calls so far" : "The model called no tools" }),
      did, section("Details", facts([["Cost", usd(run.cost_usd) + (run.max_cost_usd != null ? " of at most " + usd(run.max_cost_usd) : "")], ["Model", h("span", { class: "mono", text: run.model })],
        ["Started", exact(Date.parse(run.created_at))], run.finished_at ? ["Ended", exact(Date.parse(run.finished_at))] : null, ["Run ID", idCell(run.run_id, "run ID")]]))]);
  }
  load();
  return { id: id, load: load, stop: stop };
}
