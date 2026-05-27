"""Model-independent validation of LLM-authored doc prose.

The default model is a weak local one (`mistral`) that ignores negative
instructions, so trust cannot come from the prompt alone. This module rejects
any model-written value that leaks meta/fabrication phrasing — the reader must
never be able to tell the docs were generated from an automated exploration,
and we never let invented "screenshot/representative row" language through.

Rejected sections fall back to deterministic, fact-derived text in report.py.
"""

from __future__ import annotations

import re

# Words/phrases that should never appear in user-facing prose. Either they
# describe how the docs were produced (crawler/explore/screenshot…) or they
# betray that only part of a screen was examined (representative row).
#
# Tuned to crawler-meta *verb* forms so domain nouns survive: "visitor",
# "explorer", "sample test" pass; "visited", "explored", "representative row"
# do not. A false reject is low-harm — it only falls back to deterministic
# prose, never drops a fact.
FORBIDDEN = re.compile(
    r"\b(crawler|bots?|automation|automated|agents?|scripts?|"
    r"explore[ds]?|exploration|travers(?:e|ed|es|ing|al)|"
    r"visit(?:s|ed|ing)?|representative\s+\w+|"
    r"screenshots?|demo\s+data|test\s+data|for\s+demonstration)\b",
    re.IGNORECASE,
)


def is_clean(text: str) -> bool:
    """True when `text` contains no forbidden phrase."""
    if not text:
        return True
    return FORBIDDEN.search(text) is None


def clean_llm_sections(sections: dict[str, str]) -> dict[str, str]:
    """Return only the sections whose value is clean.

    Keys whose value contains forbidden phrasing are dropped so the caller can
    fall back to deterministic text for them. Empty/whitespace values are also
    dropped (nothing useful to overlay)."""
    out: dict[str, str] = {}
    for key, value in sections.items():
        if value and value.strip() and is_clean(value):
            out[key] = value.strip()
    return out


__all__ = ["FORBIDDEN", "is_clean", "clean_llm_sections"]
