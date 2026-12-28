"""The Manage pages of epigram Studio: Models, Keys and Usage, and the links to files, on small apps with the mock model.
Every key in here is made up."""

from __future__ import annotations

from pathlib import Path

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, chat_body, read_events, studio_js, write_app
from epigram import Epigram
from starlette.testclient import TestClient

STUDIO = {"X-Epigram-Studio": "1"}
def client(app: Epigram) -> TestClient:
    return TestClient(app.asgi(), client=("127.0.0.1", 50000), base_url="http://localhost", headers=STUDIO)


def make_app(tmp_path: Path, toml: str = BASE_TOML, **files: str) -> Epigram:
    routes = {f"app/routes/{n}.py": src for n, src in ({"chat": CHAT_ROUTE} | files).items()}
    return Epigram(write_app(tmp_path / "proj", toml, routes), profile="dev")


# ------------------------------------------------------------------ models


def test_models_say_what_a_developer_needs(tmp_path, monkeypatch):
    monkeypatch.setenv("MADE_UP_ENV", "made-up-value")
    app = make_app(tmp_path, BASE_TOML + """
[providers.acme]
base_url = "http://127.0.0.1:9/v1"
api_key_env = "MADE_UP_ENV"

[models.far]
provider = "acme"
name = "x"
price_in_per_mtok = 1.0
price_out_per_mtok = 1.0
""")
    with client(app) as c:
        r = c.get("/_epigram/api/models")
        rows = {m["name"]: m for m in r.json()["models"]}
        assert rows["fast"]["fallback"] == ["backup"] and rows["fast"]["key"] is None and rows["fast"]["paid"] is False
        assert rows["far"]["key"] == {"source": "env", "env": "MADE_UP_ENV", "set": True} and rows["far"]["paid"] is True
        assert "made-up-value" not in r.text


def test_model_test_sends_one_prompt_and_records_nothing(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        r = c.post("/_epigram/api/models/fast/test", json={"texts": ["hello there"]})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["text"] and d["served_by"] == "fast" and d["tokens_out"] > 0 and d["cost_usd"] > 0
        assert c.get("/_epigram/api/costs?days=0").json()["rows"] == []
        for body in ({}, [], {"texts": []}, {"texts": [""]}, {"texts": ["a", "b"]}, {"texts": ["x" * 5000]}, {"texts": [1]}):
            assert c.post("/_epigram/api/models/fast/test", json=body).status_code == 422, body
        assert c.post("/_epigram/api/models/nope/test", json={"texts": ["a"]}).status_code == 404
    assert not [e for e in read_events(app.root) if "hello there" in str(e)]


def test_model_test_compares_two_texts(tmp_path):
    app = make_app(tmp_path, BASE_TOML + '\n[models.vectors]\nprovider = "mock"\nembedding = true\nprice_in_per_mtok = 1.0\nprice_out_per_mtok = 0.0\n')
    with client(app) as c:
        assert {m["name"]: m["test"] for m in c.get("/_epigram/api/models").json()["models"]}["vectors"] == "embed"
        same = c.post("/_epigram/api/models/vectors/test", json={"texts": ["cat", "cat"]}).json()
        other = c.post("/_epigram/api/models/vectors/test", json={"texts": ["cat", "a long text about ships"]}).json()
        assert same["similarity"] == pytest.approx(1.0) and other["similarity"] < 1.0 and same["dimensions"] > 0
        assert not any(isinstance(v, list) for v in same.values())  # the vectors stay on the server


def test_model_test_asks_before_a_hosted_call(tmp_path):
    """The model itself or a model it falls back to can cost money. The address is a closed port on this machine."""
    app = make_app(tmp_path, BASE_TOML + """
[providers.acme]
base_url = "http://127.0.0.1:9/v1"

[models.far]
provider = "acme"
name = "x"
price_in_per_mtok = 1.0
price_out_per_mtok = 1.0

[models.near]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 1.0
fallback = ["far"]
""")
    with client(app) as c:
        for name in ("far", "near"):
            r = c.post(f"/_epigram/api/models/{name}/test", json={"texts": ["a"]})
            assert r.status_code == 409 and "costs money" in r.text, name
        r = c.post("/_epigram/api/models/far/test", json={"texts": ["a"], "paid": True})
        assert r.status_code == 503  # confirmed, so it was tried


# ------------------------------------------------------------------ usage


def test_usage_has_today_and_the_old_periods(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        c.post("/chat", json=chat_body("a"), headers={"Authorization": f"Bearer {app.dev_key}"})
        for by in ("route", "model", "key"):
            d = c.get(f"/_epigram/api/costs?by={by}&days=0").json()
            assert len(d["rows"]) == 1 and d["rows"][0]["requests"] == 1 and d["rows"][0]["cost_usd"] > 0
        for days in ("-1", "1", "x"):
            assert c.get(f"/_epigram/api/costs?days={days}").status_code == 422


# ------------------------------------------------------------------ pages


def test_file_links_only_copy_until_an_editor_is_picked(tmp_path):
    with client(make_app(tmp_path)) as c:
        js = c.get("/_epigram/editor.js").text
    assert '["", "Copy the path only"]' in js and "|| EDITORS[0]" in js  # the default has no scheme
    for scheme in ("vscode://file", "vscode-insiders://file", "zed://file"):
        assert scheme in js


def test_the_folder_for_file_links_is_all_that_is_sent(tmp_path):
    app = make_app(tmp_path)
    with client(app) as c:
        assert c.get("/_epigram/api/folder").json() == {"folder": str(app.root.resolve())}
        js, shell = studio_js(c), c.get("/_epigram/shell.js").text
    assert "its provider bills the call" in js and "Studio shows fingerprints only, never a key" in js
    assert "setEditor(" in shell and "pickEditor" in shell  # the choice is in the menu of the project
