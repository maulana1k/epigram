"""The guards of one request that need a model call or belong to the handler (decision R6): the classifier behind
``moderation``, `ctx.untrusted`, and the system prompt of the request's model calls.

`RequestGuards` is made once per request and is idle until something here is used. The classifier runs in one of two
ways:

- **Block**: awaited. Input is checked after the cache lookup and before the model call, output before it is sent.
- **Observe**: no wait for the client. The input check runs as a task beside the model call; the output check runs
  after the answer is sent. `settle` waits for both, and the pipeline calls it from a task it owns, so no check
  outlives the request without an owner. `ctx.untrusted` in a job or the console has no answer to hold up and no event
  record: there the check is awaited, counted and logged at once (`inline`).

A moderated category the model gave no score for was not checked: that is an error too, unless another category it did
score already blocks.

A check ends after ``[guard.classifier] timeout_ms``. When it fails, a check that blocks refuses the request with 503
``guard_unavailable`` unless ``on_error = "allow"``; one that observes records the error. A request over its budget gets
the usual 402, also with ``on_error = "allow"``: a used-up budget must not switch moderation off.

Nothing here logs or stores text: logs name the route, the check and the exception type.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any

from epigram import pii
from epigram.errors import GuardUnavailable, HTTPError
from epigram.runtime import guard_seams as seams
from epigram.runtime.guards import (
    GuardPlan,
    _refuse,
    clean_texts,
    failed,
    flagged,
    is_long,
    new_report,
    note,
    off_loop,
)
from epigram.types import Message

if TYPE_CHECKING:  # pragma: no cover
    from epigram.runtime.pipeline import Pipeline, _Rec

log = logging.getLogger("epigram.guard")

# Keys the marker of untrusted blocks. Made per process and never stored: nobody can guess a marker from outside, and
# the same document gets the same marker while the process runs, so prompt prefixes stay cacheable.
_SECRET = secrets.token_bytes(32)
_SOURCE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_MARKS = ("delimit", "words")
NOTHING = "(nothing found)"  # stands in when every item was dropped or there was none
CHECKS_AT_ONCE = 4  # classifier calls of one ctx.untrusted in flight


class _Unavailable(Exception):
    """The classifier gave no verdict."""


class RequestGuards:
    __slots__ = ("_default", "_in_task", "_system", "_systems", "_tasks", "_used", "active", "ctx", "flagged", "inline",
                 "keeps_call", "last_call", "pipeline", "plan", "rec")

    def __init__(self, pipeline: Pipeline | None, rec: _Rec | None, plan: GuardPlan | None = None, *,
                 inline: bool = False):
        self.pipeline, self.rec = pipeline, rec
        self.ctx: Any = None  # the Context, once ctx.untrusted is called
        self.plan = plan
        self.inline = inline  # no event record and no answer to hold up: await every check, count and log at once
        self.flagged = False  # inline only: a check blocked, or would have
        self._default: GuardPlan | None = None
        self._systems: list[str] | None = [] if plan is not None and plan.guards.output.leak != "off" else None
        self._system: str | None = None
        self._used = False  # ctx.untrusted was called
        # A schema route's `on_fail` repeats the handler's last model call: its messages and options are kept.
        self.keeps_call = plan is not None and plan.guards.output.schema is not None
        self.last_call: tuple[list[Message], dict[str, Any]] | None = None
        self.active = self._systems is not None or self.keeps_call  # model calls must pass through `outgoing`
        self._in_task: asyncio.Task[None] | None = None
        self._tasks: list[asyncio.Task[None]] = []

    # -- model calls -----------------------------------------------------------------------------------------------
    def outgoing(self, messages: list[Message], opts: dict[str, Any]) -> tuple[list[Message], dict[str, Any]]:
        """What a model call of this request sends: with the fixed sentence about marked text in the system prompt once
        `ctx.untrusted` was used. Also remembers the system prompt for the leak check. Call it when `active`."""
        if self._systems is not None:
            for text in (opts.get("system"), *(m.content for m in messages if m.role == "system")):
                if text and text not in self._systems:
                    self._systems.append(text)
                    self._system = "\n\n".join(self._systems)
        extra = seams.INSTRUCTION
        said = [opts.get("system") or "", *(m.content for m in messages[:1] if m.role == "system")]
        if self._used and not any(extra in s for s in said):  # a repeated call has the sentence already
            if opts.get("system"):
                opts = {**opts, "system": f"{opts['system']}\n\n{extra}"}
            elif messages and messages[0].role == "system":  # one system message: some chat templates allow no second
                first = Message(role="system", content=f"{messages[0].content}\n\n{extra}")
                messages = [first, *messages[1:]]
            else:
                opts = {**opts, "system": extra}
        return messages, opts

    def sent(self, messages: list[Message], opts: dict[str, Any]) -> None:
        """Called when a model call of the handler starts, with what it sends."""
        if self.keeps_call:
            self.last_call = list(messages), dict(opts)

    def system(self) -> str | None:
        """The system prompt sent so far, for the leak check."""
        return self._system

    def mark_used(self) -> None:
        self._used = self.active = True

    # -- reports ---------------------------------------------------------------------------------------------------
    def report(self, side: str) -> dict[str, Any]:
        """The audit object of a side, made when no other check has made it."""
        rec = self.rec
        if rec is None or self.inline:
            return new_report(side)
        if rec.guard is None:
            rec.guard = {"input": None, "output": None, "policy": self._plan().version}
        if rec.guard[side] is None:
            rec.guard[side] = new_report(side)
        return rec.guard[side]

    def _plan(self) -> GuardPlan:
        if self.plan is not None:
            return self.plan
        if self._default is None:
            if self.pipeline is not None:
                self._default = self.pipeline.default_guards()
            else:
                self._default = GuardPlan.defaults(self.ctx.config)
        return self._default

    @property
    def route(self) -> str:
        return self.rec.route if self.rec is not None else "-"

    # -- classifier ------------------------------------------------------------------------------------------------
    async def _verdict(self, plan: GuardPlan, texts: Sequence[str], side: str, prepaid: bool = False) -> Any:
        """One classifier check. Raises `_Unavailable`, or the HTTPError of a budget that is used up."""
        cc = plan.guards.classifier
        assert cc is not None
        if self.pipeline is not None:
            model = self.pipeline.guard_model(self.rec, cc.model, prepaid)
            config = self.pipeline.config
        else:  # a Context made outside the pipeline
            model, config = self.ctx.models[cc.model], self.ctx.config
        cfgs = [config.models[n] for n in getattr(model, "names", [cc.model])]
        # the smallest window of the chain, so a fallback can take the same parts; hosted models have none we know
        window = min(c.n_ctx for c in cfgs) if all(c.provider == "local" for c in cfgs) else None
        try:
            async with asyncio.timeout(cc.timeout_ms / 1000):
                return await plan.classifier.check(texts, side=side, model=model, max_input_tokens=window)
        except Exception as exc:  # noqa: BLE001  (whatever went wrong, there is no verdict)
            refused = getattr(model, "refused", None)
            if refused is not None:
                raise refused from None
            if isinstance(exc, TimeoutError):
                why = f"it took longer than timeout_ms = {cc.timeout_ms}"
            elif (problem := getattr(model, "problem", None)) is not None:
                why = problem
            else:  # a ClassifierError names the problem and never holds text; of anything else only the type is known
                why = str(exc) if isinstance(exc, seams.ClassifierError) else type(exc).__name__
            self._no_verdict(side, why)
            raise _Unavailable from None

    def _no_verdict(self, side: str, why: str) -> None:
        log.warning("guard classifier gave no verdict on %s (%s): %s", self.route, side, why)

    def _unscored(self, wanted: Collection[str], verdict: Any, side: str) -> list[str]:
        """The wanted categories the model gave no score for (formats without scores: none), logged."""
        if verdict.scores is None:
            return []
        missing = sorted(set(wanted) - verdict.scores.keys())
        if missing:
            self._no_verdict(side, f"no score for {', '.join(missing)}; moderate only what the model scores")
        return missing

    async def _moderate(self, plan: GuardPlan, side: str, texts: Sequence[str], blocks: bool, prepaid: bool) -> None:
        g = plan.guards.input if side == "input" else plan.guards.output
        cc = plan.guards.classifier
        assert cc is not None
        rep = self.report(side)
        mode = "enforce" if blocks else "observe"
        t0 = time.perf_counter()
        try:
            verdict = await self._verdict(plan, texts, side, prepaid)
        except (_Unavailable, HTTPError, asyncio.CancelledError) as exc:
            note(rep, "moderation", mode, "error", version=cc.format, ms=(time.perf_counter() - t0) * 1000)
            if isinstance(exc, asyncio.CancelledError) or (blocks and isinstance(exc, HTTPError)):
                raise
            if blocks and cc.on_error == "block":
                failed(rep, "moderation", mode)
                raise GuardUnavailable() from None
            return
        actions = dict(g.moderation)
        hits = [c for c in verdict.categories if c in actions]
        audit: dict[str, Any] = {"version": cc.format, "ms": (time.perf_counter() - t0) * 1000}
        if hits:
            audit["rules"] = hits
            if verdict.scores:
                audit["score"] = round(max(verdict.scores.get(c, 0.0) for c in hits), 4)
            hard = blocks and any(actions[c] == "block" for c in hits)
            _refuse(rep, side, self.route, "moderation", "enforce" if hard else "observe",
                    f"moderation ({', '.join(hits)})", **audit)
        if missing := self._unscored(actions, verdict, side):
            hard = blocks and any(actions[c] == "block" for c in missing)
            note(rep, "moderation", "enforce" if hard else "observe", "error", version=cc.format,
                 ms=None if hits else audit["ms"])
            if hard and cc.on_error == "block":
                failed(rep, "moderation", mode)
                raise GuardUnavailable()
        elif not hits:
            note(rep, "moderation", mode, "pass", **audit)

    async def input(self, texts: Sequence[str]) -> None:
        """Input moderation that blocks: awaited before the model call. Raises `GuardBlocked`, `GuardUnavailable`."""
        plan = self.plan
        if plan is not None and plan.in_blocks:
            await self._moderate(plan, "input", texts, True, False)

    def watch_input(self, texts: Sequence[str]) -> None:
        """Input moderation that only observes: starts beside the model call."""
        plan = self.plan
        if plan is not None and plan.guards.input.moderation and not plan.in_blocks:
            self._in_task = asyncio.create_task(self._moderate(plan, "input", list(texts), False, False))

    async def output(self, texts: Sequence[str]) -> None:
        """Output moderation that blocks: awaited before the answer is sent."""
        plan = self.plan
        if plan is not None and plan.out_blocks:
            await self._moderate(plan, "output", texts, True, True)

    # -- end of the request ----------------------------------------------------------------------------------------
    def _watch_output(self) -> bool:
        plan, rec = self.plan, self.rec
        return (plan is not None and rec is not None and bool(plan.guards.output.moderation) and not plan.out_blocks
                and rec.cache != "exact" and (bool(rec.out_parts) or rec.output_value is not None)
                # after an error, only what a stream already sent is an answer
                and (rec.error_code is None or (rec.og is not None and rec.status == 200)))

    @property
    def pending(self) -> bool:
        """True when a check that only observes is still to finish."""
        return self._in_task is not None or bool(self._tasks) or self._watch_output()

    async def settle(self, output: Sequence[str]) -> None:
        """Finish the checks that only observe: the ones started beside the model call, then the answer. Cancelling
        it cancels them."""
        running = [t for t in (self._in_task, *self._tasks) if t is not None]
        self._in_task, self._tasks = None, []
        if self._watch_output() and any(output):
            assert self.plan is not None
            running.append(asyncio.create_task(self._moderate(self.plan, "output", output, False, False)))
        if running:
            try:
                results = await asyncio.gather(*running, return_exceptions=True)
            except asyncio.CancelledError:  # gather cancelled them: let each note that it did not finish
                await asyncio.gather(*running, return_exceptions=True)
                raise
            for res in results:
                if isinstance(res, Exception):  # a bug here: the check that failed is already in the record
                    log.error("guard check failed on %s with %s", self.route, type(res).__name__)

    # -- ctx.untrusted ---------------------------------------------------------------------------------------------
    async def untrusted(self, ctx: Any, texts: str | Sequence[str], *, source: str, mark: str) -> Message:
        """See `epigram.context.Context.untrusted`."""
        self.ctx = ctx
        if not isinstance(source, str) or not _SOURCE.fullmatch(source):
            raise ValueError("source must be a short name of letters, digits, '.', '_' or '-', written in the code")
        if mark not in _MARKS:
            raise ValueError(f"mark must be one of {', '.join(_MARKS)}; got {mark!r}")
        items = [texts] if isinstance(texts, str) else list(texts)
        if not all(isinstance(t, str) for t in items):
            raise TypeError("ctx.untrusted takes a string or a list of strings")
        plan = self._plan()
        rep = self.report("input")
        self.mark_used()
        try:
            kept = await self._screen(plan, items, source, rep) if items else []
            tenant = ctx.tenant.id if ctx.tenant is not None else ""
            return Message(role="user", content=seams.wrap(kept or [NOTHING], source=source, tenant=tenant,
                                                           secret=_SECRET, mark=mark))
        except HTTPError:
            raise
        except Exception as exc:  # noqa: BLE001  (a scanner that fails refuses the request; its message may quote text)
            failed(rep, "untrusted", plan.guards.input.mode)
            log.error("guard check untrusted failed on %s with %s", self.route, type(exc).__name__)
            raise HTTPError(500, "internal", "internal error") from None
        finally:
            if self.inline:
                self._publish(rep)

    async def _screen(self, plan: GuardPlan, items: list[str], source: str, rep: dict[str, Any]) -> list[str]:
        """Clean and check the items; returns the ones that go to the model."""
        g = plan.guards
        action = g.untrusted
        enforce = g.input.mode == "enforce" and action in ("drop", "block")
        mode = "enforce" if enforce else "observe"
        t0 = time.perf_counter()
        counts: dict[str, int] = {"items": len(items)}
        big = is_long(items)
        if g.untrusted_clean:
            items, removed = await off_loop(big, clean_texts, items)
            counts |= removed
        bad: set[int] = set()
        audit: dict[str, Any] = {"source": source}
        if action != "off":
            rules: set[str] = set()
            score = 0
            for i, found in enumerate(await off_loop(big, lambda: [seams.scan([t]) for t in items])):
                score = max(score, found.score)
                rules.update(found.rules)
                if found.hit:
                    bad.add(i)
            audit |= {"version": seams.RULES_VERSION, "score": score}
            if g.classifier is not None:
                rest = {i: self._masked(plan, t) for i, t in enumerate(items) if i not in bad}
                if enforce or self.inline:
                    more, names = await self._classify(plan, rest, source, rep, enforce)
                    bad |= more
                    rules |= names
                else:
                    self._tasks.append(asyncio.create_task(self._classify_later(plan, rest, source, rep)))
            audit["rules"] = sorted(rules)
        audit["ms"] = (time.perf_counter() - t0) * 1000
        if not bad:
            note(rep, "untrusted", mode, "pass", counts=counts, **audit)
            return items
        counts["flagged"] = len(bad)
        if enforce and action == "drop":
            note(rep, "untrusted", mode, "strip", counts={**counts, "dropped": len(bad)}, **audit)
            log.info("guard input dropped %d of %d untrusted item(s) from %s on %s", len(bad), len(items), source, self.route)
            return [t for i, t in enumerate(items) if i not in bad]
        _refuse(rep, "input", self.route, "untrusted", mode, f"{len(bad)} untrusted item(s) from {source}",
                counts=counts, **audit)
        return items

    @staticmethod
    def _masked(plan: GuardPlan, text: str) -> str:
        """The classifier sees text after PII masking, as it does for the request itself."""
        g = plan.guards.input
        return pii.redact(text, g.detectors)[0] if g.pii != "allow" and g.detectors else text

    async def _classify(self, plan: GuardPlan, items: dict[int, str], source: str, rep: dict[str, Any],
                        enforce: bool) -> tuple[set[int], set[str]]:
        """Run the classifier on each item: the flagged ones and the categories found. An item is flagged for a
        category the route moderates in its input, and always for a jailbreak."""
        cc = plan.guards.classifier
        assert cc is not None
        named = {c for c, _ in plan.guards.input.moderation}
        wanted = named | ({"jailbreak"} & seams.detects(cc.format, "input"))
        limit = asyncio.Semaphore(CHECKS_AT_ONCE)

        async def one(i: int, text: str) -> tuple[int, set[str]]:
            async with limit:
                verdict = await self._verdict(plan, [text], "input")
            hits = wanted.intersection(verdict.categories)
            if not hits and self._unscored(named, verdict, "input"):
                raise _Unavailable
            return i, hits

        bad: set[int] = set()
        names: set[str] = set()
        tasks = [asyncio.create_task(one(i, t)) for i, t in items.items()]
        try:
            for task in asyncio.as_completed(tasks):
                try:
                    i, hits = await task
                except (_Unavailable, HTTPError) as exc:
                    note(rep, "untrusted", "enforce" if enforce else "observe", "error", source=source)
                    if enforce and isinstance(exc, HTTPError):
                        raise
                    if enforce and cc.on_error == "block":
                        rep["action"] = "error"
                        raise GuardUnavailable() from None
                    continue
                if hits:
                    bad.add(i)
                    names |= hits
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return bad, names

    async def _classify_later(self, plan: GuardPlan, items: dict[int, str], source: str, rep: dict[str, Any]) -> None:
        t0 = time.perf_counter()
        try:
            bad, names = await self._classify(plan, items, source, rep, False)
        except asyncio.CancelledError:
            note(rep, "untrusted", "observe", "error", source=source)
            raise
        if bad:
            _refuse(rep, "input", self.route, "untrusted", "observe", f"{len(bad)} untrusted item(s) from {source}",
                    counts={"flagged": len(bad)}, source=source, rules=sorted(names),
                    ms=(time.perf_counter() - t0) * 1000)

    def _publish(self, rep: dict[str, Any]) -> None:
        """Jobs and the console have no event record for this check: count it and log it now."""
        self.flagged = self.flagged or flagged({"input": rep, "output": None})
        if self.pipeline is not None:
            self.pipeline.count_checks(self.route, "input", rep)
        log.info("guard check on %s: %s", self.route, rep["checks"])

