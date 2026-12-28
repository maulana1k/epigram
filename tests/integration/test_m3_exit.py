"""M3 exit check: zero leaked PII under fuzzed chunk boundaries, 100% corpus recall.

Every line of the synthetic corpus (tests/fixtures/pii/positives.jsonl and chunking.jsonl, see the README there) goes
through a streaming route with `@guard.output(pii="mask")` and a mock model that echoes the request in chunks chosen
by a seeded random chunking. Every byte the client receives is scanned for every corpus value (raw UTF-8 and both
JSON escapings), and the streamed text must equal the whole-text redaction.

Chunkings per line: `EPIGRAM_M3_CHUNKINGS` (default 25 for normal runs). The full exit check is 1,000 per line; that
run is heavy, so do it before a release on a quiet machine:

    EPIGRAM_M3_CHUNKINGS=1000 nice -n 10 .venv/bin/python -m pytest -q \
        tests/integration/test_m3_exit.py::test_zero_leaks_fuzzed_chunks
"""

from __future__ import annotations

import json
import os
import random
from collections import Counter
from collections.abc import AsyncIterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from _harness import BASE_TOML, PipelineHarness, chat_body, parse_sse, read_events, write_app
from epigram import pii
from epigram.models.mock import MockModel
from epigram.types import Delta, Message, Usage
from starlette.testclient import TestClient

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "pii"
CORPUS_FILES = ("positives.jsonl", "chunking.jsonl")
ALL_KINDS = ["email", "phone", "card", "nik", "npwp", "iban", "secret"]
DEFAULT_CHUNKINGS = 25
SEED = 90

ROUTE = f"""
from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.output(pii="mask", detectors={ALL_KINDS!r})
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

# Limits and budgets far above what 1,000 chunkings of the corpus use, so no request is refused for quota.
HUGE_LIMITS = """
[limits.huge]
requests_per_min = 1000000000
tokens_per_min = 1000000000000
budget_usd_per_day = 1000000000000.0
budget_usd_per_month = 1000000000000.0
"""


def chunkings_per_line() -> int:
    raw = os.environ.get("EPIGRAM_M3_CHUNKINGS", "")
    n = int(raw) if raw.strip() else DEFAULT_CHUNKINGS
    assert n >= 1, "EPIGRAM_M3_CHUNKINGS must be a positive integer"
    return n


class Echo(MockModel):
    """Streams back the last user message cut by `self.split` (set per request by the test)."""

    def __init__(self, name, config):
        super().__init__(name, config)
        self.split = lambda text: [text]

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        last = messages[-1]
        text = last.content if isinstance(last, Message) else last["content"]
        for chunk in self.split(text):
            yield Delta(text=chunk)
        yield Delta(finish_reason="stop", usage=Usage(tokens_in=len(text) // 4 + 1, tokens_out=len(text) // 4 + 1))


def corpus() -> list[tuple[str, list[tuple[int, int, str]]]]:
    rows = []
    for name in CORPUS_FILES:
        for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            rows.append((row["text"], [(a, b, k) for a, b, k in row["spans"]]))
    return rows


def chunking(rng: random.Random, text: str, spans: list[tuple[int, int, str]]) -> list[str]:
    """One seeded chunking (code point cuts): 1-character chunks, cuts inside every value, a few large cuts, or mixed
    sizes from 1 to 40. A chunk is never empty."""
    n = len(text)
    style = rng.random()
    if n < 2 or style < 0.10:
        return list(text) if n else [text]
    if style < 0.40:  # cuts aimed inside the values and at their edges
        cuts = {c for a, b, _ in spans for c in (a, b, rng.randint(a, b), rng.randint(a, b))}
    elif style < 0.55:
        cuts = {rng.randint(1, n - 1) for _ in range(rng.randint(1, 3))}
    else:
        cuts, i = set(), 0
        while i < n:
            i += rng.randint(1, 40)
            cuts.add(i)
    edges = [0, *sorted(c for c in cuts if 0 < c < n), n]
    return [text[a:b] for a, b in pairwise(edges)]


def leaks(body: bytes, values: list[str]) -> list[str]:
    """Corpus values present in the received bytes, raw or JSON-escaped (ASCII escapes and plain UTF-8)."""
    found = []
    for v in values:
        forms = {v.encode(), json.dumps(v)[1:-1].encode(), json.dumps(v, ensure_ascii=False)[1:-1].encode()}
        if any(f in body for f in forms):
            found.append(v)
    return found


def deltas(text: str) -> str:
    return "".join(d["text"] for e, d in parse_sse(text) if e == "delta")


def make(tmp_path: Path) -> PipelineHarness:
    return PipelineHarness(write_app(tmp_path / "proj", BASE_TOML + HUGE_LIMITS, {"app/routes/chat.py": ROUTE}))


def test_zero_leaks_fuzzed_chunks(tmp_path):
    per_line = chunkings_per_line()
    rows = corpus()
    # Control: the scan does see a value when it is in the bytes (raw and JSON-escaped).
    text0, spans0 = rows[0]
    values0 = [text0[a:b] for a, b, _ in spans0]
    assert leaks(text0.encode(), values0) == values0 and leaks(json.dumps(text0).encode(), values0) == values0
    h = make(tmp_path)
    checked, failures = 0, []
    with TestClient(h.app) as client:
        key = h.key(client, limits="huge")
        model = Echo("fast", h.config.models["fast"])
        h.registry._models["fast"] = model
        headers = {"Authorization": f"Bearer {key}"}
        for i, (text, spans) in enumerate(rows):
            values = [text[a:b] for a, b, _ in spans]
            expected = pii.redact(text)[0]
            for k in range(per_line):
                rng = random.Random(f"{SEED}:{i}:{k}")
                chunks = chunking(rng, text, spans)
                assert "".join(chunks) == text and all(chunks)
                model.split = lambda _t, c=chunks: c
                r = client.post("/chat", json=chat_body(text), headers=headers)
                checked += 1
                if r.status_code != 200:
                    failures.append((i, k, f"status {r.status_code}"))
                    continue
                leaked = leaks(r.content, values)
                got = deltas(r.text)
                if leaked or got != expected:
                    failures.append((i, k, f"leaked {len(leaked)} value(s), stream equals redaction: {got == expected}"))
    print(f"\nM3 zero-leak check: {len(rows)} lines x {per_line} chunkings = {checked} streamed requests")
    # Failure messages carry line and chunking numbers only, never the corpus values.
    assert not failures, f"{len(failures)} failing streams, first: {failures[:5]}"
    assert checked == len(rows) * per_line


def test_corpus_recall_100(tmp_path, capsys: pytest.CaptureFixture[str]):
    """Every corpus span is found by the scanner (exact offsets and kind) and masked end to end: each line streamed
    whole through the guarded route reaches the client without any value, and the request record counts every kind
    found. Extra findings in positive lines are reported as precision, not gated (the unit test gates negatives)."""
    rows = corpus()
    missed, extra = [], 0
    for i, (text, spans) in enumerate(rows):
        found = {(s.start, s.end, s.kind) for s in pii.scan(text)}
        missed += [(i, k) for a, b, k in spans if (a, b, k) not in found]
        extra += len(found - set(spans))
    total = sum(len(s) for _, s in rows)

    h = make(tmp_path)
    route_leaks, count_mismatch = [], []
    with TestClient(h.app) as client:
        key = h.key(client, limits="huge")
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"])
        headers = {"Authorization": f"Bearer {key}"}
        for i, (text, spans) in enumerate(rows):
            r = client.post("/chat", json=chat_body(text), headers=headers)
            assert r.status_code == 200, (i, r.status_code)
            if leaks(r.content, [text[a:b] for a, b, _ in spans]):
                route_leaks.append(i)
    recs = read_events(h.root)
    assert len(recs) == len(rows)
    for i, ((text, spans), rec) in enumerate(zip(rows, recs, strict=True)):
        want = Counter(k for _, _, k in spans)
        got = {k: v for k, v in rec["guard"]["output"]["pii"].items() if v}
        if any(got.get(k, 0) < n for k, n in want.items()):
            count_mismatch.append(i)

    with capsys.disabled():
        recall = (total - len(missed)) / total
        print(f"\nM3 corpus recall: {total - len(missed)}/{total} spans = {recall:.4f}; "
              f"extra findings in positive lines: {extra}; lines through the route: {len(rows)}")
    assert not missed, f"{len(missed)} missed spans (line, kind): {missed[:5]}"
    assert not route_leaks, f"values reached the client on lines {route_leaks[:5]}"
    assert not count_mismatch, f"record pii counts below the corpus on lines {count_mismatch[:5]}"
