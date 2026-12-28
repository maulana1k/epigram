/* epigram landing page: theme toggle, announcement bar, first-screen hero, nav submenus, main features, code panel, agent session, Studio switch, copy buttons. No dependencies. */
(function () {
  "use strict";

  var root = document.documentElement;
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

  var themeBtn = document.getElementById("theme-btn");
  if (themeBtn) {
    themeBtn.setAttribute("aria-pressed", String(root.classList.contains("dark")));
    themeBtn.addEventListener("click", function () {
      ripple(themeBtn, function () {
        var dark = root.classList.toggle("dark");
        try { localStorage.setItem("epigram-theme", dark ? "dark" : "light"); } catch (e) {}
        themeBtn.setAttribute("aria-pressed", String(dark));
      });
    });
  }

  /* announcement bar: dismissal is remembered for this exact message, so a new message shows again */
  var bar = document.getElementById("announce"), barX = document.getElementById("announce-x");
  if (bar && barX) barX.addEventListener("click", function () {
    bar.hidden = true; chrome();
    try { localStorage.setItem("epigram-announce-dismissed", document.getElementById("announce-msg").textContent.trim()); } catch (e) {}
  });

  /* The hero fills the first screen: --chrome is the height of the banner and the nav above it, measured again when
     either changes size and when the banner is dismissed. */
  var mainEl = document.getElementById("main");
  function chrome() { if (mainEl) root.style.setProperty("--chrome", Math.round(mainEl.getBoundingClientRect().top + window.scrollY) + "px"); }
  chrome();
  if ("ResizeObserver" in window) [bar, document.getElementById("nav")].forEach(function (el) { if (el) new ResizeObserver(chrome).observe(el); });
  else window.addEventListener("resize", chrome);

  var still = !!window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

  /* Motion. Nothing here runs per frame: observers only flip classes, CSS does the moving. */
  if ("IntersectionObserver" in window) {
    /* looping animations pause while their element is off screen */
    var pauser = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) { e.target.classList.toggle("paused", !e.isIntersecting); });
    });
    document.querySelectorAll(".tile, .loom, #hero-art").forEach(function (el) { pauser.observe(el); });

  }

  /* tab keys: arrows move to the next or previous tab (wrapping), Home and End to the first and last; -1 for other keys */
  function keyStep(e, i, n, vertical) {
    var k = e.key;
    if (k === "Home") return 0;
    if (k === "End") return n - 1;
    if (k === "ArrowRight" || (vertical && k === "ArrowDown")) return (i + 1) % n;
    if (k === "ArrowLeft" || (vertical && k === "ArrowUp")) return (i + n - 1) % n;
    return -1;
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var ta = document.createElement("textarea");
      ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      try { if (document.execCommand("copy")) resolve(); else reject(); } catch (e) { reject(e); }
      document.body.removeChild(ta);
    });
  }

  /* Code panels. The code stands still; only the marked lines, the ones that matter, type in. Typing toggles visibility
     only, so nothing reflows. A run takes the same short time however long the lines are. */
  function marked(pane) {
    var cells = [];
    [].forEach.call(pane.querySelectorAll("mark"), function (mark) {
      var walker = document.createTreeWalker(mark, NodeFilter.SHOW_TEXT), n, nodes = [];
      while ((n = walker.nextNode())) nodes.push(n);
      nodes.forEach(function (node) {
        var rest = document.createElement("span"), shown = document.createTextNode(node.nodeValue);
        rest.className = "tw-rest";
        node.parentNode.insertBefore(shown, node); node.parentNode.replaceChild(rest, node);
        cells.push({ shown: shown, rest: rest, text: shown.nodeValue });
      });
    });
    var total = cells.reduce(function (a, c) { return a + c.text.length; }, 0);
    return { total: total, set: function (count) {
      cells.forEach(function (c) {
        var k = Math.max(0, Math.min(c.text.length, count));
        c.shown.nodeValue = c.text.slice(0, k); c.rest.textContent = c.text.slice(k);
        count -= c.text.length;
      });
    } };
  }
  var TICK = 24, TICKS = 26;                               /* about 0.6 s for the marked lines of one pane */

  /* One file: three tabs. The marked lines type in, then the result appears piece by piece (".tk"). It runs once when
     the panel comes into view and once per change of tab; picking the open tab again does nothing. */
  var play = document.getElementById("play");
  if (play) (function () {
    var tabs = [].slice.call(play.querySelectorAll('[role="tab"]'));
    var panes = tabs.map(function (t) { return document.getElementById(t.getAttribute("aria-controls")); });
    var plain = panes.map(function (p) { return p.querySelector("code").textContent; });
    var lines = panes.map(marked), timer = 0, current = 0, started = false;
    function setOut(i, count) {
      [].forEach.call(panes[i].querySelectorAll(".tk"), function (el, k) { el.classList.toggle("tk-off", k >= count); });
    }
    function run(i) {
      clearInterval(timer);
      var total = lines[i].total, tks = panes[i].querySelectorAll(".tk").length;
      if (still) return;
      var typed = 0, shown = 0, wait = 0, by = Math.max(1, Math.ceil(total / TICKS));
      lines[i].set(0); setOut(i, 0);
      timer = setInterval(function () {
        if (typed < total) { typed += by; lines[i].set(typed); return; }
        if (wait++ % 3) return;                            /* result pieces arrive a little more slowly */
        if (shown < tks) setOut(i, ++shown); else clearInterval(timer);
      }, TICK);
    }
    function select(i, focus) {
      if (focus) tabs[i].focus();
      if (i === current) return;
      lines[current].set(lines[current].total); setOut(current, Infinity);
      current = i; started = true;
      tabs.forEach(function (t, k) {
        t.setAttribute("aria-selected", String(k === i)); t.tabIndex = k === i ? 0 : -1;
        panes[k].hidden = k !== i; panes[k].classList.toggle("on", k === i);
      });
      run(i);
    }
    tabs.forEach(function (t, i) {
      t.addEventListener("click", function () { select(i); });
      t.addEventListener("keydown", function (e) {
        var k = keyStep(e, i, tabs.length, false); if (k < 0) return;
        e.preventDefault(); select(k, true);
      });
    });
    if (!still && "IntersectionObserver" in window) {
      lines[0].set(0); setOut(0, 0);
      var once = new IntersectionObserver(function (entries) {
        if (!entries[0].isIntersecting) return;
        once.disconnect(); if (!started) { started = true; run(current); }
      }, { threshold: 0.25 });
      once.observe(play);
    }
    var copyBtn = document.getElementById("play-copy");
    if (copyBtn) copyBtn.addEventListener("click", function () {
      function done(label) { copyBtn.textContent = label; setTimeout(function () { copyBtn.textContent = "Copy"; }, 1500); }
      copyText(plain[current]).then(function () { done("Copied"); }, function () { done("Copy failed"); });
    });
  })();

  /* Main features. The marked lines of the open tab type in once. The panel moves to the next tab by itself until a tab
     is picked, and waits while it is off screen or under the pointer or focus. Picking the open tab again does not
     replay it. With reduced motion everything is shown at once and nothing advances. */
  var feat = document.getElementById("feat");
  if (feat) (function () {
    var tabs = [].slice.call(feat.querySelectorAll('[role="tab"]'));
    var panes = tabs.map(function (t) { return document.getElementById(t.getAttribute("aria-controls")); });
    var lines = panes.map(marked);
    var timer = 0, next = 0, current = 0, auto = !still && "IntersectionObserver" in window, visible = false, running = false, held = false, started = false;
    function later() {                                     /* after the lines are typed: wait, then the next tab */
      clearTimeout(next);
      if (auto && visible && !held && !running) next = setTimeout(function () { select((current + 1) % tabs.length); }, 6000);
    }
    function stop() { clearInterval(timer); clearTimeout(next); running = false; feat.classList.remove("busy"); }
    function run(i) {
      stop(); started = true;
      var total = lines[i].total, typed = 0, by = Math.max(1, Math.ceil(total / TICKS));
      if (still || !total) { later(); return; }
      running = true; lines[i].set(0); feat.classList.add("busy");
      timer = setInterval(function () {
        typed += by; lines[i].set(typed);
        if (typed >= total) { stop(); later(); }
      }, TICK);
    }
    /* the tab row scrolls sideways where the tabs do not fit: show which side has more, and keep the active tab in
       view by moving the row only, never the page */
    var bar = feat.querySelector(".feat-bar"), row = feat.querySelector(".feat-tabs");
    function edges() {
      bar.classList.toggle("more-l", row.scrollLeft > 2);
      bar.classList.toggle("more-r", row.scrollLeft + row.clientWidth < row.scrollWidth - 2);
    }
    function reveal(i, jump) {
      if (row.scrollWidth <= row.clientWidth) return;
      var x = tabs[i].offsetLeft - (row.clientWidth - tabs[i].offsetWidth) / 2;
      row.scrollTo({ left: x, behavior: still || jump ? "auto" : "smooth" });
    }
    row.addEventListener("scroll", edges, { passive: true });
    row.addEventListener("touchstart", function () { auto = false; clearTimeout(next); }, { passive: true });   /* browsing the tabs by hand */
    if ("ResizeObserver" in window) new ResizeObserver(function () { edges(); reveal(current, true); }).observe(row);
    edges();
    function select(i, focus) {
      if (focus) tabs[i].focus({ preventScroll: true });
      if (i === current) return;
      lines[current].set(lines[current].total);
      current = i;
      tabs.forEach(function (t, k) {
        t.setAttribute("aria-selected", String(k === i)); t.tabIndex = k === i ? 0 : -1;
        panes[k].hidden = k !== i; panes[k].classList.toggle("on", k === i);
      });
      reveal(i);
      run(i);
    }
    tabs.forEach(function (t, i) {
      t.addEventListener("click", function () { auto = false; clearTimeout(next); select(i); });
      t.addEventListener("keydown", function (e) {
        var k = keyStep(e, i, tabs.length, false); if (k < 0) return;
        e.preventDefault(); auto = false; clearTimeout(next); select(k, true);
      });
    });
    function hold(v) { return function () { held = v; later(); }; }
    feat.addEventListener("pointerenter", hold(true)); feat.addEventListener("pointerleave", hold(false));
    feat.addEventListener("focusin", hold(true)); feat.addEventListener("focusout", hold(false));
    if (auto) { lines[0].set(0); feat.classList.add("busy"); }
    if (auto) new IntersectionObserver(function (entries) {
      visible = entries[0].isIntersecting;
      if (visible && !started) run(current); else later();
    }, { threshold: 0.2 }).observe(feat);
  })();

  /* Works with your agent: one session window, a tab per tool. The transcript runs step by step: a command or an edit
     appears whole with a small spinner while it works, then its result follows. Lines only toggle visibility, so nothing
     reflows. It starts when the window first comes into view, runs again when another tool is picked, and moves to the
     next tool a few seconds after it finishes, while on screen and not under the pointer or focus; picking a tab stops
     that. The command box beside it follows the tool. With reduced motion every transcript is simply shown. */
  var sess = document.getElementById("sess");
  if (sess) (function () {
    var tabs = [].slice.call(sess.querySelectorAll('[role="tab"]'));
    var panes = tabs.map(function (t) { return document.getElementById(t.getAttribute("aria-controls")); });
    var cmd = document.getElementById("sess-cmd");
    var lines = panes.map(function (p) { return [].slice.call(p.querySelectorAll(".ln")); });
    var current = 0, timer = 0, auto = !still && "IntersectionObserver" in window, seen = false, held = false, started = false, done = true;
    function works(l) { return l.querySelector(".ty") ? (/check$/.test(l.textContent) ? 620 : 420) : l.classList.contains("act") ? 420 : 0; }
    function later() {                                     /* after a finished transcript: wait, then the next tool */
      clearTimeout(timer);
      if (auto && seen && !held && done) timer = setTimeout(function () { select((current + 1) % tabs.length); }, 4000);
    }
    function run(i) {
      clearTimeout(timer);
      if (still) return;
      var ls = lines[i], n = 0;
      done = false; started = true;
      ls.forEach(function (l) { l.classList.add("off"); l.classList.remove("run"); });
      (function step() {
        if (n) ls[n - 1].classList.remove("run");
        if (n >= ls.length) { done = true; later(); return; }
        var l = ls[n++], ms = works(l);
        l.classList.remove("off"); l.classList.toggle("run", ms > 0);
        timer = setTimeout(step, ms || 70);
      })();
    }
    function select(i, focus) {
      if (focus) tabs[i].focus();
      if (i === current) return;
      lines[current].forEach(function (l) { l.classList.remove("off", "run"); });
      current = i;
      tabs.forEach(function (t, k) {
        t.setAttribute("aria-selected", String(k === i)); t.tabIndex = k === i ? 0 : -1;
        panes[k].hidden = k !== i;
      });
      cmd.textContent = panes[i].getAttribute("data-cmd");
      run(i);
    }
    function pick(i, focus) { auto = false; if (done) clearTimeout(timer); select(i, focus); }
    tabs.forEach(function (t, i) {
      t.addEventListener("click", function () { pick(i); });
      t.addEventListener("keydown", function (e) {
        var k = keyStep(e, i, tabs.length, false); if (k < 0) return;
        e.preventDefault(); pick(k, true);
      });
    });
    function hold(v) { return function () { held = v; if (!done) return; if (v) clearTimeout(timer); else later(); }; }
    sess.addEventListener("pointerenter", hold(true)); sess.addEventListener("pointerleave", hold(false));
    sess.addEventListener("focusin", hold(true)); sess.addEventListener("focusout", hold(false));
    if (!still && "IntersectionObserver" in window) {
      lines[0].forEach(function (l) { l.classList.add("off"); });
      new IntersectionObserver(function (e) {
        seen = e[0].isIntersecting;
        if (seen && !started) run(current); else if (done) later();
      }, { threshold: 0.3 }).observe(sess);
    }
  })();

  /* Studio switch: the list beside the capture. One bar slides to the picked item and the captures
     crossfade. It moves on by itself every 5 s while the section is on screen, waits while the pointer or focus is on it, and stops for
     good once a tab is picked. With reduced motion it only switches, at once, when asked. */
  var studioTabs = document.getElementById("studio-tabs"), shot = document.getElementById("shot");
  if (studioTabs && shot) (function () {
    var tabs = [].slice.call(studioTabs.querySelectorAll('[role="tab"]'));
    var frames = tabs.map(function (t) { return shot.querySelector('.shot-frame[data-shot="' + t.getAttribute("data-shot") + '"]'); });
    var current = 0, auto = !still && "IntersectionObserver" in window, seen = false, held = false, timer = 0, EVERY = 5000;
    function pill() {
      var t = tabs[current];
      studioTabs.style.setProperty("--y", (t.offsetTop + 8) + "px"); studioTabs.style.setProperty("--h", (t.offsetHeight - 16) + "px");   /* beside the label */
    }
    function tick() {                                        /* (re)start the wait and its progress line, or clear both */
      clearTimeout(timer); studioTabs.classList.remove("auto");
      if (!auto || !seen || held) return;
      void studioTabs.offsetWidth; studioTabs.classList.add("auto");
      timer = setTimeout(function () { select((current + 1) % tabs.length); }, EVERY);
    }
    function select(i, focus) {
      if (i !== current) {
        var next = frames[i], prev = frames[current];
        prev.classList.remove("on"); prev.setAttribute("aria-hidden", "true");
        next.classList.add("on"); next.removeAttribute("aria-hidden");
      }
      current = i;
      tabs.forEach(function (t, k) { t.setAttribute("aria-selected", String(k === i)); t.tabIndex = k === i ? 0 : -1; });
      shot.setAttribute("aria-labelledby", tabs[i].id);
      pill(); if (focus) tabs[i].focus();
      tick();
    }
    tabs.forEach(function (t, i) {
      t.addEventListener("click", function () { auto = false; select(i); });
      t.addEventListener("keydown", function (e) {
        var k = keyStep(e, i, tabs.length, true); if (k < 0) return;
        e.preventDefault(); auto = false; select(k, true);
      });
    });
    function hold(v) { return function () { held = v; tick(); }; }
    studioTabs.addEventListener("pointerenter", hold(true)); studioTabs.addEventListener("pointerleave", hold(false));
    studioTabs.addEventListener("focusin", hold(true)); studioTabs.addEventListener("focusout", hold(false));
    studioTabs.style.setProperty("--every", EVERY + "ms");
    pill();
    if ("ResizeObserver" in window) new ResizeObserver(pill).observe(studioTabs);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(pill);
    if (auto) new IntersectionObserver(function (e) { seen = e[0].isIntersecting; tick(); }, { threshold: 0.3 }).observe(shot);
  })();

  /* icon copy buttons: copy the command on their line */
  document.querySelectorAll(".copy-ic").forEach(function (btn) {
    btn.addEventListener("click", function () {
      function done(label, ok) {
        btn.classList.toggle("ok", ok); btn.title = label; btn.setAttribute("aria-label", label);
        setTimeout(function () { btn.classList.remove("ok"); btn.title = "Copy"; btn.setAttribute("aria-label", "Copy"); }, 1500);
      }
      copyText(btn.parentNode.querySelector("code").textContent).then(function () { done("Copied", true); }, function () { done("Copy failed", false); });
    });
  });

  /* Nav submenus: the bar itself opens. A full-width sheet under it grows to the height of the hovered or focused item's
     pane, after a short intent delay, and closes after a grace delay. Moving along the bar changes the height and fades
     the panes. The links line up with the first item of the bar. Off under 760 px. */
  var sub = document.getElementById("sub"), navEl = document.getElementById("nav");
  if (sub && navEl) (function () {
    var tops = [].slice.call(navEl.querySelectorAll("a[data-sub]"));
    var panes = tops.map(function (t) { return document.getElementById(t.getAttribute("data-sub")); });
    var openI = -1, tOpen = 0, tClose = 0;
    function narrow() { return window.innerWidth < 760; }
    function place(i) {
      sub.style.setProperty("--x", Math.round(tops[0].getBoundingClientRect().left - navEl.getBoundingClientRect().left) + "px");
      sub.style.height = panes[i].offsetHeight + "px";
    }
    function open(i) {
      clearTimeout(tOpen); clearTimeout(tClose);
      if (narrow() || i === openI) return;
      place(i);
      openI = i;
      panes.forEach(function (p, k) { p.classList.toggle("on", k === i); });
      tops.forEach(function (t, k) { t.setAttribute("aria-expanded", String(k === i)); });
      sub.classList.add("open"); navEl.classList.add("open");
    }
    function close() {
      clearTimeout(tOpen); clearTimeout(tClose);
      if (openI < 0) return;
      openI = -1; sub.classList.remove("open"); navEl.classList.remove("open"); sub.style.height = "";
      tops.forEach(function (t) { t.setAttribute("aria-expanded", "false"); });
    }
    function later(fn, ms) { return setTimeout(fn, ms); }
    function links(i) { return [].slice.call(panes[i].querySelectorAll("a")); }
    tops.forEach(function (t, i) {
      t.addEventListener("pointerenter", function (e) {
        if (e.pointerType === "touch") return;
        clearTimeout(tClose); clearTimeout(tOpen);
        tOpen = later(function () { open(i); }, openI < 0 ? 100 : 40);
      });
      t.addEventListener("pointerleave", function (e) {
        if (e.pointerType === "touch") return;
        clearTimeout(tOpen); tClose = later(close, 180);
      });
      t.addEventListener("focus", function () { if (t.matches(":focus-visible")) open(i); });
      t.addEventListener("click", function (e) {           /* touch: the first tap opens, the second follows the link */
        if (narrow() || openI === i) return;
        if (e.detail === 0 || t.dataset.touch === "1") { e.preventDefault(); open(i); if (e.detail === 0) links(i)[0].focus(); }
      });
      t.addEventListener("pointerdown", function (e) { t.dataset.touch = e.pointerType === "touch" ? "1" : ""; });
      t.addEventListener("keydown", function (e) {
        if (narrow()) return;
        if (e.key === "ArrowDown" || e.key === " " || e.key === "Enter") { e.preventDefault(); open(i); links(i)[0].focus(); }
        else if (e.key === "Tab" && !e.shiftKey && openI === i) { e.preventDefault(); links(i)[0].focus(); }
        else if (e.key === "Escape") close();
      });
      panes[i].addEventListener("keydown", function (e) {
        var ls = links(i), k = ls.indexOf(document.activeElement);
        if (e.key === "Escape") { e.preventDefault(); close(); t.focus(); }
        else if (e.key === "ArrowDown" && k >= 0) { e.preventDefault(); ls[(k + 1) % ls.length].focus(); }
        else if (e.key === "ArrowUp" && k >= 0) { e.preventDefault(); ls[(k + ls.length - 1) % ls.length].focus(); }
        else if (e.key === "Tab" && e.shiftKey && k === 0) { e.preventDefault(); t.focus(); }
        else if (e.key === "Tab" && !e.shiftKey && k === ls.length - 1) {
          e.preventDefault(); close();
          (tops[i + 1] || document.getElementById("theme-btn") || t).focus();
        }
      });
    });
    sub.addEventListener("pointerenter", function () { clearTimeout(tClose); });
    sub.addEventListener("pointerleave", function (e) { if (e.pointerType !== "touch") tClose = later(close, 180); });
    navEl.addEventListener("focusout", function (e) { if (!navEl.contains(e.relatedTarget)) close(); });
    document.addEventListener("pointerdown", function (e) { if (openI >= 0 && !navEl.contains(e.target)) close(); });
    window.addEventListener("resize", function () { if (openI >= 0) { if (narrow()) close(); else place(openI); } });
  })();

  /* copy buttons: copy the code of the snippet they sit in, one line per code element */
  document.querySelectorAll("[data-copy]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var text = [].map.call(btn.closest(".snip").querySelectorAll("code"), function (c) { return c.textContent; }).join("\n");
      function done(label) { btn.textContent = label; setTimeout(function () { btn.textContent = "Copy"; }, 1500); }
      copyText(text).then(function () { done("Copied"); }, function () { done("Copy failed"); });
    });
  });
})();
