"""Shared HTTP and SSE helpers for hosted adapters."""

from __future__ import annotations

import ipaddress
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from epigram.byok import Secret, redact
from epigram.config import ProviderConfig
from epigram.errors import HTTPError, UpstreamError

if TYPE_CHECKING:
    import httpx

# The tenant key for the model call in progress (BYOK, decision A3). `ResolvedModel` gets it through
# `epigram.byok.resolve_key` and sets it only while the adapter itself runs (each `__anext__` of a stream, each awaited
# `complete`/`embed`), so it never stays visible to handler code or to another model's call in the same task.
_TENANT_KEY: ContextVar[Secret | None] = ContextVar("epigram_tenant_key", default=None)


@contextmanager
def using_key(secret: Secret | None) -> Iterator[None]:
    """Make `secret` the key `api_key()` returns inside the block (None: the provider's env key)."""
    token = _TENANT_KEY.set(secret)
    try:
        yield
    finally:
        try:
            _TENANT_KEY.reset(token)
        except ValueError:  # closed from another context (generator finalizer): clear instead
            _TENANT_KEY.set(None)


def retryable_status(status: int) -> bool:
    return status == 429 or status >= 500


def api_key(provider: ProviderConfig) -> str | None:
    """The key for the call in progress: the tenant key set by `using_key`, else `providers.<p>.api_key_env`."""
    tenant = _TENANT_KEY.get()
    if tenant is not None and tenant.reveal():
        return tenant.reveal()
    if not provider.api_key_env:
        return None
    key = os.environ.get(provider.api_key_env)
    if not key:
        raise UpstreamError(f"environment variable {provider.api_key_env} is not set", retryable=False)
    return key


ERROR_BODY_CHARS = 300  # of the upstream error body kept in the exception and the server log


def error_body_excerpt(raw: bytes) -> str:
    """The start of an upstream error body, safe for the exception message and the log. An upstream may echo the
    request in its error body: the tenant key is masked (`epigram.byok.redact`), then personal data and secrets (every
    `epigram.pii` detector). Redaction runs before the cut, so a value is never half-kept. If the scanner fails, the
    body is dropped."""
    from epigram import pii

    text = redact(raw[: ERROR_BODY_CHARS * 16].decode("utf-8", "replace"), _TENANT_KEY.get())
    try:
        text, _ = pii.redact(text)
    except Exception:  # noqa: BLE001  (never log an unredacted body)
        return "[error body dropped: could not be redacted]"
    return text[:ERROR_BODY_CHARS]


async def error_from_response(resp: httpx.Response, before_first_token: bool = True) -> UpstreamError:
    body = error_body_excerpt(await resp.aread())
    return UpstreamError(
        f"upstream returned HTTP {resp.status_code}: {body}",
        retryable=retryable_status(resp.status_code),
        before_first_token=before_first_token,
    )


@asynccontextmanager
async def open_stream(
    http: httpx.AsyncClient, url: str, *, json: object, headers: dict[str, str], timeout: float
) -> AsyncIterator[httpx.Response]:
    """POST and yield a 2xx streaming response; transport failures and error statuses become UpstreamError."""
    import httpx

    try:
        async with http.stream("POST", url, json=json, headers=headers, timeout=timeout) as resp:
            if resp.status_code >= 400:
                raise await error_from_response(resp)
            yield resp
    except httpx.HTTPError as exc:
        raise UpstreamError(f"upstream request failed: {type(exc).__name__}: {exc}", retryable=True) from exc


async def iter_sse(resp: httpx.Response) -> AsyncIterator[tuple[str, str]]:
    """Yield (event, data) per server-sent event. `event` is "message" when absent."""
    event = "message"
    data: list[str] = []
    async for raw in resp.aiter_lines():
        line = raw.rstrip("\r")
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
        elif line.startswith(":"):
            continue
        else:
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "event":
                event = value
            elif field == "data":
                data.append(value)
    if data:
        yield event, "\n".join(data)


# Hosted-call gate for tests (decision R5). `epigram.testing` arms it (its pytest plugin, loaded by `epigram test`, and
# `running_app`); an armed app gives its model HTTP client a `HostedGateTransport` (`_client.py`). While `allowed` is
# False every model request to a host that is not a loopback address fails with F606 before anything is sent, so a test
# cannot spend money by accident. Process-wide on purpose: tests run one at a time, and the app may be started before
# the test that decides. Production never arms it.
class _Gate:
    armed = False
    allowed = True


HOSTED_GATE = _Gate()


class HostedCallBlocked(HTTPError):
    """F606: a hosted model call made during a test that has not opted in. 503 `upstream_unavailable` when it
    reaches a response; not retryable, so no fallback model is tried in its place."""

    def __init__(self, url: httpx.URL):
        super().__init__(
            503, "upstream_unavailable",
            f"F606: hosted model call to {url.scheme}://{url.host} blocked during tests (it could cost money); replace "
            "the model with mock_model(...), or opt in with @pytest.mark.allow_hosted (running_app(..., "
            "allow_hosted=True) outside pytest)",
        )


def is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


@contextmanager
def hosted_calls(allowed: bool) -> Iterator[None]:
    """Arm the gate and set whether hosted calls are allowed inside the block; restores the previous state."""
    prev = (HOSTED_GATE.armed, HOSTED_GATE.allowed)
    HOSTED_GATE.armed, HOSTED_GATE.allowed = True, allowed
    try:
        yield
    finally:
        HOSTED_GATE.armed, HOSTED_GATE.allowed = prev
