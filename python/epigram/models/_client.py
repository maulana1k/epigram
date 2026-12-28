"""The app's HTTP client for model providers. Apart from `_http`, because this module loads `httpx`: the app imports it at
startup when a hosted model is configured, so an app without one never loads `httpx`."""

from __future__ import annotations

import httpx

from epigram.models._http import HOSTED_GATE, HostedCallBlocked, is_loopback


class HostedGateTransport(httpx.AsyncBaseTransport):
    """Wraps the real transport; refuses non-loopback requests while `HOSTED_GATE.allowed` is False."""

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None):
        self.inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not HOSTED_GATE.allowed and not is_loopback(request.url.host):
            raise HostedCallBlocked(request.url)
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def model_http_client() -> httpx.AsyncClient:
    """The app's client for model providers: gated while `epigram.testing` has armed the gate."""
    return httpx.AsyncClient(transport=HostedGateTransport()) if HOSTED_GATE.armed else httpx.AsyncClient()
