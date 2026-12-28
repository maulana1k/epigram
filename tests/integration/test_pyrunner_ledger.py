"""A `provider = "python"` model is a risk ledger entry of kind `python_model` (decision A9)."""

from __future__ import annotations

import json
from pathlib import Path

from _harness import BASE_TOML, CHAT_ROUTE, write_app
from epigram import ledger as ledger_mod
from epigram.check.engine import run_check

TOML = BASE_TOML + """
[models.churn]
provider = "python"
entry = "app.ml.churn:ChurnModel"
price_per_call = 0
"""

MODEL = """
class ChurnModel:
    def load(self, config: dict) -> None:
        self.bias = 0.5

    def predict(self, batch: list) -> list:
        return [self.bias for _ in batch]
"""


def test_python_model_ledger_entry(tmp_path: Path) -> None:
    root = write_app(tmp_path / "proj", TOML, {"app/routes/chat.py": CHAT_ROUTE, "app/ml/churn.py": MODEL})
    result = run_check(root)
    entries = [e for e in result.index.extra["ledger"] if e["kind"] == "python_model"]
    assert len(entries) == 1
    line = (root / "epigram.toml").read_text(encoding="utf-8").splitlines().index("[models.churn]") + 1
    assert entries[0]["where"] == f"epigram.toml:{line}"
    assert "app.ml.churn:ChurnModel" in entries[0]["bypasses"][0] and entries[0]["since"]
    assert any(d.code == "F701" and "python_model" in d.message for d in result.diagnostics)
    on_disk = json.loads((root / ledger_mod.LEDGER_PATH).read_text(encoding="utf-8"))["entries"]
    assert [e["kind"] for e in on_disk if e["kind"] == "python_model"] == ["python_model"]
    assert "python_model" in ledger_mod.KINDS


def test_no_entry_without_python_models(tmp_path: Path) -> None:
    root = write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE})
    result = run_check(root)
    assert not [e for e in result.index.extra["ledger"] if e["kind"] == "python_model"]
