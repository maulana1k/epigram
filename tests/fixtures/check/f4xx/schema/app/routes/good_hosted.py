from epigram import Chat, Context, chat, guard, stream
from pydantic import BaseModel, Field


class Code(BaseModel):
    code: str = Field(pattern="^[a-z]+$")


class Label(BaseModel):
    label: str


@chat(model="hosted")
@guard.output(schema=Code)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
