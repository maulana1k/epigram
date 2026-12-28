"""`epigram deploy` against fake `ssh` and `docker` programs. The fake ssh really runs the server scripts with /bin/sh,
and the fake docker keeps state, so these tests cover the shell too. No Docker daemon and no server is involved; the
opt-in test at the end uses real ones."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from epigram.cli.main import main
from epigram.deploy import plan

BIN = Path(__file__).parent.parent / "fixtures" / "deploy_bin"
SECRET = "very-private-value-1f7c"
WHEEL = f"epigram-0.1.0-cp3{sys.version_info.minor}-cp3{sys.version_info.minor}-manylinux_2_28_x86_64.whl"


class Box:
    """A project, a laptop and a pretend server."""

    def __init__(self, tmp: Path, project: Path):
        self.dir, self.project = tmp, project
        (tmp / "home").mkdir()
        self.rules()

    def rules(self, **rules) -> None:
        (self.dir / "rules.json").write_text(json.dumps(rules))

    def config(self, text: str) -> None:
        path = self.project / "epigram.toml"
        path.write_text(path.read_text() + text)

    def calls(self) -> list[dict]:
        path = self.dir / "calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def server(self) -> dict:
        path = self.dir / "server.json"
        return json.loads(path.read_text()) if path.exists() else {"images": {}, "containers": {}}

    def running(self) -> list[str]:
        return [n for n, c in self.server()["containers"].items()
                if c["state"] == "running" and "epigram.deploy.app" in c["labels"]]

    @property
    def folder(self) -> Path:
        return self.dir / "home" / "epigram" / "shop"

    def epigram(self, *args: str) -> int:
        return main(["--root", str(self.project), *args])

    def deploy(self, *args: str) -> int:
        return self.epigram("deploy", "--yes", "--wheel", str(self.dir / WHEEL), *args)


@pytest.fixture
def box(tmp_path, monkeypatch) -> Box:
    project = tmp_path / "shop"
    assert main(["new", str(project)]) == 0
    b = Box(tmp_path, project)
    b.config('\n[deploy]\nserver = "deploy@server.example"\nhealth_timeout_s = 1\n')
    (tmp_path / WHEEL).write_bytes(b"wheel")
    monkeypatch.setenv("PATH", f"{BIN}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_BOX", str(tmp_path))
    for name in ("EPIGRAM_REQUIREMENT", "EPIGRAM_PROFILE", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)  # a dry run changes it
    numbers = iter(range(1, 60))
    monkeypatch.setattr(plan, "new_release", lambda now=None: f"20260101-0000{next(numbers):02d}")
    return b


def v(n: int) -> str:
    return f"epigram-shop-20260101-0000{n:02d}"


# -- the normal path ------------------------------------------------------------------------------------------------

def test_first_deploy_then_update_then_rollback(box, capfd):
    assert box.deploy() == 0
    out = capfd.readouterr().out
    assert "First deploy of shop" in out and "[8/8]" in out and "ready" in out and "TLS" in out
    assert box.running() == [v(1)]
    c = box.server()["containers"][v(1)]["opts"]
    assert c["--publish"] == ["127.0.0.1:8000:8000"] and c["--user"] == ["10001:10001"] and c["--cap-drop"] == ["ALL"]
    assert c["--restart"] == ["unless-stopped"] and "max-size=10m" in c["--log-opt"]
    assert stat.S_IMODE(box.folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((box.folder / "env").stat().st_mode) == 0o600
    assert "epigram-shop-trial" not in box.server()["containers"]
    assert (box.project / ".epigram/output/wheels" / WHEEL).is_file()

    assert box.deploy() == 0
    out = capfd.readouterr().out
    assert "First deploy" not in out and "unavailable for about" in out and v(1) in out
    assert box.running() == [v(2)]

    assert box.deploy() == 0  # the oldest version is removed: only the running and the previous one stay
    server = box.server()
    assert set(server["containers"]) == {v(2), v(3)} and len(server["images"]) == 2

    capfd.readouterr()
    assert box.epigram("deploy", "status", "--json") == 0
    data = json.loads(capfd.readouterr().out)["data"]
    assert data["running"] == v(3) and data["previous"] == v(2) and data["ready"] is True

    assert box.epigram("deploy", "--rollback") == 0
    assert box.running() == [v(2)]
    assert box.epigram("deploy", "--rollback") == 0  # and forward again
    assert box.running() == [v(3)]
    assert not (box.folder / "lock").exists() and not (box.folder / "switching").exists()


def test_the_two_versions_never_share_the_data(box):
    assert box.deploy() == 0
    assert box.deploy() == 0
    trial = next(c for c in box.calls() if c["argv"][:2] == ["run", "-d"])["argv"]
    assert "--publish" not in trial and not any("epigram-data" in a and "bind" in a for a in trial)
    order = [c["argv"] for c in box.calls() if c["host"] == "server" and c["argv"][0] in ("stop", "start")]
    assert order[-2][0] == "stop" and order[-2][-1] == v(1) and order[-1] == ["start", v(2)]


def test_json_output_is_one_object(box, capfd):
    assert box.deploy("--json") == 0
    obj = json.loads(capfd.readouterr().out)
    assert obj["ok"] and obj["command"] == "deploy" and obj["data"]["container"] == v(1)


def test_first_deploy_asks(box, capfd, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert box.epigram("deploy", "--wheel", str(box.dir / WHEEL)) == 2
    assert "--yes" in capfd.readouterr().err
    tty = io.StringIO("n\n")
    tty.isatty = lambda: True
    monkeypatch.setattr(sys, "stdin", tty)
    assert box.epigram("deploy", "--wheel", str(box.dir / WHEEL)) == 1
    assert "cancelled" in capfd.readouterr().err
    assert box.server()["images"] == {} and not box.folder.exists()


# -- every failure leaves the old version running ---------------------------------------------------------------------

FAILURES = {
    "check": ({}, "epigram check found"),
    "connect": ({"ssh": {"refuse": "docker version"}}, "connection to deploy@server.example failed"),
    "no docker access": ({"fail": [{"host": "server", "match": "version"}]}, "cannot use Docker"),
    "build": ({"fail": [{"host": "local", "match": "build"}]}, "docker build failed"),
    "wrong platform": ({"built": "linux/arm64"}, "could not start"),
    "save": ({"fail": [{"host": "local", "match": "save"}]}, "did not arrive"),
    "load": ({"fail": [{"host": "server", "match": "load"}]}, "did not arrive"),
    "send connection": ({"ssh": {"refuse": "docker load"}}, "did not arrive"),
    "data folder": ({"fail": [{"host": "server", "match": "run --rm"}]}, "cannot prepare"),
    "trial start": ({"fail": [{"host": "server", "match": "run -d"}]}, "docker logs --tail 100 epigram-shop-trial"),
    "trial crash": ({"trial": "crash"}, "docker logs --tail 100 epigram-shop-trial"),
    "trial never ready": ({"trial": "never"}, "health_timeout_s"),
    "trial connection": ({"ssh": {"refuse": "trial="}}, "no answer"),
    "switch connection": ({"ssh": {"refuse": "mode="}}, "goes back to the old version"),
    "list": ({"fail": [{"host": "server", "match": "ps --filter"}]}, "was not touched"),
    "create": ({"fail": [{"host": "server", "match": "create"}]}, "was not touched"),
    "stop old": ({"fail": [{"host": "server", "match": "stop -t"}]}, "is running again"),
    "start new": ({"fail": [{"host": "server", "match": "start epigram"}]}, "is running again"),
    "new never ready": ({"app": "never"}, "is running again"),
    "new crashes": ({"app": "crash"}, "is running again"),
    "old needs retries": ({"app": "never", "fail": [{"host": "server", "match": f"start {v(1)}", "times": 2}]},
                          "is running again"),
}


@pytest.mark.parametrize("name", FAILURES)
def test_failure_keeps_the_old_version(box, capfd, name):
    assert box.deploy() == 0
    rules, message = FAILURES[name]
    box.rules(**rules)
    route = box.project / "app/routes/broken.py"
    if name == "check":
        route.write_text("def nonsense(:\n")
    capfd.readouterr()
    assert box.deploy() == 1
    assert message in capfd.readouterr().err
    assert box.running() == [v(1)]
    assert not (box.folder / "lock").exists() and not (box.folder / "switching").exists()

    # The next deploy works, whatever the failed one left behind.
    route.unlink(missing_ok=True)
    box.rules()
    assert box.deploy() == 0
    assert box.running() == [v(3)]
    assert set(box.server()["containers"]) == {v(1), v(3)}


def test_a_lost_connection_does_not_stop_the_switch(box, capfd):
    assert box.deploy() == 0
    box.rules(ssh={"cut": "mode="})
    assert box.deploy() == 1  # this machine cannot know, so it says so
    assert "finishes the switch by itself" in capfd.readouterr().err
    assert box.running() == [v(2)]
    box.rules(ssh={"cut": "mode="}, app="never")
    assert box.deploy() == 1
    assert box.running() == [v(2)]  # the server went back without us
    assert (box.folder / "current").read_text().strip() == v(2)


def test_a_script_cut_off_while_it_is_sent_does_nothing(box):
    assert box.deploy() == 0
    t = plan.Target("a@b", "shop", "~/epigram/shop", 8000, "127.0.0.1", "linux/amd64", 1, "prod", 8000, 40)
    text = plan.switch_step(t, "20260101-000009").commands[0].script
    before = box.server()
    cut = text[: text.rindex("main \\\n")]
    subprocess.run(["/bin/sh", "-s"], input=cut.encode(), check=False, env={**os.environ, "FAKE_HOST": "server"})
    assert box.server() == before


def test_rollback_that_fails_returns_to_the_current_version(box, capfd):
    assert box.deploy() == 0
    assert box.epigram("deploy", "--rollback") == 1
    assert "no previous version" in capfd.readouterr().err
    assert box.deploy() == 0
    box.rules(fail=[{"host": "server", "match": f"start {v(1)}"}])
    assert box.epigram("deploy", "--rollback") == 1
    assert box.running() == [v(2)]


def test_old_version_that_cannot_start_is_reported_loudly(box, capfd):
    assert box.deploy() == 0
    box.rules(app="never", fail=[{"host": "server", "match": f"start {v(1)}", "times": 99}])
    assert box.deploy() == 1
    assert "NO VERSION IS RUNNING" in capfd.readouterr().err
    box.rules()
    assert box.epigram("deploy", "status") == 1
    assert f"docker start {v(1)}" in capfd.readouterr().out
    assert box.deploy() == 0  # the interrupted switch is known, so the old version is still the way back
    assert (box.folder / "previous").read_text().strip() == v(1)


def test_first_deploy_that_fails_leaves_nothing_running(box, capfd):
    box.rules(app="never")
    assert box.deploy() == 1
    assert "none is running now" in capfd.readouterr().err
    assert box.running() == []


def test_two_deploys_at_once(box, capfd):
    assert box.deploy() == 0
    (box.folder / "lock").mkdir()
    (box.folder / "lock/pid").write_text(str(os.getpid()))
    assert box.deploy() == 1
    assert "another deploy" in capfd.readouterr().err
    done = subprocess.run(["true"], check=True) and subprocess.Popen(["true"])
    done.wait()
    (box.folder / "lock/pid").write_text(str(done.pid))  # a dead process: the lock is taken over
    assert box.deploy() == 0


# -- secrets -----------------------------------------------------------------------------------------------------------

OPENAI = """
[providers.openai]
api_key_env = "OPENAI_API_KEY"

[models.paid]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 1.0
"""


def test_secrets_never_leave_the_env_file(box, capfd, monkeypatch):
    box.config(OPENAI)
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    assert box.deploy() == 1  # the name is reported before anything is built
    err = capfd.readouterr().err
    assert "epigram deploy env OPENAI_API_KEY" in err and SECRET not in err
    assert not any(c["argv"][0] == "build" for c in box.calls())

    assert box.epigram("deploy", "env", "OPENAI_API_KEY") == 0
    assert box.epigram("deploy", "env") == 0
    assert box.deploy() == 0 and box.deploy() == 0
    box.rules(app="never")
    assert box.deploy() == 1
    box.rules()
    assert box.epigram("deploy", "status") == 0 and box.epigram("deploy", "--rollback") == 0
    assert box.epigram("deploy", "--dry-run") == 0 and box.epigram("deploy", "--dry-run", "--json") == 0
    seen = capfd.readouterr()
    assert SECRET not in seen.out + seen.err
    assert SECRET not in (box.dir / "calls.jsonl").read_text()  # every argument of ssh and docker on both machines
    assert (box.folder / "env").read_text() == f"OPENAI_API_KEY={SECRET}\n"
    assert stat.S_IMODE((box.folder / "env").stat().st_mode) == 0o600
    assert (box.dir / "sent.log").read_text().count(SECRET) == 1  # once, on the standard input of `deploy env`
    for path in (box.project / ".epigram").rglob("*"):
        assert not path.is_file() or SECRET.encode() not in path.read_bytes()


def test_env_updates_one_value_and_keeps_the_rest(box, monkeypatch, capfd):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    monkeypatch.setenv("APP_SECRET", "a b'c\"$(touch /tmp/x)`#=\\")
    assert box.epigram("deploy", "env", "OPENAI_API_KEY", "APP_SECRET") == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO("second\n"))
    assert box.epigram("deploy", "env", "OPENAI_API_KEY", "--stdin") == 0
    assert (box.folder / "env").read_text() == "APP_SECRET=a b'c\"$(touch /tmp/x)`#=\\\nOPENAI_API_KEY=second\n"
    assert sorted(p.name for p in box.folder.iterdir()) == ["env"]


@pytest.mark.parametrize("args", [[f"KEY={SECRET}"], [f"KEY;{SECRET}"]])
def test_env_refuses_a_value_on_the_command_line_without_repeating_it(box, capfd, args):
    assert box.epigram("deploy", "env", *args) == 2
    seen = capfd.readouterr()
    assert "never their values" in seen.err and SECRET not in seen.out + seen.err
    assert box.calls() == []


def test_env_refuses_line_breaks_and_unset_names(box, capfd, monkeypatch):
    monkeypatch.setenv("APP_SECRET", f"{SECRET}\nEVIL=1")
    assert box.epigram("deploy", "env", "APP_SECRET") == 2
    assert box.epigram("deploy", "env", "NOT_SET_HERE") == 2
    err = capfd.readouterr().err
    assert "line break" in err and "NOT_SET_HERE" in err and SECRET not in err
    assert box.calls() == []


def test_values_cut_off_on_the_way_are_not_stored(box, monkeypatch):
    monkeypatch.setenv("APP_SECRET", "one")
    assert box.epigram("deploy", "env", "APP_SECRET") == 0
    t = plan.Target("a@b", "shop", "~/epigram/shop", 8000, "127.0.0.1", "", 1, "prod", 8000, 40)
    remote = plan.set_env_command(t, ["APP_SECRET"]).argv[-1]
    subprocess.run(["/bin/sh", "-c", remote], input=b"APP_SECRET=tw", check=False,
                   env={**os.environ, "HOME": str(box.dir / "home")})
    assert (box.folder / "env").read_text() == "APP_SECRET=one\n"


def test_a_login_in_the_requirement_url_is_refused(box, capfd, monkeypatch):
    monkeypatch.setenv("EPIGRAM_REQUIREMENT", f"--index-url https://user:{SECRET}@pkg.example/simple epigram")
    assert box.epigram("deploy", "--yes") == 2
    assert SECRET not in "".join(capfd.readouterr())


def test_packages_and_a_private_index(box, capfd, monkeypatch):
    (box.project / "requirements.txt").write_text(f"-i https://me:{SECRET}@pkg.example.org/simple\nalpha\n")
    assert box.deploy() == 1 and box.deploy("--dry-run") == 1
    seen = capfd.readouterr()
    assert "requirements.txt:1" in seen.err and SECRET not in seen.out + seen.err
    assert box.calls() == []

    (box.project / "requirements.txt").write_text("alpha\n")
    settings = box.dir / "pip.conf"
    settings.write_text(f"[global]\nindex-url = https://me:{SECRET}@pkg.example.org/simple\n")
    monkeypatch.setenv("PIP_CONFIG_FILE", str(settings))
    assert box.deploy() == 0
    build = next(c["argv"] for c in box.calls() if c["argv"][0] == "build")
    assert build[build.index("--secret") + 1] == f"id=pip,src={settings}"
    dockerfile = (box.project / ".epigram/output/Dockerfile").read_text()
    assert "-r requirements.txt" in dockerfile and "COPY .epigram/output/wheels" in dockerfile
    seen = capfd.readouterr()
    assert SECRET not in seen.out + seen.err + (box.dir / "calls.jsonl").read_text()


# -- preconditions ----------------------------------------------------------------------------------------------------

def test_platform_comes_from_the_server_or_must_match_it(box, capfd):
    box.rules(platform="linux/arm64")
    assert box.deploy() == 2  # the wheel is for x86-64
    assert "not for linux/arm64" in capfd.readouterr().err
    sdist = box.dir / "epigram-0.1.0.tar.gz"
    sdist.write_bytes(b"x")
    assert box.epigram("deploy", "--yes", "--wheel", str(sdist)) == 0
    build = next(c for c in box.calls() if c["argv"][0] == "build")["argv"]
    assert build[build.index("--platform") + 1] == "linux/arm64"
    box.config('platform = "linux/amd64"\n')
    assert box.deploy() == 2
    assert "could not start" in capfd.readouterr().err
    box.rules(platform="windows/amd64")
    assert box.deploy() == 1


def test_model_files_must_be_complete_on_the_server(box, capfd):
    box.config('[models.own]\nprovider = "local"\npath = "models/my model.gguf"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n')
    (box.project / "models").mkdir(exist_ok=True)
    (box.project / "models/my model.gguf").write_bytes(b"12345")
    assert box.deploy() == 1
    err = capfd.readouterr().err
    assert "not on the server: epigram/shop/models/my model.gguf" in err and "rsync" in err
    (box.folder / "models").mkdir(parents=True)
    (box.folder / "models/my model.gguf").write_bytes(b"123")
    assert box.deploy() == 1
    assert "3 bytes there and 5 here" in capfd.readouterr().err
    (box.folder / "models/my model.gguf").write_bytes(b"12345")
    assert box.deploy() == 0


def test_a_login_banner_does_not_confuse_the_answers(box):
    box.rules(banner="Welcome! epigram-deploy result=down")
    assert box.deploy() == 0


def test_odd_home_folder_is_refused(box, capfd):
    (box.dir / "server home").mkdir()
    box.rules(odd_home=True)
    assert box.deploy() == 1
    assert "unusual characters" in capfd.readouterr().err


# -- dry run ----------------------------------------------------------------------------------------------------------

def _tree(root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_dry_run_prints_everything_and_changes_nothing(box, capfd):
    before = _tree(box.project)
    assert box.epigram("deploy", "--dry-run", "--wheel", str(box.dir / WHEEL)) == 0
    out = capfd.readouterr().out
    for text in ("epigram check", "docker build", "docker save", "docker load", "docker create", "sh -s", "[8/8]"):
        assert text in out
    assert box.epigram("deploy", "--rollback", "--dry-run") == 0
    assert _tree(box.project) == before
    assert box.calls() == [] and not (box.dir / "server.json").exists()


def test_no_server_configured(tmp_path, capfd):
    assert main(["new", str(tmp_path / "p")]) == 0
    assert main(["--root", str(tmp_path / "p"), "deploy", "--dry-run"]) == 2
    assert "[deploy]" in capfd.readouterr().err


# -- real Docker, opt-in ------------------------------------------------------------------------------------------------

E2E = os.environ.get("EPIGRAM_TEST_DEPLOY_PACKAGE", "")
SSH_PORT = "3021"
SERVER = "epigram-deploy-e2e"


@pytest.mark.skipif(not E2E, reason="set EPIGRAM_TEST_DEPLOY_PACKAGE=<epigram Linux wheel or .tar.gz>, with Docker running, to deploy "
                                    "to a real sshd and Docker in a local privileged container (downloads images)")
def test_real_deploy_to_a_container(tmp_path, monkeypatch, capfd):
    docker, real_ssh = shutil.which("docker"), shutil.which("ssh")
    key, project, bin_ = tmp_path / "key", tmp_path / "shop", tmp_path / "bin"

    def sh(*argv: str, **kw) -> str:
        return subprocess.run(argv, check=True, capture_output=True, text=True, **kw).stdout

    sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key))
    sh(docker, "run", "-d", "--rm", "--privileged", "--name", SERVER, "-p", f"127.0.0.1:{SSH_PORT}:22", "docker:dind")
    try:
        # Docker's own sh finds its programs through the PATH of the image, which sshd does not pass on.
        sh(docker, "exec", "-i", SERVER, "sh", "-ec",
           "apk add --no-cache openssh-server >/dev/null; ssh-keygen -A >/dev/null; mkdir -p /root/.ssh; cat > /root/.ssh/authorized_keys; "
           "chmod 700 /root/.ssh; passwd -u root >/dev/null 2>&1 || true; ln -sf \"$(command -v docker)\" /usr/bin/docker; /usr/sbin/sshd",
           input=key.with_suffix(".pub").read_text())
        host_key = sh(docker, "exec", SERVER, "cat", "/etc/ssh/ssh_host_ed25519_key.pub").split()
        (tmp_path / "known_hosts").write_text(f"[127.0.0.1]:{SSH_PORT} {host_key[0]} {host_key[1]}\n")
        (tmp_path / "config").write_text(
            f"Host box\n  HostName 127.0.0.1\n  Port {SSH_PORT}\n  User root\n  IdentityFile {key}\n  IdentitiesOnly yes\n"
            f"  UserKnownHostsFile {tmp_path / 'known_hosts'}\n  StrictHostKeyChecking yes\n")
        bin_.mkdir()
        (bin_ / "ssh").write_text(f'#!/bin/sh\nexec "{real_ssh}" -F "{tmp_path / "config"}" "$@"\n')
        (bin_ / "ssh").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
        for _ in range(60):
            if subprocess.run([docker, "exec", SERVER, "docker", "version"], check=False, capture_output=True).returncode == 0:
                break
            time.sleep(1)

        assert main(["new", str(project)]) == 0
        (project / "prompts").mkdir(exist_ok=True)
        (project / "prompts/e2e.v1.md").write_text("First text.\n")
        with (project / "epigram.toml").open("a") as f:
            f.write('\n[deploy]\nserver = "box"\nhealth_timeout_s = 60\n')

        def epigram(*args: str) -> int:
            return main(["--root", str(project), *args])

        def running() -> str:
            capfd.readouterr()
            assert epigram("deploy", "status", "--json") == 0
            return json.loads(capfd.readouterr().out)["data"]["running"]

        assert epigram("deploy", "--yes", "--wheel", E2E) == 0
        first = running()
        sh(docker, "exec", SERVER, "docker", "exec", first, "epigram", "keys", "create", "--tenant", "e2e")
        assert epigram("deploy", "--wheel", E2E) == 0
        second = running()
        assert second != first
        assert "e2e" in sh(docker, "exec", SERVER, "docker", "exec", second, "epigram", "keys", "list")  # the data moved along
        assert epigram("deploy", "--rollback") == 0
        assert running() == first
        # A changed prompt version passes the trial (empty storage) and is refused on the real data (F211).
        (project / "prompts/e2e.v1.md").write_text("Changed text.\n")
        assert epigram("deploy", "--wheel", E2E) == 1
        assert running() == first
    finally:
        subprocess.run([docker, "rm", "-f", SERVER], check=False, capture_output=True)
