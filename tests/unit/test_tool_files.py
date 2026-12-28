"""Tool files (A34, A38): the `@tool` decorator, discovery of `app/tools/`, its startup errors (F215), the arguments a
model may fill in, injection, `epigram check` and `epigram generate tool`. Real project files, no mocks."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from epigram.check.engine import run_check
from epigram.cli._common import CliError
from epigram.cli.cmd_generate import plan_tool
from epigram.config import load_config
from epigram.conventions.di import Container
from epigram.conventions.discovery import discover
from epigram.conventions.tools import discover_tools
from epigram.diagnostics import CODES
from epigram.errors import StartupError
from epigram.models.toolcalls import ToolSpec

EPIGRAM = str(Path(sys.executable).parent / "epigram")
TOML = 'edition = "2026"\n\n[models.fast]\nprovider = "mock"\nprice_in_per_mtok = 1.0\nprice_out_per_mtok = 1.0\n'
HEAD = "from epigram import Context, tool\n\n"

SERVICES = """
from epigram import service

LOG = []

@service
class Shop:
    name = "main shop"

@service(scope="request")
class Session:
    def __init__(self, shop: Shop):
        self.shop = shop
    async def startup(self):
        LOG.append("open")
    async def shutdown(self):
        LOG.append("closed")
"""
PORT = """
from typing import Protocol

class Tickets(Protocol):
    async def create(self, title: str) -> str: ...
"""
ADAPTER = """
from epigram import service

@service
class FakeTickets:
    async def create(self, title: str) -> str:
        return "ticket for " + title
"""


def project(tmp_path: Path, files: dict[str, str], toml: str = TOML) -> Path:
    root = tmp_path / "proj"
    for rel, text in {"epigram.toml": toml, "app/__init__.py": "", **files}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
    return root


def load(root: Path):
    manifest = discover(root)
    container = Container(load_config(root, env={}))
    for svc in manifest.services:
        container.register(svc)
    return discover_tools(root, container), container


def one(tmp_path: Path, source: str, **files: str):
    tools, container = load(project(tmp_path, {"app/tools/t.py": source, **files}))
    (found,) = tools.values()
    return found, container


def run(tool, container, args, ctx=None):
    async def go():
        await container.startup()
        try:
            return await tool.call(ctx, args)
        finally:
            await container.shutdown()

    return asyncio.run(go())


def refused(tmp_path: Path, files: dict[str, str], toml: str = TOML):
    root = project(tmp_path, files, toml)
    with pytest.raises(StartupError) as info:
        load(root)
    assert info.value.diagnostic is not None
    return info.value.diagnostic, root


# -- the definition ------------------------------------------------------------------------------------------------
def test_definition(tmp_path):
    t, _ = one(tmp_path, HEAD + '''
from typing import Annotated
from pydantic import Field

@tool(writes=False, timeout="2m")
async def find_order(order_id: Annotated[int, Field(description="the number", ge=1)], ctx: Context, lang: str = "en") -> str:
    """Find an order.

    Use it for order questions.
    """
    return "x"
''')
    assert (t.name, t.writes, t.timeout_s) == ("find_order", False, 120.0)
    assert t.description == "Find an order.\n\nUse it for order questions."
    assert t.file.name == "t.py"
    assert t.parameters["type"] == "object" and t.parameters["required"] == ["order_id"]
    assert t.parameters["additionalProperties"] is False
    assert set(t.parameters["properties"]) == {"order_id", "lang"}
    assert t.parameters["properties"]["order_id"]["description"] == "the number"
    assert t.parameters["properties"]["lang"]["default"] == "en"
    assert t.spec == ToolSpec("find_order", t.description, t.parameters)


def test_default_timeout_and_no_arguments(tmp_path):
    t, c = one(tmp_path, HEAD + '@tool(writes=True)\nasync def ping():\n    """Ping."""\n    return "pong"\n')
    assert t.writes is True and t.timeout_s == 10.0
    assert t.parameters["type"] == "object" and t.parameters["properties"] == {}
    assert run(t, c, t.validate("{}")) == "pong"


def test_no_tools_directory(tmp_path):
    assert load(project(tmp_path, {}))[0] == {}


def test_underscore_files_and_imported_tools_are_skipped(tmp_path):
    src = HEAD + '@tool(writes=False)\nasync def {}() -> str:\n    """Doc."""\n    return ""\n'
    tools, _ = load(project(tmp_path, {
        "app/tools/_hidden.py": src.format("hidden"),
        "app/tools/_private/a.py": "raise RuntimeError('never imported')\n",
        "app/tools/a.py": "from app.tools._hidden import hidden\nfrom app.tools.sub.b import b\n" + src.format("a"),
        "app/tools/sub/b.py": src.format("b") + "\nalias = b\n\nasync def plain(x): ...\n",
    }))
    assert list(tools) == ["a", "b"]


@pytest.mark.parametrize("line", ["from app.tools.t import look", "from ..tools.t import look"])
def test_a_route_and_discovery_share_the_function(tmp_path, line):
    root = project(tmp_path, {
        "app/tools/t.py": HEAD + '@tool(writes=False)\nasync def look() -> str:\n    """Look."""\n    return ""\n',
        "app/routes/ask.py": f"{line}\n\nasync def get() -> dict:\n    return {{'tool': look}}\n",
    })
    manifest = discover(root)
    tools = discover_tools(root, Container(load_config(root, env={})))
    assert tools["look"].handler is manifest.routes[0].handler.__globals__["look"]


# -- startup errors ------------------------------------------------------------------------------------------------
BODY = '    """Doc."""\n    return ""\n'
BAD = {
    "writes missing": ("@tool()\nasync def t():\n" + BODY, 3, "writes=True or writes=False"),
    "bare decorator": ("@tool\nasync def t():\n" + BODY, 3, "writes=True or writes=False"),
    "only a timeout": ('@tool(timeout="5s")\nasync def t():\n' + BODY, 3, "writes=True or writes=False"),
    "writes not a bool": ("@tool(writes=1)\nasync def t():\n" + BODY, 3, "writes=True or writes=False"),
    "no docstring": ("@tool(writes=True)\nasync def t():\n    return ''\n", 3, "docstring"),
    "empty docstring": ('@tool(writes=True)\nasync def t():\n    """  """\n', 3, "docstring"),
    "not async": ("@tool(writes=True)\ndef t():\n" + BODY, 3, "async def"),
    "async generator": ('@tool(writes=True)\nasync def t():\n    """Doc."""\n    yield 1\n', 3, "async def"),
    "a class": ('@tool(writes=True)\nclass T:\n    """Doc."""\n', 3, "async def"),
    "no annotation": ("@tool(writes=True)\nasync def t(a):\n" + BODY, 3, "'a'"),
    "not describable": ("@tool(writes=True)\nasync def t(a: Exception):\n" + BODY, 3, "'a'"),
    "no JSON Schema": ("from collections.abc import Callable\n@tool(writes=True)\nasync def t(a: Callable):\n" + BODY, 4, "'a'"),
    "unknown annotation": ("@tool(writes=True)\nasync def t(a: 'Nope'):\n" + BODY, 3, "Nope"),
    "args": ("@tool(writes=True)\nasync def t(*a: int):\n" + BODY, 3, "'a'"),
    "kwargs": ("@tool(writes=True)\nasync def t(**k: int):\n" + BODY, 3, "'k'"),
    "positional only": ("@tool(writes=True)\nasync def t(a: int, /):\n" + BODY, 3, "'a'"),
    "Field as default": ("from pydantic import Field\n@tool(writes=True)\nasync def t(a: int = Field(3)):\n" + BODY, 4, "Annotated"),
    "optional Context": ("@tool(writes=True)\nasync def t(c: Context | None):\n" + BODY, 3, "'c'"),
    "zero timeout": ('@tool(writes=True, timeout="0s")\nasync def t():\n' + BODY, 3, "timeout"),
    "timeout without unit": ('@tool(writes=True, timeout="10")\nasync def t():\n' + BODY, 3, "timeout"),
    "timeout number": ("@tool(writes=True, timeout=10)\nasync def t():\n" + BODY, 3, "timeout"),
    "huge timeout": ('@tool(writes=True, timeout="' + "9" * 400 + 's")\nasync def t():\n' + BODY, 3, "timeout"),
    "name too long": ("@tool(writes=True)\nasync def " + "n" * 65 + "():\n" + BODY, 3, "64"),
    "name not ASCII": ("@tool(writes=True)\nasync def café():\n" + BODY, 3, "64"),
    "unknown option": ("X = 1\n@tool(writes=True, retries=2)\nasync def t():\n" + BODY, 4, "retries"),
    "import failure": ("X = 1\nimport no_such_module_xyz\n", 4, "import failed"),
    "failure below a call": ("def f():\n    raise RuntimeError('boom')\n\nf()\n", 4, "boom"),
    "syntax error": ("X = 1\nasync def t(:\n", 4, "import failed"),
    "exit": ("raise SystemExit(3)\n", 3, "import failed"),
}


@pytest.mark.parametrize("case", BAD)
def test_startup_errors_name_file_and_line(tmp_path, case):
    source, line, needle = BAD[case]
    d, root = refused(tmp_path, {"app/tools/bad.py": HEAD + source})
    assert (d.code, d.file, d.line) == ("F215", "app/tools/bad.py", line), d.message
    assert needle in d.message
    # `epigram check` reports the same, without starting the server
    found = [x for x in run_check(root).diagnostics if x.code == "F215"]
    assert [(x.file, x.line, x.message) for x in found] == [(d.file, d.line, d.message)]


def test_duplicate_name(tmp_path):
    src = HEAD + "@tool(writes=False)\nasync def same():\n" + BODY
    d, _ = refused(tmp_path, {"app/tools/a.py": src, "app/tools/b.py": "\n" + src})
    assert (d.code, d.file, d.line) == ("F215", "app/tools/b.py", 4)
    assert "'same'" in d.message and "app/tools/a.py" in d.message


def test_path_that_cannot_be_imported(tmp_path):
    d, _ = refused(tmp_path, {"app/tools/look-up.py": "X = 1\n"})
    assert (d.code, d.file) == ("F215", "app/tools/look-up.py") and "identifier" in d.message


def test_missing_writes_is_named_when_a_route_imports_the_tool(tmp_path):
    d, _ = refused(tmp_path, {
        "app/tools/bad.py": HEAD + "@tool()\nasync def t():\n" + BODY,
        "app/routes/ask.py": "from app.tools.bad import t\n\nasync def get() -> dict:\n    return {}\n",
    })
    assert (d.code, d.file, d.line) == ("F215", "app/tools/bad.py", 3)


def test_port_without_adapter(tmp_path):
    d, _ = refused(tmp_path, {
        "app/ports/tickets.py": PORT,
        "app/tools/t.py": "from app.ports.tickets import Tickets\n" + HEAD
                          + "@tool(writes=True)\nasync def t(tickets: Tickets):\n" + BODY,
    })
    assert (d.code, d.file, d.line) == ("F301", "app/tools/t.py", 4) and "Tickets" in d.message


SERVICE_IN_TOOL = """
from dataclasses import dataclass
from epigram import service, tool

@service
@dataclass
class Db:
    url: str = ""

@tool(writes=True)
async def t(db: {ann}):
    '''Doc.'''
"""


@pytest.mark.parametrize("ann", ["Db", "Db | None", "list[Db]"])
def test_the_model_never_fills_in_a_service(tmp_path, ann):
    """pydantic can describe this class, so without a check the model would write the service."""
    d, _ = refused(tmp_path, {"app/tools/t.py": SERVICE_IN_TOOL.format(ann=ann)})
    assert (d.code, d.line) == ("F215", 10) and "'db'" in d.message


def test_check_reports_every_bad_tool(tmp_path):
    root = project(tmp_path, {
        "app/tools/a.py": HEAD + "@tool()\nasync def a():\n" + BODY + "\n@tool(writes=True)\ndef b():\n" + BODY,
        "app/tools/c.py": "import no_such_module_xyz\n",
    })
    found = [(d.file, d.line) for d in run_check(root).diagnostics if d.code == "F215"]
    assert found == [("app/tools/a.py", 3), ("app/tools/a.py", 8), ("app/tools/c.py", 1)]


def test_check_accepts_a_good_tool_and_knows_the_options(tmp_path):
    good = HEAD + "@tool(writes=False)\nasync def a(q: str, ctx: Context):\n" + BODY
    root = project(tmp_path, {"app/tools/a.py": good})
    assert run_check(root).diagnostics == []
    (root / "app/tools/a.py").write_text(good.replace("writes=False", "writes=False, tmeout='5s'"), encoding="utf-8")
    assert {(d.code, d.line) for d in run_check(root).diagnostics} == {("F215", 3), ("F402", 3)}


# -- arguments -----------------------------------------------------------------------------------------------------
ARGS = HEAD + '''
from datetime import date
from pydantic import BaseModel, field_validator

class Item(BaseModel):
    sku: str
    count: int

    @field_validator("sku")
    @classmethod
    def known(cls, v):
        if v == "crash":
            raise KeyError("internal detail")
        return v

@tool(writes=True)
async def order(item: Item, day: date, ctx: Context, price: float = 1.0) -> str:
    """Order."""
    return f"{type(item).__name__} {item.count} {day.year} {price}"
'''
GOOD = {"item": {"sku": "a", "count": 2}, "day": "2026-01-31"}


def test_validated_arguments_reach_the_function(tmp_path):
    t, c = one(tmp_path, ARGS)
    assert run(t, c, t.validate(json.dumps(GOOD))) == "Item 2 2026 1.0"
    assert run(t, c, t.validate(json.dumps({**GOOD, "price": 2}))) == "Item 2 2026 2.0"


@pytest.mark.parametrize(("arguments", "needles"), [
    ({**GOOD, "extra": "topsecretvalue"}, ["extra", "unknown argument"]),
    ({**GOOD, "ctx": {"tenant": "topsecretvalue"}}, ["ctx", "unknown argument"]),
    ({"day": "2026-01-31"}, ["item", "required"]),
    ({**GOOD, "item": {"sku": "a", "count": "7"}}, ["item.count", "integer"]),
    ({**GOOD, "item": {"sku": 5, "count": 7}}, ["item.sku", "string"]),
    ({**GOOD, "day": "topsecretvalue"}, ["day"]),
    ({**GOOD, "item": {"sku": "crash", "count": 1}}, ["could not be checked"]),
    ([], ["object"]),
    (None, ["object"]),
])
def test_bad_arguments(tmp_path, arguments, needles):
    t, _ = one(tmp_path, ARGS)
    with pytest.raises(ValueError) as info:
        t.validate(json.dumps(arguments))
    for needle in needles:
        assert needle in str(info.value).lower(), str(info.value)
    assert "topsecretvalue" not in str(info.value) and "internal detail" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


@pytest.mark.parametrize("text", ["", "{", '{"item": ', "\ud800", "[" * 100_000,
                                  json.dumps(GOOD)[:-1] + ', "price": NaN}', json.dumps(GOOD)[:-1] + ', "price": 1e999}'])
def test_text_that_is_not_valid_json(tmp_path, text):
    t, _ = one(tmp_path, ARGS)
    with pytest.raises(ValueError) as info:
        t.validate(text)
    assert type(info.value) is ValueError


def test_error_text_is_bounded(tmp_path):
    t, _ = one(tmp_path, ARGS)
    with pytest.raises(ValueError) as info:
        t.validate(json.dumps({**GOOD, "x" * 100_000: 1, **{f"k{i}\n": 1 for i in range(5000)}}))
    assert len(str(info.value)) < 3000 and "\n" not in str(info.value)


# -- injection -----------------------------------------------------------------------------------------------------
INJECT = '''
from app.ports.tickets import Tickets
from app.services.shop import Session, Shop
from epigram import Config, Context, tool

@tool(writes=True)
async def report(title: str, ctx: Context, shop: Shop, session: Session, tickets: Tickets, config: Config) -> str:
    """Report a problem."""
    assert session.shop is shop and "fast" in config.models
    return f"{ctx}, {shop.name}, {await tickets.create(title)}"
'''


def inject(tmp_path):
    return project(tmp_path, {
        "app/services/shop.py": SERVICES, "app/ports/tickets.py": PORT, "app/adapters/tickets/fake.py": ADAPTER,
        "app/tools/t.py": INJECT,
    }, TOML + '\n[adapters]\ntickets = "fake"\n')


def test_injection_of_context_services_and_ports(tmp_path):
    tools, c = load(inject(tmp_path))
    t = tools["report"]
    assert list(t.parameters["properties"]) == ["title"]
    assert run(t, c, t.validate('{"title": "late"}'), ctx="the context") == "the context, main shop, ticket for late"
    assert sys.modules["app.services.shop"].LOG == ["open", "closed"]  # the request-scoped service ends with the call


@pytest.mark.parametrize("name", ["ctx", "shop", "session", "tickets", "config"])
def test_injected_parameters_cannot_be_set(tmp_path, name):
    tools, c = load(inject(tmp_path))
    t = tools["report"]
    with pytest.raises(ValueError, match=f"{name}: unknown argument"):
        t.validate(json.dumps({"title": "x", name: {"name": "mine"}}))
    with pytest.raises(ValueError, match=name):  # also when a caller skips validate()
        run(t, c, {"title": "x", name: "mine"})


def test_request_scoped_services_close_when_the_tool_fails_or_is_cancelled(tmp_path):
    root = project(tmp_path, {"app/services/shop.py": SERVICES, "app/tools/t.py": HEAD + '''
import asyncio
from app.services.shop import Session

@tool(writes=False)
async def slow(fail: bool, s: Session) -> str:
    """Slow."""
    if fail:
        raise RuntimeError("boom")
    await asyncio.sleep(60)
'''})
    tools, c = load(root)
    with pytest.raises(RuntimeError, match="boom"):
        run(tools["slow"], c, {"fail": True})

    async def cancelled():
        await c.startup()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(tools["slow"].call(None, {"fail": False}), 0.05)

    asyncio.run(cancelled())
    assert sys.modules["app.services.shop"].LOG == ["open", "closed", "open", "closed"]


# -- results -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("expr", "text"), [
    ("'plain \"text\"'", 'plain "text"'),
    ("None", "null"),
    ("3", "3"),
    ("float('nan')", "null"),
    ("{'a': [1, date(2026, 1, 2)]}", '{"a":[1,"2026-01-02"]}'),
    ("Row(id=1, name='é')", '{"id":1,"name":"é"}'),
    ("[Row(id=1, name='b')]", '[{"id":1,"name":"b"}]'),
    ("Color.RED", "red"),
])
def test_results_become_text(tmp_path, expr, text):
    t, c = one(tmp_path, HEAD + f'''
from datetime import date
from enum import Enum
from pydantic import BaseModel

class Color(str, Enum):
    RED = "red"

class Row(BaseModel):
    id: int
    name: str

@tool(writes=False)
async def get():
    """Get."""
    return {expr}
''')
    out = run(t, c, {})
    assert out == text and type(out) is str


# -- the decorator, the code and the generator ---------------------------------------------------------------------
def test_tool_import_is_light():
    code = "import sys, json; from epigram import tool; print(json.dumps(sorted(sys.modules)))"
    loaded = set(json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout))
    assert not loaded & {"pydantic", "asyncio", "starlette", "epigram.config", "epigram.types", "epigram.conventions"}


def test_decorator_only_marks_the_function():
    from epigram import tool

    async def f(): ...

    assert tool(writes=True, timeout="3s")(f) is f
    assert f.__epigram_tool__ == {"writes": True, "timeout": "3s"}


def test_code_is_documented():
    docs = Path(__file__).parents[2] / "docs/content/api-reference/diagnostics.md"
    assert CODES["F215"].severity == "error"
    assert re.search(r"^### F215\s*$", docs.read_text(encoding="utf-8"), re.MULTILINE)


def test_generate_tool(tmp_path):
    root = project(tmp_path, {})
    cmd = [EPIGRAM, "--root", str(root), "--json", "generate", "tool", "find-order"]
    res = subprocess.run([*cmd, "--dry-run"], check=False, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)["data"]
    assert data["dry_run"] is True and data["file"] == "app/tools/find_order.py" and data["function"] == "find_order"
    assert not (root / "app/tools").exists()
    assert subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=120).returncode == 0
    assert (root / data["file"]).read_text(encoding="utf-8") == data["files"][0]["content"]
    assert run_check(root).diagnostics == []
    assert list(load(root)[0]) == ["find_order"]
    again = subprocess.run(cmd[:3] + cmd[4:], check=False, capture_output=True, text=True, timeout=120)
    assert again.returncode == 1 and "already exists" in again.stderr


def test_generate_tool_refusals(tmp_path):
    for bad in ("1abc", "has space", "x" * 65, "../up", "", "class"):
        with pytest.raises(CliError, match="invalid tool name"):
            plan_tool(tmp_path, bad)
    root = project(tmp_path, {"app/tools/orders.py": HEAD + "@tool(writes=False)\nasync def find_order():\n" + BODY})
    with pytest.raises(CliError, match=r"app/tools/orders\.py"):
        plan_tool(root, "find-order")


def test_reload_picks_up_a_changed_tool(tmp_path):
    src = HEAD + '@tool(writes=False)\nasync def look() -> str:\n    """First."""\n    return ""\n'
    route = "from app.tools.t import look\n\nasync def get() -> dict:\n    return {'tool': look}\n"
    root = project(tmp_path, {"app/tools/t.py": src, "app/routes/ask.py": route})
    assert load(root)[0]["look"].description == "First."
    (root / "app/tools/t.py").write_text(src.replace("First", "Second one"), encoding="utf-8")
    assert load(root)[0]["look"].description == "Second one."
