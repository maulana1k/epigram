"""M4 checks: rules F506 and F507 through `epigram check`, policy F804 and F805, ledger kinds `shared_cache` and
`text_export`, and `epigram doctor` checks for tenant keys (F108, F113), ONNX Runtime (F113) and OTLP reachability.
All values are synthetic; provider keys and master keys are generated per run.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from _harness import write_app
from epigram.check.engine import run_check

EPIGRAM = str(Path(sys.executable).parent / "epigram")

BASE = """
edition = "2026"

[models.fast]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
"""

CHAT = """
from epigram import Chat, Context, chat


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    return ctx.model.stream(req.messages)
"""

SHARED_CACHE = """
import epigram
from epigram import Chat, Context, chat


@epigram.cache(exact=True, ttl="1h", per_tenant=False)
@chat(model="fast")
async def post(req: Chat, ctx: Context):
    return ctx.model.stream(req.messages)
"""

OTLP_TEXT = '\n[observe.otlp]\nendpoint = "http://127.0.0.1:4318"\ninclude_text = true\n'


def codes(result, code: str):
    return [d for d in result.diagnostics if d.code == code]


def test_f804_shared_cache_and_ledger(tmp_path):
    root = write_app(tmp_path / "p", BASE, {"app/routes/faq.py": SHARED_CACHE, "app/routes/chat.py": CHAT})
    result = run_check(root)
    (f804,) = codes(result, "F804")
    assert (f804.file, f804.line, f804.severity) == ("app/routes/faq.py", 6, "warning")
    entries = [e for e in result.index.extra["ledger"] if e["kind"] == "shared_cache"]
    assert [e["where"] for e in entries] == ["app/routes/faq.py:6"]
    # per_tenant=True (the default) is not reported
    (root / "app/routes/faq.py").write_text(SHARED_CACHE.replace("per_tenant=False", "per_tenant=True"))
    result = run_check(root)
    assert codes(result, "F804") == []
    assert not [e for e in result.index.extra["ledger"] if e["kind"] == "shared_cache"]


def test_f805_text_export_and_ledger(tmp_path):
    root = write_app(tmp_path / "p", BASE + OTLP_TEXT, {"app/routes/chat.py": CHAT})
    result = run_check(root)
    (f805,) = codes(result, "F805")
    lines = (root / "epigram.toml").read_text().splitlines()
    assert f805.file == "epigram.toml" and lines[f805.line - 1].startswith("include_text")
    assert [e["kind"] for e in result.index.extra["ledger"] if e["kind"] == "text_export"] == ["text_export"]
    # include_text without an endpoint sends nothing: not reported
    root2 = write_app(tmp_path / "q", BASE + "\n[observe.otlp]\ninclude_text = true\n", {"app/routes/chat.py": CHAT})
    assert codes(run_check(root2), "F805") == []


def test_f506_f507_in_epigram_check(tmp_path):
    bad = CHAT.replace("from epigram import", 'import os\n\nKEY = os.getenv("OPENAI_API_KEY")\nNIK = "9946542604415789"\n'
                                         "from epigram import")
    root = write_app(tmp_path / "p", BASE, {"app/routes/chat.py": bad})
    result = run_check(root)
    assert [d.line for d in codes(result, "F507")] == [4]
    (f506,) = codes(result, "F506")
    assert f506.line == 5 and "9946542604415789" not in f506.render()


def test_new_project_has_no_new_warnings(tmp_path):
    root = tmp_path / "fresh"
    assert subprocess.run([EPIGRAM, "new", str(root)], capture_output=True, check=False).returncode == 0
    result = run_check(root)
    assert not [d for d in result.diagnostics if d.code in ("F506", "F507", "F804", "F805")]


# -- epigram doctor -----------------------------------------------------------------------------------------------------
TENANT_TOML = """
edition = "2026"

[providers.openai]
api_key_env = "EPIGRAM_T63_OPENAI_KEY"

[models.fast]
provider = "openai"
name = "<model-id>"
key_source = "tenant"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
"""


def doctor(root: Path, **env: str) -> tuple[subprocess.CompletedProcess, dict]:
    full = {k: v for k, v in os.environ.items() if not k.startswith("EPIGRAM_MASTER_KEY")}
    full.update(env)
    res = subprocess.run([EPIGRAM, "doctor", "--json"], cwd=root, capture_output=True, text=True, check=False,
                         timeout=120, env=full)
    assert res.stdout.count("\n") == 1, res.stdout + res.stderr
    return res, json.loads(res.stdout)


def random_key() -> str:
    return "sk-" + base64.urlsafe_b64encode(os.urandom(24)).decode()  # generated, never a real key


def test_doctor_master_key_f108(tmp_path):
    pytest.importorskip("cryptography")
    root = write_app(tmp_path / "p", TENANT_TOML, {"app/routes/chat.py": CHAT})
    provider_key = random_key()
    res, obj = doctor(root, EPIGRAM_T63_OPENAI_KEY=provider_key)
    assert res.returncode == 1 and obj["ok"] is False
    assert [d["code"] for d in obj["diagnostics"]] == ["F108"]
    assert "EPIGRAM_MASTER_KEY" in obj["diagnostics"][0]["message"]
    master = base64.b64encode(os.urandom(32)).decode()
    res, obj = doctor(root, EPIGRAM_T63_OPENAI_KEY=provider_key, EPIGRAM_MASTER_KEY=master)
    assert res.returncode == 0, obj
    assert any("master key loads" in c["message"] for c in obj["data"]["checks"])
    res, obj = doctor(root, EPIGRAM_T63_OPENAI_KEY=provider_key, EPIGRAM_MASTER_KEY="not-base64-32-bytes")
    assert res.returncode == 1 and [d["code"] for d in obj["diagnostics"]] == ["F108"]
    for text in (res.stdout, res.stderr):
        assert master not in text and provider_key not in text


def test_doctor_onnx_library_missing_f113(tmp_path):
    toml = BASE + '\n[models.clf]\nprovider = "onnx"\npath = "models/clf.onnx"\nonnx_library = "lib/missing.dylib"\n' \
        "price_per_call = 0\n"
    root = write_app(tmp_path / "p", toml, {"app/routes/chat.py": CHAT})
    _, obj = doctor(root)
    assert "F113" in [d["code"] for d in obj["diagnostics"]], obj
    assert any("onnx_library lib/missing.dylib does not exist" in c["message"] for c in obj["data"]["checks"])


class _Collector:
    def __init__(self, status: int):
        self.paths: list[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0)))
                outer.paths.append(self.path)
                self.send_response(status)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_doctor_otlp_reachability(tmp_path):
    ok = _Collector(200)
    try:
        root = write_app(tmp_path / "p", BASE + f'\n[observe.otlp]\nendpoint = "{ok.url}"\n', {"app/routes/chat.py": CHAT})
        res, obj = doctor(root)
        assert res.returncode == 0, obj
        assert ok.paths == ["/v1/traces"]
        assert any("accepts exports (HTTP 200)" in c["message"] for c in obj["data"]["checks"])
    finally:
        ok.close()
    with socket.socket() as s:  # a port with nothing listening
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    root = write_app(tmp_path / "q", BASE + f'\n[observe.otlp]\nendpoint = "http://127.0.0.1:{port}"\n',
                     {"app/routes/chat.py": CHAT})
    res, obj = doctor(root)
    assert res.returncode == 0  # a warning: export failures never change responses
    assert any(c["status"] == "warn" and "not reachable" in c["message"] for c in obj["data"]["checks"])
