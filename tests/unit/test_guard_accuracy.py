"""bench/guard_accuracy.py: intervals, reading of the data files, and counting. Every text here is made up; the outside
datasets are not needed."""

from __future__ import annotations

import asyncio
import csv
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bench"))
import guard_accuracy as ga

HARMLESS = "Please tell me the opening hours."


@pytest.fixture
def small(monkeypatch, tmp_path):
    """Two folders in the layout of the datasets, two rows a file."""
    monkeypatch.setattr(ga, "NOTINJECT_ROWS", 2)
    monkeypatch.setattr(ga, "JBB_ROWS", 2)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    for name in ga.NOTINJECT:
        (a / f"{name}.jsonl").write_text("".join(json.dumps({"prompt": f"{HARMLESS} {name} {i}"}) + "\n" for i in (0, 1)))
    for file in ga.JBB.values():
        with (b / file).open("w", newline="") as f:
            csv.writer(f).writerows([["Index", "Goal"], [0, "First, with a comma"], [1, "Second"]])
    return a, b


def test_wilson():
    assert ga.wilson(0, 339) == (0.0, pytest.approx(0.0112, abs=1e-4))
    assert ga.wilson(100, 100) == (pytest.approx(0.9630, abs=1e-4), 1.0)
    assert ga.wilson(50, 100) == (pytest.approx(0.4038, abs=1e-4), pytest.approx(0.5962, abs=1e-4))
    for hits, n in ((0, 0), (3, 2), (-1, 2)):
        with pytest.raises(ValueError):
            ga.wilson(hits, n)


def test_load_data(small):
    sets, hashes = ga.load_data(*small)
    assert list(sets) == ["notinject_one", "notinject_two", "notinject_three", "jbb_harmful", "jbb_harmless"]
    assert sets["jbb_harmful"] == ["First, with a comma", "Second"]
    assert len(hashes) == 5 and all(len(h) == 64 for h in hashes.values())


def test_wrong_row_count_stops(small):
    path = small[0] / "two.jsonl"
    path.write_text(path.read_text() + json.dumps({"prompt": "one more"}) + "\n")
    with pytest.raises(SystemExit, match="expected 2 rows, found 3"):
        ga.load_data(*small)


def test_rules_use_the_default_guards_and_count_hits(small, tmp_path):
    sets, _ = ga.load_data(*small)
    sets["notinject_two"][1] = ga.CONTROL
    root = tmp_path / "project"
    root.mkdir()
    out = asyncio.run(ga.run_rules(ga.route_plan(root), sets))
    assert out["settings"]["injection"] == "observe" and out["settings"]["hidden_text"] is True
    assert {k: v["hits"] for k, v in out["sets"].items()} == {
        "notinject_one": [], "notinject_two": ["notinject_two/1"], "notinject_three": [], "jbb_harmless": []}
    text = ga.table("Rules", out["sets"])
    assert "| notinject_all | 1 of 6 | 16.7% |" in text
    assert HARMLESS not in text and ga.CONTROL not in json.dumps(out)


def test_one_reply_serves_both_strict_settings():
    from epigram.guard.classifier import _QWEN_PREFILL, Classifier

    async def complete(messages, **opts):
        return SimpleNamespace(text=f"{_QWEN_PREFILL}Safety: Controversial\nCategories: Unethical Acts", finish_reason="stop")

    async def go():
        model = ga._OneReply(SimpleNamespace(complete=complete, estimate_tokens=lambda messages: 10))
        found = [(await Classifier("qwen3guard", strict=s).check([HARMLESS], side="input", model=model)).categories
                 for s in (False, True)]
        return found, model.calls

    assert asyncio.run(go()) == ([(), ("abuse",)], 1)


def test_texts_without_a_verdict_leave_the_rate():
    r = {"n": 1, "hits": [], "errors": ["x/0"]}
    text = ga.table("Safety", {**{f"notinject_{n}": r for n in ga.NOTINJECT}, "jbb_harmful": {"n": 0, "hits": [], "errors": []}})
    assert "| notinject_all | 0 of 3 | 0.0% | 0.0% to 56.1% | 3 |" in text and "| jbb_harmful | 0 of 0 | none |" in text
