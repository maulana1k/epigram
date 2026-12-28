"""budgets.toml holds every performance budget (decisions A11, A15 and A16), and the pass/fail logic of
bench/perf_gate.py is correct."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bench"))
import perf_gate
import pytest

CPU_RATIO = 1.4  # A15: derived from measurements (see the benchmarks docs)

# id: (comparator, value, kind, set, gated)
PLAN_3_12 = {
    "import_route_file": ("<=", 60, "absolute", "fast", True),  # A16
    "import_epigram": ("<=", 60, "absolute", "fast", False),    # A16: reported only
    "ready_mock": ("<=", 250, "absolute", "fast", True),
    "ready_local_warm": ("<=", 400, "absolute", "full", True),
    "idle_rss_mock": ("<=", 80, "absolute", "fast", True),
    "single_stream_vs_llama": (">=", 0.95, "ratio", "full", True),
    "conc16_vs_llama": (">=", 1.00, "ratio", "full", True),
    "ttft_warm_cold": (">=", 3.0, "ratio", "full", True),
    "ttft_warm_vs_llama": ("<=", 1.2, "ratio", "full", True),
    "gateway_cpu_per_request": ("<=", 350, "absolute", "fast", False),  # A15 amended: reported only
    "gateway_cpu_vs_floor": ("<=", CPU_RATIO, "ratio", "fast", True),  # A15, machine independent, gated in ci
    "gateway_p99_over_floor": ("<=", 2.0, "difference", "fast", False),  # A15: reported only
    "epigram_check_default": ("<=", 800, "absolute", "fast", True),
    "pii_redact_4k": ("<=", 25, "absolute", "fast", True),
    "byok_cpu_ratio": ("<=", 1.05, "ratio", "fast", True),
    "cache_hit_cpu_ratio": ("<=", 1.4, "ratio", "fast", True),
    "onnx_batch_speedup": (">=", 2.0, "ratio", "full", True),  # C++ engine level
    "pii_stream_4k": ("<=", 50, "absolute", "fast", True),
    "blocklist_4k": ("<=", 20, "absolute", "fast", True),
    "guard_injection_4k": ("<=", 200, "absolute", "fast", True),
    "guard_egress_4k": ("<=", 50, "absolute", "fast", True),
    "grammar_compile": ("<=", 20, "absolute", "fast", True),
    "grammar_decode_ratio": (">=", 0.80, "ratio", "full", True),
    "eval_mock_50": ("<=", 3, "absolute", "fast", True),
    "canary_cpu_ratio": ("<=", 1.02, "ratio", "fast", True),
    "prompt_render": ("<=", 20, "absolute", "fast", True),
}
GATED_FAST_OK = {"import_route_file": 15.0, "ready_mock": 200.0, "idle_rss_mock": 70.0,
                 "gateway_cpu_vs_floor": 1.2, "epigram_check_default": 500.0, "pii_redact_4k": 12.0,
                 "byok_cpu_ratio": 1.01, "cache_hit_cpu_ratio": 0.3, "pii_stream_4k": 30.0, "blocklist_4k": 10.0,
                 "guard_injection_4k": 100.0, "guard_egress_4k": 25.0,
                 "grammar_compile": 2.0, "eval_mock_50": 1.0, "canary_cpu_ratio": 1.0, "prompt_render": 3.0}


def test_budgets_toml_valid():
    budgets = {b["id"]: b for b in perf_gate.load_budgets()}
    assert set(budgets) == set(PLAN_3_12)
    for bid, (cmp, value, kind, set_name, gated) in PLAN_3_12.items():
        b = budgets[bid]
        assert (b["comparator"], b["value"], b["kind"], b["set"], b.get("gate", True)) == (cmp, value, kind, set_name, gated), bid
        assert b["metric"] and b["unit"] and b["note"], bid
        if kind == "absolute":
            assert b["machine"] == "m5-16g"


def _budgets():
    return perf_gate.load_budgets()


def test_evaluate_pass_fail():
    ok = dict(GATED_FAST_OK, import_epigram=50.0, gateway_p99_over_floor=1.5, gateway_cpu_per_request=1900.0)
    res = {r.id: r for r in perf_gate.evaluate(_budgets(), ok, "fast", "m5-16g")}
    assert {r.status for r in res.values() if r.id in GATED_FAST_OK} == {"pass"}
    assert set(res) == {*GATED_FAST_OK, "import_epigram", "gateway_p99_over_floor", "gateway_cpu_per_request"}
    assert res["gateway_cpu_per_request"].status == "info"  # A15 amended: reported only

    bad = dict(ok, import_route_file=60.1, gateway_cpu_vs_floor=1.41)
    res = {r.id: r for r in perf_gate.evaluate(_budgets(), bad, "fast", "m5-16g")}
    assert res["import_route_file"].status == "fail" and res["gateway_cpu_vs_floor"].status == "fail"
    assert res["ready_mock"].status == "pass"

    # boundary values pass; >= comparators fail below the limit; unmeasured model budgets are skipped
    full = dict(ok, import_route_file=60, single_stream_vs_llama=0.94, conc16_vs_llama=1.00)
    res = {r.id: r for r in perf_gate.evaluate(_budgets(), full, "full", "m5-16g")}
    assert res["import_route_file"].status == "pass"
    assert res["single_stream_vs_llama"].status == "fail"
    assert res["conc16_vs_llama"].status == "pass"
    assert res["ttft_warm_cold"].status == "skip"


def test_ci_profile_skips_absolute():
    m = {"import_route_file": 9999.0, "ready_mock": 9999.0, "idle_rss_mock": 9999.0, "epigram_check_default": 9999.0,
         "gateway_cpu_per_request": 9999.0, "gateway_cpu_vs_floor": 1.0}
    res = {r.id: r for r in perf_gate.evaluate(_budgets(), m, "fast", "ci")}
    assert [r.id for r in res.values() if r.kind == "absolute" and r.status not in ("report", "skip", "info")] == []
    assert res["gateway_cpu_vs_floor"].status == "pass"
    assert not any(r.gated_failure for r in res.values())
    m["gateway_cpu_vs_floor"] = CPU_RATIO + 0.01
    res = {r.id: r for r in perf_gate.evaluate(_budgets(), m, "fast", "ci")}
    assert res["gateway_cpu_vs_floor"].gated_failure


def test_report_only_budgets_never_gate():
    # A15, A16: plain `import epigram` and gateway p99 over the floor are information, under every profile
    m = dict(GATED_FAST_OK, import_epigram=9999.0, gateway_p99_over_floor=99.0)
    for profile in ("m5-16g", "ci"):
        res = {r.id: r for r in perf_gate.evaluate(_budgets(), m, "fast", profile)}
        assert res["import_epigram"].status == "info" and res["gateway_p99_over_floor"].status == "info"
        assert not any(r.gated_failure for r in res.values())


def test_route_import_budget_present():
    # A16: the gated import budget measures what a route file imports, net of interpreter start
    b = {b["id"]: b for b in _budgets()}["import_route_file"]
    assert (b["comparator"], b["value"], b["unit"], b.get("gate", True)) == ("<=", 60, "ms", True)
    assert "from epigram import chat, predict, cache, job, service, Context" in b["metric"]
    assert perf_gate.ROUTE_IMPORT == (
        "from epigram import chat, predict, cache, job, service, guard, GuardResult, Context")


def test_cpu_per_request_evaluation():
    # (floor p99, epigram p99, floor CPU us/request, epigram CPU us/request) per round; medians over the valid rounds
    attempts = [[(1.0, 2.0, 1500.0, 1900.0)], [(400.0, 9.0, 3000.0, 9000.0), (1.1, 2.5, 1400.0, 1820.0)],
                [(0.9, 2.1, 1600.0, 2400.0)]]
    g = perf_gate.aggregate_gateway(attempts)
    assert g["valid_rounds"] == 3 and g["invalid_attempts"] == 1  # the stalled attempt's CPU is not used
    assert g["epigram_rounds_cpu_us"] == [1900.0, 1820.0, 2400.0] and g["floor_rounds_cpu_us"] == [1500.0, 1400.0, 1600.0]
    assert g["epigram_cpu_us_per_request"] == 1900.0 and g["floor_cpu_us_per_request"] == 1500.0
    assert g["cpu_ratio_vs_floor"] == 1.3  # median of 1.267, 1.3, 1.5
    res = {r.id: r for r in perf_gate.evaluate(
        _budgets(), {"gateway_cpu_per_request": g["epigram_cpu_us_per_request"], "gateway_cpu_vs_floor": 1.0}, "fast", "m5-16g")}
    # A15 amended: absolute CPU per request is reported only; the ratio is the gate
    assert res["gateway_cpu_per_request"].status == "info" and res["gateway_cpu_per_request"].unit == "us"
    assert res["gateway_cpu_vs_floor"].status == "pass"
    # p99-only attempts (no CPU sample) leave the CPU values unmeasured
    g = perf_gate.aggregate_gateway([[(1.0, 2.0)]] * 3)
    assert g["epigram_cpu_us_per_request"] is None and g["cpu_ratio_vs_floor"] is None and g["diff_p99_ms"] == 1.0


def test_gateway_median_of_rounds():
    # (floor, epigram) per round; round 2 has an outlier epigram p99 that must not decide the median of differences
    attempts = [[(1.0, 2.0)], [(1.2, 10.7)], [(0.9, 2.1)], [(1.1, 2.2)], [(1.0, 2.1)]]
    g = perf_gate.aggregate_gateway(attempts)
    assert g["diff_rounds_ms"] == [1.0, 9.5, 1.2, 1.1, 1.1]
    assert g["diff_p99_ms"] == 1.1 and g["diff_spread_ms"] == [1.0, 9.5]
    assert g["valid_rounds"] == 5 and g["invalid_attempts"] == 0 and not g["unmeasurable"]


def test_gateway_invalid_round_uses_rerun():
    # round 0: floor stalled (400 ms > cap) on the first attempt, the rerun is clean and is the one used
    g = perf_gate.aggregate_gateway([[(400.0, 5.0), (1.0, 2.5)], [(1.0, 2.0)], [(1.0, 3.0)]], floor_cap_ms=50.0)
    assert g["invalid_attempts"] == 1 and g["valid_rounds"] == 3
    assert g["diff_rounds_ms"] == [1.5, 1.0, 2.0] and g["diff_p99_ms"] == 1.5


def test_gateway_unmeasurable_when_too_few_valid_rounds():
    bad = [(400.0, 5.0)] * 3  # 1 try + 2 reruns, all stalled
    g = perf_gate.aggregate_gateway([bad, bad, [(1.0, 2.0)], [(1.0, 2.0)]])
    assert g["valid_rounds"] == 2 and g["unmeasurable"] and g["diff_p99_ms"] is None
    budgets = perf_gate.load_budgets()
    out = perf_gate.evaluate(budgets, {"gateway_p99_over_floor": None}, "fast", "m5-16g", {"gateway_p99_over_floor"})
    r = next(r for r in out if r.id == "gateway_p99_over_floor")
    assert r.status == "unmeasurable" and r.is_unmeasurable and not r.gated_failure


def test_guard_benchmarks_measure_their_budgets():
    # One tiny run of each model-free guard benchmark, so the gate's keys and calls are known to work
    import guard_bench

    assert guard_bench.bench_pii(batches=1, per_batch=1)["pii_stream_4k"] > 0
    assert guard_bench.bench_blocklist(batches=1, per_batch=1)["blocklist_4k"] > 0
    assert guard_bench.bench_compile(runs=1)["grammar_compile"] > 0
    ids = {b["id"] for b in _budgets()}
    assert {"pii_stream_4k", "blocklist_4k", "grammar_compile", "grammar_decode_ratio"} <= ids


def test_improve_budgets_are_measured():
    # Each eval, canary and prompt budget has a benchmark mode in bench/improve_bench.py
    import improve_bench

    assert set(perf_gate.IMPROVE) <= {b["id"] for b in _budgets()}
    assert {which for which, _ in perf_gate.IMPROVE.values()} == set(improve_bench.BENCHES)


@pytest.mark.parametrize("name", ["guard_bench", "improve_bench", "m4_bench"])
def test_bench_scripts_run_every_mode_without_arguments(name, monkeypatch, capsys):
    """`make bench` passes no arguments: each script runs all its modes and exits 0."""
    module = __import__(name)
    monkeypatch.delenv("EPIGRAM_BENCH_MODEL", raising=False)
    monkeypatch.setattr(module, "BENCHES", {which: lambda which=which: {"ran": which} for which in module.BENCHES})
    monkeypatch.setattr(sys, "argv", [name])
    assert module.main() == 0
    ran = [json.loads(line)["ran"] for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert ran == [which for which in module.BENCHES if which != "decode"]  # decode needs a model
    monkeypatch.setattr(sys, "argv", [name, "nope"])
    assert module.main() == 2
