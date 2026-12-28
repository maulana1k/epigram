"""`epigram guard test` and MCP `epigram_guard_test` refuse environment files and the data directory."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from epigram.cli.cmd_guard import refused_file

EPIGRAM = str(Path(sys.executable).parent / "epigram")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    subprocess.run([EPIGRAM, "new", str(tmp_path / "app")], check=True, capture_output=True)
    root = tmp_path / "app"
    (root / ".env").write_text("DB_PASSWORD=not-a-real-password-123\n")
    (root / ".env.local").write_text("X=1\n")
    (root / "epigram-data").mkdir(exist_ok=True)
    (root / "epigram-data" / "note.txt").write_text("secret-ish\n")
    (root / "ok.txt").write_text("hello\n")
    return root


def test_refused_file_rules(project: Path) -> None:
    root = project.resolve()
    assert refused_file(project / ".env", root)
    assert refused_file(project / ".env.local", root)
    assert refused_file(project / "epigram-data" / "note.txt", root)
    assert refused_file(project / "ok.txt", root) is None
    link = project / "innocent.txt"
    link.symlink_to(project / ".env")
    assert refused_file(link, root)


def test_cli_refuses_env_file(project: Path) -> None:
    res = subprocess.run([EPIGRAM, "guard", "test", ".env"], cwd=project, capture_output=True, text=True, check=False)
    assert res.returncode == 2
    assert "refusing to read" in res.stdout + res.stderr
    assert "not-a-real-password-123" not in res.stdout + res.stderr


def test_mcp_refuses_env_file(project: Path) -> None:
    from epigram.mcp import tools

    ctx = tools.Context(root=project)
    with pytest.raises(tools.ToolError, match="refusing to read"):
        tools.epigram_guard_test(ctx, {"path": ".env"})


def _with_prod_data_dir(root: Path) -> None:
    (root / "proddata").mkdir()
    (root / "proddata" / "dev-key.txt").write_text("ep_not_a_real_key\n")
    with (root / "epigram.toml").open("a") as f:
        f.write('\n[profile.prod.storage]\npath = "proddata"\n')


def test_refused_file_follows_the_profile(project: Path) -> None:
    _with_prod_data_dir(project)
    root = project.resolve()
    assert refused_file(project / "proddata" / "dev-key.txt", root, "prod")
    assert refused_file(project / "proddata" / "dev-key.txt", root, "dev") is None  # not that profile's data dir


def test_refused_file_refuses_everything_on_a_config_error(project: Path) -> None:
    (project / "epigram.toml").write_text("[server\n")  # not TOML: the data directory is unknown
    reason = refused_file(project / "ok.txt", project.resolve())
    assert reason and "cannot be loaded" in reason


def test_pii_scan_cli_refuses_secret_files(project: Path) -> None:
    _with_prod_data_dir(project)
    for argv in (["pii", "scan", ".env"], ["pii", "scan", "epigram-data/note.txt"],
                 ["--profile", "prod", "pii", "scan", "proddata/dev-key.txt"]):
        res = subprocess.run([EPIGRAM, *argv], cwd=project, capture_output=True, text=True, check=False)
        assert res.returncode == 2, argv
        assert "refusing to read" in res.stderr, argv
    ok = subprocess.run([EPIGRAM, "pii", "scan", "ok.txt"], cwd=project, capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stderr


def test_mcp_tools_refuse_with_the_context_profile(project: Path) -> None:
    from epigram.mcp import tools

    _with_prod_data_dir(project)
    ctx = tools.Context(root=project, profile="prod")
    for path in (".env", "proddata/dev-key.txt"):
        with pytest.raises(tools.ToolError, match="refusing to read"):
            tools.epigram_pii_scan(ctx, {"path": path})
    with pytest.raises(tools.ToolError, match="refusing to read"):
        tools.epigram_guard_test(ctx, {"path": "proddata/dev-key.txt"})
    assert tools.epigram_pii_scan(ctx, {"path": "ok.txt"})["total"] == 0
