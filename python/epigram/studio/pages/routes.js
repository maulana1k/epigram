import { add, api, bytes, DEV_KEY, fmt, h, logHref, ms, pages, plural, Q, setQuery, tryRoute } from "../core.js";
import {
  callout, closeDrawer, codeBlock, copyBtn, copyIcon, empty, errBox, facts, filters, frame, head, link, loading, openDrawer, pill,
  refreshBtn, searchBox, section, table, two
} from "../ui.js";
import { fileLink } from "../editor.js";

// Routes: what the app serves. A row opens how that route is set up, so a developer sees whether it is as intended.
function routeKey(r) { return r.method + " " + r.path; }
function seconds(n) { return n >= 3600 ? fmt(n / 3600, 1) + " h" : n >= 60 ? fmt(n / 60, 1) + " min" : fmt(n, 1) + " s"; }

pages.routes = function () {
  head("Routes", "", [refreshBtn(load)]);
  var count = h("span"), search = searchBox("Search routes"), box = h("div", null, loading()), bar = filters(search.el, count), all = [], openKey = Q.open || "", gone = false;
  frame(null, [bar, box]).classList.add("page-table"); box.className = "page-table";
  function flags(r) {
    return [r.unsafe.length ? pill("err", plural(r.unsafe.length, "check") + " off") : null, r.tools.length ? pill("", plural(r.tools.length, "tool")) : null, r.cache ? pill("", "Cached") : null];
  }
  function row(r) {
    var ai = r.kind !== "plain";
    return h("tr", { class: "click" + (routeKey(r) === openKey ? " selected" : ""), tabindex: "0", onclick: function (e) { if (!e.target.closest("button, a")) show(r); } },
      h("td", { class: "name" }, two(h("span", { class: "mono", title: r.path, text: r.path }), r.method)), h("td", null, pill("", r.kind)),
      h("td", { class: "dim opt mid", title: r.models.join(" \u2192 ") || null }, h("span", { class: "mono", text: r.models.join(" \u2192 ") || "-" })), h("td", { class: "opt" }, h("div", { class: "pills" }, flags(r))),
      h("td", { class: "muted opt2" }, fileLink(r.file, r.line)),
      h("td", { class: "act" }, h("div", null, ai ? h("button", { class: "btn sm", onclick: function () { tryRoute(r.path); } }, "Try it") : null, copyIcon(r.path, "path"))));
  }
  function draw() {
    var q = search.input.value.trim().toLowerCase();
    var hits = all.filter(function (r) { return !q || (routeKey(r) + " " + r.kind + " " + r.models.join(" ") + " " + r.file + " " + (r.prompt || "") + " " + r.tools.map(function (x) { return x.name; }).join(" ")).toLowerCase().indexOf(q) >= 0; });
    hits.sort(function (a, b) { return (a.kind === "plain") - (b.kind === "plain"); });
    count.textContent = plural(hits.length, "route"); bar.hidden = !all.length;
    box.replaceChildren(table([{ label: "Path" }, { label: "Kind" }, { label: "Models", opt: 1 }, { label: "Setup", opt: 1 }, { label: "File", opt: 2 }, { label: "" }], hits.map(row),
      all.length ? empty("No route matches", "Try a path, a kind such as chat, a model, a prompt or a tool.", null, "search")
        : empty("No routes yet", "Add a streaming chat route and it shows up here.", copyBtn("epigram generate route chat", "epigram generate route chat"), "routes")));
  }
  function closed(moved) { if (moved) return; openKey = ""; setQuery({ open: "" }); draw(); }
  function show(r) {
    var key = routeKey(r), body = h("div", null, loading(8));
    openKey = key; setQuery({ open: key }); draw();
    openDrawer("route:" + key, r.path, [pill("", r.kind), h("span", { text: r.method })], body, closed);
    api("/routes/detail?method=" + encodeURIComponent(r.method) + "&path=" + encodeURIComponent(r.path)).then(function (d) {
      if (!gone && openKey === key) { body.replaceChildren(); add(body, detail(d)); }
    }).catch(function (e) { body.replaceChildren(errBox(e)); });
  }
  function load() {
    api("/routes").then(function (d) {
      if (gone) return;
      var want = openKey && !document.querySelector(".drawer.open");
      all = d.routes; draw();
      if (!want) return;
      var r = all.filter(function (x) { return routeKey(x) === openKey; })[0];
      if (r) show(r); else closed();
    }).catch(function (e) { if (!gone) box.replaceChildren(errBox(e)); });
  }
  search.input.addEventListener("input", draw);
  load();
  return function () { gone = true; closeDrawer(true); };
};

function list(items) { return items.length ? h("ul", { class: "plain-list" }, items.map(function (x) { return h("li", null, x); })) : null; }
function detail(d) {
  var ai = d.kind !== "plain", text = d.kind === "chat" || d.kind === "generate", l = d.limits, answer = h("div");
  var tools = d.tools.map(function (x) { return h("div", { class: "tool-row" }, h("span", { class: "mono", text: x.name }), x.writes ? pill("warn", "Changes data") : null); });
  return [
    h("div", { class: "toolbar" }, ai ? h("button", { class: "btn primary sm", text: "Try it", onclick: function () { tryRoute(d.path); } }) : null,
      !ai && d.method === "GET" && d.path.indexOf("{") < 0 ? h("button", { class: "btn primary sm", text: "Send a GET request", onclick: function () { plainGet(d, answer); } }) : null,
      ai ? null : copyBtnSmall("Copy as curl", curl(d)), link("Its requests", "#/logs?route=" + encodeURIComponent(d.path))),
    answer,
    d.notes.length ? callout("warn", d.notes.map(function (n) { return h("p", { text: (n.code ? n.code + ": " : "") + n.text }); })) : null,
    section("Setup", facts([
      ["File", fileLink(d.file, d.line)], ["Function", h("span", { class: "mono", text: d.handler })],
      ai ? ["Models", list(d.models.map(function (m, i) { return [h("a", { class: "text-link mono", href: "#/models", text: m.name }), h("span", { class: "muted", text: " " + m.provider + (i ? ", fallback" : "") + (m.provider === "local" ? (m.loaded ? ", loaded" : ", loads on first use") : "") }), m.error ? h("span", { class: "err-text", text: " " + m.error }) : null]; })) || "None"] : null,
      text ? ["Prompt", d.prompt ? h("a", { class: "text-link mono", href: "#/prompts/" + encodeURIComponent(d.prompt), text: d.prompt }) : "Not set on the route"] : null,
      text ? ["Tools", tools.length ? h("div", { class: "tool-rows" }, tools) : "None named in this file"] : null,
      ai ? ["Cache", d.cache ? "On, answers are kept " + seconds(d.cache.ttl_s) + (d.cache.per_tenant ? ", for each tenant" : ", shared by all tenants") : "Off"] : null
    ])),
    section("Limits", [facts([
      ["Key needed", l.auth ? "Yes" : "No, the route is public"],
      text ? ["Max output", plural(l.max_tokens, "token")] : null, l.max_input_tokens ? ["Max input", plural(l.max_input_tokens, "token")] : null,
      l.temperature != null ? ["Temperature", String(l.temperature)] : null, ["Body", "Up to " + bytes(l.max_body_bytes)],
      ["Time", l.timeout_s == null ? "No limit" : "Ends after " + seconds(l.timeout_s)],
      ["Per minute", l.requests_per_min == null ? "No limit" : plural(l.requests_per_min, "request") + (l.tokens_per_min ? ", " + plural(l.tokens_per_min, "token") : "")],
      ai ? ["Budget", l.budget ? "The budget of the key applies" : "Not checked"] : null
    ]), h("p", { class: "muted", text: l.requests_per_min == null ? "" : "Per minute is for a key with the default profile. A key can have another." })]),
    ai ? section("Guards", d.guards ? facts([["Input", list(d.guards.input)], ["Output", list(d.guards.output)]]) : h("p", { class: "muted", text: "This kind of route has no guards." })) : null
  ];
}
function copyBtnSmall(label, text) { var b = copyBtn(label, text); b.classList.add("sm"); return b; }
function curl(d) {
  return "curl" + (d.method === "GET" ? "" : " -X " + d.method) + " " + location.origin + d.path + (d.limits.auth ? " \\\n  -H \"Authorization: Bearer $EPIGRAM_KEY\"" : "") + (d.method === "GET" || d.method === "DELETE" ? "" : " \\\n  -H \"Content-Type: application/json\" \\\n  -d @body.json");
}
// A plain GET route has no page of its own to try it on, so its answer shows here.
function plainGet(d, out) {
  var t0 = performance.now();
  fetch(d.path, { headers: d.limits.auth ? { Authorization: "Bearer " + DEV_KEY } : {} }).then(function (res) {
    var rid = res.headers.get("x-request-id") || "", took = performance.now() - t0;
    return res.text().then(function (body) {
      try { body = JSON.stringify(JSON.parse(body), null, 2); } catch (e) { /* not JSON: shown as it is */ }
      out.replaceChildren(section("Answer", [h("p", { class: "muted" }, "HTTP " + res.status + ", " + ms(took), rid ? [", ", h("a", { class: "text-link", href: logHref(rid), text: "open the request" })] : null), codeBlock(body.slice(0, 20000) || "(empty)")]));
    });
  }).catch(function (e) { out.replaceChildren(errBox(e)); });
}
