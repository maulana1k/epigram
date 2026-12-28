"""The run store on a real SQLite file: no call runs twice, whatever happens around it."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from epigram.runtime.auth import create_key
from epigram.storage.lock import load_purge_hooks
from epigram.storage.runs_sqlite import REJECTED, REVIEWED, NewCall, Refused, SqliteRunStore
from epigram.storage.sqlite import SqliteStore


async def setup(tmp_path, **kw):
    db = SqliteStore(tmp_path / "metadata.db")
    _, key = await create_key(db, "acme")
    _, other = await create_key(db, "acme", "admin")
    return db, SqliteRunStore(db, **{"stored": None} | kw), key, other


async def paused(store, key, *, n=1, writes=True, status="waiting"):
    run = await store.create(tenant_id=key.tenant_id, key_id=key.id, route="/support", model="smart",
                             history={"v": 1}, options={}, tools=["refund"], max_steps=8, max_cost_usd=None)
    calls = await store.save_step(run.id, step=1, history={"v": 1}, cost_usd=0.01, calls=[
        NewCall(f"t{i}", "refund", writes, "{}", status) for i in range(n)])
    if status == "waiting":
        await store.pause(run.id)
    return run, calls


def go(coro):
    return asyncio.run(coro)


def test_only_one_of_many_claims_wins(tmp_path):
    async def main():
        db, store, key, _ = await setup(tmp_path)
        _, (call,) = await paused(store, key, status="ready")
        won = await asyncio.gather(*(store.claim(call.id) for _ in range(20)))
        assert sum(won) == 1
        await store.end_call(call.id, "done", "ok")
        assert not await store.claim(call.id)
        await db.close()

    go(main())


def test_a_waiting_call_cannot_be_claimed_and_two_approvals_count_once(tmp_path):
    async def main():
        db, store, key, other = await setup(tmp_path)
        run, (call,) = await paused(store, key)
        assert not await store.claim(call.id)
        out = await asyncio.gather(
            *(store.decide(key.tenant_id, run.id, call.id, True, status="waiting", by=other.id) for _ in range(10)), return_exceptions=True)
        assert out.count(True) == 1
        assert sum(isinstance(x, Refused) and x.why == "not_waiting" for x in out) == 9
        assert await store.claim(call.id)
        await db.close()

    go(main())


def test_who_may_decide(tmp_path):
    async def main():
        db, store, key, other = await setup(tmp_path)
        _, stranger = await create_key(db, "globex", "admin")
        run, (call,) = await paused(store, key)
        for tenant, by, why in ((key.tenant_id, key.id, "own_run"), (stranger.tenant_id, stranger.id, "not_found")):
            with pytest.raises(Refused) as e:
                await store.decide(tenant, run.id, call.id, True, status="waiting", by=by)
            assert e.value.why == why
        assert await store.get(stranger.tenant_id, run.id) is None
        assert await store.decide(key.tenant_id, run.id, call.id, False, status="waiting", by=other.id) is True
        (after,) = await store.calls(run.id)
        assert after.status == "rejected" and "did not run" in after.result and after.decided_by == other.id
        await db.close()

    go(main())


def test_the_run_goes_on_only_after_the_last_decision(tmp_path):
    async def main():
        db, store, key, _ = await setup(tmp_path)
        run, (a, b) = await paused(store, key, n=2)
        assert await store.decide(None, run.id, a.id, True, status="waiting", by="studio") is False
        assert not await store.claim(a.id)  # approved, but the run still waits
        assert await store.decide(None, run.id, b.id, False, status="waiting", by="studio") is True
        assert await store.claim(a.id) and not await store.claim(b.id)
        await db.close()

    go(main())


def test_an_old_request_expires_and_never_runs(tmp_path):
    async def main():
        db, store, key, _ = await setup(tmp_path, ttl_s=-1)
        run, (call,) = await paused(store, key)
        with pytest.raises(Refused) as e:  # also before the sweep has seen it
            await store.decide(None, run.id, call.id, True, status="waiting", by="studio")
        assert e.value.why == "expired"
        assert (await store.get(None, run.id)).state == "expired"
        _, (call2,) = await paused(store, key)
        assert await store.expire_due() == 1
        assert not await store.claim(call2.id)
        await db.close()

    go(main())


def test_a_crash_during_a_change_needs_a_person_and_a_read_may_run_again(tmp_path):
    async def main():
        db, store, key, _ = await setup(tmp_path)
        w, (wc,) = await paused(store, key, status="ready")
        r, (rc,) = await paused(store, key, status="ready", writes=False)
        assert await store.claim(wc.id) and await store.claim(rc.id)
        await db.close()  # the process is gone

        db = SqliteStore(tmp_path / "metadata.db")
        store = SqliteRunStore(db, stored=None)
        assert await store.recover() == [r.id]
        assert (await store.get(None, w.id)).state == "needs_review"
        assert not await store.claim(wc.id)
        assert await store.claim(rc.id)
        assert await store.expire_due() == 0  # a review does not time out
        assert await store.decide(None, w.id, wc.id, False, status="unknown", by="studio") is True
        (after,) = await store.calls(w.id)
        assert "may or may not have happened" in after.result
        await db.close()

    go(main())


def test_a_step_is_saved_once(tmp_path):
    async def main():
        db, store, key, _ = await setup(tmp_path)
        run, _ = await paused(store, key, status="ready")
        with pytest.raises(RuntimeError, match="step 1"):
            await store.save_step(run.id, step=1, history={"v": 1}, cost_usd=0, calls=[])
        await db.close()

    go(main())


def test_prune_and_purge_leave_no_text(tmp_path):
    async def main():
        db, store, key, _ = await setup(tmp_path)
        run, _ = await paused(store, key)
        done, _ = await paused(store, key, status="ready")
        await store.finish(done.id, "completed", answer="bye")
        assert await store.prune_finished(-1) == 1
        assert await store.get(None, done.id) is None and await store.get(None, run.id) is not None
        await db.close()
        hook = load_purge_hooks()["runs"]
        assert await hook(tmp_path, key.tenant_id, dry_run=True) == 1
        assert await hook(tmp_path, key.tenant_id, dry_run=False) == 1
        conn = sqlite3.connect(tmp_path / "metadata.db")
        assert conn.execute("SELECT (SELECT COUNT(*) FROM runs) + (SELECT COUNT(*) FROM run_calls)").fetchone() == (0,)
        conn.close()

    go(main())


def test_an_old_database_gets_the_approve_scope_and_keeps_its_rows(tmp_path, monkeypatch):
    from epigram.storage import sqlite as mod

    every = mod.migrations()

    async def main():
        monkeypatch.setattr(mod, "migrations", lambda: [m for m in every if m[0] < 11])
        db, store, key, _ = await setup(tmp_path)
        run, _ = await paused(store, key)
        with pytest.raises(sqlite3.IntegrityError):
            await create_key(db, "acme", "approve")
        await db.close()
        monkeypatch.setattr(mod, "migrations", lambda: every)
        db = SqliteStore(tmp_path / "metadata.db")
        _, approver = await create_key(db, "acme", "approve")
        assert approver.scope == "approve"
        assert (await SqliteRunStore(db, stored=None).get(None, run.id)).key_id == key.id
        with pytest.raises(sqlite3.IntegrityError):  # foreign keys are on again, and point to the new table
            await db.run(lambda c: c.execute("DELETE FROM api_keys WHERE id = ?", (key.id,)))
        await db.close()

    go(main())


def test_a_decision_on_another_status_than_the_person_saw_changes_nothing(tmp_path):
    async def main():
        db, store, key, _ = await setup(tmp_path)
        run, (call,) = await paused(store, key)
        with pytest.raises(Refused) as e:
            await store.decide(None, run.id, call.id, True, status="unknown", by="studio")
        assert e.value.why == "changed"
        assert (await store.calls(run.id))[0].status == "waiting" and not await store.claim(call.id)
        # Approved by someone else, started, and cut off: who saw it waiting would now run it a second time.
        assert await store.decide(None, run.id, call.id, True, status="waiting", by="studio")
        assert await store.claim(call.id)
        assert await store.recover() == []
        for approve in (True, False):
            with pytest.raises(Refused) as e:
                await store.decide(None, run.id, call.id, approve, status="waiting", by="studio")
            assert e.value.why == "changed"
        (after,) = await store.calls(run.id)
        assert after.status == "unknown" and (await store.get(None, run.id)).state == "needs_review"
        out = await asyncio.gather(*(store.decide(None, run.id, call.id, approve, status="unknown", by="studio")
                                     for approve in (True, False)), return_exceptions=True)
        assert out.count(True) == 1 and sum(isinstance(x, Refused) and x.why == "not_waiting" for x in out) == 1
        await db.close()

    go(main())


# -- the text of a run that is over (decision A39)
PRIVATE = "jane at the harbour"
HISTORY = {"v": 1, "messages": [
    {"role": "user", "content": PRIVATE},
    {"role": "assistant", "content": PRIVATE, "calls": [["t0", "refund", PRIVATE]], "raw": [{"x": PRIVATE}], "raw_from": "m"},
    {"role": "user", "content": "", "results": [["t0", PRIVATE, False]]}]}


def mask(value):
    """Stands for the redaction of the pipeline: the same shape with the private words replaced."""
    return json.loads(json.dumps(value).replace(PRIVATE, "<MASKED>"))


MODES = {"off": lambda value: None, "redacted": mask, "full": None}


async def with_text(store, key, status):
    run = await store.create(tenant_id=key.tenant_id, key_id=key.id, route="/support", model="smart", history=HISTORY,
                             options={"system": PRIVATE}, tools=["refund"], max_steps=8, max_cost_usd=None)
    calls = await store.save_step(run.id, step=1, history=HISTORY, cost_usd=0.5, calls=[
        NewCall("t0", "refund", True, json.dumps({"to": PRIVATE}), status),
        NewCall("t1", "refund", True, f"{{bad {PRIVATE}", "failed", f"Wrong arguments: {PRIVATE}")])
    return run, calls


async def end(store, run, call, state):
    if state == "expired":
        store.ttl_s = -1
        await store.pause(run.id)
        assert await store.expire_due() == 1
    elif state == "expired_by_decision":
        store.ttl_s = -1
        await store.pause(run.id)
        with pytest.raises(Refused):
            await store.decide(None, run.id, call.id, True, status="waiting", by="studio")
    else:
        assert await store.claim(call.id)
        await store.end_call(call.id, "done", PRIVATE)
        await store.finish(run.id, state, reason=None if state == "completed" else "interrupted",
                           answer=PRIVATE if state == "completed" else None, cost_usd=0.75, steps=2)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("state", ["completed", "stopped", "failed", "expired", "expired_by_decision"])
def test_the_text_of_a_run_that_ended_follows_log_prompts(tmp_path, mode, state):
    async def main():
        db, store, key, _ = await setup(tmp_path, stored=MODES[mode])
        waits = state.startswith("expired")
        run, (call, _) = await with_text(store, key, "waiting" if waits else "ready")
        before = await store.get(None, run.id)
        assert before.history == HISTORY and before.options == {"system": PRIVATE}  # open: whole
        await end(store, run, call, state)
        after, (a, b) = await store.get(None, run.id), await store.calls(run.id)
        assert after.state == state.removesuffix("_by_decision") and after.finished_at and after.tools == ["refund"]
        assert (after.steps, after.cost_usd) == ((1, 0.5) if waits else (2, 0.75))
        assert (a.tool, b.tool, a.status, b.status) == ("refund", "refund", "expired" if waits else "done", "failed")
        shown = json.dumps([after.history, after.options, after.answer, a.arguments, a.result, b.arguments, b.result])
        if mode == "off":
            assert (after.history, after.options, after.answer) == ({}, {}, None)
            assert (a.arguments, a.result, b.arguments, b.result) == ("", None, "", None)
        elif mode == "redacted":
            assert PRIVATE not in shown and "raw" not in after.history["messages"][1]
            assert json.loads(a.arguments) == {"to": "<MASKED>"} and b.arguments == "{bad <MASKED>"
            assert after.history["messages"][0] == {"role": "user", "content": "<MASKED>"}
            assert after.answer == ("<MASKED>" if state == "completed" else None)
        else:
            assert after.history == HISTORY and json.loads(a.arguments) == {"to": PRIVATE}
            assert after.answer == (PRIVATE if state == "completed" else None)
        await db.close()

    go(main())


@pytest.mark.parametrize("state", ["completed", "stopped", "failed", "expired"])
def test_a_crash_between_the_end_and_the_wipe_leaves_an_open_run(tmp_path, monkeypatch, state):
    async def main():
        db, store, key, _ = await setup(tmp_path, stored=MODES["off"])
        run, (_call, _) = await with_text(store, key, "waiting" if state == "expired" else "ready")

        def crash(*args):
            raise OSError("the process is gone")

        if state == "expired":
            store.ttl_s = -1
            await store.pause(run.id)
        with monkeypatch.context() as m:
            m.setattr(store, "_wipe", crash)
            with pytest.raises(OSError):
                await (store.expire_due() if state == "expired" else store.finish(run.id, state, answer=PRIVATE))
        await db.close()

        db = SqliteStore(tmp_path / "metadata.db")  # the next start
        store = SqliteRunStore(db, stored=MODES["off"])
        kept = await store.get(None, run.id)
        assert kept.state == ("waiting_approval" if state == "expired" else "running")
        assert kept.history == HISTORY and kept.finished_at is None and kept.answer is None
        assert await store.recover() == ([] if state == "expired" else [run.id])
        if state == "expired":
            assert await store.expire_due() == 1
        else:
            await store.finish(run.id, state, answer=PRIVATE)
        after = await store.get(None, run.id)
        assert after.state == state and after.history == {} and after.answer is None
        assert (await store.calls(run.id))[0].arguments == ""
        await db.close()

    go(main())


def test_a_result_that_arrives_after_the_end_is_not_kept(tmp_path):
    async def main():
        for mode, left in (("off", None), ("redacted", "<MASKED>"), ("full", PRIVATE)):
            db, store, key, _ = await setup(tmp_path / mode, stored=MODES[mode])
            run, (call, _) = await with_text(store, key, "ready")
            assert await store.claim(call.id)
            await store.finish(run.id, "stopped", reason="interrupted")
            await store.end_call(call.id, "done", PRIVATE)  # a change goes on when the run is cut off
            after = (await store.calls(run.id))[0]
            assert (after.status, after.result) == ("done", left)
            await db.close()

    go(main())


def test_a_run_ends_without_text_when_the_redaction_fails(tmp_path):
    def broken(value):
        raise ValueError(PRIVATE)

    async def main():
        db, store, key, _ = await setup(tmp_path, stored=broken)
        run, _ = await with_text(store, key, "ready")
        await store.finish(run.id, "completed", answer=PRIVATE)
        after = await store.get(None, run.id)
        assert (after.state, after.answer, after.history) == ("completed", None, {})
        assert (await store.calls(run.id))[0].arguments == ""
        await db.close()

    go(main())


def test_what_epigram_wrote_itself_stays(tmp_path):
    """Studio tells by this sentence that nobody knows whether a call happened."""
    async def main():
        db, store, key, _ = await setup(tmp_path, stored=MODES["off"])
        for status, sentence in (("waiting", REJECTED), ("unknown", REVIEWED)):
            run, (call,) = await paused(store, key, status="waiting" if status == "waiting" else "ready")
            if status == "unknown":
                assert await store.claim(call.id)
                await store.recover()
            await store.decide(None, run.id, call.id, False, status=status, by="studio")
            await store.finish(run.id, "completed", answer="bye")
            assert (await store.calls(run.id))[0].result == sentence
        await db.close()

    go(main())


def test_the_old_text_is_gone_from_the_file(tmp_path):
    async def main():
        db, store, key, _ = await setup(tmp_path, stored=MODES["off"])
        run, _ = await with_text(store, key, "ready")
        await store.finish(run.id, "completed", answer=PRIVATE)
        await db.run(lambda conn: conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall())
        await db.close()
        assert PRIVATE.encode() not in (tmp_path / "metadata.db").read_bytes()

    go(main())
