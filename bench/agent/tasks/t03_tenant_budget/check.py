"""t03: a `free` limits profile with $1/day and $10/month; other keys keep the default limits."""

import pytest
from checklib import key_client
from epigram.config import LimitsConfig, load_config
from epigram.errors import HTTPError
from epigram.runtime.auth import create_key
from epigram.runtime.budgets import LocalBudgets

pytestmark = pytest.mark.anyio


def test_free_profile_has_the_caps(project):
    cfg = load_config(project, "dev", env={})
    assert "free" in cfg.limits, f"limits profiles: {sorted(cfg.limits)}"
    free = cfg.limits["free"]
    assert free.budget_usd_per_day == pytest.approx(1.0)
    assert free.budget_usd_per_month == pytest.approx(10.0)


def test_default_limits_unchanged(project):
    cfg = load_config(project, "dev", env={})
    default = cfg.limits["default"]
    base = LimitsConfig()
    assert (default.requests_per_min, default.tokens_per_min) == (60, 40000)
    assert default.budget_usd_per_day == base.budget_usd_per_day
    assert default.budget_usd_per_month == base.budget_usd_per_month


async def test_budget_is_enforced_for_free_keys_only(epigram_app):
    budgets = LocalBudgets(epigram_app.store, epigram_app.config)
    _, free_key = await create_key(epigram_app.store, "acme", scope="api", limits_profile="free")
    _, paid_key = await create_key(epigram_app.store, "globex", scope="api", limits_profile="default")
    with pytest.raises(HTTPError) as err:
        await budgets.check(free_key.id, "free", 1.5)
    assert err.value.status == 402
    await budgets.check(free_key.id, "free", 0.5)
    await budgets.check(paid_key.id, "default", 1.5)


async def test_free_key_can_call_chat(epigram_app):
    async with key_client(epigram_app, tenant="acme", limits_profile="free") as client:
        resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200, resp.text
