"""Blocklist matcher bindings in epigram._core (rules: decision R4). The
public wrapper (epigram.guard.blocklist.load_blocklist) has its own tests; this checks the binding it builds on. Phrases are
invented words."""

from __future__ import annotations

import random

import pytest
from epigram import _core
from epigram.errors import CoreError


def test_scan_offsets_are_code_points() -> None:
    bl = _core.Blocklist(["Zorbex", "kwazi  mart", "caf\u00e9 rouge"])
    text = "\U0001f642 ZORBEX, at Kwazi\t\nMart; CAF\u00e9 ROUGE zorbexes"
    hits = bl.scan(text)
    assert [(text[s:e], p) for s, e, p in hits] == [("ZORBEX", 0), ("Kwazi\t\nMart", 1), ("CAF\u00e9 ROUGE", 2)]
    assert bl.max_phrase_bytes == 11
    assert _core.Blocklist([]).scan("anything") == []


def test_stream_equals_scan_and_lookahead() -> None:
    bl = _core.Blocklist(["zorbex", "kwazi mart"])
    text = "caf\u00e9 \U0001f642 kwazi   mart, Zorbex! no zorbexy " * 20
    want = bl.scan(text)
    rng = random.Random(6)
    for _ in range(300):
        s = _core.BlocklistStream(bl)
        got, pos = [], 0
        while pos < len(text):
            n = rng.randint(1, 12)
            held_from = pos - s.lookahead
            hits = s.feed(text[pos : pos + n])
            assert all(h[0] >= held_from for h in hits)
            got += hits
            pos += n
        got += s.finish()
        assert sorted(got) == sorted(want)


def test_limits_raise_core_error() -> None:
    for phrases in ([""], ["   "], ["q" * 257], ["w"] * 10_001):
        with pytest.raises(CoreError) as exc:
            _core.Blocklist(phrases)
        assert exc.value.code == "Invalid"
    with pytest.raises(TypeError):
        _core.Blocklist([b"bytes"])
    s = _core.BlocklistStream(_core.Blocklist(["zorbex"]))
    assert s.finish() == []
    with pytest.raises(CoreError):
        s.feed("x")


def test_unicode_whitespace_and_zero_width() -> None:
    bl = _core.Blocklist(["kwazi mart", "zorbex"])
    text = "a kwazi\u00a0\u200bmart, zor\u200bbex\u3000zor\u2060bexy \ufeffZORBEX"
    assert [(text[s:e], p) for s, e, p in bl.scan(text)] == [
        ("kwazi\u00a0\u200bmart", 0),
        ("zor\u200bbex", 1),
        ("ZORBEX", 1),
    ]
    for cut in range(len(text) + 1):  # a str chunk never cuts a code point, but each split still equals scan()
        s = _core.BlocklistStream(bl)
        assert s.feed(text[:cut]) + s.feed(text[cut:]) + s.finish() == bl.scan(text)


def test_stream_hold_cap() -> None:
    bl = _core.Blocklist(["zorbex kwazi"])
    free = _core.BlocklistStream(bl)
    capped = _core.BlocklistStream(bl, 64)
    for s in (free, capped):
        assert s.feed("zorbex") == []
        for _ in range(200):
            assert s.feed("     ") == []
            assert s is free or s.lookahead <= 64
    assert free.lookahead == 1006
    assert capped.lookahead == 64
    # Matching goes on past the cap: the hit is still reported. Its start lies in text already released, so the
    # capped stream reports the first code point it still holds.
    assert free.feed("kwazi.") == [(0, 1011, 0)]
    assert capped.feed("kwazi.") == [(1011 - 69, 1011, 0)]


@pytest.mark.parametrize("kinds", [(), ("email",)])
def test_output_guard_blocklist_hold_is_capped(kinds: tuple[str, ...]) -> None:
    from epigram.conventions.guards import OnFail, OutputGuards
    from epigram.errors import GuardBlocked
    from epigram.guard.blocklist import Blocklist
    from epigram.runtime.guards import OutputStream

    g = OutputGuards(pii="mask", detectors=kinds, blocklist=Blocklist(["zorbex kwazi"]), schema=None,  # type: ignore[arg-type]
                     on_fail=OnFail("block"), custom=())
    os_ = OutputStream(g, kinds, 64)  # type: ignore[arg-type]
    sent = os_.feed("ok zorbex")
    for _ in range(400):
        sent += os_.feed("     ")
    # The partial match plus 2,000 spaces is not held back whole: at most the cap stays held.
    assert os_.held_max <= 64 + (64 if kinds else 0)
    assert sent.startswith("ok zorbex") and len(sent) >= 2009 - 64 - (64 if kinds else 0)
    # Matching goes on: the phrase completed after the cap still blocks the stream.
    with pytest.raises(GuardBlocked):
        os_.feed("kwazi!")
    assert os_.blocked == "blocklist"
