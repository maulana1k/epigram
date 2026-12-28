"""Generic hosted AI API adapter, offline via httpx.MockTransport and hand-written recordings."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest
from epigram.byok import Secret
from epigram.config import ModelConfig, ProviderConfig
from epigram.errors import UpstreamError
from epigram.models._http import using_key
from epigram.models.http_api import File, HttpApiModel, dotted_get

REC = Path(__file__).resolve().parent.parent / "recordings"
KEY = "test-key-not-real"


def rec(name: str, status: int = 200, ctype: str = "application/json") -> httpx.Response:
    return httpx.Response(status, headers={"content-type": ctype}, content=(REC / name).read_bytes())


def make(handler, *, auth="bearer", env=True, monkeypatch=None, **model_kw):
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    kw = {"endpoint": "/ocr", "price_per_unit": 0.01, "unit": "image", "units_field": "usage.images", **model_kw}
    cfg = ModelConfig(provider="vision", **kw)
    prov = ProviderConfig(
        api_key_env="VISION_KEY" if env else None,
        base_url="https://example.test/v1/",
        protocol="http",
        auth=auth,
        timeout_s=5,
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    return HttpApiModel("ocr", cfg, prov, http), seen


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("VISION_KEY", KEY)


def run(coro):
    return asyncio.run(coro)


def test_json_request_and_output_and_units():
    m, seen = make(lambda r: rec("http_api_ocr_ok.json"))
    pred = run(m.predict({"image_url": "https://example.test/a.png", "lang": "en"}))
    req = seen[0]
    assert str(req.url) == "https://example.test/v1/ocr"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    assert req.headers["content-type"].startswith("application/json")
    assert json.loads(req.content) == {"image_url": "https://example.test/a.png", "lang": "en"}
    assert pred.output["text"].startswith("INVOICE")
    assert pred.model == "ocr"
    assert pred.usage.units == 3.0
    assert pred.cost_usd == pytest.approx(0.03)


def test_raw_file_body():
    m, seen = make(lambda r: rec("http_api_ocr_ok.json"), request="raw")
    run(m.predict(File(data=b"\x89PNGfake", media_type="image/png", name="a.png")))
    assert seen[0].content == b"\x89PNGfake"
    assert seen[0].headers["content-type"] == "image/png"


def test_input_kind_mismatch_is_type_error():
    m, seen = make(lambda r: rec("http_api_ocr_ok.json"), request="raw")
    with pytest.raises(TypeError):
        run(m.predict({"a": 1}))
    m2, _ = make(lambda r: rec("http_api_ocr_ok.json"))
    with pytest.raises(TypeError):
        run(m2.predict(File(data=b"x", media_type="image/png")))
    with pytest.raises(TypeError):
        run(m2.predict({"a": 1}, bogus=1))
    assert not seen


def test_custom_header_auth():
    m, seen = make(lambda r: rec("http_api_ocr_ok.json"), auth="header:X-Api-Key")
    run(m.predict({"a": 1}))
    assert seen[0].headers["x-api-key"] == KEY
    assert "authorization" not in seen[0].headers


def test_per_call_price_and_missing_units_field():
    m, _ = make(
        lambda r: rec("http_api_ocr_ok.json"), price_per_unit=None, unit=None, price_per_call=0.5, units_field=None
    )
    pred = run(m.predict({"a": 1}))
    assert pred.cost_usd == 0.5 and pred.usage.units == 1.0
    m2, _ = make(lambda r: rec("http_api_ocr_ok.json"), units_field="usage.nope")
    pred2 = run(m2.predict({"a": 1}))
    assert pred2.usage.units == 0.0 and pred2.cost_usd == 0.0


def test_dotted_get():
    assert dotted_get({"a": [{"b": 2}]}, "a.0.b") == 2
    assert dotted_get({"a": 1}, "a.b") is None
    assert dotted_get({"a": []}, "a.3") is None


@pytest.mark.parametrize(
    ("name", "status", "retryable"),
    [("http_api_error_422.json", 422, False), ("http_api_error_503.json", 503, True)],
)
def test_error_status_mapping(name, status, retryable):
    m, _ = make(lambda r: rec(name, status))
    with pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert ei.value.retryable is retryable
    assert str(status) in str(ei.value)


def test_429_retryable_and_401_not():
    m, _ = make(lambda r: httpx.Response(429, json={"error": "slow down"}))
    with pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert ei.value.retryable
    m, _ = make(lambda r: httpx.Response(401, json={"error": "no"}))
    with pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert not ei.value.retryable


def test_timeout_and_connect_errors_retryable():
    def boom(request):
        raise httpx.ReadTimeout("slow", request=request)

    m, _ = make(boom)
    with pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert ei.value.retryable and "timed out" in str(ei.value)

    def refuse(request):
        raise httpx.ConnectError(f"cannot connect with {KEY}", request=request)

    m, _ = make(refuse)
    with pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert ei.value.retryable and KEY not in str(ei.value)


def test_non_json_body_not_retryable():
    m, _ = make(lambda r: rec("http_api_not_json.txt", ctype="text/plain"))
    with pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert not ei.value.retryable and "not JSON" in str(ei.value)


def test_missing_env_key_is_nonretryable_error_without_value(monkeypatch):
    monkeypatch.delenv("VISION_KEY")
    m, seen = make(lambda r: rec("http_api_ocr_ok.json"))
    with pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert not ei.value.retryable and "VISION_KEY" in str(ei.value) and not seen


def test_keyless_provider_sends_no_auth():
    m, seen = make(lambda r: rec("http_api_ocr_ok.json"), env=False)
    run(m.predict({"a": 1}))
    assert "authorization" not in seen[0].headers


def test_tenant_key_overrides_env():
    m, seen = make(lambda r: rec("http_api_ocr_ok.json"))
    with using_key(Secret("tenant-key-not-real")):
        run(m.predict({"a": 1}))
    assert seen[0].headers["authorization"] == "Bearer tenant-key-not-real"
    run(m.predict({"a": 1}))
    assert seen[1].headers["authorization"] == f"Bearer {KEY}"


def test_key_never_in_errors_logs_repr_or_recordings(caplog):
    m, _ = make(lambda r: rec("http_api_error_echo_key.json", 401))
    with caplog.at_level(logging.DEBUG), pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert KEY not in str(ei.value) and "****" in str(ei.value)
    assert KEY not in caplog.text and KEY not in repr(m)
    # the recordings themselves hold only the placeholder echo, never a key used by tests other than this one
    for f in REC.glob("http_api_*"):
        if f.name != "http_api_error_echo_key.json":
            assert KEY not in f.read_text()


def test_tenant_key_echoed_by_upstream_is_redacted():
    m, _ = make(
        lambda r: httpx.Response(401, json={"error": "bad key tenant-key-not-real"}),
    )
    with using_key(Secret("tenant-key-not-real")), pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    assert "tenant-key-not-real" not in str(ei.value)


def test_upstream_error_body_is_pii_redacted(caplog):
    from epigram.runtime.pipeline import map_exception

    email, card = "jane.doe@example.com", "4111 1111 1111 1111"  # test values, not real data
    echo = {"error": f"invalid input for {email}, card {card}", "pad": "x" * 260 + f" also {email}"}
    m, _ = make(lambda r: httpx.Response(422, json=echo))
    with pytest.raises(UpstreamError) as ei:
        run(m.predict({"a": 1}))
    msg = str(ei.value)
    assert "HTTP 422" in msg and "invalid input for" in msg
    assert email not in msg and "jane.doe" not in msg and card not in msg and "4111" not in msg
    with caplog.at_level(logging.DEBUG, logger="epigram.pipeline"):  # (a CLI test may have raised the epigram level)
        map_exception(ei.value, "POST /x")
    assert "upstream failure" in caplog.text and "jane.doe" not in caplog.text and "4111" not in caplog.text


def test_error_body_excerpt_redacts_before_the_cut_and_drops_on_scanner_failure(monkeypatch):
    from epigram import pii
    from epigram.models import _http

    body = ("y" * (_http.ERROR_BODY_CHARS - 8) + " jane.doe@example.com").encode()  # the address straddles the cut
    out = _http.error_body_excerpt(body)
    assert "jane" not in out and len(out) <= _http.ERROR_BODY_CHARS

    def broken(text, kinds=None):
        raise RuntimeError("scanner down")

    monkeypatch.setattr(pii, "redact", broken)
    assert _http.error_body_excerpt(b"jane.doe@example.com") == "[error body dropped: could not be redacted]"
