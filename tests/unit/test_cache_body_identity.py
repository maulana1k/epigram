"""`body_identity`: two `@predict` bodies have the same identity only when a handler cannot tell them apart."""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from ipaddress import ip_address
from typing import Any

import pytest
from epigram.runtime.cache import NotKeyable, body_identity, request_key
from epigram.types import File, Tensor
from pydantic import AnyUrl, BaseModel, Field, SecretStr


class Color(Enum):
    RED = 1
    BLUE = 2


@dataclass
class Point:
    x: Any


class Box(BaseModel):
    model_config = {"arbitrary_types_allowed": True}
    v: Any = None


class Hidden(BaseModel):
    v: str = Field("", exclude=True)


def ident(value: Any) -> str:
    return json.dumps(body_identity(Box(v=value))[0], sort_keys=True)


VALUES = [
    None, 1, 1.0, True, "1", "None", b"1", [1], (1,), {1}, frozenset({1}), deque([1]), ["int", 1], {"1": 1}, {1: 1},
    [["builtins.int", 1]], Color.RED, Color.BLUE, Point(1), Point("1"), Box(v=1), Box(), Box(v=None),
    SecretStr("1"), SecretStr("2"), Decimal(1), Decimal("1.0"), datetime(2026, 1, 1), datetime(2026, 1, 1, tzinfo=UTC),
    AnyUrl("https://a:b@example.test/"), AnyUrl("https://a:c@example.test/"), ip_address("10.0.0.1"), "10.0.0.1",
    File(b"a", "image/png"), File(b"b", "image/png"), File(b"a", "image/gif"), File(b"a", "image/png", "n"),
    Tensor.of([1, 2]), Tensor.of([1, 2], "int32"), Tensor.of([[1, 2]]),
]


def test_different_values_have_different_identities():
    seen = [ident(v) for v in VALUES]
    assert len(set(seen)) == len(seen)


def test_order_of_sets_and_dicts_does_not_matter():
    assert ident({"a": 1, "b": 2}) == ident({"b": 2, "a": 1})
    assert ident({"x", "y", "z"}) == ident({"z", "y", "x"})


def test_only_hidden_values_make_the_key_private():
    assert body_identity(Box(v="plain"))[1] is False
    assert body_identity(Box(v=[{"a": SecretStr("s")}]))[1] is True
    assert body_identity(Hidden(v="s"))[1] is True
    body = body_identity(Box(v=1))[0]
    assert request_key(b"d", body) != request_key(b"d", body, True)


@pytest.mark.parametrize("value", [object(), iter([1]), lambda: 1, int])
def test_a_value_that_cannot_be_read_has_no_identity(value):
    with pytest.raises(NotKeyable):
        body_identity(Box(v=value))


def test_attributes_of_a_subclass_are_not_lost():
    class Tagged(list):
        pass

    value = Tagged([1])
    assert body_identity(Box(v=value))
    value.tag = "x"
    with pytest.raises(NotKeyable):
        body_identity(Box(v=value))
