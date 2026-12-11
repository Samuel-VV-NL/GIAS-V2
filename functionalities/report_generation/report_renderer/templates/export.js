// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 The GIAS Authors
//
// index.html, the navigator of the folder package (#209, #212). A citation, a
// chapter's "all facts" link, a source chip or a reference opens the panel beside
// the report: #fact/<id> one fact, #topic/<key> a chapter's facts, #source/<id> one
// source's facts, #facts all. The links are in the address, so the browser's Back
// button and a link from outside (index.html#fact/F-...) work too.
// The facts come from data/index.js; a paper's highlighted text loads from its own
// folder (papers/<folder>/paper.js) the first time it is opened, so only opened
// papers sit in memory. Text from the data goes in as text, never as HTML; the one
// exception is a paper's highlighted text (#210), which the package built with
// markdown-it, raw HTML off, every value escaped.
(() => {
  const DATA = window.GIAS_DATA;
  if (!DATA) return;  // opened without its folder: index.html's own notice says so
  const panel = document.querySelector(".x-panel");
  const body = panel.querySelector(".x-panel__body");
  const ROUTE = /^#(fact|topic|source|facts)(?:\/(.*))?$/;
  const NARROW = matchMedia("(max-width: 60rem)");  // the panel is a sheet: no line
  const line = document.querySelector(".x-line"), path = line.querySelector("path"), dot = line.querySelector("circle");
  let target = null;  // what the open fact shows: its highlighted passage, record or quote
  // The link the reader clicked. Opening or closing the panel changes the report
  // column's width, so everything above reflows; this link stays where it was on
  // screen, also on Back/Forward (which the page handles itself, not the browser).
  let anchor = null;
  history.scrollRestoration = "manual";

  // Paper texts, loaded on demand: papers/<folder>/paper.js calls GIAS.paper(id, html).
  const texts = {}, waiting = {};
  window.GIAS = {
    paper(id, html) { texts[id] = html; (waiting[id] || []).forEach((w) => w.done()); delete waiting[id]; },
  };
  function loadPaper(id, done, fail) {
    if (id in texts) return done();
    const first = !waiting[id];
    (waiting[id] = waiting[id] || []).push({ done, fail });
    if (!first) return;
    const s = document.createElement("script");
    s.src = DATA.sources[id].folder + "paper.js";
    s.onerror = () => { (waiting[id] || []).forEach((w) => w.fail()); delete waiting[id]; s.remove(); };
    document.head.append(s);
  }

  const shown = (el) => el && el.isConnected && el.offsetParent !== null;
  function keepInView(change) {
    const top = shown(anchor) ? anchor.getBoundingClientRect().top : null;
    change();
    if (top !== null && shown(anchor)) window.scrollBy(0, anchor.getBoundingClientRect().top - top);
  }

  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined && v !== false) el.setAttribute(k, v);
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== "") el.append(kid);
    return el;
  }
  const topicLabel = (t) => DATA.topics[t] || t;
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

  // Why a fact is not counted: the fact view says it, and so does each "Not counted" list item.
  function whyNot(f, src) {
    if (f.status === "removed") return "Removed by the verifier";
    if (f.status === "dropped") return "Dropped (empty, a duplicate or a code default)";
    return src && src.type === "literature" ? "Kept by the verifier but not used (unticked, or its paper was not merged)"
                                             : "Not counted in this report";
  }
  const statusText = (f, src) => (f.counted ? "Counted in this report." : `${whyNot(f, src)}: not counted.`);

  function factView(id) {
    const f = DATA.facts[id];
    if (!f) return [h("h2", { class: "x-title" }, "Fact not found"), h("p", { class: "x-note" }, `This file holds no fact ${id}.`)];
    const src = DATA.sources[f.source] || { name: f.source, type: "", citation: "", url: "" };
    const paper = src.type === "literature";
    return [
      // stays at the top while the paper scrolls under it
      h("div", { class: "x-head" },
        h("p", { class: "x-kind" }, paper ? `${src.upload ? "Paper you uploaded" : "Paper"}${f.page ? `, page ${f.page}` : ""}`
                                          : `Database record${src.retrieved ? `, retrieved ${src.retrieved}` : ""}`),
        h("h2", { class: "x-title" }, src.name),
        src.citation && src.citation !== src.name ? h("p", { class: "x-ref" }, src.citation) : null,
        h("p", { class: "x-actions" },
          h("a", { href: f.at }, paper ? "Open the paper's page" : "Open the database page"), " ",
          src.url ? h("a", { href: src.url, target: "_blank", rel: "noopener" }, paper ? "Open at the publisher" : `Open on ${src.name.split(" ")[0]}`) : null),
        h("p", { class: "x-status" }, h("code", {}, id), " ", statusText(f, src))),
      h("p", { class: "x-field" }, `${topicLabel(f.topic)}: ${f.field || "value"}`),
      paper ? paperEvidence(f) : recordEvidence(f),
      h("p", { class: "x-more" },
        h("a", { href: `#topic/${f.topic}` }, `All facts in ${topicLabel(f.topic)}`), " ",
        h("a", { href: `#source/${f.source}` }, `All facts from ${src.name}`)),
    ];
  }

  // A paper fact: the paper's own text, scrolled to the passage, highlighted from
  // its stored char positions (never searched). Without full text (licence), or
  // when the passage has no position, the passage as stored, saying why. The text
  // itself fills the slot once its paper.js has loaded (fillPaper).
  function paperEvidence(f) {
    const quote = h("blockquote", { class: "x-quote", "data-target": "" }, f.quote || f.value);
    if (!DATA.texts.includes(f.source)) {
      return [quote, h("p", { class: "x-note" }, "The paper's full text is not in this package (its licence is unknown): this is the passage as GIAS extracted it.")];
    }
    const slot = h("div", { class: "x-paper", "data-paper": "" }, h("p", { class: "x-note" }, "Opening the paper…"));
    if (f.placed) return [slot];
    return [h("p", { class: "x-note x-unplaced" }, "GIAS could not place this passage in the paper's text, so here it is as stored:"), quote, slot];
  }

  // The paper's text into its slot, then its passage in focus; a missing folder named.
  function fillPaper(id) {
    const f = DATA.facts[id];
    loadPaper(f.source, () => {
      const slot = body.querySelector("[data-paper]");
      if (!slot || location.hash !== `#fact/${id}`) return;  // the reader moved on
      slot.innerHTML = texts[f.source];  // built by the package: markdown-it, raw HTML off, escaped
      focusFact(id);
      showTarget();
    }, () => {
      const slot = body.querySelector("[data-paper]");
      if (!slot) return;
      const folder = DATA.sources[f.source].folder;
      slot.replaceWith(h("p", { class: "x-note x-unplaced" }, `This paper's folder (${folder}) is missing: keep the package folder together. The passage, as GIAS extracted it:`),
                       h("blockquote", { class: "x-quote", "data-target": "" }, f.quote || f.value));
      focusFact(id);
      showTarget();
    });
  }

  // A database fact: the record at the reply's JSON pointer, as received.
  function recordEvidence(f) {
    const cell = (v) => (v !== null && typeof v === "object" ? JSON.stringify(v) : String(v ?? ""));
    const r = f.record;
    const shown = r !== null && typeof r === "object" && !Array.isArray(r)
      ? h("table", { class: "x-record", "data-target": "" },
          Object.entries(r).filter(([, v]) => v !== null && v !== "" && !(Array.isArray(v) && !v.length))
            .map(([k, v]) => h("tr", {}, h("th", {}, k.replace(/_/g, " ")), h("td", {}, cell(v)))))
      : h("p", { class: "x-value", "data-target": "" }, Array.isArray(r) ? r.map(cell).join("; ") : cell(r ?? f.value));
    return [shown, f.locator ? h("p", { class: "x-note" }, "Where in the reply: ", h("code", {}, f.locator)) : null];
  }

  // After a fact view is in place: mark its passage, fade the others, scroll to it.
  function focusFact(id) {
    const paper = body.querySelector("[data-paper]");
    target = body.querySelector("[data-target]");
    if (paper) {
      paper.querySelectorAll("mark").forEach((m) => { if ((m.dataset.facts || "").split(" ").includes(id)) m.classList.add("on"); });
      if (paper.querySelector("mark.on")) { paper.classList.add("focus"); target = paper.querySelector("mark.on"); }
      if (window.giasStackTags) giasStackTags(paper);
    }
  }

  // Scroll the panel to the evidence, and again once its layout has settled (the
  // panel has just appeared, so the first measurement can be off; a background tab
  // runs no animation frame until it is shown), then draw the line.
  function showTarget() {
    const place = () => {
      const head = body.querySelector(".x-head")?.offsetHeight || 0;
      if (target) body.scrollTop += target.getBoundingClientRect().top - body.getBoundingClientRect().top - head - 48;
    };
    place();
    drawLine(false);
    requestAnimationFrame(() => { place(); drawLine(true); });
    // the paper's serif may still be loading the first time: text reflows when it lands
    document.fonts.ready.then(() => { place(); drawLine(false); });
  }
  // Load the paper text's face now, so the first paper opened does not reflow.
  document.fonts.load("400 16px Newsreader").catch(() => {});

  // The line from the citation (in the report's margin) to its evidence in the panel.
  function drawLine(animate) {
    const show = !panel.hidden && !NARROW.matches && target && target.isConnected && shown(anchor)
      && !panel.contains(anchor);
    if (!show) { path.setAttribute("d", ""); dot.setAttribute("r", 0); return; }
    const a = anchor.getBoundingClientRect(), page = anchor.closest(".page")?.getBoundingClientRect() || a;
    const t = target.getBoundingClientRect(), b = body.getBoundingClientRect();
    // the citation counts as on screen against the panel's own edges; the sticky
    // header only limits where the line may end (#226)
    if (a.bottom < b.top || a.top > b.bottom) { path.setAttribute("d", ""); dot.setAttribute("r", 0); return; }
    const p = { left: b.left, bottom: b.bottom, top: b.top + (body.querySelector(".x-head")?.offsetHeight || 0) };
    const x1 = Math.min(page.right + 8, p.left - 8), y1 = a.top + a.height / 2;
    const x2 = Math.max(p.left + 6, t.left - 4);
    const y2raw = t.top + Math.min(t.height, 24) / 2, y2 = Math.max(p.top + 8, Math.min(p.bottom - 8, y2raw));
    const mid = (x1 + x2) / 2;
    path.setAttribute("d", `M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2},${y2}`);
    path.classList.toggle("off", y2 !== y2raw);  // the passage is scrolled out of the panel: dashed
    dot.setAttribute("cx", x1); dot.setAttribute("cy", y1); dot.setAttribute("r", 4);
    if (animate && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      const len = path.getTotalLength();
      path.animate([{ strokeDasharray: `${len}`, strokeDashoffset: `${len}` }, { strokeDasharray: `${len}`, strokeDashoffset: "0" }],
                   { duration: 450, easing: "ease-out" });
    }
  }
  addEventListener("scroll", () => drawLine(false), { passive: true });
  body.addEventListener("scroll", () => drawLine(false), { passive: true });
  addEventListener("resize", () => { if (window.giasStackTags) giasStackTags(body); drawLine(false); });

  function listView(kind, key) {
    const all = Object.entries(DATA.facts).filter(([, f]) => kind === "facts" || (kind === "topic" ? f.topic === key : f.source === key));
    const title = kind === "topic" ? topicLabel(key) : kind === "source" ? (DATA.sources[key] || { name: key }).name : "All facts";
    const counted = all.filter(([, f]) => f.counted), rest = all.filter(([, f]) => !f.counted);
    const groupKey = kind === "topic" ? (f) => f.field || "other" : (f) => topicLabel(f.topic);
    const nSources = new Set(counted.map(([, f]) => f.source)).size;
    function groups(rows) {
      const by = new Map();
      for (const row of rows) { const g = groupKey(row[1]); if (!by.has(g)) by.set(g, []); by.get(g).push(row); }
      return [...by.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([g, items]) => [
        h("h3", { class: "x-group" }, g),
        h("ul", { class: "x-facts" }, items.map(([id, f]) => {
          const src = DATA.sources[f.source] || { name: f.source };
          const text = f.value.length > 220 ? `${f.value.slice(0, 219)}…` : f.value;
          return h("li", {}, h("a", { href: `#fact/${id}` }, text || id), " ",
                   h("span", { class: "x-src" }, `${src.name}${f.page ? `, p. ${f.page}` : ""}`),
                   f.counted ? null : [" ", h("span", { class: "x-why" }, `— ${whyNot(f, src)}`)]);
        })),
      ]);
    }
    return [
      h("p", { class: "x-kind" }, kind === "topic" ? "Chapter" : kind === "source" ? "Source" : "Every fact in this report"),
      h("h2", { class: "x-title" }, title),
      h("p", { class: "x-note" }, `${plural(counted.length, "fact")} counted in this report${kind === "source" ? "" : `, from ${plural(nSources, "source")}`}.`
        + (rest.length ? ` ${rest.length} more listed after, not counted, each saying why.` : "")),
      groups(counted),
      rest.length ? [h("h3", { class: "x-group x-group--out" }, `Not counted (${rest.length})`), groups(rest)] : null,
    ];
  }

  // Two views (#211): the overview (no address, or #overview) and the report
  // (everything else, the panel included). Switching keeps the address the truth,
  // so Back/Forward moves between them.
  function view() {
    const overview = !location.hash || location.hash === "#overview";
    const was = document.body.classList.contains("x-on-overview");
    document.body.classList.toggle("x-on-overview", overview);
    document.querySelectorAll(".x-views a").forEach((a) => a.toggleAttribute("aria-current", (a.dataset.view === "overview") === overview));
    if (overview !== was) {  // the view changed: its target was hidden when the browser scrolled
      const el = !overview && location.hash && document.getElementById(decodeURIComponent(location.hash.slice(1)));
      if (overview || location.hash === "#report") window.scrollTo(0, 0);
      else if (el) el.scrollIntoView();
    }
  }

  function open(hash) {
    const m = ROUTE.exec(decodeURIComponent(hash));
    if (!m) return false;
    body.replaceChildren(...[m[1] === "fact" ? factView(m[2]) : listView(m[1], m[2])].flat(Infinity).filter(Boolean));
    keepInView(() => { panel.hidden = false; document.body.classList.add("x-open"); });
    body.scrollTop = 0;
    target = null;
    if (m[1] === "fact") focusFact(m[2]);
    body.focus({ preventScroll: true });
    showTarget();
    if (m[1] === "fact" && body.querySelector("[data-paper]")) fillPaper(m[2]);
    return true;
  }

  function close() {
    keepInView(() => { panel.hidden = true; document.body.classList.remove("x-open"); });
    target = null;
    drawLine(false);
    document.querySelectorAll(".x-on").forEach((a) => a.classList.remove("x-on"));
    if (ROUTE.test(decodeURIComponent(location.hash))) history.pushState(null, "", location.pathname + location.search);
  }

  // The link that opened the panel stays marked while it is open.
  document.addEventListener("click", (e) => {
    const a = e.target.closest("a[href^='#']");
    if (!a || !ROUTE.test(decodeURIComponent(a.getAttribute("href")))) return;
    document.querySelectorAll(".x-on").forEach((x) => x.classList.remove("x-on"));
    if (!panel.contains(a)) {
      // a citation on the overview opens the report at the same citation, so the
      // line and the reader's place belong to the report
      const twin = a.closest(".x-overview") && document.querySelector(`.page a.cite[href="${CSS.escape(a.getAttribute("href"))}"]`);
      anchor = twin || a;
      anchor.classList.add("x-on");
      if (twin) { pendingScroll = twin; }
    }
    if (a.getAttribute("href") === location.hash) { e.preventDefault(); open(location.hash); }
  });
  let pendingScroll = null;
  addEventListener("hashchange", () => {
    view();
    if (pendingScroll) { pendingScroll.scrollIntoView({ block: "center" }); pendingScroll = null; }
    if (!open(location.hash)) close();
  });
  view();

  panel.querySelector(".x-close").addEventListener("click", close);
  addEventListener("keydown", (e) => { if (e.key === "Escape" && !panel.hidden) close(); });
  if (location.hash) open(location.hash);

})();
