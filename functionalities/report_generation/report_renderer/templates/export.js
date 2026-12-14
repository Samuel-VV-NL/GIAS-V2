// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 The GIAS Authors
//
// index.html, the navigator of the folder package (#209, #212). Four views:
// #overview, #report, #sources (each source's folder and files) and #facts (every
// fact, filterable). A citation, a chapter's "all facts" link, a source chip or a
// reference opens the panel beside the view: #fact/<id> one fact, #topic/<key> a
// chapter's facts, #source/<id> one source's facts. The links are in the address,
// so the browser's Back button and a link from outside (index.html#fact/F-...) work too.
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
  const ROUTE = /^#(fact|topic|source)\/(.*)$/;
  const VIEWS = ["overview", "report", "sources", "facts"];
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
  // The Facts view's status filter: counted, or which reason it is left out.
  function statusKey(f, src) {
    if (f.counted) return "counted";
    if (f.status === "removed" || f.status === "dropped") return f.status;
    return "unused";
  }

  function factView(id) {
    const f = DATA.facts[id];
    if (!f) return [h("h2", { class: "x-title" }, "Fact not found"), h("p", { class: "x-note" }, "This file holds no fact for this link.")];
    const src = DATA.sources[f.source] || { name: f.source, type: "", citation: "", url: "" };
    const paper = src.type === "literature";
    // the paper's PDF, when this package holds it (#213: the licence rule decides)
    const pdf = paper && ((DATA.files || {})[f.source] || []).some(([p]) => p === `${src.folder}paper.pdf`) ? `${src.folder}paper.pdf` : null;
    return [
      // stays at the top while the paper scrolls under it; the fact id is an
      // attribute only: readers see the source and page, never the id (#240)
      h("div", { class: "x-head", "data-fact": id },
        h("p", { class: "x-kind" }, paper ? `${src.upload ? "Paper you uploaded" : "Paper"}${f.page ? `, page ${f.page}` : ""}`
                                          : `Database record${src.retrieved ? `, retrieved ${src.retrieved}` : ""}`),
        h("h2", { class: "x-title" }, src.name),
        src.citation && src.citation !== src.name ? h("p", { class: "x-ref" }, src.citation) : null,
        h("p", { class: "x-actions" },
          h("a", { href: f.at }, paper ? "Open the paper's page" : "Open the database page"), " ",
          pdf ? [h("a", { href: pdf }, "Open the PDF"), " "] : null,
          src.url ? h("a", { href: src.url, target: "_blank", rel: "noopener" }, paper ? "Open at the publisher" : `Open on ${src.name.split(" ")[0]}`) : null),
        h("p", { class: "x-status" }, statusText(f, src))),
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
    const all = Object.entries(DATA.facts).filter(([, f]) => (kind === "topic" ? f.topic === key : f.source === key));
    const title = kind === "topic" ? topicLabel(key) : (DATA.sources[key] || { name: key }).name;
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
          return h("li", {}, h("a", { href: `#fact/${id}` }, text || "(empty value)"), " ",
                   h("span", { class: "x-src" }, `${src.name}${f.page ? `, p. ${f.page}` : ""}`),
                   f.counted ? null : [" ", h("span", { class: "x-why" }, `— ${whyNot(f, src)}`)]);
        })),
      ]);
    }
    return [
      h("p", { class: "x-kind" }, kind === "topic" ? "Chapter" : "Source"),
      h("h2", { class: "x-title" }, title),
      h("p", { class: "x-note" }, `${plural(counted.length, "fact")} counted in this report${kind === "source" ? "" : `, from ${plural(nSources, "source")}`}.`
        + (rest.length ? ` ${rest.length} more listed after, not counted, each saying why.` : "")),
      groups(counted),
      rest.length ? [h("h3", { class: "x-group x-group--out" }, `Not counted (${rest.length})`), groups(rest)] : null,
    ];
  }

  // Four views (#211, #212): the overview (no address, or #overview), the report,
  // the sources and the facts. A panel link (#fact/..., #topic/..., #source/...)
  // opens beside the view it was clicked in; each history entry keeps its view
  // (history.state), so Back/Forward return to the same view.
  let current = null;  // the view on screen
  function viewFor(hash) {
    const h = decodeURIComponent(hash), kept = history.state && history.state.view;
    if (VIEWS.includes(h.slice(1))) return h.slice(1);
    if (!h) return kept || "overview";
    if (ROUTE.test(h)) return kept || (current === "sources" || current === "facts" ? current : "report");
    return "report";  // an anchor in the report: a section, a reference
  }
  function view() {
    const next = viewFor(location.hash);
    if (!history.state || history.state.view !== next) history.replaceState({ view: next }, "");
    document.querySelectorAll(".x-views a").forEach((a) => a.toggleAttribute("aria-current", a.dataset.view === next));
    if (next === current) return;
    current = next;
    document.body.dataset.view = next;
    if (next === "sources") renderSources();
    if (next === "facts") renderFacts();
    // the view changed: an anchor's target was hidden when the browser scrolled to it
    const hash = decodeURIComponent(location.hash);
    const el = next === "report" && hash.length > 1 && hash !== "#report" && !ROUTE.test(hash) && document.getElementById(hash.slice(1));
    if (el) el.scrollIntoView();
    else if (!ROUTE.test(hash)) window.scrollTo(0, 0);
  }

  // Sources (#212): each paper and database with its folder in the package and the
  // files in it (as the package wrote them), and its facts one click away.
  let sourcesBuilt = false;
  function renderSources() {
    if (sourcesBuilt) return;
    sourcesBuilt = true;
    const counts = {};
    for (const f of Object.values(DATA.facts)) (counts[f.source] = counts[f.source] || [0, 0])[f.counted ? 0 : 1] += 1;
    const card = ([id, s]) => {
      const [n, out] = counts[id] || [0, 0];
      const paper = s.type === "literature";
      return h("li", { class: "x-card" },
        h("p", { class: "x-kind" }, paper ? (s.upload ? "Paper you uploaded" : "Paper") : `Database${s.retrieved ? `, retrieved ${s.retrieved}` : ""}`),
        h("h3", { class: "x-card__title" }, s.name),
        paper && s.citation && s.citation !== s.name ? h("p", { class: "x-ref" }, s.citation) : null,
        h("p", { class: "x-card__facts" }, `${plural(n, "fact")} counted${out ? `, ${out} not counted` : ""}. `,
          h("a", { href: `#source/${id}` }, "List its facts")),
        h("div", { class: "x-folder" },
          h("p", { class: "x-folder__path" }, s.folder),
          h("ul", { class: "x-folder__files" }, ((DATA.files || {})[id] || []).map(([path, what]) =>
            h("li", {}, h("a", { href: path }, path.startsWith(s.folder) ? path.slice(s.folder.length) : path), " ", h("span", {}, what))))),
        s.url ? h("p", { class: "x-card__out" }, h("a", { href: s.url, target: "_blank", rel: "noopener" },
          paper ? "Open at the publisher" : `Open on ${s.name.split(" ")[0]}`)) : null);
    };
    const all = Object.entries(DATA.sources).sort(([, a], [, b]) => a.name.localeCompare(b.name));
    const papers = all.filter(([, s]) => s.type === "literature"), dbs = all.filter(([, s]) => s.type !== "literature");
    document.querySelector("[data-sources]").replaceChildren(...[
      h("h2", {}, `Papers (${papers.length})`),
      papers.length ? h("ul", { class: "x-cards" }, papers.map(card)) : h("p", { class: "x-note" }, "No paper in this report."),
      h("h2", {}, `Databases (${dbs.length})`),
      dbs.length ? h("ul", { class: "x-cards" }, dbs.map(card)) : h("p", { class: "x-note" }, "No database in this report."),
    ]);
  }

  // Facts (#212): every fact, counted or not, filterable by chapter, source and
  // status; each opens its evidence in the panel beside the table.
  let factsBuilt = false;
  function renderFacts() {
    if (factsBuilt) return;
    factsBuilt = true;
    const entries = Object.entries(DATA.facts).map(([id, f]) => [id, f, DATA.sources[f.source] || { name: f.source, type: "" }]);
    entries.sort(([, a, sa], [, b, sb]) => topicLabel(a.topic).localeCompare(topicLabel(b.topic))
      || Number(b.counted) - Number(a.counted) || sa.name.localeCompare(sb.name) || (a.field || "").localeCompare(b.field || ""));
    const rows = entries.map(([id, f, src]) => {
      const key = statusKey(f, src);
      return h("tr", { "data-topic": f.topic, "data-source": f.source, "data-status": key },
        h("td", { class: "x-t__fact" }, h("a", { href: `#fact/${id}` }, (f.value.length > 220 ? `${f.value.slice(0, 219)}…` : f.value) || "(empty value)")),
        h("td", {}, topicLabel(f.topic), f.field ? h("span", { class: "x-src" }, ` · ${f.field}`) : null),
        h("td", {}, src.name, f.page ? h("span", { class: "x-src" }, `, p. ${f.page}`) : null),
        h("td", { class: key === "counted" ? "x-t__in" : "x-why" }, key === "counted" ? "Counted" : whyNot(f, src)));
    });
    const tally = (pick) => entries.reduce((m, e) => m.set(pick(e), (m.get(pick(e)) || 0) + 1), new Map());
    const select = (name, any, options) => h("label", {}, name,
      h("select", { "data-filter": name.toLowerCase() }, h("option", { value: "" }, any),
        options.map(([value, label, n]) => h("option", { value }, `${label} (${n})`))));
    const topics = tally(([, f]) => f.topic), sources = tally(([, f]) => f.source), status = tally(([, f, s]) => statusKey(f, s));
    const out = entries.length - (status.get("counted") || 0);
    const filters = h("div", { class: "x-filters" },
      select("Chapter", "All chapters", [...topics].map(([k, n]) => [k, topicLabel(k), n]).sort((a, b) => a[1].localeCompare(b[1]))),
      select("Source", "All sources", [...sources].map(([k, n]) => [k, (DATA.sources[k] || { name: k }).name, n]).sort((a, b) => a[1].localeCompare(b[1]))),
      select("Status", "Any status", [["counted", "Counted", status.get("counted") || 0], ["out", "Not counted, any reason", out],
        ["removed", "Removed by the verifier", status.get("removed") || 0], ["dropped", "Dropped", status.get("dropped") || 0],
        ["unused", "Kept but not used", status.get("unused") || 0]].filter(([value, , n]) => n || value === "counted")));
    const count = h("p", { class: "x-count", role: "status" });
    const none = h("p", { class: "x-note", hidden: "" }, "No fact matches these filters.");
    const apply = () => {
      const v = Object.fromEntries([...filters.querySelectorAll("select")].map((s) => [s.dataset.filter, s.value]));
      let n = 0;
      for (const tr of rows) {
        const d = tr.dataset;
        const ok = (!v.chapter || d.topic === v.chapter) && (!v.source || d.source === v.source)
          && (!v.status || (v.status === "out" ? d.status !== "counted" : d.status === v.status));
        tr.hidden = !ok;
        n += ok;
      }
      count.textContent = `Showing ${n} of ${plural(rows.length, "fact")}.`;
      none.hidden = n > 0;
    };
    filters.addEventListener("change", apply);
    document.querySelector("[data-facts]").replaceChildren(filters, count,
      h("table", { class: "x-table" }, h("thead", {}, h("tr", {}, ["Fact", "Chapter", "Source", "Status"].map((c) => h("th", {}, c)))),
        h("tbody", {}, rows)), none);
    apply();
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
    // the address goes back to the view the panel was open beside
    if (ROUTE.test(decodeURIComponent(location.hash))) history.pushState({ view: current }, "", `${location.pathname}${location.search}#${current}`);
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

  // A package made for the user's own use says so where it is opened (#213).
  if (DATA.own_use) {
    document.querySelector(".x-ov__built")?.after(h("p", { class: "x-own", role: "note" },
      "Made for your own use: every paper comes in full, with its PDF where GIAS has it. "
      + "Check each paper's licence before you pass this package on."));
  }

  panel.querySelector(".x-close").addEventListener("click", close);
  addEventListener("keydown", (e) => { if (e.key === "Escape" && !panel.hidden) close(); });
  if (location.hash) open(location.hash);

})();
