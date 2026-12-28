"""Observability: request traces (``epigram.observe.trace``) and opt-in OTLP export (``epigram.observe.otlp``).

Only the trace types are imported here, so ``from epigram.observe import Trace`` stays light (route files import
``Context``, which imports this package; decision A16). The OTLP exporter is imported by the app only when enabled.
"""

from epigram.observe.trace import SpanHandle, Trace

__all__ = ["SpanHandle", "Trace"]
