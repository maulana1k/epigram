"""`epigram routes`, `epigram openapi` and `/openapi.json` (real discovery, real config, real templates)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, chat_body, parse_sse, write_app
from epigram import Epigram
from epigram.cli.main import main
from epigram.openapi import openapi_document, routes_table
from starlette.testclient import TestClient
from test_agent_runs import ANSWER, ROUTE, TOOLS, Server, asks

EPIGRAM = str(Path(sys.executable).parent / "epigram")
LOOPBACK = ("127.0.0.1", 50000)

ITEMS_ROUTE = '''
"""Items."""
from pydantic import BaseModel, Field
from epigram import Context


class NewItem(BaseModel):
    name: str = Field(min_length=1)
    qty: int = 1


class Item(BaseModel):
    id: int
    name: str


async def get(id: int, ctx: Context) -> Item:
    """Fetch one item."""
    return Item(id=id, name="x")


async def put(id: int, item: NewItem) -> Item:
    return Item(id=id, name=item.name)
'''

PROJECT_FILES = {
    "app/routes/chat.py": CHAT_ROUTE,
    "app/routes/items/[id].py": ITEMS_ROUTE,
    "app/routes/embed.py": """
        from epigram import EmbedRequest, embed


        @embed(model="fast")
        async def post(req: EmbedRequest):
            return [[0.0]]
    """,
    "app/routes/index.py": """
        async def get():
            return {"ok": True}
    """,
}


def make_project(tmp_path: Path) -> Path:
    return write_app(tmp_path / "proj", BASE_TOML, PROJECT_FILES)


def cli(argv: list[str], capsys) -> tuple[int, str]:
    code = main(argv)
    return code, capsys.readouterr().out


def test_routes_table_template(tmp_path):
    root = tmp_path / "t"
    res = subprocess.run(
        [EPIGRAM, "new", str(root), "--template", "chat"], check=False, capture_output=True, text=True, cwd=tmp_path
    )
    assert res.returncode == 0, res.stderr
    rows = routes_table(root)
    assert rows and all(set(r) == {"method", "path", "kind", "model", "file", "handler"} for r in rows)
    ai = [r for r in rows if r["kind"] == "chat"]
    assert ai and ai[0]["method"] == "POST" and ai[0]["model"] and ai[0]["handler"] == "post"
    assert all(r["file"].startswith("app/routes/") and "\\" not in r["file"] for r in rows)
    assert rows == sorted(rows, key=lambda r: (r["path"], r["method"].lower()))


def test_openapi_valid_shape(tmp_path):
    root = make_project(tmp_path)
    doc = openapi_document(root)
    assert doc["openapi"] == "3.1.0"
    assert doc["components"]["securitySchemes"]["bearer"]["scheme"] == "bearer"
    for r in routes_table(root):
        op = doc["paths"][r["path"]][r["method"].lower()]
        assert op["responses"]["200"] and op["security"] == [{"bearer": []}]
    for path in ("/healthz", "/readyz", "/metrics"):
        assert "get" in doc["paths"][path]
    assert doc["paths"]["/healthz"]["get"]["security"] == []
    get = doc["paths"]["/items/{id}"]["get"]
    assert get["parameters"] == [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}]
    assert get["summary"] == "Fetch one item."
    chat = doc["paths"]["/chat"]["post"]
    assert chat["requestBody"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Chat"}
    sse = chat["responses"]["200"]["content"]["text/event-stream"]
    assert set(sse["x-epigram-events"]) == {"delta", "done", "error"}
    assert {"401", "402", "422", "429", "503", "504"} <= set(chat["responses"])
    # the guards refuse chat, generate and predict routes; @embed and plain routes have none
    assert "`guard_blocked`" in chat["responses"]["422"]["description"]
    assert "`guard_unavailable`" in chat["responses"]["503"]["description"]
    assert "guard" not in json.dumps(doc["paths"]["/embed"]["post"]["responses"])
    assert "guard" not in json.dumps(get["responses"])
    assert {"guard_blocked", "guard_unavailable"} <= set(
        doc["components"]["schemas"]["Error"]["properties"]["error"]["properties"]["code"]["enum"])
    # 403 lists both codes: scope (forbidden) and BYOK (provider_key_missing)
    assert "`forbidden`" in chat["responses"]["403"]["description"]
    assert "`provider_key_missing`" in chat["responses"]["403"]["description"]
    assert doc["paths"]["/embed"]["post"]["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/EmbedRequest"
    }
    # every $ref resolves
    text = json.dumps(doc)
    for name in {part.split('"')[0] for part in text.split("#/components/schemas/")[1:]}:
        assert name in doc["components"]["schemas"], name
    # deterministic
    assert json.dumps(openapi_document(root)) == text


def test_body_schema_from_pydantic(tmp_path):
    doc = openapi_document(make_project(tmp_path))
    put = doc["paths"]["/items/{id}"]["put"]
    assert put["requestBody"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/NewItem"}
    new_item = doc["components"]["schemas"]["NewItem"]
    assert new_item["required"] == ["name"]
    assert new_item["properties"]["name"]["minLength"] == 1
    assert new_item["properties"]["qty"]["type"] == "integer"
    assert put["responses"]["200"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Item"}
    assert "Chat" in doc["components"]["schemas"] and "Message" in doc["components"]["schemas"]


def test_openapi_json_dev_only(tmp_path):
    root = make_project(tmp_path)
    with TestClient(Epigram(root, profile="dev").asgi(), client=LOOPBACK, base_url="http://localhost") as c:
        r = c.get("/openapi.json")
        assert r.status_code == 200 and r.json()["openapi"] == "3.1.0" and "/items/{id}" in r.json()["paths"]
    with TestClient(Epigram(root, profile="dev").asgi(), client=("203.0.113.9", 50000)) as c:
        assert c.get("/openapi.json").status_code == 404  # not loopback
    with TestClient(Epigram(root, profile="prod").asgi(), client=LOOPBACK, base_url="http://localhost") as c:
        r = c.get("/openapi.json")
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_no_model_load(tmp_path, capsys):
    toml = """
        [models.fast]
        provider = "local"
        path = "models/missing.gguf"
        price_in_per_mtok = 0.0
        price_out_per_mtok = 0.0
    """
    root = write_app(tmp_path / "loc", toml, {"app/routes/chat.py": CHAT_ROUTE})
    assert not (root / "models").exists()
    code, out = cli(["--root", str(root), "routes", "--json"], capsys)
    assert code == 0
    payload = json.loads(out)
    assert payload["schema"] == "epigram.cli/1" and payload["data"]["routes"][0]["model"] == "fast"
    assert not (root / "epigram-data").exists()  # no storage opened either


def test_cli_table_and_out(tmp_path, capsys):
    root = make_project(tmp_path)
    code, out = cli(["--root", str(root), "routes"], capsys)
    assert code == 0 and "METHOD" in out and "/items/{id}" in out and "app/routes/chat.py" in out
    target = tmp_path / "api.json"
    code, out = cli(["--root", str(root), "openapi", "--out", str(target)], capsys)
    assert code == 0 and "wrote" in out
    assert json.loads(target.read_text())["openapi"] == "3.1.0"
    code, out = cli(["--root", str(root), "openapi"], capsys)
    assert json.loads(out)["info"]["title"] == "proj"


def test_reserved_path(tmp_path):
    from epigram.errors import StartupError

    async def handler():
        return 1

    app = Epigram(write_app(tmp_path / "r", BASE_TOML, {}), profile="prod")
    app.add_route("/openapi.json", handler, ["GET"])
    with pytest.raises(StartupError, match="reserved"):
        app.asgi()


# -- agent runs --------------------------------------------------------------------------------------------------
RUN_FILES = {
    "app/routes/support.py": ROUTE,
    "app/tools/orders.py": TOOLS,
    "app/routes/open.py": ROUTE.replace("@chat", "@policy(unsafe_public=True)\n@chat").replace("import Chat", "import policy, Chat"),
    "app/routes/checked.py": """
        from pydantic import BaseModel
        from epigram import Chat, Context, chat, guard


        class Out(BaseModel):
            text: str


        @chat(model="fast")
        @guard.output(schema=Out)
        async def post(req: Chat, ctx: Context):
            return ctx.model.stream(req.messages)
    """,
    "app/routes/embed.py": PROJECT_FILES["app/routes/embed.py"],
}


def _resolve(doc, schema):
    while "$ref" in schema:
        schema = doc["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    return schema


def _matches(doc, schema, value):
    """`value` has the fields of `schema` and no others, with the listed enum values, all the way down."""
    schema = _resolve(doc, schema)
    parts = [schema, *(_resolve(doc, s) for s in schema.get("allOf", []))]
    props = {k: v for p in parts for k, v in p.get("properties", {}).items()}
    if "enum" in schema:
        assert value in schema["enum"]
    names = {dict: "object", list: "array", str: "string", int: "integer", float: "number", bool: "boolean",
             type(None): "null"}
    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        assert names[type(value)] in allowed or (type(value) is int and "number" in allowed), (schema, value)
    if isinstance(value, dict) and props:
        assert set(value) <= set(props) and {r for p in parts for r in p.get("required", [])} <= set(value)
        for k, v in value.items():
            _matches(doc, props[k], v)
    if isinstance(value, list):
        for v in value:
            _matches(doc, schema["items"], v)


def test_runs_endpoints_are_always_described(tmp_path):
    doc = openapi_document(make_project(tmp_path))  # no tools: the app serves /runs all the same
    get = doc["paths"]["/runs/{id}"]["get"]
    assert set(get["responses"]) == {"200", "401", "404", "422", "429", "500", "503", "504"}
    for verb in ("approve", "reject"):
        post = doc["paths"][f"/runs/{{id}}/{verb}"]["post"]
        assert set(post["responses"]) == set(get["responses"]) | {"403", "409"}
        assert "`run_conflict`" in post["responses"]["409"]["description"]
        assert post["security"] == [{"bearer": []}]
        body = _resolve(doc, post["requestBody"]["content"]["application/json"]["schema"])
        assert body["required"] == ["call_id", "status"] and set(body["properties"]) == {"call_id", "status"}
        assert body["properties"]["status"]["enum"] == ["waiting", "unknown"]
        assert body["additionalProperties"] is False
    assert "AgentRunReport" not in json.dumps(doc["paths"])  # nothing can return a run without tools


def test_run_field_and_tool_event_only_where_a_run_can_start(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML, RUN_FILES)
    doc = openapi_document(root)
    content = {p: doc["paths"][p]["post"]["responses"]["200"]["content"] for p in ("/support", "/open", "/checked")}
    events = {p: set(c["text/event-stream"]["x-epigram-events"]) for p, c in content.items()}
    plain = {"delta", "done", "error"}
    assert events == {"/support": plain | {"tool"}, "/open": plain, "/checked": plain}
    assert "run" in content["/support"]["application/json"]["schema"]["properties"]
    headers = {p: set(doc["paths"][p]["post"]["responses"]["200"]["headers"]) for p in content}
    assert headers == {"/support": {"X-Request-Id", "X-Epigram-Run-Id"}, "/open": {"X-Request-Id"}, "/checked": {"X-Request-Id"}}
    assert "AgentRunReport" not in json.dumps([content["/open"], content["/checked"], doc["paths"]["/embed"]])
    app = Epigram(root, profile="dev")
    assert openapi_document(app) == doc
    with TestClient(app.asgi(), client=LOOPBACK, base_url="http://localhost") as c:
        assert c.get("/openapi.json").json() == doc


def test_the_run_schemas_match_what_the_server_sends(tmp_path):
    root = write_app(tmp_path / "proj", BASE_TOML, {k: RUN_FILES[k] for k in ("app/routes/support.py", "app/tools/orders.py")})
    doc = openapi_document(root)
    paths = doc["paths"]

    def check(r, path, method):
        spec = paths[path][method]["responses"][str(r.status_code)]
        _matches(doc, spec["content"]["application/json"]["schema"], r.json())
        if r.status_code != 200:
            assert f"`{r.json()['error']['code']}`" in spec["description"]

    async def main():
        async with Server(root, [asks("refund_order"), asks("find_order"), ANSWER, asks("refund_order")]) as s:
            headers, _ = await s.key()
            approver, _ = await s.key("approve")
            r = await s.client.post("/support", json=chat_body("refund 7", stream=False), headers=headers)
            check(r, "/support", "post")
            run = r.json()["run"]
            url, body = f"/runs/{run['id']}", {"call_id": run["calls"][0]["id"], "status": "waiting"}
            r = await s.client.get(url, headers=headers)
            assert r.json()["calls"]
            check(r, "/runs/{id}", "get")
            for path, key, sent, status in (
                ("/approve", {}, body, 401), ("/approve", headers, body, 403), ("/approve", approver, {}, 422),
                ("/reject", approver, body | {"call_id": "nope"}, 404), ("/reject", approver, body, 200),
                ("/approve", approver, body, 409),
            ):
                r = await s.client.post(url + path, json=sent, headers=key)
                assert r.status_code == status
                check(r, "/runs/{id}" + path, "post")
            check(await s.client.get("/runs/nope", headers=headers), "/runs/{id}", "get")
            await s.settled(run["id"], headers)
            check(await s.client.get(url, headers=headers), "/runs/{id}", "get")
            r = await s.client.post("/support", json=chat_body("refund 7"), headers=headers)
            schemas = paths["/support"]["post"]["responses"]["200"]["content"]["text/event-stream"]["x-epigram-events"]
            events = parse_sse(r.text)
            assert {"tool", "done"} <= {e for e, _ in events}
            for name, data in events:
                _matches(doc, schemas[name], data)

    asyncio.run(main())
