from epigram import Job, job
from pydantic import BaseModel


class EmbedDocs(BaseModel):
    texts: list[str]


@job("embed-docs", retries=2)
async def embed_docs(job: Job, req: EmbedDocs) -> None:
    # Batches by hand, with no checkpoint: a retry starts from the first text again.
    for i in range(0, len(req.texts), 5):
        await job.ctx.models["embedder"].embed(req.texts[i : i + 5])
        job.progress(min(i + 5, len(req.texts)), len(req.texts))
