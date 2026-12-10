// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 The GIAS Authors
//
// The interactive file (#209). A citation, a chapter's "all facts" link, a source
// chip or a reference opens the panel beside the report: #fact/<id> one fact,
// #topic/<key> a chapter's facts, #source/<id> one source's facts, #facts all.
// The links are in the address, so the browser's Back button and a link from
// outside (file.html#fact/F-...) work too. Text from the data goes in as text,
// never as HTML.
(() => {
  const DATA = JSON.parse(document.getElementById("x-data").textContent);
  const panel = document.querySelector(".x-panel");
  const body = panel.querySelector(".x-panel__body");
  const ROUTE = /^#(fact|topic|source|facts)(?:\/(.*))?$/;
  // The link the reader clicked. Opening or closing the panel changes the report
  // column's width, so everything above reflows; this link stays where it was on
  // screen, also on Back/Forward (which the page handles itself, not the browser).
  let anchor = null;
  history.scrollRestoration = "manual";

  function keepInView(change) {
    const top = anchor && anchor.isConnected ? anchor.getBoundingClientRect().top : null;
    change();
    if (top !== null) window.scrollBy(0, anchor.getBoundingClientRect().top - top);
  }

  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined && v !== false) el.setAttribute(k, v);
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== "") el.append(kid);
    return el;
  }
  const topicLabel = (t) => DATA.topics[t] || t;
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

  function statusText(f, src) {
    if (f.counted) return "Counted in this report.";
    if (f.status === "removed") return "Removed by the verifier: not counted.";
    if (f.status === "dropped") return "Dropped (empty, a duplicate or a code default): not counted.";
    return src && src.type === "literature" ? "Kept by the verifier but not used (unticked, or its paper was not merged): not counted."
                                             : "Not counted in this report.";
  }

  function factView(id) {
    const f = DATA.facts[id];
    if (!f) return [h("h2", { class: "x-title" }, "Fact not found"), h("p", { class: "x-note" }, `This file holds no fact ${id}.`)];
    const src = DATA.sources[f.source] || { name: f.source, type: "", citation: "", url: "" };
    const paper = src.type === "literature";
    return [
      h("p", { class: "x-kind" }, paper ? `Paper${f.page ? `, page ${f.page}` : ""}` : `Database record${src.retrieved ? `, retrieved ${src.retrieved}` : ""}`),
      h("h2", { class: "x-title" }, src.name),
      src.citation && src.citation !== src.name ? h("p", { class: "x-ref" }, src.citation) : null,
      src.url ? h("p", { class: "x-actions" }, h("a", { href: src.url, target: "_blank", rel: "noopener" }, paper ? "Open at the publisher" : `Open on ${src.name.split(" ")[0]}`)) : null,
      h("p", { class: "x-status" }, h("code", {}, id), " ", statusText(f, src)),
      h("p", { class: "x-field" }, `${topicLabel(f.topic)}: ${f.field || "value"}`),
      paper ? h("blockquote", { class: "x-quote" }, f.quote || f.value) : h("p", { class: "x-value" }, f.value),
      !paper && f.locator ? h("p", { class: "x-note" }, "Where in the reply: ", h("code", {}, f.locator)) : null,
      h("p", { class: "x-more" },
        h("a", { href: `#topic/${f.topic}` }, `All facts in ${topicLabel(f.topic)}`), " ",
        h("a", { href: `#source/${f.source}` }, `All facts from ${src.name}`)),
    ];
  }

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
                   h("span", { class: "x-src" }, `${src.name}${f.page ? `, p. ${f.page}` : ""}`));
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

  function open(hash) {
    const m = ROUTE.exec(decodeURIComponent(hash));
    if (!m) return false;
    body.replaceChildren(...[m[1] === "fact" ? factView(m[2]) : listView(m[1], m[2])].flat(Infinity).filter(Boolean));
    keepInView(() => { panel.hidden = false; document.body.classList.add("x-open"); });
    body.scrollTop = 0;
    body.focus({ preventScroll: true });
    return true;
  }

  function close() {
    keepInView(() => { panel.hidden = true; document.body.classList.remove("x-open"); });
    document.querySelectorAll(".x-on").forEach((a) => a.classList.remove("x-on"));
    if (ROUTE.test(decodeURIComponent(location.hash))) history.pushState(null, "", location.pathname + location.search);
  }

  // The link that opened the panel stays marked while it is open.
  document.addEventListener("click", (e) => {
    const a = e.target.closest("a[href^='#']");
    if (!a || !ROUTE.test(decodeURIComponent(a.getAttribute("href")))) return;
    document.querySelectorAll(".x-on").forEach((x) => x.classList.remove("x-on"));
    if (!panel.contains(a)) { a.classList.add("x-on"); anchor = a; }
    if (a.getAttribute("href") === location.hash) { e.preventDefault(); open(location.hash); }
  });
  addEventListener("hashchange", () => { if (!open(location.hash)) close(); });
  panel.querySelector(".x-close").addEventListener("click", close);
  addEventListener("keydown", (e) => { if (e.key === "Escape" && !panel.hidden) close(); });
  if (location.hash) open(location.hash);

  // Export to PDF: the PDF travels inside the file (built once, with it); this saves it.
  document.querySelector("[data-download-pdf]").addEventListener("click", () => {
    const el = document.getElementById("x-pdf");
    const bytes = Uint8Array.from(atob(el.textContent.trim()), (c) => c.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
    const a = h("a", { href: url, download: el.dataset.filename });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  });
})();
