"""`epigram build` writes .epigram/output/ (manifest, Dockerfile, dockerignore) and optionally builds an image."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from epigram import _core
from epigram.errors import CoreError

EPIGRAM = str(Path(sys.executable).parent / "epigram")


def epigram(*args: str, cwd: Path, env: dict[str, str] | None = None, timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        [EPIGRAM, *args], check=False, cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=timeout
    )


def gguf_bytes(arch: str = "llama", layers: int = 4, embd: int = 64, heads: int = 8, heads_kv: int = 2) -> bytes:
    """A metadata-only GGUF v3 file (no tensors) with the keys `gguf_info` reads."""

    def s(text: str) -> bytes:
        raw = text.encode()
        return struct.pack("<Q", len(raw)) + raw

    kvs = [
        ("general.architecture", 8, s(arch)),
        (f"{arch}.block_count", 4, struct.pack("<I", layers)),
        (f"{arch}.embedding_length", 4, struct.pack("<I", embd)),
        (f"{arch}.attention.head_count", 4, struct.pack("<I", heads)),
        (f"{arch}.attention.head_count_kv", 4, struct.pack("<I", heads_kv)),
    ]
    out = b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 0, len(kvs))
    for key, typ, val in kvs:
        out += s(key) + struct.pack("<I", typ) + val
    return out


MODELS_TOML = """
[providers.openai]
api_key_env = "EPIGRAM_TEST_OPENAI_KEY"

[providers.together]
api_key_env = "EPIGRAM_TEST_TOGETHER_KEY"
base_url = "https://example.invalid/v1"

[providers.unused]
api_key_env = "EPIGRAM_TEST_UNUSED_KEY"
base_url = "https://example.invalid/v1"

[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
fallback = ["backup", "local"]

[models.backup]
provider = "together"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0

[models.local]
provider = "local"
path = "models/x.gguf"
n_ctx = 512
max_seqs = 2
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    assert epigram("new", str(root), "--template", "chat", cwd=tmp_path).returncode == 0
    (root / "epigram.toml").write_text(MODELS_TOML)
    (root / "app/routes/health.py").write_text('async def get():\n    return {"ok": True}\n')
    return root


def manifest(root: Path) -> dict:
    return json.loads((root / ".epigram/output/manifest.json").read_text())


def test_gguf_info_reads_metadata(tmp_path):
    path = tmp_path / "m.gguf"
    path.write_bytes(gguf_bytes())
    info = _core.gguf_info(str(path))
    assert info == {
        "n_layer": 4, "n_embd": 64, "n_head": 8, "n_head_kv": 2, "n_embd_head_k": 8, "file_bytes": path.stat().st_size,
    }
    path.write_bytes(b"GGUF-nope")
    with pytest.raises(CoreError) as exc:
        _core.gguf_info(str(path))
    assert exc.value.code == "Invalid"
    with pytest.raises(CoreError) as exc:
        _core.gguf_info(str(tmp_path / "absent.gguf"))
    assert exc.value.code == "NotFound"


def test_manifest_shape(project):
    res = epigram("build", cwd=project)
    assert res.returncode == 0, res.stderr
    m = manifest(project)
    assert m["manifest_version"] == 1
    assert m["framework"] == {"name": "epigram", "version": m["framework"]["version"]} and m["framework"]["version"]
    assert m["profile"] == "prod"
    assert m["health"] == {"liveness": "/healthz", "readiness": "/readyz"}
    assert m["port"] == 8000
    assert {"path": "/chat", "method": "POST", "kind": "chat", "models": ["fast", "backup", "local"]} in m["routes"]
    assert {"path": "/health", "method": "GET", "kind": "plain", "models": []} in m["routes"]
    local = next(x for x in m["models"] if x["name"] == "local")
    assert local["provider"] == "local" and local["path"] == "models/x.gguf"
    assert local["n_ctx"] == 512 and local["max_seqs"] == 2
    assert local["gpu"] in ("metal", "cuda", "none")
    assert local["est_memory_bytes"] == 0  # the file is absent at build time


def test_manifest_estimates_memory_from_gguf(project):
    (project / "models").mkdir()
    data = gguf_bytes(layers=4, embd=64, heads=8, heads_kv=2)
    (project / "models/x.gguf").write_bytes(data)
    assert epigram("build", cwd=project).returncode == 0
    local = next(x for x in manifest(project)["models"] if x["name"] == "local")
    n_embd_kv = 2 * 8
    kv = 512 * 2 * 4 * n_embd_kv * 2  # n_ctx (one shared pool, max_seqs does not multiply) * K,V * layers * f16
    assert local["est_memory_bytes"] == len(data) + kv


def test_env_lists_referenced_secrets(project):
    assert epigram("build", cwd=project).returncode == 0
    assert manifest(project)["env"] == ["EPIGRAM_TEST_OPENAI_KEY", "EPIGRAM_TEST_TOGETHER_KEY"]  # not the unused provider


def test_env_lists_master_key_and_otlp_headers(project):
    toml = (project / "epigram.toml").read_text()
    toml = toml.replace('[models.backup]\nprovider = "together"', '[models.backup]\nprovider = "together"\nkey_source = "tenant"')
    toml = toml.replace('[models.fast]\nprovider = "openai"', '[models.fast]\nprovider = "openai"\nkey_source = "tenant"')
    toml += '\n[byok]\nmaster_key_env = "APP_MASTER_KEY"\n\n[observe.otlp]\nendpoint = "http://127.0.0.1:4318"\nheaders_env = "APP_OTLP_HEADERS"\n'
    (project / "epigram.toml").write_text(toml)
    res = epigram("build", cwd=project)
    assert res.returncode == 0, res.stderr
    # tenant-only models need the master key, not the app's provider keys
    assert manifest(project)["env"] == ["APP_MASTER_KEY", "APP_OTLP_HEADERS"]


def test_dockerfile_excludes_models(project):
    (project / "models").mkdir()
    (project / "models/x.gguf").write_bytes(gguf_bytes())
    assert epigram("build", cwd=project).returncode == 0
    out = project / ".epigram/output"
    docker = (out / "Dockerfile").read_text()
    # The runtime stage installs the wheels that were built, whatever the distribution is called.
    assert "--no-index /wheels/*.whl" in docker
    assert docker.count("FROM ") == 2 and " AS build" in docker and " AS runtime" in docker  # multi-stage
    assert "USER epigram" in docker and "useradd" in docker  # non-root
    assert "EPIGRAM__SERVER__HOST=0.0.0.0" in docker
    assert "VOLUME /app/models" in docker
    assert "HEALTHCHECK" in docker and "/healthz" in docker and "8000" in docker
    assert 'CMD ["epigram", "run"]' in docker
    assert "{{" not in docker
    assert "COPY models" not in docker and "*.gguf" not in docker.replace("# ", "")  # weights are never copied
    ignore = (out / "Dockerfile.dockerignore").read_text().splitlines()
    for entry in ["models/", "epigram-data/", ".venv/", ".env"]:
        assert entry in ignore


def test_build_without_docker_writes_output_only(project, tmp_path):
    empty_path = tmp_path / "nodocker"
    empty_path.mkdir()
    env = {"PATH": str(empty_path)}  # no docker (and nothing else) on PATH
    res = subprocess.run(
        [EPIGRAM, "build"], check=False, cwd=project, env={**os.environ, **env}, capture_output=True, text=True, timeout=120
    )
    assert res.returncode == 0, res.stderr
    assert (project / ".epigram/output/manifest.json").is_file() and (project / ".epigram/output/Dockerfile").is_file()
    assert "docker build" in res.stdout  # tells the user how to build the image
    res = subprocess.run(
        [EPIGRAM, "build", "--image", "epigram-test:latest"],
        check=False, cwd=project, env={**os.environ, **env}, capture_output=True, text=True, timeout=120,
    )
    assert res.returncode == 1 and "Docker" in res.stderr
    assert (project / ".epigram/output/Dockerfile").is_file()  # the output is still written


@pytest.mark.skipif(
    os.environ.get("EPIGRAM_TEST_DOCKER") != "1" or shutil.which("docker") is None,
    reason="set EPIGRAM_TEST_DOCKER=1 with Docker installed to build a real image",
)
def test_build_image_with_docker(project):
    res = epigram("build", "--image", "epigram-test-image:latest", cwd=project)
    assert res.returncode == 0, res.stdout + res.stderr


def _image_context(root: Path, dest: Path) -> list[str]:
    """Copy what the Dockerfile's runtime stage copies from the project into `dest`, as `docker build` would."""
    dockerfile = (root / ".epigram/output/Dockerfile").read_text()
    copied = []
    for line in dockerfile.splitlines():
        if line.startswith("COPY --chown=epigram:epigram "):
            src = line.split()[2]
            copied.append(src)
            if (root / src).is_dir():
                shutil.copytree(root / src, dest / src, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy(root / src, dest / src)
    return copied


def test_build_copies_prompts_and_rules_when_present(project: Path, tmp_path: Path):
    assert epigram("build", cwd=project).returncode == 0
    assert _image_context(project, tmp_path / "plain") == ["epigram.toml", "app"]

    (project / "epigram.toml").write_text('[models.fast]\nprovider = "mock"\n'
                                          "price_in_per_mtok = 0.0\nprice_out_per_mtok = 0.0\n[adapters]\ntickets = \"fake\"\n")
    (project / "prompts").mkdir()
    (project / "prompts/support.v1.md").write_text("Answer briefly.\n")
    (project / "rules").mkdir()
    (project / "rules/banned.txt").write_text("forbidden phrase\n")
    (project / "app/routes/chat.py").write_text(
        "from epigram import Chat, Context, chat, guard, stream\n\n\n"
        '@chat(model="fast", prompt="support@v1")\n@guard.input(blocklist="rules/banned.txt")\n'
        "async def post(req: Chat, ctx: Context) -> stream[str]:\n    return ctx.model.stream(req.messages)\n"
    )
    r = epigram("build", cwd=project)
    assert r.returncode == 0, r.stdout + r.stderr
    image = tmp_path / "image"
    assert _image_context(project, image) == ["epigram.toml", "app", "prompts", "rules"]

    # The app starts from exactly the copied files: the prompt registry and the blocklist file load.
    start = ("import asyncio, sys\nfrom epigram.testing import running_app\n\n\n"
             "async def main():\n    async with running_app(sys.argv[1], data_dir=sys.argv[2]):\n        pass\n\n\n"
             "asyncio.run(main())\n")
    r = subprocess.run([sys.executable, "-c", start, str(image), str(tmp_path / "data")],
                       check=False, capture_output=True, text=True, cwd=tmp_path, timeout=120)
    assert r.returncode == 0, r.stderr
