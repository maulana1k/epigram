"""M4 exit check: no raw PII anywhere with the default `log_prompts = "redacted"`.

The synthetic corpus (tests/fixtures/pii/positives.jsonl) goes through every route kind (chat streamed, generate as
JSON, embed, a plain route that calls a model) with a model that echoes its input, and custom span attributes carry
the same text. Then every byte epigram wrote is scanned for every corpus value: all files under epigram-data/ (SQLite,
WAL and shared memory, event segments), captured log records, stdout and stderr, what a fake OTLP collector received,
and the output of the MCP tools `epigram_logs` and `epigram_traces`.
"""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from _harness import BASE_TOML, parse_sse, write_app
from epigram import Epigram, pii
from epigram.mcp import tools
from epigram.models.mock import MockModel
from epigram.runtime.auth import create_key
from epigram.types import Delta, Message, Usage
from starlette.testclient import TestClient

CORPUS = Path(__file__).resolve().parent.parent / "fixtures" / "pii" / "positives.jsonl"

ROUTES = {
    "app/routes/chat.py": """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    with ctx.trace.span("app.note", text=req.messages[-1].content) as span:
        span.set(echo=req.messages[-1].content)
    return ctx.model.stream(req.messages)
""",
    "app/routes/gen.py": """
from epigram import Context, Generate, Message, generate, stream


@generate(model="fast")
async def post(req: Generate, ctx: Context) -> stream[str]:
    return ctx.model.stream([Message(role="user", content=req.prompt)])
""",
    "app/routes/emb.py": """
from epigram import Context, EmbedRequest, embed


@embed(model="vec")
async def post(req: EmbedRequest, ctx: Context):
    return await ctx.model.embed(req.input)
""",
    "app/routes/plain.py": """
from pydantic import BaseModel

from epigram import Context, Message


class Note(BaseModel):
    text: str


async def post(note: Note, ctx: Context) -> dict:
    comp = await ctx.models["fast"].complete([Message(role="user", content=note.text)])
    return {"chars": len(comp.text)}
""",
}

TOML = BASE_TOML.replace("requests_per_min = 1000\n", "requests_per_min = 100000\n").replace(
    "tokens_per_min = 1000000\n", "tokens_per_min = 100000000\n").replace(
    "budget_usd_per_day = 100.0\n", "budget_usd_per_day = 100000.0\n").replace(
    "budget_usd_per_month = 1000.0\n", "budget_usd_per_month = 1000000.0\n") + """
[models.vec]
provider = "mock"
embedding = true
price_in_per_mtok = 1000.0
price_out_per_mtok = 0.0
"""


class EchoModel(MockModel):
    """Streams back the last user message: the output is as full of PII as the input."""

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        last = messages[-1]
        text = last.content if isinstance(last, Message) else last["content"]
        yield Delta(text=text)
        yield Delta(finish_reason="stop", usage=Usage(tokens_in=len(text) // 4 + 1, tokens_out=len(text) // 4 + 1))


class Collector:
    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                outer.bodies.append(self.rfile.read(int(self.headers.get("content-length", 0))))
                self.send_response(200)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def corpus() -> tuple[list[str], set[str]]:
    texts, values = [], set()
    for line in CORPUS.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        texts.append(row["text"])
        values.update(row["text"][a:b] for a, b, _kind in row["spans"])
    return texts, values


def leaks(blob: bytes, values: set[str]) -> list[str]:
    return sorted(v for v in values if v.encode("utf-8") in blob)


def test_no_raw_pii_anywhere(tmp_path, caplog, capfd):
    caplog.set_level("DEBUG")
    texts, values = corpus()
    assert len(texts) == 600 and len(values) > 600
    collector = Collector()
    try:
        toml = TOML + f'\n[observe.otlp]\nendpoint = "{collector.url}"\n'
        root = write_app(tmp_path / "proj", toml, ROUTES)
        app = Epigram(root, profile="test")
        assert app.config.storage.log_prompts == "redacted"  # the default
        with TestClient(app.asgi()) as client:
            app.registry.override("fast", EchoModel("fast", app.config.models["fast"]))
            raw, _ = client.portal.call(create_key, app.store, "acme", "api", "default")
            auth = {"Authorization": f"Bearer {raw}"}
            for i, text in enumerate(texts):
                r = client.post("/chat", json={"messages": [{"role": "user", "content": text}]}, headers=auth)
                # the caller still gets the echo, provider keys masked by the default output guard
                echo = pii.redact(text, ["secret"])[0]
                streamed = "".join(d["text"] for e, d in parse_sse(r.text) if e == "delta")
                assert r.status_code == 200 and streamed == echo, r.text
                r = client.post("/gen", json={"prompt": text, "stream": False}, headers=auth)
                assert r.status_code == 200, r.text
                if i % 4 == 0:  # embed and plain on a quarter of the corpus keep the run short
                    assert client.post("/emb", json={"input": [text]}, headers=auth).status_code == 200
                    assert client.post("/plain", json={"text": text}, headers=auth).status_code == 200
            client.portal.call(app.sink.flush)
            ctx = tools.Context(root=root, profile="test")
            mcp_out = json.dumps([
                tools.BY_NAME["epigram_logs"].run(ctx, {"limit": 200}),
                tools.BY_NAME["epigram_traces"].run(ctx, {}),
            ])
            assert "<EMAIL>" in mcp_out  # redacted text is there, so the scan below is not vacuous
        assert collector.bodies, "OTLP export did not run (flushed at shutdown)"
    finally:
        collector.close()

    data_dir = root / "epigram-data"
    files = [p for p in data_dir.rglob("*") if p.is_file()]
    assert any(p.suffix == ".evlog" for p in files) and any(p.name == "metadata.db" for p in files)
    found = {p.relative_to(root).as_posix(): leaks(p.read_bytes(), values) for p in files}
    assert {k: v[:3] for k, v in found.items() if v} == {}, "raw PII in epigram-data"
    out, err = capfd.readouterr()
    places = {
        "logs": "\n".join(r.getMessage() for r in caplog.records).encode(),
        "stdout+stderr": (out + err).encode(),
        "otlp": b"".join(collector.bodies),
        "mcp": mcp_out.encode(),
    }
    assert {k: leaks(v, values)[:3] for k, v in places.items() if leaks(v, values)} == {}
    # the record carries counts by kind, never values
    assert b'"pii":{' in b"".join(p.read_bytes() for p in files if p.suffix == ".evlog")
