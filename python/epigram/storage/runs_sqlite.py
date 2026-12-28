"""Agent runs in ``metadata.db`` (migration ``0010_runs.sql``; decisions R5, A35 and A38).

What this store guarantees, each in one ``BEGIN IMMEDIATE`` transaction:

- The turn that asks for tools and its calls are saved together, before any of the calls runs.
- ``claim`` moves a call from ``ready`` to ``started`` and tells one caller only. No other status can be claimed.
- ``decide`` answers a call once. It refuses the key that started the run, a run that is over and a request that is too
  old. The last answer hands the run back to one caller.
- The change to an end state also applies ``[storage] log_prompts`` to the text of the run (decision A39), so a crash
  leaves a run that is still open and whole, or one that is over and clean. A result that arrives later follows it too.
- After a crash, ``recover`` makes a changing call that had ``started`` ``unknown`` and its run ``needs_review``. A
  read-only call may run again.

The history holds what the user and the tools said. It is JSON with a version, never pickle. An open run keeps all of its
text, because it needs it to go on. What is left is deleted with the run: after the log retention time, or by
``epigram purge``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from epigram.storage.lock import register_purge_hook

if TYPE_CHECKING:  # pragma: no cover
    from epigram.storage.sqlite import SqliteStore

log = logging.getLogger("epigram.runs")

RunState = Literal["running", "waiting_approval", "needs_review", "completed", "stopped", "failed", "expired"]
CallStatus = Literal["waiting", "ready", "started", "done", "failed", "rejected", "expired", "unknown"]
FINAL: frozenset[str] = frozenset({"completed", "stopped", "failed", "expired"})
APPROVAL_TTL_S = 24 * 3600.0  # decision A38


@dataclass(frozen=True)
class RunCall:
    id: str
    run_id: str
    step: int
    model_id: str  # the id the model gave the call
    tool: str
    writes: bool
    arguments: str = field(repr=False)
    status: CallStatus = "ready"
    result: str | None = field(default=None, repr=False)
    decided_by: str | None = None
    decided_at: str | None = None


@dataclass(frozen=True)
class RunRecord:
    id: str
    tenant_id: str
    key_id: str
    route: str
    model: str
    state: RunState
    reason: str | None
    history: dict[str, Any] = field(repr=False)
    options: dict[str, Any] = field(repr=False)
    tools: list[str] = field(default_factory=list)
    steps: int = 0
    max_steps: int = 8
    cost_usd: float = 0.0
    max_cost_usd: float | None = None
    answer: str | None = field(default=None, repr=False)
    created_at: str = ""
    updated_at: str = ""
    expires_at: float | None = None
    finished_at: str | None = None


@dataclass(frozen=True)
class NewCall:
    model_id: str
    tool: str
    writes: bool
    arguments: str
    status: CallStatus  # "waiting", "ready", or "failed" with a result for a call that cannot run
    result: str | None = None


class Refused(Exception):
    """A decision that does not count. `why`: "not_found", "own_run", "not_waiting", "changed" or "expired"."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _run(row: sqlite3.Row) -> RunRecord:
    d = dict(row)
    for k in ("history", "options", "tools"):
        d[k] = json.loads(d[k])
    return RunRecord(**d)


def _call(row: sqlite3.Row) -> RunCall:
    return RunCall(
        id=row["id"], run_id=row["run_id"], step=row["step"], model_id=row["model_id"], tool=row["tool"],
        writes=bool(row["writes"]), arguments=row["arguments"], status=row["status"], result=row["result"],
        decided_by=row["decided_by"], decided_at=row["decided_at"],
    )


class SqliteRunStore:
    def __init__(self, db: SqliteStore, *, stored: Callable[[Any], Any] | None, ttl_s: float = APPROVAL_TTL_S):
        """`stored` maps a text or a JSON value of a run that is over to what stays of it, and None deletes it
        (`Pipeline.stored_run_text`). `stored=None` keeps everything."""
        self.db = db
        self.stored = stored
        self.ttl_s = ttl_s

    async def _tx(self, fn: Any) -> Any:
        def op(conn: sqlite3.Connection) -> Any:
            secure = conn.execute("PRAGMA secure_delete").fetchone()[0]
            conn.execute("PRAGMA secure_delete = ON")  # overwrite text that is replaced, not only unlink it
            try:
                return self.db._tx(conn, lambda: fn(conn))
            finally:
                if not secure:
                    conn.execute("PRAGMA secure_delete = OFF")

        return await self.db.run(op)

    async def create(
        self, *, tenant_id: str, key_id: str, route: str, model: str, history: dict[str, Any],
        options: dict[str, Any], tools: Sequence[str], max_steps: int, max_cost_usd: float | None,
    ) -> RunRecord:
        run_id, now = uuid.uuid4().hex, _now()

        def op(conn: sqlite3.Connection) -> RunRecord:
            conn.execute(
                "INSERT INTO runs (id, tenant_id, key_id, route, model, state, history, options, tools, max_steps, "
                "max_cost_usd, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?)",
                (run_id, tenant_id, key_id, route, model, _dump(history), _dump(options), _dump(list(tools)), max_steps,
                 max_cost_usd, now, now),
            )
            return _run(conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone())

        return await self._tx(op)

    async def save_step(
        self, run_id: str, *, step: int, history: dict[str, Any], cost_usd: float, calls: Sequence[NewCall]
    ) -> list[RunCall]:
        """The turn of the model and the calls it asked for, before any of them runs. A step is saved once."""

        def op(conn: sqlite3.Connection) -> list[RunCall]:
            n = conn.execute(
                "UPDATE runs SET history = ?, steps = ?, cost_usd = ?, updated_at = ? "
                "WHERE id = ? AND state = 'running' AND steps = ?",
                (_dump(history), step, cost_usd, _now(), run_id, step - 1),
            ).rowcount
            if n != 1:
                raise RuntimeError(f"run {run_id}: step {step} cannot be saved; the run moved on without this task")
            for i, c in enumerate(calls):
                conn.execute(
                    "INSERT INTO run_calls (id, run_id, step, position, model_id, tool, writes, arguments, status, "
                    "result) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (uuid.uuid4().hex, run_id, step, i, c.model_id, c.tool, int(c.writes), c.arguments, c.status, c.result),
                )
            return self._calls(conn, run_id, step)

        return await self._tx(op)

    async def save_history(self, run_id: str, history: dict[str, Any]) -> None:
        """The results of a step, once every call of it has one."""
        await self._tx(lambda conn: conn.execute(
            "UPDATE runs SET history = ?, updated_at = ? WHERE id = ? AND state = 'running'",
            (_dump(history), _now(), run_id)))

    async def claim(self, call_id: str) -> bool:
        """True for one caller only: it runs the tool. The run must be `running`."""
        return bool(await self._tx(lambda conn: conn.execute(
            "UPDATE run_calls SET status = 'started', started_at = ? WHERE id = ? AND status = 'ready' "
            "AND EXISTS (SELECT 1 FROM runs WHERE runs.id = run_calls.run_id AND runs.state = 'running')",
            (_now(), call_id)).rowcount))

    async def end_call(self, call_id: str, status: Literal["done", "failed", "unknown"], result: str | None) -> None:
        def op(conn: sqlite3.Connection) -> None:
            run = conn.execute("SELECT state FROM runs WHERE id = (SELECT run_id FROM run_calls WHERE id = ?)",
                               (call_id,)).fetchone()
            over = run is not None and run["state"] in FINAL  # the tool went on after its run had ended
            conn.execute(
                "UPDATE run_calls SET status = ?, result = ?, finished_at = ? WHERE id = ? AND status = 'started'",
                (status, self._text(result) if over else result, _now(), call_id))

        await self._tx(op)

    async def pause(self, run_id: str) -> RunState:
        """Stop until a person decides: `needs_review` with a call whose outcome is unknown, else `waiting_approval`."""

        def op(conn: sqlite3.Connection) -> RunState:
            unknown = conn.execute(
                "SELECT 1 FROM run_calls WHERE run_id = ? AND status = 'unknown'", (run_id,)).fetchone()
            state: RunState = "needs_review" if unknown else "waiting_approval"
            conn.execute(
                "UPDATE runs SET state = ?, expires_at = ?, updated_at = ? WHERE id = ? AND state = 'running'",
                (state, None if unknown else time.time() + self.ttl_s, _now(), run_id))
            return state

        return await self._tx(op)

    async def finish(self, run_id: str, state: RunState, *, reason: str | None = None, answer: str | None = None,
                     cost_usd: float | None = None, steps: int | None = None) -> None:
        assert state in FINAL
        now = _now()

        def op(conn: sqlite3.Connection) -> None:
            ended = conn.execute(
                "UPDATE runs SET state = ?, reason = ?, answer = ?, cost_usd = COALESCE(?, cost_usd), "
                "steps = COALESCE(?, steps), expires_at = NULL, updated_at = ?, finished_at = ? "
                "WHERE id = ? AND state = 'running'",
                (state, reason, self._text(answer), cost_usd, steps, now, now, run_id)).rowcount
            if ended:
                self._wipe(conn, run_id)

        await self._tx(op)

    # -- the text of a run that is over ----------------------------------------------------------------------------
    def _text(self, text: str | None) -> str | None:
        if text is None or self.stored is None or text in (REJECTED, REVIEWED):  # epigram's own words are not private
            return text
        try:
            return self.stored(text)
        except Exception as exc:  # noqa: BLE001  (the run must be able to end, and never with unchecked text)
            log.warning("the text of a run that ended was dropped: %s", type(exc).__name__)
            return None

    def _json(self, value: Any) -> str | None:
        assert self.stored is not None
        try:
            kept = self.stored(value)
            # Escapes, not `_dump`: a value read from an escape can hold half a character, which SQLite refuses.
            return None if kept is None else json.dumps(kept, separators=(",", ":"), allow_nan=False)
        except Exception as exc:  # noqa: BLE001  (as in `_text`)
            log.warning("a value of a run that ended was dropped: %s", type(exc).__name__)
            return None

    def _wipe(self, conn: sqlite3.Connection, run_id: str) -> None:
        """Apply `stored` to a run in the transaction that ends it. `finish` has done the answer."""
        if self.stored is None:
            return
        run = conn.execute("SELECT history, options FROM runs WHERE id = ?", (run_id,)).fetchone()
        history = json.loads(run["history"])
        # `raw` is a turn in the provider's own form. It may be encoded, so masking could miss text in it.
        messages = [{k: v for k, v in m.items() if k not in ("raw", "raw_from")} for m in history.get("messages", ())]
        conn.execute("UPDATE runs SET history = ?, options = ? WHERE id = ?",
                     (self._json(history | {"messages": messages}) or "{}",
                      self._json(json.loads(run["options"])) or "{}", run_id))
        for c in conn.execute("SELECT id, arguments, result FROM run_calls WHERE run_id = ?", (run_id,)).fetchall():
            try:
                arguments = self._json(json.loads(c["arguments"]))
            except (ValueError, RecursionError):  # not JSON: the call never ran
                arguments = self._text(c["arguments"])
            conn.execute("UPDATE run_calls SET arguments = ?, result = ? WHERE id = ?",
                         (arguments or "", self._text(c["result"]), c["id"]))

    async def decide(self, tenant_id: str | None, run_id: str, call_id: str, approve: bool, *, status: str,
                     by: str) -> bool:
        """Answer one call. True when it was the last open one: the caller now owns the run and continues it.
        `status` is the one the person saw, "waiting" or "unknown": when the call has another one now, nothing changes.
        `by` is the id of the deciding key, or "studio", where `tenant_id` is None. Raises `Refused`.

        For a call with an unknown outcome, approving runs it again and rejecting leaves it."""

        def op(conn: sqlite3.Connection) -> bool | str:
            run = conn.execute("SELECT * FROM runs WHERE id = ? AND (? IS NULL OR tenant_id = ?)",
                               (run_id, tenant_id, tenant_id)).fetchone()
            call = conn.execute("SELECT * FROM run_calls WHERE id = ? AND run_id = ?", (call_id, run_id)).fetchone()
            if run is None or call is None:
                return "not_found"
            if run["key_id"] == by:
                return "own_run"
            if run["state"] not in ("waiting_approval", "needs_review") or call["status"] not in ("waiting", "unknown"):
                return "expired" if run["state"] == "expired" else "not_waiting"
            if run["expires_at"] is not None and run["expires_at"] <= time.time():
                self._expire(conn, run_id)
                return "expired"
            if call["status"] != status:
                return "changed"
            unknown = call["status"] == "unknown"
            conn.execute(
                "UPDATE run_calls SET status = ?, result = ?, decided_by = ?, decided_at = ? WHERE id = ?",
                ("ready" if approve else "rejected", None if approve else REVIEWED if unknown else REJECTED, by, _now(),
                 call_id))
            left = {r[0] for r in conn.execute(
                "SELECT status FROM run_calls WHERE run_id = ? AND status IN ('waiting','unknown')", (run_id,))}
            if left:
                if "unknown" not in left and run["state"] == "needs_review":
                    conn.execute("UPDATE runs SET state = 'waiting_approval', expires_at = ?, updated_at = ? WHERE id = ?",
                                 (time.time() + self.ttl_s, _now(), run_id))
                return False
            conn.execute("UPDATE runs SET state = 'running', expires_at = NULL, updated_at = ? WHERE id = ?",
                         (_now(), run_id))
            return True

        out = await self._tx(op)  # a refusal is returned, not raised: raising would undo the expiry
        if isinstance(out, str):
            raise Refused(out)
        return out

    def _expire(self, conn: sqlite3.Connection, run_id: str) -> None:
        now = _now()
        conn.execute("UPDATE run_calls SET status = 'expired', finished_at = ? "
                     "WHERE run_id = ? AND status IN ('waiting','ready')", (now, run_id))
        conn.execute("UPDATE runs SET state = 'expired', reason = 'approval_expired', expires_at = NULL, updated_at = ?, "
                     "finished_at = ? WHERE id = ?", (now, now, run_id))
        self._wipe(conn, run_id)

    async def expire_due(self) -> int:
        def op(conn: sqlite3.Connection) -> int:
            due = conn.execute("SELECT id FROM runs WHERE state = 'waiting_approval' AND expires_at <= ?",
                               (time.time(),)).fetchall()
            for (run_id,) in due:
                self._expire(conn, run_id)
            return len(due)

        return await self._tx(op)

    async def recover(self) -> list[str]:
        """The runs that a process that is gone left `running` and that can go on; the caller continues them. Call only
        at startup, while holding the data directory lock."""

        def op(conn: sqlite3.Connection) -> list[str]:
            open_runs = "(SELECT id FROM runs WHERE state = 'running')"
            conn.execute(f"UPDATE run_calls SET status = 'unknown' WHERE status = 'started' AND writes = 1 "
                         f"AND run_id IN {open_runs}")
            conn.execute(f"UPDATE run_calls SET status = 'ready' WHERE status = 'started' AND writes = 0 "
                         f"AND run_id IN {open_runs}")
            conn.execute("UPDATE runs SET state = 'needs_review', updated_at = ? WHERE state = 'running' AND id IN "
                         "(SELECT run_id FROM run_calls WHERE status = 'unknown')", (_now(),))
            return [r[0] for r in conn.execute("SELECT id FROM runs WHERE state = 'running' ORDER BY created_at")]

        return await self._tx(op)

    @staticmethod
    def _calls(conn: sqlite3.Connection, run_id: str, step: int | None = None) -> list[RunCall]:
        return [_call(r) for r in conn.execute(
            "SELECT * FROM run_calls WHERE run_id = ? AND (? IS NULL OR step = ?) ORDER BY step, position",
            (run_id, step, step))]

    async def get(self, tenant_id: str | None, run_id: str) -> RunRecord | None:
        """`tenant_id` None: any tenant, for epigram itself."""

        def op(conn: sqlite3.Connection) -> RunRecord | None:
            row = conn.execute("SELECT * FROM runs WHERE id = ? AND (? IS NULL OR tenant_id = ?)",
                               (run_id, tenant_id, tenant_id)).fetchone()
            return None if row is None else _run(row)

        return await self.db.run(op)

    async def calls(self, run_id: str, step: int | None = None) -> list[RunCall]:
        return await self.db.run(lambda conn: self._calls(conn, run_id, step))

    async def recent(self, limit: int = 50) -> list[RunRecord]:
        """For Studio: runs that wait for a person first, then the newest."""
        return await self.db.run(lambda conn: [_run(r) for r in conn.execute(
            "SELECT * FROM runs ORDER BY state IN ('waiting_approval','needs_review') DESC, created_at DESC LIMIT ?",
            (limit,))])

    async def prune_finished(self, keep_days: int) -> int:
        cutoff = datetime.fromtimestamp(time.time() - keep_days * 86400, UTC).isoformat()

        def op(conn: sqlite3.Connection) -> int:
            conn.execute("DELETE FROM run_calls WHERE run_id IN (SELECT id FROM runs WHERE finished_at <= ?)", (cutoff,))
            return int(conn.execute("DELETE FROM runs WHERE finished_at <= ?", (cutoff,)).rowcount)

        return await self._tx(op)


# What the model is told about a call that did not run.
REJECTED = "A person rejected this call. It did not run. Do not try it again unless the user asks."
REVIEWED = ("This call was cut off and may or may not have happened. A person looked at it and decided not to run it "
            "again. Do not try it again unless the user asks.")


async def _purge_runs(data_dir: Path, tenant_id: str, *, dry_run: bool) -> int:
    """Purge hook: a tenant's runs with their history and calls; 0 before migration 0010."""
    from epigram.storage import DB_FILE

    path = Path(data_dir) / DB_FILE
    if not path.exists():
        return 0
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runs'").fetchone() is None:
            return 0
        if dry_run:
            return int(conn.execute("SELECT COUNT(*) FROM runs WHERE tenant_id = ?", (tenant_id,)).fetchone()[0])
        conn.execute("PRAGMA secure_delete = ON")  # overwrite freed pages: no text left in the file
        conn.execute("DELETE FROM run_calls WHERE run_id IN (SELECT id FROM runs WHERE tenant_id = ?)", (tenant_id,))
        n = conn.execute("DELETE FROM runs WHERE tenant_id = ?", (tenant_id,)).rowcount
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return int(n)
    finally:
        conn.close()


register_purge_hook("runs", _purge_runs)
