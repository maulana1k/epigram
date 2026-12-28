from epigram import Job, job
from pydantic import BaseModel


class Rows(BaseModel):
    rows: list[str]


@job("rows", retries=2)
async def rows(job: Job, req: Rows) -> None:
    for i, _ in enumerate(req.rows):
        job.save({"row": i})
