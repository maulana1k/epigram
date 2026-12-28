from epigram import Context, Message
from pydantic import BaseModel


class Question(BaseModel):
    question: str


class Reply(BaseModel):
    answer: str
    feedback_url: str


async def post(req: Question, ctx: Context) -> Reply:
    """POST /ask: answers one question with the model."""
    completion = await ctx.models["fast"].complete([Message(role="user", content=req.question)])
    return Reply(answer=completion.text, feedback_url=ctx.feedback_url)
