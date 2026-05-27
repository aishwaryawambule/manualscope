"""LLM-powered prose generation for feature documentation.

Supports two providers:
  - "ollama"   : local HTTP server (default http://localhost:11434)
  - "anthropic": Claude API via the `anthropic` SDK

Both produce a short, plain-language Summary paragraph from a structured
FeatureDoc record. If the call fails for any reason, callers fall back to a
deterministic summary — the LLM is polish, not source of truth.
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx
import structlog

from .config import LLMConfig
from .crawler import FeatureDoc

log = structlog.get_logger()


# The factual sections of each page are rendered deterministically from
# observed data (see report.py). The model writes ONLY a short narrative, and
# its output is validated (validation.py) regardless of which model runs — so
# the contract below is deliberately small and grounding-focused.
SYSTEM_PROMPT = (
    "You write product documentation for ONE screen of a web application. "
    "Audience: product managers, support staff, and new users — non-technical "
    "readers. Use present tense and second person ('You can…'). No URLs, no "
    "selectors, no code identifiers, no markdown headings inside the values.\n\n"
    "GROUNDING — CRITICAL: Use ONLY the facts provided below. You MUST NOT "
    "invent or guess any field, column, button, record, value, count, or "
    "outcome that is not explicitly listed in the facts. If the facts do not "
    "mention something, do not mention it. Never describe specific data the "
    "facts didn't give you.\n\n"
    "VOICE RULES — write as if a product manager who uses this app daily "
    "authored the docs. The reader must NOT be able to tell the docs were "
    "generated automatically. Never mention a crawler, bot, automation, "
    "script, exploration, sampling, traversal, visiting, screenshots, test or "
    "demo data, or 'a representative row'. Never reference how the "
    "documentation was produced or what was or wasn't covered.\n\n"
    "Output a SINGLE valid JSON object with EXACTLY these three string keys "
    "(no extra keys, no markdown fences, no commentary):\n"
    '  "overview": one short paragraph (2–3 sentences) — in plain language, '
    "what this screen is for and what a user does here, grounded strictly in "
    "the facts.\n"
    '  "purpose": one or two sentences — why this feature exists in the '
    "product and its value.\n"
    '  "screen_caption": one short sentence (max 18 words) describing the '
    "state shown (e.g., 'Empty list', 'Create form open'), grounded in the "
    "facts.\n\n"
    "Return ONLY the JSON object."
)

_KEYS = ("overview", "purpose", "screen_caption")


def _feature_facts(f: FeatureDoc) -> str:
    parts = [
        f"Feature name: {f.name}",
        f"Location in app: {' → '.join(f.breadcrumbs)}",
    ]
    if f.title:
        parts.append(f"Page title: {f.title}")
    if f.headings:
        parts.append("Headings on the page: " + "; ".join(f.headings[:6]))
    if getattr(f, "tabs", None):
        parts.append("Tabs / sub-sections: " + ", ".join(f.tabs[:10]))
    if f.actions:
        parts.append("Visible buttons/actions: " + ", ".join(f.actions[:15]))
    if getattr(f, "has_table", False):
        cols = getattr(f, "table_columns", None) or []
        state = "no records currently" if f.table_row_count == 0 else f"{f.table_row_count} record(s)"
        col_txt = ("columns: " + ", ".join(cols[:12])) if cols else "a list of records"
        parts.append(f"This screen shows a table with {col_txt}; {state}.")
    if f.forms:
        form_descs = []
        for form in f.forms[:3]:
            fld_names = ", ".join(fld.get("label", "") for fld in form.fields[:8])
            form_descs.append(f"{form.name} (fields: {fld_names})")
        parts.append("Input forms: " + " | ".join(form_descs))
    if f.links:
        link_texts = ", ".join(l.get("text", "") for l in f.links[:10])
        parts.append("Notable links: " + link_texts)
    return "\n".join(parts)


def _build_prompt(f: FeatureDoc) -> str:
    crud_lines = ""
    if getattr(f, "crud_inventory", None):
        items = []
        for c in f.crud_inventory[:20]:
            mod = ", modifies data" if c.would_modify else ""
            items.append(f"- {c.label} ({c.crud_class}{mod})")
        if items:
            crud_lines = "\nClassified actions on this screen:\n" + "\n".join(items)
    return (
        "Produce the documentation JSON for this screen. Follow the system "
        "instructions exactly — return a single JSON object with the three "
        "required keys, grounded ONLY in these facts.\n\n"
        f"Screen facts:\n{_feature_facts(f)}{crud_lines}"
    )


def _parse_json_response(text: str) -> dict[str, str] | None:
    """Best-effort extraction of the JSON object from an LLM response."""
    text = (text or "").strip()
    if not text:
        return None
    # Strip ```json ... ``` fences.
    if text.startswith("```"):
        text = text.lstrip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    # Locate the outermost JSON object.
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    blob = text[start : end + 1]
    data: object | None = None
    for attempt in (blob, blob.replace("\n", "\\n"), blob.replace("\r", "")):
        try:
            data = json.loads(attempt)
            break
        except Exception:  # noqa: BLE001
            continue
    if not isinstance(data, dict):
        return None
    out: dict[str, str] = {}
    for key in _KEYS:
        val = data.get(key)
        if isinstance(val, list):
            val = "\n".join(str(x) for x in val)
        if isinstance(val, dict):
            # Some models return {"text": "..."} or similar.
            val = next(
                (str(v) for v in val.values() if isinstance(v, str) and v.strip()),
                None,
            )
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    return out or None


def _ollama_call(cfg: LLMConfig, prompt: str, model: str, json_mode: bool = False) -> str:
    base = cfg.base_url or "http://localhost:11434"
    url = f"{base.rstrip('/')}/api/generate"
    payload: dict[str, Any] = {
        "model": model,
        "prompt": f"{SYSTEM_PROMPT}\n\n{prompt}",
        "stream": False,
        "options": {"temperature": 0.0},
    }
    if json_mode:
        # Ollama's JSON-mode constrains output to valid JSON via grammar.
        payload["format"] = "json"
    with httpx.Client(timeout=180) as client:
        r = client.post(url, json=payload)
        r.raise_for_status()
        data = r.json()
    return (data.get("response") or "").strip()


def _anthropic_call(cfg: LLMConfig, prompt: str, model: str) -> str:
    try:
        import anthropic
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("anthropic SDK not installed") from exc

    api_key = cfg.api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    client = anthropic.Anthropic(api_key=api_key)
    resp = client.messages.create(
        model=model,
        max_tokens=500,
        temperature=0.0,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    # First text block.
    for block in resp.content:
        if getattr(block, "type", None) == "text":
            return block.text.strip()
    return ""


def _call(cfg: LLMConfig, prompt: str, *, json_mode: bool) -> str:
    provider, model = cfg.resolve_provider_model()
    if provider == "ollama":
        return _ollama_call(cfg, prompt, model, json_mode=json_mode)
    if provider == "anthropic":
        return _anthropic_call(cfg, prompt, model)
    log.warning("llm.unknown_provider", provider=provider)
    return ""


def generate_sections(cfg: LLMConfig, f: FeatureDoc) -> dict[str, str] | None:
    """Return the structured docs sections produced by the LLM, or None.

    Strategy: try JSON-mode first (Ollama enforces valid JSON via grammar);
    on parse failure, retry once with an even stricter prompt.
    """
    if not cfg.enabled:
        return None
    prompt = _build_prompt(f)
    # Attempt 1: JSON-mode.
    try:
        raw = _call(cfg, prompt, json_mode=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("llm.call_failed", feature=f.name, error=str(exc))
        return None
    parsed = _parse_json_response(raw) if raw else None
    if parsed and len(parsed) >= 2:
        return parsed

    # Attempt 2: stricter retry, emphasising the schema.
    retry_prompt = (
        prompt
        + "\n\nIMPORTANT: Return ONLY a valid JSON object with EXACTLY the three "
        'keys "overview", "purpose", "screen_caption". All three values must be '
        "non-empty strings grounded only in the facts above. Do NOT include any "
        "other keys, code fences, comments, or prose outside the JSON."
    )
    try:
        raw = _call(cfg, retry_prompt, json_mode=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("llm.retry_failed", feature=f.name, error=str(exc))
        return parsed  # whatever partial we already had
    parsed_retry = _parse_json_response(raw) if raw else None
    if parsed_retry and len(parsed_retry) >= 2:
        return parsed_retry
    if parsed:
        log.info("llm.partial_sections", feature=f.name, keys=list(parsed.keys()))
        return parsed
    log.warning("llm.parse_failed", feature=f.name)
    return None


__all__ = ["generate_sections"]
