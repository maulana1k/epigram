"""`epigram console [-c CODE] [--no-history]`: a Python prompt with the app running in this process.

Threads and Ctrl-C: the user's code and the event loop run on the main thread, so Ctrl-C interrupts both blocking code
and an `await`. While the prompt waits for a line, a helper thread runs the same loop, so background tasks and jobs go
on. The two never run it at the same time.
"""

from __future__ import annotations

import argparse
import ast
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from epigram.cli._common import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, CliError, emit, load, read_stdin, wants_json

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterable

    from epigram.config import Config
    from epigram.console import Session
    from epigram.observe.scrub import Scrubber

PRODUCTION = ("prod", "production")
HISTORY_FILE = ".epigram/console_history"
HISTORY_LINES = 1000
EXIT_INTERRUPTED = 130


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser(
        "console", parents=[common], help="a Python prompt with your app running (dev profile)",
        description="Start the app in this process and open a Python prompt with top-level await. With -c, or with "
        "code piped to stdin, run that code and exit: 0, 1 when it raised an error, or the code of sys.exit().",
    )
    p.add_argument("-c", dest="code", metavar="CODE", help="run this code instead of opening the prompt")
    p.add_argument("--no-history", action="store_true", help=f"do not read or write {HISTORY_FILE}")
    p.set_defaults(func=run)


# ------------------------------------------------------------------ secrets


class SafeStream:
    """stdout or stderr with every write scrubbed. Everything else is the real stream (`input()` needs its fileno)."""

    def __init__(self, stream: Any, scrub: Scrubber):
        self._stream, self._scrub = stream, scrub
        self.at_line_start = True

    def write(self, text: str) -> int:
        if text:
            self._stream.write(self._scrub(text))
            self.at_line_start = text.endswith("\n")
        return len(text)

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


# ------------------------------------------------------------------ history


class History:
    """Prompt lines in `.epigram/console_history`, plain text, mode 0600. A statement that holds a secret or personal data
    is not saved. Our own file instead of readline's: GNU readline and libedit write different formats."""

    def __init__(self, path: Path, scrub: Scrubber):
        self.path, self.scrub = path, scrub

    def _open(self, flags: int) -> int:
        fd = os.open(self.path, flags | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.fchmod(fd, 0o600)
        return fd

    def load(self, readline: Any) -> None:
        try:
            self.path.parent.mkdir(exist_ok=True)
            with os.fdopen(self._open(os.O_RDWR), "r+", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
                if len(lines) > HISTORY_LINES:
                    lines = lines[-HISTORY_LINES:]
                    f.seek(0)
                    f.truncate()
                    f.write("\n".join(lines) + "\n")
        except OSError as exc:
            print(f"note: no history ({exc})", file=sys.stderr)
            return
        for line in lines:
            readline.add_history(line)

    def private(self, source: str) -> bool:
        from epigram import pii
        from epigram.observe.scrub import SECRET_LITERAL

        if len(source) > 1 << 20 or SECRET_LITERAL.search(source):
            return True
        return self.scrub(source) != source or bool(pii.scan(source))

    def add(self, source: str) -> None:
        lines = [line for line in source.splitlines() if line.strip()]
        if not lines or self.private(source):
            return
        try:
            with os.fdopen(self._open(os.O_WRONLY | os.O_APPEND), "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except OSError:
            pass  # load() said why


# ------------------------------------------------------------------ running code


class Console:
    """The event loop, the names and the exit code of one `epigram console` run."""

    def __init__(self, config: Config, scrub: Scrubber):
        import asyncio
        import contextvars
        import types

        from epigram.console import Session

        self.scrub = scrub
        self.runner = asyncio.Runner()
        self.loop = self.runner.get_loop()
        self.context = contextvars.copy_context()  # one for all lines: a contextvar set in a line stays set
        module = types.ModuleType("__console__")  # registered, so pydantic and pickle find classes defined here
        sys.modules["__console__"] = module
        self.names = module.__dict__
        self.session: Session = Session(config, self.names, self.say)
        self.line = 0
        self.error = ""  # the last error in one line, for --json

    def say(self, text: str) -> None:
        print(text, file=sys.stderr, flush=True)

    # -- the loop ----------------------------------------------------------------------------------------------------
    def run(self, coro: Any) -> Any:
        """Run `coro` on the main thread. Ctrl-C raises KeyboardInterrupt in code that is executing and cancels code
        that is waiting."""
        import asyncio
        import signal

        task = self.loop.create_task(coro, context=self.context)

        def on_sigint(_signum: int, _frame: Any) -> None:
            if self.session.stopping:
                os.write(2, b"\nShutting the app down, please wait.\n")
            elif asyncio.current_task(self.loop) is task:
                raise KeyboardInterrupt
            else:
                task.cancel()
                self.loop.call_soon_threadsafe(lambda: None)  # wake the loop

        before = signal.signal(signal.SIGINT, on_sigint)
        try:
            return self.loop.run_until_complete(task)
        except asyncio.CancelledError:
            raise KeyboardInterrupt from None
        except BaseException:
            if not task.done():  # a signal ended the loop, not the task: finish the task before the loop is used again
                task.cancel()
                self.loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
            raise
        finally:
            signal.signal(signal.SIGINT, before)

    def read_line(self, prompt: str) -> str:
        """`input()`, with the loop running in a helper thread meanwhile.

        `input()` shows the prompt a moment before it waits for keys. Python only notes a signal that arrives in between,
        and handles it at the next key press. So the helper thread interrupts the wait after a signal: that runs the
        handler that is due, and does nothing when it already ran."""
        import signal
        import socket
        import threading

        reader, writer = socket.socketpair()
        reader.setblocking(False)
        writer.setblocking(False)
        main = threading.get_ident()

        def noted() -> None:
            if any(n != signal.SIGURG for n in reader.recv(64)):
                for delay in (0.05, 0.5, 5):  # more than once, for a machine that is too busy to be waiting yet
                    self.loop.call_later(delay, wake)

        def wake() -> None:
            if waiting:
                signal.pthread_kill(main, signal.SIGURG)

        def spin() -> None:
            import asyncio

            asyncio.set_event_loop(self.loop)
            self.loop.run_forever()

        waiting = True
        self.loop.add_reader(reader, noted)
        urgent = signal.signal(signal.SIGURG, lambda _signum, _frame: None)
        wakeup = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)
        thread = threading.Thread(target=spin, name="epigram-console-loop", daemon=True)
        thread.start()
        try:
            return input(prompt)
        finally:
            waiting = False
            self.loop.call_soon_threadsafe(self.loop.stop)
            while thread.is_alive():
                try:
                    thread.join()
                except KeyboardInterrupt:
                    continue
            signal.set_wakeup_fd(wakeup)
            signal.signal(signal.SIGURG, urgent)
            self.loop.remove_reader(reader)
            reader.close()
            writer.close()

    # -- code --------------------------------------------------------------------------------------------------------
    def execute(self, codes: list[Any]) -> int:
        """Run compiled code. Returns the exit code it stands for; raises SystemExit when the code asks to leave."""
        import types

        async def go() -> None:
            for code in codes:
                result = types.FunctionType(code, self.names)()
                if code.co_flags & 0x80:  # inspect.CO_COROUTINE: it has a top-level await
                    await result

        try:
            self.run(go())
            if self.session.pending_reload:
                self.session.pending_reload = False
                self.run(self.session.do_reload())
        except SystemExit:
            raise
        except KeyboardInterrupt:
            self.session.pending_reload = False
            self.fail("KeyboardInterrupt", None)
            return EXIT_INTERRUPTED
        except BaseException as exc:  # noqa: BLE001 (any error of the user's code is shown, and the session goes on)
            self.session.pending_reload = False
            self.show(exc)
            return EXIT_FAILURE
        finally:
            app = self.session.app
            if app is not None:  # a reload may have brought new secrets
                self.scrub.learn(self.session.config, (app.dev_key, self.session.raw_key))
        return EXIT_OK

    def fail(self, summary: str, details: str | None) -> None:
        self.error = self.scrub(summary)
        out: Any = sys.stdout
        if not getattr(out, "at_line_start", True):
            print(flush=True)
        sys.stdout.flush()
        print(details if details is not None else summary, file=sys.stderr, end="" if details else "\n", flush=True)

    def show(self, exc: BaseException) -> None:
        """A normal traceback without the console's own frames."""
        import traceback

        tb = step = exc.__traceback__
        while step is not None:  # keep what comes after our last frame (`go` in execute)
            if step.tb_frame.f_code.co_filename == __file__:
                tb = step.tb_next
            step = step.tb_next
        exc.__traceback__ = tb
        sys.last_exc, sys.last_type, sys.last_value, sys.last_traceback = exc, type(exc), exc, tb  # for pdb.pm()
        summary = "".join(traceback.format_exception_only(type(exc), exc)).strip().splitlines()
        self.fail(summary[-1] if summary else type(exc).__name__, "".join(traceback.format_exception(exc)))

    def remember(self, source: str, name: str) -> str:
        """Register `source` so that tracebacks and `inspect.getsource` can show its lines."""
        import linecache

        lines = [line + "\n" for line in source.splitlines()]
        linecache.cache[name] = (len(source), None, lines, name)  # type: ignore[assignment]
        return name

    def script(self, source: str, name: str) -> int:
        """`-c` and piped code: all of it is compiled first, and a final expression is shown like at the prompt."""
        self.remember(source, name)
        flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
        try:
            tree = compile(source, name, "exec", flags | ast.PyCF_ONLY_AST)
            last = [tree.body.pop()] if tree.body and isinstance(tree.body[-1], ast.Expr) else []
            codes = [compile(tree, name, "exec", flags)]
            if last:
                codes.append(compile(ast.Interactive(last), name, "single", flags))
        except (SyntaxError, ValueError) as exc:
            self.show(exc.with_traceback(None))
            return EXIT_FAILURE
        return self.execute(codes)

    def prompt(self, history: History | None) -> None:
        """Read and run statements until Ctrl-D or exit()."""
        import codeop

        compiler = codeop.CommandCompiler()
        compiler.compiler.flags |= ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
        first, more = f"epigram({self.session.profile})> ", "... "
        lines: list[str] = []
        while True:
            out: Any = sys.stdout
            if not out.at_line_start:
                print()
            try:
                line = self.read_line(more if lines else first)
            except EOFError:
                out._stream.write("\n")
                return
            except KeyboardInterrupt:
                print("\nKeyboardInterrupt")
                lines = []
                continue
            lines.append(line)
            source = "\n".join(lines)
            name = f"<console-{self.line + 1}>"
            code = None
            try:
                code = compiler(source, name, "single")
                if code is None:
                    continue
            except (SyntaxError, OverflowError, ValueError) as exc:
                self.show(exc.with_traceback(None))
            lines = []
            self.line += 1
            if history is not None:
                history.add(source)
            if code is not None:
                self.remember(source, name)
                self.execute([code])

    # -- lifecycle ---------------------------------------------------------------------------------------------------
    def start(self) -> None:
        self.run(self.session.start())
        assert self.session.app is not None
        self.scrub.learn(self.session.config, (self.session.app.dev_key, self.session.raw_key))
        if self.session.new_dev_key is not None:
            self.say(f"Created the dev admin key: {_shown(self.session.new_dev_key, self.session.root)}")

    def stop(self) -> None:
        try:
            self.run(self.session.stop())
        finally:
            self.runner.close()


# ------------------------------------------------------------------ command


def _shown(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _config(args: argparse.Namespace) -> Config:
    env = os.environ.get("EPIGRAM_PROFILE")
    if args.profile is None and env in PRODUCTION:
        raise CliError(f"EPIGRAM_PROFILE is {env}. To open a console on production, say so: epigram console --profile {env}",
                       EXIT_USAGE)
    return load(args, "dev")


def _in_use(config: Config, exc: Any) -> CliError:
    """The lock is held: one data directory has one writer, so the console does not start."""
    from epigram.storage import data_dir
    from epigram.storage.lock import LOCK_FILE, _holder

    where = data_dir(config)
    return CliError(
        f"F904: {_shown(where, Path(config.root))} is in use by another epigram process ({_holder(where / LOCK_FILE)}), such "
        "as `epigram dev`. The event log has one writer, so a console cannot run next to it. Stop that process, or give the "
        "console its own data directory, with its own keys, records and budgets: "
        "EPIGRAM__STORAGE__PATH=.epigram/console-data epigram console",
        EXIT_FAILURE, exc.diagnostic,
    )


def _banner(session: Session) -> str:
    from epigram._version import __version__
    from epigram.config import LLM_PROVIDERS
    from epigram.storage import data_dir

    config, names = session.config, session.namespace
    llm = [n for n, m in config.models.items() if m.provider in LLM_PROVIDERS or m.price_in_per_mtok is not None]
    ask = f': await models["{llm[0]}"].complete([Message(role="user", content="hi")])' if llm else ""
    prompts = list(names["prompts"])
    refs = ", ".join(p.ref for p in prompts) or "none"
    rows = [
        ("app", "the running Epigram app"),
        ("config", "settings from epigram.toml and the environment"),
        ("models", (", ".join(config.models) or "none") + ask),
        ("services", ", ".join(names["services"]) or "none"),
        ("prompts", refs + (f': prompts.get("{prompts[0].name}")' if prompts else "")),
        ("client", 'HTTP client for this app: (await client.get("/healthz")).json()'),
        ("ctx", "a request context, as a handler gets it"),
        ("reload()", "load app/ and epigram.toml again; your variables stay"),
    ]
    where = _shown(data_dir(config), session.root)
    out = [f"epigram {__version__} console: profile {session.profile}, data in {where}"]
    out += [f"  {n:<9} {text}" for n, text in rows]
    if session.app is not None and session.app.job_specs:
        out.append("Queued jobs run while this console is open.")
    out.append("Ctrl-C stops a running call. Ctrl-D leaves.")
    return "\n".join(out)


def _setup_readline(names: dict[str, Any], history: History | None) -> None:
    try:
        import readline
        import rlcompleter
    except ImportError:  # Python built without readline: a plain prompt
        return
    readline.set_completer(rlcompleter.Completer(names).complete)
    libedit = "libedit" in (readline.__doc__ or "")
    readline.parse_and_bind("bind ^I rl_complete" if libedit else "tab: complete")
    if history is not None:
        history.load(readline)


def run(args: argparse.Namespace) -> int:
    import signal

    from epigram.console import Reload

    interactive = args.code is None and sys.stdin.isatty()
    if interactive and wants_json(args):
        raise CliError("--json needs -c or piped code: the prompt has no single result", EXIT_USAGE)
    config = _config(args)
    source = args.code if interactive or args.code is not None else read_stdin(strict=True)

    def on_term(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    from epigram.observe.scrub import Scrubber

    scrub = Scrubber()
    scrub.learn(config)
    real = sys.stdout, sys.stderr, sys.displayhook
    before = {s: signal.signal(s, on_term) for s in (signal.SIGTERM, signal.SIGHUP)}
    captured = None
    result: list[str] = []
    if wants_json(args):
        import io

        captured = io.StringIO()

    def display(value: Any) -> None:
        if value is None or isinstance(value, Reload):  # reload() without await: the console reloads next
            return
        if captured is None:
            real[2](value)  # prints the repr and sets _
        else:
            result.append(repr(value))

    sys.displayhook = display
    sys.stdout = SafeStream(captured or real[0], scrub)  # type: ignore[assignment]
    sys.stderr = SafeStream(real[1], scrub)  # type: ignore[assignment]
    console = None
    try:
        if config.profile in PRODUCTION:
            print(f"WARNING: this console runs on production (profile {config.profile}). Model calls cost real money, "
                  "and what you change is changed for real.", file=sys.stderr, flush=True)
        console = Console(config, scrub)
        try:
            code = _session(console, args, source)
        finally:
            console.stop()
    finally:
        sys.stdout.flush()
        sys.stdout, sys.stderr, sys.displayhook = real
        for signum, handler in before.items():
            signal.signal(signum, handler)
    if captured is not None:
        data: dict[str, Any] = {"exit_code": code, "output": captured.getvalue()}
        if code == EXIT_OK:
            data["result"] = scrub(result[-1]) if result else None
        elif console.error:
            data["error"] = console.error
        emit(args, command="console", ok=code == EXIT_OK, data=data)
    return code


def _session(console: Console, args: argparse.Namespace, source: str | None) -> int:
    from epigram.errors import StartupError

    try:
        console.start()
    except StartupError as exc:
        if exc.diagnostic is not None and exc.diagnostic.code == "F904":
            raise _in_use(console.session.config, exc) from None
        raise
    try:
        if source is not None:
            return console.script(source, "<string>" if args.code is not None else "<stdin>")
        history = None if args.no_history else History(console.session.root / HISTORY_FILE, console.scrub)
        _setup_readline(console.names, history)
        print(_banner(console.session))
        console.prompt(history)
        return EXIT_OK
    except SystemExit as exc:  # exit(), sys.exit() or a signal
        if exc.code is None or isinstance(exc.code, int):
            return exc.code or EXIT_OK
        console.fail(str(exc.code), None)
        return EXIT_FAILURE
