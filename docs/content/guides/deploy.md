# Deploy to your server

How to put an epigram app on a Linux server you own with one command, over SSH and Docker.

`epigram deploy` builds the app's image on your machine, sends it to your server over SSH, tries it there, and then switches to it. If the new version is not ready in time, the old one is started again. No registry and no hosting account are involved.

The first deploy takes the steps below. After that, a new version is one command: `epigram deploy`.

> **Note:** Tested end to end on Linux ARM: first deploy, update, rollback and a refused update, over real SSH to a container that runs Docker, and an image with packages from `requirements.txt`. Not yet tested on a rented server, on x86_64, or with a private package index.

## What you need

On your machine: Docker (running), and `ssh` that can log in to the server.

On the server:

- Linux on x86-64 or arm64, with [Docker Engine](https://docs.docker.com/engine/install/).
- A user that can log in with an SSH key and use Docker without `sudo`. `epigram deploy` never uses `sudo`.
- Free disk space for at least three images: the running version, the previous one and the new one.

Check both from your machine. This must print the server's Docker version without an error:

```bash
ssh deploy@<your-server> docker version
```

If Docker refuses, add the user to the `docker` group on the server (`sudo usermod -aG docker deploy`) and log in again.

> **Warning:** A user in the `docker` group can become root on that server. Protect this user's SSH key like a root password.

## 1. Name the server

Add this to `epigram.toml`:

```toml
[deploy]
server = "deploy@<your-server>"
```

`server` can also be a `Host` from your `~/.ssh/config`. That is the place for a different SSH port, a key file or a jump host. The other settings have defaults; see [epigram.toml](../api-reference/configuration.md#deploy).

## 2. Choose where the image gets epigram

The image installs epigram from the GitHub release of the version you run. If you changed epigram yourself, pass a package file:

```bash
epigram deploy --wheel dist/epigram-<version>.tar.gz
```

The file is one of:

- A **Linux wheel** for the server's processor and your Python version. The name shows both, for example `cp312` and `x86_64`. A macOS wheel is refused. The x86_64 wheels of a release need glibc 2.31 or newer, which the image has.
- The **source archive** (`.tar.gz`). It fits every server, but the image build compiles the C++ core, which takes much longer.

In a clone of the epigram repository, `python3 -m build --sdist --outdir dist` writes the source archive. The rest of this page leaves `--wheel` out.

## 3. List your packages

Skip this step if your app imports nothing besides epigram and the standard library. Otherwise list the packages in `requirements.txt` next to `epigram.toml`:

```text
PyYAML
pandas>=2,<4
```

Install the same file on your machine with `pip install -r requirements.txt`. [Add your own packages](#add-your-own-packages) has the rules, and how to use a private package index.

## 4. Look before you run

```bash
epigram deploy --dry-run
```

```text
Dry run for <app> on deploy@<your-server>. These commands would run, in this order. Nothing was changed or contacted.

[1/8] Check the project
$ epigram check --root <project> --profile prod
```

This is the start of the output. It goes on with every command and every script, in order. The dry run contacts nothing and changes nothing.

## 5. Store the secrets

Skip this step if your app needs no keys. First list the variables your app needs and which are missing on the server:

```bash
epigram deploy env
```

Then store each missing one. The command copies the value from your shell's environment to the server:

```bash
epigram deploy env OPENAI_API_KEY
```

To paste one value or pipe it from a secrets manager:

```bash
epigram deploy env OPENAI_API_KEY --stdin
```

Never write a value on the command line: other users of the machine could see it. `epigram deploy` refuses `NAME=value`. See [How secrets move](#how-secrets-move).

## 6. Copy model files

Skip this step if your app uses hosted models only. Model files are not in the image, because they are large and change rarely. Copy them to the `models/` folder on the server with `rsync`, which continues where it stopped when you run it again. `<app>` is `[deploy] name`, or the name of your project folder in lowercase, with a dash for every other character. The files must be under `models/` in your project too:

```bash
ssh deploy@<your-server> mkdir -p epigram/<app>/models
rsync -P models/<file>.gguf deploy@<your-server>:epigram/<app>/models/
```

Then compare the checksums. The two values must be the same:

```bash
shasum -a 256 models/<file>.gguf
ssh deploy@<your-server> sha256sum epigram/<app>/models/<file>.gguf
```

`epigram deploy` checks that every file named in `epigram.toml` is there and has the same size as yours. It does not compute checksums. The file must be readable by every user (`chmod a+r`), because the app runs as a user of its own.

## 7. Deploy

```bash
epigram deploy
```

The first time, it lists what it will create on the server and asks. `--yes` skips the question, for scripts. When it is done, it prints the name of the running container, its address on the server, and the command that creates an API key.

Ready means that [`/readyz`](observability.md#health-checks) answers from inside the container: storage works and the models are loaded.

What the command does, as it numbers the steps:

| Step | What happens | If it fails |
|---|---|---|
| 1 | Runs `epigram check` for the `prod` profile | Nothing was contacted |
| 2 | Looks at the server: Docker, platform, missing secrets and model files | Nothing was built |
| 3 | Builds the image for the server's platform | Nothing was sent |
| 4 | Checks that the image really is for that platform | Nothing was sent |
| 5 | Sends the image (`docker save` into `docker load`) | The running version is not touched |
| 6 | Trial: starts the new version next to the old one and waits until it is ready | The running version is not touched |
| 7 | Switch: stops the old version, starts the new one, waits until it is ready | The old version is started again |
| 8 | Removes the copy of the image on your machine | Only a message |

## 8. Create an API key

Use the container name that the command printed:

```bash
ssh deploy@<your-server> docker exec <container> epigram keys create --tenant me
```

The key is shown once. Store it now.

## 9. Add TLS

By default the app listens on `127.0.0.1` of the server, so nobody outside can reach it. Put a web server that handles TLS (HTTPS certificates) in front. With [Caddy](https://caddyserver.com/docs/) this is the whole `Caddyfile`:

```text
app.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

> **Warning:** Do not set `bind = "0.0.0.0"` to skip this step. API keys and prompts would travel as plain text, and Docker opens published ports past firewalls such as `ufw`.

To test before that, open a tunnel from your machine and keep it running:

```bash
ssh -N -L 8000:127.0.0.1:8000 deploy@<your-server>
```

## 10. Send a request

Through the tunnel from step 9, in another terminal. With TLS in place, use your own address instead:

```bash
curl http://127.0.0.1:8000/chat \
  -H "Authorization: Bearer <key-from-step-8>" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "hi"}], "stream": false}'
```

A 200 with an answer in `text` means that the app, the key and the model provider all work. `/chat` is the route of the `chat` template.

## Update and roll back

Run `epigram deploy` again for each new version. The previous version stays on the server, stopped.

| Command | What it does |
|---|---|
| `epigram deploy` | Deploys the current state of your project |
| `epigram deploy status` | Shows the running version, whether it is ready, and the previous one |
| `epigram deploy --rollback` | Returns to the previous version |

`--rollback` starts the previous version with the settings and secrets it had when it was deployed. If you replaced a secret since then, run `epigram deploy` instead. Rolling back twice brings you forward again. Data is not rolled back: both versions use the same keys, usage and logs.

## Add your own packages

`epigram build` and `epigram deploy` install the `requirements.txt` next to `epigram.toml` in the image, together with epigram. If a package needs a version of something that epigram cannot work with, the build stops and pip names the conflict.

`epigram check` warns when `app/` imports a package that the image will not have ([F520](../api-reference/diagnostics.md#f520)).

### What the file may hold

| In `requirements.txt` | In the image |
|---|---|
| Names, versions, extras, markers, comments | Installed |
| `-r other.txt` and `-c limits.txt` inside the project | Read too |
| Hashes (`--hash=sha256:...`) | Checked by pip |
| A wheel, an archive or a source folder inside the project (`./vendor/x.whl`, `./libs/mylib`) | Built and installed |
| `https://` and `git+https://` addresses without a login | Installed |
| `--index-url`, `--extra-index-url`, `--find-links` with `https://` | Used, also for the packages epigram needs |
| `epigram`, with a version or not | Accepted, but it does not choose the version |

- **Hashes.** As always with hashes, every package in the file and everything those need must have one. Packages that only epigram needs are installed without a hash.
- **`epigram` in the file.** The image still uses the release or `--wheel`, and a different version is a conflict.

These are refused before the build, with the line number and what to write instead:

- `-e`, `.`, paths outside the project and `file:`
- SSH and `http://` addresses, and `--trusted-host`
- `${VARIABLES}`
- a password or token. The message does not repeat it

### Packages with C code

Packages with C code are compiled in the first build stage, which has a C and C++ compiler, CMake and git. The final image gets the finished wheels only. A package that needs a system library (for example `libpq` or `libGL`) needs a variant that brings it along, often named `<package>[binary]` or `<package>-headless`.

### Projects with pyproject.toml or uv.lock

A project with only `pyproject.toml` or `uv.lock` needs a `requirements.txt` for the image. epigram does not read the other files; `epigram build` prints the command that writes one:

```bash
uv export --no-dev --no-emit-project --no-emit-package epigram --no-hashes -o requirements.txt
```

### Use a private package index

Keep the login out of `requirements.txt`, which is usually committed. Put the address in a pip configuration file outside the project, readable only by you:

```text
[global]
index-url = https://<user>:<password>@<your-index>/simple
```

Then name the file in `PIP_CONFIG_FILE`, which pip on your machine reads too:

```bash
export PIP_CONFIG_FILE=~/.config/pip/private.conf
epigram deploy
```

`epigram deploy` and `epigram build --image` lend the file to the build as a [build secret](https://docs.docker.com/build/building/secrets/). The install step can read it, and it is not stored in a layer, the image or the build cache.

- When you run Docker yourself, add `--secret id=pip,src=<file>` to `docker build`.
- After you change only this file, Docker may reuse the packages it installed before. Add `--no-cache` to `docker build` to install them again.

> **Note:** Pattern checks find logins in addresses and common token formats. They cannot recognise every secret, so do not write one in this file in any form.

## There is a short gap

Each switch makes the app unavailable for a short time. epigram's data folder has room for one server process, because the event log has one writer ([Data directory lock](../architecture/storage-and-data.md#data-directory-lock)). So the old version must stop before the new one starts on the same data.

The gap is the sum of:

- the time the old version needs to finish open requests, up to about `[server] drain_seconds` (30 by default),
- the time the new version needs to start and load its models,
- only when the new version is not ready: `health_timeout_s` and the restart of the old version.

`epigram deploy` measures the gap and prints it. During the gap your proxy answers with an error, so clients should retry.

## What the trial catches, and what it does not

The trial runs the real image on the real server, with your secrets and model files. It catches a missing library, the wrong processor, a bad setting, a model that does not load and an import error, before the old version stops.

It has no access to your data and starts with empty storage. A problem that only shows on the real data appears during the switch, and the old version comes back. One example is a prompt file whose text changed without a new version number ([F211](../api-reference/diagnostics.md#f211)).

- During the trial two versions are in memory. With a large local model, make sure the server has room for both.
- Startup hooks run in the trial too. A hook that calls another system does so once more per deploy.
- Ready does not mean that a provider accepts your key. Send a request after the deploy.

## If something goes wrong

From the build on, a failure message says what is running now, or how to find out, and gives the command that shows the log of a version that did not start. Failed containers are kept, stopped, until the next successful deploy.

| Message | What to do |
|---|---|
| The new version was not ready | Read the log with the printed `docker logs` command. If the model only needs more time to load, raise `health_timeout_s` |
| No answer from the server during the switch | The switch runs on the server from start to end, so a lost connection does not stop it half way. Run `epigram deploy status` |
| `requirements.txt cannot be installed in the image` | Correct the lines it names; see [Add your own packages](#add-your-own-packages) |
| The build stops with `ResolutionImpossible` or `conflicting dependencies` | Two packages, or a package and epigram, need different versions of the same thing. Loosen the version that pip names in `requirements.txt` |
| Another deploy is running | Wait for it. A lock left by a crash is taken over by the next deploy |
| Cannot prepare the folder | Your user must own the folder. See below for one outside your home folder |

To use a folder outside your home folder, create it on the server with `sudo install -d -o deploy /srv/<app>`, then set `data_dir = "/srv/<app>"` in `[deploy]`.

If the server itself restarts between stopping the old version and starting the new one, no version runs afterwards. `epigram deploy status` then prints the command that starts the old one.

## What is on the server

| In `~/epigram/<app>/` | What |
|---|---|
| `env` | Secrets, one `NAME=value` per line, readable by your user only |
| `data/` | API keys, usage and logs. It belongs to the container's user (uid 10001) |
| `models/` | Model files, read-only for the app |
| `current`, `previous` | The names of the running and the previous version |

### Back up the data

Back up `data/`. A plain copy of a database in use can be broken, so let SQLite make the copy first, then fetch `metadata-backup.db` and `events/` with `sudo`:

```bash
ssh deploy@<your-server> docker exec -i <container> python - <<'PY'
import sqlite3
source = sqlite3.connect("/app/epigram-data/metadata.db")
source.backup(sqlite3.connect("/app/epigram-data/metadata-backup.db"))
PY
```

### Remove the app

On the server:

1. Remove its containers with `docker rm -f`.
2. Remove its images (`epigram-deploy/<app>`) with `docker image rm`.
3. Delete the folder. This deletes the keys and logs.

## How secrets move

- `epigram deploy env` reads the value from your environment or standard input and sends it through the encrypted SSH connection, on the standard input of the remote command. It is never an argument, so it is not in a process list on either machine, and it is never printed.
- On the server it is written to `env` with mode 0600, in a folder with mode 0700.
- Docker reads that file when a container is created. Docker also stores the values in the container's own configuration, so anyone who can use Docker on the server can read them with `docker inspect`. A stopped previous version keeps the values it was created with until it is removed.
- The image, `epigram.toml` and the build output hold variable names only. `.env` files are kept out of the build.

A value cannot contain a line break, because Docker's file format has no way to write one.

## Security

- `epigram deploy` uses your own `ssh`, configuration and keys, and never turns off host key checking. The first connection to a new server shows its fingerprint: compare it before you accept.
- Every value from `epigram.toml` that reaches a command is checked against a narrow set of characters and quoted.
- The app runs as an unprivileged user without Linux capabilities, cannot gain privileges, and sees only its `data/` and `models/` folders. One helper container per deploy runs as root for a moment, without a network, to hand `data/` to that user.
- Docker restarts the app after a crash or a reboot, and keeps at most 5 log files of 10 MB per container.

## Limits

- One server and one running copy per app name. There is no load balancing.
- The image holds epigram, your `app/`, `prompts/` and `rules/` folders, and the packages in `requirements.txt`. Other project folders are not copied.
- GPUs on the server are not passed to the container.
- Building for another processor type (for example on Apple silicon for an x86-64 server) needs emulation in your Docker. Docker Desktop has it. Without it the build fails and nothing is sent.
- Servers with SELinux in enforcing mode have not been considered: the container may be refused access to its folders.

## Related

- [CLI](../api-reference/cli.md#epigram-deploy)
- [epigram.toml](../api-reference/configuration.md#deploy)
- [Security](security.md)
- [Storage and Data](../architecture/storage-and-data.md)
