"""PII scanner through epigram.pii (strict card and NPWP
rules, decision R4). The corpus is synthetic: see tests/fixtures/pii/README.md and make_corpus.py."""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

import pytest
from epigram import pii
from epigram.errors import CoreError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "pii"
KINDS = ("email", "phone", "card", "nik", "npwp", "iban", "secret")


def _load(name: str) -> list[dict]:
    with (FIXTURES / name).open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def _expected(row: dict) -> set[tuple[int, int, str]]:
    return {(s, e, k) for s, e, k in row["spans"]}


def _found(text: str) -> set[tuple[int, int, str]]:
    return {(s.start, s.end, s.kind) for s in pii.scan(text)}


def _score(rows: list[dict]) -> dict[str, dict[str, int]]:
    """Per kind: true positives, false positives, false negatives (exact offsets and kind)."""
    out = {k: {"tp": 0, "fp": 0, "fn": 0} for k in KINDS}
    for row in rows:
        exp, got = _expected(row), _found(row["text"])
        for _, _, k in exp & got:
            out[k]["tp"] += 1
        for _, _, k in got - exp:
            out[k]["fp"] += 1
        for _, _, k in exp - got:
            out[k]["fn"] += 1
    return out


def test_corpus_is_current() -> None:
    sys.path.insert(0, str(FIXTURES))
    try:
        import make_corpus  # type: ignore[import-not-found]
    finally:
        sys.path.remove(str(FIXTURES))
    assert make_corpus.main(["--check"]) == 0, "regenerate with .venv/bin/python tests/fixtures/pii/make_corpus.py"


def test_corpus_recall_100() -> None:
    rows = _load("positives.jsonl") + _load("chunking.jsonl")
    misses = []
    for row in rows:
        missing = _expected(row) - _found(row["text"])
        misses += [(row["text"][s:e], k, row["text"]) for s, e, k in missing]
    assert not misses, f"{len(misses)} missed spans, first: {misses[:3]}"


def test_negative_corpus_has_no_findings() -> None:
    hits = [(row["text"], sorted(_found(row["text"]))) for row in _load("negatives.jsonl") if _found(row["text"])]
    assert not hits, f"{len(hits)} false positives, first: {hits[:3]}"


def test_near_miss_ids_have_no_findings() -> None:
    """Strict rules (decision R4): Luhn-valid ids without a card network prefix and 15-digit ids without the
    NPWP keyword (or with it too far, inside a word, or after the number) are not personal data."""
    rows = _load("near_miss.jsonl")
    assert len(rows) == 300
    hits = [(row["text"], sorted(_found(row["text"]))) for row in rows if _found(row["text"])]
    assert not hits, f"{len(hits)} false positives, first: {hits[:3]}"


def test_strict_card_and_npwp_rules() -> None:
    visa = "4111111111111111"  # Luhn-valid test-style number
    assert [s.kind for s in pii.scan(f"card {visa}")] == ["card"]
    assert pii.scan("order 9111111111111110", kinds=["card"]) == []  # Luhn-valid, no network prefix
    assert [s.kind for s in pii.scan("NPWP: 991234567890123")] == ["npwp"]
    assert pii.scan("order 991234567890123") == []
    assert [s.kind for s in pii.scan("99.123.456.7-890.123")] == ["npwp"]


def test_precision_reported(capsys: pytest.CaptureFixture[str]) -> None:
    """Precision and recall per kind over positives + negatives (gated: recall only); ambiguous ids reported apart."""
    score = _score(_load("positives.jsonl") + _load("chunking.jsonl") + _load("negatives.jsonl")
                   + _load("near_miss.jsonl"))
    lines = ["kind     tp    fp   fn  precision  recall"]
    tot = {"tp": 0, "fp": 0, "fn": 0}
    for k in KINDS:
        s = score[k]
        for key in tot:
            tot[key] += s[key]
        p = s["tp"] / (s["tp"] + s["fp"]) if s["tp"] + s["fp"] else 1.0
        r = s["tp"] / (s["tp"] + s["fn"]) if s["tp"] + s["fn"] else 1.0
        lines.append(f"{k:7} {s['tp']:4} {s['fp']:5} {s['fn']:4}  {p:9.4f}  {r:6.4f}")
    precision = tot["tp"] / (tot["tp"] + tot["fp"])
    recall = tot["tp"] / (tot["tp"] + tot["fn"])
    lines.append(f"{'all':7} {tot['tp']:4} {tot['fp']:5} {tot['fn']:4}  {precision:9.4f}  {recall:6.4f}")

    amb = _load("ambiguous.jsonl")
    flagged: dict[str, int] = {}
    for row in amb:
        for _, _, k in _found(row["text"]):
            flagged[k] = flagged.get(k, 0) + 1
    n_flagged = sum(1 for row in amb if _found(row["text"]))
    lines.append(f"ambiguous random 13-19 digit ids flagged: {n_flagged}/{len(amb)} {dict(sorted(flagged.items()))}"
                 " (earlier, looser rules: 66/300)")
    with capsys.disabled():
        print("\n" + "\n".join(lines))
    assert 0.0 <= precision <= 1.0
    assert recall == 1.0


def test_offsets_are_code_points() -> None:
    value = "user@example.com"
    for prefix in ("", "caf\u00e9 ", "\u65e5\u672c ", "\U0001f642\U0001f642 ", "\ud800 "):  # last: a lone surrogate
        text = prefix + value + " \u00e9"
        spans = pii.scan(text)
        assert spans == [pii.PiiSpan(len(prefix), len(prefix) + len(value), "email")]
        assert text[spans[0].start : spans[0].end] == value
    out, counts = pii.redact("\ud800 " + value)
    assert out == "\ud800 <EMAIL>" and counts == {"email": 1}


def test_redact_counts() -> None:
    text = ("mail a@example.com and b@example.org, hp 0812-0000-1234, NIK 9901011501900001, "
            "NPWP 99.123.456.7-890.123, key sk-FAKEtestonly0123456789")
    out, counts = pii.redact(text)
    assert out == "mail <EMAIL> and <EMAIL>, hp <PHONE>, NIK <NIK>, NPWP <NPWP>, key <SECRET>"
    assert counts == {"email": 2, "phone": 1, "nik": 1, "npwp": 1, "secret": 1}
    out, counts = pii.redact(text, kinds=["email"])
    assert counts == {"email": 2} and "0812-0000-1234" in out
    assert pii.redact("nothing to see", kinds=[]) == ("nothing to see", {})
    assert pii.redact("") == ("", {})


def test_kinds_argument() -> None:
    text = "a@example.com 081200001234"
    assert [s.kind for s in pii.scan(text, kinds=["phone"])] == ["phone"]
    assert [s.kind for s in pii.scan(text, kinds="email")] == ["email"]
    assert pii.scan(text, kinds=()) == []
    with pytest.raises(ValueError, match="unknown PII kind 'name'"):
        pii.scan(text, kinds=["name"])  # type: ignore[list-item]


def test_input_limit() -> None:
    big = "a" * (16 * 1024 * 1024)
    assert pii.scan(big) == []
    with pytest.raises(CoreError) as exc:
        pii.scan(big + "a")
    assert exc.value.code == "Invalid"
    # The limit is on UTF-8 bytes, not code points.
    with pytest.raises(CoreError):
        pii.redact("\u00e9" * (8 * 1024 * 1024 + 1))


def test_redact_4k_speed_reported(capsys: pytest.CaptureFixture[str]) -> None:
    """Reports the p50 of redacting a 4 KiB mixed prompt through the binding (budget pii_redact_4k <= 25 us on
    m5-16g is measured by the perf gate; here only reported, with a loose sanity bound)."""
    rows = _load("positives.jsonl") + _load("negatives.jsonl")
    text = ""
    i = 0
    while len(text.encode("utf-8")) < 4096:
        text += rows[(i * 7) % len(rows)]["text"] + "\n"
        i += 1
    text = text.encode("utf-8")[:4096].decode("utf-8", "ignore")
    for _ in range(200):
        pii.redact(text)
    samples = []
    for _ in range(2000):
        t0 = time.perf_counter_ns()
        pii.redact(text)
        samples.append(time.perf_counter_ns() - t0)
    p50_us = statistics.median(samples) / 1000
    with capsys.disabled():
        print(f"\npii.redact 4 KiB mixed prompt: p50 {p50_us:.1f} us ({len(text.encode('utf-8'))} bytes)")
    assert p50_us < 1000
