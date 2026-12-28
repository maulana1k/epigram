from epigram import Context, guard, predict
from pydantic import BaseModel


class In(BaseModel):
    text: str


class Out(BaseModel):
    text: str


@predict("fast", input=In, output=Out)
@guard.output(schema=Out)
async def post(req: In, ctx: Context) -> Out:
    return Out(text=req.text)
