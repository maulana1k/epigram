"""F520: an import that works here and is missing in the image. A false alarm is worse than a miss, so most of these
tests are about staying quiet."""

from __future__ import annotations

import sys
from importlib.metadata import PathDistribution
from pathlib import Path

import pytest
from epigram.check import packages, rules
from epigram.check.index import build_index
from epigram.config import _config_diagnostics

DISTS = {  # name: (requires, import names)
    "epigram": (["httpx", "cryptography; extra == 'byok'", "pytest; extra == 'dev'"], ["epigram"]),
    "httpx": (["anyio", "colorama; sys_platform == 'win32'"], ["httpx"]),
    "anyio": ([], ["anyio"]),
    "cryptography": ([], ["cryptography"]),
    "pytest": ([], ["pytest"]),
    "PyYAML": ([], ["yaml", "_yaml"]),
    "web-kit": (["urllib9", "socks9; extra == 'socks'"], ["web_kit"]),
    "urllib9": ([], ["urllib9"]),
    "socks9": ([], ["socks9"]),
    "cloud-a": ([], ["cloud/storage"]),
    "cloud-b": ([], ["cloud/storage", "cloud/queue"]),
    "broken": (["not-installed"], ["broken"]),
}


@pytest.fixture
def check(tmp_path: Path, monkeypatch):
    site = tmp_path / "site"
    for name, (requires, modules) in DISTS.items():
        info = site / f"{name.replace('-', '_')}-1.0.dist-info"
        info.mkdir(parents=True)
        info.joinpath("METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n" + "".join(f"Requires-Dist: {r}\n" for r in requires))
        info.joinpath("RECORD").write_text("".join(f"{m}/__init__.py,,\n{m}/x.py,,\n" if "/" not in m else f"{m}/y.py,,\n"
                                                   for m in modules))
    monkeypatch.setattr(packages, "_distributions", lambda: [PathDistribution(p) for p in sorted(site.iterdir())])
    root = tmp_path / "proj"
    (root / "app/routes").mkdir(parents=True)
    (root / "epigram.toml").write_text('edition = "2026"\n')

    def run(code: str, requirements: str | None = None, toml: str = "") -> list[str]:
        (root / "app/routes/x.py").write_text(code)
        if requirements is not None:
            (root / "requirements.txt").write_text(requirements)
        (root / "epigram.toml").write_text('edition = "2026"\n' + toml)
        index = build_index(root)
        index.config, _ = _config_diagnostics(root, env={})
        assert index.config is not None
        run.found = list(packages.missing_package(index))
        return [f"{d.line} {d.message.split()[2].rstrip(',')}" for d in run.found]

    run.root = root
    return run


def test_the_rule_is_registered():
    assert packages.missing_package in rules.RULES


def test_reports_the_package_name(check):
    assert check("import os\nimport yaml\n") == ["2 'yaml'"]
    assert check.found[0].code == "F520" and check.found[0].severity == "warning"
    assert "PyYAML" in check.found[0].hint and "requirements.txt" in check.found[0].hint
    assert check("import yaml.x\nfrom web_kit import a\n", "# nothing\n") == ["1 'yaml'", "2 'web_kit'"]
    assert check("def f():\n    import yaml\n") == ["2 'yaml'"]


def test_a_shared_folder_names_the_package_that_has_the_module(check):
    assert check("from cloud import queue\nfrom cloud.queue import y\n") == ["1 'cloud'"]
    assert "cloud-b" in check.found[0].hint and "cloud-a" not in check.found[0].hint


def test_dev_tools_and_unused_extras_are_not_in_the_image(check):
    assert check("import pytest\nimport cryptography\n") == ["1 'pytest'", "2 'cryptography'"]
    tenant = ('[models.m]\nprovider = "anthropic"\nname = "<model-id>"\nkey_source = "tenant"\n'
              "price_in_per_mtok = 1\nprice_out_per_mtok = 1\n")
    assert check("import cryptography\n", toml=tenant) == []
    assert check("import cryptography\n", toml=tenant.replace("[models.m]", "[profile.prod.models.m]")) == []


QUIET = {
    "standard library": ("import json, sqlite3, tomllib\nfrom __future__ import annotations\n", None),
    "epigram and the project": ("import epigram\nfrom epigram import chat\nimport app.services\nfrom . import y\nimport helpers\n", None),
    "installed by epigram": ("import httpx, anyio\n", None),
    "listed": ("import yaml\n", "pyyaml==1.0\n"),
    "comes with a listed package": ("import urllib9\n", "web-kit\n"),
    "comes with an extra": ("import socks9\n", "web-kit[socks]\n"),
    "one of two packages is listed": ("from cloud import storage\n", "cloud-b\n"),
    "not installed here": ("import nowhere\n", None),
    "a part of a shared folder that is not installed here": ("from cloud import other\nimport cloud.more\nimport cloud\n", None),
    "a provider SDK in a shared folder (F501)": ("import google.generativeai\nfrom google import genai\n", None),
    "a listed package is not installed here": ("import yaml\n", "unknown-thing\n"),
    "a listed package has an unknown dependency": ("import yaml\n", "broken\n"),
    "a package of unknown name": ("import yaml\n", "https://example.org/x.tar.gz\n"),
    "a file with problems": ("import yaml\n", "-e .\n"),
    "optional": ("try:\n    import yaml\nexcept ImportError:\n    yaml = None\n", None),
    "suppressed": ("import contextlib\nwith contextlib.suppress(ImportError):\n    import yaml\n", None),
    "types only": ("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import yaml\n", None),
    "one platform": ("import sys\nif sys.platform == 'win32':\n    import yaml\n", None),
    "a provider SDK (F501)": ("import openai\n", None),
    "part of the Python image": ("import pip\n", None),
}


@pytest.mark.parametrize("name", QUIET)
def test_stays_quiet(check, name):
    (check.root / "helpers.py").write_text("")
    code, requirements = QUIET[name]
    assert check(code, requirements) == []


def test_only_app_code_counts(check):
    (check.root / "tests").mkdir()
    (check.root / "tests/test_x.py").write_text("import yaml\n")
    assert check("") == []


def test_installed_packages_are_read_only_when_needed(check, monkeypatch):
    monkeypatch.setattr(packages, "_distributions", lambda: pytest.fail("not needed"))
    assert check("import json\nimport epigram\nimport app\nimport pydantic\nimport yaml9\n", "yaml9\n") == []


def test_the_real_environment(tmp_path: Path):
    """pydantic and httpx come with epigram; nothing in this test is a stand-in."""
    (tmp_path / "app").mkdir()
    (tmp_path / "epigram.toml").write_text('edition = "2026"\n')
    (tmp_path / "app/x.py").write_text("import pydantic, httpx, starlette, uvicorn, anyio, typing_extensions\nimport ruff\n")
    index = build_index(tmp_path)
    index.config, _ = _config_diagnostics(tmp_path, env={})
    found = [d.message for d in packages.missing_package(index)]
    assert len(found) <= 1 and all("'ruff'" in m for m in found), (found, sys.version)
