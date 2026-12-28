from epigram import Job, job
from pydantic import BaseModel

SIZE = 256


class Row(BaseModel):
    text: str


class Rows(BaseModel):
    rows: list[Row]
    texts: list[str]


@job("embed-texts")
async def embed_texts(job: Job, req: Rows) -> None:
    async for chunk in job.chunks(req.texts, size=200):
        await job.ctx.models["embedder"].embed(list(chunk))


@job("embed-rows")
async def embed_rows(job: Job, req: Rows) -> None:
    embedder = job.ctx.models["embedder"]
    async for chunk in job.chunks(req.rows, SIZE):
        texts = [row.text for row in chunk]
        vectors = await embedder.embed(texts)
        print(len(vectors))
