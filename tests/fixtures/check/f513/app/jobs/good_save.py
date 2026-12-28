from epigram import Job, job
from pydantic import BaseModel


class Rows(BaseModel):
    rows: list[str]


@job("saved-rows", retries=2)
async def saved_rows(job: Job, req: Rows) -> None:
    for i, _ in enumerate(req.rows):
        await job.save({"row": i})
        job.progress(i)


def store(job) -> None:
    job.save()  # some other object: not annotated as an epigram Job
