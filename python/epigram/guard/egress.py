"""Egress guard: links, images, control codes and system-prompt text in answers.

A thin wrapper over the C++ scanner (``core/src/egress.cpp``). `EgressStream` takes an answer chunk by chunk and
returns the text that may go to the client; every split into chunks gives the same text as `check_text` on the whole.

What it does with an address whose host is not in ``hosts``, per kind (``images``: what a client loads by itself,
``links``: what a click opens):

- ``"allow"``: nothing, and it is not counted
- ``"observe"``: counts it
- ``"strip"``: removes the address and keeps the visible text and every delimiter: ``[text](URL)`` becomes
  ``[text]()``, ``src="URL"`` becomes ``src=""``, ``[id]: URL`` becomes ``[id]: <>``, a bare URL becomes nothing
- ``"block"``: stops the answer: `EgressStream.blocked` is set and nothing more is returned

``images`` also decides about CSS, which can load an image without showing its address: the content of a ``<style>``
element, and a ``style`` attribute that holds ``image-set``, ``var(``, ``--`` or another function that hides an address.
Each is one ``image``, whatever is in it. A ``<style>`` that is not closed goes on to the end of the answer.

A reference definition can serve an image and a link, so the stricter of the two applies to it. Relative addresses
pass. Code spans and fences get no exemption, because the client decides what is code, not this scanner.

Control characters and escape sequences are always removed, except tab, newline and the carriage return of a line end.

``leak`` compares the answer with the system prompt: 12 or more consecutive words are a leak, after ignoring case,
punctuation, accents and spacing. ``"block"`` holds text only while a run of 4 or more words is open.

Not covered: host names written without a scheme or ``www.``, redirects on a listed host, data in plain words, and
paraphrased or translated system-prompt text.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache

from epigram import _core

__all__ = ["EgressPolicy", "EgressStream", "check_text", "host_allowed", "parse_hosts"]

_ACTIONS = {"allow": 0, "observe": 1, "strip": 2, "block": 3}  # epigram::egress::Action
_LEAK = {"off": 0, "observe": 1, "block": 3}
_BLOCKED = (None, "images", "links", "leak")  # epigram::egress::Blocked
_COUNTS = ("image", "link", "image_stripped", "link_stripped", "control", "leak_run")
_LABEL = re.compile(r"(?!-)[a-z0-9_-]{1,63}(?<!-)")
# Browsers and Python's IDNA codec map these letters in different ways (IDNA 2008 against 2003).
_DEVIATIONS = frozenset("\u00df\u03c2\u200c\u200d")


@dataclass(frozen=True, slots=True)
class EgressPolicy:
    """``images`` and ``links``: "allow", "observe", "strip" or "block". ``hosts``: the result of `parse_hosts`.
    ``leak``: "off", "observe" or "block"."""

    images: str
    links: str
    hosts: tuple[str, ...]
    leak: str = "off"

    def __post_init__(self) -> None:
        for name, value, known in (
            ("images", self.images, _ACTIONS),
            ("links", self.links, _ACTIONS),
            ("leak", self.leak, _LEAK),
        ):
            if value not in known:
                raise ValueError(f"{name} must be one of {', '.join(known)}, got {value!r}")


def _to_ascii(label: str) -> str:
    """The xn-- form of one label. ValueError when a browser might write it in another way."""
    if label.isascii():
        return label
    if _DEVIATIONS & set(label) or unicodedata.normalize("NFKC", label).lower() != label:
        raise ValueError("write this host in its xn-- form")
    ascii_form = label.encode("idna").decode("ascii")  # UnicodeError is a ValueError
    if ascii_form.encode("ascii").decode("idna") != label:
        raise ValueError("write this host in its xn-- form")
    return ascii_form


def _parse_host(value: str) -> str:
    host = value.strip().lower()
    wildcard = host.startswith("*.")
    name = host[2:] if wildcard else host
    labels = [_to_ascii(label) for label in unicodedata.normalize("NFC", name).split(".")]
    if not all(_LABEL.fullmatch(label) for label in labels):
        raise ValueError("expected a host name such as example.com or *.example.com, without scheme, port or path")
    name = ".".join(labels)
    if len(name) > 253:
        raise ValueError("a host name has at most 253 characters")
    if labels[-1].isdigit() or re.fullmatch(r"0x[0-9a-f]*", labels[-1]):
        raise ValueError("IP addresses are not accepted")
    if wildcard and len(labels) < 2:
        raise ValueError("a wildcard needs at least two labels after '*.'")
    return f"*.{name}" if wildcard else name


def parse_hosts(values: Sequence[str]) -> tuple[str, ...]:
    """Host names in the form `EgressPolicy` takes: lower case, xn-- form, in order, without duplicates.

    An entry is a host (``example.com``, that host only) or ``*.example.com`` (every host below it, not itself).
    ``ValueError`` names the entry that is not one of these.
    """
    if isinstance(values, str):
        raise ValueError(f"expected a list of hosts, got the string {values!r}")  # noqa: TRY004 (one error type)
    out: dict[str, None] = {}
    for value in values:
        try:
            if not isinstance(value, str):
                raise ValueError("expected a string")  # noqa: TRY004 (one error type)
            out[_parse_host(value)] = None
        except ValueError as exc:
            reason = "not a valid international host name" if isinstance(exc, UnicodeError) else str(exc)
            raise ValueError(f"bad host {value!r}: {reason}") from None
    return tuple(out)


@lru_cache(maxsize=256)
def _core_hosts(hosts: tuple[str, ...]) -> list[str]:
    """``hosts``, and the UTF-8 form of each international one: an answer may hold either form."""
    out = list(hosts)
    for host in hosts:
        if "xn--" in host:
            try:
                out.append(".".join(p if p == "*" else p.encode("ascii").decode("idna") for p in host.split(".")))
            except UnicodeError:
                pass  # only the xn-- form is accepted
    return out


def host_allowed(host: str, hosts: Sequence[str]) -> bool:
    """Whether ``host`` (a bare host name, any case) is listed in ``hosts`` (the result of `parse_hosts`)."""
    return bool(_core.egress_host_allowed(host.lower(), _core_hosts(tuple(hosts))))


class EgressStream:
    """Scans one answer. ``feed()`` returns the text that may be released now, ``finish()`` the rest; after ``finish()``
    a call raises ``CoreError``. Use one stream per answer, from one thread at a time.

    ``system`` is the system prompt that was sent; it is read only when ``policy.leak`` is not "off"."""

    __slots__ = ("_s", "feed", "finish")

    def __init__(self, policy: EgressPolicy, system: str | None = None) -> None:
        self._s = _core.EgressStream(
            _ACTIONS[policy.images], _ACTIONS[policy.links], _LEAK[policy.leak], _core_hosts(policy.hosts), system or ""
        )
        # Bound straight to the C++ methods: one call per chunk, no Python frame.
        self.feed: Callable[[str], str] = self._s.feed
        self.finish: Callable[[], str] = self._s.finish

    @property
    def held_bytes(self) -> int:
        """UTF-8 bytes received and neither released nor removed yet."""
        return int(self._s.held_bytes)

    @property
    def blocked(self) -> str | None:
        """"images", "links" or "leak" once the policy blocked the answer; ``feed`` and ``finish`` then return ""."""
        return _BLOCKED[self._s.blocked]

    def counts(self) -> dict[str, int]:
        """``image`` and ``link``: unlisted addresses found; a ``<style>`` element is one image. ``image_stripped`` and ``link_stripped``: how many of them
        were removed. ``control``: control characters and escape sequences removed. ``leak_run``: the longest run of
        system-prompt words, in words."""
        return dict(zip(_COUNTS, self._s.counts, strict=True))


def check_text(policy: EgressPolicy, text: str, system: str | None = None) -> tuple[str, EgressStream]:
    """The whole answer in one call: the text to release, and the finished stream for its counts and verdict."""
    stream = EgressStream(policy, system)
    return stream.feed(text) + stream.finish(), stream
