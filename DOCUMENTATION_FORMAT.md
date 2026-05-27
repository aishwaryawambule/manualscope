# Documentation Output Format

The primary deliverable of a Manualscope run is a **feature documentation set** describing the crawled web application, written so a non-technical reader (PM, support, new user) can read it top-to-bottom.

## Design principle — facts vs. prose

Each feature page separates two kinds of content, so it is **detailed and trustworthy** regardless of which model runs:

- **Factual sections** are rendered **deterministically** from what the crawler actually observed — navigation path, available actions, form fields, list columns/state, related features. They cannot be fabricated.
- **Narrative prose** (the Overview) is written by an LLM but constrained to the observed facts and passed through a **model-independent validation gate** (`validation.py`). The gate rejects any value containing meta/fabrication phrasing (crawler, exploration, "a representative row", screenshots, …) and falls back to deterministic text. The default model is local; a frontier model is used automatically when an API key is available — the validation gate makes the output trustworthy either way.

## Output Tree

```
manualscope-output/
└── {domain}/{role}/
    ├── index.md                    # app overview + feature list
    ├── sitemap.json                # machine-readable map of features → states
    ├── features/
    │   ├── reports.md
    │   ├── reports--new-report.md
    │   └── ...
    ├── assets/screenshots/
    │   └── <slug>.png
    └── reports/
        └── crud_inventory.md        # every classified action observed
```

_Planned / not yet implemented: `index.html`, `flows/` journey pages, and the Layer‑2 QA reports (broken-links, console-errors, accessibility)._

## `index.md` — App Overview

A one-page summary containing:

- App name (from `<title>`) and base URL.
- **Plain-language summary**: what the app does and its main feature areas.
- **Crawl metadata**: crawl date and number of features discovered.
- **Feature index**: a bulleted list of every feature (sub-features noted as _"under <parent>"_) with a one-line description, linking to its detail page.
- **Skipped (safety)**: any controls that were not exercised because they matched the deny-text list.

## Per-Feature Page

Every feature gets one Markdown page with this **fixed structure**. Sections marked _(conditional)_ are omitted when there is nothing to show.

```markdown
# <Feature Name>

## Overview
Two short paragraphs, plain language (model-written, fact-grounded, and
validated): what the screen is for, and why the feature exists. Falls back
to deterministic text if the model output is rejected.

## How to get here
The navigation path to reach the screen, e.g. **Reports → New Report**.
Derived from the breadcrumb.

## What you can do
The available actions, grouped from the classified action inventory:
- **Browse / view:** read-only actions (View, Search, Refresh, …)
- **Add new:** form-openers (Add, Create, New, …)
- **Manage records:** data-changing actions (Edit, Delete, …)

## What you enter   (conditional — only if the screen has forms)
A table of each form's fields:

| Field | Type | Required |
|-------|------|----------|
| Name  | text | yes      |

## What's shown    (conditional)
List columns and current state (empty / N records), tabs, or page sections.

## Related features (conditional)
Links to the parent, sibling, and child features.

## Screen
The screenshot, with a one-line caption describing the state shown.
```

## Flow Pages (planned — not yet implemented)

When Manualscope detects a sequence of pages that form a single user journey (e.g. Create Invoice = pick customer → add line items → review → confirm), it will emit a **flow page** under `flows/` with the goal, the ordered steps (each with a screenshot and a link to its feature page), and branch/edge-case notes.

## `sitemap.json` — Machine-Readable Map

One entry per feature, for downstream tooling (LLM ingestion, diffing across runs):

```json
{
  "app": { "name": "Example", "base_url": "https://app.example.com" },
  "crawled_at": "2026-05-27T10:00:00Z",
  "features": [
    {
      "id": "reports",
      "name": "Reports",
      "parent": null,
      "urls": ["https://app.example.com/reports"],
      "actions": ["View", "Search", "Refresh"],
      "forms": [ { "name": "new-report", "fields": [ { "label": "Name", "type": "text", "required": "yes" } ] } ],
      "screenshots": ["assets/screenshots/reports.png"],
      "breadcrumbs": ["Reports"],
      "has_table": true,
      "table_row_count": 0,
      "table_columns": ["Name", "Status"],
      "tabs": ["All", "Active", "Draft"],
      "crud_inventory": [ { "label": "Refresh", "class": "read", "observable_effect": "", "selector_hint": "button", "would_modify": false } ],
      "related": ["reports--new-report"]
    }
  ],
  "skipped": []
}
```

## `reports/crud_inventory.md`

A per-feature table of every classified control: `Action | Class | Modifies? | Selector`. This is the audit trail behind each page's "What you can do" section.

## Writing Style Rules (enforced in the renderer)

- **Facts are deterministic.** The How-to-get-here / What-you-can-do / What-you-enter / What's-shown / Related sections come straight from observed data and never call the model.
- **Prose is gated.** The Overview is validated against the forbidden-phrase list; rejected text is replaced with deterministic fallback. The reader must never be able to tell the docs were generated automatically.
- **No invented specifics.** The model is told to use only the supplied facts and must not introduce a field, column, action, record, or outcome that wasn't observed.
- **Present tense, second person** ("You can…", "This screen shows…"). No selectors, status codes, or code identifiers in the prose.
- **One feature, one page.** Sub-features link out (Related) rather than nesting deeply.
- **Never include credentials, tokens, or PII.** The renderer redacts known sensitive fields (password, token, ssn, credit-card patterns).
