import pytest

pytestmark = pytest.mark.anyio

BODY = {"messages": [{"role": "user", "content": "opening hours?"}], "stream": False}


async def test_repeated_question_is_served_from_the_cache(client, mock_model):
    model = mock_model("fast", ["Open", " 9 to 5"])
    calls = []
    real = model.stream

    def counting(*a, **kw):
        calls.append(1)
        return real(*a, **kw)

    model.stream = counting
    first = await client.post("/faq", json=BODY)
    second = await client.post("/faq", json=BODY)
    assert first.status_code == second.status_code == 200
    assert "Open 9 to 5" in first.text and "Open 9 to 5" in second.text
    assert len(calls) == 1, "the second, identical question must not call the model"
