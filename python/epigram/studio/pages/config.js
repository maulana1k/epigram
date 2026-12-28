import { api, fmt, h, pages, plural } from "../core.js";
import { cells, docsBtn, empty, errBox, facts, frame, head, idCell, info, loading, metric, pill, refreshBtn, searchBox, sec, seg, skelStats, table } from "../ui.js";
import { fileLink } from "../editor.js";

// Config: the settings in force and where each one comes from. First what the developer has set, the defaults behind a
// switch, then the folders and the versions. The server decides what is hidden, and why.
var FIRST = 15;

pages.config = function () {
  var gone = false, data = null, all = false, which = "set", search = searchBox("Search settings"), box = null;
  head("Config", "Change a setting in epigram.toml. epigram dev restarts by itself", [refreshBtn(function () { load(); })]);
  var out = frame(null, [skelStats(), loading(6)]);
  search.input.addEventListener("input", draw);
  function mine(s) { return s.origin !== "default"; }
  function name(path) { var cut = path.lastIndexOf(".") + 1; return [h("span", { class: "muted", text: path.slice(0, cut) }), path.slice(cut)]; }
  function value(s) {
    if (s.hidden) return [pill("", "Hidden"), info(s.hidden)];
    var v = s.value, text = v === "" ? '""' : v == null ? "Not set" : typeof v === "string" ? v : typeof v === "number" ? String(v) : JSON.stringify(v);
    return [h("span", { class: v == null ? "muted" : "mono", text: text }), s.env_set == null ? null : pill(s.env_set ? "ok" : "warn", s.env_set ? "Set" : "Not set")];
  }
  function from(s) {
    if (s.origin === "environment") return [h("span", { class: "mono", text: s.env }), /^EPIGRAM__SERVER__(HOST|PORT)$/.test(s.env) ? info("epigram dev --host and --port set this variable too.") : null];
    if (s.file) return [s.origin === "profile" ? h("span", { text: "Profile " + data.profile }) : null, fileLink(s.file, s.line)];
    return h("span", { class: "muted", text: "Default" });
  }
  function draw() {
    var q = search.input.value.trim().toLowerCase(), rows = data.settings.filter(function (s) { return (which === "all" || q || mine(s)) && (!q || s.path.toLowerCase().indexOf(q) >= 0); });
    var cut = all || q ? rows : rows.slice(0, FIRST);
    box.querySelector(".table-wrap").replaceWith(table([{ label: "Setting" }, { label: "Value" }, { label: "From", opt: 1 }], cut.map(function (s) {
      return h("tr", null, h("td", { class: "mono wrap-text cfg-name" }, name(s.path)), h("td", { class: "wrap-text" }, h("span", { class: "cfg" }, value(s)), h("div", { class: "cfg-from small" }, h("span", { class: "cfg" }, from(s)))), h("td", { class: "opt" }, h("span", { class: "cfg" }, from(s))));
    }), q ? empty("No setting matches", "Search looks at the name, for example guard or port.", null, "search") : empty("You have set nothing", "Every setting has its default value. Your own go into epigram.toml.", docsBtn("epigram docs read api-reference/configuration"), "config")));
    var more = box.querySelector(".more"); if (more) more.remove();
    if (rows.length > cut.length) box.appendChild(h("button", { class: "more", text: "Show " + fmt(rows.length - cut.length) + " more", onclick: function () { all = true; draw(); } }));
  }
  function load() {
    api("/config").then(function (d) {
      if (gone) return;
      data = d;
      var set = d.settings.filter(mine).length, env = d.settings.filter(function (s) { return s.origin === "environment"; }).length, hidden = d.settings.filter(function (s) { return s.hidden; }).length;
      var versions = d.versions.slice(1).map(function (v) { return v.join(" "); });
      var pick = seg(["set", "all"], which, function (v) { which = v; all = false; draw(); }, function (v) { return v === "set" ? "Set by you" : "All"; }, "Which settings");
      box = sec("Settings", null, [search.el, pick], table([], []));
      out.replaceChildren(cells(metric("Profile", d.profile, d.profile === "dev" ? "epigram dev uses it" : ""), metric("Set by you", fmt(set), "of " + plural(d.settings.length, "setting") + ", the rest are defaults"),
        metric("From the environment", fmt(env), env ? "these win over epigram.toml" : "no EPIGRAM__ variable is set"), metric("Hidden", fmt(hidden), hidden ? "they can hold a secret" : "no value looks like a secret"),
        box,
        sec("Folders and versions", null, null, facts([["App folder", idCell(d.folder, "path")], ["Data folder", idCell(d.data_folder, "path")], ["epigram", d.versions[0][1]], ["Runs on", versions.slice(0, 3).join(", ")], ["Packages", versions.slice(3).join(", ")]]))));
      draw();
    }).catch(function (e) { if (!gone && !data) out.replaceChildren(errBox(e)); });
  }
  load();
  return function () { gone = true; };
};
