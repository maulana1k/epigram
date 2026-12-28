"""Per-request guard runner (decisions R4 and R6).

The pipeline resolves a route's guards once (`GuardPlan.for_route`) and runs them per request:

- Input (`run_input`): after the input caps and the rate limit, before the cache lookup and the budget check. Order:
  hidden characters, ``max_chars`` (total characters of the checked texts), blocklist (the text, then its canonical
  view), PII, injection rules, custom guards in decorator order (top first). The checked texts are the message contents
  of a `Chat`, the prompt of a `Generate` and the top-level ``str`` fields of a ``@predict`` input model; strings
  nested deeper in a ``@predict`` input are cleaned and scanned for injection too. The handler gets the cleaned and
  masked request; any block is 422 ``guard_blocked``. Input ``moderation`` runs after the cache lookup
  (`epigram.runtime.request_guards`).
- Output on a stream (`OutputStream`), in this order: the egress scanner (images, links, control codes), the leak
  check, the blocklist, PII. The order is what makes the stages safe together: removing a control code or a link can
  join the text around it, so blocklist and PII read the text after that; and what PII does later only puts fixed
  placeholders into the text, which cannot form a link to a host. The blocklist stage holds back raw text while a
  phrase could still start in it (the matcher's lookahead, capped at the larger of ``max_holdback_bytes`` and twice
  the longest phrase; past the cap the oldest held text is released, and a hit that completes later still blocks) and
  passes the rest to an `epigram.pii.PiiStream`, which holds back text while a PII match could still start or extend there
  (dynamic hold-back, capped at ``[guard] max_holdback_bytes``, fail closed). Only what every stage releases reaches
  the client, so the concatenated output equals the whole-text result for every chunking. A block drops the held text
  and raises ``guard_blocked``.
- Output on the complete text (`check_complete`, `run_custom`): routes with a custom output guard, a ``schema`` or
  output moderation that blocks are buffered (F409). On a ``schema`` route the egress scanner, and blocklist and PII
  once more, read the parsed string values (`check_json`), so an escape such as ``https:\\/\\/`` hides nothing.

Modes: with ``mode = "observe"`` a check that would block records ``would_block`` and the request goes on. A check set
to block that can mask or strip does that instead, so observing never shows a client more than masking would. A
``schema`` that does not match is still an error in observe mode: there is no answer to send.

Audit: every check that ran is one entry of ``checks`` (`note`): the check, its mode and action, and rule ids, score,
version, milliseconds and counts where they apply. Never text, a phrase, a URL or a hash of text.

Custom guards must return a `GuardResult`; anything else is a bug in the guard and fails closed (500 ``internal``),
like any scanner error, in observe mode too. Reasons are logged PII-redacted, never sent to the client.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from base64 import b64decode, b64encode
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import date, timedelta
from datetime import time as clock
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from pathlib import PurePath
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pydantic_core
from pydantic import AnyUrl, BaseModel, RootModel, TypeAdapter

from epigram import _core, pii
from epigram.errors import GuardBlocked, HTTPError
from epigram.guard import GuardResult
from epigram.guard.schema import SchemaError, validate
from epigram.runtime import guard_seams as seams
from epigram.types import File, Message, Tensor

if TYPE_CHECKING:  # pragma: no cover
    from epigram.config import Config
    from epigram.context import Context
    from epigram.conventions.discovery import RouteSpec
    from epigram.conventions.guards import InputGuards, OutputGuards, RouteGuards

log = logging.getLogger("epigram.guard")

INPUT_BLOCKED = "the request was blocked by an input guard"
OUTPUT_BLOCKED = "the answer was blocked by an output guard"
# What a schema retry appends as a user message (the validation error is part of it).
SCHEMA_RETRY = "Your previous answer did not match the required JSON schema: {error}. Reply again with only JSON that matches it."

LEAK_WORDS = 12  # a run of this many words from the system prompt is a leak
# Names used in audit entries and metric labels. Fixed lists: nothing from a request becomes a label.
CHECKS = ("hidden_text", "max_chars", "blocklist", "pii", "injection", "custom", "moderation", "untrusted", "images",
          "links", "control", "leak")
_ORDER = {a: i for i, a in enumerate(("pass", "replace", "mask", "strip", "error", "would_block", "block"))}
# From this many characters on, the text cleaning, the canonical view and the injection rules run in a worker thread.
# They are Python code, so a thread frees the event loop only when the interpreter switches threads, every 5 ms. A scan
# of 100,000 characters takes 4 to 5 ms: below that a thread changes nothing, and at 1,000,000 characters it cut the
# longest pause of the loop from 36 to 60 ms down to 9 to 20 ms (measured 2026-12-23 on an Apple laptop).
THREAD_CHARS = 100_000
ITEM_CHARS = 50  # what one more string costs a check, in characters: 2 to 3 us, whatever its length
FLAGGED = frozenset({"block", "would_block"})
_perf = time.perf_counter


def new_report(side: str, schema: bool = False) -> dict[str, Any]:
    """The ``guard.input`` / ``guard.output`` object of the event record: counts and actions only."""
    rep: dict[str, Any] = {"action": "pass", "pii": {}, "blocklist": 0, "custom": [], "checks": []}
    if side == "output":
        rep["schema"] = "ok" if schema else None
        rep["retries"] = 0
    return rep


def note(rep: dict[str, Any], check: str, mode: str, action: str, *, rules: Sequence[str] = (),
         score: float | None = None, version: str | None = None, ms: float | None = None,
         counts: Mapping[str, int] | None = None, source: str | None = None) -> None:
    """Add one audit entry, or merge it into the entry of the same check (a schema retry, several `ctx.untrusted`
    calls): the strongest action wins, counts and times add up. Raises ``rep["action"]`` to the entry's action, except
    for ``error``: the caller decides whether an error refuses the request."""
    if action != "error" and _ORDER[action] > _ORDER[rep["action"]]:
        rep["action"] = action
    for e in rep["checks"]:
        if e["check"] == check and e.get("source") == source:
            if _ORDER[action] > _ORDER[e["action"]]:
                e["action"], e["mode"] = action, mode
            if rules:
                e["rules"] = sorted({*e.get("rules", ()), *rules})
            if score is not None:
                e["score"] = max(score, e.get("score", score))
            if ms is not None:
                e["ms"] = round(e.get("ms", 0.0) + ms, 3)
            if counts:
                acc = e.setdefault("counts", {})
                for k, n in counts.items():
                    acc[k] = max(acc.get(k, 0), n) if k == "leak_run" else acc.get(k, 0) + n
            return
    e = {"check": check, "mode": mode, "action": action}
    if source is not None:
        e["source"] = source
    if rules:
        e["rules"] = list(rules)
    if score is not None:
        e["score"] = score
    if version is not None:
        e["version"] = version
    if ms is not None:
        e["ms"] = round(ms, 3)
    if counts:
        e["counts"] = dict(counts)
    rep["checks"].append(e)


def failed(rep: dict[str, Any], check: str, mode: str) -> None:
    """A scanner raised: the request ends with an error whatever the mode is."""
    note(rep, check, mode, "error")
    rep["action"] = "error"


def flagged(guard: Mapping[str, Any] | None) -> bool:
    """True when a check blocked the request, would have blocked it, or refused it because it could not run."""
    if guard is None:
        return False
    for side in ("input", "output"):
        rep = guard.get(side)
        if rep is not None and (rep["action"] == "error" or any(e["action"] in FLAGGED for e in rep["checks"])):
            return True
    return False


def unchecked(guard: Mapping[str, Any] | None) -> bool:
    """True when a check could not run, so the answer must not be cached as one that passed it."""
    return guard is not None and any(
        e["action"] == "error" for side in ("input", "output") for e in (guard.get(side) or {}).get("checks", ())
    )


def _refuse(rep: dict[str, Any], side: str, route: str, check: str, mode: str, what: str, reason: str | None = None,
            instead: str | None = None, **audit: Any) -> None:
    """A check that blocks found something: raise `GuardBlocked`, or in observe mode record it and return. `instead`:
    what was done to the text in observe mode, for the log."""
    if mode == "enforce":
        note(rep, check, mode, "block", **audit)
        _log_block(side, route, what, reason)
        raise GuardBlocked(INPUT_BLOCKED if side == "input" else OUTPUT_BLOCKED)
    note(rep, check, mode, "would_block", **audit)
    _log_block(side, route, what, reason, "would have blocked" + (f" (it {instead} the text)" if instead else ""))


def _add_counts(rep: dict[str, Any], counts: Mapping[Any, int]) -> None:
    acc = rep["pii"]
    for k, n in counts.items():
        acc[k] = acc.get(k, 0) + n


def _internal(message: str) -> HTTPError:
    log.error(message)
    return HTTPError(500, "internal", "internal error")


def _log_block(side: str, route: str, what: str, reason: str | None = None, verb: str = "blocked") -> None:
    if reason:
        try:
            reason = pii.redact(reason)[0]  # never log raw personal data from a guard's reason
        except Exception:  # noqa: BLE001  (a reason the scanner cannot handle is not logged)
            reason = "<not logged>"
        log.info("guard %s %s on %s: %s (reason: %s)", side, verb, route, what, reason)
    else:
        log.info("guard %s %s on %s: %s", side, verb, route, what)


def _no_decorators() -> None: ...


@dataclass(frozen=True, slots=True)
class GuardPlan:
    """A route's resolved guards plus what the hot path needs to know without looking inside them."""

    guards: RouteGuards
    input_active: bool  # the input side has a check to run before the cache lookup
    out_kinds: tuple[pii.PiiKind, ...]  # kinds the output stream masks or blocks ((): no PII stage)
    output_stream: bool  # the streamed output needs an OutputStream
    buffered: bool  # the output is checked complete (custom output guard, schema, blocking moderation)
    max_holdback: int
    version: str = ""  # a short hash of everything above, stored with every record
    egress: Any = None  # the EgressPolicy of a stream (without the leak check), or None
    in_blocks: bool = False  # input moderation can refuse the request, so it is awaited
    out_blocks: bool = False
    classifier: Any = field(default=None, compare=False)  # epigram.guard.classifier.Classifier, when one is configured

    @classmethod
    def build(cls, guards: RouteGuards, config: Config) -> GuardPlan:
        i, o = guards.input, guards.output
        input_active = bool(
            i.max_chars is not None or i.blocklist is not None or i.custom or (i.pii != "allow" and i.detectors)
            or i.hidden_text or i.injection != "off"
        )
        out_kinds = tuple(o.detectors) if o.pii != "allow" else ()
        cc = guards.classifier
        from epigram.runtime.cache import guard_version

        return cls(
            guards=guards,
            input_active=input_active,
            out_kinds=out_kinds,
            output_stream=bool(out_kinds or o.blocklist is not None or o.egress),
            buffered=bool(o.buffers or o.schema is not None),
            max_holdback=config.guard.max_holdback_bytes,
            version=guard_version(guards, config),
            egress=egress_policy(o) if o.egress else None,
            in_blocks=i.mode == "enforce" and any(a == "block" for _, a in i.moderation),
            out_blocks=o.mode == "enforce" and any(a == "block" for _, a in o.moderation),
            classifier=seams.Classifier(cc.format, thresholds=cc.thresholds or None, strict=cc.strict) if cc else None,
        )

    @classmethod
    def for_route(cls, spec: RouteSpec, config: Config) -> GuardPlan | None:
        """None for routes that are not guarded (plain, ``@embed``). Raises
        `epigram.conventions.guards.GuardOptionError` for bad decorator use (refused at startup by the app)."""
        from epigram.conventions.guards import route_guards

        guards = route_guards(spec, config, config.root)
        return None if guards is None else cls.build(guards, config)

    @classmethod
    def defaults(cls, config: Config) -> GuardPlan:
        """The ``[guard]`` defaults, for ``ctx.untrusted`` where no route guards apply (plain and ``@embed`` routes,
        jobs, the console)."""
        plan = cls.for_route(SimpleNamespace(kind="chat", handler=_no_decorators, options={}), config)  # type: ignore[arg-type]
        assert plan is not None
        return plan

    def stream(self, system: Callable[[], str | None] | None = None) -> OutputStream | None:
        """The guard of one streamed answer. `system()`: the system prompt sent so far, for the leak check."""
        if not self.output_stream:
            return None
        return OutputStream(self.guards.output, self.out_kinds, self.max_holdback, self.egress, system)


# ------------------------------------------------------------------ custom guards


async def run_custom(fns: tuple[Any, ...], texts: list[str], ctx: Context, rep: dict[str, Any], side: str,
                     route: str, mode: str = "enforce") -> list[str]:
    """Run custom guards in order over every text; a replacement replaces that text for the next guard. Records one
    action per guard in ``rep["custom"]`` (``ok``, ``replace``, ``block`` or ``would_block``). Raises `GuardBlocked`."""
    replaced = 0
    try:
        for fn in fns:
            label = getattr(fn, "__qualname__", None) or repr(fn)
            action = "ok"
            for idx, text in enumerate(texts):
                res = await fn(text, ctx)
                if type(res) is not GuardResult:
                    raise _internal(f"custom guard {label} returned {type(res).__name__}, not GuardResult")
                if not res.allowed:
                    action = "block" if mode == "enforce" else "would_block"
                    if mode == "enforce":
                        rep["custom"].append(action)
                    _refuse(rep, side, route, "custom", mode, f"custom guard {label}", res.reason)
                elif res.replacement is not None:
                    if not isinstance(res.replacement, str):
                        raise _internal(f"custom guard {label} returned a replacement that is not a str")
                    texts[idx] = res.replacement
                    replaced += 1
                    if action == "ok":
                        action = "replace"
            rep["custom"].append(action)
    except GuardBlocked:
        raise
    except Exception:
        failed(rep, "custom", mode)
        raise
    if fns:
        note(rep, "custom", mode, "pass", counts={"replaced": replaced} if replaced else None)
        if replaced and rep["action"] == "pass":
            rep["action"] = "replace"
    return texts


# ------------------------------------------------------------------ input


def is_long(texts: Sequence[str]) -> bool:
    return len(texts) * ITEM_CHARS >= THREAD_CHARS or sum(map(len, texts)) + len(texts) * ITEM_CHARS >= THREAD_CHARS


async def off_loop(big: bool, fn: Callable[..., Any], *args: Any) -> Any:
    """`fn(*args)`, in a worker thread when the text is long. Results and exceptions are the same either way."""
    return await asyncio.to_thread(fn, *args) if big else fn(*args)


def clean_texts(texts: Sequence[str]) -> tuple[list[str], dict[str, int]]:
    """The texts without hidden characters, and how many were removed by kind."""
    out: list[str] = []
    removed: dict[str, int] = {}
    clean = seams.clean
    if len(texts) > 8 and not clean("\n".join(texts))[1]:  # one call for all of them: usually nothing is hidden
        return list(texts), removed
    for t in texts:
        kept, counts = clean(t)
        out.append(kept)
        for k, c in counts.items():
            removed[k] = removed.get(k, 0) + c
    return out, removed


async def run_input(g: InputGuards, texts: list[str], ctx: Context, rep: dict[str, Any], route: str,
                    deep: int = 0) -> list[str]:
    """The input checks in plan order over ``texts`` (changed in place and returned). The last ``deep`` texts are the
    nested strings of a ``@predict`` input: they are cleaned and scanned for injection, and the other checks skip them.
    Raises `GuardBlocked`; any other exception is a scanner that failed."""
    n = len(texts) - deep
    mode = g.mode
    big = is_long(texts)
    check = "hidden_text"
    try:
        if g.hidden_text:
            t0 = _perf()
            texts[:], removed = await off_loop(big, clean_texts, texts)
            note(rep, check, mode, "strip" if removed else "pass", ms=(_perf() - t0) * 1000, counts=removed)
        if g.max_chars is not None:
            check = "max_chars"
            total = sum(len(t) for t in texts[:n])
            if total > g.max_chars:
                _refuse(rep, "input", route, check, mode, f"{total} characters, more than max_chars={g.max_chars}")
            else:
                note(rep, check, mode, "pass")
        if g.blocklist is not None:
            check = "blocklist"
            t0 = _perf()
            hits, weak = await off_loop(big, _blocklist_hits, g.blocklist, texts[:n])
            audit = {"ms": (_perf() - t0) * 1000, "counts": {k: c for k, c in (("hits", hits), ("weak", weak)) if c}}
            rep["blocklist"] = hits
            if hits:
                _refuse(rep, "input", route, check, mode, f"{hits} blocklist hit(s) ({g.blocklist.source})", **audit)
            else:
                note(rep, check, mode, "pass", **audit)
        if g.pii != "allow" and g.detectors:
            check = "pii"
            t0 = _perf()
            texts[:n], found = await off_loop(big, _redact_all, texts[:n], g.detectors)
            _add_counts(rep, found)
            _pii_result(rep, "input", route, g.pii, mode, dict(rep["pii"]), (_perf() - t0) * 1000)
        if g.injection != "off":
            check = "injection"
            imode = "enforce" if g.injection == "block" and mode == "enforce" else "observe"
            t0 = _perf()
            finding = await off_loop(big, seams.scan, texts)
            audit = {"rules": finding.rules, "score": finding.score, "version": seams.RULES_VERSION,
                     "ms": (_perf() - t0) * 1000}
            if finding.hit:
                _refuse(rep, "input", route, check, imode, f"injection rules {', '.join(finding.rules)}", **audit)
            else:
                note(rep, check, imode, "pass", **audit)
    except GuardBlocked:
        raise
    except Exception:
        failed(rep, check, mode)
        raise
    if g.custom:
        texts[:n] = await run_custom(g.custom, texts[:n], ctx, rep, "input", route, mode)
    return texts


def _redact_all(texts: list[str], kinds: Any) -> tuple[list[str], dict[Any, int]]:
    out: list[str] = []
    found: dict[Any, int] = {}
    for t in texts:
        kept, got = pii.redact(t, kinds) if t else (t, {})
        out.append(kept)
        if got:
            _merge(found, got)
    return out, found


def _blocklist_hits(bl: Any, texts: list[str]) -> tuple[int, int]:
    """(hits, weak hits). A text without a hit is scanned again in its canonical view, decoded parts included. What
    is found only by joining spaced letters or reading digits as letters is weak: it is counted and never blocks,
    because ordinary text such as a product code can look the same."""
    hits = weak = 0
    for t in texts:
        if not t:
            continue
        found = len(bl.scan(t))
        if not found:
            view = seams.canonical(t)
            found = sum(len(bl.scan(v)) for v in (view.text, *view.decoded))
            if not found and view.weak:
                weak += len(bl.scan(view.weak))
        hits += found
    return hits, weak


def _pii_result(rep: dict[str, Any], side: str, route: str, action: str, mode: str, counts: Mapping[Any, int],
                ms: float | None = None) -> None:
    """Audit (and, with ``pii="block"``, refuse) what the PII scan found; the text is already masked."""
    if counts and action == "block":
        _refuse(rep, side, route, "pii", mode, "personal data (" + ", ".join(sorted(counts)) + ")", instead="masked",
                ms=ms, counts=counts)
    else:
        note(rep, "pii", mode, "mask" if counts else "pass", ms=ms, counts=counts)


def predict_texts(value: Any) -> tuple[list[str], list[str]]:
    """Names and values of the top-level ``str`` fields of a pydantic model (``@predict`` input or output)."""
    names: list[str] = []
    texts: list[str] = []
    if isinstance(value, BaseModel):
        for k, v in value:
            if isinstance(v, str):
                names.append(k)
                texts.append(v)
    return names, texts


# ------------------------------------------------------------------ strings inside structured values

_ATOMS = frozenset({int, float, bool, type(None)})
_BYTES = (bytes, bytearray)
_MANY = (list, tuple, set, frozenset, deque)
_URLS = (AnyUrl, pydantic_core.Url, pydantic_core.MultiHostUrl)  # a URL field is a string in the JSON


def _bytes_text(value: bytes | bytearray) -> str | None:
    """Bytes that are text: UTF-8 without control characters. Anything else is data, and changing it would break it."""
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if "control" in seams.clean(text)[1] else text


def strings_of(value: Any, out: list[str]) -> list[str]:
    """Every string inside a value, in a fixed order: model fields, dict keys and values, list items, and what is text
    in another type (URLs, paths, bytes). Enum members are the developer's own words and are left out, as are files and
    tensors. What a client is sent goes through `JsonAnswer` instead."""
    if isinstance(value, str):
        if not isinstance(value, Enum):
            out.append(value)
    elif isinstance(value, (*_URLS, PurePath)):
        out.append(str(value))
    elif isinstance(value, _BYTES):
        if (text := _bytes_text(value)) is not None:
            out.append(text)
    elif isinstance(value, JsonAnswer):
        out.extend(value.texts())
    elif isinstance(value, BaseModel):
        for _, v in value:
            strings_of(v, out)
    elif isinstance(value, dict):
        for k, v in value.items():
            strings_of(k, out)
            strings_of(v, out)
    elif isinstance(value, _MANY):
        kinds = set(map(type, value))
        if kinds == {str}:
            out.extend(value)
        elif not kinds <= _ATOMS:
            for v in value:
                strings_of(v, out)
    elif is_dataclass(value) and not isinstance(value, (type, File, Tensor)):
        for f in fields(value):
            strings_of(getattr(value, f.name), out)
    return out


def with_strings(value: Any, new: Iterator[str]) -> Any:
    """``value`` with its strings replaced by ``new``, taken in the order of `strings_of`. Unchanged parts are kept
    as they are."""
    if isinstance(value, str):
        return value if isinstance(value, Enum) else next(new)
    if isinstance(value, _URLS):
        text = next(new)
        return value if text == str(value) else text
    if isinstance(value, PurePath):
        text = next(new)
        return value if text == str(value) else type(value)(text)
    if isinstance(value, _BYTES):
        before = _bytes_text(value)
        if before is None or (text := next(new)) == before:
            return value
        return type(value)(text.encode("utf-8", "surrogatepass"))
    if isinstance(value, BaseModel):
        changed = {}
        for k, v in value:
            got = with_strings(v, new)
            if got is not v and got != v:
                changed[k] = got
        return value.model_copy(update=changed) if changed else value
    if isinstance(value, dict):
        return {with_strings(k, new): with_strings(v, new) for k, v in value.items()}
    if isinstance(value, _MANY) and not _ATOMS.issuperset(map(type, value)):
        items = [with_strings(v, new) for v in value]
        if isinstance(value, deque):
            return type(value)(items, value.maxlen)
        return type(value)(*items) if hasattr(value, "_fields") else type(value)(items)  # a NamedTuple takes fields
    if is_dataclass(value) and not isinstance(value, (type, File, Tensor)):
        got = {f.name: with_strings(getattr(value, f.name), new) for f in fields(value)}
        changed = {k: v for k, v in got.items() if v != getattr(value, k)}
        return replace(value, **changed) if changed else value
    return value


def deep_strings(value: Any) -> list[str]:
    """The strings of a ``@predict`` input below its top-level ``str`` fields."""
    out: list[str] = []
    if isinstance(value, BaseModel):
        for _, v in value:
            if not isinstance(v, str):
                strings_of(v, out)
    return out


def with_deep_strings(value: BaseModel, new: Iterator[str]) -> BaseModel:
    changed = {k: with_strings(v, new) for k, v in value if not isinstance(v, str)}
    return value.model_copy(update=changed)


# ------------------------------------------------------------------ system messages from a client


@lru_cache(maxsize=1024)
def _may_hold_messages(kind: Any) -> bool:
    """Whether a parsed body of this type can hold a `Message`: a model class or a TypeAdapter. True when it is not
    known, for example because custom validation code runs."""
    schema = kind.core_schema if isinstance(kind, TypeAdapter) else getattr(kind, "__pydantic_core_schema__", None)
    if not isinstance(schema, dict):
        return True
    todo: list[Any] = [schema]
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            what, cls = node.get("type"), node.get("cls")
            if isinstance(what, str) and (what.startswith("function-") or what == "call"):
                return True
            if node.get("custom_init") or node.get("post_init") or (isinstance(cls, type) and issubclass(cls, Message)):
                return True
            todo += [v for k, v in node.items() if k not in ("metadata", "serialization") and isinstance(v, (dict, list, tuple))]
        else:
            todo += [v for v in node if isinstance(v, (dict, list, tuple))]
    return False


_LATE = type(TypeAdapter(Iterable[int]).validate_python([]))  # what pydantic makes of an `Iterable` field


@lru_cache(maxsize=1024)
def _may_be_late(kind: Any) -> bool:
    """Whether a type has an `Iterable` or `Generator` in it. True when it is not known."""
    todo: list[Any] = [kind.core_schema if isinstance(kind, TypeAdapter) else getattr(kind, "__pydantic_core_schema__", None)]
    if not isinstance(todo[0], dict):
        return True
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            if node.get("type") == "generator":
                return True
            node = [v for k, v in node.items() if k not in ("metadata", "serialization")]
        todo += [v for v in node if isinstance(v, (dict, list, tuple))]
    return False


def read_late(value: Any, kind: Any) -> Any:
    """A parsed body with every `Iterable` in it read into a list. pydantic checks the items of such a field only when
    somebody reads them, once: the checks of the body, the cache key and the record would see nothing, or take the
    items from the handler. Every path that parses a client's body calls this. `kind` as in `refuse_client_system`.
    Raises `ValidationError` for an item that does not match."""
    return _read(value) if _may_be_late(kind) else value


def _read(value: Any) -> Any:
    if type(value) in _LEAVES:
        return value
    if isinstance(value, _LATE):
        return [_read(v) for v in value]
    if isinstance(value, BaseModel):
        for own in (value.__dict__, value.__pydantic_extra__ or {}):
            for k, v in own.items():
                own[k] = _read(v)  # not setattr: it validates, or the model is frozen
    elif is_dataclass(value) and not isinstance(value, (type, File, Tensor)):
        for f in fields(value):
            v = getattr(value, f.name, None)
            if (new := _read(v)) is not v:
                object.__setattr__(value, f.name, new)
    elif isinstance(value, dict):
        for k, v in value.items():
            value[k] = _read(v)
    elif isinstance(value, (list, deque)):
        for i, v in enumerate(value):
            value[i] = _read(v)
    elif isinstance(value, tuple):
        new = [_read(v) for v in value]
        if any(a is not b for a, b in zip(new, value, strict=True)):
            return type(value)(*new) if hasattr(value, "_fields") else tuple(new)
    return value


_LEAVES = _ATOMS | {str, bytes}


def _system_at(value: Any) -> tuple[Any, ...] | None:
    """Where the first system message in a parsed body is. A field the client did not send has the developer's default,
    and that may be a system message."""
    items: Any = ()
    if isinstance(value, Message):
        return ("role",) if value.role == "system" else None
    if isinstance(value, BaseModel):
        sent = value.model_fields_set
        items = ((k, v) for k, v in value if k in sent)
    elif isinstance(value, dict):
        if not _LEAVES.issuperset(map(type, value.values())):
            items = value.items()
    elif isinstance(value, _MANY):
        if not _LEAVES.issuperset(map(type, value)):
            items = enumerate(value)
    elif is_dataclass(value) and not isinstance(value, (type, File, Tensor)):
        items = ((f.name, getattr(value, f.name)) for f in fields(value))
    for k, v in items:
        if type(v) not in _LEAVES and (at := _system_at(v)) is not None:
            return (k, *at)
    return None


def refuse_client_system(body: Any, kind: Any) -> None:
    """422 when a client sent a `Message` with the role ``system`` anywhere in the body. Every path that parses a
    client's body calls this, unless the route sets ``unsafe_client_system``. `kind`: the model class or TypeAdapter
    the body was parsed with; a body that cannot hold messages is not walked."""
    if _may_hold_messages(kind) and (at := _system_at(body)) is not None:
        raise HTTPError(422, "invalid_request",
                        f"{'.'.join(map(str, at))}: this route does not accept system messages from clients")


# ------------------------------------------------------------------ the JSON of an answer

# Values of these types are numbers, times or the developer's own words, and hold no text of a model or a client.
_NOT_TEXT = (Enum, date, clock, timedelta, Decimal, UUID)
WALK_LIMIT = 20_000  # values looked at on the event loop; a larger answer is walked in a worker thread


class _TooLarge(Exception):
    """The answer has more than WALK_LIMIT values."""


@lru_cache(maxsize=1024)
def _names_of(cls: type[BaseModel]) -> dict[str, str | None]:
    """The keys the JSON of a model can have because of its class, with the field behind each (None: computed)."""
    out: dict[str, str | None] = {}
    for name, info in cls.model_fields.items():
        out[name] = name
        if isinstance(info.serialization_alias, str):
            out[info.serialization_alias] = name
    for name, comp in cls.model_computed_fields.items():
        out.setdefault(name, None)
        if isinstance(comp.alias, str):
            out.setdefault(comp.alias, None)
    return out


def _is_not_text(value: Any, sent: str) -> bool:
    if not isinstance(value, _NOT_TEXT):
        return False
    try:
        return str(pydantic_core.to_jsonable_python(value)) == sent
    except Exception:  # noqa: BLE001  (an enum of anything: its JSON came from a custom serializer)
        return False


class JsonAnswer:
    """A validated model as the JSON a client is sent, and every text in it. Checks read and change this JSON, and it
    is what the response, the cache and the record get. So a type, a custom serializer or a computed field cannot
    carry text past the checks: what is not here is not sent.

    The Python value is only a hint about what the JSON shows: names of fields and members of enums (the developer's
    words), numbers and times, the base64 of a `File`. A hint counts only when the JSON agrees with it."""

    __slots__ = ("_binary", "_left", "_root", "_slots", "_value", "large")

    def __init__(self, value: BaseModel) -> None:
        self._value = value
        self._root: list[Any] = [value.model_dump(mode="json")]  # new lists and dicts, so they can be changed in place
        self._slots: list[tuple[Any, Any, bool]] = []  # (dict or list, key or index, the text is the key itself)
        self._binary: list[tuple[Any, Any, Any]] = []  # places of files and bytes, for the record
        self._left = WALK_LIMIT
        self.large = False

    @classmethod
    async def of(cls, value: BaseModel) -> JsonAnswer:
        self = cls(value)
        try:
            self._walk(value, self._root, 0)
        except _TooLarge:
            self.large = True
            await asyncio.to_thread(self._find)
        self.large = self.large or len(self._slots) * ITEM_CHARS >= THREAD_CHARS
        return self

    def _find(self) -> None:
        self._slots, self._binary, self._left = [], [], sys.maxsize
        self._walk(self._value, self._root, 0)

    def _walk(self, value: Any, holder: Any, key: Any) -> None:
        self._left -= 1
        if self._left < 0:
            raise _TooLarge
        data = holder[key]
        while isinstance(value, RootModel):
            value = value.root
        if isinstance(data, str):
            if isinstance(value, (*_BYTES, memoryview)):
                self._binary.append((holder, key, value))
            if not _is_not_text(value, data):
                self._slots.append((holder, key, False))
        elif isinstance(data, dict):
            self._walk_dict(value, holder, key, data)
        elif isinstance(data, list):
            kinds = set(map(type, data))
            if kinds <= _ATOMS:
                return
            same = isinstance(value, _MANY) and len(value) == len(data)
            if kinds == {str} and (not same or set(map(type, value)) == {str}):
                self._slots.extend((data, i, False) for i in range(len(data)))
                return
            for i, v in enumerate(value if same else [None] * len(data)):
                self._walk(v, data, i)

    def _walk_dict(self, value: Any, holder: Any, key: Any, data: dict[str, Any]) -> None:
        if isinstance(value, File):
            self._binary.append((holder, key, value))
            coded = data.get("data")
            for k in data:
                if k != "data" or not isinstance(coded, str) or coded != b64encode(value.data).decode("ascii"):
                    self._walk(None, data, k)
        elif isinstance(value, BaseModel):
            names, own, extra = _names_of(type(value)), value.__dict__, value.__pydantic_extra__ or {}
            for k in data:
                if k not in names:
                    self._slots.append((data, k, True))
                self._walk(own.get(names.get(k)) if k in names else extra.get(k), data, k)
        elif is_dataclass(value) and not isinstance(value, type):
            named = {f.name for f in fields(value)}
            for k in data:
                if k not in named:
                    self._slots.append((data, k, True))
                self._walk(getattr(value, k, None) if k in named else None, data, k)
        else:
            same = isinstance(value, Mapping) and len(value) == len(data)
            for k, (was, v) in zip(data, value.items() if same else [(None, None)] * len(data), strict=True):
                if not isinstance(was, (int, float)) and not _is_not_text(was, k):
                    self._slots.append((data, k, True))
                self._walk(v, data, k)

    @property
    def data(self) -> Any:
        return self._root[0]

    def model_dump(self, mode: str = "json") -> Any:
        """The JSON as it was sent: what the cache stores."""
        return self.data

    def texts(self) -> list[str]:
        return [key if is_key else holder[key] for holder, key, is_key in self._slots]

    def top(self) -> list[int]:
        """Which of the texts are values at the top level."""
        return [i for i, (holder, _, is_key) in enumerate(self._slots) if not is_key and (holder is self.data or holder is self._root)]

    def put(self, new: Sequence[str], at: Sequence[int] | None = None) -> None:
        """Replace the texts (or those with the numbers `at`)."""
        renamed: dict[int, tuple[dict[str, Any], dict[str, str]]] = {}
        for i, text in zip(range(len(self._slots)) if at is None else at, new, strict=True):
            holder, key, is_key = self._slots[i]
            if not is_key:
                holder[key] = text
            elif text != key:
                renamed.setdefault(id(holder), (holder, {}))[1][key] = text
        for holder, names in renamed.values():
            items = [(names.get(k, k), v) for k, v in holder.items()]
            holder.clear()
            holder.update(items)
        if renamed:
            self._find()

    def binary(self) -> list[list[str | int]]:
        """The paths in `data` of files and bytes, for `with_media`."""
        places = {(id(holder), key) for holder, key, _ in self._binary}
        out: list[list[str | int]] = []

        def find(holder: Any, key: Any, path: list[str | int]) -> None:
            if (id(holder), key) in places:
                out.append(path)
                return
            data = holder[key]
            if isinstance(data, (dict, list)):
                for k in data if isinstance(data, dict) else range(len(data)):
                    find(data, k, [*path, k])

        if places:
            find(self._root, 0, [])
        return out

    def recorded(self, store: Callable[[Any], Any]) -> Any:
        """`store(data)`, called while files and bytes are in their places, so that it can leave them out."""
        sent = [holder.get(key) if isinstance(holder, dict) else holder[key] for holder, key, _ in self._binary]
        try:
            for holder, key, value in self._binary:
                holder[key] = value
            return store(self.data)
        finally:
            for (holder, key, _), text in zip(self._binary, sent, strict=True):
                holder[key] = text


def with_media(data: Any, binary: Iterable[Sequence[str | int]]) -> Any:
    """The JSON of a cached answer with a `File` or bytes back at each path of `JsonAnswer.binary`, so that its record
    is made like that of the first answer. `data` is sent, so it stays as it is: what changes is copied."""
    root = [data]
    copies = {id(root)}
    for path in binary:
        holder: Any = root
        key: Any = 0
        for step in path:
            child = holder[key]
            if id(child) not in copies:
                child = holder[key] = child.copy()
                copies.add(id(child))
            holder, key = child, step
        try:
            coded = holder[key]
            holder[key] = File(b64decode(coded["data"], validate=True), coded["media_type"], coded.get("name"))
        except (KeyError, TypeError, ValueError):  # bytes, or a file with a JSON form of its own: no record of it
            holder[key] = b""
    return root[0]


# ------------------------------------------------------------------ output


def egress_policy(g: OutputGuards, leak: bool = False) -> Any:
    """What the egress scanner does. In observe mode a block becomes the strongest thing that lets the answer through:
    strip for images and links, observe for the leak check."""
    watch = g.mode == "observe"
    images, links = ("strip" if watch and a == "block" else a for a in (g.images, g.links))
    action = g.leak if leak else "off"
    return seams.EgressPolicy(images=images, links=links, hosts=g.link_hosts,
                              leak="observe" if watch and action == "block" else action)


def _note_egress(g: OutputGuards, rep: dict[str, Any], counts: Mapping[str, int], blocked: str | None) -> None:
    """Audit entries of the egress scanner. ``image`` and ``link`` count constructs with a host that is not listed.
    A link or image that is only observed is counted, not flagged: the stronger setting would strip it, not block."""
    for check, key, act in (("images", "image", g.images), ("links", "link", g.links)):
        if act == "allow":
            continue
        n = counts.get(key, 0)
        action = "pass"
        if blocked == check:
            action = "block"
        elif n and act == "strip":
            action = "strip"
        elif n and act == "block" and g.mode == "observe":
            action = "would_block"
        found = {k: c for k, c in ((key, n), (f"{key}_stripped", counts.get(f"{key}_stripped", 0))) if c}
        note(rep, check, "observe" if act == "observe" else g.mode, action, counts=found)
    if counts.get("control"):
        note(rep, "control", g.mode, "strip", counts={"control": counts["control"]})
    if g.leak != "off":
        run = counts.get("leak_run", 0)
        hit = run >= LEAK_WORDS
        note(rep, "leak", "observe" if g.leak == "observe" else g.mode,
             "block" if blocked == "leak" else "would_block" if hit else "pass",
             counts={"leak_run": run} if run else None)


def _merge(acc: dict[str, int], counts: Mapping[str, int]) -> None:
    for k, n in counts.items():
        acc[k] = max(acc.get(k, 0), n) if k == "leak_run" else acc.get(k, 0) + n


class _LeakStage:
    """The leak check of a stream: a second egress scanner that only looks for the system prompt. The prompt is known
    when the handler calls a model, and may change with the next call, so the scanner starts over when it does; the
    link scanner cannot do that without losing sight of a link that is still open."""

    __slots__ = ("_counts", "_policy", "_seen", "_stream", "_system")

    def __init__(self, action: str, system: Callable[[], str | None]) -> None:
        self._policy = seams.EgressPolicy(images="allow", links="allow", hosts=(), leak=action)
        self._system = system
        self._seen: str | None = None
        self._stream: Any = None
        self._counts: dict[str, int] = {}

    def feed(self, text: str) -> str:
        now = self._system()
        out = ""
        if now != self._seen:
            out = self._end()
            if self.blocked:
                return ""
            self._seen = now
            self._stream = seams.EgressStream(self._policy, now) if now else None
        return out + (self._stream.feed(text) if self._stream is not None else text)

    def _end(self) -> str:
        if self._stream is None:
            return ""
        out = self._stream.finish()
        _merge(self._counts, self._stream.counts())
        return out

    def finish(self) -> str:
        return self._end()

    @property
    def held_bytes(self) -> int:
        return self._stream.held_bytes if self._stream is not None else 0

    @property
    def blocked(self) -> str | None:
        return self._stream.blocked if self._stream is not None else None

    def counts(self) -> dict[str, int]:
        out = dict(self._counts)
        if self._stream is not None:
            _merge(out, {"leak_run": self._stream.counts().get("leak_run", 0)})
        return {k: n for k, n in out.items() if k == "leak_run"}


class OutputStream:
    """Guards one output stream: ``feed(text)`` returns what may be released now (already masked), ``finish()`` the
    rest. Raises `GuardBlocked` when a check blocks; held text is then never released. Not thread-safe; one per
    stream."""

    __slots__ = ("_bl", "_block_pii", "_eg", "_enforce", "_g", "_leak", "_pending", "_pii", "_s", "bl_hits", "blocked",
                 "failed", "feed", "held_max")

    def __init__(self, g: OutputGuards, kinds: tuple[pii.PiiKind, ...], max_holdback: int, egress: Any = None,
                 system: Callable[[], str | None] | None = None) -> None:
        self._g = g
        self._enforce = g.mode == "enforce"
        self._eg = seams.EgressStream(egress) if egress is not None else None
        leak = egress_policy(g, leak=True).leak if g.leak != "off" else "off"
        self._leak = _LeakStage(leak, system) if leak != "off" and system is not None else None
        self._pii = pii.PiiStream(kinds, max_holdback) if kinds else None
        self._s = self._pii._s if self._pii is not None else None  # the C++ stream: held_bytes, counts
        # The C++ stream with a hold cap: lookahead is at most max(max_holdback, 2 x longest phrase) bytes, so a
        # partial match followed by a long whitespace run cannot hold the stream back without bound. Past the cap the
        # oldest held text is released and matching goes on (a hit completed later still blocks). Feed returns
        # (start, end, phrase index) tuples; only their number is used here.
        self._bl = _core.BlocklistStream(g.blocklist._core, max_holdback) if g.blocklist is not None else None
        self._block_pii = g.pii == "block" and self._pii is not None and self._enforce
        self._pending = ""  # raw text the blocklist stage still holds
        self.blocked: str | None = None  # "blocklist", "pii", "images", "links" or "leak"
        self.failed: str | None = None  # the check that raised
        self.bl_hits = 0
        self.held_max = 0  # most bytes held at once (all stages)
        simple = self._bl is None and not self._block_pii and self._leak is None and self._s is not None
        if simple and self._eg is None:
            self.feed = self._feed_pii
        elif simple and "block" not in (egress.images, egress.links):
            self.feed = self._feed_plain
        else:
            self.feed = self._feed_full

    def _feed_pii(self, text: str) -> str:
        """Fast path: PII masking only."""
        s = self._s
        try:
            out = s.feed(text)
        except Exception:
            self.failed = "pii"
            raise
        h = s.held_bytes
        if h > self.held_max:  # noqa: PLR1730  (hot path: no max() call)
            self.held_max = h
        return out

    def _feed_plain(self, text: str) -> str:
        """The default: links, images and control codes, then PII masking. Nothing here can block."""
        eg, s = self._eg, self._s
        try:
            text = eg.feed(text)
        except Exception:
            self.failed = "links"
            raise
        try:
            out = s.feed(text) if text else ""
        except Exception:
            self.failed = "pii"
            raise
        h = eg.held_bytes + s.held_bytes
        if h > self.held_max:  # noqa: PLR1730  (hot path: no max() call)
            self.held_max = h
        return out

    def _block(self, why: str) -> GuardBlocked:
        self.blocked = why
        self._pending = ""
        return GuardBlocked(OUTPUT_BLOCKED)

    def _pii_check(self) -> None:
        if self._block_pii and any(self._s.counts):
            raise self._block("pii")

    def _hits(self, hits: list[Any]) -> None:
        if hits:
            self.bl_hits += len(hits)
            if self._enforce:
                raise self._block("blocklist")

    def _stage(self, stage: Any, text: str, end: bool) -> str:
        """One egress scanner over the text (and its end); raises when it blocks."""
        try:
            out = stage.feed(text) if text else ""
            if end and not stage.blocked:
                out += stage.finish()
        except Exception:
            self.failed = "links" if stage is self._eg else "leak"
            raise
        if stage.blocked:
            raise self._block(stage.blocked)
        return out

    def _feed_full(self, text: str, end: bool = False) -> str:
        try:
            return self._run_all(text, end)
        except GuardBlocked:
            raise
        except Exception:
            self.failed = self.failed or ("pii" if self._bl is None else "blocklist")
            raise

    def _run_all(self, text: str, end: bool) -> str:
        held = 0
        for stage in (self._eg, self._leak):
            if stage is not None:
                text = self._stage(stage, text, end)
                held += stage.held_bytes
        bl = self._bl
        if bl is not None:
            if text:
                self._hits(bl.feed(text))
            pending = self._pending + text
            if end:
                self._hits(bl.finish())
                safe, self._pending = pending, ""
            else:
                la = bl.lookahead
                if la <= 0:
                    safe, self._pending = pending, ""
                elif la >= len(pending):
                    safe, self._pending = "", pending
                else:
                    safe, self._pending = pending[:-la], pending[-la:]
                if self._pending:
                    held += len(self._pending.encode("utf-8", "surrogatepass"))
        else:
            safe = text
        if self._pii is None:
            out = safe
        else:
            out = self._s.feed(safe) if safe else ""
            if end:
                out += self._s.finish()
            self._pii_check()
            held += self._s.held_bytes if not end else 0
        self.held_max = max(self.held_max, held)
        return out

    def finish(self) -> str:
        return self._feed_full("", end=True)

    def report(self) -> dict[str, Any]:
        g, rep = self._g, new_report("output")
        if self._eg is not None:
            counts = dict(self._eg.counts())
            if self._leak is not None:
                counts.update(self._leak.counts())
            _note_egress(g, rep, counts, self.blocked)
        if self._bl is not None:
            rep["blocklist"] = self.bl_hits
            action = "block" if self.blocked == "blocklist" else "would_block" if self.bl_hits else "pass"
            note(rep, "blocklist", g.mode, action, counts={"hits": self.bl_hits} if self.bl_hits else None)
        if self._pii is not None and self.failed != "pii":
            rep["pii"] = found = self._pii.counts
            action = "pass"
            if found:
                action = "mask" if g.pii != "block" else "block" if self.blocked == "pii" else "would_block"
            note(rep, "pii", g.mode, action, counts=found)
        if self.failed is not None:
            failed(rep, self.failed, g.mode)
        return rep


def check_strings(g: OutputGuards, kinds: tuple[pii.PiiKind, ...], texts: list[str], rep: dict[str, Any], route: str,
                  system: str | None = None, egress: bool = True, counted: int = 0) -> list[str]:
    """Links, images, control codes and leak, then blocklist, then PII over complete texts; returns the texts that may
    be sent. Raises `GuardBlocked`. `counted`: blocklist hits already recorded for the same answer in another form."""
    out = list(texts)
    check, blocked = "links", None
    try:
        if g.egress and egress:
            policy = egress_policy(g, leak=True)
            counts: dict[str, int] = {}
            for idx, t in enumerate(out):
                if not t or (g.leak == "off" and t.isalnum()):  # no address, no control code
                    continue
                out[idx], scanner = seams.check_text(policy, t, system)
                _merge(counts, scanner.counts())
                if scanner.blocked:
                    blocked = scanner.blocked
                    break
            _note_egress(g, rep, counts, blocked)
            if blocked:
                _log_block("output", route, f"{blocked} not allowed" if blocked != "leak" else "text of the system prompt")
                raise GuardBlocked(OUTPUT_BLOCKED)
        if g.blocklist is not None:
            check = "blocklist"
            hits = sum(len(g.blocklist.scan(t)) for t in out if t)
            hits = max(hits - counted, 0)
            rep["blocklist"] += hits
            if hits:
                _refuse(rep, "output", route, check, g.mode, f"{hits} blocklist hit(s) ({g.blocklist.source})",
                        counts={"hits": hits})
            else:
                note(rep, check, g.mode, "pass")
        if kinds:
            check = "pii"
            out, found = _redact_all(out, kinds)
            _add_counts(rep, found)
            _pii_result(rep, "output", route, g.pii, g.mode, found)
    except GuardBlocked:
        raise
    except Exception:
        failed(rep, check, g.mode)
        raise
    return out


def check_complete(g: OutputGuards, kinds: tuple[pii.PiiKind, ...], text: str, rep: dict[str, Any], route: str,
                   system: str | None = None) -> str:
    """The built-in output checks over a complete answer (buffered routes); returns the text that may be sent. On a
    schema route the text is raw JSON, so only blocklist and PII run here and `check_json` does the rest."""
    return check_strings(g, kinds, [text], rep, route, system, egress=g.schema is None)[0]


def check_json(g: OutputGuards, kinds: tuple[pii.PiiKind, ...], text: str, rep: dict[str, Any], route: str,
               system: str | None = None, counted: int = 0) -> str:
    """The output checks over the string values (and keys) of a JSON answer; returns the answer. It is written again only when a check changed a string, or a key appears twice (the client may read the value that was
    not checked)."""
    twice = False

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal twice
        obj = dict(items)
        twice = twice or len(obj) != len(items)
        return obj

    data = json.loads(text, object_pairs_hook=pairs, strict=False)
    before = strings_of(data, [])
    after = check_strings(g, kinds, before, rep, route, system, counted=counted)
    if after != before:
        data = with_strings(data, iter(after))
    elif not twice:
        return text
    return json.dumps(data, ensure_ascii=False)


def schema_error(schema: type[BaseModel], text: str, finish_reason: str | None) -> tuple[BaseModel | None, str | None]:
    """Validate ``text`` against ``schema`` (`epigram.guard.schema.validate`): ``(model, None)`` or ``(None, error)``.
    A ``length`` finish is a failure (truncated JSON is never valid). The error never quotes the input."""
    if finish_reason == "length":
        return None, "the answer was cut off at the token limit"
    try:
        return validate(schema, text), None
    except SchemaError as exc:
        return None, str(exc)
