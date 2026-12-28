"""`epigram console`: run as a real process against a real project, with `-c`, piped stdin and a pseudo-terminal."""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import signal
import stat
import subprocess
import sys
import termios
import textwrap
import time
from pathlib import Path

import pytest
from _harness import CHAT_ROUTE, read_events, write_app
from epigram.storage.lock import acquire_server

EPIGRAM = str(Path(sys.executable).parent / "epigram")
FAKE_KEY = "not-a-real-provider-key-0001"
FAKE_APP_SECRET = "not-a-real-app-secret-0002"

TOML = """
edition = "2026"

[providers.hosted]
base_url = "http://127.0.0.1:9/v1"
api_key_env = "CONSOLE_TEST_PROVIDER"

[models.fast]
provider = "mock"
price_in_per_mtok = 1000.0
price_out_per_mtok = 2000.0

[models.paid]
provider = "hosted"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 1.0

[limits.default]
budget_usd_per_day = {budget}

[app]
greeting = "hello"
{extra}
"""

GREETER = """
from pathlib import Path

from epigram import Config, service


@service
class Greeter:
    def __init__(self, config: Config):
        self.root = Path(config.root)

    async def startup(self):
        (self.root / "started").write_text("x")

    async def shutdown(self):
        (self.root / "stopped").write_text("x")

    def hello(self):
        return "version one"
"""

HELLO_ROUTE = """
from app.services.greeter import Greeter


async def get(greeter: Greeter) -> dict:
    return {"text": greeter.hello()}
"""

ASK = 'r = await models["fast"].complete([Message(role="user", content="hi")])\nprint(r.text)'


def project(tmp_path: Path, *, budget: float = 100.0, extra: str = "") -> Path:
    toml = TOML.replace("{budget}", str(budget)).replace("{extra}", extra)
    return write_app(tmp_path / "proj", toml, {
        "app/routes/chat.py": CHAT_ROUTE,
        "app/routes/hello.py": HELLO_ROUTE,
        "app/services/greeter.py": GREETER,
        "prompts/support.v1.md": "Be kind.\n",
    })


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return project(tmp_path)


def environ(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "EPIGRAM_PROFILE"}
    return {**env, "CONSOLE_TEST_PROVIDER": FAKE_KEY, "TERM": "dumb", "INPUTRC": "/dev/null", "PYTHONUNBUFFERED": "1",
            **extra}


def epigram(*args: str, cwd: Path, stdin: str | None = None, **env: str) -> subprocess.CompletedProcess:
    kw = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run([EPIGRAM, *args], check=False, cwd=cwd, env=environ(**env), capture_output=True, text=True,
                          timeout=120, **kw)


def run(root: Path, code: str, *args: str, **env: str) -> subprocess.CompletedProcess:
    return epigram("console", *args, "-c", textwrap.dedent(code), cwd=root, **env)


# ------------------------------------------------------------------ names and code


def test_names_are_the_real_objects(root):
    res = run(root, """
        from epigram.app import Epigram
        from epigram.config import Config
        from epigram.context import Context
        import httpx
        assert type(app) is Epigram and app.started
        assert type(config) is Config and config is app.config and config.profile == "dev"
        assert sorted(models) == ["fast", "paid"]
        assert services["Greeter"].hello() == "version one"
        assert prompts is app.prompts and prompts.get("support").version == "v1"
        assert isinstance(client, httpx.AsyncClient)
        assert type(ctx) is Context and ctx.models is models and ctx.prompt("support").text == "Be kind.\\n"
        assert callable(reload)
        print("all there")
    """)
    assert (res.returncode, res.stdout) == (0, "all there\n"), res.stderr


def test_top_level_await_and_client_call_the_app(root):
    res = run(root, 'r = await client.get("/hello")\nprint(r.status_code, r.json()["text"])')
    assert (res.returncode, res.stdout) == (0, "200 version one\n"), res.stderr


def test_last_expression_is_shown_like_at_the_prompt(root):
    assert run(root, "x = 20\nx + 1").stdout == "21\n"
    assert run(root, "import asyncio\nawait asyncio.sleep(0, 'done')").stdout == "'done'\n"
    assert run(root, "x = 1").stdout == ""


def test_classes_defined_in_the_console_work_with_pydantic(root):
    res = run(root, "from pydantic import BaseModel\nclass A(BaseModel):\n    n: 'int'\nA(n='3').n")
    assert res.stdout == "3\n", res.stderr


def test_unknown_service_says_what_exists(root):
    res = run(root, 'services["Nope"]')
    assert res.returncode == 1 and "Greeter" in res.stderr


# ------------------------------------------------------------------ the policy pack


def test_model_call_is_recorded_and_metered(root):
    res = run(root, ASK)
    assert (res.returncode, res.stdout) == (0, "Hello from mock\n"), res.stderr
    (rec,) = read_events(root)
    assert rec["route"] == "console" and rec["model"] == "fast" and rec["status"] == 200
    assert rec["tokens_out"] == 3 and rec["cost_usd"] > 0
    assert rec["input"] == [{"role": "user", "content": "hi"}] and rec["output"] == "Hello from mock"
    assert "epigram.model" in [s["name"] for s in rec["trace"]["spans"]]
    costs = json.loads(epigram("costs", "--by", "model", "--json", cwd=root).stdout)
    assert "fast" in json.dumps(costs)


def test_stream_embed_and_parallel_calls_are_each_recorded(root):
    res = run(root, """
        import asyncio
        fast = models["fast"]
        ask = [Message(role="user", content="hi")]
        print("".join([d.text async for d in fast.stream(ask)]))
        print(len(await fast.embed(["a", "b"])))
        await asyncio.gather(fast.complete(ask), fast.complete(ask))
        print(app.pipeline.budgets._cache[ctx.key.id].held)
    """)
    assert (res.returncode, res.stdout) == (0, "Hello from mock\n2\n0.0\n"), res.stderr
    records = read_events(root)
    assert len(records) == 4 and len({r["request_id"] for r in records}) == 4
    assert records[0]["output"] == "Hello from mock" and records[0]["finish_reason"] == "stop"


def test_budget_applies(tmp_path):
    root = project(tmp_path, budget=0.0001)
    res = run(root, ASK)
    assert res.returncode == 1 and res.stdout == ""
    assert "daily budget of $0.00 reached" in res.stderr
    (rec,) = read_events(root)
    assert rec["status"] == 402 and rec["error_code"] == "budget_exceeded" and rec["cost_usd"] == 0


@pytest.mark.parametrize("profile", ["dev", "prod"])
def test_budget_adds_up_across_sessions(tmp_path, profile):
    root = project(tmp_path)
    show = '\nprint(ctx.key.id, await app.store.spend(ctx.key.id, __import__("datetime").date(2000, 1, 1)))'
    first = run(root, ASK + show, "--profile", profile).stdout.split()[-2:]
    second = run(root, ASK + show, "--profile", profile).stdout.split()[-2:]
    assert first[0] == second[0]
    assert float(second[1]) == pytest.approx(2 * float(first[1])) and float(first[1]) > 0


def test_default_guards_apply(tmp_path):
    root = project(tmp_path, extra='[guard]\ninput_pii = "block"\noutput_pii = "mask"\noutput_detectors = ["email"]')
    res = run(root, """
        from epigram import Delta
        app.registry._models["fast"].script = [Delta(text="to a@exam"), Delta(text="ple.com ok"), Delta(finish_reason="stop")]
        ask = [Message(role="user", content="hi")]
        print((await models["fast"].complete(ask)).text)
        out = [d async for d in models["fast"].stream(ask)]
        print("".join(d.text for d in out), out[-1].finish_reason)
        await models["fast"].complete([Message(role="user", content="I am a@example.com")])
    """)
    assert res.returncode == 1
    assert res.stdout == "to <EMAIL> ok\nto <EMAIL> ok stop\n"
    assert "GuardBlocked" in res.stderr
    assert [r["error_code"] for r in read_events(root)] == [None, None, "guard_blocked"]


# ------------------------------------------------------------------ exit codes and input


@pytest.mark.parametrize(("code", "expected"), [
    ("pass", 0), ("1 / 0", 1), ("def broken(:", 1), ("raise SystemExit(3)", 3), ("import sys; sys.exit()", 0),
    ("exit(4)", 4),
])
def test_exit_codes(root, code, expected):
    res = run(root, code)
    assert res.returncode == expected, res.stderr
    if code == "1 / 0":
        assert "ZeroDivisionError" in res.stderr and "epigram/cli" not in res.stderr  # the user's frames only
    assert (root / "stopped").exists() or expected == 1  # sessions that ran code stop the app


def test_config_error_and_missing_project_exit_2(root, tmp_path):
    (root / "epigram.toml").write_text("nonsense = 1\n")
    assert run(root, "pass").returncode == 2
    assert run(tmp_path, "pass").returncode == 2


def test_piped_stdin(root):
    ok = epigram("console", cwd=root, stdin="for i in range(2):\n    print(i)\nprint((await client.get('/hello')).status_code)\n")
    assert (ok.returncode, ok.stdout) == (0, "0\n1\n200\n"), ok.stderr
    assert epigram("console", cwd=root, stdin="1 / 0\nprint('no')\n").returncode == 1


def test_json(root):
    res = run(root, 'print("out")\n{"a": 1}', "--json")
    body = json.loads(res.stdout)
    assert res.returncode == 0 and body["ok"] is True and body["command"] == "console"
    assert body["data"] == {"exit_code": 0, "output": "out\n", "result": "{'a': 1}"}
    res = run(root, 'print("before")\n1 / 0', "--json")
    body = json.loads(res.stdout)
    assert res.returncode == 1 and body["ok"] is False
    assert body["data"] == {"exit_code": 1, "output": "before\n", "error": "ZeroDivisionError: division by zero"}


# ------------------------------------------------------------------ reload


def test_reload_picks_up_code_and_config_and_keeps_variables(root):
    res = run(root, """
        from pathlib import Path
        mine, old = [1, 2], services["Greeter"]
        for name, a, b in [("app/services/greeter.py", "version one", "second version"),
                           ("epigram.toml", 'greeting = "hello"', 'greeting = "good morning"')]:
            Path(name).write_text(Path(name).read_text().replace(a, b))
        await reload()
        print(mine, services["Greeter"].hello(), config.app["greeting"])
        print((await client.get("/hello")).json()["text"], (await models["fast"].complete([Message(role="user", content="x")])).text)
    """)
    assert res.returncode == 0, res.stderr
    assert "[1, 2] second version good morning\nsecond version Hello from mock\n" in res.stdout
    assert "old" in res.stderr and "keep the old code" in res.stderr


def test_failed_reload_keeps_the_running_app(root):
    res = run(root, """
        from pathlib import Path
        Path("app/services/greeter.py").write_text("def broken(:")
        try:
            await reload()
        except Exception as exc:
            print(type(exc).__name__)
        print((await client.get("/hello")).json()["text"], services["Greeter"].hello())
    """)
    assert (res.returncode, res.stdout) == (0, "StartupError\nversion one version one\n"), res.stderr
    assert "still running" in res.stderr


def test_reload_whose_startup_fails_brings_the_old_app_back(root):
    res = run(root, """
        from pathlib import Path
        p = Path("app/services/greeter.py")
        p.write_text(p.read_text().replace('(self.root / "started").write_text("x")', 'raise RuntimeError("no start")'))
        try:
            await reload()
        except Exception as exc:
            print("no start" in str(exc))
        print((await client.get("/hello")).json()["text"])
    """)
    assert (res.returncode, res.stdout) == (0, "True\nversion one\n"), res.stderr


def test_reload_without_await_runs_after_the_line_and_fails_the_script(root):
    res = run(root, 'from pathlib import Path\nPath("epigram.toml").write_text("nonsense = 1")\nreload()')
    assert res.returncode == 1 and "still running" in res.stderr


# ------------------------------------------------------------------ secrets


def test_no_secret_in_output(tmp_path):
    root = project(tmp_path, extra='billing_api_key = "replaced"')
    raw = "sk-" + "a1b2c3d4" * 5
    res = run(root, f"""
        import os
        print(config)
        print(config.app)
        print(models["paid"], models, app.registry._models["paid"].__dict__, client.headers, ctx.key)
        print(app.dev_key, os.environ["CONSOLE_TEST_PROVIDER"])
        print({raw!r}, "postgres://me:hunter22@db/x")
        config
        raise RuntimeError(os.environ["CONSOLE_TEST_PROVIDER"] + config.app["billing_api_key"])
    """, EPIGRAM__APP__BILLING_API_KEY=FAKE_APP_SECRET)
    dev_key = (root / "epigram-data" / "dev-key.txt").read_text().strip()
    text = res.stdout + res.stderr
    assert res.returncode == 1 and "RuntimeError: <SECRET><SECRET>" in res.stderr
    for secret in (FAKE_KEY, FAKE_APP_SECRET, dev_key, raw, "hunter22"):
        assert secret not in text
    res = run(root, 'config.app["billing_api_key"]', "--json", EPIGRAM__APP__BILLING_API_KEY=FAKE_APP_SECRET)
    assert json.loads(res.stdout)["data"]["result"] == "'<SECRET>'"


def test_plain_settings_are_not_masked(tmp_path):
    root = project(tmp_path, extra='sort_key = "created_at"')
    res = run(root, 'print(config.app["sort_key"], config.models["fast"].provider)')
    assert res.stdout == "created_at mock\n", res.stderr


def test_new_dev_key_is_not_printed(root):
    res = run(root, "pass")
    assert "Dev admin key" not in res.stdout + res.stderr
    assert (root / "epigram-data" / "dev-key.txt").exists()


# ------------------------------------------------------------------ shutdown, lock, production


def test_clean_shutdown_releases_everything(root):
    assert run(root, ASK).returncode == 0
    assert (root / "stopped").exists()
    acquire_server(root / "epigram-data").release()
    assert run(root, ASK).returncode == 0
    assert len(read_events(root)) == 2


def test_refused_while_a_server_uses_the_data_directory(root):
    (root / "epigram-data").mkdir()
    with acquire_server(root / "epigram-data"):
        res = run(root, "print('ran')")
        assert res.returncode == 1 and res.stdout == ""
        assert f"pid={os.getpid()}" in res.stderr and "EPIGRAM__STORAGE__PATH" in res.stderr
        assert sorted(p.name for p in (root / "epigram-data").iterdir()) == [".lock"]
        body = json.loads(run(root, "pass", "--json").stdout)
        assert body["diagnostics"][0]["code"] == "F904"
        # The way out that the message names works.
        assert run(root, "print('ran')", EPIGRAM__STORAGE__PATH=".epigram/console-data").stdout == "ran\n"


def test_a_server_is_refused_while_the_console_runs(root, terminal):
    t = terminal()
    t.expect(PROMPT)
    res = epigram("dev", "--port", "3020", cwd=root)
    assert res.returncode == 1 and f"console pid={t.proc.pid}" in res.stderr
    t.line("(await client.get('/hello')).status_code", r"\b200\r?\n")
    assert t.close() == 0


def test_production_needs_an_explicit_flag(root):
    res = run(root, "print(config.profile)", EPIGRAM_PROFILE="prod")
    assert res.returncode == 2 and "--profile prod" in res.stderr and res.stdout == ""
    res = run(root, "print(config.profile, app.dev_key, ctx.key.scope)", "--profile", "prod")
    assert res.returncode == 0 and res.stdout == "prod None api\n"
    assert "WARNING" in res.stderr and "production" in res.stderr
    assert "WARNING" not in run(root, "pass").stderr


# ------------------------------------------------------------------ the prompt, through a pseudo-terminal


class Terminal:
    def __init__(self, root: Path, *args: str, **env: str):
        self.fd, child = pty.openpty()
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, b"\x32\x00\xc8\x00\x00\x00\x00\x00")

        def own_terminal() -> None:
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        self.proc = subprocess.Popen([EPIGRAM, "console", *args], cwd=root, env=environ(**env), stdin=child, stdout=child,
                                     stderr=child, start_new_session=True, preexec_fn=own_terminal)  # noqa: PLW1509
        os.close(child)
        self.seen = ""  # everything
        self.mark = 0  # where the next expect starts

    def expect(self, pattern: str, timeout: float = 30) -> str:
        end = time.monotonic() + timeout
        while True:
            m = re.search(pattern, self.seen[self.mark:])
            if m:
                text = self.seen[self.mark: self.mark + m.end()]
                self.mark += m.end()
                return text
            if time.monotonic() > end or not self._read():
                raise AssertionError(f"{pattern!r} not seen after:\n{self.seen[self.mark:]}\n--- all ---\n{self.seen}")

    def _read(self) -> bool:
        if select.select([self.fd], [], [], 0.2)[0]:
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return False
            self.seen += data.decode("utf-8", "replace")
            return bool(data)
        return True

    def send(self, text: str) -> None:
        os.write(self.fd, text.encode())

    def line(self, text: str, expect: str) -> str:
        self.send(text + "\n")
        self.expect(re.escape(text.strip()[-20:]))  # the echo
        out = self.expect(expect)
        self.expect(PROMPT)
        return out

    def close(self) -> int:
        self.send("\x04")
        end = time.monotonic() + 30
        while self.proc.poll() is None and time.monotonic() < end:
            self._read()
        return self.proc.wait(1)


PROMPT = r"epigram\(\w+\)> "


@pytest.fixture
def terminal(root):
    opened: list[Terminal] = []

    def start(*args: str, **env: str) -> Terminal:
        t = Terminal(root, *args, **env)
        opened.append(t)
        return t

    yield start
    for t in opened:
        if t.proc.poll() is None:
            t.proc.kill()
            t.proc.wait()
        os.close(t.fd)


def test_prompt_session(root, terminal):
    t = terminal()
    banner = t.expect(PROMPT)
    for name in ("app", "config", "models", "services", "prompts", "client", "ctx", "reload()"):
        assert re.search(rf"^\s*{re.escape(name)}\s", banner, re.MULTILINE), name
    assert "profile dev" in banner and "WARNING" not in banner
    t.line("x = 41", "")
    t.line("x + 1", r"\b42\r?\n")
    t.line("_ + 1", r"\b43\r?\n")
    t.line('(await client.get("/hello")).json()', "version one")
    out = t.line("1 / 0", "ZeroDivisionError: division by zero")
    assert "Traceback" in out and "cmd_console" not in out
    t.line("def broken(:", "SyntaxError")
    t.send("for i in range(2):\n    print('row', i)\n\n")
    t.expect(r"row 0\r?\nrow 1\r?\n")
    t.expect(PROMPT)
    t.line("x", r"\b41\r?\n")  # the variables are still there
    assert t.close() == 0
    assert (root / "stopped").exists()


def test_ctrl_c_stops_the_call_and_keeps_the_session(root, terminal):
    t = terminal()
    t.expect(PROMPT)
    for code in ("import asyncio; print('go'); await asyncio.sleep(60)", "print('go')\nwhile True: pass\n"):
        t.send(code + "\n")
        t.expect(r"go\r?\n")
        time.sleep(0.5)
        t.send("\x03")
        t.expect("KeyboardInterrupt")
        t.expect(PROMPT)
    t.send("half a line")
    t.expect("half a line")
    t.send("\x03")
    t.expect("KeyboardInterrupt")
    t.expect(PROMPT)
    t.line("40 + 2", r"\b42\r?\n")
    assert t.close() == 0
    assert (root / "stopped").exists()


def test_cancelled_model_call_is_recorded_and_releases_its_budget(root, terminal):
    t = terminal()
    t.expect(PROMPT)
    t.line('app.registry._models["fast"].delay_s = 60', "")
    t.send("print('go'); await models['fast'].complete([Message(role='user', content='hi')])\n")
    t.expect(r"go\r?\n")
    time.sleep(0.5)
    t.send("\x03")
    t.expect(PROMPT)
    t.line("app.pipeline.budgets._cache[ctx.key.id].held", r"\n0\.0\r?\n")
    assert t.close() == 0
    (rec,) = read_events(root)
    assert rec["cancelled"] is True and rec["status"] == 499


def test_background_tasks_run_while_the_prompt_waits(terminal):
    t = terminal()
    t.expect(PROMPT)
    t.line("import asyncio, time; done = []", "")
    t.line("async def later(): await asyncio.sleep(0.2); done.append(time.monotonic())\n", "")
    t.line("task = asyncio.create_task(later())", "")
    time.sleep(1.5)
    t.line("time.monotonic() - done[0] > 0.5", r"\nTrue\r?\n")
    assert t.close() == 0


def test_reload_at_the_prompt(root, terminal):
    t = terminal()
    t.expect(PROMPT)
    t.line("mine = 5", "")
    path = root / "app/services/greeter.py"
    path.write_text(path.read_text().replace("version one", "second version"))
    assert "<epigram" not in t.line("reload()", "Reloaded")
    t.line("mine, services['Greeter'].hello()", re.escape("(5, 'second version')"))
    path.write_text("def broken(:")
    t.line("reload()", "still running")
    t.line("services['Greeter'].hello()", "second version")
    assert t.close() == 0


def test_tab_completion(terminal):
    t = terminal()
    t.expect(PROMPT)
    t.send("config.prof\t")
    t.expect(r"config\.profile")
    t.send("\n")
    t.expect(r"'dev'")
    t.expect(PROMPT)  # Linux loses a Ctrl-D that arrives before the prompt
    assert t.close() == 0


def test_history_is_private_and_skips_secrets(root, terminal):
    history = root / ".epigram" / "console_history"
    raw = "sk-" + "a1b2c3d4" * 5
    t = terminal()
    t.expect(PROMPT)
    t.line("kept = 1", "")
    t.line(f"k = '{raw}'", "")
    t.line("password = 'hunter22'", "")
    t.line("who = 'a@example.com'", "")
    assert t.close() == 0
    assert history.read_text() == "kept = 1\n"
    assert stat.S_IMODE(history.stat().st_mode) == 0o600
    t = terminal()
    t.expect(PROMPT)
    t.send("\x10")  # Ctrl-P: the previous line
    t.expect("kept = 1")
    t.send("\n")
    t.expect(PROMPT)
    assert t.close() == 0
    before = history.read_text()
    t = terminal("--no-history")
    t.expect(PROMPT)
    t.line("not_kept = 1", "")
    assert t.close() == 0
    assert history.read_text() == before


def test_production_prompt_warns(terminal):
    t = terminal("--profile", "prod")
    banner = t.expect(r"epigram\(prod\)> ")
    assert "WARNING" in banner and "production" in banner
    assert t.close() == 0


def test_json_is_refused_at_the_prompt(terminal):
    t = terminal("--json")
    t.expect("--json needs -c or piped code")
    t.proc.wait(30)
    assert t.proc.returncode == 2


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_signals_shut_the_app_down(root, terminal, sig):
    t = terminal()
    t.expect(PROMPT)
    t.proc.send_signal(sig)
    end = time.monotonic() + 30
    while t.proc.poll() is None and time.monotonic() < end:
        t._read()
    assert t.proc.returncode == 128 + sig
    assert (root / "stopped").exists()
