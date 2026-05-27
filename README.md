# Manualscope

QA-style web crawler that produces **feature documentation** of a web application by exploring it like a human tester. Logs in, walks the nav tree, clicks safe controls, captures screenshots and an LLM-generated prose description per screen.

Built with Python 3.11+ and async Playwright. The doc shape is defined in [docs/DOCUMENTATION_FORMAT.md](docs/DOCUMENTATION_FORMAT.md); the crawl behaviour contract lives in [docs/CRAWL_CONTRACT.md](docs/CRAWL_CONTRACT.md).

## What you get per run

```
manualscope-output/
└── <domain>/
    └── <role>/
        ├── index.md                    # app overview + feature list
        ├── sitemap.json                # machine-readable feature/CRUD map
        ├── features/
        │   ├── home.md
        │   ├── reports.md
        │   ├── reports--new-report.md
        │   └── ...
        ├── assets/screenshots/
        │   └── <slug>.png              # one screenshot per feature
        └── reports/
            └── crud_inventory.md       # every classified action observed
```

Each `features/*.md` follows the canonical shape:

```
# <Feature Name>
## Introduction          ← what the feature is, in plain language
## Screens               ← screenshot + caption
## Purpose               ← why it exists in the product
## Outcomes              ← bullets of what a user sees after acting on this screen
## Notes                 ← user-facing edge cases and behavior worth knowing
```

## Install

```bash
uv sync
uv run playwright install chromium
```

(Or use plain `pip install -e .` if you prefer.)

## Configure

A single `manualscope.yaml` describes one or more **runs**, each pinned to a `(role, domain)` pair. Top-level `crawl`, `safety`, `output`, and `llm` blocks are shared.

```yaml
environment: staging
mode: read-only

runs:
  - role: Editor
    start_url: https://app.example.com/
    auth:
      strategy: form
      username: alice@example.com
      password_env: APP_PASSWORD       # name of the env var holding the password
      username_selector: "#username"
      password_selector: "#password"
      submit_selector: "#login"
      success_url_contains: example.com

  - role: Viewer
    start_url: https://app.example.com/
    auth:
      ...

crawl:
  max_pages: 200
  request_delay_ms: 250

safety:
  deny_text:
    - Approve transfer

output:
  base_dir: ./manualscope-output
  layout: "{domain}/{role}"            # placeholders: {domain}, {role}
  include_screenshots: true

llm:
  enabled: true
  provider: ollama                     # or: anthropic
  model: mistral                       # for anthropic: claude-sonnet-4-6
  max_features: 50
```

The default deny-text list (`Delete`, `Remove`, `Logout`, `Pay`, `Send`, etc. — see [docs/SAFETY.md](docs/SAFETY.md)) is merged in automatically; you can only extend it.

## Run

```bash
# Every run defined in manualscope.yaml.
PYTHONPATH=src .venv/bin/python -m manualscope.main --config manualscope.yaml

# One role only.
... -m manualscope.main --role Editor

# Filter by domain (useful if manualscope.yaml lists multiple environments).
... -m manualscope.main --domain app.example.com --role Viewer

# Crawl only a single top-level nav label and merge into the existing sitemap.
... -m manualscope.main --role Editor --feature "Reports"

# Re-render the Markdown without re-crawling (reads each run's sitemap.json,
# re-runs the LLM step, rewrites every .md). Great for tweaking templates.
... -m manualscope.main --rerender

# Headed browser (for debugging the click path):
... -m manualscope.main --headed --verbose --role Editor --feature Settings
```

`--role`, `--domain`, and `--feature` are all case-insensitive, repeatable, and combine as a filter over whatever is declared in `manualscope.yaml` — nothing is hardcoded. Selection rules:

- **No `--role`** → every run in `runs:` executes.
- **`--role X`** → only role `X` runs. Other roles' output dirs are left exactly as they were; pass `--role X --role Y` to refresh both.
- **No `--feature`** → each selected run does a full crawl of its app.
- **`--feature F`** → each selected run crawls only the top-level nav label `F` and merges the result into that run's existing `sitemap.json`, so previously-captured features in the same role aren't lost. Repeatable for multiple features.

Example: `--role Editor --feature "Reports"` refreshes only Editor's *Reports* docs and leaves every other role and every other Editor feature untouched.

## How it crawls

The target apps in scope here are SPAs where every screen shares one URL and navigation is dropdown clicks — so a URL-queue crawl framework wouldn't help. Manualscope walks the navigation as a tree:

1. **Log in once per run.** A fresh browser context per role; no cookie bleed.
2. **Capture the Home/landing page.**
3. **Discover top-level nav labels**, then for each:
   - Click; snapshot the visible nav labels before/after the click.
   - If new labels appeared → it's a parent menu opener. Recurse into each child (re-walking the breadcrumb every iteration so dropdowns stay open).
   - Otherwise → it's a leaf. Screenshot the page, classify every visible button/link as `create / read / update / delete / archive / submit / export / search / navigation / other`, build the CRUD inventory.
4. **For each captured feature, probe every safe action.** "Safe" = anything that isn't `update / delete / archive / submit`. Each probed click that visibly changes the screen becomes a sub-feature (e.g. `Reports — New Report`). Mutating "final action" buttons are hovered for tooltips but never clicked.
5. **Tables → one row only.** When the page primary content is a list view, the crawler explores at most one representative row.
6. **Dedup.** Each screenshot is checked by SHA-256 (exact) and by perceptual hash (dHash with Hamming distance ≤ 4) so near-duplicate pages (cursor highlight, font AA jitter) are dropped.
7. **LLM polish.** For each feature, the crawl observations (headings, actions, forms, CRUD inventory, table state) are sent to the configured LLM in JSON-mode. The response fills the 5 canonical sections; if the LLM is disabled or returns unparseable output, a deterministic fallback fills the same sections from raw observations.

## Safety

Read-only by default. The crawler will **never** click anything classified as `update / delete / archive / submit`, never submit a form, never hit a URL matching the deny-text/-selector list, and never leave the start-URL origin. See [docs/SAFETY.md](docs/SAFETY.md) for the full guardrail model.

## Tech

- **Python 3.11+** with async Playwright.
- **Pydantic** for config validation; **PyYAML** for the config file.
- **Jinja2** for Markdown templates.
- **structlog** for crawl-trace logs.
- **httpx** for the Ollama client; **anthropic** SDK for Claude.
- **Pillow** for screenshot perceptual hashing.
- **No Crawlee.** The SPA's single-URL navigation makes a URL-queue framework unnecessary; the click-traversal logic in [src/manualscope/crawler.py](src/manualscope/crawler.py) drives Playwright directly.

## Layout

```
manualscope/
├── manualscope.yaml          # active config
├── docs/                 # architecture, safety, doc-format, vision
└── src/manualscope/
    ├── main.py           # CLI entry, runs loop, --rerender
    ├── config.py         # pydantic schema for manualscope.yaml
    ├── auth.py           # form-login driver
    ├── crawler.py        # async Playwright nav-tree walker
    ├── crud.py           # action classifier (create/read/update/...)
    ├── llm.py            # Ollama + Anthropic clients (JSON-mode + retry)
    └── report.py         # Jinja templates + sitemap + LLM merge
```

## Limits

- The CRUD classifier is label-text based; obscure labels fall back to `other`.
- "Final action" mutation buttons inside a captured form are detected but never clicked — submission outcomes are not observed.
- The crawler explores one representative row per table; multi-row outcomes (mass-edit toolbars, bulk-action UIs) aren't covered.
- Rate limiting / circuit-breaker described in [docs/SAFETY.md](docs/SAFETY.md) §4 is not implemented yet; the per-request delay (`crawl.request_delay_ms`) is the only throttle today.
