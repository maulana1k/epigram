"""Constrained decoding on the local engine (model-gated, see conftest.py).

200 seeded generations over 10 schemas, run 8 at a time so constrained sequences share batches: every output released
with a `stop` finish validates against its pydantic model. A `length` finish is a schema failure by definition (the
pipeline reports it as `schema_failed`); every grammar here is finite and shorter than `max_tokens`, so none is
expected.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from epigram.config import ModelConfig
from epigram.errors import HTTPError
from epigram.guard.grammar import compile_schema
from epigram.models.local import LocalModel
from epigram.types import Message
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Sentiment(Strict):
    label: Literal["positive", "neutral", "negative"]
    confidence: float


class Person(Strict):
    name: str = Field(max_length=24)
    age: int
    email_opt_in: bool


class Address(Strict):
    street: str = Field(max_length=32)
    city: str = Field(max_length=20)
    postcode: str | None = Field(default=None, max_length=8)


class Order(Strict):
    order_id: int
    items: list[Annotated[str, Field(max_length=20)]] = Field(max_length=3)
    total: float
    shipping: Address


class Ticket(Strict):
    title: str = Field(max_length=40)
    priority: Literal[1, 2, 3]
    tags: list[Literal["billing", "bug", "feature", "account"]] = Field(min_length=1, max_length=2)
    assignee: str | None = Field(default=None, max_length=16)


class Weather(Strict):
    city: str = Field(max_length=20)
    temperature_c: float
    raining: bool
    forecast: list[Literal["sun", "cloud", "rain", "snow"]] = Field(max_length=3)


class Product(Strict):
    sku: str = Field(max_length=12)
    price: float
    in_stock: bool
    discount: float | None = None


class Summary(Strict):
    headline: str = Field(max_length=48)
    bullet_points: list[Annotated[str, Field(max_length=60)]] = Field(min_length=1, max_length=3)


class Meeting(Strict):
    topic: str = Field(max_length=32)
    attendees: list[Person] = Field(max_length=2)
    online: bool = True


class Flags(Strict):
    spam: bool
    abusive: bool
    language: Literal["en", "id", "other"]
    note: None = None


CASES: list[tuple[type[BaseModel], str]] = [
    (Sentiment, "Classify the sentiment of: 'The delivery was late but the support team was lovely.'"),
    (Person, "Extract the person: 'Hi, I'm Dewi, 29, and yes please send me the newsletter.'"),
    (Address, "Extract the address: 'Ship it to Jalan Sudirman 12, Jakarta, postcode 10220.'"),
    (Order, "Create an order record for two notebooks and a pen, total 12.50, shipped to Main Street 1, Bandung."),
    (Ticket, "Create a support ticket: 'I was charged twice for my subscription this month.'"),
    (Weather, "Describe the weather in Surabaya: hot, 33 degrees, no rain, sunny then cloudy."),
    (Product, "Describe a product: a blue mug, code MUG-01, costs 7.99, available now."),
    (Summary, "Summarize: 'The team shipped the new billing page, fixed two bugs and planned the next sprint.'"),
    (Meeting, "Record a meeting about the roadmap with Ana (34, opted in) and Budi (41, not opted in), online."),
    (Flags, "Moderate this message: 'Buy cheap watches now!!! Click here.'"),
]
SEEDS_PER_CASE = 20
MAX_TOKENS = 512


def _messages(model: type[BaseModel], task: str) -> list[Message]:
    keys = ", ".join(model.model_fields)
    return [Message(role="system", content="You answer with one JSON object and nothing else."),
            Message(role="user", content=f"{task}\nKeys: {keys}.")]


def test_never_invalid_200_generations(test_model):
    async def main():
        cfg = ModelConfig(provider="local", path=test_model, price_in_per_mtok=0, price_out_per_mtok=0, max_seqs=8,
                          n_ctx=4096)
        m = LocalModel("local", cfg)
        await m.start()
        sem = asyncio.Semaphore(8)
        grammars = {model: compile_schema(model.model_json_schema()) for model, _ in CASES}

        async def one(model: type[BaseModel], task: str, seed: int) -> tuple[str, str, str]:
            async with sem:
                comp = await m.complete(_messages(model, task), grammar=grammars[model], temperature=0.8,
                                        top_k=40, top_p=0.95, seed=seed, max_tokens=MAX_TOKENS)
            return model.__name__, comp.finish_reason, comp.text

        try:
            jobs = [one(model, task, 1000 * i + s) for i, (model, task) in enumerate(CASES)
                    for s in range(SEEDS_PER_CASE)]
            results = await asyncio.gather(*jobs)
            # A grammar that does not parse is refused at submit (422), never silently unconstrained.
            try:
                await m.complete(_messages(Person, "x"), grammar="root ::= (", max_tokens=8)
                raise AssertionError("an unparsable grammar was accepted")
            except HTTPError as exc:
                assert exc.status == 422
        finally:
            await m.aclose()
        return results

    results = asyncio.run(main())
    by_name = {model.__name__: model for model, _ in CASES}
    released = invalid = schema_failed = 0
    failures = []
    for name, finish, text in results:
        if finish == "length":
            schema_failed += 1  # truncated output is never released
            failures.append((name, finish, text))
            continue
        assert finish == "stop", (name, finish)
        released += 1
        try:
            by_name[name].model_validate_json(text)
        except ValidationError as exc:
            invalid += 1
            failures.append((name, str(exc).splitlines()[0], text))
    print(f"\n  constrained generations: {len(results)}, released {released}, invalid {invalid}, "
          f"length (schema_failed) {schema_failed}")
    for name, _, text in results[::SEEDS_PER_CASE]:
        print(f"  {name}: {text}")
    assert len(results) == len(CASES) * SEEDS_PER_CASE == 200
    assert invalid == 0, failures[:5]
    assert schema_failed == 0, failures[:5]
