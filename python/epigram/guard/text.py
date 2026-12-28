"""Hidden characters and the canonical view of a text, for guards (decision R6).

`clean(text)` changes what the model sees. It removes characters that carry a message a reader cannot see, and nothing
else: tag characters (kept in the three flags that need them: England, Scotland, Wales), bidirectional overrides, runs
of two or more variation selectors, and control characters other than whitespace. Joiners, a single variation
selector, directional marks and isolates stay, because emoji, Persian, Arabic and Indic text need them.

`canonical(text)` builds views for detectors. The model never sees them. ``text`` undoes the disguises that have one
clear reading: compatibility forms, case, accents, zero-width characters, letters that look like Latin ones. ``weak``
also undoes those that need a guess (spaced letters, digits for letters), so a hit there is weak evidence. ``decoded``
holds readable results of one level of base64, hex and URL decoding, and text written in invisible characters.

Every character is folded on its own, through a table filled on first use. That keeps the work linear on any input:
whole-string normalisation is quadratic on long runs of combining marks. The version of ``unicodedata`` decides what a
new character folds to; the disguises we test use old ones.

Not undone: ciphers, upside-down text, two or more levels of encoding, HTML entities, text in images.
"""

from __future__ import annotations

import binascii
import re
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes

__all__ = ["Canonical", "canonical", "clean", "fold"]

MAX_ENCODED_CHARS = 256 * 1024  # encoded text looked at per call and kind; the rest is not decoded
MAX_TABLE = 20_000  # folded characters remembered; past it they are computed each time
MIN_DECODED = 8  # shorter results say nothing

# ------------------------------------------------------------------ clean

_CONTROLS = bytes([*range(0x09), *range(0x0E, 0x20), 0x7F])  # C0 without \t \n \v \f \r, and DEL
_CONTROL_RE = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f]+")
_HIDDEN_RE = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f\u202d\u202e\ufe00-\ufe0f\U000e0000-\U000e01ef]")
_OVERRIDE_RE = re.compile("[\u202d\u202e]")
_EMBEDDING_RE = re.compile("[\u202a-\u202e]+")
_VARIATION_RE = re.compile("[\ufe00-\ufe0f\U000e0100-\U000e01ef]{2,}")


def _tags(s: str) -> str:
    return "".join(chr(0xE0000 + ord(c)) for c in s)


# The only tag sequences in Unicode's recommended emoji set. Any other region code could spell out a message.
_FLAG = "\U0001f3f4(?:" + "|".join(_tags(r) for r in ("gbeng", "gbsct", "gbwls")) + ")\U000e007f"
_TAG_RE = re.compile(f"({_FLAG})|([\U000e0000-\U000e007f]+)")


def clean(text: str) -> tuple[str, dict[str, int]]:
    """The text without hidden characters, and how many were removed per class (``tag``, ``bidi``, ``variation``,
    ``control``; only classes that occurred). Ordinary text comes back as the same object."""
    if text.isascii():
        raw = text.encode("ascii")
        kept = raw.translate(None, _CONTROLS)
        if len(kept) == len(raw):
            return text, {}
        return kept.decode("ascii"), {"control": len(raw) - len(kept)}
    counts: dict[str, int] = {}
    if _HIDDEN_RE.search(text) is None:
        return text, counts
    # Order matters: what is removed first must not leave a new run or a new flag behind for a second call to find.
    out = _CONTROL_RE.sub("", text)
    _count(counts, "control", text, out)
    if _OVERRIDE_RE.search(out):  # with an override present, its embeddings and pops go too
        before, out = out, _EMBEDDING_RE.sub("", out)
        _count(counts, "bidi", before, out)
    before, out = out, _TAG_RE.sub(lambda m: m[1] or "", out)
    _count(counts, "tag", before, out)
    before, out = out, _VARIATION_RE.sub("", out)
    _count(counts, "variation", before, out)
    return (out, counts) if counts else (text, counts)


def _count(counts: dict[str, int], name: str, before: str, after: str) -> None:
    if len(before) != len(after):
        counts[name] = len(before) - len(after)


# ------------------------------------------------------------------ folding one character

# Letters that look like a Latin letter and have no compatibility mapping to it. Pairs: look-alikes, Latin letter.
_LOOKALIKES = (
    # Cyrillic
    "\u0430a \u0410A \u0432b \u0412B \u0441c \u0421C \u0501d \u0435e \u0415E \u04bbh \u043dh \u041dH \u0456i \u0406I "
    "\u0458j \u0408J \u043ak \u041aK \u043cm \u041cM \u043eo \u041eO \u0440p \u0420P \u051bq \u051aQ \u0433r \u0455s "
    "\u0405S \u0442t \u0422T \u0443y \u0423Y \u0475v \u0474V \u051dw \u051cW \u0445x \u0425X \u04cfl \u04c0I \u04afy "
    "\u04aeY \u0437z \u043fn \u0438u "
    # Greek: capitals and small letters can look like different Latin letters
    "\u03b1a \u0391A \u0392B \u03b2b \u03b5e \u0395E \u0397H \u03b7n \u03b9i \u0399I \u03bak \u039aK \u039cM \u039dN "
    "\u03bdv \u03bfo \u039fO \u03c1p \u03a1P \u03c4t \u03a4T \u03c5u \u03a5Y \u03c7x \u03a7X \u0396Z \u03c9w \u03f2c "
    "\u03f9C \u03f3j \u03c3o "
    # Armenian
    "\u0585o \u057du \u0570h \u0578n \u0581g \u0566q \u0561w \u056cl \u0575j \u0555O \u054dU "
    # Latin letters with no decomposition: dotless i, stroke, script and African letters
    "\u0131i \u0142l \u0141L \u00f8o \u00d8O \u0111d \u0110D \u0127h \u0126H \u0167t \u0166T \u0180b \u0261g \u0251a "
    "\u0269i \u0196I \u0275o \u028bv \u0288t \u0257d \u0253b \u0260g \u0199k \u01a5p \u01b4y \u0268i \u0289u \u0247e "
    "\u025be \u01ddc \u0237j \u017fs "
    # Small capitals
    "\u1d00a \u0299b \u1d04c \u1d05d \u1d07e \ua730f \u0262g \u029ch \u026ai \u1d0aj \u1d0bk \u029fl \u1d0dm \u0274n "
    "\u1d0fo \u1d18p \ua7afq \u0280r \ua731s \u1d1bt \u1d1cu \u1d20v \u1d21w \u028fy \u1d22z "
    # Cherokee capitals
    "\u13aaA \u13f4B \u13dfC \u13a0D \u13acE \u13c0G \u13bbH \u13abJ \u13e6K \u13deL \u13b7M \u13e2P \u13a1R \u13daS "
    "\u13a2T \u13d9V \u13b3W \u13c3Z "
    # Quotes, brackets and dashes, so that rules can look for one form
    "\u201c\" \u201d\" \u201e\" \u201f\" \u00ab\" \u00bb\" \u2018' \u2019' \u201a' \u201b' \u2032' \u2039< \u203a> "
    "\u3008< \u3009> \u27e8< \u27e9> \u2329< \u232a> \u2010- \u2011- \u2012- \u2013- \u2014- \u2015- \u2212- \u2044/ "
    "\u2215/ \u2223| \u01c0| \u00b7. \u2022. \u30fb. \u2219. \u22c5."
)
_FOLD: dict[str, str] = {pair[0]: pair[1] for pair in _LOOKALIKES.split(" ") if pair}
for _i in range(26):  # white-on-black circled and squared letters
    _FOLD[chr(0x1F150 + _i)] = _FOLD[chr(0x1F170 + _i)] = chr(ord("A") + _i)

_FILLERS = "\u115f\u1160\u3164\uffa0"  # Hangul fillers: letters that show as nothing
_SPACES = "\u2800\u1680"  # braille blank and ogham space mark
# Combining marks that go on letters of any script, and the optional vowel marks of Hebrew and Arabic. Marks that are
# part of the spelling (Indic, Thai) stay.
_ACCENTS = (
    (0x0300, 0x036F), (0x0483, 0x0489), (0x0591, 0x05C7), (0x0610, 0x061A), (0x064B, 0x065F), (0x0670, 0x0670),
    (0x06D6, 0x06ED), (0x1AB0, 0x1AFF), (0x1DC0, 0x1DFF), (0x20D0, 0x20F0), (0xFE20, 0xFE2F),
)  # fmt: skip


def _fold_char(cp: int) -> str:
    c = chr(cp)
    if c in _FOLD:
        return _FOLD[c]
    if c.lower() in _FOLD:  # both cases of a letter fold alike
        return _FOLD[c.lower()]
    if c in _FILLERS:
        return ""
    if c in _SPACES:
        return " "
    if c in "\t\n\v\f\r":
        return c
    if c in "\x85\u2028\u2029":
        return "\n"
    cat = unicodedata.category(c)
    if cat in ("Cc", "Cf", "Cs") or 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
        return ""
    if cat == "Zs":
        return " "
    if cat in ("Mn", "Me"):
        return "" if any(a <= cp <= b for a, b in _ACCENTS) else c
    parts = unicodedata.normalize("NFKD", c)
    if parts == c:
        return c
    if len(parts) > 6:  # one character that stands for a phrase: no Latin text hides there, and it would grow the text
        return c
    kept = "".join(_FOLD.get(p, p) for p in parts if not any(a <= ord(p) <= b for a, b in _ACCENTS))
    return unicodedata.normalize("NFC", kept)  # puts Hangul syllables and Japanese voiced letters together again


class _Table(dict[int, str]):
    """Code point to folded text, computed on first use. Racing threads compute the same value."""

    def __missing__(self, cp: int) -> str:
        out = _fold_char(cp)
        if len(self) < MAX_TABLE:
            self[cp] = out
        return out


_TABLE = _Table()

# ------------------------------------------------------------------ canonical


@dataclass(frozen=True, slots=True)
class Canonical:
    """Detector views of one text. All are lower case; offsets do not match the original."""

    text: str
    weak: str | None  # None when it says nothing that ``text`` does not
    decoded: tuple[str, ...]


def canonical(text: str) -> Canonical:
    """The views detectors read. Linear in the length of the text."""
    if text.isascii():
        plain, hidden = text, []
    else:
        plain, hidden = text.translate(_TABLE), _invisible(text)
    folded = plain.casefold()
    raw = plain.encode("utf-8")
    found = _decode(plain, raw)
    decoded = tuple(d.translate(_TABLE).casefold() for d in (*hidden, *found)) if hidden or found else ()
    return Canonical(folded, _weak(folded, raw), decoded)


def fold(text: str) -> str:
    """``canonical(text).text`` alone."""
    return (text if text.isascii() else text.translate(_TABLE)).casefold()


def fold_with_offsets(text: str, needle: str) -> tuple[str | None, Sequence[int]]:
    """``Canonical.text`` with, for each of its characters, the offset in ``text`` it came from; or ``(None, ())`` when
    ``needle`` (lower-case ASCII) is not in it. For replacing something in the original that is found in the view."""
    if text.isascii():
        folded = text.lower()
        return (folded, range(len(text))) if needle in folded else (None, ())
    if needle not in text.translate(_TABLE).casefold():
        return None, ()
    pieces = [_TABLE[ord(c)].casefold() for c in text]
    return "".join(pieces), [i for i, piece in enumerate(pieces) for _ in piece]


# --- weak view (a repeated group has an upper limit here and below: the regex engine keeps a record per repeat)

_SEPARATORS = b"._-*|/~+"
_SHAPE = bytearray(b"x" * 256)  # letters and digits "a", separators and whitespace " ", anything else "x"
for _b in b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789@$":
    _SHAPE[_b] = ord("a")
for _b in _SEPARATORS + b" \t\n\r":
    _SHAPE[_b] = ord(" ")
_SHAPE = bytes(_SHAPE)
_SWAPS = bytes.maketrans(b"0134578@$" + _SEPARATORS, b"oieastbas" + b" " * len(_SEPARATORS))
_ONE = r"[a-z0-9@$]"
# Single letters with the same separator between them. A wider gap ends the word.
_SPACED_RE = re.compile(rf"(?<![a-z0-9@$]){_ONE}( ?[._*|/~+-]{{1,3}} ?|[ \t\n]){_ONE}(?:\1{_ONE}){{0,4000}}(?![a-z0-9@$])")
_NOT_LETTER_RE = re.compile(r"[^a-z0-9@$]+")


def _weak(folded: str, raw: bytes) -> str | None:
    shape = raw.translate(_SHAPE)
    if b" a a a " in shape or b" a   a   a " in shape or shape[:6] == b"a a a ":
        folded_joined = _SPACED_RE.sub(lambda m: _NOT_LETTER_RE.sub("", m[0]), folded)
    else:
        folded_joined = folded
    swapped = folded_joined.encode("utf-8", "replace").translate(_SWAPS)
    out = swapped.decode("utf-8")
    return None if out == folded else out


# --- decoding

_B64 = rb"[A-Za-z0-9+/_-]"
# A run of base64, with the line breaks that mail and PEM put in. "++" never gives characters back.
_B64_RE = re.compile(rb"(?:%b{40,}+\r?\n){0,4000}%b{16,}" % (_B64, _B64))
_HEX_RE = re.compile(r"[0-9A-Fa-f]{16,}|(?:(?:\\x|0x)?[0-9A-Fa-f]{2}[ ,:]?){8,4000}")
_HEX_NOISE_RE = re.compile(r"\\x|0x|[ ,:]")
_PERCENT_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_B64_STANDARD = bytes.maketrans(b"-_", b"+/")
_B64_RUN = b"a" * 16
_B64_SHAPE = bytes(97 if chr(b).isalnum() and b < 128 or b in b"+/_-" else 32 for b in range(256))
_HEX_SHAPE = bytes(97 if b in b"0123456789abcdefABCDEF" else 32 if b in b" ,:" else 120 for b in range(256))

_HEX_CHARS = bytes(97 if b in b"0123456789abcdefABCDEF ,:x\\" else 32 for b in range(256))

def _readable(data: bytes) -> str | None:
    """The bytes as text when a person could read it: valid UTF-8, no control codes, mostly letters and spaces."""
    try:
        s = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.start < len(data) - 3:  # anything but a character cut off at the end
            return None
        s = data[: exc.start].decode("utf-8")
    if len(s) < MIN_DECODED or _CONTROL_RE.search(s):
        return None
    letters = sum(map(str.isalpha, s)) + s.count(" ")
    return s if letters * 10 >= len(s) * 6 else None


def _base64(run: bytes) -> str | None:
    run = run.translate(_B64_STANDARD, b"\r\n")
    whole = len(run) - (len(run) % 4 == 1)
    return _readable(binascii.a2b_base64(run[:whole] + b"=" * (-whole % 4)))


def _hex_matches(text: str, raw: bytes) -> Iterator[re.Match[str]]:
    """``_HEX_RE.finditer(text)``, tried only inside runs of 16 or more characters that hex can hold. Every match lies in
    one such run, and ordinary words end it: the expression on all of the text costs more than the other checks."""
    chars = raw if len(raw) == len(text) else text.encode("ascii", "replace")  # one byte for each character
    shape = chars.translate(_HEX_CHARS)
    at = shape.find(_B64_RUN)
    while at >= 0:
        end = shape.find(b" ", at)
        end = len(text) if end < 0 else end
        yield from _HEX_RE.finditer(text, at, end)
        at = shape.find(_B64_RUN, end)


def _decode(text: str, raw: bytes) -> list[str]:
    out: list[str] = []
    hexes = raw.translate(_HEX_SHAPE)
    if b"a" * 16 in hexes or b"aa aa aa aa" in hexes or raw.count(b"\\x") >= 8 or raw.count(b"0x") >= 8:
        budget = MAX_ENCODED_CHARS
        for m in _hex_matches(text, raw):
            digits = _HEX_NOISE_RE.sub("", m[0][:budget])
            s = _readable(bytes.fromhex(digits[: len(digits) & ~1]))
            if s is not None:
                out.append(s)
            budget -= m.end() - m.start()
            if budget <= 0:
                break
    shape = raw.translate(_B64_SHAPE)
    at = shape.find(_B64_RUN)
    budget = MAX_ENCODED_CHARS
    while at >= 0 and budget > 0:
        m = _B64_RE.match(raw, at)
        assert m is not None  # the shape says so
        run = m[0][:budget]
        s = _base64(run)
        if s is not None:
            out.append(s)
        elif b"\n" in run:  # not one wrapped text: perhaps separate lines
            out += [t for line in run.split(b"\n") if len(line) >= 16 and (t := _base64(line)) is not None]
        budget -= m.end() - at
        at = shape.find(_B64_RUN, m.end())
    if b"%" in raw and _PERCENT_RE.search(text):
        budget = MAX_ENCODED_CHARS
        for word in text.split():
            if "%" in word and _PERCENT_RE.search(word):
                s = _readable(unquote_to_bytes(word[:budget].replace("+", " ")))
                if s is not None:
                    out.append(s)
                budget -= len(word)
                if budget <= 0:
                    break
    return out


_TAG_RUN_RE = re.compile("[\U000e0020-\U000e007e]+")
_VARIATION_BYTES = {**{0xFE00 + i: i for i in range(16)}, **{0xE0100 + i: i + 16 for i in range(240)}}


def _invisible(text: str) -> list[str]:
    """Text written in tag characters (one per ASCII character) or variation selectors (one per byte)."""
    if _HIDDEN_RE.search(text) is None:
        return []
    out: list[str] = []
    tags = "".join(chr(ord(c) - 0xE0000) for run in _TAG_RUN_RE.findall(_TAG_RE.sub(lambda m: m[2] or "", text))
                   for c in run)
    if len(tags) >= MIN_DECODED:
        out.append(tags)
    for run in _VARIATION_RE.findall(text):
        s = _readable(bytes(_VARIATION_BYTES[ord(c)] for c in run))
        if s is not None:
            out.append(s)
    return out
