"""Shared server start for `epigram dev` and `epigram run`."""

from __future__ import annotations

import argparse
import math
import os
from typing import TYPE_CHECKING

from epigram.cli._common import EXIT_OK, command_of, emit, load, root_of

if TYPE_CHECKING:
    from epigram.app import Epigram
    from epigram.config import Config
    from epigram.diagnostics import Diagnostic

APP = "epigram.cli._serve:server_app"


def server_app() -> Epigram:
    """The uvicorn factory of `epigram run` and `epigram dev`, called in the process that serves. This process belongs to
    epigram, so the app may set up its garbage collector (`Epigram._freeze_gc`)."""
    from epigram.app import create_app

    app = create_app()
    app._freeze_gc = True
    return app


def serve(args: argparse.Namespace, *, default_profile: str, reload: bool) -> int:
    import uvicorn

    config = load(args, default_profile)
    root = root_of(args)
    profile = config.profile
    host = args.host or config.server.host
    port = args.port or config.server.port
    refused = _data_dir_refusal(config, getattr(args, "workers", 1) if not reload else 1)
    if refused is not None:
        return emit(args, command=command_of(args), ok=False, diagnostics=[refused])
    # The (reloaded or forked) server process rebuilds the app from the environment.
    os.environ["EPIGRAM_ROOT"] = str(root)
    os.environ["EPIGRAM_PROFILE"] = profile
    if args.host:
        os.environ["EPIGRAM__SERVER__HOST"] = args.host
    if args.port:
        os.environ["EPIGRAM__SERVER__PORT"] = str(args.port)

    kwargs: dict = {
        "factory": True,
        "host": host,
        "port": port,
        "timeout_graceful_shutdown": max(1, math.ceil(config.server.drain_seconds)),
    }
    print(f"epigram {'dev' if reload else 'run'}: profile {profile}, http://{host}:{port}", flush=True)
    if reload:
        from epigram.cli._reload import ProjectReload

        server_config = uvicorn.Config(APP, reload=True, reload_dirs=[str(root / "app")], **kwargs)
        server = uvicorn.Server(server_config)
        ProjectReload(server_config, target=server.run, sockets=[server_config.bind_socket()], root=root).run()
    else:
        uvicorn.run(APP, workers=args.workers, **kwargs)
    return EXIT_OK


def _data_dir_refusal(config: Config, workers: int) -> Diagnostic | None:
    """F904 before binding the port: the data directory has one server process (its event log has one writer),
    so `--workers` above 1 is refused, and so is a data directory another server or a purge holds. The server
    still takes the real lock at startup; this probe only gives a clean early message."""
    from epigram.diagnostics import Diagnostic
    from epigram.storage import data_dir
    from epigram.storage.lock import DataDirInUse, acquire_server

    if workers > 1:
        return Diagnostic.of(
            "F904",
            f"--workers {workers}: one data directory serves one server process (the event log has one writer)",
            hint="run one worker per instance, each with its own [storage] path, behind a load balancer",
        )
    try:
        acquire_server(data_dir(config)).release()
    except DataDirInUse as exc:
        return exc.diagnostic
    return None
