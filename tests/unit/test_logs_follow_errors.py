"""A reader error that repeats (log directory removed under `epigram logs tail --follow`) must not spin the CPU."""

from __future__ import annotations

from epigram.cli.cmd_logs import _records
from epigram.errors import CoreError


class Broken:
    def __init__(self) -> None:
        self.calls = 0

    def __iter__(self):
        self.calls += 1
        assert self.calls < 5, "retried a persistent error without waiting"
        exc = CoreError("evlog dir not found")
        exc.code = "NotFound"
        raise exc


def test_persistent_error_ends_the_drain_and_warns_once(capsys):
    reader, warned = Broken(), set()
    assert list(_records(reader, warned)) == []
    assert list(_records(reader, warned)) == []
    assert reader.calls == 2
    assert capsys.readouterr().err.count("warning: event log") == 1
