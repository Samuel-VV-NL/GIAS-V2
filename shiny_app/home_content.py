# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors
"""
Home page copy for the Shiny app.

Pure data: step explainers, principle cards, flow strip and screen cards.
"""

STEP_CONTENT = {
    "search": (
        "Search & ingest",
        """
Enter a species name and GIAS will attempt to match it to an accepted Latin binomial.
For the most reliable results, use the Latin name directly.
Common names and misspellings are accepted, but always verify that the resolved name
matches the species you intended before relying on the results.

Once matched, GIAS expands the name to all known synonyms and name variants.

**What to do:**
1. Type the species name in the search field.
2. Click **Fetch Species Data**.
3. GIAS queries **six databases simultaneously** (GBIF, IUCN, EASIN, CABI, WRiMS,
   AquaNIS) across every synonym variant — this takes 30–60 seconds.
4. Per-source status is shown in real time. Any failures are reported clearly.

After the run, you land on the Knowledge base dashboard automatically.
        """,
    ),
    "dashboard": (
        "Knowledge base dashboard",
        """
All collected data organised by research category (ecology, distribution, impacts,
management, …). Every data point is pinned to its exact source.

**What to do:**
- Browse topic cards — click **↗ inspect** to read the raw facts for any topic.
- Where sources disagree on taxonomy (rank or authority), a conflict box shows all values
  side by side. GIAS never silently resolves these — you decide what to keep.
  Other fields list every source's value without flagging.
- The stats bar (fields · sources) gives an honest count of what has been filled.

From here you can go to Deep research to supplement with literature.
        """,
    ),
    "research": (
        "Deep research",
        """
Discover relevant studies. The first run queries all sources at once — Semantic
Scholar, OpenAlex, Europe PMC, DOAJ, Google Scholar, and Tavily (institutional /
grey literature). "Load more sources" pulls additional results from the four core
academic databases.

**What to do:**
1. Select one or more **topics** to target — the search focuses on filling those gaps.
2. Optionally set filters: publication year range, citation count minimum.
3. Click **Run research**. GIAS returns ranked source cards with abstracts.
4. Click any source card to open it in the right panel and start analyzing it.

The beta custom-topic agent lets you define topics not in the standard taxonomy —
it is clearly flagged as last-resort because quality is lower.
        """,
    ),
    "extract": (
        "Analyze & extract facts",
        """
After opening a source in Deep Research, GIAS reads the full text and extracts
structured facts topic by topic — nothing is written to the knowledge base until
you approve it.

**What to do:**
1. Click **Analyze** — AI gives an overview of the paper and suggests which topics
   it can contribute to.
2. Click **Extract** — the pipeline pulls facts for each selected topic.
3. Review the extracted facts per topic: uncheck any you want to discard.
4. Click **Merge** — only the facts you kept are added to the knowledge base,
   filed under their topic and tagged with the source paper.

Facts are session-only and do not overwrite the original database data.
        """,
    ),
    "report": (
        "Build report",
        """
Compile everything you have approved into a formatted intelligence dossier,
ready to export as a structured PDF.

**What to do:**
1. Choose which **topics** to include — uncheck anything not relevant to your brief.
2. Pick a **reference style** (Numbered, APA, Harvard, Vancouver).
3. Click **Build report** — the PDF preview appears when it is done.
4. Download the report (zip) **to share**, or **for your own use** (every paper in
   full, with its PDF: check the licences before you pass it on), or the **PDF only**.

**The report package:** extract the zip and open `index.html`. It is the report,
with every citation one click from the passage in its paper (highlighted) or the
database record. Each paper has its own folder in `papers/` (its page and, where
allowed, its PDF); `data/facts.csv` holds the facts for a spreadsheet, with every
column explained in `data/README.txt`.

The structured mode uses no AI in report assembly — every sentence traces to a
specific source record.
        """,
    ),
}


PRINCIPLES = [
    ("dashboard", "ocean",
     "One place, many sources",
     "Six biodiversity databases and scientific literature — "
     "queried together, presented in one workspace."),
    ("search", "kelp",
     "Every fact, fully traced",
     "Each data point keeps its origin: database, paper, page. "
     "You always know where the information came from."),
    ("extract", "gold",
     "AI works, you lead",
     "AI handles the hours of searching, aggregating, and extracting. "
     "You pick the topics, shape the report, and your domain expertise stays central."),
]


FLOW_STEPS = [
    ("search",    "Search & ingest"),
    ("dashboard", "Knowledge base"),
    ("research",  "Deep research"),
    ("extract",   "Analyze & extract"),
    ("report",    "Build report"),
]


SCREENS = [
    ("search",    "01 · ingest",   "Search & ingest",
     "From a name to its synonyms to six databases in parallel, narrated step by step."),
    ("dashboard", "02 · centrepiece", "Knowledge base",
     "All collected facts by topic; taxonomic & distribution conflicts surfaced, never hidden."),
    ("research",  "03 · discovery",   "Deep research",
     "Searches academic databases and web sources for relevant studies."),
    ("extract",   "04 · extraction",  "Analyze & extract",
     "AI-proposed facts, one by one — nothing added without your approval."),
    ("report",    "05 · output",      "Build report",
     "Curate topics, pick citation style, download the PDF and its evidence package."),
]
