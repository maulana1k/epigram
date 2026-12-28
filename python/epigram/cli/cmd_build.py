"""`epigram build [--image TAG]`: writes `.epigram/output/` (manifest, Dockerfile) and optionally builds an image."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from epigram._version import __version__
from epigram.cli._common import CliError, emit, load, root_of, wants_json
from epigram.errors import CoreError, EpigramError

if TYPE_CHECKING:
    from epigram.config import Config, ModelConfig
    from epigram.conventions.requirements import Requirements

MANIFEST_VERSION = 1
OUTPUT_DIR = Path(".epigram") / "output"
LIVENESS = "/healthz"
READINESS = "/readyz"
KV_BYTES_PER_ELEMENT = 2  # f16 KV cache
# The GitHub release of this repository holds the wheels the image installs.
REPOSITORY_URL = "https://github.com/maulana1k/epigram"
REQUIREMENTS_FILE = "requirements.txt"
DATA_DIRS = ("prompts", "rules")  # read at startup (prompt registry, blocklist files); copied into the image if present


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("build", parents=[common], help="write .epigram/output/ and optionally build an image")
    p.add_argument("--image", metavar="TAG", help="also run `docker build -t TAG` (needs Docker)")
    p.set_defaults(func=run)


def _gpu(m: ModelConfig) -> str:
    if m.gpu_layers == 0:
        return "none"
    from epigram import _core

    info = _core.llama_system_info().upper()
    if "CUDA" in info:
        return "cuda"
    if "METAL" in info:
        return "metal"
    return "none"


def est_memory_bytes(m: ModelConfig, root: Path) -> int:
    """GGUF file size plus a KV-cache estimate; 0 when the file is absent or unreadable at build time."""
    if m.path is None:
        return 0
    path = m.path if m.path.is_absolute() else root / m.path
    if not path.is_file():
        return 0
    from epigram import _core

    try:
        info = _core.gguf_info(str(path))
    except CoreError:
        return 0
    n_embd_kv = info["n_head_kv"] * info["n_embd_head_k"]
    # n_ctx is ONE KV pool shared by all sequences (engine contract), so max_seqs does not multiply it: K and V.
    kv = m.n_ctx * 2 * info["n_layer"] * n_embd_kv * KV_BYTES_PER_ELEMENT
    return int(info["file_bytes"] + kv)


def _chain(config: Config, name: str) -> list[str]:
    order: list[str] = []

    def walk(n: str) -> None:
        if n in order or n not in config.models:
            return
        order.append(n)
        for f in config.models[n].fallback:
            walk(f)

    walk(name)
    return order


def build_manifest(config: Config) -> dict[str, Any]:
    root = Path(config.root)
    from epigram.conventions import requirements
    from epigram.conventions.discovery import discover

    packages = requirements.load(root)
    discovered = discover(root)
    routes = []
    used: list[str] = []
    for spec in discovered.routes:
        models = _chain(config, spec.options["model"]) if spec.kind != "plain" else []
        used += models
        routes.append({"path": spec.path, "method": spec.method.upper(), "kind": spec.kind, "models": models})
    models_out = []
    env: set[str] = set()
    for name, m in sorted(config.models.items()):
        entry: dict[str, Any] = {"name": name, "provider": m.provider}
        if m.provider == "local":
            entry.update(
                path=str(m.path), n_ctx=m.n_ctx, max_seqs=m.max_seqs,
                est_memory_bytes=est_memory_bytes(m, root), gpu=_gpu(m),
            )
        models_out.append(entry)
        if m.key_source != "env":  # tenant keys are decrypted with the master key
            env.add(config.byok.master_key_env)
        if m.key_source == "tenant":
            continue  # only the tenant's stored key is used: the app's provider key is not needed
        if m.provider in config.providers and config.providers[m.provider].api_key_env:
            env.add(config.providers[m.provider].api_key_env)  # type: ignore[arg-type]
        elif m.provider == "openai":
            env.add("OPENAI_API_KEY")
        elif m.provider == "anthropic":
            env.add("ANTHROPIC_API_KEY")
    otlp = config.observe.otlp
    if otlp.endpoint and otlp.headers_env:
        env.add(otlp.headers_env)
    env.update(w.secret_env for w in config.webhooks.values())
    return {
        "manifest_version": MANIFEST_VERSION,
        "framework": {"name": "epigram", "version": __version__},
        "profile": config.profile,
        "routes": sorted(routes, key=lambda r: (r["path"], r["method"])),
        "models": models_out,
        "env": sorted(env),
        "requirements": packages.manifest() if packages is not None else None,
        "health": {"liveness": LIVENESS, "readiness": READINESS},
        "port": config.server.port,
    }


def _tmpl(name: str) -> str:
    from importlib import resources

    return resources.files("epigram").joinpath("templates", name).read_text(encoding="utf-8")


def extras(config: Config) -> str:
    """The optional parts of epigram this config needs at run time, as a requirement suffix: "", "[byok]", "[byok,onnx]"."""
    names = []
    if any(m.key_source != "env" for m in config.models.values()):
        names.append("byok")
    if any(m.provider == "onnx" and not m.onnx_library for m in config.models.values()):
        names.append("onnx")
    return f"[{','.join(names)}]" if names else ""


PIP_SETTINGS = "--mount=type=secret,id=pip,target=/etc/pip.conf "  # optional: nothing is mounted without `--secret`


def pip_config(root: Path) -> Path | None:
    """The pip configuration file (`PIP_CONFIG_FILE`, pip's own variable) to lend to the image build: the place for a
    private index and its login. None when the project has no requirements.txt."""
    raw = os.environ.get("PIP_CONFIG_FILE")
    if not raw or not (root / REQUIREMENTS_FILE).is_file():
        return None
    path = Path(raw).expanduser().resolve()
    if not path.is_file():  # also os.devnull, which turns pip's settings off
        return None
    if "," in str(path) or '"' in str(path):
        raise CliError("PIP_CONFIG_FILE: Docker cannot take a path with a comma or a quote")
    return path


def _package_lines(reqs: Requirements | None) -> dict[str, str]:
    """The parts of the Dockerfile that install requirements.txt: all empty without the file."""
    if reqs is None:
        return dict.fromkeys(("packages", "pip_settings", "with_packages", "import_test"), "")
    lines = ["# Your packages (requirements.txt), copied without the app so that only a change to them installs them again.",
             "# pip can use a private index: docker build --secret id=pip,src=<pip configuration file>. It stays out of the image.",
             "WORKDIR /req"]
    lines += [f"COPY {json.dumps([p, f'./{p}'])}" for p in (*reqs.files, *reqs.paths)]
    with_packages = f" -r {REQUIREMENTS_FILE}"
    if reqs.hashed:
        # With a hash anywhere, pip wants one for every package, epigram included. So the file is installed by itself first,
        # and the packages it gave are then resolved with epigram.
        lines.append(f"RUN {PIP_SETTINGS}pip wheel --no-cache-dir --wheel-dir /locked --require-hashes -r {REQUIREMENTS_FILE}")
        with_packages = "".join(f" {a}" for a in reqs.index_args) + ' $(find /locked -name "*.whl")'
    return {
        "packages": "\n".join(lines) + "\n",
        "pip_settings": PIP_SETTINGS,
        "with_packages": with_packages,
        "import_test": ' \\\n    && python -c "import epigram.app"  # fails the build when a package broke epigram',
    }


def write_output(config: Config, manifest: dict[str, Any], *, wheels: bool = False) -> Path:
    """Write the manifest and the Dockerfile. `wheels`: epigram comes from a file in `.epigram/output/wheels/`."""
    from epigram.conventions import requirements

    root = Path(config.root)
    parts = _package_lines(requirements.load(root))
    data_dirs = "".join(f"COPY --chown=epigram:epigram {d} ./{d}\n" for d in DATA_DIRS if (root / d).is_dir())
    out = root / OUTPUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    dockerfile = (
        _tmpl("Dockerfile.tmpl")
        .replace("{{data_dirs}}", data_dirs)
        .replace("{{wheels}}", "COPY .epigram/output/wheels /src/.epigram/output/wheels\n" if wheels else "")
        .replace("{{python_version}}", f"{sys.version_info.major}.{sys.version_info.minor}")
        .replace("{{epigram_version}}", __version__)
        .replace("{{repository}}", REPOSITORY_URL)
        .replace("{{extras}}", extras(config))
        .replace("{{port}}", str(manifest["port"]))
        .replace("{{liveness}}", manifest["health"]["liveness"])
    )
    for name, text in parts.items():
        dockerfile = dockerfile.replace(f"{{{{{name}}}}}", text)
    (out / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    # BuildKit reads `<Dockerfile name>.dockerignore` next to the Dockerfile before any `.dockerignore` in the context.
    (out / "Dockerfile.dockerignore").write_text(_tmpl("Dockerfile.dockerignore"), encoding="utf-8")
    return out


def docker_build_command(root: Path, tag: str, requirement: str | None, platform: str | None = None,
                         pip_config: Path | None = None) -> list[str]:
    """`docker build` for the output written under `root`; also used by `epigram deploy`."""
    cmd = ["docker", "build", "-f", str(root / OUTPUT_DIR / "Dockerfile"), "-t", tag]
    if platform:
        cmd += ["--platform", platform]
    if pip_config:
        cmd += ["--secret", f"id=pip,src={pip_config}"]
    if requirement:
        cmd += ["--build-arg", f"EPIGRAM_REQUIREMENT={requirement}"]
    return [*cmd, str(root)]


def run(args: argparse.Namespace) -> int:
    config = load(args, "prod")
    from epigram.conventions.requirements import export_hint

    root = root_of(args)
    as_json = wants_json(args)
    try:
        manifest = build_manifest(config)
    except EpigramError as exc:
        raise CliError(f"cannot build: {exc}") from exc
    out = write_output(config, manifest)
    data = {
        "output": (out.relative_to(root)).as_posix(),
        "manifest": manifest,
        "image": args.image,
    }
    if not as_json:
        print(f"Wrote {(out / 'manifest.json').relative_to(root)} and {(out / 'Dockerfile').relative_to(root)}")
        for m in manifest["models"]:
            if m["provider"] == "local":
                est = m["est_memory_bytes"]
                print(f"  model {m['name']}: {m['path']} (estimated memory: {f'{est / 2**30:.1f} GiB' if est else 'unknown, file absent'})")
        if manifest["env"]:
            print(f"  environment variables to set at run time: {', '.join(manifest['env'])}")
        if manifest["requirements"]:
            print(f"  packages: {len(manifest['requirements']['packages'])} from requirements.txt")
        if hint := export_hint(root):
            print(f"  note: {hint}")
    if not args.image:
        if not as_json:
            print(f"\nBuild an image with: docker build -f {OUTPUT_DIR / 'Dockerfile'} -t <tag> .")
        return emit(args, command="build", ok=True, data=data)
    if shutil.which("docker") is None:
        raise CliError("--image needs Docker, which was not found on PATH (the build output above is written)")
    # EPIGRAM_REQUIREMENT: where the build stage gets epigram (see the Dockerfile)
    cmd = docker_build_command(root, args.image, os.environ.get("EPIGRAM_REQUIREMENT"), pip_config=pip_config(root))
    # With --json, stdout carries only the envelope: progress and Docker's output go to stderr.
    progress = sys.stderr if as_json else sys.stdout
    print("\n$ " + " ".join(cmd), file=progress, flush=True)
    code = subprocess.run(cmd, check=False, stdout=progress if as_json else None).returncode
    if code != 0:
        raise CliError(f"docker build failed with exit code {code}")
    return emit(args, command="build", ok=True, data=data, human=lambda: print(f"Built image {args.image}"))
