"""Agent kit manager: managed files and blocks, `.epigram/agent.lock`."""

from epigram.agentkit.detect import installed_agents, project_agents, running_agent
from epigram.agentkit.manager import (
    LOCK_PATH,
    LOCK_SCHEMA,
    AgentKitError,
    FileReport,
    SyncResult,
    available_agents,
    canonical_agent,
    read_lock,
    status,
    sync,
)

__all__ = [
    "LOCK_PATH",
    "LOCK_SCHEMA",
    "AgentKitError",
    "FileReport",
    "SyncResult",
    "available_agents",
    "canonical_agent",
    "installed_agents",
    "project_agents",
    "read_lock",
    "running_agent",
    "status",
    "sync",
]
