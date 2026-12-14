# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
GIAS Shiny shell (#105): theme, sidebar rail, journey spine, species context
bar and Home. UI builders only; the server logic stays in app.py.

"""

import json
from pathlib import Path
from urllib.parse import quote

import plotly
from htmltools import HTMLDependency
from shiny import ui

from core.fact_memory.evidence_package import TAG_STACK_JS

from shiny_app.home_content import PRINCIPLES, SCREENS, STEP_CONTENT
from shiny_app.icons import GLYPH_ICONS, STEP_ICONS, _svg_wrap

# The GIAS palette (ocean, paper, ink) and Hanken Grotesk.
THEME = ui.Theme("shiny").add_defaults(
    primary="#136BAE",
    body_bg="#F2F7F8",
    body_color="#102A38",
    link_color="#0E5589",
    border_color="#DBE6EA",
    font_family_base="'Hanken Grotesk', sans-serif",
    font_size_base="1.0625rem",  # 17 px
    border_radius="11px",
    btn_border_radius="7px",
    headings_font_weight="500",
)

# Plotly maps (#106 country map, #221 water systems): the installed package's script,
# loaded with the page (deferred), so a card with a map appears at once instead of
# waiting for 4.6 MB and pushing the content below it down. A dependency, so it sits
# in the page beside HEAD (head_content keeps plain tags only).
PLOTLY = HTMLDependency("plotly", plotly.__version__, source={"subdir": str(Path(plotly.__file__).parent / "package_data")},
                        script={"src": "plotly.min.js", "defer": ""})

HEAD = ui.head_content(
    ui.tags.link(rel="icon", type="image/png", href="images/GuardIAS_icon.png"),
    ui.tags.link(
        rel="stylesheet",
        href="https://fonts.googleapis.com/css2?family=Hanken+Grotesk:ital,wght@0,400;0,500;0,600;0,700;0,800;1,400;1,500;1,600&display=swap",
    ),
    # Versioned by modification time so browsers fetch a changed stylesheet
    # after a deploy instead of using a cached copy.
    ui.tags.link(rel="stylesheet", href=f"www/gias.css?v={int((Path(__file__).parent / 'www' / 'gias.css').stat().st_mtime)}"),
    # Charts (#142): Altair specs in `.gias-chart[data-spec]` are drawn by vega-embed
    # when they appear on the page (dynamic UI), as SVG, filling their container.
    # As a module: the bundle's top-level names stay out of the page's global scope
    # (as a classic script they clashed with bslib); it sets window.vegaEmbed itself.
    ui.tags.script(src="www/vendor/vega-embed.js", type="module"),
    ui.tags.script("""
(function () {
  function draw() {
    if (!window.vegaEmbed) return;
    document.querySelectorAll('.gias-chart[data-spec]:not([data-drawn])').forEach(function (el) {
      // Not while it has no width (a window still opening, a hidden tab or fold): a
      // container-wide chart would be drawn 0 px wide (#261). Drawn when it shows.
      if (!el.offsetWidth) return;
      el.setAttribute('data-drawn', '1');
      vegaEmbed(el, JSON.parse(el.getAttribute('data-spec')), {actions: false, renderer: 'svg'})
        .then(function (res) {  // its view, for a page that links to it (the map's arrival chart, #141)
          el._view = res.view;
          el.dispatchEvent(new CustomEvent('gias:chart', {bubbles: true}));
        })
        .catch(function (e) { el.textContent = 'Chart could not be drawn.'; console.error(e); });
    });
  }
  new MutationObserver(draw).observe(document.documentElement, {childList: true, subtree: true});
  window.addEventListener('load', draw);
  ['shown.bs.modal', 'shown.bs.tab'].forEach(function (ev) { document.addEventListener(ev, draw); });
  document.addEventListener('toggle', draw, true);  // a <details> opened
})();
"""),
    # Distribution map (#106): `.gias-map-plot[data-fig]` holds a Plotly figure (JSON;
    # Plotly.js is loaded with the page, PLOTLY). Drawn once it has a width
    # (a hidden tab has none), never redrawn by a click: clicking a country sends
    # {uid, iso2} to input `map_country`, which fills the panel beside the map.
    ui.tags.script("""
(function () {
  // World outline for every Plotly map (#106, #221): Natural Earth (public domain), shipped
  // in www/vendor/plotly-topojson. plotly.js would fetch its UN outline from cdn.plot.ly.
  var topojsonSet = false;
  function useLocalOutline() {
    if (topojsonSet || !window.Plotly) return;
    Plotly.setPlotConfig({topojsonURL: 'www/vendor/plotly-topojson/'});
    topojsonSet = true;
  }
  window.addEventListener('DOMContentLoaded', useLocalOutline);  // the deferred Plotly has run
  var waits = 0;
  function drawMaps() {
    var todo = document.querySelectorAll('.gias-map-plot[data-fig]:not([data-drawn])');
    if (!todo.length) return;
    if (!window.Plotly) { if (waits++ < 40) setTimeout(drawMaps, 250); return; }
    useLocalOutline();
    todo.forEach(function (el) {
      if (!el.offsetWidth) return;
      el.setAttribute('data-drawn', '1');
      var fig = JSON.parse(el.getAttribute('data-fig'));
      Plotly.newPlot(el, fig.data, fig.layout,
                     {displayModeBar: false, responsive: true, scrollZoom: false, doubleClick: false})
        .then(function () {
          window.giasApplyYear(el.closest('.gias-map-card'));  // a map drawn later shows the chosen year (#141)
          el.on('plotly_afterplot', function () { paintMap(el); });  // a redraw resets the shapes' style
          // Not plotly_click: it reports the country Plotly last hovered, and Plotly
          // throttles hovers, so a quick click could open the country before (#235).
          // Capture phase: Plotly stops a real click from bubbling up to this element.
          el.addEventListener('click', function (ev) {
            var iso2 = countryAt(el, ev.clientX, ev.clientY);
            if (iso2) window.giasShowCountry(el.dataset.uid, iso2);
          }, true);
          function bg() { return el.querySelector('.geo .layer.bg rect'); }  // takes every pointer event
          el.on('plotly_hover', function (ev) {
            var b = bg(); if (b) b.style.cursor = 'pointer';
            var p = ev.points.filter(function (pt) { return pt.customdata; })[0];
            if (p) hoverInfo(el, p.customdata);
          });
          el.on('plotly_unhover', function () { var b = bg(); if (b) b.style.cursor = ''; hoverInfo(el, null); });
        });
    });
  }
  // A hovered country's name, status and what each source says go to the box above
  // the country panel (#237): Plotly's own label (hidden in gias.css) covered the
  // country. Rows: [iso2, status, sources] for a country with data, [iso2] for grey
  // land; the browser names the country from its code, so maps drawn before this
  // read the same. Text only, never HTML.
  var regionNames = null;
  try { regionNames = new Intl.DisplayNames(['en'], {type: 'region'}); } catch (e) { /* the code stays */ }
  function hoverInfo(el, row) {
    var card = el.closest('.gias-map-card'), box = card && card.querySelector('.gias-map-hover');
    if (!box) return;
    if (!row) { box.textContent = box.dataset.idle; return; }
    var name = document.createElement('strong');
    try { name.textContent = regionNames ? regionNames.of(row[0]) : row[0]; } catch (e) { name.textContent = row[0]; }
    var says = row.length > 2 ? [row[1], row[2]].filter(Boolean).join(' · ')
                              : 'No source GIAS collected names this country.';
    box.replaceChildren(name, document.createElement('br'), document.createTextNode(says));
  }
  // The country under the pointer, by the browser's own hit test on the drawn country
  // shapes. A shape's datum is its point (index i); its trace (customdata: iso2 first)
  // hangs on the first point of the trace group around it. The shapes ignore the
  // pointer, so they take it only for this test (.gias-hit-test, gias.css). Null on sea.
  function countryAt(el, x, y) {
    el.classList.add('gias-hit-test');
    var hits = document.elementsFromPoint(x, y);
    el.classList.remove('gias-hit-test');
    for (var i = 0; i < hits.length; i++) {
      var d = hits[i].classList.contains('choroplethlocation') && hits[i].__data__;
      var group = d && hits[i].parentNode.__data__;  // the trace's points
      var trace = group && group[0] && group[0].trace;
      var row = trace && trace.customdata && trace.customdata[d.i];
      if (row) return row[0];
    }
    return null;
  }
  var reveal = false;
  window.giasShowCountry = function (uid, iso2) {
    reveal = true;
    Shiny.setInputValue('map_country', {uid: uid, iso2: iso2}, {priority: 'event'});
  };
  // The panel sits under the map on a narrow screen, and above the conflict table:
  // once its new content is in, bring it into view when its heading is out of sight.
  // Shiny sends its events through jQuery, which loads after this script.
  window.addEventListener('DOMContentLoaded', function () {
    jQuery(document).on('shiny:value', function (ev) {
      if (ev.name !== 'map_country_panel' || !reveal) return;
      reveal = false;
      setTimeout(function () {
        var panel = document.querySelector('#map_country_panel .gias-country-panel');
        if (!panel) return;
        var r = panel.getBoundingClientRect();
        if (r.top < 0 || r.top > window.innerHeight * 0.8) panel.scrollIntoView({behavior: 'smooth', block: 'start'});
      }, 0);
    });
  });
  new MutationObserver(drawMaps).observe(document.documentElement, {childList: true, subtree: true});
  document.addEventListener('shown.bs.tab', drawMaps);
  // The year slider (#141): fades what was first recorded after the chosen year, in both lenses,
  // without a new figure: each drawn shape's own opacity is set (Plotly paints a choropleth's
  // marker.opacity as one value, and a style-only restyle does not repaint geo shapes), and set
  // again after any redraw (plotly_afterplot). Hidden maps catch up when shown (shown.bs.tab).
  // Where a source says native is the native range: shown in every year, never an arrival (Sam).
  // GBIF's records carry no year here: hidden while a year is chosen (Sam).
  function opacityFor(first, st, shown, faded, noYear, native) {
    if (st.all || native) return shown;
    if (first === undefined || first === null) return noYear;
    return first <= st.year ? shown : faded;
  }
  function yearState(card) {
    var box = card && card.querySelector('.gias-year');
    if (!box) return null;
    var range = box.querySelector('.gias-year-range'), year = +range.value;
    var native = {};
    JSON.parse(box.dataset.native || '[]').forEach(function (iso2) { native[iso2] = true; });
    return {all: year >= +range.max, year: year, firsts: JSON.parse(box.dataset.firstYears || '{}'), native: native, box: box};
  }
  function paintMap(el) {
    var st = yearState(el.closest('.gias-map-card'));
    if (!st) return;
    el.querySelectorAll('.choroplethlocation').forEach(function (p) {  // as countryAt: the point, its trace
      var d = p.__data__, group = d && p.parentNode.__data__, trace = group && group[0] && group[0].trace;
      if (!trace) return;
      if (trace.meta && trace.meta.record) {  // a water body (Waters lens): its first year rides on the trace
        p.style.opacity = opacityFor(trace.meta.first, st, 1, 0.12, 0.35, trace.meta.native);
        return;
      }
      var row = trace.name && trace.customdata && trace.customdata[d.i];  // no name: the clear "No data" layer
      if (!row) return;
      var shown = trace.marker && typeof trace.marker.opacity === 'number' ? trace.marker.opacity : 0.6;
      p.style.opacity = opacityFor(st.firsts[row[0]], st, shown, 0.06, 0.2, st.native[row[0]]);
    });
    el.querySelectorAll('g.trace.scattergeo').forEach(function (g) {  // recorded rivers and lakes, GBIF's dots
      var meta = (g.__data__ && g.__data__[0] && g.__data__[0].trace.meta) || {};
      if (meta.record) g.style.opacity = opacityFor(meta.first, st, 1, 0.12, 0.35, meta.native);
      if (meta.gbif) g.style.display = st.all ? '' : 'none';
    });
    el.querySelectorAll('.imagelayer image').forEach(function (img) {  // GBIF's density image (Countries lens)
      img.style.display = st.all ? '' : 'none';
    });
  }
  window.giasPaintMap = paintMap;
  // The arrival chart sits under the visible lens's map (#141): drawn in the Countries lens's map
  // column, moved to the Waters lens's when that lens shows. The Waters output is nested in the
  // card: before Shiny replaces it, the chart goes home, and its new map script calls this again.
  window.giasPlaceArrival = function (card) {
    (card ? [card] : document.querySelectorAll('.gias-map-card')).forEach(function (c) {
      var a = c.querySelector('.gias-arrival');
      var main = [].filter.call(c.querySelectorAll('.gias-map-main'), function (m) { return m.offsetWidth; })[0];
      if (a && main && a.parentNode !== main) main.appendChild(a);
    });
  };
  window.addEventListener('DOMContentLoaded', function () {
    jQuery(document).on('shiny:value', function (ev) {
      var a = ev.target.querySelector && ev.target.querySelector('.gias-arrival');
      var home = a && !ev.target.querySelector('[data-arrival-home]') && a.closest('.gias-map-card').querySelector('[data-arrival-home]');
      if (home) home.appendChild(a);
    });
  });
  window.giasApplyYear = function (card) {
    var st = yearState(card);
    if (!st) return;
    window.giasPlaceArrival(card);
    st.box.querySelector('.gias-year-label').textContent = st.all ? 'All years' : 'First recorded by ' + st.year;
    card.classList.toggle('is-timeline', !st.all);  // the GBIF legend lines hide with the records (gias.css)
    card.querySelectorAll('.gias-map-plot[data-drawn], #gias-water-plot').forEach(function (el) {
      if (!el.classList.contains('gias-country-close-up') && el.offsetWidth) paintMap(el);
    });
    var chart = card.querySelector('.gias-arrival .gias-chart');
    if (chart && chart._view) chart._view.signal('year', st.all ? 0 : st.year).runAsync();  // its year line
  };
  // The arrival chart under the map (#141, Sam: one place for the data): a click on a dot or
  // line moves the slider to that record's first year. Opened: drawn at its width.
  document.addEventListener('gias:chart', function (ev) {
    var el = ev.target, card = el.closest('.gias-map-card'), range = card && card.querySelector('.gias-year-range');
    if (!range) return;
    el._view.addEventListener('click', function (e, item) {
      var d = item && item.datum;
      if (!d || typeof d.start !== 'number') return;
      range.value = d.start;
      range.dispatchEvent(new Event('input', {bubbles: true}));
    });
    window.giasApplyYear(card);
  });
  document.addEventListener('toggle', function (ev) {
    if (ev.target.classList && ev.target.classList.contains('gias-arrival') && ev.target.open) {
      window.dispatchEvent(new Event('resize'));
    }
  }, true);
  document.addEventListener('input', function (ev) {
    if (ev.target.classList && ev.target.classList.contains('gias-year-range')) window.giasApplyYear(ev.target.closest('.gias-map-card'));
  });
  document.addEventListener('shown.bs.tab', function (ev) {  // a lens or area shown: its maps catch up with the year
    var card = ev.target.closest && ev.target.closest('.gias-map-card');
    if (card) setTimeout(function () { window.giasApplyYear(card); }, 0);
  });
  var playing = null;
  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest && ev.target.closest('.gias-year-play');
    if (!btn) return;
    var range = btn.closest('.gias-year').querySelector('.gias-year-range');
    if (playing) { clearInterval(playing); playing = null; btn.textContent = '▶'; return; }
    if (+range.value >= +range.max) range.value = range.min;
    btn.textContent = '❚❚';
    playing = setInterval(function () {
      range.value = +range.value + 1;
      range.dispatchEvent(new Event('input', {bubbles: true}));
      if (+range.value >= +range.max) { clearInterval(playing); playing = null; btn.textContent = '▶'; }
    }, 450);
  });
  // A country's inspector (#252): its close-up is computed and drawn only when it is opened,
  // for that country (`map_inspect`); Shiny is told it is shown, so the output resumes.
  // 'toggle' does not bubble: listened for in the capture phase.
  document.addEventListener('toggle', function (ev) {
    var el = ev.target;
    if (!el.classList || !el.classList.contains('gias-inspector') || !window.jQuery) return;
    // A redrawn panel gets the output's last value back: another country's close-up until
    // the new one comes. Not shown as this country's.
    var drawn = el.querySelector('.gias-inspector-body [data-iso2]'), out = el.querySelector('.gias-inspector-body .shiny-html-output');
    if (el.open && drawn && drawn.dataset.iso2 !== el.dataset.iso2 && out) {
      out.innerHTML = '<p class="gias-muted small mb-0">Drawing the close-up…</p>';
    }
    jQuery(el).trigger(el.open ? 'shown' : 'hidden');
    if (el.open) Shiny.setInputValue('map_inspect', {uid: el.dataset.uid, iso2: el.dataset.iso2, at: Date.now()},
                                     {priority: 'event'});
  }, true);
  window.addEventListener('load', drawMaps);
})();
"""),
    # Paper text (#102): a fact and its highlights find each other through
    # `data-keys` ({"topic|field": [fact ids]}) on .gias-paper-text. Ticking a fact
    # recolours its highlights here, in the browser: the text is never redrawn for
    # a tick. Reads data attributes only, never writes HTML.
    ui.tags.script(TAG_STACK_JS + """
(function () {
  function textEl() { return document.querySelector('.gias-paper-text[data-keys]'); }
  function keys() { var t = textEl(); return t ? JSON.parse(t.getAttribute('data-keys')) : {}; }
  function flash(el) { el.classList.remove('gias-flash'); void el.offsetWidth; el.classList.add('gias-flash'); }
  function sync() {
    var t = textEl(); if (!t) return;
    var k = keys(), off = {}, gone = {}, keep = {};
    // A removed passage the user keeps anyway (#194) is drawn as kept; its box redraws nothing.
    document.querySelectorAll('.gias-removed-row[data-fact]').forEach(function (row) {
      var box = row.querySelector('input[type=checkbox]');
      if (box ? box.checked : row.hasAttribute('data-kept')) keep[row.dataset.fact] = 1;
    });
    JSON.parse(t.getAttribute('data-removed') || '[]').forEach(function (f) { if (!keep[f]) { gone[f] = 1; off[f] = 1; } });
    // Struck when every fact under the highlight is removed and not kept anyway.
    t.querySelectorAll('mark[data-facts]').forEach(function (m) {
      m.classList.toggle('removed', m.dataset.facts.split(' ').every(function (f) { return gone[f]; }));
    });
    document.querySelectorAll('.gias-fact[data-key]').forEach(function (row) {
      var box = row.querySelector('input[type=checkbox]');
      if ((box && !box.checked) || row.hasAttribute('data-unticked')) (k[row.dataset.key] || []).forEach(function (f) { off[f] = 1; });
    });
    // Faded when every fact under the highlight is unticked or removed; struck stays struck.
    t.querySelectorAll('mark[data-facts]:not(.removed)').forEach(function (m) {
      m.classList.toggle('unticked', m.dataset.facts.split(' ').every(function (f) { return off[f]; }));
    });
    // Each results tab wears its topic's colour, read from the text so they always match.
    var tints = JSON.parse(t.getAttribute('data-tints') || '{}');
    Object.keys(tints).forEach(function (topic) {
      document.querySelectorAll('[data-bs-toggle="tab"][data-value="' + topic + '"]').forEach(function (a) {
        var dot = a.querySelector('.gias-topic-dot');
        if (!dot) { dot = document.createElement('span'); dot.className = 'gias-topic-dot'; a.prepend(dot); }
        dot.style.background = tints[topic];
      });
    });
    giasStackTags(t);  // margin tags (#184) never overlap
  }
  var queued = false;
  function later() { if (!queued) { queued = true; requestAnimationFrame(function () { queued = false; sync(); }); } }
  document.addEventListener('change', function (e) { if (e.target.closest('.gias-fact[data-key], .gias-removed-row')) sync(); });
  new MutationObserver(later).observe(document.documentElement, {childList: true, subtree: true});
  window.addEventListener('resize', later);
  document.addEventListener('toggle', later, true);  // a closed text has no layout to stack
  document.addEventListener('click', function (e) {
    var page = e.target.closest('[data-show-page]');
    if (page) {
      e.preventDefault();
      var start = document.querySelector('.gias-paper-text [data-page="' + page.getAttribute('data-show-page') + '"]');
      if (!start) { flash(page); return; }
      var box = start.closest('details'); if (box) box.open = true;
      start.scrollIntoView({block: 'start', behavior: 'smooth'});
      flash(start);
      return;
    }
    var show = e.target.closest('[data-show-in-text]');
    if (show) {
      e.preventDefault();
      var t = textEl(); if (!t) return;
      var ids = keys()[show.getAttribute('data-show-in-text')] || [], mark = null;
      for (var i = 0; i < ids.length && !mark; i++) mark = t.querySelector('mark[data-facts~="' + ids[i] + '"]');
      if (!mark) { flash(show); return; }  // not placed in the text
      var details = t.closest('details'); if (details) details.open = true;
      mark.scrollIntoView({block: 'center', behavior: 'smooth'});
      flash(mark);
      return;
    }
    var hit = e.target.closest('.gias-paper-text mark[data-facts]');
    if (hit) {
      var k = keys(), ids2 = hit.dataset.facts.split(' '), removedRow = null;
      for (var j = 0; j < ids2.length && !removedRow; j++) removedRow = document.querySelector('.gias-removed-row[data-fact="' + ids2[j] + '"]');
      var key = Object.keys(k).find(function (x) { return k[x].some(function (f) { return ids2.indexOf(f) >= 0; }); });
      var row = key && Array.prototype.find.call(document.querySelectorAll('.gias-fact[data-key]'),
                                                 function (r) { return r.dataset.key === key; });
      // A struck highlight, or one with no fact row: its line in "Removed by the verifier" says why (#194).
      if (removedRow && (hit.classList.contains('removed') || !row)) {
        var list = removedRow.closest('details'); if (list) list.open = true;
        removedRow.scrollIntoView({block: 'center', behavior: 'smooth'});
        flash(removedRow);
        return;
      }
      if (!row) return;
      var pane = row.closest('.tab-pane');
      if (pane && !pane.classList.contains('active')) {
        var tab = document.querySelector('[data-bs-toggle="tab"][data-bs-target="#' + pane.id + '"], [data-bs-toggle="tab"][href="#' + pane.id + '"]');
        if (tab) tab.click();
      }
      setTimeout(function () { row.scrollIntoView({block: 'center', behavior: 'smooth'}); flash(row); }, 150);
    }
  });
})();
"""),
    # Opening another workspace (#91) is a full page load. Behind nginx the
    # workspace id in the path picks the app copy, so the path changes too.
    ui.tags.script("""
$(function () {
  Shiny.addCustomMessageHandler('gias_open_workspace', function (id) {
    var path = location.pathname.replace(/\\/w\\/[0-9a-f]{32}\\//, '/w/' + id + '/');
    location.replace(path + '?gias_cid=' + id);
  });
});
"""),
)

# (view value, label, icon key in STEP_ICONS)
STEPS = [
    ("home", "Home", "home"),
    ("search", "Search", "search"),
    ("knowledge_base", "Knowledge base", "dashboard"),
    ("research", "Deep research", "research"),
    ("report", "Report", "report"),
]
OPEN_STEPS = ("home", "search")  # reachable before a species is loaded

# Icon colour shows progress only; the open page is shown by the row highlight.
_STATE_STROKE = {"done": "#DDA033", "neutral": "#ffffff", "todo": "rgba(255,255,255,.55)",
                 "locked": "rgba(255,255,255,.3)"}


def step_icon(key: str, stroke: str, size: int = 22):
    return ui.HTML(_svg_wrap(STEP_ICONS.get(key, ""), stroke=stroke, size=size))


# Interface icons (same line style as the step icons), used instead of typed
# arrows: ← → ↗ in text read as unfinished.
_UI_ICONS = {
    "info": "<circle cx='12' cy='12' r='10'/><line x1='12' y1='16' x2='12' y2='12'/><line x1='12' y1='8' x2='12.01' y2='8'/>",
    "help": "<circle cx='12' cy='12' r='10'/><path d='M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3'/><line x1='12' y1='17' x2='12.01' y2='17'/>",
    "external": ("<path d='M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6'/><polyline points='15 3 21 3 21 9'/>"
                 "<line x1='10' y1='14' x2='21' y2='3'/>"),
    "arrow-right": "<line x1='5' y1='12' x2='19' y2='12'/><polyline points='12 5 19 12 12 19'/>",
    "plus": "<line x1='12' y1='5' x2='12' y2='19'/><line x1='5' y1='12' x2='19' y2='12'/>",
    "filter": "<polygon points='22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3'/>",
    "refresh": "<polyline points='23 4 23 10 17 10'/><path d='M20.49 15a9 9 0 1 1-2.12-9.36L23 10'/>",
    "upload": ("<path d='M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4'/><polyline points='17 8 12 3 7 8'/>"
               "<line x1='12' y1='3' x2='12' y2='15'/>"),
    "link": ("<path d='M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71'/>"
             "<path d='M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71'/>"),
}


def icon(key: str, size: int = 16):
    """An interface or step icon in the current text colour."""
    return ui.HTML(_svg_wrap(_UI_ICONS.get(key) or STEP_ICONS.get(key) or GLYPH_ICONS.get(key, ""), size=size))


def help_icon(text, placement: str = "auto", popover: bool = False, title: str | None = None):
    """A small ⓘ with the explanation in a tooltip. With `popover`, a "?" button
    that opens a longer explainer (paragraphs, tags) on click and keeps it open
    until closed, so a card shows its content and its explanation waits behind
    the "?" (Sam, 2026-12-14)."""
    if popover:
        button = ui.tags.button(icon("help", 16), type="button", class_="gias-help gias-help-btn",
                                aria_label=f"About {title}" if title else "Help")
        return ui.popover(button, text, title=title, placement=placement)
    return ui.tooltip(ui.span(icon("info", 14), class_="gias-help", tabindex="0", aria_label="Help"), text, placement=placement)


def with_help(label, text: str):
    # The no-break space keeps the ⓘ on the line of the label's last word.
    return ui.span(label, "\u00a0", help_icon(text))


def help_button(key: str, label: str = "How it works"):
    """Quiet button that opens the help text for `key` (see PAGE_HELP in app.py) in a dialog."""
    return ui.tags.button(icon("info"), ui.span(label), type="button", class_="btn btn-sm gias-btn-quiet",
                          onclick=set_input_js("page_help", key))


def nav_button(view: str, label: str, icon_key: str, tip: str | None = None):
    """Quiet button that opens another page (instead of an underlined "← link")."""
    button = ui.tags.button(icon(icon_key), ui.span(label), type="button", class_="btn btn-sm gias-btn-quiet",
                            onclick=set_input_js("nav_to", view))
    return ui.tooltip(button, tip, placement="bottom") if tip else button


def timeline_gbif_item():
    """The legend line that takes the GBIF line's place while a year is chosen (#141, both map
    lenses): GBIF's records carry no year here, so the timeline hides them (gias.css)."""
    return ui.span(ui.span(class_="gias-swatch is-dot is-off"), "GBIF records hidden: no year here",
                   class_="gias-legend-item gias-timeline-only")


def switched_off_note(off, where: str = "here"):
    """The line every view shows while databases are switched off (#238); None when none are."""
    if not off:
        return None
    return ui.p(f"{' and '.join(off)} switched off: left out {where}. Nothing is deleted; switch it back on "
                "at the top of the Knowledge base.", class_="gias-switch-note small mb-1")


def source_switch_ui(off):
    """The workspace's GBIF switch (#238), default on. One per workspace: the
    Knowledge base, maps, Insights, the report and its package all follow it."""
    on = "GBIF" not in off
    return ui.div(
        ui.input_switch("use_gbif", "Use GBIF data", value=on),
        ui.span("GBIF's records and checklist statements count in this workspace's knowledge base, maps, "
                "Insights, report and package." if on else
                "GBIF switched off for this workspace: its records, checklist statements and counts are left out "
                "of the knowledge base, maps, Insights, report and package. Nothing is deleted. The search still "
                "matched the species name with GBIF's taxonomy.", class_="gias-muted small"),
        class_="gias-source-switch" + ("" if on else " is-off"),
    )


def page_header(title, lead: str | None = None, actions=()):
    """Every page starts the same way: title and one short lead on the left,
    page-level buttons (help, navigation) on the right."""
    return ui.div(
        ui.div(ui.h1(title, class_="gias-page-title"), ui.p(lead, class_="gias-lead") if lead else None,
               class_="gias-page-head-text"),
        ui.div(*actions, class_="gias-page-actions") if actions else None,
        class_="gias-page-head",
    )


def section_title(title, *extra):
    """Section heading inside a page, with optional help button or note beside it."""
    return ui.div(ui.h2(title, class_="gias-section-title"), *extra, class_="gias-section-head")


def set_input_js(input_id: str, value) -> str:
    """onclick JS that sends `value` (JSON-able; our own values only) to input_id as an event."""
    return f"Shiny.setInputValue({json.dumps(input_id)}, {json.dumps(value)}, {{priority: 'event'}})"


def step_states(has_species: bool, has_merged: bool, has_report: bool) -> dict[str, str]:
    """Progress of the current search per journey step: done / todo / locked,
    and neutral for Home, which is not a step you complete. A step is done by
    its result, never by being visited, and stays done while it is open (the
    open page is a separate signal: the row highlight)."""
    done = {"search": has_species, "knowledge_base": has_species, "research": has_merged, "report": has_report}
    return {key: "neutral" if key == "home" else "done" if done[key]
            else "todo" if key in OPEN_STEPS or has_species else "locked" for key, _, _ in STEPS}


# On a phone the rail covers the page: picking a step closes it (#168).
_CLOSE_RAIL_ON_PHONE = ("if (window.innerWidth < 576) { const t = this.closest('.bslib-sidebar-layout')"
                        ".querySelector(':scope > .collapse-toggle'); if (t && t.getAttribute('aria-expanded') === 'true') t.click(); }")


def spine_ui(states: dict[str, str], view: str):
    """The journey spine: icon colour and a check mark show progress, the row
    highlight shows the open page; later steps are locked until a species is loaded."""
    rows = []
    for i, (key, label, icon_key) in enumerate(STEPS):
        state = states[key]
        content = (step_icon(icon_key, _STATE_STROKE[state]), ui.span(label),
                   ui.span(icon("check", 14), class_="gias-step-done", title="Done") if state == "done" else None)
        if state != "locked":
            classes = "gias-step is-current" if key == view else "gias-step"
            rows.append(ui.tags.a(*content, href="#", class_=classes, aria_current="page" if key == view else None,
                                  onclick=set_input_js("nav_to", key) + "; " + _CLOSE_RAIL_ON_PHONE + " return false;"))
        else:
            rows.append(ui.div(*content, class_="gias-step is-locked", title="Search for a species first"))
        if i < len(STEPS) - 1:
            rows.append(ui.div(class_="gias-step-gap"))
    return ui.tags.nav(*rows, class_="gias-spine", aria_label="Journey")


def sidebar(served_by: str):
    return ui.sidebar(
        ui.img(src="images/GuardIASleftlogowhite.png", alt="GuardIAS", class_="gias-logo"),
        ui.div("Intelligence Analyst System", class_="gias-sublabel"),
        ui.output_ui("spine"),
        ui.output_ui("account"),
        ui.div(
            "Built by ", ui.strong("Samuel Vander Velpen"),
            ui.div(ui.img(src="images/" + quote("EN_fundedbyEU_VERTICAL_RGB_WHITE Outline.png"), alt="Funded by the European Union")),
            ui.div(f"Served by {served_by}", class_="gias-served-by"),
            class_="gias-credit-rail",
        ),
        class_="gias-rail",
        bg="#136BAE",
        fg="#ffffff",
        width=270,
        # On a phone the rail opens over the page from a menu button; always open,
        # it stacked below the page, out of reach (#168).
        open={"desktop": "open", "mobile": "closed"},
    )


def disclaimer_modal():
    """Shown on every page load until acknowledged (was a sidebar box)."""
    return ui.modal(
        ui.p("GIAS assists your research. It does not replace your judgment."),
        ui.tags.ul(
            ui.tags.li("Coverage is not guaranteed. Not every fact about a species will be found."),
            ui.tags.li("AI can make mistakes. Always verify against the original sources."),
            ui.tags.li("Your expertise stays essential for interpretation and decisions."),
            ui.tags.li("Inactive sessions are automatically cleared after 5 hours."),
        ),
        title=ui.span(icon("warning", 20), " Before you start"),
        footer=ui.modal_button("I understand", class_="btn-primary"),
        easy_close=False,
        class_="gias-disclaimer",
    )


def species_bar_ui(species: str, original: str, n_variants: int, silhouette: str | None,
                   eu_concern: bool, n_facts, sources: str, name_match: dict | None = None):
    """Species context bar shown above every view once a species is loaded.

    `name_match` (#112): why this name was searched, written by code from GBIF's
    answer; shown unless the name matched exactly, in amber when the user should check it.
    """
    sub = []
    if original and original.lower() != species.lower():
        sub.append(f"you typed “{original}”")
    if n_variants > 1:
        sub.append(f"{n_variants} name variants searched")
    note = None
    if name_match and name_match.get("level") in ("info", "check"):
        gbif = name_match.get("gbif") or {}
        note = ui.p(("⚠ " if name_match["level"] == "check" else "") + name_match["message"],
                    class_=f"gias-name-match is-{name_match['level']}",
                    title=f"GBIF: {gbif.get('matchType')}, confidence {gbif.get('confidence')}, {gbif.get('status')}")
    name = [ui.div(species, class_="gias-species"), ui.p(" · ".join(sub), class_="gias-species-sub") if sub else None,
            note]
    identity = ui.div(
        ui.img(src=silhouette, alt="") if silhouette else None,
        ui.div(*name),
        class_="gias-species-id",
    )
    meta = ui.div(
        ui.span("🇪🇺 EU IAS Union Concern", class_="gias-eu-badge") if eu_concern else None,
        *[
            ui.div(ui.div(label, class_="gias-stat-label"), ui.div(value if value else "—", class_="gias-stat-value"), class_="gias-stat")
            # Facts held, the "What GIAS holds" matrix's total, the same number everywhere (#264).
            for label, value in (("Facts", n_facts), ("Sources", sources))
        ],
        class_="gias-species-meta",
    )
    return ui.div(identity, meta, class_="gias-species-bar")


def home_ui():
    colours = {"ocean": "#2E9DB5", "kelp": "#2E9E8B", "gold": "#DDA033"}
    principles = [
        ui.div(
            ui.div(step_icon(key, colours[variant], 22), ui.strong(title), class_="gias-principle-head"),
            ui.p(caption, class_="gias-muted mb-0"),
            class_="gias-principle",
        )
        for key, variant, title, caption in PRINCIPLES
    ]
    # One row of five clickable steps (was a step strip plus five cards).
    steps = [
        ui.tags.button(
            ui.div(ui.span(str(i), class_="gias-step-num"), step_icon(key, "#136BAE", 26), class_="gias-step-card-head"),
            ui.div(title, class_="gias-step-card-title"),
            ui.p(desc, class_="gias-muted mb-0"),
            type="button", class_="gias-step-card", onclick=set_input_js("step_info", key),
            aria_label=f"How {title} works",
        )
        for i, (key, _eyebrow, title, desc) in enumerate(SCREENS, start=1)
    ]
    return ui.div(
        ui.div(
            ui.div(
                ui.img(src="images/GuardIAS_icon.png", alt="GIAS shield", width="96", height="96", class_="gias-hero-logo"),
                ui.div(
                    ui.div("G.I.A.S.", class_="gias-wordmark"),
                    ui.div("Intelligence Analyst System", class_="gias-hero-sub"),
                    class_="text-start gias-hero-brand",
                ),
                class_="d-flex flex-wrap align-items-center justify-content-center gap-4 mb-4",
            ),
            ui.h1("One place to assemble what's known about an ", ui.em("invasive species."), class_="gias-hero-title"),
            ui.p(
                "A modern, transparent workspace for aquatic invasion biology. GIAS queries six authoritative "
                "databases simultaneously, discovers relevant literature, and lets you assemble a fully "
                "source-traceable dossier, with every fact approved by you before it joins the knowledge base.",
                class_="gias-hero-lead",
            ),
            ui.input_action_button("home_start", "Start researching", class_="btn-primary btn-lg px-5"),
            class_="gias-hero",
        ),
        ui.output_ui("your_searches"),
        ui.div(*principles, class_="gias-principles"),
        section_title("How to use GIAS",
                      ui.span("Five steps from a species name to a complete dossier. Click a step to see how it works.",
                              class_="gias-muted")),
        ui.div(*steps, class_="gias-steps"),
        ui.div(
            ui.div(ui.strong("Samuel Vander Velpen"), ui.div("Developed as the primary project for Samuel's Master's thesis.", class_="gias-muted")),
            ui.div(
                ui.img(src="images/guardias_logo.png", alt="GuardIAS"),
                ui.img(src="images/NAI_Logo.png", alt="NAI"),
                ui.img(src="images/EN_fundedbyEU_VERTICAL_RGB_Monochrome.png", alt="Funded by the European Union"),
                class_="gias-credit-logos",
            ),
            class_="gias-credit",
        ),
    )


def step_modal(key: str):
    title, body = STEP_CONTENT[key]
    return ui.modal(ui.markdown(body), title=title, size="l", easy_close=True)
