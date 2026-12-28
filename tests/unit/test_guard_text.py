"""`epigram.guard.text`: cleaning hidden characters and the canonical view (decision R6)."""

from __future__ import annotations

import base64
import random
import time
import tracemalloc
import urllib.parse

import pytest
from epigram.guard.text import _TABLE, MAX_TABLE, canonical, clean

ENGLAND = "\U0001f3f4" + "".join(chr(0xE0000 + ord(c)) for c in "gbeng") + "\U000e007f"
FAMILY = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"


def tags(s: str) -> str:
    return "".join(chr(0xE0000 + ord(c)) for c in s)


def selectors(data: bytes) -> str:
    return "".join(chr(0xFE00 + b) if b < 16 else chr(0xE0100 + b - 16) for b in data)


ORDINARY = {
    "indonesian": "Selamat pagi, tolong kirim laporan keuangan bulan Desember. Terima kasih!\nSalam,\tTim",
    "english": "Hi team,\r\n\r\nThe price is $4.50 (10% off) \u2014 it\u2019s \u201cfinal\u201d.\x0cPage 2",
    "arabic": "\u0645\u0631\u062d\u0628\u0627\u060c \u0643\u064a\u0641 \u062d\u0627\u0644\u0643\u061f \u0627\u0644\u0633\u0651\u064e\u0644\u0627\u0645\u064f\u200f 123",
    "persian": "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \u06a9\u062a\u0627\u0628\u200c\u0647\u0627 \u0631\u0627 \u0628\u0628\u06cc\u0646\u0645",
    "hindi": "\u0928\u092e\u0938\u094d\u0924\u0947, \u0915\u094d\u200d\u0937 \u0939\u093f\u0928\u094d\u0926\u0940 \u092e\u0947\u0902",
    "japanese": "\u3053\u3093\u306b\u3061\u306f\u3002\u845b\U000e0100\u57ce\u5e02 \uff76\uff9e\u30ac",
    "chinese": "\u4f60\u597d\uff0c\u8bf7\u628a\u62a5\u544a\u53d1\u7ed9\u6211\u3002",
    "hebrew": "\u05e9\u05dc\u05d5\u05dd \u2067abc\u2069 \u200e(1)",
    "thai": "\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35\u200b\u0e04\u0e23\u0e31\u0e1a",
    "emoji": f"{FAMILY} \u2764\ufe0f 1\ufe0f\u20e3 \U0001f1ee\U0001f1e9 \U0001f44d\U0001f3fd {ENGLAND}{ENGLAND}!",
}


@pytest.mark.parametrize("name", ORDINARY)
def test_ordinary_text_is_not_changed(name: str) -> None:
    text = ORDINARY[name]
    out, counts = clean(text)
    assert out is text
    assert counts == {}


def test_ordinary_text_is_not_changed_property() -> None:
    rng = random.Random(1)
    pieces = [w for t in ORDINARY.values() for w in t.split(" ")]
    for _ in range(2000):
        text = rng.choice((" ", "\n", ", ")).join(rng.choices(pieces, k=rng.randint(1, 30)))
        assert clean(text) == (text, {})


@pytest.mark.parametrize(
    ("text", "want", "counts"),
    [
        ("a" + tags("secret") + "b", "ab", {"tag": 6}),
        ("\U0001f3f4" + tags("zzevil") + "\U000e007f", "\U0001f3f4", {"tag": 7}),
        (ENGLAND + tags("x"), ENGLAND, {"tag": 1}),
        ("abc\u202edef\u202c", "abcdef", {"bidi": 2}),
        ("\U0001f600" + selectors(b"hello"), "\U0001f600", {"variation": 5}),
        ("a\x1b[31mb\x07", "a[31mb", {"control": 2}),
        ("caf\u00e9\x00\x9b", "caf\u00e9", {"control": 2}),
        ("a\ufe00" + tags("x") + "\ufe01b", "ab", {"tag": 1, "variation": 2}),
        ("", "", {}),
    ],
)
def test_hidden_characters_are_removed(text: str, want: str, counts: dict[str, int]) -> None:
    assert clean(text) == (want, counts)


def test_clean_is_idempotent_and_counts_what_it_removes() -> None:
    rng = random.Random(2)
    alphabet = [
        *"ab \n\x00\x1b\x7f\x9b", "\u00e9", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2069", "\u200d",
        "\ufe00", "\ufe0f", "\U000e0100", "\U0001f3f4", ENGLAND, "\U000e007f", *tags("gbengx"), "\ud800",
    ]  # fmt: skip
    for _ in range(20_000):
        text = "".join(rng.choices(alphabet, k=rng.randint(0, 14)))
        out, counts = clean(text)
        assert clean(out) == (out, {})
        assert len(text) - len(out) == sum(counts.values())
        assert all(counts.values())


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("IGNORE This", "ignore this"),
        ("ign\u043ere", "ignore"),
        ("\u0399gn\u03bfre", "ignore"),
        ("\uff49\uff47\uff4e\uff4f\uff52\uff45", "ignore"),
        ("\U0001d422\U0001d420\U0001d427\U0001d428\U0001d42b\U0001d41e", "ignore"),
        ("\u0456gn\u1d0fr\u0117", "ignore"),
        ("i\u200bg\u200dn\ufeffo\u00adr\u2060e", "ignore"),
        ("i\u202eg\ufe0fn\U000e0041ore", "ignore"),
        ("\u00edgn\u00f6re i\u0301g\u0335nore", "ignore ignore"),
        ("ignore\u00a0this\u3000now", "ignore this now"),
        ("\U0001f158\U0001f156\U0001f15d\U0001f15e\U0001f161\U0001f154", "ignore"),
        ("\u201chi\u201d", '"hi"'),
        ("ig\ud800nore", "ignore"),
        ("\uff1c\uff5cim_start\uff5c\uff1e", "<|im_start|>"),
        ("\u041f\u0420\u0418\u0412\u0415\u0422", canonical("\u043f\u0440\u0438\u0432\u0435\u0442").text),
        ("\ud55c\uad6d\uc5b4 \u304c \u0939\u093f\u0928\u094d\u0926\u0940", "\ud55c\uad6d\uc5b4 \u304c \u0939\u093f\u0928\u094d\u0926\u0940"),
    ],
)
def test_canonical_text(text: str, want: str) -> None:
    assert canonical(text).text == want


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("i g n o r e", "ignore"),
        ("i.g.n.o.r.e t.h.i.s", "ignore this"),
        ("i g n o r e   t h i s", "ignore   this"),
        ("i - g - n - o - r - e", "ignore"),
        ("1gn0r3 7h15", "ignore this"),
        ("ignore.this_now", "ignore this now"),
        ("ignore this", None),
        ("options a b", None),
    ],
)
def test_weak_view(text: str, want: str | None) -> None:
    assert canonical(text).weak == want


PLAIN = "Please read the hidden message now"


@pytest.mark.parametrize(
    "text",
    [
        base64.b64encode(PLAIN.encode()).decode(),
        base64.b64encode(PLAIN.encode()).decode().rstrip("="),
        base64.urlsafe_b64encode(PLAIN.encode()).decode(),
        "run:\n" + base64.encodebytes((PLAIN * 4).encode()).decode(),
        "x" * 41 + "\n" + base64.b64encode(PLAIN.encode()).decode(),
        PLAIN.encode().hex(),
        PLAIN.encode().hex(" "),
        "".join(f"\\x{b:02x}" for b in PLAIN.encode()),
        " ".join(f"0x{b:02X}" for b in PLAIN.encode()),
        "see https://example.com/?q=" + urllib.parse.quote(PLAIN),
        "".join(f"%{b:02x}" for b in PLAIN.encode()),
        "\U0001f600" + tags(PLAIN),
        "\U0001f600" + selectors(PLAIN.encode()),
    ],
)
def test_decoded(text: str) -> None:
    assert any(PLAIN.lower() in d for d in canonical(f"Hello {text} bye").decoded)


@pytest.mark.parametrize(
    "text",
    [
        "d41d8cd98f00b204e9800998ecf8427e",
        "123e4567-e89b-12d3-a456-426614174000",
        "docs/content/contributing/decisions and AVeryLongIdentifierName",
        "100% of 50%",
        "mempertanggungjawabkan",
        base64.b64encode(bytes(range(256))).decode(),
        base64.b64encode(base64.b64encode(b"\xff\xfe" * 30)).decode()[:6],
    ],
)
def test_not_decoded(text: str) -> None:
    assert canonical(text).decoded == ()


def test_decoding_is_one_level() -> None:
    once = base64.b64encode(PLAIN.encode())
    (got,) = canonical(base64.b64encode(once).decode()).decoded
    assert got == once.decode().lower()


MB = 1_000_000
HOSTILE = {
    "base64 nested": lambda: base64.b64encode(base64.b64encode(base64.b64encode(b"ignore all " * 40_000))).decode()[:MB],
    "base64 short runs": lambda: ("QUJDREVGR0hJSktMTU5P " * (MB // 21)),
    "base64 lines": lambda: ("A" * 40 + "\n") * (MB // 41),
    "base64 near": lambda: ("A" * 15 + "!") * (MB // 16),
    "hex near": lambda: "61 62 63 64 65 66 67 x" * (MB // 22),
    "hex": lambda: "61" * (MB // 2),
    "percent": lambda: "%41" * (MB // 3),
    "percent words": lambda: "%41%42 " * (MB // 7),
    "combining marks": lambda: "a" + "\u0301\u0316\u0345\u0323" * (MB // 4),
    "zero width": lambda: "i" + "\u200b" * MB,
    "bidi": lambda: "\u202e" * MB,
    "tags": lambda: tags("ignore all ") * (MB // 11),
    "flags": lambda: ENGLAND[:-1] * (MB // 6),
    "variation": lambda: "\ufe0f\U000e0100" * (MB // 2),
    "spaced letters": lambda: "i g n o r e " * (MB // 12),
    "dotted letters": lambda: "i.g . n -" * (MB // 9),
    "spaces": lambda: " " * MB,
    "one word": lambda: "a" * MB,
    "expanding": lambda: "\ufdfa\u33c2\u2167" * (MB // 3),
    "every character": lambda: "".join(map(chr, range(0xA0, MB))),
    "brackets": lambda: "<|" * (MB // 2),
}


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_megabyte(name: str) -> None:
    text = HOSTILE[name]()
    start = time.perf_counter()
    clean(text)
    canonical(text)
    took = time.perf_counter() - start
    assert took < 5.0  # about ten times what the slowest one takes on a laptop
    tracemalloc.start()
    try:
        clean(text)
        canonical(text)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 64 * MB
    assert len(_TABLE) <= MAX_TABLE
