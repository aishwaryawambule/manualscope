"""Login strategies. Currently supports form-based login."""

from __future__ import annotations

import structlog
from playwright.async_api import Page

from .config import AuthConfig

log = structlog.get_logger()


async def perform_login(page: Page, auth: AuthConfig, start_url: str) -> bool:
    """Log into the target app. Returns True on success."""
    if auth.strategy == "none" or not auth.username:
        return True

    login_url = auth.login_url or start_url
    log.info("auth.navigate", url=login_url)
    await page.goto(login_url, wait_until="networkidle", timeout=60000)

    password = auth.resolve_password()
    if password is None:
        log.warning("auth.no_password")
        return False

    try:
        await page.wait_for_selector(auth.username_selector, timeout=20000)
        await page.fill(auth.username_selector, auth.username)
        await page.fill(auth.password_selector, password)
        await page.click(auth.submit_selector)
    except Exception as exc:  # noqa: BLE001
        log.error("auth.fill_failed", error=str(exc))
        return False

    # Wait for navigation away from any login / OAuth / B2C URL onto the app.
    def _on_app(url: str) -> bool:
        from urllib.parse import urlparse

        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if auth.success_url_contains and auth.success_url_contains not in host:
            return False
        bad_tokens = ("login", "signin", "b2c", "authorize", "oauth", "account/")
        return not any(tok in path or tok in host for tok in bad_tokens)

    try:
        await page.wait_for_url(_on_app, timeout=60000)
    except Exception as exc:  # noqa: BLE001
        log.warning("auth.post_login_wait_failed", error=str(exc), url=page.url)
        return False

    log.info("auth.success", url=page.url)
    return True
