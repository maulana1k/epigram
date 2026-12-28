"""`epigram eval` on the local test model (model-gated, see conftest.py).

A prompt version that asks for a number instead of the word (it keeps the variable, F210) must fail the gate (exit 1, F604). Local models run with
temperature 0 and a fixed seed, so the run repeats. Prompts and cases are invented text.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from epigram.cli.main import main

GOOD = """+++
variables = ["word"]
+++
Repeat this word and nothing else: {{ word }}
"""
WORSE = """+++
variables = ["word"]
+++
Answer with only a number: how many letters are in the word {{ word }}?
"""
SUITE = """
prompt = "echo"
model = "local"

[[cases]]
vars = { word = "apple" }
expect = [{ scorer = "regex", value = "(?i)apple" }]

[[cases]]
vars = { word = "orange" }
expect = [{ scorer = "regex", value = "(?i)orange" }]

[[cases]]
vars = { word = "banana" }
expect = [{ scorer = "regex", value = "(?i)banana" }]
"""


def project(root: Path, model: Path) -> Path:
    for d in ("app", "app/routes", "prompts", "evals"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "app" / "__init__.py").touch()
    (root / "app" / "routes" / "__init__.py").touch()
    (root / "epigram.toml").write_text(textwrap.dedent(f"""
        edition = "2026"

        [models.local]
        provider = "local"
        path = "{model}"
        n_ctx = 2048
        max_seqs = 1
        max_tokens = 16
        price_in_per_mtok = 0
        price_out_per_mtok = 0
    """), encoding="utf-8")
    (root / "prompts" / "echo.v1.md").write_text(GOOD, encoding="utf-8")
    (root / "prompts" / "echo.v2.md").write_text(WORSE, encoding="utf-8")
    (root / "evals" / "echo.toml").write_text(SUITE, encoding="utf-8")
    return root


def test_worse_prompt_fails_local(tmp_path, test_model, capsys, monkeypatch):
    root = project(tmp_path / "proj", test_model)
    monkeypatch.setenv("EPIGRAM__STORAGE__PATH", str(tmp_path / "data"))
    code = main(["--root", str(root), "eval", "echo", "--prompt", "echo@v2", "--baseline", "echo@v1", "--json"])
    payload = json.loads(capsys.readouterr().out)
    data = payload["data"]
    assert data["baseline"]["score"] > data["candidate"]["score"], data
    assert code == 1 and data["result"] == "fail"
    assert [d["code"] for d in payload["diagnostics"]] == ["F604"]
    # the same run again gives the same scores (temperature 0, fixed seed)
    again = main(["--root", str(root), "eval", "echo", "--prompt", "echo@v2", "--baseline", "echo@v1", "--json"])
    data2 = json.loads(capsys.readouterr().out)["data"]
    assert again == 1 and data2["candidate"]["score"] == data["candidate"]["score"]
