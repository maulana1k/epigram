"""Decision R5: `make docs-check` fails when agent guidance names a command, option, code or symbol that does not exist."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import check_names
from epigram.cli.main import build_parser
from epigram.diagnostics import CODES


def run(text: str) -> list[str]:
    parser = build_parser()
    found = check_names.check_text(text, parser, check_names.public_names(), set(CODES),
                                   check_names._all_options(parser))
    return [message for _, message in found]


@pytest.mark.parametrize(("text", "expected"), [
    ("Run `epigram chekc`.", "unknown command `epigram chekc`"),
    ("Run `epigram jobs\n  list|purge`.", "unknown command `epigram jobs purge`"),
    ("```bash\nepigram check --fulll\n```", "unknown option '--fulll' of `epigram check`"),
    ("Pass `--fulll`.", "unknown option '--fulll'"),
    ("See F999.", "unknown diagnostic code F999"),
    ("```python\nfrom epigram import chat, chatt\n```", "`epigram` has no public name `chatt`"),
    ("```python\nfrom epigram.nothing import x\n```", "unknown module `epigram.nothing`"),
    ("## Later\n\nText.\n\n| a |\n\n> **Planned:** one key.\n\n`epigram nope`", "unknown command `epigram nope`"),
    ("> **Planned:** x\n\n## Now\n\n`epigram nope`", "unknown command `epigram nope`"),
])
def test_unknown_names_are_reported(text, expected):
    assert expected in run(text)


@pytest.mark.parametrize("text", [
    "`epigram --root x jobs list --state failed --json`, `epigram traces <request-id>`, `epigram generate job <name>`",
    "```bash\n.venv/bin/epigram test -x -q --basetemp /tmp/t && epigram check --full  # epigram nope\n```",
    "```text\nepigram runtime (Python)\n```",
    "```python\nfrom epigram import (\n    Chat,  # comment\n    chat,\n)\nfrom epigram.testing import make_mock\n```",
    "> **Planned:** `epigram eval` and F999 are not built.",
    "## [eval]\n\n> **Planned:** not built.\n\nDefaults for `epigram eval`.",
    "# Page\n\nAbout.\n\n> **Planned:** This is not implemented yet.\n\n## Run\n\n`epigram eval`",
])
def test_real_names_and_planned_text_pass(text):
    assert run(text) == []


def test_the_repository_guidance_is_clean():
    assert check_names.problems() == []
