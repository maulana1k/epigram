/* epigram docs: hash router, sidebar, section cards, table of contents, command-palette search, theme. No dependencies. */
(function () {
  "use strict";

  var NAV = [], FLAT = [], CACHE = {}, current = null;
  var $ = function (id) { return document.getElementById(id); };
  var DEFAULT = "getting-started/introduction";
  var IS_MAC = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);

  function escHtml(s) { return String(s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }

  function parseHash() {
    var h = decodeURIComponent(location.hash.replace(/^#\/?/, ""));
    var k = h.indexOf("#");
    return { path: (k < 0 ? h : h.slice(0, k)) || DEFAULT, anchor: k < 0 ? "" : h.slice(k + 1) };
  }

  function fetchPage(path) {
    if (CACHE[path]) return Promise.resolve(CACHE[path]);
    return fetch("content/" + path + ".md", { cache: "no-cache" }).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      return r.text();
    }).then(function (t) { CACHE[path] = t; return t; });
  }

  /* ---------- sidebar ---------- */
  /* Collapsible groups. The group of the current page opens by itself; groups the reader opened or closed
     by hand are remembered in localStorage. */
  var NAV_KEY = "epigram-nav-open", navState = {}, navSection = null;
  try { navState = JSON.parse(localStorage.getItem(NAV_KEY) || "{}") || {}; } catch (e) { navState = {}; }
  var CHEVRON = '<svg class="chev" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>';

  function setGroup(group, open) {
    group.classList.toggle("open", open);
    group.querySelector(".nav-title").setAttribute("aria-expanded", String(open));
    group.querySelector("ul").hidden = !open;
  }

  function buildSidebar() {
    var html = "";
    NAV.forEach(function (sec, k) {
      var key = window.FM.slug(sec.title) || "section-" + k;
      html += '<div class="nav-section" data-key="' + escHtml(key) + '"><button class="nav-title" type="button" aria-expanded="false" aria-controls="nav-' + escHtml(key) + '">' +
        "<span>" + escHtml(sec.title) + "</span>" + CHEVRON + '</button><ul id="nav-' + escHtml(key) + '" hidden>';
      sec.pages.forEach(function (p) {
        html += '<li><a href="#/' + escHtml(p.path) + '" data-path="' + escHtml(p.path) + '">' + escHtml(p.title) + "</a></li>";
      });
      html += "</ul></div>";
    });
    var sb = $("sidebar");
    sb.innerHTML = html;
    sb.querySelectorAll(".nav-section").forEach(function (g) {
      if (navState[g.getAttribute("data-key")] === true) setGroup(g, true);
    });
    sb.addEventListener("click", function (e) {
      var btn = e.target.closest(".nav-title");
      if (!btn) return;
      var g = btn.parentNode, open = !g.classList.contains("open");
      setGroup(g, open);
      navState[g.getAttribute("data-key")] = open;
      try { localStorage.setItem(NAV_KEY, JSON.stringify(navState)); } catch (err) {}
    });
  }

  function markActive(path) {
    var links = $("sidebar").querySelectorAll("a"), active = null;
    for (var i = 0; i < links.length; i++) {
      var on = links[i].getAttribute("data-path") === path;
      links[i].classList.toggle("active", on);
      if (on) { links[i].setAttribute("aria-current", "page"); active = links[i]; } else links[i].removeAttribute("aria-current");
    }
    if (active) {
      var group = active.closest(".nav-section"), key = group.getAttribute("data-key");
      if (key !== navSection) { navSection = key; setGroup(group, true); }
      var sb = $("sidebar"), r = active.getBoundingClientRect(), s = sb.getBoundingClientRect();
      if (r.top < s.top + 40 || r.bottom > s.bottom - 40) sb.scrollTop += r.top - s.top - s.height / 3;
    }
    var top = path.split("/")[0];
    document.querySelectorAll(".topbar-links a").forEach(function (a) {
      var t = a.getAttribute("data-top");
      a.classList.toggle("active", t === top || (t === "getting-started" && ["api-reference", "contributing"].indexOf(top) < 0 && !!path));
    });
  }

  var MD_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h6"/></svg>';
  var COPY_ICON = '<svg class="ic-copy" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/></svg>' +
    '<svg class="ic-done" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>';

  /* ---------- page ---------- */
  function render(route) {
    var idx = FLAT.findIndex(function (p) { return p.path === route.path; });
    var meta = FLAT[idx];
    closeMenu();
    if (current === route.path) { scrollToAnchor(route.anchor); return; }
    fetchPage(route.path).then(function (md) {
      current = route.path;
      var out = window.FM.render(md, route.path);
      var article = $("article");
      article.innerHTML = out.html;
      article.classList.remove("enter"); void article.offsetWidth; article.classList.add("enter");
      document.title = (meta ? meta.title : "Not found") + " | Epigram docs";
      buildToc(out.headings);
      buildPager(idx);
      buildSectionCards(route.path);
      addMdActions(route.path, md);
      $("page-footer").innerHTML = '<a href="content/' + escHtml(route.path) + '.md" target="_blank" rel="noopener">View this page as Markdown</a>' +
        '<a href="#/contributing/development-setup">Help improve these docs</a>';
      markActive(route.path);
      wireCopy();
      if (route.anchor) scrollToAnchor(route.anchor); else window.scrollTo(0, 0);
    }).catch(function () {
      current = null;
      $("article").innerHTML = '<p class="eyebrow">404</p><h1>Page not found</h1><p>No page at <code>' +
        escHtml(route.path) + '</code>. <a href="#/' + DEFAULT + '">Go to the introduction</a>.</p>';
      $("toc").innerHTML = ""; $("pager").innerHTML = ""; $("page-footer").innerHTML = ""; $("toc-actions").innerHTML = "";
      $("toc-top").hidden = true;
      $("section-cards").hidden = true;
      markActive("");
    });
  }

  /* Raw Markdown of the page: a copy icon next to the H1, and "Copy as Markdown" / "View as Markdown" links
     above the table of contents. The view link opens the source served next to the site. */
  function addMdActions(path, md) {
    var article = $("article"), h1 = article.querySelector("h1"), rail = $("toc-actions");
    rail.innerHTML = '<button class="md-link md-copy" type="button">' + COPY_ICON + '<span>Copy as Markdown</span></button>' +
      '<a class="md-link" href="content/' + escHtml(path) + '.md" target="_blank" rel="noopener">' + MD_ICON + '<span>View as Markdown</span></a>';
    var buttons = [rail.querySelector(".md-copy")];
    if (h1) {
      var head = document.createElement("div");
      head.className = "page-head";
      h1.parentNode.insertBefore(head, h1);
      head.appendChild(h1);
      var icon = document.createElement("button");
      icon.type = "button"; icon.className = "page-copy md-copy";
      icon.title = "Copy as Markdown"; icon.setAttribute("aria-label", "Copy page as Markdown");
      icon.innerHTML = COPY_ICON;
      head.appendChild(icon);
      buttons.push(icon);
    }
    buttons.forEach(function (btn) {
      var label = btn.querySelector("span");
      btn.addEventListener("click", function () {
        copyText(md).then(function () {
          btn.classList.add("done");
          if (label) label.textContent = "Copied";
          setTimeout(function () { btn.classList.remove("done"); if (label) label.textContent = "Copy as Markdown"; }, 1500);
        }, function () { if (label) label.textContent = "Copy failed"; });
      });
    });
  }

  /* The introduction doubles as the docs landing: one card per nav.json section, listing its first pages. */
  function buildSectionCards(path) {
    var box = $("section-cards");
    box.hidden = path !== DEFAULT;
    if (box.hidden || box.firstChild) return;
    box.innerHTML = "<h2>Browse the docs</h2><div class=\"sc-grid\">" + NAV.map(function (sec) {
      var first = sec.pages[0];
      return '<div class="sc-card"><a class="sc-head" href="#/' + escHtml(first.path) + '"><strong>' + escHtml(sec.title) +
        "</strong><span>" + sec.pages.length + (sec.pages.length === 1 ? " page" : " pages") + "</span></a><ul>" +
        sec.pages.slice(0, 5).map(function (p) { return '<li><a href="#/' + escHtml(p.path) + '">' + escHtml(p.title) + "</a></li>"; }).join("") +
        "</ul></div>";
    }).join("") + "</div>";
  }

  function scrollToAnchor(id) {
    if (!id) return;
    var el = document.getElementById(id);
    if (el) el.scrollIntoView({ block: "start" });
  }

  function buildPager(idx) {
    if (idx < 0) { $("pager").innerHTML = ""; return; }
    var prev = FLAT[idx - 1], next = FLAT[idx + 1], html = "";
    var arrowL = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 12H5M12 19l-7-7 7-7"/></svg>';
    var arrowR = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M12 5l7 7-7 7"/></svg>';
    html += prev ? '<a class="pager-link prev" href="#/' + escHtml(prev.path) + '"><span class="pager-dir">' + arrowL + "Previous</span><strong>" + escHtml(prev.title) + '</strong><em>' + escHtml(prev.section) + "</em></a>" : "<span></span>";
    html += next ? '<a class="pager-link next" href="#/' + escHtml(next.path) + '"><span class="pager-dir">Next' + arrowR + "</span><strong>" + escHtml(next.title) + '</strong><em>' + escHtml(next.section) + "</em></a>" : "<span></span>";
    $("pager").innerHTML = html;
  }

  /* ---------- table of contents with scroll spy ---------- */
  var tocHeadings = [], spyQueued = false;
  function buildToc(headings) {
    var toc = $("toc");
    tocHeadings = headings;
    toc.innerHTML = headings.map(function (h) {
      return '<li class="lvl' + h.level + '"><a href="#/' + escHtml(current) + "#" + escHtml(h.id) + '" data-id="' + escHtml(h.id) + '">' +
        escHtml(h.text) + "</a></li>";
    }).join("");
    document.querySelector(".toc").classList.toggle("empty", !headings.length);
    spy();
  }

  function spy() {
    spyQueued = false;
    var y = window.scrollY;
    $("toc-top").hidden = y < 400;
    if (!tocHeadings.length) return;
    var offset = 110, activeId = tocHeadings[0].id;
    for (var i = 0; i < tocHeadings.length; i++) {
      var el = document.getElementById(tocHeadings[i].id);
      if (el && el.getBoundingClientRect().top - offset <= 0) activeId = tocHeadings[i].id; else if (el) break;
    }
    if (window.innerHeight + y >= document.documentElement.scrollHeight - 4) activeId = tocHeadings[tocHeadings.length - 1].id;
    $("toc").querySelectorAll("a").forEach(function (a) { a.classList.toggle("active", a.getAttribute("data-id") === activeId); });
  }

  function onScroll() {
    if (!spyQueued) { spyQueued = true; requestAnimationFrame(spy); }
    document.body.classList.toggle("scrolled", window.scrollY > 4);
  }

  /* ---------- copy buttons ---------- */
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var ta = document.createElement("textarea");
      ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy") ? resolve() : reject(); } catch (e) { reject(e); }
      document.body.removeChild(ta);
    });
  }

  function wireCopy() {
    $("article").querySelectorAll(".copy").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var code = btn.closest(".code").querySelector("code").innerText;
        var label = btn.querySelector("span");
        copyText(code).then(function () {
          btn.classList.add("done");
          if (label) label.textContent = "Copied";
          setTimeout(function () { btn.classList.remove("done"); if (label) label.textContent = "Copy"; }, 1500);
        }, function () { if (label) label.textContent = "Press Ctrl+C"; });
      });
    });
  }

  /* ---------- search (command palette) ---------- */
  var INDEX = null;
  function buildIndex() {
    if (INDEX) return Promise.resolve(INDEX);
    return Promise.all(FLAT.map(function (p) {
      return fetchPage(p.path).then(function (md) {
        var sections = [], cur = { id: "", title: p.title, text: "" }, inCode = false;
        md.split("\n").forEach(function (l) {
          if (/^```/.test(l)) { inCode = !inCode; return; }
          if (!inCode && /^<!--/.test(l)) return;
          var m = inCode ? null : l.match(/^#{2,3}\s+(.*)$/);
          if (m) { sections.push(cur); cur = { id: window.FM.slug(m[1]), title: m[1].replace(/`/g, ""), text: "" }; }
          else if (!/^#\s/.test(l)) cur.text += " " + l.replace(/[`*|>#\[\]]/g, " ");
        });
        sections.push(cur);
        return sections.map(function (s) { return { page: p, id: s.id, title: s.title, text: s.text.replace(/\s+/g, " ") }; });
      }).catch(function () { return []; });
    })).then(function (all) { INDEX = [].concat.apply([], all); return INDEX; });
  }

  var ICON_PAGE = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/></svg>';
  var ICON_HASH = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M5 9h14M5 15h14M10 3 8 21M16 3l-2 18"/></svg>';

  function highlightTerms(s, terms) {
    var out = escHtml(s);
    terms.forEach(function (t) {
      if (t.length < 2) return;
      var re = new RegExp("(" + escHtml(t).replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + ")", "ig");
      out = out.replace(re, "<mark>$1</mark>");
    });
    return out;
  }

  function itemHtml(href, icon, crumb, title, snip, k, terms) {
    return '<a class="sr-item' + (k === 0 ? " sel" : "") + '" role="option" id="sr-' + k + '" aria-selected="' + (k === 0) + '" href="' + escHtml(href) + '">' +
      '<span class="sr-icon">' + icon + "</span><span class=\"sr-body\">" +
      '<span class="sr-page">' + escHtml(crumb) + "</span>" +
      '<span class="sr-title">' + highlightTerms(title, terms) + "</span>" +
      (snip ? '<span class="sr-snip">' + highlightTerms(snip, terms) + "</span>" : "") +
      '</span><span class="sr-enter" aria-hidden="true">&crarr;</span></a>';
  }

  var searchSeq = 0;
  function search(q) {
    var box = $("search-results"), seq = ++searchSeq;
    q = q.trim().toLowerCase();
    if (q.length < 2) {
      var html = '<div class="sr-group">Pages</div>' + FLAT.filter(function (p) { return !q || p.title.toLowerCase().indexOf(q) >= 0; })
        .slice(0, 10).map(function (p, k) { return itemHtml("#/" + p.path, ICON_PAGE, p.section, p.title, "", k, []); }).join("");
      box.innerHTML = html; syncActive();
      return;
    }
    buildIndex().then(function (idx) {
      if (seq !== searchSeq) return;
      var terms = q.split(/\s+/);
      var hits = idx.map(function (e) {
        var t = e.title.toLowerCase(), b = e.text.toLowerCase(), pt = e.page.title.toLowerCase(), score = 0;
        for (var i = 0; i < terms.length; i++) {
          var inT = t.indexOf(terms[i]) >= 0, inB = b.indexOf(terms[i]) >= 0, inP = pt.indexOf(terms[i]) >= 0;
          if (!inT && !inB && !inP) return null;
          score += (inT ? 10 : 0) + (inB ? 1 : 0) + (inP ? 5 : 0) + (t.indexOf(terms[i]) === 0 ? 4 : 0);
        }
        if (!e.id) score += 3;
        return { e: e, score: score };
      }).filter(Boolean).sort(function (a, b) { return b.score - a.score; }).slice(0, 10);
      if (!hits.length) { box.innerHTML = '<div class="sr-empty">No results for "<strong>' + escHtml(q) + '</strong>"</div>'; syncActive(); return; }
      box.innerHTML = hits.map(function (h, k) {
        var e = h.e, b = e.text, at = b.toLowerCase().indexOf(terms[0]);
        var snip = at < 0 ? b.slice(0, 100) : (at > 40 ? "..." : "") + b.slice(Math.max(0, at - 40), at + 80) + "...";
        return itemHtml("#/" + e.page.path + (e.id ? "#" + e.id : ""), e.id ? ICON_HASH : ICON_PAGE,
          e.page.section + (e.id ? " / " + e.page.title : ""), e.title, snip.trim(), k, terms);
      }).join("");
      syncActive();
    });
  }

  function syncActive() {
    var sel = $("search-results").querySelector(".sr-item.sel");
    if (sel) $("search").setAttribute("aria-activedescendant", sel.id); else $("search").removeAttribute("aria-activedescendant");
  }

  function moveSel(dir) {
    var items = $("search-results").querySelectorAll(".sr-item");
    if (!items.length) return;
    var k = Array.prototype.findIndex.call(items, function (a) { return a.classList.contains("sel"); });
    if (k >= 0) { items[k].classList.remove("sel"); items[k].setAttribute("aria-selected", "false"); }
    k = (k + dir + items.length) % items.length;
    items[k].classList.add("sel"); items[k].setAttribute("aria-selected", "true");
    items[k].scrollIntoView({ block: "nearest" });
    syncActive();
  }

  var lastFocus = null;
  function openPalette() {
    var pal = $("palette"), input = $("search");
    if (!pal.hidden) { input.select(); return; }
    lastFocus = document.activeElement;
    pal.hidden = false;
    document.body.classList.add("palette-open");
    input.value = "";
    search("");
    buildIndex();
    setTimeout(function () { input.focus(); }, 0);
  }

  function closePalette() {
    var pal = $("palette");
    if (pal.hidden) return;
    pal.hidden = true;
    document.body.classList.remove("palette-open");
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }

  function wireSearch() {
    var input = $("search"), box = $("search-results"), pal = $("palette");
    $("search-kbd").textContent = IS_MAC ? "\u2318K" : "Ctrl K";
    $("search-trigger").addEventListener("click", openPalette);
    input.addEventListener("input", function () { search(input.value); });
    input.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { e.preventDefault(); moveSel(1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); moveSel(-1); }
      else if (e.key === "Enter") {
        e.preventDefault();
        var sel = box.querySelector(".sr-item.sel");
        if (sel) { closePalette(); location.hash = sel.getAttribute("href"); }
      } else if (e.key === "Tab") { e.preventDefault(); moveSel(e.shiftKey ? -1 : 1); }
    });
    box.addEventListener("click", function (e) { if (e.target.closest(".sr-item")) closePalette(); });
    box.addEventListener("mousemove", function (e) {
      var it = e.target.closest(".sr-item");
      if (!it || it.classList.contains("sel")) return;
      box.querySelectorAll(".sr-item.sel").forEach(function (a) { a.classList.remove("sel"); a.setAttribute("aria-selected", "false"); });
      it.classList.add("sel"); it.setAttribute("aria-selected", "true"); syncActive();
    });
    pal.addEventListener("mousedown", function (e) { if (e.target === pal) closePalette(); });
    document.addEventListener("keydown", function (e) {
      var tag = document.activeElement && document.activeElement.tagName;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); if (pal.hidden) openPalette(); else closePalette(); }
      else if (e.key === "Escape") { if (!pal.hidden) closePalette(); else closeMenu(); }
      else if (e.key === "/" && pal.hidden && !/INPUT|TEXTAREA|SELECT/.test(tag || "")) { e.preventDefault(); openPalette(); }
    });
  }

  /* ---------- theme and mobile menu ---------- */
  function storedTheme() { try { return localStorage.getItem("epigram-theme"); } catch (e) { return null; } }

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

  function wireChrome() {
    var root = document.documentElement;
    $("theme-btn").addEventListener("click", function () {
      ripple($("theme-btn"), function () {
        var dark = root.classList.toggle("dark");
        try { localStorage.setItem("epigram-theme", dark ? "dark" : "light"); } catch (e) {}
        $("theme-btn").setAttribute("aria-pressed", String(dark));
      });
    });
    $("theme-btn").setAttribute("aria-pressed", String(root.classList.contains("dark")));
    var mq = window.matchMedia && matchMedia("(prefers-color-scheme: dark)");
    if (mq) {
      var follow = function (e) { if (!storedTheme()) { root.classList.toggle("dark", e.matches); $("theme-btn").setAttribute("aria-pressed", String(e.matches)); } };
      if (mq.addEventListener) mq.addEventListener("change", follow); else if (mq.addListener) mq.addListener(follow);
    }
    $("menu-btn").addEventListener("click", function () {
      var open = !document.body.classList.contains("menu-open");
      document.body.classList.toggle("menu-open", open);
      $("scrim").hidden = !open;
      $("menu-btn").setAttribute("aria-expanded", String(open));
    });
    $("scrim").addEventListener("click", closeMenu);
    $("toc-top").addEventListener("click", function () { window.scrollTo({ top: 0, behavior: "smooth" }); });
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onScroll, { passive: true });
  }

  function closeMenu() {
    document.body.classList.remove("menu-open");
    $("scrim").hidden = true;
    $("menu-btn").setAttribute("aria-expanded", "false");
  }

  /* ---------- boot ---------- */
  fetch("content/nav.json", { cache: "no-cache" }).then(function (r) { return r.json(); }).then(function (nav) {
    /* Section labels are shown in sentence case ("Getting started", "API reference"); acronyms keep their capitals. */
    nav.forEach(function (sec) {
      sec.title = String(sec.title).split(" ").map(function (w, k) { return k === 0 || w === w.toUpperCase() ? w : w.toLowerCase(); }).join(" ");
    });
    NAV = nav;
    nav.forEach(function (sec) { sec.pages.forEach(function (p) { FLAT.push({ path: p.path, title: p.title, section: sec.title }); }); });
    buildSidebar();
    wireSearch();
    wireChrome();
    window.addEventListener("hashchange", function () { render(parseHash()); });
    render(parseHash());
  }).catch(function () {
    $("article").innerHTML = "<h1>Could not load the docs</h1><p>Serve this folder over HTTP: <code>make docs</code>, then open http://localhost:3000.</p>";
  });
})();
