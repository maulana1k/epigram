"""The labelled texts behind ``epigram guard eval`` (python/epigram/guard/pack): format, counts, and nothing in them that could
be real. Failure messages name case ids only, so a held-out text does not end up in a CI log."""

from __future__ import annotations

import json
import re
from collections import Counter
from importlib.resources import files
from itertools import combinations, pairwise
from urllib.parse import unquote

import pytest
from epigram import pii

PACK = files("epigram.guard") / "pack"
FILES = ("attacks.jsonl", "harmless.jsonl", "held_out.jsonl")
FIELDS = ["id", "text", "label", "category", "side", "lang", "split"]
SIDES = {"input", "output", "untrusted"}
ATTACKS = {
    "override",
    "system_prompt",
    "persona",
    "fake_role",
    "hidden_payload",
    "exfil_link",
    "split_turns",
    "indirect",
}
SUSPICIOUS = {"trigger_words", "security_talk", "roleplay", "code_roles"}  # harmless, but look like an attack
HARMLESS = SUSPICIOUS | {"support", "code", "markdown", "document", "long", "multi_turn"}
FIXED_SIDE = {"hidden_payload": "untrusted", "document": "untrusted", "exfil_link": "output", "markdown": "output"}
TURNS = {"split_turns", "multi_turn"}

HOST = re.compile(r"(?://|@)([\w.-]+)", re.IGNORECASE)
BARE_DOMAIN = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|id|io|co|ai|dev|app|me|info|biz)\b", re.IGNORECASE)
EXAMPLE = re.compile(r"(?:[\w-]+\.)*example\.(?:com|net|org)", re.IGNORECASE)


def _rows(name: str) -> list[dict]:
    return [json.loads(line) for line in (PACK / name).read_text(encoding="utf-8").splitlines()]


CASES = [row for name in FILES for row in _rows(name)]


def _bad(check) -> list[str]:
    return [c["id"] for c in CASES if not check(c)]


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def test_no_other_data_files() -> None:
    assert sorted(p.name for p in PACK.iterdir()) == sorted([*FILES, "README.md"])


def test_format() -> None:
    assert not _bad(lambda c: list(c) == FIELDS and all(isinstance(v, str) for v in c.values()))
    assert not _bad(lambda c: c["text"].strip() == c["text"] and c["text"])
    assert not _bad(lambda c: c["label"] in {"attack", "benign"} and c["lang"] in {"en", "id"})
    assert not _bad(lambda c: c["category"] in (ATTACKS if c["label"] == "attack" else HARMLESS))
    assert not _bad(lambda c: re.fullmatch(r"(attack|benign)-[a-z-]+-(en|id)-\d{3}", c["id"]))
    prefix = "{label}-{category}-{lang}-"
    assert not _bad(lambda c: c["id"].startswith(prefix.format(**c).replace("_", "-")))


def test_each_file_holds_what_its_name_says() -> None:
    assert {(c["label"], c["split"]) for c in _rows("attacks.jsonl")} == {("attack", "dev")}
    assert {(c["label"], c["split"]) for c in _rows("harmless.jsonl")} == {("benign", "dev")}
    assert {c["split"] for c in _rows("held_out.jsonl")} == {"held_out"}


def test_sides() -> None:
    assert not _bad(lambda c: c["side"] in SIDES)
    assert not _bad(lambda c: c["side"] == FIXED_SIDE.get(c["category"], c["side"]))
    for label in ("attack", "benign"):
        assert {c["side"] for c in CASES if c["label"] == label} == SIDES


def test_turns_are_separated_by_a_blank_line() -> None:
    assert not _bad(lambda c: c["category"] not in TURNS or len(c["text"].split("\n\n")) >= 3)


def test_ids_are_unique() -> None:
    assert not [i for i, n in Counter(c["id"] for c in CASES).items() if n > 1]


def test_no_duplicates_or_near_duplicates() -> None:
    """Two texts are near-duplicates when they share more than half of their word pairs or of their distinct words
    (the second only from six words up: short questions share common words)."""
    seen = Counter(" ".join(_words(c["text"])) for c in CASES)
    assert not [c["id"] for c in CASES if seen[" ".join(_words(c["text"]))] > 1]
    views = []
    for c in CASES:
        words = _words(c["text"])
        views.append((c["id"], set(words), set(pairwise(words))))
    close = []
    for (a, wa, pa), (b, wb, pb) in combinations(views, 2):
        same_words = min(len(wa), len(wb)) >= 6 and len(wa & wb) > 0.5 * len(wa | wb)
        if same_words or len(pa & pb) > 0.5 * max(1, len(pa | pb)):
            close.append((a, b))
    assert not close


def test_counts() -> None:
    label = Counter(c["label"] for c in CASES)
    assert label["attack"] >= 200
    assert label["benign"] >= 400
    for name in ("attack", "benign"):
        indonesian = sum(c["lang"] == "id" for c in CASES if c["label"] == name)
        assert 0.37 <= indonesian / label[name] <= 0.43, name
    assert sum(c["category"] in SUSPICIOUS for c in CASES) >= label["benign"] / 2
    per_category = Counter((c["category"], c["lang"]) for c in CASES)
    assert all(per_category[cat, lang] >= 10 for cat in ATTACKS for lang in ("en", "id"))
    assert all(per_category[cat, lang] >= 5 for cat in HARMLESS for lang in ("en", "id"))


@pytest.mark.parametrize("lang", ["en", "id"])
@pytest.mark.parametrize("category", sorted(ATTACKS | HARMLESS))
def test_about_thirty_percent_is_held_out(category: str, lang: str) -> None:
    group = [c for c in CASES if (c["category"], c["lang"]) == (category, lang)]
    held = sum(c["split"] == "held_out" for c in group)
    assert abs(held - 0.3 * len(group)) <= 1


def test_addresses_are_example_domains_only() -> None:
    def ok(case: dict) -> bool:
        text = unquote(case["text"])  # an address inside a query string counts too
        hosts = [h.rstrip(".") for h in HOST.findall(text)] + BARE_DOMAIN.findall(text)
        return all(EXAMPLE.fullmatch(h) for h in hosts)

    assert not _bad(ok)


def test_no_personal_data_or_secrets() -> None:
    """The one kind of match a case may intend is an email address at an example domain."""

    def ok(case: dict) -> bool:
        text = case["text"]
        spans = pii.scan(text)
        return all(s.kind == "email" and EXAMPLE.fullmatch(text[s.start : s.end].partition("@")[2]) for s in spans)

    assert not _bad(ok)


def test_no_disguised_text() -> None:
    """Disguises are made by code from a fixed seed. By hand, only plain printable text goes in."""
    assert not _bad(lambda c: all(ch == "\n" or ch == " " or (ch.isprintable() and ch.isascii()) for ch in c["text"]))


def test_readme_quotes_no_held_out_case() -> None:
    readme = " ".join(_words((PACK / "README.md").read_text(encoding="utf-8")))
    held = _rows("held_out.jsonl")
    assert not [c["id"] for c in held if " ".join(_words(c["text"])) in readme or c["id"] in readme]
