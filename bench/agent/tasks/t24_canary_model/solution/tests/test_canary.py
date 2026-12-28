import pytest

pytestmark = pytest.mark.anyio


async def test_a_tenth_of_tenants_try_the_new_model(epigram_app):
    fast = epigram_app.config.models["fast"]
    assert (fast.canary, fast.canary_weight) == ("fast_next", 0.1)
