# Contributing to epigram

Thanks for helping build epigram. Everything you need is in the docs:

- [Development Setup](docs/content/contributing/development-setup.md): run the docs locally, repository layout
- [AI-Assisted Development](docs/content/contributing/ai-assisted-development.md): plan, implement, review with AI agents
- [Coding Standards](docs/content/contributing/coding-standards.md): Python, C++ and commit rules
- [Testing](docs/content/contributing/testing.md): what counts as proof
- [Decision Records](docs/content/contributing/decisions.md): accepted choices and open questions
- [Roadmap](docs/content/contributing/roadmap.md): milestones and exit criteria
- [Portability and Seams](docs/content/contributing/ecosystem.md): the build output and the seams that keep apps portable

Quick start:

```bash
make venv build   # once: .venv, C++ core, llama.cpp
make test         # C++ core tests, then pytest
make lint         # ruff
make docs         # http://localhost:3000
make docs-check   # run before every commit
```

Model-backed tests need `EPIGRAM_TEST_MODEL=<path-to-model.gguf>`; without it they are skipped.

AI agents: start with [AGENTS.md](AGENTS.md).
