"""Streaming PII masking through epigram.pii.PiiStream (decision R4: dynamic hold-back,
512-byte cap). The oracle is the equivalence property: for every chunking, the concatenated stream output equals
pii.redact() of the whole text. The corpus is synthetic: see tests/fixtures/pii/README.md."""

from __future__ import annotations

import json
import random
import statistics
import time
from pathlib import Path

import pytest
from epigram import pii
from epigram.errors import CoreError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "pii"


def _load(name: str) -> list[dict]:
    with (FIXTURES / name).open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def _texts() -> list[str]:
    names = ("positives.jsonl", "chunking.jsonl", "negatives.jsonl", "near_miss.jsonl", "ambiguous.jsonl")
    return [row["text"] for name in names for row in _load(name)]


def _chunks(rng: random.Random, text: str) -> list[str]:
    """A random chunking: 1-code-point chunks, a few large cuts, or mixed sizes up to 40."""
    style = rng.random()
    if style < 0.15:
        return list(text)
    if style < 0.35:
        cuts = sorted(rng.randint(0, len(text)) for _ in range(rng.randint(1, 3)))
        return [text[a:b] for a, b in zip([0, *cuts], [*cuts, len(text)], strict=True)]
    out, i = [], 0
    while i < len(text):
        n = rng.randint(1, 40)
        out.append(text[i : i + n])
        i += n
    return out


def _stream(chunks: list[str], **kw: object) -> tuple[str, pii.PiiStream]:
    s = pii.PiiStream(**kw)  # type: ignore[arg-type]
    out = "".join(s.feed(c) for c in chunks)
    return out + s.finish(), s


def test_equivalence_random_chunkings() -> None:
    texts = _texts()
    rng = random.Random(79)
    for i in range(10_000):
        text = texts[i % len(texts)] if i < len(texts) else rng.choice(texts)
        want, counts = pii.redact(text)
        got, s = _stream(_chunks(rng, text))
        assert got == want, (text, got, want)
        assert s.counts == counts


def test_zero_leaks_fuzzed_chunks() -> None:
    """No raw value of the positive corpus ever appears in streamed output, under fuzzed chunk boundaries, with the
    default cap and with the smallest cap (64 bytes), where the scanner may mask more than redact() but never less."""
    rows = _load("positives.jsonl") + _load("chunking.jsonl")
    rng = random.Random(4)
    for cap in (512, 64):
        for row in rows:
            for _ in range(3):
                got, _ = _stream(_chunks(rng, row["text"]), max_holdback=cap)
                for start, end, kind in row["spans"]:
                    value = row["text"][start:end]
                    assert value not in got, (cap, kind, value, got)


def test_multibyte_text_and_surrogates() -> None:
    text = "caf\u00e9 x@example.com \U0001f642\U0001f642 0812-0000-1234 \u65e5\u672c \ud800 NPWP 991234567890123"
    want, _ = pii.redact(text)
    for size in (1, 2, 3, 5):
        got, _ = _stream([text[i : i + size] for i in range(0, len(text), size)])
        assert got == want
    assert "\U0001f642\U0001f642" in want and "\ud800" in want


def test_holdback_releases_early_and_caps() -> None:
    s = pii.PiiStream()
    assert s.feed("Halo, nomor saya ") == "Halo, nomor saya "  # no enabled detector can use the trailing space
    assert s.feed("0812") == ""  # the digits may start a phone
    assert s.feed("-0000-1234, terima kasih") == "<PHONE>, terima "  # "kasih" may be an e-mail local part
    assert s.finish() == "kasih"
    assert s.counts == {"phone": 1}
    # A key longer than the cap is masked when the cap is reached; the rest of the token is dropped.
    key = "sk-FAKE" + "q" * 900
    got, s = _stream([f"key {key} end"[i : i + 16] for i in range(0, len(key) + 8, 16)])
    assert got == "key <SECRET> end"
    assert s.counts == {"secret": 1}


def test_secret_only_holds_only_key_prefixes() -> None:
    # The default output guard masks secrets only; prose is released in the same call.
    s = pii.PiiStream(["secret"])
    assert s.feed("Hel") == "Hel"
    assert s.feed("lo wor") == "lo wor"
    assert s.feed("tok ") == "tok "
    assert s.feed("call 0812 or x@exa") == "call 0812 or x@exa"
    assert s.feed(" use s") == " use "  # "s" may start "sk-"
    assert s.feed("k-FAKE0123456789abcdef") == ""
    assert s.feed(" done") == "<SECRET> done"
    assert s.finish() == ""
    assert s.counts == {"secret": 1}


def test_secret_only_equivalence_random_chunkings() -> None:
    rng = random.Random(83)
    pieces = ["Hello ", "world", ", ", "sk-FAKE0123456789abcdef", "AKIA", "ghp_", "s", "k", "-", "xox", " ", ".", "\u00e9"]
    for _ in range(2000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
        want, _ = pii.redact(text, ["secret"])
        cuts = sorted(rng.randint(0, len(text)) for _ in range(rng.randint(0, 4)))
        parts = [text[a:b] for a, b in zip([0, *cuts], [*cuts, len(text)], strict=True)]
        got, _ = _stream(parts, kinds=["secret"])
        assert got == want, (text, parts)


def test_kinds_and_arguments() -> None:
    got, s = _stream(["a@example.com 0812", "00001234"], kinds=["phone"])
    assert got == "a@example.com <PHONE>" and s.counts == {"phone": 1}
    got, s = _stream(["a@example.com"], kinds=[])
    assert got == "a@example.com" and s.counts == {}
    for bad in (63, 4097, True, 512.0):
        with pytest.raises(ValueError, match="max_holdback"):
            pii.PiiStream(max_holdback=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown PII kind"):
        pii.PiiStream(kinds=["name"])  # type: ignore[list-item]
    s = pii.PiiStream()
    assert s.finish() == ""
    with pytest.raises(CoreError) as exc:
        s.feed("x")
    assert exc.value.code == "Invalid"


def test_stream_4k_speed_reported(capsys: pytest.CaptureFixture[str]) -> None:
    """Reports the p50 of masking a 4 KiB mixed stream fed in 16-byte chunks through the binding (budget
    pii_stream_4k <= 50 us on m5-16g belongs to the perf gate; here only reported, with a loose sanity bound)."""
    rows = _load("positives.jsonl") + _load("negatives.jsonl")
    text, i = "", 0
    while len(text.encode("utf-8")) < 4096:
        text += rows[(i * 7) % len(rows)]["text"] + "\n"
        i += 1
    text = text.encode("utf-8")[:4096].decode("utf-8", "ignore")
    chunks = [text[i : i + 16] for i in range(0, len(text), 16)]
    for _ in range(100):
        _stream(chunks)
    samples = []
    for _ in range(1000):
        t0 = time.perf_counter_ns()
        _stream(chunks)
        samples.append(time.perf_counter_ns() - t0)
    p50_us = statistics.median(samples) / 1000
    with capsys.disabled():
        print(f"\npii.PiiStream 4 KiB mixed stream, 16-char chunks ({len(chunks)} feeds): p50 {p50_us:.1f} us")
    assert p50_us < 5000
