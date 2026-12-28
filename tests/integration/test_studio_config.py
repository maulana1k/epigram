"""The Config page of epigram Studio (decision A53), on small apps with the mock model. Every key in here is made up."""

from __future__ import annotations

from pathlib import Path

import pytest
from _harness import BASE_TOML
from epigram import studio
from epigram.config import Config
from epigram.studio.api.config import origins, toml_lines, visible
from test_studio_manage import client, make_app

CONFIG_TOML = """edition = "2026"

[server]
port = 4000

[limits.default]
requests_per_min = 7

[models]
fast = { provider = "mock" }

[models."odd.name"]
provider = "mock"

[profile.dev.limits.default]
requests_per_min = 9
"""


def test_config_names_the_origin_of_each_setting(tmp_path):
    (tmp_path / "epigram.toml").write_text(CONFIG_TOML)
    find = origins(tmp_path, "dev", {"EPIGRAM__SERVER__PORT": "5000", "UNRELATED": "x"})
    assert find(("server", "port")) == {"origin": "environment", "file": None, "line": None, "env": "EPIGRAM__SERVER__PORT"}
    assert find(("limits", "default", "requests_per_min")) == {"origin": "profile", "file": "epigram.toml", "line": 16, "env": None}
    assert find(("models", "fast", "provider"))["line"] == 10  # inside an inline table: the line of the table
    assert find(("models", "odd.name", "provider"))["line"] == 13
    assert find(("server", "host"))["origin"] == "default"
    plain = origins(tmp_path, "test", {})
    assert plain(("limits", "default", "requests_per_min"))["line"] == 7 and plain(("server", "port"))["line"] == 4
    (tmp_path / "epigram.toml").write_text("not [ toml")
    assert origins(tmp_path, "dev", {})(("server", "port"))["origin"] == "default"  # half-saved file: no crash


def test_toml_lines_ignore_what_only_looks_like_a_key():
    text = 'a = """\n[server]\nport = 1\n"""\n[server]\nport = 2\n'
    assert toml_lines(text, {"a": "x", "server": {"port": 2}})[("a",)] == 1
    assert toml_lines("x = [\n  1,\n]\n", {"x": [1]}) == {("x",): 1}


def test_config_shows_the_values_in_force(tmp_path, monkeypatch):
    monkeypatch.setenv("EPIGRAM__LIMITS__DEFAULT__REQUESTS_PER_MIN", "77")
    app = make_app(tmp_path)
    with client(app) as c:
        d = c.get("/_epigram/api/config").json()
        rows = {s["path"]: s for s in d["settings"]}
        limit = rows["limits.default.requests_per_min"]
        assert (limit["value"], limit["origin"]) == (77, "environment")
        assert rows["models.fast.provider"]["origin"] == "epigram.toml" and rows["models.fast.provider"]["line"]
        assert rows["server.port"]["origin"] == "default"
        assert d["profile"] == "dev" and Path(d["data_folder"]).is_dir() and dict(d["versions"])["epigram"]


def test_config_never_sends_a_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("MADE_UP_ENV", "value-of-the-variable")
    monkeypatch.setenv("HOOK_ENV", "value-of-the-hook")
    app = make_app(tmp_path, BASE_TOML + """
[app]
harmless = "private-setting"

[providers.acme]
base_url = "https://person:private-login@acme.example/v1?k=private-query"
api_key_env = "MADE_UP_ENV"

[webhooks.done]
url = "https://hooks.example/private-path"
secret_env = "HOOK_ENV"
""")
    with client(app) as c:
        r = c.get("/_epigram/api/config")
        rows = {s["path"]: s for s in r.json()["settings"]}
        assert "private-" not in r.text and "value-of" not in r.text
        assert rows["providers.acme.base_url"]["value"] == "https://acme.example/v1"
        assert rows["providers.acme.api_key_env"]["value"] == "MADE_UP_ENV" and rows["providers.acme.api_key_env"]["env_set"]
        assert rows["webhooks.done.url"]["hidden"] and rows["app.harmless"]["hidden"]


@pytest.mark.parametrize("path", [("providers", "x", "api_key_env"), ("anything", "password"), ("anything", "auth_token")])
def test_config_hides_a_secret_in_the_wrong_place(path):
    value, why = visible(path, "not-a-variable-name")
    assert value is None and why


def test_config_page_does_not_change_the_configuration(tmp_path):
    app = make_app(tmp_path)
    before = app.config.model_dump_json()
    with client(app) as c:
        c.get("/_epigram/api/config")
    assert isinstance(app.config, Config) and app.config.model_dump_json() == before


def test_the_page_starts_with_what_the_developer_set_and_leaves_the_editor_to_the_menu():
    page = (Path(studio.__file__).parent / "pages/config.js").read_text(encoding="utf-8")
    assert 'which = "set"' in page and "setEditor" not in page and "EDITORS" not in page and "innerHTML" not in page
