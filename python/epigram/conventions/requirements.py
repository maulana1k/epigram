"""`requirements.txt` in the project root: the Python packages `epigram build` installs in the image next to epigram.

pip reads the file itself during the image build. This module reads it first, to know which files the build needs, and to
stop before the build on what cannot work there (`-e`, paths outside the project, SSH) or must not be there: a login in
the file would end up in the build cache. Messages name the file, the line and the reason, never the text of the line.
"""

from __future__ import annotations

import codecs
import re
import shlex
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from epigram.errors import EpigramError

FILE = "requirements.txt"
EPIGRAM = "epigram"

# Kept out of the build context by templates/Dockerfile.dockerignore.
_IGNORED = {"models", "epigram-data", ".venv", ".git", ".epigram", "tests", "__pycache__"}
_ARCHIVE = (".whl", ".tar.gz", ".tgz", ".zip", ".tar.bz2", ".tar.xz")
_FLAGS = ("--pre", "--prefer-binary", "--require-hashes", "--no-index")
_VALUES = {"-r": "--requirement", "-c": "--constraint", "-i": "--index-url", "-f": "--find-links", "-e": "--editable"}
_KNOWN = {*_VALUES.values(), "--extra-index-url", "--no-binary", "--only-binary", "--trusted-host"}

_COMMENT = re.compile(r"(^|\s+)#.*$")
_VARIABLE = re.compile(r"\$\{([A-Z0-9_]+)\}")
_OPTION = re.compile(r"--?[A-Za-z][A-Za-z-]*")
_NAME = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[([A-Za-z0-9._,\s-]*)\])?\s*(?=$|[<>=!~;@(])")
_PATH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._+/-]*")  # goes into the Dockerfile
_URL = re.compile(r"(?:git\+)?https://[A-Za-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9._~:/%+@=,&?#\[\]-]*)?")

# A login: `user:password@` or `token@` before the host, a secret-like query parameter, or a known token format.
_USERINFO = re.compile(r"://([^/\s@]+)@")
_PLACEHOLDER = re.compile(r"(?:\$\{\w+\}|\$\w+|<[^<>]*>)(?::(?:\$\{\w+\}|\$\w+|<[^<>]*>))?")
_QUERY = re.compile(r"[?&][\w.-]*(?:token|key|secret|passw|sig|auth|credential)[\w.-]*=[^&\s#]", re.IGNORECASE)
_TOKEN = re.compile(r"(?<![A-Za-z0-9])(?:gh[a-z]_|github_pat_|glpat-|pypi-|xox[a-z]-|AKIA|AIza)[A-Za-z0-9_-]{12,}")
_OPAQUE_PART = re.compile(r"(?=[^/]*[0-9])(?=[^/]*[A-Za-z])[A-Za-z0-9_]{16,}")  # a path part of an index address

_LOGIN = ("it holds a login or token. Remove it here and change it at the package index, because this file is usually "
          "committed. For a private index, put the address with its login in a pip configuration file outside the project "
          "and set PIP_CONFIG_FILE to it (docs: guides/deploy)")


class RequirementsError(EpigramError):
    """requirements.txt cannot be used for an image; the message lists every problem."""


@dataclass(frozen=True, slots=True)
class Problem:
    file: str
    line: int
    reason: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.reason}"


@dataclass(slots=True)
class Requirements:
    """What the file and the files it includes ask for. Paths are relative to the project root."""

    files: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()  # wheels, archives and source folders inside the project
    packages: dict[str, frozenset[str]] = field(default_factory=dict)  # normalised name: extras
    unnamed: bool = False  # a line installs a package whose name only a build would tell
    hashed: bool = False
    index_args: tuple[str, ...] = ()  # where packages come from, as pip arguments
    problems: tuple[Problem, ...] = ()

    def manifest(self) -> dict[str, object]:
        return {"files": list(self.files), "packages": sorted(self.packages), "hashed": self.hashed}


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read(root: Path) -> Requirements | None:
    """The project's requirements, with `problems` for what an image build cannot use; None without the file."""
    root = Path(root).resolve()
    if not (root / FILE).exists() and not (root / FILE).is_symlink():
        return None
    reader = _Reader(root)
    reader.file(FILE, FILE, 1, constraint=False, stack=())
    return reader.result()


def load(root: Path) -> Requirements | None:
    """Like `read`, but raises RequirementsError when there is a problem."""
    found = read(root)
    if found is not None and found.problems:
        raise RequirementsError("requirements.txt cannot be installed in the image:\n"
                                + "\n".join(f"  - {p}" for p in found.problems))
    return found


def export_hint(root: Path) -> str | None:
    """One line for a project that lists its packages in pyproject.toml or a lock file only, or None."""
    root = Path(root)
    if (root / FILE).exists():
        return None
    start = "the image installs packages from requirements.txt only, and this project has none. Write it with: "
    if (root / "uv.lock").is_file():
        return f"{start}uv export --no-dev --no-emit-project --no-emit-package {EPIGRAM} --no-hashes -o {FILE}"
    try:
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")).get("project")
    except (OSError, ValueError):
        return None
    listed = project.get("dependencies") if isinstance(project, dict) else None
    names = [m[1] for x in listed if isinstance(x, str) and (m := _NAME.match(x))] if isinstance(listed, list) else []
    if all(normalise(n) == EPIGRAM for n in names):
        return None
    return f"{start}uv pip compile pyproject.toml --no-emit-package {EPIGRAM} -o {FILE}"


def _text(data: bytes) -> str:
    for bom, encoding in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")):
        if data.startswith(bom):
            return data[len(bom):].decode(encoding)
    return data.decode("utf-8")


def _logical_lines(text: str) -> Iterator[tuple[int, str]]:
    """(first line number, line) without comments, with `\\` continuations joined, as pip reads them."""
    start, parts = 0, []
    for number, raw in enumerate(text.splitlines(), 1):
        start = start or number
        if raw.endswith("\\") and not raw.lstrip().startswith("#"):
            parts.append(raw[:-1])
            continue
        line = _COMMENT.sub("", "".join([*parts, raw])).strip()
        if line:
            yield start, line
        start, parts = 0, []
    if line := _COMMENT.sub("", "".join(parts)).strip():
        yield start, line


def _has_login(line: str) -> bool:
    return bool(_QUERY.search(line) or _TOKEN.search(line)
                or any(not _PLACEHOLDER.fullmatch(m[1]) and not (m[1] == "git" and "ssh://" in line)
                       for m in _USERINFO.finditer(line)))


class _Refused(Exception):
    """Why a line cannot be used."""


class _Reader:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.files: list[str] = []
        self.paths: list[str] = []
        self.packages: dict[str, frozenset[str]] = {}
        self.index_args: list[str] = []
        self.problems: list[Problem] = []
        self.epigram_line: tuple[str, int] | None = None
        self.unnamed = self.hashed = False

    def result(self) -> Requirements:
        if self.hashed and self.epigram_line is not None:
            self.problems.append(Problem(*self.epigram_line, f"a file with hashes cannot list {EPIGRAM}, which the image gets from "
                                         "its release or --wheel. Remove this line"))
        return Requirements(tuple(self.files), tuple(dict.fromkeys(self.paths)), self.packages, self.unnamed, self.hashed,
                            tuple(self.index_args), tuple(self.problems))

    def file(self, rel: str, source: str, line: int, *, constraint: bool, stack: tuple[str, ...]) -> None:
        """Read one file. `source` and `line` say where it is named."""
        if rel in stack:
            self.problems.append(Problem(source, line, "the file includes itself"))
            return
        if rel in self.files:
            return
        try:
            self.inside(rel)
            text = _text((self.root / rel).read_bytes())
        except _Refused as exc:
            self.problems.append(Problem(source, line, str(exc)))
            return
        except (OSError, UnicodeDecodeError):
            self.problems.append(Problem(source, line, f"cannot read {rel} as a UTF-8 text file"))
            return
        self.files.append(rel)
        # Comments and continued lines too: whatever is in the file reaches the build.
        logins = {n for n, raw in enumerate(text.splitlines(), 1) if _has_login(raw)}
        self.problems += [Problem(rel, n, _LOGIN) for n in sorted(logins)]
        for number, content in _logical_lines(text):
            if number in logins:
                continue
            try:
                self.line(rel, number, content, constraint=constraint, stack=(*stack, rel))
            except _Refused as exc:
                self.problems.append(Problem(rel, number, str(exc)))

    def line(self, rel: str, number: int, content: str, *, constraint: bool, stack: tuple[str, ...]) -> None:
        if names := _VARIABLE.findall(content):
            raise _Refused(f"{', '.join(names)}: environment variables are not set while the image is built. Write the value "
                           "here, or use a pip configuration file for a private index (docs: guides/deploy)")
        if content.startswith("-"):
            self.option(rel, number, content, constraint=constraint, stack=stack)
            return
        spec, *options = re.split(r"\s+(?=--?[A-Za-z])", content)
        self.hashed |= any(o.startswith("--hash") for o in options)
        self.requirement(rel, number, spec.strip(), constraint=constraint)

    def option(self, rel: str, number: int, content: str, *, constraint: bool, stack: tuple[str, ...]) -> None:
        try:
            words = shlex.split(content)
        except ValueError:
            raise _Refused("cannot read this line") from None
        while words:
            word = words.pop(0)
            name, equals, value = word.partition("=")
            if word[:2] in _VALUES and not word.startswith("--"):
                name, equals, value = word[:2], word[2:], word[2:].removeprefix("=")
            name = _VALUES.get(name, name)
            if name in _FLAGS and not equals:
                self.hashed |= name == "--require-hashes"
                if name == "--no-index":
                    self.index_args.append(name)
                continue
            if name not in _KNOWN:
                shown = _OPTION.match(name)
                raise _Refused(f"{shown[0] if shown else 'this option'} is not supported in an image build")
            if not equals:
                if not words:
                    raise _Refused(f"{name} needs a value")
                value = words.pop(0)
            self.value(rel, number, name, value, constraint=constraint, stack=stack)

    def value(self, rel: str, number: int, name: str, value: str, *, constraint: bool, stack: tuple[str, ...]) -> None:
        if name in ("--requirement", "--constraint"):
            if "://" in value:
                raise _Refused(f"{name} with a URL is not supported. Copy that file into the project")
            path = self.local(value, base=Path(rel).parent)
            self.file(path, rel, number, constraint=constraint or name == "--constraint", stack=stack)
        elif name == "--editable":
            if value.rstrip("/") in ("", "."):
                raise _Refused("the project's own code is already in the image. Remove this line")
            if "://" in value:
                raise _Refused("an image cannot hold an editable install. Write the same address without -e")
            raise _Refused("an image cannot hold an editable install, which is a link to your folder. Write the path without "
                           "-e, for example ./libs/<package>")
        elif name in ("--index-url", "--extra-index-url"):
            self.index_args += [name, self.index_url(value)]
        elif name == "--find-links":
            if "://" in value:
                self.index_args += [name, self.index_url(value)]
                return
            beside = Path(rel).parent / value  # pip looks next to the file first
            path = self.local(value, base=Path(rel).parent if (self.root / beside).exists() else Path())
            self.paths.append(path)
            self.index_args += [name, path]
        elif name == "--trusted-host":
            raise _Refused("--trusted-host turns off the check that packages come from the real index. Use an https index; if "
                           "you must, set trusted-host in a pip configuration file (docs: guides/deploy)")

    def requirement(self, rel: str, number: int, spec: str, *, constraint: bool) -> None:
        match = _NAME.match(spec)
        archive = spec.partition(";")[0].partition("[")[0].strip().lower().endswith(_ARCHIVE)
        named_address = match is not None and spec[match.end():].lstrip().startswith("@")
        if match and (named_address or not archive):
            name, rest = normalise(match[1]), spec[match.end():].lstrip()
            extras = frozenset(normalise(e.strip()) for e in (match[2] or "").split(",") if e.strip())
            if name == EPIGRAM:
                if rest.startswith("@"):
                    raise _Refused(f"the image gets {EPIGRAM} from its release or --wheel. Remove this line")
                self.epigram_line = self.epigram_line or (rel, number)
            if rest.startswith("@"):
                self.direct(rest[1:].split(";")[0].strip())
            if not constraint:
                self.packages[name] = self.packages.get(name, frozenset()) | extras
            return
        target = re.split(r"\s+;|;\s", spec)[0].strip()
        if "://" in target or target.lower().startswith("file:"):
            self.direct(target)
            named = re.search(r"[#&]egg=([A-Za-z0-9._-]+)", target)
            self.named(named[1] if named else self.wheel_name(target.partition("#")[0]), constraint=constraint)
            return
        path, bracket, extras = target.partition("[")
        if not archive and "/" not in path and not path.startswith("."):
            raise _Refused("cannot read this line as a package, a path or an option")
        if path.rstrip("/") in ("", "."):
            raise _Refused("the project's own code is already in the image. Remove this line")
        path = self.local(path, base=Path())
        full = self.root / path
        if full.is_dir() and not any((full / f).is_file() for f in ("pyproject.toml", "setup.py")):
            raise _Refused(f"{path} is a folder without a pyproject.toml or setup.py, so pip cannot install it")
        self.paths.append(path)
        self.named(self.wheel_name(path), constraint=constraint,
                   extras=frozenset(normalise(e.strip()) for e in extras.rstrip("]").split(",") if e.strip()) if bracket else frozenset())

    @staticmethod
    def wheel_name(address: str) -> str | None:
        name = address.rsplit("/", 1)[-1]
        return name.split("-")[0] if name.endswith(".whl") else None

    def named(self, name: str | None, *, constraint: bool, extras: frozenset[str] = frozenset()) -> None:
        if name is None:
            self.unnamed = True
        elif normalise(name) == EPIGRAM:
            raise _Refused(f"the image gets {EPIGRAM} from its release or --wheel. Remove this line")
        elif not constraint:
            self.packages[normalise(name)] = self.packages.get(normalise(name), frozenset()) | extras

    def inside(self, rel: str) -> None:
        path = self.root / rel
        if not path.resolve().is_relative_to(self.root):
            raise _Refused("the path is outside the project, and the image is built from the project folder only")
        first = Path(rel).parts[0] if Path(rel).parts else ""
        if first in _IGNORED or any(p.startswith(".env") for p in Path(rel).parts):
            raise _Refused(f"{rel} is in a place that is kept out of the image build. Move it, for example to vendor/")
        if not path.exists():
            raise _Refused(f"{rel} does not exist")

    def local(self, value: str, *, base: Path) -> str:
        """A path of the file as a checked path relative to the project root."""
        if value.startswith(("/", "~")) or re.match(r"[A-Za-z]:[\\/]", value):
            raise _Refused("the path is outside the project or absolute, and the image is built from the project folder "
                           "only. Copy the file into the project and write a relative path")
        parts: list[str] = []
        for part in (base / value).as_posix().split("/"):
            if part == "..":
                if not parts:
                    raise _Refused("the path is outside the project, and the image is built from the project folder only")
                parts.pop()
            elif part not in ("", "."):
                parts.append(part)
        rel = "/".join(parts)
        if not rel:
            raise _Refused("the path is the project folder itself. Name a folder inside it")
        if not _PATH.fullmatch(rel):
            raise _Refused("the path has characters other than letters, digits and . _ + - /. Rename the file or folder")
        self.inside(rel)
        return rel

    def index_url(self, url: str) -> str:
        self.direct(url)
        if url.startswith("git+"):
            raise _Refused("a package index needs an https address")
        if any(_OPAQUE_PART.fullmatch(p) for p in url.partition("://")[2].split("/")[1:]):
            raise _Refused(_LOGIN)
        return url

    def direct(self, url: str) -> None:
        scheme = url.partition(":")[0].lower()
        if scheme == "file":
            raise _Refused("a file: address points at this machine. Copy the file into the project and write a relative path")
        if "ssh" in scheme or url.startswith("git@"):
            raise _Refused("the image build has no SSH key. Use a git+https address of a public repository, or build a wheel "
                           "and put it in the project, for example in vendor/")
        if scheme in ("http", "git+http", "git+git", "git"):
            raise _Refused("the address is not encrypted, so the package could be changed on the way. Use https")
        if scheme not in ("https", "git+https"):
            raise _Refused("only https and git+https addresses are supported")
        if not _URL.fullmatch(url):
            raise _Refused("cannot read the address on this line")
