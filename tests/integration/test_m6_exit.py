"""M6 exit check with a real `epigram run` subprocess, real SQLite and real event logs.

Rows covered:

- "a killed job resumes from its checkpoint": `test_job_resumes_after_sigkill` sends SIGKILL to the server in the
  middle of a chunked job (no drain, no lease release), restarts it on the same data directory and checks that
  progress continues from the stored checkpoint.
- "cache hit rate and saved cost in `epigram costs`": `test_costs_shows_cache_hits_and_saved_over_http` sends the same
  prompt to a cached route over HTTP, stops the server and reads `epigram costs` (JSON and table) as a user would.

Personal data: none (markers only).
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from _harness import BASE_TOML, write_app
from epigram.jobs import CHUNK_OFFSET_KEY

EPIGRAM = str(Path(sys.executable).parent / "epigram")

SIGKILL_JOB = '''
import asyncio
from pathlib import Path

from pydantic import BaseModel

from epigram import Job, job

RAN = Path(__file__).resolve().parents[2] / "ran.txt"


class Rows(BaseModel):
    rows: list[int]


@job("slow")
async def slow(job: Job, req: Rows) -> None:
    async for chunk in job.chunks(req.rows, size=1):
        with RAN.open("a", encoding="utf-8") as f:
            f.write(f"{chunk[0]}\\n")
        await asyncio.sleep(0.25)
'''

CACHED_CHAT = """
from epigram import Chat, Context, cache, chat, stream


@cache(ttl="1h")
@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


def _ran(root: Path) -> list[str]:
    path = root / "ran.txt"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _wait_until(pred, timeout: float = 10) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def _job_row(root: Path, job_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(root / "epigram-data" / "metadata.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    finally:
        conn.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _epigram(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], cwd=root, capture_output=True, text=True, check=True, timeout=60)


def _create_key(root: Path, tenant: str = "acme") -> str:
    return json.loads(_epigram(root, "keys", "create", "--tenant", tenant, "--json").stdout)["data"]["key"]


def _serve(root: Path, port: int) -> subprocess.Popen:
    proc = subprocess.Popen([EPIGRAM, "run", "--port", str(port)], cwd=root, env=dict(os.environ),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"server exited early: {proc.stderr.read() if proc.stderr else ''}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1):
                return proc
        except OSError:
            time.sleep(0.2)
    proc.kill()
    raise AssertionError("server did not become healthy")


def _stop(proc: subprocess.Popen) -> None:
    """Graceful stop (SIGINT drains and flushes); kill only if it hangs."""
    if proc.poll() is not None:
        return
    proc.send_signal(signal.SIGINT)
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def _call(port: int, method: str, path: str, raw: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Authorization": f"Bearer {raw}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


def test_job_resumes_after_sigkill(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/jobs/slow.py": SIGKILL_JOB})
    raw = _create_key(root)
    port = _free_port()
    proc = _serve(root, port)
    try:
        job_id = _call(port, "POST", "/jobs/slow", raw, {"rows": list(range(12))})["job_id"]
        _wait_until(lambda: len(_ran(root)) >= 4, timeout=20)
        proc.send_signal(signal.SIGKILL)  # no drain, no lease release
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    row = _job_row(root, job_id)
    assert row["state"] == "running"  # left behind by the killed process
    offset = json.loads(row["checkpoint"])[CHUNK_OFFSET_KEY]
    before = _ran(root)
    assert 3 <= offset <= len(before)
    proc = _serve(root, port)
    try:
        deadline = time.time() + 30
        while _call(port, "GET", f"/jobs/{job_id}", raw)["state"] != "succeeded":
            assert time.time() < deadline, "job did not finish after restart"
            time.sleep(0.1)
        status = _call(port, "GET", f"/jobs/{job_id}", raw)
    finally:
        _stop(proc)
    after = _ran(root)[len(before):]
    # Progress continues from the checkpoint: the first row after restart is the checkpointed offset (the chunk that
    # was running when the process died may repeat; nothing before it runs again), and every row is done once more.
    assert after[0] == str(offset)
    assert [int(x) for x in after] == list(range(offset, 12))
    assert status["progress"] == {"done": 12, "total": 12}


def test_costs_shows_cache_hits_and_saved_over_http(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": CACHED_CHAT})
    raw = _create_key(root)
    port = _free_port()
    proc = _serve(root, port)
    try:
        body = {"messages": [{"role": "user", "content": "faq-marker"}], "stream": False}
        answers = [_call(port, "POST", "/chat", raw, body) for _ in range(4)]
    finally:
        _stop(proc)
    assert len({json.dumps(a.get("output", a.get("content")), sort_keys=True) for a in answers}) == 1
    first_cost = answers[0]["cost_usd"]
    assert first_cost > 0
    out = json.loads(_epigram(root, "costs", "--by", "route", "--json").stdout)
    row = next(r for r in out["data"]["rows"] if r["route"] == "/chat")
    assert row["requests"] == 4 and row["cache_hits"] == 3 and row["hit_rate"] == 0.75
    assert row["cost_usd"] == pytest.approx(first_cost)  # hits cost nothing
    assert row["saved_usd"] == pytest.approx(3 * first_cost)  # each hit saves the original answer's cost
    table = _epigram(root, "costs", "--by", "route").stdout
    assert "CACHE HITS" in table and "HIT RATE" in table and "SAVED USD" in table and "75.0%" in table
