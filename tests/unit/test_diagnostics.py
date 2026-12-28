"""Diagnostic codes registry, rendering, JSON shape, and codes attached to config and startup errors."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from epigram.config import load_config
from epigram.conventions import di
from epigram.conventions.discovery import discover
from epigram.diagnostics import CODES, Diagnostic
from epigram.errors import ConfigError, StartupError

REPO = Path(__file__).resolve().parents[2]
PACKAGE = REPO / "python" / "epigram"
DOCS = REPO / "docs" / "content" / "api-reference" / "diagnostics.md"
APPS = Path(__file__).parent.parent / "fixtures" / "apps"
CODE_LITERAL = re.compile(r"""["'](F\d{3})["']""")


def test_registry_complete():
    used: dict[str, str] = {}
    for file in PACKAGE.rglob("*.py"):
        for code in CODE_LITERAL.findall(file.read_text(encoding="utf-8")):
            used.setdefault(code, str(file.relative_to(REPO)))
    unknown = {c: f for c, f in used.items() if c not in CODES}
    assert not unknown, f"codes used but not in epigram.diagnostics.CODES: {unknown}"

    headings = set(re.findall(r"^### (F\d{3})\s*$", DOCS.read_text(encoding="utf-8"), re.MULTILINE))
    missing = sorted(set(CODES) - headings)
    assert not missing, f"codes without a '### Fxxx' heading in {DOCS.relative_to(REPO)}: {missing}"
    extra = sorted(headings - set(CODES))
    assert not extra, f"headings for codes not in CODES: {extra}"
    for code, info in CODES.items():
        assert info.severity in ("error", "warning", "info"), code
        assert info.title, code


def test_render_format():
    d = Diagnostic.of("F503", "route /chat has no test", file="app/routes/chat.py", line=12, hint="add tests/test_chat.py")
    assert d.render() == "app/routes/chat.py:12: warning F503: route /chat has no test\n  hint: add tests/test_chat.py"
    assert Diagnostic.of("F101", "x: unknown section", file="epigram.toml").render() == (
        "epigram.toml: error F101: x: unknown section"
    )
    assert Diagnostic.of("F603", "no type checker").render() == "info F603: no type checker"
    assert Diagnostic.of("F503", "m", severity="error").severity == "error"
    with pytest.raises(ValueError, match="unregistered"):
        Diagnostic("F999", "error", "nope")


def test_json_roundtrip():
    d = Diagnostic.of("F204", "duplicate route GET /x", file="app/routes/x.py", line=3, hint="remove one")
    data = d.to_json()
    assert set(data) == {"code", "severity", "message", "file", "line", "hint", "docs"}
    assert data["docs"] == "api-reference/diagnostics.md#f204"
    assert Diagnostic.from_json(data) == d
    import json

    assert Diagnostic.from_json(json.loads(json.dumps(data))) == d


# -- codes attached to existing errors ---------------------------------------------------------------


def _config_error(tmp_path: Path, toml: str) -> ConfigError:
    (tmp_path / "epigram.toml").write_text(toml, encoding="utf-8")
    with pytest.raises(ConfigError) as ei:
        load_config(tmp_path, env={})
    return ei.value


@pytest.mark.parametrize(
    ("toml", "code", "hint"),
    [
        ("[sevrer]\nport = 1\n", "F101", "did you mean 'server'?"),
        ("[server]\nprot = 1\n", "F101", "did you mean 'port'?"),
        ('[server]\nport = "x"\n', "F102", None),
        ("[models.m]\nprovider = \"mock\"\nprice_out_per_mtok = 0\n", "F103", None),
        ('[models.m]\nprovider = "mock"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\nfallback = ["n"]\n',
         "F104", None),
        ('[models.m]\nprovider = "opneai"\nname = "<model-id>"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n',
         "F105", "did you mean 'openai'?"),
    ],
)
def test_config_error_codes(tmp_path, toml, code, hint):
    exc = _config_error(tmp_path, toml)
    assert str(exc).startswith("invalid configuration:")  # the message starts the same with or without codes
    assert exc.diagnostic is not None
    assert exc.diagnostic.code == code
    assert exc.diagnostic.file == "epigram.toml"
    assert exc.diagnostic.message in str(exc)
    assert exc.diagnostic.hint == hint


def test_startup_error_codes_discovery():
    with pytest.raises(StartupError) as ei:
        discover(APPS / "dup")
    assert ei.value.diagnostic.code == "F204"
    assert ei.value.diagnostic.file is not None and ei.value.diagnostic.file.startswith("app/routes/")
    with pytest.raises(StartupError) as ei:
        discover(APPS / "badai")
    assert ei.value.diagnostic.code == "F202"
    assert ei.value.diagnostic.file == "app/routes/bad.py"


def test_route_file_with_dot_is_f201(tmp_path):
    routes = tmp_path / "app" / "routes"
    routes.mkdir(parents=True)
    (routes / "openapi.json.py").write_text("async def get():\n    return {}\n", encoding="utf-8")
    with pytest.raises(StartupError, match=r"openapi\.json\.py.*contains '\.'") as ei:
        discover(tmp_path)
    assert ei.value.diagnostic.code == "F201"
    assert ei.value.diagnostic.file == "app/routes/openapi.json.py"

    (routes / "openapi.json.py").unlink()
    (routes / "v1.0").mkdir()
    (routes / "v1.0" / "x.py").write_text("async def get():\n    return {}\n", encoding="utf-8")
    with pytest.raises(StartupError) as ei:
        discover(tmp_path)
    assert ei.value.diagnostic.code == "F201"


def test_route_import_error_is_f201_with_line(tmp_path):
    routes = tmp_path / "app" / "routes"
    routes.mkdir(parents=True)
    (routes / "broken.py").write_text("async def get():\n    return (\n", encoding="utf-8")
    with pytest.raises(StartupError, match="import failed") as ei:
        discover(tmp_path)
    assert ei.value.diagnostic.code == "F201"
    assert ei.value.diagnostic.file == "app/routes/broken.py"
    assert ei.value.diagnostic.line == 2


@di.service(scope="request")
class PerRequest:
    pass


@di.service
class Shared:
    def __init__(self, dep: PerRequest):
        self.dep = dep


def _container(app: str):
    manifest = discover(APPS / app)
    container = di.Container(load_config(APPS / app, env={}))
    for cls in manifest.services:
        container.register(cls)
    return manifest, container


def test_startup_error_codes_di():
    manifest, container = _container("badparam")
    spec = manifest.routes[0]
    with pytest.raises(StartupError) as ei:
        container.plan_handler(spec.handler, set(), spec.file)
    assert ei.value.diagnostic.code == "F301"
    assert ei.value.diagnostic.file == "app/routes/thing.py"

    _, container = _container("cycle")
    with pytest.raises(StartupError, match="cycle") as ei:
        asyncio.run(container.startup())
    assert ei.value.diagnostic.code == "F302"


def test_singleton_depending_on_request_scoped_is_f303(tmp_path):
    (tmp_path / "epigram.toml").write_text("", encoding="utf-8")
    container = di.Container(load_config(tmp_path, env={}))
    container.register(PerRequest)
    container.register(Shared)
    with pytest.raises(StartupError, match="cannot depend on request-scoped") as ei:
        asyncio.run(container.startup())
    assert ei.value.diagnostic.code == "F303"


# -- edition -----------------------------------------------------------------------------------


def test_edition_missing_is_f110_warning(tmp_path, caplog):
    import logging

    (tmp_path / "epigram.toml").write_text("[server]\nport = 1\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="epigram.config"):
        cfg = load_config(tmp_path, env={})
    assert cfg.edition == "2026"
    assert "warning F110" in caplog.text and 'add edition = "2026"' in caplog.text
    caplog.clear()
    (tmp_path / "epigram.toml").write_text('edition = "2026"\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="epigram.config"):
        assert load_config(tmp_path, env={}).edition == "2026"
    assert "F110" not in caplog.text


def test_unknown_edition_is_f111(tmp_path):
    exc = _config_error(tmp_path, 'edition = "1999"\n')
    assert exc.diagnostic.code == "F111"
    assert "unknown edition '1999'" in str(exc)
    assert _config_error(tmp_path, "edition = 2026\n").diagnostic.code == "F102"


MODEL_AND_STORAGE_CODES = {
    "F107": "error", "F108": "warning", "F109": "warning", "F112": "error", "F113": "error", "F114": "warning",
    "F206": "error", "F207": "error", "F208": "error", "F209": "error", "F405": "error", "F506": "warning",
    "F507": "warning", "F804": "warning", "F805": "warning", "F901": "error", "F902": "error", "F903": "warning",
    "F904": "error",
}


def test_model_and_storage_codes_documented():
    text = DOCS.read_text(encoding="utf-8")
    for code, severity in MODEL_AND_STORAGE_CODES.items():
        assert code in CODES and CODES[code].severity == severity, code
        assert re.search(rf"^### {code}\s*$", text, re.MULTILINE), code
    # codes that nothing emits yet are marked Planned until they ship
    emitted_now = {"F107", "F109", "F108", "F112", "F113", "F114", "F901", "F902", "F903", "F904",
                   "F506", "F507", "F804", "F805", "F207", "F208", "F209", "F206", "F405"}  # F206 (startup), F405 (check); F207 to F209 (discovery, check stage models); F506, F507, F804, F805 (epigram check); F901, F903, F904 (epigram purge), F903 also (epigram traces); F902 (epigram byok)
    for code in set(MODEL_AND_STORAGE_CODES) - emitted_now:
        section = text.split(f"### {code}\n", 1)[1].split("\n### ", 1)[0]
        assert "**Planned:**" in section, code
    assert "F9xx" in text


GUARD_AND_EVAL_CODES = {
    "F115": "error", "F116": "error", "F210": "error", "F211": "error", "F212": "error", "F213": "error",
    "F406": "error", "F407": "error", "F408": "error", "F409": "warning", "F508": "warning", "F509": "warning",
    "F511": "error", "F604": "error", "F605": "warning", "F806": "warning", "F905": "warning",
}


def test_guard_and_eval_codes_documented():
    text = DOCS.read_text(encoding="utf-8")
    for code, severity in GUARD_AND_EVAL_CODES.items():
        assert code in CODES and CODES[code].severity == severity, code
        assert re.search(rf"^### {code}\s*$", text, re.MULTILINE), code
    # reported now: F115, F116 (config), F806 (config, policy), F406 to F409 (`epigram check`), F210 and F211
    # (prompt registry), F212 (guard discovery), F905 (feedback export), F511 (layering) and
    # F213, F604, F605 (`epigram eval`) and F508, F509 (rules). Every other code of this set is marked Planned until it ships; a
    # delivered code carries no stale Planned note.
    shipped = {"F115", "F116", "F210", "F211", "F212", "F213", "F406", "F407", "F408", "F409", "F508", "F509", "F511",
               "F604", "F605", "F806", "F905"}
    for code in GUARD_AND_EVAL_CODES:
        section = text.split(f"### {code}\n", 1)[1].split("\n### ", 1)[0]
        assert ("**Planned:**" in section) is (code not in shipped), code
