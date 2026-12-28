/* epigram Studio, the shell, loaded last: it opens the page of the address and runs the sidebar, the menu of the project,
   the theme and the search. */
import {
  api, appBtn, forgetShown, h, icon, KEY_MOD, main, pages, readQuery, reduced, root, searchItems, tryRoute
} from "./core.js";
import {
  arrows, closeDrawer, colBtn, copyBtn, dialogEl, drawerEl, EASE, foldable, head, paintColBtn, popover, sheet, slide,
  titleEl, toggleCol
} from "./ui.js";
import { EDITORS, editorId, editorName, fileLink, setEditor } from "./editor.js";

var cleanup = null, page = document.getElementById("page");
var navLinks = Array.prototype.slice.call(document.querySelectorAll("#sidebar .nav a"));
// Addresses of pages that are gone, and the page that has the most of what they showed. Any other name opens Overview.
var MOVED = { home: "overview", requests: "logs", traces: "logs", errors: "logs?view=exceptions", guard: "logs?view=guard", tools: "routes", owned: "routes",
  perf: "models", costs: "usage", feedback: "usage", problems: "overview" };
// The dashboards that Overview had.
var DASHES = { requests: "logs", latency: "logs", errors: "logs?view=errors", guard: "logs?view=guard", spend: "usage", tokens: "usage" };
// An old address keeps what it named: one request, one error, a filter.
function moved(name, arg, query) {
  var to = name === "overview" ? DASHES[arg] : MOVED[name], keep = query ? [query] : [];
  if (!to) return null;
  if (name === "traces" && arg) keep = ["id=" + encodeURIComponent(arg)];
  if (name === "errors" && arg) keep = ["error=" + encodeURIComponent(arg)];
  if (name === "requests" && arg) keep.push("route=" + encodeURIComponent(arg));
  var parts = to.split("?"); if (parts[1] && !/(^|&)view=/.test(query)) keep.unshift(parts[1]);
  return "#/" + parts[0] + (keep.length ? "?" + keep.join("&") : "");
}
// #/page/arg?key=value: the page, an optional argument (a prompt, an eval file) and the query state.
function route() {
  var hash = location.hash.replace(/^#\/?/, ""), qi = hash.indexOf("?");
  readQuery(qi >= 0 ? hash.slice(qi + 1) : "");
  var parts = (qi >= 0 ? hash.slice(0, qi) : hash).split("/"), name = parts[0] || "overview", arg = null;
  if (parts.length > 1) { try { arg = decodeURIComponent(parts.slice(1).join("/")); } catch (e) { arg = null; } }
  var to = moved(name, arg, qi >= 0 ? hash.slice(qi + 1) : "");
  if (to) { location.replace(to); return; }
  if (!pages[name]) { name = "overview"; arg = null; }
  if (cleanup) { cleanup(); cleanup = null; }
  closeDrawer(true);
  navLinks.forEach(function (a) {
    var on = a.getAttribute("data-page") === name || (a.getAttribute("data-also") || "").split(" ").indexOf(name) >= 0;
    a.className = on ? "active" : ""; if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  moveNavInd();
  var from = main.contains(document.activeElement) && document.activeElement.matches("a.row"), top = (main.querySelector(".col") || {}).scrollTop;
  page.setAttribute("data-page", name);
  forgetShown(); colBtn.hidden = true; main.replaceChildren(); head("", "");
  cleanup = pages[name](main, arg) || null;
  document.title = (titleEl.textContent || "Studio") + " | epigram Studio";
  closeMenu();
  // A row of the list can be a link: picking one keeps the list where it was, and the focus on the row.
  if (from) { var on = main.querySelector("a.row.on"); if (on) { on.focus({ preventScroll: true }); main.querySelector(".col").scrollTop = top; } }
}
// The active-page indicator in the sidebar glides between links.
var navInd = document.getElementById("nav-ind"), navLast = null;
function moveNavInd() {
  var a = navLinks.filter(function (x) { return x.classList.contains("active") && x.offsetParent; })[0];
  navLast = slide(navInd, a, navLast, true);
}
window.addEventListener("resize", moveNavInd);
Array.prototype.forEach.call(document.querySelectorAll(".app-host"), function (el) { el.textContent = location.host || "localhost"; });
var appName = document.getElementById("app-name");
if (appName.textContent.indexOf("{{") === 0) appName.textContent = "epigram app";
appBtn.title = appName.textContent;
Array.prototype.forEach.call(document.querySelectorAll(".nav-label"), function (b) { foldable(b, document.getElementById(b.getAttribute("aria-controls")), b.parentNode, "nav:" + b.textContent, function () { navLast = null; moveNavInd(); }); });
arrows(main, "tr.click");
colBtn.addEventListener("click", toggleCol); paintColBtn();

var menuBtn = document.getElementById("menu-btn"), scrim = document.getElementById("scrim");
function closeMenu() { document.body.classList.remove("menu-open"); scrim.hidden = true; menuBtn.setAttribute("aria-expanded", "false"); }
menuBtn.addEventListener("click", function () {
  var open = !document.body.classList.contains("menu-open");
  document.body.classList.toggle("menu-open", open); scrim.hidden = !open; menuBtn.setAttribute("aria-expanded", String(open));
});
scrim.addEventListener("click", closeMenu);
/* The new theme spreads from the button as a ripple (see theme-ripple in the CSS). Without view transitions, or when
   the visitor asked for less motion, the theme changes at once. */
function ripple(btn, flip) {
  var root = document.documentElement, done = function () { root.classList.remove("theme-switching"); };
  root.classList.add("theme-switching");
  if (!document.startViewTransition || matchMedia("(prefers-reduced-motion: reduce)").matches) { flip(); setTimeout(done, 50); return; }
  var r = btn.getBoundingClientRect(), shown = r.width > 0 && r.right > 0;
  var x = shown ? r.left + r.width / 2 : innerWidth / 2, y = shown ? r.top + r.height / 2 : innerHeight / 2;
  root.style.setProperty("--rx", x + "px"); root.style.setProperty("--ry", y + "px");
  root.style.setProperty("--rmax", Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y)) + 96 + "px");
  var id = ripple.id = (ripple.id || 0) + 1;
  var end = function () { if (ripple.id === id) done(); };  // a second click during the ripple keeps the class
  var change = document.startViewTransition(flip);
  change.ready.catch(function () {});  // rejects when a second click skips this ripple
  change.finished.then(end, end);
}
function toggleTheme() {
  ripple(appBtn, function () {
    var dark = root.classList.toggle("dark"); localStorage.setItem("epigram-theme", dark ? "dark" : "light"); paintTheme();
  });
}
function paintTheme() { document.getElementById("theme-name").textContent = root.classList.contains("dark") ? "Dark" : "Light"; }
paintTheme();

// The menu of the project, at its name: the theme, the editor for file links, the shortcuts and the docs.
var appMenu = document.getElementById("app-menu"), editorNameEl = document.getElementById("editor-name");
function paintEditor() { editorNameEl.textContent = editorId() ? editorName() : "Not set"; }
paintEditor();
function pickEditor() {
  var pick = h("select", { "aria-label": "Editor", onchange: function () { setEditor(pick.value); paintEditor(); show(); } }, EDITORS.map(function (e) { return h("option", { value: e[0], text: e[1] }); })), sample = h("p", { class: "under" });
  function show() { sample.replaceChildren("Try it: ", fileLink("epigram.toml", 1)); }
  pick.value = editorId(); show();
  sheet("Open files in", [h("p", { text: "Files in Studio become links to this editor. This browser remembers it" }), h("div", { class: "under" }, pick), sample]);
}
var KEYS = [["Search pages and routes", [KEY_MOD + "K"]], ["Go to the search of the page", ["/"]], ["Move through a list", ["\u2191", "\u2193"]], ["Open the picked row", ["Enter"]], ["Send in the Playground", [KEY_MOD + "Enter"]], ["Close a detail or a menu", ["Esc"]], ["Show these shortcuts", ["?"]]];
function showKeys() {
  sheet("Keyboard shortcuts", h("dl", { class: "keys" }, KEYS.map(function (k) { return [h("dt", { text: k[0] }), h("dd", null, k[1].map(function (x) { return h("kbd", { text: x }); }))]; })));
}
function showDocs() {
  sheet("Docs", [h("p", { text: "The docs of the installed version, in your terminal and without internet" }), h("div", { class: "docs-cmds" }, ["epigram docs read studio/introduction", 'epigram docs search "<words>"'].map(function (c) { var b = copyBtn(c, c); b.classList.add("mono"); return b; }))]);
}
var appPop = popover(appBtn, appMenu), RUN = { "theme-btn": toggleTheme, "editor-btn": pickEditor, "keys-btn": showKeys, "docs-btn": showDocs };
appMenu.addEventListener("click", function (e) {
  var b = e.target.closest("button"); if (!b) return;
  appPop.close(true); RUN[b.id]();
});
var collapseBtn = document.getElementById("collapse-btn");
function paintCollapse() {
  var label = root.classList.contains("side-collapsed") ? "Expand navigation" : "Collapse navigation";
  collapseBtn.setAttribute("aria-label", label); collapseBtn.title = label;
}
collapseBtn.addEventListener("click", function () {
  var was = page.offsetLeft;
  localStorage.setItem("epigram-side", root.classList.toggle("side-collapsed") ? "collapsed" : "open");
  paintCollapse(); navLast = null; window.dispatchEvent(new Event("resize"));
  if (!reduced.matches) page.animate([{ transform: "translateX(" + (was - page.offsetLeft) + "px)" }, { transform: "none" }], EASE);
});
paintCollapse();

var palette = document.getElementById("palette"), paletteQ = document.getElementById("palette-q"), paletteList = document.getElementById("palette-list");
var paletteItems = [], paletteOn = 0, paletteRoutes = null, paletteFrom = null;
document.getElementById("search-btn").title = "Search pages and routes (" + KEY_MOD + "K)";
function paletteAll() {
  var items = navLinks.map(function (a) { return { group: "Pages", label: a.textContent.trim(), icon: a.getAttribute("data-page"), go: function () { location.hash = a.getAttribute("href"); } }; });
  ["Pages", "Actions"].forEach(function (group) {
    searchItems.forEach(function (it) { if (it.group === group) items.push({ group: group, label: it.label, icon: it.icon, go: function () { location.hash = it.href; } }); });
  });
  action("Toggle theme", "moon", toggleTheme); action("Open files in", "editor", pickEditor); action("Keyboard shortcuts", "shortcuts", showKeys); action("Docs", "docs", showDocs);
  function action(label, icon, go) { items.push({ group: "Actions", label: label, icon: icon, go: go }); }
  (paletteRoutes || []).forEach(function (r) {
    var ai = r.kind !== "plain";
    items.push({ group: "Routes", label: r.method + " " + r.path, icon: ai ? "playground" : "routes", hint: ai ? "Open in Playground" : "Show in Routes", mono: true, go: function () {
      if (ai) { var here = location.hash === "#/playground"; tryRoute(r.path); if (here) route(); }
      else location.hash = "#/routes?open=" + encodeURIComponent(r.method + " " + r.path);
    } });
  });
  return items;
}
function paintPalette() {
  var q = paletteQ.value.trim().toLowerCase(), group = null;
  paletteItems = paletteAll().filter(function (it) { return !q || it.label.toLowerCase().indexOf(q) >= 0; });
  paletteOn = Math.min(paletteOn, Math.max(0, paletteItems.length - 1));
  paletteList.replaceChildren();
  if (!paletteItems.length) { paletteList.appendChild(h("div", { class: "palette-none", text: "No page or route matches." })); return; }
  paletteItems.forEach(function (it, i) {
    if (it.group !== group) { group = it.group; paletteList.appendChild(h("div", { class: "palette-group", text: group })); }
    var el = h("div", { class: "palette-item" + (i === paletteOn ? " on" : ""), role: "option", onclick: function () { closePalette(); it.go(); },
      onmousemove: function () { if (paletteOn !== i) { paletteOn = i; paintPalette(); } } },
      icon(it.icon), h("span", { class: it.mono ? "mono" : "", text: it.label }), it.hint ? h("small", { text: it.hint }) : null);
    paletteList.appendChild(el);
    if (i === paletteOn) el.scrollIntoView({ block: "nearest" });
  });
}
function openPalette() {
  closeMenu(); paletteFrom = document.activeElement; palette.hidden = false; void palette.offsetWidth; palette.classList.add("open"); paletteQ.value = ""; paletteOn = 0; paintPalette(); paletteQ.focus();
  api("/routes").then(function (d) { paletteRoutes = d.routes; if (!palette.hidden) paintPalette(); }).catch(function () {});
}
function closePalette() {
  palette.classList.remove("open");
  if (paletteFrom && document.contains(paletteFrom)) paletteFrom.focus({ preventScroll: true });
  setTimeout(function () { if (!palette.classList.contains("open")) palette.hidden = true; }, reduced.matches ? 0 : 140);
}
document.getElementById("search-btn").addEventListener("click", openPalette);
palette.addEventListener("mousedown", function (e) { if (e.target === palette) closePalette(); });
paletteQ.addEventListener("input", function () { paletteOn = 0; paintPalette(); });
paletteQ.addEventListener("keydown", function (e) {
  if (e.key === "Tab") e.preventDefault();
  else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    if (paletteItems.length) { paletteOn = (paletteOn + (e.key === "ArrowDown" ? 1 : paletteItems.length - 1)) % paletteItems.length; paintPalette(); }
  } else if (e.key === "Enter" && paletteItems[paletteOn]) { var it = paletteItems[paletteOn]; closePalette(); it.go(); }
});
document.addEventListener("keydown", function (e) {
  var typing = /^(INPUT|TEXTAREA|SELECT)$/.test((e.target && e.target.tagName) || "");
  if ((e.key === "k" || e.key === "K") && (e.metaKey || e.ctrlKey)) { e.preventDefault(); if (palette.hidden) openPalette(); else closePalette(); }
  else if (e.key === "/" && !typing && palette.hidden && dialogEl.hidden) {
    e.preventDefault();
    var search = main.querySelector("[data-search]");
    if (search && !search.offsetParent && root.classList.contains("col-hidden")) toggleCol();
    if (search && search.offsetParent) search.focus(); else openPalette();
  }
  else if (e.key === "?" && !typing && palette.hidden && !document.querySelector(".dialog-wrap.open")) { e.preventDefault(); showKeys(); }
  else if (e.key === "Escape") { if (!palette.hidden) closePalette(); else if (!drawerEl.hidden) closeDrawer(); else closeMenu(); }
});

// Clickable table rows take keyboard focus and open with Enter, like the links they stand in for.
new MutationObserver(function () {
  Array.prototype.forEach.call(main.querySelectorAll("tr.click:not([tabindex])"), function (tr) { tr.tabIndex = 0; });
}).observe(main, { childList: true, subtree: true });
main.addEventListener("keydown", function (e) {
  if (e.key === "Enter" && e.target.matches && e.target.matches("tr.click")) { e.preventDefault(); e.target.click(); }
});

window.addEventListener("hashchange", route);
route();
