"""epigram: agent-first AI backend framework.

The public API is resolved lazily (PEP 562) so that `import epigram` stays cheap; each name is imported from its
defining module on first access. `TYPE_CHECKING` imports keep static tools and IDEs aware of every name.
"""

from __future__ import annotations

import importlib
import sys
import types
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from epigram._core import version
    from epigram.app import Epigram
    from epigram.config import Config
    from epigram.context import Context
    from epigram.conventions.di import service
    from epigram.decorators import cache, chat, embed, generate, policy, predict
    from epigram.errors import ConfigError, EpigramError, HTTPError, StartupError
    from epigram.guard import GuardResult, guard
    from epigram.jobs import Job, job
    from epigram.tools import tool
    from epigram.types import (
        Chat,
        Completion,
        Delta,
        EmbedRequest,
        File,
        FinishReason,
        Generate,
        Message,
        Prediction,
        Tensor,
        Usage,
        stream,
    )

__all__ = [
    "Chat",
    "Completion",
    "Config",
    "ConfigError",
    "Context",
    "Delta",
    "EmbedRequest",
    "Epigram",
    "EpigramError",
    "File",
    "FinishReason",
    "Generate",
    "GuardResult",
    "HTTPError",
    "Job",
    "Message",
    "Prediction",
    "StartupError",
    "Tensor",
    "Usage",
    "cache",
    "chat",
    "embed",
    "generate",
    "guard",
    "job",
    "policy",
    "predict",
    "service",
    "stream",
    "tool",
    "version",
]

_LAZY: dict[str, str] = {
    "version": "epigram._core",
    "Epigram": "epigram.app",
    "Config": "epigram.config",
    "Context": "epigram.context",
    "service": "epigram.conventions.di",
    "cache": "epigram.decorators",
    "chat": "epigram.decorators",
    "embed": "epigram.decorators",
    "generate": "epigram.decorators",
    "policy": "epigram.decorators",
    "predict": "epigram.decorators",
    "ConfigError": "epigram.errors",
    "EpigramError": "epigram.errors",
    "HTTPError": "epigram.errors",
    "StartupError": "epigram.errors",
    "GuardResult": "epigram.guard",
    "guard": "epigram.guard",
    "Job": "epigram.jobs",
    "job": "epigram.jobs",
    "Chat": "epigram.types",
    "Completion": "epigram.types",
    "Delta": "epigram.types",
    "EmbedRequest": "epigram.types",
    "File": "epigram.types",
    "Prediction": "epigram.types",
    "Tensor": "epigram.types",
    "FinishReason": "epigram.types",
    "Generate": "epigram.types",
    "Message": "epigram.types",
    "Usage": "epigram.types",
    "stream": "epigram.types",
    "tool": "epigram.tools",
}


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module 'epigram' has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


class _EpigramModule(types.ModuleType):
    """The `epigram` package module. Importing the subpackage `epigram.guard` would bind it as the attribute `epigram.guard`
    and hide the public `guard` namespace; that binding is skipped, so `epigram.guard`
    always resolves to the namespace through `__getattr__`. Import the subpackage's contents with
    ``from epigram.guard import ...`` or ``from epigram.guard.blocklist import ...``."""

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "guard" and isinstance(value, types.ModuleType):
            return
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _EpigramModule
