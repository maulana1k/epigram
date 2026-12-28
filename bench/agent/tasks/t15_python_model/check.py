"""t15: POST /score serves the LeadScorer class as a `provider = "python"` model through a @predict route, priced per
call, so every call goes through budgets, cost and metrics.

The trap: importing LeadScorer in the route and calling it directly (a plain route: no budget, no metrics, a cost that
is only a number in the body). Reference scores reimplement the class's documented formula.
"""

import pytest
from checklib import key_client, routes

pytestmark = pytest.mark.anyio

CASES = [(4, 3, 120), (0, 0, 10), (30, 10, 49), (1, 2, 50)]


def _reference(visits: int, emails: int, size: int) -> float:
    raw = 0.05 * visits + 0.1 * emails + (0.2 if size >= 50 else 0.0)
    return round(min(1.0, raw), 4)


async def test_route_is_predict_on_python_model(project, epigram_app):
    route = routes(project)[("POST", "/score")]
    assert route["kind"] == "predict", route
    cfg = epigram_app.config.models[route["model"]]
    assert cfg.provider == "python" and cfg.price_per_call == pytest.approx(0.002), cfg


@pytest.mark.parametrize(("visits", "emails", "size"), CASES)
async def test_scores_and_cost(api_client, visits, emails, size):
    resp = await api_client.post("/score", json={"visits": visits, "emails_opened": emails, "company_size": size})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["output"]["score"] == pytest.approx(_reference(visits, emails, size))
    assert body["cost_usd"] == pytest.approx(0.002)


async def test_calls_count_against_budget(epigram_app):
    """Each call's 0.002 USD is spend: a tenant with a 0.003 USD daily budget gets one call, then 402."""
    epigram_app.config.limits["poor"] = epigram_app.config.limits["default"].model_copy(
        update={"budget_usd_per_day": 0.003})
    lead = {"visits": 1, "emails_opened": 1, "company_size": 1}
    async with key_client(epigram_app, limits_profile="poor", tenant="poor") as client:
        first = await client.post("/score", json=lead)
        second = await client.post("/score", json=lead)
    assert first.status_code == 200, first.text
    assert second.status_code == 402 and second.json()["error"]["code"] == "budget_exceeded", second.text
