"""Hides secrets in text a person will read or a developer's file will keep: the output of `epigram console` and what the
dev recorder stores."""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from epigram.config import Config

MASK = "<SECRET>"
SHORTEST_SECRET = 6  # masking a shorter value would garble normal output

_SECRET_WORDS = r"(?:api_?key|key|secret|token|password|passwd|credentials?|dsn)"
_SECRET_NAME = re.compile(rf"(?:^|[_-]){_SECRET_WORDS}$", re.IGNORECASE)
_PLAIN_WORD = re.compile(r"[a-z_.-]+")
_URL_PASSWORD = re.compile(r"(://[^/\s:@'\"]*:)[^/\s@'\"]+@")
_EPIGRAM_KEY = re.compile(r"\bep_[0-9A-Za-z]{40}\b")
# A line that gives a secret-sounding name a literal value: password = "...", {"api_key": "..."}, login(token="...")
SECRET_LITERAL = re.compile(rf"{_SECRET_WORDS}['\"]?\]?\s*[=:]\s*[a-z]*['\"]|\bbearer\s+\S", re.IGNORECASE)


def _holds_secret(name: str, value: str) -> bool:
    """Whether the setting `name` = `value` looks secret by its name. `sort_key = "created_at"` does not."""
    if not _SECRET_NAME.search(name):
        return False
    return not (name.lower().endswith("key") and _PLAIN_WORD.fullmatch(value))


class Scrubber:
    """Replaces secrets in text with `<SECRET>`: the values this process knows to be secret, and anything that looks
    like a provider key, an epigram key or a password in a URL."""

    def __init__(self) -> None:
        self._values: set[str] = set()
        self._known: re.Pattern[str] | None = None
        self._lock = threading.Lock()  # the dev recorder learns a tenant key while its writer thread uses the scrubber

    def learn(self, config: Config, keys: Iterable[str | None] = ()) -> None:
        env = os.environ
        named = {p.api_key_env for p in config.providers.values()} | {w.secret_env for w in config.webhooks.values()}
        named |= {config.byok.master_key_env, config.byok.previous_keys_env, config.observe.otlp.headers_env}
        named |= {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
        found = {env.get(n, "") for n in named if n}
        found |= {pair.partition("=")[2].strip() for pair in env.get(config.observe.otlp.headers_env, "").split(",")}
        found |= {v for n, v in env.items() if _holds_secret(n, v)}
        found |= {k for k in keys if k}

        def walk(value: Any, name: str) -> None:
            if isinstance(value, dict):
                for k, v in value.items():
                    walk(v, str(k))
            elif isinstance(value, list):
                for v in value:
                    walk(v, name)
            elif isinstance(value, str) and _holds_secret(name, value):
                found.add(value)

        walk(config.app, "")
        self.add(found)

    def add(self, values: Iterable[str]) -> None:
        found = set(values)
        if found <= self._values:
            return
        for value in list(found):
            found.update((repr(value)[1:-1], json.dumps(value)[1:-1]))  # as they look inside a repr
            found.update(line for line in value.splitlines() if len(line) >= 16)  # a private key, printed by line
        with self._lock:
            self._values |= {v for v in found if len(v) >= SHORTEST_SECRET}
            longest_first = sorted(self._values, key=len, reverse=True)
            self._known = re.compile("|".join(map(re.escape, longest_first))) if longest_first else None

    def __call__(self, text: str) -> str:
        from epigram import pii

        if self._known is not None:
            text = self._known.sub(MASK, text)
        text = _EPIGRAM_KEY.sub(MASK, _URL_PASSWORD.sub(rf"\1{MASK}@", text))
        size = 1 << 20  # the scanner takes at most 16 MiB of UTF-8
        return "".join(pii.redact(text[i:i + size], ("secret",))[0] for i in range(0, len(text), size))
