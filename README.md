# G.I.A.S — GuardIAS Intelligence Analyst System

<div align="center">

![GuardIAS](shiny_app/www/images/GuardIASleftlogowhite.png)

**AI-Powered Aquatic Invasive Species Research Platform**

[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Shiny](https://img.shields.io/badge/shiny-1.9-447099.svg)](https://shiny.posit.co/py/)
[![Haystack](https://img.shields.io/badge/haystack-2.18-009688.svg)](https://haystack.deepset.ai/)

*Part of the EU Horizon GuardIAS Project*

</div>

---

## Overview

**G.I.A.S** (GuardIAS Intelligence Analyst System) turns invasive aquatic species research from a
multi-hour manual process into an automated workflow taking minutes. A user types a species name;
GIAS aggregates data from six biodiversity databases across all taxonomic synonyms, organises it
into a fixed topic model, lets the user deep-research individual papers, and renders a cited PDF
intelligence report. Every fact carries its source — provenance and human oversight are the core
design value.

The platform serves diverse stakeholders — from technical specialists to policy makers — without
requiring database expertise.

### What Problem Does It Solve?

Invasive species researchers typically spend hours manually:
- Searching multiple databases for species information
- Compiling data from disparate sources
- Finding relevant scientific literature
- Cross-referencing synonym name variants
- Synthesising information into coherent reports

**G.I.A.S automates this entire workflow** whilst ensuring every statement traces back to its
original source and keeping humans in control of data interpretation.

---

## The Five-Screen Journey

The Shiny app's sidebar is a "journey spine" through five screens (`shiny_app/shell.py`):

1. **Home** — landing page; explains the workflow.
2. **Search** — type a species; the data-aggregation pipeline queries the six biodiversity
   databases in parallel across all synonyms; every record becomes a fact in the species' fact
   memory, filed under a topic by a fixed mapping table.
3. **Knowledge Base** — the fact memory as topic cards; every fact shows its source and
   conflicts between databases are surfaced. **Insights** charts read the same facts.
4. **Deep Research** — the source-finding pipeline discovers papers; the extraction pipeline pulls
   verified, verbatim facts from approved PDFs.
5. **Report** — the report-generation pipeline filters topics, writes narrative prose, builds a
   distribution map, and renders a cited PDF.

---

## Key Features

### Multi-Database Integration
Simultaneously queries six authoritative biodiversity databases:
- **GBIF** (Global Biodiversity Information Facility) — taxonomy, occurrences, distributions
- **WoRMS/WRiMS** (World Register of Marine / Introduced Marine Species) — marine species authority, biological traits
- **IUCN Red List** — conservation status, population trends, habitat data
- **EASIN** (European Alien Species Information Network) — invasive species alerts, EU regulatory status
- **AquaNIS** (Aquatic Non-Indigenous Species Database) — introduction records, invasion pathways
- **CABI** — invasive species datasheets via SPARQL endpoint

### Synonym-Aware Querying
Automatically searches under all known scientific name variants for comprehensive coverage without
manual cross-referencing. The system validates species names using AI and iterates through all
synonyms when querying databases.

### One Traceable Fact Memory
Every database record and every approved paper passage is one fact with a stable id, its source
record or passage, a status (kept, removed, dropped) and the reason. Topics come from a fixed
mapping table, never from an AI label, so the same search always files facts the same way. The
memory is derived from the files on disk and rebuilt when they change (`core/fact_memory/`).

### Interactive Dashboard (Knowledge Base)
Presents aggregated data in an accessible format for stakeholders with varying technical
backgrounds:
- Species overview with imagery and taxonomic classification
- The 9 research topics (see below)
- Source chips on every data point
- Conflict highlighting when databases disagree
- Static Plotly choropleth distribution maps (world + Europe), shared with the report

### Deep Research Mode
Discovers and processes academic literature with human oversight:

**Finding sources:**
- Queries six academic and grey-literature sources in parallel: Semantic Scholar, Europe PMC,
  OpenAlex, DOAJ, Google Scholar, and Tavily
- Results deduplicated by DOI across all sources
- Users review and approve sources before any extraction

**Extracting information:**
- AI extracts **only explicitly stated facts** from approved sources
- Strict anti-hallucination protocols prevent adding external knowledge
- Extracted facts return verbatim quotes and link back to source paper and author(s)
- Merging a paper approves its ticked facts; the knowledge base shows them as paper facts

### Report Generation
Synthesises all gathered information into a comprehensive PDF species intelligence report:
- **PDF output** rendered from Jinja2 HTML templates via **WeasyPrint**
- Narrative prose written under a strict anti-hallucination prompt (formatter, not interpreter)
- **Four reference styles:** numbered `[1]`, APA 7th, Harvard, Vancouver superscript
- Includes species image/silhouette, EU distribution map, GuardIAS logo, and citations
- Inline PDF preview and one-click download from the Report screen
- Covers both database and research-extracted data
- **Evidence package** built with every report: one zip with the PDF, a `START_HERE.html`
  guide, a provenance diagram (report sections → sources → facts, offline), each paper with
  its passages highlighted, the database replies as received, and the facts as CSV/SQLite with
  every column explained

---

## The 9 Research Topics

Defined once in `core/registries/topic_registry.py` (the single source of truth used by
aggregation, extraction, knowledge base, and report):

1. **Taxonomic Identity**
2. **Biological Traits**
3. **Distribution & Status**
4. **Habitat & Ecology**
5. **Species Interactions**
6. **Impacts**
7. **Introduction & Spread Pathways**
8. **Management & Biosecurity**
9. **Detection & Monitoring**

---

## Architecture at a Glance

- **Stack:** Shiny for Python (UI) + plain Python steps; Haystack for the Mistral model calls,
  chat messages and tool calls. No database server — all state is files under a per-workspace
  `cache/<workspace-id>/` tree.
- **LLM:** Mistral (via `mistral-haystack`). Every AI step is a small single-purpose agent built by
  a generator factory from `agents.json`. There is no OpenAI/Anthropic in the runtime.
- **Data flow:** `species name` → raw API JSON (`raw_api_data/`) → optional research extraction
  (`extracted_data/`) and approval → fact memory (`fact_memory/`) → knowledge base, insights and
  report PDF.

---

## Installation

### Prerequisites

- Python 3.10+
- pip package manager
- Git
- System libraries for WeasyPrint and Plotly map export (Linux): `chromium`,
  `libpango-1.0-0`, `libpangocairo-1.0-0`, `libgdk-pixbuf-2.0-0`, `libffi-dev`
  (see `packages.txt`; `deploy/Containerfile` installs them)

### Setup

**1. Clone**
```bash
git clone https://github.com/Samuel-VV-NL/GuardIAS.git
cd GuardIAS/GIAS
```

**2. Virtual environment**
```bash
# Linux/macOS
python3 -m venv venv
source venv/bin/activate

# Windows
python -m venv venv
venv\Scripts\activate
```

**3. Install dependencies**
```bash
pip install -r requirements.txt
```

**4. Configure API keys**

GIAS reads all keys from `.streamlit/secrets.toml` (the folder name is historical; #154 decides
where keys live). The repo ships a template —
copy it and fill in your own keys to run your own instance:

```bash
# Linux/macOS
cp .streamlit/secrets.toml.example .streamlit/secrets.toml

# Windows
copy .streamlit\secrets.toml.example .streamlit\secrets.toml
```

Then open `.streamlit/secrets.toml` and paste your keys between the quotes. Leave
optional keys blank to skip that source — GIAS runs without them:

```toml
# Required — AI model (extraction + narrative generation)
MISTRAL_API_KEY = ""

# Required — grey-literature search / source finding
TAVILY_API_KEY = ""

# Optional — Google Scholar search via SerpAPI (skipped without it)
SERPAPI_KEY = ""

# Optional — OpenAlex (free key; "Find more" pages past the first need it)
OPENALEX_API_KEY = ""

# Optional — IUCN Red List conservation status (higher rate limits)
IUCN_API_KEY = ""

# Optional — AquaNIS aquatic invasive species database
AQUANIS_API_KEY = ""

# Optional — contact email sent in User-Agent headers to API providers
# CONTACT_EMAIL = "your@email.com"
```

**Get API keys:**
- **Mistral AI** *(required)*: [console.mistral.ai/api-keys](https://console.mistral.ai/api-keys/)
- **Tavily** *(required)*: [app.tavily.com](https://app.tavily.com/)
- **SerpAPI** *(optional — Google Scholar)*: [serpapi.com](https://serpapi.com/manage-api-key)
- **IUCN** *(optional)*: [api.iucnredlist.org](https://api.iucnredlist.org/)
- **AquaNIS** *(optional)*: institutional registration at [aquanis.org](https://www.aquanis.org/)

`secrets.toml` is git-ignored — your keys never get committed.

---

## Quick Start

```bash
uvicorn shiny_app.app:app --port 8000
```

The app opens at `http://localhost:8000`. `deploy/` holds the container setup (two app copies
behind nginx, routed by workspace).

For quick test searches, start it with `GIAS_GBIF_TEST_MODE=1`: GBIF then sends only its first
20 records per species list instead of all of them. The test suite sets this itself.

### Basic Workflow

1. **Search** — type a scientific name (e.g. `Dreissena polymorpha`). All databases are queried
   simultaneously across every known name variant.
2. **Knowledge Base** — explore aggregated data across the 9 topics; check source chips and
   database conflicts.
3. **Deep Research** *(optional)* — discover additional papers, approve relevant ones, run AI
   extraction; merging a paper adds its ticked facts to the knowledge base.
4. **Report** — pick topics and a reference style, generate the PDF, preview inline, and download.

---

## Project Structure

Code is organised around four functional domains under `functionalities/`, shared infrastructure
in `core/`, and the Shiny UI in `shiny_app/`.

```
GIAS/
├── requirements.txt
├── packages.txt                    # System libs (chromium for map PNGs, pango for WeasyPrint)
├── deploy/                         # Containerfile, compose (two app copies + nginx)
│
├── shiny_app/                      # The app: one module per screen
│   ├── app.py                      #   UI layout + server; run: uvicorn shiny_app.app:app
│   ├── shell.py, home_content.py   #   sidebar journey spine, home page
│   ├── species_search.py           #   Search screen job
│   ├── knowledge_base.py           #   Knowledge base cards, identity, map
│   ├── insights.py                 #   charts and tables from the fact memory
│   ├── research.py, research_service.py   # Deep research screen + its jobs
│   ├── jobs.py, workspace_state.py #   workspace-owned background jobs and state
│   └── www/                        #   CSS, vendored JS, images
│
├── functionalities/
│   ├── data_aggregation/           # Species search: name resolution, 6 database connectors,
│   │                               #   database_field_mapping.json (field → topic table)
│   ├── source_finding/             # Literature discovery (6 sources) + PDF fetching
│   ├── extraction/                 # Prepare PDF once → AI extraction → AI verification → save
│   └── report_generation/          # Report steps → Jinja2 templates → WeasyPrint PDF
│
├── core/
│   ├── fact_memory/                # The fact memory: evidence, observations, views
│   ├── registries/                 # topic_registry.py (9 topics) + context_registry
│   ├── services/                   # species resolver, gazetteer, place judge, passage tagger
│   ├── figures/                    # Altair charts for Insights and the report
│   ├── dashboard/                  # identity card, overview metrics, database links, images
│   ├── cache_layer/, utils/        # raw data store, workspace snapshot, config, cache paths
│   ├── accounts/, monitoring/      # sign-in mapping, usage metrics
│
├── cache/                          # Runtime, one folder per workspace
│   └── {workspace_id}/             #   raw_api_data / extracted_data / fact_memory / documents
│
└── .streamlit/secrets.toml         # API keys (create this; the path is kept until #154)
```

---

## Data Sources

### Biodiversity databases (Search)
| Source | Coverage | Data provided |
|--------|----------|---------------|
| **GBIF** | 2B+ occurrence records | Taxonomy, synonyms, vernacular names, distributions, occurrences, habitat |
| **WoRMS/WRiMS** | 250k+ marine species | Authoritative marine taxonomy, biological attributes, measurements, status |
| **IUCN Red List** | 150k+ assessed species | Conservation status, population trends, habitat, threats, actions |
| **EASIN** | European alien species registry | Invasive alerts, EU regulatory status, pathways, distributions |
| **AquaNIS** | Global aquatic NIS | Introduction events, establishment records, pathways, regional distributions |
| **CABI** | Global datasheets (SPARQL) | Invasive profiles, host ranges, impacts, management |

### Academic & grey literature (Deep Research)
Six sources queried in parallel: **Semantic Scholar**, **Europe PMC**, **OpenAlex**, **DOAJ**,
**Google Scholar** (capped per run to protect quota), and **Tavily** (grey literature, government
and institutional documents). Results are deduplicated by DOI and approved by the user before
extraction.

---

## Design Principles

- **Multi-stakeholder accessibility** — usable by specialists, biologists, and policy makers alike.
- **Complete traceability** — every statement traces back to its source, with author attribution
  for academic material.
- **Human-in-the-loop** — users approve research sources before extraction and control the final
  report.
- **Data integrity** — original source data is never modified; AI only organises and links related
  concepts.
- **Efficiency** — the research workflow is compressed from hours to minutes without sacrificing
  rigour.
- **Privacy** — usage metrics record counts and timings per workspace, never prompts, documents
  or IP addresses: see [docs/monitoring-privacy.md](docs/monitoring-privacy.md).

---

## Roadmap

**Now**
- Six-database aggregation with synonym-aware iteration
- One traceable fact memory: 9 topics, source attribution and conflict detection
- Deep-research literature discovery (6 sources) + verified PDF extraction
- PDF report generation (WeasyPrint) with four reference styles

**Planned**
- Risk-assessment analytical capabilities
- Management-recommendation synthesis
- Multi-species batch processing

---

## Contact

**GuardIAS Project** — [guardias.eu](https://guardias.eu/)

**Developer** — Samuel Vander Velpen
[LinkedIn](https://linkedin.com/in/samuel-vander-velpen-910b31138) ·
[GitHub Issues](https://github.com/Samuel-VV-NL/GuardIAS/issues)

**Acknowledgements** — with thanks to **Julian Maclaren** and **Cris Lovell-Smith** for their
contributions to this project.

---

<div align="center">

**Funded by the European Union**

![EU Funded](shiny_app/www/images/EN_FundedbytheEU_RGB_WHITE%20Outline.png)

</div>
</content>
</invoke>
