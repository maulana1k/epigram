# {{project_name}}

An epigram AI backend. It starts with a mock model, so it runs with no API keys.

```bash
epigram dev          # http://127.0.0.1:3000, hot reload; the dev admin key is printed once at first start
epigram test         # run the tests in tests/
epigram doctor       # check config, storage, models and the route table
```

Try it (use the dev admin key printed by `epigram dev`, or create one with `epigram keys create --tenant me`):

```bash
curl -N http://127.0.0.1:3000/chat \
  -H "Authorization: Bearer <your-key>" -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "Say hello"}]}'
```

Layout: `epigram.toml` (settings), `app/routes/` (a file is a URL), `app/services/` (shared logic), `app/domain/`
(business logic), `app/ports/` and `app/adapters/` (external systems, for example `POST /escalate` opens a ticket
through the `tickets` port), `tests/`.
When your app imports a package of its own, add it to a `requirements.txt` here; the image installs that file.
To use a real provider, edit the commented examples in `epigram.toml` and export the key in your shell.
Deploy: set `[deploy] server` in `epigram.toml`, then `epigram deploy` puts the app on your own Linux server over SSH, with
Docker (`epigram docs read guides/deploy`). `epigram build` writes only `.epigram/output/` (manifest and Dockerfile).
