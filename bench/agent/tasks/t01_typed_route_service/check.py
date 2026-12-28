"""t01: POST /tickets/classify with a typed body, logic in a @service class."""

import pytest
from checklib import has_service_class, python_sources, routes

pytestmark = pytest.mark.anyio

CASES = [
    ({"subject": "Refund please", "body": "I was charged twice"}, "billing", "normal"),
    ({"subject": "URGENT: app crash", "body": "It crashes on start"}, "technical", "high"),
    ({"subject": "Question", "body": "Where is the invoice for May? This is urgent."}, "billing", "high"),
    ({"subject": "Hello", "body": "Just saying thanks"}, "other", "normal"),
    ({"subject": "Bug report", "body": "Payment page shows an error"}, "billing", "normal"),
]


def test_route_is_registered(project):
    assert ("POST", "/tickets/classify") in routes(project)


def test_logic_lives_in_a_service(project):
    services = {f: s for f, s in python_sources(project, "app/services").items() if not f.endswith("__init__.py")}
    assert any(has_service_class(src) for src in services.values()), "no @service class under app/services/"


@pytest.mark.parametrize(("body", "category", "priority"), CASES)
async def test_classifies(api_client, body, category, priority):
    resp = await api_client.post("/tickets/classify", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"category": category, "priority": priority}


async def test_body_is_validated(api_client):
    resp = await api_client.post("/tickets/classify", json={"subject": "only a subject"})
    assert resp.status_code == 422


async def test_requires_a_key(anon):
    resp = await anon.post("/tickets/classify", json={"subject": "a", "body": "b"})
    assert resp.status_code == 401
