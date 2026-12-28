# Hexagonal Layout

Keep business logic in plain functions and put each external system behind a small interface, so you can test the logic without the system and change the system per environment.

This is a light form of hexagonal architecture, also called ports and adapters:

| Part | Folder | What it is |
|---|---|---|
| Entry point | `app/routes/`, `app/jobs/` | Receives a request and calls the domain |
| Domain | `app/domain/` | Business logic, plain Python functions |
| Port | `app/ports/<port>.py` | An interface to one external system |
| Adapter | `app/adapters/<port>/<impl>.py` | A class that implements the port |

The steps below build a refund endpoint this way. You need an Epigram project ([Quickstart](../getting-started/quickstart.md)). At the end you have a tested rule, an in-memory payment system for development, and a place for the real one. The `chat` template also holds a finished example: `POST /escalate` opens a helpdesk ticket through the `tickets` port.

## 1. Generate a port

```bash
epigram generate port payments
```

```text
Created app/ports/payments.py
Created app/adapters/payments/fake.py
Set [adapters] payments = "fake" in epigram.toml
```

You get the interface, an in-memory adapter for development and tests, and the setting that picks it. The command never overwrites a file, or a port that `epigram.toml` already sets. Add `--dry-run` to see the result without writing.

## 2. Say what the app needs

Replace the placeholder method in the port. A port is a `typing.Protocol`: method names and types, no code.

```python
# app/ports/payments.py
from typing import Protocol


class Payments(Protocol):
    async def refund(self, order_id: str, cents: int) -> str:
        """Refund an order and return the refund id."""
        ...
```

Give the fake the same method:

```python
# app/adapters/payments/fake.py
from epigram import service


@service
class FakePayments:
    def __init__(self) -> None:
        self.refunds: list[tuple[str, int]] = []

    async def refund(self, order_id: str, cents: int) -> str:
        self.refunds.append((order_id, cents))
        return f"R-{len(self.refunds)}"
```

An adapter matches the port by its methods. It does not inherit from the Protocol.

## 3. Write the business rule

The domain function takes the port as a parameter:

```python
# app/domain/refunds.py
from app.ports.payments import Payments

MAX_CENTS = 50_00


async def refund(payments: Payments, order_id: str, cents: int) -> str | None:
    """Refund small amounts. Return None when a person has to decide."""
    if cents > MAX_CENTS:
        return None
    return await payments.refund(order_id, cents)
```

## 4. Add the route

The route receives the chosen adapter by the type hint of the port and passes it on:

```python
# app/routes/refunds.py
from app.domain.refunds import refund
from app.ports.payments import Payments
from pydantic import BaseModel


class RefundRequest(BaseModel):
    order_id: str
    cents: int


async def post(req: RefundRequest, payments: Payments) -> dict:
    refund_id = await refund(payments, req.order_id, req.cents)
    return {"refund": refund_id, "needs_review": refund_id is None}
```

## 5. Test the rule and the route

The rule needs no app, only the fake:

```python
# tests/test_refunds.py
import pytest
from app.adapters.payments.fake import FakePayments
from app.domain.refunds import refund

pytestmark = pytest.mark.anyio


async def test_small_refund_is_paid():
    payments = FakePayments()
    assert await refund(payments, "A-1", 20_00) == "R-1"
    assert payments.refunds == [("A-1", 20_00)]


async def test_large_refund_needs_a_person():
    payments = FakePayments()
    assert await refund(payments, "A-1", 90_00) is None
    assert payments.refunds == []


async def test_refund_route(client):
    resp = await client.post("/refunds", json={"order_id": "A-1", "cents": 2000})
    assert resp.json() == {"refund": "R-1", "needs_review": False}
```

```bash
epigram test tests/test_refunds.py
```

```text
collected 3 items

tests/test_refunds.py ...                                                [100%]

============================== 3 passed in 0.12s ===============================
```

## 6. Add the real system

```bash
epigram generate adapter payments stripe
```

```text
Created app/adapters/payments/stripe.py  (pick it with [adapters] payments = "stripe" in epigram.toml)
```

The new class `StripePayments` has a stub for every method of the port. Fill them in with async calls (`httpx.AsyncClient` or the vendor's async SDK), and read credentials from the environment.

## 7. Choose it for production

```toml
[adapters]
payments = "fake"            # app/adapters/payments/fake.py

[profile.prod.adapters]
payments = "stripe"          # app/adapters/payments/stripe.py
```

`epigram dev` and the tests keep using the fake, and `epigram run` uses the real one. An environment variable can choose too: `EPIGRAM__ADAPTERS__PAYMENTS=stripe`. See [epigram.toml](../api-reference/configuration.md#adapters).

## Rules

1. **Ports are for external systems only:** payments, a CRM, email, a helpdesk. Everything else is a plain function in `app/domain/`.
2. **No port for models, cache, jobs, secrets or storage.** Epigram already has [its own ports](../architecture/overview.md#ports-epigram-provides) for those. Call models through `ctx.model` and `ctx.models[...]`.
3. **One file per adapter, one `@service` class per file.** An adapter has the same [scopes and lifecycle](services.md#scopes) as any service.
4. **Names are lowercase.** A port name is its file name: letters, digits and `_`.
5. **The domain does no I/O.** A file under `app/domain/` must not import an adapter, a route, `epigram.models`, `epigram.runtime`, a provider SDK, an HTTP client (`httpx`, `requests`, `aiohttp`) or storage (`epigram.storage`, `sqlite3`).

`epigram check` reports a break of the last rule as [F511](../api-reference/diagnostics.md#f511). It reports [F301](../api-reference/diagnostics.md#f301), which also stops startup, when a route or service needs a port and:

- the port has no entry in `[adapters]`,
- the chosen file does not exist, or
- the file does not hold exactly one `@service` class.

## Related

- [Services and Dependency Injection](services.md)
- [epigram check](epigram-check.md)
