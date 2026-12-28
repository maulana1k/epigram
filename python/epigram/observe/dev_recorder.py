"""The dev recorder (decision A46): what one developer needs to see why a request did what it did.

Made by the app in the dev profile and nowhere else. It records, for Studio:

- every model call: the messages as the adapter got them, the options, the tools offered, the answer, usage and errors;
- errors with their stack, a few source lines of the developer's own code, and which frame is theirs;
- log lines, and why a `@cache` route did not find or did not store an answer;
- which run or job a request started, so that `timeline` shows everything one request caused.

What the event log and `metadata.db` hold already is not stored again: `timeline` reads the records and their spans (tool
calls and cache hits among them) from the event log.

How it links: `open` puts a `Scope` in a context variable when a request, the rest of an agent run or a job starts. Tasks
and `asyncio.to_thread` copy it, so what they log or call belongs to the same scope.

How it keeps out of the way: a request only appends to a list. When its record is written, after the response, the list goes
to a bounded queue, and a thread of the recorder hides secrets, applies ``log_prompts`` and writes to the file
(`epigram.storage.dev_sqlite`). Waiting for the end of the request is also what keeps text of a request that a guard flagged
out of the file (decision R6): only then is every verdict there. A full queue drops entries and counts them. When the recorder
itself fails, it logs that once and stops.

Log lines are taken from the log record factory and not from a handler. A handler on the root logger would switch off
Python's last-resort output and `logging.basicConfig`, so an app would log differently under `epigram dev`.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import linecache
import logging
import re
import sqlite3
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextvars import ContextVar, Token
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any

from epigram import _core, pii
from epigram.errors import CoreError, HTTPError
from epigram.models._http import _TENANT_KEY
from epigram.models.base import build_messages
from epigram.models.toolcalls import AssistantTurn, ToolDelta, ToolResults
from epigram.observe.scrub import MASK, SECRET_LITERAL, Scrubber
from epigram.storage import data_dir, dev_sqlite, events_dir
from epigram.storage.dev_sqlite import DEV_FILE, MAX_AGE_DAYS, DevFile, Entry, Link

if TYPE_CHECKING:
    from epigram.config import Config, ModelConfig
    from epigram.models.base import Model
    from epigram.models.registry import ModelCall, ResolvedModel
    from epigram.runtime.pipeline import _Rec
    from epigram.types import Completion, Delta, Message, Prediction, Usage

LOGGER = "epigram.dev_recorder"
log = logging.getLogger(LOGGER)

QUEUE_ENTRIES = 5000
QUEUE_CHARS = 32 << 20  # of text that waits to be written
SCOPE_ENTRIES = 1000  # held for one request until it ends
ENTRY_CHARS = 256 << 10  # of text in one entry; the start of a longer one is kept, and the last messages of a prompt
MARGIN = 4096  # looked at beyond the cut, so that a secret on it is still recognised
WRITE_DELAY_S = 0.05
BATCH = 100
FRAMES = 60
CAUSES = 5
SOURCE_LINES = 3  # before and after the failing line
SOURCE_FRAMES = 8
# The access log repeats the event log, and says nothing about routes of Studio that is worth keeping.
SKIPPED_LOGGERS = frozenset({LOGGER, "uvicorn.access"})
HIDDEN_FILES = (__file__,)  # frames of the recorder itself

_AUTH = re.compile(
    r"((?:authorization|api[_-]?key)['\"]?\s*[:=]\s*['\"]?(?:(?:bearer|basic|token)\s+)?)[^\s'\",;}]+"
    r"|(\bbearer\s+)(?=[^\s'\",]*\d|[^\s'\",]{20})[^\s'\",;}]{8,}", re.IGNORECASE)
_STATUS = re.compile(r"upstream returned HTTP (\d{3})")

_CURRENT: ContextVar[Scope | None] = ContextVar("epigram_dev_scope", default=None)


def _now() -> float:
    return time.time_ns() / 1_000_000


_muted: ContextVar[bool] = ContextVar("epigram_dev_recorder_muted", default=False)


@contextlib.contextmanager
def muted() -> Iterator[None]:
    """Log lines written inside are not recorded, for a tool that promises to store nothing."""
    token = _muted.set(True)
    try:
        yield
    finally:
        _muted.reset(token)


def _guarded(fn: Callable[..., Any]) -> Callable[..., Any]:
    """A hook called from a request: whatever goes wrong in it stops the recorder and never the request."""

    @functools.wraps(fn)
    def safe(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(self, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            (self if isinstance(self, DevRecorder) else self.recorder)._stop(exc)
            return None

    return safe


# ------------------------------------------------------------------ text


class _Text:
    """Text of one entry on its way to the file: None when none may be kept, else without secrets, masked when
    ``log_prompts`` says so, and cut to what is left of `ENTRY_CHARS`."""

    def __init__(self, clean: Callable[[str], str] | None, media: bool = True):
        self.clean = clean
        self.media = media  # keep type, size and hash of files (`log_media`)
        self.answers = True  # False: keep no answer of a model
        self.left = ENTRY_CHARS
        self.cut = False

    def __call__(self, text: str) -> str | None:
        if self.clean is None:
            return None
        if not text:
            return ""
        if self.left <= 0:
            self.cut = True
            return ""
        part = text[: self.left + MARGIN]
        try:
            part.encode()
        except UnicodeEncodeError:  # half of a surrogate pair, which the scanner and SQLite refuse
            part = part.encode("utf-8", "replace").decode()
        out = self.clean(part)
        if len(text) > self.left + MARGIN or len(out) > self.left:
            self.cut = True
            out = out[: self.left]
        self.left -= len(out)
        return out

    def value(self, value: Any) -> Any:
        """A JSON-like value with every string in it kept as text is."""
        from epigram.runtime.pipeline import _payload

        return _payload(value, self, self.media)


def _message(m: Message, text: _Text) -> dict[str, Any]:
    out: dict[str, Any] = {"role": m.role, "content": text(m.content)}
    if isinstance(m, AssistantTurn):
        out["calls"] = [{"id": c.id, "tool": c.name, "arguments": text(c.arguments)} for c in m.calls]
    elif isinstance(m, ToolResults):
        out["content"] = None  # it repeats the results
        out["results"] = [{"id": r.id, "content": text(r.content), "error": r.error} for r in m.results]
    return out


# ------------------------------------------------------------------ entries


class _LogLine:
    kind = "log"
    __slots__ = ("file", "func", "level", "levelname", "line", "message", "name", "thread", "ts")

    def __init__(self, record: logging.LogRecord, message: str):
        self.ts = record.created * 1000
        self.name, self.level, self.levelname = record.name, record.levelno, record.levelname
        self.message = message[: ENTRY_CHARS + MARGIN]
        self.file, self.line, self.func, self.thread = record.pathname, record.lineno, record.funcName, record.threadName

    def size(self) -> int:
        return len(self.message)

    def render(self, text: _Text, rec: DevRecorder) -> tuple[dict[str, Any], str | None]:
        return {"level": self.levelname, "logger": self.name, "message": text(self.message),
                "file": rec.shown(self.file)[0], "line": self.line, "function": self.func, "thread": self.thread}, None


class _CacheMiss:
    kind = "cache"
    level = None
    __slots__ = ("reason", "stored", "ts", "why_not")
    name = "miss"

    def __init__(self, reason: str):
        self.ts = _now()
        self.reason = reason
        self.stored = False
        self.why_not: str | None = None

    def size(self) -> int:
        return 0

    def render(self, text: _Text, rec: DevRecorder) -> tuple[dict[str, Any], str | None]:
        return {"result": "miss", "reason": self.reason, "stored": self.stored, "not_stored": self.why_not}, None


Frame = tuple[str, int, str]


def _frames(tb: TracebackType | None) -> list[Frame]:
    out: deque[Frame] = deque(maxlen=FRAMES)  # the innermost ones
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_filename not in HIDDEN_FILES:
            out.append((code.co_filename, tb.tb_lineno or 0, code.co_qualname))
        tb = tb.tb_next
    return list(out)


class _Error:
    """An exception as plain text: nothing of it keeps a frame, and so the variables in it, alive."""

    kind = "error"
    level = None
    __slots__ = ("chain", "message", "name", "ts", "where")

    def __init__(self, exc: BaseException, where: str):
        self.ts = _now()
        self.where = where
        self.name = type(exc).__qualname__ if type(exc).__module__ == "builtins" else (
            f"{type(exc).__module__}.{type(exc).__qualname__}")
        self.chain = self._chain(exc)
        self.message = self.chain[0][2]

    @staticmethod
    def _chain(exc: BaseException) -> list[tuple[str, str, str, list[Frame]]]:
        out: list[tuple[str, str, str, list[Frame]]] = []
        todo: deque[tuple[str, BaseException]] = deque([("raised", exc)])
        seen: set[int] = set()
        while todo and len(out) <= CAUSES:
            how, e = todo.popleft()
            if id(e) in seen:
                continue
            seen.add(id(e))
            try:
                message = str(e)
            except Exception:  # noqa: BLE001  (an exception of the app whose __str__ fails)
                message = ""
            out.append((how, type(e).__name__, message[: ENTRY_CHARS + MARGIN], _frames(e.__traceback__)))
            if isinstance(e, BaseExceptionGroup):
                todo.extend(("group", sub) for sub in e.exceptions[:CAUSES])
            if e.__cause__ is not None:
                todo.append(("cause", e.__cause__))
            elif e.__context__ is not None and not e.__suppress_context__:
                todo.append(("context", e.__context__))
        return out

    def size(self) -> int:
        return sum(len(m) + 100 * len(f) for _, _, m, f in self.chain)

    def render(self, text: _Text, rec: DevRecorder) -> tuple[dict[str, Any], str | None]:
        parts = []
        for how, kind, message, frames in self.chain:
            shown = [self._frame(f, rec) for f in frames]
            own = max((i for i, f in enumerate(shown) if f["own"]), default=None)
            mine = [i for i, f in enumerate(shown) if f["own"]][-SOURCE_FRAMES:]
            for i in mine:
                shown[i]["code"] = rec.source(frames[i][0], frames[i][1])
            parts.append({"how": how, "type": kind, "message": text(message), "frames": shown, "own_frame": own})
        first, *causes = parts
        at = self._place(first, causes)
        status = _STATUS.search(self.message)
        same = [self.name, at.get("file"), at.get("function"), at.get("text"), status and status[1]]
        fingerprint = hashlib.sha256(json.dumps(same).encode()).hexdigest()[:16]
        return {
            "type": self.name, "message": first["message"], "where": self.where, "file": at.get("file"),
            "line": at.get("line"), "function": at.get("function"), "frames": first["frames"],
            "own_frame": first["own_frame"], "causes": causes,
        }, fingerprint

    @staticmethod
    def _place(first: dict[str, Any], causes: list[dict[str, Any]]) -> dict[str, Any]:
        """Where to look: the innermost frame of the developer's code, also that of a cause, else the innermost one.
        `text` is the line itself, so that an edit above it does not make a new error of an old one."""
        for part in (first, *causes):
            if part["own_frame"] is not None:
                frame = part["frames"][part["own_frame"]]
                return {**frame, "text": next((t for n, t in frame.get("code", ()) if n == frame["line"]), "").strip()}
        return first["frames"][-1] if first["frames"] else {}

    @staticmethod
    def _frame(frame: Frame, rec: DevRecorder) -> dict[str, Any]:
        file, own = rec.shown(frame[0])
        return {"file": file, "line": frame[1], "function": frame[2], "own": own}


class _Call:
    """One attempt of a model."""

    kind = "model"
    level = None
    __slots__ = ("attempt", "call", "canary", "cfg", "cost", "dur_ms", "error", "finish", "inputs", "key_source", "messages",
                 "name", "opts", "outcome", "output", "parts", "reason", "span", "started", "tools", "ts", "ttft_ms",
                 "usage", "wanted")

    def __init__(self, call: str, owner: ResolvedModel, i: int, cfg: ModelConfig, reason: str, span: int | None,
                 opts: dict[str, Any]):
        self.ts, self.started = _now(), time.perf_counter()
        self.call, self.name, self.cfg, self.attempt, self.reason, self.span = call, owner.names[i], cfg, i + 1, reason, span
        self.canary, self.key_source = owner.canary, owner.key_source_used
        self.tools = [t.name for t in opts.get("_tools") or ()]
        self.opts = opts
        self.messages: list[Message] = []
        self.inputs: Any = None  # of `predict`
        self.output: Any = None
        self.parts: list[str] = []
        self.wanted: Sequence[Any] = ()  # the tool calls it answered with
        self.finish: str | None = None
        self.usage: Usage | None = None
        self.cost: float | None = None
        self.ttft_ms: float | None = None
        self.dur_ms = 0.0
        self.outcome = "ok"
        self.error: tuple[str, str] | None = None

    def saw(self, d: Delta) -> None:
        if d.text:
            if self.ttft_ms is None:
                self.ttft_ms = (time.perf_counter() - self.started) * 1000
            self.parts.append(d.text)
        if d.finish_reason is not None:
            self.finish = d.finish_reason
            if isinstance(d, ToolDelta):
                self.wanted = d.calls
        if d.usage is not None:
            self.usage = d.usage

    def failed(self, exc: BaseException) -> None:
        if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
            self.outcome = "cancelled"
        else:
            self.outcome = "error"
            self.error = type(exc).__name__, str(exc)
        text, usage = getattr(exc, "partial", ("", None))  # of a `complete` that broke off, see `models.base.collect`
        if text and not self.parts:
            self.parts.append(text)
        self.usage = usage or self.usage

    def charge(self, usage: Usage, cost: float) -> None:
        """What the pipeline charged for it, which is an estimate when the model reported nothing."""
        self.usage, self.cost = usage, cost

    def size(self) -> int:
        return sum(len(m.content) for m in self.messages) + sum(map(len, self.parts))

    def render(self, text: _Text, rec: DevRecorder) -> tuple[dict[str, Any], str | None]:
        u = self.usage
        # before the prompt, which can fill the entry
        answer = text("".join(self.parts)) if text.answers else None
        calls = [{"id": c.id, "tool": c.name, "arguments": text(c.arguments) if text.answers else None} for c in self.wanted]
        status = _STATUS.search(self.error[1]) if self.error else None
        error = {"type": self.error[0], "message": text(self.error[1])} if self.error else None
        messages = [_message(m, text) for m in reversed(self.messages)][::-1]
        out: dict[str, Any] = {
            "model": self.name, "provider": self.cfg.provider, "provider_model": self.cfg.name, "call": self.call,
            "attempt": self.attempt, "reason": self.reason, "canary": self.canary, "key_source": self.key_source,
            "options": self._options(text), "tools": self.tools, "messages": messages, "answer": answer,
            "tool_calls": calls, "finish_reason": self.finish, "outcome": self.outcome,
            "status": int(status[1]) if status else None, "error": error,
            "tokens_in": u.tokens_in if u else None, "tokens_out": u.tokens_out if u else None,
            "tokens_cached": u.tokens_cached if u else None, "estimated": u.estimated if u else None,
            "cost_usd": self.cost, "ttft_ms": self.ttft_ms and round(self.ttft_ms, 3), "dur_ms": round(self.dur_ms, 3),
            "span": self.span,
        }
        if self.call == "predict":
            out["input"], out["output"] = text.value(self.inputs), text.value(self.output) if text.answers else None
        elif self.call == "embed":
            out["output"] = self.output  # how many vectors, of what size
        return out, None

    def _options(self, text: _Text) -> dict[str, Any]:
        if self.call != "chat":
            return {}
        out: dict[str, Any] = {"max_tokens": self.cfg.max_tokens}
        for name, value in self.opts.items():
            if value is None or name in ("system", "_tools", "prefix_scope"):  # in `messages`, in `tools`, internal
                continue
            if isinstance(value, (bool, int, float)):
                out[name] = value
            elif (kept := text.value(value)) is not None:
                out["response_format" if name == "_format" else name] = kept
        return out


# ------------------------------------------------------------------ model calls


class _Tap:
    """`ResolvedModel.tap` of one request: hands out the model behind each attempt with its calls recorded."""

    __slots__ = ("reason", "rec", "recorder", "scope")

    def __init__(self, scope: Scope, rec: _Rec, reason: str | None):
        self.scope, self.rec, self.reason = scope, rec, reason
        self.recorder = scope.recorder

    def __call__(self, owner: ResolvedModel, i: int, model: Model, call: ModelCall | None) -> Any:
        return _Watched(self, owner, i, model, call)

    @_guarded
    def begin(self, what: str, owner: ResolvedModel, i: int, model: Model, call: ModelCall | None,
              opts: dict[str, Any]) -> _Call | None:
        if self.recorder.stopped:
            return None
        reason = "upstream_error" if i else self.reason or self.rec.model_reason or "first"
        span = call.span[1] if call is not None and call.span is not None else None
        entry = _Call(what, owner, i, model.config, reason, span if span is None or span >= 0 else None, opts)
        if call is not None:
            call.seen = entry
        if (key := _TENANT_KEY.get()) is not None:
            self.recorder.scrub.add([key.reveal()])
        return entry

    @_guarded
    def end(self, entry: _Call) -> None:
        entry.dur_ms = (time.perf_counter() - entry.started) * 1000
        if self.scope.closed:  # a task that outlived the request: the call is charged before the loop goes on
            with contextlib.suppress(RuntimeError):  # no loop: a generator that is collected at the very end
                asyncio.get_running_loop().call_soon(self.scope.add, entry)
        else:
            self.scope.add(entry)


class _Watched:
    """A model whose calls are recorded. Exceptions, cancellation and every item pass through unchanged."""

    __slots__ = ("call", "i", "model", "owner", "tap")

    def __init__(self, tap: _Tap, owner: ResolvedModel, i: int, model: Model, call: ModelCall | None):
        self.tap, self.owner, self.i, self.model, self.call = tap, owner, i, model, call

    def _begin(self, what: str, opts: dict[str, Any], messages: list[Message] | None = None) -> _Call | None:
        entry = self.tap.begin(what, self.owner, self.i, self.model, self.call, opts)
        if entry is not None and messages is not None:
            entry.messages = build_messages(messages, opts)
        return entry

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:
        entry = self._begin("chat", opts, messages)
        try:
            async with contextlib.aclosing(self.model.stream(messages, **opts)) as inner:  # type: ignore[type-var]
                async for d in inner:
                    if entry is not None:
                        entry.saw(d)
                    yield d
        except BaseException as exc:
            if entry is not None:
                entry.failed(exc)
            raise
        finally:
            if entry is not None:
                self.tap.end(entry)

    async def _whole(self, entry: _Call | None, aw: Any, done: Callable[[_Call, Any], None]) -> Any:
        try:
            out = await aw
            if entry is not None:
                done(entry, out)
            return out
        except BaseException as exc:
            if entry is not None:
                entry.failed(exc)
            raise
        finally:
            if entry is not None:
                self.tap.end(entry)

    async def complete(self, messages: list[Message], **opts: Any) -> Completion:
        def done(entry: _Call, out: Completion) -> None:
            entry.parts, entry.finish, entry.usage = [out.text], out.finish_reason, out.usage

        return await self._whole(self._begin("chat", opts, messages), self.model.complete(messages, **opts), done)

    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        entry = self._begin("predict", opts)
        if entry is not None:
            entry.inputs = inputs

        def done(entry: _Call, out: Prediction) -> None:
            entry.output, entry.usage = out.output, out.usage

        return await self._whole(entry, self.model.predict(inputs, **opts), done)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        from epigram.types import Message

        entry = self._begin("embed", {}, [Message(role="user", content=t) for t in texts])

        def done(entry: _Call, out: list[list[float]]) -> None:
            entry.output = {"vectors": len(out), "dimensions": len(out[0]) if out else 0}

        return await self._whole(entry, self.model.embed(texts), done)


# ------------------------------------------------------------------ one request, run or job


class Scope:
    """What one request, the rest of one agent run or one attempt of a job did, until it ends."""

    __slots__ = ("closed", "hide", "id", "items", "job_id", "recorder", "route", "run_id", "token", "unchecked", "waiting_miss")

    def __init__(self, recorder: DevRecorder, id: str, route: str, run_id: str | None, job_id: str | None):
        self.recorder = recorder
        self.id, self.route, self.run_id, self.job_id = id, route, run_id, job_id
        self.items: list[Any] = []
        self.closed = False
        self.hide = False  # a guard flagged it: no text is kept
        self.unchecked = False  # the guards of the answer were cut off: no answer is kept, as in the event record
        self.token: Token[Scope | None] | None = None
        self.waiting_miss: _CacheMiss | None = None

    def add(self, item: Any) -> None:
        r = self.recorder
        with r._cond:
            if not self.closed:
                # errors have room of their own, so that a loop that logs cannot hide what went wrong
                if len(self.items) < SCOPE_ENTRIES + (100 if item.kind == "error" else 0):
                    self.items.append(item)
                else:
                    r.dropped += 1
                return
        r._put(self, [item])

    @_guarded
    def error(self, exc: BaseException, where: str, always: bool = False) -> None:
        """An exception that ended something. An `HTTPError` below 500 is an answer and not an error, unless `always`."""
        if isinstance(exc, HTTPError):
            if exc.code.startswith("guard_") and not self.recorder.keep_flagged:
                self.hide = True
            if exc.status < 500 and not always:
                return
        if self.recorder._first_time(exc, self.id):
            self.add(_Error(exc, where))

    def tap(self, rec: _Rec, reason: str | None = None) -> _Tap:
        return _Tap(self, rec, reason)

    @_guarded
    def started(self, kind: str, id: str, name: str) -> None:
        """This scope started an agent run or a job."""
        if kind == "run":
            self.run_id = id
        self.recorder._link(Link(id, kind, name, self.id, _now()))

    async def missed(self, store: Any, scope: str, key: bytes, failed: bool) -> None:
        """A cache lookup found nothing."""
        try:
            expired = not failed and hasattr(store, "expired") and await store.expired(scope, key)
            self.waiting_miss = miss = _CacheMiss("lookup_failed" if failed else "expired" if expired else "no_entry")
            self.add(miss)
        except Exception as exc:  # noqa: BLE001
            self.recorder._stop(exc)

    @_guarded
    def no_key(self) -> None:
        self.waiting_miss = miss = _CacheMiss("no_cache_key")
        miss.why_not = "no_cache_key"
        self.add(miss)

    @_guarded
    def stored(self, rec: _Rec, stored: bool) -> None:
        """Whether the answer of a miss went into the cache, and if not, why (`Pipeline._cacheable`)."""
        from epigram.runtime.guards import flagged, unchecked

        miss = self.waiting_miss
        if miss is None:
            return
        miss.stored = stored
        if not stored:
            miss.why_not = (
                "error" if rec.error_code is not None or rec.status != 200 else
                "cut_off" if rec.cancelled or not rec.complete else
                "agent_run" if rec.run is not None else
                "guard" if flagged(rec.guard) or unchecked(rec.guard) else
                "finish_reason" if rec.finish_reason not in (None, "stop", "length") else "other")

    @_guarded
    def close(self, hide: bool) -> None:
        """Everything is known: hand it to the writer."""
        self.hide = self.hide or hide
        with self.recorder._cond:
            if self.closed:
                return
            self.closed = True
            items, self.items = self.items, []
        self.recorder._put(self, items)

    def leave(self) -> None:
        token, self.token = self.token, None
        if token is not None:
            try:
                _CURRENT.reset(token)
            except ValueError:  # ended in another context than it began in
                if _CURRENT.get() is self:
                    _CURRENT.set(None)


# ------------------------------------------------------------------ the recorder


class DevRecorder:
    """Made by `start`. The methods below "reading" are for Studio: call them in a thread, they read a file."""

    def __init__(self, config: Config, root: Path):
        self.config = config
        self.root = root.resolve()
        self.mode = config.storage.log_prompts
        self.keep_flagged = config.guard.log_flagged_text
        self.kinds = tuple(config.pii.detectors)
        days = config.storage.log_retention_days
        self.path = data_dir(config) / DEV_FILE
        self.file = DevFile(self.path, self.mode, min(MAX_AGE_DAYS, days) if days > 0 else MAX_AGE_DAYS)
        self.scrub = Scrubber()
        self.scrub.learn(config)
        self.dropped = 0
        self.stopped: str | None = None  # why it gave up
        self._resets = 0
        self._cond = threading.Condition()  # reentrant: a finalizer may log while this thread holds it
        self._queue: deque[tuple[Scope | None, Any]] = deque()
        self._chars = 0
        self._idle = self._rush = self._closing = False
        self._io = threading.Lock()  # the file: the writer thread, or `clear`
        self._shown: dict[str, tuple[str, bool]] = {}
        self._package = Path(__file__).resolve().parents[1]
        self._thread = threading.Thread(target=self._work, name="epigram-dev-recorder", daemon=True)
        self._before = logging.getLogRecordFactory()

    def _start(self) -> None:
        with self._io:
            self.file.open()
        self._thread.start()
        logging.setLogRecordFactory(self._make_record)

    def learn(self) -> None:
        """Look for secrets again: startup hooks can set environment variables."""
        with contextlib.suppress(Exception):
            self.scrub.learn(self.config)

    def close(self) -> None:
        """Write what waits, then stop."""
        if logging.getLogRecordFactory() == self._make_record:
            logging.setLogRecordFactory(self._before)
        with self._cond:
            self._closing = True
            self._cond.notify_all()
        if self._thread.is_alive():
            self._thread.join(5.0)
        if self._io.acquire(timeout=1.0):  # else the disk hangs: the process ends anyway
            try:
                self.file.close()
            finally:
                self._io.release()
        linecache.clearcache()

    def _stop(self, exc: BaseException) -> None:
        """The recorder failed: say so once and get out of the way."""
        with self._cond:
            if self.stopped is not None:
                return
            self.stopped = type(exc).__name__
            self.dropped += len(self._queue)
            self._queue.clear()
            self._chars = 0
            self._cond.notify_all()
        where = traceback.extract_tb(exc.__traceback__)[-1:]
        at = f" at {Path(where[0].filename).name}:{where[0].lineno}" if where else ""
        log.warning("the dev recorder stopped (%s%s); requests are served as before, but Studio gets no more prompts, "
                    "errors and log lines until the next restart", type(exc).__name__, at)

    # -- called while requests run -----------------------------------------------------------------------------------
    @_guarded
    def open(self, id: str, route: str, *, run_id: str | None = None, job_id: str | None = None) -> Scope | None:
        if self.stopped is not None:
            return None
        scope = Scope(self, id, route, run_id, job_id)
        parent = _CURRENT.get()
        if parent is not None and parent.id != id:
            self._link(Link(id, "run" if run_id else "job" if job_id else "request", route, parent.id, _now()))
        scope.token = _CURRENT.set(scope)
        return scope

    @contextlib.contextmanager
    def request(self, id: str, route: str) -> Iterator[None]:
        """A request to an endpoint of epigram itself, such as `POST /jobs/{name}`, which has no event record."""
        scope = self.open(id, route)
        try:
            yield
        finally:
            if scope is not None:
                scope.close(False)
                scope.leave()

    @_guarded
    def error(self, exc: BaseException, where: str) -> None:
        """An exception outside of any request."""
        if self.stopped is None and self._first_time(exc, ""):
            self._put(None, [_Error(exc, where)])

    def started(self, kind: str, id: str, name: str) -> None:
        scope = _CURRENT.get()
        if scope is not None:
            scope.started(kind, id, name)

    @staticmethod
    def _first_time(exc: BaseException, scope_id: str) -> bool:
        """An exception passes several places on its way out: one that logs it, then the one that answers the client."""
        if getattr(exc, "_epigram_dev", None) == scope_id:
            return False
        with contextlib.suppress(Exception):
            exc._epigram_dev = scope_id  # type: ignore[attr-defined]
        return True

    def _make_record(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record = self._before(*args, **kwargs)
        if not _muted.get() and self.stopped is None and not self._closing and record.name and record.name not in SKIPPED_LOGGERS:
            self._logged(record)
        return record

    @_guarded
    def _logged(self, record: logging.LogRecord) -> None:
        scope = _CURRENT.get()
        if scope is not None and scope.recorder is not self:
            return
        exc = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
        if exc is not None and self._first_time(exc, scope.id if scope is not None else ""):
            error = _Error(exc, record.name)
            if scope is not None:
                scope.add(error)
            else:
                self._put(None, [error])
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001  (arguments that do not fit: logging reports that itself)
            message = str(record.msg)
        line = _LogLine(record, message)
        if scope is not None:
            scope.add(line)
        else:
            self._put(None, [line])

    def _link(self, link: Link) -> None:
        self._put(None, [link])

    def _put(self, scope: Scope | None, items: list[Any]) -> None:
        if not items or self.stopped is not None:
            return
        sizes = [0 if isinstance(i, Link) else i.size() for i in items]
        with self._cond:
            if self._closing:
                return
            for item, size in zip(items, sizes, strict=True):
                if len(self._queue) >= QUEUE_ENTRIES or self._chars + size > QUEUE_CHARS:
                    self.dropped += 1
                    continue
                self._queue.append((scope, item))
                self._chars += size
            if self._idle:
                self._cond.notify_all()

    # -- the writer thread -------------------------------------------------------------------------------------------
    def _work(self) -> None:
        cond = self._cond
        while True:
            with cond:
                while not self._queue and not self._closing:
                    self._idle = True
                    cond.notify_all()
                    cond.wait()
                self._idle = False
                if not self._queue:
                    cond.notify_all()
                    return
                if not self._rush and not self._closing:
                    cond.wait(WRITE_DELAY_S)  # the loop goes on with other requests first, and one write takes them all
                batch = [self._queue.popleft() for _ in range(min(BATCH, len(self._queue)))]
                self._chars = max(0, self._chars - sum(0 if isinstance(i, Link) else i.size() for _, i in batch))
            self._write(batch)

    def _write(self, batch: list[tuple[Scope | None, Any]]) -> None:
        entries: list[Entry] = []
        links: list[Link] = []
        for scope, item in batch:
            if isinstance(item, Link):
                links.append(item)
                continue
            try:
                entries.append(self._render(scope, item))
            except Exception:  # noqa: BLE001  (one entry that cannot be written: the others can)
                self.dropped += 1
        try:
            with self._io:
                try:
                    self.file.write(entries, links)
                except sqlite3.DatabaseError as exc:
                    if isinstance(exc, sqlite3.OperationalError) or self._resets:
                        raise  # a full disk, or damaged again
                    self._resets += 1
                    self.file.reset()
                    self.file.write(entries, links)
        except Exception as exc:  # noqa: BLE001
            self.dropped += len(entries)
            self._stop(exc)

    def _render(self, scope: Scope | None, item: Any) -> Entry:
        hidden = scope is not None and scope.hide
        text = _Text(None if hidden or self.mode == "off" else self._clean, self.config.storage.log_media == "meta")
        text.answers = scope is None or not scope.unchecked
        data, fingerprint = item.render(text, self)
        data["text"] = "flagged" if hidden else self.mode
        data["cut"] = text.cut
        ids = (scope.id, scope.run_id, scope.job_id, scope.route) if scope is not None else (None, None, None, None)
        return Entry(item.kind, item.ts, *ids, item.name, item.level, fingerprint, dev_sqlite.dump(data))

    def _clean(self, text: str) -> str:
        text = self.hide_secrets(text)
        if self.mode == "redacted":
            text, _ = pii.redact(text, self.kinds)
        return text

    def hide_secrets(self, text: str) -> str:
        return _AUTH.sub(lambda m: f"{m[1] or m[2]}{MASK}", self.scrub(text))

    # -- files and source --------------------------------------------------------------------------------------------
    def shown(self, name: str) -> tuple[str, bool]:
        """A file as it is shown, and whether it is the developer's: inside the project and not an installed package.
        Their files are relative to the project, others to the folder Python found them in."""
        found = self._shown.get(name)
        if found is None:
            found = self._shown[name] = self._look(name)
        return found

    def _look(self, name: str) -> tuple[str, bool]:
        path = Path(name)
        if not path.is_absolute():  # "<string>", "<frozen importlib._bootstrap>"
            return name, False
        path = path.resolve()
        if path.is_relative_to(self.root) and not path.is_relative_to(self._package):
            rel = path.relative_to(self.root)
            if not any(p in ("site-packages", "dist-packages", "node_modules") or p.startswith(".") for p in rel.parts):
                return rel.as_posix(), True
        above = [Path(p).resolve() for p in sys.path if p]
        best = max((p for p in above if path.is_relative_to(p)), key=lambda p: len(p.parts), default=None)
        return (path.relative_to(best) if best is not None else path).as_posix(), False

    def source(self, name: str, line: int) -> list[tuple[int, str]]:
        """The lines around `line`. One that gives a name like `password` a literal value is left out."""
        lines = linecache.getlines(name)
        first = max(1, line - SOURCE_LINES)
        out = []
        for n in range(first, min(len(lines), line + SOURCE_LINES) + 1):
            code = lines[n - 1].rstrip("\n")[:500]
            out.append((n, MASK if SECRET_LITERAL.search(code) else self.hide_secrets(code)))
        return out

    # -- reading -----------------------------------------------------------------------------------------------------
    def flush(self, timeout_s: float = 2.0) -> bool:
        """Wait until everything handed over so far is in the file. Every method below does it first."""
        with self._cond:
            if not self._thread.is_alive():
                return True
            self._rush = True
            self._cond.notify_all()
            try:
                return self._cond.wait_for(lambda: self._idle and not self._queue, timeout_s)
            finally:
                self._rush = False

    def _read(self, fn: Callable[..., Any], empty: Any, *args: Any, **kwargs: Any) -> Any:
        self.flush()
        try:
            return fn(self.path, *args, **kwargs)
        except sqlite3.Error:  # damaged or replaced a moment ago: the next write starts a new file
            return empty

    def list_errors(self, limit: int = 100) -> list[dict[str, Any]]:
        """One row per error, the latest first: `fingerprint`, `count`, `first_ts`, `last_ts`, and its last occurrence."""
        return self._read(dev_sqlite.error_groups, [], limit)

    def get_error(self, ref: int | str) -> dict[str, Any] | None:
        """An error by its fingerprint (the last occurrence) or by the `id` of an occurrence, with `occurrences`."""
        return self._read(dev_sqlite.error, None, ref)

    def job_errors(self) -> dict[str, dict[str, Any]]:
        """Job id -> the last recorded error of that job."""
        found = self._read(dev_sqlite.find, [], "error", limit=1000)
        return {e["job_id"]: e for e in reversed(found) if e["job_id"]}

    def cache_misses(self) -> dict[str, dict[str, Any]]:
        """Request id -> why the cache had no answer for it (`reason`) and why the new one was not kept (`not_stored`)."""
        return {e["request_id"]: e for e in self._read(dev_sqlite.find, [], "cache", limit=1000)}

    def list_logs(self, *, level: int | str | None = None, logger: str | None = None, text: str | None = None,
                  request_id: str | None = None, after: int | None = None, before: int | None = None,
                  limit: int = 200) -> list[dict[str, Any]]:
        """Log lines, the newest first. `level` is the lowest one, `after` and `before` are ids."""
        if isinstance(level, str):
            level = logging.getLevelNamesMapping().get(level.upper(), 0)
        return self._read(dev_sqlite.find, [], "log", level=level, name=logger, text=text, request_id=request_id,
                          after=after, before=before, limit=limit)

    def list_model_calls(self, *, model: str | None = None, route: str | None = None, request_id: str | None = None,
                         after: int | None = None, before: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Model calls, the newest first, with their messages and answers."""
        return self._read(dev_sqlite.find, [], "model", name=model, route=route, request_id=request_id, after=after,
                          before=before, limit=limit)

    def timeline(self, id: str) -> dict[str, Any]:
        """Everything a request caused, oldest first; also for the id of an agent run or a job.

        `started_by`: the request, run or job that started it, or None. `started`: the runs, jobs and nested requests
        that came from it, directly or not. `records`: their event records, without the spans. `events`: the recorded
        entries, plus a `span` entry for every span that no recorded model call shows better.

        The server writes event records up to a second late: await ``app.sink.flush()`` first."""
        parent, started, entries = self._read(dev_sqlite.linked, (None, [], []), id)
        records = self._records({id, *(s["id"] for s in started)})
        return {"id": id, "started_by": parent, "started": started, "records": records,
                "events": with_spans(records, entries)}

    def _records(self, ids: set[str]) -> list[dict[str, Any]]:
        out = []
        needles = [f'"request_id":{json.dumps(i)}' for i in ids]
        try:
            reader = _core.EventLogReader.open(str(events_dir(self.config)))
        except CoreError:
            return []
        while True:
            try:
                for _type, raw, _segment, _offset in reader:
                    if any(n in raw for n in needles) and (r := json.loads(raw)).get("request_id") in ids:
                        out.append(r)
                return sorted(out, key=lambda r: r["ts"])
            except CoreError as exc:
                if exc.code != "Corrupt":  # after damage in the middle the reader goes on behind it
                    return out

    def clear(self) -> None:
        """Delete everything that was recorded."""
        self.flush()
        with self._cond:
            self._queue.clear()
            self._chars = 0
            self.dropped = 0
        with self._io:
            if self.stopped is None:
                self.file.reset()
            else:
                self.file.close()
                dev_sqlite.delete_file(self.path)

    def status(self) -> dict[str, Any]:
        entries = self._read(dev_sqlite.counts, {})
        return {
            "recording": self.stopped is None, "stopped": self.stopped, "path": str(self.path),
            "size_bytes": dev_sqlite.disk_bytes(self.path), "max_bytes": self.file.max_bytes,
            "max_age_days": self.file.max_age_days, "log_prompts": self.mode, "entries": entries,
            "queued": len(self._queue), "queue_max": QUEUE_ENTRIES, "dropped": self.dropped,
        }


def with_spans(records: list[dict[str, Any]], entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The recorded entries and the spans of the records, oldest first. Takes the spans out of the records."""
    out, calls = list(entries), {(e["request_id"], e["span"]): e["ts"] for e in entries if e["kind"] == "model"}
    for r in records:
        spans = (r.get("trace") or {}).pop("spans", ())
        shown = {s["i"]: calls[r["request_id"], s["i"]] - s["start_ms"] for s in spans if (r["request_id"], s["i"]) in calls}
        # A record keeps its start in whole milliseconds. A recorded call has the exact time, which keeps a fast tool
        # call behind the model call that asked for it.
        start = min(shown.values(), default=r["ts"])
        for s in spans:
            if s["name"] == "epigram.model" and s["i"] in shown:
                continue
            out.append({"kind": "span", "ts": start + s["start_ms"], "request_id": r["request_id"],
                        "route": r.get("route"), "name": s["name"], "dur_ms": s["dur_ms"], "status": s["status"],
                        "attrs": s["attrs"], "span": s["i"], "parent": s["parent"]})
    return sorted(out, key=lambda e: e["ts"])


def start(config: Config, root: Path) -> DevRecorder | None:
    """The recorder of an app that holds the lock of its data directory. None, and one log line, when it cannot start."""
    try:
        recorder = DevRecorder(config, root)
        recorder._start()
        return recorder
    except Exception as exc:  # noqa: BLE001  (a tool for the developer never stops their app)
        log.warning("the dev recorder could not start (%s); Studio gets no prompts, errors and log lines", type(exc).__name__)
        return None

