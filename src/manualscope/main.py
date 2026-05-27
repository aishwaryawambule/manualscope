"""CLI entry point."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import click
import structlog
from playwright.async_api import async_playwright

from .auth import perform_login
from .config import load_config
from .crawler import Crawler
from .report import load_result_from_sitemap, render


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        format="%(message)s",
        level=logging.DEBUG if verbose else logging.INFO,
        stream=sys.stderr,
    )
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.add_log_level,
            structlog.dev.ConsoleRenderer(),
        ]
    )


async def _run(
    config_path: Path,
    headless: bool,
    verbose: bool,
    role_filter: tuple[str, ...],
    domain_filter: tuple[str, ...],
    feature_filter: tuple[str, ...] = (),
    rerender_only: bool = False,
) -> int:
    _setup_logging(verbose)
    log = structlog.get_logger()
    config = load_config(config_path)

    runs = config.list_runs()
    if role_filter:
        wanted = {r.lower() for r in role_filter}
        runs = [r for r in runs if r.role.lower() in wanted]
    if domain_filter:
        wanted = {d.lower() for d in domain_filter}
        runs = [r for r in runs if r.domain.lower() in wanted]
    if not runs:
        log.error("runs.none_match", role_filter=role_filter, domain_filter=domain_filter)
        return 3

    log.info(
        "config.loaded",
        path=str(config_path),
        runs=[(r.role, r.domain) for r in runs],
        rerender_only=rerender_only,
    )

    if rerender_only:
        # Skip Playwright entirely; rebuild from each run's sitemap.json.
        failures = 0
        for resolved in runs:
            sitemap = resolved.output_dir / "sitemap.json"
            if not sitemap.exists():
                log.error("rerender.no_sitemap", role=resolved.role, path=str(sitemap))
                failures += 1
                continue
            result = load_result_from_sitemap(sitemap)
            run_cfg = resolved.per_run_config()
            render(run_cfg, result)
            log.info(
                "rerender.done",
                role=resolved.role,
                features=len(result.features),
                output=str(resolved.output_dir),
            )
        return 0 if failures == 0 else 5

    failures = 0
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        try:
            for resolved in runs:
                run_cfg = resolved.per_run_config()
                log.info(
                    "run.start",
                    role=resolved.role,
                    domain=resolved.domain,
                    output=str(resolved.output_dir),
                )
                # Fresh context per run so cookies/sessions don't bleed across roles.
                context = await browser.new_context(
                    viewport={"width": 1366, "height": 900}
                )
                page = await context.new_page()
                try:
                    ok = await perform_login(page, resolved.auth, resolved.start_url)
                    if not ok:
                        log.error("login.failed", role=resolved.role)
                        failures += 1
                        continue
                    crawler = Crawler(run_cfg, page, feature_filter=feature_filter)
                    result = await crawler.run()
                    log.info(
                        "crawl.done",
                        role=resolved.role,
                        features=len(result.features),
                    )
                    # If we crawled a subset, merge into the existing sitemap
                    # so previously-captured features aren't lost.
                    if feature_filter:
                        sitemap_path = resolved.output_dir / "sitemap.json"
                        if sitemap_path.exists():
                            existing = load_result_from_sitemap(sitemap_path)
                            new_top_labels = {f.lower() for f in feature_filter}
                            # Drop any prior features whose top-level breadcrumb
                            # matches the filter — they're being refreshed.
                            kept = [
                                f for f in existing.features
                                if not f.breadcrumbs
                                or f.breadcrumbs[0].lower() not in new_top_labels
                            ]
                            merged = kept + result.features
                            existing.features = merged
                            existing.skipped = result.skipped
                            result = existing
                            log.info(
                                "merge.with_existing",
                                kept=len(kept),
                                new=len(result.features) - len(kept),
                            )
                    render(run_cfg, result, feature_filter=feature_filter)
                    log.info(
                        "render.done",
                        role=resolved.role,
                        output=str(resolved.output_dir),
                        features=len(result.features),
                        skipped=len(result.skipped),
                    )
                finally:
                    await context.close()
        finally:
            await browser.close()
    return 0 if failures == 0 else 4


def _resolve_config_path(explicit: str | None) -> Path:
    """Pick the config file.

    Explicit ``--config`` wins. Otherwise prefer the gitignored local config
    (``manualscope.local.yaml``) over the committed template
    (``manualscope.yaml``), so real credentials never need to live in the
    tracked file.
    """
    if explicit:
        p = Path(explicit)
        if not p.exists():
            raise click.BadParameter(f"config file not found: {explicit}")
        return p
    for candidate in ("manualscope.local.yaml", "manualscope.yaml"):
        p = Path(candidate)
        if p.exists():
            return p
    raise click.UsageError(
        "No config file found. Copy manualscope.yaml to manualscope.local.yaml "
        "(gitignored), fill in your target app + credentials, or pass --config."
    )


@click.command()
@click.option(
    "--config",
    "config_path",
    default=None,
    type=click.Path(),
    help="Config file. Defaults to manualscope.local.yaml if present, else manualscope.yaml.",
)
@click.option("--headless/--headed", default=True, help="Run browser headless (default) or headed.")
@click.option("--verbose", "-v", is_flag=True, help="Verbose logging.")
@click.option(
    "--role",
    "role_filter",
    multiple=True,
    help="Only crawl runs matching this role (case-insensitive). Repeatable.",
)
@click.option(
    "--domain",
    "domain_filter",
    multiple=True,
    help="Only crawl runs matching this domain (case-insensitive). Repeatable.",
)
@click.option(
    "--feature",
    "feature_filter",
    multiple=True,
    help="Only crawl this top-level nav label (case-insensitive). Repeatable. Merges into existing sitemap.",
)
@click.option(
    "--rerender",
    "rerender_only",
    is_flag=True,
    help="Skip crawling; re-emit Markdown docs from each run's existing sitemap.json.",
)
def cli(
    config_path: str | None,
    headless: bool,
    verbose: bool,
    role_filter: tuple[str, ...],
    domain_filter: tuple[str, ...],
    feature_filter: tuple[str, ...],
    rerender_only: bool,
) -> None:
    """Crawl a web application and emit feature documentation per role × domain."""
    exit_code = asyncio.run(
        _run(
            _resolve_config_path(config_path),
            headless,
            verbose,
            role_filter,
            domain_filter,
            feature_filter,
            rerender_only,
        )
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    cli()
