"""Model-gated tests: marked `model`, skipped unless EPIGRAM_TEST_MODEL points to a GGUF file.

Run them with `EPIGRAM_TEST_MODEL=/path/to/model.gguf pytest -m model`. Embedding tests also need EPIGRAM_TEST_EMBED_MODEL.
Tests that use the `guard_model` fixture need EPIGRAM_TEST_GUARD_MODEL (a Qwen3Guard-Gen GGUF file) instead.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "model: needs a GGUF model (EPIGRAM_TEST_MODEL); skipped otherwise")


def _env_file(var: str) -> Path | None:
    value = os.environ.get(var)
    return Path(value) if value and Path(value).is_file() else None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    here = Path(__file__).parent
    chat_model = _env_file("EPIGRAM_TEST_MODEL")
    for item in items:
        if here not in Path(item.fspath).parents:
            continue
        item.add_marker(pytest.mark.model)
        if "guard_model" in getattr(item, "fixturenames", ()):
            if _env_file("EPIGRAM_TEST_GUARD_MODEL") is None:
                item.add_marker(pytest.mark.skip(reason="EPIGRAM_TEST_GUARD_MODEL is not set to a GGUF file"))
            continue
        if chat_model is None:
            item.add_marker(pytest.mark.skip(reason="EPIGRAM_TEST_MODEL is not set to a GGUF file"))


@pytest.fixture
def test_model() -> Path:
    path = _env_file("EPIGRAM_TEST_MODEL")
    assert path is not None
    return path


@pytest.fixture
def embed_model() -> Path:
    path = _env_file("EPIGRAM_TEST_EMBED_MODEL")
    if path is None:
        pytest.skip("EPIGRAM_TEST_EMBED_MODEL is not set to an embedding GGUF file")
    return path


@pytest.fixture
def guard_model() -> Path:
    path = _env_file("EPIGRAM_TEST_GUARD_MODEL")
    assert path is not None
    return path
