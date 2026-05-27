"""CRUD classification + safety check for interactive controls.

Implements the contract in docs/CRAWL_CONTRACT.md §4.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

CrudClass = Literal[
    "create", "read", "update", "delete", "archive",
    "submit", "export", "search", "navigation", "other",
]

MUTATING: set[CrudClass] = {"create", "update", "delete", "archive", "submit"}

# Order matters — more specific first.
_RULES: list[tuple[CrudClass, re.Pattern[str]]] = [
    ("delete",     re.compile(r"\b(delete|remove|discard|drop|destroy|trash)\b", re.I)),
    ("archive",    re.compile(r"\b(archive|deactivate|disable|suspend|unsubscribe)\b", re.I)),
    ("update",     re.compile(r"\b(edit|update|save|apply|change|rename|modify)\b", re.I)),
    ("submit",     re.compile(r"\b(submit|send|confirm|approve|reject|publish|pay|charge|post)\b", re.I)),
    ("export",     re.compile(r"\b(export|download|print|csv|pdf)\b", re.I)),
    ("search",     re.compile(r"\b(search|filter|find|sort)\b", re.I)),
    ("create",     re.compile(r"^\s*\+|\b(add|create|new|invite|register|upload|attach|compose)\b", re.I)),
    ("read",       re.compile(r"\b(view|open|see|details?|preview|show|expand|read)\b", re.I)),
]


def classify(label: str) -> CrudClass:
    if not label:
        return "other"
    for cls, pat in _RULES:
        if pat.search(label):
            return cls
    return "navigation" if label.strip() else "other"


def is_mutating(cls: CrudClass) -> bool:
    return cls in MUTATING


_PAGINATION = re.compile(
    r"(?:[«»‹›]\s*)?(next|previous|prev|first|last|page\s*\d+)(?:\s*[«»‹›])?",
    re.IGNORECASE,
)
_PAGE_SIZE = re.compile(r"\d+\s*(per\s*page|/\s*page|rows?)", re.IGNORECASE)
_PUNCT_ONLY = re.compile(r"[«»‹›…\.\-—|•·\s]+")


def is_junk_label(label: str) -> bool:
    """True for non-feature controls: pagination, page-size, pure numbers,
    or punctuation/icon-only labels. Full-match (not substring) so real
    features like 'First Aid' or 'Page Builder' survive."""
    s = (label or "").strip()
    if not s:
        return True
    if re.fullmatch(r"\d+", s):
        return True
    if _PAGINATION.fullmatch(s):
        return True
    if _PAGE_SIZE.fullmatch(s):
        return True
    if _PUNCT_ONLY.fullmatch(s):
        return True
    return False


@dataclass
class CrudAction:
    label: str
    crud_class: CrudClass
    observable_effect: str = ""
    selector_hint: str = ""
    would_modify: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "class": self.crud_class,
            "observable_effect": self.observable_effect,
            "selector_hint": self.selector_hint,
            "would_modify": self.would_modify,
        }


__all__ = ["classify", "is_mutating", "is_junk_label", "CrudAction", "CrudClass", "MUTATING"]
