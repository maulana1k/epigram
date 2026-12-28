"""The dev recorder on its own: its file, its queue, and what it does to text, logging and errors."""

from __future__ import annotations

import json
import logging
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from epigram.config import ModelConfig, load_config
from epigram.models.toolcalls import ToolCall, ToolDelta
from epigram.observe import dev_recorder
from epigram.observe.dev_recorder import DevRecorder, _Call, _Text
from epigram.storage import dev_sqlite
from epigram.storage.dev_sqlite import DevFile, Entry, Link
from epigram.types import Message


@pytest.fixture
def make(tmp_path):
    made = []

    def build(mode="full", start=True):
        (tmp_path / "epigram.toml").write_text(f'edition = "2026"\n[storage]\nlog_prompts = "{mode}"\n')
        recorder = DevRecorder(load_config(tmp_path, "dev", env={}), tmp_path)
        if start:
            recorder._start()
            made.append(recorder)
        return recorder

    yield build
    for r in made:
        r.close()


def entry(n=0, ts=None, size=10, kind="log", fingerprint=None):
    return Entry(kind, time.time() * 1000 if ts is None else ts, f"r{n}", None, None, "/x", "shop", 30, fingerprint,
                 json.dumps({"message": "x" * size, "n": n}))


@pytest.fixture
def path(tmp_path):
    return tmp_path / "data" / "dev-recorder.db"


def opened(path, mode="full", **kw):
    f = DevFile(path, mode, **kw)
    f.open()
    return f


# -- the file ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("damage", ["garbage", "torn", "version"])
def test_a_file_that_cannot_be_used_is_started_again(path, damage):
    f = opened(path)
    for n in range(50):
        f.write([entry(n, size=2000)], [])
    f.close()
    if damage == "version":
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA user_version = 99")
        conn.close()
    else:
        path.write_bytes(b"not a database" * 1000 if damage == "garbage" else path.read_bytes()[:50] + b"\xff" * 5000)
    f = opened(path)
    assert dev_sqlite.find(path, "log") == []
    f.write([entry(1)], [])
    assert len(dev_sqlite.find(path, "log")) == 1
    assert path.stat().st_mode & 0o777 == 0o600
    f.close()


def test_a_file_deleted_while_the_server_runs_is_made_again(path):
    f = opened(path)
    f.write([entry(1)], [])
    dev_sqlite.delete_file(path)
    assert dev_sqlite.find(path, "log") == []
    f.write([entry(2)], [])
    assert [e["n"] for e in dev_sqlite.find(path, "log")] == [2]
    f.close()


@pytest.mark.parametrize(("before", "after", "kept"), [("full", "redacted", 0), ("redacted", "off", 0), ("off", "full", 1)])
def test_a_stricter_log_prompts_does_not_keep_old_text(path, before, after, kept):
    f = opened(path, before)
    f.write([entry(1)], [])
    f.close()
    f = opened(path, after)
    assert len(dev_sqlite.find(path, "log")) == kept
    f.close()


def test_the_file_stays_below_its_size_and_drops_the_oldest(path):
    f = opened(path, max_bytes=1 << 20)
    for n in range(100):
        f.write([entry(n * 10 + i, size=5000) for i in range(10)], [Link(f"job{n}", "job", "x", f"r{n * 10}", time.time() * 1000)])
        assert f._size(f._conn) <= 1 << 20
    kept = [e["n"] for e in dev_sqlite.find(path, "log", limit=1000)]
    assert kept[0] == 999 and kept[-1] > 500
    assert dev_sqlite.disk_bytes(path) < 6 << 20
    f.close()


def test_old_entries_go_when_the_file_is_opened(path):
    f = opened(path)
    old = (time.time() - 8 * 86400) * 1000
    f.write([entry(1, ts=old, kind="error", fingerprint="f"), entry(2)], [])
    f.close()
    f = opened(path)
    assert dev_sqlite.counts(path) == {"log": 1} and dev_sqlite.error_groups(path) == []
    f.close()


def test_a_repeated_error_keeps_its_last_occurrences_and_counts_all(path):
    f = opened(path)
    for n in range(120):
        f.write([entry(n, kind="error", fingerprint="same")], [])
    [group] = dev_sqlite.error_groups(path)
    assert (group["count"], group["n"]) == (120, 119)
    assert len(dev_sqlite.error(path, "same")["occurrences"]) == dev_sqlite.SAME_ERROR
    f.close()


def test_reading_filters_and_pages(path):
    f = opened(path)
    f.write([entry(n) for n in range(5)], [])
    assert [e["n"] for e in dev_sqlite.find(path, "log", limit=2)] == [4, 3]
    assert [e["n"] for e in dev_sqlite.find(path, "log", before=3)] == [1, 0]
    assert [e["n"] for e in dev_sqlite.find(path, "log", after=3)] == [4, 3]
    assert [e["n"] for e in dev_sqlite.find(path, "log", request_id="r2", level=30)] == [2]
    assert dev_sqlite.find(path, "log", level=40) == [] and dev_sqlite.find(path, "log", text='"') == []
    f.close()


# -- the queue -----------------------------------------------------------------------------------------------------


def test_a_full_queue_drops_and_counts(make, monkeypatch):
    monkeypatch.setattr(dev_recorder, "QUEUE_ENTRIES", 10)
    r = make(start=False)  # nobody writes
    r._idle = False
    t0 = time.perf_counter()
    for n in range(1000):
        r._logged(logging.LogRecord("shop", 30, __file__, 1, "line %d", (n,), None))
    assert time.perf_counter() - t0 < 1.0
    assert len(r._queue) == 10 and r.dropped == 990
    monkeypatch.setattr(dev_recorder, "QUEUE_ENTRIES", 5000)
    monkeypatch.setattr(dev_recorder, "QUEUE_CHARS", r._chars + 5)
    r._logged(logging.LogRecord("shop", 30, __file__, 1, "x" * 100, (), None))
    assert len(r._queue) == 10 and r.dropped == 991


def test_one_request_cannot_fill_the_recorder(make):
    r = make()
    scope = r.open("r1", "/x")
    logger = logging.getLogger("shop")
    for n in range(dev_recorder.SCOPE_ENTRIES + 50):
        logger.warning("%d", n)
    scope.error(ValueError("the reason"), "here")
    assert r.status()["entries"] == {}  # nothing of a request that has not ended
    scope.close(False)
    scope.leave()
    assert r.status()["entries"] == {"log": dev_recorder.SCOPE_ENTRIES, "error": 1} and r.dropped == 50


def test_damage_while_running_costs_the_entries_and_not_the_recorder(make):
    r = make()
    r.error(ValueError("one"), "x")
    assert len(r.list_errors()) == 1
    real, calls = r.file.write, []

    def broken(entries, links):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        real(entries, links)

    r.file.write = broken
    r.error(ValueError("two"), "x")
    assert [e["message"] for e in r.list_errors()] == ["two"] and r.stopped is None


def test_clear_and_status(make):
    r = make("redacted")
    r.error(ValueError("one"), "x")
    s = r.status()
    assert s["entries"] == {"error": 1} and s["recording"] and s["log_prompts"] == "redacted" and s["size_bytes"] > 0
    r.clear()
    assert r.status()["entries"] == {} and r.list_errors() == []
    r.error(ValueError("two"), "x")
    assert len(r.list_errors()) == 1


# -- logging -------------------------------------------------------------------------------------------------------


def test_an_app_logs_the_same_with_and_without_the_recorder(tmp_path):
    """Python prints warnings only while no handler is set, and `basicConfig` works only then."""
    code = """
import logging, sys
from pathlib import Path
from epigram.config import ModelConfig, load_config
from epigram.observe.dev_recorder import DevRecorder
root = Path(sys.argv[1])
if sys.argv[2] == "on":
    r = DevRecorder(load_config(root, "dev", env={}), root)
    r._start()
logging.getLogger("a").warning("last resort")
logging.getLogger("a").warning("wrong %d arguments", 1, 2)
logging.basicConfig(level=logging.INFO, format="%(name)s|%(message)s")
logging.getLogger("a").info("configured")
if sys.argv[2] == "on":
    assert [e["message"] for e in r.list_logs()] == ["configured", "wrong %d arguments", "last resort"], r.list_logs()
    r.close()
    assert logging.getLogRecordFactory() is logging.LogRecord
"""
    (tmp_path / "epigram.toml").write_text('edition = "2026"\n')
    out = [subprocess.run([sys.executable, "-c", code, str(tmp_path), on], capture_output=True, text=True, check=True).stderr
           for on in ("on", "off")]
    shown = [[line for line in o.splitlines() if "File" not in line and "^" not in line] for o in out]
    assert "last resort" in out[0] and "a|configured" in out[0]
    assert [x for x in shown[0] if "resort" in x or "|" in x] == [x for x in shown[1] if "resort" in x or "|" in x]


def test_threads_can_log_while_requests_end(make):
    r = make()
    scopes = [r.open(f"r{i}", "/x") for i in range(20)]

    def talk(scope):
        dev_recorder._CURRENT.set(scope)
        for n in range(30):
            logging.getLogger("shop").warning("%d", n)

    threads = [threading.Thread(target=talk, args=(s,)) for s in scopes]
    for t in threads:
        t.start()
    for s in scopes:
        s.close(False)
    for t in threads:
        t.join()
    for s in reversed(scopes):
        s.leave()
    assert r.status()["entries"]["log"] == 600 and r.dropped == 0


# -- text ----------------------------------------------------------------------------------------------------------


def test_a_long_prompt_keeps_its_last_messages_and_the_answer(make, monkeypatch):
    monkeypatch.setattr(dev_recorder, "ENTRY_CHARS", 1000)
    r = make()

    class Owner:
        names, canary, key_source_used = ["fast"], False, "env"

    call = _Call("chat", Owner, 0, ModelConfig(provider="mock"), "first", None, {})
    call.messages = [Message(role="user", content=c * 400) for c in "abcd"]
    call.saw(ToolDelta(finish_reason="stop", calls=(ToolCall("1", "find", "{}"),)))
    call.parts = ["answer"]
    text = _Text(r._clean)
    data, _ = call.render(text, r)
    assert data["answer"] == "answer" and data["tool_calls"][0]["tool"] == "find" and text.cut
    assert [len(m["content"]) for m in data["messages"]] == [0, 192, 400, 400]


def test_a_secret_on_the_cut_is_hidden(make, monkeypatch):
    monkeypatch.setattr(dev_recorder, "ENTRY_CHARS", 100)
    r = make()
    secret = "value-" + "q7" * 20
    r.scrub.add([secret])
    text = _Text(r._clean)
    out = text("x" * 80 + secret)
    assert out == "x" * 80 + "<SECRET>"


@pytest.mark.parametrize(("line", "gone"), [
    ("Authorization: Bearer abc123def456", "abc123def456"), ('{"authorization": "Basic dXNlcjpw"}', "dXNlcjpw"),
    ("x-api-key: abcdef", "abcdef"), ("got api_key=abcdef now", "abcdef"), ("a bearer 0123456789abcdef token", "0123456789abcdef"),
])
def test_headers_are_hidden(make, line, gone):
    r = make(start=False)
    assert gone not in r.hide_secrets(line) and "<SECRET>" in r.hide_secrets(line)
    assert r.hide_secrets("the bearer certificate") == "the bearer certificate"


# -- errors --------------------------------------------------------------------------------------------------------

SHOP = '''{lead}
def pay(user, card):
    api_key = "hard-coded-value"
    raise ValueError("no " + user)


def outer():
    try:
        pay("someone@example.com", "x")
    except ValueError as exc:
        raise RuntimeError("could not pay") from exc
'''


def fail(root, lead=""):
    path = root / "app" / "shop.py"
    path.parent.mkdir(exist_ok=True)
    path.write_text(SHOP.format(lead=lead))
    names: dict = {}
    exec(compile(path.read_text(), str(path), "exec"), names)  # noqa: S102
    try:
        names["outer"]()
    except RuntimeError as exc:
        return exc


def test_an_error_has_its_causes_and_no_variables(make, tmp_path):
    r = make("redacted")
    r.error(fail(tmp_path), "test")
    e = r.get_error(r.list_errors()[0]["fingerprint"])
    [cause] = e["causes"]
    assert (e["type"], e["message"], cause["how"], cause["type"], cause["message"]) == (
        "RuntimeError", "could not pay", "cause", "ValueError", "no <EMAIL>")
    frame = cause["frames"][cause["own_frame"]]
    assert (frame["file"], frame["function"]) == ("app/shop.py", "pay")
    code = dict(map(tuple, frame["code"]))
    assert code[frame["line"] - 1] == "<SECRET>" and "raise ValueError" in code[frame["line"]]
    raw = b"".join(p.read_bytes() for p in r.path.parent.glob("dev-recorder*"))
    assert b"hard-coded-value" not in raw


def test_an_edit_above_an_error_does_not_make_it_a_new_one(make, tmp_path):
    r = make()
    r.error(fail(tmp_path), "test")
    r.flush()
    dev_recorder.linecache.clearcache()  # a restart
    r.error(fail(tmp_path, "# a line\n# and another\n"), "test")
    [e] = r.list_errors()
    assert e["count"] == 2


def test_a_group_shows_what_is_inside(make):
    r = make()

    class Odd(Exception):
        def __str__(self):
            raise RuntimeError("no text")

    r.error(ExceptionGroup("two", [KeyError("a"), Odd()]), "test")
    [e] = r.list_errors()
    assert [(c["how"], c["type"], c["message"]) for c in e["causes"]] == [("group", "KeyError", "'a'"), ("group", "Odd", "")]


def test_text_that_is_not_unicode_is_kept(make):
    r = make()
    r.error(ValueError("half a pair: \ud800"), "test")
    assert r.list_errors()[0]["message"] == "half a pair: ?" and r.dropped == 0
