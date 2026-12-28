"""Discover prompt files in ``prompts/`` and record their versions (F210, F211, F408).

- ``discover_prompts(root)`` loads every ``prompts/<name>.<version>.md`` (top level only; names starting with ``.``
  are skipped). ``name`` is ``[a-z0-9_-]{1,64}``, ``version`` is ``v<integer>`` from v1, no leading zero (as the `epigram check` F408 stage). Optional TOML front matter between
  two ``+++`` lines holds ``description``, ``variables = [...]`` and ``model``. Every ``{{ placeholder }}`` in the
  body must be declared in ``variables`` and every declared variable used. Any problem is F210 (StartupError).
- ``check_route_prompts(specs, prompts, root)`` resolves each route's ``prompt="<name>@<version>"``; an unknown
  or malformed reference is F408 (StartupError). ``@latest`` and a bare name are refused: versions are explicit.
- ``sync_prompts(store, prompts, profile)`` records each version in ``prompt_versions`` (migration 0006) with the
  SHA-256 of its file. A recorded version whose file changed is F211: a StartupError outside the dev profile, a
  returned warning in dev (the recorded hash is kept, so the warning repeats until a new version is made).
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import tomllib
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from epigram.diagnostics import Diagnostic
from epigram.errors import StartupError
from epigram.prompts import Prompt, placeholders

if TYPE_CHECKING:  # pragma: no cover
    from epigram.conventions.discovery import RouteSpec
    from epigram.storage.sqlite import SqliteStore

PROMPTS_DIR = "prompts"
_FILE = re.compile(r"^([a-z0-9_-]{1,64})\.(v[1-9][0-9]*)\.md$")
_REF = re.compile(r"^([a-z0-9_-]{1,64})@(v[1-9][0-9]*)$")
_VERSION = re.compile(r"^v[1-9][0-9]*$")
_FRONT_KEYS = frozenset({"description", "variables", "model"})
FENCE = "+++"


class PromptNotFound(LookupError):
    """A prompt name or version that is not in ``prompts/`` (F408 when the reference is in code)."""


def _rel(file: Path, root: Path) -> str:
    try:
        return Path(file).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return str(file)


def _f210(message: str, file: Path, root: Path) -> StartupError:
    rel = _rel(file, root)
    return StartupError(f"{rel}: {message}", diagnostic=Diagnostic.of("F210", message, file=rel))


def _vnum(version: str) -> int:
    return int(version[1:])


def parse_ref(ref: object) -> tuple[str, str] | None:
    """``"support@v3"`` to ``("support", "v3")``; None when the text is not that form."""
    m = _REF.match(ref) if isinstance(ref, str) else None
    return (m.group(1), m.group(2)) if m else None


class PromptRegistry:
    """The loaded prompt versions of one project, by name and version."""

    def __init__(self, prompts: Iterable[Prompt] = ()):
        self._by: dict[str, dict[str, Prompt]] = {}
        for p in prompts:
            self._by.setdefault(p.name, {})[p.version] = p

    def __iter__(self) -> Iterator[Prompt]:
        for name in sorted(self._by):
            versions = self._by[name]
            for v in sorted(versions, key=_vnum):
                yield versions[v]

    def __len__(self) -> int:
        return sum(len(v) for v in self._by.values())

    def get(self, name: str, version: str | None = None) -> Prompt:
        """The named version, or the highest version when ``version`` is None. Raises `PromptNotFound`."""
        versions = self._by.get(name)
        if not versions:
            known = ", ".join(sorted(self._by)) or "none"
            raise PromptNotFound(f"unknown prompt {name!r} (prompts: {known})")
        if version is None:
            return versions[max(versions, key=_vnum)]
        if not isinstance(version, str) or not _VERSION.match(version):
            raise PromptNotFound(f"prompt {name!r}: version must look like 'v3'; got {version!r}")
        found = versions.get(version)
        if found is None:
            have = ", ".join(sorted(versions, key=_vnum))
            raise PromptNotFound(f"prompt {name!r} has no version {version!r} (versions: {have})")
        return found

    def resolve(self, ref: str) -> Prompt:
        """A ``"<name>@<version>"`` reference. Raises `PromptNotFound`."""
        parsed = parse_ref(ref)
        if parsed is None:
            raise PromptNotFound(f"prompt reference must look like 'support@v3'; got {ref!r}")
        return self.get(*parsed)


# ------------------------------------------------------------------ loading


def _split_front(text: str) -> tuple[str | None, str]:
    """(front matter TOML or None, body). The file opens with a ``+++`` line to have front matter."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != FENCE:
        return None, text
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r\n") == FENCE:
            return "".join(lines[1:i]), "".join(lines[i + 1:])
    raise ValueError("front matter opens with '+++' but has no closing '+++' line")


def load_prompt(file: Path, root: Path) -> Prompt:
    """One prompt file. Raises StartupError (F210)."""
    m = _FILE.match(file.name)
    if m is None:
        raise _f210(
            "prompt file names are '<name>.<version>.md' with name [a-z0-9_-]{1,64} and version v<integer> "
            "(for example 'support.v3.md')", file, root,
        )
    name, version = m.group(1), m.group(2)
    raw = file.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _f210("prompt files must be UTF-8", file, root) from None
    try:
        front_text, body = _split_front(text)
    except ValueError as exc:
        raise _f210(str(exc), file, root) from None
    front: dict[str, Any] = {}
    if front_text is not None:
        try:
            front = tomllib.loads(front_text)
        except tomllib.TOMLDecodeError as exc:
            raise _f210(f"front matter is not valid TOML: {exc}", file, root) from None
    unknown = sorted(set(front) - _FRONT_KEYS)
    if unknown:
        raise _f210(f"unknown front matter key(s) {', '.join(unknown)}; allowed: description, variables, model",
                    file, root)
    description, model, declared = front.get("description"), front.get("model"), front.get("variables", [])
    if description is not None and not isinstance(description, str):
        raise _f210("front matter 'description' must be a string", file, root)
    if model is not None and not isinstance(model, str):
        raise _f210("front matter 'model' must be a string", file, root)
    if not isinstance(declared, list) or not all(isinstance(v, str) for v in declared):
        raise _f210("front matter 'variables' must be a list of strings", file, root)
    if len(set(declared)) != len(declared):
        raise _f210("front matter 'variables' lists a name twice", file, root)
    try:
        used = placeholders(body)
    except ValueError as exc:
        raise _f210(str(exc), file, root) from None
    undeclared = [v for v in used if v not in declared]
    unused = [v for v in declared if v not in used]
    if undeclared:
        raise _f210(f"undeclared variable(s) {', '.join(undeclared)}: list them in the front matter "
                    "'variables = [...]'", file, root)
    if unused:
        raise _f210(f"unused variable(s) {', '.join(unused)}: declared but not in the body", file, root)
    return Prompt(
        name=name,
        version=version,
        text=body,
        variables=tuple(declared),
        sha256=hashlib.sha256(raw).hexdigest(),
        description=description,
        model=model,
    )


def prompt_files(root: Path) -> list[Path]:
    d = Path(root) / PROMPTS_DIR
    if not d.is_dir():
        return []
    return sorted(f for f in d.iterdir() if f.suffix == ".md" and f.is_file() and not f.name.startswith("."))


def discover_prompts(root: Path) -> PromptRegistry:
    """Every prompt file under ``prompts/``. Raises StartupError (F210)."""
    return PromptRegistry(load_prompt(f, Path(root)) for f in prompt_files(Path(root)))


def check_route_prompts(specs: Iterable[RouteSpec], prompts: PromptRegistry, root: Path) -> None:
    """Every route ``prompt=`` names a loaded version. Raises StartupError (F408)."""
    for spec in specs:
        ref = (spec.options or {}).get("prompt")
        if ref is None:
            continue
        try:
            prompts.resolve(ref)
        except PromptNotFound as exc:
            rel = _rel(spec.file, Path(root))
            message = f"route {spec.method.upper()} {spec.path}: prompt={ref!r}: {exc}"
            raise StartupError(f"{rel}: {message}", diagnostic=Diagnostic.of("F408", message, file=rel)) from None


# ------------------------------------------------------------------ recording (migration 0006)


async def sync_prompts(store: SqliteStore, prompts: PromptRegistry, profile: str) -> list[Diagnostic]:
    """Record new versions; compare recorded ones. F211 raises outside dev and is returned as a warning in dev."""
    now = datetime.now(UTC).isoformat()
    rows = [(p.name, p.version, p.sha256) for p in prompts]

    def op(conn: sqlite3.Connection) -> list[tuple[str, str, str, str]]:
        changed: list[tuple[str, str, str, str]] = []
        conn.execute("BEGIN IMMEDIATE")
        try:
            for name, version, sha in rows:
                row = conn.execute(
                    "SELECT sha256 FROM prompt_versions WHERE name = ? AND version = ?", (name, version)
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO prompt_versions (name, version, sha256, recorded_at) VALUES (?, ?, ?, ?)",
                        (name, version, sha, now),
                    )
                elif row[0] != sha:
                    changed.append((name, version, row[0], sha))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return changed

    changed = await store.run(op)
    out: list[Diagnostic] = []
    for name, version, _old, _new in changed:
        file = f"{PROMPTS_DIR}/{name}.{version}.md"
        message = (f"prompt {name}@{version} changed after it was recorded; recorded versions are immutable: "
                   f"restore the file and make a new version (for example {name}.v{_vnum(version) + 1}.md)")
        if profile == "dev":
            out.append(Diagnostic.of("F211", message, file=file, severity="warning"))
        else:
            raise StartupError(f"{file}: {message}", diagnostic=Diagnostic.of("F211", message, file=file))
    return out
