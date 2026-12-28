/* epigram Studio, a form built from a JSON Schema: the input of a predict route in the Playground, and the payload of
   a job. Also how the Playground shows a result or an error. */
import { add, DEV_KEY, fmt, h, logHref, ms, plural, usd } from "./core.js";
import { codeBlock, copyIcon, errBox, link, seg } from "./ui.js";

// Supports object, string (enum, long text), integer, number, boolean, arrays and Optional fields; a `File` field
// (the object {data, media_type, name}) is a file picker sent as base64. Anything else becomes a JSON editor.
function resolveSchema(s, root) {
  var guard = 0;
  while (s && typeof s === "object" && guard++ < 20) {
    if (s.$ref) { var name = String(s.$ref).split("/").pop(); s = ((root.$defs || {})[name]) || {}; continue; }
    if (s.anyOf || s.oneOf) {
      var alts = (s.anyOf || s.oneOf).filter(function (a) { return a.type !== "null"; });
      if (alts.length === 1) { var base = resolveSchema(alts[0], root); return Object.assign({}, base, { nullable: true, title: s.title || base.title, default: s.default !== undefined ? s.default : base.default }); }
      return s;
    }
    if (s.allOf && s.allOf.length === 1) { s = s.allOf[0]; continue; }
    break;
  }
  return s || {};
}
function isFileSchema(s) {
  var p = s.properties || {};
  return s.type === "object" && p.data && p.media_type && Object.keys(p).every(function (k) { return k === "data" || k === "media_type" || k === "name"; });
}
function toBase64(buf) {
  var bytes = new Uint8Array(buf), bin = "", step = 0x8000;
  for (var i = 0; i < bytes.length; i += step) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
  return btoa(bin);
}
function readFile(file) {
  return new Promise(function (resolve, reject) {
    var fr = new FileReader();
    fr.onload = function () { resolve(fr.result); }; fr.onerror = function () { reject(new Error("could not read " + file.name)); };
    fr.readAsArrayBuffer(file);
  });
}
// A field: { el, get() -> Promise<value | undefined>, set(value) }. `undefined` means "leave out".
function field(schema, root, label, required) {
  var s = resolveSchema(schema, root), title = label || s.title || "";
  var wrap = h("label", { class: "field" });
  function lab(extra) { return h("span", null, title + (required ? " *" : ""), extra ? h("small", { text: "  " + extra }) : null); }
  if (isFileSchema(s)) {
    var fi = h("input", { type: "file", "aria-label": title });
    wrap.append(lab("file, sent as base64"), fi);
    return { el: wrap, get: function () {
      var f = fi.files[0];
      if (!f) return required ? Promise.reject(new Error(title + ": choose a file")) : Promise.resolve(undefined);
      return readFile(f).then(function (buf) { return { data: toBase64(buf), media_type: f.type || "application/octet-stream", name: f.name }; });
    }, set: function () { /* a page cannot choose a file */ } };
  }
  if (s.enum) {
    var sel = h("select", { "aria-label": title });
    if (!required || s.nullable) sel.appendChild(h("option", { value: "", text: "(none)" }));
    s.enum.forEach(function (v) { sel.appendChild(h("option", { value: JSON.stringify(v), text: String(v) })); });
    if (s.default !== undefined) sel.value = JSON.stringify(s.default);
    wrap.append(lab(), sel);
    return { el: wrap, get: function () { return Promise.resolve(sel.value === "" ? undefined : JSON.parse(sel.value)); }, set: function (v) { sel.value = v == null ? "" : JSON.stringify(v); } };
  }
  if (s.type === "boolean") {
    var cb = h("input", { type: "checkbox", "aria-label": title }); cb.checked = s.default === true;
    wrap = h("label", { class: "check" }, cb, title + (required ? " *" : ""));
    return { el: wrap, get: function () { return Promise.resolve(cb.checked); }, set: function (v) { cb.checked = v === true; } };
  }
  if (s.type === "integer" || s.type === "number") {
    var ni = h("input", { type: "number", "aria-label": title, step: s.type === "integer" ? "1" : "any" });
    if (s.minimum != null) ni.min = s.minimum; if (s.maximum != null) ni.max = s.maximum;
    if (s.default != null) ni.value = s.default; else ni.placeholder = required ? "required" : "optional";
    wrap.append(lab(s.type), ni);
    return { el: wrap, get: function () {
      if (ni.value === "") return required && s.default == null ? Promise.reject(new Error(title + " is required")) : Promise.resolve(undefined);
      var n = Number(ni.value);
      if (isNaN(n) || (s.type === "integer" && Math.floor(n) !== n)) return Promise.reject(new Error(title + " must be " + (s.type === "integer" ? "a whole number" : "a number")));
      if (s.type === "integer" && !Number.isSafeInteger(n)) return Promise.reject(new Error(title + " is too large for a form field. Write it as JSON"));
      return Promise.resolve(n);
    }, set: function (v) { ni.value = v == null ? "" : v; } };
  }
  if (s.type === "string") {
    var long = (s.maxLength || 0) > 200 || (s.title || "").toLowerCase().indexOf("text") >= 0 || (s.title || "").toLowerCase().indexOf("prompt") >= 0;
    var ti = long ? h("textarea", { rows: "3", "aria-label": title }) : h("input", { type: "text", "aria-label": title });
    if (s.default != null) ti.value = s.default;
    wrap.append(lab("string"), ti);
    return { el: wrap, get: function () {
      if (ti.value === "" && !required) return Promise.resolve(s.default == null ? undefined : s.default);
      return Promise.resolve(ti.value);
    }, set: function (v) { ti.value = v == null ? "" : v; } };
  }
  if (s.type === "object" && s.properties) {
    var fs = h("fieldset", { class: "field-group" }, h("legend", { text: title || "object" }));
    var req = s.required || [], kids = Object.keys(s.properties).map(function (k) {
      var f = field(s.properties[k], root, k, req.indexOf(k) >= 0); fs.appendChild(f.el); return [k, f];
    });
    return { el: fs, get: function () {
      return Promise.all(kids.map(function (kv) { return kv[1].get(); })).then(function (vals) {
        var o = {}; kids.forEach(function (kv, i) { if (vals[i] !== undefined) o[kv[0]] = vals[i]; }); return o;
      });
    }, set: function (v) { kids.forEach(function (kv) { kv[1].set(v ? v[kv[0]] : undefined); }); } };
  }
  // arrays and anything else: a JSON editor
  var ta = h("textarea", { rows: "3", "aria-label": title, placeholder: s.type === "array" ? "[ ... ] (JSON)" : "JSON" });
  if (s.default !== undefined) ta.value = JSON.stringify(s.default);
  wrap.append(lab(s.type || "json"), ta);
  return { el: wrap, get: function () {
    if (ta.value.trim() === "") return required ? Promise.reject(new Error(title + " is required")) : Promise.resolve(undefined);
    try { return Promise.resolve(JSON.parse(ta.value)); } catch (e) { return Promise.reject(new Error(title + ": invalid JSON")); }
  }, set: function (v) { ta.value = v === undefined ? "" : JSON.stringify(v); } };
}

// A form for one JSON value, with a switch to write the JSON by hand: { el, text() -> Promise<string>, write(text) }.
// The JSON is passed on as the text it is, so a number too large for a browser arrives as written.
function schemaForm(schema, label) {
  var form = schema ? field(schema, schema, "", true) : null, raw = h("textarea", { rows: "8", class: "mono", "aria-label": label, spellcheck: "false", placeholder: "{ ... }" });
  var rawEl = h("label", { class: "field" }, label, raw), slot = h("div"), note = h("p", { class: "err-text", role: "alert", hidden: true }), mode = form ? "Form" : "JSON", bar = h("div");
  if (form) form.el.classList.add("root-field");
  function say(text) { note.textContent = text || ""; note.hidden = !text; }
  function draw() {
    slot.replaceChildren(mode === "Form" ? form.el : rawEl);
    if (form) bar.replaceChildren(seg(["Form", "JSON"], mode, turn, null, "Write it as"));
  }
  function turn(to) {
    say("");
    if (to === mode) return;
    if (to === "JSON") form.get().then(function (v) { raw.value = JSON.stringify(v, null, 2); }, function () { if (!raw.value) raw.value = "{}"; }).then(function () { mode = to; draw(); });
    else {
      try { form.set(raw.value.trim() ? JSON.parse(raw.value) : undefined); mode = to; } catch (e) { say("This is not valid JSON, so the form cannot show it"); }
      draw();
    }
  }
  draw();
  return {
    el: h("div", { class: "schema-form" }, form ? bar : null, slot, note),
    text: function () {
      if (mode === "Form") return form.get().then(function (v) { return JSON.stringify(v); });
      try { JSON.parse(raw.value); } catch (e) { return Promise.reject(new Error("This is not valid JSON: " + e.message)); }
      return Promise.resolve(raw.value);
    },
    write: function (text) { raw.value = text; mode = "JSON"; draw(); }
  };
}

// What went wrong with a call, as the server said it: { status, code, message, rid }. `extra` goes under it.
export function failure(e, extra) {
  var help = e.status === 500 || e.code === "internal" ? ["The line that failed is in the request, and in the terminal of epigram dev"]
    : e.status === 401 ? ["The dev key was refused. Restart epigram dev to get a new one"] : null;
  return h("div", { class: "failure", role: "alert" },
    h("p", null, h("b", { text: e.status ? "HTTP " + e.status : e.code ? "The answer broke off" : "No complete answer" }), e.code ? h("span", { class: "mono", text: e.code }) : null),
    h("p", { class: "text", text: e.message }), help ? h("p", { class: "muted" }, help) : null,
    e.rid || extra ? h("div", { class: "toolbar" }, extra || null, e.rid ? link("Open the request", logHref(e.rid)) : null) : null);
}

// One number of a response. The request ID opens the request in Logs and has a copy button.
export function runCell(kv) {
  var id = kv[0] === "Request ID" && kv[1] && kv[1] !== "-";
  return h("div", null, h("span", { text: kv[0] }), id ? h("b", null, h("a", { href: logHref(kv[1]), title: "Open in Logs", text: kv[1] }), copyIcon(kv[1], "request ID")) : h("b", null, h("span", { title: kv[1], text: kv[1] })));
}
// `btn` runs it and `out` gets the answer; both belong to the page. `given` is the JSON to start from.
export function predictForm(r, btn, out, given) {
  var form = h("div", { class: "predict-form" });
  var fileMode = r.input_kind === "file", pick = null, asB64 = null, body = null;
  if (fileMode) {
    pick = h("input", { type: "file", "aria-label": "File" });
    asB64 = h("input", { type: "checkbox" });
    form.append(h("p", { class: "muted", text: "This route takes a file as the whole body. It is sent as is, with its own Content-Type." }),
      h("label", { class: "field" }, "File *", pick),
      h("label", { class: "check" }, asB64, "Send as base64 JSON instead"));
  } else {
    body = schemaForm(r.input_schema, r.input_schema ? "Request JSON" : "Request JSON (no schema available)");
    form.appendChild(body.el);
    if (given != null) body.write(given);
  }
  if (r.max_body_bytes) form.appendChild(h("p", { class: "muted", text: "Body limit for this route: " + plural(r.max_body_bytes, "byte") + "." }));

  function show(items, pre) {
    out.replaceChildren();
    add(out, [codeBlock(pre), h("div", { class: "run-meta" }, items.map(runCell))]);
  }
  function run() {
    var headers = { Authorization: "Bearer " + DEV_KEY }, req;
    btn.disabled = true; out.replaceChildren(h("p", { class: "muted", text: "Running\u2026" }));
    if (fileMode) {
      var f = pick.files[0];
      if (!f) { btn.disabled = false; out.replaceChildren(errBox(new Error("Choose a file first."))); return; }
      req = readFile(f).then(function (buf) {
        if (asB64.checked) { headers["Content-Type"] = "application/json"; return JSON.stringify({ data: toBase64(buf), media_type: f.type || "application/octet-stream", name: f.name }); }
        headers["Content-Type"] = f.type || "application/octet-stream"; return buf;
      });
    } else {
      req = body.text().then(function (text) { headers["Content-Type"] = "application/json"; return text; });
    }
    var t0 = performance.now();
    req.then(function (payload) { return fetch(r.path, { method: "POST", headers: headers, body: payload }); }).then(function (res) {
      var rid = res.headers.get("x-request-id") || "";
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) { var er = data.error || {}; out.replaceChildren(failure({ status: res.status, code: er.code, message: er.message || "The answer has no error text", rid: rid || er.request_id })); return; }
        var u = data.usage || {};
        show([["Units", fmt(u.units, 2)], ["Tokens in / out", fmt(u.tokens_in) + " / " + fmt(u.tokens_out)], ["Cost", usd(data.cost_usd)],
          ["Time", ms(performance.now() - t0)], ["Request ID", data.request_id || rid]], JSON.stringify(data.output, null, 2));
      });
    }).catch(function (e) { out.replaceChildren(errBox(e)); }).then(function () { btn.disabled = false; });
  }
  return { el: form, run: run };
}
export { field };
