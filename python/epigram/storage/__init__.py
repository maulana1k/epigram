"""Storage behind interfaces (seam C2).

Layout of `[storage].path` (relative paths resolve against the project root):

    <data_dir>/metadata.db    SqliteStore (MetadataStore)
    <data_dir>/events/        EvlogSink (EventSink), evlog segments
    <data_dir>/dev-key.txt    dev profile admin key, mode 0600
    <data_dir>/dev-recorder.db    dev profile only: what the dev recorder keeps for Studio (`dev_sqlite`), mode 0600
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from epigram.config import Config

DB_FILE = "metadata.db"
EVENTS_DIR = "events"
DEV_KEY_FILE = "dev-key.txt"
SEGMENT_BYTES = 64 << 20  # 64 MiB segments


def data_dir(config: Config) -> Path:
    path = Path(config.storage.path)
    return path if path.is_absolute() else Path(config.root) / path


def db_path(config: Config) -> Path:
    return data_dir(config) / DB_FILE


def events_dir(config: Config) -> Path:
    return data_dir(config) / EVENTS_DIR
