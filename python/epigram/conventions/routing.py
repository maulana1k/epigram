"""File-based routing rules."""

from __future__ import annotations

from pathlib import Path

HTTP_METHODS = ("get", "post", "put", "patch", "delete")


def path_for(file: Path, routes_dir: Path) -> str:
    """URL path for a route file. ``[x]`` becomes ``{x}``; ``index`` maps to its parent; root is ``/``."""
    rel = Path(file).relative_to(routes_dir).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "index":
        parts.pop()
    segs = []
    for p in parts:
        if p.startswith("[") and p.endswith("]") and len(p) > 2:
            p = "{" + p[1:-1] + "}"
        segs.append(p)
    return "/" + "/".join(segs)


def is_route_file(file: Path) -> bool:
    """True for ``.py`` files with no path segment starting with ``_`` or ``.``.

    Pass a path relative to the routes directory; every segment of the given path is checked.
    """
    file = Path(file)
    if file.suffix != ".py":
        return False
    return not any(seg.startswith(("_", ".")) for seg in file.parts)
