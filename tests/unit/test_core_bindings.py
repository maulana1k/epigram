"""Bindings for the epigram-core utilities."""

from __future__ import annotations

import sys
import threading
import time

import pytest
from epigram import _core
from epigram.errors import CoreError, EpigramError

SEC = 1_000_000_000


def test_ratelimit_binding():
    rl = _core.RateLimiter(shards=8)
    allowed, retry_after_ns, remaining = rl.take("user:1", 10.0, 2.0, 10.0, 0)
    assert (allowed, retry_after_ns, remaining) == (True, 0, 0.0)
    allowed, retry_after_ns, remaining = rl.take("user:1", 10.0, 2.0, 3.0, 0)
    assert allowed is False
    assert retry_after_ns == 1_500_000_000
    assert remaining == 0.0
    # Different keys are different buckets.
    assert rl.take("user:2", 10.0, 2.0, 10.0, 0)[0] is True
    rl.adjust("user:1", 10.0, 2.0, 4.0, 0)
    assert rl.take("user:1", 10.0, 2.0, 4.0, 0)[0] is True
    rl.adjust("user:1", 10.0, 2.0, -6.0, 0)
    assert rl.take("user:1", 10.0, 2.0, 0.0, 0)[2] == -6.0
    assert rl.sweep(100 * SEC, SEC) == 2
    assert _core.RateLimiter().take("k", 1.0, 0.0, 1.0, 0)[0] is True


def test_estimate_tokens_binding():
    assert _core.estimate_tokens("", 4.0) == 0
    assert _core.estimate_tokens("hi", 4.0) == 1
    assert _core.estimate_tokens("hello world", 4.0) == 3
    assert _core.estimate_tokens("héllo 你好", 2.0) == 4


def test_evlog_binding_roundtrip(tmp_path):
    log_dir = tmp_path / "log"
    log = _core.EventLog.open(str(log_dir), 256)
    for i in range(50):
        log.append(1, f'{{"i": {i}}}')
    log.append(3, "{}")
    log.flush()
    segments = sorted(p.name for p in log_dir.iterdir())
    assert len(segments) > 1 and segments[0] == "0000000001.evlog"

    records = list(_core.EventLogReader.open(str(log_dir)))
    assert len(records) == 51
    assert [r[1] for r in records[:50]] == [f'{{"i": {i}}}' for i in range(50)]
    assert records[-1][:2] == (3, "{}")
    type_, json, segment, offset = records[0]
    assert (type_, json, segment, offset) == (1, '{"i": 0}', 1, 0)

    later = list(_core.EventLogReader.open(str(log_dir), from_segment=2))
    assert later == [r for r in records if r[2] >= 2]

    log.delete_segments_before(0)  # nothing is older than the epoch
    assert sorted(p.name for p in log_dir.iterdir()) == segments

    # Concurrent appends from Python threads (test_evlog_flush_releases_gil checks the GIL claim).
    def worker(n: int) -> None:
        for i in range(500):
            log.append(2, f'{{"t": {n}, "i": {i}}}')
        log.flush()

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    log.flush()
    assert len(list(_core.EventLogReader.open(str(log_dir)))) == 51 + 2000


def test_core_error_raised_with_code(tmp_path):
    with pytest.raises(CoreError) as excinfo:
        _core.EventLogReader.open(str(tmp_path / "missing"))
    assert excinfo.value.code == "NotFound"
    assert isinstance(excinfo.value, EpigramError)
    assert "missing" in str(excinfo.value)

    with pytest.raises(CoreError) as excinfo:
        _core.EventLog.open("", 1024)
    assert excinfo.value.code == "Invalid"

    # Mid-file corruption surfaces from the iterator as CoreError("Corrupt").
    log_dir = tmp_path / "log"
    log = _core.EventLog.open(str(log_dir), 1 << 20)
    for i in range(3):
        log.append(1, f'{{"i": {i}}}')
    log.flush()
    del log
    seg = log_dir / "0000000001.evlog"
    data = bytearray(seg.read_bytes())
    data[9] ^= 0xFF  # first JSON byte of record 0
    seg.write_bytes(bytes(data))
    reader = _core.EventLogReader.open(str(log_dir))
    with pytest.raises(CoreError) as excinfo:
        next(iter(reader))
    assert excinfo.value.code == "Corrupt"
    assert [r[1] for r in reader] == ['{"i": 1}', '{"i": 2}']


def test_ratelimit_binding_rejects_invalid_values():
    rl = _core.RateLimiter()
    nan, inf = float("nan"), float("inf")
    for capacity, refill, cost in [(10.0, 1.0, -1.0), (10.0, 1.0, nan), (10.0, 1.0, inf), (-1.0, 1.0, 1.0),
                                   (inf, 1.0, 1.0), (10.0, nan, 1.0), (10.0, -2.0, 1.0)]:
        with pytest.raises(CoreError) as excinfo:
            rl.take("k", capacity, refill, cost, 0)
        assert excinfo.value.code == "Invalid"
    with pytest.raises(CoreError) as excinfo:
        rl.adjust("k", 10.0, 1.0, nan, 0)
    assert excinfo.value.code == "Invalid"
    with pytest.raises(CoreError):
        rl.adjust("k", 10.0, inf, 1.0, 0)
    rl.adjust("k", 10.0, 1.0, -3.0, 0)  # a charge is fine
    assert rl.take("k", 10.0, 1.0, 0.0, 0)[2] == 7.0
    _, retry_after_ns, _ = rl.take("never", 5.0, 0.0, 6.0, 0)
    assert retry_after_ns == 2**63 - 1


def test_estimate_tokens_binding_saturates():
    assert _core.estimate_tokens("abc", 1e-300) == 2**63 - 1


def test_evlog_flush_releases_gil(tmp_path):
    """Another Python thread runs while flush() is in progress.

    The switch interval is raised so the interpreter never forces a GIL handover during the test: the
    spinner can only run while the main thread is inside a call that releases the GIL. The main thread
    reads the counter right before and right after flush(), so any progress between the reads happened
    during flush itself.
    """
    log = _core.EventLog.open(str(tmp_path / "log"), 1 << 30)
    counter = [0]
    stop = threading.Event()

    def spin() -> None:
        while not stop.is_set():
            counter[0] += 1
            time.sleep(0)  # releases the GIL, so the main thread gets it back at once

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1.0)
    spinner = threading.Thread(target=spin)
    spinner.start()
    during_flush = 0
    try:
        for i in range(50):
            for j in range(200):
                log.append(1, f'{{"i": {i}, "j": {j}, "pad": "{"x" * 200}"}}')
            before = counter[0]
            log.flush()
            during_flush += counter[0] - before
    finally:
        stop.set()
        spinner.join()
        sys.setswitchinterval(old_interval)
    assert during_flush > 0
