/* Minimal, safe Markdown renderer for the subset described in docs/WRITING.md.
 * All text is HTML-escaped; links are restricted to http(s), anchors and relative .md paths.
 * Exposes window.FM = { render(md, pagePath) -> { html, headings[] }, slug(text) }.
 */
(function () {
  "use strict";

  function esc(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function slug(text) {
    return text.toLowerCase().replace(/`/g, "").replace(/[^a-z0-9\s-]/g, "").trim().replace(/\s+/g, "-");
  }

  /* Resolve a link target written in a page at `pagePath` (e.g. "guides/caching"). */
  function resolveHref(url, pagePath) {
    url = url.trim();
    if (/^https?:\/\//i.test(url)) return { href: url, external: true };
    if (url.charAt(0) === "#") return { href: "#/" + pagePath + url, external: false };
    var m = url.match(/^([^#]+?)\.md(#.*)?$/);
    if (!m) return null; // unsupported scheme or target: render as text
    var parts = pagePath.split("/").slice(0, -1);
    m[1].split("/").forEach(function (p) {
      if (p === "..") parts.pop();
      else if (p !== "." && p !== "") parts.push(p);
    });
    return { href: "#/" + parts.join("/") + (m[2] || ""), external: false };
  }

  function inline(src, pagePath) {
    var codes = [];
    src = src.replace(/`([^`]+)`/g, function (_, c) {
      codes.push("<code>" + esc(c) + "</code>");
      return "\u0000" + (codes.length - 1) + "\u0000";
    });
    src = esc(src);
    src = src.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (all, text, url) {
      var r = resolveHref(url.replace(/&amp;/g, "&"), pagePath);
      if (!r) return text;
      var attrs = r.external ? ' target="_blank" rel="noopener noreferrer"' : "";
      return '<a href="' + esc(r.href) + '"' + attrs + ">" + text + (r.external ? '<span class="ext">↗</span>' : "") + "</a>";
    });
    src = src.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    src = src.replace(/(^|[^*\w])\*([^*\s][^*]*?)\*(?!\w)/g, "$1<em>$2</em>");
    return src.replace(/\u0000(\d+)\u0000/g, function (_, i) { return codes[+i]; });
  }

  /* ---- tiny syntax highlighter: tokens are escaped individually ---- */
  var KW = {
    python: "and as assert async await break class continue def del elif else except False finally for from global if import in is lambda None nonlocal not or pass raise return True try while with yield",
    c: "auto break case char const continue default do double else enum extern float for goto if inline int long register restrict return short signed sizeof static struct switch typedef union unsigned void volatile while bool true false NULL size_t uint8_t uint16_t uint32_t uint64_t int32_t int64_t",
    bash: "if then else fi for in do done case esac export cd sudo make pip python3 epigram curl docker git",
    toml: "true false",
    json: "true false null"
  };
  var HASH_COMMENT = { python: 1, bash: 1, toml: 1 };

  function highlight(code, lang) {
    var kw = KW[lang];
    if (!kw) return esc(code);
    var kws = new RegExp("^(?:" + kw.split(" ").join("|") + ")$");
    var parts = [];
    parts.push(HASH_COMMENT[lang] ? "#[^\\n]*" : "\\/\\/[^\\n]*|\\/\\*[\\s\\S]*?\\*\\/");
    parts.push("\"(?:[^\"\\\\\\n]|\\\\.)*\"|'(?:[^'\\\\\\n]|\\\\.)*'");
    parts.push("@[A-Za-z_][\\w.]*");
    parts.push("\\b\\d+(?:\\.\\d+)?\\b");
    parts.push("[A-Za-z_]\\w*");
    if (lang === "toml") parts.push("^\\s*\\[[^\\]\\n]+\\]");
    var re = new RegExp(parts.join("|"), "gm");
    var out = "", last = 0, m;
    while ((m = re.exec(code))) {
      var t = m[0];
      out += esc(code.slice(last, m.index));
      var cls = null;
      if (/^(#|\/\/|\/\*)/.test(t) && (HASH_COMMENT[lang] ? t.charAt(0) === "#" : true)) cls = "tk-c";
      else if (/^["']/.test(t)) cls = "tk-s";
      else if (t.charAt(0) === "@") cls = "tk-d";
      else if (/^\d/.test(t)) cls = "tk-n";
      else if (/^\s*\[/.test(t)) cls = "tk-k";
      else if (kws.test(t)) cls = "tk-k";
      else if (/^[A-Za-z_]\w*$/.test(t) && code.charAt(re.lastIndex) === "(") cls = "tk-f";
      else if (/^[A-Z][A-Za-z0-9_]*$/.test(t) && lang === "python") cls = "tk-t";
      out += cls ? '<span class="' + cls + '">' + esc(t) + "</span>" : esc(t);
      last = re.lastIndex;
    }
    return out + esc(code.slice(last));
  }

  function splitRow(line) {
    var s = line.trim();
    if (s.charAt(0) === "|") s = s.slice(1);
    if (s.charAt(s.length - 1) === "|") s = s.slice(0, -1);
    var cells = [], cur = "", inCode = false;
    for (var i = 0; i < s.length; i++) {
      var ch = s.charAt(i);
      if (ch === "`") inCode = !inCode;
      if (ch === "\\" && s.charAt(i + 1) === "|") { cur += "|"; i++; continue; }
      if (ch === "|" && !inCode) { cells.push(cur.trim()); cur = ""; continue; }
      cur += ch;
    }
    cells.push(cur.trim());
    return cells;
  }

  var LINK_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg>';
  var COPY_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/></svg>';
  var CHECK_ICON = '<svg class="check" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>';
  var FILE_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>';
  var TERM_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 7 5 5-5 5M12 18h7"/></svg>';
  /* Callout icon block: one small solid square per kind. */
  var CALLOUT_ICON = {
    note: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" aria-hidden="true"><path d="M12 11v7M12 6v.01"/></svg>',
    warning: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" aria-hidden="true"><path d="M12 5v8M12 18v.01"/></svg>',
    tip: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>',
    planned: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 8v4l2.5 2"/></svg>'
  };
  /* Header label for a code block: the file named in its first comment line, else "Terminal" for shell, else the language. */
  var LANG_NAME = { python: "Python", toml: "TOML", json: "JSON", c: "C", cpp: "C++", text: "Text", yaml: "YAML", http: "HTTP", markdown: "Markdown", diff: "Diff" };
  function svg(d) { return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + d + "</svg>"; }

  var LIST_RE = /^(\s*)([-*]|\d+\.)\s+(.*)$/;
  var COMMENT_RE = /^<!--\s*(.*?)\s*-->\s*$/;
  var NUM_RE = /^(?:about |~)?-?\d[\d,]*(?:\.\d+)?(?:\s?(?:%|×|x|ms|µs|s|MB|GB|KB))?$/;

  /* First number of a cell ("1,524.4", "96 of 100 (96.0%)"), or null. */
  function cellNumber(text) {
    var m = text.replace(/[`*]/g, "").match(/-?\d[\d,]*(?:\.\d+)?/);
    return m ? parseFloat(m[0].replace(/,/g, "")) : null;
  }

  function chartOptions(src) {
    var o = {}, re = /(\w+)=(?:"([^"]*)"|(\S+))/g, m;
    while ((m = re.exec(src))) o[m[1]] = m[2] !== undefined ? m[2] : m[3];
    return o;
  }

  function tableHtml(head, rows, aligns, pagePath) {
    var numeric = head.map(function (_, k) {
      return k > 0 && rows.length > 0 && rows.every(function (r) { return !r[k] || NUM_RE.test(r[k]); }) && rows.some(function (r) { return r[k]; });
    });
    function cls(k) {
      var a = aligns[k] && aligns[k] !== "left" ? aligns[k] : (numeric[k] ? "right" : "");
      return (a ? " al-" + a : "") + (numeric[k] ? " num" : "");
    }
    var plain = head.map(function (c) { return c.replace(/[`*]/g, "").replace(/\[([^\]]+)\]\([^)]*\)/g, "$1"); });
    var t = '<div class="table-wrap' + (head.length > 2 ? " stack" : "") + '"><table><thead><tr>';
    head.forEach(function (c, k) { t += '<th scope="col" class="' + cls(k).trim() + '">' + inline(c, pagePath) + "</th>"; });
    t += "</tr></thead><tbody>";
    rows.forEach(function (r) {
      t += "<tr>";
      head.forEach(function (_, k) {
        var key = k === 0 && /^`[^`]{1,26}`$/.test(r[k] || "") ? " key" : "";
        t += '<td class="' + (cls(k) + key).trim() + '" data-label="' + esc(plain[k]) + '">' + (r[k] ? inline(r[k], pagePath) : "") + "</td>";
      });
      t += "</tr>";
    });
    return t + "</tbody></table></div>";
  }

  /* Reference entries: a table whose last column is "Description" (with Type and Default columns, or on an API
     Reference page) is shown as one entry per row: name and type on the first line, then the description at full
     width, then the default and the other columns. Each entry can be linked: "#<section>-<name>". */
  function isReference(head, pagePath) {
    var names = head.map(function (h) { return h.toLowerCase(); });
    return names[names.length - 1] === "description" && names.length > 1 &&
           ((names.indexOf("type") > 0 && names.indexOf("default") > 0) || /^api-reference\//.test(pagePath));
  }

  function referenceHtml(head, rows, pagePath, section, seen) {
    var last = head.length - 1, html = '<dl class="ref">';
    rows.forEach(function (r) {
      var id = slug((section ? section + " " : "") + r[0].replace(/\[([^\]]+)\]\([^)]*\)/g, "$1").replace(/[_.]/g, "-").split(",")[0]);
      if (seen[id]) id += "-" + seen[id]++; else seen[id] = 1;
      var side = "", meta = "", required = false;
      head.forEach(function (h, k) {
        if (k === 0 || k === last || !r[k]) return;
        if (/^type$/i.test(h)) side = '<span class="ref-type">' + inline(r[k], pagePath) + "</span>";
        else if (/^default$/i.test(h) && /^required\b/.test(r[k])) { required = true; if (r[k] !== "required") meta += "<div><span>Required</span> " + inline(r[k].replace(/^required\s*/, "").replace(/^\((.*)\)$/, "$1"), pagePath) + "</div>"; }
        else meta += "<div><span>" + esc(h) + "</span> " + inline(r[k], pagePath) + "</div>";
      });
      html += '<div class="ref-item" id="' + esc(id) + '"><dt><span class="ref-name">' + inline(r[0], pagePath) + "</span>" + side +
              (required ? '<span class="ref-req">required</span>' : "") +
              '<a class="anchor" href="#/' + pagePath + "#" + esc(id) + '" aria-label="Link to this entry">' + LINK_ICON + "</a></dt>" +
              "<dd>" + (r[last] ? "<p>" + inline(r[last], pagePath) + "</p>" : "") + (meta ? '<div class="ref-meta">' + meta + "</div>" : "") + "</dd></div>";
    });
    return html + "</dl>";
  }

  /* Bar chart of the table below a `<!-- chart: ... -->` line: one group per row, one bar per numeric column, one
     shared scale from zero. Columns named "epigram..." are drawn in ink, the others in gray. The table stays available. */
  function chartHtml(opt, head, rows, aligns, pagePath) {
    var cols = opt.columns ? opt.columns.split(",").map(function (n) { return +n - 1; }) : head.map(function (_, k) { return k; }).slice(1);
    var max = opt.max ? parseFloat(opt.max) : 0;
    if (!opt.max) rows.forEach(function (r) { cols.forEach(function (k) { max = Math.max(max, cellNumber(r[k] || "") || 0); }); });
    var single = cols.length === 1;
    var note = [opt.unit || "", opt.better ? opt.better + " is better" : ""].filter(Boolean).join(", ");
    var h = '<figure class="chart"><figcaption>' + (opt.title ? "<strong>" + esc(opt.title) + "</strong>" : "") +
            (note ? "<span>" + esc(note) + "</span>" : "") + "</figcaption>";
    h += single ? '<div class="ch-group">' : "";
    rows.forEach(function (r) {
      if (!single) h += '<div class="ch-group"><p class="ch-title">' + inline(r[0], pagePath) + "</p>";
      cols.forEach(function (k) {
        var label = single ? r[0] : head[k], v = cellNumber(r[k] || "");
        var us = /^[`*]*epigram\b/i.test(label) ? " us" : "";
        h += '<div class="ch-row' + us + '"><span class="ch-label">' + inline(label, pagePath) + '</span><span class="ch-track" aria-hidden="true">' +
             (v === null || !max ? "" : '<span class="ch-bar" style="width:' + Math.max(0, Math.min(100, v / max * 100)).toFixed(2) + '%"></span>') +
             '</span><span class="ch-value">' + inline(r[k] || "", pagePath) + "</span></div>";
      });
      if (!single) h += "</div>";
    });
    h += single ? "</div>" : "";
    return h + '<details class="ch-data"><summary>Show the numbers as a table</summary>' + tableHtml(head, rows, aligns, pagePath) + "</details></figure>";
  }

  function render(md, pagePath) {
    var lines = md.replace(/\r\n?/g, "\n").split("\n");
    var html = [], headings = [], i = 0, seen = {}, chart = null, step = 0, afterTerm = -1;

    function isBlockStart(l) {
      return /^```/.test(l) || /^#{1,3}\s/.test(l) || /^---\s*$/.test(l) || /^>/.test(l) ||
             LIST_RE.test(l) || /^\s*\|/.test(l) || COMMENT_RE.test(l);
    }
    function closeStep(level) { if (step && level <= step) { html.push("</section>"); step = 0; } }

    while (i < lines.length) {
      var line = lines[i];

      var cm = line.match(COMMENT_RE);                          // <!-- chart: ... --> draws the next table; other comments are dropped
      if (cm) {
        var ch = cm[1].match(/^chart:\s*(.*)$/);
        if (ch) chart = chartOptions(ch[1]);
        i++;
        continue;
      }

      if (/^```/.test(line)) {                                  // fenced code
        var lang = line.slice(3).trim().toLowerCase(), buf = [];
        i++;
        while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
        i++;
        var first = buf.length ? buf[0].match(/^(?:#|\/\/)\s*([\w.<>\/-]+\.[A-Za-z0-9]+)\s*$/) : null;
        var isTerm = lang === "bash" || lang === "sh" || lang === "shell";
        var title = first ? first[1] : (isTerm ? "Terminal" : lang === "text" && afterTerm === html.length ? "Output" : (LANG_NAME[lang] || lang || "text"));
        if (first) {                                            // the header already shows the file name: drop the comment line
          buf.shift();
          if (buf.length && !buf[0].trim()) buf.shift();
        }
        html.push('<div class="code" data-lang="' + esc(lang || "text") + '"><div class="code-head">' +
                  '<span class="code-lang">' + (isTerm ? TERM_ICON : FILE_ICON) + "<span>" + esc(title) + "</span></span>" +
                  (first && lang ? '<span class="code-kind">' + esc(LANG_NAME[lang] || lang) + "</span>" : "") +
                  '<button class="copy" type="button" aria-label="Copy code">' + COPY_ICON + CHECK_ICON + '<span>Copy</span></button></div><pre><code>' +
                  highlight(buf.join("\n"), lang) + "</code></pre></div>");
        if (isTerm) afterTerm = html.length;                    // a text block right after a terminal block is its output
        continue;
      }

      var h = line.match(/^(#{1,3})\s+(.*)$/);                   // heading
      if (h) {
        var level = h[1].length, text = h[2].trim(), id = slug(text) || "section";
        if (seen[id]) id += "-" + seen[id]++; else seen[id] = 1;
        if (level > 1) headings.push({ level: level, text: text.replace(/`/g, ""), id: id });
        closeStep(level);
        var sm = level > 1 ? text.match(/^(\d{1,2})\.\s+(.*)$/) : null;   // "## 1. Title" starts a numbered step
        if (sm && !step) { step = level; html.push('<section class="step">'); }
        html.push("<h" + level + ' id="' + id + '">' + (sm ? '<span class="step-n"><span class="vh">Step </span>' + sm[1] + '<span class="vh">: </span></span>' : "") +
                  inline(sm ? sm[2] : text, pagePath) +
                  (level > 1 ? '<a class="anchor" href="#/' + pagePath + "#" + id + '" aria-label="Link to section">' + LINK_ICON + '</a>' : "") +
                  "</h" + level + ">");
        i++;
        continue;
      }

      if (/^---\s*$/.test(line)) { html.push("<hr>"); i++; continue; }

      if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{3,}/.test(lines[i + 1])) {   // table
        var head = splitRow(line), rows = [];
        var aligns = splitRow(lines[i + 1]).map(function (c) {
          return /:$/.test(c) ? (/^:/.test(c) ? "center" : "right") : "left";
        });
        i += 2;
        while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(splitRow(lines[i++]));
        html.push(chart ? chartHtml(chart, head, rows, aligns, pagePath)
          : isReference(head, pagePath) ? referenceHtml(head, rows, pagePath, headings.length ? headings[headings.length - 1].id : "", seen)
          : tableHtml(head, rows, aligns, pagePath));
        chart = null;
        continue;
      }

      if (/^>/.test(line)) {                                    // callout / blockquote
        var q = [];
        while (i < lines.length && /^>/.test(lines[i])) q.push(lines[i++].replace(/^>\s?/, ""));
        var body = q.join(" ").trim(), kind = "note";
        var km = body.match(/^\*\*(Note|Warning|Planned|Tip):\*\*\s*/i);
        if (km) { kind = km[1].toLowerCase(); body = body.slice(km[0].length); }
        var label = km ? kind.charAt(0).toUpperCase() + kind.slice(1) : "";
        html.push('<div class="callout callout-' + kind + (label ? "" : " callout-plain") + '"' + (label ? ' role="note" aria-label="' + label + '"' : "") + ">" +
                  (label ? '<span class="callout-icon" aria-hidden="true">' + CALLOUT_ICON[kind] + "</span>" : "") +
                  '<div class="callout-body"><p>' + (label ? '<strong class="callout-label">' + label + ".</strong> " : "") +
                  inline(body, pagePath) + "</p></div></div>");
        continue;
      }

      if (LIST_RE.test(line)) {                                 // list (two levels)
        var items = [];
        while (i < lines.length && (LIST_RE.test(lines[i]) || (/^\s{2,}\S/.test(lines[i]) && items.length))) {
          var lm = lines[i].match(LIST_RE);
          if (lm) items.push({ lvl: lm[1].length >= 2 ? 1 : 0, ord: /\d/.test(lm[2]), text: lm[3] });
          else items[items.length - 1].text += " " + lines[i].trim();
          i++;
        }
        var out = "", open = [];
        items.forEach(function (it) {
          while (open.length > it.lvl + 1) out += "</li></" + open.pop() + ">";
          if (open.length === it.lvl + 1) out += "</li>";
          else out += "<" + (it.ord ? "ol" : "ul") + ">", open.push(it.ord ? "ol" : "ul");
          out += "<li>" + inline(it.text, pagePath);
        });
        while (open.length) out += "</li></" + open.pop() + ">";
        html.push(out);
        continue;
      }

      if (!line.trim()) { i++; continue; }

      var para = [];                                            // paragraph
      while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i])) para.push(lines[i++].trim());
      if (!para.length) { para.push(lines[i++]); }
      html.push("<p>" + inline(para.join(" "), pagePath) + "</p>");
    }
    closeStep(1);
    return { html: html.join("\n"), headings: headings };
  }

  window.FM = { render: render, slug: slug, inline: inline };
})();
