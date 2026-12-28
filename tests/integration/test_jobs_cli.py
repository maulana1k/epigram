"""`epigram jobs list|show|cancel` against a real project database while a server runs (SQLite WAL), and that no
output holds a job payload."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from _harness import BASE_TOML, write_app
from epigram.app import Epigram
from epigram.cli.main import main
from starlette.testclient import TestClient
from test_jobs import JOBS, auth, key, ran, wait_state, wait_until

PAYLOAD_MARKER = 7654321


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return write_app(tmp_path / "proj", BASE_TOML, {"app/jobs/work.py": JOBS})


def cli(root: Path, capsys, *args: str) -> tuple[int, dict | str]:
    capsys.readouterr()
    code = main(["--root", str(root), "--profile", "test", *args])
    out = capsys.readouterr().out
    return code, (json.loads(out)["data"] if "--json" in args and out.strip().startswith("{") else out)


def test_list_show_cancel(root, capsys):
    app = Epigram(root, profile="test")
    with TestClient(app.asgi()) as client:
        raw = key(client, app)
        done_id = client.post("/jobs/count", json={"items": [1, 2, 3]}, headers=auth(raw)).json()["job_id"]
        wait_state(client, raw, done_id, {"succeeded"})
        slow_id = client.post("/jobs/count", json={"items": [PAYLOAD_MARKER, *range(30)], "delay": 0.2},
                              headers=auth(raw)).json()["job_id"]
        wait_until(lambda: len(ran(root)) >= 3)

        code, data = cli(root, capsys, "jobs", "list", "--json")
        assert code == 0 and {j["job_id"] for j in data["jobs"]} == {done_id, slow_id}
        assert all(j["tenant"] == "acme" for j in data["jobs"])
        code, data = cli(root, capsys, "jobs", "list", "--state", "succeeded", "--json")
        assert [j["job_id"] for j in data["jobs"]] == [done_id]
        code, text = cli(root, capsys, "jobs", "list", "--name", "count", "--tenant", "acme")
        assert code == 0 and done_id in text and "PROGRESS" in text
        assert cli(root, capsys, "jobs", "list", "--name", "nope", "--json")[1] == {"jobs": []}

        code, data = cli(root, capsys, "jobs", "show", done_id, "--json")
        assert code == 0 and data["state"] == "succeeded" and data["progress"] == {"done": 3, "total": 3}
        assert data["webhook_delivery"] is None and "payload" not in data and "checkpoint" not in data
        assert cli(root, capsys, "jobs", "show", "f" * 32)[0] == 1

        code, data = cli(root, capsys, "jobs", "cancel", slow_id, "--json")
        assert code == 0 and data["cancelled"] is True and data["was"] == "running" and data["state"] == "cancelled"
        client.portal.call(asyncio.sleep, 0.6)  # the runner sees the state at its next chunk
        assert wait_state(client, raw, slow_id, {"cancelled"})["finished_at"]
        assert app.jobs.active == 0
        total = len(ran(root))
        assert total < 15
        code, data = cli(root, capsys, "jobs", "cancel", done_id, "--json")  # finished: unchanged
        assert code == 0 and data["cancelled"] is False and data["state"] == "succeeded"
        code, text = cli(root, capsys, "jobs", "cancel", done_id)
        assert "already succeeded" in text
        assert cli(root, capsys, "jobs", "cancel", "0" * 32)[0] == 1

        everything = cli(root, capsys, "jobs", "list")[1] + cli(root, capsys, "jobs", "show", slow_id)[1]
        everything += cli(root, capsys, "jobs", "show", slow_id, "--json")[1]["state"]
        assert str(PAYLOAD_MARKER) not in everything


def test_no_database_lists_nothing(tmp_path, capsys):
    root = write_app(tmp_path / "empty", BASE_TOML, {})
    code, data = cli(root, capsys, "jobs", "list", "--json")
    assert code == 0 and data == {"jobs": []}
    assert cli(root, capsys, "jobs", "show", "a" * 32)[0] == 1
    assert cli(root, capsys, "jobs", "list", "--limit", "0")[0] == 2
