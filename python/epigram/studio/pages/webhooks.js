import { api, bytes, exact, fmt, h, pages, plural, Q, setQuery, when } from "../core.js";
import {
  callout, cells, codeBlock, copyBtn, empty, errBox, facts, fold, frame, head, idCell, loading, metric, openDrawer, pill,
  refreshBtn, sec, seg, skelStats, table, two
} from "../ui.js";
import { linkTo, took } from "../timeline.js";

// Webhooks: signed calls to another system when a job has ended. First how many arrived, then each delivery and why it
// failed, then the endpoints. The server sends the host of an address and the size of a body, never more of either.
var STATES = ["all", "delivered", "pending", "failed"], FIRST = 10;
var NAMES = { all: "All", delivered: "Delivered", pending: "Waiting", failed: "Failed" };
var TOML = '[webhooks.ops]\nurl = "https://<host>/epigram-jobs"\nsecret_env = "OPS_WEBHOOK_SECRET"';
function stateOf(d, long) { return d.state === "delivered" ? pill("ok", "Delivered") : d.state === "failed" ? pill("err", "Failed") : pill(d.attempts ? "warn" : "", d.attempts && long ? "Waiting for a retry" : "Waiting"); }
function nextTry(d) { var s = d.next_try - Date.now() / 1000; return s <= 1 ? "now" : "in " + (s < 100 ? fmt(Math.ceil(s)) + " s" : fmt(s / 60) + " min"); }
function tries(d) { return fmt(d.attempts) + " of " + fmt(d.tries); }
function upper(t) { return t.charAt(0).toUpperCase() + t.slice(1); }

pages.webhooks = function () {
  var gone = false, timer = null, sig = "", data = null, opened = null, all = false, state = STATES.indexOf(Q.state) > 0 ? Q.state : "all";
  head("Webhooks", "epigram calls another system when a job has ended", [refreshBtn(function () { load(); })]);
  var out = frame(null, [skelStats(), loading(6)]);
  var states = seg(STATES, state, function (s) { state = s; all = false; setQuery({ state: s === "all" ? "" : s }); load(); }, function (s) { return NAMES[s]; }, "State");
  function load() {
    clearTimeout(timer);
    var asked = state;
    return api("/webhooks" + (asked === "all" ? "" : "?state=" + asked)).then(function (d) {
      var now = JSON.stringify([asked, d]);
      if (gone || asked !== state) return;
      if (now !== sig) { sig = now; data = d; draw(); }
    }).catch(function (e) { if (!gone && !data) out.replaceChildren(errBox(e)); }).then(function () { clearTimeout(timer); if (!gone) timer = setTimeout(load, 2000); });
  }
  function draw() {
    var n = data.counts, total = n.delivered + n.pending + n.failed, held = document.activeElement && document.activeElement.getAttribute("data-id");
    var ends = data.endpoints, unset = ends.filter(function (e) { return !e.secret_set; });
    if (!ends.length && !total) {
      out.replaceChildren(h("div", { class: "teach" }, empty("No webhooks yet", "A webhook tells another system that a job has ended, so it need not ask. First stop epigram dev, set OPS_WEBHOOK_SECRET to a secret that the receiver knows too, and start it again in the same terminal. Then add this to epigram.toml and submit a job with ?webhook=ops. An app with a job does not start while the variable is missing.", copyBtn("Copy the table", TOML), "webhooks"), codeBlock(TOML)));
      return;
    }
    var rest = all ? 0 : data.deliveries.length - FIRST, kept = "in the last " + plural(data.keep_days, "day");
    var list = sec("Deliveries", all && data.deliveries.length >= data.limit ? "The newest " + fmt(data.limit) : null, states,
      table([{ label: "Job" }, { label: "State" }, { label: "Attempts", opt: 1 }, { label: "When", num: 1 }], data.deliveries.slice(0, all ? data.limit : FIRST).map(row),
        total ? empty("No delivery is " + { delivered: "delivered", pending: "waiting", failed: "failed" }[state], "Pick another state above.", null, "webhooks")
          : !data.has_jobs ? empty("No delivery yet", "epigram calls a webhook when a job ends. This command creates a first job in app/jobs/.", copyBtn("epigram generate job", "epigram generate job <name>"), "webhooks")
          : empty("No delivery yet", "Submit a job with ?webhook=" + ends[0].name + " in its address. The call goes out when the job ends.", copyBtn("epigram docs read guides/jobs-and-batch", "epigram docs read guides/jobs-and-batch"), "webhooks")));
    if (rest > 0) list.appendChild(h("button", { class: "more", text: "Show " + fmt(rest) + " more", onclick: function () { all = true; draw(); } }));
    out.replaceChildren(h("div", { class: "slot" },
      !data.sending && n.pending ? callout("err", [h("p", { text: "Nothing sends webhooks now, so " + plural(n.pending, "delivery", "deliveries") + " wait" }), h("p", { text: ends.length && data.has_jobs ? "The sender is part of the server. Restart epigram dev" : "epigram sends them only while the code has a job and epigram.toml has a webhook" })]) : null,
      unset.length ? callout("warn", h("p", null, "The secret of ", h("b", { class: "mono", text: unset.map(function (e) { return e.name; }).join(", ") }), " is not set. An app with a job does not start without it")) : null),
    cells(metric("Delivered", fmt(n.delivered), total ? "of " + fmt(total) + " " + kept : "nothing was sent yet"),
      metric("Waiting for a retry", fmt(n.retry), n.pending > n.retry ? fmt(n.pending - n.retry) + " more go out now" : n.retry ? "epigram tries again by itself" : "nothing waits"),
      metric("Failed", fmt(n.failed), n.failed ? "epigram gave up on " + (n.failed === 1 ? "it" : "them") : "nothing was given up"),
      metric("Endpoints", fmt(ends.length), !ends.length ? "none in epigram.toml" : unset.length ? fmt(unset.length) + " without a secret" : "in epigram.toml"),
      list,
      sec("Endpoints", null, null, table([{ label: "Name" }, { label: "Signing secret" }, { label: "Jobs", num: 1, opt: 1 }], ends.map(function (e) {
        return h("tr", null, h("td", { class: "name", title: e.host }, two(h("span", { class: "mono", text: e.name }), e.host || "Not an address")),
          h("td", null, pill(e.secret_set ? "ok" : "warn", e.secret_set ? "Set" : "Not set"), h("span", { class: "says mono", text: e.secret_env || "" })), h("td", { class: "num dim opt", text: fmt(e.jobs) }));
      }), empty("No endpoint in epigram.toml", "Set the variable with the secret first, then add a [webhooks.<name>] table with url and secret_env.", copyBtn("Copy an example", TOML), "webhooks")))));
    if (held) Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { if (tr.getAttribute("data-id") === held) { tr.tabIndex = 0; tr.focus({ preventScroll: true }); } });
  }
  function row(d) {
    return h("tr", { class: "click" + (opened === d.id ? " selected" : ""), "data-id": d.id, onclick: function () { show(d.id); } }, h("td", { class: "name", title: d.job }, two(h("span", { class: d.job ? "mono" : "muted", text: d.job || "Deleted" }), "To " + d.webhook)),
      h("td", { class: "clip", title: d.error ? upper(d.error.text) : null }, stateOf(d), d.error && d.state !== "delivered" ? h("span", { class: "says", text: d.error.short }) : null), h("td", { class: "dim opt", text: tries(d) }), h("td", { class: "num dim" }, when(Date.parse(d.finished_at || d.updated_at))));
  }
  function show(id) {
    opened = id; setQuery({ id: id }); mark();
    openDelivery(id, function () { opened = null; setQuery({ id: "" }); mark(); });
  }
  function mark() { Array.prototype.forEach.call(out.querySelectorAll("tr[data-id]"), function (tr) { tr.classList.toggle("selected", tr.getAttribute("data-id") === opened); }); }
  load(); if (Q.id) show(Q.id);
  return function () { gone = true; clearTimeout(timer); };
};

// What happened to a delivery, in one sentence: { tone, text, note }.
function story(d) {
  var hook = h("b", { class: "mono", text: d.webhook }), error = d.error || { text: "an unknown error stopped it" };
  if (d.state === "delivered") return { tone: "ok", text: ["Delivered to ", hook, d.attempts > 1 ? " on attempt " + fmt(d.attempts) : " on the first attempt"], note: "The receiver accepted it " + took(Date.parse(d.finished_at) - Date.parse(d.created_at)) + " after the job ended" };
  if (d.state === "failed") return { tone: "err", text: [d.configured || d.attempts ? "Not delivered to " : "Never sent to ", hook, d.attempts ? " after " + plural(d.attempts, "attempt") : "", ": " + error.text], note: error.fix };
  if (!d.sending) return { tone: "err", text: ["Nothing sends webhooks now, so the call to ", hook, " waits"], note: "epigram sends it when the app runs with a job in the code and this webhook in epigram.toml" };
  if (d.attempts) return { tone: "warn", text: ["Attempt " + tries(d) + " to reach ", hook, " did not work: " + error.text], note: error.fix };
  return { tone: "", text: ["Goes out to ", hook, " now"] };
}

// The drawer for one delivery. It reads the delivery again every 2 s until it is delivered or given up.
function openDelivery(id, onClose) {
  var gone = false, timer = null, sig = "", box = h("div", { class: "tl-page" }, loading(4));
  openDrawer("webhook:" + id, "Delivery", null, box, function (moved) { gone = true; clearTimeout(timer); if (!moved) onClose(); });
  function load() {
    api("/webhooks/" + encodeURIComponent(id)).then(function (d) {
      if (gone) return;
      var now = JSON.stringify([d, d.next_try ? nextTry(d) : ""]);
      if (now !== sig) { sig = now; draw(d); }
      if (d.state === "pending") timer = setTimeout(load, 1000);
    }).catch(function (e) { if (!gone && !sig) box.replaceChildren(errBox(e)); else if (!gone) timer = setTimeout(load, 2000); });
  }
  function draw(d) {
    var said = story(d), ended = Date.parse(d.finished_at || d.updated_at), open = (box.querySelector("details") || {}).open;
    document.getElementById("drawer-title").textContent = d.job ? "Delivery for " + d.job : "Delivery";
    document.getElementById("drawer-sub").replaceChildren(stateOf(d, true), when(ended));
    box.replaceChildren(h("div", { class: "story" }, h("p", { class: "lead" }, said.tone ? h("span", { class: "dot " + said.tone }) : null, h("span", null, said.text)), said.note ? h("p", { class: "muted", text: said.note }) : null),
      h("div", { class: "tl-acts" }, d.job ? h("a", { class: "btn sm", href: linkTo("job", d.job_id), text: "Open the job" }) : h("p", { class: "muted small", text: "Its job is deleted" })),
      facts([["Attempts", tries(d)], d.next_try ? ["Next try", nextTry(d)] : null, d.error ? [d.state === "delivered" ? "Error before" : "Last error", upper(d.error.text)] : null]),
      d.state === "failed" ? h("p", { class: "muted small under", text: "epigram does not send it again. The receiver can still ask how the job ended with GET /jobs/<job-id>" }) : "",
      h("div", { class: "folds" }, fold("Details", [facts([["Body", bytes(d.bytes) + " of JSON, signed"], ["Job ended", exact(Date.parse(d.created_at))], d.finished_at ? [d.state === "delivered" ? "Delivered" : "Given up", exact(ended)] : ["Last try", d.attempts ? exact(ended) : "-"], ["Job ID", idCell(d.job_id, "job ID")], ["Delivery ID", idCell(d.id, "delivery ID")]]),
        h("p", { class: "muted small", text: "The body has the ID, name, state and times of the job. Studio shows its size only" })], open)));
  }
  load();
}
