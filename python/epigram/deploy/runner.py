"""Runs the commands of a deploy plan with the local `docker` and `ssh`, and reads the server's answers."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field

from epigram.deploy.plan import Command
from epigram.deploy.scripts import ANSWER

SSH_FAILED = 255  # ssh's own exit code: no connection, a refused host key or login, or a broken connection


@dataclass(slots=True)
class Answer:
    """What a server script said: every `key=value` line, and its exit code."""

    code: int
    values: dict[str, list[str]] = field(default_factory=dict)

    def get(self, key: str) -> str:
        return (self.values.get(key) or [""])[-1]

    def all(self, key: str) -> list[str]:
        return self.values.get(key, [])

    @property
    def result(self) -> str:
        """`ok`, a failure name, or "" when the script did not finish (the connection broke)."""
        return self.get("result")


def parse(text: str, code: int) -> Answer:
    out = Answer(code)
    for line in text.splitlines():
        if line.startswith(ANSWER) and "=" in line:
            key, _, value = line[len(ANSWER):].partition("=")
            out.values.setdefault(key, []).append("".join(c for c in value if c.isprintable()))
    return out


def _env(extra: Mapping[str, str]) -> dict[str, str] | None:
    return {**os.environ, **extra} if extra else None


def ask(command: Command, data: bytes | None = None) -> Answer:
    """Run a script on the server. ssh and Docker errors go straight to the user's stderr."""
    if command.script is not None:
        data = command.script.encode()
    done = subprocess.run(command.argv, check=False, input=data or b"", stdout=subprocess.PIPE)
    return parse(done.stdout.decode(errors="replace"), done.returncode)


def run(command: Command, stdout: int | None = None) -> int:
    return subprocess.run(command.argv, check=False, env=_env(command.env), stdin=subprocess.DEVNULL, stdout=stdout).returncode


def output(command: Command) -> tuple[int, str]:
    done = subprocess.run(command.argv, check=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    return done.returncode, done.stdout.decode(errors="replace").strip()


def pipe(command: Command) -> tuple[int, int]:
    """Run `argv | pipe_to` and return both exit codes: a sender that fails must not look like success."""
    assert command.pipe_to is not None
    with subprocess.Popen(command.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as sender:
        receiver = subprocess.Popen(command.pipe_to, stdin=sender.stdout, stdout=subprocess.DEVNULL)
        assert sender.stdout is not None
        sender.stdout.close()  # the receiver holds the only copy, so the sender sees it when the receiver stops
        received = receiver.wait()
    return sender.returncode, received
