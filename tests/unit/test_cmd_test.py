"""`epigram test` refuses pytest options that load code or reach outside the project (defense in depth)."""

from __future__ import annotations

import pytest
from epigram.cli.main import main


@pytest.fixture
def root(tmp_path):
    proj = tmp_path / "proj"
    (proj / "tests").mkdir(parents=True)
    (proj / "epigram.toml").write_text('edition = "2026"\n', encoding="utf-8")
    return proj


@pytest.mark.parametrize("args", [
    ["-p", "evil_plugin"], ["-pevil"], ["-xp", "evil"], ["--basetemp={out}"], ["--basetemp", "{out}"],
    ["--rootdir=/"], ["-c", "{out}/pytest.ini"], ["--config-file={out}/x.ini"], ["--confcutdir", "/"],
    ["--override-ini=addopts=-p evil"], ["-o", "addopts=-p evil"], ["--pyargs", "os"], ["--", "-p", "evil"],
    ["../other"], ["/etc"], ["tests/../../other/test_x.py::test_a"], ["~/elsewhere"],
])
def test_epigram_test_refuses_dangerous_options(root, args, capsys, tmp_path):
    # Paths point into tmp_path, so even an epigram without the refusal cannot touch anything outside the test.
    out = str(tmp_path / "out")
    assert main(["test", "--root", str(root), *(a.replace("{out}", out) for a in args)]) == 2
    err = capsys.readouterr().err
    assert "epigram test refuses" in err, err


def test_epigram_test_refusal_names_the_option(root, capsys):
    assert main(["test", "--root", str(root), "-q", f"--basetemp={root.parent / 'out'}"]) == 2
    assert "--basetemp" in capsys.readouterr().err


@pytest.mark.parametrize("args", [["-k", "not slow/x"], ["-kexpr"], ["-rA"], ["-vv"], ["tests"], ["tests/x.py::t"]])
def test_epigram_test_allows_ordinary_options(root, args):
    from epigram.cli.cmd_test import check_pytest_args

    check_pytest_args(root.resolve(), args)  # no CliError
