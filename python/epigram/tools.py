"""Tools: functions a model may ask for during an agent run (decisions A34, A38).

A tool file in ``app/tools/`` defines one or more tools::

    # app/tools/orders.py
    from epigram import Context, tool


    @tool(writes=False, timeout="5s")
    async def find_order(order_id: str, ctx: Context) -> dict:
        \"\"\"Look up one order by its id. Use it when the user asks where an order is.\"\"\"
        ...

The function name is the tool name and the docstring is what the model reads. The model fills in the parameters, except
`Context`, ``@service`` classes, ports and `Config`: those are injected as in a route handler.

This module is imported by tool files, so it stays light (decision A16). ``epigram.conventions.tools`` checks the options.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

__all__ = ["TOOL_ATTR", "tool"]

# Contract with discovery (epigram.conventions.tools): @tool sets this attribute to {"writes", "timeout"}, unchecked.
TOOL_ATTR = "__epigram_tool__"

F = TypeVar("F", bound=Callable[..., Any])


def tool(*, writes: bool, timeout: str = "10s") -> Callable[[F], F]:
    """Mark an ``async`` function in ``app/tools/`` as a tool a model may call.

    ``writes`` says whether the tool changes data: a call of one that does waits for a person's approval. It has no
    default. ``timeout`` is the longest one call may take, such as ``"10s"`` or ``"2m"``."""

    def deco(fn: F) -> F:
        setattr(fn, TOOL_ATTR, {"writes": writes, "timeout": timeout})
        return fn

    return deco


if not TYPE_CHECKING:
    _declared = tool

    @functools.wraps(_declared)  # the declared signature stays the one that tools and the API manifest see
    def tool(*args, **options):
        # A forgotten `writes` is not raised here: a route that imports the tool would then report the error as its own.
        # Discovery reports it with the file and line of the tool.
        if len(args) == 1 and callable(args[0]) and not options:
            return _declared(writes=None)(args[0])
        return _declared(*args, **{"writes": None, **options})
