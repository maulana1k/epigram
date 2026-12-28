"""What `epigram build` accepts in requirements.txt, what it refuses, and that a refusal never repeats a secret."""

from __future__ import annotations

from pathlib import Path

import pytest
from epigram.conventions.requirements import RequirementsError, export_hint, load, read

SECRET = "hunter2-very-private"


def project(tmp_path: Path, text: str, **files: str) -> Path:
    (tmp_path / "requirements.txt").write_text(text)
    for name, body in files.items():
        path = tmp_path / name.replace("__", "/").replace("_txt", ".txt").replace("_toml", ".toml")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return tmp_path


def test_no_file(tmp_path: Path) -> None:
    assert read(tmp_path) is None and load(tmp_path) is None


def test_ordinary_lines(tmp_path: Path) -> None:
    reqs = load(project(tmp_path, """\ufeff# my packages
PyYAML==6.0  # comment
requests[socks, Security]>=2,<3 ; python_version > "3.8"
Foo.Bar_baz
long-one \\
    >=1.0
--pre
--extra-index-url https://download.example.org/whl/cpu
pkg @ https://files.example.org/pkg-1.0-py3-none-any.whl
tool @ git+https://git.example.org/team/tool@v1.2
epigram
"""))
    assert reqs is not None
    assert reqs.packages == {
        "pyyaml": frozenset(), "requests": frozenset({"socks", "security"}), "foo-bar-baz": frozenset(),
        "long-one": frozenset(), "pkg": frozenset(), "tool": frozenset(), "epigram": frozenset(),
    }
    assert reqs.files == ("requirements.txt",) and reqs.paths == ()
    assert not reqs.hashed and not reqs.unnamed


def test_utf16_file_from_powershell(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_bytes("PyYAML==6.0\r\n".encode("utf-16"))
    assert set(load(tmp_path).packages) == {"pyyaml"}


def test_other_files_and_local_packages(tmp_path: Path) -> None:
    root = project(tmp_path, "-r reqs/base.txt\n-c reqs/limits.txt\n./vendor/tool-1.0-py3-none-any.whl\nlibs/mylib\n"
                   "--find-links vendor\n",
                   reqs__base_txt="alpha\n--requirement=more.txt\n", reqs__more_txt="beta\n", reqs__limits_txt="gamma<2\n",
                   libs__mylib__pyproject_toml="")
    (root / "vendor").mkdir()
    (root / "vendor/tool-1.0-py3-none-any.whl").write_bytes(b"")
    reqs = load(root)
    assert reqs.files == ("requirements.txt", "reqs/base.txt", "reqs/more.txt", "reqs/limits.txt")
    assert reqs.paths == ("vendor/tool-1.0-py3-none-any.whl", "libs/mylib", "vendor")
    assert set(reqs.packages) == {"alpha", "beta", "tool"}  # a constraint installs nothing
    assert reqs.unnamed  # the name of the source folder is not known without building it


def test_hashes_and_index_options(tmp_path: Path) -> None:
    reqs = load(project(tmp_path, "-i https://pkg.example.org/simple\nalpha==1 \\\n    --hash=sha256:" + "0a" * 32 + "\n"))
    assert reqs.hashed and set(reqs.packages) == {"alpha"}
    assert reqs.index_args == ("--index-url", "https://pkg.example.org/simple")


REFUSED = {
    "-e .": "already in the image",
    ".": "already in the image",
    "-e ./libs/x": "without -e",
    "--editable=git+https://git.example.org/x#egg=x": "without -e",
    "/opt/pkg.whl": "outside the project",
    "../shared": "outside the project",
    "-r ../base.txt": "outside the project",
    "-r missing.txt": "does not exist",
    "./missing-1.0.whl": "does not exist",
    "-r https://example.org/r.txt": "URL",
    "-r requirements.txt": "includes itself",
    "pkg @ file:///opt/pkg.whl": "file:",
    "http://example.org/pkg-1.0.tar.gz": "https",
    "--index-url http://pkg.example.org/simple": "https",
    "--trusted-host pkg.example.org": "--trusted-host",
    "git+ssh://git@git.example.org/team/x.git": "SSH",
    "git+http://git.example.org/x": "https",
    "hg+https://example.org/x": "git",
    "epigram @ git+https://git.example.org/epigram": "epigram",
    "./tests/x-1.0.whl": "kept out of the image build",
    "--index-url https://${USER_NAME}:${PASS_WORD}@pkg.example.org/simple": "PASS_WORD",
    "alpha==${VERSION}": "VERSION",
    "--frobnicate yes": "--frobnicate",
    "what is this": "cannot read",
    "./a dir/x.whl": "characters",
    './x"$(id)".whl': "characters",
}


@pytest.mark.parametrize("line", REFUSED)
def test_refused_with_a_reason_and_a_line_number(tmp_path: Path, line: str) -> None:
    root = project(tmp_path, f"alpha\n{line}\n", tests__x="", libs__x__pyproject_toml="")
    with pytest.raises(RequirementsError) as exc:
        load(root)
    assert "requirements.txt:2: " in str(exc.value) and REFUSED[line] in str(exc.value), str(exc.value)


LOGINS = [
    f"--index-url https://user:{SECRET}@pkg.example.org/simple",
    f"-i https://{SECRET}@pkg.example.org/simple",
    f"--extra-index-url=https://__token__:{SECRET}@pkg.example.org/simple",
    f"alpha @ git+https://{SECRET}@git.example.org/team/alpha",
    f"alpha @ https://files.example.org/alpha.whl?token={SECRET}",
    f"alpha @ https://files.example.org/alpha.whl?X-Amz-Signature={SECRET}",
    f"# was: https://user:{SECRET}@pkg.example.org/simple",
    f"alpha # https://user:{SECRET}@pkg.example.org",
    "--index-url https://pkg.example.org/aB3dE5gH7jK9mN1pQ/simple",
    "--find-links https://pkg.example.org/ghp_abcdefghij0123456789",
    f"--index-url https://user:{SECRET}/x@pkg.example.org/simple",
    f"--index-url 'https://user:{SECRET}@pkg.example.org/simple'",
    f"--password={SECRET}",
    f"-ihttps://user:{SECRET}@pkg.example.org/simple",
]


@pytest.mark.parametrize("line", LOGINS)
@pytest.mark.parametrize("nested", [False, True])
def test_a_login_is_refused_and_never_repeated(tmp_path: Path, line: str, nested: bool) -> None:
    root = project(tmp_path, "-r other.txt\n", other_txt=line + "\n") if nested else project(tmp_path, line + "\n")
    with pytest.raises(RequirementsError) as exc:
        load(root)
    text = str(exc.value) + repr(read(root))
    assert ("other.txt:1" if nested else "requirements.txt:1") in text
    for part in (SECRET, "hunter2", "aB3dE5", "ghp_"):
        assert part not in text
    if "password=" not in line and "/x@" not in line:
        assert "login" in str(exc.value) and "PIP_CONFIG_FILE" in str(exc.value)


def test_example_urls_in_comments_are_fine(tmp_path: Path) -> None:
    load(project(tmp_path, "# https://${PIP_USER}:${PIP_PASS}@pkg.example.org or https://<user>:<password>@pkg.example.org\n"))


def test_every_problem_is_listed(tmp_path: Path) -> None:
    with pytest.raises(RequirementsError) as exc:
        load(project(tmp_path, "-e .\nalpha\n../x\n"))
    assert "requirements.txt:1: " in str(exc.value) and "requirements.txt:3: " in str(exc.value)


def test_hashes_and_epigram_do_not_mix(tmp_path: Path) -> None:
    with pytest.raises(RequirementsError, match="epigram"):
        load(project(tmp_path, "epigram==0.1.0 --hash=sha256:" + "0a" * 32 + "\n"))


def test_a_link_out_of_the_project_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("alpha\n")
    (root / "requirements.txt").symlink_to(tmp_path / "outside.txt")
    with pytest.raises(RequirementsError, match="outside the project"):
        load(root)


def test_export_hint(tmp_path: Path) -> None:
    assert export_hint(tmp_path) is None
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    assert export_hint(tmp_path) is None  # settings of a tool, no packages
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\ndependencies = ["epigram"]\n')
    assert export_hint(tmp_path) is None  # nothing that is missing from the image
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\ndependencies = ["alpha"]\n')
    assert "uv pip compile pyproject.toml" in export_hint(tmp_path)
    (tmp_path / "uv.lock").write_text("")
    hint = export_hint(tmp_path)
    assert "uv export" in hint and "\n" not in hint
    (tmp_path / "requirements.txt").write_text("alpha\n")
    assert export_hint(tmp_path) is None
