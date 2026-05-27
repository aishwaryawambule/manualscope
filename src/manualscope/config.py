"""Configuration loading + validation."""

from __future__ import annotations

import os
import warnings
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, model_validator


class AuthConfig(BaseModel):
    strategy: Literal["form", "none"] = "form"
    username: str | None = None
    # Name of an environment variable holding the password (preferred).
    # This is ONLY ever an env-var name — never a literal password.
    password_env: str | None = None
    # Literal password. Discouraged: keep this only in a gitignored local
    # config (e.g. manualscope.local.yaml), never in a committed file.
    password: str | None = None
    login_url: str | None = None
    username_selector: str = "#username"
    password_selector: str = "#password"
    submit_selector: str = "button[type=submit]"
    success_url_contains: str | None = None

    def resolve_password(self) -> str | None:
        """Resolve the login password.

        Order: env var named by ``password_env`` → literal ``password`` → None.

        ``password_env`` is treated strictly as the *name* of an environment
        variable. If that variable is unset we never silently fall back to
        using the name itself as the password — that old footgun let real
        passwords get committed in place of an env-var reference.
        """
        if self.password_env:
            env_val = os.environ.get(self.password_env)
            if env_val is not None:
                return env_val
            warnings.warn(
                f"password_env={self.password_env!r} names an environment "
                "variable that is not set; not treating it as a literal "
                "password. Set the variable, or use the `password` field.",
                stacklevel=2,
            )
        if self.password:
            warnings.warn(
                "Using a literal `password` from config — prefer `password_env` "
                "and keep credentials out of committed files.",
                stacklevel=2,
            )
            return self.password
        return None


class CrawlConfig(BaseModel):
    max_pages: int = 200
    concurrency: int = 2
    request_delay_ms: int = 250
    timeout_ms: int = 30000
    max_depth: int = 8


class SafetyConfig(BaseModel):
    deny_text: list[str] = Field(default_factory=list)


class OutputConfig(BaseModel):
    # Legacy: a single absolute/relative output directory.
    dir: str | None = None
    # Multi-run output: a base directory + a layout template that may use
    # `{domain}` and `{role}` placeholders.
    base_dir: str = "./manualscope-output"
    layout: str = "{domain}/{role}"
    include_screenshots: bool = True


def _slugify_token(value: str) -> str:
    import re

    value = (value or "").strip().lower()
    value = re.sub(r"[^a-z0-9.-]+", "-", value)
    return value.strip("-") or "default"


class RunConfig(BaseModel):
    role: str
    domain: str | None = None  # default derived from start_url's host
    start_url: str
    auth: AuthConfig = Field(default_factory=AuthConfig)
    output_dir: str | None = None  # override the auto-resolved per-run dir

    def resolved_domain(self) -> str:
        if self.domain:
            return self.domain
        parsed = urlparse(self.start_url)
        return (parsed.hostname or "default").lower()

    def slug_role(self) -> str:
        return _slugify_token(self.role)

    def slug_domain(self) -> str:
        return _slugify_token(self.resolved_domain())


class LLMConfig(BaseModel):
    enabled: bool = False
    provider: str = "ollama"
    model: str = "mistral"
    base_url: str | None = None
    api_key: str | None = None
    max_features: int = 50

    def resolve_provider_model(self) -> tuple[str, str]:
        """Pick the effective (provider, model).

        Default is the local model. If an API key is available (inline
        `api_key` or the `ANTHROPIC_API_KEY` env var), the frontier model
        replaces it — `model` is used when it already names a Claude model,
        otherwise a sensible Claude default.
        """
        if self.api_key or os.environ.get("ANTHROPIC_API_KEY"):
            model = self.model if self.model.lower().startswith("claude") else "claude-sonnet-4-6"
            return "anthropic", model
        return self.provider, self.model


DEFAULT_DENY_TEXT = [
    "Delete", "Remove", "Destroy", "Drop", "Cancel Subscription", "Cancel Plan",
    "Deactivate", "Disable", "Archive", "Unsubscribe", "Logout", "Log out", "Sign out",
    "Pay", "Charge", "Purchase", "Checkout", "Place Order", "Send", "Publish",
    "Reset Password", "Change Password", "Transfer", "Withdraw", "Approve", "Reject",
]


class Config(BaseModel):
    # Top-level start_url/auth are optional — they're used either as the
    # single legacy run, or as defaults inherited by entries in `runs`.
    start_url: str | None = None
    environment: str = "staging"
    mode: Literal["read-only", "safe-write", "full"] = "read-only"
    auth: AuthConfig = Field(default_factory=AuthConfig)
    runs: list[RunConfig] = Field(default_factory=list)
    crawl: CrawlConfig = Field(default_factory=CrawlConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)

    @model_validator(mode="after")
    def _merge_deny(self) -> "Config":
        existing = {t.lower() for t in self.safety.deny_text}
        for t in DEFAULT_DENY_TEXT:
            if t.lower() not in existing:
                self.safety.deny_text.append(t)
        return self

    @model_validator(mode="after")
    def _need_at_least_one_run(self) -> "Config":
        if not self.runs and not self.start_url:
            raise ValueError("Config must define either `start_url` or `runs:`")
        return self

    def list_runs(self) -> list["ResolvedRun"]:
        """Yield one ResolvedRun per (role, domain) crawl target.

        Legacy single-run YAML (no `runs:` block) becomes one ResolvedRun
        whose role defaults to the auth username (or "default") and whose
        output dir falls back to `output.dir`.
        """
        out: list[ResolvedRun] = []
        if self.runs:
            for r in self.runs:
                out.append(self._resolve_run(r))
            return out
        # Legacy fallback — synthesize a single run.
        role = self.auth.username or "default"
        legacy = RunConfig(
            role=role,
            start_url=self.start_url or "",
            auth=self.auth,
            output_dir=self.output.dir,
        )
        out.append(self._resolve_run(legacy))
        return out

    @property
    def output_dir(self) -> Path:
        # Used by Crawler/render — only meaningful for a per-run Config.
        if not self.output.dir:
            raise ValueError("Config.output_dir requires output.dir to be set")
        return Path(self.output.dir).resolve()

    @property
    def screenshots_dir(self) -> Path:
        return self.output_dir / "assets" / "screenshots"

    def _resolve_run(self, run: RunConfig) -> "ResolvedRun":
        # Per-run output dir: explicit override → legacy dir → templated.
        if run.output_dir:
            output_dir = Path(run.output_dir).resolve()
        elif self.output.dir and not self.runs:
            output_dir = Path(self.output.dir).resolve()
        else:
            rel = self.output.layout.format(
                domain=run.slug_domain(), role=run.slug_role()
            )
            output_dir = (Path(self.output.base_dir) / rel).resolve()
        return ResolvedRun(parent=self, run=run, output_dir=output_dir)


class ResolvedRun:
    """A single (role, domain) crawl target, fully resolved."""

    def __init__(self, parent: Config, run: RunConfig, output_dir: Path) -> None:
        self.parent = parent
        self.run = run
        self.output_dir = output_dir

    @property
    def role(self) -> str:
        return self.run.role

    @property
    def domain(self) -> str:
        return self.run.resolved_domain()

    @property
    def start_url(self) -> str:
        return self.run.start_url

    @property
    def auth(self) -> AuthConfig:
        return self.run.auth

    @property
    def screenshots_dir(self) -> Path:
        return self.output_dir / "assets" / "screenshots"

    def per_run_config(self) -> Config:
        """Return a Config object scoped to this single run, so existing
        Crawler/render code paths can keep treating Config as the source of
        truth."""
        # Build a fresh Config copy with run-specific start_url/auth/output.
        cfg = self.parent.model_copy(deep=True)
        cfg.start_url = self.start_url
        cfg.auth = self.auth
        cfg.runs = []
        cfg.output.dir = str(self.output_dir)
        return cfg


def load_config(path: str | Path) -> Config:
    raw = yaml.safe_load(Path(path).read_text())
    return Config.model_validate(raw)
