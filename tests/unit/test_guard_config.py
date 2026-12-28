"""`[guard]` in epigram.toml: the keys of the production guards, their defaults, and the codes of bad or weak values."""

from __future__ import annotations

from pathlib import Path

import pytest
from epigram.config import _config_diagnostics, load_config
from epigram.errors import ConfigError

MODELS = """
[providers.safe]
base_url = "https://example.test/v1"
protocol = "http"

[models.fast]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 1.0

[models.safety]
provider = "safe"
endpoint = "/check"
price_per_call = 0.25
"""
CLASSIFIER = '[guard.classifier]\nmodel = "safety"\nformat = "scores"\n'


def load(tmp_path: Path, guard: str, profile: str = "test", env: dict[str, str] | None = None):
    (tmp_path / "epigram.toml").write_text('edition = "2026"\n' + MODELS + guard, encoding="utf-8")
    return load_config(tmp_path, profile, env=env or {})


def test_defaults_without_a_guard_table(tmp_path):
    g = load(tmp_path, "").guard
    assert (g.mode, g.hidden_text, g.injection, g.untrusted, g.moderation, g.images, g.links, g.link_hosts,
            g.log_flagged_text, g.classifier) == (
        "enforce", "strip", "observe", "observe", "off", "strip", "observe", [], False, None)


def test_an_old_guard_table_still_loads(tmp_path):
    g = load(tmp_path, '[guard]\ninput_pii = "mask"\noutput_detectors = ["secret", "nik"]\nmax_holdback_bytes = 256\n').guard
    assert g.input_pii == "mask" and g.max_holdback_bytes == 256 and g.injection == "observe"


def test_classifier_table_and_environment(tmp_path):
    g = load(tmp_path, '[guard]\nmoderation = "block"\n' + CLASSIFIER,
             env={"EPIGRAM__GUARD__CLASSIFIER__TIMEOUT_MS": "50", "EPIGRAM__GUARD__MODE": "observe"}).guard
    assert (g.classifier.model, g.classifier.timeout_ms, g.classifier.on_error, g.mode) == ("safety", 50, "block", "observe")


@pytest.mark.parametrize("guard,code", [
    ('[guard]\nmode = "off"\n', "F115"),
    ('[guard]\nmoderation = "loud"\n', "F115"),
    ('[guard]\nlink_hosts = ["https://example.com/x"]\n', "F115"),
    (CLASSIFIER + "timeout_ms = 0\n", "F115"),
    ('[guard]\nmoderation = "block"\n', "F410"),
    ('[guard.moderation]\nviolence = "block"\n', "F410"),
    ('[guard.moderation]\nweather = "block"\n' + CLASSIFIER, "F410"),
    (CLASSIFIER.replace("safety", "nosuch"), "F118"),
    (CLASSIFIER.replace("safety", "fast"), "F118"),
    (CLASSIFIER.replace("scores", "guesses"), "F118"),
    (CLASSIFIER.replace("scores", "qwen3guard").replace("safety", "fast") + "thresholds = { violence = 0.5 }\n", "F118"),
    ('[guard.classifier]\nformat = "scores"\n', "F118"),
])
def test_bad_values(tmp_path, guard, code):
    with pytest.raises(ConfigError) as err:
        load(tmp_path, guard)
    assert err.value.diagnostic is not None and err.value.diagnostic.code == code


LOCAL = """
[models.qwen]
provider = "local"
path = "guard.gguf"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
{more}

[guard.classifier]
model = "{name}"
format = "qwen3guard"
"""


@pytest.mark.parametrize("name,more,want", [
    ("fast", "", "'fast' is on provider 'mock'"),
    ("safety", "", "'safety' is on provider 'safe'"),
    ("qwen", 'fallback = ["fast"]', "'fast' is on provider 'mock'"),
    ("qwen", 'canary = "fast"\ncanary_weight = 0.1', "'fast' is on provider 'mock'"),
])
def test_qwen3guard_needs_the_local_engine(tmp_path, name, more, want):
    with pytest.raises(ConfigError) as err:
        load(tmp_path, LOCAL.format(name=name, more=more))
    text = str(err.value)
    assert err.value.diagnostic.code == "F118" and want in text and 'provider = "local"' in text and "grammar" in text


def test_qwen3guard_on_the_local_engine_loads(tmp_path):
    assert load(tmp_path, LOCAL.format(name="qwen", more="") + "strict = true\n").guard.classifier.strict


@pytest.mark.parametrize("line,key", [
    ("strict = true", "guard.classifier.strict"),
    ("thresholds = { weather = 0.5 }", "guard.classifier.thresholds"),
    ("thresholds = { violence = 1.5 }", "guard.classifier.thresholds"),
])
def test_what_the_classifier_refuses_names_the_key(tmp_path, line, key):
    with pytest.raises(ConfigError) as err:
        load(tmp_path, CLASSIFIER + line + "\n")
    assert err.value.diagnostic.code == "F118" and f"- {key}: " in str(err.value)


@pytest.mark.parametrize("guard,profile,code", [
    ('[guard]\nimages = "allow"\n', "dev", "F806"),
    ('[guard]\nhidden_text = "allow"\n', "dev", "F806"),
    ('[guard]\nmode = "observe"\n', "prod", "F808"),
    ('[guard]\nmode = "observe"\n', "dev", None),
    ('[guard]\nmoderation = "block"\n' + CLASSIFIER, "dev", "F805"),
    ('[guard]\nmoderation = "block"\n' + CLASSIFIER + 'on_error = "allow"\n', "dev", "F807"),
])
def test_weak_values_warn(tmp_path, guard, profile, code):
    load(tmp_path, guard, profile)
    _, found = _config_diagnostics(tmp_path, profile, env={})
    codes = {d.code for d in found if d.severity == "warning" and d.code.startswith("F80")}
    assert (code in codes) if code else not codes


def test_mode_per_profile(tmp_path):
    toml = '[profile.dev.guard]\nmode = "observe"\n'
    assert load(tmp_path, toml, "dev").guard.mode == "observe" and load(tmp_path, toml, "prod").guard.mode == "enforce"


CHAIN = """
[providers.far]
base_url = "https://example.test/v1"
protocol = "http"

[models.remote]
provider = "far"
endpoint = "/check"
price_per_call = 0.0

[models.near]
provider = "python"
entry = "app.ml.safety:Safety"
price_per_call = 0.0

[models.pysafe]
provider = "python"
entry = "app.ml.safety:Safety"
price_per_call = 0.0
{more}

[guard.classifier]
model = "pysafe"
format = "scores"
"""


@pytest.mark.parametrize("more,hosted", [
    ("", False), ('fallback = ["near"]', False), ('fallback = ["remote"]', True), ('fallback = ["near", "remote"]', True),
    ('canary = "remote"\ncanary_weight = 0.1', True),
])
def test_f805_follows_the_fallbacks_and_canary_of_the_classifier(tmp_path, more, hosted):
    from epigram.config import hosted_classifiers

    cfg = load(tmp_path, CHAIN.replace("{more}", more), "dev")
    _, found = _config_diagnostics(tmp_path, "dev", env={})
    messages = [d.message for d in found if d.code == "F805"]
    assert len(messages) == hosted and all("'remote'" in m and "'pysafe'" in m for m in messages)
    assert hosted_classifiers(cfg) == (["remote"] if hosted else [])
