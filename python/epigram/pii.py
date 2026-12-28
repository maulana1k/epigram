"""PII scanner (decisions A4 and R3; decision R4: streaming and strict card
and NPWP rules).

Finds personal data and secrets in text with the C++ scanner in epigram-core (``epigram._core``) and replaces them with
typed placeholders: ``<EMAIL>``, ``<PHONE>``, ``<CARD>``, ``<NIK>``, ``<NPWP>``, ``<IBAN>``, ``<SECRET>``.

Detectors: ``email``; ``phone`` (Indonesian mobile in ``08``, ``62`` and ``+62`` forms, and E.164 international);
``card`` (13 to 19 digits with a known card network prefix, passing Luhn); ``nik`` (16 digits: region code, birth date
``DDMMYY`` with day + 40 for women, serial); ``npwp`` (``99.999.999.9-999.999``, or 15 plain digits when the keyword
``NPWP`` ends at most 32 bytes before them); ``iban`` (mod-97); ``secret`` (provider key prefixes from F502). The
exact rules are in ``core/src/pii.cpp``.

The NIK and NPWP rules and the card network prefix table are **unverified**: they were not checked against an
official source. A bare 15-digit NPWP without the keyword is not found.
NIK has no checksum, so other 16-digit numbers with a valid-looking region code and date are false positives.

Limits: only the listed formats are found. Names, addresses, free-text birth dates, bank account numbers without a
checksum, identifiers split by unusual separators, text in images or audio, and encoded personal data (base64,
URL-encoded) are not detected. The scanner is not a guarantee of anonymisation.

Offsets are ``str`` (code point) offsets, end exclusive. Inputs over 16 MiB of UTF-8 raise
``epigram.errors.CoreError`` with ``code == "Invalid"``. Thread-safe: the scanner is pure and keeps no state.

``PiiStream`` masks a stream chunk by chunk: text is held back only while it could still be part
of a match, so the concatenated output of every ``feed()`` plus ``finish()`` equals ``redact()`` of the whole text,
for every chunking, as long as no run of match-like text exceeds ``max_holdback`` bytes; past that cap it fails
closed (the open match is masked). One ``PiiStream`` per stream, used by one thread at a time: a call that overlaps
another call on the same stream raises ``RuntimeError``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal, get_args

from epigram import _core

__all__ = ["PiiKind", "PiiSpan", "redact", "scan"]

PiiKind = Literal["email", "phone", "card", "nik", "npwp", "iban", "secret"]

_KINDS: tuple[PiiKind, ...] = get_args(PiiKind)  # index + 1 is the C++ epigram::pii::Kind value
_BIT: dict[str, int] = {k: 1 << i for i, k in enumerate(_KINDS)}
_ALL = (1 << len(_KINDS)) - 1


@dataclass(frozen=True, slots=True)
class PiiSpan:
    """One match: ``text[start:end]`` is personal data of ``kind``."""

    start: int
    end: int
    kind: PiiKind


def _mask(kinds: Iterable[PiiKind] | None) -> int:
    if kinds is None:
        return _ALL
    if isinstance(kinds, str):  # a bare "email" would otherwise be read as letters
        kinds = (kinds,)
    mask = 0
    for k in kinds:
        bit = _BIT.get(k)
        if bit is None:
            raise ValueError(f"unknown PII kind {k!r}; expected one of {', '.join(_KINDS)}")
        mask |= bit
    return mask


def scan(text: str, kinds: Iterable[PiiKind] | None = None) -> list[PiiSpan]:
    """Spans of personal data in ``text``, sorted and never overlapping. ``kinds=None`` enables every detector."""
    return [PiiSpan(s, e, _KINDS[k - 1]) for s, e, k in _core.pii_scan(text, _mask(kinds))]


class PiiStream:
    """Streaming masker: ``feed()`` returns the text that is safe to release, already redacted; ``finish()`` returns
    the rest. ``counts`` holds the number of masked matches per kind so far (found kinds only).

    ``kinds=None`` enables every detector. ``max_holdback`` (bytes of UTF-8, 64 to 4096) caps the held text.
    """

    __slots__ = ("_s", "feed", "finish")

    def __init__(self, kinds: Iterable[PiiKind] | None = None, max_holdback: int = 512) -> None:
        if isinstance(max_holdback, bool) or not isinstance(max_holdback, int) or not 64 <= max_holdback <= 4096:
            raise ValueError(f"max_holdback must be an int from 64 to 4096, got {max_holdback!r}")
        self._s = _core.PiiStream(_mask(kinds), max_holdback)
        # feed(text) -> str: adds text to the stream; returns the redacted text that can be released now (may be "").
        # finish() -> str: ends the stream and returns the rest; the stream cannot be fed afterwards.
        # Bound straight to the C++ methods: one call per chunk, no Python frame.
        self.feed: Callable[[str], str] = self._s.feed
        self.finish: Callable[[], str] = self._s.finish

    @property
    def counts(self) -> dict[PiiKind, int]:
        """Number of masked matches per kind so far (found kinds only)."""
        return {k: n for k, n in zip(_KINDS, self._s.counts, strict=True) if n}


def redact(text: str, kinds: Iterable[PiiKind] | None = None) -> tuple[str, dict[PiiKind, int]]:
    """``text`` with every match replaced by its placeholder, and the number of matches per kind (found kinds only)."""
    out, spans = _core.pii_redact(text, _mask(kinds))
    counts: dict[PiiKind, int] = {}
    for _, _, k in spans:
        kind = _KINDS[k - 1]
        counts[kind] = counts.get(kind, 0) + 1
    return out, counts
