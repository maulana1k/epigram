"""Domain code is tested with a fake, without the app; the route is tested through the `client` fixture."""

import pytest
from app.adapters.tickets.fake import FakeTickets
from app.domain.support import escalate, subject_for

pytestmark = pytest.mark.anyio


def test_subject_is_the_first_line_cut_short():
    assert subject_for("Refund please\nOrder 12") == "Refund please"
    assert len(subject_for("x" * 100)) == 60
    assert subject_for("   ") == "Support question"


async def test_escalate_opens_a_ticket():
    tickets = FakeTickets()
    assert await escalate(tickets, "Refund please") == "T-1"
    assert tickets.opened == [("Refund please", "Refund please")]


async def test_escalate_route(client):
    resp = await client.post("/escalate", json={"question": "Where is my order?"})
    assert resp.status_code == 200
    assert resp.json() == {"ticket": "T-1"}
