"""The plan of `epigram deploy` is pure data: no value from epigram.toml can add a shell command or an ssh option."""

from __future__ import annotations

import dataclasses
import shlex
import subprocess
from pathlib import Path

import pytest
from epigram.cli.cmd_build import build_manifest, extras, write_output
from epigram.config import load_config
from epigram.deploy import plan
from epigram.deploy.plan import ModelFile, PlanError, Target
from epigram.errors import ConfigError

GOOD = Target(server="deploy@server.example", name="shop", dir="~/epigram/shop", port=8000, bind="127.0.0.1",
              platform="linux/amd64", health_timeout_s=60, profile="prod", container_port=8000, stop_s=40)
RELEASE = "20260101-120000"
HOSTILE = [
    "-oProxyCommand=touch pwned", "a@b;touch pwned", "$(touch pwned)", "`touch pwned`", "a b", "a\nb", "good\n", "a'b", 'a"b',
    "a|b", "a&b", "a,b=c", "a:b", "../../etc", "/a/../b", "~root/x", "a\0b",
]


@pytest.mark.parametrize("key", ["server", "name", "bind", "data_dir", "platform"])
@pytest.mark.parametrize("value", HOSTILE)
def test_config_refuses_hostile_values(tmp_path: Path, key: str, value: str) -> None:
    import json

    (tmp_path / "epigram.toml").write_text(f'edition = "2026"\n[deploy]\n{key} = {json.dumps(value)}\n')
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path, env={})
    assert exc.value.diagnostic.code == "F102" and f"deploy.{key}" in str(exc.value)


@pytest.mark.parametrize("field", ["server", "name", "bind", "dir", "platform", "profile"])
@pytest.mark.parametrize("value", HOSTILE)
def test_the_plan_checks_again(field: str, value: str) -> None:
    with pytest.raises(PlanError):
        dataclasses.replace(GOOD, **{field: value})


@pytest.mark.parametrize("value", HOSTILE)
def test_env_names_releases_and_containers(value: str) -> None:
    with pytest.raises(PlanError):
        plan.set_env_command(GOOD, [value])
    with pytest.raises(PlanError):
        dataclasses.replace(GOOD, env=(value,))
    with pytest.raises(PlanError):
        plan.trial_step(GOOD, value)
    with pytest.raises(PlanError):
        plan.rollback_step(GOOD, value)
    with pytest.raises(PlanError):
        plan.ready_command(GOOD, f"epigram-shop-{value}")


@pytest.mark.parametrize("text", [
    'port = 0', 'port = 70000', 'port = "80; x"', "health_timeout_s = 0", 'password = "x"', 'bind = "fe80::1%eth0"',
])
def test_config_ranges_and_unknown_keys(tmp_path: Path, text: str) -> None:
    (tmp_path / "epigram.toml").write_text(f"[deploy]\n{text}\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path, env={})


def test_good_values(tmp_path: Path) -> None:
    (tmp_path / "epigram.toml").write_text('[deploy]\nserver = "my-box"\nname = "a1"\nbind = "::1"\ndata_dir = "/srv/epigram/a.b"\n')
    config = load_config(tmp_path, env={"EPIGRAM__DEPLOY__SERVER": "me@10.0.0.5"})
    t = plan.target_from(config, {"port": 8000, "env": []})
    assert (t.server, t.dir, t.address, t.is_local_only) == ("me@10.0.0.5", "/srv/epigram/a.b", "[::1]:8000", True)


def test_a_hostile_model_path_stays_an_argument(tmp_path: Path) -> None:
    path = "it's $(touch pwned) `touch pwned`; touch pwned.gguf"
    t = dataclasses.replace(GOOD, models=(ModelFile(path, 1),))
    [command] = plan.inspect_step(t).commands
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin/docker"
    fake.write_text("#!/bin/sh\necho linux/amd64\n")
    fake.chmod(0o755)
    done = subprocess.run(["/bin/sh", "-s"], input=command.script, text=True, capture_output=True, check=True, cwd=tmp_path,
                          env={"HOME": "/nowhere", "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"})
    assert f"epigram-deploy: model=missing|{path}" in done.stdout.splitlines()
    assert not (tmp_path / "pwned").exists()


def test_order_and_ssh_options() -> None:
    steps = plan.deploy_plan(GOOD, RELEASE, Path("/p"), "/src/x.whl")
    assert [s.key for s in steps] == ["check", "inspect", "build", "platform", "send", "trial", "switch", "tidy"]
    for step in steps + plan.rollback_plan(GOOD, f"epigram-shop-{RELEASE}"):
        for c in step.commands:
            for argv in (c.argv, c.pipe_to or ()):
                if argv and argv[0] == "ssh":
                    assert argv[argv.index("--") + 1] == GOOD.server
                    assert "-o" not in argv and "StrictHostKeyChecking" not in " ".join(argv)


def test_printed_commands_are_the_commands_that_run() -> None:
    """A dry run can be pasted in a shell: it parses, and the first line splits back into the same arguments."""
    for step in plan.deploy_plan(GOOD, RELEASE, Path("/a b/p"), "/src/x.whl[byok]"):
        for c in step.commands:
            text = c.render()
            subprocess.run(["/bin/sh", "-n"], input=text, text=True, check=True, capture_output=True)
            if c.script:
                subprocess.run(["/bin/sh", "-n"], input=c.script, text=True, check=True, capture_output=True)
            else:
                want = [f"{k}={x}" for k, x in c.env.items()] + list(c.argv) + (["|", *c.pipe_to] if c.pipe_to else [])
                assert shlex.split(text) == want


def test_env_input_errors_do_not_show_the_value() -> None:
    for bad in ("", "sekret\nX=1", "sekret\0"):
        with pytest.raises(PlanError) as exc:
            plan.env_input({"NAME": bad})
        assert "NAME" in str(exc.value) and "sekret" not in str(exc.value)


def _project(tmp_path: Path, text: str):
    (tmp_path / "epigram.toml").write_text(text)
    return load_config(tmp_path, env={})


LOCAL = '[models.m]\nprovider = "local"\npath = "{}"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n'


def test_model_files(tmp_path: Path) -> None:
    assert plan.model_files(_project(tmp_path, LOCAL.format("models/a/b.gguf"))) == (ModelFile("a/b.gguf", None),)
    assert plan.model_files(_project(tmp_path, LOCAL.format("app/ml/b.gguf"))) == ()  # copied into the image with app/
    for outside in ("/opt/b.gguf", "../b.gguf", "weights/b.gguf"):
        with pytest.raises(PlanError):
            plan.model_files(_project(tmp_path, LOCAL.format(outside)))


def test_default_name() -> None:
    assert plan.default_name(Path("/x/My App_2")) == "my-app-2"
    assert plan.default_name(Path("/x/___")) == ""
    assert len(plan.default_name(Path("/x/" + "a" * 90))) == 40


@pytest.mark.parametrize(("name", "ok"), [
    ("epigram-0.1.0-cp312-cp312-manylinux_2_28_x86_64.whl", True),
    ("epigram-0.1.0.tar.gz", True),
    ("epigram-0.1.0-cp312-cp312-manylinux_2_28_aarch64.whl", False),
    ("epigram-0.1.0-cp312-cp312-macosx_14_0_arm64.whl", False),
    ("epigram-0.1.0-cp312-cp312-musllinux_1_2_x86_64.whl", False),
    ("epigram-0.1.0-cp311-cp311-manylinux_2_28_x86_64.whl", False),
    ("other-0.1.0-py3-none-any.whl", False),
    ("epigram-0.1.0 $(x).whl", False),
])
def test_wheel_problem(name: str, ok: bool) -> None:
    assert (plan.wheel_problem(name, "linux/amd64", "3.12") is None) is ok


def test_image_gets_what_the_config_needs(tmp_path: Path) -> None:
    config = _project(tmp_path, """
[models.m]
provider = "anthropic"
name = "<model-id>"
key_source = "tenant"
price_in_per_mtok = 1
price_out_per_mtok = 1
[webhooks.done]
url = "https://example.invalid/hook"
secret_env = "HOOK_SECRET"
""")
    assert extras(config) == "[byok]"
    manifest = build_manifest(config)
    assert manifest["env"] == ["EPIGRAM_MASTER_KEY", "HOOK_SECRET"]
    out = write_output(config, manifest)
    dockerfile = (out / "Dockerfile").read_text()
    assert "/epigram/*.whl)[byok]" in dockerfile and "https://github.com/maulana1k/epigram/releases" in dockerfile
    ignore = (out / "Dockerfile.dockerignore").read_text().splitlines()
    assert "**/.env" in ignore and ignore.index(".epigram/") < ignore.index("!.epigram/output/wheels")
    for line in dockerfile.replace("\\\n", " ").splitlines():
        if line.startswith("RUN "):
            subprocess.run(["/bin/sh", "-n"], input=line[4:], text=True, check=True, capture_output=True)
