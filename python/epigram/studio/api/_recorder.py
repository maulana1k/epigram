"""The dev recorder (`epigram.observe.dev_recorder`) for the areas that read it. Its methods read a file, so they run in a
thread."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from epigram.errors import HTTPError

if TYPE_CHECKING:
    from epigram.app import Epigram


async def read(app: Epigram, method: str, empty: Any, *args: Any, **kwargs: Any) -> Any:
    """The answer of a reading method of the recorder, or `empty` when there is no recorder."""
    if app.recorder is None:
        return empty
    return await asyncio.to_thread(getattr(app.recorder, method), *args, **kwargs)


async def state(app: Epigram) -> dict[str, Any]:
    """Whether errors, prompts and log lines are recorded, how full the file is, and how text is stored."""
    root = logging.getLogger()
    about = {"available": app.recorder is not None, "log_prompts": app.config.storage.log_prompts,
             "log_level": logging.getLevelName(root.getEffectiveLevel())}
    if app.recorder is None:
        return {**about, "recording": False}
    status = await asyncio.to_thread(app.recorder.status)
    return {**status, **about, "path": relative(app, status["path"])}


def relative(app: Epigram, file: str | Path) -> str:
    """A file as the page shows it: relative to the project when it is inside."""
    try:
        return Path(file).resolve().relative_to(app.root.resolve()).as_posix()
    except ValueError:
        return str(file)


def entry_id(raw: str | None, name: str) -> int | None:
    """A query parameter that names an entry of the recorder."""
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit() and len(raw) < 16):
        raise HTTPError(422, "invalid_request", f"{name} must be the id of an entry")
    return int(raw)
