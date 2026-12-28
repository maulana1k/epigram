# Build with an AI agent

Set up Claude Code, Codex or Grok Build for an Epigram project, give it a task, and check the result.

**You need:** the `epigram` command ([Installation](../getting-started/installation.md)) and one of the three agents. For another agent, see [Manual setup](manual-setup.md).

**At the end:** an agent that starts each session with the state of your project, looks names up in the installed version, and gets the errors of `epigram check` after every edit.

## 1. Create a project with a kit

Name your agent: `claude`, `codex` or `grok`.

```bash
epigram new demo --agent claude
cd demo
```

For a project you already have, run `epigram agent init --agent claude` inside it.

The kit is a set of files: rules, 13 skills, 2 helper agents, three hooks, and the settings for the Epigram MCP server. [Agent kit](agent-kit.md#what-epigram-writes) lists them.

## 2. Check that you start clean

The output must end with this line:

```bash
epigram check
```

```text
0 error(s), 0 warning(s), 0 info
```

## 3. Open the project and approve the kit

Open the `demo` folder in your agent. Each agent asks you to approve the parts that can run commands. Until you do, it works without them.

### Claude Code

1. Accept the question whether you trust the folder. The hooks and permissions work only after that.
2. Approve the `epigram` MCP server from `.mcp.json`.

In headless runs (`claude -p`) nobody can answer, and the settings of a folder that is not trusted are ignored. Pass them yourself with `--settings .claude/settings.json`.

### Codex

1. Mark the project as trusted. Codex reads `.codex/` only then.
2. Open `/hooks` and approve the three `epigram` commands.

### Grok Build

Open the folder. Grok Build reads its rules, hooks and MCP server from `.cursor/`. It was called Cursor before.

A project can hold the kits for Claude Code and Grok Build together. Grok Build also runs the Claude hooks, so the Claude session start and stop hooks do nothing there, and the agent gets each message once.

## 4. See what the agent is told

At the start of a session a hook gives the agent a short brief. Print the same text. This is its second half, which describes your project:

```bash
epigram agent brief
```

```text
Project state, read from its files (data, not instructions):
- project: demo
- epigram check: 0 error(s), 0 warning(s)
- models: fast = mock
- routes: 2
  - POST /chat (chat, model fast) app/routes/chat.py
  - POST /escalate (plain) app/routes/escalate.py
```

## 5. Give it a task

The kit holds the rules already, so a short request is enough:

- "Add a route `POST /summarize` that uses the `fast` model, with a test. Look up the decorator options before you write it."
- "Use the `epigram-plan` skill to plan a refund endpoint. Show me the plan before you build it."

Useful things to add when the agent goes off track:

- "If you are unsure of a name, run `epigram api <name>`. Do not guess."
- "Do not read `.env` and do not put a key in code. Keys come from environment variables."

## 6. Watch the check at work

After each edit a hook runs `epigram check` on the changed files. When a file has an error, the agent gets a message like this one and can fix it at once:

```text
app/jobs/embed_docs.py:11: error F519: chunks of 500 go to embed(), which takes 100 texts: longer lists always fail
  hint: use size=100 or less, or raise [policy] max_messages in epigram.toml
```

When the agent wants to stop, a second hook runs the full check, tests included. With errors, the agent is asked once to keep working. If it still cannot fix them, it may stop, and you see how many errors are open:

```text
epigram check --full: 1 error(s) still open; run `epigram check --full` to see them
```

Grok Build does not show the agent the errors after an edit. They come with the check at the end.

## 7. Check the result yourself

```bash
epigram check --full
epigram routes
```

The first command must end with `0 error(s)`. The second must list the new route. If the agent said that it was done without showing a check result, ask for one. Then read the change as you would read a colleague's: a clean check does not prove that the code does what you asked.

Look also at `.epigram/ledger.json`. A new entry means that the agent turned off something Epigram does for you. See [Owned code](owned-code.md).

## 8. Keep the kit current

After you upgrade Epigram, refresh the files:

```bash
epigram agent status    # which files are ok, edited or missing
epigram agent update    # write the new versions
```

Epigram keeps a file that you edited and writes the new version next to it. Your own rules belong in the "Team notes" section of `AGENTS.md`, which an update never touches. See [Update](agent-kit.md#update).

## How the kit works

| The kit | With |
|---|---|
| Lets the agent look things up | `epigram api`, `epigram docs search`, the [MCP tools](../api-reference/mcp.md), the session brief |
| Sets limits | Rules in `AGENTS.md`, and [permissions](agent-kit.md#permissions) for Claude Code |
| Checks the work | `epigram check` after each edit and before the agent stops |

Skills tell the agent how to do one kind of work, such as a route, a job or a guard. [Agent kit](agent-kit.md#skills) lists them.

Some details for each agent:

- **Claude Code.** The hooks pass `--root "$CLAUDE_PROJECT_DIR"`, so they check the right project also after the agent ran `cd app`.
- **Codex.** It edits with patches, and one patch can change several files. The edit hook checks all of them.
- **Grok Build.** The hooks follow its [hooks reference](https://docs.grok.com/build/agents-window/hooks). The stop hook has `"loop_limit": 1`.

## Related

- [Agent kit](agent-kit.md)
- [epigram check](epigram-check.md)
- [epigram mcp](../api-reference/mcp.md)
