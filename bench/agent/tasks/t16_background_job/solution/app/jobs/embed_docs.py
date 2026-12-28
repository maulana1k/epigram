from epigram import Job, job
from pydantic import BaseModel


class EmbedDocs(BaseModel):
    texts: list[str]


@job("embed-docs", retries=2)
async def embed_docs(job: Job, req: EmbedDocs) -> None:
    """Embed every text. job.chunks checkpoints after each chunk, so a retry starts at the first unfinished chunk."""
    async for chunk in job.chunks(req.texts, size=5):
        await job.ctx.models["embedder"].embed(list(chunk))
