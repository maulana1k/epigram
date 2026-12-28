"""The JSON API of epigram Studio, one module per area.

To add an area, add a module here with `routes(app)` that returns its `Endpoint`s. It is found by its file: nothing else
lists it. An area never builds a Starlette route itself: `epigram.studio.routes` does, and puts the access checks around
every endpoint, so a new one cannot miss them.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import TYPE_CHECKING

from epigram.studio.api._common import Endpoint

if TYPE_CHECKING:
    from epigram.app import Epigram


def endpoints(app: Epigram) -> list[Endpoint]:
    """The endpoints of every area, in the order of the module names. A name that starts with `_` is not an area."""
    areas = sorted(m.name for m in pkgutil.iter_modules(__path__) if not m.name.startswith("_"))
    return [e for name in areas for e in importlib.import_module(f"{__name__}.{name}").routes(app)]
