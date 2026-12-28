"""The one place epigram's request code reaches the guard modules: text cleaning, injection rules, marking of untrusted
text, the egress scanner and the classifier.

Each name below is imported on first use and then is a plain module attribute, so a route that uses none of it pays
nothing and the hot path pays one attribute lookup. A module that cannot be imported raises: a guard that is missing
is an error, never a pass. Tests put stand-ins into ``vars(guard_seams)``.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence
from typing import Any

_WHERE: dict[str, tuple[str, str]] = {
    "clean": ("epigram.guard.text", "clean"),
    "canonical": ("epigram.guard.text", "canonical"),
    "scan": ("epigram.guard.injection", "scan"),
    "RULES_VERSION": ("epigram.guard.injection", "RULES_VERSION"),
    "INSTRUCTION": ("epigram.guard.untrusted", "INSTRUCTION"),
    "wrap": ("epigram.guard.untrusted", "wrap"),
    "EgressPolicy": ("epigram.guard.egress", "EgressPolicy"),
    "EgressStream": ("epigram.guard.egress", "EgressStream"),
    "check_text": ("epigram.guard.egress", "check_text"),
    "parse_hosts": ("epigram.guard.egress", "parse_hosts"),
    "CATEGORIES": ("epigram.guard.classifier", "CATEGORIES"),
    "FORMATS": ("epigram.guard.classifier", "FORMATS"),
    "Classifier": ("epigram.guard.classifier", "Classifier"),
    "ClassifierError": ("epigram.guard.classifier", "ClassifierError"),
    "detects": ("epigram.guard.classifier", "detects"),
}


def __getattr__(name: str) -> Any:
    where = _WHERE.get(name)
    if where is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(where[0]), where[1])
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_WHERE})


def hosts(values: Sequence[str]) -> tuple[str, ...]:
    """Normalized `link_hosts`; raises ValueError naming the bad entry. An empty list loads nothing."""
    return tuple(sys.modules[__name__].parse_hosts(values)) if values else ()
