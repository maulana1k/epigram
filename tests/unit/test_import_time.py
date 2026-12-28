"""`import epigram` stays cheap: the public API is lazy (decision A12). What a route file imports stays light (A16)."""

from __future__ import annotations

import json
import subprocess
import sys

HEAVY = ["starlette", "uvicorn", "httpx", "sqlite3", "epigram._core", "pydantic", "asyncio", "epigram.app"]


def test_import_does_not_load_heavy_modules():
    code = "import sys, json, epigram; print(json.dumps(sorted(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    loaded = set(json.loads(out))
    # each entry is imported only on first use of the name that needs it (server, config, storage, C++ extension)
    bad = [m for m in HEAVY if m in loaded]
    assert not bad, f"import epigram loaded {bad}"


# A16: a route file imports these; config, storage, models, pydantic and the server load only at startup
ROUTE_IMPORT = "from epigram import chat, service, Context"
ROUTE_HEAVY = [*HEAVY, "epigram.config", "epigram.storage", "epigram.models", "epigram.types", "epigram.conventions.discovery"]


def test_route_file_import_does_not_load_heavy_modules():
    code = f"import sys, json; {ROUTE_IMPORT}; print(json.dumps(sorted(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    loaded = set(json.loads(out))
    bad = [m for m in ROUTE_HEAVY if m in loaded or any(k.startswith(m + ".") for k in loaded)]
    assert not bad, f"{ROUTE_IMPORT} loaded {bad}"


def test_public_names_resolve():
    import epigram

    for name in epigram.__all__:
        assert getattr(epigram, name) is not None
    ns: dict = {}
    exec("from epigram import *", ns)  # noqa: S102 - star-import check
    assert set(epigram.__all__) <= set(ns)
