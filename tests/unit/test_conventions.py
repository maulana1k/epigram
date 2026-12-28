import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from epigram.config import load_config
from epigram.conventions import di
from epigram.conventions.discovery import discover
from epigram.conventions.routing import is_route_file, path_for
from epigram.errors import HTTPError, StartupError
from starlette.datastructures import State

APPS = Path(__file__).parent.parent / "fixtures" / "apps"


class DummyContext:
    """Stands in for epigram.context.Context in these tests."""


@pytest.fixture(autouse=True)
def _context_registered():
    di.CONTEXT_TYPES.add(DummyContext)
    yield
    di.CONTEXT_TYPES.discard(DummyContext)


def make_container(app: str):
    manifest = discover(APPS / app)
    cfg = load_config(APPS / app, env={})
    container = di.Container(cfg)
    for cls in manifest.services:
        container.register(cls)
    return manifest, container


def fake_request(**path_params):
    return SimpleNamespace(path_params=path_params, state=State())


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("index.py", "/"),
        ("chat/support.py", "/chat/support"),
        ("chat/index.py", "/chat"),
        ("orders/[order_id].py", "/orders/{order_id}"),
        ("a/[x]/b/[y].py", "/a/{x}/b/{y}"),
        ("a/[x]/index.py", "/a/{x}"),
    ],
)
def test_path_for_rules(rel, expected):
    routes = Path("/proj/app/routes")
    assert path_for(routes / rel, routes) == expected


def test_discover_basic_routes():
    manifest = discover(APPS / "basic")
    got = {(r.path, r.method, r.kind) for r in manifest.routes}
    assert got == {
        ("/", "get", "plain"),
        ("/chat", "get", "plain"),
        ("/chat", "post", "plain"),
        ("/orders/{order_id}", "get", "plain"),
        ("/orders/nested/deep", "get", "plain"),
        ("/ai", "post", "chat"),
    }
    ai = next(r for r in manifest.routes if r.path == "/ai")
    assert ai.options == {"model": "fast"}
    assert ai.file.name == "ai.py"


def test_underscore_files_ignored():
    manifest = discover(APPS / "basic")
    assert not any("_helpers" in str(r.file) for r in manifest.routes)
    assert not is_route_file(Path("_helpers.py"))
    assert not is_route_file(Path("sub/_x.py"))
    assert not is_route_file(Path(".hidden/x.py"))
    assert not is_route_file(Path("readme.md"))
    assert is_route_file(Path("sub/x.py"))


def test_duplicate_route_error_names_files():
    with pytest.raises(StartupError) as ei:
        discover(APPS / "dup")
    msg = str(ei.value)
    assert "x.py" in msg
    assert str(Path("x") / "index.py") in msg


def test_ai_route_must_be_post():
    with pytest.raises(StartupError, match="must be named 'post'") as ei:
        discover(APPS / "badai")
    assert "bad.py" in str(ei.value)


def test_unresolvable_param_error_names_param_and_file():
    manifest, container = make_container("badparam")
    spec = manifest.routes[0]
    with pytest.raises(StartupError) as ei:
        container.plan_handler(spec.handler, set(), spec.file)
    assert "'thing'" in str(ei.value)
    assert "thing.py" in str(ei.value)


def test_cycle_error():
    _, container = make_container("cycle")
    with pytest.raises(StartupError, match="cycle") as ei:
        asyncio.run(container.startup())
    assert "Alpha" in str(ei.value)
    assert "Beta" in str(ei.value)


def _events():
    import importlib

    return importlib.import_module("app.services.events")


def test_singleton_shared_request_scoped_fresh():
    manifest, container = make_container("services")
    spec = manifest.routes[0]
    plan = container.plan_handler(spec.handler, set(), spec.file)
    ev = _events()

    async def run():
        await container.startup()
        r1, r2 = fake_request(), fake_request()
        a = await plan.call(r1, DummyContext(), None)
        b = await plan.call(r2, DummyContext(), None)
        await di.run_cleanups(r1)
        await di.run_cleanups(r2)
        await container.shutdown()
        return a, b

    a, b = asyncio.run(run())
    assert a["repo"] is b["repo"]
    assert a["session"] is not b["session"]
    assert a["session"].db is a["repo"].db
    assert ev.CREATED == {"Db": 1, "Repo": 1, "Session": 2}
    assert ev.EVENTS.count("Session.startup") == 2
    assert ev.EVENTS.count("Session.shutdown") == 2


def test_lifecycle_order():
    _, container = make_container("services")
    ev = _events()
    ev.EVENTS.clear()

    async def run():
        await container.startup()
        await container.shutdown()

    asyncio.run(run())
    assert ev.EVENTS == ["Db.startup", "Repo.startup", "Repo.shutdown", "Db.shutdown"]


def test_request_scoped_shutdown_after_cleanups_not_before():
    manifest, container = make_container("services")
    spec = manifest.routes[0]
    plan = container.plan_handler(spec.handler, set(), spec.file)
    ev = _events()
    ev.EVENTS.clear()

    async def run():
        await container.startup()
        req = fake_request()
        await plan.call(req, DummyContext(), None)
        before = list(ev.EVENTS)
        await di.run_cleanups(req)
        await container.shutdown()
        return before

    before = asyncio.run(run())
    assert "Session.shutdown" not in before
    assert "Session.shutdown" in ev.EVENTS


def test_path_param_int_conversion():
    manifest, container = make_container("basic")
    spec = next(r for r in manifest.routes if r.path == "/orders/{order_id}")
    plan = container.plan_handler(spec.handler, {"order_id"}, spec.file)

    async def run(value):
        return await plan.call(fake_request(order_id=value), DummyContext(), None)

    assert asyncio.run(run("42")) == {"order_id": 42}
    with pytest.raises(HTTPError) as ei:
        asyncio.run(run("abc"))
    assert ei.value.status == 422


def test_context_body_and_config_resolution():
    from epigram import Chat, Config

    _, container = make_container("basic")
    seen = {}

    async def handler(req: Chat, ctx: DummyContext, cfg: Config):
        seen.update(req=req, ctx=ctx, cfg=cfg)
        return "ok"

    plan = container.plan_handler(handler, set(), Path("h.py"))
    ctx = DummyContext()
    body = Chat(messages=[{"role": "user", "content": "hi"}])
    assert asyncio.run(plan.call(fake_request(), ctx, body)) == "ok"
    assert seen["req"] is body
    assert seen["ctx"] is ctx
    assert seen["cfg"] is container.config


def test_at_most_one_body_parameter():
    from epigram import Chat, Generate

    _, container = make_container("basic")

    async def handler(a: Chat, b: Generate): ...

    with pytest.raises(StartupError, match="more than one body"):
        container.plan_handler(handler, set(), Path("h.py"))


# ---------------------------------------------------------------- review fixes


def test_route_relative_imports():
    manifest = discover(APPS / "relimport")
    by_path = {r.path: r for r in manifest.routes}
    assert set(by_path) == {"/", "/sub/item", "/a_user", "/target"}
    assert by_path["/"].handler() == {"greeting": "hello"}
    assert by_path["/sub/item"].handler()["greeting"] == "hello!"


def test_route_imported_by_real_name_runs_once():
    import importlib

    manifest = discover(APPS / "relimport")
    counter = importlib.import_module("app.services.counter")
    assert len(counter.LOADS) == 1  # target.py executed once although a_user.py imported it by its real name
    by_path = {r.path: r for r in manifest.routes}
    assert by_path["/target"].handler() == {"target": 1}
    assert by_path["/sub/item"].handler()["target"] == 1
    # `from ..services.counter import Counter` is the same class as the real-name import.
    assert manifest.services == [counter.Counter]
    assert by_path["/a_user"].handler(counter.Counter()) == {"target": 1, "loads": counter.LOADS}


def test_service_marker_not_inherited():
    import importlib

    @di.service
    class Base:
        pass

    class Child(Base):
        pass

    plain = di.Container(load_config(APPS / "basic", env={}))
    plain.register(Base)
    with pytest.raises(StartupError, match="not decorated"):
        plain.register(Child)

    manifest, container = make_container("relimport")
    counter = importlib.import_module("app.services.counter")
    assert counter.SubCounter not in manifest.services
    with pytest.raises(StartupError, match="not decorated"):
        container.register(counter.SubCounter)


def test_discover_appends_root_and_keeps_foreign_app_modules():
    import sys
    import types

    root = str((APPS / "basic").resolve())
    foreign = types.ModuleType("app.zz_foreign")
    foreign.__file__ = "/elsewhere/app/zz_foreign.py"
    sys.modules["app.zz_foreign"] = foreign
    try:
        discover(APPS / "basic")
        assert sys.path[0] != root and root in sys.path
        assert sys.modules.get("app.zz_foreign") is foreign  # not under the project root: kept
    finally:
        sys.modules.pop("app.zz_foreign", None)


def test_symlinked_route_outside_routes_dir_skipped(tmp_path):
    import shutil

    proj = tmp_path / "proj"
    shutil.copytree(APPS / "basic", proj, ignore=shutil.ignore_patterns("__pycache__"))
    outside = tmp_path / "outside.py"
    outside.write_text("def get():\n    return 'outside'\n")
    (proj / "app" / "routes" / "evil.py").symlink_to(outside)
    manifest = discover(proj)
    assert "/evil" not in {r.path for r in manifest.routes}
    assert "/" in {r.path for r in manifest.routes}


@pytest.mark.parametrize("fail_in", ["init", "startup"])
def test_singleton_failure_is_startup_error(fail_in):
    import importlib

    _, container = make_container("badstart")
    broken = importlib.import_module("app.services.broken")
    broken.MODE["fail_in"] = fail_in
    broken.EVENTS.clear()
    with pytest.raises(StartupError) as ei:
        asyncio.run(container.startup())
    msg = str(ei.value)
    assert "Broken" in msg and "broken.py" in msg and f"boom in {fail_in}" in msg
    assert broken.EVENTS == ["First.startup", "First.shutdown"]  # started singletons are shut down


def test_startup_twice_is_noop():
    _, container = make_container("services")
    ev = _events()
    ev.EVENTS.clear()

    async def run():
        await container.startup()
        await container.startup()
        await container.shutdown()

    asyncio.run(run())
    assert ev.EVENTS == ["Db.startup", "Repo.startup", "Repo.shutdown", "Db.shutdown"]


@pytest.mark.parametrize("raw", [" 42", "42 ", "+42", "1_000", "\u0664\u0662", "4.0", "", "-"])
def test_int_path_param_ascii_digits_only(raw):
    manifest, container = make_container("basic")
    spec = next(r for r in manifest.routes if r.path == "/orders/{order_id}")
    plan = container.plan_handler(spec.handler, {"order_id"}, spec.file)
    with pytest.raises(HTTPError) as ei:
        asyncio.run(plan.call(fake_request(order_id=raw), DummyContext(), None))
    assert ei.value.status == 422
    assert asyncio.run(plan.call(fake_request(order_id="-7"), DummyContext(), None)) == {"order_id": -7}
