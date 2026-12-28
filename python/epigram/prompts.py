"""Versioned prompts (decision R4): the public `Prompt` and its `{{ }}` renderer.

A prompt file is `prompts/<name>.<version>.md` (loaded by `epigram.conventions.prompts`). Its body may hold
`{{ variable }}` placeholders and nothing else: no logic, no includes. `{{{{` writes a literal `{{`. Values are
inserted as plain text (a value that contains `{{` is not rendered again).

This module stays light (a route file may import it): standard library only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["Prompt"]

# `{{{{` (escape), a placeholder `{{ name }}`, or any other `{{` (malformed).
_TOKEN = re.compile(r"\{\{\{\{|\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}|\{\{")
ESCAPE = "{{{{"


def placeholders(text: str) -> tuple[str, ...]:
    """The variable names used in `text`, in first-use order. Raises `ValueError` on a malformed `{{`."""
    seen: dict[str, None] = {}
    for m in _TOKEN.finditer(text):
        token = m.group(0)
        if token == ESCAPE:
            continue
        name = m.group(1)
        if name is None:
            line = text.count("\n", 0, m.start()) + 1
            raise ValueError(f"line {line}: '{{{{' must open a placeholder such as '{{{{ name }}}}' "
                             f"(write '{{{{{{{{' for a literal '{{{{')")
        seen.setdefault(name, None)
    return tuple(seen)


@dataclass(frozen=True, slots=True)
class Prompt:
    """One recorded prompt version. `text` is the body (front matter removed); `sha256` is of the whole file."""

    name: str
    version: str
    text: str
    variables: tuple[str, ...]
    sha256: str
    description: str | None = None
    model: str | None = None

    @property
    def ref(self) -> str:
        """`"<name>@<version>"`, for example `"support@v3"`: the form `prompt=` takes and records carry."""
        return f"{self.name}@{self.version}"

    def render(self, **values: str | int | float) -> str:  # noqa: PYI041 (the documented signature)
        """The body with every `{{ variable }}` replaced by its value as plain text.

        Raises `ValueError` when a declared variable has no value or a value names an undeclared variable."""
        declared = set(self.variables)
        missing = [v for v in self.variables if v not in values]
        extra = sorted(k for k in values if k not in declared)
        if missing or extra:
            parts = []
            if missing:
                parts.append("missing " + ", ".join(missing))
            if extra:
                parts.append("undeclared " + ", ".join(extra))
            raise ValueError(f"prompt {self.ref}: {'; '.join(parts)} (declared: {', '.join(self.variables) or 'none'})")
        for k, v in values.items():
            if not isinstance(v, (str, int, float)):
                raise TypeError(f"prompt {self.ref}: value of {k!r} must be str, int or float; got {type(v).__name__}")

        def sub(m: re.Match[str]) -> str:
            token = m.group(0)
            if token == ESCAPE:
                return "{{"
            name = m.group(1)
            if name is None:  # cannot happen for a loaded prompt (F210 at load)
                raise ValueError(f"prompt {self.ref}: malformed '{{{{'")
            if name not in declared:
                raise ValueError(f"prompt {self.ref}: undeclared variable {name!r} in the body")
            return str(values[name])

        return _TOKEN.sub(sub, self.text)
