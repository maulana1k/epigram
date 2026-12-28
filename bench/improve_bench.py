"""Eval, canary and prompt micro-benchmarks for the performance gate. Prints one JSON object per benchmark.

    .venv/bin/python bench/improve_bench.py prompt   # prompt_render: p50 of Prompt.render, 2 KiB, 5 variables
    .venv/bin/python bench/improve_bench.py canary   # canary_cpu_ratio: request CPU with a canary / without
    .venv/bin/python bench/improve_bench.py eval     # eval_mock_50: `epigram eval`, 50 cases, mock model, wall time
    .venv/bin/python bench/improve_bench.py          # all of them, one JSON line each

`canary`: two apps in one process, identical except that one sets `canary` and `canary_weight = 0.1`; both models are
mocks, so the difference is the sticky pick and the record field. Each app gets the same requests from 20 tenants, so
both arms of the canary are exercised. Interleaved rounds of process CPU time; the result is the median of the per-round
ratios.

`eval`: a fresh project with one prompt and a 50-case suite (`contains` scorer); the time is the whole `epigram eval`
process (app startup included), median of the runs.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROMPT_BYTES = 2048
VARIABLES = ("customer", "question", "order", "product", "policy")
CASES = 50

MODELS = """
edition = "2026"

[models.fast]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
{canary}
[models.fast_next]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0

[limits.default]
requests_per_min = 1000000
tokens_per_min = 100000000
budget_usd_per_day = 1000000.0
budget_usd_per_month = 10000000.0
"""

ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


def bench_prompt(batches: int = 400, per_batch: int = 50) -> dict:
    from epigram.prompts import Prompt

    head = "".join(f"{{{{ {v} }}}}\n" for v in VARIABLES)
    line = "Answer in the customer's language and keep it short. "
    text = head + (line * (PROMPT_BYTES // len(line) + 1))[: PROMPT_BYTES - len(head.encode())]
    prompt = Prompt(name="bench", version="v1", text=text, variables=VARIABLES, sha256="0" * 64)
    values = {v: f"value of {v}" for v in VARIABLES}
    assert "{{" not in prompt.render(**values)
    times = []
    for _ in range(batches):
        t0 = time.perf_counter()
        for _ in range(per_batch):
            prompt.render(**values)
        times.append((time.perf_counter() - t0) / per_batch * 1e6)
    return {"prompt_render_us": round(statistics.median(times), 2), "bytes": len(text.encode()),
            "variables": len(VARIABLES)}


def _project(root: Path, canary: str) -> Path:
    (root / "app/routes").mkdir(parents=True)
    (root / "epigram.toml").write_text(MODELS.format(canary=canary), encoding="utf-8")
    (root / "app/routes/chat.py").write_text(ROUTE, encoding="utf-8")
    return root


def bench_canary(rounds: int = 9, requests: int = 300, tenants: int = 20) -> dict:
    from epigram import Epigram
    from epigram.runtime.auth import create_key
    from starlette.testclient import TestClient

    body = {"messages": [{"role": "user", "content": "Say hello"}], "stream": False}
    with tempfile.TemporaryDirectory(prefix="epigram-canary-bench-") as tmp:
        arms, stack = {}, []
        for arm, canary in (("plain", ""), ("canary", 'canary = "fast_next"\ncanary_weight = 0.1\n')):
            app = Epigram(_project(Path(tmp) / arm, canary), profile="test")
            client = TestClient(app.asgi())
            client.__enter__()
            stack.append(client)
            headers = []
            for n in range(tenants):
                raw, _ = client.portal.call(create_key, app.store, f"tenant-{n}", "api", "default")
                headers.append({"Authorization": f"Bearer {raw}"})
            for i in range(max(tenants, 50)):  # warm up
                r = client.post("/chat", json=body, headers=headers[i % tenants])
                assert r.status_code == 200, r.text
            arms[arm] = (client, headers)

        def cpu_per_request(arm: str) -> float:
            client, headers = arms[arm]
            t0 = time.process_time()
            for i in range(requests):
                client.post("/chat", json=body, headers=headers[i % tenants])
            return (time.process_time() - t0) / requests * 1e6

        ratios, plain_us, canary_us = [], [], []
        for i in range(rounds):
            order = ("plain", "canary") if i % 2 == 0 else ("canary", "plain")
            got = {a: cpu_per_request(a) for a in order}
            plain_us.append(got["plain"])
            canary_us.append(got["canary"])
            ratios.append(got["canary"] / got["plain"])
        for client in stack:
            client.__exit__(None, None, None)
    return {"canary_cpu_ratio": round(statistics.median(ratios), 4), "ratios": [round(r, 4) for r in ratios],
            "plain_cpu_us_per_request": round(statistics.median(plain_us), 1),
            "canary_cpu_us_per_request": round(statistics.median(canary_us), 1)}


def write_eval_project(root: Path, cases: int = CASES) -> Path:
    _project(root, "")
    (root / "prompts").mkdir()
    (root / "prompts/support.v1.md").write_text(
        '+++\nvariables = ["question"]\n+++\nAnswer the question: {{ question }}\n', encoding="utf-8")
    (root / "evals").mkdir()
    suite = ['prompt = "support"', 'model = "fast"']
    for n in range(cases):
        suite += ["", "[[cases]]", f'vars = {{ question = "Question number {n}" }}',
                  'expect = [{ scorer = "contains", value = "mock" }]']
    (root / "evals/bench.toml").write_text("\n".join(suite) + "\n", encoding="utf-8")
    return root


def bench_eval(runs: int = 5, cases: int = CASES) -> dict:
    epigram = str(Path(sys.executable).parent / "epigram")
    times = []
    with tempfile.TemporaryDirectory(prefix="epigram-eval-bench-") as tmp:
        root = write_eval_project(Path(tmp) / "app", cases)
        for _ in range(runs):
            t0 = time.perf_counter()
            res = subprocess.run([epigram, "--json", "eval", "bench"], cwd=root, capture_output=True, text=True,
                                 check=False, timeout=120)
            times.append(time.perf_counter() - t0)
            if res.returncode != 0:
                raise RuntimeError(f"epigram eval failed ({res.returncode}): {(res.stderr or res.stdout)[-2000:]}")
            got = json.loads(res.stdout)["data"]["candidate"]
            assert got["n"] == cases and got["score"] == 1.0, got
    return {"eval_mock_50_s": round(statistics.median(times), 3), "cases": cases,
            "runs_s": [round(t, 3) for t in times]}


BENCHES = {"prompt": bench_prompt, "canary": bench_canary, "eval": bench_eval}


def main() -> int:
    if len(sys.argv) > 2 or not set(sys.argv[1:]) <= set(BENCHES):
        print(__doc__, file=sys.stderr)
        return 2
    for which in sys.argv[1:] or BENCHES:  # `make bench` runs every script without arguments
        print(json.dumps(BENCHES[which]()), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
