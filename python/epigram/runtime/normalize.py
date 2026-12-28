"""Handler return-value normalization.

Handlers may return an async iterator of `Delta` or `str`, a `Completion`, or a `str`. The pipeline calls
`is_stream`, then `to_deltas` for streaming responses or `to_completion` for JSON responses.
Anything else is a bug in the handler: HTTP 500 `internal`, logged with the handler name.

A `@predict` handler returns an instance of its `output` model, a `Prediction` whose `output` is
validated against that model (the generic HTTP adapter returns the provider's JSON unchanged), or a value the output
model validates (a dict). `to_output` does that check.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

from pydantic import BaseModel, ValidationError

from epigram.config import ModelConfig
from epigram.errors import HTTPError
from epigram.models.base import collect, cost_usd
from epigram.types import Completion, Delta, Prediction, Usage

log = logging.getLogger("epigram.runtime")


def _bad(handler: str, what: str) -> HTTPError:
    log.error("handler %s returned an unsupported value: %s", handler, what)
    return HTTPError(500, "internal", "internal error")


def is_stream(result: Any) -> bool:
    return hasattr(result, "__aiter__")


async def to_deltas(result: Any, *, handler: str) -> AsyncIterator[Delta]:
    """Normalize any supported return value to a stream of `Delta`."""
    if isinstance(result, str):
        yield Delta(text=result, finish_reason="stop")
    elif isinstance(result, Completion):
        yield Delta(text=result.text, finish_reason=result.finish_reason, usage=result.usage)
    elif is_stream(result):
        async for item in result:
            if isinstance(item, Delta):
                yield item
            elif isinstance(item, str):
                yield Delta(text=item)
            else:
                raise _bad(handler, f"stream item of type {type(item).__name__}")
    else:
        raise _bad(handler, f"return type {type(result).__name__}")


async def to_completion(result: Any, *, handler: str, model: str, cfg: ModelConfig) -> Completion:
    """Normalize any supported return value to a `Completion` (usage is estimated when the handler gave none)."""
    if isinstance(result, Completion):
        return result
    if isinstance(result, str):
        usage = Usage(tokens_in=0, tokens_out=0, estimated=True)
        return Completion(text=result, finish_reason="stop", usage=usage, model=model, cost_usd=cost_usd(cfg, usage))
    if is_stream(result):
        return await collect(to_deltas(result, handler=handler), model, cfg)
    raise _bad(handler, f"return type {type(result).__name__}")


def to_output(result: Any, output: type[BaseModel], *, handler: str) -> BaseModel:
    """Normalize a `@predict` handler's return value to an instance of the route's `output` model."""
    value = result.output if isinstance(result, Prediction) else result
    if isinstance(value, output):
        return value
    if isinstance(value, BaseModel):
        value = value.model_dump()
    try:
        return output.model_validate(value)
    except ValidationError as exc:
        # Locations and messages only: never the values, which may hold personal data.
        parts = [
            f"{'.'.join(str(x) for x in e['loc']) or '<root>'}: {e['msg']}"
            for e in exc.errors(include_input=False, include_url=False)
        ]
        raise _bad(handler, f"output that does not match {output.__name__} ({'; '.join(parts)})") from None
