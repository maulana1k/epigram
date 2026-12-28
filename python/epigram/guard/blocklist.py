"""Blocklists for guards, built on ``epigram._core.Blocklist``.

File format: UTF-8, one phrase per line; a line whose first non-blank character is ``#`` is a comment; blank lines are
ignored; leading and trailing whitespace of a line is dropped. At most 10,000 phrases (``[guard]
blocklist_max_phrases`` may lower the limit) of at most 256 bytes each. A list given in a decorator holds the same
phrases inline.

Matching (C++, epigram-core): ASCII case-insensitive, whole words (a boundary is anything that is not an ASCII letter or
digit; bytes >= 0x80 count as boundaries), a whitespace run in a phrase matches any whitespace run (ASCII whitespace and
U+00A0, U+2000 to U+200A, U+202F, U+205F, U+3000); zero-width characters (U+200B to U+200D, U+2060, U+FEFF) are
skipped. Non-ASCII letters match exactly (no Unicode case folding). Known limits: punctuation inside a word is not
skipped, and a non-ASCII letter next to a hit is a boundary. Offsets are ``str`` (code point) offsets, end exclusive.

``load_blocklist`` parses once and caches: files by resolved path and SHA-256 of the content, lists by their phrases.
A `Blocklist` is immutable and thread-safe; a `BlocklistStream` is one per stream and not thread-safe.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from epigram import _core

__all__ = ["Blocklist", "BlocklistError", "BlocklistHit", "BlocklistStream", "load_blocklist"]

MAX_PHRASES = 10_000  # epigram::blocklist::kMaxPhrases
MAX_PHRASE_BYTES = 256  # epigram::blocklist::kMaxPhraseBytes


class BlocklistError(ValueError):
    """A blocklist that cannot be loaded: missing or unreadable file, bad UTF-8, a phrase too long, too many phrases."""


@dataclass(frozen=True, slots=True)
class BlocklistHit:
    """One match: ``text[start:end]`` matches ``phrase`` (the listed phrase, not the matched text)."""

    start: int
    end: int
    phrase: str


class Blocklist:
    """A compiled phrase list. `scan(text)` finds every hit; `stream()` starts a streaming matcher."""

    __slots__ = ("_core", "phrases", "source")

    def __init__(self, phrases: Sequence[str], source: str = "<list>") -> None:
        self.phrases: tuple[str, ...] = tuple(phrases)
        self.source = source  # file path or "<list>", for messages
        self._core = _core.Blocklist(list(self.phrases))

    @property
    def max_phrase_bytes(self) -> int:
        """Longest phrase in bytes after whitespace normalisation."""
        return int(self._core.max_phrase_bytes)

    def scan(self, text: str) -> list[BlocklistHit]:
        """Every hit in ``text``, ordered by end offset (then longer phrase first)."""
        return [BlocklistHit(s, e, self.phrases[i]) for s, e, i in self._core.scan(text)]

    def stream(self) -> BlocklistStream:
        """A streaming matcher sharing this list."""
        return BlocklistStream(self)

    def __len__(self) -> int:
        return len(self.phrases)

    def __repr__(self) -> str:
        return f"Blocklist({self.source!r}, {len(self.phrases)} phrases)"


class BlocklistStream:
    """Streaming matcher: ``feed(text)`` returns the hits that end in the text seen so far (stream code point offsets);
    ``lookahead`` is the number of code points at the end of the stream the caller must still hold back, because a
    hit could start there; ``finish()`` returns the hits that need the end of the stream to be decided."""

    __slots__ = ("_phrases", "_s")

    def __init__(self, blocklist: Blocklist) -> None:
        self._phrases = blocklist.phrases
        self._s = _core.BlocklistStream(blocklist._core)

    def feed(self, text: str) -> list[BlocklistHit]:
        return [BlocklistHit(s, e, self._phrases[i]) for s, e, i in self._s.feed(text)]

    def finish(self) -> list[BlocklistHit]:
        return [BlocklistHit(s, e, self._phrases[i]) for s, e, i in self._s.finish()]

    @property
    def lookahead(self) -> int:
        return int(self._s.lookahead)


_CACHE: dict[tuple[object, ...], Blocklist] = {}
_LOCK = threading.Lock()


def _check(phrases: list[str], where: list[str], max_phrases: int, source: str) -> None:
    if len(phrases) > max_phrases:
        raise BlocklistError(f"{source}: {len(phrases)} phrases, more than the limit of {max_phrases}")
    for phrase, at in zip(phrases, where, strict=True):
        if len(phrase.encode("utf-8", "surrogatepass")) > MAX_PHRASE_BYTES:
            raise BlocklistError(f"{source}: {at}: phrase longer than {MAX_PHRASE_BYTES} bytes")


def _from_file(path: Path, max_phrases: int) -> Blocklist:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise BlocklistError(f"blocklist file {path} does not exist") from None
    except OSError as exc:
        raise BlocklistError(f"blocklist file {path} cannot be read: {exc.strerror or exc}") from None
    key = ("file", str(path), hashlib.sha256(data).hexdigest(), max_phrases)
    with _LOCK:
        hit = _CACHE.get(key)
    if hit is not None:
        return hit
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BlocklistError(f"blocklist file {path} is not valid UTF-8 (byte {exc.start})") from None
    phrases: list[str] = []
    where: list[str] = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if s and not s.startswith("#"):
            phrases.append(s)
            where.append(f"line {n}")
    _check(phrases, where, max_phrases, str(path))
    bl = Blocklist(phrases, source=str(path))
    with _LOCK:
        return _CACHE.setdefault(key, bl)


def _from_list(items: Sequence[str], max_phrases: int) -> Blocklist:
    phrases: list[str] = []
    for i, item in enumerate(items):
        if not isinstance(item, str):
            raise BlocklistError(f"blocklist item {i} is not a str ({type(item).__name__})")
        s = item.strip()
        if not s:
            raise BlocklistError(f"blocklist item {i} is empty")
        phrases.append(s)
    key = ("list", tuple(phrases), max_phrases)
    with _LOCK:
        hit = _CACHE.get(key)
    if hit is not None:
        return hit
    _check(phrases, [f"item {i}" for i in range(len(phrases))], max_phrases, "<list>")
    bl = Blocklist(phrases)
    with _LOCK:
        return _CACHE.setdefault(key, bl)


def load_blocklist(path_or_list: str | Path | Sequence[str], *, max_phrases: int = MAX_PHRASES) -> Blocklist:
    """A compiled blocklist from a file path (``str`` or ``Path``; relative paths resolve against the current
    directory) or a list of phrases. Raises `BlocklistError` when it cannot be loaded."""
    if isinstance(max_phrases, bool) or not isinstance(max_phrases, int) or not 1 <= max_phrases <= MAX_PHRASES:
        raise ValueError(f"max_phrases must be an int from 1 to {MAX_PHRASES}, got {max_phrases!r}")
    if isinstance(path_or_list, (str, Path)):
        return _from_file(Path(path_or_list).resolve(), max_phrases)
    if isinstance(path_or_list, (bytes, bytearray)) or not isinstance(path_or_list, Sequence):
        raise BlocklistError(f"a blocklist is a file path or a list of phrases, got {type(path_or_list).__name__}")
    return _from_list(path_or_list, max_phrases)
