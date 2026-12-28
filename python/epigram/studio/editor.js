/* A link to a source file of the app. One place decides how it opens, so every page shows files the same way.
   The developer picks an editor once in the menu of the project, and this browser remembers it. Then a file is a link with the
   editor's own address scheme, which the browser hands to the editor. The server never starts a program. */
import { api, h } from "./core.js";
import { copyIcon } from "./ui.js";

// Only schemes their makers confirm: VS Code in its command line docs, Zed in its source (open_listener.rs).
export var EDITORS = [["", "Copy the path only"], ["vscode", "VS Code", "vscode://file"], ["vscode-insiders", "VS Code Insiders", "vscode-insiders://file"], ["zed", "Zed", "zed://file"]];
var KEY = "epigram-editor", folder = null;

function current() {
  var id = localStorage.getItem(KEY) || "";
  return EDITORS.filter(function (e) { return e[0] === id; })[0] || EDITORS[0];
}
export function editorId() { return current()[0]; }
export function editorName() { return current()[1]; }
export function setEditor(id) { if (id) localStorage.setItem(KEY, id); else localStorage.removeItem(KEY); }

// The address of a file for the picked editor. Each part of the path is encoded; a drive letter keeps its colon.
function address(scheme, root, path, line) {
  var full = (/^(\/|[A-Za-z]:)/.test(path) ? path : root + "/" + path).replace(/\\/g, "/");
  return scheme + (full[0] === "/" ? "" : "/") + full.split("/").map(encodeURIComponent).join("/").replace(/^(\/?[A-Za-z])%3A\//, "$1:/") + (line ? ":" + line : "");
}
function appFolder() {
  return folder || (folder = api("/folder").then(function (d) { return d.folder; }, function (e) { folder = null; throw e; }));
}

// path is relative to the app root, line is optional
export function fileLink(path, line) {
  var text = path + (line ? ":" + line : ""), ed = current(), name = h("span", { class: "mono", text: text });
  if (ed[2]) {
    name = h("a", { class: "mono", title: "Open in " + ed[1], text: text, onclick: function (e) { e.stopPropagation(); } });
    appFolder().then(function (root) { name.href = address(ed[2], root, path, line); }, function () { name.removeAttribute("title"); });
  }
  return h("span", { class: "file-link" }, name, copyIcon(text, "path"));
}
