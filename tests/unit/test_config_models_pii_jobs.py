"""Configuration keys for models, PII, cache, jobs and tracing: defaults, validation and cross-checks."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from epigram import config as config_mod
from epigram.config import _config_diagnostics, load_config
from epigram.errors import ConfigError

HEAD = 'edition = "2026"\n'
LLM = '[models.fast]\nprovider = "mock"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'


def write(tmp_path: Path, body: str) -> Path:
    (tmp_path / "epigram.toml").write_text(HEAD + body, encoding="utf-8")
    return tmp_path


def codes(tmp_path: Path, body: str, env: dict[str, str] | None = None) -> list[str]:
    write(tmp_path, body)
    _, diags = _config_diagnostics(tmp_path, env=env or {})
    return [d.code for d in diags]


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    monkeypatch.setattr(config_mod, "_module_available", lambda name: True)


def test_storage_pii_observe_and_jobs_defaults(tmp_path):
    cfg = load_config(write(tmp_path, ""), env={})
    assert cfg.storage.log_media == "meta"
    assert cfg.pii.detectors == ["email", "phone", "card", "nik", "npwp", "iban", "secret"]
    assert cfg.observe.max_spans == 256
    assert cfg.observe.otlp.model_dump() == {
        "endpoint": "", "headers_env": "", "sample_ratio": 1.0, "include_text": False,
    }
    assert cfg.byok.model_dump() == {
        "master_key_env": "EPIGRAM_MASTER_KEY", "previous_keys_env": "EPIGRAM_MASTER_KEY_PREVIOUS", "cache_ttl_s": 60,
    }
    assert cfg.cache.max_bytes == 268435456 and cfg.cache.default_ttl == "1h"
    assert cfg.jobs.model_dump() == {"workers": 2, "lease_s": 60, "keep_finished_days": 7}
    assert cfg.webhooks == {}


def test_model_provider_defaults(tmp_path):
    body = (
        '[providers.vision]\nprotocol = "http"\nbase_url = "https://example.invalid"\n'
        '[models.onnx1]\nprovider = "onnx"\npath = "models/a.onnx"\nonnx_library = "/x/libort.so"\nprice_per_call = 0\n'
        '[models.py1]\nprovider = "python"\nentry = "app.ml.churn:ChurnModel"\nprice_per_call = 0\n'
        '[models.ocr]\nprovider = "vision"\nendpoint = "/ocr"\nprice_per_unit = 0\nunit = "image"\n'
        + LLM
    )
    cfg = load_config(write(tmp_path, body), env={})
    o, p, h, f = (cfg.models[n] for n in ("onnx1", "py1", "ocr", "fast"))
    assert (o.max_batch, o.max_wait_ms, o.threads) == (32, 2.0, "auto")
    assert (p.pool, p.workers) == ("process", 1)
    assert (h.request, h.units_field, h.price_per_unit, h.unit) == ("json", None, 0, "image")
    assert f.key_source == "env"
    assert cfg.providers["vision"].protocol == "http" and cfg.providers["vision"].auth == "bearer"


@pytest.mark.parametrize("body", [
    '[storage]\nlog_media = "bytes"\n',
    '[pii]\ndetectors = ["email", "passport"]\n',
    "[observe]\nmax_spans = 0\n",
    "[observe.otlp]\nsample_ratio = 1.5\n",
    '[observe.otlp]\nunknown = 1\n',
    "[byok]\ncache_ttl_s = -1\n",
    '[cache]\ndefault_ttl = "forever"\n',
    "[cache]\nmax_bytes = 0\n",
    "[jobs]\nworkers = 0\n",
    '[webhooks.ops]\nurl = "https://x.invalid"\n',  # secret_env missing
    '[providers.v]\nprotocol = "grpc"\n',
    '[providers.v]\nauth = "basic"\n',
    '[models.m]\nprovider = "mock"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\nkey_source = "vault"\n',
    '[models.m]\nprovider = "onnx"\npath = "a.onnx"\nprice_per_call = 0\nmax_batch = 0\nonnx_library = "x"\n',
    '[models.m]\nprovider = "python"\nentry = "no_colon"\nprice_per_call = 0\n',
])
def test_strict_validation_rejects(tmp_path, body):
    assert codes(tmp_path, body) != []
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, body), env={})


def test_unknown_key_in_new_sections_is_f101(tmp_path):
    assert "F101" in codes(tmp_path, "[jobs]\nworkerz = 3\n")
    assert "F101" in codes(tmp_path, "[webhook.ops]\nurl = \"x\"\n")  # unknown section


def test_auth_header_form_accepted(tmp_path):
    body = '[providers.v]\nprotocol = "http"\nauth = "header:X-Api-Key"\n'
    assert load_config(write(tmp_path, body), env={}).providers["v"].auth == "header:X-Api-Key"


def test_f107_key_source_local(tmp_path):
    for provider, extra in (("local", 'path = "m.gguf"\n'), ("mock", ""), ("onnx", 'path = "a.onnx"\nprice_per_call = 0\n'),
                            ("python", 'entry = "a.b:C"\nprice_per_call = 0\n')):
        tokens = "price_in_per_mtok = 0\nprice_out_per_mtok = 0\n" if provider in ("local", "mock") else ""
        body = f'[models.m]\nprovider = "{provider}"\n{extra}{tokens}key_source = "env"\n'
        assert "F107" in codes(tmp_path, body), provider


def test_f109_mixed_fallback(tmp_path):
    base = (
        '[models.a]\nprovider = "openai"\nname = "<id>"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'
        'key_source = "tenant"\nfallback = ["b"]\n'
        '[models.b]\nprovider = "openai"\nname = "<id>"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'
    )
    env = {"EPIGRAM_MASTER_KEY": "x"}
    assert codes(tmp_path, base, env) == ["F109"]
    same = base + 'key_source = "tenant"\n'
    assert codes(tmp_path, same, env) == []
    # a keyless local fallback does not mix sources
    local = base.replace('fallback = ["b"]', 'fallback = ["c"]') + (
        '[models.c]\nprovider = "local"\npath = "m.gguf"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'
    )
    assert codes(tmp_path, local, env) == []


def test_f109_is_a_warning_and_does_not_block_load(tmp_path, caplog):
    body = (
        '[models.a]\nprovider = "openai"\nname = "<id>"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'
        'key_source = "tenant_or_env"\nfallback = ["b"]\n'
        '[models.b]\nprovider = "openai"\nname = "<id>"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'
    )
    with caplog.at_level(logging.WARNING, logger="epigram.config"):
        cfg = load_config(write(tmp_path, body), env={"EPIGRAM_MASTER_KEY": "x"})
    assert "a" in cfg.models and "F109" in caplog.text


def test_f108_master_key_unset(tmp_path):
    body = '[models.a]\nprovider = "openai"\nname = "<id>"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\nkey_source = "tenant"\n'
    assert codes(tmp_path, body, {}) == ["F108"]
    assert codes(tmp_path, body, {"EPIGRAM_MASTER_KEY": "x"}) == []
    custom = "[byok]\nmaster_key_env = \"MY_KEY\"\n" + body
    assert codes(tmp_path, custom, {"EPIGRAM_MASTER_KEY": "x"}) == ["F108"]
    assert codes(tmp_path, custom, {"MY_KEY": "x"}) == []


def test_f113_components(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "_module_available", lambda name: False)
    onnx = '[models.m]\nprovider = "onnx"\npath = "a.onnx"\nprice_per_call = 0\n'
    assert codes(tmp_path, onnx) == ["F113"]
    assert codes(tmp_path, onnx.replace("price_per_call", 'onnx_library = "/x/libort.so"\nprice_per_call')) == []
    tenant = '[models.a]\nprovider = "openai"\nname = "<id>"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\nkey_source = "tenant"\n'
    assert codes(tmp_path, tenant, {"EPIGRAM_MASTER_KEY": "x"}) == ["F113"]
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, onnx), env={})


def test_f114_webhook_secret(tmp_path):
    body = '[webhooks.ops]\nurl = "https://x.invalid/hook"\nsecret_env = "OPS_WEBHOOK_SECRET"\n'
    assert codes(tmp_path, body, {}) == ["F114"]
    assert codes(tmp_path, body, {"OPS_WEBHOOK_SECRET": "x"}) == []
    assert load_config(write(tmp_path, body), env={}).webhooks["ops"].secret_env == "OPS_WEBHOOK_SECRET"


def test_f112_pricing_forms(tmp_path):
    onnx = '[models.m]\nprovider = "onnx"\npath = "a.onnx"\n'
    assert codes(tmp_path, onnx) == ["F112"]  # no price
    assert codes(tmp_path, onnx + "price_per_call = 0\nprice_per_unit = 1\nunit = \"image\"\n") == ["F112"]  # mixed
    assert codes(tmp_path, onnx + "price_per_call = 0\nprice_in_per_mtok = 1\n") == ["F112"]  # token on non-LLM
    assert codes(tmp_path, onnx + "price_per_unit = 1\n") == ["F103"]  # unit label missing
    assert codes(tmp_path, onnx + "price_per_call = 0\nunit = \"image\"\n") == ["F112"]
    assert codes(tmp_path, onnx + "price_per_unit = 1\nunit = \"image\"\n") == []
    assert codes(tmp_path, onnx + "price_per_call = 0\n") == []
    per_unit = onnx + "price_per_unit = 1\nunit = \"page\"\n"
    assert codes(tmp_path, per_unit + "max_units_per_call = 20\n") == []
    assert load_config(write(tmp_path, per_unit)).models["m"].max_units_per_call == 1.0  # default: one unit
    assert codes(tmp_path, onnx + "price_per_call = 0\nmax_units_per_call = 5\n") == ["F112"]
    assert codes(tmp_path, LLM + "max_units_per_call = 5\n") == ["F112"]
    assert codes(tmp_path, per_unit + "max_units_per_call = -1\n") != []
    llm = LLM + "price_per_call = 1\n"
    assert codes(tmp_path, llm) == ["F112"]  # unit price on an LLM model
    http = '[providers.v]\nprotocol = "http"\n[models.m]\nprovider = "v"\nendpoint = "/x"\n'
    assert codes(tmp_path, http) == ["F112"]
    assert codes(tmp_path, http + "price_per_call = 0\n") == []
    assert "F103" in codes(tmp_path, http.replace('endpoint = "/x"\n', "") + "price_per_call = 0\n")


def test_llm_still_requires_token_prices(tmp_path):
    for provider, extra in (("openai", 'name = "<id>"\n'), ("anthropic", 'name = "<id>"\n'), ("mock", "")):
        body = f'[models.m]\nprovider = "{provider}"\n{extra}'
        assert codes(tmp_path, body) == ["F103", "F103"], provider
    custom = '[providers.p]\nbase_url = "https://x.invalid/v1"\n[models.m]\nprovider = "p"\nname = "<id>"\n'
    assert codes(tmp_path, custom) == ["F103", "F103"]
    assert codes(tmp_path, '[models.m]\nprovider = "local"\npath = "m.gguf"\nprice_in_per_mtok = 0\n') == ["F103"]


def test_onnx_python_required_keys(tmp_path):
    assert codes(tmp_path, '[models.m]\nprovider = "onnx"\nprice_per_call = 0\n') == ["F103"]
    assert codes(tmp_path, '[models.m]\nprovider = "python"\nprice_per_call = 0\n') == ["F103"]


def test_env_override_new_sections(tmp_path):
    env = {
        "EPIGRAM__OBSERVE__OTLP__SAMPLE_RATIO": "0.25",
        "EPIGRAM__OBSERVE__OTLP__HEADERS_ENV": "123",
        "EPIGRAM__JOBS__WORKERS": "4",
        "EPIGRAM__PII__DETECTORS": '["email"]',
        "EPIGRAM__CACHE__DEFAULT_TTL": "10m",
    }
    cfg = load_config(write(tmp_path, ""), env=env)
    assert cfg.observe.otlp.sample_ratio == 0.25 and cfg.observe.otlp.headers_env == "123"
    assert cfg.jobs.workers == 4 and cfg.pii.detectors == ["email"] and cfg.cache.default_ttl == "10m"


def test_profile_overrides_new_sections(tmp_path):
    body = '[profile.prod.jobs]\nworkers = 8\n'
    assert load_config(write(tmp_path, body), profile="prod", env={}).jobs.workers == 8
