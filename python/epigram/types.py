"""Request and model types, including `Prediction`, `Tensor` and `File`."""

from __future__ import annotations

import array
import base64
import binascii
import hashlib
import math
import re
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

FinishReason = Literal["stop", "length", "content_filter", "error"]

# `stream[str]` reads naturally as a return annotation.
stream = AsyncIterator


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class Chat(BaseModel):
    messages: list[Message] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    stream: bool = True

    @property
    def last_user_text(self) -> str:
        for m in reversed(self.messages):
            if m.role == "user":
                return m.content
        return ""


class Generate(BaseModel):
    prompt: str = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    stream: bool = True


class EmbedRequest(BaseModel):
    input: list[str] = Field(min_length=1, max_length=256)


@dataclass(frozen=True, slots=True)
class Usage:
    tokens_in: int
    tokens_out: int
    estimated: bool = False
    tokens_cached: int = 0  # cache-read input tokens, part of tokens_in (decision R5)
    units: float = 0.0  # billable units of a per-unit priced model, e.g. images
    tokens_cache_write: int = 0  # input tokens written to the provider's prompt cache, part of tokens_in (decision R5)


@dataclass(frozen=True, slots=True)
class Delta:
    text: str = ""
    finish_reason: FinishReason | None = None
    usage: Usage | None = None


@dataclass(frozen=True, slots=True)
class Completion:
    text: str
    finish_reason: FinishReason
    usage: Usage
    model: str
    cost_usd: float


@dataclass(frozen=True, slots=True)
class Prediction:
    """The result of `Model.predict`."""

    output: Any
    usage: Usage
    model: str
    cost_usd: float


DType = Literal["float32", "int64", "int32", "bool"]
_FMT = {"float32": "f", "int64": "q", "int32": "i", "bool": "?"}
_SIZE = {"float32": 4, "int64": 8, "int32": 4, "bool": 1}


def _infer_shape(values: Any) -> tuple[int, ...]:
    shape: list[int] = []
    v = values
    while isinstance(v, (list, tuple)):
        shape.append(len(v))
        if not v:
            break
        v = v[0]
    return tuple(shape)


def _flatten(values: Any, shape: tuple[int, ...], depth: int, out: list[Any]) -> None:
    if depth == len(shape):
        if isinstance(values, (list, tuple)):
            raise ValueError("ragged nested list: every row must have the same length")
        out.append(values)
        return
    if not isinstance(values, (list, tuple)) or len(values) != shape[depth]:
        raise ValueError("ragged nested list: every row must have the same length")
    for x in values:
        _flatten(x, shape, depth + 1, out)


@dataclass(frozen=True, slots=True)
class Tensor:
    """A dense tensor: little-endian `data`, `shape` and `dtype`. No NumPy needed; `Tensor.of` also takes NumPy
    arrays when NumPy is installed."""

    data: bytes
    shape: tuple[int, ...]
    dtype: DType

    def __post_init__(self) -> None:
        if self.dtype not in _SIZE:
            raise ValueError(f"unsupported dtype {self.dtype!r}; supported: float32, int64, int32, bool")
        if any(d < 0 for d in self.shape):
            raise ValueError(f"negative dimension in shape {self.shape}")
        need = math.prod(self.shape) * _SIZE[self.dtype]
        if len(self.data) != need:
            raise ValueError(f"{len(self.data)} bytes, shape {self.shape} {self.dtype} needs {need}")

    @classmethod
    def of(cls, values: Any, dtype: str = "float32", shape: tuple[int, ...] | None = None) -> Tensor:
        """From nested lists, bytes (little-endian), `array.array`, or a NumPy array."""
        if dtype not in _SIZE:
            raise ValueError(f"unsupported dtype {dtype!r}; supported: float32, int64, int32, bool")
        if isinstance(values, Tensor):
            if values.dtype != dtype:
                raise ValueError(f"tensor has dtype {values.dtype}, expected {dtype}")
            if shape is None or tuple(shape) == values.shape:
                return values
            return cls(values.data, tuple(shape), dtype)  # type: ignore[arg-type]
        if isinstance(values, (bytes, bytearray, memoryview)):
            data = bytes(values)
            shp = tuple(shape) if shape is not None else (len(data) // _SIZE[dtype],)
            return cls(data, shp, dtype)  # type: ignore[arg-type]
        if hasattr(values, "__array_interface__") and hasattr(values, "astype"):  # NumPy, without importing it first
            import numpy as np

            arr = np.ascontiguousarray(values, dtype=np.dtype(dtype).newbyteorder("<"))
            return cls(arr.tobytes(), tuple(shape) if shape is not None else tuple(arr.shape), dtype)  # type: ignore[arg-type]
        if isinstance(values, array.array):
            values = values.tolist()
        shp = _infer_shape(values) if isinstance(values, (list, tuple)) else ()
        flat: list[Any] = []
        _flatten(values, shp, 0, flat)
        if shape is not None:
            if math.prod(shape) != len(flat):
                raise ValueError(f"{len(flat)} values do not fit shape {tuple(shape)}")
            shp = tuple(shape)
        try:
            data = struct.pack(f"<{len(flat)}{_FMT[dtype]}", *flat)
        except struct.error as exc:
            raise ValueError(f"values do not fit dtype {dtype}: {exc}") from None
        return cls(data, shp, dtype)  # type: ignore[arg-type]

    def tolist(self) -> list[Any]:
        n = math.prod(self.shape)
        flat = list(struct.unpack(f"<{n}{_FMT[self.dtype]}", self.data))
        if not self.shape:
            return flat[0]
        for d in reversed(self.shape[1:]):
            flat = [flat[i:i + d] for i in range(0, len(flat), d)] if d else [[] for _ in range(len(flat))]
        return flat


# RFC 9110 media types: type/subtype, then parameters. Short on purpose: it is a label, not a place for text.
_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
_MEDIA_TYPE = re.compile(
    r"((?:application|audio|chemical|font|haptics|image|message|model|multipart|text|video|x-[a-z0-9]{1,20})"
    r"/[a-z0-9][a-z0-9!#$&^_.+-]{0,99})"
    rf'(?:[ \t]*;[ \t]*{_TOKEN}=(?:{_TOKEN}|"[ !#-\[\]-~]*"))*[ \t]*;?',
    re.IGNORECASE,
)
MAX_MEDIA_TYPE = 255


def media_type_of(value: str) -> str | None:
    """The ``type/subtype`` of a media type in small letters, without parameters; None when it is not a valid one."""
    m = _MEDIA_TYPE.fullmatch(value) if len(value) <= MAX_MEDIA_TYPE else None
    return m[1].lower() if m is not None else None


def _file_from_json(value: dict[str, Any]) -> File:
    try:
        data = base64.b64decode(value["data"], validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("data is not valid base64") from None
    if media_type_of(value["media_type"]) is None:
        raise ValueError("media_type must be a type/subtype such as image/png, with optional parameters")
    return File(data=data, media_type=value["media_type"], name=value.get("name"))


def _file_to_json(f: File) -> dict[str, Any]:
    return {"data": base64.b64encode(f.data).decode("ascii"), "media_type": f.media_type, "name": f.name}


@dataclass(frozen=True, slots=True)
class File:
    """A media input: the raw request body of a `@predict(input=File)` route (with its `Content-Type`), or a
    base64 object `{"data": "<base64>", "media_type": "...", "name": "..."}` inside a JSON body. Records keep only
    the media type without its parameters, size and SHA-256 (`[storage] log_media = "meta"`), never the bytes."""

    data: bytes
    media_type: str
    name: str | None = None

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def __repr__(self) -> str:  # never the bytes
        return f"File(media_type={self.media_type!r}, size={len(self.data)}, name={self.name!r})"

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        from pydantic_core import core_schema as cs

        obj = cs.typed_dict_schema(
            {
                "data": cs.typed_dict_field(cs.str_schema()),
                "media_type": cs.typed_dict_field(cs.str_schema(min_length=1)),
                "name": cs.typed_dict_field(cs.nullable_schema(cs.str_schema()), required=False),
            },
            extra_behavior="forbid",
        )
        from_json = cs.no_info_after_validator_function(_file_from_json, obj)
        return cs.json_or_python_schema(
            json_schema=from_json,
            python_schema=cs.union_schema([cs.is_instance_schema(cls), from_json]),
            serialization=cs.plain_serializer_function_ser_schema(_file_to_json, when_used="json"),
        )
