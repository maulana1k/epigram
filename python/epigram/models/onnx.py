"""ONNX models on the embedded ONNX Runtime engine.

epigram-core loads ONNX Runtime at runtime (`dlopen`) from the shared library inside the `onnxruntime` wheel
(`pip install epigram[onnx]`) or from `[models.x] onnx_library`. This module finds that library without importing the
`onnxruntime` Python package (`importlib.util.find_spec` only: importing it would put a second ONNX Runtime copy in
the process) and passes its absolute path to the engine, so C++ never searches.

One `OnnxHandle` per loaded model connects the engine to the asyncio loop the same way `models/local.py` does: the
engine's notify fd is registered with `loop.add_reader`; on each wakeup `take_ready()` (which also drains the
notifier) lists finished jobs and their futures are resolved. The batcher thread never touches Python.

`OnnxModel.predict(inputs)` takes one item: a mapping of input name to `Tensor` (or raw values converted with
`Tensor.of` using the model's dtype), or a single `Tensor`/value for a single-input model. Every tensor keeps its
batch dimension (dim 0, usually 1). The output is a dict of output name to `Tensor`, in model output order.
"""

from __future__ import annotations

import asyncio
import glob
import importlib.util
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from epigram import _core
from epigram.config import ModelConfig
from epigram.errors import CoreError, HTTPError, UpstreamError
from epigram.models.base import ModelBase, cost_usd
from epigram.types import Prediction, Tensor, Usage

F113_HINT = "install it with `pip install epigram[onnx]`, or set onnx_library"


def _core_error(message: str, code: str) -> CoreError:
    exc = CoreError(message)
    exc.code = code
    return exc


def _version_key(path: str) -> tuple[int, ...]:
    m = re.search(r"libonnxruntime[.-]?(?:so\.)?([0-9][0-9.]*)", os.path.basename(path))
    if not m:
        return ()
    return tuple(int(p) for p in m.group(1).strip(".").split(".") if p.isdigit())


def find_library(explicit: str = "") -> str:
    """Absolute path of the ONNX Runtime shared library: `explicit` (`[models.x] onnx_library`) when set, else the
    library inside the installed `onnxruntime` package (`capi/libonnxruntime*.dylib` on macOS,
    `capi/libonnxruntime.so*` elsewhere), highest version first. Raises CoreError (code NotFound, F113) otherwise.
    Never imports `onnxruntime`."""
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise _core_error(f"F113: onnx_library not found: {explicit}", "NotFound")
        return str(p.resolve())
    try:
        spec = importlib.util.find_spec("onnxruntime")
    except (ImportError, ValueError):
        spec = None
    locations = list(spec.submodule_search_locations or []) if spec is not None else []
    pattern = "libonnxruntime*.dylib" if sys.platform == "darwin" else "libonnxruntime.so*"
    found: list[str] = []
    for loc in locations:
        found.extend(glob.glob(os.path.join(loc, "capi", pattern)))
    if not found:
        why = "is not installed" if spec is None else "has no shared library in onnxruntime/capi"
        raise _core_error(f"F113: ONNX Runtime {why}; {F113_HINT}", "NotFound")
    found.sort(key=_version_key)
    return str(Path(found[-1]).resolve())


class OnnxHandle:
    """One per loaded ONNX model: owns the engine and its reader registration on the loop."""

    def __init__(self, engine: Any, loop: asyncio.AbstractEventLoop):
        self.engine = engine
        self.loop = loop
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._fd = engine.notify_fd()
        self._closed = False
        loop.add_reader(self._fd, self._on_ready)

    def _on_ready(self) -> None:
        for jid in self.engine.take_ready():
            fut = self._pending.pop(jid, None)
            if fut is not None and not fut.done():
                fut.set_result(None)

    async def run(self, inputs: list[tuple[str, list[int], bytes]]) -> list[tuple[str, list[int], bytes]]:
        """Submits one item and waits for its outputs. Raises CoreError from the engine."""
        if self._closed:
            raise UpstreamError("onnx engine is shut down", retryable=True)
        job = self.engine.submit(inputs)
        # Registered before the next loop iteration, so the reader callback cannot miss this job's id.
        fut = self.loop.create_future()
        self._pending[job.id] = fut
        try:
            await fut
        except asyncio.CancelledError:
            job.cancel()
            raise
        finally:
            self._pending.pop(job.id, None)
        return job.result()

    @property
    def closed(self) -> bool:
        return self._closed

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.loop.remove_reader(self._fd)
        # close() fails queued jobs with Cancelled and joins the batcher: off the loop, GIL released.
        await asyncio.to_thread(self.engine.close)
        for fut in self._pending.values():
            if not fut.done():
                fut.set_result(None)  # job.result() now raises CoreError Cancelled
        self._pending.clear()


def _upstream(exc: CoreError, name: str) -> UpstreamError | HTTPError:
    code = getattr(exc, "code", "")
    if code == "Invalid":
        # Wrong inputs for this model (names, dtypes, shapes): a client error, not an outage.
        return HTTPError(422, "invalid_request", f"onnx model {name!r}: {exc}")
    # Full: queue at capacity (retryable, try the next model in the chain); Backend, Cancelled: engine failure.
    return UpstreamError(f"onnx model {name!r}: {exc} ({code})", retryable=code in ("Full", "Cancelled"))


class OnnxModel(ModelBase):
    """`provider = "onnx"`: an ONNX model on the embedded engine. `config.path` should be absolute (the registry
    resolves it against the project root)."""

    def __init__(self, name: str, config: ModelConfig):
        self.name = name
        self.config = config
        self.loaded = False
        self.load_error: str | None = None
        self._handle: OnnxHandle | None = None
        self._info: dict[str, Any] | None = None

    # -- lifecycle ----------------------------------------------------------------------------------------------
    def _load_kwargs(self) -> dict[str, Any]:
        c = self.config
        return {
            "threads": 0 if c.threads == "auto" else int(c.threads),
            "max_batch": int(c.max_batch),
            "max_wait_us": round(c.max_wait_ms * 1000),
        }

    async def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Finds the library and loads the model in a thread (GIL released). Sets `loaded` or `load_error`; raises
        CoreError on failure (NotFound with F113 when ONNX Runtime is missing)."""
        loop = loop or asyncio.get_running_loop()
        try:
            if self.config.path is None:
                raise _core_error("no path configured", "Invalid")
            library = find_library(self.config.onnx_library)
            engine = await asyncio.to_thread(
                _core.OnnxEngine.load, str(Path(self.config.path)), library_path=library, **self._load_kwargs()
            )
        except CoreError as exc:
            self.load_error = f"{exc} ({getattr(exc, 'code', 'error')})"
            raise
        self._handle = OnnxHandle(engine, loop)
        self._info = engine.info()
        self.loaded = True
        self.load_error = None

    async def aclose(self) -> None:
        handle, self._handle = self._handle, None
        self.loaded = False
        if handle is not None:
            await handle.aclose()

    def info(self) -> dict[str, Any] | None:
        """`inputs` and `outputs` (lists of `{"name", "dtype", "shape"}`, -1 = dynamic) and `batchable`."""
        return dict(self._info) if self._info is not None else None

    def stats(self) -> dict[str, Any] | None:
        """`runs`, `items`, `mean_batch`, `queued`."""
        h = self._handle
        if h is None or h.closed:
            return None
        return h.engine.stats()

    def _require(self) -> OnnxHandle:
        h = self._handle
        if h is None or h.closed:
            reason = f": {self.load_error}" if self.load_error else ""
            raise UpstreamError(f"onnx model {self.name!r} is not loaded{reason}", retryable=True)
        return h

    # -- prediction ---------------------------------------------------------------------------------------------
    def _encode(self, inputs: Any) -> tuple[list[tuple[str, list[int], bytes]], int]:
        assert self._info is not None
        specs = self._info["inputs"]
        if not isinstance(inputs, Mapping):
            if len(specs) != 1:
                names = ", ".join(s["name"] for s in specs)
                raise HTTPError(422, "invalid_request",
                                f"onnx model {self.name!r} takes {len(specs)} inputs ({names}); pass a mapping")
            inputs = {specs[0]["name"]: inputs}
        unknown = set(inputs) - {s["name"] for s in specs}
        if unknown:
            raise HTTPError(422, "invalid_request",
                            f"onnx model {self.name!r}: unknown input(s): {', '.join(sorted(map(str, unknown)))}")
        out: list[tuple[str, list[int], bytes]] = []
        rows = 1
        for s in specs:
            if s["name"] not in inputs:
                raise HTTPError(422, "invalid_request", f"onnx model {self.name!r}: missing input {s['name']!r}")
            try:
                t = Tensor.of(inputs[s["name"]], dtype=s["dtype"])
            except (ValueError, TypeError) as exc:
                raise HTTPError(422, "invalid_request",
                                f"onnx model {self.name!r}: input {s['name']!r}: {exc}") from None
            out.append((t.dtype, list(t.shape), t.data))
            if t.shape:
                rows = t.shape[0]
        return out, rows

    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        if opts:
            raise TypeError(f"unknown model option(s): {', '.join(sorted(opts))}")
        handle = self._require()
        encoded, rows = self._encode(inputs)
        try:
            raw = await handle.run(encoded)
        except CoreError as exc:
            raise _upstream(exc, self.name) from None
        assert self._info is not None
        output = {
            spec["name"]: Tensor(data, tuple(shape), dtype)  # type: ignore[arg-type]
            for spec, (dtype, shape, data) in zip(self._info["outputs"], raw, strict=True)
        }
        usage = Usage(tokens_in=0, tokens_out=0, units=float(rows))  # one unit per input row (dim 0)
        return Prediction(output=output, usage=usage, model=self.name, cost_usd=cost_usd(self.config, usage))
