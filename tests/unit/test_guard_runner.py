"""Small parts of the guard runner: strings inside structured values, and the audit entries."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, NamedTuple

from epigram.runtime.guards import CHECKS, failed, flagged, new_report, note, strings_of, unchecked, with_strings
from epigram.types import File, Tensor
from pydantic import AnyUrl, BaseModel


class Color(Enum):
    RED = "red"


class StrColor(str, Enum):
    RED = "red"


class Pair(NamedTuple):
    a: str
    b: int


@dataclass(frozen=True)
class Note:
    text: str
    n: int = 0


class Tree(BaseModel):
    name: str
    kids: list[Tree] = []
    more: dict[str, Any] = {}
    link: AnyUrl | None = None


def test_every_string_is_found_and_replaced_in_the_same_order():
    pixels = Tensor(data=b"\0" * 4, shape=(1,), dtype="float32")
    photo = File(data=b"abc", media_type="image/png", name="n")
    value = Tree(
        name="a", kids=[Tree(name="b")], link=AnyUrl("https://example.com/x"),
        more={"k": ("c", 1, None), "p": Pair("d", 2), "s": {"e"}, "n": Note("f"), "c": Color.RED, "sc": StrColor.RED,
              "raw": b"zz", "t": pixels, "f": photo, "floats": [0.5] * 3},
    )
    found = strings_of(value, [])
    assert found == ["a", "b", "k", "c", "p", "d", "s", "e", "n", "f", "c", "sc", "raw", "zz", "t", "f", "floats",
                     "https://example.com/x"]
    assert with_strings(value, iter(found)) == value  # nothing changed
    out = with_strings(value, iter([s.upper() for s in found]))
    assert out.name == "A" and out.kids[0].name == "B" and out.link == "HTTPS://EXAMPLE.COM/X"
    assert out.more["K"] == ("C", 1, None) and out.more["P"] == Pair("D", 2) and out.more["S"] == {"E"}
    assert out.more["N"] == Note("F") and out.more["C"] is Color.RED and out.more["SC"] is StrColor.RED
    assert out.more["T"] is pixels and out.more["F"] is photo and out.more["RAW"] == b"ZZ"
    assert value.name == "a"  # the original is untouched


def test_entries_of_one_check_merge():
    rep = new_report("input")
    note(rep, "untrusted", "enforce", "pass", source="web", score=1, ms=1.0, counts={"items": 2})
    note(rep, "untrusted", "enforce", "strip", source="web", score=7, rules=["a"], ms=0.5, counts={"items": 1, "flagged": 1})
    note(rep, "untrusted", "observe", "would_block", source="mail")
    web, mail = rep["checks"]
    assert web == {"check": "untrusted", "mode": "enforce", "action": "strip", "source": "web", "score": 7,
                   "ms": 1.5, "counts": {"items": 3, "flagged": 1}, "rules": ["a"]}
    assert mail["source"] == "mail" and rep["action"] == "would_block"
    assert {e["check"] for e in rep["checks"]} <= set(CHECKS)


def test_flagged_and_unchecked():
    rep = new_report("output")
    guard = {"input": None, "output": rep, "policy": "x"}
    note(rep, "pii", "enforce", "mask", counts={"email": 1})
    assert not flagged(guard) and not unchecked(guard) and not flagged(None) and not unchecked(None)
    note(rep, "moderation", "observe", "error")  # it could not look, and refused nothing
    assert unchecked(guard) and not flagged(guard) and rep["action"] == "mask"
    failed(rep, "links", "enforce")
    assert flagged(guard) and rep["action"] == "error"
