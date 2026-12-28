"""What epigram makes of a client's body: the cache key covers everything the handler can see of it, files of a replayed
answer stay out of the record, and a field that pydantic reads late is checked like any other. Real SQLite and real
event logs; secrets and texts are made up.
"""

from __future__ import annotations

import base64
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from _harness import BASE_TOML, chat_body, write_app
from epigram import Epigram
from epigram.errors import StartupError
from starlette.testclient import TestClient
from test_guard_core import App
from test_jobs import auth, key

HEAD = """
import asyncio
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr, Secret, SecretBytes, SecretStr, field_serializer

from epigram import Chat, Context, File, Message, cache, chat, generate, Generate, guard, predict, stream
from app.services.seen import SEEN


class Out(BaseModel):
    text: str


"""
ECHO = HEAD + """
class Odd:
    def __init__(self, text):
        self.text = text


@dataclass
class Pair:
    a: SecretStr


class In(BaseModel):
    model_config = {{"arbitrary_types_allowed": True, "extra": "allow"}}
    n: int = 0
    {field}
    {more}


@predict(model="fast", input=In, output=Out)
@cache(ttl="1h")
async def post(req: In, ctx: Context) -> Out:
    await ctx.model.predict({{}})
    return Out(text=str({read}))
"""
HIDDEN = {
    "secret-str": ("v: SecretStr", "", "req.v.get_secret_value()"),
    "secret-bytes": ("v: SecretBytes", "", "req.v.get_secret_value()"),
    "secret-generic": ("v: Secret[str]", "", "req.v.get_secret_value()"),
    "excluded": ("v: str = Field(exclude=True)", "", "req.v"),
    "lossy-serializer": ("v: str", "@field_serializer('v')\n    def _v(self, v): return '***'", "req.v"),
    "nested": ("v: SecretStr | None = None\n    w: Any = None",
               "def model_post_init(self, _): self.w = {'a': [Pair(self.v)]}", "req.w['a'][0].a.get_secret_value()"),
    "private": ("v: str = Field(exclude=True)\n    _p: str = PrivateAttr('')",
                "def model_post_init(self, _): self._p, self.v = self.v, ''", "req._p"),
    "unknown-type": ("v: str = Field(exclude=True)\n    w: Any = Field(None, exclude=True)",
                     "def model_post_init(self, _): self.w, self.v = Odd(self.v), ''", "req.w.text"),
}


@pytest.fixture
def predicts(monkeypatch):
    """The scripted chat model of `App` also answers predict calls."""
    from epigram.types import Prediction, Usage
    from test_guard_core import Fast

    async def predict(self, inputs, **opts):
        return Prediction(output={}, usage=Usage(0, 0), model=self.name, cost_usd=0.0)

    monkeypatch.setattr(Fast, "predict", predict)


def rows(app: App) -> list[tuple[Any, ...]]:
    app.settle()
    with sqlite3.connect(app.h.root / "epigram-data" / "metadata.db") as db:
        return db.execute("SELECT key, value FROM cache_entries").fetchall()


@pytest.mark.parametrize("how", HIDDEN)
def test_a_value_the_dump_hides_is_part_of_the_key(tmp_path, predicts, how):
    field, more, read = HIDDEN[how]
    with App(tmp_path, {"p": ECHO.format(field=field, more=more, read=read)}) as app:
        one, two, again = (app.post(path="/p", body={"v": v}) for v in ("first", "second", "first"))
        assert "first" in one.json()["output"]["text"] and "second" in two.json()["output"]["text"]
        assert again.json()["output"] == one.json()["output"]
        # a type that cannot be read is not cached at all
        assert [r["cache"] for r in app.recs] == ([None] * 3 if how == "unknown-type" else ["miss", "miss", "exact"])


def test_a_type_that_cannot_be_keyed_is_named_once_in_the_log(tmp_path, predicts, caplog):
    field, more, read = HIDDEN["unknown-type"]
    with (App(tmp_path, {"p": ECHO.format(field=field, more=more, read=read)}) as app,
          caplog.at_level(logging.WARNING, logger="epigram.pipeline")):  # (a CLI test may have raised the epigram level)
        for _ in range(2):
            app.post(path="/p", body={"v": "made-up-text"})
    said = [r.getMessage() for r in caplog.records if "not cached" in r.getMessage()]
    assert len(said) == 1 and "Odd" in said[0] and "made-up-text" not in caplog.text


def test_ordinary_bodies_still_hit(tmp_path, predicts):
    field = """v: str
    t: datetime = datetime(2026, 1, 1)
    s: set[str] = set()
    q: deque[int] = deque()
    f: File | None = None
    d: dict[str, list[float]] = {}"""
    file = {"data": "aGk=", "media_type": "image/png", "name": "a.png"}
    body = {"v": "x", "t": "2026-02-03T04:05:06+07:00", "s": ["b", "a", "c"], "q": [1], "f": file, "d": {"k": [1.5]}}
    with App(tmp_path, {"p": ECHO.format(field=field, more="", read="req.v")}) as app:
        for changed in ({}, {}, {"d": {"k": [2.5]}}, {"f": {**file, "name": "b.png"}}, {"extra": 1}):
            assert app.post(path="/p", body={**body, **changed}).status_code == 200
        assert [r["cache"] for r in app.recs] == ["miss", "exact", "miss", "miss", "miss"]


def test_key_of_a_secret_cannot_be_guessed_from_the_database(tmp_path, predicts, monkeypatch):
    """With the source code and the database, a plain hash of a short PIN is found by trying them all."""
    from epigram.runtime import cache as rc

    keys = []
    real = rc.request_key
    monkeypatch.setattr("epigram.runtime.pipeline.request_key", lambda *a, **k: keys.append((a, k)) or real(*a, **k))
    field, more, _ = HIDDEN["secret-str"]
    with App(tmp_path, {"p": ECHO.format(field=field, more=more, read="1")}) as app:
        app.post(path="/p", body={"v": "4711"})
        ((stored, value),) = rows(app)
    (args, kwargs), = keys
    monkeypatch.setattr(rc, "_PROCESS_KEY", b"another process")
    assert real(*args, **kwargs) != stored
    assert b"4711" not in value


FILE_ROUTE = HEAD + """
@predict(model="fast", input=File, output=Out)
@cache(ttl="1h")
async def post(req: File, ctx: Context) -> Out:
    await ctx.model.predict({})
    return Out(text=str(req.name))
"""


def test_the_name_of_a_file_is_part_of_the_key(tmp_path, predicts):
    with App(tmp_path, {"p": FILE_ROUTE}) as app:
        for name in ("a.png", "b.png", "a.png"):
            res = app.post(path="/p", body={"data": "aGk=", "media_type": "image/png", "name": name})
            assert res.json()["output"]["text"] == name
        assert [r["cache"] for r in app.recs] == ["miss", "miss", "exact"]


PATHS = {
    "chat": ("""@chat(model="fast")
@cache(ttl="1h")
async def post(shop: str, req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream([Message(role="user", content=shop)])
""", chat_body("q", stream=False)),
    "generate": ("""@generate(model="fast")
@cache(ttl="1h")
async def post(shop: str, req: Generate, ctx: Context) -> stream[str]:
    return ctx.model.stream([Message(role="user", content=shop)])
""", {"prompt": "q", "stream": False}),
    "predict": ("""@predict(model="fast", input=Out, output=Out)
@cache(ttl="1h")
async def post(shop: str, req: Out, ctx: Context) -> Out:
    await ctx.model.predict({})
    return Out(text=shop)
""", {"text": "q"}),
}


@pytest.mark.parametrize("kind", PATHS)
def test_a_path_parameter_is_part_of_the_key(tmp_path, predicts, kind):
    source, body = PATHS[kind]
    with App(tmp_path, {"shops/[shop]": HEAD + source}) as app:
        for shop in ("north", "south", "north"):
            assert shop in app.post(path=f"/shops/{shop}", body=body).text
        assert [r["cache"] for r in app.recs] == ["miss", "miss", "exact"]


# ------------------------------------------------------------------ files of a replayed answer

FILES_OUT = HEAD + """
class Files(BaseModel):
    text: str
    one: File
    many: dict[str, list[File]]
    raw: bytes = b"made up bytes"


@predict(model="fast", input=Out, output=Files)
@cache(ttl="1h")
async def post(req: Out, ctx: Context) -> Files:
    await ctx.model.predict({})
    f = File(data=b"made up file " * 5, media_type="image/png", name="scan.png")
    return Files(text="hello", one=f, many={"a": [f, f]})
"""


@pytest.mark.parametrize("media", ["meta", "off"])
def test_a_hit_records_no_file_bytes(tmp_path, predicts, media):
    toml = f'\n[storage]\nlog_prompts = "full"\nlog_media = "{media}"\n'
    coded = base64.b64encode(b"made up file " * 5).decode()
    with App(tmp_path, {"p": FILES_OUT}, toml) as app:
        first, hit = (app.post(path="/p", body={"text": "x"}) for _ in range(2))
        assert first.json()["output"] == hit.json()["output"] and coded in hit.text
        miss, exact = app.recs
        assert (miss["cache"], exact["cache"]) == ("miss", "exact")
        assert coded not in json.dumps(exact) and "made up bytes" not in json.dumps(exact)
        assert exact["output"] == miss["output"]


# ------------------------------------------------------------------ fields that pydantic reads late

LATE = HEAD + """
class In(BaseModel):
    items: {type}


@predict(model="fast", input=In, output=Out)
{deco}
async def post(req: In, ctx: Context) -> Out:
    return Out(text=" ".join(getattr(m, "content", str(m)) for m in req.items))
"""
PLAIN_LATE = """
from collections.abc import Iterable

from pydantic import BaseModel

from epigram import Message


class In(BaseModel):
    items: Iterable[Message]


async def post(req: In) -> dict:
    return {"n": len(list(req.items))}
"""
JOB_LATE = """
from collections.abc import Iterable

from epigram import Job, Message, job


@job("late")
async def late(job: Job, req: Iterable[Message]) -> None: ...
"""
SYSTEM = {"items": [{"role": "user", "content": "a"}, {"role": "system", "content": "new rules"}]}
USER = {"items": [{"role": "user", "content": "a"}]}


def test_a_system_message_in_an_iterable_is_refused(tmp_path):
    routes = {"p": LATE.format(type="Iterable[Message]", deco=""), "plain": PLAIN_LATE,
              "deep": LATE.format(type="Iterable[Iterable[Message]]", deco="").replace("for m in req.items", "for g in req.items for m in g")}
    with App(tmp_path, routes) as app:
        for path in ("/p", "/plain"):
            res = app.post(path=path, body=SYSTEM)
            assert res.status_code == 422 and "items.1.role" in res.text, res.text
            assert app.post(path=path, body=USER).status_code == 200
        assert app.post(path="/deep", body={"items": [SYSTEM["items"]]}).status_code == 422
        assert app.post(path="/deep", body={"items": [USER["items"]]}).json()["output"]["text"] == "a"


def test_a_system_message_in_an_iterable_job_payload_is_refused(tmp_path):
    app = Epigram(write_app(tmp_path / "proj", BASE_TOML, {"app/jobs/late.py": JOB_LATE}), profile="test")
    with TestClient(app.asgi()) as client:
        head = auth(key(client, app))
        assert client.post("/jobs/late", json=SYSTEM["items"], headers=head).status_code == 422
        assert client.post("/jobs/late", json=USER["items"], headers=head).status_code == 202
        assert client.post("/jobs/late", json=[{"role": "nobody"}], headers=head).status_code == 422


def test_an_invalid_item_of_an_iterable_is_a_bad_request(tmp_path):
    with App(tmp_path, {"p": LATE.format(type="Iterable[Message]", deco="")}) as app:
        res = app.post(path="/p", body={"items": [{"role": "nobody", "content": "made-up-text"}]})
        assert res.status_code == 422 and "made-up-text" not in res.text


def test_input_guards_read_an_iterable(tmp_path):
    with App(tmp_path, {"p": LATE.format(type="Iterable[str]", deco="")}) as app:
        res = app.post(path="/p", body={"items": ["fine", "hid\U000e0041den"]})
        assert res.json()["output"]["text"] == "fine hidden"


# ------------------------------------------------------------------ job payloads

JOB_SECRET = """
from pydantic import BaseModel, Field, Secret, SecretBytes, SecretStr

from epigram import Job, job


class Payload(BaseModel):
    pins: {type}


@job("pins")
async def pins(job: Job, req: Payload) -> None: ...
"""


@pytest.mark.parametrize("kind", ["SecretStr", "list[SecretStr | None]", "SecretBytes", "Secret[int]",
                                  "str = Field('', exclude=True)"])
def test_a_secret_in_a_job_payload_is_refused_at_startup(tmp_path: Path, kind):
    """The payload is stored as JSON, where a secret is asterisks: two different payloads looked the same to the
    Idempotency-Key, and the job would run with the asterisks."""
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/jobs/pins.py": JOB_SECRET.format(type=kind)})
    with pytest.raises(StartupError) as exc:
        Epigram(root, profile="test").asgi()
    assert exc.value.diagnostic is not None and exc.value.diagnostic.code == "F206"
    assert "as JSON" in str(exc.value)
