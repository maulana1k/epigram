"""MCP server over stdio: newline-delimited JSON-RPC 2.0, standard library only. Dual-era (decision A13).

Two protocol eras are served by the same process, chosen by how the client opens (versioning.md, "Backward Compatibility"):

* Modern, revision ``2026-07-28`` (stateless): no handshake. Every request carries ``_meta`` with
  ``io.modelcontextprotocol/protocolVersion`` and ``io.modelcontextprotocol/clientCapabilities`` (both required; a request
  missing either, or with a malformed one, is rejected with ``-32602``). A version this server does not serve as modern is
  rejected with ``UnsupportedProtocolVersionError`` (``-32022``, ``data: {supported, requested}``). ``server/discover`` is
  implemented (MUST). Results carry ``resultType: "complete"`` and ``_meta["io.modelcontextprotocol/serverInfo"]``;
  ``server/discover`` and ``tools/list`` also carry ``ttlMs`` and ``cacheScope``. ``ping`` is removed in this revision, so
  it is an unknown method here.
* Legacy, revisions ``2025-11-25``, ``2025-06-18``, ``2025-03-26``, ``2024-11-05``: the ``initialize`` handshake. An
  ``initialize`` request selects legacy semantics for the rest of the process (stdio); requests without the modern ``_meta``
  version key are then served under the negotiated legacy revision. Version negotiation echoes a supported requested
  version, otherwise answers with ``2025-11-25``.

Mixing rules (this module's reading of the spec, see docs/content/api-reference/mcp.md): a request that carries the modern
``_meta`` version key is always served statelessly, even after ``initialize``; a request without it is legacy and needs a
prior ``initialize``, otherwise it is malformed (``-32602``). ``initialize`` is always legacy.

Spec pages used (modelcontextprotocol.io, read 2026-12-22):
https://modelcontextprotocol.io/specification/2026-07-28/changelog
https://modelcontextprotocol.io/specification/2026-07-28/basic (``_meta`` fields, error codes, statelessness)
https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning (negotiation, dual-era, compatibility matrix)
https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio (framing, backward compatibility probe)
https://modelcontextprotocol.io/specification/2026-07-28/server/discover
https://modelcontextprotocol.io/specification/2026-07-28/server/tools
https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle (legacy handshake)

Framing: one JSON object per line, no embedded newlines. stdout carries protocol only (see `serve_stdio`, which
moves the real stdout aside); logs go to stderr. Batches are rejected (removed from the spec in 2025-06-18).
Tool input problems are tool execution errors (`isError: true`); unknown tools are JSON-RPC -32602.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import IO, Any

from epigram._version import __version__
from epigram.mcp.schema import validate
from epigram.mcp.tools import BY_NAME, TOOLS, UNTRUSTED_NOTICE, Context, ToolError, _include_text

MODERN_VERSION = "2026-07-28"
# Legacy (handshake) revisions, newest first. 2025-06-18 and later carry `structuredContent`.
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
# Every revision this server speaks, newest first.
PROTOCOL_VERSIONS = (MODERN_VERSION, *LEGACY_VERSIONS)
STRUCTURED_SINCE = "2025-06-18"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPS = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
INSTRUCTIONS = "Call epigram_check after every edit. Use epigram_api and epigram_docs_search instead of guessing epigram's API."
CACHE = {"ttlMs": 300000, "cacheScope": "private"}  # the tool list is static for the process lifetime

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
UNSUPPORTED_PROTOCOL_VERSION = -32022


def _log(msg: str) -> None:
    print(f"epigram mcp: {msg}", file=sys.stderr, flush=True)


def _error(id_: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": err}


class Server:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.version: str | None = None  # negotiated legacy revision; None until `initialize`

    # -- one message -------------------------------------------------------------------------------------------
    def handle_line(self, line: str) -> dict[str, Any] | None:
        """The response to one input line, or None for a notification."""
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return _error(None, PARSE_ERROR, "parse error: not valid JSON")
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            what = "batches are not supported" if isinstance(msg, list) else "not a JSON-RPC 2.0 message"
            return _error(None, INVALID_REQUEST, f"invalid request: {what}")
        id_ = msg.get("id")
        is_request = "id" in msg
        if is_request and (isinstance(id_, bool) or not isinstance(id_, str | int)):
            return _error(None, INVALID_REQUEST, "invalid request: id must be a string or integer")
        method = msg.get("method")
        if not isinstance(method, str):
            # A response from the client (we send no requests) or garbage.
            return _error(id_, INVALID_REQUEST, "invalid request: missing method") if is_request else None
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return _error(id_, INVALID_PARAMS, "invalid params: must be an object") if is_request else None
        if not is_request:
            return None  # notifications (notifications/initialized, notifications/cancelled, ...) need no reply
        try:
            return {"jsonrpc": "2.0", "id": id_, "result": self._dispatch(method, params)}
        except _RpcError as exc:
            return _error(id_, exc.code, exc.message, exc.data)
        except Exception as exc:  # noqa: BLE001  (the loop must survive any tool bug)
            _log(f"internal error in {method}: {type(exc).__name__}: {exc}")
            return _error(id_, INTERNAL_ERROR, f"internal error: {type(exc).__name__}")

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return self._initialize(params)
        meta = params.get("_meta")
        if isinstance(meta, dict) and META_VERSION in meta:
            return self._modern(method, params, meta)
        if self.version is None:
            raise _RpcError(INVALID_PARAMS, f"invalid params: _meta must carry {META_VERSION!r} and {META_CAPS!r} "
                            f"(protocol {MODERN_VERSION}), or send `initialize` first (legacy protocol)")
        return self._legacy(method, params)

    # -- legacy era (handshake) --------------------------------------------------------------------------------
    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        self.version = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
        return {
            "protocolVersion": self.version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "epigram", "version": __version__},
            "instructions": INSTRUCTIONS,
        }

    def _legacy(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [t.listing() for t in TOOLS]}
        if method == "tools/call":
            return self._call(params, structured=bool(self.version and self.version >= STRUCTURED_SINCE))
        raise _RpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    # -- modern era (2026-07-28, stateless) ---------------------------------------------------------------------
    def _modern(self, method: str, params: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
        requested = meta[META_VERSION]
        if not isinstance(requested, str):
            raise _RpcError(INVALID_PARAMS, f"invalid params: _meta[{META_VERSION!r}] must be a string")
        if not isinstance(meta.get(META_CAPS), dict):
            raise _RpcError(INVALID_PARAMS, f"invalid params: _meta[{META_CAPS!r}] is required and must be an object")
        if requested != MODERN_VERSION:
            # Legacy revisions are not served per request (they use `initialize`), so they are rejected here too.
            raise _RpcError(UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version",
                            {"supported": list(PROTOCOL_VERSIONS), "requested": requested})
        info = {META_SERVER_INFO: {"name": "epigram", "version": __version__}}
        if method == "server/discover":
            return {"resultType": "complete", "supportedVersions": list(PROTOCOL_VERSIONS),
                    "capabilities": {"tools": {"listChanged": False}}, "_meta": info,
                    "instructions": INSTRUCTIONS, **CACHE}
        if method == "tools/list":
            return {"resultType": "complete", "tools": [t.listing() for t in TOOLS], "_meta": info, **CACHE}
        if method == "tools/call":
            return {"resultType": "complete", "_meta": info, **self._call(params, structured=True)}
        raise _RpcError(METHOD_NOT_FOUND, f"method not found: {method}")  # includes `ping`, removed in 2026-07-28

    def _call(self, params: dict[str, Any], *, structured: bool) -> dict[str, Any]:
        name = params.get("name")
        tool = BY_NAME.get(name) if isinstance(name, str) else None
        if tool is None:
            raise _RpcError(INVALID_PARAMS, f"unknown tool: {name!r}")
        args = params.get("arguments", {})
        problems = validate(args, tool.input_schema)
        if problems:
            return self._result({"error": "; ".join(problems)}, is_error=True, structured=structured)
        try:
            json.dumps(args, ensure_ascii=False).encode()
        except UnicodeEncodeError:
            return self._result({"error": "arguments have half of a surrogate pair, which is not valid text"},
                                is_error=True, structured=structured)
        try:
            return self._result(tool.run(self.ctx, args), is_error=False, structured=structured)
        except ToolError as exc:
            data: dict[str, Any] = {"error": str(exc)}
            if exc.untrusted and _include_text(args):
                data["untrusted"] = {"notice": UNTRUSTED_NOTICE, **exc.untrusted}
            return self._result(data, is_error=True, structured=structured)

    def _result(self, data: dict[str, Any], *, is_error: bool, structured: bool) -> dict[str, Any]:
        text = json.dumps(data, ensure_ascii=False)
        out: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
        if not is_error and structured:
            out["structuredContent"] = data
        return out


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def serve(server: Server, stdin: IO[str], out: IO[str]) -> None:
    """Read lines until EOF; write one line per response. Blank lines are ignored."""
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        reply = server.handle_line(line)
        if reply is not None:
            text = json.dumps(reply, ensure_ascii=False, separators=(",", ":")).replace("\n", "\\n")
            # Half of a surrogate pair cannot be written as UTF-8; its escape is the same JSON string.
            out.write(text.encode("utf-8", "backslashreplace").decode("utf-8") + "\n")
            out.flush()


def serve_stdio(root: Path, profile: str | None) -> None:
    """Run on the process's stdin/stdout. The real stdout is moved to a private descriptor and fd 1 and
    `sys.stdout` are pointed at stderr, so nothing an imported module (or native code) prints can corrupt the stream."""
    proto = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
    sys.stdout.flush()
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    stdin = open(0, encoding="utf-8", errors="replace", closefd=False)  # noqa: SIM115
    _log(f"ready (root {root})")
    try:
        serve(Server(Context(root, profile)), stdin, proto)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
