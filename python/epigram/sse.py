"""Server-sent events helpers."""

from __future__ import annotations

import json
from collections.abc import AsyncIterable, Mapping
from typing import Any

from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

SSE_HEADERS: dict[str, str] = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
SSE_MEDIA_TYPE = "text/event-stream"

# Built once: json.dumps with non-default options builds a new encoder on every call.
_encode = json.JSONEncoder(separators=(",", ":"), ensure_ascii=False).encode
_DELTA_HEAD = b'event: delta\ndata: {"text":'
# What `_encode` does for a str with ensure_ascii=False (the C function when available), without the method layers.
_encode_str = json.encoder.encode_basestring


def format_event(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {_encode(data)}\n\n".encode()


def delta_event(text: str) -> bytes:
    """`format_event("delta", {"text": text})`, byte for byte, without building a dict."""
    return _DELTA_HEAD + _encode_str(text).encode() + b"}\n\n"


class SSEResponse(StreamingResponse):
    def __init__(
        self,
        content: AsyncIterable[bytes],
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        background: BackgroundTask | None = None,
    ):
        merged = dict(SSE_HEADERS)
        merged.update(headers or {})
        super().__init__(
            content,
            status_code=status_code,
            headers=merged,
            media_type=SSE_MEDIA_TYPE,
            background=background,
        )
