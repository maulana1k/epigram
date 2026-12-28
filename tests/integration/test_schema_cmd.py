"""`epigram schema config`, the `edition` key and the schema file shipped with new projects."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from epigram.cli.cmd_new import TEMPLATES
from epigram.config import EDITIONS

EPIGRAM = str(Path(sys.executable).parent / "epigram")
TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "python" / "epigram" / "templates" / "project"


def epigram(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, capture_output=True, text=True, timeout=120)


def test_schema_config_prints_json_schema(tmp_path):
    res = epigram("schema", "config", cwd=tmp_path)  # works outside a project
    assert res.returncode == 0, res.stderr
    schema = json.loads(res.stdout)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["title"] == "epigram.toml"
    props = schema["properties"]
    assert set(props) == {
        "edition", "server", "storage", "providers", "models", "limits", "app", "check", "policy", "profile",
        "pii", "guard", "eval", "observe", "byok", "cache", "jobs", "webhooks", "adapters", "deploy",
    }
    assert props["edition"]["enum"] == list(EDITIONS)
    assert schema["additionalProperties"] is False  # unknown top-level keys are F101
    model = schema["$defs"]["ModelConfig"]
    assert model["required"] == ["provider"]  # token prices are required for LLM models by a cross-check
    assert {"key_source", "price_per_call", "price_per_unit", "unit", "onnx_library", "max_batch", "max_wait_ms",
            "entry", "pool", "workers", "endpoint", "request", "units_field"} <= set(model["properties"])
    assert schema["$defs"]["StorageConfig"]["properties"]["log_media"]["default"] == "meta"
    assert schema["$defs"]["OtlpConfig"]["properties"]["sample_ratio"]["maximum"] == 1

    out = tmp_path / "nested" / "schema.json"
    res = epigram("schema", "config", "--out", str(out), cwd=tmp_path)
    assert res.returncode == 0 and res.stdout == f"Wrote {out}\n"
    assert json.loads(out.read_text()) == schema

    res = epigram("schema", "config", "--json", cwd=tmp_path)
    env = json.loads(res.stdout)
    assert env["command"] == "schema config" and env["ok"] is True
    assert env["data"] == {"json_schema": schema, "out": None}


@pytest.mark.parametrize("template", TEMPLATES)
def test_templates_carry_edition_and_schema(template, tmp_path):
    text = (TEMPLATE_DIR / template / "epigram.toml").read_text()
    assert text.splitlines()[0] == "#:schema ./.epigram/schema/epigram.toml.json"
    data = tomllib.loads(text)
    assert data["edition"] == "2026"

    root = tmp_path / "p"
    assert epigram("new", str(root), "--template", template, cwd=tmp_path).returncode == 0
    shipped = root / ".epigram" / "schema" / "epigram.toml.json"
    assert shipped.read_text() == epigram("schema", "config", cwd=tmp_path).stdout
    schema = json.loads(shipped.read_text())
    assert set(tomllib.loads((root / "epigram.toml").read_text())) <= set(schema["properties"])
