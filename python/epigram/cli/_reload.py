"""The reloader of `epigram dev`: restarts the server when the project's code, prompts or `epigram.toml` change.

uvicorn's own reloader without `watchfiles` compares only files it has already seen, so a new route file would
answer 404 until another file is saved. This one compares the whole set of files, so added and deleted files count.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from socket import socket
from typing import TYPE_CHECKING

from uvicorn.supervisors.basereload import BaseReload

if TYPE_CHECKING:
    from uvicorn import Config

Snapshot = dict[Path, tuple[int, int]]


def snapshot(root: Path) -> Snapshot:
    """Modification time and size of every file whose change needs a restart."""
    out: Snapshot = {}
    for path in (root / "epigram.toml", *(root / "app").rglob("*.py"), *(root / "prompts").rglob("*")):
        try:
            if path.is_file():
                st = path.stat()
                out[path] = (st.st_mtime_ns, st.st_size)
        except OSError:  # deleted while we looked: the next look sees it gone
            continue
    return out


def changed(old: Snapshot, new: Snapshot) -> list[Path]:
    """Files added, deleted or modified between two snapshots."""
    return sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p))


class ProjectReload(BaseReload):
    def __init__(
        self, config: Config, target: Callable[[list[socket] | None], None], sockets: list[socket], root: Path
    ) -> None:
        super().__init__(config, target, sockets)
        self.reloader_name = "epigram"
        self.root = root
        self.seen = snapshot(root)  # taken before the server starts, so a change during startup counts

    def should_restart(self) -> list[Path] | None:
        self.pause()
        now = snapshot(self.root)
        paths = changed(self.seen, now)
        self.seen = now
        return paths or None
