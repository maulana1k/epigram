"""requirements.txt in the image. No Docker: the RUN lines of the Dockerfile are run here with /bin/sh, a real pip (the one
bundled with Python) and a folder of tiny wheels in place of the package index, so resolution, conflicts and hashes are
pip's own. The COPY lines are carried out on temporary folders."""

from __future__ import annotations

import ensurepip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from epigram._version import __version__
from epigram.cli.main import main

PIP = next(iter(Path(ensurepip.__file__).parent.glob("_bundled/pip-*.whl")), None)
needs_pip = pytest.mark.skipif(PIP is None, reason="this Python has no bundled pip")
SECRET = "hunter2-very-private"


def wheel(folder: Path, name: str, version: str, requires: tuple[str, ...] = (), code: str = "", module: str = "") -> Path:
    dist, module = name.replace("-", "_"), module or name.replace("-", "_")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{dist}-{version}-py3-none-any.whl"
    info = f"{dist}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\nProvides-Extra: byok\n"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{module}/__init__.py", f"version = {version!r}\n")
        z.writestr(f"{module}/app.py", code)
        z.writestr(f"{info}/METADATA", meta + "".join(f"Requires-Dist: {r}\n" for r in requires))
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(f"{info}/RECORD", "")
    return path


class Image:
    """Carries out the Dockerfile that `epigram build` wrote."""

    def __init__(self, tmp: Path, project: Path):
        self.tmp, self.project, self.index = tmp, project, tmp / "index"
        self.release = tmp / "release"
        for version in ("1.0", "2.0"):
            wheel(self.index, "pydantic", version)
        wheel(self.index, "extra-crypto", "1.0")
        wheel(self.index, "alpha", "1.0", ("beta",))
        wheel(self.index, "beta", "1.0")
        self.epigram = wheel(self.release / f"expanded_assets/v{__version__}", "epigram", __version__,
                             ("pydantic>=2", 'extra-crypto; extra == "byok"'), "import pydantic\n", "epigram")
        (tmp / "bin").mkdir()
        shim = tmp / "bin/pip"
        shim.write_text(f'#!/bin/sh\necho "$@" >> "{tmp}/pip.log"\nexec "{sys.executable}" "{PIP}/pip" "$@"\n')
        shim.chmod(0o755)
        (tmp / "bin/python").symlink_to(sys.executable)

    def map(self, text: str, stage: str) -> str:
        return re.sub(r"(?<![\w.])/(wheels|epigram|locked|src|req|app)\b", rf"{self.tmp}/{stage}/\1", text)

    def build(self, **args: str) -> subprocess.CompletedProcess:
        for stage in ("build", "runtime"):
            shutil.rmtree(self.tmp / stage, ignore_errors=True)
            (self.tmp / stage).mkdir()
        site = self.tmp / "runtime/site"
        text = (self.project / ".epigram/output/Dockerfile").read_text()
        env = {"PATH": f"{self.tmp}/bin{os.pathsep}/usr/bin{os.pathsep}/bin", "HOME": str(self.tmp), "PIP_NO_INDEX": "1",
               "PIP_FIND_LINKS": str(self.index), "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_CONFIG_FILE": os.devnull}
        done = subprocess.CompletedProcess([], 0, "", "")
        stage, cwd = "", self.tmp
        lines = [x for x in text.splitlines() if not x.lstrip().startswith("#")]
        for line in "\n".join(lines).replace("\\\n", " ").splitlines():
            word, _, rest = line.partition(" ")
            if word == "FROM":
                stage, cwd = rest.split(" AS ")[1], self.tmp
                if stage == "runtime":
                    env |= {"PIP_TARGET": str(site), "PYTHONPATH": str(site)}
            elif word == "ARG" and stage:
                key, _, default = rest.partition("=")
                env[key] = args.get(key, str(self.release) if key == "EPIGRAM_RELEASE" else default.strip('"'))
                env[key] = self.map(env[key], stage) if key == "EPIGRAM_REQUIREMENT" else env[key]
            elif word == "WORKDIR":
                cwd = Path(self.map(rest, stage))
                cwd.mkdir(parents=True, exist_ok=True)
            elif word == "COPY":
                self.copy(rest, stage, cwd)
            elif word == "RUN" and not re.match(r"apt-get|useradd|mkdir -p /app", rest):
                command = self.map(re.sub(r"^--mount=\S+\s+", "", rest), stage)
                done = subprocess.run(["/bin/sh", "-c", command], check=False, cwd=cwd, env=env, capture_output=True, text=True)
                if done.returncode:
                    return done
        return done

    def copy(self, rest: str, stage: str, cwd: Path) -> None:
        words = json.loads(rest) if rest.startswith("[") else [w for w in rest.split() if not w.startswith("--")]
        source = self.tmp / "build" / words[0].lstrip("/") if "--from=build" in rest else self.project / words[0]
        dest = cwd / self.map(words[1], stage)
        if source.is_dir():
            shutil.copytree(source, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
        else:
            dest = dest / source.name if words[1].endswith("/") else dest
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)

    def installed(self) -> set[str]:
        return {p.name.removesuffix(".dist-info") for p in (self.tmp / "runtime/site").glob("*.dist-info")}


@pytest.fixture
def image(tmp_path: Path, monkeypatch) -> Image:
    for name in ("EPIGRAM_REQUIREMENT", "EPIGRAM_PROFILE", "PIP_CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)
    project = tmp_path / "proj"
    assert main(["new", str(project)]) == 0
    return Image(tmp_path, project)


def write(image: Image, text: str | None) -> str:
    if text is not None:
        (image.project / "requirements.txt").write_text(text)
    assert main(["--root", str(image.project), "build"]) == 0
    return (image.project / ".epigram/output/Dockerfile").read_text()


def manifest(image: Image) -> dict:
    return json.loads((image.project / ".epigram/output/manifest.json").read_text())


EPIGRAM_DIST = f"epigram-{__version__}"


@needs_pip
def test_without_the_file_the_image_holds_epigram_only(image):
    dockerfile = write(image, None)
    assert "requirements" not in dockerfile and "--mount" not in dockerfile and "/req" not in dockerfile
    assert manifest(image)["requirements"] is None
    r = image.build()
    assert r.returncode == 0, r.stderr
    assert image.installed() == {EPIGRAM_DIST, "pydantic-2.0"}


@needs_pip
def test_packages_are_resolved_together_with_epigram(image):
    write(image, "alpha\npydantic\nepigram[byok]\n")
    assert manifest(image)["requirements"] == {
        "files": ["requirements.txt"], "packages": ["alpha", "epigram", "pydantic"], "hashed": False}
    r = image.build()
    assert r.returncode == 0, r.stderr
    assert image.installed() == {EPIGRAM_DIST, "pydantic-2.0", "alpha-1.0", "beta-1.0", "extra_crypto-1.0"}


@needs_pip
@pytest.mark.parametrize("requirement", [None, "/src/own.whl", "/src/.epigram/output/wheels/own.whl"])
def test_a_conflict_stops_the_build_with_pips_message(image, requirement):
    write(image, "pydantic<2\n")
    args = {}
    if requirement:
        target = image.project / Path(requirement).relative_to("/src").parent / image.epigram.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(image.epigram, target)
        args["EPIGRAM_REQUIREMENT"] = str(Path(requirement).parent / image.epigram.name)
    r = image.build(**args)
    assert r.returncode != 0
    assert "conflict" in r.stderr and "epigram" in r.stderr and "pydantic<2" in r.stderr
    assert not (image.tmp / "runtime/site").exists()


@needs_pip
def test_an_image_in_which_epigram_does_not_import_fails(image):
    """A package can break epigram without a conflict that pip knows about."""
    write(image, "alpha\n")
    wheel(image.epigram.parent, "epigram", __version__, ("pydantic>=2",), "import not_there\n", "epigram")
    r = image.build()
    assert r.returncode != 0 and "not_there" in r.stderr


@needs_pip
def test_hashes_are_checked_and_epigram_is_still_resolved_with_them(image):
    def line(name: str, version: str, digest: str = "") -> str:
        data = (image.index / f"{name}-{version}-py3-none-any.whl").read_bytes()
        return f"{name}=={version} --hash=sha256:{digest or hashlib.sha256(data).hexdigest()}\n"

    write(image, line("alpha", "1.0") + line("beta", "1.0"))
    assert manifest(image)["requirements"]["hashed"] is True
    r = image.build()
    assert r.returncode == 0, r.stderr
    assert image.installed() == {EPIGRAM_DIST, "pydantic-2.0", "alpha-1.0", "beta-1.0"}

    write(image, line("alpha", "1.0", "0" * 64) + line("beta", "1.0"))
    r = image.build()
    assert r.returncode != 0 and "HASH" in r.stderr.upper()

    write(image, line("alpha", "1.0"))  # beta has no hash
    assert image.build().returncode != 0

    write(image, line("pydantic", "1.0"))
    r = image.build()
    assert r.returncode != 0 and "conflict" in r.stderr and "epigram" in r.stderr


BACKEND = """
import zipfile
def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    with zipfile.ZipFile(f"{wheel_directory}/mylib-3.0-py3-none-any.whl", "w") as z:
        z.writestr("mylib.py", "")
        z.writestr("mylib-3.0.dist-info/METADATA", "Metadata-Version: 2.1\\nName: mylib\\nVersion: 3.0\\n")
        z.writestr("mylib-3.0.dist-info/WHEEL", "Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
        z.writestr("mylib-3.0.dist-info/RECORD", "")
    return "mylib-3.0-py3-none-any.whl"
"""


@needs_pip
def test_nested_files_local_wheels_and_source_folders(image):
    root = image.project
    wheel(root / "vendor", "delta", "1.0", ("epsilon",))
    wheel(root / "links", "epsilon", "1.0")
    (root / "libs/mylib").mkdir(parents=True)
    (root / "libs/mylib/pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "backend"\nbackend-path = ["."]\n')
    (root / "libs/mylib/backend.py").write_text(BACKEND)
    (root / "reqs").mkdir()
    (root / "reqs/base.txt").write_text("alpha\n-c limits.txt\n")
    (root / "reqs/limits.txt").write_text("beta==1.0\n")
    write(image, "-r reqs/base.txt\n./vendor/delta-1.0-py3-none-any.whl\n./libs/mylib\n--find-links links\n")
    r = image.build()
    assert r.returncode == 0, r.stderr
    assert image.installed() == {
        EPIGRAM_DIST, "pydantic-2.0", "alpha-1.0", "beta-1.0", "delta-1.0", "epsilon-1.0", "mylib-3.0"}


def test_layer_order(image):
    """What changes often comes late: app code must not install the packages again."""
    dockerfile = write(image, "alpha\n")
    app = dockerfile.index("COPY . /src")
    assert dockerfile.index('COPY ["requirements.txt"') < dockerfile.index("-r requirements.txt") < app
    assert dockerfile.count("--mount=type=secret,id=pip,target=/etc/pip.conf") == 2
    runtime = dockerfile[dockerfile.index("AS runtime"):]
    assert "requirements" not in runtime and "--no-index /wheels/*.whl" in runtime
    for line in dockerfile.replace("\\\n", " ").splitlines():
        if line.startswith("RUN "):
            command = re.sub(r"^--mount=\S+\s+", "", line[4:])
            subprocess.run(["/bin/sh", "-n"], input=command, text=True, check=True, capture_output=True)


@needs_pip
def test_a_wheel_of_epigram_outside_src_or_copied_early_is_not_installed_twice(image):
    from epigram.cli.cmd_build import build_manifest, write_output
    from epigram.config import load_config

    write(image, "alpha\n")
    config = load_config(image.project, "prod")
    write_output(config, build_manifest(config), wheels=True)
    folder = image.project / ".epigram/output/wheels"
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(image.epigram, folder / image.epigram.name)
    dockerfile = (image.project / ".epigram/output/Dockerfile").read_text()
    assert dockerfile.index("COPY .epigram/output/wheels") < dockerfile.index("COPY . /src")
    r = image.build(EPIGRAM_REQUIREMENT=f"/src/.epigram/output/wheels/{image.epigram.name}[byok]")
    assert r.returncode == 0, r.stderr
    assert image.installed() == {EPIGRAM_DIST, "pydantic-2.0", "alpha-1.0", "beta-1.0", "extra_crypto-1.0"}
    assert (image.tmp / "pip.log").read_text().count("wheel --no-cache-dir") == 1


def test_a_login_stops_the_build_and_is_nowhere(image, capfd):
    (image.project / "requirements.txt").write_text(f"--index-url https://me:{SECRET}@pkg.example.org/simple\nalpha\n")
    for args in (["build"], ["build", "--json"], ["doctor"], ["check"], ["build", "--image", "x"]):
        code = main(["--root", str(image.project), *args])
        assert (code == 1) is (args[0] == "build"), args
    seen = capfd.readouterr()
    assert SECRET not in seen.out + seen.err and "requirements.txt:1" in seen.err
    assert not (image.project / ".epigram/output/Dockerfile").exists()
    assert not any(SECRET.encode() in p.read_bytes() for p in (image.project / ".epigram").rglob("*") if p.is_file())


def test_pyproject_without_a_requirements_file(image, capfd):
    (image.project / "pyproject.toml").write_text('[project]\nname = "x"\ndependencies = ["alpha"]\n')
    write(image, None)
    assert "uv pip compile pyproject.toml" in capfd.readouterr().out


def test_private_index_settings_travel_as_a_build_secret(image, tmp_path, monkeypatch, capfd):
    from epigram.cli.cmd_build import docker_build_command, pip_config

    config = tmp_path / "pip.conf"
    config.write_text(f"[global]\nindex-url = https://me:{SECRET}@pkg.example.org/simple\n")
    monkeypatch.setenv("PIP_CONFIG_FILE", str(config))
    assert pip_config(image.project) is None  # no requirements.txt: nothing to install
    write(image, "alpha\n")
    assert pip_config(image.project) == config
    command = docker_build_command(image.project, "x", None, pip_config=config)
    assert command[command.index("--secret") + 1] == f"id=pip,src={config}"
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    assert pip_config(image.project) is None
    seen = capfd.readouterr()
    assert SECRET not in seen.out + seen.err
    assert not any(SECRET.encode() in p.read_bytes() for p in (image.project / ".epigram").rglob("*") if p.is_file())


def test_doctor_reports_the_file(image, capfd):
    (image.project / "requirements.txt").write_text("alpha\nhttpx\n-e .\n")
    main(["--root", str(image.project), "doctor"])
    out = capfd.readouterr().out
    assert "requirements.txt:3" in out
    (image.project / "requirements.txt").write_text("alpha\nhttpx\n")
    main(["--root", str(image.project), "doctor"])
    out = capfd.readouterr().out
    assert "2 package(s)" in out and "not installed here: alpha" in out
