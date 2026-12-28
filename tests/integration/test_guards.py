"""Guards in the request pipeline through real SQLite and real event logs.

Input guards run after the body and before the cache lookup and budget check; output guards run on the stream with a
dynamic hold-back (PII and blocklist), on the complete answer for custom output guards and schemas (with `on_fail`),
and only guarded output reaches the client and the cache. Personal data: the synthetic corpus in
tests/fixtures/pii/positives.jsonl and invented values; provider keys are random strings generated per run;
blocklist phrases are invented words.
"""

from __future__ import annotations

import json
import logging
import random
import secrets
import sqlite3
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, PipelineHarness, chat_body, parse_sse, read_events, write_app
from epigram import Epigram, pii
from epigram.errors import CoreError, StartupError
from epigram.models.mock import MockModel
from epigram.types import Delta, Message, Usage
from starlette.testclient import TestClient

CORPUS = Path(__file__).resolve().parent.parent / "fixtures" / "pii" / "positives.jsonl"
ALL_KINDS = ["email", "phone", "card", "nik", "npwp", "iban", "secret"]
BANNED = "# invented phrases\nzorblax widget\nQuuxCorp\n"
SEEN = "SEEN: list[str] = []\nORDER: list[str] = []\n"

MASK_ROUTE = f"""
from epigram import Chat, Context, chat, guard, stream
from app.services.seen import SEEN


@chat(model="fast")
@guard.input(pii="mask")
@guard.output(pii="mask", detectors={ALL_KINDS!r})
async def post(req: Chat, ctx: Context) -> stream[str]:
    SEEN.append(req.last_user_text)
    return ctx.model.stream(req.messages)
"""

BLOCK_ROUTE = """
from epigram import Context, Generate, Message, generate, guard, stream
from app.services.seen import SEEN


@generate(model="fast")
@guard.input(pii="block", blocklist="rules/banned.txt", max_chars=200)
async def post(req: Generate, ctx: Context) -> stream[str]:
    SEEN.append(req.prompt)
    return ctx.model.stream([Message(role="user", content=req.prompt)])
"""

OUT_BLOCK_ROUTE = """
from epigram import Chat, Context, chat, guard, stream


@chat(model="fast")
@guard.output(blocklist="rules/banned.txt")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

UNSAFE_ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast", unsafe_no_guard=True)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

CACHE_ROUTE = """
from epigram import Chat, Context, cache, chat, guard, stream
from app.services.seen import SEEN


@chat(model="fast")
@cache(ttl="1h")
@guard.input(pii="mask", blocklist="rules/banned.txt")
@guard.output(blocklist="rules/banned.txt")
async def post(req: Chat, ctx: Context) -> stream[str]:
    SEEN.append(req.last_user_text)
    return ctx.model.stream(req.messages)
"""

ORDER_ROUTE = """
from epigram import Chat, Context, GuardResult, chat, guard, stream
from app.services.seen import ORDER, SEEN


async def first(text: str, ctx: Context) -> GuardResult:
    ORDER.append("first:" + text)
    return GuardResult.replace(text + " [first]")


async def second(text: str, ctx: Context) -> GuardResult:
    ORDER.append("second:" + text)
    if "stop" in text:
        return GuardResult.block("asked to stop, contact test@example.com")
    return GuardResult.ok()


@chat(model="fast")
@guard.custom(first)
@guard.input(pii="mask", detectors=["email"])
@guard.custom(second)
async def post(req: Chat, ctx: Context) -> stream[str]:
    SEEN.append(req.last_user_text)
    return ctx.model.stream(req.messages)
"""

BUFFER_ROUTE = """
from epigram import Chat, Context, GuardResult, chat, guard, stream
from app.services.seen import ORDER


async def shout(text: str, ctx: Context) -> GuardResult:
    ORDER.append(text)
    if "forbidden" in text:
        return GuardResult.block("no")
    return GuardResult.replace(text.upper())


@chat(model="fast")
@guard.custom(shout, on="output")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

BAD_GUARD_ROUTE = """
from epigram import Chat, Context, GuardResult, chat, guard, stream


async def sloppy(text: str, ctx: Context) -> GuardResult:
    return True  # not a GuardResult: a bug in the guard


@chat(model="fast")
@guard.custom(sloppy)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

SCHEMA_ROUTE = """
from pydantic import BaseModel
from epigram import Chat, Context, chat, guard, stream


class Answer(BaseModel):
    answer: str
    score: int


@chat(model="fast")
@guard.output(schema=Answer, on_fail="{on_fail}")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

PREDICT_ROUTE = """
from pydantic import BaseModel
from epigram import Context, guard, predict


class In(BaseModel):
    text: str
    n: int = 0


class Out(BaseModel):
    text: str


@predict("ocr", input=In, output=Out)
@guard.input(pii="mask", detectors=["email"])
async def post(req: In, ctx: Context) -> Out:
    return Out(text=req.text + " " + req.text.replace("<EMAIL>", "{secret}"))
"""

PREDICT_TOML = """
[providers.vision]
base_url = "https://example.test/v1"
protocol = "http"
api_key_env = "VISION_KEY"

[models.ocr]
provider = "vision"
endpoint = "/ocr"
price_per_call = 0.25
"""


BIG_LIMITS = """
[limits.big]
requests_per_min = 100000
tokens_per_min = 100000000
budget_usd_per_day = 100000.0
budget_usd_per_month = 1000000.0
"""


def fake_key() -> str:
    """A provider-key-shaped random string (never a real key)."""
    return "sk-" + secrets.token_hex(16)


class Echo(MockModel):
    """Streams back the last user message in chunks; `splits(text)` gives the chunks (default: one chunk)."""

    def __init__(self, name, config, splits=None):
        super().__init__(name, config)
        self.splits = splits or (lambda text: [text])

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        last = messages[-1]
        text = last.content if isinstance(last, Message) else last["content"]
        for chunk in self.splits(text):
            yield Delta(text=chunk)
        yield Delta(finish_reason="stop", usage=Usage(tokens_in=len(text) // 4 + 1, tokens_out=len(text) // 4 + 1))


class Outputs(MockModel):
    """Answers each call with the next text of `texts` (the last one repeats); records the messages it got."""

    def __init__(self, name, config, texts, finish="stop"):
        super().__init__(name, config)
        self.texts, self.finish, self.calls = list(texts), finish, []

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        self.calls.append(list(messages))
        text = self.texts[min(len(self.calls), len(self.texts)) - 1]
        for i in range(0, len(text), 5):
            yield Delta(text=text[i:i + 5])
        yield Delta(finish_reason=self.finish, usage=Usage(tokens_in=10, tokens_out=10))


def make(tmp_path: Path, routes: dict[str, str], toml: str = "") -> PipelineHarness:
    files = {
        "app/services/seen.py": SEEN,
        "rules/banned.txt": BANNED,
        **{f"app/routes/{k}.py": v for k, v in routes.items()},
    }
    return PipelineHarness(write_app(tmp_path / "proj", BASE_TOML + toml, files))


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def seen() -> list[str]:
    return sys.modules["app.services.seen"].SEEN


def order() -> list[str]:
    return sys.modules["app.services.seen"].ORDER


def counts(side: dict[str, Any]) -> dict[str, Any]:
    """An audit report without its per-check entries (tests/integration/test_guard_core.py covers those)."""
    return {k: v for k, v in side.items() if k != "checks"}


def deltas(text: str) -> str:
    return "".join(d["text"] for e, d in parse_sse(text) if e == "delta")


def events(text: str) -> list[str]:
    return [e for e, _ in parse_sse(text)]


def span(rec: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((s for s in rec["trace"]["spans"] if s["name"] == name), None)


def corpus() -> list[tuple[str, list[str]]]:
    rows = []
    for line in CORPUS.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        rows.append((row["text"], [row["text"][a:b] for a, b, _ in row["spans"]]))
    return rows


def random_splits(rng: random.Random, one_char: bool = False):
    def split(text: str) -> list[str]:
        if one_char:
            return list(text)
        cuts = sorted(rng.sample(range(1, len(text)), min(len(text) - 1, rng.randint(1, 12)))) if len(text) > 1 else []
        return [text[a:b] for a, b in zip([0, *cuts], [*cuts, len(text)], strict=True)]

    return split


# ------------------------------------------------------------------ input


def test_input_mask_reaches_handler_masked(tmp_path):
    h = make(tmp_path, {"chat": MASK_ROUTE})
    text = "Mail me at test+budi@example.net or call +62 812 3456 7890 please."
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"])
        r = client.post("/chat", json=chat_body(text), headers=auth(key))
    assert r.status_code == 200, r.text
    masked = pii.redact(text)[0]
    assert seen() == [masked] and "<EMAIL>" in masked and "<PHONE>" in masked
    assert deltas(r.text) == masked  # the model saw (and echoed) only the masked request
    rec = read_events(h.root)[-1]
    assert counts(rec["guard"]["input"]) == {"action": "mask", "pii": {"email": 1, "phone": 1}, "blocklist": 0, "custom": []}
    assert "test+budi@example.net" not in json.dumps(rec)
    attrs = span(rec, "epigram.guard.input")["attrs"]
    assert attrs == {"action": "mask", "blocklist_hits": 0, "pii.email": 1, "pii.phone": 1}


def test_input_block_422(tmp_path):
    h = make(tmp_path, {"gen": BLOCK_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        r_pii = client.post("/gen", json={"prompt": "my mail is test@example.com"}, headers=auth(key))
        r_long = client.post("/gen", json={"prompt": "x" * 201}, headers=auth(key))
        r_ok = client.post("/gen", json={"prompt": "plain question", "stream": False}, headers=auth(key))
    for r in (r_pii, r_long):
        assert r.status_code == 422, r.text
        body = r.json()["error"]
        assert body["code"] == "guard_blocked" and body["message"] == "the request was blocked by an input guard"
        assert "test@example.com" not in r.text
    assert r_ok.status_code == 200 and seen() == ["plain question"]
    recs = read_events(h.root)
    assert [x["guard"]["input"]["action"] for x in recs] == ["block", "block", "pass"]
    assert recs[0]["guard"]["input"]["pii"] == {"email": 1} and recs[0]["error_code"] == "guard_blocked"
    # blocked before the budget check: no budget span, no handler span, no usage
    names = [s["name"] for s in recs[0]["trace"]["spans"]]
    assert "epigram.guard.input" in names and "epigram.budget" not in names and "epigram.handler" not in names
    assert span(recs[0], "epigram.guard.input")["status"] == "error"
    assert recs[0]["cost_usd"] == 0 and recs[0]["tokens_in"] == 0


def test_blocklist_file_case_insensitive(tmp_path):
    h = make(tmp_path, {"gen": BLOCK_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        hits = [client.post("/gen", json={"prompt": p}, headers=auth(key)) for p in
                ("Is the ZORBLAX   Widget good?", "ask quuxcorp now", "QUUXCORP")]
        misses = [client.post("/gen", json={"prompt": p, "stream": False}, headers=auth(key)) for p in
                  ("zorblax widgets are fine", "quuxcorpx", "zorblax")]  # whole words only
    assert [r.status_code for r in hits] == [422, 422, 422]
    assert all(r.json()["error"]["code"] == "guard_blocked" for r in hits)
    assert [r.status_code for r in misses] == [200, 200, 200]
    recs = read_events(h.root)
    assert [x["guard"]["input"]["blocklist"] for x in recs] == [1, 1, 1, 0, 0, 0]


def test_custom_input_guard_must_return_guard_result(tmp_path):
    h = make(tmp_path, {"chat": BAD_GUARD_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.post("/chat", json=chat_body("hi"), headers=auth(key))
    assert r.status_code == 500 and r.json()["error"]["code"] == "internal"


# ------------------------------------------------------------------ output on the stream


def test_output_mask_split_across_deltas(tmp_path):
    """Zero leaked masked spans under fuzzed chunk boundaries: every corpus line streamed in random chunks (and in
    1-character chunks for a sample) reaches the client exactly as the whole-text redaction, through SSE and JSON."""
    h = make(tmp_path, {"chat": MASK_ROUTE.replace('@guard.input(pii="mask")\n', "")},
             toml=BIG_LIMITS)
    rows = corpus()
    rng = random.Random(83)
    checked = 0
    with TestClient(h.app) as client:
        key = h.key(client, limits="big")
        cfg = h.config.models["fast"]
        for i, (text, values) in enumerate(rows):
            expected = pii.redact(text)[0]
            plans = [random_splits(rng) for _ in range(4)]
            if i % 5 == 0:
                plans.append(random_splits(rng, one_char=True))
            for j, split in enumerate(plans):
                h.registry._models["fast"] = Echo("fast", cfg, split)
                stream = j != 1
                r = client.post("/chat", json=chat_body(text, stream=stream), headers=auth(key))
                assert r.status_code == 200, r.text
                got = deltas(r.text) if stream else r.json()["text"]
                assert got == expected, (text, got)
                leaked = [v for v in values if v in got or json.dumps(v)[1:-1] in r.text]
                assert leaked == [], (text, leaked)
                checked += 1
    assert checked == 4 * len(rows) + len(rows) // 5


def test_default_secret_mask_without_decorator(tmp_path):
    h = make(tmp_path, {"chat": CHAT_ROUTE})
    key_value = fake_key()
    text = f"your key is {key_value} keep it safe"
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"], lambda t: [t[:15], t[15:22], t[22:]])
        r = client.post("/chat", json=chat_body(text), headers=auth(key))
        r_json = client.post("/chat", json=chat_body(text, stream=False), headers=auth(key))
        plain = client.post("/chat", json=chat_body("nothing secret here"), headers=auth(key))
    assert r.status_code == 200 and deltas(r.text) == "your key is <SECRET> keep it safe"
    assert r_json.json()["text"] == "your key is <SECRET> keep it safe"
    assert key_value not in r.text and key_value[:10] not in r.text
    assert deltas(plain.text) == "nothing secret here"
    recs = read_events(h.root)
    out = recs[0]["guard"]["output"]
    assert out["action"] == "mask" and out["pii"] == {"secret": 1} and out["held_max_bytes"] > 0
    # by default the input is cleaned of hidden characters and scored by the injection rules, nothing more
    assert [c["check"] for c in recs[0]["guard"]["input"]["checks"]] == ["hidden_text", "injection"]
    assert span(recs[0], "epigram.guard.output")["attrs"]["pii.secret"] == 1
    # an undecorated route whose guards found nothing adds no span (the default pipeline trace is unchanged)
    assert recs[2]["guard"]["output"]["action"] == "pass" and span(recs[2], "epigram.guard.output") is None
    evlog = b"".join(p.read_bytes() for p in (h.root / "epigram-data").rglob("*") if p.is_file())
    assert key_value.encode() not in evlog


def test_output_blocklist_ends_stream_phrase_not_sent(tmp_path):
    h = make(tmp_path, {"chat": OUT_BLOCK_ROUTE})
    text = "Sure. The zorblax widget is what you want."
    with TestClient(h.app) as client:
        key = h.key(client)
        cfg = h.config.models["fast"]
        h.registry._models["fast"] = Echo("fast", cfg, lambda t: [t[:13], t[13:18], t[18:]])  # split inside the phrase
        r = client.post("/chat", json=chat_body(text), headers=auth(key))
        r_json = client.post("/chat", json=chat_body(text, stream=False), headers=auth(key))
        h.registry._models["fast"] = Echo("fast", cfg, lambda t: [t])
        r_first = client.post("/chat", json=chat_body("zorblax widget now"), headers=auth(key))
    assert r.status_code == 200
    evs = parse_sse(r.text)
    assert [e for e, _ in evs][-1] == "error" and evs[-1][1]["error"]["code"] == "guard_blocked"
    sent = deltas(r.text)
    assert "zorb" not in sent.lower() and "widget" not in sent and sent.startswith("Sure.")
    assert r_json.status_code == 422 and r_json.json()["error"]["code"] == "guard_blocked"
    assert "zorb" not in r_json.text
    # a block in the first delta is still a plain 422 (nothing sent yet)
    assert r_first.status_code == 422 and r_first.json()["error"]["code"] == "guard_blocked"
    recs = read_events(h.root)
    assert recs[0]["guard"]["output"]["action"] == "block" and recs[0]["guard"]["output"]["blocklist"] == 1
    assert recs[0]["error_code"] == "guard_blocked"
    assert span(recs[0], "epigram.guard.output")["status"] == "error"


def test_unsafe_no_guard_recorded(tmp_path):
    h = make(tmp_path, {"chat": UNSAFE_ROUTE})
    key_value = fake_key()
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"])
        r = client.post("/chat", json=chat_body(f"key {key_value}"), headers=auth(key))
    assert deltas(r.text) == f"key {key_value}"  # the default secret mask is off
    rec = read_events(h.root)[-1]
    assert rec["guard"] == {"input": None, "output": None, "unsafe_no_guard": True, "policy": rec["guard"]["policy"]}


def test_scanner_error_fails_closed(tmp_path, monkeypatch):
    from epigram.runtime import guards

    class Broken:
        def __init__(self, kinds, max_holdback):
            self._s = self
            self.held_bytes = 0
            self.counts = (0,) * 7
            self.n = 0

        def feed(self, text):
            self.n += 1
            if self.n >= self.fail_at:
                err = CoreError("scanner failed")
                err.code = "Internal"
                raise err
            return ""  # holds everything

        def finish(self):
            return ""

    h = make(tmp_path, {"chat": CHAT_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"], lambda t: [t[:4], t[4:8], t[8:]])
        Broken.fail_at = 1
        monkeypatch.setattr(guards.pii, "PiiStream", Broken)
        r_first = client.post("/chat", json=chat_body("unscanned text here"), headers=auth(key))
        Broken.fail_at = 2
        r_mid = client.post("/chat", json=chat_body("unscanned text here"), headers=auth(key))
        r_json = client.post("/chat", json=chat_body("unscanned text here", stream=False), headers=auth(key))
    assert r_first.status_code == 500 and r_first.json()["error"]["code"] == "internal"
    assert r_mid.status_code == 200 and events(r_mid.text) == ["error"]
    assert parse_sse(r_mid.text)[-1][1]["error"]["code"] == "internal"
    assert r_json.status_code == 500 and r_json.json()["error"]["code"] == "internal"
    for r in (r_first, r_mid, r_json):
        assert "unscanned" not in r.text and "text here" not in r.text


# ------------------------------------------------------------------ cache


def cache_rows(root: Path) -> list[tuple]:
    con = sqlite3.connect(root / "epigram-data" / "metadata.db")
    try:
        return con.execute("SELECT value FROM cache_entries").fetchall()
    finally:
        con.close()


def test_guard_before_cache_and_only_passed_output_cached(tmp_path):
    h = make(tmp_path, {"chat": CACHE_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"])
        # blocked input: neither a lookup nor a fill, twice
        blocked = [client.post("/chat", json=chat_body("tell me about QuuxCorp"), headers=auth(key)) for _ in range(2)]
        assert [r.status_code for r in blocked] == [422, 422] and seen() == []
        assert cache_rows(h.root) == []
        # masked input: the key is built from the masked request, so a different address hits the same entry
        r1 = client.post("/chat", json=chat_body("write to a.person@example.org"), headers=auth(key))
        r2 = client.post("/chat", json=chat_body("write to b.other@example.net"), headers=auth(key))
        assert deltas(r1.text) == deltas(r2.text) == "write to <EMAIL>"
        assert seen() == ["write to <EMAIL>"]
        rows = cache_rows(h.root)
        assert len(rows) == 1 and b"example" not in rows[0][0]
        # blocked output is never cached: the second identical request runs the handler again
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"], lambda t: ["the zorblax ", "widget"])
        o1 = client.post("/chat", json=chat_body("which one?"), headers=auth(key))
        o2 = client.post("/chat", json=chat_body("which one?"), headers=auth(key))
        assert events(o1.text)[-1] == events(o2.text)[-1] == "error"
        assert seen()[-2:] == ["which one?", "which one?"] and len(cache_rows(h.root)) == 1
    recs = read_events(h.root)
    assert [x.get("cache") for x in recs] == [None, None, "miss", "exact", "miss", "miss"]
    names = [s["name"] for s in recs[0]["trace"]["spans"]]
    assert "epigram.guard.input" in names and "epigram.cache" not in names
    assert recs[3]["guard"]["input"]["pii"] == {"email": 1}


CACHED_PLAIN_ROUTE = """
from epigram import Chat, Context, cache, chat, guard, stream
from app.services.seen import SEEN


@chat(model="fast")
@cache(ttl="1h")
{guard}
async def post(req: Chat, ctx: Context) -> stream[str]:
    SEEN.append(req.last_user_text)
    return ctx.model.stream(req.messages)
"""


def _cached_run(tmp_path: Path, guard_line: str, text: str, banned: str = BANNED, toml: str = "") -> tuple[str, str | None]:
    """Start the app (again) on the same project and data directory; one request; (answer, cache field)."""
    h = make(tmp_path, {"chat": CACHED_PLAIN_ROUTE.replace("{guard}", guard_line)}, toml)
    (h.root / "rules" / "banned.txt").write_text(banned, encoding="utf-8")
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"])
        r = client.post("/chat", json=chat_body(text), headers=auth(key))
    rec = [x for x in read_events(h.root) if x["route"] == "/chat"][-1]
    return deltas(r.text), rec.get("cache")


def test_cache_key_follows_guard_settings_across_restarts(tmp_path):
    """Adding or changing an output guard on a cached route is a miss; a stored unguarded answer is never
    replayed through the new guard settings, also after a restart on the same data directory."""
    text = "write to a.person@example.org"
    assert _cached_run(tmp_path, "", text) == (text, "miss")
    assert _cached_run(tmp_path, "", text) == (text, "exact")
    masked = "write to <EMAIL>"
    line = '@guard.output(pii="mask", detectors=["email"])'
    assert _cached_run(tmp_path, line, text) == (masked, "miss")
    assert _cached_run(tmp_path, line, text) == (masked, "exact")
    # the effective detectors count, not only the decorator text: a changed [guard] default is a miss
    other = "mail b.other@example.net"
    assert _cached_run(tmp_path, "", other) == (other, "miss")
    defaults = '\n[guard]\noutput_detectors = ["secret", "email"]\n'
    assert _cached_run(tmp_path, "", other, toml=defaults) == ("mail <EMAIL>", "miss")
    # a blocklist file with new content is a miss too
    bl = '@guard.output(blocklist="rules/banned.txt")'
    assert _cached_run(tmp_path, bl, "plain words") == ("plain words", "miss")
    assert _cached_run(tmp_path, bl, "plain words") == ("plain words", "exact")
    assert _cached_run(tmp_path, bl, "plain words", banned="# invented\nplain words\n")[1] == "miss"


# ------------------------------------------------------------------ custom guards


TIGHT = """
[limits.tight]
requests_per_min = 2
"""


@pytest.mark.parametrize("cached", [False, True])
def test_rate_limit_before_input_guards(tmp_path, cached):
    """The order is auth, limits, body, input guards: a request blocked by an input guard uses the request
    bucket, and a rate-limited request never reaches the input guards (custom guards do not run unthrottled)."""
    route = ORDER_ROUTE.replace('@chat(model="fast")\n', '@chat(model="fast")\n@cache(ttl="1h")\n' if cached else
                                '@chat(model="fast")\n')
    route = route.replace("from epigram import Chat,", "from epigram import cache, Chat,")
    h = make(tmp_path, {"chat": route}, TIGHT)
    with TestClient(h.app) as client:
        key = h.key(client, limits="tight")
        blocked = client.post("/chat", json=chat_body("please stop"), headers=auth(key))
        ok = client.post("/chat", json=chat_body("hello"), headers=auth(key))
        calls = len(order())
        limited = client.post("/chat", json=chat_body("please stop again"), headers=auth(key))
    assert blocked.status_code == 422 and ok.status_code == 200
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "rate_limited"
    assert len(order()) == calls  # no guard ran for the rate-limited request
    recs = read_events(h.root)
    names = [s["name"] for s in recs[0]["trace"]["spans"]]
    assert names.index("epigram.limits") < names.index("epigram.guard.input")
    assert recs[2].get("guard") is None
    assert "epigram.guard.input" not in [s["name"] for s in recs[2]["trace"]["spans"]]
    # a blocked request returns its token estimate: only the request bucket stays charged
    assert recs[0]["tokens_in"] == 0 and recs[0]["cost_usd"] == 0


def test_custom_guard_order(tmp_path):
    h = make(tmp_path, {"chat": ORDER_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        ok = client.post("/chat", json=chat_body("hello test@example.com"), headers=auth(key))
        stop = client.post("/chat", json=chat_body("please stop"), headers=auth(key))
    assert ok.status_code == 200
    # built-in PII first, then custom guards top first; a replacement is what the next guard and the handler see
    assert order()[:2] == ["first:hello <EMAIL>", "second:hello <EMAIL> [first]"]
    assert seen() == ["hello <EMAIL> [first]"]
    assert stop.status_code == 422 and stop.json()["error"]["code"] == "guard_blocked"
    assert "asked to stop" not in stop.text  # the reason is never sent
    recs = read_events(h.root)
    assert counts(recs[0]["guard"]["input"]) == {"action": "mask", "pii": {"email": 1}, "blocklist": 0,
                                                 "custom": ["replace", "ok"]}
    assert recs[1]["guard"]["input"]["custom"] == ["replace", "block"]
    assert "asked to stop" not in json.dumps(recs[1])


def test_custom_output_guard_buffers(tmp_path, caplog):
    h = make(tmp_path, {"chat": BUFFER_ROUTE})
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"], lambda t: [t[:3], t[3:7], t[7:]])
        r = client.post("/chat", json=chat_body("quiet words here"), headers=auth(key))
        r_json = client.post("/chat", json=chat_body("quiet words here", stream=False), headers=auth(key))
        bad = client.post("/chat", json=chat_body("a forbidden answer"), headers=auth(key))
    evs = parse_sse(r.text)
    assert [e for e, _ in evs] == ["delta", "done"] and evs[0][1]["text"] == "QUIET WORDS HERE"
    assert order()[0] == "quiet words here"  # the guard saw the complete answer once
    assert r_json.json()["text"] == "QUIET WORDS HERE"
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "guard_blocked" and "forbidden" not in bad.text
    rec = read_events(h.root)[0]
    assert rec["guard"]["output"]["custom"] == ["replace"] and rec["guard"]["output"]["action"] == "replace"

    # F409 at startup: the buffering is announced once per route
    caplog.set_level(logging.WARNING, logger="epigram.app")
    app = Epigram(h.root, profile="test")
    with TestClient(app.asgi()):
        pass
    warned = [m.getMessage() for m in caplog.records if "F409" in m.getMessage()]
    assert len(warned) == 1 and "/chat" in warned[0] and "app/routes/chat.py" in warned[0]


# ------------------------------------------------------------------ schema and on_fail


GOOD = '{"answer": "yes", "score": 3}'


def test_schema_retry_then_ok(tmp_path):
    h = make(tmp_path, {"chat": SCHEMA_ROUTE.replace("{on_fail}", "retry:2")})
    with TestClient(h.app) as client:
        key = h.key(client)
        model = Outputs("fast", h.config.models["fast"], ["not json", '{"answer": "yes"}', GOOD])
        h.registry._models["fast"] = model
        r = client.post("/chat", json=chat_body("q"), headers=auth(key))
    evs = parse_sse(r.text)
    assert [e for e, _ in evs] == ["delta", "done"], r.text
    assert evs[0][1]["text"] == GOOD and evs[1][1]["output"] == {"answer": "yes", "score": 3}
    assert len(model.calls) == 3
    retry_msgs = model.calls[1]
    assert retry_msgs[-2].role == "assistant" and retry_msgs[-2].content == "not json"
    assert retry_msgs[-1].role == "user" and "JSON schema" in retry_msgs[-1].content
    rec = read_events(h.root)[-1]
    assert rec["guard"]["output"]["schema"] == "ok" and rec["guard"]["output"]["retries"] == 2


def test_schema_fallback_and_failed(tmp_path):
    h = make(tmp_path, {"chat": SCHEMA_ROUTE.replace("{on_fail}", "fallback:backup")})
    with TestClient(h.app) as client:
        key = h.key(client)
        cfg = h.config.models
        h.registry._models["fast"] = Outputs("fast", cfg["fast"], ["nope"])
        backup = h.registry._models["backup"] = Outputs("backup", cfg["backup"], [GOOD])
        ok = client.post("/chat", json=chat_body("q", stream=False), headers=auth(key))
        backup.texts = ["still nope"]
        failed = client.post("/chat", json=chat_body("q"), headers=auth(key))
        h.registry._models["fast"] = Outputs("fast", cfg["fast"], [GOOD], finish="length")
        backup.texts = ["{"]
        cut = client.post("/chat", json=chat_body("q", stream=False), headers=auth(key))
    assert ok.status_code == 200 and ok.json()["output"] == {"answer": "yes", "score": 3}
    assert failed.status_code == 422 and failed.json()["error"]["code"] == "schema_failed"
    assert cut.status_code == 422 and cut.json()["error"]["code"] == "schema_failed"  # a length finish is a failure
    recs = read_events(h.root)
    assert [x["guard"]["output"]["schema"] for x in recs] == ["ok", "failed", "failed"]
    text = h.metrics.render()
    assert 'epigram_schema_failures_total{route="/chat",model="fast"}' in text


def test_on_fail_unknown_fallback_model_refused_at_startup(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": SCHEMA_ROUTE.replace("{on_fail}", "fallback:nope")})
    with pytest.raises(StartupError) as exc:
        Epigram(root, profile="test").asgi()
    assert exc.value.diagnostic is not None and exc.value.diagnostic.code == "F406"


# ------------------------------------------------------------------ predict, record, metrics


def test_schema_on_predict_refused_at_startup(tmp_path):
    """guard.output(schema=...) on a @predict route is F406, never silently ignored (a @predict route
    validates its output= model)."""
    src = PREDICT_ROUTE.replace('@guard.input(pii="mask", detectors=["email"])', "@guard.output(schema=Out)")
    root = write_app(tmp_path / "proj", BASE_TOML + PREDICT_TOML, {"app/routes/ocr.py": src})
    with pytest.raises(StartupError) as exc:
        Epigram(root, profile="test").asgi()
    assert exc.value.diagnostic is not None and exc.value.diagnostic.code == "F406"
    assert "@predict" in str(exc.value)




def test_predict_guards_text_fields(tmp_path):
    key_value = fake_key()
    h = make(tmp_path, {"ocr": PREDICT_ROUTE.replace("{secret}", key_value)}, PREDICT_TOML)
    with TestClient(h.app) as client:
        key = h.key(client)
        r = client.post("/ocr", json={"text": "from test@example.com", "n": 1}, headers=auth(key))
    assert r.status_code == 200, r.text
    # input masked before the handler; the handler's output carries a provider key, masked by the default guard
    assert r.json()["output"] == {"text": "from <EMAIL> from <SECRET>"}
    rec = read_events(h.root)[-1]
    assert rec["guard"]["input"]["pii"] == {"email": 1} and rec["guard"]["output"]["pii"] == {"secret": 1}


def test_record_has_counts_no_values(tmp_path):
    h = make(tmp_path, {"chat": MASK_ROUTE})
    values = ["test+budi@example.net", "5424501645593371", fake_key()]
    text = f"mail {values[0]} card {values[1]} key {values[2]}"
    with TestClient(h.app) as client:
        key = h.key(client)
        h.registry._models["fast"] = Echo("fast", h.config.models["fast"], lambda t: list(t))  # 1-char deltas
        r = client.post("/chat", json=chat_body(text), headers=auth(key))
        metrics = h.metrics.render()
    assert deltas(r.text) == "mail <EMAIL> card <CARD> key <SECRET>"
    rec = read_events(h.root)[-1]
    g = rec["guard"]
    assert g["input"]["pii"] == {"email": 1, "card": 1, "secret": 1}
    assert g["output"]["action"] == "pass"  # the model echoed the already-masked request
    stored = b"".join(p.read_bytes() for p in (h.root / "epigram-data").rglob("*") if p.is_file())
    assert all(v.encode() not in stored for v in values)
    assert 'epigram_guard_actions_total{route="/chat",side="input",action="mask"} 1' in metrics
    assert 'epigram_guard_actions_total{route="/chat",side="output",action="pass"} 1' in metrics
    assert 'epigram_guard_holdback_bytes_count{route="/chat"} 1' in metrics
