import { api, fmt, h, ms, pages, pct, searchItems, signed } from "../core.js";
import {
  blank, callout, copyBtn, docsBtn, empty, errBox, frame, head, itemHead, loading, master, pill, refreshBtn, sm,
  strip, tabCount, table
} from "../ui.js";
import { modelViews } from "./models.js";

// Canary: each model with a canary beside the comparison of the two versions.
var canaryPicked = "";
pages.canary = function (root) {
  var gone = false, pairs = null;
  head("Models", "A canary sends a share of tenants to a new model. Compare it here before you promote it", [refreshBtn(load)], modelViews("canary"));
  frame(null, loading(6));
  var view = master("Search canaries", function (id) { canaryPicked = id; draw(); });
  function draw() {
    if (!pairs.length) {
      blank(empty("No canaries yet", "Set canary and canary_weight on a model in epigram.toml.", docsBtn("epigram docs read guides/models-and-fallback"), "canary"));
      return;
    }
    if (!pairs.some(function (p) { return p.model === canaryPicked; })) canaryPicked = pairs[0].model;
    tabCount(pairs.length);
    view.set(pairs.map(function (p) { return { id: p.model, title: p.model, find: p.canary, sub: pct(p.canary_weight, 0) + " of tenants to " + p.canary }; }), canaryPicked);
    var p = pairs.filter(function (x) { return x.model === canaryPicked; })[0], m = p.versions[0], c = p.versions[1], total = m.requests + c.requests;
    view.main.replaceChildren(itemHead(p.model + " \u2192 " + p.canary, null, p.canary_seed ? "canary_seed " + p.canary_seed : "The current model and its canary", sm(copyBtn("epigram canary status", "epigram canary status"))),
      strip([["Weight", pct(p.canary_weight, 0), "Each tenant (or key without a tenant) always gets the same version, so the share of requests can differ from the weight."], ["Share", total ? pct(c.share) : "-", fmt(c.requests) + " of " + fmt(total) + " requests went to the canary."],
        ["Error rate", c.requests ? pct(c.error_rate) : "-", "Of the canary: status 500 and above, or schema_failed."], ["p95", ms(c.p95_ms), "Of the canary."], ["Mean score", c.feedback_mean == null ? "-" : signed(c.feedback_mean, 2), "Feedback on the canary's answers, from -1 to 1."]]),
      table([{ label: "Version" }, { label: "Role", opt: 1 }, { label: "Requests", num: 1 }, { label: "Error rate", num: 1 }, { label: "p95", num: 1 }, { label: "Mean score", num: 1 }], p.versions.map(function (v) {
        return h("tr", null, h("td", { class: "mono", text: v.model }), h("td", { class: "opt" }, pill("", v.canary ? "Canary" : "Current")), h("td", { class: "num", text: fmt(v.requests) }),
          h("td", { class: "num", text: pct(v.error_rate) }), h("td", { class: "num", text: ms(v.p95_ms) }), h("td", { class: "num", text: v.feedback_mean == null ? "-" : signed(v.feedback_mean, 2) }));
      })), callout("", [h("p", { text: "Ready to decide?" }), h("p", { text: "To promote " + p.canary + " or roll it back, change canary and canary_weight on [models." + p.model + "] in epigram.toml." })]));
  }
  function load() {
    api("/canary").then(function (d) { if (!gone) { pairs = d.canaries; draw(); } }).catch(function (e) { frame(null, errBox(e)); });
  }
  load();
  return function () { gone = true; };
};
searchItems.push({ group: "Pages", label: "Canary", icon: "canary", href: "#/canary" });
