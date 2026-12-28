from epigram import Job, job
from pydantic import BaseModel


class Rows(BaseModel):
    texts: list[str]


@job("embed-ok")
async def embed_ok(job: Job, req: Rows) -> None:
    embedder = job.ctx.models["embedder"]
    async for chunk in job.chunks(req.texts, size=100):
        await embedder.embed(list(chunk))
    async for chunk in job.chunks(req.texts, size=500):
        await embedder.embed(list(chunk[:100]))
        await embedder.embed([text for text in chunk if text])
        await embedder.embed(["\n".join(chunk)])
        for text in chunk:
            await embedder.embed([text])
