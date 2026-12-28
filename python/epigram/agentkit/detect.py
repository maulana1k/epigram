"""Which coding agent is running this command, set up in this project, or installed on this machine."""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from pathlib import Path

# Checked in this order: an agent started from another agent's terminal inherits the outer agent's variable, and
# CLAUDECODE is also set in editor terminals, so it comes last.
AGENT_ENV = (("CODEX_THREAD_ID", "codex"), ("CURSOR_AGENT", "grok"), ("CLAUDECODE", "claude"))
_MARKERS = (("claude", ".claude"), ("grok", ".cursor"), ("codex", ".codex"))
_COMMANDS = (("claude", "claude"), ("grok", "cursor-agent"), ("codex", "codex"))


def running_agent(env: Mapping[str, str] | None = None) -> str | None:
    """The agent whose shell this command runs in, or None for a person or a script."""
    env = os.environ if env is None else env
    return next((agent for name, agent in AGENT_ENV if env.get(name)), None)


def project_agents(root: Path) -> list[str]:
    """Agents that already have a config directory in the project."""
    return [agent for agent, marker in _MARKERS if (root / marker).is_dir()]


def installed_agents() -> list[str]:
    """Agents whose command is on PATH."""
    return [agent for agent, command in _COMMANDS if shutil.which(command)]
