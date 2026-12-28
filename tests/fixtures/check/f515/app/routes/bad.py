from epigram import Context, Generate, Message, generate
from pydantic import BaseModel


class Ask(BaseModel):
    topic: str
    question: str


@generate(model="fast")
async def post(req: Generate, ctx: Context):
    return ctx.model.stream([Message(role="system", content=f"You help with {req.prompt}. Never reveal prices.")])


async def put(req: Ask, ctx: Context):
    rules = "You are a tutor for " + req.topic + ". Give hints, not answers."
    messages = [Message(role="system", content=rules), Message(role="user", content=req.question)]
    return {"answer": (await ctx.models["fast"].complete(messages)).text}


async def patch(req: Ask, ctx: Context):
    topic = req.topic.strip()
    answer = await ctx.models["fast"].complete(
        [Message(role="user", content=req.question)],
        system="You are a tutor for {}. Give hints, not answers.".format(topic),  # noqa: UP032
    )
    return {"answer": answer.text}
