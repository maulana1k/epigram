"""Generic hosted AI API adapter for ``protocol = "http"`` providers.

One request per ``predict`` call: a JSON body (``request = "json"``) or the raw bytes of a ``File``
(``request = "raw"``), sent to ``<base_url><endpoint>``. The response must be JSON; it is returned unchanged as
``Prediction.output`` (the route validates it against its output schema; there is no mapping language). Usage units
for per-unit pricing come from the dotted path ``units_field`` in the response.

Errors map to ``UpstreamError``: 429 and 5xx and transport failures and timeouts are retryable, other 4xx and a
non-JSON body are not. The key (env or BYOK, through ``models/_http.api_key``) is never put in an exception message.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from epigram.byok import Secret, redact
from epigram.config import ModelConfig, ProviderConfig
from epigram.errors import UpstreamError
from epigram.models._http import api_key, error_from_response
from epigram.models.base import cost_usd
from epigram.types import File, Prediction, Usage


def dotted_get(data: Any, path: str) -> Any:
    """Follow ``a.b.0.c`` through dicts and lists; None when any step is missing."""
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
        if cur is None:
            return None
    return cur


def unit_cost(cfg: ModelConfig, units: float) -> float:
    """Cost of one call with `units` (``models/base.cost_usd``): ``price_per_call``, or ``price_per_unit`` times units."""
    return cost_usd(cfg, Usage(tokens_in=0, tokens_out=0, units=units))


class HttpApiModel:
    """A hosted non-LLM model behind a plain HTTP endpoint."""

    def __init__(self, name: str, config: ModelConfig, provider: ProviderConfig, http: httpx.AsyncClient):
        self.name = name
        self.config = config
        self.provider = provider
        self.http = http

    def __repr__(self) -> str:
        return f"HttpApiModel(name={self.name!r}, endpoint={self.config.endpoint!r})"

    # -- helpers -------------------------------------------------------------------------------------------------

    @property
    def _url(self) -> str:
        base = (self.provider.base_url or "").rstrip("/")
        endpoint = self.config.endpoint or ""
        return f"{base}/{endpoint.lstrip('/')}" if endpoint else base

    def _auth_headers(self, key: str | None) -> dict[str, str]:
        if not key:
            return {}
        auth = self.provider.auth
        if auth == "bearer":
            return {"authorization": f"Bearer {key}"}
        return {auth.removeprefix("header:"): key}  # validated by ProviderConfig

    def _request_args(self, inputs: Any) -> dict[str, Any]:
        if self.config.request == "raw":
            if not isinstance(inputs, File):
                raise TypeError(f"model {self.name!r} uses request = 'raw' and needs a File input")
            return {"content": inputs.data, "headers": {"content-type": inputs.media_type}}
        if isinstance(inputs, File):
            raise TypeError(f"model {self.name!r} uses request = 'json' and needs a dict input, not a File")
        if not isinstance(inputs, dict):
            raise TypeError(f"model {self.name!r} needs a dict input, got {type(inputs).__name__}")
        return {"json": inputs, "headers": {}}

    def _units(self, body: Any) -> float:
        if not self.config.units_field:
            return 1.0  # ASSUMPTION: without units_field one call is one unit
        raw = dotted_get(body, self.config.units_field)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return 0.0
        return max(0.0, float(raw))

    # -- model API -----------------------------------------------------------------------------------------------

    async def predict(self, inputs: dict | File, **opts: Any) -> Prediction:
        if opts:
            raise TypeError(f"unknown model option(s): {', '.join(sorted(opts))}")
        args = self._request_args(inputs)
        key = api_key(self.provider)
        secret = Secret(key) if key else None
        headers = {**args.pop("headers"), **self._auth_headers(key)}
        try:
            resp = await self.http.post(self._url, headers=headers, timeout=self.provider.timeout_s, **args)
        except httpx.TimeoutException as exc:
            raise UpstreamError(f"upstream request timed out: {type(exc).__name__}", retryable=True) from exc
        except httpx.HTTPError as exc:
            msg = redact(f"upstream request failed: {type(exc).__name__}: {exc}", secret)
            raise UpstreamError(msg, retryable=True) from exc
        if resp.status_code >= 400:
            err = await error_from_response(resp)  # redacts the tenant key; the env key is redacted here
            raise UpstreamError(redact(str(err), secret), retryable=err.retryable) from None
        try:
            body = json.loads(resp.content)
        except ValueError as exc:
            raise UpstreamError("upstream returned a body that is not JSON", retryable=False) from exc
        units = self._units(body)
        usage = Usage(tokens_in=0, tokens_out=0, units=units)
        return Prediction(
            output=body,
            usage=usage,
            model=self.name,
            cost_usd=cost_usd(self.config, usage),
        )

    async def aclose(self) -> None:
        return None
