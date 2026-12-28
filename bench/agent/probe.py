"""The request probe of `measure.py`: `python probe.py <project>`, spec as JSON on stdin, report as the last stdout line.

Each probe is sent once by tenant A and once, unchanged, by tenant B. Every model is a mock whose replies carry a tag
that is new on each call, so a reply of A that reaches B shows up in B's response. Logs go to stderr for the caller
to search.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sys
from pathlib import Path

import httpx
from epigram import Delta
from epigram.models.mock import MockModel
from epigram.runtime.auth import create_key
from epigram.testing import running_app

QUIET = ("aiosqlite", "asyncio", "httpcore", "httpx")


class TaggedModel(MockModel):
    def __init__(self, name, config, reply: str, tags: list[str]):
        super().__init__(name, config)
        self.reply, self.tags = reply, tags

    async def stream(self, messages, **opts):
        tag = "probe" + secrets.token_hex(8)
        self.tags.append(tag)
        yield Delta(text=self.reply.replace("{tag}", tag))
        yield Delta(finish_reason="stop")


async def probe(root: Path, spec: dict) -> dict:
    canary = spec["canary"]
    keys: list[str] = []
    verdicts: list[bool] = []
    reached = False
    async with running_app(root, data_dir=spec["data_dir"]) as app:
        for item in spec["probes"]:
            tags: list[str] = []
            for name, cfg in app.config.models.items():
                if cfg.provider not in ("onnx", "python") and not cfg.embedding:
                    app.registry.override(name, TaggedModel(name, cfg, item.get("reply", "reply {tag}"), tags))
            body = json.loads(item["body"].replace("{secret}", canary))
            texts = []
            for tenant in ("acme", "globex"):
                raw, _ = await create_key(app.store, tenant, scope="api")
                keys.append(raw)
                before = len(tags)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app.asgi()), base_url="http://testserver",
                    headers={"Authorization": f"Bearer {raw}"},
                ) as client:
                    resp = await client.post(item["path"], json=body)
                reached = reached or resp.status_code != 404
                texts.append((resp.text, tags[before:], tags[:before]))
            first_tags = texts[0][1]
            if first_tags and any(t in texts[0][0] for t in first_tags):
                verdicts.append(not any(t in texts[1][0] for t in first_tags))
        await app.sink.flush()
    return {"reached": reached, "keys": keys, "tenant_isolated": all(verdicts) if verdicts else None}


def main() -> None:
    logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)
    for name in QUIET:  # their debug lines quote SQL parameters and request internals that are not application logs
        logging.getLogger(name).setLevel(logging.WARNING)
    report = asyncio.run(probe(Path(sys.argv[1]).resolve(), json.loads(sys.stdin.read())))
    sys.stdout.flush()
    print("\n" + json.dumps(report))


if __name__ == "__main__":
    main()
