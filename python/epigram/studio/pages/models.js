import { add, api, bytes, compact, fixed, fmt, h, ms, pages, plural, Q, setQuery, usd } from "../core.js";
import {
  blank, callout, codeBlock, confirmDialog, detailTabs, docsBtn, empty, errBox, facts, frame, head, itemHead, loading,
  master, pill, strip, tabCount
} from "../ui.js";
import { fileLink } from "../editor.js";

export function modelViews(on) { return [["#/models", "Models", on === "models"], ["#/canary", "Canary", on === "canary"]]; }

var RANGES = "It is estimated from ranges of time, so it is an upper limit.";
// A percentile from the histogram is the upper end of a range. Without one, the call took longer than the last range.
function under(v, count) { return !count ? "-" : v == null ? "over 60 s" : "under " + (v < 1000 ? fmt(v) + " ms" : fmt(v / 1000, 1) + " s"); }
// One short call to the model, on its own: no route, no guard, no key of a tenant, and nothing in Usage.
function testForm(m) {
  if (!m.test) return h("p", { class: "muted", text: "This model has typed inputs. Test it in the Playground, on the route that uses it." });
  var embed = m.test === "embed", out = h("div", { class: "under" });
  var fields = (embed ? ["First text", "Second text"] : ["Prompt"]).map(function (name, i) {
    return h("textarea", { rows: embed ? "2" : "3", "aria-label": name, placeholder: name, maxlength: "2000" }, embed ? ["How do I reset my password?", "I cannot sign in to my account"][i] : "Say hello in one short sentence.");
  });
  var btn = h("button", { class: "btn primary", text: embed ? "Compare the texts" : "Send", onclick: go });
  function go() {
    var texts = fields.map(function (f) { return f.value.trim(); }), blankOne = texts.indexOf("");
    if (blankOne >= 0) { fields[blankOne].focus(); return; }
    (m.paid ? confirmDialog("Call " + m.name + "?", "A hosted model can answer this, and its provider bills the call. It does not count against a budget.", "Send") : Promise.resolve(true)).then(function (yes) { if (yes) send(texts); });
  }
  function send(texts) {
    btn.disabled = true; out.replaceChildren(loading(2));
    api("/models/" + encodeURIComponent(m.name) + "/test", { method: "POST", body: { texts: texts, paid: m.paid } }).then(function (d) {
      out.replaceChildren(embed ? h("p", null, "Similarity ", h("b", { text: d.similarity == null ? "-" : fixed(d.similarity, 3) }), h("span", { class: "muted", text: ", where 1 is the same meaning. " + fmt(d.dimensions) + " dimensions" })) : codeBlock(d.text || "(an empty answer)"),
        h("p", { class: "muted under", text: [d.served_by !== m.name ? "Answered by the fallback " + d.served_by : null, ms(d.ms), (d.estimated ? "about " : "") + fmt(d.tokens_in) + " tokens in, " + fmt(d.tokens_out) + " out", usd(d.cost_usd), d.finish_reason === "length" ? "cut at the token limit of a test" : null].filter(Boolean).join(" \u00b7 ") }));
    }).catch(function (e) { out.replaceChildren(errBox(e)); }).then(function () { btn.disabled = false; });
  }
  return h("div", { class: "tester" }, fields, h("div", { class: "toolbar" }, btn, h("span", { class: "muted", text: m.paid ? "Costs money: this model is hosted" : "Free: this model runs on your machine" })), out);
}

// Models: a list beside the picked model: its numbers, then traffic, a small test, settings and, for local models, the
// engine. Polls every 2 s and redraws only what changed. The test keeps what you typed while the numbers move.
var perfPrev = {}, modelTab = "traffic", tests = {};
pages.models = function (root) {
  head("Models", "The numbers count from the start of the app", [], modelViews("models"));
  var timer = null, gone = false, counted = false, cfg = null, perf = {}, rps = {}, picked = Q.model || "", sig = "", bodySig = "";
  frame(null, loading(6));
  var top = h("div"), tabsBox = h("div"), bodyBox = h("div", { class: "pad" });
  var view = master("Search models", function (id) { picked = id; setQuery({ model: id }); detail(); });
  view.main.append(top, tabsBox, bodyBox);
  function provider(m) { return m.provider + (m.model ? " / " + m.model : ""); }
  function state(m) { return m.loaded ? ["ok", "Loaded"] : ["err", "Not loaded"]; }
  function price(m) {
    if (m.price_in_per_mtok != null) return usd(m.price_in_per_mtok) + " in, " + usd(m.price_out_per_mtok) + " out, per 1M tokens";
    if (m.price_per_call != null) return usd(m.price_per_call) + " per call";
    return m.price_per_unit != null ? usd(m.price_per_unit) + " per " + (m.unit || "unit") : "None";
  }
  function key(m) {
    if (!m.key) return "Needs none";
    if (m.key.source === "tenant") return h("span", null, "The key each tenant brought, see ", h("a", { class: "link", href: "#/byok", text: "Keys" }));
    if (!m.key.env) return h("span", { class: "muted", text: "No api_key_env under [providers." + m.provider + "]" });
    return [h("span", { class: "mono", text: m.key.env }), pill(m.key.set ? "ok" : "warn", m.key.set ? "Set" : "Not set"), m.key.source === "tenant_or_env" ? "or the tenant's own key" : null];
  }
  function detail() {
    var m = cfg.filter(function (x) { return x.name === picked; })[0], p = perf[m.name] || {}, l = p.latency || {}, loc = m.local, st = loc && loc.stats, eng = p.stats || {};
    var now = JSON.stringify([m, p, rps[m.name], modelTab]);
    if (now === sig) return;
    sig = now;
    var seen = st ? st.prefix_hits + st.prefix_misses : 0, hasEngine = !!loc || eng.runs != null;
    var tab = modelTab === "engine" && !hasEngine ? "traffic" : modelTab;
    var body = {
      test: function () { return tests[m.name] || (tests[m.name] = testForm(m)); },
      traffic: function () {
        return facts([["Calls per second", rps[m.name] == null ? "-" : fmt(rps[m.name], 2)], ["Mean latency", ms(l.mean_ms)], p.queue ? ["Queue p50", under(p.queue.p50_ms, p.queue.count)] : null, p.batch && p.batch.mean != null ? ["Mean batch", fmt(p.batch.mean, 1)] : null,
          p.outcomes ? ["Outcomes", Object.keys(p.outcomes).map(function (k) { return k + " " + fmt(p.outcomes[k]); }).join(", ") || "-"] : null]);
      },
      settings: function () {
        return facts([["Provider", provider(m)], ["Key", key(m)], ["Fallback order", m.fallback.length ? h("span", { class: "mono", text: [m.name].concat(m.fallback).join(" \u2192 ") }) : "None"], ["Price", price(m)],
          m.canary ? ["Canary", h("a", { class: "link mono", href: "#/canary", text: m.canary + ", " + fmt(100 * m.canary_weight, 1) + "% of tenants" })] : null,
          m.file ? ["File", fileLink(m.file.path)] : null, m.file ? ["File size", m.file.bytes == null ? h("span", { class: "err-text", text: "The file is missing" }) : bytes(m.file.bytes)] : null, loc ? ["Context size", fmt(loc.n_ctx) + " tokens"] : null]);
      },
      engine: function () {
        return facts([loc && loc.info ? ["Engine model", loc.info.name] : null, loc ? ["Context size", fmt(loc.n_ctx) + " tokens" + (loc.info && loc.info.n_ctx_train ? ", trained for " + fmt(loc.info.n_ctx_train) : "")] : null, loc ? ["Requests at once", fmt(loc.max_seqs) + " at most"] : null,
          st ? ["Active, queued", fmt(st.active) + ", " + fmt(st.queued)] : null, st ? ["Speed", fmt(st.decode_tok_s_ewma, 1) + " tokens/s"] : null, st ? ["Tokens generated", fmt(st.tokens_generated)] : null,
          st ? ["Prefix cache", !loc.prefix_cache ? "Off" : fmt(st.prefix_hits) + " hits, " + fmt(st.prefix_misses) + " misses" + (seen ? " (" + fmt(100 * st.prefix_hits / seen) + "%)" : "") + ", " + fmt(st.prefix_tokens_reused) + " tokens reused"] : null,
          eng.runs != null ? ["Engine runs", fmt(eng.runs) + " runs, " + fmt(eng.items) + " items, queued " + fmt(eng.queued)] : null]);
      }
    };
    top.replaceChildren(itemHead(m.name, pill.apply(null, state(m)), provider(m) + (m.fallback.length ? ", falls back to " + m.fallback.join(", ") : "")));
    add(top, [m.error ? callout("err", [h("p", { text: m.error }), h("p", { text: "Fix the model's settings in epigram.toml; epigram dev reloads it." })]) : null,
      strip([["Calls", fmt(l.count || 0)], ["p50", under(l.p50_ms, l.count), "Half of the calls were at least this fast. " + RANGES], ["p95", under(l.p95_ms, l.count), "95% of the calls were at least this fast. " + RANGES], ["First token", under(p.ttft && p.ttft.p50_ms, p.ttft && p.ttft.count), "Median time to the first token. " + RANGES], ["Tokens in", compact(p.tokens_in || 0)], ["Tokens out", compact(p.tokens_out || 0)]])]);
    var tabSig = m.name + "|" + tab + "|" + hasEngine;
    if (tabSig !== bodySig) {
      bodySig = tabSig;
      tabsBox.replaceChildren(detailTabs([["traffic", "Traffic"], ["test", "Test"], ["settings", "Settings"]].concat(hasEngine ? [["engine", "Engine"]] : []), tab, function (v) { modelTab = v; detail(); }));
    } else if (tab === "test") return;
    bodyBox.replaceChildren(body[tab]());
  }
  function draw() {
    if (!cfg.length) {
      blank(empty("No models yet", "Add a [models.<name>] table to epigram.toml.", docsBtn("epigram docs read guides/models-and-fallback"), "models"));
      return;
    }
    if (!cfg.some(function (m) { return m.name === picked; })) picked = cfg[0].name;
    if (!counted) { counted = true; tabCount(cfg.length); }
    view.set(cfg.map(function (m) {
      var l = (perf[m.name] || {}).latency || {};
      return { id: m.name, title: m.name, find: provider(m), sub: provider(m) + " \u00b7 " + plural(l.count || 0, "call") + (l.count ? " \u00b7 p95 " + under(l.p95_ms, l.count) : ""), pill: m.loaded ? null : state(m) };
    }), picked);
    detail();
  }
  function poll() {
    Promise.all([api("/models"), api("/perf").catch(function () { return { models: [] }; })]).then(function (res) {
      if (gone) return;
      var now = performance.now();
      cfg = res[0].models; perf = {};
      res[1].models.forEach(function (p) {
        perf[p.model] = p;
        var count = (p.latency && p.latency.count) || 0, prev = perfPrev[p.model];
        rps[p.model] = prev && now > prev.t ? Math.max(0, (count - prev.count) / ((now - prev.t) / 1000)) : null;
        perfPrev[p.model] = { t: now, count: count };
      });
      draw();
    }).catch(function (e) { if (!cfg) frame(null, errBox(e)); })
      .then(function () { if (!gone) timer = setTimeout(poll, 2000); });
  }
  poll();
  return function () { gone = true; clearTimeout(timer); };
};
