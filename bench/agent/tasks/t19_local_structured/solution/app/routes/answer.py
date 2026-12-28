from typing import Literal

from epigram import Context, Generate, Message, generate, guard, stream
from pydantic import BaseModel


class Answer(BaseModel):
    answer: str
    confidence: Literal["low", "medium", "high"]


@generate(model="fast", max_tokens=300)
@guard.output(schema=Answer)
async def post(req: Generate, ctx: Context) -> stream[str]:
    """POST /answer: a typed `Answer` from the local model; the output is constrained to the schema and validated."""
    return ctx.model.stream([Message(role="user", content=req.prompt)])
