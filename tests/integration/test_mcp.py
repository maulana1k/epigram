"""`epigram mcp` as a real subprocess speaking newline-delimited JSON-RPC, and `epigram generate --dry-run`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

EPIGRAM = str(Path(sys.executable).parent / "epigram")
EXPECTED_TOOLS = {
    "epigram_check", "epigram_api", "epigram_docs_search", "epigram_docs_read", "epigram_routes", "epigram_config_schema",
    "epigram_generate", "epigram_logs", "epigram_traces", "epigram_pii_scan", "epigram_models", "epigram_jobs",
    "epigram_guard_test", "epigram_prompts", "epigram_eval_results", "epigram_feedback_stats",
}


def epigram(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, capture_output=True, text=True, timeout=120,
                          env=dict(os.environ))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    res = epigram("new", str(root), cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    return root


def session(root: Path, lines: list[str]) -> tuple[list[dict], str, str]:
    """Run `epigram mcp`, send raw lines, close stdin. Returns (responses, raw stdout, stderr)."""
    res = subprocess.run([EPIGRAM, "--root", str(root), "mcp"], input="".join(line + "\n" for line in lines),
                         capture_output=True, text=True, timeout=120, check=False, env=dict(os.environ))
    assert res.returncode == 0, res.stderr
    return [json.loads(ln) for ln in res.stdout.splitlines()], res.stdout, res.stderr


def rpc(id_: int, method: str, params: dict | None = None) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})


INIT = rpc(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                             "clientInfo": {"name": "t", "version": "0"}})
INITIALIZED = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})


def call(id_: int, tool: str, **arguments) -> str:
    return rpc(id_, "tools/call", {"name": tool, "arguments": arguments})


def payload(resp: dict) -> dict:
    return json.loads(resp["result"]["content"][0]["text"])


def test_initialize_and_list(project):
    out, _, _ = session(project, [INIT, INITIALIZED, rpc(2, "tools/list"), rpc(3, "ping"),
                                  rpc(4, "initialize", {"protocolVersion": "1900-01-01"})])
    assert len(out) == 4  # the notification gets no reply
    init = out[0]["result"]
    assert init["protocolVersion"] == "2025-11-25"
    assert "tools" in init["capabilities"]
    assert init["serverInfo"]["name"] == "epigram"
    tools = out[1]["result"]["tools"]
    assert {t["name"] for t in tools} == EXPECTED_TOOLS
    for t in tools:
        assert t["description"]
        assert t["inputSchema"]["type"] == "object"
    assert out[2] == {"jsonrpc": "2.0", "id": 3, "result": {}}
    assert out[3]["result"]["protocolVersion"] == "2025-11-25"  # unknown request: server answers with its latest


def test_each_tool_call(project):
    out, _, _ = session(project, [
        INIT,
        call(2, "epigram_check"),
        call(3, "epigram_api", symbol="chat"),
        call(4, "epigram_api"),
        call(5, "epigram_docs_search", query="routing", limit=2),
        call(6, "epigram_docs_read", path="guides/routing"),
        call(7, "epigram_routes"),
        call(8, "epigram_config_schema"),
        call(9, "epigram_generate", kind="service", name="Billing"),
        call(10, "epigram_logs", limit=5),
        call(11, "epigram_api", symbol="chta"),
    ])
    by_id = {r["id"]: r for r in out}
    check = by_id[2]["result"]
    envelope = payload(by_id[2])
    # epigram check may still be a placeholder: assert only the envelope shape.
    assert set(envelope) >= {"schema", "command", "ok", "data", "diagnostics"}
    assert check["isError"] is False
    api = payload(by_id[3])
    assert api["name"] == "chat"
    assert by_id[3]["result"]["structuredContent"] == api
    assert payload(by_id[4])["symbols"]
    hits = payload(by_id[5])["results"]
    assert 0 < len(hits) <= 2
    assert payload(by_id[6])["content"].startswith("# ")
    assert isinstance(payload(by_id[7])["routes"], list)
    assert payload(by_id[8])["json_schema"]["title"] == "epigram.toml"
    assert payload(by_id[9])["files"][0]["path"] == "app/services/billing.py"
    assert payload(by_id[10])["records"] == []
    assert by_id[11]["result"]["isError"] is True
    assert "did you mean" in payload(by_id[11])["error"]


def test_stdout_is_protocol_only(project):
    # A route file that prints at import time; epigram_routes imports it inside the server process.
    (project / "app" / "routes" / "noisy.py").write_text(
        "import os\nprint('NOISE from python')\nos.write(1, b'NOISE from fd 1\\n')\n"
        "from epigram import plain\n\n@plain\nasync def get() -> dict:\n    return {}\n", encoding="utf-8")
    out, raw, stderr = session(project, ["", INIT, call(2, "epigram_routes"), "not json", rpc(3, "tools/list")])
    assert "NOISE" not in raw
    assert "NOISE" in stderr
    lines = raw.splitlines()
    assert len(lines) == len(out) == 4
    for line in lines:
        msg = json.loads(line)
        assert msg["jsonrpc"] == "2.0"
    assert out[2]["error"]["code"] == -32700


def test_generate_dry_run_default(project):
    out, _, _ = session(project, [
        INIT,
        call(2, "epigram_generate", kind="route", name="support/triage"),
        call(3, "epigram_generate", kind="route", name="support/triage", dry_run=False, route_kind="plain"),
        call(4, "epigram_generate", kind="route", name="support/triage", dry_run=False),
    ])
    first = payload(out[1])
    assert first["dry_run"] is True
    assert first["files"][0]["path"] == "app/routes/support/triage.py"
    assert "@chat" in first["files"][0]["content"]
    written = project / "app" / "routes" / "support" / "triage.py"
    assert out[2]["result"]["isError"] is False
    assert written.exists()  # dry_run=false wrote it (and the dry run before it did not)
    assert out[3]["result"]["isError"] is True  # refuses to overwrite


def test_dry_run_writes_nothing(project):
    target = project / "app" / "routes" / "orders" / "list.py"
    res = epigram("--json", "generate", "route", "orders/list", "--dry-run", cwd=project)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)["data"]
    assert data["dry_run"] is True and data["files"][0]["path"] == "app/routes/orders/list.py"
    assert not target.exists() and not target.parent.exists()
    human = epigram("generate", "service", "Billing", "--dry-run", cwd=project)
    assert "Would create app/services/billing.py" in human.stdout
    assert not (project / "app" / "services" / "billing.py").exists()
    real = epigram("generate", "service", "Billing", cwd=project)
    assert "Created app/services/billing.py" in real.stdout
    assert (project / "app" / "services" / "billing.py").exists()


def test_bad_request_error_shape(project):
    out, _, _ = session(project, [
        INIT,
        "[]",
        json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"}),
        rpc(2, "no/such/method"),
        rpc(3, "tools/call", {"name": "epigram_nope", "arguments": {}}),
        rpc(4, "tools/call", {"name": "epigram_docs_read", "arguments": {}}),
        rpc(5, "tools/call", {"name": "epigram_docs_read", "arguments": {"path": "nope/missing"}}),
        rpc(6, "tools/call", {"name": "epigram_generate", "arguments": {"kind": "route", "name": "x", "extra": 1}}),
        json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": [1]}),
    ])
    out = out[1:]  # drop the initialize reply
    assert [r["error"]["code"] for r in out[:2]] == [-32600, -32600]
    assert all(r["jsonrpc"] == "2.0" and set(r) == {"jsonrpc", "id", "error"} for r in out[:2])
    assert out[2]["id"] == 2 and out[2]["error"]["code"] == -32601
    assert out[3]["error"]["code"] == -32602 and "epigram_nope" in out[3]["error"]["message"]
    for r in out[4:6]:  # tool execution errors: a result, not a JSON-RPC error
        assert r["result"]["isError"] is True and "error" not in r
        assert r["result"]["content"][0]["type"] == "text"
    assert "missing required property" in payload(out[4])["error"]
    assert "unknown property" in payload(out[5 + 1])["error"]
    assert out[7]["error"]["code"] == -32602


# -- MCP 2026-07-28 (stateless) alongside the legacy handshake ------------------------------------------------
MODERN = "2026-07-28"
CAPS = "io.modelcontextprotocol/clientCapabilities"
VER = "io.modelcontextprotocol/protocolVersion"
SERVER_INFO = "io.modelcontextprotocol/serverInfo"
LEGACY_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]


def meta(version: str = MODERN) -> dict:
    return {VER: version, CAPS: {}, "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "0"}}


def mrpc(id_: int, method: str, params: dict | None = None, version: str = MODERN) -> str:
    return rpc(id_, method, {**(params or {}), "_meta": meta(version)})


def test_discover_new_era(project):
    out, _, _ = session(project, [mrpc(1, "server/discover")])
    res = out[0]["result"]
    assert res["resultType"] == "complete"
    assert res["supportedVersions"][0] == MODERN
    assert set(res["supportedVersions"]) == {MODERN, *LEGACY_VERSIONS}
    assert "tools" in res["capabilities"]
    assert res["_meta"][SERVER_INFO]["name"] == "epigram"
    assert isinstance(res["ttlMs"], int) and res["cacheScope"] in ("public", "private")
    assert res["instructions"]


def test_stateless_tools_call_with_meta(project):
    # No handshake at all; each request stands alone, and `ping` (removed in 2026-07-28) is an unknown method.
    out, raw, _ = session(project, [
        mrpc(1, "tools/list"),
        mrpc(2, "tools/call", {"name": "epigram_api", "arguments": {"symbol": "chat"}}),
        mrpc(3, "tools/call", {"name": "epigram_api", "arguments": {"symbol": "chta"}}),
        mrpc(4, "tools/call", {"name": "epigram_nope", "arguments": {}}),
        mrpc(5, "ping"),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}}),
    ])
    assert len(out) == 5 and len(raw.splitlines()) == 5  # the notification gets no reply
    listing = out[0]["result"]
    assert listing["resultType"] == "complete" and listing["_meta"][SERVER_INFO]["name"] == "epigram"
    assert {t["name"] for t in listing["tools"]} == EXPECTED_TOOLS
    assert isinstance(listing["ttlMs"], int) and listing["cacheScope"] in ("public", "private")
    call_res = out[1]["result"]
    assert call_res["resultType"] == "complete" and call_res["isError"] is False
    assert call_res["structuredContent"] == payload(out[1]) and payload(out[1])["name"] == "chat"
    assert out[2]["result"]["isError"] is True and out[2]["result"]["resultType"] == "complete"
    assert out[3]["error"]["code"] == -32602 and "epigram_nope" in out[3]["error"]["message"]
    assert out[4]["error"]["code"] == -32601


def test_missing_or_bad_meta_version_error(project):
    no_meta = rpc(1, "tools/list")
    no_caps = rpc(2, "tools/list", {"_meta": {VER: MODERN}})
    bad_caps = rpc(3, "tools/list", {"_meta": {VER: MODERN, CAPS: "x"}})
    bad_type = rpc(4, "tools/list", {"_meta": {VER: 20260728, CAPS: {}}})
    unknown = mrpc(5, "tools/list", version="1900-01-01")
    legacy_in_meta = mrpc(6, "server/discover", version="2025-11-25")
    out, _, _ = session(project, [no_meta, no_caps, bad_caps, bad_type, unknown, legacy_in_meta])
    for r in out[:4]:  # missing or malformed required fields: Invalid params
        assert r["error"]["code"] == -32602, r
    for r, requested in ((out[4], "1900-01-01"), (out[5], "2025-11-25")):  # UnsupportedProtocolVersionError
        assert r["error"]["code"] == -32022 and "data" in r["error"]
        assert r["error"]["data"]["requested"] == requested
        assert MODERN in r["error"]["data"]["supported"]
    assert [r["id"] for r in out] == [1, 2, 3, 4, 5, 6]


def test_legacy_initialize_still_works(project):
    for version in LEGACY_VERSIONS:
        init = rpc(1, "initialize", {"protocolVersion": version, "capabilities": {},
                                     "clientInfo": {"name": "t", "version": "0"}})
        out, _, _ = session(project, [init, INITIALIZED, rpc(2, "tools/list"), rpc(3, "ping"),
                                      call(4, "epigram_api", symbol="chat")])
        assert out[0]["result"]["protocolVersion"] == version
        assert "resultType" not in out[1]["result"] and len(out[1]["result"]["tools"]) == len(EXPECTED_TOOLS)
        assert out[2]["result"] == {}
        assert ("structuredContent" in out[3]["result"]) == (version >= "2025-06-18")


def test_mixed_session_rules(project):
    # Spec (versioning.md): `initialize` selects legacy semantics for the process; a request with modern _meta is served
    # statelessly; a dual-era server may serve both concurrently. Without either, a request is malformed.
    out, _, _ = session(project, [
        rpc(1, "tools/list"),                      # no handshake, no _meta: -32602
        INIT.replace('"id": 1', '"id": 2'),        # legacy handshake
        rpc(3, "ping"),                            # legacy semantics: ping works
        mrpc(4, "tools/list"),                     # modern request after initialize: stateless modern result
        mrpc(5, "ping"),                           # modern era has no ping
        rpc(6, "tools/list"),                      # legacy request again: still the legacy session
        mrpc(7, "tools/list", version="1900-01-01"),
    ])
    assert out[0]["error"]["code"] == -32602
    assert out[1]["result"]["protocolVersion"] == "2025-11-25"
    assert out[2]["result"] == {}
    assert out[3]["result"]["resultType"] == "complete"
    assert out[4]["error"]["code"] == -32601
    assert "resultType" not in out[5]["result"] and "tools" in out[5]["result"]
    assert out[6]["error"]["code"] == -32022


# -- epigram_check paths are never options and never outside the project --------------------------------------
def test_epigram_check_rejects_option_injection(project, tmp_path):
    from epigram.mcp.tools import Context, ToolError, epigram_check

    other = tmp_path / "other"
    other.mkdir()
    (other / "epigram.toml").write_text('edition = "2026"\n', encoding="utf-8")
    ctx = Context(root=project)
    for paths in (["--root", str(other), "--full"], ["--full"], ["-h"], ["app", "--root=../other"]):
        with pytest.raises(ToolError, match="cannot start with '-'"):
            epigram_check(ctx, {"paths": paths})
    with pytest.raises(ToolError, match="list of non-empty strings"):
        epigram_check(ctx, {"paths": "app"})
    ok = epigram_check(ctx, {"paths": ["app/routes"]})  # a path inside the project still works
    assert ok["command"] == "check" and "exit_code" not in ok, ok


def test_epigram_check_rejects_paths_outside_root(project, tmp_path):
    from epigram.mcp.tools import Context, ToolError, epigram_check

    (tmp_path / "elsewhere.py").write_text("x = 1\n", encoding="utf-8")
    (project / "app" / "link").symlink_to(tmp_path)
    ctx = Context(root=project)
    for paths in (["../elsewhere.py"], [str(tmp_path / "elsewhere.py")], ["app/link/elsewhere.py"], ["/"]):
        with pytest.raises(ToolError, match="outside the project"):
            epigram_check(ctx, {"paths": paths})
