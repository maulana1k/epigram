import os

# epigram.testing fixtures (epigram_app, client, mock_model) for the tests of epigram itself and the project templates.
pytest_plugins = ["epigram.testing"]

# The suite is often run by a coding agent. `epigram new` and the hooks look at these, so a run must not depend on who
# started it. Removed at import, before any fixture, so subprocesses do not inherit them either.
for _name in ("CODEX_THREAD_ID", "CURSOR_AGENT", "CLAUDECODE", "CURSOR_VERSION", "CLAUDE_PROJECT_DIR"):
    os.environ.pop(_name, None)
