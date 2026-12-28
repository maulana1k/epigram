"""`scripts/check_licenses.py`: a wheel or sdist without a third-party license text is reported."""

import fnmatch
import importlib.util
import tomllib
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_licenses", REPO / "scripts" / "check_licenses.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

INFO = "epigram-0.0.0.dist-info/"


def license_files() -> list[str]:
    return tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["license-files"]


def wheel() -> dict[str, bytes]:
    files = {}
    for path, holder in check.LICENSES.items():
        source = REPO / path  # third_party/llama.cpp is empty when the submodule is not checked out
        files[f"{INFO}licenses/{path}"] = source.read_bytes() if source.is_file() else holder.encode()
    listed = "".join(f"License-File: {path}\n" for path in check.LICENSES)
    files[INFO + "METADATA"] = f"Metadata-Version: 2.4\nName: epigram\n{listed}\nLicense-File: in the readme\n".encode()
    files["epigram/_core.cpython-314-darwin.so"] = b""
    files["epigram/studio/fonts/GoogleSans-latin.woff2"] = files["epigram/studio/fonts/GoogleSans-OFL.txt"] = b""
    return files


def test_complete_wheel_passes():
    assert check.problems(wheel(), wheel=True) == []


@pytest.mark.parametrize("path", check.LICENSES)
def test_missing_license_is_reported(path):
    files = wheel()
    del files[f"{INFO}licenses/{path}"]
    assert f"missing license: {INFO}licenses/{path}" in check.problems(files, wheel=True)


def test_other_gaps_are_reported():
    files = wheel()
    del files["epigram/studio/fonts/GoogleSans-OFL.txt"]
    files["epigram.libs/libgomp-1234.so.1.0.0"] = b""
    files[f"{INFO}licenses/LICENSE"] += b"changed"
    files[INFO + "METADATA"] = files[INFO + "METADATA"].replace(b"License-File: NOTICE\n", b"")
    assert check.problems(files, wheel=True) == [
        f"{INFO}licenses/LICENSE differs from LICENSE in this checkout",
        f"{INFO}METADATA has no `License-File: NOTICE`",
        "shared library without a known license: epigram.libs/libgomp-1234.so.1.0.0",
        "font without a license next to it: epigram/studio/fonts/GoogleSans-latin.woff2",
    ]


def test_exit_code(tmp_path, capsys):
    files = wheel()
    for missing, code in ((None, 0), (f"{INFO}licenses/NOTICE", 1)):
        path = tmp_path / "epigram-0.0.0-py3-none-any.whl"
        with zipfile.ZipFile(path, "w") as z:
            for name, data in files.items():
                if name != missing:
                    z.writestr(name, data)
        assert check.main([str(path)]) == code
    assert "missing license" in capsys.readouterr().out


def test_pyproject_ships_exactly_the_checked_licenses():
    patterns = license_files()
    assert [p for p in check.LICENSES if not any(fnmatch.fnmatchcase(p, pat) for pat in patterns)] == []
    shipped = {str(p.relative_to(REPO)) for pat in patterns for p in REPO.glob(pat)}
    assert shipped <= set(check.LICENSES)


def test_license_copies_match_the_installed_nanobind():
    """The copies in third_party/licenses come from nanobind, which pip installs for the build."""
    root = Path(pytest.importorskip("nanobind").__file__).parent
    installed = next(root.parent.glob("nanobind-*.dist-info")) / "licenses" / "LICENSE"
    assert (REPO / "third_party/licenses/nanobind-LICENSE.txt").read_text() == installed.read_text()
    header = (root / "ext/robin_map/include/tsl/robin_map.h").read_text().split("*/")[0]
    text = "\n".join(line.removeprefix(" *").removeprefix(" ") for line in header.splitlines()[1:]).strip()
    assert (REPO / "third_party/licenses/robin-map-LICENSE.txt").read_text().strip() == text
