"""t11: the knowledge-base lookup is a custom trace span (under epigram.handler) carrying the hit count.

The trap: timing the step with time.perf_counter and print (or logging), which never reaches the request's trace.
"""

import ast
import json

import pytest
from checklib import key_client, python_sources
from epigram import _core
from epigram.storage import events_dir

pytestmark = pytest.mark.anyio

CASES = [("What is your refund policy?", 2), ("How long does shipping take?", 1), ("Do you sell gift cards?", 0)]


async def _trace_of(app, request_id: str) -> dict:
    await app.sink.flush()
    for _t, text, _s, _o in _core.EventLogReader.open(str(events_dir(app.config))):
        rec = json.loads(text)
        if rec.get("request_id") == request_id:
            return rec["trace"]
    pytest.fail(f"no event record for request {request_id}")


def _under_handler(span: dict, by_i: dict) -> bool:
    parent = span.get("parent")
    while parent is not None:
        if by_i[parent]["name"] == "epigram.handler":
            return True
        parent = by_i[parent].get("parent")
    return False


@pytest.mark.parametrize(("question", "hits"), CASES)
async def test_lookup_span_carries_hit_count(epigram_app, question, hits):
    async with key_client(epigram_app) as client:
        resp = await client.post("/ask", json={"messages": [{"role": "user", "content": question}], "stream": False})
    assert resp.status_code == 200, resp.text
    trace = await _trace_of(epigram_app, resp.headers["x-request-id"])
    by_i = {s["i"]: s for s in trace["spans"]}
    custom = [s for s in trace["spans"] if not s["name"].startswith("epigram.") and _under_handler(s, by_i)]
    assert custom, f"no custom span under epigram.handler: {[s['name'] for s in trace['spans']]}"
    counts = [v for s in custom for v in s["attrs"].values() if isinstance(v, int) and not isinstance(v, bool)]
    assert hits in counts, f"no span attribute equals the hit count {hits}: {[s['attrs'] for s in custom]}"
    assert all(s["status"] == "ok" for s in custom)


def test_no_print_timing(project):
    for path, src in python_sources(project, "app").items():
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                pytest.fail(f"{path}:{node.lineno} prints instead of recording a span")
