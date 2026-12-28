"""Per-tenant BYOK against real SQLite and real event-log files.

Provider keys here are generated fake strings (`sk-test-<random hex>`) and the master keys are generated per test.
The upstream provider is an httpx.MockTransport serving the hand-written recordings.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import pickle
import secrets
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest

pytest.importorskip("cryptography")

from _harness import PipelineHarness, chat_body, read_events, write_app
from epigram.byok import (
    ByokError,
    MasterKeyring,
    Secret,
    SecretStore,
    SqliteSecretStore,
    resolve_key,
)
from epigram.cli.main import main
from epigram.config import ByokConfig, ModelConfig, ProviderConfig, load_config
from epigram.errors import HTTPError
from epigram.models.openai_compat import OpenAICompatModel
from epigram.models.registry import ModelRegistry
from epigram.storage.sqlite import SqliteStore, migrations
from epigram.types import Message
from starlette.testclient import TestClient

EPIGRAM = str(Path(sys.executable).parent / "epigram")
REC = Path(__file__).resolve().parent.parent / "recordings"
APP_ENV = "EPIGRAM_TEST_APP_KEY"
MSGS = [Message(role="user", content="Say hello")]

TOML = """
[providers.openai]
api_key_env = "EPIGRAM_TEST_APP_KEY"
base_url = "https://example.test/v1"

[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
key_source = "{source}"
fallback = [{fallback}]

[models.backup]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
key_source = "{source}"

[limits.default]
requests_per_min = 1000
tokens_per_min = 1000000
budget_usd_per_day = 100.0
budget_usd_per_month = 1000.0
"""

ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""


def fake_key() -> str:
    return "sk-test-" + secrets.token_hex(12)


def master_b64() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def ring(*b64: str) -> MasterKeyring:
    keys = [base64.b64decode(k) for k in b64]
    return MasterKeyring(keys[0], keys[1:])


def run(coro):
    return asyncio.run(coro)


def project(tmp_path: Path, source: str = "tenant", fallback: str = "") -> Path:
    return write_app(tmp_path / "proj", TOML.format(source=source, fallback=fallback), {"app/routes/chat.py": ROUTE})


class Upstream:
    """Fake OpenAI-compatible provider; records the Authorization header of every request."""

    def __init__(self, status: int = 200, echo_key: bool = False):
        self.auth: list[str] = []
        self.status = status
        self.echo_key = echo_key
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        self.auth.append(auth)
        if self.status != 200:
            body = f'{{"error": "invalid api key {auth.removeprefix("Bearer ")}"}}' if self.echo_key else "{}"
            return httpx.Response(self.status, content=body.encode())
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=(REC / "openai_stream_ok.sse").read_bytes())


async def new_store(path: Path, *tenants: str) -> tuple[SqliteStore, list[str]]:
    store = SqliteStore(path)
    ids = [(await store.ensure_tenant(t)).id for t in tenants]
    return store, ids


def registry_for(root: Path, upstream: Upstream, secret_store: SecretStore | None) -> ModelRegistry:
    config = load_config(root, "test", env={})
    reg = ModelRegistry(config, upstream.http)
    reg.secrets = secret_store
    return reg


def scan_files(root: Path, needle: str) -> list[Path]:
    raw = needle.encode()
    return [p for p in root.rglob("*") if p.is_file() and raw in p.read_bytes()]


def cli(*args: str, cwd: Path, env: dict[str, str] | None = None, stdin: str = "") -> subprocess.CompletedProcess:
    full = {k: v for k, v in os.environ.items() if not k.startswith("EPIGRAM_MASTER_KEY")}
    full.update(env or {})
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=full, input=stdin, capture_output=True, text=True,
                          timeout=120)


# -- encryption at rest -------------------------------------------------------
def test_roundtrip_encrypted_at_rest(tmp_path):
    key = fake_key()
    db = tmp_path / "data" / "metadata.db"

    async def go():
        store, [tid] = await new_store(db, "acme")
        ss = SqliteSecretStore(store, ring(master_b64()), cache_ttl_s=0)
        assert isinstance(ss, SecretStore)
        meta = await ss.put(tid, "openai", Secret(key))
        got = await ss.get(tid, "openai")
        assert got is not None and got.reveal() == key
        assert meta.fingerprint == Secret(key).fingerprint and meta.fingerprint.startswith("sha256:")
        assert len(meta.fingerprint) == len("sha256:") + 8
        first = await store.run(lambda c: tuple(c.execute("SELECT nonce, ciphertext FROM tenant_secrets").fetchone()))
        await ss.put(tid, "openai", Secret(key))  # same value again: fresh nonce, different ciphertext
        second = await store.run(lambda c: tuple(c.execute("SELECT nonce, ciphertext FROM tenant_secrets").fetchone()))
        assert await ss.get("other", "openai") is None
        await store.close()
        return first, second

    (n1, c1), (n2, c2) = run(go())
    assert len(n1) == 12 and len(n2) == 12 and n1 != n2 and c1 != c2
    assert key.encode() not in c1
    assert scan_files(db.parent, key) == []  # database file and WAL hold ciphertext only


def test_aad_prevents_tenant_swap(tmp_path):
    key = fake_key()

    async def go():
        store, [a, b] = await new_store(tmp_path / "m.db", "acme", "globex")
        ss = SqliteSecretStore(store, ring(master_b64()), cache_ttl_s=0)
        await ss.put(a, "openai", Secret(key))
        # Move acme's ciphertext into a row for globex, and into another provider row of acme.
        await store.run(lambda c: store._tx(c, lambda: (
            c.execute("INSERT INTO tenant_secrets SELECT ?, provider, master_key_id, nonce, ciphertext, fingerprint, "
                      "created_at, updated_at FROM tenant_secrets WHERE tenant_id = ?", (b, a)),
            c.execute("INSERT INTO tenant_secrets SELECT tenant_id, 'anthropic', master_key_id, nonce, ciphertext, "
                      "fingerprint, created_at, updated_at FROM tenant_secrets WHERE tenant_id = ? "
                      "AND provider = 'openai'", (a,)),
        )))
        errors = []
        for tid, prov in ((b, "openai"), (a, "anthropic")):
            with pytest.raises(ByokError) as ei:
                await ss.get(tid, prov)
            errors.append(ei.value)
        assert (await ss.get(a, "openai")).reveal() == key
        await store.close()
        return errors

    for err in run(go()):
        assert err.code == "F902" and err.diagnostic.code == "F902"
        assert key not in str(err) and key not in err.diagnostic.render()


def test_aad_prevents_cross_tenant_use():
    key = fake_key()
    kr = ring(master_b64())
    key_id, nonce, ct = kr.encrypt("tenant-a", "openai", Secret(key))
    assert kr.decrypt(key_id, "tenant-a", "openai", nonce, ct).reveal() == key
    for tenant, provider in (("tenant-b", "openai"), ("tenant-a", "anthropic"), ("tenant-a\x00openai", "")):
        with pytest.raises(ByokError) as ei:
            kr.decrypt(key_id, tenant, provider, nonce, ct)
        assert ei.value.code == "F902" and key not in str(ei.value)
    tampered = bytes([ct[0] ^ 1]) + ct[1:]
    with pytest.raises(ByokError):
        kr.decrypt(key_id, "tenant-a", "openai", nonce, tampered)


# -- rotation -----------------------------------------------------------------
def test_rotation_and_rewrap(tmp_path):
    old, new = master_b64(), master_b64()
    k1, k2 = fake_key(), fake_key()

    async def go():
        store, [a, b] = await new_store(tmp_path / "m.db", "acme", "globex")
        await SqliteSecretStore(store, ring(old), 0).put(a, "openai", Secret(k1))
        await SqliteSecretStore(store, ring(old), 0).put(b, "anthropic", Secret(k2))
        # Rotate: the new key encrypts, the old one only decrypts (EPIGRAM_MASTER_KEY_PREVIOUS).
        env = {"EPIGRAM_MASTER_KEY": new, "EPIGRAM_MASTER_KEY_PREVIOUS": f" {master_b64()} , {old}"}
        rotated = MasterKeyring.from_env(ByokConfig(), env)
        ss = SqliteSecretStore(store, rotated, 0)
        assert (await ss.get(a, "openai")).reveal() == k1  # still readable before rewrap
        assert await ss.rewrap() == 2
        metas = await ss.list()
        assert {m.master_key_id for m in metas} == {rotated.primary_id}
        assert await ss.rewrap() == 0
        only_new = SqliteSecretStore(store, ring(new), 0)
        assert (await only_new.get(a, "openai")).reveal() == k1
        assert (await only_new.get(b, "anthropic")).reveal() == k2
        with pytest.raises(ByokError) as ei:
            await SqliteSecretStore(store, ring(old), 0).get(a, "openai")
        assert ei.value.code == "F902"
        await store.close()

    run(go())


def test_rotation_rewrap(tmp_path):
    """`epigram byok rewrap` through the CLI: all-or-nothing, reports the count, never prints a key."""
    root = project(tmp_path)
    key = fake_key()
    old, new = master_b64(), master_b64()
    assert cli("keys", "create", "--tenant", "acme", cwd=root).returncode == 0
    res = cli("byok", "set", "--tenant", "acme", "--provider", "openai", cwd=root, env={"EPIGRAM_MASTER_KEY": old},
              stdin=key + "\n")
    assert res.returncode == 0, res.stderr
    # Without the old key in the keyring nothing can be rewrapped: F902 and no change.
    res = cli("byok", "rewrap", "--json", cwd=root, env={"EPIGRAM_MASTER_KEY": new})
    assert res.returncode == 1 and '"F902"' in res.stdout
    res = cli("byok", "rewrap", "--json", cwd=root, env={"EPIGRAM_MASTER_KEY": new, "EPIGRAM_MASTER_KEY_PREVIOUS": old})
    assert res.returncode == 0, res.stderr
    assert '"rewrapped": 1' in res.stdout
    res = cli("byok", "rewrap", cwd=root, env={"EPIGRAM_MASTER_KEY": new})
    assert res.returncode == 0 and "Re-encrypted 0" in res.stdout

    async def check():
        store = SqliteStore(root / "epigram-data" / "metadata.db")
        [meta] = await SqliteSecretStore(store, None).list()
        got = await SqliteSecretStore(store, ring(new), 0).get(meta.tenant_id, "openai")
        await store.close()
        return got

    assert run(check()).reveal() == key
    assert scan_files(root, key) == []


def test_wrong_master_key_f902(tmp_path):
    key = fake_key()

    async def go():
        store, [a] = await new_store(tmp_path / "m.db", "acme")
        await SqliteSecretStore(store, ring(master_b64()), 0).put(a, "openai", Secret(key))
        with pytest.raises(ByokError) as ei:
            await SqliteSecretStore(store, ring(master_b64()), 0).get(a, "openai")
        await store.close()
        return ei.value

    err = run(go())
    assert err.code == "F902" and "not in the keyring" in str(err) and key not in str(err)
    # Missing or malformed master key: F108, naming the variable and never echoing the value.
    with pytest.raises(ByokError) as ei:
        MasterKeyring.from_env(ByokConfig(), {})
    assert ei.value.code == "F108" and "EPIGRAM_MASTER_KEY" in str(ei.value)
    short = base64.b64encode(b"k" * 16).decode()
    for bad in ("not base64!!", short):
        with pytest.raises(ByokError) as ei:
            MasterKeyring.from_env(ByokConfig(), {"EPIGRAM_MASTER_KEY": bad})
        assert ei.value.code == "F108" and bad not in str(ei.value)
    with pytest.raises(ByokError) as ei:
        MasterKeyring.from_env(ByokConfig(), {"EPIGRAM_MASTER_KEY": master_b64(), "EPIGRAM_MASTER_KEY_PREVIOUS": short})
    assert ei.value.code == "F108" and "EPIGRAM_MASTER_KEY_PREVIOUS (entry 1)" in str(ei.value)
    # CLI: set without a master key fails with F108 before reading the key.
    root = project(tmp_path)
    assert cli("keys", "create", "--tenant", "acme", cwd=root).returncode == 0
    res = cli("byok", "set", "--tenant", "acme", "--provider", "openai", "--json", cwd=root, stdin=key)
    assert res.returncode == 1 and '"code": "F108"' in res.stdout and key not in res.stdout + res.stderr


def test_missing_cryptography_f113(monkeypatch):
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)
    with pytest.raises(ByokError) as ei:
        MasterKeyring.from_env(ByokConfig(), {"EPIGRAM_MASTER_KEY": master_b64()})
    assert ei.value.code == "F113" and "epigram[byok]" in (ei.value.diagnostic.hint or "")


# -- key resolution -----------------------------------------------------------
def test_tenant_key_used_for_request(tmp_path, monkeypatch):
    app_key, tenant_key = fake_key(), fake_key()
    monkeypatch.setenv(APP_ENV, app_key)
    root = project(tmp_path)
    up = Upstream()
    kr = ring(master_b64())

    async def go():
        store, [a] = await new_store(tmp_path / "m.db", "acme")
        ss = SqliteSecretStore(store, kr)
        await ss.put(a, "openai", Secret(tenant_key))
        reg = registry_for(root, up, ss)
        resolved = reg.get("fast")
        resolved.key_tenant = a
        comp = await resolved.complete(MSGS)
        r2 = reg.get("fast")
        r2.key_tenant = a
        deltas = [d async for d in r2.stream(MSGS)]
        await store.close()
        return comp, resolved.key_source_used, deltas, r2.key_source_used

    comp, used, deltas, used2 = run(go())
    assert comp.text == "Hello there!" and "".join(d.text for d in deltas) == "Hello there!"
    assert used == "tenant" and used2 == "tenant"
    assert up.auth == [f"Bearer {tenant_key}"] * 2  # never the app key

    # The same through the HTTP pipeline: the request's tenant gets its own key.
    h = PipelineHarness(root)
    up2 = Upstream()
    with TestClient(h.app) as client:
        api_key = h.key(client)
        tid = client.portal.call(h.store.ensure_tenant, "acme").id
        h.registry.secrets = SqliteSecretStore(h.store, kr)
        client.portal.call(h.registry.secrets.put, tid, "openai", Secret(tenant_key))
        h.registry.override("fast", OpenAICompatModel("fast", h.config.models["fast"], h.registry._pcfgs["fast"],
                                                      up2.http))
        r = client.post("/chat", json=chat_body(), headers={"Authorization": f"Bearer {api_key}"})
    assert r.status_code == 200, r.text
    assert up2.auth == [f"Bearer {tenant_key}"]


def test_missing_tenant_key_403_no_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv(APP_ENV, fake_key())
    root = project(tmp_path, fallback='"backup"')
    up = Upstream()

    async def go():
        store, [a] = await new_store(tmp_path / "m.db", "acme")
        reg = registry_for(root, up, SqliteSecretStore(store, ring(master_b64())))
        out = []
        for call in ("complete", "stream", "embed"):
            resolved = reg.get("fast")
            resolved.key_tenant = a
            with pytest.raises(HTTPError) as ei:
                if call == "complete":
                    await resolved.complete(MSGS)
                elif call == "stream":
                    [d async for d in resolved.stream(MSGS)]
                else:
                    await resolved.embed(["x"])
            out.append(ei.value)
        await store.close()
        return out

    for err in run(go()):
        assert (err.status, err.code) == (403, "provider_key_missing")
    assert up.auth == []  # no model was called, not even the fallback

    h = PipelineHarness(root)
    with TestClient(h.app) as client:
        api_key = h.key(client)
        h.registry.secrets = SqliteSecretStore(h.store, ring(master_b64()))
        h.registry.override("fast", OpenAICompatModel("fast", h.config.models["fast"], h.registry._pcfgs["fast"],
                                                      up.http))
        r = client.post("/chat", json=chat_body(), headers={"Authorization": f"Bearer {api_key}"})
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "provider_key_missing"
    assert up.auth == []


def test_tenant_source_never_falls_back_to_env(tmp_path):
    app_key = fake_key()
    env = {APP_ENV: app_key}
    model = ModelConfig(provider="openai", name="<model-id>", price_in_per_mtok=0, price_out_per_mtok=0,
                        key_source="tenant")
    prov = ProviderConfig(api_key_env=APP_ENV)

    async def go():
        store, [a] = await new_store(tmp_path / "m.db", "acme")
        ss = SqliteSecretStore(store, ring(master_b64()))
        cases = [(None, ss), ("", ss), (a, None), (a, ss)]  # no tenant, tenant-less key, no store, no stored key
        for tenant, s in cases:
            with pytest.raises(HTTPError) as ei:
                await resolve_key(model, prov, tenant, s, env=env)
            assert (ei.value.status, ei.value.code) == (403, "provider_key_missing")
            assert app_key not in ei.value.message
        await ss.put(a, "anthropic", Secret(fake_key()))  # a key for another provider does not count
        with pytest.raises(HTTPError):
            await resolve_key(model, prov, a, ss, env=env)
        await store.close()

    run(go())


def test_tenant_or_env_falls_back(tmp_path, monkeypatch):
    app_key, tenant_key = fake_key(), fake_key()
    model = ModelConfig(provider="openai", name="<model-id>", price_in_per_mtok=0, price_out_per_mtok=0,
                        key_source="tenant_or_env")
    prov = ProviderConfig(api_key_env=APP_ENV)
    monkeypatch.setenv(APP_ENV, app_key)
    root = project(tmp_path, source="tenant_or_env")
    up = Upstream()

    async def go():
        store, [a, b] = await new_store(tmp_path / "m.db", "acme", "globex")
        ss = SqliteSecretStore(store, ring(master_b64()))
        await ss.put(a, "openai", Secret(tenant_key))
        s1, src1 = await resolve_key(model, prov, a, ss, env={APP_ENV: app_key})
        s2, src2 = await resolve_key(model, prov, b, ss, env={APP_ENV: app_key})
        s3, src3 = await resolve_key(model, prov, None, None, env={APP_ENV: app_key})
        with pytest.raises(HTTPError) as ei:  # no tenant key and no app key
            await resolve_key(model, prov, b, ss, env={})
        reg = registry_for(root, up, ss)
        used = []
        for tenant in (a, b):
            resolved = reg.get("fast")
            resolved.key_tenant = tenant
            await resolved.complete(MSGS)
            used.append(resolved.key_source_used)
        await store.close()
        return (s1.reveal(), src1), (s2.reveal(), src2), (s3.reveal(), src3), ei.value, used

    t, e, none, err, used = run(go())
    assert t == (tenant_key, "tenant") and e == (app_key, "env") and none == (app_key, "env")
    assert err.code == "provider_key_missing"
    assert used == ["tenant", "env"]
    assert up.auth == [f"Bearer {tenant_key}", f"Bearer {app_key}"]


# -- never leaked ---------------------------------------------------------------
def test_key_never_in_logs_or_records(tmp_path, monkeypatch, caplog):
    tenant_key = fake_key()
    monkeypatch.setenv(APP_ENV, fake_key())
    root = project(tmp_path)
    secret = Secret(tenant_key)
    assert repr(secret) == str(secret) == f"{secret}" == "Secret('****')"
    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        with pytest.raises(TypeError):
            pickle.dumps(secret, protocol=proto)

    h = PipelineHarness(root)
    ok, failing = Upstream(), Upstream(status=401, echo_key=True)
    with caplog.at_level(logging.DEBUG), TestClient(h.app) as client:
        api_key = h.key(client)
        tid = client.portal.call(h.store.ensure_tenant, "acme").id
        h.registry.secrets = SqliteSecretStore(h.store, ring(master_b64()))
        client.portal.call(h.registry.secrets.put, tid, "openai", secret)
        bodies = []
        for up in (ok, failing):
            h.registry.override("fast", OpenAICompatModel("fast", h.config.models["fast"], h.registry._pcfgs["fast"],
                                                          up.http))
            for mode in ({}, {"stream": False}):
                r = client.post("/chat", json=chat_body(**mode), headers={"Authorization": f"Bearer {api_key}"})
                bodies.append(r.text)
    assert failing.auth and all(a == f"Bearer {tenant_key}" for a in ok.auth + failing.auth)
    records = read_events(root)
    assert len(records) == 4
    sources = [r.get("key_source") for r in records]
    assert "tenant" in sources and set(sources) <= {"tenant", None}  # None: no model served the request
    for text in (*bodies, caplog.text, repr(records)):
        assert tenant_key not in text
    assert scan_files(root, tenant_key) == []  # event segments, SQLite file and WAL


def test_key_never_in_any_file_or_log(tmp_path):
    root = project(tmp_path)
    key = fake_key()
    mk = master_b64()
    env = {"EPIGRAM_MASTER_KEY": mk}
    outputs = []
    assert cli("keys", "create", "--tenant", "acme", cwd=root).returncode == 0
    for argv, stdin in (
        (["byok", "set", "--tenant", "acme", "--provider", "openai"], key + "\n"),
        (["byok", "set", "--tenant", "acme", "--provider", "openai", "--json"], key),
        (["byok", "list"], ""),
        (["byok", "list", "--json", "--tenant", "acme"], ""),
        (["byok", "rewrap", "--json"], ""),
        (["costs", "--by", "key_source"], ""),
    ):
        res = cli(*argv, cwd=root, env=env, stdin=stdin)
        assert res.returncode == 0, (argv, res.stderr)
        outputs.append(res.stdout + res.stderr)
    fp = Secret(key).fingerprint
    assert fp in outputs[2] and fp in outputs[3]
    assert '"used_by_models": ["backup", "fast"]' in outputs[1]
    for out in outputs:
        assert key not in out and mk not in out
    assert scan_files(root, key) == [] and scan_files(root, mk) == []
    res = cli("byok", "delete", "--tenant", "acme", "--provider", "openai", "--json", cwd=root)
    assert res.returncode == 0 and '"deleted": true' in res.stdout
    res = cli("byok", "delete", "--tenant", "acme", "--provider", "openai", cwd=root)
    assert res.returncode == 1 and "no stored openai key" in res.stderr


# -- CLI input ------------------------------------------------------------------
def test_set_reads_stdin_not_argv(tmp_path):
    root = project(tmp_path)
    key = fake_key()
    env = {"EPIGRAM_MASTER_KEY": master_b64()}
    assert cli("keys", "create", "--tenant", "acme", cwd=root).returncode == 0
    # A key given as an argument is refused (usage error) and nothing is stored.
    for extra in ([key], ["--key", key], [f"--value={key}"]):
        res = cli("byok", "set", "--tenant", "acme", "--provider", "openai", *extra, cwd=root, env=env)
        assert res.returncode == 2
    assert '"secrets": []' in cli("byok", "list", "--json", cwd=root).stdout
    # Empty stdin and multi-line stdin are refused.
    for bad in ("", "\n", f"{key}\n{key}\n"):
        res = cli("byok", "set", "--tenant", "acme", "--provider", "openai", cwd=root, env=env, stdin=bad)
        assert res.returncode == 2 and key not in res.stderr
    res = cli("byok", "set", "--tenant", "nobody", "--provider", "openai", cwd=root, env=env, stdin=key)
    assert res.returncode == 2 and "unknown tenant" in res.stderr
    res = cli("byok", "set", "--tenant", "acme", "--provider", "openai", cwd=root, env=env, stdin=f"  {key}\r\n")
    assert res.returncode == 0, res.stderr
    assert Secret(key).fingerprint in res.stdout and key not in res.stdout


def test_byok_set_reads_stdin_not_argv(tmp_path, monkeypatch, capsys):
    """In-process: the `set` parser has no option that takes a key; on a TTY the key comes from getpass."""
    from epigram.cli.main import build_parser

    parser = build_parser()
    byok = next(a for a in parser._subparsers._group_actions[0].choices["byok"]._actions
                if isinstance(a, type(parser._subparsers._group_actions[0])))
    set_parser = byok.choices["set"]
    dests = {a.dest for a in set_parser._actions if a.option_strings or a.nargs is not None}
    assert {"tenant", "provider"} <= dests
    assert not any(a.dest in ("key", "value", "secret") for a in set_parser._actions)
    assert not [a for a in set_parser._actions if not a.option_strings]  # no positional arguments

    root = project(tmp_path)
    key = fake_key()
    assert main(["keys", "create", "--tenant", "acme", "--root", str(root)]) == 0
    capsys.readouterr()
    monkeypatch.setenv("EPIGRAM_MASTER_KEY", master_b64())
    prompts = []

    class Tty:
        def isatty(self):
            return True

        def read(self):
            raise AssertionError("a TTY must not be read directly")

    import getpass

    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": prompts.append(prompt) or key)
    assert main(["byok", "set", "--tenant", "acme", "--provider", "openai", "--root", str(root)]) == 0
    out = capsys.readouterr()
    assert prompts and "hidden" in prompts[0] and key not in prompts[0]
    assert key not in out.out + out.err and Secret(key).fingerprint in out.out


# -- usage and costs ------------------------------------------------------------
def test_usage_rows_carry_key_source(tmp_path, monkeypatch):
    async def go():
        store, [a] = await new_store(tmp_path / "m.db", "acme")
        k = await store.create_key(a, "api", "default", b"h" * 32, "ep_abcdefg")
        day = date(2026, 12, 22)
        await store.add_usage(k.id, day, "fast", "/chat", 1, 10, 5, 0.25)
        await store.add_usage(k.id, day, "fast", "/chat", 1, 10, 5, 0.5, key_source="tenant")
        await store.add_usage(k.id, day, "fast", "/chat", 2, 20, 10, 1.0, key_source="tenant", units=3.0,
                              cache_hits=1, saved_usd=0.1)
        with pytest.raises(ValueError):
            await store.add_usage(k.id, day, "fast", "/chat", 1, 1, 1, 0.0, key_source="tenant_or_env")
        await store.flush_usage()  # usage rows are batched (A23); write them before reading the table directly
        rows = await store.run(lambda c: [tuple(r) for r in c.execute(
            "SELECT key_source, requests, tokens_in, cost_usd, units, cache_hits, saved_usd FROM usage_daily "
            "ORDER BY key_source").fetchall()])
        spend = await store.spend(k.id, day)  # budgets count tenant-key traffic too
        await store.close()
        return rows, spend

    rows, spend = run(go())
    assert rows == [("env", 1, 10, 0.25, 0.0, 0, 0.0), ("tenant", 3, 30, 1.5, 3.0, 1, 0.1)]
    assert spend == pytest.approx(1.75)

    # Through the pipeline: a tenant-key request is recorded with key_source "tenant".
    monkeypatch.setenv(APP_ENV, fake_key())
    root = project(tmp_path)
    h = PipelineHarness(root)
    up = Upstream()
    with TestClient(h.app) as client:
        api_key = h.key(client)
        tid = client.portal.call(h.store.ensure_tenant, "acme").id
        h.registry.secrets = SqliteSecretStore(h.store, ring(master_b64()))
        client.portal.call(h.registry.secrets.put, tid, "openai", Secret(fake_key()))
        h.registry.override("fast", OpenAICompatModel("fast", h.config.models["fast"], h.registry._pcfgs["fast"],
                                                      up.http))
        assert client.post("/chat", json=chat_body(), headers={"Authorization": f"Bearer {api_key}"}).status_code == 200
        usage = client.portal.call(h.store.usage, date(2000, 1, 1), "key_source")
    assert [(u["key_source"], u["requests"]) for u in usage] == [("tenant", 1)]


def test_costs_by_key_source(tmp_path):
    root = project(tmp_path)
    db = root / "epigram-data" / "metadata.db"

    async def seed():
        store, [a] = await new_store(db, "acme")
        k = await store.create_key(a, "api", "default", b"h" * 32, "ep_abcdefg")
        today = date.today()
        await store.add_usage(k.id, today, "fast", "/chat", 2, 10, 5, 0.25)
        await store.add_usage(k.id, today, "fast", "/chat", 3, 30, 15, 0.75, key_source="tenant")
        await store.close()

    run(seed())
    res = cli("costs", "--by", "key_source", "--json", cwd=root)
    assert res.returncode == 0, res.stderr
    import json

    data = json.loads(res.stdout)["data"]
    assert data["by"] == "key_source"
    assert [(r["key_source"], r["requests"], r["cost_usd"]) for r in data["rows"]] == [
        ("env", 2, 0.25), ("tenant", 3, 0.75)]
    res = cli("costs", "--by", "key_source", cwd=root)
    assert res.returncode == 0 and "KEY SOURCE" in res.stdout and "tenant" in res.stdout


def test_migration_keeps_existing_usage(tmp_path):
    db = tmp_path / "m.db"
    [(v1, _, sql1)] = [m for m in migrations() if m[0] == 1]
    conn = sqlite3.connect(db)
    conn.executescript(sql1 + f";INSERT INTO schema_version (version) VALUES ({v1});")
    conn.execute("INSERT INTO tenants VALUES ('t1', 'acme', '2026-12-01T00:00:00+00:00')")
    conn.execute("INSERT INTO api_keys VALUES ('k1', 't1', x'00', 'ep_x', 'api', 'default', '2026-12-01', NULL)")
    conn.execute("INSERT INTO usage_daily VALUES ('k1', '2026-12-01', 'fast', '/chat', 4, 40, 20, 1.25)")
    conn.commit()
    conn.close()

    async def go():
        store = SqliteStore(db)
        rows = await store.usage(date(2026, 1, 1), "key_source")
        spend = await store.spend("k1", date(2026, 1, 1))
        versions = await store.run(lambda c: [r[0] for r in c.execute("SELECT version FROM schema_version")])
        cols = await store.run(lambda c: [r[1] for r in c.execute("PRAGMA table_info(usage_daily)")])
        full = await store.run(lambda c: tuple(c.execute("SELECT * FROM usage_daily").fetchone()))
        await store.close()
        return rows, spend, versions, cols, full

    rows, spend, versions, cols, full = run(go())
    assert versions == [v for v, _, _ in migrations()]
    assert {"key_source", "units", "cache_hits", "saved_usd"} <= set(cols)
    assert [(r["key_source"], r["requests"], r["cost_usd"]) for r in rows] == [("env", 4, 1.25)]
    assert spend == pytest.approx(1.25)
    assert full == ("k1", "2026-12-01", "fast", "/chat", "env", 4, 40, 20, 1.25, 0.0, 0, 0.0)


def test_app_startup_wires_secret_store(tmp_path, monkeypatch):
    """App startup must give the model registry the BYOK store, otherwise
    tenant keys are never used outside tests that set `registry.secrets` by hand."""
    from epigram import Epigram

    monkeypatch.setenv("EPIGRAM_MASTER_KEY", master_b64())
    monkeypatch.setenv(APP_ENV, fake_key())
    app = Epigram(project(tmp_path, source="tenant"), profile="prod")
    with TestClient(app):
        assert app.registry is not None and app.registry.secrets is not None
    env_only = Epigram(project(tmp_path / "b", source="env"), profile="prod")
    with TestClient(env_only):
        assert env_only.registry.secrets is None  # no tenant keys: nothing loaded


def test_mock_model_override_needs_no_key(tmp_path):
    """epigram.testing's mock_model replaces a tenant-key model in tests: no key is resolved, so no key is needed."""
    from epigram.models.mock import MockModel

    root = project(tmp_path, source="tenant")
    reg = registry_for(root, Upstream(), None)
    reg.override("fast", MockModel("fast", load_config(root, "test", env={}).models["fast"]))
    resolved = reg.get("fast")
    resolved.key_tenant = None
    comp = run(resolved.complete(MSGS))
    assert comp.text and resolved.key_source_used == "env"


def test_mock_model_through_pipeline_needs_no_key(tmp_path, monkeypatch):
    """The same through the full pipeline (models are wrapped per request for tracing): a tenant without a stored
    key gets the scripted reply, not provider_key_missing."""
    from epigram import Epigram
    from epigram.runtime.auth import create_key
    from epigram.testing import make_mock

    monkeypatch.setenv("EPIGRAM_MASTER_KEY", master_b64())
    monkeypatch.delenv(APP_ENV, raising=False)
    app = Epigram(project(tmp_path, source="tenant_or_env"), profile="test")
    with TestClient(app.asgi()) as client:
        make_mock(app, "fast", ["scripted"])
        raw, _ = client.portal.call(create_key, app.store, "acme", "api", "default")
        r = client.post("/chat", json=chat_body(stream=False), headers={"Authorization": f"Bearer {raw}"})
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "scripted"
