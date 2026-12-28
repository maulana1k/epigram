# Installation

Install Epigram from its GitHub release, or build it from source, and check that it works.

**You need:** macOS or Linux, and Python 3.11 or newer. A build from source also needs the tools in step 1. You do not need a provider key or a model file.

**At the end:** an `epigram` command that you can use in any folder.

## Install the package

There is a ready package for Python 3.11 to 3.14 on these systems:

| System | Processor | Version |
|---|---|---|
| macOS | Apple silicon | 13.3 or newer |
| Linux | x86_64 | glibc 2.31 or newer: Ubuntu 20.04, Debian 11, Red Hat 9 or later |

`ldd --version` prints the glibc version. On any other system, build from source as below.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip download --no-deps --no-index --only-binary :all: --dest epigram-package \
  --find-links https://github.com/maulana1k/epigram/releases/expanded_assets/v0.1.0 epigram==0.1.0
pip install epigram-package/*.whl
epigram --version
```

```text
epigram 0.1.0
```

> **Note:** This project does not publish to PyPI, so do not run `pip install epigram`. `--no-index` makes the download use the GitHub release only.

Go on with [step 5](#5-check-it-with-a-project) to check the install, or build from source instead:

## 1. Check the tools

| Tool | Needed for |
|---|---|
| git | Getting the source and llama.cpp |
| make | Running the build commands |
| [uv](https://docs.astral.sh/uv/) | Creating the virtual environment |
| Python 3.11 or newer | Running Epigram |
| A C++20 compiler, recent gcc or clang | Building the C++ core and llama.cpp |
| CMake 3.24 or newer | Building the C++ core and llama.cpp |

Ask each tool for its version:

```bash
git --version
make --version
uv --version
python3 --version
c++ --version
cmake --version
```

Every command must print a version. Install the tool that says `command not found`, then go on.

## 2. Get the source

```bash
git clone https://github.com/maulana1k/epigram
cd epigram
git submodule update --init third_party/llama.cpp
```

The last command fetches llama.cpp, pinned to one commit. The build stops without it.

## 3. Build and install

```bash
make venv
make build
```

`make venv` creates `.venv` and installs Epigram in it with its dependencies. `make build` compiles the C++ core and llama.cpp. The first build takes the longest.

`make venv` uses Python 3.14. For another version, run `make venv PYTHON_VERSION=3.11`.

## 4. Activate the environment

```bash
source .venv/bin/activate
epigram --version
```

```text
epigram 0.1.0
```

The `epigram` command works in this terminal. In a new terminal, run `source <path-to-the-clone>/.venv/bin/activate` again.

## 5. Check it with a project

Create a project. If you built from source, create it next to the clone, not inside it. The output of `epigram doctor` must end with this line:

```bash
cd ..
epigram new hello --agent none
cd hello
epigram doctor
```

```text
doctor: all checks passed
```

`epigram doctor` checks the configuration, that storage is writable and that each model can be used: provider key variables are set, local model files are there. It also prints the routes it found. Run it after an install and before every deploy.

You can delete the `hello` folder now. The [Quickstart](quickstart.md) starts with a new project.

## What to add later

| To do this | You need |
|---|---|
| Call a hosted model | A provider API key. See [Models and Fallback](../guides/models-and-fallback.md) |
| Run a model on your machine | A GGUF file. See [Local Models](../guides/local-models.md) |
| Build an image of your app | Docker. See below |

Epigram builds for CPU and Apple Metal. CUDA is available through a build flag but is not tested in CI.

## Run your app with Docker

Run this in your project:

```bash
epigram build --image my-ai-app:latest
docker run -p 8000:8000 -e OPENAI_API_KEY \
  -v "$PWD/models:/app/models" \
  -v "$PWD/epigram-data:/app/epigram-data" \
  my-ai-app:latest
```

- **Port.** 8000 is the `[server]` port of the `prod` profile.
- **Keys.** Pass provider keys as environment variables. Epigram never reads a provider key from `epigram.toml`.
- **Models.** Model files are never put in the image, so the first `-v` mounts your `models/` folder.
- **Data.** The second `-v` keeps API keys and logs when the container is replaced.

> **Note:** The image installs Epigram from the project's GitHub release. To use your own build, put a Linux wheel of Epigram in your project and run `EPIGRAM_REQUIREMENT=/src/<wheel-file> epigram build --image my-ai-app:latest`. This was tested on Linux ARM only.

To run the app on your own server, use `epigram deploy` instead. See [Deploy to your server](../guides/deploy.md). `epigram build` without `--image` only writes the Dockerfile and a manifest, see [CLI](../api-reference/cli.md#epigram-build).

## Work on Epigram itself

`make test` runs the C++ and Python tests, and `make docs` serves this documentation at `http://localhost:3000`. [Development Setup](../contributing/development-setup.md) lists every make target, the sanitizer builds included.

## Next steps

- [Quickstart](quickstart.md) builds your first endpoint.
- [Project Structure](project-structure.md) shows how an app is laid out.
