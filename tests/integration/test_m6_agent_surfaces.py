"""M6 agent surfaces: `epigram generate job` (CLI and the `epigram_generate` MCP tool) and the read-only `epigram_jobs`
MCP tool. The generated job file is discovered and run by a real server under a test client. Real SQLite; no network."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from _harness import BASE_TOML, write_app
from epigram.app import Epigram
from epigram.cli._common import CliError
from epigram.cli.cmd_generate import plan_job, plan_tool
from epigram.mcp import tools
from starlette.testclient import TestClient
from test_jobs import auth, key, wait_state

EPIGRAM = str(Path(sys.executable).parent / "epigram")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return write_app(tmp_path / "proj", BASE_TOML, {})


def test_generate_job_dry_run_and_write(root):
    res = subprocess.run([EPIGRAM, "--root", str(root), "--json", "generate", "job", "embed-docs", "--dry-run"],
                         check=False, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)["data"]
    assert data["dry_run"] is True and data["file"] == "app/jobs/embed_docs.py" and data["path"] == "/jobs/embed-docs"
    assert not (root / "app/jobs/embed_docs.py").exists()
    res = subprocess.run([EPIGRAM, "--root", str(root), "generate", "job", "embed-docs"],
                         check=False, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    text = (root / "app/jobs/embed_docs.py").read_text(encoding="utf-8")
    assert '@job("embed-docs"' in text and "class EmbedDocs(BaseModel)" in text and "job.chunks(" in text
    again = subprocess.run([EPIGRAM, "--root", str(root), "generate", "job", "embed-docs"],
                           check=False, capture_output=True, text=True, timeout=120)
    assert again.returncode == 1 and "already exists" in again.stderr


def test_generated_job_is_discovered_and_runs(root):
    target, text, _ = plan_job(root, "embed-docs")
    target.parent.mkdir(parents=True)
    target.write_text(text, encoding="utf-8")
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        res = client.post("/jobs/embed-docs", json={"items": ["a", "b", "c"]}, headers=auth(raw))
        assert res.status_code == 202, res.text
        done = wait_state(client, raw, res.json()["job_id"], {"succeeded"})
        assert done["progress"] == {"done": 3, "total": 3}


def test_generate_job_refusals(root):
    for bad in ("1abc", "has space", "x" * 65, "../up", ""):
        with pytest.raises(CliError, match="invalid job name"):
            plan_job(root, bad)
    target, text, _ = plan_job(root, "sync_all")
    target.parent.mkdir(parents=True)
    target.write_text(text, encoding="utf-8")
    other = root / "app/jobs/other.py"
    other.write_text(text, encoding="utf-8")  # same job name in a second file
    with pytest.raises(CliError, match="already exists"):
        plan_job(root, "sync_all")


def test_mcp_generate_job(root):
    out = tools.epigram_generate(tools.Context(root), {"kind": "job", "name": "embed-docs"})
    assert out["dry_run"] is True and out["files"][0]["path"] == "app/jobs/embed_docs.py"
    assert not (root / "app/jobs").exists()


def test_mcp_generate_tool(root):
    ctx, args = tools.Context(root), {"kind": "tool", "name": "find-order"}
    schema = next(t for t in tools.TOOLS if t.name == "epigram_generate").input_schema
    assert "tool" in schema["properties"]["kind"]["enum"]
    out = tools.epigram_generate(ctx, args)
    assert out["dry_run"] is True and out["function"] == "find_order"
    assert out["files"] == [{"path": "app/tools/find_order.py", "content": plan_tool(root, "find-order")[1]}]
    assert not (root / "app/tools").exists()
    tools.epigram_generate(ctx, {**args, "dry_run": False})
    assert (root / "app/tools/find_order.py").read_text(encoding="utf-8") == out["files"][0]["content"]
    with pytest.raises(tools.ToolError, match="already exists"):
        tools.epigram_generate(ctx, args)
    with pytest.raises(tools.ToolError, match="invalid tool name"):
        tools.epigram_generate(ctx, {**args, "name": "class"})


def test_mcp_epigram_jobs(root):
    from test_jobs import JOBS

    (root / "app/jobs").mkdir(parents=True)
    (root / "app/jobs/work.py").write_text(JOBS, encoding="utf-8")
    ctx = tools.Context(root, "test")
    assert tools.epigram_jobs(ctx, {}) == {"jobs": []}
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        job_id = client.post("/jobs/count", json={"items": [4242, 2]}, headers=auth(raw)).json()["job_id"]
        wait_state(client, raw, job_id, {"succeeded"})
    out = tools.epigram_jobs(ctx, {})
    assert [j["job_id"] for j in out["jobs"]] == [job_id] and out["jobs"][0]["state"] == "succeeded"
    one = tools.epigram_jobs(ctx, {"job_id": job_id})["job"]
    assert one["progress"] == {"done": 2, "total": 2} and "payload" not in one and "4242" not in json.dumps(out)
    assert tools.epigram_jobs(ctx, {"state": "failed"})["jobs"] == []
    with pytest.raises(tools.ToolError, match="no job"):
        tools.epigram_jobs(ctx, {"job_id": "f" * 32})
    with pytest.raises(tools.ToolError, match="state"):
        tools.epigram_jobs(ctx, {"state": "bogus"})


def test_epigram_jobs_listed_read_only():
    tool = tools.BY_NAME["epigram_jobs"]
    assert tool.writes is False and "payload" in tool.description
