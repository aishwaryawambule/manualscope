"""Playwright-driven crawler.

Strategy:
  1. Log in once.
  2. Discover the navigation menu (sidebar / topnav).
  3. Walk the menu as a tree.
     - Items WITH children (parents) are expanded but NOT screenshotted.
     - Items WITHOUT children (leaves) are clicked, awaited, and screenshotted.
  4. For each visited leaf, record: feature name, URL, page title, primary
     headings, action buttons, forms, links — enough to render a feature page.

Screenshot file naming: <feature-slug>__<action-slug>.png  (action = leaf label).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

import structlog
from playwright.async_api import Locator, Page

from .config import Config
from .crud import CrudAction, classify, is_junk_label, is_mutating

log = structlog.get_logger()

NAV_CONTAINER_SELECTORS = [
    "nav",
    "[role='navigation']",
    "aside",
    ".sidebar",
    ".side-nav",
    ".main-nav",
    ".menu",
    "#sidebar",
    "#nav",
]

# Patterns that are clearly noise / off-app.
SKIP_LABEL_PATTERNS = re.compile(
    r"^(skip to|toggle|search|profile|account|notification|help|support|"
    r"home|dashboard logo|menu)$",
    re.IGNORECASE,
)


def slugify(text: str) -> str:
    text = text.strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "item"


def compute_new_children(
    before: list[tuple[str, str]],
    after: list[tuple[str, str]],
    *,
    parent_label: str,
    deny_text_lower: set[str],
) -> list[tuple[str, str]]:
    """Return the ``(label, href)`` of nav items that became visible after a
    parent was clicked.

    Identity is the ``(text, key)`` pair — NOT text alone — so a child whose
    label duplicates another nav item elsewhere on the page (e.g. a top-level
    ``Reports`` and a ``Reports`` nested under ``Billing``) is still detected
    as a new child instead of being cancelled out by the duplicate.
    Output is de-duplicated by label so the same child isn't recursed twice.
    """
    before_keys = {(t, h) for t, h in before}
    seen_text: set[str] = set()
    out: list[tuple[str, str]] = []
    for text, href in after:
        if (text, href) in before_keys:
            continue
        if text == parent_label:
            continue
        if SKIP_LABEL_PATTERNS.search(text):
            continue
        if text.lower() in deny_text_lower:
            continue
        if text in seen_text:
            continue
        seen_text.add(text)
        out.append((text, href))
    return out


@dataclass
class FormDoc:
    name: str
    fields: list[dict[str, str]] = field(default_factory=list)


@dataclass
class FeatureDoc:
    name: str
    slug: str
    parent: str | None
    url: str
    title: str
    headings: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    links: list[dict[str, str]] = field(default_factory=list)
    forms: list[FormDoc] = field(default_factory=list)
    screenshot: str | None = None
    breadcrumbs: list[str] = field(default_factory=list)
    crud_inventory: list[CrudAction] = field(default_factory=list)
    has_table: bool = False
    table_row_count: int = 0
    table_columns: list[str] = field(default_factory=list)
    tabs: list[str] = field(default_factory=list)


@dataclass
class CrawlResult:
    app_name: str
    base_url: str
    features: list[FeatureDoc] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


class Crawler:
    def __init__(
        self,
        config: Config,
        page: Page,
        feature_filter: tuple[str, ...] = (),
    ) -> None:
        self.config = config
        self.page = page
        self.deny_text_lower = {t.lower() for t in config.safety.deny_text}
        self.visited_urls: set[str] = set()
        self.visited_labels: set[str] = set()
        self.screenshot_hashes: dict[str, str] = {}  # hash → screenshot relpath
        self.result = CrawlResult(app_name="", base_url=config.start_url)
        self.screenshots_dir = config.screenshots_dir
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        # Case-insensitive set of top-level nav labels to limit traversal to.
        # Empty = crawl everything.
        self.feature_filter = {f.strip().lower() for f in feature_filter if f.strip()}

    # ---------- nav discovery ----------

    async def find_nav_container(self) -> Locator | None:
        """Pick the nav container with the most visible clickable items."""
        best: Locator | None = None
        best_count = 0
        for sel in NAV_CONTAINER_SELECTORS:
            loc = self.page.locator(sel)
            try:
                total = await loc.count()
            except Exception:  # noqa: BLE001
                continue
            for i in range(min(total, 5)):
                cand = loc.nth(i)
                try:
                    if not await cand.is_visible():
                        continue
                    inner = await cand.locator(
                        "a:visible, button:visible, [role='menuitem']:visible"
                    ).count()
                except Exception:  # noqa: BLE001
                    continue
                if inner > best_count:
                    best_count = inner
                    best = cand
        return best

    async def list_top_level_items(self, container: Locator) -> list[Locator]:
        """Pick visible clickable items inside the nav. Heuristic: anchors and
        buttons that have non-empty text."""
        # Prefer direct list items, fall back to all anchors/buttons.
        items: list[Locator] = []
        candidates = container.locator(
            "a:visible, button:visible, [role='menuitem']:visible, [role='button']:visible"
        )
        n = await candidates.count()
        seen_texts: set[str] = set()
        for i in range(min(n, 200)):
            el = candidates.nth(i)
            try:
                text = (await el.inner_text(timeout=500)).strip()
            except Exception:  # noqa: BLE001
                continue
            if not text or len(text) > 80:
                continue
            text_norm = " ".join(text.split())
            if text_norm in seen_texts:
                continue
            if SKIP_LABEL_PATTERNS.search(text_norm):
                continue
            if text_norm.lower() in self.deny_text_lower:
                continue
            seen_texts.add(text_norm)
            items.append(el)
        return items

    # ---------- visit / capture ----------

    def _denied(self, label: str) -> bool:
        return label.strip().lower() in self.deny_text_lower

    async def _capture_feature(
        self,
        *,
        name: str,
        slug: str,
        parent: str | None,
        breadcrumbs: list[str],
    ) -> FeatureDoc:
        page = self.page
        # Wait for the view's content to actually render before reading any of
        # it — headings/actions/forms/CRUD must come from the settled page, not
        # a loading spinner or an empty shell.
        await self._wait_for_page_ready()
        title = ""
        try:
            title = await page.title()
        except Exception:  # noqa: BLE001
            pass

        headings = await page.eval_on_selector_all(
            "h1, h2",
            "els => els.slice(0, 8).map(e => (e.innerText || '').trim()).filter(Boolean)",
        )
        actions = await page.eval_on_selector_all(
            "button:visible, [role='button']:visible, a[role='button']:visible",
            "els => Array.from(new Set(els.slice(0, 80)"
            ".map(e => (e.innerText || e.getAttribute('aria-label') || e.getAttribute('title') || '').trim())"
            ".filter(t => t && t.length < 60)))",
        )
        # Drop pagination / numeric / icon-only noise so it isn't documented
        # as a feature capability.
        actions = [a for a in actions if not is_junk_label(a)]
        links = await page.eval_on_selector_all(
            "main a[href]:visible, [role='main'] a[href]:visible, a[href]:visible",
            "els => Array.from(new Set(els.slice(0, 40)"
            ".map(e => JSON.stringify({text: (e.innerText || '').trim(), href: e.getAttribute('href') || ''}))))"
            ".map(s => JSON.parse(s))"
            ".filter(x => x.text && x.text.length < 60)",
        )

        forms_raw = await page.eval_on_selector_all(
            "form",
            """els => els.slice(0, 5).map(form => ({
                name: form.getAttribute('name') || form.getAttribute('id') || '',
                fields: Array.from(form.querySelectorAll('input, select, textarea'))
                    .slice(0, 30)
                    .map(f => {
                        const labelEl = f.id ? document.querySelector(`label[for="${f.id}"]`) : null;
                        return {
                            label: (labelEl ? labelEl.innerText : '').trim()
                                || f.getAttribute('placeholder')
                                || f.getAttribute('name') || '',
                            type: (f.getAttribute('type') || f.tagName.toLowerCase()),
                            required: f.hasAttribute('required') ? 'yes' : 'no'
                        };
                    })
                    .filter(x => x.label)
            }))""",
        )
        forms = [FormDoc(name=f["name"] or "form", fields=f["fields"]) for f in forms_raw]

        # Redact obviously sensitive fields.
        for f in forms:
            for fld in f.fields:
                if re.search(
                    r"password|token|secret|ssn|credit|card|cvv|api[_-]?key",
                    f"{fld.get('label','')} {fld.get('type','')}",
                    re.IGNORECASE,
                ):
                    fld["label"] = "***"

        # Detect tables / row lists: column headers, data-row count, and empty
        # state. We only ever interact with ONE representative row downstream.
        table_info = await page.evaluate(
            """() => {
                const txt = e => (e.innerText || '').trim().replace(/\\s+/g, ' ');
                const t = document.querySelector('main table, [role="main"] table, table');
                if (t) {
                    let cols = Array.from(t.querySelectorAll('thead th')).map(txt).filter(Boolean);
                    if (!cols.length) {
                        const fr = t.querySelector('tr');
                        if (fr) cols = Array.from(fr.querySelectorAll('th, td')).map(txt).filter(Boolean);
                    }
                    const tbody = t.querySelector('tbody');
                    const dataRows = tbody
                        ? Array.from(tbody.querySelectorAll(':scope > tr'))
                        : Array.from(t.querySelectorAll('tr')).slice(1);
                    const empty = /no\\s+(results?|records?|data|rows?|entries|items)|nothing to show/i.test(txt(t));
                    return { has: true, rows: empty ? 0 : dataRows.length, cols: cols.slice(0, 20) };
                }
                const list = document.querySelector('main [role="list"], main ul.list, .data-grid');
                if (list) {
                    return { has: true, rows: list.children.length, cols: [] };
                }
                return { has: false, rows: 0, cols: [] };
            }"""
        )

        # Tab / sub-section labels (New/Active/Archived, etc.) shown on screen.
        tabs = await page.evaluate(
            """() => {
                const txt = e => (e.innerText || '').trim().replace(/\\s+/g, ' ');
                const out = []; const seen = new Set();
                const sels = ['[role="tab"]', '.nav-tabs a', '.nav-tabs > li',
                              '.tabs a', 'ul.nav-tabs li a', '.tab-list [role="tab"]'];
                for (const sel of sels) {
                    for (const el of document.querySelectorAll(sel)) {
                        if (!el.offsetParent) continue;
                        const t = txt(el);
                        if (t && t.length < 40 && !seen.has(t)) { seen.add(t); out.push(t); }
                    }
                }
                return out.slice(0, 12);
            }"""
        )

        # CRUD inventory: classify every visible button/role=button + form
        # submits. We do NOT click mutating ones — only record them.
        # Exclude items that live inside the nav container itself.
        crud_raw = await page.eval_on_selector_all(
            "button, [role='button'], a[role='button'], button[type='submit']",
            """els => els.filter(el => {
                if (!el.offsetParent && el.tagName !== 'BODY') return false; // not visible
                if (el.closest('nav, aside, [role="navigation"], .sidebar, .main-nav, #sidebar')) return false;
                return true;
            }).slice(0, 80).map(el => ({
                label: (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').trim(),
                title: el.getAttribute('title') || '',
                aria: el.getAttribute('aria-describedby') || '',
                tag: el.tagName.toLowerCase(),
                id: el.id || '',
                cls: (el.getAttribute('class') || '').split(/\\s+/)[0] || ''
            })).filter(x => x.label && x.label.length < 60)""",
        )
        seen_labels: set[str] = set()
        crud_inventory: list[CrudAction] = []
        for entry in crud_raw:
            label = entry["label"]
            if not label or label in seen_labels or is_junk_label(label):
                continue
            seen_labels.add(label)
            cls = classify(label)
            sel_hint = entry["tag"]
            if entry["id"]:
                sel_hint = f"#{entry['id']}"
            elif entry["cls"]:
                sel_hint = f"{entry['tag']}.{entry['cls']}"
            effect = entry.get("title") or ""
            crud_inventory.append(
                CrudAction(
                    label=label,
                    crud_class=cls,
                    observable_effect=effect,
                    selector_hint=sel_hint,
                    would_modify=is_mutating(cls),
                )
            )

        return FeatureDoc(
            name=name,
            slug=slug,
            parent=parent,
            url=page.url,
            title=title,
            headings=list(headings),
            actions=list(actions),
            links=list(links),
            forms=forms,
            breadcrumbs=breadcrumbs,
            crud_inventory=crud_inventory,
            has_table=bool(table_info.get("has")),
            table_row_count=int(table_info.get("rows") or 0),
            table_columns=list(table_info.get("cols") or []),
            tabs=list(tabs or []),
        )

    # ---------- screenshots ----------

    async def _wait_for_page_ready(self) -> None:
        """Wait for the page to be visually settled before screenshotting.

        Steps, in order:
          1. Try `networkidle` (skip on timeout — many SPAs poll forever).
          2. Wait for fonts to be ready.
          3. Wait for any common loading indicator (spinner/skeleton/aria-busy)
             to disappear.
          4. Wait for `requestAnimationFrame` to flush so animations land on
             their final frame.
          5. Brief settle buffer.
        """
        page = self.page
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:  # noqa: BLE001
            pass
        try:
            await page.evaluate("document.fonts && document.fonts.ready")
        except Exception:  # noqa: BLE001
            pass
        # Wait up to 5s for loaders to be gone.
        try:
            await page.wait_for_function(
                """() => {
                    const sels = [
                        '.loading', '.spinner', '.loader', '.skeleton',
                        '[aria-busy=\"true\"]', '.progress-bar.active',
                        '.k-loading-mask', '.MuiCircularProgress-root',
                    ];
                    for (const sel of sels) {
                        for (const el of document.querySelectorAll(sel)) {
                            const cs = window.getComputedStyle(el);
                            if (el.offsetParent !== null
                                && cs.visibility !== 'hidden'
                                && cs.display !== 'none'
                                && cs.opacity !== '0') return false;
                        }
                    }
                    return true;
                }""",
                timeout=5000,
            )
        except Exception:  # noqa: BLE001
            pass
        # Two RAFs guarantees animations have moved one tick past completion.
        try:
            await page.evaluate(
                "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
        except Exception:  # noqa: BLE001
            pass
        await page.wait_for_timeout(600)

    def _phash(self, png_bytes: bytes) -> str:
        """Difference-hash (dHash) — tolerant to cursor/sub-pixel changes.
        Returns a 64-bit hex string. Identical UIs hash equally even when the
        raw PNG bytes differ slightly (cursor highlight, font AA jitter)."""
        try:
            from io import BytesIO

            from PIL import Image

            img = Image.open(BytesIO(png_bytes)).convert("L").resize(
                (9, 8), Image.LANCZOS
            )
            pixels = list(img.getdata())
            bits = []
            for row in range(8):
                for col in range(8):
                    left = pixels[row * 9 + col]
                    right = pixels[row * 9 + col + 1]
                    bits.append("1" if left > right else "0")
            return f"{int(''.join(bits), 2):016x}"
        except Exception:  # noqa: BLE001
            return ""

    def _hamming(self, a: str, b: str) -> int:
        if not a or not b or len(a) != len(b):
            return 64
        return bin(int(a, 16) ^ int(b, 16)).count("1")

    async def _capture_screenshot(self, doc: FeatureDoc, filename: str) -> None:
        path = self.screenshots_dir / filename
        try:
            # Dismiss any open overlay/dropdown and move the cursor away so
            # the captured frame doesn't include a hover tint.
            try:
                await self.page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
            try:
                await self.page.mouse.move(0, 0)
            except Exception:  # noqa: BLE001
                pass
            try:
                await self.page.evaluate("window.scrollTo(0, 0)")
            except Exception:  # noqa: BLE001
                pass
            await self._wait_for_page_ready()
            await self.page.screenshot(path=str(path), full_page=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("screenshot.failed", error=str(exc))
            return

        # Read once for both hashes.
        try:
            data = path.read_bytes()
        except Exception:  # noqa: BLE001
            doc.screenshot = f"assets/screenshots/{filename}"
            return

        sha = hashlib.sha256(data).hexdigest()
        existing = self.screenshot_hashes.get(sha)
        if existing:
            try:
                path.unlink()
            except Exception:  # noqa: BLE001
                pass
            log.info("screenshot.duplicate.exact", drop=filename, kept=existing)
            doc.screenshot = None
            return

        # Perceptual near-duplicate check.
        phash = self._phash(data)
        if phash:
            if not hasattr(self, "_phashes"):
                self._phashes: list[tuple[str, str]] = []
            for prev_hash, prev_name in self._phashes:
                if self._hamming(phash, prev_hash) <= 4:
                    try:
                        path.unlink()
                    except Exception:  # noqa: BLE001
                        pass
                    log.info(
                        "screenshot.duplicate.perceptual",
                        drop=filename, kept=prev_name,
                    )
                    doc.screenshot = None
                    return
            self._phashes.append((phash, filename))

        self.screenshot_hashes[sha] = filename
        doc.screenshot = f"assets/screenshots/{filename}"
        log.info("screenshot.saved", path=str(path))

    # ---------- safe-CRUD exploration ----------

    async def _probe_safe_crud(
        self, parent_doc: FeatureDoc, breadcrumb: list[str]
    ) -> None:
        """Click each non-mutating action on a feature view and, if the view
        changes, record a sub-feature.

        We probe every clickable EXCEPT the four hard-mutating classes
        (update / delete / archive / submit) — those are the "final action"
        buttons the user asked us to skip. Navigation buttons (pagination,
        tabs, hamburger, notifications), generic "other" clickables, and
        the safe-but-create-form-opening "create" class are all clicked
        once each. Duplicate screenshots are dropped by the SHA-256 hash
        dedup downstream.

        For pages whose primary content is a table/list, we collapse multiple
        row-level read actions into a single representative probe.
        """
        # Everything except the hard-skip mutating finals.
        probe_classes = {"create", "read", "search", "export", "navigation", "other"}
        probed_labels: set[str] = set()

        # Re-evaluate inventory just before probing — the page may have
        # changed since capture.
        actions = [
            a for a in parent_doc.crud_inventory
            if a.crud_class in probe_classes and a.label.strip()
            and a.label.lower() not in self.deny_text_lower
        ]
        if not actions:
            return

        # Cap per-feature probes so a button-heavy page can't dominate the
        # crawl budget; the SHA-256 dedup will drop near-duplicates anyway.
        MAX_PROBES_PER_FEATURE = 12
        if len(actions) > MAX_PROBES_PER_FEATURE:
            # Prioritise create/read/search/export first; navigation/other fill the rest.
            priority_order = {
                "create": 0, "read": 1, "search": 2, "export": 3,
                "navigation": 4, "other": 5,
            }
            actions.sort(key=lambda a: priority_order.get(a.crud_class, 9))
            actions = actions[:MAX_PROBES_PER_FEATURE]
            log.info(
                "probe.capped", feature=parent_doc.name, kept=len(actions)
            )

        # Table-row policy: if the feature is a list view, pick at most ONE
        # "read"/"view"/"edit-row" action — they will all open the same
        # detail screen in practice.
        if parent_doc.has_table:
            read_actions = [a for a in actions if a.crud_class == "read"]
            if len(read_actions) > 1:
                # Keep only the first read action.
                first_read = read_actions[0]
                actions = [a for a in actions if a.crud_class != "read"] + [first_read]
                log.info(
                    "table.single_row_policy",
                    feature=parent_doc.name,
                    rows=parent_doc.table_row_count,
                    kept=first_read.label,
                )

        for action in actions:
            if action.label in probed_labels:
                continue
            probed_labels.add(action.label)
            if len(self.result.features) >= self.config.crawl.max_pages:
                return

            # Re-establish parent state by walking the breadcrumb (the SPA's
            # URL doesn't change between features, so page.goto is useless).
            await self._reestablish_breadcrumb(breadcrumb)

            target = self.page.get_by_role("button", name=action.label, exact=True).first
            try:
                if not await target.count():
                    target = self.page.locator(
                        f"button:has-text('{action.label}'), [role='button']:has-text('{action.label}')"
                    ).first
                if not await target.count():
                    target = self.page.get_by_text(action.label, exact=True).first
                if not await target.count() or not await target.is_visible():
                    log.debug("crud.target_not_visible", label=action.label)
                    continue
            except Exception:  # noqa: BLE001
                continue

            url_before = self.page.url
            try:
                await target.scroll_into_view_if_needed(timeout=2000)
            except Exception:  # noqa: BLE001
                pass
            try:
                await target.click(timeout=5000)
            except Exception as exc:  # noqa: BLE001
                log.debug("crud.click_failed", label=action.label, error=str(exc))
                continue

            # Wait for the probed action's result (modal/form/new view) to
            # finish loading before we inspect or capture it.
            await self._wait_for_page_ready()

            # Did anything visible change?
            try:
                new_title = await self.page.title()
            except Exception:  # noqa: BLE001
                new_title = ""
            if self.page.url == url_before and new_title == parent_doc.title:
                # No navigation — could still be a modal. Capture either way
                # and let screenshot-hash dedup drop near-duplicates.
                pass

            sub_slug = f"{parent_doc.slug}--{slugify(action.label)}"
            sub_name = f"{parent_doc.name} — {action.label}"
            shot_name = f"{sub_slug}.png"
            sub_doc = await self._capture_feature(
                name=sub_name,
                slug=sub_slug,
                parent=parent_doc.name,
                breadcrumbs=parent_doc.breadcrumbs + [action.label],
            )
            if self.config.output.include_screenshots:
                await self._capture_screenshot(sub_doc, shot_name)
                if sub_doc.screenshot is None:
                    continue
            self.result.features.append(sub_doc)
            log.info("crud.subfeature", name=sub_name, screenshot=sub_doc.screenshot)

    # ---------- driver ----------

    async def run(self) -> CrawlResult:
        page = self.page
        log.info("crawl.start", url=page.url)
        # We're already on the post-login landing page; only navigate if needed.
        if "login" in page.url.lower() or "authorize" in page.url.lower():
            await page.goto(
                self.config.start_url, wait_until="domcontentloaded", timeout=60000
            )
        await self._wait_for_page_ready()

        try:
            self.result.app_name = await page.title() or "Application"
        except Exception:  # noqa: BLE001
            self.result.app_name = "Application"

        # Default: walk the nav menu.
        container = await self.find_nav_container()
        if not container:
            log.warning("nav.not_found — falling back to capturing landing page")
            doc = await self._capture_feature(
                name=self.result.app_name,
                slug="home",
                parent=None,
                breadcrumbs=["Home"],
            )
            if self.config.output.include_screenshots:
                await self._capture_screenshot(doc, "home.png")
            self.result.features.append(doc)
            return self.result

        # Always capture the Home/landing page itself as the first feature,
        # before traversing the nav — unless we're filtering to specific
        # features (then the user wants only those).
        if not self.feature_filter:
            log.info("home.capture")
            home_doc = await self._capture_feature(
                name="Home",
                slug="home",
                parent=None,
                breadcrumbs=["Home"],
            )
            if self.config.output.include_screenshots:
                await self._capture_screenshot(home_doc, "home.png")
            self.result.features.append(home_doc)
            self.visited_labels.add("|home")

        top_items = await self.list_top_level_items(container)
        log.info("nav.discovered", count=len(top_items))

        # Snapshot labels first; the locator references may go stale after clicks.
        snapshots: list[dict] = []
        for item in top_items:
            try:
                label = (await item.inner_text(timeout=500)).strip()
            except Exception:  # noqa: BLE001
                continue
            snapshots.append({"label": " ".join(label.split())})

        for snap in snapshots:
            label = snap["label"]
            if not label or self._denied(label):
                continue
            if self.feature_filter and label.lower() not in self.feature_filter:
                log.debug("nav.skip_filter", label=label)
                continue
            # Reset to a clean landing-page state before each top-level visit,
            # so the previous sibling's click/navigation doesn't leak into the
            # next one (manifested as missed dropdowns on the second sibling).
            await self._reset_to_start()
            await self._traverse_nav_item(label, ancestors=[], depth=0)

        return self.result

    async def _reset_to_start(self) -> None:
        try:
            await self.page.goto(
                self.config.start_url, wait_until="domcontentloaded", timeout=20000
            )
            await self._wait_for_page_ready()
        except Exception as exc:  # noqa: BLE001
            log.warning("reset.goto_failed", error=str(exc))

    async def _reestablish_breadcrumb(self, ancestors: list[str]) -> None:
        """Click each ancestor in order so the target node is reachable. The
        LAST ancestor is also hovered after clicking so its dropdown stays
        open while the caller resolves a child."""
        if not ancestors:
            return
        try:
            await self.page.goto(
                self.config.start_url, wait_until="domcontentloaded", timeout=20000
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("breadcrumb.goto_failed", error=str(exc))
        await self._wait_for_page_ready()
        for idx, anc in enumerate(ancestors):
            item = await self._resolve_nav_item(anc)
            if item is None:
                log.warning("breadcrumb.ancestor_missing", ancestor=anc, chain=ancestors)
                return
            try:
                await item.scroll_into_view_if_needed(timeout=1500)
                await item.click(timeout=4000)
                await self.page.wait_for_timeout(700)
                # Hover the deepest ancestor to keep its dropdown visible
                # while the caller looks for a child element.
                if idx == len(ancestors) - 1:
                    try:
                        await item.hover(timeout=2000)
                        await self.page.wait_for_timeout(200)
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as exc:  # noqa: BLE001
                log.warning("breadcrumb.click_failed", ancestor=anc, error=str(exc))
                return

    async def _traverse_nav_item(
        self, label: str, ancestors: list[str], depth: int, selector: str | None = None
    ) -> None:
        """Click a nav item; if it reveals a submenu, recurse into children
        (parent → never recorded). Otherwise capture as a leaf feature.

        ``selector`` (a unique CSS path, when known) disambiguates items that
        share a label, so the correct element is clicked even if another nav
        item has the same text."""
        if depth > self.config.crawl.max_depth:
            log.warning("nav.max_depth_reached", label=label, depth=depth)
            return
        item = await self._resolve_nav_item(label, selector=selector)
        if item is None:
            log.warning("nav.unresolvable", label=label, ancestors=ancestors)
            return

        # Snapshot nav state before click — identify submenus that are
        # already visible — so we can detect what becomes newly visible.
        url_before = self.page.url
        title_before = ""
        try:
            title_before = await self.page.title()
        except Exception:  # noqa: BLE001
            pass

        nav_before = await self._snapshot_nav_links()

        try:
            await item.scroll_into_view_if_needed(timeout=2000)
        except Exception:  # noqa: BLE001
            pass
        try:
            await item.click(timeout=5000)
        except Exception as exc:  # noqa: BLE001
            log.debug("nav.click_failed", label=label, error=str(exc))
            return

        # Wait for the SPA to finish expanding a dropdown or loading the next
        # view's content before we read the nav or capture anything.
        await self._wait_for_page_ready()

        url_after = self.page.url
        try:
            title_after = await self.page.title()
        except Exception:  # noqa: BLE001
            title_after = ""

        nav_after = await self._snapshot_nav_links()
        new_children = compute_new_children(
            nav_before, nav_after, parent_label=label, deny_text_lower=self.deny_text_lower
        )

        if new_children:
            log.info(
                "nav.parent",
                label=label,
                children=len(new_children),
                names=[c[0] for c in new_children[:8]],
            )
            child_ancestors = ancestors + [label]
            for child_label, child_selector in new_children:
                # Re-establish the full breadcrumb each iteration so siblings
                # all become reachable even if previous clicks navigated away.
                await self._reestablish_breadcrumb(child_ancestors)
                await self._traverse_nav_item(
                    child_label,
                    ancestors=child_ancestors,
                    depth=depth + 1,
                    selector=child_selector or None,
                )
            return

        # Leaf: nothing new in nav — either same view (dead click) or a real
        # navigation. Treat as feature; screenshot dedup will drop near-dupes.
        view_changed = url_after != url_before or title_after != title_before
        if not view_changed:
            log.debug("nav.no_change", label=label)
        parent_label = ancestors[-1] if ancestors else None
        await self._capture_leaf(label=label, parent_label=parent_label)

    async def _snapshot_nav_links(self) -> list[tuple[str, str]]:
        """Return ``(label, css_path)`` for every currently-visible nav link
        across all nav containers.

        Identity is a *unique CSS path*, not the label or href: some SPAs give
        every nav item ``href="#"`` and reuse labels (e.g. a top-level
        ``Reports`` and a ``Reports`` nested under ``Billing``). The path
        distinguishes the two distinct DOM elements, so a child that is hidden
        until its parent expands is detected as newly visible — and the path
        doubles as a selector to click that exact element later."""
        try:
            pairs = await self.page.evaluate(
                """() => {
                    const cssPath = (el) => {
                        const parts = [];
                        while (el && el.nodeType === 1 && el.tagName !== 'HTML') {
                            if (el.id) { parts.unshift('#' + CSS.escape(el.id)); break; }
                            let nth = 1;
                            for (let s = el.previousElementSibling; s; s = s.previousElementSibling)
                                if (s.tagName === el.tagName) nth++;
                            parts.unshift(el.tagName.toLowerCase() + ':nth-of-type(' + nth + ')');
                            el = el.parentElement;
                        }
                        return parts.join(' > ');
                    };
                    const sels = ['nav', '[role="navigation"]', 'aside', '.sidebar',
                                  '.side-nav', '.main-nav', '.menu', '#sidebar', '#nav'];
                    const seenEl = new Set();
                    const out = [];
                    for (const sel of sels) {
                        for (const root of document.querySelectorAll(sel)) {
                            for (const a of root.querySelectorAll('a, button, [role="menuitem"]')) {
                                if (!a.offsetParent) continue;
                                if (seenEl.has(a)) continue;
                                seenEl.add(a);
                                const t = (a.innerText || '').trim().replace(/\\s+/g, ' ');
                                if (!t || t.length >= 80) continue;
                                out.push([t, cssPath(a)]);
                            }
                        }
                    }
                    return out;
                }"""
            )
            return [(p[0], p[1]) for p in pairs]
        except Exception:  # noqa: BLE001
            return []

    async def _capture_leaf(self, label: str, parent_label: str | None) -> None:
        """Capture the current page as a feature doc for `label`."""
        if self._denied(label):
            self.result.skipped.append({"label": label, "reason": "deny-text"})
            return
        if len(self.result.features) >= self.config.crawl.max_pages:
            return

        slug_feature = slugify(parent_label) if parent_label else slugify(label)
        slug_action = slugify(label)
        if parent_label:
            screenshot_name = f"{slug_feature}__{slug_action}.png"
            doc_slug = f"{slug_feature}--{slug_action}"
            doc_name = f"{parent_label} — {label}"
            breadcrumbs = [parent_label, label]
        else:
            screenshot_name = f"{slug_action}.png"
            doc_slug = slug_action
            doc_name = label
            breadcrumbs = [label]

        key = f"{parent_label}|{label}".lower()
        if key in self.visited_labels:
            return
        self.visited_labels.add(key)

        log.info("visit", feature=doc_name, url=self.page.url)
        doc = await self._capture_feature(
            name=doc_name, slug=doc_slug, parent=parent_label, breadcrumbs=breadcrumbs
        )

        if self.config.output.include_screenshots:
            await self._capture_screenshot(doc, screenshot_name)
            if doc.screenshot is None:
                log.info("feature.dedup_drop", label=label)
                return

        self.result.features.append(doc)
        self.visited_urls.add(self.page.url)
        # Re-walk the breadcrumb each safe-CRUD probe (SPA URL doesn't change).
        crumb = doc.breadcrumbs
        await self._probe_safe_crud(doc, breadcrumb=crumb)

    async def _resolve_by_selector(self, selector: str) -> Locator | None:
        """Find a visible nav element by a unique CSS path. Used to
        disambiguate items that share a label (e.g. two 'Reports')."""
        try:
            loc = self.page.locator(selector).first
            if await loc.count() and await loc.is_visible():
                return loc
        except Exception:  # noqa: BLE001
            return None
        return None

    async def _resolve_nav_item(
        self, label: str, *, selector: str | None = None, retry_ms: int = 1500
    ) -> Locator | None:
        """Re-find a menu item. When a unique `selector` (CSS path) is known it
        is tried first, so duplicate labels resolve to the right element;
        otherwise we match by visible text. Tries the nav container first, then
        falls back to the whole page (submenus often render outside the <nav> as
        absolute-positioned dropdowns). Polls up to `retry_ms` because dropdown
        animations may not be done yet."""

        async def _try(scope: Locator | Page, label: str) -> Locator | None:
            # 1) Exact-text inside scope.
            loc = scope.get_by_text(label, exact=True).first
            try:
                if await loc.count() and await loc.is_visible():
                    return loc
            except Exception:  # noqa: BLE001
                pass
            # 2) Role-based.
            for role in ("link", "menuitem", "button"):
                loc = scope.get_by_role(role, name=label, exact=True).first
                try:
                    if await loc.count() and await loc.is_visible():
                        return loc
                except Exception:  # noqa: BLE001
                    continue
            # 3) Non-exact role match (e.g., trailing whitespace, embedded badges).
            for role in ("link", "menuitem", "button"):
                loc = scope.get_by_role(role, name=label).first
                try:
                    if await loc.count() and await loc.is_visible():
                        return loc
                except Exception:  # noqa: BLE001
                    continue
            # 4) Whitespace-collapsed substring match — handles labels like
            #    "Course Formative Discussion Board" wrapped in a multi-line
            #    <a><span>…</span></a>.
            try:
                # CSS escape: only label without quotes / unsafe chars.
                if "'" not in label and '"' not in label:
                    css = (
                        f"a:has-text('{label}'), button:has-text('{label}'), "
                        f"[role='menuitem']:has-text('{label}')"
                    )
                    loc = scope.locator(css).first
                    if await loc.count() and await loc.is_visible():
                        return loc
            except Exception:  # noqa: BLE001
                pass
            return None

        # Poll: dropdown animations or async rendering may need a moment.
        elapsed = 0
        step = 250
        while True:
            if selector:
                found = await self._resolve_by_selector(selector)
                if found:
                    return found
            container = await self.find_nav_container()
            if container is not None:
                found = await _try(container, label)
                if found:
                    return found
            # Fall back to the whole page — submenu fly-outs sometimes render
            # at body level (Bootstrap / Material / Headless UI patterns).
            found = await _try(self.page, label)
            if found:
                return found
            if elapsed >= retry_ms:
                break
            await self.page.wait_for_timeout(step)
            elapsed += step
        log.debug("nav.resolve_failed", label=label)
        return None


__all__ = ["Crawler", "CrawlResult", "FeatureDoc", "slugify"]
