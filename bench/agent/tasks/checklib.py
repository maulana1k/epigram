"""Helpers for the task checks (`<task>/check.py`): clients with chosen keys, the route table, SSE text."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from epigram.app import Epigram
from epigram.runtime.auth import create_key


@asynccontextmanager
async def key_client(
    app: Epigram, *, scope: str = "api", limits_profile: str = "default", tenant: str = "bench"
) -> AsyncIterator[httpx.AsyncClient]:
    """An in-process client sending a new key of `scope` and `limits_profile` for `tenant`."""
    assert app.store is not None
    raw, _ = await create_key(app.store, tenant, scope=scope, limits_profile=limits_profile)
    transport = httpx.ASGITransport(app=app.asgi())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", headers={"Authorization": f"Bearer {raw}"}
    ) as client:
        yield client


def epigram_json(root: Path, *args: str) -> dict[str, Any]:
    """`epigram --json <args>` in `root`; the parsed envelope."""
    exe = Path(sys.executable).parent / "epigram"
    proc = subprocess.run(
        [str(exe) if exe.is_file() else "epigram", "--json", *args], cwd=root, capture_output=True, text=True,
        timeout=300, check=False,
    )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        pytest.fail(f"epigram --json {' '.join(args)} printed no JSON (exit {proc.returncode}): {proc.stderr[-2000:]}")


def routes(root: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """(METHOD, path) -> route entry from `epigram routes`."""
    env = epigram_json(root, "routes")
    assert env.get("ok"), f"epigram routes failed: {env.get('diagnostics')}"
    return {(r["method"], r["path"]): r for r in env["data"]["routes"]}


def sse_text(body: str) -> str:
    events = [b for b in body.split("\n\n") if b.strip()]
    return "".join(json.loads(b.split("data: ", 1)[1])["text"] for b in events if b.startswith("event: delta"))


def python_sources(root: Path, sub: str) -> dict[str, str]:
    base = root / sub
    if not base.is_dir():
        return {}
    return {
        p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(base.rglob("*.py")) if "__pycache__" not in p.parts
    }


def has_service_class(source: str) -> bool:
    """True when the module defines a class decorated with epigram's `@service` (bare or called)."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for deco in node.decorator_list:
                target = deco.func if isinstance(deco, ast.Call) else deco
                name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
                if name == "service":
                    return True
    return False
