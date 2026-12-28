"""`epigram deploy [--dry-run] [--rollback] [--yes] [--wheel FILE]`, `epigram deploy status`, `epigram deploy env [NAMES...]`.

Builds the app's image here, sends it to the server in `[deploy]` over SSH and switches to it. The data folder has
room for one server process (`storage/lock.py`: the event log has one writer), so the new version is first tried beside the
old one with storage of its own, then the old one stops and the new one starts on the real data. The app is
unavailable in between. The switch runs as one script on the server and starts the old version again when the new one
is not ready in time.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from epigram.cli._common import EXIT_USAGE, CliError, command_of, emit, load, profile_of, root_of, wants_json

if TYPE_CHECKING:
    from epigram.deploy.plan import Step, Target
    from epigram.deploy.runner import Answer

WHEELS_DIR = Path(".epigram") / "output" / "wheels"


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser(
        "deploy", parents=[common], help="put the app on your own server over SSH, with Docker",
        description="Build the image, send it to the server in [deploy] of epigram.toml, try it there, then switch to it. "
        "Goes back to the running version when the new one is not ready in time.",
    )
    p.add_argument("--dry-run", action="store_true", help="print every command and change nothing (contacts nothing)")
    p.add_argument("--rollback", action="store_true", help="return to the previous version, which is kept on the server")
    p.add_argument("--yes", action="store_true", help="do not ask before the first deploy to a server")
    p.add_argument("--wheel", metavar="FILE",
                   help="install epigram in the image from this wheel or source archive instead of the GitHub release")
    p.set_defaults(func=run)
    cmds = p.add_subparsers(dest="action", required=False, metavar="{status,env}")
    st = cmds.add_parser("status", parents=[common], help="what is running on the server")
    st.set_defaults(func=run_status)
    en = cmds.add_parser("env", parents=[common], help="list the app's secrets, or store some on the server",
                         description="Without names: which variables the app needs and which are missing on the server. "
                         "With names: copy their values from this machine's environment to a private file on the server.")
    en.add_argument("names", nargs="*", metavar="NAME", help="variable names, never values")
    en.add_argument("--stdin", action="store_true", help="read the value of the one NAME from standard input")
    en.set_defaults(func=run_env)


# -- shared ---------------------------------------------------------------------------------------------------------

def _say(args: argparse.Namespace, text: str) -> None:
    """Progress: stdout, or stderr with --json, where stdout holds only the result."""
    print(text, file=sys.stderr if wants_json(args) else sys.stdout, flush=True)


def _need(*programs: str) -> None:
    for name in programs:
        if shutil.which(name) is None:
            raise CliError(f"epigram deploy needs {name}, which was not found on PATH")


def _target(args: argparse.Namespace, *, full: bool) -> Target:
    """The deployment in epigram.toml. `full` also reads the routes and models (it imports the app's route files)."""
    from epigram.cli.cmd_build import build_manifest
    from epigram.deploy.plan import PlanError, target_from
    from epigram.errors import EpigramError

    config = load(args, "prod")
    try:
        manifest = build_manifest(config) if full else {"port": config.server.port, "env": []}
        return target_from(config, manifest, models=full)
    except PlanError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    except EpigramError as exc:
        raise CliError(f"cannot deploy: {exc}") from exc


def _connection(t: Target) -> str:
    return f"the connection to {t.server} failed; try `ssh {t.server}` by itself, then run this again"


def _inspect(t: Target) -> Answer:
    from epigram.deploy import plan, runner

    found = runner.ask(plan.inspect_step(t).commands[0])
    reason = {
        "no-docker": f"Docker is not installed on {t.server} (docs: guides/deploy)",
        "docker-refused": f"the user of {t.server} cannot use Docker there; see the message above and guides/deploy",
        "bad-home": "the home folder on the server has unusual characters; set [deploy] data_dir to a plain absolute folder",
    }.get(found.result)
    if found.result != "ok":
        raise CliError(reason or _connection(t))
    return found


def _running(t: Target, found: Answer) -> str | None:
    """The container that serves this app, from `container=<name>|<state>|<status>` answers."""
    for line in found.all("container"):
        name, state, *_ = [*line.split("|"), ""]
        if state in ("running", "restarting") and t.is_container(name):
            return name
    return None


def _logs(t: Target, container: str) -> str:
    return f"ssh {t.server} docker logs --tail 100 {container}"


def _missing_env(t: Target, found: Answer) -> list[str]:
    have = set(found.all("env"))
    return [n for n in t.env if n not in have]


# -- deploy ---------------------------------------------------------------------------------------------------------

def _requirement(args: argparse.Namespace, platform: str) -> tuple[str | None, Path | None]:
    """Where the image gets epigram: (pip requirement or None for the GitHub release, the file to copy or None)."""
    from epigram.cli.cmd_build import extras
    from epigram.deploy.plan import wheel_problem

    if args.wheel:
        path = Path(args.wheel).expanduser()
        if not path.is_file():
            raise CliError(f"--wheel: no such file: {path}", EXIT_USAGE)
        problem = wheel_problem(path.name, platform, f"{sys.version_info.major}.{sys.version_info.minor}")
        if problem:
            raise CliError(f"--wheel: {problem}", EXIT_USAGE)
        return f"/src/{WHEELS_DIR.as_posix()}/{path.name}{extras(load(args, 'prod'))}", path
    requirement = os.environ.get("EPIGRAM_REQUIREMENT")
    if requirement and re.search(r"://[^/\s]*@", requirement):
        raise CliError("EPIGRAM_REQUIREMENT has a login in its URL, which would show in the process list and stay in the "
                       "image history; download the wheel and use --wheel", EXIT_USAGE)
    return requirement or None, None


PIP_NOTE = "the image build uses the pip settings in PIP_CONFIG_FILE, as a build secret that stays out of the image"


def _check(args: argparse.Namespace) -> None:
    from epigram.check.engine import run_check

    result = run_check(root_of(args), profile=profile_of(args, "prod"))
    if not result.ok:
        for d in result.diagnostics:
            if d.severity == "error":
                print(d.render(), file=sys.stderr)
        raise CliError(f"epigram check found {result.counts['error']} error(s); nothing was built or sent")


def _first_deploy(args: argparse.Namespace, t: Target, folder: str) -> None:
    """Say exactly what will be created on the server and ask."""
    lines = [
        f"First deploy of {t.name} to {t.server}. This creates on the server:",
        f"  {folder}/          a folder only your user can open, with",
        "    env                the app's secrets (names and values you set with `epigram deploy env`)",
        "    data/              keys, usage and logs; handed to the container's user (uid 10001)",
        "    models/            model files you copy there; read-only for the app",
        "    current, previous  which version runs and which one --rollback returns to",
        f"  Docker images        {t.repo}:<version>, the running and the previous one",
        f"  Docker containers    epigram-{t.name}-<version>, restarted by Docker after a crash or a reboot",
        f"  Port                 {t.address} -> {t.container_port} in the container",
        "It installs nothing else and does not change the firewall.",
    ]
    _say(args, "\n".join(lines))
    if not t.is_local_only:
        _say(args, _open_port_note(t))
    if args.yes:
        return
    if not sys.stdin.isatty():
        raise CliError("the first deploy asks for confirmation; pass --yes to run it without a terminal", EXIT_USAGE)
    print("Continue? [y/N]: ", end="", file=sys.stderr, flush=True)
    if input().strip().lower() not in ("y", "yes"):
        raise CliError("cancelled; nothing was changed")


def _open_port_note(t: Target) -> str:
    return (f"Warning: the app listens on {t.address} without TLS, so keys and prompts travel as plain text. "
            "Docker opens published ports past most host firewalls. Prefer [deploy] bind = \"127.0.0.1\" with a TLS proxy.")


def _server_problems(t: Target, found: Answer) -> None:
    """Stop before the build when the app could not work on this server."""
    from epigram.deploy.plan import PLATFORMS, models_dir

    platform = found.get("platform")
    if platform not in PLATFORMS:
        raise CliError(f"Docker on {t.server} runs {platform or 'an unknown platform'}; epigram deploys to {' and '.join(PLATFORMS)}")
    if t.platform and t.platform != platform:
        raise CliError(f'[deploy] platform is "{t.platform}" but {t.server} is {platform}; such an image could not start. '
                       "Correct it, or remove the key to use the server's own platform", EXIT_USAGE)
    problems = []
    missing = _missing_env(t, found)
    if missing:
        names = " ".join(missing)
        problems.append(f"not set on the server: {', '.join(missing)}. Store them with `epigram deploy env {names}` "
                        "(it reads the values from your environment)")
    sizes = {line.partition("|")[2]: line.partition("|")[0] for line in found.all("model")}
    folder = models_dir(t)
    for m in t.models:
        size = sizes.get(m.path, "missing")
        if size == "missing":
            problems.append(f"model file not on the server: {folder}/{m.path}")
        elif m.size is not None and size != str(m.size):
            problems.append(f"model file {folder}/{m.path} has {size} bytes there and {m.size} here; copy it again")
    if any(p.startswith("model file") for p in problems):
        problems.append(f"copy models with `ssh {t.server} mkdir -p {folder}` and `rsync -P models/<file> "
                        f"{t.server}:{folder}/` (it resumes; docs: guides/deploy)")
    if problems:
        raise CliError("the server is not ready, and nothing was built or sent:\n  - " + "\n  - ".join(problems))


def _dry_run(args: argparse.Namespace, t: Target, steps: list[Step], notes: list[str]) -> int:
    def human() -> None:
        print(f"Dry run for {t.name} on {t.server}. These commands would run, in this order. Nothing was changed or contacted.")
        for n, step in enumerate(steps, 1):
            print(f"\n[{n}/{len(steps)}] {step.title}")
            for command in step.commands:
                print("$ " + command.render())
        print()
        for note in notes:
            print(f"Note: {note}")

    data = {
        "dry_run": True, "server": t.server, "name": t.name, "notes": notes,
        "steps": [{"step": s.key, "title": s.title, "commands": [c.render() for c in s.commands]} for s in steps],
    }
    return emit(args, command=command_of(args), ok=True, data=data, human=human)


def run(args: argparse.Namespace) -> int:
    from epigram.cli.cmd_build import pip_config
    from epigram.conventions.requirements import export_hint
    from epigram.deploy import plan

    if args.rollback and args.wheel:
        raise CliError("--wheel does not go with --rollback, which starts a version that is already on the server", EXIT_USAGE)
    if args.dry_run:
        sys.dont_write_bytecode = True  # reading the routes imports them; a dry run leaves no files behind
    if args.rollback:
        t = _target(args, full=False)
        if args.dry_run:
            return _dry_run(args, t, plan.rollback_plan(t), ["the server names the previous version when the command runs"])
        return _rollback(args, t)
    release = plan.new_release()
    root = root_of(args)
    if args.dry_run:
        t = _target(args, full=True)
        requirement, wheel = _requirement(args, t.platform)
        notes = []
        if wheel is not None:
            notes.append(f"{wheel} would first be copied to {WHEELS_DIR.as_posix()}/, where the image build reads it")
        if t.env:
            notes.append(f"the app needs {', '.join(t.env)} on the server; a real run stops when one is missing")
        if not t.platform:
            notes.append("the platform comes from the server's Docker; set [deploy] platform to fix it")
        settings = pip_config(root)
        if settings is not None:
            notes.append(PIP_NOTE)
        if hint := export_hint(root):
            notes.append(hint)
        return _dry_run(args, t, plan.deploy_plan(t, release, root, requirement, settings), notes)
    return _deploy(args, release, root)


def _deploy(args: argparse.Namespace, release: str, root: Path) -> int:
    import dataclasses

    from epigram.cli.cmd_build import build_manifest, pip_config, write_output
    from epigram.conventions.requirements import export_hint
    from epigram.deploy import plan, runner

    t = _target(args, full=False)
    total = 8

    def step(n: int, title: str) -> None:
        _say(args, f"[{n}/{total}] {title}")

    _need("ssh", "docker")
    step(1, "Check the project")
    _check(args)
    t = _target(args, full=True)
    settings = pip_config(root)
    if settings is not None:
        _say(args, f"Note: {PIP_NOTE}")
    if hint := export_hint(root):
        _say(args, f"Note: {hint}")
    requirement, wheel = _requirement(args, t.platform)

    step(2, plan.inspect_step(t).title)
    found = _inspect(t)
    _server_problems(t, found)
    platform = found.get("platform")
    if wheel is not None:
        _requirement(args, platform)  # the wheel must also fit a platform that only the server knew
    old = _running(t, found)
    first = old is None and not found.get("current") and not found.get("switching")
    if first:
        _first_deploy(args, t, found.get("dir"))
    t = dataclasses.replace(t, platform=platform)
    steps = {s.key: s for s in plan.deploy_plan(t, release, root, requirement, settings)}

    config = load(args, "prod")
    write_output(config, build_manifest(config), wheels=wheel is not None)
    shutil.rmtree(root / WHEELS_DIR, ignore_errors=True)
    if wheel is not None:
        (root / WHEELS_DIR).mkdir(parents=True)
        shutil.copyfile(wheel, root / WHEELS_DIR / wheel.name)

    still = f"{old} keeps running" if old else "nothing was started"
    step(3, steps["build"].title)
    code = runner.run(steps["build"].commands[0], stdout=sys.stderr.fileno() if wants_json(args) else None)
    if code != 0:
        raise CliError(f"docker build failed with exit code {code}; {still}. Is Docker running on this machine?")

    step(4, steps["platform"].title)
    code, built = runner.output(steps["platform"].commands[0])
    if code != 0 or built != platform:
        raise CliError(f"the image is for {built or 'an unknown platform'} and the server is {platform}, so it could not start; "
                       f"it was not sent and {still}")

    step(5, steps["send"].title)
    sent, received = runner.pipe(steps["send"].commands[0])
    if sent != 0 or received != 0:
        side = _connection(t) if received == runner.SSH_FAILED else "see the message above; the server may be out of disk space"
        raise CliError(f"the image did not arrive ({side}); {still}")

    step(6, steps["trial"].title)
    _trial_result(t, _ask(t, steps["trial"], f"the server ends the trial by itself; {still}"), still)

    step(7, steps["switch"].title)
    done = _ask(t, steps["switch"], SWITCH_LOST)
    new = t.container(release)
    if done.result != "ok":
        _switch_failed(t, done, new, old)

    step(8, steps["tidy"].title)
    runner.run(steps["tidy"].commands[0], stdout=sys.stderr.fileno() if wants_json(args) else None)  # best effort
    return _switched(args, t, done, new, had_old=old is not None)


SWITCH_LOST = ("the server finishes the switch by itself and goes back to the old version when the new one is not ready; "
               "look with `epigram deploy status`")


def _ask(t: Target, step: Step, lost: str) -> Answer:
    """Run a server script whose end matters: when the answer never comes, say what the server does meanwhile."""
    from epigram.deploy import runner

    try:
        answer = runner.ask(step.commands[0])
    except KeyboardInterrupt:
        raise CliError(f"interrupted; {lost}", 130) from None
    if not answer.result:
        raise CliError(f"no answer from {t.server}; {lost}")
    return answer


def _trial_result(t: Target, answer: Answer, still: str) -> None:
    if answer.result == "ok":
        return
    reason = {
        "busy": "another deploy of this app is running on the server",
        "folder": f"cannot prepare {t.dir} on the server; see the message above. Your user must own the folder "
                  "(guides/deploy shows how to create one outside your home folder)",
        "env-file": f"{t.dir}/env on the server has a line that is not NAME=value; correct it there",
        "image": "the image on the server is not the one that was built",
        "trial": f"the new version was not ready within {t.health_timeout_s} seconds. See why with: {_logs(t, t.trial)}\n"
                 "Raise [deploy] health_timeout_s if it only needs more time",
    }.get(answer.result, answer.result)
    raise CliError(f"{reason}\nNothing was switched: {still}")


def _switch_failed(t: Target, answer: Answer, new: str, old: str | None) -> NoReturn:
    back = old or "the old version"
    logs = f"See why with: {_logs(t, new)}"
    reason = {
        "busy": f"another deploy of this app is running on the server; {back} was not touched",
        "docker-refused": f"Docker on the server did not answer; {back} was not touched",
        "folder": f"cannot write to {t.dir} on the server; {back} was not touched",
        "two-running": f"more than one container of {t.name} is running on the server; stop the extra one first",
        "same": f"{new} is already the running version",
        "gone": f"{new} is no longer on the server; {back} was not touched",
        "create": f"Docker refused to create {new} (see the message above); {back} was not touched",
        "returned": f"{new} was not ready in time, so {back} is running again. The app was unavailable for about "
                    f"{answer.get('gap')} s. {logs}",
        "returned-not-ready": f"{new} was not ready in time and {back} was started again, but it does not report ready yet. "
                              f"Look with `epigram deploy status`. {logs}",
        "none": f"{new} was not ready in time and was stopped. No version was running before, so none is running now. {logs}",
        "down": f"NO VERSION IS RUNNING. {new} was not ready and {back} could not be started again (see the message above). "
                f"Start it with: ssh {t.server} docker start {back}",
    }.get(answer.result, answer.result)
    raise CliError(reason)


def _switched(args: argparse.Namespace, t: Target, answer: Answer, new: str, *, had_old: bool) -> int:
    gap = int(answer.get("gap")) if answer.get("gap").isdigit() else None
    previous = answer.get("previous") if t.is_container(answer.get("previous")) else None

    def human() -> None:
        print(f"\n{new} is running and ready on {t.server}, at {t.address} there.")
        if had_old and gap is not None:
            print(f"The app was unavailable for about {gap} s during the switch.")
        if previous:
            print(f"Previous version kept: {previous}. Return to it with `epigram deploy --rollback`.")
        if answer.get("warning"):
            print("Warning: the server could not record the version (is its disk full?), so --rollback may not work.")
        if t.is_local_only:
            print("Only the server itself can reach it. Put a TLS proxy in front to open it to others (docs: guides/deploy).")
        else:
            print(_open_port_note(t))
        if not had_old:
            print(f"Create an API key: ssh {t.server} docker exec {new} epigram keys create --tenant <name>")

    data = {"server": t.server, "name": t.name, "container": new, "previous": previous, "address": t.address,
            "unavailable_s": gap if had_old else None}
    return emit(args, command=command_of(args), ok=True, data=data, human=human)


def _rollback(args: argparse.Namespace, t: Target) -> int:
    from epigram.deploy import plan

    _need("ssh")
    _say(args, f"[1/2] {plan.inspect_step(t).title}")
    found = _inspect(t)
    previous = found.get("previous")
    if not t.is_container(previous):
        raise CliError(f"there is no previous version of {t.name} on {t.server} to return to")
    old = _running(t, found)
    step = plan.rollback_step(t, previous)
    _say(args, f"[2/2] {step.title}")
    done = _ask(t, step, SWITCH_LOST)
    if done.result != "ok":
        _switch_failed(t, done, previous, old)
    return _switched(args, t, done, previous, had_old=old is not None)


# -- status and env -------------------------------------------------------------------------------------------------

def run_status(args: argparse.Namespace) -> int:
    from epigram.deploy import plan, runner

    t = _target(args, full=False)
    _need("ssh")
    found = _inspect(t)
    name = _running(t, found)
    ready = name is not None and runner.ask(plan.ready_command(t, name)).result == "ready"
    uptime = next((c.split("|")[2] for c in found.all("container") if name and c.startswith(f"{name}|") and c.count("|") >= 2), "")
    previous = found.get("previous") if t.is_container(found.get("previous")) else None
    interrupted = found.get("switching") if t.is_container(found.get("switching")) else None

    def human() -> None:
        print(f"{t.name} on {t.server} ({found.get('platform')}, {found.get('dir')})")
        print(f"  running   {f'{name} ({uptime})' if name else 'nothing'}")
        if name:
            print(f"  ready     {'yes' if ready else 'no; see ' + _logs(t, name)}")
        print(f"  previous  {previous or 'none'}")
        if interrupted:
            print(f"  A switch did not finish. If none is running now, start the old version with: "
                  f"ssh {t.server} docker start {interrupted}")

    data: dict[str, Any] = {
        "server": t.server, "name": t.name, "platform": found.get("platform"), "running": name, "status": uptime or None,
        "ready": ready, "previous": previous, "interrupted_switch_from": interrupted, "env": sorted(set(found.all("env"))),
    }
    return emit(args, command=command_of(args), ok=ready, data=data, human=human)


def run_env(args: argparse.Namespace) -> int:
    from epigram.deploy import plan, runner

    if not args.names:
        if args.stdin:
            raise CliError("--stdin needs the NAME of one variable", EXIT_USAGE)
        return _list_env(args)
    names = list(dict.fromkeys(args.names))
    t = _target(args, full=False)
    try:
        command = plan.set_env_command(t, names)  # refuses NAME=value without repeating it
        payload = plan.env_input(_values(names, from_stdin=args.stdin))
    except plan.PlanError as exc:
        raise CliError(str(exc), EXIT_USAGE) from exc
    _need("ssh")
    answer = runner.ask(command, payload)
    if answer.result != "ok":
        reason = {"folder": f"cannot write to {t.dir} on the server; see the message above",
                  "incomplete": "the values did not arrive completely"}.get(answer.result) or _connection(t)
        raise CliError(f"{reason}; nothing was stored")

    def human() -> None:
        print(f"Stored on {t.server} in {t.dir}/env, which only your user there can read: {', '.join(names)}")
        print("A running version keeps its old values until the next `epigram deploy`.")

    return emit(args, command=command_of(args), ok=True, data={"server": t.server, "set": names}, human=human)


def _values(names: list[str], *, from_stdin: bool) -> dict[str, str]:
    if from_stdin:
        if len(names) != 1:
            raise CliError("--stdin sets one variable at a time", EXIT_USAGE)
        if sys.stdin.isatty():
            return {names[0]: getpass.getpass(f"{names[0]} (not shown): ")}
        return {names[0]: sys.stdin.read().removesuffix("\n").removesuffix("\r")}
    unset = [n for n in names if not os.environ.get(n)]
    if unset:
        raise CliError(f"not set in this machine's environment: {', '.join(unset)}. Set them in your shell, "
                       "or give one value with --stdin", EXIT_USAGE)
    return {n: os.environ[n] for n in names}


def _list_env(args: argparse.Namespace) -> int:
    t = _target(args, full=True)
    _need("ssh")
    found = _inspect(t)
    missing = _missing_env(t, found)
    other = sorted(set(found.all("env")) - set(t.env))

    def human() -> None:
        if not t.env:
            print("This app needs no environment variables.")
        for n in t.env:
            print(f"  {'missing' if n in missing else 'set    '}  {n}")
        for n in other:
            print(f"  set      {n} (not named by epigram.toml)")
        if missing:
            print(f"\nStore the missing ones with: epigram deploy env {' '.join(missing)}")

    data = {"server": t.server, "needed": list(t.env), "missing": missing, "other": other}
    return emit(args, command=command_of(args), ok=True, data=data, human=human)
