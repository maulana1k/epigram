"""Helpers shared by the benchmarks: temporary epigram apps, free ports, uvicorn in a subprocess, stats."""

from __future__ import annotations

import datetime as dt
import json
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import httpx

BENCH_DIR = Path(__file__).resolve().parent
RESULTS_DIR = BENCH_DIR / "results"
LIMITS = """
[limits.default]
requests_per_min = 100000000
tokens_per_min = 100000000000
budget_usd_per_day = 1000000.0
budget_usd_per_month = 1000000.0
"""
CHAT_ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="{model}", temperature=0)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""
NOTE = "preliminary, machine not idle"


def today() -> str:
    return dt.date.today().isoformat()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_app(root: Path, models_toml: str, model: str, extra_toml: str = "", client_system: bool = False) -> Path:
    """A minimal epigram project: one chat route at POST /chat that streams `model`. `client_system`: requests may carry a
    system message (refused by default)."""
    for d in ("app", "app/routes", "app/services"):
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "__init__.py").touch()
    (root / "epigram.toml").write_text(
        textwrap.dedent(models_toml) + LIMITS + f'\n[storage]\npath = "{root / "data"}"\n' + extra_toml,
        encoding="utf-8",
    )
    route = CHAT_ROUTE.format(model=model)
    if client_system:
        route = route.replace("temperature=0)", "temperature=0, unsafe_client_system=True)")
    (root / "app/routes/chat.py").write_text(textwrap.dedent(route), encoding="utf-8")
    return root


def popen(cmd: list[str], env: dict | None = None) -> subprocess.Popen:
    """Start a server process with stdout and stderr going to an unnamed temp file (a pipe would fill and block it).
    The file is readable as `proc.log` (seek(0) first) for error messages."""
    log = tempfile.TemporaryFile()  # noqa: SIM115 (lives as long as the process handle)
    proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
    proc.log = log  # type: ignore[attr-defined]
    return proc


def log_tail(proc: subprocess.Popen, n: int = 2000) -> str:
    log = getattr(proc, "log", None)
    if log is None:
        return ""
    log.seek(0)
    return log.read().decode(errors="replace")[-n:]


def spawn_server(args: list[str], port: int, ready_path: str = "/healthz", timeout: float = 120.0) -> subprocess.Popen:
    """Start `python <args>` (a script that serves on `port`) and wait until `ready_path` answers."""
    proc = popen([sys.executable, *args])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early ({proc.returncode}):\n{log_tail(proc)}")
        try:
            if httpx.get(f"http://127.0.0.1:{port}{ready_path}", timeout=1.0).status_code < 500:
                return proc
        except httpx.HTTPError:
            time.sleep(0.2)
    proc.terminate()
    raise RuntimeError(f"server on port {port} not ready after {timeout}s")


def stop(proc: subprocess.Popen, sig_wait: float = 15.0) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(sig_wait)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def pct(values: list[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return float("nan")
    k = (len(s) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def median(values: list[float]) -> float:
    return statistics.median(values)


def machine() -> dict:
    mem = None
    try:
        mem = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True)) // 2**30
    except (OSError, subprocess.CalledProcessError, ValueError):
        pass
    cpu = ""
    try:
        cpu = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    return {"platform": platform.platform(), "python": platform.python_version(), "cpu": cpu, "memory_gib": mem}


def write_json(name: str, data: dict) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / name
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path
