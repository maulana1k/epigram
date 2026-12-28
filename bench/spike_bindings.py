"""Binding spike: nanobind call overhead and GIL release.

Measures (1) mean ns per epigram._core._spike_noop() call over 1,000,000 calls and (2) wall time for four Python
threads each calling epigram._core._spike_sleep_ms(100), which should be about 100 ms if the GIL is released.
The _spike_* functions were temporary; when they are absent this script prints a note and exits 0.
"""

from __future__ import annotations

import platform
import sys
import threading
import time

import epigram._core as core

NOOP_CALLS = 1_000_000
THREADS = 4
SLEEP_MS = 100


def bench_noop(noop) -> float:
    for _ in range(10_000):  # warm up
        noop()
    start = time.perf_counter_ns()
    for _ in range(NOOP_CALLS):
        noop()
    elapsed = time.perf_counter_ns() - start
    return elapsed / NOOP_CALLS


def bench_loop_overhead() -> float:
    def empty() -> None:
        pass

    start = time.perf_counter_ns()
    for _ in range(NOOP_CALLS):
        empty()
    return (time.perf_counter_ns() - start) / NOOP_CALLS


def bench_gil_release(sleep_ms) -> float:
    threads = [threading.Thread(target=sleep_ms, args=(SLEEP_MS,)) for _ in range(THREADS)]
    start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return (time.perf_counter() - start) * 1000.0


def main() -> int:
    noop = getattr(core, "_spike_noop", None)
    sleep_ms = getattr(core, "_spike_sleep_ms", None)
    if noop is None or sleep_ms is None:
        print("spike_bindings: _spike_* functions are not in epigram._core (removed); skipping")
        return 0

    print(f"python {sys.version.split()[0]} ({platform.machine()}, {platform.system()})")
    ns_noop = bench_noop(noop)
    ns_py = bench_loop_overhead()
    print(f"noop: {ns_noop:.1f} ns per call over {NOOP_CALLS:,} calls (pure-Python empty function: {ns_py:.1f} ns)")
    runs = [bench_gil_release(sleep_ms) for _ in range(3)]
    print(f"gil: {THREADS} threads x _spike_sleep_ms({SLEEP_MS}) total ms per run: " + ", ".join(f"{r:.1f}" for r in runs))
    serial = THREADS * SLEEP_MS
    ok = max(runs) < serial * 0.5
    print("gil: released" if ok else f"gil: NOT released (expected ~{SLEEP_MS} ms, serial would be {serial} ms)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
