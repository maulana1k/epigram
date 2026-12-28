"""Performance gate (decision A11): measure, compare with bench/budgets.toml, exit 1 if a gated budget fails.

    .venv/bin/python bench/perf_gate.py --set fast|full --profile m5-16g|ci [--json] [--out FILE]

fast set (no model, runs in CI): route-file import time (`from epigram import chat, guard, GuardResult, Context` and the rest of a route file's names, decision A16) and
plain `import epigram` time (reported), time to ready and idle RSS of a mock-model app, gateway server CPU time per request
(decision A15) absolute and as a ratio to the bare-Starlette floor, gateway p99 over the floor (reported), `epigram check`
time on a fresh chat project, PII redaction time on a 4 KiB prompt and the tenant-key (BYOK) CPU ratio
(bench/m4_bench.py), and the guard benchmarks (bench/guard_bench.py): streaming PII masking, a 1,000-phrase
blocklist, the injection rules and the egress scanner over 4 KiB, and the grammar compile time, and the improve benchmarks (bench/improve_bench.py): prompt
rendering, the CPU ratio with a canary configured and `epigram eval` on 50 mock cases. Gateway values are medians over interleaved floor/epigram rounds.
full set: the fast set plus the ONNX micro-batching speedup at the C++ engine level (bench/onnx_batch_bench.cpp, built
as `epigram_onnx_bench` in build/dev; needs the onnxruntime wheel), the grammar decode ratio (bench/guard_bench.py decode, needs EPIGRAM_BENCH_MODEL) and the model benchmarks (bench/compare_llama_server.py, needs EPIGRAM_BENCH_MODEL and
`make bench-server`); they are skipped with a message when the model is not set.
Exit code: 0 pass, 1 a gated budget failed, 3 a budget was unmeasurable (too few valid gateway rounds: machine too busy).
Profile `m5-16g` gates every budget. Profile `ci` gates only ratio and difference budgets; absolute ones are reported.
A budget with `gate = false` is information only under every profile (status INFO).
"""

from __future__ import annotations

import argparse
import json
import operator
import os
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as common

BUDGETS = Path(__file__).resolve().parent / "budgets.toml"
REPO = Path(__file__).resolve().parent.parent
EPIGRAM = [str(Path(sys.executable).parent / "epigram")]  # the console script next to the interpreter
COMPARATORS = {"<=": operator.le, ">=": operator.ge}
KINDS = ("absolute", "ratio", "difference")
SETS = ("fast", "full")


# --------------------------------------------------------------------------- budgets and evaluation (pure)
def load_budgets(path: Path = BUDGETS) -> list[dict]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        raise ValueError("budgets.toml: unsupported schema_version")
    budgets = data["budget"]
    for b in budgets:
        for key in ("id", "metric", "comparator", "value", "unit", "kind", "set", "note"):
            if key not in b:
                raise ValueError(f"budget {b.get('id', '?')}: missing {key}")
        if b["comparator"] not in COMPARATORS or b["kind"] not in KINDS or b["set"] not in SETS:
            raise ValueError(f"budget {b['id']}: bad comparator, kind or set")
        if b["kind"] == "absolute" and b.get("machine") not in data.get("machine", {}):
            raise ValueError(f"budget {b['id']}: absolute budget needs a known machine profile")
        if not isinstance(b.get("gate", True), bool):
            raise TypeError(f"budget {b['id']}: gate must be true or false")
    return budgets


@dataclass
class Result:
    id: str
    measured: float | None
    comparator: str
    limit: float
    unit: str
    kind: str
    # pass | fail | report (absolute under profile ci, not gated) | info (gate = false: never gated) | skip (not measured)
    # | unmeasurable
    status: str
    note: str = ""

    @property
    def is_unmeasurable(self) -> bool:
        return self.status == "unmeasurable"

    @property
    def gated_failure(self) -> bool:
        return self.status == "fail"


def evaluate(budgets: list[dict], measurements: dict[str, float | None], set_name: str, profile: str,
             unmeasurable: frozenset[str] | set[str] = frozenset()) -> list[Result]:
    """Compare measurements with budgets. A missing measurement is `skip`; a budget in `unmeasurable` (the measurement ran
    but was too disturbed to trust) is `unmeasurable`. Profile `ci` never gates absolute budgets; a budget with
    `gate = false` is never gated (`info`)."""
    out = []
    for b in budgets:
        if set_name == "fast" and b["set"] == "full":
            continue
        got = measurements.get(b["id"])
        if b["id"] in unmeasurable:
            status = "unmeasurable"
        elif got is None:
            status = "skip"
        else:
            ok = COMPARATORS[b["comparator"]](got, b["value"])
            if not b.get("gate", True):
                status = "info"
            elif b["kind"] == "absolute" and profile != b.get("machine"):
                status = "report"
            else:
                status = "pass" if ok else "fail"
        out.append(Result(b["id"], got, b["comparator"], b["value"], b["unit"], b["kind"], status, b["note"]))
    return out


def render_table(results: list[Result]) -> str:
    rows = [("budget", "measured", "limit", "result"), ("---", "---", "---", "---")]
    for r in results:
        m = "n/a" if r.measured is None else f"{r.measured:.3f} {r.unit}"
        rows.append((r.id, m, f"{r.comparator} {r.limit} {r.unit}", r.status.upper()))
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(row, widths)) for row in rows)


# --------------------------------------------------------------------------- measurements
def _wall_ms(cmd: list[str], env: dict | None = None) -> float:
    start = time.perf_counter()
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    return (time.perf_counter() - start) * 1000


# what a route file imports (decision A16), the guard names included
ROUTE_IMPORT = "from epigram import chat, predict, cache, job, service, guard, GuardResult, Context"


def measure_import(runs: int = 10) -> dict:
    """Wall time of `python -c "<code>"` minus `python -c pass`, best of `runs` (fresh subprocess each), for the route-file
    import (gated, decision A16) and plain `import epigram` (reported)."""
    base = min(_wall_ms([sys.executable, "-c", "pass"]) for _ in range(runs))
    full = min(_wall_ms([sys.executable, "-c", "import epigram"]) for _ in range(runs))
    route = min(_wall_ms([sys.executable, "-c", ROUTE_IMPORT]) for _ in range(runs))
    return {"interpreter_ms": round(base, 1), "import_total_ms": round(full, 1), "import_ms": round(max(full - base, 0.0), 1),
            "route_total_ms": round(route, 1), "route_ms": round(max(route - base, 0.0), 1)}


def new_project(parent: Path, template: str) -> Path:
    root = parent / f"app-{template}"
    subprocess.run([*EPIGRAM, "new", str(root), "--template", template, "--agent", "none"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO)
    return root


def _tree_rss_mb(pid: int) -> float:
    """RSS of the process and its children, MB (1 MB = 10^6 bytes), from `ps`."""
    pids = [pid]
    kids = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True, check=False).stdout.split()
    pids += [int(k) for k in kids]
    total_kb = 0
    for p in pids:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(p)], capture_output=True, text=True, check=False).stdout.strip()
        total_kb += int(out) if out else 0
    return total_kb * 1024 / 1e6


def measure_ready(root: Path, rss: bool) -> dict:
    """Start `epigram run` on a free port, time until /healthz answers 200 (polling every 5 ms), then idle RSS."""
    import httpx

    port = common.free_port()
    start = time.perf_counter()
    proc = common.popen([*EPIGRAM, "run", "--root", str(root), "--port", str(port), "--host", "127.0.0.1"])
    try:
        url = f"http://127.0.0.1:{port}/healthz"
        deadline = start + 120
        with httpx.Client(timeout=1.0) as client:
            while True:
                if proc.poll() is not None:
                    raise RuntimeError(f"epigram run exited early ({proc.returncode}): {common.log_tail(proc)}")
                if time.perf_counter() > deadline:
                    raise RuntimeError("epigram run not ready after 120 s")
                try:
                    if client.get(url).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.005)
        ready_ms = (time.perf_counter() - start) * 1000
        out = {"ready_ms": round(ready_ms, 1)}
        if rss:
            time.sleep(1.0)  # let startup settle: idle RSS
            out["rss_mb"] = round(_tree_rss_mb(proc.pid), 1)
        return out
    finally:
        common.stop(proc)


def measure_check(root: Path, runs: int = 5) -> float:
    """Median wall time of `epigram check` (default checks) over `runs` warm runs, after one warm-up run."""
    cmd = [*EPIGRAM, "check", "--root", str(root)]
    subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        times.append((time.perf_counter() - start) * 1000)
    return round(common.median(times), 1)


MIN_VALID_ROUNDS = 3
EXIT_FAIL, EXIT_UNMEASURABLE = 1, 3


def aggregate_gateway(attempts: list[list[tuple[float, ...]]], floor_cap_ms: float = 50.0,
                      min_valid: int = MIN_VALID_ROUNDS) -> dict:
    """Paired rounds. `attempts[r]` holds the attempts tried for round r (a rerun follows an invalid attempt), each
    (floor p99 ms, epigram p99 ms) or (floor p99 ms, epigram p99 ms, floor server CPU us/request, epigram server CPU
    us/request). An attempt is invalid if its floor p99 exceeds `floor_cap_ms`: the bare floor stalled, so the machine was
    disturbed. A round uses its first valid attempt, else it is invalid. Over the valid rounds: `diff_p99_ms` is the
    median of the per-round (epigram - floor) p99 differences (reported, decision A15), `epigram_cpu_us_per_request` the
    median epigram server CPU time per request (gated, decision A15) and `cpu_ratio_vs_floor` the median per-round ratio of
    epigram to floor CPU per request. All three are None (unmeasurable) when fewer than `min_valid` rounds are valid."""
    used: list[tuple[float, ...]] = []
    invalid_attempts = 0
    for round_attempts in attempts:
        for attempt in round_attempts:
            if attempt[0] <= floor_cap_ms:
                used.append(attempt)
                break
            invalid_attempts += 1
    diffs = [round(a[1] - a[0], 3) for a in used]
    ok = len(used) >= min_valid
    cpu = [a for a in used if len(a) >= 4]
    cpu_ok = ok and len(cpu) == len(used)
    out = {"rounds": len(attempts), "valid_rounds": len(used), "invalid_attempts": invalid_attempts,
           "floor_cap_ms": floor_cap_ms, "min_valid_rounds": min_valid,
           "attempts_p99_ms": [[list(p) for p in r] for r in attempts],
           "floor_rounds_p99_ms": [a[0] for a in used], "epigram_rounds_p99_ms": [a[1] for a in used],
           "diff_rounds_ms": diffs, "unmeasurable": not ok,
           "diff_p99_ms": round(common.median(diffs), 3) if ok else None,
           "floor_rounds_cpu_us": [a[2] for a in cpu], "epigram_rounds_cpu_us": [a[3] for a in cpu],
           "epigram_cpu_us_per_request": round(common.median([a[3] for a in cpu]), 1) if cpu_ok else None,
           "floor_cpu_us_per_request": round(common.median([a[2] for a in cpu]), 1) if cpu_ok else None,
           "cpu_ratio_vs_floor": (round(common.median([a[3] / a[2] for a in cpu if a[2] > 0]), 3)
                                  if cpu_ok and all(a[2] > 0 for a in cpu) else None)}
    if used:
        out["diff_spread_ms"] = [min(diffs), max(diffs)]
        out["floor_p99_ms"] = round(common.median([a[0] for a in used]), 3)
        out["epigram_p99_ms"] = round(common.median([a[1] for a in used]), 3)
    return out


def measure_gateway(clients: int, requests: int, rounds: int = 5, floor_cap_ms: float = 50.0, reruns: int = 2) -> dict:
    """Same load against the bare Starlette floor and the epigram app (reuses bench/gateway_load.py), interleaved floor,
    epigram, floor, epigram, ... for `rounds` rounds (each run starts a fresh server and discards its warm-up). An invalid
    round (floor p99 above `floor_cap_ms`) is rerun up to `reruns` extra times."""
    import gateway_load

    attempts: list[list[tuple[float, ...]]] = []
    for _ in range(rounds):
        tried: list[tuple[float, ...]] = []
        for _try in range(1 + reruns):
            floor = gateway_load.run_variant("baseline", clients, requests)
            epigram = gateway_load.run_variant("epigram", clients, requests)
            tried.append((floor["added_ms"]["p99"], epigram["added_ms"]["p99"],
                          floor["server_cpu_us_per_request"], epigram["server_cpu_us_per_request"]))
            if floor["added_ms"]["p99"] <= floor_cap_ms:
                break
        attempts.append(tried)
    return aggregate_gateway(attempts, floor_cap_ms)


def measure_m4(which: str) -> dict:
    """Run bench/m4_bench.py `pii`, `byok` or `cache` in a fresh interpreter and read its JSON line."""
    res = subprocess.run([sys.executable, str(REPO / "bench/m4_bench.py"), which], check=True, capture_output=True,
                         text=True)
    return json.loads(res.stdout.strip().splitlines()[-1])


def measure_guard(which: str) -> dict:
    """Run bench/guard_bench.py `pii`, `blocklist`, `injection`, `egress`, `compile` or `decode` in a fresh interpreter,
    read its JSON line."""
    res = subprocess.run([sys.executable, str(REPO / "bench/guard_bench.py"), which], check=True, capture_output=True,
                         text=True)
    return json.loads(res.stdout.strip().splitlines()[-1])


def measure_improve(which: str) -> dict:
    """Run bench/improve_bench.py `prompt`, `canary` or `eval` in a fresh interpreter, read its JSON line."""
    res = subprocess.run([sys.executable, str(REPO / "bench/improve_bench.py"), which], check=True, capture_output=True,
                         text=True)
    return json.loads(res.stdout.strip().splitlines()[-1])


# budget id -> (improve_bench.py mode, key of its JSON line)
IMPROVE = {"prompt_render": ("prompt", "prompt_render_us"), "canary_cpu_ratio": ("canary", "canary_cpu_ratio"),
           "eval_mock_50": ("eval", "eval_mock_50_s")}


def measure_models(parent: Path) -> tuple[dict, str | None]:
    """Run compare_llama_server.py and read its JSON. Returns (measurements, skip reason)."""
    model = os.environ.get("EPIGRAM_BENCH_MODEL")
    if not model or not Path(model).is_file():
        return {}, "EPIGRAM_BENCH_MODEL not set to a GGUF file: model budgets skipped"
    server = REPO / "build/bench-server/bin/llama-server"
    if not server.exists():
        return {}, "build/bench-server/bin/llama-server missing (run `make bench-server`): model budgets skipped"
    since = time.time()
    subprocess.run([sys.executable, str(REPO / "bench/compare_llama_server.py"), "--note", "perf-gate"], check=True)
    files = [p for p in common.RESULTS_DIR.glob("compare-*.json") if p.stat().st_mtime >= since - 1]
    if not files:
        return {}, "compare_llama_server.py wrote no result file: model budgets skipped"
    subj = json.loads(max(files, key=lambda p: p.stat().st_mtime).read_text(encoding="utf-8"))["subjects"]
    http, ref = subj["epigram-http"], subj["llama-server"]
    m = {
        "single_stream_vs_llama": http["single"]["decode_tps_median"] / ref["single"]["decode_tps_median"],
        "conc16_vs_llama": http["conc16"]["aggregate_tps_median"] / ref["conc16"]["aggregate_tps_median"],
        "ttft_warm_cold": http["prefix"]["speedup_cold_over_warm"],
        "ttft_warm_vs_llama": http["prefix"]["warm_ttft_ms_median"] / ref["prefix"]["warm_ttft_ms_median"],
    }
    # local warm ready: first start is cold (compiles shaders, fills the page cache), the second is the warm one
    root = new_project(parent, "local")
    (root / "models").mkdir(exist_ok=True)
    link = root / "models/model.gguf"
    link.unlink(missing_ok=True)
    link.symlink_to(Path(model).resolve())
    measure_ready(root, rss=False)
    m["ready_local_warm"] = measure_ready(root, rss=False)["ready_ms"]
    return m, None


def measure_onnx() -> tuple[dict, str | None]:
    """Build `epigram_onnx_bench` in build/dev (configured like `make test-core`) and run it on the tiny_mlp fixture.
    Returns (its JSON report, skip reason)."""
    try:
        from epigram.errors import CoreError
        from epigram.models.onnx import find_library

        library = find_library()
    except (ImportError, CoreError) as exc:
        return {}, f"ONNX Runtime not available ({exc}): onnx_batch_speedup skipped"
    cmake = Path(sys.executable).parent / "cmake"
    cmake_cmd = str(cmake) if cmake.exists() else "cmake"
    build = REPO / "build/dev"
    try:
        if not (build / "CMakeCache.txt").exists():
            subprocess.run([cmake_cmd, "-S", str(REPO), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
                            f"-DPython_EXECUTABLE={sys.executable}"], check=True, capture_output=True)
        subprocess.run([cmake_cmd, "--build", str(build), "-j", str(os.cpu_count() or 4), "--target", "epigram_onnx_bench"],
                       check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        return {}, f"epigram_onnx_bench could not be built ({exc}): onnx_batch_speedup skipped"
    res = subprocess.run([str(build / "epigram_onnx_bench"), "--library", library, "--model",
                          str(REPO / "tests/fixtures/onnx/tiny_mlp.onnx")], check=True, capture_output=True, text=True)
    return json.loads(res.stdout.strip().splitlines()[-1]), None


def run_gate(set_name: str, profile: str, clients: int, requests: int, rounds: int = 5, floor_cap_ms: float = 50.0) -> dict:
    measurements: dict[str, float | None] = {}
    detail: dict = {}
    notes: list[str] = []
    unmeasurable: set[str] = set()
    detail["import"] = measure_import()
    measurements["import_route_file"] = detail["import"]["route_ms"]
    measurements["import_epigram"] = detail["import"]["import_ms"]
    with tempfile.TemporaryDirectory(prefix="epigram-perf-") as tmp:
        parent = Path(tmp)
        chat = new_project(parent, "chat")
        ready = measure_ready(chat, rss=True)
        detail["ready_mock"] = ready
        measurements["ready_mock"] = ready["ready_ms"]
        measurements["idle_rss_mock"] = ready["rss_mb"]
        measurements["epigram_check_default"] = measure_check(chat)
        detail["pii"] = measure_m4("pii")
        measurements["pii_redact_4k"] = detail["pii"]["pii_redact_4k_us"]
        detail["byok"] = measure_m4("byok")
        measurements["byok_cpu_ratio"] = detail["byok"]["byok_cpu_ratio"]
        detail["cache"] = measure_m4("cache")
        measurements["cache_hit_cpu_ratio"] = detail["cache"]["cache_hit_cpu_ratio"]
        for which, key in (("pii", "pii_stream_4k"), ("blocklist", "blocklist_4k"),
                           ("injection", "guard_injection_4k"), ("egress", "guard_egress_4k"),
                           ("compile", "grammar_compile")):
            detail[f"guard_{which}"] = measure_guard(which)
            measurements[key] = detail[f"guard_{which}"][key]
        for budget, (which, key) in IMPROVE.items():
            detail[f"improve_{which}"] = measure_improve(which)
            measurements[budget] = detail[f"improve_{which}"][key]
        detail["gateway"] = measure_gateway(clients, requests, rounds, floor_cap_ms)
        gw = detail["gateway"]
        measurements["gateway_p99_over_floor"] = gw["diff_p99_ms"]
        measurements["gateway_cpu_per_request"] = gw["epigram_cpu_us_per_request"]
        measurements["gateway_cpu_vs_floor"] = gw["cpu_ratio_vs_floor"]
        if gw["unmeasurable"]:
            unmeasurable.update(("gateway_p99_over_floor", "gateway_cpu_per_request", "gateway_cpu_vs_floor"))
        if set_name == "full":
            onnx, skipped = measure_onnx()
            if onnx:
                detail["onnx"] = onnx
                measurements["onnx_batch_speedup"] = onnx["onnx_batch_speedup"]
            if skipped:
                notes.append(skipped)
            model = os.environ.get("EPIGRAM_BENCH_MODEL")
            if model and Path(model).is_file():
                detail["guard_decode"] = measure_guard("decode")
                measurements["grammar_decode_ratio"] = detail["guard_decode"]["grammar_decode_ratio"]
            else:
                notes.append("EPIGRAM_BENCH_MODEL not set to a GGUF file: grammar_decode_ratio skipped")
            models, skipped = measure_models(parent)
            measurements.update(models)
            if skipped:
                notes.append(skipped)
    results = evaluate(load_budgets(), measurements, set_name, profile, unmeasurable)
    return {"set": set_name, "profile": profile, "date": common.today(), "machine": common.machine(),
            "detail": detail, "notes": notes, "results": [asdict(r) for r in results],
            "ok": not any(r.gated_failure for r in results),
            "unmeasurable": [r.id for r in results if r.is_unmeasurable]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", choices=SETS, default="fast")
    ap.add_argument("--profile", choices=["m5-16g", "ci"], default="m5-16g")
    ap.add_argument("--json", action="store_true", help="print the report as JSON instead of a table")
    ap.add_argument("--out", type=Path, help="also write the JSON report to this file")
    ap.add_argument("--clients", type=int, default=100, help="gateway load: concurrent clients")
    ap.add_argument("--requests", type=int, default=10, help="gateway load: requests per client")
    ap.add_argument("--gateway-rounds", type=int, default=5, help="gateway load: interleaved floor/epigram rounds (median gated)")
    ap.add_argument("--gateway-floor-cap-ms", type=float, default=50.0,
                    help="gateway load: a round is invalid (rerun, at most 2 extra times) if the floor p99 exceeds this")
    args = ap.parse_args()

    t0 = time.perf_counter()
    report = run_gate(args.set, args.profile, args.clients, args.requests, args.gateway_rounds, args.gateway_floor_cap_ms)
    report["wall_s"] = round(time.perf_counter() - t0, 1)
    if args.out:
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        d = report["detail"]
        i = d["import"]
        print(f"route-file import ({ROUTE_IMPORT}): {i['route_total_ms']} ms total, net {i['route_ms']} ms;"
              f" import epigram: {i['import_total_ms']} ms total, net {i['import_ms']} ms;"
              f" interpreter startup {i['interpreter_ms']} ms")
        g = d["gateway"]
        print(f"gateway: {g['valid_rounds']} valid of {g['rounds']} rounds ({g['invalid_attempts']} invalid attempts, floor cap"
              f" {g['floor_cap_ms']} ms); per-round epigram-minus-floor p99 diff: {g['diff_rounds_ms']}")
        if g["valid_rounds"]:
            print(f"  epigram p99 {g['epigram_rounds_p99_ms']}, floor p99 {g['floor_rounds_p99_ms']}, diff min/max"
                  f" {g['diff_spread_ms'][0]}/{g['diff_spread_ms'][1]}")
            print(f"  server CPU us/request: epigram {g['epigram_rounds_cpu_us']}, floor {g['floor_rounds_cpu_us']}\n")
        print(render_table([Result(**r) for r in report["results"]]))
        for n in report["notes"]:
            print(f"note: {n}")
        print(f"\nwall time: {report['wall_s']} s")
        if report["unmeasurable"]:
            print(f"UNMEASURABLE: {', '.join(report['unmeasurable'])}: fewer than {MIN_VALID_ROUNDS} valid rounds, the machine"
                  " was too busy to measure (exit 3). Rerun on an idle machine.")
        verdict = "FAIL" if not report["ok"] else "UNMEASURABLE" if report["unmeasurable"] else "PASS"
        print(f"perf-gate ({args.set}, profile {args.profile}): {verdict}")
    if not report["ok"]:
        return EXIT_FAIL
    return EXIT_UNMEASURABLE if report["unmeasurable"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
