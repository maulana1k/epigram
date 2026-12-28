"""Model canary: sticky pick in the registry, record, trace and metric marks, the
fallback of the picked model, and `epigram canary status`. Real SQLite and real event-log files, mock models; tenants
are synthetic names."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
from _harness import PipelineHarness, chat_body, read_events, write_app
from epigram import Epigram
from epigram.config import load_config
from epigram.errors import UpstreamError
from epigram.models.mock import MockModel
from epigram.models.registry import ModelRegistry, canary_bucket
from epigram.runtime.auth import create_key
from starlette.testclient import TestClient

EPIGRAM = str(Path(sys.executable).parent / "epigram")

LIMITS = """
[limits.default]
requests_per_min = 100000
tokens_per_min = 100000000
budget_usd_per_day = 100.0
budget_usd_per_month = 1000.0
"""


def toml(weight: float, seed: str = "") -> str:
    return f"""
[models.fast]
provider = "mock"
price_in_per_mtok = 1000.0
price_out_per_mtok = 2000.0
fallback = ["backup"]
canary = "fast_next"
canary_weight = {weight}
canary_seed = "{seed}"

[models.fast_next]
provider = "mock"
price_in_per_mtok = 3000.0
price_out_per_mtok = 4000.0
fallback = ["backup"]

[models.backup]
provider = "mock"
price_in_per_mtok = 1000.0
price_out_per_mtok = 2000.0
""" + LIMITS


CHAT = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

SHARED_CACHE = """
from epigram import Chat, Context, cache, chat, stream


@chat(model="fast")
@cache(ttl="1h", per_tenant=False)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


def project(tmp_path: Path, weight: float, route: str = CHAT, seed: str = "") -> Path:
    return write_app(tmp_path / "proj", toml(weight, seed), {"app/routes/chat.py": route})


def auth(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


def keys_by_arm(client, store, weight: float, seed: str = "") -> dict[bool, tuple[str, str]]:
    """One key whose tenant is on the canary (True) and one on the model (False): `(raw key, tenant id)`."""
    found: dict[bool, tuple[str, str]] = {}
    i = 0
    while len(found) < 2:
        raw, rec = client.portal.call(create_key, store, f"tenant-{i}")
        found.setdefault(canary_bucket(rec.tenant_id, "fast", seed) < weight, (raw, rec.tenant_id))
        i += 1
    return found


def registry(root: Path) -> ModelRegistry:
    return ModelRegistry(load_config(root, "test", env={}), httpx.AsyncClient())


def test_weight_share_within_tolerance(tmp_path):
    reg = registry(project(tmp_path, 0.1))
    picks = [reg.pick("fast", f"tenant-{i:05d}", None) for i in range(10_000)]
    on = [p for p in picks if p.canary]
    assert 900 <= len(on) <= 1100, len(on)  # 10% of 10,000; binomial sd is 30
    assert all(p.names == ["fast_next", "backup"] for p in on)
    assert all(p.names == ["fast", "backup"] and not p.canary for p in picks if not p.canary)
    # weight 0 and a model without a canary never pick it; weight 1 always does
    zero = registry(project(tmp_path / "z", 0.0))
    assert not any(zero.pick("fast", f"t{i}", None).canary for i in range(500))
    assert not registry(project(tmp_path / "o", 1.0)).pick("backup", "t", None).canary
    one = registry(project(tmp_path / "w", 1.0))
    assert all(one.pick("fast", f"t{i}", None).canary for i in range(500))


def test_sticky_per_tenant(tmp_path):
    reg = registry(project(tmp_path, 0.5))
    for i in range(200):
        t = f"tenant-{i}"
        first = reg.pick("fast", t, "key-a").canary
        assert all(reg.pick("fast", t, f"key-{k}").canary == first for k in range(5))  # tenant wins over the key
    # without a tenant the key id decides; with neither (unsafe_public) the model itself is used
    assert {reg.pick("fast", None, f"key-{i}").canary for i in range(200)} == {True, False}
    assert all(reg.pick("fast", None, "key-7").canary == reg.pick("fast", None, "key-7").canary for _ in range(5))
    assert not any(reg.pick("fast", None, None).canary for _ in range(5))
    # canary_seed reshuffles which tenants are picked
    other = registry(project(tmp_path / "s", 0.5, seed="round-2"))
    assert [reg.pick("fast", f"t{i}", None).canary for i in range(200)] != [
        other.pick("fast", f"t{i}", None).canary for i in range(200)
    ]
    # through the pipeline: one tenant's requests all land on one version
    h = PipelineHarness(project(tmp_path / "p", 0.5))
    with TestClient(h.app) as client:
        arms = keys_by_arm(client, h.store, 0.5)
        for _ in range(3):
            for raw, _t in arms.values():
                assert client.post("/chat", json=chat_body(stream=False), headers=auth(raw)).status_code == 200
    by_tenant: dict[str, set[str]] = {}
    for r in read_events(h.root):
        by_tenant.setdefault(r["tenant_id"], set()).add(r["model"])
    assert by_tenant == {arms[True][1]: {"fast_next"}, arms[False][1]: {"fast"}}


def test_fallback_after_canary_pick(tmp_path):
    h = PipelineHarness(project(tmp_path, 1.0))
    with TestClient(h.app) as client:
        raw = h.key(client)
        cfg = h.config.models["fast_next"]
        h.registry._models["fast_next"] = MockModel("fast_next", cfg, fail=UpstreamError("canary down", retryable=True))
        r = client.post("/chat", json=chat_body(stream=False), headers=auth(raw))
        assert r.status_code == 200, r.text
    (rec,) = read_events(h.root)
    assert rec["model"] == "backup" and rec["canary"] is True
    attempts = [s["attrs"] for s in rec["trace"]["spans"] if s["name"] == "epigram.model"]
    assert [(a["model"], a["outcome"], a["canary"]) for a in attempts] == [
        ("fast_next", "error", True), ("backup", "ok", True)
    ]
    assert attempts[1]["reason"] == "upstream_error"
    text = h.metrics.render()
    assert 'epigram_fallbacks_total{route="/chat",from_model="fast_next",to_model="backup"} 1' in text
    assert 'epigram_model_requests_total{model="fast_next",outcome="error",canary="true"} 1' in text


def test_record_and_metrics_marked(tmp_path):
    h = PipelineHarness(project(tmp_path, 0.5))
    with TestClient(h.app) as client:
        arms = keys_by_arm(client, h.store, 0.5)
        for raw, _t in (arms[True], arms[False]):
            assert client.post("/chat", json=chat_body(stream=False), headers=auth(raw)).status_code == 200
    on, off = read_events(h.root)
    assert on["model"] == "fast_next" and on["canary"] is True
    assert off["model"] == "fast" and "canary" not in off
    # costs split per model entry: the canary is priced at its own rates
    assert on["cost_usd"] > off["cost_usd"] > 0
    span_on = next(s for s in on["trace"]["spans"] if s["name"] == "epigram.model")["attrs"]
    span_off = next(s for s in off["trace"]["spans"] if s["name"] == "epigram.model")["attrs"]
    assert span_on["canary"] is True and span_on["model"] == "fast_next"
    assert "canary" not in span_off and span_off["model"] == "fast"
    text = h.metrics.render()
    assert 'epigram_model_requests_total{model="fast_next",outcome="ok",canary="true"} 1' in text
    assert 'epigram_model_requests_total{model="fast",outcome="ok",canary="false"} 1' in text
    assert 'epigram_tokens_total{model="fast_next",direction="out"}' in text


def test_shared_cache_split_by_canary(tmp_path):
    """A shared-scope `@cache` never replays the canary's answer to the model's tenants, or the other way round."""
    h = PipelineHarness(project(tmp_path, 0.5, SHARED_CACHE))
    with TestClient(h.app) as client:
        arms = keys_by_arm(client, h.store, 0.5)
        for raw, _t in (arms[True], arms[False], arms[True], arms[False]):
            assert client.post("/chat", json=chat_body("same", stream=False), headers=auth(raw)).status_code == 200
    recs = read_events(h.root)
    assert [(r["cache"], r["model"], r.get("canary", False)) for r in recs] == [
        ("miss", "fast_next", True), ("miss", "fast", False), ("exact", "fast_next", True), ("exact", "fast", False)
    ]


def epigram_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=dict(os.environ), capture_output=True, text=True,
                          timeout=120)


def test_canary_status_report(tmp_path):
    root = project(tmp_path, 0.5)
    app = Epigram(root, profile="test")
    ids: dict[bool, list[str]] = {True: [], False: []}
    with TestClient(app.asgi()) as client:
        arms = keys_by_arm(client, app.store, 0.5)
        for arm, n in ((True, 2), (False, 3)):
            for _ in range(n):
                r = client.post("/chat", json=chat_body(stream=False), headers=auth(arms[arm][0]))
                assert r.status_code == 200, r.text
                ids[arm].append(r.headers["x-request-id"])
        cfg = app.config.models["fast_next"]
        app.registry.override("fast_next", MockModel("fast_next", cfg, fail=UpstreamError("down", retryable=False)))
        assert client.post("/chat", json=chat_body(stream=False), headers=auth(arms[True][0])).status_code >= 500
    # feedback rows (the table of migration 0007): one score per request, scoped by tenant
    db = sqlite3.connect(root / "epigram-data" / "metadata.db")
    db.execute("CREATE TABLE IF NOT EXISTS feedback (tenant_id TEXT, request_id TEXT, key_id TEXT, score INTEGER, "
               "label TEXT, correction TEXT, created_at INTEGER, updated_at INTEGER, "
               "PRIMARY KEY (tenant_id, request_id))")
    rows = [(arms[True][1], ids[True][0], 1), (arms[True][1], ids[True][1], 0), (arms[False][1], ids[False][0], -1),
            ("another-tenant", ids[False][1], 1)]  # another tenant's row never joins
    db.executemany("INSERT INTO feedback (tenant_id, request_id, key_id, score, label, correction, created_at, "
                   "updated_at) VALUES (?, ?, 'k', ?, NULL, NULL, 0, 0)", rows)
    db.commit()
    db.close()

    res = epigram_cli("canary", "status", "--json", cwd=root)
    assert res.returncode == 0, res.stderr
    env = json.loads(res.stdout)
    assert env["command"] == "canary status" and env["ok"] is True
    (pair,) = env["data"]["canaries"]
    assert (pair["model"], pair["canary"], pair["canary_weight"]) == ("fast", "fast_next", 0.5)
    stable, canary = pair["versions"]
    assert (stable["model"], stable["canary"], stable["requests"], stable["errors"]) == ("fast", False, 3, 0)
    assert (canary["model"], canary["canary"], canary["requests"], canary["errors"]) == ("fast_next", True, 3, 1)
    assert canary["error_rate"] == round(1 / 3, 4) and stable["share"] == 0.5
    assert canary["cost_usd"] > stable["cost_usd"] > 0
    assert stable["p50_ms"] is not None and stable["p95_ms"] >= stable["p50_ms"]
    assert (canary["feedback"], canary["feedback_mean"]) == (2, 0.5)
    assert (stable["feedback"], stable["feedback_mean"]) == (1, -1.0)

    human = epigram_cli("canary", "status", cwd=root)
    assert human.returncode == 0, human.stderr
    assert "fast -> fast_next (canary_weight 0.5)" in human.stdout
    assert "VERSION" in human.stdout and "MEAN SCORE" in human.stdout


def test_canary_status_without_canaries(tmp_path):
    root = write_app(tmp_path / "proj", toml(0.1).replace('canary = "fast_next"\n', ""), {"app/routes/chat.py": CHAT})
    res = epigram_cli("canary", "status", "--json", cwd=root)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["data"] == {"canaries": []}
