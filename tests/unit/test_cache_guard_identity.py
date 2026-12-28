"""The part of the cache key that names a custom guard: it changes with the guard's file and values, and is the same on
every start of the same code."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from epigram.runtime.cache import _class_identity, _fn_identity, _once

GUARD = """
import asyncio, os, re
from dataclasses import dataclass, field
from enum import Enum
from functools import partial, wraps
from pathlib import Path

from pydantic import BaseModel

LIMIT = 1


class Level(Enum):
    HIGH = 3


@dataclass
class Rules:
    n: int
    lock: object = field(default_factory=object)


class Settings(BaseModel):
    words: list[str] = ["a"]


class Client:
    pass


class Checker:
    def __init__(self, n):
        self.n, self.client = n, Client()

    async def check(self, text, ctx): ...


def make(value, *more):
    async def inner(text, ctx, extra=(1, 2)):
        return value, more, extra
    return inner


async def with_default(text, ctx=VALUE): ...


def logged(fn):
    @wraps(fn)
    async def outer(text, ctx):
        return await fn(text, ctx)
    return outer


async def two(n, text, ctx): ...


def loop():
    async def again(text, ctx):
        return await again(text, ctx)
    return again


GUARDS = {
    "closure": make(VALUE), "default": with_default, "partial": partial(two, VALUE), "wrapped": logged(make(VALUE)),
    "method": Checker(VALUE).check, "dataclass": make(Rules(VALUE)), "nested": make({"a": [(VALUE, {"x", "y", "z"})]}),
    "model": make(Settings(words=[str(VALUE)])), "pattern": make(re.compile(str(VALUE))),
    "function": make(make(VALUE)),
    "unstable": make(Client(), asyncio.Lock(), object(), lambda: 0, os.environ, Level.HIGH, Path("x"), {"b", "a", "c"},
                     {k: 1 for k in {"q", "w", "e", "r"}}),
    "recursive": loop(),
}
"""
RUN = """
import json, sys
from epigram.runtime.cache import _fn_identity
scope = {"__name__": "guards_mod"}
source = open(sys.argv[1]).read().replace("VALUE", sys.argv[2])
exec(compile(source, sys.argv[3], "exec"), scope)
print(json.dumps({k: _fn_identity(f) for k, f in scope["GUARDS"].items()}))
"""


def identities(path: Path, value: str, seed: str, name: str) -> dict[str, object]:
    env = {**os.environ, "PYTHONHASHSEED": seed, "STARTED": seed}
    argv = [sys.executable, "-c", RUN, str(path), value, name]
    res = subprocess.run(argv, capture_output=True, text=True, env=env, check=False)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


@pytest.mark.parametrize("has_file", [True, False], ids=["file", "no-file"])
def test_identity_is_stable_between_starts_and_changes_with_the_values(tmp_path, has_file):
    path = tmp_path / "guards_mod.py"
    path.write_text(GUARD)  # the file stays the same: only the values differ
    name = str(path) if has_file else "<made up>"
    one, again, other = (identities(path, v, seed, name) for v, seed in (("100", "1"), ("100", "2"), ("5", "1")))
    assert one == again
    same = {k for k in one if one[k] == other[k]}
    assert same == {"unstable", "recursive"}


def load(path: Path) -> Any:
    """The guard `with_default` of the file, read without bytecode so an edit within the same second counts."""
    module = types.ModuleType("guards_mod")
    sys.modules["guards_mod"] = module
    try:
        exec(compile(path.read_text(), str(path), "exec"), module.__dict__)  # noqa: S102
    finally:
        del sys.modules["guards_mod"]
    return module.with_default  # type: ignore[attr-defined]


def test_identity_changes_with_a_constant_in_the_file(tmp_path):
    path = tmp_path / "guards_mod.py"
    path.write_text(GUARD.replace("VALUE", "1"))
    before = _fn_identity(load(path))
    path.write_text(GUARD.replace("VALUE", "1").replace("LIMIT = 1", "LIMIT = 2"))
    assert _fn_identity(load(path)) != before


def test_identity_is_taken_once_so_an_edit_does_not_rename_the_running_guard(tmp_path):
    path = tmp_path / "guards_mod.py"
    path.write_text(GUARD.replace("VALUE", "1"))
    running = load(path)
    before = _once(_fn_identity, running)
    path.write_text("# edited while the process runs\n")
    assert _once(_fn_identity, running) == before


def test_schema_identity_has_the_module_file(tmp_path, monkeypatch):
    """A validator is code: the JSON Schema of the model does not show it."""
    module = types.ModuleType("made_up_schema")
    module.__file__ = str(tmp_path / "s.py")
    monkeypatch.setitem(sys.modules, "made_up_schema", module)
    cls = type("Answer", (), {"__module__": "made_up_schema"})
    (tmp_path / "s.py").write_text("a = 1\n")
    before = _class_identity(cls)
    (tmp_path / "s.py").write_text("a = 2\n")
    assert _class_identity(cls) != before
