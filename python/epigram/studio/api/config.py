"""`GET /config`: the settings in force, where each one comes from, versions and folders.

`epigram.config` merges `epigram.toml`, the table of the profile and the `EPIGRAM__...` variables without keeping where a
value came from. This module puts the same layers on each other once more, with the same functions, and looks only at which
layer named a key. The values come from the running app's own `Config`, so nothing here can change a setting.

Secrets: `epigram.toml` holds names of environment variables, not secrets, but people make mistakes. So a value that looks
like a secret is hidden, and so are webhook addresses, login data in an address, and everything under `[app]`, whose
meaning only the app knows. The value of an environment variable is never read, only whether it is set.
"""

from __future__ import annotations

import asyncio
import os
import platform
import re
import sqlite3
import tomllib
from collections.abc import Iterator, Mapping
from copy import deepcopy
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram import pii
from epigram._version import __version__
from epigram.config import CONFIG_FILE, ENV_PREFIX, _apply_env, _deep_merge
from epigram.storage import data_dir
from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram

Path_ = tuple[str, ...]
PACKAGES = ("starlette", "uvicorn", "pydantic", "httpx", "onnxruntime", "cryptography")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
_SECRET_NAME = re.compile(r"(secret|token|password|passwd|credential|key)s?$")
_MARK = "epigram-studio-looks-for-this"  # stands for the value of a variable, so that no value is handled here


def routes(app: Epigram) -> list[Endpoint]:
    async def api_config(request: Request) -> Response:
        return JSONResponse(await asyncio.to_thread(_config, app), headers={"Cache-Control": "no-store"})

    return [Endpoint("GET", "/config", api_config)]


def _config(app: Epigram) -> dict[str, Any]:
    cfg = app.config
    find = origins(app.root, cfg.profile, os.environ)
    settings = []
    for path, value in _leaves(cfg.model_dump(mode="json", exclude={"root", "profile"})):
        shown, hidden = visible(path, value)
        row = {"path": ".".join(path), "value": shown, "hidden": hidden, **find(path)}
        if path[-1].endswith("_env") and shown:
            row["env_set"] = bool(os.environ.get(shown))
        settings.append(row)
    versions = [["epigram", __version__], ["Python", platform.python_version()], ["SQLite", sqlite3.sqlite_version],
                [platform.system(), platform.machine()]]
    for name in PACKAGES:
        try:
            versions.append([name, metadata.version(name)])
        except metadata.PackageNotFoundError:
            continue
    return {"profile": cfg.profile, "folder": str(app.root.resolve()), "data_folder": str(data_dir(cfg).resolve()),
            "versions": versions, "settings": settings}


def _leaves(data: Mapping[str, Any], at: Path_ = ()) -> Iterator[tuple[Path_, Any]]:
    for key, value in data.items():
        if isinstance(value, Mapping) and value:
            yield from _leaves(value, (*at, str(key)))
        elif value != {}:
            yield (*at, str(key)), value


# ------------------------------------------------------------------ where a value comes from


def _get(data: Any, path: Path_) -> Any:
    """The value at `path`, or `...` when nothing in `data` names it."""
    for key in path:
        if not isinstance(data, Mapping) or key not in data:
            return ...
        data = data[key]
    return data


def origins(root: Path, profile: str, env: Mapping[str, str]) -> Any:
    """`find(path)` -> `{"origin", "file", "line", "env"}` for a setting. `origin` is "default", "epigram.toml", "profile"
    or "environment": the last layer that names it, in the order `epigram.config` applies them."""
    try:
        text = (Path(root) / CONFIG_FILE).read_text(encoding="utf-8")
        base = tomllib.loads(text)
    except (OSError, ValueError, RecursionError):  # gone or changed since the start: a restart is on its way
        text, base = "", {}
    lines = toml_lines(text, base)
    profiles = base.pop("profile", {})
    overlay = _get(profiles, (profile,))
    overlay = overlay if isinstance(overlay, dict) else {}
    merged = _deep_merge(base, overlay)
    variables: dict[Path_, str] = {}
    for name in sorted(n for n in env if n.startswith(ENV_PREFIX)):
        trial = deepcopy(merged)
        _apply_env(trial, {name: _MARK}, [])  # the same function that reads the variable says which key it sets
        variables |= {p: name for p, v in _leaves(trial) if v == _MARK}
    final = deepcopy(merged)
    _apply_env(final, env, [])

    def find(path: Path_) -> dict[str, Any]:
        out: dict[str, Any] = {"origin": "default", "file": None, "line": None, "env": None}
        if _get(final, path) is ...:
            return out
        for n in range(len(path), 0, -1):
            if path[:n] in variables:
                return {**out, "origin": "environment", "env": variables[path[:n]]}
        at = ("profile", profile) if _get(overlay, path) is not ... else ()
        # A key inside an inline table has no line of its own: the line of the table.
        line = next((lines[(*at, *path[:n])] for n in range(len(path), 0, -1) if (*at, *path[:n]) in lines), None)
        return {**out, "origin": "profile" if at else "epigram.toml", "file": CONFIG_FILE, "line": line}

    return find


def toml_lines(text: str, data: Mapping[str, Any]) -> dict[Path_, int]:
    """The line of every table and key of a TOML file. `tomllib` keeps no lines, so this reads the headers and keys again,
    and believes a line only when `data`, the parsed file, has what it names."""
    out: dict[Path_, int] = {}
    table: Path_ = ()
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith("["):
            path = _key_path(line)
        elif "=" in line:
            key = _key_path(line.split("=", 1)[0] + "= 0")
            path = (*table, *key) if key else None
        else:
            continue
        if path is None or _get(data, path) is ...:
            continue
        if line.startswith("["):
            table = path
        out.setdefault(path, number)
    return out


def _key_path(line: str) -> Path_ | None:
    try:
        node: Any = tomllib.loads(line)
    except (ValueError, RecursionError):
        return None
    path: list[str] = []
    while isinstance(node, dict) and len(node) == 1:
        ((key, node),) = node.items()
        path.append(key)
    return tuple(path) or None


# ------------------------------------------------------------------ what may be shown


def visible(path: Path_, value: Any) -> tuple[Any, str | None]:
    """The value as the page may show it, and why it is hidden (None: it is not)."""
    if value is None or value == "" or value == []:
        return value, None
    if path[0] == "app":
        return None, "Your own setting: Studio cannot know whether it is a secret"
    if path[0] == "webhooks" and path[-1] == "url":
        return None, "A webhook address can hold a secret"
    if any(pii.scan(t, ("secret",)) for t in _strings(value)):
        return None, "It looks like a secret. Secrets belong in an environment variable"
    if path[-1].endswith("_env"):
        if not _ENV_NAME.fullmatch(str(value)):
            return None, "This should be the name of an environment variable, in capital letters"
    elif isinstance(value, str) and _SECRET_NAME.search(path[-1]):
        return None, "Its name says that it is a secret"
    if isinstance(value, str) and "://" in value:
        return _address(value)
    return value, None


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, Mapping):
        yield from _strings(list(value.values()))


def _address(value: str) -> tuple[str | None, str | None]:
    """An address without login data and query, which can hold a key."""
    try:
        parts = urlsplit(value)
        host = parts.netloc.rpartition("@")[2]
    except ValueError:
        return None, "Not an address Studio can read"
    return f"{parts.scheme}://{host}{parts.path}", None
