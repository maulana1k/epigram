"""Local GGUF models on the embedded engine.

One `EngineHandle` per loaded model connects the C++ engine to the asyncio loop: the engine's notify fd is registered
with `loop.add_reader`; on each wakeup `take_ready()` (which also drains the notifier) lists the streams with new
frames and each of them is read completely with `Stream.read_all()`. C++ never calls Python and no engine thread
touches the loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

from epigram import _core
from epigram.config import MAX_SEQS, PREFIX_SLOTS, ModelConfig
from epigram.errors import CoreError, HTTPError, UpstreamError
from epigram.models import local_tools
from epigram.models.base import ModelBase, build_messages, check_opts, estimate_text
from epigram.models.toolcalls import ToolDelta, ToolSpec
from epigram.types import Delta, Message, Usage

log = logging.getLogger("epigram.models.local")

FRAME_TEXT = _core.FRAME_TEXT
FRAME_DONE = _core.FRAME_DONE
FRAME_ERROR = _core.FRAME_ERROR

_SAMPLING_KEYS = ("temperature", "top_p", "top_k", "min_p", "repeat_penalty", "seed")


class LocalStream:
    """Frames of one engine stream, buffered on the loop thread. Consume with `frames()`."""

    __slots__ = ("_buf", "_closed_error", "_done", "_event", "stream")

    def __init__(self, stream: Any):
        self.stream = stream
        self._buf: deque[tuple[int, bytes]] = deque()
        self._event = asyncio.Event()
        self._done = False
        self._closed_error: str | None = None

    @property
    def id(self) -> int:
        return self.stream.id

    def _feed(self) -> None:
        frames = self.stream.read_all()
        if not frames:
            return
        self._buf.extend(frames)
        if frames[-1][0] != FRAME_TEXT:
            self._done = True
        self._event.set()

    def _abort(self, message: str) -> None:
        """The handle closed before the stream finished: wake the consumer with an error frame."""
        if not self._done:
            self._closed_error = message
            self._done = True
            self._event.set()

    def cancel(self) -> None:
        self.stream.cancel()

    async def frames(self) -> AsyncIterator[tuple[int, bytes]]:
        while True:
            while self._buf:
                yield self._buf.popleft()
            if self._done:
                if self._closed_error is not None:
                    yield FRAME_ERROR, self._closed_error.encode()
                return
            self._event.clear()
            await self._event.wait()


class EngineHandle:
    """One per loaded local model: owns the engine and its reader registration on the loop."""

    def __init__(self, engine: Any, loop: asyncio.AbstractEventLoop):
        self.engine = engine
        self.loop = loop
        self._streams: dict[int, LocalStream] = {}
        self._fd = engine.notify_fd()
        self._closed = False
        loop.add_reader(self._fd, self._on_ready)

    def _on_ready(self) -> None:
        # take_ready() drains the notifier; every returned stream must be read until empty (read_all does that).
        for sid in self.engine.take_ready():
            ls = self._streams.get(sid)
            if ls is not None:
                ls._feed()

    def _register(self, stream: Any) -> LocalStream:
        ls = LocalStream(stream)
        self._streams[ls.id] = ls
        return ls

    def release(self, ls: LocalStream) -> None:
        self._streams.pop(ls.id, None)

    def open_stream(self, prompt: str, **sampling: Any) -> LocalStream:
        """Raw prompt (no chat template; control-token text stays plain text)."""
        self._check_open()
        return self._register(self.engine.submit(prompt, **sampling))

    def open_chat(self, messages: Sequence[tuple[str, str]], **sampling: Any) -> LocalStream:
        """Chat messages through the model's chat template; message content never becomes control tokens."""
        self._check_open()
        return self._register(self.engine.submit_chat(list(messages), **sampling))

    def _check_open(self) -> None:
        if self._closed:
            raise UpstreamError("local engine is shut down", retryable=True)

    @property
    def closed(self) -> bool:
        return self._closed

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.loop.remove_reader(self._fd)
        for ls in list(self._streams.values()):
            ls.cancel()
            ls._abort("local engine shut down")
        self._streams.clear()
        # ~Engine joins the scheduler thread: close() runs with the GIL released, off the loop.
        await asyncio.to_thread(self.engine.close)


def _upstream(exc: CoreError, name: str, *, before_first_token: bool = True) -> UpstreamError | HTTPError:
    code = getattr(exc, "code", "")
    if code == "Invalid":
        # The request itself is wrong (for example prompt + max_tokens > n_ctx): retrying or falling back to
        # another model would not help, and it is not an outage. Clients get a clear 422.
        return HTTPError(422, "invalid_request", f"local model {name!r}: {exc}")
    # Full: the engine queue is at capacity, try the next model in the chain.
    return UpstreamError(f"local model {name!r}: {exc} ({code})", retryable=code == "Full",
                         before_first_token=before_first_token)


class LocalModel(ModelBase):
    """`provider = "local"`: a GGUF model on the embedded engine. `config.path` must be absolute (the registry
    resolves it against the project root)."""

    supports_tools = True

    def __init__(self, name: str, config: ModelConfig):
        self.name = name
        self.config = config
        self.loaded = False
        self.load_error: str | None = None
        self._handle: EngineHandle | None = None
        self._info: dict[str, Any] | None = None

    # -- lifecycle --------------------------------------------------------
    def _load_kwargs(self) -> dict[str, Any]:
        c = self.config
        return {
            "n_ctx": c.n_ctx,
            "max_seqs": c.max_seqs,
            "n_threads": 0 if c.threads == "auto" else int(c.threads),
            "n_gpu_layers": -1 if c.gpu_layers == "auto" else int(c.gpu_layers),
            "embedding": c.embedding,
            "prefix_cache": c.prefix_cache,
            # config.py keeps max_seqs low enough for MIN_PREFIX_SLOTS when the cache is on; 1 is unused when it is off
            "prefix_slots": max(1, min(PREFIX_SLOTS, MAX_SEQS - c.max_seqs)),
        }

    async def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Loads the model in a thread (GIL released). Sets `loaded` or `load_error`; raises on failure."""
        loop = loop or asyncio.get_running_loop()
        path = self.config.path
        try:
            if path is None:
                raise CoreError("no path configured")
            engine = await asyncio.to_thread(_core.Engine.load, str(Path(path)), **self._load_kwargs())
        except CoreError as exc:
            self.load_error = f"{exc} ({getattr(exc, 'code', 'error')})"
            raise
        self._handle = EngineHandle(engine, loop)
        self._info = engine.info()
        self.loaded = True
        self.load_error = None

    async def aclose(self) -> None:
        handle, self._handle = self._handle, None
        self.loaded = False
        if handle is not None:
            await handle.aclose()

    def info(self) -> dict[str, Any] | None:
        """Engine info (`name`, `n_ctx_train`, `n_vocab`, `n_embd`, `embedding`) once loaded."""
        return dict(self._info) if self._info is not None else None

    def stats(self) -> dict[str, Any] | None:
        h = self._handle
        if h is None or h.closed:
            return None
        return h.engine.stats()

    def _require(self) -> EngineHandle:
        h = self._handle
        if h is None or h.closed:
            reason = f": {self.load_error}" if self.load_error else ""
            raise UpstreamError(f"local model {self.name!r} is not loaded{reason}", retryable=True)
        return h

    # -- generation -------------------------------------------------------
    def _sampling(self, opts: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"max_tokens": int(opts.get("max_tokens") or self.config.max_tokens)}
        for k in _SAMPLING_KEYS:
            if opts.get(k) is not None:
                out[k] = opts[k]
        stop = opts.get("stop")
        if stop:
            out["stop"] = [stop] if isinstance(stop, str) else list(stop)
        out["prefix_scope"] = "" if self.config.shared_prefix else str(opts.get("prefix_scope") or "")
        grammar = opts.get("grammar")
        if grammar:
            # GBNF from epigram.guard.grammar.compile_schema (compiled once at startup). The engine samples only tokens
            # the grammar allows and ends the output with EOG once it is complete; a `length` finish means the output
            # is incomplete.
            out["grammar"] = str(grammar)
        if opts.get("_tools"):
            out["grammar"] = local_tools.turn_grammar(opts["_tools"], out.get("grammar"))
            out["grammar_root"] = local_tools.GRAMMAR_ROOT
        return out

    async def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:  # type: ignore[override]
        check_opts(opts)
        handle = self._require()
        tools = opts.get("_tools") or ()
        msgs = local_tools.prompt(build_messages(messages, opts), tools)
        reader = local_tools.TurnReader() if tools else None
        try:
            ls = handle.open_chat(msgs, **self._sampling(opts))
        except CoreError as exc:
            raise _upstream(exc, self.name) from None
        text_seen = False
        finished = False
        try:
            async for kind, payload in ls.frames():
                if kind == FRAME_TEXT:
                    text = payload.decode("utf-8", errors="replace")
                    if reader is not None:
                        text = reader.feed(text)
                        if not text:
                            continue
                    text_seen = True
                    yield Delta(text=text)
                    continue
                finished = True
                if kind == FRAME_ERROR:
                    raise UpstreamError(f"local model {self.name!r}: {payload.decode('utf-8', errors='replace')}",
                                        retryable=False, before_first_token=not text_seen)
                res = json.loads(payload)
                finish = res.get("finish")
                if finish == "cancelled":
                    return
                if finish not in ("stop", "length"):
                    raise UpstreamError(f"local model {self.name!r}: {res.get('error') or finish}",
                                        retryable=False, before_first_token=not text_seen)
                usage = Usage(tokens_in=int(res["tokens_in"]), tokens_out=int(res["tokens_out"]),
                              tokens_cached=int(res["tokens_cached"]))
                if reader is not None and finish == "stop":  # calls of a turn that was cut off must not run
                    try:
                        text, calls = reader.end()
                    except ValueError as exc:
                        raise UpstreamError(f"local model {self.name!r}: the turn ended inside a tool call ({exc}); a "
                                            "stop string may have matched there", retryable=False) from None
                    if calls:
                        yield ToolDelta(finish_reason=finish, usage=usage, calls=calls)
                        return
                    if text:
                        yield Delta(text=text)
                yield Delta(finish_reason=finish, usage=usage)
                return
        finally:
            if not finished:
                ls.cancel()  # client disconnect (aclose) or consumer cancelled: free the sequence
            handle.release(ls)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        handle = self._require()
        if not self.config.embedding:
            raise UpstreamError(f"local model {self.name!r} is not an embedding model (set embedding = true)",
                                retryable=False)
        try:
            return await asyncio.to_thread(handle.engine.embed, list(texts))
        except CoreError as exc:
            raise _upstream(exc, self.name) from None

    def estimate_tokens(self, messages: list[Message], tools: Sequence[ToolSpec] = ()) -> int:
        """Exact once loaded: the engine counts tokens the way it will tokenize the request."""
        sent = local_tools.prompt(messages, tools)
        h = self._handle
        if h is not None and not h.closed:
            try:
                if self.config.embedding:  # embedding inputs are tokenized one by one, without a template
                    return sum(int(h.engine.count_tokens(text)) for _, text in sent)
                return int(h.engine.count_chat_tokens(sent))
            except CoreError:
                pass
        return estimate_text("\n".join(text for _, text in sent), self.config)
