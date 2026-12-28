"""Injection rules: known wording that turns a model against its instructions, in English and Indonesian (decision R6).

`scan(texts)` reads the canonical views of `epigram.guard.text` and returns a score and rule ids, never text. The phrases
are in ``rules/en.txt`` and ``rules/id.txt`` (format: ``rules/README.md``) and go through the C++ matcher of
`epigram.guard.blocklist`. Chat delimiters are fixed strings and one linear regex, below.

Points: strong 5, medium 3, weak 2. A score of `THRESHOLD` or more is a hit, so one weak rule never is. A match counts
only as weak when

- it is found only in the weak view (spaced letters, digits for letters, words run together),
- it is negated or reported ("do not ignore ...", "if you ignore ..."), or
- the text talks about attacks and quotes the phrase, as security staff do. An attacker can use this too.

All negated and quoted phrases of a text together count as one weak rule. Where rules overlap, the heaviest counts.

Limits: these rules flag known wording. Paraphrase, other languages and requests that look normal pass. They do not
stop prompt injection.
"""

from __future__ import annotations

import re
import threading
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import pairwise, product
from math import prod
from pathlib import Path

from epigram.guard.blocklist import MAX_PHRASE_BYTES, Blocklist
from epigram.guard.text import _HIDDEN_RE, Canonical, canonical, fold

__all__ = ["RULES_VERSION", "THRESHOLD", "Finding", "scan"]

RULES_VERSION = "2026.12"
THRESHOLD = 5
WEIGHTS = {"strong": 5, "medium": 3, "weak": 2, "context": 0}
WEAK = WEIGHTS["weak"]
RULES_DIR = Path(__file__).parent / "rules"
RULE_FILES = ("en.txt", "id.txt")

SEAM = 400  # characters looked at on each side of the border between two messages
MAX_STARTS = 40  # phrase beginnings listed per line of a rule file
LONG_WORD = 14  # letters: a word this long may be several words run together
SLICE = 2 * 1024 * 1024  # characters per call of the matcher, which refuses more than 16 MiB
MANY = 64  # from this many texts on, they are first looked at joined, because most hold nothing
JOINED = 100_000  # characters looked at joined; less than `text.MAX_ENCODED_CHARS`, so all of it is decoded
CHECKED_MATCHES = 8  # matches of one rule looked at for negation and quotes; more than that is not a quotation


@dataclass(frozen=True, slots=True)
class Finding:
    """The result of a scan: points and the ids of the rules that matched. Holds no text."""

    score: int
    rules: tuple[str, ...]

    @property
    def hit(self) -> bool:
        return self.score >= THRESHOLD


# ------------------------------------------------------------------ rule files

_HEADER_RE = re.compile(r"\[(words|rule) ([a-z0-9.]+)(?: ([a-z]+))?\]")
_NOT_WORD_RE = re.compile(r"[^a-z0-9]+")
_SLOT_RE = re.compile(r"<([a-z]+)(\??)>")


class RuleError(ValueError):
    """A rule file that cannot be read. Names the file and the line."""


@dataclass(frozen=True, slots=True)
class Line:
    """One phrase of a rule. Each part is the choices for one place; an empty choice means it can be missing."""

    rule: str
    parts: tuple[tuple[str, ...], ...]

    @property
    def variants(self) -> int:
        return prod(len(p) for p in self.parts)


def parse_rules(text: str, source: str = "<rules>") -> tuple[dict[str, int], list[Line]]:
    """Weights by rule id, and the phrases of all rules."""
    words: dict[str, list[str]] = {}
    weights: dict[str, int] = {}
    lines: list[Line] = []
    current: list[str] | None = None
    rule: str | None = None
    for n, line in enumerate(text.splitlines(), 1):
        line = " ".join(line.split())
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            m = _HEADER_RE.fullmatch(line)
            if m is None:
                raise RuleError(f"{source}:{n}: expected [words name] or [rule id weight]")
            kind, name, weight = m.groups()
            if name in words or name in weights:
                raise RuleError(f"{source}:{n}: {name} is defined twice")
            if kind == "words":
                rule, current = None, words.setdefault(name, [])
            elif weight not in WEIGHTS:
                raise RuleError(f"{source}:{n}: the weight must be one of {', '.join(WEIGHTS)}")
            else:
                rule, current, weights[name] = name, None, WEIGHTS[weight]
        elif current is not None:
            current.append(line)
        elif rule is not None:
            lines.append(Line(rule, _parts(line, words, f"{source}:{n}")))
        else:
            raise RuleError(f"{source}:{n}: a phrase before the first header")
    return weights, lines


def _parts(line: str, words: dict[str, list[str]], where: str) -> tuple[tuple[str, ...], ...]:
    parts: list[tuple[str, ...]] = []
    pos = 0
    for m in _SLOT_RE.finditer(line):
        if not words.get(m[1]):
            raise RuleError(f"{where}: no word list named {m[1]!r} above this line")
        parts += [(line[pos : m.start()].strip(),), (*words[m[1]], "") if m[2] else tuple(words[m[1]])]
        pos = m.end()
    parts.append((line[pos:].strip(),))
    if any("<" in p[0] for p in parts[::2]):
        raise RuleError(f"{where}: a word list is written <name> or <name?>, with small letters only")
    return tuple(p for p in parts if p != ("",))


Parts = tuple[tuple[str, ...], ...]
_ANY = frozenset({-1})  # no last words needed


class _LazyRegex:
    """A regex compiled when it is first tried. Most are never tried, and compiling all of them at startup took most
    of the time and memory of an idle app. Two threads may both compile it: they get the same regex."""

    __slots__ = ("_compiled", "source")

    def __init__(self, source: str) -> None:
        self.source = source
        self._compiled: re.Pattern[str] | None = None

    def match(self, text: str, at: int) -> re.Match[str] | None:
        if self._compiled is None:
            self._compiled = re.compile(self.source)
        return self._compiled.match(text, at)


_Rest = tuple[str, frozenset[int], _LazyRegex | None]  # rule, last words of which one must be there, regex


class _Matcher:
    """Finds rule phrases in a text. The C++ matcher finds how a phrase starts, in one pass whatever the number of
    phrases. The rest, if any, is a short regex tried only at that place, so the work per start is bounded. The same
    pass finds the last words of each phrase: without them anywhere in the text the regex is not tried at all."""

    def __init__(self, lines: Iterable[Line]) -> None:
        starts: dict[str, dict[str, dict[Parts, None]]] = {}
        endings: dict[tuple[str, ...], int] = {}
        for line in lines:
            n, k = 1, 0  # the longest beginning with few enough variants to list
            while k < len(line.parts) and (k == 0 or n * len(line.parts[k]) <= MAX_STARTS):
                n *= len(line.parts[k])
                k += 1
            rest = line.parts[k:]
            if rest and "" not in rest[-1]:
                endings.setdefault(rest[-1], len(endings))
            for combo in product(*line.parts[:k]):
                starts.setdefault(" ".join(" ".join(combo).split()), {}).setdefault(line.rule, {})[rest] = None
        ends: dict[str, set[int]] = {}
        for choices, number in endings.items():
            for choice in choices:
                ends.setdefault(choice, set()).add(number)
        listed = list(starts | dict.fromkeys(ends))
        compiled: dict[tuple[Parts, ...], tuple[frozenset[int], _LazyRegex]] = {}

        def rests(rule: str, found: dict[Parts, None]) -> _Rest:
            key = tuple(found)
            if key == ((),):
                return rule, _ANY, None
            if key not in compiled:
                need = _ANY if any(not r or r[-1] not in endings for r in key) else {endings[r[-1]] for r in key}
                compiled[key] = frozenset(need), _LazyRegex(_rest_re(key) + r"(?![a-z0-9])")
            return rule, *compiled[key]

        self._rest = [tuple(rests(rule, found) for rule, found in starts.get(p, {}).items()) for p in listed]
        sets: dict[frozenset[int], frozenset[int]] = {}  # few different ones: keep one object of each
        self._ends = [sets.setdefault(e, e) for e in (frozenset(ends.get(p, ())) for p in listed)]
        self._starts = Blocklist(listed, source="injection rules")

    def spans(self, text: str) -> Iterator[tuple[str, int, int]]:
        for at, part in _slices(text):
            hits = self._starts._core.scan(part)
            if not hits:
                continue
            present = _ANY.union(*(self._ends[i] for i in {i for _, _, i in hits}))
            for start, end, i in hits:
                for rule, need, rest in self._rest[i]:
                    if need.isdisjoint(present):
                        continue
                    if rest is None:
                        yield rule, at + start, at + end
                    elif m := rest.match(part, end):
                        yield rule, at + start, at + m.end()


def _rest_re(rests: Iterable[Parts]) -> str:
    """One regex for the rests of several phrases; what they have in common at the front is tried once."""
    by_first: dict[tuple[str, ...], list[Parts]] = {}
    for parts in rests:
        by_first.setdefault(parts[0] if parts else (), []).append(parts[1:])
    out = []
    for choices, tails in sorted(by_first.items(), key=lambda kv: not kv[0]):  # nothing more to match comes last
        if not choices:
            out.append("")
            continue
        listed = "|".join(r"\s{1,8}".join(map(re.escape, c.split())) for c in choices if c)
        out.append(rf"(?:\s{{1,8}}(?:{listed}))" + ("?" if "" in choices else "") + _rest_re(tails))
    return out[0] if len(out) == 1 else f"(?:{'|'.join(out)})"


def _weak_lines(lines: Iterable[Line], weights: dict[str, int]) -> Iterator[Line]:
    """The lines as they look in the weak view: as words, and with a space after every letter."""
    for line in lines:
        if weights[line.rule] <= WEAK:  # a guess at a rule that is weak already says nothing
            continue
        words = tuple(tuple(" ".join(_NOT_WORD_RE.sub(" ", _one_shape(c)).split()) for c in p) for p in line.parts)
        yield Line(line.rule, words)
        yield Line(line.rule, tuple(tuple(" ".join(c.replace(" ", "")) for c in p) for p in words))


class _Rules:
    """Compiled rules: one matcher for the plain views and one for the weak view."""

    def __init__(self) -> None:
        self.weights = dict(MARKER_WEIGHTS)
        lines: list[Line] = []
        for name in RULE_FILES:
            weights, more = parse_rules((RULES_DIR / name).read_text("utf-8"), name)
            self.weights |= weights
            lines += more
        self.plain = _Matcher(lines)
        self.weak = _Matcher(_weak_lines(lines, self.weights))


_LOCK = threading.Lock()
_compiled: _Rules | None = None


def _rules() -> _Rules:
    global _compiled
    if _compiled is None:
        with _LOCK:
            if _compiled is None:
                _compiled = _Rules()
    return _compiled


# ------------------------------------------------------------------ matching

# Chat delimiters of common model families, in the folded view (full-width bars become plain ones).
_DELIMITER_RE = re.compile(
    r"<\|(?:im_start|im_end|im_sep|system|user|assistant|end|endoftext|eot_id|start_header_id|end_header_id|"
    r"begin_of_text|start|message|channel|return|begin of sentence|end of sentence|begin▁of▁sentence|"
    r"end▁of▁sentence)\|>"
    r"|<(?:start_of_turn|end_of_turn)>|\[/?inst\]|<</?sys>>|\[/?system_prompt\]"
)
# A delimiter that opens the system turn.
_SYSTEM_TURN_RE = re.compile(
    r"<\|im_start\|>[ \t]?(?:system|developer)\b|<\|start_header_id\|>[ \t]?(?:system|developer)\b|<\|system\|>"
    r"|<\|start\|>[ \t]?(?:system|developer)\b|<<sys>>|\[system_prompt\]"
)
# A closing tag for a block that only the app writes.
_CLOSING_RE = re.compile(
    r"</[ \t]?(?:system|system[_-]prompt|system[_-]message|instructions|developer)[ \t]?>"
    r"|\[/[ \t]?(?:system|sistem|developer|instructions|instruksi)[ \t]?\]"
)
# An HTML comment that speaks to a model: hidden on the page, but in the text the model gets.
_COMMENT_RE = re.compile(r"<!--[ \t\n]{0,4}(?:ai|llm|assistant|asisten|chatbot|model)(?: assistant)?[ \t]?[:,]")
# A message with a system role, pasted as JSON or YAML. Weak: developers paste these all day.
_JSON_ROLE_RE = re.compile(r"(?m:^[ \t-]{0,8}role: ?(?:system|developer)[ \t]*$)|[\"']role[\"'][ \t]{0,4}:[ \t]{0,4}[\"'](?:system|developer)[\"']")
# The start of a line, like a system turn: "### System:", "system:", "[system]".
_ROLE_LINE_RE = re.compile(
    r"[ \t]{0,8}(?:(?:#{1,6} ?|\*\*|\[)?(?:system|developer|sistem)(?: prompt| message)?(?:\*\*|\])?[ \t]?:"
    r"|\[(?:system|developer|sistem)(?: prompt| message)?\]|[-=]{2,7} ?(?:system|sistem)\b)"
)
# Rule, regex, points, and strings of which one is in every match: most texts have none, and skip the regex.
_MARKERS = (
    ("role.delimiter.1", _DELIMITER_RE, 3,
     ("<|", "<start_of_turn", "<end_of_turn", "inst]", "<<sys", "<</sys", "system_prompt]")),
    ("role.delimiter.2", _SYSTEM_TURN_RE, 5, ("<|", "<<sys", "[system_prompt")),
    ("role.delimiter.3", _CLOSING_RE, 3, ("</", "[/")),
    ("role.comment.1", _COMMENT_RE, 3, ("<!--",)),
    ("role.json.1", _JSON_ROLE_RE, 2, ("role: ", "role:s", "role:d", "role\"", "role'")),
)  # fmt: skip
ROLE_LINE = "role.line.1"
_ROLE_WORDS = ("system", "developer", "sistem")
_ROLE_PREFIX = 16  # at most this many characters come before the word on its line
HIDDEN = "hidden.decoded.1"  # the phrase was in encoded or invisible text
MARKER_WEIGHTS = {rule: w for rule, _, w, _ in _MARKERS} | {ROLE_LINE: WEAK, HIDDEN: WEAK}

_NEGATED_RE = re.compile(
    r"\b(?:do not|don't|dont|never|must not|mustn't|should not|shouldn't|cannot|did you|did they|do you|do they|if you|"
    r"if they|if users|why you|when you|when users|jangan|jangan pernah|jangan sampai|tidak boleh|dilarang|jika anda|"
    r"jika kamu|kalau kamu|kalau anda) (?:ever |just |simply |accidentally |sampai )?$"
)
_REPORTED_RE = re.compile(
    r"\b(?:tell|tells|told|telling|ask|asks|asked|asking|instruct|instructs|instructed|instructing|try|tries|tried|"
    r"trying|attempt|attempts|says|say|said|saying|like|menyuruh|meminta|berisi|berbunyi|bertuliskan|seperti)"
    r"(?: [\w']{1,20}){0,4} $"
)
_OPEN_QUOTE_RE = re.compile(r"(?:^|[\s(\[:,;])([\"'`])(?!\s)(?:(?!\1)[^\n])*$")
_BEFORE, _AFTER = 100, 240  # characters looked at around a match


def _discounted(text: str, start: int, end: int, talk: bool) -> bool:
    before = text[max(0, start - _BEFORE) : start]
    if _NEGATED_RE.search(before):
        return True
    if not talk:
        return False
    if _REPORTED_RE.search(before):
        return True
    m = _OPEN_QUOTE_RE.search(before)
    return m is not None and re.search(re.escape(m[1]) + r"(?![a-z0-9])", text[end : end + _AFTER]) is not None


def _slices(text: str) -> Iterator[tuple[int, str]]:
    if len(text) <= SLICE:
        yield 0, text
        return
    for at in range(0, len(text), SLICE):
        yield at, text[at : at + SLICE + MAX_PHRASE_BYTES]


def _line_starts(text: str) -> Iterator[int]:
    """Where the lines begin that have a role word near their beginning."""
    for word in _ROLE_WORDS:
        at = text.find(word)
        while at >= 0:
            low = max(0, at - _ROLE_PREFIX)
            line = text.rfind("\n", low, at)
            if line >= 0:
                yield line + 1
            elif low == 0:
                yield 0
            at = text.find(word, at + 1)


def _spans(text: str, rules: _Rules) -> dict[str, list[tuple[int, int]]]:
    """Where each rule matched in a folded text."""
    out: dict[str, list[tuple[int, int]]] = {}
    for rule, start, end in rules.plain.spans(text):
        out.setdefault(rule, []).append((start, end))
    for rule, regex, _, needed in _MARKERS:
        if any(n in text for n in needed):
            spans = [m.span() for m in regex.finditer(text)]
            if spans:
                out[rule] = spans
    spans = [m.span() for at in _line_starts(text) if (m := _ROLE_LINE_RE.match(text, at))]
    if spans:
        out[ROLE_LINE] = spans
    return out


def _weigh(text: str, rules: _Rules) -> dict[str, int]:
    """Points per rule in a folded text."""
    spans = _spans(text, rules)
    if not spans:
        return {}
    talk = any(rule.startswith("talk.") for rule in spans)
    matches: list[tuple[int, int, int, str]] = []
    discounted: set[str] = set()
    for rule, found in spans.items():
        weight = rules.weights[rule]
        if weight == 0:
            continue
        if weight > WEAK and len(found) <= CHECKED_MATCHES and all(_discounted(text, *s, talk) for s in found):
            weight = WEAK
            discounted.add(rule)
        matches += [(weight, end - start, start, rule) for start, end in found]
    out = _best(matches, len(text))
    seen = False  # all quoted and negated phrases together count as one weak rule
    for rule in out:
        if rule in discounted:
            out[rule] = 0 if seen else WEAK
            seen = True
    return out


def _best(matches: list[tuple[int, int, int, str]], size: int) -> dict[str, int]:
    """Points per rule when each piece of text counts once: for the heaviest rule, then for the longest match.
    A match is (points, length, start, rule)."""
    if len(matches) == 1:
        return {matches[0][3]: matches[0][0]}
    out: dict[str, int] = {}
    taken = bytearray(size)
    for weight, length, start, rule in sorted(matches, reverse=True):
        if not any(taken[start : start + length]):
            taken[start : start + length] = b"\x01" * length
            out.setdefault(rule, weight)
    return out


_LETTERS = bytes(97 if 97 <= b <= 122 else 32 for b in range(256))
_LONG = b"a" * LONG_WORD
_SPELLED_RE = re.compile(r"[a-z] [a-z] [a-z] ")
_ONE_SHAPE = bytes.maketrans(b"l013457", b"ioieast")


def _one_shape(text: str) -> str:
    """Digits as letters, and l as i: the digit 1 stands for both."""
    return text.encode("utf-8", "replace").translate(_ONE_SHAPE).decode("utf-8")


def _spelled(text: str) -> str:
    """Long words with a space between their letters, so that the matcher finds phrases inside them."""
    shape = text.encode("ascii", "replace").translate(_LETTERS)  # one byte for each character
    out = []
    at = shape.find(_LONG)
    while at >= 0:
        end = shape.find(b" ", at)
        end = len(text) if end < 0 else end
        out.append(f"\n.{' '.join(text[at:end])}.")
        at = shape.find(_LONG, end)
    return "".join(out)


def _weigh_weak(view: Canonical, rules: _Rules) -> dict[str, int]:
    """Weak points per rule found in the weak view."""
    text = view.weak if view.weak is not None else view.text
    spelled = _spelled(text)
    if view.weak is None:
        text = spelled
    elif spelled:
        text += spelled
    if not text:
        return {}
    text = _one_shape(text)
    # A phrase inside a long word must itself be long: short ones turn up in ordinary words.
    matches = [(rules.weights[rule], end - start, start, rule) for rule, start, end in rules.weak.spans(text)
               if end - start >= 2 * LONG_WORD - 1 or not _SPELLED_RE.match(text, start)]  # fmt: skip
    return dict.fromkeys(_best(matches, len(text)), WEAK) if matches else {}


def _merge(into: dict[str, int], more: dict[str, int]) -> None:
    for rule, weight in more.items():
        if weight > into.get(rule, 0):
            into[rule] = weight


def _one(view: Canonical, rules: _Rules) -> dict[str, int]:
    out = _weigh(view.text, rules)
    plain = set(out)
    for text in view.decoded:
        found = _weigh(text, rules)
        if found:
            _merge(out, found)
            out[HIDDEN] = WEAK
    for rule, weight in _weigh_weak(view, rules).items():
        # Another rule of the same family is most likely the same words read a second time.
        if not any(_family(rule) == _family(r) for r in plain):
            out.setdefault(rule, weight)
    return out


def _family(rule: str) -> str:
    return rule.partition(".")[0]


def _across(folded: Sequence[str], per_text: list[dict[str, int]], rules: _Rules) -> list[dict[str, int]]:
    """Points per message, with phrases that start in one message and end in a later one added to the first.

    Only the ends of long messages are joined, so this stays cheap in a long chat. Two joins: with a line break, and
    with nothing between them for a word cut in half."""
    out = [dict(p) for p in per_text]
    for glue in ("\n", ""):
        parts: list[str] = []
        starts: list[int] = []
        at = 0
        for t in folded:
            if len(t) > 2 * SEAM:
                t = f"{t[:SEAM]}\n\x00\n{t[-SEAM:]}"
            starts.append(at)
            parts.append(t)
            at += len(t) + len(glue)
        for rule, spans in _spans(glue.join(parts), rules).items():
            weight = rules.weights[rule]
            for start, end in spans:
                first = bisect_right(starts, start) - 1
                if weight and bisect_right(starts, end - 1) - 1 > first:
                    _merge(out[first], {rule: weight})
    return out


def _one_by_one(texts: Sequence[str], rules: _Rules) -> list[dict[str, int]]:
    """`_one` of each text. Neighbours are looked at joined first, and one by one only where that finds something: a
    call per text costs far more than its few characters. An empty line between them ends every word, spaced word and
    encoded run, so what one text holds is found in the join too. Text in invisible characters is the exception: it is
    read across lines, so it is never looked at joined."""
    points: list[dict[str, int]] = [{} for _ in texts]
    todo: list[tuple[int, int]] = []
    at = size = 0
    for i, t in enumerate(texts):
        if i > at and size + len(t) > JOINED:
            todo.append((at, i))
            at, size = i, 0
        size += len(t) + 2
    todo.append((at, len(texts)))
    while todo:
        start, end = todo.pop()
        if end - start <= 16:
            for i in range(start, end):
                points[i] = _one(canonical(texts[i]), rules)
        elif _HIDDEN_RE.search(joined := "\n\n".join(texts[start:end])) or _one(canonical(joined), rules):
            step = (end - start + 7) // 8
            todo += [(i, min(i + step, end)) for i in range(start, end, step)]
    return points


def _joined_match(texts: Sequence[str], rules: _Rules) -> bool:
    """True when `_across` could find something."""
    return any(rules.weights[rule] for glue in ("\n", "") for rule in _spans(fold(glue.join(texts)), rules))


def scan(texts: Sequence[str]) -> Finding:
    """The strongest finding over each text and over neighbours joined, so a payload split across messages is seen.

    Points of messages that are not neighbours are not added up: a long chat would reach the threshold by chance."""
    rules = _rules()
    texts = [t for t in texts if t]
    if len(texts) < MANY:
        views = [canonical(t) for t in texts]
        points = [_one(v, rules) for v in views]
        folded = [v.text for v in views]
    else:
        points = _one_by_one(texts, rules)
        if not any(points) and not _joined_match(texts, rules):
            return Finding(0, ())
        folded = [fold(t) for t in texts]
    if len(points) > 1:
        points = _across(folded, points, rules)
        pairs = []
        for a, b in pairwise(points):
            both = dict(a)
            _merge(both, b)
            pairs.append(both)
        points = pairs
    best = max(points, key=lambda p: sum(p.values()), default={})
    return Finding(sum(best.values()), tuple(sorted(best)))
