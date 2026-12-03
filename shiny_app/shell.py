# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
GIAS Shiny shell (#105): theme, sidebar rail, journey spine, species context
bar and Home. UI builders only; the server logic stays in app.py.

Layout and copy follow the Streamlit app (see the wiki's Shiny Flow Map).
"""

import json
from pathlib import Path
from urllib.parse import quote

from shiny import ui

from frontend.utils.home_content import FLOW_STEPS, PRINCIPLES, SCREENS, STEP_CONTENT
from frontend.utils.icons import STEP_ICONS, _svg_wrap

# Tokens from .streamlit/config.toml, so both apps share one palette.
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

HEAD = ui.head_content(
    ui.tags.link(rel="icon", type="image/png", href="images/GuardIAS_icon.png"),
    ui.tags.link(
        rel="stylesheet",
        href="https://fonts.googleapis.com/css2?family=Hanken+Grotesk:ital,wght@0,400;0,500;0,600;0,700;0,800;1,400;1,500;1,600&display=swap",
    ),
    # Versioned by modification time so browsers fetch a changed stylesheet
    # after a deploy instead of using a cached copy.
    ui.tags.link(rel="stylesheet", href=f"www/gias.css?v={int((Path(__file__).parent / 'www' / 'gias.css').stat().st_mtime)}"),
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

_STATE_STROKE = {"done": "#DDA033", "active": "#ffffff", "todo": "rgba(255,255,255,.35)"}


def step_icon(key: str, stroke: str, size: int = 22):
    return ui.HTML(_svg_wrap(STEP_ICONS.get(key, ""), stroke=stroke, size=size))


def help_icon(text: str, placement: str = "auto"):
    """A small ⓘ with the explanation in a tooltip (Streamlit's help= texts)."""
    return ui.tooltip(ui.span("ⓘ", class_="gias-help", tabindex="0", aria_label="Help"), text, placement=placement)


def with_help(label, text: str):
    return ui.span(label, " ", help_icon(text))


def set_input_js(input_id: str, value) -> str:
    """onclick JS that sends `value` (JSON-able; our own values only) to input_id as an event."""
    return f"Shiny.setInputValue({json.dumps(input_id)}, {json.dumps(value)}, {{priority: 'event'}})"


def step_states(view: str, has_species: bool, has_merged: bool, has_report: bool) -> dict[str, str]:
    """done / active / todo per journey step. Only the open page is "active";
    a step is "done" by its result, not by being visited. (Streamlit marked the
    knowledge base active on every page once a species was loaded, which read
    as a second selection.)"""
    done = {"home": True, "search": has_species, "knowledge_base": has_species,
            "research": has_merged, "report": has_report}
    return {key: "active" if key == view else "done" if done[key] else "todo" for key, _, _ in STEPS}


def spine_ui(states: dict[str, str], view: str, has_species: bool):
    """The journey spine. Icon colour is the only state signal; later steps are
    locked until a species is loaded."""
    rows = []
    for i, (key, label, icon) in enumerate(STEPS):
        stroke = _STATE_STROKE[states[key]]
        content = (step_icon(icon, stroke), ui.span(label))
        if key in OPEN_STEPS or has_species:
            classes = "gias-step is-current" if key == view else "gias-step"
            rows.append(ui.tags.a(*content, href="#", class_=classes, onclick=set_input_js("nav_to", key) + "; return false;"))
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
            ui.strong("⚠ Disclaimer"),
            ui.div("GIAS assists your research. It does not replace your judgment."),
            ui.tags.ul(
                ui.tags.li("Coverage is not guaranteed. Not every fact about a species will be found."),
                ui.tags.li("AI can make mistakes. Always verify against the original sources."),
                ui.tags.li("Your expertise stays essential for interpretation and decisions."),
                ui.tags.li("Inactive sessions are automatically cleared after 5 hours."),
            ),
            class_="gias-disclaimer",
        ),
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
    )


def species_bar_ui(species: str, original: str, n_variants: int, silhouette: str | None,
                   eu_concern: bool, n_fields, n_sources):
    """Species context bar shown above every view once a species is loaded."""
    name = [ui.div(species, class_="gias-species")]
    if original and original.lower() != species.lower():
        name.append(ui.p(f"Your original input: {original}", class_="gias-species-sub"))
    if n_variants > 1:
        name.append(ui.p(f"{n_variants} name variants searched", class_="gias-species-sub"))
    identity = ui.div(
        ui.img(src=silhouette, alt="") if silhouette else None,
        ui.div(*name),
        class_="gias-species-id",
    )
    meta = ui.div(
        ui.span("🇪🇺 EU IAS Union Concern", class_="gias-eu-badge") if eu_concern else None,
        *[
            ui.div(ui.div(label, class_="gias-stat-label"), ui.div(value if value else "—", class_="gias-stat-value"), class_="gias-stat")
            for label, value in (("Fields", n_fields), ("Sources", n_sources))
        ],
        class_="gias-species-meta",
    )
    return ui.div(identity, meta, class_="gias-species-bar")


def home_ui():
    principles = [
        ui.card(
            ui.div(step_icon(key, {"ocean": "#2E9DB5", "kelp": "#2E9E8B", "gold": "#DDA033"}[variant], 20)),
            ui.strong(title),
            ui.p(caption, class_="gias-muted mb-0"),
        )
        for key, variant, title, caption in PRINCIPLES
    ]
    flow = []
    for i, (key, label) in enumerate(FLOW_STEPS):
        flow.append(ui.div(step_icon(key, "#136BAE", 24), ui.span(label), class_="d-flex flex-column align-items-center gap-1"))
        if i < len(FLOW_STEPS) - 1:
            flow.append(ui.span("→", class_="gias-muted"))
    screens = [
        ui.card(
            ui.div(
                ui.div(step_icon(key, "#136BAE", 32), class_="gias-thumb"),
                ui.div(
                    ui.div(eyebrow, class_="small fw-semibold", style="color:var(--cyan-600);letter-spacing:.06em;"),
                    ui.h5(title),
                    ui.p(desc, class_="gias-muted"),
                    ui.tags.button("How this step works →", type="button", class_="btn btn-outline-primary btn-sm",
                                   onclick=set_input_js("step_info", key)),
                    style="min-width:0;",
                ),
                class_="d-flex gap-3 align-items-start",
            ),
            class_="gias-step-card",
        )
        for key, eyebrow, title, desc in SCREENS
    ]
    return ui.div(
        ui.div(
            ui.div(
                ui.img(src="images/GuardIAS_icon.png", alt="GIAS shield", width="110", height="110"),
                ui.div(
                    ui.div("G.I.A.S.", class_="gias-wordmark"),
                    ui.div("Intelligence Analyst System", class_="gias-hero-sub"),
                    style="text-align:left;",
                ),
                class_="d-flex flex-wrap align-items-center justify-content-center gap-4 mb-4",
            ),
            ui.h1("One place to assemble what's known about an ", ui.em("invasive species.", style="color:var(--cyan-600);"),
                  style="font-weight:500;color:var(--ocean-900);text-align:left;"),
            ui.p(
                "A modern, transparent workspace for aquatic invasion biology. GIAS queries six authoritative "
                "databases simultaneously, discovers relevant literature, and lets you assemble a fully "
                "source-traceable dossier — with every fact approved by you before it joins the knowledge base.",
                class_="tagline", style="text-align:left;",
            ),
            ui.input_action_button("home_start", "Start researching →", class_="btn-primary btn-lg px-5"),
            class_="gias-hero",
        ),
        ui.output_ui("your_searches"),
        ui.layout_column_wrap(*principles, width="240px"),
        ui.div("How to use GIAS", class_="gias-eyebrow"),
        ui.p("Five steps from a species name to a complete intelligence dossier. Click any step below to learn what it does and what to do."),
        ui.div(*flow, class_="d-flex flex-wrap align-items-center justify-content-center gap-3 p-3 mb-3 gias-card-paper border rounded-3"),
        ui.layout_column_wrap(*screens, width="360px"),
        ui.div(
            ui.div(ui.strong("Samuel Vander Velpen"), ui.div("Developed as the primary project for Samuel's Master's thesis.", class_="gias-muted")),
            ui.img(src="images/guardias_logo.png", alt="GuardIAS"),
            ui.img(src="images/NAI_Logo.png", alt="NAI"),
            ui.img(src="images/EN_fundedbyEU_VERTICAL_RGB_Monochrome.png", alt="Funded by the European Union"),
            class_="gias-credit",
        ),
    )


def step_modal(key: str):
    title, body = STEP_CONTENT[key]
    return ui.modal(ui.markdown(body), title=title, size="l", easy_close=True)
