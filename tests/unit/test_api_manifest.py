from __future__ import annotations

import argparse
import json

from epigram import api_manifest
from epigram.cli import cmd_api
from epigram.diagnostics import Diagnostic


def test_manifest_current() -> None:
    committed = api_manifest.MANIFEST_PATH.read_text(encoding="utf-8")
    assert api_manifest.render(api_manifest.build()) == committed, (
        "the public API changed; regenerate the manifest with `python -m epigram.api_manifest --write` "
        "(or `make api-manifest`) and commit python/epigram/api_manifest.json"
    )


def test_symbol_lookup() -> None:
    import epigram

    m = api_manifest.build()
    import epigram.pii

    sub = {f"{prefix}.{n}" for prefix, (mod, _) in api_manifest.SUBMODULES.items()
           for n in __import__(mod, fromlist=["__all__"]).__all__}
    assert {f"pii.{n}" for n in epigram.pii.__all__} <= sub
    assert {"observe.Trace", "observe.SpanHandle", "byok.Secret", "byok.SecretStore", "byok.KeySource"} <= sub
    assert set(m["symbols"]) == set(epigram.__all__) | sub
    scan = api_manifest.lookup("pii.scan", m)
    assert isinstance(scan, dict) and scan["kind"] == "function" and scan["stability"] == "stable"
    chat = api_manifest.lookup("chat", m)
    assert isinstance(chat, dict) and chat["kind"] == "decorator" and chat["stability"] == "stable"
    assert [o["name"] for o in chat["options"]] == [
        "model", "prompt", "max_tokens", "temperature",
        "unsafe_public", "unsafe_no_limits", "unsafe_no_budget", "unsafe_no_timeout", "unsafe_no_guard",
        "unsafe_client_system",
    ]
    assert chat["options"][0]["required"] and chat["options"][1]["default"] == "None"
    assert api_manifest.lookup("Epigram", m)["kind"] == "class"  # type: ignore[index]
    dotted = api_manifest.lookup("Epigram.add_route", m)
    assert isinstance(dotted, dict) and dotted["kind"] == "method"
    assert api_manifest.build() == api_manifest.build()  # deterministic


def test_did_you_mean() -> None:
    d = api_manifest.lookup("chta")
    assert isinstance(d, Diagnostic) and d.code == "F401"
    assert d.hint and "'chat'" in d.hint
    d = api_manifest.lookup("Epigram.add_rout")
    assert isinstance(d, Diagnostic) and d.hint and "Epigram.add_route" in d.hint
    d = api_manifest.lookup("pii.sca")
    assert isinstance(d, Diagnostic) and d.hint and "pii.scan" in d.hint
    d = api_manifest.lookup("zzzzzz")
    assert isinstance(d, Diagnostic) and d.code == "F401"


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    ap = argparse.ArgumentParser()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    cmd_api.add_parser(ap.add_subparsers(dest="cmd"), common)
    args = ap.parse_args(["api", *argv])
    code = args.func(args)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_api(capsys) -> None:
    code, out, _ = _run(capsys)
    assert code == 0 and "chat" in out and "decorator" in out
    code, out, _ = _run(capsys, "chat", "--json")
    payload = json.loads(out)
    assert code == 0 and payload["command"] == "api" and payload["data"]["name"] == "chat"
    code, _, err = _run(capsys, "chta")
    assert code == 1 and "F401" in err and "chat" in err
