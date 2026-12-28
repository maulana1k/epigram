"""A command loads its own module only, and nobody can tell from the outside: help, usage errors and messages are those
of a parser that knows every command."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

import pytest
from epigram.cli import main as cli

COMMANDS = [name for names in cli._MODULES.values() for name in names]


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    [action] = parser._subparsers._group_actions
    return action.choices


def test_the_table_names_every_command_in_help_order():
    assert list(_subparsers(cli.build_parser())) == COMMANDS
    for module, names in cli._MODULES.items():
        assert tuple(_subparsers(cli.build_parser(names[0]))) == names, module


@pytest.mark.parametrize("name", COMMANDS)
def test_help_of_a_command_loaded_alone(name):
    assert _subparsers(cli.build_parser(name))[name].format_help() == _subparsers(cli.build_parser())[name].format_help()


@pytest.mark.parametrize(("argv", "command"), [
    (["run"], "run"), (["--root", "x", "--json", "keys", "list"], "keys"), (["--root=x", "openapi"], "openapi"),
    (["--root", "keys", "logs"], "logs"), ([], None), (["--help"], None), (["nope"], None), (["--prof", "x", "run"], None),
    (["--root"], None), (["--", "run"], None),
])
def test_known_command(argv, command):
    assert cli._known_command(argv) == command


@pytest.mark.parametrize("argv", [
    ["keys", "nope"], ["run", "--port", "x"], ["--root", "x", "logs", "--bad"], ["keys", "list", "extra"], ["check", "--root"],
])
def test_usage_errors_match_the_full_parser(argv, capsys):
    def error(parser: argparse.ArgumentParser) -> str:
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2
        return capsys.readouterr().err

    assert error(cli.build_parser(cli._known_command(argv))) == error(cli.build_parser())


def test_an_unknown_command_lists_every_command(capsys):
    with pytest.raises(SystemExit):
        cli.main(["nope"])
    err = capsys.readouterr().err
    assert "invalid choice: 'nope'" in err
    assert ", ".join(COMMANDS) in err.replace("'", "").replace("\n", " ")


def test_a_command_loads_no_other_command():
    code = ("import sys, json; from epigram.cli.main import build_parser; build_parser('run'); "
            "print(json.dumps([m for m in sys.modules if m.startswith('epigram.cli.cmd_') or m == 'httpx']))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == ["epigram.cli.cmd_run"]
