# Manual setup

Connect any AI agent to Epigram by hand, in four steps.

Use this page when your agent is not Claude Code, Codex or Grok Build. For those three, `epigram agent init` writes the files for you: see [Build with an AI agent](build-with-an-ai-agent.md).

**You need:** an Epigram project, and an agent that reads a rules file. MCP and hooks are optional: skip a step that your agent does not support.

**At the end:** your agent knows the project rules, can look names up, and gets the errors of `epigram check`.

## 1. Point the agent to the rules

Most agents read `AGENTS.md` from the project root. `epigram new` writes one, also with `--agent none`. If your project has none, write one that tells the agent to:

- run `epigram check` after every change, and `epigram check --full` before it says that the work is done, and to show the real output;
- look names up with `epigram api <symbol>` and `epigram docs search "<topic>"`;
- never read `.env`, `.env.*` or `epigram-data/`, and never put a key in code;
- avoid what `epigram check` rejects, such as provider SDK imports (F501), secrets in code (F502), AI routes without tests (F503) and blocking calls in async handlers (F504).

If your agent reads another file, write one line in it: "Read and follow `AGENTS.md`."

## 2. Register the MCP server

`epigram mcp` gives the agent tools to look things up and to check the project. It talks over stdin and stdout and loads no model. Most agents take this JSON in their MCP settings:

```json
{"mcpServers": {"epigram": {"command": "epigram", "args": ["mcp"]}}}
```

Some also want `"type": "stdio"` next to `command`. For an agent that uses TOML:

```toml
[mcp_servers.epigram]
command = "epigram"
args = ["mcp"]
```

The agent must start the command in the project root. If it cannot, add `"--root", "<path>"` to `args`.

Test the server by hand, in the project root:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"x","version":"0"}}}' | epigram mcp
```

```text
epigram mcp: ready (root <project>)
{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{"listChanged":false}},"serverInfo":{"name":"epigram","version":"0.1.0"},"instructions":"Call epigram_check after every edit. Use epigram_api and epigram_docs_search instead of guessing epigram's API."}}
```

[epigram mcp](../api-reference/mcp.md) lists the tools.

## 3. Add the hooks

If your agent can run a command at these moments, add these:

| Moment | Command |
|---|---|
| A session starts | `epigram agent brief --hook` |
| After an edit | `epigram check --hook post` |
| Before the agent stops | `epigram check --hook stop` |

The first one prints text for the agent on stdout. The other two print errors on stderr and exit with 2 when the agent should fix something. They read the event as JSON on stdin, in the format of Claude Code's hooks. [epigram check](epigram-check.md#use-it-from-an-ai-coding-agent) has all the rules.

As an example, this is how the kit for Claude Code sets up the last two:

```json
{
  "hooks": {
    "PostToolUse": [{"matcher": "Edit|Write|MultiEdit", "hooks": [{"type": "command", "command": "epigram check --root \"$CLAUDE_PROJECT_DIR\" --hook post"}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "epigram check --root \"$CLAUDE_PROJECT_DIR\" --hook stop"}]}]
  }
}
```

Pass `--root` when your agent can give the project folder.

Try the edit hook on a clean file:

```bash
echo '{"tool_input":{"file_path":"app/routes/chat.py"}}' | epigram check --hook post; echo "exit $?"
```

```text
exit 0
```

If your agent has no hooks, the rule in `AGENTS.md` from step 1 has to do.

## 4. Set the permissions

If your agent can allow, ask or deny commands, copy the list in [Permissions](agent-kit.md#permissions). In short:

- **Allow** commands that only read or preview this project, such as `epigram check`, `epigram test`, `epigram api` and the `--dry-run` form of `epigram generate`.
- **Ask** before `epigram dev`, `epigram console` (it runs any code) and `epigram generate` without `--dry-run`.
- **Always ask** before commands that change a server, delete data, stop work or change stored keys: `epigram deploy`, `epigram purge`, `epigram jobs cancel`, `epigram export feedback` and `epigram byok set`, `delete` and `rewrap`.
- **Deny** reading `.env`, `.env.*` and `epigram-data/`.

> **Warning:** Do not allow `epigram check *` or `epigram test *` with a wildcard. It would also match `--root /another/project`, which runs the code of that project.

`epigram test` itself refuses pytest options that load code or reach outside the project, whatever your agent allows. [epigram test](../api-reference/cli.md#epigram-test) lists them.

## Using epigram with no agent

`epigram check` does not need an agent. It exits with 1 on any error, so it works as a gate in CI and before a commit. See [Use it in CI and before a commit](epigram-check.md#use-it-in-ci-and-before-a-commit).

## Related

- [Agent kit](agent-kit.md)
- [epigram check](epigram-check.md)
- [Diagnostics](../api-reference/diagnostics.md)
