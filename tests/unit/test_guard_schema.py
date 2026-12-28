"""`epigram.guard.schema` (decision R5): provider formats, the strict subset, the schema
description for local models, per-attempt options and validation. No provider is called."""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import httpx
import pytest
from epigram.config import ModelConfig, ProviderConfig, load_config
from epigram.conventions.discovery import discover
from epigram.conventions.guards import GuardOptionError, route_guards
from epigram.guard.grammar import compile_schema
from epigram.guard.schema import (
    FORMAT_OPT,
    SchemaError,
    call_opts,
    describe,
    instructions,
    json_schema,
    provider_format,
    strict_schema,
    validate,
)
from epigram.models.anthropic import AnthropicModel
from epigram.models.mock import MockModel
from epigram.models.openai_compat import OpenAICompatModel
from epigram.models.registry import ResolvedModel
from epigram.types import Message
from pydantic import BaseModel, Field


class Item(BaseModel):
    sku: str
    qty: int = Field(description="how many")


class Order(BaseModel):
    """An order."""

    status: str = Field(json_schema_extra={"enum": ["open", "closed"]})
    items: list[Item]
    note: str | None = None


class Closed(BaseModel):
    answer: str = Field(max_length=50)
    score: int = Field(ge=0, le=10)


CFG = ModelConfig(provider="openai", name="<model-id>")


def openai(flag: bool) -> OpenAICompatModel:
    return OpenAICompatModel("m", CFG, ProviderConfig(base_url="https://x.test/v1", structured_output=flag),
                             httpx.AsyncClient())


def anthropic(flag: bool) -> AnthropicModel:
    return AnthropicModel("c", CFG.model_copy(update={"provider": "anthropic"}),
                          ProviderConfig(structured_output=flag), httpx.AsyncClient())


def test_strict_schema_closes_objects_and_drops_unsupported():
    sent, strict = strict_schema(json_schema(Closed))
    assert strict is True and sent["additionalProperties"] is False
    assert sent["properties"]["answer"] == {"title": "Answer", "type": "string"}
    assert "minimum" not in sent["properties"]["score"] and "maximum" not in sent["properties"]["score"]
    sent, strict = strict_schema(json_schema(Order))  # `note` is optional: not OpenAI strict
    assert strict is False
    assert sent["$defs"]["Item"]["additionalProperties"] is False


def test_provider_format_needs_the_flag():
    s = json_schema(Closed)
    assert provider_format(openai(False), s) is None and provider_format(anthropic(False), s) is None
    fmt = provider_format(openai(True), s)
    assert fmt["response_format"]["json_schema"]["strict"] is True and fmt["response_format"]["json_schema"]["name"] == "Closed"
    assert provider_format(anthropic(True), s)["output_config"]["format"]["type"] == "json_schema"
    assert provider_format(MockModel("m", CFG.model_copy(update={"provider": "mock"})), s) is None
    chain = ResolvedModel(["a", "b"], [openai(True), anthropic(False)])
    assert "response_format" in provider_format(chain, s)  # a chain stands for its primary model


def test_describe_is_short_and_complete():
    text = describe(json_schema(Order))
    assert '"status": "open" | "closed"' in text
    assert '"items": [{"sku": string, "qty": integer /* how many */}]' in text
    assert '"note"?: string | null' in text
    assert len(describe({"type": "object", "properties": {f"f{i}": {"type": "string"} for i in range(500)}})) < 1700


def test_call_opts_per_model_kind():
    local = SimpleNamespace(config=SimpleNamespace(provider="local"))
    ls = json_schema(Order)
    o = call_opts(local, ls, {"system": "Be brief."})
    assert o["grammar"] == compile_schema(ls)  # constrained decoding
    assert o["system"].startswith("Be brief.\n\n") and '"sku": string' in o["system"]  # the model sees it
    assert call_opts(local, ls, {"grammar": "root ::= x"})["grammar"] == "root ::= x"
    s = json_schema(Closed)
    o = call_opts(openai(True), s, {})
    assert FORMAT_OPT in o and "system" not in o
    o = call_opts(openai(True), json_schema(Order), {})  # not strict: the schema is also in the prompt
    assert FORMAT_OPT in o and "JSON Schema" in o["system"]
    o = call_opts(openai(False), s, {})
    assert FORMAT_OPT not in o and o["system"] == instructions(s)


def test_private_format_option_not_accepted_from_callers():
    chain = ResolvedModel(["m"], [MockModel("m", CFG.model_copy(update={"provider": "mock"}))])

    async def run():
        await chain.complete([Message(role="user", content="hi")], _format={"x": 1})

    import asyncio

    with pytest.raises(TypeError, match="_format"):
        asyncio.run(run())


def test_validate_names_fields_never_values():
    assert validate(Closed, '{"answer": "ok", "score": 3}').score == 3
    with pytest.raises(SchemaError) as exc:
        validate(Closed, '{"answer": "secret-ish value", "score": 99}')
    assert "score" in str(exc.value) and "secret-ish" not in str(exc.value)
    with pytest.raises(SchemaError):
        validate(Closed, "not json")


ROUTE = """
from pydantic import BaseModel, Field
from epigram import Chat, Context, chat, guard, stream


class Answer(BaseModel):
    email: str = Field(pattern="^[a-z]+$")


@chat(model="{model}")
@guard.output(schema=Answer, on_fail="{on_fail}")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

TOML = """
[models.hosted]
provider = "mock"
price_in_per_mtok = 0
price_out_per_mtok = 0

[models.engine]
provider = "local"
path = "m.gguf"
price_in_per_mtok = 0
price_out_per_mtok = 0
"""


@pytest.mark.parametrize(("model", "on_fail", "f407"), [
    ("engine", "block", True), ("hosted", "fallback:engine", True), ("hosted", "retry:1", False)])
def test_f407_local_model_unsupported_schema_at_startup(tmp_path, model, on_fail, f407):
    (tmp_path / "epigram.toml").write_text(textwrap.dedent(TOML), encoding="utf-8")
    (tmp_path / "m.gguf").write_bytes(b"")
    routes = tmp_path / "app" / "routes"
    routes.mkdir(parents=True)
    (tmp_path / "app" / "__init__.py").touch()
    (routes / "__init__.py").touch()
    (routes / "chat.py").write_text(ROUTE.replace("{model}", model).replace("{on_fail}", on_fail), encoding="utf-8")
    config = load_config(tmp_path, "test", env={})
    (spec,) = discover(tmp_path).routes
    if f407:
        with pytest.raises(GuardOptionError) as exc:
            route_guards(spec, config, tmp_path)
        assert exc.value.code == "F407" and "/properties/email/pattern" in str(exc.value)
    else:
        assert route_guards(spec, config, tmp_path) is not None
