"""What several areas of the Studio API share."""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from starlette.requests import Request
from starlette.responses import Response

from epigram.errors import HTTPError
from epigram.storage import db_path

if TYPE_CHECKING:
    from epigram.app import Epigram

DAYS = (7, 30)  # the periods Usage offers besides today


class Endpoint(NamedTuple):
    """One method and path of Studio with its handler. `epigram.studio.routes` puts the access checks around it."""

    method: str
    path: str  # below /_epigram/api for an area
    handler: Callable[[Request], Awaitable[Response]]


def require_store(app: Epigram) -> Any:
    if app.store is None:
        raise HTTPError(503, "upstream_unavailable", "starting")
    return app.store


def tenant_names(config: Any) -> dict[str, str]:
    path = db_path(config)
    if not path.exists():
        return {}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return dict(conn.execute("SELECT id, name FROM tenants").fetchall())
    finally:
        conn.close()
