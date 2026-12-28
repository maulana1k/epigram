"""Python model runner.

``provider = "python"`` serves a project class named by ``entry = "app.ml.<module>:<Class>"``. The class is built with
no arguments; ``load(config: dict) -> None`` runs once per worker with the model's config (``[models.<name>]`` as a
JSON-ready dict); ``predict(batch: list[Any]) -> list[Any]`` is synchronous, runs in the worker and returns one output
per input, in order.

Workers (``pool``, ``workers``):

- ``"process"`` (default): each worker is a child Python process (``python -P -m epigram.models.pyrunner``, working
  directory = project root). It isolates the GIL and crashes: a worker that dies fails its in-flight items with a
  retryable UpstreamError (the pipeline answers 503 ``upstream_unavailable``, or moves down the fallback chain) and is
  restarted with backoff. Messages are length-prefixed pickles over the child's stdin and a private copy of its stdout;
  the child's fd 1 is pointed at stderr, so ``print`` in user code cannot corrupt the protocol. The child ignores
  SIGINT and exits when its stdin closes, so a server that goes away leaves no worker behind.
- ``"thread"``: the class runs in the server process, one instance per worker, each on its own thread.

Micro-batching in Python: a dispatcher takes the first queued item, waits up to ``max_wait_ms`` for up to
``max_batch`` items, and hands the batch to an idle worker.

Privacy: inputs and outputs are never logged, and errors carry exception type names only (an exception message from
user code may echo its input).
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import logging
import os
import pickle
import signal
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from epigram.config import ModelConfig
from epigram.errors import HTTPError, StartupError, UpstreamError
from epigram.models.base import ModelBase, cost_usd
from epigram.types import Prediction, Usage

log = logging.getLogger("epigram.models.pyrunner")


_HEADER = struct.Struct(">I")
STOP_TIMEOUT_S = 5.0  # a worker gets this long to exit after "stop" before it is terminated, then killed
BACKOFF_MIN_S = 0.1
BACKOFF_MAX_S = 5.0
HEALTHY_S = 10.0  # a worker that lived this long resets the restart backoff


class WorkerCrashed(Exception):
    """The worker process died (or its pipe closed) while a batch was in flight."""


class PredictFailed(Exception):
    """User ``predict`` raised, or returned the wrong shape; the worker itself is fine."""


class LoadFailed(Exception):
    """The worker could not import the class or ``load`` raised (``diagnostic`` set, F208)."""

    def __init__(self, message: str, diagnostic: Any = None):
        super().__init__(message)
        self.diagnostic = diagnostic


# -- child process ----------------------------------------------------------------------------------------------


def _read_frame(stream: Any) -> Any:
    head = stream.read(_HEADER.size)
    if len(head) < _HEADER.size:
        return None
    (n,) = _HEADER.unpack(head)
    data = b""
    while len(data) < n:
        chunk = stream.read(n - len(data))
        if not chunk:
            return None
        data += chunk
    return pickle.loads(data)


def _write_frame(stream: Any, msg: Any) -> None:
    data = pickle.dumps(msg, protocol=pickle.HIGHEST_PROTOCOL)
    stream.write(_HEADER.pack(len(data)) + data)
    stream.flush()


def _predict_batch(instance: Any, batch: list[Any]) -> list[Any]:
    """Runs user ``predict`` and checks it returned one output per input. Raises PredictFailed."""
    try:
        outputs = instance.predict(batch)
    except Exception as exc:  # noqa: BLE001  (user predict code)
        raise PredictFailed(f"predict raised {type(exc).__name__}") from None
    if not isinstance(outputs, list | tuple):
        raise PredictFailed(f"predict returned {type(outputs).__name__}, expected a list")
    if len(outputs) != len(batch):
        raise PredictFailed(f"predict returned {len(outputs)} outputs for {len(batch)} inputs")
    return list(outputs)


def _load_instance(root: str, entry: str, config: dict[str, Any]) -> Any:
    """Imports the class (F208 on failure) and calls ``load``. Raises LoadFailed."""
    from epigram.conventions.ml import load_entry

    try:
        cls = load_entry(Path(root), entry)
    except StartupError as exc:
        raise LoadFailed(str(exc), exc.diagnostic) from None
    try:
        instance = cls()
        instance.load(dict(config))
    except Exception as exc:  # noqa: BLE001  (user class code)
        raise LoadFailed(*_load_raised(root, entry, exc)) from None
    return instance


def _load_raised(root: str, entry: str, exc: BaseException) -> tuple[str, Any]:
    """`(message, F208 diagnostic)` for a user ``load`` (or constructor) that raised. Only the exception type is
    reported, never its message: it may carry config values or data."""
    from epigram.conventions.ml import _rel, module_file, split_entry
    from epigram.diagnostics import Diagnostic

    message = f"entry {entry!r}: load raised {type(exc).__name__}"
    file = _rel(Path(root), module_file(Path(root), split_entry(entry)[0]))
    d = Diagnostic.of("F208", message, file=file,
                      hint="fix load(config) in the model class; run it in a test to see the full error")
    return f"F208: {message}", d


def worker_main() -> None:
    """Entry point of a worker process. Protocol: parent sends ``("load", root, entry, config)``, then
    ``("predict", [pickled item, ...])`` or ``("stop",)``; the child answers ``("ready",)`` or ``("error", message,
    diagnostic_json)``, then ``("result", [pickled output, ...])`` or ``("failed", message)`` per batch."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C reaches the whole group; the parent decides shutdown
    proto_out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)  # user print() goes to stderr, never into the protocol stream
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]  # os._exit() skips flushing
    proto_in = os.fdopen(os.dup(0), "rb", buffering=0)
    msg = _read_frame(proto_in)
    if not msg or msg[0] != "load":
        os._exit(2)
    _, root, entry, config = msg
    try:
        instance = _load_instance(root, entry, config)
    except LoadFailed as exc:
        d = exc.diagnostic.to_json() if exc.diagnostic is not None else None
        _write_frame(proto_out, ("error", str(exc), d))
        os._exit(1)
    _write_frame(proto_out, ("ready",))
    while True:
        msg = _read_frame(proto_in)
        if msg is None or msg[0] == "stop":
            break
        try:
            batch = [pickle.loads(b) for b in msg[1]]
            outputs = _predict_batch(instance, batch)
            try:
                reply: Any = ("result", [pickle.dumps(o, protocol=pickle.HIGHEST_PROTOCOL) for o in outputs])
            except Exception as exc:  # noqa: BLE001  (user output pickling)
                raise PredictFailed(f"predict output cannot be returned: {type(exc).__name__}") from None
        except PredictFailed as exc:
            reply = ("failed", str(exc))
        except Exception as exc:  # noqa: BLE001  (unpickling an input)
            reply = ("failed", f"input cannot be received: {type(exc).__name__}")
        try:
            _write_frame(proto_out, reply)
        except OSError:
            break  # parent went away
    with contextlib.suppress(OSError):
        proto_out.close()
    os._exit(0)  # do not wait for threads user code may have started


# -- workers (parent side) --------------------------------------------------------------------------------------


class _ProcessWorker:
    def __init__(self, model: PythonModel):
        self.model = model
        self.proc: asyncio.subprocess.Process | None = None
        self.started_at = 0.0
        self.stopping = False

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc is not None else None

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def _env(self) -> dict[str, str]:
        import epigram

        env = dict(os.environ)
        # The worker imports the same epigram as this process, whatever the install layout.
        pkg_parent = str(Path(epigram.__file__).resolve().parent.parent)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (pkg_parent, env.get("PYTHONPATH", "")) if p)
        return env

    async def start(self) -> None:
        m = self.model
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-P", "-m", "epigram.models.pyrunner",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None,
            cwd=str(m.root), env=self._env(),
        )
        self.started_at = time.monotonic()
        try:
            await self._send(("load", str(m.root), m.entry, m.config.model_dump(mode="json")))
            reply = await self._recv()
        except WorkerCrashed:
            await self.kill()
            raise LoadFailed(f"python model {m.name!r}: worker exited during load (code {self.proc.returncode})") from None
        if reply[0] == "error":
            await self.kill()
            diag = None
            if reply[2] is not None:
                from epigram.diagnostics import Diagnostic

                diag = Diagnostic.from_json(reply[2])
            raise LoadFailed(reply[1], diag)

    async def _send(self, msg: Any) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        data = pickle.dumps(msg, protocol=pickle.HIGHEST_PROTOCOL)
        try:
            self.proc.stdin.write(_HEADER.pack(len(data)) + data)
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, RuntimeError) as exc:
            raise WorkerCrashed(type(exc).__name__) from None

    async def _recv(self) -> Any:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            (n,) = _HEADER.unpack(await self.proc.stdout.readexactly(_HEADER.size))
            return pickle.loads(await self.proc.stdout.readexactly(n))
        except (asyncio.IncompleteReadError, ConnectionResetError) as exc:
            raise WorkerCrashed(type(exc).__name__) from None

    async def run(self, items: list[Any]) -> list[Any]:
        """``items`` are pickled inputs; returns outputs. Raises WorkerCrashed or PredictFailed."""
        await self._send(("predict", items))
        reply = await self._recv()
        if reply[0] == "failed":
            raise PredictFailed(reply[1])
        return [pickle.loads(b) for b in reply[1]]

    async def wait_exit(self) -> int:
        assert self.proc is not None
        return await self.proc.wait()

    async def kill(self) -> None:
        if self.proc is None:
            return
        if self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()
        await self.proc.wait()

    async def stop(self) -> None:
        """Asks the worker to exit; terminates, then kills it when it does not within STOP_TIMEOUT_S."""
        self.stopping = True
        proc = self.proc
        if proc is None or proc.returncode is not None:
            if proc is not None:
                await proc.wait()
            return
        with contextlib.suppress(WorkerCrashed):
            await asyncio.wait_for(self._send(("stop",)), 1.0)
        with contextlib.suppress(Exception):
            assert proc.stdin is not None
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), STOP_TIMEOUT_S)
            return
        except TimeoutError:
            pass
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 2.0)
        except TimeoutError:
            await self.kill()


class _ThreadWorker:
    def __init__(self, model: PythonModel):
        self.model = model
        self.instance: Any = None
        self.executor = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix=f"epigram-py-{model.name}")
        self.started_at = 0.0
        self.stopping = False
        self._stopped = asyncio.Event()

    pid = None

    @property
    def alive(self) -> bool:
        return not self._stopped.is_set()

    async def start(self) -> None:
        m = self.model
        loop = asyncio.get_running_loop()
        try:
            self.instance = await loop.run_in_executor(
                self.executor, _load_instance, str(m.root), m.entry, m.config.model_dump(mode="json"))
        except LoadFailed:
            self.executor.shutdown(wait=False)
            raise
        self.started_at = time.monotonic()

    async def run(self, items: list[Any]) -> list[Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, _predict_batch, self.instance, items)

    async def wait_exit(self) -> int:
        await self._stopped.wait()
        return 0

    async def stop(self) -> None:
        self.stopping = True
        self._stopped.set()
        # A predict already running cannot be interrupted; its thread finishes on its own.
        self.executor.shutdown(wait=False, cancel_futures=True)


# -- model ------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Item:
    payload: Any  # pickled bytes (process pool) or the input object (thread pool)
    future: asyncio.Future[Any]


@dataclass(slots=True)
class _Stats:
    runs: int = 0
    items: int = 0
    restarts: int = 0
    crashes: int = 0
    started: float = field(default_factory=time.monotonic)


class PythonModel(ModelBase):
    """``provider = "python"``: a project class run in worker processes or threads, with micro-batching."""

    def __init__(self, name: str, config: ModelConfig, root: Path | str):
        if not config.entry:
            raise StartupError(f"models.{name}: provider \"python\" needs entry")
        self.name = name
        self.config = config
        self.root = Path(root).resolve()
        self.entry: str = config.entry
        self.loaded = False
        self.load_error: str | None = None
        self.load_diagnostic: Any = None
        self._queue: collections.deque[_Item] = collections.deque()
        self._wake: asyncio.Event | None = None
        self._idle: asyncio.Queue[Any] | None = None
        self._workers: list[Any] = []
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closing = False
        self._stats = _Stats()

    # -- lifecycle ----------------------------------------------------------------------------------------------
    def _new_worker(self) -> Any:
        return _ProcessWorker(self) if self.config.pool == "process" else _ThreadWorker(self)

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Starts every worker (import plus ``load``) in parallel. Sets ``loaded``, or ``load_error`` and raises
        StartupError (with ``diagnostic`` F208 when the entry cannot be imported, lacks ``load``/``predict``, or
        ``load`` raised)."""
        self._closing = False
        self._wake = asyncio.Event()
        self._idle = asyncio.Queue()
        workers = [self._new_worker() for _ in range(self.config.workers)]
        results = await asyncio.gather(*(w.start() for w in workers), return_exceptions=True)
        failure = next((r for r in results if isinstance(r, BaseException)), None)
        if failure is not None:
            for w, r in zip(workers, results, strict=True):
                if not isinstance(r, BaseException):
                    await w.stop()
            if not isinstance(failure, LoadFailed):
                self.load_error = f"python model {self.name!r}: worker start failed: {type(failure).__name__}"
                raise StartupError(self.load_error) from failure
            self.load_error = str(failure)
            self.load_diagnostic = failure.diagnostic
            raise StartupError(self.load_error, diagnostic=failure.diagnostic)
        for slot, w in enumerate(workers):
            self._workers.append(w)
            self._idle.put_nowait(w)
            self._spawn(self._supervise(slot, w))
        self._spawn(self._dispatch())
        self.loaded = True
        self.load_error = None
        self.load_diagnostic = None

    async def _supervise(self, slot: int, worker: Any) -> None:
        """Restarts the worker in ``slot`` whenever it exits, with exponential backoff."""
        backoff = BACKOFF_MIN_S
        while True:
            code = await worker.wait_exit()
            if self._closing or worker.stopping:
                return
            self._stats.crashes += 1
            log.warning("python model %s: worker %s exited with code %s; restarting", self.name, worker.pid, code)
            if time.monotonic() - worker.started_at >= HEALTHY_S:
                backoff = BACKOFF_MIN_S
            while True:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_S)
                if self._closing:
                    return
                worker = self._new_worker()
                try:
                    await worker.start()
                except LoadFailed as exc:
                    log.error("python model %s: worker restart failed: %s", self.name, exc)
                    continue
                except Exception as exc:  # noqa: BLE001  (restart must keep trying)
                    log.error("python model %s: worker restart failed: %s", self.name, type(exc).__name__)
                    with contextlib.suppress(Exception):
                        await worker.kill()
                    continue
                break
            if self._closing:
                await worker.stop()
                return
            self._workers[slot] = worker
            self._stats.restarts += 1
            assert self._idle is not None
            self._idle.put_nowait(worker)

    async def _dispatch(self) -> None:
        assert self._idle is not None and self._wake is not None
        loop = asyncio.get_running_loop()
        max_batch = int(self.config.max_batch)
        max_wait = float(self.config.max_wait_ms) / 1000.0
        while True:
            worker = await self._idle.get()
            if not worker.alive:
                continue  # died while idle; its supervisor puts a replacement on the idle queue
            while not self._queue:
                self._wake.clear()
                await self._wake.wait()
            deadline = loop.time() + max_wait
            while len(self._queue) < max_batch:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), remaining)
                except TimeoutError:
                    break
            batch: list[_Item] = []
            while self._queue and len(batch) < max_batch:
                item = self._queue.popleft()
                if not item.future.done():  # skip callers that gave up
                    batch.append(item)
            if not batch:
                self._idle.put_nowait(worker)
                continue
            if not worker.alive:  # died while this loop waited for items: the batch waits for a live worker
                self._queue.extendleft(reversed(batch))
                continue
            self._spawn(self._run_batch(worker, batch))

    async def _run_batch(self, worker: Any, batch: list[_Item]) -> None:
        assert self._idle is not None
        try:
            outputs = await worker.run([i.payload for i in batch])
        except asyncio.CancelledError:  # aclose() cancelled a batch still running (a thread that cannot stop)
            err = UpstreamError(f"python model {self.name!r} is shutting down", retryable=True)
            for i in batch:
                if not i.future.done():
                    i.future.set_exception(err)
            raise
        except WorkerCrashed:
            if self._closing or worker.stopping:
                exc: Exception = UpstreamError(f"python model {self.name!r} is shutting down", retryable=True)
            else:
                exc = UpstreamError(f"python model {self.name!r}: worker crashed", retryable=True)
                if hasattr(worker, "kill"):
                    await worker.kill()  # the supervisor sees the exit and restarts the slot
            for i in batch:
                if not i.future.done():
                    i.future.set_exception(exc)
            return
        except PredictFailed as e:
            for i in batch:
                if not i.future.done():
                    i.future.set_exception(UpstreamError(f"python model {self.name!r}: {e}", retryable=False))
        except Exception as e:  # noqa: BLE001  # pragma: no cover  (defensive: a protocol or executor failure)
            for i in batch:
                if not i.future.done():
                    i.future.set_exception(
                        UpstreamError(f"python model {self.name!r}: {type(e).__name__}", retryable=True))
        else:
            self._stats.runs += 1
            self._stats.items += len(batch)
            for i, out in zip(batch, outputs, strict=True):
                if not i.future.done():
                    i.future.set_result(out)
        if worker.alive and not self._closing:
            self._idle.put_nowait(worker)

    async def aclose(self) -> None:
        """Fails queued items (retryable), stops every worker and waits for the processes to exit."""
        if self._closing and not self._workers:
            return
        self._closing = True
        self.loaded = False
        err = UpstreamError(f"python model {self.name!r} is shutting down", retryable=True)
        while self._queue:
            item = self._queue.popleft()
            if not item.future.done():
                item.future.set_exception(err)
        workers, self._workers = self._workers, []
        await asyncio.gather(*(w.stop() for w in workers), return_exceptions=True)
        tasks = [t for t in self._tasks if not t.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- introspection ------------------------------------------------------------------------------------------
    def info(self) -> dict[str, Any] | None:
        """``entry``, ``pool``, ``workers``, ``max_batch``, ``max_wait_ms``."""
        c = self.config
        return {"entry": self.entry, "pool": c.pool, "workers": c.workers, "max_batch": c.max_batch,
                "max_wait_ms": c.max_wait_ms}

    def stats(self) -> dict[str, Any] | None:
        """``runs``, ``items``, ``mean_batch``, ``queued``, ``alive`` (workers), ``restarts``, ``crashes``."""
        if not self.loaded:
            return None
        s = self._stats
        return {"runs": s.runs, "items": s.items, "mean_batch": (s.items / s.runs) if s.runs else 0.0,
                "queued": len(self._queue), "alive": sum(1 for w in self._workers if w.alive),
                "restarts": s.restarts, "crashes": s.crashes}

    def worker_pids(self) -> list[int]:
        """Process ids of the live workers (``pool = "process"``); empty for threads."""
        return [w.pid for w in self._workers if w.alive and w.pid is not None]

    # -- prediction ---------------------------------------------------------------------------------------------
    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        """One item: ``inputs`` goes to ``predict`` inside a batch; the matching output is ``Prediction.output``."""
        if opts:
            raise TypeError(f"unknown model option(s): {', '.join(sorted(opts))}")
        if not self.loaded or self._closing or self._wake is None:
            reason = f": {self.load_error}" if self.load_error else ""
            raise UpstreamError(f"python model {self.name!r} is not loaded{reason}", retryable=True)
        payload = inputs
        if self.config.pool == "process":
            try:
                payload = pickle.dumps(inputs, protocol=pickle.HIGHEST_PROTOCOL)
            except Exception as exc:  # noqa: BLE001  (pickle raises many types)
                raise HTTPError(422, "invalid_request",
                                f"python model {self.name!r}: input cannot be sent to the worker: {type(exc).__name__}") from None
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._queue.append(_Item(payload, fut))
        self._wake.set()
        output = await fut
        usage = Usage(tokens_in=0, tokens_out=0, units=1.0)  # one item is one unit
        return Prediction(output=output, usage=usage, model=self.name, cost_usd=cost_usd(self.config, usage, calls=1))


if __name__ == "__main__":
    worker_main()
