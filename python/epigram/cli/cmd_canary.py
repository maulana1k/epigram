"""`epigram canary status [--json]`: compare each model with its canary.

Reads the event log and, when it exists, the feedback table; never the network, never `epigram.toml` writes (promotion
is a config edit). One row per version of each `[models.<name>] canary = "..."` pair:

- the model's row counts request records without `canary` whose model is in the model's chain;
- the canary's row counts records with `canary: true` whose model is in the canary's chain.

The model of a record is the served model, or for a failed request (no served model) the model of its first
`epigram.model` span. So a request a fallback answered, or that failed, stays in the arm it was routed to; requests
refused before any model call (auth, limits, validation) are not counted. `ERRORS` counts records with status 500 or above
or error code `schema_failed` (failures the model side can cause); `P50 MS` and `P95 MS` are request latencies;
`MEAN SCORE` is the mean feedback score (-1 to 1) of the arm's requests, joined by tenant and request id.
"""

from __future__ import annotations

import argparse
import math
import sqlite3
from typing import Any

from epigram.cli._common import emit, format_table, load

MODEL_ERROR_CODES = frozenset({"schema_failed"})


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("canary", parents=[common], help="compare models with their canaries")
    cmds = p.add_subparsers(dest="action", required=True, metavar="{status}")
    s = cmds.add_parser("status", parents=[common],
                        help="requests, error rate, latency, cost and feedback per version, from the event log")
    s.set_defaults(func=run_status)


def _chain(models: dict[str, Any], name: str) -> list[str]:
    order: list[str] = []

    def walk(n: str) -> None:
        if n in order or n not in models:
            return
        order.append(n)
        for f in models[n].fallback:
            walk(f)

    walk(name)
    return order


def _pct(sorted_values: list[float], q: float) -> float | None:
    """Nearest-rank percentile; None without values."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil(q * len(sorted_values)))
    return round(sorted_values[rank - 1], 3)


def _feedback(config: Any) -> dict[tuple[str, str], float]:
    """`(tenant_id, request_id) -> score` from the feedback table; empty when there is none yet."""
    from epigram.storage import db_path

    path = db_path(config)
    if not path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute("SELECT tenant_id, request_id, score FROM feedback").fetchall()
    except sqlite3.Error:  # no feedback table (migration 0007 not applied)
        return {}
    finally:
        conn.close()
    return {(str(t or ""), str(r)): float(s) for t, r, s in rows if s is not None}


def _records(config: Any) -> list[dict[str, Any]]:
    from epigram import _core
    from epigram.cli.cmd_logs import _records as drain
    from epigram.storage import events_dir

    directory = events_dir(config)
    if not directory.exists():
        return []
    out = []
    for r in drain(_core.EventLogReader.open(str(directory))):
        model = r.get("model") or _first_attempt(r)
        if model:
            r["model"] = model
            out.append(r)
    return out


def _first_attempt(rec: dict[str, Any]) -> str | None:
    """The model of a record's first `epigram.model` span (a failed request has no served model)."""
    trace = rec.get("trace")
    for s in (trace.get("spans") or []) if isinstance(trace, dict) else []:
        if isinstance(s, dict) and s.get("name") == "epigram.model":
            model = (s.get("attrs") or {}).get("model")
            return model if isinstance(model, str) else None
    return None


def _version(model: str, canary: bool, recs: list[dict[str, Any]], scores: dict[tuple[str, str], float],
             total: int) -> dict[str, Any]:
    lat = sorted(float(r.get("latency_ms") or 0.0) for r in recs)
    errors = sum(1 for r in recs if (r.get("status") or 0) >= 500 or r.get("error_code") in MODEL_ERROR_CODES)
    fb = [s for r in recs
          if (s := scores.get((str(r.get("tenant_id") or ""), str(r.get("request_id"))))) is not None]
    n = len(recs)
    return {
        "model": model,
        "canary": canary,
        "requests": n,
        "share": round(n / total, 4) if total else 0.0,
        "errors": errors,
        "error_rate": round(errors / n, 4) if n else 0.0,
        "p50_ms": _pct(lat, 0.50),
        "p95_ms": _pct(lat, 0.95),
        "cost_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in recs), 6),
        "feedback": len(fb),
        "feedback_mean": round(sum(fb) / len(fb), 4) if fb else None,
    }


def status(config: Any) -> list[dict[str, Any]]:
    """One entry per model with a canary: the pair, its weight and seed, and a row per version."""
    pairs = [(n, m) for n, m in config.models.items() if m.canary]
    if not pairs:
        return []
    records = _records(config)
    scores = _feedback(config)
    out = []
    for name, m in pairs:
        stable_chain, canary_chain = set(_chain(config.models, name)), set(_chain(config.models, m.canary))
        stable = [r for r in records if not r.get("canary") and r["model"] in stable_chain]
        canary = [r for r in records if r.get("canary") is True and r["model"] in canary_chain]
        total = len(stable) + len(canary)
        out.append({
            "model": name,
            "canary": m.canary,
            "canary_weight": m.canary_weight,
            "canary_seed": m.canary_seed,
            "versions": [_version(name, False, stable, scores, total), _version(m.canary, True, canary, scores, total)],
        })
    return out


def _fmt(v: float | None, spec: str) -> str:
    return "-" if v is None else format(v, spec)


def run_status(args: argparse.Namespace) -> int:
    config = load(args)
    pairs = status(config)

    def human() -> None:
        if not pairs:
            print("no model has a canary (set canary and canary_weight on a [models.<name>] entry)")
            return
        headers = ["VERSION", "CANARY", "REQUESTS", "SHARE", "ERRORS", "ERROR RATE", "P50 MS", "P95 MS", "COST USD",
                   "FEEDBACK", "MEAN SCORE"]
        for i, p in enumerate(pairs):
            if i:
                print()
            print(f"{p['model']} -> {p['canary']} (canary_weight {p['canary_weight']:g})")
            rows = [
                (v["model"], "yes" if v["canary"] else "no", v["requests"], f"{v['share']:.1%}", v["errors"],
                 f"{v['error_rate']:.1%}", _fmt(v["p50_ms"], ".1f"), _fmt(v["p95_ms"], ".1f"),
                 f"{v['cost_usd']:.6f}", v["feedback"], _fmt(v["feedback_mean"], ".2f"))
                for v in p["versions"]
            ]
            print(format_table(headers, rows))

    return emit(args, command="canary status", ok=True, data={"canaries": pairs}, human=human)
