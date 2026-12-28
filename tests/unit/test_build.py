import sys

import epigram._core
from epigram import _version


def test_core_module_imports() -> None:
    assert epigram._core.version() == _version.__version__


def test_llama_linked() -> None:
    info = epigram._core.llama_system_info()
    assert info
    if sys.platform == "darwin":
        # llama.cpp labels the Metal backend "MTL" in its system info string.
        assert "METAL" in info or "Metal" in info or "MTL" in info
