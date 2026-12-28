"""What `epigram deploy` does, as data: ordered steps, each with the exact commands it runs. Nothing here runs anything."""

from __future__ import annotations

import ipaddress
import math
import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from epigram.cli.cmd_build import READINESS as READY_PATH
from epigram.cli.cmd_build import docker_build_command
from epigram.deploy import scripts
from epigram.deploy.scripts import DIR, script

if TYPE_CHECKING:
    from epigram.config import Config

PLATFORMS = ("linux/amd64", "linux/arm64")
UNKNOWN_PLATFORM = "<platform-of-the-server>"  # in a dry run, which does not contact the server
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
RELEASE = re.compile(r"\d{8}-\d{6}")
PROFILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
ENV_MARKER = "# epigram-deploy: end of input"
MAX_LOG = ("--log-driver", "json-file", "--log-opt", "max-size=10m", "--log-opt", "max-file=5")
_PROBE = (
    "import sys,urllib.request as u;"
    "r=u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:'+sys.argv[1]+'" + READY_PATH + "',timeout=3);"
    "sys.exit(r.status!=200)"
)


class PlanError(ValueError):
    """A value that must not reach a command line."""


@dataclass(frozen=True, slots=True)
class Command:
    """One local program run. `script` goes to its standard input; `pipe_to` receives its standard output."""

    argv: tuple[str, ...]
    script: str | None = None
    pipe_to: tuple[str, ...] | None = None
    env: Mapping[str, str] = field(default_factory=dict)  # settings for the program, never secrets

    def render(self) -> str:
        line = " ".join([*(f"{k}={shlex.quote(v)}" for k, v in self.env.items()), shlex.join(self.argv)])
        if self.pipe_to is not None:
            line += " | " + shlex.join(self.pipe_to)
        if self.script is not None:
            line += f" <<'EPIGRAM_DEPLOY'\n{self.script}EPIGRAM_DEPLOY"
        return line


@dataclass(frozen=True, slots=True)
class Step:
    key: str  # check, inspect, build, platform, send, trial, switch, tidy
    title: str
    commands: tuple[Command, ...]


@dataclass(frozen=True, slots=True)
class ModelFile:
    """A model file that must be on the server: its path under models/ and its size here (None: not on this machine)."""

    path: str
    size: int | None


@dataclass(frozen=True, slots=True)
class Target:
    """Where and how the app runs, from epigram.toml. Every value is checked again before it is used in a command."""

    server: str
    name: str
    dir: str
    port: int
    bind: str
    platform: str
    health_timeout_s: int
    profile: str
    container_port: int
    stop_s: int
    env: tuple[str, ...] = ()
    models: tuple[ModelFile, ...] = ()

    def __post_init__(self) -> None:
        from epigram.config import DEPLOY_DIR, DEPLOY_NAME, DEPLOY_SERVER

        if not DEPLOY_SERVER.fullmatch(self.server):
            raise PlanError("deploy.server is not 'user@host'")
        if not DEPLOY_NAME.fullmatch(self.name):
            raise PlanError("deploy.name is not a plain name")
        if not DEPLOY_DIR.fullmatch(self.dir) or {".", ".."} & set(self.dir.split("/")):
            raise PlanError("deploy.data_dir is not a plain folder")
        if not PROFILE.fullmatch(self.profile):
            raise PlanError(f"profile {self.profile!r}: use letters, digits, '_' and '-' to deploy it")
        if not all(1 <= p <= 65535 for p in (self.port, self.container_port)):
            raise PlanError("a port is outside 1 to 65535")
        if self.platform and self.platform not in PLATFORMS:
            raise PlanError(f"platform {self.platform!r} is not one of {', '.join(PLATFORMS)}")
        try:
            ipaddress.ip_address(self.bind)
        except ValueError:
            raise PlanError("deploy.bind is not an IP address") from None
        for name in self.env:
            if not ENV_NAME.fullmatch(name):
                raise PlanError("epigram.toml names an environment variable that is not letters, digits and '_'")
        for m in self.models:
            if any(ord(c) < 32 or ord(c) == 127 for c in m.path):
                raise PlanError("a model path has a control character")

    @property
    def repo(self) -> str:
        return f"epigram-deploy/{self.name}"

    @property
    def trial(self) -> str:
        return f"epigram-{self.name}-trial"

    def container(self, release: str) -> str:
        if not RELEASE.fullmatch(release):
            raise PlanError("bad release id")
        return f"epigram-{self.name}-{release}"

    def is_container(self, name: str) -> bool:
        """True when `name`, as answered by the server, is a version of this app."""
        prefix = f"epigram-{self.name}-"
        return name.startswith(prefix) and RELEASE.fullmatch(name[len(prefix):]) is not None

    @property
    def address(self) -> str:
        host = f"[{self.bind}]" if ":" in self.bind else self.bind
        return f"{host}:{self.port}"

    @property
    def is_local_only(self) -> bool:
        return ipaddress.ip_address(self.bind).is_loopback


def new_release(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")


def default_name(root: Path) -> str:
    return re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")[:40].strip("-")


def model_files(config: Config) -> tuple[ModelFile, ...]:
    """The model files the server must have. A file under app/ is in the image; one anywhere else cannot be reached
    from the container, because only models/ is mounted."""
    root = Path(config.root).resolve()
    out: dict[str, ModelFile] = {}
    for name, m in sorted(config.models.items()):
        if m.path is None or m.provider not in ("local", "onnx"):
            continue
        path = Path(m.path if m.path.is_absolute() else root / m.path)
        parts = PurePosixPath(m.path.as_posix()).parts
        if ".." in parts or not path.is_relative_to(root) or m.path.is_absolute():
            raise PlanError(f"models.{name}.path: {m.path} is outside the project; put the file under models/ to deploy it")
        if parts[0] == "app":
            continue
        if parts[0] != "models" or len(parts) < 2:
            raise PlanError(f"models.{name}.path: {m.path} is not under models/, the only model folder the container sees")
        rel = "/".join(parts[1:])
        out[rel] = ModelFile(rel, path.stat().st_size if path.is_file() else None)
    return tuple(out.values())


def target_from(config: Config, manifest: Mapping[str, Any], *, models: bool = True) -> Target:
    """The deployment that epigram.toml describes. Raises PlanError when something is missing or unsafe."""
    d = config.deploy
    if not d.server:
        raise PlanError('no server to deploy to: add [deploy] with server = "user@host" to epigram.toml')
    name = d.name or default_name(Path(config.root).resolve())
    if not name:
        raise PlanError("the project folder's name has no letters or digits; set [deploy] name")
    return Target(
        server=d.server, name=name, dir=d.data_dir or f"~/epigram/{name}", port=d.port, bind=d.bind, platform=d.platform,
        health_timeout_s=d.health_timeout_s, profile=config.profile, container_port=int(manifest["port"]),
        # A little longer than the app's own drain, so Docker does not cut it off.
        stop_s=max(1, math.ceil(config.server.drain_seconds)) + 10,
        env=tuple(manifest["env"]), models=model_files(config) if models else (),
    )


def ssh(t: Target, *command: str, compress: bool = False) -> tuple[str, ...]:
    """The user's own ssh, config and keys. `--` ends the options; host key checking is left as the user has it."""
    return ("ssh", "-T", *(["-C"] if compress else []), "--", t.server, *command)


def _remote(t: Target, body: str, values: Mapping[str, str], args: Sequence[str] = ()) -> Command:
    return Command(ssh(t, "sh -s"), script=script(body, values, tuple(args), dir_=t.dir))


def _run_options(t: Target) -> list[str]:
    """Docker options shared by the trial and the real container: unprivileged, no secrets on the command line."""
    return [
        "--env-file", f"{DIR}/env",
        "--env", f"EPIGRAM_PROFILE={t.profile}",
        "--env", "EPIGRAM__SERVER__HOST=0.0.0.0",
        "--env", f"EPIGRAM__SERVER__PORT={t.container_port}",
        "--env", "EPIGRAM__STORAGE__PATH=/app/epigram-data",
        "--mount", f"type=bind,src={DIR}/models,dst=/app/models,readonly",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "10001:10001",
        *MAX_LOG,
        "--label", f"epigram.deploy.port={t.container_port}",
    ]


def inspect_step(t: Target) -> Step:
    command = _remote(t, scripts.INSPECT, {"name": t.name}, [m.path for m in t.models])
    return Step("inspect", f"Look at {t.server} (changes nothing)", (command,))


def ready_command(t: Target, container: str) -> Command:
    if not t.is_container(container):
        raise PlanError("not a container of this app")
    return _remote(t, scripts.READINESS, {"container": container, "probe": _PROBE})


def build_steps(t: Target, release: str, root: Path, requirement: str | None, pip_config: Path | None = None) -> list[Step]:
    t.container(release)  # checks the release id
    image = f"{t.repo}:{release}"
    platform = t.platform or UNKNOWN_PLATFORM
    build = docker_build_command(root, image, requirement, platform, pip_config)
    look = ("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}", image)
    return [
        # BuildKit reads the .dockerignore written next to the Dockerfile, which keeps .env files out.
        Step("build", f"Build the image for {platform}", (Command(tuple(build), env={"DOCKER_BUILDKIT": "1"}),)),
        Step("platform", f"Check that the image is for {platform}", (Command(look),)),
        Step("send", f"Send the image to {t.server} over SSH",
             (Command(("docker", "save", image), pipe_to=ssh(t, "docker load", compress=True)),)),
    ]


def trial_step(t: Target, release: str) -> Step:
    t.container(release)
    values = {
        "image": f"{t.repo}:{release}", "trial": t.trial, "platform": t.platform or UNKNOWN_PLATFORM,
        "timeout": str(t.health_timeout_s), "probe": _PROBE,
    }
    options = ["--label", f"epigram.deploy.trial={t.name}", *_run_options(t)]
    return Step("trial", "Start the new version next to the old one, without its port or data, and wait until it is ready",
                (_remote(t, scripts.TRIAL, values, options),))


def switch_step(t: Target, release: str) -> Step:
    options = [
        "--label", f"epigram.deploy.app={t.name}", *_run_options(t),
        "--mount", f"type=bind,src={DIR}/data,dst=/app/epigram-data",
        "--publish", f"{t.address}:{t.container_port}",
        "--restart", "unless-stopped", "--stop-timeout", str(t.stop_s),
    ]
    values = {
        "mode": "deploy", "name": t.name, "new": t.container(release), "image": f"{t.repo}:{release}", "repo": t.repo,
        "timeout": str(t.health_timeout_s), "stop_s": str(t.stop_s), "probe": _PROBE,
    }
    return Step("switch", "Stop the old version, start the new one, and go back if it is not ready",
                (_remote(t, scripts.SWITCH, values, options),))


def rollback_step(t: Target, container: str) -> Step:
    """Back to a version that is still on the server, stopped, with the settings it had."""
    if container != UNKNOWN_PREVIOUS and not t.is_container(container):
        raise PlanError("not a container of this app")
    values = {
        "mode": "rollback", "name": t.name, "new": container, "timeout": str(t.health_timeout_s),
        "stop_s": str(t.stop_s), "probe": _PROBE,
    }
    return Step("switch", "Stop this version, start the previous one, and come back if it is not ready",
                (_remote(t, scripts.SWITCH, values),))


UNKNOWN_PREVIOUS = "<previous-version>"  # in a dry run


def set_env_command(t: Target, names: Sequence[str]) -> Command:
    """Stores values on the server. The values go to the program's standard input and are not part of the plan."""
    if not names or not all(ENV_NAME.fullmatch(n) for n in names):
        raise PlanError("give the names of environment variables only (letters, digits and '_'), never their values")
    values = {"names": "|".join(names), "marker": ENV_MARKER}
    text = script(scripts.SET_ENV, values, dir_=t.dir, stdin=True)
    return Command(ssh(t, "sh -c " + shlex.quote(text)))


def env_input(values: Mapping[str, str]) -> bytes:
    """The standard input for `set_env_command`. Errors name the variable, never its value."""
    for name, value in values.items():
        if not value:
            raise PlanError(f"{name} is empty")
        if any(c in value for c in "\n\r\0"):
            raise PlanError(f"{name} has a line break, which Docker's env file cannot hold; store it encoded, for example as base64")
    return "".join(f"{n}={v}\n" for n, v in values.items()).encode() + f"{ENV_MARKER}\n".encode()


def deploy_plan(t: Target, release: str, root: Path, requirement: str | None, pip_config: Path | None = None) -> list[Step]:
    """Every step of `epigram deploy` in order."""
    check = Step("check", "Check the project",
                 (Command(("epigram", "check", "--root", str(root), "--profile", t.profile)),))
    tidy = Step("tidy", "Remove the copy of the image on this machine",
                (Command(("docker", "image", "rm", f"{t.repo}:{release}")),))
    return [check, inspect_step(t), *build_steps(t, release, root, requirement, pip_config), trial_step(t, release),
            switch_step(t, release), tidy]


def rollback_plan(t: Target, previous: str = UNKNOWN_PREVIOUS) -> list[Step]:
    return [inspect_step(t), rollback_step(t, previous)]


def models_dir(t: Target) -> str:
    """The models folder as scp and rsync take it (relative to the home folder, or absolute)."""
    return t.dir.removeprefix("~/") + "/models"


# -- epigram itself ----------------------------------------------------------------------------------------------------

_WHEEL_ARCH = {"linux/amd64": "_x86_64", "linux/arm64": "_aarch64"}


def wheel_problem(filename: str, platform: str, python: str) -> str | None:
    """Why the package file cannot be installed in an image for `platform` with Python `python` ("3.12"), or None.
    A source archive always can: the image build compiles it."""
    if not re.fullmatch(r"epigram-[A-Za-z0-9_.+-]+", filename):
        return f"{filename!r} is not an epigram package file (epigram-<version>...)"
    if filename.endswith(".tar.gz"):
        return None
    parts = filename.removesuffix(".whl").split("-")
    if not filename.endswith(".whl") or len(parts) not in (5, 6):
        return f"{filename!r} is not a wheel or a .tar.gz source archive"
    pythons, abi, tags = parts[-3], parts[-2], parts[-1]
    wanted = "cp" + python.replace(".", "")
    if abi != "abi3" and wanted not in pythons.split(".") and "py3" not in pythons.split("."):
        return f"{filename} is for {pythons}, and the image uses Python {python}"
    if tags == "any":
        return None
    if "linux" not in tags or "musllinux" in tags:
        return f"{filename} is not for Linux (glibc), which the image runs"
    if platform in _WHEEL_ARCH and not tags.endswith(_WHEEL_ARCH[platform]):
        return f"{filename} is not for {platform}"
    return None
