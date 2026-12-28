import pytest

pytestmark = pytest.mark.anyio


async def test_the_live_prompt_asks_for_the_order_number(epigram_app):
    assert "order number" in epigram_app.prompts.resolve("support@v4").render()
