import logging
from pathlib import Path

import pytest
from epigram.config import Config, load_config
from epigram.errors import ConfigError

GOOD_MODEL = 'price_in_per_mtok = 0\nprice_out_per_mtok = 0\n'


def write(tmp_path: Path, text: str) -> Path:
    (tmp_path / "epigram.toml").write_text(text)
    return tmp_path


def test_defaults_without_file(tmp_path):
    cfg = load_config(tmp_path, env={})
    assert isinstance(cfg, Config)
    assert cfg.server.port == 8000
    assert cfg.profile == "dev"
    assert cfg.limits["default"].requests_per_min == 60
    assert cfg.root == tmp_path


def test_profile_overrides_merge_tables(tmp_path):
    write(tmp_path, '[server]\nhost = "0.0.0.0"\nport = 8000\n[profile.prod.server]\nport = 9000\n')
    cfg = load_config(tmp_path, profile="prod", env={})
    assert (cfg.server.host, cfg.server.port, cfg.profile) == ("0.0.0.0", 9000, "prod")
    assert load_config(tmp_path, env={"EPIGRAM_PROFILE": "prod"}).server.port == 9000
    assert load_config(tmp_path, env={}).server.port == 8000


def test_env_override_nested_key(tmp_path):
    write(tmp_path, f'[models.fast]\nprovider = "mock"\n{GOOD_MODEL}')
    cfg = load_config(
        tmp_path, env={"EPIGRAM__SERVER__PORT": "1234", "EPIGRAM__MODELS__FAST__MAX_TOKENS": "77"}
    )
    assert cfg.server.port == 1234
    assert cfg.models["fast"].max_tokens == 77


def test_env_override_parses_toml_literals(tmp_path):
    cfg = load_config(
        tmp_path,
        env={
            "EPIGRAM__SERVER__DRAIN_SECONDS": "1.5",
            "EPIGRAM__STORAGE__LOG_PROMPTS": "off",
            "EPIGRAM__APP__FLAGS": '["a", "b"]',
            "EPIGRAM__APP__ON": "true",
        },
    )
    assert cfg.server.drain_seconds == 1.5
    assert cfg.storage.log_prompts == "off"
    # [app] keys are free-form: only plain int, float and bool values are parsed, everything else stays text.
    assert cfg.app == {"flags": '["a", "b"]', "on": True}


def test_missing_price_is_error(tmp_path):
    write(tmp_path, '[models.fast]\nprovider = "mock"\n')
    with pytest.raises(ConfigError, match="price_in_per_mtok"):
        load_config(tmp_path, env={})


def test_unknown_fallback_is_error(tmp_path):
    write(tmp_path, f'[models.fast]\nprovider = "mock"\nfallback = ["nope"]\n{GOOD_MODEL}')
    with pytest.raises(ConfigError, match="nope"):
        load_config(tmp_path, env={})


def test_fallback_cycle_is_error(tmp_path):
    write(
        tmp_path,
        f'[models.a]\nprovider = "mock"\nfallback = ["b"]\n{GOOD_MODEL}'
        f'[models.b]\nprovider = "mock"\nfallback = ["a"]\n{GOOD_MODEL}',
    )
    with pytest.raises(ConfigError, match="cycle"):
        load_config(tmp_path, env={})


def test_local_requires_path(tmp_path):
    write(tmp_path, f'[models.local]\nprovider = "local"\n{GOOD_MODEL}')
    with pytest.raises(ConfigError, match="requires 'path'"):
        load_config(tmp_path, env={})


def test_all_errors_reported_together(tmp_path):
    write(
        tmp_path,
        '[server]\nport = "x"\n'
        '[models.a]\nprovider = "openai"\nfallback = ["ghost"]\n'
        '[models.b]\nprovider = "local"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'
        '[models.c]\nprovider = "nowhere"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n',
    )
    with pytest.raises(ConfigError) as ei:
        load_config(tmp_path, env={})
    msg = str(ei.value)
    for needle in ("server.port", "models.a", "price_in_per_mtok", "ghost", "requires 'name'",
                   "requires 'path'", "nowhere"):
        assert needle in msg, needle


def test_redacted_warning_logged(tmp_path, caplog):
    # "redacted" stores PII-redacted text, so there is no startup warning about raw text.
    with caplog.at_level(logging.WARNING, logger="epigram.config"):
        load_config(tmp_path, env={})
    assert "log_prompts" not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="epigram.config"):
        load_config(tmp_path, env={"EPIGRAM__STORAGE__LOG_PROMPTS": "off"})
    assert "log_prompts" not in caplog.text


# ---------------------------------------------------------------- review fixes


def test_chars_per_token_minimum(tmp_path):
    write(tmp_path, f'[models.fast]\nprovider = "mock"\nchars_per_token = 0.01\n{GOOD_MODEL}')
    with pytest.raises(ConfigError, match="models.fast.chars_per_token"):
        load_config(tmp_path, env={})


def test_unknown_keys_are_errors(tmp_path):
    write(
        tmp_path,
        '[server]\nprot = 1\n[storage]\nretention = 3\n[limits.default]\nrpm = 1\n'
        f'[models.fast]\nprovider = "mock"\ntemprature = 1\n{GOOD_MODEL}[srever]\nport = 1\n',
    )
    with pytest.raises(ConfigError) as ei:
        load_config(tmp_path, env={"EPIGRAM__PROVIDERS__OPENAI__API_KEY": "placeholder-not-a-key"})
    msg = str(ei.value)
    for loc in ("server.prot", "storage.retention", "limits.default.rpm", "models.fast.temprature",
                "providers.openai.api_key", "srever"):
        assert loc in msg
    assert "placeholder-not-a-key" not in msg  # values are never echoed


def test_app_table_stays_free_form(tmp_path):
    write(tmp_path, '[app]\nanything = 1\n[app.nested]\nx = "y"\n')
    assert load_config(tmp_path, env={}).app == {"anything": 1, "nested": {"x": "y"}}


def test_env_override_matches_existing_keys_case_insensitively(tmp_path):
    write(tmp_path, f'[models.Fast]\nprovider = "mock"\n{GOOD_MODEL}')
    cfg = load_config(tmp_path, env={"EPIGRAM__MODELS__FAST__MAX_TOKENS": "5"})
    assert set(cfg.models) == {"Fast"}
    assert cfg.models["Fast"].max_tokens == 5


def test_env_override_keeps_strings_for_text_fields(tmp_path):
    write(tmp_path, f'[models.fast]\nprovider = "openai"\n{GOOD_MODEL}')
    cfg = load_config(
        tmp_path,
        env={
            "EPIGRAM__MODELS__FAST__NAME": "123",  # str field: not parsed as a number
            "EPIGRAM__SERVER__HOST": "1.5",
            "EPIGRAM__STORAGE__PATH": "2024",
            "EPIGRAM__APP__VERSION": "1.0",  # app: plain numbers are parsed
            "EPIGRAM__APP__TAG": "v1",
        },
    )
    assert cfg.models["fast"].name == "123"
    assert cfg.server.host == "1.5"
    assert cfg.storage.path == Path("2024")
    assert cfg.app == {"version": 1.0, "tag": "v1"}


def test_non_string_fallback_items_are_validation_errors(tmp_path):
    write(tmp_path, f'[models.fast]\nprovider = "mock"\nfallback = [[1], {{a = 1}}]\n{GOOD_MODEL}')
    with pytest.raises(ConfigError, match="models.fast.fallback"):
        load_config(tmp_path, env={})


# ---------------------------------------------------------------- guards, evals and canary

MOCK = 'provider = "mock"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'


def _codes(tmp_path: Path, text: str) -> list[str]:
    from epigram.config import _config_diagnostics

    write(tmp_path, text)
    return [d.code for d in _config_diagnostics(tmp_path, env={})[1] if d.code != "F110"]


def test_guard_eval_and_canary_defaults(tmp_path):
    cfg = load_config(tmp_path, env={})
    g = cfg.guard
    assert (g.input_pii, g.input_detectors, g.output_pii, g.output_detectors) == ("allow", [], "mask", ["secret"])
    assert (g.max_holdback_bytes, g.blocklist_max_phrases) == (512, 10_000)
    assert (cfg.eval.margin, cfg.eval.max_cost_usd, cfg.eval.results_dir) == (0.02, 1.0, ".epigram/evals")
    assert not hasattr(cfg.pii, "strictness")  # decision R4 chose strict, no switch
    write(tmp_path, f'[providers.p]\nstructured_output = true\n[models.a]\n{MOCK}canary = "b"\ncanary_weight = 0.1\n'
                    f'canary_seed = "s"\n[models.b]\n{MOCK}')
    cfg = load_config(tmp_path, env={})
    assert cfg.providers["p"].structured_output is True
    assert (cfg.models["a"].canary, cfg.models["a"].canary_weight, cfg.models["a"].canary_seed) == ("b", 0.1, "s")
    assert cfg.models["b"].canary == "" and cfg.models["b"].canary_weight == 0.0
    with pytest.raises(ConfigError, match="strictness"):
        load_config(write(tmp_path, '[pii]\nstrictness = "loose"\n'), env={})


def test_f115_unknown_detector(tmp_path):
    assert _codes(tmp_path, '[guard]\ninput_detectors = ["secrt"]\n') == ["F115"]
    assert _codes(tmp_path, '[pii]\ndetectors = ["email", "ssn"]\n') == ["F115"]
    assert _codes(tmp_path, '[guard]\ninput_pii = "redact"\n') == ["F115"]
    assert _codes(tmp_path, '[guard]\nmax_holdback_bytes = "big"\n') == ["F102"]  # wrong type stays F102


def test_f115_holdback_range(tmp_path):
    for bad in (63, 4097, 0, -1):
        assert _codes(tmp_path, f"[guard]\nmax_holdback_bytes = {bad}\n") == ["F115"], bad
    for good in (64, 512, 4096):
        assert _codes(tmp_path, f"[guard]\nmax_holdback_bytes = {good}\n") == [], good
    assert _codes(tmp_path, "[guard]\nblocklist_max_phrases = 0\n") == ["F115"]
    exc = pytest.raises(ConfigError, load_config, write(tmp_path, "[guard]\nmax_holdback_bytes = 8\n"), env={}).value
    assert exc.diagnostic is not None and exc.diagnostic.code == "F115"


def test_f116_canary_rules(tmp_path):
    ok = f"[models.a]\n{MOCK}canary = \"b\"\ncanary_weight = 0.5\n[models.b]\n{MOCK}"
    assert _codes(tmp_path, ok) == []
    assert _codes(tmp_path, f'[models.a]\n{MOCK}canary = "zz"\n') == ["F116"]
    assert _codes(tmp_path, f'[models.a]\n{MOCK}canary = "a"\n') == ["F116"]
    assert _codes(tmp_path, ok.replace("0.5", "1.5")) == ["F116"]
    assert _codes(tmp_path, ok.replace("0.5", "-0.1")) == ["F116"]
    chain = ok + 'canary = "c"\n[models.c]\n' + MOCK
    assert _codes(tmp_path, chain) == ["F116"]  # b has a canary of its own
    kinds = ok + '[models.o]\nprovider = "onnx"\npath = "x.onnx"\nonnx_library = "x"\nprice_per_call = 0\n'
    kinds = kinds.replace('canary = "b"', 'canary = "o"')
    assert _codes(tmp_path, kinds) == ["F116"]  # llm vs other


def test_f806_weakened_guard(tmp_path, caplog):
    assert _codes(tmp_path, '[guard]\noutput_pii = "allow"\n') == ["F806"]
    assert _codes(tmp_path, '[guard]\noutput_detectors = ["email"]\n') == ["F806"]
    # "block" without "secret" lets provider keys through just like "mask" without it
    assert _codes(tmp_path, '[guard]\noutput_pii = "block"\noutput_detectors = ["email"]\n') == ["F806"]
    assert _codes(tmp_path, '[guard]\noutput_pii = "block"\noutput_detectors = ["secret"]\n') == []
    assert _codes(tmp_path, '[guard]\noutput_detectors = ["secret", "email"]\n') == []
    assert _codes(tmp_path, "") == []
    with caplog.at_level(logging.WARNING, logger="epigram.config"):
        cfg = load_config(write(tmp_path, '[guard]\noutput_pii = "allow"\n'), env={})  # a warning, not an error
    assert cfg.guard.output_pii == "allow" and "warning F806" in caplog.text


def test_schema_regenerated():
    from epigram.cli.cmd_schema import config_schema

    schema = config_schema()
    assert {"guard", "eval"} <= set(schema["properties"])
    defs = schema["$defs"]
    assert defs["GuardConfig"]["properties"]["max_holdback_bytes"]["default"] == 512
    assert "strictness" not in defs["PiiConfig"]["properties"]
    assert {"canary", "canary_weight", "canary_seed"} <= set(defs["ModelConfig"]["properties"])
    assert defs["ProviderConfig"]["properties"]["structured_output"]["default"] is False
    assert defs["EvalConfig"]["properties"]["margin"]["default"] == 0.02


def test_env_override_guard_keys(tmp_path):
    cfg = load_config(tmp_path, env={"EPIGRAM__GUARD__MAX_HOLDBACK_BYTES": "1024", "EPIGRAM__GUARD__OUTPUT_PII": "block"})
    assert cfg.guard.max_holdback_bytes == 1024 and cfg.guard.output_pii == "block"


def test_local_max_seqs_range(tmp_path):
    base = "[models.m]\nprovider = \"local\"\npath = \"m.gguf\"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n"
    for bad in (0, -1, 257, 2**31 - 1):
        assert _codes(tmp_path, base + f"max_seqs = {bad}\n") == ["F102"], bad
    assert _codes(tmp_path, base + "max_seqs = 249\n") == ["F102"]  # plus 8 prefix cache slots is over 256
    for good in ("max_seqs = 1\n", "max_seqs = 248\n", "max_seqs = 256\nprefix_cache = false\n",
                 "max_seqs = 256\nembedding = true\n"):
        assert _codes(tmp_path, base + good) == [], good


def test_local_prefix_slots_fit_max_seqs():
    """The engine gets 32 prefix slots, or what max_seqs leaves of llama.cpp's 256 sequences (never under 8)."""
    from epigram.config import ModelConfig
    from epigram.models.local import LocalModel

    def slots(**kw):
        cfg = ModelConfig(provider="local", path="m.gguf", price_in_per_mtok=0, price_out_per_mtok=0, **kw)
        return LocalModel("m", cfg)._load_kwargs()["prefix_slots"]

    assert [slots(max_seqs=n) for n in (1, 16, 224, 225, 248)] == [32, 32, 32, 31, 8]
    assert slots(max_seqs=256, prefix_cache=False) == 1  # not used
