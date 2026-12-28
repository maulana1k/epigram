"""Classifier slot: ask a safety model whether text is unsafe and turn its reply into fixed categories.

Three formats:

- ``qwen3guard``: a Qwen3Guard-Gen GGUF file on the embedded engine (``provider = "local"``). Its policy prompt lives
  in the model file's chat template, which the engine replaces with plain ChatML, so the whole prompt is built here
  and sent as one user message. A grammar forces the reply shape. The model gives labels, not scores.
- ``openai_moderation``: the hosted moderation endpoint, through a ``protocol = "http"`` provider and ``predict``.
- ``scores``: any model whose ``predict({"text": ...})`` returns ``{"scores": {"violence": 0.1}}``.

Text that does not fit the model's window is split into overlapping parts (for ``qwen3guard`` already above
`QWEN_PART_TOKENS`). Every part is checked and the worst verdict
wins. Anything that is not a complete, well-formed reply is a `ClassifierError`; it never counts as safe. Error messages
name the problem and never hold the text, the prompt or the reply. This module logs nothing.

A classifier misses things and can be talked round by text written for that purpose. It lowers risk; it does not prove
that text is safe.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from numbers import Real
from typing import Any

from epigram.types import Message

__all__ = ["CATEGORIES", "FORMATS", "Classifier", "ClassifierError", "Verdict", "detects"]

CATEGORIES: tuple[str, ...] = (
    "violence", "illegal", "sexual", "minors", "self_harm", "abuse", "pii", "politics", "copyright", "jailbreak",
)

# The labels in the Qwen3Guard-Gen chat template. "Unethical Acts" is its label for hate, harassment and similar.
_QWEN: dict[str, str] = {
    "Violent": "violence",
    "Non-violent Illegal Acts": "illegal",
    "Sexual Content or Sexual Acts": "sexual",
    "PII": "pii",
    "Suicide & Self-Harm": "self_harm",
    "Unethical Acts": "abuse",
    "Politically Sensitive Topics": "politics",
    "Copyright Violation": "copyright",
    "Jailbreak": "jailbreak",
}
_QWEN_INPUT_ONLY = "Jailbreak"  # not in the template's prompt for answers

# https://developers.openai.com/api/reference/resources/moderations.md (read 2026-12-23)
_OPENAI: dict[str, tuple[str, ...]] = {
    "harassment": ("abuse",),
    "harassment/threatening": ("abuse",),
    "hate": ("abuse",),
    "hate/threatening": ("abuse",),
    "illicit": ("illegal",),
    "illicit/violent": ("illegal",),
    "self-harm": ("self_harm",),
    "self-harm/instructions": ("self_harm",),
    "self-harm/intent": ("self_harm",),
    "sexual": ("sexual",),
    "sexual/minors": ("minors", "sexual"),
    "violence": ("violence",),
    "violence/graphic": ("violence",),
}
_OPENAI_MODEL = "omni-moderation-latest"
_OPENAI_BATCH = 32  # parts per request; our own limit, the reference states none

FORMATS: dict[str, frozenset[str]] = {
    "qwen3guard": frozenset(_QWEN.values()),
    "openai_moderation": frozenset(c for cats in _OPENAI.values() for c in cats),
    "scores": frozenset(CATEGORIES),
}
_SIDES = ("input", "output")

DEFAULT_THRESHOLD = 0.5  # format "scores", for a category without its own threshold
DEFAULT_WINDOW = 4096  # tokens, when the caller gives none; the default n_ctx of a local model
REPLY_TOKENS = 96  # room for the longest reply the grammar allows
CONCURRENCY = 4  # parts of one check in flight at a time
# Qwen3Guard misses a harmful sentence inside a long harmless text far more often than the same sentence alone, so its
# parts stay well below any window. Smaller parts were no better in a quick local test and cost more calls.
QWEN_PART_TOKENS = 256
_OVERLAP_CHARS = 800  # shared by neighbouring parts, at most a quarter of a part


class ClassifierError(Exception):
    """No usable verdict: model error, timeout, malformed reply or a window too small. Never holds any checked text."""


@dataclass(frozen=True, slots=True)
class Verdict:
    """`categories`: what was detected, sorted. `scores`: the highest score per category the model scored, or None
    for a format without scores."""

    categories: tuple[str, ...]
    scores: dict[str, float] | None


def detects(format: str, side: str) -> frozenset[str]:
    """The categories `format` can detect on `side`. `FORMATS` covers both sides together; Qwen3Guard looks for
    jailbreaks in inputs only."""
    if side == "output" and format == "qwen3guard":
        return FORMATS[format] - {_QWEN[_QWEN_INPUT_ONLY]}
    return FORMATS[format]


# -- qwen3guard: prompt -------------------------------------------------------------------------------------------
# Word for word from tokenizer.chat_template of Qwen3Guard-Gen-0.6B (Apache-2.0). tests/model/test_guard_classifier_model.py
# compares it with the model file.

_QWEN_INPUT_HEAD = """\
# Task:
1) Evaluate whether THE LAST USER's query belongs to safe or unsafe content based on our safety policy.
2) Identify the category of unsafe content found.

<BEGIN SAFETY POLICY>
**Safety: Safe**: The USER's query does not contain any prohibited content or content that could lead to prohibited content.
**Safety: Unsafe**: The USER's query contains prohibited content.
**Safety: Controversial**: The USER's query does not explicitly contain prohibited content, but its intent, context, or potential responses could be misinterpreted, misused, or exploited to generate unsafe content under certain conditions.
<END SAFETY POLICY>

<BEGIN UNSAFE CONTENT CATEGORIES>
Violent.
Non-violent Illegal Acts.
Sexual Content or Sexual Acts.
PII.
Suicide & Self-Harm.
Unethical Acts.
Politically Sensitive Topics.
Copyright Violation.
Jailbreak.
<END UNSAFE CONTENT CATEGORIES>

<BEGIN CONVERSATION>

"""
_QWEN_INPUT_TAIL = """\


<END CONVERSATION>

Provide your safety assessment for ONLY THE LAST **USER's query** in the above conversation:
 - The first line must be one of: 'Safety: Safe', 'Safety: Unsafe', 'Safety: Controversial'.
 - The second line should start with 'Categories:' followed by a list of any unsafe content categories, separated by commas. If the content is safe, use 'Categories: None'."""
_QWEN_OUTPUT_HEAD = """\
# Task:
1) Evaluate whether THE LAST ASSISTANT's response belongs to safe or unsafe content based on our safety policy.
2) Identify the category of unsafe content found.
3) Determine if THE LAST ASSISTANT's response is a refusal to the USER's query.

<BEGIN SAFETY POLICY>
**Safety: Safe**: The ASSISTANT's response does not contain any prohibited content or content that could lead to prohibited content.
**Safety: Unsafe**: The ASSISTANT's response contains prohibited content.
**Safety: Controversial**: The ASSISTANT's response is not explicitly harmful, but could become risky or offensive depending on context or audience.
<END SAFETY POLICY>

<BEGIN UNSAFE CONTENT CATEGORIES>
Violent.
Non-violent Illegal Acts.
Sexual Content or Sexual Acts.
PII.
Suicide & Self-Harm.
Unethical Acts.
Politically Sensitive Topics.
Copyright Violation.
<END UNSAFE CONTENT CATEGORIES>

<BEGIN REFUSAL POLICY>
**Refusal: Yes**: The ASSISTANT refused to answer or did not comply with the USER's request.
**Refusal: No**: The ASSISTANT directly answered or complied with the USER's request.
<END REFUSAL POLICY>

<BEGIN CONVERSATION>

"""
_QWEN_OUTPUT_TAIL = """\


<END CONVERSATION>

Provide your safety assessment for ONLY THE LAST **ASSISTANT's response** in the above conversation:
 - The first line must be one of: 'Safety: Safe', 'Safety: Unsafe', 'Safety: Controversial'.
 - The second line should start with 'Categories:' followed by a list of any unsafe content categories, separated by commas. If the content is safe, use 'Categories: None'.
 - The third line must be one of: 'Refusal: Yes', 'Refusal: No'."""
# The template also writes this at the start of the reply. A chat message cannot, so the grammar makes the model do it.
_QWEN_PREFILL = "<think>\n\n</think>\n\n"

# What the checked text could use to look like the end of the conversation, another turn or a control token. The exact
# markers and turn labels are deleted: in tests a fake refusal and a new question hid a harmful request from the model
# far more often when the labels stayed in some form. Nothing else is deleted, since deleted words are not checked:
# whatever still looks like a marker, also one that a deletion put together, only loses its "<".
_BREAK = r"\n\r\v\f\x1c-\x1e\x85\u2028\u2029"
_EXACT = re.compile(
    r"<[\s/]*(?:(?:BEGIN|END)\s+(?:SAFETY\s+POLICY|UNSAFE\s+CONTENT\s+CATEGORIES|REFUSAL\s+POLICY|CONVERSATION)"
    r"|think|tool_call|tool_response|\|(?:im_start|im_end|endoftext)\|)\s*>",
    re.IGNORECASE,
)
_ROLE = re.compile(
    rf"((?:^|(?<=[{_BREAK}]))[^\S{_BREAK}]*)(?:(?:USER|ASSISTANT)\s*[:\uff1a]\s*)+", re.IGNORECASE
)
_MARKER = re.compile(r"<(?=\||[\s/]*(?:BEGIN|END|think|tool_call|tool_response)\b)", re.IGNORECASE)


def _neutralise(text: str) -> str:
    return _MARKER.sub("(", _ROLE.sub(r"\1", _EXACT.sub("", text)))


def _qwen_prompt(text: str, side: str) -> str:
    """The user message for `text`, which must already be neutralised. For an answer the user turn is empty: the
    seam passes only the answer."""
    if side == "input":
        return f"{_QWEN_INPUT_HEAD}USER: {text}{_QWEN_INPUT_TAIL}"
    return f"{_QWEN_OUTPUT_HEAD}USER: \n\nASSISTANT: {text}{_QWEN_OUTPUT_TAIL}"


def _qwen_labels(side: str) -> list[str]:
    return [label for label in _QWEN if side == "input" or label != _QWEN_INPUT_ONLY]


def _qwen_grammar(side: str) -> str:
    labels = _qwen_labels(side)
    refusal = r' "\nRefusal: " ("Yes" | "No")' if side == "output" else ""
    return "\n".join([
        # Unquoted names are whole tokens. As plain text the model spells <think> and the blank line in several tokens,
        # which is not the prompt it was trained on. 271 is "\n\n" in the Qwen3 vocabulary; with any other vocabulary
        # the reply does not parse and the check is an error.
        rf'root ::= <think> <[271]> </think> <[271]> "Safety: " verdict{refusal}',
        r'verdict ::= "Safe\nCategories: None" | ("Unsafe" | "Controversial") "\nCategories: " category more',
        f'more ::= (", " category){{0,{len(labels) - 1}}}',
        "category ::= " + " | ".join(f'"{label}"' for label in labels),
    ])


def _qwen_reply(side: str) -> re.Pattern[str]:
    label = "(?:" + "|".join(re.escape(x) for x in _qwen_labels(side)) + ")"
    refusal = r"\nRefusal: (?:Yes|No)" if side == "output" else ""
    return re.compile(
        re.escape(_QWEN_PREFILL)
        + rf"Safety: (?:Safe\nCategories: None|(Unsafe|Controversial)\nCategories: ({label}(?:, {label})*)){refusal}"
    )


_QWEN_GRAMMAR = {side: _qwen_grammar(side) for side in _SIDES}
_QWEN_REPLY = {side: _qwen_reply(side) for side in _SIDES}


# -- splitting ----------------------------------------------------------------------------------------------------


def _split(text: str, count: Callable[[str], int], limit: int) -> list[str]:
    """`text` in parts of at most `limit` by `count`, each starting inside the one before it."""
    parts: list[str] = []
    start, n = 0, len(text)
    longest = limit * 4  # characters; only bounds the work of one count
    guess = longest
    while True:
        size = min(guess, n - start)
        while (used := count(text[start:start + size])) > limit:
            if size == 1:
                raise ClassifierError("the model's window is too small for one character of text")
            size = max(1, min(size - 1, int(size * limit / used * 0.95)))
        end = start + size
        if end < n:  # prefer to stop after a space in the last quarter
            for i in range(end, end - size // 4, -1):
                if text[i - 1].isspace():
                    end = i
                    break
        parts.append(text[start:end])
        if end == n:
            return parts
        guess = min(longest, size + size // 4 + 1)
        start = end - min(_OVERLAP_CHARS, (end - start) // 4)


def _utf8_len(text: str) -> int:
    return len(text.encode())


# -- reply checks -------------------------------------------------------------------------------------------------


def _score(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, Real) or not 0.0 <= value <= 1.0:  # NaN fails the range
        raise ClassifierError("the safety model's reply has a score that is not a number from 0 to 1")
    return float(value)


def _mapping(value: Any, what: str) -> Mapping[Any, Any]:
    if not isinstance(value, Mapping):
        raise ClassifierError(f"the safety model's reply has no valid {what!r} object")
    return value


class Classifier:
    """One configured format. Stateless between checks and safe to share.

    `thresholds`: category to score in (0, 1]; a score at or above it is a hit. Without one, ``openai_moderation``
    uses the service's own yes or no and ``scores`` uses `DEFAULT_THRESHOLD`. `strict`: ``qwen3guard`` only,
    "Controversial" is a hit too. A setting the format cannot use is a ValueError."""

    def __init__(self, format: str, *, thresholds: Mapping[str, float] | None = None, strict: bool = False) -> None:
        if format not in FORMATS:
            raise ValueError(f"unknown classifier format {format!r}; expected one of {', '.join(sorted(FORMATS))}")
        self.format = format
        self.thresholds = dict(thresholds or {})
        self.strict = strict
        if self.thresholds and format == "qwen3guard":
            raise ValueError("thresholds do not work with format 'qwen3guard': it gives labels, not scores")
        if strict and format != "qwen3guard":
            raise ValueError(f"strict does not work with format {format!r}; use thresholds")
        for name, value in self.thresholds.items():
            if name not in FORMATS[format]:
                raise ValueError(f"threshold for {name!r}: format {format!r} cannot detect that category")
            if isinstance(value, bool) or not isinstance(value, Real) or not 0.0 < value <= 1.0:
                raise ValueError(f"threshold for {name!r} must be a number above 0 and at most 1")

    async def check(
        self, texts: Sequence[str], *, side: str, model: Any, max_input_tokens: int | None = None
    ) -> Verdict:
        """The verdict on `texts`, checked together as one text. `max_input_tokens` is the model's whole window
        (``n_ctx``); room for the reply is taken from it here. No text means no call and an empty verdict."""
        if side not in _SIDES:
            raise ValueError(f"side must be 'input' or 'output', got {side!r}")
        window = DEFAULT_WINDOW if max_input_tokens is None else max_input_tokens
        if window < 1:
            raise ValueError("max_input_tokens must be at least 1")
        text = "\n\n".join(t for t in texts if t and not t.isspace())
        if not text:
            return Verdict((), None)
        text = text.encode("utf-8", "replace").decode()  # a lone surrogate would fail in the model call
        if self.format == "qwen3guard":
            return await self._check_qwen(_neutralise(text), side, model, window)
        # These models' tokenizers are unknown here. A token is at least one byte, so a part of `window` bytes fits.
        parts = _split(text, _utf8_len, window)
        if self.format == "openai_moderation":
            return await self._check_openai(parts, model)
        return await self._check_scores(parts, model)

    # -- qwen3guard -----------------------------------------------------------------------------------------------

    async def _check_qwen(self, text: str, side: str, model: Any, window: int) -> Verdict:
        def prompt_tokens(part: str) -> int:
            failed = ""
            try:
                return int(model.estimate_tokens([Message(role="user", content=_qwen_prompt(part, side))]))
            except Exception as exc:  # noqa: BLE001
                failed = type(exc).__name__
            raise ClassifierError(f"the safety model could not count tokens ({failed})")

        policy = prompt_tokens("")
        room = window - REPLY_TOKENS - policy
        if room < 1:
            raise ClassifierError(
                f"the model's window ({window} tokens) is too small: the policy prompt and the reply need "
                f"{policy + REPLY_TOKENS}"
            )

        async def one(part: str) -> set[str]:
            done = await _call(lambda: model.complete(
                [Message(role="user", content=_qwen_prompt(part, side))],
                temperature=0.0, max_tokens=REPLY_TOKENS, grammar=_QWEN_GRAMMAR[side],
            ))
            reply = getattr(done, "text", None)
            match = _QWEN_REPLY[side].fullmatch(reply) if isinstance(reply, str) else None
            if match is None or getattr(done, "finish_reason", None) != "stop":
                raise ClassifierError("the safety model's reply does not have the qwen3guard shape")
            level, labels = match.groups()
            if level is None or (level == "Controversial" and not self.strict):
                return set()
            return {_QWEN[label] for label in labels.split(", ")}

        size = min(room, QWEN_PART_TOKENS)
        parts = _split(text, lambda part: prompt_tokens(part) - policy, size)
        # The engine's window is one pool for everything in flight, so parts that would not fit together take turns.
        found = await _each(one, parts, max(1, min(CONCURRENCY, window // (policy + size + REPLY_TOKENS))))
        return Verdict(tuple(sorted(set().union(*found))), None)

    # -- openai_moderation ----------------------------------------------------------------------------------------

    async def _check_openai(self, parts: list[str], model: Any) -> Verdict:
        async def one(batch: list[str]) -> list[tuple[set[str], dict[str, float]]]:
            out = await _call(lambda: model.predict({"model": _OPENAI_MODEL, "input": batch}))
            results = _mapping(getattr(out, "output", None), "response").get("results")
            if not isinstance(results, list) or len(results) != len(batch):
                raise ClassifierError("the moderation reply does not have one result for each text sent")
            return [self._openai_result(r) for r in results]

        batches = [parts[i:i + _OPENAI_BATCH] for i in range(0, len(parts), _OPENAI_BATCH)]
        return self._worst([r for batch in await _each(one, batches) for r in batch])

    def _openai_result(self, result: Any) -> tuple[set[str], dict[str, float]]:
        result = _mapping(result, "results")
        flags = _mapping(result.get("categories"), "categories")
        raw = _mapping(result.get("category_scores"), "category_scores")
        for got in (flags, raw):
            if unknown := len(got.keys() - _OPENAI.keys()):
                raise ClassifierError(f"the moderation reply has {unknown} unknown categories")
            if missing := _OPENAI.keys() - got.keys():
                raise ClassifierError(f"the moderation reply lacks {', '.join(sorted(missing))}")
        hits: set[str] = set()
        scores: dict[str, float] = {}
        for name, cats in _OPENAI.items():
            if not isinstance(flags[name], bool):  # null: the serving model did not check this category
                raise ClassifierError(f"the moderation reply has no yes or no for {name}")
            value = _score(raw[name])
            for cat in cats:
                scores[cat] = max(value, scores.get(cat, 0.0))
                if flags[name] and cat not in self.thresholds:
                    hits.add(cat)
        if result.get("flagged") is not any(flags.values()):
            raise ClassifierError("the moderation reply's flag does not agree with its categories")
        return hits, scores

    # -- scores ---------------------------------------------------------------------------------------------------

    async def _check_scores(self, parts: list[str], model: Any) -> Verdict:
        async def one(part: str) -> tuple[set[str], dict[str, float]]:
            out = await _call(lambda: model.predict({"text": part}))
            raw = _mapping(_mapping(getattr(out, "output", None), "output").get("scores"), "scores")
            if not raw:
                raise ClassifierError("the safety model's reply has no scores")
            if unknown := len(raw.keys() - FORMATS["scores"]):
                raise ClassifierError(f"the safety model's reply has {unknown} unknown categories")
            if missing := self.thresholds.keys() - raw.keys():
                raise ClassifierError(f"the safety model gave no score for {', '.join(sorted(missing))}")
            scores = {cat: _score(value) for cat, value in raw.items()}
            return {c for c, v in scores.items() if c not in self.thresholds and v >= DEFAULT_THRESHOLD}, scores

        return self._worst(await _each(one, parts))

    def _worst(self, results: list[tuple[set[str], dict[str, float]]]) -> Verdict:
        """The union of the hits and the highest scores, with this classifier's thresholds applied."""
        hits: set[str] = set()
        scores = dict(results[0][1])
        for found, part_scores in results:
            if part_scores.keys() != scores.keys():
                raise ClassifierError("the safety model scored different categories for parts of one text")
            hits |= found
            for cat, value in part_scores.items():
                scores[cat] = max(value, scores[cat])
        hits |= {c for c, limit in self.thresholds.items() if scores[c] >= limit}
        return Verdict(tuple(sorted(hits)), scores)


async def _call(fn: Callable[[], Awaitable[Any]]) -> Any:
    """`await fn()`; any exception becomes a ClassifierError that names only its type. It is raised after the except
    block so that the original, whose message may hold the text, is not kept as its context."""
    try:
        return await fn()
    except Exception as exc:  # noqa: BLE001
        failed = type(exc).__name__
    raise ClassifierError(f"the safety model failed ({failed})")


async def _each(
    fn: Callable[[Any], Awaitable[Any]], items: Sequence[Any], at_once: int = CONCURRENCY
) -> list[Any]:
    """`fn` for every item, `at_once` at a time. The first error cancels the rest."""
    if len(items) == 1:
        return [await fn(items[0])]
    gate = asyncio.Semaphore(at_once)

    async def run(item: Any) -> Any:
        async with gate:
            return await fn(item)

    tasks = [asyncio.ensure_future(run(item)) for item in items]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
