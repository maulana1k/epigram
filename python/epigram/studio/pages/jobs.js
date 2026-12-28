import { api, DEV_KEY, exact, fmt, h, pages, plural, Q, setQuery, when } from "../core.js";
import {
  callout, cells, confirmDialog, copyBtn, empty, errBox, facts, fold, frame, head, idCell, loading, metric, openDrawer,
  pill, refreshBtn, sec, seg, skelStats, sm, table, toast, two
} from "../ui.js";
import { field } from "../predict.js";
import { fileLink } from "../editor.js";
import { errorHref, linkTo, names, notes, statePill, timeline, took } from "../timeline.js";

// Jobs: background work. First whether it runs at all, then the jobs, then what the code defines.
// A payload can hold personal data, so the server sends its size and the field names of the code only.
var STATES = ["all", "queued", "running", "succeeded", "failed", "cancelled"], FIRST = 10;
function ended(j) { return j.state === "succeeded" || j.state === "failed" || j.state === "cancelled"; }
function tries(j) { return fmt(j.attempt) + (j.retries == null ? "" : " of " + fmt(Math.max(j.retries + 1, j.attempt))); }
function nextTry(j) { var s = j.next_try - Date.now() / 1000; return j.next_try == null ? "as soon as a worker is free" : s <= 0 ? "now" : "in " + took(s * 1000); }
function lasted(j) { return took(Date.parse(j.finished_at) - Date.parse(j.created_at)); }
function done(p) { return p.total ? fmt(p.done) + " of " + fmt(p.total) + " done" : p.done ? fmt(p.done) + " done" : ""; }

pages.jobs = function () {
  var gone = false, timer = null, sig = "", data = null, opened = null, all = false, state = STATES.indexOf(Q.state) > 0 ? Q.state : "all";
  head("Jobs", "", [refreshBtn(function () { load(); })]);
  var out = frame(null, [skelStats(), loading(6)]);
  var states = seg(STATES, state, function (s) { state = s; all = false; setQuery({ state: s === "all" ? "" : s }); load(); }, function (s) { return s.charAt(0).toUpperCase() + s.slice(1); }, "State");
  function load() {
    clearTimeout(timer);
    var asked = state;
    return api("/jobs" + (asked === "all" ? "" : "?state=" + asked)).then(function (d) {
      var now = JSON.stringify([asked, d]);
      if (gone || asked !== state) return;
      if (now !== sig) { sig = now; data = d; draw(); }
    }).catch(function (e) { if (!gone && !data) out.replaceChildren(errBox(e)); }).then(function () { clearTimeout(timer); if (!gone) timer = setTimeout(load, 2000); });
  }
  function draw() {
    var w = data.worker, n = data.counts, total = STATES.slice(1).reduce(function (sum, s) { return sum + n[s]; }, 0), held = document.activeElement && document.activeElement.getAttribute("data-id");
    if (!data.defined.length && !total) {
      out.replaceChildren(empty("No jobs yet", "A job is work that goes on after the request has ended, such as an import. This command creates one in app/jobs/.", copyBtn("epigram generate job", "epigram generate job <name>"), "jobs"));
      return;
    }
    var rest = all ? 0 : data.jobs.length - FIRST;
    var list = sec("Recent jobs", all && data.jobs.length >= data.limit ? "The newest " + fmt(data.limit) : null, states,
      table([{ label: "Job" }, { label: "State" }, { label: "Result", opt: 3 }, { label: "Submitted", num: 1 }], data.jobs.slice(0, all ? data.limit : FIRST).map(row),
        total ? empty("No job is " + state, "Pick another state above.", null, "jobs") : empty("No job has run yet", "Start one below, or send a request to POST /jobs/" + data.defined[0].name + ".", null, "jobs")));
    if (rest > 0) list.appendChild(h("button", { class: "more", text: "Show " + fmt(rest) + " more", onclick: function () { all = true; draw(); } }));
    out.replaceChildren(h("div", { class: "slot" },
      data.defined.length && !w.running ? callout("err", [h("p", { text: "No worker is running, so queued jobs wait" }), h("p", { text: "The worker is part of the server. Restart epigram dev" })]) : null,
      data.lost.length ? callout("warn", [h("p", null, "No code defines ", h("b", { class: "mono", text: data.lost.join(", ") }), ", so its jobs wait forever"), h("p", { text: "Bring it back in app/jobs/ under the same name, or cancel the jobs here" })]) : null),
    cells(metric("Worker", !data.defined.length ? "Not needed" : w.running ? "Running" : "Stopped", data.defined.length ? "at most " + plural(w.workers, "job") + " at a time" : "no job in the code"),
      metric("Waiting", fmt(n.queued), n.queued ? "queued, or waiting for the next try" : "nothing is queued"), metric("In progress", fmt(n.running), n.running ? "running now" : "nothing runs now"),
      metric("Failed", fmt(n.failed), total ? "of " + plural(total, "job") + " in all" : "no job has run yet"),
      list,
      sec("Defined in your code", null, null, table([{ label: "Job" }, { label: "File" }, { label: "Retries", num: 1, opt: 1 }, { label: "" }], data.defined.map(function (s) {
        return h("tr", null, h("td", { class: "name mono", title: s.name, text: s.name }), h("td", { class: "mid" }, fileLink(s.file, s.line)), h("td", { class: "num dim opt", text: fmt(s.retries) }), h("td", { class: "act" }, h("div", null, h("button", { class: "btn sm", text: "Start one", onclick: function () { start(s); } }))));
      }), empty("No job in the code", "This command adds one in app/jobs/.", copyBtn("epigram generate job", "epigram generate job <name>"), "jobs")))));
    if (held) Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { if (tr.getAttribute("data-id") === held) { tr.tabIndex = 0; tr.focus({ preventScroll: true }); } });
  }
  function row(j) {
    var says = j.error ? h("span", { title: j.error, text: j.error }) : j.state === "queued" ? (j.defined ? "Runs " + nextTry(j) : "No code defines it") : j.state === "succeeded" ? "Done after " + lasted(j) : done(j.progress) || "-";
    return h("tr", { class: "click" + (opened === j.job_id ? " selected" : ""), "data-id": j.job_id, onclick: function () { show(j.job_id); } }, h("td", { class: "name" }, two(h("span", { class: "mono", title: j.name, text: j.name }), j.attempt ? "Attempt " + tries(j) : "Not tried yet")), h("td", null, statePill(j.state)),
      h("td", { class: "clip dim opt3" }, says), h("td", { class: "num dim" }, when(Date.parse(j.created_at))));
  }
  function show(id) {
    opened = id; setQuery({ id: id }); mark();
    openJob(id, load, show, function () { opened = null; setQuery({ id: "" }); mark(); });
  }
  function mark() { Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { tr.classList.toggle("selected", tr.getAttribute("data-id") === opened); }); }
  // A job by hand goes through the app's own route, as a client would send it, with the dev key.
  function start(s) {
    var form = field(s.schema, s.schema, "", true), says = h("div"), go = h("button", { class: "btn primary", text: "Start job", onclick: function () {
      form.get().then(function (body) {
        return confirmDialog("Start " + s.name + "?", "This runs the real job with this payload. It can change data and cost money, as in your app.", "Start").then(function (yes) {
          if (!yes) return;
          go.disabled = true;
          return fetch("/jobs/" + encodeURIComponent(s.name), { method: "POST", headers: { Authorization: "Bearer " + DEV_KEY, "Content-Type": "application/json" }, body: JSON.stringify(body) }).then(function (res) {
            return res.json().then(function (d) { if (!res.ok) throw new Error(d.error ? d.error.message : "The app answered " + res.status); toast("Job started"); load(); show(d.job_id); });
          });
        });
      }).catch(function (e) { says.replaceChildren(errBox(e)); }).then(function () { go.disabled = false; });
    } });
    form.el.classList.add("root-field");
    openDrawer("start:" + s.name, "Start " + s.name, null, [h("p", { class: "tl-notes" }, fileLink(s.file, s.line)), h("div", { class: "predict-form" }, form.el, h("div", null, go), says)], null);
  }
  load(); if (Q.id) show(Q.id);
  return function () { gone = true; clearTimeout(timer); };
};

// What happened to a job, in one sentence: { tone, text, note }.
function story(j) {
  var cut = (j.error || "").indexOf(": "), type = cut > 0 ? j.error.slice(0, cut) : j.error, raised = j.error ? [h("b", { text: type }), cut > 0 ? j.error.slice(cut) : ""] : null, n = plural(j.attempt, "attempt");
  var where = j.at ? [j.at.file ? "Raised in " : null, j.at.file ? fileLink(j.at.file, j.at.line) : null, j.at.fingerprint ? h("a", { class: "text-link", href: errorHref(j.at.fingerprint), text: "All occurrences" }) : null] : null;
  if (j.state === "failed") return { tone: "err", text: raised ? ["Failed after " + n + " with "].concat(raised) : "Failed after " + n, note: where };
  if (j.state === "succeeded") return { tone: "ok", text: "Done " + lasted(j) + " after it was submitted" + (j.attempt > 1 ? ", on attempt " + fmt(j.attempt) : "") };
  if (j.state === "cancelled") return { tone: "", text: "Cancelled " + (j.attempt ? "during attempt " + fmt(j.attempt) : "before it ran"), note: done(j.progress) || null };
  if (!j.defined) return { tone: "warn", text: "No code defines " + j.name + ", so nothing runs it", note: "Bring it back in app/jobs/ under the same name, or cancel it" };
  if (!j.worker.running) return { tone: "err", text: "No worker is running, so it waits", note: "Restart epigram dev" };
  if (j.state === "running") return { tone: "", text: "Runs now" + (j.attempt > 1 ? ", attempt " + tries(j) : ""), note: done(j.progress) || null };
  if (raised) return { tone: "warn", text: ["Attempt " + tries(j) + " failed with "].concat(raised), note: [h("span", { text: "Runs again " + nextTry(j) + "." })].concat(where || []) };
  return { tone: "", text: "Waits, and runs " + nextTry(j) };
}

// The drawer for one job. It reads the job again every 2 s until it ended.
function openJob(id, onChange, onOther, onClose) {
  var gone = false, timer = null, sig = "", last = false, box = h("div", { class: "tl-page" }, loading(6)), url = "/jobs/" + encodeURIComponent(id);
  openDrawer("job:" + id, "Job", null, box, function (moved) { gone = true; clearTimeout(timer); if (!moved) onClose(); });
  function load() {
    clearTimeout(timer);
    return Promise.all([api(url), api("/requests/" + encodeURIComponent(id)).catch(function () { return null; })]).then(function (d) {
      var now = JSON.stringify([d[0], d[1] && d[1].steps]);
      if (gone) return;
      if (now !== sig) { sig = now; draw(d[0], d[1]); }
      if (!ended(d[0]) || (d[0].webhook_delivery || {}).state === "pending") timer = setTimeout(load, 2000);
      else if (!last) { last = true; timer = setTimeout(load, 1500); }  // its last steps are recorded just after it ended
    }).catch(function (e) { if (!gone && !sig) box.replaceChildren(errBox(e)); });
  }
  function act(title, text, label, path, then) {
    confirmDialog(title, text, label).then(function (yes) { return yes && api(url + path, { method: "POST" }).then(function (d) { onChange(); then(d); }); }).catch(function (e) { toast(String(e.message || e), "err"); });
  }
  function again(j) {
    act("Run " + j.name + " again?", "This starts a new job with the same payload. Whatever the first one did already, such as sending a mail or changing data, can happen a second time.", "Run again", "/again", function (d) { toast("A new job started"); onOther(d.job_id); });
  }
  function cancel(j) {
    act("Cancel " + j.name + "?", j.state === "running" ? "The job stops at its next chunk. What it did so far is not undone." : "The job does not run.", "Cancel job", "/cancel", function () { toast("Job cancelled"); load(); });
  }
  function draw(j, t) {
    var hook = j.webhook_delivery, pay = j.payload, body = document.getElementById("drawer-body"), at = body.scrollTop, said = story(j), by = t && t.started_by;
    var open = Array.prototype.map.call(box.querySelectorAll("details"), function (d) { return d.open; }), all = !!box.querySelector(".tl.all");
    var why = !ended(j) ? null : !j.defined ? "It cannot run again, because no code defines " + j.name : j.key_revoked ? "It cannot run again, because the key that submitted it is revoked" : null;
    var fields = pay.items != null ? "a list of " + fmt(pay.items) : pay.fields.join(", ") + (pay.other_fields ? (pay.fields.length ? " and " : "") + plural(pay.other_fields, "field") + " that the payload type does not name" : "");
    document.getElementById("drawer-title").textContent = j.name;
    document.getElementById("drawer-sub").replaceChildren(statePill(j.state), when(Date.parse(j.created_at)));
    box.replaceChildren(h("div", { class: "story" }, h("p", { class: "lead" }, said.tone ? h("span", { class: "dot " + said.tone }) : null, h("span", null, said.text)), said.note ? h("p", { class: "muted job-at" }, said.note) : null),
      h("div", { class: "tl-acts" }, ended(j) ? (why ? null : h("button", { class: "btn primary sm", text: "Run again", onclick: function () { again(j); } })) : h("button", { class: "btn sm", text: "Cancel job", onclick: function () { cancel(j); } }),
        by ? h("a", { class: "btn sm", href: linkTo(by.kind, by.id), text: "Open the " + by.kind }) : null, sm(copyBtn("Copy ID", j.job_id))),
      why ? h("p", { class: "muted small", text: why }) : "",
      j.webhook ? facts([["Webhook", [j.delivery_id ? h("a", { class: "text-link mono", href: "#/webhooks?id=" + encodeURIComponent(j.delivery_id), text: j.webhook }) : h("span", { class: "mono", text: j.webhook }), hook ? pill({ delivered: "ok", failed: "err" }[hook.state] || "", hook.state.charAt(0).toUpperCase() + hook.state.slice(1)) : h("span", { class: "muted", text: "called when the job ends" }), hook ? h("span", { class: "dim", text: plural(hook.attempts, "attempt") + (hook.last_error ? ", last error " + hook.last_error : "") }) : null]]]) : "",
      h("div", { class: "tl-notes" }, t ? notes(t).map(function (n) { return h("p", { class: "muted small", text: n }); }) : null),
      t && t.steps.length ? timeline(t.steps, { self: id, names: names(t), main: true }) : "",
      h("div", { class: "folds" }, fold("Details", [facts([["Attempt", tries(j)], ["Payload", [fmt(pay.bytes) + " bytes", fields ? h("span", { class: "mono dim", text: fields }) : null]], j.recoveries ? ["Restarts", plural(j.recoveries, "time") + " after the server stopped"] : null, ["Tenant", j.tenant],
        ["Submitted", exact(Date.parse(j.created_at))], j.finished_at ? ["Ended", exact(Date.parse(j.finished_at))] : null, ["Job ID", idCell(j.job_id, "job ID")]]),
      h("p", { class: "muted small", text: "The values of the payload are never shown, because they can hold personal data" })])));
    // A redraw of a job that is still busy keeps what the reader opened, and the place.
    if (all && box.querySelector(".tl-more")) box.querySelector(".tl-more").click();
    var now = box.querySelectorAll("details");
    if (open.length === now.length) Array.prototype.forEach.call(now, function (d, i) { d.open = open[i]; });
    body.scrollTop = at;
  }
  load();
}
