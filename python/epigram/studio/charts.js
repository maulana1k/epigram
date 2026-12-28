/* epigram Studio, small charts as inline SVG: a sparkline, and lines over time. */
import { add, changed, h, s } from "./core.js";

// A sparkline: one thin line, no axes. All zero draws a flat line at the bottom.
export function spark(values, cls) {
  var max = Math.max.apply(null, values.concat([0])), n = values.length;
  var el = s("svg", { class: "spark" + (cls ? " " + cls : ""), viewBox: "0 0 100 24", preserveAspectRatio: "none", "aria-hidden": "true" });
  var pts = values.map(function (v, i) { return (n > 1 ? 100 * i / (n - 1) : 50).toFixed(2) + "," + (max ? 23 - 22 * v / max : 23).toFixed(2); });
  if (n === 1) pts = ["0," + pts[0].split(",")[1], "100," + pts[0].split(",")[1]];
  el.appendChild(s("polyline", { points: pts.join(" ") }));
  return el;
}
function niceStep(max, whole) {
  if (max <= 0) return whole ? 1 : 0.25;
  var raw = max / 4, pow = Math.pow(10, Math.floor(Math.log10(raw))), m = raw / pow;
  var step = (m <= 1 ? 1 : m <= 2 ? 2 : m <= 5 ? 5 : 10) * pow;
  return whole ? Math.max(1, Math.round(step)) : step;
}
// Lines over time; the first one has a soft fill. opts: buckets [{t0, t1, v: [n or null, ...]}], series
// [{name, color}], fmtY(n, exact), label(t, exact), whole, title, height. A null leaves no point.
var gradients = 0;
// It redraws itself when its box changes width: the window, the sidebar or the side column.
export function areaChart(el, opts) {
  el._opts = opts; el._w = el.clientWidth;
  if (!el._sized) { el._sized = 1; new ResizeObserver(function () { if (el.clientWidth && el.clientWidth !== el._w) areaChart(el, el._opts); }).observe(el); }
  var W = Math.max(280, el.clientWidth || 800), H = opts.height || 240, R = 0, T = 8, B = 28, n = opts.buckets.length, max = 0, widest = 0;
  opts.buckets.forEach(function (b) { b.v.forEach(function (v) { max = Math.max(max, v || 0); }); });
  var step = niceStep(max, opts.whole), top = Math.max(step, Math.ceil(max / step - 1e-9) * step), base = H - B, g;
  var ticks = [], places = 0;
  for (g = 0; g * step <= top + 1e-9; g++) ticks.push(String(opts.fmtY(g * step)).replace(/(\.\d\d\d*?)0+$/, "$1"));
  // Dollar labels all show as many decimals as the finest one needs.
  ticks.forEach(function (t) { if (t[0] === "$") places = Math.max(places, (t.split(".")[1] || "").length); });
  ticks = ticks.map(function (t) { return t[0] === "$" ? t + "000000".slice(0, places - (t.split(".")[1] || "").length) : t; });
  ticks.forEach(function (t) { widest = Math.max(widest, t.length); });
  var L = Math.max(28, Math.ceil(widest * 6.8) + 14);
  function x(i) { return L + (W - L - R) * (n > 1 ? i / (n - 1) : 0.5); }
  function y(v) { return base - (base - T) * v / top; }
  var fresh = changed("chart", JSON.stringify([opts.title, opts.buckets.map(function (b) { return b.v; })]));
  var svg = s("svg", { viewBox: "0 0 " + W + " " + H, height: H, role: "img", "aria-label": opts.title || "chart" });
  for (g = 0; g * step <= top + 1e-9; g++) {
    var gy = Math.round(y(g * step)) + 0.5;
    svg.appendChild(s("line", { x1: L, x2: W - R, y1: gy, y2: gy, class: g ? "grid" : "base" }));
    svg.appendChild(s("text", { x: 0, y: gy + 4 }, ticks[g]));
  }
  for (g = 0; g < n; g += Math.max(1, Math.ceil((n - 1) / (W > 560 ? 5 : 3)))) {
    svg.appendChild(s("text", { x: x(g), y: H - 4, "text-anchor": g === 0 ? "start" : g === n - 1 ? "end" : "middle" }, opts.label(opts.buckets[g].t0)));
  }
  opts.series.forEach(function (se, k) {
    var pts = [];
    opts.buckets.forEach(function (b, i) { if (b.v[k] != null) pts.push(x(i).toFixed(1) + " " + y(b.v[k]).toFixed(1)); });
    // A series that is zero everywhere would only paint over the base line.
    if (!pts.length || (!opts.buckets.some(function (b) { return b.v[k]; }))) return;
    if (pts.length === 1) pts.push(pts[0]);
    var grp = s("g", { class: fresh ? "tick" : null, style: "color:" + se.color });
    if (!k) {
      var id = "area" + (++gradients);
      grp.appendChild(s("linearGradient", { id: id, x1: 0, y1: 0, x2: 0, y2: 1 }, s("stop", { offset: 0, "stop-color": "currentColor", "stop-opacity": ".14" }), s("stop", { offset: 1, "stop-color": "currentColor", "stop-opacity": 0 })));
      grp.appendChild(s("path", { fill: "url(#" + id + ")", d: "M" + pts[0].split(" ")[0] + " " + base + "L" + pts.join("L") + "V" + base + "z" }));
    }
    grp.appendChild(s("path", { class: "line", d: "M" + pts.join("L") }));
    svg.appendChild(grp);
  });
  // Hover: a dashed line on the nearest point, a knob on every series and the numbers beside it.
  var tip = h("div", { class: "tip", hidden: true }), hover = s("g", {}), on = -1;
  svg.appendChild(hover);
  svg.addEventListener("mousemove", function (e) {
    var box = svg.getBoundingClientRect(), i = Math.round(((e.clientX - box.left) * W / box.width - L) / (W - L - R) * (n - 1));
    i = Math.max(0, Math.min(n - 1, i || 0));
    if (i === on) return;
    on = i;
    var b = opts.buckets[i], cx = x(i);
    hover.replaceChildren(s("line", { class: "cross", x1: cx, x2: cx, y1: T, y2: base }));
    opts.series.forEach(function (se, k) { if (b.v[k] != null) hover.appendChild(s("circle", { class: "knob", style: "color:" + se.color, cx: cx, cy: y(b.v[k]), r: 4.5 })); });
    tip.replaceChildren(h("b", { text: opts.label(b.t0, true) + (opts.days ? "" : " to " + opts.label(b.t1, true)) }));
    add(tip, opts.series.map(function (se, k) { return h("div", null, h("i", { style: "background:" + se.color }), h("span", { text: se.name }), h("em", { text: b.v[k] == null ? "-" : opts.fmtY(b.v[k], true) })); }));
    tip.hidden = false;
    tip.style.transform = "translateX(" + (cx > W / 2 ? cx - tip.offsetWidth - 14 : cx + 14) + "px)";
  });
  svg.addEventListener("mouseleave", function () { on = -1; hover.replaceChildren(); tip.hidden = true; });
  el.replaceChildren(svg, tip);
}
export function legend(series) { return series.length > 1 ? h("div", { class: "legend" }, series.map(function (se) { return h("span", null, h("i", { style: "background:" + se.color }), se.name); })) : null; }
export var C1 = "var(--c1)", C2 = "var(--c2)", CE = "var(--err)";
