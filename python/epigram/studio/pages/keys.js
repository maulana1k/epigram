import { api, day, h, icon, pages, plural, Q, searchItems, setQuery } from "../core.js";
import {
  callout, confirmDialog, copyBtn, empty, errBox, filters, frame, head, iconBtn, idCell, loading, openDialog, pill, searchBox,
  tabCount, table, toast, two
} from "../ui.js";

function keyViews(on) { return [["#/keys", "API keys", on === "keys"], ["#/byok", "Tenant provider keys", on === "byok"]]; }

pages.keys = function (root) {
  var created = h("div", { class: "slot" }), list = h("div", { class: "page-table" }, loading(4)), search = searchBox("Search keys"), count = h("span"), bar = filters(search.el, count), all = [], profiles = ["default"], closeDialog = null;
  var tenant = h("input", { type: "text", placeholder: "acme", autocomplete: "off" });
  var scope = h("select", null, h("option", { value: "api", text: "api, for clients" }), h("option", { value: "admin", text: "admin, for operators" }), h("option", { value: "approve", text: "approve, for people who decide on runs" }));
  var CAN = { api: "Calls your routes and reads the agent runs of its tenant.", admin: "Does everything the other two can, and reads /metrics.",
    approve: "Reads the agent runs of its tenant, and approves or rejects the calls that wait. It cannot call your routes. The key that started a run cannot approve it." };
  var can = h("small", { id: "scope-can" });
  function sayCan() { can.textContent = CAN[scope.value]; }
  scope.setAttribute("aria-describedby", "scope-can"); scope.addEventListener("change", sayCan); sayCan();
  var limits = h("select"), btn = h("button", { class: "btn primary", text: "Create key", onclick: create });
  var form = h("div", { class: "dialog-wrap", role: "dialog", "aria-modal": "true", "aria-label": "New key", hidden: true }, h("div", { class: "dialog-box" }, h("h2", { text: "New key" }), h("p", { text: "The key is shown once, right after you create it." }),
    h("label", { class: "field" }, "Tenant", tenant), h("label", { class: "field" }, "Scope", scope, can), h("label", { class: "field" }, "Limits profile", limits),
    h("div", { class: "dialog-actions" }, h("button", { class: "btn", text: "Cancel", onclick: closeForm }), btn)));
  function openForm() { if (closeDialog) return; setQuery({ "new": "1" }); closeDialog = openDialog(form, tenant, closeForm); }
  function closeForm() { if (closeDialog) { closeDialog(); closeDialog = null; } setQuery({ "new": "" }); }
  head("Keys", "A new key is shown once, then only its prefix",
    [h("button", { class: "btn primary", onclick: openForm }, icon("plus"), "Create key")], keyViews("keys"));
  frame(null, [created, bar, list]); root.appendChild(form);
  search.input.addEventListener("input", draw);
  tenant.addEventListener("keydown", function (e) { if (e.key === "Enter") create(); });
  function fillProfiles(names) {
    if (!names || !names.length) return;
    var cur = limits.value || "default";
    profiles = names; limits.replaceChildren();
    names.forEach(function (n) { limits.appendChild(h("option", { value: n, text: n })); });
    limits.value = names.indexOf(cur) >= 0 ? cur : names[0];
  }
  fillProfiles(profiles);
  function load() {
    api("/keys").then(function (d) {
      fillProfiles(d.limits_profiles);
      all = d.keys; tabCount(all.length); draw();
    }).catch(function (e) { list.replaceChildren(errBox(e)); });
  }
  function draw() {
    var q = search.input.value.trim().toLowerCase(), hits = all.filter(function (k) { return !q || (k.tenant + " " + k.prefix + " " + k.scope + " " + k.limits_profile).toLowerCase().indexOf(q) >= 0; });
    hits = hits.filter(function (k) { return !k.revoked; }).concat(hits.filter(function (k) { return k.revoked; }));
    count.textContent = plural(hits.length, "key"); bar.hidden = !all.length;
    list.replaceChildren(table([{ label: "Tenant" }, { label: "Status" }, { label: "Scope", opt: 1 }, { label: "Limits", opt: 1 }, { label: "" }], hits.map(function (k) {
      return h("tr", { class: k.revoked ? "revoked" : "" }, h("td", { class: "name", title: k.tenant }, two(h("span", { text: k.tenant }), idCell(k.prefix, "key prefix"))), h("td", null, pill("", k.revoked ? "Revoked" : "Active")),
        h("td", { class: "dim opt", text: k.scope }), h("td", { class: "dim opt", text: k.limits_profile }),
        h("td", { class: "act" }, h("div", null, k.revoked ? null : revokeBtn(k))));
    }), all.length ? empty("No key matches", "Try a tenant, a prefix or a limits profile.", null, "search")
      : empty("No keys yet", "Create one for each tenant that calls this app.", h("button", { class: "btn", text: "Create key", onclick: openForm }), "keys")));
  }
  function revokeBtn(k) { var b = iconBtn("trash", "Revoke key of " + k.tenant, function () { revoke(k); }); b.classList.add("del"); return b; }
  function create() {
    if (!tenant.value.trim()) { tenant.focus(); toast("Enter a tenant name first.", "err"); return; }
    btn.disabled = true;
    api("/keys", { method: "POST", body: { tenant: tenant.value.trim(), scope: scope.value, limits_profile: limits.value || "default" } }).then(function (k) {
      created.replaceChildren(callout("reveal", [h("p", { text: "New " + k.scope + " key for " + k.tenant + ". Copy it now: Studio cannot show it again." }),
        h("div", { class: "keybox" }, h("code", { text: k.key }), copyBtn("Copy key", k.key), h("button", { class: "btn", text: "Done", onclick: function () { created.replaceChildren(); } }))]));
      toast("Key created for " + k.tenant);
      tenant.value = ""; closeForm(); load();
    }).catch(function (e) { toast(String(e.message || e), "err"); }).then(function () { btn.disabled = false; });
  }
  function revoke(k) {
    var dev = k.tenant === "dev" && k.scope === "admin";
    confirmDialog("Revoke key " + k.prefix + "?", "Requests with this key fail with 401 from now on. This cannot be undone." + (dev ? " If it is the dev key, the Playground stops working until you restart epigram dev." : ""), "Revoke key").then(function (yes) {
      if (!yes) return;
      api("/keys/" + encodeURIComponent(k.id) + "/revoke", { method: "POST" }).then(function () { toast("Key " + k.prefix + " revoked"); load(); })
        .catch(function (e) { toast(String(e.message || e), "err"); });
    });
  }
  if (Q["new"]) openForm();
  load();
};

pages.byok = function (root) {
  head("Keys", "Provider keys your tenants brought themselves (BYOK). Studio shows fingerprints only, never a key", [], keyViews("byok"));
  var box = h("div", { class: "page-table" }, loading());
  frame(null, box);
  api("/byok").then(function (d) {
    var note = h("p", { class: "note", text: d.models_using_tenant_keys.length ? "Models that use tenant keys: " + d.models_using_tenant_keys.join(", ") + "." : "No model uses tenant keys: every model reads its key from the environment (key_source = \"env\")." });
    var rows = d.secrets.map(function (s) {
      return h("tr", null, h("td", { class: "name" }, two(h("span", { text: s.tenant }), s.provider)), h("td", { class: "mono", text: s.fingerprint }),
        h("td", { class: "mono dim", text: s.master_key_id }), h("td", { class: "dim", text: day(s.updated_at) }));
    });
    box.replaceChildren(table([{ label: "Tenant" }, { label: "Fingerprint" }, { label: "Master key" }, { label: "Updated" }], rows,
      empty("No tenant keys yet", "Store a tenant\u2019s own provider key and its calls use that one.", copyBtn("epigram byok set", "epigram byok set --tenant <t> --provider <p>"), "byok")), note);
    tabCount(d.secrets.length);
  }).catch(function (e) { box.replaceChildren(errBox(e)); });
};
searchItems.push(
  { group: "Pages", label: "Tenant provider keys", icon: "byok", href: "#/byok" },
  { group: "Actions", label: "Create key", icon: "plus", href: "#/keys?new=1" });
