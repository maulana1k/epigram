/* epigram Studio, the pieces every page is built from: empty and error states, tables, buttons, menus, tabs, cells and
   sections, the list beside an item, the drawer, dialogs and the page header. */
import { add, changed, h, icon, main, reduced, root } from "./core.js";
import { spark } from "./charts.js";

// Empty and error states always say what to do next: a title, a sentence, and a command to copy or a link to follow.
export function empty(title, text, action, iconName) {
  return h("div", { class: "empty" }, icon(iconName || "inbox"), h("h3", { text: title }), text ? h("p", { text: text }) : null, action || null);
}
export function table(cols, rows, emptyNode) {
  if (!rows.length) return h("div", { class: "table-wrap" }, emptyNode || empty("Nothing here yet"));
  return h("div", { class: "table-wrap" }, h("table", null,
    h("thead", null, h("tr", null, cols.map(function (c) { return h("th", { class: (c.num ? "num" : "") + (c.opt ? " opt" + (c.opt > 1 ? c.opt : "") : ""), text: c.label }); }))),
    h("tbody", null, rows)));
}
export function callout(kind, children) {
  return h("div", { class: "callout " + kind }, icon(/warn|err/.test(kind) ? "alert" : "info"), h("div", { class: "callout-body" }, children));
}
export function errBox(e) { return callout("err", h("p", { text: String(e.message || e) })); }
// Loading: shimmering placeholder lines in the shape of what is coming, never a bare "Loading" text.
export function loading(lines) {
  var el = h("div", { class: "skel", "aria-busy": "true", "aria-label": "Loading" });
  for (var i = 0; i < (lines || 4); i++) el.appendChild(h("div", { class: "skel-line", style: "width:" + [92, 76, 84, 60, 70][i % 5] + "%" }));
  return el;
}
export function skelStats() {
  return cells([0, 1, 2, 3].map(function () { return h("div", { class: "stat" }, h("div", { class: "skel" }, [40, 24].map(function (w) { return h("div", { class: "skel-line", style: "width:" + w + "%" }); }))); }));
}

// Toasts: a short line that slides in at the bottom right and leaves after a few seconds.
var toastsEl = document.getElementById("toasts");
export function toast(text, kind) {
  var el = h("div", { class: "toast" + (kind ? " " + kind : "") }, icon(kind === "err" ? "alert" : "check"), h("span", { text: text }));
  toastsEl.appendChild(el);
  while (toastsEl.children.length > 3) toastsEl.firstChild.remove();
  setTimeout(function () { el.classList.add("out"); setTimeout(function () { el.remove(); }, 220); }, kind === "err" ? 5000 : 2800);
}

// Copy to the clipboard. The button's icon morphs into a check mark for a moment; a failure is a toast. Without a button,
// `says` is the toast of a success.
export function copy(text, btn, says) {
  function done() {
    if (says) toast(says);
    if (!btn) return;
    btn.classList.add("copied"); clearTimeout(btn._t);
    btn._t = setTimeout(function () { btn.classList.remove("copied"); }, 1400);
  }
  function fallback() {
    var ta = h("textarea", { style: "position:fixed;opacity:0" }); ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); done(); } catch (e) { toast("Could not copy. Select the text and copy it by hand.", "err"); }
    ta.remove();
  }
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, fallback); else fallback();
}
export function copyMarks() { var tick = icon("check"); tick.classList.add("check"); return h("span", { class: "copy-ic", "aria-hidden": "true" }, icon("copy"), tick); }
// A labelled copy button (for commands) and an icon-only one (for IDs).
export function copyBtn(label, text) { var b = h("button", { class: "btn", onclick: function () { copy(text, b); } }, copyMarks(), h("span", { text: label })); return b; }
export function copyIcon(text, what) {
  var b = h("button", { class: "icon-btn", "aria-label": "Copy " + (what || "value"), title: "Copy " + (what || ""), onclick: function (e) { e.stopPropagation(); copy(text, b); } }, copyMarks());
  return b;
}
// A value with its copy button: request IDs, key prefixes, trace IDs, file names.
export function idCell(text, what, short) { return h("span", { class: "idv" }, h("span", { class: "mono", text: short ? String(text).slice(0, short) : text, title: text }), copyIcon(text, what)); }
export function iconBtn(name, label, onclick) { return h("button", { class: "icon-btn", "aria-label": label, title: label, onclick: onclick }, icon(name)); }
// Refresh: the arrow turns once, so a click that changes nothing still answers.
export function refreshBtn(load) {
  var b = iconBtn("refresh", "Refresh", function () { b.classList.remove("turn"); void b.offsetWidth; b.classList.add("turn"); load(true); });
  return b;
}
export function saveFile(name, text, mime) {
  var a = h("a", { href: URL.createObjectURL(new Blob([text], { type: mime })), download: name });
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
}
export function csv(rows) {
  return rows.map(function (r) { return r.map(function (v) { v = v == null ? "" : String(v); return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; }).join(","); }).join("\n") + "\n";
}
// A small tinted label. kind: ok, warn, err or "" for neutral.
export function pill(kind, text) { return h("span", { class: "pill" + (kind ? " " + kind : ""), text: text }); }
export function statusEl(code) { return pill({ 4: "warn", 5: "err" }[String(code).charAt(0)] || "", String(code)); }
export function link(label, href) { return h("a", { class: "link", href: href }, label, icon("arrow")); }

// A panel that opens from a button. Esc or a click elsewhere closes it, and the arrow keys move through its rows.
export function popover(btn, pop, onOpen) {
  function away(e) { if (!pop.contains(e.target) && !btn.contains(e.target)) close(); }
  function rows() { return Array.prototype.slice.call(pop.querySelectorAll("button")); }
  function open() {
    if (onOpen) onOpen();
    pop.style.marginLeft = ""; pop.hidden = false; btn.setAttribute("aria-expanded", "true"); document.addEventListener("mousedown", away);
    var over = btn.getBoundingClientRect().left + pop.offsetWidth - innerWidth + 8;
    if (over > 0 && pop.classList.contains("left")) pop.style.marginLeft = -over + "px";  // a narrow window: stay inside
    var first = pop.querySelector('[aria-selected="true"]') || rows()[0]; if (first) first.focus({ preventScroll: true });
  }
  function close(refocus) {
    if (pop.hidden) return;
    pop.hidden = true; btn.setAttribute("aria-expanded", "false"); document.removeEventListener("mousedown", away);
    if (refocus) btn.focus({ preventScroll: true });
  }
  btn.addEventListener("click", function () { if (pop.hidden) open(); else close(); });
  pop.addEventListener("keydown", function (e) {
    var all = rows(), at = all.indexOf(document.activeElement), step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (step) { e.preventDefault(); all[(at + step + all.length) % all.length].focus(); }
    else if (e.key === "Home" || e.key === "End") { e.preventDefault(); all[e.key === "Home" ? 0 : all.length - 1].focus(); }
    else if (e.key === "Escape") { e.stopPropagation(); close(true); }
    else if (e.key === "Tab") close();
  });
  return { close: close };
}
// A line with a grey one under it: the name in a row of a table, and what belongs to it.
export function two(main, under) { return h("div", { class: "two" }, main, h("small", null, under)); }
// A pill that picks one value from a menu: the name of the filter in grey, then the value.
// o: { items: [[value, label, hint]], value, label, mono, onPick, range (a period in the title row: a calendar in place of
// the name, and the menu opens from the right edge) }.
export function picker(o) {
  var text = h("span", { class: "t" + (o.mono ? " mono" : "") }), pop = h("div", { class: "menu" + (o.range ? "" : " left"), role: "listbox", "aria-label": o.label, hidden: true });
  var btn = h("button", { class: "filter", "aria-haspopup": "listbox", "aria-expanded": "false" }, o.range ? icon("calendar") : h("span", { class: "k", text: o.label }), text, icon(o.range ? "updown" : "chevron"));
  var p = popover(btn, pop, function () {
    pop.replaceChildren();
    add(pop, o.items.map(function (it) {
      var tick = icon("check"); tick.classList.add("tick");
      return h("button", { role: "option", "aria-selected": String(it[0] === o.value), onclick: function () { p.close(true); set(it[0]); o.onPick(it[0]); } },
        h("span", { class: o.mono ? "mono" : "", text: it[1] }), it[2] ? h("small", { text: it[2] }) : null, tick);
    }));
  });
  function set(v) { o.value = v; text.textContent = (o.items.filter(function (it) { return it[0] === v; })[0] || ["", v])[1]; if (o.range) btn.setAttribute("aria-label", o.label + ": " + text.textContent); }
  set(o.value);
  return { el: h("div", { class: "pick" }, btn, pop), open: function () { btn.click(); }, set: set, fill: function (items, v) { o.items = items; set(v); } };
}
// "Add filter": a pill with a menu of the filters that are not in use. filters: () => [[name, run]].
export function addFilter(filters) {
  var pop = h("div", { class: "menu left", role: "menu", "aria-label": "Add filter", hidden: true });
  var btn = h("button", { class: "filter", "aria-haspopup": "menu", "aria-expanded": "false" }, icon("plus"), "Add filter");
  var p = popover(btn, pop, function () {
    pop.replaceChildren(); add(pop, filters().map(function (f) { return h("button", { role: "menuitem", text: f[0], onclick: function () { p.close(); f[1](); } }); }));
  });
  return h("div", { class: "pick" }, btn, pop);
}
// The secondary actions of a view behind one button. items: { label, hint, run }; null leaves one out.
export function moreMenu(items) {
  var pop = h("div", { class: "menu left", role: "menu", "aria-label": "More actions", hidden: true });
  var btn = h("button", { class: "btn sm", "aria-haspopup": "menu", "aria-expanded": "false" }, "More", icon("chevron")), p = popover(btn, pop);
  add(pop, items.filter(Boolean).map(function (it) {
    return h("button", { role: "menuitem", title: it.hint || null, onclick: function () { p.close(true); it.run(); } }, h("span", { text: it.label }));
  }));
  return h("div", { class: "pick" }, btn, pop);
}
// An entry of such a menu that copies a text and says so. says: what the message at the bottom tells.
export function copyItem(label, text, says, hint) {
  return { label: label, hint: hint, run: function () { copy(text, null, says); } };
}
export function menuOpen() { return !!main.querySelector(".menu:not([hidden])"); }

// Sliding indicators: the fill of a switch and of a list glides to the picked item. They move
// with transform only; `from` is the old box, so a rebuilt control still glides from where the last one was.
export function slide(ind, target, from, vertical) {
  if (!target) { ind.style.opacity = "0"; return null; }
  var to = vertical ? { p: target.offsetTop, s: target.offsetHeight } : { p: target.offsetLeft, s: target.offsetWidth }, ax = vertical ? "Y" : "X";
  // FLIP: the indicator takes the target's size, and starts scaled to the old box, so at rest it is never scaled.
  function put(b) { ind.style.transform = "translate" + ax + "(" + b.p + "px) scale" + ax + "(" + (b.s / to.s) + ")"; }
  ind.style[vertical ? "height" : "width"] = to.s + "px";
  ind.style.opacity = "1";
  if (from && !reduced.matches && (from.p !== to.p || from.s !== to.s)) {
    ind.classList.add("still"); put(from); void ind.offsetWidth; ind.classList.remove("still");
  }
  put(to);
  return to;
}
// Place an indicator without motion when its control first shows, and again when its size changes.
function settle(el, place) {
  new ResizeObserver(function () { if (!el.offsetWidth) return; place(); }).observe(el);
}
// A switch: a few values side by side, one of them on. `tab`: underlined tabs, which change the part of the page under them.
function choices(items, current, onPick, name, tab) {
  var ind = h("span", { class: tab ? "tab-ind" : "seg-ind", "aria-hidden": "true" }), el = h("div", { class: tab ? "tabs" : "seg", role: tab ? "tablist" : "group", "aria-label": name || null }, ind), last = null, state = tab ? "aria-selected" : "aria-pressed";
  items.forEach(function (it) {
    var b = h("button", { role: tab ? "tab" : null, text: it[1], onclick: function () { set(it[0]); onPick(it[0]); } });
    b._id = it[0]; el.appendChild(b);
  });
  function set(id) {
    Array.prototype.forEach.call(el.querySelectorAll("button"), function (b) { var on = b._id === id; b.className = on ? "on" : ""; b.setAttribute(state, String(on)); });
    if (el.offsetWidth) last = slide(ind, el.querySelector("button.on"), last);
  }
  set(current); el.set = set;
  // The number beside a label. It changes the widths, so the indicator follows without motion.
  el.count = function (id, n) {
    Array.prototype.forEach.call(el.querySelectorAll("button"), function (b) { if (b._id === id) (b.querySelector("small") || b.appendChild(h("small"))).textContent = n; });
    if (el.offsetWidth) last = slide(ind, el.querySelector("button.on"), null);
  };
  settle(el, function () { last = slide(ind, el.querySelector("button.on"), null); });
  return el;
}
export function seg(values, current, onPick, label, name) { return choices(values.map(function (v) { return [v, label ? label(v) : String(v)]; }), current, onPick, name); }
export function tabs(items, current, onPick, name) { return choices(items, current, onPick, name, true); }
export function detailTabs(items, current, onPick) { return h("div", { class: "d-tabs" }, tabs(items, current, onPick)); }

// ---------- layout pieces every page uses ----------
export function info(text) {
  var tip = h("span", { class: "info-tip", role: "tooltip", text: text });
  // Near the right edge of the page the tip moves to the left, so it is never cut.
  function place() { tip.style.marginLeft = ""; var over = tip.getBoundingClientRect().right - innerWidth + 16; if (over > 0) tip.style.marginLeft = -over + "px"; }
  return h("span", { class: "info", tabindex: "0", "aria-label": text, onmouseenter: place, onfocus: place }, icon("info"), tip);
}
// The grid: cells in four columns with lines between them. A cell spans one column, or `span`: w2, w4.
export function cells() { return h("div", { class: "cells" }, Array.prototype.slice.call(arguments)); }
// A cell with a number: label, value, a short note, and a trend line along the bottom.
// o: { tip, more: [label, address] of the page with the rest, color of the line: c1, c3 or c4, err (the number means
// errors: red when it is not zero, else green) }.
export function metric(label, value, note, values, o) {
  o = o || {};
  var bad = o.err && values && values.some(function (v) { return v > 0; });
  return h("div", { class: "stat" }, h("div", { class: "cell-label" }, h("span", { text: label }), o.tip ? info(o.tip) : null, o.more ? link(o.more[0], o.more[1]) : null),
    h("b", { class: changed("n:" + label, value) ? "tick" : "", title: value, text: value }), h("div", { class: "stat-note", title: note || null, text: note || "" }), values ? spark(values, o.err ? (bad ? "err" : "c4") : o.color) : null);
}
// A section: title, one quiet line, its controls on the right, and a body.
export function sec(title, sub, right, body, span) {
  return h("section", { class: "sec " + (span || "w4") }, h("div", { class: "sec-head" }, h("div", null, h("h2", null, title), sub ? h("p", { text: sub }) : null),
    right ? h("div", { class: "sec-actions" }, right) : null), body);
}
// A labelled progress bar. part: 0 to 1. kind: ok, warn, err, quiet or "" for neutral.
export function meter(label, value, part, note, kind, mono) {
  return h("div", { class: "meter " + (kind || "") }, h("div", null, h("span", { class: mono ? "mono" : "", title: label, text: label }), h("b", null, value, note ? h("small", { text: note }) : null)),
    h("div", { class: "track", role: "img", "aria-label": label + ": " + value }, part > 0 ? h("i", { style: "width:" + Math.min(100, 100 * part).toFixed(1) + "%" }) : null));
}
// The row over a table: a search pill, then a pill for each filter, and the number of rows.
export function filters() { return h("div", { class: "filters" }, Array.prototype.slice.call(arguments)); }
export function searchBox(label) {
  var input = h("input", { type: "search", placeholder: label, "aria-label": label, autocomplete: "off", spellcheck: "false", "data-search": "" });
  return { input: input, el: h("div", { class: "search" }, icon("search"), input) };
}
// The head of a picked item: title, one line under it, actions on the right.
export function itemHead(title, label, sub, actions) {
  return h("div", { class: "d-head" }, h("div", null, h("h2", null, h("span", { text: title }), label), sub ? h("p", null, sub) : null), actions ? h("div", { class: "d-acts" }, actions) : null);
}
// The numbers of a picked item in one row of cells: [label, value, tooltip].
export function strip(items) {
  items = items.filter(Boolean);
  return h("div", { class: "strip" }, items.map(function (it) {
    return h("div", null, h("span", null, it[0], it[2] ? info(it[2]) : null), h("b", { title: typeof it[1] === "string" ? it[1] : null }, it[1]));
  }));
}

// ---------- folding: sidebar groups and sections of the side pane ----------
// The panel shows or hides at once and what is below it glides from its old place, so only transforms animate.
var folded = {};
try { folded = JSON.parse(localStorage.getItem("epigram-fold")) || {}; } catch (e) { folded = {}; }
export function foldable(btn, panel, block, key, after) {
  function set(open) { btn.setAttribute("aria-expanded", String(open)); panel.hidden = !open; }
  set(!folded[key]);
  btn.addEventListener("click", function () {
    var open = panel.hidden, was = block.offsetHeight, dy, el;
    set(open); if (open) delete folded[key]; else folded[key] = 1;
    localStorage.setItem("epigram-fold", JSON.stringify(folded));
    if (after) after();
    if (reduced.matches) return;
    dy = was - block.offsetHeight;
    for (el = block.nextElementSibling; el; el = el.nextElementSibling) el.animate([{ transform: "translateY(" + dy + "px)" }, { transform: "none" }], EASE);
    if (open) panel.animate([{ opacity: 0, transform: "translateY(-6px)" }, { opacity: 1, transform: "none" }], EASE);
  });
}
export var EASE = { duration: 180, easing: "cubic-bezier(.2, 0, 0, 1)" };

// ---------- the side pane: the list a page reads from, its groupings, and the options of the picked item ----------
// The button beside the title hides it on every page; the choice is remembered.
export var colBtn = document.getElementById("col-btn");
export function paintColBtn() {
  var open = !root.classList.contains("col-hidden"), label = open ? "Hide the side pane" : "Show the side pane";
  colBtn.setAttribute("aria-expanded", String(open)); colBtn.setAttribute("aria-label", label); colBtn.title = label;
}
export function toggleCol() {
  var body = main.querySelector(".cols:not(.solo) > .body"), col = main.querySelector(".cols > .col"), w = col ? col.offsetWidth : 0;
  var hide = root.classList.toggle("col-hidden");
  localStorage.setItem("epigram-col", hide ? "hidden" : "open"); paintColBtn();
  if (!body) return;
  w = w || col.offsetWidth;
  window.dispatchEvent(new Event("resize"));
  if (reduced.matches || innerWidth <= 860) return;
  body.animate([{ transform: "translateX(" + (hide ? w : -w) + "px)" }, { transform: "none" }], EASE);
  if (!hide) col.animate([{ opacity: 0 }, { opacity: 1 }], EASE);
}
// A folding section of the side pane. list: the body is rows, which sit closer to the edges than fields do.
export function colSec(id, title, body, list) {
  var btn = h("button", { class: "col-head" }, h("span", { text: title }), icon("chevron")), panel = h("div", { class: "col-body" + (list ? " list" : "") }, body), block = h("section", { class: "col-sec" }, btn, panel);
  btn.lastChild.classList.add("chev");
  foldable(btn, panel, block, id);
  return block;
}
export function frame(col, body) {
  colBtn.hidden = !col;
  var el = h("div", { class: "cols" + (col ? "" : " solo") }, col ? h("aside", { class: "col", "aria-label": "Side pane" }, col) : null, h("section", { class: "body" }, body));
  main.replaceChildren(el);
  return el.lastChild;
}
// A page without content yet: the empty state takes the whole page and the list goes away.
export function blank(node) { frame(null, node); }
// Rows of which one is picked. items: [{ id, label, hint, href, mono }]. The highlight glides to the picked row,
// also across a re-render, when `key` names the list.
var rowAt = {};
export function rowList(key, items, current, onPick) {
  var ind = h("span", { class: "row-ind", "aria-hidden": "true" }), el = h("div", { class: "rows" }, ind);
  function mark(id) {
    Array.prototype.forEach.call(el.querySelectorAll(".row"), function (r) { var on = r._id === id; r.classList.toggle("on", on); if (on) r.setAttribute("aria-current", "true"); else r.removeAttribute("aria-current"); });
    requestAnimationFrame(function () { var on = el.querySelector(".row.on"); if (!on || on.offsetHeight) rowAt[key] = slide(ind, on, rowAt[key], true); else ind.style.opacity = "0"; });
  }
  function fill(list, id) {
    el.replaceChildren(ind);
    add(el, list.map(function (it) {
      var inner = [h("span", { class: it.mono ? "mono" : "", title: it.mono ? it.label : null, text: it.label }), it.hint == null ? null : h("small", { text: it.hint })];
      var r = it.href ? h("a", { class: "row", href: it.href }, inner) : h("button", { class: "row", onclick: function () { mark(it.id); onPick(it.id); } }, inner);
      r._id = it.id; return r;
    }));
    mark(id);
  }
  fill(items, current); arrows(el, ".row"); settle(el, function () { if (ind.style.opacity !== "1") rowAt[key] = slide(ind, el.querySelector(".row.on"), null, true); });
  return { el: el, fill: fill };
}
// Up and down move the focus through the rows of a list.
export function arrows(el, sel) {
  el.addEventListener("keydown", function (e) {
    var step = { ArrowDown: 1, ArrowUp: -1 }[e.key], all = Array.prototype.slice.call(el.querySelectorAll(sel)), at = all.indexOf(document.activeElement), to = all[at + step];
    if (step && at >= 0) { e.preventDefault(); if (to) to.focus(); }
  });
}
export function fieldRow(label, control) { return h("label", { class: "field-row" }, h("span", { text: label }), control); }
// List and detail: a searchable list in the side pane, the picked item on the right (`main`).
// Items: { id, title, sub, pill: [kind, text], key }; `key` says when a row whose `sub` is a node has changed.
export function master(label, onPick) {
  var box = searchBox(label), ind = h("span", { class: "row-ind", "aria-hidden": "true" }), list = h("div", { class: "rows" }), body = h("div");
  var items = [], cur = null, last = null, sig = "", up = false;
  function buttons() { return Array.prototype.slice.call(list.querySelectorAll(".row")); }
  function mark() {
    var on = null;
    buttons().forEach(function (b) { var is = b._id === cur; b.classList.toggle("on", is); if (is) { on = b; b.setAttribute("aria-current", "true"); } else b.removeAttribute("aria-current"); });
    requestAnimationFrame(function () { if (!on || on.offsetHeight) last = slide(ind, on, last, true); else ind.style.opacity = "0"; });
  }
  function draw() {
    var q = box.input.value.trim().toLowerCase(), hits = items.filter(function (it) { return !q || (it.title + " " + (it.find || "")).toLowerCase().indexOf(q) >= 0; });
    var now = JSON.stringify(hits.map(function (it) { return [it.id, it.title, it.key || it.sub, it.pill]; }));
    if (now !== sig) {
      var focused = document.activeElement && document.activeElement._id;
      sig = now; list.replaceChildren(ind);
      add(list, hits.map(function (it) {
        var b = h("button", { class: "row item", onclick: function () { cur = it.id; mark(); onPick(it.id); } }, h("span", null, h("b", { title: it.title, text: it.title }), it.pill ? pill(it.pill[0], it.pill[1]) : null), h("small", null, it.sub));
        b._id = it.id; return b;
      }));
      if (!hits.length) list.appendChild(h("p", { class: "col-none", text: "Nothing matches." }));
      if (focused) buttons().forEach(function (b) { if (b._id === focused) b.focus({ preventScroll: true }); });
    }
    mark();
  }
  box.input.addEventListener("input", draw); arrows(list, ".row"); settle(list, function () { if (ind.style.opacity !== "1") last = slide(ind, list.querySelector(".row.on"), null, true); });
  return { main: body, set: function (list2, id) {
    if (!up) { up = true; frame([h("div", { class: "list-head" }, box.el), h("div", { class: "col-body list" }, list)], body); }
    items = list2; cur = id; draw();
  } };
}

// ---------- drawer: the detail of one row, sliding in from the right ----------
export var drawerEl = document.getElementById("drawer");
var drawerScrim = document.getElementById("drawer-scrim");
var drawer = { key: null, onClose: null, from: null };
// onClose(moved): `moved` is true when another page or another detail took its place, so the address is not its own any more.
export function openDrawer(key, title, sub, body, onClose) {
  // Not `hidden`: a drawer that is still sliding out, because the page changed, opens anew.
  var wasOpen = drawerEl.classList.contains("open");
  if (wasOpen && drawer.key !== key && drawer.onClose) drawer.onClose(true);
  drawer.key = key; drawer.onClose = onClose || null;
  if (!wasOpen) drawer.from = document.activeElement;
  document.getElementById("drawer-title").textContent = title;
  var subEl = document.getElementById("drawer-sub"); subEl.replaceChildren(); add(subEl, sub);
  document.getElementById("drawer-body").replaceChildren(); add(document.getElementById("drawer-body"), body);
  if (!wasOpen) {
    drawerEl.hidden = false; drawerScrim.hidden = false;
    void drawerEl.offsetWidth; drawerEl.classList.add("open"); drawerScrim.classList.add("open");
    document.getElementById("drawer-close").focus({ preventScroll: true });
  }
  document.getElementById("drawer-body").scrollTop = 0;
}
export function closeDrawer(silent) {
  if (drawerEl.hidden) return;
  var cb = drawer.onClose; drawer.key = null; drawer.onClose = null;
  drawerEl.classList.remove("open"); drawerScrim.classList.remove("open");
  setTimeout(function () { if (!drawerEl.classList.contains("open")) { drawerEl.hidden = true; drawerScrim.hidden = true; } }, reduced.matches ? 0 : 200);
  if (cb) cb(!!silent);
  if (drawer.from && document.contains(drawer.from)) drawer.from.focus({ preventScroll: true });
}
// Tab stays inside an open layer: from the last control to the first, and back.
function trapTab(e, el) {
  if (e.key !== "Tab") return;
  var all = Array.prototype.filter.call(el.querySelectorAll("a[href], button, input, select, textarea, summary, [tabindex]"), function (x) { return !x.disabled && x.checkVisibility(); }), edge = e.shiftKey ? all[0] : all[all.length - 1];
  if (document.activeElement === edge) { e.preventDefault(); (e.shiftKey ? all[all.length - 1] : all[0]).focus(); }
}
drawerEl.addEventListener("keydown", function (e) { trapTab(e, drawerEl); });
document.getElementById("drawer-close").addEventListener("click", function () { closeDrawer(); });
drawerScrim.addEventListener("click", function () { closeDrawer(); });
// A short labelled list for the drawer: [label, value or node].
export function facts(items) {
  return h("dl", { class: "facts" }, items.filter(Boolean).map(function (kv) { return [h("dt", { text: kv[0] }), h("dd", null, kv[1] == null ? "-" : kv[1])]; }));
}
// Raw records, IDs and settings that are hidden until someone asks for them.
export function fold(title, body, open) { return h("details", { class: "dsec raw", open: !!open }, h("summary", null, icon("chevron"), title), h("div", { class: "fold-body" }, body)); }
export function section(title, body) { return h("section", { class: "dsec" }, h("h3", { text: title }), body); }

// ---------- dialogs: confirm a destructive action, or fill in a short form ----------
// Opens a `.dialog-wrap`: focus stays inside, and Esc or a click on the backdrop calls `cancel`. Returns the closer.
export function openDialog(wrap, focusEl, cancel) {
  var from = document.activeElement;
  wrap.hidden = false; void wrap.offsetWidth; wrap.classList.add("open"); focusEl.focus();
  wrap.onmousedown = function (e) { if (e.target === wrap) cancel(); };
  wrap.onkeydown = function (e) {
    if (e.key === "Escape") { e.stopPropagation(); cancel(); }
    else trapTab(e, wrap);
  };
  return function () {
    wrap.classList.remove("open"); wrap.onmousedown = wrap.onkeydown = null;
    setTimeout(function () { if (!wrap.classList.contains("open")) wrap.hidden = true; }, reduced.matches ? 0 : 160);
    if (from && from.focus) from.focus({ preventScroll: true });
  };
}
// A small window with a title, a body and one button. Returns the closer.
export function sheet(title, body) {
  var done = h("button", { class: "btn primary", text: "Done", onclick: function () { close(); } });
  var wrap = h("div", { class: "dialog-wrap", role: "dialog", "aria-modal": "true", "aria-label": title, hidden: true }, h("div", { class: "dialog-box" }, h("h2", { text: title }), body, h("div", { class: "dialog-actions" }, done)));
  document.body.appendChild(wrap);
  var shut = openDialog(wrap, done, function () { close(); });
  function close() { if (!shut) return; shut(); shut = null; setTimeout(function () { wrap.remove(); }, 250); }
  return close;
}
export var dialogEl = document.getElementById("dialog");
// `detail` is what the person agrees to, word for word, such as the arguments of a tool call.
export function confirmDialog(title, text, okLabel, detail) {
  return new Promise(function (resolve) {
    var ok = document.getElementById("dialog-ok"), cancel = document.getElementById("dialog-cancel");
    document.getElementById("dialog-title").textContent = title;
    document.getElementById("dialog-text").textContent = text;
    var more = document.getElementById("dialog-detail");
    more.textContent = detail || ""; more.hidden = !detail; more.scrollTop = 0;
    ok.textContent = okLabel || "OK"; ok.className = "btn danger";
    var close = openDialog(dialogEl, cancel, function () { finish(false); });
    function finish(v) { ok.onclick = cancel.onclick = null; close(); resolve(v); }
    ok.onclick = function () { finish(true); };
    cancel.onclick = function () { finish(false); };
  });
}

export var titleEl = document.getElementById("page-title");
var subEl = document.getElementById("page-sub"), actionsEl = document.getElementById("page-actions");
var tabsEl = document.getElementById("page-tabs"), lastTab = null;
// The head of a page: the title, what one cannot see from the page behind an info icon, the controls and one primary
// action on the right, and tabs when the page has views. views: [[href, label, on]], or the tabs of a page.
export function head(title, sub, actions, views) {
  titleEl.textContent = title; subEl.replaceChildren(); if (sub) subEl.appendChild(info(sub));
  actionsEl.replaceChildren(); add(actionsEl, actions || []);
  tabsEl.replaceChildren(); tabsEl.hidden = !views;
  if (!views) { lastTab = null; return; }
  if (!Array.isArray(views)) { tabsEl.appendChild(views); return; }
  tabsEl.appendChild(h("div", { class: "tabs" }, h("span", { class: "tab-ind", "aria-hidden": "true" }), views.map(function (v) { return h("a", { href: v[0], class: v[2] ? "on" : "", "aria-current": v[2] ? "page" : null }, v[1]); })));
  moveTab();
}
function moveTab() { requestAnimationFrame(function () { var on = tabsEl.querySelector("a.on"); if (on) lastTab = slide(tabsEl.querySelector(".tab-ind"), on, lastTab); }); }
// The number beside the open view, once its data is there.
export function tabCount(n) {
  var a = tabsEl.querySelector("a.on"); if (!a) return;
  var c = a.querySelector("small") || a.appendChild(h("small")); c.textContent = String(n); moveTab();
}
// The command that opens the guide of an empty page, ready to copy.
export function docsBtn(cmd) { return copyBtn(cmd, cmd); }
export function sm(btn) { btn.classList.add("sm"); return btn; }
export function codeBlock(text, cls) { return h("pre", { class: "code-block" + (cls ? " " + cls : ""), text: text }); }
