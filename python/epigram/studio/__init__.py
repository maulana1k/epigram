"""epigram Studio: the local dashboard at `/_epigram` (decision N8).

This module holds the access checks and the page. The JSON API is in `api/`, one module per area.

Mounted only in the dev profile. Every route answers 404 unless the client is on loopback (127.0.0.1 or ::1) and the
`Host` header names a loopback host (a page on another origin cannot reach it through DNS rebinding), and the request
carries no reverse-proxy header (a local proxy such as nginx or a tunnel would otherwise make a remote client look
local). Every response forbids framing (`X-Frame-Options: DENY`, `frame-ancestors 'none'`). Every POST
(keys, jobs, the cache, and decisions on agent runs) also needs the `X-Epigram-Studio` header, which a cross-origin page
cannot send without a preflight. `routes` puts these checks around every endpoint, in one place.

The page is one `index.html` with `studio.css`, native ES modules and a bundled font, served from this package, with
no dependency and no build step: `core.js`, `charts.js`, `ui.js`, `records.js` and `predict.js` are shared, each file in
`pages/` registers its pages, and `shell.js` starts the page. The icons are our own, drawn as symbols inside
`index.html`. The server puts the dev admin key and the project folder name into the page, so the browser never asks
for a key. Key hashes are never read.
"""

from __future__ import annotations

import html
import ipaddress
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route

from epigram.errors import HTTPError
from epigram.runtime.pipeline import REQUEST_ID_HEADER, error_body, new_request_id
from epigram.studio import api
from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram

PREFIX = "/_epigram"
HERE = Path(__file__).parent
STYLES = {"studio.css": "text/css; charset=utf-8"}
# Bundled font (OFL, licence beside it), so Studio needs no internet access. Same guard as every other route.
FONTS = {"fonts/GoogleSans-latin.woff2": "font/woff2"}
SCRIPT_TYPE = "text/javascript; charset=utf-8"
SCRIPT_NAME = re.compile(r"(pages/)?[a-z][a-z0-9_]*\.js")
STUDIO_HEADER = "x-epigram-studio"
# A request that went through a reverse proxy is refused: the peer address is the proxy's, not the client's.
PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip", "via")
# No script-src policy: the page has an inline script, so only framing is restricted.
FRAME_HEADERS = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}
PAGES_PLACEHOLDER = "{{EPIGRAM_PAGES}}"
KEY_PLACEHOLDER = "{{EPIGRAM_DEV_KEY}}"
APP_PLACEHOLDER = "{{EPIGRAM_APP_NAME}}"


def _host_is_loopback(request: Request) -> bool:
    host = request.headers.get("host", "")
    if host.startswith("["):  # [::1]:3000
        name = host[1 : host.find("]")]
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _is_proxied(request: Request) -> bool:
    return any(name in request.headers for name in PROXY_HEADERS)


def local_only(request: Request) -> bool:
    """True when a dev-only route may answer: loopback peer, loopback `Host`, and no reverse-proxy header."""
    from epigram.app import is_loopback

    return is_loopback(request) and _host_is_loopback(request) and not _is_proxied(request)


def _not_found() -> Response:
    rid = new_request_id()
    return JSONResponse(error_body("not_found", "not found", rid), status_code=404, headers={REQUEST_ID_HEADER: rid})


def _error(status: int, code: str, message: str) -> Response:
    rid = new_request_id()
    return JSONResponse(error_body(code, message, rid), status_code=status, headers={REQUEST_ID_HEADER: rid})


def scripts() -> list[str]:
    """The script files of the page, read from this folder once at startup: `*.js` here and in `pages/`, and nothing
    else. Each gets a route of its own, so no part of a request is ever used as a file name."""
    found = (p.relative_to(HERE).as_posix() for p in (*HERE.glob("*.js"), *HERE.glob("pages/*.js")) if p.is_file())
    return sorted(name for name in found if SCRIPT_NAME.fullmatch(name))


def endpoints(app: Epigram) -> list[Endpoint]:
    """Everything Studio serves, with paths below `/_epigram`: the page, its files and the API. Not guarded yet."""
    files = scripts()
    out = [Endpoint("GET", "", _page(app, [name for name in files if name.startswith("pages/")]))]
    out += [Endpoint("GET", f"/{name}", _file(name, type_, "no-store")) for name, type_ in STYLES.items()]
    out += [Endpoint("GET", f"/{name}", _file(name, SCRIPT_TYPE, "no-store")) for name in files]
    out += [Endpoint("GET", f"/{name}", _file(name, type_, "private, max-age=86400")) for name, type_ in FONTS.items()]
    return out + [e._replace(path=f"/api{e.path}") for e in api.endpoints(app)]


def routes(app: Epigram) -> list[BaseRoute]:
    """The `/_epigram` routes for `app` (dev profile only; the caller checks the profile). The only place that turns an
    endpoint into a route, so every one of them is behind `_guarded`."""
    return [Route(PREFIX + e.path, _guarded(app, e.handler), methods=[e.method]) for e in endpoints(app)]


def _guarded(app: Epigram, handler: Callable[[Request], Awaitable[Response]]):
    """`handler` behind the access checks, with the frame headers on every answer and errors in the usual shape."""

    async def endpoint(request: Request) -> Response:
        response = await answer(request)
        response.headers.update(FRAME_HEADERS)
        return response

    async def answer(request: Request) -> Response:
        if app.config.profile != "dev" or not local_only(request):
            return _not_found()
        if request.method not in ("GET", "HEAD") and STUDIO_HEADER not in request.headers:
            return _error(403, "forbidden", f"missing the {STUDIO_HEADER.title()} header")
        try:
            return await handler(request)
        except HTTPError as exc:
            return _error(exc.status, exc.code, exc.message)

    return endpoint


def _page(app: Epigram, pages: list[str]):
    tags = "\n  ".join(f'<script type="module" src="{PREFIX}/{name}"></script>' for name in pages)

    async def page(request: Request) -> Response:
        text = (HERE / "index.html").read_text(encoding="utf-8").replace(PAGES_PLACEHOLDER, tags)
        key = app.dev_key or ""
        text = text.replace(KEY_PLACEHOLDER, html.escape(key, quote=True))
        text = text.replace(APP_PLACEHOLDER, html.escape(_app_name(app), quote=True))
        return Response(text, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})

    return page


def _file(name: str, media_type: str, cache: str):
    async def serve(request: Request) -> Response:
        return Response((HERE / name).read_bytes(), media_type=media_type, headers={"Cache-Control": cache})

    return serve


def _app_name(app: Epigram) -> str:
    """The name Studio shows for this app: the project folder name (epigram.toml has no name key)."""
    return app.root.resolve().name
