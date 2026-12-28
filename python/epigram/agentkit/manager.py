"""Agent kit manager.

A kit is a directory `kits/<agent>/` of template files that mirror paths in the project (dotfiles are stored as
`dot_<name>`). Every file is managed, never both managed and owned:

- `kind: file`: the whole file is managed (no `epigram:managed` markers in the template).
- `kind: block`: a Markdown file whose template holds managed blocks; only block bodies are managed.

The skills and helper agents of Codex and Grok Build are written from the Claude kit (`shared.py`).

`AGENTS.md` blocks come from the project template and are managed whatever agent is chosen. State lives in
`.epigram/agent.lock`; lock keys are `<path>` for files and `<path>#<block id>` for blocks.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from epigram._version import __version__
from epigram.agentkit.shared import SKILLS_DIR, shared_files
from epigram.agentkit_blocks import parse_blocks, render_block, replace_block
from epigram.diagnostics import Diagnostic

LOCK_PATH = ".epigram/agent.lock"
LOCK_SCHEMA = "epigram.agent-lock/1"
AGENTS = ("claude", "grok", "codex")
AGENT_ALIASES = {"cursor": "grok"}  # Cursor was renamed Grok Build; the old name stays accepted
AGENT_CHOICES = (*AGENTS, *AGENT_ALIASES)
_KIT_DIRS = {"grok": "cursor"}  # the kit directory keeps its old name (project config still lives in `.cursor/`)
PROJECT_TEMPLATES = ("chat", "minimal", "local")
AGENTS_MD = "AGENTS.md"
_DOCS = "api-reference/diagnostics.md"


def canonical_agent(name: str) -> str:
    """Map an alias (`cursor`) to the kit name (`grok`)."""
    return AGENT_ALIASES.get(name, name)


class AgentKitError(Exception):
    """A failure the user can act on (the CLI turns it into a `CliError`)."""


@dataclass(slots=True)
class FileReport:
    path: str  # `<path>` or `<path>#<block id>`
    kind: str  # file | block
    action: str  # created | updated | unchanged | adopted | conflict
    epigram_new: str | None = None

    def to_json(self) -> dict[str, object]:
        out: dict[str, object] = {"path": self.path, "kind": self.kind, "action": self.action}
        if self.epigram_new:
            out["epigram_new"] = self.epigram_new
        return out


@dataclass(slots=True)
class SyncResult:
    agents: list[str]
    files: list[FileReport] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)

    def to_json(self) -> dict[str, object]:
        return {
            "epigram": __version__,
            "agents": self.agents,
            "files": [f.to_json() for f in self.files],
            "epigram_new": sorted({f.epigram_new for f in self.files if f.epigram_new}),
        }


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _kits_root():
    from importlib import resources

    return resources.files("epigram").joinpath("agentkit", "kits")


def available_agents() -> list[str]:
    """Agents whose kit directory ships in this build."""
    root = _kits_root()
    return [a for a in AGENTS if root.joinpath(_kit_dir(a)).is_dir() and any(root.joinpath(_kit_dir(a)).iterdir())]


def _kit_dir(agent: str) -> str:
    return _KIT_DIRS.get(agent, agent)


def _render(text: str, project: str) -> str:
    return text.replace("{{project_name}}", project).replace("{{epigram_version}}", __version__)


def _walk(src, prefix: str = ""):
    for entry in sorted(src.iterdir(), key=lambda e: e.name):
        if entry.name == "__pycache__" or entry.name.endswith(".pyc"):
            continue
        name = "." + entry.name[4:] if entry.name.startswith("dot_") else entry.name
        if entry.is_dir():
            yield from _walk(entry, f"{prefix}{name}/")
        else:
            yield f"{prefix}{name}", entry.read_text(encoding="utf-8")


def _kit_files(agent: str, project: str) -> dict[str, str]:
    return {p: _render(t, project) for p, t in _walk(_kits_root().joinpath(_kit_dir(agent)))}


def _all_kit_files(agents: list[str], project: str, locked: dict) -> dict[str, str]:
    """Every kit file of `agents`, each path once. Grok Build also reads `.claude/skills`, so with the Claude kit in
    the project it gets no second copy of the skills, unless an earlier run wrote one that must stay current."""
    out: dict[str, str] = {}
    claude_kit = _kit_files("claude", project) if set(agents) - {"claude"} else {}
    for agent in agents:
        out |= _kit_files(agent, project)
        skip_skills = agent == "grok" and "claude" in agents
        for path, text in shared_files(agent, claude_kit).items():
            if not (skip_skills and path.startswith(SKILLS_DIR) and path not in locked):
                out[path] = text
    return out


def _template_agents_md(template: str, project: str) -> str:
    from importlib import resources

    src = resources.files("epigram").joinpath("templates", "project", template, AGENTS_MD)
    return _render(src.read_text(encoding="utf-8"), project)


def _block_hashes(text: str) -> set[str]:
    try:
        return {sha256(b.body) for b in parse_blocks(text).values()}
    except ValueError:
        return set()


def detect_template(root: Path, lock: dict, project: str) -> str:
    """Which project template this project's AGENTS.md blocks came from (the lock does not record it).

    Scores each template by how many of its block bodies match the lock hashes or the current AGENTS.md; ties go to
    the first of chat, minimal, local.
    """
    known = {v["sha256"] for k, v in lock.get("files", {}).items() if k.startswith(f"{AGENTS_MD}#")}
    path = root / AGENTS_MD
    if path.is_file():
        known |= _block_hashes(path.read_text(encoding="utf-8"))
    best, best_score = PROJECT_TEMPLATES[0], -1
    for template in PROJECT_TEMPLATES:
        score = len(known & _block_hashes(_template_agents_md(template, project)))
        if score > best_score:
            best, best_score = template, score
    return best


def read_lock(root: Path) -> dict | None:
    path = root / LOCK_PATH
    if not path.is_file():
        return None
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise AgentKitError(f"cannot read {LOCK_PATH}: {exc}") from exc
    if not isinstance(lock, dict) or lock.get("schema") != LOCK_SCHEMA:
        raise AgentKitError(f"{LOCK_PATH} has an unknown schema (expected {LOCK_SCHEMA})")
    lock.setdefault("agents", [])
    lock.setdefault("files", {})
    # The file is committed, so it can be damaged by a merge or written by someone else.
    agents, files = lock["agents"], lock["files"]
    if not (isinstance(agents, list) and all(isinstance(a, str) for a in agents) and isinstance(files, dict)
            and all(isinstance(e, dict) and isinstance(e.get("sha256"), str) for e in files.values())):
        raise AgentKitError(f"{LOCK_PATH} is damaged; restore it from git")
    if any(Path(key.split("#", 1)[0]).is_absolute() or ".." in Path(key.split("#", 1)[0]).parts for key in files):
        raise AgentKitError(f"{LOCK_PATH} names a file outside the project; restore it from git")
    # A legacy lock may record "cursor": it is the grok kit (rewritten on the next sync).
    lock["agents"] = list(dict.fromkeys(canonical_agent(a) for a in lock["agents"]))
    return lock


def _write_lock(root: Path, lock: dict) -> None:
    path = root / LOCK_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _conflict_diag(path: str, new_path: str) -> Diagnostic:
    return Diagnostic(
        code="F702",
        severity="warning",
        message=f"{path} was edited by hand, so epigram did not overwrite it",
        file=path,
        hint=f"Merge {new_path} into {path}, then run `epigram agent update` again.",
        docs=f"{_DOCS}#f702",
    )


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _sync_file(root: Path, rel: str, desired: str, lock_files: dict, result: SyncResult) -> None:
    path = root / rel
    entry = lock_files.get(rel)
    new_hash = sha256(desired)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(desired, encoding="utf-8")
        lock_files[rel] = {"sha256": new_hash, "kind": "file"}
        result.files.append(FileReport(rel, "file", "created"))
        return
    current = _read_text(path)
    cur_hash = sha256(current)
    if cur_hash == new_hash:
        action = "unchanged" if entry else "adopted"
        lock_files[rel] = {"sha256": new_hash, "kind": "file"}
        result.files.append(FileReport(rel, "file", action))
    elif entry and entry["sha256"] == cur_hash:
        path.write_text(desired, encoding="utf-8")
        lock_files[rel] = {"sha256": new_hash, "kind": "file"}
        result.files.append(FileReport(rel, "file", "updated"))
    else:
        (root / f"{rel}.epigram-new").write_text(desired, encoding="utf-8")
        result.files.append(FileReport(rel, "file", "conflict", f"{rel}.epigram-new"))
        result.diagnostics.append(_conflict_diag(rel, f"{rel}.epigram-new"))


def _apply(text: str, blocks: dict, ids) -> str:
    for bid in ids:
        body = blocks[bid].body
        try:
            text = replace_block(text, bid, body, __version__)
        except KeyError:
            text = text.rstrip("\n") + "\n\n" + render_block(bid, body, __version__) + "\n"
    return text


def _sync_blocks(root: Path, rel: str, desired: str, lock_files: dict, result: SyncResult) -> None:
    path = root / rel
    want = parse_blocks(desired)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(desired, encoding="utf-8")
        for bid, block in want.items():
            lock_files[f"{rel}#{bid}"] = {"sha256": sha256(block.body), "kind": "block", "block": bid}
            result.files.append(FileReport(f"{rel}#{bid}", "block", "created"))
        return
    current = _read_text(path)
    try:
        have = parse_blocks(current)
    except ValueError as exc:
        raise AgentKitError(f"{rel}: {exc}") from exc
    clean: list[str] = []
    edited: list[str] = []
    for bid, block in want.items():
        key = f"{rel}#{bid}"
        entry = lock_files.get(key)
        new_hash = sha256(block.body)
        cur = have.get(bid)
        if cur is None:
            clean.append(bid)  # a deleted managed block is recreated
            lock_files[key] = {"sha256": new_hash, "kind": "block", "block": bid}
            result.files.append(FileReport(key, "block", "created"))
        elif sha256(cur.body) == new_hash:
            lock_files[key] = {"sha256": new_hash, "kind": "block", "block": bid}
            result.files.append(FileReport(key, "block", "unchanged" if entry else "adopted"))
            if cur.version != __version__:
                clean.append(bid)  # same body, refresh the version marker
        elif entry and entry["sha256"] == sha256(cur.body):
            clean.append(bid)
            lock_files[key] = {"sha256": new_hash, "kind": "block", "block": bid}
            result.files.append(FileReport(key, "block", "updated"))
        else:
            edited.append(bid)
            result.files.append(FileReport(key, "block", "conflict", f"{rel}.epigram-new"))
    updated = _apply(current, want, clean)
    if updated != current:
        path.write_text(updated, encoding="utf-8")
    if edited:
        (root / f"{rel}.epigram-new").write_text(_apply(updated, want, edited), encoding="utf-8")
        result.diagnostics.append(_conflict_diag(rel, f"{rel}.epigram-new"))


def sync(
    root: Path,
    *,
    add_agents: list[str] | None = None,
    template: str | None = None,
    project: str | None = None,
) -> SyncResult:
    """Write or refresh every managed file and block, then rewrite the lock.

    `add_agents` adds kits to the ones already in the lock (init). Existing lock entries decide whether a file is
    overwritten (hash equals the lock) or kept with a `.epigram-new` next to it (edited by hand).
    """
    project = project or root.name
    lock = read_lock(root) or {"schema": LOCK_SCHEMA, "epigram": __version__, "agents": [], "files": {}}
    agents = list(lock["agents"])
    for agent in (canonical_agent(a) for a in add_agents or []):
        if agent not in available_agents():
            raise AgentKitError(f"the {agent} kit is not available yet in this build")
        if agent not in agents:
            agents.append(agent)
    for agent in agents:
        if agent not in available_agents():
            raise AgentKitError(f"the {agent} kit in {LOCK_PATH} is not available in this build")
    template = template or lock.get("template") or detect_template(root, lock, project)  # inference: legacy locks
    result = SyncResult(agents=agents)
    files: dict = lock["files"]
    _sync_blocks(root, AGENTS_MD, _template_agents_md(template, project), files, result)
    for rel, text in _all_kit_files(agents, project, files).items():
        if "epigram:managed:start" in text:
            _sync_blocks(root, rel, text, files, result)
        else:
            _sync_file(root, rel, text, files, result)
    _write_lock(
        root,
        {"schema": LOCK_SCHEMA, "epigram": __version__, "template": template, "agents": agents, "files": files},
    )
    return result


def _vtuple(version: str) -> tuple[int, ...]:
    nums: list[int] = []
    for part in version.split("."):
        digits = ""
        for ch in part:
            if not ch.isdigit():
                break
            digits += ch
        if not digits:
            break
        nums.append(int(digits))
    return tuple(nums)


def status(root: Path) -> tuple[dict, list[Diagnostic]]:
    lock = read_lock(root)
    if lock is None:
        raise AgentKitError(
            f"no {LOCK_PATH}; run `epigram agent init` or create the project with epigram new"
        )
    diags: list[Diagnostic] = []
    entries = []
    for key, meta in sorted(lock["files"].items()):
        rel = key.split("#", 1)[0]
        path = root / rel
        state = "missing"
        if path.is_file():
            text = _read_text(path)
            if meta.get("kind") == "block":
                try:
                    block = parse_blocks(text).get(meta.get("block", ""))
                except ValueError:
                    block = None
                state = "missing" if block is None else ("ok" if sha256(block.body) == meta["sha256"] else "edited")
            else:
                state = "ok" if sha256(text) == meta["sha256"] else "edited"
        entry = {"path": key, "kind": meta.get("kind", "file"), "state": state}
        entries.append(entry)
        if state == "edited":
            diags.append(
                Diagnostic(
                    code="F702",
                    severity="warning",
                    message=f"{key} was edited by hand",
                    file=rel,
                    hint="`epigram agent update` will keep your edit and write a .epigram-new file to merge.",
                    docs=f"{_DOCS}#f702",
                )
            )
    locked = str(lock.get("epigram", ""))
    if _vtuple(locked) < _vtuple(__version__):
        diags.append(
            Diagnostic(
                code="F703",
                severity="warning",
                message=f"agent kit was written by epigram {locked or 'unknown'}, installed epigram is {__version__}",
                file=LOCK_PATH,
                hint="Run `epigram agent update`.",
                docs=f"{_DOCS}#f703",
            )
        )
    data = {"epigram": locked, "installed": __version__, "agents": lock["agents"], "files": entries}
    return data, diags
