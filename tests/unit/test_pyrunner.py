"""Python model runner and app/ml discovery. Process-pool tests start real worker processes; the crash
tests kill a real worker with SIGKILL. Fixture classes: tests/fixtures/ml/app/ml/scorer.py."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from epigram.config import ModelConfig
from epigram.conventions import ml
from epigram.errors import HTTPError, StartupError, UpstreamError
from epigram.models.pyrunner import Prediction, PythonModel

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "ml"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    dst = tmp_path / "proj"
    shutil.copytree(FIXTURE, dst)
    return dst


@pytest.fixture
def clean_imports(root: Path):
    """Thread-pool and load_entry tests import `app.ml.*` into this process: undo it so later tests see no `app`."""
    def ours(n: str) -> bool:
        return n == "app" or n.startswith("app.")

    before = list(sys.path)
    saved = {n: m for n, m in sys.modules.items() if ours(n)}  # an earlier test's project
    for n in saved:
        del sys.modules[n]
    sys.path[:] = [p for p in sys.path if not (Path(p) / "app").is_dir()]
    yield
    for n in [n for n in sys.modules if ours(n)]:
        del sys.modules[n]
    sys.modules.update(saved)
    sys.path[:] = before


def cfg(entry: str = "app.ml.scorer:Scorer", **kw: Any) -> ModelConfig:
    kw.setdefault("price_per_call", 0.001)
    return ModelConfig(provider="python", entry=entry, **kw)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:  # a zombie still answers kill(0): reap check via waitpid is not ours to do, so look at the state
        out = os.popen(f"ps -o stat= -p {pid}").read().strip()
    except OSError:
        return False
    return out == "" or out.startswith("Z")


async def wait_for(cond: Any, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


# -- process pool -------------------------------------------------------------------------------------------------


def test_process_predict_returns_prediction(root: Path) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg(), root)
        await m.start()
        try:
            p = await m.predict(21)
            assert isinstance(p, Prediction)
            assert p.output["y"] == 42 and p.output["entry"] == "app.ml.scorer:Scorer"  # load() got the config
            assert p.output["pid"] != os.getpid() and p.output["pid"] in m.worker_pids()
            assert p.model == "churn" and p.cost_usd == pytest.approx(0.001)
            assert p.usage.tokens_in == 0 and getattr(p.usage, "units", 1.0) == 1.0
            assert m.info()["pool"] == "process" and m.stats()["alive"] == 1
        finally:
            await m.aclose()

    run(main())


def test_micro_batching(root: Path) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg(max_batch=3, max_wait_ms=200.0), root)
        await m.start()
        try:
            outs = await asyncio.gather(*(m.predict(i) for i in range(7)))
            assert [o.output["y"] for o in outs] == [i * 2 for i in range(7)]  # order kept per caller
            sizes = [o.output["batch"] for o in outs]
            assert max(sizes) == 3 and all(s <= 3 for s in sizes)
            st = m.stats()
            assert st["items"] == 7 and st["runs"] == 3 and st["mean_batch"] > 2
        finally:
            await m.aclose()

    run(main())


def test_python_runner_crash_restarts(root: Path) -> None:
    """A worker killed with SIGKILL mid-predict fails its in-flight items (retryable, so 503 upstream_unavailable or
    the next model in the chain) and is restarted; the model serves again."""

    async def main() -> None:
        m = PythonModel("churn", cfg(max_wait_ms=50.0), root)
        await m.start()
        try:
            (pid,) = m.worker_pids()
            inflight = [asyncio.ensure_future(m.predict({"sleep": 5})), asyncio.ensure_future(m.predict(1))]
            await asyncio.sleep(0.5)  # both are in the worker's batch now
            os.kill(pid, signal.SIGKILL)
            for fut in inflight:
                with pytest.raises(UpstreamError) as info:
                    await asyncio.wait_for(fut, 5)
                assert info.value.retryable and "worker crashed" in str(info.value)
            await wait_for(lambda: m.stats()["restarts"] == 1 and len(m.worker_pids()) == 1)
            (new_pid,) = m.worker_pids()
            assert new_pid != pid and gone(pid)
            p = await m.predict(5)
            assert p.output["y"] == 10 and p.output["pid"] == new_pid
            assert m.stats()["crashes"] == 1
        finally:
            await m.aclose()

    run(main())


def test_worker_exit_in_predict_fails_batch_and_restarts(root: Path) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg(), root)
        await m.start()
        try:
            with pytest.raises(UpstreamError) as info:
                await m.predict("exit")
            assert info.value.retryable
            await wait_for(lambda: m.stats()["restarts"] == 1)
            assert (await m.predict(2)).output["y"] == 4
        finally:
            await m.aclose()

    run(main())


def test_predict_exception_is_not_a_crash_and_hides_message(root: Path) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg(), root)
        await m.start()
        try:
            (pid,) = m.worker_pids()
            with pytest.raises(UpstreamError) as info:
                await m.predict("raise")
            assert not info.value.retryable and "ValueError" in str(info.value)
            assert "input text" not in str(info.value)  # user exception messages may echo inputs: never surfaced
            assert m.worker_pids() == [pid] and (await m.predict(3)).output["y"] == 6
        finally:
            await m.aclose()

    run(main())


def test_wrong_output_length(root: Path) -> None:
    async def main() -> None:
        m = PythonModel("short", cfg("app.ml.scorer:Short"), root)
        await m.start()
        try:
            with pytest.raises(UpstreamError, match="0 outputs for 1 inputs"):
                await m.predict(1)
        finally:
            await m.aclose()

    run(main())


def test_unpicklable_input_is_422(root: Path) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg(), root)
        await m.start()
        try:
            with pytest.raises(HTTPError) as info:
                await m.predict(threading.Lock())
            assert info.value.status == 422
        finally:
            await m.aclose()

    run(main())


def test_aclose_leaves_no_orphans_and_fails_queued(root: Path) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg(workers=2, max_batch=1), root)
        await m.start()
        pids = m.worker_pids()
        assert len(pids) == 2
        busy = [asyncio.ensure_future(m.predict({"sleep": 0.3})) for _ in range(4)]
        await asyncio.sleep(0.1)
        await m.aclose()
        results = await asyncio.gather(*busy, return_exceptions=True)
        assert all(isinstance(r, Prediction) or (isinstance(r, UpstreamError) and r.retryable) for r in results)
        assert any(isinstance(r, UpstreamError) for r in results)  # the queued ones
        assert all(gone(pid) for pid in pids)
        assert m.stats() is None
        with pytest.raises(UpstreamError, match="not loaded"):
            await m.predict(1)

    run(main())


def test_workers_exit_when_parent_pipe_closes(root: Path) -> None:
    """A server that dies without aclose() leaves no worker: the worker exits on EOF of its stdin."""

    async def main() -> None:
        m = PythonModel("churn", cfg(), root)
        await m.start()
        (w,) = m._workers
        pid = w.pid
        w.proc.stdin.close()  # what the OS does when the parent process dies
        assert await asyncio.wait_for(w.proc.wait(), 5) == 0
        assert gone(pid)
        await m.aclose()

    run(main())


@pytest.mark.parametrize(("entry", "needle"), [
    ("app.ml.missing:Scorer", "cannot be imported"),
    ("app.ml.broken:Broken", "cannot be imported: ModuleNotFoundError"),
    ("app.ml.scorer:Nope", "Nope is not defined"),
    ("app.ml.scorer:NoPredict", "lacks predict"),
])
def test_f208_at_start(root: Path, entry: str, needle: str) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg(entry), root)
        with pytest.raises(StartupError) as info:
            await m.start()
        assert info.value.diagnostic is not None and info.value.diagnostic.code == "F208"
        assert needle in info.value.diagnostic.message
        assert m.load_error and not m.loaded and m.worker_pids() == []
        await m.aclose()

    run(main())


def test_load_raising_fails_start(root: Path) -> None:
    async def main() -> None:
        m = PythonModel("bad", cfg("app.ml.scorer:BadLoad"), root)
        with pytest.raises(StartupError, match="load raised RuntimeError"):
            await m.start()
        assert "synthetic load failure" not in (m.load_error or "")
        await m.aclose()

    run(main())


@pytest.mark.parametrize("pool", ["thread", "process"])
def test_load_raising_carries_f208(root: Path, pool: str, clean_imports: None) -> None:
    """A user load() that raises is F208 (type only, never the exception message), in both pools."""

    async def main() -> None:
        m = PythonModel("bad", cfg("app.ml.scorer:BadLoad", pool=pool), root)
        with pytest.raises(StartupError) as info:
            await m.start()
        d = info.value.diagnostic
        assert d is not None and d.code == "F208"
        assert d.message == "entry 'app.ml.scorer:BadLoad': load raised RuntimeError"
        assert d.file == "app/ml/scorer.py"
        assert m.load_diagnostic is not None and m.load_diagnostic.code == "F208"
        assert str(info.value).startswith("F208: ")
        for text in (str(info.value), d.message, d.hint or "", m.load_error or ""):
            assert "synthetic load failure" not in text
        await m.aclose()

    run(main())


def test_entry_required(root: Path) -> None:
    with pytest.raises(StartupError):
        PythonModel("x", ModelConfig(provider="python", price_per_call=0), root)


# -- thread pool --------------------------------------------------------------------------------------------------


def test_thread_pool(root: Path, clean_imports: None) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg(pool="thread", workers=2, max_wait_ms=100.0), root)
        await m.start()
        try:
            outs = await asyncio.gather(*(m.predict(i) for i in range(4)))
            assert [o.output["y"] for o in outs] == [0, 2, 4, 6]
            assert all(o.output["pid"] == os.getpid() for o in outs)
            assert m.worker_pids() == []
            with pytest.raises(UpstreamError) as info:
                await m.predict("raise")
            assert not info.value.retryable
        finally:
            await m.aclose()

    run(main())


def test_thread_pool_f208(root: Path, clean_imports: None) -> None:
    async def main() -> None:
        m = PythonModel("churn", cfg("app.ml.scorer:NoPredict", pool="thread"), root)
        with pytest.raises(StartupError) as info:
            await m.start()
        assert info.value.diagnostic.code == "F208"

    run(main())


# -- conventions/ml.py --------------------------------------------------------------------------------------------


def test_discover_lists_ml_classes(root: Path) -> None:
    entries = ml.discover(root)
    assert [e.entry for e in entries] == [
        "app.ml.broken:Broken", "app.ml.scorer:Scorer", "app.ml.scorer:Short", "app.ml.scorer:BadLoad",
    ]
    assert entries[1].file == "app/ml/scorer.py" and entries[1].line > 1
    assert ml.discover(root / "nowhere") == []


def test_check_entries_static(root: Path) -> None:
    (root / "app/ml/syntax.py").write_text("class A(:\n", encoding="utf-8")
    (root / "app/ml/reexport.py").write_text("from app.ml.scorer import Scorer as Model\n", encoding="utf-8")
    (root / "app/ml/child.py").write_text("from app.ml.scorer import Scorer\n\n\nclass Child(Scorer):\n    pass\n",
                                          encoding="utf-8")
    models = {
        "ok": cfg(), "reexport": cfg("app.ml.reexport:Model"), "child": cfg("app.ml.child:Child"),
        "missing": cfg("app.ml.missing:X"), "syntax": cfg("app.ml.syntax:A"), "nocls": cfg("app.ml.scorer:Nope"),
        "nopredict": cfg("app.ml.scorer:NoPredict"), "pkg": cfg("some_installed.pkg:Model"),
        "llm": ModelConfig(provider="mock", price_in_per_mtok=1, price_out_per_mtok=1),
        "raw": {"provider": "python", "entry": "app.ml.missing:Y"},
    }
    ds = ml.check_entries(root, models)
    assert all(d.code == "F208" and d.severity == "error" for d in ds)
    msgs = sorted(d.message for d in ds)
    assert len(ds) == 5, msgs
    assert any("app.ml.missing:X" in m and "cannot be imported" in m for m in msgs)
    assert any("app.ml.missing:Y" in m for m in msgs)
    assert any("SyntaxError" in m for m in msgs)
    assert any("Nope is not defined" in m for m in msgs)
    assert any("NoPredict lacks predict" in m for m in msgs)
    syntax = next(d for d in ds if "SyntaxError" in d.message)
    assert syntax.file == "app/ml/syntax.py" and syntax.line == 1


def test_load_entry(root: Path, clean_imports: None) -> None:
    cls = ml.load_entry(root, "app.ml.scorer:Scorer")
    assert cls.__name__ == "Scorer"
    assert sys.path[-1] == str(root.resolve())  # appended, never first
    with pytest.raises(StartupError) as info:
        ml.load_entry(root, "not an entry")
    assert info.value.diagnostic.code == "F208"


def test_split_entry() -> None:
    assert ml.split_entry("app.ml.churn:ChurnModel") == ("app.ml.churn", "ChurnModel")
    for bad in ("app.ml.churn", ":X", "app.ml.churn:", "app..x:Y", "app.ml:1X"):
        with pytest.raises(ValueError):
            ml.split_entry(bad)


def test_worker_never_logs_inputs(root: Path, capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> None:
    secret_like = "synthetic-input-7c1f"

    async def main() -> None:
        m = PythonModel("churn", cfg(), root)
        await m.start()
        try:
            await m.predict(secret_like)
            with pytest.raises(UpstreamError):
                await m.predict("exit")
            await wait_for(lambda: m.stats()["restarts"] == 1)
        finally:
            await m.aclose()

    with caplog.at_level("DEBUG"):
        run(main())
    out, err = capfd.readouterr()
    assert secret_like not in out + err + caplog.text
    assert "scoring a batch" in err  # user print() reached stderr, and the protocol survived it

